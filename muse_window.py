"""Local estimate of each owner's WeChat push window.

Only call inbound for a genuine, allowlisted user message. The advisory
thresholds never prove that the server will accept or reject a push.
"""
import math
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def _db(root):
    path = Path(root) / "wechat-window.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # The poller, cron and individual send commands run in separate processes.
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    db = sqlite3.connect(path, timeout=3)
    try:
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS windows (
                owner TEXT PRIMARY KEY, last_inbound REAL NOT NULL DEFAULT 0,
                closed INTEGER NOT NULL DEFAULT 0, recovered_at REAL NOT NULL DEFAULT 0
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS seen (
                owner TEXT, message_id TEXT, PRIMARY KEY(owner, message_id)
            ) WITHOUT ROWID""")
            yield db
    finally:
        db.close()


def _read(db, owner):
    return db.execute(
        "SELECT last_inbound, closed, recovered_at FROM windows WHERE owner=?",
        (owner,),
    ).fetchone() or (0, False, 0)


def inbound(root, owner, msg_id, timestamp=None):
    """Record a fresh inbound once. Accept Unix seconds or milliseconds."""
    if not owner or msg_id is None or not str(msg_id).strip():
        return False
    try:
        stamp = time.time() if timestamp is None else float(timestamp)
    except (TypeError, ValueError, OverflowError):
        return False
    if stamp >= 1e11:
        stamp /= 1000
    if not math.isfinite(stamp) or stamp <= 0 or stamp > time.time() + 300:
        return False
    with _db(root) as db:
        # The first write takes the SQLite writer lock before reading state.
        inserted = db.execute("INSERT OR IGNORE INTO seen VALUES (?, ?)",
                              (owner, str(msg_id)))
        if not inserted.rowcount:
            return False
        last, closed, recovered = _read(db, owner)
        if stamp <= last:
            return False
        if closed or (last and stamp - last >= 86400):
            recovered = stamp
        db.execute("INSERT OR REPLACE INTO windows VALUES (?, ?, 0, ?)",
                   (owner, stamp, recovered))
        return True


def rejected(root, owner, since):
    """Close after explicit rejection only if the pre-send snapshot still holds."""
    if not owner:
        return False
    with _db(root) as db:
        db.execute("INSERT OR IGNORE INTO windows (owner) VALUES (?)", (owner,))
        changed = db.execute(
            "UPDATE windows SET closed=1 WHERE owner=? AND last_inbound=? AND closed=0",
            (owner, since),
        )
        return bool(changed.rowcount)


def closing_seconds():
    """Default to 23 hours. Optional margin for accounts with earlier cutoffs."""
    try:
        lead = int(os.environ.get("ILINK_CLOSING_LEAD_MINUTES", "0"))
    except ValueError:
        lead = 0
    return 23 * 3600 - (lead if 0 <= lead <= 30 else 0) * 60


def status(root, owner, now=None):
    """Return advisory state and the latest recovery event, without sending."""
    with _db(root) as db:
        last, closed, recovered = _read(db, owner)
    now = time.time() if now is None else now
    age = max(0, now - last) / 3600 if last else None
    if closed:
        state = "closed"
    elif age is None:
        state = "unknown"
    elif age >= 24:
        state = "risk"
    elif now - last >= closing_seconds():
        state = "closing"
    elif age >= 22:
        state = "warn"
    elif age >= 18:
        state = "engage"
    else:
        state = "normal"
    return dict(state=state, last_inbound=last, age_hours=age, recovered_at=recovered)
