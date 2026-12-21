"""数据库与迁移体系测试：版本迁移 / schema_version / 静默失败 / 解析指纹 /
索引导入导出 / 完整备份 / 异机恢复 / 回滚。

跑在临时数据目录上（MYRAG_DATA_DIR），不污染真实知识库。embedding 用假模型
注入（返回固定向量），避免下载 100MB 权重；这里测的是治理契约，不是检索质量。

用法：
    .venv/Scripts/python.exe tests/test_migration_backup.py
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import types
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-mig-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "false"
os.environ["LLM_API_KEY"] = ""
os.environ["USE_RERANKER"] = "false"
os.environ["CACHE_ENABLED"] = "false"
os.environ["JOBS_ENABLED"] = "false"
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["BACKUP_BEFORE_RESTORE"] = "true"

# 备份目录指到临时区，避免污染真实 myrag_backups
_BK = Path(_TMP).parent / "myrag-mig-backups"
os.environ["BACKUP_DIR"] = str(_BK)

from src import backup  # noqa: E402
from src import config  # noqa: E402
from src import db as dbmod  # noqa: E402
from src import kb  # noqa: E402
from src import migrations as mig  # noqa: E402
from src import vector_store as vs  # noqa: E402

passed, failed = 0, 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def _install_fake_embedding():
    from unittest.mock import patch

    import numpy as np

    class FakeModel:
        def encode(self, texts, **kwargs):
            # 用文本长度制造可区分的稳定向量，验证导入后向量被原样写回
            out = []
            for text in texts:
                val = float(len(text) % 7) / 7.0
                out.append([val] * 8)
            return np.asarray(out, dtype="float32")

    stub = types.ModuleType("sentence_transformers")
    stub.SentenceTransformer = lambda name, **kwargs: FakeModel()
    return patch.dict("sys.modules", {"sentence_transformers": stub})


def _fresh_db() -> dbmod.Database:
    """指向临时路径新建一个库并跑完迁移。"""
    path = config.DATA_DIR / f"mig-{os.getpid()}-{len(list(config.DATA_DIR.glob('mig-*.db')))}.db"
    return dbmod.reset(path=path)


# ---------------------------------------------------------------------------
def main() -> int:
    print(f"临时数据目录：{_TMP}")
    database = dbmod.database()

    # ---------- 1. schema_version 与审计 ----------
    print("\n[schema_version 与版本审计]")
    check("首次初始化把库升到最新", mig.current_version(database) == mig.LATEST_VERSION,
          str(mig.current_version(database)))
    st = mig.status(database)
    check("status 标记健康", st["healthy"] is True, str(st))
    check("status 无待迁移", st["pending"] == [], str(st["pending"]))
    check("审计表记录 v1", any(r["version"] == 1 and r["ok"] for r in
                              database.query("SELECT * FROM schema_migrations")), "")
    check("所有迁移标记为已应用", all(a["applied"] for a in st["applied"]), str(st["applied"]))

    # 幂等
    again = mig.migrate(database)
    check("重复迁移不重复执行", again["steps"] == [] and again["to"] == mig.LATEST_VERSION, str(again))

    # ---------- 2. 旧库升级（缺列 + 缺版本） ----------
    print("\n[旧版本升级]")
    legacy = config.DATA_DIR / "legacy.db"
    legacy.unlink(missing_ok=True)
    conn = sqlite3.connect(str(legacy))
    conn.execute("CREATE TABLE api_keys (id TEXT PRIMARY KEY, name TEXT, user_id TEXT, "
                 "hash TEXT, preview TEXT, scopes TEXT, rpm INTEGER, created_at TEXT, "
                 "last_used TEXT, calls INTEGER, revoked INTEGER)")
    conn.execute("CREATE TABLE settings (k TEXT PRIMARY KEY, v TEXT)")
    conn.commit()
    conn.close()
    # reset() 会自动跑迁移，所以先用裸 Database（不 ensure_schema）探测旧版本
    bare = dbmod.Database(path=legacy)
    check("旧库缺列时探测到 0 版本", mig.current_version(bare) == 0, str(mig.current_version(bare)))
    bare.close()  # 释放 legacy.db 连接，否则 -shm 残留会让后续恢复搬文件失败
    old = dbmod.reset(path=legacy)
    cols = {r["name"] for r in old.query("PRAGMA table_info(api_keys)")}
    check("迁移后补齐 expires_at", "expires_at" in cols, str(cols))
    check("迁移后补齐 rotated_at", "rotated_at" in cols, str(cols))
    check("旧库升级到最新", mig.current_version(old) == mig.LATEST_VERSION)
    old.close()

    # ---------- 3. 静默迁移失败修复 ----------
    print("\n[失败不再静默]")
    probe = _fresh_db()
    failing = mig._migration(
        99, "forced_failure",
        lambda db: (_ for _ in ()).throw(RuntimeError("boom")),
        lambda db: {},
    )
    original, original_latest = mig.MIGRATIONS, mig.LATEST_VERSION
    try:
        mig.MIGRATIONS = original + (failing,)
        mig.LATEST_VERSION = 99
        raised = False
        try:
            mig.migrate(probe, target=99)
        except mig.MigrationError as exc:
            raised = "boom" in str(exc)
        check("迁移失败抛 MigrationError（不再吞）", raised)
        fails = mig.status(probe)["failures"]
        check("失败写进审计表", any(f["version"] == 99 and "boom" in (f["detail"] or "")
                                   for f in fails), str(fails))
    finally:
        mig.MIGRATIONS, mig.LATEST_VERSION = original, original_latest
        probe.close()

    # 目标版本越界保护
    check("拒绝高于代码的目标版本",
          _raises(lambda: mig.migrate(database, target=mig.LATEST_VERSION + 10), mig.MigrationError))

    # ---------- 4. 回滚 ----------
    print("\n[回滚]")
    rb = _fresh_db()
    down = mig.downgrade(rb, 0)
    check("回滚到 v0", down["to"] == 0 and len(down["steps"]) >= 1, str(down))
    check("回滚后 status 有待迁移", 1 in mig.status(rb)["pending"])
    mig.migrate(rb)  # 再升回来
    check("回滚后可再升级", mig.current_version(rb) == mig.LATEST_VERSION)
    rb.close()

    # ---------- 5. 解析配置纳入指纹 ----------
    print("\n[解析配置指纹]")
    fields = vs.index_fingerprint_fields()
    for key in ("embedding", "chunk_size", "chunk_overlap", "strategy", "ocr",
                "pdf_table", "pdf_figure_ocr", "vision", "chunker_version"):
        check(f"指纹含 {key}", key in fields, str(fields))
    base_fp = vs.index_fingerprint()
    # 改解析配置应改变指纹（直接改模块级常量模拟配置切换）
    with _patch_module(vs, VISION_ENABLED=True, VISION_MODEL="test-vl"):
        check("改 Vision 配置改变指纹", vs.index_fingerprint() != base_fp)
    with _patch_module(vs, PDF_TABLE_ENABLED=False):
        check("改 PDF 表格配置改变指纹", vs.index_fingerprint() != base_fp)
    with _patch_module(vs, OCR_ENABLED=False):
        check("关闭 OCR 改变指纹", vs.index_fingerprint() != base_fp)
    check("配置复原指纹不变", vs.index_fingerprint() == base_fp)

    # ---------- 6. 向量索引导入导出 ----------
    print("\n[向量索引导入导出]")
    check("导出缺 kb_id 被拒", _raises(lambda: vs.export_index_bundle(""), ValueError))
    kb_a = kb.create_knowledge_base("迁移甲库")["id"]
    kb_b = kb.create_knowledge_base("迁移乙库")["id"]
    with _install_fake_embedding():
        vs.add_chunks([{"text": "alpha 内容", "page": 1},
                       {"text": "beta 内容更长", "page": 2}], "doc-mig", "m.md", kb_id=kb_a)
        bundle = vs.export_index_bundle(kb_a)
        check("导出 bundle 格式正确", bundle["format"] == vs.INDEX_BUNDLE_FORMAT, str(bundle.get("format")))
        first_emb = bundle["chunks"][0]["embedding"]
        check("导出含指纹与向量",
              bundle["fingerprint"] == base_fp and first_emb is not None and len(first_emb) > 0, "")
        check("导出片段数正确", bundle["count"] == 2, str(bundle["count"]))
        # 严格指纹：篡改指纹应拒绝
        bad = dict(bundle, fingerprint="deadbeef")
        check("指纹不符拒绝导入", _raises(
            lambda: vs.import_index_bundle(bad, kb_id=kb_b), ValueError))
        # 非法格式拒绝
        check("非法格式拒绝导入", _raises(
            lambda: vs.import_index_bundle({"format": "x"}, kb_id=kb_b), ValueError))
        # 正常导入到另一库
        result = vs.import_index_bundle(bundle, kb_id=kb_b, replace=True)
        check("导入写入片段", result["written"] == 2, str(result))
        check("异库片段数一致", vs.count_chunks(kb_b) == vs.count_chunks(kb_a),
              f"{vs.count_chunks(kb_b)} vs {vs.count_chunks(kb_a)}")

    # ---------- 7. 完整备份 / 校验 / 兼容信息 ----------
    print("\n[完整备份与校验]")
    notes = config.DATA_DIR / "bk_notes"
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "seed.txt").write_text("original-v1", encoding="utf-8")
    b = backup.create(kind="manual", note="unit test")
    check("备份清单含 schema 版本", b.get("schema_version") == mig.LATEST_VERSION, str(b.get("schema_version")))
    check("备份清单含索引指纹", b.get("index_fingerprint") == base_fp, str(b.get("index_fingerprint")))
    check("备份清单含指纹字段", bool(b.get("index_fingerprint_fields")), "")
    check("备份 sha256 完整", len(b["sha256"]) == 64, b["sha256"])
    v = backup.verify(b["id"])
    check("校验通过", v["ok"], str(v["details"]))
    check("兼容信息为 same", v["compatibility"]["level"] == "same", str(v["compatibility"]))
    # 模拟旧备份
    old_manifest = dict(b, schema_version=0)
    check("旧备份识别为 older", backup._compatibility(old_manifest)["level"] == "older")
    new_manifest = dict(b, schema_version=mig.LATEST_VERSION + 5)
    check("新备份识别为 newer", backup._compatibility(new_manifest)["level"] == "newer")
    # 演练
    dry = backup.restore(b["id"], dry_run=True)
    check("演练不写盘且报告迁移", dry["ok"] and dry["would_run_migrations"], str(dry))

    # ---------- 8. 真实恢复 + 自动迁移 + 回滚 ----------
    print("\n[完整恢复 / 异机 / 回滚]")
    # 本测试多次 dbmod.reset() 制造了多个 Database 实例；生产只有一个 _DB，
    # 这里把所有还开着的连接关掉，避免 platform.db-shm 残留挡住恢复搬文件。
    database.close()
    (notes / "seed.txt").write_text("tampered", encoding="utf-8")
    r = backup.restore(b["id"])
    check("恢复成功", r["ok"], str(r))
    check("还原原文", (notes / "seed.txt").read_text(encoding="utf-8") == "original-v1")
    check("恢复后 schema 就绪", r.get("schema_version") == mig.LATEST_VERSION, str(r))
    check("恢复前自动快照", bool(r.get("pre_restore_backup")))
    # 回滚 = 恢复 pre-restore 快照（其内容正是被篡改的版本）
    pre_id = r["pre_restore_backup"]
    rb2 = backup.restore(pre_id, rollback=True)
    check("回滚 pre-restore 快照成功", rb2["ok"] and rb2.get("rollback"), str(rb2))
    check("回滚拿到快照内容", (notes / "seed.txt").read_text(encoding="utf-8") == "tampered")

    # 更高版本备份默认拒绝
    mp = backup._manifest_path(backup.find(b["id"])[0])
    payload = json.loads(mp.read_text(encoding="utf-8"))
    payload["schema_version"] = mig.LATEST_VERSION + 9
    mp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    blocked = backup.restore(b["id"])
    check("高版本备份默认拒绝恢复", blocked["ok"] is False and "版本" in blocked.get("error", ""),
          str(blocked))
    check("显式 allow_newer 可放行", backup.restore(b["id"], allow_newer=True)["ok"] is True)

    # ---------- 9. 篡改检测 ----------
    print("\n[完整性校验]")
    archive, _ = backup.find(b["id"])
    # allow_newer 那次恢复触发了 pre-restore 快照和新备份；重新取当前归档
    with archive.open("r+b") as handle:
        handle.seek(-1, 2)
        handle.write(b"X")
    check("篡改归档被检测", backup.verify(b["id"])["ok"] is False)

    print(f"\n{'=' * 50}\n通过 {passed}，失败 {failed}")
    return 1 if failed else 0


def _raises(fn, exc_type) -> bool:
    try:
        fn()
    except exc_type:
        return True
    except Exception:
        return False
    return False


class _patch_module:
    """临时改模块级常量，退出时精确复原。"""

    def __init__(self, module, **values):
        self.module = module
        self.values = values
        self.old = {}

    def __enter__(self):
        for key, value in self.values.items():
            self.old[key] = getattr(self.module, key)
            setattr(self.module, key, value)
        return self

    def __exit__(self, *args):
        for key, value in self.old.items():
            setattr(self.module, key, value)


if __name__ == "__main__":
    raise SystemExit(main())
