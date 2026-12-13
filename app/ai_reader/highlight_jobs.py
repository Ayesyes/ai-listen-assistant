"""显式点击生成听稿；取消、去重、证据回听与模型缓存。"""
from __future__ import annotations
import copy
import hashlib
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from .credentials import load_key
from .highlights import LOCAL_RULES_VERSION, RULES_VERSION, cache_key
from .player import PlayRequest
from .segmenter import segment, spoken_counts
from .sources.dsh import DshAdapter
from .sources.grok import resolve_grok_voice_transcript


def paragraphs(text):
    return [p for p in re.split(r"\n\s*\n", text) if p.strip()]


def compact(text):
    return re.sub(r"\s+", "", text)


_BULLET = re.compile(r"^ {0,3}[-+*][ \t]+(?=[^\s\d+\-−])")
_FENCE_LINE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_CELL_BAR = re.compile(r"(?<!\\)\|")
_DIVIDER = re.compile(r":?-+:?")


def _cells(line):
    fields = _CELL_BAR.split(line.strip())
    if len(fields) < 2:
        return []
    if not fields[0]:
        fields.pop(0)
    if fields and not fields[-1]:
        fields.pop()
    return [field.strip().replace(r"\|", "|") for field in fields]


def _render_blocks(text: str, marker: str) -> str:
    """按表头与对齐行识别表格。正文管道、负号和代码内容不作表格处理。"""
    lines = text.splitlines()
    fence = ""
    in_table = False
    skip = -1
    for i, line in enumerate(lines):
        if i == skip:
            continue
        match = _FENCE_LINE.match(line)
        if fence:
            if match and match[1].startswith(fence) and line.strip() == match[1]:
                fence = ""
            continue
        if match:
            fence = match[1]
            in_table = False
            continue
        if in_table:
            fields = _cells(line)
            if fields:
                lines[i] = " ".join(fields)
                continue
            in_table = False
        if "|" in line and i + 1 < len(lines) and "|" in lines[i+1]:
            divider = _cells(lines[i+1])
            if divider and all(_DIVIDER.fullmatch(c) for c in divider):
                fields = _cells(line)
                if len(fields) == len(divider):
                    lines[i] = " ".join(fields)
                    skip = i + 1
                    lines[skip] = ""
                    in_table = True
                    continue
        lines[i] = _BULLET.sub(marker, line)
    return "\n".join(lines)


def visible_text(text: str, *, marker="• ") -> str:
    """屏幕文字用于定位，摘要与证据始终读取未修改的原文。"""
    text = re.sub(r"\[([^\]]+)\]\([^\n)]+\)", r"\1", text)
    if "|" in text or re.search(r"(?m)^ {0,3}[-+*][ \t]", text):
        text = _render_blocks(text, marker)
    text = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", text)
    text = text.replace("**", "").replace("__", "").replace("`", "")
    return compact(text)


def reply_matches(candidates, text, source, *, check_steps=False):
    """只允许完整连续的可见子串，既不模糊匹配，也不跨两条回复拼接。"""
    selected = compact(text)
    # AX 在表格或链接边缘可能保留不可见的对象占位符。
    screen = visible_text(text.replace("\ufffc", "").replace("\u200b", ""))
    matches = []
    for item in candidates:
        raw = item["text"]
        if selected in compact(raw):
            matches.append(item)
            continue
        if not screen:
            continue
        visible = visible_text(raw)
        if screen in visible:
            matches.append(item)
            continue
        # Web 渲染的列表标记有时不属于 AX 选区。只在源文的行首去掉标记。
        if source == "codex" and "•" in visible and screen in visible_text(raw, marker=""):
            matches.append(item)
            continue
        if (source == "dsh" and check_steps and visible and len(screen) > len(visible)
                and screen.endswith(visible)):
            # 不可仅凭末尾相同就采信。核实整个选区来自同一已完成回合。
            steps = DshAdapter().completed_steps(item)
            if steps and "".join(visible_text(step) for step in steps).endswith(screen):
                matches.append(item)
    return matches


def _is_current_highlight(result):
    if not result:
        return False
    version = LOCAL_RULES_VERSION if result.get("method") == "local" else RULES_VERSION
    return result.get("rules_version") == version


class HighlightJobs:
    def __init__(self, pipeline, generator=None):
        self.pipeline = pipeline
        self.lock = threading.RLock()
        self.generator = generator
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="highlight")
        self.inflight = {}
        self.current = None
        self.closed = False
        self._intent = 0

    def _generator(self):
        if self.generator is not None:
            return self.generator
        from .highlights import HighlightGenerator
        from .model_providers import GLMBackend, DeepSeekBackend, provider_info
        provider = self.pipeline.config.get("highlights_provider", "dashscope")
        model = self.pipeline.config.get("highlights_model", provider_info(provider)["default_model"])
        key = load_key(provider)
        if provider in ("glm", "deepseek"):
            backend_cls = GLMBackend if provider == "glm" else DeepSeekBackend
            return HighlightGenerator(backend=backend_cls(model, key), model=model)
        return HighlightGenerator(api_key=key, model=model)

    def cancel(self, *, forget=False):
        """调用方必须持lock，且下一次播放与检查序列在同一锁域。"""
        self._intent += 1
        if forget:
            self.current = None
            self.inflight.clear()
        elif self.current and self.current["status"] in ("generating", "playing", "failed"):
            self.current["status"] = "cancelled"

    def _report(self):
        return copy.deepcopy(self.current)

    @staticmethod
    def _cache_key(item, method, engine):
        key = cache_key(item["text"], item.get("user_question"), item.get("scope", "reply"), method, engine)
        return hashlib.sha256((item["id"] + ":" + key).encode()).hexdigest()

    def status(self):
        with self.lock:
            if self.current and self.current["status"] == "playing":
                p = self.pipeline.player.status()
                if p["state"] == "idle":
                    self.current["status"] = "completed"
                elif p["state"] == "error":
                    self.current.update(status="failed", code="audio_playback_failed",
                                        message=(p.get("error") or {}).get("message", "音频播放失败，请重试"))
                elif p["state"] == "playing" and not p.get("preparing"):
                    self.current["message"] = "正在播放重点" if self.current["method"] == "ai" else "正在播放本地摘句"
            return self._report()

    def start(self, item_id, method="ai", voice=None, _intent=None):
        if method not in ("ai", "local"):
            raise ValueError("未知听稿方式")
        # 在任何可能阻塞的读取之前登记用户意图；停止不必等待读库/初始化。
        with self.lock:
            current = self.status()
            if (_intent is None and current and current["item_id"] == item_id
                    and current["method"] == method
                    and current["status"] in ("generating", "playing")):
                return current
            if _intent is None:
                self.cancel()
                self.pipeline.player.stop()
                _intent = self._intent
        item = self.pipeline.store.get_content(item_id)
        if item is None:
            raise KeyError("无此条目")
        if len(item["text"]) > 20000:
            raise ValueError("全文超过20,000字符，请选段后听所选重点")
        scope = item.get("scope", "reply")
        generator = self._generator()
        key = self._cache_key(item, method, generator.cache_engine(method))
        selected_voice = voice or self.pipeline.config.get("default_voice", "Serena")
        with self.lock:
            if self.closed:
                raise ValueError("服务正在退出")
            if _intent != self._intent:
                return {"id": uuid.uuid4().hex, "status": "cancelled", "item_id": item_id,
                        "cache_key": key, "method": method, "scope": scope,
                        "message": "已取消"}
            if self.pipeline.store.get_content(item_id) is None:
                raise KeyError("该记录已清除")
            self.current = {"id": uuid.uuid4().hex, "item_id": item_id, "cache_key": key,
                            "status": "generating", "method": method, "scope": scope,
                            "voice": selected_voice, "started_at": time.time(),
                            "message": "正在整理重点" if method == "ai" else "正在提取本地摘句"}
            token = self.current["id"]
            cached = self.pipeline.store.get_highlight(key)
            if (_is_current_highlight(cached) and cached.get("status") == "ready"
                    and cached.get("method") == method and not cached.get("fallback")):
                self._finish(token, item, key, cached, True)
                return self._report()  # 重听已生成版本不联网，不要求仍配置密钥。
            if method == "ai" and not self.pipeline.config.get("highlights_cloud_enabled", False):
                self.current.update(status="failed", code="consent_required",
                                    message="请先启用AI听稿，确认将选定原文和同回合问题发送至所选模型服务商")
                return self._report()
            if method == "ai" and self.generator is None and not load_key(
                    self.pipeline.config.get("highlights_provider", "dashscope")):
                self.current.update(status="failed", code="missing_key", message="尚未配置所选服务商的 API Key")
                return self._report()
            future = self.inflight.get(key)
            if future is None:
                future = self.pool.submit(generator.generate, item["text"],
                    source_name=self.pipeline.source_label(item_id),
                    user_question=item.get("user_question"), scope=scope, method=method)
                self.inflight[key] = future
            future.add_done_callback(lambda f: self._generated(f, token, item, key))
            return self._report()

    def _generated(self, future, token, item, key):
        try:
            result = future.result()
        except Exception:
            result = {"status": "failed", "errors": ["听稿生成失败，请重试"], "error_code": "generation_failed"}
        with self.lock:
            if self.inflight.get(key) is future:
                self.inflight.pop(key, None)
            if self.closed:
                return
            self._finish(token, item, key, result, False)

    def _finish(self, token, item, key, result, cached):
        # 本方法始终持lock；原文、停止、选区续读入口也共享它。
        if not self.current or self.current["id"] != token or self.current["status"] != "generating":
            return
        if (self.current["method"] == "ai" and result.get("status") == "ready"
                and (result.get("method") != "ai" or result.get("fallback")
                     or result.get("engine") == "local-extractive")):
            result = {"status": "failed", "error_code": "invalid_method",
                      "errors": ["没有可播放的 AI 听稿，请重试"]}
        if result.get("status") != "ready":
            message = "；".join(result.get("errors") or ["听稿校验失败"])
            if result.get("error_code") == "validation_failed":
                issue = ("数字或单位" if "数字" in message else "适用条件" if "条件" in message
                         else "摘要与原文的对应关系")
                message = f"未能核实{issue}，这次没有播放。可以重试，或改听原文。"
            self.current.update(status="failed", code=result.get("error_code", "generation_failed"),
                                message=message)
            # 保留范围和错误类型，不把原文或模型回复写进事件日志。
            self.pipeline.store.log_event("highlight_failed", item["id"], method=self.current["method"],
                                          scope=self.current["scope"], code=self.current["code"])
            return
        result = copy.deepcopy(result)
        result.update(cache_key=key, item_id=item["id"], content_sha256=item["sha256"],
                      scope=item.get("scope", "reply"))
        for sentence in result.get("sentences", []):
            for ev in sentence.get("evidence", []):
                ev.update(item_id=item["id"], content_sha256=item["sha256"])
        self.pipeline.store.save_highlight(key, item["id"], result)
        # 听稿音轨与原文段号不同，para_index=0；绝不靠该序号推断原文。
        segments = [{"index": i, "para_index": 0, "tts_text": spoken_counts(s.tts_text)}
                    for i, s in enumerate(segment(result["speech_script"]))]
        if not segments:
            self.current.update(status="failed", message="听稿为空，未播放", code="empty_script")
            return
        try:
            self.pipeline.player.play(PlayRequest(item_id=item["id"], segments=segments,
                mode="highlights" if result.get("method") == "ai" else "local_highlights",
                voice=self.current["voice"]))
        except Exception:
            self.current.update(status="failed", code="playback_start_failed",
                                message="听稿已生成，但播放器未就绪，请重试")
            return
        self.current.update(status="playing", message="正在准备朗读", cached=cached,
                            engine=result.get("engine"), generation_seconds=round(time.time()-self.current["started_at"],3))
        self.pipeline.store.log_event("highlight_play", item["id"], method=result.get("method"), scope=result.get("scope"),
                                     cached=cached, engine=result.get("engine"))

    def from_selection(self, text, scope="selection", source=None, method="ai"):
        if not isinstance(text, str) or len(text.strip()) < 4:
            raise ValueError("请选择至少4个字符")
        if len(text) > 20000:
            raise ValueError("内容超过20,000字符，请缩小选区")
        request_key = hashlib.sha256(repr((scope, source, method, text)).encode()).hexdigest()
        with self.lock:
            current = self.status()
            if (current and current.get("selection_request") == request_key
                    and current["status"] in ("generating", "playing")
                    and (scope != "reply" or current.get("source_count") == self.pipeline.store.source_count(source))):
                return current
            self.cancel()
            self.pipeline.player.stop()
            intent = self._intent
        if scope == "reply":
            if source not in ("grok", "dsh", "codex"):
                raise ValueError("无法确定是哪条回复，请改用听所选重点")
            candidates = self.pipeline.store.find_source_candidates(source)
            matches = reply_matches(candidates, text, source, check_steps=(
                source == "dsh" and self.pipeline.config.get("enable_dsh") is True))
            match = matches[0] if len(matches) == 1 else None
            if (match is None and len(matches) == 2 and source == "grok"
                    and self.pipeline.config.get("enable_grok") is True):
                match = resolve_grok_voice_transcript(matches)
            if match is None:
                self.pipeline.store.log_event("highlight_match_failed", None, scope=scope, source=source,
                                              chars=len(text), candidates=len(matches))
                raise ValueError("无法确定是哪条回复，请改用听所选重点")
            item_id = match["id"]
        elif scope in ("selection", "imported"):
            item_id = self.pipeline.ingest_text(text, source="manual", scope=scope)
        else:
            raise ValueError("未知输入范围")
        result = self.start(item_id, method=method, _intent=intent)
        with self.lock:
            if self.current and self.current["id"] == result["id"]:
                self.current["selection_request"] = request_key
                self.current["source_count"] = len(candidates) if scope == "reply" else None
                return self._report()
        return result

    def latest(self, item_id):
        result = self.pipeline.store.latest_highlight(item_id)
        return result if _is_current_highlight(result) else None

    def play_evidence(self, item_id, key, sentence_index, evidence_index=0):
        with self.lock:
            item = self.pipeline.store.get_content(item_id)
            result = self.pipeline.store.get_highlight(key)
            if not item or not result or result.get("item_id") != item_id or result.get("content_sha256") != item["sha256"]:
                raise ValueError("原文版本已变化，请查看本条原文")
            if not _is_current_highlight(result):
                raise ValueError("此听稿使用旧版校验，请重新点击听重点")
            if type(sentence_index) is not int or type(evidence_index) is not int or min(sentence_index, evidence_index) < 0:
                raise ValueError("无效的依据位置")
            try:
                ev = result["sentences"][sentence_index]["evidence"][evidence_index]
                para = ev["paragraph"]
                blocks = paragraphs(item["text"])
                quote = compact(ev["quote"])
                if not quote or type(para) is not int or not 1 <= para <= len(blocks):
                    raise ValueError()
                occurrences = sum(compact(p).count(quote) for p in blocks)
                if occurrences != 1 or quote not in compact(blocks[para-1]):
                    raise ValueError()
            except (KeyError, IndexError, TypeError, ValueError):
                raise ValueError("依据重复或无法唯一定位，请查看本条原文") from None
            first = next((i for i,s in enumerate(item["segments"]) if s["para_index"] == para), None)
            if first is None:
                raise ValueError("此段没有可朗读内容，请查看本条原文")
            self.cancel()
            segs = [dict(s, index=n) for n,s in enumerate(item["segments"][first:])]
            self.pipeline.player.play(PlayRequest(item_id, segs, "original_evidence",
                self.pipeline.config.get("default_voice", "Serena")))
            return {"item_id": item_id, "paragraph": para, "status": "playing"}

    def close(self):
        with self.lock:
            self.cancel()
            self.closed = True
        self.pool.shutdown(wait=False, cancel_futures=True)
