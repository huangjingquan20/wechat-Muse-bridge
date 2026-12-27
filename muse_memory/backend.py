"""The only process allowed to open embedded Qdrant."""
import hashlib
import os
import re
import uuid
from unittest.mock import patch
from . import keyword

MODEL = "BAAI/bge-small-zh-v1.5"
SENSITIVE = re.compile(
    r"密码|口令|验证码|密钥|令牌|私钥|授权码|助记词|动态码|"
    r"pass(?:word|wd|code)|api[ _-]?key|secret|token|bearer|cookie|"
    r"private key|verification code|\botp\b|\bsk-[\w-]{10,}|\b\d{4,8}\b|"
    r"[A-Za-z0-9_+/=-]{28,}", re.I
)


def model(root, *, prepare=False):
    os.environ.update(MEM0_TELEMETRY="false", HF_HUB_DISABLE_TELEMETRY="1",
                      MEM0_DIR=str(root / "meta"), FASTEMBED_CACHE_PATH=str(root / "cache"))
    if not prepare:
        os.environ["HF_HUB_OFFLINE"] = "1"
    from fastembed import TextEmbedding
    encoder = TextEmbedding(model_name=MODEL, local_files_only=not prepare, threads=2)
    if len(next(encoder.embed("预热"))) != 512:
        raise RuntimeError("unexpected embedding size")
    return encoder


def open_memory(root):
    encoder = model(root)
    from mem0.memory import main

    # mem0 1.0.1 still constructs an LLM for infer=False. Disable it at
    # initialization and inject the prewarmed, offline-only ONNX encoder.
    class OfflineEncoder:
        def embed(self, text, memory_action=None):
            return next(encoder.embed(text)).tolist()

    # Even disabled telemetry in this version creates a PostHog client
    # for every event. Keep this change confined to the dedicated process.
    main.capture_event = lambda *args, **kwargs: None
    with patch.object(main.LlmFactory, "create", return_value=None), \
            patch.object(main.EmbedderFactory, "create", return_value=OfflineEncoder()):
        return main.Memory.from_config({
            "history_db_path": str(root / "history.sqlite"),
            "vector_store": {"provider": "qdrant", "config": {
                "path": str(root / "qdrant"), "collection_name": "muse_facts",
                "embedding_model_dims": 512, "on_disk": True}},
        })


def validate_text(text):
    text = text.strip()
    if not text or len(text) > 512 or SENSITIVE.search(text):
        raise ValueError("unsafe or invalid text")
    return text


def execute(db, root, action, payload):
    if action == "health":
        return {"ready": True, "model": MODEL}
    user = keyword.owner_key(root)
    if action == "delete":
        key = str(uuid.UUID(payload["id"]))
        if (db.get(key) or {}).get("user_id") != user:
            raise ValueError("unknown fact")
        keyword.remove(root, user, key)
        db.delete(key)
        return {"deleted": key}
    text = validate_text(payload["text"])
    if action == "search":
        return db.search(text, user_id=user, limit=5, threshold=0.6, rerank=False)
    if action != "add":
        raise ValueError("invalid action")
    meta = {"fingerprint": hashlib.sha256(text.encode()).hexdigest()}
    matches, _ = db.vector_store.list(filters={"user_id": user, **meta}, limit=1)
    old = payload.get("supersedes")
    if old:
        old = str(uuid.UUID(old))
        previous = db.get(old)
        if previous is None and matches and matches[0].payload.get("supersedes") == old:
            keyword.replace(root, user, matches[0].id, text, old)
            return {"id": matches[0].id}
        if not previous or previous.get("user_id") != user:
            raise ValueError("unknown fact")
        meta["supersedes"] = old
    if matches:
        key = matches[0].id
    else:
        key = db.add(text, user_id=user, metadata=meta, infer=False)["results"][0]["id"]
    keyword.replace(root, user, key, text, old)
    if old and old != key:
        db.delete(old)
    return {"id": key}
