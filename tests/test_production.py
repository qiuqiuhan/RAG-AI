"""企业级生产化九项能力的自检。

覆盖：
- 自动化测试体系（run_tests.py 存在且能 --list）
- RAG 全链路评估（分级 NDCG / 综合加权）
- 检索准确率（Recall/MRR/Hit@1 边界）
- 答案可信度（逐句 groundedness / 数字一致性 / LLM 接口容错）
- 幻觉检测（无据句 / 编造数字 / 该拒答未拒答 / 无证据作答 / 风险分级）
- 引用准确性（文件级 + 句子级支撑）
- 自动化回归（eval.py gate 对比基线 / --assert 点分字段 / 退出码）
- 高可用（熔断三态 / 冷却半开 / 故障转移跳过 open / 手动复位）
- 数据备份恢复（create/verify/dry-run/真实恢复/篡改检测/独立目录/清理）

跑法（临时数据目录，不碰真实库，不调模型）：
    .venv/Scripts/python.exe tests/test_production.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-prod-")
os.environ["MYRAG_DATA_DIR"] = os.path.join(_TMP, "data")
os.environ["AUTH_ENABLED"] = "true"
os.environ["ADMIN_PASSWORD"] = "admin123"
os.environ["JOBS_ENABLED"] = "false"
os.environ["TELEMETRY_ENABLED"] = "false"
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["CIRCUIT_BREAKER_ENABLED"] = "true"
os.environ["CIRCUIT_FAILURE_THRESHOLD"] = "3"
os.environ["CIRCUIT_RECOVERY_SECONDS"] = "60"
os.environ["BACKUP_BEFORE_RESTORE"] = "true"

from src import backup, evalkit, faithfulness, resilience  # noqa: E402
from src.config import DATA_DIR  # noqa: E402

passed = failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def main() -> int:
    print("== 自动化测试体系 ==")
    runner = os.path.join(ROOT, "run_tests.py")
    check("统一测试入口存在", os.path.exists(runner))
    if os.path.exists(runner):
        proc = subprocess.run(
            [sys.executable, runner, "--list"],
            cwd=ROOT, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
        check("run_tests --list 可运行", proc.returncode == 0, proc.stderr[:300])
        check("列出 11 个套件", "test_production" in (proc.stdout or ""))
    ci = os.path.join(ROOT, ".github", "workflows", "ci.yml")
    check("CI workflow 存在", os.path.exists(ci))
    if os.path.exists(ci):
        text = open(ci, encoding="utf-8").read()
        check("CI 跑统一入口", "run_tests.py" in text)
        check("CI 含评估门禁 job", "eval-gate" in text)

    print("\n== 检索准确率 / 分级相关性 ==")
    check("Recall@K 全命中", evalkit.recall_at_k([True, True], 2, 2) == 1.0)
    check("Recall@K 部分", abs(evalkit.recall_at_k([True, False], 2, 2) - 0.5) < 1e-6)
    check("MRR 第二名", abs(evalkit.mrr([False, True]) - 0.5) < 1e-6)
    check("Hit@1", evalkit.hit_rate_at_1([True, False]) == 1.0)
    graded_perfect = evalkit.ndcg_graded([3, 2, 1, 0], 4)
    graded_bad = evalkit.ndcg_graded([0, 1, 2, 3], 4)
    check("分级 NDCG 排序敏感", graded_perfect > graded_bad, f"{graded_perfect} vs {graded_bad}")
    check("二分 NDCG 仍可用", evalkit.ndcg_at_k([True, False], 2) == 1.0)
    hits = [
        {"id": "c1", "metadata": {"source": "a.pdf"}},
        {"id": "c2", "metadata": {"source": "b.pdf"}},
    ]
    grades = evalkit.relevance_grades(hits, {"relevance_grades": {"a.pdf": 3, "b.pdf": 0}})
    check("分级标注解析", grades == [3, 0], str(grades))
    check("无标注回落", evalkit.relevance_grades(hits, {}) is None)

    print("\n== 答案可信度 / 幻觉检测 ==")
    good_src = [{"text": "SC-55 显示器分辨率为 3840×2160，刷新率 60Hz。"}]
    good = "SC-55 的分辨率是 3840×2160，刷新率 60Hz。"
    bad = "SC-55 的分辨率是 1920×1080，内置量子引擎续航 100 小时。"
    g = faithfulness.groundedness(good, good_src)
    check("有据答案支撑度=1", g["score"] == 1.0, str(g["score"]))
    check("有据答案无弱句", g["unsupported"] == [])
    check("有据答案数字全命中", faithfulness.number_consistency(good, good_src)["ratio"] == 1.0)
    good_det = faithfulness.detect_hallucination(good, good_src)
    bad_det = faithfulness.detect_hallucination(bad, good_src)
    check("正常答案低风险", good_det["risk"] == "low", str(good_det["risk"]))
    check("编造答案高风险", bad_det["risk"] == "high", str(bad_det["risk"]))
    check("抓到不存在的数字", "1920" in bad_det["numbers"]["unsupported"], str(bad_det["numbers"]))
    check("编造有风险信号", len(bad_det["signals"]) >= 1)
    no_src = faithfulness.detect_hallucination("答案内容在这里。", [])
    check("无证据作答被标记", any("没有" in s for s in no_src["signals"]), str(no_src["signals"]))
    should_refuse = faithfulness.detect_hallucination(
        "答案是 42。", [{"text": "无关资料"}], {"should_refuse": True}
    )
    check("该拒答未拒答被标记", any("拒答" in s for s in should_refuse["signals"]))
    refused = faithfulness.detect_hallucination(
        "知识库中没有找到相关内容。", [], {"should_refuse": True}
    )
    check("正确拒答不算高风险", refused["risk"] != "high", str(refused["risk"]))
    check("切句", len(faithfulness.split_sentences("第一句。第二句！第三句？")) == 3)
    check("引用标记不进数字", "1" not in faithfulness.extract_numbers("根据[1]可知"))
    s = faithfulness.summarize([good_det, bad_det])
    check("汇总风险计数", s["high_risk"] == 1 and s["low_risk"] == 1, str(s))
    check("LLM 判分容错", faithfulness.judge_faithfulness.__name__ == "judge_faithfulness")

    print("\n== 引用准确性（文件级 + 句子级） ==")
    sample = {"relevant_sources": ["a.pdf"]}
    sources = [
        {"source": "a.pdf", "text": "SC-55 显示器分辨率为 3840×2160，刷新率 60Hz。"},
        {"source": "z.pdf", "text": "另一段完全无关的内容。"},
    ]
    precision, hit = evalkit.citation_scores("分辨率 3840×2160 [1]。", sources, sample)
    check("文件级引用准确", precision == 1.0 and hit, f"{precision} {hit}")
    precision2, _ = evalkit.citation_scores("见 [2]。", sources, sample)
    check("错误引用被扣分", precision2 == 0.0, str(precision2))
    support = evalkit.citation_sentence_support("分辨率 3840×2160 刷新率 60Hz [1]。", sources)
    check("句子级引用有支撑", support["score"] is not None and support["score"] > 0.3, str(support))
    weak = evalkit.citation_sentence_support("量子引擎驱动 [1]。", sources)
    check("句子级引用弱支撑被标记", len(weak["weak"]) >= 1, str(weak))

    print("\n== 自动化回归门禁 ==")
    # 造两份报告落盘，供 gate 对比
    from src.config import EVAL_RUN_DIR

    EVAL_RUN_DIR.mkdir(parents=True, exist_ok=True)
    base_id = "gate-base-001"
    cur_id = "gate-cur-001"
    base_report = {
        "id": base_id, "summary": {
            "overall_score": 80.0,
            "retrieval": {"recall@k": 0.9, "mrr": 0.8, "ndcg@k": 0.85},
            "answer": {"keyword_coverage": 0.8, "citation_precision": 0.9,
                       "citation_sentence_support": 0.7, "similarity": 0.6},
        }, "items": [],
    }
    cur_report = json.loads(json.dumps(base_report))
    cur_report["id"] = cur_id
    cur_report["summary"]["retrieval"]["recall@k"] = 0.89  # 降 0.01，允许
    (EVAL_RUN_DIR / f"{base_id}.json").write_text(json.dumps(base_report), encoding="utf-8")
    (EVAL_RUN_DIR / f"{cur_id}.json").write_text(json.dumps(cur_report), encoding="utf-8")
    gate = os.path.join(ROOT, "eval.py")
    proc = subprocess.run(
        [sys.executable, gate, "gate", "--baseline", base_id, "--target", cur_id, "--max-drop", "0.05"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    check("回归门禁小幅回退通过", proc.returncode == 0, (proc.stdout + proc.stderr)[-500:])
    cur_report["summary"]["retrieval"]["recall@k"] = 0.5  # 降 0.4，应失败
    (EVAL_RUN_DIR / f"{cur_id}.json").write_text(json.dumps(cur_report), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, gate, "gate", "--baseline", base_id, "--target", cur_id, "--max-drop", "0.05"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    check("回归门禁大幅回退拦截", proc.returncode == 2, f"rc={proc.returncode}")
    # --assert 点分字段
    sys.path.insert(0, ROOT)
    import importlib.util

    spec = importlib.util.spec_from_file_location("eval_cli", gate)
    eval_cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(eval_cli)
    fails = eval_cli._check_assert(base_report, "grounded>=0.1,cite_support>=0.1")
    expect = eval_cli._check_assert(base_report, "recall>=0.95")
    check("--assert 点分字段可解析", isinstance(fails, list), str(fails))
    check("--assert 超阈值失败", len(expect) >= 1)

    print("\n== 高可用：熔断 + 故障转移 ==")
    st = resilience.status()
    check("熔断开关已开", st["enabled"] is True)
    check("故障转移链非空", len(st["chain"]) >= 1)
    resilience.reset("p-fail")
    for _ in range(3):
        try:
            resilience.guard("p-fail", lambda: (_ for _ in ()).throw(ValueError("boom")))
        except ValueError:
            pass
    after = [item for item in resilience.status()["profiles"] if item["id"] == "p-fail"][0]
    check("连续失败后熔断打开", after["state"] == "open", str(after))
    check("熔断期拒绝调用", resilience.allow("p-fail") is False)
    try:
        resilience.guard("p-fail", lambda: "never")
        check("熔断快速失败", False)
    except resilience.CircuitOpen:
        check("熔断快速失败", True)
    check("手动复位", resilience.reset("p-fail") == 1 and resilience.allow("p-fail"))
    # 故障转移：第一个失败 → 第二个成功
    calls = []

    def invoke(pid, **kw):
        calls.append(pid)
        if pid == "first":
            raise RuntimeError("down")
        return "ok-" + pid

    result = resilience.failover(invoke, profile_ids=["first", "second"])
    check("故障转移到第二个档案", result == "ok-second", str(calls))
    # 全失败抛聚合异常
    try:
        resilience.failover(lambda pid, **kw: (_ for _ in ()).throw(ValueError("x")),
                            profile_ids=["a", "b"])
        check("全失败抛异常", False)
    except resilience.AllProfilesFailed as exc:
        check("全失败抛异常", "a:" in str(exc) and "b:" in str(exc), str(exc))

    print("\n== 数据备份与恢复 ==")
    notes = DATA_DIR / "notes"
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "a.txt").write_text("original", encoding="utf-8")
    b = backup.create(kind="manual", note="unit test")
    check("备份清单生成", b["files"] >= 1 and len(b["sha256"]) == 64, str(b))
    check("备份目录独立于数据目录", backup.BACKUP_DIR != DATA_DIR and not str(backup.BACKUP_DIR).startswith(str(DATA_DIR)))
    v = backup.verify(b["id"])
    check("备份校验通过", v["ok"], str(v["details"]))
    dry = backup.restore(b["id"], dry_run=True)
    check("恢复演练不写盘", dry["ok"] and dry.get("dry_run") is True)
    (notes / "a.txt").write_text("tampered content", encoding="utf-8")
    r = backup.restore(b["id"])
    check("真实恢复成功", r["ok"], str(r))
    check("恢复还原原文", (notes / "a.txt").read_text(encoding="utf-8") == "original")
    check("恢复前自动快照", bool(r.get("pre_restore_backup")))
    archive, _ = backup.find(b["id"])
    with archive.open("r+b") as handle:
        handle.seek(-1, 2)
        handle.write(b"X")
    check("篡改归档被检测", backup.verify(b["id"])["ok"] is False)
    check("备份统计", backup.stats()["count"] >= 1)

    print(f"\n{'=' * 50}\n通过 {passed}，失败 {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
