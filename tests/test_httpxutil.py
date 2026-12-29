"""httpxutil 测试：Retry-After 响应头解析。"""

from __future__ import annotations

import time
from email.utils import formatdate

from cloudpull.httpxutil import retry_after


def test_retry_after_seconds():
    assert retry_after({"Retry-After": "5"}, 1.0) == 5.0


def test_retry_after_zero():
    assert retry_after({"Retry-After": "0"}, 1.0) == 0.0


def test_retry_after_missing_header_falls_back():
    assert retry_after({}, 2.5) == 2.5
    assert retry_after(None, 3.0) == 3.0


def test_retry_after_unparseable_falls_back():
    assert retry_after({"Retry-After": "not-a-number"}, 4.0) == 4.0


def test_retry_after_http_date():
    future = time.time() + 10
    result = retry_after({"Retry-After": formatdate(future, usegmt=True)}, 1.0)
    assert 5.0 <= result <= 15.0


def test_retry_after_past_date_returns_zero():
    past = time.time() - 10
    assert retry_after({"Retry-After": formatdate(past, usegmt=True)}, 5.0) == 0.0
