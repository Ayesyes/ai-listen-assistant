"""阶段2测试：原文分段规则（F05～F07 的文本部分）。"""
import unittest

from ai_reader import segmenter as S


class SegmenterTest(unittest.TestCase):
    def test_paragraphs_and_order(self):
        text = "第一段。\n\n第二段。\n\n第三段。"
        segs = S.segment(text)
        self.assertEqual([s.para_index for s in segs], [1, 2, 3])
        self.assertEqual([s.tts_text for s in segs], ["第一段。", "第二段。", "第三段。"])
        self.assertEqual([s.index for s in segs], [0, 1, 2])

    def test_code_block_skipped_with_notice(self):
        text = "前面。\n\n```python\nprint('hi')\n```\n\n后面。"
        segs = S.segment(text)
        code = [s for s in segs if s.kind == "code"]
        self.assertEqual(len(code), 1)
        self.assertTrue(code[0].skipped)
        self.assertIn("这里有一段代码", code[0].tts_text)
        # 原文保留
        self.assertIn("print('hi')", code[0].text)

    def test_code_block_can_be_read(self):
        segs = S.segment("```python\nprint('hi')\n```", read_code=True)
        self.assertFalse(segs[0].skipped)
        self.assertIn("print('hi')", segs[0].tts_text)

    def test_table_reads_header_and_rows(self):
        text = "| 功能 | 状态 |\n| --- | --- |\n| 取文 | 已测 |"
        segs = S.segment(text)
        self.assertEqual(segs[0].kind, "table")
        self.assertIn("功能，状态", segs[0].tts_text)
        self.assertIn("取文，已测", segs[0].tts_text)
        self.assertNotIn("|", segs[0].tts_text)

    def test_image_not_ocr_claimed(self):
        segs = S.segment("![界面截图](a.png)")
        self.assertEqual(segs[0].kind, "image")
        self.assertIn("图片", segs[0].tts_text)
        self.assertNotIn("识别", segs[0].tts_text)
        # 无 alt 时只提示存在并标记未逐字
        segs2 = S.segment("![](b.png)")
        self.assertTrue(segs2[0].skipped)

    def test_links_read_text_only(self):
        segs = S.segment("请看[官方说明](https://example.com/x)页面。")
        self.assertIn("官方说明", segs[0].tts_text)
        self.assertNotIn("https://", segs[0].tts_text)

    def test_heading_and_list_markers(self):
        segs = S.segment("## 三、结论\n\n- 第一点\n- 第二点\n\n1. 首先做")
        self.assertEqual(segs[0].kind, "heading")
        self.assertEqual(segs[0].tts_text, "三、结论")
        self.assertIn("第一点", segs[1].tts_text)
        self.assertNotIn("-", segs[1].tts_text)
        self.assertIn("1、首先做", segs[2].tts_text)

    def test_long_paragraph_split_at_sentence_boundaries(self):
        sentence = "这是一句用于测试切分的话。"
        text = sentence * 40  # 远超单片段上限
        segs = S.segment(text)
        self.assertGreater(len(segs), 1)
        for s in segs:
            self.assertLessEqual(len(s.tts_text), S.MAX_TTS_CHARS)
            self.assertEqual(s.para_index, 1)  # 均映射回原段落
        # 切分后内容不丢失
        joined = "".join(s.tts_text for s in segs)
        self.assertEqual(joined, text)

    def test_segment_indices_are_unique(self):
        text = "段一。\n\n```py\nx=1\n```\n\n段二。"
        segs = S.segment(text)
        self.assertEqual(sorted(s.index for s in segs),
                         list(range(len(segs))))


    def test_table_row_pipes_become_pauses(self):
        cleaned = S.clean_for_speech("| 能力 | 基础 | 补充 |\n|---|---|---|\n| 问答 | 知识库 | 联网 |")
        self.assertNotIn("|", cleaned)
        self.assertNotIn("---", cleaned)
        self.assertIn("能力，基础，补充", cleaned)
        self.assertIn("问答，知识库，联网", cleaned)

    def test_duplicate_punctuation_merged(self):
        self.assertEqual(S.clean_for_speech("结论：一句话。。"), "结论：一句话。")


class SpeechCleanTest(unittest.TestCase):
    """朗读文本清洗：只读文字与正常标点，不读 Markdown 记号/地址/路径。"""

    def test_bold_italic_markers_removed(self):
        text = "**有相关产品**，大厂也在做相邻业务。*强调内容*在这里。"
        tts = S.segment(text)[0].tts_text
        self.assertNotIn("*", tts)
        self.assertIn("有相关产品", tts)
        self.assertIn("强调内容", tts)

    def test_link_address_not_read(self):
        text = "见[温室传感器测试计划](/Users/example/Documents/greenhouse-plan.md)这份文档。"
        tts = S.segment(text)[0].tts_text
        self.assertIn("温室传感器测试计划", tts)
        self.assertNotIn("Users", tts)
        self.assertNotIn("](", tts)

    def test_bare_url_and_path_replaced(self):
        text = "参考 https://example.com/docs 和 /Users/example/Documents/greenhouse-plan.md 两个来源。"
        tts = S.segment(text)[0].tts_text
        self.assertNotIn("https", tts)
        self.assertNotIn("Users", tts)
        self.assertIn("（链接）", tts)
        self.assertIn("（路径）", tts)

    def test_inline_code_and_html_cleaned(self):
        text = "运行 `pip install` 命令，<b>加粗</b>部分是说明。"
        tts = S.segment(text)[0].tts_text
        self.assertNotIn("`", tts)
        self.assertIn("pip install", tts)
        self.assertNotIn("<b>", tts)
        self.assertIn("加粗", tts)

    def test_chinese_punctuation_kept(self):
        text = "第一句，第二句；第三句：还有（括号）内容。"
        tts = S.segment(text)[0].tts_text
        self.assertEqual(tts, text)

    def test_blockquote_marker_removed(self):
        tts = S.segment("> 引用的文字。")[0].tts_text
        self.assertEqual(tts, "引用的文字。")

    def test_spoken_counts_only_expands_explicit_counts_with_internal_zero(self):
        self.assertEqual(S.spoken_counts("回归 203 项，1004个，3010条。"),
                         "回归 二百零三项，一千零四个，三千零一十条。")
        other = "A203项、0.203项、1,203条、2026年、1.0版、150项、100000次、203号"
        self.assertEqual(S.spoken_counts(other),other)

    def test_clean_for_speech_unit(self):
        cleaned = S.clean_for_speech("**结论**：见[链接文字](http://a.b/c)与`代码`。")
        self.assertEqual(cleaned, "结论：见链接文字与代码。")


if __name__ == "__main__":
    unittest.main()
