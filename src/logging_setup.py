"""日志系统：分文件、按大小轮转、异常兜底。

只解决四件事：

1. **文件能长大但不能长爆**：每个文件 5MB × 3 份，超了自动轮转。
2. **排障要分得开**：`app.log` 全量、`error.log` 只看异常、
   `query.log` 检索链路、`llm.log` 模型调用。混在一个文件里翻起来太慢。
3. **未捕获异常不能只打印到控制台**：容器里控制台日志一滚就没了，
   必须落盘，并且把线程里的异常也接住（worker 线程挂了是静默的）。
4. **幂等**：`setup()` 可以被 app / api / cli 各调一次，不重复加 handler。

日志和 `src/oplog.py` 的分工：oplog 记「业务操作」（谁上传了什么），
记完就要能被管理后台按人按库筛；这里是「运行日志」，记技术细节与异常。
"""

from __future__ import annotations

import logging
import logging.handlers
import sys
import threading
import traceback
from pathlib import Path

from src.config import LOG_BACKUPS, LOG_DIR, LOG_LEVEL, LOG_MAX_BYTES

_ready = False
_lock = threading.RLock()

_FORMAT = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"

_PATHS = {
    "app": LOG_DIR / "app.log",
    "error": LOG_DIR / "error.log",
    "query": LOG_DIR / "query.log",
    "llm": LOG_DIR / "llm.log",
}


def paths() -> dict:
    return {name: str(path) for name, path in _PATHS.items()}


def rotate_files(name: str) -> list[tuple[Path, int]]:
    """某类日志的当前文件 + 轮转历史，按最新到最旧返回 [(路径, 字节数)]。

    RotatingFileHandler 的备份命名是 app.log.1 / .2 / ...，本函数按序号排序，
    供 log_viewer 读取；文件不存在就跳过，不抛异常。
    """
    if name not in _PATHS:
        return []
    current = _PATHS[name]
    members: list[tuple[int, Path]] = []
    if current.exists():
        members.append((0, current))  # 序号 0 = 最新
    index = 1
    for path in current.parent.glob(f"{current.name}.*"):
        suffix = path.name[len(current.name) + 1 :]
        if suffix.isdigit() and path.exists():
            members.append((int(suffix), path))
    members.sort(key=lambda item: item[0])
    result = []
    for _, path in members:
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        result.append((path, size))
    return result


def _file_handler(path, level) -> logging.Handler:
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        path,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUPS,
        encoding="utf-8",
    )
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(_FORMAT, _DATEFMT))
    return handler


class _Router(logging.Handler):
    """按 logger 名字把同一条记录分发到不同文件。"""

    def __init__(self) -> None:
        super().__init__()
        self._handlers = {
            "app": _file_handler(_PATHS["app"], logging.DEBUG),
            "error": _file_handler(_PATHS["error"], logging.WARNING),
            "query": _file_handler(_PATHS["query"], logging.DEBUG),
            "llm": _file_handler(_PATHS["llm"], logging.DEBUG),
        }

    def emit(self, record: logging.LogRecord) -> None:
        targets = ["app"]
        if record.levelno >= logging.WARNING:
            targets.append("error")
        name = record.name
        if name.startswith("myrag.query"):
            targets.append("query")
        elif name.startswith("myrag.llm"):
            targets.append("llm")
        for target in targets:
            handler = self._handlers.get(target)
            if handler is None:
                continue
            try:
                handler.emit(record)
            except Exception:
                pass

    def close(self) -> None:
        for handler in self._handlers.values():
            try:
                handler.close()
            except Exception:
                pass
        super().close()


def setup(level: str | None = None, console: bool = True) -> dict:
    """安装日志。重复调用只生效一次。"""
    global _ready
    with _lock:
        if _ready:
            return paths()

        root = logging.getLogger()
        root.setLevel(getattr(logging, (level or LOG_LEVEL).upper(), logging.INFO))

        # 去掉可能由第三方库装上的默认 handler，避免每条日志打印两遍
        for handler in list(root.handlers):
            root.removeHandler(handler)

        root.addHandler(_Router())

        if console:
            stream = logging.StreamHandler(stream=sys.stderr)
            stream.setLevel(logging.WARNING)
            stream.setFormatter(logging.Formatter(_FORMAT, _DATEFMT))
            root.addHandler(stream)

        # 第三方库噪音太大：只留警告
        for noisy in ("httpx", "httpcore", "urllib3", "chromadb", "sentence_transformers"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

        _install_hooks()
        _ready = True
        logging.getLogger("myrag.app").info(
            "日志系统就绪 level=%s files=%s", root.level, paths()
        )
        return paths()


def get_logger(name: str) -> logging.Logger:
    """统一前缀，_Router 靠名字分流。"""
    if not name.startswith("myrag"):
        name = f"myrag.{name}"
    return logging.getLogger(name)


def _install_hooks() -> None:
    previous = sys.excepthook

    def _hook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            previous(exc_type, exc_value, exc_tb)
            return
        logging.getLogger("myrag.error").critical(
            "未捕获异常：%s", "".join(traceback.format_exception_only(exc_type, exc_value)).strip(),
            exc_info=(exc_type, exc_value, exc_tb),
        )
        previous(exc_type, exc_value, exc_tb)

    sys.excepthook = _hook

    # 线程里的异常默认只打到 stderr，容器里极易丢失
    previous_thread = threading.excepthook

    def _thread_hook(args):
        logging.getLogger("myrag.error").error(
            "线程未捕获异常 thread=%s: %s",
            getattr(args.thread, "name", "?"),
            "".join(traceback.format_exception_only(args.exc_type, args.exc_value)).strip(),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )
        previous_thread(args)

    threading.excepthook = _thread_hook
