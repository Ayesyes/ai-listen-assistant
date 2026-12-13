"""本地持久化：内容条目、摘要与事项、播放进度、事件记录（需求 9.1）。

原文与摘要分开保存；日志默认不存正文（events 表只存类型与元数据）。
线程说明：流水线线程与播放线程都会写入；SQLite 连接以内部 RLock 串行访问。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from . import paths

SCHEMA = """
CREATE TABLE IF NOT EXISTS content_items (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    thread_id TEXT,
    turn_id TEXT,
    created_at REAL NOT NULL,
    text TEXT NOT NULL,
    chars INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    segments_json TEXT NOT NULL,
    status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS content_context (
    item_id TEXT PRIMARY KEY,
    user_question TEXT,
    scope TEXT NOT NULL DEFAULT 'reply'
);
CREATE TABLE IF NOT EXISTS highlights (
    cache_key TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS summaries (
    item_id TEXT PRIMARY KEY REFERENCES content_items(id),
    engine TEXT NOT NULL,
    status TEXT NOT NULL,
    conclusion TEXT,
    key_points_json TEXT,
    items_json TEXT,
    speech_script TEXT,
    covers_all_input INTEGER,
    errors_json TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS playback_progress (
    item_id TEXT PRIMARY KEY REFERENCES content_items(id),
    mode TEXT NOT NULL,
    voice TEXT NOT NULL,
    segment_index INTEGER NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    type TEXT NOT NULL,
    item_id TEXT,
    detail_json TEXT
);
"""

CONTENT_KEYS = ["id", "source", "thread_id", "turn_id", "created_at", "text",
                "chars", "sha256", "segments_json", "status"]
SUMMARY_KEYS = ["item_id", "engine", "status", "conclusion", "key_points_json",
                "items_json", "speech_script", "covers_all_input",
                "errors_json", "created_at"]
RELATED_TABLES = ("content_context", "highlights", "summaries", "playback_progress")


class Store:
    def __init__(self, db_path: Path | None = None):
        if db_path is None:
            paths.ensure_layout()
            db_path = paths.store_db_path()
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        # 流水线线程会写入；连接访问由内部 RLock 串行化
        self.db = sqlite3.connect(self.db_path, check_same_thread=False)
        with self._lock:
            self.db.execute("PRAGMA secure_delete = ON")
            self.db.executescript(SCHEMA)
            self.db.commit()

    # ---- 内容条目 ----
    def save_content(self, item: dict) -> str:
        with self._lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO content_items VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    item["id"], item["source"], item.get("thread_id"),
                    item.get("turn_id"), item.get("created_at", time.time()),
                    item["text"], item["chars"], item["sha256"],
                    json.dumps(item["segments"], ensure_ascii=False),
                    item.get("status", "received"),
                ),
            )
            self.db.execute(
                "INSERT INTO content_context VALUES (?,?,?) ON CONFLICT(item_id) DO UPDATE SET "
                "user_question=COALESCE(excluded.user_question,content_context.user_question),scope=excluded.scope",
                (item["id"], item.get("user_question"), item.get("scope", "reply")))
        return item["id"]

    def _with_context(self, item):
        if item is None:
            return None
        with self._lock:
            row = self.db.execute("SELECT user_question,scope FROM content_context WHERE item_id=?",
                                  (item["id"],)).fetchone()
        item["user_question"], item["scope"] = row if row else (None, "reply")
        return item

    def get_content(self, item_id: str):
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM content_items WHERE id=?", (item_id,)
            ).fetchone()
        return self._with_context(self._content_row(row))

    def list_content(self, limit: int = 50):
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM content_items ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._with_context(self._content_row(r)) for r in rows]

    def source_count(self, source: str):
        with self._lock:
            return self.db.execute("SELECT COUNT(*) FROM content_items WHERE source=?", (source,)).fetchone()[0]

    def find_source_candidates(self, source: str):
        """定位时不能只查最近200条，否则可能把重复文本误判为唯一。"""
        with self._lock:
            rows = self.db.execute("SELECT * FROM content_items WHERE source=?", (source,)).fetchall()
        return [self._with_context(self._content_row(r)) for r in rows]

    def save_highlight(self, key: str, item_id: str, payload: dict):
        with self._lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO highlights SELECT ?,?,?,? "
                "WHERE EXISTS (SELECT 1 FROM content_items WHERE id=?)",
                (key, item_id, json.dumps(payload, ensure_ascii=False), time.time(), item_id),
            )

    def get_highlight(self, key: str):
        with self._lock:
            row = self.db.execute("SELECT payload_json FROM highlights WHERE cache_key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def latest_highlight(self, item_id: str):
        with self._lock:
            row = self.db.execute("SELECT payload_json FROM highlights WHERE item_id=? ORDER BY created_at DESC LIMIT 1",
                                  (item_id,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _content_row(row):
        if not row:
            return None
        item = dict(zip(CONTENT_KEYS, row))
        item["segments"] = json.loads(item.pop("segments_json"))
        return item

    def set_status(self, item_id: str, status: str):
        with self._lock, self.db:
            self.db.execute(
                "UPDATE content_items SET status=? WHERE id=?", (status, item_id)
            )

    # ---- 摘要 ----
    def save_summary(self, item_id: str, result) -> None:
        with self._lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO summaries SELECT ?,?,?,?,?,?,?,?,?,? "
                "WHERE EXISTS (SELECT 1 FROM content_items WHERE id=?)",
                (
                    item_id, result.get("engine", "unknown"),
                    result.get("status", "ready"),
                    result.get("conclusion"),
                    json.dumps(result.get("key_points", []), ensure_ascii=False),
                    json.dumps(result.get("items", []), ensure_ascii=False),
                    result.get("speech_script"),
                    int(bool(result.get("covers_all_input"))),
                    json.dumps(result.get("errors", []), ensure_ascii=False),
                    time.time(),
                    item_id,
                ),
            )

    def get_summary(self, item_id: str):
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM summaries WHERE item_id=?", (item_id,)
            ).fetchone()
        if not row:
            return None
        result = dict(zip(SUMMARY_KEYS, row))
        result["key_points"] = json.loads(result.pop("key_points_json") or "[]")
        result["items"] = json.loads(result.pop("items_json") or "[]")
        result["errors"] = json.loads(result.pop("errors_json") or "[]")
        result["covers_all_input"] = bool(result["covers_all_input"])
        return result

    # ---- 播放进度 ----
    def save_progress(self, item_id: str, mode: str, voice: str,
                      segment_index: int):
        with self._lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO playback_progress SELECT ?,?,?,?,? "
                "WHERE EXISTS (SELECT 1 FROM content_items WHERE id=?)",
                (item_id, mode, voice, segment_index, time.time(), item_id),
            )

    def get_progress(self, item_id: str):
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM playback_progress WHERE item_id=?", (item_id,)
            ).fetchone()
        if not row:
            return None
        return dict(zip(["item_id", "mode", "voice", "segment_index",
                         "updated_at"], row))

    # ---- 事件（默认不存正文） ----
    def log_event(self, event_type: str, item_id: str | None = None, **detail):
        with self._lock, self.db:
            self.db.execute(
                "INSERT INTO events (ts, type, item_id, detail_json) SELECT ?,?,?,? "
                "WHERE ? IS NULL OR EXISTS (SELECT 1 FROM content_items WHERE id=?)",
                (time.time(), event_type, item_id,
                 json.dumps(detail, ensure_ascii=False) if detail else None, item_id, item_id),
            )

    def recent_events(self, limit: int = 50):
        with self._lock:
            rows = self.db.execute(
                "SELECT ts, type, item_id, detail_json FROM events "
                "ORDER BY id DESC LIMIT ?", (limit,),
            ).fetchall()
        return [
            {"ts": r[0], "type": r[1], "item_id": r[2],
             "detail": json.loads(r[3]) if r[3] else {}}
            for r in rows
        ]

    # ---- 保留策略 ----
    def purge_older_than(self, days: float, *, exempt_ids: Iterable[str] = ()) -> int:
        """删除截止时间前的条目与关联数据，返回删除的条目数。"""
        if days <= 0:
            return 0
        cutoff = time.time() - days * 86400
        protected = tuple(exempt_ids)
        where = "created_at < ?"
        if protected:
            placeholders = ",".join("?" for _ in protected)
            where += f" AND id NOT IN ({placeholders})"
        with self._lock, self.db:
            cur = self.db.execute(f"DELETE FROM content_items WHERE {where}", (cutoff, *protected))
            for table in RELATED_TABLES:
                self.db.execute(f"DELETE FROM {table} WHERE item_id NOT IN (SELECT id FROM content_items)")
            self.db.execute(
                "DELETE FROM events WHERE ts < ? OR (item_id IS NOT NULL "
                "AND item_id NOT IN (SELECT id FROM content_items))",
                (cutoff,),
            )
        return cur.rowcount

    def clear_history(self) -> int:
        """一次事务清空内容、关联数据和事件，返回删除的条目数。"""
        with self._lock, self.db:
            for table in (*RELATED_TABLES, "events"):
                self.db.execute(f"DELETE FROM {table}")
            cur = self.db.execute("DELETE FROM content_items")
        return cur.rowcount

    def close(self):
        with self._lock:
            self.db.close()
