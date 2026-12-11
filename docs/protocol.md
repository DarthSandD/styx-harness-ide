# Styx desktop/runtime protocol, version 1

Transport: HTTP on localhost only, default 127.0.0.1:18766.
The frontend polls GET /api/events?since=<last id>. Events are
typed, versioned, and monotonic by id. The frontend never infers
task state from raw terminal text.

## Event shape

```json
{
  "version": 1,
  "id": 12,
  "timestamp": "2026-11-02T14:00:00+00:00",
  "type": "command.completed",
  "session_id": "abc123",
  "task_id": "",
  "payload": {"command": "ls -1", "exit_code": 0},
  "redacted": true
}
```

## Event types

runtime.ready, runtime.unavailable, runtime.error,
workspace.opened, workspace.closed, workspace.changed,
session.started, session.updated, session.completed, session.failed,
session.cancelled,
agent.action_summary, agent.message, agent.waiting, agent.error,
tool.proposed, tool.started, tool.output, tool.completed, tool.failed,
approval.requested, approval.resolved,
command.started, command.output, command.completed, command.failed,
file.created, file.updated, file.deleted, file.renamed, file.changed,
test.started, test.completed,
memory.created, memory.deleted,
task.started, task.updated, task.completed, task.failed, task.cancelled

In v1, the server emits a subset of these types from real runtime
records: runtime.ready, workspace.opened, task.started, session.started,
command.completed, command.failed, agent.action_summary, agent.message,
agent.error, approval.requested, approval.resolved, task.completed,
task.failed, task.cancelled, session.completed, file.created,
file.updated, file.deleted, file.renamed, memory.created,
memory.deleted. The remaining types are defined for future runtime
events and are not emitted in v1.

## Approval flow

1. Runtime policy returns approval required for an exact command,
   directory, and risk level.
2. Server emits approval.requested with approval_id, command, cwd,
   risk, and reasons, and blocks the agent thread on a queue.
3. Frontend shows a modal with the exact command, directory, risk,
   and reasons, and posts decision approve, reject, or cancel to
   /api/approvals/<id>.
4. Server emits approval.resolved, and the agent thread resumes.
   Approve executes exactly once, reject does not execute, cancel
   cancels the task. A changed command gets a new approval_id.

## Cancellation

POST /api/task/cancel sets runtime.cancelled and puts cancel into
every pending approval queue. The runtime loop checks the flag at
the top of each iteration and finishes with cancelled by user.
A cancelled task is never reported as finished.

## Error recovery

Runtime startup failure: the Electron window loads a runtime
unavailable page. Runtime crash during a task: the task thread
records task.failed with a redacted error. Corrupt session files:
the server returns a 500 error for that session, not a crash.
Reconnection: the frontend polls events and status, and can reload
the workspace, sessions, and audit log without restarting the server.

## Security notes

- The renderer has no Node access, no shell access, and no direct
  file access. It only calls this HTTP API.
- Every API path, command, and file operation is re-validated by
  the workspace manager and policy engine on the server.
- Secrets are never returned by the API. Provider test returns
  model ids only, never a key.
- Audit and session output are redacted with the same patterns as
  the CLI harness.
