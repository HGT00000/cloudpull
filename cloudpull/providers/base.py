"""Provider 抽象与注册表。

实现新网盘只需继承 :class:`BaseProvider` 并调用 :func:`register_provider`。
"""

from __future__ import annotations

import urllib.parse
from typing import Callable, Type

from ..config import ProviderConfig
from ..errors import ConfigError, NotFoundError
from ..models import CloudFile, RemoteEntry, normalize_remote_path, walk_tree
from .. import httpxutil

# 用于子类覆写：构造签名统一为 (config: ProviderConfig, timeout: float, retries: int)
_Registry: dict[str, Type["BaseProvider"]] = {}


def register_provider(name: str) -> Callable[[Type["BaseProvider"]], Type["BaseProvider"]]:
    def _dec(cls: Type["BaseProvider"]) -> Type["BaseProvider"]:
        cls.name = name
        _Registry[name.lower()] = cls
        return cls

    return _dec


def available_providers() -> list[str]:
    return sorted(_Registry)


def get_provider(config: ProviderConfig, *, timeout: float = 30.0, retries: int = 3) -> "BaseProvider":
    cls = _Registry.get(config.name.lower())
    if cls is None:
        raise ConfigError(f"未知网盘类型 {config.name!r}，可选：{', '.join(available_providers())}")
    return cls(config, timeout=timeout, retries=retries)


class BaseProvider:
    """所有网盘适配器的父类。

    子类必须实现 :meth:`_list` 与 :meth:`_build_file`，可选覆写 :meth:`resolve`。
    """

    name: str = "base"
    display_name: str = "Base"
    supports_range: bool = True

    def __init__(self, config: ProviderConfig, *, timeout: float = 30.0, retries: int = 3) -> None:
        self.config = config
        self.timeout = timeout
        self.retries = retries

    # -------------------------------------------------------------- public API
    def list_dir(self, remote_path: str) -> list[RemoteEntry]:
        """列出目录（非递归）。"""
        return self._list(normalize_remote_path(remote_path))

    def walk(self, remote_path: str, *, include_dirs: bool = False) -> list[RemoteEntry]:
        """递归展开目录树（BFS），只返回文件（``include_dirs`` 时可含目录）。"""
        root_path = normalize_remote_path(remote_path)
        root = self.stat(root_path)
        if not root.is_dir:
            return [root]
        result: list[RemoteEntry] = []
        for entry in walk_tree(root, lambda d: self._list(d.path)):
            if entry.path == root_path:
                if include_dirs:
                    result.append(entry)
                continue
            if entry.is_dir:
                if include_dirs:
                    result.append(entry)
                continue
            result.append(entry)
        return result

    def stat(self, remote_path: str) -> RemoteEntry:
        """获取单个条目的元数据。"""
        path = normalize_remote_path(remote_path)
        if path == "/":
            return RemoteEntry(path="/", name="", is_dir=True)
        parent, _, name = path.rpartition("/")
        for entry in self._list(parent or "/"):
            if entry.name == name:
                return entry
        raise NotFoundError(f"远端不存在：{path}")

    def resolve(self, entry: RemoteEntry) -> CloudFile:
        """把条目解析为可直接下载的 URL（以及哈希信息）。"""
        return self._build_file(entry)

    def resolve_many(self, entries: list[RemoteEntry]) -> list[CloudFile]:
        return [self.resolve(e) for e in entries]

    def join_remote(self, base: str, name: str) -> str:
        return normalize_remote_path(base + "/" + name)

    # ------------------------------------------------------------- to override
    def _list(self, remote_path: str) -> list[RemoteEntry]:
        raise NotImplementedError

    def _build_file(self, entry: RemoteEntry) -> CloudFile:
        raise NotImplementedError

    # ------------------------------------------------------------------ utils
    def request_json(self, url: str, **kwargs) -> dict:
        kwargs.setdefault("timeout", self.timeout)
        kwargs.setdefault("retries", self.retries)
        return httpxutil.request_json(url, **kwargs)

    def request(self, url: str, **kwargs) -> tuple[int, bytes]:
        kwargs.setdefault("timeout", self.timeout)
        kwargs.setdefault("retries", self.retries)
        return httpxutil.request(url, **kwargs)

    @staticmethod
    def quote_path(remote_path: str) -> str:
        """逐段 URL 编码远端路径。"""
        return "/".join(urllib.parse.quote(part) for part in remote_path.strip("/").split("/") if part)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<{type(self).__name__} name={self.name}>"
