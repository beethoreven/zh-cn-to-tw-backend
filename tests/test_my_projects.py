"""The main page's project picker (GET /api/my-projects): an owner sees their own
projects that are not closed, plus the shared personal project whatever its status."""
import itertools

import harness
from harness import check

harness.reset_database()

from db_utils import connection as _conn  # noqa: E402

_c, _ = _conn.get_ready_conn()
_c.close()
import app as backend_app  # noqa: E402
from admin_utils import projects as admin_projects  # noqa: E402
from admin_utils import users as admin_users  # noqa: E402
from auth_utils import sessions  # noqa: E402
from configs import config  # noqa: E402

admin_users.create_user("boss@example.com", "Boss", 1, "active", actor_email="seed@test")
user = admin_users.create_user("u@example.com", "U", 2, "active", actor_email="seed@test")
other = admin_users.create_user("other@example.com", "O", 2, "active", actor_email="seed@test")
nobody = admin_users.create_user("nobody@example.com", "N", 2, "active", actor_email="seed@test")

# The personal project must be created first so it gets PERSONAL_PROJECT_ID.
personal = admin_projects.create_project("個人專案", (None, None, None), "ongoing", actor_email="seed@test")
assert personal["id"] == config.PERSONAL_PROJECT_ID


def make(name, owners, status):
    return admin_projects.create_project(name, owners, status, actor_email="seed@test")["id"]


uid, oid = user["id"], other["id"]
as_owner_1 = make("owner_1 進行中", (uid, None, None), "ongoing")
as_owner_2 = make("owner_2 進行中", (oid, uid, None), "pending")
as_owner_3 = make("owner_3 進行中", (oid, None, uid), "paid")
closed_owner_1 = make("owner_1 結案", (uid, None, None), "closed")
closed_owner_2 = make("owner_2 結案", (oid, uid, None), "closed")
closed_owner_3 = make("owner_3 結案", (None, oid, uid), "closed")
others_open = make("別人進行中", (oid, None, None), "ongoing")
others_closed = make("別人結案", (oid, None, None), "closed")


def ids(owner_id):
    return [p["id"] for p in admin_projects.list_projects_by_owner(owner_id)]


check(
    "owner sees personal + own non-closed projects in every owner column",
    ids(uid) == [personal["id"], as_owner_1, as_owner_2, as_owner_3],
    ids(uid),
)
for pid in (closed_owner_1, closed_owner_2, closed_owner_3):
    check(f"closed project {pid} is not listed", pid not in ids(uid))
check("other people's projects are never listed", others_open not in ids(uid) and others_closed not in ids(uid))
check("a user who owns nothing still gets the personal project", ids(nobody["id"]) == [personal["id"]], ids(nobody["id"]))


def set_status(pid, status):
    p = admin_projects.get_project(pid)
    admin_projects.update_project(
        pid, p["name"], (p["owner_1"], p["owner_2"], p["owner_3"]), status, actor_email="seed@test"
    )


set_status(as_owner_1, "closed")
check("closing a project removes it from the list", as_owner_1 not in ids(uid), ids(uid))
set_status(as_owner_1, "ongoing")
check("reopening a project brings it back", as_owner_1 in ids(uid), ids(uid))

set_status(personal["id"], "closed")
check("the personal project is listed even when closed", personal["id"] in ids(uid) and personal["id"] in ids(nobody["id"]))
check("closing the personal project does not leak other people's projects", others_open not in ids(nobody["id"]))
set_status(personal["id"], "ongoing")

check(
    "admin user page list (excluding closed) is unchanged",
    [p["id"] for p in admin_projects.list_owner_projects_excluding_closed(uid)] == [as_owner_1, as_owner_2, as_owner_3],
)
check(
    "admin project page list still includes closed projects",
    closed_owner_1 in [p["id"] for p in admin_projects.list_projects()],
)

client = backend_app.app.test_client()
_ips = itertools.count(1)


def hdr(email):
    n = next(_ips)
    return {"Origin": "zhcntotw://app", "Authorization": f"Bearer {sessions.create_session(email)}",
            "CF-Connecting-IP": f"198.18.{n // 250}.{n % 250 + 1}"}


r = client.get("/api/my-projects", headers=hdr("u@example.com"))
got = [p["id"] for p in r.get_json()["projects"]]
check("GET /api/my-projects omits closed projects", r.status_code == 200 and got == ids(uid), (r.status_code, got))
check("GET /api/my-projects returns only id and name", all(set(p) == {"id", "name"} for p in r.get_json()["projects"]))

raise SystemExit(0 if harness.summary("my projects") else 1)
