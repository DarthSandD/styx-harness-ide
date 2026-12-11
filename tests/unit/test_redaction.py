"""Secret redaction tests."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.logging.audit import AuditLogger, redact_text


class TestRedaction(unittest.TestCase):
    def test_redacts_api_key_and_bearer(self):
        text = "key sk-abcdefgh12345678 and Bearer abcdef123456 token"
        redacted = redact_text(text)
        self.assertNotIn("sk-abcdefgh12345678", redacted)
        self.assertNotIn("abcdef123456", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_redacts_password_assignment(self):
        text = "password=supersecret123"
        self.assertNotIn("supersecret123", redact_text(text))

    def test_audit_file_has_no_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            logger = AuditLogger(os.path.join(tmp, "audit.jsonl"))
            logger.log("terminal", session_id="s1", output="api_key=sk-abcdefgh12345678")
            events = logger.read_all()
            self.assertEqual(len(events), 1)
            self.assertNotIn("sk-abcdefgh12345678", str(events[0]))


if __name__ == "__main__":
    unittest.main()
