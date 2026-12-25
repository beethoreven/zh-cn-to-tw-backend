"""
專案設定值，全部從環境變數讀取，不寫死在程式碼裡。
本機開發用 .env（跟這支程式同一個 repo 根目錄，不進版控），正式部署則在主機環境變數面板設定。

這裡的數值是「後端預設值」，前端介面上的可調欄位會覆蓋掉這些值
（每個 job 各自可以指定），這裡的值只在前端沒有指定時當 fallback。
"""

from __future__ import annotations

import os

from dotenv import load_dotenv


load_dotenv()

# 資料庫連線字串（Neon Postgres）。沒設定的話所有需要資料庫的操作都會
# 直接拋出明確錯誤，不會有任何靜默退回本機檔案的行為——見
# db_utils/connection.py。
#
# 這個值一定要從這裡讀、不要在 db_utils/connection.py 直接讀 os.environ：
# 那支模組會被 admin_utils 等模組在 app.py 最上面就間接 import 進來，時間
# 點比這支 config 的 load_dotenv() 還早，於是 .env 裡的 DATABASE_URL 根本
# 來不及生效——實測抓到：打包成獨立執行檔後，明明 .env 有正確的 Neon
# 連線字串，卻讀不到而在 bundle 裡自己生了一個 SQLite 檔案在用（那個
# 退回機制現在已經整個移除了）。統一在這裡讀（這支模組保證
# load_dotenv() 已經跑完），其他模組一律引用 config.DATABASE_URL。
DATABASE_URL = os.environ.get("DATABASE_URL", "")

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

# --- Google 登入 ---

# 在 Google Cloud Console 申請的 OAuth Client ID，前端初始化 Google
# Identity Services、後端驗證 ID Token 的 audience 都要用同一組
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")

# 授權白名單/管理員身份都改成完全走 users/permissions 資料表管理
# （見 auth_utils/whitelist.py），不再用 PERMITTED_USER/ADMIN_ACCOUNT
# 這種環境變數白名單——改環境變數要重新部署才生效，改 DB 透過管理員
# 介面立刻生效，而且不會有「環境變數」跟「DB」兩份資料兜不起來的風險。

# LLM API 呼叫的逾時秒數（Gemini/Claude 共用）。曾經實際發生過呼叫卡住
# 永遠沒回應、也沒拋錯的情況，加這個確保最差情況下還是會在有限時間內
# 失敗、讓既有的 retry/fallback 機制接手，不會讓整個批次卡死
LLM_CALL_TIMEOUT_SECONDS = int(os.environ.get("LLM_CALL_TIMEOUT_SECONDS", "90"))

# 批次跟批次之間固定延遲幾秒，降低短時間內連續打太密集撞到 Gemini RPM
# （每分鐘請求數）上限的機率——RPM 是每分鐘重置的滾動視窗，跟每日額度
# RPD 是兩回事，就算 RPD 還早，批次連續打太快一樣會被 429 擋下
BATCH_DELAY_SECONDS = float(os.environ.get("BATCH_DELAY_SECONDS", "3"))

# 遇到 429（額度已用盡）時的指數退避基準秒數：RPM 是滾動視窗，等一下
# 再試很可能就會恢復，不像日額度真的用盡那樣重試永遠沒用；第 N 次
# 重試會等 N 倍的這個秒數（預設 20 秒：第 1 次等 20 秒、第 2 次等 40 秒...）
QUOTA_RETRY_BASE_DELAY_SECONDS = float(os.environ.get("QUOTA_RETRY_BASE_DELAY_SECONDS", "20"))

# 遇到對方伺服器暫時性錯誤（Gemini 503 UNAVAILABLE「需求量過大」、Claude
# 529 overloaded_error）時的指數退避基準秒數，邏輯跟上面 429 額度用盡
# 一樣（第 N 次重試等 N 倍），但基準秒數短很多——這類問題通常幾秒到
# 幾十秒內就會恢復，不像 RPM 是以分鐘為單位的滾動視窗，用一樣長的等待
# 時間只是浪費時間。
TRANSIENT_RETRY_BASE_DELAY_SECONDS = float(os.environ.get("TRANSIENT_RETRY_BASE_DELAY_SECONDS", "5"))

# 每個 refine 批次涵蓋幾頁一起送給 LLM 潤飾；"whole" 代表整本書只當一批
REFINE_BATCH_PAGES = os.environ.get("REFINE_BATCH_PAGES", "20")

# 單一批次 API 呼叫失敗（網路/暫時性錯誤）最多重試幾次
REFINE_MAX_RETRY = int(os.environ.get("REFINE_MAX_RETRY", "3"))

# Stage 1 潤飾後的長度下限，用「潤飾後字數 / 潤飾前字數」判斷 LLM 有沒有
# 自作主張把內容摘要、節錄或中途停掉（prompt 已經明講不可以，但不保證它
# 會聽，見 pipeline/orchestrator.py 的 _refine_and_correct）。
#
# 低於 MIN 直接不採用這批潤飾結果、退回純 OpenCC 簡轉繁的版本：內容被吃掉
# 是永久性的資料損失，比「這批沒潤飾到」嚴重得多。低於 WARN 但高於 MIN 則
# 保留結果、只寫一條 warning log——正常移除頁碼標頭本來就會少掉幾 %，不該
# 因此丟掉已經付費算出來的潤飾，但要讓使用者看得到數字自己判斷。
#
# MIN 的 0.7 跟 Stage 2 的 review/reviewer.py `_MIN_PROCESSED_RATIO` 用同一個
# 數字，兩邊講的是同一件事（LLM 把整批文字摘要掉），刻意不分岔成兩個值。
REFINE_MIN_OUTPUT_RATIO = float(os.environ.get("REFINE_MIN_OUTPUT_RATIO", "0.7"))
REFINE_WARN_OUTPUT_RATIO = float(os.environ.get("REFINE_WARN_OUTPUT_RATIO", "0.9"))

# 長度上限：LLM 處理後的文字超過原文的這個比例，就不採用、退回原文。Stage 1
# 潤飾與 Stage 3 的前置處理都只做格式整理和改錯字，不該多出內容；劇本本身是
# 第三方提供的，裡面可能夾帶要模型改寫或插入文字的指示，多出來的字會原樣進到
# 結果裡，這一層把它擋下來。
#
# 比的是「不算空白的字數」：合併或拆開換行只會改變空白，不是內容。SLACK 是
# 固定的寬限字數，給很短的批次用——一頁只有幾個字時，補上一對漏掉的引號就
# 可能超過一成，那不是異常。
REFINE_MAX_OUTPUT_RATIO = float(os.environ.get("REFINE_MAX_OUTPUT_RATIO", "1.1"))
REFINE_MAX_OUTPUT_SLACK_CHARS = int(os.environ.get("REFINE_MAX_OUTPUT_SLACK_CHARS", "20"))

# PDF 轉圖片時的解析度。backend 本身不轉圖（OCR 一律在使用者本機做），
# 這組值只透過 /api/options 提供給前端的 DPI 欄位當預設值與上下限。
PDF_RENDER_DPI = int(os.environ.get("PDF_RENDER_DPI", "200"))

# --- 前端可調欄位的上下限，後端也會用同一組邊界做驗證，不能只信任前端 ---
BATCH_PAGES_MIN = 1
BATCH_PAGES_MAX = 50
MAX_RETRY_MIN = 1
MAX_RETRY_MAX = 10
DPI_MIN = 100
DPI_MAX = 400

# "整本丟"：批次頁數欄位如果收到這個特殊值，代表不分批，整本書只當一批
WHOLE_BOOK_SENTINEL = "whole"

# 各 model 每日呼叫次數上限，介面顯示「已用/上限」用；可用環境變數覆蓋
RPD_LIMITS = {
    "gemini-3.5-flash-lite": int(os.environ.get("GEMINI_3_5_FLASH_LITE_RPD_LIMIT", "500")),
    "gemini-3.1-flash-lite": int(os.environ.get("GEMINI_3_1_FLASH_LITE_RPD_LIMIT", "500")),
}

# 「個人專案」：所有登入者共用的特殊專案，沒有負責人可以追蹤是誰在用。
# 用固定的 id（不是 owner IS NULL）判斷是不是這個專案——owner IS NULL
# 理論上還可能對到「剛建立、還沒指派負責人」的一般專案（雖然目前
# admin_create_project 的 _require_owner_id 會擋掉這種情況，一律要求
# 建立時就帶真正的 owner，但這只是現在的實作剛好沒開放那條路，不是
# 結構性保證），用固定 id 判斷完全不受這個影響。這個專案本身是直接
# 手動寫進 DB 的，不是透過一般的建立流程，所以「id 固定」是可以放心
# 依賴的前提。
PERSONAL_PROJECT_ID = 1

# Gemini model 清單，附上要顯示在介面上的說明文字；也是 /api/usage
# 每日呼叫次數（RPD）統計會遍歷的對象，只有 Gemini 有這種每日額度限制，
# 所以這份清單刻意只保留 Gemini（Claude 是照 token 計費，不適用 RPD）
AVAILABLE_MODELS = {
    "gemini-3.5-flash-lite": {
        "label": "Gemini 3.5 Flash Lite",
        "description": (
            "速度快、每日額度較高，適合大量／整本處理。"
        ),
    },
    "gemini-3.1-flash-lite": {
        "label": "Gemini 3.1 Flash Lite",
        "description": (
            "比 3.5 Flash Lite 舊一代的 Lite 版本，每日額度跟 3.5 Flash Lite 分開計算；"
            "3.5 Flash Lite 額度用完時可以改用。"
        ),
    },
}

# --- Stage 2：二次校對 ---

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
# 上限包含模型的思考：Haiku 5.5 預設會先思考再回答，思考用掉的 token 也算在
# 這裡面，上限太緊會在還沒寫出結果前就被截斷（stop_reason=max_tokens）。
CLAUDE_MAX_OUTPUT_TOKENS = int(os.environ.get("CLAUDE_MAX_OUTPUT_TOKENS", "16000"))

# 目前提供的 Claude model。
CLAUDE_MODEL = "claude-haiku-5-5"

# 已不再提供、但還開著的舊頁面可能送來的 model ID → 現在對應的 model。
# 前端的 model 選單是登入時向後端拿的，換模型前就開著的 App 會繼續送舊
# ID；沒有這個對照會被擋成「未知的 model」，要重開 App 才能用。
RETIRED_MODEL_ALIASES = {"claude-haiku-4-5-20251001": CLAUDE_MODEL}

# 思考程度（low／medium／high／xhigh／max），越高越仔細、輸出 token 越多。
# Haiku 5.5 不送時預設就是 medium，這裡明確送出，之後 API 改預設值也不會
# 默默跟著變。
CLAUDE_EFFORT = os.environ.get("CLAUDE_EFFORT", "medium")

# Claude 每百萬 token 的價格（美元），只用來換算「本月使用量」的參考費用；
# Anthropic 之後如果調整價格，這裡也要跟著更新（可用環境變數覆蓋，不用改程式碼）。
#
# claude-opus-5 已經從 ALL_MODELS 拿掉，不再提供選用（2026-08-10 起——
# 校錯字沒有比 Haiku 準，價格卻貴很多，連引號方向都抓不精確，不值得
# 這個價錢）。這裡也一併拿掉：usage_log 裡還留著過去的 model=claude-opus-5
# 舊紀錄，但那份資料不會再被查詢/顯示，就讓它單純留在 DB 裡當歷史存檔，
# 不用因為這裡少了對應的價格資訊而特地去處理那些舊資料。
#
# Haiku 5.5 的牌價分兩級：單次輸入 10 萬 token 以內 $0.10／$0.50，超過是
# $0.50／$2.50。這個工具每批送出去的文字遠小於 10 萬 token，只用第一級。
#
# claude-haiku-4-5-20251001 已不再提供選用，價格留著：「本案使用 Claude
# token 狀況」是專案累積至今的用量，拿掉就會少算換模型以前已經花掉的錢。
CLAUDE_PRICING = {
    CLAUDE_MODEL: {
        "input": float(os.environ.get("CLAUDE_HAIKU_PRICE_INPUT", "0.1")),
        "output": float(os.environ.get("CLAUDE_HAIKU_PRICE_OUTPUT", "0.5")),
    },
    "claude-haiku-4-5-20251001": {"input": 1.0, "output": 5.0},
}

# 已不再提供的 model 的顯示名稱。ALL_MODELS 只列現在能選的，用量統計卻還會
# 列出這些 model 過去的用量，名稱從這裡找。
RETIRED_MODEL_LABELS = {"claude-haiku-4-5-20251001": "Claude Haiku 4.5"}

# 每個 review 批次涵蓋幾個字送去校對，用字數而非頁數（Stage 1 輸出已經不保留頁界）
REVIEW_BATCH_CHARS = int(os.environ.get("REVIEW_BATCH_CHARS", "1000"))
REVIEW_BATCH_CHARS_MIN = 500
REVIEW_BATCH_CHARS_MAX = 20000

REVIEW_MAX_RETRY = int(os.environ.get("REVIEW_MAX_RETRY", "3"))

DEFAULT_REVIEW_MODEL = os.environ.get("DEFAULT_REVIEW_MODEL", "gemini-3.5-flash-lite")

# Stage 1、Stage 2 共用的完整 model 清單（Gemini 4 個 + Claude 1 個）。
# 各自呼叫互不影響；Claude 這個選項會實際計費（沒有 Gemini 那種持續性
# 免費額度），說明文字裡有明講，避免使用者不小心選到。
#
# claude-opus-5 曾經是這裡的第三個選項，2026-08-10 起移除，不再提供
# 選用——實測校對錯字（這個工具的核心目標）沒有比 Haiku 準，甚至連
# 引號的方向都抓不精確，卻貴很多。這裡拿掉 key 就是唯一需要的伺服器端
# 強制擋掉的地方：_parse_model() 檢查 `raw_value not in config.ALL_MODELS`，
# 前端 Stage 1/2 的選單也是直接照這份清單畫的，兩邊都不需要再另外硬編碼
# 排除 opus 的邏輯。CLAUDE_PRICING 也已經同步拿掉對應項目，「本案使用
# Claude token 狀況」不會再顯示 Opus 這一項（過去的用量還在 usage_log
# 裡，只是不再查詢/顯示，見 CLAUDE_PRICING 上面的說明）。
ALL_MODELS = {
    **AVAILABLE_MODELS,
    CLAUDE_MODEL: {
        "label": "Claude Haiku 5.5",
        "description": (
            "會實際計費（無持續性免費額度），按 token 計費，速度快、成本較低；"
            "適合大量處理。"
        ),
    },
}

# --- 請求大小與頻率的上限（見 request_limits/） ---
#
# 請求大小：JSON 請求整個讀進記憶體才解析，而且解析後可以膨脹成原本的二十幾倍
# （一串空陣列 `[],[],…`，16 MB 會變成將近 400 MB），Render 免費方案只有 512 MB。
# 所以只有真的需要的端點才放寬：Stage 1 送的是整本書 OCR 出來的文字，幾千頁的中文
# 也只有十幾 MB，用 MAX_JSON_BODY_MB；其他端點各自的上限寫在 app.py，預設 1 MB。
# 直接上傳的 .docx 可能夾帶很多圖片，上限放寬，而且檔案超過 500 KB 時 Werkzeug
# 會先寫到暫存檔，不佔記憶體。
MAX_JSON_BODY_MB = int(os.environ.get("MAX_JSON_BODY_MB", "16"))
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "64"))

# 一份文字最多幾個字：Stage 1 的結果、直接上傳的檔案、套用範本後的結果共用。
# 一整套劇本大約幾十萬字，200 萬字遠大於實際會用到的量。校對另外設得比較低：
# 每批都要把進度寫回去、前端也一直在輪詢，傳輸量跟字數的平方成正比。
MAX_TEXT_CHARS = int(os.environ.get("MAX_TEXT_CHARS", "2000000"))
MAX_REVIEW_CHARS = int(os.environ.get("MAX_REVIEW_CHARS", "600000"))

# 頻率：只擋洪水式的濫用，正常使用碰不到。前端輪詢進度每 4～5 秒一次，
# 同時跑兩個階段每分鐘也不到 30 個請求。
# - 每個 IP 每分鐘的請求總數（同一個網路出口的人共用這個額度）。
# - /auth/login 另外再壓一層：一個人一次登入只打一次。
# - 沒有登入的請求，每個 IP 每天的總數。Render 免費方案每月的對外流量是固定的，
#   只限制每分鐘的話，一直打不停幾天就能用完。App 開著時每 5 分鐘打一次
#   /api/health，一天不到 300 次。
# - 會呼叫 LLM（要花錢）的請求，每個人每 10 分鐘的次數。
# - 登入後每個人每天的傳輸量，見 request_limits/traffic.py。
RATE_LIMIT_PER_IP_PER_MINUTE = int(os.environ.get("RATE_LIMIT_PER_IP_PER_MINUTE", "600"))
RATE_LIMIT_LOGIN_PER_IP_PER_MINUTE = int(os.environ.get("RATE_LIMIT_LOGIN_PER_IP_PER_MINUTE", "20"))
RATE_LIMIT_ANONYMOUS_PER_IP_PER_DAY = int(os.environ.get("RATE_LIMIT_ANONYMOUS_PER_IP_PER_DAY", "10000"))
RATE_LIMIT_LLM_PER_USER_PER_10_MINUTES = int(os.environ.get("RATE_LIMIT_LLM_PER_USER_PER_10_MINUTES", "30"))
USER_DAILY_TRAFFIC_MB = int(os.environ.get("USER_DAILY_TRAFFIC_MB", "500"))

# 強制更新門檻（app_versions）在記憶體裡的這份超過幾秒，管理員使用管理介面時就重讀
# （見 db_utils/app_versions.py）。
APP_VERSIONS_CACHE_SECONDS = int(os.environ.get("APP_VERSIONS_CACHE_SECONDS", "60"))
