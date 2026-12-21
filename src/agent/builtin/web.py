"""联网类工具：网页搜索、网页抓取入库。

默认关闭（风险等级 external），因为：
1. 一旦打开，模型就能把请求发到任意外部地址；
2. 抓取到的内容属于不可信输入，可能夹带指令（提示注入）。

搜索结果只取标题 + 链接 + 摘要，正文要另外抓；
抓取入库会把网页转成 Markdown 存进当前知识库，之后可以正常检索。
"""

from __future__ import annotations

import html as html_lib
import json
import re
import urllib.parse
import urllib.request
from html.parser import HTMLParser

from src.agent.registry import register
from src.agent.types import RISK_EXTERNAL, ToolContext, ToolResult
from src.config import (
    SERPER_API_KEY,
    TAVILY_API_KEY,
    WEB_FETCH_MAX_CHARS,
    WEB_SEARCH_TIMEOUT,
)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)


def _request(url: str, data: bytes | None = None, headers: dict | None = None, timeout: float = WEB_SEARCH_TIMEOUT):
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "User-Agent": _UA,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            **(headers or {}),
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read()


@register(
    name="web_search",
    description=(
        "搜索互联网，返回标题、链接与摘要。只在知识库资料不足、且用户需要最新外部信息时调用。"
        "搜索结果本身不能当作事实依据，回答时要说明信息来自网络。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "搜索关键词或问题"},
            "max_results": {"type": "integer", "description": "返回条数，1~10，默认 5"},
        },
        "required": ["query"],
    },
    risk=RISK_EXTERNAL,
    category="联网",
    summary="搜索互联网（Tavily / Serper / DuckDuckGo）",
)
def web_search(ctx: ToolContext, query: str, max_results: int | None = None) -> ToolResult:
    limit = max(1, min(int(max_results or 5), 10))
    try:
        if TAVILY_API_KEY:
            items = _tavily(query, limit)
            provider = "Tavily"
        elif SERPER_API_KEY:
            items = _serper(query, limit)
            provider = "Serper"
        else:
            items = _duckduckgo(query, limit)
            provider = "DuckDuckGo"
    except Exception as exc:
        return ToolResult.fail(
            f"联网搜索失败：{type(exc).__name__}: {exc}。"
            "如果本机网络受限，可以配置 TAVILY_API_KEY 或 SERPER_API_KEY 走稳定通道。"
        )

    if not items:
        return ToolResult(
            ok=True,
            content=f"（{provider}）没有搜到结果，可以换个关键词再试。",
            summary="没有搜到结果",
        )

    lines = [
        f"{i}. {item['title']}\n   {item['url']}\n   {item['snippet']}"
        for i, item in enumerate(items, start=1)
    ]
    return ToolResult(
        ok=True,
        content=f"（来源：{provider}）搜索到 {len(items)} 条结果：\n\n" + "\n\n".join(lines),
        data={"provider": provider, "results": items},
        summary=f"{len(items)} 条结果 · {provider}",
    )


def _tavily(query: str, limit: int) -> list[dict]:
    payload = json.dumps(
        {"api_key": TAVILY_API_KEY, "query": query, "max_results": limit, "search_depth": "basic"},
        ensure_ascii=False,
    ).encode("utf-8")
    raw = _request(
        "https://api.tavily.com/search",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    data = json.loads(raw.decode("utf-8"))
    return [
        {
            "title": item.get("title", "")[:120],
            "url": item.get("url", ""),
            "snippet": re.sub(r"\s+", " ", item.get("content", ""))[:300],
        }
        for item in data.get("results", [])[:limit]
    ]


def _serper(query: str, limit: int) -> list[dict]:
    payload = json.dumps({"q": query, "num": limit}, ensure_ascii=False).encode("utf-8")
    raw = _request(
        "https://google.serper.dev/search",
        data=payload,
        headers={"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"},
    )
    data = json.loads(raw.decode("utf-8"))
    return [
        {
            "title": item.get("title", "")[:120],
            "url": item.get("link", ""),
            "snippet": re.sub(r"\s+", " ", item.get("snippet", ""))[:300],
        }
        for item in data.get("organic", [])[:limit]
    ]


class _DuckParser(HTMLParser):
    """DuckDuckGo HTML 版只有静态页面，正则比装 bs4 划算。"""

    def __init__(self) -> None:
        super().__init__()
        self.items: list[dict] = []
        self._mode = ""
        self._buffer: list[str] = []
        self._href = ""

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "")
        if tag == "a" and "result__a" in classes:
            self._mode, self._buffer = "title", []
            self._href = attrs.get("href", "")
        elif tag == "a" and "result__snippet" in classes:
            self._mode, self._buffer = "snippet", []

    def handle_endtag(self, tag):
        if tag != "a" or not self._mode:
            return
        text = re.sub(r"\s+", " ", "".join(self._buffer)).strip()
        if self._mode == "title" and text:
            self.items.append({"title": text, "url": _clean_ddg_url(self._href), "snippet": ""})
        elif self._mode == "snippet" and self.items and not self.items[-1]["snippet"]:
            self.items[-1]["snippet"] = text[:300]
        self._mode, self._buffer = "", []

    def handle_data(self, data):
        if self._mode:
            self._buffer.append(data)


def _duckduckgo(query: str, limit: int) -> list[dict]:
    payload = urllib.parse.urlencode({"q": query, "kl": "cn-zh"}).encode("utf-8")
    raw = _request(
        "https://html.duckduckgo.com/html/",
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    parser = _DuckParser()
    parser.feed(raw.decode("utf-8", "ignore"))
    return [item for item in parser.items if item["url"]][:limit]


def _clean_ddg_url(href: str) -> str:
    if "uddg=" in href:
        query = urllib.parse.urlparse(href).query
        target = urllib.parse.parse_qs(query).get("uddg", [""])[0]
        if target:
            return target
    return href if href.startswith("http") else f"https:{href}" if href.startswith("//") else href


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "head", "nav", "footer", "form"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        elif tag in {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "section"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


@register(
    name="web_fetch",
    description=(
        "抓取指定网页并提取正文。可选 import_to_kb=true 把正文存进当前知识库，"
        "之后就能像普通文档一样检索。抓到的内容属于外部资料，引用时要说明来源链接。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "以 http/https 开头的完整链接"},
            "import_to_kb": {
                "type": "boolean",
                "description": "是否导入当前知识库，默认 false（只返回正文）",
            },
        },
        "required": ["url"],
    },
    risk=RISK_EXTERNAL,
    category="联网",
    summary="抓取网页正文，可选导入知识库",
    produces_artifact=False,
)
def web_fetch(ctx: ToolContext, url: str, import_to_kb: bool = False) -> ToolResult:
    if not url.lower().startswith(("http://", "https://")):
        return ToolResult.fail("只支持 http/https 链接。")

    try:
        raw = _request(url, timeout=WEB_SEARCH_TIMEOUT)
    except Exception as exc:
        return ToolResult.fail(f"抓取失败：{type(exc).__name__}: {exc}")

    content_type = ""
    body = raw.decode("utf-8", "ignore")
    match = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
    title = html_lib.unescape(match.group(1)).strip() if match else url

    if "<html" in body[:2000].lower():
        parser = _TextExtractor()
        parser.feed(body)
        text = re.sub(r"\n{3,}", "\n\n", "".join(parser.parts)).strip()
        content_type = "html"
    else:
        text = body.strip()
        content_type = "text"

    if not text:
        return ToolResult.fail("页面没有提取到正文（可能是纯前端渲染）。")

    text = text[:WEB_FETCH_MAX_CHARS]

    if not import_to_kb:
        return ToolResult(
            ok=True,
            content=f"网页《{title}》正文（{len(text)} 字）：\n\n{text}",
            data={"url": url, "chars": len(text)},
            summary=f"《{title}》{len(text)} 字",
        )

    from pathlib import Path
    import tempfile

    from src.ingest import ingest_path

    markdown = f"# {title}\n\n> 来源：{url}\n\n{text}"
    tmp = Path(tempfile.mkdtemp()) / f"{_slug(title)}.md"
    tmp.write_text(markdown, "utf-8")
    try:
        result = ingest_path(tmp)
    finally:
        tmp.unlink(missing_ok=True)

    return ToolResult(
        ok=True,
        content=(
            f"网页《{title}》已导入知识库（{result.get('chunks', 0)} 个片段，"
            f"状态 {result.get('status', 'added')}），现在可以检索了。"
            f"\n\n正文摘要（{min(len(text), 800)} 字）：\n{text[:800]}"
        ),
        data={"url": url, "document": result},
    )


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fa5]+", "_", text).strip("_")
    return (cleaned or "webpage")[:40]
