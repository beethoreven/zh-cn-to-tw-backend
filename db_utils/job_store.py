"""
job / review 狀態的持久化層（Neon）。

為什麼需要：job 狀態原本只存在 process 記憶體裡，Render 只要重啟
（部署、平台搬機器、閒置休眠）進行中的工作就整份消失，前端只會看到
「找不到這個處理進度」，而那個 job 已經花掉的 LLM token 全部作廢，
必須從頭重跑重付一次。

設計重點（三個都是刻意的，不要改掉）：

1. **記憶體是讀取路徑，Neon 是復原路徑。** 前端每 5 秒輪詢一次進度，
   每次輪詢都查 DB 會讓整個介面卡死。所以正常情況一律從記憶體讀，
   只有記憶體裡沒有（代表這個 process 是重啟後的新 process）才回頭查
   Neon。（當初的量化理由是「Neon 單次連線+查詢實測 1.2-1.6 秒」，那
   個數字在 2026-08-25 之後不成立——見 db_utils/connection.py 教訓四。
   這個設計仍然保留，因為它真正的價值是「process 重啟後救得回來」，
   不只是省延遲；但不要再引用那個過期數字。）

2. **寫入要節流。** append_log 一個批次會被呼叫好幾次，每次都寫 Neon
   會把批次處理拖慢好幾倍。狀態轉換（完成/失敗/中斷）一定要立刻寫；每批的部分
   成果也是每批都寫，只有平均寫入速度會超過 _MAX_WRITE_BYTES_PER_SECOND 時才隔
   一段時間再寫。純 log 更新最多每 _LOG_WRITE_MIN_INTERVAL 秒寫一次：部分成果
   寫入時本來就帶著 log，間隔太短的話，每批做完前後會連續寫兩次一樣的東西。
   兩者的間隔分開算：一批做完會先記 log 再存成果，log 剛寫過就略過成果的話，
   存下來的永遠少最後一批。
   為什麼要限制速度：每次都是整包重寫，批數又跟字數成正比，總流量是字數的平方，
   而連到 Neon 的流量會算進 Render 每月的對外流量。一批大約十秒，所以四五萬字
   以內仍然是每批都寫；十六萬字大約每兩三批寫一次，中斷時最多少救回最近那幾批。
   每次寫的都是完整的狀態，跳過幾次不會讓資料不一致。

3. **沒人在跑的未完成工作要標成 interrupted，用心跳判斷誰沒人在跑。**
   光是把狀態存下來還不夠：process 死掉後那筆資料會停在 status=running，
   但實際上沒有任何執行緒在跑它，前端會永遠看到「執行中」而不會跳出重試
   對話窗，變成無聲卡死——比原本的「找不到 job」更糟。

   原本的做法是「啟動時把 pending/running 全部標成 interrupted」，前提是
   同一時間只有一個實例。部署時新舊實例只要重疊一段時間，新實例就會把
   舊實例還在跑的工作標成 interrupted；舊實例下一次寫入又把狀態蓋回
   running，接著舊實例被關掉，那筆就永遠停在 running。

   現在改成心跳：每個 process 對自己記憶體裡還在跑的工作，每
   HEARTBEAT_INTERVAL 秒更新一次 updated_at（touch_active）；從資料庫讀
   一筆工作時（load，代表它不在這個 process 的記憶體裡），發現它是
   pending/running、卻超過 STALE_AFTER 秒沒有心跳，就在那一刻標成
   interrupted。還活著的舊實例會持續心跳，不會被誤標。代價是 process 重啟
   後，前端要等最多約 STALE_AFTER 秒才看到「已中斷」（原本是立刻）。

   刻意不在啟動後定期掃整張表：沒有人在問的工作不需要急著標，而掃描會讓
   資料庫在每次啟動後多醒十幾分鐘。這個服務閒置就休眠、任何請求都能把它
   叫醒，等於不用登入就能一直用掉資料庫的每月額度。同樣的理由，沒有工作
   在跑時不寫心跳。

4. **記憶體裡的已完成工作有總量上限。** 平常全部留著（使用者可能隔幾天才
   回來下載，資料庫只留 RETENTION_HOURS），總量超過 _MEMORY_KEEP_BYTES 才從
   最久沒用到的開始移出（trim_memory），之後要用再從資料庫讀回來。最後一次
   沒寫成功的不移：記憶體裡那份是唯一的一份。
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone

from db_utils.connection import get_ready_conn, sql
from request_limits import traffic

# 完成/中斷的工作保留多久。使用者可能重整頁面之後才回來下載成果，
# 所以不能一做完就刪；但也沒必要永久保留（Neon 免費方案容量有限，
# 一份劇本的文字有幾百 KB）。
RETENTION_HOURS = 24

# 見模組說明第 2 點：部分成果與 log 至少隔「上一次的大小 ÷ 這個速率」秒才寫一次。
_LOG_WRITE_MIN_INTERVAL = 60.0
_MAX_WRITE_BYTES_PER_SECOND = 20_000
# 算出來比這個短就不用等：批次之間本來就至少隔 3 秒，六萬 bytes 以內每批都寫
_MIN_WAIT_SECONDS = 3.0

# 見模組說明第 4 點。10 分鐘內用過的一律不移，避免移掉正在操作的那一份。
_MEMORY_KEEP_BYTES = 80_000_000
_MEMORY_KEEP_SECONDS = 600

# 每個人 24 小時內（RETENTION_HOURS，就是這張表保留的範圍）能新增的工作、佔用的
# 空間、同時在跑的份數，以及所有人加起來的空間。Neon 免費方案每個專案的空間有限，
# 寫滿之後連登入都會失敗，所以要在寫滿之前先擋下新工作。一個檔案從頭到尾大約
# 五到八筆、一兩 MB；一套劇本常常拆成七八個檔案，所以份數要留得比空間寬。
_USER_MAX_JOBS = 500
_USER_MAX_RUNNING = 5
_USER_MAX_BYTES = 100_000_000
_TOTAL_MAX_BYTES = 400_000_000

# 心跳間隔與「多久沒心跳就當成沒人在跑」，見模組說明第 3 點。STALE_AFTER
# 要明顯大於 HEARTBEAT_INTERVAL，一兩次心跳寫入失敗（Neon 冷啟動逾時）
# 才不會被誤判。
HEARTBEAT_INTERVAL = 20.0
STALE_AFTER = 90.0

# 終止狀態：進到這裡之後不能再被改成別的狀態（finalize 把 interrupted
# 收成 done 是唯一的例外，見各 manager 的 finalize_with_partial）。背景
# 執行緒晚到的 set_status/set_result/set_error 不能把已經結束的工作蓋掉。
TERMINAL_STATUSES = frozenset({"done", "failed", "interrupted"})

# 各 manager 登記「記憶體裡還沒結束的工作 id」的函式，心跳與「哪些是自己
# 的工作」都靠這份清單。用登記的方式是因為 manager 都 import 這個模組，
# 反過來 import 會循環。
_active_sources = []


def register_active_source(fn) -> None:
    _active_sources.append(fn)


def local_active_ids() -> list[str]:
    ids: list[str] = []
    for fn in _active_sources:
        ids.extend(fn())
    return ids

_throttle_lock = threading.Lock()
_last_write: dict[str, float] = {}
# 同上，但只算帶著部分成果或狀態的，不算純 log
_last_progress_write: dict[str, float] = {}
# 最後一次寫成功的大小（bytes）；最後一次沒寫成功的工作不在裡面
_saved_bytes: dict[str, int] = {}
_last_used: dict[str, float] = {}

# 各 manager 登記的 (列出已結束的工作 id, 把一份工作移出記憶體)，見 trim_memory
_finished_sources = []


def register_finished_source(list_finished, drop) -> None:
    _finished_sources.append((list_finished, drop))


def mark_used(job_id: str) -> None:
    """記下這份工作剛被用到，見 trim_memory。"""
    with _throttle_lock:
        _last_used[job_id] = time.time()


def recently_used(job_id: str) -> bool:
    with _throttle_lock:
        return time.time() - _last_used.get(job_id, 0.0) < _MEMORY_KEEP_SECONDS


def trim_memory() -> int:
    """已結束的工作在記憶體裡的總量超過上限時，從最久沒用到的開始移出，回傳移掉
    幾份。只移最後一次寫入成功的（之後讀得回來）。"""
    finished = {job_id: drop for list_finished, drop in _finished_sources for job_id in list_finished()}
    with _throttle_lock:
        candidates = sorted((_last_used.get(j, 0.0), j) for j in finished if j in _saved_bytes)
        total = sum(_saved_bytes[j] for _, j in candidates)
        victims = []
        now = time.time()
        for used, job_id in candidates:
            if total <= _MEMORY_KEEP_BYTES or now - used < _MEMORY_KEEP_SECONDS:
                break
            victims.append(job_id)
            total -= _saved_bytes[job_id]
    dropped = 0
    for job_id in victims:
        if finished[job_id](job_id):
            dropped += 1
            with _throttle_lock:
                for table in (_saved_bytes, _last_used, _last_write, _last_progress_write):
                    table.pop(job_id, None)
    return dropped


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def save(job_id: str, kind: str, status: str, user_email: str | None, payload: dict,
         *, force: bool = True, partial: bool = False) -> None:
    """把整份狀態寫進 Neon。force=False 代表這次只是 log 更新，可以被節流掉；
    partial=True 是每批的部分成果，平均寫入速度太快時才會被節流（見模組說明第 2 點）。"""
    now = time.time()
    with _throttle_lock:
        if not force or partial:
            wait = _saved_bytes.get(job_id, 0) / _MAX_WRITE_BYTES_PER_SECOND
            if not force:
                wait, previous = max(wait, _LOG_WRITE_MIN_INTERVAL), _last_write
            else:
                wait, previous = wait if wait > _MIN_WAIT_SECONDS else 0.0, _last_progress_write
            if now - previous.get(job_id, 0.0) < wait or traffic.over_limit(user_email):
                return
        _last_write[job_id] = now
        if force:
            _last_progress_write[job_id] = now
        _last_used[job_id] = now
        _saved_bytes.pop(job_id, None)  # 寫成功才放回去

    # ensure_ascii=False：預設會把每個中文字寫成 \uXXXX（6 bytes），比 UTF-8
    # 的 3 bytes 大一倍。整包狀態每批都要送一次 Neon，而 Render 會把連到 Neon
    # 的流量算進 outbound bandwidth（2026-10 實測這裡佔了八成以上）。存進
    # JSONB 之後內容完全一樣，只差傳輸大小。
    try:
        body = json.dumps(payload, ensure_ascii=False)
        size = len(body.encode("utf-8"))
        traffic.add(user_email, size)
        conn, cur = get_ready_conn()
        try:
            cur.execute(
                sql(
                    "INSERT INTO jobs (id, kind, user_email, status, payload, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (id) DO UPDATE SET "
                    "status = EXCLUDED.status, payload = EXCLUDED.payload, "
                    "updated_at = EXCLUDED.updated_at"
                ),
                (job_id, kind, user_email, status, body, _now_iso(), _now_iso()),
            )
            conn.commit()
        finally:
            conn.close()
        with _throttle_lock:
            _saved_bytes[job_id] = size
    except Exception:  # noqa: BLE001
        # 持久化失敗絕對不能讓正在跑的工作掛掉——這一層是「額外的保險」，
        # 不是主要流程。最壞情況只是這次重啟後救不回來，跟沒有這層一樣，
        # 不該因此讓使用者眼前正在跑的批次直接失敗。
        pass


def load(job_id: str) -> dict | None:
    """從 Neon 撈回狀態。只有記憶體裡找不到時才會走到這裡，所以讀到還沒結束、
    心跳又已經停了的工作，代表沒有人在跑它，當場標成 interrupted（見模組說明
    第 3 點）。"""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=STALE_AFTER)).isoformat()
    try:
        conn, cur = get_ready_conn()
        try:
            cur.execute(
                sql(
                    "UPDATE jobs SET status = 'interrupted', updated_at = ? "
                    "WHERE id = ? AND status IN ('pending', 'running') AND updated_at < ?"
                ),
                (_now_iso(), job_id, cutoff),
            )
            cur.execute(sql("SELECT payload, status FROM jobs WHERE id = ?"), (job_id,))
            row = cur.fetchone()
            conn.commit()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return None

    if row is None:
        return None
    payload, status = row
    if isinstance(payload, str):
        payload = json.loads(payload)
    # DB 的 status 才是權威（上面可能剛把它改標成 interrupted），
    # payload 裡那份是寫入當下的舊值
    payload["status"] = status
    return payload


def touch_active(job_ids: list[str]) -> None:
    """心跳：把這個 process 還在跑的工作的 updated_at 更新成現在。只更新
    還是 pending/running 的，已經被標成別的狀態就不去動它。"""
    if not job_ids:
        return
    try:
        conn, cur = get_ready_conn()
        try:
            cur.execute(
                sql(
                    "UPDATE jobs SET updated_at = ? "
                    "WHERE id = ANY(?::text[]) AND status IN ('pending', 'running')"
                ),
                (_now_iso(), list(job_ids)),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        # 心跳失敗一兩次沒關係，STALE_AFTER 留了好幾次心跳的餘裕
        pass


def new_work_problem(user_email: str, *, background: bool) -> str | None:
    """這個人現在能不能再新增一份工作。可以回傳 None，不行回傳要顯示給使用者的
    說明。background：這份工作會不會在背景繼續跑（要算進同時在跑的份數）。

    直接數資料庫裡的紀錄，不在記憶體另外計數：重啟不會歸零，每一筆又剛好在
    RETENTION_HOURS 之後被清掉。pg_column_size 讀的是存在表裡的大小，不會把整份
    內容讀出來。查不到就放行：這一層只是防止空間被用完，資料庫真的有問題的話，
    後面建立工作時自然會失敗。"""
    alive = (datetime.now(timezone.utc) - timedelta(seconds=STALE_AFTER)).isoformat()
    try:
        conn, cur = get_ready_conn()
        try:
            cur.execute(
                sql(
                    "SELECT COUNT(*) FILTER (WHERE mine), "
                    "COUNT(*) FILTER (WHERE mine AND status IN ('pending', 'running') AND updated_at >= ?), "
                    "COALESCE(SUM(bytes) FILTER (WHERE mine), 0), COALESCE(SUM(bytes), 0) "
                    "FROM (SELECT status, updated_at, pg_column_size(payload) AS bytes, "
                    "LOWER(user_email) = LOWER(?) AS mine FROM jobs) AS j"
                ),
                (alive, user_email),
            )
            count, running, mine, total = cur.fetchone()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        print(f"[jobs] 查不到目前的用量，這次放行：{exc}", flush=True)
        return None
    if background and running >= _USER_MAX_RUNNING:
        return f"你已經有 {running} 份工作在跑，請等其中一份做完再開始新的"
    if count >= _USER_MAX_JOBS or mine >= _USER_MAX_BYTES:
        return (
            f"{RETENTION_HOURS} 小時內處理的內容已達上限"
            f"（{_USER_MAX_JOBS} 份或 {_USER_MAX_BYTES // 1_000_000} MB），請晚一點再試"
        )
    if total >= _TOTAL_MAX_BYTES:
        return "伺服器的暫存空間快滿了，暫時不能開始新的工作，請晚一點再試，或通知管理員"
    return None


def delete_expired() -> int:
    """刪掉超過保留期的紀錄。"""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=RETENTION_HOURS)).isoformat()
    try:
        conn, cur = get_ready_conn()
        try:
            cur.execute(sql("DELETE FROM jobs WHERE updated_at < ?"), (cutoff,))
            count = cur.rowcount
            conn.commit()
            return count
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return 0
