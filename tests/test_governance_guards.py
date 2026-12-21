"""治理红线专项测试：权限 fail-closed / 并发不串库 / 恢复后权限仍生效。

和已有的 isolation / migration 套件不同，这里的重点是**交叉组合**：
- 所有向量写入口缺 kb_id 必须抛错（第二阶段治理的验收条件）；
- 多线程各自切换用户与请求级库时，读到的只能是自己的数据；
- 备份→篡改 ACL→恢复后，权限必须跟着数据一起回滚。

用假 embedding，不下载模型、不连外网，CI 可稳定复跑。

    .venv/Scripts/python.exe tests/test_governance_guards.py
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import types
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-guards-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "true"
os.environ["ADMIN_PASSWORD"] = "admin123"
os.environ["LLM_API_KEY"] = ""
os.environ["USE_RERANKER"] = "false"
os.environ["CACHE_ENABLED"] = "false"
os.environ["JOBS_ENABLED"] = "false"
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["BACKUP_DIR"] = str(Path(_TMP).parent / "myrag-guard-backups")
os.environ["BACKUP_BEFORE_RESTORE"] = "true"

from src import access, auth, backup, db as dbmod, kb, models, vector_store as vs  # noqa: E402
from src.ingest import ingest_path, list_documents  # noqa: E402

passed, failed = 0, 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def expect_reject(name: str, fn, exc=(ValueError, TypeError)) -> None:
    try:
        fn()
    except exc:
        check(name, True)
    except Exception as other:
        check(name, False, f"抛的是 {type(other).__name__}: {other}")
    else:
        check(name, False, "没有拒绝")


def _install_fake_embedding():
    from unittest.mock import patch

    import numpy as np

    class FakeModel:
        def encode(self, texts, **kwargs):
            return np.asarray([[float(len(t) % 7) / 7.0] * 8 for t in texts], dtype="float32")

    stub = types.ModuleType("sentence_transformers")
    stub.SentenceTransformer = lambda name, **kwargs: FakeModel()
    return patch.dict("sys.modules", {"sentence_transformers": stub})


def _doc(name: str, marker: str) -> str:
    path = Path(_TMP) / name
    path.write_text(f"# {marker}\n\n{marker} 的专属数值是 {len(marker)} 年。\n", encoding="utf-8")
    return str(path)


def test_write_entries_fail_closed() -> None:
    print("\n[写入口 fail-closed]")
    expect_reject("add_chunks 缺 kb_id 被拒",
                  lambda: vs.add_chunks([{"text": "x"}], "d", "a.md"))
    expect_reject("delete_document_vectors 缺 kb_id 被拒",
                  lambda: vs.delete_document_vectors("d"))
    expect_reject("delete_chunks 缺 kb_id 被拒",
                  lambda: vs.delete_chunks(["c"]))
    expect_reject("reset_collection 缺 kb_id 被拒", lambda: vs.reset_collection())
    expect_reject("purge_stale_collections 缺 kb_id 被拒",
                  lambda: vs.purge_stale_collections())
    expect_reject("get_collection 缺 kb_id 被拒", lambda: vs.get_collection())
    expect_reject("collection_name 缺 kb_id 被拒", lambda: vs.collection_name())


def test_concurrent_isolation(kb_a: str, kb_b: str, alice, bob) -> None:
    print("\n[并发用户 + 请求级库隔离]")
    errors: list[str] = []
    results: dict[int, str] = {}
    lock = threading.Lock()

    def worker(index: int) -> None:
        # 奇数线程 = alice + A 库；偶数线程 = bob + B 库。交叉切换身份与库。
        user, target, expected_file = (alice, kb_a, "guard-a.md") if index % 2 else (
            bob, kb_b, "guard-b.md"
        )
        token = None
        try:
            auth.set_current_user(user)
            token = kb.bind_request_kb(target)
            # 每个线程多切几轮，放大 contextvar 串线的机会
            for _ in range(12):
                access.assert_read(target)
                names = [row["name"] for row in list_documents(target)]
                if names != [expected_file]:
                    raise AssertionError(f"串库/串身份：{user.username} 读到 {names}")
                if kb.active_kb_id() != target:
                    raise AssertionError(f"请求级库漂移：期望 {target}，实际 {kb.active_kb_id()}")
            with lock:
                results[index] = "ok"
        except Exception as exc:
            with lock:
                errors.append(f"{index}: {type(exc).__name__}: {exc}")
        finally:
            if token is not None:
                kb.reset_request_kb(token)
            auth.set_current_user(auth.SYSTEM)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check("12 线程无串库", not errors and len(results) == 12, str(errors[:2]))


def test_concurrent_task_routing() -> None:
    print("\n[并发任务模型路由隔离]")
    tasks = ["qa", "agent", "skill", "workflow", "memory_extract", "query_rewrite"] * 2
    errors: list[str] = []
    barrier = threading.Barrier(len(tasks))

    def worker(task: str) -> None:
        token = None
        try:
            token = models.use_task(task)
            barrier.wait()  # 让所有线程同时进入各自的上下文
            if models.current_task() != task:
                raise AssertionError(f"任务路由串线：期望 {task}，实际 {models.current_task()}")
        except Exception as exc:
            errors.append(f"{task}: {exc}")
        finally:
            if token is not None:
                models.reset_task(token)

    threads = [threading.Thread(target=worker, args=(task,)) for task in tasks]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check("12 线程路由不串", not errors, str(errors[:2]))
    check("线程结束后路由复位", models.current_task() == "", str(models.current_task()))


def test_restore_acl(kb_a: str, alice, bob) -> None:
    print("\n[恢复后权限仍生效]")
    auth.set_current_user(auth.SYSTEM)
    snapshot = backup.create(kind="manual", note="acl guard")
    check("备份成功", bool(snapshot.get("id")), str(snapshot))

    # 篡改：把 bob 加进 A 库。此时他本不该有权限。
    access.grant(kb_a, bob.id, "read", by=auth.SYSTEM)
    auth.set_current_user(bob)
    leaked = True
    try:
        access.assert_read(kb_a)
    except PermissionError:
        leaked = False
    check("篡改后确实放开了越权", leaked is True, f"leaked={leaked}")

    # 关掉残留 SQLite 句柄，避免 Windows 下搬文件被占用
    auth.set_current_user(auth.SYSTEM)
    dbmod.database().close()
    restored = backup.restore(snapshot["id"], run_migrations=False)
    check("恢复成功", restored.get("ok") is True, str(restored))

    auth.set_current_user(bob)
    denied = False
    try:
        access.assert_read(kb_a)
    except PermissionError:
        denied = True
    check("恢复后越权再次被拒", denied, f"denied={denied}")
    auth.set_current_user(alice)
    allowed = False
    try:
        access.assert_read(kb_a)
        allowed = True
    except PermissionError as exc:
        check("恢复后原授权未丢", False, str(exc))
    check("恢复后原授权仍有效", allowed)
    auth.set_current_user(auth.SYSTEM)


def main() -> int:
    fake = _install_fake_embedding()
    fake.start()
    try:
        admin = auth.ensure_admin()
        auth.set_current_user(admin)
        alice = auth.create_user("guard-alice", "alice123", "user", name="甲")
        bob = auth.create_user("guard-bob", "bob12345", "user", name="乙")
        kb_a = kb.create_knowledge_base("甲库")["id"]
        kb_b = kb.create_knowledge_base("乙库")["id"]
        access.grant(kb_a, alice.id, "admin", by=admin)
        access.grant(kb_b, bob.id, "admin", by=admin)
        ingest_path(_doc("guard-a.md", "甲库"), kb_id=kb_a)
        ingest_path(_doc("guard-b.md", "乙库"), kb_id=kb_b)

        test_write_entries_fail_closed()
        test_concurrent_isolation(kb_a, kb_b, alice, bob)
        test_concurrent_task_routing()
        test_restore_acl(kb_a, alice, bob)
    finally:
        fake.stop()

    print(f"\n通过 {passed}，失败 {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
