"""Local Beijing-time reminder service. Only sends prewritten owner reminders."""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import uuid

import ilink
import muse_outbox
import muse_notify

TZ = timezone(timedelta(hours=8))
POLL = 5


def root():
    folder = Path(ilink.BRIDGE).resolve() / "reminders"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def owner():
    account = ilink._daemon_load_owner_id()
    if not isinstance(account, str) or not account.strip():
        raise ValueError("OWNER_REQUIRED")
    return account


def connect():
    db = sqlite3.connect(root() / "jobs.sqlite", timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY, owner TEXT, request TEXT, fingerprint TEXT,
        due INTEGER, daily INTEGER, text TEXT, state TEXT, outcome TEXT,
        UNIQUE(owner, request))""")
    return db


def deadline(args, now):
    if args.in_minutes is not None:
        if not 1 <= args.in_minutes <= 5256000:
            raise ValueError("invalid minutes")
        return now + args.in_minutes * 60
    if args.daily:
        clock = datetime.strptime(args.daily, "%H:%M").time()
        dt = datetime.combine(datetime.fromtimestamp(now, TZ).date(), clock, TZ)
        if dt.timestamp() <= now:
            dt += timedelta(days=1)
    else:
        dt = datetime.strptime(args.at, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        if dt.timestamp() <= now:
            raise ValueError("time must be in the future")
    return int(dt.timestamp())


def add(args, text, now):
    who = owner()
    text = text.strip()
    if (not args.key.strip() or not text or len(text) > 1400 or text == "-"
            or ilink._validate_send_text(text) or "[REDACTED]" in ilink._archive_redact(text)):
        raise ValueError("invalid or sensitive reminder")
    fingerprint = hashlib.sha256(json.dumps(
        [args.at, args.daily, args.in_minutes, text]).encode()).hexdigest()
    request = hashlib.sha256(args.key.encode()).hexdigest()
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM jobs WHERE owner=? AND request=?", (who, request)).fetchone()
        if row:
            if row["fingerprint"] != fingerprint:
                raise ValueError("schedule key already used")
            return summary(row)
        ident = uuid.uuid4().hex
        db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?,'waiting',NULL)",
                   (ident, who, request, fingerprint, deadline(args, now), int(bool(args.daily)), text))
        return summary(db.execute("SELECT * FROM jobs WHERE id=?", (ident,)).fetchone())


def summary(row):
    return dict(id=row["id"], due=datetime.fromtimestamp(row["due"], TZ).isoformat(),
                daily=bool(row["daily"]), state=row["state"], outcome=row["outcome"])


def cancel(ident):
    with closing(connect()) as db, db:
        return bool(db.execute("""UPDATE jobs SET state='cancelled',text=NULL
            WHERE id=? AND owner=? AND state='waiting'""", (ident, owner())).rowcount)


@contextmanager
def lock(name):
    with (root() / name).open("a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        yield f


def dispatch(row, interrupted):
    key = f"schedule-{row['id']}-{row['due']}"
    who = row["owner"]
    if not interrupted:
        try:
            if ilink.cmd_proactive(who, row["text"], key=key, kind="reminder") == 0:
                return "accepted"
        except Exception as exc:
            print("SCHEDULE_SEND_ERROR", type(exc).__name__, file=sys.stderr)
    # A process may have died after the server accepted the request. Never
    # reissue that occurrence. Recover via the ledger or a main-chat notice.
    if ilink._check_send_ledger(key) is not None:
        return "accepted"
    if not muse_outbox.lookup(ilink.BRIDGE, who, key):
        muse_outbox.save(ilink.BRIDGE, who, key, "reminder", text=row["text"], reason="unknown")
    return "outbox"


def tick(now=None):
    now = int(time.time()) if now is None else now
    with lock("tick.lock") as guard:
        if not guard:
            return
        who = owner()
        if (root() / "stop").exists():
            return
        try:
            muse_notify.send_closing(ilink.BRIDGE, who, ilink.cmd_proactive, now)
        except Exception as exc:
            print("CLOSING_ERROR", type(exc).__name__, file=sys.stderr)
        with closing(connect()) as db:
            rows = db.execute("""SELECT * FROM jobs WHERE owner=? AND state IN ('waiting','sending')
                               AND due<=? ORDER BY due LIMIT 50""", (who, now)).fetchall()
            for row in rows:
                if owner() != who or (root() / "stop").exists():
                    break
                with db:
                    claimed = db.execute("UPDATE jobs SET state='sending' WHERE id=? AND state=?",
                                         (row["id"], row["state"])).rowcount
                if not claimed:
                    continue
                outcome = dispatch(row, row["state"] == "sending")
                # Collapse offline days to a single catch-up, keeping wall time.
                due = row["due"]
                if row["daily"]:
                    due += ((now - due) // 86400 + 1) * 86400
                with db:
                    db.execute("""UPDATE jobs SET state=?, outcome=?, due=?,
                              text=CASE WHEN daily THEN text ELSE NULL END WHERE id=?""",
                               ("waiting" if row["daily"] else "done", outcome, due, row["id"]))


def worker(fd):
    if not os.path.samestat(os.fstat(fd), (root() / "worker.lock").stat()):
        raise ValueError("invalid worker lock")
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    while not (root() / "stop").exists():
        try:
            tick()
        except Exception as exc:
            print("SCHEDULE_ERROR", type(exc).__name__, file=sys.stderr, flush=True)
        time.sleep(POLL)


def service(action):
    stop = root() / "stop"
    if action == "stop":
        stop.touch(mode=0o600)
        for _ in range(80):
            with lock("worker.lock") as guard:
                if guard:
                    return 0
            time.sleep(.1)
        return 1
    with lock("worker.lock") as guard:
        if action == "status":
            print(json.dumps({"running": not guard, "stopping": stop.exists() and not guard}))
            return int(bool(guard) or stop.exists())
        owner()
        if not guard:
            return int(stop.exists())
        stop.unlink(missing_ok=True)
        with (root() / "worker.log").open("wb") as log:
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "_worker",
                              str(guard.fileno())], pass_fds=(guard.fileno(),), start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log)
    return 0


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="cmd", required=True)
    for action in ("ensure", "stop", "status", "tick", "list"):
        commands.add_parser(action)
    commands.add_parser("_worker").add_argument("fd", type=int)
    commands.add_parser("cancel").add_argument("id")
    create = commands.add_parser("add", help="read fixed reminder text from stdin")
    create.add_argument("--key", required=True)
    when = create.add_mutually_exclusive_group(required=True)
    when.add_argument("--at", metavar="YYYY-MM-DD HH:MM")
    when.add_argument("--daily", metavar="HH:MM")
    when.add_argument("--in-minutes", type=int)
    args = parser.parse_args()
    if args.cmd == "_worker":
        return worker(args.fd)
    if args.cmd == "tick":
        return tick()
    if args.cmd == "add":
        item = add(args, sys.stdin.read(1402), int(time.time()))
        print(json.dumps(item))
        if item["state"] == "waiting":
            return service("ensure")
        return 0
    if args.cmd == "list":
        with closing(connect()) as db:
            rows = db.execute("""SELECT * FROM jobs WHERE owner=? AND state IN ('waiting','sending')
                               ORDER BY due""", (owner(),))
            print(json.dumps([dict(summary(r), text=r["text"]) for r in rows], ensure_ascii=False))
        return 0
    if args.cmd == "cancel":
        if not cancel(args.id):
            print("NOT_WAITING")
            return 1
        print("CANCELLED")
        return 0
    return service(args.cmd)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"SCHEDULE_ERROR:{exc}", file=sys.stderr)
        sys.exit(1)
