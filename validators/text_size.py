"""一份文字的大小上限，Stage 1、直接上傳、套用範本共用。

後面每一步都要把整份文字放在記憶體裡、切成一行一行處理，用掉的記憶體跟字數、行數
都成正比，而整個後端只有一個行程、512 MB。所以在收進來的時候就擋，不等到處理一半
才用光記憶體、讓所有人的工作一起中斷。"""

from __future__ import annotations

from configs import config

# 段落之間是空一行，所以換行數大約是段落數的兩倍：這是六萬段，每段三十個字就接近
# 字數上限了
MAX_NEWLINES = 120_000


class TextTooLarge(ValueError):
    """訊息會直接顯示給使用者。"""


def check_text_size(text: str) -> None:
    if len(text) > config.MAX_TEXT_CHARS:
        raise TextTooLarge(f"內容太長（{len(text):,} 字，上限 {config.MAX_TEXT_CHARS:,} 字），請分成幾份處理")
    if text.count("\n") > MAX_NEWLINES:
        raise TextTooLarge(f"內容的行數太多（上限 {MAX_NEWLINES:,} 行），請分成幾份處理")
