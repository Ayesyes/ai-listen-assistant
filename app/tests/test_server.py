"""阶段2测试：Web 服务 API（手动控制：摘要提取、朗读、停止）。"""
import json
import tempfile
import unittest
import urllib.request
from pathlib import Path

from ai_reader.audiocache import AudioCache
from ai_reader.collector import Collector
from ai_reader.config import AppConfig
from ai_reader.pipeline import Pipeline
from ai_reader.player import Player, StubSink
from ai_reader.server import serve_in_thread
from ai_reader.store import Store
from ai_reader.summarizer import Summarizer
from ai_reader.tts import VoiceRegistry
from tests.test_player import FakeEngine

REPLY = """\
结论：建议先用小流量验证支付回调，再全量上线。

需要你确认：是否同意本周五暂停新功能发布。
"""


class ServerApiTest(unittest.TestCase):
    def setUp(self):
        import os

        from ai_reader import paths
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        # 隔离真实运行目录，测试不污染用户配置
        os.environ[paths.ENV_CACHE_DIR] = str(base / "cache")
        os.environ[paths.ENV_DATA_DIR] = str(base / "data")
        self.addCleanup(os.environ.pop, paths.ENV_CACHE_DIR, None)
        self.addCleanup(os.environ.pop, paths.ENV_DATA_DIR, None)

        class Ctx:
            pass

        self.ctx = Ctx()
        self.ctx.config = AppConfig()
        self.ctx.config.values.update({"default_voice": "Serena", "speed": 1.0})
        self.ctx.store = Store(base / "store.sqlite")
        self.addCleanup(self.ctx.store.close)
        self.ctx.engine = FakeEngine()
        self.ctx.voices = VoiceRegistry(base / "voices.json")
        self.ctx.cache = AudioCache(base / "audio", cap_bytes=50_000_000)
        self.addCleanup(self.ctx.cache.close)
        self.ctx.sink = StubSink()
        self.ctx.player = Player(self.ctx.engine, self.ctx.cache,
                                 sink=self.ctx.sink,
                                 on_event=self.ctx.store.log_event)
        self.addCleanup(self.ctx.player.shutdown)
        self.ctx.pipeline = Pipeline(self.ctx.config, self.ctx.store,
                                     Summarizer(engine_pref="local"),
                                     self.ctx.engine, self.ctx.cache,
                                     self.ctx.player)
        self.addCleanup(self.ctx.pipeline.highlights.close)
        self.ctx.collector = Collector([], self.ctx.pipeline.handle_reply,
                                       inbox_path=base / "inbox.sqlite")
        self.addCleanup(self.ctx.collector.inbox.close)

        self.server, self.thread = serve_in_thread(self.ctx, port=0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(self.server.shutdown)

    def _req(self, method, path, body=None):
        data = json.dumps(body or {}).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def test_foreign_host_and_origin_cannot_access_settings(self):
        for headers in [ {'Host':'attacker.example'},
                         {'Content-Type':'application/json','Origin':'https://attacker.example'} ]:
            req=urllib.request.Request(self.base+'/api/highlights-settings',data=b'{"enabled":true}',
                                       headers=headers)
            with self.assertRaises(urllib.error.HTTPError) as raised:
                urllib.request.urlopen(req,timeout=3)
            self.assertEqual(raised.exception.code,403)
        req=urllib.request.Request(self.base+'/api/items',headers={'Host':'attacker.example'})
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(req,timeout=3)
        self.assertEqual(raised.exception.code,403)
        self.assertFalse(self.ctx.config.get('highlights_cloud_enabled'))

    def test_highlights_api_consent_and_private_key(self):
        from ai_reader.credentials import key_path
        code, setting = self._req('GET', '/api/highlights-settings')
        self.assertEqual(code, 200)
        self.assertFalse(setting['enabled'])
        secret = 'test-private-dashscope-key'
        code, setting = self._req('POST', '/api/highlights-settings', {'enabled': True, 'api_key': secret})
        self.assertEqual(code, 200)
        self.assertTrue(setting['key_present'])
        self.assertNotIn(secret, json.dumps(setting))
        self.assertEqual(key_path().stat().st_mode & 0o777, 0o600)
        self.assertNotIn(secret, json.dumps(self._req('GET', '/api/config')[1]))
        self.assertNotIn(secret, json.dumps(self._req('GET', '/api/events')[1]))

    def test_glm_settings_roundtrip_and_provider_consent(self):
        code, settings=self._req('POST','/api/highlights-settings', {
            'provider':'glm','model':'glm-4.5-flash','api_key':'fake-glm-standard-key','enabled':True})
        self.assertEqual(code,200)
        self.assertEqual(settings['provider'],'glm')
        self.assertTrue(settings['key_present'])
        self.assertIn('智谱',settings['disclosure'])
        self.assertNotIn('fake-glm-standard-key',json.dumps(settings))
        code, settings=self._req('POST','/api/highlights-settings', {'provider':'dashscope'})
        self.assertFalse(settings['enabled'], '切换服务商未明确同意时必须关闭云调用')
        self.assertFalse(settings['key_present'])
        self.assertEqual(settings['model'],'qwen-flash')

    def test_highlights_api_stop_while_generating(self):
        from tests.test_highlight_jobs import FakeHighlights
        gen=FakeHighlights(); gen.gate.clear()
        self.addCleanup(gen.gate.set)
        self.ctx.pipeline.highlights.generator=gen
        self.ctx.config.set('highlights_cloud_enabled', True)
        item=self.ctx.pipeline.ingest_text(REPLY,source='grok')
        path=f'/api/items/{item}/listen-highlights'
        code, a=self._req('POST',path,{})
        code, b=self._req('POST',path,{})
        self.assertEqual(code,202)
        self.assertEqual(a['id'],b['id'])
        self.assertTrue(gen.entered.wait(1))
        p=self._req('GET','/api/status')[1]['player']
        self.assertTrue(p['preparing'])
        self.assertEqual(p['message'],'正在整理重点')
        self._req('POST','/api/stop',{})
        gen.gate.set()
        self.assertEqual(self._req('GET','/api/status')[1]['player']['highlight_job']['status'], 'cancelled')
        self.assertEqual(self.ctx.sink.calls,[])

    def test_old_ai_highlight_not_shown_or_reused_for_evidence(self):
        from ai_reader.highlights import RULES_VERSION

        item = self.ctx.pipeline.ingest_text(REPLY, source='grok')
        text_hash = self.ctx.store.get_content(item)['sha256']
        stale = {'item_id': item, 'content_sha256': text_hash, 'cache_key': 'stale',
                 'status': 'ready', 'method': 'ai', 'rules_version': 'old-rules'}
        self.ctx.store.save_highlight('stale', item, stale)
        self.assertIsNone(self._req('GET', '/api/items')[1][0]['highlight'])
        self.assertIsNone(self._req('GET', f'/api/items/{item}')[1]['highlight'])
        code, payload = self._req('POST', f'/api/items/{item}/play-evidence',
                                  {'cache_key': 'stale', 'sentence_index': 0})
        self.assertEqual(code, 400)
        self.assertIn('旧版校验', payload['error'])

        current = {**stale, 'cache_key': 'current', 'rules_version': RULES_VERSION,
                   'strict_validation': False, 'validation_note': '宽松校验'}
        self.ctx.store.save_highlight('current', item, current)
        self.assertEqual(self._req('GET', '/api/items')[1][0]['highlight'], current)

    def test_general_config_cannot_bypass_model_settings(self):
        for body in ({'highlights_cloud_enabled': True}, {'highlights_provider': 'untrusted'},
                     {'highlights_model':'other-model'}):
            code,_=self._req('POST','/api/config',body)
            self.assertEqual(code,400)
        self.assertFalse(self.ctx.config.get('highlights_cloud_enabled'))
        self.assertEqual(self.ctx.config.get('highlights_provider'),'dashscope')

    def test_highlights_ambiguous_selection_never_plays(self):
        self.ctx.pipeline.ingest_text(REPLY,source='grok',turn_id='a')
        self.ctx.pipeline.ingest_text(REPLY,source='grok',turn_id='b')
        code, response=self._req('POST','/api/highlights-selection',
                                 {'text':'建议先用小流量验证支付回调','scope':'reply','source':'grok'})
        self.assertEqual(code,400)
        self.assertIn('无法确定',response['error'])
        self.assertEqual(self.ctx.sink.calls,[])

    def test_index_page_served(self):
        req = urllib.request.Request(self.base + "/")
        with urllib.request.urlopen(req, timeout=5) as resp:
            html = resp.read().decode()
        self.assertIn("AI 听读助手", html)
        self.assertIn("不会自动朗读", html)

    def test_full_manual_flow_over_api(self):
        # 1) 入库
        item_id = self.ctx.pipeline.ingest_text(REPLY, source="dsh",
                                                thread_id="dsh/s", turn_id="turn1")
        # 2) 列表可见
        code, items = self._req("GET", "/api/items")
        self.assertEqual(code, 200)
        self.assertEqual(items[0]["id"], item_id)
        self.assertFalse(items[0]["has_summary"])
        self.assertEqual(self.ctx.sink.calls, [], "列表可见 ≠ 自动播放")

        # 3) 手动提取摘要
        code, summary = self._req("POST", f"/api/items/{item_id}/summarize", {})
        self.assertEqual(code, 200)
        self.assertEqual(summary["status"], "ready")
        self.assertTrue(summary["items"])
        self.assertEqual(self.ctx.sink.calls, [], "提取摘要 ≠ 自动播放")

        # 4) 手动朗读摘要
        code, report = self._req("POST", f"/api/items/{item_id}/play",
                                 {"mode": "summary", "voice": "Serena"})
        self.assertEqual(code, 200)
        self.assertEqual(report["mode"], "summary")
        self.assertTrue(self.ctx.player.wait_idle(10))
        self.assertGreaterEqual(len(self.ctx.sink.calls), 1)

        # 5) 停止
        code, result = self._req("POST", "/api/stop", {})
        self.assertEqual(code, 200)
        self.assertTrue(result["ok"])

    def test_status_endpoint(self):
        code, status = self._req("GET", "/api/status")
        self.assertEqual(code, 200)
        self.assertIn("player", status)
        self.assertIn("sources", status)
        self.assertIn("cache", status)
        self.assertIsNone(status["source_label"])
        self.assertCountEqual(status["voices"], ["Serena", "Uncle_Fu"])
        self.assertNotIn("item_preview", status)

    def test_playback_settings_idle_persist_and_supply_defaults(self):
        code, body = self._req("POST", "/api/playback-settings",
                               {"voice": "Uncle_Fu", "rate": 1.3})
        self.assertEqual(code, 200)
        self.assertEqual((body["voice"], body["rate"]), ("Uncle_Fu", 1.3))
        self.assertEqual(body["player"]["state"], "idle")
        self.assertEqual(AppConfig.load().get("default_voice"), "Uncle_Fu")
        self.assertEqual(AppConfig.load().get("speed"), 1.3)
        self.assertEqual(self.ctx.sink.calls, [])
        item_id = self.ctx.pipeline.ingest_text(REPLY, source="manual")
        code, play = self._req("POST", f"/api/items/{item_id}/play", {"mode": "full"})
        self.assertEqual((code, play["voice"]), (200, "Uncle_Fu"))
        self.assertTrue(self.ctx.player.wait_idle(5))
        self.assertTrue(all(c["rate"] == 1.3 for c in self.ctx.sink.calls))

    def test_playback_settings_validate_before_mutating(self):
        for invalid in [{"voice": "unknown", "rate": 1.2}, {"rate": True},
                        {"rate": 3.0}, {"voice": None}, {"rate": "1.1"}, {}]:
            with self.subTest(invalid=invalid):
                self.assertEqual(self._req("POST", "/api/playback-settings", invalid)[0], 400)
        self.assertEqual((self.ctx.config.get("default_voice"), self.ctx.player.rate),
                         ("Serena", 1.0))

    def test_playback_settings_keeps_source_and_pause(self):
        self.ctx.sink.block_s = 1.0
        for source, label in [("dsh", "DeepSeek Harness"), ("codex", "Codex"),
                              ("grok", "Grok Bot"), ("manual", "复制内容")]:
            item_id = self.ctx.pipeline.ingest_text(REPLY, source=source)
            self.ctx.pipeline.play_item(item_id, mode="full")
            self.assertEqual(self._req("POST", "/api/pause", {})[0], 200)
            voice = "Uncle_Fu" if self.ctx.config.get("default_voice") == "Serena" else "Serena"
            code, status = self._req("POST", "/api/playback-settings", {"voice": voice})
            self.assertEqual(code, 200)
            self.assertEqual(status["source_label"], label)
            self.assertNotIn(REPLY[:10], json.dumps(status, ensure_ascii=False))
            self.assertEqual(status["player"]["voice"], voice)
            self.assertEqual(status["player"]["state"], "paused")
        self.assertEqual(self._req("POST", "/api/stop", {})[0], 200)
        self.assertIsNone(self._req("GET", "/api/status")[1]["source_label"])

    def test_manual_ingest_endpoint(self):
        code, result = self._req("POST", "/api/ingest", {"text": "粘贴的内容。"})
        self.assertEqual(code, 200)
        self.assertIn("item_id", result)
        code, items = self._req("GET", "/api/items")
        self.assertEqual(items[0]["status"], "received")
        self.assertEqual(self.ctx.sink.calls, [], "导入不等于播放")
        code, _ = self._req("POST", "/api/ingest", {"text": "   "})
        self.assertEqual(code, 400)

    def test_retry_playback_endpoint(self):
        code, body = self._req("POST", "/api/retry-playback", {})
        self.assertEqual(code, 409)

        class PortAudioError(Exception):
            pass

        original = self.ctx.sink.play
        calls = {"count": 0}

        def fail_once(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise PortAudioError("output unavailable")
            return original(*args, **kwargs)

        self.ctx.sink.play = fail_once
        item_id = self.ctx.pipeline.ingest_text(REPLY, source="grok")
        self.ctx.pipeline.play_item(item_id, mode="full")
        self.assertTrue(self.ctx.player.wait_idle(5))
        code, status = self._req("GET", "/api/status")
        self.assertEqual(status["player"]["state"], "error")
        self.assertEqual(status["source_label"], "Grok Bot")
        code, retried = self._req("POST", "/api/retry-playback", {})
        self.assertEqual(code, 200)
        self.assertTrue(retried["ok"])
        self.assertTrue(self.ctx.player.wait_idle(5))
        self.assertEqual(self.ctx.player.status()["state"], "idle")

    def test_unknown_item_404(self):
        code, body = self._req("POST", "/api/items/deadbeef/summarize", {})
        self.assertEqual(code, 404)

    def test_config_update(self):
        code, cfg = self._req("POST", "/api/config", {"speed": 1.2})
        self.assertEqual(code, 200)
        self.assertEqual(cfg["speed"], 1.2)

    def test_pause_resume(self):
        self.ctx.sink.block_s = 1.0
        item_id = self.ctx.pipeline.ingest_text(REPLY, source="manual")
        self.ctx.pipeline.play_item(item_id, mode="full")
        code, _ = self._req("POST", "/api/pause", {})
        self.assertEqual(code, 200)
        self.assertEqual(self.ctx.player.status()["state"], "paused")
        self._req("POST", "/api/resume", {})
        self.assertEqual(self.ctx.player.status()["state"], "playing")
        self._req("POST", "/api/stop", {})
        self.ctx.player.wait_idle(5)


if __name__ == "__main__":
    unittest.main()
