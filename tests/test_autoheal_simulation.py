"""Untrusted model output remains inert in public PR reports."""
import unittest
from ffbuild.autoheal import delivery


class SimulatedSafetyCases(unittest.TestCase):
    def test_untrusted_report_cannot_inject_html_or_mentions(self):
        text = delivery.public_text("<!-- bogus --> @someone [click](https://example.invalid)")
        self.assertNotIn("<!--", text)
        self.assertNotIn("@someone", text)
        self.assertNotIn("[click]", text)

if __name__ == "__main__":
    unittest.main()
