
from pathlib import Path
import os
from dotenv import load_dotenv

# 获取项目根目录
BASE_DIR = Path(__file__).resolve().parent.parent

# 明确加载项目根目录的 .env
ENV_FILE = BASE_DIR / ".env"

# override=False：容器/命令行里显式设置的环境变量优先级高于 .env
load_dotenv(
    dotenv_path=ENV_FILE,
    override=False
)

# =========================
# HuggingFace 下载源
# =========================
# 必须在 sentence-transformers 之前写入环境变量才会生效，
# 所以统一由 config 负责，其他模块先 import 本文件。
_HF_ENDPOINT = os.getenv("HF_ENDPOINT", "").strip()
if _HF_ENDPOINT:
    os.environ["HF_ENDPOINT"] = _HF_ENDPOINT

# AI 模型配置
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "deepseek").strip()

LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()

LLM_BASE_URL = os.getenv(
    "LLM_BASE_URL",
    "https://api.deepseek.com"
).strip()

LLM_MODEL = os.getenv(
    "LLM_MODEL",
    "deepseek-flash"
).strip()

# Embedding 配置
# 中文知识库不建议用 all-MiniLM-L6-v2：窗口只有 256 token，中文会被静默截断。
# bge-small-zh-v1.5 窗口 512 token、512 维，中文语义区分度明显更好。
EMBEDDING_MODEL = os.getenv(
    "EMBEDDING_MODEL",
    "BAAI/bge-small-zh-v1.5"
).strip()

# RAG 配置
# 中文约 1 字符 ≈ 1 token，360 字留出安全余量，避免再次超出模型窗口。
CHUNK_SIZE = int(os.getenv("CHUNK_SIZE", "360"))
CHUNK_OVERLAP = int(os.getenv("CHUNK_OVERLAP", "60"))
# 切片硬上限：目标长度只是「尽量不超过」，遇到无法在边界切开的长段落
# （整页表格、超长条款）会溢出。max_size 是最终保险，超了必须再切。
# 0 表示按 chunk_size * 2 自动推导。
CHUNK_MAX_SIZE = int(os.getenv("CHUNK_MAX_SIZE", "0")) or CHUNK_SIZE * 2
TOP_K = int(os.getenv("TOP_K", "4"))

# 父子切片：子块负责被检索（短、聚焦），父块负责被返回（完整章节上下文）。
# 同一章节的子块数超过该值就拆成多个父块，避免父块长到把模型窗口撑爆。
PARENT_MIN_CHUNKS = int(os.getenv("PARENT_MIN_CHUNKS", "2"))
PARENT_MAX_CHUNKS = int(os.getenv("PARENT_MAX_CHUNKS", "6"))
PARENT_MAX_CHARS = int(os.getenv("PARENT_MAX_CHARS", "2400"))
# 回答时塞进提示词的父块文本上限（父块可能 2400 字，只取前段 + 末尾）
PARENT_CONTEXT_CHARS = int(os.getenv("PARENT_CONTEXT_CHARS", "1200"))

# 语义切片：相邻句子向量相似度低于该值即为话题切换点
SEMANTIC_BREAK = float(os.getenv("SEMANTIC_BREAK", "0.62"))
# 语义切片一次最多编码多少句（防止超长文档把模型打满）
SEMANTIC_MAX_SENTENCES = int(os.getenv("SEMANTIC_MAX_SENTENCES", "400"))

# 按文档类型分档的切片参数：同一个 embedding 模型下，表格、代码、正文
# 的最佳块长差别很大 —— 表格切太碎会丢表头，代码切太碎会丢函数体。
_CHUNK_PROFILES_RAW = {
    "default":  (400, 60, 800, "heading"),
    "pdf":      (420, 70, 900, "heading"),
    "word":     (400, 70, 850, "heading"),
    "markdown": (400, 70, 850, "heading"),
    "text":     (360, 60, 760, "paragraph"),
    "email":    (360, 60, 760, "heading"),
    "sheet":    (600, 0, 1200, "table"),
    "ppt":      (350, 50, 700, "heading"),
    "image":    (300, 0, 600, "paragraph"),
    "code":     (500, 40, 1000, "code"),
}
# 每一档都可用环境变量覆盖，例如 CHUNK_SIZE_CODE=800
CHUNK_PROFILES = {
    _key: {
        "size": int(os.getenv(f"CHUNK_SIZE_{_key.upper()}", _size)),
        "overlap": int(os.getenv(f"CHUNK_OVERLAP_{_key.upper()}", _overlap)),
        "max_size": int(os.getenv(f"CHUNK_MAX_{_key.upper()}", _max)),
        "strategy": os.getenv(f"CHUNK_STRATEGY_{_key.upper()}", _strategy).strip().lower(),
    }
    for _key, (_size, _overlap, _max, _strategy) in _CHUNK_PROFILES_RAW.items()
}
del _CHUNK_PROFILES_RAW

# 代码文件后缀：解析时按函数/类切分并保留文件路径、行号
CODE_SUFFIXES = {
    ".py": "python", ".pyi": "python",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript",
    ".vue": "vue", ".java": "java", ".kt": "kotlin", ".kts": "kotlin",
    ".go": "go", ".rs": "rust", ".rb": "ruby", ".php": "php",
    ".cs": "csharp", ".c": "c", ".h": "c", ".cc": "cpp", ".cpp": "cpp",
    ".hpp": "cpp", ".m": "objective-c", ".swift": "swift",
    ".scala": "scala", ".lua": "lua", ".dart": "dart",
    ".sql": "sql", ".sh": "shell", ".bash": "shell", ".ps1": "powershell",
    ".yml": "yaml", ".yaml": "yaml", ".toml": "toml", ".ini": "ini",
    ".xml": "xml", ".html": "html", ".css": "css", ".scss": "scss",
}

# 相似度下限：低于该值的片段视为不相关，宁可拒答也不让模型在无关资料上硬编。
MIN_SIMILARITY = float(os.getenv("MIN_SIMILARITY", "0.30"))

# 检索管线版本：进了问答缓存键。检索逻辑（召回/融合/重排/过滤）一改就要 bump，
# 否则用户拿到的还是「改造前那套逻辑」算出来的旧答案，肉眼看不出改了没生效。
RETRIEVAL_CACHE_VERSION = os.getenv("RETRIEVAL_CACHE_VERSION", "2").strip()

# 混合检索：向量召回 + BM25 关键词召回，各自取前 N 条再做融合
HYBRID_CANDIDATES = int(os.getenv("HYBRID_CANDIDATES", "12"))

# 重排：用 CrossEncoder 对融合后的候选重新打分，专治型号 / 编号 / 专有名词
USE_RERANKER = os.getenv("USE_RERANKER", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
RERANK_MODEL = os.getenv("RERANK_MODEL", "BAAI/bge-reranker-base").strip()

# 重排后的分数下限（0~1 概率）。注意：这个值高度依赖文档质量，
# 换文档务必用 scripts/eval_retrieval.py 重新校准。
MIN_RERANK_SCORE = float(os.getenv("MIN_RERANK_SCORE", "0.15"))

# ---------------------------- 检索层（召回 → 融合 → 重排） ----------------------
# 粗召回池：两路各自取多少条候选进融合。20~50 是实践中召回率与延迟的平衡带，
# 太小会在融合前就漏掉正确答案，太大则重排耗时线性上升。
RECALL_POOL = int(os.getenv("RECALL_POOL", "30"))

# 最终交给模型回答的片段数下限/上限。太少了答不全，太多了 prompt 变脏、
# 模型注意力被稀释，所以强制收敛在 3~8 之间（调用方传的 top_k 也会被夹住）。
FINAL_K_MIN = int(os.getenv("FINAL_K_MIN", "3"))
FINAL_K_MAX = int(os.getenv("FINAL_K_MAX", "8"))

# RRF 的平滑常数：越大越弱化「头部名次」的优势，60 是原论文的取值
RRF_K = int(os.getenv("RRF_K", "60"))

# 重排后端：auto=有本地模型用本地、配了 API 用 API、两者都没有就跳过
# local=只用本地 CrossEncoder；api=只用远程 rerank 接口；off=不做重排
RERANK_BACKEND = os.getenv("RERANK_BACKEND", "auto").strip().lower()
# 远程 rerank（OpenAI 兼容的 /rerank 协议，如 bge-reranker 的 HTTP 服务、
# 各家的 rerank API）。三项齐全且 RERANK_BACKEND 允许时才会被调用。
RERANK_API_URL = os.getenv("RERANK_API_URL", "").strip()
RERANK_API_KEY = os.getenv("RERANK_API_KEY", "").strip()
RERANK_API_MODEL = os.getenv("RERANK_API_MODEL", "bge-reranker-v2-m3").strip()
# 远程重排的超时（秒）与单次最多送多少条：接口按条计费，别把整个候选池扔上去
RERANK_API_TIMEOUT = float(os.getenv("RERANK_API_TIMEOUT", "6"))
RERANK_API_BATCH = int(os.getenv("RERANK_API_BATCH", "30"))

# 片段级过滤：检索时按文档状态 / 密级 / 部门 / 项目收窄范围。
# 没有这些元数据的旧片段怎么处理：allow=照常参与（默认，避免老数据被一刀切掉）、
# deny=直接排除（密级要求严格的场景用这个）
UNLABELED_POLICY = os.getenv("UNLABELED_POLICY", "allow").strip().lower()
# 密级从低到高。用户的可见密级由 RBAC 决定，检索时只召回 <= 该级别的片段
LEVEL_ORDER = ("public", "internal", "secret", "confidential")

# 用户角色 → 可访问的最高密级。
# 问句里写「密级:机密」只能在这个上限内**收窄**，不能放宽；上限本身由登录角色决定。
# 管理端可用 settings 的 clearance_by_role 覆盖（见 src/policy.py）。
CLEARANCE_BY_ROLE = {
    "admin": os.getenv("CLEARANCE_ADMIN", "confidential").strip().lower(),
    "user": os.getenv("CLEARANCE_USER", "internal").strip().lower(),
    "guest": os.getenv("CLEARANCE_GUEST", "public").strip().lower(),
}

# 涉密外发闸门：高于这个密级的片段一律不许发给**外部**模型（内网本地模型不受限）。
# 关掉只影响这道拦，不影响检索侧的密级过滤。
EGRESS_GUARD_ENABLED = os.getenv("EGRESS_GUARD_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
EGRESS_MAX_LEVEL = os.getenv("EGRESS_MAX_LEVEL", "internal").strip().lower()

# 个人信息出站脱敏：只在「发给外部模型」前把手机号/身份证/银行卡/邮箱打码，
# 库内原文与界面展示都不动（否则检索和核对都会被毁掉）。
PII_MASK_ENABLED = os.getenv("PII_MASK_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}

# Prompt 注入检测：命中高危特征的资料片段默认直接剔除；
# 高危问句默认只记录不拒答，密级要求严格的场景可把 INJECTION_BLOCK_QUESTION 打开。
INJECTION_GUARD_ENABLED = os.getenv("INJECTION_GUARD_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
INJECTION_DROP_HIGH = os.getenv("INJECTION_DROP_HIGH", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
INJECTION_BLOCK_QUESTION = os.getenv("INJECTION_BLOCK_QUESTION", "false").strip().lower() in {
    "1", "true", "yes", "on",
}
# 检索默认排除的文档状态（草稿、已失效、已撤回都不该被当成依据）
EXCLUDED_DOC_STATUS = tuple(
    x.strip()
    for x in os.getenv("EXCLUDED_DOC_STATUS", "draft,archived,revoked,deleted").split(",")
    if x.strip()
)

# 查询理解：是否允许用一次小模型调用产出「改写 + 子问题 + 过滤条件」
# 关掉只走规则（零 token、零延迟），打开在口语化/多意图问题上更准
ENABLE_QUERY_PLAN = os.getenv("ENABLE_QUERY_PLAN", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
QUERY_PLAN_MAX_SUBQUERIES = int(os.getenv("QUERY_PLAN_MAX_SUBQUERIES", "4"))
# 术语/缩写表：用户可维护的 JSON（{"rag":"检索增强生成", "sc-55":"SC-55"} 之类），
# 文件不存在就用内置表。改完不用重启，按 mtime 自动重载
TERM_ALIASES_PATH = os.getenv("TERM_ALIASES_PATH", "data/term_aliases.json").strip()

# bge 中文模型建议在「查询侧」加指令前缀，检索精度会更好；留空则按模型名自动判断
QUERY_INSTRUCTION = os.getenv("QUERY_INSTRUCTION", "").strip()

# =========================
# 高级 RAG（src/advanced_rag.py）
# =========================
# 默认模式：auto = 先判断问题类型，再决定走哪条检索链。
# 可选 basic / graph / agentic / self_rag / crag / adaptive /
# multimodal / parent_child / hierarchical，界面「检索与索引设置」里可临时切换。
ADVANCED_RAG_MODE = os.getenv("ADVANCED_RAG_MODE", "auto").strip().lower()
# 分类、查询改写这类判断默认走规则（零 token、可复现）；打开后改用模型判断，
# 好处是口语化问题分得更准，代价是每次提问多一次小调用。
ADVANCED_RAG_LLM = os.getenv("ADVANCED_RAG_LLM", "false").strip().lower() in {
    "1", "true", "yes", "on",
}
# 父子检索：命中片段后向前后各扩多少个片段作为父上下文
PARENT_WINDOW = int(os.getenv("PARENT_WINDOW", "1"))
# 单个父窗口的上限（字符），防止一次命中把整章塞进 prompt
PARENT_MAX_CHARS = int(os.getenv("PARENT_MAX_CHARS", "1100"))
# 一次回答里所有父窗口的总预算：扩窗能让上下文长 2~3 倍，
# 不设总闸时 top_k 调大就会把 prompt 撑爆（token 成本与「中间遗忘」都会上来）
PARENT_TOTAL_BUDGET = int(os.getenv("PARENT_TOTAL_BUDGET", "3600"))
# 分层检索：第一层先粗排选出几份文档，第二层只在选中文档里召回
HIERARCHICAL_DOCS = int(os.getenv("HIERARCHICAL_DOCS", "4"))
# Corrective RAG：判定「模糊」后最多重检几次
CRAG_MAX_RETRY = int(os.getenv("CRAG_MAX_RETRY", "1"))
# Agentic RAG：最多几轮「检索 → 评估 → 再检索」
AGENTIC_MAX_STEPS = int(os.getenv("AGENTIC_MAX_STEPS", "3"))
# Self-RAG：生成后的自我核验（纯启发式，零 token），低分只提示不拦截
SELF_RAG_CHECK = os.getenv("SELF_RAG_CHECK", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
# 多模态：命中正文时，把同页图/表的理解结果一起带进上下文
MULTIMODAL_FUSION = os.getenv("MULTIMODAL_FUSION", "true").strip().lower() in {
    "1", "true", "yes", "on",
}

# 送入模型的历史对话轮数（1 轮 = 1 问 + 1 答）
HISTORY_TURNS = int(os.getenv("HISTORY_TURNS", "3"))

# 追问改写：把「那入职不到一年呢」交给模型改写成独立问句后再检索。
# 关闭后仍保留规则式拼上一问的兜底，只是不再多花一次模型调用。
ENABLE_QUERY_REWRITE = os.getenv("ENABLE_QUERY_REWRITE", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
QUERY_REWRITE_MAX_CHARS = int(os.getenv("QUERY_REWRITE_MAX_CHARS", "120"))

# 多模态：图片与扫描版 PDF 走本地 OCR，把文字送进同一套索引
OCR_ENABLED = os.getenv("OCR_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
OCR_DPI = int(os.getenv("OCR_DPI", "200"))
OCR_MIN_SCORE = float(os.getenv("OCR_MIN_SCORE", "0.50"))
# 每块 OCR 的平均置信度会写进片段元数据（ocr_score）。低于此值的块在导入摘要里
# 计为「待复核」，检索引用也会带上该分数，方便定位识别质量差的扫描件。
OCR_LOW_SCORE = float(os.getenv("OCR_LOW_SCORE", "0.75"))
# OCR 结果按坐标还原版面：同一行的碎片拼回一句，列对齐的多行还原成表格。
OCR_LAYOUT = os.getenv("OCR_LAYOUT", "true").strip().lower() in {
    "1", "true", "yes", "on",
}

# PDF 表格：用 pymupdf 的表格识别把表格还原成 Markdown，而不是压成一串文字
PDF_TABLE_ENABLED = os.getenv("PDF_TABLE_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
# PDF 有文字层时，页面里的插图仍然可能有信息（架构图、截图）：开启后额外 OCR 图片区域。
# 代价是导入变慢，默认只在文字层很稀疏的页面才做。
PDF_FIGURE_OCR = os.getenv("PDF_FIGURE_OCR", "true").strip().lower() in {
    "1", "true", "yes", "on",
}

# 图片内容理解：走 OpenAI 兼容的多模态接口（qwen-vl / gpt-4o / glm-4v / 本地 vllm 都行）。
# 默认关闭 —— 没配置视觉模型时不应影响导入；配置后图片除了 OCR 文字，还会多一段内容描述。
VISION_ENABLED = os.getenv("VISION_ENABLED", "false").strip().lower() in {
    "1", "true", "yes", "on",
}
VISION_MODEL = os.getenv("VISION_MODEL", "").strip()
VISION_BASE_URL = os.getenv("VISION_BASE_URL", "").strip() or LLM_BASE_URL
VISION_API_KEY = os.getenv("VISION_API_KEY", "").strip() or LLM_API_KEY
VISION_TIMEOUT = float(os.getenv("VISION_TIMEOUT", "40"))
# 单份文档最多描述几张图：图片理解要花 token，大文档一律限量
VISION_MAX_IMAGES = int(os.getenv("VISION_MAX_IMAGES", "8"))

# 语音识别：统一在配置层声明，业务代码不再直接读 os.getenv。
# FRONTIER_ASR_MODEL 是历史变量名，保留为回退，避免已有部署失效。
ASR_MODEL = os.getenv("ASR_MODEL", os.getenv("FRONTIER_ASR_MODEL", "")).strip()
ASR_BACKEND = os.getenv("ASR_BACKEND", "auto").strip().lower()  # auto / faster_whisper / whisper
ASR_LANGUAGE = os.getenv("ASR_LANGUAGE", "").strip()  # 留空自动检测

# 切片策略：paragraph（段落优先）/ heading（按标题层级）/ sentence（按句子）/
# fixed（固定窗口）/ table（表格独立成块）。可在界面「检索与索引」里切换，
# 切换会改变索引指纹，需要重建索引。
CHUNK_STRATEGY = os.getenv("CHUNK_STRATEGY", "paragraph").strip().lower()

# 单个文件大小上限（MB）
MAX_UPLOAD_MB = float(os.getenv("MAX_UPLOAD_MB", "20"))

# 旧版二进制 Office（.doc/.ppt）：装了 LibreOffice 就先用它转成 docx/pptx 再解析
# （保真度最高）；留空则自动探测 soffice，找不到就退回内置纯 Python 提取。
SOFFICE_PATH = os.getenv("SOFFICE_PATH", "").strip()

# =========================
# 知识管理：版本 / 摘要 / 图谱
# =========================
# 导入后自动生成摘要：默认开（失败只记日志，不影响导入本身）。
AUTO_SUMMARY_ENABLED = os.getenv("AUTO_SUMMARY_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
# 兼容旧配置：图谱不再随上传自动抽取。图谱只在你主动「本地构建」或「导入 JSON」时更新，
# 避免用户以为上传文档就等于授权处理/外发内容。
AUTO_GRAPH_ENABLED = os.getenv("AUTO_GRAPH_ENABLED", "false").strip().lower() in {
    "1", "true", "yes", "on",
}
# 模型抽取会把文档内容发送到外部模型服务；即使这里打开，调用方仍必须显式传入 allow_remote。
GRAPH_REMOTE_EXTRACTION_ALLOWED = os.getenv(
    "GRAPH_REMOTE_EXTRACTION_ALLOWED", "false"
).strip().lower() in {"1", "true", "yes", "on"}
# 摘要 / 图谱单次任务最多处理多少文档，防止一次导入把 token 打爆
SUMMARY_MAX_CHUNKS = int(os.getenv("SUMMARY_MAX_CHUNKS", "30"))
GRAPH_MAX_DOCS = int(os.getenv("GRAPH_MAX_DOCS", "50"))
# 每个逻辑文档保留多少个历史版本（0 = 不限制）
VERSION_KEEP = int(os.getenv("VERSION_KEEP", "20"))

# =========================
# 智能知识运营（src/knowledge_ops.py）
# =========================
# 过期判定：导入超过这个天数就进入「建议复核」清单。只是提示，不会自动下线
# —— 知识库里的老文档很多仍然有效，机器只负责把可疑的挑出来。
KNOWLEDGE_STALE_DAYS = int(os.getenv("KNOWLEDGE_STALE_DAYS", "180"))
# 文档级重复：正文 3-gram 集合的 Jaccard 相似度阈值
KNOWLEDGE_DUP_THRESHOLD = float(os.getenv("KNOWLEDGE_DUP_THRESHOLD", "0.85"))
# 片段级重复：归一化文本的 3-gram 相似度阈值（要求更严，避免把同义句报成重复）
KNOWLEDGE_DUP_CHUNK_THRESHOLD = float(os.getenv(
    "KNOWLEDGE_DUP_CHUNK_THRESHOLD", "0.92"
))
# 单次分析最多扫描多少份文档：重复检测是两两比较，文档一多就会慢成分钟级
KNOWLEDGE_OPS_MAX_DOCS = int(os.getenv("KNOWLEDGE_OPS_MAX_DOCS", "60"))
# 自动更新：inbox 目录里的新文件默认不自动同步，需在界面上确认一次
# （避免有人误丢一个文件就悄悄改动线上知识）
KNOWLEDGE_AUTO_SYNC = os.getenv("KNOWLEDGE_AUTO_SYNC", "false").strip().lower() in {
    "1", "true", "yes", "on"
}

# 其他模块可以使用这个路径
# MYRAG_DATA_DIR 可把整个数据目录指到别处（测试隔离、多实例部署都用得上）
_DATA_ENV = os.getenv("MYRAG_DATA_DIR", "").strip()
DATA_DIR = Path(_DATA_ENV).resolve() if _DATA_ENV else BASE_DIR / "data"

# 多知识库：每个库有独立的上传目录、登记表与向量库目录
KB_DIR = DATA_DIR / "kb"
KB_REGISTRY = DATA_DIR / "knowledge_bases.json"
KB_STATE = DATA_DIR / "kb_state.json"
DEFAULT_KB_ID = "default"
DEFAULT_KB_NAME = "默认知识库"

# 旧版单库路径，仅用于一次性迁移到 data/kb/default
UPLOAD_DIR = DATA_DIR / "uploads"
CHROMA_DIR = DATA_DIR / "chroma"

# =========================
# Agent：技能中心 + 工具插件
# =========================
# 技能定义放在项目根的 skills/<id>/skill.json（只读内置），
# 用户在界面上改过的版本写到 data/agent/skills/<id>.json 覆盖内置，升级不会丢。
SKILLS_DIR = BASE_DIR / "skills"

AGENT_DIR = DATA_DIR / "agent"
AGENT_PERMISSIONS = AGENT_DIR / "permissions.json"
AGENT_AUDIT = AGENT_DIR / "audit.jsonl"
AGENT_SKILL_OVERRIDES = AGENT_DIR / "skills"
AGENT_MCP_CONFIG = AGENT_DIR / "mcp_servers.json"
AGENT_SANDBOX = AGENT_DIR / "sandbox"

# 工具产出的文件（Excel / Word / PDF）统一落在这里，界面给下载链接
EXPORT_DIR = DATA_DIR / "exports"

# 对话历史：按「用户 / 知识库」分目录，每个会话一个 JSON 文件
CHATS_DIR = DATA_DIR / "chats"

# 答案质量反馈：JSONL 追加写，与审计日志同一套模式
FEEDBACK_DIR = DATA_DIR / "feedback"
FEEDBACK_FILE = FEEDBACK_DIR / "feedback.jsonl"
FEEDBACK_MAX_BYTES = 2 * 1024 * 1024

# Agent 工作流：用户编排的技能 / 提示词步骤链
WORKFLOWS_DIR = AGENT_DIR / "workflows"

# Agent 模式开关：关闭后界面只保留原生 RAG 问答，不加载任何工具
AGENT_ENABLED = os.getenv("AGENT_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
# 单轮最多几轮「工具调用 → 模型再判断」，防止模型死循环烧 token
AGENT_MAX_STEPS = int(os.getenv("AGENT_MAX_STEPS", "4"))
# 单个工具的执行超时（秒）
AGENT_TOOL_TIMEOUT = float(os.getenv("AGENT_TOOL_TIMEOUT", "30"))
# 同一轮里的多个工具调用并行执行（只读工具更快；写操作仍需谨慎）
AGENT_PARALLEL_TOOLS = os.getenv("AGENT_PARALLEL_TOOLS", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
# 工具调用失败后的重试次数（只对只读/外网工具重试，避免重复写文件或发邮件）
AGENT_TOOL_RETRIES = int(os.getenv("AGENT_TOOL_RETRIES", "1"))

# =========================
# 长期记忆：跨会话记住用户的事实与偏好
# =========================
# 默认开启注入（把相关记忆放进提示词）；
# 抽取默认也开，但走异步任务，不阻塞对话；没有 JOBS 环境时退化为同步轻量抽取。
MEMORY_ENABLED = os.getenv("MEMORY_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
MEMORY_AUTO_EXTRACT = os.getenv("MEMORY_AUTO_EXTRACT", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
MEMORY_TOP_K = int(os.getenv("MEMORY_TOP_K", "5"))
# 抽取用的模型档案 id；留空表示跟随当前任务路由
MEMORY_MODEL_PROFILE = os.getenv("MEMORY_MODEL_PROFILE", "").strip()

# 网页搜索：按顺序尝试，全部未配置时退回 DuckDuckGo 免密接口
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "").strip()
SERPER_API_KEY = os.getenv("SERPER_API_KEY", "").strip()
WEB_SEARCH_TIMEOUT = float(os.getenv("WEB_SEARCH_TIMEOUT", "12"))
WEB_FETCH_MAX_CHARS = int(os.getenv("WEB_FETCH_MAX_CHARS", "20000"))

# Python 执行插件：默认关闭，且只允许在 data/agent/sandbox 下读写
PYTHON_EXEC_ENABLED = os.getenv("PYTHON_EXEC_ENABLED", "false").strip().lower() in {
    "1", "true", "yes", "on",
}
PYTHON_EXEC_TIMEOUT = float(os.getenv("PYTHON_EXEC_TIMEOUT", "20"))

# 数据库插件：只允许只读查询。SQLite 用路径，MySQL/PG 用连接串
SQL_DATABASE_URL = os.getenv("SQL_DATABASE_URL", "").strip()

# 邮件插件：需要 SMTP 账号，未配置时工具会直接报错而不是假装成功
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()
SMTP_SSL = os.getenv("SMTP_SSL", "true").strip().lower() in {"1", "true", "yes", "on"}
MAIL_FROM = os.getenv("MAIL_FROM", "").strip() or SMTP_USER

# 企业微信 / 钉钉群机器人 webhook
WECOM_WEBHOOK = os.getenv("WECOM_WEBHOOK", "").strip()
DINGTALK_WEBHOOK = os.getenv("DINGTALK_WEBHOOK", "").strip()

for directory in (
    DATA_DIR, KB_DIR, UPLOAD_DIR, CHROMA_DIR,
    AGENT_DIR, AGENT_SKILL_OVERRIDES, AGENT_SANDBOX, EXPORT_DIR,
    CHATS_DIR, FEEDBACK_DIR, WORKFLOWS_DIR,
):
    directory.mkdir(parents=True, exist_ok=True)

# =========================
# 企业级：账号 / 权限 / 平台能力
# =========================
# 关闭后回到单用户模式（本机即管理员，无需登录），适合个人使用
AUTH_ENABLED = os.getenv("AUTH_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}

AUTH_DIR = DATA_DIR / "auth"
AUTH_USERS = AUTH_DIR / "users.json"
AUTH_SESSIONS = AUTH_DIR / "sessions.json"
AUTH_KEYS = AUTH_DIR / "api_keys.json"

# 首次启动的管理员：不填则随机生成，密码写到 data/auth/initial_admin.txt
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin").strip() or "admin"
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
# 登录态有效期（天）
SESSION_DAYS = int(os.getenv("SESSION_DAYS", "7"))
# 密码哈希迭代次数（越大越慢越安全）
PASSWORD_ROUNDS = int(os.getenv("PASSWORD_ROUNDS", "200000"))
# 登录防爆破：同一用户名连续失败 N 次后锁定一段时间
LOGIN_MAX_FAILS = int(os.getenv("LOGIN_MAX_FAILS", "5"))
LOGIN_LOCK_MINUTES = int(os.getenv("LOGIN_LOCK_MINUTES", "10"))

# 登录后的模型预热线程：embedding 每次提问都要用，默认预热；
# reranker 约 1GB 内存，只吃低分查询的延迟收益，默认关。
PRELOAD_EMBEDDING = os.getenv("PRELOAD_EMBEDDING", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
PRELOAD_RERANKER = os.getenv("PRELOAD_RERANKER", "false").strip().lower() in {
    "1", "true", "yes", "on",
}

# 操作日志：上传 / 删除 / 查询 / 登录 / 插件调用 全记一笔
LOG_DIR = DATA_DIR / "logs"
OPLOG_FILE = LOG_DIR / "operations.jsonl"
OPLOG_MAX_BYTES = 2 * 1024 * 1024

# 问答缓存：同一知识库、同一问题、同参数直接复用答案
CACHE_ENABLED = os.getenv("CACHE_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
CACHE_DIR = DATA_DIR / "cache"
CACHE_DB = CACHE_DIR / "qa_cache.db"
CACHE_TTL = int(os.getenv("CACHE_TTL", "3600"))
CACHE_MAX_ENTRIES = int(os.getenv("CACHE_MAX_ENTRIES", "2000"))

# 异步任务：大文件解析、批量导入、重建索引丢到后台
JOBS_ENABLED = os.getenv("JOBS_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
JOBS_DIR = DATA_DIR / "jobs"
JOBS_WORKERS = int(os.getenv("JOBS_WORKERS", "1"))

# ---------------------------- 入库调度 ----------------------------
# 小文件走同步：请求里直接解析完再返回，用户立刻看到片段数。
# 超过任意一条阈值就转后台任务，避免一个请求挂几分钟把网关拖超时。
INGEST_SYNC_MAX_FILES = max(1, int(os.getenv("INGEST_SYNC_MAX_FILES", "1")))
INGEST_SYNC_MAX_BYTES = max(1024, int(os.getenv("INGEST_SYNC_MAX_BYTES", str(2 * 1024 * 1024))))
# 单个任务最多尝试几次（首次 + 自动重试），用尽后进死信等人工
INGEST_MAX_ATTEMPTS = max(1, int(os.getenv("INGEST_MAX_ATTEMPTS", "3")))
# 第 1/2/3 次重试前等多久（秒）。限流会额外拉长，见 jobs._retry_delay
INGEST_RETRY_DELAYS = [
    max(1, int(item))
    for item in os.getenv("INGEST_RETRY_DELAYS", "5,20,60").split(",")
    if item.strip().isdigit()
] or [5, 20, 60]
# 单次入库任务最多跑多久（秒），超时算 timeout 类失败，可重试
INGEST_JOB_TIMEOUT = max(60, int(os.getenv("INGEST_JOB_TIMEOUT", "1800")))

# 资源闸门：后台任务再多，真正同时打 Embedding / OCR 的数量也受限，
# 免得把本地模型或第三方接口打到限流、把 CPU 打满。
EMBED_CONCURRENCY = max(1, int(os.getenv("EMBED_CONCURRENCY", "2")))
OCR_CONCURRENCY = max(1, int(os.getenv("OCR_CONCURRENCY", "1")))
SLOT_WAIT_SECONDS = max(1, int(os.getenv("SLOT_WAIT_SECONDS", "120")))

# 限流：每个 key / 用户每分钟请求数
RATE_LIMIT_ENABLED = os.getenv("RATE_LIMIT_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
RATE_LIMIT_RPM = int(os.getenv("RATE_LIMIT_RPM", "60"))
RATE_LIMIT_BURST = int(os.getenv("RATE_LIMIT_BURST", "15"))

# 多模型：档案存在 data/models.json，当前选择 data/models_state.json
MODELS_CONFIG = DATA_DIR / "models.json"
MODELS_STATE = DATA_DIR / "models_state.json"
DEFAULT_MODEL_PROFILE = os.getenv("DEFAULT_MODEL_PROFILE", "deepseek").strip()

# =========================
# 数据层：PostgreSQL / SQLite
# =========================
# 配了 DATABASE_URL 就走 PostgreSQL（docker-compose 里默认如此）；
# 留空则用 DATA_DIR/platform.db，单机零配置也能跑。
# 用户、会话、API Key、知识库注册表、任务、评估批次都落在这里。
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
PLATFORM_DB = DATA_DIR / "platform.db"
DB_CONNECT_TIMEOUT = float(os.getenv("DB_CONNECT_TIMEOUT", "5"))

# Redis：问答缓存 + 任务队列。留空则回落 SQLite / 进程内队列。
# 多副本部署时必填，否则每个副本各缓存一份、任务也只有本地 worker 能看到。
REDIS_URL = os.getenv("REDIS_URL", "").strip()
REDIS_PREFIX = os.getenv("REDIS_PREFIX", "myrag").strip() or "myrag"

# 向量后端：chroma（默认，本地嵌入式）/ pgvector（预留，接口已就位）
VECTOR_BACKEND = os.getenv("VECTOR_BACKEND", "chroma").strip().lower()
PGVECTOR_TABLE = os.getenv("PGVECTOR_TABLE", "myrag_chunks").strip() or "myrag_chunks"

# =========================
# 观测：模型调用流水 + 日志
# =========================
# 每次调模型都记一条：延迟、首字延迟、Token、估算费用、成功与否。
# 这是回答「这个月 API 花了多少钱 / 哪个环节最慢」的唯一数据源。
TELEMETRY_ENABLED = os.getenv("TELEMETRY_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
LLM_LOG = LOG_DIR / "llm_calls.jsonl"
LLM_LOG_MAX_BYTES = int(os.getenv("LLM_LOG_MAX_BYTES", str(8 * 1024 * 1024)))
# 价格（元 / 百万 token），格式 "model=输入价,输出价;另一个模型=..."
# 留空则用内置的常见模型价目表；不在表里的模型只统计 Token 不计费用。
MODEL_PRICING = os.getenv("MODEL_PRICING", "").strip()

# 日志级别：DEBUG / INFO / WARNING / ERROR
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"
LOG_MAX_BYTES = int(os.getenv("LOG_MAX_BYTES", str(5 * 1024 * 1024)))
LOG_BACKUPS = int(os.getenv("LOG_BACKUPS", "3"))
# 日志查看器：单次最多读多少行（防止一次把 5MB 日志全塞进界面）
LOG_VIEW_MAX_LINES = int(os.getenv("LOG_VIEW_MAX_LINES", "500"))

# =========================
# 产品化：HTTP API 调用统计 / 用户配额 / 功能级 RBAC
# =========================
# 每个 HTTP 请求落一条流水（status / 延迟 / 用户 / Key / endpoint）。
API_USAGE_ENABLED = os.getenv("API_USAGE_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
# 流水保留天数，0 表示不清；daemon 线程按天裁剪，避免表无限长
API_USAGE_KEEP_DAYS = int(os.getenv("API_USAGE_KEEP_DAYS", "30"))
# 不计入统计的路径（健康检查 / 探活会刷屏）
API_USAGE_SKIP_PATHS = {
    p.strip() for p in os.getenv("API_USAGE_SKIP_PATHS", "/health").split(",") if p.strip()
}
# 用户配额是否硬限制（超限返回 429）；关闭时只记录用量与告警，不拦截
QUOTA_ENFORCE = os.getenv("QUOTA_ENFORCE", "false").strip().lower() in {
    "1", "true", "yes", "on",
}
# 功能级 RBAC 总开关；关闭时只按「是否管理员」判定（老行为）
RBAC_ENABLED = os.getenv("RBAC_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}

# =========================
# 评估：检索指标 + 答案质量
# =========================
EVAL_DIR = DATA_DIR / "eval"
EVAL_DATASET_DIR = EVAL_DIR / "datasets"
EVAL_RUN_DIR = EVAL_DIR / "runs"
# 默认评估集不存在时，用内置的示例问题生成一份，保证「一键跑通」
EVAL_BOOTSTRAP_DEMO = os.getenv("EVAL_BOOTSTRAP_DEMO", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
# LLM 判分默认关闭：会额外产生 token 费用，而且需要联网
EVAL_LLM_JUDGE = os.getenv("EVAL_LLM_JUDGE", "false").strip().lower() in {
    "1", "true", "yes", "on",
}

# =========================
# 高可用：模型熔断与故障转移
# =========================
# 连续失败达到阈值后熔断该模型档案，冷却期内直接切到下一个档案；
# 冷却结束放一个探测请求，成功则闭合。默认关闭，显式开启才生效。
CIRCUIT_BREAKER_ENABLED = os.getenv("CIRCUIT_BREAKER_ENABLED", "false").strip().lower() in {
    "1", "true", "yes", "on",
}
CIRCUIT_FAILURE_THRESHOLD = int(os.getenv("CIRCUIT_FAILURE_THRESHOLD", "3"))
CIRCUIT_RECOVERY_SECONDS = float(os.getenv("CIRCUIT_RECOVERY_SECONDS", "60"))
# 故障转移顺序：显式档案 id 列表（逗号分隔）；留空则按 profiles() 顺序自动遍历
FAILOVER_CHAIN = [
    item.strip() for item in os.getenv("FAILOVER_CHAIN", "").split(",") if item.strip()
]
# 熔断状态落盘路径（多副本共享需挂到共享卷；留空只在进程内存）
CIRCUIT_STATE = DATA_DIR / "circuit_state.json"

# =========================
# 数据备份与恢复
# =========================
# 备份默认放在 DATA_DIR 的**同级目录**，而不是里面——否则恢复时清空 DATA_DIR
# 会把备份一起删掉。可通过 BACKUP_DIR 环境变量指到异地/NAS。
_BACKUP_ENV = os.getenv("BACKUP_DIR", "").strip()
BACKUP_DIR = Path(_BACKUP_ENV).resolve() if _BACKUP_ENV else DATA_DIR.parent / "myrag_backups"
# 默认保留最近 N 份备份（0 = 不自动清理）
BACKUP_KEEP = int(os.getenv("BACKUP_KEEP", "7"))
# 恢复前是否自动把当前数据目录另存一份（强烈建议保留默认 true）
BACKUP_BEFORE_RESTORE = os.getenv("BACKUP_BEFORE_RESTORE", "true").strip().lower() in {
    "1", "true", "yes", "on",
}

# =========================
# 企业集成：企业微信 / 钉钉 / 飞书 / 邮件 / 数据库 / 业务系统 / MCP
# =========================
INTEGRATIONS_DIR = DATA_DIR / "integrations"
# 集成配置（非 HTTP 可改，界面里也能存）；密钥优先从环境变量读，见 store.secret()
INTEGRATIONS_CONFIG = DATA_DIR / "integrations.json"
# 事件流水（谁在什么时候推了什么、成功与否），按 2MB 轮转
INTEGRATIONS_EVENTS = INTEGRATIONS_DIR / "events.jsonl"
# 增量水位（数据库 watermark、邮件 last_uid 等）
INTEGRATIONS_STATE = INTEGRATIONS_DIR / "state.json"
# 总开关：关闭后 webhook 一律 503，同步按钮也不执行（演示/排查用）
INTEGRATIONS_ENABLED = os.getenv("INTEGRATIONS_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
# 出站 HTTP 超时与重试（企业微信/钉钉偶尔 5xx，重试一次就够，别把回调线程拖死）
INTEGRATIONS_TIMEOUT = float(os.getenv("INTEGRATIONS_TIMEOUT", "8"))
INTEGRATIONS_RETRY = int(os.getenv("INTEGRATIONS_RETRY", "1"))
# 机器人是否允许「提问 → 调模型回答」（会产生 token）；关闭后只做检索摘要
INTEGRATIONS_CHAT_QA = os.getenv("INTEGRATIONS_CHAT_QA", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
# 单次回复上限（字符）：企业微信约 2048 字节、钉钉 20000 字、飞书 30KB，取保守值
INTEGRATIONS_REPLY_CHARS = int(os.getenv("INTEGRATIONS_REPLY_CHARS", "1200"))
# 同一事件 id 的去重窗口（小时）：平台失败重试常常推同一条，重复回答很尴尬
INTEGRATIONS_DEDUPE_HOURS = float(os.getenv("INTEGRATIONS_DEDUPE_HOURS", "6"))
# 单次同步最多入库多少条（数据库行 / 邮件 / 接口记录），防一次拉爆知识库
INTEGRATIONS_SYNC_MAX = int(os.getenv("INTEGRATIONS_SYNC_MAX", "50"))
# 单条记录转成文档后的最大字符数，超长截断并注明
INTEGRATIONS_RECORD_CHARS = int(os.getenv("INTEGRATIONS_RECORD_CHARS", "8000"))
# 邮件拉取：单封最多取几个附件、允许的扩展名
INTEGRATIONS_EMAIL_ATTACH = int(os.getenv("INTEGRATIONS_EMAIL_ATTACH", "5"))
INTEGRATIONS_EMAIL_EXT = [
    item.strip().lower()
    for item in os.getenv(
        "INTEGRATIONS_EMAIL_EXT",
        ".pdf,.docx,.docm,.doc,.pptx,.pptm,.ppt,.xlsx,.xls,.csv,.txt,.md",
    ).split(",")
    if item.strip()
]

# =========================
# AI 智能决策：多 Agent 协作 / 任务规划 / 工作流执行 / 跨库推理 / 分析报告 / 建议 / 审批
# =========================
DECISIONS_DIR = DATA_DIR / "decisions"
# 一次决策运行（计划 + 各 Agent 产出 + 引用 + 耗时）的快照，供回看与复盘
DECISIONS_RUNS = DECISIONS_DIR / "runs"
# 审批工单（人机协同），一个工单一个 JSON，便于并发追加历史
DECISIONS_TICKETS = DECISIONS_DIR / "tickets"
# 决策类操作流水（提交计划 / 执行工作流 / 审批决定）
DECISIONS_EVENTS = DECISIONS_DIR / "events.jsonl"
# 总开关：关闭后决策中心只读历史，不再发起新的运行
DECISIONS_ENABLED = os.getenv("DECISIONS_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
# 一次计划最多拆几个任务。拆太细会放大 token 与失败面，拆太粗又退回单 Agent
DECISIONS_MAX_TASKS = int(os.getenv("DECISIONS_MAX_TASKS", "8"))
# 协作并发度：受 registry 线程池与模型限流约束，4 是实测比较稳的值
DECISIONS_WORKERS = int(os.getenv("DECISIONS_WORKERS", "4"))
# 单个任务的证据条数上限
DECISIONS_TASK_TOP_K = int(os.getenv("DECISIONS_TASK_TOP_K", "5"))
# 跨库推理最多同时看几个库（每库都要检索一次，库多会明显变慢）
DECISIONS_MAX_KBS = int(os.getenv("DECISIONS_MAX_KBS", "5"))
# 报告里写入的证据原文总字数上限，避免报告被长片段淹没
DECISIONS_EVIDENCE_CHARS = int(os.getenv("DECISIONS_EVIDENCE_CHARS", "3600"))
# 不高于该风险的工单自动通过；execute / danger 必须人工点头
DECISIONS_AUTO_APPROVE_RISK = os.getenv(
    "DECISIONS_AUTO_APPROVE_RISK", "write"
).strip().lower()
# 审批超时（小时）：超时转为 expired，不会「一直等着」卡住流程
DECISIONS_APPROVAL_HOURS = float(os.getenv("DECISIONS_APPROVAL_HOURS", "24"))
# 是否允许申请人批自己的高风险工单。
# 单机单管理员部署时人是唯一的，一律禁止会让高危动作永远批不了；
# 但默认必须是关的 —— 「自己批自己」这条口子一开，审批就形同虚设。
DECISIONS_SELF_APPROVE = os.getenv(
    "DECISIONS_SELF_APPROVE", "false"
).strip().lower() in {"1", "true", "yes", "on"}
# 业务建议默认条数
DECISIONS_ADVICE_LIMIT = int(os.getenv("DECISIONS_ADVICE_LIMIT", "6"))

# =========================
# 平台生态：插件/技能/Agent/知识库模板市场 + 开发者平台 + 多租户 + 订阅计费
# =========================
ECOSYSTEM_DIR = DATA_DIR / "ecosystem"
# 总开关：关闭后所有市场都不接受新的安装/注册，历史记录与账单仍可查看
ECOSYSTEM_ENABLED = os.getenv("ECOSYSTEM_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
# 是否允许多租户自助注册。关掉后只能由管理员建租户（私有化部署常用）
ECOSYSTEM_SELF_SERVICE = os.getenv("ECOSYSTEM_SELF_SERVICE", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
# 是否允许把配额真的写进 usage_quotas 并生效。
# 默认关：订阅先以「计量 + 估算账单」落地，不因为装了生态模块就突然拦住老用户。
ECOSYSTEM_ENFORCE_QUOTA = os.getenv("ECOSYSTEM_ENFORCE_QUOTA", "false").strip().lower() in {
    "1", "true", "yes", "on",
}

# =========================
# 前沿 RAG：GraphRAG / Agentic RAG / 自动评估 / 多模态 / 多智能体
# =========================
FRONTIER_DIR = DATA_DIR / "frontier"
FRONTIER_RUNS = FRONTIER_DIR / "runs"
FRONTIER_EVENTS = FRONTIER_DIR / "events.jsonl"
# 总开关：关掉后各能力入口只返回状态，不发起新运行
FRONTIER_ENABLED = os.getenv("FRONTIER_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
# 图推理最多走几跳。再深会把噪声边也串进来，反而不好解释
FRONTIER_GRAPH_HOPS = max(1, min(4, int(os.getenv("FRONTIER_GRAPH_HOPS", "2"))))
# 社区发现最多保留几个社区，界面只展示得下这么多
FRONTIER_GRAPH_COMMUNITIES = max(1, int(os.getenv("FRONTIER_GRAPH_COMMUNITIES", "8")))
# Agentic 最多自主检索几轮（底层 advanced_rag 默认 3，这里放开一轮用于重检）
FRONTIER_AGENTIC_ROUNDS = max(1, min(6, int(os.getenv("FRONTIER_AGENTIC_ROUNDS", "4"))))
# 低于这个证据充分度就触发再次检索
FRONTIER_AGENTIC_CONFIDENCE = float(os.getenv("FRONTIER_AGENTIC_CONFIDENCE", "0.62"))
# 评估闭环至少需要几条样本才给结论，样本太少时结论不稳定
FRONTIER_EVAL_MIN_SAMPLES = max(2, int(os.getenv("FRONTIER_EVAL_MIN_SAMPLES", "3")))
# 指标相对上一批下跌超过这个值就判为回归
FRONTIER_EVAL_REGRESSION = float(os.getenv("FRONTIER_EVAL_REGRESSION", "0.05"))
# 视频抽帧上限与音频文件上限，防止一个大文件拖垮内存
FRONTIER_MEDIA_MAX_FRAMES = max(1, int(os.getenv("FRONTIER_MEDIA_MAX_FRAMES", "6")))
FRONTIER_MEDIA_MAX_BYTES = max(1024, int(os.getenv("FRONTIER_MEDIA_MAX_BYTES", str(20 * 1024 * 1024))))
# 多智能体辩论的 Agent 数与轮数
FRONTIER_SWARM_AGENTS = max(2, min(6, int(os.getenv("FRONTIER_SWARM_AGENTS", "3"))))
FRONTIER_SWARM_ROUNDS = max(1, min(4, int(os.getenv("FRONTIER_SWARM_ROUNDS", "2"))))

for directory in (
    AUTH_DIR,
    LOG_DIR,
    CACHE_DIR,
    JOBS_DIR,
    EVAL_DIR,
    EVAL_DATASET_DIR,
    EVAL_RUN_DIR,
    INTEGRATIONS_DIR,
    DECISIONS_DIR,
    DECISIONS_RUNS,
    DECISIONS_TICKETS,
    ECOSYSTEM_DIR,
    FRONTIER_DIR,
    FRONTIER_RUNS,
):
    directory.mkdir(parents=True, exist_ok=True)
