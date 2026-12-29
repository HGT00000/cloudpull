"""共享测试夹具：支持 Range 的本地 HTTP 服务器。

临时目录统一放在工作区内（``.pytest_tmp``），因为部分受限环境中
系统临时目录不可写。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

_TMP_ROOT = Path(__file__).resolve().parent.parent / ".pytest_tmp"
_TMP_ROOT.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("TMP", str(_TMP_ROOT))
os.environ.setdefault("TEMP", str(_TMP_ROOT))


def _rmtree_force(path: Path) -> None:
    def onerror(func, p, exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass

    shutil.rmtree(path, onerror=onerror)


@pytest.fixture
def tmp_path():
    """覆盖 pytest 内置夹具：使用工作区内可写的临时目录。"""
    path = Path(tempfile.mkdtemp(dir=_TMP_ROOT))
    yield path
    _rmtree_force(path)


class RangeServer:
    """内存中的文件服务器，支持 HEAD / GET / Range，可注入限流或故障。"""

    def __init__(
        self,
        files: dict[str, bytes],
        *,
        support_range: bool = True,
        chunk_delay: float = 0.0,
        range_shift: int = 0,
    ):
        self.files = files
        self.support_range = support_range
        self.chunk_delay = chunk_delay
        self.range_shift = range_shift
        self.requests: list[tuple[str, str, str | None]] = []
        self.fail_next = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # noqa: D401
                return

            def _find(self):
                name = self.path.split("?")[0]
                return outer.files.get(name.lstrip("/"))

            def do_HEAD(self):  # noqa: N802
                outer.requests.append(("HEAD", self.path, self.headers.get("Range")))
                data = self._find()
                if data is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                if outer.support_range:
                    self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

            def do_GET(self):  # noqa: N802
                outer.requests.append(("GET", self.path, self.headers.get("Range")))
                data = self._find()
                if data is None:
                    self.send_error(404)
                    return
                if outer.fail_next > 0:
                    outer.fail_next -= 1
                    self.send_error(503)
                    return
                rng = self.headers.get("Range")
                start, end = 0, len(data) - 1
                if rng and outer.support_range:
                    spec = rng.split("=", 1)[1]
                    a, _, b = spec.partition("-")
                    start = int(a) if a else 0
                    end = int(b) if b else len(data) - 1
                    end = min(end, len(data) - 1)
                    if start > end:
                        self.send_error(416)
                        return
                    payload = data[start : end + 1]
                    self.send_response(206)
                    cr_start = start + outer.range_shift
                    self.send_header("Content-Range", f"bytes {cr_start}-{end}/{len(data)}")
                else:
                    payload = data
                    self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if outer.chunk_delay:
                    import time

                    step = 32 * 1024
                    for i in range(0, len(payload), step):
                        self.wfile.write(payload[i : i + step])
                        self.wfile.flush()
                        time.sleep(outer.chunk_delay)
                else:
                    self.wfile.write(payload)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def url(self, name: str) -> str:
        return f"{self.base}/{name.lstrip('/')}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


@pytest.fixture
def payload() -> bytes:
    return bytes(range(256)) * 4096  # 1 MiB 伪随机内容
