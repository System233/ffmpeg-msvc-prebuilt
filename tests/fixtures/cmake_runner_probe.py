"""Non-discovered probes used to test independent worker failures."""
import os
import unittest


class WorkerProbe(unittest.TestCase):
    def test_crashes(self):
        os._exit(7)

    def test_succeeds(self):
        self.assertTrue(True)
