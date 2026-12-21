"""星云知识图谱：把实体关系渲染成可 360° 旋转的知识星图。

视觉目标：接近深空星云摄影——纯黑底、暖橙与品红的星云光雾、细小发光节点、
弯曲细线织成的网络、散布星尘。文字默认只留一行统计，悬停才显示实体名，
避免标签把画面压成表格。

实现是纯前端单文件（Canvas + 原生 JS）：无 CDN、无 fetch/XHR、无外链字体图片，
离线可用。后端实体/关系来自 ``src.kg``，读取仍由调用方负责权限校验。

三维与性能：实体在三维空间里做力导向布局，相机可以绕 Y 轴 360° 旋转、上下俯仰；
投影带透视，近大远小、远处变暗，转起来才有体积感。为了让「点进来」不卡：
背景星云与星尘烘焙在一张独立画布上（只在改尺寸时重绘），节点光晕预渲染成
离屏精灵，边线不再用 shadowBlur，且没有交互时不跑 rAF。

可读性没有放弃：图例给出类型与数量、悬停提示给出类型/提及/关系/文档数，
画布有 role/aria-label 与屏幕阅读器摘要；动效可暂停并尊重「减弱动态效果」。
"""

from __future__ import annotations

import html
import json
import re

# 星云色板：黑底上要够亮、够分得开，又别像霓虹灯。
# 主色用绿（章节）、橙（概念）、红（文档）三原色打底，其余类型取邻近但错开的色相，
# 保证同屏十几个类型两两之间色相至少差 20°，放大看也是「有颜色的光点」而不是灰雾。
# 用接近纯色的高彩度值：之前偏粉偏灰的中间色在黑底、半透明叠色下会被洗成「不够红」。
PALETTE: dict[str, str] = {
    "章": "#FF0000",
    "条": "#FF5A17",
    "文档": "#2E7BFF",
    "概念": "#A21CFF",
    "章节": "#FF2E7E",
    "人物": "#FF6FB5",
    "组织": "#00B8F0",
    "地点": "#00D8A0",
    "产品": "#FFC400",
    "型号": "#FF9330",
    "指标": "#5B4BFF",
    "事件": "#FF2ECC",
    "条款": "#C8AF63",
    "其他": "#8592A6",
}

# 兼容旧版知识图谱的类型命名，避免图里出现一串灰色「其他」。
_ALIASES: dict[str, str] = {
    "doc": "文档", "document": "文档", "section": "章节", "chapter": "章",
    "article": "条", "clause": "条款",
    "person": "人物", "org": "组织", "organization": "组织",
    "location": "地点", "place": "地点", "product": "产品",
    "model": "型号", "metric": "指标", "concept": "概念",
    "event": "事件",
}

MAX_NODES = 240


def _normalize(name: str) -> str:
    return re.sub(r"\s+", "", str(name or "")).strip().lower()[:80]


def _type_of(raw: str) -> str:
    text = str(raw or "").strip()
    return _ALIASES.get(text.lower(), text or "其他")


def prepare(entities: list[dict], relations: list[dict]) -> dict:
    """把 kg 的实体/关系规整为前端可直接消费的图数据（含截断统计）。"""
    picked = list(entities or [])[:MAX_NODES]
    nodes: list[dict] = []
    by_key: dict[str, int] = {}
    for item in picked:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        key = _normalize(name)
        if key in by_key:
            continue
        kind = _type_of(item.get("type"))
        nodes.append({
            "i": len(nodes),
            "name": name[:80],
            "type": kind,
            "color": PALETTE.get(kind, PALETTE["其他"]),
            "mentions": max(0, int(item.get("mentions") or 0)),
            "docs": len(item.get("documents") or []),
            "desc": str(item.get("description") or "")[:180],
        })
        by_key[key] = len(nodes) - 1

    edges: list[dict] = []
    seen: set[tuple[int, int, str]] = set()
    for rel in relations or []:
        source = _normalize(rel.get("source") or rel.get("from"))
        target = _normalize(rel.get("target") or rel.get("to"))
        left, right = by_key.get(source), by_key.get(target)
        if left is None or right is None or left == right:
            continue
        label = str(rel.get("type") or "相关").strip()[:20] or "相关"
        key = (min(left, right), max(left, right), label)
        if key in seen:
            continue
        seen.add(key)
        edges.append({"s": left, "t": right, "label": label})

    degree: dict[int, int] = {}
    for edge in edges:
        degree[edge["s"]] = degree.get(edge["s"], 0) + 1
        degree[edge["t"]] = degree.get(edge["t"], 0) + 1
    for node in nodes:
        node["degree"] = degree.get(node["i"], 0)

    types: dict[str, int] = {}
    for node in nodes:
        types[node["type"]] = types.get(node["type"], 0) + 1
    return {
        "nodes": nodes,
        "edges": edges,
        "types": dict(sorted(types.items(), key=lambda kv: -kv[1])),
        "total_entities": len(entities or []),
        "total_relations": len(relations or []),
    }


def build_html(
    entities: list[dict],
    relations: list[dict],
    *,
    kb_name: str = "",
    height: int = 560,
) -> str:
    """生成完整 HTML 文档，交给 ``st.components.v1.html`` 渲染。

    ``height=0`` 表示「铺满 iframe」：舞台用 100% 高度，由外层容器决定尺寸，
    这样沉浸式视图可以让画布吃掉整块剩余视口，而不是固定 720px 只露出半张图。
    """
    graph = prepare(entities, relations)
    payload = json.dumps(graph, ensure_ascii=False, separators=(",", ":"))
    # 实体名来自用户数据：把所有 "<" 转成 JSON 的 \u003c 转义，
    # 这样 payload 里不可能出现可闭合脚本块的标签。
    payload = payload.replace("<", "\\u003c")
    safe_name = html.escape(str(kb_name or "")[:60])
    stage_h = f"{int(height)}px" if height else "100%"
    # 铺满模式（沉浸视图）外面已经有工具栏，画布里的标题/副标题就是重复信息，
    # 只保留右上角的类型图例；独立嵌入时仍然给完整标题。
    stage_cls = "stage stage--minimal" if height == 0 else "stage"
    return _TEMPLATE.replace("__HEIGHT__", stage_h).replace(
        "__KBNAME__", safe_name
    ).replace("__STAGECLS__", stage_cls).replace("__DATA__", payload)


_TEMPLATE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  :root {
    --nb-ink: #F6EFE6;
    --nb-muted: #9C938C;
    --nb-ease: cubic-bezier(.22,1,.36,1);
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; height: 100%; overflow: hidden; background: #000; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI",
                 "PingFang SC", "Microsoft YaHei", sans-serif;
    color: var(--nb-ink);
  }
  .stage { position: relative; width: 100%; height: __HEIGHT__; overflow: hidden;
           border-radius: 18px; border: 1px solid rgba(255,255,255,.06);
           isolation: isolate; background: #000;
           box-shadow: 0 24px 90px rgba(0,0,0,.65), inset 0 0 160px rgba(0,0,0,.9); }
  .stage canvas { position: absolute; inset: 0; display: block; width: 100%; height: 100%; }
  #bg { pointer-events: none; }
  #sky { touch-action: none; cursor: grab; }
  #sky.dragging { cursor: grabbing; }
  #sky:focus-visible { outline: 2px solid rgba(255,179,64,.7); outline-offset: -2px; }

  .topbar { position: absolute; inset: 14px 18px auto; display: flex; align-items: flex-start;
            justify-content: space-between; gap: 14px; pointer-events: none; z-index: 3; }
  .topbar > div:first-child { min-width: 0; max-width: 54%; }
  /* 沉浸模式：外部工具栏已经有标题与统计，画布里不再重复第二遍 */
  .stage--minimal .topbar {justify-content: flex-end;}
  .stage--minimal .topbar > div:first-child {display: none;}
  .title { font-size: 12px; font-weight: 600; letter-spacing: .02em; color: rgba(246,239,230,.92);
           text-shadow: 0 1px 10px rgba(0,0,0,.9); }
  .subtitle { font-size: 10.5px; color: rgba(255,236,214,.44); margin-top: 5px; line-height: 1.5;
              white-space: pre-line; letter-spacing: .01em; }
  .title b { color: rgba(255,196,110,.86); font-weight: 600; }

  .legend { pointer-events: auto; display: flex; flex-wrap: wrap; justify-content: flex-end;
            gap: 4px 10px; max-width: 46%; padding-top: 2px; }
  .stage--minimal .legend {max-width: 100%;}
  .chip { display: inline-flex; align-items: center; gap: 6px; padding: 5px 7px;
          min-height: 34px; border: 1px solid transparent; border-radius: 999px;
          background: transparent; color: rgba(240,226,210,.50); font-size: 10.5px;
          cursor: pointer; transition: color 140ms var(--nb-ease),
          border-color 140ms var(--nb-ease), background-color 140ms var(--nb-ease); }
  .chip:hover { color: rgba(255,241,226,.88); border-color: rgba(255,180,90,.22);
                background: rgba(255,160,60,.05); }
  .chip[aria-pressed="true"] { color: rgba(255,214,160,.95);
                               border-color: rgba(255,180,90,.34);
                               background: rgba(255,160,60,.09); }
  .chip:focus-visible { outline: 2px solid rgba(255,179,64,.7); outline-offset: 2px; }
  .dot { width: 6px; height: 6px; border-radius: 50%; background: var(--c);
         box-shadow: 0 0 7px var(--c), 0 0 14px var(--c); flex: 0 0 auto; }

  .hint { position: absolute; left: 18px; bottom: 14px; z-index: 3;
          font-size: 10px; letter-spacing: .02em; color: rgba(255,236,214,.30);
          pointer-events: none; transition: opacity 600ms var(--nb-ease); }
  .hint.off { opacity: 0; }
  .hint b { color: #8FB6E0; opacity: .78; font-weight: 600; }

  .tools { position: absolute; right: 16px; bottom: 12px; display: flex; gap: 4px; z-index: 3; }
  .tool { pointer-events: auto; border: 1px solid transparent; border-radius: 9px;
          background: rgba(8,6,5,.35); color: rgba(240,226,210,.48); font-size: 10.5px;
          padding: 6px 10px; min-height: 34px; cursor: pointer;
          backdrop-filter: blur(8px); transition: color 140ms var(--nb-ease),
          background-color 140ms var(--nb-ease); }
  .tool:hover { color: rgba(255,241,226,.9); background: rgba(30,22,16,.55); }
  .tool[aria-pressed="true"] { color: rgba(255,214,160,.95);
                               border-color: rgba(255,180,90,.28);
                               background: rgba(255,160,60,.10); }
  .tool:focus-visible { outline: 2px solid rgba(255,179,64,.7); outline-offset: 2px; }

  .tip { position: absolute; z-index: 5; min-width: 170px; max-width: 250px;
         padding: 10px 12px; border: 1px solid rgba(255,210,160,.16); border-radius: 11px;
         background: rgba(4,4,5,.92); backdrop-filter: blur(14px);
         box-shadow: 0 14px 40px rgba(0,0,0,.7); pointer-events: none; opacity: 0;
         transform: translate3d(0,4px,0); transition: opacity 130ms var(--nb-ease),
         transform 130ms var(--nb-ease); }
  .tip.on { opacity: 1; transform: translate3d(0,0,0); }
  /* 选中后提示卡停靠左下角：跟着指针会把节点自己和邻居名字全遮住 */
  .tip.docked { min-width: 210px; max-width: 280px; }
  .tip.docked .tip-hint { color: #A08F7C; }
  .tip-name { font-size: 12.5px; font-weight: 600; line-height: 1.4; word-break: break-word;
              color: #FFF3E3; }
  .tip-meta { display: flex; align-items: center; gap: 8px; margin-top: 5px;
              font-size: 10px; color: #B9AB9B; }
  .tip-kind { display: inline-flex; align-items: center; gap: 5px; }
  .tip-desc { font-size: 10px; color: #B9AB9B; line-height: 1.5; margin-top: 6px; }
  .tip-hint { font-size: 9.5px; color: #7D7369; margin-top: 7px; }

  .sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
             overflow: hidden; clip: rect(0,0,0,0); white-space: nowrap; border: 0; }
  @media (prefers-reduced-motion: reduce) {
    * { animation: none !important; transition: none !important; }
  }
</style>
</head>
<body>
<div class="__STAGECLS__" id="stage">
  <canvas id="bg" aria-hidden="true"></canvas>
  <canvas id="sky" tabindex="0" role="img"
          aria-label="三维星云知识图谱：颜色表示实体类型。拖拽画布可 360 度旋转观察，滚轮缩放，悬停查看实体，点击选中节点。"></canvas>

  <div class="topbar">
    <div>
      <div class="title">星云知识图谱 <b>__KBNAME__</b></div>
      <div class="subtitle" id="subtitle"></div>
    </div>
    <div class="legend" id="legend" aria-label="实体类型图例"></div>
  </div>

  <div class="hint" id="hint"><b>拖拽旋转 360°</b> · 滚轮缩放 · 双击复位</div>

  <div class="tools">
    <button class="tool" id="fit" type="button">适应视图</button>
    <button class="tool" id="spin" type="button" aria-pressed="false">自动旋转</button>
  </div>

  <div class="tip" id="tip" role="status" aria-live="polite">
    <div class="tip-name" id="tipName"></div>
    <div class="tip-meta"><span class="tip-kind" id="tipKind"></span><span id="tipStat"></span></div>
    <div class="tip-desc" id="tipDesc"></div>
    <div class="tip-hint" id="tipHint"></div>
  </div>

  <div class="sr-only" id="a11y"></div>
</div>
<script>
(function () {
  "use strict";
  var DATA = __DATA__;
  var byType = {};
  DATA.nodes.forEach(function (n) {
    (byType[n.type] || (byType[n.type] = [])).push(n.i);
  });

  // 类型分簇：同类型聚成一个星团，不同星团之间由真实关系线相连。
  // 簇心带 z，节点才会分布在有厚度的空间里，转起来不是一张贴纸。
  var clusterCenters = [
    { x: -235, y: -110, z: -120 }, { x: 225, y: -130, z: 95 },
    { x: -195, y: 120, z: 110 }, { x: 240, y: 105, z: -105 }
  ];
  var centerOf = {};
  Object.keys(byType).forEach(function (kind, index) {
    centerOf[kind] = clusterCenters[index % clusterCenters.length];
  });
  var nodes = DATA.nodes.map(function (n, i) {
    var c = centerOf[n.type] || clusterCenters[0];
    var angle = i * 2.399963, rad = 10 + (i % 7) * 9;
    return Object.assign({}, n, {
      x: c.x + Math.cos(angle) * rad,
      y: c.y + Math.sin(angle) * rad * .85,
      z: c.z + Math.sin(angle * 1.7) * rad * .7,
      vx: 0, vy: 0, vz: 0, pinned: false
    });
  });
  var edges = DATA.edges.filter(function (e) {
    return nodes[e.s] && nodes[e.t];
  });
  // 邻接表：hover 时每帧都要判断「是否相邻」，逐边扫描会把 N×E 挂在主线程上。
  var adj = [];
  nodes.forEach(function (n) { adj[n.i] = {}; });
  edges.forEach(function (e) {
    if (adj[e.s]) adj[e.s][e.t] = 1;
    if (adj[e.t]) adj[e.t][e.s] = 1;
  });

  // 稀疏图（只有几个节点）时，力导向会把它们摊成一盘散沙，看起来像噪点。
  // 这时改用确定性的「星盘」构图：黄金角散布 + 半径错落，节点更大、名称常显。
  // 节点一多就回到力导向的团簇网络，两种形态各自都好看。
  var sparse = nodes.length > 0 && nodes.length <= 12;
  if (sparse) {
    nodes.forEach(function (n, i) {
      var angle = i * 2.399963 + .35;
      var ring = 100 + (i % 3) * 48;
      n.x = Math.cos(angle) * ring;
      n.y = Math.sin(angle) * ring * .82;
      n.z = Math.sin(i * 1.7) * 64;
      n.vx = n.vy = n.vz = 0;
    });
  }

  // 枢纽实体常显名字：一张没有任何文字的星图很美但读不懂。
  // 只取连接数最高的 6 个（其余靠悬停），标签之间同样做避让。
  var anchors = {};
  if (!sparse && nodes.length > 14) {
    nodes.slice().sort(function (a, b) { return b.degree - a.degree; })
      .slice(0, 6)
      .forEach(function (n) { anchors[n.i] = 1; });
  }

  var canvas = document.getElementById("sky");
  var bg = document.getElementById("bg");
  var stage = document.getElementById("stage");
  var ctx = canvas.getContext("2d");
  var bgctx = bg.getContext("2d", { alpha: false });
  var tip = document.getElementById("tip");
  var tipName = document.getElementById("tipName");
  var tipKind = document.getElementById("tipKind");
  var tipStat = document.getElementById("tipStat");
  var tipDesc = document.getElementById("tipDesc");
  var tipHint = document.getElementById("tipHint");
  var legend = document.getElementById("legend");
  var spinBtn = document.getElementById("spin");
  var fitBtn = document.getElementById("fit");
  var subtitle = document.getElementById("subtitle");
  var hintEl = document.getElementById("hint");

  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var paused = false;  // 手动暂停脉冲（减弱动态时直接冻结）
  var hover = -1, selected = -1, focusType = "";
  var W = 0, H = 0, DPR = 1, t0 = performance.now();
  var topGuard = 76, bottomGuard = 46;
  var dragging = -1, orbiting = false, panning = false, last = null, downAt = null;
  var autoRotate = false, spin = 0, rafId = 0, lastTick = 0;
  // 拖动/惯性期间进入「轻量帧」：省掉边线外扩层和标签阴影，先把跟随延迟压下去，
  // 松手 180ms 后再补回完整画质，肉眼只有一点点差别。
  var liteUntil = 0;
  // 松手后的补帧定时器：保证最后停在完整画质，而不是一层轻量帧。
  var liteTimer = 0;
  // 画布的屏幕矩形缓存：pointermove 每帧都 getBoundingClientRect() 会强制同步布局，
  // 拖拽时的顿挫有一半来自这里。
  var rectCache = null;
  var tipAt = 0;
  // 缩放的缓动目标：滚轮只改目标值，每帧插值过去，手感才不会一跳一跳。
  var zoomTarget = 1, zoomAnchor = null;
  // 入场：首帧从「几乎全暗」过渡到正常亮度，一次 600ms，之后不再跑动画。
  var born = performance.now(), introT = 0;
  // 用户一旦自己转过/缩放过，resize 就不再强行复位；否则宽度变化要重新铺满画面。
  var userAdjusted = false;
  var PROJ = [];

  // 相机：绕 Y 轴 yaw 不设限（真正的 360°），俯仰限制在 ±66°，避免翻转穿模。
  var PITCH_LIMIT = 1.15;
  var cam = { yaw: -0.42, pitch: 0.20, zoom: 1, panX: 0, panY: 0, dist: 1040 };
  var HOME = { yaw: -0.42, pitch: 0.20 };
  var perf = { layout: 0, frame: 0, frames: 0, firstFrame: 0 };

  subtitle.textContent = "共 " + DATA.total_entities + " 个实体 · " +
    DATA.total_relations + " 条关系" +
    (DATA.total_entities > nodes.length || DATA.total_relations > edges.length
      ? " · 图中展示前 " + nodes.length + " 个实体 / " + edges.length + " 条关系" : "") +
    (sparse ? " · 已显示实体名" : "") +
    "\n360° 拖拽旋转 · 滚轮缩放 · 双击复位";

  document.getElementById("a11y").textContent =
    "三维知识图谱共有 " + DATA.total_entities + " 个实体、" + DATA.total_relations +
    " 条关系。拖拽可旋转观察。主要实体：" + nodes.slice(0, 12).map(function (n) {
      return n.name + "（" + n.type + "，" + n.mentions + " 次提及）";
    }).join("、") + "。";

  Object.keys(DATA.types).forEach(function (kind) {
    var count = DATA.types[kind];
    var color = (nodes.find(function (n) { return n.type === kind; }) || {}).color || "#9AA4B4";
    var chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chip";
    chip.setAttribute("aria-pressed", "false");
    var dot = document.createElement("span");
    dot.className = "dot";
    dot.style.setProperty("--c", color);
    chip.appendChild(dot);
    chip.appendChild(document.createTextNode(kind + " " + count));
    chip.title = "只看「" + kind + "」类型，再次点击取消";
    chip.addEventListener("click", function () {
      focusType = focusType === kind ? "" : kind;
      chip.setAttribute("aria-pressed", focusType === kind ? "true" : "false");
      draw(performance.now());
    });
    legend.appendChild(chip);
  });

  // ---------------------------------------------------------------- 背景烘焙
  // 星云光雾 + 星尘 + 暗角只画一次，之后每帧只 blit 一次位图。
  // 之前每帧现算 3 个全屏径向渐变 + 260 个星点 + 每条边的 shadowBlur，
  // 光进页面就掉帧；拆成独立背景层后，旋转时画布只重绘前景。
  function paintBackground() {
    bgctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    bgctx.globalCompositeOperation = "source-over";
    bgctx.fillStyle = "#000000";
    bgctx.fillRect(0, 0, W, H);

    bgctx.globalCompositeOperation = "lighter";
    // 远层星云晕：深靛 + 青 + 淡紫的低亮度底雾，压得很淡，只负责给黑底一点深空纵深。
    // 这层原来是橙金主调且接近 .12 的透明度，整屏像蒙了层暖光灯，和新冷色板也打架。
    [
      ["rgba(84,120,200,.055)", .29, .60, .52],
      ["rgba(96,180,178,.042)", .71, .38, .58],
      ["rgba(140,120,206,.030)", .52, .51, .40],
      ["rgba(72,108,168,.026)", .46, .54, .34]
    ].forEach(function (c) {
      var cx = W * c[1], cy = H * c[2], r = Math.max(W, H) * c[3];
      var rg = bgctx.createRadialGradient(cx, cy, 0, cx, cy, r);
      rg.addColorStop(0, c[0]);
      rg.addColorStop(.55, c[0].replace(/[\d.]+\)$/, ".015)"));
      rg.addColorStop(1, "rgba(0,0,0,0)");
      bgctx.fillStyle = rg;
      bgctx.fillRect(0, 0, W, H);
    });

    var seed = 20261201;
    function rnd() { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed / 0x7fffffff; }
    function gauss() { return (rnd() + rnd() + rnd() - 1.5) / 1.5; }

    // 银河带 + 星场全部改到「设备像素」坐标里画：在 CSS 坐标下画 0.2~0.6px 的圆，
    // 2 倍屏上每颗星只占不到 1 个设备像素，抗锯齿会把它抹成一小团灰雾——这就是
    // 放大看「星星不清、像噪点」的根因。改成 1 设备像素实心点后，每颗星都是硬的。
    bgctx.setTransform(1, 0, 0, 1, 0, 0);
    var DW = Math.max(1, Math.round(W * DPR));
    var DH = Math.max(1, Math.round(H * DPR));

    // 银河带：斜穿画面的一条由密集微粒堆出来的细密带。
    // 粒子数按设备面积给，单颗压到极淡、只填 1 像素，远看是雾、近看是颗粒。
    var bandAng = -.52, bandW = DW * .20;
    var cx0 = DW * .5, cy0 = DH * .56;
    var diag = Math.sqrt(DW * DW + DH * DH);
    var bandN = Math.min(26000, Math.round(DW * DH / 240));
    for (var b = 0; b < bandN; b++) {
      var along = (rnd() - .5) * diag * 1.05;
      var off = gauss() * bandW;
      var bx = cx0 + Math.cos(bandAng) * along - Math.sin(bandAng) * off;
      var by = cy0 + Math.sin(bandAng) * along + Math.cos(bandAng) * off;
      if (bx < 0 || bx > DW - 1 || by < 0 || by > DH - 1) continue;
      // 带心更亮，两侧散开；三种冷色混着来，才不会是一块均匀的灰
      var core = 1 - Math.min(1, Math.abs(off) / bandW);
      bgctx.globalAlpha = (.030 + rnd() * .085) * (.35 + .65 * core);
      bgctx.fillStyle = rnd() > .66 ? "#AFC7EC" : (rnd() > .42 ? "#D8E3F6" : "#93B6DC");
      bgctx.fillRect(bx | 0, by | 0, 1, 1);
    }

    // 星场四档：1px 暗星铺深度、2px 中星做纹理、亮星带极短柔光，少数偏暖/偏蓝。
    // 全画成同一亮度会像噪点，没有「深空」的层次。
    var areaD = DW * DH;
    var faint = Math.min(11000, Math.round(areaD / 320));
    for (var i = 0; i < faint; i++) {
      bgctx.globalAlpha = .070 + rnd() * .22;
      bgctx.fillStyle = rnd() > .5 ? "#D3E0F2" : "#BACCE6";
      bgctx.fillRect((rnd() * DW) | 0, (rnd() * DH) | 0, 1, 1);
    }
    var mid = Math.round(faint * .16);
    for (var m = 0; m < mid; m++) {
      var mx = rnd() * DW, my = rnd() * DH;
      var mr = .85 + rnd() * .85;
      var warm = rnd() > .78;
      bgctx.globalAlpha = .32 + rnd() * .38;
      bgctx.fillStyle = warm ? "#FBEFD8" : "#EAF1FB";
      bgctx.beginPath(); bgctx.arc(mx, my, mr, 0, 6.2832); bgctx.fill();
      // 只在中等星上加一圈两倍多半径的极淡辉光：有体积，但不会糊成球
      bgctx.globalAlpha = .045 + rnd() * .055;
      bgctx.beginPath(); bgctx.arc(mx, my, mr * 2.3, 0, 6.2832); bgctx.fill();
    }
    var bright = Math.max(8, Math.round(areaD / 260000));
    for (var s = 0; s < bright; s++) {
      var bx2 = rnd() * DW, by2 = rnd() * DH;
      var rr2 = 1.25 + rnd() * .9;
      // 柔光用梯度一次铺完，核心再压一颗纯白实心点：亮星才有「芯」
      var halo = bgctx.createRadialGradient(bx2, by2, 0, bx2, by2, rr2 * 4.6);
      halo.addColorStop(0, "rgba(255,255,255,.55)");
      halo.addColorStop(.28, "rgba(226,238,255,.26)");
      halo.addColorStop(.62, "rgba(168,198,244,.06)");
      halo.addColorStop(1, "rgba(0,0,0,0)");
      bgctx.globalAlpha = .85;
      bgctx.fillStyle = halo;
      bgctx.beginPath(); bgctx.arc(bx2, by2, rr2 * 4.6, 0, 6.2832); bgctx.fill();
      bgctx.globalAlpha = .92 + rnd() * .08;
      bgctx.fillStyle = "#FFFFFF";
      bgctx.beginPath(); bgctx.arc(bx2, by2, rr2 * .62, 0, 6.2832); bgctx.fill();
      // 亮星旁的 2px 微尘：深空照片里亮星周围总带几颗小星
      for (var d = 0; d < 2; d++) {
        bgctx.globalAlpha = .18 + rnd() * .2;
        bgctx.fillRect((bx2 + (rnd() - .5) * 26) | 0, (by2 + (rnd() - .5) * 26) | 0, 1, 1);
      }
    }
    bgctx.globalAlpha = 1;
    bgctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    bgctx.globalCompositeOperation = "source-over";

    // 暗角：把注意力收进画面中心，也压住四角的噪点。
    var vg = bgctx.createRadialGradient(W / 2, H / 2, Math.min(W, H) * .28,
                                        W / 2, H / 2, Math.max(W, H) * .78);
    vg.addColorStop(0, "rgba(0,0,0,0)");
    vg.addColorStop(1, "rgba(0,0,0,.38)");
    bgctx.fillStyle = vg;
    bgctx.fillRect(0, 0, W, H);
  }

  // ------------------------------------------------ 星尘团（参考深空摄影）
  // 每个类型是一团有颜色的细颗粒星尘，团与团之间由发丝一样的细丝相连。
  // 星尘预渲染成离屏精灵，每帧只按投影位置 drawImage，转动时星云跟着实体走。
  // 刻意不加径向渐变雾和辉光：那两块在黑底上就是一团团白斑，且会互相糊住。
  var spriteCache = {};
  function rngFrom(text) {
    var h = 2166136261;
    for (var i = 0; i < text.length; i++) {
      h ^= text.charCodeAt(i); h = (h * 16777619) >>> 0;
    }
    return function () {
      h = (h * 1664525 + 1013904223) >>> 0;
      return h / 4294967296;
    };
  }
  function hexRgb(hex) {
    var v = String(hex).replace("#", "");
    if (v.length === 3) v = v[0] + v[0] + v[1] + v[1] + v[2] + v[2];
    var num = parseInt(v.slice(0, 6), 16);
    if (isNaN(num)) return [255, 220, 180];
    return [(num >> 16) & 255, (num >> 8) & 255, num & 255];
  }
  // 星尘精灵：三个偏移的亚团 + 幂律半径分布，云才不会是一块正圆的光斑。
  function dustSprite(color) {
    var key = "dust:" + color;
    if (spriteCache[key]) return spriteCache[key];
    var S = 1024, c = document.createElement("canvas");
    c.width = S; c.height = S;
    var g = c.getContext("2d");
    var rgb = hexRgb(color);
    var rnd = rngFrom(key);
    var lobes = [[.50, .50, .44, 1], [.36, .40, .27, .7], [.63, .57, .23, .6],
                 [.47, .66, .19, .45]];
    g.globalCompositeOperation = "lighter";
    // 三层粒子，层次才出来：
    //   尘埃（大量、小、暗）→ 主颗粒（中、饱和）→ 亮点（少、偏亮、稍大）
    // 亮度按到团心的距离衰减：中心密、边缘散，放大看是「一团云」而不是铺满屏的彩纸屑。
    for (var i = 0; i < 5600; i++) {
      var L = lobes[i % lobes.length];
      var ang = rnd() * 6.2832;
      var rad = Math.pow(rnd(), .92) * L[2] * S;
      var rn = rad / (L[2] * S);              // 0 = 团心，1 = 团缘
      var fall = 1 - .72 * rn;                // 边缘压到三成
      var x = L[0] * S + Math.cos(ang) * rad;
      var y = L[1] * S + Math.sin(ang) * rad * .94;
      var t = rnd();
      var pr, a, col;
      if (t > .972 && rn < .55) {
        // 亮点只出现在团心附近，否则整屏都是白点，像撒了盐
        pr = 1.7 + rnd() * 1.2;
        a = (.72 + rnd() * .24) * L[3] * fall;
        // 提亮但别掺白：三个通道同加会让颜色发灰，只把最暗通道抬一点
        col = "rgba(" + Math.min(255, rgb[0] + 18) + "," + Math.min(255, rgb[1] + 14) +
              "," + Math.min(255, rgb[2] + 14) + "," + a.toFixed(3) + ")";
      } else if (t > .74) {
        // 主颗粒：类型色本身，饱和度最高的一层，透明度拉到能看清色相
        pr = 1.0 + rnd() * 1.05;
        a = (.40 + rnd() * .34) * L[3] * fall;
        col = "rgba(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + "," + a.toFixed(3) + ")";
      } else {
        // 尘埃：铺底、打散边缘，比主颗粒暗一档
        pr = .7 + rnd() * .8;
        a = (.12 + rnd() * .16) * L[3] * fall;
        col = "rgba(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + "," + a.toFixed(3) + ")";
      }
      g.fillStyle = col;
      g.beginPath(); g.arc(x, y, pr, 0, 6.2832); g.fill();
    }
    spriteCache[key] = c;
    return c;
  }

  // 类型色转 "r,g,b" 字符串缓存：连线要按源类型上色，不能每次现解析。
  var RGB_CACHE = {};
  function rgbStr(hex) {
    if (RGB_CACHE[hex]) return RGB_CACHE[hex];
    var v = hexRgb(hex);
    RGB_CACHE[hex] = v[0] + "," + v[1] + "," + v[2];
    return RGB_CACHE[hex];
  }

  // 团心：一颗边界清楚的小星星（细芒 + 白点 + 同色细环），不用径向渐变，
  // 所以不会晕开。想让它「亮」靠的是纯白高光，不是一圈雾。
  function coreSprite(color) {
    var key = "core:" + color;
    if (spriteCache[key]) return spriteCache[key];
    var S = 120, c = document.createElement("canvas");
    c.width = S; c.height = S;
    var g = c.getContext("2d");
    var rgb = hexRgb(color);
    var mid = S / 2;
    g.globalCompositeOperation = "lighter";
    // 四道细芒：中间一道实线，两端收成 0，线条只有 1px，不模糊
    [[1, 0, .46, .55], [0, 1, .46, .55], [.72, .72, .30, .30], [-.72, .72, .30, .30]]
      .forEach(function (d) {
        var len = S * d[2];
        var lg = g.createLinearGradient(mid - d[0] * len, mid - d[1] * len,
                                        mid + d[0] * len, mid + d[1] * len);
        lg.addColorStop(0, "rgba(255,255,255,0)");
        lg.addColorStop(.5, "rgba(255,253,247," + d[3] + ")");
        lg.addColorStop(1, "rgba(255,255,255,0)");
        g.strokeStyle = lg;
        g.lineWidth = 1;
        g.beginPath();
        g.moveTo(mid - d[0] * len, mid - d[1] * len);
        g.lineTo(mid + d[0] * len, mid + d[1] * len);
        g.stroke();
      });
    g.fillStyle = "rgba(255,253,248,.96)";
    g.beginPath(); g.arc(mid, mid, 2.1, 0, 6.2832); g.fill();
    g.strokeStyle = "rgba(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + ",.72)";
    g.lineWidth = 1;
    g.beginPath(); g.arc(mid, mid, 4.4, 0, 6.2832); g.stroke();
    spriteCache[key] = c;
    return c;
  }

  // 每种类型一团星云：重心、半径、成员数在每帧开头按世界坐标算一次（N ≤ 240）。
  function clusterClouds() {
    var acc = {};
    for (var i = 0; i < nodes.length; i++) {
      var n = nodes[i], g = acc[n.type];
      if (!g) { g = acc[n.type] = { x: 0, y: 0, z: 0, n: 0, r: 0, color: n.color }; }
      g.x += n.x; g.y += n.y; g.z += n.z; g.n += 1;
    }
    Object.keys(acc).forEach(function (kind) {
      var g = acc[kind];
      g.x /= g.n; g.y /= g.n; g.z /= g.n;
      var far = 0;
      for (var j = 0; j < nodes.length; j++) {
        var m = nodes[j];
        if (m.type !== kind) continue;
        var dx = m.x - g.x, dy = m.y - g.y, dz = m.z - g.z;
        far = Math.max(far, Math.sqrt(dx * dx + dy * dy + dz * dz));
      }
      // 单点团簇也要有一团薄雾，否则它就只是一个孤立的亮点
      g.r = Math.max(46, far * .92 + 34);
    });
    return acc;
  }

  function resize() {
    var rect = stage.getBoundingClientRect();
    rectCache = null;
    W = Math.max(1, rect.width); H = Math.max(1, rect.height);
    // 画布至少 2 倍超采样：1x / 1.25x 缩放的屏幕上按 1 倍画，字和点都是糊的。
    DPR = Math.min(2.5, Math.max(2, window.devicePixelRatio || 1));
    [canvas, bg].forEach(function (el) {
      el.width = Math.round(W * DPR); el.height = Math.round(H * DPR);
    });
    ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    topGuard = Math.ceil(document.querySelector(".topbar").getBoundingClientRect().height) + 12;
    bottomGuard = Math.ceil(document.querySelector(".tools").getBoundingClientRect().height) + 18;
    paintBackground();
    if (!userAdjusted) fit();
    draw(performance.now());
  }

  // ---------------------------------------------------------------- 三维布局
  function step(a) {
    if (sparse) return;  // 稀疏图用固定构图，不跑力导向，避免散成噪点
    var i, j, n, m, dx, dy, dz, d2, f;
    for (i = 0; i < nodes.length; i++) {
      n = nodes[i];
      for (j = i + 1; j < nodes.length; j++) {
        m = nodes[j];
        dx = n.x - m.x; dy = n.y - m.y; dz = n.z - m.z;
        d2 = dx*dx + dy*dy + dz*dz;
        if (d2 < .01) {
          dx = Math.random() - .5; dy = Math.random() - .5; dz = Math.random() - .5;
          d2 = 1;
        }
        f = (760 * a) / d2;
        dx *= f; dy *= f; dz *= f;
        n.vx += dx; n.vy += dy; n.vz += dz;
        m.vx -= dx; m.vy -= dy; m.vz -= dz;
      }
    }
    edges.forEach(function (e) {
      n = nodes[e.s]; m = nodes[e.t];
      dx = m.x - n.x; dy = m.y - n.y; dz = m.z - n.z;
      var d = Math.sqrt(dx*dx + dy*dy + dz*dz) || 1;
      f = (d - 64) * .012 * a;
      dx = dx / d * f; dy = dy / d * f; dz = dz / d * f;
      n.vx += dx; n.vy += dy; n.vz += dz;
      m.vx -= dx; m.vy -= dy; m.vz -= dz;
    });
    nodes.forEach(function (node) {
      var hub = centerOf[node.type] || clusterCenters[0];
      node.vx += (hub.x - node.x) * .0042 * a;
      node.vy += (hub.y - node.y) * .0042 * a;
      node.vz += (hub.z - node.z) * .0034 * a;
      node.vx -= node.x * .0004 * a;
      node.vy -= node.y * .0004 * a;
      node.vz -= node.z * .0004 * a;
      if (node.pinned) { node.vx = node.vy = node.vz = 0; return; }
      node.x += node.vx; node.y += node.vy; node.z += node.vz;
      node.vx *= .84; node.vy *= .84; node.vz *= .84;
    });
  }

  function normalizeLayout() {
    if (!nodes.length) return;
    var minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    var minZ = Infinity, maxZ = -Infinity;
    nodes.forEach(function (n) {
      minX = Math.min(minX, n.x); maxX = Math.max(maxX, n.x);
      minY = Math.min(minY, n.y); maxY = Math.max(maxY, n.y);
      minZ = Math.min(minZ, n.z); maxZ = Math.max(maxZ, n.z);
    });
    var spanX = Math.max(1, maxX - minX), spanY = Math.max(1, maxY - minY);
    var spanZ = Math.max(1, maxZ - minZ);
    // 三个轴一起归一：只归 x/y 会让 z 溢出，旋转时一半节点飞出画面。
    var s = Math.min(820 / spanX, 560 / spanY, 520 / spanZ);
    var cx = (minX + maxX) / 2, cy = (minY + maxY) / 2, cz = (minZ + maxZ) / 2;
    nodes.forEach(function (n) {
      n.x = (n.x - cx) * s; n.y = (n.y - cy) * s; n.z = (n.z - cz) * s;
      n.vx = n.vy = n.vz = 0;
    });
  }

  // ---------------------------------------------------------------- 投影
  function project(n) {
    var cy = Math.cos(cam.yaw), sy = Math.sin(cam.yaw);
    var x1 = n.x * cy - n.z * sy;
    var z1 = n.x * sy + n.z * cy;
    var cp = Math.cos(cam.pitch), sp = Math.sin(cam.pitch);
    var y2 = n.y * cp - z1 * sp;
    var z2 = n.y * sp + z1 * cp;
    // 透视：越近越大、越远越小。cam.dist 远大于节点深度，避免极端畸变。
    var k = cam.dist / Math.max(280, cam.dist - z2);
    return {
      x: W / 2 + x1 * cam.zoom * k + cam.panX,
      y: H / 2 + y2 * cam.zoom * k + cam.panY,
      z: z2, k: k
    };
  }

  function fit() {
    if (!nodes.length) return;
    userAdjusted = false;
    cam.zoom = 1; cam.panX = 0; cam.panY = 0;
    // 星尘团比节点本身大一圈，留白要按团算：贴到边上的雾会被画布切出一道直边。
    var padX = Math.max(56, W * 0.05), padTop = topGuard + 22, padBottom = H - bottomGuard - 26;
    var minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    nodes.forEach(function (n) {
      var p = project(n);
      var x = p.x - W / 2, y = p.y - H / 2;
      minX = Math.min(minX, x); maxX = Math.max(maxX, x);
      minY = Math.min(minY, y); maxY = Math.max(maxY, y);
    });
    var spanX = Math.max(60, maxX - minX), spanY = Math.max(60, maxY - minY);
    var scale = Math.min(Math.max(80, W - padX * 2) / spanX,
                         Math.max(80, padBottom - padTop) / spanY);
    // 稀疏图不铺满：几个点被放大到贴边只会显得更空，收紧到画面中部更像构图。
    if (sparse) scale = Math.min(scale, 2.0);
    scale = Math.max(.12, Math.min(2.8, scale));
    cam.zoom = scale;
    // 复位时同步缩放目标，避免下一次滚轮从旧倍率开始插值
    zoomTarget = scale;
    zoomAnchor = null;
    cam.panX = -((minX + maxX) / 2) * scale;
    cam.panY = (padTop + padBottom) / 2 - ((minY + maxY) / 2) * scale - H / 2;
    // 透视会让近处节点略微外扩，再按实际投影结果夹一次，保证四边都不贴边。
    var minSX = Infinity, maxSX = -Infinity, minSY = Infinity, maxSY = -Infinity;
    nodes.forEach(function (n) {
      var p = project(n);
      minSX = Math.min(minSX, p.x); maxSX = Math.max(maxSX, p.x);
      minSY = Math.min(minSY, p.y); maxSY = Math.max(maxSY, p.y);
    });
    if (minSX < padX) cam.panX += padX - minSX;
    else if (maxSX > W - padX) cam.panX -= maxSX - (W - padX);
    if (minSY < padTop) cam.panY += padTop - minSY;
    else if (maxSY > padBottom) cam.panY -= maxSY - padBottom;
  }

  // 节点核心很小，大小只做轻微区分；视觉重量靠光晕而不是实体面积。
  // 稀疏图没有别的结构可看，节点需要更大，才能撑住画面。
  function radius(node) {
    var px = Math.min(4.8, 1.6 + Math.sqrt(node.mentions + 1) * .48 +
      Math.min(2, node.degree * .28));
    if (sparse) { px = Math.min(10.5, px * 2.1 + 1.4); }
    return px;
  }
  function dimmed(node) {
    if (focusType && node.type !== focusType) return true;
    // 悬停优先，其次看选中：只看一个孤点很难判断它连着什么，
    // 选中后把不相邻的星点压暗，子图结构才浮出来。
    var src = hover >= 0 ? hover : selected;
    if (src >= 0 && src !== node.i && !(adj[src] || {})[node.i]) return true;
    return false;
  }

  // 边的描边色只取决于源节点类型：建图期算一次，之后每帧只改 globalAlpha。
  // 逐帧拼 rgba 字符串会在拖动过程中持续制造垃圾回收，表现就是偶发卡顿。
  var edgeStyled = false;
  function styleEdges() {
    edgeStyled = true;
    for (var i = 0; i < edges.length; i++) {
      var e = edges[i];
      var rgb = rgbStr(nodes[e.s].color).split(",");
      e.col = "rgb(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + ")";
      e.colSoft = "rgb(255," + rgb[1] + "," + rgb[2] + ")";
    }
  }

  // ---------------------------------------------------------------- 绘制
  function draw(now) {
    var t1 = performance.now();
    var t = paused ? 0 : (now - t0) / 1000;
    // 拖拽中走轻量帧：外扩线、标签阴影都不画，跟随才跟得上手
    var light = performance.now() < liteUntil;
    if (!edgeStyled) styleEdges();

    ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    ctx.clearRect(0, 0, W, H);

    var i, p;
    var minZ = Infinity, maxZ = -Infinity;
    PROJ = new Array(nodes.length);
    for (i = 0; i < nodes.length; i++) {
      p = project(nodes[i]);
      PROJ[i] = p;
      if (p.z < minZ) minZ = p.z;
      if (p.z > maxZ) maxZ = p.z;
    }
    var zSpan = Math.max(1, maxZ - minZ);
    function depthA(z) { return .32 + .68 * ((z - minZ) / zSpan); }
    // 入场淡入：0 → 1 的缓出，只影响透明度与光晕大小，不动布局。
    introT = reduce ? 1 : Math.min(1, (now - born) / 620);
    var intro = 1 - Math.pow(1 - introT, 3);

    // 星云层：先铺星尘团，再压光核，最后才画关系线——星云代表达「密度」，
    // 线条表达「结构」，顺序反了线条就会被雾吃掉。
    var clouds = clusterClouds();
    var cloudPos = {};
    ctx.globalCompositeOperation = "lighter";
    Object.keys(clouds).forEach(function (kind) {
      var g = clouds[kind];
      var cp = project(g);
      cloudPos[kind] = cp;
      var out = focusType && kind !== focusType;
      // 云团收紧到画面宽度的四成多：再大就是七团雾互相盖住，整屏铺成一张彩纸屑，
      // 看不出「一类一团」的形状。
      var size = Math.min(Math.max(W, H) * .44,
                          Math.max(140, g.r * 1.55 * cam.zoom * cp.k));
      var fade = (out ? .14 : 1) * (.40 + .60 * depthA(cp.z)) * intro;
      // 转出画面的团不必再合成：整屏加色混合 12 次会把帧时间推上去
      if (cp.x < -size * .5 || cp.x > W + size * .5 ||
          cp.y < -size * .5 || cp.y > H + size * .5) return;
      var mass = Math.min(1, .34 + g.n / 10);
      ctx.globalAlpha = fade * .88 * mass;
      ctx.drawImage(dustSprite(g.color), cp.x - size / 2, cp.y - size / 2, size, size);
      // 团心只是一颗边界清楚的小星星：尺寸跟团走但压在 40~86px，
      // 不再是原来的 size*.34（那是 300px 的一团白雾）。
      var cs = Math.max(40, Math.min(86, size * .15));
      ctx.globalAlpha = fade * .70 * mass;
      ctx.drawImage(coreSprite(g.color), cp.x - cs / 2, cp.y - cs / 2, cs, cs);
    });
    // 团簇之间的细丝：比实体关系更暗更长，参考图里那层「网」就是它。
    var kinds = Object.keys(cloudPos);
    ctx.lineCap = "round";
    for (var fi = 0; fi < kinds.length; fi++) {
      for (var fj = fi + 1; fj < kinds.length; fj++) {
        var p1 = cloudPos[kinds[fi]], p2 = cloudPos[kinds[fj]];
        var ddx = p2.x - p1.x, ddy = p2.y - p1.y;
        var bendF = ((fi * 3 + fj * 5) % 5 - 2) * .07;
        ctx.globalAlpha = .10 * intro * ((focusType && kinds[fi] !== focusType &&
          kinds[fj] !== focusType) ? .2 : 1);
        ctx.strokeStyle = "rgba(208,224,242,.9)";
        ctx.lineWidth = 1.1;
        ctx.beginPath(); ctx.moveTo(p1.x, p1.y);
        ctx.quadraticCurveTo((p1.x + p2.x) / 2 - ddy * bendF,
                             (p1.y + p2.y) / 2 + ddx * bendF, p2.x, p2.y);
        ctx.stroke();
      }
    }
    ctx.globalAlpha = 1;

    // 关系线：两层描边（宽而暗的辉光 + 细而亮的线心）代替逐条 shadowBlur。
    // 289 条边各带一次阴影，一帧就要多花十几毫秒。
    ctx.globalCompositeOperation = "lighter";
    ctx.lineCap = "round";
    for (var e = 0; e < edges.length; e++) {
      var edge = edges[e];
      var a = PROJ[edge.s], b = PROJ[edge.t];
      if (!a || !b) continue;
      // 两端都在画面外同一个方向时，这条线不可能落进视野，直接跳过。
      // 放大到局部时能省掉大半描边，拖动时最吃力的就是这一段。
      if ((a.x < -80 && b.x < -80) || (a.x > W + 80 && b.x > W + 80) ||
          (a.y < -80 && b.y < -80) || (a.y > H + 80 && b.y > H + 80)) continue;
      var dal = depthA((a.z + b.z) / 2);
      var active = hover >= 0 && (edge.s === hover || edge.t === hover);
      var soft = selected >= 0 && (edge.s === selected || edge.t === selected);
      var focusOut = focusType && nodes[edge.s].type !== focusType &&
        nodes[edge.t].type !== focusType;
      // 枢纽节点（文档/章节）会接几十条边，加色混合在中心叠成白团。
      // 按端点度数轻微压暗基础亮度，中心就不会过曝。
      var hubDamp = 1 / (1 + .016 * Math.max(nodes[edge.s].degree, nodes[edge.t].degree));
      var alpha = focusOut ? .02
        : active ? .82
        : soft ? .48
        : (.18 + .34 * dal) * hubDamp;
      alpha *= intro;
      var dx = b.x - a.x, dy = b.y - a.y;
      var bend = (((e * 7) % 5) - 2) * .022;
      var mx = (a.x + b.x) / 2 - dy * bend;
      var my = (a.y + b.y) / 2 + dx * bend;
      // 连线按「源节点类型色」上色：一片同色的白线看不出谁连谁，
      // 上色后网会跟着星云一起分色，结构更清楚。
      // 亮度差异（暖/冷线）折进 globalAlpha，颜色串用缓存，帧内不再拼字符串。
      var lineW = alpha * (soft ? .95 : (e % 3 !== 0 ? .46 : .34));
      ctx.strokeStyle = active ? "#FFFFFF" : (soft ? edge.colSoft : edge.col);
      // 外扩一层（宽而淡），不是模糊阴影：只是让线在星尘里有厚度。
      // 轻量帧跳过它——一半的描边开销都在这一层，而拖动时根本看不出差别。
      if (!light) {
        ctx.globalAlpha = active ? alpha * .40 : lineW * .16;
        ctx.lineWidth = active ? 4.2 : 2.0;
        ctx.beginPath(); ctx.moveTo(a.x, a.y);
        ctx.quadraticCurveTo(mx, my, b.x, b.y); ctx.stroke();
      }
      // 线心
      ctx.globalAlpha = active ? alpha : lineW;
      ctx.lineWidth = active ? 1.5 : Math.max(.55, .95 * dal);
      ctx.beginPath(); ctx.moveTo(a.x, a.y);
      ctx.quadraticCurveTo(mx, my, b.x, b.y); ctx.stroke();
    }
    ctx.globalAlpha = 1;

    // 先远后近：画家算法保证近处节点不被远处的光晕盖住。
    var order = [];
    for (i = 0; i < nodes.length; i++) order.push(i);
    order.sort(function (x, y) { return PROJ[x].z - PROJ[y].z; });

    // 节点层改成普通混合：加色混合下每颗点都在往白里叠，放大看就是一团发亮的球。
    ctx.globalCompositeOperation = "source-over";
    // 缩放只放大节点之间的距离，不放大节点本身：否则拉近后每颗都是一个半透明大圆盘，
    // 边缘柔、中间白点，看着就是「光晕」。屏幕半径封顶，永远是颗小星星。
    var rCap = sparse ? 9 : 5.4;
    for (var oi = 0; oi < order.length; oi++) {
      var idx = order[oi], n = nodes[idx], pp = PROJ[idx];
      // 画面外的节点不用画：放大/拖动时视野里往往只剩几十个点，
      // 剩下几百个仍在走 arc+fill，纯属白花时间。
      if (pp.x < -12 || pp.x > W + 12 || pp.y < -12 || pp.y > H + 12) continue;
      var r = Math.max(1.05, Math.min(rCap, radius(n) * cam.zoom * pp.k));
      var dal = depthA(pp.z);
      var out = dimmed(n);
      var active = idx === hover || idx === selected;
      var alpha = out ? .12 : (.68 + .32 * dal);
      alpha *= intro;

      // 节点：实心色点 + 白色高光，不再有任何光晕层。
      // 直接用满色不透明画：半透明叠在黑底上等于把颜色的彩度打七折，
      // 屏幕上看着就是「红不够红、紫不够紫」。
      ctx.globalAlpha = out ? .16 : 1;
      var rr = Math.max(1.1, r);
      ctx.fillStyle = n.color;
      ctx.beginPath(); ctx.arc(pp.x, pp.y, rr, 0, 6.2832); ctx.fill();
      if (rr > 3.4) {
        ctx.globalAlpha = .35;
        ctx.strokeStyle = "rgba(0,0,0,.85)";
        ctx.lineWidth = 1;
        ctx.beginPath(); ctx.arc(pp.x, pp.y, rr + .5, 0, 6.2832); ctx.stroke();
        ctx.globalAlpha = 1;
      }
      // 白点收到 .22r：点大的时候白心太大会把整颗点看淡，颜色就不「正」了
      ctx.fillStyle = "rgba(255,255,255,.92)";
      ctx.beginPath(); ctx.arc(pp.x, pp.y, Math.max(.55, r * .22), 0, 6.2832); ctx.fill();

      if (active) {
        ctx.globalAlpha = .45;
        ctx.strokeStyle = n.color;
        ctx.lineWidth = 1;
        ctx.beginPath(); ctx.arc(pp.x, pp.y, r + 3, 0, 6.2832); ctx.stroke();
      }
    }
    ctx.globalAlpha = 1;
    ctx.globalCompositeOperation = "source-over";

    drawLabels(light);
    perf.frame = performance.now() - t1;
    perf.frames += 1;
    if (!perf.firstFrame) perf.firstFrame = perf.frame;
  }

  // 选中/悬停一个实体时，把它的邻居名也标出来：只亮一个孤点，看不出它连着什么。
  // 邻居按提及次数取前 6 个——再多标签就会糊成一片。
  function nearby() {
    var src = selected >= 0 ? selected : hover;
    var map = {};
    if (src < 0) return map;
    var list = [];
    var row = adj[src] || {};
    Object.keys(row).forEach(function (k) {
      var idx = Number(k);
      if (idx !== src && nodes[idx]) list.push(idx);
    });
    list.sort(function (a, b) { return nodes[b].mentions - nodes[a].mentions; });
    list.slice(0, 6).forEach(function (idx) { map[idx] = 1; });
    return map;
  }

  // 默认不铺标签：只给悬停/选中（以及它们的邻居）加一行暖白小字，保持星空干净。
  // 稀疏图例外——只有几个点时不给名字，画面就只剩几粒光斑，看不出是什么。
  function drawLabels(light) {
    var specs = [];
    var always = sparse;
    var near = nearby();
    nodes.forEach(function (n) {
      var show = !dimmed(n) &&
        (always || n.i === hover || n.i === selected || near[n.i] === 1 ||
         anchors[n.i] === 1);
      if (!show) return;
      var label = n.name.length > 16 ? n.name.slice(0, 16) + "…" : n.name;
      ctx.font = "600 " + (always ? 12.5 : 11.5) +
        "px -apple-system, 'PingFang SC', sans-serif";
      specs.push({ n: n, label: label,
                   w: ctx.measureText(label).width + 10,
                   h: (always ? 22 : 20) });
    });
    // 主标签先占位：悬停/选中的那个名字必须画出来，邻居标签环绕它避让。
    // 其次是枢纽常显标签，最后才是邻居补充标签。
    specs.sort(function (a, b) {
      function rank(s) {
        if (s.n.i === hover || s.n.i === selected) return 0;
        return anchors[s.n.i] === 1 ? 1 : 2;
      }
      return rank(a) - rank(b);
    });
    var placed = [];
    function hits(rect) {
      // 留 3px 呼吸：文字框紧贴在一起也算「撞了」，否则读起来是连笔的一行。
      var pad = 3;
      for (var i = 0; i < placed.length; i++) {
        var p = placed[i];
        if (rect.x - pad < p.x + p.w && rect.x + rect.w + pad > p.x &&
            rect.y - pad < p.y + p.h && rect.y + rect.h + pad > p.y) return true;
      }
      return false;
    }
    specs.forEach(function (spec) {
      var p = PROJ[spec.n.i];
      if (!p) return;
      var primary = spec.n.i === hover || spec.n.i === selected;
      var wpx = spec.w, hpx = spec.h;
      var half = wpx / 2, hh = hpx / 2;
      var minX = half + 10, maxX = W - half - 10;
      var minY = topGuard + hh, maxY = H - bottomGuard - hh;
      if (maxX <= minX || maxY <= minY) return;
      var r = Math.max(1.05, radius(spec.n) * cam.zoom * p.k);
      var sx = p.x;
      // 主标签要避开节点自己的光晕：枢纽节点的辉光半径能到 7.4r，
      // 贴着 r+9 放会把白字压进白雾里，等于没标。
      var glow = r * 7.4;
      var sy = p.y - (primary && glow > 26 ? glow * .95 + 4 : r + 9);
      var cx = Math.max(minX, Math.min(maxX, sx));
      var cy = Math.max(minY, Math.min(maxY, sy));
      // 稀疏图标签常显，必须真正避让：上 → 下 → 左右偏移，最多试几轮。
      if (always) {
        var below = p.y + r + 15;
        var tries = [
          [cx, cy], [cx, Math.min(maxY, below)],
          [Math.min(maxX, cx + wpx * .8), cy], [Math.max(minX, cx - wpx * .8), cy],
          [cx, Math.max(minY, cy - hpx * 1.6)]
        ];
        for (var t = 0; t < tries.length; t++) {
          var box = { x: tries[t][0] - half, y: tries[t][1] - hh, w: wpx, h: hpx };
          if (!hits(box)) { cx = tries[t][0]; cy = tries[t][1]; placed.push(box); break; }
        }
      } else {
        // 邻居标签是「补充信息」，和已有标签打架就让位，别糊成一团；
        // 悬停/选中本人的标签永远画出来。
        var spots = [
          [cx, cy],
          [cx, Math.min(maxY, p.y + r + 15)],
          [cx, Math.max(minY, cy - hpx * 1.55)],
          [Math.min(maxX, cx + wpx * .82), cy],
          [Math.max(minX, cx - wpx * .82), cy],
          [Math.min(maxX, cx + wpx * .7), Math.max(minY, cy - hpx)],
          [Math.max(minX, cx - wpx * .7), Math.min(maxY, cy + hpx)]
        ];
        var chosen = null;
        for (var s = 0; s < spots.length; s++) {
          var cand = { x: spots[s][0] - half, y: spots[s][1] - hh, w: wpx, h: hpx };
          if (!hits(cand)) { chosen = { px: spots[s][0], py: spots[s][1], box: cand }; break; }
        }
        if (!chosen) {
          if (!primary) return;
          chosen = { px: cx, py: cy, box: { x: cx - half, y: cy - hh, w: wpx, h: hpx } };
        }
        cx = chosen.px; cy = chosen.py;
        placed.push(chosen.box);
      }
      ctx.font = "600 " + (always ? 12.5 : 11.5) +
        "px -apple-system, 'PingFang SC', sans-serif";
      var anchorLabel = anchors[spec.n.i] === 1;
      // 标签跟着入场一起淡入，避免第一帧文字先于星点出现
      var la = Math.min(1, Math.max(0, (introT - .2) / .45));
      // 枢纽节点的辉光是一片白雾，白字压上去等于没标；
      // 给主标签和枢纽标签垫一层深色胶囊，任何底色上都读得清。
      if (primary || anchorLabel) {
        var bx = cx - half + 2, by = cy - hh + 2;
        var bw = Math.max(12, wpx - 4), bh = Math.max(10, hpx - 4);
        ctx.globalAlpha = la * (primary ? .86 : .5);
        ctx.fillStyle = "rgba(6,5,7,.96)";
        ctx.beginPath();
        if (ctx.roundRect) {
          ctx.roundRect(bx, by, bw, bh, 7);
        } else {
          ctx.rect(bx, by, bw, bh);
        }
        ctx.fill();
        if (primary) {
          ctx.globalAlpha = la * .5;
          ctx.strokeStyle = "rgba(176,204,236,.44)";
          ctx.lineWidth = 1;
          ctx.stroke();
        }
      }
      ctx.fillStyle = primary || always ? "#FFF3E3"
        : (anchorLabel ? "rgba(255,244,228,.92)" : "rgba(255,239,221,.86)");
      ctx.shadowColor = "rgba(0,0,0,.95)";
      // 阴影是逐字画的，一串标签就是几十次阴影合成；拖动期间关掉，静态时再回来
      ctx.shadowBlur = light ? 0 : (always ? 7 : 6);
      ctx.textAlign = "center"; ctx.textBaseline = "middle";
      ctx.globalAlpha = la;
      ctx.fillText(spec.label, cx, cy);
      ctx.shadowBlur = 0;
    });
    ctx.globalAlpha = 1;
  }

  // ---------------------------------------------------------------- 帧调度
  // 没有交互就不跑 rAF：静态画面只画一次，CPU 归零。
  function schedule() {
    if (rafId) return;
    rafId = requestAnimationFrame(frame);
  }
  function frame(t) {
    rafId = 0;
    var busy = false;
    var dt = Math.min(60, t - (lastTick || t));
    if (autoRotate && !paused) { cam.yaw += .00019 * dt; busy = true; }
    // 拖动中不叠加惯性：手在拖的时候位移已经跟手算过一遍，再叠一次会「跑过头」
    if (!orbiting && Math.abs(spin) > 1e-4) { cam.yaw += spin; spin *= .94; busy = true; }
    // 缩放缓动：指针锚点固定，插值到目标倍率，松手后自然收住
    if (Math.abs(zoomTarget - cam.zoom) > 1e-4) {
      cam.zoom += (zoomTarget - cam.zoom) * .24;
      if (zoomAnchor) {
        cam.panX = zoomAnchor.sx - W / 2 - zoomAnchor.wx * cam.zoom;
        cam.panY = zoomAnchor.sy - H / 2 - zoomAnchor.wy * cam.zoom;
      }
      busy = true;
    } else if (zoomAnchor) {
      cam.zoom = zoomTarget;
      zoomAnchor = null;
    }
    lastTick = t;
    draw(t);
    if (busy || introT < 1) schedule();
  }

  function screenToWorld(sx, sy) {
    return { x: (sx - W / 2 - cam.panX) / cam.zoom,
             y: (sy - H / 2 - cam.panY) / cam.zoom };
  }
  function pick(sx, sy) {
    var best = -1, bestD = Infinity;
    for (var i = 0; i < nodes.length; i++) {
      var p = PROJ[i];
      if (!p) continue;
      var r = Math.max(1.05, radius(nodes[i]) * cam.zoom * p.k);
      var dx = p.x - sx, dy = p.y - sy;
      var d = Math.sqrt(dx * dx + dy * dy);
      if (d < r + 10 && d < bestD) { best = i; bestD = d; }
    }
    return best;
  }
  function showTip(index, sx, sy) {
    tipAt = performance.now();
    if (index < 0) {
      tip.classList.remove("on");
      tip.classList.remove("docked");
      return;
    }
    var n = nodes[index];
    tipName.textContent = n.name;
    tipKind.textContent = n.type;
    tipKind.style.color = n.color;
    tipStat.textContent = "提及 " + n.mentions + " · 关系 " + n.degree + " · 文档 " + n.docs;
    tipDesc.textContent = n.desc || "暂无描述";
    var docked = selected >= 0 && selected === index;
    tipHint.textContent = docked ? "已选中 · 再次点击取消" : "点击选中节点";
    if (docked) {
      // 选中态停靠左下角：卡片跟着指针会盖住节点本身和刚点亮的邻居标签。
      tip.classList.add("docked");
      tip.style.left = "18px";
      tip.style.top = "auto";
      tip.style.bottom = "18px";
    } else {
      tip.classList.remove("docked");
      tip.style.bottom = "";
      tip.style.left = Math.min(W - 265, Math.max(8, sx + 16)) + "px";
      tip.style.top = Math.min(H - 145, Math.max(8, sy + 16)) + "px";
    }
    tip.classList.add("on");
  }

  function hideHint() {
    hintEl.classList.add("off");
  }

  canvas.addEventListener("pointerdown", function (e) {
    rectCache = canvas.getBoundingClientRect();
    var sx = e.clientX - rectCache.left, sy = e.clientY - rectCache.top;
    dragging = pick(sx, sy);
    panning = e.shiftKey || e.button === 1;
    orbiting = dragging < 0 && !panning;
    if (dragging >= 0) nodes[dragging].pinned = true;
    canvas.classList.add("dragging");
    last = { x: sx, y: sy };
    downAt = { x: sx, y: sy };
    spin = 0;
    liteUntil = performance.now() + 260;
    // 合成指针/某些浏览器下 setPointerCapture 会抛，捕获失败不影响拖动本身
    try { canvas.setPointerCapture(e.pointerId); } catch (err) {}
    hideHint();
  });

  canvas.addEventListener("pointermove", function (e) {
    var r = rectCache || (rectCache = canvas.getBoundingClientRect());
    var sx = e.clientX - r.left, sy = e.clientY - r.top;
    if (dragging >= 0 || orbiting || panning) {
      var dx = sx - last.x, dy = sy - last.y;
      if (dragging >= 0) {
        // 屏幕位移反解到世界坐标（忽略透视差），节点才会跟着指针走。
        var p = PROJ[dragging] || { k: 1 };
        var ux = dx / (cam.zoom * p.k), uy = dy / (cam.zoom * p.k);
        var cp = Math.cos(cam.pitch), sp = Math.sin(cam.pitch);
        var z1 = -uy * sp;
        var wy = uy * cp;
        var wx = ux * Math.cos(cam.yaw) + z1 * Math.sin(cam.yaw);
        nodes[dragging].x += wx; nodes[dragging].y += wy;
        nodes[dragging].vx = nodes[dragging].vy = nodes[dragging].vz = 0;
        userAdjusted = true;
      } else if (panning) {
        cam.panX += dx; cam.panY += dy;
        userAdjusted = true;
      } else {
        if (hover >= 0) { hover = -1; showTip(-1, 0, 0); }
        userAdjusted = true;
        cam.yaw += dx * .0072;
        cam.pitch = Math.max(-PITCH_LIMIT, Math.min(PITCH_LIMIT, cam.pitch + dy * .0055));
        // 松手后继续按这个角速度滑一段再停，转起来才有惯性，不是「一松就死」。
        spin = Math.max(-.02, Math.min(.02, dx * .0019));
      }
      last = { x: sx, y: sy };
      // 只更新状态，真正的绘制交给 rAF：一次 move 画一帧会在 120Hz 屏幕上白画两倍。
      liteUntil = performance.now() + 180;
      schedule();
      return;
    }
    var hit = pick(sx, sy);
    if (hit !== hover) {
      hover = hit;
      showTip(hover, sx, sy);
      canvas.style.cursor = hit >= 0 ? "pointer" : "grab";
      liteUntil = performance.now() + 120;
      schedule();
    } else if (hover >= 0 && performance.now() - tipAt > 70) {
      // 卡片跟着指针挪位置：每 70ms 更新一次就够顺，逐事件写 DOM 会拖慢整帧
      showTip(hover, sx, sy);
    }
  });

  function endPointer() {
    if (dragging >= 0) { nodes[dragging].pinned = false; dragging = -1; }
    orbiting = panning = false;
    canvas.classList.remove("dragging");
    // 惯性：给松手后的滑行留一点时间，再回到完整画质
    if (Math.abs(spin) > .002) { liteUntil = performance.now() + 200; schedule(); }
    // 手停下来后补一帧完整画质：轻量帧省掉了标签阴影和外扩线，
    // 若最后停在轻量帧上，画面会一直「少一层」，看着比拖动前发灰。
    if (liteTimer) clearTimeout(liteTimer);
    liteTimer = setTimeout(function () { liteTimer = 0; schedule(); }, 300);
  }
  canvas.addEventListener("pointerup", function (e) {
    var rect = rectCache || (rectCache = canvas.getBoundingClientRect());
    var sx = e.clientX - rect.left, sy = e.clientY - rect.top;
    // 用按下的位置判断「点了一下」：last 每次 move 都会更新，拿它比永远算不出位移。
    var moved = downAt && (Math.abs(sx - downAt.x) >= 3 || Math.abs(sy - downAt.y) >= 3);
    if (!moved) {
      var hit = pick(sx, sy);
      if (hit >= 0) { selected = selected === hit ? -1 : hit; showTip(hit, sx, sy); }
      draw(performance.now());
    }
    endPointer();
  });
  canvas.addEventListener("pointercancel", endPointer);
  canvas.addEventListener("pointerleave", function () {
    hover = -1; showTip(-1, 0, 0);
    draw(performance.now());
  });
  canvas.addEventListener("dblclick", function () {
    cam.yaw = HOME.yaw; cam.pitch = HOME.pitch; spin = 0;
    fit(); draw(performance.now());
  });
  canvas.addEventListener("wheel", function (e) {
    e.preventDefault();
    var rect = canvas.getBoundingClientRect();
    var sx = e.clientX - rect.left, sy = e.clientY - rect.top;
    var before = screenToWorld(sx, sy);
    var factor = e.deltaY < 0 ? 1.12 : 1 / 1.12;
    zoomTarget = Math.max(.12, Math.min(6, zoomTarget * factor));
    userAdjusted = true;
    // 以指针为锚点缩放：指针下的节点保持不动，缩放才不「跳」。
    // 真正的插值在 frame() 里做，滚轮只负责改目标值。
    zoomAnchor = { sx: sx, sy: sy, wx: before.x, wy: before.y };
    schedule();
    hideHint();
  }, { passive: false });
  canvas.addEventListener("keydown", function (e) {
    if (e.key === "ArrowLeft") { cam.yaw -= .09; }
    else if (e.key === "ArrowRight") { cam.yaw += .09; }
    else if (e.key === "ArrowUp") { cam.pitch = Math.max(-PITCH_LIMIT, cam.pitch - .07); }
    else if (e.key === "ArrowDown") { cam.pitch = Math.min(PITCH_LIMIT, cam.pitch + .07); }
    else if (e.key === "+" || e.key === "=") { zoomTarget = Math.min(6, zoomTarget * 1.15); }
    else if (e.key === "-") { zoomTarget = Math.max(.12, zoomTarget / 1.15); }
    else if (e.key === "0") { cam.yaw = HOME.yaw; cam.pitch = HOME.pitch; fit(); }
    else return;
    e.preventDefault();
    // 键盘缩放也只改目标值，交给 frame() 插值
    schedule();
  });

  fitBtn.addEventListener("click", function () {
    cam.yaw = HOME.yaw; cam.pitch = HOME.pitch;
    fit(); draw(performance.now());
  });
  spinBtn.addEventListener("click", function () {
    autoRotate = !autoRotate;
    spinBtn.textContent = autoRotate ? "停止旋转" : "自动旋转";
    spinBtn.setAttribute("aria-pressed", autoRotate ? "true" : "false");
    if (autoRotate) { lastTick = performance.now(); schedule(); }
  });
  window.addEventListener("resize", resize);
  // 页面在后台时停掉自转，别在看不见的时候占 CPU。
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) { rafId && cancelAnimationFrame(rafId); rafId = 0; }
    else if (autoRotate) { lastTick = performance.now(); schedule(); }
  });

  resize();

  var tLayout = performance.now();
  for (var k = 0; k < 300 && nodes.length; k++) step(Math.max(.05, 1 - k / 300));
  // 稀疏图的坐标已经按星盘构图摆好，再走一遍归一化会把间距重新拉满整块画布，
  // 又变回「几个点散在四个角」；只有力导向收敛后才需要归一化。
  if (!sparse) normalizeLayout();
  perf.layout = performance.now() - tLayout;

  fit();
  born = performance.now();
  draw(born);
  // 入场淡入要连续几帧；淡入结束后 rAF 自然停下，回到「静态零开销」。
  if (!reduce) schedule();
  // 诊断用计数（不参与渲染），便于在浏览器里核对首帧与节点数。
  window.__nbPerf = perf;
  setTimeout(hideHint, 6200);
})();
</script>
</body>
</html>
"""
