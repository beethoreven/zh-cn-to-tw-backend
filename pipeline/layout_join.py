"""Stage 1 依 PDF 版面接行：刪掉頁首、頁尾、頁碼，把 OCR 的一行一行接回段落，
PDF 上的空行照留。純程式、不呼叫 LLM。

為什麼不用 LLM 做：2026-12 查「莉莉 庄严的男人」順序錯亂時發現，LLM 前置處理
會整段刪掉原文、把段落搬到別的地方（那份少了 4 段、搬了 1 段），長度比例的檢查
抓不到。改成看 OCR 每一行在頁面上的位置來判斷，9 本書實測（以 PDF 原圖為準，
只算「接起來／換段」）每一本都 ≥ LLM 與人工修過的完成稿，刪掉的行沒有一行是
內文。實驗資料與量法見 meta repo 的 Stage 1 改程式判斷紀錄（I:\\DevTools\\
build-temp\\pdf-order）。

輸入是每一頁的版面（用戶端的本機 OCR 給的）：
    {"w", "h", "pdf_page"(可省), "half"("left"/"right"/None，可省),
     "lines": [{"text", "left", "right", "y", "height",
                "ink_left"(可省), "ink_right"(可省)}]}
left/right 是這一行 OCR 框的左右緣，y 是框的垂直中心，height 是框高，單位都是
那一頁圖片的像素。ink_left/ink_right 是實際墨跡的左右緣（框常常沒包到行尾的
「……」「——」）；10.15 的 Tesseract 沒有這兩個，就用框，實測準確度幾乎一樣。

判斷的順序：
0. 每一頁的行先排成由上而下、同一列由左而右。RapidOCR 給的本來就是這個順序；
   10.15 的 Tesseract 在翻拍歪斜的頁面會把一行切成兩段、右半段排在前面，或把行尾
   幾個字排到好幾行之後（9 本實測：RapidOCR 只有一頁封面的直排大字換了順序、接行
   結果完全不變；Tesseract 每本都一樣或變好）。
1. 頁首頁尾：頁面最上 8%、最下 8% 的行，文字（去掉數字）在 3 頁以上、而且 30%
   以上的頁重複出現；OCR 認壞的頁首（字幾乎都依序出現在某個頁首裡、位置也一樣）；
   多頁同一位置的直排字、大字（書名題字、logo）。
2. 頁碼：上下 8% 裡像頁碼的字（「12」「第 12 頁」「-12-」），或是不到 3 個字、
   沒有中文、單獨一行或很小或置中的。
3. 同一列被 OCR 切成兩個框的（破折號、空格會切開）先併成一列。輸出時中間空了
   半個字以上的補一個空格，貼在一起的直接接上。
4. 每一頁量出版心（左右緣）、一個字多寬、行距、寫滿一行幾個字，再看每一對相鄰的行：
   行距大於 1.6 倍是空行；大字標題、置中的行、首行縮排的行另起一段；上一行沒寫滿
   就換段；寫滿而且不是句末標點就接起來；句末標點結尾又寫滿的，看這本書段首有沒有
   縮排決定。

每一個刪除、每一處換行的判斷都寫進 record（含量到的數字），結果不對時查得到
是哪一個數字、哪一條規則造成的。
"""

from __future__ import annotations

import collections
import difflib
import re
import statistics
from dataclasses import dataclass, field
from typing import Callable

# 句末標點：OCR 常把「……」認成「····」「......」
FINAL_PUNCT = re.compile(r"[。！？!?…“”「」『』\"'‘’]\s*$|[.·・．]{2,}\s*$|\.\s*$")
PAGE_NO = re.compile(
    r"^[\s\-—–~·.]*(第\s*)?[0-9０-９]{1,4}(\s*[頁页])?([/／][0-9]{1,4})?[\s\-—–~·.]*$|^[Pp]\.?\s*\d{1,4}$"
)
CJK = re.compile(r"[\u3400-\u9fff]")
# 字形畫在格子左半邊的標點：行尾是這些時，墨跡右緣比格子右緣少半格
LEFT_GLYPH = set("，。、；：”’」』）》〉,.;:)")
CLOSE_Q = re.compile(r"[”」』\"]\s*$")
OPEN_Q = re.compile(r"^\s*[“「『\"]")

TOP_BAND = 0.08  # 頁面最上面這個比例內的行才可能是頁首
BOTTOM_BAND = 0.92  # 頁面這個比例以下的行才可能是頁尾、頁碼
HEADER_MIN_PAGES = 0.3  # 頁首至少要在這個比例的頁出現（而且至少 3 頁）
HEADER_SIM = 0.7  # 兩頁的頁首文字相似到這個程度算同一個
FULL_TOL = 0.9  # 差不到這麼多格算寫滿
FROM_LEFT = 3.5  # 從版心左緣起這麼多格以內開始的行，才可能是寫滿的折行（段首引號、縮排都在內）
BLANK_RATIO = 1.6  # 行距超過這一頁一般行距的這個倍數算空行
INDENT_MIN = 1.2  # 比左緣內縮這麼多格算首行縮排
LAYOUT_TOL = 2.0  # 不是句末標點時，差這麼多格以內都算排版造成的折行（避頭尾、標點擠壓）

LABELS = {"JOIN": "接起來", "BREAK": "換段", "BLANK": "換段空一行", "ROW": "同一列", "ROW_TIGHT": "同一列"}


def em(text: str) -> float:
    """這行佔幾格：中文字、標點（OCR 常把全形標點認成半形）、引號都算一格，英文
    字母、數字、空白算半格，連續的點號（OCR 把「……」認成「......」）三個算一格。"""
    t = re.sub(r"[.·．・]{2,}", lambda m: "…" * -(-len(m.group()) // 3), text.strip())
    return sum(0.5 if (c.isascii() and (c.isalnum() or c == " ")) else 1.0 for c in t)


def _norm(s: str) -> str:
    return re.sub(r"[\W_]", "", s)


def _ink_right(line: dict) -> float:
    # 墨跡補的是 OCR 框沒框到的行尾「……」「——」，最多補 3 個字；再遠的是頁首橫線、圖框這類線條
    return min(line.get("ink_right", line["right"]), line["right"] + 3 * line["height"])


def _ink_left(line: dict) -> float:
    return max(line.get("ink_left", line["left"]), line["left"] - 3 * line["height"])


def reading_order(lines: list[dict]) -> list[dict]:
    """一頁的行排成由上而下、同一列由左而右。

    先照垂直中心排，再把同一列裡左右顛倒的相鄰兩段對調。同一列裡左右重疊的
    （OCR 重複框到的字、碎片）照 OCR 原本的順序。對調只在「後一段的左緣比前一段
    更左」時發生，每次都少一組左右顛倒，一定會停；保險起見最多跑行數那麼多輪，
    還沒排好就照 OCR 原本的順序。"""
    n = len(lines)
    if n < 2:
        return list(lines)
    H = statistics.median([l["height"] for l in lines])
    orig = {id(l): i for i, l in enumerate(lines)}

    def should_swap(a, b):
        if abs(a["y"] - b["y"]) >= 0.5 * max(H, min(a["height"], b["height"])):
            return False  # 不同列
        if b["left"] < a["left"] and b["right"] <= a["left"] + 0.5 * H:
            return True  # b 整段在 a 左邊
        if a["left"] < b["left"] and a["right"] <= b["left"] + 0.5 * H:
            return False  # a 整段在 b 左邊
        return orig[id(b)] < orig[id(a)]

    out = sorted(lines, key=lambda l: l["y"])
    for _ in range(n):
        changed = False
        for i in range(n - 1):
            if should_swap(out[i], out[i + 1]):
                out[i], out[i + 1] = out[i + 1], out[i]
                changed = True
        if not changed:
            return out
    return list(lines)


@dataclass
class JoinResult:
    paragraphs: list[str]  # 一段一個字串；空字串是 PDF 上的空行
    record: list[str]  # 分段紀錄：每一個刪除、每一處換行的判斷與理由
    removed: collections.Counter = field(default_factory=collections.Counter)  # 刪除原因 -> 行數
    decisions: collections.Counter = field(default_factory=collections.Counter)  # 接起來／換段… -> 處數
    headers: list[str] = field(default_factory=list)  # 認出來的頁首頁尾文字


def page_label(page: dict, index: int) -> str:
    """紀錄裡怎麼稱呼這一頁：用戶端有給原始 PDF 頁碼就用（封面拿掉、切割左右頁時，
    輸出的第幾頁跟 PDF 頁碼對不上），沒有就用第幾頁。"""
    pdf_page = page.get("pdf_page")
    if not pdf_page:
        return f"第 {index + 1} 頁"
    half = {"left": "左半", "right": "右半"}.get(page.get("half") or "", "")
    return f"PDF 第 {pdf_page} 頁{half}"


def join_layout(pages: list[dict], snippet: Callable[[str], str] = lambda s: s) -> JoinResult:
    """pages 的格式見模組說明。snippet 用來轉換紀錄裡引用的 OCR 片段（呼叫端傳
    簡轉繁進來，使用者拿紀錄去繁體的結果裡找得到位置）；判斷本身只看 OCR 原文，
    簡轉繁的詞彙轉換會改變字數。"""
    record: list[str] = []
    labels = [page_label(p, i) for i, p in enumerate(pages)]

    # ---------- 0. 閱讀順序 ----------
    ordered = []
    for pi, p in enumerate(pages):
        lines = reading_order(p["lines"])
        moved = [l for i, l in enumerate(lines) if l is not p["lines"][i]]
        if moved:
            shown = "、".join(f"「{snippet(l['text'][:12])}」" for l in moved[:3])
            record.append(f"[{labels[pi]}] 照位置調整 OCR 給的順序（{len(moved)} 行）：{shown}{'…' if len(moved) > 3 else ''}")
        ordered.append(dict(p, lines=lines))
    pages = ordered
    all_lines = [l for p in pages for l in p["lines"]]
    if not all_lines:
        return JoinResult([], ["整份文件沒有辨識到任何文字"])

    # ---------- 1. 頁首頁尾、頁碼 ----------
    def band(p, l):
        if l["y"] < p["h"] * TOP_BAND:
            return "top"
        if l["y"] > p["h"] * BOTTOM_BAND:
            return "bottom"
        return None

    Hd = statistics.median([l["height"] for l in all_lines])
    # 頁首頁尾帶裡同一列的碎片先併起來（「Lily｜墨白作品」常被 OCR 切成兩個框）
    band_rows = []  # (page, [lines])
    for pi, p in enumerate(pages):
        cur = None
        for l in p["lines"]:
            if not band(p, l):
                cur = None
                continue
            if cur and abs(l["y"] - cur[1][-1]["y"]) < 0.5 * Hd and l["left"] > cur[1][-1]["right"] - Hd:
                cur[1].append(l)
            else:
                cur = (pi, [l])
                band_rows.append(cur)
    cands = [(pi, ls, re.sub(r"[0-9０-９]", "", _norm("".join(l["text"] for l in ls))).lower()) for pi, ls in band_rows]
    clusters = []  # [代表文字, {頁}, [(頁, 行們)]]
    for pi, ls, key in cands:
        if not key:
            continue
        for c in clusters:
            if difflib.SequenceMatcher(None, key, c[0]).ratio() >= HEADER_SIM:
                c[1].add(pi)
                c[2].append((pi, ls))
                break
        else:
            clusters.append([key, {pi}, [(pi, ls)]])
    need = max(3, HEADER_MIN_PAGES * len(pages))
    heads = [c for c in clusters if len(c[1]) >= need]
    repeat_ids = {id(l) for c in heads for _, ls in c[2] for l in ls}
    # OCR 認壞的頁首（「Tve diseasu」）：字幾乎都依序出現在某個頁首裡、位置也跟那個頁首一樣（高度、左右）
    garbled_ids = set()
    for c in heads:
        ys = [ls[0]["y"] / pages[pi]["h"] for pi, ls in c[2]]
        xmid = statistics.median([((ls[0]["left"] + ls[-1]["right"]) / 2) / pages[pi]["w"] for pi, ls in c[2]])
        for pi, ls, key in cands:
            if len(key) < 3 or id(ls[0]) in repeat_ids:
                continue
            got = sum(m.size for m in difflib.SequenceMatcher(None, key, c[0]).get_matching_blocks())
            y = ls[0]["y"] / pages[pi]["h"]
            x = ((ls[0]["left"] + ls[-1]["right"]) / 2) / pages[pi]["w"]
            if got >= 0.7 * len(key) and min(ys) - 0.01 <= y <= max(ys) + 0.01 and abs(x - xmid) < 0.1:
                garbled_ids.update(id(l) for l in ls)
    # 頁首的直排題字、logo：框上緣或下緣碰到頁首頁尾帶、又瘦又高或比內文高三倍，多頁同一個位置
    deco = [
        (pi, l)
        for pi, p in enumerate(pages)
        for l in p["lines"]
        if (l["y"] - l["height"] / 2 < p["h"] * TOP_BAND or l["y"] + l["height"] / 2 > p["h"] * BOTTOM_BAND)
        and (l["height"] >= 1.5 * (l["right"] - l["left"]) or l["height"] >= 3 * Hd)
    ]
    deco_ids = set()
    for pi, l in deco:
        cx = (l["left"] + l["right"]) / 2
        if len({pj for pj, o in deco if abs((o["left"] + o["right"]) / 2 - cx) < 3 * Hd}) >= 3:
            deco_ids.add(id(l))
    # 同一個位置已經確定是裝飾，那裡其他比內文高一倍以上的碎片也是（logo 被 OCR 拆成兩段）
    spots = [(o["left"] + o["right"]) / 2 for _, o in deco if id(o) in deco_ids]
    for p in pages:
        for l in p["lines"]:
            if (id(l) not in deco_ids and band(p, l) and l["height"] >= 2 * Hd
                    and any(abs((l["left"] + l["right"]) / 2 - c) < 3 * Hd for c in spots)):
                deco_ids.add(id(l))

    def isolated(p, l):
        others = [o["y"] for o in p["lines"] if o is not l]
        return not others or min(abs(o - l["y"]) for o in others) > 3 * Hd

    removed = collections.Counter()
    body = []  # [(頁, 行)]，依閱讀順序
    for pi, p in enumerate(pages):
        for l in p["lines"]:
            text = l["text"].strip()
            why = None
            if id(l) in repeat_ids:
                why = "頁首頁尾"
            elif id(l) in garbled_ids:
                why = "頁首頁尾（OCR 認壞）"
            elif id(l) in deco_ids:
                why = "頁首裝飾（直排／大字，多頁同位置）"
            elif band(p, l) and PAGE_NO.match(text):
                why = "頁碼"
            elif band(p, l) and 0 < len(_norm(text)) <= 3 and not CJK.search(text) and (
                isolated(p, l) or l["height"] < 0.75 * Hd or abs((l["left"] + l["right"]) / 2 - p["w"] / 2) < 0.04 * p["w"]
            ):
                why = "頁碼（位置）"
            if why:
                removed[why] += 1
                record.append(f"[{labels[pi]}] 刪除（{why}）：{snippet(l['text'])}")
            else:
                body.append((pi, l))
    if not body:
        return JoinResult([], record + ["刪掉頁首頁尾與頁碼之後沒有內文"], removed, collections.Counter(), [c[0] for c in heads])

    # ---------- 2. 合併同一列的碎片（破折號、空格會把一行切成兩個框）----------
    H = statistics.median([l["height"] for _, l in body])
    rows, row_of = [], []  # rows: (頁, 合併後的行, [body 索引])；row_of: body 索引 -> rows 索引
    for i, (pi, l) in enumerate(body):
        if rows and rows[-1][0] == pi:
            last = body[rows[-1][2][-1]][1]
            if abs(l["y"] - last["y"]) < 0.5 * H and l["left"] > last["right"] - H:
                r = rows[-1][1]
                r.update(text=r["text"] + l["text"], right=l["right"], ink_right=l.get("ink_right", l["right"]),
                         height=max(r["height"], l["height"]))
                rows[-1][2].append(i)
                row_of.append(len(rows) - 1)
                continue
        rows.append((pi, dict(l), [i]))
        row_of.append(len(rows) - 1)

    # ---------- 3. 版心、字寬、行距 ----------
    per_page = collections.defaultdict(list)
    for pi, l, _ in rows:
        per_page[pi].append(l)

    # 一個字多寬（像素）：寫了 8 個字以上的行，墨跡寬÷字數 的中位數。量縮排、差幾個字都用這個單位
    def unit_of(ls):
        v = [(_ink_right(l) - _ink_left(l)) / em(l["text"]) for l in ls if em(l["text"]) >= 8]
        return statistics.median(v) if len(v) >= 3 else None

    U = {pi: unit_of(ls) for pi, ls in per_page.items()}
    Udoc = statistics.median([v for v in U.values() if v] or [H])
    for pi in U:
        if not U[pi] or abs(U[pi] - Udoc) > 0.4 * Udoc:
            U[pi] = Udoc

    def edge(values, want_max):
        """找「至少兩行對齊」的邊：右緣取最靠右的那一群，左緣取最靠左的那一群。回傳 (位置, 幾行)。"""
        vals = sorted(values, reverse=want_max)
        for v in vals:
            grp = [x for x in vals if abs(x - v) <= 0.6 * H]
            if len(grp) >= 2:
                return statistics.median(grp), len(grp)
        return None, 0

    edges = {pi: (edge([_ink_left(l) for l in ls], False), edge([_ink_right(l) for l in ls], True)) for pi, ls in per_page.items()}
    # 同奇偶頁的版心大致相同（左右頁的裝訂邊不同），先取同奇偶頁的中位數當基準
    prior = {}
    for par in (0, 1):
        Ls = [e[0][0] for pi, e in edges.items() if pi % 2 == par and e[0][0] is not None]
        Rs = [e[1][0] for pi, e in edges.items() if pi % 2 == par and e[1][0] is not None]
        if Ls and Rs:
            prior[par] = (statistics.median(Ls), statistics.median(Rs))
    if not prior:
        prior[0] = (min(_ink_left(l) for _, l in body), max(_ink_right(l) for _, l in body))
    col = {}
    for pi, ((lv, ln), (rv, rn)) in edges.items():
        Lp, Rp = prior.get(pi % 2) or next(iter(prior.values()))
        dxl = lv - Lp if lv is not None else None
        dxr = rv - Rp if rv is not None else None
        # 整頁掃歪、平移時左右緣一起動；兩邊對不上時，信對齊行數多的那一邊
        if dxl is not None and dxr is not None and abs(dxl - dxr) <= 0.8 * H:
            dx = (dxl + dxr) / 2
        elif dxl is not None and (dxr is None or ln > rn or (ln == rn and abs(dxl) < abs(dxr))):
            dx = dxl
        elif dxr is not None:
            dx = dxr
        else:
            dx = 0
        col[pi] = (Lp + dx, Rp + dx)
    # 整頁都是縮排段首時，對齊的那一群其實是縮排；有比它更靠左 1～3 格的行，那才是左緣
    for pi, ls in per_page.items():
        L0, R0 = col[pi]
        further = [_ink_left(l) for l in ls if L0 - 3 * U[pi] <= _ink_left(l) <= L0 - 0.8 * U[pi] and em(l["text"]) >= 4]
        if further:
            col[pi] = (statistics.median(further), R0)
    # 整頁置中排版（尾聲、詩句）：大部分行的中心對齊版心中線、左右都留白。這種頁不能用對齊行找邊，
    # 直接用同奇偶頁的版心，行寬接近版心寬就算寫滿（置中的長句折行）
    centered_page = set()
    for pi, ls in per_page.items():
        Lp, Rp = prior.get(pi % 2) or next(iter(prior.values()))
        mid = (Lp + Rp) / 2
        cen = [l for l in ls if abs((_ink_left(l) + _ink_right(l)) / 2 - mid) < 1.0 * H and _ink_left(l) > Lp + H]
        if len(ls) >= 3 and len(cen) >= 0.6 * len(ls):
            centered_page.add(pi)
            col[pi] = (Lp, Rp)
    pairs = [(pa, a, pb, b) for (pa, a, _), (pb, b, _) in zip(rows, rows[1:])]
    dys = [b["y"] - a["y"] for pa, a, pb, b in pairs if pa == pb and 0.8 * H < b["y"] - a["y"] < 3 * H]
    pitch = statistics.median(dys) if dys else 2 * H
    page_pitch = {}
    for pi, ls in per_page.items():
        d = [b["y"] - a["y"] for a, b in zip(ls, ls[1:]) if 0.8 * H < b["y"] - a["y"] < 3 * H]
        page_pitch[pi] = statistics.median(d) if len(d) >= 4 else pitch

    def geo_short(pi, l):
        """量的：墨跡右緣離版心右緣差幾格（行尾標點畫在格子左半邊，扣掉那半格）。"""
        g = (col[pi][1] - _ink_right(l)) / U[pi]
        last = l["text"].strip()[-1:]
        return g - (0.5 if last in LEFT_GLYPH else 0.25 if last in "！？!?" else 0)

    # 掃描歪斜、翻拍彎曲時同一頁上下的左緣不一樣。最可靠的左緣證據是「一定是折行」的行：
    # 上一行寫滿、又不是句末標點結尾，這一行就是同一段的下一行，它的左緣就是那裡的頁邊。
    # 每一行的左緣用離它最近的兩個這種行；附近沒有，才用前後各 4 行靠左那些行的中位數
    local_left = {}
    for pi, ls in per_page.items():
        L0 = col[pi][0]
        u = U[pi]
        anchors = []
        for prev, l in zip(ls, ls[1:]):
            if (0.8 * H < l["y"] - prev["y"] < 1.6 * page_pitch[pi] and geo_short(pi, prev) <= 0.6
                    and not FINAL_PUNCT.search(prev["text"].strip()) and L0 - 1.5 * u <= _ink_left(l) <= L0 + 2.0 * u):
                anchors.append((l["y"], _ink_left(l)))
        for k, l in enumerate(ls):
            near = sorted(anchors, key=lambda a: abs(a[0] - l["y"]))[:2]
            near = [a for a in near if abs(a[0] - l["y"]) < 8 * page_pitch[pi]]
            if near:
                local_left[id(l)] = statistics.median([a[1] for a in near])
                continue
            win = [_ink_left(o) for o in ls[max(0, k - 4):k + 5] if L0 - 1.0 * u <= _ink_left(o) <= L0 + 0.8 * u]
            local_left[id(l)] = statistics.median(win) if win else L0

    def left_of(pi, l):
        return local_left.get(id(l), col[pi][0])

    def indent(pi, l):
        return (_ink_left(l) - left_of(pi, l)) / U[pi]

    # 每頁「寫滿一行是幾格」：沒縮排、量起來寫滿的那些行（折行的中間行）的字數，取最常出現的值
    # （一樣多取大的；差一個字的段尾行、OCR 漏字都只會讓數字變小）
    def full_chars(ls, pi):
        vals = [em(l["text"]) for l in ls if geo_short(pi, l) <= 1.0 and abs(indent(pi, l)) < 0.5]
        if len(vals) < 3:  # 幾乎每段都只有一行的書：改用寫滿行的「字數＋縮排」
            vals = [round(em(l["text"]) + max(0.0, indent(pi, l))) for l in ls if geo_short(pi, l) <= 1.0 and indent(pi, l) <= 3.5]
        if len(vals) < 3:
            return None
        return max(collections.Counter(vals).items(), key=lambda kv: (kv[1], kv[0]))[0]

    Np = {pi: full_chars(ls, pi) for pi, ls in per_page.items()}
    known = [v for v in Np.values() if v]
    Ndoc = statistics.median(known) if known else None
    for pi in Np:
        if Np[pi] is None or (Ndoc and abs(Np[pi] - Ndoc) > 3):
            Np[pi] = Ndoc

    def char_short(pi, l):
        """數的：這行能放的格數（每行格數 − 縮排）減掉字數。左右對齊的折行剛好放滿，縮排不是
        整數格時會差不到一格（不到 0.6 格是量測誤差）；段尾行至少差一格。"""
        if not Np.get(pi):
            return None
        ind = indent(pi, l)
        return Np[pi] - (ind if ind >= 0.6 else 0.0) - em(l["text"])

    def shortfalls(pi, l):
        """(寬鬆, 嚴格)：量的跟數的取小的、取大的。"""
        if pi in centered_page:
            w = ((col[pi][1] - col[pi][0]) - (_ink_right(l) - _ink_left(l))) / U[pi] - 1.1
            return w, w
        g, c = geo_short(pi, l), char_short(pi, l)
        if c is None:
            return g, g
        return min(g, c), max(g, c)

    def starts_left(pi, l):
        return pi in centered_page or _ink_left(l) <= left_of(pi, l) + U[pi] * FROM_LEFT

    def is_full(pi, l):
        return shortfalls(pi, l)[0] <= FULL_TOL and starts_left(pi, l)

    def is_centered(pi, l):
        mid = (col[pi][0] + col[pi][1]) / 2
        return abs((_ink_left(l) + _ink_right(l)) / 2 - mid) < 1.5 * U[pi] and _ink_left(l) > left_of(pi, l) + 2.5 * U[pi]

    # 標題：字又高又寬（字級比內文大），不跟上下行接（翻拍彎掉的內文行只會變高、字不會變寬）
    def heading(pi, l):
        e = em(l["text"])
        return e >= 2 and l["height"] >= 1.5 * H and (_ink_right(l) - _ink_left(l)) / e >= 1.4 * U[pi]

    # ---------- 4. 這本書的段落是不是首行縮排 ----------
    # 看「上一行沒寫滿」（一定是段尾）的下一行：六成以上有縮排，就是首行縮排的書。
    # 段首不縮排的書，句末標點又剛好寫滿的行只能當段尾（看不出是不是折行）
    starts = [
        indent(pb, b) for pa, a, pb, b in pairs
        if pa == pb and not is_full(pa, a) and b["y"] - a["y"] < page_pitch[pa] * 1.3 and b["y"] > a["y"] + 0.5 * H
        and not is_centered(pb, b)
    ]
    indent_style = len(starts) >= 5 and sum(1 for s in starts if s >= INDENT_MIN) >= 0.6 * len(starts)

    # ---------- 5. 每一對相鄰的行 ----------
    decisions = []
    counts = collections.Counter()

    def dec(i, kind, why):
        decisions.append(kind)
        counts[LABELS[kind]] += 1
        pa = body[i][0]
        a_text, b_text = body[i][1]["text"].strip(), body[i + 1][1]["text"].strip()
        record.append(f"[{labels[pa]}] {LABELS[kind]}　「…{snippet(a_text[-10:])}」⏎「{snippet(b_text[:6])}…」　{why}")

    for i in range(len(body) - 1):
        if row_of[i] == row_of[i + 1]:
            # 中間空了半個字以上（破折號、空格沒認到）補一個空格標出來；貼在一起的是
            # 歪斜的一行被切開（10.15 Tesseract），直接接上
            gap = (body[i + 1][1]["left"] - body[i][1]["right"]) / U[body[i][0]]
            if gap >= 0.5:
                dec(i, "ROW", f"同一列被 OCR 切成兩段，中間空了 {gap:.1f} 格，補一個空格")
            else:
                dec(i, "ROW_TIGHT", f"同一列被 OCR 切成兩段，中間空 {gap:.1f} 格，直接接上")
            continue
        pa, a, _ = rows[row_of[i]]
        pb, b, _ = rows[row_of[i + 1]]
        lo, hi = shortfalls(pa, a)
        left_ok = starts_left(pa, a)
        tail = a["text"].strip()
        soft = not FINAL_PUNCT.search(tail)  # 沒有標點，或是逗號、頓號、分號、冒號、破折號
        geo = (f"差{lo:.1f}~{hi:.1f}格（版心{col[pa][0]:.0f}-{col[pa][1]:.0f} 左緣{left_of(pa, a):.0f} "
               f"墨跡{_ink_left(a):.0f}-{_ink_right(a):.0f} 每行{Np.get(pa) or 0:.0f}格）")
        b_cen = pb == pa and (pb in centered_page or is_centered(pb, b))
        b_ind = indent_style and not b_cen and indent(pb, b) >= INDENT_MIN
        head = heading(pa, a) or heading(pb, b)
        if pa == pb and b["y"] - a["y"] > page_pitch[pa] * BLANK_RATIO:
            gap = f"行距{(b['y'] - a['y']) / page_pitch[pa]:.1f}倍"
            if soft and lo <= FULL_TOL and left_ok and not head:
                dec(i, "JOIN", f"{gap}但上一行寫滿、不是句末標點 {geo}")
            else:
                dec(i, "BLANK", gap)
            continue
        if head:
            dec(i, "BREAK", f"{'上' if heading(pa, a) else '下'}一行是大字標題 {geo}")
            continue
        if b_cen:
            if soft and lo <= LAYOUT_TOL and left_ok:
                dec(i, "JOIN", f"下一行置中，上一行寫滿、不是句末標點（置中段落折行） {geo}")
            else:
                dec(i, "BREAK", f"下一行置中 {geo}")
            continue
        if b_ind and lo <= LAYOUT_TOL:
            dec(i, "BREAK", f"下一行縮排{indent(pb, b):.1f}格 {geo}")
            continue
        if CLOSE_Q.search(tail) and OPEN_Q.search(b["text"]):
            dec(i, "BREAK", f"上一行引號結束、下一行引號開始 {geo}")
            continue
        if soft:
            # 逗號、沒標點結尾：差一兩格多半是排版（避頭尾、標點擠壓）造成的折行
            if lo <= LAYOUT_TOL and left_ok:
                dec(i, "JOIN", f"不是句末標點，差不到{LAYOUT_TOL:.0f}格 {geo}")
            else:
                dec(i, "BREAK", f"沒寫滿 {geo}")
            continue
        # 句末標點結尾：量的跟數的都說寫滿才算折行；墨跡已經碰到版心右緣就一定是寫滿（OCR 漏認行尾的字）
        at_edge = pa not in centered_page and _ink_right(a) >= col[pa][1]
        if not ((hi <= FULL_TOL or at_edge) and left_ok):
            dec(i, "BREAK", f"句末標點、沒寫滿 {geo}")
        elif not indent_style:
            dec(i, "BREAK", f"寫滿但句末標點（這本段首不縮排） {geo}")
        else:
            dec(i, "JOIN", f"寫滿、下一行沒縮排{indent(pb, b):.1f}格 {geo}")

    record.insert(0, (
        f"版面：內文字高 {H:.0f}、行距 {pitch:.0f}（像素）；段首{'有' if indent_style else '不'}縮排"
        f"（段尾後的 {len(starts)} 行裡有 {sum(1 for s in starts if s >= INDENT_MIN)} 行縮排）；"
        f"置中排版的頁：{', '.join(labels[pi] for pi in sorted(centered_page)) or '無'}；"
        f"認出來的頁首頁尾：{'、'.join(c[0] for c in heads) or '無'}"
    ))
    return JoinResult(_render(body, decisions), record, removed, counts, [c[0] for c in heads])


def _render(body, decisions) -> list[str]:
    """組成段落：一段一個字串，空行是空字串。"""
    out, cur = [], body[0][1]["text"].strip()
    for (_, l), d in zip(body[1:], decisions):
        text = l["text"].strip()
        if d in ("JOIN", "ROW_TIGHT"):
            cur += text
        elif d == "ROW":
            cur += " " + text
        else:
            out.append(cur)
            if d == "BLANK":
                out.append("")
            cur = text
    out.append(cur)
    return out
