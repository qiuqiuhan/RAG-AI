"""内容源基类：把「企业系统里的文件」变成「知识库里的文档」。

和 IM 入口的区别：IM（企业微信/钉钉/飞书）是**问答出口** —— 员工提问、我们回答。
这里解决的是**内容入口** —— 把企业云盘、Wiki、代码仓库里的文档拉进来。

一个源只要实现两件事：

* ``collect()``  列出「有哪些文档、各自的 id / 标题 / 修改时间」
* ``fetch(item)`` 取某一份的字节内容

剩下的事（增量判断、去重、落库、失败隔离、水位、删除传播）都在 ``sync_source``
里统一处理，新增一个源不需要再碰集成入口的四处分发。

**增量的判断依据**是每份文档的「指纹」= 修改时间 + 大小。指纹没变就整份跳过，
连下载都省掉 —— 飞书导出一次要排队几十秒，靠内容哈希去重是不够的。
"""

from __future__ import annotations

import base64
import time
from dataclasses import dataclass, field

from src.config import INTEGRATIONS_SYNC_MAX
from src.integrations import sink, store

# 记录每份文档指纹的上限：企业盘几十万文件时，状态文件不能无限涨
_STATE_MAX_ITEMS = 5000

# 一次同步里，同一份文件最多重试几次（云盘偶发 5xx 很常见）
_FETCH_RETRIES = 2


class SourceError(RuntimeError):
    """源不可用 / 配置不完整 / 接口返回错误。消息直接展示给用户。"""


@dataclass
class Item:
    """一条待入库的文档。"""

    id: str                      # 源端唯一 id（文件 token / fileid / path / pageId）
    title: str                   # 展示与文档名用
    filename: str                # 目标文件名（含扩展名）
    updated: str = ""            # 源端修改时间（字符串，可比大小即可）
    size: int = 0                # 字节数，仅用于增量指纹
    kind: str = ""               # file / docx / sheet / page / md ... 具体源自己用
    url: str = ""                # 回源链接，写进文档头方便溯源
    extra: dict = field(default_factory=dict)

    def fingerprint(self) -> str:
        # rev 是给没有修改时间的源（Git 用 commit sha）留的兜底位
        rev = str(self.extra.get("rev") or "")
        return f"{self.updated}|{self.size}|{rev}"


class Source:
    """内容源基类。子类只需实现 collect / fetch。"""

    name = ""                                   # 与 store.CATALOG 的键一致
    label = ""
    required: tuple[str, ...] = ()              # 必填字段（缺一个就算未配置）
    doc_prefix = ""                             # 文档名前缀，如「飞书」
    # 每种源自己的扩展名白名单（库里只存能解析的格式）
    # 刻意**不收图片**：云盘/钉盘/仓库里的图片绝大多数是截图、封面、图标，
    # 拉进来只会挤占向量库并给检索添噪声；真要图片知识，走「上传 + OCR」更可控。
    extensions: tuple[str, ...] = (
        ".pdf", ".docx", ".docm", ".doc", ".pptx", ".pptm", ".ppt",
        ".xlsx", ".xlsm", ".xls", ".csv", ".txt", ".md", ".markdown",
        ".rst", ".adoc", ".html", ".htm",
    )

    # ---------------------------- 配置读取 ----------------------------

    def cfg(self) -> dict:
        return store.section(self.name)

    def value(self, key: str, default: str = "") -> str:
        """密钥优先环境变量，普通字段回落配置文件（见 store.secret）。"""
        return str(store.secret(self.name, key) or default or "").strip()

    def need(self, *keys: str) -> list[str]:
        """取必填字段；缺任何一个都抛 SourceError，消息里点名缺什么。"""
        values, missing = [], []
        for key in keys or self.required:
            value = self.value(key)
            if not value:
                missing.append(key)
            values.append(value)
        if missing:
            raise SourceError(
                f"{self.label or self.name} 缺少配置：{'、'.join(missing)}"
            )
        return values

    def missing(self) -> list[str]:
        """还差哪些必填字段（没配的字段名，不是全部必填项）。"""
        return [key for key in self.required if not self.value(key)]

    def configured(self) -> bool:
        return not self.missing()

    def target_kb(self) -> str:
        return self.value("kb_id")

    def tags(self) -> list[str]:
        raw = self.cfg().get("tags") or []
        if isinstance(raw, str):
            raw = [item for item in raw.replace("，", ",").split(",")]
        return [str(item).strip() for item in raw if str(item).strip()]

    def accept(self, filename: str) -> bool:
        lowered = str(filename or "").lower()
        return any(lowered.endswith(ext) for ext in self.extensions)

    # ---------------------------- 子类实现 ----------------------------

    def collect(self) -> list[Item]:
        raise NotImplementedError

    def fetch(self, item: Item) -> bytes:
        raise NotImplementedError

    def probe(self) -> dict:
        """连通性测试默认实现：能列出一份就算通。"""
        items = self.collect()
        return {
            "ok": True,
            "count": len(items),
            "sample": [{"title": item.title, "updated": item.updated} for item in items[:5]],
        }

    # ---------------------------- 工具 ----------------------------

    def document_body(self, item: Item, data: bytes) -> bytes:
        """Markdown 类源加一段来源头；二进制文档原样返回。

        为什么只给文本加头：docx/pdf 加前缀会被解析器判成损坏文件。
        """
        if not item.filename.lower().endswith((".md", ".markdown", ".txt")):
            return data

        meta = (
            f"> 来源：{self.label or self.name}"
            + (f" · {item.url}" if item.url else "")
            + (f" · 更新于 {item.updated}" if item.updated else "")
        )
        text = data.decode("utf-8", "replace")
        if text.lstrip().startswith("# "):
            # 自带一级标题（Confluence 页面转出来就是这样）：把来源行插在标题下面
            lines = text.splitlines()
            return "\n".join([lines[0], "", meta, *lines[1:]]).encode("utf-8")
        return f"# {item.title}\n\n{meta}\n\n{text}".encode("utf-8")


# ---------------------------- 通用同步流程 ----------------------------


def _state_of(name: str) -> dict:
    return dict((store.read_state().get("sources") or {}).get(name) or {})


def _save_state(name: str, seen: dict, extra: dict | None = None) -> None:
    sources = dict(store.read_state().get("sources") or {})
    if len(seen) > _STATE_MAX_ITEMS:
        # 只保留最近更新的若干条，避免状态文件无界增长
        ordered = sorted(seen.items(), key=lambda kv: str(kv[1].get("updated") or ""), reverse=True)
        seen = dict(ordered[:_STATE_MAX_ITEMS - 1000])
    row = dict(sources.get(name) or {})
    row.update({"items": seen, "last_sync": time.strftime("%Y-%m-%d %H:%M:%S")})
    row.update(extra or {})
    sources[name] = row
    store.patch_state({"sources": sources})


def sync_source(name: str, dry_run: bool = True, limit: int | None = None, only_id: str = "") -> dict:
    """拉一个源并入库。**绝不抛异常**：失败也返回结构化结果并记流水。

    ``only_id`` 指定时只处理这一条（界面里「这只同步这一个」），并且**跳过滤指纹判断**
    —— 用户手动点单条，多半就是想重拉一次。
    """
    from src.integrations.sources import get

    source = get(name)
    if source is None:
        return {"ok": False, "error": f"未知的内容源：{name}"}
    if not source.configured():
        return {
            "ok": False,
            "error": f"{source.label or name} 尚未配置：缺 {'、'.join(source.missing())}",
        }

    cfg = source.cfg()
    cap = max(1, int(limit or cfg.get("max_items") or INTEGRATIONS_SYNC_MAX))

    try:
        items = source.collect()
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        store.mark_run(name, ok=False, detail=detail)
        store.log_event(f"{name}_sync", ok=False, detail=detail)
        return {"ok": False, "error": detail}

    state = _state_of(name)
    seen: dict[str, dict] = dict(state.get("items") or {})

    if only_id:
        picked = [item for item in items if item.id == only_id]
        if not picked:
            return {"ok": False, "error": f"源端找不到这一条（id={only_id}），可能已被删除或改名"}
        # 单条手动同步：不按指纹过滤，也不受 limit 限制
        pending = picked[:1]
        skipped = 0
    else:
        # 先按指纹过滤掉没变化的，再截断 —— 否则一批老文件能把名额占满，新文件永远轮不上
        changed = [item for item in items if (seen.get(item.id) or {}).get("fp") != item.fingerprint()]
        changed.sort(key=lambda item: str(item.updated or ""))
        pending = changed[:cap]
        skipped = len(items) - len(changed)

    applied: list[dict] = []
    failed: list[dict] = []

    for item in pending:
        if not source.accept(item.filename):
            skipped += 1
            continue
        if dry_run:
            applied.append({
                "id": item.id, "title": item.title, "name": item.filename,
                "status": "dry_run", "updated": item.updated,
            })
            continue

        data: bytes | None = None
        error = ""
        for attempt in range(_FETCH_RETRIES + 1):
            try:
                data = source.fetch(item)
                break
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                if attempt < _FETCH_RETRIES:
                    time.sleep(0.8 * (attempt + 1))
        if not data:
            failed.append({"id": item.id, "title": item.title, "error": error or "内容为空"})
            continue

        try:
            result = sink.write_document(
                item.filename,
                source.document_body(item, data),
                kb_id=source.target_kb(),
                tags=source.tags(),
                source=name,
            )
        except Exception as exc:
            failed.append({"id": item.id, "title": item.title, "error": f"{type(exc).__name__}: {exc}"})
            continue

        seen[item.id] = {
            "fp": item.fingerprint(),
            "name": item.filename,
            "updated": item.updated,
            "document_id": result.get("document_id") or "",
            "status": result.get("status") or "",
        }
        applied.append({
            "id": item.id,
            "title": item.title,
            "name": item.filename,
            "status": result.get("status"),
            "chunks": result.get("chunks"),
        })

    removed: list[str] = []
    if not dry_run and bool(cfg.get("remove_missing")):
        alive = {item.id for item in items}
        for missing in [key for key in seen if key not in alive]:
            document_id = str((seen.get(missing) or {}).get("document_id") or "")
            if not document_id:
                seen.pop(missing, None)
                continue
            try:
                from src import ingest

                ingest.delete_document(document_id, kb_id=source.target_kb())
                removed.append(str((seen.get(missing) or {}).get("name") or missing))
                seen.pop(missing, None)
            except Exception as exc:
                failed.append({"id": missing, "title": "删除源端已移除的文档", "error": str(exc)})

    if not dry_run:
        _save_state(name, seen)
        detail = f"入库 {len(applied)}，跳过 {skipped}，失败 {len(failed)}" + (
            f"，删除 {len(removed)}" if removed else ""
        )
        store.mark_run(name, ok=not failed, detail=detail, total=len(items))
        store.log_event(
            f"{name}_sync",
            ok=not failed,
            detail=detail,
            source=name,
            kb_id=source.target_kb(),
        )

    return {
        "ok": True,
        "source": name,
        "dry_run": dry_run,
        "total": len(items),
        "pending": len(pending),
        "applied": applied,
        "skipped": skipped,
        "failed": failed,
        "removed": removed,
    }


def basic_auth(user: str, token: str) -> str:
    """Confluence / GitLab 用的 Basic 头。"""
    raw = f"{user}:{token}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def format_ts(value) -> str:
    """把各家五花八门的时间写法统一成 'YYYY-MM-DD HH:MM:SS'。

    企业微信给秒、钉钉给毫秒、飞书给秒、Confluence 给 ISO 串、Git 给 ISO 串。
    统一成同一种格式，增量指纹才可比、排序才有意义、写进文档头也好看。
    """
    if value in (None, "", 0, "0"):
        return ""
    text = str(value).strip()
    try:
        number = float(text)
    except (TypeError, ValueError):
        number = 0.0
    if number:
        if number > 1e11:      # 毫秒
            number /= 1000.0
        try:
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(number))
        except (OverflowError, OSError, ValueError):
            return ""
    # ISO 8601：2026-12-23T10:11:12Z / 2026-12-23T10:11:12+08:00
    cleaned = text.replace("T", " ").replace("Z", "").strip()
    cleaned = cleaned.split("+")[0].split(".")[0].strip()
    return cleaned[:19] if len(cleaned) >= 19 else cleaned