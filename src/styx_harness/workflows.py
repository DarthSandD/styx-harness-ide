"""Dynamic workflows: model-authored orchestration scripts.

Stage 35 parity. A workflow is a small Python script the model (or
the human, via `styx workflow run`) writes to orchestrate subagents
deterministically: sequential `agent()` calls, `parallel()` fan-out,
`pipeline()` item/stage flow, `phase()`/`log()` narration, and
read-only `tool()` calls. Control flow (loops, conditionals, data
shaping) lives in the script; every agent and tool call comes back
over JSON-lines RPC and passes the runtime's normal delegate/tool
gates (hooks, permission rules, exact approvals, intersected child
permissions), exactly as if the model had called delegate directly.

Trust model: the script is NOT arbitrary Python. It is validated
against an AST allowlist before it runs (no imports, classes,
dunder/private attribute access, eval/exec/open, or format-string
attribute traversal), then executed in a subprocess with a scrubbed
environment, a temporary working directory, and a restricted
builtins set containing only data-shaping helpers plus the workflow
primitives. There is no direct filesystem, network, environment, or
secret access from script code; the only effects are the RPC
primitives. This is defence in depth, not a formal sandbox proof,
so running a workflow still needs exact approval bound to the
script hash (unless a permission rule allows it), like the code
tool. Plan/observe modes may list/show/validate runs but not run.

Every run persists a record under <data_dir>/workflows/<id>.json:
name, script hash (and the script itself, so resume can re-run it),
phases, logs, per-agent steps with spec hashes and summaries, and
the final result. Resume re-runs the same script and reuses cached
results for agent steps whose index and spec hash match a completed
step, so finished work is not re-spent. Concepts only; no
competitor code, prompts, or assets are reproduced.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from styx_harness.logging.audit import redact_text, redact_value

MAX_SCRIPT_CHARS = 50000
MAX_AGENTS = 32
MAX_PARALLEL = 8
MAX_LOGS = 200
MAX_RESULT_CHARS = 20000
READ_TOOLS = ("read", "grep", "glob")
ACTIONS = ("run", "resume", "list", "show", "validate")
READ_ACTIONS = {"list", "show", "validate"}
_ID = re.compile(r"^[a-f0-9]{12}$")
_NAME = re.compile(r"[^a-z0-9_-]+")

WORKFLOW_SCHEMA = {
    "type": "function",
    "function": {
        "name": "workflow",
        "description": (
            "Run a dynamic workflow: a restricted Python script "
            "that orchestrates subagents deterministically. "
            "Primitives: agent(objective, profile='general', "
            "label='', context='', allowed_tools=None, "
            "allowed_paths=None) -> dict with ok/status/summary; "
            "parallel([spec, ...]) runs agent specs (dicts or "
            "objective strings) concurrently and returns results "
            "in order; pipeline(items, stages) runs each item "
            "through stage spec templates ({item}, {previous}, "
            "{index} placeholders) with items in parallel; "
            "phase(title) and log(message) narrate progress; "
            "tool('read'|'grep'|'glob', ...) is read-only. "
            "Variables: args (JSON input), result (set it to "
            "return a JSON value). Optional top-level "
            "meta = {'name': ..., 'description': ..., "
            "'phases': [...]}. No imports, file, network, or "
            "environment access in script code; every agent/tool "
            "call passes the normal permission and approval "
            "gates. Needs exact approval bound to the script "
            "hash. action=list|show|validate inspect runs; "
            "action=resume with run_id re-runs a stored script "
            "reusing completed agent steps."),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "enum": list(ACTIONS)},
                "script": {"type": "string"},
                "name": {"type": "string"},
                "args": {"type": "object"},
                "run_id": {"type": "string"},
                "timeout_seconds": {"type": "number"},
                "max_agents": {"type": "integer"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
}


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def script_hash(script: str) -> str:
    return hashlib.sha256(script.encode("utf-8")).hexdigest()


def _spec_hash(spec: dict) -> str:
    return hashlib.sha256(json.dumps(
        spec, sort_keys=True, default=str).encode("utf-8")).hexdigest()


# -- script validation ------------------------------------------------

_ALLOWED_NODES = (
    ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.Return,
    ast.Assign, ast.AugAssign, ast.Expr, ast.If, ast.For, ast.While,
    ast.Break, ast.Continue, ast.Pass, ast.Try, ast.ExceptHandler,
    ast.Constant, ast.Name, ast.Load, ast.Store, ast.BinOp,
    ast.BoolOp, ast.UnaryOp, ast.Compare, ast.IfExp, ast.Call,
    ast.keyword, ast.List, ast.Tuple, ast.Dict, ast.Set,
    ast.Subscript, ast.Slice, ast.Attribute, ast.JoinedStr,
    ast.FormattedValue, ast.ListComp, ast.SetComp, ast.DictComp,
    ast.GeneratorExp, ast.comprehension, ast.Starred, ast.Lambda,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod,
    ast.Pow, ast.USub, ast.UAdd, ast.Not, ast.Invert, ast.And,
    ast.Or, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
    ast.In, ast.NotIn, ast.Is, ast.IsNot, ast.BitAnd, ast.BitOr,
    ast.BitXor, ast.LShift, ast.RShift,
)
_DENIED_NAMES = {
    "open", "eval", "exec", "compile", "__import__", "input",
    "globals", "locals", "vars", "dir", "getattr", "setattr",
    "delattr", "hasattr", "memoryview", "breakpoint", "help",
    "exit", "quit", "type", "object", "super", "isinstance",
    "issubclass", "callable", "id", "hash", "repr", "format",
    "bytes", "bytearray", "classmethod", "staticmethod",
    "property", "__builtins__", "__loader__", "__spec__",
}
_DENIED_ATTRS = {"format", "format_map"}


def validate_script(script: str) -> dict:
    """AST-allowlist check. Returns meta dict; raises ValueError."""
    if not isinstance(script, str) or not script.strip():
        raise ValueError("workflow script must be a non-empty string")
    if len(script) > MAX_SCRIPT_CHARS:
        raise ValueError("workflow script exceeds %d chars"
                         % MAX_SCRIPT_CHARS)
    try:
        tree = ast.parse(script)
    except SyntaxError as exc:
        raise ValueError("workflow script syntax error at line %s: %s"
                         % (exc.lineno, exc.msg))
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            raise ValueError(
                "workflow script: %s is not allowed (line %s); "
                "scripts orchestrate agents, they do not import, "
                "define classes, or touch the filesystem/network"
                % (type(node).__name__, getattr(node, "lineno", "?")))
        if isinstance(node, ast.Name) and (
                node.id in _DENIED_NAMES
                or (node.id.startswith("__")
                    and node.id.endswith("__"))):
            raise ValueError(
                "workflow script: name %r is not available (line %s)"
                % (node.id, node.lineno))
        if isinstance(node, ast.Attribute) and (
                node.attr.startswith("_")
                or node.attr in _DENIED_ATTRS):
            raise ValueError(
                "workflow script: attribute %r is not allowed "
                "(line %s)" % (node.attr, node.lineno))
        if isinstance(node, ast.FunctionDef) and node.decorator_list:
            raise ValueError(
                "workflow script: decorators are not allowed "
                "(line %s)" % node.lineno)
        if isinstance(node, ast.Constant) and not isinstance(
                node.value, (str, int, float, bool, type(None))):
            raise ValueError(
                "workflow script: constant type %s is not allowed"
                % type(node.value).__name__)
    meta: dict = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name) \
                and node.targets[0].id == "meta":
            try:
                value = ast.literal_eval(node.value)
            except (ValueError, SyntaxError):
                raise ValueError(
                    "workflow meta must be a literal dict")
            if not isinstance(value, dict):
                raise ValueError("workflow meta must be a literal dict")
            meta = value
            break
    name = _NAME.sub("-", str(meta.get("name") or "").strip().lower())
    name = name.strip("-")[:64]
    phases = meta.get("phases") or []
    if not isinstance(phases, list):
        phases = []
    return {
        "name": name,
        "description": str(meta.get("description") or "")[:500],
        "phases": [str(p)[:120] for p in phases][:32],
        "script_sha256": script_hash(script),
        "script_chars": len(script),
    }


# -- run store ----------------------------------------------------------

class WorkflowStore:
    """One JSON record per run under <data_dir>/workflows/."""

    def __init__(self, data_dir: str):
        self.directory = os.path.join(
            os.path.abspath(data_dir), "workflows")

    def _path(self, run_id: str) -> str:
        if not _ID.match(str(run_id or "")):
            raise ValueError("invalid workflow run id: %r" % run_id)
        return os.path.join(self.directory, run_id + ".json")

    def save(self, record: dict) -> None:
        os.makedirs(self.directory, exist_ok=True)
        path = self._path(record["id"])
        tmp = path + ".tmp-%d-%s" % (os.getpid(), uuid.uuid4().hex[:6])
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(record, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)

    def get(self, run_id: str) -> dict | None:
        try:
            with open(self._path(run_id), "r",
                      encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def list(self, limit: int = 20) -> list:
        try:
            names = os.listdir(self.directory)
        except OSError:
            return []
        records = []
        for name in names:
            if name.endswith(".json"):
                record = self.get(name[:-5])
                if record:
                    records.append(record)
        records.sort(key=lambda r: r.get("started", ""), reverse=True)
        return [summarize(r) for r in records[:max(1, limit)]]


def summarize(record: dict) -> dict:
    steps = record.get("steps") or []
    return {
        "id": record.get("id", ""),
        "name": record.get("name", ""),
        "status": record.get("status", ""),
        "started": record.get("started", ""),
        "ended": record.get("ended", ""),
        "script_sha256": record.get("script_sha256", ""),
        "agents": len(steps),
        "agents_ok": sum(1 for s in steps if s.get("ok")),
        "agents_cached": sum(1 for s in steps if s.get("cached")),
        "phases": [p.get("title", "")
                   for p in record.get("phases") or []],
        "error": record.get("error", ""),
        "resumed_from": record.get("resumed_from", ""),
    }


def public_record(record: dict) -> dict:
    """Record without the script body (hash + size only)."""
    out = {k: v for k, v in record.items() if k != "script"}
    out["script_chars"] = len(record.get("script") or "")
    return redact_value(out)


# -- script subprocess ----------------------------------------------------

_BOOTSTRAP = r"""
import io, json, os, sys, traceback

try:
    import resource
    _cpu = int(float(os.environ.get("STYX_WORKFLOW_TIMEOUT", "600"))) + 5
    resource.setrlimit(resource.RLIMIT_CPU, (_cpu, _cpu))
    resource.setrlimit(resource.RLIMIT_AS,
                       (512 * 1024 * 1024, 512 * 1024 * 1024))
except Exception:
    pass

_rpc_out = os.fdopen(os.dup(1), "w", encoding="utf-8")
_rpc_in = sys.stdin
_captured = io.StringIO()
sys.stdout = _captured
_counter = [0]

def _rpc(kind, payload):
    _counter[0] += 1
    _rpc_out.write(json.dumps(
        {"type": kind, "id": _counter[0], "payload": payload}) + "\n")
    _rpc_out.flush()
    line = _rpc_in.readline()
    if not line:
        return {"ok": False, "error": "workflow RPC channel closed"}
    try:
        return json.loads(line).get("result") or {
            "ok": False, "error": "empty workflow RPC result"}
    except ValueError:
        return {"ok": False, "error": "invalid workflow RPC response"}

def agent(objective=None, **kwargs):
    spec = dict(kwargs)
    if objective is not None:
        spec["objective"] = objective
    return _rpc("agent", spec)

def parallel(specs):
    return _rpc("parallel", {"specs": list(specs)}).get("results", [])

def pipeline(items, stages):
    return _rpc("pipeline", {
        "items": list(items), "stages": list(stages)}).get(
            "results", [])

def phase(title):
    _rpc("phase", {"title": str(title)})

def log(message):
    _rpc("log", {"message": str(message)})

def tool(name, **kwargs):
    return _rpc("tool", {"name": str(name), "args": kwargs})

class _Json:
    dumps = staticmethod(json.dumps)
    loads = staticmethod(json.loads)

_builtins = {
    "len": len, "str": str, "int": int, "float": float,
    "bool": bool, "list": list, "dict": dict, "set": set,
    "tuple": tuple, "sorted": sorted, "reversed": reversed,
    "min": min, "max": max, "sum": sum, "any": any, "all": all,
    "enumerate": enumerate, "zip": zip, "range": range,
    "round": round, "abs": abs, "print": print,
    "True": True, "False": False, "None": None,
    "ValueError": ValueError, "KeyError": KeyError,
    "IndexError": IndexError, "TypeError": TypeError,
    "Exception": Exception,
}
try:
    _args = json.loads(os.environ.get("STYX_WORKFLOW_ARGS", "{}"))
except ValueError:
    _args = {}
_namespace = {
    "__builtins__": _builtins, "__name__": "__workflow__",
    "agent": agent, "parallel": parallel, "pipeline": pipeline,
    "phase": phase, "log": log, "tool": tool, "json": _Json(),
    "args": _args, "result": None,
}
_error = ""
try:
    exec(compile(os.environ.get("STYX_WORKFLOW_SCRIPT", ""),
                 "<styx-workflow>", "exec"), _namespace)
except BaseException:
    _error = traceback.format_exc(limit=8)
_result = _namespace.get("result")
try:
    json.dumps(_result)
except (TypeError, ValueError):
    _result = repr(_result)
_rpc_out.write(json.dumps({
    "type": "final", "stdout": _captured.getvalue(),
    "result": _result, "error": _error}) + "\n")
_rpc_out.flush()
"""


def _normalize_spec(raw) -> dict:
    if isinstance(raw, str):
        raw = {"objective": raw}
    if not isinstance(raw, dict):
        raise ValueError("agent spec must be a dict or objective string")
    allowed = {"objective", "profile", "label", "context",
               "allowed_tools", "allowed_paths", "budget",
               "isolation", "verification", "output_schema"}
    spec = {k: v for k, v in raw.items() if k in allowed}
    if not str(spec.get("objective") or "").strip():
        raise ValueError("agent spec needs a non-empty objective")
    return spec


class WorkflowRunner:
    """Runs one validated script; primitives supplied by runtime.

    execute_agent(spec) -> normalized delegate result dict
    {ok, data, error}. execute_tool(name, args) -> normalized dict.
    """

    def __init__(self, store: WorkflowStore, execute_agent,
                 execute_tool, max_agents: int = MAX_AGENTS,
                 max_parallel: int = MAX_PARALLEL, sandbox=None,
                 on_event=None):
        self.store = store
        self.execute_agent = execute_agent
        self.execute_tool = execute_tool
        self.max_agents = max(1, min(int(max_agents or MAX_AGENTS),
                                     MAX_AGENTS))
        self.max_parallel = max(1, min(int(max_parallel or 4),
                                       MAX_PARALLEL))
        self.sandbox = sandbox
        self.on_event = on_event
        self._lock = threading.Lock()
        self._step_index = 0
        self._deadline = None
        self._record: dict = {}
        self._cache: dict = {}

    # -- record helpers ------------------------------------------------

    def _save(self) -> None:
        with self._lock:
            try:
                self.store.save(self._record)
            except OSError:
                pass

    def _emit(self, kind: str, payload: dict) -> None:
        if self.on_event is not None:
            try:
                self.on_event(kind, payload)
            except Exception:
                pass

    def _remaining(self) -> float:
        if self._deadline is None:
            return 600.0
        return max(0.0, self._deadline - time.monotonic())

    # -- agent steps -----------------------------------------------------

    def _run_agent(self, raw_spec, index: int) -> dict:
        try:
            spec = _normalize_spec(raw_spec)
        except ValueError as exc:
            return {"ok": False, "status": "error", "summary": "",
                    "error": str(exc)}
        digest = _spec_hash(spec)
        label = str(spec.pop("label", "") or "")[:120]
        cached = self._cache.get(index)
        if cached and cached.get("spec_hash") == digest \
                and cached.get("ok") and cached.get("result"):
            step = dict(cached)
            step["cached"] = True
            step["label"] = label or step.get("label", "")
            with self._lock:
                self._record["steps"].append(step)
            self._save()
            self._emit("workflow_agent_cached",
                       {"index": index, "label": step["label"]})
            return dict(cached["result"])
        if index >= self.max_agents:
            return {"ok": False, "status": "blocked", "summary": "",
                    "error": "workflow agent cap reached (%d)"
                             % self.max_agents}
        # Bound the child by the workflow deadline unless the
        # script set a tighter budget itself.
        budget = dict(spec.get("budget") or {})
        remaining = self._remaining()
        if remaining <= 0:
            return {"ok": False, "status": "timeout", "summary": "",
                    "error": "workflow timed out before agent %d"
                             % index}
        if not budget.get("time_seconds"):
            budget["time_seconds"] = remaining
            spec["budget"] = budget
        started = time.monotonic()
        self._emit("workflow_agent_started",
                   {"index": index, "label": label,
                    "profile": spec.get("profile", "general")})
        try:
            normalized = self.execute_agent(spec)
        except Exception as exc:  # delegate path should not raise
            normalized = {"ok": False, "data": {},
                          "error": "agent failed: %s" % exc}
        data = normalized.get("data") or {}
        result = {
            "ok": bool(normalized.get("ok")),
            "status": data.get("status", "finished"
                               if normalized.get("ok") else "error"),
            "summary": str(data.get("summary") or "")[:8000],
            "output": data.get("output"),
            "profile": data.get("profile",
                                spec.get("profile", "general")),
            "child_session_id": data.get("child_session_id", ""),
            "error": str(normalized.get("error") or "")[:2000],
        }
        step = {
            "index": index, "label": label,
            "profile": result["profile"],
            "objective": redact_text(
                str(spec.get("objective") or ""))[:500],
            "spec_hash": digest, "ok": result["ok"],
            "status": result["status"], "cached": False,
            "duration_seconds": round(time.monotonic() - started, 3),
            "child_session_id": result["child_session_id"],
            "summary": redact_text(result["summary"])[:2000],
            "error": redact_text(result["error"])[:500],
            "result": redact_value(result),
        }
        with self._lock:
            self._record["steps"].append(step)
            self._record["steps"].sort(key=lambda s: s["index"])
        self._save()
        self._emit("workflow_agent_finished",
                   {"index": index, "label": label,
                    "ok": result["ok"], "status": result["status"]})
        return result

    def _next_index(self) -> int:
        with self._lock:
            index = self._step_index
            self._step_index += 1
            return index

    def _run_parallel(self, specs: list) -> list:
        if not isinstance(specs, list):
            return [{"ok": False, "status": "error", "summary": "",
                     "error": "parallel needs a list of agent specs"}]
        # No silent truncation: indexes past the agent cap return
        # blocked results from _run_agent, visible to the script.
        base = self._step_index
        with self._lock:
            self._step_index += len(specs)
        if not specs:
            return []
        workers = min(self.max_parallel, len(specs))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self._run_agent, spec, base + i)
                       for i, spec in enumerate(specs)]
            return [future.result() for future in futures]

    def _run_pipeline(self, items: list, stages: list) -> list:
        if not isinstance(items, list) or not isinstance(stages, list) \
                or not stages:
            return [{"ok": False, "status": "error", "summary": "",
                     "error": "pipeline needs items and stage specs"}]
        items = items[:64]
        stages = stages[:16]
        base = self._step_index
        with self._lock:
            self._step_index += len(items) * len(stages)

        def run_item(item_index, item):
            previous = ""
            last = {"ok": False, "status": "error", "summary": "",
                    "error": "pipeline produced no result"}
            for stage_index, template in enumerate(stages):
                if isinstance(template, str):
                    template = {"objective": template}
                spec = dict(template or {})
                objective = str(spec.get("objective") or "")
                item_text = item if isinstance(item, str) else json.dumps(
                    item, default=str)
                spec["objective"] = objective.replace(
                    "{item}", item_text).replace(
                    "{previous}", previous).replace(
                    "{index}", str(item_index))
                if not spec.get("label"):
                    spec["label"] = "pipeline %d.%d" % (
                        item_index, stage_index)
                last = self._run_agent(
                    spec, base + item_index * len(stages) + stage_index)
                if not last.get("ok"):
                    return last
                previous = last.get("summary", "")
            return last

        if not items:
            return []
        workers = min(self.max_parallel, len(items))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(run_item, i, item)
                       for i, item in enumerate(items)]
            return [future.result() for future in futures]

    # -- main entry ------------------------------------------------------

    def run(self, script: str, name: str = "", args: dict | None = None,
            timeout_seconds: float = 600.0,
            resumed_from: str = "") -> dict:
        meta = validate_script(script)
        run_id = uuid.uuid4().hex[:12]
        self._record = {
            "id": run_id,
            "name": (name or meta["name"] or "workflow")[:64],
            "description": meta["description"],
            "status": "running",
            "started": _now(), "ended": "",
            "script": script,
            "script_sha256": meta["script_sha256"],
            # Stored raw so resume re-runs with the same input;
            # public_record()/summarize() redact before display.
            "args": args or {},
            "phases": [], "logs": [], "steps": [],
            "result": None, "stdout": "", "error": "",
            "resumed_from": resumed_from,
        }
        if resumed_from:
            prior = self.store.get(resumed_from)
            if prior:
                for step in prior.get("steps") or []:
                    if isinstance(step.get("index"), int):
                        self._cache[step["index"]] = step
        self._save()
        self._emit("workflow_started",
                   {"id": run_id, "name": self._record["name"]})
        timeout = min(max(float(timeout_seconds or 600.0), 1.0),
                      3600.0)
        self._deadline = time.monotonic() + timeout
        final, error = self._run_subprocess(script, args or {})
        self._record["ended"] = _now()
        if error:
            self._record["status"] = "failed"
            self._record["error"] = redact_text(error)[:4000]
        else:
            self._record["status"] = "completed"
            result = (final or {}).get("result")
            encoded = json.dumps(result, default=str)
            if len(encoded) > MAX_RESULT_CHARS:
                result = encoded[:MAX_RESULT_CHARS] + \
                    "\n[workflow result truncated]"
            self._record["result"] = redact_value(result)
            self._record["stdout"] = redact_text(
                str((final or {}).get("stdout") or ""))[:MAX_RESULT_CHARS]
        self._save()
        self._emit("workflow_finished",
                   {"id": run_id, "status": self._record["status"]})
        return self._record

    def _run_subprocess(self, script: str, args: dict):
        from styx_harness.sandbox import scrubbed_env

        argv = [sys.executable, "-c", _BOOTSTRAP]
        workdir = tempfile.mkdtemp(prefix="styx-workflow-")
        if self.sandbox is not None \
                and getattr(self.sandbox, "mode", "off") != "off":
            import shlex

            try:
                argv = self.sandbox.wrap(shlex.join(argv), cwd=workdir)
            except Exception as exc:
                return None, "sandbox unavailable for workflow: %s" % exc
        env = scrubbed_env(home=os.environ.get("HOME", "/tmp"))
        env["STYX_WORKFLOW_SCRIPT"] = script
        env["STYX_WORKFLOW_ARGS"] = json.dumps(args or {})
        env["STYX_WORKFLOW_TIMEOUT"] = str(
            max(1.0, self._remaining()))
        try:
            process = subprocess.Popen(
                argv, cwd=workdir, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True)
        except OSError as exc:
            return None, "workflow subprocess failed to start: %s" % exc
        stderr_chunks: list = []

        def drain():
            try:
                for line in process.stderr:
                    if sum(len(c) for c in stderr_chunks) < 20000:
                        stderr_chunks.append(line)
            except Exception:
                pass

        threading.Thread(target=drain, daemon=True).start()
        # Reader thread + queue so the deadline fires even when the
        # script loops forever without an RPC call.
        import queue as _queue

        lines: _queue.Queue = _queue.Queue()

        def read_lines():
            try:
                for raw in process.stdout:
                    lines.put(raw)
            except Exception:
                pass
            lines.put(None)

        threading.Thread(target=read_lines, daemon=True).start()
        final = None
        error = ""
        try:
            while True:
                remaining = self._remaining()
                if remaining <= 0:
                    error = "workflow timed out"
                    process.kill()
                    break
                try:
                    line = lines.get(timeout=min(remaining, 5.0))
                except _queue.Empty:
                    continue
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                kind = message.get("type")
                if kind == "final":
                    final = message
                    break
                payload = message.get("payload") or {}
                result = self._handle_rpc(kind, payload)
                try:
                    process.stdin.write(json.dumps(
                        {"id": message.get("id"),
                         "result": result}) + "\n")
                    process.stdin.flush()
                except (BrokenPipeError, OSError):
                    break
        finally:
            try:
                if process.stdin and not process.stdin.closed:
                    process.stdin.close()
            except OSError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            for stream in (process.stdout, process.stderr):
                try:
                    if stream and not stream.closed:
                        stream.close()
                except OSError:
                    pass
            try:
                os.rmdir(workdir)
            except OSError:
                pass
        if error:
            return None, error
        if final is None:
            stderr_text = "".join(stderr_chunks).strip()
            return None, ("workflow script exited without a result%s"
                          % (": " + stderr_text[-2000:]
                             if stderr_text else ""))
        if final.get("error"):
            return None, str(final["error"])
        return final, ""

    def _handle_rpc(self, kind: str, payload: dict) -> dict:
        if kind == "agent":
            return self._run_agent(payload, self._next_index())
        if kind == "parallel":
            return {"ok": True,
                    "results": self._run_parallel(
                        payload.get("specs") or [])}
        if kind == "pipeline":
            return {"ok": True,
                    "results": self._run_pipeline(
                        payload.get("items") or [],
                        payload.get("stages") or [])}
        if kind == "phase":
            title = redact_text(str(payload.get("title") or ""))[:200]
            with self._lock:
                if len(self._record["phases"]) < 64:
                    self._record["phases"].append(
                        {"title": title, "at": _now()})
            self._save()
            self._emit("workflow_phase", {"title": title})
            return {"ok": True}
        if kind == "log":
            message = redact_text(
                str(payload.get("message") or ""))[:1000]
            with self._lock:
                if len(self._record["logs"]) < MAX_LOGS:
                    self._record["logs"].append(
                        {"message": message, "at": _now()})
            self._save()
            self._emit("workflow_log", {"message": message})
            return {"ok": True}
        if kind == "tool":
            name = str(payload.get("name") or "")
            if name not in READ_TOOLS:
                return {"ok": False, "data": {},
                        "error": "workflow tool() is read-only; "
                                 "allowed: %s (use agent() for "
                                 "work)" % ", ".join(READ_TOOLS)}
            try:
                return self.execute_tool(
                    name, payload.get("args") or {})
            except Exception as exc:
                return {"ok": False, "data": {},
                        "error": "workflow tool failed: %s" % exc}
        return {"ok": False, "error": "unknown workflow primitive %r"
                % kind}
