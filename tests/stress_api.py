"""并发压测：起一个临时 API 实例，多线程打请求看成功率与延迟。

不调真实 LLM，只打轻量接口（/health、/documents、/metrics），
验证的是服务器的并发处理、异常恢复与限流行为，不是模型性能。

用法：
    .venv/Scripts/python.exe tests/stress_api.py            # 200 请求 / 20 线程
    .venv/Scripts/python.exe tests/stress_api.py 500 50     # 500 请求 / 50 线程
"""

from __future__ import annotations

import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _support import free_port  # noqa: E402

TMP = tempfile.mkdtemp(prefix="myrag-stress-")
PORT = free_port()  # 动态端口：压测可重复、可并行，不与残留进程抢端口
BASE = f"http://127.0.0.1:{PORT}"

PATHS = ["/health", "/documents", "/metrics?hours=1"]


def main() -> int:
    total = int(sys.argv[1]) if len(sys.argv) > 1 else 200
    workers = int(sys.argv[2]) if len(sys.argv) > 2 else 20

    env = dict(os.environ)
    env.update(
        MYRAG_DATA_DIR=TMP,
        AUTH_ENABLED="false",
        RATE_LIMIT_ENABLED="false",  # 压测自身吞吐；限流行为另有限流单测
        CACHE_ENABLED="false",
        JOBS_ENABLED="false",
        TELEMETRY_ENABLED="true",
    )

    proc = subprocess.Popen(
        [sys.executable, "api.py", "--port", str(PORT)],
        cwd=ROOT, env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    print(f"临时实例：端口 {PORT}，数据目录 {TMP}")

    try:
        # 等服务就绪（最多 60 秒：首次要加载嵌入模型的依赖）
        for _ in range(120):
            try:
                urllib.request.urlopen(f"{BASE}/health", timeout=2)
                break
            except Exception:
                if proc.poll() is not None:
                    print("服务启动失败")
                    return 1
                time.sleep(0.5)
        else:
            print("服务未在 60 秒内就绪")
            return 1

        latencies: list[float] = []
        statuses: dict[int, int] = {}
        errors: list[str] = []
        import threading

        lock = threading.Lock()

        def hit(i: int) -> None:
            path = PATHS[i % len(PATHS)]
            start = time.monotonic()
            try:
                with urllib.request.urlopen(f"{BASE}{path}", timeout=30) as resp:
                    code = resp.status
                    resp.read()
            except Exception as exc:
                code = 0
                with lock:
                    if len(errors) < 5:
                        errors.append(f"{type(exc).__name__}: {str(exc)[:80]}")
            elapsed = (time.monotonic() - start) * 1000
            with lock:
                latencies.append(elapsed)
                statuses[code] = statuses.get(code, 0) + 1

        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(hit, range(total)))
        duration = time.monotonic() - started

        ok = statuses.get(200, 0)
        lat = sorted(latencies)
        p50 = lat[len(lat) // 2] if lat else 0
        p95 = lat[int(len(lat) * 0.95)] if lat else 0
        p99 = lat[min(len(lat) - 1, int(len(lat) * 0.99))] if lat else 0

        print(f"\n{total} 个请求 · {workers} 线程 · {duration:.1f}s "
              f"（{total / duration:.0f} req/s）")
        print(f"成功 {ok}/{total}（{ok / total * 100:.1f}%）")
        print(f"状态码：{statuses}")
        print(f"延迟 ms：p50={p50:.0f} p95={p95:.0f} p99={p99:.0f} "
              f"max={lat[-1]:.0f} mean={statistics.mean(lat):.0f}")
        if errors:
            print("样例错误：")
            for err in errors:
                print(f"  {err}")

        # 判定：成功率 >= 99% 且 p95 < 3000ms（含模型依赖加载的冷启部分）
        passed = ok >= total * 0.99 and p95 < 3000
        print("\n压测结论：", "通过" if passed else "未通过")
        return 0 if passed else 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
