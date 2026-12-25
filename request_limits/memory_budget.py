"""
很吃記憶體的處理，同時進行的加起來最多用多少。

整個後端只有一個行程，Render 免費方案的記憶體是 512 MB。單獨一份接近上限的內容（整本
書的版面資料、很長的 Word 檔）處理時會用到一兩百 MB，兩三份剛好撞在一起就會用光，所有
人正在跑的工作一起中斷。

不能改成「一次只做一份」：主機只有 0.1 CPU，一份長劇本接行要半分鐘以上，排在後面的人會
等到逾時，而他送來的 OCR 結果是在自己電腦上跑了好幾分鐘才有的。照每份實際需要的量分配，
正常大小的（二三十 MB）可以同時做好幾份，只有真的很大的才要等。

各處的估計值是實測的上限（主機跟開發機同樣是 64 位元的 CPython，物件大小相同）。
"""

from __future__ import annotations

import math
import threading

# 行程本身（含兩家 LLM 的 SDK）實測約 120 MB，留在記憶體裡的已完成工作最多約 50 MB
TOTAL_MB = 250

_changed = threading.Condition()
_in_use = 0


class Busy(RuntimeError):
    """等太久還輪不到。app.py 會轉成 503。"""


class Reservation:
    """佔用中的額度，用 with 或在 finally 呼叫 release()。重複釋放沒有關係。"""

    def __init__(self, mb: int):
        self._mb = mb

    def split(self, mb: float) -> "Reservation":
        """分出一部分變成另一份，交給別的執行緒之後自己釋放。最多分到手上有的量，
        所以不用等。"""
        with _changed:
            part = min(self._mb, math.ceil(mb))
            self._mb -= part
        return Reservation(part)

    def release(self) -> None:
        global _in_use
        with _changed:
            _in_use -= self._mb
            self._mb = 0
            _changed.notify_all()

    def __enter__(self) -> "Reservation":
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def reserve(mb: float, wait_seconds: float = 60.0) -> Reservation:
    """等到放得下才回傳，等超過 wait_seconds 拋 Busy。估得比總量還大的，等到只剩自己
    就開始。"""
    global _in_use
    need = min(TOTAL_MB, math.ceil(mb))
    with _changed:
        if not _changed.wait_for(lambda: _in_use + need <= TOTAL_MB, timeout=wait_seconds):
            raise Busy("伺服器正在處理其他檔案，請稍後再試")
        _in_use += need
    return Reservation(need)


def text_mb(text: str) -> float:
    """對一份文字套用範本、或匯出成 Word，大約要用多少。實測每個字 15～50 bytes（越短
    的文字平均越高），匯出時每行另外 0.7 KB。"""
    return 10 + len(text) * 50 / 1e6 + text.count("\n") * 0.7 / 1e3
