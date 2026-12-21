"""统一测试入口：一条命令跑完全部自检脚本，并汇总结果。

项目的测试是自执行的独立脚本（自建 check() + sys.exit），没有用 pytest，
所以这里用子进程逐个跑，既保留现有断言，又给出统一的通过/失败汇总。

用法：
    python run_tests.py                 # 跑全部
    python run_tests.py --list          # 只看有哪些套件
    python run_tests.py test_documents  # 只跑某个（按文件名匹配）
    python run_tests.py --quick         # 跳过慢的（API / 压测）

每个脚本用临时 MYRAG_DATA_DIR 自己隔离，互不干扰；某个失败不影响后续套件。
退出码：全部通过 0，有失败 1。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TESTS = ROOT / "tests"

# 按依赖/耗时排序：先纯逻辑，后带 HTTP 的
SUITES = [
    ("test_features", "基础功能", False),
    ("test_documents", "文档处理", False),
    ("test_isolation", "多租户隔离", False),
    ("test_security_isolation", "安全与数据隔离治理", True),
    ("test_governance_guards", "治理红线（权限/并发/恢复）", False),
    ("test_storage_governance", "文档与向量存储治理", False),
    ("test_core_units", "关键模块单元测试", False),
    ("test_routes", "HTTP 路由表", False),
    ("test_retrieval_protocol", "统一检索协议", False),
    ("test_model_adapter", "统一模型适配层", False),
    ("test_migration_backup", "数据库迁移与备份恢复", False),
    ("test_api_platform", "API 平台", True),
    ("test_union", "联合检索", False),
    ("test_union_api", "联合检索 API", True),
    ("test_platform_ops", "平台运维", False),
    ("test_knowledge_mgmt", "知识管理", False),
    ("test_nebula", "星云知识图谱", False),
    ("test_ai_capabilities", "AI 能力", False),
    ("test_advanced_rag", "高级 RAG", False),
    ("test_knowledge_ops", "智能知识运营", False),
    ("test_integrations", "企业集成", False),
    ("test_decisions", "AI 智能决策", False),
    ("test_ecosystem", "平台生态", False),
    ("test_frontier", "前沿 RAG", False),
    ("test_productization", "产品化", True),
    ("test_production", "企业级生产化", False),
    ("test_golden_dataset", "Golden Dataset 回归", True),
    ("test_ui_playwright", "Playwright UI 冒烟", True),
]


def list_suites() -> None:
    print(f"{'套件':<22}{'说明':<16}  文件")
    for name, label, _ in SUITES:
        path = TESTS / f"{name}.py"
        print(f"{name:<22}{label:<16}  {path.name if path.exists() else '（缺失）'}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MyRAG 全套自检")
    parser.add_argument("names", nargs="*", help="只跑匹配的套件名（可多个）")
    parser.add_argument("--list", action="store_true", help="列出套件")
    parser.add_argument("--quick", action="store_true", help="跳过带 HTTP 的慢套件")
    parser.add_argument("--verbose", "-v", action="store_true", help="显示每个套件的完整输出")
    args = parser.parse_args(argv)

    if args.list:
        list_suites()
        return 0

    selected = [
        item for item in SUITES
        if (not args.names or any(name in item[0] for name in args.names))
        and not (args.quick and item[2])
    ]
    if not selected:
        print("没有匹配的测试套件。", file=sys.stderr)
        return 1

    python = sys.executable
    results = []
    started = time.time()
    for name, label, _ in selected:
        path = TESTS / f"{name}.py"
        if not path.exists():
            results.append((name, label, False, "文件缺失"))
            print(f"[跳过] {name}（{label}）：文件不存在")
            continue
        print(f"\n{'=' * 60}\n▶ {name} · {label}\n{'=' * 60}")
        t0 = time.time()
        env = dict(os.environ)
        env.setdefault("MYRAG_DATA_DIR", str(ROOT / "data"))
        try:
            proc = subprocess.run(
                [python, str(path)],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
            )
            ok = proc.returncode == 0
            detail = ""
            if not ok:
                detail = (proc.stdout or "")[-3000:] + (proc.stderr or "")[-1000:]
            if args.verbose or not ok:
                print(proc.stdout or "", end="")
                if proc.stderr:
                    print(proc.stderr, end="", file=sys.stderr)
            results.append((name, label, ok, detail))
        except subprocess.TimeoutExpired:
            results.append((name, label, False, "超时 300s"))
            print(f"  ✗ {name} 超时")
        print(f"  [{round(time.time() - t0, 1)}s]")

    print(f"\n{'=' * 60}\n汇总（总耗时 {round(time.time() - started, 1)}s）\n{'=' * 60}")
    passed = failed = 0
    for name, label, ok, detail in results:
        mark = "✓" if ok else "✗"
        print(f"  {mark} {name:<22} {label}")
        if not ok and detail:
            print(f"      {detail[:500]}")
        passed += int(ok)
        failed += int(not ok)
    print(f"\n通过 {passed} / {len(results)}，失败 {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
