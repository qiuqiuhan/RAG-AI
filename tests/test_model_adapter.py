"""统一模型适配层测试：五类能力一处配置、切换、监控、追踪。

    .venv/Scripts/python.exe tests/test_model_adapter.py

全程不联网、不加载真实模型：远端调用用假的 LangChain 模型 / 假 ChatOpenAI 构造器替换，
本地 Embedding/Reranker/ASR 只验配置读取与遥测埋点。跑在临时数据目录。
"""

from __future__ import annotations

import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-model-adapter-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "false"
os.environ["JOBS_ENABLED"] = "false"
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["CACHE_ENABLED"] = "false"
os.environ["LLM_API_KEY"] = ""
os.environ["USE_RERANKER"] = "false"
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["ASR_MODEL"] = "tiny-test"
os.environ["ASR_LANGUAGE"] = "zh"

from src import config, langchain_llm, memory, models, query_rewrite, telemetry, tracing, vision  # noqa: E402
from src.frontier import multimodal  # noqa: E402

passed, failed = 0, 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def section(title: str) -> None:
    print()
    print(title)


def _fake_response(content: str):
    """LangChain AIMessage 的最小替身：只需要 content 与 usage_metadata。"""
    return SimpleNamespace(
        content=content,
        usage_metadata={"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
    )


# ====================================================================
section("1. 五类能力的统一配置视图")
caps = models.capabilities()
check("五类能力齐全", set(caps) == {"llm", "embedding", "reranker", "vision", "asr"}, str(list(caps)))
_fields = {"kind", "label", "model", "source", "enabled", "switchable", "provider", "telemetry_kind"}
check("每类字段一致", all(_fields <= set(item) for item in caps.values()))
check("能力名自描述", all(item["kind"] == key for key, item in caps.items()))
check("监控类型唯一", len({item["telemetry_kind"] for item in caps.values()}) == 5)
check("Embedding 来自统一配置", caps["embedding"]["model"] == config.EMBEDDING_MODEL)
check("Reranker 来自统一配置", caps["reranker"]["model"] == config.RERANK_MODEL)
check("ASR 来自统一配置", caps["asr"]["model"] == "tiny-test", str(caps["asr"]))
check("ASR 语言生效", caps["asr"].get("language") == "zh")
check("单类读取与全量一致", models.capability_config("asr") == caps["asr"])
try:
    models.capability_config("unknown")
    check("未知能力被拒", False)
except models.ModelError:
    check("未知能力被拒", True)
check("单文件入口存在", os.path.isfile(os.path.join(ROOT, "src", "models.py")))

# ====================================================================
section("2. 切换：LLM / Vision 走统一档案路由")
check("Vision 已可路由", "vision" in models.ROUTABLE_TASKS)
check("Vision 有中文标签", "vision" in models.TASK_LABEL)
check("query_rewrite 已可路由", "query_rewrite" in models.ROUTABLE_TASKS)
check("memory_extract 已可路由", "memory_extract" in models.ROUTABLE_TASKS)

models.save_profile({"id": "vision-probe", "label": "测试视觉档案",
                     "base_url": "https://example.test/v1", "model": "probe-vl"})
check("档案创建成功", any(p["id"] == "vision-probe" for p in models.profiles()))
models.set_route("vision", "vision-probe")
vp = models.vision_profile()
check("Vision 档案路由生效", vp["model"] == "probe-vl" and vp["source"] == "route:vision-probe", str(vp))
check("Vision 能力视图跟随路由", models.capabilities()["vision"]["model"] == "probe-vl")
check("Vision 档案切换后 config 可见", models.capability_config("vision")["source"].startswith("route:"))

# 切到视觉档案时，统一客户端入口（返回 LangChain ChatOpenAI）应该用该档案的 base_url / key
from unittest.mock import MagicMock
with patch("src.langchain_llm.ChatOpenAI", new=MagicMock()) as mock_chat:
    client = models.capability_client("vision", timeout=3)
    check("Vision 客户端走统一工厂（ChatOpenAI）", mock_chat.called)
    kwargs_seen = mock_chat.call_args.kwargs
    check("base_url 来自档案", kwargs_seen.get("base_url") == "https://example.test/v1", str(kwargs_seen))
    check("模型名来自档案", kwargs_seen.get("model") == "probe-vl", str(kwargs_seen))
    check("model 名经请求参数可读", models.profile("vision-probe")["model"] == "probe-vl")

# 落回默认路由，避免影响后面的隔离测试
models.set_route("vision", "")
check("清空路由回落 VISION_*", models.vision_profile()["source"] == "env:VISION_*")

# ====================================================================
section("3. Vision 接入统一 LangChain 模型 + 遥测追踪")
seen: dict = {}
def _fake_vision_model(**kwargs):
    """langchain_llm.vision_chat_model 的替身：记下构造时的任务上下文与参数。"""
    seen["task"] = models.current_task()
    seen["temperature"] = kwargs.get("temperature")
    return SimpleNamespace(model_name="probe-vl"), "probe-vl"

with patch.object(langchain_llm, "vision_chat_model", new=_fake_vision_model), \
     patch.object(telemetry, "track_chat", side_effect=lambda kind, m, **kw: _fake_response("图中有一台 SC-55。")) as track, \
     patch.object(vision, "available", return_value=True), \
     patch.object(vision, "_to_png", return_value=b"\x89PNG"), \
     patch.object(vision, "_read_cache", return_value=None), \
     patch.object(vision, "_write_cache"):
    trace = tracing.new_trace()
    text = vision.describe_image(b"fake-image", hint="测试")
    check("视觉描述可读", "SC-55" in text, text)
    check("走 LangChain 视觉模型构造", seen.get("temperature") == 0.2, str(seen))
    check("任务上下文为 vision", seen.get("task") == "vision", str(seen))
    check("埋点 kind=vision", track.call_args.args[0] == "vision", str(track.call_args))
    check("埋点带模型名", track.call_args.kwargs.get("model_name") == "probe-vl", str(track.call_args))
    check("任务上下文已复位", models.current_task() == "")
    tracing.clear()

# VISION_ENABLED 关闭时不可用（配置来自统一视图）
with patch.object(config, "VISION_ENABLED", False):
    check("关闭开关后不可用", vision.available() is False)

# ====================================================================
section("4. Memory 补齐 telemetry + memory_extract 路由")
seen_mem: dict = {}
def _mem_chat(messages, **kwargs):
    seen_mem["task"] = models.current_task()
    seen_mem["kind"] = kwargs.get("kind")
    seen_mem["profile_id"] = kwargs.get("profile_id")
    return '[{"content":"用户偏好咖啡","kind":"preference"}]'

with patch.object(langchain_llm, "chat_text", new=_mem_chat), \
     patch.object(memory, "add", return_value={"id": "m1"}) as add_mem:
    # 显式档案优先于任务路由
    saved = memory.extract_from_conversation(
        "u-test", "default", [{"role": "user", "content": "我偏好喝咖啡"}],
        profile_id="vision-probe",
    )
    check("抽取结果落库", len(saved) == 1, str(saved))
    check("写入带 user_id", add_mem.call_args.args[0] == "u-test")
    check("显式档案透传给 LangChain 模型构造", seen_mem.get("profile_id") == "vision-probe", str(seen_mem))
    check("任务上下文为 memory_extract", seen_mem.get("task") == "memory_extract", str(seen_mem))
    check("埋点 kind=memory_extract", seen_mem.get("kind") == "memory_extract", str(seen_mem))
    check("上下文复位", models.current_task() == "")

# ====================================================================
section("5. query_rewrite 路由激活")
seen_rw: dict = {}
def _rw_chat(messages, **kwargs):
    seen_rw["task"] = models.current_task()
    seen_rw["kind"] = kwargs.get("kind")
    return "那入职不到一年的员工呢？"

with patch.object(langchain_llm, "chat_text", new=_rw_chat):
    rewritten = query_rewrite.llm_rewrite("那入职不到一年呢？", [
        {"role": "user", "content": "员工试用期多久？"},
        {"role": "assistant", "content": "三个月"},
    ])
    check("追问被改写", "员工" in rewritten, rewritten)
    check("任务上下文为 query_rewrite", seen_rw.get("task") == "query_rewrite", str(seen_rw))
    check("埋点 kind=query_rewrite", seen_rw.get("kind") == "query_rewrite", str(seen_rw))
    check("上下文复位", models.current_task() == "")

# ====================================================================
section("6. 多模态 ASR 统一配置与遥测")
check("ASR 开关来自统一视图", multimodal.capabilities()["asr_configured"] is True)
# 用 patch 临时清空 ASR_MODEL，验证提示语也来自统一配置而非 os.getenv
with patch.object(multimodal, "ASR_MODEL", ""):
    note = multimodal._parse_audio("a.mp3", b"fake")["note"]
    check("未配置时说明配置来源", "ASR_MODEL" in note, note)
# _asr 的遥测埋点：模拟 whisper 缺失前先看 record 签名
with patch.object(telemetry, "record") as rec:
    try:
        multimodal._asr(b"fake", "tiny-test")
    except Exception:
        pass
    check("ASR 调用有遥测埋点", rec.called)
    check("ASR 埋点 kind=asr", rec.call_args.kwargs.get("kind") == "asr" or rec.call_args.args[0] == "asr", str(rec.call_args))
    check("ASR 模型名带后端", "tiny-test" in str(rec.call_args), str(rec.call_args))

# ====================================================================
section("7. 监控聚合：按能力归并 kind")
telemetry.clear()
telemetry.record("qa", "deepseek-chat", 100, 50, 20.0, ok=True)
telemetry.record("vision", "probe-vl", 50, 30, 40.0, ok=True)
telemetry.record("memory_extract", "probe", 10, 5, 15.0, ok=True)
telemetry.record("asr", "auto:tiny", 0, 0, 30.0, ok=True)
agg = models.capability_telemetry(1)
check("LLM 聚合", agg["llm"]["calls"] == 2, str(agg["llm"]))
check("Vision 聚合", agg["vision"]["calls"] == 1, str(agg["vision"]))
check("Memory 抽取计入 LLM", agg["llm"]["calls"] == 2 and agg["llm"]["tokens"] == 165, str(agg["llm"]))
check("ASR 聚合", agg["asr"]["calls"] == 1, str(agg["asr"]))
check("本地能力零调用不报错", agg["embedding"]["calls"] == 0 and agg["reranker"]["calls"] == 0)
check("平均延迟已计算", agg["vision"]["avg_ms"] == 40.0, str(agg["vision"]))

# ====================================================================
section("8. 追踪：能力调用带 trace_id")
trace = tracing.new_trace()
row = telemetry.record("vision", "probe-vl", 10, 5, 12.0, ok=True)
check("遥测记录带 trace", row.get("trace") == trace, str(row.get("trace")))
check("trace 可读", tracing.current() == trace)
tracing.clear()

print()
print(f"结果：通过 {passed} 项，失败 {failed} 项")
sys.exit(1 if failed else 0)
