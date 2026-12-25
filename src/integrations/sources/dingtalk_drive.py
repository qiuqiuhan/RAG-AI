"""钉钉钉盘内容源。

钉盘用新版 v1.0 接口（老版 topapi 已不推荐）：拿 accessToken 后调
``storage/spaces/{spaceId}/dentries/listAll`` —— 这个接口**平铺返回空间下所有条目**，
不用自己递归，比微盘省事。

下载同样两步：先问「下载信息」拿签名 URL（可能还带签名 header），再 GET 字节。
签名 URL 有时效，且不需要带 accessToken。
"""

from __future__ import annotations

import time

from src.integrations import http as ht
from src.integrations.sources.base import Item, Source, SourceError, format_ts

BASE = "https://api.dingtalk.com"

_PAGE = 50            # listAll 的 maxResults 上限就是 50
_MAX_FILES = 2000
_MAX_PAGES = 100

_TOKEN_CACHE: dict[str, tuple[str, float]] = {}


class DingtalkDriveSource(Source):
    name = "dingtalk_drive"
    label = "钉钉钉盘"
    required = ("app_key", "app_secret", "space_id", "union_id")
    doc_prefix = "钉盘"

    # ---------------------------- 鉴权 ----------------------------

    def _token(self) -> str:
        app_key = self.value("app_key")
        app_secret = self.value("app_secret")
        cached = _TOKEN_CACHE.get(app_key)
        if cached and cached[1] > time.time():
            return cached[0]

        data = ht.post(
            f"{BASE}/v1.0/oauth2/accessToken",
            {"appKey": app_key, "appSecret": app_secret},
        )
        token = str(data.get("accessToken") or "")
        if not token:
            raise SourceError(
                f"钉钉鉴权失败：{data.get('message') or data.get('code') or '没返回 accessToken'}"
                "（核对 appKey / appSecret）"
            )
        ttl = int(data.get("expireIn") or 7200)
        _TOKEN_CACHE[app_key] = (token, time.time() + max(60, ttl - 120))
        return token

    def _headers(self) -> dict:
        return {"x-acs-dingtalk-access-token": self._token(), "Content-Type": "application/json"}

    def _post(self, path: str, payload: dict | None = None) -> dict:
        space_id = self.value("space_id")
        union_id = self.value("union_id")
        data = ht.post(
            f"{BASE}{path}",
            payload=payload or {},
            params={"unionId": union_id},
            headers=self._headers(),
        )
        if isinstance(data, dict) and data.get("code") and int(data.get("code") or 0) != 0:
            raise SourceError(
                f"钉钉接口返回错误 {data.get('code')}：{data.get('message') or ''}"
            )
        return data if isinstance(data, dict) else {}

    # ---------------------------- 列举 ----------------------------

    def collect(self) -> list[Item]:
        space_id = self.value("space_id")
        out: list[Item] = []
        next_token = ""
        pages = 0

        while len(out) < _MAX_FILES and pages < _MAX_PAGES:
            option = {"maxResults": _PAGE, "order": "DESC"}
            if next_token:
                option["nextToken"] = next_token
            data = self._post(
                f"/v1.0/storage/spaces/{space_id}/dentries/listAll",
                {"option": option},
            )

            for row in data.get("dentries") or []:
                kind = str(row.get("type") or "").upper()
                if kind != "FILE":
                    continue          # 文件夹由 listAll 自己平铺，不用递归
                name = str(row.get("name") or "")
                if not name or not self.accept(name):
                    continue
                dentry_id = str(row.get("id") or "")
                if not dentry_id:
                    continue
                out.append(
                    Item(
                        id=dentry_id,
                        title=name,
                        filename=f"{self.doc_prefix}/{name}",
                        updated=format_ts(row.get("modifiedTime") or row.get("createTime")),
                        size=int(row.get("size") or 0),
                        kind="file",
                        url=str(row.get("path") or ""),
                        extra={"space_id": str(row.get("spaceId") or space_id)},
                    )
                )
                if len(out) >= _MAX_FILES:
                    break

            next_token = str(data.get("nextToken") or "")
            pages += 1
            if not next_token:
                break
        return out

    # ---------------------------- 取内容 ----------------------------

    def fetch(self, item: Item) -> bytes:
        space_id = item.extra.get("space_id") or self.value("space_id")
        data = self._post(
            f"/v1.0/storage/spaces/{space_id}/dentries/{item.id}/downloadInfos/query",
            {"withThumbnail": False},
        )
        info = data.get("headerSignatureInfo") or {}
        urls = info.get("resourceUrls") or data.get("resourceUrls") or []
        if not urls:
            raise SourceError(f"钉盘没给下载地址：{item.title}（确认应用有该空间的下载权限）")

        headers = info.get("headers") or {}
        return ht.request_bytes(str(urls[0]), headers=headers if isinstance(headers, dict) else None)

    def probe(self) -> dict:
        base = super().probe()
        base["space_id"] = self.value("space_id")
        return base