"""多租户隔离测试：A 公司的人不能以任何方式碰到 B 公司的库。

这组测试直接跑在临时数据目录上（MYRAG_DATA_DIR），不会污染真实知识库。
覆盖四条路径：
    1. 库列表 / 切换（界面入口）
    2. 检索层（retriever）
    3. 存储层（直接拿 collection 句柄）
    4. Agent 工具（kb_search 传别的 kb_id）

用法：
    .venv/Scripts/python.exe tests/test_isolation.py
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-iso-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "true"
os.environ["ADMIN_PASSWORD"] = "admin123"
os.environ["CACHE_ENABLED"] = "false"
os.environ["JOBS_ENABLED"] = "false"

from src import access, auth, kb, vector_store  # noqa: E402

passed, failed = 0, 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def expect_denied(name: str, fn) -> None:
    try:
        fn()
    except PermissionError as exc:
        check(name, True, str(exc)[:60])
    except Exception as exc:  # 抛了别的异常也算不符合预期
        check(name, False, f"抛的是 {type(exc).__name__}: {exc}")
    else:
        check(name, False, "没有拦住")


def main() -> int:
    print(f"临时数据目录：{_TMP}")

    admin = auth.find_user("admin")
    check("初始管理员存在", admin is not None and admin.is_admin)
    alice = auth.create_user("alice", "alice123", "user", name="A 公司")
    bob = auth.create_user("bob", "bob123", "user", name="B 公司")
    guest = auth.create_user("guest1", "guest123", "guest", name="访客")

    # A 公司建库
    auth.set_current_user(alice)
    kb_a = kb.create_knowledge_base("A 公司合同")
    check("新建库默认私有", kb_a.get("visibility") == "private")
    check("owner 记录为创建者", kb_a.get("owner") == alice.id)

    # B 公司建库
    auth.set_current_user(bob)
    kb_b = kb.create_knowledge_base("B 公司合同")

    print("\n[1] 界面入口：库列表与切换")
    auth.set_current_user(bob)
    visible = access.visible_kb_ids(bob)
    check("B 看不到 A 的库", kb_a["id"] not in visible, str(visible))
    check("B 能看到自己的库", kb_b["id"] in visible)
    expect_denied("B 切不到 A 的库", lambda: kb.set_active_kb(kb_a["id"]))
    check("B 的默认库是自己建的", kb.active_kb_id() == kb_b["id"])

    print("\n[2] 管理员与访客")
    check("管理员能看到全部库", kb_a["id"] in access.visible_kb_ids(admin))
    check("访客看不到私有库", kb_a["id"] not in access.visible_kb_ids(guest))
    expect_denied("访客不能写入", lambda: access.assert_write(kb_a["id"], guest))

    print("\n[3] 存储层：直接要 collection 句柄")
    auth.set_current_user(bob)
    expect_denied(
        "B 拿不到 A 的集合",
        lambda: vector_store.get_collection(kb_a["id"]),
    )
    expect_denied(
        "B 也写不进 A 的集合",
        lambda: vector_store.get_collection(kb_a["id"], write=True),
    )
    check("B 能拿到自己的集合", vector_store.get_collection(kb_b["id"]) is not None)

    print("\n[4] 检索层与 Agent 工具")
    from src.agent import registry
    from src.agent.types import ToolContext

    registry.load_builtin()
    ctx = ToolContext(kb_id=kb_a["id"], kb_name="A 公司合同", top_k=2)
    auth.set_current_user(bob)
    result = registry.call("kb_search", ctx, {"query": "合同金额"})
    check("B 用工具查 A 的库被拒", not result.ok, result.error[:60])
    check("错误信息是权限问题", "权限" in result.error, result.error[:60])

    print("\n[5] 授权后可读、不可写")
    auth.set_current_user(alice)
    access.grant(kb_a["id"], bob.id, access.LEVEL_READ)
    auth.set_current_user(bob)
    check("授权后 B 能看到 A 的库", kb_a["id"] in access.visible_kb_ids(bob))
    check("授权后仍不能写", not access.can_write(bob, kb_a["id"]))
    expect_denied(
        "只读授权不能上传", lambda: vector_store.get_collection(kb_a["id"], write=True)
    )
    auth.set_current_user(alice)
    expect_denied("B 不能给自己提权", lambda: access.grant(kb_a["id"], bob.id, "admin", by=bob))

    print("\n[6] 公开库与隔离边界")
    auth.set_current_user(alice)
    access.set_visibility(kb_a["id"], access.VIS_PUBLIC)
    auth.set_current_user(guest)
    check("公开库访客可读", access.can_read(guest, kb_a["id"]))
    check("公开库访客仍不可写", not access.can_write(guest, kb_a["id"]))
    auth.set_current_user(bob)
    check("私有库 B 依然看不到", access.can_read(bob, kb_b["id"]))

    print("\n[7] API Key scope 收窄")
    from src import api_keys

    auth.set_current_user(alice)
    entry, plain = api_keys.create_key("外包只读", bob.id, scopes=[kb_a["id"]])
    user, key = api_keys.verify(plain)
    check("Key 能解析出所属用户", user.id == bob.id)
    check("scope 生效", api_keys.allowed_kbs(user, key) == [kb_a["id"]])
    auth.set_current_user(alice)
    entry2, plain2 = api_keys.create_key("B 全权", bob.id)
    user2, key2 = api_keys.verify(plain2)
    wildcard = set(api_keys.allowed_kbs(user2, key2))
    check(
        "通配 scope 不超过用户可见范围",
        wildcard <= set(access.visible_kb_ids(bob)),
        str(wildcard),
    )
    check("通配 scope 拿不到未授权的库", kb_b["id"] in wildcard and "default" not in wildcard)

    print("\n[8] 删除保护")
    auth.set_current_user(bob)
    expect_denied("B 删不掉 A 的库", lambda: kb.delete_knowledge_base(kb_a["id"], True))

    print(f"\n结果：{passed} 通过，{failed} 失败")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    sys.exit(code)
