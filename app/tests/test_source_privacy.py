"""自动接入与历史范围的隔离验收。"""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib import error, request

from ai_reader import paths
from ai_reader.config import AppConfig, SOURCE_ENABLE_KEYS
from ai_reader.player import StubSink
from ai_reader.runtime import SOURCE_ADAPTERS, build_context
from ai_reader.server import serve_in_thread
from ai_reader.sources import CodexAdapter, DshAdapter, GrokAdapter
from tests import helpers
from tests.test_player import FakeEngine
from tests.test_sources import grok_answer, write_dsh_session, write_grok_blob


class SourcePrivacyTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.enterContext(patch.dict("os.environ", {
            paths.ENV_DATA_DIR: str(self.base / "data"),
            paths.ENV_CACHE_DIR: str(self.base / "cache"),
            "DASHSCOPE_API_KEY": "test-environment-key",
        }))

    def test_first_run_is_local_and_missing_preferences_do_not_enable_sources(self):
        ctx = build_context(engine=FakeEngine(), sink=StubSink())
        self.addCleanup(ctx.collector.inbox.close)
        self.addCleanup(ctx.close)
        self.assertEqual(ctx.collector.adapters, [])
        self.assertEqual(ctx.config.get("history_lookback_hours"), 0)
        self.assertFalse(ctx.config.get("highlights_cloud_enabled"))
        self.assertEqual([b.name for b in ctx.summarizer.backends], [ctx.summarizer.local.name])
        manual_id = ctx.pipeline.ingest_text("本地手动导入的一段文字", scope="imported")
        self.assertEqual(ctx.store.get_content(manual_id)["source"], "manual")
        self.assertTrue(all(not AppConfig.load().get(key) for key in SOURCE_ENABLE_KEYS))

    def test_legacy_defaults_and_explicit_values_migrate_on_save(self):
        path = AppConfig().path
        path.parent.mkdir()
        legacy = {"enable_dsh": False, "enable_grok": True, "speed": 1.3}
        path.write_text(json.dumps(legacy), "utf-8")
        config = AppConfig.load()
        self.assertEqual((config.get("enable_codex"), config.get("enable_dsh"),
                          config.get("enable_grok")), (True, False, True))
        self.assertEqual(config.get("history_lookback_hours"), 168)
        self.assertEqual(config.get("summary_engine"), "auto")
        self.assertEqual(json.loads(path.read_text("utf-8")), legacy)

        config.set("enable_grok", False)
        config.set("history_lookback_hours", 2.5)
        config.set("summary_engine", "local")
        config.save()
        config = AppConfig.load()
        self.assertFalse(config.get("enable_grok"))
        self.assertEqual(config.get("history_lookback_hours"), 2.5)
        self.assertEqual(config.get("summary_engine"), "local")
        self.assertEqual(config.get("speed"), 1.3)
        self.assertEqual(list(path.parent.glob(".config-*")), [])

    def test_wrong_types_do_not_enable_sources_or_history(self):
        path = AppConfig().path
        path.parent.mkdir()
        for raw in ([], {}, {"unknown": True}, {
                "source_privacy_version": 1, "enable_grok": "false",
                "history_lookback_hours": True, "summary_engine": "invalid",
        }, {
                "source_privacy_version": 1, "history_lookback_hours": 10 ** 500,
        }):
            path.write_text(json.dumps(raw), "utf-8")
            config = AppConfig.load()
            self.assertTrue(all(not config.get(key) for key in SOURCE_ENABLE_KEYS))
            self.assertEqual(config.get("history_lookback_hours"), 0)
            self.assertEqual(config.get("summary_engine"), "local")

    def test_running_server_enables_only_selected_source_and_stops_importing_after_disable(self):
        grok_root = self.base / "fixture"
        grok_root.mkdir()
        old_time = time.time() - 3600
        old = grok_answer("old", "合成历史回复", when=old_time)
        write_grok_blob(grok_root, "fixture.blob", [old])

        class FixtureGrok(GrokAdapter):
            def __init__(self, lookback_hours):
                super().__init__(root=grok_root, lookback_hours=lookback_hours)

        self.enterContext(patch.dict(SOURCE_ADAPTERS, grok=FixtureGrok))
        ctx = build_context(engine=FakeEngine(), sink=StubSink())
        self.addCleanup(ctx.collector.inbox.close)
        self.addCleanup(ctx.close)
        imported = threading.Event()
        on_reply = ctx.collector.on_reply

        def record(reply):
            on_reply(reply)
            imported.set()

        ctx.collector.on_reply = record
        ctx.collector.poll_interval = 0.01
        ctx.collector.start()
        server, thread = serve_in_thread(ctx, port=0)
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        base_url = f"http://127.0.0.1:{server.server_port}"

        def api(route, payload=None):
            body = None if payload is None else json.dumps(payload).encode()
            req = request.Request(base_url + route, data=body, headers={"Content-Type": "application/json"})
            try:
                with request.urlopen(req, timeout=3) as response:
                    return response.status, json.load(response)
            except error.HTTPError as exc:
                with exc:
                    return exc.code, json.load(exc)

        route = "/api/source-settings"
        self.assertTrue(all(not source["enabled"] for source in api(route)[1]["sources"]))
        self.assertEqual(api("/api/config", {"enable_grok": True})[0], 400)
        for bad in ({"enabled": {"grok": "yes"}}, {"enabled": {"unsupported": True}},
                    {"enabled": {"grok": True}, "history_lookback_hours": -1},
                    {"enabled": {"grok": True}, "history_lookback_hours": True},
                    {"enabled": {"grok": True}, "history_lookback_hours": 1e100},
                    {"enabled": {"grok": True}, "history_lookback_hours": 10 ** 500}):
            self.assertEqual(api(route, bad)[0], 400)
        self.assertFalse(ctx.collector.adapters)
        self.assertFalse(ctx.store.list_content())

        self.assertEqual(api(route, {"enabled": {"grok": True}})[0], 200)
        self.assertEqual([a.id for a in ctx.collector.adapters], ["grok"])
        ctx.collector.poll_once()
        self.assertFalse(ctx.store.list_content(), "0 小时不回填旧回复")
        self.assertEqual(api(route, {"history_lookback_hours": 2})[0], 200)
        self.assertTrue(imported.wait(2))
        self.assertEqual([item["text"] for item in ctx.store.list_content()], ["合成历史回复"])

        self.assertEqual(api(route, {"enabled": {"grok": False}})[0], 200)
        write_grok_blob(grok_root, "fixture.blob", [old, grok_answer("new", "关闭后新增回复",
                                                                    when=time.time(), seq=2)])
        self.assertEqual(ctx.collector.poll_once(), 0)
        self.assertFalse(ctx.collector.adapters)
        self.assertFalse(AppConfig.load().get("enable_grok"))
        self.assertEqual(AppConfig.load().get("history_lookback_hours"), 2)
        self.assertEqual([item["text"] for item in ctx.store.list_content()], ["合成历史回复"])
        self.assertEqual(api("/api/ingest", {"text": "关闭来源后仍可手动导入"})[0], 200)

    def test_zero_hour_window_skips_undated_replies_for_each_adapter(self):
        now = time.time()
        unknown, new = "无完成时间的合成回复", "有完成时间的合成回复"

        sid = "00000000-0000-4000-8000-000200000001"
        codex_root = self.base / "codex"
        codex_root.mkdir()
        rows = helpers.completed_turn_rows("undated", unknown, completed_at="")
        rows[-1].pop("timestamp")
        helpers.write_rollout(
            codex_root / f"rollout-2026-11-19T00-00-00-{sid}.jsonl",
            [helpers.meta_row(sid), *rows,
             *helpers.completed_turn_rows("new", new, completed_at=str(now + 1))],
        )

        dsh_root = self.base / "dsh"
        write_dsh_session(dsh_root, "fixture", {
            1: {"steps": [unknown], "end_time": 0},
            2: {"steps": [new], "end_time": now + 1},
        })

        grok_root = self.base / "grok"
        grok_root.mkdir()
        undated = grok_answer("undated", unknown)
        undated.pop("timestampMs")
        write_grok_blob(grok_root, "fixture.blob", [
            undated, grok_answer("new", new, when=now + 1, seq=2),
        ])

        for adapter, root in ((CodexAdapter, codex_root), (DshAdapter, dsh_root),
                              (GrokAdapter, grok_root)):
            with self.subTest(source=adapter.id):
                current = adapter(root, start_time=now, lookback_hours=0)
                self.assertEqual([r.text for r in current.poll()], [new])
                history = adapter(root, start_time=now, lookback_hours=2)
                self.assertCountEqual([r.text for r in history.poll()], [unknown, new])
