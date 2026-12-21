"""临时脚本：进入星云图谱，找出枢纽节点并选中，截图看标签表现。"""
import sys
sys.path.insert(0, "tests")
from _support import launch_options
from playwright.sync_api import sync_playwright

OUT = sys.argv[1] if len(sys.argv) > 1 else "C:/Users/Administrator/Desktop/shots/nebula_pick.png"
options = launch_options()
kwargs = {"headless": True}
if options.get("channel"):
    kwargs["channel"] = options["channel"]

with sync_playwright() as pw:
    b = pw.chromium.launch(**kwargs)
    p = b.new_page(viewport={"width": 1440, "height": 900})
    p.goto("http://127.0.0.1:8599", wait_until="domcontentloaded", timeout=120000)
    p.wait_for_timeout(7000)
    p.get_by_role("button", name="星云图谱").first.click(force=True)
    p.wait_for_timeout(6000)
    frame_el = p.query_selector('iframe[data-testid="stIFrame"]')
    if not frame_el:
        print("no iframe")
        raise SystemExit(1)
    box = frame_el.bounding_box()
    print("iframe box", box)
    frame = frame_el.content_frame() or next(f for f in p.frames if f.url == "about:srcdoc")
    tip_js = "() => { const t = document.getElementById('tip'); return t && t.classList.contains('on') ? (document.getElementById('tipStat')||{}).textContent : ''; }"
    best = (0, 0, 0)   # degree, x, y
    step = 26
    x = 12
    while x < box["width"] - 12:
        y = 90
        while y < box["height"] - 40:
            p.mouse.move(box["x"] + x, box["y"] + y)
            stat = frame.evaluate(tip_js)
            if stat:
                deg = 0
                if "关系" in stat:
                    try:
                        deg = int(stat.split("关系")[1].split("·")[0].strip())
                    except Exception:
                        deg = 0
                if deg > best[0]:
                    best = (deg, x, y)
            y += step
        x += step
    print("best hub", best)
    if best[0]:
        p.mouse.click(box["x"] + best[1], box["y"] + best[2])
        p.wait_for_timeout(1200)
        p.mouse.move(box["x"] + best[1] + 6, box["y"] + best[2] + 6)
        p.wait_for_timeout(600)
    p.screenshot(path=OUT)
    print("saved", OUT)
    b.close()
