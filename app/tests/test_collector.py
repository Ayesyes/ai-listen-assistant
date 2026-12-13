"""阶段3测试：多源采集器（去重、fail-closed、不自动朗读）。"""
import tempfile
import unittest
from pathlib import Path

from ai_reader.audiocache import AudioCache
from ai_reader.collector import Collector
from ai_reader.config import AppConfig
from ai_reader.pipeline import Pipeline
from ai_reader.player import Player, StubSink
from ai_reader.sources.base import SourceAdapter, SourceReply
from ai_reader.store import Store
from ai_reader.summarizer import Summarizer
from tests.test_player import FakeEngine


class FakeAdapter(SourceAdapter):
    id = "fake"
    name = "假来源"

    def __init__(self):
        self.queue: list[SourceReply] = []
        self.fail_next = False

    def scan(self):
        return {"files": 1}

    def poll(self):
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("来源故障")
        replies, self.queue = self.queue, []
        return replies

    def status(self):
        return {**super().status(), "queued": len(self.queue)}


def reply(turn_id="t1", text="一条回复。", conv="c1"):
    return SourceReply(source_id="fake", source_name="假来源",
                       conversation_id=conv, turn_id=turn_id, text=text,
                       completed_at=1_800_000_000.0)


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.adapter = FakeAdapter()
        self.store = Store(base / "store.sqlite")
        self.addCleanup(self.store.close)
        self.engine = FakeEngine()
        self.cache = AudioCache(base / "audio", cap_bytes=50_000_000)
        self.addCleanup(self.cache.close)
        self.sink = StubSink()
        self.player = Player(self.engine, self.cache, sink=self.sink,
                             on_event=self.store.log_event)
        self.addCleanup(self.player.shutdown)
        self.pipeline = Pipeline(AppConfig(), self.store,
                                 Summarizer(engine_pref="local"),
                                 self.engine, self.cache, self.player)
        self.collector = Collector([self.adapter], self.pipeline.handle_reply,
                                   inbox_path=base / "inbox.sqlite")
        self.addCleanup(self.collector.inbox.close)

    def test_new_reply_enters_list_without_playback(self):
        self.adapter.queue.append(reply())
        self.assertEqual(self.collector.poll_once(), 1)
        items = self.store.list_content()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["status"], "received")
        self.assertEqual(self.sink.calls, [], "不得自动朗读")
        self.assertEqual(self.engine.calls, [], "不得自动合成")
        self.assertIsNone(self.store.get_summary(items[0]["id"]),
                          "不得自动摘要")

    def test_duplicate_suppressed_across_restarts(self):
        self.adapter.queue.append(reply())
        self.collector.poll_once()
        # 模拟重启：新采集器、同一收件箱
        collector2 = Collector([self.adapter], self.pipeline.handle_reply,
                               inbox_path=self.collector.inbox.path)
        self.addCleanup(collector2.inbox.close)
        self.adapter.queue.append(reply())
        self.assertEqual(collector2.poll_once(), 0)
        self.assertEqual(len(self.store.list_content()), 1)
        self.assertEqual(collector2.stats["duplicates"], 1)

    def test_conflicting_text_fails_closed(self):
        self.adapter.queue.append(reply(text="版本一"))
        self.collector.poll_once()
        self.adapter.queue.append(reply(text="版本二"))
        self.assertEqual(self.collector.poll_once(), 0)
        self.assertEqual(self.collector.stats["errors"], 1)
        self.assertEqual(len(self.store.list_content()), 1)

    def test_adapter_failure_isolated(self):
        self.adapter.fail_next = True
        self.assertEqual(self.collector.poll_once(), 0)
        self.assertEqual(self.collector.stats["errors"], 1)
        self.adapter.queue.append(reply())
        self.assertEqual(self.collector.poll_once(), 1, "下一恢复轮正常工作")

    def test_multiple_sources_distinct(self):
        class Other(FakeAdapter):
            id = "other"

        other = Other()
        collector = Collector([self.adapter, other], self.pipeline.handle_reply,
                              inbox_path=Path(self._tmp.name) / "inbox2.sqlite")
        self.addCleanup(collector.inbox.close)
        self.adapter.queue.append(reply(turn_id="same", conv="c"))
        other.queue.append(SourceReply(source_id="other", source_name="另一个",
                                       conversation_id="c", turn_id="same",
                                       text="同回合不同来源", completed_at=1.0))
        self.assertEqual(collector.poll_once(), 2, "不同来源同回合不算重复")


if __name__ == "__main__":
    unittest.main()
