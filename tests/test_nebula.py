"""星云知识图谱自检：数据规整、语义配色、脚本转义、HIG 无障碍标记、记忆星图皮肤。

不依赖浏览器与真实知识库，纯 Python 即可跑；CI 与 --quick 都会执行。

    .venv/Scripts/python.exe tests/test_nebula.py
"""

from __future__ import annotations

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ.setdefault("MYRAG_DATA_DIR", tempfile.mkdtemp(prefix="myrag-nebula-"))

from src import nebula  # noqa: E402

passed, failed = 0, 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def main() -> int:
    print("[1] 数据规整：实体/关系映射、度数与去重")
    entities = [
        {"id": "a", "name": "AI 助手", "type": "产品", "mentions": 9,
         "documents": ["d1"], "description": "智能问答"},
        {"id": "b", "name": " RAG  检索 ", "type": "concept", "mentions": 5,
         "documents": ["d2", "d3"], "description": "检索增强"},
        {"id": "c", "name": "知识库", "type": "文档", "mentions": 3,
         "documents": [], "description": ""},
        {"id": "c2", "name": "说明书", "type": "文档", "mentions": 2,
         "documents": [], "description": ""},
        {"id": "d", "name": "", "type": "概念", "mentions": 1, "documents": []},
    ]
    relations = [
        {"source": "AI 助手", "target": "RAG 检索", "type": "使用"},
        {"source": "RAG 检索", "target": "知识库", "type": "依赖"},
        {"source": "RAG检索", "target": "知识库", "type": "依赖"},  # 归一化后重复
        {"source": "AI 助手", "target": "不存在", "type": "相关"},  # 端点缺失
        {"source": "知识库", "target": "知识库", "type": "自环"},    # 自环
    ]
    graph = nebula.prepare(entities, relations)
    check("空名实体被丢弃", len(graph["nodes"]) == 4, str(graph["nodes"]))
    check("关系按名称归一化去重", len(graph["edges"]) == 2, str(graph["edges"]))
    check("中英文类型别名映射", graph["nodes"][1]["type"] == "概念",
          str(graph["nodes"][1]))
    check("度数反映连接数", graph["nodes"][1]["degree"] == 2,
          str(graph["nodes"][1]["degree"]))
    check("文档数保留", graph["nodes"][1]["docs"] == 2)
    check("类型计数按数量排序", list(graph["types"])[0] == "文档", str(graph["types"]))
    # 同文档共现丝线：同一篇文档里的实体要能织出额外的淡线，且不重复显式关系。
    doc_entities = [
        {"name": f"实体{i}", "type": "概念", "mentions": 1, "documents": ["same-doc"]}
        for i in range(6)
    ]
    doc_graph = nebula.prepare(doc_entities, [
        {"source": "实体0", "target": "实体1", "type": "相关"},
    ])
    thread_pairs = {tuple(sorted(pair)) for pair in doc_graph["threads"]}
    check("同文档实体生成共现丝线", len(doc_graph["threads"]) >= 4,
          str(doc_graph["threads"]))
    check("共现丝线端点不越界", all(
        0 <= a < len(doc_graph["nodes"]) and 0 <= b < len(doc_graph["nodes"]) and a != b
        for a, b in doc_graph["threads"]), str(doc_graph["threads"]))
    check("共现丝线不重复显式关系", (0, 1) not in thread_pairs, str(thread_pairs))
    check("显式关系数不被丝线污染", len(doc_graph["edges"]) == 1,
          str(doc_graph["edges"]))
    check("无文档实体不生成丝线",
          nebula.prepare([{"name": "A", "type": "概念"}, {"name": "B", "type": "概念"}], [])["threads"] == [])

    print("[2] 语义配色：同类型同色，未知类型有兜底（数据层保留，画布用墨黑 + 荧光黄表现）")
    by_type = {node["type"]: node["color"] for node in graph["nodes"]}
    check("产品使用亮金", by_type.get("产品") == "#FFC400", str(by_type))
    check("文档使用蓝", by_type.get("文档") == "#2E7BFF", str(by_type))
    check("概念使用亮紫", by_type.get("概念") == "#A21CFF", str(by_type))
    unknown = nebula.prepare([{"name": "X", "type": "稀有类型", "mentions": 1}], [])
    check("未知类型回退灰色", unknown["nodes"][0]["color"] == "#8592A6")

    print("[3] HTML 生成：注入防护与 HIG 标记")
    hostile = "</script><script>window.__pwned=1</script>"
    html_text = nebula.build_html(
        [{"name": hostile, "type": "概念", "mentions": 1, "documents": []}],
        [], kb_name="产品 手册", height=520,
    )
    check("脚本标签只有一个", html_text.count("</script>") == 1,
          str(html_text.count("</script>")))
    check("恶意标签未进入脚本", "<script>" not in html_text.split("<script>", 1)[1],
          "仍存在注入的 script 开标签")
    check("高度参数已注入", "__HEIGHT__" not in html_text and "520px" in html_text)
    check("知识库名已转义", "__KBNAME__" not in html_text and "产品 手册" in html_text)
    for marker in ("prefers-reduced-motion", "aria-label", "role=\"img\"",
                   "aria-live", "aria-pressed", "focus-visible", "适应视图", "自动旋转"):
        check(f"HIG/无障碍标记 {marker}", marker in html_text)

    print("[4] 交互与渲染要素")
    for marker in ("getContext", ".createRadialGradient", "requestAnimationFrame",
                   "pointerdown", "wheel", "ctx.lineTo(", "fit()", "drawCallout("):
        check(f"渲染/交互要素 {marker}", marker in html_text)

    print("[5] 可读性：悬停标签夹紧、统计口径分离、图例文字")
    for marker in ("var safeTop = topGuard + 2", "topGuard = Math.ceil(hudRect.bottom",
                   "图中展示前 ", "min-height: 34px", "white-space: pre-line",
                   "function drawLabels(", "ctx.fillText(eyeText, lx",
                   "ctx.fillText(name, lx", "hits(rect)", "boxW + 16"):
        check(f"可读性/口径标记 {marker}", marker in html_text,
              "模板中缺少：" + marker)

    print("[5b] 记忆星图皮肤：纸白底、墨黑发丝网、荧光黄标记")
    for marker in ("--paper: #F3F3F1", "--acid: #EEFF00", "--ink: #121210",
                   "var PAPER = \"#F3F3F1\"", "var ACID = \"#EEFF00\"",
                   "STARMAP COVERAGE", "入图覆盖", "RECALL MATRIX", "关系基质",
                   "MEMORY TOPOLOGY", "记忆拓扑", "MEMORY STARGRAPH",
                   "function drawHot(", "function drawGlyph(", "function drawBrackets(",
                   "hexPath(", "setLineDash([9, 6])", "e.sigLen", "e.sigT",
                   "rgba(255,255,255,.95)", "bgctx.fillStyle = PAPER",
                   "YAW ", "ZOOM ", "FPS"):
        check(f"记忆星图标记 {marker}", marker in html_text,
              "模板中缺少：" + marker)
    check("不再使用深空渐变光雾", "rgba(84,120,200,.055)" not in html_text and
          "rgba(96,180,178,.042)" not in html_text)
    check("不再烘焙深空星场与星尘精灵", "function dustSprite(" not in html_text and
          "function coreSprite(" not in html_text and "function paintBackground()" in html_text)
    check("节点不再画光晕", "drawImage(halo(" not in html_text and
          "createRadialGradient(64, 64, 0, 64, 64, 64)" not in html_text)
    check("不再使用纯黑舞台底", "background: #000" not in html_text and
          "rgba(255,250,240,.72)" not in html_text)
    check("标签默认不铺满画布", "topIds" not in html_text)
    print("[5b-2] 致密丝团构图：黄金角圆盘、同文档丝线、散落荧光笔触与墨点")
    for marker in ("function discLayout(",
                   "if (nodes.length > 24) { discLayout(); return; }",
                   "var lobes = [", "r: .64, w: .30", "r: .46, w: .18",
                   "z: -.24, r: .46", "var zf = 1 - 2 * t",
                   "Math.pow(.10 + .90 * rnd(), .3333)",
                   "var z = lobes[li].z + zf * rr", "n.z = z * R",
                   "k * 2.399963 + li * 1.13", "k % 17 === 7",
                   "DATA.threads", "var threads = (DATA.threads || [])",
                   "threads.forEach(function (e)", "function spreadBeacons(",
                   "var motes = [];", "Math.min(fitX, fitY) * .96",
                   "e.sigW = 2.7 + ((ei * 13) % 4) * .42"):
        check(f"致密丝团标记 {marker}", marker in html_text,
              "模板中缺少：" + marker)
    check("不再使用旧的长程斥力参数", "f = (250 * a) / d2" not in html_text)
    check("轮廓不再拉扁成横椭圆", "Math.cos(ang) * rad * 1.06" not in html_text and
          "Math.sin(ang) * rad * .73" not in html_text)
    check("不再把纵深压成薄片（侧视不扁）",
          "(rnd() - .5) * 76" not in html_text and
          "(rnd() - .5) * 72" not in html_text)
    check("节点不再是旧的大半径", "Math.min(6.2, 5.6" not in html_text and
          "Math.min(3.4, .85 + Math.sqrt" in html_text)

    print("[5c] 稀疏图：几个节点时放大节点、常显名称、固定星盘构图")
    for marker in ("var sparse = nodes.length > 0 && nodes.length <= 12",
                   "if (sparse) return;",  # 不跑力导向，避免散成噪点
                   "if (!sparse) normalizeLayout();",
                   "if (sparse) {",
                   "var always = sparse;", "已显示实体名"):
        check(f"稀疏图标记 {marker}", marker in html_text,
              "模板中缺少：" + marker)

    print("[5d] 三维视角：360° 旋转、透视投影、俯仰限制")
    for marker in ("Math.cos(cam.yaw)", "cam.yaw += dx * .0072",
                   "cam.pitch = Math.max(-PITCH_LIMIT",
                   "var PITCH_LIMIT = 1.15", "cam.dist / Math.max(280",
                   "order.sort(function (x, y) { return PROJ[x].z - PROJ[y].z; })",
                   "dblclick", "拖拽旋转 360°", "自动旋转", "cam.fx", "cam.fy",
                   "var autoRotate = !reduce", "function syncSpin()",
                   "STOP / 停止旋转", "if (autoRotate && !paused && hover < 0"):
        check(f"三维旋转标记 {marker}", marker in html_text,
              "模板中缺少：" + marker)

    print("[5e] 性能：背景烘焙、空闲不跑 rAF、拖动轻量帧")
    for marker in ("function paintBackground()", "bgctx.createRadialGradient",
                   "grain = Math.min(14000", "if (rafId) return;",
                   "document.addEventListener(\"visibilitychange\"",
                   "clearRect(0, 0, W, H)", "liteUntil", "ctx.globalAlpha"):
        check(f"性能标记 {marker}", marker in html_text,
              "模板中缺少：" + marker)
    check("边线不再逐条阴影", "ctx.shadowColor = active" not in html_text)
    check("铺满模式高度为 100%",
          "100%" in nebula.build_html(
              [{"name": "A", "type": "概念", "mentions": 1}], [], height=0))

    print("[6] 隐私：画布完全离线，不发起任何外部请求")
    for token in ("fetch(", "XMLHttpRequest", "http://", "https://",
                  "<script src", "@import", "url("):
        check(f"无外部请求标记 {token}", token not in html_text,
              "模板中出现了：" + token)

    print(f"\n结果：{passed} 通过，{failed} 失败")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())