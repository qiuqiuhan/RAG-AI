"""旧版二进制 Office（Word 97 .doc / PowerPoint 97 .ppt）的纯 Python 文本提取。

为什么单独一个模块：这两种格式不在 OOXML 里，python-docx / python-pptx 都读不了；
又不想为了它们把 LibreOffice 变成硬依赖，所以分两条路：

1. **优先走 LibreOffice**（装了就用）：`soffice --headless --convert-to` 转成
   docx / pptx，再交给常规解析器 —— 保真度最高，表格、图片、备注都还在。
2. **没装则走内置提取**（本模块）：直接解析文件内部的二进制结构，只保证把
   *文字* 完整拿出来（样式、图片、表格位置不保留），够 RAG 检索用。

内置提取的两条主线：

* `.doc`：OLE 复合文档 → `WordDocument` 流 → FIB 里的 piece table（Clx），
  逐片按压缩/非压缩解码。这是 Word 97 存正文的官方结构，中文文档也靠它
  （非压缩片段是 UTF-16LE，压缩片段是 cp1252）。
* `.ppt`：OLE 复合文档 → `PowerPoint Document` 流 → 按 8 字节记录头递归，
  取 `TextCharsAtom` / `TextBytesAtom` / `CString` 三种文本记录。

任何一步越界、版本不认识都退回启发式扫描，仍然拿不到文字才报错 ——
宁可给出「这份 .doc 读不出文字」的明确提示，也不要静默产出乱码。
"""

from __future__ import annotations

import io
import re
import shutil
import struct
import subprocess
import tempfile
import zipfile
from pathlib import Path

# ------------------------------- LibreOffice 转换 -------------------------------

# 常见安装位置：Windows 默认目录 + macOS / Linux 的 PATH 名
_SOFFICE_CANDIDATES = (
    r"C:\Program Files\LibreOffice\program\soffice.exe",
    r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    "/usr/bin/soffice",
    "/usr/local/bin/soffice",
)

_soffice_cache: str | None | bool = False


def soffice_path() -> str:
    """找 soffice 可执行文件；找不到返回空串。结果缓存，避免每次导入都探一遍。"""
    global _soffice_cache
    if _soffice_cache is not False:
        return _soffice_cache or ""

    from src.config import SOFFICE_PATH

    found = ""
    if SOFFICE_PATH and Path(SOFFICE_PATH).exists():
        found = SOFFICE_PATH
    else:
        for name in ("soffice", "libreoffice"):
            located = shutil.which(name)
            if located:
                found = located
                break
        if not found:
            for candidate in _SOFFICE_CANDIDATES:
                if Path(candidate).exists():
                    found = candidate
                    break

    _soffice_cache = found
    return found


def convert(content: bytes, suffix: str, timeout: int = 120) -> bytes | None:
    """用 LibreOffice 把 .doc/.ppt 转成 docx/pptx，返回新文件的字节。

    没装 LibreOffice、转换超时、产物缺失都返回 None，由调用方退回内置提取。
    `-env:UserInstallation` 指向临时目录：并发导入时不会抢同一个用户配置锁。
    """
    binary = soffice_path()
    if not binary:
        return None

    target = "docx" if suffix.lower() == ".doc" else "pptx"
    with tempfile.TemporaryDirectory(prefix="myrag-lo-") as workdir:
        work = Path(workdir)
        source = work / f"input{suffix.lower()}"
        source.write_bytes(content)
        profile = work / "profile"
        command = [
            binary,
            "--headless",
            "--norestore",
            "--nolockcheck",
            "--nodefault",
            f"-env:UserInstallation={profile.as_uri()}",
            "--convert-to",
            target,
            "--outdir",
            str(work),
            str(source),
        ]
        try:
            subprocess.run(
                command,
                check=False,
                timeout=timeout,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            return None

        produced = work / f"input.{target}"
        if not produced.exists():
            return None
        try:
            data = produced.read_bytes()
        except OSError:
            return None
    return data or None


# ------------------------------- 通用清洗 -------------------------------

# Word 里的域代码、图片锚点等控制符；留着会进索引，检索时变成噪声
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def clean_text(text: str) -> str:
    """把 Word/PPT 的段落标记、单元格标记统一成换行，去掉控制符。"""
    text = (
        text.replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\x0b", "\n")  # 手动换行
        .replace("\x0c", "\n")  # 分页符
        .replace("\x07", "\n")  # 单元格 / 行结束
        .replace("\x0e", "\n")  # 分栏符
        .replace("\t", " ")
    )
    # 域代码：\x13 指令 \x14 结果 \x15，只保留结果部分
    text = re.sub(r"\x13[^\x14]*\x14", "", text)
    text = text.replace("\x13", "").replace("\x14", "").replace("\x15", "")
    text = _CTRL.sub(" ", text)
    lines = [line.strip() for line in text.split("\n")]
    return "\n".join(line for line in lines if line)


def _paragraphs(text: str) -> list[str]:
    return [part.strip() for part in text.split("\n") if part.strip()]


# ------------------------------- Word 97 (.doc) -------------------------------


def _read_stream(ole, *names: str) -> bytes:
    for name in names:
        try:
            if ole.exists(name):
                return ole.openstream(name).read()
        except OSError:
            continue
    return b""


def doc_to_text(content: bytes) -> str:
    """取 .doc 正文：优先按 piece table 精确解码，失败退回启发式扫描。"""
    try:
        import olefile
    except ImportError as exc:  # pragma: no cover - 依赖随 requirements 安装
        raise RuntimeError("解析旧版 .doc 需要 olefile：pip install olefile") from exc

    try:
        ole = olefile.OleFileIO(io.BytesIO(content))
    except Exception as exc:
        raise ValueError(f"不是有效的 Word 97 文件：{exc}") from exc

    try:
        if not ole.exists("WordDocument"):
            raise ValueError("文件里没有 WordDocument 流，可能不是 .doc")

        document = _read_stream(ole, "WordDocument")
        # FIB 头部：0x000A 是 flags，其中 0x0200 位决定用 0Table 还是 1Table
        if len(document) < 0x0200:
            return _doc_heuristic(document)

        flags = struct.unpack_from("<H", document, 0x000A)[0]
        table_name = "1Table" if flags & 0x0200 else "0Table"
        table = _read_stream(ole, table_name, "0Table", "1Table")

        text = ""
        if table:
            text = _doc_piece_table(document, table)
        if not text.strip():
            text = _doc_heuristic(document)
        return clean_text(text)
    finally:
        try:
            ole.close()
        except Exception:
            pass


def _doc_piece_table(document: bytes, table: bytes) -> str:
    """按 Clx → PlcPcd 逐片解码正文。偏移是 [MS-DOC] 里的固定位置。"""
    try:
        fc_clx = struct.unpack_from("<I", document, 0x01A2)[0]
        lcb_clx = struct.unpack_from("<I", document, 0x01A6)[0]
    except struct.error:
        return ""

    if not lcb_clx or fc_clx + lcb_clx > len(table):
        return ""
    clx = table[fc_clx : fc_clx + lcb_clx]

    # Clx = 若干 Prc（0x01 开头）+ 一个 Pcdt（0x02 开头）
    position = 0
    while position < len(clx) and clx[position] == 0x01:
        if position + 3 > len(clx):
            return ""
        length = struct.unpack_from("<H", clx, position + 1)[0]
        position += 3 + length
    if position + 5 > len(clx) or clx[position] != 0x02:
        return ""

    lcb = struct.unpack_from("<I", clx, position + 1)[0]
    plc = clx[position + 5 : position + 5 + lcb]
    if len(plc) < 4:
        return ""

    # PlcPcd：n+1 个 CP（4 字节）+ n 个 PCD（8 字节）
    pieces = (len(plc) - 4) // 12
    if pieces <= 0:
        return ""

    cps = [struct.unpack_from("<I", plc, index * 4)[0] for index in range(pieces + 1)]
    pcd_base = (pieces + 1) * 4

    parts: list[str] = []
    for index in range(pieces):
        chars = cps[index + 1] - cps[index]
        if chars <= 0:
            continue
        try:
            fc_raw = struct.unpack_from("<I", plc, pcd_base + index * 8 + 2)[0]
        except struct.error:
            break

        compressed = bool(fc_raw & 0x40000000)
        offset = fc_raw & 0x3FFFFFFF
        if compressed:
            offset //= 2
            chunk = document[offset : offset + chars]
            if not chunk:
                continue
            # 压缩片段按 cp1252 存；映射表外的字节忽略，不抛异常
            text = chunk.decode("cp1252", errors="ignore")
        else:
            chunk = document[offset : offset + chars * 2]
            if not chunk:
                continue
            text = chunk.decode("utf-16-le", errors="ignore")
        parts.append(text)

    return "".join(parts)


def _doc_heuristic(document: bytes) -> str:
    """兜底：正文流里挑「像文字」的那段。

    Word 97 的正文多从 fcMin 开始；先按 fcMin..fcMac 截取，分别用 UTF-16LE 与
    cp1252 解码，谁的中文/字母多就用谁 —— 猜错也只是少内容，不会出乱码块。
    """
    start = 0
    end = len(document)
    try:
        fc_min = struct.unpack_from("<I", document, 0x0018)[0]
        fc_mac = struct.unpack_from("<I", document, 0x001C)[0]
        if 0 <= fc_min < fc_mac <= len(document):
            start, end = fc_min, fc_mac
    except struct.error:
        pass

    blob = document[start:end]
    best = ""
    best_score = 0.0
    for encoding in ("utf-16-le", "cp1252", "gb18030"):
        try:
            text = blob.decode(encoding, errors="ignore")
        except Exception:
            continue
        score = _text_score(text)
        if score > best_score:
            best, best_score = text, score
    return best if best_score > 0.05 else ""


def _text_score(text: str) -> float:
    """可读字符占比：用来在几种解码结果里挑最像正文的那个。"""
    if not text:
        return 0.0
    readable = 0
    for char in text:
        if char.isalnum() or char.isspace() or "\u4e00" <= char <= "\u9fff":
            readable += 1
    return readable / len(text)


# ------------------------------- PowerPoint 97 (.ppt) -------------------------------

# 记录类型：文本原子 / 字节文本原子 / C 字符串
_REC_TEXT_CHARS = 0x0FA0
_REC_TEXT_BYTES = 0x0FA8
_REC_CSTRING = 0x0FBA
_MAX_RECORD_DEPTH = 24


def ppt_to_text(content: bytes) -> str:
    """取 .ppt 每页的文字：递归走记录树，收集所有文本原子。"""
    try:
        import olefile
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("解析旧版 .ppt 需要 olefile：pip install olefile") from exc

    try:
        ole = olefile.OleFileIO(io.BytesIO(content))
    except Exception as exc:
        raise ValueError(f"不是有效的 PowerPoint 97 文件：{exc}") from exc

    try:
        stream = _read_stream(ole, "PowerPoint Document")
    finally:
        try:
            ole.close()
        except Exception:
            pass

    if not stream:
        raise ValueError("文件里没有 PowerPoint Document 流，可能不是 .ppt")

    paragraphs: list[str] = []
    _walk_ppt_records(stream, 0, len(stream), paragraphs, 0)
    if not paragraphs:
        paragraphs = _ppt_heuristic(stream)
    return clean_text("\n".join(paragraphs))


def _walk_ppt_records(
    data: bytes, start: int, end: int, out: list[str], depth: int
) -> None:
    """按 8 字节记录头遍历；容器记录（recVer=0xF）递归进子记录。"""
    if depth > _MAX_RECORD_DEPTH:
        return

    position = start
    while position + 8 <= end:
        try:
            ver_instance, rec_type, rec_len = struct.unpack_from("<HHI", data, position)
        except struct.error:
            return

        version = ver_instance & 0x000F
        body = position + 8
        body_end = body + rec_len
        # 长度越界说明已经错位，别继续往下猜
        if rec_len < 0 or body_end > end:
            return

        if version == 0x0F:
            _walk_ppt_records(data, body, body_end, out, depth + 1)
        elif rec_type == _REC_TEXT_CHARS:
            text = data[body:body_end].decode("utf-16-le", errors="ignore")
            _extend(out, text)
        elif rec_type == _REC_TEXT_BYTES:
            text = data[body:body_end].decode("cp1252", errors="ignore")
            _extend(out, text)
        elif rec_type == _REC_CSTRING:
            text = data[body:body_end].decode("utf-16-le", errors="ignore")
            _extend(out, text.strip("\x00"))

        position = body_end


# PowerPoint 母版里的提示语：每份 .ppt 都有，进了索引只会变成噪声
_PPT_PLACEHOLDERS = {
    "click to edit master title style",
    "click to edit master text styles",
    "click to edit master subtitle style",
    "单击此处编辑母版标题样式",
    "单击此处编辑母版文本样式",
    "单击此处编辑母版副标题样式",
    "第二级",
    "第三级",
    "第四级",
    "第五级",
    "second level",
    "third level",
    "fourth level",
    "fifth level",
}

# 文档标题记录（如 ___PPT2001）：不是正文
_PPT_TITLE_RECORD = re.compile(r"^_+PPT[\d_]*$", re.IGNORECASE)


def _extend(out: list[str], text: str) -> None:
    """文本原子内部用 \\r 分段，逐段收进段落列表。"""
    for part in re.split(r"[\r\n\x0b]", text):
        part = part.strip()
        if not part:
            continue
        if part.lower() in _PPT_PLACEHOLDERS or _PPT_TITLE_RECORD.match(part):
            continue
        if part not in out:  # 同一段文字常被重复记录，去重避免整页重复
            out.append(part)


def _ppt_heuristic(stream: bytes) -> list[str]:
    """兜底：直接在流里找 TextCharsAtom 记录，跳过无法解析的容器。"""
    found: list[str] = []
    position = stream.find(b"\xa0\x0f")
    while position != -1 and position + 8 <= len(stream):
        try:
            _, rec_type, rec_len = struct.unpack_from("<HHI", stream, position)
        except struct.error:
            break
        body = position + 8
        if rec_type in {_REC_TEXT_CHARS, _REC_TEXT_BYTES} and 0 < rec_len <= 65536:
            chunk = stream[body : body + rec_len]
            if rec_type == _REC_TEXT_CHARS:
                _extend(found, chunk.decode("utf-16-le", errors="ignore"))
            else:
                _extend(found, chunk.decode("cp1252", errors="ignore"))
        position = stream.find(b"\xa0\x0f", position + 2)
    return found


# ------------------------------- 对外入口 -------------------------------


def legacy_to_blocks(content: bytes, suffix: str) -> list[dict]:
    """.doc/.ppt → 块列表。段落按空行/行切，足够切片与检索使用。"""
    from src import structure

    suffix = suffix.lower()
    if suffix == ".doc":
        text = doc_to_text(content)
    elif suffix == ".ppt":
        text = ppt_to_text(content)
    else:
        raise ValueError(f"不支持的旧版格式：{suffix}")

    tracker = structure.SectionTracker()
    blocks: list[dict] = []
    for paragraph in _paragraphs(text):
        blocks.append(
            {
                "text": paragraph,
                "page": 0,
                "section": tracker.section,
                "section_path": tracker.path,
                "heading_level": 0,
                "modality": "text",
            }
        )
    return blocks


def looks_like_ooxml(content: bytes) -> str:
    """判断转换结果到底是 docx 还是 pptx（LibreOffice 偶尔会产出别的包）。"""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = archive.namelist()
    except zipfile.BadZipFile:
        return ""
    if any(name.startswith("word/") for name in names):
        return "docx"
    if any(name.startswith("ppt/") for name in names):
        return "pptx"
    return ""