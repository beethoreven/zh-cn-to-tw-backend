"""Stage 2 分析報告的狀態管理，架構比照 review/review_manager.py：記憶體是
讀取路徑，Neon（jobs 表，kind="pattern_analysis"）是重啟後的復原路徑。

刻意做成獨立的一筆紀錄、有自己的 status，而不是掛在套用結果那個 job
上的一個欄位：這樣伺服器重啟後，db_utils/job_store.load 讀到沒人在跑的分析
會標成 interrupted，前端就知道要提示使用者重新分析，不會永遠停在「分析中」。只存在記憶體裡的工作狀態，重啟之後就沒有任何
執行緒會再推進它，資料庫裡卻還寫著 running。

寫入只會發生在同一個 process 的背景執行緒裡（建立後馬上開始跑），沒有
「做完之後隔很久才寫」的情況，所以不需要 review_manager 那種 _rehydrate。
那個是給「工作做完、使用者看了很久才按套用」這種寫入用的：中間如果重啟
過，記憶體是空的，只查記憶體的寫入會找不到紀錄、默默什麼都不寫。
"""

from __future__ import annotations

import threading
import time
import uuid

from db_utils import job_store

_lock = threading.Lock()
_analyses: dict[str, dict] = {}

_KIND = "pattern_analysis"


def _active_ids() -> list[str]:
    with _lock:
        return [k for k, v in _analyses.items() if v["status"] not in job_store.TERMINAL_STATUSES]


job_store.register_active_source(_active_ids)


def _finished_ids() -> list[str]:
    with _lock:
        return [k for k, v in _analyses.items() if v["status"] in job_store.TERMINAL_STATUSES]


def _drop(key: str) -> bool:
    # 在鎖裡再確認一次沒人剛用過：get_analysis 也是在同一把鎖裡記下使用時間，
    # 所以正在操作的那一份不會在讀到之後、寫回去之前被移走
    with _lock:
        record = _analyses.get(key)
        if record is None or record["status"] not in job_store.TERMINAL_STATUSES or job_store.recently_used(key):
            return False
        del _analyses[key]
        return True


job_store.register_finished_source(_finished_ids, _drop)


def _persist(analysis_id: str, *, force: bool = True, partial: bool = False) -> None:
    with _lock:
        record = _analyses.get(analysis_id)
        snapshot = dict(record) if record else None
    if snapshot is None:
        return
    job_store.save(
        analysis_id, _KIND, snapshot["status"], snapshot.get("user_email"), snapshot, force=force, partial=partial
    )


def create_analysis(source_job_id: str, user_email: str | None, model: str) -> str:
    analysis_id = uuid.uuid4().hex[:12]
    with _lock:
        _analyses[analysis_id] = {
            "id": analysis_id,
            "source_job_id": source_job_id,
            "model": model,
            "status": "pending",  # pending | running | done | failed（重啟後 interrupted）
            "logs": [],
            # [{no, para_no, source, target, excerpt, issue, suggestion}]
            "items": [],
            "error": None,
            "created_at": time.time(),
            "user_email": user_email,
        }
    _persist(analysis_id)
    return analysis_id


def get_analysis(analysis_id: str) -> dict | None:
    with _lock:
        record = _analyses.get(analysis_id)
        if record is not None:
            job_store.mark_used(analysis_id)
            return dict(record)
    return job_store.load(analysis_id)


def append_log(analysis_id: str, message: str, level: str = "info") -> None:
    with _lock:
        record = _analyses.get(analysis_id)
        if record is None:
            return
        record["logs"].append({"time": time.time(), "level": level, "message": message})
    _persist(analysis_id, force=False)


def set_status(analysis_id: str, status: str) -> None:
    with _lock:
        record = _analyses.get(analysis_id)
        if record is None:
            return
        if record["status"] in job_store.TERMINAL_STATUSES:
            return  # 已經結束的不能再被改（見 job_store.TERMINAL_STATUSES）
        record["status"] = status
    _persist(analysis_id)


def set_partial_items(analysis_id: str, items: list[dict]) -> None:
    """每批做完就存一次，伺服器中途重啟時已經付費算出來的提醒還在。"""
    with _lock:
        record = _analyses.get(analysis_id)
        if record is None:
            return
        record["items"] = list(items)
    _persist(analysis_id, partial=True)


def set_result(analysis_id: str, items: list[dict]) -> None:
    with _lock:
        record = _analyses.get(analysis_id)
        if record is None:
            return
        if record["status"] in job_store.TERMINAL_STATUSES:
            return  # 已經結束的不能再被改（見 job_store.TERMINAL_STATUSES）
        record["items"] = list(items)
        record["status"] = "done"
    _persist(analysis_id)


def set_error(analysis_id: str, error: str) -> None:
    with _lock:
        record = _analyses.get(analysis_id)
        if record is None:
            return
        if record["status"] in job_store.TERMINAL_STATUSES:
            return  # 已經結束的不能再被改（見 job_store.TERMINAL_STATUSES）
        record["error"] = error
        record["status"] = "failed"
    _persist(analysis_id)
