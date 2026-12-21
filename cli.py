"""MyRAG 命令行版：不依赖浏览器，直接在终端里问答。

用法：
    python cli.py                      进入交互模式
    python cli.py -q "屏幕尺寸是多少"     问一句就退出
    python cli.py --upload a.pdf b.docx 导入文件
    python cli.py --list                查看知识库
    python cli.py --rebuild             重建索引

交互模式内可用命令：/help /list /upload /del /rebuild /clear /quit
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from src.term import (
    bold,
    cyan,
    dim,
    green,
    hr,
    red,
    set_color,
    setup_console,
    yellow,
)

BASE_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# 展示
# ---------------------------------------------------------------------------


def show_sources(sources: list[dict]) -> None:
    if not sources:
        return
    print()
    print(dim("参考资料"))
    for item in sources:
        location = item["source"]
        if item.get("page"):
            location += f" · 第 {item['page']} 页"
        if item.get("section"):
            location += f" · {item['section']}"

        score_bits = []
        if item.get("rerank_score") is not None:
            score_bits.append(f"重排 {item['rerank_score']:.2f}")
        elif item.get("similarity"):
            score_bits.append(f"相似度 {item['similarity'] * 100:.0f}%")
        if item.get("bm25"):
            score_bits.append("关键词命中")
        score = dim(" | ".join(score_bits))

        head = f"  [{item['index']}] {location}"
        if score:
            head += f"  ({score})"
        print(head)
        print(dim(f"      {item['snippet']}"))


def _parse_bits(parsed: dict | None) -> str:
    """导入结果里的解析摘要：「 · 2 表 · 4 标题」。"""
    if not parsed:
        return ""
    bits = []
    if parsed.get("tables"):
        bits.append(f"{parsed['tables']} 表")
    if parsed.get("vision"):
        bits.append(f"{parsed['vision']} 图述")
    if parsed.get("ocr"):
        bits.append("OCR")
    if parsed.get("headings"):
        bits.append(f"{parsed['headings']} 标题")
    return " · " + " · ".join(bits) if bits else ""


def show_documents(documents: list[dict], stale_ids: set[str]) -> None:
    if not documents:
        print(yellow("知识库还是空的。用 /upload <文件路径> 导入文档。"))
        return

    print(bold(f"知识库共 {len(documents)} 份文档"))
    for index, doc in enumerate(documents, start=1):
        flag = red(" [索引已过期]") if doc.get("id") in stale_ids else ""
        meta = (
            f"{doc.get('chunks', 0)} 个片段"
            f"{_parse_bits(doc.get('parsed'))} · "
            f"{doc.get('size', '?')} · "
            f"{doc.get('indexed_at', '')}"
        )
        print(f"  {index:2d}. {doc['name']}{flag}")
        print(f"      {dim(meta)}")
    if stale_ids:
        print(dim("\n  索引过期是换了嵌入模型或切片参数导致的，执行 /rebuild 可修复。"))


# ---------------------------------------------------------------------------
# 问答
# ---------------------------------------------------------------------------


def ask(question: str, history: list[dict]) -> dict | None:
    """检索 + 流式生成。返回本轮消息，检索落空时返回 None。"""
    from src.rag import prepare_answer, stream_completion, RAGError
    from src.vector_store import EmbeddingError

    try:
        prepared = prepare_answer(question, history)
    except EmbeddingError as exc:
        print(red(f"检索失败：{exc}"))
        return None
    except Exception as exc:
        print(red(f"检索失败：{type(exc).__name__}: {exc}"))
        return None

    if not prepared["hits"] and not prepared["messages"]:
        print(prepared["message"])
        return None

    print()
    started = time.time()
    pieces: list[str] = []
    try:
        for piece in stream_completion(prepared["messages"]):
            pieces.append(piece)
            sys.stdout.write(piece)
            sys.stdout.flush()
    except RAGError as exc:
        if pieces:
            print()
        print(red(f"\n{exc}"))
        return None
    except KeyboardInterrupt:
        print(dim("\n（已中断）"))
        # 中断也要把已生成的部分记进历史，否则下一轮问「它呢」会指向空
        return {"answer": "".join(pieces), "sources": prepared["sources"]}

    print()
    elapsed = time.time() - started
    answer = "".join(pieces)
    print(dim(f"  {len(answer)} 字 / {elapsed:.1f}s"))
    show_sources(prepared["sources"])

    return {"answer": answer, "sources": prepared["sources"]}


# ---------------------------------------------------------------------------
# 命令
# ---------------------------------------------------------------------------


HELP_TEXT = f"""
{bold('命令')}
  /upload <路径> [更多路径…]   导入文档（PDF / DOCX / TXT / MD / 图片）
  /list                        查看当前知识库文档
  /del <编号>                  删除文档（编号来自 /list）
  /rebuild                     只更新索引过期的文档
  /rebuild --all               重建全部索引
  /kb                          查看知识库列表
  /kb new <名称>               新建并切换
  /kb use <名称或 ID>          切换知识库
  /skills                      列出可用技能
  /skill <id> [问题]           执行一个技能（如 /skill doc_summary）
  /tools                       查看插件（工具）清单与开关
  /agent [on|off]              切换 Agent 模式（模型自己选工具）
  /clear                       清空当前对话上下文
  /help                        显示这份帮助
  /quit                        退出

{bold('提示')}
  · 直接输入问题即可提问，追问会先改写成完整问句再检索
  · 路径带空格时请用引号包起来
"""


def cmd_skills() -> None:
    from src.skills import list_skills

    items = list_skills()
    if not items:
        print(yellow("没有可用技能：skills/ 目录下需要有 skill.json。"))
        return
    print(bold(f"技能中心（{len(items)} 个）"))
    for item in items:
        print(f"  {item.icon} {bold(item.id)}  {item.name}  {dim(item.category)}")
        print(dim(f"      {item.description}"))


def cmd_skill(args: list[str], history: list[dict]) -> dict | None:
    from src.skills import SkillError, answer_skill, list_skills

    if not args:
        cmd_skills()
        print(dim("  用法：/skill <id> [问题]"))
        return None

    skill_id = args[0]
    question = " ".join(args[1:])
    if not question:
        try:
            skill = next(item for item in list_skills() if item.id == skill_id)
        except StopIteration:
            print(red(f"× 找不到技能 {skill_id}"))
            return None
        if any(item.type == "question" and item.required for item in skill.inputs):
            print(yellow(f"{skill.name} 需要补充一句要求：/skill {skill_id} <你的要求>"))
            return None
        question = "（无补充要求，按默认要求处理）"

    print(dim(f"  正在执行技能 {skill_id} …"))
    try:
        result = answer_skill(skill_id, {"question": question}, history=history)
    except SkillError as exc:
        print(red(f"× {exc}"))
        return None
    except Exception as exc:
        print(red(f"× 技能执行失败：{type(exc).__name__}: {exc}"))
        return None

    print()
    print(result["answer"])
    show_sources(result.get("sources") or [])
    return {"answer": result["answer"], "sources": result.get("sources") or []}


def cmd_tools() -> None:
    from src.agent import permissions, registry

    status = registry.status()
    print(bold(f"插件（{status['enabled']}/{status['total']} 已启用）"))
    for item in status["tools"]:
        mark = green("●") if item["enabled"] else dim("○")
        print(
            f"  {mark} {item['name']:16s} {dim(item['risk'].ljust(9))} "
            f"{dim(item['category'].ljust(8))}  {dim(item['summary'])}"
        )
    print(dim(f"\n  权限文件：{permissions.audit_path().parent / 'permissions.json'}"))
    print(dim("  高危工具请在网页界面的「工具与权限」里开启，命令行只做查看。"))


def cmd_workflows() -> None:
    from src import workflows

    items = workflows.list_workflows()
    if not items:
        print(yellow("还没有工作流。到网页右栏「工作流」模式里新建。"))
        return
    print(bold(f"工作流（{len(items)} 条）"))
    for item in items:
        print(f"  {bold(item['name'])}  {dim(f"{item['steps']} 步  {item['id']}")}")
        if item.get("description"):
            print(dim(f"      {item['description']}"))


def cmd_models() -> None:
    from src import models

    print(bold(f"模型档案（{len(models.profiles())} 个，当前 {models.describe()}）"))
    for item in models.profiles():
        mark = green("●") if item["id"] == models.active_id() else dim("○")
        print(f"  {mark} {item['id']:16s} {item.get('label', '')}  {dim(item.get('model', ''))}")
    routes = models.routes()
    active_routes = {k: v for k, v in routes.items() if v}
    if active_routes:
        print(bold("\n任务路由"))
        for task, pid in active_routes.items():
            print(f"  {models.TASK_LABEL.get(task, task):14s} → {pid}")


def cmd_memories() -> None:
    from src import auth, memory

    user = auth.current_user()
    uid = getattr(user, "id", "anon")
    stat = memory.stats(uid)
    print(bold(f"长期记忆（{stat['total']} 条，固定 {stat['pinned']}）"))
    for item in memory.list_memories(uid, kb_id=None):
        pin = "★ " if item["pinned"] else "  "
        print(f"  {pin}{dim(memory.KIND_LABEL.get(item['kind'], item['kind']))} "
              f"{item['content'][:70]}")


def cmd_usage(period: str = "month") -> None:
    from src import usage

    overview = usage.overview(period)
    print(bold(f"用户使用量（{overview['period']}）"))
    print(
        f"  活跃用户 {green(str(overview['users']))} · API 请求 {overview['api_requests']}"
        f" · Token {overview['tokens']} · 费用 ¥{overview['cost']:.2f}"
    )
    rows = usage.by_user(period)
    for item in rows:
        print(
            f"  {bold(item['username']):20s} 请求 {item['api_requests']:>6} · "
            f"Token {item['tokens']:>9} · ¥{item['cost']:.2f}"
        )
    if overview["warnings"]:
        print(yellow(f"  配额告警：{len(overview['warnings'])} 人超额"))
    print(dim(f"  配额硬限制：{'开' if overview['enforced'] else '关（仅告警）'}"))


def cmd_api_stats(hours: int = 24) -> None:
    from src import api_usage

    stats = api_usage.stats(hours=hours)
    print(bold(f"HTTP API 调用统计（近 {hours} 小时）"))
    print(
        f"  请求 {green(str(stats['total']))} · 错误率 {stats['error_rate'] * 100:.1f}%"
        f" · P50 {stats['p50_ms']}ms · P95 {stats['p95_ms']}ms"
    )
    print(bold("  按端点："))
    for ep, val in list(stats["by_endpoint"].items())[:15]:
        print(f"    {ep:38s} {val['calls']:>6} 次 / {val['errors']} 错 / {val['avg_ms']}ms")


def cmd_system_logs(log: str = "app", level: str = "", keyword: str = "") -> None:
    from src import log_viewer

    counts = log_viewer.level_summary(log)
    print(bold(f"系统日志 · {log}.log（级别分布 {counts}）"))
    for line in log_viewer.read(log, level=level, keyword=keyword, limit=100):
        print(f"  {dim(line['ts'])} {line['level']:<8} [{line['logger']}] {line['message']}")


def cmd_roles() -> None:
    from src import rbac

    summary = rbac.summary()
    print(bold(f"角色与功能权限（RBAC {'开' if summary['enabled'] else '关'}）"))
    for role, info in summary["roles"].items():
        labels = [rbac.CAP_LABEL.get(c, c) for c in info["caps"]]
        print(f"  {bold(info['label']):8s} ({len(labels)} 项): {', '.join(labels[:8])}"
              + (" ..." if len(labels) > 8 else ""))


def cmd_circuit() -> None:
    from src import resilience

    state = resilience.status()
    print(bold(f"模型熔断（{'开' if state['enabled'] else '关'}）"))
    print(f"  失败阈值 {state['threshold']} · 冷却 {state['recovery_s']}s")
    print(f"  故障转移顺序：{' → '.join(state['chain'])}")
    if state["profiles"]:
        for item in state["profiles"]:
            mark = red("●") if item["state"] == "open" else green("○")
            print(
                f"  {mark} {bold(item['id']):16s} {item['state']:10s} "
                f"失败{item['fails']:>3}  冷却{item['cooldown_s']:>5}s  {item['last_error'][:40]}"
            )
    else:
        print(dim("  暂无熔断记录"))


def cmd_ops(action: str = "report") -> None:
    """智能知识运营：缺口 / 冲突 / 过期 / 重复 / 质量 / 反馈 / 同步。"""
    from src import kb as kbstore
    from src import knowledge_ops as ops

    kb_id = kbstore.active_kb_id()
    action = (action or "report").strip().lower()

    if action == "sync":
        report = ops.sync_inbox(kb_id, dry_run=False)
        ops.invalidate(kb_id)
        if not report["applied"] and not report["failed"]:
            print(dim("投放目录里没有需要同步的文件。"))
            return
        for item in report["applied"]:
            print(f"{green('✓')} {item['name']}：{item['status']} {item['message']}")
        for item in report["failed"]:
            print(f"{red('×')} {item['name']}：{item['error']}")
        return

    if action == "draft":
        made = ops.draft_from_feedback(kb_id, dry_run=False)
        print(green(f"✓ 已生成 {made['name']}（{made['drafts']} 条）"))
        print(dim("下一步：python cli.py --ops sync"))
        return

    if action == "gaps":
        data = ops.gap_analysis(kb_id)
        print(bold(f"知识缺口：{len(data['gaps'])} 组"))
        print(dim(
            f"  扫描 {data['stats']['scanned_questions']} 个问题 · "
            f"0 命中 {data['stats']['zero_hit']} 次 · 点踩 {data['stats']['bad_feedback']} 次"
        ))
        for row in data["gaps"]:
            print(f"  {yellow('▲')} {bold(row['topic'])}  覆盖率 {row['coverage']:.0%} · "
                  f"影响 {row['asked']} 次 · {row['suggestion']}")
        return

    if action == "conflicts":
        data = ops.conflicts(kb_id)
        print(bold(f"数值冲突：{len(data['conflicts'])} 处（{data['stats']['claims']} 条断言）"))
        for row in data["conflicts"]:
            values = " / ".join(f"{v['value']}{row['unit']}" for v in row["values"])
            print(f"  {red('●') if row['severity'] == 'high' else yellow('○')} "
                  f"{bold(row['attribute'])}：{values}  ← {'、'.join(row['documents'])}")
        return

    if action == "stale":
        data = ops.stale_documents(kb_id)
        print(bold(f"过期/待复核：{data['stats']['stale']} 份（高 {data['stats']['high']}）"))
        for row in data["stale"]:
            print(f"  {yellow('△')} {bold(row['name'])}  得分 {row['score']:.0%}")
            for reason in row["reasons"]:
                print(dim(f"      {reason}"))
        return

    if action in {"dups", "duplicates"}:
        data = ops.duplicates(kb_id)
        print(bold(f"重复文档：{len(data['documents'])} 对 · 重复片段 {len(data['chunks'])} 组"))
        for row in data["documents"]:
            print(f"  {yellow('≈')} 《{row['a']['name']}》 ≈ 《{row['b']['name']}》"
                  f"  相似度 {row['similarity']:.0%}")
        return

    if action == "quality":
        data = ops.quality_scores(kb_id)
        print(bold(f"质量评分：平均 {data['stats']['average']}（{data['stats']['grade']} 级）"))
        for row in data["documents"]:
            print(f"  {row['grade']}  {row['score']:5.1f}  {bold(row['name'])}")
            print(dim(f"      短板：{row['dimensions'][row['weakest']]['label']} · {row['advice']}"))
        return

    if action == "feedback":
        data = ops.feedback_insights(kb_id)
        stats = data["stats"]
        print(bold(f"反馈：{stats['total']} 条，好评 {stats['good']} / 差评 {stats['bad']}"))
        for topic in data["topics"]:
            print(f"  {yellow('▲')} {bold(topic['topic'])}（{topic['count']} 条）{topic['action']}")
        if stats["drafts"]:
            print(green(f"  有 {stats['drafts']} 条用户修正答案，可 --ops draft 生成补充文档"))
        return

    # 默认：看板
    report = ops.report(kb_id)
    counts = report["counts"]
    print(bold(f"知识健康度 {report['health']:.0f}（{report['grade']} 级）"))
    print(
        f"  缺口 {counts['gaps']} · 冲突 {counts['conflicts']} · 过期 {counts['stale']} · "
        f"重复 {counts['duplicate_documents']} · 平均质量 {counts['quality_average']} · "
        f"差评率 {counts['bad_rate']:.0%}"
    )
    if report["actions"]:
        print(bold("建议动作"))
        for item in report["actions"]:
            print(f"  P{item['priority']}  {item['title']}")
            print(dim(f"      {item['detail']}"))


def cmd_integrations(action: str = "list") -> None:
    """企业集成：查看状态 / 测试连通 / 拉取入库 / 生成 MCP 配置。"""
    from src import integrations as integ

    action = (action or "list").strip()
    lowered = action.lower()

    if lowered.startswith("test:"):
        name = action.split(":", 1)[1].strip()
        result = integ.test(name)
        mark = green("✓") if result.get("ok") else red("×")
        print(f"{mark} {name}：{result.get('detail') or result.get('error')}")
        return

    if lowered.startswith("sync:"):
        name = action.split(":", 1)[1].strip()
        result = integ.sync(name, dry_run=False)
        if not result.get("ok"):
            print(red(f"× {result.get('error')}"))
            return
        applied = result.get("applied") or []
        print(green(f"✓ {name}：入库 {len(applied)} 条"))
        for row in applied[:10]:
            print(f"  {row.get('name') or row.get('key')} → {row.get('status')}")
        for row in (result.get("failed") or [])[:5]:
            print(red(f"  × {row}"))
        return

    if lowered == "mcp":
        import json as _json

        from src import auth as authstore, kb as kbstore

        print(_json.dumps(
            integ.mcp_config_snippet(kbstore.active_kb_id(), authstore.current_user().username),
            ensure_ascii=False,
            indent=2,
        ))
        return

    if lowered == "config":
        import json as _json

        print(_json.dumps(integ.load_config(), ensure_ascii=False, indent=2))
        return

    # 默认：清单
    status = integ.status()
    summary = integ.summary()
    print(bold(f"企业集成：{summary['configured']}/{summary['total']} 项已配置")
          + dim("（总开关 " + ("开" if status["enabled"] else "关") + "）"))
    labels = {"im": "消息入口", "pull": "内容入口", "both": "双向"}
    for row in integ.catalog():
        mark = green("●") if row["configured"] else dim("○")
        print(f"  {mark} {row['name']:<12} {labels.get(row['kind'], row['kind'])}  {dim(row['summary'])}")
    recent = status.get("events") or []
    if recent:
        print(dim("\n最近事件："))
        for row in recent[:5]:
            flag = green("ok") if row.get("ok") else red("fail")
            print(f"  {row.get('ts')}  {flag}  {row.get('kind')}  {row.get('detail', '')[:60]}")


def cmd_decisions(action: str = "status") -> None:
    """AI 智能决策：状态 / 规划 / 协作 / 跨库 / 分析 / 建议 / 审批。"""
    from src import decisions as dec
    from src import kb as kbstore

    raw = (action or "status").strip()
    head, _, rest = raw.partition(":")
    name = head.strip().lower()
    arg = rest.strip()
    kb_id = kbstore.active_kb_id()

    if name in {"status", "", "list"}:
        info = dec.status()
        print(bold(f"AI 智能决策：{info['capabilities']} 项能力 · {info['roles']} 个角色")
              + dim("（" + ("已启用" if info["enabled"] else "已关闭") + "）"))
        for item in dec.catalog():
            print(f"  ● {item['name']:<12} {dim(item['summary'])}")
        print(dim(f"\n模型：{'可用' if info['llm'] else '不可用（全部走规则实现）'}"
                  f" · 自动通过阈值：{info['auto_threshold']}"))
        print(dim(f"运行记录 {info['runs']} 条 · 工单 {info['tickets']['total']} 张"
                  f"（待审批 {info['tickets']['pending']}）"))
        return

    if name == "plan":
        if not arg:
            print(red("× 用法：--decide plan:<目标>"))
            return
        plan = dec.planner.plan(arg, kb_names=[kbstore.active_kb()["name"]])
        print(bold(f"计划（{plan.get('source')}）") + dim(" · " + (plan.get("rationale") or "")))
        for layer_index, layer in enumerate(plan.get("layers") or [], start=1):
            print(dim(f"  第 {layer_index} 批"))
            for task_id in layer:
                task = next(item for item in plan["tasks"] if item["id"] == task_id)
                print(f"    [{task['id']}] {task['title']}  "
                      + dim(f"{task['kind']} / {task['role']} / 依赖 "
                            f"{'、'.join(task['deps']) or '—'}"))
        return

    if name == "team":
        if not arg:
            print(red("× 用法：--decide team:<目标>"))
            return
        # 目标里明说要横向对比时，把可读的库都放进去；否则只查当前库。
        # 不一律全库：库多的环境里每库检索一次，会把一次决策拖成分钟级。
        cross_hint = any(
            word in arg for word in ("对比", "比较", "跨库", "差异", "两个库", "各库")
        )
        scope = None if cross_hint else [kb_id]
        print(bold("协作执行：") + arg + (dim("（跨全库）") if cross_hint else ""))
        final = {}
        for event in dec.collab.run_team(arg, kb_ids=scope):
            kind = event.get("type")
            if kind == "plan":
                print(dim(f"  计划 {len(event['plan']['tasks'])} 步（{event['plan'].get('source')}）"))
            elif kind == "task_start":
                print(f"  ▶ {event.get('role_name') or event.get('role')} · {event.get('title')}")
            elif kind == "task_done":
                mark = green("✓") if event.get("ok") else red("×")
                print(f"  {mark} {event.get('title')} {dim(str(event.get('ms')) + 'ms')}")
            elif kind == "notice":
                print(dim(f"  · {event.get('text')}"))
            elif kind == "done":
                final = event
        print()
        hr()
        print(final.get("answer") or dim("（没有产出）"))
        if final.get("sources"):
            print(dim(f"\n引用 {len(final['sources'])} 处 · 运行记录 {final['run']['run_id']}"))
        return

    if name == "crosskb":
        if not arg:
            print(red("× 用法：--decide crosskb:<问题>"))
            return
        data = dec.crosskb.reason(arg)
        print(data.get("answer") or "")
        return

    if name == "analyze":
        if not arg:
            print(red("× 用法：--decide analyze:<CSV或XLSX路径>[:主指标]"))
            return
        path, _, column = arg.partition(":")
        dataset = dec.analytics.load_dataset(path)
        analysis = dec.analytics.analyze_table(dataset, value_column=column.strip())
        print(dec.analytics.report_markdown(analysis, title=f"《{dataset['name']}》数据分析"))
        return

    if name == "advice":
        advice = dec.advisor.advise(arg or "知识库改进", kb_id=kb_id)
        print(dec.advisor.to_markdown(advice))
        return

    if name == "tickets":
        rows = dec.approval.list_all(limit=30)
        if not rows:
            print(dim("暂无工单。"))
            return
        for row in rows:
            mark = {"pending": yellow("…"), "approved": green("✓"),
                    "auto_approved": green("✓"), "rejected": red("×"),
                    "expired": dim("·")}.get(row.get("status"), "?")
            print(f"  {mark} {row['id']}  {row['risk_label']:<4} {row['title'][:34]}  "
                  + dim(f"{dec.approval.STATUS_LABEL.get(row.get('status'), '')} "
                        f"· {row.get('requester_name', '')}"))
        return

    if name in {"approve", "reject", "changes"}:
        if not arg:
            print(red(f"× 用法：--decide {name}:<工单id>[:意见]"))
            return
        ticket_id, _, comment = arg.partition(":")
        action = {"approve": "approve", "reject": "reject", "changes": "changes"}[name]
        try:
            ticket = dec.approval.decide(ticket_id, action, comment=comment)
            print(green(f"✓ {ticket['id']} → {ticket['status_label']}"))
        except Exception as exc:
            print(red(f"× {exc}"))
        return

    print(red(f"× 未知动作「{head}」"))
    print(dim("  可用：status / plan:<目标> / team:<目标> / crosskb:<问题> / "
              "analyze:<路径> / advice[:目标] / tickets / approve:<id> / reject:<id>"))


def cmd_ecosystem(action: str = "status") -> None:
    """平台生态：四类市场 + 开发者平台 + 多租户 + 订阅计费。"""
    from src import ecosystem as eco
    from src.ecosystem import billing, developer, market, tenant

    raw = (action or "status").strip()
    head, _, rest = raw.partition(":")
    name = head.strip().lower()
    arg = rest.strip()

    try:
        if name in {"status", "", "list"}:
            info = eco.status()
            print(bold(f"平台生态：{info['capabilities']} 项能力")
                  + dim("（" + ("已启用" if info["enabled"] else "已关闭") + "）"))
            for item in eco.catalog():
                print(f"  ● {item['name']:<14} {dim(item['summary'])}")
            print(dim(f"\n插件 {info['installed_plugins']} · 技能 {info['installed_skills']} · "
                      f"租户 {info['tenants']} · 应用 {info['apps']} · "
                      f"账单 {info['invoices']}（未付 {info['unpaid']}）"))
            return

        if name in {"catalog", "market", "plugins", "skills", "agents", "kbtemplates"}:
            kind = {
                "plugins": "plugin", "skills": "skill",
                "agents": "agent", "kbtemplates": "kbtemplate",
            }.get(name, "")
            for item in market.catalog(kind):
                mark = green("✓") if item.get("installed") else dim("·")
                print(f"  {mark} {item['id']:<22} {item['name']:<14} {dim(item.get('description', ''))}")
            return

        if name == "install":
            row = market.install_plugin(arg)
            print(green(f"✓ 插件 {row['name']} 已安装（{len(row.get('items') or [])} 项）"))
            for item in row.get("items") or []:
                print(dim(f"    {item['kind']}: {item['id']}"))
            return
        if name == "uninstall":
            row = market.uninstall_plugin(arg)
            print(green(f"✓ 已卸载 {arg}") + dim(f" · 保留 {len(row['kept'])} 项用户数据"))
            return
        if name == "skill":
            row = market.install_skill(arg)
            print(green(f"✓ 技能 {row['name']} 已安装"))
            return
        if name == "agent":
            config = market.agent_config(arg)
            print(green(f"✓ Agent 模板 {config['name']}"))
            print(dim(f"    工具：{', '.join(config['allow_tools']) or '—'}"))
            return
        if name == "kb":
            template_id, _, title = arg.partition(":")
            row = market.create_kb_from_template(template_id, title)
            print(green(f"✓ 已从 {template_id} 建库 {row['kb_id']}（{row['name']}）"))
            return

        if name == "dev":
            sub, _, value = arg.partition(":")
            if sub == "register":
                row = developer.register(value or "开发者")
                print(green(f"✓ 开发者 {row['id']} 已登记（{row['status']}）"))
            elif sub == "list":
                for row in developer.developers():
                    print(f"  {row['id']:<14} {row['name']:<12} {dim(row['status'])}")
            elif sub == "approve":
                row = developer.approve(value)
                print(green(f"✓ {row['name']} → {row['status']}"))
            else:
                print(red("× 用法：dev:register:<名称> / dev:list / dev:approve:<id>"))
            return

        if name == "app":
            sub, _, value = arg.partition(":")
            if sub == "list":
                for row in developer.apps():
                    print(f"  {row['client_id']:<26} {row['name']:<14} {dim(row['status'])}")
            elif sub == "create":
                dev_id, _, app_name = value.partition(":")
                app, secret = developer.create_app(dev_id, app_name or "新应用")
                print(green(f"✓ 应用 {app['client_id']}"))
                print(bold("  client_secret（只显示一次）：") + secret)
            elif sub == "key":
                app, plaintext = developer.issue_key(value)
                print(green(f"✓ {app['client_id']} → {app['status']}"))
                print(bold("  API Key（只显示一次）：") + plaintext)
            elif sub in {"suspend", "resume", "revoke"}:
                fn = {
                    "suspend": developer.suspend,
                    "resume": developer.resume,
                    "revoke": developer.revoke_key,
                }[sub]
                row = fn(value)
                print(green(f"✓ {value} → {row['status']}"))
            else:
                print(red("× 用法：app:list / app:create:<dev>:<名称> / app:key:<id> / "
                          "app:suspend:<id> / app:resume:<id> / app:revoke:<id>"))
            return

        if name == "tenant":
            sub, _, value = arg.partition(":")
            if sub in {"list", ""}:
                for row in tenant.list_all():
                    members = len(row.get("members") or [])
                    print(f"  {row['id']:<14} {row['slug']:<14} "
                          f"{row['name']:<14} {dim(f'{members} 人')}")
            elif sub == "create":
                title, _, slug = value.partition(":")
                row = tenant.create(title, slug)
                print(green(f"✓ 租户 {row['id']}（{row['slug']}）"))
            elif sub == "add":
                tenant_id, _, who_name = value.partition(":")
                row = tenant.add_member(tenant_id, who_name)
                print(green(f"✓ 已加入 {who_name}（{len(row['members'])} 人）"))
            elif sub == "kb":
                tenant_id, _, title = value.partition(":")
                row = tenant.create_kb(tenant_id, title)
                print(green(f"✓ 租户库 {row['kb_id']}"))
            elif sub == "usage":
                info = tenant.usage(value)
                print(bold(f"租户 {value}") + dim(f" · 周期 {info['period']}"))
                print(f"  成员 {info['members']} · 知识库 {info['kbs']} · "
                      f"LLM {info['llm_calls']} · Token {info['tokens']} · "
                      f"API {info['api_requests']} · ¥{info['cost']:.4f}")
            else:
                print(red("× 用法：tenant:list / tenant:create:<名称>[:<标识>] / "
                          "tenant:add:<id>:<用户名> / tenant:kb:<id>:<库名> / tenant:usage:<id>"))
            return

        if name == "plans":
            for row in billing.plans():
                print(f"  {row['name']:<8} {row['price_label']:<12} "
                      + dim(f"请求 {row['requests']} · Token {row['tokens']} · 库 {row['kbs']}"))
            return
        if name == "plan":
            tenant_id, _, plan_id = arg.partition(":")
            row = billing.subscribe(tenant_id, plan_id or "free")
            print(green(f"✓ {tenant_id} → {row['plan_name']}"))
            return
        if name == "invoice":
            sub, _, tenant_id = arg.partition(":")
            if sub == "save":
                row = billing.invoice(tenant_id, save=True)
                print(green(f"✓ 账单存档 {row['id']} · ¥{row['amount']:.2f}"))
            else:
                row = billing.invoice(sub, save=False)
                print(bold(f"账单预览 ¥{row['amount']:.2f}") + dim(f" · {row['plan_name']}"))
                for line in row["lines"]:
                    print(f"  {line['item']:<20} {line['qty']:>8} × {line['unit']:<8} "
                          f"= ¥{line['amount']:.2f}")
            return
        if name == "quota":
            info = billing.apply_quotas(arg)
            print(bold(f"配额预览：{info['plan']} · {info['members']} 人")
                  + dim(" · " + ("已生效" if info["enforced"] else "未强制")))
            print(dim(f"  每人 {info['per_user']}"))
            if info.get("reason"):
                print(dim("  " + info["reason"]))
            return
        if name == "docs":
            print(developer.docs_markdown())
            return

        print(red(f"× 未知动作「{head}」"))
        print(dim("  可用：status / catalog / install:<id> / uninstall:<id> / skill:<id> / "
                  "agent:<id> / kb:<模板>:<库名> / dev:… / app:… / tenant:… / "
                  "plans / plan:<租户>:<套餐> / invoice[:save]:<租户> / quota:<租户> / docs"))
    except Exception as exc:
        print(red(f"× {exc}"))


def cmd_frontier(action: str = "status") -> None:
    """前沿 RAG：GraphRAG / Agentic / 评估闭环 / 多模态 / 多智能体。"""
    from src import frontier as fr
    from src import kb as kbstore
    from src.frontier import agentic, evaluation, graphrag, multimodal, swarm
    from src.frontier import store as frstore

    raw = (action or "status").strip()
    head, _, rest = raw.partition(":")
    name = head.strip().lower()
    arg = rest.strip()

    try:
        if name in {"status", "", "list"}:
            info = fr.status()
            print(bold(f"前沿 RAG：{info['capabilities']} 项能力")
                  + dim("（" + ("已启用" if info["enabled"] else "已关闭") + "）"))
            for item in fr.catalog():
                print(f"  ● {item['name']:<20} {dim(item['summary'])}")
            print(dim(f"\n图跳数 {info['graph_hops']} · 检索轮数 {info['agentic_rounds']} · "
                      f"评估批次 {info['eval_runs']} · 运行 {info['runs']['runs']}"))
            return

        if name == "caps":
            caps = multimodal.capabilities()
            for key, value in caps.items():
                print(f"  {'●' if value else '○'} {key:<16} {dim(str(value))}")
            return

        if name == "graph":
            if not arg:
                print(red("× 用法：--frontier graph:<问题>"))
                return
            kb_id = kbstore.active_kb_id()
            result = graphrag.graph_query(arg, kb_id)
            print(bold(f"图推理：{result['stats']['paths']} 条路径 / "
                       f"{result['stats']['communities']} 个社区"))
            print(dim(f"  种子：{'、'.join(result['seeds']) or '无'}"))
            for path in result["paths"][:5]:
                print(f"  · {path['hops']} 跳  {path['text']}")
            print(result["reasoning"]["text"])
            return

        if name in {"agentic", "agent"}:
            if not arg:
                print(red("× 用法：--frontier agentic:<问题>"))
                return
            result = agentic.execute(arg, [kbstore.active_kb_id()])
            decision = result["decision"]
            print(bold(f"决策：查 {decision['kbs']['selected']} · 停止 {result['stop']} · "
                       f"{len(result['hits'])} 条证据"))
            for item in decision["trace"]:
                print(f"  · {item['label']} → {item['decision']}（{item['detail']}）")
            return

        if name in {"eval", "evaluate"}:
            result = evaluation.evaluate(kbstore.active_kb_id(), dataset=arg)
            if result.get("error"):
                print(red("× " + result["error"]))
            else:
                print(green(f"✓ 综合分 {result['overall_score']} · "
                            f"{result['samples']} 条样本 · {result['eval_id']}"))
            return

        if name in {"boot", "bootstrap"}:
            result = evaluation.bootstrap(kbstore.active_kb_id(), limit=int(arg or 10))
            print(green(f"✓ 题集：{result['path']}") if result["path"]
                  else red("× " + result["error"]))
            return

        if name == "trend":
            info = evaluation.trend(limit=int(arg or 20))
            if not info["points"]:
                print(dim("还没有评估记录。"))
                return
            for point in info["points"]:
                print(f"  {point['at']}  综合 {point['overall_score']} · "
                      f"召回 {point['recall']} · 引用 {point['citation']}")
            return

        if name == "diagnose":
            info = evaluation.trend(limit=1)
            latest = info.get("latest")
            if not latest:
                print(dim("还没有评估记录，无法诊断。"))
                return
            report = {
                "samples": 5,
                "summary": {"overall_score": latest.get("overall_score"),
                            "retrieval": {"recall@k": latest.get("recall"), "mrr": 0.5},
                            "answer": {"citation_precision": latest.get("citation"),
                                       "faithfulness_score": latest.get("faithfulness")}},
            }
            for item in evaluation.diagnose(report)["suggestions"]:
                print(f"  · [{item['severity']}] {item['title']}：{item['config_hint']}")
            return

        if name == "media":
            from pathlib import Path

            if not arg:
                print(red("× 用法：--frontier media:<文件路径>"))
                return
            path = Path(arg)
            if not path.exists():
                print(red(f"× 文件不存在：{arg}"))
                return
            result = multimodal.parse(path.name, path.read_bytes())
            if result.get("error"):
                print(red("× " + result["error"]))
                return
            print(green(f"✓ {result['modality']} · {result['block_count']} 个块 · "
                        f"{result['elapsed_ms']} ms"))
            for block in result["blocks"][:4]:
                print(f"  · [{block['modality']}] {block['text'][:120]}")
            return

        if name in {"swarm", "debate"}:
            if not arg:
                print(red("× 用法：--frontier swarm:<议题>"))
                return
            result = swarm.debate(arg, [kbstore.active_kb_id()])
            print(bold(f"裁决：{result['verdict']} · 置信度 {result['confidence']} · "
                       f"{len(result['messages'])} 条消息"))
            for item in result["messages"]:
                print(f"  · {item['from_name']} → {item['to']}：{item['content'][:140]}")
            return

        if name == "vote":
            question, _, choices = arg.partition("|")
            candidates = [item.strip() for item in choices.split("|") if item.strip()]
            if not question or len(candidates) < 2:
                print(red("× 用法：--frontier vote:<议题>|<候选1>|<候选2>"))
                return
            result = swarm.vote(question, candidates, [kbstore.active_kb_id()])
            print(bold(f"投票：{result['winner']}"))
            for row in result["ranking"]:
                print(f"  · {row['candidate']}：{row['score']}")
            return

        if name in {"runs", "history"}:
            rows = frstore.list_runs(limit=int(arg or 20))
            for row in rows:
                print(f"  {row.get('created_at')}  {row.get('kind'):<16} {row.get('id')}")
            return

        print(red(f"× 未知动作「{head}」"))
        print(dim("  可用：status / caps / graph:<问题> / agentic:<问题> / eval / "
                  "boot / trend / diagnose / media:<路径> / swarm:<议题> / "
                  "vote:<议题>|<候选1>|<候选2> / runs"))
    except Exception as exc:
        print(red(f"× {type(exc).__name__}: {exc}"))


def cmd_backups(action: str = "list") -> None:
    from src import backup

    if action == "create":
        item = backup.create(kind="manual")
        print(green(f"✓ 备份完成：{item['id']}（{item['files']} 个文件，{item['sha256'][:12]}…）"))
        return
    if action.startswith("verify:"):
        result = backup.verify(action.split(":", 1)[1])
        mark = green("✓") if result["ok"] else red("×")
        print(f"{mark} {result['id']}：" + "；".join(result["details"]))
        return
    if action.startswith("restore:"):
        backup_id = action.split(":", 1)[1]
        result = backup.restore(backup_id, dry_run=True)
        mark = green("✓") if result["ok"] else red("×")
        print(f"{mark} 恢复演练 {backup_id}：" + str(result.get("error") or result.get("would_restore_files")))
        print(dim("  真机恢复请在界面「生产化中心 → 备份与恢复」或 API 传 confirm=true"))
        return
    stats = backup.stats()
    print(bold(f"备份目录 {stats['dir']}（{stats['count']} 份 / {stats['total_mb']} MB，保留 {stats['keep']}）"))
    items = backup.list_backups()
    if not items:
        print(dim("  暂无备份。用 --backup create 创建。"))
        return
    for item in items:
        print(
            f"  {bold(item['id']):32s} {item.get('created_at', ''):19s} "
            f"{item.get('files', 0):>5} 文件  {round(int(item.get('archive_bytes') or 0) / 1024 / 1024, 2)} MB"
        )


def cmd_migrate(action: str = "status") -> None:
    """数据库版本迁移：status / plan / up / down:<版本> / check。"""
    import json as _json

    from src import db as dbmod
    from src import migrations

    database = dbmod.database()
    if action == "status":
        st = migrations.status(database)
        print(bold(f"Schema 版本：v{st['current']} / 最新 v{st['latest']}  ({st['backend']})"))
        print(f"  健康：{'是' if st['healthy'] else '否'}   待迁移：{st['pending'] or '无'}")
        for item in st["applied"]:
            mark = green("✓") if item["applied"] else dim("·")
            print(f"  {mark} v{item['version']} {item['name']}  {item['applied'] or '未执行'}")
        for fail in st["failures"][:10]:
            print(red(f"  × v{fail['version']} {fail['name']}：{fail['detail']}"))
        return
    if action == "plan":
        steps = migrations.plan(database)
        print(bold("迁移计划："))
        if not steps:
            print(dim("  无需迁移，已是最新版本"))
        for item in steps:
            print(f"  v{item['version']} {item['name']} — {item['note']}")
        return
    if action == "check":
        st = migrations.status(database)
        ok = st["current"] >= st["latest"] and not st["failures"]
        mark = green("✓") if ok else red("×")
        print(f"{mark} schema v{st['current']}（最新 v{st['latest']}），失败记录 {len(st['failures'])}")
        return
    if action == "up":
        try:
            result = migrations.migrate(database)
        except migrations.MigrationError as exc:
            print(red(f"× 迁移失败：{exc}"))
            return
        print(green(f"✓ 升级 v{result['from']} → v{result['to']}（执行 {len(result['steps'])} 步）"))
        return
    if action.startswith("down:"):
        try:
            target = int(action.split(":", 1)[1])
        except ValueError:
            print(red("× 用法：--migrate down:<数字版本>，如 down:0"))
            return
        try:
            result = migrations.downgrade(database, target)
        except migrations.MigrationError as exc:
            print(red(f"× 回滚失败：{exc}"))
            return
        print(green(f"✓ 回滚 v{result['from']} → v{result['to']}（执行 {len(result['steps'])} 步）"))
        print(dim(f"  注意：{result['warning']}"))
        return
    print(red(f"未知迁移动作：{action}（可用 status / plan / up / down:<版本> / check）"))


def cmd_index(action: str) -> None:
    """向量索引导出/导入：export:<kb>:<file> / import:<file>[:<kb>]。"""
    import json as _json

    from src import kb as kbstore
    from src import vector_store as vs

    if action.startswith("export:"):
        parts = action.split(":", 2)
        if len(parts) < 3:
            print(red("× 用法：--index export:<kb_id>:<文件.json>"))
            return
        kb_id, path = parts[1], parts[2]
        bundle = vs.export_index_bundle(kb_id)
        Path(path).write_text(_json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
        print(green(f"✓ 导出 {bundle['count']} 个片段 → {path}（指纹 {bundle['fingerprint']}）"))
        return
    if action.startswith("import:"):
        parts = action.split(":", 2)
        path = parts[1]
        kb_id = parts[2] if len(parts) >= 3 else None
        bundle = _json.loads(Path(path).read_text(encoding="utf-8"))
        result = vs.import_index_bundle(bundle, kb_id=kb_id)
        print(green(f"✓ 导入 {result['written']}/{result['received']} 个片段"
                    f"（库 {result['kb_id']}，跳过 {result['skipped']}）"))
        return
    print(red("× 用法：--index export:<kb>:<file> 或 import:<file>[:<kb>]"))


def ask_agent(question: str, history: list[dict]) -> dict | None:
    """Agent 模式：模型自己决定调用哪些工具。"""
    from src.agent.loop import run_agent
    from src.agent.types import ToolContext
    from src import kb as kbstore
    from src.config import TOP_K

    active = kbstore.active_kb()
    ctx = ToolContext(
        kb_id=active["id"], kb_name=active["name"], top_k=TOP_K
    )
    answer, sources = "", []
    print()
    for event in run_agent(question, ctx, history=history):
        kind = event["type"]
        if kind == "delta":
            sys.stdout.write(event["text"])
            sys.stdout.flush()
            answer += event["text"]
        elif kind == "tool_call":
            print(dim(f"\n  ⚙ 调用 {event['name']}  {_brief(event.get('args'))}"))
        elif kind == "tool_result":
            mark = green("✓") if event["ok"] else red("×")
            print(dim(f"  {mark} {event['name']} {event['duration_ms']}ms  {event['summary'][:70]}"))
        elif kind == "notice":
            print(dim(f"  · {event['text']}"))
        elif kind == "error":
            print(red(f"\n{event['message']}"))
            return None
        elif kind == "done":
            sources = event.get("sources") or []
            for item in event.get("artifacts") or []:
                print(green(f"  ✓ 已生成 {item['name']}：{item['path']}"))
    print()
    show_sources(sources)
    return {"answer": answer, "sources": sources}


def _brief(args) -> str:
    if not args:
        return ""
    text = ", ".join(f"{k}={str(v)[:20]}" for k, v in dict(args).items())
    return f"({text})"


def cmd_upload(args: list[str], documents: list[dict]) -> None:
    from src.ingest import ingest_path
    from src.vector_store import EmbeddingError

    if not args:
        print(yellow("用法：/upload <文件路径>"))
        return

    for raw in args:
        path = Path(raw.strip().strip('"').strip("'")).expanduser()
        if not path.exists():
            print(red(f"× 找不到：{path}"))
            continue
        print(dim(f"  正在解析 {path.name} …"))
        try:
            result = ingest_path(path)
        except EmbeddingError as exc:
            print(red(f"× {path.name}：{exc}"))
        except Exception as exc:
            print(red(f"× {path.name}：{exc}"))
        else:
            if result["status"] == "skipped":
                print(yellow(f"· {result['message']}"))
            elif result["status"] in {"updated", "reindexed"}:
                print(green(
                    f"✓ {result['name']}：{result['chunks']} 个片段（已更新）"
                    f"{_parse_bits(result.get('parsed'))}"
                ))
            else:
                print(green(
                    f"✓ {result['name']}：{result['chunks']} 个片段已入库"
                    f"{_parse_bits(result.get('parsed'))}"
                ))


def cmd_list() -> list[dict]:
    from src.ingest import list_documents, stale_documents

    documents = list_documents()
    stale = {doc["id"] for doc in stale_documents()}
    show_documents(documents, stale)
    return documents


def cmd_delete(args: list[str], documents: list[dict]) -> None:
    from src.ingest import delete_document

    if not args:
        print(yellow("用法：/del <编号>，编号见 /list"))
        return
    try:
        index = int(args[0])
    except ValueError:
        print(yellow("编号要是数字。"))
        return
    if not 1 <= index <= len(documents):
        print(yellow(f"没有第 {index} 份文档。"))
        return

    target = documents[index - 1]
    delete_document(target["id"])
    print(green(f"✓ 已删除 {target['name']}"))


def cmd_rebuild(full: bool = False) -> None:
    from src.ingest import rebuild_index

    print(dim("  正在重建索引 …" if full else "  正在更新过期文档 …"))
    try:
        report = rebuild_index(full=full)
    except Exception as exc:
        print(red(f"× 重建失败：{exc}"))
        return

    if report["rebuilt"]:
        tail = f"，跳过 {report['skipped']} 份（索引已最新）" if report["skipped"] else ""
        print(green(f"✓ 已重建 {report['rebuilt']} 份文档，共 {report['chunks']} 个片段{tail}"))
    elif report["skipped"]:
        print(green(f"✓ 全部 {report['skipped']} 份文档的索引都是最新的"))
    for name, reason in report["failed"]:
        print(red(f"× {name}：{reason}"))
    if not report["rebuilt"] and not report["failed"] and not report["skipped"]:
        print(yellow("知识库是空的，无需重建。"))


def show_knowledge_bases() -> list[dict]:
    from src import kb

    items = kb.list_knowledge_bases()
    active = kb.active_kb_id()
    print(bold("知识库列表"))
    for index, item in enumerate(items, start=1):
        mark = green("●") if item["id"] == active else dim("○")
        count = kb.document_count(item["id"])
        detail = dim(f"{count} 篇 · {item['id']}")
        print(f"  {mark} {index}. {item['name']}  {detail}")
    return items


def cmd_kb(args: list[str]) -> bool:
    """返回是否发生了库切换（切换后需要清空对话上下文）。"""
    from src import kb

    if not args:
        show_knowledge_bases()
        return False

    action = args[0].lower()
    if action in {"new", "create"} and len(args) >= 2:
        name = " ".join(args[1:])
        try:
            created = kb.create_knowledge_base(name)
            kb.set_active_kb(created["id"])
            print(green(f"✓ 已创建并切换到「{created['name']}」"))
            return True
        except ValueError as exc:
            print(red(f"× {exc}"))
        return False

    if action in {"use", "switch"} and len(args) >= 2:
        target = " ".join(args[1:])
        for item in kb.list_knowledge_bases():
            if target in {item["id"], item["name"]}:
                kb.set_active_kb(item["id"])
                print(green(f"✓ 已切换到「{item['name']}」"))
                return True
        print(red(f"× 找不到知识库：{target}"))
        return False

    print(yellow("用法：/kb | /kb new <名称> | /kb use <名称或 ID>"))
    return False


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def _banner() -> None:
    from src.config import EMBEDDING_MODEL, LLM_MODEL, TOP_K
    from src import kb

    active = kb.active_kb()
    print()
    print(bold("  MyRAG AI · 命令行版"))
    print(hr())
    print(dim(f"  知识库    {active['name']}（{kb.document_count()} 篇）"))
    print(dim(f"  生成模型  {LLM_MODEL}"))
    print(dim(f"  嵌入模型  {EMBEDDING_MODEL}"))
    print(dim(f"  召回数量  Top-{TOP_K}"))
    print(hr())


def run_interactive(agent_start: bool = False) -> None:
    from src.ingest import list_documents, stale_documents
    from src.vector_store import count_chunks

    _banner()

    documents = list_documents()
    chunks = count_chunks()
    if chunks:
        print(f"  知识库已就绪：{green(str(len(documents)))} 份文档 · {green(str(chunks))} 个片段")
    else:
        print(yellow("  知识库是空的，先用 /upload 导入一份文档"))
    print(dim("  输入 /help 查看命令，/quit 退出"))
    print()

    history: list[dict] = []
    agent_mode = {"on": bool(agent_start)}
    if agent_mode["on"]:
        print(yellow("已进入 Agent 模式：模型会自己决定调用哪些插件（/agent off 关闭）"))

    while True:
        try:
            raw = input(cyan("你 › ")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if not raw:
            continue

        if raw.startswith("/"):
            command, _, rest = raw.partition(" ")
            command = command.lower()
            args = [a for a in rest.split(" ") if a.strip()]

            if command in {"/quit", "/exit", "/q"}:
                break
            elif command == "/help":
                print(HELP_TEXT)
            elif command == "/list":
                documents = cmd_list()
            elif command == "/upload":
                cmd_upload(args, documents)
                documents = list_documents()
            elif command == "/del":
                cmd_delete(args, documents)
                documents = list_documents()
            elif command == "/rebuild":
                cmd_rebuild(full="--all" in args)
                documents = list_documents()
            elif command == "/kb":
                switched = cmd_kb(args)
                documents = list_documents()
                if switched:
                    history.clear()
                    print(dim("  对话上下文已清空"))
            elif command == "/skills":
                cmd_skills()
            elif command == "/skill":
                result = cmd_skill(args, history)
                if result:
                    history.append({"role": "user", "content": " ".join(args[1:]) or args[0]})
                    if result["answer"]:
                        history.append({"role": "assistant", "content": result["answer"]})
            elif command == "/tools":
                cmd_tools()
            elif command == "/agent":
                if args:
                    agent_mode["on"] = args[0].lower() in {"on", "1", "true", "yes"}
                else:
                    agent_mode["on"] = not agent_mode["on"]
                if agent_mode["on"]:
                    print(green("✓ 已切到 Agent 模式：模型会自己决定调用哪些工具"))
                    print(dim("  工具权限在网页界面的「工具与权限」里配置，默认只开放检索与写文件。"))
                else:
                    print(dim("已切回普通问答模式"))
            elif command == "/clear":
                history.clear()
                print(dim("  上下文已清空"))
            else:
                print(yellow(f"未知命令 {command}，输入 /help 查看可用命令"))
            print()
            continue

        result = ask_agent(raw, history) if agent_mode["on"] else ask(raw, history)
        if result is None:
            continue

        history.append({"role": "user", "content": raw})
        if result["answer"]:
            history.append({"role": "assistant", "content": result["answer"]})
        print()

    print(dim("再见。"))


def main() -> int:
    # 用错解释器时（系统 python 而非 .venv）自动切回项目环境
    from src.bootstrap import ensure_venv

    ensure_venv(BASE_DIR)

    from src.logging_setup import setup as setup_logging

    setup_logging()

    parser = argparse.ArgumentParser(
        prog="cli.py",
        description="MyRAG 命令行版：在终端里向知识库提问",
    )
    parser.add_argument("-q", "--question", help="问一个问题后退出")
    parser.add_argument("--upload", nargs="+", metavar="文件", help="导入文档后退出")
    parser.add_argument("--list", action="store_true", help="列出知识库文档")
    parser.add_argument("--rebuild", action="store_true", help="只更新索引过期的文档")
    parser.add_argument("--rebuild-all", action="store_true", help="重建全部索引")
    parser.add_argument("--delete", metavar="编号", help="删除指定编号的文档")
    parser.add_argument("--kbs", action="store_true", help="列出全部知识库")
    parser.add_argument("--use-kb", metavar="名称或ID", help="切换知识库后退出")
    parser.add_argument("--new-kb", metavar="名称", help="新建知识库并切换")
    parser.add_argument("--skills", action="store_true", help="列出可用技能")
    parser.add_argument("--skill", nargs="+", metavar="参数", help="跑一个技能：--skill doc_summary 总结这份文档")
    parser.add_argument("--tools", action="store_true", help="查看插件与权限状态")
    parser.add_argument("--workflows", action="store_true", help="列出工作流")
    parser.add_argument("--models", action="store_true", help="查看模型档案与任务路由")
    parser.add_argument("--memories", action="store_true", help="查看当前用户的长期记忆")
    parser.add_argument("--usage", action="store_true", help="查看按用户的使用量与配额")
    parser.add_argument("--api-stats", action="store_true", help="查看 HTTP API 调用统计")
    parser.add_argument("--logs", action="store_true", help="查看系统运行日志（app.log）")
    parser.add_argument("--roles", action="store_true", help="查看角色与功能权限")
    parser.add_argument("--circuit", action="store_true", help="查看模型熔断与故障转移状态")
    parser.add_argument(
        "--backup",
        nargs="?",
        const="list",
        default="",
        metavar="动作",
        help="备份管理：list / create / verify:<id> / restore:<id>（演练）",
    )
    parser.add_argument(
        "--migrate",
        nargs="?",
        const="status",
        default="",
        metavar="动作",
        help=(
            "数据库迁移：status（默认）/ plan / up / down:<版本> / check。"
            "up 升级到最新，down:0 回滚到 v0（结构性回滚请用备份恢复）"
        ),
    )
    parser.add_argument(
        "--index",
        nargs="?",
        const="",
        default="",
        metavar="动作",
        help=(
            "向量索引迁移：export:<kb_id>:<文件.json>（备份原始向量）/ "
            "import:<文件.json>[:<kb_id>]（异机导入，默认严格校验指纹）"
        ),
    )
    parser.add_argument("--agent", action="store_true", help="进入交互式 Agent 模式")
    parser.add_argument(
        "--integrations",
        nargs="?",
        const="list",
        default="",
        metavar="动作",
        help=(
            "企业集成：list（默认）/ test:<名称> / sync:<名称> / config / mcp"
            "（名称见 list 输出，如 wecom、email、database、rest）"
        ),
    )
    parser.add_argument(
        "--ops",
        nargs="?",
        const="report",
        default="",
        metavar="动作",
        help=(
            "智能知识运营：report（默认）/ gaps / conflicts / stale / dups / "
            "quality / feedback / draft / sync"
        ),
    )
    parser.add_argument(
        "--decide",
        nargs="?",
        const="status",
        default="",
        metavar="动作",
        help=(
            "AI 智能决策：status（默认）/ plan:<目标> / team:<目标> / "
            "crosskb:<问题> / analyze:<路径> / advice[:目标] / tickets / "
            "approve:<id> / reject:<id>"
        ),
    )
    parser.add_argument(
        "--ecosystem",
        nargs="?",
        const="status",
        default="",
        metavar="动作",
        help=(
            "平台生态：status（默认）/ catalog / install:<id> / uninstall:<id> / "
            "skill:<id> / agent:<id> / kb:<模板>:<库名> / dev:… / app:… / tenant:… / "
            "plans / plan:<租户>:<套餐> / invoice:<租户> / quota:<租户> / docs"
        ),
    )
    parser.add_argument(
        "--frontier",
        nargs="?",
        const="status",
        default="",
        metavar="动作",
        help=(
            "前沿 RAG：status（默认）/ caps / graph:<问题> / agentic:<问题> / "
            "eval / boot / trend / diagnose / media:<路径> / swarm:<议题> / "
            "vote:<议题>|<候选1>|<候选2> / runs"
        ),
    )
    parser.add_argument("--no-color", action="store_true", help="关闭彩色输出")
    args = parser.parse_args()

    setup_console()
    if args.no_color:
        set_color(False)

    try:
        if args.upload:
            cmd_upload(args.upload, [])
            print()
            cmd_list()
        elif args.list:
            cmd_list()
        elif args.rebuild or args.rebuild_all:
            cmd_rebuild(full=args.rebuild_all)
        elif args.kbs:
            show_knowledge_bases()
        elif args.skills:
            cmd_skills()
        elif args.tools:
            cmd_tools()
        elif args.workflows:
            cmd_workflows()
        elif args.models:
            cmd_models()
        elif args.memories:
            cmd_memories()
        elif args.usage:
            cmd_usage()
        elif args.api_stats:
            cmd_api_stats()
        elif args.logs:
            cmd_system_logs()
        elif args.roles:
            cmd_roles()
        elif args.circuit:
            cmd_circuit()
        elif args.ops:
            cmd_ops(args.ops)
        elif args.integrations:
            cmd_integrations(args.integrations)
        elif args.decide:
            cmd_decisions(args.decide)
        elif args.ecosystem:
            cmd_ecosystem(args.ecosystem)
        elif args.frontier:
            cmd_frontier(args.frontier)
        elif args.backup:
            cmd_backups(args.backup)
        elif args.migrate:
            cmd_migrate(args.migrate)
        elif args.index:
            cmd_index(args.index)
        elif args.skill:
            _banner()
            cmd_skill(args.skill, [])
        elif args.new_kb:
            cmd_kb(["new", args.new_kb])
        elif args.use_kb:
            cmd_kb(["use", args.use_kb])
        elif args.delete:
            cmd_delete([args.delete], cmd_list())
        elif args.question:
            _banner()
            ask(args.question, [])
        else:
            run_interactive(agent_start=args.agent)
    except KeyboardInterrupt:
        print()
        return 130

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
