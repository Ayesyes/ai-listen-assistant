"""阶段3集成测试：真实 Qwen 模型合成、真实声卡播放与停止。

默认跳过；设置 AI_READER_SLOW=1 后运行（会实际发出声音，约 1～2 分钟）。
度量写入 app/integration_results.json，供开发记录引用。
"""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from ai_reader.audiocache import AudioCache
from ai_reader.config import AppConfig
from ai_reader.player import Player, PlayRequest, SoundDeviceSink
from ai_reader.tts import QwenTTSEngine, VoiceRegistry, segment_cache_key

RESULT_FILE = Path(__file__).resolve().parents[1] / "integration_results.json"

RUN = os.environ.get("AI_READER_SLOW") == "1"
DEFAULT_TTS_MODEL = AppConfig().tts_model_path()
MODEL_OK = DEFAULT_TTS_MODEL.exists()

TEXT = "这是一段用于验证本地语音合成与播放停止的测试文本。"


@unittest.skipUnless(RUN and MODEL_OK, "需要 AI_READER_SLOW=1 且本机已下载模型")
class TTSIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.metrics = {"tested_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                       "model_path": str(DEFAULT_TTS_MODEL)}
        cls.tmp = tempfile.TemporaryDirectory()
        cls.registry = VoiceRegistry(Path(cls.tmp.name) / "voices.json")
        cls.engine = QwenTTSEngine(DEFAULT_TTS_MODEL, voices=cls.registry)
        cls.metrics["model_load_s"] = cls.engine.load()
        cls.cache = AudioCache(Path(cls.tmp.name) / "audio", cap_bytes=500_000_000)

    @classmethod
    def tearDownClass(cls):
        cls.engine.unload()
        cls.cache.close()
        cls.tmp.cleanup()
        RESULT_FILE.write_text(json.dumps(cls.metrics, ensure_ascii=False, indent=2),
                               "utf-8")

    def test_a_synthesize_two_voices(self):
        for voice in ("Uncle_Fu", "Serena"):
            out = Path(self.tmp.name) / f"{voice}.wav"
            m = self.engine.synthesize(TEXT, voice, out)
            self.assertTrue(out.exists())
            self.assertGreater(m["audio_duration_s"], 1.0)
            self.metrics[f"synth_{voice}"] = m

    def test_b_cache_key_distinguishes_voice_and_text(self):
        k1 = segment_cache_key(TEXT, "Serena", "v")
        k2 = segment_cache_key(TEXT, "Uncle_Fu", "v")
        k3 = segment_cache_key(TEXT + "改", "Serena", "v")
        self.assertEqual(len({k1, k2, k3}), 3)

    def test_c_third_voice_config_only(self):
        """F11：新增第三个同引擎音色只需包配置，无须改主应用。"""
        self.registry.add("TestVoice3", source="unit-test")
        self.assertIn("TestVoice3", self.registry.names())
        self.registry.remove("TestVoice3")

    def test_d_play_and_stop_latency(self):
        events = []
        player = Player(self.engine, self.cache, sink=SoundDeviceSink(),
                        on_event=lambda n, **d: events.append(n))
        segs = [{"index": 0, "para_index": 1, "tts_text": TEXT}]
        player.play(PlayRequest(item_id="it-1", segments=segs, mode="full",
                                voice="Serena"))
        time.sleep(2.0)          # 让声音先播出
        t0 = time.perf_counter()
        player.stop()
        player.wait_idle(10)
        stop_latency = time.perf_counter() - t0
        self.assertLess(stop_latency, 1.0)
        self.assertIn("audio_first_frame", events)
        self.assertIn("playback_stop", events)
        self.metrics["stop_latency_s"] = stop_latency
        self.metrics["events"] = events


    def test_e_concurrent_synthesize_is_serialized(self):
        """回归：mlx/Metal 不支持并发 generate；多线程合成必须串行且无错误。"""
        import threading

        errors = []
        results = []

        def worker(i):
            try:
                out = Path(self.tmp.name) / f"conc{i}.wav"
                m = self.engine.synthesize(f"并发合成测试文本{i}。", "Serena", out)
                results.append(m)
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        self.assertEqual(errors, [], f"并发合成不得报错: {errors}")
        self.assertEqual(len(results), 3)
        self.metrics["concurrent_synthesize"] = "3 threads OK"

    def test_f_cancel_mid_synthesize(self):
        """停止/切换时可取消进行中的合成；取消后引擎仍可用。"""
        from ai_reader.tts import TTSError

        with self.assertRaises(TTSError):
            self.engine.synthesize("这是一段比较长的取消测试文本。" * 8, "Serena",
                                   Path(self.tmp.name) / "cancel.wav",
                                   should_cancel=lambda: True)
        out = Path(self.tmp.name) / "after_cancel.wav"
        m = self.engine.synthesize("取消后的恢复测试。", "Serena", out)
        self.assertGreater(m["audio_duration_s"], 0.5)


if __name__ == "__main__":
    unittest.main()
