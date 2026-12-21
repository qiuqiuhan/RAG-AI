"""临时截图脚本：把指定工作区视图各截一张，用于对齐视觉。

    .venv/Scripts/python.exe scripts/shot_views.py [端口] [输出目录] [view_key ...]
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, "tests")

from _support import launch_options  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

PORT = sys.argv[1] if len(sys.argv) > 1 else "8599"
OUT = Path(sys.argv[2] if len(sys.argv) > 2 else "C:/Users/Administrator/Desktop/shots")
OUT.mkdir(parents=True, exist_ok=True)
BASE = f"http://127.0.0.1:{PORT}"

# view_key → 侧栏按钮文字
ALL_VIEWS = {
    "knowledge": "知识管理",
    "stats": "数据统计",
    "tasks": "任务中心",
    "nebula": "星云图谱",
    "ai_hub": "AI 能力中心",
    "frontier": "前沿 RAG",
    "ops": "智能运营",
    "decisions": "AI 决策",
    "ecosystem": "平台生态",
    "integrations": "企业集成",
    "production": "生产化中心",
    "system": "系统管理",
}

wanted = sys.argv[3:] or list(ALL_VIEWS)
VIEWS = []
for spec in wanted:
    key, _, tab = spec.partition("@")
    if key in ALL_VIEWS:
        VIEWS.append((spec.replace("@", "_"), ALL_VIEWS[key], tab))


def main() -> int:
    options = launch_options()
    kwargs = {"headless": True}
    if options.get("channel"):
        kwargs["channel"] = options["channel"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(**kwargs)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        for key, label, tab in VIEWS:
            page.goto(BASE, wait_until="domcontentloaded", timeout=120000)
            page.wait_for_timeout(7000)
            btn = page.get_by_role("button", name=label).first
            if not btn.count():
                print("missing", label)
                continue
            btn.click(force=True)
            page.wait_for_timeout(4200)
            if tab:
                tab_el = page.get_by_role("tab", name=tab).first
                if tab_el.count():
                    tab_el.click(force=True)
                    page.wait_for_timeout(2500)
                else:
                    print("missing tab", tab)
            page.screenshot(path=str(OUT / f"{key}.png"))
            print("shot", key)
        browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
