# Muse wrapper stack, mapped to Styx

Darren's bar (13 Dec 2026): the harness and its wrappers carry the
full wrapper stack Muse has, at the same smoothness. This file is
the honest map: every Muse surface, its Styx equivalent, and its
status. Concepts only; no proprietary code, prompts, or services.
Hosted Meta services are not replicated; the open equivalent is
named instead.

Status key: done = works and tested, partial = works with a named
limit, planned = designed, not built, n/a = hosted service with an
open equivalent.

## Tool calling core

| Muse | Styx | Status |
| --- | --- | --- |
| Native tool calling, parallel batches | Native loop, parallel read batches, repeat guard | done |
| Deferred tool namespaces, tool_search | MCP schemas load via tool_search; native tools always advertised | partial |
| Exact approval cards | Exact approvals with diffs, per-origin browser, per-hash evaluate/artifact/connector; auto mode classifier-reviews low/medium approvals, high risk and force-approval actions still ask | done |
| Options widget (tappable choices) | ask_user with options; numbered choice in CLI/REPL | done |
| Todo checklist | todo tool, persisted per session | done |
| Subagents, coordinator, resume | delegate with worktrees, permission intersection, background | done |
| Background work, handoffs | background tasks, cron, gateway delivery | done |
| Compaction, context management | context engine, compaction, /context | done |
| Memory search and save | bounded memory, inbox-gated learning, session_search | done |
| Skills catalog and routing | skill tool, curator, proposals | done |
| Slash commands | REPL slash palette | done |
| Health check / doctor | `styx doctor [--json]`, read-only checks with fix hints, no secret values | done |

## Computer and browser use

| Muse | Styx | Status |
| --- | --- | --- |
| Real browser: navigate, snapshot refs, click, type, screenshot, console, tabs | browser tool over CDP, stdlib only | done |
| Browser sign-in with saved logins | persistent profile plus encrypted credential vault (`styx vault`), approval-gated fill_credential, secret never in card/log/result | done |
| Long-running processes | process tool: start, poll, write, kill | done |
| Shell, files, search | bash, read, edit, write, glob, grep with checkpoints | done |
| Desktop app control | browser only; no OS-level mouse/keyboard outside the browser | planned |
| Paired phone/device commands | SSH terminal backend; no paired-device protocol | partial |

## Product surfaces

| Muse | Styx | Status |
| --- | --- | --- |
| Goals tab | goal tool + `styx goal` CLI + desktop /api/stack | done |
| Tracked items | goal kind=tracked with activity log | done |
| Spaces and artifacts | artifact tool: HTML/Markdown in .styx/artifacts, browser-verifiable | done |
| Inline widgets (HTML, list, map, agenda) | artifacts render in browser; no inline chat widget renderer in CLI | partial |
| Feed (editorial posts) | cron briefings to gateway/file; no hosted feed | n/a |
| Ideas tab | learning inbox and journey; no idea cards | partial |
| Notifications | notify queue, desktop /api/stack, gateway delivery | done |
| Scheduled work and watches | cron jobs, hooks | done |
| Side chats, group chats | sessions, profiles, Telegram + Discord + Slack + Email + Signal + WhatsApp gateways | partial |
| Voice notes and live voice | speak/transcribe tools via operator-configured TTS/STT commands, honest unconfigured error; no live voice | partial |
| Avatar and identity | STYX.md, MEMORY.md, USER.md hierarchy; no avatar image | partial |
| Reactions | none; terminal has no reaction surface | n/a |

## Connectors and external services

| Muse | Styx | Status |
| --- | --- | --- |
| Connector catalog (Gmail, Calendar, Drive, GitHub, ...) | connector manifests in ~/.styx/connectors, env secrets, exact approval; MCP servers for the rest | done (framework) |
| OAuth connect flows | operator supplies tokens via environment; no bundled OAuth | partial |
| Web search and fetch | web_search, web_fetch with SSRF guard | done |
| Deep research agent | delegate a research subagent with web and browser tools | done |
| Media generation (image, video, audio) | no bundled generator; connector or MCP route | planned |
| Maps and places | browser or connector route | partial |
| Phone calls to businesses | not replicated; gateway messaging is the equivalent | n/a |
| Wallet and payments | not replicated by design; purchases stay human | n/a |
| File hosting and share links | artifacts are local files; share via git or gateway | partial |

## Wrappers

| Wrapper | Status |
| --- | --- |
| npm CLI (`styx-harness`, Node wrapper, bundled Python) | done, unpublished |
| Electron desktop IDE (bundled Electron doubles as the browser) | done, installer not built |
| DarrenCode phone extension | dashboard exists; harness runtime not bundled in APK |
| Gateway (Telegram) | done |
| Gateway (Discord) | done, REST polling of configured channels (no gateway websocket; Message Content intent required) |
| Gateway (Slack) | done, REST polling of configured channels via conversations.history (no Socket Mode/Events API; thread replies not polled) |
| Gateway (Email) | done, IMAP UID polling of one mailbox + SMTP replies (no IDLE; sender-address identity, DMARC-fail and auto-submitted mail dropped) |
| Gateway (Signal) | done, polls a local signal-cli-rest-api instance (operator runs/registers signal-cli; no websocket, text only) |
| Gateway (WhatsApp) | done, official Cloud API: Graph send, signed webhook receive behind operator's public HTTPS URL; free-form text only inside Meta's 24-hour window, templates not implemented, personal numbers cannot be driven |
| ACP server (`styx acp`, editor integration for Zed/VS Code/JetBrains ACP clients) | partial, initialize/session/prompt/cancel + client-bridged exact approvals over stdio JSON-RPC; no loadSession, text prompts only, client mcpServers not wired, no conversation carry-over between prompts, no live-editor claim |

## Next stack work, in order

1. Inline widget rendering in the desktop chat (HTML, list,
   agenda) reusing the artifact store.
2. OS-level computer use beyond the browser, per-platform,
   approval-gated per app.
3. Media generation connector pack.
4. Live voice and bundled voice providers.
