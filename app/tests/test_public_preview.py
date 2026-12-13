"""源码预览版的入口、数据范围与本地朗读契约。"""
import io
import json
import tempfile
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from ai_reader import cli, paths
from ai_reader.config import AppConfig
from ai_reader.highlights import RULES_VERSION
from ai_reader.player import StubSink
from ai_reader.runtime import build_context
from ai_reader.server import serve_in_thread
from tests.test_player import FakeEngine


TEXT = "这是用于验收的原文。\n\n这一段也需要完整朗读。"


class PublicPreviewTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.enterContext(patch.dict("os.environ", {
            paths.ENV_DATA_DIR: str(base / "data"), paths.ENV_CACHE_DIR: str(base / "cache")
        }))
        old_config = AppConfig()
        old_config.set("highlights_cloud_enabled", True)
        old_config.set("summary_engine", "auto")
        old_config.save()
        self.sink = StubSink(block_s=2)
        self.ctx = build_context(engine=FakeEngine(), sink=self.sink, adapters=[], public_preview=True)
        self.addCleanup(self.ctx.close)
        self.server, self.thread = serve_in_thread(self.ctx, port=0)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def request(self, path, body=None):
        req = urllib.request.Request(self.url + path,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        try:
            response = urllib.request.urlopen(req, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            data = response.read().decode()
            return response.code, json.loads(data) if path != "/" else data

    def test_preview_offers_sources_and_history_settings(self):
        code, html = self.request("/")
        self.assertEqual(code, 200)
        self.assertIn('<html lang="zh-CN" data-public-preview="true">', html)
        self.assertTrue(self.request("/api/status")[1]["public_preview"])
        sources = self.request("/api/source-settings")[1]["sources"]
        self.assertEqual({source["id"] for source in sources}, {"grok", "dsh", "codex"})
        self.assertFalse(any(source["enabled"] for source in sources))
        self.assertEqual(self.request("/api/source-settings", {"history_lookback_hours": 6})[0], 200)
        self.assertEqual(self.request("/api/history-settings", {"content_retention_days": 4})[0], 200)
        self.assertEqual(self.request("/api/history-settings")[1]["content_retention_days"], 4)

    def test_preview_hides_cloud_and_cached_generated_content(self):
        item_id = self.request("/api/ingest", {"text": TEXT})[1]["item_id"]
        self.ctx.store.save_summary(item_id, {"speech_script": "仅用于旧版摘要的片段。"})
        self.ctx.store.save_highlight("old-ai", item_id, {
            "method": "ai", "rules_version": RULES_VERSION, "speech_script": "仅用于旧版听稿的片段。"
        })
        with (
            patch("ai_reader.server.load_key", side_effect=AssertionError("unexpected credential read")),
            patch("ai_reader.server.save_key", side_effect=AssertionError("unexpected credential write")),
            patch.object(self.ctx.pipeline.highlights, "start", side_effect=AssertionError("unexpected model call")),
        ):
            for path, body in (
                ("/api/highlights-settings", None),
                ("/api/highlights-settings", {"enabled": True, "api_key": "fixture"}),
                ("/api/highlights-selection", {"text": TEXT}),
                ("/api/highlights-selection", {"text": TEXT, "method": "local"}),
                (f"/api/items/{item_id}/listen-highlights", {}),
                (f"/api/items/{item_id}/play-evidence", {}),
                (f"/api/items/{item_id}/summarize", {}),
                (f"/api/items/{item_id}/play", {"mode": "summary"}),
                ("/api/config", {"summary_engine": "auto"}),
            ):
                with self.subTest(path=path, body=body):
                    self.assertEqual(self.request(path, body)[0], 403)
        settings = self.request("/api/config")[1]
        self.assertFalse(any(key.startswith(("highlights_", "summary_")) for key in settings))
        self.assertTrue(self.ctx.config.get("highlights_cloud_enabled"))
        self.assertEqual(self.ctx.config.get("summary_engine"), "auto")
        self.assertEqual(self.ctx.summarizer.engine_pref, "local")
        item = self.request("/api/items")[1][0]
        self.assertIsNone(item["highlight"])
        self.assertFalse(item["has_summary"])
        detail = self.request(f"/api/items/{item_id}")[1]
        self.assertEqual(detail["text"], TEXT)
        self.assertIsNone(detail["summary"])
        self.assertIsNone(detail["highlight"])

    def test_preview_plays_original_and_exact_selection(self):
        item_id = self.request("/api/ingest", {"text": TEXT})[1]["item_id"]
        code, report = self.request(f"/api/items/{item_id}/play", {})
        self.assertEqual((code, report["mode"]), (200, "full"))
        self.assertEqual(self.request("/api/pause", {})[1]["status"]["state"], "paused")
        self.assertEqual(self.request("/api/resume", {})[1]["status"]["state"], "playing")
        self.assertEqual(self.request("/api/stop", {})[1]["status"]["state"], "stopped")
        self.assertEqual(self.request("/api/play-selection", {"text": TEXT, "mode": "to_end"})[0], 403)
        code, report = self.request("/api/play-selection", {"text": "这是用于验收的原文"})
        self.assertEqual((code, report["mode"]), (200, "selection"))
        self.assertEqual(self.ctx.player.status()["mode"], "selection_selection")
        self.assertEqual(self.ctx.player._current.segments[0]["tts_text"], "这是用于验收的原文")
        self.assertEqual(self.request("/api/clear-history", {"confirm": True})[0], 200)
        self.assertEqual(self.request("/api/items")[1], [])

    def test_preview_only_retries_plain_playback(self):
        item = self.ctx.pipeline.ingest_text(TEXT)
        play = self.sink.play
        self.sink.play = Mock(side_effect=RuntimeError("fixture audio error"))
        self.assertEqual(self.request(f"/api/items/{item}/play", {})[0], 200)
        self.assertTrue(self.ctx.player.wait_idle(5))
        self.assertEqual(self.ctx.player.status()["state"], "error")
        self.sink.play = play
        with patch.object(self.ctx.pipeline, "retry_playback", side_effect=AssertionError("unexpected highlight retry")):
            self.assertEqual(self.request("/api/retry-playback", {})[0], 200)
        self.request("/api/stop", {})
        with patch.object(self.ctx.player, "status", return_value={"item_id": item, "mode": "highlights"}):
            self.assertEqual(self.request("/api/retry-playback", {})[0], 403)


class PublicPreviewCliTest(unittest.TestCase):
    def test_export_marker_activates_public_serve_and_disables_hidden_flags(self):
        with tempfile.TemporaryDirectory() as temp:
            marker = Path(temp) / "PUBLIC_PREVIEW"
            with patch("ai_reader.runtime.PUBLIC_PREVIEW_MARKER", marker):
                self.assertEqual(cli.build_parser().parse_args(["play", "item"]).mode, "summary")
                marker.touch()
                parser = cli.build_parser()
                self.assertEqual(parser.parse_args(["play", "item"]).mode, "full")
                self.assertEqual(parser.parse_args(["play-selection", "-"]).mode, "selection")
                for args in (["ingest", "-", "--summarize"], ["play", "item", "--mode", "summary"],
                             ["play-selection", "-", "--mode", "to_end"]):
                    with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                        parser.parse_args(args)
                with (
                    patch("ai_reader.cli.build_context") as make_context,
                    patch("ai_reader.cli.serve_in_thread", return_value=(Mock(), None)),
                    patch("ai_reader.cli.time.sleep", side_effect=KeyboardInterrupt),
                    redirect_stdout(io.StringIO()),
                ):
                    make_context.return_value.collector.adapters = []
                    make_context.return_value.close.return_value = {}
                    self.assertEqual(cli.main(["serve", "--port", "1234"]), 0)
                    make_context.assert_called_once_with(public_preview=True)

    def test_public_cli_cannot_save_cloud_settings(self):
        config = AppConfig()
        with (
            patch("ai_reader.cli.is_public_preview", return_value=True),
            patch("ai_reader.cli.AppConfig.load", return_value=config),
            patch.object(config, "save") as save,
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(cli.main(["config", "--set", "highlights_cloud_enabled=true"]), 2)
            save.assert_not_called()
            self.assertFalse(config.get("highlights_cloud_enabled"))
