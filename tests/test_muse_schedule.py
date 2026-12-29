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
import muse_window
import muse_notify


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

    def test_fixed_closing_message_with_backlog_and_new_inbound(self):
        last = self.now - 23 * 3600
        muse_window.inbound(self.root, "me", "first", last)
        muse_outbox.save(self.root, "me", "other", "task", text="unrelated")
        with patch.object(schedule.ilink, "cmd_proactive", return_value=0) as send:
            schedule.tick(self.now - 1)
            send.assert_not_called()
            schedule.tick(self.now)
            schedule.tick(self.now + 950)
            key = "notice-" + muse_notify._id("me", "closing", float(last))
            send.assert_called_once_with("me", "窗口将要关闭，将无法主动发送消息，回一句消息就能续上",
                                         key=key, kind="chat")
            events = muse_notify.due(self.root, "me", self.now + 960)
            self.assertEqual([e["action"] for e in events], ["fallback"])
            muse_window.inbound(self.root, "me", "next", self.now + 1000)
            schedule.tick(self.now + 1000 + 23 * 3600)
            self.assertEqual(send.call_count, 2)
            self.assertNotEqual(send.call_args.kwargs["key"], key)

    def test_closing_failure_main_only_no_repeat(self):
        muse_window.inbound(self.root, "me", "first", self.now - 23 * 3600)
        with patch.object(schedule.ilink, "cmd_proactive", return_value=1) as send:
            schedule.tick(self.now)
            schedule.tick(self.now + 1000)
            send.assert_called_once()
        event, = muse_notify.due(self.root, "me", self.now + 1001)
        self.assertEqual((event["action"], event["channel"]), ("closing_failed", "main"))
        self.assertTrue(muse_notify.ack(self.root, "me", event["id"]))
        self.assertEqual(muse_notify.due(self.root, "me", self.now + 1002), [])

    def test_early_margin_and_cron_lease(self):
        muse_window.inbound(self.root, "me", "first", self.now - 23 * 3600 + 600)
        with patch.dict(os.environ, ILINK_CLOSING_LEAD_MINUTES="10"), \
                patch.object(schedule.ilink, "cmd_proactive", return_value=0) as send:
            schedule.tick(self.now - 1)
            closing, = muse_notify.due(self.root, "me", self.now)
            self.assertEqual(closing["text"], muse_notify.CLOSING_TEXT)
            schedule.tick(self.now)
            send.assert_not_called()
            schedule.tick(self.now + muse_notify.LEASE)
            self.assertEqual(send.call_args.kwargs["key"], "notice-" + closing["id"])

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
