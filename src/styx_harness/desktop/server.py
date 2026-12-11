"""Local HTTP runtime server for the Styx desktop app.

Listens on localhost only. The Electron renderer is a plain web page
that talks to this server; it has no Node access and no direct shell
access. Every path, command, and file operation is re-validated here
by the workspace manager and policy engine, even if the renderer
asks for it, so a compromised renderer cannot bypass policy.

Endpoints, all JSON unless noted:
  GET  /api/status, /api/workspace, /api/file, /api/diff, /api/changes,
       /api/search, /api/events, /api/sessions, /api/sessions/<id>,
       /api/memory, /api/audit, /api/settings, /api/terminal/<id>
  POST /api/workspace/open, /api/workspace/create, /api/file, /api/file/delete,
       /api/file/rename, /api/file/revert, /api/task/start, /api/task/cancel,
       /api/approvals/<id>, /api/memory, /api/settings,
       /api/terminal/create, /api/terminal/input, /api/terminal/stop,
       /api/providers/test
  DELETE /api/memory/<id>
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from styx_harness import __version__
from styx_harness.agent.runtime import AgentRuntime
from styx_harness.config import DEFAULT_BASE_URL, StyxConfig
from styx_harness.desktop.state import AppState
from styx_harness.logging.audit import AuditLogger, redact_text
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.mock import DEMO_SCRIPT, MockProvider
from styx_harness.models.openai_compatible import OpenAICompatibleProvider
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.sessions.manager import SessionManager
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager, WorkspaceError

STATE: AppState | None = None


def _read_json(handler) -> dict:
    length = int(handler.headers.get("Content-Length", 0) or 0)
    if length <= 0 or length > 500000:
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


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    # -- helpers -----------------------------------------------------
    def _state(self) -> AppState:
        assert STATE is not None
        return STATE

    def _task_runner(self, task: str, provider_name: str, permission_mode: str, mock_script=None):
        state = self._state()
        # Settings supply the desktop choices; environment config
        # supplies budgets, cost rates, and provider defaults. The
        # default route is the local Styx Router, with native
        # Anthropic and OpenAI-compatible routes also available.
        env_config = StyxConfig.from_env()
        config = StyxConfig(
            workspace=state.workspace.root,
            data_dir=state.data_dir,
            provider=provider_name,
            model=state.settings.get("model", "") or env_config.model,
            base_url=state.settings.get("base_url", "") or env_config.base_url or DEFAULT_BASE_URL,
            anthropic_base_url=env_config.anthropic_base_url,
            max_tokens=env_config.max_tokens,
            stream=env_config.stream,
            max_iterations=int(state.settings.get("max_iterations", 20)),
            command_timeout_seconds=float(state.settings.get("command_timeout", 30)),
            max_output_chars=int(state.settings.get("max_output_chars", 20000)),
            max_tool_calls=env_config.max_tool_calls,
            max_total_tokens=env_config.max_total_tokens,
            max_cost_usd=env_config.max_cost_usd,
            stuck_repeat_limit=env_config.stuck_repeat_limit,
            input_cost_per_million_usd=env_config.input_cost_per_million_usd,
            output_cost_per_million_usd=env_config.output_cost_per_million_usd,
            auto_approve_low=True,
            # Trusted auto-approves medium risk only. High risk still
            # asks, and observe blocks mutations in the runtime.
            auto_approve_medium=(permission_mode == "trusted"),
            auto_approve_high=False,
            permission_mode=permission_mode,
        )
        workspace = WorkspaceManager(config.workspace)
        terminal = TerminalTool(workspace, timeout_seconds=config.command_timeout_seconds,
                                max_output_chars=config.max_output_chars)
        approvals = ApprovalManager(auto_approve_low=True,
                                    auto_approve_medium=config.auto_approve_medium,
                                    auto_approve_high=False, interactive=False)
        policy = PolicyEngine(workspace.root, approvals)
        sessions = SessionManager(config.data_dir)
        session = sessions.new_session(task)
        memory = JsonMemoryStore(os.path.join(config.data_dir, "memory.json"))
        audit = AuditLogger(os.path.join(config.data_dir, "audit.jsonl"))
        try:
            if provider_name == "mock":
                if mock_script:
                    provider = MockProvider(mock_script)
                elif task.strip().lower().startswith("create hello"):
                    provider = MockProvider(list(DEMO_SCRIPT))
                else:
                    provider = MockProvider([{"type": "finish", "summary": "Mock provider: no scripted actions for this task in demo mode."}])
            elif provider_name == "anthropic":
                from styx_harness.models.anthropic import AnthropicProvider

                provider = AnthropicProvider(
                    model=config.model,
                    api_key=config.anthropic_api_key(),
                    base_url=config.anthropic_base_url,
                    stream=config.stream,
                    max_tokens=config.max_tokens,
                    input_cost_per_million=config.input_cost_per_million_usd,
                    output_cost_per_million=config.output_cost_per_million_usd,
                )
            else:
                # styx_router and openai_compatible share the native
                # OpenAI-compatible tool-calling provider.
                provider = OpenAICompatibleProvider(
                    base_url=config.base_url or DEFAULT_BASE_URL,
                    model=config.effective_model(),
                    api_key=config.api_key(),
                    stream=config.stream,
                    input_cost_per_million=config.input_cost_per_million_usd,
                    output_cost_per_million=config.output_cost_per_million_usd,
                )
            from styx_harness.events.store import EventStore

            event_store = EventStore(os.path.join(config.data_dir, "events.sqlite3"))
        except Exception as exc:
            state.current_task = {"status": "failed", "session_id": session["id"],
                                  "task": task, "summary": redact_text(str(exc))}
            state.bus.emit("task.failed", session_id=session["id"],
                           payload={"error": redact_text(str(exc))})
            return
        runtime = AgentRuntime(config, provider, workspace, terminal, policy, sessions,
                               memory, audit, session, event_store=event_store)
        state.task_runtime = runtime
        state.current_task = {"status": "running", "session_id": session["id"], "task": task}
        state.bus.emit("task.started", session_id=session["id"], payload={"task": task})
        state.bus.emit("session.started", session_id=session["id"], payload={"task": task})

        def on_event(entry: dict):
            etype = entry.get("type", "history")
            # Approval cards are emitted by on_approval below with the
            # approval id the renderer resolves; the runtime history
            # copies would duplicate them without that id.
            if etype in ("approval_requested", "approval_resolved", "session_started"):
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
            elif etype in ("policy_blocked", "provider_error"):
                bus_type = "agent.error"
            elif etype == "approval_rejected":
                bus_type = "approval.resolved"
            elif etype in ("session_finished",):
                bus_type = "session.completed"
            elif etype in ("session_stopped", "session_failed"):
                bus_type = "session.failed"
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

        def on_approval(command: str, cwd: str, risk: str, reasons: list[str]):
            state._approval_counter += 1
            approval_id = "appr-%d" % state._approval_counter
            result_queue: queue.Queue = queue.Queue()
            state.pending_approvals[approval_id] = {"id": approval_id, "command": command, "cwd": cwd,
                                                    "risk": risk, "reasons": reasons, "queue": result_queue}
            state.bus.emit("approval.requested", session_id=session["id"],
                           payload={"approval_id": approval_id, "command": command, "cwd": cwd, "risk": risk, "reasons": reasons})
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
            result = runtime.run()
        except Exception as exc:
            result = {"status": "failed", "summary": str(exc), "session_id": session["id"]}
            state.bus.emit("task.failed", session_id=session["id"], payload={"error": redact_text(str(exc))})
        state.current_task = {"status": result.get("status", "finished"), "session_id": session["id"], "task": task,
                              "report": result.get("report", ""), "summary": result.get("summary", ""),
                              "usage": result.get("usage", {}), "cost_usd": result.get("cost_usd", 0.0),
                              "cost_known": result.get("cost_known", False),
                              "tool_calls": result.get("tool_calls", 0),
                              "event_log_path": result.get("event_log_path", "")}
        state.bus.emit("task.completed" if result.get("status") == "finished" else "task.failed",
                       session_id=session["id"], payload={"summary": result.get("summary", "")})
        state.bus.emit("session.completed", session_id=session["id"], payload={"summary": result.get("summary", "")})

    # -- routing -----------------------------------------------------
    def do_GET(self):
        state = self._state()
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        try:
            if path == "/api/status":
                return _send(self, {"app": "Styx", "version": __version__, "runtime": "ready",
                                    "workspace": state.workspace.root, "provider": state.settings.get("provider"),
                                    "permission_mode": state.settings.get("permission_mode"),
                                    "task": state.current_task})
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
                sessions = SessionManager(state.data_dir)
                return _send(self, {"sessions": sessions.list_sessions()})
            if path.startswith("/api/sessions/"):
                sessions = SessionManager(state.data_dir)
                return _send(self, sessions.load(path.rsplit("/", 1)[-1]))
            if path == "/api/memory":
                store = JsonMemoryStore(os.path.join(state.data_dir, "memory.json"))
                return _send(self, {"entries": [e.__dict__ for e in store.list_entries()]})
            if path == "/api/audit":
                audit = AuditLogger(os.path.join(state.data_dir, "audit.jsonl"))
                events = audit.read_all()[-200:]
                return _send(self, {"events": events})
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
        data = _read_json(self)
        try:
            if path == "/api/workspace/open":
                new_root = data.get("path", "")
                if not new_root or not os.path.isdir(new_root):
                    return _send(self, {"error": "folder does not exist"}, 400)
                state.workspace = WorkspaceManager(new_root)
                state.take_baseline()
                state.bus.emit("workspace.opened", payload={"root": new_root})
                return _send(self, {"root": new_root, "files": state.list_tree()})
            if path == "/api/workspace/create":
                new_root = data.get("path", "")
                os.makedirs(new_root, exist_ok=True)
                state.workspace = WorkspaceManager(new_root)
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
            if path == "/api/task/start":
                if state.current_task.get("status") == "running":
                    return _send(self, {"error": "a task is already running"}, 409)
                task = data.get("task", "").strip()
                if not task:
                    return _send(self, {"error": "task is required"}, 400)
                provider = data.get("provider") or state.settings.get("provider", "mock")
                mode = data.get("permission_mode") or state.settings.get("permission_mode", "ask")
                thread = threading.Thread(target=self._task_runner, args=(task, provider, mode, data.get("mock_script")), daemon=True)
                state.task_thread = thread
                thread.start()
                return _send(self, {"started": True, "task": task})
            if path == "/api/task/cancel":
                if state.task_runtime is not None:
                    state.task_runtime.cancelled = True
                for approval in list(state.pending_approvals.values()):
                    approval["queue"].put("cancel")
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
                store = JsonMemoryStore(os.path.join(state.data_dir, "memory.json"))
                entry = store.add(data.get("kind", "note"), data.get("text", ""), source="desktop")
                state.bus.emit("memory.created", payload={"id": entry.id})
                return _send(self, entry.__dict__)
            if path == "/api/settings":
                return _send(self, state.save_settings(data))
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
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/memory/"):
            entry_id = parsed.path.rsplit("/", 1)[-1]
            store = JsonMemoryStore(os.path.join(state.data_dir, "memory.json"))
            if store.delete(entry_id):
                state.bus.emit("memory.deleted", payload={"id": entry_id})
                return _send(self, {"deleted": entry_id})
            return _send(self, {"error": "memory not found"}, 404)
        return _send(self, {"error": "unknown api"}, 404)


def serve(port: int = 18766, workspace: str = "./workspace", data_dir: str = "./data"):
    global STATE
    STATE = AppState(workspace, data_dir)
    STATE.bus.emit("runtime.ready", payload={"workspace": STATE.workspace.root, "version": __version__})
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print("Styx runtime server at http://127.0.0.1:%d (localhost only)" % port)
    print("Workspace: %s" % STATE.workspace.root)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def main():
    parser = argparse.ArgumentParser(prog="styx-server")
    parser.add_argument("--port", type=int, default=18766)
    parser.add_argument("--workspace", default="./workspace")
    parser.add_argument("--data-dir", default="./data")
    args = parser.parse_args()
    serve(port=args.port, workspace=args.workspace, data_dir=args.data_dir)


if __name__ == "__main__":
    main()
