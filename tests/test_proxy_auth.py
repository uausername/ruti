"""Authenticated proxies must work without changing direct local-only routes."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

import pytest

from ruti import config, council, delegate, delegate_config, litellm_cfg


def test_key_file_and_environment_precedence(tmp_path, monkeypatch):
    monkeypatch.delenv("RUTI_PROXY_API_KEY", raising=False)
    assert config.proxy_headers() == {}
    (tmp_path / "proxy-api-key").write_text("sk-file\n")
    assert config.proxy_headers() == {"Authorization": "Bearer sk-file"}
    monkeypatch.setenv("RUTI_PROXY_API_KEY", "sk-env")
    assert config.proxy_headers() == {"Authorization": "Bearer sk-env"}
    monkeypatch.setenv("RUTI_PROXY_API_KEY", "sk-env\nInjected: value")
    with pytest.raises(ValueError, match="one line"):
        config.proxy_headers()


def test_proxy_credential_reaches_child_but_not_local_only(monkeypatch):
    monkeypatch.setenv("RUTI_PROXY_API_KEY", "sk-test")
    monkeypatch.delenv("OPENCODE_CONFIG_CONTENT", raising=False)
    _, env = delegate_config.environment("run-auth")
    data = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert data["provider"]["ruti-router"]["options"]["apiKey"] == "sk-test"
    assert data["provider"]["ruti-router"]["options"]["headers"]["x-ruti-run-id"] == "run-auth"
    _, env = delegate_config.environment("run-local", local_alias="local-test")
    data = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert "sk-test" not in env["OPENCODE_CONFIG_CONTENT"]
    assert set(data["provider"]) == {"ruti-local-only"}


def test_authenticated_model_list_probe_warmup_and_council(monkeypatch):
    monkeypatch.setenv("RUTI_PROXY_API_KEY", "sk-integration")
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, data):
            seen.append((self.path, self.headers.get("Authorization")))
            if self.headers.get("Authorization") != "Bearer sk-integration":
                self.send_response(401)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

        def do_GET(self):
            self.reply({"data": [{"id": "model-test"}]})

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.reply({"model": "model-test", "choices": [{"message": {"content": "ok"}}]})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    for module in [delegate, council, litellm_cfg]:
        monkeypatch.setattr(module, "PROXY_BASE", base)
    try:
        assert litellm_cfg.liveliness()
        assert litellm_cfg.served_models() == ["model-test"]
        assert litellm_cfg.warm_up("model-test")
        assert delegate.probe("model-test").model == "model-test"
        assert council.ask("model-test", "say ok").ok
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert len(seen) == 5
    assert all(auth == "Bearer sk-integration" for _, auth in seen)
