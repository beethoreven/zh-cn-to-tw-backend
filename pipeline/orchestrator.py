"""
提交者：串接 OpenCC 簡轉繁 -> LLM 前置處理（Gemini 或 Claude）-> OpenCC 校正
-> 驗證 -> 組裝。OCR 不在這裡：一律在使用者本機做完（11+ 走
zh-cn-to-tw-ocr-service，10.15 走 App 內嵌的 Tesseract），backend 只收文字。

每一步都透過 job_manager 寫 log，前端可以輪詢看到即時進度。

簡轉繁的正確性由 OpenCC 這個決定性規則引擎保證，不依賴 LLM：LLM
潤飾完之後，會再跑一次 OpenCC 做校正，確保萬一 LLM 不小心弄髒了文字
也會被自動修正，不需要為此重打一次 API。retry 只用在 API 呼叫
本身失敗（網路、暫時性錯誤）的情況，因為那才是重試真正能解決的問題；
輸出被截斷（MAX_TOKENS / max_tokens）是同一個輸入必然會重現的問題，重試沒有意義，
直接視為這個批次失敗、保留 OpenCC 結果並提示使用者調小批次頁數。

每個批次都有兩層防護，保證單一批次不管在哪個環節出錯，都不會讓整份
文件的輸出報銷：
1. 潤飾/校正階段（LLM 呼叫、OpenCC 校正、驗證）本身包一層，出錯就
   退回「只做過決定性簡轉繁、沒有潤飾」的版本。
2. 最外層再包一層保底，就算連最初的簡轉繁都出了非預期狀況，也會退回
   OCR 原始文字，而不是讓整個 job 直接失敗、什麼都下載不到。
"""

from __future__ import annotations

import time

from configs import config
from convert_utils.opencc_convert import convert_to_traditional
from jobs import job_manager
from llm_utils.errors import OutputTruncatedError, QuotaExceededError, TransientAPIError
from llm_utils.prompts import resolve_refine_items
from validators.output_length import content_length, exceeds_max_output
from output_utils.punct_normalize import normalize_paragraphs as normalize_punct_paragraphs
from output_utils.text_normalize import normalize_paragraph_breaks
from pipeline import layout_join
from validators.simplified_check import find_residual_simplified


def _batches(pages: list[str], batch_size: int):
    for i in range(0, len(pages), batch_size):
        yield i, pages[i : i + batch_size]


def _resolve_batch_size(batch_pages_setting, total_pages: int) -> int:
    if batch_pages_setting == config.WHOLE_BOOK_SENTINEL:
        return max(total_pages, 1)
    return int(batch_pages_setting)


def _refine_and_correct(
    job_id: str,
    batch_no: int,
    traditional_text: str,
    model: str,
    max_retry: int,
    user_email,
    file_name: str | None,
    project: int | None,
    items: frozenset[int],
) -> tuple[str, bool]:
    """呼叫 LLM 潤飾並用 OpenCC 校正，回傳 (最終文字, 這個 model 的額度是否
    已用盡)；絕不拋出例外，任何失敗都退回 traditional_text（純 OpenCC
    結果）。額度用盡的旗標讓呼叫端可以決定要不要乾脆放棄剩下的批次，不用
    每批次都重新撞一次已經確定用盡的額度、白白浪費重試等待時間。"""
    # 這兩個 client 刻意在函式內 import，不放模組最上面，為了縮短 Render
    # 的冷啟動。
    #
    # 實測（本機）：import app 共 2131ms，其中 anthropic 佔 995ms、
    # google.genai 佔 429ms，兩者合計約 67%。而 Render 免費方案只有
    # 0.1 CPU，這段時間會被放大一個數量級。這兩個 SDK 只有真的要呼叫
    # LLM 時才需要，/api/health、登入、輪詢、版本檢查全都用不到——讓
    # 每一次冷啟動都替「可能根本不會發生的 LLM 呼叫」預先付這筆錢並
    # 不合理。延後到這裡，第一次潤飾時才付，而那時使用者本來就在等
    # 一個以十秒為單位的 LLM 呼叫，多這 1.4 秒察覺不到。
    from llm_utils import claude_client, gemini_client

    refine_fn = claude_client.refine_text if model.startswith("claude") else gemini_client.refine_text

    refined = None
    truncated = False
    quota_exceeded = False
    transient_error = False
    for attempt in range(1, max_retry + 1):
        try:
            job_manager.append_log(
                job_id, f"批次 {batch_no} 第 {attempt} 次呼叫 {model} 處理"
            )
            refined = refine_fn(
                traditional_text,
                model=model,
                user_email=user_email,
                file_name=file_name,
                project=project,
                items=items,
            )
            break
        except OutputTruncatedError as exc:
            # 同一份輸入重打一次還是會被截斷，重試沒有意義，直接跳出
            job_manager.append_log(job_id, f"批次 {batch_no} {exc}", level="warning")
            truncated = True
            break
        except QuotaExceededError as exc:
            # RPM（每分鐘請求數）是每分鐘重置的滾動視窗，跟每日額度 RPD
            # 是兩回事，等一下再試很可能就會恢復，不像日額度真的用盡
            # 那樣重試永遠沒用——用遞增的等待時間重試，最後一次還是
            # 失敗才真的放棄這個批次
            quota_exceeded = True
            if attempt < max_retry:
                wait_seconds = config.QUOTA_RETRY_BASE_DELAY_SECONDS * attempt
                job_manager.append_log(
                    job_id,
                    f"批次 {batch_no} {exc}，等待 {wait_seconds:.0f} 秒後重試（{attempt}/{max_retry}）",
                    level="warning",
                )
                time.sleep(wait_seconds)
            else:
                job_manager.append_log(job_id, f"批次 {batch_no} {exc}", level="error")
        except TransientAPIError as exc:
            # 對方伺服器暫時性問題（不是額度用盡），通常幾秒到幾十秒內
            # 會恢復，用比 429 短的等待時間重試。
            transient_error = True
            if attempt < max_retry:
                wait_seconds = config.TRANSIENT_RETRY_BASE_DELAY_SECONDS * attempt
                job_manager.append_log(
                    job_id,
                    f"批次 {batch_no} {exc}，等待 {wait_seconds:.0f} 秒後重試（{attempt}/{max_retry}）",
                    level="warning",
                )
                time.sleep(wait_seconds)
            else:
                job_manager.append_log(job_id, f"批次 {batch_no} {exc}", level="error")
        except Exception as exc:  # noqa: BLE001
            quota_exceeded = False
            transient_error = False
            job_manager.append_log(
                job_id,
                f"批次 {batch_no} 第 {attempt} 次呼叫失敗：{exc}（{attempt}/{max_retry}）",
                level="warning",
            )

    if refined is None:
        if quota_exceeded:
            reason = "額度已用盡"
        elif transient_error:
            reason = "對方伺服器暫時無法處理"
        elif truncated:
            reason = "輸出被截斷"
        else:
            reason = f"重試 {max_retry} 次後仍呼叫失敗"
        job_manager.append_log(
            job_id,
            f"批次 {batch_no} {reason}，保留 OpenCC 決定性轉換結果（未套用 LLM 處理）"
            + ("，建議調小批次頁數重新處理這本書" if truncated else "")
            + ("，建議換一個 model 或等額度重置後再處理這本書" if quota_exceeded else "")
            + ("，建議稍後重新處理這本書" if transient_error else ""),
            level="warning",
        )
        return traditional_text, quota_exceeded

    try:
        # LLM 的工作只是潤飾格式，不負責簡轉繁本身；不管它做得好不好，
        # 都用 OpenCC 再校正一次，確保絕對不會有殘留簡體字，這一步是
        # 本機決定性運算，不需要也不會再多打一次 API
        corrected = convert_to_traditional(refined)

        # 潤飾前後的長度比對。跟上面「不管 LLM 做得好不好都再跑一次
        # OpenCC」同一個思路：prompt 寫得再清楚都只是要求，這裡用決定性
        # 運算實際驗證它有沒有照做。比較基準兩邊都是 OpenCC 處理過的狀態
        # （traditional_text 是 LLM 前、corrected 是 LLM 後），長度可比。
        #
        # 分兩層是因為兩種情況的嚴重度差很多：整批被摘要/截斷掉是永久性
        # 的資料損失，寧可退回沒潤飾的版本；掉個幾 % 則可能是正常移除頁碼
        # 標頭的結果，不該因此丟掉已經付費算出來的潤飾，但要留下痕跡讓
        # 使用者自己判斷（job log 前端看得到）。
        #
        # 要講清楚這層檢查抓得到什麼：它抓的是災難性損失。一個批次掉個
        # 幾行可能只少 5%，低於門檻但不會被攔下來——那種情況真正的防線是
        # prompt 本身（見 llm_utils/prompts.py 第 2/5 條的說明），這裡是
        # 補「整段被吃掉」這個原本完全沒有防護的情況。
        before_len = len(traditional_text.strip())
        after_len = len(corrected.strip())
        if before_len:
            ratio = after_len / before_len
            if ratio < config.REFINE_MIN_OUTPUT_RATIO:
                job_manager.append_log(
                    job_id,
                    f"批次 {batch_no} 處理後只剩原文的 {ratio:.0%}"
                    f"（{before_len} 字 -> {after_len} 字），像是被摘要或截斷了，"
                    "不予採用，保留 OpenCC 決定性轉換結果（未套用 LLM 處理）",
                    level="error",
                )
                return traditional_text, False
            if ratio < config.REFINE_WARN_OUTPUT_RATIO:
                job_manager.append_log(
                    job_id,
                    f"批次 {batch_no} 處理後剩原文的 {ratio:.0%}"
                    f"（{before_len} 字 -> {after_len} 字），比預期少，"
                    "如果不是移除頁碼標頭造成的，建議人工檢查這個批次",
                    level="warning",
                )

        # 長度上限：只做格式整理與改錯字，不該多出內容。多出來的字可能是劇本
        # 裡夾帶的指示讓模型加進去的，會原樣進到結果裡，寧可這批不潤飾
        # （門檻與理由見 configs/config.py 的 REFINE_MAX_OUTPUT_RATIO）
        if exceeds_max_output(traditional_text, corrected):
            job_manager.append_log(
                job_id,
                f"批次 {batch_no} 處理後比原文多出太多（不算空白 {content_length(traditional_text)} 字"
                f" -> {content_length(corrected)} 字），可能被加進原文沒有的內容，"
                "不予採用，保留 OpenCC 決定性轉換結果（未套用 LLM 處理）",
                level="error",
            )
            return traditional_text, False

        residual = find_residual_simplified(corrected)
        if residual:
            job_manager.append_log(
                job_id,
                f"批次 {batch_no} 經 OpenCC 校正後仍偵測到異常字元：{residual}，"
                f"建議人工檢查這個批次",
                level="warning",
            )
        else:
            job_manager.append_log(job_id, f"批次 {batch_no} 處理完成")
        return corrected, False
    except Exception as exc:  # noqa: BLE001
        job_manager.append_log(
            job_id,
            f"批次 {batch_no} 處理後的校正階段發生錯誤：{exc}，改用未處理的簡轉繁結果",
            level="warning",
        )
        return traditional_text, False


def run_refine_stage(job_id: str, raw_pages: list[str], total_pages: int, settings: dict | None = None):
    """OpenCC 簡轉繁 -> LLM 前置處理 -> OpenCC 校正 -> 驗證 -> 組裝，不含 OCR。"""
    settings = settings or {}
    model = settings.get("model") or config.GEMINI_MODEL
    batch_pages_setting = settings.get("batch_pages", config.REFINE_BATCH_PAGES)
    max_retry = settings.get("max_retry", config.REFINE_MAX_RETRY)
    user_email = settings.get("user_email")
    file_name = settings.get("file_name")
    project = settings.get("project")
    # enable_preprocess：移除頁碼與標頭、接合斷句、全形標點與引號（見
    # llm_utils/prompts.py）。關掉就完全不呼叫 LLM，只保留決定性的 OpenCC
    # 簡轉繁。舊版用戶端送的 enable_llm_refine（修正 OCR 錯字）已經不做了，
    # 怎麼換算成這個開關見 app.py 的 _parse_refine_switches。
    enable_preprocess = settings.get("enable_preprocess", True)
    refine_items = resolve_refine_items(enable_preprocess)

    batch_size = _resolve_batch_size(batch_pages_setting, total_pages)
    if batch_pages_setting == config.WHOLE_BOOK_SENTINEL:
        job_manager.append_log(job_id, f"批次模式：整本丟（{total_pages} 頁當一批）")
    if not refine_items:
        job_manager.append_log(job_id, "前置處理已關閉，全程只做 OpenCC 簡轉繁")
    else:
        job_manager.append_log(job_id, "本次處理項目：前置處理（移除頁碼與標頭、接合斷句、全形標點、整理引號）")

    refined_chunks = []
    batch_list = list(_batches(raw_pages, batch_size))
    total_batches = len(batch_list)
    # 這個 model 的額度一旦確定用盡（某一批重試 max_retry 次後仍是
    # QuotaExceededError），後面的批次不可能突然又有額度，繼續一批一批
    # 重試只是浪費時間（每批都要等完整的退避重試才會放棄）——確定用盡後
    # 直接跳過 LLM 呼叫，剩下的批次只做決定性的 OpenCC 簡轉繁，把已經
    # 做出來的成果盡快組起來給使用者，而不是繼續卡在注定失敗的重試上。
    stop_calling_llm = not refine_items

    for batch_no, (start_idx, page_group) in enumerate(batch_list, start=1):
        page_range = f"{start_idx + 1}-{start_idx + len(page_group)}"
        job_manager.append_log(
            job_id, f"處理批次 {batch_no}/{total_batches}（第 {page_range} 頁）"
        )

        raw_batch_text = "\n\n".join(page_group)

        try:
            traditional_text = convert_to_traditional(raw_batch_text)
            if stop_calling_llm:
                if refine_items:
                    job_manager.append_log(
                        job_id, f"批次 {batch_no} 額度已用盡，跳過 LLM 處理，只做簡轉繁"
                    )
                final_text = traditional_text
            else:
                final_text, quota_exhausted = _refine_and_correct(
                    job_id,
                    batch_no,
                    traditional_text,
                    model,
                    max_retry,
                    user_email,
                    file_name,
                    project,
                    refine_items,
                )
                if quota_exhausted:
                    stop_calling_llm = True
                    job_manager.append_log(
                        job_id,
                        f"批次 {batch_no} 額度已用盡，重試 {max_retry} 次仍失敗，"
                        "後續批次直接改用簡轉繁、不再重試 LLM 處理",
                        level="warning",
                    )
        except Exception as exc:  # noqa: BLE001
            # 保底：這個批次不管在哪個環節出了非預期狀況，都不該讓
            # 整份文件的輸出報銷，退回完全沒處理過的 OCR 原始文字
            job_manager.append_log(
                job_id,
                f"批次 {batch_no} 發生未預期錯誤：{exc}，改用原始 OCR 文字（未簡轉繁）",
                level="error",
            )
            final_text = raw_batch_text

        # 不管這個批次走了哪條路徑，統一把殘留的單一換行（OCR 逐行
        # 造成、或前置處理後沒完全合併的斷行）正規化成段落分隔，
        # 確保輸出（txt/docx）換行方式一致
        final_text = normalize_paragraph_breaks(final_text)
        refined_chunks.append(final_text)

        # 每批完成就把「目前為止的成果」存起來（會一路寫進 Neon）。
        # 伺服器如果在下一批中途重啟，使用者至少救得回這裡為止的結果，
        # 不用把已經花掉的 LLM 費用整份重跑一次。
        job_manager.set_partial_result(job_id, "\n\n".join(refined_chunks))

        # 批次之間固定停一下，降低短時間內連續打太密集撞到 RPM 上限
        # 的機率；最後一批不用等（後面沒有下一次呼叫了），額度已確定
        # 用盡、後面都不再呼叫 LLM 的情況也不用等（這個延遲本來就是為了
        # 保護 API 呼叫，沒有呼叫就沒有必要空等）
        if batch_no < total_batches and not stop_calling_llm:
            time.sleep(config.BATCH_DELAY_SECONDS)

    result_text = "\n\n".join(refined_chunks)
    job_manager.append_log(job_id, "所有批次處理完成，輸出結果")
    job_manager.set_result(job_id, result_text)


_RECORD_LEGEND = (
    "Stage 1 分段紀錄：依 PDF 版面刪掉的每一行、每一處換行的判斷。\n"
    "「…上一行結尾」⏎「下一行開頭…」是 PDF 上換行的地方；「差 a~b 格」是上一行離寫滿還差幾個字"
    "（量墨跡的、數字數的，取小的與大的），負的代表比版心還寬；版心、左緣、墨跡的數字是像素。\n"
)


def run_layout_stage(job_id: str, layout: list[dict], settings: dict) -> None:
    """依 PDF 版面用程式刪掉頁首頁尾與頁碼、接行分段、整理標點，不呼叫 LLM
    （見 pipeline/layout_join.py、output_utils/punct_normalize.py）。

    PDF 上的空行在結果裡是一個空段落（段落之間本來就是 \\n\\n，空段落就是
    \\n\\n\\n\\n），docx 匯出成空的段落。這裡不跑 normalize_paragraph_breaks：
    它會把連續換行全部壓成一個段落分隔，空行就不見了。"""
    job_manager.append_log(job_id, "本次處理：依 PDF 版面刪掉頁首頁尾與頁碼、接行分段、整理標點（不使用 LLM）")
    record = [_RECORD_LEGEND]
    try:
        joined = layout_join.join_layout(layout, snippet=convert_to_traditional)
        paragraphs = joined.paragraphs
        record += joined.record
        if joined.removed:
            detail = "、".join(f"{why} {n} 行" for why, n in joined.removed.items())
            job_manager.append_log(job_id, f"刪掉 {sum(joined.removed.values())} 行：{detail}")
        else:
            job_manager.append_log(job_id, "沒有找到要刪的頁首頁尾或頁碼")
        if joined.decisions:
            job_manager.append_log(job_id, "換行處：" + "、".join(f"{k} {v} 處" for k, v in joined.decisions.items()))
    except Exception as exc:  # noqa: BLE001
        # 判斷本身出了沒預料到的狀況：不接行、不刪任何一行，每一行各自一段，
        # 內容一個字都不會少，使用者還是拿得到結果
        paragraphs = [l["text"].strip() for p in layout for l in p["lines"] if l["text"].strip()]
        record.append(f"依版面接行失敗：{exc}。改成每一行各自一段，頁首頁碼也都沒有刪")
        job_manager.append_log(
            job_id, f"依版面接行失敗：{exc}，改成每一行各自一段（頁首頁碼也沒有刪）", level="error"
        )

    # 段落之間的 \n\n 跟空段落都不會被簡轉繁動到，轉完照原樣切回段落
    paragraphs = convert_to_traditional("\n\n".join(paragraphs)).split("\n\n") if paragraphs else []
    paragraphs, notes, stats = normalize_punct_paragraphs(paragraphs)
    record += notes
    if stats["補結尾引號"] or stats["引號不成對"]:
        job_manager.append_log(
            job_id,
            f"引號：補了 {stats['補結尾引號']} 處段尾的結尾引號，{stats['引號不成對']} 段引號不成對（留給校對）",
            level="warning" if stats["引號不成對"] else "info",
        )
    job_manager.set_fields(job_id, layout_record="\n".join(record))
    job_manager.append_log(job_id, "完成。每一個刪除與換行的判斷都在「分段紀錄」裡，可以另外下載")
    job_manager.set_result(job_id, "\n\n".join(paragraphs))


def run_refine_only_pipeline(job_id: str, raw_pages: list[str], total_pages: int, settings: dict | None = None):
    """OCR 已經在使用者本機做完，這裡只跑之後那一半，外面包一層錯誤保底。
    有版面（settings["layout"]）的走程式接行，沒有的是舊版 App，走原本的
    簡轉繁＋選配的 LLM 前置處理。"""
    job_manager.set_status(job_id, "running")
    try:
        if settings and settings.get("layout"):
            run_layout_stage(job_id, settings["layout"], settings)
            return
        run_refine_stage(job_id, raw_pages, total_pages, settings)
    except Exception as exc:  # noqa: BLE001
        job_manager.append_log(job_id, f"發生錯誤：{exc}", level="error")
        job_manager.set_error(job_id, str(exc))
