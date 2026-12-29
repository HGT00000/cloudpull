"""配置读取：``config.toml`` + 环境变量覆盖。

配置优先级（高 → 低）：环境变量 > 配置文件 > 默认值。

配置文件示例（TOML）::

    [app]
    download_dir = "./downloads"
    state_dir = "./.cloudpull"
    concurrency = 8
    global_speed_limit = 0            # 字节/秒，0 表示不限速
    retries = 3
    timeout = 30
    chunk_size = 8388608
    verify_hashes = true

    [providers.quark]
    cookie = ""                        # 或环境变量 CLOUDPULL_QUARK_COOKIE
    concurrency = 8
    speed_limit = 0

    [providers.baidu]
    cookie = ""
    concurrency = 4
    speed_limit = 0
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .errors import ConfigError

try:  # Python 3.11+
    import tomllib as _toml
except ModuleNotFoundError:  # pragma: no cover - 3.10 回退
    _toml = None


DEFAULT_QUARK_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


@dataclass
class ProviderConfig:
    """单个网盘的配置。"""

    name: str
    cookie: str = ""
    concurrency: int = 8
    speed_limit: int = 0  # 字节/秒，0 = 不限
    user_agent: str = DEFAULT_QUARK_USER_AGENT
    base_url: str = ""
    options: dict = field(default_factory=dict)

    def merged(self, overrides: dict) -> "ProviderConfig":
        data = {
            "cookie": self.cookie,
            "concurrency": self.concurrency,
            "speed_limit": self.speed_limit,
            "user_agent": self.user_agent,
            "base_url": self.base_url,
            "options": dict(self.options),
        }
        for key, value in overrides.items():
            if value is not None:
                data[key] = value
        return ProviderConfig(name=self.name, **data)


@dataclass
class AppConfig:
    download_dir: Path = field(default_factory=lambda: Path("./downloads").resolve())
    state_dir: Path = field(default_factory=lambda: Path("./.cloudpull").resolve())
    concurrency: int = 8
    global_speed_limit: int = 0
    retries: int = 3
    timeout: float = 30.0
    chunk_size: int = 8 * 1024 * 1024
    verify_hashes: bool = True
    web_host: str = "127.0.0.1"
    web_port: int = 8765
    providers: dict[str, ProviderConfig] = field(default_factory=dict)


_ENV_PREFIX = "CLOUDPULL_"


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(_ENV_PREFIX + name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"环境变量 {_ENV_PREFIX}{name} 必须是整数：{raw!r}") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(_ENV_PREFIX + name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _read_toml(path: Path) -> dict:
    if not path.exists():
        return {}
    if _toml is None:
        raise ConfigError("当前 Python 版本低于 3.11，无法解析 TOML 配置文件；请设置 CLOUDPULL_CONFIG 为 JSON 或升级 Python。")
    with path.open("rb") as fh:
        try:
            return _toml.load(fh)
        except Exception as exc:  # tomllib.TOMLDecodeError
            raise ConfigError(f"配置文件 {path} 解析失败：{exc}") from exc


def _resolve_relative(base: Path, value: str) -> Path:
    p = Path(value).expanduser()
    return (p if p.is_absolute() else (base / p)).resolve()


def load_config(path: str | os.PathLike | None = None) -> AppConfig:
    """读取配置；``path`` 为 None 时依次尝试 ``$CLOUDPULL_CONFIG`` 与 ``./config.toml``。"""
    explicit = path or os.environ.get(_ENV_PREFIX + "CONFIG")
    base_dir = Path.cwd()
    raw: dict = {}
    if explicit:
        cfg_path = Path(explicit).expanduser().resolve()
        if not cfg_path.exists():
            raise ConfigError(f"配置文件不存在：{cfg_path}")
        raw = _read_toml(cfg_path)
        base_dir = cfg_path.parent
    else:
        for candidate in (base_dir / "config.toml", base_dir / "cloudpull.config.toml"):
            if candidate.exists():
                raw = _read_toml(candidate)
                break

    app = raw.get("app", {}) or {}
    cfg = AppConfig(
        download_dir=_resolve_relative(base_dir, app.get("download_dir", "./downloads")),
        state_dir=_resolve_relative(base_dir, app.get("state_dir", "./.cloudpull")),
        concurrency=int(app.get("concurrency", 8)),
        global_speed_limit=int(app.get("global_speed_limit", 0)),
        retries=int(app.get("retries", 3)),
        timeout=float(app.get("timeout", 30)),
        chunk_size=int(app.get("chunk_size", 8 * 1024 * 1024)),
        verify_hashes=bool(app.get("verify_hashes", True)),
        web_host=str(app.get("web_host", "127.0.0.1")),
        web_port=int(app.get("web_port", 8765)),
    )

    # 环境变量覆盖
    cfg.concurrency = _env_int("CONCURRENCY", cfg.concurrency)
    cfg.global_speed_limit = _env_int("SPEED_LIMIT", cfg.global_speed_limit)
    cfg.retries = _env_int("RETRIES", cfg.retries)
    cfg.verify_hashes = _env_bool("VERIFY_HASHES", cfg.verify_hashes)
    if os.environ.get(_ENV_PREFIX + "DOWNLOAD_DIR"):
        cfg.download_dir = _resolve_relative(base_dir, os.environ[_ENV_PREFIX + "DOWNLOAD_DIR"])
    if os.environ.get(_ENV_PREFIX + "STATE_DIR"):
        cfg.state_dir = _resolve_relative(base_dir, os.environ[_ENV_PREFIX + "STATE_DIR"])
    cfg.web_port = _env_int("WEB_PORT", cfg.web_port)
    if os.environ.get(_ENV_PREFIX + "WEB_HOST"):
        cfg.web_host = os.environ[_ENV_PREFIX + "WEB_HOST"]

    providers_raw = raw.get("providers", {}) or {}
    for name, pdata in providers_raw.items():
        pdata = pdata or {}
        pc = _provider_from_dict(name, pdata)
        env_cookie = os.environ.get(f"{_ENV_PREFIX}{name.upper()}_COOKIE")
        if env_cookie:
            pc.cookie = env_cookie
        cfg.providers[name] = pc

    _apply_provider_env_overrides(cfg)
    cfg.validate()
    return cfg


def _provider_from_dict(name: str, pdata: dict) -> ProviderConfig:
    known = {"cookie", "concurrency", "speed_limit", "user_agent", "base_url"}
    options = {k: v for k, v in pdata.items() if k not in known}
    return ProviderConfig(
        name=name,
        cookie=str(pdata.get("cookie", "") or ""),
        concurrency=int(pdata.get("concurrency", 8)),
        speed_limit=int(pdata.get("speed_limit", 0)),
        user_agent=str(pdata.get("user_agent", DEFAULT_QUARK_USER_AGENT)),
        base_url=str(pdata.get("base_url", "") or ""),
        options=options,
    )


def _apply_provider_env_overrides(cfg: AppConfig) -> None:
    """允许通过 ``CLOUDPULL_<PROVIDER>_<KEY>`` 覆盖任意网盘参数。"""
    for name in list(cfg.providers):
        pc = cfg.providers[name]
        prefix = f"{_ENV_PREFIX}{name.upper()}_"
        data = {"cookie": pc.cookie, "concurrency": pc.concurrency, "speed_limit": pc.speed_limit}
        for key in data:
            raw = os.environ.get(prefix + key.upper())
            if raw:
                data[key] = int(raw) if key != "cookie" else raw
        cfg.providers[name] = ProviderConfig(
            name=name,
            cookie=data["cookie"],
            concurrency=int(data["concurrency"]),
            speed_limit=int(data["speed_limit"]),
            user_agent=pc.user_agent,
            base_url=pc.base_url,
            options=pc.options,
        )


def _validate(self: AppConfig) -> None:
    config = self
    if config.concurrency < 1:
        raise ConfigError("app.concurrency 至少为 1")
    if config.retries < 0:
        raise ConfigError("app.retries 不能为负数")
    if config.chunk_size <= 0:
        raise ConfigError("app.chunk_size 必须为正数")
    if config.global_speed_limit < 0:
        raise ConfigError("app.global_speed_limit 不能为负数")
    for name, pc in config.providers.items():
        if pc.concurrency < 1:
            raise ConfigError(f"providers.{name}.concurrency 至少为 1")
        if pc.speed_limit < 0:
            raise ConfigError(f"providers.{name}.speed_limit 不能为负数")


AppConfig.validate = _validate  # type: ignore[attr-defined]
