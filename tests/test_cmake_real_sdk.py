"""Exercise the standalone tester against a real SDK when supplied locally."""
import os
import unittest
from pathlib import Path

from cmake_blackbox_fixture import PKGCONF
from sdk import sdk_test


@unittest.skipUnless(os.name == "nt" and os.environ.get("FFBUILD_TEST_REAL_INSTALLED") and PKGCONF,
                     "Requires an existing real shared SDK and pkgconf")
class RealSDK(unittest.TestCase):
    def test_real_shared_sdk(self):
        prefix = Path(os.environ["FFBUILD_TEST_REAL_INSTALLED"])
        triplet = os.environ.get("FFBUILD_TEST_REAL_TRIPLET", "x64-windows")
        self.assertGreater(sdk_test(prefix, triplet, "shared", Path(PKGCONF)), 0)
