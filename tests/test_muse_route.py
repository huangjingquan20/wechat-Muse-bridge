from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from muse_route import describe, route


class RouteTests(unittest.TestCase):
    def test_boundary(self):
        for text in ("1", "你好", "在吗？", "好", "好" + "!" * 19):
            batch = {"msgs": [{"kind": "text", "text": text}]}
            self.assertEqual(route(batch), "chat")
            self.assertEqual(route(batch, len(text)-1), "full")

    def test_full(self):
        self.assertEqual(route({"msgs": [{"kind": "text", "text": "好",
                                          "quoted_text": "订票吗"}]}), "full")
        for text in ("帮我订机票", "我喜欢什么", "安装更新", "好" + "!" * 20):
            self.assertEqual(route({"msgs": [{"kind": "text", "text": text}]}), "full")
        self.assertEqual(route({"msgs": [{"kind": "voice", "text": "好"}]}), "full")
        self.assertEqual(route({"msgs": [{"kind": "text", "text": "1"}]*2}), "full")

    def test_dynamic_budget(self):
        for text, size in [("你好", 0), ("今天好累了", 1000), ("广州几点日落？", 3000),
                           ("我昨天说了什么", 5000), ("帮我分析这份表", 10000),
                           ("接着开发前面的项目", 20000)]:
            batch = {"msgs": [{"kind": "text", "text": text}]}
            with self.subTest(text=text), patch("muse_route.today_tail", return_value="read") as read:
                result = describe(batch, cold=True)
                self.assertEqual(result["context_budget"], size)
                if size:
                    read.assert_called_once_with(size)
                else:
                    read.assert_not_called()
                read.reset_mock()
                self.assertEqual(describe(batch)["context"], "")
                read.assert_not_called()

    def test_owner_confirmation_override(self):
        batch = {"msgs": [{"kind": "text", "text": "好"}]}
        with patch("muse_route.today_tail", side_effect=PermissionError):
            result = describe(batch, cold=True, force_full=True)
        self.assertEqual(result["route"], "full")
        self.assertTrue(result["context_unavailable"])
        self.assertEqual(result["batch"], batch)

    def test_archive_scope_and_character_cap(self):
        now = datetime(2026, 12, 1, 16, 1, tzinfo=timezone.utc)
        batch = {"msgs": [{"kind": "text", "text": "聊聊"}]}
        with (tempfile.TemporaryDirectory() as d, patch.dict(os.environ, ILINK_DATA_DIR=d),
              patch("muse_route.datetime") as dt):
            dt.now.side_effect = lambda tz: now.astimezone(tz)
            folder = Path(d) / "raw" / "wechat"
            folder.mkdir(parents=True)
            (folder / "2026-12-01.md").write_text("yesterday", encoding="utf8")
            self.assertEqual(describe(batch, cold=True)["context"], "")
            (folder / "2026-12-02.md").write_text("旧" * 2000 + "🐳" * 1000, encoding="utf8")
            self.assertEqual(describe(batch, cold=True)["context"], "🐳" * 1000)
