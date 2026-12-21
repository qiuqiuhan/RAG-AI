"""联合检索自检：多知识库同时召回 / 单库行为不变 / 每库配额 / 权限隔离 / 引用标注。

    .venv/Scripts/python.exe tests/test_union.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-union-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "true"
os.environ["ADMIN_PASSWORD"] = "admin123"
os.environ["JOBS_ENABLED"] = "false"
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""

from src import auth, kb, rag  # noqa: E402
from src.ingest import ingest_path  # noqa: E402
from src.retriever import _cap_per_kb, resolve_kb_scope, retrieve  # noqa: E402

passed, failed = 0, 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def _make_kb(name: str, filename: str, body: str) -> str:
    created = kb.create_knowledge_base(name)
    kb.set_active_kb(created["id"])
    path = Path(_TMP) / filename
    path.write_text(body, encoding="utf-8")
    ingest_path(str(path))
    return created["id"]


def test_scope_resolution() -> None:
    print("[1] 库范围解析")
    check("默认回落到当前库", resolve_kb_scope() == [kb.active_kb_id()])
    check("单库参数", resolve_kb_scope(kb_id="a") == ["a"])
    check("多库参数优先", resolve_kb_scope(kb_id="a", kb_ids=["b", "c"]) == ["b", "c"])
    check("去重并跳过空值", _dedup_ok())


def _dedup_ok() -> bool:
    from src.retriever import resolve_kb_scope as scope

    return scope(kb_ids=["x", "x", "", "  ", "y"]) == ["x", "y"]


def test_union_retrieve() -> None:
    print("[2] 多库联合检索")
    kb_a = _make_kb(
        "库A-产品",
        "a_product.txt",
        "产品规格\n\nSC-55 智能显示屏分辨率为 3840×2160，支持壁挂安装。\n",
    )
    kb_b = _make_kb(
        "库B-售后",
        "b_service.txt",
        "售后政策\n\nSC-55 的整机保修两年，屏幕面板保修三年，保修期内免费上门。\n",
    )

    q = "SC-55 的规格和保修政策是什么？"

    single_a = retrieve(q, top_k=4, min_score=-1, kb_id=kb_a)
    check("单库检索有结果", len(single_a) > 0, f"hits={len(single_a)}")
    check(
        "单库检索不越界",
        all(str(hit.get("kb_id")) == kb_a for hit in single_a),
        str({hit.get("kb_id") for hit in single_a}),
    )

    single_b = retrieve(q, top_k=4, min_score=-1, kb_id=kb_b)
    check("另一库单检有结果", len(single_b) > 0)

    merged = retrieve(q, top_k=4, min_score=-1, kb_ids=[kb_a, kb_b])
    owners = {str(hit.get("kb_id")) for hit in merged}
    check("联合检索有结果", len(merged) > 0, f"hits={len(merged)}")
    check("两个库都被召回", owners == {kb_a, kb_b}, str(owners))
    check(
        "每个命中都带来源库",
        all(hit.get("kb_id") for hit in merged),
        str([hit.get("kb_id") for hit in merged]),
    )
    check("联合结果不重复", len({hit["id"] for hit in merged}) == len(merged))

    # 联合召回量应不小于任一单库（合并后信息更多）
    check(
        "联合覆盖不劣于单库",
        len(merged) >= min(len(single_a), len(single_b)),
        f"union={len(merged)} a={len(single_a)} b={len(single_b)}",
    )


def test_per_kb_cap() -> None:
    print("[3] 单库配额")
    hits = [{"id": f"a{i}", "kb_id": "A"} for i in range(6)] + [
        {"id": f"b{i}", "kb_id": "B"} for i in range(6)
    ]
    capped = _cap_per_kb(hits, top_k=4, multi=True)
    check("总量不超过 top_k", len(capped) == 4, str(len(capped)))
    counts = {}
    for hit in capped:
        counts[hit["kb_id"]] = counts.get(hit["kb_id"], 0) + 1
    check("单库不独占全部位置", max(counts.values()) <= 3, str(counts))
    check("另一库有位置", len(counts) == 2, str(counts))

    single = _cap_per_kb(hits, top_k=4, multi=False)
    check("单库模式不裁剪", len(single) == 4)


def test_sources_annotation() -> None:
    print("[4] 引用标注库名")
    kb_a = kb.list_knowledge_bases()[0]["id"]
    kb_b = kb.list_knowledge_bases()[1]["id"]
    hits = retrieve("SC-55 规格与保修", top_k=4, min_score=-1, kb_ids=[kb_a, kb_b])
    sources = rag._build_sources(hits)
    check("来源项带 kb_id", all(item.get("kb_id") for item in sources))
    names = {item.get("kb_name") for item in sources}
    check("来源项带库名", all(names) and all(name for name in names), str(names))
    check("库名不是裸 id", not any(name in {kb_a, kb_b} for name in names), str(names))


def test_isolation() -> None:
    print("[5] 联合检索的权限隔离")
    # 另一个用户登录后，检索别人私有库必须被拦住（get_collection 是唯一闸门）
    admin = auth.SYSTEM
    private_kb = _make_kb("库C-私有", "c_private.txt", "机密内容：内部定价 999 元。\n")
    kb.set_owner(private_kb, admin.id)

    outsider = auth.create_user("outsider", "pass1234", role="user")
    auth.set_current_user(outsider)
    blocked = False
    try:
        retrieve("内部定价", top_k=4, min_score=-1, kb_ids=[private_kb])
    except Exception as exc:  # noqa: BLE001
        blocked = "权限" in str(exc) or "denied" in str(exc).lower() or "permission" in str(exc).lower()
        detail = f"{type(exc).__name__}: {exc}"
    else:
        detail = "没有抛错"

    check("非成员无法联合检索他人私有库", blocked, detail)
    auth.set_current_user(admin)


def main() -> int:
    auth.set_current_user(auth.SYSTEM)
    test_scope_resolution()
    test_union_retrieve()
    test_per_kb_cap()
    test_sources_annotation()
    test_isolation()
    print(f"\n通过 {passed} 项，失败 {failed} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
