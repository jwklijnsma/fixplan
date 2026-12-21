"""Single sign-on (fixplan/oidc.py + the /auth/* routes) against a fake OIDC provider."""
import base64
import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

import pytest

from fixplan.oidc import OIDC, OIDCError
from fixplan.web import App, make_handler


def _jwt(claims: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{enc({'alg': 'RS256'})}.{enc(claims)}.sig"


class FakeIdP:
    """Discovery + token endpoint. The test sets the claims the next token carries."""

    def __init__(self):
        self.claims: dict = {}
        self.token_status = 200
        self.last_token_request: dict = {}
        idp = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, data):
                body = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path.endswith("/.well-known/openid-configuration"):
                    return self._json(200, {"issuer": idp.issuer,
                                            "authorization_endpoint": idp.base + "/authorize",
                                            "token_endpoint": idp.base + "/token",
                                            "end_session_endpoint": idp.base + "/end"})
                self._json(404, {})

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                idp.last_token_request = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode()).items()}
                idp.last_token_request["auth"] = self.headers.get("Authorization", "")
                if idp.token_status != 200:
                    return self._json(idp.token_status, {"error": "invalid_grant"})
                self._json(200, {"access_token": "at", "id_token": _jwt(idp.claims)})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.issuer = self.base + "/application/o/fixplan/"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def idp():
    i = FakeIdP()
    yield i
    i.close()


@pytest.fixture
def web(idp, cfg, tmp_path):
    oidc = OIDC(idp.issuer, "fixplan", "s3cret", "http://fixplan.test", ["homelab-admins"],
                cookie="fixplan_session")
    app = App(cfg, "tok-123", tmp_path / "jobs", oidc)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield app, srv.server_address[1]
    app.stop.set()
    srv.shutdown()
    srv.server_close()


def get(port, path, cookie=""):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("GET", path, headers={"Cookie": cookie} if cookie else {})
    r = c.getresponse()
    body = r.read()
    return r.status, dict(r.getheaders()), body


def login(idp, port, groups=("homelab-admins",), nonce_override=None, iss=None, aud="fixplan", exp=None):
    status, h, _ = get(port, "/auth/login")
    assert status == 302
    q = parse_qs(urlparse(h["Location"]).query)
    assert q["code_challenge_method"] == ["S256"] and q["redirect_uri"] == ["http://fixplan.test/auth/callback"]
    idp.claims = {"iss": iss or idp.issuer, "aud": aud, "exp": exp or time.time() + 300,
                  "nonce": nonce_override or q["nonce"][0], "preferred_username": "akadmin",
                  "groups": list(groups)}
    return get(port, "/auth/callback?" + urlencode({"code": "c0de", "state": q["state"][0]})), q


def test_index_sends_browser_to_login(web):
    _, port = web
    status, h, _ = get(port, "/")
    assert status == 302 and h["Location"] == "/auth/login"
    # the token link is off while SSO is on (scripts use Authorization: Bearer); ?local=1 still gets the page
    assert get(port, "/?token=tok-123")[0] == 403
    assert get(port, "/?local=1")[0] in (200, 404)    # 404 = UI not built in this checkout


def test_full_login(web, idp):
    _, port = web
    (status, h, _), _q = login(idp, port)
    assert status == 302 and h["Location"] == "/"
    cookie = h["Set-Cookie"].split(";")[0]
    assert cookie.startswith("fixplan_session=") and "SameSite=Lax" in h["Set-Cookie"]
    assert idp.last_token_request["code_verifier"] and idp.last_token_request["code"] == "c0de"
    assert idp.last_token_request["auth"].startswith("Basic ")
    assert get(port, "/api/status", cookie)[0] == 200
    assert get(port, "/api/status")[0] == 401
    # logout ends the session and goes to the provider's end-session endpoint
    status, h, _ = get(port, "/auth/logout", cookie)
    assert status == 302 and h["Location"] == idp.base + "/end"
    assert get(port, "/api/status", cookie)[0] == 401


def test_state_is_single_use(web, idp):
    _, port = web
    (status, _, _), q = login(idp, port)
    assert status == 302
    again = get(port, "/auth/callback?" + urlencode({"code": "c0de", "state": q["state"][0]}))
    assert again[0] == 403


@pytest.mark.parametrize("kw", [{"groups": ("users",)}, {"nonce_override": "evil"},
                                {"iss": "http://evil/"}, {"aud": "other"}, {"exp": 1}])
def test_bad_tokens_are_refused(web, idp, kw):
    _, port = web
    (status, h, _body), _ = login(idp, port, **kw)
    assert status == 403 and "Set-Cookie" not in h


def test_token_endpoint_error(web, idp):
    _, port = web
    idp.token_status = 400
    (status, _, _), _ = login(idp, port)
    assert status == 403


def test_bearer_token_still_works(web):
    _, port = web
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("GET", "/api/status", headers={"Authorization": "Bearer tok-123"})
    assert c.getresponse().status == 200


def test_open_redirect_blocked(idp):
    o = OIDC(idp.issuer, "fixplan", "s", "http://x")
    o.login_url("//evil.example/")
    state = next(iter(o._pending))
    assert o._pending[state]["next"] == "/"


def test_from_env(monkeypatch, tmp_path):
    assert OIDC.from_env("FIXPLAN", "c") is None
    monkeypatch.setenv("FIXPLAN_OIDC_ISSUER", "https://idp/application/o/fixplan/")
    with pytest.raises(OIDCError):
        OIDC.from_env("FIXPLAN", "c")
    sf = tmp_path / "secret"
    sf.write_text("from-file\n")
    monkeypatch.setenv("FIXPLAN_OIDC_CLIENT_ID", "fixplan")
    monkeypatch.setenv("FIXPLAN_OIDC_CLIENT_SECRET_FILE", str(sf))
    monkeypatch.setenv("FIXPLAN_PUBLIC_URL", "https://fixplan.example/")
    monkeypatch.setenv("FIXPLAN_OIDC_ALLOWED_GROUPS", "a, b")
    o = OIDC.from_env("FIXPLAN", "c")
    assert o.client_secret == "from-file" and o.allowed_groups == ["a", "b"]
    assert o.redirect_uri == "https://fixplan.example/auth/callback"
    assert "Secure" in o.cookie_header("x")
