import copy
import json
import tempfile
import unittest
from pathlib import Path

from ai_reader.sources.grok import resolve_grok_voice_transcript


class GrokReplyMatchingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.blob = self.root / "conversation.blob"
        body = "馆员周六核对值班表。\n\n试行一周后再决定。"
        self.entries = [
            {"seq": 128, "id": "fixture-voice", "timestampMs": 1780000000000,
             "kind": "send-message", "requestId": "fixture-request",
             "message": {"type": "text", "voice_memo": True, "content": body}},
            {"seq": 129, "id": "fixture-transcript", "timestampMs": 1780000001644,
             "kind": "send-message", "requestId": "fixture-request",
             "message": {"type": "text", "content": f"下面是刚才那段语音的文字稿：\n\n{body}"}},
        ]

    def fixture_matches(self, entries):
        self.blob.write_text(json.dumps({"value": {"entries": entries}}), encoding="utf-8")
        return [
            {"id": f"store-{entry['id']}", "turn_id": entry["id"], "source": "grok",
             "thread_id": "grok/conversation.blob", "text": entry["message"]["content"].strip()}
            for entry in reversed(entries)
        ]

    def test_proven_voice_and_transcript_choose_visible_text(self):
        matches = self.fixture_matches(self.entries)
        self.assertIs(resolve_grok_voice_transcript(matches, root=self.root), matches[0])

    def test_unrelated_duplicate_is_never_chosen(self):
        transcript = self.entries[1]["message"]
        changes = (
            (0, "requestId", "unrelated-request"),
            (1, "requestId", ""),
            (1, "seq", 130),
            (1, "timestampMs", 1780000006000),
            (1, "message", {**transcript, "voice_memo": True}),
            (0, "message", {**self.entries[0]["message"], "voice_memo": False}),
            (1, "message", {**transcript, "content": transcript["content"].replace("一周", "两周")}),
        )
        for index, key, value in changes:
            with self.subTest(index=index, key=key):
                entries = copy.deepcopy(self.entries)
                entries[index][key] = value
                matches = self.fixture_matches(entries)
                self.assertIsNone(resolve_grok_voice_transcript(matches, root=self.root))

    def test_stale_or_unavailable_source_cannot_disambiguate(self):
        matches = self.fixture_matches(self.entries)
        self.assertIsNone(resolve_grok_voice_transcript(matches + [matches[1]], root=self.root))
        self.assertIsNone(resolve_grok_voice_transcript(
            [{**matches[0], "thread_id": "grok/unrelated.blob"}, matches[1]], root=self.root))
        self.assertIsNone(resolve_grok_voice_transcript(
            [{**matches[0], "text": self.entries[0]["message"]["content"]}, matches[1]], root=self.root))
        self.blob.write_text("{broken", encoding="utf-8")
        self.assertIsNone(resolve_grok_voice_transcript(matches, root=self.root))
