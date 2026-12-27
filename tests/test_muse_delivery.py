"""Exercise the real poll, send, notification and replay paths without network."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import muse_notify
import muse_outbox
import muse_window


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name, data in (("owner", {"owner_id": "me"}),
                           ("session", {"bot_token": "test"}),
                           ("contacts", {"me": {"context_token": "old"}})):
            (self.root / (name + ".json")).write_text(json.dumps(data))
        spec = importlib.util.spec_from_file_location(
            "local_bridge", Path(__file__).resolve().parents[1] / "ilink.py")
        self.app = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, ILINK_DATA_DIR=tmp.name):
            spec.loader.exec_module(self.app)
        muse_window.inbound(self.root, "me", "first", time.time() - 38.3 * 3600)

    def cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            rc = self.app.main(["ilink.py", *args])
        return rc, buf.getvalue()

    def poll(self, sender, number, kind=1):
        msg = dict(from_user_id=sender, message_id=number, message_type=kind,
                   context_token="fresh", item_list=[{"type": 1, "text_item": {"text": "1"}}])
        with patch.object(self.app, "api", return_value={"msgs": [msg]}):
            self.assertEqual(self.app._poll_round()[0], "ok")

    def test_three_segments_closed_recovery_and_confirm(self):
        error = {"ret": -2, "errmsg": "prepare failed"}
        with patch.object(self.app, "_send_raw", return_value=error) as send:
            for i in range(3):
                rc, detail = self.cli("proactive", "me", "part" + str(i), "--kind",
                                      "digest", "--digest-id", "edition", "--key", str(i))
                self.assertEqual(rc, 1)
                self.assertIn("OUTBOX_SAVED", detail)
            self.assertEqual(send.call_count, 2)
            a, b = send.call_args_list
            self.assertEqual(a.args[1], "old")
            self.assertIsNone(b.args[1])
            self.assertNotEqual(a.kwargs["client_id"], b.kwargs["client_id"])
        events = muse_notify.due(self.root, "me")
        self.assertEqual([e["action"] for e in events], ["fallback"] * 3)
        self.assertTrue(all(e["channel"] == "main" for e in events))
        self.poll("stranger", 10)
        self.poll("me", 11, 2)
        self.assertEqual(json.loads(self.cli("window")[1])["state"], "closed")
        item = json.loads(self.cli("outbox", "list")[1])[0]["id"]
        self.assertEqual(self.cli("outbox", "resend", item, "--confirm")[0], 1)
        with patch.object(self.app, "_send_raw", return_value={"message_id": 44}) as send:
            self.poll("me", 12)
            event, = muse_notify.due(self.root, "me")
            self.assertEqual((event["action"], event["count"]), ("recovered", 3))
            self.assertEqual(self.cli("outbox", "resend", item)[0], 2)
            self.assertEqual(self.cli("proactive", "me", "part0", "--key", "0")[0], 1)
            send.assert_not_called()
            self.assertEqual(self.cli("outbox", "resend", item, "--confirm")[0], 0)
            self.assertEqual(self.cli("outbox", "resend", item, "--confirm")[0], 1)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[1:3], ("fresh", "part0"))
        self.assertEqual(len(muse_outbox.pending(self.root, "me")), 2)

    def test_timeout_is_uncertain_not_closed_and_chat_discarded(self):
        with patch.object(self.app, "_send_raw", side_effect=TimeoutError) as send:
            for kind in ("chat", "alert"):
                self.assertEqual(self.cli("proactive", "me", "test", "--kind",
                                          kind, "--key", kind)[0], 1)
            self.assertEqual(send.call_count, 2)
        row, = muse_outbox.pending(self.root, "me")
        self.assertEqual((row["kind"], row["status"]), ("alert", "uncertain"))
        self.assertEqual(json.loads(self.cli("window")[1])["state"], "risk")
        self.assertEqual(self.cli("outbox", "dismiss", row["id"], "--confirm")[0], 0)

    def test_closed_media_skips_upload_and_saves_copy(self):
        state = muse_window.status(self.root, "me")
        muse_window.rejected(self.root, "me", state["last_inbound"])
        path = self.root / "report.txt"
        path.write_bytes(b"original")
        with patch.object(self.app, "_upload_media") as upload:
            self.assertEqual(self.cli("proactive-file", "me", str(path), "--key", "f")[0], 1)
            upload.assert_not_called()
        path.unlink()
        row, = muse_outbox.pending(self.root, "me")
        self.assertEqual(Path(row["path"]).read_bytes(), b"original")

    def test_no_session_can_still_notify_main_without_closing_window(self):
        (self.root / "session.json").unlink()
        rc, out = self.cli("proactive", "me", "meeting", "--kind", "reminder", "--key", "m")
        self.assertEqual(rc, 1)
        self.assertIn("NO_TOKEN", out)
        row, = muse_outbox.pending(self.root, "me")
        self.assertEqual(row["reason"], "token_expired")
        self.assertEqual(muse_window.status(self.root, "me")["state"], "risk")

    def test_successful_retry_does_not_refresh_window(self):
        replies = [{"ret": -2}, {"message_id": "success"}]
        with patch.object(self.app, "_send_raw", side_effect=replies):
            self.assertEqual(self.cli("proactive", "me", "hello", "--key", "k")[0], 0)
        self.assertEqual(muse_window.status(self.root, "me")["state"], "risk")
        self.assertFalse(muse_outbox.pending(self.root, "me"))

    def test_push_history_is_redacted_and_keyed(self):
        with patch.object(self.app, "_send_raw", return_value={"message_id": "ok"}):
            for _ in range(2):
                self.assertEqual(self.cli("proactive", "me", "morning report", "--key", "a")[0], 0)
            self.cli("proactive", "me", "验证码 123456", "--key", "b")
        with patch.object(self.app, "_send_raw", side_effect=TimeoutError):
            self.cli("proactive", "me", "undelivered content", "--key", "c")
        files = list((self.root / "raw/wechat").glob("*.md"))
        self.assertEqual(len(files), 1)
        for path in files + [self.root / "chatlog.md"]:
            log = path.read_text(encoding="utf8")
            self.assertEqual(log.count("morning report"), 1)
            self.assertNotIn("123456", log)
            self.assertNotIn("undelivered content", log)
            self.assertIn("送达不明", log)
