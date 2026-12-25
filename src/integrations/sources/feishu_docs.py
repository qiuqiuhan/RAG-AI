"""飞书云文档 / 知识库内容源。

飞书的文档不是「文件」，是块结构，不能直接下载 —— 必须走**导出任务**：
建任务（要什么格式）→ 轮询（排队几十秒很常见）→ 拿导出文件 token → 下载二进制。
导出产物 10 分钟后失效，所以拿到就立刻下，不留着。

两条入口：
* ``folder_token``  云空间某个文件夹（留空 = 我的空间根目录），递归子目录
* ``wiki_space_id`` 知识库，递归节点树（节点要换成 obj_token 才能导出）

两者都配时**先拉知识库再拉文件夹**，合并去重（同一份文档可能既在库里又在盘里，
token 相同，按 token 去重）。
"""

from __future__ import annotations

import time

from src.integrations import http as ht
from src.integrations.sources.base import Item, Source, SourceError, format_ts

BASE = "https://open.feishu.cn/open-apis"

# 导出要排队，但也不能无限等：单份文档最多等 90 秒
_POLL_INTERVAL = 1.5
_POLL_TIMES = 60
# 目录/节点递归的护栏，防止权限配错把整个租户遍历一遍
_MAX_DEPTH = 6
_MAX_NODES = 2000

# 文档类型 → 导出格式
_EXPORT_AS = {"doc": "docx", "docx": "docx", "sheet": "xlsx", "bitable": "xlsx"}
_EXT_OF_FORMAT = {"docx": ".docx", "xlsx": ".xlsx", "pdf": ".pdf", "csv": ".csv"}

_TOKEN_CACHE: dict[str, tuple[str, float]] = {}


class FeishuDocsSource(Source):
    name = "feishu_docs"
    label = "飞书云文档"
    required = ("app_id", "app_secret")
    doc_prefix = "飞书"

    # ---------------------------- 鉴权 ----------------------------

    def _token(self) -> str:
        app_id, app_secret = self.need()
        cached = _TOKEN_CACHE.get(app_id)
        if cached and cached[1] > time.time():
            return cached[0]
        data = ht.post(
            f"{BASE}/auth/v3/tenant_access_token/internal",
            {"app_id": app_id, "app_secret": app_secret},
        )
        if int(data.get("code") or 0) != 0:
            raise SourceError(
                f"飞书鉴权失败：{data.get('msg') or data.get('code')}"
                "（核对 app_id / app_secret，以及应用是否开了「云文档」相关权限）"
            )
        token = str(data.get("tenant_access_token") or "")
        if not token:
            raise SourceError("飞书鉴权失败：没返回 tenant_access_token")
        ttl = int(data.get("expire") or 7200)
        _TOKEN_CACHE[app_id] = (token, time.time() + max(60, ttl - 120))
        return token

    def _call(self, method: str, path: str, payload: dict | None = None, params: dict | None = None) -> dict:
        data = ht.request(
            method,
            f"{BASE}{path}",
            payload=payload,
            params=params,
            headers={"Authorization": f"Bearer {self._token()}"},
        )
        code = int(data.get("code") or 0)
        if code != 0:
            raise SourceError(
                f"飞书接口返回错误 {code}：{data.get('msg') or ''}（{path}）"
            )
        return data.get("data") or {}

    # ---------------------------- 列举 ----------------------------

    def collect(self) -> list[Item]:
        items: dict[str, Item] = {}

        wiki_space = self.value("wiki_space_id")
        if wiki_space:
            for item in self._wiki_items(wiki_space):
                items[item.id] = item

        folder = self.value("folder_token")
        # 没配知识库也没配文件夹：从根目录开始（我的空间）
        if folder or not wiki_space:
            for item in self._folder_items(folder, depth=0):
                items[item.id] = item

        return list(items.values())

    def _folder_items(self, folder_token: str, depth: int) -> list[Item]:
        if depth > _MAX_DEPTH:
            return []
        out: list[Item] = []
        page_token = ""
        seen_pages = 0

        while True:
            data = self._call(
                "GET",
                "/drive/v1/files",
                params={"folder_token": folder_token or "", "page_size": 200, "page_token": page_token},
            )
            for row in data.get("files") or []:
                token = str(row.get("token") or "")
                name = str(row.get("name") or "")
                kind = str(row.get("type") or "")
                if not token:
                    continue

                if kind == "folder":
                    out.extend(self._folder_items(token, depth + 1))
                    continue

                if kind == "shortcut":
                    # 快捷方式本身没有内容，指到目标才算数
                    info = row.get("shortcut_info") or {}
                    kind = str(info.get("target_type") or "")
                    token = str(info.get("target_token") or token)

                item = self._make_item(
                    token=token,
                    name=name,
                    kind=kind,
                    updated=row.get("modified_time") or row.get("created_time"),
                    size=row.get("size") or 0,
                    url=str(row.get("url") or ""),
                )
                if item:
                    out.append(item)
                if len(out) >= _MAX_NODES:
                    return out

            page_token = str(data.get("next_page_token") or "")
            seen_pages += 1
            if not data.get("has_more") or not page_token or seen_pages > 50:
                break
        return out

    def _wiki_items(self, space_id: str) -> list[Item]:
        out: list[Item] = []
        queue: list[tuple[str, int]] = [("", 0)]
        visited = 0

        while queue:
            parent, depth = queue.pop(0)
            page_token = ""
            pages = 0
            while True:
                data = self._call(
                    "GET",
                    f"/wiki/v2/spaces/{space_id}/nodes",
                    params={"page_size": 50, "page_token": page_token, "parent_node_token": parent},
                )
                for node in data.get("items") or []:
                    visited += 1
                    obj_token = str(node.get("obj_token") or "")
                    obj_type = str(node.get("obj_type") or "")
                    title = str(node.get("title") or "")
                    node_token = str(node.get("node_token") or "")

                    if node.get("has_child") and depth < _MAX_DEPTH:
                        queue.append((node_token, depth + 1))

                    # 知识库里也可能挂文件夹/附件块，只有文档类节点能导出
                    item = self._make_item(
                        token=obj_token,
                        name=title,
                        kind=obj_type,
                        updated=node.get("obj_edit_time") or node.get("node_edit_time"),
                        size=0,
                        url=str(node.get("url") or ""),
                    )
                    if item:
                        out.append(item)
                    if len(out) >= _MAX_NODES or visited >= _MAX_NODES:
                        return out

                page_token = str(data.get("page_token") or "")
                pages += 1
                if not data.get("has_more") or not page_token or pages > 50:
                    break
        return out

    def _make_item(self, token: str, name: str, kind: str, updated, size, url: str) -> Item | None:
        """把一条元数据变成 Item；不支持的格式直接返回 None（不是错误）。"""
        if not token or not name:
            return None
        kind = kind.lower()

        if kind == "file":
            # 普通附件：按原名后缀判断能不能解析
            if not self.accept(name):
                return None
            filename = name if "." in name else f"{name}.bin"
        elif kind in _EXPORT_AS:
            ext = _EXT_OF_FORMAT[_EXPORT_AS[kind]]
            base = name[:-5] if name.lower().endswith(".docx") else name
            filename = f"{base}{ext}"
        else:
            # mindnote / slides / minutes / board 之类，导出接口不支持
            return None

        return Item(
            id=token,
            title=name,
            filename=f"{self.doc_prefix}/{filename}",
            updated=format_ts(updated),
            size=int(size or 0),
            kind=kind,
            url=url or f"https://feishu.cn/{kind}/{token}",
            extra={"format": _EXPORT_AS.get(kind, "")},
        )

    # ---------------------------- 取内容 ----------------------------

    def fetch(self, item: Item) -> bytes:
        if item.kind == "file":
            return ht.request_bytes(
                f"{BASE}/drive/v1/files/{item.id}/download",
                headers={"Authorization": f"Bearer {self._token()}"},
            )
        return self._export(item)

    def _export(self, item: Item) -> bytes:
        """导出三步：建任务 → 轮询 → 下载导出产物。"""
        want = item.extra.get("format") or _EXPORT_AS.get(item.kind) or "docx"
        task = self._call(
            "POST",
            "/drive/v1/export_tasks",
            payload={"file_extension": want, "token": item.id, "type": item.kind},
        )
        ticket = str(task.get("ticket") or "")
        if not ticket:
            raise SourceError(f"飞书导出任务创建失败：{item.title}")

        file_token = ""
        last_error = ""
        for _ in range(_POLL_TIMES):
            time.sleep(_POLL_INTERVAL)
            data = self._call("GET", f"/drive/v1/export_tasks/{ticket}", params={"token": item.id})
            result = data.get("result") or {}
            status = int(result.get("job_status") or 0)
            last_error = str(result.get("job_error_msg") or "")
            if result.get("file_token") and status == 0:
                file_token = str(result["file_token"])
                break
            if status in (1, 2):      # 初始化 / 处理中
                continue
            if result.get("file_token") and last_error in ("", "success"):
                file_token = str(result["file_token"])
                break
            raise SourceError(
                f"飞书导出失败：{item.title}（{last_error or f'状态 {status}'}）"
            )

        if not file_token:
            raise SourceError(f"飞书导出超时：{item.title}（超过 {_POLL_TIMES * _POLL_INTERVAL:.0f} 秒）")

        # 导出文件 10 分钟后删除，这里立刻拉
        return ht.request_bytes(
            f"{BASE}/drive/v1/export_tasks/file/{file_token}/download",
            headers={"Authorization": f"Bearer {self._token()}"},
        )

    def probe(self) -> dict:
        base = super().probe()
        base["mode"] = "wiki" if self.value("wiki_space_id") else "drive"
        return base