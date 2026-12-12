# Security

Styx is secure by default for ordinary workspace tasks, and
it is not a perfect sandbox. Read this file before running it on a
machine you care about, and before giving it a task that touches
anything outside a throwaway workspace.

## Desktop renderer risks

The Electron renderer is sandboxed, with context isolation, no
Node access, and no shell access. It only calls the localhost HTTP
API. That API requires a per-launch auth token: the Electron main
process generates it, passes it to the Python server through the
environment, and hands it to the renderer in the page query. The
token is never written to disk. A compromised renderer still
cannot run a command directly, because every API path, command,
and file operation is re-validated by the runtime server with the
workspace manager and policy engine, and exact approvals still
gate mutating agent actions. The runtime server listens on
127.0.0.1 only, never on a public interface. Provider keys come
from the environment only; the desktop settings API refuses to
store key, token, or secret fields. First run is local-only: the
default provider is the offline mock. The user terminal is
separate from agent execution: agent commands never go through
the user terminal as keystrokes, and user terminal input is not
treated as an agent action.

## Threat model

Assumed threats:

- A model, prompt, or task text tries to get a destructive, privileged,
  or out-of-scope command executed.
- A command tries to escape the workspace through a path, a symlink,
  a redirection, a pipe, a subshell, or a chain.
- A command output contains a secret, and that secret would otherwise
  land in a log, a session file, or a terminal transcript.
- A user approves one command, and a later, different command tries to
  reuse that approval.
- An agent loops forever, or retries a failing command forever.

Not in the threat model for v1:

- A human with direct shell access to the same machine, who can bypass
  the harness entirely.
- Kernel, container, or operating system isolation. Styx does not
  provide it.
- A malicious model provider that returns harmful actions: the policy
  engine still applies, but the model itself is not trusted.

## Trust boundaries

- Trusted: the human running the CLI, the workspace directory they
  chose, and the config they wrote.
- Untrusted: model output, task text from another source, command
  output, files inside the workspace, and any downloaded script.
- The runtime trusts nothing from the model until it validates the
  action schema, classifies the command, and passes the policy check.

## Workspace restrictions

- Default-deny outside the workspace. Every path is resolved to a real
  path, including symlinks, before comparison.
- `cd` outside the workspace is rejected, and the session working
  directory does not move.
- Absolute paths outside the workspace make a command high risk and
  rejected by the policy engine, even before approval.
- The workspace root is created if it does not exist, inside the path
  the user gave. Styx never creates a workspace outside that path.

## Approval semantics

- An approval is bound to one exact command string, one working
  directory, and one risk level, by SHA-256.
- A changed command, even by one character, needs a new approval.
- Medium and high risk need explicit approval by default. Low risk is
  auto-approved by default, and that default can be turned off.
- Interactive approval shows a dry-run view: command, directory, and
  risk reasons, before asking for yes.
- Prohibited commands are never approved, even if a user tries to
  pre-approve them. Examples: `rm -rf /`, `rm -rf ~`, filesystem
  format, raw device writes, and fork bombs.
- Approval does not mean safety. It means a human accepted that exact
  command in that exact directory, after seeing the risk reasons.

## Secret handling

- Keys come from the environment only, never from a checked-in file.
  `.env.example` holds no real key.
- Audit and session output pass through redaction for common secret
  formats: `sk-` keys, AWS access keys, GitHub tokens, Bearer tokens,
  and `password=`, `token=`, `api_key=`, `secret=` assignments.
- Memory refuses text that looks like a credential, instead of
  storing it and redacting it later.
- Redaction is pattern based, not complete. A secret in an unusual
  format, split across lines, or encoded can still leak. Do not run
  commands that print secrets, and do not paste secrets into tasks.

## Logging risks

- Audit logs and session files contain command text and outputs.
  Treat them as sensitive, even with redaction, and do not publish
  them without review.
- Logs are append-only JSON lines in `data/audit.jsonl` by default.
  There is no log rotation in v1, so long runs can grow the file.

## Shell execution risks

- Commands run through `sh -c` inside the workspace. That is a real
  shell, with pipes, redirections, and substitution, which is why the
  classifier inspects the full command string, not just the first word.
- Classification is text based. Obfuscation, encoding, aliases, and
  multi-step tricks can evade a text classifier. The policy engine
  reduces risk, it does not eliminate it.
- Timeouts kill the shell command, but a command that spawns a
  detached background process may outlive the timeout. Do not run
  untrusted background services through the harness.
- Network transfer is high risk by default, and blocked from
  auto-approval unless `STYX_ALLOW_NETWORK` is set, in which case it
  is still medium, never low.

## Known limitations

- No container, VM, or user isolation in v1.
- No resource limits beyond timeout and output size.
- No full shell parsing: classification is regex based, not a shell
  AST, so exotic quoting can hide intent.
- No session resume in v1, although sessions are saved and can be
  inspected.
- No guarantee that a model will return safe or correct actions.
  Policy and approval are the controls, not model trust.

## Responsible reporting

If you find a bypass, a secret leak, or a policy hole, do not use it
to damage data. Report it to the project owner with the exact command
that bypassed the check, the workspace layout, and the Styx version,
and keep the reproduction inside a throwaway workspace.
