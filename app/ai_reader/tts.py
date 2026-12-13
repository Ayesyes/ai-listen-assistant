"""本地语音引擎：Qwen3-TTS-0.6B-CustomVoice（mlx-audio），预置音色 Uncle_Fu / Serena。

与 技术验证/tts/run_probe.py 相同的调用方式与已验证模型；按需加载，可卸载。
语音包（F11）：同引擎音色只需包配置（voices.json），共享同一基础模型，不重复下载。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path

from . import paths

PRESET_VOICES = ["Uncle_Fu", "Serena"]
ENGINE_ID = "qwen3-tts-0.6b-customvoice"
SAMPLE_RATE = 24000

VOICES_FILE = "voices.json"


class TTSError(RuntimeError):
    pass


def segment_cache_key(text: str, voice: str, model_version: str) -> str:
    """缓存标识：内容版本（文本哈希）＋音色＋模型版本共同参与（需求 6.5/6.8）。"""
    raw = f"{model_version}|{voice}|{text}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


class VoiceRegistry:
    """音色登记：预置音色 + 同引擎导入音色（包配置）。"""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else paths.app_data_dir() / VOICES_FILE

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            return {"installed": []}

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")

    def list(self) -> list[dict]:
        voices = [{"name": v, "engine": ENGINE_ID, "preset": True}
                  for v in PRESET_VOICES]
        voices += self._load().get("installed", [])
        return voices

    def names(self) -> list[str]:
        return [v["name"] for v in self.list()]

    def add(self, name: str, source: str = "imported") -> dict:
        """新增同引擎音色（只需配置，不改主应用、不重复下载基础模型）。"""
        if name in self.names():
            raise TTSError(f"音色已存在: {name}")
        entry = {"name": name, "engine": ENGINE_ID, "preset": False,
                 "source": source}
        data = self._load()
        data.setdefault("installed", []).append(entry)
        self._save(data)
        return entry

    def remove(self, name: str) -> None:
        data = self._load()
        before = data.get("installed", [])
        data["installed"] = [v for v in before if v["name"] != name]
        if len(data["installed"]) == len(before):
            raise TTSError(f"不能移除：{name} 不存在或是预置音色（预置音色随模型保留）")
        self._save(data)


class QwenTTSEngine:
    """线程安全的合成引擎封装：lazy load、按片段合成、可卸载。"""

    def __init__(self, model_path: Path, voices: VoiceRegistry | None = None):
        self.model_path = Path(model_path)
        self.voices = voices or VoiceRegistry()
        self._model = None
        self._lock = threading.RLock()
        self.model_version = ""  # 加载后记录路径与校验元数据
        self.last_metrics: dict = {}

    def is_loaded(self) -> bool:
        return self._model is not None

    def load(self, timeout_s: float = 150.0) -> float:
        with self._lock:
            if self._model is not None:
                return 0.0
            if not self.model_path.exists():
                raise TTSError("未找到本地语音模型。安装版请退出后重新打开并完成下载，"
                               "源码版请检查模型路径或运行 app/setup.sh --download-model。")
            started = time.perf_counter()
            from mlx_audio.tts.utils import load_model  # 延迟导入
            self._model = load_model(self.model_path)
            self.model_version = f"{ENGINE_ID}@{self.model_path.name}"
            elapsed = time.perf_counter() - started
            if elapsed > timeout_s:
                raise TTSError(f"模型加载超过 {timeout_s}s（实际 {elapsed:.1f}s）")
            return elapsed

    def unload(self) -> None:
        with self._lock:
            self._model = None

    def synthesize(self, text: str, voice: str, out_path: Path,
                   should_cancel=None) -> dict:
        """合成一段文字到 WAV（PCM_16/24kHz），返回度量。

        should_cancel：返回 True 时在下一块边界取消合成（停止/切换播放用）。
        """
        if voice not in self.voices.names():
            raise TTSError(f"未安装的音色: {voice}")
        import numpy as np
        import soundfile as sf
        import mlx.core as mx

        started = time.perf_counter()
        chunks = []
        token_count = 0
        try:
            # 关键：整个 generate 过程必须持锁串行——mlx/Metal 的 GPU 流不支持
            # 多线程并发调用 generate（并发会导致 Stream 错误乃至段错误）。
            with self._lock:
                if self._model is None:
                    self.load()
                model = self._model
                for r in model.generate(text=text, voice=voice, lang_code="chinese",
                                        stream=True, streaming_interval=1.0,
                                        max_tokens=2048, verbose=False):
                    if should_cancel and should_cancel():
                        raise TTSError("合成已取消")
                    mx.eval(r.audio)
                    audio = np.asarray(r.audio, dtype=np.float32).reshape(-1).copy()
                    if not len(audio):
                        continue
                    if r.sample_rate != SAMPLE_RATE:
                        raise TTSError(f"意外采样率 {r.sample_rate}")
                    chunks.append(audio)
                    token_count += r.token_count
        except TTSError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise TTSError(f"合成失败: {exc}") from exc
        if not chunks:
            raise TTSError("合成没有产生音频")
        all_audio = np.concatenate(chunks)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        sf.write(out_path, all_audio, SAMPLE_RATE, subtype="PCM_16")
        metrics = {
            "chars": len(text), "voice": voice,
            "generation_s": time.perf_counter() - started,
            "audio_duration_s": len(all_audio) / SAMPLE_RATE,
            "tokens": token_count,
            "first_chunk_s": None,
        }
        metrics["rtf"] = metrics["generation_s"] / max(metrics["audio_duration_s"], 1e-6)
        self.last_metrics = metrics
        return metrics

    def synthesize_bytes(self, text: str, voice: str, should_cancel=None) -> bytes:
        """合成并返回 WAV 字节（供缓存写入接口使用）。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "seg.wav"
            self.synthesize(text, voice, out, should_cancel=should_cancel)
            return out.read_bytes()
