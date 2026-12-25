"""把内容源同步一次的命令行入口（交给系统计划任务调度，不占数据库）。

为什么不做成内置定时器：定时任务要么写进 `jobs` 表（那就动了你的数据库），
要么在服务进程里起线程（服务重启就丢、多副本会重复跑）。交给操作系统更稳：

    # Windows 任务计划程序：每天 07:00
    schtasks /create /tn "MyRAG 内容源同步" /tr ^
      "\"C:\\path\\.venv\\Scripts\\python.exe\" -m src.integrations.sync_all" ^
      /sc daily /st 07:00

    # Linux / macOS crontab
    0 7 * * * cd /srv/myrag && .venv/bin/python -m src.integrations.sync_all

用法::

    python -m src.integrations.sync_all                 # 同步所有已配置的内容源
    python -m src.integrations.sync_all feishu_docs     # 只同步指定源
    python -m src.integrations.sync_all --dry-run       # 只列出要同步什么，不写库
    python -m src.integrations.sync_all --limit 20      # 每个源最多处理 20 份

退出码 0 = 全部成功；1 = 有源失败（计划任务靠这个判断要不要告警）。
"""

from __future__ import annotations

import argparse
import json
import sys

from src.integrations import sources


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sync_all", description="同步企业内容源到知识库")
    parser.add_argument("names", nargs="*", help="要同步的源；留空 = 全部已配置的内容源")
    parser.add_argument("--dry-run", action="store_true", help="只列出将同步哪些文档，不写库")
    parser.add_argument("--limit", type=int, default=None, help="每个源最多处理多少份")
    parser.add_argument("--json", action="store_true", help="输出原始 JSON（给监控采集用）")
    args = parser.parse_args(argv)

    names = args.names or [name for name in sources.names() if sources.get(name).configured()]
    if not names:
        print(
            "没有已配置的内容源。先填凭据：环境变量（见 .env.example）"
            "或 POST /integrations/<name>/config，也可以写 data/integrations.json。"
        )
        return 0

    failed = 0
    for name in names:
        source = sources.get(name)
        if source is None:
            print(f"[跳过] 未知的源：{name}")
            failed += 1
            continue
        if not source.configured():
            print(f"[跳过] {source.label} 未配置（缺 {'、'.join(source.missing())}）")
            continue

        result = sources.sync(name, dry_run=args.dry_run, limit=args.limit)
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        elif not result.get("ok"):
            print(f"[失败] {source.label}：{result.get('error')}")
        else:
            head = (
                f"[{'预演' if result.get('dry_run') else '完成'}] {source.label}："
                f"可见 {result.get('total', 0)} 份，处理 {len(result.get('applied') or [])}，"
                f"跳过 {result.get('skipped', 0)}，失败 {len(result.get('failed') or [])}"
            )
            if result.get("removed"):
                head += f"，清理 {len(result['removed'])}"
            print(head)
            for row in (result.get("failed") or [])[:5]:
                print(f"    · {row.get('title')}：{row.get('error')}")
        if not result.get("ok") or result.get("failed"):
            failed += 1

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())