"""Provider 与配置测试：本地后端、WebDAV（模拟）、夸克/百度响应解析、路径规范化。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cloudpull.config import AppConfig, ProviderConfig, load_config
from cloudpull.errors import ConfigError, NotFoundError
from cloudpull.models import RemoteEntry, normalize_remote_path, walk_tree
from cloudpull.providers import available_providers, get_provider
from cloudpull.providers.base import BaseProvider, register_provider
from cloudpull.providers.local import LocalProvider
from cloudpull.sync import plan_sync, safe_local_path


# ---------------------------------------------------------------- path helpers
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("", "/"),
        ("/", "/"),
        ("a/b", "/a/b"),
        ("/a/b/", "/a/b"),
        ("a//b/../c", "/a/c"),
        ("\\x\\y", "/x/y"),
    ],
)
def test_normalize_remote_path(raw, expected):
    assert normalize_remote_path(raw) == expected


def test_safe_local_path_blocks_traversal(tmp_path: Path):
    with pytest.raises(ValueError):
        safe_local_path(tmp_path, "../evil.txt")
    assert safe_local_path(tmp_path, "a/b.txt").name == "b.txt"


def test_walk_tree_order():
    tree = {
        "/": [RemoteEntry("/a", "a", True), RemoteEntry("/b.txt", "b.txt", False)],
        "/a": [RemoteEntry("/a/c.txt", "c.txt", False)],
    }
    paths = [e.path for e in walk_tree(RemoteEntry("/", "", True), lambda d: tree[d.path])]
    assert paths == ["/", "/a", "/a/c.txt", "/b.txt"]


# ------------------------------------------------------------------ registry
def test_registry_contains_builtin_providers():
    assert {"quark", "baidu", "webdav", "local"} <= set(available_providers())


def test_get_unknown_provider():
    with pytest.raises(ConfigError):
        get_provider(ProviderConfig(name="nope"))


def test_register_custom_provider():
    @register_provider("dummy_test")
    class Dummy(BaseProvider):
        def _list(self, remote_path):
            return []

        def _build_file(self, entry):
            raise NotImplementedError

    try:
        p = get_provider(ProviderConfig(name="dummy_test"))
        assert isinstance(p, Dummy)
        assert p.list_dir("/x") == []
    finally:
        from cloudpull.providers.base import _Registry

        _Registry.pop("dummy_test", None)


# ------------------------------------------------------------------- local
def test_local_provider_lists_walks_and_resolves(tmp_path: Path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "x.txt").write_text("hello")
    (tmp_path / "b.bin").write_bytes(b"12345")
    p = LocalProvider(ProviderConfig(name="local", base_url=str(tmp_path)))
    names = sorted(e.name for e in p.list_dir("/"))
    assert names == ["a", "b.bin"]
    files = p.walk("/")
    assert sorted(f.path for f in files) == ["/a/x.txt", "/b.bin"]
    cf = p.resolve(files[-1] if files[-1].path == "/b.bin" else files[0])
    assert cf.url.startswith("file://")
    assert p.stat("/a").is_dir is True
    with pytest.raises(NotFoundError):
        p.stat("/missing")


def test_local_provider_blocks_escape(tmp_path: Path):
    p = LocalProvider(ProviderConfig(name="local", base_url=str(tmp_path)))
    from cloudpull.errors import ProviderError

    with pytest.raises(ProviderError):
        p.list_dir("/../../")


# ------------------------------------------------------------------ sync plan
def _make_tree(root: Path) -> None:
    (root / "d1").mkdir(parents=True)
    (root / "d1" / "same.txt").write_bytes(b"abc")
    (root / "d1" / "diff.txt").write_bytes(b"xx")
    (root / "new.txt").write_bytes(b"")


def test_plan_sync_detects_new_size_mismatch_and_hash(tmp_path: Path):
    remote = tmp_path / "remote"
    local = tmp_path / "local"
    _make_tree(remote)
    (local / "d1").mkdir(parents=True)
    (local / "d1" / "same.txt").write_bytes(b"abc")
    (local / "d1" / "diff.txt").write_bytes(b"longer-content")
    p = LocalProvider(ProviderConfig(name="local", base_url=str(remote)))
    plan = plan_sync(p, "/", local, verify_hashes=False)
    reasons = {a.entry.path: a.reason for a in plan.actions}
    assert reasons["/new.txt"] == "new"
    assert reasons["/d1/same.txt"] == "up_to_date"
    assert reasons["/d1/diff.txt"] == "size_mismatch"
    summary = plan.summary()
    assert summary["counts"]["new"] == 1


def test_plan_sync_hash_mismatch_when_size_equal(tmp_path: Path):
    import hashlib

    remote = tmp_path / "remote"
    local = tmp_path / "local"
    (remote / "f.txt").parent.mkdir(parents=True)
    (remote / "f.txt").write_bytes(b"abcd")
    (local).mkdir()
    (local / "f.txt").write_bytes(b"abXd")  # 同样 4 字节，内容不同

    p = LocalProvider(ProviderConfig(name="local", base_url=str(remote)))

    fake = [RemoteEntry("/f.txt", "f.txt", False, 4,
                        extra={"md5": hashlib.md5(b"abcd").hexdigest()})]
    p.list_dir = lambda path: fake if path == "/" else []
    plan = plan_sync(p, "/", local, verify_hashes=True)
    assert [a.reason for a in plan.actions] == ["hash_mismatch"]


# -------------------------------------------------------------------- config
def test_load_config_from_file(tmp_path: Path, monkeypatch):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        """
[app]
download_dir = "dl"
state_dir = "st"
concurrency = 3
retries = 1
chunk_size = 1024
verify_hashes = false

[providers.quark]
cookie = "a=1"
concurrency = 2
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("CLOUDPULL_CONCURRENCY", "9")
    cfg = load_config(cfg_path)
    assert cfg.concurrency == 9  # 环境变量优先
    assert cfg.download_dir == (tmp_path / "dl").resolve()
    assert cfg.chunk_size == 1024
    assert cfg.verify_hashes is False
    assert cfg.providers["quark"].cookie == "a=1"


def test_env_cookie_override(tmp_path: Path, monkeypatch):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("[providers.quark]\ncookie = ''\n", encoding="utf-8")
    monkeypatch.setenv("CLOUDPULL_QUARK_COOKIE", "env-cookie")
    cfg = load_config(cfg_path)
    assert cfg.providers["quark"].cookie == "env-cookie"


def test_missing_config_raises(tmp_path: Path):
    with pytest.raises(ConfigError):
        load_config(tmp_path / "nope.toml")


def test_invalid_concurrency(tmp_path: Path):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("[app]\nconcurrency = 0\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(cfg_path)


# --------------------------------------------------------------- providers
def test_quark_parses_list_and_builds_file(monkeypatch):
    from cloudpull.providers.quark import QuarkProvider

    p = QuarkProvider(ProviderConfig(name="quark", cookie="__puus=x"), timeout=1, retries=0)
    calls = []

    def fake_call(path, *, method="GET", params=None, body=None):
        calls.append((path, method, params, body))
        if path.endswith("file/sort"):
            return {"list": [
                {"file_name": "视频", "fid": "f_dir", "dir": True, "updated_at": 1700000000000},
                {"file_name": "a.mp4", "fid": "f_1", "dir": False, "size": 1234,
                 "sha1": "abc", "updated_at": 1700000000000},
            ], "_total": 2}
        if path.endswith("file/download"):
            return {"list": [{"fid": "f_1", "download_url": "https://cdn.example/a.mp4"}]}
        raise AssertionError(path)

    monkeypatch.setattr(p, "_call", fake_call)
    entries = p.list_dir("/")
    assert [e.name for e in entries] == ["视频", "a.mp4"]
    assert entries[0].is_dir and entries[1].size == 1234
    cf = p.resolve(entries[1])
    assert cf.url == "https://cdn.example/a.mp4"
    assert cf.hash_type == "sha1" and cf.hash_value == "abc"
    assert calls[-1][1] == "POST"
    assert calls[-1][3] == {"fids": ["f_1"]}


def test_quark_walk_uses_fid_cache(monkeypatch):
    from cloudpull.providers.quark import QuarkProvider

    p = QuarkProvider(ProviderConfig(name="quark", cookie="c"), timeout=1, retries=0)

    def fake_call(path, *, method="GET", params=None, body=None):
        if params["pdir_fid"] == "0":
            return {"list": [{"file_name": "d", "fid": "dir1", "dir": True}], "_total": 1}
        return {"list": [{"file_name": "x.bin", "fid": "f2", "dir": False, "size": 5}], "_total": 1}

    monkeypatch.setattr(p, "_call", fake_call)
    files = p.walk("/")
    assert [f.path for f in files] == ["/d/x.bin"]
    assert p.stat("/d").fid == "dir1"


def test_baidu_list_and_file(monkeypatch):
    from cloudpull.providers.baidu import BaiduProvider

    p = BaiduProvider(ProviderConfig(name="baidu", cookie="access_token=tok"), timeout=1, retries=0)

    def fake_call(path, method_name, **params):
        if method_name == "list":
            return {"errno": 0, "list": [
                {"server_filename": "dir1", "fs_id": 1, "isdir": 1},
                {"server_filename": "y.txt", "fs_id": 2, "isdir": 0, "size": 10, "md5": "AA" * 16},
            ]}
        if method_name == "filemetas":
            return {"errno": 0, "info": [{"fs_id": 2, "dlink": "https://d.pcs.baidu.com/file/2", "md5": "bb" * 16}]}
        raise AssertionError(method_name)

    monkeypatch.setattr(p, "_call", fake_call)
    entries = p.list_dir("/")
    assert [e.is_dir for e in entries] == [True, False]
    cf = p.resolve(entries[1])
    assert cf.url.startswith("https://d.pcs.baidu.com")
    assert cf.hash_type == "md5"
    assert cf.headers["User-Agent"] == "pan.baidu.com"


def test_baidu_requires_token():
    from cloudpull.providers.baidu import BaiduProvider

    with pytest.raises(ConfigError):
        BaiduProvider(ProviderConfig(name="baidu", cookie=""), timeout=1, retries=0)


def test_webdav_parses_multistatus(monkeypatch):
    from cloudpull.providers.webdav import WebDAVProvider

    pc = ProviderConfig(name="webdav", base_url="https://dav.example.com/dav/",
                        options={"username": "u", "password": "p"})
    p = WebDAVProvider(pc, timeout=1, retries=0)
    xml = b"""<?xml version="1.0"?>
<d:multistatus xmlns:d="DAV:">
  <d:response>
    <d:href>/dav/</d:href>
    <d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat>
  </d:response>
  <d:response>
    <d:href>/dav/sub/</d:href>
    <d:propstat><d:prop><d:displayname>sub</d:displayname>
      <d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat>
  </d:response>
  <d:response>
    <d:href>/dav/a%20b.txt</d:href>
    <d:propstat><d:prop><d:displayname>a b.txt</d:displayname>
      <d:getcontentlength>42</d:getcontentlength>
      <d:getlastmodified>Mon, 01 Jan 2024 00:00:00 GMT</d:getlastmodified>
      <d:resourcetype/></d:prop></d:propstat>
  </d:response>
</d:multistatus>"""

    def fake_request(url, **kwargs):
        assert kwargs["method"] == "PROPFIND"
        assert kwargs["headers"]["Depth"] == "1"
        assert kwargs["headers"]["Authorization"].startswith("Basic ")
        return 207, xml

    monkeypatch.setattr(p, "request", fake_request)
    entries = p.list_dir("/")
    names = sorted(e.name for e in entries)
    assert names == ["a b.txt", "sub"]
    file_entry = next(e for e in entries if not e.is_dir)
    assert file_entry.path == "/a b.txt"
    assert file_entry.size == 42
    cf = p.resolve(file_entry)
    assert cf.url == "https://dav.example.com/dav/a%20b.txt"


def test_webdav_requires_base_url():
    from cloudpull.providers.webdav import WebDAVProvider

    with pytest.raises(ConfigError):
        WebDAVProvider(ProviderConfig(name="webdav"), timeout=1, retries=0)
