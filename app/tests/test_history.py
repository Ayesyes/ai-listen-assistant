"""隔离验收本机历史设置、到期清理和手动清除。"""

import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib import error, request

from ai_reader import paths
from ai_reader.capture import CaptureInbox
from ai_reader.collector import to_record
from ai_reader.config import AppConfig
from ai_reader.player import StubSink
from ai_reader.runtime import build_context
from ai_reader.server import serve_in_thread
from ai_reader.sources.base import SourceAdapter, SourceReply
from tests.test_player import FakeEngine, wav_bytes

DAY = 86400


class HistoryAdapter(SourceAdapter):
    id = "grok"
    name = "合成来源"

    def __init__(self, replies):
        self.replies = replies

    def scan(self):
        return {}

    def poll(self):
        return self.replies


class HistoryTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.enterContext(patch.dict("os.environ", {
            paths.ENV_DATA_DIR: str(self.base / "data"),
            paths.ENV_CACHE_DIR: str(self.base / "cache"),
        }))

    def build(self, replies=(), sink=None):
        return build_context(engine=FakeEngine(), sink=sink or StubSink(),
                             adapters=[HistoryAdapter(replies)])

    def start_server(self, ctx):
        server, thread = serve_in_thread(ctx, port=0)
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def api(self, route, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = request.Request(self.url + route, data=data,
                              headers={"Content-Type": "application/json"})
        try:
            with request.urlopen(req, timeout=8) as response:
                return response.status, json.load(response)
        except error.HTTPError as exc:
            with exc:
                return exc.code, json.load(exc)

    def test_fresh_default_persists_and_cleans_on_restart(self):
        ctx = self.build()
        try:
            self.assertEqual(ctx.config.get("content_retention_days"), 7)
            old = ctx.pipeline.ingest_text("八天前的记录", created_at=time.time() - 8 * DAY)
            recent = ctx.pipeline.ingest_text("六天前的记录", created_at=time.time() - 6 * DAY)
        finally:
            ctx.close()
        ctx = self.build()
        self.addCleanup(ctx.close)
        self.assertEqual(ctx.config.get("content_retention_days"), 7)
        self.assertIsNone(ctx.store.get_content(old))
        self.assertIsNotNone(ctx.store.get_content(recent))

    def test_preexisting_config_and_missing_config_keep_history(self):
        ctx = self.build()
        try:
            old = ctx.pipeline.ingest_text("两年前的旧版历史", created_at=time.time() - 730 * DAY)
        finally:
            ctx.close()
        config_path = AppConfig().path
        for raw in ({"source_privacy_version": 1, "content_retention_days": 7}, None):
            with self.subTest(config=raw):
                if raw is None:
                    config_path.unlink()
                else:
                    config_path.write_text(json.dumps(raw), encoding="utf-8")
                ctx = self.build()
                try:
                    self.assertEqual(ctx.config.get("content_retention_days"), 0)
                    self.assertIsNotNone(ctx.store.get_content(old))
                finally:
                    ctx.close()

    def test_settings_api_applies_policy_and_filters_source_backfill(self):
        now = time.time()
        old_source = SourceReply("grok", "合成来源", "thread", "old", "过期来源回复", now - 3 * DAY)
        recent_source = SourceReply("grok", "合成来源", "thread", "new", "近期来源回复", now)
        ctx = self.build([old_source, recent_source])
        self.addCleanup(ctx.close)
        self.start_server(ctx)
        old = ctx.pipeline.ingest_text("超过一天的记录", created_at=now - 2 * DAY)
        route = "/api/history-settings"
        self.assertEqual(self.api(route), (200, {"content_retention_days": 7}))
        for value in (False, -1, 3651, 1.0, "1"):
            with self.subTest(value=value):
                self.assertEqual(self.api(route, {"content_retention_days": value})[0], 400)
        self.assertEqual(self.api("/api/config", {"content_retention_days": 1})[0], 400)
        self.assertIsNotNone(ctx.store.get_content(old))
        self.assertEqual(self.api(route, {"content_retention_days": 1}),
                         (200, {"content_retention_days": 1, "deleted_count": 1}))
        self.assertIsNone(ctx.store.get_content(old))
        self.assertEqual(ctx.collector.poll_once(), 1)
        self.assertEqual([item["text"] for item in ctx.store.list_content()], ["近期来源回复"])
        self.assertEqual(self.api(route, {"content_retention_days": 0})[0], 200)
        self.assertEqual(AppConfig.load().get("content_retention_days"), 0)

    def test_periodic_cleanup_keeps_active_record_until_stopped(self):
        ctx = self.build(sink=StubSink(block_s=5))
        self.addCleanup(ctx.close)
        active = ctx.pipeline.ingest_text("正在听的一条旧合成文本", created_at=time.time() - 8 * DAY)
        expired = ctx.pipeline.ingest_text("未播放的一条旧合成文本", created_at=time.time() - 8 * DAY)
        ctx.pipeline.play_item(active, "full")
        ctx.player.pause()
        cleaned = threading.Event()
        purge = ctx.store.purge_older_than

        def observe_cleanup(*args, **kwargs):
            count = purge(*args, **kwargs)
            if count:
                cleaned.set()
            return count

        self.enterContext(patch("ai_reader.runtime.HISTORY_CLEANUP_INTERVAL_S", 0.01))
        self.enterContext(patch.object(ctx.store, "purge_older_than", side_effect=observe_cleanup))
        ctx._next_history_cleanup = 0
        ctx.collector.poll_interval = 0.01
        ctx.start_collection()
        self.assertTrue(cleaned.wait(2))
        self.assertIsNone(ctx.store.get_content(expired))
        self.assertIsNotNone(ctx.store.get_content(active))
        cleaned.clear()
        ctx.pipeline.stop()
        self.assertTrue(cleaned.wait(2))
        self.assertIsNone(ctx.store.get_content(active))

    def test_manual_clear_invalidates_history_and_cache_without_backfill(self):
        original = SourceReply("grok", "合成来源", "thread", "record", "独立合成回复",
                               time.time(), user_question="独立合成问题")
        ctx = self.build([original], StubSink(block_s=5))
        try:
            self.assertEqual(ctx.collector.poll_once(), 1)
            item = ctx.store.list_content()[0]
            item_id = item["id"]
            with patch.object(ctx.collector.inbox, "_store_text", True):
                legacy = SourceReply("grok", "合成来源", "thread", "legacy", "旧版缓存中的独立文本")
                ctx.collector.inbox.accept(to_record(legacy))
            model_marker = paths.models_dir() / "test-model"
            model_marker.write_text("model", encoding="utf-8")
            ctx.config.set("speed", 1.3)
            ctx.config.save()
            ctx.store.save_summary(item_id, {"conclusion": "合成摘要"})
            ctx.store.save_highlight("fixture", item_id, {"speech_script": "合成听稿"})
            ctx.cache.write("test-audio", wav_bytes())
            ctx.pipeline.play_item(item_id, "full")
            ctx.player.pause()
            self.start_server(ctx)
            route = "/api/clear-history"
            for payload in ({}, {"confirm": 1}, {"confirm": False}):
                self.assertEqual(self.api(route, payload)[0], 400)
            self.assertEqual(ctx.store.get_content(item_id)["user_question"], "独立合成问题")
            code, result = self.api(route, {"confirm": True})
            self.assertEqual(code, 200)
            self.assertEqual(result["deleted_count"], 1)
            self.assertGreater(result["cache"]["freed_bytes"], 0)
            self.assertEqual(self.api(f"/api/items/{item_id}")[0], 404)
            self.assertEqual(self.api("/api/items"), (200, []))
            self.assertIsNone(ctx.store.get_summary(item_id))
            self.assertIsNone(ctx.store.latest_highlight(item_id))
            self.assertIsNone(ctx.store.get_progress(item_id))
            self.assertFalse(ctx.store.recent_events())
            self.assertFalse(list(paths.audio_dir().glob("*.wav")))
            self.assertFalse(list(paths.audio_dir().glob("*.part")))
            self.assertIsNone(self.api("/api/status")[1]["player"]["item_id"])
            self.assertEqual(self.api(route, {"confirm": True})[1]["deleted_count"], 0)
        finally:
            ctx.close()
        newer = SourceReply("grok", "合成来源", "thread", "new", "清除后收到的新合成回复", time.time())
        ctx = self.build([original, newer])
        self.addCleanup(ctx.close)
        self.assertEqual(ctx.collector.poll_once(), 1)
        self.assertEqual([item["text"] for item in ctx.store.list_content()], [newer.text])
        self.assertEqual(ctx.config.get("speed"), 1.3)
        self.assertEqual(model_marker.read_text(encoding="utf-8"), "model")
        inbox = CaptureInbox(paths.app_data_dir() / "capture_inbox.sqlite")
        try:
            self.assertFalse(inbox.accept(to_record(original)))
            self.assertFalse(inbox.accept(to_record(legacy)))
            self.assertEqual(inbox.db.execute(
                "SELECT count(text), count(completed_at), count(observed_ns), "
                "count(characters), count(utf8_bytes) FROM replies"
            ).fetchone(), (0, 0, 0, 0, 0))
        finally:
            inbox.close()

    def test_late_summary_cannot_write_into_reimported_record(self):
        ctx = self.build()
        self.addCleanup(ctx.close)
        started = threading.Event()
        finish = threading.Event()

        def summarize(*args, **kwargs):
            started.set()
            finish.wait(3)
            return {"status": "ready", "engine": "fixture", "conclusion": "合成摘要"}

        text = "手动清除再导入的一段合成文本"
        item = ctx.pipeline.ingest_text(text, created_at=time.time() - 1)
        with patch.object(ctx.summarizer, "run", side_effect=summarize), ThreadPoolExecutor() as pool:
            future = pool.submit(ctx.pipeline.summarize_item, item)
            try:
                self.assertTrue(started.wait(2))
                self.assertEqual(ctx.clear_history()["deleted_count"], 1)
                self.assertEqual(ctx.pipeline.ingest_text(text), item)
            finally:
                finish.set()
            with self.assertRaises(KeyError):
                future.result(timeout=2)
        self.assertIsNone(ctx.store.get_summary(item))
        self.assertEqual(ctx.store.get_content(item)["status"], "received")
