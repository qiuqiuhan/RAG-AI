"""回调签名校验与报文解密（企业微信 / 钉钉 / 飞书）。

三家的算法不一样，混用会一直「验签失败」，所以分开写：

* **企业微信**：`msg_signature = sha1(sorted([token, timestamp, nonce, encrypt]))`，
  报文用 AES-256-CBC（key = base64decode(aes_key)，iv = key[:16]，PKCS7）。
* **钉钉**：出站签名 `sign = base64(hmac_sha256(secret, f"{timestamp}\\n{secret}"))`；
  入站回调有 `timestamp + sign` 头，这里按 `hmac_sha256(token, timestamp)` 校验，
  若你的应用不校验签名，把配置里的 `verify_mode` 改成 `token` 或 `none`。
* **飞书**：`X-Lark-Signature = sha256(timestamp + nonce + encrypt_key + body)`；
  未配 Encrypt Key 时走明文，用 `verification_token` 校验即可。

**AES 依赖**：Python 标准库没有 AES。这里按 `cryptography` → `pycryptodome` 顺序探测，
都没有时抛 `CryptoMissing`，由调用方转成「请 pip install cryptography」这种可执行提示，
绝不自己手写分组密码——那种代码错了不会报错，只会静默解出垃圾。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import time
from typing import Any


class SignatureError(Exception):
    """签名/令牌不匹配。调用方应返回 401，而不是 500。"""


class CryptoMissing(Exception):
    """缺少 AES 后端。调用方应返回 501 并给出安装提示。"""


CryptoMissing.hint = (  # type: ignore[attr-defined]
    "企业微信 / 钉钉的加密回调需要 AES：pip install cryptography（requirements-server.txt 已包含）"
)


# ---------------------------- AES-256-CBC ----------------------------


def aes_available() -> bool:
    """注意是 bool(...)：`_backend()` 缺库时返回空串，空串 `is not None` 会误判为可用。"""
    return bool(_backend())


def _backend() -> str:
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher  # noqa: F401

        return "cryptography"
    except ImportError:
        pass
    try:
        from Crypto.Cipher import AES  # noqa: F401

        return "pycryptodome"
    except ImportError:
        return ""


def _aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    if len(key) not in (16, 24, 32):
        raise SignatureError(f"AES 密钥长度不合法：{len(key)} 字节")
    if len(data) % 16:
        # 长度不对基本就是密钥/报文配错了，直接给可读错误，别把 ValueError 抛到路由层
        raise SignatureError("密文长度不是 16 的倍数，请检查 aes_key 与 Encrypt 字段")
    backend = _backend()
    if not backend:
        raise CryptoMissing(getattr(CryptoMissing, "hint", "缺少 AES 后端"))
    try:
        if backend == "cryptography":
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

            decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
            plain = decryptor.update(data) + decryptor.finalize()
        else:
            from Crypto.Cipher import AES

            plain = AES.new(key, AES.MODE_CBC, iv).decrypt(data)
    except SignatureError:
        raise
    except Exception as exc:
        raise SignatureError(f"解密失败（多半是 aes_key 不匹配）：{exc}") from exc
    return _unpad(plain)


def _unpad(data: bytes) -> bytes:
    if not data:
        raise SignatureError("解密结果为空")
    pad = data[-1]
    if pad < 1 or pad > 16 or pad > len(data):
        raise SignatureError("PKCS7 填充不合法，多半是密钥不对")
    return data[:-pad]


def _aes_key(raw: str) -> bytes:
    """企业微信/钉钉的 EncodingAESKey 是 43 位 base64（缺一个 =）。"""
    text = str(raw or "").strip()
    if not text:
        raise SignatureError("未配置 aes_key")
    padded = text + "=" * (-len(text) % 4)
    try:
        key = base64.b64decode(padded)
    except (binascii.Error, ValueError) as exc:
        raise SignatureError(f"aes_key 不是合法 base64：{exc}") from exc
    if len(key) != 32:
        raise SignatureError(f"aes_key 解出 {len(key)} 字节，应为 32 字节（43 位 base64）")
    return key


# ---------------------------- 企业微信 ----------------------------


def wecom_signature(token: str, timestamp: str, nonce: str, encrypt: str) -> str:
    parts = sorted([str(token or ""), str(timestamp or ""), str(nonce or ""), str(encrypt or "")])
    return hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()


def wecom_verify(token: str, signature: str, timestamp: str, nonce: str, encrypt: str) -> bool:
    if not token:
        raise SignatureError("未配置 token，无法校验企业微信回调")
    expected = wecom_signature(token, timestamp, nonce, encrypt)
    if not hmac.compare_digest(expected, str(signature or "").lower()):
        raise SignatureError("msg_signature 校验失败（token 不对，或 URL 上的参数被改过）")
    return True


def wecom_decrypt(encrypt: str, aes_key: str) -> str:
    """解开企业微信的 Encrypt 字段，返回明文 XML/JSON 字符串。"""
    key = _aes_key(aes_key)
    try:
        raw = base64.b64decode(str(encrypt or ""))
    except (binascii.Error, ValueError) as exc:
        raise SignatureError(f"Encrypt 不是合法 base64：{exc}") from exc
    plain = _aes_cbc_decrypt(key, key[:16], raw)
    if len(plain) < 20:
        raise SignatureError("解密结果长度异常")
    msg_len = int.from_bytes(plain[16:20], "big")
    if msg_len <= 0 or 20 + msg_len > len(plain):
        raise SignatureError("解密结果里的消息长度不合法")
    return plain[20 : 20 + msg_len].decode("utf-8", "replace")


# ---------------------------- 钉钉 ----------------------------


def dingtalk_out_sign(secret: str, timestamp: str | None = None) -> tuple[str, str]:
    """群机器人出站签名：返回 (timestamp, sign)，sign 需要 urlencode 后拼进 URL。"""
    ts = str(timestamp or int(time.time() * 1000))
    string_to_sign = f"{ts}\n{secret}"
    digest = hmac.new(
        str(secret).encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256
    ).digest()
    return ts, base64.b64encode(digest).decode("utf-8")


def dingtalk_verify(token: str, timestamp: str, sign: str) -> bool:
    if not token:
        raise SignatureError("未配置 token，无法校验钉钉回调")
    digest = hmac.new(
        str(token).encode("utf-8"), str(timestamp or "").encode("utf-8"), hashlib.sha256
    ).digest()
    expected = base64.b64encode(digest).decode("utf-8")
    if not hmac.compare_digest(expected, str(sign or "")):
        raise SignatureError("钉钉回调 sign 校验失败")
    return True


def dingtalk_decrypt(encrypt: str, aes_key: str) -> str:
    """钉钉回调的 encrypt 字段，结构与企微一致（16 字节随机 + 4 字节长度 + 消息）。"""
    key = _aes_key(aes_key)
    try:
        raw = base64.b64decode(str(encrypt or ""))
    except (binascii.Error, ValueError) as exc:
        raise SignatureError(f"encrypt 不是合法 base64：{exc}") from exc
    plain = _aes_cbc_decrypt(key, key[:16], raw)
    if len(plain) < 20:
        raise SignatureError("解密结果长度异常")
    msg_len = int.from_bytes(plain[16:20], "big")
    if msg_len <= 0 or 20 + msg_len > len(plain):
        raise SignatureError("解密结果里的消息长度不合法")
    return plain[20 : 20 + msg_len].decode("utf-8", "replace")


# ---------------------------- 飞书 ----------------------------


def feishu_bot_sign(secret: str, timestamp: str) -> str:
    """自定义机器人签名。

    注意与钉钉相反：飞书的 HMAC **key 是 stringToSign**、消息体为空，
    钉钉是 key 为 secret、消息体为 stringToSign。写反了会一直 19021 报错。
    """
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(
        string_to_sign.encode("utf-8"), b"", hashlib.sha256
    ).digest()
    return base64.b64encode(digest).decode("utf-8")


def feishu_signature(timestamp: str, nonce: str, encrypt_key: str, body: bytes | str) -> str:
    raw = body.encode("utf-8") if isinstance(body, str) else (body or b"")
    head = f"{timestamp}{nonce}{encrypt_key}".encode("utf-8")
    return hashlib.sha256(head + raw).hexdigest()


def feishu_verify(
    encrypt_key: str, timestamp: str, nonce: str, signature: str, body: bytes | str
) -> bool:
    if not encrypt_key:
        raise SignatureError("未配置 encrypt_key，无法校验飞书回调签名")
    expected = feishu_signature(timestamp, nonce, encrypt_key, body)
    if not hmac.compare_digest(expected, str(signature or "").lower()):
        raise SignatureError("X-Lark-Signature 校验失败")
    return True


def feishu_decrypt(encrypt: str, encrypt_key: str) -> str:
    """飞书 encrypt：key = sha256(encrypt_key)，iv 是密文前 16 字节。"""
    key = hashlib.sha256(str(encrypt_key or "").encode("utf-8")).digest()
    try:
        raw = base64.b64decode(str(encrypt or ""))
    except (binascii.Error, ValueError) as exc:
        raise SignatureError(f"encrypt 不是合法 base64：{exc}") from exc
    if len(raw) <= 16:
        raise SignatureError("飞书密文长度不合法")
    return _aes_cbc_decrypt(key, raw[:16], raw[16:]).decode("utf-8", "replace")


def feishu_token_ok(expected: str, payload: Any) -> bool:
    """明文模式下校验 verification_token（飞书在 header.token 或顶层 token）。"""
    got = ""
    if isinstance(payload, dict):
        header = payload.get("header") or {}
        got = str(header.get("token") or payload.get("token") or "")
    if not expected:
        raise SignatureError("未配置 verification_token，无法校验飞书回调")
    if not hmac.compare_digest(str(expected), got):
        raise SignatureError("verification_token 校验失败")
    return True


def parse_json(text: str) -> dict:
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}
