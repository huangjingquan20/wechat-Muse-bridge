"""Managed Linux installation. Invoke through the sibling Bash launchers."""
import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import time

ROOT = Path(os.environ["ILINK_ROOT"])
DATA = Path(os.environ["ILINK_DATA_DIR"])
STATE = Path(os.environ["ILINK_HOOK_STATE_DIR"])
VENV = ROOT / ".venv"
PY = VENV / "bin/python3"
READY = VENV / ".muse-ready"
OWNED = VENV / ".muse-managed"
PATHS = VENV / ".muse-paths"


def call(*args, **kwargs):
    return subprocess.run([PY, *args], **kwargs).returncode


def validate():
    if sys.platform != "linux" or sys.version_info[:2] != (3, 12):
        sys.exit("NEED:Linux Python 3.12")
    if VENV.is_symlink() or VENV.is_mount():
        sys.exit("UNSAFE_VENV")
    for dest in (DATA.resolve(), STATE.resolve()):
        if dest.is_relative_to(VENV) or VENV.is_relative_to(dest) or dest == Path("/"):
            sys.exit("UNSAFE_DATA_PATH")
    for marker in (READY, OWNED, PATHS):
        if marker.is_symlink():
            sys.exit("UNSAFE_MARKER")


def install(repair=False):
    for name in ("bash", "jq", "flock"):
        if not shutil.which(name):
            sys.exit(f"NEED:{name}")
    for path in ("ilink.py", "muse_schedule.py", "muse_memory/requirements.txt",
                 "examples/muse-hook/ilink-watch.sh", "examples/muse-hook/ilink-dispatch.sh"):
        if not (ROOT / path).is_file():
            sys.exit(f"MISSING:{path}")
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not VENV.exists():
        VENV.mkdir(mode=0o700)
        OWNED.write_text(str(ROOT))
    if not (VENV / "pyvenv.cfg").exists() and not OWNED.exists():
        sys.exit("UNMANAGED_DIRECTORY:.venv")
    if not PY.exists():
        subprocess.run([sys._base_executable, "-m", "venv", VENV], check=True)
    if call("-c", "import sys; assert sys.version_info[:2]==(3,12) and sys.prefix!=sys.base_prefix"):
        sys.exit("NEED:Python 3.12 venv")
    tmp = PATHS.with_name(f".muse-paths-{os.getpid()}")
    with tmp.open("x") as out:
        out.write(f"{DATA}\n{STATE}\n")
    tmp.replace(PATHS)
    call("-m", "pip", "install", "-r", "requirements.txt", check=True)
    deps = call("-m", "pip", "install", "-r", "muse_memory/requirements.txt")
    if deps or ((repair or not (DATA / "mem0/prepared").is_file())
                and call("-m", "muse_memory", "prepare")):
        print("MEMORY_DEGRADED: use local fallback and Muse main memory", file=sys.stderr)
    print("INSTALL_OK")


class LoginOutput:
    """Pass the interactive QR image and verification instructions, never QR ids."""
    def __init__(self, stream):
        self.stream = stream

    def isatty(self):
        return False

    def flush(self):
        self.stream.flush()

    def write(self, text):
        if text.startswith(("QR_IMAGE:", "QR_URL:", "VERIFY_URL:", "VERIFY_CODE_REQUIRED:",
                            "SCAN_STATUS:", "LOGIN_OK", "LOGIN_TIMEOUT", "LOGIN_FAILED:")):
            print(text, file=self.stream, flush=True)
        return len(text)


def bind(rescan):
    # In-process handoff is important. The CLI intentionally masks QR_CODE on pipes.
    sys.path.insert(0, str(ROOT))
    import ilink
    if ilink._owner_file_corrupt():
        sys.exit("BIND_OWNER_CONFIG_ERROR")
    if rescan or not ilink.load_session().get("bot_token"):
        if not rescan and (DATA / "session.json").exists():
            sys.exit("SESSION_INVALID: inspect session.json before --rescan")
        with contextlib.redirect_stdout(LoginOutput(sys.stdout)):
            qr = ilink._print_qrcode(ilink._fetch_qrcode())
            code = ilink.cmd_login(qr)
        if code:
            return code
        if not ilink.load_session().get("bot_token"):
            sys.exit("LOGIN_NO_TOKEN")
    return ilink.cmd_bind()


def activate():
    if not bound():
        sys.exit("BIND_INCOMPLETE")
    if call("muse_schedule.py", "ensure"):
        print("SCHEDULER_DEGRADED", file=sys.stderr)
    if not call("-m", "muse_memory", "ensure"):
        for _ in range(31):
            if not call("-m", "muse_memory", "health", stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL):
                print("MEMORY_READY")
                break
            time.sleep(2)
        else:
            print("MEMORY_DEGRADED: loading or unavailable", file=sys.stderr)
    else:
        print("MEMORY_DEGRADED: use local fallback and Muse main memory", file=sys.stderr)
    READY.touch(mode=0o600)
    print("ONBOARD_OK: register run.sh watch and run.sh dispatch in Muse")


def bound():
    if (DATA / "bind_state.json").exists():
        return False
    try:
        for name, key in (("owner.json", "owner_id"), ("session.json", "bot_token")):
            content = json.loads((DATA / name).read_text())
            if not isinstance(content, dict) or not content.get(key):
                return False
        return True
    except (OSError, ValueError):
        return False


def doctor():
    bad = 0
    for name in ("bash", "jq", "flock"):
        if not shutil.which(name):
            print(f"NEED:{name}")
            bad = 2
    if not PY.exists() or not PATHS.exists():
        print("INSTALL_REQUIRED")
        return 2
    if not bound() or not READY.exists():
        print("ONBOARD_REQUIRED")
        bad = 2
    for cmd in (("-m", "pip", "check"), ("ilink.py", "health", "--offline"),
                ("ilink.py", "window"), ("muse_schedule.py", "status"),
                ("-m", "muse_memory", "health")):
        result = call(*cmd)
        if result:
            print("CHECK_FAILED", *cmd)
            bad = max(bad, 1 if result == 1 else 2)
    print("DOCTOR_OK_OFFLINE" if not bad else "DOCTOR_ATTENTION")
    return bad


def stop_memory():
    lock = DATA / "mem0/service.lock"
    if not lock.exists():
        return
    with lock.open("rb") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            pass
        # pidfd ties the signal to the verified process, even if a PID is recycled.
        for proc in Path("/proc").glob("[0-9]*"):
            try:
                if proc.stat().st_uid != os.getuid():
                    continue
                with os.fdopen(os.pidfd_open(int(proc.name)), "rb", buffering=0) as pid:
                    args = (proc / "cmdline").read_bytes().split(b"\0")
                    if args[1:4] != [b"-m", b"muse_memory", b"_worker"] or len(args) < 5:
                        continue
                    if not args[4].isdigit() or not (proc / "cwd").samefile(ROOT):
                        continue
                    if not (proc / "fd" / args[4].decode()).samefile(lock):
                        continue
                    signal.pidfd_send_signal(pid.fileno(), signal.SIGTERM)
                    if select.select([pid], [], [], 8)[0]:
                        return
                    sys.exit("BUSY:mem0")
            except (FileNotFoundError, PermissionError, ProcessLookupError):
                continue
        sys.exit("BUSY:unknown memory lock holder")


def uninstall(confirm):
    if not PATHS.exists():
        print("NO_MANAGED_INSTALL")
        return 0
    if not confirm:
        print("PREVIEW: disable wrappers, stop managed services, remove managed venv only. "
              "Keep credentials, records and memory. Add --confirm to apply.")
        return 0
    READY.unlink(missing_ok=True)
    # Reject teardown while watch or dispatch is still using this environment.
    with contextlib.ExitStack() as stack:
        marker = os.open(VENV, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, marker)
        fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not PY.exists() or call("muse_schedule.py", "stop"):
            sys.exit("BUSY:scheduler")
        stop_memory()
        if OWNED.is_file() and OWNED.read_text() == str(ROOT):
            shutil.rmtree(VENV)
        else:
            PATHS.unlink()
    print("UNINSTALL_OK: data retained. Remove only this bridge's Muse hook and cron.")
    return 0


def main():
    parser = argparse.ArgumentParser()
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("setup").add_argument("--install-only", action="store_true")
    actions.add_parser("onboard").add_argument("--rescan", action="store_true")
    actions.add_parser("uninstall").add_argument("--confirm", action="store_true")
    actions.add_parser("doctor")
    actions.add_parser("repair")
    args = parser.parse_args()
    validate()
    if args.action == "doctor":
        return doctor()
    with contextlib.ExitStack() as stack:
        fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "uninstall":
            return uninstall(args.confirm)
        if args.action in ("setup", "repair"):
            install(args.action == "repair")
            if getattr(args, "install_only", False):
                return 0
        if not PY.exists() or not PATHS.exists():
            sys.exit("INSTALL_REQUIRED")
        if args.action == "repair":
            if not bound():
                sys.exit("ONBOARD_REQUIRED: credentials preserved")
            # Refresh running code and rebuild the offline index from current facts.
            if call("muse_schedule.py", "stop"):
                sys.exit("BUSY:scheduler")
            try:
                stop_memory()
            finally:
                if call("muse_schedule.py", "ensure"):
                    print("SCHEDULER_DEGRADED", file=sys.stderr)
            activate()
            return doctor()
        code = call("-u", __file__, "_bind", *(["--rescan"] if getattr(args, "rescan", False) else []))
        if code:
            return code
        activate()
        return 0


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["_bind"]:
            sys.exit(bind("--rescan" in sys.argv))
        sys.exit(main())
    except BlockingIOError:
        sys.exit("MUSE_TOOLS_BUSY")
    except Exception as exc:
        sys.exit(f"MUSE_TOOL_ERROR:{type(exc).__name__}")
