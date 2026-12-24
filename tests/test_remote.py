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
BEN, KRIS = "ben@example.com", "kris@example.com"
PASSWORD, KRIS_PASSWORD = "correct horse battery", "a different long one"
STRANGER = {"Tailscale-Funnel-Request": "?1", "X-Forwarded-For": "203.0.113.66"}
CLAUDE = {"Tailscale-Funnel-Request": "?1", "X-Forwarded-For": "160.79.106.10"}
PHONE = {"Tailscale-User-Login": "ben@example.com", "X-Forwarded-For": "100.64.0.9"}
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
HEADERS = {"Accept": "application/json, text/event-stream"}


def set_people(monkeypatch, people):
    users = {e: {"salt": "s", "hash": remote_auth.hash_password(p, "s")} for e, p in people.items()}
    monkeypatch.setenv("MCP_USERS", json.dumps(users))


@pytest.fixture
def load(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_PUBLIC_URL", URL)
    set_people(monkeypatch, {BEN: PASSWORD, KRIS: KRIS_PASSWORD})
    monkeypatch.setenv("MCP_AUTH_STATE", str(tmp_path / "auth.json"))

    def _load():
        module = importlib.reload(server)
        return module, TestClient(
            remote_auth.Gate(module.mcp.streamable_http_app(), urlparse(URL).netloc),
            base_url=URL, follow_redirects=False, headers=CLAUDE,
        )

    yield _load
    monkeypatch.undo()
    importlib.reload(server)


def register(web, uri=CALLBACK):
    return web.post("/register", json={
        "client_name": "Claude", "redirect_uris": [uri], "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
    })


def as_phone(web):
    """The sign-in steps happen in the owner's browser, on the tailnet."""
    return TestClient(web.app, base_url=URL, follow_redirects=False, headers=PHONE)


def start_login(web, client_id, **extra):
    r = as_phone(web).get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "state": "xyz",
        "code_challenge": CHALLENGE, "code_challenge_method": "S256", "resource": f"{URL}/mcp", **extra,
    })
    assert r.status_code == 302
    return r.headers["location"]


def sign_in(web, password=PASSWORD):
    client_id = register(web).json()["client_id"]
    login = start_login(web, client_id)
    request_id = re.search(r'name="request" value="([^"]+)"', as_phone(web).get(login).text)[1]
    r = as_phone(web).post("/login", data={"request": request_id, "password": password})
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


def fake_garmin(module):
    for email in (BEN, KRIS):
        module._clients[email] = MagicMock(spec=module.Garmin)
        module._clients[email].get_user_profile.return_value = {"owner": email}


def test_no_token_is_refused_and_points_to_sign_in(load):
    with load()[1] as web:
        r = rpc(web, "tools/list")
        assert r.status_code == 401 and "resource_metadata=" in r.headers["www-authenticate"]
        meta = web.get("/.well-known/oauth-protected-resource/mcp").json()
        assert meta["resource"] == f"{URL}/mcp"
        assert web.get("/.well-known/oauth-authorization-server").json()["code_challenge_methods_supported"] == ["S256"]


def test_full_sign_in_then_tool_call(load):
    module, web = load()
    fake_garmin(module)
    with web:
        _, form, r = sign_in(web)
        token = r.json()["access_token"]
        assert len(rpc(web, "tools/list", token).json()["result"]["tools"]) == 29
        out = rpc(web, "tools/call", token, {"name": "garmin_get_user_profile", "arguments": {}}).json()
        assert BEN in out["result"]["content"][0]["text"]
        assert web.post("/token", data=form).status_code == 400  # codes work once
        assert rpc(web, "tools/list", "nope").status_code == 401


def owner(web, token):
    out = rpc(web, "tools/call", token, {"name": "garmin_get_user_profile", "arguments": {}}).json()
    return out["result"]["content"][0]["text"]


def refresh(web, client_id, token):
    return web.post("/token", data={"grant_type": "refresh_token", "refresh_token": token, "client_id": client_id})


def test_each_person_only_gets_their_own_garmin(load):
    module, web = load()
    fake_garmin(module)
    with web:
        ben_client, _, ben = sign_in(web)
        kris_client, _, kris = sign_in(web, KRIS_PASSWORD)
        ben, kris = ben.json(), kris.json()
        for _ in range(10):
            assert BEN in owner(web, ben["access_token"]) and KRIS not in owner(web, ben["access_token"])
            assert KRIS in owner(web, kris["access_token"]) and BEN not in owner(web, kris["access_token"])
        new = refresh(web, kris_client, kris["refresh_token"]).json()
        assert KRIS in owner(web, new["access_token"])
        # one person's connection can't refresh with the other's token
        assert refresh(web, ben_client, new["refresh_token"]).status_code == 400
    with pytest.raises(PermissionError):
        module._get_client()  # nobody signed in: no fallback to anyone's account


def test_refresh_survives_restart_and_password_change_signs_out_only_that_person(load, monkeypatch, tmp_path):
    with load()[1] as web:
        ben_client, _, ben = sign_in(web)
        _, _, kris = sign_in(web, KRIS_PASSWORD)
    saved = (tmp_path / "auth.json").read_text()
    assert ben.json()["access_token"] not in saved and ben.json()["refresh_token"] not in saved
    assert (tmp_path / "auth.json").stat().st_mode & 0o077 == 0
    with load()[1] as web:
        new = refresh(web, ben_client, ben.json()["refresh_token"])
        assert new.status_code == 200 and rpc(web, "tools/list", new.json()["access_token"]).status_code == 200
    set_people(monkeypatch, {BEN: "a brand new password", KRIS: KRIS_PASSWORD})
    with load()[1] as web:
        assert rpc(web, "tools/list", new.json()["access_token"]).status_code == 401
        assert rpc(web, "tools/list", kris.json()["access_token"]).status_code == 200


def test_replaying_an_old_refresh_token_signs_the_thief_and_connection_out(load, monkeypatch):
    with load()[1] as web:
        client_id, _, first = sign_in(web)
        old = first.json()["refresh_token"]
        new = refresh(web, client_id, old).json()
        assert refresh(web, client_id, old).status_code == 200  # brief grace for a dropped reply
        future = time.time() + remote_auth.REFRESH_GRACE + 5
        monkeypatch.setattr(remote_auth.time, "time", lambda: future)
        assert refresh(web, client_id, old).json()["error"] == "invalid_grant"
        assert rpc(web, "tools/list", new["access_token"]).status_code == 401
        assert refresh(web, client_id, new["refresh_token"]).status_code in (400, 401)


def test_wrong_passwords_lock_sign_in(load):
    with load()[1] as web:
        login = start_login(web, register(web).json()["client_id"])
        data = {"request": parse_qs(urlparse(login).query)["request"][0], "password": "wrong"}
        phone = as_phone(web)
        assert [phone.post("/login", data=data).status_code for _ in range(6)] == [401] * 5 + [429]
        assert phone.post("/login", data={**data, "password": PASSWORD}).status_code == 429


def test_only_claude_can_register(load):
    with load()[1] as web:
        for bad in ("https://evil.example/callback", "https://claude.ai.evil.example/api/mcp/auth_callback",
                    "https://claude.ai/api/mcp/auth_callback/../../x", "http://localhost@evil.example/",
                    "http://localhost.evil.example/", "http://user@localhost/", "javascript:alert(1)"):
            assert register(web, bad).status_code == 400, bad
        assert register(web, "http://localhost:3118/callback").status_code == 201


ALL_PATHS = sorted(remote_auth.CLAUDE_PATHS | remote_auth.SIGN_IN_PATHS) + ["/", "/health", "/docs", "/mcp/", "//mcp"]


@pytest.mark.parametrize("path", ALL_PATHS)
def test_strangers_get_nothing(load, path):
    with load()[1] as web:
        web.headers.update(STRANGER)
        for method in ("GET", "POST", "PUT", "DELETE", "OPTIONS", "HEAD"):
            assert web.request(method, path).status_code == 403


@pytest.mark.parametrize("path", sorted(remote_auth.SIGN_IN_PATHS))
def test_sign_in_is_closed_to_claude_accounts_that_arent_yours(load, path):
    with load()[1] as web:
        assert web.get(path).status_code == 403


@pytest.mark.parametrize("headers", [
    {}, {"X-Forwarded-For": "160.79.106.10"}, {"Tailscale-Funnel-Request": "?1"},
    {"Tailscale-Funnel-Request": "?1", "X-Forwarded-For": "160.79.106.10, 203.0.113.66"},
    {"Tailscale-Funnel-Request": "?1", "X-Forwarded-For": "::ffff:160.79.106.10"},
    {**CLAUDE, "Tailscale-User-Login": "ben@example.com"}, {"Tailscale-User-Login": ""},
])
def test_unclear_traffic_is_refused(load, headers):
    with load()[1] as web:
        web.headers = {**headers}
        assert web.get("/.well-known/oauth-authorization-server").status_code == 403


def test_other_hosts_and_oversized_bodies_are_refused(load):
    with load()[1] as web:
        _, _, r = sign_in(web)
        token = r.json()["access_token"]
        assert rpc(web, "tools/list", token, Host="evil.example").status_code == 403
        assert web.post("/register", content=b"x" * (remote_auth.MAX_BODY + 1)).status_code == 413


def test_garmin_ids_cant_carry_paths(load):
    module, web = load()
    fake_garmin(module)
    with web:
        token = sign_in(web)[2].json()["access_token"]
        for bad in ("1/../../x", "1?x=y", "-1", "%2e%2e"):
            out = rpc(web, "tools/call", token, {"name": "garmin_get_activity", "arguments": {"params": {"activity_id": bad}}})
            assert out.json()["result"]["isError"], bad
        module._clients[BEN].get_activity.assert_not_called()


GEMINI = {"Tailscale-Funnel-Request": "?1", "X-Forwarded-For": "136.121.40.9"}


def test_gemini_is_off_unless_turned_on(load, monkeypatch):
    callback = remote_auth.GEMINI_CALLBACK + "12345-garmin-mcp_example_ts_net"
    with load()[1] as web:
        assert register(web, callback).status_code == 400
        web.headers.update(GEMINI)
        assert register(web, callback).status_code == 403
    monkeypatch.setenv("MCP_ALLOW_GEMINI", "1")
    with load()[1] as web:
        web.headers.update(GEMINI)
        assert register(web, callback).status_code == 201
        assert register(web, "https://oauth-redirect.googleusercontent.com/r/other-app").status_code == 400
        assert web.get("/login").status_code == 403
        web.headers.update(STRANGER)
        assert register(web, callback).status_code == 403


def test_short_password_refuses_to_start(monkeypatch):
    monkeypatch.delenv("MCP_USERS", raising=False)
    monkeypatch.setenv("GARMIN_EMAIL", BEN)
    monkeypatch.setenv("MCP_PASSWORD", "short")
    with pytest.raises(SystemExit):
        remote_auth.remote_settings(URL)
