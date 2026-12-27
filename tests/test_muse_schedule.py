import contextlib
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import muse_schedule as schedule
import muse_outbox


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        pin = patch.object(schedule.ilink, "BRIDGE", tmp.name)
        pin.start()
        self.addCleanup(pin.stop)
        (self.root / "owner.json").write_text('{"owner_id":"me"}')
        self.args = SimpleNamespace(in_minutes=17, daily=None, at=None, key="x")
        self.now = 1700000000

    def test_once_dedupe_and_binding(self):
        job = schedule.add(self.args, "meeting", self.now)
        again = schedule.add(self.args, "meeting", self.now+100)
        self.assertEqual(job, again)
        with self.assertRaises(ValueError):
            schedule.add(self.args, "other", self.now)
        with patch.object(schedule.ilink, "cmd_proactive", return_value=0) as send:
            schedule.tick(self.now + 1019)
            send.assert_not_called()
            schedule.tick(self.now + 1020)
            schedule.tick(self.now + 1200)
            send.assert_called_once_with("me", "meeting",
                key=f"schedule-{job['id']}-{self.now+1020}", kind="reminder")

    def test_daily_catchup_and_cancel(self):
        self.args.in_minutes = None
        self.args.daily = "08:30"
        job = schedule.add(self.args, "daily", self.now)
        self.assertIn("08:30:00+08:00", job["due"])
        due = schedule.deadline(self.args, self.now)
        with patch.object(schedule.ilink, "cmd_proactive", return_value=0) as send:
            schedule.tick(due + 3 * 86400 + 3)
            schedule.tick(due + 4 * 86400 - 1)
            self.assertEqual(send.call_count, 1)
            self.assertTrue(schedule.cancel(job["id"]))
            schedule.tick(due + 4 * 86400)
            self.assertEqual(send.call_count, 1)

    def test_time_validation(self):
        self.args.in_minutes = None
        self.args.at = "2030-01-01 00:00"
        self.assertEqual(schedule.deadline(self.args, self.now), 1893427200)
        with self.assertRaises(ValueError):
            schedule.add(self.args, "验证码 123456", self.now)
        self.args.at = "2000-01-01 10:00"
        with self.assertRaises(ValueError):
            schedule.add(self.args, "old", self.now)

    def test_interrupted_no_blind_replay(self):
        schedule.add(self.args, "check", self.now)
        with contextlib.closing(schedule.connect()) as db, db:
            db.execute("UPDATE jobs SET state='sending'")
        with patch.object(schedule.ilink, "_check_send_ledger", return_value=None), \
                patch.object(schedule.ilink, "cmd_proactive") as send:
            schedule.tick(self.now+1020)
            send.assert_not_called()
        row, = muse_outbox.pending(self.root, "me")
        self.assertEqual(row["status"], "uncertain")

    def test_crash_during_send_is_queued(self):
        schedule.add(self.args, "check", self.now)
        with patch.object(schedule.ilink, "_check_send_ledger", return_value=None), \
                patch.object(schedule.ilink, "cmd_proactive", side_effect=OSError), \
                contextlib.redirect_stderr(io.StringIO()):
            schedule.tick(self.now + 1020)
        self.assertEqual(len(muse_outbox.pending(self.root, "me")), 1)

    def test_worker_lifecycle_and_closed_window(self):
        # No session and no network. The worker must hand this to the outbox.
        schedule.add(self.args, "check", int(time.time())-2000)
        def call(action):
            return subprocess.run([sys.executable, schedule.__file__, action],
                env=dict(os.environ, ILINK_DATA_DIR=str(self.root)),
                capture_output=True, text=True, timeout=12)
        try:
            self.assertEqual(call("ensure").returncode, 0)
            self.assertEqual(call("ensure").returncode, 0)
            self.assertTrue(json.loads(call("status").stdout)["running"])
            for _ in range(50):
                if muse_outbox.pending(self.root, "me"):
                    break
                time.sleep(.1)
            row, = muse_outbox.pending(self.root, "me")
            self.assertEqual(row["kind"], "reminder")
        finally:
            self.assertEqual(call("stop").returncode, 0)
        self.assertFalse(json.loads(call("status").stdout)["running"])
