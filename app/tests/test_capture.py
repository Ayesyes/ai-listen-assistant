"""阶段1测试：自动取文（捕获、校验、去重、fail-closed、真实会话回放）。"""
import json
import os
import tempfile
import unittest
from pathlib import Path

from ai_reader import capture
from tests import helpers as H

SESSION = "00000000-0000-4000-8000-000100000001"


def user_event(message, **ids):
    return {"type": "event_msg", "payload": {"type": "user_message", "message": message, **ids}}


class CaptureTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.inbox = capture.CaptureInbox(self.tmp / "inbox.sqlite")
        self.addCleanup(self.inbox.close)
        self.emitted = []

    def parser(self, target=SESSION):
        return capture.RolloutParser(target, self.inbox, self.emitted.append)

    def test_completed_turn_is_captured_once(self):
        text = "这是最终回复。"
        p = self.parser()
        for row in [H.meta_row(SESSION)] + H.completed_turn_rows("turn-1", text):
            p.feed((json.dumps(row, ensure_ascii=False) + "\n").encode())
        self.assertEqual(len(self.emitted), 1)
        rec = self.emitted[0]
        self.assertEqual(rec.text, text)
        self.assertEqual(rec.turn_id, "turn-1")
        self.assertEqual(rec.characters, len(text))
        self.assertEqual(p.stats["final_matches"], 1)

    def test_question_uses_only_attributable_user_event(self):
        p = self.parser()
        rows = [H.meta_row(SESSION), user_event("会话外残余问题"), H.task_started("t1"),
                user_event("原问题"), user_event("其他会话", thread_id="other"),
                {"type": "response_item", "payload": {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": "注入上下文"}]}},
                H.assistant_final("t1", "答复一"), H.task_complete("t1", "答复一"),
                user_event("回合完成后的问题"), *H.completed_turn_rows("t2", "无问题答复"),
                H.task_started("t3"), user_event("第一问"), user_event("第二问"),
                H.assistant_final("t3", "歧义答复"), H.task_complete("t3", "歧义答复"),
                H.task_started("t4"), user_event("被中断的问题"), H.turn_aborted("t4"),
                user_event("中断后残留"), *H.completed_turn_rows("t5", "后续答复")]
        for row in rows:
            p.consume(row)
        self.assertEqual([(r.turn_id, r.user_question) for r in self.emitted],
                         [("t1", "原问题"), ("t2", None), ("t3", None), ("t5", None)])

    def test_replay_is_deduplicated(self):
        rows = [H.meta_row(SESSION)] + H.completed_turn_rows("turn-1", "回复A")
        raw = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode()
        self.parser().feed(raw)
        p2 = self.parser()  # 全新探针重放同一文件
        p2.feed(raw)
        self.assertEqual(len(self.emitted), 1)
        self.assertEqual(p2.stats["duplicates"], 1)
        self.assertEqual(p2.stats["emitted"], 0)

    def test_wrong_session_rejected(self):
        rows = [H.meta_row("someone-else")] + H.completed_turn_rows("t", "x")
        p = self.parser()
        with self.assertRaises(capture.CaptureError):
            for row in rows:
                p.feed((json.dumps(row) + "\n").encode())
        self.assertEqual(self.inbox.count(), 0)

    def test_missing_session_meta_rejected(self):
        with self.assertRaises(capture.CaptureError):
            self.parser().feed((json.dumps(H.task_started("t")) + "\n").encode())

    def test_completion_after_abort_rejected(self):
        rows = [H.meta_row(SESSION), H.task_started("t1"),
                H.assistant_final("t1", "x"), H.turn_aborted("t1"),
                H.task_complete("t1", "x")]
        p = self.parser()
        with self.assertRaises(capture.CaptureError):
            for row in rows:
                p.feed((json.dumps(row) + "\n").encode())
        self.assertEqual(self.inbox.count(), 0)

    def test_final_mismatch_rejected(self):
        rows = [H.meta_row(SESSION), H.task_started("t1"),
                H.assistant_final("t1", "原文"), H.task_complete("t1", "被改过的文本")]
        p = self.parser()
        with self.assertRaises(capture.CaptureError):
            for row in rows:
                p.feed((json.dumps(row) + "\n").encode())
        self.assertEqual(self.inbox.count(), 0)

    def test_conflicting_text_same_turn_fails_closed(self):
        p1 = self.parser()
        p1.feed((json.dumps(H.meta_row(SESSION)) + "\n").encode())
        for row in H.completed_turn_rows("t1", "版本一"):
            p1.feed((json.dumps(row, ensure_ascii=False) + "\n").encode())
        p = self.parser()
        p.feed((json.dumps(H.meta_row(SESSION)) + "\n").encode())
        rows = [H.task_started("t1"), H.assistant_final("t1", "版本二")]
        with self.assertRaises(capture.CaptureError):
            for row in rows:
                p.feed((json.dumps(row, ensure_ascii=False) + "\n").encode())
            # 同回合不同文本的完成事件：收件箱应 fail closed
            p.feed((json.dumps(H.task_complete("t1", "版本二"), ensure_ascii=False) + "\n").encode())

    def test_split_utf8_bytes_across_feeds(self):
        rows = [H.meta_row(SESSION)] + H.completed_turn_rows("t1", "中文回复内容")
        raw = b"".join((json.dumps(r, ensure_ascii=False) + "\n").encode() for r in rows)
        p = self.parser()
        cut = len(raw) // 3
        for i in range(0, len(raw), cut):
            p.feed(raw[i:i + cut])
        self.assertEqual(self.emitted[0].text, "中文回复内容")

    def test_watcher_detects_appended_turns_and_truncation(self):
        path = self.tmp / "rollout.jsonl"
        H.write_rollout(path, [H.meta_row(SESSION)] + H.completed_turn_rows("t1", "第一条"))
        got = []
        w = capture.SessionWatcher(SESSION, path, self.inbox, got.append)
        w.seed_history()
        self.assertEqual(got, [])
        with path.open("a", encoding="utf-8") as fh:
            for row in H.completed_turn_rows("t2", "第二条"):
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.assertEqual(w.poll_once(), 1)
        self.assertEqual(got[0].turn_id, "t2")
        # 截断（模拟轮转）→ RotationError
        path.write_text(json.dumps(H.meta_row(SESSION)) + "\n", encoding="utf-8")
        with self.assertRaises(capture.RotationError):
            w.poll_once()
        w.close()

    def test_same_text_in_different_turns_is_not_duplicate(self):
        rows = [H.meta_row(SESSION)] + H.completed_turn_rows("t1", "相同文字") \
            + H.completed_turn_rows("t2", "相同文字")
        p = self.parser()
        for row in rows:
            p.feed((json.dumps(row, ensure_ascii=False) + "\n").encode())
        self.assertEqual(len(self.emitted), 2)


class LatestDiscoveryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _mk(self, name, mtime):
        p = self.root / name
        p.write_text('{"type":"session_meta"}\n', encoding="utf-8")
        os.utime(p, (mtime, mtime))
        return p

    def test_session_id_from_path(self):
        sid = "00000000-0000-4000-8000-000100000002"
        self.assertEqual(
            capture.session_id_from_path(Path(f"rollout-2026-11-18T00-00-00-{sid}.jsonl")),
            sid)
        self.assertIsNone(capture.session_id_from_path(Path("no-uuid-here.jsonl")))

    def test_discover_latest_picks_most_recent(self):
        old = self._mk("rollout-2026-11-18T00-00-00-00000000-0000-4000-8000-000100000003.jsonl", 1000)
        new = self._mk("rollout-2026-11-18T23-00-00-00000000-0000-4000-8000-000100000002.jsonl", 2000)
        self._mk("not-a-rollout.jsonl", 9999)  # 无法解析会话 id，跳过
        self.assertEqual(capture.discover_latest_rollout(self.root), new)
        os.utime(old, (5000, 5000))
        self.assertEqual(capture.discover_latest_rollout(self.root), old)

    def test_discover_latest_empty_root(self):
        self.assertIsNone(capture.discover_latest_rollout(self.root))


class TolerantParserTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.inbox = capture.CaptureInbox(Path(self._tmp.name) / "inbox.sqlite")
        self.addCleanup(self.inbox.close)
        self.emitted = []

    def test_suppressed_history_can_be_upgraded_once(self):
        """历史登记（被抑制）可升级为正式入库一次，之后恢复去重。"""
        from ai_reader.capture import ReplyRecord
        rec = ReplyRecord(thread_id="codex/t", turn_id="r1", text="历史回复",
                          characters=4, utf8_bytes=12, sha256="abc",
                          completed_at="1", observed_ns=1)
        self.assertTrue(self.inbox.accept(rec, suppress=True))   # 历史登记
        rec2 = ReplyRecord(thread_id="codex/t", turn_id="r1", text="历史回复",
                           characters=4, utf8_bytes=12, sha256="abc",
                           completed_at="1", observed_ns=2)
        self.assertTrue(self.inbox.accept(rec2), "回填升级应放行一次")
        self.assertFalse(self.inbox.accept(rec2), "升级后再次到达应去重")

    def test_tolerant_mode_switches_meta_and_skips_empty(self):
        """宽容模式（多来源适配器）：分支会话切换 id，空文本完成事件跳过。"""
        p = capture.RolloutParser(SESSION, self.inbox, self.emitted.append,
                                  strict=False)
        rows = [H.meta_row(SESSION),
                H.task_started("t1"),
                H.assistant_final("t1", "回复一"),
                H.task_complete("t1", "回复一"),
                H.meta_row("forked-session-id"),       # 分支：新的 session_meta
                H.task_started("t2"),
                H.assistant_final("t2", "回复二"),
                {"timestamp": "2026-11-18T00:00:03.000Z", "type": "event_msg",
                 "payload": {"type": "task_complete", "turn_id": "t2",
                             "last_agent_message": ""}},   # 空文本：跳过
                H.task_complete("t2", "回复二")]
        for row in rows:
            p.feed((json.dumps(row, ensure_ascii=False) + "\n").encode())
        self.assertEqual(p.target, "forked-session-id")
        self.assertEqual(p.stats["meta_switched"], 1)
        self.assertEqual(p.stats["skipped_empty"], 1)
        self.assertEqual([r.text for r in self.emitted], ["回复一", "回复二"])

    def test_fork_reusing_turn_ids_never_inherits_question_or_abort(self):
        p = capture.RolloutParser(SESSION, self.inbox, self.emitted.append, strict=False)
        rows = [H.meta_row(SESSION), H.task_started("same"), user_event("父会话的问题"),
                H.assistant_final("same", "父会话答复"), H.task_complete("same", "父会话答复"),
                H.task_started("aborted"), user_event("父会话中断的问题"), H.turn_aborted("aborted"),
                H.task_started("active"), user_event("父会话未完成的问题"),
                H.meta_row("fork"), user_event("不归属于分支任何回合"),
                *H.completed_turn_rows("active", "分支独立答复"),
                *H.completed_turn_rows("same", "分支无问题答复"), H.task_started("aborted"),
                user_event("分支自己的问题", turn_id="aborted"),
                H.assistant_final("aborted", "分支正常答复"), H.task_complete("aborted", "分支正常答复")]
        for row in rows:
            p.consume(row)
        self.assertEqual([(r.thread_id, r.turn_id, r.user_question) for r in self.emitted],
                         [(SESSION, "same", "父会话的问题"), ("fork", "active", None),
                          ("fork", "same", None), ("fork", "aborted", "分支自己的问题")])

    def test_tolerant_mode_still_rejects_wrong_first_meta(self):
        p = capture.RolloutParser(SESSION, self.inbox, strict=False)
        with self.assertRaises(capture.CaptureError):
            p.feed((json.dumps(H.meta_row("someone-else")) + "\n").encode())


@unittest.skipUnless(os.environ.get("AI_READER_TEST_CODEX_ROLLOUT"),
                     "设置 AI_READER_TEST_CODEX_ROLLOUT 指向自选日志后运行")
class RealSessionTest(unittest.TestCase):
    """对真实 Codex 会话日志做只读回放核对（不产生新触发）。"""

    @classmethod
    def setUpClass(cls):
        cls.rollout = Path(os.environ["AI_READER_TEST_CODEX_ROLLOUT"]).expanduser()
        cls.session_id = capture.session_id_from_path(cls.rollout)
        if not cls.rollout.is_file() or not cls.session_id:
            raise ValueError("AI_READER_TEST_CODEX_ROLLOUT 需要存在且文件名含会话 UUID")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.inbox = capture.CaptureInbox(Path(self._tmp.name) / "inbox.sqlite")
        self.addCleanup(self.inbox.close)

    def test_real_session_history_seeds_without_emitting(self):
        got = []
        w = capture.SessionWatcher(self.session_id, self.rollout, self.inbox, got.append)
        self.addCleanup(w.close)
        snapshot = w.seed_history()
        self.assertGreater(snapshot["historical_completed"], 0)
        self.assertEqual(got, [], "历史内容不应产生新触发")
        self.assertEqual(self.inbox.count(), snapshot["historical_completed"])

    def test_real_wrong_session_file_rejected(self):
        other = os.environ.get("AI_READER_TEST_CODEX_OTHER_ROLLOUT")
        if not other:
            self.skipTest("设置 AI_READER_TEST_CODEX_OTHER_ROLLOUT 指向另一会话日志后运行")
        rollout = Path(other).expanduser()
        self.assertTrue(rollout.is_file(), "另一会话日志必须存在")
        w = capture.SessionWatcher(self.session_id, rollout, self.inbox)
        self.addCleanup(w.close)
        with self.assertRaises(capture.CaptureError):
            w.seed_history()
        self.assertEqual(self.inbox.count(), 0)


if __name__ == "__main__":
    unittest.main()
