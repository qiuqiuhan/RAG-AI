"""HTTP 服务入口：ThreadingHTTPServer + 命令行参数。"""

from __future__ import annotations

import argparse
import sys
import time
from http.server import ThreadingHTTPServer

from src.logging_setup import get_logger

_log = get_logger("api")


from .base import is_client_gone
from .handler import Handler


class LoggedHTTPServer(ThreadingHTTPServer):
    """异常统一写到 error.log 的服务：默认只会 print 到 stderr，重启就没了。"""

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if is_client_gone(exc) or isinstance(exc, TimeoutError):
            # 客户端关页 / 刷新 / 建连后不发请求就断开：不是服务端故障，
            # 只记一条 debug，避免 error.log 被 WinError 10053/10054 刷屏。
            _log.debug("客户端提前断开 client=%s (%r)", client_address, exc)
            return
        _log.error("请求处理异常 client=%s", client_address, exc_info=True)


def main() -> None:
    from src.logging_setup import get_logger, setup

    setup()
    log = get_logger("api")
    parser = argparse.ArgumentParser(description="MyRAG AI HTTP 接口")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认仅本机")
    parser.add_argument("--port", type=int, default=8600)
    args = parser.parse_args()

    server = LoggedHTTPServer((args.host, args.port), Handler)
    # 跨电脑文档共享：上次开启过「本机共享」时自动拉起内嵌 SSH 只读服务
    try:
        from src import remote_share

        remote_share.auto_start()
    except Exception as exc:  # 共享启动失败不能影响主 API
        log.warning("SSH 只读共享自动启动失败：%s", exc)
    log.info("API 启动 %s:%s", args.host, args.port)
    print(f"MyRAG API 已启动： http://{args.host}:{args.port}")
    print("  GET  /health     GET /documents     GET /metrics")
    print("  POST /query      POST /search      POST /upload      DELETE /documents/<id>")
    # 嵌入模型加载要几十秒（导入 torch + 载权重），放后台线程先热起来，
    # 否则用户第一次点「同步」会卡在 50 秒上；预热失败不影响主服务。
    try:
        import threading

        def _warm_embedding() -> None:
            try:
                from src.vector_store import embed_texts

                started = time.time()
                embed_texts(["预热"])
                log.info("嵌入模型预热完成，耗时 %.1fs", time.time() - started)
            except Exception as exc:
                log.warning("嵌入模型预热失败（不影响使用，首次同步时会再试）：%s", exc)

        threading.Thread(target=_warm_embedding, name="warm-embedding", daemon=True).start()
    except Exception as exc:
        log.warning("嵌入模型预热线程没起来：%s", exc)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        try:
            from src import remote_share

            remote_share.stop_server()
        except Exception:
            pass
        server.server_close()
