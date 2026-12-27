"""Route a claimed batch and optionally supply a bounded cold-start tail."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys

CHAT = re.compile(r"(?:1|在吗|在不在|你好呀?|您好|嗨|哈[喽啰]|早安?|晚安|好[的呀]?|收到|嗯+|哈{2,}|谢谢|测试|hi|hello|ok|ping)[?？!！。~～.]*", re.I)


def route(batch, limit=20):
    msgs = batch.get("msgs")
    if not isinstance(msgs, list) or len(msgs) != 1:
        return "full"
    msg = msgs[0]
    if not isinstance(msg, dict) or msg.get("kind") != "text":
        return "full"
    if any(field.startswith("quoted_") for field in msg):
        return "full"
    text = msg.get("text")
    if isinstance(text, str) and len(text) <= limit and CHAT.fullmatch(text.strip()):
        return "chat"
    return "full"


# Match in descending order. More specific historical or complex requests
# outrank a conversational ending such as “怎么样”.
RESUME = re.compile(r"继续|接着|接上|接续|上次.{0,12}(项目|方案|任务|进度)|resume|continue", re.I)
COMPLEX = re.compile(r"分析|研究|对比|规划|开发|实现|编程|调试|代码|重构|排查|修复|方案|报告|总结|整理|debug|implement|analy[sz]e", re.I)
HISTORY = re.compile(r"之前|以前|刚才|上次|前面|历史|回忆|记得|还记|昨天|前天|上周|说过|提到过|我.{0,4}(喜欢|爱吃|习惯|偏好|名字)|remember|last time|yesterday", re.I)
CASUAL = re.compile(r"聊天|聊聊|开心|难过|无聊|累了|想你|睡了|吃饭了吗|哈哈|你好|在吗|早安|晚安|谢谢|hi\b|hello\b", re.I)


def context_budget(batch):
    """Heuristic upper bound for the full route, measured in Unicode characters."""
    messages = batch.get("msgs")
    if not isinstance(messages, list) or not messages:
        return 0
    if any(not isinstance(m, dict) for m in messages):
        return 0
    text = "\n".join(str(m.get("text", "")) for m in messages)
    if RESUME.search(text):
        return 20000
    if (len(text) > 300 or COMPLEX.search(text)
            or any(m.get("kind") not in ("text", "voice") for m in messages)):
        return 10000
    if HISTORY.search(text) or any(k.startswith("quoted_") for m in messages for k in m):
        return 5000
    if len(messages) == 1 and len(text) <= 40 and CASUAL.search(text):
        return 1000
    return 3000


def today_tail(budget):
    base = Path(os.environ.get("ILINK_DATA_DIR", Path(__file__).resolve().parent / "data"))
    today = datetime.now(timezone(timedelta(hours=8))).date()
    path = base / "raw" / "wechat" / f"{today}.md"
    with path.open("rb") as src:
        src.seek(max(0, src.seek(0, os.SEEK_END) - budget * 4))
        return src.read(budget * 4).decode("utf-8", "ignore")[-budget:]


def describe(batch, *, cold=False, force_full=False):
    try:
        limit = int(os.environ.get("ILINK_FAST_MAX", "20"))
    except ValueError:
        limit = 20
    lane = "full" if force_full else route(batch, limit)
    budget = context_budget(batch) if cold and lane == "full" else 0
    result = {"route": lane, "batch": batch, "context_budget": budget, "context": ""}
    if budget:
        try:
            result["context"] = today_tail(budget)
        except FileNotFoundError:
            pass
        except OSError:
            # The worker has already claimed the batch. Never lose it to an
            # unavailable optional archive or leak local paths into logs.
            result["context_unavailable"] = True
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--cold", action="store_true")
    parser.add_argument("--full", action="store_true")
    args = parser.parse_args()
    print(json.dumps(describe(json.load(sys.stdin), cold=args.cold, force_full=args.full),
                     ensure_ascii=False))
