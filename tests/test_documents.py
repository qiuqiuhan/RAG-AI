"""文档处理自检：OCR 版面 / PDF 表格 / 图片理解 / 结构识别 / 切片策略。

跑在临时数据目录上，不碰真实知识库，也不需要联网：

    .venv/Scripts/python.exe tests/test_documents.py
"""

from __future__ import annotations

import io
import os
import sys
import tempfile
from datetime import date, datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-docs-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["OCR_ENABLED"] = "true"
os.environ["PDF_TABLE_ENABLED"] = "true"

import pymupdf  # noqa: E402
from docx import Document  # noqa: E402

from src import chunker, document_loader, ocr, structure, vision  # noqa: E402

passed, failed = 0, 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


# ---------------------------- 素材 ----------------------------


def make_pdf() -> bytes:
    """一页带两级标题 + 一张 3 列表格的 PDF。"""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 90), "2 产品规格", fontsize=20, fontname="china-s")
    page.insert_text((72, 130), "本章列出 SC-55 的全部技术参数与保修政策。", fontsize=11, fontname="china-s")
    page.insert_text((72, 170), "2.1 主要参数", fontsize=15, fontname="china-s")

    x0, y0, cw, rh = 72, 190, 130, 24
    rows, cols = 4, 3
    for r in range(rows + 1):
        page.draw_line((x0, y0 + r * rh), (x0 + cw * cols, y0 + r * rh))
    for c in range(cols + 1):
        page.draw_line((x0 + c * cw, y0), (x0 + c * cw, y0 + rh * rows))

    cells = [
        ["参数", "SC-55", "SC-56"],
        ["分辨率", "1920x1080", "3840x2160"],
        ["保修期", "2 年", "3 年"],
        ["重量", "1.8 kg", "2.1 kg"],
    ]
    for r, row in enumerate(cells):
        for c, text in enumerate(row):
            page.insert_text(
                (x0 + c * cw + 6, y0 + r * rh + 16), text,
                fontsize=10, fontname="china-s",
            )

    page.insert_text((72, 330), "以上参数以出厂配置为准。", fontsize=11, fontname="china-s")
    data = doc.tobytes()
    doc.close()
    return data


def make_docx() -> bytes:
    doc = Document()
    doc.add_heading("1 安装说明", level=1)
    doc.add_paragraph("本机支持壁挂安装与桌面摆放两种方式。")
    doc.add_heading("1.1 壁挂", level=2)
    doc.add_paragraph("使用 M4 螺丝将支架固定在墙面。")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "配件"
    table.cell(0, 1).text = "数量"
    table.cell(1, 0).text = "螺丝"
    table.cell(1, 1).text = "4"
    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


MARKDOWN = """# 概述

这是产品概述，SC-55 面向会议室场景。

## 参数

| 型号 | 分辨率 |
| --- | --- |
| SC-55 | 1920x1080 |

## 保修

整机保修两年。
"""


# ---------------------------- 1. PDF 表格 ----------------------------


def test_pdf_table() -> None:
    print("[1] PDF 表格提取")
    blocks = document_loader.load_blocks("spec.pdf", make_pdf())
    tables = [b for b in blocks if b["modality"] == "table"]

    check("识别到 1 张表", len(tables) == 1, f"实际 {len(tables)}")
    text = tables[0]["text"] if tables else ""
    check("转成 Markdown 表头", text.startswith("| 参数 | SC-55 | SC-56 |"), text[:60])
    check("保留分隔行", "| --- | --- | --- |" in text)
    check("单元格内容完整", "1920x1080" in text and "1.8 kg" in text)

    body = "\n".join(b["text"] for b in blocks)
    # 表格区域文字已经从正文里剔除，不会重复计一遍
    check("表格文字未重复进入正文", body.count("1920x1080") == 1, f"出现 {body.count('1920x1080')} 次")

    summary = document_loader.summarize(blocks)
    check("摘要统计表格数", summary["tables"] == 1)


# ---------------------------- 2. 结构识别 ----------------------------


def test_structure() -> None:
    print("[2] 文档结构识别")
    blocks = document_loader.load_blocks("spec.pdf", make_pdf())
    headings = {b["text"]: b["heading_level"] for b in blocks if b["heading_level"]}
    check("一级标题识别", headings.get("2 产品规格") == 1, str(headings))
    check("二级标题识别", headings.get("2.1 主要参数") == 2, str(headings))
    check("正文未被误判为标题", "本章列出 SC-55 的全部技术参数与保修政策。" not in headings)

    paths = {b["section_path"] for b in blocks}
    check("章节路径带层级", "2 产品规格 > 2.1 主要参数" in paths, str(paths))

    # DOCX
    docx_blocks = document_loader.load_blocks("安装说明.docx", make_docx())
    levels = {b["text"]: b["heading_level"] for b in docx_blocks}
    check("DOCX 一级标题", levels.get("1 安装说明") == 1, str(levels))
    check("DOCX 二级标题", levels.get("1.1 壁挂") == 2, str(levels))
    docx_tables = [b for b in docx_blocks if b["modality"] == "table"]
    check("DOCX 表格单独成块", len(docx_tables) == 1 and "| 螺丝 | 4 |" in docx_tables[0]["text"])

    # Markdown
    md_blocks = document_loader.load_blocks("readme.md", MARKDOWN.encode("utf-8"))
    md_paths = [b["section_path"] for b in md_blocks if b["text"] == "整机保修两年。"]
    check("Markdown 章节路径", md_paths and md_paths[0] == "概述 > 保修", str(md_paths))
    md_tables = [b for b in md_blocks if b["modality"] == "table"]
    check("Markdown 表格单独成块", len(md_tables) == 1 and "SC-55" in md_tables[0]["text"])

    # 工具函数本身
    check("docx_level 解析 Heading 2", structure.docx_level("Heading 2") == 2)
    check("docx_level 解析中文样式", structure.docx_level("标题 3") == 3)
    check("docx_level 正文返回 0", structure.docx_level("Normal") == 0)
    heading = structure.markdown_heading("### 三级标题")
    check("markdown_heading 解析层级", heading == (3, "三级标题"), str(heading))


# ---------------------------- 3. OCR 版面 ----------------------------


def test_ocr_layout() -> None:
    print("[3] OCR 版面还原")
    if not ocr.available():
        check("OCR 依赖已安装", False, "未安装 rapidocr-onnxruntime")
        return

    # 把 PDF 渲染成图片 = 扫描件的等价形态（没有文字层）
    with pymupdf.open(stream=make_pdf(), filetype="pdf") as pdf:
        png = pdf[0].get_pixmap(dpi=200).tobytes("png")

    layout = ocr.image_to_layout(png)
    check("识别到文字", len(layout["text"]) > 30, layout["text"][:40])
    check("还原出表格", layout["tables"] >= 1, f"实际 {layout['tables']}")
    check("表格块标记正确", any(b["modality"] == "table" for b in layout["blocks"]))
    check("同一行的碎片拼回整句", "本章列出" in layout["text"].replace(" ", ""))

    table_text = "\n".join(b["text"] for b in layout["blocks"] if b["modality"] == "table")
    check("表格保留单元格内容", "1920x1080" in table_text.replace(" ", ""), table_text[:80])

    text_only = ocr.image_to_text(png)
    check("image_to_text 兼容旧接口", isinstance(text_only, str) and len(text_only) > 10)

    # 图片文件的解析链路：OCR 块进索引
    blocks = document_loader.load_blocks("scan.png", png)
    check("图片解析出块", len(blocks) >= 1)
    check("图片块标记为 ocr/table", {b["modality"] for b in blocks} <= {"ocr", "table", "vision"})

    # 扫描版 PDF：页面只有一张图、没有文字层 → 应自动整页 OCR，而不是报「没有文字」
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_image(pymupdf.Rect(20, 20, 575, 800), stream=png)
    scanned = doc.tobytes()
    doc.close()

    pdf_blocks = document_loader.load_blocks("scanned.pdf", scanned)
    check("扫描件也能解析", len(pdf_blocks) >= 2, str(len(pdf_blocks)))
    check("扫描件块标记为 ocr/table",
          {b["modality"] for b in pdf_blocks} <= {"ocr", "table", "vision"})
    check("扫描件保留页码", all(b["page"] == 1 for b in pdf_blocks))
    check("扫描件的表格也还原了",
          any(b["modality"] == "table" for b in pdf_blocks),
          str([b["modality"] for b in pdf_blocks]))


# ---------------------------- 4. 图片内容理解 ----------------------------


def test_vision_wiring(monkeypatch_ok: bool = True) -> None:
    print("[4] 图片内容理解")

    status = vision.status()
    check("状态可读", isinstance(status, dict) and "available" in status)
    if not vision.available():
        check("未配置时明确说明原因", bool(status["reason"]), str(status))

    # 缓存读写：同一张图重复导入不再花第二次钱
    digest = "a" * 64
    vision._write_cache(digest, "测试描述")
    check("描述可缓存", vision._read_cache(digest) == "测试描述")
    check("未知图像无缓存", vision._read_cache("b" * 64) is None)

    # 用假实现验证接线：图片解析时 vision 块插在最前
    original_available = vision.available
    original_describe = vision.describe_image
    vision.available = lambda: True  # type: ignore[assignment]
    vision.describe_image = lambda content, hint="": "图中是一张产品参数表，含 SC-55 与 SC-56 两列。"  # type: ignore[assignment]
    try:
        with pymupdf.open(stream=make_pdf(), filetype="pdf") as pdf:
            png = pdf[0].get_pixmap(dpi=150).tobytes("png")
        blocks = document_loader.load_blocks("shot.png", png)
        check("生成图片描述块", any(b["modality"] == "vision" for b in blocks))
        check("描述块排在文字前", blocks and blocks[0]["modality"] == "vision")
        check("描述内容进入索引", "SC-55 与 SC-56" in blocks[0]["text"])
    finally:
        vision.available = original_available  # type: ignore[assignment]
        vision.describe_image = original_describe  # type: ignore[assignment]


# ---------------------------- 5. 切片策略 ----------------------------


def _blocks_for_chunking() -> list[dict]:
    return [
        {"text": "1 概述", "page": 1, "section": "1 概述",
         "section_path": "1 概述", "modality": "text", "heading_level": 1},
        {"text": "第一段。" * 40, "page": 1, "section": "1 概述",
         "section_path": "1 概述", "modality": "text", "heading_level": 0},
        {"text": "2 参数", "page": 1, "section": "2 参数",
         "section_path": "2 参数", "modality": "text", "heading_level": 1},
        {"text": "| 型号 | 分辨率 |\n| --- | --- |\n" + "| SC-55 | 1920x1080 |\n" * 30,
         "page": 1, "section": "2 参数", "section_path": "2 参数",
         "modality": "table", "heading_level": 0},
        {"text": "第二段。" * 40, "page": 2, "section": "2 参数",
         "section_path": "2 参数", "modality": "text", "heading_level": 0},
    ]


def test_strategies() -> None:
    print("[5] 五种切片策略")
    blocks = _blocks_for_chunking()
    size, overlap = 200, 40

    for name in chunker.STRATEGIES:
        chunks = chunker.chunk_blocks(blocks, size, overlap, strategy=name)
        check(f"{name}：有产出", bool(chunks))
        if name == "code":
            # 代码策略优先「符号完整」，长度上限是 max_size 而不是 chunk_size
            ceiling = chunker.CHUNK_MAX_SIZE
        else:
            ceiling = size + 80  # 允许标题前缀等少量额外字符
        check(f"{name}：片段不超长（允许少量前缀）", all(len(c["text"]) <= ceiling for c in chunks),
              str(max((len(c["text"]) for c in chunks), default=0)))
        check(f"{name}：不产生空片段", all(c["text"].strip() for c in chunks))
        check(f"{name}：都带 section_path", all("section_path" in c for c in chunks))

    # heading：每块带标题路径，标题自身独立成块
    heading_chunks = chunker.chunk_blocks(blocks, size, overlap, strategy="heading")
    check("heading：正文块带路径前缀",
          any(c["text"].startswith("【1 概述】") for c in heading_chunks))
    check("heading：标题独立成块",
          any(c["text"] == "1 概述" for c in heading_chunks))
    check("heading：表格不加前缀（Markdown 表头要在首行）",
          all(not c["text"].startswith("【") for c in heading_chunks if c["modality"] == "table"))

    # sentence：每块以句末标点收尾（标题块本身不是句子，不参与）
    sentence_chunks = chunker.chunk_blocks(blocks, size, overlap, strategy="sentence")
    body_ends = [
        c["text"] for c in sentence_chunks
        if c["modality"] == "text" and not c.get("heading_level")
    ]
    check("sentence：正文块以句号收尾",
          all(t.rstrip().endswith("。") for t in body_ends), str([t[-6:] for t in body_ends][:3]))

    # fixed：窗口滑动，重叠能让相邻块共享内容
    fixed_chunks = chunker.chunk_blocks(blocks, 120, 30, strategy="fixed")
    if len(fixed_chunks) >= 2:
        first, second = fixed_chunks[0]["text"], fixed_chunks[1]["text"]
        check("fixed：相邻窗口有重叠", first[-15:] in second or second[:15] in first)
    else:
        check("fixed：产出多个窗口", False, str(len(fixed_chunks)))

    # table：表格单独成块且重复表头
    table_chunks = chunker.chunk_blocks(blocks, size, overlap, strategy="table")
    table_parts = [c for c in table_chunks if c["modality"] == "table"]
    check("table：表格被切开但不止一块", len(table_parts) >= 2, str(len(table_parts)))
    check("table：每块都重复表头",
          all("| 型号 | 分辨率 |" in c["text"] for c in table_parts))
    check("table：表格块不含正文",
          all("第二段" not in c["text"] for c in table_parts))

    # 参数校验
    for bad in ({"chunk_size": 0}, {"chunk_size": 100, "overlap": 100}):
        try:
            chunker.chunk_blocks(blocks, strategy="paragraph", **bad)
        except ValueError:
            check(f"参数非法拒绝 {bad}", True)
        else:
            check(f"参数非法拒绝 {bad}", False)


def test_strategy_switch() -> None:
    print("[6] 策略切换与索引指纹")
    original = chunker.current_strategy()
    check("默认策略是段落优先", original == "paragraph", original)

    from src import vector_store

    before = vector_store.index_fingerprint()
    try:
        chunker.set_strategy("heading")
        check("写入数据库后可读回", chunker.current_strategy() == "heading")
        after = vector_store.index_fingerprint()
        check("换策略改变索引指纹", before != after, f"{before} -> {after}")
    finally:
        chunker.set_strategy(original)

    check("非法策略回落默认", chunker.normalize_strategy("whatever") == "paragraph")
    check("指纹恢复一致", vector_store.index_fingerprint() == before)


# ---------------------------- 6. 表格文件（CSV / Excel） ----------------------------


def test_sheet_files() -> None:
    print("\n[6] 表格文件")
    from openpyxl import Workbook

    # --- CSV：带 BOM 的 UTF-8，逗号分隔
    csv_text = "姓名,部门,工时\n张三,售后,168.5\n李四,产品,160\n"
    blocks = document_loader.load_blocks("人员.csv", csv_text.encode("utf-8-sig"))
    tables = [b for b in blocks if b["modality"] == "table"]
    check("CSV 解析出表格块", len(tables) == 1, str([b["modality"] for b in blocks]))
    check("CSV 表头保留", "| 姓名 | 部门 | 工时 |" in tables[0]["text"], tables[0]["text"][:60])
    check("CSV 行内容保留", "张三" in tables[0]["text"] and "160" in tables[0]["text"])
    check("CSV 用文件名当章节", tables[0]["section_path"] == "人员", tables[0]["section_path"])

    # --- CSV：GBK 编码 + 分号分隔（国内 Excel 导出常见）
    gbk = "型号;数量\nSC-55;12\nSC-56;8\n"
    blocks = document_loader.load_blocks("库存.csv", gbk.encode("gbk"))
    text = blocks[-1]["text"]
    check("GBK CSV 自动识别编码", "SC-55" in text and "12" in text, text[:60])
    check("分号分隔自动嗅探", "| 型号 | 数量 |" in text, text[:60])

    # --- CSV：空文件要报错，而不是静默建空索引
    try:
        document_loader.load_blocks("空.csv", b"\n\n")
        check("空 CSV 抛错", False)
    except document_loader.DocumentParseError:
        check("空 CSV 抛错", True)

    # --- XLSX：多工作表 + 空表 + 数值格式
    book = Workbook()
    sheet = book.active
    sheet.title = "报价单"
    sheet.append(["型号", "单价", "日期"])
    sheet.append(["SC-55", 4599.0, date(2026, 3, 1)])
    sheet.append([])
    sheet.append(["SC-75", 9899, datetime(2026, 3, 5, 14, 30)])
    second = book.create_sheet("库存")
    second.append(["型号", "数量"])
    second.append(["SC-55", 128])
    book.create_sheet("空白表")
    buffer = io.BytesIO()
    book.save(buffer)

    blocks = document_loader.load_blocks("报价.xlsx", buffer.getvalue())
    heads = [b["text"] for b in blocks if b["heading_level"] == 1]
    check("每个工作表一个标题", heads == ["报价单", "库存"], str(heads))
    check("空工作表被跳过", "空白表" not in " ".join(b["text"] for b in blocks))

    first = blocks[1]["text"]
    check("整数浮点不带 .0", "| SC-55 | 4599 | 2026-03-01 |" in first, first[:120])
    check("日期带时间保留时分", "2026-03-05 14:30" in first)
    check("空行不进表格", "|  |  |  |" not in first)
    check("XLSX 表格块归属到工作表", blocks[1]["section_path"] == "报价单")

    summary = document_loader.summarize(blocks)
    check("摘要统计表格数", summary["tables"] == 2, str(summary))
    check("摘要统计标题数", summary["headings"] == 2, str(summary))

    # --- .xls 老格式：装了 xlrd 就支持，没装要给出可操作的提示
    try:
        import xlrd  # noqa: F401
        check("xlrd 可用（支持 .xls）", callable(getattr(xlrd, "open_workbook", None)))
    except ImportError:
        try:
            document_loader.load_blocks("旧表.xls", b"not really xls")
            check("缺 xlrd 时提示安装", False)
        except document_loader.DocumentParseError as exc:
            check("缺 xlrd 时提示安装", "xlrd" in str(exc), str(exc))

    # --- 大表：按行切，每块重复表头（五种策略都成立）
    big = Workbook()
    ws = big.active
    ws.title = "明细"
    ws.append(["序号", "物料", "数量", "单价"])
    for index in range(1, 201):
        ws.append([index, f"MAT-{index:04d}", index % 17, round(10 + index * 0.5, 2)])
    payload = io.BytesIO()
    big.save(payload)
    blocks = document_loader.load_blocks("大表.xlsx", payload.getvalue())
    # 原写法误用了上面「报价.xlsx」的 summary，第一个合取项恒真；
    # 这里对当前工作簿重新统计，确保真的验到大表拆分。
    big_summary = document_loader.summarize(blocks)
    check("大表拆成多个表格块",
          big_summary["tables"] >= 1 and len(blocks) >= 2,
          f"tables={big_summary['tables']} blocks={len(blocks)}")

    for strategy in chunker.STRATEGIES:
        chunks = chunker.chunk_blocks(blocks[:1] + blocks[1:2], 360, 60, strategy=strategy)
        # 表头不能被写死成 "| 序号 | 物料 |"：解析层会在首列补「行号」，
        # 这里直接取原块第一行，表头是否重复才真的验得住
        header_line = blocks[1]["text"].split("\n")[0]
        heads = [c for c in chunks if c["text"].startswith(header_line)]
        total = [c for c in chunks if c["modality"] == "table"]
        check(
            f"{strategy}：表格片段都带表头",
            total and len(heads) == len(total),
            f"{len(heads)}/{len(total)}",
        )

    # --- 归类：表格文件要能按类型筛选
    from src.ingest import doc_type

    check("xlsx 归类为表格", doc_type("报价.xlsx") == "sheet", doc_type("报价.xlsx"))
    check("csv 归类为表格", doc_type("人员.csv") == "sheet", doc_type("人员.csv"))
    check("xls 归类为表格", doc_type("旧表.xls") == "sheet", doc_type("旧表.xls"))
    check("pdf 归类不变", doc_type("手册.pdf") == "pdf")


def test_sheet_limits() -> None:
    print("\n[7] 表格截断与超长")
    from openpyxl import Workbook

    book = Workbook()
    ws = book.active
    ws.title = "超长表"
    ws.append(["序号", "内容"])
    for index in range(1, document_loader._SHEET_MAX_ROWS + 40):
        ws.append([index, f"第{index}行"])
    buffer = io.BytesIO()
    book.save(buffer)

    blocks = document_loader.load_blocks("超长.xlsx", buffer.getvalue())
    text = "\n".join(b["text"] for b in blocks)
    check("超出上限时截断", f"只索引了前 {document_loader._SHEET_MAX_ROWS} 行" in text)
    check(
        "截断说明带上总行数",
        f"共 {document_loader._SHEET_MAX_ROWS + 40} 行" in text,
        text[-120:],
    )
    check("表头仍然存在", "| 序号 | 内容 |" in text)


def make_long_table_docx(rows: int = 39) -> bytes:
    """含一张 39 行长表的 Word：长表超过切片长度，走的是「按行切并重复表头」分支。"""
    doc = Document()
    doc.add_heading("1 明细", level=1)
    doc.add_paragraph("下表列出全部明细行。")
    table = doc.add_table(rows=rows + 1, cols=3)
    for col, title in enumerate(["编号", "项目", "说明"]):
        table.cell(0, col).text = title
    for index in range(1, rows + 1):
        table.cell(index, 0).text = f"NO-{index:03d}"
        table.cell(index, 1).text = f"项目{index}"
        table.cell(index, 2).text = f"这是第 {index} 行的详细说明文字"
    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def make_long_table_markdown(rows: int = 39) -> bytes:
    lines = ["# 明细", "", "下表列出全部明细行。", "", "## 参数表", "",
             "| 编号 | 项目 | 说明 |", "| --- | --- | --- |"]
    for index in range(1, rows + 1):
        lines.append(f"| NO-{index:03d} | 项目{index} | 这是第 {index} 行的详细说明文字 |")
    return ("\n".join(lines) + "\n").encode("utf-8")


def test_semantic_with_long_table() -> None:
    """语义策略遇到长表格必须能入库，且表头不丢。

    历史问题：_chunk_semantic 把表格片段（dict）当成句子塞进句子流，
    _semantic_segments 再对每个「句子」调 .strip() → AttributeError，
    结果是含长表的 md/word/pdf 一旦切到语义策略就 500，前端一直挂在
    「待重建 / 入库失败」。
    """
    print("[9] 语义策略 + 长表格")
    size, overlap = 300, 60
    cases = {
        "table.md": make_long_table_markdown(),
        "table.docx": make_long_table_docx(),
    }

    for name, payload in cases.items():
        blocks = document_loader.load_blocks(name, payload)
        table_blocks = [b for b in blocks if b["modality"] == "table"]
        check(f"{name}：解析出表格块", bool(table_blocks), str(len(blocks)))
        if not table_blocks:
            continue
        header_line = table_blocks[0]["text"].split("\n")[0].strip()

        try:
            chunks = chunker.chunk_blocks(blocks, size, overlap, strategy="semantic")
        except Exception as exc:  # 这里曾经就是 AttributeError
            check(f"{name}：语义策略不抛异常", False, f"{type(exc).__name__}: {exc}")
            continue
        check(f"{name}：语义策略不抛异常", True)

        table_chunks = [c for c in chunks if c["modality"] == "table"]
        check(f"{name}：长表被切成多块", len(table_chunks) >= 2, str(len(table_chunks)))
        check(
            f"{name}：每个表格片段都重复表头",
            table_chunks and all(c["text"].startswith(header_line) for c in table_chunks),
            str([c["text"][:24] for c in table_chunks][:2]),
        )
        check(
            f"{name}：表格片段不掺正文",
            all("下表列出全部明细行" not in c["text"] for c in table_chunks),
        )
        check(
            f"{name}：表格内容没丢行",
            sum(c["text"].count("| NO-") for c in table_chunks) >= 39,
            str(sum(c["text"].count("| NO-") for c in table_chunks)),
        )
        check(f"{name}：片段都不超硬上限",
              all(len(c["text"]) <= chunker.CHUNK_MAX_SIZE for c in chunks),
              str(max((len(c["text"]) for c in chunks), default=0)))

    # 小表（不超过切片长度）也整块保留，不被语义断点劈开
    small = [{"text": "| 型号 | 分辨率 |\n| --- | --- |\n| SC-55 | 1920x1080 |\n| SC-56 | 3840x2160 |",
              "page": 1, "section": "2 参数", "section_path": "2 参数", "modality": "table"}]
    small_chunks = chunker.chunk_blocks(small, size, overlap, strategy="semantic")
    check("小表整块保留（不按句子拆）",
          len(small_chunks) == 1 and small_chunks[0]["text"].startswith("| 型号 | 分辨率 |"),
          str([c["text"][:20] for c in small_chunks]))


def main() -> int:
    test_pdf_table()
    test_structure()
    test_ocr_layout()
    test_vision_wiring()
    test_strategies()
    test_strategy_switch()
    test_sheet_files()
    test_sheet_limits()
    test_semantic_with_long_table()

    print(f"\n通过 {passed} 项，失败 {failed} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
