"""原文分段：把原文快照转成可映射回原文段落的朗读片段（F05～F07）。

规则（需求 6.5）：
- 普通段落和列表按原文顺序朗读，保留序号；
- 代码块默认跳过并提示“这里有一段代码”，界面/日志标明已跳过；
- 表格按表头＋行内容读，不编造摘要；
- 图片只提示存在（或读已有说明文字），不声称识别内容；
- 链接只读链接文字；
- 长段落按句边界切成小片段，均映射回原段落编号。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, asdict

MAX_TTS_CHARS = 200  # 单个朗读片段的目标上限（句边界切分）

CODE_NOTICE = "这里有一段代码，默认已跳过。"
TABLE_INTRO = "这里是一张表格："
IMAGE_NOTICE = "这里有一张图片。"

_SENTENCE_SPLIT = re.compile(r"(?<=[。！？；!?;])")
_LINK = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_LINK_REF = re.compile(r"!?\[([^\]]*)\]\[[^\]]*\]")
_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET = re.compile(r"^(\s*)([-*+]|\d+[.、)])\s+")
_URL = re.compile(r"https?://\S+|www\.\S+")
_POSIX_PATH = re.compile(r"(?:~?/(?:[\w.\-一-鿿]+/)+[\w.\-一-鿿]+)")
_WIN_PATH = re.compile(r"[A-Za-z]:\\[^\s）)】\]]+")
_INLINE_CODE = re.compile(r"`{1,3}([^`]*?)`{1,3}")
_BOLD = re.compile(r"(\*\*|__)(.+?)\1")
_ITALIC = re.compile(r"\*([^*\n]+?)\*")
_UNDERSCORE = re.compile(r"(?<![A-Za-z0-9])_([^_\n]+?)_(?![A-Za-z0-9])")
_STRIKE = re.compile(r"~~(.+?)~~")
_HTML_TAG = re.compile(r"</?[A-Za-z][^>]*>")
_ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!$~|<>\"])")
_QUOTE_MARK = re.compile(r"^[ \t]*>[ \t]?", re.M)
_TABLE_SEP = re.compile(r"^\s*\|[\s\-:|]*\|\s*$")
_TABLE_LINE = re.compile(r"^[ \t]*\|.+\|[ \t]*$")
_DUP_PUNCT = re.compile(r"([。！？；，、]){2,}")


_COUNT = re.compile(r"(?<![\dA-Za-z_.,])(?P<number>[1-9][0-9]{2,3})[ \t]*(?=项|条|个|件|份|次|组|张|套|本|人次)")
_DIGITS = "零一二三四五六七八九"


def spoken_counts(text: str) -> str:
    """仅在合成前明确读出计数中间的零。保留日期、编号、版本和小数。"""
    def render(m):
        number = m["number"]
        if "0" not in number.rstrip("0"):
            return m.group()
        parts = []
        for i, digit in enumerate(number):
            if digit == "0":
                continue
            if i and number[i-1] == "0":
                parts.append("零")
            parts.append(_DIGITS[int(digit)] + ("", "十", "百", "千")[len(number)-1-i])
        return "".join(parts)
    return _COUNT.sub(render, text)


def clean_for_speech(text: str) -> str:
    """把 Markdown 排版标记与链接/路径转成可朗读的纯文字（需求 6.5）。

    保留中文文字、数字与正常标点（标点由 TTS 处理为停顿）；
    去掉 **加粗**、*斜体*、`代码`、HTML 标签等记号；
    链接只留文字，裸链接与文件路径不逐字朗读。
    """
    t = text or ""
    t = _LINK.sub(r"\1", t)                    # [文字](地址) → 文字
    t = _LINK_REF.sub(r"\1", t)                # [文字][引用] → 文字
    t = _IMAGE.sub(lambda m: f"（图片：{m.group(1) or '无说明'}）", t)
    t = _URL.sub("（链接）", t)                 # 裸链接不逐字读
    t = _WIN_PATH.sub("（路径）", t)
    t = _POSIX_PATH.sub("（路径）", t)
    t = _INLINE_CODE.sub(r"\1", t)             # 反引号：读内容不读记号
    t = _BOLD.sub(r"\2", t)
    t = _STRIKE.sub(r"\1", t)
    t = _ITALIC.sub(r"\1", t)
    t = _UNDERSCORE.sub(r"\1", t)
    t = _HTML_TAG.sub("", t)
    t = _ESCAPE.sub(r"\1", t)
    t = _QUOTE_MARK.sub("", t)
    t = t.replace("**", "").replace("__", "")   # 残留的未配对记号
    # 表格语法：分隔行整行去掉；表格行的竖线转为停顿
    lines = []
    for line in t.splitlines():
        line = _BULLET.sub("", line)            # 行首列表符号不朗读
        if _TABLE_SEP.match(line):
            continue
        if _TABLE_LINE.match(line):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            line = "，".join(c for c in cells if c)
        elif "|" in line:
            # 表格片段混在句子中（带文字前缀）：竖线同样转为停顿
            line = "，".join(c.strip() for c in line.split("|") if c.strip())
        lines.append(line)
    t = "\n".join(lines)
    t = _DUP_PUNCT.sub(r"\1", t)                # 重复标点合并
    return t.strip()


@dataclass
class Segment:
    index: int            # 全局片段序号
    para_index: int       # 所属原文段落编号（1 起）
    kind: str             # text | heading | code | table | image
    text: str             # 原文（保持原文快照语义）
    tts_text: str         # 实际送 TTS 的文字
    skipped: bool = False # 未逐字朗读（代码等）时为 True

    def to_dict(self):
        return asdict(self)


def _strip_links(text: str) -> str:
    """兼容旧名：实际做完整朗读文本清洗。"""
    return clean_for_speech(text)


def _split_long(text: str, limit: int = MAX_TTS_CHARS) -> list[str]:
    if len(text) <= limit:
        return [text]
    parts, current = [], ""
    for piece in _SENTENCE_SPLIT.split(text):
        if not piece:
            continue
        if current and len(current) + len(piece) > limit:
            parts.append(current)
            current = piece
        else:
            current += piece
    if current:
        parts.append(current)
    return parts or [text]


def _segment_paragraph(block: str, para_index: int, start_index: int,
                       read_code: bool) -> list[Segment]:
    segments: list[Segment] = []

    def add(kind, text, tts_text, skipped=False):
        segments.append(Segment(start_index + len(segments), para_index,
                                kind, text, tts_text, skipped))

    stripped = block.strip()
    heading = _HEADING.match(stripped)
    if heading:
        title = _strip_links(heading.group(2).strip())
        add("heading", stripped, title)
        return segments

    if stripped.startswith("```"):
        body = stripped.strip("`").strip()
        if read_code:
            add("code", stripped, clean_for_speech(body))
        else:
            add("code", stripped, CODE_NOTICE, skipped=True)
        return segments

    if stripped.startswith("|"):
        rows = [r for r in stripped.splitlines() if r.strip().startswith("|")]
        spoken_rows = []
        for row in rows:
            cells = [c.strip() for c in row.strip().strip("|").split("|")]
            cells = [c for c in cells if c and not set(c) <= {"-", ":", " "}]
            if cells:
                spoken_rows.append("，".join(_strip_links(c) for c in cells))
        add("table", stripped, TABLE_INTRO + "。".join(spoken_rows) + "。")
        return segments

    if _IMAGE.fullmatch(stripped):
        m = _IMAGE.fullmatch(stripped)
        alt = (m.group(1) or "").strip()
        add("image", stripped, f"这里有一张图片：{alt}。" if alt else IMAGE_NOTICE,
            skipped=not alt)
        return segments

    # 普通段落：保留列表序号，去掉项目符号；行内图片转提示；链接只读文字
    lines = []
    for line in block.splitlines():
        bullet = _BULLET.match(line)
        text = line
        if bullet:
            marker = bullet.group(2)
            prefix = marker.rstrip(".、)") + "、" if marker[0].isdigit() else ""
            text = prefix + line[bullet.end():]
        text = _IMAGE.sub(lambda m: f"（图片：{m.group(1) or '无说明'}）", text)
        lines.append(_strip_links(text))
    para_text = "\n".join(lines).strip()
    if not para_text:
        return segments
    for chunk in _split_long(para_text):
        add("text", para_text, chunk)
    return segments


def segment(text: str, read_code: bool = False) -> list[Segment]:
    """把原文切成片段。段落以空行划分；同段落的多个片段共享 para_index。"""
    blocks = [b for b in re.split(r"\n\s*\n", text) if b.strip()]
    segments: list[Segment] = []
    for para_index, block in enumerate(blocks, start=1):
        segments.extend(
            _segment_paragraph(block, para_index, len(segments), read_code))
    return segments


def speech_segments(segments: list[Segment]) -> list[Segment]:
    """需要实际合成音频的片段（跳过提示本身仍会朗读，保证不静默缺段）。"""
    return segments
