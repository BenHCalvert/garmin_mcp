"""Tests for remote sign-in, over the real HTTP app with Garmin mocked."""

import base64
import hashlib
import importlib
import json
import re
import time
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

import remote_auth
import server

URL = "https://garmin-mcp.example.ts.net"
PASSWORD = "correct horse battery"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
HEADERS = {"Accept": "application/json, text/event-stream"}


@pytest.fixture
def load(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_PUBLIC_URL", URL)
    monkeypatch.setenv("MCP_PASSWORD", PASSWORD)
    monkeypatch.setenv("MCP_AUTH_STATE", str(tmp_path / "auth.json"))

    def _load():
        module = importlib.reload(server)
        return module, TestClient(module.mcp.streamable_http_app(), base_url=URL, follow_redirects=False)

    yield _load
    monkeypatch.undo()
    importlib.reload(server)


def register(web, uri=CALLBACK):
    return web.post("/register", json={
        "client_name": "Claude", "redirect_uris": [uri], "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
    })


def start_login(web, client_id, **extra):
    r = web.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "state": "xyz",
        "code_challenge": CHALLENGE, "code_challenge_method": "S256", "resource": f"{URL}/mcp", **extra,
    })
    assert r.status_code == 302
    return r.headers["location"]


def sign_in(web):
    client_id = register(web).json()["client_id"]
    login = start_login(web, client_id)
    request_id = re.search(r'name="request" value="([^"]+)"', web.get(login).text)[1]
    r = web.post("/login", data={"request": request_id, "password": PASSWORD})
    assert r.status_code == 302 and r.headers["location"].startswith(CALLBACK)
    query = parse_qs(urlparse(r.headers["location"]).query)
    assert query["state"] == ["xyz"]
    form = {"grant_type": "authorization_code", "code": query["code"][0], "client_id": client_id,
            "redirect_uri": CALLBACK, "code_verifier": VERIFIER, "resource": f"{URL}/mcp"}
    return client_id, form, web.post("/token", data=form)


def rpc(web, method, token=None, params=None, **headers):
    auth = {"Authorization": f"Bearer {token}"} if token else {}
    return web.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                    headers={**HEADERS, **auth, **headers})


def test_no_token_is_refused_and_points_to_sign_in(load):
    with load()[1] as web:
        r = rpc(web, "tools/list")
        assert r.status_code == 401 and "resource_metadata=" in r.headers["www-authenticate"]
        meta = web.get("/.well-known/oauth-protected-resource/mcp").json()
        assert meta["resource"] == f"{URL}/mcp"
        assert web.get("/.well-known/oauth-authorization-server").json()["code_challenge_methods_supported"] == ["S256"]


def test_full_sign_in_then_tool_call(load):
    module, web = load()
    module._client = MagicMock(spec=module.Garmin)
    module._client.get_user_profile.return_value = {"name": "Test"}
    with web:
        _, form, r = sign_in(web)
        token = r.json()["access_token"]
        assert len(rpc(web, "tools/list", token).json()["result"]["tools"]) == 29
        out = rpc(web, "tools/call", token, {"name": "garmin_get_user_profile", "arguments": {}}).json()
        assert "Test" in out["result"]["content"][0]["text"]
        assert web.post("/token", data=form).status_code == 400  # codes work once
        assert rpc(web, "tools/list", "nope").status_code == 401


def test_refresh_survives_restart_and_password_change_signs_out(load, monkeypatch, tmp_path):
    with load()[1] as web:
        client_id, _, r = sign_in(web)
    assert r.json()["access_token"] not in (tmp_path / "auth.json").read_text()
    form = {"grant_type": "refresh_token", "refresh_token": r.json()["refresh_token"], "client_id": client_id}
    with load()[1] as web:
        new = web.post("/token", data=form)
        assert new.status_code == 200 and rpc(web, "tools/list", new.json()["access_token"]).status_code == 200
        future = time.time() + remote_auth.REFRESH_GRACE + 1
        monkeypatch.setattr(remote_auth.time, "time", lambda: future)
        assert web.post("/token", data=form).json()["error"] == "invalid_grant"
    monkeypatch.setenv("MCP_PASSWORD", "a different password")
    with load()[1] as web:
        assert rpc(web, "tools/list", new.json()["access_token"]).status_code == 401


def test_wrong_passwords_lock_sign_in(load):
    with load()[1] as web:
        login = start_login(web, register(web).json()["client_id"])
        data = {"request": parse_qs(urlparse(login).query)["request"][0], "password": "wrong"}
        assert [web.post("/login", data=data).status_code for _ in range(6)] == [401] * 5 + [429]
        assert web.post("/login", data={**data, "password": PASSWORD}).status_code == 429


def test_only_claude_can_register(load):
    with load()[1] as web:
        assert register(web, "https://evil.example/callback").status_code == 400
        assert register(web, "https://claude.ai.evil.example/api/mcp/auth_callback").status_code == 400
        assert register(web, "http://localhost:3118/callback").status_code == 201


def test_other_hosts_are_refused(load):
    with load()[1] as web:
        _, _, r = sign_in(web)
        assert rpc(web, "tools/list", r.json()["access_token"], Host="evil.example").status_code == 421


def test_short_password_refuses_to_start(monkeypatch):
    monkeypatch.setenv("MCP_PASSWORD", "short")
    with pytest.raises(SystemExit):
        remote_auth.remote_settings(URL)
