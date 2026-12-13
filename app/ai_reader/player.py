"""播放器：单音轨、播放队列、暂停/继续/停止、段落定位与预取（F05、F06、F08）。

- 任何时刻只播放一个音轨；新回复不打断正在听的全文（自动条目排队）；
- 用户主动选择另一条时先停当前条目；
- 连续自动播报最多 max_auto_plays 条，之后仅提示；等待超过 auto_stale_s 的条目转待听；
- 音频经缓存合成与复用；预取有限片段并计入缓存额度。
"""
from __future__ import annotations

import threading
import time
import wave
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from .audiocache import AudioCache, CacheFull
from .tts import QwenTTSEngine, segment_cache_key


class PlayerError(RuntimeError):
    pass


# ---------------- 音频输出后端 ----------------

class SoundDeviceSink:
    """基于 sounddevice 的文件播放。

    每次打开输出流都重新查询系统默认输出设备。耳机插拔或默认设备切换后，
    旧 PortAudio 进程可能持续无法打开默认流；第一次失败时重置 PortAudio，
    等设备稳定后从原音频帧重试一次，仍失败才交给播放器显示错误。
    """

    def __init__(self, block_frames: int = 2048, stream_factory=None,
                 device_provider=None, reset_output=None):
        self.block_frames = block_frames
        self._stream_factory = stream_factory or self._make_stream
        self._device_provider = device_provider or self._default_device
        self._reset_output = reset_output or self._reset_portaudio

    @staticmethod
    def _default_device():
        import sounddevice as sd
        return sd.query_devices(kind="output")["index"]

    @staticmethod
    def _reset_portaudio():
        import sounddevice as sd
        terminate = getattr(sd, "_terminate", None)
        initialize = getattr(sd, "_initialize", None)
        if terminate and initialize:
            terminate()
            initialize()

    @staticmethod
    def _make_stream(sample_rate: int, device):
        import sounddevice as sd
        return sd.OutputStream(device=device, samplerate=sample_rate, channels=1,
                               dtype="float32", latency="low")

    @staticmethod
    def _is_output_error(exc: Exception) -> bool:
        # 不导入具体异常类型，便于隔离测试；sounddevice 的打开/写入错误均为它。
        return exc.__class__.__name__ == "PortAudioError"

    def play(self, wav_path: Path, rate: float, stop_event: threading.Event,
             pause_event: threading.Event, on_start=None) -> dict:
        metrics = {"frames_played": 0, "stopped": False, "paused_ms": 0,
                   "stop_latency_s": None, "output_retries": 0}
        position = {"frame": 0}
        for attempt in range(2):
            try:
                return self._play_once(wav_path, rate, stop_event, pause_event,
                                       on_start, position, metrics)
            except Exception as exc:
                if (attempt or stop_event.is_set()
                        or not self._is_output_error(exc)):
                    raise
                metrics["output_retries"] += 1
                try:
                    self._reset_output()
                except Exception:
                    pass  # 重试仍会重新查询设备；重置失败时保留原始错误路径
                if stop_event.wait(0.25):
                    metrics["stopped"] = True
                    return metrics
        raise AssertionError("unreachable")

    def _play_once(self, wav_path: Path, rate: float,
                   stop_event: threading.Event, pause_event: threading.Event,
                   on_start, position: dict, metrics: dict) -> dict:
        import numpy as np

        stop_called_at = getattr(stop_event, "set_at", None)
        started = False
        with wave.open(str(wav_path), "rb") as wf:
            assert wf.getsampwidth() == 2 and wf.getnchannels() == 1
            sample_rate = wf.getframerate()
            wf.setpos(position["frame"])
            # 不使用进程启动时缓存的设备；每次（含重试）都取当前默认输出。
            device = self._device_provider()
            with self._stream_factory(sample_rate, device) as stream:
                while True:
                    if stop_event.is_set():
                        metrics["stopped"] = True
                        if stop_called_at:
                            metrics["stop_latency_s"] = time.perf_counter() - stop_called_at
                        return metrics
                    if pause_event.is_set():
                        time.sleep(0.02)
                        metrics["paused_ms"] += 20
                        continue
                    frame_pos = wf.tell()
                    raw = wf.readframes(self.block_frames)
                    if not raw:
                        return metrics
                    # 写流失败时重试当前块，不跳过用户正在听的内容。
                    position["frame"] = frame_pos
                    audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                    if rate and abs(rate - 1.0) > 1e-3:
                        n = max(1, int(len(audio) / rate))
                        audio = np.interp(np.linspace(0, len(audio) - 1, n),
                                          np.arange(len(audio)), audio).astype(np.float32)
                    if not started:
                        started = True
                        if on_start:
                            on_start()
                    stream.write(audio.reshape(-1, 1))
                    position["frame"] = wf.tell()
                    metrics["frames_played"] += len(audio)


class StubSink:
    """测试用输出后端：记录调用，可注入块耗时。"""

    def __init__(self, block_s: float = 0.0):
        self.calls: list[dict] = []
        self.block_s = block_s
        self.playing = False
        self.overlap_detected = False

    def play(self, wav_path, rate, stop_event, pause_event, on_start=None) -> dict:
        if self.playing:
            self.overlap_detected = True
        self.playing = True
        metrics = {"frames_played": 0, "stopped": False}
        started = time.perf_counter()
        try:
            if on_start:
                on_start()
            while self.block_s == 0 or time.perf_counter() - started < 30:
                if stop_event.is_set():
                    metrics["stopped"] = True
                    return metrics
                if pause_event.is_set():
                    time.sleep(0.005)
                    continue
                if self.block_s == 0:
                    return metrics
                time.sleep(min(0.01, self.block_s))
                if time.perf_counter() - started >= self.block_s:
                    return metrics
        finally:
            self.playing = False
            self.calls.append({"wav": str(wav_path), "rate": rate,
                               "stopped": metrics["stopped"]})
        return metrics


# ---------------- 播放请求 ----------------

@dataclass
class PlayRequest:
    item_id: str
    segments: list[dict]          # {"index", "para_index", "tts_text"}
    mode: str                     # summary | full
    voice: str
    auto: bool = False
    created_at: float = field(default_factory=time.time)


class Player:
    def __init__(self, engine: QwenTTSEngine, cache: AudioCache,
                 sink=None, on_event=None,
                 prefetch_segments: int = 2, max_auto_plays: int = 3,
                 auto_stale_s: float = 600.0):
        self.engine = engine
        self.cache = cache
        self.sink = sink or SoundDeviceSink()
        self.on_event = on_event or (lambda name, **kw: None)
        self.prefetch_segments = prefetch_segments
        self.max_auto_plays = max_auto_plays
        self.auto_stale_s = auto_stale_s

        self.rate = 1.0
        self._queue: list[PlayRequest] = []
        self._current: PlayRequest | None = None
        self._seg_index = 0
        self._state = "idle"
        self._preparing = False
        self._last_error: dict | None = None
        self._error_seq = 0
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._transition = threading.RLock()  # 切换音轨时可等待旧线程，但不占用状态锁
        self._auto_plays = 0
        self._prefetch_threads: list[threading.Thread] = []

    # ---------------- 控制 ----------------

    def play(self, request: PlayRequest) -> None:
        """用户主动播放：停止当前条目并立即切换（单音轨）；并重置连续自动播报计数。"""
        with self._transition:
            with self._lock:
                self._queue = [q for q in self._queue if not q.auto]
                self._auto_plays = 0
                self._cancel_track()
            self._begin(request)

    def _auto_planned(self) -> int:
        """已开始＋已排队的自动播报条数（用于连续自动播报上限）。"""
        return self._auto_plays + sum(1 for q in self._queue if q.auto)

    def enqueue_auto(self, request: PlayRequest) -> str:
        """自动概要排队。返回 playing | queued | pending（超量或过期转待听）。"""
        with self._transition:
            with self._lock:
                if self._auto_planned() >= self.max_auto_plays:
                    return "pending"
                if self._state in ("playing", "paused") and self._current:
                    self._queue.append(request)
                    return "queued"
                self._cancel_track()
            self._begin(request)
            return "playing"

    def _cancel_track(self) -> None:
        """调用方持状态锁；不在此处等待线程。"""
        self._stop.set()
        self._pause.clear()
        self._state = "stopped"
        self._preparing = False

    def _begin(self, request: PlayRequest, index: int = 0, paused: bool = False,
               count_auto: bool = True) -> None:
        """调用方持切换锁，旧音轨必须退出后才能开启新音轨。"""
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                raise PlayerError("上一条音轨尚未结束，请稍后重试")
        with self._lock:
            self._stop = threading.Event()
            self._pause = threading.Event()
            if paused:
                self._pause.set()
            self._current = request
            self._seg_index = index
            self._state = "paused" if paused else "playing"
            self._preparing = True
            self._last_error = None
            if request.auto and count_auto:
                self._auto_plays += 1
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def apply_settings(self, voice: str | None = None, rate: float | None = None) -> None:
        """当前片段换音色/语速时从片段开头重播；已暂停则保持暂停。"""
        with self._transition:
            with self._lock:
                previous_rate = self.rate
                if rate is not None:
                    self.set_rate(rate)
                request = self._current
                if not request or self._state not in ("playing", "paused"):
                    return
                if (voice is None or voice == request.voice) and self.rate == previous_rate:
                    return
                index, paused = self._seg_index, self._state == "paused"
                self._cancel_track()
            self._begin(replace(request, voice=voice or request.voice), index,
                        paused=paused, count_auto=False)

    def pause(self) -> None:
        with self._transition, self._lock:
            if self._state == "playing":
                self._pause.set()
                self._state = "paused"
                self.on_event("playback_pause", item_id=self._current and self._current.item_id)

    def resume(self) -> None:
        with self._transition, self._lock:
            if self._state == "paused":
                self._pause.clear()
                self._state = "playing"
                self.on_event("playback_resume", item_id=self._current and self._current.item_id)

    def stop(self) -> None:
        """停止播放并清空队列（用户明确停止）。"""
        with self._transition, self._lock:
            was_active = self._state in ("playing", "paused") or bool(self._queue)
            self._queue = []
            self._cancel_track()
            self._last_error = None
            if was_active:
                self.on_event("playback_stop",
                              item_id=self._current and self._current.item_id)

    def retry(self) -> bool:
        """播放失败后从当前段落重试，不清空用户正在听的条目。"""
        with self._transition:
            with self._lock:
                if self._state != "error" or self._current is None:
                    return False
                request, index = self._current, self._seg_index
                self._cancel_track()
            self._begin(request, index, paused=False, count_auto=False)
            return True

    def next_segment(self) -> None:
        with self._lock:
            self._seg_index += 1
            self._pause.clear()

    def prev_segment(self) -> None:
        with self._lock:
            self._seg_index = max(0, self._seg_index - 1)
            self._pause.clear()

    def set_rate(self, rate: float) -> None:
        if not 0.5 <= rate <= 2.0:
            raise PlayerError("语速范围 0.5～2.0")
        with self._lock:
            self.rate = rate

    def status(self) -> dict:
        with self._lock:
            return {
                "state": self._state,
                "preparing": self._preparing and self._state == "playing",
                "error": self._last_error if self._state == "error" else None,
                "item_id": self._current.item_id if self._current else None,
                "mode": self._current.mode if self._current else None,
                "voice": self._current.voice if self._current else None,
                "segment_index": self._seg_index,
                "paragraph": (self._current.segments[self._seg_index].get("para_index")
                              if self._current and self._state in ("playing", "paused")
                              and not self._preparing and self._seg_index < len(self._current.segments)
                              else None),
                "queue": [q.item_id for q in self._queue],
                "rate": self.rate,
            }

    def wait_idle(self, timeout: float = 30.0) -> bool:
        thread = self._thread
        if thread:
            thread.join(timeout=timeout)
        return not (thread and thread.is_alive())

    @contextmanager
    def stopped_and_drained(self, timeout: float = 5.0):
        """Stop the current track and block new tracks until cleanup completes."""
        with self._transition:
            self.stop()
            deadline = time.monotonic() + timeout
            message = "还有音频任务正在结束，记录尚未清除，请稍后重试"
            if not self.wait_idle(timeout=max(0.0, deadline - time.monotonic())):
                raise PlayerError(message)
            # Only the playback thread starts prefetch, so no new workers can appear now.
            for worker in self._prefetch_threads:
                worker.join(timeout=max(0.0, deadline - time.monotonic()))
                if worker.is_alive():
                    raise PlayerError(message)
            self._prefetch_threads.clear()
            with self._lock:
                self._current = None
                self._seg_index = 0
                self._auto_plays = 0
            yield

    # ---------------- 播放循环 ----------------

    def _describe_error(self, exc: Exception) -> dict:
        self._error_seq += 1
        if isinstance(exc, CacheFull):
            kind, message = "cache_full", "音频缓存空间不足，请清理缓存后重试"
        elif exc.__class__.__name__ == "PortAudioError":
            kind = "audio_output"
            message = "无法打开声音输出设备，请检查耳机或扬声器连接"
        else:
            kind, message = "playback", "播放失败，请重试"
        return {"id": self._error_seq, "kind": kind, "message": message,
                "technical": repr(exc)}

    def _run(self) -> None:
        while True:
            with self._lock:
                request = self._current
                stop = self._stop
            if request is None or stop.is_set():
                return
            try:
                self._play_request(request)
            except Exception as exc:  # noqa: BLE001 - 播放线程不崩溃应用
                with self._lock:
                    if not stop.is_set():
                        event = "playback_cache_full" if isinstance(exc, CacheFull) else "playback_error"
                        error = self._describe_error(exc)
                        self._cancel_track()
                        self._state = "error"
                        self._last_error = error
                        self.on_event(event, item_id=request.item_id, error=repr(exc),
                                      kind=error["kind"])
                return
            with self._lock:
                if stop.is_set():
                    return  # 用户停止或切换优先于自然结束
                while self._queue:
                    nxt = self._queue.pop(0)
                    age = time.time() - nxt.created_at
                    if nxt.auto and age > self.auto_stale_s:
                        self.on_event("auto_item_stale", item_id=nxt.item_id)
                        continue
                    self._current = nxt
                    self._seg_index = 0
                    if nxt.auto:
                        self._auto_plays += 1
                    self._state = "playing"
                    self._preparing = True
                    break
                else:
                    self._state = "idle"
                    self._preparing = False
                    self.on_event("playback_end", item_id=request.item_id)
                    return

    def _play_request(self, request: PlayRequest) -> None:
        segments = request.segments
        stop, pause = self._stop, self._pause
        first_frame_logged = False
        while not stop.is_set():
            while pause.is_set() and not stop.is_set():
                time.sleep(0.02)
            with self._lock:
                index = self._seg_index
                if stop.is_set() or index >= len(segments):
                    return
                self._preparing = True
            seg = segments[index]
            text = seg["tts_text"]
            key = segment_cache_key(text, request.voice, self.engine.model_version or "model")
            path = self.cache.get_or_create(
                key, lambda: self.engine.synthesize_bytes(
                    text, request.voice, should_cancel=stop.is_set))
            try:
                if stop.is_set():
                    return
                self._prefetch(segments, index + 1, request.voice, stop)
                self.on_event("segment_change", item_id=request.item_id,
                              segment_index=index, para_index=seg.get("para_index"))
                started = time.perf_counter()

                def on_start():
                    nonlocal first_frame_logged
                    with self._lock:
                        if stop.is_set():
                            return
                        self._preparing = False
                        if not first_frame_logged:
                            first_frame_logged = True
                            self.on_event("audio_first_frame", item_id=request.item_id,
                                          latency_s=time.perf_counter() - started)

                metrics = self.sink.play(path, self.rate, stop, pause,
                                         on_start=on_start)
            finally:
                self.cache.release(key)
                self.cache.touch(key)
            if metrics.get("output_retries"):
                self.on_event("audio_output_recovered", item_id=request.item_id,
                              retries=metrics["output_retries"])
            if metrics.get("stopped"):
                return
            with self._lock:
                if not stop.is_set() and self._seg_index == index:  # next/prev 可能已移动
                    self._seg_index = index + 1

    def _prefetch(self, segments, start: int, voice: str, stop: threading.Event) -> None:
        """提前准备有限的下一片段；预取计入缓存额度，受同一上限约束。"""
        end = min(len(segments), start + self.prefetch_segments)

        def worker():
            for i in range(start, end):
                if stop.is_set():
                    return
                text = segments[i]["tts_text"]
                key = segment_cache_key(text, voice, self.engine.model_version or "model")
                try:
                    if not self.cache.exists(key):
                        audio = self.engine.synthesize_bytes(text, voice, should_cancel=stop.is_set)
                        if stop.is_set():
                            return
                        self.cache.write(key, audio)
                    self.cache.touch(key)
                except CacheFull:
                    self.on_event("prefetch_cache_full")
                    return
                except Exception as exc:  # noqa: BLE001
                    if not stop.is_set():
                        self.on_event("prefetch_error", error=repr(exc))
                    return

        if end > start:
            thread = threading.Thread(target=worker, daemon=True)
            self._prefetch_threads = [t for t in self._prefetch_threads if t.is_alive()]
            self._prefetch_threads.append(thread)
            thread.start()

    def shutdown(self) -> None:
        self.stop()
        if self._thread:
            self._thread.join(timeout=5)
        # 等预取线程退出，避免它们在存储/缓存关闭后仍访问（会引发原生崩溃）
        for t in self._prefetch_threads:
            t.join(timeout=5)
        self._prefetch_threads.clear()
