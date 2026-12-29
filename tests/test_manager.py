"""任务存储与下载管理器端到端测试。"""

from __future__ import annotations

import time
from pathlib import Path

from cloudpull.config import AppConfig, ProviderConfig
from cloudpull.manager import DownloadManager
from cloudpull.models import RemoteEntry
from cloudpull.store import DONE, FAILED, SKIPPED, DownloadTask, TaskStore

from conftest import RangeServer, md5


def _wait_idle(mgr: DownloadManager, timeout: float = 20.0) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        pending = mgr.store.list(statuses=("pending", "running"))
        if not pending:
            return mgr.store.counts()
        time.sleep(0.1)
    raise AssertionError("队列未在超时内清空")


def _cfg(tmp_path: Path, **provider_options) -> AppConfig:
    cfg = AppConfig(
        download_dir=tmp_path / "dl",
        state_dir=tmp_path / "state",
        concurrency=4,
        chunk_size=64 * 1024,
        retries=1,
        verify_hashes=True,
    )
    cfg.providers["local"] = ProviderConfig(name="local", base_url=str(tmp_path / "remote"),
                                            concurrency=4, options=dict(provider_options))
    return cfg


# ------------------------------------------------------------------- store
def test_store_crud_and_dedup(tmp_path: Path):
    store = TaskStore(tmp_path / "t.db")
    t = store.add(DownloadTask(id=None, provider="local", remote_path="/a", dest="/d/a"))
    assert t.id is not None
    dup = store.add(DownloadTask(id=None, provider="local", remote_path="/a", dest="/d/a"))
    assert dup.id == t.id  # 唯一索引去重
    store.update(t.id, url="http://x", headers={"A": "b"})
    got = store.get(t.id)
    assert got.url == "http://x" and got.headers == {"A": "b"}
    store.set_status(t.id, DONE)
    assert store.counts() == {DONE: 1}
    t2 = store.add(DownloadTask(id=None, provider="local", remote_path="/b", dest="/d/b"))
    store.set_status(t2.id, FAILED, error="boom")
    assert store.reset_failed() == 1
    assert store.get(t2.id).status == "pending"
    store.set_status(t.id, "running")
    assert store.requeue_running() == 1
    assert store.clear() == 2
    store.close()


# ------------------------------------------------------------- end to end
def test_manager_downloads_remote_file(tmp_path: Path, payload: bytes):
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "file.bin").write_bytes(payload)
    cfg = _cfg(tmp_path)
    mgr = DownloadManager(cfg)
    try:
        events = []
        mgr.add_listener(events.append)
        mgr.start()
        mgr.enqueue_file("local", "/file.bin")
        counts = _wait_idle(mgr)
        assert counts.get(DONE) == 1
        out = cfg.download_dir / "file.bin"
        assert out.read_bytes() == payload
        assert any(e["type"] == "task.done" for e in events)
    finally:
        mgr.close()


def test_manager_recursive_dir_sync(tmp_path: Path, payload: bytes):
    remote = tmp_path / "remote" / "pack"
    (remote / "sub").mkdir(parents=True)
    (remote / "a.txt").write_bytes(b"aaa")
    (remote / "sub" / "b.bin").write_bytes(payload)
    cfg = _cfg(tmp_path)
    mgr = DownloadManager(cfg)
    try:
        mgr.start()
        tasks = mgr.enqueue_dir("local", "/pack", local_base=tmp_path / "out")
        assert len(tasks) == 2
        _wait_idle(mgr)
        assert (tmp_path / "out" / "a.txt").read_bytes() == b"aaa"
        assert (tmp_path / "out" / "sub" / "b.bin").read_bytes() == payload
    finally:
        mgr.close()


def test_sync_skips_up_to_date_and_downloads_missing(tmp_path: Path):
    remote = tmp_path / "remote" / "s"
    remote.mkdir(parents=True)
    (remote / "old.txt").write_bytes(b"12345")
    (remote / "new.txt").write_bytes(b"abc")
    out = tmp_path / "out"
    out.mkdir()
    (out / "old.txt").write_bytes(b"12345")
    cfg = _cfg(tmp_path)
    mgr = DownloadManager(cfg)
    try:
        dry = mgr.sync("local", "/s", local_base=out, dry_run=True)
        assert dry["planned"] == 1 and dry["counts"]["up_to_date"] == 1
        res = mgr.sync("local", "/s", local_base=out)
        assert res["enqueued"] == 1
        mgr.start()
        _wait_idle(mgr)
        assert (out / "new.txt").read_bytes() == b"abc"
    finally:
        mgr.close()


def test_manager_retries_failing_task(tmp_path: Path):
    cfg = _cfg(tmp_path)
    mgr = DownloadManager(cfg)
    try:
        mgr.start()
        # 不存在的远端文件 → 失败
        task = mgr._enqueue_entry("local", RemoteEntry("/missing.bin", "missing.bin", False, 10),
                                  tmp_path / "m.bin")
        _wait_idle(mgr)
        assert mgr.store.get(task.id).status == FAILED
        assert "不存在" in mgr.store.get(task.id).error
    finally:
        mgr.close()


def test_manager_requeue_running_on_start(tmp_path: Path):
    cfg = _cfg(tmp_path)
    store = TaskStore(cfg.state_dir / "tasks.db")
    t = store.add(DownloadTask(id=None, provider="local", remote_path="/z", dest="/z"))
    store.set_status(t.id, "running")
    mgr = DownloadManager(cfg, store=store)
    mgr.store.requeue_running()
    assert mgr.store.get(t.id).status == "pending"
    mgr.close()


def test_snapshot_shape(tmp_path: Path):
    cfg = _cfg(tmp_path)
    mgr = DownloadManager(cfg)
    try:
        snap = mgr.snapshot()
        assert {"tasks", "counts", "progress", "total_speed", "paused", "running"} <= set(snap)
        assert snap["paused"] is False  # 尚未 stop
    finally:
        mgr.close()


def test_execute_skips_existing_identical_file(tmp_path: Path, payload: bytes):
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "k.bin").write_bytes(payload)
    cfg = _cfg(tmp_path)
    mgr = DownloadManager(cfg)
    try:
        dest = cfg.download_dir / "k.bin"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
        mgr.start()
        mgr._enqueue_entry("local", RemoteEntry("/k.bin", "k.bin", False, len(payload),
                                                extra={"md5": md5(payload)}), dest)
        counts = _wait_idle(mgr)
        assert counts.get(SKIPPED) == 1
    finally:
        mgr.close()
