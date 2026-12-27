"""Private mirror of active facts, readable without the embedding service."""
from contextlib import closing, contextmanager
import hashlib
import heapq
import json
import math
import os
import re
import sqlite3
import unicodedata


def owner_key(root):
    owner = json.loads((root.parent / "owner.json").read_text(encoding="utf8"))["owner_id"]
    if not isinstance(owner, str) or not owner.strip():
        raise ValueError("no bound owner")
    return hashlib.sha256(owner.encode()).hexdigest()


@contextmanager
def _index(root):
    path = root / "keyword.sqlite"
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS facts (
                    owner TEXT, id TEXT, fact TEXT, PRIMARY KEY(owner,id))""")
        yield db


def replace(root, owner, key, text, old=None):
    with _index(root) as db:
        if old and old != key:
            db.execute("DELETE FROM facts WHERE owner=? AND id=?", (owner, old))
        db.execute("INSERT OR REPLACE INTO facts VALUES(?,?,?)", (owner, key, text))


def remove(root, owner, key):
    with _index(root) as db:
        db.execute("DELETE FROM facts WHERE owner=? AND id=?", (owner, key))


def rebuild(root, store, sensitive):
    """On server startup backfill existing owners from live vectors, never history."""
    offset = None
    with _index(root) as db:
        db.execute("DELETE FROM facts")
        while True:
            page, offset = store.client.scroll(
                collection_name=store.collection_name, offset=offset, limit=256,
                with_vectors=False, with_payload=["data", "user_id"])
            for point in page:
                payload = point.payload or {}
                owner, text = payload.get("user_id"), payload.get("data")
                if (owner and isinstance(text, str) and 0 < len(text) <= 512
                        and not sensitive.search(text)):
                    db.execute("INSERT INTO facts VALUES(?,?,?)", (owner, str(point.id), text))
            if offset is None:
                break


def _normalize(text):
    return unicodedata.normalize("NFKC", text).casefold()


def _terms(text):
    words = set()
    for part in re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+", text):
        if len(part) > 1 and part[0] >= "\u3400":
            words.update(part[i:i+2] for i in range(len(part) - 1))
        else:
            words.add(part)
    return words - {"什么", "之前", "我的", "我想", "记得", "是不是", "the", "is", "my", "what"}


def search(root, owner, text):
    """Rank Chinese bigrams and Latin words. Only return positive matches."""
    query = _normalize(text)
    wanted = _terms(query)

    def matches(rows):
        for key, fact in rows:
            normalized = _normalize(fact)
            terms = _terms(normalized)
            hit = len(wanted & terms)
            if query in normalized or hit:
                score = 1.0 if query in normalized else hit / math.sqrt(len(wanted) * len(terms))
                yield score, key, fact

    if not (root / "keyword.sqlite").exists():
        return []
    with _index(root) as db:
        rows = db.execute("SELECT id,fact FROM facts WHERE owner=?", (owner,))
        return [{"id": key, "memory": fact, "score": score}
                for score, key, fact in heapq.nlargest(5, matches(rows))]
