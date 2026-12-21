"""UI 切换性能诊断：量化一次导航点击到底把时间花在哪。

用法（项目根目录）：
    .venv\\Scripts\\python.exe tools\\ui_perf_probe.py

它会自己起一个 streamlit（随机空闲端口），用 Chrome 打开、点击一次
「数据统计」，然后用 CDP 的 Performance 指标 + longtask + 帧间隔 + DOM
变更数，判断这次切换的开销属于哪一类：

    ScriptDuration      JS 执行（React 重建组件树）
    RecalcStyleCount    样式重算次数（CSS 被重新解析/匹配）
    LayoutCount         布局次数（反复量尺寸 = 元素在抖）
    TaskDuration        主线程总占用

报告写在 tools/perf_report.json。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "Scripts" / "python.exe"
OUT = ROOT / "tools" / "perf_report.json"


def free_port(start: int = 8700) -> int:
    for p in range(start, start + 60):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", p)) != 0:
                return p
    return start


def wait_up(url: str, timeout: int = 120) -> None:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            urllib.request.urlopen(url, timeout=2)
            return
        except Exception:
            time.sleep(1)
    raise RuntimeError("streamlit 没起来")


COLLECT_JS = """() => {
  window.__perf = {frames: [], longtasks: [], mutations: {added: 0, removed: 0, styles: 0}, marks: {}};
  // 帧间隔
  let last = performance.now();
  const t0 = last;
  const tick = (now) => {
    window.__perf.frames.push(Math.round(now - last));
    last = now;
    if (now - t0 < 3000) requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
  // 长任务
  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) {
        window.__perf.longtasks.push({start: Math.round(e.startTime - t0), dur: Math.round(e.duration)});
      }
    }).observe({entryTypes: ['longtask']});
  } catch (err) {}
  // DOM 变更
  const mo = new MutationObserver((recs) => {
    for (const r of recs) {
      window.__perf.mutations.added += r.addedNodes.length;
      window.__perf.mutations.removed += r.removedNodes.length;
      r.addedNodes.forEach((n) => { if (n.nodeName === 'STYLE' || n.nodeName === 'LINK') window.__perf.mutations.styles += 1; });
    }
  });
  mo.observe(document.body, {childList: true, subtree: true});
  window.__perf.mutations.styles = document.querySelectorAll('style').length;
  window.__perf.base_styles = document.querySelectorAll('style').length;
  window.__perf.nodes0 = document.querySelectorAll('*').length;
  return true;
}"""


def main() -> int:
    PORT = free_port()
    env = dict(os.environ, AUTH_ENABLED="false")
    log = open(ROOT / "tools" / "perf_streamlit.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [str(PY), "-m", "streamlit", "run", "app.py", "--server.port", str(PORT),
         "--server.headless", "true", "--server.fileWatcherType", "none"],
        cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    url = f"http://localhost:{PORT}"
    report: dict = {"port": PORT}
    try:
        wait_up(url)
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            b = p.chromium.launch(
                executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                headless=True,
                args=["--enable-precise-memory-info"],
            )
            page = b.new_page(viewport={"width": 1264, "height": 800})
            cdp = page.context.new_cdp_session(page)
            cdp.send("Performance.enable")
            page.goto(url, wait_until="networkidle", timeout=120000)
            page.wait_for_timeout(8000)

            def metrics() -> dict:
                raw = cdp.send("Performance.getMetrics")["metrics"]
                return {m["name"]: m["value"] for m in raw}

            m0 = metrics()
            page.evaluate(COLLECT_JS)
            report["nodes_before"] = page.evaluate("() => window.__perf.nodes0")
            report["styles_before"] = page.evaluate("() => window.__perf.base_styles")

            t_click = time.time()
            page.get_by_role("button", name="数据统计").first.click()
            # 等主区出现「知识库统计」标题，记录首帧可见时间
            try:
                page.wait_for_function(
                    "() => document.body.innerText.includes('知识库统计')", timeout=20000)
                report["first_content_ms"] = round((time.time() - t_click) * 1000)
            except Exception:
                report["first_content_ms"] = None
            page.wait_for_timeout(2600)

            m1 = metrics()
            perf = page.evaluate("() => window.__perf")
            report["nodes_after"] = page.evaluate("() => document.querySelectorAll('*').length")
            report["styles_after"] = page.evaluate("() => document.querySelectorAll('style').length")
            b.close()

        delta = {k: round(m1.get(k, 0) - m0.get(k, 0), 4) for k in m1}
        report["cdp_delta"] = {
            k: delta.get(k) for k in (
                "TaskDuration", "ScriptDuration", "RecalcStyleDuration", "LayoutDuration",
                "RecalcStyleCount", "LayoutCount", "Nodes", "JSHeapUsedSize")
        }
        fr = perf["frames"][5:]
        fr_sorted = sorted(fr) if fr else [0]
        report["frames"] = {
            "count": len(fr),
            "avg_ms": round(sum(fr) / len(fr), 1) if fr else None,
            "p50": fr_sorted[len(fr_sorted) // 2],
            "p95": fr_sorted[int(len(fr_sorted) * .95) - 1],
            "max": fr_sorted[-1],
            "over_32ms": len([x for x in fr if x > 32]),
        }
        report["longtasks"] = perf["longtasks"]
        report["longtask_total_ms"] = sum(x["dur"] for x in perf["longtasks"])
        report["dom_mutations"] = perf["mutations"]
    finally:
        proc.terminate()
        log.close()

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("=== 切换性能报告 ===")
    print(f"新页面首内容可见：{report.get('first_content_ms')} ms")
    c = report["cdp_delta"]
    print(f"主线程 TaskDuration：{c['TaskDuration']*1000:.0f} ms")
    print(f"  其中 JS ScriptDuration：{c['ScriptDuration']*1000:.0f} ms")
    print(f"  样式重算 RecalcStyle：{c['RecalcStyleDuration']*1000:.0f} ms / {int(c['RecalcStyleCount'])} 次")
    print(f"  布局 Layout：{c['LayoutDuration']*1000:.0f} ms / {int(c['LayoutCount'])} 次")
    f = report["frames"]
    print(f"帧间隔：avg {f['avg_ms']} ms · p50 {f['p50']} · p95 {f['p95']} · max {f['max']} · >32ms {f['over_32ms']} 帧")
    print(f"长任务：{len(report['longtasks'])} 个，合计 {report['longtask_total_ms']} ms")
    for lt in report["longtasks"]:
        print(f"  +{lt['start']}ms  {lt['dur']}ms")
    d = report["dom_mutations"]
    print(f"DOM 变动：新增 {d['added']} 节点 / 移除 {d['removed']} 节点 / style 标签 {d['styles']}")
    print(f"DOM 节点总数：{report['nodes_before']} → 变化见 JSON")
    print(f"报告：{OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
