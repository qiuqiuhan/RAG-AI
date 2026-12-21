"""数据备份与恢复：统一入口 + 清单 + 完整性校验 + 恢复演练。

`deploy/backup.sh` 已经能做 Docker 部署下 PG + data 卷的备份，但恢复全靠
手工拼命令，而且没有校验——一个截断的 tar 包直到恢复时才发现就晚了。
本模块补的是**平台无关**的一套（单机 SQLite 部署也能用）：

* `create()`：把整个 `DATA_DIR`（SQLite、向量库、上传文件、日志、评估批次）
  打成 `.tar.gz`，同时写一份 `manifest.json`（文件数、字节数、sha256、时间）。
* `verify()`：解包前校验归档 sha256 与 manifest 一致，防止「备份成功但坏了」。
* `restore()`：校验通过后先备份当前数据（可关），再解包覆盖；支持 `dry_run`
  只做校验与列出将覆盖什么，不真正写盘——这就是恢复演练。
* `list_backups()` / `prune()`：按保留份数清理。

设计取舍：
* 备份的是**整个 data 目录**，不做表级导出。RAG 的正确性依赖 SQLite 与
  Chroma 目录的一致性，分开备份恢复了也对不上。
* 生产 Docker/PG 部署请继续用 `deploy/backup.sh` 做 PG 一致性快照；
  本模块的 `create()` 在 PG 模式下只打数据卷，并提示需要单独 pg_dump。
* 恢复是破坏性操作：`restore()` 默认强制先做一次 `create(kind='pre-restore')`。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import tarfile
import tempfile
import time
from datetime import datetime
from pathlib import Path

from src.config import (
    BACKUP_BEFORE_RESTORE,
    BACKUP_DIR,
    BACKUP_KEEP,
    DATA_DIR,
    DATABASE_URL,
    ENV_FILE,
)

MANIFEST = "manifest.json"
_PREFIX = "myrag-"
log = logging.getLogger("myrag.backup")


def _stamp() -> str:
    # 秒级时间戳在「连续两次备份 / 恢复自动生成 pre-restore 快照」时会撞车，
    # 后一份直接覆盖前一份的归档与清单（id 相同）。补 4 位毫秒段保证唯一。
    return datetime.now().strftime("%Y%m%d-%H%M%S-") + f"{datetime.now().microsecond // 100:04d}"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _dir_stats(root: Path) -> tuple[int, int]:
    files = size = 0
    for path in root.rglob("*"):
        if path.is_file():
            files += 1
            size += path.stat().st_size
    return files, size


def _target_dir() -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    return BACKUP_DIR


def _read_runtime_meta() -> dict:
    """采集「这份备份属于哪个 schema / 哪套解析配置」，供异机恢复比对。

    全部 best-effort：备份本身不能因为某个诊断接口报错而失败，取不到就留空，
    在 manifest 里如实标注。
    """
    meta = {
        "schema_version": None,
        "index_fingerprint": None,
        "index_fingerprint_fields": {},
        "collection_names": [],
    }
    try:
        from src import db as dbmod
        from src import migrations

        meta["schema_version"] = migrations.current_version(dbmod.database())
    except Exception:
        pass
    try:
        from src import vector_store as vs

        meta["index_fingerprint"] = vs.index_fingerprint()
        meta["index_fingerprint_fields"] = vs.index_fingerprint_fields()
        # 集合名附带指纹，恢复后据此判断索引是否还适用于当前配置
        try:
            from src import kb as kbmod

            for item in kbmod.list_all_knowledge_bases():
                kb_id = item.get("id") if isinstance(item, dict) else None
                if kb_id:
                    meta["collection_names"].append(vs.collection_name(kb_id))
        except Exception:
            pass
    except Exception:
        pass
    return meta


def create(kind: str = "manual", note: str = "") -> dict:
    """打一份备份，返回带 `id` / `path` / `sha256` 的清单。

    `kind` 用于区分 `manual` / `pre-restore` / `scheduled`，仅作标记。
    """
    if not DATA_DIR.exists():
        raise RuntimeError(f"数据目录不存在：{DATA_DIR}")
    stamp = _stamp()
    backup_id = f"{stamp}-{kind}"
    archive = _target_dir() / f"{_PREFIX}{backup_id}.tar.gz"
    files, size = _dir_stats(DATA_DIR)

    runtime = _read_runtime_meta()

    tmp = archive.with_suffix(".tmp")
    with tarfile.open(tmp, "w:gz") as tar:
        tar.add(DATA_DIR, arcname="data")
        # .env 在项目根、DATA_DIR 之外；异机恢复需要它才能连同一个库 / 同一套模型。
        # 单列到 config/ 下，恢复时由 restore(config_env=...) 显式决定是否落盘，
        # 避免默认覆盖目标机器已有的密钥配置。
        if ENV_FILE.exists():
            tar.add(ENV_FILE, arcname="config/.env")
    digest = _sha256(tmp)
    tmp.replace(archive)

    manifest = {
        "id": backup_id,
        "kind": kind,
        "note": note[:200],
        "created": time.time(),
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": str(DATA_DIR),
        "files": files,
        "size_bytes": size,
        "archive_bytes": archive.stat().st_size,
        "sha256": digest,
        "database_backend": "postgres" if DATABASE_URL else "sqlite",
        "needs_pg_dump": bool(DATABASE_URL),
        # 迁移体系的版本锚点：恢复时据此判断「旧库升级 / 跨代码版本」
        "schema_version": runtime["schema_version"],
        "index_fingerprint": runtime["index_fingerprint"],
        "index_fingerprint_fields": runtime["index_fingerprint_fields"],
        "collection_names": runtime["collection_names"],
        "has_config_env": ENV_FILE.exists(),
        "migration_format": 1,
    }
    _manifest_path(archive).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest


def _manifest_path(archive: Path) -> Path:
    # myrag-xxx.tar.gz → myrag-xxx.manifest.json
    return archive.with_name(archive.name[:-len(".tar.gz")] + ".manifest.json")


def find(backup_id: str) -> tuple[Path, Path]:
    """按 id 定位归档与清单，找不到抛 FileNotFoundError。"""
    for archive in _target_dir().glob(f"{_PREFIX}{backup_id}.tar.gz"):
        manifest = _manifest_path(archive)
        if manifest.exists():
            return archive, manifest
    raise FileNotFoundError(f"找不到备份：{backup_id}")


def verify(backup_id: str) -> dict:
    """校验备份：归档 sha256 与 manifest 一致 + tar 结构完整。

    返回 `ok`、`details`。不写任何数据，恢复演练的第一步。
    """
    archive, manifest_path = find(backup_id)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    actual = _sha256(archive)
    ok = actual == manifest.get("sha256")
    details = ["归档 sha256 一致" if ok else "归档 sha256 不匹配（文件可能损坏或被改动）"]
    if ok:
        try:
            with tarfile.open(archive, "r:gz") as tar:
                names = tar.getnames()
                has_root = any(name == "data" or name.startswith("data/") for name in names)
                ok = has_root
                details.append(f"tar 结构完整（{len(names)} 项，含 data 根：{has_root}）")
        except (tarfile.TarError, OSError) as exc:
            ok = False
            details.append(f"tar 无法读取：{type(exc).__name__}: {exc}")
    compat = _compatibility(manifest)
    if compat["level"] == "newer":
        details.append(compat["message"])
    elif compat["level"] == "older":
        details.append(compat["message"])
    else:
        details.append(compat["message"])
    return {
        "ok": ok,
        "id": backup_id,
        "archive": str(archive),
        "manifest": manifest,
        "compatibility": compat,
        "details": details,
    }


def _compatibility(manifest: dict) -> dict:
    """比对备份的 schema 版本与当前代码，给出升级/回滚提示。

    - newer：备份来自更高版本代码，当前代码可能读不懂其表结构 —— 恢复要谨慎。
    - older：旧库，恢复后需要跑迁移升级到当前版本。
    - same：版本一致。
    """
    try:
        from src import migrations

        current = migrations.LATEST_VERSION
    except Exception:
        current = None
    backup_v = manifest.get("schema_version")
    if current is None or backup_v is None:
        return {
            "level": "unknown",
            "backup_version": backup_v,
            "code_version": current,
            "message": "无法比对 schema 版本（旧备份缺少该字段或迁移模块不可用）",
        }
    try:
        backup_v = int(backup_v)
    except (TypeError, ValueError):
        return {
            "level": "unknown", "backup_version": backup_v, "code_version": current,
            "message": "备份 schema_version 非法，无法比对",
        }
    if backup_v > current:
        return {
            "level": "newer", "backup_version": backup_v, "code_version": current,
            "message": f"备份 schema v{backup_v} 高于当前代码 v{current}；请先升级程序，"
                       "否则恢复后可能因缺少字段而报错",
        }
    if backup_v < current:
        return {
            "level": "older", "backup_version": backup_v, "code_version": current,
            "message": f"备份 schema v{backup_v} 低于当前代码 v{current}；"
                       "恢复后将自动执行版本迁移升级",
        }
    return {
        "level": "same", "backup_version": backup_v, "code_version": current,
        "message": f"schema 版本一致（v{current}）",
    }


def list_backups(limit: int = 30) -> list[dict]:
    """列出可用备份，按创建时间倒序。"""
    items = []
    for manifest_path in sorted(_target_dir().glob(f"{_PREFIX}*.manifest.json"), reverse=True):
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        payload["verified"] = None
        payload["archive"] = str(_manifest_path_to_archive(manifest_path))
        items.append(payload)
    items.sort(key=lambda item: float(item.get("created") or 0), reverse=True)
    return items[:limit]


def _manifest_path_to_archive(manifest_path: Path) -> Path:
    stem = manifest_path.name[:-len(".manifest.json")]
    return manifest_path.with_name(stem + ".tar.gz")


def prune(keep: int | None = None) -> list[str]:
    """按保留份数清理旧备份，返回被删的 id 列表。"""
    keep = BACKUP_KEEP if keep is None else keep
    if keep <= 0:
        return []
    items = list_backups(limit=10000)
    removed = []
    for item in items[keep:]:
        backup_id = str(item.get("id") or "")
        try:
            archive, manifest = find(backup_id)
            archive.unlink(missing_ok=True)
            manifest.unlink(missing_ok=True)
            removed.append(backup_id)
        except FileNotFoundError:
            continue
    return removed


def _close_local_handles() -> None:
    """释放本进程持有的 SQLite / Chroma 句柄，避免恢复时占用文件（Windows 必须）。

    Chroma 的向量文件是内存映射的（data_level0.bin 等），只要 PersistentClient 还活着，
    Windows 上移动/删除这些文件就会报 WinError 1224。所以必须在搬文件**之前**
    先 drop_all_cache() 丢弃集合引用与客户端；SQLite 句柄随后统一关闭。
    """
    # 注意顺序：先 import 全部模块（import 本身可能触发 db / chroma 连接），最后统一关闭，
    # 否则先关再 import 会把连接又打开，导致 Windows 上文件仍被占用。
    modules = []
    for module_name in ("cache", "jobs", "db", "vector_store"):
        try:
            modules.append(__import__(f"src.{module_name}", fromlist=["x"]))
        except Exception:
            continue
    # Chroma 客户端必须先丢，释放内存映射文件
    try:
        from src.vector_store import drop_all_cache

        cleared = drop_all_cache()
        log.info("恢复前丢弃向量客户端：%s 个集合", cleared)
    except Exception as exc:
        log.warning("恢复前丢弃向量客户端失败：%s", exc)
    for module in modules:
        try:
            singleton = getattr(module, "_DB", None)
            if hasattr(singleton, "close"):
                singleton.close()
            for attr in ("_CONN", "_conn"):
                value = getattr(module, attr, None)
                if hasattr(value, "close"):
                    value.close()
        except Exception:
            continue


def _remove_path(path: Path) -> bool:
    """删文件/目录；Windows 偶发句柄占用时给短暂重试。返回是否删干净。"""
    for attempt in range(6):
        try:
            if path.is_dir():
                shutil.rmtree(path)
            elif path.exists():
                path.unlink()
            return not path.exists()
        except (PermissionError, OSError):
            if attempt == 5:
                return not path.exists()
            time.sleep(0.15 * (attempt + 1))
    return not path.exists()


def _move_into(source: Path, dest: Path) -> None:
    """把 source 移到 dest，覆盖已存在的目标。

    Windows 上 `shutil.move` 遇同名目标会先 rename、失败后回退 copy2；若目标
    是被内存映射的 sidecar 文件（*.db-shm / *.wal），copy2 会报 WinError 1224。
    这里先把目标彻底删除（重试），再 move，避免走 copy2 分支。
    """
    if dest.exists() or dest.is_dir():
        _remove_path(dest)
    shutil.move(str(source), str(dest))


def _safe_target(name: str) -> bool:
    """只解包白名单路径（data/ 与 config/.env），防目录穿越。"""
    normalized = name.replace("\\", "/").lstrip("./")
    if normalized == "data" or normalized.startswith("data/"):
        return True
    # .env 是唯一允许落到项目根的配置文件，路径必须精确匹配
    return normalized == "config/.env"


def restore(
    backup_id: str,
    dry_run: bool = False,
    keep: int | None = None,
    *,
    config_env: bool = False,
    run_migrations: bool = True,
    allow_newer: bool = False,
    rollback: bool = False,
) -> dict:
    """恢复备份（完整恢复 / 异机恢复 / 回滚的统一入口）。

    流程：校验 + 版本兼容判断 → （默认）先备份当前数据 → 解包到临时目录 →
    覆盖 DATA_DIR → 清向量句柄 → 自动跑 schema 迁移把旧库升到当前版本。

    关键字参数（默认值保证旧调用不变）：
      - config_env：是否把归档里的 `config/.env` 覆盖到项目根 `.env`。异机恢复
        需要它才能连同一个数据库 / 同一套模型；默认 False 以免覆盖目标机密钥。
      - run_migrations：恢复后是否执行版本迁移（默认 True），这是「旧版本升级」
        与「异机恢复」能闭环的关键 —— 旧备份落盘后自动补列 / 导入遗留数据。
      - allow_newer：备份 schema 高于当前代码时默认拒绝；确认要降级读取才开启。
      - rollback：标记为「回滚操作」，仅供审计语义，行为同普通恢复（恢复的是
        目标备份本身）。回滚到恢复前快照，直接恢复 listing 里的 pre-restore 备份。
    """
    report = verify(backup_id)
    if not report["ok"]:
        return {"ok": False, "id": backup_id, "error": "校验失败", "details": report["details"]}

    compat = report.get("compatibility") or {}
    if compat.get("level") == "newer" and not allow_newer:
        return {
            "ok": False,
            "id": backup_id,
            "error": "schema 版本高于当前代码，已拒绝恢复",
            "compatibility": compat,
            "hint": "先升级程序到匹配版本；确需降级读取请传 allow_newer=True",
        }

    archive, _ = find(backup_id)
    if dry_run:
        return {
            "ok": True,
            "id": backup_id,
            "dry_run": True,
            "would_restore_files": int(report["manifest"].get("files") or 0),
            "compatibility": compat,
            "would_restore_config_env": bool(config_env and report["manifest"].get("has_config_env")),
            "would_run_migrations": bool(run_migrations),
            "details": report["details"],
            "warning": "演练模式：未写入任何数据",
        }

    pre = None
    if BACKUP_BEFORE_RESTORE:
        pre = create(kind="pre-restore", note=f"恢复 {backup_id} 前的自动快照")

    # Windows 上 SQLite 连接持有文件句柄会导致覆盖失败；先把已知的连接关掉。
    # 多副本部署应在停止服务后恢复，这里只处理本进程内的句柄。
    _close_local_handles()

    staging = Path(tempfile.mkdtemp(prefix="myrag-restore-", dir=str(DATA_DIR.parent)))
    config_env_restored = False
    try:
        with tarfile.open(archive, "r:gz") as tar:
            members = [member for member in tar.getmembers() if _safe_target(member.name)]
            tar.extractall(staging, members=members)
        source = staging / "data"
        if not source.exists():
            return {"ok": False, "id": backup_id, "error": "归档缺少 data 目录"}
        # 覆盖：先清旧内容再搬入（保留 DATA_DIR 目录本身）。
        # 再关一次句柄：解包/校验过程中若有惰性连接被重新打开，这里统一清掉。
        _close_local_handles()
        for child in list(DATA_DIR.iterdir()):
            _remove_path(child)
        for child in source.iterdir():
            _move_into(child, DATA_DIR / child.name)

        # 异机恢复：把归档里的 .env 落盘到项目根，覆盖前先留一份 .bak。
        env_in_tar = staging / "config" / ".env"
        if config_env and env_in_tar.exists():
            try:
                if ENV_FILE.exists():
                    shutil.copy2(ENV_FILE, str(ENV_FILE) + ".bak")
                ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(env_in_tar, ENV_FILE)
                config_env_restored = True
            except OSError as exc:
                log.warning("恢复 config/.env 失败：%s", exc)

        # 恢复后清理失效的向量集合引用：磁盘已被整目录替换，
        # 内存里的 Chroma 句柄还指向旧文件，必须全部丢弃重新打开。
        try:
            from src.vector_store import drop_all_cache

            cleared = drop_all_cache()
            log.info("恢复后清理向量缓存：%s 个集合", cleared)
        except Exception as exc:
            log.warning("恢复后清理向量缓存失败：%s", exc)
    except (tarfile.TarError, OSError) as exc:
        log.warning("恢复解包失败：%s: %s", type(exc).__name__, exc)
        return {"ok": False, "id": backup_id, "error": f"恢复失败：{type(exc).__name__}: {exc}"}
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    # 旧备份落盘后自动升级到当前 schema（v1 legacy 导入 + 后续补列）。
    migration_report = None
    if run_migrations:
        try:
            from src import db as dbmod
            from src import migrations

            dbmod.reset()  # 关掉旧句柄，重新指向恢复后的数据目录
            migration_report = migrations.ensure_current(dbmod.database())
        except Exception as exc:
            # 迁移失败不谎报成功：数据已恢复，但 schema 未就绪，必须让调用方知道。
            log.exception("恢复后迁移失败")
            return {
                "ok": False,
                "id": backup_id,
                "error": f"数据已恢复，但 schema 迁移失败：{type(exc).__name__}: {exc}",
                "restored_files": int(report["manifest"].get("files") or 0),
                "migration_report": migration_report,
                "hint": "检查 data/platform.db 后用 CLI 迁移命令重试，或从 pre-restore 快照回滚",
            }

    removed = prune(keep)
    return {
        "ok": True,
        "id": backup_id,
        "restored_files": int(report["manifest"].get("files") or 0),
        "pre_restore_backup": pre.get("id") if pre else None,
        "config_env_restored": config_env_restored,
        "schema_version": (migration_report or {}).get("to"),
        "migration_steps": len((migration_report or {}).get("steps") or []),
        "compatibility": compat,
        "rollback": bool(rollback),
        "pruned": removed,
    }


def stats() -> dict:
    """给管理界面/API 的一行概览。"""
    items = list_backups(limit=10000)
    total_bytes = sum(int(item.get("archive_bytes") or 0) for item in items)
    return {
        "dir": str(BACKUP_DIR),
        "count": len(items),
        "total_mb": round(total_bytes / 1024 / 1024, 1),
        "keep": BACKUP_KEEP,
        "last": items[0] if items else None,
    }
