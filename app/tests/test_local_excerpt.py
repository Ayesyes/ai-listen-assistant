"""Explicit local excerpts inspect the requested range before choosing quotes."""

import hashlib
import json
import unittest

from ai_reader.highlights import (
    HighlightGenerator, LOCAL_ENGINE, LOCAL_RULES_VERSION, MAX_SPEECH_CHARS,
    RULES_VERSION, cache_key,
)


INTRO = "下面是刚才那段语音的文字稿："
GREETING = "王哥，周六晚上了。"
LIMIT = "只有连续七天没有异常，才开放试用。"
ACTION = "请你在周五前核对验收清单，并决定是否安排试用。"
PARAGRAPHS = [
    INTRO,
    GREETING + "会议室已经打开。主持人介绍会场安排。随后大家查看了议程。",
    "我们回顾了上周的工作。",
    "测试环境可以处理现有样本。",
    "线上环境的确认尚未完成。",
    LIMIT,
    ACTION,
]


class LocalExcerptTest(unittest.TestCase):
    def select(self, text, scope="reply"):
        return HighlightGenerator().generate(text, scope=scope, method="local")

    def test_prioritizes_action_and_limitation_in_later_paragraphs(self):
        result = self.select("\n\n".join(PARAGRAPHS))
        self.assertEqual(result["status"], "ready")
        spoken = result["speech_script"]
        self.assertIn(LIMIT, spoken)
        self.assertIn(ACTION, spoken)
        self.assertNotIn(INTRO, spoken)
        self.assertNotIn(GREETING, spoken)
        evidence = [row["evidence"][0] for row in result["sentences"]]
        self.assertEqual([row["paragraph"] for row in evidence],
                         sorted(row["paragraph"] for row in evidence))
        for row in evidence:
            self.assertIn(row["quote"], PARAGRAPHS[row["paragraph"] - 1])

    def test_flattened_selection_still_picks_late_content_and_exact_quotes(self):
        text = "".join(PARAGRAPHS)
        result = self.select(text, scope="selection")
        self.assertEqual(result["status"], "ready")
        self.assertIn(LIMIT, result["speech_script"])
        self.assertIn(ACTION, result["speech_script"])
        evidence = [row["evidence"][0] for row in result["sentences"]]
        self.assertTrue(all(row["paragraph"] == 1 for row in evidence))
        offsets = [text.index(row["quote"]) for row in evidence]
        self.assertEqual(offsets, sorted(offsets))

    def test_plain_description_distributes_quotes_in_source_order(self):
        paragraphs = ["屋檐落着雨滴。花盆靠着墙壁。窗帘微微摆动。门边放着木凳。",
                      "石阶覆着青苔。", "灯光透过斑驳玻璃。", "巷口飘来桂花香。"]
        result = self.select("\n\n".join(paragraphs))
        evidence = [row["evidence"][0]["paragraph"] for row in result["sentences"]]
        self.assertEqual(len(evidence), 4)
        self.assertEqual(evidence, sorted(evidence))
        self.assertIn(4, evidence)
        self.assertGreater(len(set(evidence)), 1)

    def test_respects_budget_without_truncating_quotes(self):
        sentences = [name + "缓缓铺展在山坡上" * 10 + "。"
                     for name in ("林间薄雾", "岸边灯光", "冬日暖阳", "田野晨风")]
        result = self.select("\n\n".join(sentences))
        self.assertEqual(result["status"], "ready")
        self.assertLessEqual(len(result["speech_script"]), MAX_SPEECH_CHARS)
        self.assertEqual(len(result["sentences"]), 2)
        for row in result["sentences"]:
            self.assertIn(row["text"], sentences)
            self.assertEqual(row["text"], row["evidence"][0]["quote"])

    def test_local_cache_has_its_own_rule_version(self):
        text = LIMIT
        old_fields = [RULES_VERSION, text, None, "reply", "local", LOCAL_ENGINE]
        old_key = hashlib.sha256(json.dumps(old_fields, ensure_ascii=False,
                                           separators=(",", ":")).encode()).hexdigest()
        self.assertNotEqual(cache_key(text, None, "reply", "local", LOCAL_ENGINE), old_key)
        self.assertEqual(self.select(text)["rules_version"], LOCAL_RULES_VERSION)
