"""个人信息脱敏（手机号 / 身份证 / 银行卡 / 邮箱）。

设计取舍：**只在出站方向脱敏，不改库里的原文**。

理由有两条：
1. 检索要能用。把入库文本里的手机号打码，用户就再也搜不到「13800138000
   这个号码是谁的」——脱敏把功能一起脱掉了。
2. 原文要经得起核对。引用回溯、版本比对、法务取证都要求原文可查。

所以策略是：库里存原文，**发给外部模型之前**替换成掩码，界面上只在
引用条旁标一个「含 2 处个人信息，已脱敏后送模型」。内网本地模型不过这一道
（数据没出网，打码只会降低回答质量）。

识别规则只做「确定性」的那几种，宁可漏也不要错杀：

* 手机号：大陆 11 位，1[3-9] 开头，前后不能贴着别的数字
* 身份证：18 位（末位可为 X），**校验位必须算得过**，否则当成普通数字
* 银行卡：16~19 位，**Luhn 校验必须过**，并且不能是 18 位身份证
* 邮箱：常见的 user@domain 形态

掩码格式跟银行/运营商的习惯对齐：手机 138****8000、身份证前 6 后 4、
银行卡只留后 4、邮箱留首字母与域名。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# 手机号：前后用「非数字」做边界，避免把 13800138000 这种长数字串里的片段抠出来
_PHONE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")

# 身份证：18 位，前 17 位数字 + 末位数字或 X
_ID_CARD = re.compile(r"(?<!\d)(\d{17}[\dXx])(?!\d)")

# 银行卡：16~19 位连续数字（18 位的情况由身份证优先匹配掉）
_BANK_CARD = re.compile(r"(?<!\d)(\d{16,19})(?!\d)")

# 邮箱：不追求 RFC 完备，覆盖真实语料里的常见写法即可
_EMAIL = re.compile(r"(?<![\w.-])([A-Za-z0-9._%+-]{1,64})@([A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})+)(?![\w.-])")

_LABELS = {
    "phone": "手机号",
    "id_card": "身份证号",
    "bank_card": "银行卡号",
    "email": "邮箱",
}


@dataclass
class Finding:
    """一处命中：类型 + 原文（只在内部用于构造掩码，不对外返回）。"""

    kind: str
    start: int
    end: int
    raw: str
    masked: str = ""

    @property
    def label(self) -> str:
        return _LABELS.get(self.kind, self.kind)


@dataclass
class MaskResult:
    text: str
    findings: list[Finding] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for item in self.findings:
            out[item.kind] = out.get(item.kind, 0) + 1
        return out

    @property
    def total(self) -> int:
        return len(self.findings)

    def summary(self) -> str:
        """人话摘要，给界面和日志用：手机号 1 处、身份证号 2 处。"""
        counts = self.counts
        return "、".join(
            f"{_LABELS.get(kind, kind)} {count} 处" for kind, count in counts.items()
        )


# ---------------------------------------------------------------- 校验算法


def _id_card_ok(value: str) -> bool:
    """身份证校验位（GB 11643 的 ISO 7064:1983 MOD 11-2）。算不过就当普通数字。"""
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    checks = "10X98765432"
    body = value[:17]
    if not body.isdigit():
        return False
    total = sum(int(ch) * weight for ch, weight in zip(body, weights))
    return checks[total % 11].upper() == value[17].upper()


def _luhn_ok(value: str) -> bool:
    """银行卡 Luhn 校验。不校验的话 16 位订单号会被误判成卡号。"""
    if not value.isdigit():
        return False
    total = 0
    for index, ch in enumerate(reversed(value)):
        digit = int(ch)
        if index % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


# ---------------------------------------------------------------- 掩码格式


def _mask_phone(value: str) -> str:
    return f"{value[:3]}****{value[-4:]}"


def _mask_id_card(value: str) -> str:
    return f"{value[:6]}{'*' * 8}{value[-4:]}"


def _mask_bank_card(value: str) -> str:
    return f"{'*' * (len(value) - 4)}{value[-4:]}"


def _mask_email(local: str, domain: str) -> str:
    head = local[0] if local else "*"
    return f"{head}***@{domain}"


# ---------------------------------------------------------------- 对外接口


def _collect(text: str) -> list[Finding]:
    """按「长规则优先」收集命中，重叠的只保留先匹配到的那一条。

    顺序很关键：18 位身份证同时也满足「16~19 位数字」，先收身份证，
    银行卡那一步就会跳过这段区间，不会把同一个号码报两遍。
    """
    taken: list[Finding] = []
    occupied: list[tuple[int, int]] = []

    def free(start: int, end: int) -> bool:
        return all(end <= a or start >= b for a, b in occupied)

    for match in _ID_CARD.finditer(text):
        raw = match.group(1)
        if not _id_card_ok(raw):
            continue
        taken.append(Finding("id_card", match.start(1), match.end(1), raw, _mask_id_card(raw)))
        occupied.append((match.start(1), match.end(1)))

    for match in _BANK_CARD.finditer(text):
        raw = match.group(1)
        if not free(match.start(1), match.end(1)):
            continue
        if not _luhn_ok(raw):
            continue
        taken.append(
            Finding("bank_card", match.start(1), match.end(1), raw, _mask_bank_card(raw))
        )
        occupied.append((match.start(1), match.end(1)))

    for match in _PHONE.finditer(text):
        raw = match.group(1)
        if not free(match.start(1), match.end(1)):
            continue
        taken.append(Finding("phone", match.start(1), match.end(1), raw, _mask_phone(raw)))
        occupied.append((match.start(1), match.end(1)))

    for match in _EMAIL.finditer(text):
        if not free(match.start(0), match.end(0)):
            continue
        raw = match.group(0)
        taken.append(
            Finding(
                "email",
                match.start(0),
                match.end(0),
                raw,
                _mask_email(match.group(1), match.group(2)),
            )
        )
        occupied.append((match.start(0), match.end(0)))

    return sorted(taken, key=lambda item: item.start)


def mask(text: str) -> MaskResult:
    """把文本里的个人信息替换成掩码，并返回命中明细。

    没有任何命中时原样返回同一个字符串对象，调用方可以直接用 `is` 判断
    有没有改动（拼提示词时能省掉一次拷贝）。
    """
    if not text:
        return MaskResult(text or "")
    findings = _collect(text)
    if not findings:
        return MaskResult(text)

    pieces: list[str] = []
    cursor = 0
    for item in findings:
        pieces.append(text[cursor : item.start])
        pieces.append(item.masked)
        cursor = item.end
    pieces.append(text[cursor:])
    return MaskResult("".join(pieces), findings)


def scan(text: str) -> dict[str, int]:
    """只数不改：给「这条片段含几处个人信息」这类提示用。"""
    return mask(text).counts


def has_pii(text: str) -> bool:
    return mask(text).total > 0