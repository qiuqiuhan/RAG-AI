"""Confluence / 内部 Wiki 内容源。

云版（*.atlassian.net）和自建 Server/DC 用的是同一套 REST API，只是鉴权不同：
* 云版：邮箱 + API Token，走 Basic
* Server/DC：个人访问令牌（PAT），走 Bearer（`username` 留空即自动切 Bearer）

页面正文在 `body.storage`（XHTML 存储格式），转成文本后以 `.md` 入库；
页面挂的附件（PDF、Word 等）可以一并拉，但要显式打开 `include_attachments` ——
大多数 Wiki 附件是截图和模板，全拉会把知识库灌满噪声。
"""

from __future__ import annotations

from src.integrations import http as ht
from src.integrations.sources.base import Item, Source, SourceError, basic_auth, format_ts
from src.integrations.sources.html_text import html_to_text

_PAGE = 50
_MAX_PAGES = 2000


class ConfluenceSource(Source):
    name = "confluence"
    label = "Confluence / Wiki"
    required = ("base_url", "token")
    doc_prefix = "Wiki"

    # ---------------------------- 请求 ----------------------------

    def _headers(self) -> dict:
        base_url, token = self.need("base_url", "token")
        user = self.value("username")
        headers = {"Accept": "application/json"}
        if user:
            headers["Authorization"] = basic_auth(user, token)
        else:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _api(self, path: str, params: dict | None = None) -> dict:
        base_url = self.value("base_url").rstrip("/")
        data = ht.request("GET", f"{base_url}{path}", params=params, headers=self._headers())
        if not isinstance(data, dict):
            raise SourceError(f"Confluence 返回了非 JSON 内容（{path}），检查 base_url 是否指向站点根路径")
        if data.get("message") and not data.get("results"):
            raise SourceError(f"Confluence 返回错误：{data.get('message')}")
        return data

    # ---------------------------- 列举 ----------------------------

    def collect(self) -> list[Item]:
        self.need()
        out: list[Item] = []
        cql = self.value("cql")
        space_key = self.value("space_key")
        content_type = self.value("content_type") or "page"
        start = 0

        for _ in range(_MAX_PAGES):
            if cql:
                data = self._api(
                    "/rest/api/content/search",
                    {"cql": cql, "limit": _PAGE, "start": start, "expand": "version"},
                )
            else:
                if not space_key:
                    raise SourceError("Confluence 需要配置 space_key（或直接用 cql 指定范围）")
                data = self._api(
                    "/rest/api/content",
                    {
                        "spaceKey": space_key,
                        "type": content_type,
                        "limit": _PAGE,
                        "start": start,
                        "expand": "version",
                    },
                )

            rows = data.get("results") or []
            for row in rows:
                page_id = str(row.get("id") or "")
                title = str(row.get("title") or "")
                if not page_id or not title:
                    continue
                version = row.get("version") or {}
                link = str((row.get("_links") or {}).get("webui") or "")
                out.append(
                    Item(
                        id=page_id,
                        title=title,
                        filename=f"{self.doc_prefix}/{title}.md",
                        updated=format_ts(version.get("when")),
                        size=0,
                        kind=content_type,
                        url=f"{self.value('base_url').rstrip('/')}{link}" if link else "",
                        extra={"version": version.get("number") or 0, "rev": str(version.get("number") or "")},
                    )
                )
                if len(out) >= _MAX_PAGES:
                    return out

            if len(rows) < _PAGE:
                break
            start += _PAGE

        if self.value("include_attachments").lower() in ("1", "true", "yes", "on"):
            for item in list(out):
                out.extend(self._attachments(item))
        return out

    def _attachments(self, page: Item) -> list[Item]:
        try:
            data = self._api(
                f"/rest/api/content/{page.id}/child/attachment",
                {"limit": 50, "expand": "version"},
            )
        except Exception:
            return []      # 附件是加分项，取不到不影响页面本身

        out: list[Item] = []
        for row in data.get("results") or []:
            title = str(row.get("title") or "")
            if not title or not self.accept(title):
                continue
            links = row.get("_links") or {}
            download = str(links.get("download") or "")
            version = row.get("version") or {}
            out.append(
                Item(
                    id=f"{page.id}:att:{row.get('id')}",
                    title=title,
                    filename=f"{self.doc_prefix}/附件/{title}",
                    updated=format_ts(version.get("when")),
                    size=int((row.get("extensions") or {}).get("fileSize") or 0),
                    kind="attachment",
                    url=f"{self.value('base_url').rstrip('/')}{download}" if download else "",
                    extra={"download": download},
                )
            )
        return out

    # ---------------------------- 取内容 ----------------------------

    def fetch(self, item: Item) -> bytes:
        base_url = self.value("base_url").rstrip("/")

        if item.kind == "attachment":
            path = str(item.extra.get("download") or "")
            if not path:
                raise SourceError(f"附件没有下载地址：{item.title}")
            url = path if path.startswith("http") else f"{base_url}{path}"
            return ht.request_bytes(url, headers=self._headers())

        data = self._api(f"/rest/api/content/{item.id}", {"expand": "body.storage,version"})
        body = ((data.get("body") or {}).get("storage") or {}).get("value") or ""
        text = html_to_text(body)
        if not text:
            raise SourceError(f"页面没有正文：{item.title}")
        # 标题由 document_body 统一补，这里只给正文
        return text.encode("utf-8")