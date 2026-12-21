"""Playwright UI 冒烟测试：真起 Streamlit，验证主工作台能渲染、侧栏能交互。

CI 里会先执行 ``python -m playwright install chromium``，所以这里默认可用；
本机没装浏览器时打印跳过并正常退出（返回 0），不会因为环境缺依赖把自检挂掉。
服务用动态端口 + 临时数据目录，不碰真实知识库。

    .venv/Scripts/python.exe tests/test_ui_playwright.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _support import free_port, launch_options, wait_http  # noqa: E402

PORT = free_port()
BASE = f"http://127.0.0.1:{PORT}"
_TMP = tempfile.mkdtemp(prefix="myrag-ui-")
SHOT = Path(_TMP) / "ui-failure.png"

passed, failed = 0, 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def check_static() -> None:
    """静态守卫：CUSTOM_CSS 里出现裸尖括号，st.html 会把它当成标签，

    整段 <style> 被丢掉——页面直接退化成 Streamlit 默认样式（曾经踩过：
    一句 CSS 注释里写了 svg 标签名，全站样式集体失效）。这条检查不依赖浏览器。
    """
    # 样式已从 app.py 抽到 assets/styles/app.css（app.py 运行时读文件注入）
    css = Path(ROOT, "assets", "styles", "app.css").read_text(encoding="utf-8")
    stray = [
        line.strip()[:80]
        for line in css.splitlines()
        if "<" in line and "<style>" not in line and "</style>" not in line
    ]
    check("CUSTOM_CSS 不含裸尖括号（否则全站样式失效）", not stray, str(stray[:3]))


def main() -> int:
    check_static()
    options = launch_options()
    if not options:
        print("[跳过] 没有可用的 Chromium/Edge，请先在 CI 执行 playwright install chromium")
        return 0

    env = {
        **os.environ,
        "MYRAG_DATA_DIR": _TMP,
        "AUTH_ENABLED": "false",
        "LLM_API_KEY": "",
        "USE_RERANKER": "false",
        "HF_HUB_OFFLINE": "1",
        "JOBS_ENABLED": "false",
        "TELEMETRY_ENABLED": "false",
        "CACHE_ENABLED": "false",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "streamlit", "run", "app.py",
         "--server.port", str(PORT), "--server.headless", "true",
         "--browser.gatherUsageStats", "false", "--server.fileWatcherType", "none"],
        cwd=ROOT, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )

    try:
        if not wait_http(f"{BASE}/_stcore/health", timeout=120):
            print("Streamlit 没起来：")
            print((proc.stdout.read() or "")[-2000:])
            return 1

        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            launch_kwargs = {"headless": True}
            if options.get("channel"):
                launch_kwargs["channel"] = options["channel"]
            browser = pw.chromium.launch(**launch_kwargs)
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            try:
                page.goto(BASE, wait_until="domcontentloaded", timeout=120000)
                page.wait_for_selector("text=知识管理", timeout=120000)
                check("页面标题正确", "MyRAG" in page.title(), page.title())
                check("侧栏知识管理可见", page.get_by_text("知识管理", exact=True).count() >= 1)
                check("侧栏星云图谱可见", page.get_by_role("button", name="星云图谱").count() >= 1)
                # 侧栏只保留日常要用的目的地：任务中心/企业集成/生产化中心等
                # 已收进「账号菜单 → 管理后台」，命令面板里也仍可搜到。
                direct = ("全部文档", "数据统计", "知识管理", "星云图谱")
                missing = [n for n in direct if page.get_by_role("button", name=n).count() == 0]
                check("菜单入口全部直接可见", not missing, str(missing))
                check("没有重复的更多能力入口", page.get_by_text("更多能力", exact=True).count() == 0)
                page.wait_for_selector("text=问答", timeout=20000)
                check("主区有问答模式", page.get_by_text("问答").count() >= 1)
                check("无前端运行时异常", not errors, str(errors[:2]))

                # 分组层次：小标签（11px、比菜单文字浅且小）承担分层，
                # 不在组与组之间画横线——四条线正是「菜单很乱」的观感来源。
                for group in ("工作台", "知识资产"):
                    check(f"侧栏场景分组 {group}",
                          page.get_by_text(group, exact=True).count() >= 1)
                label_css = page.locator(".nav-sec-title").first.evaluate(
                    "el => { const cs = getComputedStyle(el); return {size: cs.fontSize, weight: cs.fontWeight,"
                    " color: cs.color}; }"
                )
                item_css = page.get_by_role("button", name="数据统计").first.evaluate(
                    "el => { const cs = getComputedStyle(el.querySelector('p'));"
                    " return {size: cs.fontSize, color: cs.color}; }"
                )
                check("分组标题明显小于菜单文字",
                      float(label_css["size"].replace("px", "")) <= 11.5, str(label_css))
                check("分组标题比菜单文字浅", label_css["color"] != item_css["color"],
                      f"{label_css['color']} vs {item_css['color']}")
                borders = page.evaluate("""() => [...document.querySelectorAll(
                    'div[class*="st-key-nav_sec_"]')].map(el => getComputedStyle(el).borderTopWidth)""")
                check("分组之间不再画横线", all(b in ("0px", "0px 0px 0px") for b in borders),
                      str(borders))

                # 选中项：极浅蓝实心块 + 近黑文字（只保留一处彩度），
                # 不再用蓝底 + 蓝条 + 蓝字三重强调；也不再退回中性灰（整栏会发灰）。
                selected = page.locator('div[class*="st-key-nav_all"] button').first
                if selected.count():
                    sel_css = selected.evaluate(
                        "el => ({bg: getComputedStyle(el).backgroundColor,"
                        " img: getComputedStyle(el).backgroundImage,"
                        " shadow: getComputedStyle(el).boxShadow,"
                        " color: getComputedStyle(el.querySelector('p')).color,"
                        " radius: getComputedStyle(el).borderRadius,"
                        " h: getComputedStyle(el).minHeight})"
                    )
                    check("选中项为浅蓝实心块",
                          "rgb(237, 243, 254)" in sel_css["bg"] and sel_css["img"] == "none",
                          f"{sel_css['bg']} / {sel_css['img'][:60]}")
                    check("选中项不再有蓝色左条", "rgb(0, 113, 227)" not in sel_css["shadow"],
                          sel_css["shadow"][:80])
                    _rgb = [
                        int(v) for v in sel_css["color"]
                        .replace("rgb(", "").replace(")", "").split(",")
                    ]
                    check("选中项文字为深色（不是蓝字）", max(_rgb) < 90, sel_css["color"])
                    check("导航行高 32px", "32px" in sel_css["h"], sel_css["h"])

                # 苹果式切换动效：分段控件与导航按钮都必须带缓动补间，
                # 且选中态有回弹动画（防止样式被后续改造误删导致「硬切」）。
                seg_btn = page.locator('[role="radiogroup"] button[data-selected="true"]').first
                if seg_btn.count():
                    seg_css = seg_btn.evaluate(
                        "el => ({t: getComputedStyle(el).transition, a: getComputedStyle(el).animationName})"
                    )
                    check("分段控件有缓动补间", "background-color" in seg_css["t"] and "0.28s" in seg_css["t"],
                          seg_css["t"][:80])
                    # 选中胶囊改为 280ms + 强调曲线补间：回弹关键帧在 12px 中文
                    # 上会让胶囊边缘反复发虚，已按动效规范去掉缩放。
                    check("分段选中态走强调曲线补间",
                          "cubic-bezier(0.2, 0, 0, 1)" in seg_css["t"], seg_css["t"][:80])
                nav_btn = page.get_by_role("button", name="数据统计").first
                nav_css = nav_btn.evaluate("el => getComputedStyle(el).transition")
                check("导航按钮有 transform 缓动", "transform" in nav_css and "cubic-bezier" in nav_css,
                      nav_css[:80])

                # 点击涟漪层：按下瞬间可见，松手后由 rerun 接住新状态
                suggest_btn = page.locator('div[class*="st-key-suggest_"] button').first
                if suggest_btn.count():
                    ripple_css = suggest_btn.evaluate(
                        "el => ({p: getComputedStyle(el).position,"
                        " bg: getComputedStyle(el, '::before').backgroundImage})"
                    )
                    check("建议按钮有点击涟漪层",
                          ripple_css["p"] == "relative" and "radial-gradient" in ripple_css["bg"],
                          str(ripple_css)[:100])

                # 常驻导航：点「数据统计」后主区切换成统计面板，而不是弹窗
                page.get_by_role("button", name="数据统计").first.click(timeout=20000)
                page.wait_for_timeout(1500)
                check("主区切换到数据统计",
                      page.get_by_text("知识库统计", exact=True).count() >= 1
                      and page.get_by_text("返回知识库", exact=True).count() >= 1)
                # 导航同一时刻只能有一个选中项：之前「全部文档」看 doc_filter、
                # 其它入口看 workspace_view，点进数据统计会同时亮两个。
                # Streamlit 切换视图时会留一个 0×0 的同名节点，只统计可见按钮。
                check("导航同时只有一个选中项", page.evaluate("""() => {
                    return [...document.querySelectorAll(
                        'div.st-key-nav_col button[data-testid="stBaseButton-primary"]')]
                        .filter(b => b.getBoundingClientRect().width > 2).length;
                }""") == 1, "可见选中项数量")
                # 工作区视图默认占满右侧两栏，右栏助手不占位
                check("工作区视图占满右侧两栏", page.evaluate("""() => {
                    const lib = document.querySelector('.st-key-lib_col');
                    const shell = document.querySelector('.st-key-shell');
                    if (!lib || !shell) return false;
                    const l = lib.getBoundingClientRect(), s = shell.getBoundingClientRect();
                    return (s.right - l.right) < 40 && l.width > s.width * .6;
                }"""))
                check("助手默认不占位", page.evaluate("""() => {
                    const c = document.querySelector('.st-key-chat_col');
                    return !c || c.getBoundingClientRect().width < 2;
                }"""))
                if page.get_by_role("button", name="问助手").count():
                    page.get_by_role("button", name="问助手").first.click()
                    page.wait_for_timeout(2500)
                    check("问助手可调出右栏", page.evaluate("""() => {
                        const c = document.querySelector('.st-key-chat_col');
                        return !!c && c.getBoundingClientRect().width > 200;
                    }"""))
                    if page.locator('div.st-key-assist_collapse button').count():
                        page.locator('div.st-key-assist_collapse button').first.click()
                        page.wait_for_timeout(2500)
                        check("收起助手后重新铺满两栏", page.evaluate("""() => {
                            const lib = document.querySelector('.st-key-lib_col');
                            const shell = document.querySelector('.st-key-shell');
                            if (!lib || !shell) return false;
                            return (shell.getBoundingClientRect().right
                                    - lib.getBoundingClientRect().right) < 40;
                        }"""))
                else:
                    check("问助手入口存在", False, "工具栏没有问助手按钮")
                view_box = page.locator('div[class*="st-key-workspace_view_"]').first
                if view_box.count():
                    view_motion = view_box.evaluate(
                        "el => { const s = getComputedStyle(el); return {"
                        " n: s.animationName, d: s.animationDuration, t: s.animationTimingFunction}; }"
                    )
                    check("主区视图有进入动画",
                          "am-enter-up" in view_motion["n"], view_motion["n"])
                    # v4 起主区视图主动去掉了模糊桥（大面积 filter 每帧重光栅化，实测掉到 22ms+
                    # 帧间隔），改为单条 220ms 轻上浮；这里断言「只有一条动画、不带模糊桥」
                    check("主区视图只跑一条进入动画（不叠模糊桥）",
                          "am-blur-bridge" not in view_motion["n"]
                          and "," not in view_motion["n"], view_motion["n"])
                    check("主区视图切换 220ms 收敛",
                          view_motion["d"].replace(" ", "").startswith("0.22s"),
                          view_motion["d"])
                    check("主区视图用强调型曲线",
                          view_motion["t"].replace(" ", "").startswith("cubic-bezier(0.2,0,0,1)"),
                          view_motion["t"])
                    # 无障碍：系统开启「减少动态效果」时应降级为 100ms 纯淡入
                    page.emulate_media(reduced_motion="reduce")
                    rm_motion = view_box.evaluate(
                        "el => { const s = getComputedStyle(el); return {"
                        " n: s.animationName, d: s.animationDuration, f: s.filter}; }"
                    )
                    check("减少动态效果时降级为 100ms 淡入",
                          "am-crossfade" in rm_motion["n"]
                          and rm_motion["d"].replace(" ", "").startswith("0.1s"),
                          f"{rm_motion['n']} / {rm_motion['d']}")
                    check("减少动态效果时不做模糊",
                          "blur" not in rm_motion["f"], rm_motion["f"])
                    page.emulate_media(reduced_motion="no-preference")
                page.get_by_role("button", name="返回知识库").first.click(timeout=20000)
                page.wait_for_timeout(1200)
                check("能返回知识库首页",
                      page.get_by_text("文档总数").count() >= 1)

                # 星云图谱：独立工作区可直接打开，空库时给出构建引导
                page.get_by_role("button", name="星云图谱").first.click(timeout=20000)
                page.wait_for_timeout(1200)
                check("星云图谱视图可打开",
                      page.get_by_text("星云知识图谱", exact=True).count() >= 1)
                check("星云图谱空态有构建引导",
                      page.get_by_text("图谱还是空的", exact=False).count() >= 1)
                check("星云视图无通用占位文案",
                      page.get_by_text("这里是常驻工作区", exact=False).count() == 0)
                chat_nodes = page.locator("div.st-key-chat_col")
                chat_visible = any(
                    chat_nodes.nth(i).is_visible() for i in range(chat_nodes.count())
                )
                check("星云视图收起右侧助手栏", not chat_visible,
                      f"残留可见节点 {chat_nodes.count()}")
                lib_box = page.locator("div.st-key-lib_col").first.bounding_box()
                check("星云画布占据右侧两栏",
                      bool(lib_box and lib_box["width"] > 900), str(lib_box))

                # HIG 按钮层级：主操作 Filled 蓝色，点击区域 ≥44px。
                fill_btn = page.locator(
                    'div.st-key-nebula_actions button[data-testid="stBaseButton-primary"]'
                ).first
                if fill_btn.count():
                    btn_css = fill_btn.evaluate(
                        "el => { var s = getComputedStyle(el); "
                        "return {bg: s.backgroundImage, h: s.minHeight}; }"
                    )
                    check("主操作为 Filled 蓝色按钮",
                          "gradient" in btn_css["bg"] and "113, 227" in btn_css["bg"],
                          str(btn_css))
                    check("主操作点击高度≥44px", "44" in btn_css["h"], btn_css["h"])
                page.get_by_role("button", name="星云图谱").first.click(timeout=20000)
                page.wait_for_timeout(800)

                # 前沿 RAG / AI 决策 / 平台生态 三个入口已下线，代码保留、菜单不出现
                check("已下线入口不再出现在侧栏",
                      page.get_by_role("button", name="前沿 RAG").count() == 0
                      and page.get_by_role("button", name="AI 决策").count() == 0
                      and page.get_by_role("button", name="平台生态").count() == 0)

                # 右栏面板切换：助手 ↔ 文档详情（空库时详情显示未选中文档的空态）
                detail_tabs = page.get_by_role("radio", name="详情")
                if detail_tabs.count() == 0:
                    detail_tabs = page.get_by_text("详情", exact=True)
                if detail_tabs.count() >= 1:
                    detail_tabs.first.click(timeout=20000)
                    page.wait_for_timeout(900)
                    check("详情面板可切换",
                          page.get_by_text("还没有选中文档").count() >= 1
                          or page.get_by_text("最近活动").count() >= 1)
                    back_tabs = page.get_by_role("radio", name="助手")
                    if back_tabs.count() == 0:
                        back_tabs = page.get_by_text("助手", exact=True)
                    back_tabs.first.click(timeout=20000)
                    page.wait_for_timeout(700)
                    check("可切回AI助手", page.get_by_text("你可以试试").count() >= 1)
            except Exception as exc:
                check("UI 冒烟无异常", False, f"{type(exc).__name__}: {exc}")
                try:
                    page.screenshot(path=str(SHOT), full_page=True)
                    print(f"失败截图：{SHOT}")
                except Exception:
                    pass
            finally:
                browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)

    print(f"\n通过 {passed}，失败 {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
