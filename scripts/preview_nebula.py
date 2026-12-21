"""星云预览：把 build_html 的结果落成静态 HTML，方便用无头浏览器截图核对外观。

    .venv/Scripts/python.exe scripts/preview_nebula.py
    chrome --headless=new --screenshot=out.png --window-size=1220,780 <输出的 html>

``--sparse`` 用 6 个实体演示稀疏图；``--out`` 指定落盘位置（默认系统临时目录），
不要写进 data/，那是运行时数据目录。
"""
from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import nebula  # noqa: E402

TYPES = ["文档", "章节", "概念", "产品", "指标", "人物", "组织"]
NAMES = [
    "建设出资教育回归指导中心", "05-子软件对接接口规范", "07-软件分类编码表",
    "任务分配单", "项目信息整理", "知识库索引", "向量检索", "混合检索",
    "重排模型", "切片策略", "权限模型", "租户隔离", "评估批次", "知识图谱",
    "星云视图", "技能编排", "工作流引擎", "对话历史", "缓存失效", "限流桶",
    "备份恢复", "操作日志", "模型路由", "记忆抽取", "多模态解析",
    "自动摘要", "版本快照", "审批工单", "风险分级", "指标口径",
]


def sample() -> tuple[list[dict], list[dict]]:
    entities = [
        {"name": name, "type": TYPES[i % len(TYPES)], "mentions": (i * 7) % 23 + 1,
         "documents": ["d1", "d2"] if i % 3 == 0 else ["d1"],
         "description": "示例实体，用于本地预览星云外观。"}
        for i, name in enumerate(NAMES)
    ]
    relations = []
    for i in range(len(NAMES)):
        relations.append({"source": NAMES[i],
                          "target": NAMES[(i * 5 + 3) % len(NAMES)], "type": "关联"})
        if i % 4 == 0:
            relations.append({"source": NAMES[i],
                              "target": NAMES[(i + 7) % len(NAMES)], "type": "包含"})
    return entities, relations


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sparse", action="store_true", help="只用 6 个实体")
    parser.add_argument("--out", default="", help="输出 html 路径")
    args = parser.parse_args()

    entities, relations = sample()
    kb_name = "预览知识库"
    if args.sparse:
        entities = entities[:6]
        relations = [{"source": entities[0]["name"], "target": entities[i]["name"],
                      "type": "关联"} for i in range(1, 4)]
        kb_name = "稀疏预览"

    out = Path(args.out) if args.out else Path(tempfile.gettempdir()) / "nebula_preview.html"
    out.write_text(nebula.build_html(entities, relations, kb_name=kb_name, height=700),
                   encoding="utf-8")
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
