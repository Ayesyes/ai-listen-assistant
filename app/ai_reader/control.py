"""本地控制通道：守护进程通过 Unix socket 接收 stop/pause/resume/status 等命令。

只监听用户自己的本地套接字；协议为单行 JSON 请求/响应。
"""
from __future__ import annotations

import json
import socket
import threading
from pathlib import Path

from . import paths


def socket_path() -> Path:
    return paths.app_data_dir() / "control.sock"


class ControlServer:
    def __init__(self, pipeline, on_command=None):
        self.pipeline = pipeline
        self.on_command = on_command or (lambda cmd, args: None)
        self._server: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._running = False

    def start(self) -> Path:
        path = socket_path()
        if path.exists():
            path.unlink()
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(str(path))
        self._server.listen(4)
        self._running = True
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return path

    def _serve(self):
        while self._running:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            with conn:
                try:
                    data = conn.recv(65536).decode("utf-8")
                    request = json.loads(data)
                    response = self.handle(request.get("cmd", ""),
                                           request.get("args", {}))
                except Exception as exc:  # noqa: BLE001
                    response = {"ok": False, "error": repr(exc)}
                conn.sendall(json.dumps(response, ensure_ascii=False).encode("utf-8"))

    def handle(self, cmd: str, args: dict) -> dict:
        if cmd == "ping":
            return {"ok": True, "pong": True}
        if cmd == "stop":
            self.pipeline.stop()
            return {"ok": True}
        if cmd == "pause":
            self.pipeline.pause()
            return {"ok": True}
        if cmd == "resume":
            self.pipeline.resume()
            return {"ok": True}
        if cmd == "status":
            return {"ok": True, "status": self.pipeline.status()}
        if cmd == "play":
            report = self.pipeline.play_item(args["item_id"],
                                             mode=args.get("mode", "summary"),
                                             voice=args.get("voice"))
            return {"ok": True, "report": report.item_id}
        if cmd == "quit":
            self.on_command("quit", args)
            return {"ok": True, "quitting": True}
        return {"ok": False, "error": f"未知命令: {cmd}"}

    def stop(self):
        self._running = False
        if self._server:
            self._server.close()
        path = socket_path()
        if path.exists():
            path.unlink()


def send_command(cmd: str, **args) -> dict:
    """CLI 客户端：向运行中的守护进程发命令。"""
    path = socket_path()
    if not path.exists():
        raise ConnectionError("守护进程未运行（无控制套接字）")
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(str(path))
    try:
        client.sendall(json.dumps({"cmd": cmd, "args": args},
                                  ensure_ascii=False).encode("utf-8"))
        return json.loads(client.recv(65536).decode("utf-8"))
    finally:
        client.close()
