"""阶段3测试：播放器状态机（单音轨、暂停/继续/停止、队列、预取、缓存联动）。"""
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from ai_reader.audiocache import AudioCache
from ai_reader.player import Player, PlayerError, PlayRequest, SoundDeviceSink, StubSink


def wav_bytes(duration_s: float = 0.05, rate: int = 24000) -> bytes:
    import struct
    import io
    buf = io.BytesIO()
    n = int(duration_s * rate)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(struct.pack("<" + "h" * n, *([0] * n)))
    return buf.getvalue()


class FakeEngine:
    model_version = "fake-model"

    def __init__(self):
        self.calls: list[str] = []
        self.delay_s = 0.0

    def synthesize_bytes(self, text, voice, should_cancel=None):
        self.calls.append(text)
        if self.delay_s:
            time.sleep(self.delay_s)
        return wav_bytes()


def seg(i, text=None):
    return {"index": i, "para_index": i + 1,
            "tts_text": text or f"片段{i}，用于测试。"}


class PlayerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache = AudioCache(Path(self._tmp.name) / "audio", cap_bytes=50_000_000)
        self.addCleanup(self.cache.close)
        self.engine = FakeEngine()
        self.events = []
        self.sink = StubSink()

    def player(self, **kw):
        kw.setdefault("on_event", lambda name, **d: self.events.append((name, d)))
        p = Player(self.engine, self.cache, sink=self.sink, **kw)
        self.addCleanup(p.shutdown)   # LIFO：先停线程再关缓存
        return p

    def req(self, item_id="item-1", n=3, auto=False, mode="full"):
        return PlayRequest(item_id=item_id, segments=[seg(i) for i in range(n)],
                           mode=mode, voice="Serena", auto=auto)

    def test_history_clear_waits_for_prefetch_and_can_retry(self):
        prefetched = threading.Event()
        finish_prefetch = threading.Event()
        self.sink.block_s = 5
        player = self.player(prefetch_segments=1)
        self.addCleanup(finish_prefetch.set)

        def synthesize(text, voice, should_cancel=None):
            if text == seg(1)["tts_text"]:
                prefetched.set()
                finish_prefetch.wait()
            return wav_bytes()

        with patch.object(self.engine, "synthesize_bytes", side_effect=synthesize):
            player.play(self.req(n=2))
            self.assertTrue(prefetched.wait(2))
            with self.assertRaisesRegex(PlayerError, "记录尚未清除"):
                with player.stopped_and_drained(timeout=0.1):
                    self.fail("预取线程仍在运行时不能清理")
            self.assertEqual(self.cache.stats().file_count, 1)

            finish_prefetch.set()
            with player.stopped_and_drained():
                self.assertIsNone(player.status()["item_id"])
                self.assertGreater(self.cache.clear_audio(), 0)
        self.assertEqual(self.cache.stats().file_count, 0)

    def test_plays_all_segments_in_order(self):
        p = self.player()
        p.play(self.req())
        self.assertTrue(p.wait_idle(10))
        self.assertEqual(len(self.sink.calls), 3)
        self.assertFalse(self.sink.overlap_detected, "不允许叠音")
        names = [e[0] for e in self.events]
        self.assertEqual(names.count("segment_change"), 3)
        self.assertIn("audio_first_frame", names)
        self.assertEqual(names[-1], "playback_end")
        self.assertEqual(p.status()["state"], "idle")

    def test_user_play_replaces_current_track(self):
        self.sink.block_s = 0.5
        p = self.player()
        p.play(self.req("old"))
        time.sleep(0.1)
        p.play(self.req("new", n=1))
        self.assertTrue(p.wait_idle(10))
        self.assertFalse(self.sink.overlap_detected)
        self.assertTrue(self.sink.calls[0]["stopped"], "旧音轨应被停止")
        self.assertEqual(p.status()["item_id"], "new")

    def test_pause_resume_and_stop(self):
        self.sink.block_s = 1.0
        p = self.player()
        p.play(self.req(n=1))
        time.sleep(0.05)
        p.pause()
        self.assertEqual(p.status()["state"], "paused")
        p.resume()
        self.assertEqual(p.status()["state"], "playing")
        t0 = time.perf_counter()
        p.stop()
        stopped_after = time.perf_counter() - t0
        self.assertTrue(p.wait_idle(5))
        self.assertEqual(p.status()["state"], "stopped")
        self.assertLess(stopped_after, 1.0, "停止应快速返回")
        self.assertTrue(any(e[0] == "playback_stop" for e in self.events))

    def test_stop_latency_within_block(self):
        self.sink.block_s = 2.0
        p = self.player()
        p.play(self.req(n=1))
        time.sleep(0.05)
        p.stop()
        self.assertTrue(p.wait_idle(5))
        self.assertTrue(self.sink.calls[0]["stopped"])

    def test_queue_single_track_and_auto_limits(self):
        self.sink.block_s = 0.3
        p = self.player(max_auto_plays=2)
        self.assertEqual(p.enqueue_auto(self.req("a1", n=1, auto=True)), "playing")
        self.assertEqual(p.enqueue_auto(self.req("a2", n=1, auto=True)), "queued")
        self.assertEqual(p.enqueue_auto(self.req("a3", n=1, auto=True)), "pending")
        self.assertEqual(p.enqueue_auto(self.req("a4", n=1, auto=True)), "pending")
        self.assertTrue(p.wait_idle(15))
        self.assertEqual(len(self.sink.calls), 2, "连续自动播报不超过上限")

    def test_stale_auto_item_not_played(self):
        self.sink.block_s = 0.2
        p = self.player(max_auto_plays=5, auto_stale_s=600)
        p.play(self.req("now", n=1))
        old = self.req("old", n=1, auto=True)
        old.created_at = time.time() - 700   # 等待超过 10 分钟
        p.enqueue_auto(old)
        self.assertTrue(p.wait_idle(10))
        self.assertTrue(any(e[0] == "auto_item_stale" for e in self.events))

    def test_prefetch_synthesizes_next_segments(self):
        self.sink.block_s = 0.4
        self.engine.delay_s = 0.05
        p = self.player(prefetch_segments=2)
        p.play(self.req(n=4))
        time.sleep(0.2)
        self.assertGreaterEqual(len(self.engine.calls), 2, "应提前合成后续片段")
        self.assertTrue(p.wait_idle(15))

    def test_cache_reuse_avoids_resynthesis(self):
        p = self.player()
        p.play(self.req("first", n=2))
        self.assertTrue(p.wait_idle(10))
        first_calls = len(self.engine.calls)
        self.sink.calls.clear()
        p.play(self.req("second", n=2))
        self.assertTrue(p.wait_idle(10))
        self.assertEqual(len(self.engine.calls), first_calls, "同文同音色命中缓存")
        self.assertEqual(len(self.sink.calls), 2)

    def test_cache_full_reported_not_crash(self):
        self.cache.cap_bytes = self.cache.usage_bytes() + 10  # 几乎没有余量
        p = self.player(prefetch_segments=0)
        p.play(self.req(n=1))
        self.assertTrue(p.wait_idle(10))
        self.assertTrue(any(e[0] == "playback_cache_full" for e in self.events))
        self.assertEqual(p.status()["state"], "error")
        self.assertEqual(p.status()["error"]["kind"], "cache_full")

    def test_segment_navigation(self):
        self.sink.block_s = 1.0
        p = self.player()
        p.play(self.req(n=3))
        time.sleep(0.05)
        p.pause()
        p.next_segment()
        self.assertEqual(p.status()["segment_index"], 1)
        p.prev_segment()
        self.assertEqual(p.status()["segment_index"], 0)
        p.stop()
        p.wait_idle(5)

    def test_preparing_tracks_first_frame_and_stop(self):
        started, proceed = threading.Event(), threading.Event()

        def synth(text, voice, should_cancel=None):
            started.set()
            if not proceed.wait(2):
                raise RuntimeError("test did not release synthesis")
            return wav_bytes()

        self.engine.synthesize_bytes = synth
        self.sink.block_s = 1
        p = self.player(prefetch_segments=0)
        self.addCleanup(proceed.set)
        p.play(self.req(n=1))
        self.assertTrue(started.wait(1))
        self.assertTrue(p.status()["preparing"])
        proceed.set()
        self.assertTrue(self.wait_for(lambda: self.sink.playing and not p.status()["preparing"]))
        p.stop()
        self.assertFalse(p.status()["preparing"])

    def test_switch_settings_restarts_same_segment_without_overlapping(self):
        self.sink.block_s = 0.3
        p = self.player(prefetch_segments=0)
        p.play(self.req(n=3))
        self.assertTrue(self.wait_for(lambda: p.status()["segment_index"] == 1
                                     and not p.status()["preparing"]))
        p.pause()
        p.apply_settings(voice="Uncle_Fu", rate=1.3)
        status = p.status()
        self.assertEqual((status["state"], status["voice"], status["rate"],
                          status["segment_index"], status["item_id"]),
                         ("paused", "Uncle_Fu", 1.3, 1, "item-1"))
        self.assertFalse(self.sink.playing)
        p.resume()
        self.assertTrue(p.wait_idle(5))
        self.assertFalse(self.sink.overlap_detected)
        self.assertEqual([d["segment_index"] for name, d in self.events
                          if name == "segment_change"], [0, 1, 1, 2])
        self.assertEqual([c["rate"] for c in self.sink.calls], [1.0, 1.0, 1.3, 1.3])

    def test_switch_voice_while_playing_resumes_without_manual_action(self):
        self.sink.block_s = 0.5
        p = self.player(prefetch_segments=0)
        p.play(self.req(n=1))
        self.assertTrue(self.wait_for(lambda: self.sink.playing and not p.status()["preparing"]))
        p.apply_settings(voice="Uncle_Fu")
        self.assertTrue(self.wait_for(lambda: self.sink.playing and not p.status()["preparing"]))
        self.assertEqual((p.status()["voice"], p.status()["segment_index"]), ("Uncle_Fu", 0))
        self.assertTrue(p.wait_idle(5))
        self.assertFalse(self.sink.overlap_detected)
        self.assertEqual([c["stopped"] for c in self.sink.calls], [True, False])

    @staticmethod
    def wait_for(predicate):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.005)
        return False

    def test_audio_error_is_visible_and_retry_keeps_segment(self):
        class PortAudioError(Exception):
            pass

        original = self.sink.play
        calls = {"count": 0}

        def fail_once(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise PortAudioError("device unavailable")
            return original(*args, **kwargs)

        self.sink.play = fail_once
        p = self.player(prefetch_segments=0)
        p.play(self.req(n=2))
        self.assertTrue(p.wait_idle(5))
        status = p.status()
        self.assertEqual(status["state"], "error")
        self.assertEqual(status["error"]["kind"], "audio_output")
        self.assertIn("声音输出设备", status["error"]["message"])
        self.assertEqual(status["segment_index"], 0)
        self.assertTrue(p.retry())
        self.assertTrue(p.wait_idle(5))
        self.assertEqual(p.status()["state"], "idle")
        self.assertIsNone(p.status()["error"])
        self.assertFalse(p.retry(), "没有失败任务时不能重复播放")

    def test_rate_validation(self):
        p = self.player()
        p.set_rate(1.2)
        self.assertEqual(p.status()["rate"], 1.2)
        with self.assertRaises(Exception):
            p.set_rate(3.0)


class SoundDeviceRecoveryTest(unittest.TestCase):
    class PortAudioError(Exception):
        pass

    class Stream:
        def __init__(self, fail_write=False):
            self.fail_write = fail_write
            self.frames = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def write(self, audio):
            if self.fail_write:
                raise SoundDeviceRecoveryTest.PortAudioError("write failed")
            self.frames += len(audio)

    def _wav(self, root: Path) -> Path:
        path = root / "sample.wav"
        path.write_bytes(wav_bytes(0.1))
        return path

    def test_pause_resumes_from_next_audio_frame_without_reopening(self):
        import struct

        pause = threading.Event()
        opened, starts, written = [], [], []
        samples = list(range(1, 13))

        class RecordingStream(self.Stream):
            def write(self, audio):
                written.extend(round(float(value) * 32768) for value in audio[:, 0])
                if len(written) == 4:
                    pause.set()

        def open_stream(rate, device):
            opened.append((rate, device))
            return RecordingStream()

        def resume_from_pause(delay):
            self.assertEqual(written, samples[:4])
            pause.clear()

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'sequence.wav'
            with wave.open(str(path), 'wb') as wav:
                wav.setparams((1, 2, 24000, 0, 'NONE', 'not compressed'))
                wav.writeframes(struct.pack('<12h', *samples))
            sink = SoundDeviceSink(block_frames=4, stream_factory=open_stream,
                                   device_provider=lambda: 2)
            with patch('ai_reader.player.time.sleep', side_effect=resume_from_pause) as wait:
                metrics = sink.play(path, 1.0, threading.Event(), pause,
                                    on_start=lambda: starts.append(True))

        wait.assert_called_once_with(0.02)
        self.assertEqual(opened, [(24000, 2)])
        self.assertEqual(starts, [True])
        self.assertEqual(written, samples)
        self.assertEqual(metrics['frames_played'], len(samples))

    def test_requeries_device_and_resets_after_open_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            devices = iter([2, 4])
            resets, opened = [], []

            def factory(sample_rate, device):
                opened.append(device)
                if len(opened) == 1:
                    raise SoundDeviceRecoveryTest.PortAudioError("open failed")
                return self.Stream()

            sink = SoundDeviceSink(stream_factory=factory,
                                   device_provider=lambda: next(devices),
                                   reset_output=lambda: resets.append(True))
            metrics = sink.play(self._wav(Path(tmp)), 1.0, threading.Event(),
                                threading.Event())
            self.assertEqual(opened, [2, 4], "重试必须重新查询当前默认输出")
            self.assertEqual(len(resets), 1)
            self.assertEqual(metrics["output_retries"], 1)
            self.assertEqual(metrics["frames_played"], 2400)

    def test_write_failure_retries_same_audio_without_skipping(self):
        with tempfile.TemporaryDirectory() as tmp:
            streams = []

            def factory(sample_rate, device):
                stream = self.Stream(fail_write=not streams)
                streams.append(stream)
                return stream

            sink = SoundDeviceSink(block_frames=1024, stream_factory=factory,
                                   device_provider=lambda: 2,
                                   reset_output=lambda: None)
            metrics = sink.play(self._wav(Path(tmp)), 1.0, threading.Event(),
                                threading.Event())
            self.assertEqual(metrics["output_retries"], 1)
            self.assertEqual(streams[1].frames, 2400, "失败块必须重发，不能跳读")


if __name__ == "__main__":
    unittest.main()
