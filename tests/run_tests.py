"""零依赖测试运行器（环境无法安装 pytest 时使用）。

用法::

    cd cloudpull
    python tests/run_tests.py

提供 pytest 兼容的最小子集：``@pytest.fixture`` / ``@pytest.mark.parametrize`` /
``pytest.raises`` / ``pytest.skip``。有 pytest 时仍推荐 ``python -m pytest``。
"""

from __future__ import annotations

import contextlib
import inspect
import sys
import tempfile
import threading
import traceback
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
sys.path.insert(0, str(ROOT))

try:  # pragma: no cover - 有 pytest 时优先使用真实 pytest
    import pytest as _real_pytest

    raise SystemExit(_real_pytest.main(["-q", str(ROOT)]))
except ModuleNotFoundError:
    pass


class _Raises:
    def __init__(self, exc_type):
        self.exc_type = exc_type
        self.value = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            raise AssertionError(f"期望抛出 {self.exc_type.__name__}，但没有异常")
        if not issubclass(exc_type, self.exc_type):
            return False
        self.value = exc
        return True


class _FixtureMarker:
    def __init__(self, fn):
        self.fn = fn


class _Mark:
    @staticmethod
    def parametrize(name, values):
        def deco(fn):
            fn.__params__ = (name, values)
            return fn

        return deco

    @staticmethod
    def __getattr__(item):
        def deco(fn):
            return fn

        return deco


class _Skip(Exception):
    pass


stub = types.ModuleType("pytest")
stub.fixture = lambda fn=None, **kw: _FixtureMarker(fn) if fn else (lambda f: _FixtureMarker(f))
stub.mark = _Mark()
stub.raises = _Raises


def _skip(*a, **k):
    raise _Skip(*a)


stub.skip = _skip
sys.modules["pytest"] = stub

import conftest  # noqa: E402  提供 RangeServer 等夹具
import test_downloader  # noqa: E402
import test_manager  # noqa: E402
import test_providers  # noqa: E402

MODULES = [test_downloader, test_providers, test_manager]


def _fixtures() -> dict:
    fixtures = {}
    for holder in (conftest,) + tuple(MODULES):
        for name, obj in vars(holder).items():
            if isinstance(obj, _FixtureMarker):
                fixtures[name] = obj.fn
    return fixtures


import itertools  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
import stat  # noqa: E402

_TMP_ROOT = ROOT.parent / ".pytest_tmp"
_TMP_ROOT.mkdir(exist_ok=True)
os.environ.setdefault("TMP", str(_TMP_ROOT))
os.environ.setdefault("TEMP", str(_TMP_ROOT))

_TMP_COUNTER = itertools.count(1)


def _tmpdir() -> Path:
    """相当于 pytest 的 tmp_path 夹具目录（Windows 路径长度有限，用短名）。"""
    d = (_TMP_ROOT / f"t{next(_TMP_COUNTER)}").resolve()
    d.mkdir()
    return d


def _rmtree_force(path: Path) -> None:
    def onerror(func, p, exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass

    shutil.rmtree(path, onerror=onerror)


def main() -> int:
    fixtures = _fixtures()
    passed = failed = 0
    failures = []
    for mod in MODULES:
        for name, fn in sorted(vars(mod).items()):
            if not (name.startswith("test_") and callable(fn) and not isinstance(fn, _FixtureMarker)):
                continue
            param = getattr(fn, "__params__", None)
            cases = [(None, {param[0]: v}) for v in param[1]] if param else [(None, {})]
            for extra_label, extra in cases:
                label = f"{mod.__name__}.{name}" + (f"[{extra_label!r}]" if extra_label is not None else "")
                tmpdir = _tmpdir()
                try:
                    kwargs = {"tmp_path": tmpdir}
                    for pname in inspect.signature(fn).parameters:
                        if pname in kwargs or pname in extra:
                            continue
                        if pname in fixtures:
                            kwargs[pname] = fixtures[pname]()
                    kwargs.update(extra)
                    fn(**kwargs)
                    passed += 1
                    print(f"  PASS  {label}")
                except _Skip as exc:
                    print(f"  SKIP  {label}: {exc}")
                except BaseException:
                    failed += 1
                    failures.append((label, traceback.format_exc()))
                    print(f"  FAIL  {label}")
                finally:
                    _rmtree_force(tmpdir)
    if failures:
        print("\n" + "=" * 70)
        for label, tb in failures:
            print(f"\n--- {label} ---\n{tb}")
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
