"""测试公共工具：动态端口、浏览器探测。

不在文件名前加 ``test_`` 前缀，避免被 run_tests.py / pytest 当成测试套件收集。
"""

from __future__ import annotations

import socket
import time
import urllib.request
from contextlib import closing


def free_port() -> int:
    """向操作系统申请一个当前空闲的 TCP 端口。

    测试之间不再共用写死的端口号，避免并发跑、CI 矩阵或本机残留进程占端口
    导致「服务起不来」这种假失败。用 bind(port=0) 让内核挑选，读出后立刻释放；
    随后的监听仍有极小竞争窗口，但比固定端口可靠得多。
    """
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_port(port: int, timeout: float = 40.0, interval: float = 0.3) -> bool:
    """等待本地端口可接受连接，用于替代测试里各自实现的轮询。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with closing(socket.create_connection(("127.0.0.1", port), timeout=1)):
                return True
        except OSError:
            time.sleep(interval)
    return False


def wait_http(url: str, timeout: float = 40.0, interval: float = 0.3) -> bool:
    """等待 HTTP 端点可用（比裸端口探测更能确认服务已就绪）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2):
                return True
        except Exception:
            time.sleep(interval)
    return False


def launch_options() -> dict:
    """返回一个可用浏览器的 Playwright launch 参数；没有浏览器返回 {}。

    优先用 Playwright 自带 Chromium（CI 里 ``playwright install chromium`` 装的就是它），
    本机没装时可回落到系统 Edge，保证开发机上也能跑 UI 冒烟。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {}
    with sync_playwright() as pw:
        import os
        candidate = pw.chromium.executable_path
        if os.path.exists(candidate):
            return {"browser": "chromium"}
        for channel in ("msedge", "chrome"):
            try:
                browser = pw.chromium.launch(channel=channel, headless=True)
                browser.close()
                return {"browser": "chromium", "channel": channel}
            except Exception:
                continue
    return {}
