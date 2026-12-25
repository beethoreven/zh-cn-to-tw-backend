"""
Stage 2 校對 job 的狀態管理，架構上比照 jobs/job_manager.py：記憶體是
主要讀取路徑，Neon 是重啟後的復原路徑（見 db_utils/job_store.py）。

除了 log/status 之外，這裡多存了 source_text 跟 chunk_offsets——
套用使用者勾選的修改時，需要知道每筆建議是從原文的哪一段切出來的，
才能只在那個範圍內做局部替換，避免同樣的詞在別處被誤改。
"""

from __future__ import annotations

import threading
import time
import uuid

from db_utils import job_store

_lock = threading.Lock()
_reviews = {}

_KIND = "review"


def _active_ids() -> list[str]:
    with _lock:
        return [k for k, v in _reviews.items() if v["status"] not in job_store.TERMINAL_STATUSES]


job_store.register_active_source(_active_ids)


def _finished_ids() -> list[str]:
    with _lock:
        return [k for k, v in _reviews.items() if v["status"] in job_store.TERMINAL_STATUSES]


def _drop(key: str) -> bool:
    # 在鎖裡再確認一次沒人剛用過：get_review 也是在同一把鎖裡記下使用時間，
    # 所以正在操作的那一份不會在讀到之後、寫回去之前被移走
    with _lock:
        record = _reviews.get(key)
        if record is None or record["status"] not in job_store.TERMINAL_STATUSES or job_store.recently_used(key):
            return False
        del _reviews[key]
        return True


job_store.register_finished_source(_finished_ids, _drop)


def _persist(review_id: str, *, force: bool = True, partial: bool = False) -> None:
    with _lock:
        review = _reviews.get(review_id)
        snapshot = dict(review) if review else None
    if snapshot is None:
        return
    job_store.save(
        review_id, _KIND, snapshot["status"], snapshot.get("user_email"), snapshot, force=force, partial=partial
    )


def create_review(
    source_job_id: str,
    source_text: str,
    exclude_fingerprints: list | None = None,
    user_email: str | None = None,
    file_name: str | None = None,
) -> str:
    """exclude_fingerprints：從上一輪（或更早幾輪）繼承下來、使用者已經
    明確不想套用的建議指紋（[original, suggested] 這種形式），這一輪
    校對時要濾掉，避免同樣被使用者否決過的建議一直重複出現。

    file_name：下載時要用的檔名（不含副檔名）。這裡刻意存一份自己的，
    不要下載時才回頭查上游那個 Stage 1 job——jobs 表有 24 小時保留期
    （job_store.RETENTION_HOURS），而上游 job 的 updated_at 一定比這個
    review 早，所以它會先被清掉。實測撞過：一個 Stage 2 任務放了兩三天
    才下載，review 自己還在、下載得出來，但上游 job 已經過期消失，檔名
    退回用 review_id（uuid 前 12 碼）當名字，變成一串英數字亂碼。"""
    review_id = uuid.uuid4().hex[:12]
    with _lock:
        _reviews[review_id] = {
            "id": review_id,
            "source_job_id": source_job_id,
            "source_text": source_text,
            "file_name": file_name,
            "status": "pending",  # pending | running | done | failed
            "logs": [],
            "findings": [],  # [{id, batch, original, suggested, context, reason}]
            "chunk_offsets": [],  # [(start, end), ...] 依 batch 順序
            "applied_text": None,  # 套用勾選建議後的文字，還沒套用過就是 None
            "exclude_fingerprints": exclude_fingerprints or [],
            "own_rejected_fingerprints": [],  # 這一輪套用時，使用者沒勾選的建議
            "error": None,
            "created_at": time.time(),
            "user_email": user_email,
        }
    _persist(review_id)
    return review_id


def get_review(review_id: str) -> dict | None:
    with _lock:
        review = _reviews.get(review_id)
        if review is not None:
            job_store.mark_used(review_id)
            return dict(review)
    # 記憶體裡沒有：可能是重啟後的新 process，或太久沒用、已經移出記憶體，回頭
    # 查資料庫（沒人在跑的未完成工作會在讀取時標成 interrupted，前端才知道要
    # 跳重試對話窗）
    return job_store.load(review_id)


def _rehydrate(review_id: str) -> None:
    """記憶體裡沒有這個 review 時（process 重啟過，或太久沒用已經移出記憶體），
    從 DB 撈回來放進記憶體。

    給「校對做完之後才發生的寫入」用（套用勾選、記錄被拒絕的建議）。
    這類寫入跟校對本身可能隔很久——使用者要先把幾百筆建議看完、勾完——
    中間 process 只要重啟過一次，_reviews 就是空的。get_review() 會回頭
    查 DB 所以讀得到，但原本的寫入函式只看記憶體、找不到就直接 return，
    於是 /apply 照樣回 200、前端照樣跳「已套用 N 筆修改」，applied_text
    卻從頭到尾沒存進任何地方，下載拿到的是完全沒改過的原文。實測撞過：
    勾了一百多筆、套用成功，下載的檔案一個字都沒改。

    DB 查詢刻意放在 _lock 外面，不要握著鎖等網路。"""
    with _lock:
        if review_id in _reviews:
            job_store.mark_used(review_id)
            return
    loaded = job_store.load(review_id)
    if loaded is None:
        return
    with _lock:
        _reviews.setdefault(review_id, loaded)
        job_store.mark_used(review_id)


def append_log(review_id: str, message: str, level: str = "info"):
    with _lock:
        review = _reviews.get(review_id)
        if review is None:
            return
        review["logs"].append({"time": time.time(), "level": level, "message": message})
    _persist(review_id, force=False)


def set_status(review_id: str, status: str):
    with _lock:
        review = _reviews.get(review_id)
        if review is None:
            return
        if review["status"] in job_store.TERMINAL_STATUSES:
            return  # 已經結束的不能再被改（見 job_store.TERMINAL_STATUSES）
        review["status"] = status
    _persist(review_id)


def set_partial_findings(
    review_id: str, findings: list[dict], preprocessed: tuple[str, list[tuple[int, int]]] | None = None
):
    """每批校對完就呼叫。中斷時使用者才救得回已經花錢算出來的建議
    （比照 job_manager.set_partial_result）。

    preprocessed：有開前置處理時，連同「整理到這一批為止的文字與 chunk_offsets」
    一起存（見 set_preprocessed_source）。一定要跟建議在同一次寫入：建議引用的是
    整理後的文字，分成兩次寫，中斷剛好落在中間時兩邊會對不上，套用就全部落空。"""
    with _lock:
        review = _reviews.get(review_id)
        if review is None:
            return
        review["partial_findings"] = findings
        if preprocessed is not None:
            review["source_text"], review["chunk_offsets"] = preprocessed
    _persist(review_id, partial=True)


def set_chunk_offsets(review_id: str, chunk_offsets: list[tuple[int, int]]):
    with _lock:
        review = _reviews.get(review_id)
        if review is None:
            return
        review["chunk_offsets"] = chunk_offsets
    _persist(review_id)


def set_preprocessed_source(review_id: str, text: str, chunk_offsets: list[tuple[int, int]]):
    """「進行前置處理」跑完後呼叫：整理過的文字才是這個 review 之後的基準。

    source_text 跟 chunk_offsets 一定要一起換，兩者是同一份文字的內容與
    索引，分開更新會讓 apply_selected 依錯誤的位置切片。findings 裡的
    original 引用的也是整理後的文字（見 review/prompts.py），所以換完之後
    套用勾選、下載、重新校對全部自然吃到整理後的版本。"""
    with _lock:
        review = _reviews.get(review_id)
        if review is None:
            return
        review["source_text"] = text
        review["chunk_offsets"] = chunk_offsets
    _persist(review_id)


def set_findings(review_id: str, findings: list[dict]):
    with _lock:
        review = _reviews.get(review_id)
        if review is None:
            return
        if review["status"] in job_store.TERMINAL_STATUSES:
            return  # 已經結束的不能再被改（見 job_store.TERMINAL_STATUSES）
        for idx, finding in enumerate(findings):
            finding["id"] = idx
        review["findings"] = findings
        review["status"] = "done"
    _persist(review_id)


def set_error(review_id: str, error: str):
    with _lock:
        review = _reviews.get(review_id)
        if review is None:
            return
        if review["status"] in job_store.TERMINAL_STATUSES:
            return  # 已經結束的不能再被改（見 job_store.TERMINAL_STATUSES）
        review["error"] = error
        review["status"] = "failed"
    _persist(review_id)


def set_applied_text(review_id: str, text: str):
    """漏掉 _persist() 曾經是一個真實資料損失：套用完之後、下一次「重新
    校對」之前，只要 process 重啟過一次（Render 免費方案閒置會自動休眠，
    喚醒就是全新 process，記憶體全空），applied_text 記憶體裡沒了，回頭
    查 DB 也查不到（從來沒寫進去過）。rerun_review() 的
    `review["applied_text"] or review["source_text"]` 這時候就會退回
    校對前的原文去重新校對，已經套用修好的問題會被重新校對重新抓出來
    一次，使用者看到的是「明明修過的東西又跑回來了」。"""
    _rehydrate(review_id)
    with _lock:
        review = _reviews.get(review_id)
        if review is None:
            return
        review["applied_text"] = text
    _persist(review_id)


def record_rejected_findings(review_id: str, selected_ids: set[int]) -> None:
    """套用時記錄下使用者沒勾選的建議，供之後重新校對時排除用。跟
    set_applied_text 同一個理由要 _persist：process 重啟後這份名單一樣
    會不見，重新校對就會把使用者已經明確拒絕過的建議再拿出來煩他一次。"""
    _rehydrate(review_id)
    with _lock:
        review = _reviews.get(review_id)
        if review is None:
            return
        rejected = [
            [f["original"], f["suggested"]]
            for f in review["findings"]
            if f["id"] not in selected_ids
        ]
        review["own_rejected_fingerprints"] = rejected
    _persist(review_id)


def get_combined_exclude_fingerprints(review_id: str) -> list:
    """回傳這個 review 累積到目前為止（含繼承自上一輪）全部被拒絕過的
    建議指紋，重新校對下一輪時要排除的就是這份清單。"""
    review = get_review(review_id)
    if review is None:
        return []
    return list(review["exclude_fingerprints"]) + list(review["own_rejected_fingerprints"])


def apply_selected(review_id: str, selected_ids: set[int]) -> str:
    """回傳套用勾選建議後的新文字，逐 batch 局部替換，找不到就跳過那筆。"""
    review = get_review(review_id)
    if review is None:
        raise ValueError("找不到這個 review")

    source_text = review["source_text"]
    chunk_offsets = review["chunk_offsets"]
    findings_by_batch: dict[int, list[dict]] = {}
    for finding in review["findings"]:
        if finding["id"] not in selected_ids:
            continue
        findings_by_batch.setdefault(finding["batch"], []).append(finding)

    pieces = []
    prev_end = 0
    for batch_no, (start, end) in enumerate(chunk_offsets, start=1):
        pieces.append(source_text[prev_end:start])  # 保留 batch 之間的分隔字元
        segment = source_text[start:end]
        for finding in findings_by_batch.get(batch_no, []):
            if finding["original"] in segment:
                segment = segment.replace(finding["original"], finding["suggested"], 1)
        pieces.append(segment)
        prev_end = end

    pieces.append(source_text[prev_end:])
    return "".join(pieces)


def finalize_with_partial(review_id: str) -> bool:
    """使用者在中斷對話窗選「結束此階段工作」時呼叫：把中斷前已經校對出來
    的建議當成最終結果收尾。回傳是否真的有東西可以收。

    只接受 interrupted，理由同 job_manager.finalize_with_partial。"""
    review = get_review(review_id)
    if review is None:
        return False
    if review["status"] == "done" and review.get("finalized_from_partial"):
        return True
    if review["status"] != "interrupted":
        return False
    partial = review.get("partial_findings") or review.get("findings") or []
    if not partial:
        return False

    for idx, finding in enumerate(partial):
        finding["id"] = idx

    with _lock:
        current = _reviews.get(review_id)
        if current is None:
            _reviews[review_id] = current = review
        elif current["status"] != "interrupted":
            return current["status"] == "done" and bool(current.get("finalized_from_partial"))
        current["findings"] = partial
        current["status"] = "done"
        current["finalized_from_partial"] = True
        current["logs"].append({
            "time": time.time(),
            "level": "warning",
            "message": "校對中途被伺服器重啟打斷，已改用中斷前完成的部分建議收尾",
        })
    _persist(review_id)
    return True
