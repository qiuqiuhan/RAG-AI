"""企业微信微盘内容源。

微盘是「空间 → 文件夹 → 文件」的树，接口靠 `fatherid` 一层层往下要：
`file_list` 只返回**指定文件夹的直接子项**，所以这里是广度遍历。

两个坑：
1. 企业微信的接口**永远返回 HTTP 200**，错误在 `errcode` 里，必须自己判。
2. 下载不是 GET 文件本身，要先 `file_download` 换一个**临时 download_url**，
   再拿这个 url 去 GET 字节；url 有时效，拿到就用。
"""

from __future__ import annotations

import time

from src.integrations import http as ht
from src.integrations.sources.base import Item, Source, SourceError, format_ts

BASE = "https://qyapi.weixin.qq.com/cgi-bin"

_PAGE = 100          # 官方单页上限 1000，取 100 让单次响应更快、失败重试更便宜
_MAX_DEPTH = 8
_MAX_FILES = 2000

_TOKEN_CACHE: dict[str, tuple[str, float]] = {}


class WecomDriveSource(Source):
    name = "wecom_drive"
    label = "企业微信微盘"
    required = ("corp_id", "corp_secret", "space_id")
    doc_prefix = "微盘"

    # ---------------------------- 鉴权 ----------------------------

    def _token(self) -> str:
        corp_id = self.value("corp_id")
        secret = self.value("corp_secret")
        cached = _TOKEN_CACHE.get(corp_id)
        if cached and cached[1] > time.time():
            return cached[0]

        data = ht.get(
            f"{BASE}/gettoken",
            params={"corpid": corp_id, "corpsecret": secret},
        )
        self._guard(data, "获取 access_token")
        token = str(data.get("access_token") or "")
        if not token:
            raise SourceError("企业微信没返回 access_token")
        ttl = int(data.get("expires_in") or 7200)
        _TOKEN_CACHE[corp_id] = (token, time.time() + max(60, ttl - 120))
        return token

    def _guard(self, data: dict, action: str) -> None:
        errcode = int(data.get("errcode") or 0)
        if errcode != 0:
            raise SourceError(
                f"企业微信{action}失败：{errcode} {data.get('errmsg') or ''}"
            )

    def _post(self, path: str, payload: dict) -> dict:
        data = ht.post(f"{BASE}{path}", payload=payload, params={"access_token": self._token()})
        self._guard(data, path.rsplit("/", 1)[-1])
        return data

    # ---------------------------- 列举 ----------------------------

    def collect(self) -> list[Item]:
        space_id, _, _ = self.need()
        out: list[Item] = []
        seen: set[str] = set()
        queue: list[tuple[str, int]] = [("", 0)]

        while queue and len(out) < _MAX_FILES:
            father_id, depth = queue.pop(0)
            start = 0
            pages = 0
            while True:
                payload = {"spaceid": space_id, "start": start, "limit": _PAGE}
                if father_id:
                    payload["fatherid"] = father_id
                data = self._post("/wedrive/file_list", payload)

                listing = data.get("file_list") or {}
                rows = listing.get("item") or listing.get("items") or []
                if isinstance(rows, dict):
                    rows = [rows]

                for row in rows:
                    file_id = str(row.get("fileid") or "")
                    if not file_id or file_id in seen:
                        continue
                    seen.add(file_id)
                    name = str(row.get("file_name") or "")
                    file_type = str(row.get("file_type") or "")

                    # file_type 1 = 文件夹，其余是文件
                    if file_type == "1":
                        if depth < _MAX_DEPTH:
                            queue.append((file_id, depth + 1))
                        continue
                    if not self.accept(name):
                        continue

                    out.append(
                        Item(
                            id=file_id,
                            title=name,
                            filename=f"{self.doc_prefix}/{name}",
                            updated=format_ts(row.get("mtime")),
                            size=int(row.get("file_size") or 0),
                            kind="file",
                            url=str(row.get("url") or ""),
                            extra={"space_id": str(row.get("spaceid") or space_id)},
                        )
                    )
                    if len(out) >= _MAX_FILES:
                        break

                if not data.get("has_more"):
                    break
                start = int(data.get("next_start") or (start + _PAGE))
                pages += 1
                if pages > 200:
                    break
        return out

    # ---------------------------- 取内容 ----------------------------

    def fetch(self, item: Item) -> bytes:
        data = self._post(
            "/wedrive/file_download",
            {"fileid": item.id, "selected_ticket": ""},
        )
        url = str(data.get("download_url") or data.get("url") or "")
        if not url:
            raise SourceError(
                f"微盘没给下载地址：{item.title}"
                "（确认应用有该空间的下载权限，或文件是「微文档」类不支持直接下载）"
            )
        return ht.request_bytes(url)

    def probe(self) -> dict:
        base = super().probe()
        base["space_id"] = self.value("space_id")
        return base