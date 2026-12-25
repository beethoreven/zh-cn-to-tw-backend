"""One person, one file or an anonymous caller cannot use up the host: request sizes, daily
budgets, crafted Word files and templates, stored work, memory, and how often the database is
woken. Through the real app.py, against a local Postgres."""
import gzip
import io
import itertools
import json
import os
import socket
import threading
import time
import zipfile

import harness
from harness import check

harness.reset_database()

from db_utils import connection as db_connection  # noqa: E402

_c, _ = db_connection.get_ready_conn()
_c.close()
import app as backend_app  # noqa: E402
from docx import Document  # noqa: E402
from docx.styles.styles import Styles  # noqa: E402
from waitress.server import create_server  # noqa: E402

from admin_utils import projects as admin_projects  # noqa: E402
from admin_utils import users as admin_users  # noqa: E402
from auth_utils import sessions, whitelist  # noqa: E402
from configs import config  # noqa: E402
from db_utils import job_store  # noqa: E402
from jobs import job_manager  # noqa: E402
from output_utils import docx_export, docx_upload  # noqa: E402
from pattern import engine, template  # noqa: E402
from request_limits import memory_budget, traffic  # noqa: E402
from review import review_manager  # noqa: E402

client = backend_app.app.test_client()
_ips = itertools.count(1)
MB = 1024 * 1024
admin = admin_users.create_user("admin@example.com", "A", 1, "active", actor_email="seed@test")
admin2 = admin_users.create_user("admin2@example.com", "A2", 1, "active", actor_email="seed@test")
for name in ("u1", "u2", "u3", "u4", "u5"):
    admin_users.create_user(f"{name}@example.com", name, 2, "active", actor_email="seed@test")


def hdr(email=None, ip=None):
    n = next(_ips)
    h = {"CF-Connecting-IP": ip or f"100.64.{n // 250}.{n % 250 + 1}"}
    if email:
        h["Authorization"] = f"Bearer {sessions.create_session(email)}"
    return h


def upload(name, data, email):
    return client.post("/api/jobs/direct-upload", data={"file": (io.BytesIO(data), name)},
                       content_type="multipart/form-data", headers=hdr(email))


connects = []
real_connect = db_connection.psycopg2.connect
db_connection.psycopg2.connect = lambda *a, **k: (connects.append(1), real_connect(*a, **k))[1]


def connections_for(fn):
    connects.clear()
    out = fn()
    return out, len(connects)


# ---------------------------------------------------------------- A
print("== A. requests without a sign-in")
limiters = backend_app.app.extensions["request_limiters"]
limiters["anonymous_per_ip"].limit = 5
codes = [client.get("/api/health", headers=hdr(ip="203.0.113.1")).status_code for _ in range(6)]
check("the daily number of requests per IP is capped", codes == [200] * 5 + [429], codes)
r = client.get("/api/ta-notice", headers=hdr(ip="203.0.113.1"))
check("the refusal has no body", r.status_code == 429 and r.data == b"", (r.status_code, r.data))
r = client.get("/api/my-projects", headers=hdr("u1@example.com", ip="203.0.113.1"))
check("someone signed in behind the same IP is unaffected", r.status_code == 200, r.status_code)
r = client.post("/auth/login", json={"id_token": "x"}, headers=hdr(ip="203.0.113.1"))
check("signing in from that IP still works (401 here: fake token)", r.status_code == 401, r.status_code)
codes = {client.get("/api/health").status_code for _ in range(20)}
check("the platform's own health checks (no Cloudflare header) are not counted", codes == {200}, codes)
limiters["anonymous_per_ip"].limit = 10 ** 9

deep = b'{"id_token": [' + b"[]," * 100_000 + b"0]}"
r = client.post("/auth/login", data=deep, content_type="application/json", headers=hdr())
check("a sign-in body far larger than a token is refused before it is parsed", r.status_code == 413 and "64 KB" in r.get_json()["error"], r.data)
r = client.put(f"/admin/users/{admin['id']}", data=b" " * (2 * MB), content_type="application/json", headers=hdr("admin@example.com"))
check("other JSON endpoints take at most 1 MB", r.status_code == 413, r.status_code)
nested = b'{"pages": ["a"], "layout": [' + b"[]," * 600_000 + b"0]}"
r = client.post("/api/jobs/from-ocr-text", data=nested, content_type="application/json", headers=hdr("u1@example.com"))
check("Stage 1: a body made of empty lists is refused before it is parsed", r.status_code == 400 and "太複雜" in r.get_json()["error"], r.data)

server = create_server(backend_app.app, host="127.0.0.1", port=0, **backend_app.SERVER_OPTIONS)
threading.Thread(target=server.run, daemon=True).start()
with socket.create_connection(("127.0.0.1", server.effective_port), timeout=10) as s:
    s.sendall(b"POST /auth/login HTTP/1.1\r\nHost: a\r\nContent-Length: %d\r\n\r\n" % (500 * MB))
    first = s.recv(100)
check("the server refuses an oversized body from its header, without receiving it", first.startswith(b"HTTP/1.1 413"), first)

# ---------------------------------------------------------------- B
print("== B. how often the database is woken")
whitelist.refresh_known_users()
whitelist._stranger_lookups = 0
results = [connections_for(lambda i=i: whitelist.is_permitted_at_login(f"stranger{i}@example.com")) for i in range(40)]
check("strangers: nobody gets in", not any(ok for ok, _ in results))
check("strangers: 20 lookups a day between them, then none", sum(n for _, n in results) == 20, [n for _, n in results])
whitelist._cache.clear()
check("known users still sign in after that", whitelist.is_permitted_at_login("U1@example.com") is True)
client.post("/admin/users", json={"email": "new@example.com", "name": "N", "role": 2, "status": "active"}, headers=hdr("admin@example.com"))
check("a user added in the admin interface can sign in at once", whitelist.is_permitted_at_login("new@example.com") is True)

_, n = connections_for(lambda: (job_store.touch_active(job_store.local_active_ids()), job_store.trim_memory()))
check("the heartbeat does not touch the database while nothing is running", n == 0, n)


def forget(manager_table, key):
    """as if the process had restarted"""
    manager_table.pop(key)


def set_heartbeat(key, seconds_ago):
    conn = harness.raw_conn()
    cur = conn.cursor()
    cur.execute("UPDATE jobs SET updated_at = to_char((now() - %s * interval '1 second') AT TIME ZONE 'UTC', "
                "'YYYY-MM-DD\"T\"HH24:MI:SS.US') || '+00:00' WHERE id = %s", (seconds_ago, key))
    conn.commit()
    conn.close()


job_id = job_manager.create_job("a.pdf", "u1@example.com")
job_manager.set_status(job_id, "running")
job_manager.set_partial_result(job_id, "做到一半")
forget(job_manager._jobs, job_id)
check("after a restart, a job with a recent heartbeat is still running", job_manager.get_job(job_id)["status"] == "running")
set_heartbeat(job_id, job_store.STALE_AFTER + 5)
check("...and is reported interrupted once the heartbeat has stopped", job_manager.get_job(job_id)["status"] == "interrupted")
r = client.post(f"/api/jobs/{job_id}/finalize", headers=hdr("u1@example.com"))
check("the partial result can still be kept", r.status_code == 200 and job_manager.get_job(job_id)["result_text"] == "做到一半", r.data)

# ---------------------------------------------------------------- C
print("== C. crafted Word files")


def word_file(extra_paragraphs=0, image_mb=0):
    base = io.BytesIO()
    d = Document()
    d.add_paragraph("你好")
    d.save(base)
    out = io.BytesIO()
    with zipfile.ZipFile(base) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for i in src.infolist():
            data = src.read(i)
            if i.filename == "word/document.xml":
                data = data.replace(b"<w:body>", b"<w:body>" + b"<w:p/>" * extra_paragraphs)
            if image_mb and i.filename == "word/_rels/document.xml.rels":
                data = data.replace(b"</Relationships>", b'<Relationship Id="rIdX" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/x.png"/></Relationships>')
            if image_mb and i.filename == "[Content_Types].xml" and b'Extension="png"' not in data:
                data = data.replace(b"</Types>", b'<Default Extension="png" ContentType="image/png"/></Types>')
            z.writestr(i.filename, data)
        if image_mb:
            with z.open("word/media/x.png", "w") as f:
                for _ in range(image_mb):
                    f.write(bytes(MB))
    return out.getvalue()


r = upload("ok.docx", word_file(), "u2@example.com")
check("a normal Word file is read", r.status_code == 202 and job_manager.get_job(r.get_json()["job_id"])["result_text"] == "你好", r.data)
d = Document()
for _ in range(100):
    p = d.add_paragraph()
    for _ in range(4):
        p.add_run("一小段")
many_runs = io.BytesIO()
d.save(many_runs)
many_runs.seek(0)
lookups = []
real_lookup = Styles.get_by_id
Styles.get_by_id = lambda *a, **k: (lookups.append(1), real_lookup(*a, **k))[1]
text, _ = docx_export.docx_file_to_text(many_runs)
Styles.get_by_id = real_lookup
check("reading a long Word file looks each style up once, not once per piece of text",
      len(text) == 100 * 12 + 99 * 2 and len(lookups) <= 4, len(lookups))
docx_upload._MEMORY_LIMIT_MB = 120
for label, data in (("a tiny file that unpacks to a 300 MB picture", word_file(image_mb=300)),
                    ("millions of empty paragraphs", word_file(extra_paragraphs=2_000_000))):
    r = upload("x.docx", data, "u2@example.com")
    check(f"{label} ({len(data) // 1024} KB) is refused, and only that file is affected",
          r.status_code == 400 and "太大" in r.get_json()["error"], (r.status_code, r.data[:200]))
docx_upload._MEMORY_LIMIT_MB = 250
r = upload("broken.docx", b"not a zip", "u2@example.com")
check("a broken file is still reported as unreadable", r.status_code == 400 and "讀取檔案內容失敗" in r.get_json()["error"], r.data)
seen = {}
real_run = docx_upload.subprocess.run
docx_upload.subprocess.run = lambda *a, **k: (seen.update(k["env"]), real_run(*a, **k))[1]
upload("ok.docx", word_file(), "u2@example.com")
docx_upload.subprocess.run = real_run
check("the process reading the file gets no secrets", seen and not {"DATABASE_URL", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "SESSION_SIGNING_KEY"} & set(seen), list(seen))
r = client.get(f"/api/jobs/{upload('e.txt', '一\n\n\t二  \n三\n\n\n\n四'.encode(), 'u2@example.com').get_json()['job_id']}/download?format=docx", headers=hdr("u2@example.com"))
paragraphs = [p.text for p in Document(io.BytesIO(r.data)).paragraphs]
check("the Word export keeps every paragraph, blank line, tab and space", paragraphs == ["一", "\t二  ", "三", "", "四"], paragraphs)

# ---------------------------------------------------------------- D
print("== D. templates")


def apply(text, tpl, email="u3@example.com"):
    job = upload("t.txt", text.encode(), email).get_json()["job_id"]
    return client.post(f"/api/jobs/{job}/pattern", json={"template": tpl}, headers=hdr(email))


r = apply("甲" * 1000, "甲 → " + "乙" * 5000)
check("a rule that blows the text up is refused", r.status_code == 400 and "會超過" in r.get_json()["error"], r.data[:200])
r = apply("甲" * (engine.MAX_RULE_HITS + 1), "甲 → 乙")
check("too many changes are refused", r.status_code == 400 and "個地方" in r.get_json()["error"], r.data[:200])
rules = template.compile_rules(template.parse_template("\n".join(f"規則{i}號 → 改{i}" for i in range(5000))).rules)
try:
    engine.run("字" * 100_000, rules)
    refused = False
except engine.TooMuchWork:
    refused = True
check("a huge template on a long text is refused before matching starts", refused)
r = apply("他盡管來，盡管說。", "盡管 → 儘管")
check("a normal template still works", r.status_code == 200 and job_manager.get_job(r.get_json()["job_id"])["result_text"] == "他儘管來，儘管說。", r.data[:200])
r = upload("long.txt", b"\n" * 200_000, "u3@example.com")
check("too many lines are refused", r.status_code == 400 and "行數太多" in r.get_json()["error"], r.data[:200])
job = job_manager.create_job("x" * 5, "u3@example.com")
job_manager.set_result(job, "字" * (config.MAX_REVIEW_CHARS + 1))
r = client.post(f"/api/jobs/{job}/review", data={"project": "1"}, headers=hdr("u3@example.com"))
check("a text too long to review in one go is refused with the limit", r.status_code == 400 and "600,000" in r.get_json()["error"], r.data[:200])
r = client.post("/api/jobs/direct-upload", data={"file": (io.BytesIO(b"a"), "n" * 3000 + ".txt")}, content_type="multipart/form-data", headers=hdr("u3@example.com"))
check("an absurdly long file name is not stored as is", r.status_code == 400, r.status_code)

# ---------------------------------------------------------------- memory
print("== D2. large work shares the memory, ordinary work does not wait for it")
project = admin_projects.create_project("案子", (None, None, None), "ongoing", actor_email="seed@test")["id"]


def stage1(lines=30, email="u2@example.com", **extra):
    layout = [{"w": 1000, "h": 1400, "pdf_page": 1, "half": None, "lines": [
        {"text": "今天的天气很好", "left": 100, "right": 275, "y": 100 + 40 * i, "height": 30} for i in range(lines)]}]
    return client.post("/api/jobs/from-ocr-text", headers=hdr(email), json={"pages": ["今天的天气很好"], "layout": layout, "project": project, **extra})


def wait_done(job):
    for _ in range(400):
        if job_manager.get_job(job)["status"] in job_store.TERMINAL_STATUSES:
            break
        time.sleep(0.02)
    return job_manager.get_job(job)["status"]


def all_given_back():
    for _ in range(100):  # the background thread gives its share back just after the job is marked done
        if memory_budget._in_use == 0:
            return True
        time.sleep(0.02)
    return False


check("a text full of punctuation reserves what it really uses (96 MB measured)",
      100 < memory_budget.text_mb("字," * 299_000) + engine.punct_mb("字," * 299_000) < 200)
longest = memory_budget.reserve(backend_app.MAX_LAYOUT_LINES * 2.6 / 1e3)
t = time.monotonic()
r = stage1()
check("an ordinary book is accepted and finished while the longest possible one is running",
      r.status_code == 202 and wait_done(r.get_json()["job_id"]) == "done" and time.monotonic() - t < 10, r.data[:200])
docx_upload._WAIT_SECONDS = 0.1
r = upload("ok.docx", word_file(), "u2@example.com")
check("a Word file, which needs most of the memory, is told to try again later", r.status_code == 503 and "稍後再試" in r.get_json()["error"], r.data[:200])
longest.release()
longest.release()
check("giving a share back twice does not free more than was taken", memory_budget._in_use == 0, memory_budget._in_use)
check("...and is read once there is room", upload("ok.docx", word_file(), "u2@example.com").status_code == 202)
docx_upload._WAIT_SECONDS = 30
check("nothing stays taken after refused, unreadable and oversized input",
      [stage1(project=None).status_code, stage1(lines=1001).status_code, stage1(pages="x").status_code] == [400] * 3 and all_given_back(), memory_budget._in_use)
real_stage = backend_app.run_refine_only_pipeline


def broken(*a):
    raise SystemExit  # ends only that background thread, without printing a traceback


backend_app.run_refine_only_pipeline = broken
stage1()
backend_app.run_refine_only_pipeline = real_stage
check("...or after the background work dies", all_given_back(), memory_budget._in_use)

# ---------------------------------------------------------------- E
print("== E. how much one person can store")
limits = (job_store._USER_MAX_JOBS, job_store._USER_MAX_RUNNING, job_store._USER_MAX_BYTES, job_store._TOTAL_MAX_BYTES)
job_store._USER_MAX_JOBS = 3
codes = [upload("s.txt", b"abc", "u4@example.com").status_code for _ in range(4)]
check("records per person per day", codes == [202, 202, 202, 429], codes)
check("another person is unaffected", upload("s.txt", b"abc", "u5@example.com").status_code == 202)
job_store._USER_MAX_JOBS = limits[0]
job_store._USER_MAX_BYTES = 50_000
upload("big.txt", os.urandom(60_000).hex().encode(), "u4@example.com")
r = upload("s.txt", b"abc", "u4@example.com")
check("bytes per person per day", r.status_code == 429 and "已達上限" in r.get_json()["error"], r.data)
job_store._USER_MAX_BYTES = limits[2]
job_store._TOTAL_MAX_BYTES = 1
check("space for everybody together", upload("s.txt", b"abc", "u5@example.com").status_code == 429)
job_store._TOTAL_MAX_BYTES = limits[3]
running = [job_manager.create_job("r", "u5@example.com") for _ in range(limits[1])]
check("jobs running at once", "份工作在跑" in (job_store.new_work_problem("U5@example.com", background=True) or ""))
check("...does not block work that finishes right away", job_store.new_work_problem("u5@example.com", background=False) is None)
for j in running:
    job_manager.set_error(j, "done with it")

config.USER_DAILY_TRAFFIC_MB = 1
traffic._used.clear()
big = upload("d.txt", b"a" * 700_000, "u5@example.com").get_json()["job_id"]
client.get(f"/api/jobs/{big}/download", headers=hdr("u5@example.com"))
r = upload("s.txt", b"abc", "u5@example.com")
check("over the daily traffic limit: no new work", r.status_code == 429 and "傳輸量" in r.get_json()["error"], r.data)
check("...but progress can still be followed", client.get(f"/api/jobs/{big}", headers=hdr("u5@example.com")).status_code == 200)
codes = [client.get(f"/api/jobs/{big}/download", headers=hdr("u5@example.com")).status_code for _ in range(4)]
check("...and finished results downloaded, until twice the limit", codes[0] == 200 and codes[-1] == 429, codes)
check("then everything is refused", client.get(f"/api/jobs/{big}", headers=hdr("u5@example.com")).status_code == 429)
check("another person is unaffected by it", client.get("/api/my-projects", headers=hdr("u1@example.com")).status_code == 200)
traffic.add("admin@example.com", 10 * MB)
check("an admin over the limit can still manage accounts", client.get("/admin/users", headers=hdr("admin@example.com")).status_code == 200)
config.USER_DAILY_TRAFFIC_MB = 500

# ---------------------------------------------------------------- F
print("== F. writing progress")
writes = []
real_save_conn = job_store.get_ready_conn


def count_writes(fn):
    connects.clear()
    fn()
    return len(connects)


def later(key, seconds):
    """as if that much time had passed since the last write"""
    job_store._last_write[key] -= seconds
    job_store._last_progress_write[key] -= seconds


small = review_manager.create_review("j", "字" * 40_000, user_email="u1@example.com")
review_manager.set_status(small, "running")
counts = []
for i in range(5):
    later(small, 8)
    counts.append((count_writes(lambda: review_manager.append_log(small, "批次完成")), count_writes(lambda: review_manager.set_partial_findings(small, [{"n": i}]))))
check("normal size: every batch is written, once", counts == [(0, 1)] * 5, counts)
later(small, 61)
check("a log line alone is still written after a minute", count_writes(lambda: review_manager.append_log(small, "批次完成")) == 1)
check("...and does not push out the result that follows it", count_writes(lambda: review_manager.set_partial_findings(small, [{"n": 9}])) == 1)
tiny = review_manager.create_review("j", "字" * 1000, user_email="u1@example.com")
n = sum(count_writes(lambda i=i: review_manager.set_partial_findings(tiny, [{"n": i}])) for i in range(5))
check("small: every result is written, however quickly they follow each other", n == 5, n)
large = review_manager.create_review("j", "字" * 400_000, user_email="u1@example.com")
review_manager.set_status(large, "running")
n = sum(count_writes(lambda i=i: review_manager.set_partial_findings(large, [{"n": i}], preprocessed=("新" * 400_000, [(0, 400_000)]))) for i in range(5))
check("very large: progress is not rewritten for every batch", n == 0, n)
later(large, 1_300_000 / job_store._MAX_WRITE_BYTES_PER_SECOND)
check("...but it is written once enough time has passed", count_writes(lambda: review_manager.set_partial_findings(large, [{"n": 9}], preprocessed=("新" * 400_000, [(0, 400_000)]))) == 1)
review_manager.set_findings(large, [{"original": "a", "suggested": "b", "context": "", "reason": "", "batch": 1}])
forget(review_manager._reviews, large)
saved = review_manager.get_review(large)
check("the final result is always written, with the text its suggestions refer to",
      saved["status"] == "done" and len(saved["findings"]) == 1 and saved["source_text"][0] == "新", saved["status"])

logs = review_manager.create_review("j", "字", user_email="u1@example.com")
for i in range(300):
    review_manager.append_log(logs, f"批次 {i} 校對完成，找到 {i % 7} 筆建議")
h = hdr("u1@example.com")
plain = client.get(f"/api/reviews/{logs}", headers=h)
before = traffic._used["u1@example.com"][1]
packed = client.get(f"/api/reviews/{logs}", headers={**h, "Accept-Encoding": "gzip, deflate, br", "Origin": "zhcntotw://app"})
counted = traffic._used["u1@example.com"][1] - before
check("progress is sent compressed, with the same content", packed.headers["Content-Encoding"] == "gzip"
      and gzip.decompress(packed.data) == plain.data and len(packed.data) * 5 < len(plain.data), (len(packed.data), len(plain.data)))
check("...only the compressed size is counted, and CORS still works", counted == len(packed.data) == int(packed.headers["Content-Length"])
      and packed.headers.get("Access-Control-Allow-Origin") == "zhcntotw://app", (counted, dict(packed.headers)))
check("...and a client that does not ask for it gets plain JSON", "Content-Encoding" not in plain.headers and plain.get_json()["id"] == logs)

# ---------------------------------------------------------------- G
print("== G. finished work in memory")
keep = (job_store._MEMORY_KEEP_BYTES, job_store._MEMORY_KEEP_SECONDS)
old, recent, unsaved = (job_manager.create_job(n, "u1@example.com") for n in ("old", "recent", "unsaved"))
for j in (old, recent, unsaved):
    job_manager.set_result(j, "字" * 1000)
job_store._MEMORY_KEEP_BYTES = 0
check("nothing used in the last minutes is dropped", job_store.trim_memory() == 0)
for j in list(job_store._last_used):
    job_store._last_used[j] = time.time() - 3600
job_store.mark_used(recent)
job_store._saved_bytes.pop(unsaved)  # its last write failed: memory has the only copy
job_store.trim_memory()
check("old finished work leaves memory", old not in job_manager._jobs)
check("...and is read back when needed", job_manager.get_job(old)["result_text"] == "字" * 1000)
check("work used recently, or never saved, stays", recent in job_manager._jobs and unsaved in job_manager._jobs)
job_store._MEMORY_KEEP_BYTES, job_store._MEMORY_KEEP_SECONDS = keep

# ---------------------------------------------------------------- H
print("== H. demoting an admin")
h = hdr("admin2@example.com")
check("an admin has access", client.get("/admin/users", headers=h).status_code == 200)
client.put(f"/admin/users/{admin2['id']}", json={"email": "admin2@example.com", "name": "A2", "role": 2, "status": "active"}, headers=hdr("admin@example.com"))
check("...and loses it the moment they are demoted", client.get("/admin/users", headers=h).status_code == 401)

raise SystemExit(0 if harness.summary("resource limits") else 1)
