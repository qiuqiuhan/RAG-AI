"""星云知识图谱自检：数据规整、语义配色、脚本转义、HIG 无障碍标记。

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

    print("[2] 语义配色：同类型同色，未知类型有兜底")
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
    for marker in ("CanvasRenderingContext2D", ".createRadialGradient", "requestAnimationFrame",
                   "pointerdown", "wheel", "quadraticCurveTo", "fit()"):
        # CanvasRenderingContext2D 由 getContext 间接体现，宽松匹配
        token = marker if marker != "CanvasRenderingContext2D" else "getContext"
        check(f"渲染/交互要素 {marker}", token in html_text)

    print("[5] 可读性：悬停标签夹紧、统计口径分离、图例文字")
    for marker in ("var minX = half + 10", "topGuard = Math.ceil",
                   "图中展示前 ", "min-height: 34px", "white-space: pre-line",
                   "function drawLabels(", "ctx.fillText(spec.label",
                   "#000000"):
        check(f"可读性/口径标记 {marker}", marker in html_text,
              "模板中缺少：" + marker)

    print("[5b] 深空星云：多团簇、冷色色板、无光晕")
    for marker in ("rgba(84,120,200,.055)", "rgba(96,180,178,.042)",
                   "远层星云晕", "globalCompositeOperation = \"lighter\"",
                   "quadraticCurveTo", "clusterCenters", "#A21CFF", "#8FB6E0"):
        check(f"深空星云标记 {marker}", marker in html_text,
              "模板中缺少：" + marker)
    check("节点不再画光晕", "drawImage(halo(" not in html_text and
          "createRadialGradient(64, 64, 0, 64, 64, 64)" not in html_text)
    check("团心不再是径向渐变辉光", "rgba(255,250,240,.72)" not in html_text)
    check("不再使用浅色星空底", "#F7F9FC" not in html_text)
    check("暗底仍有浅色文字", "#F6EFE6" in html_text and "#FFF3E3" in html_text)
    check("标签默认不铺满画布", "topIds" not in html_text)

    print("[5c] 稀疏图：几个节点时放大节点、常显名称、固定星盘构图")
    for marker in ("var sparse = nodes.length > 0 && nodes.length <= 12",
                   "if (sparse) return;",  # 不跑力导向，避免散成噪点
                   "if (!sparse) normalizeLayout();",
                   "if (sparse) scale = Math.min(scale, 2.0);",
                   "var always = sparse;", "已显示实体名"):
        check(f"稀疏图标记 {marker}", marker in html_text,
              "模板中缺少：" + marker)

    print("[5d] 三维视角：360° 旋转、透视投影、俯仰限制")
    for marker in ("Math.cos(cam.yaw)", "cam.yaw += dx * .0072",
                   "cam.pitch = Math.max(-PITCH_LIMIT",
                   "var PITCH_LIMIT = 1.15", "cam.dist / Math.max(280",
                   "order.sort(function (x, y) { return PROJ[x].z - PROJ[y].z; })",
                   "dblclick", "拖拽旋转 360°", "自动旋转"):
        check(f"三维旋转标记 {marker}", marker in html_text,
              "模板中缺少：" + marker)

    print("[5e] 性能：背景烘焙、星尘精灵、空闲不跑 rAF")
    for marker in ("function paintBackground()", "bgctx.createRadialGradient",
                   "function dustSprite(color)", "spriteCache[key] = c",
                   "ctx.drawImage(dustSprite(g.color), cp.x - size / 2",
                   "if (rafId) return;",
                   "document.addEventListener(\"visibilitychange\"",
                   "clearRect(0, 0, W, H)"):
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
