"""Atomic Muse worker handoff. The shared queue lock never spans network calls."""
import argparse
import contextlib
import io
import json
import math
import os
from pathlib import Path
import secrets
import sys
import time

import ilink
import muse_route


class QueueError(Exception):
    pass


def _ms():
    return time.time_ns() // 1_000_000


def _write(path, data):
    ilink._atomic_write(str(path), lambda f: json.dump(data, f, ensure_ascii=False))


def _read(path):
    if not path.exists():
        return {"msgs": []}
    data = json.loads(path.read_text(encoding="utf8"))
    if (not isinstance(data, dict) or not isinstance(data.get("msgs"), list)
            or not all(isinstance(m, dict) for m in data["msgs"])):
        raise QueueError("QUEUE_INVALID")
    return data


def _combine(first, second):
    # A crash after writing the destination but before deleting the source
    # leaves overlapping batches. Keep all parts of a multi-item message.
    def identity(m):
        return m.get("from_user_id"), str(m.get("message_id"))
    seen = {identity(m) for m in first if m.get("message_id") is not None}
    return first + [m for m in second if identity(m) not in seen]


class Queue:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.pending = self.root / "ilink-pending.json"
        self.processing = self.root / "ilink-processing.json"
        self.history = self.root / "reply-latency.json"

    def lock(self):
        if ilink.fcntl is None:
            raise QueueError("QUEUE_REQUIRES_FLOCK")
        return ilink._queue_lock(self.root)

    def _remove(self, path):
        path.unlink()
        ilink._fsync_dir(str(self.root))

    def _owned(self, claim):
        batch = _read(self.processing)
        if not claim or batch.get("_worker", {}).get("claim") != claim:
            raise QueueError("CLAIM_LOST")
        return batch

    def recover(self):
        with self.lock():
            if not self.processing.exists():
                return False
            st = self.processing.stat()
            if time.time() - max(st.st_ctime, st.st_mtime) < 600:
                return False
            old, new = _read(self.processing), _read(self.pending)
            _write(self.pending, {"msgs": _combine(old["msgs"], new["msgs"])})
            self._remove(self.processing)
            return True

    def claim(self, warm=False, force_full=False):
        with self.lock():
            if self.processing.exists():
                raise QueueError("QUEUE_BUSY")
            batch = _read(self.pending)
            if not batch["msgs"]:
                raise QueueError("QUEUE_EMPTY")
            # Never mix two people's text in one context, even on legacy
            # allowlists with several accounts. Preserve arrival order.
            messages = batch["msgs"]
            owner = messages[0].get("from_user_id")
            if not owner or owner not in ilink.load_owner_ids():
                raise QueueError("OWNER_MISMATCH")
            split = next((i for i, m in enumerate(messages)
                          if m.get("from_user_id") != owner), len(messages))
            batch["msgs"] = messages[:split]
            now = _ms()
            token = secrets.token_hex(16)
            batch["_worker"] = dict(claim=token, warm=warm, started=now, merges=0,
                                    queued=max(0, now - self.pending.stat().st_mtime_ns // 1_000_000),
                                    context=0, merge=0, bubbles=0)
            _write(self.processing, batch)
            if split < len(messages):
                _write(self.pending, {"msgs": messages[split:]})
            else:
                self._remove(self.pending)
        return self.describe(token, batch, force_full)

    def describe(self, claim, batch, force_full=False):
        start = _ms()
        msgs = batch["msgs"]
        # Do not expose upload/download credentials to the model.
        visible = [{k: v for k, v in m.items() if k not in ("context_token", "media_item")}
                   for m in msgs]
        result = muse_route.describe({"msgs": visible}, cold=not batch["_worker"]["warm"],
                                     force_full=force_full)
        elapsed = max(0, _ms() - start)
        with self.lock():
            current = self._owned(claim)
            meta = current["_worker"]
            meta["context"] += elapsed
            meta["mode"] = ("fast" if result["route"] == "chat" else
                            "warm" if meta["warm"] else "cold")
            _write(self.processing, current)
        return dict(result, claim=claim, merges=meta["merges"])

    def touch(self, claim):
        with self.lock():
            self._owned(claim)
            os.utime(self.processing, None)

    def _merge(self, batch):
        meta = batch["_worker"]
        if meta["merges"] >= 3 or meta.get("sending") or meta["bubbles"]:
            return False
        start = _ms()
        pending = _read(self.pending)["msgs"]
        if not pending:
            return False
        sender = batch["msgs"][0].get("from_user_id")
        if any(m.get("from_user_id") != sender for m in pending):
            return False
        latest = _combine(batch["msgs"], pending)
        changed = len(latest) > len(batch["msgs"])
        if changed:
            batch["msgs"] = latest
            meta["merges"] += 1
            meta["merge"] += max(0, _ms() - start)
            _write(self.processing, batch)
        self._remove(self.pending)
        return changed

    def recheck(self, claim, force_full=False):
        with self.lock():
            batch = self._owned(claim)
            if batch["_worker"].get("sending"):
                raise QueueError("SEND_BUSY")
            changed = self._merge(batch)
            os.utime(self.processing, None)
        if not changed and not force_full:
            return {"merged": False, "merges": batch["_worker"]["merges"]}
        return dict(self.describe(claim, batch, force_full), merged=changed)

    def send(self, claim, text, bubble=None):
        # Reserve the first bubble and perform the last recheck atomically.
        if ilink._validate_send_text(text):
            raise QueueError("INVALID_TEXT")
        with self.lock():
            batch = self._owned(claim)
            meta = batch["_worker"]
            if meta.get("sending"):
                raise QueueError("SEND_BUSY")
            if meta.get("failed"):
                raise QueueError("CHECK_PREVIOUS_DELIVERY")
            if not meta.get("mode"):
                raise QueueError("CLAIM_NOT_READY")
            if (bubble or 1) != meta["bubbles"] + 1:
                raise QueueError("BUBBLE_OUT_OF_ORDER")
            changed = self._merge(batch)
            if not changed:
                first, last = batch["msgs"][0], batch["msgs"][-1]
                owner = first.get("from_user_id")
                if (not owner or owner not in ilink.load_owner_ids()
                        or any(m.get("from_user_id") != owner for m in batch["msgs"])):
                    raise QueueError("OWNER_MISMATCH")
                if first.get("message_id") is None:
                    raise QueueError("MISSING_MESSAGE_ID")
                key = str(first["message_id"]) + (f"-{bubble}" if bubble else "")
                meta["sending"] = True
                _write(self.processing, batch)
        if changed:
            print(json.dumps(dict(self.describe(claim, batch), merged=True), ensure_ascii=False))
            return 3
        start = _ms()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = ilink.cmd_send(owner, last.get("context_token"), text, key=key)
        end = _ms()
        with self.lock():
            current = self._owned(claim)
            meta = current["_worker"]
            meta.pop("sending")
            meta["failed"] = bool(code)
            if not code:
                meta["bubbles"] += 1
            _write(self.processing, current)
            if (bubble or 1) == 1 and "SEND_ALREADY_SENT" not in output.getvalue():
                try:
                    self._record(meta, start, end, code == 0)
                except (OSError, ValueError, TypeError, QueueError):
                    print("LATENCY_WRITE_FAILED", file=sys.stderr)
        print(output.getvalue(), end="")
        return code

    def finish(self, claim, handled=False):
        with self.lock():
            meta = self._owned(claim)["_worker"]
            if meta.get("sending") or (not handled and (not meta["bubbles"] or meta.get("failed"))):
                raise QueueError("NOT_CONFIRMED")
            self._remove(self.processing)

    def _rows(self):
        if not self.history.exists():
            return []
        rows = json.loads(self.history.read_text(encoding="utf8"))
        if not isinstance(rows, list):
            raise QueueError("LATENCY_INVALID")
        return rows[-500:]

    def _record(self, meta, start, end, ok):
        rows = self._rows()
        work = max(0, start - meta["started"] - meta["merge"] - meta["context"])
        rows.append(dict(mode=meta["mode"], ok=ok, queue=meta["queued"],
                         merge=meta["merge"], context=meta["context"], processing=work,
                         send=max(0, end-start), total=max(0, end-meta["started"])+meta["queued"]))
        _write(self.history, rows[-500:])

    def latency(self):
        with self.lock():
            rows = self._rows()
        result = {"count": len(rows), "unit": "ms"}
        for mode in ("cold", "warm", "fast"):
            group = [r for r in rows if r["mode"] == mode]
            success = [r for r in group if r["ok"]]
            summary = {"count": len(group), "failed": len(group)-len(success)}
            if success:
                for field in ("queue", "merge", "context", "processing", "send", "total"):
                    values = sorted(r[field] for r in success)
                    summary[field] = {f"p{q}": values[math.ceil(len(values)*q/100)-1]
                                      for q in (50, 95)}
            result[mode] = summary
        return result


def main():
    parser = argparse.ArgumentParser()
    subs = parser.add_subparsers(dest="cmd", required=True)
    for name in ("claim", "touch", "recheck", "send", "finish", "recover", "latency"):
        sub = subs.add_parser(name)
        if name in ("touch", "recheck", "send", "finish"):
            sub.add_argument("claim")
        if name == "claim":
            sub.add_argument("--warm", action="store_true")
        if name in ("claim", "recheck"):
            sub.add_argument("--force-full", action="store_true")
        if name == "send":
            sub.add_argument("--bubble", type=int, choices=(1, 2, 3))
        if name == "finish":
            sub.add_argument("--handled", action="store_true")
    args = vars(parser.parse_args())
    cmd = args.pop("cmd")
    q = Queue(ilink._hook_state_dir())
    if cmd == "send":
        return q.send(**args, text=sys.stdin.read())
    result = getattr(q, cmd)(**args)
    if cmd == "recover":
        if result:
            print("RECOVERED")
    elif result is not None:
        print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except QueueError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, ilink.OwnerConfigError) as exc:
        print(f"QUEUE_ERROR:{type(exc).__name__}", file=sys.stderr)
        sys.exit(2)
