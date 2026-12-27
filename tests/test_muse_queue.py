"""Local queue integration and races, no live owner or network access."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

import ilink
from muse_queue import Queue, QueueError


@unittest.skipUnless(ilink.fcntl, "Muse uses Linux flock")
class WorkerQueueTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.q = Queue(tmp.name)
        for p in (patch.dict(os.environ, ILINK_DATA_DIR=tmp.name),
                  patch.object(ilink, "load_owner_ids", return_value={"me", "other"}),
                  patch.object(ilink, "_daemon_load_owner_id", return_value="")):
            p.start()
            self.addCleanup(p.stop)

    def msg(self, n, text="在吗", owner="me"):
        return dict(message_id=n, from_user_id=owner, context_token=f"private{n}",
                    text=text, kind="text")

    def land(self, *messages):
        self.assertTrue(ilink._daemon_land_batch(str(self.q.root), {"msgs": messages}))

    def test_one_claim_and_no_token_leak(self):
        self.land(self.msg(1))
        def take(_):
            try:
                return self.q.claim()
            except QueueError as exc:
                self.assertEqual(str(exc), "QUEUE_BUSY")
        with ThreadPoolExecutor(5) as pool:
            claim, = filter(None, pool.map(take, range(5)))
        self.assertNotIn("private", json.dumps(claim))
        self.assertEqual(claim["route"], "chat")
        self.assertFalse(self.q.pending.exists())
        self.q.touch(claim["claim"])
        self.assertFalse(self.q.recover())
        with self.assertRaises(QueueError):
            self.q.finish("stale", handled=True)
        with self.assertRaises(QueueError):
            self.q.finish(claim["claim"])

    def test_automatic_recheck_and_first_reply_only(self):
        self.land(self.msg(1))
        token = self.q.claim()["claim"]
        self.land(self.msg(2, "继续项目"))
        with patch.object(ilink, "cmd_send", return_value=0) as send:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(self.q.send(token, "obsolete"), 3)
            self.assertEqual(len(json.loads(out.getvalue())["batch"]["msgs"]), 2)
            send.assert_not_called()
            self.assertEqual(self.q.send(token, "part a", 1), 0)
            send.assert_called_with("me", "private2", "part a", key="1-1")
            self.assertEqual(self.q.send(token, "part b", 2), 0)
            with self.assertRaises(QueueError):
                self.q.send(token, "duplicate", 2)
            self.q.finish(token)
        self.assertEqual(self.q.latency()["cold"]["count"], 1)
        self.assertFalse(self.q.processing.exists())

    def test_recovery_keeps_order_and_revokes_old_claim(self):
        self.land(self.msg(1), self.msg(1, "second part"))
        old = self.q.claim()["claim"]
        self.land(self.msg(1), self.msg(2))
        with patch("time.time", return_value=time.time()+700):
            self.assertTrue(self.q.recover())
        new = self.q.claim(warm=True)
        self.assertEqual([m["message_id"] for m in new["batch"]["msgs"]], [1, 1, 2])
        with self.assertRaises(QueueError):
            self.q.touch(old)
        with patch.object(ilink, "cmd_send", return_value=1) as send:
            self.assertEqual(self.q.send(new["claim"], "reply"), 1)
            with self.assertRaises(QueueError):
                self.q.send(new["claim"], "reply")
            send.assert_called_once()
        self.assertEqual(self.q.latency()["warm"]["failed"], 1)

    def test_merge_limit_and_recipient_isolation(self):
        self.land(self.msg(1), self.msg(2, owner="other"))
        token = self.q.claim()["claim"]
        self.assertFalse(self.q.recheck(token)["merged"])
        self.q.finish(token, handled=True)
        token = self.q.claim()["claim"]
        for n in range(3, 7):
            self.land(self.msg(n, owner="other"))
            self.assertEqual(self.q.recheck(token)["merged"], n < 6)
        self.assertTrue(self.q.pending.exists())

    def test_bounded_private_latency(self):
        self.land(self.msg(1))
        token = self.q.claim()["claim"]
        seed = dict(mode="fast", ok=True, queue=1, merge=0, context=0, processing=0,
                    send=2, total=3)
        self.q.history.write_text(json.dumps([seed]*500))
        with patch.object(ilink, "cmd_send", return_value=0):
            self.q.send(token, "confidential")
        self.assertEqual(self.q.latency()["fast"]["count"], 500)
        self.assertEqual(self.q.latency()["fast"]["total"]["p95"], 3)
        self.assertEqual(self.q.history.stat().st_mode & 0o777, 0o600)
        self.assertTrue(all(set(row) == set(seed) for row in json.loads(self.q.history.read_text())))
        self.assertNotIn("confidential", self.q.history.read_text())
