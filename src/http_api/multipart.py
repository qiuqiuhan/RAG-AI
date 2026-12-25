"""multipart 上传解析：把收到的字节包装成 ingest 能吃的上传对象。"""

from __future__ import annotations

import email
from email import policy



class UploadedBlob:
    """把收到的字节包装成带 name / getvalue() 的上传对象，复用 ingest 逻辑。"""

    def __init__(self, name: str, data: bytes) -> None:
        self.name = name
        self._data = data

    def getvalue(self) -> bytes:
        return self._data


def _parse_multipart(content_type: str, body: bytes) -> tuple[str, bytes] | None:
    try:
        raw = b"Content-Type: " + content_type.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
        message = email.message_from_bytes(raw, policy=policy.default)
    except Exception:
        return None
    if not message.is_multipart():
        return None
    for part in message.iter_parts():
        filename = part.get_filename()
        if filename:
            payload = part.get_payload(decode=True)
            if payload:
                return filename, payload
    return None


def _empty_uploads(content_type: str, body: bytes) -> list[str]:
    """表单里「有文件字段但内容为 0 字节」的文件名。

    用户选了个空文件时，`_parse_multipart` 会返回 None（它只收非空载荷），
    如果一律回「没有找到文件字段」，用户会以为浏览器没把文件带上，
    而实际要修的只是「换一个非空文件」。
    """
    try:
        raw = b"Content-Type: " + content_type.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
        message = email.message_from_bytes(raw, policy=policy.default)
    except Exception:
        return []
    if not message.is_multipart():
        return []
    names: list[str] = []
    for part in message.iter_parts():
        filename = part.get_filename()
        if not filename:
            continue
        if not part.get_payload(decode=True):
            names.append(filename)
    return names


def _parse_multipart_files(content_type: str, body: bytes) -> list[tuple[str, bytes]]:
    """批量上传：把表单里所有带文件名的 part 都取出来。

    前端的批量上传一次请求带多个文件，走这个函数；单文件仍然用
    `_parse_multipart`（返回第一个文件），两者共用同一套 MIME 解析。
    """
    try:
        raw = b"Content-Type: " + content_type.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
        message = email.message_from_bytes(raw, policy=policy.default)
    except Exception:
        return []
    if not message.is_multipart():
        return []
    files: list[tuple[str, bytes]] = []
    for part in message.iter_parts():
        filename = part.get_filename()
        if not filename:
            continue
        payload = part.get_payload(decode=True)
        if payload:
            files.append((filename, payload))
    return files
