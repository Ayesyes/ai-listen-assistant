"""AI 听读助手 本机 MVP 命令行入口。

产品形态（2026-11-19 用户指示）：Web 前端界面＋多来源（Codex / DeepSeek Harness /
Grok Bot）。新内容只进入列表，是否摘要、朗读由用户在界面手动触发。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

from . import paths
from .capture import RotationError, SessionWatcher, discover_rollout
from .config import AppConfig
from .runtime import (PUBLIC_PREVIEW_UNAVAILABLE, build_context, is_private_listening_setting,
                      is_public_preview, public_preview_config)
from .server import serve_in_thread
from .tts import TTSError


def out(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str), flush=True)


def _web_base(ctx) -> str:
    return f"http://127.0.0.1:{int(ctx.config.get('web_port', 8765))}"


def _http(method: str, url: str, body: dict | None = None):
    data = json.dumps(body or {}).encode("utf-8")
    req = urllib.request.Request(url, data=data if body is not None else None,
                                 method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def cmd_init(_args) -> int:
    dirs = paths.ensure_layout()
    cfg = AppConfig()
    cfg.save()
    out({"status": "ok", "dirs": {k: str(v) for k, v in dirs.items()},
         "config": str(cfg.path),
         "note": "运行数据均位于源码工作区外（需求 9.1.2）"})
    return 0


def cmd_config(args) -> int:
    cfg = AppConfig.load()
    for pair in args.set or []:
        key, _, value = pair.partition("=")
        key = key.strip()
        if args.public_preview and is_private_listening_setting(key):
            print(PUBLIC_PREVIEW_UNAVAILABLE, file=sys.stderr)
            return 2
        cfg.set(key, value.strip())
    cfg.save()
    out(public_preview_config(cfg.values) if args.public_preview else cfg.values)
    return 0


def cmd_serve(args) -> int:
    """启动本机服务：Web 前端＋多源采集（不自动朗读）。"""
    ctx = build_context(public_preview=args.public_preview)
    port = args.port or int(ctx.config.get("web_port", 8765))
    server, _thread = serve_in_thread(ctx, port=port)
    ctx.start_collection()
    url = f"http://127.0.0.1:{port}/"
    out({"event": "serving", "url": url,
         "sources": [a.id for a in ctx.collector.adapters]})
    if args.open:
        webbrowser.open(url)
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        result = ctx.close(clear_audio=True)  # 正常退出清除音频缓存（需求 9.1.1）
        out({"event": "shutdown", **result})
    return 0


def cmd_ingest(args) -> int:
    text = sys.stdin.read() if args.file == "-" else open(args.file, encoding="utf-8").read()
    ctx = build_context(public_preview=args.public_preview)
    try:
        item_id = ctx.pipeline.ingest_text(text, source="manual")
        result = {"item_id": item_id, "status": "received"}
        if args.summarize:
            summary = ctx.pipeline.summarize_item(item_id)
            result["summary_status"] = summary["status"]
            result["conclusion"] = summary.get("conclusion")
            result["items"] = summary.get("items")
        if args.play:
            mode = args.mode
            if mode == "summary" and not args.summarize:
                ctx.pipeline.summarize_item(item_id)
            report = ctx.pipeline.play_item(item_id, mode=mode, voice=args.voice)
            out({"ingest": result, "play": report})
            print("播放中；按 Ctrl-C 停止……", file=sys.stderr)
            try:
                while ctx.player.status()["state"] in ("playing", "paused"):
                    time.sleep(0.2)
            except KeyboardInterrupt:
                ctx.pipeline.stop()
        else:
            out(result)
        return 0
    finally:
        ctx.close(clear_audio=True)


def cmd_watch(args) -> int:
    """有界监听一个 Codex 会话（调试用；产品入口是 serve＋Web 前端）。"""
    ctx = build_context(public_preview=args.public_preview)
    thread_id = args.session
    if not thread_id:
        print("需要 --session", file=sys.stderr)
        return 2
    try:
        rollout = discover_rollout(Path.home() / ".codex" / "sessions", thread_id)
        if rollout is None:
            print(f"找不到会话 rollout: {thread_id}", file=sys.stderr)
            return 2
        def on_reply(record):
            item_id = ctx.pipeline.ingest_text(
                record.text, source="codex", thread_id=record.thread_id,
                turn_id=record.turn_id)
            out({"event": "reply_complete", "item_id": item_id,
                 "turn_id": record.turn_id, "chars": record.characters})

        watcher = SessionWatcher(thread_id, rollout, ctx.collector.inbox, on_reply)
        snapshot = watcher.seed_history()
        out({"event": "watch_started", "session": thread_id,
             "rollout": str(rollout), **snapshot})
        result = watcher.run(duration_s=args.duration,
                             stop_after_new=args.stop_after_new)
        out({"event": "watch_finished", "stats": result["stats"]})
        return 0
    except RotationError as exc:
        out({"event": "error", "error": str(exc)})
        return 1
    finally:
        ctx.close(clear_audio=True)


def cmd_play_selection(args) -> int:
    """选段续读：选中文字 → 定位已收录回复 → 从这里读到结尾 / 只读所选。"""
    text = sys.stdin.read() if args.text == "-" else open(args.text, encoding="utf-8").read()
    ctx = build_context(public_preview=args.public_preview)
    try:
        report = ctx.pipeline.play_selection(text, mode=args.mode, voice=args.voice)
        out(report)
        print("播放中；Ctrl-C 停止。", file=sys.stderr)
        try:
            while ctx.player.status()["state"] in ("playing", "paused"):
                time.sleep(0.2)
        except KeyboardInterrupt:
            ctx.pipeline.stop()
        return 0
    finally:
        ctx.close(clear_audio=True)


def cmd_list(args) -> int:
    ctx = build_context(public_preview=args.public_preview)
    try:
        items = ctx.store.list_content(limit=args.limit)
        out([{k: i[k] for k in ("id", "source", "chars", "status", "created_at")}
             for i in items])
        return 0
    finally:
        ctx.close()


def cmd_show(args) -> int:
    ctx = build_context(public_preview=args.public_preview)
    try:
        item = ctx.store.get_content(args.item_id)
        if not item:
            print("无此条目", file=sys.stderr)
            return 1
        summary = {} if args.public_preview else {"summary": ctx.store.get_summary(args.item_id)}
        out({"item": {k: item[k] for k in ("id", "source", "chars", "status")}, **summary,
             "progress": ctx.store.get_progress(args.item_id)})
        return 0
    finally:
        ctx.close()


def cmd_play(args) -> int:
    ctx = build_context(public_preview=args.public_preview)
    try:
        if args.mode == "summary":
            summary = ctx.store.get_summary(args.item_id)
            if not summary or summary["status"] != "ready":
                ctx.pipeline.summarize_item(args.item_id)
        report = ctx.pipeline.play_item(args.item_id, mode=args.mode,
                                        voice=args.voice)
        out({"playing": report})
        print("播放中；Ctrl-C 停止。", file=sys.stderr)
        try:
            while ctx.player.status()["state"] in ("playing", "paused"):
                time.sleep(0.2)
        except KeyboardInterrupt:
            ctx.pipeline.stop()
        return 0
    finally:
        ctx.close(clear_audio=True)


def cmd_control(args) -> int:
    cmd = {"stop": ("POST", "/api/stop"), "pause": ("POST", "/api/pause"),
           "resume": ("POST", "/api/resume"), "status": ("GET", "/api/status")}[args.command]
    ctx = build_context(public_preview=args.public_preview)
    try:
        out(_http(cmd[0], _web_base(ctx) + cmd[1], {} if cmd[0] == "POST" else None))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"服务未运行或请求失败：{exc}", file=sys.stderr)
        return 1
    finally:
        ctx.close()


def cmd_voices(args) -> int:
    ctx = build_context(public_preview=args.public_preview)
    try:
        if args.add:
            entry = ctx.voices.add(args.add, source=args.source or "imported")
            out({"added": entry})
        elif args.remove:
            ctx.voices.remove(args.remove)
            out({"removed": args.remove})
        else:
            out(ctx.voices.list())
        return 0
    except TTSError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        ctx.close()


def cmd_cache(args) -> int:
    ctx = build_context(public_preview=args.public_preview)
    try:
        if args.clean:
            result = ctx.cache.startup_cleanup()
            out({"cleaned": result, "usage": ctx.cache.stats().__dict__})
        elif args.clear:
            freed = ctx.cache.clear_audio()
            out({"freed_bytes": freed, "usage": ctx.cache.stats().__dict__})
        else:
            stats = ctx.cache.stats().__dict__
            stats["dir"] = str(paths.audio_dir())
            out(stats)
        return 0
    finally:
        ctx.close()


def cmd_events(args) -> int:
    ctx = build_context(public_preview=args.public_preview)
    try:
        out(ctx.store.recent_events(limit=args.limit))
        return 0
    finally:
        ctx.close()


def build_parser() -> argparse.ArgumentParser:
    public_preview = is_public_preview()
    description = "AI 听读助手源码预览版，提供本地原文朗读。" if public_preview else __doc__
    parser = argparse.ArgumentParser(prog="ai-reader", description=description)
    parser.set_defaults(public_preview=public_preview)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="初始化运行目录与配置").set_defaults(func=cmd_init)

    p = sub.add_parser("config", help="查看/修改配置")
    p.add_argument("--set", action="append", metavar="KEY=VALUE")
    p.set_defaults(func=cmd_config)

    p = sub.add_parser("serve", help="启动 Web 前端＋多源采集（产品入口）")
    p.add_argument("--port", type=int)
    p.add_argument("--open", action="store_true", help="自动打开浏览器")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("ingest", help="手动导入文本（复制入口）")
    p.add_argument("file", help="文本文件路径，或 - 读标准输入")
    if public_preview:
        p.set_defaults(summarize=False)
    else:
        p.add_argument("--summarize", action="store_true", help="同时提取 AI 摘要")
    p.add_argument("--play", action="store_true")
    playback_modes = ["full"] if public_preview else ["summary", "full"]
    p.add_argument("--mode", default=playback_modes[0], choices=playback_modes)
    p.add_argument("--voice")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("watch", help="有界监听指定 Codex 会话（调试）")
    p.add_argument("--session", required=True)
    p.add_argument("--duration", type=float, default=60.0)
    p.add_argument("--stop-after-new", type=int, default=0)
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("play-selection",
                       help="朗读选中的原文" if public_preview else "选段续读（从这里读到结尾或只读所选）")
    p.add_argument("text", help="选中文字文件路径，或 - 读标准输入")
    selection_modes = ["selection"] if public_preview else ["to_end", "selection"]
    p.add_argument("--mode", default=selection_modes[0], choices=selection_modes)
    p.add_argument("--voice")
    p.set_defaults(func=cmd_play_selection)

    p = sub.add_parser("list", help="列出最近条目")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="查看条目与进度" if public_preview else "查看条目、摘要与进度")
    p.add_argument("item_id")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("play", help="播放条目原文" if public_preview else "播放条目（概要或全文）")
    p.add_argument("item_id")
    p.add_argument("--mode", default=playback_modes[0], choices=playback_modes)
    p.add_argument("--voice")
    p.set_defaults(func=cmd_play)

    for name in ("stop", "pause", "resume", "status"):
        sub.add_parser(name, help=f"{name}（控制运行中的服务）").set_defaults(
            func=cmd_control, command=name)

    p = sub.add_parser("voices", help="音色列表/新增/移除（同引擎包配置）")
    p.add_argument("--add")
    p.add_argument("--remove")
    p.add_argument("--source")
    p.set_defaults(func=cmd_voices)

    p = sub.add_parser("cache", help="音频缓存统计/清理")
    p.add_argument("--clean", action="store_true", help="清理过期与残留")
    p.add_argument("--clear", action="store_true", help="清除全部音频缓存")
    p.set_defaults(func=cmd_cache)

    p = sub.add_parser("events", help="查看本地事件记录")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_events)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
