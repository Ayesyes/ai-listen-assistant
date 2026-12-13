"""多源采集器：轮询各来源适配器，把新完成回复送入内容收件箱。

产品规则（用户 2026-11-19 指示）：**新内容只进入前端列表，不自动朗读**。
是否提取摘要、朗读原文或朗读摘要，由用户在前端界面手动选择。
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from logging import getLogger
from pathlib import Path

from .capture import CaptureInbox, ReplyRecord
from .paths import app_data_dir
from .sources.base import SourceAdapter, SourceReply

logger = getLogger(__name__)


def to_record(reply: SourceReply) -> ReplyRecord:
    text = reply.text
    return ReplyRecord(
        thread_id=reply.inbox_key, turn_id=reply.turn_id, text=text,
        characters=len(text), utf8_bytes=len(text.encode("utf-8")),
        sha256=__import__("hashlib").sha256(text.encode("utf-8")).hexdigest(),
        completed_at=str(reply.completed_at) if reply.completed_at else None,
        observed_ns=time.time_ns())


class Collector:
    def __init__(self, adapters: list[SourceAdapter], on_reply,
                 inbox_path: Path | None = None, poll_interval: float = 1.5,
                 allow_reply: Callable[[SourceReply], bool] | None = None):
        self.adapters = adapters
        self.on_reply = on_reply
        self.allow_reply = allow_reply
        self.inbox = CaptureInbox(inbox_path or app_data_dir() / "capture_inbox.sqlite",
                                  store_text=False)
        self.poll_interval = poll_interval
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.import_lock = threading.Lock()
        self.stats = dict(polls=0, accepted=0, duplicates=0, errors=0)

    def scan(self) -> dict:
        with self.import_lock:
            return {a.id: a.scan() for a in self.adapters}

    def replace_adapters(self, adapters: list[SourceAdapter]) -> None:
        """等当前轮询完成后替换来源。返回后停用的来源不再被读取。"""
        with self.import_lock:
            self.adapters = adapters

    def poll_once(self) -> int:
        """轮询全部来源一次，返回本次新入库条数。"""
        with self.import_lock:
            self.stats["polls"] += 1
            accepted = 0
            for adapter in self.adapters:
                try:
                    replies = adapter.poll()
                except Exception:  # noqa: BLE001 - 单来源故障不影响其他来源
                    self.stats["errors"] += 1
                    continue
                for reply in replies:
                    if self.allow_reply is not None and not self.allow_reply(reply):
                        continue
                    try:
                        inserted = self.inbox.accept(to_record(reply))
                    except Exception:  # noqa: BLE001 - 冲突 fail closed
                        self.stats["errors"] += 1
                        continue
                    if inserted:
                        accepted += 1
                        self.stats["accepted"] += 1
                        self.on_reply(reply)
                    else:
                        self.stats["duplicates"] += 1
            return accepted

    def start(self, maintenance: Callable[[], None] | None = None) -> None:
        self.scan()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, args=(maintenance,), daemon=True)
        self._thread.start()

    def _run(self, maintenance: Callable[[], None] | None) -> None:
        while not self._stop.is_set():
            self.poll_once()
            if maintenance is not None:
                try:
                    maintenance()
                except Exception:
                    logger.exception("本地历史清理失败，将在下一轮维护时重试")
            self._stop.wait(self.poll_interval)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def statuses(self) -> list[dict]:
        return [a.status() for a in self.adapters]
