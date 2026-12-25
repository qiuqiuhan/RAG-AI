"""企业内容源注册表。

加一个新源只需要三步：写一个 ``Source`` 子类 → 在 ``_BUILDERS`` 里登记 →
在 ``store.CATALOG`` 里补配置项。集成入口（catalog / status / test / sync）
都是按注册表分发的，不用再去改四处分支。

**懒加载**：适配器模块在第一次用到时才 import。这样即使某个源依赖被卸了，
也只会让那一个源报错，不会把整个服务启动带崩。
"""

from __future__ import annotations

import importlib

from src.integrations.sources.base import Item, Source, SourceError, format_ts, sync_source

__all__ = [
    "Item",
    "Source",
    "SourceError",
    "format_ts",
    "sync_source",
    "get",
    "names",
    "catalog_rows",
    "status",
    "test",
    "sync",
]

# 名字 → (模块路径, 类名)。顺序即界面展示顺序：先 IM 云盘，再 Wiki，最后代码库
_BUILDERS: dict[str, tuple[str, str]] = {
    "feishu_docs": ("src.integrations.sources.feishu_docs", "FeishuDocsSource"),
    "wecom_drive": ("src.integrations.sources.wecom_drive", "WecomDriveSource"),
    "dingtalk_drive": ("src.integrations.sources.dingtalk_drive", "DingtalkDriveSource"),
    "confluence": ("src.integrations.sources.confluence", "ConfluenceSource"),
    "git_repo": ("src.integrations.sources.git_repo", "GitRepoSource"),
}

_CACHE: dict[str, Source] = {}


def get(name: str) -> Source | None:
    """取一个源实例（单例）。未知名字返回 None，不抛。"""
    key = str(name or "").strip()
    spec = _BUILDERS.get(key)
    if not spec:
        return None
    if key not in _CACHE:
        module = importlib.import_module(spec[0])
        _CACHE[key] = getattr(module, spec[1])()
    return _CACHE[key]


def names() -> tuple[str, ...]:
    return tuple(_BUILDERS)


def catalog_rows() -> list[dict]:
    """给配置界面用的元信息：每个源要填什么、支持哪些格式。"""
    rows = []
    for name in _BUILDERS:
        source = get(name)
        rows.append(
            {
                "name": name,
                "label": source.label,
                "required": list(source.required),
                "doc_prefix": source.doc_prefix,
                "extensions": list(source.extensions),
                "configured": source.configured(),
            }
        )
    return rows


def status() -> dict:
    """每个源的运行态：配没配好、上次跑了什么、上次成功与否。"""
    from src.integrations import store as store_mod

    out: dict = {}
    for name in _BUILDERS:
        try:
            source = get(name)
            row = {
                "configured": source.configured(),
                "label": source.label,
                "required": list(source.required),
            }
            state = (store_mod.read_state().get("sections") or {}).get(name) or {}
            if state:
                row["last_run"] = state.get("last_run")
                row["ok"] = state.get("ok")
                row["detail"] = state.get("detail")
            source_state = (store_mod.read_state().get("sources") or {}).get(name) or {}
            if source_state:
                row["last_sync"] = source_state.get("last_sync")
                row["tracked"] = len(source_state.get("items") or {})
            out[name] = row
        except Exception as exc:
            out[name] = {"configured": False, "label": name, "error": f"{type(exc).__name__}: {exc}"}
    return out


def test(name: str) -> dict:
    """连通性测试：真的去列一次，返回能看见几份文档。"""
    from src.integrations import store as store_mod

    source = get(name)
    if source is None:
        return {"ok": False, "error": f"未知的内容源：{name}"}
    if not source.configured():
        return {
            "ok": False,
            "error": f"{source.label} 尚未配置：缺 {'、'.join(source.missing())}",
        }
    try:
        result = source.probe()
        store_mod.mark_run(name, ok=True, detail=f"连通正常，可见 {result.get('count', 0)} 份")
        return {"ok": True, **result}
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        store_mod.mark_run(name, ok=False, detail=detail[:300])
        store_mod.log_event(f"{name}_test", ok=False, detail=detail[:300])
        return {"ok": False, "error": detail}


def sync(name: str, dry_run: bool = True, limit: int | None = None, only_id: str = "") -> dict:
    return sync_source(name, dry_run=dry_run, limit=limit, only_id=only_id)