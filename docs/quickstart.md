# cloudpull 使用说明与快速上手

> 多线程、断点续传、可自动调取网盘资源的开源拉取器 —— 支持**夸克网盘 / 百度网盘 / WebDAV / 本地目录**。
>
> 纯 Python 标准库实现，**零第三方运行时依赖**。本文档覆盖从安装到日常使用的全部内容。

---

## 目录

1. [环境要求](#一环境要求)
2. [安装](#二安装)
3. [5 分钟快速上手](#三5-分钟快速上手)
4. [命令参考](#四命令参考)
5. [配置参考](#五配置参考)
6. [网盘接入详解](#六网盘接入详解)
7. [常见工作流](#七常见工作流)
8. [WebUI](#八webui)
9. [断点续传与任务持久化](#九断点续传与任务持久化)
10. [故障排查](#十故障排查)
11. [合规与安全](#十一合规与安全)

---

## 一、环境要求

| 项目 | 要求 |
|---|---|
| Python | **≥ 3.11（推荐）**。配置文件的 TOML 解析依赖 3.11+ 内置的 `tomllib`；3.10 下无法读取配置文件，只能改用环境变量配置 |
| 第三方依赖 | 无（仅用标准库：`urllib` / `sqlite3` / `http.server`） |
| 系统 | 跨平台（Windows / macOS / Linux） |

---

## 二、安装

### 方式 1：标准安装（推荐，注册 `cloudpull` 命令）

```bash
pip install -e ./cloudpull
```

### 方式 2：免安装直接运行

不装也能用，用 `python -m cloudpull` 代替 `cloudpull`：

```bash
python -m cloudpull --help
```

### 方式 3：从 GitHub 仓库

```bash
git clone https://github.com/HGT00000/cloudpull.git
cd cloudpull
pip install -e .
```

> 下文命令统一写 `cloudpull`；若用免安装方式，把 `cloudpull` 换成 `python -m cloudpull` 即可。

---

## 三、5 分钟快速上手

### 第 1 步：生成配置文件

```bash
cloudpull init
```

会在当前目录生成 `config.toml`（也可 `cloudpull init /path/to/config.toml`；已存在时加 `--force` 覆盖）。

### 第 2 步：填入网盘凭据

编辑 `config.toml`，按你要用的网盘填一项即可：

```toml
[providers.quark]
cookie = "你的夸克完整 Cookie"     # 见「夸克网盘」章节获取方式

# 或
[providers.baidu]
access_token = "你的百度 access_token"   # 见「百度网盘」章节获取方式
```

### 第 3 步：列出目录验证

```bash
cloudpull providers                 # 查看支持哪些网盘、是否已配置
cloudpull ls quark /                # 列出夸克网盘根目录
cloudpull tree quark /备份           # 递归列出某个目录下所有文件
```

### 第 4 步：下载

```bash
# 下载单个文件（前台等待完成）
cloudpull pull quark /视频/xxx.mp4 -o D:/media -f

# 递归下载整个目录
cloudpull pull quark /视频 -r -o D:/media -f

# 增量同步目录（只下载缺失 / 大小不符 / 哈希不符的文件）
cloudpull sync quark /资料 -o D:/资料 --dry-run    # 先预演
cloudpull sync quark /资料 -o D:/资料 -f           # 确认后执行
```

> **关键**：`pull` / `sync` 不带 `-f` 时**只入队不下载**，会提示「后台调度器将在下次 `cloudpull run` 时继续」；加 `-f` 才前台等待下载完成。

---

## 四、命令参考

### 全局选项（所有子命令前）

```bash
cloudpull [-c 配置文件] [-v] <子命令> ...
```

| 选项 | 说明 |
|---|---|
| `-c, --config PATH` | 配置文件路径（默认依次查找 `./config.toml`、`./cloudpull.config.toml`，或 `$CLOUDPULL_CONFIG`） |
| `-v, --verbose` | 输出 DEBUG 调试日志 |

### 子命令一览

| 命令 | 作用 |
|---|---|
| `providers` | 列出支持的网盘及是否已配置 |
| `ls` | 列出远端单个目录 |
| `tree` | 递归列出远端目录树（含大小合计） |
| `pull` | 下载文件或目录 |
| `sync` | 目录增量同步（只下缺失/不符的文件） |
| `queue` | 查看下载队列与进度 |
| `run` | 运行调度器，续跑未完成任务 |
| `retry` | 重试失败任务 |
| `reset` | 清空任务记录 |
| `init` | 生成配置模板 |
| `web` | 启动 WebUI |

### `ls` / `tree`

```bash
cloudpull ls <provider> [path]
cloudpull tree <provider> [path]
```

- `provider`：网盘类型（`quark` / `baidu` / `webdav` / `local`）
- `path`：远端路径，默认 `/`

### `pull`（下载）

```bash
cloudpull pull <provider> <path> [选项]
```

| 选项 | 说明 |
|---|---|
| `-o, --output PATH` | 本地输出路径（单文件=目标文件；目录=本地根目录） |
| `-r, --recursive` | 目录递归下载（目标是目录时必加） |
| `-f, --foreground` | 前台等待完成；不带则只入队，稍后 `cloudpull run` 处理 |

### `sync`（增量同步）

```bash
cloudpull sync <provider> <path> [选项]
```

| 选项 | 说明 |
|---|---|
| `-o, --output DIR` | 本地目录 |
| `--dry-run` | 只打印同步计划（新增/大小不符/哈希不符/最新），不入队 |
| `-f, --foreground` | 前台等待完成 |

### `queue` / `run` / `retry` / `reset`

```bash
cloudpull queue                    # 查看队列、各任务状态与实时进度
cloudpull run                      # 启动调度器续跑（Ctrl+C 退出，进度已持久化）
cloudpull retry -f                 # 重置失败任务为待处理并重跑
cloudpull reset --status failed -y # 清空指定状态的任务记录（需 --yes 确认）
```

### `init` / `web` / `providers`

```bash
cloudpull init [path] [--force]    # 生成配置模板
cloudpull web [--host 0.0.0.0] [--port 9000]   # 启动 WebUI
cloudpull providers                # 列出支持的网盘
```

### 通用选项（`ls` / `tree` / `pull` / `sync` 均可用）

| 选项 | 说明 |
|---|---|
| `--cookie TEXT` | 临时覆盖 Cookie / access_token（不写配置文件） |
| `--base-url URL` | 临时覆盖 API 根地址（如 WebDAV 服务器地址） |
| `--concurrency N` | 单文件并发分片线程数 |
| `--speed-limit SIZE` | 限速，如 `5M`、`500K`；`0` 不限 |
| `--timeout SEC` | 单个请求超时秒数（浮点） |
| `--retries N` | 失败重试次数 |
| `--chunk-size SIZE` | 分片大小，如 `8M`（默认 8388608） |
| `--state-dir DIR` | 任务数据库与断点状态目录 |
| `--download-dir DIR` | 默认下载目录 |

> 大小参数（`--speed-limit` / `--chunk-size`）支持 `K` / `KB` / `M` / `MB` / `G` / `GB` 后缀，纯数字表示字节。

---

## 五、配置参考

配置文件为 TOML。**优先级（高 → 低）：环境变量 > 配置文件 > 默认值。**

### 完整配置模板

```toml
[app]
download_dir = "./downloads"      # 默认下载目录（相对路径以配置文件所在目录为基准）
state_dir = "./.cloudpull"        # 任务数据库与断点续传状态
concurrency = 8                   # 单文件默认并发分片线程数
global_speed_limit = 0            # 全局限速（字节/秒），0 表示不限
retries = 3                       # 失败后重试次数（指数退避）
timeout = 30                      # 单请求超时（秒）
chunk_size = 8388608              # 分片大小（字节），默认 8 MiB
verify_hashes = true              # 下载/同步时校验网盘提供的 md5/sha1
web_host = "127.0.0.1"            # WebUI 监听地址
web_port = 8765                   # WebUI 端口

[providers.quark]
cookie = ""                       # 夸克完整 Cookie
concurrency = 8
speed_limit = 0
# user_agent = "Mozilla/5.0 ..."

[providers.baidu]
access_token = ""                 # 百度 OAuth access_token
concurrency = 4                   # 百度对并发敏感，建议 2~4
speed_limit = 0

[providers.webdav]
base_url = ""                     # 如 "https://dav.jianguoyun.com/dav/"
username = ""
password = ""

[providers.local]
root = "./downloads"              # 本地目录（用于测试/镜像）
```

### 环境变量

所有配置键均可用 `CLOUDPULL_` 前缀环境变量覆盖（优先级更高）：

| 环境变量 | 对应配置 | 示例 |
|---|---|---|
| `CLOUDPULL_CONFIG` | 配置文件路径 | `CLOUDPULL_CONFIG=/etc/cloudpull.toml` |
| `CLOUDPULL_CONCURRENCY` | `app.concurrency` | `16` |
| `CLOUDPULL_SPEED_LIMIT` | `app.global_speed_limit` | `5242880` |
| `CLOUDPULL_RETRIES` | `app.retries` | `5` |
| `CLOUDPULL_VERIFY_HASHES` | `app.verify_hashes` | `true` / `false` |
| `CLOUDPULL_DOWNLOAD_DIR` | `app.download_dir` | `D:/media` |
| `CLOUDPULL_STATE_DIR` | `app.state_dir` | `D:/state` |
| `CLOUDPULL_WEB_HOST` | `app.web_host` | `0.0.0.0` |
| `CLOUDPULL_WEB_PORT` | `app.web_port` | `9000` |
| `CLOUDPULL_<PROVIDER>_COOKIE` | 指定网盘 Cookie/Token | `CLOUDPULL_QUARK_COOKIE=...` |
| `CLOUDPULL_<PROVIDER>_<KEY>` | 覆盖任意网盘参数 | `CLOUDPULL_QUARK_CONCURRENCY=16` |

> 布尔型环境变量（如 `VERIFY_HASHES`）接受 `1` / `true` / `yes` / `on` 表示真。

---

## 六、网盘接入详解

### 夸克网盘

夸克没有公开的官方开放 API，本工具调用其**网页端接口**（登录态 Cookie 认证）。

1. 浏览器登录 [pan.quark.cn](https://pan.quark.cn)；
2. 按 `F12` → 网络（Network）→ 任选一个请求 → 复制完整的 **Cookie** 请求头；
3. 填入 `providers.quark.cookie` 或环境变量 `CLOUDPULL_QUARK_COOKIE`。

> Cookie 必须包含 `__pus` / `__puus` 等登录凭证。接口若变化，可在 `providers.quark` 下覆盖 `base_url` / `list_path` / `info_path` / `download_path`。

### 百度网盘

使用**百度网盘开放平台**接口（`filemetas` 返回 dlink 直链 + md5）。

1. 在 [百度网盘开放平台](https://pan.baidu.com/union) 创建应用，申请「文件列表 / 获取文件信息」权限；
2. 完成 OAuth 授权，拿到 `access_token`；
3. 填入 `providers.baidu.access_token`，或环境变量 `CLOUDPULL_BAIDU_COOKIE`（可直接填裸 token，也可填 `access_token=xxx` 形式）。

> - 百度对**非会员及大文件**的 dlink 下载有限制，超限时程序会明确报错提示。
> - 百度直链下载必须携带 `User-Agent: pan.baidu.com`，已内置，无需配置。

### WebDAV

对接坚果云 / Nextcloud / 群晖 / InfiniCLOUD 等任何支持 WebDAV 的服务：

```toml
[providers.webdav]
base_url = "https://dav.jianguoyun.com/dav/"
username = "你的账号"
password = "应用密码（坚果云需在设置里生成）"
```

### 本地目录（`local`）

把本地目录当「网盘」用，主要用于测试或镜像：

```toml
[providers.local]
root = "D:/镜像"
```

---

## 七、常见工作流

### 下载单个文件

```bash
cloudpull pull quark /视频/电影.mp4 -o D:/media/电影.mp4 -f
```

### 递归下载整个目录

```bash
cloudpull pull quark /视频 -r -o D:/media -f
```

### 增量同步（备份目录）

```bash
cloudpull sync baidu /资料 -o D:/资料 --dry-run    # 先看计划
cloudpull sync baidu /资料 -o D:/资料 -f           # 执行
```

`sync` 会对比远端与本地，仅下载**缺失 / 大小不符 / 哈希不符**的文件，已是最新的跳过。

### 临时改并发与限速

```bash
cloudpull pull quark /视频 -r -o D:/media -f --concurrency 16 --speed-limit 5M
```

> 限速对**总下载速率**生效（令牌桶），不影响并发线程数。设 `--speed-limit 0` 表示不限。

### 后台队列模式（大批量）

```bash
cloudpull pull quark /视频 -r -o D:/media     # 1. 只入队，立即返回
cloudpull run                                  # 2. 调度器续跑，Ctrl+C 退出后进度保留
cloudpull queue                                # 3. 随时查看进度
cloudpull retry -f                             # 4. 重试失败的任务
```

---

## 八、WebUI

```bash
cloudpull web
# → http://127.0.0.1:8765
```

- 左侧浏览网盘（面包屑导航），一键下载文件或整个目录；
- 右侧实时队列（SSE 推送进度、分片完成数、速率、剩余时间）；
- 支持暂停 / 继续 / 重试 / 调整限速 / 取消任务。

> 默认仅监听 `127.0.0.1`。**不要在无鉴权的情况下把 WebUI 暴露到公网**；如需局域网访问，用 `--host 0.0.0.0` 并在可信网络内使用。

---

## 九、断点续传与任务持久化

- **分片进度**写入 `<文件>.cppart.cpstate`，每个分片（`.cppart`）完成后即落盘；
- 进程崩溃 / 断网后重跑（`cloudpull run` 或再次 `pull -f`），**只补缺失分片**，不重新下载已完成部分；
- **任务队列**存于 SQLite（`state_dir` 下的数据库），重启后 `cloudpull run` 自动续跑；
- 直链过期（如夸克直链）时，重试前会**自动重新解析直链**。

---

## 十、故障排查

| 现象 | 原因与解决 |
|---|---|
| `错误：配置文件 ... 解析失败` | 检查 `config.toml` 语法（TOML 键值、字符串引号、注释） |
| `当前 Python 版本低于 3.11...` | 升级到 Python 3.11+，或改用环境变量配置（不写配置文件） |
| `夸克网盘需要配置 cookie` | 未填 `providers.quark.cookie`；按「夸克网盘」章节重新获取完整 Cookie |
| `夸克 Cookie 失效` | Cookie 过期，重新登录浏览器复制新 Cookie |
| `百度网盘需要配置 access_token` | 未填 `providers.baidu.access_token`；重新走 OAuth 拿新 token |
| `百度 access_token 失效（errno=...）` | token 过期或被撤销，重新授权 |
| `百度未返回下载直链` | 非会员 / 大文件下载受限，百度开放平台有额度限制 |
| 哈希校验失败 | 程序会自动删除该文件并重试；多次失败请检查网络或网盘直链是否稳定 |
| 下载中途中断 | 直接重跑同一命令（或 `cloudpull run`），会断点续传 |

---

## 十一、合规与安全

- 本工具仅用于下载**你自己拥有或有合法访问权限**的文件；
- 夸克等网盘接口未对外公开，存在政策与稳定性风险，请遵守各网盘服务条款；
- 由此产生的账号风险由使用者自行承担。

---

## 附：架构速览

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

下载流程：解析网盘条目 → 获取直链（含 UA/Cookie）→ HEAD/Range 探测大小与 Range 支持 → 切分并预分配 `.cppart` → 多线程并发写入 → 校验哈希 → 原子重命名为目标文件。

---

## 更多

- 项目主页：<https://github.com/HGT00000/cloudpull>
- 贡献：新增网盘只需实现 `_list` / `_build_file` 两个方法并注册（见 `README.md`「新增一个网盘」章节）
- License：MIT
