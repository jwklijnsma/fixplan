"""Named Ollama servers (amd / nvidia): config, CLI flag and the web UI picker."""

from http.server import ThreadingHTTPServer
import threading

import pytest

from fixplan import servers
from fixplan.config import load_config
from fixplan.web import App, make_handler

from mock_ollama import MockOllama
from test_web import DOCKERFILE, TOKEN, call, wait


@pytest.fixture
def env(monkeypatch, tmp_path):
    for var in ("OLLAMA_HOST", "OLLAMA_SERVERS", "OLLAMA_SERVER",
                "FIXPLAN_OLLAMA_SERVERS", "FIXPLAN_OLLAMA_SERVER", "FIXPLAN_OLLAMA_HOST"):
        monkeypatch.delenv(var, raising=False)
    missing = tmp_path / "none.yml"
    missing.write_text("{}\n")
    return monkeypatch, str(missing)


def test_parse_servers():
    want = {"amd": "http://192.168.1.206:11434", "nvidia": "http://192.168.1.177:11434"}
    assert servers.parse_servers("amd=192.168.1.206:11434,nvidia=http://192.168.1.177:11434/") == want
    assert servers.parse_servers({"amd": "http://192.168.1.206:11434",
                                  "nvidia": {"url": "http://192.168.1.177:11434"}}) == want
    assert servers.parse_servers("--x=http://a,nope") == {}


def test_env_flag_and_host_precedence(env, tmp_path):
    mp, conf = env
    mp.setenv("OLLAMA_SERVERS", "amd=http://a:11434,nvidia=http://n:11434")
    mp.setenv("OLLAMA_SERVER", "amd")
    cfg, w = load_config(conf)
    assert not w and cfg.ollama_server == "amd" and cfg.ollama_host == "http://a:11434"
    cfg, _ = load_config(conf, {"ollama_server": "nvidia"})
    assert cfg.ollama_host == "http://n:11434"
    cfg, _ = load_config(conf, {"ollama_host": "http://other:11434"})
    assert cfg.ollama_host == "http://other:11434" and cfg.ollama_server == ""
    cfg, w = load_config(conf, {"ollama_server": "intel"})
    assert cfg.ollama_server == "" and any("intel" in x for x in w)


def test_yaml_config(env, tmp_path):
    _, _ = env
    f = tmp_path / "fp.yml"
    f.write_text("ollama_servers:\n  amd: http://a:11434\n  nvidia: http://n:11434\n"
                 "ollama_server: nvidia\n")
    cfg, w = load_config(str(f))
    assert not w and cfg.ollama_host == "http://n:11434"


def test_web_picker(env, tmp_path, cfg):
    with MockOllama() as a, MockOllama() as n:
        cfg.ollama_servers = {"amd": a.url, "nvidia": n.url, "down": "http://127.0.0.1:9"}
        cfg.ollama_server = "amd"
        cfg.ollama_host = a.url
        app = App(cfg, TOKEN, tmp_path / "jobs")
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{httpd.server_address[1]}"
        try:
            _, st = call(url + "/api/status")
            assert st["server"] == "amd" and st["ollama_host"] == a.url
            by = {s["name"]: s for s in st["servers"]}
            assert by["amd"]["ollama"] and by["down"]["ollama"] is None
            code, r = call(url + "/api/settings", "POST", {"server": "nvidia"})
            assert code == 200 and r == {"server": "nvidia", "server_source": "ui"}
            _, st = call(url + "/api/status")
            assert st["server"] == "nvidia" and st["ollama_host"] == n.url
            # a new plan goes to the NVIDIA box
            before = len(n.calls)
            _, job = call(url + "/api/jobs", "POST", {"text": DOCKERFILE, "text_name": "Dockerfile"})
            j = wait(url, job["id"])
            assert j["status"] == "done" and len(n.calls) > before
            # only configured names; never a URL
            for bad in ("intel", "http://evil:11434"):
                assert call(url + "/api/settings", "POST", {"server": bad})[0] == 400
            call(url + "/api/settings", "POST", {"server": ""})
            assert app.server == "amd"
        finally:
            app.stop.set()
            httpd.shutdown()
            httpd.server_close()
