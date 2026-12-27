"""Run from the bridge directory with python3 -m muse_memory."""
import argparse
import hmac
import http.client
import json
import logging
import os
from pathlib import Path
import secrets
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

from . import keyword
from .backend import execute, model, open_memory, SENSITIVE, validate_text

BASE = Path(__file__).resolve().parent.parent
ROOT = Path(os.getenv("ILINK_DATA_DIR", BASE / "data")).resolve() / "mem0"
ADDRESS = ("127.0.0.1", 8765)


class Handler(BaseHTTPRequestHandler):
    timeout = 3

    def log_message(self, *args):
        pass  # No request logs, including malformed URLs.

    def do_POST(self):
        auth = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(auth, self.server.secret.encode()):
            self.send_error(403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                raise ValueError
            payload = json.loads(self.rfile.read(length))
            value = execute(self.server.db, self.server.root, self.path[1:], payload)
            data = json.dumps(value, ensure_ascii=False).encode()
        except (ValueError, TypeError, KeyError, AttributeError):
            self.send_error(400)
            return
        except Exception:
            self.send_error(503)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def serve():
    # Some vendor debug/error logs include fact text or full vector payloads.
    logging.disable(logging.CRITICAL)
    with HTTPServer(ADDRESS, Handler) as server:
        server.root = ROOT
        server.secret = secrets.token_hex(32)
        server.db = open_memory(ROOT)
        keyword.rebuild(ROOT, server.db.vector_store, SENSITIVE)
        (ROOT / "auth").write_text(server.secret, encoding="ascii")
        try:
            server.serve_forever()
        finally:
            server.db.vector_store.client.close()
            server.db._telemetry_vector_store.client.close()
            server.db.db.connection.close()


def ensure(background):
    import fcntl
    if not (ROOT / "prepared").is_file():
        raise RuntimeError("run prepare before ensure")
    with (ROOT / "service.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if not background:
            serve()
            return
        # Inherit this very lock across exec, including model warmup.
        with (ROOT / "startup.log").open("wb") as log:
            subprocess.Popen([sys.executable, "-m", "muse_memory", "_worker", str(lock.fileno())],
                             start_new_session=True, pass_fds=(lock.fileno(),),
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log)


def request(action, payload, *, root=ROOT, address=ADDRESS):
    secret = (root / "auth").read_text(encoding="ascii")
    conn = http.client.HTTPConnection(*address, timeout=1 if action == "search" else 5)
    try:
        conn.request("POST", "/" + action, json.dumps(payload).encode(),
                     {"Authorization": secret, "Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}")
        return json.load(response)
    finally:
        conn.close()


def search(payload, root):
    text = validate_text(payload["text"])
    owner = keyword.owner_key(root)
    try:
        result = request("search", payload, root=root)
    except (OSError, http.client.HTTPException, RuntimeError, ValueError):
        reason = "unavailable"
    else:
        if result.get("results"):
            if keyword.owner_key(root) != owner:
                raise ValueError("owner changed")
            return result
        reason = "empty"
    rows = keyword.search(root, owner, text)
    if keyword.owner_key(root) != owner:
        raise ValueError("owner changed")
    return {"results": rows, "source": "keyword", "reason": reason}


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("prepare", "health", "ensure", "serve", "search"):
        commands.add_parser(name)
    commands.add_parser("add").add_argument("--supersedes")
    commands.add_parser("delete").add_argument("id")
    commands.add_parser("_worker").add_argument("fd", type=int)
    args = parser.parse_args()
    os.umask(0o077)
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.action == "prepare":
        model(ROOT, prepare=True)
        (ROOT / "prepared").touch()
        print("MODEL_READY")
    elif args.action in ("ensure", "serve"):
        ensure(args.action == "ensure")
    elif args.action == "_worker":
        # Validate the inherited descriptor before opening the database.
        import fcntl
        if not os.path.samestat(os.fstat(args.fd), (ROOT / "service.lock").stat()):
            raise RuntimeError("invalid service lock")
        fcntl.flock(args.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        serve()
    else:
        payload = vars(args)
        if args.action in ("add", "search"):
            payload["text"] = sys.stdin.read(514)
        result = search(payload, ROOT) if args.action == "search" else request(args.action, payload)
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"MEMORY_ERROR {type(exc).__name__}: use Muse main memory", file=sys.stderr)
        sys.exit(1)
