"""Sign-in and network gate for running the Garmin MCP server behind Tailscale Funnel.

Funnel is a public address, so `Gate` turns away everything except:
  - Claude's servers (and Google's, if Gemini is turned on), and only on the few paths they need
  - devices on the owner's tailnet, the only place the sign-in page works from

Behind it, each person has a password tied to their own Garmin account. Claude
holds short-lived access tokens that it refreshes by itself. Only token hashes
are written to disk.
"""

import hashlib
import hmac
import html
import ipaddress
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

SCOPE = "garmin"
MIN_PASSWORD_LENGTH = 12
ACCESS_TTL = 60 * 60
REFRESH_TTL = 180 * 24 * 60 * 60
REFRESH_GRACE = 60          # an already-rotated refresh token keeps working this long
CODE_TTL = 5 * 60
LOGIN_TTL = 10 * 60
MAX_CLIENTS = 100
MAX_PENDING = 100
MAX_FAILURES = 5            # wrong passwords allowed per window, across everyone
FAILURE_WINDOW = 10 * 60
MAX_BODY = 1024 * 1024
# Addresses Claude's connectors call from: https://platform.claude.com/docs/en/api/ip-addresses
CLAUDE_NETWORKS = [
    ipaddress.ip_network(n)
    for n in os.getenv("MCP_CLAUDE_NETWORKS", "160.79.104.0/21,153.61.216.0/21").split(",")
]
# Off unless MCP_ALLOW_GEMINI=1. Ranges: https://developers.google.com/connected-apps/mcp/server-optimization
GEMINI_NETWORKS = [
    ipaddress.ip_network(n)
    for n in ("108.177.64.0/20", "142.250.88.0/22", "172.217.80.0/20", "192.178.20.0/22", "192.179.0.0/20",
              "74.125.232.0/24", "136.121.40.0/21")
]
GEMINI_CALLBACK = "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-"
CLAUDE_PATHS = {
    "/mcp",
    "/register",
    "/token",
    "/revoke",
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-protected-resource/mcp",
}
SIGN_IN_PATHS = {"/authorize", "/login"}
HOSTED_CALLBACKS = {
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
}


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def hash_password(password: str, salt: str) -> str:
    return hashlib.scrypt(password.encode(), salt=salt.encode(), n=2**14, r=8, p=1).hex()


def gemini_allowed() -> bool:
    return os.getenv("MCP_ALLOW_GEMINI") == "1"


class Gate:
    """Outermost layer: decides from Tailscale's own headers who may talk to the app at all.

    Tailscale strips these headers from incoming requests and sets them itself, and the
    app only listens on loopback, so a caller can't choose their values. Anything that
    doesn't clearly match a rule is refused.
    """

    def __init__(self, app: ASGIApp, host: str):
        self.app = app
        self.host = host.lower()
        self.networks = CLAUDE_NETWORKS + (GEMINI_NETWORKS if gemini_allowed() else [])

    def _verdict(self, scope: Scope) -> str | None:
        """Return None to let the request in, or the reason it's refused."""
        values: dict[str, list[str]] = {}
        for key, value in scope["headers"]:
            values.setdefault(key.decode("latin-1").lower().replace("_", "-"), []).append(value.decode("latin-1"))
        single = ("host", "x-forwarded-for", "tailscale-funnel-request", "tailscale-user-login")
        if any(len(values.get(name, [])) > 1 for name in single):
            return "duplicate header"
        if values.get("host", [""])[0].lower() not in (self.host, f"{self.host}:443"):
            return "wrong host"
        public = "tailscale-funnel-request" in values
        member = bool(values.get("tailscale-user-login", [""])[0])
        path = scope["path"]
        if public and not member:
            try:
                source = ipaddress.ip_address(values["x-forwarded-for"][0])
            except (KeyError, ValueError):
                return "no source address"
            if path in CLAUDE_PATHS and any(source in network for network in self.networks):
                return None
            return "sign-in off tailnet" if path in SIGN_IN_PATHS else "public address"
        if member and not public:
            return None if path in CLAUDE_PATHS | SIGN_IN_PATHS else "unknown path"
        return "not from tailscale"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return await send({"type": "websocket.close", "code": 1008})
        reason = self._verdict(scope)
        if reason == "sign-in off tailnet":
            page = _page("<p>Turn on Tailscale on this device, then go back to Claude and try again.</p>", 403)
            return await page(scope, receive, send)
        if reason:
            return await PlainTextResponse("Forbidden", 403)(scope, receive, send)

        # Read the body here so an oversized one never reaches the app.
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body += message.get("body", b"")
            if len(body) > MAX_BODY:
                return await PlainTextResponse("Too large", 413)(scope, receive, send)
            if not message.get("more_body"):
                break
        sent = False

        async def replay() -> Message:
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)


def _redirect_allowed(uri: str) -> bool:
    if uri in HOSTED_CALLBACKS:
        return True
    if gemini_allowed() and uri.startswith(GEMINI_CALLBACK) and "/" not in uri[len(GEMINI_CALLBACK):]:
        return True
    # Claude Code signs in through a loopback address on a random port.
    parsed = urlparse(uri)
    return parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1") and "@" not in parsed.netloc


class HouseholdProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(self, public_url: str, users: dict[str, dict[str, str]], state_file: Path):
        self.public_url = public_url
        self.resource = f"{public_url}/mcp"
        self._users = users  # Garmin email -> {"salt", "hash"} of that person's connector password
        self._state_file = state_file
        self._pending: dict[str, tuple[float, str, AuthorizationParams]] = {}
        self._codes: dict[str, AuthorizationCode] = {}
        self._failures: list[float] = []
        self._clients: dict[str, OAuthClientInformationFull] = {}
        self._tokens: dict[str, dict[str, dict[str, Any]]] = {"access": {}, "refresh": {}}
        self._load()

    # ── Storage ───────────────────────────────────────────────────────────────

    def _load(self) -> None:
        if not self._state_file.exists():
            return
        state = json.loads(self._state_file.read_text())
        # Changing or removing someone's password signs them out, and only them.
        valid = {
            email for email, user in self._users.items()
            if hmac.compare_digest(state.get("users", {}).get(email, ""), user["hash"])
        }
        self._clients = {k: OAuthClientInformationFull.model_validate(v) for k, v in state["clients"].items()}
        self._tokens = {
            kind: {k: v for k, v in records.items() if v["user"] in valid}
            for kind, records in state["tokens"].items()
        }

    def _save(self) -> None:
        now = time.time()
        for kind in self._tokens.values():
            for key in [k for k, v in kind.items() if v["expires_at"] < now]:
                del kind[key]
        # Clients are only kept once somebody has signed in with them.
        used = {v["client_id"] for v in self._tokens["refresh"].values()}
        state = {
            "users": {email: user["hash"] for email, user in self._users.items()},
            "clients": {k: v.model_dump(mode="json") for k, v in self._clients.items() if k in used},
            "tokens": self._tokens,
        }
        self._state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_file.with_suffix(".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(state, f)
        tmp.replace(self._state_file)

    # ── Client registration ───────────────────────────────────────────────────

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        if not uris or not all(_redirect_allowed(u) for u in uris):
            raise RegistrationError("invalid_redirect_uri", "That app may not connect to this server")
        used = {v["client_id"] for v in self._tokens["refresh"].values()}
        unused = [k for k in self._clients if k not in used]
        if len(unused) >= MAX_CLIENTS:
            del self._clients[unused[0]]
        self._clients[client_info.client_id] = client_info

    # ── Sign-in ───────────────────────────────────────────────────────────────

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and params.resource.rstrip("/") not in (self.resource, self.public_url):
            raise AuthorizeError("invalid_request", "Unknown resource")
        now = time.time()
        self._pending = {k: v for k, v in self._pending.items() if v[0] > now}
        if len(self._pending) >= MAX_PENDING:
            del self._pending[next(iter(self._pending))]
        request_id = secrets.token_urlsafe(32)
        self._pending[request_id] = (now + LOGIN_TTL, client.client_id, params)
        return f"{self.public_url}/login?request={request_id}"

    async def login_page(self, request: Request) -> Response:
        if request.method == "GET":
            request_id, password = request.query_params.get("request", ""), None
        else:
            form = await request.form()
            request_id, password = str(form.get("request", "")), str(form.get("password", ""))

        pending = self._pending.get(request_id)
        if not pending or pending[0] < time.time():
            return _page("<p>This sign-in link has expired. Go back to Claude and press Connect again.</p>", 400)
        _, client_id, params = pending
        if password is None:
            return self._form(request_id, params)

        now = time.time()
        self._failures = [t for t in self._failures if t > now - FAILURE_WINDOW]
        if len(self._failures) >= MAX_FAILURES:
            return self._form(request_id, params, "Too many wrong passwords. Wait 10 minutes and try again.", 429)
        password = password[:1024]
        user = None
        for email, stored in self._users.items():
            if hmac.compare_digest(hash_password(password, stored["salt"]), stored["hash"]):
                user = email
        if user is None:
            self._failures.append(now)
            return self._form(request_id, params, "That password is wrong.", 401)

        del self._pending[request_id]
        code = secrets.token_urlsafe(32)
        self._codes = {k: v for k, v in self._codes.items() if v.expires_at > now}
        self._codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or [SCOPE],
            expires_at=now + CODE_TTL,
            client_id=client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=self.resource,
            subject=user,
        )
        target = construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)
        return RedirectResponse(target, status_code=302, headers={"Cache-Control": "no-store"})

    def _form(self, request_id: str, params: AuthorizationParams, error: str = "", status: int = 200) -> Response:
        host = html.escape(urlparse(str(params.redirect_uri)).hostname or "")
        note = f'<p class="error" role="alert">{html.escape(error)}</p>' if error else ""
        return _page(
            f"<p>This lets <strong>{host}</strong> read your Garmin data and manage your workouts. "
            f"Only continue if you just pressed Connect yourself, and use your own password.</p>{note}"
            '<form method="post" action="/login">'
            f'<input type="hidden" name="request" value="{html.escape(request_id)}">'
            '<label for="password">Connector password</label>'
            '<input id="password" name="password" type="password" autocomplete="current-password" required autofocus>'
            '<button type="submit">Allow</button></form>',
            status,
        )

    # ── Tokens ────────────────────────────────────────────────────────────────

    def _issue(self, client_id: str, user: str, scopes: list[str]) -> OAuthToken:
        access, refresh, now = secrets.token_urlsafe(32), secrets.token_urlsafe(32), int(time.time())
        record = {"client_id": client_id, "user": user, "scopes": scopes}
        self._tokens["access"][_hash(access)] = {**record, "expires_at": now + ACCESS_TTL}
        self._tokens["refresh"][_hash(refresh)] = {**record, "expires_at": now + REFRESH_TTL}
        self._save()
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_TTL,
            refresh_token=refresh,
            scope=" ".join(scopes),
        )

    def _lookup(self, kind: str, token: str) -> dict[str, Any] | None:
        record = self._tokens[kind].get(_hash(token))
        return record if record and record["expires_at"] > time.time() else None

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        code = self._codes.get(authorization_code)
        return code if code and code.client_id == client.client_id else None

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        if self._codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "Code already used")
        if authorization_code.subject not in self._users:
            raise TokenError("invalid_grant", "Unknown person")
        return self._issue(client.client_id, authorization_code.subject, authorization_code.scopes)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        record = self._lookup("refresh", refresh_token)
        if not record or record["client_id"] != client.client_id:
            return None
        if record.get("rotated_at", time.time()) < time.time() - REFRESH_GRACE:
            # A replaced token turning up later may be stolen, so sign that connection out.
            self._revoke(record["client_id"])
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=record["client_id"],
            scopes=record["scopes"],
            expires_at=record["expires_at"],
            resource=self.resource,
            subject=record["user"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        record = self._tokens["refresh"].get(_hash(refresh_token.token))
        if record is None:
            raise TokenError("invalid_grant", "Refresh token no longer valid")
        # A dropped reply shouldn't sign Claude out, so the old token lingers briefly.
        record.setdefault("rotated_at", int(time.time()))
        return self._issue(client.client_id, record["user"], scopes or refresh_token.scopes)

    async def load_access_token(self, token: str) -> AccessToken | None:
        record = self._lookup("access", token)
        if not record:
            return None
        return AccessToken(
            token=token,
            client_id=record["client_id"],
            scopes=record["scopes"],
            expires_at=record["expires_at"],
            resource=self.resource,
            subject=record["user"],
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self._revoke(token.client_id)

    def _revoke(self, client_id: str) -> None:
        for kind in self._tokens.values():
            for key in [k for k, v in kind.items() if v["client_id"] == client_id]:
                del kind[key]
        self._save()


def _page(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'><title>Garmin sign-in</title><style>"
        ":root{color-scheme:light dark}body{font:17px/1.5 system-ui,sans-serif;max-width:24rem;margin:12vh auto;"
        "padding:0 1.25rem}label{display:block;margin:1.5rem 0 .4rem;font-weight:600}input,button{font:inherit;"
        "width:100%;box-sizing:border-box;padding:.75rem;border-radius:.5rem;border:1px solid #888}"
        "button{margin-top:1rem;border:0;background:#0b57d0;color:#fff;font-weight:600}"
        ".error{color:light-dark(#b3261e,#ffb4ab)}</style></head><body><h1>Garmin sign-in</h1>"
        f"{body}</body></html>",
        status_code=status,
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
            "Referrer-Policy": "no-referrer",
        },
    )


def load_users() -> dict[str, dict[str, str]]:
    """Read who may sign in: MCP_USERS (hashed, from the add-on) or one GARMIN_EMAIL + MCP_PASSWORD."""
    if os.getenv("MCP_USERS"):
        users = json.loads(os.environ["MCP_USERS"])
    else:
        email, password = os.getenv("GARMIN_EMAIL", ""), os.getenv("MCP_PASSWORD", "")
        if not email or len(password) < MIN_PASSWORD_LENGTH:
            raise SystemExit(
                f"Set GARMIN_EMAIL and an MCP_PASSWORD of {MIN_PASSWORD_LENGTH}+ characters when MCP_PUBLIC_URL is set."
            )
        users = {email: {"salt": email, "hash": hash_password(password, email)}}
    if not users or not all(u.get("salt") and u.get("hash") for u in users.values()):
        raise SystemExit("MCP_USERS is empty or incomplete.")
    return users


def remote_settings(public_url: str) -> tuple[HouseholdProvider, dict[str, Any]]:
    """Build the sign-in provider and the FastMCP arguments that go with it."""
    public_url = public_url.rstrip("/")
    host = urlparse(public_url).netloc
    users = load_users()
    state_file = Path(os.getenv("MCP_AUTH_STATE", Path.home() / ".garmin_mcp_auth.json"))
    provider = HouseholdProvider(public_url, users, state_file)
    return provider, {
        "auth_server_provider": provider,
        "auth": AuthSettings(
            issuer_url=public_url,
            resource_server_url=provider.resource,
            required_scopes=[SCOPE],
            validate_token_resource=True,
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
            ),
            revocation_options=RevocationOptions(enabled=True),
        ),
        "transport_security": TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=[host], allowed_origins=[public_url]
        ),
        "stateless_http": True,
        "json_response": True,
    }


def add_routes(mcp: Any, provider: HouseholdProvider) -> None:
    mcp.custom_route("/login", methods=["GET", "POST"])(provider.login_page)
