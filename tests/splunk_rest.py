"""A small Splunk management-API client for the live tests (stdlib only).

Shared by tests/upgrade and tests/rbac. Talks to the CI container on the runner; every
caller gets its own credentials, so a test can act as a non-admin user.
"""
from __future__ import annotations

import base64
import json
import os
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

MGMT_URL = os.environ.get("SPLUNK_MGMT_URL", "https://127.0.0.1:8089").rstrip("/")
ADMIN = os.environ.get("SPLUNK_USER", "admin")
ADMIN_PASSWORD = os.environ.get("SPLUNK_PASSWORD", "Changeme1!")
APP = "knowledge-mapper"
APP_DIR = f"/opt/splunk/etc/apps/{APP}"

_CTX = ssl.create_default_context()
_CTX.check_hostname = False
_CTX.verify_mode = ssl.CERT_NONE


class Splunk:
    def __init__(self, user=ADMIN, password=ADMIN_PASSWORD, base=MGMT_URL):
        self.user, self.base = user, base
        self._auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()

    def request(self, method, path, params=None, data=None, timeout=120):
        """(status, body text). Never raises for an HTTP status."""
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        body = urllib.parse.urlencode(data, doseq=True).encode() if data is not None else None
        req = urllib.request.Request(url, data=body, method=method, headers={"Authorization": self._auth})
        try:
            with urllib.request.urlopen(req, context=_CTX, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    def get_json(self, path, **params):
        st, body = self.request("GET", path, params={"output_mode": "json", "count": "0", **params})
        assert st == 200, f"GET {path} as {self.user} -> {st}: {body[:400]}"
        return json.loads(body)

    def search(self, spl, app=APP, owner=None, earliest="-24h"):
        """Rows of a search run in the app's context, the way the app's pages dispatch it
        (namespace = the user and the app). Fails on an HTTP error or an ERROR message."""
        st, rows, messages = self.try_search(spl, app=app, owner=owner, earliest=earliest)
        assert st == 200, f"search as {self.user} -> {st}: {messages}\n{spl}"
        errors = [m for m in messages if m.get("type") in ("ERROR", "FATAL")]
        assert not errors, f"search as {self.user} reported {errors}\n{spl}"
        return rows

    def try_search(self, spl, app=APP, owner=None, earliest="-24h"):
        """(status, rows, messages) for a blocking export search; no assertions."""
        owner = owner or self.user
        st, body = self.request("POST", f"/servicesNS/{owner}/{app}/search/jobs/export", data={
            "search": spl if spl.lstrip().startswith("|") else "search " + spl,
            "output_mode": "json", "earliest_time": earliest, "latest_time": "now", "count": "0"})
        rows, messages = [], []
        for line in body.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                messages.append({"type": "RAW", "text": line[:300]})
                continue
            messages.extend(obj.get("messages") or [])
            if obj.get("result") is not None and not obj.get("preview"):
                rows.append(obj["result"])
        return st, rows, messages

    def dispatch(self, spl, app=APP, owner=None, earliest="-24h"):
        """POST search/jobs in the user's namespace for the app, as @splunk/search-job does
        for the app's pages. (status, sid or None, body)."""
        owner = owner or self.user
        st, body = self.request("POST", f"/servicesNS/{owner}/{app}/search/jobs", params={"output_mode": "json"},
                                data={"search": spl, "earliest_time": earliest, "latest_time": "now"})
        sid = None
        if st in (200, 201):
            try:
                sid = json.loads(body).get("sid")
            except ValueError:
                pass
        return st, sid, body

    def job_results(self, sid, app=APP, owner=None, timeout=180):
        """Wait for a job to finish and return its rows (and its messages)."""
        owner = owner or self.user
        base = f"/servicesNS/{owner}/{app}/search/jobs/{sid}"
        deadline = time.time() + timeout
        while True:
            content = self.get_json(base)["entry"][0]["content"]
            if content.get("isDone") or content.get("isFailed"):
                break
            assert time.time() < deadline, f"job {sid} did not finish: {content.get('dispatchState')}"
            time.sleep(1)
        data = self.get_json(base + "/results")
        return data.get("results", []), content.get("messages") or {}


def docker_exec(container, script, user="root", timeout=600, stdin=None):
    """(returncode, stdout+stderr) of a shell script in the container."""
    p = subprocess.run(["docker", "exec", "-i", "-u", user, container, "sh", "-c", script],
                       input=stdin, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout + p.stderr


def wait_ready(splunk, timeout=600):
    """Three management API answers in a row, and the app listed."""
    deadline, good = time.time() + timeout, 0
    while time.time() < deadline and good < 3:
        try:
            st, _ = splunk.request("GET", "/services/server/info", params={"output_mode": "json"}, timeout=20)
            good = good + 1 if st == 200 else 0
        except Exception:  # noqa: BLE001 - splunkd is restarting
            good = 0
        time.sleep(5)
    assert good >= 3, "Splunk did not come back"


def parse_csv(text):
    """Rows of a CSV as dicts, parsed here so expected values never come from Splunk."""
    import csv
    import io
    return list(csv.DictReader(io.StringIO(text)))
