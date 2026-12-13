"""流水线：内容入库 → （用户手动）摘要 → （用户手动）播放（需求 7.1、8）。

产品规则（用户 2026-11-19 指示）：
- 新内容只进入列表（received），**不自动摘要、不自动朗读**；
- 用户在前端界面手动选择：提取 AI 摘要 / 朗读原文 / 朗读 AI 摘要。
"""
from __future__ import annotations

import hashlib
from functools import wraps
from .highlight_jobs import HighlightJobs
import re
import time

from .audiocache import AudioCache
from .capture import ReplyRecord
from .config import AppConfig
from .player import Player, PlayRequest
from .segmenter import clean_for_speech, segment
from .store import Store
from .summarizer import Summarizer
from .tts import QwenTTSEngine

SOURCE_LABELS = {
    "codex": "Codex", "dsh": "DeepSeek Harness", "grok": "Grok Bot",
    "manual": "复制内容",
}


def user_playback(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self.highlights.lock:
            self.highlights.cancel()
            return method(self, *args, **kwargs)
    return wrapped


class Pipeline:
    def __init__(self, config: AppConfig, store: Store, summarizer: Summarizer,
                 engine: QwenTTSEngine, cache: AudioCache, player: Player):
        self.config = config
        self.store = store
        self.summarizer = summarizer
        self.engine = engine
        self.cache = cache
        self.player = player
        self.highlights = HighlightJobs(self)

    # ---------------- 入库（不自动处理） ----------------

    def handle_reply(self, reply) -> str:
        """自动取文入口（SourceReply 或 ReplyRecord 均可）。"""
        if isinstance(reply, ReplyRecord):
            source = "manual"
            thread_id, turn_id = reply.thread_id, reply.turn_id
            text = reply.text
            created_at = None
        else:
            source = reply.source_id
            thread_id = f"{reply.source_id}/{reply.conversation_id}"
            turn_id = reply.turn_id
            text = reply.text
            created_at = reply.completed_at
        return self.ingest_text(text, source=source, thread_id=thread_id,
                                turn_id=turn_id, created_at=created_at,
                                user_question=getattr(reply, "user_question", None))

    def ingest_text(self, text: str, source: str = "manual",
                    thread_id: str | None = None, turn_id: str | None = None,
                    created_at: float | None = None, user_question: str | None = None,
                    scope: str = "reply") -> str:
        text = (text or "").strip()
        if not text:
            raise ValueError("正文为空时不生成猜测性概要（需求 6.1）")
        identity = f"{source}|{thread_id}|{turn_id}|{text}"
        if scope != "reply":
            identity += f"|scope:{scope}"
        item_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
        segments = [s.to_dict() for s in segment(text)]
        self.store.save_content({
            "id": item_id, "source": source, "thread_id": thread_id,
            "turn_id": turn_id, "created_at": created_at or time.time(),
            "text": text, "user_question": user_question, "scope": scope,
            "chars": len(text), "sha256": hashlib.sha256(text.encode()).hexdigest(),
            "segments": segments, "status": "received",
        })
        self.store.log_event("content_received", item_id, source=source,
                             chars=len(text))
        return item_id

    # ---------------- 手动：提取摘要 ----------------

    def summarize_item(self, item_id: str) -> dict:
        with self.highlights.lock:
            item = self.store.get_content(item_id)
            if item is None:
                raise KeyError(f"无此条目: {item_id}")
            self.store.set_status(item_id, "summarizing")
        started = time.perf_counter()
        result = self.summarizer.run(item["text"],
                                     source_name=self.source_label(item_id),
                                     user_question=item.get("user_question"))
        elapsed = time.perf_counter() - started
        result["item_id"] = item_id
        with self.highlights.lock:
            current = self.store.get_content(item_id)
            if current is None or current["created_at"] != item["created_at"]:
                raise KeyError("该记录已清除")
            self.store.save_summary(item_id, result)
            if result["status"] == "ready":
                self.store.set_status(item_id, "ready")
                self.store.log_event("summary_ready", item_id,
                                     engine=result["engine"],
                                     seconds=round(elapsed, 2),
                                     fallback=bool(result.get("fallback")))
            else:
                self.store.set_status(item_id, "summary_unavailable")
                self.store.log_event("summary_failed", item_id,
                                     errors=result.get("errors", []))
        return result

    def source_label(self, item_id: str) -> str:
        item = self.store.get_content(item_id)
        source = (item or {}).get("source", "manual")
        return SOURCE_LABELS.get(source, source)

    # ---------------- 手动：播放 ----------------

    @user_playback
    def play_item(self, item_id: str, mode: str = "summary",
                  voice: str | None = None) -> dict:
        item = self.store.get_content(item_id)
        if item is None:
            raise KeyError(f"无此条目: {item_id}")
        voice = voice or self.config.get("default_voice", "Serena")
        if mode == "summary":
            summary = self.store.get_summary(item_id)
            if not summary or summary["status"] != "ready":
                mode = "full"  # 概要不可用 → 直接朗读原文（需求 8）
            else:
                segs = [{"index": 0, "para_index": 0,
                         "tts_text": summary["speech_script"]}]
        if mode == "full":
            segs = [{"index": s["index"], "para_index": s["para_index"],
                     "tts_text": s["tts_text"]} for s in item["segments"]]
        self.player.play(PlayRequest(item_id=item_id, segments=segs, mode=mode,
                                     voice=voice))
        self.store.save_progress(item_id, mode, voice, 0)
        self.store.log_event("playback_start", item_id, mode=mode, voice=voice)
        return {"item_id": item_id, "status": "playing", "mode": mode,
                "voice": voice}

    def retry_playback(self) -> bool:
        job = self.highlights.status()
        if job and job["status"] == "failed":
            self.highlights.start(job["item_id"], method=job["method"])
            return True
        item_id = self.player.status()["item_id"]
        return bool(item_id and self.store.get_content(item_id) and self.player.retry())

    @user_playback
    def stop(self) -> None:
        self.player.stop()

    def pause(self) -> None:
        self.player.pause()

    def resume(self) -> None:
        self.player.resume()

    def status(self) -> dict:
        report = self.player.status()
        job = self.highlights.status()
        report["highlight_job"] = job
        if job and job["status"] == "generating":
            report.update(state="playing", preparing=True, mode="highlights",
                          item_id=job["item_id"], message=job["message"])
        elif job and job["status"] == "failed":
            report.update(state="error", preparing=False, mode="highlights", item_id=job["item_id"],
                          error={"id": job["id"], "kind": "highlights", "message": job["message"]})
        return report

    # ---------------- 手动：选段续读（S1/S2） ----------------

    @staticmethod
    def _flex_find(haystack: str, needle: str) -> int:
        """空白不敏感查找（选中文本来自渲染后的界面，空白可能与原文不同）。"""
        if not needle:
            return -1
        parts = [re.escape(p) for p in needle.split()]
        if not parts:
            return -1
        match = re.search(r"\s*".join(parts), haystack)
        return match.start() if match else -1

    def _locate_selection(self, item: dict, sel: str):
        """把选中文字定位到条目片段：优先用选区开头定位（锚点=选中起点）。"""
        head, tail = sel[:24], sel[-24:]
        for i, seg in enumerate(item["segments"]):
            pos = self._flex_find(seg["tts_text"], head)
            if pos >= 0:
                return {"seg_index": i, "cut": pos}
        for i, seg in enumerate(item["segments"]):
            pos = self._flex_find(seg["tts_text"], tail)
            if pos >= 0:
                return {"seg_index": i, "cut": pos}
        return None

    @user_playback
    def play_selection(self, text: str, mode: str = "to_end",
                       voice: str | None = None) -> dict:
        """选段续读：选中文字 → 定位已收录回复 → 朗读。

        mode="to_end"   从选中处读到本条回复结尾（S1）
        mode="selection" 只读选中文字（S2）
        未命中时把选中内容入库（来源：复制内容）并朗读。
        """
        if mode not in ("to_end", "selection"):
            raise ValueError(f"未知模式: {mode}")
        sel_raw = (text or "").strip()
        sel = clean_for_speech(sel_raw)
        if len(sel) < 4:
            raise ValueError("选中内容过短或为空")
        voice = voice or self.config.get("default_voice", "Serena")

        for item in self.store.list_content(limit=200):
            found = self._locate_selection(item, sel)
            if not found:
                continue
            if mode == "selection":
                segs = [{"index": 0, "para_index": 0, "tts_text": sel}]
            else:
                segs = []
                first = item["segments"][found["seg_index"]]
                head_text = first["tts_text"][found["cut"]:]
                idx = 0
                if head_text.strip():
                    segs.append({"index": idx, "para_index": first["para_index"],
                                 "tts_text": head_text})
                    idx += 1
                for seg in item["segments"][found["seg_index"] + 1:]:
                    segs.append({"index": idx, "para_index": seg["para_index"],
                                 "tts_text": seg["tts_text"]})
                    idx += 1
            self.player.play(PlayRequest(item_id=item["id"], segments=segs,
                                         mode=f"selection_{mode}", voice=voice))
            self.store.log_event("play_selection", item_id=item["id"],
                                 mode=mode, matched=True)
            return {"matched": True, "item_id": item["id"], "mode": mode,
                    "start_segment": found["seg_index"], "status": "playing"}

        # 未命中：选中内容入库并朗读
        item_id = self.ingest_text(sel_raw, source="manual")
        if mode == "selection":
            segs = [{"index": 0, "para_index": 0, "tts_text": sel}]
        else:
            item = self.store.get_content(item_id)
            segs = [{"index": s["index"], "para_index": s["para_index"],
                     "tts_text": s["tts_text"]} for s in item["segments"]]
        self.player.play(PlayRequest(item_id=item_id, segments=segs,
                                     mode=f"selection_{mode}", voice=voice))
        self.store.log_event("play_selection", item_id=item_id,
                             mode=mode, matched=False)
        return {"matched": False, "item_id": item_id, "mode": mode,
                "status": "playing"}

    # ---------------- 生命周期 ----------------

    def clear_history(self) -> dict:
        """停止和取消当前工作，清除本应用保存的历史与音频。"""
        with self.highlights.lock:
            self.highlights.cancel(forget=True)
            with self.player.stopped_and_drained():
                freed = self.cache.clear_audio()
                deleted = self.store.clear_history()
        return {"deleted_count": deleted, "cache": {"freed_bytes": freed}}

    def shutdown(self, clear_audio: bool = True) -> dict:
        """正常退出：停止播放、关闭文件，清除音频缓存（需求 9.1.1）。"""
        self.highlights.close()
        self.player.shutdown()
        freed = self.cache.clear_audio() if clear_audio else 0
        self.store.log_event("shutdown", freed_audio_bytes=freed)
        return {"freed_audio_bytes": freed}
