"""明确服务商和固定HTTPS端点，避免把一种服务的凭据发到另一家。"""
import json
import os
import re
from urllib import request

PROVIDERS = {
    "dashscope": {"label": "阿里云 DashScope", "default_model": "qwen-flash",
                  "endpoint": "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
                  "env_keys": ["DASHSCOPE_API_KEY"]},
    "glm": {"label": "智谱 GLM（标准 API）", "default_model": "glm-4.5-flash",
            "endpoint": "https://open.bigmodel.cn/api/paas/v4/chat/completions",
            "env_keys": ["ZHIPUAI_API_KEY", "ZAI_API_KEY"]},
    "deepseek": {"label": "DeepSeek（标准 API · 按量付费）", "default_model": "deepseek-flash",
                 "endpoint": "https://api.deepseek.com/chat/completions",
                 "env_keys": ["DEEPSEEK_API_KEY"]},
}


def provider_info(name):
    if not isinstance(name, str) or name not in PROVIDERS:
        raise ValueError("请选择已支持的模型服务商")
    return PROVIDERS[name]


def validate_model(model):
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}", model):
        raise ValueError("请填写有效的模型名称")
    return model


class StandardOpenAIBackend:
    """官方 OpenAI Chat Completions 兼容端点；仅允许 PROVIDERS 中核实的固定地址。"""
    provider = None

    def __init__(self, model, api_key):
        self.model = validate_model(model)
        mode_suffix = "-nonthinking-t0" if self.provider == "deepseek" else ""
        self.name = f"{self.provider}/{model}{mode_suffix}"
        self.api_key = api_key

    def complete(self, messages):
        if not self.api_key:
            raise RuntimeError("模型凭据未配置")
        payload = {"model": self.model, "messages": messages,
                   "response_format": {"type": "json_object"}, "temperature": 0.2}
        if self.provider == "deepseek":
            # 官方文档支持 enabled/disabled；短听稿走非思考，减少堆叠与等待。
            payload["thinking"] = {"type": "disabled"}
            payload["temperature"] = 0.0
        # 思考参数依模型版本而异；不对所有 GLM 强传 disabled。
        req = request.Request(PROVIDERS[self.provider]["endpoint"],
            data=json.dumps(payload, ensure_ascii=False).encode(),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            method="POST")
        try:
            with request.urlopen(req, timeout=90.0) as response:
                return json.load(response)["choices"][0]["message"]["content"]
        except Exception:
            if os.environ.get("AI_READER_DEBUG_NETWORK") == "1":
                import traceback
                traceback.print_exc()  # 仅异常栈，不打印请求头、正文或凭据
            raise


class GLMBackend(StandardOpenAIBackend):
    provider = "glm"


class DeepSeekBackend(StandardOpenAIBackend):
    provider = "deepseek"
