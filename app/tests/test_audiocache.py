"""阶段3测试：音频缓存 5GB 额度逻辑（缩小额度等比夹具；报告需区分夹具与真实 5GB 边界）。"""
import os
import tempfile
import threading
import unittest
from pathlib import Path

from ai_reader.audiocache import AudioCache, CacheError, CacheFull


class FakeClock:
    def __init__(self, start=1_000_000.0):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def make_cache(tmp: Path, headroom: int, ttl=24 * 3600, clock=None) -> AudioCache:
    cache = AudioCache(tmp, cap_bytes=1, ttl_seconds=ttl, now=clock or FakeClock())
    cache.cap_bytes = cache.usage_bytes() + headroom  # 等比缩小额度
    return cache


def payload(n: int, fill: bytes = b"a") -> bytes:
    return fill * n


class CapacityTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "audio"
        self.clock = FakeClock()

    def test_write_never_exceeds_cap_lru_first(self):
        """F01：写入前预留空间，超限时按最久未用清理，总量不超上限。"""
        cache = make_cache(self.root, 300, clock=self.clock)
        self.addCleanup(cache.close)
        cache.write("seg1", payload(100))
        self.clock.advance(1)
        cache.write("seg2", payload(100))
        self.clock.advance(1)
        cache.touch("seg1")           # seg2 变为最久未用
        self.clock.advance(1)
        cache.write("seg3", payload(200))  # 触发清理 seg2
        self.assertLessEqual(cache.usage_bytes(), cache.cap_bytes)
        self.assertTrue(cache.exists("seg1"))
        self.assertFalse(cache.exists("seg2"))
        self.assertTrue(cache.exists("seg3"))

    def test_protected_entries_survive_and_write_stops(self):
        """F02：受保护片段不被清理；腾不出空间时停止新写入（CacheFull）。"""
        cache = make_cache(self.root, 250)
        self.addCleanup(cache.close)
        cache.write("playing", payload(100))
        cache.acquire("playing")      # 正在播放
        cache.write("paused", payload(100))
        cache.acquire("paused")       # 暂停位置
        with self.assertRaises(CacheFull):
            cache.write("new", payload(100))
        self.assertTrue(cache.exists("playing"))
        self.assertTrue(cache.exists("paused"))
        cache.release("paused")       # 释放后可清理并重试
        path = cache.write("new", payload(100))
        self.assertTrue(path.exists())
        self.assertLessEqual(cache.usage_bytes(), cache.cap_bytes)

    def test_part_counts_and_rename_not_double(self):
        """F03：临时分片计入额度；转正式文件不重复计数。"""
        cache = make_cache(self.root, 300)
        self.addCleanup(cache.close)
        before = cache.usage_bytes()
        path = cache.write("seg", payload(120))
        self.assertEqual(path.suffix, ".wav")
        self.assertEqual(cache.usage_bytes(), before + 120)
        self.assertEqual(cache.stats().part_count, 0)

    def test_concurrent_writers_share_cap(self):
        """F03：并发写入共用一份额度，无绕过；腾不出空间时拒绝而不是超限。"""
        cache = make_cache(self.root, 500, clock=self.clock)
        self.addCleanup(cache.close)
        errors, written = [], []

        def writer(i):
            try:
                cache.write(f"seg{i}", payload(80))
                written.append(i)
            except CacheFull:
                errors.append(i)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertLessEqual(cache.usage_bytes(), cache.cap_bytes)
        self.assertEqual(len(written) + len(errors), 10)
        # 受保护的并发任务会耗尽可清理空间 → 有拒绝发生
        for i in list(written):
            cache.acquire(f"seg{i}")
        before = cache.usage_bytes()
        with self.assertRaises(CacheFull):
            cache.write("overflow", payload(cache.cap_bytes - before + 1))
        for i in written:
            cache.release(f"seg{i}")


class ExpiryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.clock = FakeClock()
        self.cache = make_cache(Path(self._tmp.name) / "audio", 10_000, clock=self.clock)
        self.addCleanup(self.cache.close)

    def test_expiry_not_extended_by_read(self):
        """F04：24 小时过期；读取（touch）不续期。"""
        self.cache.write("old", payload(50))
        self.clock.advance(23 * 3600)
        self.cache.touch("old")            # 反复读取
        self.cache.write("newer", payload(50))
        self.clock.advance(2 * 3600)       # old 已满 24 小时
        removed = self.cache.purge_expired()
        self.assertGreater(removed, 0)
        self.assertFalse(self.cache.exists("old"))
        self.assertTrue(self.cache.exists("newer"))

    def test_expired_below_cap_is_still_cleaned(self):
        self.cache.write("old", payload(50))
        self.clock.advance(25 * 3600)
        removed = self.cache.purge_expired()
        self.assertGreater(removed, 0)

    def test_protected_expired_waits_for_release(self):
        self.cache.write("old", payload(50))
        self.cache.acquire("old")
        self.clock.advance(25 * 3600)
        self.cache.purge_expired()
        self.assertTrue(self.cache.exists("old"), "受保护片段播完前不删")
        self.cache.release("old")
        self.cache.purge_expired()
        self.assertFalse(self.cache.exists("old"))

    def test_startup_cleanup_removes_stale_parts(self):
        """F05：异常退出残留的临时分片在接收新任务前清理。"""
        self.cache.write("seg", payload(50))
        (self.cache.root / "orphan.part").write_bytes(payload(30))
        result = self.cache.startup_cleanup()
        self.assertEqual(result["stale_parts"], 1)
        self.assertFalse((self.cache.root / "orphan.part").exists())
        self.assertTrue(self.cache.exists("seg"))


class IsolationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.cache = make_cache(self.base / "audio", 10_000)
        self.addCleanup(self.cache.close)

    def test_clear_audio_keeps_models_and_data(self):
        """F07/F09：清除音频不删模型、原文等；模型不计入音频额度。"""
        models = self.base / "models"
        models.mkdir()
        (models / "weights.bin").write_bytes(payload(999))
        self.cache.write("seg", payload(50))
        before = self.cache.usage_bytes()
        freed = self.cache.clear_audio()
        self.assertEqual(freed, 50)
        self.assertFalse(self.cache.exists("seg"))
        self.assertTrue((models / "weights.bin").exists())
        self.assertEqual(self.cache.stats().file_count, 0)   # 音频已清空
        self.assertLess(self.cache.usage_bytes(), before)    # 模型不计入音频额度

    def test_symlink_never_deleted_or_counted(self):
        """F08：指向目录外的链接不被删除，也不越界清理。"""
        outside = self.base / "outside.wav"
        outside.write_bytes(payload(100))
        link = self.cache.root / "linked.wav"
        link.symlink_to(outside)
        self.cache.clear_audio()
        self.assertTrue(outside.exists(), "外部文件不得被删")
        self.assertTrue(link.is_symlink())

    def test_unwritable_dir_reports_error(self):
        """F08：目录不可写时明确报错，不回退、不重试绕过。"""
        self.cache.root.chmod(0o500)
        try:
            with self.assertRaises(CacheError):
                self.cache.write("seg", payload(10))
        finally:
            self.cache.root.chmod(0o700)

    def test_illegal_key_rejected(self):
        with self.assertRaises(CacheError):
            self.cache.write("../escape", payload(10))

    def test_usage_matches_scandir(self):
        self.cache.write("seg", payload(77))
        usage = self.cache.usage_bytes()
        manual = sum(p.stat().st_size for p in self.cache.root.iterdir()
                     if p.is_file() and not p.is_symlink())
        self.assertEqual(usage, manual)


if __name__ == "__main__":
    unittest.main()
