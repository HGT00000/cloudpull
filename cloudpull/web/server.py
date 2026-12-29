"""内置 WebUI：基于标准库 ``http.server``，无需额外依赖。

启动后访问 http://127.0.0.1:8765/ 即可浏览网盘、一键下载、查看实时进度。
默认只监听 127.0.0.1；如无鉴权请勿直接暴露到公网。
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ..config import AppConfig
from ..errors import CloudPullError
from ..manager import DownloadManager

STATIC = {"index.html": "text/html; charset=utf-8", "app.js": "text/javascript; charset=utf-8",
          "style.css": "text/css; charset=utf-8"}
MAX_BODY = 1024 * 1024


def _static(name: str) -> bytes:
    return resources.files("cloudpull").joinpath("web", name).read_bytes()


class WebApp:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.manager = DownloadManager(config)
        self.manager.start()

    def close(self) -> None:
        self.manager.close()


def make_handler(app: WebApp):
    class Handler(BaseHTTPRequestHandler):
        server_version = "cloudpull/0.1"

        # ----------------------------------------------------------------- utils
        def log_message(self, fmt: str, *args) -> None:  # 降低噪音
            return

        def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, data, status: int = 200) -> None:
            self._send(status, json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _error(self, message: str, status: int = 400) -> None:
            self._json({"error": message}, status)

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > MAX_BODY:
                raise ValueError("请求体过大")
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("请求体必须是 JSON 对象")
            return data

        # ------------------------------------------------------------------ verbs
        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path, qs = parsed.path, parse_qs(parsed.query)
            try:
                if path.startswith("/api/"):
                    return self._api_get(path, qs)
                if path in ("/", "/index.html"):
                    return self._send(200, _static("index.html"), STATIC["index.html"])
                name = path.lstrip("/")
                if name in ("app.js", "style.css"):
                    return self._send(200, _static(name), STATIC[name])
                return self._error("not found", 404)
            except CloudPullError as exc:
                return self._error(str(exc), 400)
            except Exception as exc:  # noqa: BLE001
                return self._error(f"服务器错误：{exc}", 500)

        do_HEAD = do_GET

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            try:
                body = self._body()
            except (ValueError, json.JSONDecodeError) as exc:
                return self._error(f"请求格式错误：{exc}", 400)
            try:
                return self._api_post(path, body)
            except CloudPullError as exc:
                return self._error(str(exc), 400)
            except Exception as exc:  # noqa: BLE001
                return self._error(f"服务器错误：{exc}", 500)

        def do_DELETE(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            try:
                return self._api_delete(path)
            except CloudPullError as exc:
                return self._error(str(exc), 400)
            except Exception as exc:  # noqa: BLE001
                return self._error(f"服务器错误：{exc}", 500)

        # --------------------------------------------------------------- handlers
        def _api_get(self, path: str, qs: dict) -> None:
            mgr = app.manager
            if path == "/api/status":
                return self._json(mgr.snapshot())
            if path == "/api/config":
                return self._json({
                    "download_dir": str(self_config.download_dir),
                    "state_dir": str(self_config.state_dir),
                    "concurrency": self_config.concurrency,
                    "chunk_size": self_config.chunk_size,
                    "retries": self_config.retries,
                    "verify_hashes": self_config.verify_hashes,
                    "global_speed_limit": self_config.global_speed_limit,
                    "providers": sorted(self_config.providers),
                })
            if path == "/api/files":
                provider = (qs.get("provider") or [""])[0]
                remote = (qs.get("path") or ["/"])[0]
                prov = mgr._provider(provider)
                entry = prov.stat(remote)
                if not entry.is_dir:
                    items = [entry]
                else:
                    items = prov.list_dir(remote)
                items = sorted(items, key=lambda e: (not e.is_dir, e.name.lower()))
                return self._json({"path": remote, "items": [
                    {"path": e.path, "name": e.name, "is_dir": e.is_dir, "size": e.size,
                     "modified": e.modified} for e in items]})
            if path == "/api/events":
                return self._stream_events()
            return self._error("not found", 404)

        def _stream_events(self) -> None:
            """SSE：推送任务进度事件。"""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q: list[dict] = []
            lock = threading.Lock()

            def push(event: dict) -> None:
                with lock:
                    q.append(event)

            app.manager.add_listener(push)
            try:
                last_ping = time.time()
                while True:
                    with lock:
                        batch, q[:] = list(q), []
                    for ev in batch:
                        payload = json.dumps(ev, ensure_ascii=False, default=str)
                        self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                    if time.time() - last_ping > 15:
                        self.wfile.write(b": ping\n\n")
                        last_ping = time.time()
                    if not batch:
                        time.sleep(0.2)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                return
            finally:
                app.manager.remove_listener(push)

        def _api_post(self, path: str, body: dict) -> None:
            mgr = app.manager
            if path == "/api/download":
                provider = body.get("provider") or ""
                remote = body.get("path") or "/"
                output = body.get("output") or ""
                recursive = bool(body.get("recursive"))
                if not output:
                    entry = mgr._provider(provider).stat(remote)
                    if entry.is_dir or recursive:
                        local = self_config.download_dir / (Path(remote).name or "download")
                    else:
                        local = mgr.default_local_path(entry.path)
                else:
                    local = Path(output).expanduser()
                if recursive:
                    tasks = mgr.enqueue_dir(provider, remote, local_base=local)
                    return self._json({"enqueued": len(tasks)})
                task = mgr.enqueue_file(provider, remote, local_path=local)
                return self._json({"enqueued": 1, "task": task.to_dict()})
            if path == "/api/sync":
                summary = mgr.sync(
                    body.get("provider") or "",
                    body.get("path") or "/",
                    local_base=Path(body["output"]).expanduser() if body.get("output") else None,
                    dry_run=bool(body.get("dry_run")),
                )
                return self._json(summary)
            if path == "/api/url":
                url = body.get("url") or ""
                output = body.get("output") or ""
                if not url or not output:
                    return self._error("url 与 output 必填", 400)
                task = mgr.add_url(url, Path(output).expanduser())
                return self._json({"enqueued": 1, "task": task.to_dict()})
            if path == "/api/control":
                action = body.get("action")
                if action == "pause":
                    mgr.pause()
                elif action == "resume":
                    mgr.resume()
                elif action == "retry_failed":
                    return self._json({"requeued": mgr.retry_failed()})
                elif action == "speed_limit":
                    mgr.set_speed_limit(int(body.get("rate") or 0),
                                        body.get("provider") or None)
                else:
                    return self._error(f"未知操作 {action}", 400)
                return self._json({"ok": True, "paused": not mgr.run_flag})
            return self._error("not found", 404)

        def _api_delete(self, path: str) -> None:
            mgr = app.manager
            if path.startswith("/api/tasks/"):
                try:
                    task_id = int(path.rsplit("/", 1)[-1])
                except ValueError:
                    return self._error("任务 ID 无效", 400)
                ok = mgr.cancel_task(task_id)
                return self._json({"ok": ok})
            return self._error("not found", 404)

    self_config = app.config
    return Handler


def serve(config: AppConfig) -> int:
    app = WebApp(config)
    handler = make_handler(app)
    server = ThreadingHTTPServer((config.web_host, config.web_port), handler)
    server.daemon_threads = True
    url = f"http://{config.web_host}:{config.web_port}/"
    print(f"cloudpull WebUI 已启动：{url}  （Ctrl+C 退出）")
    print(f"下载目录：{config.download_dir}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止……")
    finally:
        server.server_close()
        app.close()
    return 0
