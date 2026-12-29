"""夸克网盘后端。

夸克网盘没有公开的官方开放 API，本模块基于其网页端 HTTP 接口实现：

=================================  =========================================
接口                              说明
=================================  =========================================
``drive.quark.cn/1/clouddrive/file/sort``    列出目录
``drive.quark.cn/1/clouddrive/file/info/path``  单文件元数据
``drive.quark.cn/1/clouddrive/file/download``   获取下载直链（支持批量）
=================================  =========================================

认证方式：``cookie`` 配置项填浏览器中的完整 Cookie（必须包含
``__pus`` / ``__puus`` 等登录凭证）。接口若变化，用户可在配置文件
``providers.quark.options`` 中覆盖 ``base_url`` 与各路径。
"""

from __future__ import annotations

from datetime import datetime, timezone

from ..errors import AuthError, ConfigError, NotFoundError, ProviderError
from ..models import CloudFile, RemoteEntry
from .base import BaseProvider, register_provider

DEFAULT_BASE = "https://drive.quark.cn"
LIST_PATH = "/1/clouddrive/file/sort"
INFO_PATH = "/1/clouddrive/file/info/path"
DOWNLOAD_PATH = "/1/clouddrive/file/download"

# 夸克目录树中的“根”有固定 fid
ROOT_FID = "0"


def _iso(ts: int | float | str | None) -> str:
    if ts in (None, ""):
        return ""
    try:
        if isinstance(ts, str) and not ts.isdigit():
            return ts
        return datetime.fromtimestamp(int(ts) / 1000, tz=timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OverflowError, TypeError):
        return str(ts)


@register_provider("quark")
class QuarkProvider(BaseProvider):
    display_name = "夸克网盘"

    def __init__(self, config, *, timeout: float = 30.0, retries: int = 3) -> None:
        super().__init__(config, timeout=timeout, retries=retries)
        if not config.cookie:
            raise ConfigError(
                "夸克网盘需要配置 cookie（config.toml 中 providers.quark.cookie 或环境变量 "
                "CLOUDPULL_QUARK_COOKIE）"
            )
        self.cookie = config.cookie
        self.base = (config.options.get("base_url") or DEFAULT_BASE).rstrip("/")
        self.list_path = config.options.get("list_path", LIST_PATH)
        self.info_path = config.options.get("info_path", INFO_PATH)
        self.download_path = config.options.get("download_path", DOWNLOAD_PATH)
        self._fid_cache: dict[str, str] = {}

    # ------------------------------------------------------------ internals
    def _headers(self) -> dict[str, str]:
        return {
            "Cookie": self.cookie,
            "User-Agent": self.config.user_agent,
            "Referer": "https://pan.quark.cn/",
            "Origin": "https://pan.quark.cn",
            "Content-Type": "application/json",
        }

    def _call(self, path: str, *, method: str = "GET", params: dict | None = None, body: dict | None = None) -> dict:
        url = self.base + path
        try:
            data = self.request_json(url, method=method, headers=self._headers(), params=params, body=body)
        except ProviderError as exc:
            # 夸克在 code 31001 / 401 时表示登录失效
            if exc.status in (401, 403):
                raise AuthError("夸克 Cookie 失效，请重新获取", status=exc.status) from exc
            raise
        if not isinstance(data, dict):
            raise ProviderError("夸克接口返回格式异常")
        code = data.get("code")
        ok_codes = {0, 200, "0", "200", None}
        if code not in ok_codes:
            message = data.get("message") or data.get("msg") or data
            raise ProviderError(f"夸克接口错误 code={code}: {message}")
        return data.get("data") or {}

    def _get_fid(self, remote_path: str) -> str:
        if remote_path in ("/", ""):
            return ROOT_FID
        if remote_path in self._fid_cache:
            return self._fid_cache[remote_path]
        parent, _, name = remote_path.rpartition("/")
        for entry in self._list(parent or "/"):
            if entry.name == name:
                self._fid_cache[remote_path] = entry.fid
                return entry.fid
        raise NotFoundError(f"夸克：远端不存在 {remote_path}")

    # ------------------------------------------------------------ override
    def _list(self, remote_path: str) -> list[RemoteEntry]:
        fid = self._get_fid(remote_path)
        entries: list[RemoteEntry] = []
        page = 1
        parent_fid = fid
        while True:
            data = self._call(
                self.list_path,
                params={
                    "_page": page,
                    "_size": 200,
                    "_fetch_total": 1,
                    "_sort": "file_type:asc,updated_at:desc",
                    "_is_asc": 1,
                    "pdir_fid": parent_fid,
                },
            )
            items = data.get("list") or []
            for item in items:
                name = item.get("file_name", "")
                child_path = (remote_path.rstrip("/") + "/" + name) if remote_path != "/" else "/" + name
                is_dir = bool(item.get("dir", False))
                entry = RemoteEntry(
                    path=child_path,
                    name=name,
                    is_dir=is_dir,
                    size=int(item.get("size") or 0),
                    modified=_iso(item.get("updated_at")),
                    fid=str(item.get("fid", "")),
                    extra={k: item.get(k) for k in ("sha1", "md5", "pdir_fid", "file_type")},
                )
                entries.append(entry)
                self._fid_cache[child_path] = entry.fid
            total = int(data.get("_total") or 0)
            if not items or page * 200 >= total:
                break
            page += 1
        return entries

    def stat(self, remote_path: str) -> RemoteEntry:
        if remote_path == "/":
            return RemoteEntry(path="/", name="", is_dir=True)
        try:
            return super().stat(remote_path)
        except NotFoundError:
            pass
        data = self._call(self.info_path, params={"fid": self._get_fid(remote_path)})
        info = data.get("data") or {}
        if isinstance(info, list):
            info = info[0] if info else {}
        return RemoteEntry(
            path=remote_path,
            name=remote_path.rsplit("/", 1)[-1],
            is_dir=bool(info.get("dir", False)),
            size=int(info.get("size") or 0),
            modified=_iso(info.get("updated_at")),
            fid=self._get_fid(remote_path),
            extra={k: info.get(k) for k in ("sha1", "md5")},
        )

    def _build_file(self, entry: RemoteEntry) -> CloudFile:
        data = self._call(
            self.download_path,
            method="POST",
            body={"fids": [entry.fid or self._get_fid(entry.path)]},
        )
        items = (data.get("data") or {}).get("list") or data.get("list") or []
        if not items:
            raise ProviderError(f"夸克未返回下载地址：{entry.path}")
        item = items[0]
        url = item.get("download_url") or item.get("downloadUrl") or item.get("url")
        if not url:
            raise ProviderError(f"夸克下载地址缺失：{entry.path}")
        sha1 = item.get("sha1") or entry.extra.get("sha1") or ""
        return CloudFile(
            entry=entry,
            url=url,
            headers={"User-Agent": self.config.user_agent, "Referer": "https://pan.quark.cn/"},
            hash_type="sha1" if sha1 else "",
            hash_value=sha1,
        )
