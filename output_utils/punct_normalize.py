"""Stage 1 依版面接行之後的標點整理：半形轉全形、刪節號、引號一律「」『』。純程式。

原本是 LLM 前置處理在做（見 llm_utils/prompts.py 的第 3 條），Stage 1 改成程式
接行之後改在這裡做。每一段各自處理（段落之間不互相影響），改了什麼、哪裡還有
問題，都回傳給呼叫端寫進分段紀錄。

- 半形標點：跟 Stage 2 同一支（pattern.engine.to_fullwidth_punct），轉法才一致。
- 刪節號：OCR 常把「……」認成「····」「......」「·…·…」，兩個以上的點類符號連在
  一起就換成「……」（全部都是「。」的不動，那可能真的是句號）。
- 引號：OCR 認的方向很不可靠（“ ” 常認反，” 也常認成 ’），所以雙引號不看方向，
  每一段裡依出現順序一開一關換成「」；單引號在雙引號裡面換成『』，整段沒有雙引號
  時當成雙引號。用 7 本書的完成稿比過，這樣比相信 OCR 的方向準。
- 補結尾引號：OCR 很常漏掉行尾的「”」。一段開了引號沒關、段尾是句末標點、下一段
  又不是引號開頭（不是跨段的引語），就在段尾補「」」。每一處都寫進紀錄。
- 補完還是不成對的段落只記錄、不猜，留給 Stage 3 校對或人工處理。
"""

from __future__ import annotations

import re

from pattern.engine import to_fullwidth_punct

DOUBLE_QUOTES = "“”\"＂〝〞「」"
SINGLE_QUOTES = "‘’＇『』"
_ELLIPSIS = re.compile(r"[.．。·・…]{2,}")
_SENTENCE_END = re.compile(r"[。！？!?…]$")


def _fix_ellipsis(text: str) -> tuple[str, int]:
    count = 0

    def rep(m):
        nonlocal count
        run = m.group(0)
        if set(run) == {"。"} or run == "……":
            return run
        count += 1
        return "……"

    return _ELLIPSIS.sub(rep, text), count


def _is_apostrophe(text: str, i: int) -> bool:
    """英文縮寫的 '（don't、it’s）：夾在兩個英文字母中間，不是引號。"""
    return (
        0 < i < len(text) - 1
        and text[i - 1].isascii() and text[i - 1].isalpha()
        and text[i + 1].isascii() and text[i + 1].isalpha()
    )


def _fix_quotes(text: str) -> tuple[str, bool]:
    """回傳 (整理後的文字, 這段的引號有沒有成對)。"""
    has_double = any(c in DOUBLE_QUOTES for c in text)
    stripped_len = len(text.rstrip())
    out = []
    open_d = open_s = False
    for i, ch in enumerate(text):
        is_d = ch in DOUBLE_QUOTES
        is_s = (ch in SINGLE_QUOTES or ch == "'") and not _is_apostrophe(text, i)
        if is_s and (
            not has_double
            # 雙引號開著、單引號沒開：段尾的、或是緊接在句末標點後面的單引號，是漏認的雙引號結尾
            or (open_d and not open_s and (i == stripped_len - 1 or (i and text[i - 1] in "。！？!?…")))
        ):
            is_d, is_s = True, False
        if is_d:
            out.append("」" if open_d else "「")
            open_d = not open_d
        elif is_s:
            out.append("』" if open_s else "『")
            open_s = not open_s
        else:
            out.append(ch)
    return "".join(out), not (open_d or open_s)


def _quote_depth(text: str) -> int:
    depth = 0
    for c in text:
        if c == "「":
            depth += 1
        elif c == "」":
            depth = max(0, depth - 1)
    return depth


def normalize_paragraphs(paragraphs: list[str]) -> tuple[list[str], list[str], dict]:
    """paragraphs：一段一個字串，空字串是空行（照留）。
    回傳 (整理後的段落, 紀錄, 統計)。紀錄只寫補了引號、還是不成對的段落。"""
    out = []
    unbalanced = []
    for p in paragraphs:
        if not p:
            out.append(p)
            continue
        p = to_fullwidth_punct(p)
        p, _ = _fix_ellipsis(p)
        p, ok = _fix_quotes(p)
        out.append(p)
        unbalanced.append(not ok)

    notes = []
    stats = {"補結尾引號": 0, "引號不成對": 0}
    idx = 0
    for i, p in enumerate(out):
        if not p:
            continue
        bad = unbalanced[idx]
        idx += 1
        if not bad:
            continue
        nxt = next((q for q in out[i + 1:] if q), "")
        if _quote_depth(p) == 1 and not nxt.startswith("「") and _SENTENCE_END.search(p):
            out[i] = p + "」"
            stats["補結尾引號"] += 1
            notes.append(f"補結尾引號：「…{p[-12:]}」」")
        elif not nxt.startswith("「") or _quote_depth(p) != 1:
            # 跨段的引語（這段開著、下一段又是「開頭）是正常寫法，不記
            stats["引號不成對"] += 1
            notes.append(f"引號不成對（留給校對）：{p[:20]}…")
    return out, notes, stats
