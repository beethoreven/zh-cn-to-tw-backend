"""New work cannot be started on a closed project: Stage 1, the Stage 2 analysis
report and Stage 3 review (first run and rerun) all answer 400 with a readable
message, whether or not the request calls the LLM. The shared personal project is
never blocked, work already finished is untouched, and a closed request is not
counted against the Claude quota. Through the real app.py with the LLM stubbed."""
import itertools
import time

import harness
from harness import check

harness.reset_database()

from db_utils import connection as _conn  # noqa: E402

_c, _ = _conn.get_ready_conn()
_c.close()
import app as backend_app  # noqa: E402
from admin_utils import permissions as admin_permissions  # noqa: E402
from admin_utils import projects as admin_projects  # noqa: E402
from admin_utils import users as admin_users  # noqa: E402
from auth_utils import sessions  # noqa: E402
from configs import config  # noqa: E402
from jobs import job_manager  # noqa: E402
from llm_utils import claude_client, gemini_client  # noqa: E402
from usage import claude_quota  # noqa: E402

CLAUDE = next(m for m in sorted(config.ALL_MODELS) if m.startswith("claude"))
GEMINI = config.GEMINI_MODEL
config.BATCH_DELAY_SECONDS = 0

llm_calls = []
claude_client.refine_text = lambda text, **k: (llm_calls.append("claude.refine"), text)[1]
claude_client.review_text = lambda text, **k: (llm_calls.append("claude.review"), "[]")[1]
claude_client.analyze_pattern = lambda text, **k: (llm_calls.append("claude.analyze"), "[]")[1]
gemini_client.refine_text = lambda text, **k: (llm_calls.append("gemini.refine"), text)[1]
gemini_client.review_text = lambda text, **k: (llm_calls.append("gemini.review"), "[]")[1]
gemini_client.analyze_pattern = lambda text, **k: (llm_calls.append("gemini.analyze"), "[]")[1]

admin_users.create_user("boss@example.com", "Boss", 1, "active", actor_email="seed@test")
user = admin_users.create_user("u@example.com", "U", 2, "active", actor_email="seed@test")
admin_permissions.update_permission(2, "user", 10, actor_email="seed@test")
personal = admin_projects.create_project("個人專案", (None, None, None), "ongoing", actor_email="seed@test")
assert personal["id"] == config.PERSONAL_PROJECT_ID
project = admin_projects.create_project("案子", (user["id"], None, None), "ongoing", actor_email="seed@test")
PID = project["id"]

client = backend_app.app.test_client()
_ips = itertools.count(1)
token = sessions.create_session("u@example.com")


def hdr():
    n = next(_ips)
    return {"Origin": "zhcntotw://app", "Authorization": f"Bearer {token}",
            "CF-Connecting-IP": f"198.18.{n // 250}.{n % 250 + 1}"}


def set_status(pid, status):
    p = admin_projects.get_project(pid)
    admin_projects.update_project(
        pid, p["name"], (p["owner_1"], p["owner_2"], p["owner_3"]), status, actor_email="seed@test"
    )


def stage1(model=GEMINI, preprocess=True, project_id=PID):
    return client.post("/api/jobs/from-ocr-text", headers=hdr(), json={
        "pages": ["第一页"], "model": model, "batch_pages": "5", "max_retry": "1", "file_name": "t.pdf",
        "project": project_id, "enable_preprocess": preprocess})


def wait(getter, key):
    for _ in range(1200):
        item = getter(key)
        if item["status"] in ("done", "failed", "error"):
            return item
        time.sleep(0.05)
    return getter(key)


def used():
    return claude_quota.used_this_month("u@example.com")


def is_closed_error(r):
    data = r.get_json() or {}
    error = data.get("error", "")
    # the project's name must not be in it: any signed-in user can send any project id
    return r.status_code == 400 and "已經結案" in error and "下載" in error and "案子" not in error


# ---------------------------------------------------------------- open project: everything works
r = stage1()
check("open project: Stage 1 accepted", r.status_code == 202, r.status_code)
job = wait(job_manager.get_job, r.get_json()["job_id"])
check("...and finishes", job["status"] == "done", job["status"])

r = client.post(f"/api/jobs/{job['id']}/pattern", headers=hdr(), json={"template": "第一頁 → 第壹頁\n"})
with_hits = r.get_json()["job_id"]
r = client.post(f"/api/jobs/{job['id']}/pattern", headers=hdr(), json={"template": "不存在 → 也不存在\n"})
no_hits = r.get_json()["job_id"]

r = client.post(f"/api/jobs/{job['id']}/review", headers=hdr(), data={"model": GEMINI, "project": str(PID)})
check("open project: Stage 3 review accepted", r.status_code == 202, r.status_code)
review_id = r.get_json()["review_id"]
wait(backend_app.review_manager.get_review, review_id)

# ---------------------------------------------------------------- close it: no new work
set_status(PID, "closed")
llm_calls.clear()
quota_before = used()

r = stage1()
check("closed project: Stage 1 with the LLM is rejected with a readable message", is_closed_error(r), r.get_json())
r = stage1(preprocess=False)
check("closed project: Stage 1 without the LLM is rejected too", is_closed_error(r), r.get_json())
r = stage1(model=CLAUDE)
check("closed project: Claude Stage 1 is rejected", is_closed_error(r), r.get_json())

r = client.post(f"/api/jobs/{with_hits}/pattern-analysis", headers=hdr(), json={"model": GEMINI, "project": PID})
check("closed project: analysis report with word changes is rejected", is_closed_error(r), r.get_json())
r = client.post(f"/api/jobs/{no_hits}/pattern-analysis", headers=hdr(), json={"model": GEMINI, "project": PID})
check("closed project: analysis report without word changes is rejected", is_closed_error(r), r.get_json())

r = client.post(f"/api/jobs/{job['id']}/review", headers=hdr(), data={"model": GEMINI, "project": str(PID)})
check("closed project: Stage 3 review is rejected", is_closed_error(r), r.get_json())
r = client.post(f"/api/reviews/{review_id}/rerun", headers=hdr(),
                data={"model": GEMINI, "project": str(PID)})
check("closed project: Stage 3 rerun is rejected", is_closed_error(r), r.get_json())

# The same three on Claude: the closed check must come before the quota is used.
r = client.post(f"/api/jobs/{with_hits}/pattern-analysis", headers=hdr(), json={"model": CLAUDE, "project": PID})
check("closed project: Claude analysis report is rejected", is_closed_error(r), r.get_json())
r = client.post(f"/api/jobs/{job['id']}/review", headers=hdr(), data={"model": CLAUDE, "project": str(PID)})
check("closed project: Claude Stage 3 review is rejected", is_closed_error(r), r.get_json())
r = client.post(f"/api/reviews/{review_id}/rerun", headers=hdr(), data={"model": CLAUDE, "project": str(PID)})
check("closed project: Claude Stage 3 rerun is rejected", is_closed_error(r), r.get_json())

time.sleep(0.3)
check("...nothing was sent to any LLM", llm_calls == [], llm_calls)
check("...and the Claude quota was not touched", used() == quota_before, (quota_before, used()))

# Stage 2 applying a template needs no project and does not start project work
r = client.post(f"/api/jobs/{job['id']}/pattern", headers=hdr(), json={"template": "第一頁 → 第壹頁\n"})
check("applying a Stage 2 template to an earlier job still works", r.status_code in (200, 202), r.status_code)
check("finished work on the closed project is still readable", job_manager.get_job(job["id"])["status"] == "done")

# ---------------------------------------------------------------- personal project, reopening, bad id
set_status(personal["id"], "closed")
r = stage1(project_id=personal["id"])
check("the personal project is never blocked, even when closed", r.status_code == 202, r.get_json())
set_status(personal["id"], "ongoing")
r = stage1(model=CLAUDE, project_id=personal["id"])
check("the personal project still refuses Claude", r.status_code == 400 and "個人專案" in r.get_json()["error"], r.get_json())

set_status(PID, "ongoing")
r = stage1()
check("reopening the project allows new work again", r.status_code == 202, r.get_json())

r = stage1(preprocess=False, project_id=999999)
check("an unknown project id is rejected even without the LLM", r.status_code == 400, r.get_json())

raise SystemExit(0 if harness.summary("closed project jobs") else 1)
