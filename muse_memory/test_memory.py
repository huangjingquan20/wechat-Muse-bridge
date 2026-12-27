"""Offline tests and optional integration test using prepared model files."""
import json
import os
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from .__main__ import Handler, HTTPServer, request, search
from .backend import execute, open_memory, SENSITIVE
from . import keyword


class MemoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "mem0"
        self.root.mkdir()
        self.bind("owner")
        self.db = Mock()

    @unittest.skipUnless(os.name == "posix", "Linux service lock")
    def test_ensure_respects_live_worker_lock(self):
        import fcntl
        from . import __main__ as service
        (self.root / "prepared").touch()
        with (self.root / "service.lock").open("a") as lock, \
                patch.object(service, "ROOT", self.root), \
                patch.object(service.subprocess, "Popen") as start:
            fcntl.flock(lock, fcntl.LOCK_EX)
            service.ensure(True)
            start.assert_not_called()
            fcntl.flock(lock, fcntl.LOCK_UN)
            service.ensure(True)
            start.assert_called_once()
            self.assertEqual(len(start.call_args.kwargs["pass_fds"]), 1)

    def bind(self, owner):
        (self.root.parent / "owner.json").write_text(json.dumps({"owner_id": owner}))

    def run_command(self, action, **payload):
        return execute(self.db, self.root, action, payload)

    def test_reject_secrets_before_database(self):
        for phrase in ("密码是 hello", "验证码123456", "API_KEY: abc", "Bearer abc", "123456"):
            with self.assertRaises(ValueError):
                self.run_command("add", text=phrase)
        self.assertEqual(self.db.mock_calls, [])

    def test_add_and_replace(self):
        old = str(uuid.uuid4())
        self.db.vector_store.list.return_value = ([], None)
        self.db.add.return_value = {"results": [{"id": "new"}]}
        self.run_command("add", text="喜欢茶")
        args = self.db.add.call_args.kwargs
        self.assertIs(args["infer"], False)
        self.db.get.return_value = {"user_id": args["user_id"]}
        self.run_command("add", text="喜欢咖啡", supersedes=old)
        self.assertEqual(self.db.add.call_args.kwargs["metadata"]["supersedes"], old)
        self.db.delete.assert_called_once_with(old)
        self.db.delete.reset_mock()
        self.db.add.side_effect = RuntimeError()
        with self.assertRaises(RuntimeError):
            self.run_command("add", text="喜欢可可", supersedes=old)
        self.db.delete.assert_not_called()

    def test_repeat_add_and_other_owner(self):
        self.db.vector_store.list.return_value = ([SimpleNamespace(id="same")], None)
        self.assertEqual(self.run_command("add", text="喜欢茶"), {"id": "same"})
        self.db.add.assert_not_called()
        self.db.get.return_value = {"user_id": "someone"}
        with self.assertRaises(ValueError):
            self.run_command("delete", id=str(uuid.uuid4()))
        self.db.delete.assert_not_called()

    def test_offline_add_replace_delete_and_isolation(self):
        old, new = str(uuid.uuid4()), str(uuid.uuid4())
        self.db.vector_store.list.return_value = ([], None)
        self.db.add.side_effect = [{"results": [{"id": key}]} for key in (old, new)]
        self.run_command("add", text="主人爱喝绿茶")
        self.db.get.return_value = {"user_id": keyword.owner_key(self.root)}
        def offline(word):
            return search({"text": word}, self.root)["results"]
        self.assertEqual(offline("哪种绿茶")[0]["id"], old)
        self.bind("other")
        self.assertEqual(offline("绿茶"), [])
        self.bind("owner")
        self.run_command("add", text="主人爱喝红茶", supersedes=old)
        self.assertEqual(offline("绿茶"), [])
        self.assertEqual(offline("红茶")[0]["id"], new)
        self.run_command("delete", id=new)
        self.assertEqual(offline("红茶"), [])

    def test_fallback_priority_and_bound(self):
        owner = keyword.owner_key(self.root)
        for i in range(9):
            keyword.replace(self.root, owner, str(i), f"Muse app 项目 {i}")
        from . import __main__ as service
        with patch.object(service, "request", return_value={"results": []}) as send:
            result = search({"text": "MUSE"}, self.root)
            self.assertEqual((result["reason"], len(result["results"])), ("empty", 5))
            send.side_effect = TimeoutError
            self.assertEqual(search({"text": "app"}, self.root)["reason"], "unavailable")
            with self.assertRaises(ValueError):
                search({"text": "API_KEY=123"}, self.root)
            send.assert_called()
            self.assertEqual(send.call_count, 2)
            send.side_effect = None
            send.return_value = {"results": [{"memory": "向量优先"}]}
            self.assertEqual(search({"text": "项目"}, self.root), send.return_value)

    def test_rebuild_paginates_and_never_indexes_secrets(self):
        owner = keyword.owner_key(self.root)
        keyword.replace(self.root, owner, "stale", "旧项目")
        def point(i, text):
            return SimpleNamespace(id=i, payload={"user_id": owner, "data": text})
        self.db.client.scroll.side_effect = [
            ([point("a", "密码不存")], 42), ([point("b", "新项目")], None)]
        keyword.rebuild(self.root, self.db, SENSITIVE)
        self.assertEqual(self.db.client.scroll.call_args.kwargs["offset"], 42)
        self.assertEqual(keyword.search(self.root, owner, "密码"), [])
        self.assertEqual([r["id"] for r in keyword.search(self.root, owner, "项目")], ["b"])

    def test_loopback(self):
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            server.secret = "test"
            server.root = self.root
            server.db = self.db
            thread = threading.Thread(target=server.serve_forever, args=(0.01,))
            thread.start()
            try:
                def health(secret):
                    (self.root / "auth").write_text(secret)
                    return request("health", {}, root=self.root, address=server.server_address)
                self.assertTrue(health("test")["ready"])
                with self.assertRaisesRegex(RuntimeError, "403"):
                    health("wrong")
            finally:
                server.shutdown()
                thread.join()

    @unittest.skipUnless(os.getenv("MUSE_TEST_CACHE"), "requires a prepared model")
    def test_real_model(self):
        cache = str(Path(os.environ["MUSE_TEST_CACHE"]).resolve())
        from fastembed import TextEmbedding
        # Use an existing model cache while keeping all test facts disposable.
        class Cached(TextEmbedding):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, cache_dir=cache, **kwargs)
        with patch("fastembed.TextEmbedding", Cached):
            self.db = open_memory(self.root)
        self.addCleanup(self.db.db.connection.close)
        self.addCleanup(self.db._telemetry_vector_store.client.close)
        self.addCleanup(self.db.vector_store.client.close)
        old = self.run_command("add", text="爱喝绿茶")["id"]
        self.assertEqual(old, self.run_command("add", text="爱喝绿茶")["id"])
        new = self.run_command("add", text="爱喝红茶", supersedes=old)["id"]
        keyword.rebuild(self.root, self.db.vector_store, SENSITIVE)
        self.assertEqual(search({"text": "红茶"}, self.root)["results"][0]["id"], new)
        self.assertIsNone(self.db.get(old))
        self.assertEqual(self.db.get(new)["metadata"]["supersedes"], old)
        self.assertEqual(self.run_command("search", text="爱喝红茶")["results"][0]["id"], new)
        self.bind("another")
        self.assertEqual(self.run_command("search", text="爱喝红茶")["results"], [])
        self.bind("owner")
        self.run_command("delete", id=new)
        self.assertIsNone(self.db.get(new))
