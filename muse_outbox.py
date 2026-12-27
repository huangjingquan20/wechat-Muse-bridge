"""Private, owner-scoped storage for failed proactive messages.

No network calls or background retries. A claim requires a new owner decision.
Retired messages retain only bookkeeping needed to deduplicate the original key.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import uuid


_BEIJING = timezone(timedelta(hours=8))
_LEASE = 1800
_MAX_FILE = 100 * 1024 * 1024
_KINDS = {"digest", "reminder", "task", "alert", "chat", "file"}
_SECRET = re.compile(
    r"密码|口令|验证码|校验码|密钥|令牌|私钥|助记词|授权码|动态码|"
    r"pass(?:word|wd|code)|api[ _-]?key|secret|token|bearer|cookie\s*[:=]|"
    r"private key|verification[ _-]*code|authorization|\botp\b|^\s*\d{4,8}\s*$|"
    r"sk-[a-z0-9_-]{8,}|gh[pousr]_[a-z0-9]{12,}|github_pat_", re.I | re.M)


def _hash(value):
    return hashlib.sha256(str(value).encode()).hexdigest()


def _day(now):
    return datetime.fromtimestamp(now, _BEIJING).date().isoformat()


@contextmanager
def _store(root, owner):
    if not isinstance(owner, str) or not owner.strip():
        raise ValueError("missing outbox owner")
    folder = Path(root).resolve() / "outbox"
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    dbpath = folder / "index.sqlite"
    if folder.is_symlink() or dbpath.is_symlink():
        raise ValueError("unsafe outbox location")
    folder.chmod(0o700)
    with closing(sqlite3.connect(dbpath, timeout=10)) as db:
        dbpath.chmod(0o600)
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS items (
            id TEXT PRIMARY KEY, owner TEXT NOT NULL, source TEXT NOT NULL,
            kind TEXT, text TEXT, filename TEXT, media_type INTEGER, playtime_ms INTEGER,
            reason TEXT, created_at REAL, edition TEXT, day TEXT, status TEXT,
            attempts INTEGER DEFAULT 0, updated_at REAL, UNIQUE(owner, source))""")
        with db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            db.execute("""UPDATE items SET status='uncertain', reason='unknown', updated_at=?
                          WHERE owner=? AND status='sending' AND updated_at<=?""",
                       (now, owner, now - _LEASE))
            _retire(db, owner, "expired", "kind='digest' AND day<>?", _day(now))
            yield db, folder, now


def _retire(db, owner, status, condition, *args):
    # Only text digests are replaced automatically. Claimed items are protected.
    return db.execute(f"""UPDATE items SET status=?, text=NULL, filename=NULL,
                          reason=NULL, edition=NULL WHERE owner=?
                          AND status IN ('pending','uncertain') AND {condition}""",
                      (status, owner, *args)).rowcount


def _snapshot(folder, item_id, path):
    src = Path(path)
    if src.is_symlink() or not src.is_file() or src.name.lower() in (
            ".env", "session.json", "contacts.json", "owner.json", "auth"):
        raise ValueError("unsafe attachment")
    dest = folder / item_id
    dest.mkdir(mode=0o700)
    target = dest / src.name
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(src, flags), "rb") as incoming:
            info = os.fstat(incoming.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_FILE:
                raise ValueError("invalid attachment")
            with target.open("xb") as out:
                target.chmod(0o600)
                total = 0
                while chunk := incoming.read(1024 * 1024):
                    total += len(chunk)
                    if total > _MAX_FILE:
                        raise ValueError("attachment too large")
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
        return src.name
    except BaseException:
        target.unlink(missing_ok=True)
        dest.rmdir()
        raise


def _attachment(folder, row):
    name = row["filename"]
    if name is None:
        return None
    directory = folder / row["id"]
    target = directory / name
    if (not re.fullmatch("[0-9a-f]{32}", row["id"]) or directory.is_symlink()
            or Path(name).name != name or name in ("", ".", "..") or target.is_symlink()):
        raise ValueError("unsafe outbox attachment")
    return target


def _entry(folder, row):
    entry = {k: row[k] for k in ("id", "owner", "kind", "text", "media_type",
                                 "playtime_ms", "reason", "created_at", "updated_at",
                                 "status", "attempts")}
    target = _attachment(folder, row)
    entry["path"] = str(target) if target else None
    return entry


def lookup(root, owner, key):
    if not key:
        return None
    with _store(root, owner) as (db, _, _):
        row = db.execute("SELECT id FROM items WHERE owner=? AND source=?",
                         (owner, _hash(key))).fetchone()
        return row["id"] if row else None


def save(root, owner, key, kind, text=None, path=None, media_type=None, playtime_ms=0,
         reason="failed", digest_id=None):
    """Keep one Beijing-day digest edition. Share digest_id across its segments."""
    if kind == "chat":
        return None
    if kind not in _KINDS or (path is not None and kind == "digest"):
        raise ValueError("invalid outbox kind or attachment")
    source = _hash(key or uuid.uuid4().hex)
    item_id = uuid.uuid4().hex
    edition = _hash(digest_id or source) if kind == "digest" else None
    if text and _SECRET.search(text):
        text = "[REDACTED]"
    if reason not in ("window_closed", "unknown", "no_context", "upload_failed",
                      "token_expired", "failed", "uncertain", "timeout"):
        reason = "failed"
    status = "uncertain" if reason in ("unknown", "uncertain", "timeout") else "pending"
    with _store(root, owner) as (db, folder, now):
        row = db.execute("SELECT id FROM items WHERE owner=? AND source=?",
                         (owner, source)).fetchone()
        if row:
            return row["id"]
        if path is None and not text:
            raise ValueError("empty outbox item")
        if edition:
            _retire(db, owner, "replaced", "kind='digest' AND edition<>?", edition)
        db.execute("""INSERT INTO items
                    (id, owner, source, kind, text, media_type, playtime_ms, reason,
                     created_at, updated_at, edition, day, status)
                     VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (item_id, owner, source, kind, text, media_type, playtime_ms, reason,
                    now, now, edition, _day(now), status))
        if path is not None:
            filename = _snapshot(folder, item_id, path)
            db.execute("UPDATE items SET filename=? WHERE id=?", (filename, item_id))
        return item_id


def pending(root, owner):
    with _store(root, owner) as (db, folder, _):
        return [_entry(folder, row) for row in db.execute(
            """SELECT * FROM items WHERE owner=? AND status IN ('pending','uncertain','sending')
               ORDER BY created_at, rowid""", (owner,))]


def claim(root, owner, item_id):
    """Only call after explicit owner confirmation. Never issue an automatic retry."""
    with _store(root, owner) as (db, folder, now):
        changed = db.execute("""UPDATE items SET status='sending', attempts=attempts+1,
                              updated_at=? WHERE owner=? AND id=?
                              AND status IN ('pending','uncertain')""",
                             (now, owner, item_id)).rowcount
        if not changed:
            return None
        row = db.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        return _entry(folder, row)


def _resolve(root, owner, item_id, status, attempts=None):
    with _store(root, owner) as (db, folder, now):
        row = db.execute("SELECT * FROM items WHERE owner=? AND id=?",
                         (owner, item_id)).fetchone()
        if not row or (attempts is not None and attempts != row["attempts"]):
            return False
        if status == "dismissed":
            if row["status"] not in ("pending", "uncertain"):
                return False
        elif row["status"] != "sending":
            return False
        if status == "uncertain":
            db.execute("""UPDATE items SET status='uncertain', reason='unknown', updated_at=?
                          WHERE id=?""", (now, item_id))
            return True
        target = _attachment(folder, row)
        db.execute("""UPDATE items SET status=?, text=NULL, filename=NULL, reason=NULL,
                      edition=NULL WHERE id=?""", (status, item_id))
    if target:
        target.unlink(missing_ok=True)
        if target.parent.exists():
            target.parent.rmdir()
    return True


def finish(root, owner, item_id, success, attempts=None):
    return _resolve(root, owner, item_id, "sent" if success else "uncertain", attempts)


def dismiss(root, owner, item_id):
    return _resolve(root, owner, item_id, "dismissed")
