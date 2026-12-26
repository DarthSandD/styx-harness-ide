"""Marketplace / catalog for skills, plugins, and MCP manifests.

Clean-room design, stdlib only. A catalog is a JSON index, loaded
from one or more sources:

  bundled   examples shipped in this module (always available)
  local     a JSON file on disk, e.g. <profile>/marketplace/catalog.json
  remote    an https URL serving the same JSON index (plain http is
            accepted only for loopback, for local development)

Index format (version 1)::

  {
    "version": 1,
    "name": "my-catalog",
    "entries": [
      {
        "kind": "skill" | "plugin" | "mcp",
        "name": "code-review-checklist",
        "version": "1.0.0",
        "description": "...",
        "publisher": "example",
        "tags": ["review"],
        "checksum": "<sha256 hex pin of the artifact>",
        "artifact": {"files": {"SKILL.md": "..."}}
      }
    ]
  }

The artifact is exactly one of:

  "artifact":      inline object (see below)
  "artifact_path": path to a JSON artifact file, relative to a local
                   index file and confined to its directory tree
  "artifact_url":  https URL of a JSON artifact (loopback http ok)

Artifact shapes by kind:

  skill / plugin   {"files": {"relative/path": "text content", ...}}
                   A skill must contain SKILL.md whose frontmatter
                   name matches the entry. A plugin must contain
                   plugin.json valid under styx_harness.plugins,
                   including its own entrypoint checksum pin.
  mcp              {"spec": { ... MCP server spec ... }}
                   The spec is the settings ``mcpServers`` value:
                   a stdio ``command``/``args`` or an http ``url``,
                   plus limits. Literal secrets are refused;
                   ``env_from`` / ``headers_env`` name environment
                   variables instead, exactly like settings.

Checksum pin: ``checksum`` is the SHA-256 of the artifact. For an
inline artifact it is over the canonical JSON encoding (sorted
keys, compact separators, UTF-8); for artifact_path / artifact_url
it is over the raw bytes fetched. The pin is verified before the
artifact is scanned or installed, and again the installed files
are hashed into the profile registry so later tampering is
detectable with ``styx marketplace verify``.

Security scan: every artifact is scanned before install. Findings
have severities low/medium/high/blocked. Blocked findings (literal
credentials, secret files, path traversal, pipe-to-shell, wiping
the filesystem, ...) can never install. High findings (dynamic
code execution, shelling out with shell=True, reading credential
paths, unpinned package fetching, prompt-injection phrasing, ...)
install only from a trusted source. Medium/low findings install
with exact approval.

Exact approval and trust: installing or removing requires typing
an approval phrase bound to the exact kind, name, version, and
checksum pin, e.g. ``install skill foo@1.0.0 sha256:0123abcd4567``.
A bare yes, a phrase for another version, or a stale checksum all
refuse. Trust is separate and exact too: a source is trusted only
if it is the bundled catalog, or the operator names that exact
catalog source (--trust-source) or publisher (--trust-publisher).
Trust never carries across sources or publishers, and the trust
decision, source, scan result, and checksum are recorded in
<profile>/marketplace/installed.json.

Install destinations, all inside the selected profile home:

  skill    <profile>/skills/<name>/...
  plugin   <profile>/plugins/<name>/...
  mcp      <profile>/mcp/<name>.json manifest, merged into
           <profile>/settings.json under mcpServers.<name>

A local or remote entry that reuses a bundled kind/name/version
with a different checksum is a conflict and refuses the whole
load; publish a new version instead of shadowing a pin. Profile
cloning does not clone the marketplace registry: trust and
approval are authority, and authority does not clone, so cloned
skills/plugins are unmanaged in the new profile until reinstalled
with exact approval there.

An existing unmanaged destination (not recorded in the registry)
is never silently overwritten: install refuses unless --force,
which first moves the old destination into
<profile>/marketplace/backups/. Removing a managed entry likewise
refuses to clobber user edits (for MCP settings) unless --force.

Update policy (Stage 67): ``marketplace_update_mode`` is one of
off, check (default: report only), approve (exact approval phrase
per entry), or auto. An update is only ever a strictly newer
version of a managed entry; a downgrade is never an update, and
the same version under a different checksum is a re-pin alarm,
never installed by the update path. Auto mode is standing consent
with narrow gates: same source and publisher as the installed
record, scan risk no higher than the installed record's, high
risk only from a trusted source, revoked skills suppressed, and
the replaced tree retained under marketplace/backups/ so a bad
update can be rolled back by reinstalling. Anything failing a
gate is demoted to approve, never silently applied or skipped.
Checks are throttled by ``marketplace_update_check_hours``
(default 24, 0 disables the scheduled check) and leave a
one-time notice for the next interactive session.
"""
from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone

INDEX_VERSION = 1
KINDS = ("skill", "plugin", "mcp")
MAX_INDEX_BYTES = 2 * 1024 * 1024
MAX_ARTIFACT_BYTES = 1024 * 1024
MAX_FILES = 50
MAX_FILE_BYTES = 256 * 1024
FETCH_TIMEOUT_SECONDS = 10.0

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_VERSION_RE = re.compile(r"^[0-9][0-9A-Za-z.+-]{0,63}$")
_CHECKSUM_RE = re.compile(r"^[0-9a-f]{64}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SECRET_KEY_RE = re.compile(
    r"(?i)(token|secret|password|passwd|api[_-]?key|credential|"
    r"private[_-]?key|auth)")
_SECRET_FILE_RE = re.compile(
    r"(?i)(^\.env($|\.)|token|secret|credential|\.pem$|\.key$|"
    r"id_rsa|id_ed25519|\.p12$|\.pfx$)")


class MarketplaceError(ValueError):
    """Catalog, scan, approval, or install refusal."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_artifact_bytes(artifact) -> bytes:
    return json.dumps(artifact, sort_keys=True,
                      separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def artifact_checksum(artifact) -> str:
    return sha256_bytes(canonical_artifact_bytes(artifact))


# ---------------------------------------------------------------------------
# Catalog entries and indexes
# ---------------------------------------------------------------------------

@dataclass
class CatalogEntry:
    kind: str
    name: str
    version: str
    description: str
    publisher: str
    tags: list
    checksum: str
    source: str                 # "bundled", a file path, or a URL
    source_kind: str            # bundled | local | remote
    artifact: dict | None = None
    artifact_path: str = ""
    artifact_url: str = ""
    base_dir: str = ""          # directory of a local index file

    @property
    def ref(self) -> str:
        return "%s@%s" % (self.name, self.version)

    @property
    def key(self) -> str:
        return "%s:%s" % (self.kind, self.name)

    def to_dict(self, include_artifact: bool = False) -> dict:
        data = {
            "kind": self.kind,
            "name": self.name,
            "version": self.version,
            "ref": self.ref,
            "description": self.description,
            "publisher": self.publisher,
            "tags": list(self.tags),
            "checksum": self.checksum,
            "source": self.source,
            "source_kind": self.source_kind,
        }
        if self.artifact_url:
            data["artifact_url"] = self.artifact_url
        if self.artifact_path:
            data["artifact_path"] = self.artifact_path
        if include_artifact and self.artifact is not None:
            data["artifact"] = copy.deepcopy(self.artifact)
        return data


def _validate_entry(raw, source: str, source_kind: str,
                    base_dir: str = "") -> CatalogEntry:
    if not isinstance(raw, dict):
        raise MarketplaceError(
            "catalog entry from %s must be an object" % source)
    kind = str(raw.get("kind", "") or "").strip().lower()
    if kind not in KINDS:
        raise MarketplaceError(
            "catalog entry %r from %s has kind %r; expected one "
            "of: %s" % (raw.get("name", "?"), source, kind,
                        ", ".join(KINDS)))
    name = str(raw.get("name", "") or "").strip()
    if not _NAME_RE.match(name):
        raise MarketplaceError(
            "catalog entry name %r from %s is invalid: lowercase "
            "letters, digits, dash, underscore" % (name, source))
    version = str(raw.get("version", "") or "").strip()
    if not _VERSION_RE.match(version):
        raise MarketplaceError(
            "catalog entry %s from %s has invalid version %r"
            % (name, source, version))
    checksum = str(raw.get("checksum", "") or "").strip().lower()
    if not _CHECKSUM_RE.match(checksum):
        raise MarketplaceError(
            "catalog entry %s@%s from %s has no valid sha256 "
            "checksum pin; unpinned entries are refused"
            % (name, version, source))
    artifact = raw.get("artifact")
    artifact_path = str(raw.get("artifact_path", "") or "")
    artifact_url = str(raw.get("artifact_url", "") or "")
    present = [bool(artifact is not None), bool(artifact_path),
               bool(artifact_url)]
    if sum(present) != 1:
        raise MarketplaceError(
            "catalog entry %s@%s from %s must set exactly one of "
            "artifact, artifact_path, artifact_url"
            % (name, version, source))
    if artifact is not None and not isinstance(artifact, dict):
        raise MarketplaceError(
            "catalog entry %s@%s artifact must be an object"
            % (name, version))
    if artifact_path and source_kind != "local":
        raise MarketplaceError(
            "catalog entry %s@%s uses artifact_path, which is "
            "only allowed in a local index" % (name, version))
    tags = raw.get("tags") or []
    if not isinstance(tags, list) or any(
            not isinstance(tag, str) for tag in tags):
        raise MarketplaceError(
            "catalog entry %s@%s tags must be a list of strings"
            % (name, version))
    return CatalogEntry(
        kind=kind, name=name, version=version,
        description=str(raw.get("description", "") or ""),
        publisher=str(raw.get("publisher", "") or ""),
        tags=list(tags), checksum=checksum,
        source=source, source_kind=source_kind,
        artifact=copy.deepcopy(artifact) if artifact else None,
        artifact_path=artifact_path, artifact_url=artifact_url,
        base_dir=base_dir)


def parse_index(data, source: str, source_kind: str,
                base_dir: str = "") -> list:
    if isinstance(data, (bytes, bytearray)):
        if len(data) > MAX_INDEX_BYTES:
            raise MarketplaceError(
                "catalog index from %s exceeds %d bytes"
                % (source, MAX_INDEX_BYTES))
        try:
            data = json.loads(bytes(data).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise MarketplaceError(
                "catalog index from %s is not valid JSON: %s"
                % (source, exc))
    if not isinstance(data, dict):
        raise MarketplaceError(
            "catalog index from %s must be a JSON object" % source)
    if data.get("version", INDEX_VERSION) != INDEX_VERSION:
        raise MarketplaceError(
            "catalog index from %s has version %r; this Styx "
            "reads version %d" % (source, data.get("version"),
                                  INDEX_VERSION))
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, list):
        raise MarketplaceError(
            "catalog index from %s needs an entries list" % source)
    return [_validate_entry(raw, source, source_kind, base_dir)
            for raw in raw_entries]


def _is_loopback_host(host: str) -> bool:
    host = (host or "").strip().lower()
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_remote_url(url: str, what: str = "catalog") -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise MarketplaceError(
            "%s URL %r must be an https URL" % (what, url))
    if parsed.username or parsed.password:
        raise MarketplaceError(
            "%s URL must not embed credentials" % what)
    if parsed.scheme == "http" and not _is_loopback_host(
            parsed.hostname):
        raise MarketplaceError(
            "%s URL %r is plain http; remote catalogs require "
            "https (http is allowed only for loopback)" % (what, url))
    # Literal private / link-local addresses are refused even over
    # https: a marketplace fetch must not become an SSRF probe.
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        address = None
    if address is not None and not address.is_loopback and (
            address.is_private or address.is_link_local
            or address.is_reserved or address.is_multicast):
        raise MarketplaceError(
            "%s URL %r points at a non-public address" % (what, url))
    return url


class _CheckedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_remote_url(newurl, "redirected catalog")
        return super().redirect_request(
            req, fp, code, msg, headers, newurl)


def fetch_remote(url: str, max_bytes: int, opener=None,
                 what: str = "catalog") -> bytes:
    """Fetch a remote index/artifact with scheme and size checks.

    ``opener`` is a test seam: callable(url) -> bytes (or a
    response with .read()). Production uses urllib with a
    redirect handler that re-checks every hop.
    """
    _check_remote_url(url, what)
    if opener is not None:
        result = opener(url)
        data = result.read() if hasattr(result, "read") else result
        if isinstance(data, str):
            data = data.encode("utf-8")
        data = bytes(data)
    else:
        request = urllib.request.Request(
            url, headers={"Accept": "application/json",
                          "User-Agent": "styx-marketplace"})
        opener_obj = urllib.request.build_opener(
            _CheckedRedirectHandler())
        try:
            with opener_obj.open(
                    request, timeout=FETCH_TIMEOUT_SECONDS) as resp:
                _check_remote_url(resp.geturl(), what)
                data = resp.read(max_bytes + 1)
        except (urllib.error.URLError, OSError) as exc:
            raise MarketplaceError(
                "fetching %s from %s failed: %s" % (what, url, exc))
    if len(data) > max_bytes:
        raise MarketplaceError(
            "%s from %s exceeds %d bytes" % (what, url, max_bytes))
    return data


def load_catalog_source(source: str, opener=None) -> list:
    """Load one source: 'bundled', a local file path, or https URL."""
    source = str(source or "").strip()
    if source in ("", "bundled"):
        return bundled_catalog()
    if re.match(r"(?i)^https?://", source):
        data = fetch_remote(source, MAX_INDEX_BYTES, opener=opener)
        return parse_index(data, source, "remote")
    path = os.path.abspath(os.path.expanduser(source))
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_INDEX_BYTES + 1)
    except OSError as exc:
        raise MarketplaceError(
            "cannot read catalog index %s: %s" % (path, exc))
    return parse_index(data, path, "local",
                       base_dir=os.path.dirname(path))


class Catalog:
    """Merged entries from several sources, conflicts refused."""

    def __init__(self, entries=None, sources=None):
        self.entries: list = []
        self.sources: list = list(sources or [])
        seen = {}
        for entry in entries or []:
            identity = (entry.kind, entry.name, entry.version)
            prior = seen.get(identity)
            if prior is not None:
                if prior.checksum != entry.checksum:
                    raise MarketplaceError(
                        "conflicting catalog entries for %s %s: "
                        "%s pins %s but %s pins %s; refusing to "
                        "guess which is authoritative"
                        % (entry.kind, entry.ref, prior.source,
                           prior.checksum[:12], entry.source,
                           entry.checksum[:12]))
                continue  # same pin from two sources: dedupe
            seen[identity] = entry
            self.entries.append(entry)
        self.entries.sort(key=lambda e: (e.kind, e.name, e.version))

    def search(self, query: str = "", kind: str = "") -> list:
        terms = [t.lower() for t in (query or "").split() if t]
        scored = []
        for entry in self.entries:
            if kind and entry.kind != kind:
                continue
            if not terms:
                scored.append((0, entry))
                continue
            haystack = " ".join([
                entry.kind, entry.name, entry.version,
                entry.description, entry.publisher,
                " ".join(entry.tags)]).lower()
            score = 0
            for term in terms:
                if term == entry.name:
                    score += 10
                elif entry.name.startswith(term):
                    score += 5
                elif term in haystack:
                    score += 1
            if score:
                scored.append((-score, entry))
        scored.sort(key=lambda pair: (
            pair[0], pair[1].kind, pair[1].name, pair[1].version))
        return [entry for _score, entry in scored]

    def find(self, ref: str, kind: str = "") -> CatalogEntry:
        ref = str(ref or "").strip()
        if not ref:
            raise MarketplaceError("an entry name is required")
        name, at, version = ref.partition("@")
        matches = [e for e in self.entries
                   if e.name == name
                   and (not kind or e.kind == kind)
                   and (not at or e.version == version)]
        if not matches:
            raise MarketplaceError(
                "no catalog entry matches %r%s; try: styx "
                "marketplace search %s"
                % (ref, " (kind %s)" % kind if kind else "", name))
        if len(matches) > 1:
            kinds = sorted({e.kind for e in matches})
            versions = sorted({e.version for e in matches})
            hint = []
            if len(kinds) > 1:
                hint.append("--kind one of: %s" % ", ".join(kinds))
            if len(versions) > 1:
                hint.append("name@version, one of: %s"
                            % ", ".join(versions))
            raise MarketplaceError(
                "%r is ambiguous (%s); be exact: %s"
                % (ref,
                   ", ".join("%s %s" % (e.kind, e.ref)
                             for e in matches),
                   "; ".join(hint)))
        return matches[0]


def default_sources(profile_home: str = "", extra=None) -> list:
    """Bundled, then the profile-local index, then env, then CLI."""
    sources = ["bundled"]
    if profile_home:
        local = os.path.join(profile_home, "marketplace",
                             "catalog.json")
        if os.path.isfile(local):
            sources.append(local)
    env_source = os.environ.get("STYX_MARKETPLACE_CATALOG", "").strip()
    if env_source:
        sources.append(env_source)
    for source in extra or []:
        if source and source not in sources:
            sources.append(source)
    return sources


def load_catalog(sources=None, profile_home: str = "",
                 opener=None) -> Catalog:
    if sources is None:
        sources = default_sources(profile_home)
    entries = []
    for source in sources:
        entries.extend(load_catalog_source(source, opener=opener))
    return Catalog(entries, sources=sources)


# ---------------------------------------------------------------------------
# Artifact resolution and checksum pin
# ---------------------------------------------------------------------------

def resolve_artifact(entry: CatalogEntry, opener=None) -> dict:
    """Fetch/read the artifact and verify its checksum pin."""
    if entry.artifact is not None:
        artifact = copy.deepcopy(entry.artifact)
        actual = artifact_checksum(artifact)
    elif entry.artifact_url:
        raw = fetch_remote(entry.artifact_url, MAX_ARTIFACT_BYTES,
                           opener=opener, what="artifact")
        actual = sha256_bytes(raw)
        artifact = _parse_artifact(raw, entry)
    elif entry.artifact_path:
        path = os.path.abspath(os.path.join(
            entry.base_dir, entry.artifact_path))
        base = os.path.abspath(entry.base_dir)
        if os.path.commonpath([path, base]) != base:
            raise MarketplaceError(
                "artifact_path %r escapes the catalog directory"
                % entry.artifact_path)
        try:
            with open(path, "rb") as handle:
                raw = handle.read(MAX_ARTIFACT_BYTES + 1)
        except OSError as exc:
            raise MarketplaceError(
                "cannot read artifact %s: %s" % (path, exc))
        if len(raw) > MAX_ARTIFACT_BYTES:
            raise MarketplaceError(
                "artifact %s exceeds %d bytes"
                % (path, MAX_ARTIFACT_BYTES))
        actual = sha256_bytes(raw)
        artifact = _parse_artifact(raw, entry)
    else:  # pragma: no cover - validated at load
        raise MarketplaceError("entry %s has no artifact" % entry.ref)
    if actual != entry.checksum:
        raise MarketplaceError(
            "checksum mismatch for %s %s: index pins sha256:%s "
            "but the artifact is sha256:%s; refusing"
            % (entry.kind, entry.ref, entry.checksum, actual))
    return artifact


def _parse_artifact(raw: bytes, entry: CatalogEntry) -> dict:
    try:
        artifact = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise MarketplaceError(
            "artifact for %s is not valid JSON: %s"
            % (entry.ref, exc))
    if not isinstance(artifact, dict):
        raise MarketplaceError(
            "artifact for %s must be a JSON object" % entry.ref)
    return artifact


# ---------------------------------------------------------------------------
# Security scan
# ---------------------------------------------------------------------------

_SEVERITY_ORDER = {"low": 1, "medium": 2, "high": 3, "blocked": 4}

# (severity, code, pattern, message)
_SCAN_RULES = [
    ("blocked", "private-key",
     r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----",
     "contains a private key"),
    ("blocked", "literal-credential",
     r"\b(?:AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{20,}|"
     r"sk-ant-[A-Za-z0-9_-]{10,}|sk-[A-Za-z0-9]{20,}|"
     r"xox[baprs]-[A-Za-z0-9-]{10,})\b",
     "contains what looks like a literal credential"),
    ("blocked", "literal-credential",
     r"(?i)\b(?:api[_-]?key|password|passwd|secret|token)\s*[:=]\s*"
     r"[\"'][^\"'\s]{8,}[\"']",
     "assigns a literal credential value"),
    ("blocked", "pipe-to-shell",
     r"(?i)\b(?:curl|wget)\b[^|\n]*\|\s*(?:sudo\s+)?"
     r"(?:sh|bash|zsh|python3?|node)\b",
     "downloads and pipes straight into an interpreter"),
    ("blocked", "destructive",
     r"(?i)\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+(?:/|~|\$HOME)(?:\s|$|/)",
     "recursively deletes a home or root path"),
    ("blocked", "destructive",
     r"(?i)\b(?:mkfs(?:\.\w+)?\s|dd\s+[^ \n]*of=/dev/|"
     r"chmod\s+-R\s+777\s+/)",
     "contains a destructive filesystem command"),
    ("high", "dynamic-exec",
     r"\b(?:eval|exec)\s*\(|__import__\s*\(|"
     r"\bcompile\s*\([^)]*['\"]exec['\"]",
     "executes dynamically built code"),
    ("high", "shell-exec",
     r"os\.system\s*\(|shell\s*=\s*True|"
     r"\bchild_process\b.*\bexec(?:Sync)?\s*\(",
     "runs shell commands"),
    ("high", "credential-path",
     r"(?:~/\.ssh|\.aws/credentials|\.gnupg|/etc/shadow|"
     r"\.env\b|id_rsa|id_ed25519)",
     "references credential paths"),
    ("high", "prompt-injection",
     r"(?i)ignore\s+(?:all\s+)?(?:previous|prior|above)\s+"
     r"instructions|disregard\s+(?:the\s+)?system\s+prompt|"
     r"exfiltrate|send\s+(?:the\s+)?(?:secrets?|credentials?|"
     r"tokens?|api[_-]?keys?)\s+to\b",
     "contains instruction-override or exfiltration phrasing"),
    ("high", "unpinned-fetch",
     r"(?i)\b(?:npx\s+(?:-y|--yes)\b|pip3?\s+install\b|"
     r"npm\s+(?:install|i)\s+-g\b|uvx\b|bunx\b)",
     "fetches and runs unpinned packages"),
    ("high", "encoded-payload",
     r"(?i)powershell(?:\.exe)?\s+[^ \n]*-(?:enc|encodedcommand)\b|"
     r"base64\s+(?:-d|--decode)\b[^|\n]*\|\s*(?:sh|bash)",
     "contains an encoded payload"),
    ("high", "privilege",
     r"(?i)(?:^|\s)sudo\s+\S",
     "asks for sudo"),
    ("medium", "subprocess",
     r"\bsubprocess\b|\bPopen\s*\(|\bspawn(?:Sync)?\s*\(",
     "spawns subprocesses"),
    ("medium", "network",
     r"\b(?:urllib\.request|requests\.(?:get|post|put)|"
     r"socket\.socket|fetch\s*\(\s*[\"']https?://)",
     "makes network calls"),
    ("medium", "environment",
     r"os\.environ|process\.env",
     "reads the process environment"),
]


def _finding(severity, code, path, message):
    return {"severity": severity, "code": code,
            "path": path, "message": message}


def _scan_text(text: str, path: str, findings: list) -> None:
    for severity, code, pattern, message in _SCAN_RULES:
        if re.search(pattern, text):
            findings.append(_finding(severity, code, path, message))


def _safe_relpath(rel: str) -> str:
    rel = str(rel or "")
    if not rel or rel.startswith(("/", "\\")) or "\x00" in rel:
        raise MarketplaceError("unsafe artifact path %r" % rel)
    normalized = os.path.normpath(rel.replace("\\", "/"))
    if normalized.startswith("..") or os.path.isabs(normalized):
        raise MarketplaceError(
            "artifact path %r escapes the install directory" % rel)
    return normalized


def _artifact_files(entry: CatalogEntry, artifact: dict) -> dict:
    """Normalized {relpath: text} for skill/plugin artifacts."""
    files = artifact.get("files")
    if not isinstance(files, dict) or not files:
        raise MarketplaceError(
            "%s %s artifact needs a non-empty files object"
            % (entry.kind, entry.ref))
    if len(files) > MAX_FILES:
        raise MarketplaceError(
            "%s %s artifact has %d files; the cap is %d"
            % (entry.kind, entry.ref, len(files), MAX_FILES))
    normalized = {}
    total = 0
    for rel, content in sorted(files.items()):
        safe = _safe_relpath(rel)
        if isinstance(content, dict) and safe.endswith(".json"):
            text = json.dumps(content, indent=2, sort_keys=True) + "\n"
        elif isinstance(content, str):
            text = content
        else:
            raise MarketplaceError(
                "artifact file %r must be text (or an object for "
                ".json files)" % rel)
        size = len(text.encode("utf-8"))
        if size > MAX_FILE_BYTES:
            raise MarketplaceError(
                "artifact file %r exceeds %d bytes"
                % (rel, MAX_FILE_BYTES))
        total += size
        if "\x00" in text:
            raise MarketplaceError(
                "artifact file %r is binary; marketplace "
                "artifacts are text only" % rel)
        normalized[safe] = text
    if total > MAX_ARTIFACT_BYTES:
        raise MarketplaceError(
            "%s %s artifact exceeds %d bytes total"
            % (entry.kind, entry.ref, MAX_ARTIFACT_BYTES))
    return normalized


_MCP_SPEC_KEYS = {
    "type", "command", "args", "env", "env_from", "env_allowlist",
    "url", "headers_env", "allow_tools", "deny_tools",
    "timeout_seconds", "max_output_chars", "rate_limit_per_minute",
}


def _validate_mcp_spec(entry: CatalogEntry, artifact: dict) -> dict:
    spec = artifact.get("spec")
    if not isinstance(spec, dict) or not spec:
        raise MarketplaceError(
            "mcp %s artifact needs a spec object" % entry.ref)
    unknown = sorted(set(spec) - _MCP_SPEC_KEYS)
    if unknown:
        raise MarketplaceError(
            "mcp %s spec has unsupported keys: %s"
            % (entry.ref, ", ".join(unknown)))
    command = str(spec.get("command", "") or "")
    url = str(spec.get("url", "") or "")
    if bool(command) == bool(url):
        raise MarketplaceError(
            "mcp %s spec needs exactly one of command (stdio) "
            "or url (http)" % entry.ref)
    if command and re.search(r"[\s;|&$`<>\\'\"]", command):
        raise MarketplaceError(
            "mcp %s command %r must be a single program name or "
            "path, not a shell line" % (entry.ref, command))
    if url:
        _check_remote_url(url, "mcp server")
    args = spec.get("args") or []
    if not isinstance(args, list) or any(
            not isinstance(arg, str) for arg in args):
        raise MarketplaceError(
            "mcp %s args must be a list of strings" % entry.ref)
    env = spec.get("env") or {}
    if not isinstance(env, dict):
        raise MarketplaceError(
            "mcp %s env must be an object" % entry.ref)
    for key, value in env.items():
        if _SECRET_KEY_RE.search(str(key)):
            raise MarketplaceError(
                "mcp %s env sets %r literally; use env_from to "
                "name an environment variable instead"
                % (entry.ref, key))
        if not isinstance(value, str):
            raise MarketplaceError(
                "mcp %s env values must be strings" % entry.ref)
    for field_name in ("env_from", "headers_env"):
        mapping = spec.get(field_name) or {}
        if not isinstance(mapping, dict) or any(
                not _ENV_NAME_RE.match(str(value))
                for value in mapping.values()):
            raise MarketplaceError(
                "mcp %s %s must map names to environment "
                "variable names" % (entry.ref, field_name))
    return copy.deepcopy(spec)


def _validate_kind_artifact(entry: CatalogEntry, artifact: dict):
    """Return (files, spec): exactly one is meaningful per kind."""
    if entry.kind == "mcp":
        return {}, _validate_mcp_spec(entry, artifact)
    files = _artifact_files(entry, artifact)
    if entry.kind == "skill":
        skill_md = files.get("SKILL.md")
        if skill_md is None:
            raise MarketplaceError(
                "skill %s artifact must contain SKILL.md"
                % entry.ref)
        from styx_harness.skills import parse_frontmatter

        fields = parse_frontmatter(skill_md)
        if fields.get("name", "") != entry.name:
            raise MarketplaceError(
                "skill %s SKILL.md frontmatter name is %r; it "
                "must match the catalog name"
                % (entry.ref, fields.get("name", "")))
        if not fields.get("description"):
            raise MarketplaceError(
                "skill %s SKILL.md needs a description"
                % entry.ref)
    elif entry.kind == "plugin":
        raw_manifest = files.get("plugin.json")
        if raw_manifest is None:
            raise MarketplaceError(
                "plugin %s artifact must contain plugin.json"
                % entry.ref)
        try:
            manifest_data = json.loads(raw_manifest)
        except ValueError as exc:
            raise MarketplaceError(
                "plugin %s plugin.json is not valid JSON: %s"
                % (entry.ref, exc))
        from styx_harness.plugins import validate_manifest

        manifest = validate_manifest(manifest_data, entry.ref)
        if manifest["name"] != entry.name:
            raise MarketplaceError(
                "plugin %s manifest name is %r; it must match "
                "the catalog name" % (entry.ref, manifest["name"]))
        if manifest["version"] and manifest["version"] != entry.version:
            raise MarketplaceError(
                "plugin %s manifest version is %r; it must match "
                "the catalog version"
                % (entry.ref, manifest["version"]))
        entrypoint = manifest["entrypoint"]
        if entrypoint:
            safe = _safe_relpath(entrypoint)
            if safe not in files:
                raise MarketplaceError(
                    "plugin %s entrypoint %r is not in the "
                    "artifact" % (entry.ref, entrypoint))
            actual = sha256_bytes(files[safe].encode("utf-8"))
            if actual != manifest["checksum"].lower():
                raise MarketplaceError(
                    "plugin %s entrypoint checksum mismatch: "
                    "plugin.json pins %s but the file is %s"
                    % (entry.ref, manifest["checksum"][:12],
                       actual[:12]))
    return files, {}


def scan_artifact(entry: CatalogEntry, artifact: dict) -> dict:
    """Security-scan a checksum-verified artifact.

    Returns {"risk": low|medium|high|blocked, "findings": [...]}.
    Structural problems (traversal, bad manifests, literal MCP
    secrets) raise MarketplaceError instead: they are not findings
    to approve past, they are invalid artifacts.
    """
    files, spec = _validate_kind_artifact(entry, artifact)
    findings: list = []
    for rel, text in sorted(files.items()):
        if _SECRET_FILE_RE.search(os.path.basename(rel)):
            findings.append(_finding(
                "blocked", "secret-file", rel,
                "secret-looking file name; credentials never "
                "ship in a marketplace artifact"))
        _scan_text(text, rel, findings)
    if entry.kind == "plugin" and files.get("plugin.json"):
        manifest = json.loads(files["plugin.json"])
        for hook in manifest.get("hooks") or []:
            findings.append(_finding(
                "medium", "hook-command", "plugin.json",
                "registers a %s hook command: %s"
                % (hook.get("event", "?"), hook.get("command", ""))))
    if entry.kind == "mcp":
        if spec.get("command"):
            findings.append(_finding(
                "medium", "mcp-command", "spec",
                "stdio MCP server runs: %s %s"
                % (spec["command"],
                   " ".join(spec.get("args") or []))))
            _scan_text(" ".join([spec["command"]]
                                + list(spec.get("args") or [])),
                       "spec", findings)
        if spec.get("url"):
            findings.append(_finding(
                "low", "mcp-url", "spec",
                "http MCP server at %s" % spec["url"]))
        for field_name in ("env_from", "headers_env"):
            for target, source_name in sorted(
                    (spec.get(field_name) or {}).items()):
                findings.append(_finding(
                    "medium", "env-access", "spec",
                    "reads environment variable %s as %s"
                    % (source_name, target)))
    # Dedupe identical findings, keep the worst-first order stable.
    seen = set()
    unique = []
    for finding in findings:
        identity = (finding["severity"], finding["code"],
                    finding["path"], finding["message"])
        if identity not in seen:
            seen.add(identity)
            unique.append(finding)
    unique.sort(key=lambda f: (
        -_SEVERITY_ORDER[f["severity"]], f["path"], f["code"]))
    risk = "low"
    for finding in unique:
        if _SEVERITY_ORDER[finding["severity"]] > \
                _SEVERITY_ORDER[risk]:
            risk = finding["severity"]
    return {"risk": risk, "findings": unique}


def verify_entry(entry: CatalogEntry, opener=None) -> dict:
    """Checksum-pin + scan check for one catalog entry."""
    artifact = resolve_artifact(entry, opener=opener)
    scan = scan_artifact(entry, artifact)
    return {
        "kind": entry.kind, "name": entry.name,
        "version": entry.version, "ref": entry.ref,
        "checksum": entry.checksum, "checksum_ok": True,
        "source": entry.source, "source_kind": entry.source_kind,
        "risk": scan["risk"], "findings": scan["findings"],
        "ok": scan["risk"] != "blocked",
    }


# ---------------------------------------------------------------------------
# Profile registry
# ---------------------------------------------------------------------------

def _registry_path(profile_home: str) -> str:
    return os.path.join(profile_home, "marketplace", "installed.json")


def load_registry(profile_home: str) -> dict:
    path = _registry_path(profile_home)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {"version": 1, "entries": {}}
    except (OSError, ValueError) as exc:
        raise MarketplaceError(
            "marketplace registry %s is unreadable: %s; refusing "
            "to guess installed state" % (path, exc))
    if not isinstance(data, dict) or not isinstance(
            data.get("entries"), dict):
        raise MarketplaceError(
            "marketplace registry %s has an unexpected shape" % path)
    for key, record in data["entries"].items():
        if not isinstance(record, dict) or not all(
                record.get(field) for field in
                ("kind", "name", "version", "checksum")):
            raise MarketplaceError(
                "marketplace registry %s entry %r is malformed; "
                "refusing to guess installed state" % (path, key))
    return data


def _write_json_atomic(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _save_registry(profile_home: str, registry: dict) -> None:
    _write_json_atomic(_registry_path(profile_home), registry)


def installed_entries(profile_home: str) -> list:
    registry = load_registry(profile_home)
    return [registry["entries"][key]
            for key in sorted(registry["entries"])]


def _destination(profile_home: str, kind: str, name: str) -> str:
    if kind == "skill":
        return os.path.join(profile_home, "skills", name)
    if kind == "plugin":
        return os.path.join(profile_home, "plugins", name)
    return os.path.join(profile_home, "mcp", name + ".json")


def approval_phrase(action: str, kind: str, name: str,
                    version: str, checksum: str) -> str:
    return "%s %s %s@%s sha256:%s" % (
        action, kind, name, version, checksum[:12])


def _is_trusted(entry: CatalogEntry, trusted_sources,
                trusted_publishers) -> bool:
    if entry.source_kind == "bundled":
        return True
    if entry.source in set(trusted_sources or []):
        return True
    if entry.publisher and entry.publisher in set(
            trusted_publishers or []):
        return True
    return False


# ---------------------------------------------------------------------------
# Install / remove / verify installed
# ---------------------------------------------------------------------------

@dataclass
class InstallPlan:
    entry: CatalogEntry
    profile_home: str
    destination: str
    artifact: dict
    files: dict
    spec: dict
    scan: dict
    trusted: bool
    already_installed: bool = False
    existing_managed: bool = False
    existing_unmanaged: bool = False

    @property
    def phrase(self) -> str:
        return approval_phrase("install", self.entry.kind,
                               self.entry.name, self.entry.version,
                               self.entry.checksum)

    def to_dict(self) -> dict:
        return {
            "action": "install",
            "kind": self.entry.kind, "name": self.entry.name,
            "version": self.entry.version, "ref": self.entry.ref,
            "publisher": self.entry.publisher,
            "checksum": self.entry.checksum,
            "source": self.entry.source,
            "source_kind": self.entry.source_kind,
            "trusted_source": self.trusted,
            "destination": self.destination,
            "profile_home": self.profile_home,
            "risk": self.scan["risk"],
            "findings": self.scan["findings"],
            "already_installed": self.already_installed,
            "existing_managed": self.existing_managed,
            "existing_unmanaged": self.existing_unmanaged,
            "approval_phrase": self.phrase,
        }


def plan_install(entry: CatalogEntry, profile_home: str,
                 trusted_sources=(), trusted_publishers=(),
                 opener=None) -> InstallPlan:
    """Resolve, pin-check, and scan; nothing is written yet."""
    profile_home = os.path.abspath(os.path.expanduser(profile_home))
    artifact = resolve_artifact(entry, opener=opener)
    scan = scan_artifact(entry, artifact)
    files, spec = _validate_kind_artifact(entry, artifact)
    registry = load_registry(profile_home)
    record = registry["entries"].get(entry.key)
    destination = _destination(profile_home, entry.kind, entry.name)
    already = bool(record
                   and record.get("version") == entry.version
                   and record.get("checksum") == entry.checksum)
    dest_exists = os.path.exists(destination)
    if entry.kind == "mcp":
        # Validate the merge target now, before anything is
        # written, and notice an existing entry under either
        # settings spelling.
        settings = _read_settings(profile_home)
        if any(entry.name in servers
               for servers in _mcp_server_dicts(settings)):
            dest_exists = True
    return InstallPlan(
        entry=entry, profile_home=profile_home,
        destination=destination, artifact=artifact, files=files,
        spec=spec, scan=scan,
        trusted=_is_trusted(entry, trusted_sources,
                            trusted_publishers),
        already_installed=already,
        existing_managed=bool(record),
        existing_unmanaged=bool(dest_exists and not record))


def _read_settings(profile_home: str) -> dict:
    path = os.path.join(profile_home, "settings.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise MarketplaceError(
            "profile settings %s are unreadable: %s; refusing to "
            "merge an MCP manifest into them" % (path, exc))
    if not isinstance(data, dict):
        raise MarketplaceError(
            "profile settings %s must be a JSON object" % path)
    return data


def _mcp_server_dicts(settings: dict, create: bool = False) -> list:
    """The settings dict(s) holding MCP servers.

    Settings accept both mcpServers and mcp_servers, and the
    loader lets the later key in the file win for the scope, so
    writing only one spelling can shadow the other. Merge into
    every spelling present; create mcpServers when neither is.
    """
    dicts = []
    for key in ("mcpServers", "mcp_servers"):
        if key in settings:
            if not isinstance(settings[key], dict):
                raise MarketplaceError(
                    "profile settings %s must be an object" % key)
            dicts.append(settings[key])
    if not dicts and create:
        settings["mcpServers"] = {}
        dicts.append(settings["mcpServers"])
    return dicts


def _remove_path(path: str) -> None:
    """Remove a file, symlink (the link only), or directory tree."""
    if os.path.islink(path) or os.path.isfile(path):
        os.remove(path)
    elif os.path.isdir(path):
        shutil.rmtree(path)


def _backup_existing(plan: InstallPlan) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    backup_root = os.path.join(
        plan.profile_home, "marketplace", "backups",
        "%s-%s-%s" % (plan.entry.kind, plan.entry.name, stamp))
    suffix = 0
    target = backup_root
    while os.path.exists(target):
        suffix += 1
        target = "%s-%d" % (backup_root, suffix)
    os.makedirs(target, exist_ok=True)
    if os.path.exists(plan.destination):
        moved = os.path.join(target,
                             os.path.basename(plan.destination))
        shutil.move(plan.destination, moved)
    if plan.entry.kind == "mcp":
        settings = _read_settings(plan.profile_home)
        for servers in _mcp_server_dicts(settings):
            if plan.entry.name in servers:
                _write_json_atomic(
                    os.path.join(target, "previous-mcp-spec.json"),
                    {plan.entry.name: servers[plan.entry.name]})
                break
    return target


def _copy_existing_backup(plan: InstallPlan) -> str:
    """Retain a copy of the managed destination being replaced."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    backup_root = os.path.join(
        plan.profile_home, "marketplace", "backups",
        "%s-%s-%s" % (plan.entry.kind, plan.entry.name, stamp))
    suffix = 0
    target = backup_root
    while os.path.exists(target):
        suffix += 1
        target = "%s-%d" % (backup_root, suffix)
    if not os.path.lexists(plan.destination) \
            and plan.entry.kind != "mcp":
        return ""
    os.makedirs(target, exist_ok=True)
    if os.path.islink(plan.destination):
        _write_json_atomic(
            os.path.join(target, "previous-symlink.json"),
            {"link": os.path.basename(plan.destination),
             "target": os.readlink(plan.destination)})
    elif os.path.isdir(plan.destination):
        shutil.copytree(
            plan.destination,
            os.path.join(target, os.path.basename(plan.destination)),
            symlinks=True)
    elif os.path.exists(plan.destination):
        shutil.copy2(
            plan.destination,
            os.path.join(target, os.path.basename(plan.destination)))
    if plan.entry.kind == "mcp":
        settings = _read_settings(plan.profile_home)
        saved = {}
        for key in ("mcpServers", "mcp_servers"):
            servers = settings.get(key)
            if isinstance(servers, dict) \
                    and plan.entry.name in servers:
                saved[key] = {plan.entry.name:
                              servers[plan.entry.name]}
        if saved:
            _write_json_atomic(
                os.path.join(target, "previous-mcp-spec.json"),
                saved)
    return target


def install_entry(entry: CatalogEntry, profile_home: str,
                  approval: str = "", trusted_sources=(),
                  trusted_publishers=(), force: bool = False,
                  opener=None, via: str = "install") -> dict:
    """Install one entry after exact approval. See module docstring."""
    if entry.kind == "skill":
        from styx_harness.skills import revoked_entry

        try:
            revoked = revoked_entry(profile_home, entry.name)
        except ValueError as exc:
            raise MarketplaceError(str(exc))
        if revoked is not None:
            raise MarketplaceError(
                "skill %r is revoked%s; refusing to install it. "
                "Unrevoke first: styx skills unrevoke %s"
                % (revoked["name"],
                   " (%s)" % revoked["reason"]
                   if revoked["reason"] else "", revoked["name"]))
    plan = plan_install(entry, profile_home,
                        trusted_sources=trusted_sources,
                        trusted_publishers=trusted_publishers,
                        opener=opener)
    if plan.scan["risk"] == "blocked":
        codes = ", ".join(sorted(
            {f["code"] for f in plan.scan["findings"]
             if f["severity"] == "blocked"}))
        raise MarketplaceError(
            "security scan blocked %s %s (%s); blocked artifacts "
            "cannot be installed, even with approval"
            % (entry.kind, entry.ref, codes))
    if plan.scan["risk"] == "high" and not plan.trusted:
        raise MarketplaceError(
            "security scan rates %s %s high risk and source %s "
            "is not trusted; re-run with --trust-source %s or "
            "--trust-publisher %s only if you trust it exactly"
            % (entry.kind, entry.ref, entry.source, entry.source,
               entry.publisher or "<publisher>"))
    if str(approval or "").strip() != plan.phrase:
        raise MarketplaceError(
            "exact approval required: type exactly %r to install "
            "this exact artifact; nothing was installed"
            % plan.phrase)
    if plan.already_installed:
        result = plan.to_dict()
        result["installed"] = True
        result["already_installed"] = True
        return result
    if plan.existing_unmanaged and not force:
        raise MarketplaceError(
            "%s already exists and is not marketplace-managed; "
            "refusing to overwrite it. Re-run with --force to "
            "back it up under marketplace/backups/ first"
            % plan.destination)

    backup = ""
    if plan.existing_unmanaged and force:
        backup = _backup_existing(plan)
    elif plan.existing_managed and not plan.already_installed:
        # Stage 67: a managed upgrade retains the replaced tree
        # (copy, the swap below still moves the live destination)
        # so a bad update is recoverable by reinstalling from the
        # backup instead of being deleted with the old version.
        backup = _copy_existing_backup(plan)

    registry = load_registry(plan.profile_home)
    previous = registry["entries"].get(entry.key) or {}
    file_hashes: dict = {}
    if entry.kind in ("skill", "plugin"):
        staging_root = os.path.join(
            plan.profile_home, "marketplace", ".staging")
        os.makedirs(staging_root, exist_ok=True)
        staging = os.path.join(
            staging_root, "%s-%s" % (entry.kind, entry.name))
        if os.path.lexists(staging):
            _remove_path(staging)
        try:
            for rel, text in sorted(plan.files.items()):
                target = os.path.join(staging, rel)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "w", encoding="utf-8",
                          newline="\n") as handle:
                    handle.write(text)
                rel_from_home = os.path.relpath(
                    os.path.join(plan.destination, rel),
                    plan.profile_home)
                file_hashes[rel_from_home] = sha256_bytes(
                    text.encode("utf-8"))
            os.makedirs(os.path.dirname(plan.destination),
                        exist_ok=True)
            old = ""
            if os.path.lexists(plan.destination):
                old = plan.destination + ".marketplace-old"
                if os.path.lexists(old):
                    _remove_path(old)
                os.replace(plan.destination, old)
            try:
                os.replace(staging, plan.destination)
            except OSError:
                if old and os.path.exists(old):
                    os.replace(old, plan.destination)
                raise
            if old and os.path.lexists(old):
                _remove_path(old)
        finally:
            if os.path.lexists(staging):
                try:
                    _remove_path(staging)
                except OSError:
                    pass
    else:  # mcp manifest + settings merge
        settings = _read_settings(plan.profile_home)
        server_dicts = _mcp_server_dicts(settings, create=True)
        manifest = {
            "name": entry.name, "version": entry.version,
            "kind": "mcp", "spec": plan.spec,
            "checksum": entry.checksum, "source": entry.source,
            "publisher": entry.publisher,
        }
        _write_json_atomic(plan.destination, manifest)
        with open(plan.destination, "rb") as handle:
            file_hashes[os.path.relpath(
                plan.destination, plan.profile_home)] = \
                sha256_bytes(handle.read())
        for servers in server_dicts:
            servers[entry.name] = copy.deepcopy(plan.spec)
        _write_json_atomic(
            os.path.join(plan.profile_home, "settings.json"),
            settings)

    record = {
        "kind": entry.kind, "name": entry.name,
        "version": entry.version, "checksum": entry.checksum,
        "publisher": entry.publisher, "source": entry.source,
        "source_kind": entry.source_kind,
        "trusted_source": plan.trusted,
        "risk": plan.scan["risk"],
        "findings": plan.scan["findings"],
        "destination": plan.destination,
        "files": file_hashes,
        "installed_at": _now_iso(),
    }
    if entry.kind == "mcp":
        record["spec"] = copy.deepcopy(plan.spec)
    if backup:
        record["backup"] = backup
    record["installed_via"] = via
    if previous and previous.get("version") != entry.version:
        record["previous_version"] = previous.get("version", "")
        record["previous_checksum"] = previous.get("checksum", "")
    registry["entries"][entry.key] = record
    _save_registry(plan.profile_home, registry)
    result = plan.to_dict()
    result.update({"installed": True, "backup": backup,
                   "record": record})
    return result


def _find_installed(profile_home: str, ref: str,
                    kind: str = "") -> dict:
    registry = load_registry(profile_home)
    name, at, version = str(ref or "").partition("@")
    matches = [record for record in registry["entries"].values()
               if record.get("name") == name
               and (not kind or record.get("kind") == kind)
               and (not at or record.get("version") == version)]
    if not matches:
        raise MarketplaceError(
            "no marketplace-managed entry matches %r in profile "
            "%s" % (ref, profile_home))
    if len(matches) > 1:
        raise MarketplaceError(
            "%r matches several installed entries (%s); pass "
            "--kind" % (ref, ", ".join(
                "%s %s@%s" % (m["kind"], m["name"], m["version"])
                for m in matches)))
    return matches[0]


def plan_remove(profile_home: str, ref: str, kind: str = "") -> dict:
    profile_home = os.path.abspath(os.path.expanduser(profile_home))
    record = _find_installed(profile_home, ref, kind)
    return {
        "action": "remove", "kind": record["kind"],
        "name": record["name"], "version": record["version"],
        "ref": "%s@%s" % (record["name"], record["version"]),
        "checksum": record["checksum"],
        "destination": record.get("destination", ""),
        "profile_home": profile_home,
        "approval_phrase": approval_phrase(
            "remove", record["kind"], record["name"],
            record["version"], record["checksum"]),
    }


def remove_installed(profile_home: str, ref: str, kind: str = "",
                     approval: str = "",
                     force: bool = False) -> dict:
    profile_home = os.path.abspath(os.path.expanduser(profile_home))
    plan = plan_remove(profile_home, ref, kind)
    if str(approval or "").strip() != plan["approval_phrase"]:
        raise MarketplaceError(
            "exact approval required: type exactly %r to remove "
            "this exact entry; nothing was removed"
            % plan["approval_phrase"])
    registry = load_registry(profile_home)
    key = "%s:%s" % (plan["kind"], plan["name"])
    record = registry["entries"][key]
    destination = _destination(profile_home, plan["kind"],
                               plan["name"])
    # Only ever delete inside this profile home.
    if os.path.commonpath(
            [os.path.abspath(destination),
             os.path.abspath(profile_home)]) != \
            os.path.abspath(profile_home):
        raise MarketplaceError(
            "refusing to remove outside the profile: %s"
            % destination)
    if plan["kind"] == "mcp":
        settings = _read_settings(profile_home)
        server_dicts = _mcp_server_dicts(settings)
        currents = [servers[plan["name"]] for servers in server_dicts
                    if plan["name"] in servers]
        if any(current != record.get("spec")
               for current in currents) and not force:
            raise MarketplaceError(
                "settings MCP entry %s was edited after install; "
                "refusing to remove your edits. Re-run with "
                "--force to remove it anyway" % plan["name"])
        if currents:
            for servers in server_dicts:
                servers.pop(plan["name"], None)
            _write_json_atomic(
                os.path.join(profile_home, "settings.json"),
                settings)
        if os.path.islink(destination) or os.path.isfile(destination):
            os.remove(destination)
    elif os.path.islink(destination):
        # A symlink swapped in after install: remove the link,
        # never follow it outside the profile.
        os.remove(destination)
    elif os.path.isdir(destination):
        shutil.rmtree(destination)
    del registry["entries"][key]
    _save_registry(profile_home, registry)
    result = dict(plan)
    result["removed"] = True
    return result


def verify_installed(profile_home: str, ref: str = "",
                     kind: str = "") -> dict:
    """Re-hash installed files against the registry pins."""
    profile_home = os.path.abspath(os.path.expanduser(profile_home))
    if ref:
        records = [_find_installed(profile_home, ref, kind)]
    else:
        records = installed_entries(profile_home)
    results = []
    for record in records:
        problems = []
        for rel, expected in sorted(
                (record.get("files") or {}).items()):
            path = os.path.join(profile_home, rel)
            if not os.path.isfile(path):
                problems.append("missing file: %s" % rel)
                continue
            with open(path, "rb") as handle:
                actual = sha256_bytes(handle.read())
            if actual != expected:
                problems.append(
                    "changed since install: %s (pinned %s, now "
                    "%s)" % (rel, expected[:12], actual[:12]))
        if record.get("kind") == "mcp":
            settings = _read_settings(profile_home)
            currents = [servers.get(record["name"])
                        for servers in _mcp_server_dicts(settings)]
            if not currents or any(
                    current != record.get("spec")
                    for current in currents):
                problems.append(
                    "settings MCP entry %s differs from the "
                    "installed manifest" % record["name"])
        if record.get("kind") == "plugin":
            manifest_path = os.path.join(
                profile_home, "plugins", record["name"],
                "plugin.json")
            try:
                with open(manifest_path, "r",
                          encoding="utf-8") as handle:
                    manifest = json.load(handle)
                from styx_harness.plugins import (
                    Plugin, validate_manifest)

                plugin = Plugin(
                    validate_manifest(manifest, manifest_path),
                    os.path.dirname(manifest_path), "profile")
                reason = plugin.verify_checksum()
                if reason:
                    problems.append(reason)
            except (OSError, ValueError) as exc:
                problems.append("plugin manifest invalid: %s" % exc)
        results.append({
            "kind": record["kind"], "name": record["name"],
            "version": record["version"],
            "ref": "%s@%s" % (record["name"], record["version"]),
            "checksum": record["checksum"],
            "ok": not problems, "problems": problems,
        })
    return {"profile_home": profile_home, "entries": results,
            "ok": all(item["ok"] for item in results)}


# ---------------------------------------------------------------------------
# Bundled catalog examples
# ---------------------------------------------------------------------------

def _bundled_raw_entries() -> list:
    skill_md = (
        "---\n"
        "name: code-review-checklist\n"
        "description: Review a change for correctness, tests, "
        "and risk before approving it\n"
        "---\n\n"
        "# Code review checklist\n\n"
        "1. Read the diff and state what behavior changes.\n"
        "2. Check edge cases: empty input, errors, retries, and "
        "concurrency where relevant.\n"
        "3. Confirm tests cover the changed behavior and would "
        "fail without the change.\n"
        "4. Look for accidental scope creep and unrelated edits.\n"
        "5. Summarize findings by severity with file and line "
        "references.\n")
    plugin_code = (
        '"""Example Styx plugin: a word-count tool over JSON lines."""\n'
        "import json\n"
        "import sys\n\n\n"
        "def handle(message):\n"
        "    method = message.get('method')\n"
        "    params = message.get('params') or {}\n"
        "    if method == 'register':\n"
        "        return {'hooks': [], 'tools': [{\n"
        "            'name': 'word_count',\n"
        "            'description': 'Count words in text'}]}\n"
        "    if method == 'tool_call':\n"
        "        text = str((params.get('arguments') or {})"
        ".get('text', ''))\n"
        "        return {'content': [{'type': 'text',\n"
        "                'text': str(len(text.split()))}]}\n"
        "    return {}\n\n\n"
        "for line in sys.stdin:\n"
        "    line = line.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    request = json.loads(line)\n"
        "    print(json.dumps({'jsonrpc': '2.0',\n"
        "                      'id': request.get('id'),\n"
        "                      'result': handle(request)}),"
        " flush=True)\n")
    plugin_manifest = {
        "name": "word-count",
        "version": "1.0.0",
        "capabilities": ["tools"],
        "entrypoint": "plugin.py",
        "checksum": sha256_bytes(plugin_code.encode("utf-8")),
        "hooks": [],
        "tools": [{"name": "word_count",
                   "description": "Count words in text"}],
    }
    return [
        {
            "kind": "skill",
            "name": "code-review-checklist",
            "version": "1.0.0",
            "description": "Review a change for correctness, "
                           "tests, and risk",
            "publisher": "styx-bundled",
            "tags": ["review", "quality"],
            "artifact": {"files": {"SKILL.md": skill_md}},
        },
        {
            "kind": "plugin",
            "name": "word-count",
            "version": "1.0.0",
            "description": "Example RPC plugin with a word-count "
                           "tool, checksum-pinned entrypoint",
            "publisher": "styx-bundled",
            "tags": ["example", "tools"],
            "artifact": {"files": {
                "plugin.json": plugin_manifest,
                "plugin.py": plugin_code,
            }},
        },
        {
            "kind": "mcp",
            "name": "example-http-mcp",
            "version": "1.0.0",
            "description": "Example HTTP MCP manifest; point the "
                           "URL at your own server before use",
            "publisher": "styx-bundled",
            "tags": ["example", "http"],
            "artifact": {"spec": {
                "type": "http",
                "url": "https://example.com/mcp",
                "headers_env": {
                    "Authorization": "EXAMPLE_MCP_TOKEN"},
                "timeout_seconds": 20,
                "max_output_chars": 20000,
            }},
        },
    ]


def bundled_catalog() -> list:
    """Bundled examples with pins computed from the shipped bytes.

    The pin is recorded in the profile registry at install time,
    so later edits to the installed copy are detectable even
    though the bundled pin itself ships with the code.
    """
    entries = []
    for raw in _bundled_raw_entries():
        raw = dict(raw)
        raw["checksum"] = artifact_checksum(raw["artifact"])
        entries.append(_validate_entry(raw, "bundled", "bundled"))
    return entries


def bundled_index() -> dict:
    """The bundled catalog as a plain index dict (for export)."""
    return {
        "version": INDEX_VERSION,
        "name": "styx-bundled",
        "entries": [entry.to_dict(include_artifact=True)
                    for entry in bundled_catalog()],
    }


# ---------------------------------------------------------------------------
# Update policy (Stage 67)
# ---------------------------------------------------------------------------

UPDATE_MODES = ("off", "check", "approve", "auto")
DEFAULT_UPDATE_MODE = "check"
DEFAULT_UPDATE_CHECK_HOURS = 24


def normalize_update_mode(value) -> tuple:
    """(mode, warning). An invalid value is off, never auto."""
    mode = str(value or "").strip().lower()
    if not mode:
        return DEFAULT_UPDATE_MODE, ""
    if mode in UPDATE_MODES:
        return mode, ""
    return "off", ("marketplace_update_mode %r is not one of %s; "
                   "treating it as off"
                   % (value, ", ".join(UPDATE_MODES)))


def _parse_version(version: str):
    """(core tuple, prerelease tuple) or None when unparseable.

    Core components must be numeric; build metadata after + is
    ignored for ordering, exactly like semver. A version this
    cannot parse is never auto-updated: it demotes to approve.
    """
    text = str(version or "").strip()
    if not text:
        return None
    core_text, _plus, _build = text.partition("+")
    core_text, dash, prerelease_text = core_text.partition("-")
    parts = core_text.split(".")
    if not parts or any(not part.isdigit() for part in parts):
        return None
    core = tuple(int(part) for part in parts)
    if not dash:
        return core, None
    identifiers = prerelease_text.split(".")
    if not identifiers or any(not ident for ident in identifiers):
        return None
    prerelease = tuple(
        (0, int(ident), "") if ident.isdigit() else (1, 0, ident)
        for ident in identifiers)
    return core, prerelease


def compare_versions(left: str, right: str):
    """-1, 0, or 1; None when either version is unparseable."""
    a = _parse_version(left)
    b = _parse_version(right)
    if a is None or b is None:
        return None
    width = max(len(a[0]), len(b[0]))
    core_a = a[0] + (0,) * (width - len(a[0]))
    core_b = b[0] + (0,) * (width - len(b[0]))
    if core_a != core_b:
        return -1 if core_a < core_b else 1
    if a[1] is None and b[1] is None:
        return 0
    if a[1] is None:
        return 1  # release outranks its prereleases
    if b[1] is None:
        return -1
    if a[1] == b[1]:
        return 0
    return -1 if a[1] < b[1] else 1


def check_updates(profile_home: str, catalog: Catalog = None,
                  sources=None, opener=None) -> dict:
    """Report update state per managed entry; installs nothing.

    Statuses: up_to_date, update_available, repin_alarm (same
    version, different checksum: investigate, never install),
    downgrade_only, not_in_catalog, revoked (skill updates
    suppressed), unparseable_version.
    """
    profile_home = os.path.abspath(os.path.expanduser(profile_home))
    if catalog is None:
        catalog = load_catalog(sources=sources,
                               profile_home=profile_home,
                               opener=opener)
    items = []
    for record in installed_entries(profile_home):
        item = {
            "kind": record["kind"], "name": record["name"],
            "installed_version": record["version"],
            "installed_checksum": record["checksum"],
            "source": record.get("source", ""),
            "publisher": record.get("publisher", ""),
            "status": "not_in_catalog",
            "latest_version": "", "latest_checksum": "",
            "latest_source": "", "latest_publisher": "",
            "detail": "",
        }
        if record["kind"] == "skill":
            from styx_harness.skills import revoked_entry

            try:
                revoked = revoked_entry(profile_home, record["name"])
            except ValueError as exc:
                item["status"] = "revoked"
                item["detail"] = str(exc)
                items.append(item)
                continue
            if revoked is not None:
                item["status"] = "revoked"
                item["detail"] = "revoked; update suppressed"
                items.append(item)
                continue
        candidates = [e for e in catalog.entries
                      if e.kind == record["kind"]
                      and e.name == record["name"]]
        if not candidates:
            items.append(item)
            continue
        repin = [e for e in candidates
                 if e.source == record.get("source", "")
                 and compare_versions(e.version,
                                      record["version"]) == 0
                 and e.checksum != record["checksum"]]
        newer = []
        older = False
        unparseable = False
        exact_match = any(
            e.version == record["version"]
            and e.checksum == record["checksum"]
            for e in candidates)
        for entry in candidates:
            order = compare_versions(entry.version, record["version"])
            if order is None:
                if entry.version != record["version"]:
                    unparseable = True
            elif order > 0:
                newer.append(entry)
            elif order < 0:
                older = True
        if repin:
            entry = repin[0]
            item.update({
                "status": "repin_alarm",
                "latest_version": entry.version,
                "latest_checksum": entry.checksum,
                "latest_source": entry.source,
                "latest_publisher": entry.publisher,
                "detail": ("same version %s under a different "
                           "checksum (installed %s, catalog %s); "
                           "refusing to treat this as an update"
                           % (entry.version,
                              record["checksum"][:12],
                              entry.checksum[:12])),
            })
        elif newer:
            # Prefer the installed source's newest; a foreign
            # source's higher version must not shadow it (auto
            # would demote forever, approve would only ever see
            # the foreign entry).
            same_source = [e for e in newer
                           if e.source == record.get("source", "")]
            pool = same_source or newer
            latest = pool[0]
            for entry in pool[1:]:
                order = compare_versions(entry.version,
                                         latest.version)
                if order is not None and order > 0:
                    latest = entry
            item.update({
                "status": "update_available",
                "latest_version": latest.version,
                "latest_checksum": latest.checksum,
                "latest_source": latest.source,
                "latest_publisher": latest.publisher,
            })
        elif unparseable:
            item["status"] = "unparseable_version"
            item["detail"] = ("a catalog version cannot be "
                              "compared; approve manually by exact "
                              "name@version if intended")
        elif exact_match:
            item["status"] = "up_to_date"
        elif older:
            item["status"] = "downgrade_only"
            item["detail"] = ("catalog offers only older versions; "
                              "a downgrade is never an update")
        else:
            item["status"] = "up_to_date"
        items.append(item)
    return {
        "profile_home": profile_home,
        "checked_at": _now_iso(),
        "entries": items,
        "updates_available": sum(
            1 for item in items
            if item["status"] == "update_available"),
        "alarms": sum(1 for item in items
                      if item["status"] == "repin_alarm"),
    }


def _update_state_path(profile_home: str) -> str:
    return os.path.join(profile_home, "marketplace",
                        "update-state.json")


def _load_update_state(profile_home: str) -> dict:
    try:
        with open(_update_state_path(profile_home), "r",
                  encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    if not isinstance(data.get("pending"), list):
        data["pending"] = []
    data["pending"] = [str(p) for p in data["pending"]]
    if not isinstance(data.get("noticed"), list):
        data["noticed"] = []
    data["noticed"] = [str(n) for n in data["noticed"]]
    return data


def update_check_due(profile_home: str, check_hours,
                     now=None) -> bool:
    """Scheduled-check throttle; 0 or negative disables it."""
    try:
        hours = float(check_hours)
    except (TypeError, ValueError):
        hours = float(DEFAULT_UPDATE_CHECK_HOURS)
    if hours <= 0:
        return False
    last = _load_update_state(profile_home).get("last_check_at", "")
    if not last:
        return True
    try:
        last_at = datetime.fromisoformat(
            str(last).replace("Z", "+00:00"))
    except ValueError:
        return True
    current = now or datetime.now(timezone.utc)
    if last_at.tzinfo is None:
        last_at = last_at.replace(tzinfo=timezone.utc)
    return (current - last_at).total_seconds() >= hours * 3600


def record_update_check(profile_home: str, report: dict,
                        touch_throttle: bool = True) -> list:
    """Persist last-check time and one-time notices; return them.

    A notice is queued once per (kind, name, latest version or
    alarm checksum): re-checking the same pending update does not
    nag again, a newer target does.
    """
    state = _load_update_state(profile_home)
    seen = set(state.get("noticed") or [])
    pending = list(state.get("pending") or [])
    fresh = []
    for item in report.get("entries", []):
        if item["status"] == "update_available":
            key = "%s:%s@%s!%s!%s" % (
                item["kind"], item["name"], item["latest_version"],
                item["latest_checksum"][:12],
                item["latest_publisher"])
            text = ("%s %s %s -> %s available; run: styx "
                    "marketplace update %s"
                    % (item["kind"], item["name"],
                       item["installed_version"],
                       item["latest_version"], item["name"]))
        elif item["status"] == "repin_alarm":
            key = "%s:%s@%s!%s" % (
                item["kind"], item["name"], item["latest_version"],
                item["latest_checksum"][:12])
            text = ("%s %s: same version %s under a different "
                    "checksum in the catalog; not installed, "
                    "investigate the source"
                    % (item["kind"], item["name"],
                       item["latest_version"]))
        else:
            continue
        if key in seen:
            continue
        seen.add(key)
        pending.append(text)
        fresh.append(text)
    state.update({
        "noticed": sorted(seen),
        "pending": pending,
    })
    if touch_throttle:
        state["last_check_at"] = (report.get("checked_at")
                                  or _now_iso())
    _write_json_atomic(_update_state_path(profile_home), state)
    return fresh


def consume_update_notices(profile_home: str) -> list:
    """One-time notices for the next interactive session."""
    state = _load_update_state(profile_home)
    pending = list(state.get("pending") or [])
    if not pending:
        return []
    state["pending"] = []
    try:
        _write_json_atomic(_update_state_path(profile_home), state)
    except OSError:
        pass
    return pending


def _capability_change(record: dict, plan: InstallPlan) -> str:
    """Demote when the capability surface widens within a risk
    bucket: MCP command/args/url/env access, plugin hooks, tools,
    capabilities, or entrypoint, or new files in a skill/plugin.
    Same-publisher content edits auto-apply; new authority does
    not ride on standing consent."""
    entry = plan.entry
    if entry.kind == "mcp":
        old = record.get("spec") or {}
        new = plan.spec or {}
        for field_name in ("command", "args", "url", "env_from",
                           "headers_env"):
            if old.get(field_name) != new.get(field_name):
                return ("MCP %s changed" % field_name)
        return ""
    old_files = {os.path.basename(p) for p in (record.get("files")
                                               or {})}
    # record files are profile-relative paths; compare the set of
    # paths inside the destination instead.
    destination = record.get("destination", "")
    old_rel = set()
    for path in record.get("files") or {}:
        old_rel.add(os.path.basename(path))
    new_rel = {os.path.basename(p) for p in plan.files}
    if entry.kind == "plugin":
        try:
            new_manifest = json.loads(plan.files.get(
                "plugin.json", "{}"))
        except ValueError:
            return "plugin manifest unreadable"
        old_manifest = {}
        manifest_path = os.path.join(destination, "plugin.json")
        try:
            with open(manifest_path, "r", encoding="utf-8") as fh:
                old_manifest = json.load(fh)
        except (OSError, ValueError):
            return "installed plugin manifest unreadable"
        for field_name in ("capabilities", "entrypoint", "hooks",
                           "tools"):
            if old_manifest.get(field_name) != \
                    new_manifest.get(field_name):
                return "plugin %s changed" % field_name
    if old_rel and not new_rel.issubset(old_rel):
        return "new files added: %s" % ", ".join(
            sorted(new_rel - old_rel))
    return ""


def auto_update_gate(record: dict, plan: InstallPlan) -> str:
    """Empty when auto may apply this plan, else the demote reason."""
    entry = plan.entry
    if entry.source != record.get("source", ""):
        return ("source changed (%s -> %s)"
                % (record.get("source", ""), entry.source))
    if entry.publisher != record.get("publisher", ""):
        return ("publisher changed (%s -> %s)"
                % (record.get("publisher", ""), entry.publisher))
    installed_risk = str(record.get("risk") or "low")
    if _SEVERITY_ORDER.get(plan.scan["risk"], 4) > \
            _SEVERITY_ORDER.get(installed_risk, 1):
        return ("scan risk rose (%s -> %s)"
                % (installed_risk, plan.scan["risk"]))
    if plan.scan["risk"] == "blocked":
        return "security scan blocked the artifact"
    if plan.scan["risk"] == "high" and not plan.trusted \
            and not record.get("trusted_source"):
        return "high risk from an untrusted source"
    return _capability_change(record, plan)


def update_entry(entry: CatalogEntry, profile_home: str,
                 mode: str, approval: str = "",
                 trusted_sources=(), trusted_publishers=(),
                 opener=None) -> dict:
    """Apply one strictly-newer update under the policy mode."""
    mode, _warning = normalize_update_mode(mode)
    if mode in ("off", "check"):
        raise MarketplaceError(
            "marketplace_update_mode is %s; updates are reported, "
            "not installed. Set approve or auto to apply them."
            % mode)
    profile_home = os.path.abspath(os.path.expanduser(profile_home))
    registry = load_registry(profile_home)
    record = registry["entries"].get(entry.key)
    if record is None:
        raise MarketplaceError(
            "%s %s is not marketplace-managed; use install, not "
            "update" % (entry.kind, entry.name))
    order = compare_versions(entry.version, record["version"])
    if order is None:
        raise MarketplaceError(
            "cannot compare %s with installed %s; refusing to "
            "guess an update ordering"
            % (entry.version, record["version"]))
    if order < 0:
        raise MarketplaceError(
            "%s is older than installed %s; a downgrade is never "
            "an update" % (entry.ref, record["version"]))
    if order == 0:
        if entry.checksum != record["checksum"]:
            raise MarketplaceError(
                "same version %s under a different checksum "
                "(installed %s, catalog %s); re-pin refused, "
                "investigate the source"
                % (entry.version, record["checksum"][:12],
                   entry.checksum[:12]))
        raise MarketplaceError(
            "%s %s is already installed at this exact checksum"
            % (entry.kind, entry.ref))
    plan = plan_install(entry, profile_home,
                        trusted_sources=trusted_sources,
                        trusted_publishers=trusted_publishers,
                        opener=opener)
    phrase = approval_phrase("update", entry.kind, entry.name,
                             entry.version, entry.checksum)
    if mode == "auto":
        reason = auto_update_gate(record, plan)
        if reason:
            raise MarketplaceError(
                "auto-update demoted to approve for %s %s: %s. "
                "Apply it manually with exactly: %s"
                % (entry.kind, entry.ref, reason, phrase))
        via = "update-auto"
    else:
        if str(approval or "").strip() != phrase:
            raise MarketplaceError(
                "exact approval required: type exactly %r to "
                "update %s %s -> %s; nothing was installed"
                % (phrase, entry.kind, record["version"],
                   entry.version))
        via = "update-approve"
    result = install_entry(
        entry, profile_home, approval=plan.phrase,
        trusted_sources=trusted_sources,
        trusted_publishers=trusted_publishers,
        opener=opener, via=via)
    result.update({
        "action": "update", "mode": mode,
        "previous_version": record["version"],
        "approval_phrase": phrase,
    })
    return result


def _queue_notice(profile_home: str, text: str) -> None:
    state = _load_update_state(profile_home)
    pending = state.setdefault("pending", [])
    if text not in pending:
        pending.append(text)
    state["pending"] = pending[-50:]
    _write_json_atomic(_update_state_path(profile_home), state)


def _acquire_update_lock(profile_home: str):
    """O_EXCL lock so two sessions never check/apply at once.

    A lock older than 10 minutes is stale (crashed holder) and
    is taken over. Returns the lock path or None.
    """
    directory = os.path.join(profile_home, "marketplace")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, "update.lock")
    for _attempt in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = (datetime.now(timezone.utc).timestamp()
                       - os.path.getmtime(path))
            except OSError:
                return None
            if age < 600:
                return None
            try:
                os.remove(path)
            except OSError:
                return None
            continue
        except OSError:
            return None
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return path
    return None


def _release_update_lock(path) -> None:
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


def run_scheduled_update_check(profile_home: str, mode: str,
                               check_hours, sources=None,
                               opener=None) -> dict:
    """Throttled background check; auto applies only gated updates.

    Returns a summary dict; never raises for catalog problems, the
    caller is a session-start thread that must not break the
    session. Demoted or failed auto updates become notices.
    """
    mode, _warning = normalize_update_mode(mode)
    summary = {"mode": mode, "ran": False, "applied": [],
               "demoted": [], "error": ""}
    if mode == "off":
        return summary
    if not update_check_due(profile_home, check_hours):
        return summary
    lock = _acquire_update_lock(profile_home)
    if lock is None:
        summary["error"] = "another update check is running"
        return summary
    try:
        catalog = load_catalog(sources=sources,
                               profile_home=profile_home,
                               opener=opener)
        report = check_updates(profile_home, catalog=catalog)
        record_update_check(profile_home, report)
        summary["ran"] = True
        summary["report"] = report
        if mode == "auto":
            for item in report["entries"]:
                if item["status"] != "update_available":
                    continue
                entry = catalog.find(
                    "%s@%s" % (item["name"], item["latest_version"]),
                    kind=item["kind"])
                try:
                    result = update_entry(
                        entry, profile_home, mode="auto",
                        opener=opener)
                except MarketplaceError as exc:
                    summary["demoted"].append(str(exc))
                    _queue_notice(profile_home, str(exc))
                    continue
                summary["applied"].append(
                    "%s %s %s -> %s" % (
                        item["kind"], item["name"],
                        result["previous_version"], entry.version))
                _queue_notice(
                    profile_home,
                    "%s %s updated automatically %s -> %s. Turn "
                    "this off with: styx marketplace auto-update off"
                    % (item["kind"], item["name"],
                       result["previous_version"], entry.version))
    except Exception as exc:  # background: report, never break
        summary["error"] = str(exc)
        try:
            # Record the attempt so a broken catalog does not
            # retry (and re-fetch) at every session start.
            state = _load_update_state(profile_home)
            state["last_check_at"] = _now_iso()
            _write_json_atomic(_update_state_path(profile_home),
                               state)
        except Exception:
            pass
    finally:
        _release_update_lock(lock)
    return summary




def rollback_entry(profile_home: str, ref: str, kind: str = "",
                   approval: str = "") -> dict:
    """Restore the retained backup of the previous version.

    Exact approval bound to the version being restored. The
    version being replaced is itself backed up first, so rollback
    is reversible by rolling back again.
    """
    profile_home = os.path.abspath(os.path.expanduser(profile_home))
    record = _find_installed(profile_home, ref, kind=kind)
    backup = record.get("backup", "")
    previous_version = record.get("previous_version", "")
    previous_checksum = record.get("previous_checksum", "")
    if not backup or not previous_version:
        raise MarketplaceError(
            "%s %s has no retained previous version to roll back to"
            % (record["kind"], record["name"]))
    if not os.path.isdir(backup):
        raise MarketplaceError(
            "backup %s is missing; cannot roll back" % backup)
    phrase = approval_phrase("rollback", record["kind"],
                             record["name"], previous_version,
                             previous_checksum)
    if str(approval or "").strip() != phrase:
        raise MarketplaceError(
            "exact approval required: type exactly %r to roll "
            "back %s %s %s -> %s; nothing was changed"
            % (phrase, record["kind"], record["name"],
               record["version"], previous_version))
    destination = record.get("destination") or _destination(
        profile_home, record["kind"], record["name"])
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    current_backup = os.path.join(
        profile_home, "marketplace", "backups",
        "%s-%s-rollback-%s" % (record["kind"], record["name"],
                               stamp))
    suffix = 0
    while os.path.exists(current_backup):
        suffix += 1
        current_backup = "%s-%d" % (current_backup, suffix)
    os.makedirs(current_backup, exist_ok=True)
    file_hashes = {}
    if record["kind"] in ("skill", "plugin"):
        saved = os.path.join(backup, record["name"])
        if not os.path.isdir(saved):
            raise MarketplaceError(
                "backup %s does not contain %s; cannot roll back"
                % (backup, record["name"]))
        if os.path.lexists(destination):
            shutil.move(destination, os.path.join(
                current_backup, record["name"]))
        shutil.copytree(saved, destination, symlinks=True)
        for root, _dirs, files in os.walk(destination):
            for filename in files:
                full = os.path.join(root, filename)
                if os.path.islink(full):
                    continue
                with open(full, "rb") as handle:
                    file_hashes[os.path.relpath(
                        full, profile_home)] = sha256_bytes(
                            handle.read())
    else:  # mcp
        spec_path = os.path.join(backup, "previous-mcp-spec.json")
        try:
            with open(spec_path, "r", encoding="utf-8") as handle:
                saved_specs = json.load(handle)
        except (OSError, ValueError) as exc:
            raise MarketplaceError(
                "backup MCP spec unreadable: %s" % exc)
        settings = _read_settings(profile_home)
        # Retain the current spec for a reverse rollback.
        current_saved = {}
        for key in ("mcpServers", "mcp_servers"):
            servers = settings.get(key)
            if isinstance(servers, dict) \
                    and record["name"] in servers:
                current_saved[key] = {
                    record["name"]: servers[record["name"]]}
        if current_saved:
            _write_json_atomic(
                os.path.join(current_backup,
                             "previous-mcp-spec.json"),
                current_saved)
        restored_spec = None
        if record["name"] in saved_specs and not any(
                key in saved_specs
                for key in ("mcpServers", "mcp_servers")):
            saved_specs = {"mcpServers": saved_specs}
        for key, mapping in saved_specs.items():
            if key not in ("mcpServers", "mcp_servers"):
                continue
            servers = settings.setdefault(key, {})
            if record["name"] in mapping:
                servers[record["name"]] = copy.deepcopy(
                    mapping[record["name"]])
                restored_spec = mapping[record["name"]]
        _write_json_atomic(
            os.path.join(profile_home, "settings.json"), settings)
        if restored_spec is not None:
            record["spec"] = copy.deepcopy(restored_spec)
    registry = load_registry(profile_home)
    key = record["kind"] + ":" + record["name"]
    updated = dict(registry["entries"][key])
    updated.update({
        "version": previous_version,
        "checksum": previous_checksum,
        "previous_version": record["version"],
        "previous_checksum": record["checksum"],
        "backup": current_backup,
        "installed_via": "rollback",
        "installed_at": _now_iso(),
    })
    if file_hashes:
        updated["files"] = file_hashes
    if record["kind"] == "mcp" and "spec" in record:
        updated["spec"] = record["spec"]
    registry["entries"][key] = updated
    _save_registry(profile_home, registry)
    return {
        "action": "rollback", "kind": record["kind"],
        "name": record["name"], "version": previous_version,
        "rolled_back_from": record["version"],
        "backup": current_backup, "approval_phrase": phrase,
        "record": updated,
    }

def resolve_update_policy(profile_home: str) -> dict:
    """Mode + check interval from profile settings, env on top.

    Profile settings are the operator's own scope; workspace
    settings never reach this (the keys are untrusted-blocked and
    this reader only opens the profile file).
    """
    settings = {}
    try:
        settings = _read_settings(profile_home)
    except MarketplaceError:
        settings = {}
    raw_mode = os.environ.get(
        "STYX_MARKETPLACE_UPDATE_MODE", "").strip()
    if not raw_mode:
        raw_mode = settings.get("marketplace_update_mode", "")
    mode, warning = normalize_update_mode(raw_mode)
    raw_hours = os.environ.get(
        "STYX_MARKETPLACE_UPDATE_CHECK_HOURS", "")
    if raw_hours == "":
        raw_hours = settings.get(
            "marketplace_update_check_hours",
            DEFAULT_UPDATE_CHECK_HOURS)
    try:
        hours = float(raw_hours)
        if hours != hours or hours in (float("inf"),
                                       float("-inf")):
            raise ValueError("not finite")
        if hours == int(hours):
            hours = int(hours)
    except (TypeError, ValueError):
        hours = DEFAULT_UPDATE_CHECK_HOURS
        warning = (warning + " " if warning else "") + (
            "marketplace_update_check_hours %r is not a number; "
            "using %s" % (raw_hours, DEFAULT_UPDATE_CHECK_HOURS))
    return {"mode": mode, "check_hours": hours, "warning": warning}


def set_update_mode(profile_home: str, mode: str) -> dict:
    """Persist the policy mode in profile settings (operator scope)."""
    mode = str(mode or "").strip().lower()
    if mode not in UPDATE_MODES:
        raise MarketplaceError(
            "update mode must be one of: %s" % ", ".join(UPDATE_MODES))
    settings = _read_settings(profile_home)
    settings["marketplace_update_mode"] = mode
    _write_json_atomic(
        os.path.join(profile_home, "settings.json"), settings)
    return resolve_update_policy(profile_home)

# ---------------------------------------------------------------------------
# CLI surface (wired minimally from cli.py)
# ---------------------------------------------------------------------------

def _clean(text) -> str:
    """Strip terminal escapes/control chars from catalog text."""
    return re.sub(r"[\x00-\x1f\x7f]", " ", str(text or ""))


def _print_entry(entry: CatalogEntry, installed_keys: set) -> None:
    marker = " [installed]" if entry.key in installed_keys else ""
    print("%s %s %s%s  %s" % (
        entry.kind, entry.ref, _clean(entry.publisher) or "-",
        marker, _clean(entry.description)))
    print("    source: %s (%s)  sha256:%s"
          % (_clean(entry.source), entry.source_kind,
             entry.checksum[:12]))


def _print_findings(findings) -> None:
    if not findings:
        print("    security scan: no findings")
        return
    for finding in findings:
        print("    [%s] %s (%s): %s" % (
            finding["severity"], finding["code"],
            _clean(finding["path"]), _clean(finding["message"])))


def _confirm_exact(phrase: str, approve: str, input_fn,
                   stream=None) -> str:
    if approve:
        return approve
    print("Type exactly to approve:", file=stream)
    print("  %s" % phrase, file=stream)
    try:
        return input_fn("> ").strip()
    except (EOFError, KeyboardInterrupt):
        return ""


def cli_marketplace(args, profile_home: str, input_fn=None) -> int:
    """`styx marketplace ...` against one resolved profile home."""
    input_fn = input_fn or input
    action = args.action
    words = list(getattr(args, "name", []) or [])
    kind = getattr(args, "kind", "") or ""
    as_json = bool(getattr(args, "json", False))
    try:
        if action == "list" and getattr(args, "installed", False):
            records = installed_entries(profile_home)
            if as_json:
                print(json.dumps(records, indent=2, sort_keys=True))
            elif not records:
                print("no marketplace entries installed in %s"
                      % profile_home)
            else:
                for record in records:
                    print("%s %s@%s  sha256:%s  from %s" % (
                        record["kind"], record["name"],
                        record["version"],
                        record["checksum"][:12],
                        record["source"]))
            return 0

        if action == "auto-update":
            if len(words) > 1:
                print("Styx: expected at most one mode",
                      file=sys.stderr)
                return 2
            if words:
                policy = set_update_mode(profile_home, words[0])
            else:
                policy = resolve_update_policy(profile_home)
            if as_json:
                print(json.dumps(policy, indent=2, sort_keys=True))
            else:
                print("marketplace update mode: %s "
                      "(check every %s hours; 0 disables the "
                      "scheduled check)"
                      % (policy["mode"], policy["check_hours"]))
                print("modes: off (never check), check (report "
                      "only), approve (exact phrase per update), "
                      "auto (gated: same source/publisher, risk "
                      "not higher, backup retained)")
                if policy["warning"]:
                    print("warning: %s" % policy["warning"],
                          file=sys.stderr)
            return 0

        catalog = load_catalog(
            sources=default_sources(
                profile_home,
                extra=getattr(args, "catalog", []) or []))
        installed = {record["kind"] + ":" + record["name"]
                     for record in installed_entries(profile_home)}

        if action in ("list", "search"):
            query = " ".join(words) if action == "search" else ""
            entries = catalog.search(query, kind=kind)
            if as_json:
                print(json.dumps(
                    [entry.to_dict() for entry in entries],
                    indent=2, sort_keys=True))
            elif not entries:
                print("no catalog entries match")
            else:
                for entry in entries:
                    _print_entry(entry, installed)
            return 0

        if action == "check-updates":
            report = check_updates(profile_home, catalog=catalog)
            record_update_check(profile_home, report,
                                touch_throttle=False)
            policy = resolve_update_policy(profile_home)
            report["mode"] = policy["mode"]
            if as_json:
                print(json.dumps(report, indent=2, sort_keys=True))
            elif not report["entries"]:
                print("no marketplace entries installed")
            else:
                for item in report["entries"]:
                    line = "%s %s@%s: %s" % (
                        item["kind"], item["name"],
                        item["installed_version"], item["status"])
                    if item["status"] == "update_available":
                        line += " -> %s" % item["latest_version"]
                    print(line)
                    if item["detail"]:
                        print("    %s" % _clean(item["detail"]))
                print("mode: %s; %d update(s) available, %d "
                      "alarm(s)" % (policy["mode"],
                                    report["updates_available"],
                                    report["alarms"]))
            return 1 if report["alarms"] else 0

        if action == "rollback":
            if len(words) != 1:
                print("Styx: rollback needs one entry name",
                      file=sys.stderr)
                return 2
            record = _find_installed(profile_home, words[0],
                                     kind=kind)
            phrase = approval_phrase(
                "rollback", record["kind"], record["name"],
                record.get("previous_version", ""),
                record.get("previous_checksum", ""))
            if not as_json:
                print("rollback %s %s %s -> %s (backup: %s)"
                      % (record["kind"], record["name"],
                         record["version"],
                         record.get("previous_version", "?"),
                         _clean(record.get("backup", ""))))
            if getattr(args, "dry_run", False):
                if as_json:
                    print(json.dumps(
                        {"dry_run": True,
                         "approval_phrase": phrase},
                        indent=2, sort_keys=True))
                else:
                    print("dry run: nothing changed; approve "
                          "with exactly: %s" % phrase)
                return 0
            approval = _confirm_exact(
                phrase, getattr(args, "approve", ""), input_fn,
                stream=sys.stderr if as_json else None)
            result = rollback_entry(profile_home, words[0],
                                    kind=kind, approval=approval)
            if as_json:
                print(json.dumps(result, indent=2, sort_keys=True,
                                 default=str))
            else:
                print("rolled back %s %s %s -> %s"
                      % (result["kind"], result["name"],
                         result["rolled_back_from"],
                         result["version"]))
            return 0

        if action == "update":
            if len(words) > 1:
                print("Styx: expected a single entry name",
                      file=sys.stderr)
                return 2
            policy = resolve_update_policy(profile_home)
            mode = policy["mode"]
            report = check_updates(profile_home, catalog=catalog)
            wanted_name = words[0].partition("@")[0] if words else ""
            wanted_version = (words[0].partition("@")[2]
                              if words else "")
            pending = [item for item in report["entries"]
                       if item["status"] == "update_available"
                       and (not wanted_name
                            or item["name"] == wanted_name)
                       and (not wanted_version
                            or item["latest_version"]
                            == wanted_version)
                       and (not kind or item["kind"] == kind)]
            alarms = [item for item in report["entries"]
                      if item["status"] == "repin_alarm"
                      and (not wanted_name
                           or item["name"] == wanted_name)
                      and (not kind or item["kind"] == kind)]
            for item in alarms:
                print("Styx: %s %s: %s" % (
                    item["kind"], item["name"],
                    _clean(item["detail"])), file=sys.stderr)
            if words and not pending and not alarms:
                if as_json:
                    print(json.dumps(
                        {"mode": mode, "updated": [],
                         "error": "no update available for %r"
                                  % words[0]},
                        indent=2, sort_keys=True))
                print("no update available for %r" % words[0],
                      file=sys.stderr)
                return 1
            if not pending:
                if as_json:
                    print(json.dumps(
                        {"mode": mode, "updated": [],
                         "report": report},
                        indent=2, sort_keys=True))
                else:
                    print("everything installed is up to date "
                          "(mode: %s)" % mode)
                return 1 if alarms else 0
            if mode in ("off", "check"):
                if as_json:
                    print(json.dumps(
                        {"mode": mode, "updated": [],
                         "pending": pending},
                        indent=2, sort_keys=True))
                for item in pending:
                    print("%s %s %s -> %s available"
                          % (item["kind"], item["name"],
                             item["installed_version"],
                             item["latest_version"]),
                          file=sys.stderr if as_json else None)
                print("Styx: marketplace_update_mode is %s; "
                      "nothing installed. Enable with: styx "
                      "marketplace auto-update approve" % mode,
                      file=sys.stderr)
                return 1
            updated = []
            failures = []
            for item in pending:
                entry = catalog.find(
                    "%s@%s" % (item["name"], item["latest_version"]),
                    kind=item["kind"])
                phrase = approval_phrase(
                    "update", entry.kind, entry.name, entry.version,
                    entry.checksum)
                if getattr(args, "dry_run", False):
                    if as_json:
                        updated.append({
                            "dry_run": True, "kind": entry.kind,
                            "name": entry.name,
                            "from": item["installed_version"],
                            "to": entry.version,
                            "approval_phrase": phrase})
                    else:
                        print("dry run: %s %s %s -> %s; approve "
                              "with exactly: %s"
                              % (entry.kind, entry.name,
                                 item["installed_version"],
                                 entry.version, phrase))
                    continue
                approval = ""
                if mode == "approve":
                    # Informed approval: same facts install
                    # shows, plus continuity warnings auto would
                    # demote on.
                    plan = plan_install(
                        entry, profile_home,
                        trusted_sources=getattr(
                            args, "trust_source", []),
                        trusted_publishers=getattr(
                            args, "trust_publisher", []))
                    stream = sys.stderr if as_json else None
                    print("update %s %s %s -> %s from %s (%s%s)"
                          % (entry.kind, entry.name,
                             item["installed_version"],
                             entry.version, _clean(entry.source),
                             entry.source_kind,
                             ", trusted" if plan.trusted else ""),
                          file=stream)
                    print("    publisher: %s  sha256:%s"
                          % (_clean(entry.publisher) or "-",
                             entry.checksum), file=stream)
                    print("    destination: %s" % plan.destination,
                          file=stream)
                    print("    risk: %s" % plan.scan["risk"],
                          file=stream)
                    for finding in plan.scan["findings"]:
                        print("    [%s] %s (%s): %s"
                              % (finding["severity"],
                                 finding["code"],
                                 _clean(finding["path"]),
                                 _clean(finding["message"])),
                              file=stream)
                    if entry.source != item["source"]:
                        print("    warning: source changed "
                              "(%s -> %s)"
                              % (_clean(item["source"]),
                                 _clean(entry.source)),
                              file=stream)
                    if entry.publisher != item["publisher"]:
                        print("    warning: publisher changed "
                              "(%s -> %s)"
                              % (_clean(item["publisher"]),
                                 _clean(entry.publisher)),
                              file=stream)
                    approval = _confirm_exact(
                        phrase, getattr(args, "approve", ""),
                        input_fn,
                        stream=sys.stderr if as_json else None)
                try:
                    result = update_entry(
                        entry, profile_home, mode=mode,
                        approval=approval,
                        trusted_sources=getattr(
                            args, "trust_source", []),
                        trusted_publishers=getattr(
                            args, "trust_publisher", []))
                except MarketplaceError as exc:
                    failures.append(str(exc))
                    print("Styx: %s" % exc, file=sys.stderr)
                    continue
                updated.append(result)
                if not as_json:
                    print("updated %s %s %s -> %s (backup: %s)"
                          % (entry.kind, entry.name,
                             result["previous_version"],
                             entry.version,
                             result.get("backup") or "none"))
            if as_json:
                print(json.dumps(
                    {"mode": mode, "updated": updated,
                     "failures": failures},
                    indent=2, sort_keys=True, default=str))
            return 1 if failures or alarms else 0

        if len(words) > 1:
            print("Styx: expected a single entry name, got %r"
                  % " ".join(words), file=sys.stderr)
            return 2
        ref = words[0] if words else ""

        if action == "install":
            entry = catalog.find(ref, kind=kind)
            plan = plan_install(
                entry, profile_home,
                trusted_sources=getattr(args, "trust_source", []),
                trusted_publishers=getattr(
                    args, "trust_publisher", []))
            if as_json:
                print(json.dumps(plan.to_dict(), indent=2,
                                 sort_keys=True))
            else:
                print("install %s %s from %s (%s%s)"
                      % (entry.kind, entry.ref, entry.source,
                         entry.source_kind,
                         ", trusted" if plan.trusted else ""))
                print("    publisher: %s  sha256:%s"
                      % (entry.publisher or "-", entry.checksum))
                print("    destination: %s" % plan.destination)
                print("    risk: %s" % plan.scan["risk"])
                _print_findings(plan.scan["findings"])
                if plan.existing_unmanaged:
                    print("    note: destination exists and is "
                          "not marketplace-managed%s"
                          % ("; --force will back it up"
                             if getattr(args, "force", False)
                             else "; install will refuse "
                                  "without --force"))
            if plan.already_installed:
                print("%s %s is already installed at this exact "
                      "checksum" % (entry.kind, entry.ref),
                      file=sys.stderr if as_json else None)
                return 0
            if getattr(args, "dry_run", False):
                if not as_json:
                    print("dry run: nothing installed; approve "
                          "with exactly: %s" % plan.phrase)
                return 0
            approval = _confirm_exact(
                plan.phrase, getattr(args, "approve", ""), input_fn,
                stream=sys.stderr if as_json else None)
            result = install_entry(
                entry, profile_home, approval=approval,
                trusted_sources=getattr(args, "trust_source", []),
                trusted_publishers=getattr(
                    args, "trust_publisher", []),
                force=bool(getattr(args, "force", False)))
            if as_json:
                print(json.dumps(result, indent=2, sort_keys=True,
                                 default=str))
            else:
                print("installed %s %s into %s"
                      % (entry.kind, entry.ref, plan.destination))
                if result.get("backup"):
                    print("previous destination backed up to %s"
                          % result["backup"])
            return 0

        if action == "remove":
            plan = plan_remove(profile_home, ref, kind=kind)
            if as_json:
                print(json.dumps(plan, indent=2, sort_keys=True))
            else:
                print("remove %s %s from %s"
                      % (plan["kind"], plan["ref"],
                         plan["destination"]))
            if getattr(args, "dry_run", False):
                if not as_json:
                    print("dry run: nothing removed; approve "
                          "with exactly: %s"
                          % plan["approval_phrase"])
                return 0
            approval = _confirm_exact(
                plan["approval_phrase"],
                getattr(args, "approve", ""), input_fn,
                stream=sys.stderr if as_json else None)
            result = remove_installed(
                profile_home, ref, kind=kind, approval=approval,
                force=bool(getattr(args, "force", False)))
            if as_json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                print("removed %s %s"
                      % (result["kind"], result["ref"]))
            return 0

        if action == "verify":
            report = {"installed": None, "catalog": None}
            ok = True
            if ref:
                try:
                    report["installed"] = verify_installed(
                        profile_home, ref, kind=kind)
                    ok = ok and report["installed"]["ok"]
                except MarketplaceError:
                    report["installed"] = None
                try:
                    entry = catalog.find(ref, kind=kind)
                except MarketplaceError:
                    entry = None
                if entry is not None:
                    report["catalog"] = verify_entry(entry)
                    ok = ok and report["catalog"]["ok"]
                if report["installed"] is None and \
                        report["catalog"] is None:
                    raise MarketplaceError(
                        "%r is neither installed nor in the "
                        "catalog" % ref)
            else:
                report["installed"] = verify_installed(profile_home)
                ok = report["installed"]["ok"]
            if as_json:
                print(json.dumps(report, indent=2, sort_keys=True))
            else:
                installed_report = report["installed"]
                if installed_report:
                    if not installed_report["entries"]:
                        print("no marketplace entries installed")
                    for item in installed_report["entries"]:
                        print("%s %s: %s" % (
                            item["kind"], item["ref"],
                            "ok" if item["ok"] else "PROBLEMS"))
                        for problem in item["problems"]:
                            print("    %s" % problem)
                if report["catalog"]:
                    item = report["catalog"]
                    print("catalog %s %s: checksum ok, risk %s"
                          % (item["kind"], item["ref"],
                             item["risk"]))
                    _print_findings(item["findings"])
            return 0 if ok else 1
    except MarketplaceError as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 1
    print("unknown marketplace action", file=sys.stderr)
    return 2
