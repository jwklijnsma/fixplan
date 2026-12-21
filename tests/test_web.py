import base64
from http.server import ThreadingHTTPServer
import io
import json
import threading
import time
import urllib.error
import urllib.request
import zipfile

import pytest

from fixplan.web import App, make_handler, serve

from conftest import DEPLOY, DOCKERFILE, LOG

TOKEN = "t0ken-for-tests"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


@pytest.fixture
def server(tmp_path, cfg, ollama):
    cfg.ollama_host = ollama.url
    app = App(cfg, TOKEN, tmp_path / "jobs")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield url, app
    app.stop.set()
    httpd.shutdown()
    httpd.server_close()


def call(url, method="GET", body=None, token=TOKEN, headers=None, csrf=True, cookie=None):
    h = {"Content-Type": "application/json", **(headers or {})}
    if csrf and method != "GET":
        h["X-Fixplan"] = "1"
    if cookie:
        h["Cookie"] = cookie
    elif token:
        h["Authorization"] = "Bearer " + token
    data = json.dumps(body).encode() if body is not None else (b"" if method != "GET" else None)
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if "json" in r.headers.get("Content-Type", "") else raw.decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def wait(url, jid):
    for _ in range(200):
        _, j = call(f"{url}/api/jobs/{jid}")
        if j["status"] not in ("queued", "running"):
            return j
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def b64(s) -> str:
    return base64.b64encode(s.encode() if isinstance(s, str) else s).decode()


def test_status(server):
    url, _ = server
    code, st = call(url + "/api/status")
    assert code == 200 and st["ollama"] and st["model_available"] and st["auth"]
    assert st["models"] == ["qwen2.5-coder:14b"] and "shellcheck" in st["linters"]


def test_upload_files_and_paste(server):
    url, app = server
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("repo/k8s/deploy.yaml", DEPLOY)
        z.writestr("repo/Dockerfile", DOCKERFILE)
    code, job = call(url + "/api/jobs", "POST", {
        "files": [{"name": "repo.zip", "data": b64(buf.getvalue())}],
        "text": LOG, "text_name": "app.log", "goal": "run on OpenShift", "language": "en"})
    assert code == 202 and job["status"] in ("queued", "running")
    j = wait(url, job["id"])
    assert j["status"] == "done", j
    assert j["plan"]["steps"] and j["goal"] == "run on OpenShift" and j["counts"]["high"] >= 1
    assert {f["path"] for f in j["plan"]["files"]} == {"k8s/deploy.yaml", "Dockerfile", "app.log"}
    assert any("received 3 file(s)" in ln for ln in j["lines"]) and any("✓" in ln for ln in j["lines"])
    code, f = call(f"{url}/api/jobs/{job['id']}/file?path=k8s/deploy.yaml")
    assert code == 200 and "containerPort" in f["content"]
    assert call(f"{url}/api/jobs/{job['id']}/file?path=../../etc/passwd")[0] == 404
    code, md = call(f"{url}/api/jobs/{job['id']}/plan.md")
    assert code == 200 and "## Plan" in md
    code, jobs = call(url + "/api/jobs")
    assert [x["id"] for x in jobs["jobs"]] == [job["id"]]
    # kept on disk and loaded again by a new App (snippets too)
    app2 = App(app.cfg, TOKEN, app.data_dir)
    j2 = app2.jobs[job["id"]]
    assert j2.plan["title"] == j["plan"]["title"] and "FROM" in app2.file_text(j2, "Dockerfile")
    app2.stop.set()
    assert call(f"{url}/api/jobs/{job['id']}/delete", "POST")[0] == 200
    assert not (app.data_dir / job["id"]).exists()


def test_rules_only(server):
    url, _ = server
    _, job = call(url + "/api/jobs", "POST", {"text": DOCKERFILE, "text_name": "Dockerfile", "no_llm": True})
    j = wait(url, job["id"])
    assert j["plan"]["generator"] == "rules" and j["rules_only"]


def test_model_setting(server):
    url, app = server
    code, r = call(url + "/api/settings", "POST", {"model": "llama3.1:8b"})
    assert code == 200 and r["model_source"] == "ui" and app.model == "llama3.1:8b"
    _, st = call(url + "/api/status")
    assert st["model"] == "llama3.1:8b" and st["model_available"] is False
    assert call(url + "/api/settings", "POST", {"model": "bad name;rm"})[0] == 400
    call(url + "/api/settings", "POST", {"model": ""})
    assert app.model == app.default_model


def test_cancel_queued(server):
    url, app = server
    app.stop.set()            # stop the worker so the job stays queued
    time.sleep(0.6)
    _, job = call(url + "/api/jobs", "POST", {"text": DOCKERFILE, "text_name": "Dockerfile"})
    assert job["position"] == 1
    code, j = call(f"{url}/api/jobs/{job['id']}/cancel", "POST")
    assert code == 200 and j["status"] == "cancelled"
    assert call(f"{url}/api/jobs/{job['id']}/cancel", "POST")[0] == 409


def test_bad_requests(server):
    url, _ = server
    assert call(url + "/api/jobs", "POST", {})[0] == 400
    assert call(url + "/api/jobs", "POST", {"files": [{"name": "x", "data": "!!notbase64"}]})[0] == 400
    assert call(url + "/api/jobs", "POST", {"text": "x"}, headers={"Content-Type": "text/plain"})[0] == 415
    assert call(url + "/api/jobs/0123456789abcdef")[0] == 404
    assert call(url + "/nope")[0] == 404


def test_auth(server):
    url, _ = server
    assert call(url + "/api/jobs", token=None)[0] == 401
    assert call(url + "/api/jobs", token="wrong")[0] == 401
    assert call(url + "/healthz", token=None)[0] == 200
    # cookie flow: ?token= sets an HttpOnly cookie and redirects
    opener = urllib.request.build_opener(NoRedirect)
    try:
        opener.open(f"{url}/?token={TOKEN}")
        raise AssertionError("expected a redirect")
    except urllib.error.HTTPError as e:
        assert e.code == 302 and "HttpOnly" in e.headers["Set-Cookie"] and "SameSite=Strict" in e.headers["Set-Cookie"]
        cookie = e.headers["Set-Cookie"].split(";")[0]
    assert call(url + "/api/jobs", token=None, cookie=cookie)[0] == 200
    # a browser POST with only the cookie needs the CSRF header
    assert call(url + "/api/settings", "POST", {"model": ""}, token=None, cookie=cookie, csrf=False)[0] == 403
    assert call(url + "/api/settings", "POST", {"model": ""}, token=None, cookie=cookie)[0] == 200
    # login endpoint
    assert call(url + "/api/login", "POST", {"token": "nope"}, token=None)[0] == 401
    assert call(url + "/api/login", "POST", {"token": TOKEN}, token=None)[0] == 200


def test_static_files(server):
    url, _ = server
    with urllib.request.urlopen(url + "/") as r:
        body = r.read().decode()
        assert '<div id="root">' in body and "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    with urllib.request.urlopen(url + "/app.js") as r:
        assert r.headers["Content-Type"].startswith("text/javascript")
    assert call(url + "/../../etc/passwd")[0] == 404


def test_placeholder_token_refused(cfg, tmp_path, capsys):
    assert serve(cfg, port=0, token="changeme", data_dir=str(tmp_path)) == 2
    assert "example value" in capsys.readouterr().out


# ---------- token IP allowlist and token login off with SSO ----------
class _SsoStub:
    """Just enough of the OIDC client for the handler: nobody is signed in through it."""
    cookie = "sso_session"
    issuer = "https://sso.example.test/"

    def user(self, sid):
        return None

    def session(self, sid):
        return None


def test_token_ip_allowlist(server, monkeypatch):
    url, _ = server
    monkeypatch.delenv("FIXPLAN_API_ALLOWED_IPS", raising=False)
    assert call(url + "/api/status")[0] == 200  # off by default
    monkeypatch.setenv("FIXPLAN_API_ALLOWED_IPS", "203.0.113.0/24")  # the test client is 127.0.0.1
    assert call(url + "/api/status")[0] == 401
    monkeypatch.setenv("FIXPLAN_API_ALLOWED_IPS", "10.0.0.0/8, 127.0.0.1")
    assert call(url + "/api/status")[0] == 200
    monkeypatch.setenv("FIXPLAN_API_ALLOWED_IPS", "not-an-ip")  # only bad entries: nobody
    assert call(url + "/api/status")[0] == 401
    monkeypatch.setenv("FIXPLAN_API_ALLOWED_IPS", "203.0.113.0/24")
    assert call(url + "/api/login", "POST", {"token": TOKEN}, token=None)[0] == 403


def test_token_allowlist_proxy_header(server, monkeypatch):
    url, _ = server
    monkeypatch.setenv("FIXPLAN_API_ALLOWED_IPS", "198.51.100.7")
    monkeypatch.setenv("FIXPLAN_TRUST_PROXY", "1")
    ok = {"X-Forwarded-For": "1.2.3.4, 198.51.100.7"}  # last entry = added by the proxy
    assert call(url + "/api/status", headers=ok)[0] == 200
    assert call(url + "/api/status", headers={"X-Forwarded-For": "198.51.100.7, 1.2.3.4"})[0] == 401
    monkeypatch.delenv("FIXPLAN_TRUST_PROXY")
    assert call(url + "/api/status", headers=ok)[0] == 401  # header ignored without the option


def test_web_token_login_is_off_with_sso(server):
    url, app = server
    assert call(url + "/api/login-info", token=None)[1]["sso"] is False
    assert call(url + "/api/login", "POST", {"token": TOKEN}, token=None)[0] == 200
    app.oidc = _SsoStub()
    try:
        assert call(url + "/api/login-info", token=None)[1] == {"sso": True, "sso_url": "/auth/login"}
        assert call(url + "/api/login", "POST", {"token": TOKEN}, token=None)[0] == 403
        # a cookie from before is not accepted any more, the Bearer header for scripts is
        assert call(url + "/api/status", token=None, cookie="fixplan_token=" + TOKEN)[0] == 401
        assert call(url + "/api/status")[0] == 200
    finally:
        app.oidc = None
