"""Cross-module tests using local SQLite state. No WeChat credentials or sends."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import muse_notify as notify
import muse_outbox as box
import muse_window as window


ROOT = Path(__file__).resolve().parents[1]
NOON = datetime(2025, 3, 20, 12, tzinfo=notify.BEIJING).timestamp()
HOUR = 3600


class Notifications(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.owner = "me"

    def due(self, now=NOON):
        return notify.due(self.root, self.owner, now)

    def test_one_wechat_nudge_then_main_warning_and_risk(self):
        self.assertEqual(self.due(), [])
        window.inbound(self.root, self.owner, 1, NOON - 18*HOUR)
        engage, = self.due()
        self.assertEqual((engage["action"], engage["channel"]), ("engage", "wechat"))
        self.assertTrue(notify.ack(self.root, self.owner, engage["id"]))
        self.assertEqual(self.due(NOON + HOUR), [])
        warning, = self.due(NOON + 4*HOUR)
        self.assertEqual((warning["action"], warning["channel"]), ("warn", "main"))
        risk, = self.due(NOON + 6*HOUR)
        self.assertEqual((risk["action"], risk["channel"]), ("risk", "main"))
        window.inbound(self.root, self.owner, 2, NOON + 6*HOUR + 1)
        self.assertIsNone(notify.check(self.root, self.owner, risk["id"], NOON + 6*HOUR + 2))

    def test_quiet_hours_and_lease(self):
        morning = NOON - 4*HOUR
        window.inbound(self.root, self.owner, 1, morning - 22*HOUR)
        self.assertEqual(self.due(morning - 1), [])
        notice, = self.due(morning)
        key = notice["id"]
        self.assertEqual((notice["action"], notice["channel"]), ("warn", "wechat"))
        self.assertEqual(self.due(morning + 120), [])
        self.assertFalse(notify.ack(self.root, "other", key))
        self.assertIsNone(notify.check(self.root, self.owner, key, morning + notify.LEASE))
        self.assertEqual(self.due(morning + notify.LEASE), [notice])
        self.assertTrue(notify.ack(self.root, self.owner, key))
        self.assertTrue(notify.ack(self.root, self.owner, key))
        self.assertEqual(self.due(morning + 2*notify.LEASE), [])

    def test_closing_nudge_at_23_hours_even_in_quiet_hours(self):
        late = datetime(2025, 3, 20, 23, 30, tzinfo=notify.BEIJING).timestamp()
        window.inbound(self.root, self.owner, 1, late - 23*HOUR)
        closing, = self.due(late)
        self.assertEqual((closing["action"], closing["channel"]), ("closing", "wechat"))
        self.assertEqual(self.due(late + 120), [])
        self.assertTrue(notify.ack(self.root, self.owner, closing["id"]))
        self.assertEqual(self.due(late + notify.LEASE), [])

    def test_closing_goes_stale_when_owner_replies(self):
        window.inbound(self.root, self.owner, 1, NOON - 23*HOUR)
        closing, = self.due(NOON)
        self.assertEqual((closing["action"], closing["channel"]), ("closing", "wechat"))
        window.inbound(self.root, self.owner, 2, NOON + 60)
        self.assertIsNone(notify.check(self.root, self.owner, closing["id"], NOON + 61))
        self.assertEqual(self.due(NOON + 61), [])

    def test_closing_follows_warn_in_the_same_window(self):
        window.inbound(self.root, self.owner, 1, NOON - 18*HOUR)
        engage, = self.due(NOON)
        self.assertTrue(notify.ack(self.root, self.owner, engage["id"]))
        warning, = self.due(NOON + 4*HOUR)
        self.assertEqual((warning["action"], warning["channel"]), ("warn", "main"))
        self.assertTrue(notify.ack(self.root, self.owner, warning["id"]))
        closing, = self.due(NOON + 5*HOUR)
        self.assertEqual((closing["action"], closing["channel"]), ("closing", "wechat"))
        self.assertTrue(notify.ack(self.root, self.owner, closing["id"]))
        risk, = self.due(NOON + 6*HOUR)
        self.assertEqual((risk["action"], risk["channel"]), ("risk", "main"))

    def test_fallback_at_night_and_failed_confirmed_resend(self):
        night = NOON + 11*HOUR
        window.inbound(self.root, self.owner, 1, night - 25*HOUR)
        with patch.object(time, "time", return_value=night):
            item = box.save(self.root, self.owner, "k", "alert", text="private", reason="timeout")
            alert, = self.due(night)
            self.assertEqual((alert["action"], alert["channel"]), ("fallback", "main"))
            self.assertEqual(alert["status"], "uncertain")
            self.assertNotIn("private", json.dumps(alert))
            self.assertTrue(notify.ack(self.root, self.owner, alert["id"]))
            self.assertEqual(self.due(night + 10*HOUR), [])  # no redundant risk
            box.claim(self.root, self.owner, item)
            self.assertEqual(self.due(night), [])
            box.finish(self.root, self.owner, item, False)
            again, = self.due(night)
            self.assertNotEqual(alert["id"], again["id"])
            box.dismiss(self.root, self.owner, item)
            self.assertIsNone(notify.check(self.root, self.owner, again["id"], night))

    def test_recovered_only_once_even_after_partial_dismissal(self):
        with patch.object(time, "time", return_value=NOON-5):
            box.save(self.root, self.owner, "a", "task", text="one")
        with patch.object(time, "time", return_value=NOON-2):
            b = box.save(self.root, self.owner, "b", "task", text="two", reason="unknown")
        for event in self.due(NOON-1):
            notify.ack(self.root, self.owner, event["id"])
        window.inbound(self.root, self.owner, 1, NOON)
        event, = self.due()
        self.assertEqual(event["action"], "recovered")
        self.assertEqual((event["count"], event["uncertain_count"]), (2, 1))
        key = event["id"]
        self.assertEqual(notify.check(self.root, self.owner, key, NOON), event)
        self.assertTrue(notify.ack(self.root, self.owner, key))
        box.dismiss(self.root, self.owner, b)
        window.inbound(self.root, self.owner, 2, NOON+1)
        self.assertEqual(self.due(NOON+1), [])

    def test_single_lease_under_concurrent_runs(self):
        window.inbound(self.root, self.owner, 1, NOON - 19*HOUR)
        with ThreadPoolExecutor(max_workers=4) as workers:
            self.assertEqual(sum(map(len, workers.map(self.due, [NOON]*4))), 1)

    def test_failed_window_read_does_not_hide_urgent_fallback(self):
        box.save(self.root, self.owner, "a", "alert", text="one")
        with patch.object(window, "status", side_effect=OSError):
            event, = self.due()
            self.assertEqual((event["action"], event["channel"]), ("fallback", "main"))

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("jq"),
                         "requires Linux dispatcher with jq")
    def test_cron_cli_and_ack(self):
        (self.root / "owner.json").write_text(json.dumps({"owner_id": self.owner}))
        item = box.save(self.root, self.owner, "key", "reminder", text="private detail")
        env = dict(os.environ, ILINK_ROOT=str(ROOT), ILINK_DATA_DIR=str(self.root),
                   ILINK_HOOK_STATE_DIR=str(self.root),
                   ILINK_DISPATCH_KEEPER_CMD="true", ILINK_DISPATCH_ILINK_PY="true",
                   ILINK_DISPATCH_PENDING_WATCHDOG_CMD="true")

        def run(*args):
            return subprocess.check_output(args, cwd=ROOT, env=env, text=True)

        out = run("bash", "examples/muse-hook/ilink-dispatch.sh")
        self.assertNotIn("DISPATCH_FAIL", out)
        self.assertNotIn("private detail", out)
        event = json.loads(out.split("DUE:muse-notify:")[1].splitlines()[0])
        self.assertEqual(event["item_id"], item)
        self.assertEqual(json.loads(run(sys.executable, "muse_notify.py", "check", event["id"])), event)
        run(sys.executable, "muse_notify.py", "ack", event["id"])
        self.assertEqual(run(sys.executable, "muse_notify.py", "due"), "")
