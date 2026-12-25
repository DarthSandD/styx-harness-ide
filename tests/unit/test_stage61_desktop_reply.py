import json
import os
import shutil
import subprocess
import tempfile
import unittest


def read_desktop(name):
    root = os.path.join(os.path.dirname(__file__), "..", "..")
    with open(os.path.join(root, "desktop", name),
              encoding="utf-8") as handle:
        return handle.read()


class TestStage61DesktopReply(unittest.TestCase):
    """Hermes v1.1.0 desktop reply-to-message: Reply on a row
    (or a selected excerpt in it) quotes a bounded snippet
    above the composer, the agent sees the quote in the sent
    task text, and the sent quote jumps back to the original.
    Client-only wiring asserts in the established style of
    test_stage60_desktop_history.py, plus the pure quote helpers
    executed under node so bounding/formatting are proven, not
    just present."""

    @classmethod
    def setUpClass(cls):
        cls.app = read_desktop("app.js")
        cls.css = read_desktop("style.css")
        cls.html = read_desktop("index.html")

    def test_reply_state_and_chip_markup(self):
        self.assertIn("let replyTarget = null;", self.app)
        self.assertIn("const REPLY_SNIPPET_MAX = 140;", self.app)
        self.assertIn(
            '<div id="reply-bar" class="hidden" role="status">',
            self.html)
        self.assertIn('<span id="reply-who"></span>', self.html)
        self.assertIn('<span id="reply-snippet"></span>', self.html)
        self.assertIn(
            '<button id="reply-clear" aria-label="Cancel reply">',
            self.html)
        # The bar sits above the composer, not inside it.
        self.assertLess(self.html.index('id="reply-bar"'),
                        self.html.index('id="composer-bar"'))
        self.assertIn('bar.classList.toggle("hidden", !replyTarget);',
                      self.app)
        self.assertIn("snippet.title = replyTarget.snippet;",
                      self.app)

    def test_affordance_on_message_rows_only(self):
        self.assertIn('button.className = "reply-btn";', self.app)
        self.assertIn('button.textContent = "Reply";', self.app)
        self.assertIn('"Reply to " + (who === "You" ? "your" : who)'
                      ' + " message"', self.app)
        # Exactly three call sites: replayed rows, the live
        # assistant prose row, the live user bubble. Tool,
        # peer, done, and system rows get no Reply.
        self.assertEqual(self.app.count("addReplyButton("), 4)
        self.assertIn("addReplyButton(row, who.textContent,"
                      " () => text);", self.app)
        self.assertIn('addReplyButton(row, "Styx",', self.app)
        self.assertIn('addReplyButton(div, "You", () => summary);',
                      self.app)
        # Hover or keyboard focus reveals it; it stays in the
        # tab order (opacity, never display:none).
        self.assertIn(".event .reply-btn { opacity:0;", self.css)
        self.assertIn(".event:hover .reply-btn,"
                      " .event:focus-within .reply-btn,", self.css)
        self.assertIn(".event .reply-btn:focus-visible"
                      " { opacity:1; }", self.css)

    def test_selected_excerpt_wins_over_whole_message(self):
        self.assertIn("function selectedExcerptIn(row) {", self.app)
        self.assertIn("if (!row.contains(selection.anchorNode)",
                      self.app)
        self.assertIn("|| !row.contains(selection.focusNode))",
                      self.app)
        # Mousedown captures before the click collapses it.
        self.assertIn('button.addEventListener("mousedown", (e) => {',
                      self.app)
        self.assertIn("excerpt = selectedExcerptIn(row);", self.app)
        self.assertIn("if (excerpt) e.preventDefault();", self.app)
        self.assertIn("setReplyTarget(who, picked || getText(), row);",
                      self.app)
        # Setting a reply focuses the composer.
        start = self.app.index("function setReplyTarget(")
        self.assertIn("if (input) input.focus();",
                      self.app[start:start + 600])

    def test_cancel_by_button_and_escape(self):
        self.assertIn('on("reply-clear", "click", () => {', self.app)
        self.assertIn('if (e.key === "Escape" && replyTarget) {',
                      self.app)
        self.assertIn("function clearReply() {", self.app)

    def test_send_quotes_clears_and_restores(self):
        # Only a real composer send inherits the quote: the demo
        # task and slash commands never do.
        self.assertIn("const reply = replyTarget && input.value === task",
                      self.app)
        self.assertIn('&& task.trim()'
                      ' && !task.trimStart().startsWith("/")',
                      self.app)
        self.assertIn("? formatReplyMessage(reply.snippet, task)"
                      " : task;", self.app)
        self.assertIn("body: JSON.stringify({task: sentTask,",
                      self.app)
        # Cleared after a successful send, unless a newer reply
        # was picked while the send was in flight.
        self.assertIn("if (reply && replyTarget === reply)"
                      " clearReply();", self.app)
        # Failure restores the raw typed text and the reply.
        self.assertIn("if (!input.value) input.value = task;",
                      self.app)
        self.assertIn("if (reply && !replyTarget) {", self.app)
        self.assertIn("replyTarget = reply;\n"
                      "      renderReplyChip();", self.app)
        # History remembers the raw text, not the quote.
        start = self.app.index("async function startTask(task) {")
        self.assertIn("rememberPrompt(task);",
                      self.app[start:start + 200])

    def test_session_switch_clears_pending_reply(self):
        new_chat = self.app.index('on("new-chat", "click"')
        self.assertIn("clearReply();\n  replySources.length = 0;",
                      self.app[new_chat:new_chat + 200])
        render = self.app.index("function renderSession(detail) {")
        self.assertIn("clearReply();\n  replySources.length = 0;",
                      self.app[render:render + 200])

    def test_sent_quote_jumps_back_best_effort(self):
        self.assertIn("function appendMessageText(row, text,"
                      " sourceRow) {", self.app)
        self.assertIn('quoted.setAttribute("aria-label",'
                      ' "Jump to quoted message");', self.app)
        self.assertIn('row.scrollIntoView({behavior: "smooth",'
                      ' block: "center"});', self.app)
        self.assertIn('row.classList.add("reply-highlight");',
                      self.app)
        self.assertIn(".event.reply-highlight {", self.css)
        # Live source registry, capped, connected rows only.
        self.assertIn("replySources.push({snippet, row: sourceRow});",
                      self.app)
        self.assertIn("if (replySources.length > 50)"
                      " replySources.shift();", self.app)
        self.assertIn("&& replySources[i].row.isConnected)",
                      self.app)
        # Replayed sessions match the snippet against rendered
        # rows; an unmatched quote is plain text, not a button.
        self.assertIn("renderedRows[i].flat.includes(needle)",
                      self.app)
        self.assertIn('document.createElement(source ? "button"'
                      ' : "span")', self.app)

    def test_chip_cannot_crush_composer(self):
        self.assertIn("#reply-bar { display:flex;", self.css)
        self.assertIn("#reply-bar.hidden { display:none; }",
                      self.css)
        self.assertIn("#reply-snippet { flex:1; min-width:0;"
                      " overflow:hidden;", self.css)
        self.assertIn("text-overflow:ellipsis;"
                      " white-space:nowrap; }", self.css)
        self.assertIn("#reply-clear { flex-shrink:0;", self.css)
        # Existing palette only.
        self.assertIn("border-left:4px solid var(--accent);",
                      self.css)
        self.assertIn("background:var(--bubble);", self.css)

    @unittest.skipUnless(shutil.which("node"),
                         "node not available")
    def test_quote_helpers_execute(self):
        start = self.app.index("const REPLY_SNIPPET_MAX")
        end = self.app.index("function renderReplyChip()")
        helpers = self.app[start:end]
        script = helpers + """
const long = "word ".repeat(60);
const out = {
  flat: replySnippet("  hello\\n\\n  world \\t again "),
  empty: replySnippet(" \\n "),
  bounded: replySnippet(long),
  formatted: formatReplyMessage("quoted bit", "my reply"),
  roundtrip: splitReplyQuote(
    formatReplyMessage("quoted bit", "my reply")),
  plain: splitReplyQuote("just a message"),
  noBlank: splitReplyQuote("> quoted only"),
};
console.log(JSON.stringify(out));
"""
        with tempfile.NamedTemporaryFile(
                "w", suffix=".js", delete=False,
                encoding="utf-8") as handle:
            handle.write(script)
            path = handle.name
        try:
            result = subprocess.run(
                ["node", path], capture_output=True, text=True,
                encoding="utf-8", timeout=30)
        finally:
            os.unlink(path)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertEqual(out["flat"], "hello world again")
        self.assertEqual(out["empty"], "")
        self.assertLessEqual(len(out["bounded"]), 140)
        self.assertTrue(out["bounded"].endswith("\u2026"))
        self.assertNotIn("\n", out["bounded"])
        self.assertEqual(out["formatted"],
                         "> quoted bit\n\nmy reply")
        self.assertEqual(out["roundtrip"],
                         {"snippet": "quoted bit",
                          "rest": "my reply"})
        self.assertIsNone(out["plain"])
        self.assertIsNone(out["noBlank"])


if __name__ == "__main__":
    unittest.main()
