# REA evidence: Hermes Desktop shell, observed 2026-11-03

Target: NousResearch/hermes-agent, MIT, sparse clone at
~/workspace/hermes-agent-src/hermes-agent/, commit 25b5001,
apps/desktop/ (Electron, React, Tailwind, assistant-ui).

Method: read DESIGN.md, AGENTS.md, src/AGENTS.md, styles.css tokens,
layout-constants.ts, right-sidebar/index.tsx, shell/statusbar-controls.tsx,
and directory listings. No Hermes code, brand mark, copy, or assets were
copied into Styx. This file records observations only; Styx code is
written separately, in its own HTML/CSS/JS.

## Observations

- Flat, not boxed. No card-in-card, no divider borders inside a panel.
  Group with whitespace and a single hairline. Overlays use shadow-nous
  plus a --stroke-nous hairline, not thick framed boxes.
- Tokens, not literals. Light: foreground #17171a, primary #0053fd,
  background seed #f8faff, sidebar seed #f3f7ff, card #ffffff,
  neutral chrome #f3f3f3, neutral sidebar #f3f3f3, neutral card #fcfcfc,
  bubble seed 6% primary mixed with white. Dark: neutral chrome #0d0d0e,
  neutral sidebar #0a0a0b, neutral card #161618. Red #cf2d56 light,
  green #1f8a65 light. Text secondary 74% of base, tertiary 54%,
  quaternary 36%.
- Glass defaults to 29% tint, sidebar only, both light and dark.
  Fade defaults to zero, content column and text stay opaque.
- Chat is the home surface. Transcript and composer stay primary.
- Pages are durable destinations: Chat, Skills, Messaging, Artifacts
  remain in shell chrome.
- Route overlays are short tasks: Settings, Command Center, Cron,
  Profiles, Agents, Starmap render as overlay cards and return to the
  previous route on close.
- Panes are working context: Preview, files, review, terminal remain
  attached to the current task, and their state survives temporary hiding.
- Layout constants: PAGE_INSET_X is clamp(1.25rem, 4vw, 4rem),
  PAGE_MAX_W is 75rem, sidebar dock floor is 640px, a rail costs 237px
  (SIDEBAR_DEFAULT_WIDTH), chat beside it wants about 420px.
- Left rail: sessions sidebar with sections, projects, profile rail,
  connection switcher. Bot Mode: one bot is one profile, canonical chat
  is the session titled exactly "Bot Chat" for that profile, hidden from
  the sessions sidebar, the bot row is the only door.
- Right sidebar pane observed in right-sidebar/index.tsx is a project
  file tree, not a generic preview/terminal tabstrip. Header is 28px
  (h-7), with hover-reveal actions: show/hide ignored, refresh tree,
  collapse all. No project open state offers Open Folder as project.
  File tree, review, and terminal are separate panes in the pane tree,
  each with its own tab, not tabs inside one preview box.
- Review pane: git review with scope Uncommitted, Branch, Last turn,
  stage/unstage, revert, commit, Commit and Push, Create PR, worktrees.
  Styx implements Uncommitted status and diff only.
- Terminal pane: real terminal, multiple terminals in a tab rail,
  persist while hidden, with a new-terminal rail action.
- Statusbar: shared chrome, interactive items 0.6875rem text, tertiary
  text, hover fill, with a right-click show/hide menu. Chat status bar
  carries per-session approval mode, context usage meter with token
  breakdown, cache hit rate, tokens per second.
- Composer: model picker in the composer, task progress above the
  composer, composer history and queue editing, drag-and-drop files.
- Command palette: Cmd+K / Cmd+P, cmdk, with a curated slash palette.
  Palette curation hides terminal-only and messaging-only built-ins,
  never user-activated extensions.
- Buttons: one component, variants default, destructive, secondary,
  outline, ghost, floating, link, text, textStrong, grip. Sizes default,
  xs, sm, lg, inline, micro, icon family, touch 44px. Desktop controls
  are compact 24px.
- Rows: ListRow, flat, flush-left, no per-row indentation, no dividers
  between rows unless genuinely needed, then a single tertiary hairline.
- Panel titlebars: top-edge panels extend into the native titlebar
  band, tab strips inside their own zones, left cluster sidebar,
  settings, layout editor, HUD controls, right flip and right-sidebar
  toggle. Simple mode shows only sidebar, settings, layout editor.
- Chat typography: UI Scale whole-window zoom 100% default, Chat Text
  Size separate 110% default on conversation text and composer only,
  not sidebar, settings, toolbars, media, or pane geometry.
- Motion: quick functional transitions about 100ms on controls,
  respect prefers-reduced-motion, hover paints instantly, return eases,
  no transition-all on hot interactions.
- Keyboard: focused surface wins its keys, one cancel gesture does one
  thing, Esc closes every dismissable overlay/dialog.
- Icons: Tabler default chrome, Codicon compact editor/tool/status.
  BrandMark is the nous-girl mark on a fixed tile, white light,
  #0d1117 dark. Styx must NOT use this mark; Styx keeps its own name
  and a plain text mark.

## Inferences (not observed runtime behavior)

- The Styx v4 shell was different in the ways the user noticed: it used
  liquid glass cards, a left nav that switched side panels, a right
  Preview | Terminal tabstrip, a bottom terminal panel, and center
  Editor/Diff/Welcome tabs. None of those match the Hermes pane model
  above, even though the individual functions existed.
- A faithful Styx shell should therefore be: left 237px rail, center
  chat, right 237px pane rail with Files, Preview, Review, Terminal
  tabs, flat tokens, overlays for Settings/Cron/Profiles/Command
  Center, and center pages for Skills, Artifacts, Messaging.

## Limitations and unknowns

- Static source reading, not a running Hermes Desktop. No Hermes
  desktop screenshot was taken in this pass, because building Hermes
  Desktop needs Node >= 26 and a full npm install at the repo root,
  which was not attempted here to avoid a long, unverified build.
- Exact pixel positions of every Hermes component at runtime, drag
  sash behavior, and window-controls overlay measurements on Windows
  were not measured live. Widths, tokens, and structure above are from
  source constants and docs, not from a live window.
- Hermes has 70 plus CLI subcommands, profiles, gateway, plugins,
  voice, HUD, Quick Entry, messaging gateway, local model install,
  VS Code theme import, and full git commit/push/PR. Those are not
  in Styx and are not claimed here.
