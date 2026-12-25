"""
請求大小與頻率的上限，用 install(app) 掛在 Flask 的 before_request 上。

為什麼需要：這個後端跑在 Render 免費方案（0.1 CPU、512 MB）、單一行程，
資料庫同時連線上限 5（見 db_utils/connection.py）。沒有上限的話，一個人
（或一個被偷走的 session）就能用大量請求把服務拖垮，或連續開工作燒掉 LLM
額度。

為什麼自己寫、不用現成套件：計數放在行程記憶體裡就夠了——這個服務刻意只跑
一個行程（授權快取、工作狀態都在行程記憶體裡，見 auth_utils/whitelist.py
的說明），不需要 Redis 之類的共用儲存；需要的邏輯也只有「固定時間窗內最多
N 次」，幾十行就寫完，不值得多一個相依套件。哪天改成多行程，每個行程各算
各的，實際上限會變成 N 倍，屆時要換成共用儲存。

只擋洪水式的濫用：門檻設在正常使用量的好幾倍以上（數字見 configs/config.py），
正常操作不會碰到。

分兩個時間點檢查：請求一進來先看大小與 IP（install 掛的 before_request，還不知道
是誰）；require_auth 確認是誰之後，再看這個人自己的額度（check_user）。後者用帳號
計數，不用 session：重新登入一次就會拿到新的 session，用它計數等於沒有上限。
"""

from __future__ import annotations

import math
import threading
import time

from flask import Response, current_app, jsonify, request

from auth_utils.auth import extract_bearer_token
from configs import config
from request_limits import traffic


class FixedWindowLimiter:
    """每個 key 在固定長度的時間窗內最多 limit 次。

    固定時間窗在窗口交界處最多會放過兩倍的量，對「擋洪水」這個目的足夠，
    換來每個 key 只要記兩個數字。key 的數量有上限，超過就清掉已經過期的、
    還不夠就清掉最舊的一半：寧可讓少數 key 重新計數，也不讓有人換一堆來源
    把記憶體撐爆。"""

    def __init__(self, limit: int, window_seconds: float, max_keys: int = 50_000, clock=time.monotonic):
        self.limit = limit
        self.window = window_seconds
        self.max_keys = max_keys
        self._clock = clock
        self._lock = threading.Lock()
        self._windows: dict[str, tuple[float, int]] = {}

    def hit(self, key: str) -> float | None:
        """記一次。超過上限回傳還要等幾秒，沒超過回傳 None。超過的那次不計數。"""
        now = self._clock()
        with self._lock:
            started, count = self._windows.get(key, (now, 0))
            if now - started >= self.window:
                started, count = now, 0
            if count >= self.limit:
                return max(0.0, self.window - (now - started))
            if key not in self._windows and len(self._windows) >= self.max_keys:
                self._evict(now)
            self._windows[key] = (started, count + 1)
            return None

    def _evict(self, now: float) -> None:
        expired = [k for k, (started, _) in self._windows.items() if now - started >= self.window]
        for k in expired:
            del self._windows[k]
        if len(self._windows) >= self.max_keys:
            oldest = sorted(self._windows.items(), key=lambda item: item[1][0])
            for k, _ in oldest[: len(oldest) // 2]:
                del self._windows[k]

    def __len__(self) -> int:
        with self._lock:
            return len(self._windows)


_ip_sources_seen: set[str] = set()


def client_ip() -> str:
    """發出請求的 IP。

    Render 前面是 Cloudflare：CF-Connecting-IP 每個請求都會由 Cloudflare
    寫入，呼叫端自己送的值會被蓋掉，所以可信。X-Forwarded-For 不能用——
    Cloudflare 只在後面追加，最左邊那段是呼叫端自己填的，拿它當 key 等於讓
    對方隨意換身分。本機開發沒有 Cloudflare，用連線位址。

    兩種來源各在第一次出現時記一行 log（只記來源與路徑，不記 IP）：部署後
    看 log 就能確認使用者的請求真的帶著 CF-Connecting-IP。如果使用者的請求
    也落在「連線位址」，代表那個位址是平台的轉送節點，所有人會共用同一份
    額度。平台自己的健康檢查不經過 Cloudflare，出現在「連線位址」是正常的。"""
    forwarded = request.headers.get("CF-Connecting-IP")
    source = "CF-Connecting-IP" if forwarded else "連線位址"
    if source not in _ip_sources_seen:
        _ip_sources_seen.add(source)
        print(f"[rate-limit] 第一次收到 IP 取自{source}的請求：{request.method} {request.path}", flush=True)
    return forwarded or request.remote_addr or "unknown"


def _error(status: int, message: str, retry_after: float | None = None):
    response = jsonify({"error": message})
    response.status_code = status
    if retry_after is not None:
        response.headers["Retry-After"] = str(max(1, math.ceil(retry_after)))
    return response


def _readable(size: int) -> str:
    return f"{size // (1024 * 1024)} MB" if size >= 1024 * 1024 else f"{size // 1024} KB"


def install(
    app,
    *,
    llm_endpoints: set[str],
    upload_endpoints: set[str],
    json_limits: dict[str, int],
    default_json_limit: int,
    looks_signed_in,
) -> None:
    """掛上大小與頻率的檢查。

    llm_endpoints：會呼叫 LLM（要花錢）的路由，另外依使用者限次數（check_user）。
    upload_endpoints：收檔案上傳的路由，大小上限用 MAX_UPLOAD_MB。
    json_limits／default_json_limit：其他路由的大小上限（bytes），沒列到的用預設值。
    looks_signed_in(token)：不連資料庫就能判斷「這個 token 是我們發的」。"""
    max_upload = config.MAX_UPLOAD_MB * 1024 * 1024
    # 全域上限取最大的那個：沒有 Content-Length 的請求（分塊傳送）在讀取時由
    # Werkzeug 依這個值擋下（觸發下面的 413 處理）。有 Content-Length 的在
    # before_request 裡依路由各自比對。
    app.config["MAX_CONTENT_LENGTH"] = max(max_upload, default_json_limit, *json_limits.values())

    per_ip = FixedWindowLimiter(config.RATE_LIMIT_PER_IP_PER_MINUTE, 60)
    login_per_ip = FixedWindowLimiter(config.RATE_LIMIT_LOGIN_PER_IP_PER_MINUTE, 60)
    anonymous_per_ip = FixedWindowLimiter(config.RATE_LIMIT_ANONYMOUS_PER_IP_PER_DAY, 86400)
    llm_per_user = FixedWindowLimiter(config.RATE_LIMIT_LLM_PER_USER_PER_10_MINUTES, 600)
    app.extensions["request_limiters"] = {
        "per_ip": per_ip,
        "login_per_ip": login_per_ip,
        "anonymous_per_ip": anonymous_per_ip,
        "llm_per_user": llm_per_user,
        "llm_endpoints": llm_endpoints,
    }

    @app.before_request
    def _enforce_request_limits():
        # CORS 預檢沒有 body、處理成本極低，一律不計數。瀏覽器每個帶登入憑證的
        # 請求前都可能先送一次，而預檢本身不帶憑證，分不出是誰：算進每分鐘的額度
        # 等於把額度打對折，算進下面「沒有登入」的額度，則是同一個網路出口有人把它
        # 用完，登入的人也全部不能用。
        if request.method == "OPTIONS":
            return None

        ip = client_ip()
        # 平台自己的健康檢查不經過 Cloudflare，每幾秒就來一次：不算進每天的次數，
        # 不然會被自己擋下、服務被當成掛掉而一直重啟
        from_outside = "CF-Connecting-IP" in request.headers

        # 每天的次數用完之後回沒有內容的 429：被擋下的回應一樣算流量，越小越好。
        # 登入不算：它有自己的每分鐘上限，而且同一個網路出口有人把額度用完時，
        # 其他人還是要能登入（登入之後就不受這個額度限制）
        if (
            from_outside
            and request.endpoint != "auth_login"
            and not looks_signed_in(extract_bearer_token(request))
            and anonymous_per_ip.hit(ip) is not None
        ):
            return Response(status=429)

        if request.endpoint in upload_endpoints:
            limit = max_upload
        else:
            limit = json_limits.get(request.endpoint, default_json_limit)
        if request.content_length is not None and request.content_length > limit:
            return _error(413, f"上傳的內容太大（上限 {_readable(limit)}）")

        wait = per_ip.hit(ip)
        if wait is None and request.endpoint == "auth_login":
            wait = login_per_ip.hit(ip)
        if wait is not None:
            print(f"[rate-limit] 擋下過於頻繁的請求：{request.method} {request.endpoint}", flush=True)
            return _error(429, f"請求太頻繁，請稍候 {max(1, math.ceil(wait))} 秒再試", retry_after=wait)
        return None

    @app.after_request
    def _compress_and_count_traffic(response):
        traffic.compress(response)
        email = getattr(request, "user_email", None)
        if email:
            traffic.add(email, response.calculate_content_length() or response.content_length or 0)
        return response

    @app.errorhandler(413)
    def _handle_too_large(_exc):
        return _error(413, f"上傳的內容太大（上限 {_readable(app.config['MAX_CONTENT_LENGTH'])}）")


def check_user(email: str):
    """這個人自己的額度，require_auth 確認是誰之後呼叫。可以繼續回傳 None，不行就
    回傳錯誤回應。"""
    if traffic.far_over_limit(email):
        return _error(429, f"你今天的傳輸量已達上限（{config.USER_DAILY_TRAFFIC_MB} MB），請明天再試")
    limiters = current_app.extensions["request_limiters"]
    if request.endpoint in limiters["llm_endpoints"]:
        wait = limiters["llm_per_user"].hit(email.lower())
        if wait is not None:
            print(f"[rate-limit] 擋下過於頻繁的請求：{request.method} {request.endpoint}", flush=True)
            return _error(429, f"請求太頻繁，請稍候 {max(1, math.ceil(wait))} 秒再試", retry_after=wait)
    return None
