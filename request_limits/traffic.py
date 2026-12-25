"""
每個人每天用掉多少對外流量：回應他的請求，加上把他的工作狀態寫進資料庫。

為什麼要算：Render 免費方案每月的對外流量是固定的，用完整個服務會停到下個月。
每 IP 的次數上限擋不住登入後的用法——下載一份大檔案一次就是好幾 MB，一份很長的
工作每幾秒也會把整包狀態寫進資料庫一次。

分兩段擋，不能一到上限就全部拒絕：查進度的請求也被拒絕的話，前端會把還在跑的工作
當成失敗，已經付費算出來的結果也拿不到。
- over_limit：到上限。不能再開始新的處理；已經在跑的跑完為止，下載不受影響。
- far_over_limit：到兩倍。全部拒絕，只有刻意重複下載才會走到這裡。

計數放在行程記憶體裡，理由同 limits.py；重啟會歸零。
"""

from __future__ import annotations

import gzip
import threading
import time

from flask import request

from configs import config

_COMPRESS_MIN_BYTES = 1000

_WINDOW_SECONDS = 86400
_lock = threading.Lock()
_used: dict[str, tuple[float, int]] = {}


def compress(response) -> None:
    """JSON 回應壓縮後再送。查進度的回應帶著到目前為止的整份處理紀錄，每 5 秒送一次，
    批數多的工作累計起來有幾百 MB；紀錄的內容高度重複，壓縮後剩不到五分之一。"""
    if (
        response.mimetype != "application/json"
        or response.direct_passthrough
        or response.content_encoding
        or request.accept_encodings.quality("gzip") <= 0
    ):
        return
    data = response.get_data()
    if len(data) < _COMPRESS_MIN_BYTES:
        return
    response.set_data(gzip.compress(data, compresslevel=5, mtime=0))
    response.content_encoding = "gzip"
    response.vary.add("Accept-Encoding")


def _current(key: str, now: float) -> tuple[float, int]:
    started, used = _used.get(key, (now, 0))
    return (now, 0) if now - started >= _WINDOW_SECONDS else (started, used)


def add(email: str | None, size: int) -> None:
    if not email:
        return
    key, now = email.lower(), time.monotonic()
    with _lock:
        started, used = _current(key, now)
        _used[key] = (started, used + size)


def _used_times(email: str | None) -> float:
    """今天用掉上限的幾倍。"""
    if not email:
        return 0.0
    key, now = email.lower(), time.monotonic()
    with _lock:
        return _current(key, now)[1] / (config.USER_DAILY_TRAFFIC_MB * 1024 * 1024)


def over_limit(email: str | None) -> bool:
    return _used_times(email) >= 1


def far_over_limit(email: str | None) -> bool:
    return _used_times(email) >= 2
