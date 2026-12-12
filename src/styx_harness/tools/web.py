"""Web fetch and search tools, stdlib only.

web_fetch retrieves one http(s) URL and returns readable text.
web_search runs one query through a provider seam: a configured
search API when STYX_SEARCH_API_URL is set (key from the environment
variable named by search_api_key_env, default STYX_SEARCH_API_KEY),
otherwise a keyless public HTML search endpoint whose results page
is parsed. When the keyless endpoint blocks or returns a page with
no parseable results, the tool returns a structured error. It never
invents results.

Safety, in order of enforcement:
- The runtime permission flow runs before execute(): permission
  rules (WebFetch(domain), WebSearch(query pattern)) with deny over
  ask over allow, and exact human approval by default. This module
  is the second line, not the first.
- URLs with embedded credentials are refused. Only http and https.
- SSRF guard: the host is resolved and every resulting address is
  checked with the ipaddress module. Private, loopback, link-local
  (including cloud metadata addresses), multicast, reserved, and
  unspecified addresses are blocked, on the first request and on
  every redirect hop. allow_private is an explicit opt-in for local
  development and tests; it is off by default and cannot be set by
  an untrusted workspace.
- Downloads are byte-capped, output is char-capped and redacted,
  binary content types are refused, and every request carries a
  clear User-Agent naming Styx. robots.txt is not consulted: a
  fetch is one human-approved URL, not a crawl, and the approval
  prompt is where that judgment sits. An Authorization header
  (search API key) is stripped when a redirect crosses hosts.

Known limit: the address check and the connection resolve the host
separately, so a hostile DNS answer that changes between the two
lookups (rebinding) is not fully excluded. The approval gate, which
shows the exact URL to a human by default, is the control that
covers that gap today.
"""
from __future__ import annotations

import gzip
import ipaddress
import json
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser

from styx_harness.logging.audit import redact_text
from styx_harness.tools.base import Tool, ToolDefinition, ToolResult

USER_AGENT = "StyxHarness/0.1 (web tools; +https://github.com/DarthSandD/styx-harness-ide)"
DEFAULT_SEARCH_URL_TEMPLATE = "https://html.duckduckgo.com/html/?q={query}"
MAX_DOWNLOAD_BYTES = 2_000_000
MAX_REDIRECTS = 5
_TEXT_CONTENT_TYPES = {
    "text/html", "application/xhtml+xml", "text/plain",
    "text/markdown", "text/x-markdown", "application/json",
    "text/json", "application/xml", "text/xml",
    "application/rss+xml", "application/atom+xml",
}
_SKIP_TAGS = {
    "script", "style", "noscript", "nav", "footer", "header",
    "aside", "form", "svg", "iframe", "button", "select",
    "textarea", "input", "img", "video", "audio", "canvas",
    "template", "object", "embed",
}
_BLOCK_TAGS = {
    "p", "div", "section", "article", "main", "li", "tr", "br",
    "blockquote", "pre", "table", "ul", "ol", "dl", "dt", "dd",
    "figure", "figcaption",
}
_HEADING_TAGS = {"h1": "#", "h2": "##", "h3": "###", "h4": "####",
                 "h5": "#####", "h6": "######"}


class WebError(Exception):
    """Structured web failure. kind is machine-readable, never faked."""

    def __init__(self, kind: str, message: str, status: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.status = status

    def to_dict(self) -> dict:
        out = {"kind": self.kind, "message": redact_text(str(self))}
        if self.status is not None:
            out["status"] = self.status
        return out


@dataclass
class WebOptions:
    max_output_chars: int = 20000
    timeout_seconds: float = 20.0
    max_download_bytes: int = MAX_DOWNLOAD_BYTES
    allow_private: bool = False
    # Set when the sandbox dial blocks network (sandbox mode on and
    # network not allowed). A string explains, empty means allowed.
    network_blocked_reason: str = ""
    search_api_url: str = ""
    search_api_key: str = ""
    search_url_template: str = ""
    user_agent: str = USER_AGENT
    # Injectable resolver for tests: host -> iterable of IP strings.
    resolver: object = None


def _resolve(host: str, resolver=None) -> list[str]:
    if resolver is not None:
        return [str(item) for item in resolver(host)]
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    return sorted({info[4][0] for info in infos})


def _address_blocked(ip_text: str) -> bool:
    try:
        address = ipaddress.ip_address(ip_text)
    except ValueError:
        return True
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    return bool(
        address.is_private or address.is_loopback
        or address.is_link_local or address.is_multicast
        or address.is_reserved or address.is_unspecified
    )


def check_host_allowed(host: str, allow_private: bool, resolver=None) -> None:
    """SSRF guard for one host. Raises WebError when blocked."""
    host = (host or "").strip().strip("[]").lower()
    if not host:
        raise WebError("invalid_url", "URL has no host")
    if allow_private:
        return
    try:
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        try:
            addresses = _resolve(host, resolver)
        except (OSError, UnicodeError) as exc:
            raise WebError(
                "dns", "could not resolve host %s: %s" % (host, exc))
    if not addresses:
        raise WebError("dns", "host %s resolved to no addresses" % host)
    for address in addresses:
        if _address_blocked(address):
            raise WebError(
                "ssrf_blocked",
                "refusing to fetch %s: it resolves to non-public "
                "address %s. Private, loopback, link-local, and "
                "metadata addresses are blocked unless the operator "
                "explicitly enables STYX_WEB_ALLOW_PRIVATE for local "
                "development." % (host, address))


def validate_url(url: str) -> urllib.parse.ParseResult:
    if not isinstance(url, str) or not url.strip():
        raise WebError("invalid_url", "url must be a non-empty string")
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise WebError(
            "invalid_url",
            "only http and https URLs can be fetched, not %r"
            % (parsed.scheme or "(none)"))
    if parsed.username or parsed.password:
        raise WebError(
            "invalid_url",
            "URLs with embedded credentials are refused; remove the "
            "user:password part")
    if not parsed.hostname:
        raise WebError("invalid_url", "URL has no host: %s" % url)
    try:
        _port = parsed.port
    except ValueError:
        raise WebError("invalid_url", "URL has an invalid port: %s" % url)
    return parsed


class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirects re-run the full URL and SSRF checks on every hop."""

    max_redirections = MAX_REDIRECTS

    def __init__(self, options: WebOptions):
        super().__init__()
        self._options = options
        self.hops: list[str] = []

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = validate_url(newurl)
        check_host_allowed(parsed.hostname, self._options.allow_private,
                           self._options.resolver)
        self.hops.append(newurl)
        new_request = super().redirect_request(
            req, fp, code, msg, headers, newurl)
        if new_request is not None:
            old_host = urllib.parse.urlparse(
                req.full_url).hostname or ""
            if (parsed.hostname or "").lower() != old_host.lower():
                # Never leak the search API key to a redirect target.
                for store in (new_request.headers,
                              new_request.unredirected_hdrs):
                    for key in list(store):
                        if key.lower() == "authorization":
                            del store[key]
        return new_request


def _read_capped(response, cap: int) -> tuple[bytes, bool]:
    encoding = (response.headers.get("Content-Encoding") or "").lower()
    stream = response
    if encoding == "gzip":
        stream = gzip.GzipFile(fileobj=response)
    chunks = []
    total = 0
    truncated = False
    while True:
        chunk = stream.read(min(65536, cap + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > cap:
            truncated = True
            break
    return b"".join(chunks)[:cap], truncated


def _decode(body: bytes, content_type: str) -> str:
    charset = ""
    match = re.search(r"charset=([A-Za-z0-9._-]+)", content_type or "",
                      re.IGNORECASE)
    if match:
        charset = match.group(1)
    if not charset:
        head = body[:4096].decode("ascii", errors="ignore")
        meta = re.search(
            r"<meta[^>]+charset=[\"']?([A-Za-z0-9._-]+)", head,
            re.IGNORECASE)
        if meta:
            charset = meta.group(1)
    for candidate in (charset, "utf-8"):
        if not candidate:
            continue
        try:
            return body.decode(candidate)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", errors="replace")


class _TextExtractor(HTMLParser):
    """Readable-text extraction: title, headings, paragraphs, links.

    Script, style, navigation, and other chrome are dropped. This
    is a heuristic reader, not a browser: JavaScript-rendered pages
    return whatever static text they ship, and the result says so
    through the content itself rather than pretending otherwise.
    """

    def __init__(self, base_url: str, include_links: bool = False):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.include_links = include_links
        self.title = ""
        self.links: list[dict] = []
        self._parts: list[str] = []
        self._skip_depth = 0
        self._in_title = False
        self._heading_prefix = ""
        self._link_href = ""
        self._link_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "title":
            self._in_title = True
        elif tag in _HEADING_TAGS:
            self._parts.append("\n\n%s " % _HEADING_TAGS[tag])
            self._heading_prefix = _HEADING_TAGS[tag]
        elif tag == "li":
            self._parts.append("\n- ")
        elif tag in _BLOCK_TAGS:
            self._parts.append("\n\n" if tag != "br" else "\n")
        elif tag == "a":
            self._link_href = attr.get("href") or ""
            self._link_text = []

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag == "title":
            self._in_title = False
        elif tag in _HEADING_TAGS:
            self._parts.append("\n")
            self._heading_prefix = ""
        elif tag == "a" and self._link_href:
            text = " ".join("".join(self._link_text).split())
            href = urllib.parse.urljoin(self.base_url, self._link_href)
            if href.startswith(("http://", "https://")) and text:
                if len(self.links) < 100:
                    self.links.append({"text": text[:200], "url": href})
                if self.include_links:
                    self._parts.append(" [%s](%s)" % (text, href))
            self._link_href = ""
            self._link_text = []

    def handle_data(self, data):
        if self._skip_depth:
            return
        if self._in_title:
            self.title += data
            return
        if self._link_href:
            self._link_text.append(data)
        self._parts.append(data)

    def text(self) -> str:
        raw = "".join(self._parts)
        lines = []
        for line in raw.splitlines():
            cleaned = " ".join(line.split())
            if cleaned:
                lines.append(cleaned)
            elif lines and lines[-1] != "":
                lines.append("")
        return "\n".join(lines).strip()


def extract_html(html_text: str, base_url: str,
                 include_links: bool = False) -> dict:
    parser = _TextExtractor(base_url, include_links=include_links)
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        # Malformed HTML still yields whatever was collected.
        pass
    return {
        "title": " ".join(parser.title.split()),
        "text": parser.text(),
        "links": parser.links,
    }


def fetch_url(url: str, options: WebOptions,
              include_links: bool = False,
              timeout_seconds: float | None = None,
              extra_headers: dict | None = None) -> dict:
    """Fetch one URL under the SSRF guard. Raises WebError."""
    if options.network_blocked_reason:
        raise WebError("sandbox_network", options.network_blocked_reason)
    parsed = validate_url(url)
    check_host_allowed(parsed.hostname, options.allow_private,
                       options.resolver)
    timeout = float(timeout_seconds or options.timeout_seconds or 20.0)
    timeout = max(1.0, min(timeout, 60.0))
    headers = {
        "User-Agent": options.user_agent,
        "Accept": "text/html,application/xhtml+xml,text/plain,"
                  "application/json;q=0.9,*/*;q=0.5",
        "Accept-Encoding": "gzip, identity",
    }
    if extra_headers:
        headers.update(extra_headers)
    request = urllib.request.Request(url.strip(), headers=headers,
                                     method="GET")
    redirect_handler = _GuardedRedirectHandler(options)
    opener = urllib.request.build_opener(redirect_handler)
    try:
        with opener.open(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200) or 200)
            final_url = response.geturl()
            content_type = response.headers.get("Content-Type") or ""
            body, truncated = _read_capped(
                response, int(options.max_download_bytes))
    except WebError:
        raise
    except urllib.error.HTTPError as exc:
        # Includes redirect-limit exhaustion (HTTPError with 3xx).
        detail = ""
        try:
            detail = exc.read(2048).decode("utf-8", errors="replace")
        except Exception:
            detail = ""
        if 300 <= exc.code < 400:
            raise WebError(
                "redirect",
                "too many redirects (limit %d) starting at %s"
                % (MAX_REDIRECTS, url), status=exc.code)
        raise WebError(
            "http",
            "HTTP %d from %s%s" % (
                exc.code, url,
                (": " + " ".join(detail.split())[:300]) if detail else ""),
            status=exc.code)
    except (TimeoutError, socket.timeout) as exc:
        raise WebError("timeout",
                       "fetch timed out after %.0fs: %s" % (timeout, url))
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise WebError(
                "timeout",
                "fetch timed out after %.0fs: %s" % (timeout, url))
        raise WebError("network", "fetch failed for %s: %s" % (url, reason))
    except (OSError, ValueError) as exc:
        raise WebError("network", "fetch failed for %s: %s" % (url, exc))

    media_type = content_type.split(";")[0].strip().lower()
    if media_type and media_type not in _TEXT_CONTENT_TYPES \
            and not media_type.startswith("text/"):
        raise WebError(
            "content_type",
            "refusing non-text content type %s from %s; web_fetch "
            "returns readable text only" % (media_type, final_url))
    text = _decode(body, content_type)
    title = ""
    links: list[dict] = []
    if media_type in ("text/html", "application/xhtml+xml") or (
            not media_type and "<html" in text[:4096].lower()):
        extracted = extract_html(text, final_url,
                                 include_links=include_links)
        title = extracted["title"]
        links = extracted["links"]
        text = extracted["text"]
    cap = int(options.max_output_chars)
    output_truncated = truncated
    if len(text) > cap:
        text = text[:cap]
        output_truncated = True
    return {
        "url": url.strip(),
        "final_url": final_url,
        "status": status,
        "content_type": content_type,
        "title": redact_text(title),
        "content": redact_text(text),
        "links": links if include_links else [],
        "redirects": redirect_handler.hops,
        "truncated": output_truncated,
        "bytes_downloaded": len(body),
    }


# -- search providers -------------------------------------------------


def _clean_result(item: dict) -> dict | None:
    if not isinstance(item, dict):
        return None
    url = str(item.get("url") or item.get("link") or item.get("href") or "")
    title = " ".join(str(item.get("title") or "").split())
    snippet = " ".join(str(
        item.get("snippet") or item.get("description")
        or item.get("content") or "").split())
    if not url.startswith(("http://", "https://")) or not title:
        return None
    return {"title": redact_text(title), "url": url,
            "snippet": redact_text(snippet)}


class ApiSearchProvider:
    """Search API endpoint returning JSON results.

    The endpoint URL may contain {query} and {count} placeholders;
    without placeholders, q and count query parameters are appended.
    The API key, when set, goes in an Authorization: Bearer header
    and nowhere else. Accepted JSON shapes: a top-level list, or an
    object with results, or web.results, each item carrying title,
    url (or link), and snippet (or description).
    """

    name = "api"

    def __init__(self, options: WebOptions):
        self.options = options

    def search(self, query: str, max_results: int) -> list[dict]:
        template = self.options.search_api_url.strip()
        if "{query}" in template:
            url = template.replace(
                "{query}", urllib.parse.quote_plus(query)).replace(
                "{count}", str(max_results))
        else:
            separator = "&" if "?" in template else "?"
            url = "%s%s%s" % (template, separator, urllib.parse.urlencode(
                {"q": query, "count": max_results}))
        headers = {"Accept": "application/json"}
        if self.options.search_api_key:
            headers["Authorization"] = "Bearer %s" % self.options.search_api_key
        raw, _status = _fetch_raw(url, self.options,
                                  extra_headers=headers)
        try:
            payload = json.loads(raw)
        except ValueError:
            raise WebError(
                "search_provider",
                "search API at %s did not return JSON; no results "
                "were fabricated" % urllib.parse.urlparse(url).netloc)
        items = None
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict):
            if isinstance(payload.get("results"), list):
                items = payload["results"]
            elif isinstance(payload.get("web"), dict) and isinstance(
                    payload["web"].get("results"), list):
                items = payload["web"]["results"]
        if items is None:
            raise WebError(
                "search_provider",
                "search API response has no results list; no results "
                "were fabricated")
        results = [cleaned for cleaned in
                   (_clean_result(item) for item in items) if cleaned]
        return results[:max_results]


class _SearchResultsParser(HTMLParser):
    """Parse a keyless HTML results page (result__a / result__snippet).

    Also accepts generic result anchors whose class contains
    "result". Redirect-wrapped hrefs (uddg parameter) are unwrapped
    to the real target URL.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results: list[dict] = []
        self._current: dict | None = None
        self._capture: str = ""
        self._buf: list[str] = []

    @staticmethod
    def _unwrap(href: str) -> str:
        parsed = urllib.parse.urlparse(
            urllib.parse.urljoin("https://html.duckduckgo.com/", href))
        params = urllib.parse.parse_qs(parsed.query)
        target = params.get("uddg", [""])[0]
        return target or href

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        classes = (attr.get("class") or "").split()
        if "result__snippet" in classes:
            self._capture = "snippet"
            self._buf = []
        elif tag == "a" and attr.get("href") and (
                "result__a" in classes or any(
                    "result" in name and "snippet" not in name
                    for name in classes)):
            self._current = {"title": "", "url": self._unwrap(
                attr.get("href") or ""), "snippet": ""}
            self.results.append(self._current)
            self._capture = "title"
            self._buf = []

    def handle_endtag(self, tag):
        if self._capture and tag in ("a", "td", "div", "span"):
            text = " ".join("".join(self._buf).split())
            if self._current is not None and text:
                if self._capture == "title" and not self._current["title"]:
                    self._current["title"] = text
                elif self._capture == "snippet":
                    self._current["snippet"] = text
            self._capture = ""
            self._buf = []

    def handle_data(self, data):
        if self._capture:
            self._buf.append(data)


def parse_search_html(html_text: str, max_results: int) -> list[dict]:
    parser = _SearchResultsParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        pass
    results = []
    for item in parser.results:
        cleaned = _clean_result(item)
        if cleaned:
            results.append(cleaned)
    return results[:max_results]


class KeylessHtmlSearchProvider:
    """Keyless fallback: fetch a public HTML search endpoint, parse it.

    If the endpoint blocks the request, rate-limits, serves a
    challenge page, or returns markup with no parseable results,
    search() raises a structured WebError saying exactly that. An
    empty or invented result list is never returned as success.
    """

    name = "keyless_html"

    def __init__(self, options: WebOptions):
        self.options = options

    def search(self, query: str, max_results: int) -> list[dict]:
        template = (self.options.search_url_template.strip()
                    or DEFAULT_SEARCH_URL_TEMPLATE)
        if "{query}" in template:
            url = template.replace(
                "{query}", urllib.parse.quote_plus(query))
        else:
            separator = "&" if "?" in template else "?"
            url = "%s%s%s" % (template, separator,
                              urllib.parse.urlencode({"q": query}))
        host = urllib.parse.urlparse(url).netloc or "search endpoint"
        try:
            raw, status = _fetch_raw(url, self.options)
        except WebError as exc:
            if exc.kind in ("sandbox_network", "ssrf_blocked",
                            "invalid_url"):
                raise
            raise WebError(
                "search_unavailable",
                "keyless search endpoint %s could not be used (%s). "
                "No results were fabricated. Configure "
                "STYX_SEARCH_API_URL (and STYX_SEARCH_API_KEY) for a "
                "search API, or use web_fetch on a known URL."
                % (host, exc), status=exc.status)
        results = parse_search_html(raw, max_results)
        if not results:
            raise WebError(
                "search_unavailable",
                "keyless search endpoint %s returned a page with no "
                "parseable results (blocked, challenged, or markup "
                "changed). No results were fabricated. Configure "
                "STYX_SEARCH_API_URL (and STYX_SEARCH_API_KEY) for a "
                "search API, or use web_fetch on a known URL." % host,
                status=status)
        return results


def _fetch_raw(url: str, options: WebOptions,
               extra_headers: dict | None = None) -> tuple[str, int]:
    """Guarded GET returning (decoded body text, status), no extraction."""
    if options.network_blocked_reason:
        raise WebError("sandbox_network", options.network_blocked_reason)
    parsed = validate_url(url)
    check_host_allowed(parsed.hostname, options.allow_private,
                       options.resolver)
    headers = {
        "User-Agent": options.user_agent,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Encoding": "gzip, identity",
    }
    if extra_headers:
        headers.update(extra_headers)
    request = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(_GuardedRedirectHandler(options))
    timeout = max(1.0, min(float(options.timeout_seconds or 20.0), 60.0))
    try:
        with opener.open(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200) or 200)
            content_type = response.headers.get("Content-Type") or ""
            body, _truncated = _read_capped(
                response, int(options.max_download_bytes))
    except urllib.error.HTTPError as exc:
        raise WebError("http", "HTTP %d from %s" % (exc.code, url),
                       status=exc.code)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise WebError("network", "fetch failed for %s: %s" % (url, exc))
    return _decode(body, content_type), status


def choose_search_provider(options: WebOptions):
    if options.search_api_url.strip():
        return ApiSearchProvider(options)
    return KeylessHtmlSearchProvider(options)


def web_options_from_config(config, network_blocked_reason: str = "") -> WebOptions:
    """Build options from StyxConfig plus environment-only secrets."""
    key_env = str(getattr(config, "search_api_key_env", "")
                  or "STYX_SEARCH_API_KEY")
    return WebOptions(
        max_output_chars=int(getattr(config, "max_output_chars", 20000)
                             or 20000),
        allow_private=bool(getattr(config, "web_allow_private", False)),
        network_blocked_reason=network_blocked_reason,
        search_api_url=str(getattr(config, "search_api_url", "") or ""),
        search_api_key=os.environ.get(key_env, ""),
        search_url_template=str(
            getattr(config, "search_url_template", "") or ""),
    )


# -- tools ------------------------------------------------------------


def _check_args(args: dict, allowed: set, required: tuple) -> None:
    if not isinstance(args, dict):
        raise ValueError("args must be an object")
    unknown = sorted(set(args) - allowed)
    if unknown:
        raise ValueError("unknown argument(s): %s" % ", ".join(unknown))
    for name in required:
        if name not in args:
            raise ValueError("%s is required" % name)


class _WebTool(Tool):
    def __init__(self, options: WebOptions | None = None):
        self.options = options or WebOptions()

    def network_blocked_reason(self) -> str:
        return self.options.network_blocked_reason

    def _error_result(self, exc: WebError) -> ToolResult:
        return ToolResult(False, {"error_detail": exc.to_dict()}, str(exc))


class WebFetchTool(_WebTool):
    name = "web_fetch"
    description = (
        "Fetch one http(s) URL and return its readable text (title, "
        "headings, body; navigation and scripts stripped). Needs "
        "exact approval unless a WebFetch(domain) allow rule covers "
        "the host. Private and metadata addresses are blocked.")

    def __init__(self, options: WebOptions | None = None):
        super().__init__(options)
        self.definition = ToolDefinition(
            name=self.name,
            description=self.description,
            input_schema={
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "include_links": {"type": "boolean"},
                    "timeout_seconds": {"type": "number", "minimum": 1,
                                        "maximum": 60},
                },
                "required": ["url"],
                "additionalProperties": False,
            },
            tool_class="external",
            risk_level="medium",
            timeout_seconds=float(self.options.timeout_seconds),
            output_cap=int(self.options.max_output_chars),
            parallel_safe=False,
            plan_mode_safe=True,
            subagent_inheritable=True,
        )

    def validate(self, args: dict) -> None:
        _check_args(args, {"url", "include_links", "timeout_seconds"},
                    ("url",))
        if not isinstance(args["url"], str) or not args["url"].strip():
            raise ValueError("url must be a non-empty string")
        if "include_links" in args and not isinstance(
                args["include_links"], bool):
            raise ValueError("include_links must be a boolean")
        if "timeout_seconds" in args:
            value = args["timeout_seconds"]
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not 1 <= value <= 60:
                raise ValueError(
                    "timeout_seconds must be a number between 1 and 60")
        try:
            validate_url(args["url"])
        except WebError as exc:
            raise ValueError(str(exc))

    def execute(self, args: dict) -> ToolResult:
        try:
            self.validate(args)
        except ValueError as exc:
            return ToolResult(False, {}, str(exc))
        try:
            data = fetch_url(
                args["url"], self.options,
                include_links=bool(args.get("include_links", False)),
                timeout_seconds=args.get("timeout_seconds"))
        except WebError as exc:
            return self._error_result(exc)
        return ToolResult(True, data, "")


class WebSearchTool(_WebTool):
    name = "web_search"
    description = (
        "Search the web for a query and return result titles, URLs, "
        "and snippets. Needs exact approval unless a "
        "WebSearch(pattern) allow rule covers the query. Uses the "
        "configured search API, or a keyless HTML endpoint that "
        "fails honestly when blocked. Results are never invented.")

    def __init__(self, options: WebOptions | None = None,
                 provider=None):
        super().__init__(options)
        self.provider = provider
        self.definition = ToolDefinition(
            name=self.name,
            description=self.description,
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "max_results": {"type": "integer", "minimum": 1,
                                    "maximum": 20},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            tool_class="external",
            risk_level="medium",
            timeout_seconds=float(self.options.timeout_seconds),
            output_cap=int(self.options.max_output_chars),
            parallel_safe=False,
            plan_mode_safe=True,
            subagent_inheritable=True,
        )

    def validate(self, args: dict) -> None:
        _check_args(args, {"query", "max_results"}, ("query",))
        if not isinstance(args["query"], str) or not args["query"].strip():
            raise ValueError("query must be a non-empty string")
        if len(args["query"]) > 500:
            raise ValueError("query must be at most 500 characters")
        if "max_results" in args:
            value = args["max_results"]
            if isinstance(value, bool) or not isinstance(value, int) \
                    or not 1 <= value <= 20:
                raise ValueError(
                    "max_results must be an integer between 1 and 20")

    def execute(self, args: dict) -> ToolResult:
        try:
            self.validate(args)
        except ValueError as exc:
            return ToolResult(False, {}, str(exc))
        if self.options.network_blocked_reason:
            return self._error_result(WebError(
                "sandbox_network", self.options.network_blocked_reason))
        provider = self.provider or choose_search_provider(self.options)
        query = args["query"].strip()
        max_results = int(args.get("max_results") or 8)
        try:
            results = provider.search(query, max_results)
        except WebError as exc:
            return self._error_result(exc)
        except Exception as exc:
            return self._error_result(WebError(
                "search_unavailable",
                "search provider %s failed: %s. No results were "
                "fabricated." % (getattr(provider, "name", "unknown"),
                                 redact_text(str(exc)))))
        lines = []
        for index, item in enumerate(results, 1):
            lines.append("%d. %s\n   %s%s" % (
                index, item["title"], item["url"],
                ("\n   " + item["snippet"]) if item.get("snippet") else ""))
        output = "\n".join(lines)
        cap = int(self.options.max_output_chars)
        truncated = len(output) > cap
        return ToolResult(True, {
            "query": query,
            "provider": getattr(provider, "name", "unknown"),
            "results": results,
            "output": redact_text(output[:cap]),
            "truncated": truncated,
        }, "")
