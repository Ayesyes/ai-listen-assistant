"""DeepSeek Harness 来源适配器：读取 ~/.dsh/sessions 的会话日志（只读）。

数据格式（session.v4.jsonl.zstd，zstd 压缩的 JSONL）：
- 首行 {"type":"session","id":...}；
- 事件行 {"type","seq","time","data"}；user/message 的 data 是无 turn 字段的 UserMessage，
  只有 turn/start 到同编号 turn/end 之间的 source.kind=user 才能当作真实用户输入；
- 回合结束为 turn/end，data.reason.kind == "completed" 表示正常完成。

回复正文取该回合最后一个含文本的 assistant/message step（即用户看到的最终答复）。
非 completed 的 turn/end（中断等）不上报为正常回复。
重复解析同一文件是幂等的：以 (会话#回合) 去重。
"""
from __future__ import annotations

import io
import json
import re
import time
from pathlib import Path

from .base import SourceAdapter, SourceReply


class DshAdapter(SourceAdapter):
    id = "dsh"
    name = "DeepSeek Harness"

    def __init__(self, root: Path | None = None, start_time: float | None = None,
                 min_reparse_s: float = 0.5, lookback_hours: float = 0):
        self.root = Path(root) if root else Path.home() / ".dsh" / "sessions"
        self.start_time = start_time if start_time is not None else time.time()
        # 历史回看窗口：窗口内的历史回复也进入列表（不自动朗读）
        self.cutoff = self.start_time - lookback_hours * 3600
        self.include_undated = lookback_hours > 0
        self.min_reparse_s = min_reparse_s
        self._files: dict[str, dict] = {}   # path -> {"size", "last_parse", "parsed_once"}
        self._seen: set[str] = set()        # "session#turn"
        self.stats = dict(files=0, parses=0, emitted=0, suppressed=0,
                          aborted=0, parse_errors=0)

    def _session_files(self) -> list[Path]:
        return sorted(self.root.glob("*/*/session*.jsonl.zstd"))

    def scan(self) -> dict:
        self.stats["files"] = len(self._session_files())
        return {"files": self.stats["files"]}

    def poll(self) -> list[SourceReply]:
        replies: list[SourceReply] = []
        files = self._session_files()
        self.stats["files"] = len(files)
        for path in files:
            try:
                size = path.stat().st_size
            except OSError:
                continue
            state = self._files.setdefault(
                str(path), {"size": -1, "last_parse": 0.0, "parsed_once": False})
            if size == state["size"] and state["parsed_once"]:
                continue
            now = time.time()
            if state["parsed_once"] and now - state["last_parse"] < self.min_reparse_s:
                continue  # 写入频繁的会话限速重解析
            state.update(size=size, last_parse=now, parsed_once=True)
            self.stats["parses"] += 1
            replies.extend(self._parse_file(path))
        return replies

    def completed_steps(self, item: dict) -> list[str]:
        """只为包含过程文字的选区核对同轮助手消息，过程不写入内容库。"""
        thread_id = item.get("thread_id") or ""
        if not thread_id.startswith("dsh/"):
            return []
        sid = thread_id.removeprefix("dsh/")
        turn = re.fullmatch(r"turn([0-9]{1,12})", item.get("turn_id") or "")
        if not turn or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", sid):
            return []
        try:
            files = list(self.root.glob(f"*/{sid}/session*.jsonl.zstd"))
            if len(files) != 1 or not files[0].resolve().is_relative_to(self.root.resolve()):
                return []
        except (OSError, RuntimeError):
            return []
        steps = []
        self._parse_file(files[0], step_lookup=(sid, int(turn[1]), steps))
        if len(steps) < 2 or steps[-1].strip() != item["text"].strip():
            return []
        return steps

    def _parse_file(self, path: Path, *, step_lookup=None) -> list[SourceReply]:
        import zstandard
        session_id = None
        active_turn: int | None = None
        last_seq: int | None = None
        questions: dict[int, list[str | None]] = {}
        unsafe_questions: set[int] = set()
        turns: dict[int, dict] = {}
        try:
            with path.open("rb") as fh:
                text = io.TextIOWrapper(
                    zstandard.ZstdDecompressor().stream_reader(fh), encoding="utf-8")
                for line in text:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        if active_turn is not None:
                            unsafe_questions.add(active_turn)
                        continue  # 不把跨过损坏边界的用户问题附给回复
                    kind = row.get("type")
                    data = row.get("data") or {}
                    if kind == "session":
                        candidate = data.get("id") or row.get("id")
                        if session_id is not None or not isinstance(candidate, str) or not candidate:
                            self.stats["parse_errors"] += 1
                            return []  # 格式只允许一个会话头，混合会话不能复用回合状态
                        session_id = candidate
                        continue
                    if session_id is None:
                        continue
                    seq = row.get("seq")
                    if active_turn is not None and (type(seq) is not int or
                            (last_seq is not None and seq != last_seq + 1)):
                        unsafe_questions.add(active_turn)
                    last_seq = seq if type(seq) is int else None
                    if kind == "turn/start":
                        turn = data.get("turn")
                        if active_turn is not None:
                            unsafe_questions.add(active_turn)
                        active_turn = turn if type(turn) is int else None
                        if active_turn in questions or active_turn in turns:
                            unsafe_questions.add(active_turn)
                        if active_turn is not None:
                            questions.setdefault(active_turn, [])
                            if last_seq is None:
                                unsafe_questions.add(active_turn)
                    elif kind == "user/message" and active_turn is not None:
                        source = data.get("source")
                        source_kind = source.get("kind") if isinstance(source, dict) else None
                        if data.get("role") != "user" or not data.get("id") or not source_kind:
                            unsafe_questions.add(active_turn)
                        elif source_kind == "user":
                            if data.get("turn", active_turn) != active_turn:
                                unsafe_questions.add(active_turn)
                                continue
                            content = data.get("content")
                            text = "".join(c["text"] for c in content
                                           if isinstance(c, dict) and c.get("type") == "text"
                                           and isinstance(c.get("text"), str)).strip() if isinstance(content, list) else ""
                            questions[active_turn].append(text or None)
                    elif kind == "assistant/message":
                        turn = data.get("turn")
                        if turn is None:
                            continue
                        texts = [c.get("text", "") for c in
                                 (data.get("message") or {}).get("content", [])
                                 if c.get("type") == "text"]
                        joined = "".join(texts)
                        if joined.strip():
                            entry = turns.setdefault(int(turn), {"texts": []})
                            entry["texts"].append(joined)
                            if active_turn != turn or data.get("interrupted"):
                                entry["unsafe_steps"] = True
                            if active_turn == turn and not data.get("interrupted"):
                                entry["question_count_at_answer"] = len(questions[active_turn])
                            else:
                                entry.pop("question_count_at_answer", None)
                    elif kind == "turn/end":
                        turn = data.get("turn")
                        if turn is None:
                            continue
                        entry = turns.setdefault(int(turn), {"texts": []})
                        reason = (data.get("reason") or {}).get("kind", "unknown")
                        if entry.get("ended", "completed") == "completed":
                            entry["ended"] = reason  # 非正常终态不能被后来的 completed 覆盖
                        entry["end_time"] = (row.get("time") or 0) / 1000.0
                        if turn == active_turn:
                            active_turn = None
                        else:
                            unsafe_questions.add(int(turn))
                            if active_turn is not None:
                                unsafe_questions.add(active_turn)
        except Exception as exc:  # noqa: BLE001 - 文件写入中/损坏：下轮重试
            self.stats["parse_errors"] += 1
            return []

        if step_lookup is not None:
            sid, turn, output = step_lookup
            entry = turns.get(turn, {})
            if (session_id == sid and turn not in unsafe_questions
                    and entry.get("ended") == "completed" and not entry.get("unsafe_steps")
                    and len(questions.get(turn, [])) <= 1):
                output.extend(entry["texts"])
            return []

        replies: list[SourceReply] = []
        for turn, entry in sorted(turns.items()):
            if "ended" not in entry:
                continue  # 进行中的回合
            key = f"{session_id}#{turn}"
            if key in self._seen:
                continue
            self._seen.add(key)
            if entry["ended"] != "completed":
                self.stats["aborted"] += 1
                continue
            body = next((x for x in reversed(entry["texts"]) if x.strip()), "")
            if not body.strip():
                continue
            completed_at = entry.get("end_time", 0)
            if not 0 < completed_at < float("inf"):
                if not self.include_undated:
                    self.stats["suppressed"] += 1
                    continue
                completed_at = time.time()
            if completed_at < self.cutoff:
                self.stats["suppressed"] += 1  # 历史内容不触发
                continue
            inputs = questions.get(turn, [])
            question = (inputs[0] if turn not in unsafe_questions and len(inputs) == 1
                        and entry.get("question_count_at_answer") == 1 else None)
            self.stats["emitted"] += 1
            replies.append(SourceReply(
                source_id=self.id, source_name=self.name,
                conversation_id=str(session_id), turn_id=f"turn{turn}", text=body,
                completed_at=completed_at, observed_at=time.time(), user_question=question))
        return replies

    def status(self) -> dict:
        return {**super().status(), "root": str(self.root), **self.stats,
                "tracking": len(self._files)}
