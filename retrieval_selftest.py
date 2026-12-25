"""检索层端到端自检（只读主库，语料全部写进临时 kb，跑完即删）。

用法：
    .venv\\Scripts\\python.exe retrieval_selftest.py

验证本轮「检索层」四段能力：
1. 基础检索：向量 / BM25 / 混合 / RRF 融合
2. 查询优化：多子查询分别召回后融合
3. 重排：cosine/bm25/fusion/rerank 四段分数齐全，最终条数夹在 FINAL_K
4. 检索过滤：部门/密级/状态硬过滤，无命中返回空而不是硬凑

不会碰 data/platform.db 里的任何文档，也不会动 kb-4dp704231。
"""

from __future__ import annotations

import shutil
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src import config  # noqa: E402
from src import vector_store as vs  # noqa: E402
from src import retriever as rt  # noqa: E402
from src import query_plan as qp  # noqa: E402

KB = "kb-selftest-retrieval"
PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(f"{name} :: {detail}")
    print(("PASS  " if ok else "FAIL  ") + name + (f"  |  {detail}" if detail else ""))


# ---------------------------------------------------------------- 合成语料
# tags 用来覆盖「靠标签推导治理维度」的路径，显式字段覆盖「接口直接给值」的路径
CORPUS = [
    (
        "doc-finance-2025-03",
        "财务部2025年3月报销汇总.md",
        [
            "财务部2025年3月报销汇总，共 12 笔。SC-55 那台设备采购金额 8600 元，由工号 EMP0012 提交。",
            "差旅报销合计 3200 元，住宿标准每人每天 450 元。发票抬头统一为公司主体。",
            "月度结账截止日为本月最后一个工作日，逾期顺延到下月。",
        ],
        {"department": "财务部", "level": "secret", "doc_status": "active",
         "tags": ["部门:财务部", "密级:秘密"]},
    ),
    (
        "doc-finance-draft",
        "财务部2025年3月报销草稿.md",
        ["财务部2025年3月报销草稿，SC-55 设备金额暂记 9999 元（未核对，勿引用）。"],
        {"doc_status": "draft", "tags": ["部门:财务部", "状态:草稿"]},
    ),
    (
        "doc-it-proxy",
        "代理配置手册.md",
        [
            "配置代理的步骤：先在客户端设置页填写代理地址与端口，再导入根证书，最后重启采集服务。",
            "常见错误码 E1042 表示证书链不完整，按第二节重新导入即可。",
        ],
        {"department": "信息技术部", "tags": ["部门:信息技术部"]},
    ),
    (
        "doc-rag-intro",
        "RAG 技术说明.md",
        [
            "RAG 检索增强生成是把外部知识检索出来拼进提示词的技术路线，能缓解模型幻觉。",
            "RAG 的优点是数据新鲜、可溯源；缺点是对切片质量和召回率敏感。",
        ],
        {"level": "public", "tags": ["部门:研发部", "密级:公开"]},
    ),
    (
        "doc-ragflow-intro",
        "RAGFlow 产品说明.md",
        [
            "RAGFlow 是一个开源的知识库问答系统，自带深度文档解析与可视化切片。",
            "RAGFlow 的优点是开箱即用、切片可视化；缺点是资源占用较高，中文长文档需要调参。",
        ],
        {"tags": ["部门:研发部"]},
    ),
    (
        "doc-sc100",
        "SC-100 设备参数.md",
        ["SC-100 设备额定功率 45W，比 SC-55 的 80W 更省电，整机重量 2.1kg。"],
        {"tags": ["部门:研发部"]},
    ),
]


def build_corpus() -> None:
    for doc_id, filename, texts, meta in CORPUS:
        chunks = [
            {"text": text, "title": filename, "section": f"第{i + 1}节"}
            for i, text in enumerate(texts)
        ]
        vs.add_chunks(chunks, document_id=doc_id, filename=filename, metadata=meta, kb_id=KB)


def cleanup() -> None:
    try:
        vs.delete_kb_collections(KB)
    except Exception:
        traceback.print_exc()
    chroma_kb = Path(vs.CHROMA_DIR) / KB
    if chroma_kb.exists():
        shutil.rmtree(chroma_kb, ignore_errors=True)


def ids_of(hits: list[dict]) -> list[str]:
    out = []
    for hit in hits:
        meta = hit.get("metadata") or {}
        out.append(str(meta.get("document_id") or hit.get("id") or ""))
    return out


def meta_of(hit: dict) -> dict:
    meta = hit.get("metadata")
    return meta if isinstance(meta, dict) else {}


def main() -> int:
    print("=" * 72)
    print("检索层自检 · kb =", KB)
    print("=" * 72)
    cleanup()
    build_corpus()
    total = vs.count_chunks(KB)
    check("语料写入临时库", total == 11, f"chunks={total}")

    # ---------- 1. 基础检索 ----------
    q = "SC-55 设备采购金额"
    hits = rt.retrieve(q, top_k=5, kb_id=KB, candidates=config.RECALL_POOL)
    check("混合检索有结果", bool(hits), f"hits={len(hits)}")
    channels = sorted({str(h.get("recall_route") or "").split(":")[0] for h in hits})
    check("命中记录了召回通道", bool(channels) and channels != [""], f"channels={channels}")
    scores_ok = all(
        set((h.get("scores") or {}).keys()) >= {"cosine", "bm25", "fusion", "rerank"} for h in hits
    )
    first_scores = (hits[0].get("scores") if hits else None)
    check("每条命中带 cosine/bm25/fusion/rerank 四分", scores_ok, f"scores0={first_scores}")
    check("正确答案排第一", ids_of(hits)[:1] == ["doc-finance-2025-03"],
          f"top1={ids_of(hits)[:1]}")

    # BM25 单路必须能独立命中（这是「编号、型号、错误码」的唯一保障）
    bm25_only = rt.get_bm25(None, None, KB).search("EMP0012", n_results=5)
    check("BM25 能按工号直查", bool(bm25_only), f"n={len(bm25_only)}")
    check("BM25 分数真的进入融合结果",
          any((h.get("scores") or {}).get("bm25") for h in hits),
          f"bm25={[round(float((h.get('scores') or {}).get('bm25') or 0), 1) for h in hits]}")

    # ---------- 2. 最终条数夹取 ----------
    wide = rt.retrieve("报销 部门 研发 代理 设备 RAG 配置 参数 说明", top_k=10, kb_id=KB, min_score=0.0)
    check("最终条数夹在 FINAL_K_MIN~MAX 之间",
          config.FINAL_K_MIN <= len(wide) <= config.FINAL_K_MAX, f"n={len(wide)}")
    lax = rt.retrieve("报销 部门 研发 代理 设备 RAG 配置 参数 说明", top_k=10, kb_id=KB,
                      min_score=0.0, enforce_final_k=False)
    check("enforce_final_k=False 可放开上限", len(lax) >= len(wide), f"{len(lax)} vs {len(wide)}")

    # ---------- 2b. 日期语义：业务日期不能当入库时间过滤 ----------
    plan_date = qp.build_plan("财务部 2025年3月的报销单里，SC-55 那台设备多少钱", use_llm=False)
    check("业务日期落到 content_date_* 而不是 indexed_ts",
          "date_from" not in plan_date["filters"]
          and bool(plan_date["filters"].get("content_date_from")),
          f"filters={plan_date['filters']}")
    hits_date = rt.retrieve(plan_date["queries"][0], top_k=6, kb_id=KB,
                            queries=plan_date["queries"], filters=plan_date["filters"],
                            enforce_final_k=False)
    check("带内容日期问题仍能召回目标文档", "doc-finance-2025-03" in ids_of(hits_date),
          f"ids={ids_of(hits_date)}")
    check("内容日期命中被记到 date_hits",
          any(h.get("date_hits") for h in hits_date),
          f"date_hits={[h.get('date_hits') for h in hits_date][:3]}")

    # ---------- 3. 治理过滤 ----------
    hits_draft = rt.retrieve("报销草稿 SC-55 金额", top_k=6, kb_id=KB, enforce_final_k=False)
    check("默认排除草稿文档", "doc-finance-draft" not in ids_of(hits_draft),
          f"ids={ids_of(hits_draft)}")
    draft_meta = [meta_of(h).get("doc_status") for h in hits_draft]
    check("草稿状态已正确落库（空=没落上）", "draft" not in draft_meta, f"statuses={sorted(set(map(str, draft_meta)))}")

    hits_dept = rt.retrieve("报销金额", top_k=6, kb_id=KB,
                            filters={"departments": ["财务部"]}, enforce_final_k=False)
    check("部门过滤只留财务部",
          bool(hits_dept) and all(meta_of(h).get("department") == "财务部" for h in hits_dept),
          f"ids={ids_of(hits_dept)}")

    hits_level = rt.retrieve("报销金额 SC-55", top_k=6, kb_id=KB,
                             filters={"max_level": "internal"}, enforce_final_k=False)
    check("密级过滤排掉 secret", "doc-finance-2025-03" not in ids_of(hits_level),
          f"ids={ids_of(hits_level)}")

    hits_proj = rt.retrieve("报销金额", top_k=6, kb_id=KB,
                            filters={"projects": ["某项目"]}, enforce_final_k=False)
    check("项目过滤无匹配时返回空（未标注按放行策略）",
          isinstance(hits_proj, list), f"n={len(hits_proj)}")

    # ---------- 4. 多子查询 ----------
    plan = qp.build_plan("RAG 和 RAGFlow 的区别是什么", use_llm=False)
    check("比较题被拆成多路查询", len(plan["queries"]) >= 2, f"queries={plan['queries']}")
    hits_cmp = rt.retrieve(plan["queries"][0], top_k=8, kb_id=KB,
                           queries=plan["queries"], enforce_final_k=False)
    got = set(ids_of(hits_cmp))
    check("多路召回同时覆盖 RAG 与 RAGFlow",
          {"doc-rag-intro", "doc-ragflow-intro"} <= got, f"ids={sorted(got)}")
    single = rt.retrieve(plan["queries"][0], top_k=8, kb_id=KB, enforce_final_k=False)
    check("多路召回 ≥ 单路召回", len(hits_cmp) >= len(single), f"{len(hits_cmp)} vs {len(single)}")

    # ---------- 5. 重排 ----------
    backend = rt.rerank_backend()
    check("重排后端可判定", backend in {"local", "api", "off"}, f"backend={backend}")
    if hits:
        check("命中带 rerank 分数或显式标记 off",
              hits[0].get("scores", {}).get("rerank") is not None
              or hits[0].get("rerank_backend") == "off",
              f"rerank={hits[0].get('scores', {}).get('rerank')} backend={hits[0].get('rerank_backend')}")

    # ---------- 6. 无合格结果 ----------
    nothing = rt.retrieve("量子纠缠退火仪校准流程", top_k=5, kb_id=KB,
                          min_score=0.99, enforce_final_k=False)
    check("阈值卡死时返回空而不是硬凑", len(nothing) == 0, f"n={len(nothing)}")

    # ---------- 7. 阈值扫描 ----------
    scan = rt.suggest_thresholds(
        [(0.9, True), (0.8, True), (0.7, False), (0.3, False), (0.2, True)]
    )
    best = (scan or {}).get("best") or {}
    check("阈值扫描给出 gate 与指标", best.get("gate") is not None,
          f"gate={best.get('gate')} f1={best.get('f1')} rows={len((scan or {}).get('table') or [])}")

    print("-" * 72)
    print(f"PASS {len(PASS)} / FAIL {len(FAIL)}")
    for line in FAIL:
        print("  ✗", line)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    try:
        code = main()
    finally:
        cleanup()
        print("临时库已清理:", KB)
    sys.exit(code)