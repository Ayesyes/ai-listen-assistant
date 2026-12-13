"""运行数据目录解析与源码工作区分离保护（需求 9.1.2）。

规则：
- 音频缓存位于系统用户缓存目录的专属子目录；
- 原文、摘要、进度、设置位于用户应用数据目录；
- 解析后的运行路径不得位于源码工作区内；不可写时报错，不静默回退到源码目录。
"""
from __future__ import annotations

import os
from pathlib import Path

APP_ID = "ai-listen-assistant"
TTS_MODEL_NAME = "qwen3-tts-0.6b-customvoice-8bit"

ENV_CACHE_DIR = "AI_READER_CACHE_DIR"
ENV_DATA_DIR = "AI_READER_DATA_DIR"


class StorageError(RuntimeError):
    """目录不可用或违反工作区分离规则。"""


def workspace_root() -> Path:
    """源码工作区根目录（app/ai_reader/paths.py 的上两级）。"""
    return Path(__file__).resolve().parents[2]


def _user_cache_base() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / "Library" / "Caches")


def _user_data_base() -> Path:
    return Path.home() / "Library" / "Application Support"


def audio_dir() -> Path:
    override = os.environ.get(ENV_CACHE_DIR)
    base = Path(override) if override else _user_cache_base() / APP_ID
    return base / "audio"


def app_data_dir() -> Path:
    override = os.environ.get(ENV_DATA_DIR)
    return Path(override) if override else _user_data_base() / APP_ID


def models_dir() -> Path:
    return app_data_dir() / "models"


def runtime_dir() -> Path:
    return app_data_dir() / "runtime"


def installed_tts_model() -> Path:
    return models_dir() / TTS_MODEL_NAME


def store_db_path() -> Path:
    return app_data_dir() / "store.sqlite"


def cache_index_path() -> Path:
    return audio_dir() / "cache_index.sqlite"


def is_inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def assert_outside_workspace(path: Path) -> Path:
    if is_inside(path, workspace_root()):
        raise StorageError(
            f"运行数据路径不得位于源码工作区内: {path} (workspace={workspace_root()})"
        )
    return path


def ensure_dir(path: Path) -> Path:
    """创建目录并确认可写；失败抛 StorageError，不回退到其他位置。"""
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StorageError(f"无法创建目录 {path}: {exc}") from exc
    if not os.access(path, os.W_OK):
        raise StorageError(f"目录不可写: {path}")
    return path


def ensure_layout() -> dict:
    """解析并创建全部运行目录，返回实际路径；均执行工作区分离检查。"""
    dirs = {
        "audio": audio_dir(),
        "data": app_data_dir(),
        "models": models_dir(),
    }
    for name, path in dirs.items():
        assert_outside_workspace(path)
        ensure_dir(path)
    return dirs
