"""异常层级。"""


class CloudPullError(Exception):
    """所有 cloudpull 异常的基类。"""


class ConfigError(CloudPullError):
    """配置文件或参数错误。"""


class ProviderError(CloudPullError):
    """网盘接口调用失败。"""

    def __init__(self, message: str, *, status: int | None = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


class AuthError(ProviderError):
    """登录态失效，需要重新登录 / 更新 Cookie。"""


class RateLimited(ProviderError):
    """被限流，调用方应退避重试。"""


class NotFoundError(ProviderError):
    """远端路径或文件不存在。"""


class TransferError(CloudPullError):
    """下载传输失败。"""


class HashMismatchError(TransferError):
    """下载完成后哈希校验不通过。"""
