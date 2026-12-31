"""
Roles and capabilities against the real Splunk in the e2e job (the staged app mounted).

The app has no server side of its own: no restmap.conf, no web.conf, nothing in bin/.
Its pages only dispatch searches (POST search/jobs in the user's namespace for the
app, through @splunk/search-job) over its macros and lookups. So what RBAC means here:

  - Reads: a user with the search capability (stock `user`, stock `power`, a role with
    only `search`) gets from the app's own searches exactly the shipped data, the same
    rows admin gets.
  - The app's one write: dispatching a search job. A role without the `search`
    capability is refused, and no job of that user is left in the job list.
  - The objects the app runs on: a non-admin caller cannot change what every user of
    the app sees. Editing the shipped macros, the lookup definitions or the shipped
    lookup files through Splunk's REST (what Settings pages do) is refused, and nothing
    is left behind: no local/ stanza, no metadata/local.meta entry, the shipped CSV
    unchanged, and admin still reads the shipped definitions.

Every oracle is outside the app: the job list and conf endpoints read as admin, the
files on the container's disk, and the shipped files in this repo parsed here.
A positive control proves each oracle can fire (admin's own edit does show on disk; a
job of an allowed user does show in the job list).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), os.pardir))
from splunk_rest import APP, APP_DIR, Splunk, docker_exec, parse_csv  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, os.pardir))
SRC = os.path.join(ROOT, "packages", "knowledge-mapper", "src", "main", "resources", "splunk")
CONTAINER = os.environ.get("SPLUNK_CONTAINER", "knowledge_mapper_e2e_splunk")
NS = f"/servicesNS/nobody/{APP}"
PASSWORD = "Km-Rbac-Test-2026!"  # a throwaway account on the CI container only

# role name -> (imported roles, own capabilities); None means use the stock role.
CALLERS = {
    "km_rbac_user": ("user", None),
    "km_rbac_power": ("power", None),
    "km_rbac_searchonly": (None, ["search"]),
}
NO_SEARCH = "km_rbac_nosearch"  # a role with no capability at all


def _shipped_macros():
    out, section = {}, None
    for line in open(os.path.join(SRC, "default", "macros.conf")):
        m = re.match(r"^\[(.+)\]\s*$", line)
        if m:
            section = m.group(1)
        elif section and line.startswith("definition"):
            out[section] = line.split("=", 1)[1].strip()
    return out


def _shipped(name):
    with open(os.path.join(SRC, "lookups", name), encoding="utf-8") as f:
        return f.read()


def _md5(text):
    return hashlib.md5(text.encode()).hexdigest()


def _sha_on_disk(rel):
    rc, out = docker_exec(CONTAINER, f"sha256sum '{APP_DIR}/{rel}'")
    assert rc == 0, out
    return out.split()[0]


def _disk(rel):
    rc, out = docker_exec(CONTAINER, f"cat '{APP_DIR}/{rel}' 2>/dev/null || true")
    return out


def _user_objects(user):
    """Files a caller left in their own namespace for the app, apart from what every
    search writes there (history/, and the metadata/local.meta that goes with it)."""
    rc, out = docker_exec(CONTAINER, f"cd /opt/splunk/etc/users/{user}/{APP} 2>/dev/null && "
                          "find . -type f ! -path './history/*' ! -path './metadata/*' || true")
    return sorted(out.split())


def _jobs_of(admin, user):
    """sids of the user's search jobs, from the job list read as admin."""
    data = admin.get_json("/services/search/jobs", search=f"eai:acl.owner={user}")
    return sorted(e["content"].get("sid") or e["name"] for e in data.get("entry", [])
                  if e.get("acl", {}).get("owner") == user)


def _make_role(admin, role, imported, caps):
    data = {"name": role}
    if imported:
        data["imported_roles"] = imported
    if caps:
        data["capabilities"] = caps
    st, body = admin.request("POST", "/services/authorization/roles", data=data)
    assert st in (200, 201), f"create role {role} -> {st}: {body[:300]}"


def _make_user(admin, name, role):
    st, body = admin.request("POST", "/services/authentication/users",
                             data={"name": name, "password": PASSWORD, "roles": role,
                                   "force-change-pass": "0"})
    assert st in (200, 201), f"create user {name} -> {st}: {body[:300]}"


@pytest.fixture(scope="module")
def admin():
    return Splunk()


@pytest.fixture(scope="module")
def callers(admin):
    made_roles, made_users = [], []
    try:
        for name, (imported, caps) in CALLERS.items():
            role = imported if caps is None else name
            if caps is not None:
                _make_role(admin, name, imported, caps)
                made_roles.append(name)
            _make_user(admin, name, role)
            made_users.append(name)
        _make_role(admin, NO_SEARCH, None, None)
        made_roles.append(NO_SEARCH)
        _make_user(admin, NO_SEARCH, NO_SEARCH)
        made_users.append(NO_SEARCH)
        yield {name: Splunk(name, PASSWORD) for name in [*CALLERS, NO_SEARCH]}
    finally:
        for name in made_users:
            admin.request("DELETE", f"/services/authentication/users/{name}")
        for name in made_roles:
            admin.request("DELETE", f"/services/authorization/roles/{name}")


def _app_queries():
    node = "userX"
    nf = f'in(md5(source),"{_md5(node)}") OR in(md5(target),"{_md5(node)}")'
    return {
        "entities": "| `get_unique_entities`",
        "node": '| `get_relationships_for_nodes(node_filter="{}")`'.format(nf.replace('"', '\\"')),
    }


def _expected_reads():
    ents = parse_csv(_shipped("entities.csv"))
    rels = parse_csv(_shipped("relationships.csv"))
    return {
        "entities": sorted(e["id"] for e in ents),
        "node": sorted(r["id"] for r in rels if "userX" in (r["source"], r["target"])),
    }


def _read_through_the_app(caller):
    """What the explorer gets: jobs dispatched the app's way, results read back."""
    out = {}
    for key, spl in _app_queries().items():
        st, sid, body = caller.dispatch(spl)
        assert st in (200, 201) and sid, f"{caller.user}: dispatch {key} -> {st}: {body[:300]}"
        rows, messages = caller.job_results(sid)
        out[key] = sorted(r.get("entityId") or r.get("id") for r in rows)
        out[key + "_messages"] = messages
    return out


@pytest.mark.parametrize("name", list(CALLERS))
def test_a_caller_with_search_reads_the_shipped_data(callers, admin, name):
    want = _expected_reads()
    got = _read_through_the_app(callers[name])
    as_admin = _read_through_the_app(admin)
    for key in want:
        assert as_admin[key] == want[key], f"admin {key}: {as_admin}"  # the oracle agrees with Splunk
        assert got[key] == want[key], f"{name} {key}: {got}"


def test_a_caller_without_search_cannot_dispatch_and_leaves_no_job(callers, admin):
    # Positive control first: an allowed caller's job does show in the job list.
    allowed = callers["km_rbac_user"]
    st, sid, body = allowed.dispatch(_app_queries()["entities"])
    assert st in (200, 201) and sid, body[:300]
    assert sid in _jobs_of(admin, allowed.user), "the job-list oracle cannot see an allowed user's job"

    before = _jobs_of(admin, NO_SEARCH)
    refused = callers[NO_SEARCH]
    for spl in _app_queries().values():
        st, sid, body = refused.dispatch(spl)
        assert st in (401, 403), f"dispatch by a role without search -> {st} (sid {sid}): {body[:300]}"
    time.sleep(2)
    assert _jobs_of(admin, NO_SEARCH) == before == [], "a refused dispatch left a job behind"


# Writes a Settings page would make against the objects the app runs on. Each:
# (label, method, path, data). The path is in the shared (nobody) namespace, so a
# success would change what every user of the app sees.
def _writes():
    macro = "get_relationships_for_nodes(1)"
    return [
        ("edit macro", "POST", f"{NS}/admin/macros/{macro}",
         {"definition": "makeresults | eval hijacked=1", "args": "node_filter"}),
        ("delete macro", "DELETE", f"{NS}/admin/macros/get_unique_entities", None),
        ("repoint lookup definition", "POST", f"{NS}/data/transforms/lookups/entities_lookup",
         {"filename": "relationships.csv"}),
        ("share macro globally", "POST", f"{NS}/admin/macros/{macro}/acl",
         {"sharing": "global", "owner": "nobody", "perms.read": "*"}),
        ("replace shipped lookup file", "POST", f"{NS}/data/lookup-table-files/entities.csv",
         {"eai:data": "/opt/splunk/var/run/splunk/lookup_tmp/km_rbac_hijack.csv"}),
        ("delete shipped lookup file", "DELETE", f"{NS}/data/lookup-table-files/relationships.csv", None),
    ]


def _state(admin):
    """The app's objects as admin and the disk see them."""
    macros = {}
    for name in ("get_relationships_for_nodes(1)", "get_unique_entities"):
        st, body = admin.request("GET", f"{NS}/admin/macros/{name}", params={"output_mode": "json"})
        entry = json.loads(body)["entry"][0] if st == 200 else {}
        macros[name] = (st, entry.get("content", {}).get("definition"), entry.get("acl", {}).get("sharing"))
    st, body = admin.request("GET", f"{NS}/data/transforms/lookups/entities_lookup", params={"output_mode": "json"})
    lookup_def = json.loads(body)["entry"][0]["content"].get("filename") if st == 200 else st
    return {
        "macros": macros,
        "entities_lookup": lookup_def,
        "local_macros": _disk("local/macros.conf"),
        "local_transforms": _disk("local/transforms.conf"),
        "local_meta": _disk("metadata/local.meta"),
        "entities_sha": _sha_on_disk("lookups/entities.csv"),
        "relationships_sha": _sha_on_disk("lookups/relationships.csv"),
    }


def _shipped_state():
    shipped = _shipped_macros()
    return {
        "entities_sha": hashlib.sha256(_shipped("entities.csv").encode()).hexdigest(),
        "relationships_sha": hashlib.sha256(_shipped("relationships.csv").encode()).hexdigest(),
        "macro_defs": {"get_relationships_for_nodes(1)": shipped["get_relationships_for_nodes(1)"],
                       "get_unique_entities": shipped["get_unique_entities"]},
    }


@pytest.fixture(scope="module")
def hijack_file():
    rc, out = docker_exec(CONTAINER, "mkdir -p /opt/splunk/var/run/splunk/lookup_tmp && "
                          "cat > /opt/splunk/var/run/splunk/lookup_tmp/km_rbac_hijack.csv && "
                          "chown -R splunk:splunk /opt/splunk/var/run/splunk/lookup_tmp",
                          stdin="id,label,type,details\nhijacked,Hijacked,host,{}\n")
    assert rc == 0, out


def test_the_disk_oracle_sees_an_admin_edit(admin):
    # Positive control for the "nothing left behind" checks: a shared macro admin
    # creates shows in local/macros.conf, and goes again when admin deletes it.
    st, body = admin.request("POST", f"{NS}/admin/macros", data={"name": "km_rbac_probe", "definition": "| makeresults"})
    assert st in (200, 201), body[:300]
    try:
        assert "[km_rbac_probe]" in _disk("local/macros.conf")
    finally:
        admin.request("DELETE", f"{NS}/admin/macros/km_rbac_probe")
    assert "[km_rbac_probe]" not in _disk("local/macros.conf")


@pytest.mark.parametrize("label", [w[0] for w in _writes()])
@pytest.mark.parametrize("name", [*CALLERS, NO_SEARCH])
def test_a_non_admin_cannot_change_the_apps_objects(callers, admin, hijack_file, name, label):
    method, path, data = next((m, p, d) for lbl, m, p, d in _writes() if lbl == label)
    before = _state(admin)
    st, body = callers[name].request(method, path, params={"output_mode": "json"}, data=data)
    after = _state(admin)
    shipped = _shipped_state()
    diag = f"\n{name} {label} -> {st}: {body[:300]}\nbefore {json.dumps(before)}\nafter {json.dumps(after)}"
    assert st >= 400, "the write was accepted" + diag
    assert after == before, "a refused write changed the app's objects" + diag
    # And the app still runs on what it shipped.
    assert after["entities_sha"] == shipped["entities_sha"], diag
    assert after["relationships_sha"] == shipped["relationships_sha"], diag
    assert {k: v[1] for k, v in after["macros"].items()} == shipped["macro_defs"], diag
    assert after["entities_lookup"] == "entities.csv", diag
    assert _user_objects(name) == [], f"left in the caller's namespace: {_user_objects(name)}" + diag


@pytest.fixture(autouse=True)
def _put_the_shipped_objects_back(request, admin):
    """After each write test, as admin: the shipped lookups, definition and macros back,
    so one accepted write cannot turn every later test red (each red is one write)."""
    yield
    if "label" not in request.fixturenames:
        return
    for name in ("entities.csv", "relationships.csv"):
        rc, out = docker_exec(CONTAINER, f"cat > '{APP_DIR}/lookups/{name}' && chown splunk:splunk "
                              f"'{APP_DIR}/lookups/{name}'", stdin=_shipped(name))
        assert rc == 0, out
    now = _state(admin)
    if now["entities_lookup"] != "entities.csv":
        admin.request("POST", f"{NS}/data/transforms/lookups/entities_lookup", data={"filename": "entities.csv"})
    for macro, definition in _shipped_macros().items():
        if now["macros"].get(macro, (None, None))[1] == definition:
            continue
        data = {"definition": definition}
        if macro.endswith("(1)"):
            data["args"] = "node_filter"
        admin.request("POST", f"{NS}/admin/macros/{macro}", data=data)
