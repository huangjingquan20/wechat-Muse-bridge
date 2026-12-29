"""Shared notification leases for the Muse agent and local reminder worker."""
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

import muse_outbox
import muse_window

BEIJING = timezone(timedelta(hours=8))
LEASE = 15 * 60
CLOSING_TEXT = "窗口将要关闭，将无法主动发送消息，回一句消息就能续上"


def _db(root):
    path = Path(root) / "muse-notify.sqlite3"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    db = sqlite3.connect(path, timeout=3)
    db.execute("""CREATE TABLE IF NOT EXISTS notices (
        id TEXT PRIMARY KEY, owner TEXT, lease_until REAL, done INTEGER DEFAULT 0,
        recovered_through REAL DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS closing_failures (
        owner TEXT PRIMARY KEY, event_id TEXT NOT NULL)""")
    return db


def _id(owner, action, *identity):
    raw = json.dumps([owner, action, *identity]).encode()
    return hashlib.sha256(raw).hexdigest()[:32]


def _closing(owner, last):
    return dict(id=_id(owner, "closing", last), action="closing",
                channel="wechat", text=CLOSING_TEXT)


def send_closing(root, owner, send, now=None):
    """Lease only this window, never consume an unrelated main-chat notice."""
    stamp = time.time() if now is None else now
    state = muse_window.status(root, owner, now=stamp)
    if state["state"] != "closing":
        return
    last = state["last_inbound"]
    ident = _closing(owner, last)["id"]
    with closing(_db(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not _lease(db, owner, ident, stamp, 0):
            return
    # No DB transaction across network I/O. The normal proactive ledger
    # also reserves this exact key across crashes and cron handoffs.
    current = muse_window.status(root, owner, now=now)
    if current["state"] != "closing" or current["last_inbound"] != last:
        return
    ok = False
    try:
        ok = send(owner, CLOSING_TEXT, key="notice-" + ident, kind="chat") == 0
    finally:
        with closing(_db(root)) as db, db:
            db.execute("UPDATE notices SET done=1 WHERE id=? AND owner=?", (ident, owner))
            if not ok:
                db.execute("INSERT OR REPLACE INTO closing_failures VALUES(?,?)", (owner, ident))


def _lease(db, owner, ident, now, through):
    return db.execute("""INSERT INTO notices (id,owner,lease_until,recovered_through)
        VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET lease_until=excluded.lease_until
        WHERE done=0 AND lease_until<=?""", (ident, owner, now + LEASE, through, now)).rowcount


def _events(db, root, owner, now, checking=""):
    """Only expose metadata. In particular, never put message text in cron logs."""
    items = muse_outbox.pending(root, owner)
    try:
        window = muse_window.status(root, owner, now=now)
    except (OSError, sqlite3.Error):
        # Window estimates are optional for a main-chat failure alert.
        # No other kind of event is safe to emit without current state.
        if not items:
            raise
        window = {"state": "unknown", "last_inbound": 0}
    last, stage = window["last_inbound"], window["state"]
    if last and db.execute("SELECT 1 FROM closing_failures WHERE owner=? AND event_id=?",
                           (owner, _id(owner, "closing", last))).fetchone():
        yield dict(id=_id(owner, "closing_failed", last), action="closing_failed", channel="main"), 0
    if stage == "closing":
        yield _closing(owner, last), 0
    if items:
        ready = []
        for row in items:
            if row["status"] == "sending":
                continue
            item_id = row["id"]
            yield dict(id=_id(owner, "fallback", item_id, row["attempts"]),
                       action="fallback", channel="main", item_id=item_id,
                       kind=row["kind"], status=row["status"], reason=row["reason"]), 0
            if row["updated_at"] < last:
                ready.append(row)
        if ready and stage == "normal":
            # One prompt for the whole backlog. Further inbound messages and
            # partial dismissals must not keep asking about the same items.
            through = max(row["updated_at"] for row in ready)
            seen = db.execute("""SELECT COALESCE(MAX(recovered_through), 0)
                FROM notices WHERE owner=? AND id<>? AND (done=1 OR lease_until>?)""",
                              (owner, checking, now)).fetchone()[0]
            if through > seen:
                yield dict(id=_id(owner, "recovered", through), action="recovered",
                           channel="wechat", count=len(ready),
                           uncertain_count=sum(r["status"] == "uncertain" for r in ready)), through
        return
    if stage not in ("engage", "warn", "risk"):
        return
    if not 8 <= datetime.fromtimestamp(now, BEIJING).hour < 22:
        return
    prompted = db.execute("SELECT 1 FROM notices WHERE id=?",
                          (_id(owner, "engage", last),)).fetchone()
    main = stage == "risk" or (stage == "warn" and prompted)
    yield dict(id=_id(owner, stage, last), action=stage,
               channel="main" if main else "wechat"), 0


def due(root, owner, now=None):
    """Atomically lease new and expired notices, retaining a stable send key."""
    now = time.time() if now is None else now
    result = []
    with closing(_db(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for event, through in _events(db, root, owner, now):
            if _lease(db, owner, event["id"], now, through):
                result.append(event)
    return result


def check(root, owner, event_id, now=None):
    """Re-check the lease and live window immediately before acting."""
    now = time.time() if now is None else now
    with closing(_db(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT 1 FROM notices
            WHERE id=? AND owner=? AND done=0 AND lease_until>?""",
                         (event_id, owner, now)).fetchone()
        if not row:
            return None
        return next((event for event, _ in _events(db, root, owner, now, event_id)
                     if event["id"] == event_id), None)


def ack(root, owner, event_id):
    with closing(_db(root)) as db, db:
        return bool(db.execute("UPDATE notices SET done=1 WHERE owner=? AND id=?",
                               (owner, event_id)).rowcount)


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("due")
    for name in ("check", "ack"):
        commands.add_parser(name).add_argument("id")
    args = parser.parse_args()
    root = Path(os.environ.get("ILINK_DATA_DIR", Path(__file__).resolve().parent / "data"))
    path = root / "owner.json"
    if not path.exists():
        return 0 if args.command == "due" else 1
    owner = json.loads(path.read_text(encoding="utf8")).get("owner_id")
    if not isinstance(owner, str) or not owner.strip():
        raise ValueError("missing primary owner")
    if args.command == "due":
        for event in due(root, owner):
            print("DUE:muse-notify:" + json.dumps(event, separators=(",", ":")))
    elif args.command == "check":
        event = check(root, owner, args.id)
        if not event:
            return 1
        print(json.dumps(event))
    elif not ack(root, owner, args.id):
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, AttributeError, sqlite3.Error) as exc:
        print(f"NOTIFY_ERROR:{type(exc).__name__}", file=sys.stderr)
        sys.exit(2)
