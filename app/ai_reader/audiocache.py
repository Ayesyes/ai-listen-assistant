"""音频缓存：5GB 额度、24 小时过期、占用保护与自动清理（需求 9.1.1；验收 F01～F09）。

要点：
- 额度口径 5,000,000,000 字节；完成音频、临时分片（.part）与索引按文件长度计入同一额度；
- 写入前检查并预留本次空间，先清理过期与失败遗留，再按最近使用从最久未用的空闲音频清理；
- 不删除正在播放/写入/预取的受保护片段；腾不出空间时抛 CacheFull，由上层停止新合成；
- 音频从创建起 24 小时过期，读取不延长时限（只更新 LRU 顺序）；
- 只管理本缓存目录内的文件；不递归删除上层、不删除符号链接指向的外部文件。
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

CAP_BYTES_DEFAULT = 5_000_000_000
TTL_SECONDS_DEFAULT = 24 * 3600

INDEX_SCHEMA = """
CREATE TABLE IF NOT EXISTS cache_index (
    key TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    last_used_at REAL NOT NULL,
    state TEXT NOT NULL
);
"""


class CacheError(RuntimeError):
    pass


class CacheFull(CacheError):
    """清理后仍放不下；上层应停止新的合成与预取。"""


@dataclass
class CacheStats:
    usage_bytes: int
    cap_bytes: int
    file_count: int
    part_count: int
    protected_count: int

    @property
    def headroom_bytes(self) -> int:
        return max(0, self.cap_bytes - self.usage_bytes)


class AudioCache:
    def __init__(self, root: Path, cap_bytes: int = CAP_BYTES_DEFAULT,
                 ttl_seconds: int = TTL_SECONDS_DEFAULT, now=None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.cap_bytes = cap_bytes
        self.ttl_seconds = ttl_seconds
        self._now = now or time.time
        self._lock = threading.RLock()
        self._closed = False
        self._refs: dict[str, int] = {}
        # 播放线程会访问索引；线程安全由本类的 RLock 保证
        self._index = sqlite3.connect(self.root / "cache_index.sqlite",
                                      check_same_thread=False)
        self._index.execute(INDEX_SCHEMA)
        self._index.commit()

    # ---------------- 基础 ----------------

    def _path(self, key: str, part: bool = False) -> Path:
        if not key.replace("-", "").isalnum():
            raise CacheError(f"非法缓存键: {key!r}")
        return self.root / f"{key}{'.part' if part else '.wav'}"

    def usage_bytes(self) -> int:
        """目录实际占用：所有普通文件（含索引与 .part），不含符号链接与子目录。"""
        total = 0
        with os.scandir(self.root) as it:
            for entry in it:
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
                total += entry.stat(follow_symlinks=False).st_size
        return total

    def stats(self) -> CacheStats:
        files = parts = 0
        with os.scandir(self.root) as it:
            for entry in it:
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
                if entry.name.endswith(".part"):
                    parts += 1
                elif entry.name.endswith(".wav"):
                    files += 1
        return CacheStats(self.usage_bytes(), self.cap_bytes, files, parts,
                          sum(self._refs.values()))

    # ---------------- 保护（占用） ----------------

    def acquire(self, key: str) -> None:
        with self._lock:
            self._refs[key] = self._refs.get(key, 0) + 1

    def release(self, key: str) -> None:
        with self._lock:
            left = self._refs.get(key, 0) - 1
            if left > 0:
                self._refs[key] = left
            else:
                self._refs.pop(key, None)

    def protected_keys(self) -> set:
        with self._lock:
            return {k for k, v in self._refs.items() if v > 0}

    # ---------------- 索引 ----------------

    def _touch(self, key: str, state: str | None = None) -> None:
        if self._closed:
            return
        now = self._now()
        with self._lock, self._index:
            row = self._index.execute(
                "SELECT created_at FROM cache_index WHERE key=?", (key,)).fetchone()
            created = row[0] if row else now
            self._index.execute(
                "INSERT OR REPLACE INTO cache_index VALUES (?,?,?,?)",
                (key, created, now, state or ("final" if not key.endswith(".part") else "part")))

    def _drop_index(self, key: str) -> None:
        if self._closed:
            return
        with self._lock, self._index:
            self._index.execute("DELETE FROM cache_index WHERE key=?", (key,))

    def _entry_times(self) -> dict:
        if self._closed:
            return {}
        rows = self._index.execute(
            "SELECT key, created_at, last_used_at FROM cache_index").fetchall()
        return {k: (c, u) for k, c, u in rows}

    # ---------------- 清理 ----------------

    def purge_expired(self) -> int:
        """清除过期空闲音频（24 小时，从创建起算，读取不续期）。"""
        removed = 0
        now = self._now()
        with self._lock:
            for key, (created, _used) in self._entry_times().items():
                if now - created >= self.ttl_seconds and key not in self._refs:
                    removed += self._remove_files(key)
        return removed

    def cleanup_idle_lru(self, need_bytes: int) -> int:
        """按最近使用从最久未用的空闲音频开始清理，直到腾出 need_bytes。"""
        removed = 0
        with self._lock:
            usage = self.usage_bytes()
            if usage + need_bytes <= self.cap_bytes:
                return 0
            candidates = sorted(
                ((used, key) for key, (_c, used) in self._entry_times().items()
                 if key not in self._refs),
            )
            for _used, key in candidates:
                if usage + need_bytes <= self.cap_bytes:
                    break
                freed = self._remove_files(key)
                usage -= freed
                removed += freed
        return removed

    def _remove_files(self, key: str) -> int:
        """删除一个键的音频文件并更新索引；返回释放字节。不触碰符号链接。"""
        freed = 0
        for suffix in (".wav", ".part"):
            path = self.root / f"{key}{suffix}"
            if path.is_symlink():
                continue
            try:
                size = path.stat().st_size
                path.unlink()
                freed += size
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise CacheError(f"删除失败 {path}: {exc}") from exc
        self._drop_index(key)
        return freed

    def _purge_unprotected_parts(self) -> int:
        """清除失败/取消任务遗留的临时分片（受保护的写入中分片除外）。"""
        removed = 0
        with self._lock:
            with os.scandir(self.root) as it:
                for entry in it:
                    if not entry.name.endswith(".part") or entry.is_symlink():
                        continue
                    key = entry.name[: -len(".part")]
                    if key in self._refs:
                        continue
                    try:
                        size = Path(entry.path).stat().st_size
                        Path(entry.path).unlink()
                        removed += size
                        self._drop_index(key)
                    except OSError:
                        pass
        return removed

    def _ensure_room(self, incoming: int) -> None:
        usage = self.usage_bytes()
        if usage + incoming <= self.cap_bytes:
            return
        self.purge_expired()
        self._purge_unprotected_parts()
        self.cleanup_idle_lru(incoming)
        if self.usage_bytes() + incoming > self.cap_bytes:
            raise CacheFull(
                f"音频缓存空间不足：需要 {incoming} 字节，"
                f"已用 {self.usage_bytes()}/{self.cap_bytes}，可清理内容不足")

    # ---------------- 写入 ----------------

    def write(self, key: str, data: bytes) -> Path:
        """预留空间后写入临时分片并转正；转正不重复计数。"""
        with self._lock:
            self._ensure_room(len(data))
            part = self._path(key, part=True)
            try:
                part.write_bytes(data)
                final = self._path(key)
                os.replace(part, final)  # 同一文件，不双算
            except OSError as exc:
                part.unlink(missing_ok=True)
                raise CacheError(f"写入缓存失败: {exc}") from exc
            self._touch(key, "final")
            return final

    def get_or_create(self, key: str, factory) -> Path:
        """命中直接返回；未命中调用 factory() -> bytes 生成后写入。自动加保护。"""
        with self._lock:
            path = self._path(key)
            if path.exists() and not path.is_symlink():
                self._touch(key, "final")
                self.acquire(key)
                return path
        data = factory()  # 生成在锁外，避免长时间持锁
        with self._lock:
            path = self._path(key)
            if path.exists() and not path.is_symlink():
                self._touch(key, "final")
            else:
                self.write(key, data)
            self.acquire(key)
            return path

    def exists(self, key: str) -> bool:
        p = self._path(key)
        return p.exists() and not p.is_symlink()

    def path_for(self, key: str) -> Path:
        return self._path(key)

    def touch(self, key: str) -> None:
        """读取时更新最近使用时间（LRU），不延长 24 小时时限。"""
        self._touch(key)

    # ---------------- 主动清理（F05/F07） ----------------

    def startup_cleanup(self) -> dict:
        """异常残留清理：过期内容、失败遗留分片，校准索引。"""
        with self._lock:
            removed = self.purge_expired()
            stale_parts = 0
            with os.scandir(self.root) as it:
                for entry in it:
                    if entry.name.endswith(".part") and not entry.is_symlink():
                        entry_path = Path(entry.path)
                        try:
                            size = entry_path.stat().st_size
                            entry_path.unlink()
                            stale_parts += 1
                            removed += size
                        except OSError:
                            pass
            # 校准：索引中已不存在的键
            for key in list(self._entry_times()):
                if not self.exists(key):
                    self._drop_index(key)
            return {"freed_bytes": removed, "stale_parts": stale_parts}

    def clear_audio(self) -> int:
        """清除音频缓存（F07）：删除本目录内音频与索引，不动外部文件与模型。"""
        with self._lock:
            freed = 0
            with os.scandir(self.root) as it:
                for entry in it:
                    if entry.is_symlink():
                        continue  # 不删除链接目标
                    name = entry.name
                    if name.endswith(".wav") or name.endswith(".part"):
                        try:
                            size = entry.stat(follow_symlinks=False).st_size
                            Path(entry.path).unlink()
                            freed += size
                        except OSError as exc:
                            raise CacheError(f"清除失败 {entry.path}: {exc}") from exc
            with self._index:
                self._index.execute("DELETE FROM cache_index")
            return freed

    def close(self):
        with self._lock:
            self._closed = True
            self._index.close()
