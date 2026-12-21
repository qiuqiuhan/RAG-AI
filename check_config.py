"""配置自检：把「为什么答不出来」的排查线索一次列全。

用法：
    .venv/Scripts/python.exe check_config.py          # 只查配置，秒出结果
    .venv/Scripts/python.exe check_config.py --load   # 顺带真正加载嵌入模型
"""

import sys

from src.config import (
    BASE_DIR,
    ENV_FILE,
    LLM_PROVIDER,
    LLM_API_KEY,
    LLM_BASE_URL,
    LLM_MODEL,
    EMBEDDING_MODEL,
    CHUNK_SIZE,
    CHUNK_OVERLAP,
    TOP_K,
    MIN_SIMILARITY,
    MAX_UPLOAD_MB,
    HYBRID_CANDIDATES,
    USE_RERANKER,
    RERANK_MODEL,
    MIN_RERANK_SCORE,
    KNOWLEDGE_DUP_THRESHOLD,
    KNOWLEDGE_OPS_MAX_DOCS,
    KNOWLEDGE_STALE_DAYS,
)

print("=" * 55)
print("MyRAG AI 配置诊断")
print("=" * 55)

print("项目根目录：", BASE_DIR)
print(".env 文件路径：", ENV_FILE)
print(".env 是否存在：", ENV_FILE.exists())

print("-" * 55)
print("服务商：", LLM_PROVIDER)
print("API Key 是否读取成功：", bool(LLM_API_KEY))
print("API Key 前缀：", (LLM_API_KEY[:6] + "…") if LLM_API_KEY else "（空）")
print("API Base URL：", LLM_BASE_URL)
print("生成模型：", LLM_MODEL)

print("-" * 55)
print("嵌入模型：", EMBEDDING_MODEL)
print("切片长度：", CHUNK_SIZE, "字，重叠：", CHUNK_OVERLAP)
print("召回：Top-", TOP_K, "，候选：", HYBRID_CANDIDATES)
print("相似度阈值：", MIN_SIMILARITY)
print("单文件上限：", MAX_UPLOAD_MB, "MB")

print("-" * 55)
if USE_RERANKER:
    print("重排模型：", RERANK_MODEL)
    print("重排阈值：", MIN_RERANK_SCORE)
    try:
        from src.retriever import reranker_status

        state, detail = reranker_status()
        label = {"ok": "已就绪", "missing": "未找到", "error": "加载失败"}.get(state, state)
        print("重排状态：", label, detail)
        if state not in ("ok", "ready"):
            print("         运行 scripts/download_reranker.py 准备模型")
    except Exception as exc:
        print("重排状态： 检测失败", type(exc).__name__, exc)
else:
    print("重排：已关闭（仅向量 + BM25 融合）")

print("-" * 55)
try:
    from src import kb

    active = kb.active_kb()
    print("知识库：", f"{active['name']}（{len(kb.list_knowledge_bases())} 个）")
    print("当前库文档：", kb.document_count())
except Exception as exc:
    print("读取知识库失败：", type(exc).__name__, exc)

try:
    from src import ocr

    print("OCR：", "可用" if ocr.available() else "未安装（图片/扫描件不可用）")
    state = ocr.status()
    print("  OCR 版面还原：", "开" if state["layout"] else "关（同一行会被拆成多行）")
except Exception as exc:
    print("OCR 检测失败：", type(exc).__name__, exc)

try:
    from src import vision
    from src.config import PDF_TABLE_ENABLED, PDF_FIGURE_OCR
    from src.chunker import STRATEGIES, current_strategy

    print("PDF 表格提取：", "开" if PDF_TABLE_ENABLED else "关")
    print("稀疏页整页 OCR：", "开" if PDF_FIGURE_OCR else "关")
    picked = current_strategy()
    print("切片策略：", f"{STRATEGIES.get(picked, picked)} [{picked}]")
    state = vision.status()
    print(
        "图片内容理解：",
        f"可用（{state['model']}）" if state["available"] else f"未启用 — {state['reason']}",
    )
    try:
        import openpyxl  # noqa: F401

        excel = "Excel .xlsx/.xlsm 可用"
    except ImportError:
        excel = "Excel 不可用（pip install openpyxl）"
    try:
        import xlrd  # noqa: F401

        excel += " · .xls 可用"
    except ImportError:
        excel += " · .xls 需 pip install xlrd"
    print("表格文件：CSV 可用 ·", excel)
except Exception as exc:
    print("文档处理检测失败：", type(exc).__name__, exc)

from src.config import ENABLE_QUERY_REWRITE

print("追问改写：", "LLM 改写" if ENABLE_QUERY_REWRITE else "仅规则拼接")

print("-" * 55)
try:
    from src.vector_store import index_fingerprint, count_chunks

    print("索引指纹：", index_fingerprint())
    print("已索引片段：", count_chunks())
except Exception as exc:  # 依赖缺失或 chroma 目录损坏
    print("读取向量库失败：", type(exc).__name__, exc)

print("-" * 55)
try:
    from src.skills import list_skills

    skills = list_skills(include_disabled=True)
    active_skills = [item for item in skills if item.enabled]
    print("技能：", f"{len(active_skills)}/{len(skills)} 个启用")
    for item in active_skills:
        print(f"  - {item.id}（{item.name}）")
except Exception as exc:
    print("技能读取失败：", type(exc).__name__, exc)

try:
    from src.agent import registry

    status = registry.status()
    print("插件：", f"{status['enabled']}/{status['total']} 个启用")
    disabled = [item["name"] for item in status["tools"] if not item["enabled"]]
    if disabled:
        print("  未启用：", "、".join(disabled))
except Exception as exc:
    print("插件读取失败：", type(exc).__name__, exc)

try:
    from src import auth

    stats = auth.stats()
    print("账号：", f"{stats['total']} 个（管理员 {stats['admin']} · 用户 {stats['user']} · 访客 {stats['guest']}）")
    if stats["total"] <= 1:
        print("  首次使用：初始密码在 data/auth/initial_admin.txt（AUTH_ENABLED=false 可关闭登录）")
except Exception as exc:
    print("账号读取失败：", type(exc).__name__, exc)

try:
    from src import api_keys, cache, jobs, models, ratelimit

    print("API Key：", api_keys.stats())
    print("缓存：", cache.stats())
    print("任务队列：", jobs.stats())
    print("限流：", ratelimit.stats())
    print("模型：", models.stats())
except Exception as exc:
    print("平台组件读取失败：", type(exc).__name__, exc)

print("-" * 55)
# 部署形态：业务数据放哪、缓存用谁、向量后端是谁、任务队列走哪
try:
    from src import db
    from src.config import REDIS_URL, VECTOR_BACKEND
    from src.vector_store import backend_info

    storage = db.info()
    print("业务数据：", storage["label"], storage["target"], "（可用）" if storage["ok"] else "（不可用）")
    print("Redis：", REDIS_URL or "未配置（缓存走 SQLite，队列走进程内）")
    print("向量后端：", VECTOR_BACKEND, backend_info().get("detail", ""))
except Exception as exc:
    print("存储后端读取失败：", type(exc).__name__, exc)

# 高级 RAG：当前架构 + 各能力的阈值，排障时先看这一行
try:
    from src import advanced_rag

    info = advanced_rag.describe()
    print(
        "检索架构：", f"{info['label']}（{info['mode']}）",
        f"· 父子窗口 {info['parent_window']}",
        f"· 分层候选 {info['hierarchical_docs']}",
        f"· 多轮上限 {info['agentic_steps']}",
        f"· 模型判定 {'开' if info['llm'] else '关'}",
    )
except Exception as exc:
    print("高级 RAG 读取失败：", type(exc).__name__, exc)

# 智能运营：阈值 + 索引是否健康（运营结论的前提）
try:
    from src import kb as _kb
    from src import knowledge_ops

    _kb_id = _kb.active_kb_id()
    state = knowledge_ops.index_state(_kb_id)
    print(
        "知识运营：",
        f"过期阈值 {KNOWLEDGE_STALE_DAYS} 天",
        f"· 重复阈值 {KNOWLEDGE_DUP_THRESHOLD:.0%}",
        f"· 分析上限 {KNOWLEDGE_OPS_MAX_DOCS} 份",
        f"· 索引 {'缺失（需重建）' if state['index_empty'] else '正常'}"
        f"（{state['chunks']} 片段 / 登记 {state['registry_chunks']}）",
    )
except Exception as exc:
    print("知识运营读取失败：", type(exc).__name__, exc)

try:
    from src.config import INTEGRATIONS_ENABLED
    from src.integrations import status as integ_status, summary as integ_summary
    from src.integrations.signatures import _backend as aes_backend

    _integ = integ_summary()
    print(
        "企业集成：",
        f"{_integ['configured']}/{_integ['total']} 项已配置",
        f"· 总开关 {'开' if INTEGRATIONS_ENABLED else '关'}",
        f"· AES 后端 {aes_backend() or '未安装（加密回调不可用）'}",
    )
    if _integ["configured"]:
        print("  已接入：", "、".join(_integ["names"]))
    _rows = integ_status()["items"]
    for _key in ("wecom", "dingtalk", "feishu", "email", "database", "rest", "internal", "mcp"):
        _row = _rows.get(_key) or {}
        print(f"  - {_row.get('name', _key):<10}", "就绪" if _row.get("configured") else "未配置")
except Exception as exc:
    print("企业集成读取失败：", type(exc).__name__, exc)

try:
    from src.config import DECISIONS_ENABLED, DECISIONS_MAX_TASKS
    from src import decisions

    _dec = decisions.status()
    print(
        "AI 决策：",
        f"{_dec['capabilities']} 项能力 · {_dec['roles']} 个角色",
        f"· 总开关 {'开' if DECISIONS_ENABLED else '关'}",
        f"· 规划上限 {DECISIONS_MAX_TASKS} 个任务",
        f"· 自动通过 ≤ {_dec['tickets']['auto_threshold']}",
        f"· 模型 {'可用' if _dec['llm'] else '不可用（走规则实现）'}",
    )
    print(
        "  运行记录：",
        f"{_dec['runs']} 次",
        f"· 审批工单 {_dec['tickets']['total']} 张（待审批 {_dec['tickets']['pending']}）",
    )
except Exception as exc:
    print("AI 决策读取失败：", type(exc).__name__, exc)

try:
    from src.config import ECOSYSTEM_ENABLED, ECOSYSTEM_ENFORCE_QUOTA
    from src import ecosystem

    _eco = ecosystem.status()
    print(
        "平台生态：",
        f"{_eco['capabilities']} 项能力 · 总开关 {'开' if ECOSYSTEM_ENABLED else '关'}",
        f"· 插件 {_eco['installed_plugins']} · 技能 {_eco['installed_skills']}",
        f"· 租户 {_eco['tenants']} · 应用 {_eco['apps']}",
    )
    print(
        "  订阅计费：",
        f"订阅 {_eco['subscriptions']} 份 · 账单 {_eco['invoices']} 张（未付 {_eco['unpaid']}）",
        f"· 强配额 {'开' if ECOSYSTEM_ENFORCE_QUOTA else '关（仅计量）'}",
    )
except Exception as exc:
    print("平台生态读取失败：", type(exc).__name__, exc)

try:
    from src.config import FRONTIER_ENABLED
    from src import frontier as _front

    _fr = _front.status()
    _media = _fr.get("media") or {}
    print(
        "前沿 RAG：",
        f"{_fr['capabilities']} 项能力 · 总开关 {'开' if FRONTIER_ENABLED else '关'}",
        f"· 图 {_fr['graph_hops']} 跳 · 检索 {_fr['agentic_rounds']} 轮",
        f"· 评估样本下限 {_fr['eval_min_samples']}",
    )
    print(
        "  多模态：",
        f"视觉 {'可用' if _media.get('image_vision') else '未配置'} · "
        f"OCR {'可用' if _media.get('image_ocr') else '未配置'} · "
        f"图表 {'可用' if _media.get('chart') else '未配置'} · "
        f"视频 {'可用' if _media.get('video_frames') else '未配置'} · "
        f"ASR {'可用' if _media.get('audio_asr') else '未配置'}",
    )
    print(
        "  运行记录：",
        f"{_fr['runs']['runs']} 次 · 评估批次 {_fr['eval_runs']} · 多智能体 {_fr['swarm_agents']} 个",
    )
except Exception as exc:
    print("前沿 RAG 读取失败：", type(exc).__name__, exc)

try:
    from src import telemetry

    stats = telemetry.stats(24)
    print(
        "24 小时模型调用：",
        f"{stats['calls']} 次 · {stats['tokens']['total']} token · "
        f"约 ¥{stats['cost']:.4f} · 平均 {stats['latency_ms']['avg']}ms",
    )
except Exception as exc:
    print("调用统计读取失败：", type(exc).__name__, exc)

try:
    from src import evalkit

    items = evalkit.datasets()
    runs = evalkit.list_runs(1)
    print("评估数据集：", f"{len(items)} 个" + (f"（{items[0]['name']}）" if items else "（暂无，运行 python eval.py init）"))
    if runs:
        print("最近评估：", runs[0]["id"], "综合分", (runs[0].get("summary") or {}).get("overall_score"))
except Exception as exc:
    print("评估信息读取失败：", type(exc).__name__, exc)

try:
    from src import backup, resilience

    cb = resilience.status()
    print("模型熔断：", "开" if cb["enabled"] else "关", f"（失败阈值 {cb['threshold']}，冷却 {cb['recovery_s']}s）")
    bk = backup.stats()
    print("备份：", f"{bk['count']} 份 / {bk['total_mb']} MB", f"→ {bk['dir']}")
except Exception as exc:
    print("生产化信息读取失败：", type(exc).__name__, exc)

if "--load" in sys.argv:
    print("-" * 55)
    print("正在加载嵌入模型…")
    try:
        from src.vector_store import get_embedding_model

        model = get_embedding_model()
        # LangChain HuggingFaceEmbeddings 没有维度查询方法，直接编码一条取长度
        print("加载成功，维度：", len(model.embed_query("维度检测")))
    except Exception as exc:
        print("加载失败：", exc)

print("=" * 55)

if not ENV_FILE.exists():
    print("诊断结果：找不到 .env 文件，请先复制 .env.example")
elif not LLM_API_KEY:
    print("诊断结果：找到了 .env，但没有读取到 LLM_API_KEY")
else:
    print("诊断结果：配置读取正常（真实调用请运行 test_deepseek.py）")
