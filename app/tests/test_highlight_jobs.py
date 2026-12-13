"""用户点击契约：去重、停止、切换、授权、版本和证据定位（隔离模型和音频）。"""
import copy
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from ai_reader.config import AppConfig
from ai_reader.audiocache import AudioCache
from ai_reader.highlights import HighlightGenerator, LOCAL_RULES_VERSION, RULES_VERSION
from ai_reader.store import Store
from ai_reader.summarizer import Summarizer
from ai_reader.pipeline import Pipeline
from ai_reader.player import Player, StubSink
from tests.test_player import FakeEngine

TEXT = "建议先灰度上线，不是已经全量上线。\n\n因为只有测试环境通过，线上仍需验证。\n\n助手继续检查日志，请你确认是否安排试用。"


class FakeHighlights:
    def __init__(self):
        self.calls = []
        self.gate = threading.Event()
        self.gate.set()
        self.entered = threading.Event()
        self.fail = False

    def cache_engine(self, method='ai'):
        return 'fake-model' if method == 'ai' else 'local-extractive'

    def generate(self, text, **kwargs):
        self.calls.append((text, kwargs))
        self.entered.set()
        if not self.gate.wait(5):
            raise TimeoutError()
        if self.fail:
            return {'status': 'failed', 'errors': ['断网'], 'error_code': 'network'}
        return {'status': 'ready', 'method': kwargs['method'], 'engine': self.cache_engine(kwargs['method']),
                'rules_version': LOCAL_RULES_VERSION if kwargs['method'] == 'local' else RULES_VERSION,
                'speech_script': '建议先灰度上线。因为只有测试环境通过。请你确认是否安排试用。',
                'sentences': [{'text': '因为只有测试环境通过。', 'role': 'reason', 'actor': 'none',
                               'evidence': [{'paragraph': 2, 'quote': '只有测试环境通过'}]}]}


class HighlightJobsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.store = Store(root/'store.db')
        self.addCleanup(self.store.close)
        self.cache = AudioCache(root/'audio', cap_bytes=50_000_000)
        self.addCleanup(self.cache.close)
        self.sink = StubSink(block_s=.5)
        self.engine = FakeEngine()
        self.player = Player(self.engine,self.cache,sink=self.sink,prefetch_segments=0)
        self.addCleanup(self.player.shutdown)
        self.config = AppConfig()
        self.config.set('highlights_cloud_enabled', True)
        self.pipeline = Pipeline(self.config,self.store,Summarizer(engine_pref='local'),self.engine,self.cache,self.player)
        self.addCleanup(self.pipeline.highlights.close)
        self.gen = FakeHighlights()
        self.pipeline.highlights.generator = self.gen
        self.addCleanup(self.gen.gate.set)
        self.item = self.pipeline.ingest_text(TEXT,source='grok',user_question='如何上线？')

    def wait(self, predicate):
        end = time.monotonic()+3
        while time.monotonic()<end:
            if predicate():
                return
            time.sleep(.005)
        self.fail('condition not reached')

    def test_one_click_generates_and_plays_with_question(self):
        self.pipeline.highlights.start(self.item)
        self.wait(lambda:self.pipeline.highlights.status()['status']=='playing')
        self.assertEqual(self.gen.calls[0][1]['user_question'],'如何上线？')
        self.assertTrue(self.player.wait_idle(3))
        self.assertEqual(len(self.sink.calls),1)
        self.assertEqual(self.store.latest_highlight(self.item)['scope'],'reply')

    def test_duplicate_clicks_generate_and_play_once(self):
        self.gen.gate.clear()
        a=self.pipeline.highlights.start(self.item)
        b=self.pipeline.highlights.start(self.item)
        self.assertEqual(a['id'],b['id'])
        self.gen.gate.set()
        self.wait(lambda:self.pipeline.highlights.status()['status']=='playing')
        c=self.pipeline.highlights.start(self.item)
        self.assertEqual(a['id'],c['id'])
        self.assertTrue(self.player.wait_idle(3))
        self.assertEqual(len(self.gen.calls),1)
        self.assertEqual(len(self.sink.calls),1)

    def test_stop_during_generation_cannot_speak_late(self):
        self.gen.gate.clear()
        self.pipeline.highlights.start(self.item)
        self.assertTrue(self.gen.entered.wait(1))
        self.pipeline.stop()
        self.gen.gate.set()
        self.wait(lambda:not self.pipeline.highlights.inflight)
        self.assertEqual(self.sink.calls,[])
        self.assertEqual(self.pipeline.highlights.status()['status'],'cancelled')

    def test_switch_to_original_cancels_generation(self):
        self.gen.gate.clear()
        self.pipeline.highlights.start(self.item)
        self.assertTrue(self.gen.entered.wait(1))
        other=self.pipeline.ingest_text('这是另一条原文。')
        self.pipeline.play_item(other,mode='full')
        self.gen.gate.set()
        self.wait(lambda:not self.pipeline.highlights.inflight)
        self.assertTrue(self.player.wait_idle(3))
        self.assertEqual(self.player.status()['item_id'],other)
        self.assertEqual(len(self.sink.calls),1)

    def test_switch_to_new_highlight_only_new_speaks(self):
        self.gen.gate.clear()
        self.pipeline.highlights.start(self.item)
        other=self.pipeline.ingest_text('另一份方案。\n\n只有测试环境通过。',source='dsh')
        self.pipeline.highlights.start(other)
        self.gen.gate.set()
        self.wait(lambda:not self.pipeline.highlights.inflight)
        self.assertTrue(self.player.wait_idle(3))
        self.assertEqual(self.player.status()['item_id'],other)
        self.assertEqual(len(self.sink.calls),1)

    def test_failure_never_falls_back_to_full_or_local(self):
        self.gen.fail=True
        self.pipeline.highlights.start(self.item)
        self.wait(lambda:self.pipeline.highlights.status()['status']=='failed')
        self.assertEqual(self.pipeline.status()['state'],'error')
        self.assertEqual(self.sink.calls,[])
        self.assertEqual(len(self.gen.calls),1)

    def test_selected_highlights_only_plays_local_excerpts_after_explicit_choice(self):
        attempts = []

        def bogus_summary(messages):
            attempts.append(messages)
            return json.dumps({"sentences": [
                {"role": "conclusion", "actor": "none", "text": "本次报价为900元。",
                 "evidence": [{"paragraph": 1, "quote": "本次报价为120元。"}]},
                {"role": "reason", "actor": "none", "text": "馆员会记录到访人数。",
                 "evidence": [{"paragraph": 2, "quote": "馆员会记录到访人数。"}]},
            ]}, ensure_ascii=False)

        generator = HighlightGenerator(backend=bogus_summary)
        jobs = self.pipeline.highlights
        jobs.generator = generator
        selected = "本次报价为120元。\n\n馆员会记录到访人数。"
        for source in ("grok", "dsh", "codex", None):
            with self.subTest(source=source):
                job = jobs.from_selection(selected, scope="selection", source=source)
                self.wait(lambda: jobs.status()["status"] == "failed")
                report = jobs.status()
                self.assertEqual(report["id"], job["id"])
                self.assertEqual((report["method"], report["code"]), ("ai", "validation_failed"))
                self.assertIn("数字", report["message"])
                self.assertIsNone(self.store.latest_highlight(report["item_id"]))
                self.assertEqual(self.sink.calls, [])
        self.assertEqual(len(attempts), 8)

        local = jobs.start(job["item_id"], method="local")
        self.wait(lambda: jobs.status()["status"] == "playing")
        self.assertEqual(self.player.status()["mode"], "local_highlights")
        self.assertTrue(self.player.wait_idle(3))
        self.assertEqual(len(self.sink.calls), 1)
        result = self.store.get_highlight(local["cache_key"])
        self.assertEqual((result["method"], result["engine"]), ("local", "local-extractive"))
        self.assertIn("120元", result["speech_script"])
        self.assertNotIn("900元", result["speech_script"])
        for sentence in result["sentences"]:
            for evidence in sentence["evidence"]:
                self.assertIn(evidence["quote"], selected)

        jobs.from_selection(selected, scope="selection", source="grok")
        self.wait(lambda: jobs.status()["status"] == "failed")
        self.assertEqual(jobs.status()["code"], "validation_failed")
        self.assertEqual(len(self.sink.calls), 1)

    def test_other_failures_and_entry_points_do_not_switch_to_local(self):
        jobs = self.pipeline.highlights
        original = self.gen.generate
        code = "validation_failed"

        def reject_ai(text, **kwargs):
            if kwargs["method"] == "local":
                return original(text, **kwargs)
            return {"status": "failed", "error_code": code, "errors": ["例示的失败"]}

        self.gen.generate = reject_ai
        for scope, text in (("reply", "只有测试环境通过"), ("imported", TEXT)):
            with self.subTest(scope=scope):
                jobs.from_selection(text, scope=scope, source="grok")
                self.wait(lambda: jobs.status()["status"] == "failed")
                self.assertEqual(jobs.status()["code"], "validation_failed")
        code = "backend_error"
        jobs.from_selection(TEXT, scope="selection", source="grok")
        self.wait(lambda: jobs.status()["status"] == "failed")
        self.assertEqual(jobs.status()["code"], "backend_error")
        self.assertEqual(self.gen.calls, [])
        self.assertEqual(self.sink.calls, [])

    def test_stopped_selection_does_not_play_when_explicit_local_finishes(self):
        jobs = self.pipeline.highlights
        local_entered = threading.Event()
        local_release = threading.Event()
        self.addCleanup(local_release.set)
        original = self.gen.generate

        def wait_in_local(text, **kwargs):
            local_entered.set()
            if not local_release.wait(3):
                raise TimeoutError()
            return original(text, **kwargs)

        self.gen.generate = wait_in_local
        job = jobs.from_selection(TEXT, scope="selection", source="grok", method="local")
        self.assertTrue(local_entered.wait(1))
        self.assertEqual(jobs.status()["id"], job["id"])
        self.pipeline.stop()
        local_release.set()
        self.wait(lambda: not jobs.inflight)
        self.assertEqual(jobs.status()["status"], "cancelled")
        self.assertEqual(self.sink.calls, [])
        self.assertIsNone(self.store.latest_highlight(job["item_id"]))

    def test_stop_while_initial_content_read_is_blocked(self):
        entered, release = threading.Event(), threading.Event()
        original = self.store.get_content
        def delayed(item):
            entered.set()
            self.assertTrue(release.wait(3))
            return original(item)
        result=[]
        with patch.object(self.store, 'get_content', side_effect=delayed):
            thread=threading.Thread(target=lambda:result.append(self.pipeline.highlights.start(self.item)))
            thread.start()
            self.assertTrue(entered.wait(1))
            self.pipeline.stop()
            release.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result[0]['status'],'cancelled')
        self.assertEqual(self.gen.calls,[])
        self.assertEqual(self.sink.calls,[])

    def test_different_path_or_url_never_matches_by_speech_placeholder(self):
        self.pipeline.ingest_text('不要删除 /tmp/prod/config.json，等我确认。',source='grok')
        self.pipeline.ingest_text('参考 https://example.org/prod 的说明。',source='grok')
        for selected in ['/tmp/test/notes.txt', 'https://different.example/test']:
            with self.assertRaisesRegex(ValueError,'无法确定'):
                self.pipeline.highlights.from_selection(selected,scope='reply',source='grok')
        self.assertEqual(self.gen.calls,[])

    def test_selection_duplicate_click_reuses_job(self):
        self.gen.gate.clear()
        a=self.pipeline.highlights.from_selection('只有测试环境通过',scope='reply',source='grok')
        b=self.pipeline.highlights.from_selection('只有测试环境通过',scope='reply',source='grok')
        self.assertEqual(a['id'],b['id'])
        self.gen.gate.set()
        self.wait(lambda:self.pipeline.highlights.status()['status']=='playing')
        c=self.pipeline.highlights.from_selection('只有测试环境通过',scope='reply',source='grok')
        self.assertEqual(a['id'],c['id'])
        self.assertEqual(len(self.gen.calls),1)

    def test_audio_failure_then_same_button_replays_cached_script(self):
        original=self.sink.play
        def fail(*args,**kwargs): raise RuntimeError('audio unavailable')
        self.sink.play=fail
        self.pipeline.highlights.start(self.item)
        self.wait(lambda:self.player.status()['state']=='error')
        self.assertEqual(self.pipeline.highlights.status()['status'],'failed')
        self.sink.play=original
        again=self.pipeline.highlights.start(self.item)
        self.assertTrue(again['cached'])
        self.assertTrue(self.player.wait_idle(3))
        self.assertEqual(len(self.gen.calls),1)
        self.assertEqual(len(self.sink.calls),1)

    def test_failure_then_original_does_not_keep_stale_error(self):
        self.gen.fail=True
        self.pipeline.highlights.start(self.item)
        self.wait(lambda:self.pipeline.highlights.status()['status']=='failed')
        self.pipeline.play_item(self.item,mode='full')
        self.assertEqual(self.pipeline.status()['state'],'playing')
        self.assertEqual(self.pipeline.highlights.status()['status'],'cancelled')
        self.assertIsNone(self.pipeline.status()['error'])

    def test_cached_relisten_requires_no_fresh_cloud_consent(self):
        self.pipeline.highlights.start(self.item)
        self.wait(lambda:self.pipeline.highlights.status()['status']=='playing')
        self.assertTrue(self.player.wait_idle(3))
        self.config.set('highlights_cloud_enabled',False)
        self.gen.fail=True
        result=self.pipeline.highlights.start(self.item)
        self.assertTrue(result['cached'])
        self.assertEqual(len(self.gen.calls),1)
        self.assertEqual(result['status'],'playing')

    def test_consent_and_missing_key_block_cloud(self):
        self.config.set('highlights_cloud_enabled',False)
        job=self.pipeline.highlights.start(self.item)
        self.assertEqual(job['code'],'consent_required')
        self.assertEqual(self.gen.calls,[])
        self.config.set('highlights_cloud_enabled',True)
        self.pipeline.highlights.generator=None
        with patch('ai_reader.highlight_jobs.load_key',return_value=''):
            job=self.pipeline.highlights.start(self.item)
        self.assertEqual(job['code'],'missing_key')
        self.assertEqual(self.sink.calls,[])

    def test_cached_relisten_does_not_generate_twice(self):
        self.pipeline.highlights.start(self.item)
        self.wait(lambda:self.pipeline.highlights.status()['status']=='playing')
        self.assertTrue(self.player.wait_idle(3))
        job=self.pipeline.highlights.start(self.item)
        self.assertTrue(job['cached'])
        self.assertTrue(self.player.wait_idle(3))
        self.assertEqual(len(self.gen.calls),1)
        self.assertEqual(len(self.sink.calls),2)

    def test_unique_source_matching_and_ambiguous_refusal(self):
        self.gen.gate.clear()
        selection='只有测试环境通过'
        # 另一个来源同句，不可抢走匹配。
        self.pipeline.ingest_text(TEXT,source='dsh')
        job=self.pipeline.highlights.from_selection(selection,scope='reply',source='grok')
        self.assertEqual(job['item_id'],self.item)
        self.pipeline.ingest_text(TEXT,source='grok',turn_id='second')
        with self.assertRaisesRegex(ValueError,'无法确定'):
            self.pipeline.highlights.from_selection(selection,scope='reply',source='grok')
        self.gen.gate.set()

    def test_proven_grok_transcript_alias_uses_visible_reply_without_fallback(self):
        jobs = self.pipeline.highlights
        transcript_id = self.pipeline.ingest_text(
            "下面是刚才那段语音的文字稿：\n\n" + TEXT, source="grok", turn_id="transcript")
        transcript = self.store.get_content(transcript_id)
        original = self.gen.generate
        received = []

        def reject_ai(text, **kwargs):
            received.append((text, kwargs["method"]))
            if kwargs["method"] == "ai":
                return {"status": "failed", "error_code": "validation_failed"}
            return original(text, **kwargs)

        self.gen.generate = reject_ai
        with patch("ai_reader.highlight_jobs.resolve_grok_voice_transcript", return_value=transcript) as resolve:
            with self.assertRaisesRegex(ValueError, "无法确定"):
                jobs.from_selection(TEXT, scope="reply", source="grok")
            resolve.assert_not_called()
            self.config.set("enable_grok", True)
            job = jobs.from_selection(TEXT, scope="reply", source="grok")
            resolve.assert_called_once()
        self.assertEqual(job["item_id"], transcript_id)
        self.wait(lambda: jobs.status()["status"] == "failed")
        self.assertEqual(jobs.status()["scope"], "reply")
        self.assertEqual((jobs.status()["method"], jobs.status()["code"]), ("ai", "validation_failed"))
        self.assertEqual(self.sink.calls, [])
        self.assertEqual(received, [(transcript["text"], "ai")])

    def test_explicit_local_ignores_old_excerpt_rules(self):
        jobs = self.pipeline.highlights
        item = self.store.get_content(self.item)
        key = jobs._cache_key(item, "local", self.gen.cache_engine("local"))
        self.store.save_highlight(key, self.item, {
            "status": "ready", "item_id": self.item, "content_sha256": item["sha256"],
            "method": "local", "rules_version": RULES_VERSION, "speech_script": "旧版摘句。"
        })
        self.assertIsNone(jobs.latest(self.item))
        with self.assertRaisesRegex(ValueError, "旧版"):
            jobs.play_evidence(self.item, key, 0)
        jobs.start(self.item, method="local")
        self.wait(lambda: jobs.status()["status"] == "playing")
        self.assertTrue(self.player.wait_idle(3))
        self.assertEqual(jobs.latest(self.item)["rules_version"], LOCAL_RULES_VERSION)
        self.assertEqual(len(self.gen.calls), 1)

    def test_selection_and_imported_never_upgrade_to_reply(self):
        self.gen.gate.clear()
        job=self.pipeline.highlights.from_selection('只有测试环境通过',scope='selection',source='grok')
        self.assertNotEqual(job['item_id'],self.item)
        self.assertEqual(self.store.get_content(job['item_id'])['scope'],'selection')
        self.assertIsNone(self.store.get_content(job['item_id'])['user_question'])
        self.gen.gate.set()

    def test_evidence_plays_bound_original_paragraph(self):
        self.pipeline.highlights.start(self.item)
        self.wait(lambda:self.pipeline.highlights.status()['status']=='playing')
        result=self.store.latest_highlight(self.item)
        reply=self.pipeline.highlights.play_evidence(self.item,result['cache_key'],0)
        self.assertEqual(reply['paragraph'],2)
        self.wait(lambda:self.player.status()['paragraph']==2)
        self.assertEqual(self.player._current.segments[0]['tts_text'],'因为只有测试环境通过，线上仍需验证。')
        # 另一条相同正文不可借用此缓存锚点。
        other=self.pipeline.ingest_text(TEXT,source='codex')
        with self.assertRaises(ValueError):
            self.pipeline.highlights.play_evidence(other,result['cache_key'],0)

    def test_repeated_quote_refuses_false_anchor(self):
        item=self.pipeline.ingest_text(TEXT+'\n\n只有测试环境通过，但不代表验收。')
        self.pipeline.highlights.start(item)
        self.wait(lambda:self.pipeline.highlights.status()['status']=='playing')
        result=self.store.latest_highlight(item)
        with self.assertRaisesRegex(ValueError,'重复'):
            self.pipeline.highlights.play_evidence(item,result['cache_key'],0)

    def test_old_item_context_is_explicitly_missing(self):
        with self.store._lock, self.store.db:
            self.store.db.execute('DELETE FROM content_context WHERE item_id=?',(self.item,))
        item=self.store.get_content(self.item)
        self.assertIsNone(item['user_question'])
        self.assertEqual(item['scope'],'reply')

    def test_rendered_bullet_selection_recovers_full_source_and_uses_ai(self):
        original = ("原文开场。\n\n**三、结合你的需求**\n"
                    "- **能耗**：下降了12%。\n- 需要审批。\n- [说明](https://example.net/a)\n- 未上线。\n\n结束。")
        item = self.pipeline.ingest_text(original, source='grok')
        selected = "三、结合你的需求• 能耗：下降了12%。• 需要审批。• 说明• 未上线。"
        jobs = self.pipeline.highlights
        job = jobs.from_selection(selected, scope="reply", source="grok")
        self.assertEqual(job['item_id'], item)
        self.wait(lambda:jobs.status()["status"]=="playing")
        self.assertEqual(self.gen.calls[0][0], original)
        self.assertEqual(self.gen.calls[0][1]['method'], 'ai')
        self.assertEqual(self.gen.calls[0][1]['scope'], 'reply')
        self.assertTrue(self.player.wait_idle(3))
        for bad in (selected.replace("12%", "21%"), selected.replace("未上线", "已上线")):
            with self.assertRaisesRegex(ValueError,"无法确定"):
                jobs.from_selection(bad,scope="reply",source="grok")
        self.pipeline.ingest_text("另一条。"+selected,source="grok")
        with self.assertRaisesRegex(ValueError,"无法确定"):
            jobs.from_selection(selected,scope="reply",source="grok")
        self.assertEqual(len(self.gen.calls),1)

    def test_bullet_rendering_preserves_hyphens_and_negative_numbers(self):
        from ai_reader.highlight_jobs import visible_text
        self.assertEqual(visible_text("- **标题**\n- 后文"), "•标题•后文")
        for original in ("- 20元","文件-A","区间 A - B","~~~\n- 参数\n~~~","-3℃","- −3"):
            self.assertNotEqual(visible_text(original),visible_text(original.replace("-", "•")))

    def test_ai_job_rejects_local_script_even_if_backend_returns_ready(self):
        jobs = self.pipeline.highlights
        make = self.gen.generate
        def wrong_method(text, **kwargs):
            return {**make(text, **kwargs), "method":"local", "engine":"local-extractive"}
        self.gen.generate = wrong_method
        jobs.start(self.item,method="ai")
        self.wait(lambda:jobs.status()["status"]=="failed")
        self.assertEqual(jobs.status()["code"], "invalid_method")
        self.assertIsNone(self.store.latest_highlight(self.item))
        self.assertEqual(self.sink.calls, [])


    def test_codex_spreadsheet_selection_recovers_full_reply_only(self):
        source = ("开头文字。\n\n- **待确认**\n- [入口](https://example.org)\n\n"
                  "| 组别 | 数量 |\n| :--- | ---: |\n| 甲 | -12 |\n| 乙 | 9 |\n\n"
                  "下一步。\n\n工作 | 负责人\n---|---\n记录|林老师\n核对|宋老师\n\n未完成。")
        selected = "开头文字。• 待确认• 入口组别\t数量甲-12乙9下一步。工作负责人记录林老师核对宋老师未完成。"
        key = self.pipeline.ingest_text(source, source='codex')
        jobs = self.pipeline.highlights
        job = jobs.from_selection(selected, scope='reply', source='codex')
        self.assertEqual(job["item_id"], key)
        self.wait(lambda: jobs.status()["status"] == "playing")
        self.assertEqual(self.gen.calls[0][0], source)
        self.assertTrue(self.player.wait_idle(3))
        from ai_reader.highlight_jobs import reply_matches
        items = self.store.find_source_candidates('codex')
        for selection in (selected.replace('• ',''), selected[16:], selected.replace("入口","入口\ufffc")):
            self.assertEqual([r['id'] for r in reply_matches(items,selection,'codex')], [key])
        for selection in (selected.replace('-12','12'), selected.replace('未完成','完成'),
                          selected.replace('甲-12乙9','甲9乙-12'), selected+'别的回复'):
            self.assertFalse(reply_matches(items,selection,'codex'))
        self.pipeline.ingest_text("另一个开头。"+source, source='codex')
        with self.assertRaisesRegex(ValueError,"无法确定"):
            jobs.from_selection(selected,scope="reply",source="codex")

    def test_dsh_visible_progress_must_come_from_same_completed_turn(self):
        from ai_reader.sources.dsh import DshAdapter
        from tests.test_sources import write_dsh_session
        root = Path(self.tmp.name)/"dsh"
        sid = "session-test17"
        final = "## 检查结果\n\n|标题|数值|\n|---|---|\n|库存|15|\n\n- 仍需核实。"
        steps = ["我先核对一下。", "正在查看变动。", final]
        selected = "我先核对一下。正在查看变动。检查结果标题数值库存15• 仍需核实。"
        item = self.pipeline.ingest_text(final, source='dsh', thread_id='dsh/'+sid, turn_id="turn2")
        jobs = self.pipeline.highlights
        def check_rejected():
            with self.assertRaisesRegex(ValueError,"无法确定"):
                jobs.from_selection(selected,scope="reply",source="dsh")
        with patch("ai_reader.highlight_jobs.DshAdapter",side_effect=lambda:DshAdapter(root=root)):
            write_dsh_session(root, sid, {1: {"steps":steps[:2]}, 2: {"steps":[final]}})
            self.config.set('enable_dsh',True)
            check_rejected()
            write_dsh_session(root, sid, {2: {"steps":steps, "end":"aborted"}})
            check_rejected()
            write_dsh_session(root, sid, {2: {"steps":steps}})
            self.config.set('enable_dsh',False)
            check_rejected()
            self.config.set('enable_dsh',True)
            with self.assertRaisesRegex(ValueError,"无法确定"):
                jobs.from_selection("其他消息"+selected,scope="reply",source="dsh")
            result = jobs.from_selection(selected,scope="reply",source="dsh")
            self.assertEqual(result["item_id"],item)
            self.wait(lambda:jobs.status()['status']=="playing")
            self.assertTrue(self.player.wait_idle(3))
            jobs.from_selection(selected,scope="selection",source="dsh")
            self.wait(lambda:jobs.status()['status']=="playing")
            self.assertEqual([c[0] for c in self.gen.calls],[final,selected])
            self.assertEqual([c[1]['scope'] for c in self.gen.calls],['reply','selection'])

    def test_table_only_renders_aligned_rows_outside_fences(self):
        from ai_reader.highlight_jobs import visible_text
        self.assertEqual(visible_text("|甲|值|\n|---|---|\n|a\\|b|-3|"), "甲值a|b-3")
        for raw in ("甲|乙\n--|--|--\n1|2", "命令 | 管道", "~~~\na|b\n--|--\n1|2\n~~~", "A | B\n -1 | 8"):
            self.assertIn("|",visible_text(raw))

    def test_universal_selection_has_no_source_or_question_even_on_exact_match(self):
        for source in ("dsh", "grok", "codex"):
            self.config.set("enable_" + source, False)
        job = self.pipeline.highlights.from_selection(TEXT, scope="selection", source=None)
        self.wait(lambda: self.pipeline.highlights.status()["status"] == "playing")
        self.assertNotEqual(job["item_id"], self.item)
        self.assertEqual(self.store.get_content(job["item_id"])["source"], "manual")
        self.assertEqual(len(self.gen.calls), 1)
        text, request = self.gen.calls[0]
        self.assertEqual(text, TEXT)
        self.assertEqual(request["scope"], "selection")
        self.assertIsNone(request["user_question"])
        self.assertEqual(request["method"], "ai")

    def test_length_limit_not_silent_truncation(self):
        item=self.pipeline.ingest_text('长'*20001)
        with self.assertRaisesRegex(ValueError,'20,000'):
            self.pipeline.highlights.start(item)
        self.assertEqual(self.gen.calls,[])

if __name__=='__main__': unittest.main()
