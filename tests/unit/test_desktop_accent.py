"""Stage 50: custom accent colour with live preview (desktop).

Hermes Agent v1.0.8 previews custom accent colours and tints the
desktop backgrounds with the accent. Styx: Settings carries a colour
picker plus hex field, preview applies live (accent, focus, derived
bubble/hover/active/selection tints, background tint), Save persists
a strict #rrggbb (or "" for the theme default), and closing without
saving reverts. Arbitrary CSS must never reach the custom property,
whether posted to /api/settings or hand-written into settings.json.
"""
import json
import os
import tempfile
import unittest

from styx_harness.desktop.state import AppState, normalize_accent_color

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as handle:
        return handle.read()


class NormalizeAccentTests(unittest.TestCase):
    def test_empty_means_theme_default(self):
        self.assertEqual(normalize_accent_color(""), "")

    def test_hex_is_lowercased_and_trimmed(self):
        self.assertEqual(normalize_accent_color(" #A78BFA "), "#a78bfa")
        self.assertEqual(normalize_accent_color("#0053fd"), "#0053fd")

    def test_non_hex_is_rejected(self):
        for bad in ("red", "#fff", "#12345g", "#1234567", "rgb(1,2,3)",
                    "url(x)", "#123456; } body { display:none", None,
                    0x123456, ["#123456"], {"c": "#123456"}):
            self.assertIsNone(normalize_accent_color(bad), bad)


class AccentSettingsTests(unittest.TestCase):
    def make_state(self, saved=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        workspace = os.path.join(tmp.name, "ws")
        data = os.path.join(tmp.name, "data")
        os.makedirs(workspace)
        os.makedirs(data)
        if saved is not None:
            with open(os.path.join(data, "settings.json"), "w",
                      encoding="utf-8") as handle:
                json.dump(saved, handle)
        return AppState(workspace, data), data

    def test_default_is_theme_default(self):
        state, _ = self.make_state()
        self.assertEqual(state.settings["accent_color"], "")

    def test_save_round_trip_and_reset(self):
        state, data = self.make_state()
        saved = state.save_settings({"accent_color": "#0E7C9C"})
        self.assertEqual(saved["accent_color"], "#0e7c9c")
        with open(os.path.join(data, "settings.json"),
                  encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["accent_color"], "#0e7c9c")
        saved = state.save_settings({"accent_color": ""})
        self.assertEqual(saved["accent_color"], "")

    def test_invalid_save_keeps_previous_value(self):
        state, _ = self.make_state({"accent_color": "#123abc"})
        for bad in ("red", "#12345", "expression(alert(1))", None, 42):
            saved = state.save_settings({"accent_color": bad})
            self.assertEqual(saved["accent_color"], "#123abc", bad)

    def test_hand_edited_settings_file_is_sanitised_on_load(self):
        state, _ = self.make_state(
            {"accent_color": "#fff; background:url(evil)"})
        self.assertEqual(state.settings["accent_color"], "")
        state, _ = self.make_state({"accent_color": "#ABCDEF"})
        self.assertEqual(state.settings["accent_color"], "#abcdef")


class AccentUiWiringTests(unittest.TestCase):
    def test_settings_controls_exist(self):
        html = read("desktop", "index.html")
        self.assertIn('id="accent-input"', html)
        self.assertIn('type="color"', html)
        self.assertIn('id="accent-hex"', html)
        self.assertIn('id="accent-reset"', html)
        self.assertIn("Preview applies live", html)

    def test_preview_save_and_revert_are_wired(self):
        app = read("desktop", "app.js")
        # Live preview from both controls, reset to theme default.
        self.assertIn('on("accent-input", "input"', app)
        self.assertIn('on("accent-hex", "input"', app)
        self.assertIn('on("accent-reset", "click"', app)
        self.assertIn('setProperty("--accent"', app)
        self.assertIn('setProperty("--focus"', app)
        # Persisted only on save, from the server's normalised value.
        self.assertIn("accent_color: accentText.toLowerCase()", app)
        # Stage 55: save re-syncs every control (accent included)
        # from the server record via syncSettingsControls.
        self.assertIn("syncSettingsControls(saved)", app)
        self.assertIn("savedAccent = ACCENT_RE.test(s.accent_color", app)
        # Closing any overlay (Close button or Escape) reverts preview.
        self.assertIn("function closeOverlays()", app)
        self.assertIn("revertAccentPreview();", app)
        # Invalid hex is refused in the UI before posting.
        self.assertIn("Accent color must be a #rrggbb", app)

    def test_backgrounds_tint_from_accent(self):
        css = read("desktop", "style.css")
        self.assertIn(
            "--bubble: color-mix(in srgb, var(--accent) 14%", css)
        self.assertIn(
            "--selection: color-mix(in srgb, var(--accent) 26%", css)
        self.assertIn(
            "body { background: color-mix(in srgb, var(--accent) 4%", css)
        self.assertIn("#sidebar, #titlebar", css)
        self.assertIn(
            "background: color-mix(in srgb, var(--accent) 7%", css)


if __name__ == "__main__":
    unittest.main()
