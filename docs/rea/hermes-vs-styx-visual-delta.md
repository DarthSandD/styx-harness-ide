# Visual delta: real Hermes screenshot vs Styx v5, 2026-11-03

Real reference, read with my own eyes:
apps/desktop/pr-assets/session-source-folders.png, a real Hermes
Desktop home view.

Hermes home, observed:
- Near-white background, very faint background image, lots of white space.
- Left sidebar, narrow, plain: traffic lights, two small icon buttons,
  then plain rows New session, Skills & Tools, Messaging, Artifacts,
  each with a small icon and plain text, no boxes, no active blue fill.
- Search sessions is a borderless field with a magnifier, not a boxed input.
- Section labels PINNED and SESSIONS with a count, small, blue,
  uppercase, tracked.
- Session rows: a small dot plus a truncated title, grouped by source
  with a source icon and a count, no IDs, no full prompt text.
- Bottom left: small profile squares with letters, plus a plus button.
- Center: a very large blue display hero, centered, with a short
  gray subtitle below it. No form, no selects, no headings stack.
- Composer: a single thin bordered bar at the bottom center, with a
  plus on the left, a placeholder prompt, a mic icon, and a black
  circular send button on the right. Not a textarea plus a row of
  buttons, not a model select above it.
- Statusbar: very thin, tiny muted text. Left: gateway and counts.
  Right: model name and version. No workspace path, no Idle/mock/
  Runtime badges in the titlebar.
- Top right: small icons only, no text badges. Right rail is not
  visible on home; panes appear only when opened.

Styx v5, observed in evidence/gui-*.png:
- Titlebar cluttered with Sidebar/Settings/Panes text buttons, a
  full workspace path in the center, and Command center, Idle, mock,
  Runtime text badges on the right.
- Left sidebar boxed: a Sessions | Bots tabstrip, a boxed search
  input, a Refresh button, a Projects section with paragraphs and
  boxed buttons, a Pages section with an active blue fill, and an
  Overlays section. Heavy, form-like, not plain rows.
- Center: a Provider select and a Permission select stacked at the
  top, a big black Styx heading, paragraphs, a Run demo button, an
  event JSON wall, a task textarea, and a composer row with a model
  select plus Send, Stop, and New chat buttons.
- Right rail always visible, with a boxed Files/Preview/Review/
  Terminal tabstrip, pane headers, and boxed buttons.
- Session rows showed an ID plus status, and in v5b a short ID plus
  status, not a dot plus a truncated title.
- Transcript events showed a JSON details block by default in the
  flow, not compact rows.

Fixes for v6, from this delta:
- Home hero: large blue display type, centered, Styx name only,
  own subtitle wording, no Hermes hero text, no Hermes background
  image, no Hermes brand mark.
- Left sidebar: plain rows only, borderless search, section labels
  PINNED and SESSIONS with a real count, session rows as dot plus
  truncated title, profile squares at the bottom, no Projects or
  Overlays sections in the sidebar. Workspace open/create move to
  the Settings overlay and to a plain text link under Sessions.
- Composer: one single-line bar at the bottom center, plus button
  for New chat, an input with a plain placeholder, and a black
  circular Send button. Model picker moves to the statusbar as a
  small borderless select. Permission mode moves to Settings.
- Statusbar: thin, tiny, muted, left runtime state, right model
  select and version, no full workspace path.
- Right rail: hidden on home, shown only when a file, preview,
  review, or terminal pane is opened.
- Transcript: compact rows only, JSON details stay collapsed
  behind a Details element, never as the main flow.

Deliberately not copied:
- The Hermes hero text, the Hermes subtitle wording, the faint
  background girl image, the Hermes brand mark, and Hermes UI copy
  verbatim. Styx uses its own name and its own subtitle wording,
  in the same layout and typography shape.
- The mic button: Styx has no voice input, so no mic is shown and
  none is faked. Voice remains a listed gap.
