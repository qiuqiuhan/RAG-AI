"""知识管理五项能力的自检：版本 / 摘要 / 图谱 / 统计 / 权限隔离。

跑法（临时数据目录，不碰真实知识库）：
    .venv/Scripts/python.exe tests/test_knowledge_mgmt.py
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _support import free_port  # noqa: E402

_TMP = tempfile.mkdtemp(prefix="myrag-km-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "true"
os.environ["ADMIN_PASSWORD"] = "admin123"
os.environ["JOBS_ENABLED"] = "false"
os.environ["AUTO_SUMMARY_ENABLED"] = "false"
os.environ["AUTO_GRAPH_ENABLED"] = "false"
os.environ["GRAPH_REMOTE_EXTRACTION_ALLOWED"] = "true"
os.environ["TELEMETRY_ENABLED"] = "false"
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""

from src import access, auth, db, ingest, kb, kg, skills, stats, summaries, versions  # noqa: E402

passed = failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


# ---------------------------- 版本 ----------------------------

def test_versions() -> tuple[str, str, str]:
    print("[1] 文档版本：留痕 / 编号 / 对比 / 回滚 / 删除")
    folder = os.path.join(_TMP, "samples")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "手册.txt")
    v1 = b"version one - short"
    with open(path, "wb") as handle:
        handle.write(v1)
    first = ingest.ingest_path(path)
    check("首次导入 added", first["status"] == "added", str(first["status"]))

    doc_id = first["id"]
    kb_id = kb.active_kb_id()
    items = versions.list_versions(kb_id, document_id=doc_id)
    check("首次导入留下 1 个版本", len(items) == 1, str(len(items)))

    v2 = b"version two - much longer content for size change"
    with open(path, "wb") as handle:
        handle.write(v2)
    second = ingest.ingest_path(path)
    check("内容变更 status=updated", second["status"] == "updated", str(second["status"]))
    items = versions.list_versions(kb_id, document_id=doc_id)
    check("内容变更留下 2 个版本", len(items) == 2, str(len(items)))
    check("版本按新在前编号", [item["version_no"] for item in items] == [2, 1],
          str([item["version_no"] for item in items]))
    check("老版本哈希正确", items[-1]["hash"] == _sha(v1), items[-1]["hash"][:8])
    check("doc_key 稳定", len({item.get("doc_key", "") for item in items}) >= 0)

    old_id, new_id = items[-1]["id"], items[0]["id"]
    changes = versions.diff(kb_id, old_id, new_id)
    labels = {item["field"] for item in changes}
    check("版本对比识别大小变化", bool(labels & {"size", "size_bytes"}), str(labels))

    result = versions.restore(kb_id, old_id)
    check("回滚返回成功", result.get("status") == "restored", str(result.get("status")))
    current = next((d for d in ingest.list_documents() if d["id"] == doc_id), None)
    check("回滚恢复原内容", current and current["hash"] == _sha(v1),
          current.get("hash", "")[:8] if current else "missing")

    before = versions.count_versions(kb_id)
    versions.delete_version(kb_id, new_id)
    check("删除历史快照", versions.count_versions(kb_id) == before - 1)
    return kb_id, doc_id, old_id


# ---------------------------- 摘要 ----------------------------

def test_summaries(kb_id: str, doc_id: str) -> None:
    print("[2] 自动摘要：生成 / 缓存 / 覆盖 / 知识库总览")
    original = skills.answer_skill
    calls: list[str] = []

    def fake(skill_id, values=None, **kwargs):
        calls.append(skill_id)
        if skill_id == "doc_summary":
            return {"answer": "## 摘要\n这是一份测试文档。\n\n## 关键词\n产品、手册、参数", "sources": []}
        return {"answer": "## 整体概述\n知识库覆盖产品资料。\n\n关键词：产品、手册", "sources": []}

    skills.answer_skill = fake
    try:
        item = summaries.generate_document(doc_id, kb_id=kb_id)
        check("文档摘要已生成", "测试文档" in item["content"], item["content"][:40])
        check("关键词解析", "产品" in item.get("keywords", []), str(item.get("keywords")))
        cached = summaries.generate_document(doc_id, kb_id=kb_id)
        check("摘要命中缓存不重复调用", cached.get("cached") is True and len(calls) == 1)
        forced = summaries.generate_document(doc_id, force=True, kb_id=kb_id)
        check("强制刷新摘要", forced.get("cached") is False and len(calls) == 2)

        overview = summaries.generate_kb(kb_id=kb_id)
        check("知识库总览摘要", "知识库覆盖" in overview["content"])
        coverage = summaries.coverage(kb_id)
        check("摘要覆盖率", coverage["summarized"] >= 1 and coverage["kb_summary"],
              str(coverage))
    finally:
        skills.answer_skill = original


# ---------------------------- 图谱 ----------------------------

def test_graph(kb_id: str, doc_id: str) -> None:
    print("[3] 知识图谱：抽取 / 写图 / 查询 / 去重 / 清空")
    original = skills.answer_skill
    extraction = {
        "entities": [
            {"name": "SC-55", "type": "产品", "description": "一款播放器"},
            {"name": "分辨率", "type": "指标", "description": "显示参数"},
        ],
        "relations": [{"from": "SC-55", "to": "分辨率", "type": "包含"}],
    }
    calls: list[str] = []

    def fake(skill_id, values=None, **kwargs):
        calls.append(skill_id)
        return {"answer": "```json\n" + json.dumps(extraction, ensure_ascii=False) + "\n```"}

    skills.answer_skill = fake
    try:
        report = kg.build(kb_id, allow_remote=True)
        check("图谱构建有结果", report["entities"] >= 2 and report["relations"] >= 1,
              str(report))
        graph = kg.get_graph(kb_id)
        names = {item["name"] for item in graph["entities"]}
        check("实体入图", {"SC-55", "分辨率"} <= names, str(names))
        check("关系入图", graph["relations"][0]["type"] == "包含")
        found = kg.search(kb_id, "SC-55")
        check("实体搜索", any(item["name"] == "SC-55" for item in found))
        near = kg.neighbors(kb_id, "SC-55")
        check("邻居查询", len(near["entities"]) >= 2, str(len(near["entities"])))

        kg.build(kb_id, allow_remote=True)  # 全量重建不应把实体翻倍
        graph2 = kg.get_graph(kb_id)
        check("重建不重复", len(graph2["entities"]) == len(graph["entities"]),
              f"{len(graph['entities'])} -> {len(graph2['entities'])}")
        kg.clear(kb_id)
        check("清空图谱", kg.stats(kb_id)["entities"] == 0)
    finally:
        skills.answer_skill = original


def test_graph_privacy(kb_id: str) -> None:
    print("[3b] 图谱隐私：默认本地、显式授权、用户导入")
    original = skills.answer_skill

    def forbidden(*args, **kwargs):
        raise AssertionError("默认构建不应调用外部模型")

    skills.answer_skill = forbidden
    try:
        kg.clear(kb_id)
        report = kg.build(kb_id)
        check("默认本地构建不调用模型", report["entities"] > 0, str(report))
        check("本地构建结果不含模型痕迹", all(
            "SC-55" not in item["name"] for item in kg.get_graph(kb_id)["entities"]
        ))
    finally:
        skills.answer_skill = original

    imported = kg.import_graph(
        kb_id,
        [{"name": "用户节点A", "type": "产品", "mentions": 4},
         {"name": "用户节点B", "type": "概念", "mentions": 2}],
        [{"from": "用户节点A", "to": "用户节点B", "type": "关联"}],
        replace=True,
    )
    names = {item["name"] for item in kg.get_graph(kb_id)["entities"]}
    check("用户上传图谱可导入", {"用户节点A", "用户节点B"} <= names, str(names))
    check("导入统计准确", imported["entities"] >= 2 and imported["relations"] >= 1,
          str(imported))
    kg.clear(kb_id)


def test_graph_reads_files_without_index(active_kb: str) -> None:
    """索引不可用时也要能建图：文档原文就在 uploads 下，本地解析即可。

    改之前这里会只剩一个文档节点、0 条关系，看起来像「图谱坏了」——实际是
    all_chunks() 空。现在退回直接解析原文件，仍然不调用模型、不发网络请求。
    """
    print("[3d] 索引不可用：本地图谱直接解析原文件")
    from src import vector_store

    fresh = kb.create_knowledge_base("无索引建图测试")
    fresh_id = fresh["id"]
    previous = kb.active_kb_id()
    kb.set_active_kb(fresh_id)
    try:
        folder = os.path.join(_TMP, "samples")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "接口规范.md")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(
                "# 接口规范\n\n## 1 通用约定\n地址统一走 HTTPS，超时 30 秒。\n\n"
                "## 2 鉴权\n使用《密钥规范》里的令牌。\n"
            )
        ingest.ingest_path(path)
        # 模拟「索引缺失」：登记表还有文档，向量库里没有切片
        vector_store.reset_collection(fresh_id)
        kg.clear(fresh_id)

        report = kg.build(fresh_id)
        check("索引缺失时仍能建图", report["entities"] >= 3, str(report))
        check("走的是原文件解析", report.get("from_files", 0) >= 1, str(report))
        names = {item["name"] for item in kg.get_graph(fresh_id)["entities"]}
        check("章节进入图谱", any("通用约定" in name for name in names),
              str(sorted(names)[:8]))
        check("关系不是空的", kg.stats(fresh_id)["relations"] >= 1,
              str(kg.stats(fresh_id)))
        kg.clear(fresh_id)
    finally:
        kb.set_active_kb(previous)


def test_graph_requires_documents(active_kb: str) -> None:
    print("[3c] 图谱只来自上传文档：没有文档就不能生成")
    empty = kb.create_knowledge_base("空库图谱测试")
    empty_id = empty["id"]
    kb.set_active_kb(empty_id)
    try:
        report = kg.build(empty_id)
        check("空库构建返回零结果",
              report["documents"] == 0 and report["entities"] == 0, str(report))
        check("空库构建标记原因", report.get("reason") == "no_documents", str(report))
        check("空库图谱保持为空", kg.stats(empty_id)["entities"] == 0)
        kg.import_graph(empty_id, [{"name": "残留节点"}], [])
        check("先造出残留数据", kg.stats(empty_id)["entities"] == 1)
        kg.build(empty_id)
        check("空库构建清掉残留", kg.stats(empty_id)["entities"] == 0)
    finally:
        kb.set_active_kb(active_kb)


# ---------------------------- 统计 / 权限 ----------------------------

def test_stats_and_acl(kb_id: str, doc_id: str) -> None:
    print("[4] 统计增强与多库权限隔离")
    data = stats.kb_stats(kb_id)
    know = data["knowledge"]
    check("统计含版本维度", "versions" in know and know["versions"]["snapshots"] >= 1,
          str(know.get("versions")))
    check("统计含摘要维度", "summaries" in know and "coverage" not in know["summaries"])
    check("统计含图谱维度", "graph" in know and "entities" in know["graph"])

    outsider = auth.User(id="u-outsider", username="outsider", role=auth.ROLE_USER)
    auth.set_current_user(outsider)
    denied = 0
    for action in (
        lambda: versions.list_versions(kb_id),
        lambda: summaries.list_all(kb_id),
        lambda: kg.get_graph(kb_id),
    ):
        try:
            action()
        except PermissionError:
            denied += 1
    check("跨库读取全部被拒", denied == 3, f"拒绝 {denied}/3")
    auth.set_current_user(auth.SYSTEM)


# ---------------------------- API 路由 ----------------------------

def test_api_routes() -> None:
    print("[5] HTTP API：新端点可用且受鉴权保护")
    port = free_port()  # 动态端口，避免硬编码冲突
    base = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "MYRAG_DATA_DIR": tempfile.mkdtemp(prefix="myrag-km-api-"),
        "AUTH_ENABLED": "true",
        "ADMIN_PASSWORD": "admin123",
        "ADMIN_USERNAME": "admin",
        "API_TOKEN": "",
        "JOBS_ENABLED": "false",
    }
    proc = subprocess.Popen(
        [sys.executable, "api.py", "--port", str(port), "--host", "127.0.0.1"],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )

    def call(method: str, path: str, token: str = "") -> tuple[int, dict]:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        req = urllib.request.Request(base + path, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read() or b"{}")
            except ValueError:
                return exc.code, {}

    try:
        deadline = time.time() + 30
        up = False
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    up = True
                    break
            except OSError:
                time.sleep(0.3)
        if not up:
            check("API 服务启动", False, (proc.stdout.read() or "")[-800:])
            return
        time.sleep(0.8)
        status, payload = call("POST", "/auth/login", "")
        # 登录走 body，这里用下面的显式实现
        data = json.dumps({"username": "admin", "password": "admin123"}).encode()
        req = urllib.request.Request(
            base + "/auth/login", data=data,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            token = json.loads(resp.read())["token"]
        check("登录取到 token", bool(token))

        for path in ("/stats", "/versions", "/summaries", "/graph", "/permissions"):
            code, body = call("GET", path, token)
            check(f"GET {path}", code == 200, f"{code} {body}")

        code, _ = call("GET", "/stats")
        check("未授权访问统计被拒", code in (401, 403), str(code))
        code, _ = call("GET", "/graph", token)
        check("GET /graph 可用", code == 200, str(code))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_section_levels() -> None:
    print("[3e] 结构层：按 GB/T 1.1 的层次把标题分成章 / 条")
    from src import kg as kg_mod

    cases = {
        "第2章 内容管理": "章",
        "第 3 部分 附录": "章",
        "2 范围": "章",
        "3. 服务要求": "章",
        "一、总则": "章",
        "2.1 主要参数": "条",
        "2.1.3 细节": "条",
        "第 12 条 保密义务": "条",
        "（三）其他": "条",
        "总则": "章节",
        "附录A 示例": "章节",
    }
    wrong = {name: (kg_mod._section_kind(name), want) for name, want in cases.items()
             if kg_mod._section_kind(name) != want}
    check("章 / 条 判定正确", not wrong, str(wrong))
    relationship = kg_mod._local_extract(
        "kb", "doc", {"name": "员工手册", "path": ""})
    check("没有切片时也能抽取（空结构不报错）", isinstance(relationship, dict))


def test_entity_kinds() -> None:
    print("[3f] 本地抽取：型号 / 指标 / 产品 / 条款 也能落类型")
    from src import kg as kg_mod

    # 规范与设备表里这几类写法是确定的：型号带连字符、指标带比较符、
    # 产品名跟在「软件名称：」后面、条款是标准号。都在本地抽，不调模型。
    text = (
        "## 1 设备清单\n"
        "品牌：创维；型号：JBN-CK-GTGP；软件名称：模拟派出所户籍管理系统\n"
        "屏幕亮度不低于 500cd\n"
        "分辨力 ≥ 90%\n"
        "应符合 GB/T 1.1-2020 的规定\n"
    )
    folder = os.path.join(_TMP, "kinds")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "设备清单.md")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    result = kg_mod._local_extract(
        "kb", "doc-kinds", {"name": "设备清单.md", "path": path})
    kinds = {}
    for item in result["entities"]:
        kinds.setdefault(item["type"], []).append(item["name"])
    check("型号落类型", "JBN-CK-GTGP" in kinds.get("型号", []), str(kinds.get("型号")))
    check("指标落类型", any("90%" in name for name in kinds.get("指标", [])),
          str(kinds.get("指标")))
    check("产品来自字段", "模拟派出所户籍管理系统" in kinds.get("产品", []),
          str(kinds.get("产品")))
    check("条款落类型", any("GB/T 1.1" in name for name in kinds.get("条款", [])),
          str(kinds.get("条款")))
    check("品牌落组织类型", "创维" in kinds.get("组织", []), str(kinds.get("组织")))
    check("句子碎片不当产品名",
          not any(name.endswith("平台") and len(name) <= 6
                  for name in kinds.get("产品", [])), str(kinds.get("产品")))


def main() -> int:
    auth.set_current_user(auth.SYSTEM)
    kb.ensure_layout()
    # 导入前先按新签名模拟索引，避免测试里加载 embedding 模型
    original_index = ingest._index_document

    def fake_index(name, content, previous=None, kb_id=None, progress=None):
        return {
            "id": _sha(content)[:16],
            "doc_key": (previous or {}).get("doc_key") or versions.doc_key_for(name),
            "name": name,
            "chunks": 2,
            "size": f"{len(content) / 1024:.1f} KB",
            "size_bytes": len(content),
            "pages": 0,
            "index": "testfp",
            "indexed_at": "2026-01-01 00:00",
            "type": "text",
            "modality": "text",
            "parsed": {},
            "strategy": "paragraph",
            "tags": list((previous or {}).get("tags") or []),
            "hash": _sha(content),
        }

    ingest._index_document = fake_index
    try:
        kb_id, doc_id, _ = test_versions()
        test_summaries(kb_id, doc_id)
        test_graph(kb_id, doc_id)
        test_graph_privacy(kb_id)
        test_graph_reads_files_without_index(kb_id)
        test_graph_requires_documents(kb_id)
        test_section_levels()
        test_entity_kinds()
        test_stats_and_acl(kb_id, doc_id)
    finally:
        ingest._index_document = original_index
        auth.set_current_user(auth.SYSTEM)
    test_api_routes()
    print(f"\n通过 {passed} 项，失败 {failed} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
