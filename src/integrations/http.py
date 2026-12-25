"""极简 HTTP 客户端：只用标准库，失败重试一次。

不用 requests 的原因：它并不是本项目的直接依赖（是 openai 带进来的），
企业集成不该因为「谁升级了 openai」而挂掉。urllib 足够覆盖 webhook 与
REST 拉取这两种场景，也省掉一个要维护的版本约束。
"""

from __future__ import annotations

import json
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

from src.config import INTEGRATIONS_RETRY, INTEGRATIONS_TIMEOUT


class HttpError(Exception):
    """HTTP 调用失败。message 里带状态码与响应片段，方便在界面直接展示。"""

    def __init__(self, message: str, status: int = 0, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


def _open(request: urllib.request.Request, timeout: float) -> bytes:
    context = ssl.create_default_context()
    with urllib.request.urlopen(request, timeout=timeout, context=context) as resp:
        return resp.read()


def request(
    method: str,
    url: str,
    payload: dict | list | None = None,
    headers: dict | None = None,
    params: dict | None = None,
    timeout: float | None = None,
    retry: int | None = None,
) -> dict:
    """发一个 JSON 请求，返回解析后的 dict（非 JSON 响应返回 {"raw": ...}）。

    只对「连接失败 / 5xx / 429」重试：4xx 是配置问题，重试也是白重试。
    """
    if not str(url or "").strip():
        raise HttpError("URL 为空，请先在配置里填地址")
    target = str(url).strip()
    if params:
        joiner = "&" if "?" in target else "?"
        target = target + joiner + urllib.parse.urlencode(
            {k: v for k, v in params.items() if v is not None}
        )

    data = None
    head = {"Content-Type": "application/json; charset=utf-8", "Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    head.update({k: str(v) for k, v in (headers or {}).items() if v is not None})

    attempts = max(0, int(INTEGRATIONS_RETRY if retry is None else retry)) + 1
    wait = float(INTEGRATIONS_TIMEOUT if timeout is None else timeout)
    last: Exception | None = None

    for attempt in range(attempts):
        request_obj = urllib.request.Request(target, data=data, headers=head, method=method.upper())
        try:
            raw = _open(request_obj, wait)
            text = raw.decode("utf-8", "replace")
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                return {"raw": text[:2000], "status": 200}
            return parsed if isinstance(parsed, dict) else {"items": parsed, "status": 200}
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:400]
            except Exception:
                pass
            if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < attempts:
                last = HttpError(f"HTTP {exc.code}", exc.code, detail)
                time.sleep(0.6 * (attempt + 1))
                continue
            raise HttpError(f"HTTP {exc.code}：{detail or exc.reason}", exc.code, detail) from exc
        except (urllib.error.URLError, socket.timeout, TimeoutError) as exc:
            last = HttpError(f"连不上：{getattr(exc, 'reason', exc)}")
            if attempt + 1 < attempts:
                time.sleep(0.6 * (attempt + 1))
                continue
            raise last from exc

    raise last or HttpError("请求失败")


def get(url: str, **kwargs) -> dict:
    return request("GET", url, **kwargs)


def post(url: str, payload: dict | None = None, **kwargs) -> dict:
    return request("POST", url, payload=payload, **kwargs)


def request_bytes(
    url: str,
    headers: dict | None = None,
    timeout: float | None = None,
    retry: int | None = None,
    max_bytes: int = 80 * 1024 * 1024,
) -> bytes:
    """下载二进制（文档附件、导出产物）。语义与 request 一致：只对网络/5xx/429 重试。

    `max_bytes` 是硬上限：企业云盘里动辄几个 G 的视频，拉下来只会把进程撑爆。
    """
    if not str(url or "").strip():
        raise HttpError("下载地址为空")
    head = {"Accept": "*/*"}
    head.update({k: str(v) for k, v in (headers or {}).items() if v is not None})

    attempts = max(0, int(INTEGRATIONS_RETRY if retry is None else retry)) + 1
    wait = float(INTEGRATIONS_TIMEOUT if timeout is None else timeout)
    last: Exception | None = None

    for attempt in range(attempts):
        request_obj = urllib.request.Request(str(url).strip(), headers=head, method="GET")
        try:
            with urllib.request.urlopen(
                request_obj, timeout=wait, context=ssl.create_default_context()
            ) as resp:
                length = int(resp.headers.get("Content-Length") or 0)
                if length and length > max_bytes:
                    raise HttpError(f"文件过大（{length / 1024 / 1024:.1f} MB），已跳过")
                data = resp.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise HttpError(f"文件超过 {max_bytes / 1024 / 1024:.0f} MB，已跳过")
                return data
        except HttpError:
            raise
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < attempts:
                last = HttpError(f"HTTP {exc.code}", exc.code, detail)
                time.sleep(0.6 * (attempt + 1))
                continue
            raise HttpError(f"下载失败 HTTP {exc.code}：{detail or exc.reason}", exc.code, detail) from exc
        except (urllib.error.URLError, socket.timeout, TimeoutError) as exc:
            last = HttpError(f"连不上：{getattr(exc, 'reason', exc)}")
            if attempt + 1 < attempts:
                time.sleep(0.6 * (attempt + 1))
                continue
            raise last from exc

    raise last or HttpError("下载失败")
