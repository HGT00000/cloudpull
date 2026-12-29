# cloudpull ☁️

> 多线程、断点续传、可自动调取网盘资源的开源拉取器 —— 夸克网盘 / 百度网盘 / WebDAV / 本地目录。

纯 **Python 标准库**实现，**零第三方运行时依赖**（Python ≥ 3.10），一条命令即可部署。

```bash
pip install -e ./cloudpull          # 安装（注册 cloudpull 命令）
cp cloudpull/cloudpull/config.example.toml config.toml   # 或 cloudpull init
cloudpull web                       # 打开 http://127.0.0.1:8765
```

> 📖 完整使用说明（安装 / 命令 / 配置 / 网盘接入 / 工作流 / 故障排查）见 **[docs/quickstart.md](./docs/quickstart.md)**。

## ✨ 功能

| 能力 | 说明 |
|---|---|
| **多线程分片下载** | 文件按 `chunk_size` 切分，多线程并发 `Range` 请求，并发数可按网盘单独配置 |
| **断点续传** | 每段进度写入 `<file>.cppart.cpstate`，进程崩溃/断网后重跑只补缺失分片 |
| **下载队列持久化** | 任务库存放于 SQLite，重启后 `cloudpull run` 自动续跑 |
| **失败重试** | 指数退避重试；重试前自动重新解析直链（防止夸克等直链过期） |
| **限速** | 全局或按网盘设置字节/秒上限，运行期可动态调整 |
| **哈希校验** | 使用网盘下发的 md5 / sha1 校验，不通过自动删除并重试 |
| **目录递归批量拉取** | `--recursive` 展开整个目录树 |
| **增量同步** | `sync` 对比远端与本地，只下载缺失 / 大小不符 / 哈希不符的文件 |
| **WebUI + CLI** | 浏览器中浏览网盘、一键下载、实时进度（SSE）；命令行全部能力 |

## 🧭 命令一览

```bash
cloudpull providers                                  # 查看支持的网盘
cloudpull ls quark /视频                             # 列出目录
cloudpull tree quark /备份                            # 递归列出文件
cloudpull pull quark /视频/xxx.mp4 -o D:/media -f     # 下载单文件（前台等待）
cloudpull pull quark /视频 -r -o D:/media             # 递归下载整个目录
cloudpull sync baidu /资料 -o D:/资料 --dry-run       # 增量同步（先预演）
cloudpull sync baidu /资料 -o D:/资料 -f              # 执行同步
cloudpull queue                                      # 查看队列与实时进度
cloudpull run                                        # 后台调度器，自动续跑未完成任务
cloudpull retry                                      # 重试失败任务
cloudpull pull quark /x.mp4 --speed-limit 5M --concurrency 16   # 临时改并发/限速
cloudpull web --port 9000                            # WebUI
```

## ⚙️ 配置

`config.toml`（所有键均可被环境变量覆盖，如 `CLOUDPULL_CONCURRENCY=16`）：

```toml
[app]
download_dir = "./downloads"
concurrency = 8
global_speed_limit = 0     # 字节/秒，0 不限
retries = 3
chunk_size = 8388608

[providers.quark]
cookie = "…"               # 或 CLOUDPULL_QUARK_COOKIE
concurrency = 8

[providers.baidu]
access_token = "…"         # 或 CLOUDPULL_BAIDU_COOKIE=access_token=xxx
concurrency = 4
```

### 夸克网盘
夸克没有公开的官方开放 API，本项目调用其网页端接口（实现于
[`providers/quark.py`](./cloudpull/cloudpull/providers/quark.py)）：

1. 浏览器登录 [pan.quark.cn](https://pan.quark.cn)；
2. F12 → 网络 → 任选一个请求 → 复制完整 **Cookie** 请求头；
3. 填入 `providers.quark.cookie` 或 `CLOUDPULL_QUARK_COOKIE`。

接口若调整，可覆盖 `list_path` / `info_path` / `download_path` / `base_url`。

### 百度网盘
使用百度网盘开放平台接口（`filemetas` 返回 **dlink 直链 + md5**）：

1. 在 [百度网盘开放平台](https://pan.baidu.com/union) 创建应用，申请「文件列表 / 获取文件信息」权限；
2. 完成 OAuth 授权拿到 `access_token`；
3. 填入 `providers.baidu.access_token`。

> 说明：百度对**非会员及大文件**的 dlink 下载有限制，超限时会返回错误（程序会明确提示）。
> 百度直链必须携带 `User-Agent: pan.baidu.com`，已内置。

### WebDAV / 本地目录
`webdav` 可对接坚果云、Nextcloud、群晖等；`local` 后端便于测试或把挂载目录当网盘使用。

## 🖥️ WebUI

```
cloudpull web
→ http://127.0.0.1:8765
```

左侧浏览网盘（面包屑导航）、一键下载文件或整个目录；右侧实时队列（SSE 推送进度、
分片完成数、速率、剩余时间），支持暂停 / 继续 / 重试 / 调整限速 / 取消任务。
默认仅监听 `127.0.0.1`，**请勿在无鉴权时直接暴露到公网**。

## 🧩 新增一个网盘

实现两个方法并注册即可，自动获得多线程、断点续传、限速、哈希校验、队列能力：

```python
from cloudpull.models import CloudFile, RemoteEntry
from cloudpull.providers.base import BaseProvider, register_provider

@register_provider("mydisk")
class MyDiskProvider(BaseProvider):
    display_name = "我的网盘"

    def _list(self, remote_path: str) -> list[RemoteEntry]:
        ...  # 返回该目录下的条目，path 需为规范的远端绝对路径

    def _build_file(self, entry: RemoteEntry) -> CloudFile:
        ...  # 返回下载直链、所需请求头、以及可选的 md5/sha1
```

然后在 `cloudpull/providers/__init__.py` 中导入该模块即可。

## 🏗️ 架构

```
cli.py ──┐
web/server.py ──┤   DownloadManager (manager.py)   ← 调度 / 重试 / 事件
                │     ├── TaskStore (store.py)        SQLite 任务持久化
                │     ├── providers/*                 quark / baidu / webdav / local
                │     ├── sync.py                     增量同步计划
                │     └── MultiThreadDownloader (downloader.py)
                │            ├── 分片 + Range 并发
                │            ├── .cppart / .cpstate 断点续传
                │            └── RateLimiter 限速 + 哈希校验
                └── config.py   TOML + 环境变量
```

下载流程：解析网盘条目 → 获取直链（含 UA/Cookie）→ HEAD/Range 探测大小与 Range 支持
→ 切分并预分配 `.cppart` → 多线程并发写入 → 校验哈希 → 原子重命名为目标文件。

## 🧪 测试

```bash
cd cloudpull
python -m pytest -q        # 需要 pytest；所有测试使用本地 HTTP 服务器，不访问真实网盘
```

## ⚠️ 合规声明

本项目仅用于下载**你自己拥有或有合法访问权限**的文件。部分网盘接口未对外公开，
存在政策与稳定性风险，请遵守各网盘服务条款；由此产生的账号风险由使用者自行承担。

## 📄 License

[MIT](./LICENSE)
