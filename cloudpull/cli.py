"""命令行入口。

用法示例::

    cloudpull ls quark /视频
    cloudpull pull quark /视频/xxx.mp4 -o D:/media
    cloudpull pull quark /视频/ --recursive -o D:/media
    cloudpull sync quark /备份 -o D:/bak --dry-run
    cloudpull queue            # 查看队列
    cloudpull run              # 前台运行调度器（中断后自动续跑）
    cloudpull retry            # 重试失败任务
    cloudpull web              # 启动 WebUI
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

from .config import AppConfig, load_config
from .errors import CloudPullError
from .manager import DownloadManager
from .providers import available_providers, get_provider

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(message)s"


def _human(n: float | int | None) -> str:
    if n is None:
        return "-"
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TiB"


def _parse_size(text: str) -> int:
    text = text.strip().upper()
    units = {"K": 1024, "KB": 1024, "M": 1024**2, "MB": 1024**2, "G": 1024**3, "GB": 1024**3}
    for suffix in ("KB", "MB", "GB", "K", "M", "G"):
        if text.endswith(suffix):
            return int(float(text[: -len(suffix)]) * units[suffix])
    return int(text)


def _apply_cli_overrides(cfg: AppConfig, args: argparse.Namespace) -> AppConfig:
    if getattr(args, "concurrency", None):
        cfg.concurrency = args.concurrency
        for pc in cfg.providers.values():
            pc.concurrency = args.concurrency
    if getattr(args, "speed_limit", None) is not None:
        cfg.global_speed_limit = args.speed_limit
        for pc in cfg.providers.values():
            if not pc.speed_limit:
                pc.speed_limit = args.speed_limit
    if getattr(args, "timeout", None):
        cfg.timeout = args.timeout
    if getattr(args, "retries", None) is not None:
        cfg.retries = args.retries
    if getattr(args, "chunk_size", None):
        cfg.chunk_size = args.chunk_size
    if getattr(args, "state_dir", None):
        cfg.state_dir = Path(args.state_dir).resolve()
    if getattr(args, "download_dir", None):
        cfg.download_dir = Path(args.download_dir).resolve()
    return cfg


def _make_manager(cfg: AppConfig) -> DownloadManager:
    mgr = DownloadManager(cfg)
    return mgr


def _progress_printer() -> object:
    state = {"last": 0.0, "task": None}

    def on_event(event: dict) -> None:
        etype = event.get("type")
        if etype == "task.progress":
            now = time.time()
            if now - state["last"] < 0.5:
                return
            state["last"] = now
            total = event.get("total") or 0
            done = event.get("downloaded") or 0
            ratio = (done / total * 100) if total else 0
            bar_len = 30
            filled = int(bar_len * ratio / 100)
            bar = "#" * filled + "-" * (bar_len - filled)
            print(f"\r  [{bar}] {ratio:5.1f}%  {_human(done)}/{_human(total)}  "
                  f"{_human(event.get('speed'))}/s   ", end="", flush=True)
        elif etype in ("task.done", "task.updated", "task.failed") and event.get("task"):
            task = event["task"]
            if task["status"] in ("done", "failed", "skipped", "canceled"):
                print(f"\r  [{task['status']:>8}] {task['remote_path'][:80]}"
                      + (f"  ({task['error']})" if task.get("error") else ""))
        elif etype == "task.retry":
            print(f"\r  [ retry  ] 第 {event['attempt']} 次重试：{event.get('message')}")

    return on_event


def _ls_provider(args: argparse.Namespace, cfg: AppConfig):
    """优先使用配置中的网盘；配置缺失或未填凭据时允许用 --cookie/--base-url 临时构造。"""
    pc = cfg.providers.get(args.provider)
    if pc is not None and (_has_credentials(pc.name, pc) or not (args.cookie or args.base_url)):
        return get_provider(pc, timeout=cfg.timeout, retries=cfg.retries)
    return _ad_hoc(args, cfg)


def _has_credentials(name: str, pc) -> bool:
    if name == "webdav":
        return bool(pc.base_url)
    if name == "local":
        return True
    return bool(pc.cookie or pc.options.get("access_token"))


# --------------------------------------------------------------------- commands
def cmd_ls(args: argparse.Namespace, cfg: AppConfig) -> int:
    prov = _ls_provider(args, cfg)
    target = args.path or "/"
    entry = prov.stat(target)
    if not entry.is_dir:
        print(f"{'F':<2} {_human(entry.size):>10}  {entry.path}  [{entry.modified}]")
        return 0
    entries = prov.list_dir(target)
    dirs, files = [], []
    for e in entries:
        (dirs if e.is_dir else files).append(e)
    for e in sorted(dirs, key=lambda x: x.name):
        print(f"{'D':<2} {'<DIR>':>10}  {e.name}/")
    for e in sorted(files, key=lambda x: x.name):
        print(f"{'F':<2} {_human(e.size):>10}  {e.name}")
    print(f"\n共 {len(dirs)} 个目录，{len(files)} 个文件")
    return 0


def cmd_tree(args: argparse.Namespace, cfg: AppConfig) -> int:
    p = _ls_provider(args, cfg)
    files = p.walk(args.path)
    total = 0
    for f in files:
        total += f.size
        print(f"{_human(f.size):>10}  {f.path}")
    print(f"\n共 {len(files)} 个文件，合计 {_human(total)}")
    return 0


def _ad_hoc(args: argparse.Namespace, cfg: AppConfig):
    """CLI 提供 --cookie/--base-url 时构造临时 ProviderConfig。"""
    from .config import ProviderConfig

    if args.provider not in available_providers():
        raise CloudPullError(f"未知网盘 {args.provider!r}，可选：{', '.join(available_providers())}")
    base = cfg.providers.get(args.provider)
    if base is None:
        base = ProviderConfig(name=args.provider)
        if getattr(args, "cookie", None):
            base.cookie = args.cookie
        if getattr(args, "base_url", None):
            base.base_url = args.base_url
        cfg.providers[args.provider] = base
    return get_provider(base, timeout=cfg.timeout, retries=cfg.retries)


def cmd_pull(args: argparse.Namespace, cfg: AppConfig) -> int:
    mgr = _make_manager(cfg)
    mgr.add_listener(_progress_printer())
    try:
        prov = _ls_provider(args, cfg)
        mgr._providers[args.provider] = prov
        entry = prov.stat(args.path)
        if entry.is_dir or args.recursive:
            if not args.recursive:
                raise CloudPullError("目标是一个目录，请加上 --recursive")
            base = Path(args.output).resolve() if args.output else \
                cfg.download_dir / Path(args.path).name
            tasks = mgr.enqueue_dir(args.provider, args.path, local_base=base)
            print(f"已递归展开 {len(tasks)} 个文件，输出到 {base}")
        else:
            dest = Path(args.output).resolve() if args.output else mgr.default_local_path(entry.path)
            mgr.enqueue_file(args.provider, args.path, local_path=dest)
            print(f"已入队：{entry.path} -> {dest}（{_human(entry.size)}）")
        return _run_until_idle(mgr, args.foreground)
    finally:
        mgr.close()


def cmd_sync(args: argparse.Namespace, cfg: AppConfig) -> int:
    mgr = _make_manager(cfg)
    mgr.add_listener(_progress_printer())
    try:
        if args.provider not in cfg.providers:
            _ad_hoc(args, cfg)
        local = Path(args.output).resolve() if args.output else None
        summary = mgr.sync(args.provider, args.path, local_base=local, dry_run=args.dry_run)
        print(f"远端：{summary['remote_base']}  本地：{summary['local_base']}")
        for k, v in sorted(summary["counts"].items()):
            print(f"  {k:<15} {v}")
        print(f"待下载 {summary['planned']} 个文件，合计 {_human(summary['bytes_to_download'])}")
        if args.dry_run:
            print("（dry-run：未入队）")
            return 0
        if summary["enqueued"] == 0:
            print("本地已是最新，无需下载。")
            return 0
        return _run_until_idle(mgr, args.foreground)
    finally:
        mgr.close()


def cmd_queue(args: argparse.Namespace, cfg: AppConfig) -> int:
    mgr = _make_manager(cfg)
    try:
        snap = mgr.snapshot()
        counts = snap["counts"]
        print("队列统计：" + ("  ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "（空）"))
        print()
        print(f"{'ID':>4}  {'状态':<8} {'网盘':<8} {'大小':>10}  {'远端路径'}")
        for t in snap["tasks"]:
            prog = snap["progress"].get(t["id"])
            extra = ""
            if prog:
                extra = f" [{prog['ratio']*100:5.1f}% {_human(prog['speed'])}/s]"
            print(f"{t['id']:>4}  {t['status']:<8} {t['provider']:<8} {_human(t['size']):>10}  "
                  f"{t['remote_path'][:70]}{extra}")
            if t["error"]:
                print(f"      └ {t['error'][:100]}")
        return 0
    finally:
        mgr.close()


def cmd_run(args: argparse.Namespace, cfg: AppConfig) -> int:
    mgr = _make_manager(cfg)
    mgr.add_listener(_progress_printer())
    pending = len(mgr.store.list(statuses=("pending", "running")))
    print(f"调度器启动，待处理 {pending} 个任务（Ctrl+C 退出，进度已持久化）")
    mgr.start()
    try:
        return _run_until_idle(mgr, True)
    finally:
        mgr.close()


def cmd_retry(args: argparse.Namespace, cfg: AppConfig) -> int:
    mgr = _make_manager(cfg)
    mgr.add_listener(_progress_printer())
    try:
        n = mgr.retry_failed()
        print(f"已重置 {n} 个失败任务")
        if n:
            mgr.start()
            return _run_until_idle(mgr, args.foreground)
        return 0
    finally:
        mgr.close()


def cmd_reset(args: argparse.Namespace, cfg: AppConfig) -> int:
    mgr = _make_manager(cfg)
    try:
        if not args.yes:
            print("将清空所有任务记录，加 --yes 确认。")
            return 1
        n = mgr.store.clear(args.status or None)
        print(f"已删除 {n} 条任务记录")
        return 0
    finally:
        mgr.close()


def _run_until_idle(mgr: DownloadManager, foreground: bool) -> int:
    """前台模式下等待队列清空；Ctrl+C 时优雅停止并保留进度。"""
    if not foreground:
        print("后台调度器将在下次 `cloudpull run` 时继续（提示：加 --foreground 立即等待完成）")
        return 0
    mgr.start()
    try:
        while True:
            if not mgr._run_flag:
                break
            time.sleep(0.5)
            active = mgr.store.list(statuses=("pending", "running"))
            if not active:
                break
    except KeyboardInterrupt:
        print("\n已中断，进度已保存；执行 `cloudpull run` 或 `cloudpull retry` 继续。")
        mgr.stop()
        return 130
    finally:
        mgr.stop(wait=True, timeout=10)
    counts = mgr.store.counts()
    failed = counts.get("failed", 0)
    print("完成：done={} skipped={} failed={}".format(
        counts.get("done", 0), counts.get("skipped", 0), failed))
    return 1 if failed else 0


def cmd_providers(args: argparse.Namespace, cfg: AppConfig) -> int:
    from .providers.base import _Registry

    for name in available_providers():
        cls = _Registry[name]
        configured = "已配置" if name in cfg.providers else "未配置"
        print(f"{name:<10} {cls.display_name:<12} {configured}")
    return 0


def cmd_init(args: argparse.Namespace, cfg_unused) -> int:
    target = Path(args.path) if args.path else Path("config.toml")
    if target.exists() and not args.force:
        print(f"{target} 已存在，使用 --force 覆盖")
        return 1
    from importlib import resources

    template = resources.files("cloudpull").joinpath("config.example.toml").read_text("utf-8")
    target.write_text(template, "utf-8")
    print(f"已生成配置模板：{target.resolve()}")
    return 0


def cmd_web(args: argparse.Namespace, cfg: AppConfig) -> int:
    from .web.server import serve

    if args.host:
        cfg.web_host = args.host
    if args.port:
        cfg.web_port = args.port
    return serve(cfg)


# ----------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cloudpull", description="多线程、断点续传的网盘资源拉取器")
    p.add_argument("-c", "--config", help="配置文件路径（默认 ./config.toml）")
    p.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp: argparse.ArgumentParser, *, remote: bool = True) -> None:
        if remote:
            sp.add_argument("provider", help=f"网盘类型（{', '.join(available_providers())}）")
            sp.add_argument("path", nargs="?", help="远端路径（默认 /）")
            sp.add_argument("--cookie", help="临时覆盖 Cookie / access_token")
            sp.add_argument("--base-url", help="临时覆盖 API 根地址（如 webdav 的地址）")
        sp.add_argument("--concurrency", type=int, help="单文件并发线程数")
        sp.add_argument("--speed-limit", type=_parse_size, help="限速，如 5M、500K；0 不限")
        sp.add_argument("--timeout", type=float)
        sp.add_argument("--retries", type=int)
        sp.add_argument("--chunk-size", type=_parse_size)
        sp.add_argument("--state-dir")
        sp.add_argument("--download-dir")

    ls = sub.add_parser("ls", help="列出远端目录")
    common(ls)
    ls.set_defaults(func=cmd_ls)

    tree = sub.add_parser("tree", help="递归列出远端所有文件")
    common(tree)
    tree.set_defaults(func=cmd_tree)

    pull = sub.add_parser("pull", help="下载文件或目录")
    common(pull)
    pull.add_argument("-o", "--output", help="本地输出路径")
    pull.add_argument("-r", "--recursive", action="store_true", help="目录递归下载")
    pull.add_argument("-f", "--foreground", action="store_true", help="前台等待完成（默认入队后返回）")
    pull.set_defaults(func=cmd_pull)

    sync = sub.add_parser("sync", help="目录增量同步（只下载缺失或哈希不符的文件）")
    common(sync)
    sync.add_argument("-o", "--output", help="本地目录")
    sync.add_argument("--dry-run", action="store_true", help="只打印计划")
    sync.add_argument("-f", "--foreground", action="store_true")
    sync.set_defaults(func=cmd_sync)

    q = sub.add_parser("queue", help="查看下载队列")
    q.set_defaults(func=cmd_queue)

    run = sub.add_parser("run", help="运行调度器（续跑未完成任务）")
    run.add_argument("--concurrency", type=int)
    run.add_argument("--state-dir")
    run.set_defaults(func=cmd_run)

    retry = sub.add_parser("retry", help="重试失败任务")
    retry.add_argument("-f", "--foreground", action="store_true")
    retry.set_defaults(func=cmd_retry)

    reset = sub.add_parser("reset", help="清空任务记录")
    reset.add_argument("--status", nargs="*", help="只清除指定状态")
    reset.add_argument("-y", "--yes", action="store_true")
    reset.set_defaults(func=cmd_reset)

    prov = sub.add_parser("providers", help="列出支持的网盘")
    prov.set_defaults(func=cmd_providers)

    init = sub.add_parser("init", help="生成配置模板")
    init.add_argument("path", nargs="?")
    init.add_argument("--force", action="store_true")
    init.set_defaults(func=cmd_init)

    web = sub.add_parser("web", help="启动 WebUI")
    web.add_argument("--host")
    web.add_argument("--port", type=int)
    web.set_defaults(func=cmd_web)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING, format=LOG_FORMAT)
    try:
        cfg = load_config(args.config)
        cfg = _apply_cli_overrides(cfg, args)
        return args.func(args, cfg)
    except CloudPullError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n已取消")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
