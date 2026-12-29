"""cloudpull —— 多线程、断点续传的网盘资源拉取器。

支持后端：夸克网盘、百度网盘、WebDAV、本地目录。
"""

from .config import AppConfig, ProviderConfig, load_config
from .errors import (
    AuthError,
    CloudPullError,
    ProviderError,
    RateLimited,
    TransferError,
)
from .manager import DownloadManager
from .models import CloudFile, RemoteEntry
from .providers import get_provider, register_provider

__all__ = [
    "AppConfig",
    "AuthError",
    "CloudFile",
    "CloudPullError",
    "DownloadManager",
    "ProviderConfig",
    "ProviderError",
    "RateLimited",
    "RemoteEntry",
    "TransferError",
    "get_provider",
    "load_config",
    "register_provider",
]

__version__ = "0.1.0"
