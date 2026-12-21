"""图片内容理解：让模型「看图说话」，把非文字信息也变成可检索的知识。

OCR 只解决「图里有字」，但架构图、流程图、产品照、统计图的信息全在图形上。
这里走 OpenAI 兼容的多模态接口（qwen-vl / gpt-4o / glm-4v / 本地 vllm 都能接），
把一张图描述成一段结构化中文，作为 modality="vision" 的块进入同一套索引。

三条设计约束：
1. **默认关闭**：没配视觉模型时导入照常，只是没有描述，不会报错中断；
2. **按内容缓存**：同一张图重复导入（同一个库、换库、重建索引）不再花第二次钱；
3. **失败降级**：接口超时或模型不认图，只丢描述，不影响 OCR 与正文。
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import threading

from src import models, telemetry
from src.config import (
    DATA_DIR,
    VISION_ENABLED,
    VISION_MAX_IMAGES,
    VISION_TIMEOUT,
)

VISION_DIR = DATA_DIR / "cache" / "vision"

_LOCK = threading.Lock()
_PROMPT_VERSION = "v1"

SYSTEM_PROMPT = (
    "你是文档数字化助手，负责把图片内容转成可以放进知识库检索的中文描述。"
    "要求：只描述图片里确实存在的信息，看不清就说不确定，不要编造；"
    "型号、编号、数值、单位必须原样保留。"
)

USER_PROMPT = (
    "请用中文描述这张图片，120-220 字，覆盖以下几点：\n"
    "1) 图片类型（照片 / 截图 / 折线图 / 柱状图 / 流程图 / 架构图 / 表格 / 示意图）；\n"
    "2) 主体内容与用途；\n"
    "3) 若是图表：标题、坐标轴含义、关键数据点与整体趋势；\n"
    "4) 图中出现的文字、型号、参数、数值（原样抄录关键项）；\n"
    "直接给描述，不要客套话，不要用「这张图片」开头。"
)


class VisionError(RuntimeError):
    """视觉模型不可用或调用失败。"""


def _settings() -> dict:
    """从统一模型适配层解析视觉能力配置（档案路由优先，回落 VISION_*）。"""
    return models.capability_config("vision")


def available() -> bool:
    return bool(_settings()["enabled"])


def status() -> dict:
    item = _settings()
    if not VISION_ENABLED:
        reason = "未启用（VISION_ENABLED=false）"
    elif not item["model"]:
        reason = "未填写视觉模型（VISION_MODEL 或 vision 任务路由）"
    elif not item["enabled"]:
        reason = "缺少 API Key（VISION_API_KEY / LLM_API_KEY 或所选档案）"
    else:
        reason = ""
    return {
        "available": available(),
        "model": item["model"],
        "source": item["source"],
        "reason": reason,
        "max_images": VISION_MAX_IMAGES,
    }


def _cache_path(digest: str):
    return VISION_DIR / f"{digest[:32]}.json"


def _read_cache(digest: str) -> str | None:
    path = _cache_path(digest)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if payload.get("model") != _settings()["model"] or payload.get("prompt") != _PROMPT_VERSION:
        return None
    return str(payload.get("text") or "") or None


def _write_cache(digest: str, text: str) -> None:
    VISION_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"model": _settings()["model"], "prompt": _PROMPT_VERSION, "text": text}
    path = _cache_path(digest)
    try:
        with _LOCK:
            path.write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
    except OSError:
        pass  # 缓存写不进去不影响主流程


def _to_png(content: bytes) -> bytes:
    """统一成 PNG 并限制最长边：多模态接口对大图会自己缩，先缩省带宽。"""
    from PIL import Image

    try:
        image = Image.open(io.BytesIO(content)).convert("RGB")
    except Exception as exc:
        raise VisionError(f"无法读取图片：{exc}") from exc
    if max(image.size) > 1600:
        image.thumbnail((1600, 1600))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def describe_image(content: bytes, hint: str = "") -> str:
    """描述一张图片。失败抛 VisionError；成功返回中文描述（可能为空串）。"""
    if not available():
        raise VisionError(status()["reason"] or "视觉模型未启用")

    item = _settings()
    digest = hashlib.sha256(b"|".join([
        _PROMPT_VERSION.encode(), str(item["model"]).encode(), content
    ])).hexdigest()
    cached = _read_cache(digest)
    if cached:
        return cached

    png = _to_png(content)
    data_url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")

    prompt = USER_PROMPT if not hint else f"{USER_PROMPT}\n补充背景：{hint}"
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        },
    ]

    try:
        # 统一走 LangChain 视觉模型（langchain_llm.vision_chat_model → ChatOpenAI）：
        # 切换档案/路由后立即生效，且自动带 trace_id
        from src import langchain_llm

        token = models.use_task("vision")
        try:
            model, model_name = langchain_llm.vision_chat_model(
                timeout=VISION_TIMEOUT, retries=0, temperature=0.2, max_tokens=700
            )
            try:
                response = telemetry.track_chat(
                    "vision", model, messages=messages, model_name=model_name
                )
            except Exception:
                # 部分推理模型不接受 temperature，去掉再试一次
                model, model_name = langchain_llm.vision_chat_model(
                    timeout=VISION_TIMEOUT, retries=0, temperature=None, max_tokens=700
                )
                response = telemetry.track_chat(
                    "vision", model, messages=messages, model_name=model_name
                )
        finally:
            models.reset_task(token)
        text = langchain_llm.message_text(response).strip()
    except models.ModelError as exc:
        raise VisionError(str(exc)) from exc
    except Exception as exc:
        raise VisionError(f"视觉模型调用失败：{type(exc).__name__}: {exc}") from exc

    text = text[:800]
    if text:
        _write_cache(digest, text)
    return text


def describe_pdf_page(page, page_number: int = 0) -> str:
    """渲染 PDF 某页再描述，用于整页都是图（扫描件 / 图表页）的情况。"""
    try:
        pixmap = page.get_pixmap(dpi=150)
        png = pixmap.tobytes("png")
    except Exception as exc:
        raise VisionError(f"PDF 页面渲染失败：{exc}") from exc
    hint = f"这是 PDF 第 {page_number} 页" if page_number else "这是一份 PDF 文档的一页"
    return describe_image(png, hint=hint)
