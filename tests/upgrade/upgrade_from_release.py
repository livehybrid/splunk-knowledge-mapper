"""
Upgrade from the latest GitHub release to this build, on a real Splunk.

Not collected by a plain `pytest tests/` (the file name does not start with test_): CI
runs it in its own job, on a Splunk that starts without the app.

The app has no server side of its own. What it keeps is what an admin customises
through Splunk's own pages, which the README and docs/USER_GUIDE.md point at:

  - a lookup table file uploaded through Settings > Lookups (data/lookup-table-files),
  - the app's lookup definitions pointed at those files (data/transforms/lookups,
    so local/transforms.conf),
  - an edited search macro (admin/macros, so local/macros.conf),
  - a changed sharing on that macro (its acl, so metadata/local.meta).

  1. Install the release tarball with Splunk's own app installer (apps/local), restart.
  2. With the release: create all of the above through those REST endpoints, and
     check the app's own searches now return the customised data (positive control).
  3. Install this build's tarball over it the same way (update=true), restart.

Then the same searches the app's pages run must still return the customised data, the
customisation must still be on disk where Splunk keeps it, and Splunk must report this
build's version. Every expected value comes from the CSV text in this file and from
hashlib, never from the app (its md5.ts is not used: the relationship filter is built
here the same way the explorer builds it, from Python's MD5).

Environment: UPGRADE_FROM (a release tarball) or GITHUB_REPOSITORY and GITHUB_TOKEN (the
latest release's tarball is downloaded); NEW_TARBALL (this build's dist tarball);
SPLUNK_CONTAINER.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), os.pardir))
import release_skip  # noqa: E402
from splunk_rest import APP, APP_DIR, Splunk, docker_exec, parse_csv, wait_ready  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, os.pardir))
CONTAINER = os.environ.get("SPLUNK_CONTAINER", "knowledge_mapper_upgrade_splunk")
NS = f"/servicesNS/nobody/{APP}"

ENTITIES_FILE = "km_upgrade_entities.csv"
RELATIONSHIPS_FILE = "km_upgrade_relationships.csv"
# The decoy row is in the uploaded file; the edited macro filters it out, the shipped
# macro does not. So the decoy showing up means the edit was lost.
ENTITIES_CSV = (
    "id,label,type,details\n"
    "upg-alpha,Upgrade Alpha,host,\"{\"\"kept\"\":\"\"yes\"\"}\"\n"
    "upg-beta,Upgrade Beta,user,{}\n"
    "upg-gamma,Upgrade Gamma,ip,{}\n"
    "upg-decoy,Upgrade Decoy,decoy,{}\n"
)
RELATIONSHIPS_CSV = (
    "id,source,target,label,isAnomaly,details\n"
    "u1,upg-beta,upg-alpha,logged_onto,false,{}\n"
    "u2,upg-alpha,upg-gamma,connected_to,true,{}\n"
)
# The README's other route: replace the shipped lookups/entities.csv in place.
README_ENTITIES_CSV = "id,label,type,details\nreadme-own,README Own Data,host,{}\n"
MACRO = "get_unique_entities"
MACRO_DEFINITION = (
    'inputlookup entities_lookup | where type!="decoy" '
    "| rename id as entityId, label as name, type as entityType, details as description "
    "| table entityId, name, entityType, description"
)


def _release_tarball(workdir):
    local = os.environ.get("UPGRADE_FROM")
    if local:
        return local
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not repo:
        pytest.fail("set UPGRADE_FROM, or GITHUB_REPOSITORY (and GITHUB_TOKEN) to fetch the latest release")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "km-upgrade-test"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/releases/latest", headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        release = json.loads(r.read())
    assets = [a for a in release["assets"] if a["name"].startswith(APP + "-") and a["name"].endswith(".tar.gz")]
    assert assets, f"release {release.get('tag_name')} has no {APP} tarball"
    path = os.path.join(workdir, assets[0]["name"])
    req = urllib.request.Request(assets[0]["url"], headers={**headers, "Accept": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=300) as r, open(path, "wb") as f:
        f.write(r.read())
    return path


def _new_tarball():
    path = os.environ.get("NEW_TARBALL")
    if path:
        return path
    found = glob.glob(os.path.join(ROOT, "dist", f"{APP}-*.tar.gz"))
    assert len(found) == 1, f"expected one tarball in dist/, found {found}"
    return found[0]


def _tar_member(tarball, name):
    """Bytes of <app>/<name> inside a tarball."""
    with tarfile.open(tarball) as t:
        f = t.extractfile(f"{APP}/{name}")
        assert f is not None, f"{name} is not a file in {tarball}"
        return f.read()


def _version(tarball):
    """[launcher] version from the tarball's default/app.conf."""
    section = None
    for line in _tar_member(tarball, "default/app.conf").decode().splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == "[launcher]" and line.replace(" ", "").startswith("version="):
            return line.split("=", 1)[1].strip()
    raise AssertionError(f"no [launcher] version in {tarball}")


def _sh(script, **kw):
    rc, out = docker_exec(CONTAINER, script, **kw)
    assert rc == 0, f"{script!r} failed: {out[-2000:]}"
    return out


def _app_file(rel):
    """A file under the installed app, read straight off the container's disk."""
    rc, out = docker_exec(CONTAINER, f"cat '{APP_DIR}/{rel}'")
    return out if rc == 0 else None


def _app_sha256(rel):
    rc, out = docker_exec(CONTAINER, f"sha256sum '{APP_DIR}/{rel}'")
    return out.split()[0] if rc == 0 else None


def install(splunk, tarball, update):
    """Install a tarball with Splunk's app installer (what Manage Apps > Install app
    from file does), restart, and return the version Splunk then reports."""
    name = os.path.basename(tarball)
    _sh("rm -r -f /tmp/km-upgrade-src && mkdir -p /tmp/km-upgrade-src")
    p = subprocess.run(["docker", "cp", tarball, f"{CONTAINER}:/tmp/km-upgrade-src/{name}"],
                       capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stderr
    _sh("chown -R splunk:splunk /tmp/km-upgrade-src")
    data = {"name": f"/tmp/km-upgrade-src/{name}", "filename": "true"}
    if update:
        data["update"] = "true"
    st, body = splunk.request("POST", "/services/apps/local", params={"output_mode": "json"}, data=data,
                              timeout=600)
    assert st in (200, 201), f"installing {name} (update={update}) -> {st}: {body[:600]}"
    rc, out = docker_exec(CONTAINER, "/opt/splunk/bin/splunk restart --accept-license --answer-yes --no-prompt",
                          user="splunk", timeout=900)
    assert rc == 0, f"splunk restart failed: {out[-2000:]}"
    wait_ready(splunk)
    st, body = splunk.request("GET", f"/services/apps/local/{APP}", params={"output_mode": "json"})
    assert st == 200, f"{APP} not installed: {st} {body[:300]}"
    return json.loads(body)["entry"][0]["content"].get("version")


def _upload_lookup(splunk, name, text):
    """Settings > Lookups > Lookup table files > New: the browser uploads the file to
    var/run/splunk/lookup_tmp, then the form posts its path to data/lookup-table-files."""
    staged = f"/opt/splunk/var/run/splunk/lookup_tmp/{name}"
    _sh(f"mkdir -p /opt/splunk/var/run/splunk/lookup_tmp && cat > '{staged}' && chown -R splunk:splunk "
        "/opt/splunk/var/run/splunk/lookup_tmp", stdin=text)
    st, body = splunk.request("POST", f"{NS}/data/lookup-table-files", params={"output_mode": "json"},
                              data={"name": name, "eai:data": staged})
    assert st in (200, 201), f"upload {name} -> {st}: {body[:500]}"


def _customise(splunk):
    _upload_lookup(splunk, ENTITIES_FILE, ENTITIES_CSV)
    _upload_lookup(splunk, RELATIONSHIPS_FILE, RELATIONSHIPS_CSV)
    for definition, filename in (("entities_lookup", ENTITIES_FILE), ("relationships_lookup", RELATIONSHIPS_FILE)):
        st, body = splunk.request("POST", f"{NS}/data/transforms/lookups/{definition}",
                                  params={"output_mode": "json"}, data={"filename": filename})
        assert st == 200, f"edit lookup definition {definition} -> {st}: {body[:500]}"
    st, body = splunk.request("POST", f"{NS}/admin/macros/{MACRO}", params={"output_mode": "json"},
                              data={"definition": MACRO_DEFINITION})
    assert st == 200, f"edit macro {MACRO} -> {st}: {body[:500]}"
    st, body = splunk.request("POST", f"{NS}/admin/macros/{MACRO}/acl", params={"output_mode": "json"},
                              data={"sharing": "global", "owner": "nobody", "perms.read": "*",
                                    "perms.write": "admin"})
    assert st == 200, f"share macro {MACRO} globally -> {st}: {body[:500]}"


def _md5(text):
    return hashlib.md5(text.encode()).hexdigest()


def _observe(splunk):
    """What the app's pages would get, and what is on disk, right now."""
    entities = splunk.search(f"| `{MACRO}`")
    joined = splunk.search("| `knowledge_graph_join`")
    # The explorer's own query for one node (services/splunkService.ts), built here.
    node = "upg-alpha"
    node_filter = f'in(md5(source),"{_md5(node)}") OR in(md5(target),"{_md5(node)}")'
    escaped = node_filter.replace('"', '\\"')
    rels = splunk.search(f'| `get_relationships_for_nodes(node_filter="{escaped}")`')
    acl = splunk.get_json(f"{NS}/admin/macros/{MACRO}")["entry"][0]["acl"]
    return {
        "entities": sorted((r.get("entityId"), r.get("name"), r.get("entityType")) for r in entities),
        "joined": sorted((r.get("source"), r.get("target"), r.get("label"), r.get("source_name"),
                          r.get("target_name"), r.get("isAnomaly")) for r in joined),
        "node_rels": sorted((r.get("source"), r.get("target"), r.get("label")) for r in rels),
        "acl": {"sharing": acl.get("sharing"), "perms": acl.get("perms")},
        "local_macros": _app_file("local/macros.conf"),
        "local_transforms": _app_file("local/transforms.conf"),
        "local_meta": _app_file("metadata/local.meta"),
        "lookup_sha": {f: _app_sha256(f"lookups/{f}") for f in (ENTITIES_FILE, RELATIONSHIPS_FILE)},
        "shipped_entities_sha": _app_sha256("lookups/entities.csv"),
        "ls_app": _sh(f"ls -la {APP_DIR} {APP_DIR}/lookups {APP_DIR}/local {APP_DIR}/metadata 2>&1 || true"),
    }


@pytest.fixture(scope="module")
def upgrade():
    release_skip.skip_if_build_is_release()  # this build IS the latest release: nothing to upgrade from
    splunk = Splunk()
    work = tempfile.mkdtemp(prefix="km_upgrade_")
    release = _release_tarball(work)
    new = _new_tarball()
    out = {"release_version": _version(release), "new_version": _version(new),
           "new_bundles": b"".join(_tar_member(new, f"appserver/static/pages/{p}.js")
                                   for p in ("start", "finder")).decode("utf-8", "replace"),
           "new_start_js_sha": hashlib.sha256(_tar_member(new, "appserver/static/pages/start.js")).hexdigest()}
    st, _ = splunk.request("GET", f"/services/apps/local/{APP}")
    assert st == 404, f"{APP} is already installed ({st}): this test needs a Splunk without it"
    out["installed_release"] = install(splunk, release, update=False)
    _customise(splunk)
    _sh(f"cat > {APP_DIR}/lookups/entities.csv", stdin=README_ENTITIES_CSV)
    out["before"] = _observe(splunk)
    out["installed_new"] = install(splunk, new, update=True)
    out["after"] = _observe(splunk)
    out["start_js_sha"] = _app_sha256("appserver/static/pages/start.js")
    print(json.dumps({k: v for k, v in out.items() if k not in ("before", "after", "new_bundles")}, indent=1))
    print("before:", json.dumps(out["before"], indent=1))
    print("after:", json.dumps(out["after"], indent=1))
    return out


def _expected():
    ents = parse_csv(ENTITIES_CSV)
    names = {e["id"]: e["label"] for e in ents}
    rels = parse_csv(RELATIONSHIPS_CSV)
    return {
        "entities": sorted((e["id"], e["label"], e["type"]) for e in ents if e["type"] != "decoy"),
        "joined": sorted((r["source"], r["target"], r["label"], names[r["source"]], names[r["target"]],
                          r["isAnomaly"]) for r in rels),
        "node_rels": sorted((r["source"], r["target"], r["label"]) for r in rels
                            if "upg-alpha" in (r["source"], r["target"])),
        "lookup_sha": {ENTITIES_FILE: hashlib.sha256(ENTITIES_CSV.encode()).hexdigest(),
                       RELATIONSHIPS_FILE: hashlib.sha256(RELATIONSHIPS_CSV.encode()).hexdigest()},
    }


def _diag(u, phase):
    return f"\nrelease {u['release_version']} -> build {u['new_version']}\n{phase}: " + json.dumps(u[phase], indent=1)


def test_each_version_was_really_installed(upgrade):
    assert upgrade["installed_release"] == upgrade["release_version"], _diag(upgrade, "before")
    assert upgrade["installed_new"] == upgrade["new_version"], _diag(upgrade, "after")
    assert upgrade["release_version"] != upgrade["new_version"], "release and build have the same version"


def test_the_builds_pages_are_what_splunk_now_serves(upgrade):
    # The page bundle on disk is this build's, byte for byte (not the release's left behind).
    assert upgrade["start_js_sha"] == upgrade["new_start_js_sha"], _diag(upgrade, "after")


def test_the_release_used_the_customisation(upgrade):
    # Positive control: before the upgrade, the release's searches return the uploaded data
    # through the edited definitions and macro. Without it, "still there" proves nothing.
    want, got = _expected(), upgrade["before"]
    for key in ("entities", "joined", "node_rels"):
        assert [list(x) for x in got[key]] == [list(x) for x in want[key]], key + _diag(upgrade, "before")
    assert got["acl"]["sharing"] == "global", _diag(upgrade, "before")


@pytest.mark.parametrize("key", ["entities", "joined", "node_rels"])
def test_the_new_build_still_returns_the_customised_data(upgrade, key):
    # entities: the edited macro (the decoy row is filtered out only by the edit);
    # joined and node_rels: the edited lookup definitions and the uploaded files, through
    # the macros the explorer and the Relationship Finder call.
    want = _expected()[key]
    assert [list(x) for x in upgrade["after"][key]] == [list(x) for x in want], key + _diag(upgrade, "after")


def test_uploaded_lookup_files_are_unchanged_on_disk(upgrade):
    assert upgrade["after"]["lookup_sha"] == _expected()["lookup_sha"], _diag(upgrade, "after")


def test_local_conf_edits_are_still_on_disk(upgrade):
    macros, transforms = upgrade["after"]["local_macros"] or "", upgrade["after"]["local_transforms"] or ""
    assert f"[{MACRO}]" in macros and 'where type!="decoy"' in macros, _diag(upgrade, "after")
    for definition, filename in (("entities_lookup", ENTITIES_FILE), ("relationships_lookup", RELATIONSHIPS_FILE)):
        section = transforms.split(f"[{definition}]", 1)
        assert len(section) == 2 and f"filename = {filename}" in section[1].split("\n[", 1)[0], _diag(upgrade, "after")


def test_macro_sharing_survived(upgrade):
    assert upgrade["after"]["acl"]["sharing"] == "global", _diag(upgrade, "after")
    meta = upgrade["after"]["local_meta"] or ""
    assert f"[macros/{MACRO}]" in meta and "export = system" in meta.split(f"[macros/{MACRO}]", 1)[1], \
        _diag(upgrade, "after")


def test_the_new_build_still_calls_the_customised_macros(upgrade):
    # The customisation only matters if this build's pages still call those macros by
    # those names: a build that renamed one would ignore the admin's edit and fall back
    # to its own default without any check above noticing. Read from the shipped bundles.
    for name in ("`get_unique_entities`", "`get_relationships_for_nodes(node_filter="):
        assert name in upgrade["new_bundles"], f"this build's pages no longer call {name}"


# REAL FAULT (README.md "Customizing Data", step 2): the README tells admins to put their
# own entities.csv and relationships.csv over the shipped ones in the app's lookups/
# directory. Splunk's installer (update=true) writes the package's lookups/ over them, so
# an upgrade silently puts the sample data back. Uploaded lookups under their own names,
# with the lookup definitions repointed (tested above), do survive.
@pytest.mark.xfail(strict=True, reason=(
    "REAL FAULT: the README's route (replace lookups/entities.csv in place) is overwritten "
    "by the shipped sample file on every upgrade"))
def test_readme_route_replaced_shipped_lookup_survives(upgrade):
    # README "Customizing Data": put your own entities.csv in the app's lookups directory.
    want = hashlib.sha256(README_ENTITIES_CSV.encode()).hexdigest()
    assert upgrade["before"]["shipped_entities_sha"] == want, _diag(upgrade, "before")
    assert upgrade["after"]["shipped_entities_sha"] == want, _diag(upgrade, "after")
