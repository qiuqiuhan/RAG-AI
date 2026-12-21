"""独立任务 worker：只跑后台任务，不对外提供界面。

单机不需要它（app 进程里就带 worker）；docker-compose 里单独起一个容器，
是为了让「解析大文件」这种吃 CPU 的活不跟界面抢资源，也方便单独扩容：

    docker compose up -d --scale worker=2
"""

from __future__ import annotations

import os
import signal
import sys

from src import jobs
from src.logging_setup import get_logger, setup


def main() -> int:
    setup()
    log = get_logger("worker")
    stats = jobs.stats()
    log.info("worker 启动：队列=%s workers=%s", stats["backend"], stats["workers"])
    if not stats["enabled"]:
        log.warning("JOBS_ENABLED=false：worker 不会执行任何任务，退出")
        return 1

    # SIGTERM 让容器停止时能干净退出（正在跑的任务由 _recover 兜底）
    def _stop(signum, frame):  # noqa: ARG001
        log.info("收到信号 %s，worker 退出", signum)
        sys.exit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    jobs.serve(forever=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
