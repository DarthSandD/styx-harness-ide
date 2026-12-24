import os
import unittest


def read_desktop(name):
    root = os.path.join(os.path.dirname(__file__), "..", "..")
    with open(os.path.join(root, "desktop", name),
              encoding="utf-8") as handle:
        return handle.read()


class TestStage60DesktopHistory(unittest.TestCase):
    """Hermes v1.1.0 past-prompt autocomplete on the desktop
    composer: ArrowUp/ArrowDown recall plus prefix ghost,
    mirroring the TUI editor. Client-only wiring asserts in the
    established style of test_desktop_suggest.py."""

    @classmethod
    def setUpClass(cls):
        cls.app = read_desktop("app.js")
        cls.css = read_desktop("style.css")

    def test_history_state_and_cap(self):
        self.assertIn("let promptHistory = [];", self.app)
        self.assertIn("let historyIndex = null;", self.app)
        self.assertIn("let historyDraft = \"\";", self.app)
        self.assertIn("let historyGhost = \"\";", self.app)
        # Cap 100, consecutive duplicates collapsed, multiline
        # entries skipped (single-line composer).
        self.assertIn(
            "if (promptHistory[promptHistory.length - 1] !== entry)",
            self.app)
        self.assertIn("promptHistory = promptHistory.slice(-100);",
                      self.app)
        self.assertIn("entry.includes(\"\\n\")", self.app)

    def test_seeded_from_session_and_appended_on_submit(self):
        self.assertIn("seedPromptHistory(detail.messages);", self.app)
        self.assertIn(
            'if (m && m.role === "user"'
            ' && typeof m.content === "string")', self.app)
        self.assertIn("rememberPrompt(m.content);", self.app)
        # startTask records the submitted prompt.
        start = self.app.index("async function startTask(task) {")
        self.assertIn("rememberPrompt(task);",
                      self.app[start:start + 200])

    def test_arrow_recall_preserves_draft(self):
        self.assertIn(
            'if (e.key === "ArrowUp" || e.key === "ArrowDown") {',
            self.app)
        self.assertIn(
            'if (recallHistory(e.key === "ArrowUp" ? -1 : 1)) {',
            self.app)
        self.assertIn("e.preventDefault();", self.app)
        # Draft stash and restore, caret to end after recall.
        self.assertIn("historyDraft = input.value;", self.app)
        self.assertIn("input.value = historyDraft;", self.app)
        self.assertIn("input.value = promptHistory[historyIndex];",
                      self.app)
        self.assertIn(
            "input.setSelectionRange(input.value.length,"
            " input.value.length);", self.app)
        # Typing ends browsing.
        self.assertIn("historyIndex = null;\n"
                      "  if (e.target.value) clearGhost();",
                      self.app)

    def test_palette_owns_arrows_when_open(self):
        self.assertIn(
            'const palette = document.getElementById('
            '"slash-palette");', self.app)
        self.assertIn(
            'if (palette && !palette.classList.contains("hidden"))'
            " return;", self.app)
        # Slash position never shows the history prefix ghost.
        self.assertIn('!input.value.startsWith("/")', self.app)

    def test_prefix_ghost_and_tab_accept(self):
        self.assertIn("function updateHistoryGhost() {", self.app)
        # Most recent longer entry with the typed prefix wins.
        self.assertIn(
            "for (let i = promptHistory.length - 1; i >= 0; i--)",
            self.app)
        self.assertIn("entry.startsWith(input.value)", self.app)
        self.assertIn("entry.length > input.value.length", self.app)
        # Dim suffix only: typed prefix is an invisible spacer.
        self.assertIn('typed.className = "ghost-prefix";', self.app)
        self.assertIn("historyGhost.slice(input.value.length)",
                      self.app)
        self.assertIn("#task-ghost .ghost-prefix", self.css)
        self.assertIn("visibility: hidden", self.css)
        # Tab accepts the full prompt without submitting, Escape
        # dismisses; the empty-composer next-prompt branches stay.
        self.assertIn('if (e.key === "Tab" && historyGhost) {',
                      self.app)
        self.assertIn("input.value = historyGhost;", self.app)
        self.assertIn('if (e.key === "Escape" && historyGhost) {',
                      self.app)
        self.assertIn('if (e.key === "Tab" && ghostSuggestion) {',
                      self.app)
        self.assertIn(
            'if (e.key === "Escape" && ghostSuggestion) {', self.app)
        # History ghost is non-empty-composer only, so the two
        # ghosts cannot fight over #task-ghost.
        self.assertIn("if (!input || !ghost || ghostSuggestion)",
                      self.app)
        self.assertIn("updateHistoryGhost();", self.app)

    def test_image_chip_cannot_crush_input(self):
        self.assertIn(".image-chip{display:inline-flex;", self.css)
        self.assertIn("max-width:180px", self.css)
        self.assertIn(".image-chip .chip-name{overflow:hidden;"
                      "text-overflow:ellipsis;white-space:nowrap}",
                      self.css)
        self.assertIn("#image-chips{display:flex;min-width:0;",
                      self.css)
        self.assertIn('chipName.className = "chip-name";', self.app)
        self.assertIn("chip.title = img.name;", self.app)


if __name__ == "__main__":
    unittest.main()
