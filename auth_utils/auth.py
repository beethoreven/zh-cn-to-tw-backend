"""
Google 登入驗證層。

負責驗證前端傳來的 Google ID Token——這不是 Service Account 憑證,
是使用者自己用 Google 帳號登入後,瀏覽器拿到的一段身分證明(JWT)。

驗證的三件事:
1. 這個 token 真的是 Google 簽發的(用 Google 的公開金鑰驗證簽章;
   金鑰每次由 google-auth 下載,快取在這裡做,見 _CachedKeys)
2. 沒有過期
3. audience 對得上我們自己的 OAuth Client ID(不是別人專案的登入憑證)

另外比對 nonce(見下面 nonce_is_acceptable),確認這個 token 是送來的
這個 App 自己登入拿到的。

驗證通過後,回傳 token payload 裡「Google 保證過的」email;
只要上面任何一項不通過,一律回傳 None,呼叫端自己決定要回什麼錯誤,
這一層不負責判斷這個 email 在不在白名單裡(那是 whitelist.py 的事)。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import threading
import time

from google.auth.transport import requests as google_requests
from google.oauth2 import id_token

from configs import config


class _CachedKeys:
    """下載 Google 簽章公鑰的那個請求,照 Google 回應的 Cache-Control 快取。

    google-auth 每驗證一個 token 就重新下載一次,而驗證發生在知道對方是誰之前:
    不快取的話,任何人送一個樣子像的假 token,就能讓後端對外連線一次。"""

    _MAX_SECONDS = 6 * 3600

    def __init__(self, request):
        self._request = request
        self._lock = threading.Lock()
        self._cached: dict[str, tuple[float, object]] = {}

    def __call__(self, url, method="GET", **kwargs):
        with self._lock:
            expires, response = self._cached.get(url, (0.0, None))
        if response is not None and time.monotonic() < expires:
            return response
        response = self._request(url, method=method, **kwargs)
        max_age = re.search(r"max-age=(\d+)", response.headers.get("Cache-Control") or "")
        if response.status == 200 and max_age:
            seconds = min(int(max_age.group(1)), self._MAX_SECONDS)
            with self._lock:
                self._cached[url] = (time.monotonic() + seconds, response)
        return response


_google_request = _CachedKeys(google_requests.Request())

# ID Token 是 JWT:三段 base64url,一兩 KB。樣子不對的不必拿去驗證
_ID_TOKEN = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_MAX_ID_TOKEN_LENGTH = 8192

# 舊版桌面殼送進登入網址的 nonce:16 bytes 亂數的十六進位(32 個字元)。殼
# 沒有留下這個值,登入時也不會送來,所以這種 token 一律不收。這裡留著格式
# 只為了認出「這是舊版 App」,回一句請使用者更新,而不是看不懂的登入失敗:
# 舊版只在開始跑 Stage 前才檢查版本,登入不了就永遠看不到強制更新的提示。
_LEGACY_NONCE = re.compile(r"[0-9a-f]{32}")

DOWNLOAD_PAGE_URL = "https://beethoreven.github.io/zh-cn-to-tw-web/"


class OutdatedClient(Exception):
    """舊版桌面殼的登入(沒有送 nonce 原值)。"""
# 原值是殼產生的短字串(目前 32 個字元);長度上限只是擋掉明顯不是它的輸入
_MAX_RAW_NONCE_LENGTH = 256


def hashed_nonce(raw_nonce: str) -> str:
    """原值的 SHA-256,base64url、不帶「=」:桌面殼放進 Google 登入網址的
    就是這個值,Google 會原樣放進 ID Token 的 nonce 欄位。"""
    digest = hashlib.sha256(raw_nonce.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def nonce_is_acceptable(token_nonce, raw_nonce) -> bool:
    """
    ID Token 裡的 nonce(token_nonce)跟登入請求送來的原值(raw_nonce)對不對得上。

    桌面殼每次登入產生一個原值,只留在 App 裡;登入網址帶的是原值的
    SHA-256,登入時再把原值跟 ID Token 一起送來。token 裡只看得到雜湊,
    看不到原值,所以光是拿到一個 token(例如從瀏覽器或本機的回呼裡)的人
    湊不出原值,不能拿它來換 session。如果直接比對 token 裡的 nonce,
    擋不住這種情況:token 裡的值誰都讀得到,照抄送來就能通過。

    一定要有原值。舊版桌面殼沒有原值,它們拿到的 token 不收(見
    _LEGACY_NONCE);完全沒有 nonce 的 token 也不收(以前只有已經停用的
    瀏覽器版會這樣)。
    """
    if raw_nonce is not None:
        if not isinstance(raw_nonce, str) or not raw_nonce or len(raw_nonce) > _MAX_RAW_NONCE_LENGTH:
            return False
        if not isinstance(token_nonce, str):
            return False
        # 兩邊都轉成 bytes 再比:compare_digest 收到含非 ASCII 字元的 str
        # 會丟 TypeError,token 裡的 nonce 不保證只有 ASCII
        return hmac.compare_digest(
            token_nonce.encode("utf-8"), hashed_nonce(raw_nonce).encode("ascii")
        )
    return False


def verify_google_id_token(token: str | None, raw_nonce=None):
    """
    驗證 Google ID Token,回傳驗證過的 email(字串);驗證失敗回傳 None。

    raw_nonce 是登入請求一起送來的 nonce 原值,見 nonce_is_acceptable。
    舊版桌面殼的 token(Google 那邊驗證都過,只是沒有原值)拋 OutdatedClient,
    讓呼叫端回一句請使用者更新。
    """
    if not isinstance(token, str) or len(token) > _MAX_ID_TOKEN_LENGTH or not _ID_TOKEN.fullmatch(token):
        return None

    try:
        payload = id_token.verify_oauth2_token(
            token, _google_request, config.GOOGLE_CLIENT_ID
        )
    except ValueError:
        # 格式錯誤、簽章驗證失敗、過期、audience 不符,都會是 ValueError
        return None

    if not payload.get("email_verified"):
        # Google 帳號本身的 email 沒有經過驗證(理論上很少見),不能信任
        return None

    token_nonce = payload.get("nonce")
    if not nonce_is_acceptable(token_nonce, raw_nonce):
        # 只記哪一種情況,不記 token 或 nonce 的內容
        if raw_nonce is None and isinstance(token_nonce, str) and _LEGACY_NONCE.fullmatch(token_nonce):
            print("[auth] 拒絕登入:舊版 App(沒送 nonce 原值)", flush=True)
            raise OutdatedClient()
        reason = "送來的原值對不上" if raw_nonce is not None else "沒送原值"
        print(f"[auth] 拒絕登入:nonce 檢查沒過({reason})", flush=True)
        return None

    return payload.get("email")


def extract_bearer_token(request):
    """
    從 `Authorization: Bearer <token>` header 取出 token 字串;
    header 沒帶或格式不對,回傳 None。
    """
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    return header[len("Bearer "):].strip() or None
