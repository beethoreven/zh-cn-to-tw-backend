"""
job 狀態管理：記憶體是主要讀取路徑，Neon 是重啟後的復原路徑。

前端每 5 秒輪詢一次進度，所以正常情況一律讀記憶體；只有記憶體裡沒有
（代表這是重啟後的新 process）才回頭查資料庫。寫入則是每次狀態轉換、
每批部分成果都同步寫進 Neon，純 log 更新會被節流。完整設計說明見
db_utils/job_store.py。

（這個設計當初的量化理由是「Neon 單次查詢要 1.2-1.6 秒」，那個數字在
2026-08-25 之後不成立了——見 db_utils/connection.py 教訓四。設計本身
保留，因為它真正的價值是重啟後的可復原性。）
"""

from __future__ import annotations

import threading
import time
import uuid

from db_utils import job_store

_lock = threading.Lock()
_jobs = {}

_KIND = "job"


def _active_ids() -> list[str]:
    with _lock:
        return [k for k, v in _jobs.items() if v["status"] not in job_store.TERMINAL_STATUSES]


job_store.register_active_source(_active_ids)


def _finished_ids() -> list[str]:
    with _lock:
        return [k for k, v in _jobs.items() if v["status"] in job_store.TERMINAL_STATUSES]


def _drop(key: str) -> bool:
    # 在鎖裡再確認一次沒人剛用過：get_job 也是在同一把鎖裡記下使用時間，
    # 所以正在操作的那一份不會在讀到之後、寫回去之前被移走
    with _lock:
        record = _jobs.get(key)
        if record is None or record["status"] not in job_store.TERMINAL_STATUSES or job_store.recently_used(key):
            return False
        del _jobs[key]
        return True


job_store.register_finished_source(_finished_ids, _drop)


def _persist(job_id: str, *, force: bool = True, partial: bool = False) -> None:
    with _lock:
        job = _jobs.get(job_id)
        snapshot = dict(job) if job else None
    if snapshot is None:
        return
    job_store.save(
        job_id, _KIND, snapshot["status"], snapshot.get("user_email"), snapshot, force=force, partial=partial
    )


def create_job(original_filename: str | None = None, user_email: str | None = None) -> str:
    job_id = uuid.uuid4().hex[:12]
    with _lock:
        _jobs[job_id] = {
            "id": job_id,
            "status": "pending",  # pending | running | done | failed
            "logs": [],
            "result_text": None,
            "error": None,
            "original_filename": original_filename,
            "created_at": time.time(),
            "user_email": user_email,
            # 每批處理完就更新，讓工作中途被打斷時還撈得回已經花錢算出來
            # 的部分成果（見 set_partial_result）
            "partial_text": None,
        }
    _persist(job_id)
    return job_id


def get_job(job_id: str) -> dict | None:
    with _lock:
        job = _jobs.get(job_id)
        if job is not None:
            job_store.mark_used(job_id)
            return dict(job)
    # 記憶體裡沒有：這個 process 可能是重啟後才起來的，或這份太久沒用、已經移出
    # 記憶體，回頭查資料庫。沒人在跑的未完成工作會在讀取時標成 interrupted，
    # 前端才知道要跳重試對話窗，而不是永遠停在「執行中」。
    return job_store.load(job_id)


def append_log(job_id: str, message: str, level: str = "info"):
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        job["logs"].append(
            {"time": time.time(), "level": level, "message": message}
        )
    # 純 log 更新頻率很高（一個批次好幾次），交給 job_store 節流，
    # 不要每次都真的寫一次 Neon
    _persist(job_id, force=False)


def set_status(job_id: str, status: str):
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        if job["status"] in job_store.TERMINAL_STATUSES:
            return  # 已經結束的不能再被改（見 job_store.TERMINAL_STATUSES）
        job["status"] = status
    _persist(job_id)


def set_partial_result(job_id: str, text: str):
    """每個批次處理完就呼叫一次。這是「工作被中斷時還能救回多少」的
    關鍵——不存的話，重啟後只知道這個 job 死了，但前面幾個批次已經
    付費算出來的結果全部拿不回來。"""
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        job["partial_text"] = text
    _persist(job_id, partial=True)


def set_result(job_id: str, text: str):
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        if job["status"] in job_store.TERMINAL_STATUSES:
            return  # 已經結束的不能再被改（見 job_store.TERMINAL_STATUSES）
        job["result_text"] = text
        job["status"] = "done"
    _persist(job_id)


def set_fields(job_id: str, **fields):
    """給 Stage 2「套用範本修改」用：在套用結果的 job 上多存報告、分析
    報告要用的命中清單等欄位。payload 是整份 JSON 存進 Neon，多出來的
    欄位會跟著持久化，不需要改資料表。

    這裡只改記憶體，不寫資料庫：每次寫都是整包，而呼叫端接著一定會 set_result
    （或失敗時 set_error），那一次會連同這些欄位一起寫進去。"""
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        job.update(fields)


def set_error(job_id: str, error: str):
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        if job["status"] in job_store.TERMINAL_STATUSES:
            return  # 已經結束的不能再被改（見 job_store.TERMINAL_STATUSES）
        job["error"] = error
        job["status"] = "failed"
    _persist(job_id)


def finalize_with_partial(job_id: str) -> bool:
    """使用者在中斷對話窗選「結束此階段工作」時呼叫：把目前已經完成的
    部分成果當成最終結果收尾，讓他至少能把做到一半的東西下載出來。
    回傳是否真的有東西可以收。

    只接受 interrupted：還在跑的工作被收尾的話，背景執行緒之後的
    set_result/set_error 會把使用者已經下載的結果蓋掉（現在有
    TERMINAL_STATUSES 守門，晚到的寫入會被丟掉，但那等於把一個還在跑、
    已經付費的工作硬生生截斷）。同一個工作收尾過再按一次照樣回 True。"""
    job = get_job(job_id)
    if job is None:
        return False
    if job["status"] == "done" and job.get("finalized_from_partial"):
        return True
    if job["status"] != "interrupted":
        return False
    partial = job.get("partial_text") or job.get("result_text")
    if not partial:
        return False

    with _lock:
        current = _jobs.get(job_id)
        if current is None:
            # 重啟後記憶體是空的，把從資料庫撈回來的狀態放回記憶體，
            # 後續輪詢/下載才走得下去
            _jobs[job_id] = current = job
        elif current["status"] != "interrupted":
            return current["status"] == "done" and bool(current.get("finalized_from_partial"))
        current["result_text"] = partial
        current["status"] = "done"
        current["finalized_from_partial"] = True
        current["logs"].append({
            "time": time.time(),
            "level": "warning",
            "message": "工作中途被伺服器重啟打斷，已改用中斷前完成的部分成果收尾",
        })
    _persist(job_id)
    return True
