"""文档导入：解析 → 切片 → 向量化 → 登记。

三件事在这里完成：
1. 去重：内容相同的文件不会再算一遍向量；
2. 增量更新：同名文件内容变了只替换这一份，其它文档的索引不动；
3. 重建：默认只重建指纹过期的文档，全量重建需要显式指定。
"""

import hashlib
import json
from datetime import datetime
from pathlib import Path

from src.config import CODE_SUFFIXES, MAX_UPLOAD_MB
from src import kb
from src.chunker import chunk_blocks, explicit_strategy, profile_for
from src.document_loader import load_blocks, summarize
from src.vector_store import (
    add_chunks,
    all_chunks,
    count_chunks,
    delete_chunks,
    delete_document_vectors,
    delete_parents,
    index_fingerprint,
    reset_collection,
    purge_stale_collections,
)
from src.versions import doc_key_for

_KIND_BY_SUFFIX = {
    "pdf": "pdf",
    "docx": "word",
    "docm": "word",
    "doc": "word",
    "pptx": "ppt",
    "pptm": "ppt",
    "ppt": "ppt",
    "xlsx": "sheet",
    "xlsm": "sheet",
    "xls": "sheet",
    "csv": "sheet",
    "md": "markdown",
    "markdown": "markdown",
    "txt": "text",
    "png": "image",
    "jpg": "image",
    "jpeg": "image",
    "webp": "image",
    "bmp": "image",
    "tif": "image",
    "tiff": "image",
}


def doc_type(name: str) -> str:
    suffix = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if f".{suffix}" in CODE_SUFFIXES:
        return "code"  # 源码按函数/类切，参数与正文档位不同
    return _KIND_BY_SUFFIX.get(suffix, "text")


def _registry_path(kb_id: str | None = None) -> Path:
    return kb.kb_paths(kb_id)["registry"]


def _upload_dir(kb_id: str | None = None) -> Path:
    path = kb.kb_paths(kb_id)["uploads"]
    path.mkdir(parents=True, exist_ok=True)
    return path


def _read_registry(kb_id: str | None = None) -> list[dict]:
    path = _registry_path(kb_id)
    if not path.exists():
        return []
    try:
        items = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    # 兼容旧版登记表：补齐新增字段，避免界面与筛选遇到 KeyError
    for item in items:
        item.setdefault("type", doc_type(item.get("name", "")))
        item.setdefault("tags", [])
        item.setdefault("modality", "text")
        item.setdefault("size_bytes", 0)
        item.setdefault("pages", 0)
        item.setdefault("parsed", {})
        item.setdefault("strategy", "paragraph")
        if not item.get("hash"):
            item["hash"] = ""
        # 老库没有 doc_key：按文件名补一个，之后改名/更新都会沿用
        if not item.get("doc_key"):
            item["doc_key"] = doc_key_for(item.get("name", ""))
    return items


def _write_registry(items: list[dict], kb_id: str | None = None) -> None:
    path = _registry_path(kb_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _check_size(content: bytes, name: str) -> None:
    limit = MAX_UPLOAD_MB * 1024 * 1024
    if len(content) > limit:
        raise ValueError(
            f"文件过大：{len(content) / 1024 / 1024:.1f} MB，"
            f"上限为 {MAX_UPLOAD_MB:.0f} MB。请拆分后再上传。"
        )
    if not content:
        raise ValueError(f"{name} 是空文件。")


def _notify(progress, stage: str, message: str) -> None:
    """阶段上报：把「到哪一步了」告诉调用方（任务队列用它刷状态）。

    上报失败绝不能影响入库本身 —— 任务中心少一跳进度是可接受的，
    文档没进去是不可接受的。
    """
    if progress is None:
        return
    try:
        progress(stage, message)
    except Exception:
        pass


def _index_document(
    name: str,
    content: bytes,
    previous: dict | None = None,
    kb_id: str | None = None,
    progress=None,
) -> dict:
    """解析并写入向量库，返回登记信息（不负责落盘与登记）。

    kb_id 显式传入时写指定库；不传才用当前库 —— 后台同步/集成写入
    必须传 kb_id，避免依赖全局切换状态。
    """
    _check_size(content, name)
    target = kb_id or kb.active_kb_id()
    kind = doc_type(name)
    # 一个逻辑文档的稳定身份：改名不断链，内容更新版本号 +1
    doc_key = str((previous or {}).get("doc_key") or doc_key_for(name))
    version = int((previous or {}).get("version") or 0) + 1
    created_at = str((previous or {}).get("created_at") or "")

    _notify(progress, "parsing", "解析文本、表格与图片")
    # 传 kb_id 才会把 OCR 过的原图另存进这个库的 assets/images：
    # 识别文本与原图一一对应，引用命中时才能回看「这行字在图里长什么样」
    blocks = load_blocks(name, content, kb_id=target)

    _notify(progress, "chunking", "切片")
    # 不同文档用不同参数：PDF 按标题切、表格按表切、代码按函数切。
    # 用户如果自己在设置里选过策略，以用户的选择为准。
    profile = profile_for(kind)
    strategy = explicit_strategy() or profile["strategy"]
    chunks = chunk_blocks(blocks, strategy=strategy, profile=profile)
    if not chunks:
        raise ValueError("没有从文件中提取到文字。扫描版 PDF 或图片可能需要 OCR。")
    # 父块由 chunker 挂在第一个片段上，取出来后单独落库
    parents = chunks[0].pop("_parents", []) if chunks else []

    # 用内容哈希做 id：同一份文件改名后再传不会产生重复向量
    document_id = hashlib.sha256(content).hexdigest()[:16]

    # 同名文件内容变了：先删掉旧 id 的向量，避免「一份文件两套片段」
    if previous and previous.get("id") and previous["id"] != document_id:
        delete_document_vectors(previous["id"], kb_id=target)
        delete_parents(previous["id"], kb_id=target)
    delete_document_vectors(document_id, kb_id=target)
    delete_parents(document_id, kb_id=target)

    modality = _dominant_modality(blocks)
    indexed_at = datetime.now().strftime("%Y-%m-%d %H:%M")
    _notify(progress, "embedding", f"向量化 {len(chunks)} 个片段")
    count = add_chunks(
        chunks,
        document_id,
        name,
        metadata={
            "doc_type": kind,
            "indexed_at": indexed_at[:10],
            "modality": modality,
            "kb_id": target,
            "doc_key": doc_key,
            "version": version,
            "created_at": created_at or indexed_at,
            "strategy": strategy,
            "profile": f"{profile['size']}/{profile['overlap']}/{profile['max_size']}",
            # 治理维度跟着片段走：部门/项目/密级/状态由标签推导，
            # 检索时才能按「只看财务部的、只看已发布的」收窄范围
            "tags": list((previous or {}).get("tags") or []),
            "folder": str((previous or {}).get("folder") or ""),
        },
        kb_id=target,
        parents=parents,
    )

    return {
        "id": document_id,
        # 逻辑文档 id：内容更新时由 old entry 传下来，改名也不会断开版本链
        "doc_key": doc_key,
        "version": version,
        "created_at": created_at or indexed_at,
        "name": name,
        "chunks": count,
        "parents": len(parents),
        "size": f"{len(content) / 1024:.1f} KB",
        "size_bytes": len(content),
        "pages": len({b.get("page") for b in blocks if b.get("page")}),
        "index": index_fingerprint(),
        "indexed_at": indexed_at,
        "type": kind,
        "modality": modality,
        # 解析摘要：识别出几张表、几处 OCR、几张图的理解结果、几个标题
        "parsed": summarize(blocks),
        "strategy": strategy,
        # 重新索引（换参数 / 改名）不该把用户打好的标签弄丢
        "tags": list((previous or {}).get("tags") or []),
        "hash": hashlib.sha256(content).hexdigest(),
    }


def _dominant_modality(blocks: list[dict]) -> str:
    """文档级模态：有表格/图片理解时如实标出来，方便界面筛选。"""
    kinds = {str(b.get("modality") or "text") for b in blocks}
    for candidate in ("vision", "table", "ocr"):
        if candidate in kinds:
            return candidate
    return "text"


def _store(
    name: str, content: bytes, kb_id: str | None = None, progress=None
) -> dict:
    """去重 / 覆盖判断 + 落盘 + 登记。显式 kb_id 时全程只操作该库。"""
    _check_size(content, name)
    target = kb_id or kb.active_kb_id()

    items = _read_registry(target)
    digest = hashlib.sha256(content).hexdigest()
    current = index_fingerprint()

    same_content = next((x for x in items if x.get("hash") == digest), None)
    if same_content and same_content.get("index") == current:
        return {
            "status": "skipped",
            "entry": same_content,
            "message": (
                f"《{same_content['name']}》内容完全一致，已跳过，未重复向量化。"
            ),
        }

    same_name = next((x for x in items if x["name"] == name), None)
    previous = same_name or same_content

    entry = _index_document(name, content, previous=previous, kb_id=target, progress=progress)

    # 内容被替换前，先把旧版本的文件副本和元数据存下来（只留快照，不动向量）
    if previous and previous.get("id") and previous["id"] != entry["id"]:
        try:
            from src import versions
            versions.record(target, previous, note="更新前版本")
        except Exception:
            # 版本留存失败不能影响导入主流程
            pass

    upload_dir = _upload_dir(target)
    saved_path = upload_dir / f"{entry['id']}_{Path(name).name}"
    saved_path.write_bytes(content)
    entry["path"] = str(saved_path)

    # 同名旧文件、同内容旧文件都不再保留，避免磁盘上留孤儿
    if previous and previous["id"] != entry["id"] and previous.get("path"):
        Path(previous["path"]).unlink(missing_ok=True)

    items = [
        item
        for item in items
        if item["id"] not in {entry["id"], previous["id"] if previous else None}
        and item["name"] != name
    ]
    items.append(entry)
    _write_registry(items, target)

    if previous and previous["id"] != entry["id"]:
        status, message = "updated", f"《{name}》内容已更新，旧索引已替换。"
    elif previous:
        status, message = "reindexed", f"《{name}》已按当前参数重新索引。"
    else:
        status, message = "added", ""

    _after_store(target, entry, status)
    return {"status": status, "entry": entry, "message": message}


def _after_store(kb_id: str, entry: dict, status: str) -> None:
    """导入完成后的知识管理钩子：留版本 + 按需排队生成摘要。

    图谱不再随上传自动构建：用户主动导入/本地构建时才更新，避免把「上传文档」
    误解成「授权抽取甚至外发内容」。辅助功能失败绝不影响导入本身。
    """
    from src import jobs
    from src.config import AUTO_SUMMARY_ENABLED

    try:
        from src import versions
        if status == "reindexed":
            versions.touch_index(kb_id, entry)
        elif status in {"added", "updated"}:
            versions.record(
                kb_id,
                entry,
                note="首次导入" if status == "added" else "内容更新",
            )
    except Exception:
        pass

    if status not in {"added", "updated"} or not jobs.JOBS_ENABLED:
        return
    try:
        if AUTO_SUMMARY_ENABLED:
            jobs.submit(
                "auto_summary",
                {"document_id": entry["id"]},
                kb_id=kb_id,
                title=f"生成摘要：{entry['name']}",
            )
    except Exception:
        pass


def ingest_uploaded_file(uploaded_file, kb_id: str | None = None, progress=None) -> dict:
    """接收带 name / getvalue() 的上传对象（HTTP 上传与后台任务共用）。

    progress(stage, message) 可选：后台任务用它把「解析中 / 切片中 /
    向量化中」写进任务状态，同步上传时传 None 即可。
    """
    result = _store(uploaded_file.name, uploaded_file.getvalue(), kb_id=kb_id, progress=progress)
    entry = result["entry"]
    return {
        "id": entry["id"],
        "chunks": entry["chunks"],
        "name": entry["name"],
        "status": result["status"],
        "message": result["message"],
        "parsed": entry.get("parsed") or {},
        "strategy": entry.get("strategy") or "paragraph",
    }


def ingest_bytes(name: str, content: bytes, kb_id: str | None = None, progress=None) -> dict:
    """直接导入一段字节内容（远程复制、集成写入等无需临时文件的场景）。"""
    result = _store(name, content, kb_id=kb_id, progress=progress)
    entry = result["entry"]
    return {
        "id": entry["id"],
        "chunks": entry["chunks"],
        "name": entry["name"],
        "status": result["status"],
        "message": result["message"],
        "parsed": entry.get("parsed") or {},
        "strategy": entry.get("strategy") or "paragraph",
    }


def ingest_path(file_path: str | Path, kb_id: str | None = None) -> dict:
    """从磁盘路径导入，供命令行使用。原文件会被复制进库目录以便日后重建。"""
    source = Path(file_path).expanduser()
    if not source.exists():
        raise FileNotFoundError(f"找不到文件：{source}")
    if not source.is_file():
        raise ValueError(f"不是文件：{source}")

    result = _store(source.name, source.read_bytes(), kb_id=kb_id)
    entry = result["entry"]
    return {
        "id": entry["id"],
        "chunks": entry["chunks"],
        "name": entry["name"],
        "status": result["status"],
        "message": result["message"],
        "parsed": entry.get("parsed") or {},
        "strategy": entry.get("strategy") or "paragraph",
    }


def list_documents(kb_id: str | None = None) -> list[dict]:
    """按导入时间倒序，最近上传的排前面。"""
    return sorted(
        _read_registry(kb_id),
        key=lambda item: item.get("indexed_at", ""),
        reverse=True,
    )


def current_fingerprint() -> str:
    return index_fingerprint()


# 允许下载的原始文件后缀：注册表里的 path 只认这些，挡住「登记一个 .env 再下载」
_DOWNLOAD_SUFFIXES = {
    ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".csv", ".txt",
    ".md", ".html", ".htm", ".json", ".xml", ".yaml", ".yml", ".log", ".rtf",
    ".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".tif", ".tiff",
}


def _within(path: Path, root: Path) -> bool:
    """path 是否真的在 root 目录内（都先解析成真实路径，防符号链接绕过）。"""
    try:
        real = path.resolve(strict=True)
        base = root.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    return real == base or base in real.parents


def resolve_document_file(document_id: str, kb_id: str | None = None) -> dict:
    """按文档 id 找到磁盘上的原始文件，返回 {path, name, size, mime}。

    安全约束（三条都要过，缺一条就拒绝）：
    1. 只在**登记表**里找 document_id，不接收外部传入的路径；
    2. 真身必须落在该库 uploads 目录内 —— 否则登记表一旦被改成
       `../../etc/passwd` 或绝对路径，这里就成了任意文件读取；
    3. 后缀必须在白名单里，防止把配置/密钥文件登记进来当附件下载。
    """
    target_id = str(document_id or "").strip()
    if not target_id:
        raise FileNotFoundError("文档不存在。")

    # 先查指定库，再退化为全库扫描（跨库检索给的引用里只带 document_id）
    candidates: list[str] = []
    if kb_id:
        candidates.append(kb_id)
    try:
        candidates.extend(
            str(item.get("id"))
            for item in kb.list_all_knowledge_bases()
            if str(item.get("id")) and str(item.get("id")) not in candidates
        )
    except Exception:
        pass
    if not candidates:
        candidates.append(kb.active_kb_id())

    for owner in candidates:
        entry = next(
            (item for item in _read_registry(owner) if item.get("id") == target_id),
            None,
        )
        if not entry:
            continue

        raw_path = str(entry.get("path") or "")
        name = str(entry.get("name") or Path(raw_path).name or f"{target_id}.bin")
        suffix = Path(name).suffix.lower()
        if suffix not in _DOWNLOAD_SUFFIXES:
            raise PermissionError("该文档格式不支持下载。")

        if not raw_path:
            raise FileNotFoundError("原始文件不在本地（可能只导入了解析结果）。")

        path = Path(raw_path)
        if not _within(path, _upload_dir(owner)):
            raise PermissionError("文件路径不在知识库目录内，已拒绝。")

        return {
            "path": str(path.resolve()),
            "name": name,
            "size": path.stat().st_size,
            "mime": _mime_of(suffix),
            "kb_id": owner,
        }

    raise FileNotFoundError("文档不存在或已被删除。")


_MIME_BY_SUFFIX = {
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".json": "application/json",
    ".xml": "application/xml",
    ".yaml": "text/yaml; charset=utf-8",
    ".yml": "text/yaml; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".rtf": "application/rtf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".bmp": "image/bmp",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}


def _mime_of(suffix: str) -> str:
    """一律 octet-stream 兜底：宁可让浏览器下载，也不要在浏览器里直接渲染。"""
    return _MIME_BY_SUFFIX.get(suffix, "application/octet-stream")


def stale_documents() -> list[dict]:
    """索引指纹与当前配置不一致的文档（换了模型或切片参数后会出现）。"""
    current = index_fingerprint()
    return [doc for doc in list_documents() if doc.get("index") != current]


def rebuild_index(full: bool = False, kb_id: str | None = None) -> dict:
    """重建索引。

    full=False（默认）：只重建指纹过期的文档，其余原样保留 —— 加一份文档
    不会导致整个库重算。
    full=True：先清空目标库的集合，再把所有文档重新解析一遍。

    kb_id 显式优先，不传才用当前库（UI/CLI 单库场景）；后台任务一律显式传。
    """
    target_kb = kb_id or kb.active_kb_id()
    documents = list_documents(target_kb)
    if not documents:
        return {"rebuilt": 0, "skipped": 0, "failed": [], "chunks": 0, "full": full}

    if full:
        reset_collection(target_kb)

    current = index_fingerprint()
    rebuilt, skipped, chunks = 0, 0, 0
    failed: list[tuple[str, str]] = []
    updated: list[dict] = []

    for doc in documents:
        if not full and doc.get("index") == current:
            skipped += 1
            updated.append(doc)
            continue

        path = Path(doc.get("path", ""))
        if not path.exists():
            failed.append((doc.get("name", "未知文件"), "原始文件已丢失"))
            updated.append(doc)
            continue
        try:
            entry = _index_document(
                doc.get("name", path.name), path.read_bytes(), previous=doc, kb_id=target_kb
            )
            entry["path"] = str(path)
            try:
                from src import versions
                versions.touch_index(target_kb, entry)
            except Exception:
                pass
            updated.append(entry)
            rebuilt += 1
            chunks += entry["chunks"]
        except Exception as exc:
            failed.append((doc.get("name", path.name), str(exc)))
            updated.append(doc)

    _write_registry(updated, target_kb)
    if full:
        purge_stale_collections(target_kb)
    return {
        "rebuilt": rebuilt,
        "skipped": skipped,
        "failed": failed,
        "chunks": chunks,
        "full": full,
    }


def reindex_document(document_id: str, kb_id: str | None = None) -> dict:
    """只重建一份文档的向量索引（供文档详情面板的「同步」使用）。

    与 rebuild_index(full=False) 的区别：那个按指纹批量重建所有过期文档，
    这里强制重算指定文档，即使指纹一致也重来 —— 用户点「同步」就是要它新鲜。
    路径丢失 / 解析失败都抛异常，由调用方决定怎么提示，绝不静默跳过。
    """
    target_kb = kb_id or kb.active_kb_id()
    items = _read_registry(target_kb)
    doc = next((x for x in items if x["id"] == document_id), None)
    if doc is None:
        raise ValueError(f"文档不存在：{document_id}")
    path = Path(doc.get("path", ""))
    if not path.exists():
        raise FileNotFoundError(f"原始文件已丢失：{path}")
    entry = _index_document(doc["name"], path.read_bytes(), previous=doc, kb_id=target_kb)
    entry["path"] = str(path)
    try:
        from src import versions
        versions.touch_index(target_kb, entry)
    except Exception:
        pass
    _write_registry([entry if x["id"] == document_id else x for x in items], target_kb)
    return entry


def delete_document(document_id: str, kb_id: str | None = None) -> None:
    target_kb = kb_id or kb.active_kb_id()
    items = _read_registry(target_kb)
    target = next((x for x in items if x["id"] == document_id), None)
    delete_document_vectors(document_id, kb_id=target_kb)
    delete_parents(document_id, kb_id=target_kb)
    if target and target.get("path"):
        Path(target["path"]).unlink(missing_ok=True)
    if target:
        # 这份文档 OCR 出来的原图一起清掉，别在 assets 里留孤儿
        try:
            from src import assets_store
            assets_store.purge_document(
                target_kb, list((target.get("parsed") or {}).get("image_ids") or [])
            )
        except Exception:
            pass
    _write_registry([x for x in items if x["id"] != document_id], target_kb)
    if target:
        doc_key = str(target.get("doc_key") or doc_key_for(target.get("name", "")))
        # 历史快照与摘要跟着文档一起走，别在库里留孤儿
        for module, call in (
            ("versions", lambda m: m.purge_document(target_kb, doc_key)),
            ("summaries", lambda m: m.delete(target_kb, "document", document_id)),
            ("kg", lambda m: m.purge_document(target_kb, document_id)),
        ):
            try:
                import importlib
                call(importlib.import_module(f"src.{module}"))
            except Exception:
                pass


# ---------------------------- 文档标签 ----------------------------


def set_document_tags(document_id: str, tags: list[str], kb_id: str | None = None) -> None:
    """给文档打标签（替换式）。标签是纯文本，逗号分隔输入、去重后保存。"""
    cleaned: list[str] = []
    for tag in tags or []:
        name = str(tag).strip()
        if name and name not in cleaned:
            cleaned.append(name)
    if len(cleaned) > 10:
        raise ValueError("一份文档最多 10 个标签。")

    target = kb_id or kb.active_kb_id()
    items = _read_registry(target)
    for item in items:
        if item["id"] == document_id:
            item["tags"] = cleaned
            _write_registry(items, target)
            return
    raise KeyError(f"找不到文档：{document_id}")


def all_tags() -> dict[str, int]:
    """全部标签及其文档数（按数量排序，给左侧导航用）。"""
    counter: dict[str, int] = {}
    for doc in _read_registry():
        for tag in doc.get("tags") or []:
            counter[str(tag)] = counter.get(str(tag), 0) + 1
    return dict(sorted(counter.items(), key=lambda kv: -kv[1]))


def document_ids_by_tags(tags: list[str]) -> list[str]:
    """含任意一个标签的文档 id。检索限范围时把结果转成 document_ids。"""
    wanted = {str(t).strip() for t in (tags or []) if str(t).strip()}
    if not wanted:
        return []
    return [
        doc["id"]
        for doc in _read_registry()
        if wanted & {str(t) for t in (doc.get("tags") or [])}
    ]


def orphan_chunks() -> int:
    """登记表里找不到对应文档的片段。

    上传中途失败、或登记表被手动清空后会留下这类片段：
    界面上看不到文件，但它们仍会被检索到、出现在引用里。
    """
    items = _read_registry()
    expected = sum(int(doc.get("chunks", 0) or 0) for doc in items)
    try:
        total = count_chunks()
    except Exception:
        return 0
    # 数量对得上就不用把全部片段读出来，省一次全量 IO
    if total <= expected:
        return 0

    known = {doc["id"] for doc in items}
    try:
        chunks = all_chunks()
    except Exception:
        return total - expected
    return sum(1 for c in chunks if c["metadata"].get("document_id") not in known)


def purge_orphans(kb_id: str | None = None) -> int:
    """删掉孤立片段，返回删掉的条数。kb_id 不传才用当前库。"""
    target_kb = kb_id or kb.active_kb_id()
    known = {doc["id"] for doc in _read_registry(target_kb)}
    orphans = [
        chunk["id"]
        for chunk in all_chunks(kb_id=target_kb)
        if chunk["metadata"].get("document_id") not in known
    ]
    if orphans:
        delete_chunks(orphans, kb_id=target_kb)
    return len(orphans)
