"""Linux launcher smoke tests. Use real login/bind code with an isolated fake API."""
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest


@unittest.skipUnless(sys.platform == "linux" and shutil.which("python3.12")
                     and shutil.which("jq"), "Linux, Python 3.12 and jq required")
class Tools(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "test bridge"
        source = Path(__file__).resolve().parent
        self.tools = self.root / "examples/muse-tools"
        shutil.copytree(source, self.tools, ignore=shutil.ignore_patterns("__pycache__"))
        self.data = self.root.parent / "data"
        self.env = {key: os.environ[key] for key in ("PATH", "LD_LIBRARY_PATH") if key in os.environ}
        self.env.update(HOME=tmp.name, PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1",
                        ILINK_DATA_DIR=str(self.data), ILINK_DAEMON_UNIT_PATH=str(self.data / "test.service"))
        for name in ("requirements.txt", "muse_memory/requirements.txt", "muse_memory/__init__.py"):
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.touch()
        for name in ("watch", "dispatch"):
            hook = self.root / "examples/muse-hook" / f"ilink-{name}.sh"
            hook.parent.mkdir(exist_ok=True)
            hook.write_text('echo "HOOK:$ILINK_BRIDGE_DIR"\necho "SYSTEMD:${ILINK_KEEPER_SYSTEMD:-1}"\n')
        (self.root / "muse_schedule.py").write_text(
            'import sys\nprint("scheduler", sys.argv[1])\n'
            'with open("events", "a") as f: print(sys.argv[1], file=f)\n')
        (self.root / "muse_memory/__main__.py").write_text(
            'import sys\nprint("mem0", sys.argv[1])\n')
        for name in ("muse_window.py", "muse_outbox.py"):
            shutil.copy(source.parents[1] / name, self.root)
        original = (source.parents[1] / "ilink.py").read_text(encoding="utf8")
        (self.root / "ilink.py").write_text(original + """
def api(method, path, body=None, **kw):
    if "get_bot_qrcode" in path:
        return dict(qrcode="PRIVATE_QR", qrcode_img_content="data:image/png;base64,QQ==")
    if "get_qrcode_status" in path:
        assert "PRIVATE_QR" in path
        return dict(status="confirmed", bot_token="PRIVATE_TOKEN")
    if "getupdates" in path:
        return dict(msgs=[dict(message_type=1, message_id=42, from_user_id="tester",
                              context_token="PRIVATE_CONTEXT")], get_updates_buf="new")
    if "sendmessage" in path:
        return dict(message_id=52)
    raise AssertionError(path)
""", encoding="utf8")

    def launch(self, name, *args, expected=0):
        script = "run.sh" if name == "run" else f"muse-{name}.sh"
        p = subprocess.run(["bash", str(self.tools / script), *args], env=self.env,
                           cwd=self.root.parent, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, expected, p.stdout + p.stderr)
        self.assertNotIn("PRIVATE_", p.stdout + p.stderr)
        return p.stdout + p.stderr

    def test_full_flow(self):
        self.assertIn("INSTALL_OK", self.launch("setup", "--install-only"))
        self.assertFalse((self.data / "session.json").exists())
        self.assertEqual(self.launch("run", "watch"), "")
        del self.env["ILINK_DATA_DIR"]
        out = self.launch("onboard")
        for text in ("QR_IMAGE:", "LOGIN_OK", "BIND_WAITING:600", "BIND_OK:tester",
                     "scheduler ensure", "MEMORY_READY", "ONBOARD_OK"):
            self.assertIn(text, out)
        self.assertEqual((self.data / "qrcode.png").stat().st_mode & 0o777, 0o600)
        self.assertNotIn("QR_IMAGE:", self.launch("onboard"))
        out = self.launch("run", "dispatch")
        self.assertIn(f"HOOK:{self.data}", out)
        self.assertIn("SYSTEMD:0", out)
        (self.data / "ilink-daemon.service").touch()
        self.assertIn("SYSTEMD:1", self.launch("run", "dispatch"))
        self.assertIn(f"HOOK:{self.data}", self.launch("run", "watch"))
        self.assertEqual((self.root / "events").read_text().splitlines().count("ensure"), 3)
        self.assertIn("scheduler status", self.launch("doctor"))
        self.assertIn("INSTALL_OK", self.launch("repair"))
        self.assertIn("PREVIEW", self.launch("uninstall"))
        self.assertIn("scheduler stop", self.launch("uninstall", "--confirm"))
        self.assertFalse((self.root / ".venv").exists())
        self.assertTrue((self.data / "session.json").exists())
        self.assertTrue((self.data / "owner.json").exists())

    def test_protect_existing_env(self):
        (self.root / ".venv").mkdir()
        self.assertIn("UNMANAGED_DIRECTORY", self.launch("setup", expected=1))
        self.assertIn("NO_MANAGED_INSTALL", self.launch("uninstall", "--confirm"))
        self.assertTrue((self.root / ".venv").exists())

    def test_uninstall_stops_only_identified_memory_process(self):
        import fcntl
        venv = self.root / ".venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin/python3").symlink_to(sys.executable)
        (venv / ".muse-paths").write_text(f"{self.data}\n{self.root.parent}/state\n")
        (self.root / "muse_memory/__main__.py").write_text("import time; time.sleep(25)\n")
        (self.data / "mem0").mkdir(parents=True)
        with (self.data / "mem0/service.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            child = subprocess.Popen([sys.executable, "-m", "muse_memory", "_worker",
                                      str(lock.fileno())], cwd=self.root, pass_fds=(lock.fileno(),))
        try:
            self.assertIn("UNINSTALL_OK", self.launch("uninstall", "--confirm"))
            self.assertEqual(child.wait(timeout=2), -signal.SIGTERM)
            self.assertTrue(venv.exists())
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=5)

    def test_reject_data_nested_in_venv(self):
        self.env["ILINK_DATA_DIR"] = str(self.root / ".venv/private")
        self.assertIn("UNSAFE_DATA_PATH", self.launch("uninstall", "--confirm", expected=1))
