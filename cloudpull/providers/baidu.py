"""百度网盘后端。

百度网盘开放平台（https://pan.baidu.com/union）要求应用通过 OAuth 获得
``access_token``，并以 ``access_token`` 调用：

===================================  ====================================
接口                                 说明
===================================  ====================================
``/rest/2.0/xpan/file?method=list``           列出目录
``/rest/2.0/xpan/multimedia?method=filemetas`` 获取文件元数据（含 md5）
``/rest/2.0/xpan/multimedia?method=filemetas&dlink=1`` 获取下载直链
===================================  ====================================

最终下载时还需带上 ``User-Agent: pan.baidu.com``（dlink 会校验 UA）。
配置：``options.access_token``（或环境变量 ``CLOUDPULL_BAIDU_COOKIE`` 填入
``access_token=...``）。也可通过 ``options.cookie`` 使用网页端 Cookie 的
``BDUSS``（能力受限，仅作兼容）。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from ..errors import AuthError, ConfigError, NotFoundError, ProviderError
from ..models import CloudFile, RemoteEntry, normalize_remote_path
from .base import BaseProvider, register_provider

DEFAULT_BASE = "https://pan.baidu.com"
DOWNLOAD_UA = "pan.baidu.com"
# dlink 下载时既校验 UA 也校验 Referer（参考 BaiduPCS-Go 的下载请求头）
DOWNLOAD_HEADERS = {"User-Agent": DOWNLOAD_UA, "Referer": "https://pan.baidu.com/"}


def _parse_token(raw: str) -> str:
    if not raw:
        return ""
    m = re.search(r"access_token=([^;&\s]+)", raw)
    return m.group(1) if m else raw.strip()


def _iso(ts) -> str:
    if ts in (None, "", 0):
        return ""
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OverflowError, TypeError):
        return str(ts)


@register_provider("baidu")
class BaiduProvider(BaseProvider):
    display_name = "百度网盘"

    def __init__(self, config, *, timeout: float = 30.0, retries: int = 3) -> None:
        super().__init__(config, timeout=timeout, retries=retries)
        self.base = (config.options.get("base_url") or config.base_url or DEFAULT_BASE).rstrip("/")
        token = _parse_token(config.options.get("access_token", "") or config.cookie)
        if not token:
            raise ConfigError(
                "百度网盘需要配置 access_token（config.toml 中 providers.baidu.access_token，"
                "或环境变量 CLOUDPULL_BAIDU_COOKIE=access_token=xxx）"
            )
        self.access_token = token
        self.api_path = config.options.get("api_path", "/rest/2.0/xpan/file")
        self.meta_path = config.options.get("filemetas_path", "/rest/2.0/xpan/multimedia")
        self._direct_links: dict[str, tuple[str, dict[str, str]]] = {}

    # ------------------------------------------------------------ internals
    def _call(self, path: str, method_name: str, **params) -> dict:
        q = {"method": method_name, "access_token": self.access_token, "app_id": params.pop("app_id", "")}
        q.update({k: v for k, v in params.items() if v is not None})
        data = self.request_json(
            self.base + path,
            params=q,
            headers={"User-Agent": DOWNLOAD_UA, "Accept": "application/json"},
        )
        errno = data.get("errno", 0)
        if errno in (-6, 111, 110):
            raise AuthError(f"百度 access_token 失效（errno={errno}），请重新授权")
        if errno not in (0, None):
            raise ProviderError(f"百度接口错误 errno={errno}: {data.get('request_id') or data}")
        return data

    # ------------------------------------------------------------ override
    def _list(self, remote_path: str) -> list[RemoteEntry]:
        entries: list[RemoteEntry] = []
        start = 0
        while True:
            data = self._call(
                self.api_path,
                "list",
                dir=normalize_remote_path(remote_path),
                start=start,
                limit=1000,
                order="name",
                web=1,
            )
            items = data.get("list") or []
            batch: list[RemoteEntry] = []
            for item in items:
                name = item.get("server_filename", "")
                child = (remote_path.rstrip("/") + "/" + name) if remote_path != "/" else "/" + name
                is_dir = int(item.get("isdir") or 0) == 1
                md5 = item.get("md5") or ""
                batch.append(
                    RemoteEntry(
                        path=child,
                        name=name,
                        is_dir=is_dir,
                        size=int(item.get("size") or 0),
                        modified=_iso(item.get("server_mtime")),
                        fid=str(item.get("fs_id", "")),
                        extra={"md5": md5.lower(), "category": item.get("category", "")},
                    )
                )
                # 目录列表接口会下发 dlink，缓存以减少一次请求
                dlink = item.get("dlink")
                if dlink and not is_dir:
                    self._direct_links[str(item.get("fs_id"))] = (
                        dlink,
                        dict(DOWNLOAD_HEADERS),
                    )
            entries.extend(batch)
            if not items or len(items) < 1000:
                break
            start += len(items)
        return entries

    def _metas(self, fs_id: str) -> dict:
        data = self._call(self.meta_path, "filemetas", fsids=f"[{fs_id}]", dlink=1, thumb=0, extra=1)
        info = data.get("info") or data.get("list") or []
        if isinstance(info, dict):
            info = info.get("list") or []
        if not info:
            raise NotFoundError(f"百度：文件不存在 fs_id={fs_id}")
        return info[0]

    def _build_file(self, entry: RemoteEntry) -> CloudFile:
        fs_id = entry.fid
        if not fs_id:
            parent = entry.path.rpartition("/")[0] or "/"
            for e in self._list(parent):
                if e.name == entry.name:
                    fs_id = e.fid
                    break
        if not fs_id:
            raise NotFoundError(f"百度：查不到 fs_id {entry.path}")
        cached = self._direct_links.get(fs_id)
        md5 = entry.extra.get("md5", "")
        if cached:
            url, headers = cached
        else:
            meta = self._metas(fs_id)
            url = meta.get("dlink") or meta.get("dlink_https") or ""
            md5 = (meta.get("md5") or md5).lower()
            headers = dict(DOWNLOAD_HEADERS)
            if url:
                self._direct_links[fs_id] = (url, headers)
        if not url:
            raise ProviderError(
                f"百度未返回下载直链：{entry.path}（可能超出普通会员/大文件下载权限）"
            )
        return CloudFile(entry=entry, url=url, headers=headers, hash_type="md5" if md5 else "",
                         hash_value=md5)
