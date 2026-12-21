"""把 Vue 前台（web/dist）跑起来，并把 /api/* 反向代理给 api.py。

    python serve_web.py            # 默认 127.0.0.1:8787
    python serve_web.py --port 9000

为什么需要它：Vue 前台是纯静态文件，但它请求的是同源的 /api/...，
而接口在另一个端口的 api.py 上。这个脚本就用一个标准库服务把两件事干完：

    浏览器 → :8787 ─┬─ /api/*  → 转发到 :8600（api.py）
                    └─ 其他    → web/dist 里的文件；找不到的路径回落 index.html

放在一个端口上还有个好处：没有跨域、没有 preflight，前端不用区分环境。

依赖：只用标准库，不需要装任何东西。
"""

from __future__ import annotations

import argparse
import http.client
import mimetypes
import socket
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

BASE_DIR = Path(__file__).resolve().parent
DIST_DIR = BASE_DIR / "web" / "dist"

API_HOST = "127.0.0.1"
API_PORT = 8600

# Windows 的注册表有时把 .js 映射成 text/plain，浏览器会拒绝执行 ES module
for _ext, _type in (
    (".js", "text/javascript"),
    (".mjs", "text/javascript"),
    (".css", "text/css"),
    (".json", "application/json"),
    (".svg", "image/svg+xml"),
    (".woff2", "font/woff2"),
    (".woff", "font/woff"),
    (".webp", "image/webp"),
    (".avif", "image/avif"),
):
    mimetypes.add_type(_type, _ext)


class Handler(SimpleHTTPRequestHandler):
    server_version = "MyRAGWeb/1.0"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(DIST_DIR), **kwargs)

    # 静态资源的访问日志太吵，只有出错时才打印
    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def log_error(self, fmt, *args):
        sys.stderr.write("[web] " + (fmt % args) + "\n")

    # ------------------------------------------------------------------ 代理
    def _proxy(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None

        headers = {
            key: value
            for key, value in self.headers.items()
            if key.lower() not in ("host", "connection", "accept-encoding")
        }

        conn = None
        # 前端请求 /api/health，api.py 的路由是 /health（和 vite 的 rewrite 保持一致）
        upstream = self.path[len("/api"):] or "/"
        try:
            conn = http.client.HTTPConnection(API_HOST, API_PORT, timeout=900)
            conn.request(self.command, upstream, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        except Exception as exc:  # 接口没起来时给出能看懂的提示
            message = f'{{"error":"接口服务未启动（127.0.0.1:{API_PORT}）：{exc}"}}'.encode("utf-8")
            self.send_response(502)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(message)))
            self.end_headers()
            self.wfile.write(message)
            return
        finally:
            if conn is not None:
                conn.close()

        self.send_response(resp.status)
        for key, value in resp.getheaders():
            if key.lower() in ("transfer-encoding", "connection", "content-length"):
                continue
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    # ------------------------------------------------------------------ 路由
    def do_GET(self):  # noqa: N802
        if self.path.startswith("/api/"):
            return self._proxy()
        return self._serve_static()

    def do_HEAD(self):  # noqa: N802
        if self.path.startswith("/api/"):
            return self._proxy()
        return self._serve_static()

    def do_POST(self):  # noqa: N802
        if self.path.startswith("/api/"):
            return self._proxy()
        self.send_error(405, "只支持 /api/ 下的 POST")

    do_PUT = do_PATCH = do_DELETE = do_POST

    def do_OPTIONS(self):  # noqa: N802
        self.send_response(204)
        self.send_header("Allow", "GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS")
        self.end_headers()

    def _serve_static(self) -> None:
        path = urlsplit(self.path).path
        target = (DIST_DIR / path.lstrip("/")).resolve()

        # 越界保护：不允许 ../ 跳出去
        try:
            target.relative_to(DIST_DIR)
        except ValueError:
            self.send_error(403)
            return

        if path != "/" and not target.exists():
            # /graph、/settings 这类前端路由，交给 index.html 自己处理
            if not Path(path).suffix:
                self.path = "/index.html"
            else:
                self.send_error(404)
                return

        if self.path.startswith("/assets/"):
            self._extra_cache = "public, max-age=31536000, immutable"
        super().do_GET()

    def end_headers(self):
        cache = getattr(self, "_extra_cache", None)
        if cache:
            self.send_header("Cache-Control", cache)
            self._extra_cache = None
        elif self.path in ("/", "/index.html") or self.path.startswith("/index.html?"):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def main() -> int:
    global API_PORT

    parser = argparse.ArgumentParser(description="托管 Vue 前台（web/dist）并代理 /api")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--api-port", type=int, default=API_PORT)
    args = parser.parse_args()

    API_PORT = args.api_port

    if not (DIST_DIR / "index.html").exists():
        print(f"找不到 {DIST_DIR / 'index.html'}")
        print("先在 web 目录执行：npm install && npm run build")
        return 2

    if not _port_free(args.port):
        print(f"端口 {args.port} 已被占用，换一个：--port 8788")
        return 3

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    print(f"Vue 前台  http://{args.host}:{args.port}  （接口 → :{API_PORT}）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
