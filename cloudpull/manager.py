"""下载管理器：任务队列、并发调度、失败重试与进度汇总。

* 每个任务按网盘配置并发（``providers.<name>.concurrency``），网盘提供的
  直链若即将过期（夸克直链有效期约 4 小时）则在重试前重新解析；
* 任务状态持久化在 SQLite 中，进程重启后 ``resume()`` 会自动续跑；
* 提供 ``events()`` 事件流，供 CLI 进度条和 WebUI 的 SSE 使用。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .config import AppConfig
from .downloader import MultiThreadDownloader, Transferred
from .errors import AuthError, CloudPullError
from .models import CloudFile, RemoteEntry
from .providers import get_provider
from .providers.base import BaseProvider
from .ratelimit import RateLimiter
from .store import (
    ACTIVE_STATES,
    CANCELED,
    DONE,
    FAILED,
    PENDING,
    RUNNING,
    SKIPPED,
    DownloadTask,
    TaskStore,
)
from .sync import plan_sync, safe_local_path

log = logging.getLogger("cloudpull")

Listener = Callable[[dict], None]


@dataclass
class _Active:
    downloader: MultiThreadDownloader
    transferred: Transferred | None = None
    started: float = 0.0


class DownloadManager:
    def __init__(self, config: AppConfig, *, store: TaskStore | None = None) -> None:
        self.config = config
        self.store = store or TaskStore(config.state_dir / "tasks.db")
        self.config.download_dir.mkdir(parents=True, exist_ok=True)
        self._providers: dict[str, BaseProvider] = {}
        self._provider_lock = threading.Lock()
        self._limiters: dict[str, RateLimiter] = {}
        for name, pc in config.providers.items():
            rate = pc.speed_limit or config.global_speed_limit
            self._limiters[name] = RateLimiter(rate)
        self._active: dict[int, _Active] = {}
        self._active_lock = threading.Lock()
        self._workers: dict[str, threading.Thread] = {}
        self._run_flag = True
        self._listeners: list[Listener] = []
        self._listener_lock = threading.Lock()
        self._started_at = time.time()

    # ================================================================ lifecycle
    def start(self) -> None:
        """启动所有网盘的调度线程，并续跑未完成任务。"""
        self._run_flag = True
        self.store.requeue_running()
        for name in self._configured_names():
            self._ensure_worker(name)

    def stop(self, *, wait: bool = False, timeout: float = 5.0) -> None:
        self._run_flag = False
        with self._active_lock:
            for a in self._active.values():
                a.downloader.cancel()
        if wait:
            for t in list(self._workers.values()):
                t.join(timeout=timeout)
            self._workers.clear()

    def close(self) -> None:
        self.stop(wait=True)
        self.store.close()

    def _configured_names(self) -> list[str]:
        names = set(self.config.providers)
        names.update(t.provider for t in self.store.unfinished())
        return sorted(names)

    def _ensure_worker(self, provider_name: str) -> None:
        t = self._workers.get(provider_name)
        if t and t.is_alive():
            return
        worker = threading.Thread(target=self._worker_loop, args=(provider_name,),
                                  name=f"cp-worker-{provider_name}", daemon=True)
        self._workers[provider_name] = worker
        worker.start()

    def _provider(self, name: str) -> BaseProvider:
        with self._provider_lock:
            if name not in self._providers:
                pc = self.config.providers.get(name)
                if pc is None:
                    raise CloudPullError(f"未配置网盘 {name!r}，请先在 config.toml 中添加 providers.{name}")
                self._providers[name] = get_provider(pc, timeout=self.config.timeout,
                                                     retries=self.config.retries)
            return self._providers[name]

    def provider_config(self, name: str):
        return self.config.providers.get(name)

    @property
    def run_flag(self) -> bool:
        return self._run_flag

    # ================================================================== events
    def add_listener(self, fn: Listener) -> None:
        with self._listener_lock:
            self._listeners.append(fn)

    def remove_listener(self, fn: Listener) -> None:
        with self._listener_lock:
            if fn in self._listeners:
                self._listeners.remove(fn)

    def _emit(self, event: dict) -> None:
        event.setdefault("ts", time.time())
        with self._listener_lock:
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(event)
            except Exception:  # noqa: BLE001 - 监听器异常不影响下载
                log.debug("listener error", exc_info=True)

    # ================================================================ enqueueing
    def enqueue_file(self, provider: str, remote_path: str, *, local_path: Path | None = None) -> DownloadTask:
        """解析远端文件并入队。"""
        prov = self._provider(provider)
        entry = prov.stat(remote_path)
        if entry.is_dir:
            raise CloudPullError(f"{remote_path} 是目录，请使用 enqueue_dir/sync")
        dest = Path(local_path) if local_path else self.default_local_path(entry.path)
        return self._enqueue_entry(provider, entry, dest)

    def default_local_path(self, remote_path: str) -> Path:
        rel = remote_path.lstrip("/")
        return safe_local_path(self.config.download_dir, rel)

    def _enqueue_entry(self, provider: str, entry: RemoteEntry, dest: Path) -> DownloadTask:
        task = DownloadTask(
            id=None,
            provider=provider,
            remote_path=entry.path,
            dest=str(dest),
            size=entry.size,
            status=PENDING,
        )
        md5 = (entry.extra or {}).get("md5")
        sha1 = (entry.extra or {}).get("sha1")
        if md5:
            task.hash_type, task.hash_value = "md5", str(md5)
        elif sha1:
            task.hash_type, task.hash_value = "sha1", str(sha1)
        saved = self.store.add(task)
        self._emit({"type": "task.added", "task": saved.to_dict()})
        self._ensure_worker(provider)
        return saved

    def enqueue_dir(self, provider: str, remote_path: str, *, local_base: Path | None = None) -> list[DownloadTask]:
        """递归入队整个目录。"""
        prov = self._provider(provider)
        base = Path(local_base) if local_base else self.config.download_dir / remote_path.strip("/").split("/")[-1]
        tasks = []
        for entry in prov.walk(remote_path):
            rel = entry.path[len(remote_path.rstrip("/")):].lstrip("/") or entry.name
            dest = safe_local_path(base, rel)
            tasks.append(self._enqueue_entry(provider, entry, dest))
        return tasks

    def sync(
        self, provider: str, remote_path: str, *, local_base: Path | None = None, dry_run: bool = False
    ) -> dict:
        """对比远端/本地，增量入队未完成或不一致的文件。"""
        prov = self._provider(provider)
        base = Path(local_base) if local_base else self.config.download_dir / remote_path.strip("/").split("/")[-1]
        plan = plan_sync(prov, remote_path, base, verify_hashes=self.config.verify_hashes)
        added = []
        if not dry_run:
            for action in plan.to_download:
                added.append(self._enqueue_entry(provider, action.entry, action.local_path))
        summary = plan.summary()
        summary.update({"remote_base": remote_path, "local_base": str(base),
                        "planned": len(plan.to_download), "enqueued": len(added),
                        "tasks": [t.to_dict() for t in added]})
        return summary

    def add_url(self, url: str, dest: Path, *, provider: str = "direct", **_: object) -> DownloadTask:
        """直接下载一个 HTTP 直链。"""
        entry = RemoteEntry(path=url, name=Path(dest).name, is_dir=False)
        task = DownloadTask(id=None, provider="direct", remote_path=url, dest=str(dest),
                            status=PENDING, url=url)
        saved = self.store.add(task)
        self._emit({"type": "task.added", "task": saved.to_dict()})
        self._ensure_worker("direct")
        return saved

    # ================================================================= control
    def pause(self) -> None:
        self.stop()

    def resume(self) -> None:
        self.start()

    def retry_failed(self) -> int:
        n = self.store.reset_failed()
        for name in self._configured_names():
            self._ensure_worker(name)
        if n:
            self._emit({"type": "queue.changed", "requeued": n})
        return n

    def cancel_task(self, task_id: int) -> bool:
        with self._active_lock:
            active = self._active.get(task_id)
        if active:
            active.downloader.cancel()
            return True
        task = self.store.get(task_id)
        if task and task.status in ACTIVE_STATES:
            self.store.set_status(task_id, CANCELED, error="已取消")
            self._emit({"type": "task.updated", "task": self.store.get(task_id).to_dict()})
        return bool(task)

    def set_speed_limit(self, rate: int, provider: str | None = None) -> None:
        """运行期调整限速（字节/秒，0 = 不限）。"""
        for name, limiter in self._limiters.items():
            if provider is None or name == provider:
                limiter.update_rate(rate)

    # =========================================================================
    def _worker_loop(self, provider_name: str) -> None:
        while self._run_flag:
            try:
                tasks = self.store.list(statuses=(PENDING,), limit=1000)
                task = next((t for t in tasks if t.provider == provider_name), None)
                if task is None:
                    time.sleep(0.5)
                    continue
                self._run_task(task)
            except CloudPullError as exc:
                self._emit({"type": "error", "provider": provider_name, "message": str(exc)})
                time.sleep(1.0)
            except Exception as exc:  # noqa: BLE001
                log.exception("worker %s crashed", provider_name)
                self._emit({"type": "error", "provider": provider_name, "message": repr(exc)})
                time.sleep(1.0)

    def _run_task(self, task: DownloadTask) -> None:
        assert task.id is not None
        pc = self.config.providers.get(task.provider)
        retries = (pc.options.get("retries") if pc and "retries" in pc.options else None)
        retries = self.config.retries if retries is None else int(retries)
        attempts = 0
        while True:
            attempts += 1
            if not self._run_flag:
                # 暂停：保持 pending，下次启动继续
                return
            self.store.set_status(task.id, RUNNING, bump_attempts=True)
            self._emit({"type": "task.updated", "task": self.store.get(task.id).to_dict()})
            try:
                result = self._execute(task)
                self.store.update(task.id, status=DONE, downloaded=result.size, sha256=result.sha256,
                                  error="", url="")
                self._emit({"type": "task.done", "task": self.store.get(task.id).to_dict()})
                return
            except _Skipped as skip:
                self.store.update(task.id, status=SKIPPED, downloaded=skip.size, error="")
                self._emit({"type": "task.updated", "task": self.store.get(task.id).to_dict()})
                return
            except AuthError as exc:
                self._store_failed(task, str(exc))
                self._emit({"type": "auth_error", "provider": task.provider, "message": str(exc)})
                return
            except Exception as exc:  # noqa: BLE001
                log.warning("task %s failed (attempt %s): %s", task.id, attempts, exc)
                if attempts > retries:
                    self._store_failed(task, str(exc))
                    return
                delay = min(60.0, 2.0 ** (attempts - 1)) * (1 + 0.2 * attempts)
                self._emit({"type": "task.retry", "task_id": task.id, "attempt": attempts,
                            "delay": delay, "message": str(exc)})
                end = time.time() + delay
                while time.time() < end and self._run_flag:
                    time.sleep(0.25)
                # 直链可能过期：重试前清空已解析地址，强制刷新
                self.store.update(task.id, url="")

    def _store_failed(self, task: DownloadTask, message: str) -> None:
        self.store.set_status(task.id, FAILED, error=message)  # type: ignore[arg-type]
        self._emit({"type": "task.updated", "task": self.store.get(task.id).to_dict()})
        self._emit({"type": "task.failed", "task_id": task.id, "message": message})

    def _execute(self, task: DownloadTask):
        from .downloader import TransferResult, hash_file

        assert task.id is not None
        dest = Path(task.dest)
        size = task.size
        hash_spec: tuple[str, str] | None = None
        headers: dict[str, str] = dict(task.headers or {})
        url = task.url

        # 已经下载完成且哈希匹配 → 跳过
        if dest.exists() and size and dest.stat().st_size == size:
            if task.hash_type and task.hash_value and self.config.verify_hashes:
                if hash_file(dest, (task.hash_type,))[task.hash_type].lower() == task.hash_value.lower():
                    raise _Skipped(size)
            else:
                raise _Skipped(size)

        if not url:
            if task.provider == "direct":
                raise CloudPullError("直链任务缺少 URL")
            prov = self._provider(task.provider)
            entry = prov.stat(task.remote_path)
            if entry.size:
                size = entry.size
                self.store.update(task.id, size=size)
            cf: CloudFile = prov.resolve(entry)
            url = cf.url
            headers = cf.headers
            if cf.hash_type and cf.hash_value and not task.hash_type:
                task.hash_type, task.hash_value = cf.hash_type, cf.hash_value
                self.store.update(task.id, hash_type=cf.hash_type, hash_value=cf.hash_value)

        if task.hash_type and task.hash_value and self.config.verify_hashes:
            hash_spec = (task.hash_type, task.hash_value)

        pc = self.config.providers.get(task.provider)
        threads = pc.concurrency if pc else self.config.concurrency
        timeout = self.config.timeout
        retries = self.config.retries

        def on_progress(t: Transferred) -> None:
            with self._active_lock:
                a = self._active.get(task.id)  # type: ignore[arg-type]
                if a:
                    a.transferred = t
            self.store.update(task.id, downloaded=t.done)  # type: ignore[arg-type]
            self._emit({
                "type": "task.progress",
                "task_id": task.id,
                "downloaded": t.done,
                "total": t.total or size,
                "speed": round(t.speed, 1),
                "segments_done": t.segments_done,
                "segments_total": t.segments_total,
            })

        downloader = MultiThreadDownloader(
            threads=threads,
            chunk_size=self.config.chunk_size,
            retries=retries,
            timeout=timeout,
            limiter=self._limiters.get(task.provider),
        )
        with self._active_lock:
            self._active[task.id] = _Active(downloader=downloader, started=time.time())  # type: ignore[index]
        try:
            result: TransferResult = downloader.download(
                url,
                dest,
                expected_size=size or None,
                headers=headers,
                expected_hash=hash_spec,
                user_agent=pc.user_agent if pc else None,
                on_progress=on_progress,
            )
        finally:
            with self._active_lock:
                self._active.pop(task.id, None)  # type: ignore[arg-type]
        self._emit({"type": "task.progress", "task_id": task.id, "downloaded": result.size,
                    "total": result.size, "speed": round(result.speed, 1)})
        return result

    # ================================================================== status
    def snapshot(self) -> dict:
        """当前队列 + 实时速率的快照。"""
        tasks = self.store.list(limit=2000)
        counts = defaultdict(int)
        for t in tasks:
            counts[t.status] += 1
        progress = {}
        with self._active_lock:
            for tid, a in self._active.items():
                if a.transferred:
                    t = a.transferred
                    progress[tid] = {
                        "downloaded": t.done,
                        "total": t.total,
                        "speed": t.speed,
                        "ratio": t.ratio,
                        "eta": t.eta,
                        "segments_done": t.segments_done,
                        "segments_total": t.segments_total,
                    }
        total_speed = sum(p["speed"] for p in progress.values())
        return {
            "running": any(t.status == RUNNING for t in tasks),
            "paused": not self._run_flag,
            "counts": dict(counts),
            "total_speed": round(total_speed, 1),
            "progress": progress,
            "tasks": [t.to_dict() for t in tasks],
            "uptime": time.time() - self._started_at,
        }

    # ================================================================== asyncio
    async def events(self) -> "asyncio.AsyncIterator[dict]":
        """异步迭代器，配合 FastAPI/SSE 使用。"""
        queue: asyncio.Queue[dict] = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def push(event: dict) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, event)

        self.add_listener(push)
        try:
            while True:
                try:
                    yield await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield {"type": "ping", "ts": time.time()}
        finally:
            self.remove_listener(push)


class _Skipped(Exception):
    def __init__(self, size: int | None) -> None:
        super().__init__("skipped")
        self.size = int(size or 0)
