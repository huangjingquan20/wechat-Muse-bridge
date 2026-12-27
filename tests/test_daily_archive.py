"""Offline Muse daily Markdown workflow and Beijing time boundaries."""
import contextlib
from datetime import datetime, timedelta
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
with tempfile.TemporaryDirectory() as bootstrap, mock.patch.dict(
        os.environ, ILINK_DATA_DIR=bootstrap):
    import ilink


class DailyArchive(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = datetime(2026, 12, 24, 12, tzinfo=ilink._ARCHIVE_TZ)
        for patch in (mock.patch.object(ilink, "BRIDGE", tmp.name),
                      mock.patch.object(ilink, "_archive_now", lambda: self.now)):
            patch.start()
            self.addCleanup(patch.stop)

    def cli(self, *args, stdin="", rc=0):
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(stdin)), contextlib.redirect_stdout(out):
            self.assertEqual(ilink.main(["ilink.py", *args]), rc, out.getvalue())
        return out.getvalue()

    def test_daily_boundary_and_backlog(self):
        self.cli("append-chatlog", stdin="微信记录")
        self.cli("append-chatlog", "main", stdin="主聊天")
        self.now += timedelta(days=1)
        self.cli("append-chatlog", stdin="中" * 32000)
        self.assertEqual(self.cli("archive-tail"), "中" * 19999 + "\n")
        self.now = self.now.replace(day=26, hour=3, minute=59)
        self.assertEqual(self.cli("archive-tail"), "")
        first = "DUE:memory-merge:2026-12-24\n"
        second = "DUE:memory-merge:2026-12-25\n"
        self.assertEqual(self.cli("archive-due"), first)
        self.cli("archive-read", "2026-12-25", rc=1)
        self.now += timedelta(minutes=1)
        self.assertEqual(self.cli("archive-due"), first + second)
        day = "2026-12-24"
        both = self.cli("archive-read", day)
        self.assertIn("微信记录", both)
        self.assertIn("主聊天", both)
        self.cli("archive-finish", day, stdin="## 摘要\n新决定")
        self.assertEqual(self.cli("archive-due"), second)
        self.assertTrue((self.root / "processed" / f"{day}.md").exists())
        for channel in ("wechat", "main"):
            self.assertTrue((self.root / "raw" / channel / f"{day}.md").exists())
        self.assertNotIn("主聊天", (self.root / "chatlog.md").read_text())

    def test_failed_or_interrupted_job_retries(self):
        day = "2026-12-24"
        self.cli("append-chatlog", stdin="记录")
        self.now += timedelta(days=1)
        self.cli("archive-read", day)
        lease = self.root / "processed" / f".{day}.lease"
        os.utime(lease, (self.now.timestamp(), self.now.timestamp()))
        self.assertEqual(self.cli("archive-due"), "")
        self.assertIn("BUSY", self.cli("archive-read", day, rc=1))
        self.cli("archive-finish", day, stdin="", rc=1)
        self.cli("archive-finish", day, stdin="密码: asecret", rc=1)
        self.cli("archive-release", day)
        self.assertIn(day, self.cli("archive-due"))
        self.cli("archive-read", day)
        old = (self.now - timedelta(minutes=31)).timestamp()
        os.utime(lease, (old, old))
        self.assertIn(day, self.cli("archive-due"))

    def test_redact_before_storage_and_validate_paths(self):
        self.cli("append-chatlog", "../elsewhere", stdin="ignored", rc=2)
        self.cli("archive-read", "../other", rc=2)
        self.cli("append-chatlog", stdin="你好\n用户：123456\n密码为abc123\nAPI_KEY=testkey\n验证码777777")
        for path in self.root.rglob("*.md"):
            self.assertEqual(path.read_text(), "你好\n" + "[REDACTED]\n" * 4)
        self.cli("append-chatlog", "main", stdin="-----BEGIN PRIVATE KEY-----\nleaked")
        self.assertEqual((self.root / "raw/main/2026-12-24.md").read_text(), "[REDACTED]\n")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux dispatcher")
    def test_dispatcher(self):
        self.now = self.now.replace(year=2001)
        self.cli("append-chatlog", stdin="old")
        client = self.root / "client.sh"
        client.write_text('if [ "$1" = archive-due ]; then exec python3 ilink.py archive-due; fi\n')
        env = dict(os.environ, ILINK_DATA_DIR=str(self.root),
                   ILINK_HOOK_STATE_DIR=str(self.root),
                   ILINK_DISPATCH_KEEPER_CMD="true",
                   ILINK_DISPATCH_PENDING_WATCHDOG_CMD="true",
                   ILINK_DISPATCH_ILINK_PY=f"bash {client}")
        out = subprocess.check_output(
            ["bash", "examples/muse-hook/ilink-dispatch.sh"], cwd=ROOT,
            text=True, env=env)
        self.assertIn("DUE:memory-merge:2001-12-24", out)
        self.assertNotIn("DISPATCH_FAIL", out)
