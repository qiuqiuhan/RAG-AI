"""Embedding / OCR 的资源闸门：给「贵的动作」限并发。

后台任务可以有很多条排队，但真正同时打模型的只能有 N 个 —— 本地嵌入式模型
跑满会把整机 CPU 吃掉，第三方接口并发过高则直接 429。这里用信号量当闸门，
拿不到名额的线程在门外等，而不是失败。

为什么单独一个模块：依赖方向是 jobs → ingest → vector_store，闸门若写在 jobs 里，
vector_store 就得反过来 import jobs，形成环。所以抽成不依赖业务模块的小文件。
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Iterator

from src.config import EMBED_CONCURRENCY, OCR_CONCURRENCY, SLOT_WAIT_SECONDS


class SlotBusy(TimeoutError):
    """在门外等太久，没抢到名额。按阻塞类失败处理，可重试。"""


class _Slot:
    def __init__(self, name: str, size: int) -> None:
        self.name = name
        self.limit = max(1, int(size))
        self._sem = threading.BoundedSemaphore(self.limit)
        self._lock = threading.Lock()
        self._busy = 0
        self._waiting = 0

    @contextmanager
    def hold(self, timeout: float | None = None) -> Iterator[None]:
        wait = SLOT_WAIT_SECONDS if timeout is None else float(timeout)
        with self._lock:
            self._waiting += 1
        try:
            acquired = self._sem.acquire(timeout=wait)
        finally:
            with self._lock:
                self._waiting -= 1
        if not acquired:
            raise SlotBusy(
                f"{self.name} 排队超时（{wait:.0f}s）：当前并发上限 {self.limit}，"
                "已排队的任务还在跑"
            )
        with self._lock:
            self._busy += 1
        try:
            yield
        finally:
            with self._lock:
                self._busy -= 1
            self._sem.release()

    def snapshot(self) -> dict:
        return {
            "name": self.name,
            "limit": self.limit,
            "busy": self._busy,
            "waiting": self._waiting,
        }


_EMBED = _Slot("embedding", EMBED_CONCURRENCY)
_OCR = _Slot("ocr", OCR_CONCURRENCY)


def embed_slot(timeout: float | None = None):
    """包住一次向量化写入。用法：`with embed_slot(): collection.add_texts(...)`"""
    return _EMBED.hold(timeout)


def ocr_slot(timeout: float | None = None):
    """包住一次 OCR 识别。"""
    return _OCR.hold(timeout)


def snapshot() -> dict:
    return {"embedding": _EMBED.snapshot(), "ocr": _OCR.snapshot()}