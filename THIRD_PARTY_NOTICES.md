# Third-party notices

Styx Harness IDE code in this repository is original work by Darren
Labs and is licensed under the MIT License. See LICENSE.

## Concepts studied, no code copied

Stage 0 was designed after studying the public behavior and
architecture concepts of other agent harnesses. No third-party code,
prompts, branding, or assets were copied into Stage 0. The projects
studied, with their licenses as understood at the time of the study:

- Claude Code: proprietary. Concepts only. No code or prompts copied.
- Hermes: MIT.
- OpenHands: MIT.
- OpenCode: MIT.
- Aider: Apache-2.0.
- Codex: Apache-2.0.
- Cline: Apache-2.0.
- Goose: Apache-2.0.
- Gemini CLI: Apache-2.0.

Studying a concept, such as a native tool-calling loop, exact
approval cards, or an append-only event log, does not make the Styx
implementation a copy of any of those projects. The Styx loop,
tools, event store, providers, prompts, and policy code were written
for this repository.

## Desktop dependencies

The Electron desktop shell uses third-party packages recorded in
desktop/package.json and desktop/package-lock.json. Those packages
remain under their own licenses, as stated in their package metadata
and license files inside node_modules when installed. They are not
relicensed by this repository, and this notice does not replace
their license texts.
