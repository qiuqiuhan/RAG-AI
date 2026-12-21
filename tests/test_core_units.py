"""关键模块单元测试：限流令牌桶 / 文本清洗 / 忠实度判定 / 熔断与故障转移。

这几个模块此前只被端到端脚本间接覆盖，回归点很难定位。这里用纯内存、
无外部服务的方式单测它们的边界行为，供 CI 快速发现关键回归。

    .venv/Scripts/python.exe tests/test_core_units.py
"""

from __future__ import annotations

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-units-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""
os.environ["DATABASE_URL"] = ""
os.environ["RATE_LIMIT_ENABLED"] = "true"
os.environ["RATE_LIMIT_RPM"] = "60"
os.environ["RATE_LIMIT_BURST"] = "2"
os.environ["CIRCUIT_BREAKER_ENABLED"] = "true"
os.environ["CIRCUIT_FAILURE_THRESHOLD"] = "2"
os.environ["CIRCUIT_RECOVERY_SECONDS"] = "1"
os.environ["FAILOVER_CHAIN"] = "p1,p2,p3"

from src import faithfulness as ff  # noqa: E402
from src import ratelimit, resilience, text_utils  # noqa: E402

passed, failed = 0, 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def test_ratelimit() -> None:
    print("\n[限流令牌桶]")
    ratelimit.reset()
    check("未配置 key 放行", ratelimit.allow("") is True)

    # burst=2：前两次放行，第三次被拒；不从 Redis 拿状态（REDIS_URL 为空）
    check("第 1 次放行", ratelimit.allow("u1", rpm=60, burst=2) is True)
    check("第 2 次放行", ratelimit.allow("u1", rpm=60, burst=2) is True)
    check("超出 burst 被拒", ratelimit.allow("u1", rpm=60, burst=2) is False)
    snap = {row["key"]: row for row in ratelimit.snapshot()}
    check("快照记录拒绝次数", snap["u1"]["rejected"] == 1, str(snap))
    try:
        ratelimit.check("u1", rpm=60, burst=2)
        check("check 抛 RateLimited", False)
    except ratelimit.RateLimited:
        check("check 抛 RateLimited", True)

    # 不同 key 互不干扰
    check("其他 key 不受影响", ratelimit.allow("u2", rpm=60, burst=2) is True)
    ratelimit.reset()
    check("reset 清桶", ratelimit.stats()["buckets"] == 0, str(ratelimit.stats()))


def test_text_utils() -> None:
    print("\n[文本清洗与表格]")
    check("空白折叠", text_utils.squash_ws("a  \n\t b") == "a b")
    check("竖线转义", text_utils.md_cell("a|b") == "a\\|b", text_utils.md_cell("a|b"))
    check("换行转空格", text_utils.md_cell("a\nb") == "a b")
    grid = text_utils.grid_markdown([["h1", "h2"], ["a", "b"]])
    check("表格生成", "| h1 | h2 |" in grid and "| a | b |" in grid, grid)

    table = "| 序号 | 名称 |\n| --- | --- |\n" + "\n".join(
        f"| {i} | 物料{i} |" for i in range(1, 9)
    )
    parts = text_utils.split_markdown_table(table, chunk_size=120)
    check("长表被拆分", len(parts) >= 2, str(len(parts)))
    check("每片都有表头", all("| 序号 | 名称 |" in part for part in parts))


def test_faithfulness() -> None:
    print("\n[忠实度与幻觉判定]")
    check("切句忽略纯引用标记", ff.split_sentences("第一句。[1]") == ["第一句"],
          str(ff.split_sentences("第一句。[1]")))
    check("切句不产生空句", all(ff.split_sentences("A。！B")), str(ff.split_sentences("A。！B")))
    evidence = "整机保修 3 年，屏幕面板保修 2 年。"
    check("完全有据", ff.sentence_grounding("整机保修 3 年", evidence) > 0.9)
    check("完全无据", ff.sentence_grounding("公司股票代码是 999999", evidence) < 0.2)
    grounded = ff.groundedness("整机保修 3 年。公司即将上市。", [evidence])
    check("无据句被标出", len(grounded["unsupported"]) == 1, str(grounded))
    check("忠实度分数在 0~1", 0 <= grounded["score"] <= 1)

    # 单字符数字（如「3 年」的 3）按设计忽略，带单位的「5万元」应被识别
    nums = ff.number_consistency("保修 36 个月，需 5万元。", ["整机保修 36 个月。"])
    check("数字被抽取", "36" in nums["numbers"] and "5万" in nums["numbers"], str(nums))
    check("无据数字被识别", "5万" in nums["unsupported"], str(nums))
    check("千分位归一化", ff.normalize_number("3,840") == "3840")
    risk = ff.detect_hallucination("公司股价必涨到 999 元。", [evidence])
    check("幻觉风险为 high", risk["risk"] == "high", str(risk))


def test_resilience() -> None:
    print("\n[熔断与故障转移]")
    resilience.reset()
    pid = "unit-profile"
    check("初始允许", resilience.allow(pid) is True)
    resilience.record_failure(pid, RuntimeError("boom"))
    check("一次失败仍允许", resilience.allow(pid) is True)
    resilience.record_failure(pid, RuntimeError("boom2"))
    check("达到阈值后熔断", resilience.allow(pid) is False)
    states = {row["id"]: row for row in resilience.status()["profiles"]}
    check("熔断状态为 open", states.get(pid, {}).get("state") == "open", str(states))

    def raises(profile_id, **kwargs):
        raise RuntimeError("nope")

    try:
        resilience.guard(pid, lambda: "ok")
        check("熔断时快速失败", False)
    except resilience.CircuitOpen:
        check("熔断时快速失败", True)

    resilience.reset(pid)
    check("手动复位可用", resilience.allow(pid) is True)
    check("guard 成功路径", resilience.guard(pid, lambda: 42) == 42)

    # 显式链保序去重；不再用 profiles() 过滤，临时档案不会被静默丢掉
    chain = resilience.chain(["p1", "p2", "p1", ""])
    check("显式链去重保序", chain == ["p1", "p2"], str(chain))

    calls: list[str] = []

    def invoke(profile_id, **kwargs):
        calls.append(profile_id)
        if profile_id == "p1":
            raise RuntimeError("down")
        return profile_id

    resilience.reset()
    result = resilience.failover(invoke, ["p1", "p2"])
    check("故障转移到下一个档案", result == "p2" and calls == ["p1", "p2"], str(calls))

    def always_fail(profile_id, **kwargs):
        raise ValueError("all down")

    try:
        resilience.failover(always_fail, ["p1"])
        check("全部失败抛错", False)
    except resilience.AllProfilesFailed as exc:
        check("全部失败抛错", "p1" in str(exc), str(exc))


def main() -> int:
    test_ratelimit()
    test_text_utils()
    test_faithfulness()
    test_resilience()
    print(f"\n通过 {passed}，失败 {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
