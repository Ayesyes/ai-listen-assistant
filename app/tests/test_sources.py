"""阶段1测试：多来源适配层（Codex / DeepSeek Harness / Grok Bot）。

合成夹具验证行为；另含对本机真实数据的只读兼容性核对（无写入、无副作用）。
"""
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from ai_reader.collector import Collector
from ai_reader.sources import CodexAdapter, DshAdapter, GrokAdapter
from tests import helpers as H

NOW = 1_800_000_000.0  # 夹具“现在”
real_history_only = unittest.skipUnless(os.environ.get("AI_READER_TEST_REAL_HISTORY") == "1",
                                        "设置 AI_READER_TEST_REAL_HISTORY=1 才读取本机真实历史")


# ---------------- DSH 夹具 ----------------

def dsh_rows(session_id, turns):
    """turns: {turn_id: {"steps": [text,...], "end": reason_kind}}"""
    rows = [{"type": "session", "version": 4, "id": session_id,
             "createdAt": int(NOW * 1000), "cwd": "/tmp", "isSeeded": False}]
    seq = 0
    for turn, info in sorted(turns.items()):
        rows.append({"type": "turn/start", "seq": seq, "time": int(NOW * 1000),
                     "data": {"turn": turn}})
        seq += 1
        for source, prompt in info.get("inputs", []):
            rows.append({"type": "user/message", "seq": seq, "time": int(NOW * 1000),
                         "data": {"id": f"user-{seq}", "role": "user", "source": {"kind": source},
                                  "content": [{"type": "text", "text": prompt}]}})
            seq += 1
        for step, text in enumerate(info["steps"], start=1):
            rows.append({"type": "assistant/message", "seq": seq,
                         "time": int(NOW * 1000),
                         "data": {"turn": turn, "step": step,
                                  "message": {"role": "assistant", "content": [
                                      {"type": "text", "text": text}]}}})
            seq += 1
        rows.append({"type": "turn/end", "seq": seq,
                     "time": int(info.get("end_time", NOW) * 1000),
                     "data": {"turn": turn,
                              "reason": {"kind": info.get("end", "completed")}}})
        seq += 1
    return rows


def write_dsh_session(root: Path, session_id: str, turns: dict) -> Path:
    import zstandard
    sdir = root / "workspace-slug" / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    path = sdir / "session.v4.jsonl.zstd"
    payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in
                        dsh_rows(session_id, turns)) + "\n"
    path.write_bytes(zstandard.ZstdCompressor().compress(payload.encode("utf-8")))
    return path


class DshAdapterTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_history_suppressed_new_completed_emitted(self):
        write_dsh_session(self.root, "sess-1", {
            1: {"steps": ["过程说明。", "# 最终答复一"], "end": "completed",
                "end_time": NOW - 100}})
        adapter = DshAdapter(self.root, start_time=NOW - 50, min_reparse_s=0)
        adapter.scan()
        self.assertEqual(adapter.poll(), [], "历史回合不得触发")

        # 新回复（写入后）
        write_dsh_session(self.root, "sess-1", {
            1: {"steps": ["过程说明。", "# 最终答复一"], "end": "completed",
                "end_time": NOW - 100},
            2: {"steps": ["我先查一下。", "## 回复正文"], "end": "completed",
                "end_time": NOW + 10}})
        replies = adapter.poll()
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0].text, "## 回复正文", "取最后一个 step 的文本")
        self.assertEqual(replies[0].turn_id, "turn2")
        self.assertEqual(replies[0].source_id, "dsh")

    def test_questions_do_not_cross_turn_session_or_interruption(self):
        old = {1: {"inputs": [("user", "历史问题")], "steps": ["历史答复"], "end_time": NOW - 60}}
        write_dsh_session(self.root, "sess-a", old)
        adapter = DshAdapter(self.root, start_time=NOW, min_reparse_s=0)
        self.assertEqual(adapter.poll(), [])
        write_dsh_session(self.root, "sess-a", {
            **old,
            2: {"inputs": [("user", "被中断的问题")], "steps": ["中断内容"], "end": "aborted"},
            3: {"inputs": [("user", "真正的问题"), ("goal", "假问题")], "steps": ["真正回答"]},
            4: {"steps": ["无问题回复"]},
            5: {"inputs": [("user", "第一个问题"), ("user", "第二个问题")], "steps": ["归属不明回复"]},
        })
        write_dsh_session(self.root, "sess-b", {
            3: {"inputs": [("relay", "转发的内容")], "steps": ["不同会话回复"]},
        })
        replies = {(r.conversation_id, r.turn_id): r.user_question for r in adapter.poll()}
        self.assertEqual(replies, {("sess-a", "turn3"): "真正的问题", ("sess-a", "turn4"): None,
                                   ("sess-a", "turn5"): None, ("sess-b", "turn3"): None})

    def test_poll_is_idempotent(self):
        write_dsh_session(self.root, "sess-2", {
            1: {"steps": ["回复内容"], "end": "completed", "end_time": NOW + 5}})
        adapter = DshAdapter(self.root, start_time=NOW)
        adapter.scan()
        first = adapter.poll()
        self.assertEqual(len(first), 1)
        self.assertEqual(adapter.poll(), [], "重复轮询不得重复触发")

    def test_aborted_turn_not_emitted(self):
        write_dsh_session(self.root, "sess-3", {
            1: {"steps": ["被打断的内容"], "end": "aborted", "end_time": NOW + 5}})
        adapter = DshAdapter(self.root, start_time=NOW)
        adapter.scan()
        self.assertEqual(adapter.poll(), [])
        self.assertEqual(adapter.stats["aborted"], 1)

    def test_last_step_text_is_reply_body(self):
        write_dsh_session(self.root, "sess-4", {
            1: {"steps": ["过程1", "过程2", "# 完整最终答案"], "end": "completed",
                "end_time": NOW + 5}})
        adapter = DshAdapter(self.root, start_time=NOW, min_reparse_s=0)
        replies = adapter.poll()
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0].text, "# 完整最终答案")


# ---------------- Grok 夹具 ----------------

def grok_blob(entries):
    return {"schemaVersion": 1,
            "value": {"entries": entries, "persistedAt": int(NOW * 1000)}}


def write_grok_blob(root: Path, name: str, entries: list) -> Path:
    path = root / name
    path.write_text(json.dumps(grok_blob(entries), ensure_ascii=False), "utf-8")
    return path


def grok_answer(entry_id, content, when=NOW + 1, seq=1):
    return {"kind": "message", "id": entry_id, "role": "assistant",
            "content": content, "isStreaming": False,
            "timestampMs": int(when * 1000), "seq": seq}


class GrokAdapterTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_send_message_and_assistant_message_extracted(self):
        entries = [
            {"kind": "message", "id": "u1", "role": "user", "content": "问题",
             "isStreaming": False, "timestampMs": int((NOW + 10) * 1000), "seq": 1},
            {"kind": "send-message", "id": "t1", "seq": 2,
             "message": {"type": "text", "content": "这是 Grok 的回复。"},
             "timestampMs": int((NOW + 20) * 1000)},
            {"kind": "message", "id": "a1", "role": "assistant",
             "content": "另一条助手消息。", "isStreaming": False,
             "timestampMs": int((NOW + 30) * 1000), "seq": 3},
            {"kind": "message", "id": "a2", "role": "assistant",
             "content": "流式中不算完成。", "isStreaming": True,
             "timestampMs": int((NOW + 40) * 1000), "seq": 4},
        ]
        write_grok_blob(self.root, "conv1.blob", entries)
        adapter = GrokAdapter(self.root, start_time=NOW)
        adapter.scan()
        replies = adapter.poll()
        texts = [r.text for r in replies]
        self.assertIn("这是 Grok 的回复。", texts)
        self.assertIn("另一条助手消息。", texts)
        self.assertNotIn("流式中不算完成。", texts)
        self.assertNotIn("问题", texts)

    def test_questions_require_matching_turn_identity_and_session(self):
        user = {"kind": "message", "id": "u", "role": "user", "content": "合成问题",
                "isStreaming": False, "seq": 1, "clientNonce": "request-1", "sessionId": "thread"}
        answer = {"kind": "message", "id": "a", "role": "assistant", "content": "合成答复",
                  "isStreaming": False, "seq": 2, "timestampMs": int((NOW + 1) * 1000),
                  "clientNonce": "request-1", "sessionId": "thread"}
        write_grok_blob(self.root, "main.blob", [user])
        adapter = GrokAdapter(self.root, start_time=NOW)
        self.assertEqual(adapter.poll(), [])
        write_grok_blob(self.root, "main.blob", [user, answer])
        self.assertEqual([r.user_question for r in adapter.poll()], ["合成问题"])
        cases = {
            "other-blob.blob": [{**answer, "id": "cross", "content": "其他文件回复"}],
            "other-session.blob": [user, {**answer, "id": "fork", "content": "其他分支回复", "sessionId": "fork"}],
            "no-turn.blob": [user, {**answer, "id": "unknown", "content": "未标记回复", "clientNonce": None}],
            "aborted.blob": [user, {"kind": "event", "seq": 2, "event": {"type": "turn-abort"}},
                             {**answer, "id": "late", "content": "中断后旧回复", "seq": 3}],
            "multiple.blob": [user, {**user, "id": "u2", "content": "不同提问", "seq": 2},
                              {**answer, "id": "multiple", "content": "问题冲突回复", "seq": 3}],
            "send.blob": [user, {"kind": "send-message", "id": "push", "seq": 2,
                                 "timestampMs": int((NOW + 1) * 1000),
                                 "message": {"type": "text", "content": "没有回合身份的主动推送"}}],
        }
        for name, entries in cases.items():
            write_grok_blob(self.root, name, entries)
        replies = {r.conversation_id: r.user_question for r in adapter.poll()}
        self.assertEqual(replies, dict.fromkeys(cases))

    def test_history_suppressed_and_dedup(self):
        entries = [
            {"kind": "send-message", "id": "old", "seq": 1,
             "message": {"type": "text", "content": "历史回复。"},
             "timestampMs": int((NOW - 100) * 1000)},
            {"kind": "send-message", "id": "new", "seq": 2,
             "message": {"type": "text", "content": "新回复。"},
             "timestampMs": int((NOW + 5) * 1000)},
        ]
        write_grok_blob(self.root, "conv2.blob", entries)
        adapter = GrokAdapter(self.root, start_time=NOW)
        adapter.poll()
        self.assertEqual([r.text for r in adapter.poll()], [])
        # 同内容不同 id 不得重复触发
        entries.append({"kind": "send-message", "id": "dup", "seq": 3,
                        "message": {"type": "text", "content": "新回复。"},
                        "timestampMs": int((NOW + 9) * 1000)})
        write_grok_blob(self.root, "conv2.blob", entries)
        self.assertEqual(adapter.poll(), [])

    def test_id_and_text_reused_in_other_blobs_are_distinct(self):
        write_grok_blob(self.root, "a-old.blob", [
            grok_answer("local-id", "窗口外旧回复。", NOW - 100),
            grok_answer("old-id", "内容相同的回复。", NOW - 100, seq=2),
        ])
        adapter = GrokAdapter(self.root, start_time=NOW)
        self.assertEqual(adapter.poll(), [])
        new = grok_answer("local-id", "内容相同的回复。")
        write_grok_blob(self.root, "b-current.blob", [new])
        write_grok_blob(self.root, "c-current.blob", [new])
        self.assertEqual([(r.conversation_id, r.turn_id, r.text) for r in adapter.poll()], [
            ("b-current.blob", "local-id", "内容相同的回复。"),
            ("c-current.blob", "local-id", "内容相同的回复。"),
        ])
        self.assertEqual(adapter.poll(), [])

    def test_history_outside_cutoff_does_not_reserve_reply_identity(self):
        entries = [
            grok_answer("local-id", "窗口外旧回复。", NOW - 100),
            grok_answer("old-id", "内容相同的回复。", NOW - 100, seq=2),
        ]
        write_grok_blob(self.root, "conv.blob", entries)
        adapter = GrokAdapter(self.root, start_time=NOW)
        self.assertEqual(adapter.poll(), [])
        entries.append(grok_answer("local-id", "内容相同的回复。", seq=3))
        write_grok_blob(self.root, "conv.blob", entries)
        self.assertEqual([(r.turn_id, r.text) for r in adapter.poll()], [
            ("local-id", "内容相同的回复。"),
        ])

    def test_idless_replies_keep_existing_content_hash_identity(self):
        write_grok_blob(self.root, "conv.blob", [
            grok_answer(None, "第一条无标识回复。"),
            grok_answer(None, "第二条无标识回复。", seq=2),
            grok_answer(None, "第二条无标识回复。", seq=3),
        ])
        adapter = GrokAdapter(self.root, start_time=NOW)
        replies = adapter.poll()
        self.assertEqual([r.text for r in replies], ["第一条无标识回复。", "第二条无标识回复。"])
        self.assertEqual(len({r.turn_id for r in replies}), 2)
        self.assertTrue(all(len(r.turn_id) == 12 for r in replies))

    def test_two_representations_of_reply_replay_once_across_restarts(self):
        original = {"kind": "send-message", "id": "original", "seq": 1,
                    "message": {"type": "text", "content": "一条回复的两种表示。"},
                    "timestampMs": int((NOW + 1) * 1000)}
        write_grok_blob(self.root, "conv.blob", [original])
        received = []
        inbox_path = self.root / "inbox.sqlite"
        collector = Collector([GrokAdapter(self.root, start_time=NOW)],
                              received.append, inbox_path=inbox_path)
        self.addCleanup(collector.inbox.close)
        self.assertEqual(collector.poll_once(), 1)

        alias = grok_answer("assistant-alias", "一条回复的两种表示。", seq=2)
        write_grok_blob(self.root, "conv.blob", [original, alias])
        self.assertEqual(collector.poll_once(), 0)
        restarted = Collector([GrokAdapter(self.root, start_time=NOW)],
                              received.append, inbox_path=inbox_path)
        self.addCleanup(restarted.inbox.close)
        self.assertEqual(restarted.poll_once(), 0)
        self.assertEqual(restarted.inbox.count(), 1)
        self.assertEqual([(r.inbox_key, r.turn_id) for r in received], [("grok/conv.blob", "original")])

    def test_lookback_window_brings_recent_history(self):
        """历史回看窗口内（如近 7 天）的历史回复也应进入列表。"""
        write_grok_blob(self.root, "conv3.blob", [
            {"kind": "send-message", "id": "old", "seq": 1,
             "message": {"type": "text", "content": "窗口外旧回复。"},
             "timestampMs": int((NOW - 200 * 3600) * 1000)},   # 200 小时前
            {"kind": "send-message", "id": "mid", "seq": 2,
             "message": {"type": "text", "content": "三天内的回复。"},
             "timestampMs": int((NOW - 30 * 3600) * 1000)},    # 30 小时前
        ])
        adapter = GrokAdapter(self.root, start_time=NOW, lookback_hours=72)
        adapter.scan()
        texts = [r.text for r in adapter.poll()]
        self.assertIn("三天内的回复。", texts)
        self.assertNotIn("窗口外旧回复。", texts)

    @real_history_only
    def test_real_grok_blobs_readable(self):
        """真实 Grok Bot 数据只读兼容性核对。"""
        real = (Path.home() / "Library" / "Application Support" / "Grok Bot"
                / "sand-client-persistence")
        if not real.exists():
            self.skipTest("本机无 Grok Bot 数据")
        adapter = GrokAdapter(real, start_time=0)  # 允许读出历史用于核对
        adapter.poll()
        total = adapter.stats["emitted"] + adapter.stats["suppressed"]
        self.assertGreater(total, 0, "应能从真实 blob 解析出助手回复")


# ---------------- Codex 适配器 ----------------

class CodexAdapterTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _rollout(self, session_id, rows, name=None):
        path = self.root / (name or f"rollout-2026-11-19T00-00-00-{session_id}.jsonl")
        H.write_rollout(path, rows)
        return path

    def test_history_suppressed_new_turn_emitted(self):
        sid = "00000000-0000-4000-8000-000200000001"
        self._rollout(sid, [H.meta_row(sid)] +
                      H.completed_turn_rows("t1", "历史回复",
                                            completed_at=str(int(NOW - 100))))
        adapter = CodexAdapter(self.root, start_time=NOW - 50)
        adapter.scan()
        self.assertEqual(adapter.poll(), [], "历史不得触发")
        # 追加新完成回合
        path = self.root / f"rollout-2026-11-19T00-00-00-{sid}.jsonl"
        rows = H.completed_turn_rows("t2", "新回复内容", completed_at=str(int(NOW + 10)))
        rows.insert(1, {"type": "event_msg", "payload": {"type": "user_message", "message": "新问题"}})
        with path.open("a", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        replies = adapter.poll()
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0].text, "新回复内容")
        self.assertEqual(replies[0].turn_id, "t2")
        self.assertEqual(replies[0].source_id, "codex")
        self.assertEqual(replies[0].user_question, "新问题")

    def test_multiple_sessions_tracked(self):
        s1 = "00000000-0000-4000-8000-000200000001"
        s2 = "00000000-0000-4000-8000-000200000002"
        self._rollout(s1, [H.meta_row(s1)] +
                      H.completed_turn_rows("t1", "会话一",
                                            completed_at=str(int(NOW))))
        self._rollout(s2, [H.meta_row(s2)] +
                      H.completed_turn_rows("t1", "会话二",
                                            completed_at=str(int(NOW))))
        adapter = CodexAdapter(self.root, start_time=NOW - 100)
        adapter.scan()
        self.assertEqual(len(adapter.poll()), 2)

    def test_corrupt_file_does_not_crash(self):
        sid = "00000000-0000-4000-8000-000200000001"
        self._rollout(sid, [H.meta_row(sid)], name="not-a-uuid.jsonl")
        adapter = CodexAdapter(self.root, start_time=NOW)
        adapter.scan()
        self.assertEqual(adapter.poll(), [])  # 无法解析会话 id 的文件被跳过

    @real_history_only
    def test_real_codex_history_readable(self):
        """真实 Codex 会话只读兼容性核对。"""
        real = Path.home() / ".codex" / "sessions"
        if not real.exists():
            self.skipTest("本机无 Codex 会话")
        adapter = CodexAdapter(real, start_time=0, recent_days=14)
        adapter.poll()
        self.assertGreater(adapter.stats["seeded"], 0)
        self.assertGreater(adapter.stats["emitted"] + adapter.stats["suppressed"], 0,
                           "应能从真实 rollout 解析出完成回合")


class RealDshAdapterTest(unittest.TestCase):
    @real_history_only
    def test_real_dsh_sessions_readable(self):
        """真实 DSH 会话只读兼容性核对。"""
        real = Path.home() / ".dsh" / "sessions"
        if not real.exists():
            self.skipTest("本机无 DSH 会话")
        adapter = DshAdapter(real, start_time=0)
        adapter.poll()
        total = adapter.stats["emitted"] + adapter.stats["suppressed"]
        self.assertGreater(total, 0, "应能从真实 DSH 会话解析出完成回合")


if __name__ == "__main__":
    unittest.main()
