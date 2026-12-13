"""多来源适配层：把不同 Agent 的本地会话数据统一成“已完成回复”事件。

适配器只读取本地数据，不改变原 Agent 的行为。各适配器负责：
- 发现会话文件（discover）；
- 首次见到的历史内容只登记不触发（seed suppress）；
- 只上报“回复完成”的新事件，并区分中断/失败（不上报为正常回复）。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class SourceReply:
    source_id: str          # codex | dsh | grok
    source_name: str        # 展示名
    conversation_id: str    # 会话/线程标识
    turn_id: str            # 回合标识（会话内唯一）
    text: str
    completed_at: float | None = None   # epoch 秒；来源未提供时用发现时间
    observed_at: float = field(default_factory=lambda: 0.0)
    user_question: str | None = None   # 仅在来源能可靠归属同会话同回合时提供

    @property
    def inbox_key(self) -> str:
        return f"{self.source_id}/{self.conversation_id}"


class SourceError(RuntimeError):
    """不可恢复的解析/校验错误（fail closed，不上报该事件）。"""


class AdapterStatus(dict):
    pass


class SourceAdapter:
    """适配器基类。实现 poll() 返回自上次以来的新完成回复。"""

    id: str = "base"
    name: str = "未命名来源"

    def scan(self) -> dict:
        """发现会话并登记历史（不触发）；返回统计。"""
        raise NotImplementedError

    def poll(self) -> list[SourceReply]:
        raise NotImplementedError

    def status(self) -> dict:
        return {"id": self.id, "name": self.name}
