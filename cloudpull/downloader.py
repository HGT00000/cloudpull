"""分片下载核心：多线程 + 断点续传 + 限速 + 哈希校验。

设计要点：

* 文件按 ``chunk_size`` 切分为若干段，多个工作线程从共享队列领取分段，
  使用 ``Range: bytes=start-end`` 请求并写入预分配文件的对应偏移；
* 每段下载进度写入 ``<file>.cppart.cpstate``（JSON），异常退出后再次调用
  只补下载未完成的段，实现断点续传；
* 服务器不支持 Range 时自动退化为单流下载；
* 所有线程共享一个 :class:`RateLimiter`，实现全局/单任务限速；
* 完成后校验网盘提供的哈希（可选），通过后原子重命名为目标文件。
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .errors import HashMismatchError, NotFoundError, TransferError
from .httpxutil import retry_after
from .ratelimit import RateLimiter

PART_SUFFIX = ".cppart"
STATE_SUFFIX = ".cpstate"
DEFAULT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
BLOCK = 256 * 1024
_MAX_BACKOFF = 32.0

ProgressHook = Callable[["Transferred"], None] | None
HashSpec = tuple[str, str]


@dataclass
class Segment:
    start: int
    end: int  # 包含
    done: int = 0

    @property
    def length(self) -> int:
        return self.end - self.start + 1

    @property
    def remaining(self) -> int:
        return max(0, self.length - self.done)

    @property
    def finished(self) -> bool:
        return self.done >= self.length


@dataclass
class Transferred:
    """一次传输的实时统计（传给进度回调）。"""

    total: int
    done: int
    segments_total: int
    segments_done: int
    speed: float = 0.0

    @property
    def ratio(self) -> float:
        return (self.done / self.total) if self.total else 0.0

    @property
    def eta(self) -> float | None:
        if not self.speed or self.total <= self.done:
            return None
        return (self.total - self.done) / self.speed


@dataclass
class TransferResult:
    path: Path
    size: int
    sha256: str
    elapsed: float
    hash_verified: str = ""

    @property
    def speed(self) -> float:
        return self.size / self.elapsed if self.elapsed else 0.0


def split_segments(total: int, chunk_size: int) -> list[Segment]:
    if total <= 0:
        return []
    segs: list[Segment] = []
    pos = 0
    while pos < total:
        end = min(pos + chunk_size, total) - 1
        segs.append(Segment(pos, end))
        pos = end + 1
    return segs


def adaptive_chunk(total: int, chunk_size: int, max_segments: int) -> int:
    """按文件大小自适应分片大小，使分片数不超过 ``max_segments``。

    参考 aria2 的 ``--min-split-size`` / ``--max-connection-per-server`` 行为：
    分片数 = ceil(total / chunk_size)，超限则放大 chunk 至 ceil(total / max_segments)，
    且不低于调用方显式给出的 ``chunk_size``（作为下限，避免并发/状态文件失控）。
    """
    if total <= 0 or max_segments <= 0 or chunk_size <= 0:
        return chunk_size
    segments = (total + chunk_size - 1) // chunk_size
    if segments <= max_segments:
        return chunk_size
    return max(chunk_size, (total + max_segments - 1) // max_segments)


def file_digest(path: Path, algo: str) -> str:
    h = hashlib.new(algo)
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def hash_file(path: Path, algos: tuple[str, ...] = ("md5", "sha1")) -> dict[str, str]:
    """一次性计算多个哈希。"""
    hs = [hashlib.new(a) for a in algos]
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            for h in hs:
                h.update(chunk)
    return {a: h.hexdigest() for a, h in zip(algos, hs)}


def _backoff(attempt: int) -> float:
    return min(_MAX_BACKOFF, 0.5 * (2 ** (attempt - 1))) + random.uniform(0, 0.25)


class _Queue:
    """线程安全的 FIFO（带条件变量，支持线程提前退出）。"""

    def __init__(self) -> None:
        self._items: list[Segment] = []
        self._cond = threading.Condition()
        self._closed = False

    def put(self, seg: Segment) -> None:
        with self._cond:
            self._items.append(seg)
            self._cond.notify()

    def get(self) -> Segment | None:
        with self._cond:
            while not self._items and not self._closed:
                self._cond.wait()
            if self._items:
                return self._items.pop(0)
            return None

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()


class MultiThreadDownloader:
    """单文件多线程下载器。实例可复用；``threads``/``chunk_size`` 可按调用覆盖。"""

    def __init__(
        self,
        *,
        threads: int = 8,
        chunk_size: int = 8 * 1024 * 1024,
        max_segments: int = 64,
        retries: int = 3,
        timeout: float = 30.0,
        limiter: RateLimiter | None = None,
    ) -> None:
        if threads < 1:
            raise ValueError("threads 至少为 1")
        if chunk_size <= 0:
            raise ValueError("chunk_size 必须为正数")
        self.threads = threads
        self.chunk_size = chunk_size
        self.max_segments = max(0, max_segments)
        self.retries = max(0, retries)
        self.timeout = timeout
        self.limiter = limiter or RateLimiter(0)
        self._cancel = threading.Event()

    # ---------------------------------------------------------------- public
    def cancel(self) -> None:
        self._cancel.set()

    def download(
        self,
        url: str,
        dest: Path,
        *,
        expected_size: int | None = None,
        headers: dict[str, str] | None = None,
        expected_hash: HashSpec | None = None,
        threads: int | None = None,
        chunk_size: int | None = None,
        max_segments: int | None = None,
        user_agent: str | None = None,
        on_progress: ProgressHook = None,
    ) -> TransferResult:
        """将 ``url`` 下载到 ``dest``；对同一 ``dest`` 再次调用即断点续传。"""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        threads = max(1, threads or self.threads)
        chunk = chunk_size or self.chunk_size
        hdrs = self._base_headers(headers, user_agent)
        part_path = Path(str(dest) + PART_SUFFIX)
        state_path = Path(str(part_path) + STATE_SUFFIX)

        self._cancel.clear()
        total, range_ok = self._probe(url, hdrs, expected_size)

        cap = self.max_segments if max_segments is None else max_segments
        if cap and total > 0:
            chunk = adaptive_chunk(total, chunk, cap)

        if range_ok and total > 0:
            segments = self._load_or_create_state(state_path, part_path, url, total, chunk)
            with open(part_path, "r+b") as fh:
                fh.truncate(total)
            t0 = time.monotonic()
            self._run_segments(url, hdrs, part_path, state_path, segments, total, threads, on_progress, t0)
        else:
            t0 = time.monotonic()
            total = self._stream_single(url, hdrs, part_path, expected_size, on_progress)
        elapsed = time.monotonic() - t0

        actual_size = part_path.stat().st_size
        if expected_size and expected_size > 0 and actual_size != expected_size:
            part_path.unlink(missing_ok=True)
            state_path.unlink(missing_ok=True)
            raise TransferError(f"文件大小不符：期望 {expected_size}，实际 {actual_size}")

        verified = ""
        sha256 = file_digest(part_path, "sha256")
        if expected_hash:
            algo, expected = expected_hash
            actual = sha256 if algo.lower() == "sha256" else file_digest(part_path, algo)
            if actual.lower() != expected.lower():
                part_path.unlink(missing_ok=True)
                state_path.unlink(missing_ok=True)
                raise HashMismatchError(f"哈希校验失败：期望 {algo}={expected}，实际 {actual}")
            verified = f"{algo}:{expected}"

        os.replace(part_path, dest)
        state_path.unlink(missing_ok=True)
        return TransferResult(path=dest, size=actual_size, sha256=sha256, elapsed=max(elapsed, 1e-9),
                              hash_verified=verified)

    # --------------------------------------------------------------- helpers
    @staticmethod
    def _base_headers(headers: dict[str, str] | None, user_agent: str | None) -> dict[str, str]:
        hdrs = {"User-Agent": user_agent or DEFAULT_UA, "Accept-Encoding": "identity"}
        if headers:
            hdrs.update(headers)
        return hdrs

    def _probe(self, url: str, headers: dict[str, str], expected_size: int | None) -> tuple[int, bool]:
        """返回 (总大小, 是否支持 Range)。HEAD 失败时用 Range: bytes=0-0 探测。"""
        attempt = 0
        while True:
            attempt += 1
            try:
                req = urllib.request.Request(url, headers=headers, method="HEAD")
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    length = resp.headers.get("Content-Length")
                    size = int(length) if length and length.isdigit() else 0
                    accepts = "bytes" in (resp.headers.get("Accept-Ranges") or "").lower()
                    return size or int(expected_size or 0), accepts
            except urllib.error.HTTPError as exc:
                if exc.code in (405, 501, 403, 400):
                    return self._probe_range(url, headers, expected_size)
                if attempt <= self.retries and exc.code in (408, 429, 500, 502, 503, 504):
                    time.sleep(retry_after(exc.headers, _backoff(attempt)))
                    continue
                raise TransferError(f"探测文件失败：HTTP {exc.code}") from exc
            except (urllib.error.URLError, OSError) as exc:
                if attempt <= self.retries:
                    time.sleep(_backoff(attempt))
                    continue
                raise TransferError(f"探测文件失败：{exc}") from exc

    def _probe_range(self, url: str, headers: dict[str, str], expected_size: int | None) -> tuple[int, bool]:
        hdrs = dict(headers, Range="bytes=0-0")
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=hdrs), timeout=self.timeout) as resp:
                cr = resp.headers.get("Content-Range", "")
                if resp.status == 206 and "/" in cr:
                    total = cr.rsplit("/", 1)[1]
                    if total.isdigit():
                        return int(total), True
        except (urllib.error.URLError, OSError):
            pass
        return int(expected_size or 0), False

    def _load_or_create_state(
        self, state_path: Path, part_path: Path, url: str, size: int, chunk: int
    ) -> list[Segment]:
        if state_path.exists() and part_path.exists():
            try:
                data = json.loads(state_path.read_text("utf-8"))
                if (
                    isinstance(data, dict)
                    and data.get("url") == url
                    and data.get("size") == size
                    and data.get("chunk") == chunk
                ):
                    segs = [Segment(s["start"], s["end"], int(s.get("done", 0))) for s in data["segments"]]
                    # 防篡改/损坏：修正越界数据
                    for s in segs:
                        s.done = max(0, min(s.done, s.length))
                    if len(segs) == len(split_segments(size, chunk)):
                        if part_path.stat().st_size != size:
                            with open(part_path, "r+b") as fh:
                                fh.truncate(size)
                        return segs
            except (ValueError, KeyError, TypeError, OSError):
                pass
        segments = split_segments(size, chunk)
        self._save_state(state_path, url, size, chunk, segments)
        with open(part_path, "wb") as fh:
            fh.truncate(size)
        return segments

    @staticmethod
    def _save_state(state_path: Path, url: str, size: int, chunk: int, segments: list[Segment]) -> None:
        payload = {
            "version": 1,
            "url": url,
            "size": size,
            "chunk": chunk,
            "segments": [{"start": s.start, "end": s.end, "done": s.done} for s in segments],
            "updated_at": time.time(),
        }
        tmp = Path(str(state_path) + ".tmp")
        tmp.write_text(json.dumps(payload), "utf-8")
        os.replace(tmp, state_path)

    def _run_segments(
        self,
        url: str,
        headers: dict[str, str],
        part_path: Path,
        state_path: Path,
        segments: list[Segment],
        total: int,
        threads: int,
        on_progress: ProgressHook,
        t0: float,
    ) -> None:
        remaining = [s for s in segments if not s.finished]
        if not remaining:
            return
        lock = threading.Lock()
        queue = _Queue()
        for seg in remaining:
            queue.put(seg)
        queue.close()
        errors: list[BaseException] = []
        stop = threading.Event()
        initial_done = sum(s.done for s in segments)

        with open(part_path, "r+b") as out:

            def worker() -> None:
                while not stop.is_set():
                    seg = queue.get()
                    if seg is None:
                        return
                    try:
                        self._fetch_segment(url, headers, out, seg, lock, stop)
                    except BaseException as exc:  # noqa: BLE001 - 汇总后统一抛出
                        with lock:
                            errors.append(exc)
                        stop.set()
                        queue.close()
                        return

            workers = [threading.Thread(target=worker, name="cp-dl", daemon=True)
                       for _ in range(min(threads, len(remaining)))]
            for t in workers:
                t.start()

            last_report = 0.0
            checkpoint = 0.0
            while any(t.is_alive() for t in workers):
                for t in workers:
                    t.join(timeout=0.1)
                if self._cancel.is_set():
                    stop.set()
                    queue.close()
                now = time.monotonic()
                if now - last_report >= 0.25 and callable(on_progress):
                    last_report = now
                    with lock:
                        done = sum(s.done for s in segments)
                        finished = sum(1 for s in segments if s.finished)
                    on_progress(Transferred(total=total, done=done, segments_total=len(segments),
                                            segments_done=finished,
                                            speed=max(0.0, (done - initial_done) / max(now - t0, 1e-6))))
                if now - checkpoint >= 2.0:
                    checkpoint = now
                    with lock:
                        self._save_state(state_path, url, total, segments[0].length, segments)
            for t in workers:
                t.join()
            with lock:
                self._save_state(state_path, url, total, segments[0].length, segments)
                done = sum(s.done for s in segments)
                incomplete = [s for s in segments if not s.finished]

        if self._cancel.is_set() and not errors:
            raise TransferError("下载已取消")
        if errors:
            exc = errors[0]
            if isinstance(exc, (TransferError, NotFoundError)):
                raise exc
            raise TransferError(str(exc)) from exc
        if incomplete or done != total:
            raise TransferError(f"分片未全部完成（{done}/{total} 字节）")

    def _fetch_segment(
        self, url: str, headers: dict[str, str], out, seg: Segment, lock: threading.Lock, stop: threading.Event
    ) -> None:
        attempt = 0
        while not seg.finished:
            if stop.is_set() or self._cancel.is_set():
                return
            attempt += 1
            start = seg.start + seg.done
            hdrs = dict(headers, Range=f"bytes={start}-{seg.end}")
            try:
                req = urllib.request.Request(url, headers=hdrs)
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    if resp.status != 206:
                        raise TransferError(f"服务器未返回分片（HTTP {resp.status}）")
                    cr = resp.headers.get("Content-Range", "")
                    if cr and not cr.startswith(f"bytes {start}-"):
                        raise TransferError(f"服务器返回范围不符：期望 {start}-{seg.end}，实际 {cr}")
                    while not seg.finished:
                        if stop.is_set() or self._cancel.is_set():
                            return
                        data = resp.read(min(BLOCK, seg.remaining))
                        if not data:
                            break
                        self.limiter.acquire(len(data))
                        with lock:
                            if stop.is_set():
                                return
                            out.seek(seg.start + seg.done)
                            out.write(data)
                            out.flush()
                            seg.done += len(data)
                if not seg.finished:
                    raise TransferError(f"连接提前结束（段 {seg.start}-{seg.end} 剩余 {seg.remaining} 字节）")
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    raise TransferError(f"下载地址被拒绝（HTTP {exc.code}），请更新 Cookie 或稍后重试") from exc
                if exc.code == 416:
                    raise TransferError("请求范围无效（416），下载地址已失效，请重新获取") from exc
                if exc.code == 404:
                    raise NotFoundError("下载地址已失效（404）", status=404) from exc
                if attempt > self.retries:
                    raise TransferError(f"分片请求失败（HTTP {exc.code}）") from exc
                stop.wait(0.05)
                time.sleep(retry_after(exc.headers, _backoff(attempt)))
            except TransferError:
                if attempt > self.retries:
                    raise
                time.sleep(_backoff(attempt))
            except (urllib.error.URLError, OSError) as exc:
                if attempt > self.retries:
                    raise TransferError(f"分片下载失败：{exc}") from exc
                time.sleep(_backoff(attempt))

    def _stream_single(
        self, url: str, headers: dict[str, str], part_path: Path, expected_size: int | None, on_progress
    ) -> int:
        hdrs = {k: v for k, v in headers.items() if k.lower() != "range"}
        attempt = 0
        while True:
            attempt += 1
            part_path.unlink(missing_ok=True)
            try:
                req = urllib.request.Request(url, headers=hdrs)
                with urllib.request.urlopen(req, timeout=self.timeout) as resp, open(part_path, "wb") as fh:
                    length = resp.headers.get("Content-Length")
                    total = int(length) if length and length.isdigit() else int(expected_size or 0)
                    done = 0
                    last = 0.0
                    t0 = time.monotonic()
                    while True:
                        if self._cancel.is_set():
                            raise TransferError("下载已取消")
                        data = resp.read(BLOCK)
                        if not data:
                            break
                        self.limiter.acquire(len(data))
                        fh.write(data)
                        done += len(data)
                        now = time.monotonic()
                        if callable(on_progress) and now - last >= 0.25:
                            last = now
                            on_progress(Transferred(total=total or done, done=done, segments_total=1,
                                                    segments_done=0, speed=done / max(now - t0, 1e-6)))
                if expected_size and done < expected_size:
                    raise TransferError(f"连接中断：已下载 {done}/{expected_size} 字节")
                return int(expected_size or done)
            except TransferError:
                raise
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    raise TransferError(f"下载地址被拒绝（HTTP {exc.code}）") from exc
                if attempt > self.retries:
                    raise TransferError(f"下载失败：HTTP {exc.code}") from exc
                time.sleep(_backoff(attempt))
            except (urllib.error.URLError, OSError) as exc:
                if attempt > self.retries:
                    raise TransferError(f"下载失败：{exc}") from exc
                time.sleep(_backoff(attempt))
