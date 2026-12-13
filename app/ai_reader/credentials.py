"""听重点凭据：服务商隔离，只写工作区外600权限文件，不进入配置返回或日志。"""
import json
import os
import tempfile
import threading
from .paths import app_data_dir
from .model_providers import provider_info

_LOCK = threading.RLock()


def key_path():
    return app_data_dir() / "credentials.json"


def _read():
    try:
        data = json.loads(key_path().read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def load_key(provider="dashscope"):
    info = provider_info(provider)
    for name in info["env_keys"]:
        key = os.environ.get(name, "").strip()
        if key:
            return key
    with _LOCK:
        key = _read().get(f"{provider}_api_key", "")
        return key.strip() if isinstance(key, str) else ""


def save_key(key, provider="dashscope"):
    provider_info(provider)
    if not isinstance(key, str) or len(key.strip()) < 12 or any(c.isspace() for c in key.strip()):
        raise ValueError("请输入有效的 API Key")
    target = key_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        data = _read()
        data[f"{provider}_api_key"] = key.strip()
        fd, temp = tempfile.mkstemp(prefix=".credentials-", dir=target.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(temp, target)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
