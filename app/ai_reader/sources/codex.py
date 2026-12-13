"""Codex 来源适配器：复用已实测的 rollout 解析与完成核对（只读）。

数据格式（~/.codex/sessions/**/rollout-*.jsonl）与校验规则见 ai_reader/capture.py：
task_complete 必须与同回合 assistant final 逐字一致，中断后出现完成、会话不符均拒绝。
本适配器支持同时跟踪多个会话文件：首次见到的文件全量登记（历史不触发），
之后按追加内容增量解析。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from ..capture import CaptureError, ReplyRecord, RolloutParser, session_id_from_path
from .base import SourceAdapter, SourceReply


def _meta_id(path: Path) -> str | None:
    """读取 rollout 首行的 session_meta id（文件名 uuid 可能与之不同，如分支会话）。"""
    try:
        with path.open("rb") as fh:
            first = fh.readline()
        row = json.loads(first.decode("utf-8"))
        if row.get("type") == "session_meta":
            return row.get("payload", {}).get("id")
    except Exception:  # noqa: BLE001
        return None
    return None


class _MemoryInbox:
    """适配器内部去重（持久去重由采集器的收件箱负责）。"""

    def __init__(self):
        self._rows: dict[tuple, str] = {}

    def accept(self, record: ReplyRecord, suppress: bool = False) -> bool:
        key = (record.thread_id, record.turn_id)
        old = self._rows.get(key)
        if old is not None:
            if old != record.sha256:
                raise CaptureError("same turn has conflicting completed text; fail closed")
            return False
        self._rows[key] = record.sha256
        return True


class CodexAdapter(SourceAdapter):
    id = "codex"
    name = "Codex"

    def __init__(self, sessions_root: Path | None = None,
                 start_time: float | None = None, recent_days: float = 14,
                 lookback_hours: float = 0):
        self.sessions_root = (Path(sessions_root) if sessions_root
                              else Path.home() / ".codex" / "sessions")
        self.start_time = start_time if start_time is not None else time.time()
        # 历史回看窗口：窗口内的历史回复也进入列表（不自动朗读）
        self.cutoff = self.start_time - lookback_hours * 3600
        self.include_undated = lookback_hours > 0
        self.recent_days = recent_days
        self._inbox = _MemoryInbox()
        self._files: dict[str, dict] = {}   # path -> {"parser", "offset"}
        self.stats = dict(files=0, seeded=0, emitted=0, suppressed=0,
                          errors=0, duplicates=0)

    def _rollout_files(self) -> list[Path]:
        cutoff = time.time() - self.recent_days * 86400
        result = []
        for path in self.sessions_root.glob("**/*.jsonl"):
            if session_id_from_path(path) is None:
                continue
            try:
                if path.stat().st_mtime >= cutoff:
                    result.append(path)
            except OSError:
                continue
        return sorted(result)

    def scan(self) -> dict:
        self.stats["files"] = len(self._rollout_files())
        return {"files": self.stats["files"]}

    def poll(self) -> list[SourceReply]:
        collected: list[SourceReply] = []
        files = self._rollout_files()
        self.stats["files"] = len(files)
        for path in files:
            try:
                size = path.stat().st_size
            except OSError:
                continue
            state = self._files.get(str(path))
            if state is None:
                # 首见文件：以文件内 session_meta 为准建立解析器（宽容模式适配分支会话）
                target = _meta_id(path) or session_id_from_path(path)
                if target is None:
                    continue
                parser = RolloutParser(target, self._inbox, strict=False)
                state = {"parser": parser, "offset": 0, "seeded": False}
                self._files[str(path)] = state
            parser: RolloutParser = state["parser"]
            if size < state["offset"]:
                # 文件被截断/轮转：重建并重新登记历史（fail closed 不丢安全）
                parser = RolloutParser(parser.target, self._inbox, strict=False)
                state.update(parser=parser, offset=0, seeded=False)
            try:
                with path.open("rb") as fh:
                    fh.seek(state["offset"])
                    while chunk := fh.read(65536):
                        parser.feed(chunk, suppress=False)
                    state["offset"] = fh.tell()
            except CaptureError:
                self.stats["errors"] += 1
                state["broken"] = True
                continue
            if not state["seeded"]:
                state["seeded"] = True
                self.stats["seeded"] += 1
            # 只按可信完成时间判断是否属于新回复。
            for record in parser.records:
                completed_at = self._record_time(record)
                if completed_at is None and self.include_undated:
                    completed_at = time.time()
                if completed_at is None or completed_at < self.cutoff:
                    self.stats["suppressed"] += 1
                    continue
                self.stats["emitted"] += 1
                collected.append(SourceReply(
                    source_id=self.id, source_name=self.name,
                    conversation_id=record.thread_id, turn_id=record.turn_id,
                    text=record.text, completed_at=completed_at,
                    observed_at=time.time(), user_question=record.user_question))
            parser.records.clear()
        return collected

    @staticmethod
    def _record_time(record: ReplyRecord) -> float | None:
        try:
            if record.completed_at:
                value = float(record.completed_at)
                if 0 < value < float("inf"):
                    return value
        except (TypeError, ValueError):
            pass
        stamp = record.event_timestamp
        if stamp:
            try:
                from datetime import datetime
                value = datetime.fromisoformat(
                    stamp.replace("Z", "+00:00")).timestamp()
                if value > 0:
                    return value
            except ValueError:
                pass
        return None

    def status(self) -> dict:
        return {**super().status(), "root": str(self.sessions_root), **self.stats,
                "tracking": len(self._files)}
