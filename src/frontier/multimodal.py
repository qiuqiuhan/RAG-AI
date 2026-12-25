"""多模态 RAG：把图片、表格、图表、音频、视频统一解析成可检索的文本块。

项目里已有文档解析（文本/表格/内嵌图）、OCR 和视觉模型描述，但只覆盖
「文档里的图」。这里补两类缺口：
* 独立的图表/图片文件，以及图表的结构化特征（网格线、颜色、疑似类型）；
* 音频与视频文件 —— 视频用已装的 cv2 抽关键帧，音频用标准库读元数据，
  ASR 只有在显式配置模型时才尝试，绝不静默下载权重。

所有解析结果都落成统一的 ``blocks``（text/page/section/modality），
后续可以直接走标准入库链路。任何一路依赖缺失都降级为「元数据 + 明确提示」，
不伪装成识别成功。
"""

from __future__ import annotations

import io
import importlib.util
import os
import tempfile
import time
import wave

from src import models, telemetry
from src.config import (
    ASR_BACKEND,
    ASR_LANGUAGE,
    ASR_MODEL,
    FRONTIER_MEDIA_MAX_BYTES,
    FRONTIER_MEDIA_MAX_FRAMES,
)

from . import store

IMAGE_SUFFIXES = {"png", "jpg", "jpeg", "webp", "bmp", "tif", "tiff"}
SHEET_SUFFIXES = {"csv", "xlsx", "xlsm", "xls"}
AUDIO_SUFFIXES = {"wav", "mp3", "m4a", "flac", "ogg"}
VIDEO_SUFFIXES = {"mp4", "avi", "mov", "mkv", "webm"}
DOC_SUFFIXES = {
    "txt", "md", "markdown", "pdf", "docx", "docm", "doc",
    "pptx", "pptm", "ppt", "json", "jsonl",
}


def _has(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def capabilities() -> dict:
    """各模态当前是否真的可用，界面据此显示「已就绪 / 需配置」。"""
    try:
        from src import vision

        vision_ready = bool(vision.available())
    except Exception:
        vision_ready = False
    try:
        from src import ocr

        ocr_ready = bool(ocr.available())
    except Exception:
        ocr_ready = False
    return {
        "text": True,
        "table": True,
        "image_vision": vision_ready,
        "image_ocr": ocr_ready,
        "chart": _has("cv2"),
        "audio_meta": True,
        "audio_asr": _has("faster_whisper") or _has("whisper"),
        "video_frames": _has("cv2"),
        # 与统一模型适配层同源，界面不再读散落的环境变量
        "asr_configured": bool(models.capability_config("asr")["enabled"]),
    }


def _block(text: str, modality: str, page: int = 0, section: str = "") -> dict:
    return {
        "text": str(text or ""),
        "page": int(page),
        "section": section or "多模态解析",
        "section_path": "",
        "heading_level": 0,
        "modality": modality,
    }


def chart_profile(content: bytes) -> dict:
    """从图片里提取图表线索：网格线、非灰像素、疑似类型。

    这不是图表理解，只是给后续模型/人工一个提示：到底是折线、柱状还是普通照片。
    故意做得便宜 —— 只读一次图、不训练、不装新依赖。
    """
    result = {
        "available": False,
        "has_axes": False,
        "has_grid": False,
        "colored_ratio": 0.0,
        "kind_guess": "unknown",
        "width": 0,
        "height": 0,
    }
    try:
        import numpy as np
        from PIL import Image
    except Exception:
        return result
    try:
        image = Image.open(io.BytesIO(content))
        image = image.convert("RGB")
        width, height = image.size
        if max(width, height) > 1200:
            image.thumbnail((1200, 1200))
        pixels = np.asarray(image).astype("int16")
        result.update({"available": True, "width": width, "height": height})
    except Exception:
        return result

    spread = pixels.max(axis=2) - pixels.min(axis=2)
    colored = float((spread > 28).mean())
    result["colored_ratio"] = round(colored, 3)

    try:
        import cv2

        gray = cv2.cvtColor(pixels.astype("uint8"), cv2.COLOR_RGB2GRAY)
        edges = cv2.Canny(gray, 60, 160)
        horizontal = (edges.mean(axis=1) > gray.shape[1] * 0.22).sum()
        vertical = (edges.mean(axis=0) > gray.shape[0] * 0.22).sum()
        result["has_axes"] = bool(horizontal >= 1 or vertical >= 1)
        result["has_grid"] = bool(horizontal >= 2 and vertical >= 2)
    except Exception:
        pass

    if result["has_grid"] and colored > 0.05:
        result["kind_guess"] = "chart"
    elif result["has_grid"]:
        result["kind_guess"] = "table_or_chart"
    elif colored > 0.18:
        result["kind_guess"] = "image"
    return result


def _parse_image(filename: str, content: bytes) -> dict:
    blocks: list[dict] = []
    notes: list[str] = []
    chart = chart_profile(content)
    try:
        from src import vision

        if vision.available():
            text = str(vision.describe_image(content, hint=f"文件 {filename}") or "").strip()
            if text:
                blocks.append(_block(text, "vision", section="图片描述"))
                notes.append("视觉模型描述")
    except Exception as exc:
        notes.append(f"视觉模型不可用：{type(exc).__name__}")
    if not blocks:
        try:
            from src import ocr

            if ocr.available():
                text = str(ocr.image_to_text(content) or "").strip()
                if text:
                    blocks.append(_block(text, "ocr", section="图片文字识别"))
                    notes.append("OCR 识别")
        except Exception as exc:
            notes.append(f"OCR 不可用：{type(exc).__name__}")
    if not blocks:
        blocks.append(
            _block(
                f"图片文件 {chart.get('width', 0)}×{chart.get('height', 0)} 像素；"
                f"疑似类型：{chart.get('kind_guess')}。未配置视觉模型或 OCR，仅返回元数据。",
                "image",
                section="图片元数据",
            )
        )
        notes.append("未配置视觉能力，降级为元数据")
    return {
        "modality": "image",
        "ok": True,
        "blocks": blocks,
        "meta": {"filename": filename, "chart": chart},
        "note": "；".join(notes),
    }


def _parse_table(filename: str, content: bytes) -> dict:
    from src.document_loader import load_blocks

    try:
        blocks = load_blocks(filename, content)
    except Exception as exc:
        return {
            "modality": "table",
            "ok": False,
            "blocks": [],
            "meta": {"filename": filename},
            "error": f"{type(exc).__name__}: {exc}",
        }
    tables = [item for item in blocks if item.get("modality") == "table"]
    return {
        "modality": "table",
        "ok": True,
        "blocks": tables or blocks,
        "meta": {"filename": filename, "tables": len(tables)},
        "note": "按表格解析，保留表头与逐行文本" if tables else "未识别为表格，按文本块返回",
    }


def _parse_audio(filename: str, content: bytes) -> dict:
    meta: dict = {"filename": filename, "duration_s": 0.0, "sample_rate": 0, "channels": 0}
    transcript = ""
    notes: list[str] = []

    if filename.lower().endswith(".wav"):
        try:
            with wave.open(io.BytesIO(content), "rb") as handle:
                rate = handle.getframerate()
                meta.update(
                    {
                        "duration_s": round(handle.getnframes() / max(1, rate), 3),
                        "sample_rate": rate,
                        "channels": handle.getnchannels(),
                        "sample_width": handle.getsampwidth(),
                    }
                )
        except Exception as exc:
            notes.append(f"WAV 元数据读取失败：{type(exc).__name__}")
    else:
        notes.append("非 WAV 格式需要安装解码依赖，仅返回文件元信息")

    model_name = ASR_MODEL
    if model_name and (importlib.util.find_spec("faster_whisper") or importlib.util.find_spec("whisper")):
        try:
            transcript = _asr(content, model_name)
        except Exception as exc:
            notes.append(f"语音识别失败：{type(exc).__name__}: {exc}")
    elif not model_name:
        notes.append("未配置 ASR_MODEL，未做语音转写")

    text = f"音频文件 {filename}，时长 {meta['duration_s']} 秒。"
    if transcript:
        text += "\n转写内容：" + transcript
    else:
        text += " 未获得转写文本。"
    return {
        "modality": "audio",
        "ok": True,
        "blocks": [_block(text, "audio", section="音频解析")],
        "meta": meta,
        "note": "；".join(notes),
    }


def _asr(content: bytes, model_name: str) -> str:
    """显式配置后才尝试 ASR；权重下载由调用方负责，这里不偷偷联网。

    本地模型不产生 token 费用，但仍记一条流水：耗时与成败进监控，
    trace_id 由 telemetry 自动带上，和 LLM 调用串成同一条链路。
    """
    started = time.perf_counter()
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
        handle.write(content)
        path = handle.name
    try:
        backend = ASR_BACKEND if ASR_BACKEND in {"faster_whisper", "whisper"} else "auto"
        if backend != "whisper" and importlib.util.find_spec("faster_whisper"):
            from faster_whisper import WhisperModel

            model = WhisperModel(model_name, device="cpu", compute_type="int8")
            kwargs = {"beam_size": 1}
            if ASR_LANGUAGE:
                kwargs["language"] = ASR_LANGUAGE
            segments, _info = model.transcribe(path, **kwargs)
            text = "".join(str(segment.text) for segment in segments).strip()
        else:
            import whisper

            model = whisper.load_model(model_name)
            kwargs = {"language": ASR_LANGUAGE} if ASR_LANGUAGE else {}
            text = str((model.transcribe(path, **kwargs) or {}).get("text") or "").strip()
        telemetry.record(
            "asr", model=f"{ASR_BACKEND or 'auto'}:{model_name}",
            latency_ms=(time.perf_counter() - started) * 1000, ok=True,
        )
        return text
    except Exception as exc:
        telemetry.record(
            "asr", model=f"{ASR_BACKEND or 'auto'}:{model_name}",
            latency_ms=(time.perf_counter() - started) * 1000,
            ok=False, error=f"{type(exc).__name__}: {exc}",
        )
        raise
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _parse_video(filename: str, content: bytes) -> dict:
    try:
        import cv2
    except Exception as exc:
        return {
            "modality": "video",
            "ok": False,
            "blocks": [],
            "meta": {"filename": filename},
            "error": f"缺少视频解码依赖 cv2：{type(exc).__name__}",
        }

    with tempfile.NamedTemporaryFile(suffix=os.path.splitext(filename)[1] or ".mp4", delete=False) as handle:
        handle.write(content)
        path = handle.name
    frames: list[dict] = []
    meta: dict = {"filename": filename, "frame_count": 0, "fps": 0.0, "duration_s": 0.0}
    notes: list[str] = []
    try:
        capture = cv2.VideoCapture(path)
        if not capture.isOpened():
            return {
                "modality": "video",
                "ok": False,
                "blocks": [],
                "meta": meta,
                "error": "视频文件无法解码（编码器不受支持或文件损坏）",
            }
        try:
            fps = float(capture.get(cv2.CAP_PROP_FPS) or 0.0)
            count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            meta.update(
                {
                    "frame_count": count,
                    "fps": round(fps, 2),
                    "width": int(capture.get(cv2.CAP_PROP_FRAME_WIDTH) or 0),
                    "height": int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0),
                    "duration_s": round(count / fps, 3) if fps > 0 else 0.0,
                }
            )
            picks = set()
            cap = min(FRONTIER_MEDIA_MAX_FRAMES, max(1, count))
            for step in range(cap):
                picks.add(min(count - 1, int(round((step + 0.5) * count / cap))))
            previous = None
            for index in sorted(picks):
                capture.set(cv2.CAP_PROP_POS_FRAMES, index)
                ok, frame = capture.read()
                if not ok:
                    continue
                import numpy as np

                small = cv2.resize(frame, (64, 64))
                hist = cv2.calcHist([small], [0, 1], None, [16, 16], [0, 256, 0, 256])
                cv2.normalize(hist, hist)
                if previous is not None and float(cv2.compareHist(previous, hist, cv2.HISTCMP_CORREL)) > 0.96:
                    continue
                previous = hist
                description = ""
                try:
                    from src import vision

                    if vision.available():
                        ok_png, encoded = cv2.imencode(".png", frame)
                        if ok_png:
                            description = str(
                                vision.describe_image(encoded.tobytes(), hint=f"视频第 {index} 帧") or ""
                            ).strip()
                except Exception:
                    pass
                frames.append(
                    {
                        "frame": index,
                        "t": round(index / fps, 3) if fps > 0 else 0.0,
                        "description": description,
                    }
                )
        finally:
            capture.release()
    except Exception as exc:
        notes.append(f"抽帧失败：{type(exc).__name__}: {exc}")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass

    if not frames:
        notes.append("未获得可用关键帧")
    if not any(item.get("description") for item in frames):
        notes.append("未配置视觉模型，仅返回关键帧时间轴")
    blocks = [
        _block(
            f"[{item['t']}s] " + (item["description"] or "关键帧（无描述）"),
            "vision" if item["description"] else "video",
            page=index + 1,
            section="视频关键帧",
        )
        for index, item in enumerate(frames)
    ]
    blocks.insert(
        0,
        _block(
            f"视频 {filename}：时长 {meta['duration_s']} 秒，{meta['frame_count']} 帧，"
            f"抽取 {len(frames)} 个关键帧。",
            "video",
            section="视频元数据",
        ),
    )
    return {
        "modality": "video",
        "ok": bool(frames),
        "blocks": blocks,
        "meta": {**meta, "frames": frames},
        "note": "；".join(notes),
    }


def parse(filename: str, content: bytes, *, save: bool = True) -> dict:
    """按后缀分流，返回统一的 blocks + 模态元信息。"""
    started = time.perf_counter()
    name = str(filename or "")
    suffix = os.path.splitext(name)[1].lower().lstrip(".")
    if len(content or b"") > FRONTIER_MEDIA_MAX_BYTES:
        result = {
            "modality": "unknown",
            "ok": False,
            "blocks": [],
            "meta": {"filename": name, "bytes": len(content or b"")},
            "error": f"文件超过 {FRONTIER_MEDIA_MAX_BYTES} 字节上限",
        }
    elif suffix in IMAGE_SUFFIXES and suffix != "tif":
        result = _parse_image(name, content)
    elif suffix in SHEET_SUFFIXES:
        result = _parse_table(name, content)
    elif suffix in AUDIO_SUFFIXES:
        result = _parse_audio(name, content)
    elif suffix in VIDEO_SUFFIXES:
        result = _parse_video(name, content)
    elif suffix in DOC_SUFFIXES:
        result = _parse_table(name, content)
        result["modality"] = "text"
    else:
        result = {
            "modality": "unknown",
            "ok": False,
            "blocks": [],
            "meta": {"filename": name},
            "error": f"暂不支持的文件类型 .{suffix}",
        }
    result.setdefault("error", "")
    result.update(
        {
            "filename": name,
            "block_count": len(result.get("blocks") or []),
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        }
    )
    if save:
        return store.save_run("multimodal", result)
    return result


def to_document(parsed: dict) -> dict:
    """把解析结果拼成一个可交给 ingest 的虚拟文档。"""
    blocks = parsed.get("blocks") or []
    text = "\n\n".join(str(item.get("text") or "") for item in blocks if item.get("text"))
    return {
        "name": str(parsed.get("filename") or "多模态资料"),
        "text": text,
        "modality": parsed.get("modality") or "unknown",
        "block_count": len(blocks),
    }
