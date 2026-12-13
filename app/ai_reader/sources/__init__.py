from .base import SourceAdapter, SourceReply, SourceError
from .codex import CodexAdapter
from .dsh import DshAdapter
from .grok import GrokAdapter

ADAPTERS = {
    "codex": CodexAdapter,
    "dsh": DshAdapter,
    "grok": GrokAdapter,
}

__all__ = ["SourceAdapter", "SourceReply", "SourceError",
           "CodexAdapter", "DshAdapter", "GrokAdapter", "ADAPTERS"]
