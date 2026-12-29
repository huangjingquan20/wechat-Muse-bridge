import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from muse_window import inbound, rejected, status


class WindowTests(unittest.TestCase):
    t = 1700000000

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "data"

    def test_advisory_boundaries(self):
        self.assertEqual(status(self.root, "a"), dict(
            state="unknown", age_hours=None, last_inbound=0, recovered_at=0))
        self.assertTrue(inbound(self.root, "a", 11, str(self.t * 1000)))
        for hours, state in ((0, "normal"), (17.999, "normal"), (18, "engage"),
                             (21.999, "engage"), (22, "warn"), (22.999, "warn"),
                             (23, "closing"), (23.999, "closing"),
                             (24, "risk"), (38.3, "risk")):
            with self.subTest(hours=hours):
                snap = status(self.root, "a", self.t + hours * 3600)
                self.assertEqual(snap["state"], state)
                self.assertAlmostEqual(snap["age_hours"], hours)
        if os.name == "posix":
            self.assertEqual((self.root / "wechat-window.sqlite3").stat().st_mode & 0o077, 0)

    def test_delayed_rejection_and_replays(self):
        inbound(self.root, "a", 1, self.t)
        inbound(self.root, "a", 2, self.t + 1)
        self.assertFalse(rejected(self.root, "a", self.t))
        self.assertTrue(rejected(self.root, "a", self.t + 1))
        self.assertFalse(rejected(self.root, "a", self.t + 1))
        self.assertFalse(inbound(self.root, "a", "1", self.t + 2))
        self.assertFalse(inbound(self.root, "a", 3, self.t - 1))
        self.assertEqual(status(self.root, "a")["state"], "closed")
        self.assertTrue(inbound(self.root, "a", 4, self.t + 2))
        snap = status(self.root, "a", self.t + 3)
        self.assertEqual(snap["state"], "normal")
        self.assertEqual(snap["recovered_at"], self.t + 2)
        inbound(self.root, "a", 5, self.t + 3)
        self.assertEqual(status(self.root, "a")["recovered_at"], self.t + 2)

    def test_recovery_without_snapshot_and_owner_isolation(self):
        self.assertTrue(rejected(self.root, "a", 0))
        self.assertTrue(inbound(self.root, "b", "one", self.t))
        self.assertEqual(status(self.root, "a")["state"], "closed")
        self.assertEqual(status(self.root, "b")["recovered_at"], 0)
        with patch("muse_window.time.time", return_value=self.t):
            self.assertTrue(inbound(self.root, "a", "one"))
        self.assertEqual(status(self.root, "a")["recovered_at"], self.t)
        self.assertTrue(inbound(self.root, "b", "two", self.t + 86400))
        self.assertEqual(status(self.root, "b")["recovered_at"], self.t + 86400)

    def test_invalid_inputs(self):
        for stamp in (-1, 0, "invalid", float("inf"), float("nan"), 10**18):
            self.assertFalse(inbound(self.root, "a", 1, stamp))
        self.assertFalse(inbound(self.root, "a", None))
        self.assertFalse(inbound(self.root, "", 1))
        self.assertEqual(status(self.root, "a")["state"], "unknown")

    def test_concurrent_duplicate(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: inbound(self.root, "a", 7, self.t), range(8)))
        self.assertEqual(sum(results), 1)
