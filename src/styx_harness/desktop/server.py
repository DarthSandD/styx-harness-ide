"""Local HTTP runtime server for the Styx desktop app.

Listens on localhost only. The Electron renderer is a plain web page
that talks to this server; it has no Node access and no direct shell
access. Every path, command, and file operation is re-validated here
by the workspace manager and policy engine, even if the renderer
asks for it, so a compromised renderer cannot bypass policy.

The desktop drives the same session service as the CLI: tasks run
through styx_harness.cli.make_runtime, so settings scopes, hooks,
delegation, learning, checkpoints, and exact approvals behave
identically on both surfaces. There is no forked desktop logic.

Auth: serve() always sets a per-launch token (STYX_DESKTOP_TOKEN or
generated). Every /api request must send it as
"Authorization: Bearer <token>" (or X-Styx-Token). The Electron
main process generates the token, passes it to this server through
the environment, and hands it to the renderer in the page query.
Provider keys are never accepted or stored here; they come from
the environment only. First run is local-only: the default
provider is the offline mock.

Endpoints, all JSON unless noted:
  GET  /, /index.html, /style.css, /app.js, /xterm-init.js (static UI)
  GET  /api/status, /api/overview, /api/workspace, /api/file,
       /api/diff, /api/changes, /api/search, /api/events,
       /api/sessions, /api/sessions/<id>, /api/memory,
       /api/memory/bounded, /api/audit, /api/settings,
       /api/checkpoints, /api/inbox, /api/journey, /api/context,
       /api/skills, /api/mcp, /api/marketplace/updates,
       /api/profiles, /api/projects,
       /api/cron, /api/gateway,
       /api/models, /api/stack, /api/teams,
       /api/terminal/<id>
  POST /api/workspace/open, /api/workspace/create, /api/file,
       /api/file/delete, /api/file/rename, /api/file/revert,
       /api/task/start, /api/task/cancel, /api/session/new,
       /api/session/open,
       /api/approvals/<id>,
       /api/memory, /api/settings, /api/model, /api/suggest,
       /api/checkpoints/restore, /api/session/rewind,
       /api/inbox/<id>, /api/profiles/use, /api/teams/action,
       /api/terminal/create,
       /api/terminal/input, /api/terminal/stop, /api/providers/test
  DELETE /api/memory/<id>
"""
from __future__ import annotations

import argparse
import json
import os
import hmac
import queue
import secrets
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from styx_harness import __version__
from styx_harness.agent.runtime import AgentRuntime
from styx_harness.config import (
    DEFAULT_BASE_URL, DEFAULT_ROUTER_MODEL, EFFORT_LEVELS,
    StyxConfig, normalize_effort)
from styx_harness.desktop.state import AppState
from styx_harness.logging.audit import AuditLogger, redact_text
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.mock import DEMO_SCRIPT, MockProvider
from styx_harness.models.openai_compatible import OpenAICompatibleProvider
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.sessions.manager import SessionManager
from styx_harness.suggest import (
    LIVE_PROVIDERS as _LIVE_PROVIDERS, local_suggestion,
    suggest_next_prompt)
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager, WorkspaceError

STATE: AppState | None = None


def _read_json(handler) -> dict:
    length = int(handler.headers.get("Content-Length", 0) or 0)
    if length <= 0 or length > 12000000:  # room for image attachments
        return {}
    raw = handler.rfile.read(length)
    try:
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _send(handler, data, code=200):
    body = json.dumps(data, sort_keys=True).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _profile(state):
    from styx_harness.profiles import ProfileStore

    return ProfileStore().resolve(state.profile_name or "default")


def _data_dir(state) -> str:
    profile = _profile(state)
    return state.data_dir if profile.is_default else profile.data_dir


def _set_active_session(state, session_id: str) -> str:
    """Move the active session and its presence registration.

    Returns the also-open warning for the new session ("" when
    none, including re-selecting the session already held: own
    continues stay silent). Emits a bus event alongside so the
    renderer can banner it even when the response is missed.
    """
    session_id = str(session_id or "")
    if session_id == state.active_session_id \
            and state.presence_session_id == session_id:
        return ""
    if state.presence_handle is not None:
        try:
            state.presence_handle.release()
        except Exception:
            pass
        state.presence_handle = None
        state.presence_session_id = ""
    state.active_session_id = session_id
    if not session_id:
        return ""
    try:
        from styx_harness.sessions.presence import (
            acquire, format_warnings)

        handle, holders = acquire(
            _data_dir(state), session_id, "desktop")
    except Exception:
        return ""
    state.presence_handle = handle
    state.presence_session_id = session_id
    warning = format_warnings(holders)
    if warning:
        state.bus.emit("session.presence_warning",
                       session_id=session_id,
                       payload={"warning": warning})
    return warning


def _current_effort(state) -> str:
    return normalize_effort(state.settings.get("effort", "")) or ""


def _goal_payload(state, session_id: str = ""):
    """Public /goal state for the active (or named) session."""
    from styx_harness.goal_loop import public_state

    session_id = session_id or state.active_session_id
    if not session_id:
        return None
    # The session record is the durable copy: control commands
    # and the loop both save every change there, while a stale
    # runtime session would resurrect a cleared goal here.
    try:
        record = SessionManager(_data_dir(state)).load(session_id)
    except Exception:
        runtime = state.task_runtime
        if runtime is not None and \
                str(runtime.session.get("id") or "") == session_id:
            return public_state(runtime.session.get("goal_loop"))
        return None
    return public_state(record.get("goal_loop"))


def _redacted_goal_state(goal):
    """Public goal state with text redacted, for event payloads.

    Bus events claim redacted: True, so goal/subgoal/reason text
    in a goal.* payload passes the same redactor as other event
    fields. Direct HTTP responses and the overview keep the
    user's own goal text verbatim.
    """
    if not goal:
        return goal
    redacted = dict(goal)
    for key in ("goal", "last_reason"):
        if isinstance(redacted.get(key), str):
            redacted[key] = redact_text(redacted[key])
    if isinstance(redacted.get("subgoals"), list):
        redacted["subgoals"] = [
            redact_text(str(item))
            for item in redacted["subgoals"]]
    return redacted


def _goal_settings(state):
    """(budget cap, judge model) for the /goal loop, desktop.

    Same layering as the REPL: settings scopes (user, then
    trusted project/local; untrusted workspaces cannot set these
    keys) as the base, environment over them, then the desktop's
    own settings on top. Settings trouble never blocks a task.
    """
    from styx_harness.config import apply_config_dict
    from styx_harness.goal_loop import resolve_budget

    config = StyxConfig()
    try:
        from styx_harness.settings import load_settings

        loaded = load_settings(
            state.workspace.root,
            styx_home=_profile(state).home)
        values = {key: loaded.values[key] for key in
                  ("goal_max_turns", "goal_judge_model", "goals")
                  if key in loaded.values}
        if values:
            apply_config_dict(config, values)
    except Exception:
        pass
    env_config = StyxConfig.from_env()
    if os.environ.get("STYX_GOAL_MAX_TURNS"):
        config.goal_max_turns = env_config.goal_max_turns
    if os.environ.get("STYX_GOAL_JUDGE_MODEL"):
        config.goal_judge_model = env_config.goal_judge_model
    settings = state.settings or {}
    if "goal_max_turns" in settings:
        config.goal_max_turns = settings["goal_max_turns"]
    if "goal_judge_model" in settings:
        config.goal_judge_model = str(
            settings["goal_judge_model"] or "")
    goals_section = settings.get("goals")
    if isinstance(goals_section, dict):
        apply_config_dict(config, {"goals": goals_section})
    return (resolve_budget(config.goal_max_turns),
            str(config.goal_judge_model or ""))


def _learning_store(state):
    from styx_harness.learning import LearningStore

    profile = _profile(state)
    return LearningStore(_data_dir(state), styx_home=profile.home,
                         workspace=state.workspace.root)


def _mcp_registry(state):
    """(registry, loaded) built exactly as the CLI builds it.

    Settings scopes and workspace trust decide which servers may
    register; an untrusted workspace's project/local servers are
    refused by load_settings before this runs. The caller owns
    the registry and must stop_all() it: a panel refresh spawns
    the configured servers, lists them, and shuts them down,
    the same contract as `styx mcp list`.
    """
    from styx_harness.mcp import McpRegistry
    from styx_harness.settings import load_settings

    profile = _profile(state)
    loaded = load_settings(state.workspace.root,
                           styx_home=profile.home)
    registry = McpRegistry.from_scopes(
        loaded.mcp_servers or {}, state.workspace.root,
        trusted=bool(loaded.trusted))
    return registry, loaded


def _mcp_snapshot(state) -> dict:
    """Servers, deferred tools, and prompt skills for the panel.

    Metadata only: prompt bodies are fetched on invocation,
    never for a listing, and no tool is called here.
    """
    from styx_harness.mcp import namespaced_prompt_name

    registry, loaded = _mcp_registry(state)
    try:
        return {
            "trusted": bool(loaded.trusted),
            "servers": registry.describe(),
            "tools": [
                {"server": server, "name": name,
                 "description": description}
                for server, name, description
                in registry.tool_index()],
            "prompts": [
                {"server": server, "name": name,
                 "namespaced": namespaced_prompt_name(server, name),
                 "slash": "/" + namespaced_prompt_name(server, name),
                 "description": description,
                 "arguments": [
                     {"name": str(arg.get("name") or ""),
                      "description": str(
                          arg.get("description") or ""),
                      "required": bool(arg.get("required"))}
                     for arg in arguments
                     if isinstance(arg, dict)]}
                for server, name, description, arguments
                in registry.prompt_index()],
            "warnings": list(loaded.warnings)
            + list(registry.warnings),
        }
    finally:
        registry.stop_all()


def _expand_mcp_prompt_task(state, task: str) -> str:
    """Resolve a composer `/mcp__<server>__<prompt> [args]` turn.

    Mirrors the REPL: the user typing the command is the
    approval, a permission deny rule still blocks the fetch,
    and argument validation runs before any fetch. The fetched
    prompt text becomes the user turn. Raises ValueError with
    a printable message; the caller starts no task then.
    """
    head, _sep, argument_text = task.strip().partition(" ")
    namespaced = head[1:]  # strip the leading slash
    from types import SimpleNamespace

    from styx_harness.cli import fetch_mcp_prompt
    from styx_harness.policy.rules import PermissionRules

    registry, loaded = _mcp_registry(state)
    try:
        rules = PermissionRules(
            deny=[rule for rule, _scope
                  in loaded.permissions.get("deny", [])],
            ask=[rule for rule, _scope
                 in loaded.permissions.get("ask", [])],
            allow=[rule for rule, _scope
                   in loaded.permissions.get("allow", [])])
        return fetch_mcp_prompt(
            SimpleNamespace(mcp=registry), rules, namespaced,
            argument_text=argument_text.strip())
    finally:
        registry.stop_all()


def _desktop_dir() -> str:
    override = os.environ.get("STYX_DESKTOP_DIR", "")
    if override:
        return override
    here = os.path.dirname(os.path.abspath(__file__))
    # src/styx_harness/desktop -> repo root/desktop; packaged
    # Electron layout keeps desktop files beside main.js instead.
    candidate = os.path.normpath(os.path.join(here, "..", "..", "..", "desktop"))
    return candidate


_STATIC_TYPES = {".html": "text/html; charset=utf-8",
                 ".css": "text/css; charset=utf-8",
                 ".js": "text/javascript; charset=utf-8",
                 ".mjs": "text/javascript; charset=utf-8",
                 ".json": "application/json"}

DESKTOP_PROVIDERS = ("mock", "styx_router", "openai_compatible",
                     "anthropic")
# Routes with no default model: starting one without a chosen
# model is refused up front instead of failing inside the run.
_MODEL_REQUIRED = ("anthropic", "openai_compatible")


def _clean_model(value) -> str:
    model = str(value or "").strip()
    if len(model) > 200 or any(ch.isspace() or ord(ch) < 32
                               for ch in model):
        raise ValueError("model id must be one token of at most "
                         "200 characters")
    return model


def _default_model(provider: str) -> str:
    if provider == "styx_router":
        return DEFAULT_ROUTER_MODEL
    if provider == "mock":
        return "mock"
    return ""


def _current_model(state, provider: str, env_config=None) -> str:
    """Effective model for a provider: the saved picker choice for
    that provider, else STYX_MODEL, else the route default. A model
    saved under another provider never leaks into this route."""
    if state.settings.get("provider") == provider:
        saved = str(state.settings.get("model", "") or "").strip()
        if saved:
            return saved
    env = env_config or StyxConfig.from_env()
    return (env.model or "").strip() or _default_model(provider)


def _validate_model_choice(provider: str, model: str) -> str:
    """Return the effective model, or raise with a picker hint."""
    model = _clean_model(model)
    effective = model or _default_model(provider)
    if provider in _MODEL_REQUIRED and not effective:
        raise ValueError(
            "choose a model for %s first (Model button or /model); "
            "this route has no default model" % provider)
    return effective


def _fetch_model_list(url: str, headers: dict) -> list[dict]:
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=3) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    models = []
    seen = set()
    for item in body.get("data", []) if isinstance(body, dict) else []:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id", "") or "").strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        models.append({"id": model_id, "listed": True,
                       "label": str(item.get("display_name", "")
                                    or model_id)})
        if len(models) >= 200:
            break
    return models


def _model_catalog(state, provider: str) -> dict:
    """Real model list for the picker. Router/OpenAI-compatible and
    Anthropic lists come from the route's own /models endpoint with
    the environment key; nothing is hard-coded. When the route
    cannot be read, the error says so and the current model stays
    listed, so the picker never invents availability."""
    env = StyxConfig.from_env()
    current = _current_model(state, provider, env)
    models: list[dict] = []
    source = ""
    error = ""
    if provider == "mock":
        models = [{"id": "mock", "label": "Mock (offline)",
                   "listed": True}]
        source = "built-in"
    elif provider in ("styx_router", "openai_compatible"):
        base = (state.settings.get("base_url", "") or env.base_url
                or DEFAULT_BASE_URL).rstrip("/")
        if base.endswith("/chat/completions"):
            base = base[: -len("/chat/completions")]
        headers = {}
        if env.api_key():
            headers["Authorization"] = "Bearer " + env.api_key()
        source = base + "/models"
        try:
            models = _fetch_model_list(source, headers)
        except Exception as exc:
            error = ("model list unavailable from %s: %s. Enter a "
                     "model id manually; it is saved unverified."
                     % (base, redact_text(str(exc)).replace(
                         env.api_key(), "***") if env.api_key()
                        else redact_text(str(exc))))
    elif provider == "anthropic":
        base = (env.anthropic_base_url or "").rstrip("/")
        url = base + ("/models" if base.endswith("/v1")
                      else "/v1/models")
        source = url
        if not env.anthropic_api_key():
            error = ("%s is not set in the environment, so the "
                     "Anthropic model list cannot be read. Enter a "
                     "model id manually; it is saved unverified."
                     % env.anthropic_api_key_env)
        else:
            try:
                models = _fetch_model_list(url, {
                    "x-api-key": env.anthropic_api_key(),
                    "anthropic-version": "2023-06-01"})
            except Exception as exc:
                error = ("model list unavailable from %s: %s. Enter "
                         "a model id manually; it is saved "
                         "unverified."
                         % (base, redact_text(str(exc)).replace(
                             env.anthropic_api_key(), "***")))
    if current and current not in [m["id"] for m in models]:
        models.insert(0, {"id": current, "label": current,
                          "listed": False})
    for item in models:
        item["current"] = item["id"] == current
    return {"provider": provider, "current": current,
            "models": models, "source": source, "error": error}


def _message_text(content) -> str:
    """Plain text from a stored message content: a string, or a
    list of parts (strings, or dicts carrying text/content)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                text = part.get("text") or part.get("content")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return ""


def _last_exchange(session: dict):
    """(last user text, last assistant text) for the most recent
    completed exchange, each truncated to about 1500 characters,
    or None when there is no completed exchange yet."""
    messages = session.get("messages") if isinstance(session, dict) \
        else None
    if not isinstance(messages, list):
        return None
    assistant = ""
    assistant_index = -1
    for index, message in enumerate(messages):
        if isinstance(message, dict) \
                and message.get("role") == "assistant":
            text = _message_text(message.get("content")).strip()
            if text:
                assistant = text
                assistant_index = index
    if not assistant:
        return None
    user = ""
    for message in messages[:assistant_index]:
        if isinstance(message, dict) \
                and message.get("role") == "user":
            text = _message_text(message.get("content")).strip()
            if text:
                user = text
    if not user:
        return None
    return user[:1500], assistant[-1500:]


def _suggest(state, data: dict) -> dict:
    """Next-prompt ghost suggestion for the desktop composer.

    Read-only: the session is loaded, never mutated or saved.
    Live providers predict through the same provider construction
    as a task run; the mock provider (and any live-route failure)
    uses the local heuristic, and a failure says so in "error"
    with the message redacted. The suggestion is only ever shown
    as ghost text; nothing here submits it.
    """
    if state.settings.get("next_prompt_suggestions", True) is False:
        return {"suggestion": "", "disabled": True}
    provider = str(data.get("provider")
                   or state.settings.get("provider", "mock")
                   ).strip().lower()
    session_id = str(data.get("session_id")
                     or state.active_session_id or "").strip()
    exchange = None
    if session_id:
        try:
            session = SessionManager(_data_dir(state)).load(session_id)
        except Exception:
            session = None
        if session is not None:
            exchange = _last_exchange(session)
    if exchange is None:
        return {"suggestion": "",
                "reason": "no completed exchange yet"}
    user_text, assistant_text = exchange
    local = local_suggestion(user_text, assistant_text)
    if provider not in _LIVE_PROVIDERS:
        return {"suggestion": local, "source": "local"}
    env_config = None
    try:
        from styx_harness.cli import build_provider

        env_config = StyxConfig.from_env()
        config = env_config
        config.workspace = state.workspace.root
        config.data_dir = _data_dir(state)
        config.provider = provider
        config.model = str(data.get("model") or "").strip() \
            or _current_model(state, provider, env_config)
        config.base_url = (state.settings.get("base_url", "")
                           or env_config.base_url or DEFAULT_BASE_URL)
        failure = []
        suggestion, source = suggest_next_prompt(
            build_provider(config), user_text, assistant_text,
            on_error=failure.append)
        if failure:
            raise failure[0]
        return {"suggestion": suggestion, "source": source}
    except Exception as exc:
        error = redact_text(str(exc))
        if env_config is not None:
            for key in (env_config.api_key(),
                        env_config.anthropic_api_key()):
                if key:
                    error = error.replace(key, "***")
        return {"suggestion": local, "source": "local",
                "error": "model suggestion unavailable: "
                         + error[:200]}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    # -- helpers -----------------------------------------------------
    def _state(self) -> AppState:
        assert STATE is not None
        return STATE

    def _authorized(self) -> bool:
        token = getattr(self._state(), "token", "") or ""
        if not token:
            return True  # explicit unauthenticated loopback embedding
        header = self.headers.get("Authorization", "")
        presented = header[7:] if header.startswith("Bearer ") else \
            self.headers.get("X-Styx-Token", "")
        return bool(presented) and hmac.compare_digest(presented, token)

    def _serve_static(self, path: str, query: dict) -> bool:
        """Serve the desktop UI files. Returns True when handled."""
        if path in ("/", "/index.html"):
            rel = "index.html"
        else:
            rel = unquote(path.lstrip("/"))
        if rel.startswith("api/") or ".." in rel.split("/"):
            return False
        ext = os.path.splitext(rel)[1].lower()
        if ext not in _STATIC_TYPES:
            return False
        root = os.path.abspath(_desktop_dir())
        target = os.path.abspath(os.path.join(root, rel))
        if not target.startswith(root + os.sep) or not os.path.isfile(target):
            return False
        with open(target, "rb") as handle:
            body = handle.read()
        if rel == "index.html":
            # Inject the token only for a request that already
            # proved it knows the token (the printed local URL).
            token = getattr(self._state(), "token", "") or ""
            presented = query.get("token", [""])[0]
            inject = token if (token and presented and
                               hmac.compare_digest(presented, token)) else ""
            body = body.replace(b"__STYX_TOKEN__", inject.encode("utf-8"))
        self.send_response(200)
        self.send_header("Content-Type", _STATIC_TYPES[ext])
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
        return True

    def _task_runner(self, task: str, provider_name: str, permission_mode: str, mock_script=None,
                     continue_session_id: str = "", model_name: str = "",
                     images=None, wake_depth: int = 0,
                     effort: str = ""):
        state = self._state()
        # Same session service as the CLI: config resolution and
        # make_runtime are shared, so settings scopes, trust,
        # hooks, plugins, delegation, learning, checkpoints, and
        # exact approvals cannot drift between surfaces. Desktop
        # settings only choose provider, model, mode, and budgets.
        # Provider keys come from the environment only.
        from styx_harness.cli import make_runtime

        env_config = StyxConfig.from_env()
        profile = _profile(state)
        config = env_config
        config.workspace = state.workspace.root
        config.data_dir = _data_dir(state)
        config.provider = provider_name
        config.model = model_name or _current_model(
            state, provider_name, env_config)
        config.base_url = (state.settings.get("base_url", "")
                           or env_config.base_url or DEFAULT_BASE_URL)
        config.max_iterations = int(state.settings.get("max_iterations", 20))
        config.command_timeout_seconds = float(
            state.settings.get("command_timeout", 30))
        config.max_output_chars = int(
            state.settings.get("max_output_chars", 20000))
        config.auto_approve_low = True
        # Trusted auto-approves medium risk only. High risk still
        # asks, and observe and plan block mutations in the runtime.
        config.auto_approve_medium = (permission_mode == "trusted")
        config.auto_approve_high = False
        config.permission_mode = permission_mode
        config.effort = normalize_effort(effort) or ""
        (config.goal_max_turns,
         config.goal_judge_model) = _goal_settings(state)
        config.profile = profile.name
        config.styx_home = profile.home
        # Continuation mirrors CLI `sessions resume`: load the
        # stored session first, repair any interrupted tool batch,
        # and hand the prior messages to run() as the conversation
        # this task continues. Loaded before make_runtime so a
        # construction failure can restore the record it blanks.
        previous = None
        prior_messages = None
        if continue_session_id:
            from styx_harness.sessions.manager import repair_messages

            previous = SessionManager(_data_dir(state)).load(
                continue_session_id)
            prior_messages, _repairs = repair_messages(
                previous.get("messages"))
            config.session_id = continue_session_id
        if provider_name == "mock" and not mock_script:
            if task.strip().lower().startswith("create hello"):
                mock_script = list(DEMO_SCRIPT)
            else:
                mock_script = [{"type": "finish", "summary":
                                "Mock provider: no scripted actions "
                                "for this task in demo mode."}]
        session_holder = {}

        def wake_callback(event, wake_text, contexts,
                          system_messages, wake_id):
            # Async shell hook finished: wake this session if it
            # is still the active one. Busy same session steers
            # the running turn; idle starts a continuation run;
            # a session the user switched away from drops the
            # wake visibly instead of delivering it elsewhere.
            labelled = (
                "[Hook wake from %s. This comes from a "
                "user-configured hook, not from the user or the "
                "model.]\n%s" % (event, redact_text(wake_text)))
            for context in contexts or []:
                labelled += ("\n\n[Hook additional context "
                             "from %s.]\n%s"
                             % (event, redact_text(context)))
            origin = session_holder.get("id", "")
            with state.task_lock:
                running = state.current_task.get(
                    "status") == "running"
                if running and state.current_task.get(
                        "session_id") == origin \
                        and state.task_runtime is not None:
                    if state.task_runtime.steer(labelled):
                        state.bus.emit(
                            "hook.wake_steered",
                            session_id=origin,
                            payload={"event": event})
                        return
                if not running and origin \
                        and state.active_session_id == origin:
                    thread = threading.Thread(
                        target=self._task_runner,
                        args=(labelled, provider_name,
                              permission_mode),
                        kwargs={
                            "continue_session_id": origin,
                            "model_name": model_name,
                            "effort": effort,
                            "wake_depth": wake_depth + 1},
                        daemon=True)
                    state.task_thread = thread
                    # Placeholder under the lock: a second wake
                    # must steer/queue, not start a rival run
                    # before _task_runner sets current_task.
                    state.current_task = {
                        "status": "running",
                        "session_id": origin, "task": labelled}
                    thread.start()
                    state.bus.emit("hook.wake_started",
                                   session_id=origin,
                                   payload={"event": event})
                    return
            state.bus.emit("hook.wake_dropped",
                           session_id=origin,
                           payload={"event": event})

        try:
            runtime, _sessions, _memory = make_runtime(
                config, task, mock_script, interactive=False,
                wake_callback=wake_callback,
                wake_depth=wake_depth)
        except Exception as exc:
            if previous is not None:
                # make_runtime blanks the session record under the
                # resumed id before it can fail; put the real
                # conversation back rather than losing it.
                try:
                    SessionManager(_data_dir(state)).save(previous)
                except Exception:
                    pass
            state.current_task = {"status": "failed", "session_id": "",
                                  "task": task,
                                  "summary": redact_text(str(exc))}
            state.bus.emit("task.failed",
                           payload={"error": redact_text(str(exc))})
            return
        if previous is not None:
            previous["status"] = "running"
            previous["last_task"] = task
            previous["turns"] = int(previous.get("turns", 1) or 1) + 1
            runtime.session = previous
            runtime._started = True
            SessionManager(_data_dir(state)).save(previous)
        # Computer-use sessions stay warm across desktop tasks: a
        # dev server started in one task and the browser opened on
        # it are still there for the next task, like a person
        # leaving them running. The fresh runtime adopts the live
        # browser/process tools from the previous one.
        previous = state.task_runtime
        if previous is not None and previous is not runtime:
            for tool_name in ("browser", "process"):
                try:
                    runtime.registry.register(
                        previous.registry.get(tool_name))
                except Exception:
                    pass
        session = runtime.session
        session_holder["id"] = session["id"]
        state.task_runtime = runtime
        # Presence follows the session the task actually runs:
        # a fresh task moves registration to the new id, a
        # continue of the held session is a silent no-op.
        _set_active_session(state, session["id"])
        state.current_task = {"status": "running", "session_id": session["id"], "task": task,
                              "continued": previous is not None}
        state.bus.emit("task.started", session_id=session["id"], payload={"task": task})
        state.bus.emit("session.started", session_id=session["id"], payload={"task": task})

        def on_event(entry: dict):
            etype = entry.get("type", "history")
            # Approval cards are emitted by on_approval below with the
            # approval id the renderer resolves; the runtime history
            # copies would duplicate them without that id. The same
            # holds for approval_rejected: on_approval already sent
            # the resolved verdict the renderer acted on.
            if etype in ("approval_requested", "approval_resolved",
                         "approval_rejected", "session_started"):
                return
            # The runtime emits a bare tool_result (ok/error only)
            # and then records the full outcome, which re-emits
            # through here with a result dict. Forwarding both
            # rendered every tool result twice, and the bare copy
            # (no result) always read as a failure. The recorded
            # copy is the one transcript row.
            if etype == "tool_result" and not isinstance(
                    entry.get("result"), dict):
                return
            # The runner emits the terminal task/session events
            # itself after run() returns; the runtime's copies
            # would double them.
            if etype in ("session_finished", "session_stopped",
                         "session_failed"):
                return
            result = entry.get("result", {}) if isinstance(entry.get("result"), dict) else {}
            if etype == "terminal":
                bus_type = "command.completed" if result.get("exit_code") == 0 else "command.failed"
            elif etype == "tool_call":
                bus_type = "tool.proposed"
            elif etype in ("file_tool", "tool_result"):
                bus_type = "tool.completed" if result.get("ok") else "tool.failed"
            elif etype in ("assistant_delta", "assistant_message", "usage"):
                bus_type = "agent.message"
            elif etype == "peer_message":
                bus_type = "team.peer"
            elif etype in ("policy_blocked", "provider_error"):
                bus_type = "agent.error"
            elif etype == "provider_retry":
                bus_type = "provider.retry"
            else:
                bus_type = "agent.message"
            state.bus.emit(bus_type, session_id=session["id"], payload=entry)
            if etype == "terminal":
                state.bus.emit("agent.action_summary", session_id=session["id"],
                               payload={"command": entry.get("command"), "exit_code": result.get("exit_code")})
            if etype == "file_tool" and entry.get("tool") in ("edit", "write") and result.get("ok"):
                path = result.get("data", {}).get("path") if isinstance(result.get("data"), dict) else None
                if path:
                    state.bus.emit("file.updated", session_id=session["id"], payload={"path": path})

        def on_approval(command: str, cwd: str, risk: str, reasons: list[str], detail=None):
            state._approval_counter += 1
            approval_id = "appr-%d" % state._approval_counter
            result_queue: queue.Queue = queue.Queue()
            detail = detail or {}
            state.pending_approvals[approval_id] = {
                "id": approval_id, "command": command, "cwd": cwd,
                "risk": risk, "reasons": reasons, "queue": result_queue,
                "tool": detail.get("tool", ""), "path": detail.get("path", ""),
                "diff": detail.get("diff", ""),
                "subagent": detail.get("subagent", "")}
            state.bus.emit("approval.requested", session_id=session["id"],
                           payload={"approval_id": approval_id, "command": command,
                                    "cwd": cwd, "risk": risk, "reasons": reasons,
                                    "tool": detail.get("tool", ""),
                                    "path": detail.get("path", ""),
                                    "diff": detail.get("diff", ""),
                                    "subagent": detail.get("subagent", "")})
            try:
                verdict = result_queue.get(timeout=600)
            except queue.Empty:
                return False
            state.bus.emit("approval.resolved", session_id=session["id"],
                           payload={"approval_id": approval_id, "verdict": verdict})
            if verdict == "cancel":
                return "cancel"
            return verdict == "approve"

        runtime.event_callback = on_event
        runtime.approval_callback = on_approval
        try:
            if prior_messages:
                result = runtime.run(task=task, messages=prior_messages,
                                     images=images)
            else:
                result = runtime.run(images=images)
        except Exception as exc:
            # No task.failed here: the terminal emit below is the
            # one row the transcript renders for this run.
            result = {"status": "failed",
                      "summary": redact_text(str(exc)),
                      "session_id": session["id"]}
        # Stage 64 /goal loop, in this same task thread: judge a
        # live standing goal after the turn and auto-continue
        # while unmet. A needs_user goal parks until the user's
        # next composer turn, then judging resumes here. Cancel
        # pauses the loop instead of judging a stopped turn:
        # should_stop polls runtime.cancelled before judging,
        # after judging, and before each continuation, so a
        # cancel landing during the judge call stops the loop
        # before another run() can reset the cancelled flag.
        from styx_harness.goal_loop import (
            GoalJudgeError, GoalLoop, GoalTurnFailed, judge_goal,
            public_state)

        def goal_notify(text):
            state.bus.emit(
                "goal.updated", session_id=session["id"],
                payload={"message": redact_text(text),
                         "goal": _redacted_goal_state(public_state(
                             runtime.session.get("goal_loop")))})

        loop = GoalLoop(
            runtime.session,
            save=lambda: SessionManager(
                _data_dir(state)).save(runtime.session),
            emit=lambda kind, payload: state.bus.emit(
                kind, session_id=session["id"], payload=payload),
            notify=goal_notify)
        if result.get("status") == "finished":
            last_messages = [result.get("messages")]

            def goal_run_turn(continuation):
                if runtime.cancelled:
                    raise KeyboardInterrupt
                turn_result = runtime.run(
                    task=continuation,
                    messages=last_messages[0])
                last_messages[0] = turn_result.get("messages")
                if turn_result.get("status") in (
                        "cancelled", "stopped"):
                    raise KeyboardInterrupt
                if turn_result.get("status") != "finished":
                    # A failed continuation surfaces as a failure,
                    # never masked as an interrupt.
                    raise GoalTurnFailed(turn_result)
                return turn_result

            def goal_judge(goal_state, latest):
                provider, model_name, error = \
                    runtime.goal_judge_provider()
                if error:
                    raise GoalJudgeError(error)
                return judge_goal(provider, model_name,
                                  goal_state, latest)

            try:
                result = loop.run_after_turn(
                    result, goal_run_turn, goal_judge,
                    should_stop=lambda: bool(runtime.cancelled))
            except KeyboardInterrupt:
                # Cancel during judging/continuation: the loop
                # already paused itself; the task result is the
                # cancel, not the last finished turn.
                result = {"status": "cancelled",
                          "summary": "cancelled by user",
                          "session_id": session["id"],
                          "messages": last_messages[0]}
            except Exception as exc:
                state.bus.emit(
                    "goal.updated", session_id=session["id"],
                    payload={"message":
                             "Goal loop stopped: %s"
                             % redact_text(str(exc))})
        elif result.get("status") in ("cancelled", "stopped"):
            if loop.state and loop.state["state"] in (
                    "active", "needs_user"):
                loop.pause_for_interrupt()
        elif loop.state and loop.state["state"] in (
                "active", "needs_user"):
            # A failed first turn is never judged either:
            # run_after_turn's status gate pauses the goal
            # naming the status, without calling run/judge.
            loop.run_after_turn(
                result,
                lambda _task: result,
                lambda _state, _latest: {})
        state.current_task = {"status": result.get("status", "finished"), "session_id": session["id"], "task": task,
                              "continued": previous is not None,
                              "report": result.get("report", ""), "summary": result.get("summary", ""),
                              "usage": result.get("usage", {}), "cost_usd": result.get("cost_usd", 0.0),
                              "cost_known": result.get("cost_known", False),
                              "tool_calls": result.get("tool_calls", 0),
                              "event_log_path": result.get("event_log_path", "")}
        state.bus.emit("task.completed" if result.get("status") == "finished" else "task.failed",
                       session_id=session["id"], payload={"summary": result.get("summary", "")})
        state.bus.emit("session.completed", session_id=session["id"], payload={"summary": result.get("summary", "")})

    # -- overview helpers ---------------------------------------------
    def _overview(self, state) -> dict:
        """Status-line data plus learning and ops summaries."""
        profile = _profile(state)
        runtime = state.task_runtime
        context = {"total_tokens": None, "window_tokens": None,
                   "fraction": None}
        cost = {"known": False, "usd": None}
        if runtime is not None:
            try:
                engine = runtime.context_engine
                if engine is not None:
                    messages = runtime.state.messages or \
                        engine.initial_messages("status")
                    report = engine.report(messages,
                                           runtime._tool_schemas())
                    context = {"total_tokens": report["total_tokens"],
                               "window_tokens": report["window_tokens"],
                               "fraction": report["fraction"],
                               "categories": report["categories"]}
            except Exception:
                pass
            if getattr(runtime.state, "cost_known", False):
                cost = {"known": True, "usd": runtime.state.cost_usd}
        store = _learning_store(state)
        from styx_harness.cronjobs import CronStore
        from styx_harness.gateway import TelegramAdapter, WhatsAppAdapter

        jobs = CronStore(profile.cron_dir).load_jobs()
        return {
            "app": "Styx", "version": __version__, "runtime": "ready",
            "workspace": state.workspace.root,
            "provider": state.settings.get("provider", "mock"),
            "model": _current_model(
                state, state.settings.get("provider", "mock")),
            "configured_model": state.settings.get("model", ""),
            "permission_mode": state.settings.get("permission_mode", "ask"),
            "effort": _current_effort(state),
            "profile": state.profile_name,
            "active_session_id": state.active_session_id,
            "goal": _goal_payload(state),
            "task": state.current_task,
            "context": context, "cost": cost,
            # Stage 65 aggregate fan-out ceiling, from the live
            # runtime ledger; null until a runtime exists.
            "fanout": (runtime.fanout_snapshot()
                       if runtime is not None else None),
            "inbox_pending": len(store.pending()),
            "cron": {"jobs": len(jobs),
                     "enabled": sum(1 for j in jobs if j.get("enabled"))},
            "gateway": {"telegram": TelegramAdapter().status(),
                        "whatsapp": WhatsAppAdapter().status()},
            "first_run_local_only": True,
            "key_source": "environment only",
        }

    def _context(self, state) -> dict:
        runtime = state.task_runtime
        from styx_harness.context_engine import prompt_cache_view

        if runtime is not None and runtime.context_engine is not None:
            engine = runtime.context_engine
            messages = runtime.state.messages or \
                engine.initial_messages("status")
            usage = dict(getattr(runtime.state, "usage", None) or {})
            last_usage = dict(
                getattr(runtime.state, "last_usage", None) or {})
            report = engine.report(messages, runtime._tool_schemas())
            report["prompt_cache"] = {
                "session": prompt_cache_view(usage),
                "last_turn": (prompt_cache_view(last_usage)
                              if last_usage else None),
            }
            report["text"] = engine.render_report(
                messages, runtime._tool_schemas(),
                usage=usage, last_usage=last_usage or None)
            return report
        from styx_harness.context_engine import ContextEngine

        engine = ContextEngine(state.workspace.root, _data_dir(state),
                               trusted=False, enable_mcp=False,
                               styx_home=_profile(state).home)
        try:
            messages = engine.initial_messages("status")
            report = engine.report(messages, [])
            report["prompt_cache"] = {
                "session": prompt_cache_view(None),
                "last_turn": None,
            }
            report["text"] = engine.render_report(messages, [])
            return report
        finally:
            engine.close()

    def _skills(self, state) -> dict:
        from styx_harness.skills import SkillLibrary

        store = _learning_store(state)
        library = SkillLibrary.discover(
            state.workspace.root, trusted=False,
            styx_home=_profile(state).home)
        telemetry = store.telemetry().get("skills", {})
        skills = []
        for name in library.names():
            skill = library.skills[name]
            record = telemetry.get(name, {})
            skills.append({
                "name": name, "source": skill.source,
                "description": skill.description,
                "state": record.get("state", "active"),
                "invoked": int(record.get("invoked", 0) or 0),
                "pinned": bool(record.get("pinned", False)),
                "last_used_at": record.get("last_used_at", ""),
            })
        return {"skills": skills,
                "archived": store.archived_skill_names(),
                "revoked": [
                    library.revoked[name.casefold()]
                    for name in library.revoked_names()],
                "revoked_error": library.revoked_error,
                "warnings": library.warnings}

    # -- routing -----------------------------------------------------
    def do_GET(self):
        state = self._state()
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if not path.startswith("/api/"):
            if self._serve_static(path, query):
                return
            return _send(self, {"error": "not found"}, 404)
        if not self._authorized():
            return _send(self, {"error": "unauthorized: send the "
                                "per-launch token as Authorization: "
                                "Bearer <token>"}, 401)
        try:
            if path == "/api/status":
                return _send(self, {"app": "Styx", "version": __version__, "runtime": "ready",
                                    "workspace": state.workspace.root, "provider": state.settings.get("provider"),
                                    "model": _current_model(
                                        state, state.settings.get(
                                            "provider", "mock")),
                                    "permission_mode": state.settings.get("permission_mode"),
                                    "effort": _current_effort(state),
                                    "active_session_id": state.active_session_id,
                                    "event_cursor": state.bus.cursor(),
                                    "task": state.current_task})
            if path == "/api/overview":
                return _send(self, self._overview(state))
            if path == "/api/checkpoints":
                from styx_harness.checkpoints import CheckpointManager

                manager = CheckpointManager(state.workspace.root,
                                            _data_dir(state))
                points = {}
                if state.active_session_id:
                    try:
                        points = SessionManager(
                            _data_dir(state)).load(
                            state.active_session_id).get(
                            "checkpoint_messages") or {}
                    except Exception:
                        points = {}
                return _send(self, {"available": manager.available(),
                                    "active_session_id":
                                        state.active_session_id,
                                    "checkpoints": [
                                        {"id": item.id,
                                         "created_at": item.created_at,
                                         "label": item.label,
                                         "files": item.files,
                                         "message_point":
                                             points.get(item.id)}
                                        for item in manager.list()]})
            if path == "/api/inbox":
                store = _learning_store(state)
                return _send(self, {"pending": store.pending()})
            if path == "/api/journey":
                store = _learning_store(state)
                return _send(self, {"journey": store.journey()})
            if path == "/api/context":
                return _send(self, self._context(state))
            if path == "/api/memory/bounded":
                from styx_harness.instructions import (
                    MEMORY_CAPS, MEMORY_FILENAMES, MemoryInbox)

                inbox = MemoryInbox(_data_dir(state),
                                    styx_home=_profile(state).home)
                files = {}
                for kind, filename in MEMORY_FILENAMES.items():
                    text = inbox.read_memory(kind)
                    files[kind] = {"filename": filename, "text": text,
                                   "chars": len(text),
                                   "cap": MEMORY_CAPS[kind]}
                return _send(self, {"files": files,
                                    "pending": inbox.pending()})
            if path == "/api/skills":
                return _send(self, self._skills(state))
            if path == "/api/mcp":
                return _send(self, _mcp_snapshot(state))
            if path == "/api/marketplace/updates":
                # Stage 67 read-only snapshot: policy + per-entry
                # update state. Applying an update stays on the
                # CLI exact-approval surface; no desktop install.
                from styx_harness.marketplace import (
                    check_updates, resolve_update_policy)

                home = _profile(state).home
                try:
                    policy = resolve_update_policy(home)
                    if policy["mode"] == "off":
                        # Off means never check: no catalog fetch.
                        return _send(self, {
                            "policy": policy, "entries": [],
                            "updates_available": 0, "alarms": 0})
                    report = check_updates(home)
                except Exception as exc:
                    return _send(self, {"error": str(exc)}, 500)
                report["policy"] = policy
                return _send(self, report)
            if path == "/api/profiles":
                from styx_harness.profiles import ProfileStore

                store = ProfileStore()
                return _send(self, {
                    "current": state.profile_name,
                    "profiles": [item.to_dict()
                                 for item in store.list_profiles()]})
            if path == "/api/projects":
                # Shared projects visible to the selected profile
                # only: owned, shared by name, or shared with all.
                # Unshared projects of other profiles never appear.
                from styx_harness.projects import ProjectStore

                try:
                    projects = ProjectStore().list_for(
                        state.profile_name or "default")
                except ValueError as exc:
                    return _send(self, {"error": str(exc)}, 500)
                return _send(self, {
                    "current": state.profile_name,
                    "projects": projects})
            if path == "/api/cron":
                from styx_harness.cronjobs import CronStore

                store = CronStore(_profile(state).cron_dir)
                return _send(self, {"jobs": store.load_jobs(),
                                    "history": store.history(limit=20)})
            if path == "/api/gateway":
                from styx_harness.gateway import (
                    GatewayStore, TelegramAdapter, WhatsAppAdapter)

                store = GatewayStore(_profile(state).gateway_dir)
                return _send(self, {
                    "telegram": TelegramAdapter().status(),
                    "whatsapp": WhatsAppAdapter().status(),
                    "principals": [item.to_dict()
                                   for item in store.principals()]})
            if path == "/api/stack":
                from styx_harness.stack import (
                    ArtifactStore, ConnectorRegistry, GoalStore,
                    read_notifications)

                return _send(self, {
                    "goals": GoalStore(_data_dir(state)).load(),
                    "artifacts": ArtifactStore(
                        state.workspace.root).list(),
                    "notifications": read_notifications(
                        _data_dir(state)),
                    "connectors": ConnectorRegistry(
                        getattr(state.config, "styx_home", "") or ""
                    ).search(""),
                })
            if path == "/api/teams":
                from styx_harness.teams import TeamStore

                return _send(self, TeamStore(
                    _data_dir(state)).panel(state.active_session_id))
            if path == "/api/workspace":
                return _send(self, {"root": state.workspace.root, "files": state.list_tree()})
            if path == "/api/changes":
                return _send(self, {"changes": state.changes()})
            if path == "/api/file":
                name = query.get("name", [""])[0]
                target = state.workspace.resolve(name)
                with open(target, "r", encoding="utf-8", errors="replace") as handle:
                    return _send(self, {"name": name, "content": handle.read()})
            if path == "/api/diff":
                return _send(self, state.diff_for(query.get("name", [""])[0]))
            if path == "/api/search":
                q = query.get("q", [""])[0].lower()
                results = []
                for item in state.list_tree():
                    if item["type"] != "file":
                        continue
                    if q in item["path"].lower():
                        results.append({"path": item["path"], "line": 0, "text": item["path"]})
                    else:
                        try:
                            target = state.workspace.resolve(item["path"])
                            with open(target, "r", encoding="utf-8", errors="ignore") as handle:
                                for i, line in enumerate(handle, 1):
                                    if q in line.lower():
                                        results.append({"path": item["path"], "line": i, "text": line.strip()[:200]})
                                        if len(results) >= 100:
                                            break
                        except Exception:
                            pass
                    if len(results) >= 100:
                        break
                return _send(self, {"results": results})
            if path == "/api/events":
                since = int(query.get("since", ["0"])[0])
                return _send(self, {"events": state.bus.after(since)})
            if path == "/api/sessions":
                sessions = SessionManager(_data_dir(state))
                return _send(self, {"sessions": sessions.list_sessions()})
            if path.startswith("/api/sessions/"):
                sessions = SessionManager(_data_dir(state))
                detail = sessions.load(path.rsplit("/", 1)[-1])
                # The renderer replays these messages itself;
                # the cursor keeps the poll stream from rendering
                # the same turns a second time on top.
                detail["event_cursor"] = state.bus.cursor()
                return _send(self, detail)
            if path == "/api/memory":
                store = JsonMemoryStore(os.path.join(_data_dir(state), "memory.json"))
                return _send(self, {"entries": [e.__dict__ for e in store.list_entries()]})
            if path == "/api/audit":
                audit = AuditLogger(os.path.join(_data_dir(state), "audit.jsonl"))
                events = audit.read_all()[-200:]
                return _send(self, {"events": events})
            if path == "/api/models":
                provider = (query.get("provider", [""])[0]
                            or state.settings.get("provider", "mock"))
                provider = provider.strip().lower()
                if provider not in DESKTOP_PROVIDERS:
                    return _send(self, {"error": "unknown provider: %s "
                                        "(use %s)" % (provider, ", ".join(
                                            DESKTOP_PROVIDERS))}, 400)
                return _send(self, _model_catalog(state, provider))
            if path == "/api/settings":
                return _send(self, state.settings)
            if path == "/api/git":
                import subprocess
                root = state.workspace.root
                try:
                    out = subprocess.run(["git", "-C", root, "status", "--porcelain", "-b"], capture_output=True, text=True, timeout=5)
                    if out.returncode != 0:
                        return _send(self, {"is_repo": False, "branch": "", "files": []})
                    lines = out.stdout.strip().splitlines() if out.stdout.strip() else []
                    branch = lines[0].replace("## ", "") if lines else ""
                    files = [ln for ln in lines[1:]] if lines else []
                    return _send(self, {"is_repo": True, "branch": branch, "files": files})
                except Exception:
                    return _send(self, {"is_repo": False, "branch": "", "files": []})
            if path.startswith("/api/terminal/"):
                term_id = path.rsplit("/", 1)[-1]
                term = state.terminals.get(term_id)
                if term is None:
                    return _send(self, {"error": "terminal not found"}, 404)
                return _send(self, {"id": term_id, "running": term.running(), "output": term.buffer[-20000:]})
            return _send(self, {"error": "unknown api"}, 404)
        except WorkspaceError as exc:
            return _send(self, {"error": str(exc)}, 400)
        except FileNotFoundError:
            return _send(self, {"error": "file not found"}, 404)
        except Exception as exc:
            return _send(self, {"error": redact_text(str(exc))}, 500)

    def do_POST(self):
        state = self._state()
        parsed = urlparse(self.path)
        path = parsed.path
        if not self._authorized():
            return _send(self, {"error": "unauthorized"}, 401)
        data = _read_json(self)
        try:
            if path == "/api/session/rewind":
                # Desktop rewind-to-message: same plan-first order
                # as CLI /rewind. Conversation is planned before
                # any file restore, so a missing/stale point
                # leaves files untouched too.
                if data.get("confirm") is not True:
                    return _send(self, {"error": "rewind requires "
                                        "confirm true; it rewrites "
                                        "workspace files and/or the "
                                        "conversation"}, 400)
                if state.current_task.get("status") == "running":
                    return _send(self, {"error": "cannot rewind "
                                        "while a task runs"}, 409)
                from styx_harness.checkpoints import (
                    CheckpointError, CheckpointManager)
                from styx_harness.rewind import (
                    MODES, RewindError, prune_stale_points,
                    resolve_target, rewind_conversation)

                mode = str(data.get("mode", "both") or "both").lower()
                if mode not in MODES:
                    return _send(self, {"error": "mode must be one "
                                        "of " + "|".join(MODES)}, 400)
                manager = CheckpointManager(state.workspace.root,
                                            _data_dir(state))
                try:
                    target = resolve_target(
                        manager.list(), str(data.get("id", "")))
                except RewindError as exc:
                    return _send(self, {"error": str(exc)}, 400)
                session = None
                new_messages = None
                dropped = 0
                if mode in ("both", "conversation", "summary"):
                    session_id = str(
                        data.get("session_id", "") or "").strip() \
                        or state.active_session_id
                    if not session_id:
                        return _send(self, {"error": "no active "
                                            "session to rewind; open "
                                            "a session first, or use "
                                            "mode code"}, 400)
                    try:
                        session = SessionManager(
                            _data_dir(state)).load(session_id)
                    except Exception:
                        return _send(self, {"error": "session not "
                                            "found: " + session_id}, 404)
                    try:
                        new_messages, dropped = rewind_conversation(
                            session.get("messages") or [],
                            session.get("checkpoint_messages") or {},
                            target.id,
                            "summary" if mode == "summary"
                            else "conversation")
                    except RewindError as exc:
                        return _send(self, {"error": str(exc)}, 400)
                result = {"rewound": target.id, "mode": mode,
                          "dropped_messages": dropped}
                if mode in ("both", "code", "summary"):
                    try:
                        restored = manager.restore(target.id)
                    except CheckpointError as exc:
                        return _send(self, {"error": str(exc)}, 400)
                    result["restored"] = restored.get("restored", "")
                    result["deleted"] = restored.get("deleted", [])
                    state.take_baseline()
                if session is not None and new_messages is not None:
                    session["messages"] = new_messages
                    session["checkpoint_messages"] = \
                        prune_stale_points(
                            session.get("checkpoint_messages") or {},
                            len(new_messages))
                    session["status"] = "rewound"
                    SessionManager(_data_dir(state)).save(session)
                    result["presence_warning"] = \
                        _set_active_session(state, session["id"])
                    result["session_id"] = session["id"]
                    result["messages"] = len(new_messages)
                state.bus.emit("session.rewound", payload=result)
                return _send(self, result)
            if path == "/api/checkpoints/restore":
                if data.get("confirm") is not True:
                    return _send(self, {"error": "restore requires "
                                        "confirm true; it rewrites "
                                        "workspace files"}, 400)
                from styx_harness.checkpoints import (
                    CheckpointError, CheckpointManager)

                manager = CheckpointManager(state.workspace.root,
                                            _data_dir(state))
                target = str(data.get("id", ""))
                matches = [item.id for item in manager.list()
                           if item.id.startswith(target) and target]
                if len(matches) == 1:
                    target = matches[0]
                try:
                    result = manager.restore(target)
                except CheckpointError as exc:
                    return _send(self, {"error": str(exc)}, 400)
                state.take_baseline()
                state.bus.emit("checkpoint.restored",
                               payload={"id": result.get("restored", "")})
                return _send(self, result)
            if path == "/api/teams/action":
                # Human operator acting as the active session's
                # teammate: same store, same identity binding and
                # redaction as the team tool. No active session,
                # no identity to act as; the panel stays read-only.
                from styx_harness.teams import TeamStore

                if not state.active_session_id:
                    return _send(self, {"error": "open or start a "
                                        "session first; team actions "
                                        "act as that session"}, 400)
                store = TeamStore(_data_dir(state))
                sid = state.active_session_id
                action = str(data.get("action", ""))
                team = str(data.get("team", ""))
                try:
                    if action == "join":
                        result = store.join(
                            team, str(data.get("name", "")), sid,
                            str(data.get("role", "")))
                    elif action == "leave":
                        result = store.leave(team, sid)
                    elif action == "send":
                        result = store.send(
                            team, sid, str(data.get("to", "")),
                            str(data.get("text", "")))
                    elif action == "task_add":
                        result = store.task_add(
                            team, sid, str(data.get("title", "")))
                    elif action == "task_claim":
                        result = store.task_claim(
                            team, sid, str(data.get("task_id", "")))
                    elif action == "task_done":
                        result = store.task_done(
                            team, sid, str(data.get("task_id", "")))
                    else:
                        return _send(self, {"error": "unknown team "
                                            "action"}, 400)
                except ValueError as exc:
                    return _send(self, {"error": str(exc)}, 400)
                state.bus.emit("team.updated",
                               payload={"team": team,
                                        "action": action})
                return _send(self, {"result": result,
                                    "panel": store.panel(sid)})
            if path.startswith("/api/inbox/"):
                proposal_id = path.rsplit("/", 1)[-1]
                decision = data.get("decision", "")
                if decision not in ("approve", "reject"):
                    return _send(self, {"error": "decision must be "
                                        "approve or reject"}, 400)
                store = _learning_store(state)
                try:
                    entry = (store.approve(proposal_id)
                             if decision == "approve"
                             else store.reject(proposal_id))
                except ValueError as exc:
                    return _send(self, {"error": str(exc)}, 400)
                state.bus.emit("inbox." + decision,
                               payload={"id": entry.get("id", "")})
                return _send(self, {"resolved": entry.get("id", ""),
                                    "decision": decision,
                                    "entry": entry})
            if path == "/api/profiles/use":
                if state.current_task.get("status") == "running":
                    return _send(self, {"error": "cannot switch "
                                        "profile while a task runs"}, 409)
                from styx_harness.profiles import ProfileStore

                name = str(data.get("name", "")).strip()
                try:
                    profile = ProfileStore().resolve(name)
                except ValueError as exc:
                    return _send(self, {"error": str(exc)}, 400)
                if not profile.exists:
                    return _send(self, {"error": "profile %r does not "
                                        "exist; create it with "
                                        "styx profile create" % name}, 404)
                _set_active_session(state, "")
                state.profile_name = profile.name
                state.bus.emit("profile.switched",
                               payload={"profile": profile.name})
                return _send(self, {"profile": profile.to_dict()})
            if path == "/api/workspace/open":
                new_root = data.get("path", "")
                if not new_root or not os.path.isdir(new_root):
                    return _send(self, {"error": "folder does not exist"}, 400)
                state.workspace = WorkspaceManager(new_root)
                _set_active_session(state, "")
                state.take_baseline()
                state.bus.emit("workspace.opened", payload={"root": new_root})
                return _send(self, {"root": new_root, "files": state.list_tree()})
            if path == "/api/workspace/create":
                new_root = data.get("path", "")
                os.makedirs(new_root, exist_ok=True)
                state.workspace = WorkspaceManager(new_root)
                _set_active_session(state, "")
                state.take_baseline()
                return _send(self, {"root": new_root})
            if path == "/api/file":
                name = data.get("name", "")
                content = data.get("content", "")
                target = state.workspace.resolve(name)
                os.makedirs(os.path.dirname(target) or state.workspace.root, exist_ok=True)
                existed = os.path.exists(target)
                with open(target, "w", encoding="utf-8") as handle:
                    handle.write(content)
                state.bus.emit("file.created" if not existed else "file.updated", payload={"path": name})
                return _send(self, {"saved": name})
            if path == "/api/file/delete":
                if data.get("confirm") is not True:
                    return _send(self, {"error": "delete requires confirm true"}, 400)
                target = state.workspace.resolve(data.get("name", ""))
                if os.path.isdir(target):
                    return _send(self, {"error": "folder delete is not supported in v1"}, 400)
                os.unlink(target)
                state.bus.emit("file.deleted", payload={"path": data.get("name")})
                return _send(self, {"deleted": data.get("name")})
            if path == "/api/file/rename":
                src = state.workspace.resolve(data.get("old", ""))
                dst = state.workspace.resolve(data.get("new", ""))
                os.rename(src, dst)
                state.bus.emit("file.renamed", payload={"old": data.get("old"), "new": data.get("new")})
                return _send(self, {"renamed": data.get("new")})
            if path == "/api/file/revert":
                name = data.get("name", "")
                if name in state.baseline:
                    target = state.workspace.resolve(name)
                    with open(target, "w", encoding="utf-8") as handle:
                        handle.write(state.baseline[name])
                else:
                    target = state.workspace.resolve(name)
                    if os.path.exists(target):
                        os.unlink(target)
                return _send(self, {"reverted": name})
            if path == "/api/session/open":
                if state.current_task.get("status") == "running":
                    return _send(self, {"error": "cannot open a session "
                                        "while a task runs"}, 409)
                target = str(data.get("session_id", "") or "").strip()
                try:
                    SessionManager(_data_dir(state)).load(target)
                except Exception:
                    return _send(self, {"error": "session not found: "
                                        + target}, 404)
                warning = _set_active_session(state, target)
                return _send(self, {"active_session_id": target,
                                    "presence_warning": warning})
            if path == "/api/session/new":
                if state.current_task.get("status") == "running":
                    return _send(self, {"error": "cannot start a new "
                                        "session while a task runs"}, 409)
                _set_active_session(state, "")
                state.bus.emit("session.new", payload={})
                return _send(self, {"active_session_id": "",
                                    "event_cursor":
                                        state.bus.cursor()})
            if path == "/api/task/start":
                # Thread liveness, not just the status flag: a
                # cancelled task whose thread is still winding
                # down (e.g. inside a /goal judge call) must not
                # let a second task start on the same session and
                # race its saves.
                if state.current_task.get("status") == "running" \
                        or (state.current_task.get("cancelling")
                            and state.task_thread is not None
                            and state.task_thread.is_alive()):
                    return _send(self, {"error": "a task is already running"}, 409)
                task = data.get("task", "").strip()
                if not task:
                    return _send(self, {"error": "task is required"}, 400)
                # A composer MCP prompt command fetches the prompt
                # and sends it as the user turn, exactly as the
                # REPL slash command does. Validation and deny
                # rules run before any fetch; a refusal starts
                # no task and says why.
                mcp_prompt = ""
                if task.startswith("/mcp__"):
                    mcp_prompt = task.split(" ", 1)[0]
                    try:
                        task = _expand_mcp_prompt_task(state, task)
                    except Exception as exc:
                        return _send(
                            self,
                            {"error": redact_text(str(exc))}, 400)
                # Continue an explicit session, or the active one
                # when the composer sends continue. A named session
                # that does not exist is an error, never a silent
                # fresh start that drops the conversation.
                continue_id = str(data.get("session_id", "") or "").strip()
                if not continue_id and data.get("continue") is True:
                    continue_id = state.active_session_id
                    if not continue_id:
                        return _send(self, {"error": "no active session "
                                            "to continue"}, 400)
                if continue_id:
                    try:
                        SessionManager(_data_dir(state)).load(continue_id)
                    except Exception:
                        return _send(self, {"error": "session not found: "
                                            + continue_id}, 404)
                # Stage 64 /goal in the composer: same core module
                # as the REPL. Control commands apply to the
                # session record and start no task; set/resume
                # rewrite the task to the kickoff/continuation
                # turn and fall through, and _task_runner judges
                # and auto-continues in its task thread. Pause
                # while a task runs is refused by the running
                # check above; cancelling the task pauses the
                # loop instead.
                goal_message = ""
                if task == "/goal" or task.startswith("/goal "):
                    from styx_harness.goal_loop import (
                        GoalLoop, parse_goal_command, public_state)

                    try:
                        action, argument = parse_goal_command(
                            task[len("/goal"):])
                    except ValueError as exc:
                        return _send(self, {"error": "goal: %s" % exc},
                                     400)
                    manager = SessionManager(_data_dir(state))
                    record = None
                    if continue_id:
                        record = manager.load(continue_id)
                    elif action == "set":
                        record = manager.new_session(
                            "goal: %s" % str(argument)[:80])
                        continue_id = record["id"]
                    if record is None:
                        return _send(self, {
                            "started": False,
                            "goal_message":
                                "No goal set. Set one with "
                                "/goal <text>.",
                            "goal": None, "session_id": ""})
                    loop = GoalLoop(
                        record,
                        save=lambda: manager.save(record),
                        emit=lambda kind, payload: state.bus.emit(
                            kind, session_id=record["id"],
                            payload=payload))
                    try:
                        goal_message, kickoff = loop.apply(
                            action, argument,
                            budget=_goal_settings(state)[0])
                    except ValueError as exc:
                        return _send(self, {"error": "goal: %s" % exc},
                                     400)
                    runtime = state.task_runtime
                    if runtime is not None and str(
                            runtime.session.get("id") or "") == \
                            record["id"]:
                        if "goal_loop" in record:
                            runtime.session["goal_loop"] = \
                                record["goal_loop"]
                        else:
                            runtime.session.pop("goal_loop", None)
                    # The goal's session is the active one now,
                    # control commands included, so the overview
                    # and status bar show this goal, not a stale
                    # session's.
                    _set_active_session(state, record["id"])
                    state.bus.emit(
                        "goal.updated", session_id=record["id"],
                        payload={"message":
                                 redact_text(goal_message),
                                 "goal": _redacted_goal_state(
                                     public_state(
                                         record.get("goal_loop")))})
                    if kickoff is None:
                        return _send(self, {
                            "started": False,
                            "goal_message": goal_message,
                            "goal": public_state(
                                record.get("goal_loop")),
                            "session_id": record["id"]})
                    task = kickoff
                provider = str(data.get("provider")
                               or state.settings.get(
                                   "provider", "mock")).strip().lower()
                if provider not in DESKTOP_PROVIDERS:
                    return _send(self, {"error": "unknown provider: %s "
                                        "(use %s)" % (provider, ", ".join(
                                            DESKTOP_PROVIDERS))}, 400)
                try:
                    model = _validate_model_choice(
                        provider,
                        data["model"] if "model" in data
                        else _current_model(state, provider))
                except ValueError as exc:
                    return _send(self, {"error": str(exc)}, 400)
                if "effort" in data:
                    effort = normalize_effort(data.get("effort"))
                    if effort is None:
                        return _send(self, {
                            "error": "effort must be auto or one "
                                     "of " + ", ".join(
                                         EFFORT_LEVELS)}, 400)
                else:
                    effort = _current_effort(state)
                # The picker choice is the session setting: persist
                # what is about to run so a reload shows the same
                # provider and model.
                state.save_settings({"provider": provider,
                                     "model": model,
                                     "effort": effort})
                mode = data.get("permission_mode") or state.settings.get("permission_mode", "ask")
                from styx_harness.vision import image_part_from_base64

                from styx_harness.vision import MAX_IMAGES_PER_TURN

                if len(data.get("images") or []) > MAX_IMAGES_PER_TURN:
                    return _send(self, {"error": "at most %d images "
                                        "per task"
                                        % MAX_IMAGES_PER_TURN}, 400)
                images = []
                for item in data.get("images") or []:
                    if not isinstance(item, dict):
                        return _send(self, {"error": "images must be "
                                            "objects with data"}, 400)
                    try:
                        images.append(image_part_from_base64(
                            item.get("data", ""),
                            item.get("media_type", ""),
                            item.get("name", "")))
                    except ValueError as exc:
                        return _send(self, {"error": "invalid image: "
                                            + str(exc)}, 400)
                # Presence: continuing a session another surface
                # holds warns in the response and on the bus;
                # continuing the desktop's own active session is
                # silent. Warning only, the task still starts.
                presence_warning = _set_active_session(
                    state, continue_id) if continue_id else ""
                thread = threading.Thread(
                    target=self._task_runner,
                    args=(task, provider, mode, data.get("mock_script"),
                          continue_id, model, images),
                    kwargs={"effort": effort}, daemon=True)
                state.task_thread = thread
                thread.start()
                return _send(self, {"started": True, "task": task,
                                    "goal_message": goal_message,
                                    "goal": _goal_payload(
                                        state, continue_id),
                                    "mcp_prompt": mcp_prompt,
                                    "provider": provider, "model": model,
                                    "effort": effort,
                                    "presence_warning":
                                        presence_warning,
                                    "continued": bool(continue_id), "images": len(images),
                                    "session_id": continue_id})
            if path == "/api/task/cancel":
                runtime = state.task_runtime
                if runtime is not None:
                    cancel = getattr(runtime, "cancel", None)
                    if callable(cancel):
                        cancel()
                    else:
                        runtime.cancelled = True
                for approval in list(state.pending_approvals.values()):
                    approval["queue"].put("cancel")
                # Responsive, but honest: while the task thread
                # is still alive (a provider or /goal judge call
                # in flight) the task stays "running" with a
                # cancelling marker, so no second task can start
                # on the session until the thread actually exits
                # and writes the terminal status itself.
                if state.task_thread is not None \
                        and state.task_thread.is_alive():
                    state.current_task["cancelling"] = True
                else:
                    state.current_task["status"] = "cancelled"
                state.bus.emit("task.cancelled", payload={})
                return _send(self, {"cancelled": True})
            if path.startswith("/api/approvals/"):
                approval_id = path.rsplit("/", 1)[-1]
                pending = state.pending_approvals.get(approval_id)
                if pending is None:
                    return _send(self, {"error": "approval not found"}, 404)
                verdict = data.get("decision", "")
                if verdict not in ("approve", "reject", "cancel"):
                    return _send(self, {"error": "decision must be approve, reject, or cancel"}, 400)
                pending["queue"].put(verdict)
                del state.pending_approvals[approval_id]
                return _send(self, {"resolved": approval_id, "decision": verdict})
            if path == "/api/memory":
                store = JsonMemoryStore(os.path.join(_data_dir(state), "memory.json"))
                entry = store.add(data.get("kind", "note"), data.get("text", ""), source="desktop")
                state.bus.emit("memory.created", payload={"id": entry.id})
                return _send(self, entry.__dict__)
            if path == "/api/model":
                provider = str(data.get("provider", "")
                               or state.settings.get(
                                   "provider", "mock")).strip().lower()
                if provider not in DESKTOP_PROVIDERS:
                    return _send(self, {"error": "unknown provider: %s "
                                        "(use %s)" % (provider, ", ".join(
                                            DESKTOP_PROVIDERS))}, 400)
                try:
                    effective = _validate_model_choice(
                        provider, data.get("model", ""))
                except ValueError as exc:
                    return _send(self, {"error": str(exc)}, 400)
                # Verify against the route's own list when it can
                # be read. An unlisted or unverifiable id is still
                # saved (router combos and new ids are real), but
                # the response says plainly that it is unverified
                # instead of pretending the route accepted it.
                catalog = _model_catalog(state, provider)
                verified = any(m["id"] == effective and m.get("listed")
                               for m in catalog["models"])
                warning = ""
                if catalog["error"]:
                    warning = catalog["error"]
                elif not verified:
                    warning = ("%s is not in the route's model list; "
                               "saved anyway, the route may reject it"
                               % effective)
                state.save_settings({"provider": provider,
                                     "model": effective})
                state.bus.emit("model.switched", payload={
                    "provider": provider, "model": effective})
                running = state.current_task.get("status") == "running"
                return _send(self, {
                    "provider": provider, "model": effective,
                    "verified": verified, "warning": warning,
                    "applies": ("next task; the running task keeps "
                                "its model" if running else
                                "next task")})
            if path == "/api/settings":
                if "effort" in data and normalize_effort(
                        data.get("effort")) is None:
                    return _send(self, {
                        "error": "effort must be auto or one of "
                                 + ", ".join(EFFORT_LEVELS)}, 400)
                return _send(self, state.save_settings(data))
            if path == "/api/suggest":
                return _send(self, _suggest(state, data))
            if path == "/api/terminal/create":
                term = state.create_terminal()
                return _send(self, {"id": term.id, "running": True})
            if path == "/api/terminal/input":
                term = state.terminals.get(data.get("id", ""))
                if term is None:
                    return _send(self, {"error": "terminal not found"}, 404)
                term.write(data.get("text", ""))
                return _send(self, {"ok": True})
            if path == "/api/terminal/stop":
                term = state.terminals.get(data.get("id", ""))
                if term is None:
                    return _send(self, {"error": "terminal not found"}, 404)
                term.stop()
                return _send(self, {"stopped": data.get("id")})
            if path == "/api/providers/test":
                base_url = (data.get("base_url", "")
                            or state.settings.get("base_url", "")
                            or DEFAULT_BASE_URL).rstrip("/")
                try:
                    with urllib.request.urlopen(base_url + "/models", timeout=10) as resp:
                        body = json.loads(resp.read().decode("utf-8"))
                    models = [m.get("id") for m in body.get("data", []) if isinstance(m, dict)]
                    return _send(self, {"ok": True, "models": models[:50]})
                except Exception as exc:
                    return _send(self, {"ok": False, "error": redact_text(str(exc))})
            return _send(self, {"error": "unknown api"}, 404)
        except WorkspaceError as exc:
            return _send(self, {"error": str(exc)}, 400)
        except Exception as exc:
            return _send(self, {"error": redact_text(str(exc))}, 500)

    def do_DELETE(self):
        state = self._state()
        if not self._authorized():
            return _send(self, {"error": "unauthorized"}, 401)
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/memory/"):
            entry_id = parsed.path.rsplit("/", 1)[-1]
            store = JsonMemoryStore(os.path.join(_data_dir(state), "memory.json"))
            if store.delete(entry_id):
                state.bus.emit("memory.deleted", payload={"id": entry_id})
                return _send(self, {"deleted": entry_id})
            return _send(self, {"error": "memory not found"}, 404)
        return _send(self, {"error": "unknown api"}, 404)


def serve(port: int = 18766, workspace: str = "./workspace",
          data_dir: str = "./data", token: str = ""):
    global STATE
    STATE = AppState(workspace, data_dir)
    # Per-launch auth token: from the environment (Electron passes
    # one it generated) or generated here. Never written to disk.
    STATE.token = token or os.environ.get("STYX_DESKTOP_TOKEN", "") \
        or secrets.token_urlsafe(24)
    STATE.bus.emit("runtime.ready", payload={"workspace": STATE.workspace.root, "version": __version__})
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print("Styx runtime server at http://127.0.0.1:%d (localhost only)" % port)
    print("Desktop UI: http://127.0.0.1:%d/?token=%s" % (port, STATE.token))
    print("Workspace: %s" % STATE.workspace.root)
    print("First run is local-only: default provider is the offline "
          "mock; provider keys come from the environment only.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def main():
    parser = argparse.ArgumentParser(prog="styx-server")
    parser.add_argument("--port", type=int, default=18766)
    parser.add_argument("--workspace", default="./workspace")
    parser.add_argument("--data-dir", default="./data")
    parser.add_argument("--token", default="",
                        help="per-launch API token (default: "
                             "STYX_DESKTOP_TOKEN or generated)")
    args = parser.parse_args()
    serve(port=args.port, workspace=args.workspace, data_dir=args.data_dir, token=args.token)


if __name__ == "__main__":
    main()
