"""测试辅助：合成 Codex rollout JSONL 夹具（与实测会话格式一致）。"""
from __future__ import annotations

import json
from pathlib import Path


def meta_row(session_id: str) -> dict:
    return {"timestamp": "2026-11-18T00:00:00.000Z", "ordinal": 0,
            "type": "session_meta",
            "payload": {"id": session_id, "session_id": session_id}}


def task_started(turn_id: str) -> dict:
    return {"timestamp": "2026-11-18T00:00:01.000Z", "type": "event_msg",
            "payload": {"type": "task_started", "turn_id": turn_id,
                        "turn_attribution": {"turn_id": turn_id}}}


def assistant_final(turn_id: str, text: str) -> dict:
    return {"timestamp": "2026-11-18T00:00:02.000Z", "type": "response_item",
            "payload": {"type": "message", "status": "completed", "role": "assistant",
                        "phase": "final_answer",
                        "content": [{"type": "output_text", "text": text}],
                        "internal_chat_message_metadata_passthrough": {"turn_id": turn_id}}}


def task_complete(turn_id: str, text: str, completed_at="1794366759") -> dict:
    return {"timestamp": "2026-11-18T00:00:03.000Z", "type": "event_msg",
            "payload": {"type": "task_complete", "turn_id": turn_id,
                        "last_agent_message": text, "completed_at": completed_at}}


def turn_aborted(turn_id: str) -> dict:
    return {"timestamp": "2026-11-18T00:00:03.000Z", "type": "event_msg",
            "payload": {"type": "turn_aborted", "turn_id": turn_id}}


def write_rollout(path: Path, rows: list[dict]) -> Path:
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path


def completed_turn_rows(turn_id: str, text: str,
                        completed_at: str = "1794366759") -> list[dict]:
    return [task_started(turn_id), assistant_final(turn_id, text),
            task_complete(turn_id, text, completed_at)]
