"""繁化助手後端 API：上傳 PDF -> 背景執行繁化 pipeline -> 輪詢進度 -> 下載結果。"""

from __future__ import annotations

import io
import json
import os
import threading
import time
from functools import wraps

from flask import Flask, jsonify, request, send_file
from flask_cors import CORS

from admin_utils import audit_log
from admin_utils import permissions as admin_permissions
from admin_utils import projects as admin_projects
from admin_utils import users as admin_users
from auth_utils import auth, sessions, whitelist
from configs import config
from db_utils import app_versions, job_store
from jobs import job_manager
from output_utils.docx_export import text_to_docx_bytes
from output_utils.docx_upload import read_docx_upload
from pattern import analysis_manager as pattern_analysis_manager
from pattern import engine as pattern_engine
from pattern import report as pattern_report
from pattern import template as pattern_template
from pattern.analyzer import run_analysis as run_pattern_analysis
from pipeline.orchestrator import run_refine_only_pipeline
from request_limits import limits as request_limits
from request_limits import traffic
from request_limits.memory_budget import Busy, reserve, text_mb
from review import review_manager
from review.reviewer import run_review
from usage import claude_quota
from usage.fx_rate import get_usd_twd_rate
from usage.usage_log import (
    get_project_token_usage,
    get_today_usage,
    get_total_token_usage,
)
from validators.text_size import check_text_size

app = Flask(__name__)
# 回應的 JSON 直接用 UTF-8，不要把每個中文字轉成 \uXXXX（大一倍）。前端每
# 5 秒輪詢一次進度，回應裡的 log、建議清單都是中文，這些流量 Render 會算進
# outbound bandwidth。瀏覽器解析出來的內容完全一樣。
app.json.ensure_ascii = False

# 前端只有桌面版：網頁包在 App 裡、由殼直接載入，透過 WebView 的 fetch
# 呼叫這裡，需要 CORS 允許來源。不同載入方式送出的 Origin 不一樣，三種
# 都要放行，不然桌面版 App 打任何 API 都會被 CORS 擋下來。本機開發（任意
# port 的 localhost/127.0.0.1）也一併放行方便測試。以前的純瀏覽器版
# （GitHub Pages）已經停用，那個網址現在只放下載頁、不呼叫後端，所以不在
# 清單裡：
# - "https://zh-cn-to-tw.example"：2.0 起的 Windows 版。殼用 WebView2 的
#   虛擬主機對應，把網頁資料夾對應到這個固定網址（.example 是保留給範例
#   用、保證不會有真實網站的網域）。見 zh-cn-to-tw-windows 的
#   MainWindow.xaml.cs。
# - "zhcntotw://app"：2.0 起的 Mac 版，殼用自訂 scheme 供應網頁。跟
#   Windows 版一樣是固定來源，登入狀態（localStorage）才能跨次啟動保留。
# - "null"：2.0 以前的桌面版用 file:// 載入（原因見 zh-cn-to-tw-mac 的
#   ContentView.swift），瀏覽器對 file:// 頁面發出的跨來源請求，Origin
#   header 的值就是字面上的 "null"，不是空字串也不是省略。舊版 App 還
#   有人在用，要等確定沒人用了才能拿掉。
# 換掉 file:// 的原因是它不能用 ES module（瀏覽器把 file:// 當成沒有
# 來源，module 會被 CORS 擋下），而前端要拆成多個檔案。
# allow_headers 要明確帶 Authorization——登入後每次 API 呼叫都會帶
# `Authorization: Bearer <session token>`（見 auth_utils/sessions.py：
# 這是應用程式自己簽發的長效憑證，不是 Google ID Token 本身，Google
# 那個只在 /auth/login 換發 session 的當下用一次），沒有這行，瀏覽器的
# CORS 預檢（preflight）會擋下這個 header，請求根本送不到後端。
# expose_headers 帶 Content-Disposition——下載端點靠這個 header 告訴
# 前端檔名，預設不在瀏覽器允許 JS 讀取的安全清單裡，要明確曝露出來，
# 前端才能在改用 fetch + blob 下載（而不是直接 <a href> 導覽，因為
# 那樣沒辦法附加 Authorization header）時，還原出正確的下載檔名。
# max_age：瀏覽器在這段時間內重複利用同一個網址的預檢結果。輪詢進度每 5 秒一次，
# 不設的話每次都要先多送一個預檢請求。
CORS(
    app,
    origins=[
        r"http://localhost:\d+",
        r"http://127\.0\.0\.1:\d+",
        "https://zh-cn-to-tw.example",
        "zhcntotw://app",
        "null",
    ],
    allow_headers=["Content-Type", "Authorization"],
    expose_headers=["Content-Disposition"],
    max_age=600,
)

# 請求大小與頻率的上限，理由與門檻見 request_limits/limits.py 與
# configs/config.py。這裡列的是 view 函式名稱（Flask 的 endpoint），新增會
# 呼叫 LLM 的路由、收檔案的路由、或 JSON 會超過 1 MB 的路由時要加進來。
request_limits.install(
    app,
    llm_endpoints={
        "create_job_from_ocr_text",
        "start_pattern_analysis",
        "start_review",
        "rerun_review",
    },
    upload_endpoints={"create_direct_job"},
    json_limits={
        # 不用登入就能呼叫，內容只有一個 Google 憑證，一兩 KB
        "auth_login": 64 * 1024,
        "create_job_from_ocr_text": config.MAX_JSON_BODY_MB * 1024 * 1024,
        # 個人範本最多 50 萬字
        "apply_pattern": 4 * 1024 * 1024,
    },
    default_json_limit=1024 * 1024,
    looks_signed_in=sessions.looks_valid,
)


@app.errorhandler(Busy)
def _handle_busy(exc):
    return jsonify({"error": str(exc)}), 503


# waitress（見檔案最後）的設定。
#
# threads：同時處理的請求數。Stage 1/3 的 LLM 呼叫在背景執行緒跑，請求本身都很短，
# 16 個綽綽有餘；資料庫連線另外有號誌限流（見 db_utils/connection.py），這裡開多也
# 不會壓垮資料庫。
#
# max_request_body_size：waitress 會把整個請求收完才交給 Flask，它自己的預設上限是
# 1 GB。不設的話，超過上面那些上限的請求也要先整份收完、寫進暫存檔，才輪得到這裡
# 拒絕。多留 1 MB 給表單的欄位與分隔線。
SERVER_OPTIONS = {"threads": 16, "max_request_body_size": (config.MAX_UPLOAD_MB + 1) * 1024 * 1024}


def _startup_recover_jobs() -> None:
    """兩條背景執行緒：

    1. 心跳：自己記憶體裡還在跑的工作定期更新心跳（詳見 db_utils/job_store.py
       模組說明第 3 點），順便把太久沒用到的已完成工作移出記憶體（第 4 點）。
       沒有工作在跑時不連資料庫。
    2. 啟動時與每小時一次：把強制更新門檻與使用者名單讀進記憶體，讓不用登入的
       端點不必自己連資料庫；再清掉過期的工作紀錄、閒置 session 與超過保留期的
       管理操作紀錄。集中在同一個時間做，資料庫只會被叫醒一次。

    都在背景執行緒做：要連 Neon（冷啟動可能近 10 秒），不能擋住 web
    server 開始接受連線。"""
    def heartbeat():
        while True:
            try:
                job_store.touch_active(job_store.local_active_ids())
                job_store.trim_memory()
            except Exception as exc:  # noqa: BLE001
                # 整條迴圈是同一個執行緒，拋一次例外就再也不會有心跳
                print(f"[heartbeat] 失敗，下一輪再試：{exc}", flush=True)
            time.sleep(job_store.HEARTBEAT_INTERVAL)

    def hourly():
        while True:
            # 讀不到就多試幾次，不要等到下一個小時：剛啟動時資料庫可能還在醒來，
            # 這段期間版本檢查只能當成沒有門檻
            for _ in range(5):
                if app_versions.refresh() and whitelist.refresh_known_users():
                    break
                time.sleep(10)
            removed = job_store.delete_expired()
            if removed:
                print(f"[cleanup] 已清除 {removed} 筆超過保留期的工作紀錄", flush=True)
            # 包起來是因為這整條迴圈是同一個背景執行緒：session 清理只要
            # 拋一次例外（例如剛好遇到 Neon 冷啟動逾時），執行緒就結束了，
            # 連帶上面的工作紀錄清理也永遠不會再跑。
            try:
                idle = sessions.delete_idle_sessions()
                if idle:
                    print(f"[cleanup] 已清除 {idle} 筆超過 {sessions.SESSION_IDLE_DAYS} 天沒用過的 session", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[cleanup] session 清理失敗，下一輪再試：{exc}", flush=True)
            try:
                old_audit = audit_log.delete_expired()
                if old_audit:
                    print(f"[cleanup] 已清除 {old_audit} 筆超過 {audit_log.RETENTION_DAYS} 天的管理操作紀錄", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[cleanup] 管理操作紀錄清理失敗，下一輪再試：{exc}", flush=True)
            time.sleep(3600)

    threading.Thread(target=heartbeat, daemon=True).start()
    threading.Thread(target=hourly, daemon=True).start()


_startup_recover_jobs()

STATUS_LABELS = {
    "pending": "等待中",
    "running": "執行中",
    "done": "已完成",
    "failed": "失敗",
    # 伺服器重啟（部署或平台搬機器）導致工作中途被打斷。前端看到這個
    # 狀態會跳出重試／結束對話窗，見 db_utils/job_store.py 的說明。
    "interrupted": "已中斷",
}


def require_auth(view_func):
    """
    裝飾器：檢查請求有沒有帶合法的 session token，且對應的 email 在
    白名單裡。

    從 `Authorization: Bearer <token>` header 讀取前端登入後拿到的
    session token（見 auth_utils/sessions.py——這是應用程式自己簽發的
    長效憑證，不是 Google ID Token 本身），反查對應的 email，再比對
    whitelist.py 的白名單。token 無效或 email 不在白名單，一律回 401，
    不會進到實際的路由邏輯。

    前端會對應把整頁鎖住，但那只是給使用者看的——真正擋掉未授權存取
    的是這裡，就算有人用 devtools 把前端的 disabled 拔掉，這一層一樣會擋。

    確認是誰之後，再看這個人自己的額度還夠不夠（request_limits.check_user）。
    """

    @wraps(view_func)
    def wrapper(*args, **kwargs):
        token = auth.extract_bearer_token(request)
        email = sessions.resolve_session(token)
        if email is None or not whitelist.is_permitted_user(email):
            return jsonify({"error": "未登入或此帳號未獲授權"}), 401
        request.user_email = email
        over_limit = request_limits.check_user(email)
        if over_limit is not None:
            return over_limit
        return view_func(*args, **kwargs)

    return wrapper


def limits_new_work(*, background: bool):
    """裝飾器，掛在 require_auth 底下，用在會新增一筆工作紀錄的路由上：這個人今天的
    傳輸量（見 request_limits/traffic.py），或 24 小時內的份數、佔用的空間、同時在跑
    的份數（見 db_utils/job_store.py 的 new_work_problem）到上限時回 429。background
    是這個路由會不會開一份在背景跑的工作。"""

    def decorator(view_func):
        @wraps(view_func)
        def wrapper(*args, **kwargs):
            if traffic.over_limit(request.user_email):
                problem = (
                    f"你今天的傳輸量已達上限（{config.USER_DAILY_TRAFFIC_MB} MB），明天才能再開始新的處理。"
                    "正在跑的會跑完，做好的結果仍然可以下載"
                )
            else:
                problem = job_store.new_work_problem(request.user_email, background=background)
            if problem:
                return jsonify({"error": problem}), 429
            return view_func(*args, **kwargs)

        return wrapper

    return decorator


# 管理 API 的動作代碼，寫進管理操作紀錄。沒列在這裡的（讀取類）在
# 被拒絕時記成 admin.view。
_ADMIN_ACTIONS = {
    "admin_create_user": "user.create",
    "admin_update_user": "user.update",
    "admin_update_permission": "permission.update",
    "admin_create_project": "project.create",
    "admin_update_project": "project.update",
}


def _admin_target_id() -> int | None:
    """路徑裡的對象 id（/admin/users/<user_id> 這類），沒有就是 None。"""
    for value in (request.view_args or {}).values():
        if isinstance(value, int):
            return value
    return None


def _audit_admin_failure(action: str) -> None:
    """管理員發出的操作沒有成立（欄位不合法、找不到對象、最後一位管理員）。"""
    audit_log.record_standalone(request.user_email, action, _admin_target_id(), audit_log.RESULT_FAILED)


def require_admin(view_func):
    """
    裝飾器：跟 require_auth 一樣先驗證登入/授權，另外還要求這個帳號
    的角色是管理員，不然一律 401。用在管理員介面（使用者/權限/專案
    管理）的所有 API 上。

    已登入、但不是管理員的人呼叫管理 API，記一筆 denied 進管理操作紀錄。
    沒登入（token 無效）的不記：那種請求誰都能送，記下來只會讓任何人都能
    往這張表灌資料，而且也不知道是誰。
    """

    @wraps(view_func)
    def wrapper(*args, **kwargs):
        token = auth.extract_bearer_token(request)
        email = sessions.resolve_session(token)
        if email is None:
            return jsonify({"error": "未登入或此帳號未獲管理員授權"}), 401
        if not whitelist.is_admin_user(email):
            audit_log.record_standalone(
                email,
                _ADMIN_ACTIONS.get(request.endpoint, "admin.view"),
                _admin_target_id(),
                audit_log.RESULT_DENIED,
            )
            return jsonify({"error": "未登入或此帳號未獲管理員授權"}), 401
        request.user_email = email
        # 剛在 Neon 改完強制更新門檻的人，打開一次管理介面就能讓它生效
        app_versions.refresh_if_stale()
        return view_func(*args, **kwargs)

    return wrapper


@app.get("/api/health")
def health():
    return jsonify({"status": "ok"})


@app.get("/api/jobs/active")
def active_jobs():
    """目前有幾個工作正在跑。刻意不要求登入：這支是給「部署前先確認
    沒有人的工作跑到一半」用的，部署腳本／CI 拿不到使用者的 session
    token，而這裡只回一個數字，不洩漏任何內容。

    數的是這個行程記憶體裡還在跑的工作，不查資料庫：不需要登入的端點
    不該開資料庫連線（同時連線上限只有 5，見 db_utils/connection.py），
    而這個服務只有一個行程，記憶體裡的就是全部真正在跑的工作。資料庫裡
    標成 running、但其實已經沒人在跑的紀錄（例如行程被砍掉），反正部署
    也救不回來，不該擋住部署。"""
    return jsonify({"active": len(job_store.local_active_ids())})


_TA_NOTICE_PATH = os.path.join(os.path.dirname(__file__), "ta-notice.txt")


@app.get("/api/ta-notice")
def ta_notice():
    """「阿舍老師的叮嚀」純文字內容，直接讀這個 repo 根目錄的
    ta-notice.txt（維護者編輯那份檔案、commit、push、在 Render
    手動觸發部署即可生效，不用碰程式邏輯）。刻意不要求登入——這段
    內容本來就設計成不用登入也看得到。刻意不用桌面版的 file:// 直接
    讀本機檔案：WKWebView 底下 file:// 頁面沒有任何辦法讀取同目錄的
    另一個檔案（fetch/XHR/iframe 實測都被擋下來），改走跟其他 API
    一樣的 Render 端點，桌面版跟瀏覽器版共用同一條路徑。"""
    try:
        with open(_TA_NOTICE_PATH, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        text = ""
    return jsonify({"text": text})


_UPDATE_URL = "https://beethoreven.github.io/zh-cn-to-tw-web/"


@app.get("/api/version_check")
def version_check():
    """前端在啟動與登入時各打一次（3.0 以前的版本是每個 Stage 開始前，見
    zh-cn-to-tw-web README），帶自己的 os/version 查有
    沒有被強制要求更新。刻意不要求登入——版本號不是敏感資訊，而且不該
    因為 session 剛好過期就連「該不該更新」這個問題都問不到。

    版本號用 major/minor 兩個整數比較，不比字串（字串排序會把 "0.9"
    排在 "0.10" 後面，比較邏輯本身就是錯的）。

    同一個 os 可能同時有好幾包各自獨立發版的桌面 build（例如 macOS 11+
    跟 10.15 各一包，見 db_utils/schema.py 的 app_versions 說明），
    os_version 這個參數就是用來指定「我是哪一包」。

    只認門檻表裡有的 (os, os_version) 組合。參數缺漏、格式不對、或組合
    不在表裡，一律回 force_update：正式版送的值都在表裡，送錯的不是有
    bug 的舊版就是被改過的 client，放行等於讓它繞過強制更新。前端只看
    force_update，所以錯誤回應也要帶上它；狀態碼一律 200，舊前端若先檢查
    狀態碼，非 200 會被當成查詢失敗而放行。

    只有「讀不到門檻」時不擋：資料庫暫時有問題不該變成擋住使用者工作的
    理由（讀取失敗沿用上一份，從來沒讀成功過才會走到這裡），表整張
    是空的也視為還沒設定門檻。

    門檻只從記憶體讀，這支不會連資料庫（理由見 db_utils/app_versions.py）。
    """
    os_name = request.args.get("os", "").strip().lower()
    os_version = request.args.get("os_version", "").strip()
    major_raw = request.args.get("major")
    minor_raw = request.args.get("minor")

    try:
        policies = app_versions.get_policies()
    except Exception as exc:  # noqa: BLE001
        print(f"[version_check] 讀不到門檻，這次不擋：{exc}", flush=True)
        return jsonify({"force_update": False})
    if not policies:
        return jsonify({"force_update": False})

    def reject(reason: str):
        # 不知道這個 client 該對照哪一列，最低版本就報表裡最高的那個
        strictest = max(policies.values(), key=lambda p: (p["min_major"], p["min_minor"]))
        return jsonify(
            {
                "force_update": True,
                "error": reason,
                "latest_version": f"{strictest['latest_major']}.{strictest['latest_minor']}",
                "min_version": f"{strictest['min_major']}.{strictest['min_minor']}",
                "update_url": _UPDATE_URL,
            }
        )

    if not os_name or not os_version or major_raw is None or minor_raw is None:
        return reject("缺少 os/os_version/major/minor 參數")
    try:
        major, minor = int(major_raw), int(minor_raw)
    except ValueError:
        return reject("major/minor 必須是整數")

    policy = policies.get((os_name, os_version))
    if policy is None:
        return reject("不認得的 os/os_version")

    force_update = (major, minor) < (policy["min_major"], policy["min_minor"])
    return jsonify(
        {
            "force_update": force_update,
            "latest_version": f"{policy['latest_major']}.{policy['latest_minor']}",
            "min_version": f"{policy['min_major']}.{policy['min_minor']}",
            "update_url": _UPDATE_URL,
        }
    )


@app.post("/auth/login")
def auth_login():
    """
    前端登入流程的唯一入口：拿 Google ID Token 換一個應用程式自己的
    session token。

    Google ID Token 只在這裡驗證這一次（簽章/過期時間/audience），驗證
    通過、且 email 在白名單裡，就簽發一個 session token（資料庫只存它的
    雜湊），回傳給前端存起來，之後所有 API 呼叫都改帶這個 session token，
    不再是 Google ID Token 本身——Google 那個效期固定約 1 小時，拿它
    當長效憑證會讓工作階段每小時被打斷一次，這是這個 session token
    層存在的原因，細節說明見 auth_utils/sessions.py 開頭的註解。

    body 需要 { "id_token": "<Google ID Token>", "nonce": "<登入時產生的原值>" }
    （比對方式見 auth_utils/auth.py 的 nonce_is_acceptable）。舊版桌面殼沒有
    原值，回 426 和一句請使用者更新的話：舊版會把 error 直接顯示出來，而它
    只在開始跑 Stage 前才檢查版本，登入不了就看不到強制更新的提示。
    """
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        body = {}
    try:
        email = auth.verify_google_id_token(body.get("id_token"), body.get("nonce"))
    except auth.OutdatedClient:
        return jsonify(
            {"error": f"這個版本的 App 已經不能登入，請到 {auth.DOWNLOAD_PAGE_URL} 下載最新版"}
        ), 426
    if email is None:
        return jsonify({"error": "Google 登入憑證無效或已過期，請重新登入"}), 401
    # session 與之後建立的工作紀錄一律存小寫，跟 users 表同一個規則（見
    # whitelist.normalize_email）
    email = whitelist.normalize_email(email)

    if not whitelist.is_permitted_at_login(email):
        return jsonify({"error": "此帳號尚未獲得授權", "email": email}), 403

    token = sessions.create_session(email)
    return jsonify(
        {
            "session_token": token,
            "email": email,
            "is_admin": whitelist.is_admin_user(email),
        }
    ), 200


@app.post("/auth/logout")
def auth_logout():
    """登出：把 session token 從資料庫刪掉，之後這個 token 就不再有效。
    找不到/已經失效也視為成功——登出的目的（這個 token 不能再用）本來
    就已經達成，不需要因為它「本來就已經沒了」而回錯誤。"""
    token = auth.extract_bearer_token(request)
    sessions.delete_session(token)
    return jsonify({"status": "ok"}), 200


@app.post("/auth/logout-all")
def auth_logout_all():
    """登出所有裝置：這個帳號在每一台電腦上的 session 全部刪掉，包含發出
    這個請求的這一台。要帶有效的 session token 才知道是哪個帳號；不檢查
    白名單——帳號被停用的人也應該能撤掉自己的登入。"""
    token = auth.extract_bearer_token(request)
    email = sessions.resolve_session(token)
    if email is None:
        return jsonify({"error": "登入已逾期或已登出，請重新登入"}), 401
    count = sessions.delete_all_sessions_for_email(email)
    return jsonify({"status": "ok", "revoked": count}), 200


@app.get("/auth/status")
def auth_status():
    """
    給前端在登入後（或每次重新整理頁面時）確認用：這個 session token
    還有效嗎？對應的帳號在白名單裡嗎？是不是管理員（決定要不要顯示
    「管理員介面」按鈕）？

    刻意獨立於 require_auth 之外（不共用那個裝飾器）——這支本身的
    用途就是「檢查授權狀態」，token 無效或未授權不算這支 API 本身失敗，
    是正常會發生的查詢結果，所以用 200 + authorized:false 表示，
    只有真的沒帶 token / token 完全解不開，才回 401。
    """
    token = auth.extract_bearer_token(request)
    email = sessions.resolve_session(token)

    if email is None:
        return jsonify({"authorized": False, "error": "登入已逾期或已登出，請重新登入"}), 401

    return jsonify(
        {
            "authorized": whitelist.is_permitted_user(email),
            "is_admin": whitelist.is_admin_user(email),
            "email": email,
        }
    ), 200


@app.get("/api/options")
@require_auth
def get_options():
    """前端用來畫出設定欄位：可選 model、各欄位上下限與預設值。"""
    return jsonify(
        {
            "models": config.ALL_MODELS,
            "default_model": config.GEMINI_MODEL,
            "batch_pages": {
                "min": config.BATCH_PAGES_MIN,
                "max": config.BATCH_PAGES_MAX,
                "default": config.REFINE_BATCH_PAGES,
                "whole_book_value": config.WHOLE_BOOK_SENTINEL,
                "description": (
                    "每批送給 LLM 潤飾的頁數；批次切太細，Gemini 模型會浪費每日呼叫次數額度，"
                    "切太大則有機會超過模型單次輸出上限被截斷。也可以選「整本丟」，"
                    "整本書只呼叫一次，最省額度，但大型劇本較容易被截斷。"
                ),
            },
            "max_retry": {
                "min": config.MAX_RETRY_MIN,
                "max": config.MAX_RETRY_MAX,
                "default": config.REFINE_MAX_RETRY,
                "description": (
                    "API 呼叫失敗（網路或暫時性錯誤）時最多重試幾次，"
                    f"範圍 {config.MAX_RETRY_MIN}-{config.MAX_RETRY_MAX} 次。"
                ),
            },
            "dpi": {
                "min": config.DPI_MIN,
                "max": config.DPI_MAX,
                "default": config.PDF_RENDER_DPI,
                "description": (
                    f"PDF 轉圖片的解析度，範圍 {config.DPI_MIN}-{config.DPI_MAX}，"
                    "越高辨識越準但轉檔與 OCR 越慢。"
                ),
            },
        }
    )


@app.get("/api/usage")
@require_auth
def get_usage():
    """回傳每個 model 今天（UTC 午夜為界，見 usage/usage_log.py 說明）已用次數與每日上限。"""
    return jsonify(
        {
            model: {
                "used": get_today_usage(model),
                "limit": config.RPD_LIMITS.get(model),
            }
            for model in config.AVAILABLE_MODELS
        }
    )


def _claude_usage_response(usage_by_model_fn) -> dict:
    """共用邏輯：把「查出來的 token 數」轉成 {model: {label, tokens, usd_cost, twd_cost}}
    的回應格式。usage_by_model_fn(model) 要回傳 {"input_tokens":.., "output_tokens":..}。

    費用是本工具自己記的 token 數乘上目前查到的官方牌價換算出來的參考值，
    不是去查 Anthropic 帳戶的真實帳單金額。
    """
    twd_rate = get_usd_twd_rate()
    result = {}
    for model, pricing in config.CLAUDE_PRICING.items():
        usage = usage_by_model_fn(model)
        usd_cost = (
            usage["input_tokens"] / 1_000_000 * pricing["input"]
            + usage["output_tokens"] / 1_000_000 * pricing["output"]
        )
        result[model] = {
            "label": config.ALL_MODELS.get(model, {}).get("label") or config.RETIRED_MODEL_LABELS.get(model, model),
            "input_tokens": usage["input_tokens"],
            "output_tokens": usage["output_tokens"],
            "usd_cost": round(usd_cost, 4),
            "twd_cost": round(usd_cost * twd_rate, 2),
        }
    return {"models": result, "usd_twd_rate": twd_rate}


@app.get("/api/usage/project/<int:project_id>")
@require_auth
def get_project_usage(project_id):
    """回傳這個劇本案累積至今的 Claude token 用量與估計台幣費用，
    給主介面「本案使用 Claude token 狀況」用。只有這個專案的負責人（三個
    負責人欄位任何一格）或
    管理員能查——不然任何登入者都能靠猜連續整數 ID（1, 2, 3...）看到
    別人專案的用量／費用資料，等於跨客戶資料外洩。

    例外：PERSONAL_PROJECT_ID 是所有人共用的個人專案，沒有負責人可
    比對，任何登入者都能查（見 config.PERSONAL_PROJECT_ID 的說明，
    這裡刻意用固定 id 判斷，不是看負責人欄位是不是 NULL）。實測撞過：
    漏掉這個特例時負責人比對對任何使用者都不成立（None 不等於任何
    整數），個人專案的用量查詢對所有非管理員一律 403，前端
    res.ok 又沒檢查，後續 renderClaudeUsageRows 對 undefined 的
    data.models 直接炸例外，用量面板整個壞掉。"""
    project = admin_projects.get_project(project_id)
    if project is None:
        return jsonify({"error": "找不到這個專案"}), 404
    user_id = whitelist.get_user_id(request.user_email)
    is_personal_project = project_id == config.PERSONAL_PROJECT_ID
    if (
        not is_personal_project
        and not admin_projects.is_project_owner(project, user_id)
        and not whitelist.is_admin_user(request.user_email)
    ):
        return jsonify({"error": "沒有權限查看這個專案的用量"}), 403
    return jsonify(_claude_usage_response(lambda model: get_project_token_usage(project_id, model)))


@app.get("/api/my-projects")
@require_auth
def get_my_projects():
    """給主介面「本案處理劇本」下拉選單用：只列出目前登入者自己名下的專案。"""
    user_id = whitelist.get_user_id(request.user_email)
    if user_id is None:
        return jsonify({"projects": []})
    return jsonify({"projects": admin_projects.list_projects_by_owner(user_id)})


def _parse_whole_or_bounded_int(raw_value, default, lo, hi, field_name):
    if raw_value is None or raw_value == "":
        return default
    if raw_value == config.WHOLE_BOOK_SENTINEL:
        return raw_value
    try:
        n = int(raw_value)
    except (TypeError, ValueError):
        raise ValueError(f"{field_name} 必須是整數或「{config.WHOLE_BOOK_SENTINEL}」")
    if not (lo <= n <= hi):
        raise ValueError(f"{field_name} 必須介於 {lo}-{hi} 之間")
    return n


def _parse_batch_pages(raw_value):
    return _parse_whole_or_bounded_int(
        raw_value, config.REFINE_BATCH_PAGES, config.BATCH_PAGES_MIN, config.BATCH_PAGES_MAX,
        "batch_pages",
    )


def _parse_bounded_int(raw_value, default, lo, hi, field_name):
    if raw_value is None or raw_value == "":
        return default
    try:
        n = int(raw_value)
    except (TypeError, ValueError):
        raise ValueError(f"{field_name} 必須是整數")
    if not (lo <= n <= hi):
        raise ValueError(f"{field_name} 必須介於 {lo}-{hi} 之間")
    return n


def _parse_model(raw_value):
    if raw_value is None or raw_value == "":
        return config.GEMINI_MODEL
    raw_value = config.RETIRED_MODEL_ALIASES.get(raw_value, raw_value)
    if raw_value not in config.ALL_MODELS:
        raise ValueError(f"未知的 model：{raw_value}")
    return raw_value


def _parse_bool(raw_value, default: bool) -> bool:
    if raw_value is None or raw_value == "":
        return default
    # 表單資料（request.form.get）永遠是字串，但 JSON body（request.get_json）
    # 帶的布林值會被解析成真正的 Python bool，沒有 .lower()，直接呼叫會是
    # AttributeError（實測撞過：/api/jobs/from-ocr-text 送 JSON true/false，
    # 桌面殼端因此收到 500，Safari 把非 JSON 的錯誤頁內容拿去 res.json()
    # 又炸出另一個看不出關聯的 "did not match the expected pattern"）。
    if isinstance(raw_value, bool):
        return raw_value
    return raw_value.lower() in ("true", "1", "on")


def _parse_refine_switches(source) -> dict:
    """Stage 1 的前置處理開關。`source` 是 request.form 或 JSON dict，兩邊
    都有 .get，可以共用同一支（一般網頁上傳走表單、桌面殼走 JSON）。

    「LLM 潤飾」（修正 OCR 錯字）已經拿掉，理由見 llm_utils/prompts.py。
    舊版用戶端還會送 enable_llm_refine，一律不做；它只在請求沒帶
    enable_preprocess 時當作前置處理的預設值：更早的用戶端只有這一個開關，
    關掉它就是「完全不用 LLM」，不能因為潤飾拿掉了就改成會呼叫 LLM（使用者
    沒要求、還要付費）。兩個都沒帶就照舊預設開啟。"""
    legacy_refine = _parse_bool(source.get("enable_llm_refine"), True)
    return {"enable_preprocess": _parse_bool(source.get("enable_preprocess"), legacy_refine)}


def _require_project_id(raw_value) -> int:
    """每次呼叫 model 的請求都要帶上目前選定的劇本案 ID，寫進 usage_log.project，
    才能在主介面顯示「本案使用 Claude token 狀況」。前端在使用者確認劇本案之前
    會鎖住整個下方區塊，理論上不會漏帶，這裡仍當作必要欄位驗證。"""
    try:
        return int(raw_value)
    except (TypeError, ValueError):
        raise ValueError("缺少或無效的 project（劇本案）ID")


def _consume_claude_quota(model: str):
    """用 Claude 開始一份工作前扣一次每月次數（見 usage/claude_quota.py）。
    放在所有檢查都通過、真的要開始之前：欄位不合法而沒開始的請求不扣。
    扣不到回傳錯誤回應，呼叫端直接回傳、不要開始工作；扣到了回傳 None。"""
    try:
        claude_quota.consume(request.user_email, model)
    except claude_quota.ClaudeQuotaExceeded as exc:
        return jsonify({"error": str(exc)}), 429
    return None


def _require_open_project(project_id: int) -> dict:
    """新工作只能掛在還沒結案的專案上：結案（status 是 closed）的專案
    已經不出現在負責人的下拉選單，但專案 id 是用戶端每次送上來的，
    光靠選單不列出擋不住舊畫面留著的選擇或直接送 id 的請求，這裡才是
    真正擋住的地方。每次建立新工作都檢查（不只會呼叫 LLM 的時候），
    所以 Stage 1 做完後專案才被結案，接著跑的 Stage 2 分析、Stage 3 校對
    也會被擋；已經在跑或跑完的工作不受影響。個人專案
    （config.PERSONAL_PROJECT_ID）不是會結案的案子，不論狀態都放行。
    不合規則拋 ValueError，呼叫端轉成 400，錯誤字串會直接顯示給使用者
    （舊版殼也是），所以要寫成使用者看得懂、知道怎麼做的句子。"""
    project = admin_projects.get_project(project_id)
    if project is None:
        raise ValueError(f"找不到 id={project_id} 的專案")
    if project_id != config.PERSONAL_PROJECT_ID and project["status"] == "closed":
        # 不帶專案名稱：project id 是請求帶來的，不是負責人也能送，帶名稱
        # 等於讓任何登入者用 id 查出別人的結案專案叫什麼。提醒先下載：
        # 前端換專案會清掉這次已經跑出來的結果
        raise ValueError("這個專案已經結案，不能再處理新的劇本。請先下載目前的結果，再改選其他專案")
    return project


def _validate_project_and_model(project_id: int, model: str) -> None:
    """檢查這次呼叫的 project/model 組合合不合規則，不合規就拋
    ValueError（呼叫端都已經在 try/except ValueError 裡，會被接住轉成
    400）。目前只有「個人專案」（config.PERSONAL_PROJECT_ID，所有人
    共用的那個特殊專案）有額外限制：不能用 Claude model——這個專案沒有
    負責人可以追蹤是誰在用，不能讓它變成白嫖 Claude 的後門。
    前端在選到這個專案時也會把 Claude 選項從選單拿掉，這裡是後端這層
    真正擋掉未授權存取的地方（前端只是視覺提示）。刻意用固定 id 判斷
    是不是個人專案，不是看負責人欄位是不是 NULL——見 config.PERSONAL_PROJECT_ID
    的說明。"""
    _require_open_project(project_id)
    if project_id != config.PERSONAL_PROJECT_ID:
        return  # 一般專案沒有這些額外限制

    if model.startswith("claude"):
        raise ValueError("個人專案不能使用 Claude Model")


# 兩千頁、每頁三十行是六萬行。接行的運算量跟單頁行數的平方成正比，所以單頁另外有
# 上限（A4 密密麻麻也不到一百行）
MAX_LAYOUT_LINES = 60_000
MAX_LAYOUT_LINES_PER_PAGE = 1_000
MAX_LAYOUT_LINE_CHARS = 5_000
# 解析整本書的 JSON 之前先數括號與引號：每個空陣列、空物件、短字串都要幾十 bytes
# 的記憶體，數量不限的話，16 MB 的請求解析後會變成幾百 MB
_MAX_OCR_JSON_CONTAINERS = 500_000
_MAX_OCR_JSON_QUOTES = 4_000_000
_LAYOUT_NUMBERS = ("left", "right", "y", "height")
_LAYOUT_OPTIONAL_NUMBERS = ("ink_left", "ink_right")


def _layout_number(value, what: str) -> float:
    # bool 是 int 的子類別，要先排除；NaN/Infinity 會讓後面的中位數、比較全部失準
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (float("inf"), float("-inf")):
        raise ValueError(f"layout 格式錯誤：{what} 不是數字")
    try:
        return float(value)
    except OverflowError:
        raise ValueError(f"layout 格式錯誤：{what} 太大") from None


def _load_ocr_json() -> dict:
    """讀 Stage 1 的請求內容，不是合法的 JSON 物件就當成空的（呼叫端會回缺少
    pages）。"""
    raw = request.get_data(cache=False)
    if raw.count(b"[") + raw.count(b"{") > _MAX_OCR_JSON_CONTAINERS or raw.count(b'"') > _MAX_OCR_JSON_QUOTES:
        raise ValueError("內容太複雜，請把 PDF 分成幾份處理")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _clean_file_name(raw) -> str | None:
    """用戶端送來的原始檔名。它會跟著每一次 LLM 呼叫寫進用量紀錄（永久保留），
    所以只收字串、而且限制長度；一般作業系統的檔名本來就不超過 255 個字。"""
    return raw[:255] if isinstance(raw, str) else None


def _parse_layout(raw, pages: list[str]) -> list[dict]:
    """Stage 1 依版面接行要的每一頁版面（格式見 pipeline/layout_join.py）。只留認得的
    欄位、數字一律轉成 float，不合格式拋 ValueError（用戶端的 bug，不是使用者的錯）。"""
    if not isinstance(raw, list) or len(raw) != len(pages):
        raise ValueError("layout 格式錯誤：頁數要跟 pages 一樣")
    total = 0
    out = []
    for index, page in enumerate(raw, start=1):
        if not isinstance(page, dict) or not isinstance(page.get("lines"), list):
            raise ValueError(f"layout 格式錯誤：第 {index} 頁")
        w = _layout_number(page.get("w"), f"第 {index} 頁的 w")
        h = _layout_number(page.get("h"), f"第 {index} 頁的 h")
        if w <= 0 or h <= 0:
            raise ValueError(f"layout 格式錯誤：第 {index} 頁的大小")
        pdf_page = page.get("pdf_page")
        half = page.get("half")
        clean = {
            "w": w,
            "h": h,
            "pdf_page": pdf_page if isinstance(pdf_page, int) and not isinstance(pdf_page, bool) and pdf_page > 0 else None,
            "half": half if half in ("left", "right") else None,
            "lines": [],
        }
        total += len(page["lines"])
        if total > MAX_LAYOUT_LINES or len(page["lines"]) > MAX_LAYOUT_LINES_PER_PAGE:
            raise ValueError(f"內容太多（第 {index} 頁），請把 PDF 分成幾份處理")
        for line in page["lines"]:
            if not isinstance(line, dict) or not isinstance(line.get("text"), str) or len(line["text"]) > MAX_LAYOUT_LINE_CHARS:
                raise ValueError(f"layout 格式錯誤：第 {index} 頁的行")
            item = {"text": line["text"]}
            for key in _LAYOUT_NUMBERS:
                item[key] = _layout_number(line.get(key), f"第 {index} 頁的 {key}")
            for key in _LAYOUT_OPTIONAL_NUMBERS:
                if line.get(key) is not None:
                    item[key] = _layout_number(line[key], f"第 {index} 頁的 {key}")
            clean["lines"].append(item)
        out.append(clean)
    return out


def _start_layout_job(data: dict, pages: list[str], layout: list[dict], memory):
    """依版面接行：檢查設定、建立工作，在背景執行緒做完。memory 是請求已經佔住的記憶體
    額度，縮成接行需要的量之後交給背景執行緒，做完才還：排隊中的版面資料一樣佔記憶體。"""
    try:
        settings = {
            "layout": layout,
            "file_name": _clean_file_name(data.get("file_name")),
            "user_email": request.user_email,
            "project": _require_project_id(data.get("project")),
        }
        _require_open_project(settings["project"])
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    job_id = job_manager.create_job(original_filename=settings["file_name"], user_email=request.user_email)

    # 版面資料本身加上接行的過程，實測每行 2.4 KB
    held = memory.split(sum(len(page["lines"]) for page in layout) * 2.6 / 1e3)

    def run():
        try:
            run_refine_only_pipeline(job_id, pages, len(pages), settings)
        finally:
            held.release()

    try:
        threading.Thread(target=run, daemon=True).start()
    except BaseException:
        held.release()
        raise
    return jsonify({"job_id": job_id}), 202


@app.post("/api/jobs/from-ocr-text")
@require_auth
@limits_new_work(background=True)
def create_job_from_ocr_text():
    """Stage 1 唯一的入口：PDF 已經在使用者本機做完 OCR（11+ 走
    zh-cn-to-tw-ocr-service，10.15 走 App 內嵌的 Tesseract），這裡只接手
    之後的處理。backend 不碰 PDF、不跑 OCR——原本伺服器端 OCR 的 POST /api/jobs
    已經拔掉，見 README「為什麼 OCR 搬到使用者本機」。

    有帶 layout（每一行在頁面上的位置）就依版面用程式接行，完全不呼叫 LLM（見
    pipeline/layout_join.py）；沒帶的是還不會送版面的舊版 App，照舊走 OpenCC
    簡轉繁＋選配的 LLM 前置處理。"""
    # 解析時要用的記憶體：一般的內容是請求大小的 6 倍，刻意塞滿小物件的最多 23 倍
    size_mb = (request.content_length or config.MAX_JSON_BODY_MB * 1024 * 1024) / 1e6
    with reserve(size_mb * 23) as memory:
        layout = None
        try:
            data = _load_ocr_json()
            pages = data.get("pages")
            if not isinstance(pages, list) or not pages or not all(isinstance(p, str) for p in pages):
                return jsonify({"error": "缺少或格式錯誤的 pages（應為文字陣列）"}), 400
            check_text_size("\n".join(pages))
            if data.get("layout") is not None:
                layout = _parse_layout(data.pop("layout"), pages)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if layout is not None:
            return _start_layout_job(data, pages, layout, memory)

    try:
        settings = {
            "model": _parse_model(data.get("model")),
            "batch_pages": _parse_batch_pages(data.get("batch_pages")),
            "max_retry": _parse_bounded_int(
                data.get("max_retry"),
                config.REFINE_MAX_RETRY,
                config.MAX_RETRY_MIN,
                config.MAX_RETRY_MAX,
                "max_retry",
            ),
            "file_name": _clean_file_name(data.get("file_name")),
            "user_email": request.user_email,
            "project": _require_project_id(data.get("project")),
            **_parse_refine_switches(data),
        }
        if settings["enable_preprocess"]:
            _validate_project_and_model(settings["project"], settings["model"])
        else:
            _require_open_project(settings["project"])
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    # 前置處理關掉就不會呼叫 LLM，不算次數
    if settings["enable_preprocess"]:
        quota_error = _consume_claude_quota(settings["model"])
        if quota_error:
            return quota_error

    job_id = job_manager.create_job(original_filename=settings["file_name"], user_email=request.user_email)

    thread = threading.Thread(
        target=run_refine_only_pipeline, args=(job_id, pages, len(pages), settings), daemon=True
    )
    thread.start()

    return jsonify({"job_id": job_id}), 202


@app.post("/api/jobs/direct-upload")
@require_auth
@limits_new_work(background=False)
def create_direct_job():
    """直接上傳已經是繁體的 .docx/.txt，跳過 Stage 1，產生一個
    「已完成」的 job，讓 Stage 2 可以照平常的流程去校對。"""
    if "file" not in request.files:
        return jsonify({"error": "缺少檔案，請用 file 欄位上傳"}), 400

    file = request.files["file"]
    file_name = _clean_file_name(file.filename) or ""
    filename_lower = file_name.lower()

    hidden_text_chars = 0
    try:
        if filename_lower.endswith(".txt"):
            # 讀進來之前先看大小：UTF-8 一個字最多 4 bytes，超過這個數一定太長
            raw = file.read(config.MAX_TEXT_CHARS * 4 + 1)
            if len(raw) > config.MAX_TEXT_CHARS * 4:
                raise ValueError(f"內容太長（上限 {config.MAX_TEXT_CHARS:,} 字），請分成幾份處理")
            text = raw.decode("utf-8")
        elif filename_lower.endswith(".docx"):
            # Word 裡設成隱藏的文字會略過（理由見 docx_file_to_text），字數
            # 回給前端提示使用者；舊版前端不認得這個欄位，會直接忽略
            text, hidden_text_chars = read_docx_upload(file)
        else:
            return jsonify({"error": "只接受 .docx 或 .txt 檔案"}), 400
        check_text_size(text)
    except UnicodeDecodeError:
        return jsonify({"error": ".txt 檔案不是 UTF-8 編碼，請另存成 UTF-8 後再上傳"}), 400
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if hidden_text_chars:
        print(f"[direct-upload] 略過 Word 檔裡 {hidden_text_chars} 個字的隱藏文字", flush=True)

    job_id = job_manager.create_job(original_filename=file_name, user_email=request.user_email)
    job_manager.set_result(job_id, text)

    return jsonify({"job_id": job_id, "hidden_text_chars": hidden_text_chars}), 202


def _get_owned_job(job_id: str):
    """回傳 (job, None) 或 (None, 錯誤回應)。job_id 是 uuid4 前 12 碼的
    亂數，本身就很難猜，但只擋「猜不到」不夠——只要曾經被別人看過這個
    ID（截圖、支援訊息、瀏覽器歷史紀錄…），任何登入帳號都能拿去查別人
    的 job，包括下載劇本內容。這裡加一層「一定要是自己建立的 job」才
    給資料，找不到或不是自己的都回同一個 404，不特別區分，避免讓對方
    知道「這個 ID 其實存在，只是不是你的」。管理員也不例外——管理員
    介面本來就沒有瀏覽 job 的功能，不需要為了不存在的需求開這個後門。"""
    job = job_manager.get_job(job_id)
    if job is None or not _same_email(job.get("user_email"), request.user_email):
        return None, (jsonify({"error": "找不到這個 job"}), 404)
    return job, None


def _same_email(a, b) -> bool:
    """email 一律不分大小寫比對。登入時會轉成小寫（見 /auth/login），但
    改成這樣之前建立的 session 與工作紀錄存的是 Google 當時給的原樣，兩邊
    大小寫可能不同；直接用等號比對，同一個人會被當成別人、看不到自己的
    工作。"""
    return bool(a) and bool(b) and a.lower() == b.lower()


def _get_owned_review(review_id: str):
    """回傳 (review, None) 或 (None, 錯誤回應)，邏輯跟 _get_owned_job
    一樣：review_id 難猜，但不是猜不到就等於安全，一定要是自己建立的
    review 才給資料。"""
    review = review_manager.get_review(review_id)
    if review is None or not _same_email(review.get("user_email"), request.user_email):
        return None, (jsonify({"error": "找不到這個 review"}), 404)
    return review, None


@app.get("/api/jobs/<job_id>")
@require_auth
def get_job(job_id):
    job, err = _get_owned_job(job_id)
    if err:
        return err

    return jsonify(
        {
            "id": job["id"],
            "status": job["status"],
            "status_label": STATUS_LABELS.get(job["status"], job["status"]),
            "logs": job["logs"],
            "error": job["error"],
            "has_result": job["result_text"] is not None,
            # 工作被中斷時，前端要知道還有沒有部分成果可以收尾
            "has_partial": bool(job.get("partial_text")),
            # Stage 1 依版面接行的工作才有分段紀錄（見 GET .../layout-record）
            "has_layout_record": bool(job.get("layout_record")),
        }
    )


@app.post("/api/jobs/<job_id>/finalize")
@require_auth
def finalize_job(job_id):
    """工作被伺服器重啟打斷後，使用者選「結束此階段工作」時呼叫：
    把中斷前已經完成的批次成果當成最終結果收尾，讓他至少能把做到一半
    （而且已經付費）的東西下載出來，不必整份重跑。"""
    job, err = _get_owned_job(job_id)
    if err:
        return err
    if job["status"] != "interrupted" and not (
        job["status"] == "done" and job.get("finalized_from_partial")
    ):
        return jsonify({"error": "這個工作沒有被中斷，不能用中斷前的進度收尾"}), 409
    if not job_manager.finalize_with_partial(job_id):
        return jsonify({"error": "這個工作沒有任何已完成的部分可以保留"}), 409
    return jsonify({"status": "done"})


def _basename_from_original(original_filename: str | None, fallback: str) -> str:
    """給 usage_log 的 file_name 欄位用：Stage 1 直接帶過來的內容（原始
    檔名是 .pdf）記錄時不帶副檔名，直接上傳的 .docx/.txt 才是真的檔案、
    副檔名要照實記錄——這裡只特意去掉 .pdf 是配合這條紀錄規則，不要
    為了下載檔名的用途改掉這支，改成通用去副檔名會弄壞這個規則。"""
    if not original_filename:
        return fallback
    if original_filename.lower().endswith(".pdf"):
        return original_filename[: -len(".pdf")]
    return original_filename


def _download_basename(original_filename: str | None, fallback: str) -> str:
    """給下載檔名用：不管原始檔案是 .pdf/.docx/.txt，一律去掉副檔名，
    避免後面重新接上 .txt/.docx 時變成雙重副檔名（例如直接上傳
    「朱懿安先行本.txt」，下載時卻變成「朱懿安先行本.txt.txt」）。跟
    _basename_from_original 是不同用途，不要共用。"""
    if not original_filename:
        return fallback
    return os.path.splitext(original_filename)[0] or fallback


def _send_text_as(text: str, fmt: str, basename: str):
    if fmt == "docx":
        with reserve(text_mb(text)):
            docx_bytes = text_to_docx_bytes(text)
        buffer = io.BytesIO(docx_bytes)
        return send_file(
            buffer,
            mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            as_attachment=True,
            download_name=f"{basename}.docx",
        )

    if fmt != "txt":
        return jsonify({"error": "format 只接受 txt 或 docx"}), 400

    buffer = io.BytesIO(text.encode("utf-8"))
    return send_file(
        buffer,
        mimetype="text/plain; charset=utf-8",
        as_attachment=True,
        download_name=f"{basename}.txt",
    )


@app.get("/api/jobs/<job_id>/layout-record")
@require_auth
def download_layout_record(job_id):
    """Stage 1 依版面接行的分段紀錄：刪掉的每一行、每一處換行接起來還是換段、
    依據哪一條規則和量到的數字。結果哪裡接錯、斷錯、少了一行，從這裡查得到原因。
    內容可能很長（一本書幾千行），所以不放進輪詢的 logs，另外下載。"""
    job, err = _get_owned_job(job_id)
    if err:
        return err
    if not job.get("layout_record"):
        return jsonify({"error": "這個工作沒有分段紀錄"}), 404
    basename = _download_basename(job.get("original_filename"), job_id)
    # 帶 BOM，理由跟修改報告一樣：這份是給人看的，舊版記事本之類的編輯器
    # 才不會把中文認成亂碼
    buffer = io.BytesIO(("\ufeff" + job["layout_record"]).encode("utf-8"))
    return send_file(
        buffer,
        mimetype="text/plain; charset=utf-8",
        as_attachment=True,
        download_name=f"{basename}_分段紀錄.txt",
    )


@app.get("/api/jobs/<job_id>/download")
@require_auth
def download_job(job_id):
    job, err = _get_owned_job(job_id)
    if err:
        return err
    if job["result_text"] is None:
        return jsonify({"error": "這個 job 還沒有結果"}), 409

    fmt = request.args.get("format", "txt").lower()
    basename = _download_basename(job.get("original_filename"), job_id)
    if job.get("pattern_report") is not None:
        # Stage 2 套用範本的結果，檔名跟原檔區隔開，避免下載後蓋掉原檔
        basename += "_已套用範本"
    return _send_text_as(job["result_text"], fmt, basename)


# --- Stage 2：通用修改（套用範本修改） ---
#
# 套用本身是純程式（pattern/engine.py），同步做完就回應；結果存成一個新的
# job（result_text 是套用後的文字），所以下載、接續 Stage 3 校對都直接沿用
# 既有的 /api/jobs/<id>/download、/api/jobs/<id>/review。分析報告（LLM）是
# 選配的另一步，獨立成一筆 pattern_analysis 紀錄在背景跑，只提醒、不改字。

_PATTERN_TEMPLATE_PATH = os.path.join(os.path.dirname(__file__), "pattern.txt")


def _load_default_pattern_template() -> str:
    """每次都重讀檔案：維護者改 pattern.txt、commit、push、Render 部署之後
    就生效，不需要動前端或重新打包桌面版（同 ta-notice.txt 的做法）。"""
    with open(_PATTERN_TEMPLATE_PATH, encoding="utf-8") as f:
        return f.read()


@app.get("/api/pattern-template")
@require_auth
def get_pattern_template():
    text = _load_default_pattern_template()
    parsed = pattern_template.parse_template(text)
    return jsonify({"text": text, "rule_count": len(parsed.rules)})


@app.post("/api/jobs/<job_id>/pattern")
@require_auth
@limits_new_work(background=False)
def apply_pattern(job_id):
    """對一個已經有結果的 job（Stage 1 的結果或直接上傳的檔案）套用範本。

    body 的 template 有帶就用使用者的個人範本，沒帶就用 pattern.txt。個人
    範本只活在前端記憶體裡（關掉 App 或重新整理就沒了），這裡用完就丟、
    不會存起來，更不會蓋掉預設範本。前端選檔當下已經檢查過格式，這裡
    還是再檢查一次——後端這份才是權威。"""
    job, err = _get_owned_job(job_id)
    if err:
        return err
    if job["result_text"] is None:
        return jsonify({"error": "這個 job 還沒有結果，無法套用範本"}), 409

    body = request.get_json(silent=True) or {}
    custom_template = body.get("template")
    if custom_template is not None and not isinstance(custom_template, str):
        return jsonify({"error": "template 必須是文字"}), 400
    template_text = custom_template if custom_template is not None else _load_default_pattern_template()

    parsed = pattern_template.parse_template(template_text)
    if not parsed.ok:
        return jsonify(
            # 整份檔案都不是範本時每一行都是錯誤，列前面幾筆就夠
            {"error": "範本格式有問題", "details": pattern_template.format_issues(parsed.errors[:100])}
        ), 400
    compiled = pattern_template.compile_rules(parsed.rules)
    template_label = ("個人範本" if custom_template is not None else "預設範本") + f"（{len(parsed.rules)} 條規則）"

    try:
        with reserve(text_mb(job["result_text"]) + pattern_engine.punct_mb(job["result_text"])):
            result = pattern_engine.run(job["result_text"], compiled)
            report_text = pattern_report.build_report(
                result,
                file_name=job.get("original_filename"),
                template_label=template_label,
                rule_order=[rule.source for rule in parsed.rules],
                targets=compiled.targets,
            )
            word_hits = pattern_report.word_hits_for_analysis(result)
    except pattern_engine.TooMuchWork as exc:
        return jsonify({"error": str(exc)}), 400
    except Busy:
        raise
    except RuntimeError as exc:
        # engine 自我驗證沒過：寧可整個失敗，也不要回傳可能少了字的結果
        return jsonify({"error": str(exc)}), 500
    summary = {
        "template_label": template_label,
        "rules_total": len(parsed.rules),
        "rules_hit": sum(1 for count in result.rule_counts.values() if count),
        "rule_hits": result.rule_hits_total,
        "punct_converted": result.punct_converted,
        "paragraphs": len(result.paragraphs),
        "changed_paragraphs": sum(1 for change in result.changes if change.para_no),
    }

    new_job_id = job_manager.create_job(
        original_filename=job.get("original_filename"), user_email=request.user_email
    )
    # 先存報告等欄位、最後才 set_result（狀態變 done）：前端看到 done 的
    # 當下，報告一定已經在了
    job_manager.set_fields(
        new_job_id,
        source_job_id=job_id,
        pattern_report=report_text,
        pattern_word_hits=word_hits,
        pattern_summary=summary,
    )
    job_manager.set_result(new_job_id, result.text)

    return jsonify(
        {
            "job_id": new_job_id,
            "summary": summary,
            "warnings": pattern_template.format_issues(parsed.warnings[:100]),
        }
    )


@app.get("/api/jobs/<job_id>/pattern-report")
@require_auth
def download_pattern_report(job_id):
    job, err = _get_owned_job(job_id)
    if err:
        return err
    report_text = job.get("pattern_report")
    if report_text is None:
        return jsonify({"error": "這個工作沒有套用範本的報告"}), 404
    basename = _download_basename(job.get("original_filename"), job_id) + "_修改報告"
    # 帶 BOM：舊版記事本之類的編輯器才不會把中文認成亂碼
    buffer = io.BytesIO(("\ufeff" + report_text).encode("utf-8"))
    return send_file(
        buffer,
        mimetype="text/plain; charset=utf-8",
        as_attachment=True,
        download_name=f"{basename}.txt",
    )


def _get_owned_pattern_analysis(analysis_id: str):
    """邏輯跟 _get_owned_job 一樣：一定要是自己建立的才給資料。"""
    analysis = pattern_analysis_manager.get_analysis(analysis_id)
    if analysis is None or not _same_email(analysis.get("user_email"), request.user_email):
        return None, (jsonify({"error": "找不到這份分析報告"}), 404)
    return analysis, None


@app.post("/api/jobs/<job_id>/pattern-analysis")
@require_auth
@limits_new_work(background=True)
def start_pattern_analysis(job_id):
    """對套用範本的結果跑分析報告（LLM）。跟套用分開成兩支，是為了讓
    分析被中斷、或使用者想換 model 時可以單獨重跑，不必重新套用。"""
    job, err = _get_owned_job(job_id)
    if err:
        return err
    word_hits = job.get("pattern_word_hits")
    if word_hits is None:
        return jsonify({"error": "這個工作不是套用範本的結果，無法分析"}), 409

    body = request.get_json(silent=True) or {}
    try:
        model = _parse_review_model(body.get("model"))
        project = _require_project_id(body.get("project"))
        max_retry = _parse_bounded_int(
            body.get("max_retry"), config.REVIEW_MAX_RETRY, config.MAX_RETRY_MIN, config.MAX_RETRY_MAX,
            "max_retry",
        )
        # 沒有字詞類的修改就不會呼叫 LLM，不需要擋個人專案的額度
        if word_hits:
            _validate_project_and_model(project, model)
        else:
            _require_open_project(project)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if word_hits:
        quota_error = _consume_claude_quota(model)
        if quota_error:
            return quota_error

    analysis_id = pattern_analysis_manager.create_analysis(job_id, request.user_email, model)
    settings = {
        "model": model,
        "max_retry": max_retry,
        "user_email": request.user_email,
        "project": project,
        "file_name": _basename_from_original(job.get("original_filename"), job_id),
    }
    thread = threading.Thread(
        target=run_pattern_analysis, args=(analysis_id, word_hits, settings), daemon=True
    )
    thread.start()
    return jsonify({"analysis_id": analysis_id}), 202


@app.get("/api/pattern-analyses/<analysis_id>")
@require_auth
def get_pattern_analysis(analysis_id):
    analysis, err = _get_owned_pattern_analysis(analysis_id)
    if err:
        return err
    return jsonify(
        {
            "id": analysis["id"],
            "status": analysis["status"],
            "status_label": STATUS_LABELS.get(analysis["status"], analysis["status"]),
            "logs": analysis["logs"],
            "error": analysis["error"],
            "items": analysis["items"],
        }
    )


# --- Stage 3：二次校對 ---


@app.get("/api/review-options")
@require_auth
def get_review_options():
    return jsonify(
        {
            "models": config.ALL_MODELS,
            "default_model": config.DEFAULT_REVIEW_MODEL,
            "batch_chars": {
                "min": config.REVIEW_BATCH_CHARS_MIN,
                "max": config.REVIEW_BATCH_CHARS_MAX,
                "default": config.REVIEW_BATCH_CHARS,
                "whole_book_value": config.WHOLE_BOOK_SENTINEL,
                "description": (
                    "字數越少召回率越高，但對 Gemini 模型會增加 RPD 使用率，"
                    "Claude 模型不受影響建議壓低。"
                ),
            },
            "max_retry": {
                "min": config.MAX_RETRY_MIN,
                "max": config.MAX_RETRY_MAX,
                "default": config.REVIEW_MAX_RETRY,
                "description": (
                    "API 呼叫失敗（網路或暫時性錯誤）時最多重試幾次，"
                    f"範圍 {config.MAX_RETRY_MIN}-{config.MAX_RETRY_MAX} 次。"
                ),
            },
        }
    )


def _parse_review_model(raw_value):
    if raw_value is None or raw_value == "":
        return config.DEFAULT_REVIEW_MODEL
    raw_value = config.RETIRED_MODEL_ALIASES.get(raw_value, raw_value)
    if raw_value not in config.ALL_MODELS:
        raise ValueError(f"未知的 model：{raw_value}")
    return raw_value


def _check_review_size(text: str) -> None:
    if len(text) > config.MAX_REVIEW_CHARS:
        raise ValueError(f"一次最多校對 {config.MAX_REVIEW_CHARS:,} 字（這份有 {len(text):,} 字），請分成幾份再校對")


def _parse_review_settings(form):
    model = _parse_review_model(form.get("model"))
    project = _require_project_id(form.get("project"))
    _validate_project_and_model(project, model)
    return {
        "model": model,
        "batch_chars": _parse_whole_or_bounded_int(
            form.get("batch_chars"),
            config.REVIEW_BATCH_CHARS,
            config.REVIEW_BATCH_CHARS_MIN,
            config.REVIEW_BATCH_CHARS_MAX,
            "batch_chars",
        ),
        "max_retry": _parse_bounded_int(
            form.get("max_retry"),
            config.REVIEW_MAX_RETRY,
            config.MAX_RETRY_MIN,
            config.MAX_RETRY_MAX,
            "max_retry",
        ),
        # 「進行前置處理」：同一次校對呼叫裡順便把斷句與標點整理掉（直接
        # 生效，不進使用者勾選清單）。舊版前端/桌面殼不會帶這個參數，
        # 預設 False 維持原本行為不變。
        "enable_preprocess": _parse_bool(form.get("enable_preprocess"), False),
        # 2.0 前端才會帶：前置處理不要把標點轉全形（2.0 改由 Stage 2 用程式
        # 做掉）。1.x 沒有 Stage 2，不帶就維持原本會轉全形的行為，見
        # review/prompts.py 檔頭
        "skip_fullwidth_punct": _parse_bool(form.get("skip_fullwidth_punct"), False),
        # request 是 Flask 的 context-local proxy，這支函式只會在
        # request-handling 的路由裡被呼叫，直接拿 request.user_email
        # 是安全的（require_auth 裝飾器已經驗證過並存進去）
        "user_email": request.user_email,
        "project": project,
    }


def _launch_review(
    source_job_id: str,
    text: str,
    settings: dict,
    exclude_fingerprints: list | None = None,
    file_name: str | None = None,
) -> str:
    review_id = review_manager.create_review(
        source_job_id,
        text,
        exclude_fingerprints=exclude_fingerprints,
        user_email=settings.get("user_email"),
        file_name=file_name,
    )
    run_settings = dict(settings, exclude_fingerprints=exclude_fingerprints or [], file_name=file_name)
    thread = threading.Thread(
        target=run_review, args=(review_id, text, run_settings), daemon=True
    )
    thread.start()
    return review_id


@app.post("/api/jobs/<job_id>/review")
@require_auth
@limits_new_work(background=True)
def start_review(job_id):
    job, err = _get_owned_job(job_id)
    if err:
        return err
    if job["result_text"] is None:
        return jsonify({"error": "這個 job 還沒有繁化結果，無法校對"}), 409

    try:
        _check_review_size(job["result_text"])
        settings = _parse_review_settings(request.form)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    # Stage 1 直接帶過來的內容不對應任何實際檔案，記錄用量時不帶副檔名；
    # 直接上傳的 .docx/.txt 才是真的檔案，副檔名照實記錄
    # （_basename_from_original 剛好只會去掉 .pdf，符合這個規則）
    file_name = _basename_from_original(job.get("original_filename"), job_id)

    quota_error = _consume_claude_quota(settings["model"])
    if quota_error:
        return quota_error

    review_id = _launch_review(job_id, job["result_text"], settings, file_name=file_name)
    return jsonify({"review_id": review_id}), 202


@app.post("/api/reviews/<review_id>/rerun")
@require_auth
@limits_new_work(background=True)
def rerun_review(review_id):
    """對這次 review 套用勾選建議後的文字，重新再校對一輪（手動觸發，
    不做自動無限遞迴，避免無預警燒額度）。"""
    review, err = _get_owned_review(review_id)
    if err:
        return err

    text = review["applied_text"] or review["source_text"]
    exclude_fingerprints = review_manager.get_combined_exclude_fingerprints(review_id)

    try:
        _check_review_size(text)
        settings = _parse_review_settings(request.form)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    # 前置處理（接合斷句、整理標點與引號）同一份文字做一次就夠了：
    # 這裡拿到的 text 已經是上一輪前置處理過、再套用使用者勾選建議之後的
    # 版本，再整理一次只是多花一次額度、還可能把已經整理好的東西改壞。
    # 不管前端傳什麼一律強制關閉，不給覆寫的機會。
    settings["enable_preprocess"] = False

    source_job = job_manager.get_job(review["source_job_id"])
    file_name = _basename_from_original(
        source_job.get("original_filename") if source_job else None, review_id
    )

    quota_error = _consume_claude_quota(settings["model"])
    if quota_error:
        return quota_error

    new_review_id = _launch_review(
        review["source_job_id"],
        text,
        settings,
        exclude_fingerprints=exclude_fingerprints,
        file_name=file_name,
    )
    return jsonify({"review_id": new_review_id}), 202


@app.get("/api/reviews/<review_id>")
@require_auth
def get_review(review_id):
    review, err = _get_owned_review(review_id)
    if err:
        return err

    return jsonify(
        {
            "id": review["id"],
            "status": review["status"],
            "status_label": STATUS_LABELS.get(review["status"], review["status"]),
            "logs": review["logs"],
            "error": review["error"],
            # 還在跑的時候不帶建議清單：前端（含 1.x）只在 done 之後、或中斷
            # 收尾後重新查一次時才讀 findings，跑到一半每 5 秒送一次完整清單
            # 全部被丟掉，卻是輪詢流量的大宗。結束狀態（done/failed/
            # interrupted）照舊帶上。
            "findings": [] if review["status"] in ("pending", "running") else review["findings"],
            "has_applied": review["applied_text"] is not None,
            "has_partial": bool(review.get("partial_findings")),
        }
    )


@app.post("/api/reviews/<review_id>/finalize")
@require_auth
def finalize_review(review_id):
    """校對被伺服器重啟打斷後，使用者選「結束此階段工作」時呼叫：
    把中斷前已經校對出來的建議當成最終結果收尾（比照 finalize_job）。"""
    review, err = _get_owned_review(review_id)
    if err:
        return err
    if review["status"] != "interrupted" and not (
        review["status"] == "done" and review.get("finalized_from_partial")
    ):
        return jsonify({"error": "這次校對沒有被中斷，不能用中斷前的進度收尾"}), 409
    if not review_manager.finalize_with_partial(review_id):
        return jsonify({"error": "這次校對沒有任何已完成的部分可以保留"}), 409
    return jsonify({"status": "done"})


@app.post("/api/reviews/<review_id>/apply")
@require_auth
def apply_review(review_id):
    review, err = _get_owned_review(review_id)
    if err:
        return err
    if review["status"] != "done":
        return jsonify({"error": "這個校對還沒完成，無法套用"}), 409

    body = request.get_json(silent=True) or {}
    selected_ids = body.get("selected_ids")
    if not isinstance(selected_ids, list):
        return jsonify({"error": "selected_ids 必須是陣列"}), 400

    try:
        selected_ids_set = {int(i) for i in selected_ids}
    except (TypeError, ValueError):
        return jsonify({"error": "selected_ids 裡的元素必須是整數"}), 400

    applied_text = review_manager.apply_selected(review_id, selected_ids_set)
    review_manager.set_applied_text(review_id, applied_text)
    review_manager.record_rejected_findings(review_id, selected_ids_set)

    return jsonify({"text": applied_text})


@app.get("/api/reviews/<review_id>/download")
@require_auth
def download_review(review_id):
    review, err = _get_owned_review(review_id)
    if err:
        return err

    text = review["applied_text"] or review["source_text"]
    fmt = request.args.get("format", "txt").lower()

    # 優先用 review 自己存的檔名。回頭查上游 Stage 1 job 只是給改版前
    # 建立、沒有這個欄位的舊 review 用的 fallback——那條路不可靠，jobs
    # 表有 24 小時保留期而上游 job 一定比 review 早過期，放久了就查不到、
    # 檔名會退化成 review_id 那串亂碼（見 review_manager.create_review）。
    basename = review.get("file_name")
    if not basename:
        source_job = job_manager.get_job(review["source_job_id"])
        basename = source_job.get("original_filename") if source_job else None
    return _send_text_as(text, fmt, _download_basename(basename, review_id))


# --- 管理員介面 ---
#
# 這一整段都掛 require_admin，只有 users.role 是管理員角色 id 的帳號能
# 呼叫。「有沒有真的改到東西」的判斷都在 admin_utils 那幾支模組裡做
# （比對 DB 現有值 vs 送進來的新值），這裡只負責把 request 的資料轉成
# 呼叫參數、把結果包成 API 回應。
#
# 寫入類的操作都會進管理操作紀錄（admin_utils/audit_log.py）：成功的由
# admin_utils 跟資料寫在同一個交易裡；沒成立的在這裡用 _audit_admin_failure
# 另外記。


def _require_status(raw_value: str, valid: tuple, field_name: str) -> str:
    if raw_value not in valid:
        raise ValueError(f"{field_name} 必須是 {', '.join(valid)} 其中之一")
    return raw_value


def _require_role_id(raw_value) -> int:
    try:
        role_id = int(raw_value)
    except (TypeError, ValueError):
        raise ValueError("權限必須是數字")
    if admin_permissions.get_permission(role_id) is None:
        raise ValueError(f"找不到 id={role_id} 的權限")
    return role_id


def _require_owner_id(raw_value, label: str = "負責人") -> int:
    """驗證負責人 ID 指向一個真的存在的使用者，不要只驗證「是不是數字」
    就直接寫進 DB——不然一個不存在的 owner id 會一路送到資料庫，才因為
    外鍵違反而噴錯，而且噴出來的是沒被接住的 500，不是清楚的錯誤訊息。"""
    # bool 是 int 的子類別，int(True) 會變成 1——不擋的話 JSON 的 true
    # 會被當成 id=1 的使用者
    if isinstance(raw_value, bool):
        raise ValueError(f"{label}必須是數字")
    try:
        owner_id = int(raw_value)
    except (TypeError, ValueError):
        raise ValueError(f"{label}必須是數字")
    if admin_users.get_user(owner_id) is None:
        raise ValueError(f"找不到 id={owner_id} 的使用者")
    return owner_id


def _parse_project_owners(body: dict) -> tuple[int, int | None, int | None]:
    """專案的三個負責人欄位。負責人1 必填（跟原本單一負責人時一樣，
    專案一定要有人負責）；負責人2/3 是拆單時才會用到，沒填（None 或
    空字串）就是空著。三格重複填同一個人不報錯——那只是操作失誤，
    不影響「誰能用這個專案」的判斷。"""
    owner_1 = _require_owner_id(body.get("owner_1"), "負責人1")
    extra_owners = []
    for key, label in (("owner_2", "負責人2"), ("owner_3", "負責人3")):
        raw_value = body.get(key)
        if raw_value is None or raw_value == "":
            extra_owners.append(None)
        else:
            extra_owners.append(_require_owner_id(raw_value, label))
    return (owner_1, extra_owners[0], extra_owners[1])


@app.get("/admin/users")
@require_admin
def admin_list_users():
    return jsonify({"users": admin_users.list_users(role_name=request.args.get("role"))})


@app.get("/admin/users/active-names")
@require_admin
def admin_list_active_user_names():
    """給專案管理頁籤的「負責人」下拉選單用。"""
    return jsonify({"users": admin_users.list_active_user_names()})


@app.get("/admin/users/<int:user_id>")
@require_admin
def admin_get_user(user_id):
    user = admin_users.get_user(user_id)
    if user is None:
        return jsonify({"error": "找不到這個使用者"}), 404
    return jsonify(user)


@app.get("/admin/users/<int:user_id>/projects")
@require_admin
def admin_get_user_projects(user_id):
    """給使用者管理頁籤讀取某個使用者之後，順便顯示他名下專案清單用
    （排除 closed 狀態，closed 的專案對管理成員這件事已經沒有意義）。"""
    return jsonify({"projects": admin_projects.list_owner_projects_excluding_closed(user_id)})


@app.post("/admin/users")
@require_admin
def admin_create_user():
    body = request.get_json(silent=True) or {}
    try:
        email = str(body.get("email") or "").strip()
        if not email:
            raise ValueError("信箱不能空白")
        name = str(body.get("name") or "").strip()
        role = _require_role_id(body.get("role"))
        status = _require_status(body.get("status"), ("active", "deactive"), "狀態")
    except ValueError as exc:
        _audit_admin_failure("user.create")
        return jsonify({"error": str(exc)}), 400

    try:
        user = admin_users.create_user(email, name, role, status, actor_email=request.user_email)
    except Exception as exc:  # noqa: BLE001
        # 最常見的失敗原因是 email 已經存在(UNIQUE 限制)
        _audit_admin_failure("user.create")
        return jsonify({"error": f"建立失敗：{exc}"}), 400
    return jsonify(user), 201


@app.put("/admin/users/<int:user_id>")
@require_admin
def admin_update_user(user_id):
    body = request.get_json(silent=True) or {}
    try:
        email = str(body.get("email") or "").strip()
        if not email:
            raise ValueError("信箱不能空白")
        name = str(body.get("name") or "").strip()
        role = _require_role_id(body.get("role"))
        status = _require_status(body.get("status"), ("active", "deactive"), "狀態")
    except ValueError as exc:
        _audit_admin_failure("user.update")
        return jsonify({"error": str(exc)}), 400

    try:
        changed = admin_users.update_user(
            user_id, email, name, role, status, actor_email=request.user_email
        )
    except admin_users.LastAdminError as exc:
        _audit_admin_failure("user.update")
        return jsonify({"error": str(exc)}), 400
    except ValueError as exc:
        _audit_admin_failure("user.update")
        return jsonify({"error": str(exc)}), 404
    return jsonify({"changed": changed, "user": admin_users.get_user(user_id)})


@app.get("/admin/permissions")
@require_admin
def admin_list_permissions():
    # 使用者管理頁籤的「權限」下拉需要看到管理員選項，權限管理頁籤的
    # 「選擇權限」下拉則要排除管理員——用查詢參數區分這兩種情境
    include_admin = request.args.get("include_admin", "").lower() == "true"
    return jsonify({"permissions": admin_permissions.list_permissions(exclude_admin=not include_admin)})


@app.get("/admin/permissions/<int:permission_id>")
@require_admin
def admin_get_permission(permission_id):
    permission = admin_permissions.get_permission(permission_id)
    if permission is None:
        return jsonify({"error": "找不到這個權限"}), 404
    return jsonify(permission)


@app.put("/admin/permissions/<int:permission_id>")
@require_admin
def admin_update_permission(permission_id):
    body = request.get_json(silent=True) or {}
    try:
        role = str(body.get("role") or "").strip()
        if not role:
            raise ValueError("權限名稱不能空白")
        allowed_haiku = int(body.get("allowed_haiku"))
        if allowed_haiku < 0:
            raise ValueError("使用上限不能是負數")
    except (TypeError, ValueError) as exc:
        _audit_admin_failure("permission.update")
        return jsonify({"error": str(exc) or "使用上限必須是數字"}), 400

    try:
        changed = admin_permissions.update_permission(
            permission_id, role, allowed_haiku, actor_email=request.user_email
        )
    except ValueError as exc:
        _audit_admin_failure("permission.update")
        return jsonify({"error": str(exc)}), 404
    return jsonify({"changed": changed, "permission": admin_permissions.get_permission(permission_id)})


@app.get("/admin/projects")
@require_admin
def admin_list_projects():
    return jsonify({"projects": admin_projects.list_projects()})


@app.get("/admin/projects/<int:project_id>")
@require_admin
def admin_get_project(project_id):
    project = admin_projects.get_project(project_id)
    if project is None:
        return jsonify({"error": "找不到這個專案"}), 404
    return jsonify(project)


@app.post("/admin/projects")
@require_admin
def admin_create_project():
    body = request.get_json(silent=True) or {}
    try:
        name = str(body.get("name") or "").strip()
        if not name:
            raise ValueError("名稱不能空白")
        owners = _parse_project_owners(body)
        status = _require_status(body.get("status"), admin_projects.VALID_STATUSES, "狀態")
    except (TypeError, ValueError) as exc:
        _audit_admin_failure("project.create")
        return jsonify({"error": str(exc) or "負責人必須是數字"}), 400

    try:
        project = admin_projects.create_project(name, owners, status, actor_email=request.user_email)
    except Exception as exc:  # noqa: BLE001
        _audit_admin_failure("project.create")
        return jsonify({"error": f"建立失敗：{exc}"}), 400
    return jsonify(project), 201


@app.get("/admin/usage/totals")
@require_admin
def admin_get_usage_totals():
    """回傳 Claude 系列 model 從有紀錄以來累積的總 token 用量與估計台幣費用，
    顯示在管理員介面頁籤上方（取代舊版主介面的「本月使用量」——正式上線後
    對一般使用者已無意義，改成只有管理員看得到的全站總量）。"""
    return jsonify(_claude_usage_response(get_total_token_usage))


@app.put("/admin/projects/<int:project_id>")
@require_admin
def admin_update_project(project_id):
    body = request.get_json(silent=True) or {}
    try:
        name = str(body.get("name") or "").strip()
        if not name:
            raise ValueError("名稱不能空白")
        owners = _parse_project_owners(body)
        status = _require_status(body.get("status"), admin_projects.VALID_STATUSES, "狀態")
    except (TypeError, ValueError) as exc:
        _audit_admin_failure("project.update")
        return jsonify({"error": str(exc) or "負責人必須是數字"}), 400

    try:
        changed = admin_projects.update_project(
            project_id, name, owners, status, actor_email=request.user_email
        )
    except ValueError as exc:
        _audit_admin_failure("project.update")
        return jsonify({"error": str(exc)}), 404
    return jsonify({"changed": changed, "project": admin_projects.get_project(project_id)})


@app.get("/admin/audit-log")
@require_admin
def admin_list_audit_log():
    """管理操作紀錄，唯讀，新的在前。limit 預設 100、最多
    audit_log.MAX_LIST_LIMIT；往前翻頁帶上一頁最後一筆的 id 當 before_id。"""
    try:
        limit = int(request.args.get("limit", 100))
        raw_before = request.args.get("before_id")
        before_id = int(raw_before) if raw_before not in (None, "") else None
    except ValueError:
        return jsonify({"error": "limit、before_id 必須是數字"}), 400
    return jsonify(
        {
            "entries": audit_log.list_entries(limit=limit, before_id=before_id),
            "retention_days": audit_log.RETENTION_DAYS,
        }
    )


if __name__ == "__main__":
    port = 5001
    # 本機開發要 Werkzeug 的除錯器時才設 FLASK_DEBUG=true。正式環境一定不能
    # 開：互動除錯器被觸發時會把完整 stack trace、原始碼路徑暴露給任何看得到
    # 錯誤頁面的人，嚴重一點甚至是可利用的 RCE 介面。
    if os.environ.get("FLASK_DEBUG", "false").lower() == "true":
        # threaded=True：Werkzeug 預設一次只處理一個連線，前端輪詢進度會在
        # 別的請求處理中被卡住、逾時（瀏覽器端看到 net::ERR_FAILED）。
        app.run(host="0.0.0.0", port=port, debug=True, use_reloader=False, threaded=True)
    else:
        # 正式環境用 waitress，不用 Werkzeug：Werkzeug 是 Flask 附的開發用伺服器，
        # 官方明講不要拿來對外服務，慢速或大量的連線比較容易把它卡住。
        #
        # 刻意維持單一行程（多執行緒）：授權快取、工作狀態、限流計數都放在
        # 行程記憶體裡（見 auth_utils/whitelist.py、request_limits/limits.py），
        # 開多個行程會讓它們各算各的。所以不用 gunicorn 的多 worker。也因為
        # 啟動方式還是 python3 app.py，Render 的啟動指令不用改。
        from waitress import serve

        serve(app, host="0.0.0.0", port=port, **SERVER_OPTIONS)
