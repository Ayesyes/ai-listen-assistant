"""自动取文：监听指定 Codex 本地会话日志，取得已完成的真实回复（F01）。

原理复用 技术验证/capture/capture_probe.py（已实测通过的版本敏感本地日志路线）：
- 只接受 task_complete，并与同回合 assistant final 逐字核对；
- 会话不匹配、缺 session_meta、回合中断后出现完成事件均 fail closed；
- 去重以 (thread_id, turn_id) 为主键，重复事件幂等；同回合文本冲突 fail closed。

本地 rollout JSONL 是版本敏感的回退通道，不是稳定的 Codex 公共 API。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class ReplyRecord:
    thread_id: str
    turn_id: str
    text: str
    characters: int
    utf8_bytes: int
    sha256: str
    completed_at: str | None
    observed_ns: int
    event_timestamp: str | None = None
    user_question: str | None = None


class CaptureError(RuntimeError):
    """不可恢复的解析/校验错误，fail closed。"""


class RotationError(CaptureError):
    """会话文件轮转或截断，需重新定位文件后继续。"""


class CaptureInbox:
    """持久去重收件箱（SQLite）。不保证音频恰好一次，只保证事件幂等。"""

    def __init__(self, path: Path, *, store_text: bool = True):
        self._lock = threading.RLock()
        self.path = Path(path)
        self._store_text = store_text
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS replies (
            thread_id TEXT, turn_id TEXT, sha256 TEXT, characters INTEGER,
            utf8_bytes INTEGER, completed_at TEXT, observed_ns INTEGER,
            suppressed INTEGER, text TEXT,
            PRIMARY KEY(thread_id, turn_id))"""
        )
        self.db.commit()

    def accept(self, record: ReplyRecord, suppress: bool = False) -> bool:
        text = record.text if self._store_text and not suppress else None
        details = ((record.characters, record.utf8_bytes, record.completed_at, record.observed_ns)
                   if self._store_text else (None, None, None, None))
        with self._lock, self.db:
            row = self.db.execute(
                "SELECT sha256, suppressed FROM replies WHERE thread_id=? AND turn_id=?",
                (record.thread_id, record.turn_id)).fetchone()
            if row is not None:
                if row[0] != record.sha256:
                    raise CaptureError("same turn has conflicting completed text; fail closed")
                if row[1] == 1 and not suppress:
                    # 历史登记（曾被抑制）升级为正式入库：允许回填一次到列表
                    self.db.execute(
                        "UPDATE replies SET suppressed=0, text=? WHERE thread_id=? AND turn_id=?",
                        (text, record.thread_id, record.turn_id))
                    return True
                return False
            self.db.execute(
                "INSERT INTO replies VALUES (?,?,?,?,?,?,?,?,?)",
                (record.thread_id, record.turn_id, record.sha256, *details, int(suppress), text))
        return True

    def redact_history(self) -> int:
        """擦除已存正文及采集详情，只保留识别回合和检查冲突所需的数据。"""
        with self._lock, self.db:
            self.db.execute("PRAGMA secure_delete = ON")
            cur = self.db.execute(
                "UPDATE replies SET text=NULL, characters=NULL, utf8_bytes=NULL, "
                "completed_at=NULL, observed_ns=NULL WHERE text IS NOT NULL OR characters IS NOT NULL "
                "OR utf8_bytes IS NOT NULL OR completed_at IS NOT NULL OR observed_ns IS NOT NULL"
            )
        return cur.rowcount

    def count(self) -> int:
        with self._lock:
            return self.db.execute("SELECT COUNT(*) FROM replies").fetchone()[0]

    def close(self):
        with self._lock:
            self.db.close()


class RolloutParser:
    """流式解析单个 rollout JSONL；支持跨读取边界的 UTF-8 分割行。

    strict=True（默认，探针语义）：session_meta 必须与目标一致、完成事件缺正文即失败。
    strict=False（多来源适配器）：允许文件中途出现新的 session_meta（分支会话，切换目标），
    空文本完成事件跳过不报错；但 final 不一致、中断后完成等完整性违规仍然 fail closed。
    """

    def __init__(self, target: str, inbox: CaptureInbox, on_reply=None,
                 strict: bool = True):
        self.target = target
        self.inbox = inbox
        self.on_reply = on_reply or (lambda record: None)
        self.strict = strict
        self.buffer = b""
        self.identified = False
        self.active_turn = None
        self.aborted_turns: set = set()
        self.final_by_turn: dict = {}
        self.question_by_turn: dict[str, str | None] = {}
        self.stats = dict(lines=0, completed=0, inserted=0, emitted=0,
                          duplicates=0, aborted=0, final_matches=0,
                          skipped_empty=0, meta_switched=0)
        self.records: list = []

    def feed(self, data: bytes, suppress: bool = False) -> None:
        self.buffer += data
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            if not line:
                continue
            self.consume(json.loads(line.decode("utf-8")), suppress)
        if len(self.buffer) > 32 * 1024 * 1024:
            raise CaptureError("unterminated JSONL line exceeds probe limit")

    def consume(self, row: dict, suppress: bool = False) -> None:
        self.stats["lines"] += 1
        kind, p = row.get("type"), row.get("payload", {})
        if kind == "session_meta":
            meta_id = p.get("id")
            if not self.identified:
                if meta_id != self.target:
                    raise CaptureError("session_meta does not match selected thread; fail closed")
                self.identified = True
                return
            if meta_id == self.target:
                return
            if not self.strict and meta_id:
                # 分支会话：文件中途出现新的 session_meta，切换到新会话标识
                self.stats["meta_switched"] += 1
                self.target = meta_id
                self.active_turn = None
                self.aborted_turns.clear()
                self.final_by_turn.clear()
                self.question_by_turn.clear()
                return
            raise CaptureError("session_meta does not match selected thread; fail closed")
        if not self.identified:
            raise CaptureError("missing leading session_meta; fail closed")
        if kind == "event_msg" and p.get("type") == "task_started":
            self.active_turn = p.get("turn_id")
        elif kind == "event_msg" and p.get("type") == "user_message":
            # 用专门的用户输入事件，别从 user-role 的 response_item 读取注入上下文。
            turn = p.get("turn_id", self.active_turn)
            if (not isinstance(turn, str) or not turn or turn in self.aborted_turns
                    or p.get("thread_id", self.target) != self.target
                    or p.get("session_id", self.target) != self.target):
                return
            message = p.get("message")
            question = message.strip() if isinstance(message, str) else ""
            if (turn in self.final_by_turn
                    or (turn in self.question_by_turn and self.question_by_turn[turn] != question)):
                self.question_by_turn[turn] = None  # 多个不同的输入或回答后才出现的输入
            else:
                self.question_by_turn[turn] = question or None
        elif (kind == "response_item" and p.get("type") == "message"
              and p.get("role") == "assistant"
              and p.get("phase") in ("final", "final_answer")):
            meta = p.get("internal_chat_message_metadata_passthrough") or {}
            turn = meta.get("turn_id") or self.active_turn
            if not turn:
                raise CaptureError("assistant final has no attributable turn")
            text = "".join(c.get("text", "") for c in p.get("content", [])
                           if c.get("type") == "output_text")
            self.final_by_turn[turn] = text
        elif kind == "event_msg" and p.get("type") == "turn_aborted":
            self.stats["aborted"] += 1
            turn = p.get("turn_id") or self.active_turn
            self.aborted_turns.add(turn)
            self.question_by_turn.pop(turn, None)
            if turn == self.active_turn:
                self.active_turn = None
        elif kind == "event_msg" and p.get("type") == "task_complete":
            self.stats["completed"] += 1
            turn, text = p.get("turn_id"), p.get("last_agent_message")
            if turn == self.active_turn:
                self.active_turn = None
            if not turn or not isinstance(text, str) or not text:
                if not self.strict:
                    self.stats["skipped_empty"] += 1
                    return
                raise CaptureError("completed event missing turn or nonempty final text")
            if turn in self.aborted_turns:
                raise CaptureError("completion appeared after turn_aborted; fail closed")
            if turn not in self.final_by_turn or self.final_by_turn[turn] != text:
                raise CaptureError("completed text differs from matching assistant final; fail closed")
            self.stats["final_matches"] += 1
            record = ReplyRecord(
                thread_id=self.target, turn_id=turn, text=text,
                characters=len(text), utf8_bytes=len(text.encode("utf-8")),
                sha256=digest(text),
                completed_at=p.get("completed_at"),
                observed_ns=time.time_ns(),
                event_timestamp=row.get("timestamp"),
                user_question=self.question_by_turn.pop(turn, None),
            )
            self.records.append(record)
            if self.inbox.accept(record, suppress):
                self.stats["inserted"] += 1
                if not suppress:
                    self.stats["emitted"] += 1
                    self.on_reply(record)
            else:
                self.stats["duplicates"] += 1


SESSION_ID_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")


def session_id_from_path(rollout: Path) -> str | None:
    """从 rollout 文件名解析会话 id（如 rollout-…-<uuid>.jsonl）。"""
    match = SESSION_ID_RE.search(rollout.name)
    return match.group(1) if match else None


def discover_rollout(sessions_root: Path, thread_id: str) -> Path | None:
    """定位指定会话最新的 rollout 文件。"""
    matches = sorted(sessions_root.glob(f"**/*{thread_id}*.jsonl"))
    return matches[-1] if matches else None


def discover_latest_rollout(sessions_root: Path) -> Path | None:
    """定位最近活跃（修改时间最新）的 rollout 文件；无法解析会话 id 的跳过。"""
    best, best_mtime = None, -1.0
    try:
        candidates = list(sessions_root.glob("**/*.jsonl"))
    except OSError:
        return None
    for path in candidates:
        if session_id_from_path(path) is None:
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime > best_mtime:
            best, best_mtime = path, mtime
    return best


class SessionWatcher:
    """持续跟踪一个 rollout 文件；文件轮转时抛 RotationError 由上层重定位。"""

    def __init__(self, target: str, rollout: Path, inbox: CaptureInbox,
                 on_reply=None, poll_s: float = 0.1):
        self.target = target
        self.rollout = Path(rollout)
        self.inbox = inbox
        self.poll_s = poll_s
        self.parser = RolloutParser(target, inbox, on_reply)
        self._stat = None
        self._stream = None

    def seed_history(self) -> dict:
        """读入现有内容作为历史（抑制触发），返回统计快照。"""
        self._stat = self.rollout.stat()
        self._stream = self.rollout.open("rb")
        while chunk := self._stream.read(65536):
            self.parser.feed(chunk, suppress=True)
        return {"historical_completed": self.parser.stats["completed"],
                "initial_bytes": self._stream.tell()}

    def poll_once(self) -> int:
        """读取一次新增内容；返回本次发出的新回复数。"""
        if self._stream is None:
            self.seed_history()
        current = self.rollout.stat()
        if current.st_ino != self._stat.st_ino or current.st_size < self._stream.tell():
            raise RotationError("rollout rotated/truncated; stopped for safe re-selection")
        before = self.parser.stats["emitted"]
        chunk = self._stream.read(65536)
        if chunk:
            self.parser.feed(chunk, suppress=False)
        return self.parser.stats["emitted"] - before

    def run(self, duration_s: float, stop_after_new: int = 0) -> dict:
        if self._stream is None:
            self.seed_history()
        started = time.monotonic()
        while time.monotonic() - started < duration_s:
            emitted = self.poll_once()
            if stop_after_new and emitted >= stop_after_new:
                break
            time.sleep(self.poll_s)
        return {"stats": dict(self.parser.stats), "records": self.parser.records}

    def close(self):
        if self._stream:
            self._stream.close()
            self._stream = None
