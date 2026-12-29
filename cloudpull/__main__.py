"""CLI 入口：运行 ``python -m cloudpull`` 时调用。"""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
