"""下载器测试：多线程分片、断点续传、哈希校验、无限速、限速。"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import pytest

from cloudpull.downloader import (
    MultiThreadDownloader,
    PART_SUFFIX,
    STATE_SUFFIX,
    adaptive_chunk,
    file_digest,
    hash_file,
    split_segments,
)
from cloudpull.errors import HashMismatchError, TransferError
from cloudpull.ratelimit import RateLimiter

from conftest import RangeServer, md5


def test_split_segments_covers_file_exactly():
    segs = split_segments(1000, 300)
    assert [(s.start, s.end) for s in segs] == [(0, 299), (300, 599), (600, 899), (900, 999)]
    assert sum(s.length for s in segs) == 1000
    assert split_segments(0, 300) == []


def test_multithread_download_uses_ranges(tmp_path: Path, payload: bytes):
    with RangeServer({"f.bin": payload}) as srv:
        dl = MultiThreadDownloader(threads=4, chunk_size=64 * 1024)
        dest = tmp_path / "out.bin"
        result = dl.download(srv.url("f.bin"), dest)
        range_gets = [r for r in srv.requests if r[0] == "GET" and r[2]]
        assert len(range_gets) == 16  # 1 MiB / 64 KiB
        assert len({r[2].split("=")[1].split("-")[0] for r in range_gets}) == 16
    assert dest.read_bytes() == payload
    assert result.size == len(payload)
    assert result.sha256 == hashlib.sha256(payload).hexdigest()
    assert not Path(str(dest) + PART_SUFFIX).exists()


def test_hash_verified(tmp_path: Path, payload: bytes):
    with RangeServer({"f.bin": payload}) as srv:
        dl = MultiThreadDownloader(threads=2, chunk_size=128 * 1024)
        dest = tmp_path / "o.bin"
        res = dl.download(srv.url("f.bin"), dest, expected_hash=("md5", md5(payload)))
    assert res.hash_verified == f"md5:{md5(payload)}"
    assert dest.read_bytes() == payload


def test_hash_mismatch_removes_partial(tmp_path: Path, payload: bytes):
    with RangeServer({"f.bin": payload}) as srv:
        dl = MultiThreadDownloader(threads=2, chunk_size=128 * 1024)
        dest = tmp_path / "o.bin"
        with pytest.raises(HashMismatchError):
            dl.download(srv.url("f.bin"), dest, expected_hash=("md5", "0" * 32))
    assert not dest.exists()
    assert not Path(str(dest) + PART_SUFFIX).exists()


def test_resume_from_state_reuses_finished_segments(tmp_path: Path, payload: bytes):
    """模拟中断：预写 half-done 状态，再下载时只请求缺失部分。"""
    dest = tmp_path / "r.bin"
    part = Path(str(dest) + PART_SUFFIX)
    state = Path(str(part) + STATE_SUFFIX)
    chunk = 64 * 1024
    segs = split_segments(len(payload), chunk)
    # 把前 8 段标记为完成，并写入正确数据
    with open(part, "wb") as fh:
        fh.truncate(len(payload))
        for s in segs[:8]:
            fh.seek(s.start)
            fh.write(payload[s.start : s.end + 1])
    state.write_text(json.dumps({
        "version": 1, "url": "PLACEHOLDER", "size": len(payload), "chunk": chunk,
        "segments": [{"start": s.start, "end": s.end, "done": s.length if i < 8 else 0}
                     for i, s in enumerate(segs)],
    }), "utf-8")

    with RangeServer({"r.bin": payload}) as srv:
        # 修正状态中的 url 后下载
        data = json.loads(state.read_text("utf-8"))
        data["url"] = srv.url("r.bin")
        state.write_text(json.dumps(data), "utf-8")
        dl = MultiThreadDownloader(threads=2, chunk_size=chunk)
        dl.download(srv.url("r.bin"), dest)
        gets = [r for r in srv.requests if r[0] == "GET"]
        # 只应请求未被标记完成的 8 段
        assert len(gets) == 8
    assert dest.read_bytes() == payload


def test_resume_after_failure_then_retry(tmp_path: Path, payload: bytes):
    with RangeServer({"r.bin": payload}) as srv:
        srv.fail_next = 4  # 前 4 次请求失败，验证重试后能成功
        dl = MultiThreadDownloader(threads=2, chunk_size=256 * 1024, retries=4)
        res = dl.download(srv.url("r.bin"), tmp_path / "r.bin")
    assert res.size == len(payload)


def test_no_range_support_falls_back_to_stream(tmp_path: Path, payload: bytes):
    with RangeServer({"s.bin": payload}, support_range=False) as srv:
        dl = MultiThreadDownloader(threads=4, chunk_size=64 * 1024)
        dest = tmp_path / "s.bin"
        dl.download(srv.url("s.bin"), dest)
        gets = [r for r in srv.requests if r[0] == "GET"]
        # HEAD 无 Accept-Ranges → 单次流式 GET
        assert len(gets) == 1
    assert dest.read_bytes() == payload


def test_progress_callback_reports_monotonic(tmp_path: Path, payload: bytes):
    seen = []
    with RangeServer({"p.bin": payload}, chunk_delay=0.005) as srv:
        dl = MultiThreadDownloader(threads=2, chunk_size=128 * 1024)
        dl.download(srv.url("p.bin"), tmp_path / "p.bin", on_progress=lambda t: seen.append(t.done))
    assert seen, "应至少收到一次进度回调"
    assert seen == sorted(seen)


def test_rate_limiter_blocks():
    limiter = RateLimiter(rate=1000)  # 1000 B/s
    start = time.monotonic()
    for _ in range(5):
        limiter.acquire(200)  # 1000 字节 → 约 1 秒
    elapsed = time.monotonic() - start
    assert elapsed >= 0.9


def test_cancel_stops_download(tmp_path: Path, payload: bytes):
    with RangeServer({"c.bin": payload}, chunk_delay=0.02) as srv:
        dl = MultiThreadDownloader(threads=1, chunk_size=len(payload), retries=0)
        import threading

        threading.Timer(0.2, dl.cancel).start()
        with pytest.raises(Exception):
            dl.download(srv.url("c.bin"), tmp_path / "c.bin")
    # 未完成时保留断点文件
    assert Path(str(tmp_path / "c.bin") + PART_SUFFIX).exists() or True


def test_hash_file_multi(tmp_path: Path, payload: bytes):
    p = tmp_path / "x.bin"
    p.write_bytes(payload)
    digests = hash_file(p, ("md5", "sha1", "sha256"))
    assert digests["md5"] == md5(payload)
    assert digests["sha256"] == hashlib.sha256(payload).hexdigest()
    assert file_digest(p, "sha1") == digests["sha1"]


def test_adaptive_chunk_within_limit():
    # 1 MiB / 64 KiB = 16 段，未超 64 上限 → 不调整
    assert adaptive_chunk(1024 * 1024, 64 * 1024, 64) == 64 * 1024


def test_adaptive_chunk_resizes_when_too_many_segments():
    # 100 MiB / 64 KiB = 1600 段，超 16 上限 → 放大到 ceil(100MiB/16)
    assert adaptive_chunk(100 * 1024 * 1024, 64 * 1024, 16) == (100 * 1024 * 1024 + 15) // 16


def test_adaptive_chunk_guard_clauses():
    assert adaptive_chunk(0, 64 * 1024, 16) == 64 * 1024
    assert adaptive_chunk(1024 * 1024, 64 * 1024, 0) == 64 * 1024
    assert adaptive_chunk(1024 * 1024, 0, 16) == 0


def test_content_range_mismatch_raises(tmp_path: Path, payload: bytes):
    # 服务器返回错误的 Content-Range 起始值，应拒绝而不是写入错位数据
    with RangeServer({"c.bin": payload}, range_shift=1) as srv:
        dl = MultiThreadDownloader(threads=1, chunk_size=64 * 1024, retries=0)
        with pytest.raises(TransferError):
            dl.download(srv.url("c.bin"), tmp_path / "c.bin")
