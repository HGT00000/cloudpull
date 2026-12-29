"""递归同步：对比远端目录树与本地目录，生成下载任务。

同步规则：

* 远端文件在本地不存在，或本地大小不一致 → 入队下载；
* 本地文件大小一致且配置了 ``verify_hashes`` 且网盘提供哈希 → 抽样/全量校验，
  不一致则重新下载（哈希来自目录列表，无需解析直链）；
* ``dry_run`` 只输出计划不写任务。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .downloader import hash_file
from .models import RemoteEntry
from .providers.base import BaseProvider


@dataclass
class SyncAction:
    entry: RemoteEntry
    local_path: Path
    reason: str  # new / size_mismatch / hash_mismatch / up_to_date

    @property
    def needed(self) -> bool:
        return self.reason != "up_to_date"


@dataclass
class SyncPlan:
    remote_base: str
    local_base: Path
    actions: list[SyncAction] = field(default_factory=list)

    @property
    def to_download(self) -> list[SyncAction]:
        return [a for a in self.actions if a.needed]

    def summary(self) -> dict:
        counts: dict[str, int] = {}
        total_bytes = 0
        for a in self.actions:
            counts[a.reason] = counts.get(a.reason, 0) + 1
            if a.needed:
                total_bytes += a.entry.size
        return {"counts": counts, "bytes_to_download": total_bytes}


def safe_local_path(local_base: Path, relative: str) -> Path:
    """把远端相对路径映射到本地，并阻止 ``..`` 穿越。"""
    base = local_base.resolve()
    rel = relative.replace("\\", "/").lstrip("/")
    target = (base / rel).resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"远端路径越界：{relative}") from exc
    return target


def plan_sync(
    provider: BaseProvider,
    remote_path: str,
    local_base: Path,
    *,
    verify_hashes: bool = True,
) -> SyncPlan:
    """扫描远端并生成本地同步计划（不发起下载）。"""
    local_base = Path(local_base)
    files = provider.walk(remote_path)
    plan = SyncPlan(remote_base=remote_path, local_base=local_base)
    for entry in files:
        rel = entry.path[len(remote_path.rstrip("/")):].lstrip("/") or entry.name
        local_path = safe_local_path(local_base, rel)
        if not local_path.exists():
            plan.actions.append(SyncAction(entry, local_path, "new"))
            continue
        local_size = local_path.stat().st_size
        if entry.size and local_size != entry.size:
            plan.actions.append(SyncAction(entry, local_path, "size_mismatch"))
            continue
        if verify_hashes:
            expected = _entry_hash(entry)
            if expected:
                algo, value = expected
                try:
                    actual = hash_file(local_path, (algo,))[algo]
                except (OSError, ValueError):
                    actual = ""
                if actual and actual.lower() != value.lower():
                    plan.actions.append(SyncAction(entry, local_path, "hash_mismatch"))
                    continue
        plan.actions.append(SyncAction(entry, local_path, "up_to_date"))
    return plan


def _entry_hash(entry: RemoteEntry) -> tuple[str, str] | None:
    md5 = (entry.extra or {}).get("md5")
    if md5:
        return "md5", str(md5)
    sha1 = (entry.extra or {}).get("sha1")
    if sha1:
        return "sha1", str(sha1)
    return None
