"""Reject obsolete formats before publication writes."""
from pathlib import Path
import unittest

class ToolLayoutTests(unittest.TestCase):
    def test_legacy_packaging_rejected_before_writing(self):
        from tempfile import TemporaryDirectory
        from ffbuild.package import package_job
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            with self.assertRaisesRegex(ValueError, "Full recipe identity required"):
                package_job(directory, {"port": "ffmpeg"}, directory / "out")
            self.assertFalse((directory / "out").exists())


    def test_legacy_catalog_staging_is_rejected(self):
        from tempfile import TemporaryDirectory
        from ffbuild.catalog import stage_index
        with TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "Missing release catalog index.json"):
                stage_index(Path(tmp))
