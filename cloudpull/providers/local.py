"""本地目录后端：用于测试、校验流程或把本地挂载目录当作“网盘”使用。"""

from __future__ import annotations

import urllib.parse
from pathlib import Path

from ..errors import ConfigError, NotFoundError, ProviderError
from ..models import CloudFile, RemoteEntry
from .base import BaseProvider, register_provider


def _iso(ts: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


@register_provider("local")
class LocalProvider(BaseProvider):
    """以本地目录为根。``base_url`` 为相对路径；绝对路径直接使用。"""

    display_name = "本地目录"

    def __init__(self, config, *, timeout: float = 30.0, retries: int = 3) -> None:
        super().__init__(config, timeout=timeout, retries=retries)
        root = config.base_url or config.options.get("root") or "."
        self.root = Path(root).expanduser().resolve()

    def _abs(self, remote_path: str) -> Path:
        rel = remote_path.lstrip("/")
        target = (self.root / rel).resolve()
        try:
            target.relative_to(self.root)
        except ValueError as exc:
            raise ProviderError(f"路径越界：{remote_path}") from exc
        return target

    def _to_entry(self, path: Path) -> RemoteEntry:
        rel = path.relative_to(self.root).as_posix()
        st = path.stat()
        return RemoteEntry(
            path="/" + rel,
            name=path.name,
            is_dir=path.is_dir(),
            size=0 if path.is_dir() else st.st_size,
            modified=_iso(st.st_mtime),
            fid=str(st.st_ino),
        )

    def _list(self, remote_path: str) -> list[RemoteEntry]:
        target = self._abs(remote_path)
        if not target.exists():
            raise NotFoundError(f"远端不存在：{remote_path}")
        if not target.is_dir():
            raise ProviderError(f"不是目录：{remote_path}")
        entries = [self._to_entry(p) for p in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name))]
        return entries

    def stat(self, remote_path: str) -> RemoteEntry:
        if remote_path == "/":
            return RemoteEntry(path="/", name=self.root.name, is_dir=True)
        target = self._abs(remote_path)
        if not target.exists():
            raise NotFoundError(f"远端不存在：{remote_path}")
        return self._to_entry(target)

    def _build_file(self, entry: RemoteEntry) -> CloudFile:
        target = self._abs(entry.path)
        return CloudFile(entry=entry, url=target.as_uri(), supports_range=True)

    def _build_file_from_url(self, url: str) -> str:  # 便于测试
        return urllib.parse.unquote(url)
