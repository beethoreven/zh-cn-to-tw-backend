"""Stage 2「套用範本修改」的套用邏輯：純程式、確定性，不呼叫任何 LLM。

處理順序固定，每一行（以 \\n 分隔）各自處理：

1. 半形標點轉全形（template.PUNCT_MAP 那七個）。逗號、冒號夾在兩個數字
   中間的不轉（1,000、12:30 這種）。這一步原本是 Stage 3 校對的 LLM 前置
   處理在做，2.0 起改成在這裡用程式做掉，LLM 少一件事。英文句子裡的標點
   也照轉，這是刻意的：轉錯了一次取代就能轉回去，不值得為英文另外寫判斷
   規則（使用者 2026-10-15 確認）。
2. 套用範本規則（template.compile_rules 編好的 regex，單趟、長的優先）。

半形空格刻意一律不動：劇本裡常有英文，空格很常見，刪錯幾乎救不回來；
真的要刪的人自己一次全部取代就好，不值得在這裡冒險（使用者 2026-10-15
決定拿掉原本的「刪半形空格」步驟）。

「除了規則改掉的東西，一個字都不能少」是這個功能的底線：除了上面兩種
修改，其他字元（包括空格、換行、空行、定位字元）原樣保留。run() 最後
會自己驗證一次，對不上就直接拋例外，不讓有問題的結果流出去。

段落編號：輸出文字裡「非空白的行」依序編號，跟下載成 docx 之後「有字的
段落」順序一致（PDF 上的空行在 docx 裡是空段落，不編號，見
output_utils/docx_export.py）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from configs import config
from pattern.template import PUNCT_MAP, CompiledTemplate

_DIGIT = re.compile(r"[0-9]")

# 一次套用的工作量上限。範本是使用者自己帶來的，沒有上限的話，一條「一個字換成
# 一萬個字」的規則就能讓結果膨脹到用光記憶體；每一處修改都要記位置、寫進報告，
# 處數太多也一樣。實際的劇本通常只有幾十到幾百處規則修改。
MAX_RULE_HITS = 20_000
MAX_PUNCT_CONVERTED = 300_000
# 比對時間跟「字數 × 規則數」成正比，而且比對一行的期間整個行程都停著等它。預設
# 範本（一百多條）套用在長度剛好到上限的文字上仍然在範圍內。
MAX_CHARS_TIMES_RULES = 300_000_000


class TooMuchWork(ValueError):
    """超過上面的上限，整份不套用。訊息會直接顯示給使用者。"""


@dataclass(slots=True)
class RuleHit:
    source: str
    target: str
    start: int  # 在處理完的這一行裡的位置（替換後）
    end: int


@dataclass(slots=True)
class LineChange:
    line_index: int  # 在整份文字 split("\n") 裡的位置
    para_no: int  # 輸出文字的段落編號（非空行從 1 起算）；處理後變空行的是 0
    original: str
    final: str
    punct_converted: int = 0
    punct_positions: list[int] = field(default_factory=list)  # 在處理完的這一行裡
    rule_hits: list[RuleHit] = field(default_factory=list)


@dataclass
class PatternResult:
    text: str
    changes: list[LineChange]
    paragraphs: list[str]  # 輸出文字的段落（非空行），index 0 = 第 1 段
    rule_counts: dict[str, int]
    punct_converted: int
    punct_counts: dict[str, int]
    skipped_punct: int  # 夾在數字之間而保留的逗號／冒號

    @property
    def rule_hits_total(self) -> int:
        return sum(self.rule_counts.values())


def _convert_punct(line: str, counts: dict[str, int]) -> tuple[str, list[int], int]:
    out = []
    positions = []
    skipped = 0
    for i, ch in enumerate(line):
        if ch in PUNCT_MAP:
            if ch in ",:" and _DIGIT.match(line[i - 1:i]) and _DIGIT.match(line[i + 1:i + 2]):
                skipped += 1
                out.append(ch)
                continue
            out.append(PUNCT_MAP[ch])
            positions.append(i)
            counts[ch] = counts.get(ch, 0) + 1
        else:
            out.append(ch)
    return "".join(out), positions, skipped


def to_fullwidth_punct(line: str) -> str:
    """只做第 1 步（半形標點轉全形），給 Stage 1 依版面接行用，兩邊轉法才會一樣。"""
    return _convert_punct(line, {})[0]


def _apply_rules(
    line: str, compiled: CompiledTemplate, hits_left: int, chars_left: int
) -> tuple[str, list[RuleHit]]:
    """hits_left／chars_left：這份文字還剩多少額度。邊比對邊檢查，超過就停，不等到
    把整行接起來才發現太大。"""
    if compiled.regex is None:
        return line, []
    out = []
    hits = []
    cursor = 0
    out_len = 0
    for match in compiled.regex.finditer(line):
        gap = line[cursor:match.start()]
        out.append(gap)
        out_len += len(gap)
        source = match.group(0)
        target = compiled.targets[source]
        out.append(target)
        hits.append(RuleHit(source, target, out_len, out_len + len(target)))
        out_len += len(target)
        cursor = match.end()
        if len(hits) > hits_left:
            raise TooMuchWork(
                f"這份範本會改到超過 {MAX_RULE_HITS:,} 個地方，請檢查有沒有太短的規則，或把文字分成幾份"
            )
        if out_len > chars_left:
            raise TooMuchWork(f"套用範本之後的內容會超過 {config.MAX_TEXT_CHARS:,} 字，請檢查規則，或把文字分成幾份")
    out.append(line[cursor:])
    return "".join(out), hits


def punct_mb(text: str) -> float:
    """轉換半形標點另外要用多少記憶體（MB）：每一個都要記位置、在報告裡標出來，實測
    0.32 KB。"""
    return min(sum(text.count(ch) for ch in PUNCT_MAP), MAX_PUNCT_CONVERTED) * 0.32 / 1e3


def run(text: str, compiled: CompiledTemplate) -> PatternResult:
    """超過工作量上限（見檔案開頭）拋 TooMuchWork。"""
    if len(text) * len(compiled.rules) > MAX_CHARS_TIMES_RULES:
        raise TooMuchWork("範本規則太多、文字又太長，沒辦法一次處理，請減少規則或把文字分成幾份")
    rule_counts = {rule.source: 0 for rule in compiled.rules}
    punct_counts: dict[str, int] = {}
    lines = text.split("\n")
    finals = []
    changes = []
    total_punct = skipped_punct = 0
    hits_left, chars_left = MAX_RULE_HITS, config.MAX_TEXT_CHARS

    for index, original in enumerate(lines):
        line, punct_positions, skipped = _convert_punct(original, punct_counts)
        converted = len(punct_positions)
        before_rules = line
        line, hits = _apply_rules(line, compiled, hits_left, chars_left)
        hits_left -= len(hits)
        chars_left -= len(line)
        # 規則替換會改變長度，標點位置要換算成替換後的位置，報告標記才會對
        if hits and punct_positions:
            punct_positions = _shift_positions(punct_positions, before_rules, hits)
        finals.append(line)
        total_punct += converted
        if total_punct > MAX_PUNCT_CONVERTED:
            raise TooMuchWork(f"半形標點超過 {MAX_PUNCT_CONVERTED:,} 個，請把文字分成幾份處理")
        skipped_punct += skipped
        for hit in hits:
            rule_counts[hit.source] += 1
        if line != original:
            changes.append(
                LineChange(
                    line_index=index,
                    para_no=0,
                    original=original,
                    final=line,
                    punct_converted=converted,
                    punct_positions=punct_positions,
                    rule_hits=hits,
                )
            )

    result_text = "\n".join(finals)
    para_no_of_line = {}
    paragraphs = []
    for index, line in enumerate(finals):
        if line.strip():
            paragraphs.append(line)
            para_no_of_line[index] = len(paragraphs)
    for change in changes:
        change.para_no = para_no_of_line.get(change.line_index, 0)

    _verify(text, result_text, compiled)
    return PatternResult(
        text=result_text,
        changes=changes,
        paragraphs=paragraphs,
        rule_counts=rule_counts,
        punct_converted=total_punct,
        punct_counts=punct_counts,
        skipped_punct=skipped_punct,
    )


def _shift_positions(positions: list[int], line: str, hits: list[RuleHit]) -> list[int]:
    """把替換前的位置換算成替換後的位置。標點字元本身不會被規則改到
    （規則不含半形標點以外的東西時才可能重疊，重疊的就略過不標）。"""
    shifted = []
    for pos in positions:
        delta = 0
        inside = False
        for hit in hits:
            # hit.start/end 是替換後的位置，先換回替換前的位置來比較
            src_start = hit.start - delta
            src_end = src_start + len(hit.source)
            if pos < src_start:
                break
            if pos < src_end:
                inside = True
                break
            delta += len(hit.target) - len(hit.source)
        if not inside:
            shifted.append(pos + delta)
    return shifted


def _verify(original: str, result: str, compiled: CompiledTemplate) -> None:
    """獨立重算一次，確認結果只包含預期的兩種修改。

    做法跟 run() 刻意不同：直接對整份文字用最單純的方式重做一次兩個步驟，
    再跟 run() 逐行處理的結果比對。兩種做法對不上，代表逐行處理、位置
    換算之類的地方有 bug，寧可整個失敗也不要回傳有問題的結果。
    另外確認行數完全一樣（換行一個都不能少）。"""
    if original.count("\n") != result.count("\n"):
        raise RuntimeError("套用範本後行數改變了，結果不予採用")
    expected_lines = []
    for line in original.split("\n"):
        line = _convert_punct(line, {})[0]
        if compiled.regex is not None:
            line = compiled.regex.sub(lambda m: compiled.targets[m.group(0)], line)
        expected_lines.append(line)
    if "\n".join(expected_lines) != result:
        raise RuntimeError("套用範本的結果跟獨立重算的結果不一致，結果不予採用")
