"""HTTP 小工具：基于标准库 ``urllib``，带超时、重试与限流钩子。"""

from __future__ import annotations

import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from typing import Iterable, Mapping

from .errors import AuthError, NotFoundError, ProviderError, RateLimited

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

_RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}


def build_url(base: str, params: Mapping[str, object] | None = None) -> str:
    if not params:
        return base
    clean = {k: str(v) for k, v in params.items() if v is not None}
    sep = "&" if "?" in base else "?"
    return base + sep + urllib.parse.urlencode(clean)


def request(
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 30.0,
    retries: int = 3,
) -> tuple[int, bytes]:
    """发起请求并返回 ``(status, body)``；4xx/5xx 转为异常，可重试的错误自动退避。"""
    hdrs = {"User-Agent": DEFAULT_UA}
    if headers:
        hdrs.update(headers)
    attempt = 0
    while True:
        attempt += 1
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            body = exc.read() if exc.fp is not None else b""
            text = body.decode("utf-8", "replace") if body else ""
            if exc.code in (401, 403):
                raise AuthError(
                    f"接口返回 {exc.code}，登录态可能失效：{text[:200]}", status=exc.code, body=text
                ) from exc
            if exc.code == 404:
                raise NotFoundError(f"资源不存在（404）：{url}", status=404, body=text) from exc
            if exc.code in _RETRY_STATUS and attempt <= retries:
                time.sleep(retry_after(exc.headers, _backoff(attempt)))
                continue
            if exc.code == 429:
                raise RateLimited(f"被限流（429）：{text[:200]}", status=429, body=text) from exc
            raise ProviderError(f"接口返回 {exc.code}：{text[:200]}", status=exc.code, body=text) from exc
        except (urllib.error.URLError, HTTPException, TimeoutError) as exc:
            if attempt <= retries:
                time.sleep(_backoff(attempt))
                continue
            raise ProviderError(f"网络错误：{exc}") from exc


def _backoff(attempt: int) -> float:
    return min(8.0, 0.5 * (2 ** (attempt - 1))) + random.uniform(0, 0.25)


def retry_after(headers, fallback: float) -> float:
    """从响应头解析 ``Retry-After``（秒数或 HTTP 日期），解析失败返回 ``fallback``。

    参考 requests/httpx 对 429/503 的退避策略：优先尊重服务端给的等待时长。
    """
    if not headers:
        return fallback
    raw = headers.get("Retry-After")
    if raw is None:
        return fallback
    raw = str(raw).strip()
    if raw.isdigit():
        try:
            return max(0.0, float(raw))
        except ValueError:
            return fallback
    try:
        dt = parsedate_to_datetime(raw)
    except (ValueError, TypeError, OverflowError):
        return fallback
    if dt is None:
        return fallback
    return max(0.0, dt.timestamp() - time.time())


def request_json(
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, object] | None = None,
    body: Mapping[str, object] | None = None,
    timeout: float = 30.0,
    retries: int = 3,
) -> dict:
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    status, raw = request(
        build_url(url, params),
        method=method,
        headers=hdrs,
        data=data,
        timeout=timeout,
        retries=retries,
    )
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProviderError(f"接口返回了非 JSON 内容（HTTP {status}）：{raw[:200]!r}") from exc


def iter_header_pairs(raw_headers: Iterable[str]) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for line in raw_headers:
        if ":" in line:
            k, v = line.split(":", 1)
            pairs[k.strip().lower()] = v.strip()
    return pairs
