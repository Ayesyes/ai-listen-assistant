"""应用配置：来源会话、声音、播放与缓存偏好。

配置以 JSON 保存在应用数据目录；不含正文与密钥（需求 9.1/9.3）。
密钥由凭据模块读取，不写入配置文件。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import paths

CONFIG_FILE_NAME = "config.json"
_PRIVACY_VERSION_KEY = "source_privacy_version"
_HISTORY_VERSION_KEY = "history_settings_version"
SOURCE_ENABLE_KEYS = frozenset(("enable_codex", "enable_dsh", "enable_grok"))
MAX_HISTORY_LOOKBACK_HOURS = 366 * 24
MAX_CONTENT_RETENTION_DAYS = 3650

DEFAULTS = {
    # 每个自动来源均需用户主动开启。
    "enable_codex": False,
    "enable_dsh": False,
    "enable_grok": False,
    "collector_poll_s": 1.5,
    "history_lookback_hours": 0.0,
    # Web 前端
    "web_port": 8765,
    # 播报（2026-11-19 用户要求：一切播放由前端手动触发，无自动播报）
    "do_not_disturb": False,
    "speed": 1.0,
    "default_voice": "Serena",
    # 摘要（手动触发）
    "summary_engine": "local",        # auto | dashscope | local
    "summary_model": "qwen-flash",
    "summary_timeout_s": 45,
    "highlights_cloud_enabled": False,  # 用户明确同意发送范围后才能启用
    "highlights_model": "qwen-flash",
    "highlights_provider": "dashscope",
    # 语音
    "tts_model_path": "",             # 空则使用默认已验证模型位置
    "prefetch_segments": 2,
    # 数据保留
    "content_retention_days": 7,
}

LEGACY_TTS_MODEL = paths.workspace_root() / "技术验证" / "tts" / ".models" / paths.TTS_MODEL_NAME


@dataclass
class AppConfig:
    values: dict = field(default_factory=lambda: dict(DEFAULTS))

    @property
    def path(self) -> Path:
        return paths.app_data_dir() / CONFIG_FILE_NAME

    @classmethod
    def load(cls) -> "AppConfig":
        cfg = cls()
        if (cfg.path.exists() or paths.store_db_path().exists()
                or (paths.app_data_dir() / "capture_inbox.sqlite").exists()):
            # The old retention field was inactive. Keep existing records unless
            # a user has saved the new policy, even if the old config is missing.
            cfg.values["content_retention_days"] = 0
        try:
            raw = json.loads(cfg.path.read_text("utf-8"))
        except (OSError, ValueError):
            return cfg
        if not isinstance(raw, dict):
            return cfg
        if _PRIVACY_VERSION_KEY not in raw and raw.keys() & DEFAULTS.keys():
            # 旧版在配置文件中省略的字段依原默认值解释。
            cfg.values.update({key: True for key in SOURCE_ENABLE_KEYS})
            cfg.values.update(history_lookback_hours=168.0, summary_engine="auto")
        for key, value in raw.items():
            if key in SOURCE_ENABLE_KEYS:
                cfg.values[key] = value is True
            elif key == "content_retention_days":
                if raw.get(_HISTORY_VERSION_KEY) == 1 and type(value) is int:
                    try:
                        cfg.set(key, value)
                    except ValueError:
                        pass  # Keep records when the saved limit is invalid.
            elif key in ("history_lookback_hours", "summary_engine"):
                try:
                    cfg.set(key, value)
                except ValueError:
                    cfg.values[key] = DEFAULTS[key]
            elif key in DEFAULTS:
                cfg.values[key] = value
        return cfg

    def save(self) -> None:
        paths.ensure_layout()
        payload = {**self.values, _PRIVACY_VERSION_KEY: 1, _HISTORY_VERSION_KEY: 1}
        temp_path = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                    prefix=".config-", delete=False) as fh:
                temp_path = Path(fh.name)
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            temp_path.replace(self.path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def get(self, key, default=None):
        return self.values.get(key, DEFAULTS.get(key, default))

    def set(self, key, value):
        if key not in DEFAULTS:
            raise KeyError(f"未知配置项: {key}")
        expected = type(DEFAULTS[key])
        if expected is bool and isinstance(value, str):
            value = value.lower() in ("1", "true", "yes", "on")
        elif expected is float and isinstance(value, str):
            value = float(value)
        elif expected is int and isinstance(value, str):
            value = int(value)
        if key == "history_lookback_hours":
            message = f"历史回填小时数须在 0 至 {MAX_HISTORY_LOOKBACK_HOURS} 之间"
            if type(value) not in (int, float):
                raise ValueError(message)
            try:
                value = float(value)
            except OverflowError as exc:
                raise ValueError(message) from exc
            if not 0 <= value <= MAX_HISTORY_LOOKBACK_HOURS:
                raise ValueError(message)
        if key == "summary_engine" and value not in ("auto", "dashscope", "local"):
            raise ValueError("未知的摘要引擎")
        if key == "content_retention_days":
            if type(value) is not int or not 0 <= value <= MAX_CONTENT_RETENTION_DAYS:
                raise ValueError(f"保留天数须为 0 至 {MAX_CONTENT_RETENTION_DAYS} 之间的整数")
        self.values[key] = value

    def tts_model_path(self) -> Path:
        if raw := self.get("tts_model_path"):
            return Path(raw).expanduser()
        installed = paths.installed_tts_model()
        if installed.is_dir() or not LEGACY_TTS_MODEL.is_dir():
            return installed
        return LEGACY_TTS_MODEL
