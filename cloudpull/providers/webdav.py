"""WebDAV 后端（Nextcloud、坚果云、群晖、阿里云盘 WebDAV 桥接等）。"""

from __future__ import annotations

import base64
import xml.etree.ElementTree as ET
from urllib.parse import unquote, urljoin, urlparse

from ..errors import ConfigError, NotFoundError, ProviderError
from ..models import CloudFile, RemoteEntry
from .base import BaseProvider, register_provider

_NS = "{DAV:}"
PROPFIND_BODY = b"""<?xml version="1.0" encoding="utf-8"?>
<d:propfind xmlns:d="DAV:">
  <d:prop>
    <d:displayname/>
    <d:getcontentlength/>
    <d:getlastmodified/>
    <d:resourcetype/>
    <d:getcontenttype/>
  </d:prop>
</d:propfind>"""


@register_provider("webdav")
class WebDAVProvider(BaseProvider):
    """``base_url`` 填 WebDAV 根地址（如 https://dav.jianguoyun.com/dav/），
    ``options.username`` / ``options.password``（或 ``cookie`` 不用）。"""

    display_name = "WebDAV"

    def __init__(self, config, *, timeout: float = 30.0, retries: int = 3) -> None:
        super().__init__(config, timeout=timeout, retries=retries)
        if not config.base_url:
            raise ConfigError("webdav 后端需要配置 base_url，例如 https://dav.jianguoyun.com/dav/")
        self.base = config.base_url.rstrip("/") + "/"
        user = config.options.get("username", "")
        pwd = config.options.get("password", "")
        self.auth_header = ""
        if user:
            token = base64.b64encode(f"{user}:{pwd}".encode()).decode()
            self.auth_header = f"Basic {token}"

    def _headers(self) -> dict[str, str]:
        h = {"Accept": "application/xml"}
        if self.auth_header:
            h["Authorization"] = self.auth_header
        return h

    def _url(self, remote_path: str) -> str:
        return self.base + self.quote_path(remote_path)

    def _list(self, remote_path: str) -> list[RemoteEntry]:
        url = self._url(remote_path)
        status, body = self.request(
            url, method="PROPFIND", headers={**self._headers(), "Depth": "1"}, data=PROPFIND_BODY
        )
        if status == 404:
            raise NotFoundError(f"远端不存在：{remote_path}")
        try:
            root = ET.fromstring(body)
        except ET.ParseError as exc:
            raise ProviderError(f"WebDAV 返回了无法解析的 XML：{body[:200]!r}") from exc
        request_path = unquote(urlparse(url).path).rstrip("/")
        entries: list[RemoteEntry] = []
        for resp in root.findall(f"{_NS}response"):
            href = resp.findtext(f"{_NS}href") or ""
            p = unquote(urlparse(href).path).rstrip("/")
            if p == request_path:
                continue
            prop = resp.find(f"{_NS}propstat/{_NS}prop")
            if prop is None:
                continue
            is_dir = prop.find(f"{_NS}resourcetype/{_NS}collection") is not None
            name = p.rsplit("/", 1)[-1]
            size_text = prop.findtext(f"{_NS}getcontentlength") or "0"
            rel = p[len(request_path):].lstrip("/") if request_path else p.lstrip("/")
            if request_path and not p.startswith(request_path):
                # 部分服务端返回非本目录条目，使用 href 末段
                rel = name
            entries.append(
                RemoteEntry(
                    path="/" + rel,
                    name=prop.findtext(f"{_NS}displayname") or name,
                    is_dir=is_dir,
                    size=0 if is_dir else int(size_text or 0),
                    modified=prop.findtext(f"{_NS}getlastmodified") or "",
                    fid=p,
                    extra={"href": href, "url": href if "://" in href else urljoin(url, href)},
                )
            )
        return entries

    def stat(self, remote_path: str) -> RemoteEntry:
        if remote_path == "/":
            return RemoteEntry(path="/", name="", is_dir=True)
        url = self._url(remote_path)
        status, body = self.request(url, method="PROPFIND", headers={**self._headers(), "Depth": "0"},
                                    data=PROPFIND_BODY)
        if status == 404:
            raise NotFoundError(f"远端不存在：{remote_path}")
        try:
            root = ET.fromstring(body)
        except ET.ParseError as exc:
            raise ProviderError(f"WebDAV 返回了无法解析的 XML：{body[:200]!r}") from exc
        resp = root.find(f"{_NS}response")
        if resp is None:
            raise NotFoundError(f"远端不存在：{remote_path}")
        is_dir = resp.find(f"{_NS}propstat/{_NS}prop/{_NS}resourcetype/{_NS}collection") is not None
        name = remote_path.rstrip("/").rsplit("/", 1)[-1]
        size_text = resp.findtext(f"{_NS}propstat/{_NS}prop/{_NS}getcontentlength") or "0"
        return RemoteEntry(path=remote_path, name=name, is_dir=is_dir, size=0 if is_dir else int(size_text or 0))

    def _build_file(self, entry: RemoteEntry) -> CloudFile:
        url = self._url(entry.path)
        headers = {"Authorization": self.auth_header} if self.auth_header else {}
        return CloudFile(entry=entry, url=url, headers=headers)
