"""``styx doctor``: onboarding and setup diagnostics (Stage 15).

The parity gap this closes is the missing first-run health check:
Hermes ships ``hermes doctor`` and Claude Code surfaces setup
problems in its onboarding, while Styx previously left a new user to
discover a missing key, an untrusted workspace, a corrupt event log,
or an unavailable sandbox backend by failing a run. Doctor inspects
the same configuration the CLI would use and reports each subsystem
as ok, warn, or fail with a concrete fix.

Design rules:

- Read-only. Doctor never creates directories, never opens the event
  database for writing, never launches a browser or a sandbox probe,
  and never contacts the network. Writability of a directory that
  does not exist yet is judged from its nearest existing ancestor,
  and the detail says so.
- Secret-safe. Environment variables are reported by name plus
  present/absent only. Key, token, password, and passphrase values
  are never read into a detail string; neither are voice commands,
  MCP env/headers, or CDP URLs, which operators could embed a
  credential in.
- Isolated. Each check is a small function returning one dict with
  ``name``, ``status`` (``ok``/``warn``/``fail``), ``detail``, and
  ``fix``. ``run_doctor`` catches any exception a check raises and
  turns it into a fail entry, so one broken subsystem cannot crash
  the whole report.
- Honest severity. ``fail`` is reserved for things that break runs
  or corrupt state (invalid settings JSON, an unwritable workspace,
  a corrupt event log, a required-but-unavailable sandbox, an
  unknown provider, Python below 3.10). Optional subsystems that
  are merely unconfigured (gateway, voice, browser, a missing
  provider key while the offline mock still works) are ``warn``.
  The CLI exits 1 only when a check fails.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import urllib.parse

from styx_harness import __version__

# Provider names build_provider() in cli.py accepts. Kept as data
# here so doctor does not import the CLI (which imports doctor).
ROUTER_PROVIDERS = ("styx_router", "openai_compatible",
                    "nine_router", "9router")
KNOWN_PROVIDERS = ROUTER_PROVIDERS + ("anthropic", "mock")

# Gateway credential env names per platform (see gateway.py). Email
# needs all four; the others need their single token/number. Only
# the names are ever reported, never the values.
GATEWAY_ENV = {
    "telegram": ("STYX_TELEGRAM_TOKEN",),
    "discord": ("STYX_DISCORD_TOKEN",),
    "slack": ("STYX_SLACK_TOKEN",),
    "email": ("STYX_EMAIL_ADDRESS", "STYX_EMAIL_PASSWORD",
              "STYX_EMAIL_IMAP_HOST", "STYX_EMAIL_SMTP_HOST"),
    "signal": ("STYX_SIGNAL_NUMBER",),
    "whatsapp": ("STYX_WHATSAPP_TOKEN",
                 "STYX_WHATSAPP_PHONE_NUMBER_ID",
                 "STYX_WHATSAPP_VERIFY_TOKEN",
                 "STYX_WHATSAPP_APP_SECRET"),
}


def _entry(name: str, status: str, detail: str, fix: str = "") -> dict:
    return {"name": name, "status": status,
            "detail": detail, "fix": fix}


def _present(env_name: str) -> bool:
    return bool(os.environ.get(env_name, "").strip())


def _styx_home(config) -> str:
    home = str(getattr(config, "styx_home", "") or "").strip()
    if home:
        return os.path.abspath(os.path.expanduser(home))
    env_home = os.environ.get("STYX_HOME", "").strip()
    if env_home:
        return os.path.abspath(os.path.expanduser(env_home))
    return os.path.join(os.path.expanduser("~"), ".styx")


def _workspace(config) -> str:
    raw = str(getattr(config, "workspace", "") or "./workspace")
    return os.path.abspath(os.path.expanduser(raw))


def _data_dir(config) -> str:
    raw = str(getattr(config, "data_dir", "") or "./data")
    return os.path.abspath(os.path.expanduser(raw))


def _settings_paths(config) -> dict:
    workspace = _workspace(config)
    return {
        "user": os.path.join(_styx_home(config), "settings.json"),
        "project": os.path.join(workspace, ".styx", "settings.json"),
        "local": os.path.join(workspace, ".styx",
                              "settings.local.json"),
    }


def _read_settings(config):
    """(scope -> (path, exists, data-or-None, error-or-None)).

    Doctor re-reads the files itself instead of trusting
    ``config.loaded_settings``: the settings loader deliberately
    swallows invalid JSON into a warning so the CLI keeps working,
    which is exactly the silent failure doctor exists to surface.
    """
    result = {}
    for scope, path in _settings_paths(config).items():
        if not os.path.exists(path):
            result[scope] = (path, False, None, None)
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError) as exc:
            result[scope] = (path, True, None, str(exc))
            continue
        if not isinstance(data, dict):
            result[scope] = (path, True, None,
                             "top-level JSON is not an object")
            continue
        result[scope] = (path, True, data, None)
    return result


def _dir_state(path: str):
    """(status, detail) for a directory doctor must not create.

    Existing directory: writable or not. Missing directory: judged
    by the nearest existing ancestor, because that is what decides
    whether the first real run can create it.
    """
    if os.path.isdir(path):
        if os.access(path, os.W_OK | os.X_OK):
            return "ok", "%s exists and is writable" % path
        return "fail", "%s exists but is not writable" % path
    if os.path.exists(path):
        return "fail", "%s exists but is not a directory" % path
    ancestor = os.path.dirname(path)
    while ancestor and not os.path.exists(ancestor):
        parent = os.path.dirname(ancestor)
        if parent == ancestor:
            break
        ancestor = parent
    if ancestor and os.path.isdir(ancestor) \
            and os.access(ancestor, os.W_OK | os.X_OK):
        return "ok", ("%s does not exist yet; parent %s is writable "
                      "so it can be created on first run (doctor "
                      "creates nothing)" % (path, ancestor))
    return "fail", ("%s does not exist and no writable parent was "
                    "found (nearest existing ancestor: %s)"
                    % (path, ancestor or "(none)"))


# -- individual checks -------------------------------------------------
# Each takes the resolved StyxConfig and returns one entry dict.
# run_doctor resolves them by name through module globals so tests
# (and embedders) can monkeypatch a single check.

def check_python(config) -> dict:
    version = ".".join(str(part) for part in sys.version_info[:3])
    if sys.version_info >= (3, 10):
        return _entry("python", "ok",
                      "Python %s at %s" % (version, sys.executable))
    return _entry(
        "python", "fail",
        "Python %s at %s; Styx needs 3.10 or newer"
        % (version, sys.executable),
        fix="install Python 3.10+ or point STYX_PYTHON at one")


def check_styx_version(config) -> dict:
    return _entry("styx_version", "ok", "styx %s" % __version__)


def check_workspace(config) -> dict:
    workspace = _workspace(config)
    if not os.path.exists(workspace):
        return _entry(
            "workspace", "fail",
            "workspace %s does not exist" % workspace,
            fix="create it or pass --workspace <existing directory>")
    if not os.path.isdir(workspace):
        return _entry(
            "workspace", "fail",
            "workspace %s is not a directory" % workspace,
            fix="pass --workspace <directory>")
    if not os.access(workspace, os.W_OK | os.X_OK):
        return _entry(
            "workspace", "fail",
            "workspace %s is not writable; edits and checkpoints "
            "will fail" % workspace,
            fix="fix permissions on %s or choose another "
                "--workspace" % workspace)
    return _entry("workspace", "ok",
                  "%s exists and is writable" % workspace)


def check_styx_home(config) -> dict:
    status, detail = _dir_state(_styx_home(config))
    fix = "" if status == "ok" else (
        "make the profile home writable or set STYX_HOME / "
        "--profile to a writable location")
    return _entry("styx_home", status, detail, fix=fix)


def check_data_dir(config) -> dict:
    status, detail = _dir_state(_data_dir(config))
    fix = "" if status == "ok" else (
        "make the data directory writable or pass "
        "--data-dir <writable directory>")
    return _entry("data_dir", status, detail, fix=fix)


def check_settings(config) -> dict:
    scopes = _read_settings(config)
    broken = ["%s settings at %s: %s" % (scope, path, error)
              for scope, (path, _exists, _data, error)
              in scopes.items() if error]
    if broken:
        return _entry(
            "settings", "fail",
            "invalid settings file(s): " + "; ".join(broken),
            fix="fix the JSON in the file(s) above; until then "
                "Styx ignores that scope")
    present = [scope for scope, (_path, exists, _data, _error)
               in scopes.items() if exists]
    if not present:
        return _entry("settings", "ok",
                      "no settings files present; defaults apply "
                      "(user %s, project/local under "
                      "<workspace>/.styx/)"
                      % scopes["user"][0])
    return _entry("settings", "ok",
                  "settings parse cleanly: %s"
                  % ", ".join("%s (%s)" % (scope, scopes[scope][0])
                              for scope in present))


def check_workspace_trust(config) -> dict:
    workspace = _workspace(config)
    loaded = getattr(config, "loaded_settings", None)
    if loaded is not None and hasattr(loaded, "trusted"):
        trusted = bool(loaded.trusted)
    elif getattr(config, "trust_workspace", False):
        trusted = True
    else:
        from styx_harness.settings import is_trusted

        trusted = is_trusted(workspace, styx_home=_styx_home(config))
    if trusted:
        return _entry("workspace_trust", "ok",
                      "workspace %s is trusted; project hooks, "
                      "allow rules, skills, MCP, and plugins load"
                      % workspace)
    return _entry(
        "workspace_trust", "warn",
        "workspace %s is not trusted; project hooks, permission "
        "allow rules, skills, MCP servers, and plugins are dropped"
        % workspace,
        fix="styx trust --workspace %s" % workspace)


def _safe_url(raw: str) -> str:
    """Scheme/host/port/path only: never userinfo or query."""
    try:
        parts = urllib.parse.urlsplit(str(raw or ""))
    except ValueError:
        return "(unparseable URL)"
    if not parts.scheme or not parts.netloc:
        return "(not a URL)"
    host = parts.hostname or ""
    if parts.port:
        host = "%s:%d" % (host, parts.port)
    return "%s://%s%s" % (parts.scheme, host, parts.path or "")


def check_provider(config) -> dict:
    provider = str(getattr(config, "provider", "") or "").strip().lower()
    model = ""
    effective = getattr(config, "effective_model", None)
    if callable(effective):
        model = str(effective() or "")
    if provider == "mock":
        return _entry("provider", "ok",
                      "provider mock (offline, scripted); no key "
                      "or network needed")
    if provider not in KNOWN_PROVIDERS:
        return _entry(
            "provider", "fail",
            "unknown provider %r" % (provider or "(empty)"),
            fix="use --provider styx_router, openai_compatible, "
                "anthropic, or mock")
    if provider == "anthropic":
        key_env = str(getattr(config, "anthropic_api_key_env", "")
                      or "ANTHROPIC_API_KEY")
        route = "anthropic at %s" % _safe_url(
            getattr(config, "anthropic_base_url", ""))
    else:
        key_env = str(getattr(config, "api_key_env", "")
                      or "STYX_API_KEY")
        route = "%s at %s" % (provider,
                              _safe_url(getattr(config, "base_url", "")))
    problems = []
    if not _present(key_env):
        problems.append("%s is absent" % key_env)
    if not model:
        problems.append("no model is configured")
    detail = "provider route %s, model %s, key env %s %s" % (
        route, model or "(not set)", key_env,
        "present" if _present(key_env) else "absent")
    if not problems:
        return _entry("provider", "ok", detail)
    fixes = []
    if not _present(key_env):
        fixes.append("export %s=<your key> (the offline mock "
                     "provider and `styx demo` work without it)"
                     % key_env)
    if not model:
        fixes.append("pass --model <model> or set STYX_MODEL")
    return _entry("provider", "warn",
                  detail + "; " + "; ".join(problems),
                  fix="; ".join(fixes))


def check_event_db(config) -> dict:
    path = os.path.join(_data_dir(config), "events.sqlite3")
    if not os.path.exists(path):
        return _entry("event_db", "ok",
                      "no event database at %s yet; it is created "
                      "on first run" % path)
    # Read-only URI open: doctor must not create WAL sidecars,
    # checkpoint, or otherwise mutate the log it is inspecting.
    uri = "file:%s?mode=ro" % urllib.parse.quote(path, safe="/:")
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        return _entry("event_db", "fail",
                      "event database %s cannot be opened: %s"
                      % (path, exc),
                      fix="restore %s from backup or move it aside "
                          "to start a fresh log" % path)
    try:
        try:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
        except sqlite3.Error as exc:
            return _entry("event_db", "fail",
                          "event database %s failed integrity_check: "
                          "%s" % (path, exc),
                          fix="restore %s from backup or move it "
                              "aside to start a fresh log" % path)
        verdicts = [str(row[0]) for row in rows]
        if verdicts != ["ok"]:
            return _entry("event_db", "fail",
                          "event database %s failed integrity_check: "
                          "%s" % (path, "; ".join(verdicts[:5])),
                          fix="restore %s from backup or move it "
                              "aside to start a fresh log" % path)
        table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='events'").fetchone()
        if table is None:
            return _entry("event_db", "warn",
                          "event database %s passes integrity_check "
                          "but has no events table yet" % path,
                          fix="run any styx command once; if this "
                              "persists, move %s aside" % path)
        events = conn.execute(
            "SELECT session_id, type, created_at, payload_json, "
            "prev_hash, event_hash FROM events ORDER BY seq ASC"
        ).fetchall()
    finally:
        conn.close()
    # Hash-chain verification reuses the store's own hash helpers so
    # doctor can never drift from the writer's definition. Reading
    # rows directly avoids EventStore(), whose constructor creates
    # directories and schema.
    from styx_harness.events.store import (
        GENESIS_HASH, _canonical_json, _event_hash)

    prev_by_session = {}
    for session_id, event_type, created_at, payload_json, \
            prev_hash, event_hash in events:
        expected_prev = prev_by_session.get(session_id, GENESIS_HASH)
        broken = prev_hash != expected_prev
        if not broken:
            broken = _event_hash(prev_hash, session_id, event_type,
                                 created_at,
                                 payload_json) != event_hash
        if not broken:
            try:
                payload = json.loads(payload_json) \
                    if payload_json else {}
            except ValueError:
                broken = True
            else:
                broken = _canonical_json(payload) != payload_json
        if broken:
            return _entry(
                "event_db", "fail",
                "event database %s passes integrity_check but the "
                "hash chain is broken in session %s (tampered or "
                "corrupt log)" % (path, session_id),
                fix="restore %s from backup or move it aside to "
                    "start a fresh log" % path)
        prev_by_session[session_id] = event_hash
    return _entry("event_db", "ok",
                  "event database %s: integrity_check ok, hash "
                  "chain verified over %d event(s) in %d session(s)"
                  % (path, len(events), len(prev_by_session)))


def check_sandbox(config) -> dict:
    mode = str(getattr(config, "sandbox", "") or "off")
    required = bool(getattr(config, "sandbox_required", False))
    if sys.platform.startswith("linux"):
        backend, binary = "bubblewrap", "bwrap"
        install = "install bubblewrap (provides bwrap)"
    elif sys.platform == "darwin":
        backend, binary = "sandbox-exec", "sandbox-exec"
        install = "sandbox-exec ships with macOS; check PATH"
    else:
        backend, binary = "", ""
        install = ("no sandbox backend exists on this platform; "
                   "use Linux (bubblewrap) or macOS (sandbox-exec) "
                   "for sandboxed commands")
    found = shutil.which(binary) if binary else None
    if found:
        return _entry("sandbox", "ok",
                      "sandbox mode %s%s; backend %s available at %s"
                      % (mode, " (required)" if required else "",
                         backend, found))
    detail = ("sandbox mode %s%s; no sandbox backend available on "
              "this platform (%s)%s"
              % (mode, " (required)" if required else "",
                 binary or "unsupported platform",
                 "" if mode != "off" else
                 "; commands currently run unsandboxed because "
                 "the mode is off"))
    if required:
        return _entry("sandbox", "fail", detail,
                      fix=install + ", or drop --sandbox-required")
    return _entry("sandbox", "warn", detail,
                  fix=install + " before enabling --sandbox "
                      "workspace-write/read-only")


def check_browser(config) -> dict:
    if not getattr(config, "browser_enabled", True):
        return _entry("browser", "ok",
                      "browser tool disabled by configuration")
    if str(getattr(config, "browser_cdp_url", "") or "").strip() \
            or os.environ.get("STYX_BROWSER_CDP_URL", "").strip():
        return _entry("browser", "ok",
                      "browser CDP endpoint configured (not probed; "
                      "`styx browser check` verifies it answers)")
    from styx_harness.tools.browser import find_browser_executable

    executable = find_browser_executable(
        str(getattr(config, "browser_executable", "") or ""))
    if executable:
        return _entry("browser", "ok",
                      "browser executable found: %s" % executable)
    configured = bool(str(getattr(config, "browser_executable", "")
                          or "").strip()
                      or os.environ.get("STYX_BROWSER_EXECUTABLE",
                                        "").strip())
    return _entry(
        "browser", "warn",
        ("configured browser executable was not found"
         if configured else
         "no Chromium-family browser executable found and no CDP "
         "endpoint configured"),
        fix="install Chrome, Chromium, Edge, or Brave, or set "
            "STYX_BROWSER_EXECUTABLE / STYX_BROWSER_CDP_URL")


def check_git(config) -> dict:
    found = shutil.which("git")
    if found:
        return _entry("git", "ok", "git found at %s" % found)
    return _entry("git", "warn",
                  "git not found on PATH; shadow-git checkpoints "
                  "and worktree isolation are degraded",
                  fix="install git and put it on PATH")


def check_gateway(config) -> dict:
    configured = []
    partial = []
    absent = []
    for platform in sorted(GATEWAY_ENV):
        names = GATEWAY_ENV[platform]
        present = [name for name in names if _present(name)]
        if len(present) == len(names):
            configured.append("%s (%s present)"
                              % (platform, ", ".join(names)))
        elif present:
            missing = [name for name in names if name not in present]
            partial.append("%s (missing %s)"
                           % (platform, ", ".join(missing)))
        else:
            absent.append(platform)
    if configured:
        detail = "gateway configured: " + "; ".join(configured)
        if partial:
            detail += "; partially configured: " + "; ".join(partial)
        return _entry("gateway", "ok", detail)
    detail = "no gateway platform configured (checked env names: %s)" \
        % ", ".join(name for names in GATEWAY_ENV.values()
                    for name in names)
    if partial:
        detail += "; partially configured: " + "; ".join(partial)
    return _entry(
        "gateway", "warn", detail,
        fix="set e.g. STYX_TELEGRAM_TOKEN to run `styx gateway "
            "telegram run`; gateway is optional")


def check_voice(config) -> dict:
    # Configured-or-not only: the command strings themselves are
    # operator argv templates and are not echoed, and neither is
    # any realtime key. Live-loop readiness rides along in the
    # detail; `styx voice doctor` has the per-stage checks.
    from styx_harness.voice_live import LiveVoiceOptions

    options = LiveVoiceOptions.from_config(config)
    tts = options.tts_backend != "none"
    stt = options.stt_backend != "none"
    live = "live loop ready" if options.live_ready else \
        "live loop missing %s" % "; ".join(options.missing())
    if tts and stt:
        return _entry("voice", "ok",
                      "voice TTS (%s) and STT (%s) configured; %s"
                      % (options.tts_backend, options.stt_backend,
                         live))
    if tts or stt:
        missing = "STT (STYX_VOICE_STT_COMMAND)" if tts \
            else "TTS (STYX_VOICE_TTS_COMMAND)"
        return _entry("voice", "warn",
                      "voice %s configured, %s not; %s"
                      % ("TTS" if tts else "STT", missing, live),
                      fix="set %s or STYX_VOICE_REALTIME_BASE_URL "
                          "for the other direction"
                          % missing.split(" ")[-1].strip("()"))
    return _entry("voice", "warn",
                  "voice TTS/STT not configured "
                  "(STYX_VOICE_TTS_COMMAND / STYX_VOICE_STT_COMMAND "
                  "/ STYX_VOICE_REALTIME_BASE_URL unset); %s" % live,
                  fix="set STYX_VOICE_TTS_COMMAND and/or "
                      "STYX_VOICE_STT_COMMAND, or "
                      "STYX_VOICE_REALTIME_BASE_URL; voice is "
                      "optional")


def check_memory_files(config) -> dict:
    from styx_harness.instructions import MEMORY_CAPS, MEMORY_FILENAMES

    memory_dir = os.path.join(_styx_home(config), "memory")
    parts = []
    over = []
    for kind in sorted(MEMORY_CAPS):
        path = os.path.join(memory_dir, MEMORY_FILENAMES[kind])
        cap = MEMORY_CAPS[kind]
        if not os.path.exists(path):
            parts.append("%s absent" % MEMORY_FILENAMES[kind])
            continue
        try:
            with open(path, "r", encoding="utf-8",
                      errors="replace") as handle:
                size = len(handle.read())
        except OSError as exc:
            over.append("%s unreadable (%s)"
                        % (MEMORY_FILENAMES[kind], exc))
            continue
        parts.append("%s %d/%d chars"
                     % (MEMORY_FILENAMES[kind], size, cap))
        if size > cap:
            over.append("%s is %d chars over its %d cap"
                        % (MEMORY_FILENAMES[kind], size, cap))
    if over:
        return _entry("memory_files", "warn",
                      "; ".join(parts + over),
                      fix="consolidate with `styx memory consolidate` "
                          "or trim the file; over-cap memory is "
                          "truncated out of the prompt")
    return _entry("memory_files", "ok",
                  "bounded memory within caps: " + "; ".join(parts))


def check_mcp(config) -> dict:
    if not getattr(config, "mcp_enabled", True):
        return _entry("mcp", "ok", "MCP disabled by configuration")
    loaded = getattr(config, "loaded_settings", None)
    scopes = getattr(loaded, "mcp_servers", None)
    if not isinstance(scopes, dict):
        # Direct run_doctor() without the CLI's settings load:
        # fall back to the raw settings files. Project/local
        # entries are only honored when trusted, mirroring
        # load_settings, so an untrusted repo cannot make doctor
        # vouch for its servers.
        scopes = {}
        trusted = bool(getattr(config, "trust_workspace", False))
        for scope, (_path, _exists, data, error) \
                in _read_settings(config).items():
            if error or not data:
                continue
            if scope in ("project", "local") and not trusted:
                continue
            raw = data.get("mcpServers") or data.get("mcp_servers")
            if raw is not None:
                scopes[scope] = raw
    problems = []
    names = []
    for scope in sorted(scopes):
        raw = scopes[scope]
        if not isinstance(raw, dict):
            problems.append("%s mcpServers is not an object" % scope)
            continue
        for name in sorted(raw):
            spec = raw[name]
            if not isinstance(spec, dict):
                problems.append("%s server %r: spec is not an object"
                                % (scope, name))
            elif not spec.get("command") and not spec.get("url"):
                problems.append(
                    "%s server %r: needs a command (stdio) or a "
                    "url (http)" % (scope, name))
            else:
                names.append("%s (%s)" % (name, scope))
    if problems:
        return _entry("mcp", "warn",
                      "MCP config problems: " + "; ".join(problems),
                      fix="fix the mcpServers entry in settings; "
                          "broken servers are skipped at startup")
    if not names:
        return _entry("mcp", "ok", "no MCP servers configured")
    return _entry("mcp", "ok",
                  "%d MCP server(s) configured and well-formed: %s "
                  "(not started by doctor)"
                  % (len(names), ", ".join(names)))


# Order is the report order: runtime, places, configuration, route,
# state, then optional subsystems.
CHECK_NAMES = (
    "check_python",
    "check_styx_version",
    "check_workspace",
    "check_styx_home",
    "check_data_dir",
    "check_settings",
    "check_workspace_trust",
    "check_provider",
    "check_event_db",
    "check_sandbox",
    "check_browser",
    "check_git",
    "check_gateway",
    "check_voice",
    "check_memory_files",
    "check_mcp",
)


def run_doctor(config, checks=None) -> list:
    """Run every check in isolation; never raises for a bad check.

    ``checks`` may inject an iterable of callables (tests); by
    default the module-level check functions are resolved by name
    at call time so monkeypatching one check takes effect.
    """
    if checks is None:
        # Labels come from CHECK_NAMES, not the callable, so a
        # monkeypatched check (mock, lambda) keeps its real name
        # in the report even when it raises.
        labelled = [(name[len("check_"):], globals()[name])
                    for name in CHECK_NAMES]
    else:
        labelled = []
        for index, check in enumerate(checks):
            name = getattr(check, "__name__", "")
            if not isinstance(name, str) or not name.isidentifier():
                name = "check_%d" % index
            labelled.append(
                (name[len("check_"):]
                 if name.startswith("check_") else name, check))
    results = []
    for label, check in labelled:
        try:
            entry = check(config)
        except Exception as exc:  # one broken check, not a crash
            entry = _entry(
                label, "fail",
                "check raised %s: %s"
                % (type(exc).__name__, str(exc)[:300]),
                fix="report this as a styx doctor bug with the "
                    "error above")
        if not isinstance(entry, dict) \
                or entry.get("status") not in ("ok", "warn", "fail"):
            entry = _entry(label, "fail",
                           "check returned a malformed result",
                           fix="report this as a styx doctor bug")
        entry.setdefault("name", label)
        entry.setdefault("detail", "")
        entry.setdefault("fix", "")
        results.append(entry)
    return results


def summarize(checks) -> dict:
    summary = {"ok": 0, "warn": 0, "fail": 0}
    for entry in checks:
        status = entry.get("status")
        if status in summary:
            summary[status] += 1
    return summary


def doctor_report(config) -> dict:
    checks = run_doctor(config)
    return {"checks": checks, "summary": summarize(checks),
            "version": __version__}


_LABELS = {"ok": "[ok]  ", "warn": "[warn]", "fail": "[FAIL]"}


def format_human(report: dict) -> str:
    checks = report["checks"]
    width = max((len(entry["name"]) for entry in checks), default=0)
    lines = ["styx doctor (styx %s)" % report["version"]]
    for entry in checks:
        lines.append("%s %-*s  %s" % (_LABELS[entry["status"]], width,
                                      entry["name"], entry["detail"]))
        if entry["status"] != "ok" and entry.get("fix"):
            lines.append("%s %-*s  fix: %s"
                         % (" " * len(_LABELS["ok"]), width, "",
                            entry["fix"]))
    summary = report["summary"]
    lines.append("summary: %d ok, %d warn, %d fail"
                 % (summary["ok"], summary["warn"], summary["fail"]))
    if summary["fail"]:
        lines.append("doctor found %d failing check(s); fix those "
                     "first" % summary["fail"])
    elif summary["warn"]:
        lines.append("no failures; warnings are optional subsystems "
                     "or degraded features")
    else:
        lines.append("all checks passed")
    return "\n".join(lines)
