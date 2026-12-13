"""本地 HTTP 服务：向前端界面提供 JSON API 与静态页面。

只监听 127.0.0.1。前端页面提供手动控制：提取 AI 摘要 / 朗读原文 / 朗读 AI 摘要 /
暂停 / 继续 / 停止 / 音色 / 语速。不做任何自动朗读。
"""
from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .audiocache import CacheError
from .config import AppConfig, MAX_HISTORY_LOOKBACK_HOURS, SOURCE_ENABLE_KEYS
from .credentials import load_key, save_key
from .model_providers import PROVIDERS, provider_info, validate_model
from .highlight_jobs import paragraphs
from .player import PlayerError
from .runtime import (PUBLIC_PREVIEW_UNAVAILABLE, SOURCE_ADAPTERS, is_private_listening_setting,
                      public_preview_config, source_adapters)

WEB_DIR = Path(__file__).resolve().parent / "web"


class ApiHandler(BaseHTTPRequestHandler):
    server_version = "AiReader/0.2"

    @property
    def ctx(self):
        return self.server.ctx  # type: ignore[attr-defined]

    @property
    def public_preview(self) -> bool:
        return getattr(self.ctx, "public_preview", False)

    # ---- 基础 ----

    def _send(self, code: int, payload, content_type="application/json"):
        if isinstance(payload, bytes):
            data = payload
        else:
            data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):  # 安静运行
        pass

    def _preview_unavailable(self):
        return self._send(403, {"error": PUBLIC_PREVIEW_UNAVAILABLE})

    def _json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8") or "{}")

    # ---- 路由 ----

    def _local_host(self):
        try:
            host = urlparse('http://' + self.headers.get('Host', ''))
            return host.hostname in ('127.0.0.1', 'localhost', '::1') and host.port == self.server.server_address[1]
        except ValueError:
            return False

    def do_GET(self):
        if not self._local_host():
            return self._send(403, {"error": "只接受本机地址请求"})
        url = urlparse(self.path)
        route = url.path
        query = parse_qs(url.query)
        try:
            if route in ("/", "/index.html"):
                html = (WEB_DIR / "index.html").read_bytes()
                if self.public_preview:
                    html = html.replace(b'<html lang="zh-CN">',
                                        b'<html lang="zh-CN" data-public-preview="true">', 1)
                return self._send(200, html, "text/html")
            if route == "/api/highlights-settings":
                if self.public_preview:
                    return self._preview_unavailable()
                return self._send(200, self._highlight_settings())
            if route == "/api/source-settings":
                with self.server.settings_lock:
                    settings = self._source_settings()
                return self._send(200, settings)
            if route == "/api/history-settings":
                with self.server.settings_lock:
                    days = self.ctx.config.get("content_retention_days")
                return self._send(200, {"content_retention_days": days})
            if route == "/api/status":
                return self._send(200, self._status())
            if route == "/api/sources":
                return self._send(200, self.ctx.collector.statuses())
            if route == "/api/items":
                limit = int((query.get("limit") or ["100"])[0])
                return self._send(200, self._items(limit))
            if route.startswith("/api/items/"):
                item_id = route.rsplit("/", 1)[-1]
                return self._send(200, self._item_detail(item_id))
            if route == "/api/config":
                return self._send(200, self._configuration())
            if route == "/api/events":
                limit = int((query.get("limit") or ["30"])[0])
                return self._send(200, self.ctx.store.recent_events(limit))
            return self._send(404, {"error": f"未知路径 {route}"})
        except KeyError as exc:
            return self._send(404, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            return self._send(500, {"error": repr(exc)})

    def do_POST(self):
        if not self._local_host():
            return self._send(403, {"error": "只接受本机地址请求"})
        url = urlparse(self.path)
        route = url.path
        try:
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self._send(415, {"error": "仅接受JSON"})
            origin = self.headers.get("Origin")
            if origin and origin != "http://" + self.headers.get("Host", ""):
                return self._send(403, {"error": "拒绝跨站操作"})
            if int(self.headers.get("Content-Length") or 0) > 2_000_000:
                return self._send(413, {"error": "请求过大"})
            body = self._json_body()
            if not isinstance(body, dict):
                raise ValueError("请求必须是JSON对象")
            if self.public_preview and route in ("/api/highlights-settings", "/api/highlights-selection"):
                return self._preview_unavailable()
            if route == "/api/source-settings":
                return self._send(200, self._save_source_settings(body))
            if route == "/api/history-settings":
                days = body.get("content_retention_days")
                if body.keys() != {"content_retention_days"} or type(days) is not int:
                    raise ValueError("请填写整数保留天数，0 表示不自动清理")
                with self.server.settings_lock:
                    settings = self.ctx.save_history_settings(days)
                return self._send(200, settings)
            if route == "/api/clear-history":
                if body.keys() != {"confirm"} or body.get("confirm") is not True:
                    raise ValueError("请先确认清除本机历史记录")
                try:
                    result = self.ctx.clear_history()
                except PlayerError as exc:
                    return self._send(409, {"error": str(exc)})
                except CacheError:
                    return self._send(409, {"error": "朗读缓存清理失败，听读记录仍保留。请检查磁盘后重试。"})
                return self._send(200, result)
            if route == "/api/highlights-settings":
                if "enabled" in body and type(body["enabled"]) is not bool:
                    raise ValueError("enabled必须是布尔值")
                with self.server.settings_lock:
                    previous = self.ctx.config.get("highlights_provider", "dashscope")
                    provider = body.get("provider", previous)
                    info = provider_info(provider)
                    model = validate_model(body.get("model") or (
                        info["default_model"] if provider != previous else
                        self.ctx.config.get("highlights_model", info["default_model"])))
                    if body.get("api_key"):
                        save_key(body["api_key"], provider)
                    changed = (provider != previous or model != self.ctx.config.get("highlights_model"))
                    enabled = body.get("enabled", False if changed else self.ctx.config.get("highlights_cloud_enabled", False))
                    self.ctx.config.set("highlights_provider", provider)
                    self.ctx.config.set("highlights_model", model)
                    self.ctx.config.set("highlights_cloud_enabled", enabled)
                    self.ctx.config.save()
                    if not enabled or changed:
                        self.ctx.pipeline.stop()
                return self._send(200, self._highlight_settings())
            if route == "/api/highlights-selection":
                report = self.ctx.pipeline.highlights.from_selection(
                    body.get("text"), scope=body.get("scope", "selection"),
                    source=body.get("source"), method=body.get("method", "ai"))
                return self._send(202, report)
            if route == "/api/retry-playback":
                if self.public_preview:
                    player = self.ctx.player.status()
                    if player["mode"] not in (None, "full", "selection_selection"):
                        return self._preview_unavailable()
                    item_id = player["item_id"]
                    retried = bool(item_id and self.ctx.store.get_content(item_id) and self.ctx.player.retry())
                else:
                    retried = self.ctx.pipeline.retry_playback()
                if not retried:
                    return self._send(409, {"error": "没有可重试的播放任务"})
                return self._send(200, {"ok": True, "status": self._player_status()})
            if route == "/api/stop":
                self.ctx.pipeline.stop()
                return self._send(200, {"ok": True, "status": self._player_status()})
            if route == "/api/pause":
                self.ctx.pipeline.pause()
                return self._send(200, {"ok": True, "status": self._player_status()})
            if route == "/api/resume":
                self.ctx.pipeline.resume()
                return self._send(200, {"ok": True, "status": self._player_status()})
            if route == "/api/playback-settings":
                return self._send(200, self._playback_settings(body))
            if route == "/api/config":
                if self.public_preview and any(is_private_listening_setting(key) for key in body):
                    return self._preview_unavailable()
                if any(key.startswith('highlights_') for key in body):
                    raise ValueError("听稿设置请使用专用模型设置入口确认服务商与数据范围")
                if body.keys() & (SOURCE_ENABLE_KEYS | {"history_lookback_hours"}):
                    raise ValueError("请在来源与隐私设置中保存接入范围")
                if "content_retention_days" in body:
                    raise ValueError("请在本机历史记录设置中保存保留期限")
                with self.server.settings_lock:
                    for key, value in body.items():
                        self.ctx.config.set(key, value)
                    self.ctx.config.save()
                    config = self._configuration()
                return self._send(200, config)
            if route == "/api/ingest":
                text = (body.get("text") or "").strip()
                if not text:
                    return self._send(400, {"error": "请先粘贴一段文字"})
                item_id = self.ctx.pipeline.ingest_text(text, source="manual", scope="imported")
                return self._send(200, {"item_id": item_id})
            if route == "/api/play-selection":
                mode = body.get("mode", "selection" if self.public_preview else "to_end")
                if self.public_preview and mode != "selection":
                    return self._preview_unavailable()
                report = self.ctx.pipeline.play_selection(
                    body.get("text", ""), mode=mode, voice=body.get("voice"))
                return self._send(200, report)
            if route == "/api/shutdown":
                self._send(200, {"ok": True, "quitting": True})
                threading.Timer(0.2, os._exit, args=(0,)).start()
                return
            if route.startswith("/api/items/"):
                item_id, _, action = route[len("/api/items/"):].partition("/")
                if self.public_preview and action in ("listen-highlights", "play-evidence", "summarize"):
                    return self._preview_unavailable()
                if action == "listen-highlights":
                    report = self.ctx.pipeline.highlights.start(item_id, method=body.get("method", "ai"),
                                                                voice=body.get("voice"))
                    return self._send(202, report)
                if action == "play-evidence":
                    return self._send(200, self.ctx.pipeline.highlights.play_evidence(
                        item_id, body.get("cache_key"), body.get("sentence_index"), body.get("evidence_index", 0)))
                if action == "summarize":
                    result = self.ctx.pipeline.summarize_item(item_id)
                    return self._send(200, result)
                if action == "play":
                    mode = body.get("mode", "full" if self.public_preview else "summary")
                    if self.public_preview and mode != "full":
                        return self._preview_unavailable()
                    report = self.ctx.pipeline.play_item(item_id, mode=mode, voice=body.get("voice"))
                    return self._send(200, report)
                return self._send(404, {"error": f"未知操作 {action}"})
            return self._send(404, {"error": f"未知路径 {route}"})
        except KeyError as exc:
            return self._send(404, {"error": str(exc)})
        except ValueError as exc:
            return self._send(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            return self._send(500, {"error": repr(exc)})

    # ---- 数据组装 ----

    def _configuration(self):
        values = self.ctx.config.values
        return public_preview_config(values) if self.public_preview else dict(values)

    def _source_settings(self):
        config = self.ctx.config
        return {
            "sources": [
                {"id": adapter.id, "name": adapter.name,
                 "enabled": config.get(f"enable_{adapter.id}")}
                for adapter in SOURCE_ADAPTERS.values()
            ],
            "history_lookback_hours": config.get("history_lookback_hours"),
            "max_history_lookback_hours": MAX_HISTORY_LOOKBACK_HOURS,
        }

    def _save_source_settings(self, body):
        if not body or body.keys() - {"enabled", "history_lookback_hours"}:
            raise ValueError("请选择来源或填写历史回填时长")
        enabled = body.get("enabled", {})
        if (not isinstance(enabled, dict) or enabled.keys() - SOURCE_ADAPTERS.keys()
                or any(type(value) is not bool for value in enabled.values())):
            raise ValueError("来源开关必须使用已知来源及布尔值")
        with self.server.settings_lock:
            config = self.ctx.config
            updated = AppConfig(dict(config.values))
            for source, active in enabled.items():
                updated.set(f"enable_{source}", active)
            if "history_lookback_hours" in body:
                hours = body["history_lookback_hours"]
                if type(hours) not in (int, float):
                    raise ValueError("历史回填小时数必须是数字")
                updated.set("history_lookback_hours", hours)
            same_history = updated.get("history_lookback_hours") == config.get("history_lookback_hours")
            current = self.ctx.collector.adapters if same_history else ()
            adapters = source_adapters(updated, current)
            updated.save()
            self.ctx.collector.replace_adapters(adapters)
            config.values.update(updated.values)
            return self._source_settings()

    def _highlight_settings(self):
        provider = self.ctx.config.get("highlights_provider", "dashscope")
        info = provider_info(provider)
        return {"enabled": self.ctx.config.get("highlights_cloud_enabled", False),
                "provider": provider, "provider_label": info["label"],
                "key_present": bool(load_key(provider)),
                "model": self.ctx.config.get("highlights_model", info["default_model"]),
                "providers": [{"id": k, "label": v["label"], "default_model": v["default_model"],
                               "key_present": bool(load_key(k))} for k,v in PROVIDERS.items()],
                "disclosure": f"启用后，主动使用听重点（含快捷键和服务）可能将所选或已确认的原文、原句编号、来源名称、范围和可确认的同回合问题发送至{info['label']}。整理长文时会把听稿与依据交给同一服务商复核，必要时会重写，复杂修复报告最多重写两次。多次调用可能分别计费。语音在本机合成。"}

    def _playback_settings(self, body):
        if not isinstance(body, dict) or not body or body.keys() - {"voice", "rate"}:
            raise ValueError("请选择音色或语速")
        voice, rate = body.get("voice"), body.get("rate")
        if "voice" in body and voice not in self.ctx.voices.names():
            raise ValueError("未知音色")
        if "rate" in body and (type(rate) not in (int, float) or not 0.5 <= rate <= 2.0):
            raise ValueError("语速范围 0.5～2.0")
        with self.server.settings_lock:
            self.ctx.player.apply_settings(voice=voice, rate=rate)
            if voice is not None:
                self.ctx.config.set("default_voice", voice)
            if rate is not None:
                self.ctx.config.set("speed", float(rate))
            self.ctx.config.save()
            return self._status()

    def _player_status(self):
        if self.public_preview:
            return {**self.ctx.player.status(), "highlight_job": None}
        return self.ctx.pipeline.status()

    def _status(self):
        player = self._player_status()
        cache = self.ctx.cache.stats().__dict__
        item_id = player.get("item_id")
        source_label = (self.ctx.pipeline.source_label(item_id)
                        if item_id and player["state"] in ("playing", "paused", "error") else None)
        return {
            "player": player,
            "engine_api": "ai-listen-assistant/v1",
            "public_preview": self.public_preview,
            "source_label": source_label,
            "voices": self.ctx.voices.names(),
            "sources": self.ctx.collector.statuses(),
            "collector": self.ctx.collector.stats,
            "cache": cache,
            "voice": self.ctx.config.get("default_voice"),
            "rate": self.ctx.config.get("speed"),
        }

    def _items(self, limit: int):
        items = self.ctx.store.list_content(limit=limit)
        result = []
        for item in items:
            summary = None if self.public_preview else self.ctx.store.get_summary(item["id"])
            text = item["text"]
            result.append({
                "id": item["id"], "source": item["source"],
                "source_label": self.ctx.pipeline.source_label(item["id"]),
                "thread_id": item["thread_id"], "turn_id": item["turn_id"],
                "created_at": item["created_at"], "chars": item["chars"],
                "status": item["status"],
                "preview": text[:200],
                "text": text,
                "has_summary": bool(summary and summary["status"] == "ready"),
                "scope": item.get("scope", "reply"),
                "has_question": bool(item.get("user_question")),
                "highlight": None if self.public_preview else self.ctx.pipeline.highlights.latest(item["id"]),
                "summary_failed": bool(summary and summary["status"] != "ready"),
            })
        return result

    def _item_detail(self, item_id: str):
        item = self.ctx.store.get_content(item_id)
        if item is None:
            raise KeyError(f"无此条目: {item_id}")
        return {
            "id": item["id"], "source": item["source"],
            "source_label": self.ctx.pipeline.source_label(item_id),
            "created_at": item["created_at"], "chars": item["chars"],
            "status": item["status"], "text": item["text"],
            "summary": None if self.public_preview else self.ctx.store.get_summary(item_id),
            "highlight": None if self.public_preview else self.ctx.pipeline.highlights.latest(item_id),
            "user_question": item.get("user_question"), "scope": item.get("scope", "reply"),
            "sha256": item["sha256"],
            "paragraphs": [{"number": n, "text": text} for n,text in enumerate(paragraphs(item["text"]), 1)],
            "progress": self.ctx.store.get_progress(item_id),
        }


def make_server(ctx, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), ApiHandler)
    server.ctx = ctx  # type: ignore[attr-defined]
    server.settings_lock = threading.Lock()
    return server


def serve_in_thread(ctx, host="127.0.0.1", port=8765):
    server = make_server(ctx, host, port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread
