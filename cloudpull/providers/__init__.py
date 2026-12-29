"""网盘适配器集合。导入本包即完成内置网盘注册。"""

from .base import BaseProvider, available_providers, get_provider, register_provider
from . import baidu, local, quark, webdav  # noqa: F401  触发注册

__all__ = ["BaseProvider", "available_providers", "get_provider", "register_provider"]
