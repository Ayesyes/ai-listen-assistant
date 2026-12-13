"""阶段3/4：流水线手动流程测试（入库→手动摘要→手动播放→停止）。

产品规则：新内容不自动摘要、不自动朗读；一切处理由用户（前端）手动触发。
默认用假引擎＋假声卡（确定性、无声音）；AI_READER_SLOW=1 追加真实实播用例。
"""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from ai_reader import paths
from ai_reader.audiocache import AudioCache
from ai_reader.config import AppConfig
from ai_reader.pipeline import Pipeline
from ai_reader.player import Player, StubSink
from ai_reader.store import Store
from ai_reader.summarizer import Summarizer
from tests.test_player import FakeEngine

REPLY = """\
结论：建议先用小流量验证支付回调，再全量上线。

原因是回调重试窗口只有 30 秒，现有队列在高峰期可能丢失事件。

需要你确认：是否同意本周五暂停新功能发布，安排一次生产演练。
"""


class PipelineManualFlowTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.config = AppConfig()
        self.config.set("default_voice", "Serena")
        self.store = Store(base / "store.sqlite")
        self.addCleanup(self.store.close)
        self.engine = FakeEngine()
        self.cache = AudioCache(base / "audio", cap_bytes=50_000_000)
        self.addCleanup(self.cache.close)
        self.sink = StubSink()
        self.player = Player(self.engine, self.cache, sink=self.sink,
                             on_event=self.store.log_event)
        self.pipeline = Pipeline(self.config, self.store,
                                 Summarizer(engine_pref="local"),
                                 self.engine, self.cache, self.player)

    def test_ingest_does_not_summarize_or_play(self):
        """核心产品规则：新内容只入库，不自动摘要、不自动朗读。"""
        item_id = self.pipeline.ingest_text(REPLY, source="codex",
                                            thread_id="codex/t1", turn_id="r1")
        item = self.store.get_content(item_id)
        self.assertEqual(item["status"], "received")
        self.assertIsNone(self.store.get_summary(item_id))
        self.assertEqual(self.sink.calls, [], "不得自动播放")
        self.assertEqual(self.engine.calls, [], "不得自动合成")
        events = [e["type"] for e in self.store.recent_events(20)]
        self.assertNotIn("summary_ready", events)
        self.assertNotIn("playback_start", events)

    def test_manual_summary_then_speech_play(self):
        item_id = self.pipeline.ingest_text(REPLY, source="dsh",
                                            thread_id="dsh/s1", turn_id="turn3")
        result = self.pipeline.summarize_item(item_id)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["item_id"], item_id)
        self.assertTrue(result["items"])
        self.assertEqual(result["items"][0]["type"], "确认")
        self.assertEqual(self.store.get_content(item_id)["status"], "ready")

        report = self.pipeline.play_item(item_id, mode="summary")
        self.assertEqual(report["mode"], "summary")
        self.player.wait_idle(10)
        self.assertEqual(len(self.sink.calls), 1, "语音稿一个片段")
        self.assertEqual(self.store.get_progress(item_id)["mode"], "summary")

    def test_manual_full_play_plays_all_segments(self):
        item_id = self.pipeline.ingest_text(REPLY, source="grok",
                                            thread_id="grok/b1", turn_id="t56s0")
        self.pipeline.play_item(item_id, mode="full")
        self.player.wait_idle(10)
        item = self.store.get_content(item_id)
        self.assertEqual(len(self.sink.calls), len(item["segments"]))
        self.assertEqual(self.player.status()["mode"], "full")

    def test_summary_play_falls_back_to_full_when_unavailable(self):
        class BrokenBackend:
            name = "broken"

            def complete(self, *a, **kw):
                raise RuntimeError("网络不可用")

        self.pipeline.summarizer = Summarizer(backend=BrokenBackend())
        item_id = self.pipeline.ingest_text(REPLY, source="manual")
        result = self.pipeline.summarize_item(item_id)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.store.get_content(item_id)["status"],
                         "summary_unavailable")
        self.pipeline.play_item(item_id, mode="summary")
        self.player.wait_idle(10)
        self.assertEqual(self.player.status()["mode"], "full")

    def test_stop_and_pause_controls(self):
        self.sink.block_s = 1.0
        item_id = self.pipeline.ingest_text(REPLY, source="manual")
        self.pipeline.play_item(item_id, mode="full")
        time.sleep(0.05)
        self.pipeline.pause()
        self.assertEqual(self.pipeline.status()["state"], "paused")
        self.pipeline.resume()
        self.assertEqual(self.pipeline.status()["state"], "playing")
        self.pipeline.stop()
        self.assertTrue(self.player.wait_idle(5))
        self.assertEqual(self.pipeline.status()["state"], "stopped")

    def test_shutdown_clears_audio_cache(self):
        item_id = self.pipeline.ingest_text(REPLY, source="manual")
        self.pipeline.play_item(item_id, mode="full")
        self.player.wait_idle(15)
        self.assertGreater(self.cache.stats().file_count, 0)
        result = self.pipeline.shutdown(clear_audio=True)
        self.assertGreater(result["freed_audio_bytes"], 0)
        self.assertEqual(self.cache.stats().file_count, 0)

    def test_empty_text_rejected(self):
        with self.assertRaises(ValueError):
            self.pipeline.ingest_text("   ", source="manual")

    def test_created_at_uses_reply_time(self):
        item_id = self.pipeline.ingest_text(REPLY, source="grok",
                                            thread_id="grok/x", turn_id="t1",
                                            created_at=1_795_000_000.0)
        self.assertEqual(self.store.get_content(item_id)["created_at"],
                         1_795_000_000.0, "历史回填按真实回复时间排序")


class SelectionPlayTest(unittest.TestCase):
    """选段续读（S1 从这里读到结尾 / S2 只读所选）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.config = AppConfig()
        self.store = Store(base / "store.sqlite")
        self.addCleanup(self.store.close)
        self.engine = FakeEngine()
        self.cache = AudioCache(base / "audio", cap_bytes=50_000_000)
        self.addCleanup(self.cache.close)
        self.sink = StubSink()
        self.player = Player(self.engine, self.cache, sink=self.sink,
                             on_event=self.store.log_event)
        self.pipeline = Pipeline(self.config, self.store,
                                 Summarizer(engine_pref="local"),
                                 self.engine, self.cache, self.player)
        self.addCleanup(self.player.shutdown)   # LIFO：先停线程再关存储/缓存
        self.item_id = self.pipeline.ingest_text(REPLY, source="dsh",
                                                thread_id="dsh/s", turn_id="turn7")

    def test_to_end_starts_at_selection_anchor(self):
        report = self.pipeline.play_selection("回调重试窗口只有 30 秒", mode="to_end")
        self.assertTrue(report["matched"])
        self.assertEqual(report["item_id"], self.item_id)
        self.assertEqual(report["start_segment"], 1)
        self.assertTrue(self.player.wait_idle(10))
        texts = set(self.engine.calls)
        self.assertEqual(texts, {
            "回调重试窗口只有 30 秒，现有队列在高峰期可能丢失事件。",
            "需要你确认：是否同意本周五暂停新功能发布，安排一次生产演练。",
        }, "从选中处截断起点，读到回复结尾")

    def test_selection_only_plays_selection(self):
        report = self.pipeline.play_selection("回调重试窗口只有 30 秒", mode="selection")
        self.assertTrue(report["matched"])
        self.assertTrue(self.player.wait_idle(10))
        self.assertEqual(set(self.engine.calls), {"回调重试窗口只有 30 秒"})

    def test_whitespace_insensitive_match(self):
        report = self.pipeline.play_selection("回调重试窗口\n只有  30 秒", mode="to_end")
        self.assertTrue(report["matched"], "选中来自渲染界面，空白差异应能定位")

    def test_unmatched_selection_ingested_and_played(self):
        report = self.pipeline.play_selection("这是一段不在任何回复里的全新文字。", mode="to_end")
        self.assertFalse(report["matched"])
        self.assertEqual(self.store.get_content(report["item_id"])["source"], "manual")
        self.assertTrue(self.player.wait_idle(10))
        self.assertGreaterEqual(len(self.engine.calls), 1)

    def test_short_selection_rejected(self):
        with self.assertRaises(ValueError):
            self.pipeline.play_selection("短", mode="to_end")

    def test_selection_in_first_segment(self):
        report = self.pipeline.play_selection("小流量验证支付回调", mode="to_end")
        self.assertTrue(report["matched"])
        self.assertEqual(report["start_segment"], 0)
        self.assertTrue(self.player.wait_idle(10))
        texts = set(self.engine.calls)   # 预取会乱序，按集合断言
        self.assertIn("小流量验证支付回调，再全量上线。", texts,
                      "应从选中处截断起点")
        self.assertNotIn("结论：建议先用小流量验证支付回调，再全量上线。", texts,
                         "不得从段落开头重读")


@unittest.skipUnless(os.environ.get("AI_READER_SLOW") == "1",
                     "需要 AI_READER_SLOW=1（真实模型与声卡）")
class RealAudioManualFlowTest(unittest.TestCase):
    """真实手动流程：入库→手动摘要→实播摘要→停止。"""

    def test_real_manual_flow(self):
        from ai_reader.runtime import build_context

        base = Path(tempfile.mkdtemp())
        os.environ[paths.ENV_CACHE_DIR] = str(base / "cache")
        os.environ[paths.ENV_DATA_DIR] = str(base / "data")
        try:
            ctx = build_context(
                engine=None, sink=None,
                summarizer=Summarizer(engine_pref="local"), adapters=[])
            item_id = ctx.pipeline.ingest_text(REPLY, source="manual")
            result = ctx.pipeline.summarize_item(item_id)
            self.assertEqual(result["status"], "ready")

            started = time.perf_counter()
            ctx.pipeline.play_item(item_id, mode="summary", voice="Serena")
            deadline = time.perf_counter() + 30
            events = []
            while time.perf_counter() < deadline:
                events = [e["type"] for e in ctx.store.recent_events(50)]
                if "audio_first_frame" in events:
                    break
                time.sleep(0.2)
            time.sleep(1.0)
            ctx.pipeline.stop()
            ctx.player.wait_idle(10)
            self.assertIn("audio_first_frame", events)
            result = ctx.pipeline.shutdown(clear_audio=True)
            self.assertGreater(result["freed_audio_bytes"], 0)
            (Path(__file__).resolve().parents[1] / "e2e_real_results.json").write_text(
                json.dumps({
                    "tested_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "flow": "manual (no auto play)", "item_id": item_id,
                    "events": events, "summary_engine": result and "local-extractive",
                    "items_found": 1,
                    "shutdown_freed_bytes": result["freed_audio_bytes"],
                }, ensure_ascii=False, indent=2), "utf-8")
        finally:
            os.environ.pop(paths.ENV_CACHE_DIR, None)
            os.environ.pop(paths.ENV_DATA_DIR, None)


if __name__ == "__main__":
    unittest.main()
