"""数据模型。"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from typing import Any, Iterator

from .errors import ProviderError


@dataclass(frozen=True)
class RemoteEntry:
    """网盘中的一个条目（文件或目录）。"""

    path: str  # 规范化后的远端绝对路径，如 "/视频/2024/a.mp4"
    name: str
    is_dir: bool
    size: int = 0
    modified: str = ""  # ISO8601 字符串（若网盘提供）
    fid: str = ""  # 网盘内部 ID（可选，供供应商缓存）
    extra: dict[str, Any] = field(default_factory=dict, compare=False)

    @property
    def depth(self) -> int:
        return self.path.strip("/").count("/")


@dataclass(frozen=True)
class CloudFile:
    """一个待下载的文件及其可访问地址。"""

    entry: RemoteEntry
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    hash_type: str = ""  # md5 / sha1 / sha256 / ...
    hash_value: str = ""
    supports_range: bool = True


def normalize_remote_path(path: str) -> str:
    """把用户输入的远端路径规范化为以 '/' 开头、无尾随 '/' 的形式。"""
    if not path:
        return "/"
    path = path.replace("\\", "/")
    if not path.startswith("/"):
        path = "/" + path
    depth = 0
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if depth == 0:
                raise ProviderError(f"路径越界：{path}")
            depth -= 1
        else:
            depth += 1
    path = posixpath.normpath(path)
    return "/" if path in ("", "/") else path


def walk_tree(root: RemoteEntry, children_of) -> Iterator[RemoteEntry]:
    """深度优先遍历 ``children_of(dir_entry) -> list[RemoteEntry]`` 返回的目录树。"""
    stack = [root]
    while stack:
        entry = stack.pop()
        yield entry
        if entry.is_dir:
            children = children_of(entry)
            # 逆序入栈，保持稳定顺序
            stack.extend(reversed(children))
