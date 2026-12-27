"""The offline outbox never sends messages on its own."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import muse_outbox as box


class OutboxTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_owner_scope_and_terminal_keys(self):
        self.assertIsNone(box.lookup(self.root, "a", "k"))
        self.assertIsNone(box.save(self.root, "a", "k", "chat", "hi"))
        item = box.save(self.root, "a", "k", "alert", "disk low", reason="unknown")
        self.assertEqual(box.pending(self.root, "a")[0]["status"], "uncertain")
        self.assertEqual(box.pending(self.root, "b"), [])
        self.assertIsNone(box.lookup(self.root, "b", "k"))
        self.assertIsNone(box.claim(self.root, "b", item))
        self.assertFalse(box.dismiss(self.root, "b", item))
        self.assertTrue(box.dismiss(self.root, "a", item))
        self.assertEqual(box.lookup(self.root, "a", "k"), item)
        self.assertEqual(box.save(self.root, "a", "k", "alert", "new"), item)
        self.assertEqual(box.pending(self.root, "a"), [])

    def test_parallel_save_and_claim(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(lambda _: box.save(self.root, "a", "k", "task", "todo"),
                                range(8)))
            self.assertEqual(len(set(ids)), 1)
            claims = list(pool.map(lambda i: box.claim(self.root, "a", i), ids))
        self.assertEqual(sum(bool(c) for c in claims), 1)
        self.assertFalse(box.dismiss(self.root, "a", ids[0]))
        self.assertTrue(box.finish(self.root, "a", ids[0], True, attempts=1))
        self.assertEqual(box.pending(self.root, "a"), [])
        self.assertIsNone(box.claim(self.root, "a", ids[0]))

    def test_crashed_claim_is_uncertain_and_stale_completion_ignored(self):
        with patch.object(box.time, "time", return_value=1000):
            item = box.save(self.root, "a", "k", "reminder", "call")
            self.assertEqual(box.claim(self.root, "a", item)["attempts"], 1)
        with patch.object(box.time, "time", return_value=2800):
            self.assertEqual(box.pending(self.root, "a")[0]["status"], "uncertain")
            self.assertEqual(box.claim(self.root, "a", item)["attempts"], 2)
            self.assertFalse(box.finish(self.root, "a", item, True, attempts=1))
        with patch.object(box.time, "time", return_value=2810):
            self.assertTrue(box.finish(self.root, "a", item, False, attempts=2))
            row, = box.pending(self.root, "a")
            self.assertEqual((row["status"], row["updated_at"]), ("uncertain", 2810))

    def test_digest_edition_and_beijing_cutoff(self):
        utc = datetime(2026, 12, 25, 15, 59, tzinfo=timezone.utc).timestamp()
        with patch.object(box.time, "time", return_value=utc):
            box.save(self.root, "a", "1", "digest", "first")
            for k in ("2", "3"):
                box.save(self.root, "a", k, "digest", k, digest_id="evening")
            box.save(self.root, "a", "1", "digest", "replayed")
            self.assertEqual([x["text"] for x in box.pending(self.root, "a")], ["2", "3"])
            box.save(self.root, "a", "4", "reminder", "tomorrow")
        with patch.object(box.time, "time", return_value=utc + 60):
            self.assertEqual([x["text"] for x in box.pending(self.root, "a")], ["tomorrow"])

    def test_attachment_is_private_copy_removed_on_success(self):
        source = self.root / "report.pdf"
        source.write_bytes(b"original")
        item = box.save(self.root, "a", "file", "file", path=source, media_type=4)
        source.write_bytes(b"changed")
        copy = Path(box.claim(self.root, "a", item)["path"])
        self.assertEqual(copy.name, source.name)
        self.assertEqual(copy.read_bytes(), b"original")
        if os.name == "posix":
            for path in (copy, copy.parent, self.root / "outbox" / "index.sqlite"):
                self.assertEqual(path.stat().st_mode & 0o077, 0)
        box.finish(self.root, "a", item, False)
        self.assertTrue(copy.exists())
        box.claim(self.root, "a", item)
        box.finish(self.root, "a", item, True)
        self.assertFalse(copy.exists())
        self.assertEqual(source.read_bytes(), b"changed")

    def test_reject_unsafe_attachment_and_redact_text(self):
        private = self.root / "session.json"
        private.write_bytes(b"never save")
        with self.assertRaises(ValueError):
            box.save(self.root, "a", "secret", "file", path=private)
        self.assertIsNone(box.lookup(self.root, "a", "secret"))
        box.save(self.root, "a", "secret", "task", "API_KEY=never save")
        self.assertEqual(box.pending(self.root, "a")[0]["text"], "[REDACTED]")
        self.assertNotIn(b"never save", (self.root / "outbox" / "index.sqlite").read_bytes())
