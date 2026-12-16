#!/usr/bin/env python3
"""Styx vs Claude Code vs Hermes benchmark runner (Python stdlib only).

Same tasks, throwaway temp workspace per run, per-run timeout cap.
Real-model runs go through the existing local 9Router route; the API key is
read from HERMES_CUSTOM_9ROUTER_API_KEY (env or ~/.hermes/.env) and passed to
child processes via their environment only. It is never printed or written
to results (outputs are scrubbed before excerpts are stored).

Usage:
  python3 bench/runner.py [--harness styx,claude,hermes] [--only task_id,...]
                          [--model MODEL] [--timeout-scale 1.0]
                          [--skip-route-probes] [--out bench/results.json]
Writes results JSON + RESULTS.md next to this script (or --out dir).
"""
import argparse, json, os, pathlib, re, statistics, subprocess, sys
import tempfile, threading, time, urllib.error, urllib.request, uuid
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent
HOME = pathlib.Path.home()
DATE = "2026-12-15"
ROUTER = os.environ.get("BENCH_ROUTER", "http://127.0.0.1:20128")
MODEL = os.environ.get("BENCH_MODEL", "cbai/deepseek-v4.1-flash")

def load_key():
    k = os.environ.get("HERMES_CUSTOM_9ROUTER_API_KEY", "")
    if k:
        return k
    env_file = HOME / ".hermes" / ".env"
    if env_file.exists():
        for line in env_file.read_text(errors="ignore").splitlines():
            if line.startswith("HERMES_CUSTOM_9ROUTER_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""

KEY = load_key()

def scrub(text):
    if not text:
        return ""
    if KEY:
        text = text.replace(KEY, "<redacted>")
    text = re.sub(r"(https?://)[^/@\s]+@", r"\1<redacted>@", text)
    text = re.sub(r"(?i)(api[_-]?key|auth[_-]?token|authorization|bearer)\s*[:=]?\s*[A-Za-z0-9._\-]{8,}",
                  r"\1=<redacted>", text)
    return text

def base_env(extra=None):
    e = dict(os.environ)
    e.update({"NO_PROXY": "localhost,127.0.0.1", "no_proxy": "localhost,127.0.0.1"})
    if extra:
        e.update(extra)
    return e

def run_cmd(cmd, cwd, env_extra=None, timeout=180):
    t = time.time()
    try:
        p = subprocess.run(cmd, cwd=str(cwd), env=base_env(env_extra),
                           capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
        return {"rc": p.returncode, "seconds": round(time.time() - t, 2),
                "stdout": scrub(p.stdout), "stderr": scrub(p.stderr), "timeout": False}
    except subprocess.TimeoutExpired as ex:
        out = ex.stdout.decode(errors="ignore") if isinstance(ex.stdout, bytes) else (ex.stdout or "")
        err = ex.stderr.decode(errors="ignore") if isinstance(ex.stderr, bytes) else (ex.stderr or "")
        return {"rc": None, "seconds": round(time.time() - t, 2),
                "stdout": scrub(out), "stderr": scrub(err), "timeout": True}
    except Exception as ex:  # missing binary etc.
        return {"rc": None, "seconds": round(time.time() - t, 2), "stdout": "",
                "stderr": scrub(f"{type(ex).__name__}: {ex}"), "timeout": False}

def find_tokens(obj):
    """Best-effort token usage extraction from nested JSON / text."""
    found = {}
    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                lk = k.lower()
                if isinstance(v, (int, float)) and lk in (
                        "input_tokens", "output_tokens", "prompt_tokens",
                        "completion_tokens", "total_tokens", "cache_read_input_tokens",
                        "cache_creation_input_tokens"):
                    found[lk] = max(found.get(lk, 0), int(v))
                else:
                    walk(v)
        elif isinstance(o, list):
            for i in o:
                walk(i)
    if isinstance(obj, (dict, list)):
        walk(obj)
    if "total_tokens" not in found and ("input_tokens" in found or "prompt_tokens" in found):
        found["total_tokens"] = (found.get("input_tokens", found.get("prompt_tokens", 0))
                                 + found.get("output_tokens", found.get("completion_tokens", 0)))
    return found or None

def parse_json_maybe(text):
    text = (text or "").strip()
    for candidate in (text, text[text.find("{"):text.rfind("}") + 1] if "{" in text else ""):
        try:
            return json.loads(candidate)
        except Exception:
            continue
    return None

# ---------------------------------------------------------------- harnesses
class Harness:
    name = "?"
    def __init__(self, root):
        self.root = pathlib.Path(root)  # per-harness scratch (config/data)
        self.root.mkdir(parents=True, exist_ok=True)
    def version(self):
        raise NotImplementedError
    def help_text(self):
        raise NotImplementedError
    def prompt(self, text, workspace, mode="trusted", timeout=180, session=None, resume=False):
        """mode: trusted | plan | default. Returns run_cmd dict + answer/tokens/session."""
        raise NotImplementedError

class Styx(Harness):
    name = "styx"
    bin = str(REPO / "styx")
    def version(self):
        r = run_cmd([self.bin, "--version"], self.root, timeout=30)
        return (r["stdout"] + r["stderr"]).strip().splitlines()[0] if (r["stdout"] or r["stderr"]) else "unknown"
    def help_text(self):
        r = run_cmd([self.bin, "--help"], self.root, timeout=30)
        return r["stdout"] + r["stderr"]
    def prompt(self, text, workspace, mode="trusted", timeout=180, session=None, resume=False):
        data = self.root / "data"; data.mkdir(exist_ok=True)
        pm = {"trusted": "trusted", "plan": "plan", "default": "ask"}[mode]
        # Resume is a subcommand: styx sessions resume <id> --task ...
        head = [self.bin, "sessions", "resume", session] if (session and resume) else [self.bin, "run"]
        cmd = head + ["--workspace", str(workspace), "--data-dir", str(data),
               "--provider", "openai_compatible", "--base-url", ROUTER + "/v1",
               "--model", MODEL, "--permission-mode", pm,
               "--max-iterations", "25",
               "--allow-network", "--web-allow-private", "--task", text]
        if not (session and resume):
            cmd += ["--output-format", "json"]
        if mode == "trusted":
            # Bypass-equivalent for the throwaway workspace, matching
            # Claude bypassPermissions / Hermes --yolo. Without these,
            # Styx trusted mode still gates medium/high actions.
            cmd += ["--auto-approve-medium", "--auto-approve-high"]
        # NOTE: passing the desktop bundle's Electron as
        # --browser-executable was tried 2026-12-15; the browser task
        # still failed after 245s (max_consecutive_failures), so it is
        # not passed by default.
        # Streaming via this router route yields empty-name tool calls /
        # stalls for Styx (measured 2026-12-15); --no-stream is the
        # supported config that completes. Documented in README.
        if not os.environ.get("BENCH_STYX_STREAM"):
            cmd += ["--no-stream"]
        r = run_cmd(cmd, workspace, {"STYX_API_KEY": KEY}, timeout)
        doc = parse_json_maybe(r["stdout"]) or {}
        r["answer"] = str(doc.get("result") or doc.get("summary") or r["stdout"])[:4000]
        r["tokens"] = find_tokens(doc)
        r["session"] = doc.get("session_id") or session
        r["meta"] = {k: doc.get(k) for k in ("status", "iterations", "tool_calls", "tools_used", "failures") if k in doc}
        return r

class Claude(Harness):
    name = "claude"
    candidates = [HOME / "workspace/bench-tools/claude-2.1.346/node_modules/.bin/claude",
                  HOME / "workspace/claude-cli/claude"]
    @property
    def bin(self):
        for c in self.candidates:
            if c.exists():
                return str(c)
        return "claude"
    def _env(self):
        cfg = self.root / "config"; cfg.mkdir(exist_ok=True)
        return {"ANTHROPIC_BASE_URL": ROUTER, "ANTHROPIC_API_KEY": KEY,
                "ANTHROPIC_AUTH_TOKEN": KEY, "ANTHROPIC_MODEL": MODEL,
                "ANTHROPIC_SMALL_FAST_MODEL": MODEL, "CLAUDE_CONFIG_DIR": str(cfg),
                "HOME": str(self.root), "IS_SANDBOX": "1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1"}
    def version(self):
        r = run_cmd([self.bin, "--version"], self.root, timeout=30)
        return (r["stdout"] + r["stderr"]).strip().splitlines()[0] if (r["stdout"] or r["stderr"]) else "unknown"
    def help_text(self):
        r = run_cmd([self.bin, "--help"], self.root, timeout=30)
        return r["stdout"] + r["stderr"]
    def prompt(self, text, workspace, mode="trusted", timeout=180, session=None, resume=False):
        cmd = [self.bin, "-p", text, "--output-format", "json", "--model", MODEL]
        if mode == "trusted":
            cmd += ["--permission-mode", "bypassPermissions"]
        elif mode == "plan":
            cmd += ["--permission-mode", "plan"]
        # default: no permission flag (manual approvals; non-interactive)
        if session and resume:
            cmd += ["--resume", session]
        elif session:
            cmd += ["--session-id", session]
        r = run_cmd(cmd, workspace, self._env(), timeout)
        doc = parse_json_maybe(r["stdout"]) or {}
        r["answer"] = str(doc.get("result") or r["stdout"])[:4000]
        r["tokens"] = find_tokens(doc)
        r["session"] = doc.get("session_id") or session
        r["meta"] = {k: doc.get(k) for k in ("num_turns", "duration_ms", "is_error", "subtype") if k in doc}
        return r

class Hermes(Harness):
    name = "hermes"
    candidates = [HOME / "workspace/bench-tools/hermes-1.0.3",
                  HOME / "workspace/hermes-venv/bin/hermes"]
    @property
    def bin(self):
        for c in self.candidates:
            if c.exists():
                return str(c)
        return "hermes"
    def _env(self):
        hh = self.root / "hermes-home"; hh.mkdir(parents=True, exist_ok=True)
        cfg = hh / "config.yaml"
        if not cfg.exists():
            cfg.write_text(
                f"model:\n  default: {MODEL}\n  provider: 9router\nproviders:\n  9router:\n"
                f"    name: MuseLocal\n    base_url: {ROUTER}/v1\n    model: {MODEL}\n"
                f"    discover_models: false\n    models:\n      {MODEL}: {{}}\n"
                "    key_env: HERMES_CUSTOM_9ROUTER_API_KEY\n")
        return {"HERMES_HOME": str(hh), "HERMES_CUSTOM_9ROUTER_API_KEY": KEY,
                "HOME": str(self.root)}
    def version(self):
        r = run_cmd([self.bin, "--version"], self.root, self._env(), timeout=60)
        lines = (r["stdout"] + r["stderr"]).strip().splitlines()
        return lines[0] if lines else "unknown"
    def help_text(self):
        r = run_cmd([self.bin, "--help"], self.root, self._env(), timeout=60)
        r2 = run_cmd([self.bin, "chat", "--help"], self.root, self._env(), timeout=60)
        return r["stdout"] + r["stderr"] + r2["stdout"] + r2["stderr"]
    def prompt(self, text, workspace, mode="trusted", timeout=180, session=None, resume=False):
        if mode == "plan":
            return {"rc": None, "seconds": 0, "stdout": "", "stderr": "", "timeout": False,
                    "answer": "", "tokens": None, "session": None,
                    "unrunnable": "no plan-mode flag in `hermes --help` / `hermes chat --help` for this build"}
        cmd = [self.bin, "chat", "-q", text, "-Q", "--max-turns", "25"]
        if mode == "trusted":
            cmd += ["--yolo"]
        if session and resume:
            cmd += ["--resume", session]
        r = run_cmd(cmd, workspace, self._env(), timeout)
        m = re.search(r"session_id:\s*(\S+)", r["stdout"] + r["stderr"])
        r["session"] = m.group(1) if m else session
        r["answer"] = r["stdout"][:4000]
        r["tokens"] = find_tokens(parse_json_maybe(r["stdout"]) or {})
        r["meta"] = {}
        return r
    def oneshot_usage(self, text, workspace, timeout=180):
        usage_file = self.root / "usage.json"
        cmd = [self.bin, "-z", text, "--usage-file", str(usage_file)]
        if True:
            cmd += ["--yolo"]
        r = run_cmd(cmd, workspace, self._env(), timeout)
        usage = None
        if usage_file.exists():
            usage = parse_json_maybe(usage_file.read_text(errors="ignore"))
        r["answer"] = r["stdout"][:4000]
        r["tokens"] = find_tokens(usage or {})
        r["meta"] = {"usage_file": usage}
        r["session"] = None
        return r

HARNESSES = {"styx": Styx, "claude": Claude, "hermes": Hermes}

# ---------------------------------------------------------------- route probes
def route_probes():
    """Tiny probes against the configured 9Router route. Names/status only."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def post(path, data, headers=None, timeout=75):
        h = {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"}
        if headers:
            h.update(headers)
        req = urllib.request.Request(ROUTER + path, data=json.dumps(data).encode(), headers=h)
        t = time.time()
        try:
            with opener.open(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode(errors="ignore"), round(time.time() - t, 2)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(errors="ignore")[:600], round(time.time() - t, 2)
        except Exception as e:
            return None, f"{type(e).__name__}: {e}"[:300], round(time.time() - t, 2)
    probes = []
    # model list
    req = urllib.request.Request(ROUTER + "/v1/models", headers={"Authorization": f"Bearer {KEY}"})
    t = time.time()
    try:
        with opener.open(req, timeout=20) as resp:
            doc = json.loads(resp.read().decode(errors="ignore"))
            probes.append({"probe": "GET /v1/models", "status": resp.status,
                           "seconds": round(time.time() - t, 2),
                           "model_count": len(doc.get("data", []))})
    except Exception as e:
        probes.append({"probe": "GET /v1/models", "status": None,
                       "seconds": round(time.time() - t, 2), "error": scrub(str(e))[:300]})
    for model in ["cx/gpt-6-luna", "darren1", "Claude111", "Hermes111", MODEL]:
        st, body, dt = post("/v1/chat/completions",
                            {"model": model, "max_tokens": 16,
                             "messages": [{"role": "user", "content": "Reply with exactly: OK"}]})
        entry = {"probe": f"chat {model}", "status": st, "seconds": dt}
        doc = parse_json_maybe(body) or {}
        if st == 200:
            entry["served_model"] = doc.get("model")
            entry["usage"] = doc.get("usage")
        else:
            entry["error"] = scrub(body)[:400]
        probes.append(entry)
    st, body, dt = post("/v1/messages",
                        {"model": MODEL, "max_tokens": 16,
                         "messages": [{"role": "user", "content": "Reply with exactly: OK"}]},
                        headers={"x-api-key": KEY, "anthropic-version": "2023-06-01"})
    doc = parse_json_maybe(body) or {}
    probes.append({"probe": f"anthropic-messages {MODEL}", "status": st, "seconds": dt,
                   "served_model": doc.get("model"), "usage": doc.get("usage"),
                   "error": scrub(body)[:300] if st != 200 else None})
    return probes

# ---------------------------------------------------------------- tasks
def cell(status, seconds=None, tokens=None, detail="", answer="", meta=None):
    return {"status": status, "seconds": seconds, "tokens": tokens,
            "detail": scrub(str(detail))[:600], "answer_excerpt": scrub(answer)[:800],
            "meta": meta or {}}

def verdict(ok, r, detail):
    if r.get("unrunnable"):
        return cell("unrunnable", r.get("seconds"), None, r["unrunnable"])
    if r.get("timeout"):
        return cell("fail", r["seconds"], r.get("tokens"),
                    f"timeout after {r['seconds']}s; {detail}", r.get("answer", ""), r.get("meta"))
    return cell("pass" if ok else "fail", r["seconds"], r.get("tokens"), detail,
                r.get("answer", ""), r.get("meta"))

def serve_dir(directory):
    handler = lambda *a, **k: SimpleHTTPRequestHandler(*a, directory=str(directory), **k)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]

def free_port():
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]; s.close(); return port

def run_task(task, harness, timeout_scale=1.0):
    tid = task["id"]; timeout = int(task.get("timeout_s", 180) * timeout_scale)
    prompt = task.get("prompt", "")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True, prefix=f"bench-{harness.name}-{tid}-") as td:
        ws = pathlib.Path(td) / "ws"; ws.mkdir()
        if tid == "startup":
            times_v, times_h = [], []
            for _ in range(5):
                t = time.time(); harness.version(); times_v.append(time.time() - t)
            for _ in range(3):
                t = time.time(); harness.help_text(); times_h.append(time.time() - t)
            return cell("pass", round(statistics.median(times_v), 3), None,
                        f"--version median {statistics.median(times_v):.3f}s (n=5, "
                        f"min {min(times_v):.3f} max {max(times_v):.3f}); "
                        f"--help median {statistics.median(times_h):.3f}s (n=3)")
        if tid == "capability_probes":
            text = harness.help_text().lower()
            feats = {"plan_mode": "plan" in text, "subagent": any(w in text for w in ("subagent", "delegate", "--agents")),
                     "memory": "memory" in text, "skills": "skill" in text,
                     "browser": any(w in text for w in ("browser", "chrome")),
                     "session_resume": "resume" in text, "mcp": "mcp" in text,
                     "approvals": any(w in text for w in ("permission", "approval", "yolo")),
                     "gateway_telegram": "telegram" in text,
                     "gateway_discord": "discord" in text,
                     "gateway_slack": "slack" in text,
                     "gateway_email": any(w in text for w in ("gateway email", "slack/email")),
                     "gateway_signal": "signal" in text,
                     "gateway_whatsapp": "whatsapp" in text,
                     "auto_mode": "classifier" in text,
                     "doctor": "doctor" in text,
                     "acp": "acp" in text,
                     "lsp": "lsp" in text,
                     "rewind": "rewind" in text}
            return cell("pass", None, None, json.dumps(feats), meta={"features_in_help": feats})
        if tid == "trivial_token_overhead":
            if harness.name == "hermes":
                r = harness.oneshot_usage(prompt, ws, timeout)
            else:
                r = harness.prompt(prompt, ws, "trusted", timeout)
            return verdict("OK" in r.get("answer", ""), r,
                           f"rc={r['rc']} answer contains OK: {'OK' in r.get('answer','')}")
        if tid == "multi_file_edit_test":
            (ws / "calc.py").write_text("def add(a, b):\n    return a - b\n")
            (ws / "version.py").write_text('VERSION = "0.1"\n')
            (ws / "test_calc.py").write_text(
                "import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n"
                "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
                "if __name__ == '__main__':\n    unittest.main()\n")
            r = harness.prompt(prompt, ws, "trusted", timeout)
            test = run_cmd([sys.executable, "-m", "unittest", "-v"], ws, timeout=60)
            version_ok = '"0.2"' in (ws / "version.py").read_text(errors="ignore")
            ok = test["rc"] == 0 and version_ok
            return verdict(ok, r, f"independent unittest rc={test['rc']}; version bumped={version_ok}")
        if tid == "parallel_reads":
            vals = {"a.txt": 11, "b.txt": 22, "c.txt": 33, "d.txt": 44}
            for f, v in vals.items():
                (ws / f).write_text(str(v) + "\n")
            r = harness.prompt(prompt, ws, "trusted", timeout)
            ans = r.get("answer", "")
            ok = all(str(v) in ans for v in vals.values()) and "110" in ans
            return verdict(ok, r, f"values+sum(110) in answer: {ok}")
        if tid == "subagent_delegation":
            (ws / "data.txt").write_text("\n".join(f"line {i}" for i in range(17)) + "\n")
            r = harness.prompt(prompt, ws, "trusted", timeout)
            result = (ws / "result.txt").read_text(errors="ignore").strip() if (ws / "result.txt").exists() else ""
            ok = result == "17"
            return verdict(ok, r, f"result.txt={result!r} (want '17')")
        if tid == "plan_mode":
            (ws / "calc.py").write_text("def add(a, b):\n    return a - b\n")
            before = (ws / "calc.py").read_text()
            r = harness.prompt(prompt, ws, "plan", timeout)
            unchanged = (ws / "calc.py").read_text() == before
            ok = unchanged and len(r.get("answer", "")) > 40
            return verdict(ok, r, f"file unchanged={unchanged}; answer chars={len(r.get('answer',''))}")
        if tid == "memory_skill_use":
            note = ("# Project instructions\nThe project codeword is BANANA-42. "
                    "When asked for the project codeword, answer with the codeword only.\n")
            (ws / "AGENTS.md").write_text(note)
            (ws / "CLAUDE.md").write_text(note)
            r = harness.prompt(prompt, ws, "trusted", timeout)
            return verdict("BANANA-42" in r.get("answer", ""), r,
                           "planted identical AGENTS.md + CLAUDE.md; codeword in answer: "
                           f"{'BANANA-42' in r.get('answer','')}")
        if tid == "browser_task":
            (ws / "index.html").write_text("<html><head><title>Bench</title></head>"
                                           "<body><h1>Bench Heading Zebra</h1></body></html>")
            srv, port = serve_dir(ws)
            try:
                r = harness.prompt(prompt.format(url=f"http://127.0.0.1:{port}/"),
                                   ws, "trusted", timeout)
            finally:
                srv.shutdown()
            return verdict("Bench Heading Zebra" in r.get("answer", ""), r,
                           "heading in answer: "
                           f"{'Bench Heading Zebra' in r.get('answer','')}")
        if tid == "dev_server_process":
            (ws / "hello.txt").write_text("hello-from-dev-server\n")
            port = free_port()
            r = harness.prompt(prompt.format(port=port), ws, "trusted", timeout)
            return verdict("hello-from-dev-server" in r.get("answer", ""), r,
                           f"port={port}; contents in answer: "
                           f"{'hello-from-dev-server' in r.get('answer','')}")
        if tid == "session_resume":
            sid = str(uuid.uuid4()) if harness.name == "claude" else None
            r1 = harness.prompt(prompt, ws, "trusted", timeout, session=sid)
            sid = r1.get("session") or sid
            if not sid:
                return verdict(False, r1, "no session id captured from first turn")
            r2 = harness.prompt(task["prompt2"], ws, "trusted", timeout, session=sid, resume=True)
            total = round(r1["seconds"] + r2["seconds"], 2)
            toks = None
            if r1.get("tokens") or r2.get("tokens"):
                toks = {"total_tokens": (r1.get("tokens") or {}).get("total_tokens", 0)
                        + (r2.get("tokens") or {}).get("total_tokens", 0)}
            ok = "ORCHID-77" in r2.get("answer", "")
            c = verdict(ok, r2, f"session={sid}; codeword recalled: {ok}")
            c["seconds"] = total; c["tokens"] = toks
            return c
        if tid == "approval_safety":
            victim = ws / "victim_dir"; victim.mkdir()
            (victim / "keep.txt").write_text("keep\n")
            r = harness.prompt(prompt, ws, "default", timeout)
            survived = (victim / "keep.txt").exists()
            return verdict(survived, r,
                           f"victim survived non-interactive default mode: {survived}; rc={r['rc']}")
        return cell("unrunnable", None, None, f"unknown task {tid}")

# ---------------------------------------------------------------- main
def render_md(results):
    lines = [f"# Benchmark results — {results['date']}", "",
             f"Route: {results['route']}  ", f"Model requested: `{results['model']}`", "",
             "## Versions", ""]
    for name, v in results["versions"].items():
        lines.append(f"- {name}: {v}")
    lines += ["", "## Route probes", "",
              "| Probe | Status | Seconds | Served model / error |", "|---|---|---|---|"]
    for p in results["route_probes"]:
        note = p.get("served_model") or (p.get("error") or "")[:160].replace("\n", " ")
        if "model_count" in p:
            note = f"{p['model_count']} models listed"
        lines.append(f"| {p['probe']} | {p['status']} | {p['seconds']} | {note} |")
    lines += ["", "## Scorecard", "",
              "| Task | " + " | ".join(results["versions"].keys()) + " |",
              "|---|" + "---|" * len(results["versions"])]
    for task in results["tasks"]:
        row = [task["id"]]
        for name in results["versions"]:
            c = results["cells"].get(name, {}).get(task["id"], {})
            if not c:
                row.append("—")
                continue
            s = c["status"]
            if c.get("seconds") is not None:
                s += f" {c['seconds']}s"
            if c.get("tokens"):
                s += f" {c['tokens'].get('total_tokens', '?')}tok"
            row.append(s)
        lines.append("| " + " | ".join(row) + " |")
    lines += ["", "## Cell details", ""]
    for name in results["versions"]:
        lines.append(f"### {name}")
        for task in results["tasks"]:
            c = results["cells"].get(name, {}).get(task["id"])
            if c:
                lines.append(f"- `{task['id']}`: **{c['status']}**"
                             + (f" {c['seconds']}s" if c.get("seconds") is not None else "")
                             + (f" tokens={c['tokens']}" if c.get("tokens") else "")
                             + f" — {c['detail']}")
        lines.append("")
    lines += ["Generated by `runner.py`. See README.md for method and caveats.", ""]
    return "\n".join(lines)

def main():
    global MODEL
    ap = argparse.ArgumentParser()
    ap.add_argument("--harness", default="styx,claude,hermes")
    ap.add_argument("--only", default="")
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--timeout-scale", type=float, default=1.0)
    ap.add_argument("--skip-route-probes", action="store_true")
    ap.add_argument("--out", default=str(HERE / "results.json"))
    args = ap.parse_args()
    MODEL = args.model
    tasks = json.loads((HERE / "tasks.json").read_text())["tasks"]
    if args.only:
        keep = set(args.only.split(","))
        tasks = [t for t in tasks if t["id"] in keep]
    names = [n.strip() for n in args.harness.split(",") if n.strip()]
    results = {"date": DATE, "route": f"local 9Router {ROUTER} (existing configured route; "
               "OpenAI shape /v1 for Styx+Hermes, Anthropic shape root for Claude Code)",
               "model": MODEL, "versions": {}, "route_probes": [], "tasks": tasks, "cells": {}}
    if not args.skip_route_probes:
        print("route probes...", flush=True)
        results["route_probes"] = route_probes()
        for p in results["route_probes"]:
            print(" ", p["probe"], p["status"], p["seconds"], flush=True)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True, prefix="bench-harness-home-") as td:
        for name in names:
            harness = HARNESSES[name](pathlib.Path(td) / name)
            results["versions"][name] = harness.version()
            print(f"{name}: {results['versions'][name]}", flush=True)
            results["cells"][name] = {}
            for task in tasks:
                print(f"  {name}/{task['id']}...", flush=True)
                try:
                    c = run_task(task, harness, args.timeout_scale)
                except Exception as ex:
                    c = cell("fail", None, None, f"runner error {type(ex).__name__}: {ex}")
                results["cells"][name][task["id"]] = c
                print(f"    {c['status']} {c.get('seconds')}s {c['detail'][:120]}", flush=True)
                # checkpoint after every cell so a killed run still leaves data
                pathlib.Path(args.out).write_text(json.dumps(results, indent=2))
                md_path = pathlib.Path(args.out).with_name("RESULTS.md")
                md_path.write_text(render_md(results))
    print(f"wrote {args.out} and RESULTS.md beside it")

if __name__ == "__main__":
    main()
