"""
桌面版 App 強制更新門檻的讀取層（表結構見 db_utils/schema.py 的
_ensure_app_versions）。目前只有讀取——調整門檻直接改 Neon 裡的
資料，還沒有另外做管理員介面。

版本檢查（GET /api/version_check）不需要登入，誰都能呼叫，所以它只讀記憶體，
絕不連資料庫。Neon 免費方案的額度算的是「資料庫醒著多久」，閒置 5 分鐘才會睡：
只要不用登入的請求有機會連一次，就能讓資料庫一直醒著、把整個月的額度提早用完。
「查過就快取一分鐘」擋不住，那只是把連線的間隔拉長。

整張表（只有幾列）改在本來就會連資料庫的時候讀進來：行程啟動時、每小時的背景
清理（app.py），以及管理員使用管理介面時（refresh_if_stale）。在 Neon 改了門檻
之後，打開一次管理介面就會生效，不然最晚一小時。

讀資料庫的那一段刻意不包在鎖裡（鎖裡不能包網路呼叫，理由見
db_utils/connection.py 的歷史教訓一）。同時進行的幾次讀取，只有「比目前這份更晚
開始讀」的結果會寫進去：先開始讀、卻因為連線比較慢而比較晚讀完的那份是比較舊的
資料，不能蓋掉已經寫進去的新資料。

讀取失敗時沿用上一份：門檻很少改，舊資料比沒有資料好。
"""

from __future__ import annotations

import threading
import time

from configs import config
from db_utils.connection import get_ready_conn

_cache_lock = threading.Lock()
_cached_at: float | None = None
_cached_policies: dict[tuple[str, str], dict] = {}

# 行程啟動後的第一次讀取做完了沒（不管成功或失敗）。App 打開時常常就是把休眠的
# 後端叫醒的那個請求，版本檢查會比第一次讀取還早到；不等它的話，每次冷啟動的
# 第一個使用者都會被當成「沒有門檻」放行。只等第一次，而且有上限（比資料庫的
# 連線逾時長一點），資料庫連不上時不會把每個請求都卡住。
_first_attempt_done = threading.Event()
_FIRST_ATTEMPT_WAIT_SECONDS = 12


def _load_all() -> dict[tuple[str, str], dict]:
    conn, cur = get_ready_conn()
    try:
        cur.execute(
            "SELECT os, os_version, latest_major, latest_minor, min_major, min_minor FROM app_versions"
        )
        rows = cur.fetchall()
    finally:
        conn.close()
    return {
        (os_name, os_version): {
            "latest_major": latest_major,
            "latest_minor": latest_minor,
            "min_major": min_major,
            "min_minor": min_minor,
        }
        for os_name, os_version, latest_major, latest_minor, min_major, min_minor in rows
    }


def refresh() -> bool:
    """從資料庫讀一次整張表放進記憶體，回傳有沒有讀到。只給本來就會連資料庫的
    地方呼叫，不能讓不用登入的請求走到這裡（理由見檔案開頭）。"""
    global _cached_at, _cached_policies
    started = time.monotonic()
    try:
        policies = _load_all()
    except Exception as exc:  # noqa: BLE001
        print(f"[app_versions] 讀取門檻失敗，沿用上一份：{exc}", flush=True)
        return False
    else:
        with _cache_lock:
            if _cached_at is None or started >= _cached_at:
                _cached_policies = policies
                _cached_at = started
        return True
    finally:
        _first_attempt_done.set()


def refresh_if_stale() -> None:
    """記憶體裡的這份超過 APP_VERSIONS_CACHE_SECONDS 秒才重讀。管理員使用管理
    介面時呼叫：剛在 Neon 改完門檻的人，打開一次管理介面就能讓它生效。"""
    with _cache_lock:
        fresh = _cached_at is not None and time.monotonic() - _cached_at < config.APP_VERSIONS_CACHE_SECONDS
    if not fresh:
        refresh()


def get_policies() -> dict[tuple[str, str], dict]:
    """回傳整張門檻表，key 是 (os, os_version)（os_version 是同一個 os 底下
    各自獨立發版的分流，例如 '11+'、'10.15'）。表裡沒有的組合代表不是任何
    一個正式版會送的值，怎麼處理由呼叫端決定。只讀記憶體；從來沒讀成功過時
    往外丟。"""
    _first_attempt_done.wait(_FIRST_ATTEMPT_WAIT_SECONDS)
    with _cache_lock:
        if _cached_at is None:
            raise RuntimeError("強制更新門檻還沒有讀成功過")
        return _cached_policies
