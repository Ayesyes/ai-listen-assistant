"""运行时装配：按配置构建各组件（供 CLI、守护进程与 Web 服务使用）。"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from . import paths
from .audiocache import AudioCache
from .collector import Collector
from .config import AppConfig
from .pipeline import Pipeline
from .player import Player
from .sources import CodexAdapter, DshAdapter, GrokAdapter
from .sources.base import SourceReply
from .store import Store
from .summarizer import Summarizer
from .tts import QwenTTSEngine, VoiceRegistry

SOURCE_ADAPTERS = {adapter.id: adapter for adapter in (CodexAdapter, DshAdapter, GrokAdapter)}
HISTORY_CLEANUP_INTERVAL_S = 60
PUBLIC_PREVIEW_MARKER = Path(__file__).with_name("PUBLIC_PREVIEW")
PUBLIC_PREVIEW_UNAVAILABLE = "源码预览版提供本地原文朗读，此功能暂不可用"


def is_public_preview() -> bool:
    return PUBLIC_PREVIEW_MARKER.is_file()


def is_private_listening_setting(key: str) -> bool:
    return key.startswith(("summary_", "highlights_"))


def public_preview_config(values: dict) -> dict:
    return {key: value for key, value in values.items() if not is_private_listening_setting(key)}


def source_adapters(config: AppConfig, current=()):
    """保留未修改的适配器，避免切换其他来源时重新扫描其会话日志。"""
    by_id = {adapter.id: adapter for adapter in current}
    return [
        by_id[source] if source in by_id else adapter(lookback_hours=config.get("history_lookback_hours"))
        for source, adapter in SOURCE_ADAPTERS.items()
        if config.get(f"enable_{source}") is True
    ]


@dataclass
class AppContext:
    config: AppConfig
    store: Store
    summarizer: Summarizer
    voices: VoiceRegistry
    engine: QwenTTSEngine
    cache: AudioCache
    player: Player
    pipeline: Pipeline
    collector: Collector
    public_preview: bool = False
    _next_history_cleanup: float = field(default=0, init=False)

    def _purge_expired_history(self) -> int:
        # Call under the import lock so cleanup and newly accepted replies agree
        # about the retention limit. Keep the current track available to its UI.
        days = self.config.get("content_retention_days")
        if not days:
            return 0
        with self.pipeline.highlights.lock:
            status = self.pipeline.status()
            active = status["state"] in ("playing", "paused")
            return self.store.purge_older_than(
                days, exempt_ids=(status["item_id"],) if active else ())

    def _maintain_history(self) -> None:
        if time.monotonic() < self._next_history_cleanup:
            return
        self._next_history_cleanup = time.monotonic() + HISTORY_CLEANUP_INTERVAL_S
        with self.collector.import_lock:
            self._purge_expired_history()

    def start_collection(self) -> None:
        self.collector.start(maintenance=self._maintain_history)

    def save_history_settings(self, days: int) -> dict:
        with self.collector.import_lock:
            updated = AppConfig(dict(self.config.values))
            updated.set("content_retention_days", days)
            updated.save()
            self.config.values.update(updated.values)
            if days:
                self.collector.inbox.redact_history()
            count = self._purge_expired_history()
            return {"content_retention_days": days, "deleted_count": count}

    def clear_history(self) -> dict:
        with self.collector.import_lock:
            self.collector.inbox.redact_history()
            return self.pipeline.clear_history()

    def close(self, clear_audio: bool = False) -> dict:
        self.collector.stop()
        result = self.pipeline.shutdown(clear_audio=clear_audio) if clear_audio else {}
        if not clear_audio:
            self.pipeline.highlights.close()
            self.player.shutdown()
        self.cache.close()
        self.store.close()
        self.collector.inbox.close()
        return result


def build_context(engine: QwenTTSEngine | None = None, sink=None,
                  summarizer: Summarizer | None = None,
                  adapters: list | None = None, *, public_preview: bool = False) -> AppContext:
    paths.ensure_layout()
    config = AppConfig.load()
    if not config.path.exists() and config.get("content_retention_days"):
        # Record the fresh-install policy before the first database is created.
        config.save()
    store = Store()
    voices = VoiceRegistry()
    if summarizer is None:
        engine_pref = "local" if public_preview else config.get("summary_engine")
        summarizer = Summarizer(engine_pref=engine_pref,
                                summary_model=config.get("summary_model", "qwen-flash"))
    if engine is None:
        engine = QwenTTSEngine(config.tts_model_path(), voices=voices)
    cache = AudioCache(paths.audio_dir())
    cache.startup_cleanup()  # F05：异常残留在接收新任务前清理
    player = Player(
        engine, cache, sink=sink, on_event=store.log_event,
        prefetch_segments=int(config.get("prefetch_segments", 2)),
        max_auto_plays=int(config.get("max_auto_plays", 3)),
        auto_stale_s=float(config.get("auto_stale_seconds", 600)))
    player.set_rate(float(config.get("speed", 1.0)))
    pipeline = Pipeline(config, store, summarizer, engine, cache, player)
    if adapters is None:
        adapters = source_adapters(config)
    def allow_reply(reply: SourceReply) -> bool:
        days = config.get("content_retention_days")
        return (not days or not reply.completed_at
                or reply.completed_at >= time.time() - days * 86400)

    collector = Collector(adapters, pipeline.handle_reply,
                          poll_interval=float(config.get("collector_poll_s", 1.5)),
                          allow_reply=allow_reply)
    ctx = AppContext(config, store, summarizer, voices, engine, cache, player, pipeline, collector,
                     public_preview=public_preview)
    if config.get("content_retention_days"):
        collector.inbox.redact_history()
    ctx._maintain_history()
    return ctx
