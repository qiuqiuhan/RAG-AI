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
    node_docs: list[list[str]] = []
    for item in picked:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        key = _normalize(name)
        if key in by_key:
            continue
        kind = _type_of(item.get("type"))
        docs = []
        for doc in item.get("documents") or []:
            doc_key = str(doc or "").strip()
            if doc_key and doc_key not in docs:
                docs.append(doc_key)
        node_docs.append(docs)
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

    # 同文档共现丝线：参考图的网是致密丝团，而抽取出的显式关系往往只有两三条边/点。
    # 同一份文档里出现的实体之间补一层很淡的连线（仅用于织物密度，不计入关系数、不参与悬停），
    # 让 165 个实体也能织出整团发丝网，而不是一棵稀疏的放射树。
    real_pairs = {(min(e["s"], e["t"]), max(e["s"], e["t"])) for e in edges}
    doc_groups: dict[str, list[int]] = {}
    for idx, docs in enumerate(node_docs):
        for doc in docs:
            doc_groups.setdefault(doc, []).append(idx)
    threads: list[list[int]] = []
    thread_seen: set[tuple[int, int]] = set()
    for doc, members in sorted(doc_groups.items(), key=lambda kv: -len(kv[1])):
        size = len(members)
        if size < 4:
            continue
        salt = sum(ord(ch) for ch in doc) % 7
        for pos, left in enumerate(members):
            for step in (1, 5, 13, 29):
                right = members[(pos + step + salt) % size]
                if left == right:
                    continue
                pair = (min(left, right), max(left, right))
                if pair in real_pairs or pair in thread_seen:
                    continue
                thread_seen.add(pair)
                threads.append([pair[0], pair[1]])
                if len(threads) >= 820:
                    break
            if len(threads) >= 820:
                break
        if len(threads) >= 820:
            break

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
        "threads": threads,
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
    --acid: #EEFF00;
    --ink: #121210;
    --paper: #F3F3F1;
    --muted: #8B8B84;
    --hair: rgba(18, 18, 16, .16);
    --mono: ui-monospace, "SF Mono", "Cascadia Mono", Consolas, "Courier New", monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
            "Microsoft YaHei", "Noto Sans SC", sans-serif;
    --nb-ease: cubic-bezier(.22, 1, .36, 1);
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; height: 100%; overflow: hidden; background: var(--paper); }
  body { font-family: var(--sans); color: var(--ink); -webkit-font-smoothing: antialiased; }

  /* 舞台：浅灰纸面 + 荧光黄数据标记，不再有深空背景 */
  .stage { position: relative; width: 100%; height: __HEIGHT__; overflow: hidden;
           isolation: isolate; background: var(--paper); }
  .stage:not(.stage--minimal) { border: 1px solid var(--hair); border-radius: 14px; }
  .stage canvas { position: absolute; inset: 0; display: block; width: 100%; height: 100%; }
  #bg { pointer-events: none; }
  #sky { touch-action: none; cursor: grab; }
  #sky.dragging { cursor: grabbing; }
  #sky:focus-visible { outline: 2px solid var(--ink); outline-offset: -3px; }

  /* ---------- 顶部 HUD：等宽字 + 粗黑数字 + 荧光黄进度条 ---------- */
  .hud { position: absolute; top: 0; left: 0; right: 0; z-index: 3;
         padding: 16px 22px 0; pointer-events: none; }
  .hud-head { display: flex; align-items: flex-end; justify-content: space-between; gap: 16px;
              padding-bottom: 12px; margin-bottom: 13px;
              border-bottom: 1px solid var(--hair); }
  .stage--minimal .hud-head { display: none; }
  .hud-eyebrow { font: 700 10.5px/1 var(--mono); letter-spacing: .14em; color: #5D5D57;
                 text-transform: uppercase; white-space: nowrap; overflow: hidden;
                 text-overflow: ellipsis; }
  .hud-title { display: flex; align-items: center; gap: 10px; margin-top: 7px;
               font: 900 28px/1 "Arial Black", "Microsoft YaHei", var(--sans);
               letter-spacing: -.03em; color: var(--ink); white-space: nowrap; }
  .live-sq { display: inline-block; width: 9px; height: 9px; background: var(--acid);
             border: 1.5px solid var(--ink); }
  .live { font: 800 13px/1 var(--mono); letter-spacing: .18em; color: #75756E;
          transform: translateY(1px); }

  .metric { position: relative; display: flex; flex-direction: column; align-items: flex-start; }
  .metric-top { display: flex; justify-content: space-between; align-items: baseline;
                width: 100%; gap: 16px; font: 800 12px/1.2 var(--mono);
                letter-spacing: .06em; color: #3A3A35; text-transform: uppercase; }
  .metric-top b { font-weight: 800; }
  .metric-top .zh { font-family: var(--sans); font-weight: 700; letter-spacing: .04em;
                    font-size: 12px; }
  .metric-num { display: flex; align-items: flex-start; gap: 3px; margin-top: 5px;
                font-family: "Arial Black", "Segoe UI Black", var(--sans);
                font-weight: 900; letter-spacing: -.045em; color: var(--ink);
                line-height: .94; }
  .metric-num b { font-size: clamp(34px, 5vh, 48px); font-weight: 900; }
  .metric-num i { font: 800 clamp(15px, 2vh, 19px)/1 var(--mono); font-style: normal;
                  color: #8E8E86; margin-top: 5px; letter-spacing: 0; }
  .metric-sub { margin-top: 7px; font: 600 10.5px/1 var(--mono); letter-spacing: .12em;
                color: var(--muted); text-transform: uppercase; }
  .metric-bar { width: min(330px, 42vw); height: 4px; margin-top: 9px; background: #DEDEDA;
                overflow: hidden; }
  .metric-bar i { display: block; height: 100%; width: 0%; background: var(--acid);
                  box-shadow: 0 0 0 .5px rgba(18, 18, 16, .14);
                  transition: width 700ms var(--nb-ease); }

  /* 按钮做成参考图级别的轻量文字标尺：只留一条细下划线，不抢星图的注意力 */
  .tools { position: absolute; right: 0; top: 34px;
           display: flex; justify-content: flex-end; align-items: center; gap: 16px; pointer-events: auto; }
  .tool { pointer-events: auto; min-height: 24px; padding: 0 0 3px;
          border: 0; border-bottom: 1.5px solid rgba(18, 18, 16, .38); border-radius: 0; background: transparent;
          color: #5D5D57; font: 800 9.5px/1 var(--mono); letter-spacing: .12em;
          text-transform: uppercase; cursor: pointer;
          transition: color 140ms var(--nb-ease), border-color 140ms var(--nb-ease); }
  .tool:hover { color: #0B0B09; border-bottom-color: var(--ink); }
  /* 开启态不铺整块黄底（默认就开着，一块常驻黄色会显得方、抢画面），
     改成左侧一颗 6px 荧光黄小方块作状态指示，文字仍是轻量等宽。 */
  .tool[aria-pressed="true"] { color: var(--ink); border-bottom-color: var(--ink); }
  .tool[aria-pressed="true"]::before { content: ""; display: inline-block;
          width: 6px; height: 6px; margin-right: 6px; vertical-align: 1px;
          background: var(--acid); box-shadow: inset 0 0 0 1px var(--ink); }
  .tool:focus-visible { outline: 2px solid var(--ink); outline-offset: 3px; }

  /* ---------- 底部读数与类型标签栏（像参考图的分页条） ---------- */
  .foot { position: absolute; left: 22px; right: 22px; bottom: 58px; z-index: 3;
          pointer-events: none; display: flex; flex-direction: column; align-items: center;
          gap: 8px; }
  .foot-center { display: flex; align-items: center; gap: 8px;
                 font: 700 10.5px/1.2 var(--mono); letter-spacing: .14em;
                 color: #5F5F59; text-transform: uppercase; white-space: nowrap; }
  .foot-center i { display: inline-block; width: 0; height: 0;
                   border-left: 4.5px solid transparent; border-right: 4.5px solid transparent;
                   border-bottom: 7px solid #6B6B64; font-style: normal; }
  .foot-center .zh { font-family: var(--sans); font-weight: 700; letter-spacing: .08em;
                     color: #6F6F68; }
  .foot-row { display: flex; justify-content: space-between; align-items: center; gap: 16px;
              width: 100%; }
  .hint { min-width: 0; font: 500 10.5px/1.3 var(--sans); letter-spacing: .02em;
          color: #8D8D85; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
          transition: opacity 600ms var(--nb-ease); }
  .hint.off { opacity: 0; }
  .hint b { color: #4B4B45; font-weight: 700; }
  .foot-read { flex: none; font: 600 10px/1.3 var(--mono); letter-spacing: .05em;
               color: #7D7D76; white-space: nowrap; font-variant-numeric: tabular-nums; }

  .tabs { position: absolute; left: 0; right: 0; bottom: 0; z-index: 4;
          display: flex; align-items: stretch; height: 46px;
          background: rgba(255, 255, 255, .88); border-top: 1px solid var(--hair);
          overflow-x: auto; overflow-y: hidden; scrollbar-width: none;
          -webkit-overflow-scrolling: touch; backdrop-filter: blur(6px); }
  .tabs::-webkit-scrollbar { display: none; }
  .chip { flex: 0 0 auto; display: inline-flex; align-items: center; justify-content: center;
          gap: 7px; min-height: 34px; height: 100%; padding: 0 18px; border: 0;
          border-left: 1px solid rgba(18, 18, 16, .12); border-radius: 0;
          background: transparent; color: #8B8B84; font: 800 12px/1 var(--mono);
          letter-spacing: .08em; text-transform: uppercase; white-space: nowrap;
          cursor: pointer; transition: background-color 160ms var(--nb-ease),
          color 160ms var(--nb-ease); }
  .chip:first-child { border-left: 0; }
  .chip:hover { color: var(--ink); background: rgba(18, 18, 16, .045); }
  .chip[aria-pressed="true"] { background: var(--acid); color: var(--ink);
                               box-shadow: inset 0 -3px 0 rgba(18, 18, 16, .14); }
  .chip:focus-visible { outline: 2px solid var(--ink); outline-offset: -3px; }
  .chip .zh { font-family: var(--sans); font-weight: 800; letter-spacing: .02em;
              font-size: 12.5px; }
  .chip b { font-weight: 700; font-size: 10.5px; opacity: .62; letter-spacing: .04em; }

  /* ---------- 悬停/选中信息卡：硬边框 + 硬投影 ---------- */
  .tip { position: absolute; z-index: 6; width: 238px; padding: 10px 12px 11px;
         border: 1.5px solid var(--ink); border-radius: 2px;
         background: rgba(250, 250, 247, .97); box-shadow: 4px 4px 0 var(--ink);
         pointer-events: none; opacity: 0; transform: translate3d(0, 4px, 0);
         transition: opacity 120ms var(--nb-ease), transform 120ms var(--nb-ease); }
  .tip.on { opacity: 1; transform: translate3d(0, 0, 0); }
  .tip.docked { border-left: 5px solid var(--acid); }
  .tip-head { display: flex; align-items: center; justify-content: space-between; gap: 8px;
              font: 800 10px/1 var(--mono); letter-spacing: .08em; color: #5E5E58;
              text-transform: uppercase; }
  .tip-tag { display: inline-flex; align-items: center; gap: 5px; padding: 3px 5px;
             background: var(--acid); color: var(--ink); }
  .tip-tag i { width: 5px; height: 5px; background: var(--ink); display: inline-block; }
  .tip-en { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .tip-name { margin-top: 8px; font: 800 14px/1.35 var(--sans); letter-spacing: -.01em;
              color: var(--ink); word-break: break-word; }
  .tip-stat { margin-top: 6px; font: 600 10px/1.4 var(--mono); letter-spacing: .04em;
              color: #6C6C65; }
  .tip-desc { margin-top: 6px; font: 500 11px/1.55 var(--sans); color: #4C4C46; }
  .tip-hint { margin-top: 8px; padding-top: 6px; border-top: 1px dashed rgba(18, 18, 16, .22);
              font: 600 9.5px/1.2 var(--mono); letter-spacing: .06em; color: #8C8C84; }

  .sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
             overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }
  .subtitle { white-space: pre-line; }
  @media (max-width: 720px) {
    .hud { padding: 12px 16px 0; }
    .foot { left: 16px; right: 16px; bottom: 54px; }
    .hint { display: none; }
    .foot-row { justify-content: flex-end; }
  }
  @media (prefers-reduced-motion: reduce) {
    * { animation: none !important; transition: none !important; }
  }
</style>
</head>
<body>
<div class="__STAGECLS__" id="stage">
  <canvas id="bg" aria-hidden="true"></canvas>
  <canvas id="sky" tabindex="0" role="img"
          aria-label="三维星云知识图谱：颜色与形状表示实体类型，拖拽画布可 360 度旋转观察，滚轮缩放，悬停查看实体，点击选中节点。"></canvas>

  <header class="hud" id="hud">
    <div class="hud-head">
      <div>
        <div class="hud-eyebrow">MEMORY STARGRAPH · __KBNAME__</div>
        <div class="hud-title">记忆星图 <i class="live-sq"></i><span class="live">ONLINE</span></div>
      </div>
    </div>
    <div class="metric">
      <div class="metric-top">
        <span><b>STARMAP COVERAGE</b> <em class="zh" style="font-style:normal">入图覆盖</em></span>
        <span><b>RECALL MATRIX</b> <em class="zh" style="font-style:normal">关系基质</em></span>
      </div>
      <div class="metric-num"><b id="metricNum">0</b><i>%</i></div>
      <div class="metric-sub" id="metricSub"></div>
      <div class="metric-bar"><i id="metricFill"></i></div>
      <div class="tools">
        <button class="tool" id="fit" type="button">FIT / 适应视图</button>
        <button class="tool" id="spin" type="button" aria-pressed="false">SPIN / 自动旋转</button>
      </div>
    </div>
  </header>

  <div class="foot" id="foot">
    <div class="foot-center"><i></i>MEMORY TOPOLOGY <span class="zh">记忆拓扑</span></div>
    <div class="foot-row">
      <span class="hint" id="hint"><b>拖拽旋转 360°</b> / 滚轮缩放 / 双击复位</span>
      <span class="foot-read" id="readout">YAW -0.42 / PIT +0.20 / ZOOM 1.00× / 60 FPS</span>
    </div>
  </div>

  <nav class="tabs" id="legend" aria-label="实体类型图例"></nav>

  <div class="tip" id="tip" role="status" aria-live="polite">
    <div class="tip-head">
      <span class="tip-tag"><i></i><span id="tipKind"></span></span>
      <span class="tip-en" id="tipEn"></span>
    </div>
    <div class="tip-name" id="tipName"></div>
    <div class="tip-stat" id="tipStat"></div>
    <div class="tip-desc" id="tipDesc"></div>
    <div class="tip-hint" id="tipHint"></div>
  </div>

  <div class="sr-only" id="subtitle"></div>
  <div class="sr-only" id="a11y"></div>
</div>
<script>
(function () {
  "use strict";
  var DATA = __DATA__;

  // 记忆星图色板：纸白底、墨黑线、荧光黄只留给「正在被看」的东西。
  var INK = "#121210";
  var ACID = "#EEFF00";
  var PAPER = "#F3F3F1";
  var MONO = "ui-monospace, 'SF Mono', 'Cascadia Mono', Consolas, 'Courier New', monospace";
  var SANS = "'PingFang SC', 'Microsoft YaHei', 'Noto Sans SC', -apple-system, 'Segoe UI', sans-serif";
  var EN = { "文档": "DOC", "章节": "SECTION", "章": "CHAPTER", "概念": "CONCEPT",
             "产品": "PRODUCT", "指标": "METRIC", "人物": "PERSON", "组织": "ORG",
             "地点": "PLACE", "型号": "MODEL", "事件": "EVENT", "条款": "CLAUSE",
             "条": "ARTICLE", "其他": "OTHER" };
  // 类型 → 节点字形：对应参考图里的小方块 / 空心圈 / 菱形 / 十字 / 六边形
  var GLYPH = { "文档": "ring", "章节": "square", "章": "square", "条": "diamond",
                "条款": "diamond", "概念": "hex", "产品": "hex", "指标": "cross",
                "人物": "target", "组织": "square", "地点": "triangle", "型号": "plus",
                "事件": "diamond", "其他": "dot" };

  var byType = {};
  DATA.nodes.forEach(function (n) {
    (byType[n.type] || (byType[n.type] = [])).push(n.i);
  });

  // 星图采用「向心丝团」构图：不再按类型分簇成四瓣，而是让全部节点在圆盘里均匀铺开，
  // 靠力导向的排斥 + 强向心 + 边弹簧，把整张网织成一团致密的星云状线团。
  var nodes = DATA.nodes.map(function (n, i) {
    var angle = i * 2.399963 + .9;
    var rad = 16 + Math.sqrt((i + .5) / Math.max(1, DATA.nodes.length)) * 250;
    return Object.assign({}, n, {
      glyph: GLYPH[n.type] || "dot",
      x: Math.cos(angle) * rad,
      y: Math.sin(angle) * rad * .86,
      z: Math.sin(i * 1.7) * 42,
      vx: 0, vy: 0, vz: 0, pinned: false
    });
  });
  var edges = DATA.edges.filter(function (e) {
    return nodes[e.s] && nodes[e.t];
  });
  // 同文档共现丝线：只负责把网织密（极淡、不计数、不参与悬停高亮），真实关系仍走 edges。
  var threads = (DATA.threads || []).filter(function (t) {
    return nodes[t[0]] && nodes[t[1]];
  }).map(function (t) { return { s: t[0], t: t[1] }; });
  // 极淡的墨点微粒：只给线团添一点纸面星尘的颗粒感，不参与交互。
  var motes = [];
  (function () {
    var seed = 20261223;
    function rnd() { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed / 0x7fffffff; }
    for (var mi = 0; mi < 140; mi++) {
      var ma = rnd() * 6.2832, mr = Math.sqrt(rnd());
      motes.push({ x: Math.cos(ma) * mr * 340, y: Math.sin(ma) * mr * 235,
                   z: (rnd() - .5) * 80, r: .55 + rnd() * .5, a: .10 + rnd() * .18 });
    }
  })();
  var adj = [];
  nodes.forEach(function (n) { adj[n.i] = {}; });
  edges.forEach(function (e) {
    if (adj[e.s]) adj[e.s][e.t] = 1;
    if (adj[e.t]) adj[e.t][e.s] = 1;
  });

  // 稀疏图（只有几个节点）不跑力导向，改用确定性的「星盘」构图。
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

  // 枢纽实体常显名字；另外挑几颗「信标」节点画成荧光黄六边形，
  // 像参考图里零散分布的黄色节点，转起来能看清前后层次。
  var anchors = {};
  var hot = {};
  if (sparse) {
    nodes.forEach(function (n, i) { if (i % 2 === 0) hot[n.i] = 1; });
  } else if (nodes.length > 8) {
    var ranked = nodes.slice().sort(function (a, b) {
      return (b.degree * 2 + b.mentions) - (a.degree * 2 + a.mentions);
    });
    // 常显的枢纽名不用太多：图小的时候 2~3 个就够，不然标签比网线还抢眼。
    var anchorCount = nodes.length > 80 ? 3 : (nodes.length > 40 ? 2 : 2);
    ranked.slice(0, anchorCount).forEach(function (n) { anchors[n.i] = 1; });
    ranked.slice(0, Math.min(9, nodes.length)).forEach(function (n) { hot[n.i] = 1; });
  }

  var canvas = document.getElementById("sky");
  var bg = document.getElementById("bg");
  var stage = document.getElementById("stage");
  var ctx = canvas.getContext("2d");
  var bgctx = bg.getContext("2d", { alpha: false });
  var tip = document.getElementById("tip");
  var tipName = document.getElementById("tipName");
  var tipKind = document.getElementById("tipKind");
  var tipEn = document.getElementById("tipEn");
  var tipStat = document.getElementById("tipStat");
  var tipDesc = document.getElementById("tipDesc");
  var tipHint = document.getElementById("tipHint");
  var legend = document.getElementById("legend");
  var spinBtn = document.getElementById("spin");
  var fitBtn = document.getElementById("fit");
  var hudEl = document.getElementById("hud");
  var footEl = document.getElementById("foot");
  var readEl = document.getElementById("readout");
  var subtitle = document.getElementById("subtitle");
  var hintEl = document.getElementById("hint");
  var metricNum = document.getElementById("metricNum");
  var metricSub = document.getElementById("metricSub");
  var metricFill = document.getElementById("metricFill");

  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var paused = false;
  var hover = -1, selected = -1, focusType = "";
  var W = 0, H = 0, DPR = 1, t0 = performance.now();
  var topGuard = 96, bottomGuard = 100;
  var dragging = -1, orbiting = false, panning = false, last = null, downAt = null;
  // 打开页面就自动旋转（用户不用手动点 SPIN）；系统开启「减少动态效果」时尊重系统设置不自动转。
  var autoRotate = !reduce, spin = 0, rafId = 0, lastTick = 0;
  var liteUntil = 0, liteTimer = 0, rectCache = null, tipAt = 0;
  var zoomTarget = 1, zoomAnchor = null;
  var born = performance.now(), introT = 0;
  var userAdjusted = false;
  var PROJ = [];
  var lastRead = 0, fpsFrames = 0, fpsT = performance.now(), fpsShow = 60;

  var PITCH_LIMIT = 1.15;
  var cam = { yaw: -0.42, pitch: 0.20, zoom: 1, fx: 1, fy: 1, panX: 0, panY: 0, dist: 1040 };
  var HOME = { yaw: -0.42, pitch: 0.20 };
  var perf = { layout: 0, frame: 0, frames: 0, firstFrame: 0 };

  // ---------------------------------------------------------------- 顶部指标
  var totalE = DATA.total_entities || nodes.length || 0;
  var coverage = totalE > 0 ? Math.min(100, nodes.length / totalE * 100) : 0;
  metricNum.textContent = coverage.toFixed(1);
  metricFill.style.width = Math.max(0, coverage).toFixed(1) + "%";
  metricSub.textContent = nodes.length + " ENTITIES / " + edges.length + " RELATIONS / " +
    Object.keys(DATA.types).length + " TYPES";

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

  // ---------------------------------------------------------------- 类型标签栏
  var chips = [];
  function makeChip(kind, label, count, zh) {
    var chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chip";
    chip.setAttribute("aria-pressed", "false");
    chip.title = kind ? "只看「" + kind + "」类型，再次点击取消" : "显示全部类型";
    var sp = document.createElement("span");
    sp.className = zh ? "zh" : "";
    sp.textContent = label;
    chip.appendChild(sp);
    var b = document.createElement("b");
    b.textContent = count;
    chip.appendChild(b);
    chip.addEventListener("click", function () {
      focusType = kind && focusType === kind ? "" : kind;
      syncChips();
      draw(performance.now());
    });
    chips.push({ el: chip, kind: kind });
    legend.appendChild(chip);
  }
  function syncChips() {
    chips.forEach(function (c) {
      c.el.setAttribute("aria-pressed", (c.kind === "" ? focusType === "" : c.kind === focusType) ? "true" : "false");
    });
  }
  makeChip("", "全部 ALL", nodes.length, false);
  Object.keys(DATA.types).forEach(function (kind) {
    makeChip(kind, (EN[kind] || "TYPE") + " " + kind, DATA.types[kind], false);
  });
  syncChips();

  // ---------------------------------------------------------------- 背景烘焙
  // 浅灰纸面 + 中央柔光 + 细颗粒；只画一次，之后每帧只 blit。
  function paintBackground() {
    bgctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    bgctx.globalCompositeOperation = "source-over";
    bgctx.globalAlpha = 1;
    bgctx.fillStyle = PAPER;
    bgctx.fillRect(0, 0, W, H);

    // 中央柔光：模拟参考图中间偏亮、四周略灰的纸面。
    var gx = W * .5, gy = H * .46;
    var rg = bgctx.createRadialGradient(gx, gy, 0, gx, gy, Math.max(W, H) * .62);
    rg.addColorStop(0, "rgba(255,255,255,.95)");
    rg.addColorStop(.42, "rgba(252,252,250,.62)");
    rg.addColorStop(.78, "rgba(246,246,244,.18)");
    rg.addColorStop(1, "rgba(243,243,241,0)");
    bgctx.fillStyle = rg;
    bgctx.fillRect(0, 0, W, H);

    // 纸纹颗粒：在设备像素里点 1px 的明暗点，放大看有纸质，缩略看仍是纯色。
    bgctx.setTransform(1, 0, 0, 1, 0, 0);
    var DW = Math.max(1, Math.round(W * DPR));
    var DH = Math.max(1, Math.round(H * DPR));
    var seed = 20261223;
    function rnd() { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed / 0x7fffffff; }
    var grain = Math.min(14000, Math.round(DW * DH / 42));
    for (var i = 0; i < grain; i++) {
      bgctx.globalAlpha = .012 + rnd() * .038;
      bgctx.fillStyle = rnd() > .58 ? "#1B1B18" : "#FFFFFF";
      bgctx.fillRect((rnd() * DW) | 0, (rnd() * DH) | 0, 1, 1);
    }

    // 四周收暗：把注意力收进画面中心。
    bgctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    bgctx.globalAlpha = 1;
    var vg = bgctx.createRadialGradient(W * .5, H * .47, Math.min(W, H) * .34,
                                        W * .5, H * .47, Math.max(W, H) * .78);
    vg.addColorStop(0, "rgba(24,24,18,0)");
    vg.addColorStop(1, "rgba(24,24,18,.075)");
    bgctx.fillStyle = vg;
    bgctx.fillRect(0, 0, W, H);
  }

  function resize() {
    var rect = stage.getBoundingClientRect();
    rectCache = null;
    W = Math.max(1, rect.width); H = Math.max(1, rect.height);
    DPR = Math.min(2.5, Math.max(2, window.devicePixelRatio || 1));
    [canvas, bg].forEach(function (el) {
      el.width = Math.round(W * DPR); el.height = Math.round(H * DPR);
    });
    ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    var hudRect = hudEl.getBoundingClientRect();
    topGuard = Math.ceil(hudRect.bottom - rect.top) + 10;
    bottomGuard = Math.ceil(rect.bottom - footEl.getBoundingClientRect().top) + 12;
    paintBackground();
    if (!userAdjusted) fit();
    draw(performance.now());
  }

  // ---------------------------------------------------------------- 三维布局
  function step(a) {
    if (sparse) return;
    var i, j, n, m, dx, dy, dz, d2, f;
    for (i = 0; i < nodes.length; i++) {
      n = nodes[i];
      for (j = i + 1; j < nodes.length; j++) {
        m = nodes[j];
        dx = n.x - m.x; dy = n.y - m.y; dz = (n.z - m.z) * .55;
        d2 = dx * dx + dy * dy + dz * dz;
        if (d2 < .01) {
          dx = Math.random() - .5; dy = Math.random() - .5; dz = Math.random() - .5;
          d2 = 1;
        }
        // 只在短程内排斥：长程斥力会把几个文档社区推成彼此分离的几团，短程斥力让它们
        // 叠在同一颗圆盘里，各自织网又互相穿插，才像参考图那样是一整团线絮。
        if (d2 > 12100) continue;
        f = (46 * a) / d2;
        dx *= f; dy *= f; dz *= f * .6;
        n.vx += dx; n.vy += dy; n.vz += dz;
        m.vx -= dx; m.vy -= dy; m.vz -= dz;
      }
    }
    edges.forEach(function (e) {
      n = nodes[e.s]; m = nodes[e.t];
      dx = m.x - n.x; dy = m.y - n.y; dz = m.z - n.z;
      var d = Math.sqrt(dx * dx + dy * dy + dz * dz) || 1;
      f = (d - 18) * .022 * a;
      dx = dx / d * f; dy = dy / d * f; dz = dz / d * f;
      n.vx += dx; n.vy += dy; n.vz += dz;
      m.vx -= dx; m.vy -= dy; m.vz -= dz;
    });
    // 共现丝线带很弱的弹簧：把没有显式关系的文档小团也拉进主团，而不是另起一岛。
    threads.forEach(function (e) {
      n = nodes[e.s]; m = nodes[e.t];
      dx = m.x - n.x; dy = m.y - n.y;
      var d = Math.sqrt(dx * dx + dy * dy) || 1;
      f = (d - 24) * .005 * a;
      dx = dx / d * f; dy = dy / d * f;
      n.vx += dx; n.vy += dy;
      m.vx -= dx; m.vy -= dy;
    });
    nodes.forEach(function (node) {
      // 强向心：像引力把整团网压成一颗圆润的线团；y 略强一点，横屏里更接近圆形而不是长条。
      node.vx -= node.x * .0078 * a;
      node.vy -= node.y * .0086 * a;
      node.vz -= node.z * .017 * a;
      if (node.pinned) { node.vx = node.vy = node.vz = 0; return; }
      node.x += node.vx; node.y += node.vy; node.z += node.vz;
      node.vx *= .80; node.vy *= .80; node.vz *= .80;
    });
  }

  // 连通分量：真实知识库里常有一个主网 + 一份没和主网共享实体的文档小团 +
  // 个别孤立名词。力导向会把小团和孤点甩到很远，导致归一化时主网被压扁，
  // 所以先把小团贴着主网外缘摆好，让整张图仍是一团紧凑的「星图」。
  function connectedComponents() {
    var nb = nodes.map(function () { return []; });
    edges.forEach(function (e) { nb[e.s].push(e.t); nb[e.t].push(e.s); });
    var seen = nodes.map(function () { return false; }), comps = [];
    for (var i = 0; i < nodes.length; i++) {
      if (seen[i]) continue;
      var stack = [i], comp = [];
      seen[i] = true;
      while (stack.length) {
        var u = stack.pop(); comp.push(u);
        for (var k = 0; k < nb[u].length; k++) {
          var v = nb[u][k];
          if (!seen[v]) { seen[v] = true; stack.push(v); }
        }
      }
      comps.push(comp);
    }
    comps.sort(function (a, b) { return b.length - a.length; });
    return comps;
  }

  function boundsOf(list) {
    var b = { minX: Infinity, maxX: -Infinity, minY: Infinity, maxY: -Infinity };
    list.forEach(function (idx) {
      var n = nodes[idx];
      b.minX = Math.min(b.minX, n.x); b.maxX = Math.max(b.maxX, n.x);
      b.minY = Math.min(b.minY, n.y); b.maxY = Math.max(b.maxY, n.y);
    });
    b.cx = (b.minX + b.maxX) / 2; b.cy = (b.minY + b.maxY) / 2;
    b.hw = Math.max(1, (b.maxX - b.minX) / 2); b.hh = Math.max(1, (b.maxY - b.minY) / 2);
    return b;
  }

  function packComponents() {
    if (nodes.length < 13) return;
    var comps = connectedComponents();
    if (comps.length < 2) return;
    var main = boundsOf(comps[0]);
    for (var ci = 1; ci < comps.length; ci++) {
      var comp = comps[ci], b = boundsOf(comp);
      var dx = b.cx - main.cx, dy = b.cy - main.cy;
      var len = Math.sqrt(dx * dx + dy * dy);
      if (len < 1) { dx = 1; dy = .25; len = Math.sqrt(dx * dx + dy * dy); }
      dx /= len; dy /= len;
      // 小团从原来的方向贴回主网边缘；主网按椭圆半径算，横向宽、纵向矮。
      var rMain = 1 / Math.sqrt(Math.pow(dx / (main.hw * 1.08), 2) + Math.pow(dy / (main.hh * 1.08), 2));
      var compR = Math.sqrt(b.hw * b.hw + b.hh * b.hh);
      // 小团不甩到外面另起一岛，而是压进主团内圈（0.7 半径处），和主团叠成一整片线团。
      var dist = rMain * .70 + compR * .12;
      var tx = main.cx + dx * dist, ty = main.cy + dy * dist;
      var sx = tx - b.cx, sy = ty - b.cy;
      comp.forEach(function (idx) { nodes[idx].x += sx; nodes[idx].y += sy; });
    }
  }

  // 参考图是一团「毛边圆团」：整体近圆（不扁）、轮廓不平滑（不是光滑球），而且是一团
  // 真正的三维体积——参考图的相机就在 YAW -1.49 / PIT -0.44 的侧视角，看起来仍然是
  // 满满一团。之前把节点摊在很薄的 z 层里（±38），一转侧边就压成一根竖条，这是「扁」的根源。
  // 现在用 5 个三维球状子团（核心 + 四个带 z 偏移的鼓包）按球面 Fibonacci 体积均匀铺点，
  // x/y/z 三个方向的尺度接近（约 1.5 : 1.4 : 1.3），再叠径向抖动和少量外甩触须，
  // 从任何角度看都是有鼓包、有凹口的毛边线团，而不是薄片或光滑球。
  function discLayout() {
    var N = nodes.length;
    var seed = 20261223;
    function rnd() { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed / 0x7fffffff; }
    var order = [];
    for (var i = 0; i < N; i++) order.push(i);
    order.sort(function (a, b) {
      return (nodes[b].degree + nodes[b].mentions * 2) - (nodes[a].degree + nodes[a].mentions * 2);
    });
    var lobes = [
      { x:  .00, y:  .00, z:  .00, r: .64, w: .30 },   // 核心球团
      { x: -.32, y: -.20, z: -.24, r: .46, w: .18 },   // 左上后鼓包
      { x:  .34, y: -.22, z:  .22, r: .44, w: .17 },   // 右上前鼓包
      { x:  .28, y:  .34, z: -.20, r: .43, w: .17 },   // 右下后鼓包
      { x: -.30, y:  .32, z:  .22, r: .42, w: .18 }    // 左下前鼓包
    ];
    var counts = lobes.map(function (L) { return Math.max(1, Math.round(L.w * N)); });
    var total = counts.reduce(function (a, b) { return a + b; }, 0);
    counts[0] += N - total;
    var cursors = lobes.map(function () { return 0; });
    var R = 320;
    order.forEach(function (idx, rank) {
      var n = nodes[idx];
      // 按权重轮转分配到各个子团（不是随机乱撒，保证每个鼓包都有人、核心更厚）
      var pick = ((rank * 7 + 3) % 10 + .5) / 10, acc = 0, li = 0;
      for (var L = 0; L < lobes.length; L++) {
        acc += lobes[L].w;
        if (pick <= acc) { li = L; break; }
      }
      var k = cursors[li]++, K = Math.max(1, counts[li]);
      var t = (k + .5) / K;
      // 球面 Fibonacci 方向 + 体积均匀的半径（cbrt），让每个鼓包是一颗实心线团而不是空壳。
      var zf = 1 - 2 * t;
      var rf = Math.sqrt(Math.max(0, 1 - zf * zf));
      var phi = k * 2.399963 + li * 1.13 + (rnd() - .5) * .56;
      var shell = Math.pow(.10 + .90 * rnd(), .3333);
      var rr = lobes[li].r * shell * (.80 + rnd() * .38);
      var x = lobes[li].x + Math.cos(phi) * rf * rr;
      var y = lobes[li].y + Math.sin(phi) * rf * rr;
      var z = lobes[li].z + zf * rr;
      // 少量外层节点沿三维径向外甩成短触须/毛刺，打破光滑球面轮廓
      if (k > 4 && k % 17 === 7) {
        var cl = Math.sqrt(x * x + y * y + z * z) || 1;
        var push = .10 + rnd() * .13;
        x += x / cl * push; y += y / cl * push; z += z / cl * push * .8;
      }
      n.x = x * R;
      n.y = y * R;
      n.z = z * R;
      n.vx = n.vy = n.vz = 0;
    });
  }

  function normalizeLayout() {
    if (!nodes.length) return;
    if (nodes.length > 24) { discLayout(); return; }
    packComponents();
    var minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    var minZ = Infinity, maxZ = -Infinity;
    nodes.forEach(function (n) {
      minX = Math.min(minX, n.x); maxX = Math.max(maxX, n.x);
      minY = Math.min(minY, n.y); maxY = Math.max(maxY, n.y);
      minZ = Math.min(minZ, n.z); maxZ = Math.max(maxZ, n.z);
    });
    var spanX = Math.max(1, maxX - minX), spanY = Math.max(1, maxY - minY);
    var spanZ = Math.max(1, maxZ - minZ);
    // 横向比纵向略宽，接近参考图里那团横向铺开的圆润线团；z 只留一点纵深。
    var s = Math.min(780 / spanX, 560 / spanY);
    var cx = (minX + maxX) / 2, cy = (minY + maxY) / 2, cz = (minZ + maxZ) / 2;
    var zMax = 1;
    nodes.forEach(function (n) { zMax = Math.max(zMax, Math.abs((n.z - cz) * s)); });
    var zs = s * Math.min(1, 90 / zMax);
    nodes.forEach(function (n) {
      n.x = (n.x - cx) * s; n.y = (n.y - cy) * s; n.z = (n.z - cz) * zs;
      n.vx = n.vy = n.vz = 0;
    });
  }

  // 荧光黄六边形散在全团各处：把节点按方位分成 8 个扇区，每区挑 2 个（度数优先），
  // 避免黄色信标全挤在中心几个枢纽上——参考图里它们是零星落在网的外围和内圈。
  function spreadBeacons() {
    if (sparse || nodes.length < 10) return;
    hot = {};
    var cx = 0, cy = 0, k;
    for (k = 0; k < nodes.length; k++) { cx += nodes[k].x; cy += nodes[k].y; }
    cx /= nodes.length; cy /= nodes.length;
    var sectors = [];
    nodes.forEach(function (n) {
      var ang = Math.atan2(n.y - cy, n.x - cx) + Math.PI;
      var si = Math.max(0, Math.min(7, Math.floor(ang / (Math.PI * 2) * 8)));
      (sectors[si] || (sectors[si] = [])).push(n);
    });
    sectors.forEach(function (list) {
      if (!list) return;
      list.sort(function (a, b) {
        return (b.degree * 2 + b.mentions) - (a.degree * 2 + a.mentions);
      });
      list.slice(0, 2).forEach(function (n) { hot[n.i] = 1; });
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
    var k = cam.dist / Math.max(280, cam.dist - z2);
    var sx = cam.fx * cam.zoom, sy = cam.fy * cam.zoom;
    return {
      x: W / 2 + x1 * sx * k + cam.panX,
      y: H / 2 + y2 * sy * k + cam.panY,
      z: z2, k: k
    };
  }
  // 节点半径跟随「较紧的那一轴」放大，横屏拉宽网时节点不会跟着被拉成巨点。
  function nScale() { return Math.sqrt(cam.fx * cam.fy) * cam.zoom; }

  function fit() {
    if (!nodes.length) return;
    userAdjusted = false;
    cam.zoom = 1; cam.fx = 1; cam.fy = 1; cam.panX = 0; cam.panY = 0;
    var padX = Math.max(64, W * .07), padTop = topGuard + 26, padBottom = H - bottomGuard - 14;
    var minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    nodes.forEach(function (n) {
      var p = project(n);
      var x = p.x - W / 2, y = p.y - H / 2;
      minX = Math.min(minX, x); maxX = Math.max(maxX, x);
      minY = Math.min(minY, y); maxY = Math.max(maxY, y);
    });
    var spanX = Math.max(60, maxX - minX), spanY = Math.max(60, maxY - minY);
    // 横竖分别适配：横屏时把网横向铺开，既不留大片空白，也不裁切节点。
    var fitX = Math.max(80, W - padX * 2) / spanX;
    var fitY = Math.max(80, padBottom - padTop) / spanY;
    fitX = Math.max(.05, Math.min(3.4, fitX));
    fitY = Math.max(.05, Math.min(3.4, fitY));
    if (sparse) {
      var g = Math.min(fitX, fitY, 2.1);
      fitX = g; fitY = g;
    } else {
      // 参考图的星图是悬在大片留白里的一团圆线团：等比缩放、不拉扁，再收缩到可用区域的 96%。
      var gu = Math.min(fitX, fitY) * .96;
      fitX = gu; fitY = gu;
    }
    cam.fx = fitX; cam.fy = fitY; cam.zoom = 1;
    zoomTarget = 1;
    zoomAnchor = null;
    cam.panX = -((minX + maxX) / 2) * fitX;
    cam.panY = (padTop + padBottom) / 2 - ((minY + maxY) / 2) * fitY - H / 2;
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

  function radius(node) {
    // 参考图里的节点都很小：多数只是 1.5~2.5px 的小点 / 空心圈，靠密度而不是靠体积抢眼。
    var px = Math.min(3.4, .85 + Math.sqrt(node.mentions + 1) * .22 +
      Math.min(1.4, node.degree * .11));
    if (sparse) { px = Math.min(11, px * 2.2 + 2.0); }
    return px;
  }
  function dimmed(node) {
    if (focusType && node.type !== focusType) return true;
    var src = hover >= 0 ? hover : selected;
    if (src >= 0 && src !== node.i && !(adj[src] || {})[node.i]) return true;
    return false;
  }

  // 边的装饰参数：哪条边在哪个位置点一段荧光黄「信号」，建图期确定一次。
  var edgeStyled = false;
  function styleEdges() {
    edgeStyled = true;
    for (var ei = 0; ei < edges.length; ei++) {
      var e = edges[ei];
      var h1 = (((ei % 97) * 37 + 11) % 100) / 100;
      // 荧光黄信号均匀撒在全团边缘上（不再只围着枢纽），像参考图里随手划过的高亮笔触。
      if (edges.length > 10 && h1 < .155) {
        e.sigT = .16 + (((ei * 53) % 67) / 100);
        e.sigLen = 7 + ((ei * 29) % 13);
        e.sigW = 2.7 + ((ei * 13) % 4) * .42;
      }
    }
    for (var ti = 0; ti < threads.length; ti++) {
      var th = threads[ti];
      var h2 = (((ti % 89) * 41 + 17) % 100) / 100;
      if (threads.length > 10 && h2 < .055) {
        th.sigT = .14 + (((ti * 47) % 70) / 100);
        th.sigLen = 7 + ((ti * 23) % 12);
        th.sigW = 2.5 + ((ti * 11) % 4) * .42;
      }
    }
  }

  // ---------------------------------------------------------------- 节点字形
  function hexPath(x, y, rr) {
    ctx.beginPath();
    for (var k = 0; k < 6; k++) {
      var ang = -Math.PI / 2 + k * Math.PI / 3;
      var hx = x + Math.cos(ang) * rr, hy = y + Math.sin(ang) * rr;
      if (k === 0) ctx.moveTo(hx, hy); else ctx.lineTo(hx, hy);
    }
    ctx.closePath();
  }
  // 荧光黄六边形：枢纽信标、悬停/选中、当前筛选类型都用它，像参考图中的黄色节点。
  function drawHot(x, y, r, alpha, active) {
    var rr = Math.max(active ? 4.6 : 3.0, r + (active ? 1.8 : 1.05));
    ctx.globalAlpha = alpha;
    hexPath(x, y, rr);
    ctx.fillStyle = ACID;
    ctx.fill();
    ctx.strokeStyle = INK;
    ctx.lineWidth = active ? 1.7 : 1.1;
    ctx.stroke();
    ctx.fillStyle = INK;
    ctx.beginPath();
    ctx.arc(x, y, Math.max(.8, rr * .27), 0, 6.2832);
    ctx.fill();
  }
  // 普通节点：墨黑字形，按类型区分形状，前实后虚。
  function drawGlyph(glyph, x, y, r, alpha) {
    ctx.globalAlpha = alpha;
    ctx.strokeStyle = INK;
    ctx.fillStyle = INK;
    if (glyph === "ring") {
      var rr = Math.max(1.9, r);
      ctx.lineWidth = Math.max(1.0, Math.min(1.4, rr * .36));
      ctx.beginPath(); ctx.arc(x, y, rr, 0, 6.2832); ctx.stroke();
      if (rr > 2.7) {
        ctx.beginPath(); ctx.arc(x, y, Math.max(.55, rr * .18), 0, 6.2832); ctx.fill();
      }
    } else if (glyph === "target") {
      var rt = Math.max(2.1, r * .95);
      ctx.lineWidth = Math.max(1.0, Math.min(1.35, rt * .34));
      ctx.beginPath(); ctx.arc(x, y, rt, 0, 6.2832); ctx.stroke();
      ctx.beginPath(); ctx.arc(x, y, Math.max(.75, rt * .34), 0, 6.2832); ctx.fill();
    } else if (glyph === "square") {
      var s = Math.max(1.95, r * 1.32);
      ctx.fillRect(x - s / 2, y - s / 2, s, s);
    } else if (glyph === "diamond") {
      var d = Math.max(2.2, r * 1.45);
      ctx.beginPath();
      ctx.moveTo(x, y - d); ctx.lineTo(x + d * .82, y);
      ctx.lineTo(x, y + d); ctx.lineTo(x - d * .82, y);
      ctx.closePath();
      if (r < 3.1) ctx.fill();
      else { ctx.lineWidth = .95; ctx.stroke(); }
    } else if (glyph === "triangle") {
      var tt = Math.max(2.35, r * 1.55);
      ctx.beginPath();
      ctx.moveTo(x, y - tt); ctx.lineTo(x + tt * .92, y + tt * .72);
      ctx.lineTo(x - tt * .92, y + tt * .72);
      ctx.closePath();
      ctx.fill();
    } else if (glyph === "plus" || glyph === "cross") {
      var l = Math.max(2.05, r * 1.35);
      ctx.lineWidth = 1.05;
      ctx.lineCap = "butt";
      ctx.beginPath();
      if (glyph === "plus") {
        ctx.moveTo(x - l, y); ctx.lineTo(x + l, y);
        ctx.moveTo(x, y - l); ctx.lineTo(x, y + l);
      } else {
        var q = l * .72;
        ctx.moveTo(x - q, y - q); ctx.lineTo(x + q, y + q);
        ctx.moveTo(x + q, y - q); ctx.lineTo(x - q, y + q);
      }
      ctx.stroke();
      ctx.lineCap = "round";
    } else if (glyph === "hex") {
      var rh = Math.max(2.25, r * 1.08);
      hexPath(x, y, rh);
      if (r < 2.2) ctx.fill();
      else { ctx.lineWidth = 1.0; ctx.stroke(); }
    } else {
      ctx.beginPath();
      ctx.arc(x, y, Math.max(.95, r * .58), 0, 6.2832);
      ctx.fill();
    }
  }
  // 对焦框：四角短线，套住当前悬停/选中的节点。
  function drawBrackets(x, y, R) {
    var arm = Math.max(5, Math.min(9, R * .34));
    ctx.globalAlpha = .95;
    ctx.strokeStyle = INK;
    ctx.lineWidth = 1.5;
    ctx.lineCap = "butt";
    ctx.beginPath();
    ctx.moveTo(x - R, y - R + arm); ctx.lineTo(x - R, y - R); ctx.lineTo(x - R + arm, y - R);
    ctx.moveTo(x + R - arm, y - R); ctx.lineTo(x + R, y - R); ctx.lineTo(x + R, y - R + arm);
    ctx.moveTo(x + R, y + R - arm); ctx.lineTo(x + R, y + R); ctx.lineTo(x + R - arm, y + R);
    ctx.moveTo(x - R + arm, y + R); ctx.lineTo(x - R, y + R); ctx.lineTo(x - R, y + R - arm);
    ctx.stroke();
    ctx.lineCap = "round";
  }

  // ---------------------------------------------------------------- 绘制
  function draw(now) {
    var t1 = performance.now();
    var light = performance.now() < liteUntil;
    if (!edgeStyled) styleEdges();

    ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    ctx.clearRect(0, 0, W, H);
    ctx.globalCompositeOperation = "source-over";
    ctx.lineCap = "round";
    ctx.lineJoin = "round";

    var i, p, ei, e, a, b;
    var minZ = Infinity, maxZ = -Infinity;
    PROJ = new Array(nodes.length);
    for (i = 0; i < nodes.length; i++) {
      p = project(nodes[i]);
      PROJ[i] = p;
      if (p.z < minZ) minZ = p.z;
      if (p.z > maxZ) maxZ = p.z;
    }
    var zSpan = Math.max(1, maxZ - minZ);
    function depthA(z) { return .26 + .74 * ((z - minZ) / zSpan); }
    introT = reduce ? 1 : Math.min(1, (now - born) / 620);
    var intro = 1 - Math.pow(1 - introT, 3);
    var focusSrc = hover >= 0 ? hover : selected;

    // 关系网第 0 遍：同文档共现丝线，极淡，只负责把整团网织密。
    var ti, th;
    for (ti = 0; ti < threads.length; ti++) {
      th = threads[ti];
      a = PROJ[th.s]; b = PROJ[th.t];
      th._skip = false;
      if (!a || !b) { th._skip = true; continue; }
      if ((a.x < -80 && b.x < -80) || (a.x > W + 80 && b.x > W + 80) ||
          (a.y < -80 && b.y < -80) || (a.y > H + 80 && b.y > H + 80)) { th._skip = true; continue; }
      var dalT = depthA((a.z + b.z) / 2);
      th._dal = dalT;
      th._dim = focusSrc >= 0 || !!focusType;
      var at = (.036 + .10 * dalT) * (th._dim ? .22 : 1) * intro;
      ctx.strokeStyle = INK;
      ctx.globalAlpha = at;
      ctx.lineWidth = Math.max(.34, .36 + .34 * dalT);
      ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
    }

    // 关系网第一遍：发丝细线，前实后虚，先把「结构」铺出来。
    for (ei = 0; ei < edges.length; ei++) {
      e = edges[ei];
      a = PROJ[e.s]; b = PROJ[e.t];
      e._skip = false;
      if (!a || !b) { e._skip = true; continue; }
      if ((a.x < -80 && b.x < -80) || (a.x > W + 80 && b.x > W + 80) ||
          (a.y < -80 && b.y < -80) || (a.y > H + 80 && b.y > H + 80)) { e._skip = true; continue; }
      var dal = depthA((a.z + b.z) / 2);
      var active = hover >= 0 && (e.s === hover || e.t === hover);
      var soft = selected >= 0 && (e.s === selected || e.t === selected);
      var fEdge = !!focusType && (nodes[e.s].type === focusType || nodes[e.t].type === focusType);
      var fOut = !!focusType && !fEdge;
      var hubDamp = 1 / (1 + .004 * Math.max(nodes[e.s].degree, nodes[e.t].degree));
      var alpha = fOut ? .022
        : active ? .82
        : soft ? .58
        : (.075 + .30 * dal) * hubDamp;
      if (focusSrc >= 0 && !active && !soft) alpha *= .26;
      alpha *= intro;
      e._active = active; e._soft = soft; e._fEdge = fEdge; e._fOut = fOut;
      e._dal = dal; e._dim = focusSrc >= 0 && !active && !soft;
      ctx.strokeStyle = INK;
      ctx.globalAlpha = alpha;
      ctx.lineWidth = active ? 1.25 : (soft ? 1.05 : Math.max(.42, .44 + .44 * dal));
      ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
    }

    // 第二遍：悬停/选中的关系整条描成荧光黄；其余边在固定位置点一段黄色「信号」。
    for (ei = 0; ei < edges.length; ei++) {
      e = edges[ei];
      if (e._skip) continue;
      a = PROJ[e.s]; b = PROJ[e.t];
      if (e._active || e._soft) {
        ctx.strokeStyle = ACID;
        ctx.globalAlpha = intro * (e._active ? .98 : .80);
        ctx.lineWidth = e._active ? 3.8 : 2.7;
        ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
        continue;
      }
      if (focusType) {
        if (e._fEdge) {
          ctx.save();
          ctx.setLineDash([9, 6]);
          ctx.strokeStyle = ACID;
          ctx.globalAlpha = intro * .95;
          ctx.lineWidth = 2.4;
          ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
          ctx.restore();
        }
        continue;
      }
      if (e._dim || !e.sigLen) continue;
      var tx = a.x + (b.x - a.x) * e.sigT;
      var ty = a.y + (b.y - a.y) * e.sigT;
      var vx = b.x - a.x, vy = b.y - a.y;
      var vl = Math.sqrt(vx * vx + vy * vy) || 1;
      vx /= vl; vy /= vl;
      var half = e.sigLen / 2;
      ctx.strokeStyle = ACID;
      ctx.globalAlpha = intro * (.72 + .28 * e._dal);
      ctx.lineWidth = e.sigW;
      ctx.beginPath();
      ctx.moveTo(tx - vx * half, ty - vy * half);
      ctx.lineTo(tx + vx * half, ty + vy * half);
      ctx.stroke();
    }
    // 共现丝线上的高亮笔触：无聚焦时才出现，悬停/筛选时让位给真实关系。
    if (!focusSrc && !focusType) {
      for (ti = 0; ti < threads.length; ti++) {
        th = threads[ti];
        if (th._skip || !th.sigLen || th._dim) continue;
        a = PROJ[th.s]; b = PROJ[th.t];
        var hx = a.x + (b.x - a.x) * th.sigT;
        var hy = a.y + (b.y - a.y) * th.sigT;
        var hvx = b.x - a.x, hvy = b.y - a.y;
        var hvl = Math.sqrt(hvx * hvx + hvy * hvy) || 1;
        hvx /= hvl; hvy /= hvl;
        var hhalf = th.sigLen / 2;
        ctx.strokeStyle = ACID;
        ctx.globalAlpha = intro * (.58 + .36 * th._dal);
        ctx.lineWidth = th.sigW;
        ctx.beginPath();
        ctx.moveTo(hx - hvx * hhalf, hy - hvy * hhalf);
        ctx.lineTo(hx + hvx * hhalf, hy + hvy * hhalf);
        ctx.stroke();
      }
    }
    ctx.globalAlpha = 1;

    // 墨点微粒：像纸面星尘，压在线团底层，只添颗粒感。
    ctx.fillStyle = INK;
    for (var mi = 0; mi < motes.length; mi++) {
      var mo = motes[mi], mp = project(mo);
      if (mp.x < 0 || mp.x > W || mp.y < 0 || mp.y > H) continue;
      ctx.globalAlpha = mo.a * (focusSrc >= 0 || focusType ? .35 : 1) * intro;
      ctx.beginPath(); ctx.arc(mp.x, mp.y, mo.r, 0, 6.2832); ctx.fill();
    }

    // 节点：先远后近（画家算法）。
    var order = [];
    for (i = 0; i < nodes.length; i++) order.push(i);
    order.sort(function (x, y) { return PROJ[x].z - PROJ[y].z; });

    ctx.globalCompositeOperation = "source-over";
    var rCap = sparse ? 10 : 3.8;
    for (var oi = 0; oi < order.length; oi++) {
      var idx = order[oi], n = nodes[idx], pp = PROJ[idx];
      if (pp.x < -16 || pp.x > W + 16 || pp.y < -16 || pp.y > H + 16) continue;
      var r = Math.max(.9, Math.min(rCap, radius(n) * nScale() * pp.k));
      var dalN = depthA(pp.z);
      var out = dimmed(n);
      var activeN = idx === hover || idx === selected;
      var focusN = !!focusType && n.type === focusType;
      var hotN = hot[idx] === 1 && !focusType;
      var aN = (out ? .13 : (.52 + .48 * dalN)) * intro;
      if (activeN || focusN || hotN) {
        drawHot(pp.x, pp.y, r, out && !focusN && !activeN ? .2 : 1, activeN);
      } else {
        drawGlyph(n.glyph, pp.x, pp.y, r, aN);
      }
      if (activeN) drawBrackets(pp.x, pp.y, Math.max(12, r + 9));
    }
    ctx.globalAlpha = 1;

    drawLabels(light);

    // 底部读数：把相机姿态与帧率直接写出来，像参考图的 HUD 状态行。
    if (now - lastRead > 100) {
      lastRead = now;
      var sign = function (v) { return (v >= 0 ? "+" : "-") + Math.abs(v).toFixed(2); };
      readEl.textContent = "YAW " + sign(cam.yaw) + " / PIT " + sign(cam.pitch) +
        " / ZOOM " + cam.zoom.toFixed(2) + "× / " + Math.round(fpsShow) + " FPS";
    }
    perf.frame = performance.now() - t1;
    perf.frames += 1;
    if (!perf.firstFrame) perf.firstFrame = perf.frame;
  }

  // ---------------------------------------------------------------- 标注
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

  // 参考图的标注样式：斜体等宽「TYPE / 类型」+ 荧光黄折线引线 + 名称下的荧光笔色块。
  function drawCallout(spec, p, r, lx, ly, eyeText, name, eyeFont, nameFont, ew, nw,
                       eyeH, nameH, boxW, boxH) {
    var primary = spec.primary, alwaysL = spec.always, anchor = spec.anchor;
    var la = Math.min(1, Math.max(0, (introT - .2) / .45));
    if (la <= 0) return;
    var strong = primary || alwaysL;
    var leaderY = ly + eyeH + 5;
    var lineW = strong ? 3.4 : 2.4;
    var lineStart = lx - 10;
    var lineEnd = Math.min(W - 8, lx + Math.max(ew, nw) + (strong ? 24 : 14));

    // 折线引线：节点边缘 → 标签下划线起点 → 向右延伸
    var dx = p.x - lineStart, dy = p.y - leaderY;
    var dist = Math.sqrt(dx * dx + dy * dy) || 1;
    var sx = p.x - dx / dist * (r + 5), sy = p.y - dy / dist * (r + 5);
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    ctx.globalAlpha = la * (strong ? .98 : .78);
    ctx.strokeStyle = ACID;
    ctx.lineWidth = lineW;
    ctx.beginPath();
    ctx.moveTo(sx, sy);
    ctx.lineTo(lineStart, leaderY);
    ctx.lineTo(lineEnd, leaderY);
    ctx.stroke();

    // 纸色背板：压住底下网线，标签在密集区域也读得清（参考图里背板很轻，不挖出白块）
    ctx.globalAlpha = la * (strong ? .74 : .55);
    ctx.fillStyle = PAPER;
    ctx.beginPath();
    if (ctx.roundRect) ctx.roundRect(lx - 6, ly - 4, boxW + 10, eyeH + 6, 3);
    else ctx.rect(lx - 6, ly - 4, boxW + 10, eyeH + 6);
    ctx.fill();
    var nameTop = ly + eyeH + 10;
    ctx.beginPath();
    if (ctx.roundRect) ctx.roundRect(lx - 6, nameTop - 2, nw + 14, nameH + 3, 3);
    else ctx.rect(lx - 6, nameTop - 2, nw + 14, nameH + 3);
    ctx.fill();

    // 眉题：TYPE / 类型
    ctx.letterSpacing = strong ? "1.4px" : "1px";
    ctx.font = eyeFont;
    ctx.textAlign = "left";
    ctx.textBaseline = "top";
    ctx.globalAlpha = la;
    ctx.fillStyle = primary ? "#0B0B09" : (alwaysL ? "#161613" : (anchor ? "#2B2B27" : "#85857D"));
    ctx.fillText(eyeText, lx, ly + 1);
    ctx.letterSpacing = "0px";

    // 名称下的荧光笔色块
    ctx.globalAlpha = la * (strong ? .96 : (anchor ? .88 : .55));
    ctx.fillStyle = ACID;
    ctx.fillRect(lx - 2, nameTop + nameH * .52, nw + 8, nameH * .52);

    // 名称
    ctx.globalAlpha = la;
    ctx.fillStyle = primary || alwaysL ? "#0B0B09" : (anchor ? "#141412" : "#3D3D38");
    ctx.font = nameFont;
    ctx.textBaseline = "top";
    ctx.fillText(name, lx, nameTop);
  }

  function drawLabels(light) {
    var specs = [];
    var always = sparse;
    var near = nearby();
    nodes.forEach(function (n) {
      var primary = n.i === hover || n.i === selected;
      var anchor = anchors[n.i] === 1;
      var neighbor = near[n.i] === 1 && !primary;
      if (!(always || primary || anchor || neighbor)) return;
      if (!primary && dimmed(n)) return;
      specs.push({ n: n, primary: primary, anchor: anchor, always: always });
    });
    // 主标签先占位，其次枢纽，最后邻居补充
    specs.sort(function (a, b) {
      function rank(s) { return s.primary ? 0 : (s.anchor ? 1 : 2); }
      return rank(a) - rank(b);
    });

    var placed = [];
    var safeTop = topGuard + 2, safeBottom = H - bottomGuard - 2;
    function hits(rect) {
      var pad = 5;
      for (var i = 0; i < placed.length; i++) {
        var q = placed[i];
        if (rect.x - pad < q.x + q.w && rect.x + rect.w + pad > q.x &&
            rect.y - pad < q.y + q.h && rect.y + rect.h + pad > q.y) return true;
      }
      return false;
    }

    specs.forEach(function (spec) {
      var n = spec.n, p = PROJ[n.i];
      if (!p) return;
      var r = Math.max(2, Math.min(sparse ? 11 : 6.6, radius(n) * nScale() * p.k));
      var primary = spec.primary, alwaysL = spec.always, anchor = spec.anchor;
      var name = n.name.length > 18 ? n.name.slice(0, 18) + "…" : n.name;
      var eyeText = (EN[n.type] || "ENTITY") + " / " + n.type;
      var eyeSize = alwaysL ? 13 : primary ? 14.5 : (anchor ? 13.5 : 11);
      var nameSize = alwaysL ? 14.5 : primary ? 16 : (anchor ? 15 : 12);
      var eyeFont = "italic 800 " + eyeSize + "px " + MONO + ", " + SANS;
      var nameFont = "800 " + nameSize + "px " + SANS;
      ctx.letterSpacing = (primary || alwaysL) ? "1.4px" : "1px";
      ctx.font = eyeFont;
      var ew = ctx.measureText(eyeText).width;
      ctx.letterSpacing = "0px";
      ctx.font = nameFont;
      var nw = ctx.measureText(name).width;
      var boxW = Math.max(ew, nw, (primary || alwaysL) ? 104 : 74) + 8;
      var eyeH = eyeSize + 4, nameH = nameSize + 6;
      var boxH = eyeH + 10 + nameH;

      var gap = Math.max(18, r + 16);
      var cands;
      if (primary) {
        cands = [
          [p.x + gap, p.y - boxH - r - 8],
          [p.x - boxW - gap, p.y - boxH - r - 8],
          [p.x + gap, p.y + r + 14],
          [p.x - boxW - gap, p.y + r + 14],
          [p.x - boxW / 2, p.y - boxH - r - 30],
          [p.x - boxW / 2, p.y + r + 30]
        ];
      } else if (alwaysL) {
        cands = [
          [p.x + gap, p.y - boxH / 2],
          [p.x - boxW - gap, p.y - boxH / 2],
          [p.x - boxW / 2, p.y - boxH - r - 12],
          [p.x - boxW / 2, p.y + r + 14],
          [p.x + gap, p.y - boxH - r - 8],
          [p.x - boxW - gap, p.y - boxH - r - 8]
        ];
      } else {
        var rightSide = p.x > W * .52;
        var downSide = p.y < safeTop + (safeBottom - safeTop) * .42;
        var ox = rightSide ? p.x + gap : p.x - boxW - gap;
        var oy = downSide ? p.y - boxH * .78 : p.y - boxH * .22;
        var oy2 = downSide ? p.y + r + 14 : p.y - boxH - r - 12;
        var ox2 = rightSide ? p.x - boxW - gap : p.x + gap;
        cands = [
          [ox, oy], [ox, oy2], [ox2, oy], [ox2, oy2],
          [p.x - boxW / 2, p.y - boxH - r - 16],
          [p.x - boxW / 2, p.y + r + 16]
        ];
      }

      var chosen = null;
      for (var ci = 0; ci < cands.length; ci++) {
        var lx = Math.max(12, Math.min(W - boxW - 12, cands[ci][0]));
        var ly = Math.max(safeTop + 2, Math.min(safeBottom - boxH - 2, cands[ci][1]));
        var rect = { x: lx - 8, y: ly - 6, w: boxW + 16, h: boxH + 12 };
        if (!hits(rect)) { chosen = { lx: lx, ly: ly, rect: rect }; break; }
      }
      if (!chosen) {
        if (!(primary || alwaysL)) return;
        var fx = Math.max(12, Math.min(W - boxW - 12, p.x + gap));
        var fy = Math.max(safeTop + 2, Math.min(safeBottom - boxH - 2, p.y - boxH - r - 10));
        chosen = { lx: fx, ly: fy, rect: { x: fx - 8, y: fy - 6, w: boxW + 16, h: boxH + 12 } };
      }
      placed.push(chosen.rect);
      drawCallout(spec, p, r, chosen.lx, chosen.ly, eyeText, name, eyeFont, nameFont,
                  ew, nw, eyeH, nameH, boxW, boxH);
    });
    ctx.globalAlpha = 1;
  }

  // ---------------------------------------------------------------- 帧调度
  function schedule() {
    if (rafId) return;
    rafId = requestAnimationFrame(frame);
  }
  function frame(t) {
    rafId = 0;
    var busy = false;
    var dt = Math.min(60, t - (lastTick || t));
    fpsFrames += 1;
    if (t - fpsT >= 500) {
      fpsShow = Math.max(1, Math.min(144, Math.round(fpsFrames * 1000 / (t - fpsT))));
      fpsFrames = 0; fpsT = t;
    }
    // 自动旋转默认开启；悬停节点、拖拽/平移或手动暂停时先停一下，离开后继续，方便看清信息卡。
    if (autoRotate && !paused && hover < 0 && dragging < 0 && !orbiting && !panning) {
      cam.yaw += .00016 * dt;
      busy = true;
    }
    if (!orbiting && Math.abs(spin) > 1e-4) { cam.yaw += spin; spin *= .94; busy = true; }
    if (Math.abs(zoomTarget - cam.zoom) > 1e-4) {
      cam.zoom += (zoomTarget - cam.zoom) * .24;
      if (zoomAnchor) {
        cam.panX = zoomAnchor.sx - W / 2 - zoomAnchor.wx * cam.fx * cam.zoom;
        cam.panY = zoomAnchor.sy - H / 2 - zoomAnchor.wy * cam.fy * cam.zoom;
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
    return { x: (sx - W / 2 - cam.panX) / (cam.fx * cam.zoom),
             y: (sy - H / 2 - cam.panY) / (cam.fy * cam.zoom) };
  }
  function pick(sx, sy) {
    var best = -1, bestD = Infinity;
    for (var i = 0; i < nodes.length; i++) {
      var p = PROJ[i];
      if (!p) continue;
      var r = Math.max(3, Math.min(6, radius(nodes[i]) * nScale() * p.k));
      var dx = p.x - sx, dy = p.y - sy;
      var d = Math.sqrt(dx * dx + dy * dy);
      if (d < r + 7 && d < bestD) { best = i; bestD = d; }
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
    tipEn.textContent = (EN[n.type] || "ENTITY") + " / " + n.mentions + " HITS";
    tipStat.textContent = "提及 " + n.mentions + " · 关系 " + n.degree + " · 文档 " + n.docs;
    tipDesc.textContent = n.desc || "暂无描述";
    var docked = selected >= 0 && selected === index;
    tipHint.textContent = docked ? "已选中 / 再次点击取消 · ESC 取消" : "点击选中节点";
    if (docked) {
      tip.classList.add("docked");
      tip.style.left = "22px";
      tip.style.top = "auto";
      tip.style.bottom = (legend.getBoundingClientRect().height + 76) + "px";
    } else {
      tip.classList.remove("docked");
      tip.style.bottom = "";
      var tw = tip.offsetWidth || 240, th = tip.offsetHeight || 120;
      tip.style.left = Math.min(W - tw - 10, Math.max(10, sx + 18)) + "px";
      tip.style.top = Math.min(H - th - bottomGuard - 2, Math.max(topGuard + 2, sy + 18)) + "px";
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
    try { canvas.setPointerCapture(e.pointerId); } catch (err) {}
    hideHint();
  });

  canvas.addEventListener("pointermove", function (e) {
    var r = rectCache || (rectCache = canvas.getBoundingClientRect());
    var sx = e.clientX - r.left, sy = e.clientY - r.top;
    if (dragging >= 0 || orbiting || panning) {
      var dx = sx - last.x, dy = sy - last.y;
      if (dragging >= 0) {
        var p = PROJ[dragging] || { k: 1 };
        var ux = dx / (cam.fx * cam.zoom * p.k), uy = dy / (cam.fy * cam.zoom * p.k);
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
        spin = Math.max(-.02, Math.min(.02, dx * .0019));
      }
      last = { x: sx, y: sy };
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
      showTip(hover, sx, sy);
    }
  });

  function endPointer() {
    if (dragging >= 0) { nodes[dragging].pinned = false; dragging = -1; }
    orbiting = panning = false;
    canvas.classList.remove("dragging");
    if (Math.abs(spin) > .002) { liteUntil = performance.now() + 200; schedule(); }
    if (liteTimer) clearTimeout(liteTimer);
    liteTimer = setTimeout(function () { liteTimer = 0; schedule(); }, 300);
  }
  canvas.addEventListener("pointerup", function (e) {
    var rect = rectCache || (rectCache = canvas.getBoundingClientRect());
    var sx = e.clientX - rect.left, sy = e.clientY - rect.top;
    var moved = downAt && (Math.abs(sx - downAt.x) >= 3 || Math.abs(sy - downAt.y) >= 3);
    if (!moved) {
      var hit = pick(sx, sy);
      if (hit >= 0) { selected = selected === hit ? -1 : hit; showTip(hit, sx, sy); }
      else if (selected >= 0) { selected = -1; showTip(-1, 0, 0); }
      draw(performance.now());
    }
    endPointer();
  });
  canvas.addEventListener("pointercancel", endPointer);
  canvas.addEventListener("pointerleave", function () {
    hover = -1; showTip(-1, 0, 0);
    draw(performance.now());
    if (autoRotate && !paused) schedule();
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
    else if (e.key === "Escape") { selected = -1; hover = -1; focusType = ""; syncChips(); showTip(-1, 0, 0); }
    else return;
    e.preventDefault();
    draw(performance.now());
  });
  window.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && (selected >= 0 || focusType)) {
      selected = -1; focusType = ""; syncChips(); showTip(-1, 0, 0); draw(performance.now());
    }
  });

  fitBtn.addEventListener("click", function () {
    cam.yaw = HOME.yaw; cam.pitch = HOME.pitch;
    fit(); draw(performance.now());
  });
  function syncSpin() {
    spinBtn.textContent = autoRotate ? "STOP / 停止旋转" : "SPIN / 自动旋转";
    spinBtn.setAttribute("aria-pressed", autoRotate ? "true" : "false");
  }
  syncSpin();
  spinBtn.addEventListener("click", function () {
    autoRotate = !autoRotate;
    syncSpin();
    if (autoRotate) { lastTick = performance.now(); schedule(); }
  });
  window.addEventListener("resize", resize);
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) { rafId && cancelAnimationFrame(rafId); rafId = 0; }
    else if (autoRotate) { lastTick = performance.now(); schedule(); }
  });

  resize();

  var tLayout = performance.now();
  for (var k = 0; k < 300 && nodes.length; k++) step(Math.max(.05, 1 - k / 300));
  if (!sparse) normalizeLayout();
  if (!sparse) spreadBeacons();
  perf.layout = performance.now() - tLayout;

  fit();
  born = performance.now();
  draw(born);
  if (!reduce) schedule();
  window.__nbPerf = perf;
  setTimeout(hideHint, 7200);
})();
</script>
</body>
</html>"""
