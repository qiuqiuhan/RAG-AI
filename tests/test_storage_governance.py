"""文档与向量存储治理测试：写入必须显式 kb_id、单例安全、表格清洗统一。

跑在临时数据目录上（MYRAG_DATA_DIR），不污染真实知识库。
embedding 用假的 SentenceTransformer 注入（返回零向量）—— 这里测的是治理契约
（写入是否显式带库、单例是否线程安全、表格切分是否保表头），不是检索质量。

用法：
    .venv/Scripts/python.exe tests/test_storage_governance.py
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-gov-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "false"
os.environ["LLM_API_KEY"] = ""
os.environ["USE_RERANKER"] = "false"
os.environ["CACHE_ENABLED"] = "false"
os.environ["JOBS_ENABLED"] = "false"
os.environ["HF_HUB_OFFLINE"] = "1"

from src import kb, vector_store as vs  # noqa: E402
from src.ingest import (  # noqa: E402
    ingest_path, rebuild_index, reindex_document, purge_orphans, list_documents,
)
from src.text_utils import (  # noqa: E402
    grid_markdown, md_cell, split_markdown_table, squash_ws,
)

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
    """把 SentenceTransformer 换成假模型，避免测试下载/加载 100MB 权重。"""
    from unittest.mock import patch

    import numpy as np

    class FakeModel:
        def encode(self, texts, **kwargs):
            return np.zeros((len(texts), 8))

    stub = types.ModuleType("sentence_transformers")
    stub.SentenceTransformer = lambda name, **kwargs: FakeModel()
    return patch.dict("sys.modules", {"sentence_transformers": stub})


def _expect_reject(name: str, fn, *args, **kwargs) -> None:
    try:
        fn(*args, **kwargs)
    except (ValueError, TypeError):
        check(name, True)
    except Exception as exc:
        check(name, False, f"抛的是 {type(exc).__name__}")
    else:
        check(name, False, "没有拒绝缺少 kb_id 的调用")


def main() -> int:
    print(f"临时数据目录：{_TMP}")

    # ---------- 1. 写入函数缺 kb_id 一律拒绝 ----------
    print("\n[写入显式 kb_id]")
    _expect_reject("add_chunks 拒绝", vs.add_chunks, [{"text": "x"}], "d", "f.md")
    _expect_reject("delete_document_vectors 拒绝", vs.delete_document_vectors, "d")
    _expect_reject("delete_chunks 拒绝", vs.delete_chunks, ["c1"])
    _expect_reject("reset_collection 拒绝", vs.reset_collection)
    _expect_reject("purge_stale_collections 拒绝", vs.purge_stale_collections)
    _expect_reject("get_collection 拒绝", vs.get_collection)
    _expect_reject("kb_prefix 拒绝", vs.kb_prefix)
    _expect_reject("collection_name 拒绝", vs.collection_name)

    # ---------- 2. 显式 kb_id 的写入正常工作 ----------
    print("\n[显式写入链路]")
    with _install_fake_embedding():
        kb_a = kb.create_knowledge_base("治理甲库")["id"]
        kb_b = kb.create_knowledge_base("治理乙库")["id"]
        from pathlib import Path

        root = Path(_TMP)
        fa = root / "a.md"
        fb = root / "b.md"
        fa.write_text("# 甲制度\n\n整机保修 3 年。\n", encoding="utf-8")
        fb.write_text("# 乙制度\n\n响应 48 小时。\n", encoding="utf-8")

        ra = ingest_path(str(fa), kb_id=kb_a)
        rb = ingest_path(str(fb), kb_id=kb_b)
        check("两库各自入库", ra["status"] == "added" and rb["status"] == "added")
        check("显式 kb_id 统计正确",
              vs.count_chunks(kb_a) == ra["chunks"] and vs.count_chunks(kb_b) == rb["chunks"])

        rp = rebuild_index(full=True, kb_id=kb_a)
        check("重建索引显式 kb_id", rp["rebuilt"] >= 1 and rp["full"] is True)
        check("重建不误伤另一库", vs.count_chunks(kb_b) == rb["chunks"])
        check("purge_orphans 显式 kb_id", purge_orphans(kb_id=kb_a) == 0)

        # 单文档重建：篡改指纹后强制重算，只影响目标文档
        target = list_documents(kb_a)[0]
        from src.ingest import current_fingerprint as _fp
        doc_a = list_documents(kb_a)[0]
        check("入库后指纹为最新", doc_a.get("index") == _fp())
        re = reindex_document(target["id"], kb_id=kb_a)
        after = next(d for d in list_documents(kb_a) if d["id"] == target["id"])
        check("单文档重建返回片段数", re.get("chunks", 0) >= 1)
        check("单文档重建刷新指纹", after.get("index") == _fp())
        check("单文档重建保留片段量", after.get("chunks") == re.get("chunks"))
        check("单文档重建不误伤另一库", vs.count_chunks(kb_b) == rb["chunks"])
        # 不存在的文档 / 缺 kb_id 的边界
        try:
            reindex_document("not-exist", kb_id=kb_a)
            check("单文档重建拒绝不存在的 id", False)
        except ValueError:
            check("单文档重建拒绝不存在的 id", True)

    # ---------- 3. Embedding 单例线程安全 ----------
    print("\n[Embedding 单例]")
    calls: list[str] = []

    class CountingModel:
        def encode(self, texts, **kwargs):
            import numpy as np
            return np.zeros((len(texts), 8))

    stub = types.ModuleType("sentence_transformers")
    stub.SentenceTransformer = lambda name, **kwargs: (calls.append(name), CountingModel())[1]
    from unittest.mock import patch

    import os as _os

    # 安装包内置 ONNX 模型时默认走 ONNX 后端，这里的桩只对 ST 路径有效，
    # 所以显式切回 ST：本段要验证的是「ST 后端并发只构建一次」这个契约。
    _prev_backend = _os.environ.get("EMBEDDING_BACKEND")
    _os.environ["EMBEDDING_BACKEND"] = "st"
    vs.reset_embedding_model()
    try:
        with patch.dict("sys.modules", {"sentence_transformers": stub}):
            barrier = threading.Barrier(8)

            def worker():
                barrier.wait()
                vs.get_embedding_model()

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            first = vs.get_embedding_model()
            second = vs.get_embedding_model()
    finally:
        if _prev_backend is None:
            _os.environ.pop("EMBEDDING_BACKEND", None)
        else:
            _os.environ["EMBEDDING_BACKEND"] = _prev_backend
    check("并发只加载一次模型", len(calls) == 1, f"实际 {len(calls)} 次")
    check("返回同一个实例", first is second)
    vs.reset_embedding_model()

    # ONNX 后端（安装包真正用的路径）同样必须只有一个实例
    try:
        from src.onnx_models import onnx_available

        if onnx_available(vs.BASE_DIR, "bge-small-zh-v1.5"):
            vs.reset_embedding_model()
            got: list = []
            lock = threading.Lock()
            barrier = threading.Barrier(8)

            def worker_onnx():
                barrier.wait()
                m = vs.get_embedding_model()
                with lock:
                    got.append(m)

            threads = [threading.Thread(target=worker_onnx) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            check("ONNX 并发只构建一个实例", len({id(m) for m in got}) == 1,
                  f"{len({id(m) for m in got})} 个不同实例")
            check("ONNX 返回同一个实例", vs.get_embedding_model() is got[0])
            vs.reset_embedding_model()
    finally:
        vs.reset_embedding_model()

    # ---------- 4. 表格处理统一 ----------
    print("\n[表格与清洗统一]")
    rows = [["A|B", "换行\n列"], ["x", "y"]]
    g = grid_markdown(rows)
    check("表格竖线转义", "A\\|B" in g, g)
    check("单元格换行归一", "换行 列" in g, g)
    check("表格有分隔线", "| --- | --- |" in g, g)

    from src.document_loader import grid_markdown as dl_grid
    from src.ocr import _table_markdown  # 存在性检查
    check("document_loader 委托共享实现", dl_grid(rows) == g)

    big = "| 列1 | 列2 |\n| --- | --- |\n" + "\n".join(
        f"| r{i} | v{i} |" for i in range(30)
    )
    pieces = split_markdown_table(big, 80)
    check("大表切成多块", len(pieces) > 1)
    check("每块重复表头", all(
        p.startswith("| 列1 | 列2 |") and "| --- | --- |" in p for p in pieces
    ))
    from src.chunker import _split_table
    check("chunker 委托共享切分", _split_table(big, 80) == pieces)

    # ---------- 5. 文本清洗统一 ----------
    print("\n[文本清洗]")
    check("squash_ws 压缩空白", squash_ws("  a  \n  b ") == "a b")
    check("md_cell 转义竖线", md_cell("a|b\nc") == "a\\|b c")
    check("md_cell 可选截断", md_cell("abcdef", 3) == "abc")
    from src.structure import _clean as struct_clean
    check("structure 委托共享清洗", struct_clean("  a  \n  b ") == "a b")

    # ---------- 6. 无调用的 ChromaBackend 转发已清理 ----------
    print("\n[后端冗余清理]")
    for method in ("upsert", "query", "all", "delete_document", "count"):
        check(f"ChromaBackend 无 {method} 转发壳",
              method not in vs.ChromaBackend.__dict__,
              f"仍存在 {method}")
    check("健康检查仍可用", vs.backend_info().get("backend") == "chroma")

    print(f"\n通过 {passed} / {passed + failed}，失败 {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    raise SystemExit(code)
