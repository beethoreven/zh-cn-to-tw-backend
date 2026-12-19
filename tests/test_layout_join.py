"""Stage 1 joining lines from the PDF layout (no LLM): header/page-number removal, joining,
blank lines, punctuation, the docx export of blank lines, and the /api/jobs/from-ocr-text
route with a layout. Real books were measured separately (see pipeline/layout_join.py);
this pins the behaviour on a synthetic book whose right answer is known exactly."""
import harness
from harness import check

harness.reset_database()

import io  # noqa: E402

import docx  # noqa: E402

from output_utils.docx_export import text_to_docx_bytes  # noqa: E402
from output_utils.punct_normalize import normalize_paragraphs  # noqa: E402
from pipeline import layout_join  # noqa: E402

# ---------------------------------------------------------------- a synthetic book
# Page 1000x1400 px, text column 100..900, one character is 25 px wide, so a full line holds
# 32 characters. Paragraphs start with a 2-character indent. Lines are 50 px apart; a blank
# line in the PDF shows up as a bigger gap.
U, LEFT, PER_LINE, PITCH, PAGE_W, PAGE_H = 25, 100, 32, 50, 1000, 1400
SENTENCES = [
    "夜色渐深，他推开门走进屋里，桌上的烛火摇摇晃晃。",
    "窗外的雨一直没有停，檐下的风铃被吹得叮当作响，",
    "她把信折好放进袖中，转身看向远处的山。",
    "“你终于来了。”老人放下茶杯，慢慢抬起头。",
    "院子里的桂花开了，香气顺着门缝飘进来",
]


def paragraph(k, n):
    text = ""
    i = k
    while len(text) < n:
        text += SENTENCES[i % len(SENTENCES)]
        i += 1
    text = text[:n].rstrip("，、 ")
    return text if text[-1] in "。”" else text + "。"


# (text, blank line before it)
PARAS = [
    (paragraph(0, 70), False),
    (paragraph(1, 40), False),
    (paragraph(2, 95), True),
    (paragraph(3, 50), False),
    (paragraph(4, 120), False),  # long enough to run onto the next page
    (paragraph(0, 33), False),
    (paragraph(2, 64), True),
    (paragraph(1, 80), False),
    (paragraph(3, 45), False),
    (paragraph(4, 150), False),
    (paragraph(0, 30), False),
]
PARAS = PARAS + [(text[::-1].lstrip("。”“，") + "。", blank) for text, blank in PARAS]  # long enough for 4+ pages


def build_pages(with_ink=True):
    """Lay PARAS out on pages of at most 14 lines, plus a repeated header and a page number."""
    lines = []  # (text, left, extra gap before)
    for text, blank in PARAS:
        rest, first = text, True
        while rest:
            indent = 2 if first else 0
            chunk, rest = rest[: PER_LINE - indent], rest[PER_LINE - indent:]
            lines.append((chunk, LEFT + indent * U, blank and first))
            first = False
    pages, cur, y = [], [], 150
    blanks_shown = []  # a blank line that falls on a page break is not visible in the PDF
    for chunk, left, gap in lines:
        if gap and cur:
            y += 75
        if y > 800:
            pages.append(cur)
            cur, y = [], 150
        if gap:
            blanks_shown.append(bool(cur))
        line = {"text": chunk, "left": left, "right": left + len(chunk) * U, "y": y, "height": 30}
        if with_ink:
            line.update(ink_left=line["left"], ink_right=line["right"])
        cur.append(line)
        y += PITCH
    pages.append(cur)
    out = []
    for n, body in enumerate(pages, start=1):
        header = {"text": "某某剧本·作者某某", "left": 100, "right": 500, "y": 40, "height": 24}
        number = {"text": str(n), "left": 490, "right": 510, "y": 1350, "height": 20}
        out.append({"w": PAGE_W, "h": PAGE_H, "pdf_page": n, "half": None, "lines": [header] + body + [number]})
    return out, blanks_shown


pages, blanks_shown = build_pages()
shown = iter(blanks_shown)
expected = []
for text, blank in PARAS:
    if blank and next(shown):
        expected.append("")
    expected.append(text)
check("the test book has blank lines and one that falls on a page break",
      expected.count("") >= 2 and not all(blanks_shown), blanks_shown)
check("synthetic book spans several pages", len(pages) >= 4, len(pages))
res = layout_join.join_layout(pages)
check("paragraphs and blank lines come out exactly as laid out", res.paragraphs == expected,
      [p[:12] for p in res.paragraphs])
check("header removed on every page", res.removed.get("頁首頁尾") == len(pages), dict(res.removed))
check("page numbers removed on every page", res.removed.get("頁碼") == len(pages), dict(res.removed))
check("the record names the PDF page of each removal", any(r.startswith("[PDF 第 2 頁] 刪除（頁碼）") for r in res.record), res.record[:3])
boundaries = sum(len(p["lines"]) - 2 for p in pages) - 1
check("every line break has a decision in the record", sum(res.decisions.values()) == boundaries,
      (dict(res.decisions), boundaries))

res_box = layout_join.join_layout(build_pages(with_ink=False)[0])
check("OCR boxes alone (10.15 Tesseract, no ink extents) give the same paragraphs", res_box.paragraphs == expected)

check("an empty document does not crash", layout_join.join_layout([{"w": 10, "h": 10, "lines": []}]).paragraphs == [])
only_header = [{"w": PAGE_W, "h": PAGE_H, "lines": [{"text": "12", "left": 490, "right": 510, "y": 1350, "height": 20}]}]
check("a document that is only page numbers does not crash", layout_join.join_layout(only_header).paragraphs == [])

# ---------------------------------------------------------------- reading order
# 10.15 Tesseract on a skewed photo cuts one line in two and lists the right half first (it sits
# higher), or lists the last few characters of a line after later lines.
import copy  # noqa: E402

skewed, _ = build_pages()
page = skewed[1]
k = next(i for i, l in enumerate(page["lines"]) if len(l["text"]) == PER_LINE)
line = page["lines"][k]
cut = 20
left_part = dict(line, text=line["text"][:cut], right=line["left"] + cut * U, y=line["y"] + 6)
right_part = dict(line, text=line["text"][cut:], left=line["left"] + cut * U, y=line["y"] - 6)
for part in (left_part, right_part):
    part.update(ink_left=part["left"], ink_right=part["right"])
page["lines"][k:k + 1] = [right_part, left_part]
k2 = next(i for i, l in enumerate(skewed[2]["lines"]) if len(l["text"]) == PER_LINE)
line2 = skewed[2]["lines"][k2]
tail = dict(line2, text=line2["text"][-3:], left=line2["right"] - 3 * U, ink_left=line2["right"] - 3 * U)
line2.update(text=line2["text"][:-3], right=line2["right"] - 3 * U, ink_right=line2["right"] - 3 * U)
skewed[2]["lines"].insert(len(skewed[2]["lines"]) - 1, tail)  # after the page's last body line
res_skew = layout_join.join_layout(copy.deepcopy(skewed))
check("a line cut in two with the right half listed first reads in order", res_skew.paragraphs == expected,
      [p[:12] for p in res_skew.paragraphs if p not in expected][:3])
check("the reordering is in the record", sum("照位置調整 OCR 給的順序" in r for r in res_skew.record) == 2,
      [r for r in res_skew.record if "順序" in r])
check("the caller's pages are not reordered in place", skewed[1]["lines"][k] is right_part)

# a dash the OCR did not read leaves a gap of a character or two: that gap keeps a space
gapped, _ = build_pages()
page = gapped[1]
k = next(i for i, l in enumerate(page["lines"]) if len(l["text"]) == PER_LINE)
line = page["lines"][k]
cut = 20
first = dict(line, text=line["text"][:cut], right=line["left"] + cut * U, ink_right=line["left"] + cut * U)
second = dict(line, text=line["text"][cut:], left=line["left"] + (cut + 2) * U, ink_left=line["left"] + (cut + 2) * U)
page["lines"][k:k + 1] = [first, second]
res_gap = layout_join.join_layout(gapped)
spaced = first["text"] + " " + second["text"]
check("fragments a gap apart get a space", any(spaced in p for p in res_gap.paragraphs) and len(res_gap.paragraphs) == len(expected),
      [r for r in res_gap.record if "同一列" in r])

dup_a = {"text": "“妯儿！", "left": 558, "right": 700, "y": 1501, "height": 40}
dup_b = {"text": "！”", "left": 678, "right": 720, "y": 1498, "height": 40}
check("overlapping boxes keep the OCR order", layout_join.reading_order([dup_a, dup_b]) == [dup_a, dup_b])
check("overlapping boxes keep the OCR order (other way)", layout_join.reading_order([dup_b, dup_a]) == [dup_b, dup_a])
crumbs = [{"text": c, "left": 100 + i, "right": 104 + i, "y": 500 + (i % 3), "height": 30} for i, c in enumerate("泛各这站总必")]
check("narrow overlapping fragments do not swap forever", len(layout_join.reading_order(crumbs[::-1])) == len(crumbs))

# ---------------------------------------------------------------- punctuation
print("== punctuation")
cases = [
    (["他說：“你好”。"], ["他說：「你好」。"]),
    (["他說：”你好“。"], ["他說：「你好」。"]),  # OCR got the directions backwards
    (["“他說‘好’。”"], ["「他說『好』。」"]),
    (["‘只有單引號’"], ["「只有單引號」"]),
    (["It's fine, don’t worry"], ["It's fine， don’t worry"]),
    (["等等......", "我恨·…·…我恨", "好。。。"], ["等等……", "我恨……我恨", "好。。。"]),
    (["共 1,000 元, 12:30 到"], ["共 1,000 元， 12:30 到"]),
    (["“好！’他說。"], ["「好！」他說。"]),  # ” read as ’ right after the exclamation mark
    (["“沒有結尾。", "他走了。"], ["「沒有結尾。」", "他走了。"]),  # the closing quote OCR dropped
    (["“第一段。", "“第二段。”"], ["「第一段。", "「第二段。」"]),  # a quote over two paragraphs
    (["甲", "", "乙"], ["甲", "", "乙"]),
]
for given, want in cases:
    got, notes, stats = normalize_paragraphs(given)
    check(f"{given} -> {want}", got == want, got)
got, notes, stats = normalize_paragraphs(["“沒有結尾。", "他走了。"])
check("an added closing quote is recorded", stats["補結尾引號"] == 1 and any("補結尾引號" in n for n in notes), notes)
got, notes, stats = normalize_paragraphs(["“第一段。", "“第二段。”"])
check("a quote over two paragraphs is not reported", stats == {"補結尾引號": 0, "引號不成對": 0} and not notes, (stats, notes))
got, notes, stats = normalize_paragraphs(["他說“你好，", "然後走了"])
check("a quote left open is reported, not guessed", stats["引號不成對"] == 1 and got[0] == "他說「你好，", (got, notes))

# ---------------------------------------------------------------- docx keeps blank lines
print("== docx export")


def docx_paragraphs(text):
    return [p.text for p in docx.Document(io.BytesIO(text_to_docx_bytes(text))).paragraphs]


check("a blank paragraph becomes an empty Word paragraph", docx_paragraphs("甲\n\n\n\n乙\n\n丙") == ["甲", "", "乙", "丙"], docx_paragraphs("甲\n\n\n\n乙\n\n丙"))
check("plain paragraphs unchanged", docx_paragraphs("甲\n\n乙") == ["甲", "乙"])
check("single newlines still split into paragraphs", docx_paragraphs("甲\n乙") == ["甲", "乙"])
check("odd newline runs do not invent blank paragraphs", docx_paragraphs("甲\n\n\n乙") == ["甲", "乙"])
check("leading and trailing newlines ignored", docx_paragraphs("\n\n甲\n\n") == ["甲"])

# ---------------------------------------------------------------- the route
print("== /api/jobs/from-ocr-text with a layout")
import itertools  # noqa: E402
import time  # noqa: E402

from db_utils import connection as _conn  # noqa: E402

_c, _ = _conn.get_ready_conn()
_c.close()
import app as backend_app  # noqa: E402
from admin_utils import projects as admin_projects  # noqa: E402
from admin_utils import users as admin_users  # noqa: E402
from auth_utils import sessions  # noqa: E402
from jobs import job_manager  # noqa: E402
from llm_utils import claude_client, gemini_client  # noqa: E402

llm_calls = []
gemini_client.refine_text = lambda *a, **k: llm_calls.append("gemini") or a[0]
claude_client.refine_text = lambda *a, **k: llm_calls.append("claude") or a[0]

user = admin_users.create_user("u@example.com", "U", 2, "active", actor_email="seed@test")
project = admin_projects.create_project("案子", (user["id"], None, None), "ongoing", actor_email="seed@test")
token = sessions.create_session("u@example.com")
client = backend_app.app.test_client()
_ips = itertools.count(1)


def hdr():
    n = next(_ips)
    return {"Origin": "zhcntotw://app", "Authorization": f"Bearer {token}", "CF-Connecting-IP": f"203.0.113.{n % 250 + 1}"}


def post(layout, pages_text=None, **extra):
    pages_text = pages_text or ["\n".join(l["text"] for l in p["lines"]) for p in layout]
    return client.post(
        "/api/jobs/from-ocr-text",
        json={"pages": pages_text, "layout": layout, "file_name": "書.pdf", "project": project["id"], **extra},
        headers=hdr(),
    )


def wait(job_id):
    for _ in range(1200):  # up to 60 s: the first job also loads OpenCC
        job = job_manager.get_job(job_id)
        if job["status"] in ("done", "failed"):
            return job
        time.sleep(0.05)
    return job


# the client may still send the old switches; with a layout none of them may reach an LLM
r = post(pages, model="claude-sonnet-5-5", enable_preprocess=True)
check("layout request accepted (202)", r.status_code == 202, r.get_json())
job = wait(r.get_json()["job_id"])
check("job finishes", job["status"] == "done", job["status"])
check("no LLM called", llm_calls == [], llm_calls)
result = job.get("result_text") or ""
check("result is traditional", "夜色漸深" in result and "夜色渐深" not in result, result[:40])
check("blank lines kept as empty paragraphs", result.split("\n\n").count("") == expected.count(""), result.split("\n\n")[:4])
check("quotes are corner brackets", "「你終於來了。」" in result and "“" not in result, result)
check("header and page numbers gone", "某某劇本" not in result and "\n\n1\n\n" not in result)
check("paragraph count as laid out", len(result.split("\n\n")) == len(expected), len(result.split("\n\n")))
status = client.get(f"/api/jobs/{job['id']}", headers=hdr()).get_json()
check("status says there is a layout record", status.get("has_layout_record") is True, status)
check("the visible log has the summary, not every decision", len(status["logs"]) < 10, len(status["logs"]))
r = client.get(f"/api/jobs/{job['id']}/layout-record", headers=hdr())
record = r.data.decode("utf-8") if r.status_code == 200 else ""
check("layout record downloads", r.status_code == 200 and "刪除（頁碼）" in record and "換段空一行" in record, r.status_code)
check("layout record starts with a BOM for old editors", record.startswith("\ufeff"), record[:5])
from urllib.parse import unquote  # noqa: E402

check("record file name from the PDF", "書_分段紀錄.txt" in unquote(r.headers.get("Content-Disposition", "")), r.headers.get("Content-Disposition"))
r = client.get(f"/api/jobs/{job['id']}/download?format=docx", headers=hdr())
paras = [p.text for p in docx.Document(io.BytesIO(r.data)).paragraphs]
check("docx download keeps the blank lines", paras.count("") == expected.count("") and len(paras) == len(expected), paras[:5])

other = sessions.create_session("other@example.com")
admin_users.create_user("other@example.com", "O", 2, "active", actor_email="seed@test")
r = client.get(f"/api/jobs/{job['id']}/layout-record", headers={**hdr(), "Authorization": f"Bearer {other}"})
check("someone else's layout record is not served", r.status_code == 404, r.status_code)

for label, layout, pages_text in [
    ("page count differs from pages", pages[:1], ["a", "b"]),
    ("a coordinate is not a number", [{**pages[0], "lines": [{**pages[0]["lines"][1], "left": "x"}]}], None),
    ("page size missing", [{"lines": []}], ["a"]),
    ("a line has no text", [{**pages[0], "lines": [{"left": 1, "right": 2, "y": 3, "height": 4}]}], ["a"]),
]:
    r = post(layout, pages_text)
    check(f"invalid layout ({label}) -> 400", r.status_code == 400, (r.status_code, r.get_json()))

raise SystemExit(0 if harness.summary("layout join") else 1)
