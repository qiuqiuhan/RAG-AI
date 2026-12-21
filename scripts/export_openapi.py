"""把路由表生成的 OpenAPI 3 文档导出成 JSON 文件。

    .venv/Scripts/python.exe scripts/export_openapi.py
    .venv/Scripts/python.exe scripts/export_openapi.py --out docs/openapi.json --base-url https://rag.example.com

文档唯一数据源是 src/http_api/routing.py（与实现同源），新增路由后重新跑一遍即可；
服务运行时也可以直接访问 GET /openapi.json 拿实时版本。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description="导出 MyRAG AI 的 OpenAPI 3 文档")
    parser.add_argument("--out", default=str(ROOT / "docs" / "openapi.json"), help="输出文件路径")
    parser.add_argument("--base-url", default="", help="servers[0].url，默认 http://127.0.0.1:8600")
    args = parser.parse_args()

    from src.http_api.openapi import build_spec

    spec = build_spec(base_url=args.base_url)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    ops = sum(len(v) for v in spec["paths"].values())
    print(f"已导出 {out}：{len(spec['paths'])} 个路径，{ops} 个操作，{out.stat().st_size / 1024:.1f} KB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())