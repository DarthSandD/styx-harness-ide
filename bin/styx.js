#!/usr/bin/env node
"use strict";
// Styx npm wrapper: finds Python >= 3.10 and spawns the bundled
// stdlib-only Python core. Stdio is inherited, signals are forwarded,
// and the child exit code (or terminating signal) is reproduced.
const { spawn, spawnSync } = require("child_process");
const path = require("path");

const MIN = [3, 10];

function candidates(env, platform) {
  if (env.STYX_PYTHON) return [{ cmd: env.STYX_PYTHON, prefix: [] }];
  if (platform === "win32") {
    return [
      { cmd: "py", prefix: ["-3"] },
      { cmd: "python", prefix: [] },
      { cmd: "python3", prefix: [] },
    ];
  }
  return [
    { cmd: "python3", prefix: [] },
    { cmd: "python", prefix: [] },
  ];
}

function parseVersion(text) {
  const m = /Python\s+(\d+)\.(\d+)(?:\.(\d+))?/.exec(text || "");
  if (!m) return null;
  return [Number(m[1]), Number(m[2]), Number(m[3] || 0)];
}

function versionOk(v) {
  return v && (v[0] > MIN[0] || (v[0] === MIN[0] && v[1] >= MIN[1]));
}

function needsShell(cmd, platform) {
  return (platform || process.platform) === "win32" &&
    /\.(cmd|bat)$/i.test(cmd || "");
}

function probe(candidate, runner) {
  const run = runner || spawnSync;
  const res = run(candidate.cmd, candidate.prefix.concat(["--version"]), {
    encoding: "utf8",
    timeout: 10000,
    shell: needsShell(candidate.cmd),
  });
  if (!res || res.error || res.status !== 0) return null;
  return parseVersion(String(res.stdout || "") + String(res.stderr || ""));
}

function findPython(env, platform, runner) {
  const tried = [];
  for (const candidate of candidates(env || process.env, platform || process.platform)) {
    const version = probe(candidate, runner);
    tried.push({ candidate, version });
    if (versionOk(version)) return { candidate, version, tried };
  }
  return { candidate: null, version: null, tried };
}

function missingMessage(tried, platform) {
  const lines = [
    "styx: Python >= 3.10 is required but was not found.",
    "Styx ships a stdlib-only Python core and needs a system Python.",
  ];
  for (const t of tried) {
    const name = [t.candidate.cmd].concat(t.candidate.prefix).join(" ");
    lines.push("  tried " + name + ": " +
      (t.version ? "Python " + t.version.join(".") + " (too old)" : "not found"));
  }
  if ((platform || process.platform) === "win32") {
    lines.push("Install Python 3.10+ from python.org (the py launcher is used when present),");
  } else {
    lines.push("Install Python 3.10+ with your package manager,");
  }
  lines.push("or point STYX_PYTHON at a suitable interpreter, then retry.");
  return lines.join("\n") + "\n";
}

function main(argv) {
  const found = findPython(process.env, process.platform);
  if (!found.candidate) {
    process.stderr.write(missingMessage(found.tried, process.platform));
    return 127;
  }
  const root = path.join(__dirname, "..");
  const src = path.join(root, "src");
  const env = Object.assign({}, process.env, {
    PYTHONPATH: src + (process.env.PYTHONPATH ? path.delimiter + process.env.PYTHONPATH : ""),
    PYTHONDONTWRITEBYTECODE: process.env.PYTHONDONTWRITEBYTECODE || "1",
  });
  const args = found.candidate.prefix.concat(["-m", "styx_harness.cli"], argv);
  const child = spawn(found.candidate.cmd, args, {
    env, stdio: "inherit", shell: needsShell(found.candidate.cmd),
  });
  const signals = ["SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT"];
  const handlers = {};
  for (const sig of signals) {
    handlers[sig] = () => { try { child.kill(sig); } catch (e) { /* gone */ } };
    process.on(sig, handlers[sig]);
  }
  child.on("error", (err) => {
    process.stderr.write("styx: failed to start Python core: " + err.message + "\n");
    process.exit(127);
  });
  child.on("exit", (code, signal) => {
    for (const sig of signals) process.removeListener(sig, handlers[sig]);
    if (signal) {
      // Re-raise so callers see the same terminating signal.
      process.kill(process.pid, signal);
      process.exit(128 + (signal === "SIGINT" ? 2 : signal === "SIGTERM" ? 15 : 1));
    }
    process.exit(code === null ? 1 : code);
  });
}

if (require.main === module) {
  const code = main(process.argv.slice(2));
  if (code !== null && code !== undefined) process.exit(code);
}

module.exports = { candidates, parseVersion, versionOk, probe, findPython, missingMessage, MIN };
