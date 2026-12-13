"""Grok Bot 来源适配器：读取其 sand-client-persistence 的 blob 存储（只读）。

数据格式（*.blob，JSON）：
{"schemaVersion": 1, "value": {"entries": [...], "persistedAt": ...}}
条目 kind：
- "send-message"：Agent 对外发出的回复，message={"type":"text","content":...}；
- "message"：role="assistant" 且 isStreaming=false 的完成消息；
- 其余（user/user-attachment/voice-call/event 等）不作为回复上报。

同一会话文件内按条目 id 和正文去重。回看窗口外的历史不参与去重。
"""
from __future__ import annotations

import hashlib
from collections import Counter
import json
import time
from pathlib import Path

from .base import SourceAdapter, SourceReply

DEFAULT_ROOT = (Path.home() / "Library" / "Application Support" / "Grok Bot"
                / "sand-client-persistence")


def resolve_grok_voice_transcript(matches: list[dict], *, root: Path | None = None) -> dict | None:
    """Pick the visible transcript when two matches are copies of one voiced reply."""
    if len(matches) != 2 or any(item.get("source") != "grok" for item in matches):
        return None
    thread_id = matches[0].get("thread_id")
    if not isinstance(thread_id, str) or thread_id != matches[1].get("thread_id"):
        return None
    source, _, blob_name = thread_id.partition("/")
    if source != "grok" or Path(blob_name).name != blob_name or not blob_name.endswith(".blob"):
        return None
    by_turn = {item.get("turn_id"): item for item in matches}
    if len(by_turn) != 2 or not all(isinstance(turn, str) and turn for turn in by_turn):
        return None

    blob = (root if root is not None else DEFAULT_ROOT) / blob_name
    try:
        if blob.is_symlink():
            return None
        data = json.loads(blob.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    value = data.get("value") if isinstance(data, dict) else None
    entries = value.get("entries") if isinstance(value, dict) else None
    if not isinstance(entries, list):
        return None
    pair = [e for e in entries if isinstance(e, dict)
            and isinstance(e.get("id"), str) and e["id"] in by_turn]
    if len(pair) != 2 or {e["id"] for e in pair} != by_turn.keys():
        return None
    for entry in pair:
        message = entry.get("message")
        if (entry.get("kind") != "send-message" or not isinstance(message, dict)
                or message.get("type") != "text" or not isinstance(message.get("content"), str)
                or message["content"].strip() != by_turn[entry["id"]].get("text")
                or type(entry.get("seq")) is not int or type(entry.get("timestampMs")) is not int):
            return None

    voice, transcript = sorted(pair, key=lambda entry: entry["seq"])
    request_id = voice.get("requestId")
    gap_ms = transcript["timestampMs"] - voice["timestampMs"]
    if (voice["seq"] < 0 or transcript["seq"] != voice["seq"] + 1
            or voice["timestampMs"] <= 0 or not 0 < gap_ms <= 5000
            or not isinstance(request_id, str) or not request_id.strip()
            or transcript.get("requestId") != request_id
            or voice["message"].get("voice_memo") is not True
            or transcript["message"].get("voice_memo") not in (None, False)):
        return None

    body = "".join(voice["message"]["content"].split())
    written = "".join(transcript["message"]["content"].split())
    if body and written in (f"下面是刚才那段语音的文字稿：{body}",
                            f"下面是刚才那段语音的文字稿:{body}"):
        return by_turn[transcript["id"]]
    return None


class GrokAdapter(SourceAdapter):
    id = "grok"
    name = "Grok Bot"

    def __init__(self, root: Path | None = None, start_time: float | None = None, lookback_hours: float = 0):
        self.root = Path(root) if root else DEFAULT_ROOT
        self.start_time = start_time if start_time is not None else time.time()
        # 历史回看窗口：窗口内的历史回复也进入列表（不自动朗读）
        self.cutoff = self.start_time - lookback_hours * 3600
        self.include_undated = lookback_hours > 0
        self._files: dict[str, dict] = {}
        self._seen_turns: set[tuple[str, str]] = set()
        self._seen_hashes: set[tuple[str, str]] = set()
        self.stats = dict(files=0, parses=0, emitted=0, suppressed=0,
                          duplicates=0, parse_errors=0)

    def _blob_files(self) -> list[Path]:
        return sorted(self.root.glob("*.blob")) if self.root.exists() else []

    def scan(self) -> dict:
        self.stats["files"] = len(self._blob_files())
        return {"files": self.stats["files"]}

    def poll(self) -> list[SourceReply]:
        replies: list[SourceReply] = []
        files = self._blob_files()
        self.stats["files"] = len(files)
        for path in files:
            try:
                stat = path.stat()
            except OSError:
                continue
            fingerprint = f"{stat.st_size}:{stat.st_mtime_ns}"
            state = self._files.get(str(path))
            if state and state["fingerprint"] == fingerprint:
                continue
            self._files[str(path)] = {"fingerprint": fingerprint}
            self.stats["parses"] += 1
            replies.extend(self._parse_blob(path))
        return replies

    def _parse_blob(self, path: Path) -> list[SourceReply]:
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError) as exc:
            self.stats["parse_errors"] += 1
            return []
        value = data.get("value") if isinstance(data, dict) else None
        if not isinstance(value, dict):
            return []
        conversation = path.name
        replies: list[SourceReply] = []
        entries = [e for e in value.get("entries", []) if isinstance(e, dict)]
        entries.sort(key=lambda e: e["seq"] if type(e.get("seq")) is int else 0)
        # 使用同 blob、同会话分区且显式匹配的回合/请求标识。
        # send-message 也可能是主动推送，不能根据上一条用户消息猜测。
        user_keys = Counter(
            key for entry in entries if entry.get("kind") == "message" and entry.get("role") == "user"
            for key in self._turn_keys(entry))
        pending_user: dict | None = None
        last_seq: int | None = None
        for entry in entries:
            seq = entry.get("seq")
            ordered = type(seq) is int and seq >= 0
            if not ordered or (last_seq is not None and seq != last_seq + 1):
                pending_user = None
            last_seq = seq if ordered else None
            kind = entry.get("kind")
            if kind == "message" and entry.get("role") == "user":
                keys = self._turn_keys(entry)
                pending_user = (entry if ordered and keys and self._entry_question(entry)
                                and all(user_keys[key] == 1 for key in keys) else None)
                continue
            text = self._entry_reply(entry)
            if kind in ("event", "notice", "error", "voice-call", "spend-initiation"):
                pending_user = None  # 不跨中断、重试或分支状态事件延用旧问题
            if text is None:
                continue
            question = (self._entry_question(pending_user)
                        if pending_user is not None and self._same_turn(pending_user, entry)
                        else None)
            pending_user = None
            ts = (entry.get("timestampMs") or 0) / 1000.0
            if not 0 < ts < float("inf"):
                if not self.include_undated:
                    self.stats["suppressed"] += 1
                    continue
                ts = time.time()
            if ts < self.cutoff:
                self.stats["suppressed"] += 1
                continue

            content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
            turn_id = str(entry.get("id") or content_hash[:12])
            turn_key = (conversation, turn_id)
            body_key = (conversation, content_hash)
            # id 只在各自 blob 内有效。两种回复表示可能有不同 id，但在同一 blob 内正文相同。
            if turn_key in self._seen_turns or body_key in self._seen_hashes:
                self.stats["duplicates"] += 1
                continue
            self._seen_turns.add(turn_key)
            self._seen_hashes.add(body_key)
            self.stats["emitted"] += 1
            replies.append(SourceReply(
                source_id=self.id, source_name=self.name,
                conversation_id=conversation,
                turn_id=turn_id, text=text,
                completed_at=ts, observed_at=time.time(), user_question=question))
        return replies

    @staticmethod
    def _entry_question(entry: dict) -> str | None:
        if (not isinstance(entry.get("id"), str) or not entry["id"]
                or entry.get("isStreaming") is True or entry.get("suppressed") is not None
                or entry.get("fromAgent") is not None or entry.get("toAgent") is not None):
            return None
        text = entry.get("content")
        return text.strip() if isinstance(text, str) and text.strip() else None

    @staticmethod
    def _turn_keys(entry: dict) -> set[tuple[str, str]]:
        return {(field, entry[field]) for field in ("turnId", "clientNonce")
                if isinstance(entry.get(field), str) and entry[field].strip()}

    @classmethod
    def _same_turn(cls, user: dict, reply: dict) -> bool:
        if not isinstance(reply.get("id"), str) or not reply["id"] or reply["id"] == user["id"]:
            return False
        if (reply.get("isFork") or user.get("isFork") or reply.get("streaming") is True
                or reply.get("fromAgent") is not None or reply.get("toAgent") is not None
                or reply.get("suppressed") is not None):
            return False
        if any(user.get(field) != reply.get(field) for field in
               ("sessionId", "conversationId", "branchId", "taskId")):
            return False
        message = reply.get("message")
        channel = message.get("channel", reply.get("channel")) if isinstance(message, dict) else reply.get("channel")
        if user.get("channel") != channel:
            return False
        user_keys, reply_keys = dict(cls._turn_keys(user)), dict(cls._turn_keys(reply))
        common = user_keys.keys() & reply_keys.keys()
        return bool(common) and all(user_keys[key] == reply_keys[key] for key in common)

    @staticmethod
    def _entry_reply(entry: dict) -> str | None:
        kind = entry.get("kind")
        if kind == "send-message":
            message = entry.get("message") or {}
            if message.get("type") == "text":
                content = message.get("content")
                return content if isinstance(content, str) and content.strip() else None
        elif kind == "message":
            if entry.get("role") == "assistant" and entry.get("isStreaming") is False:
                content = entry.get("content")
                return content if isinstance(content, str) and content.strip() else None
        return None

    def status(self) -> dict:
        return {**super().status(), "root": str(self.root), **self.stats,
                "tracking": len(self._files)}
