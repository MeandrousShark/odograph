from __future__ import annotations

import asyncio
import base64
import hashlib
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import JSONResponse, RedirectResponse

from app.auth import (
    OIDC_PROTECTED_ATTEMPT_KEY,
    _oidc_authorize_redirect,
    _oidc_protected_redirect,
    _validate_oidc_authorization_url,
)
import app.auth as auth
from app.main import make_templates
from tests.oidc_test_helpers import oidc_authorization_url


class _OAuthClient:
    def __init__(self):
        self.kwargs = None
        self.location = None

    async def authorize_redirect(self, request, redirect_uri, **kwargs):
        self.kwargs = kwargs
        for key in list(request.session):
            if key.startswith("_state_pocketid_"):
                request.session.pop(key)
        request.session[f"_state_pocketid_{kwargs['state']}"] = {
            "data": {"redirect_uri": redirect_uri, **kwargs}
        }
        if self.location is not None:
            location = self.location(kwargs) if callable(self.location) else self.location
            return RedirectResponse(location)
        query = urlencode({"redirect_uri": redirect_uri, **kwargs})
        return RedirectResponse(f"https://idp.example/authorize?{query}")


def _request(session=None):
    client = _OAuthClient()
    config = SimpleNamespace(display_tz="UTC", app_version="test")
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                oauth=SimpleNamespace(pocketid=client),
                templates=make_templates(config),
                control_pool=object(),
                config=config,
            )
        ),
        state=SimpleNamespace(csp_nonce="test-nonce", config=config),
        session=session if session is not None else {},
        url_for=lambda name: "https://app.example/auth/callback",
    )
    return request, client


def test_link_authorization_uses_server_pending_state_bound_to_current_account(monkeypatch):
    request, client = _request({"account_id": 1, "auth_version": 4, "csrf": "csrf"})
    request.app.state.config = SimpleNamespace(oidc_issuer="https://issuer.example/")
    request.app.state.control_pool = object()
    client.location = lambda kwargs: (
        "https://login.provider.example/authorize?" + urlencode(kwargs)
    )
    account = {"id": 1, "auth_version": 4}
    attempts = []

    @asynccontextmanager
    async def connection(_pool, *, lane="identity"):
        yield object()

    async def start(_conn, **kwargs):
        attempts.append(kwargs)
        return True

    monkeypatch.setattr(auth, "control_connection", connection)
    monkeypatch.setattr(auth, "start_oidc_attempt", start)

    response = asyncio.run(
        _oidc_protected_redirect(request, action="link", account=account)
    )

    destination = oidc_authorization_url(response)
    assert urlsplit(destination).netloc == "login.provider.example"
    assert urlsplit(destination).netloc != "issuer.example"
    assert parse_qs(urlsplit(destination).query)["state"] == [client.kwargs["state"]]
    assert client.kwargs["state"].startswith("link.")
    assert client.kwargs["nonce"]
    assert attempts[0]["action"] == "link"
    assert attempts[0]["target"] == "https://issuer.example"
    assert attempts[0]["account_id"] == 1
    assert attempts[0]["auth_version"] == 4
    assert request.session[OIDC_PROTECTED_ATTEMPT_KEY]["state"] == client.kwargs["state"]
    assert "password" not in repr(request.session).lower()


def test_login_authorization_uses_separate_state_and_nonce_and_clears_old_session():
    request, client = _request({"evil": "planted", "csrf": "old"})

    asyncio.run(_oidc_authorize_redirect(request))

    assert client.kwargs["state"].startswith("login.")
    assert client.kwargs["nonce"]
    assert request.session.get("evil") is None
    assert OIDC_PROTECTED_ATTEMPT_KEY not in request.session


def test_link_restart_reuses_browser_binding_and_replaces_cookie_attempt(monkeypatch):
    request, client = _request({"account_id": 1, "auth_version": 4, "csrf": "csrf"})
    request.app.state.config = SimpleNamespace(oidc_issuer="https://idp.example")
    request.app.state.control_pool = object()
    attempts = []

    @asynccontextmanager
    async def connection(_pool, *, lane="identity"):
        yield object()

    async def start(_conn, **kwargs):
        attempts.append(kwargs)
        return True

    monkeypatch.setattr(auth, "control_connection", connection)
    monkeypatch.setattr(auth, "start_oidc_attempt", start)
    account = {"id": 1, "auth_version": 4}
    first_response = asyncio.run(
        _oidc_protected_redirect(request, action="link", account=account)
    )
    assert oidc_authorization_url(first_response)
    old_state = client.kwargs["state"]
    second_response = asyncio.run(
        _oidc_protected_redirect(request, action="link", account=account)
    )
    assert oidc_authorization_url(second_response)

    assert client.kwargs["state"] != old_state
    assert attempts[0]["browser_nonce"] == attempts[1]["browser_nonce"]
    assert request.session[OIDC_PROTECTED_ATTEMPT_KEY]["state"] == client.kwargs["state"]


def test_cancelled_protected_redirect_consumes_attempt_after_caller_leaves(monkeypatch):
    request, client = _request({"account_id": 1, "auth_version": 4, "csrf": "csrf"})
    request.app.state.config = SimpleNamespace(oidc_issuer="https://idp.example")
    entered, release, consumed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def connection(_pool, *, lane="identity"):
        yield object()

    async def start(_conn, **_kwargs):
        return True

    async def consume(_conn, **kwargs):
        assert kwargs["action"] == "reauth"
        await release.wait()
        consumed.set()

    async def waiting_redirect(*_args, **_kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(auth, "control_connection", connection)
    monkeypatch.setattr(auth, "start_oidc_attempt", start)
    monkeypatch.setattr(auth, "consume_oidc_attempt", consume)
    client.authorize_redirect = waiting_redirect

    async def run():
        caller = asyncio.create_task(_oidc_protected_redirect(
            request, action="reauth", account={"id": 1, "auth_version": 4},
            proof_action="add_password", target="",
        ))
        await asyncio.wait_for(entered.wait(), 2)
        caller.cancel()
        await asyncio.sleep(0)
        caller.cancel()
        await asyncio.sleep(0)
        assert not caller.done()
        assert OIDC_PROTECTED_ATTEMPT_KEY not in request.session
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 2)
        await asyncio.wait_for(consumed.wait(), 2)

    asyncio.run(run())


def test_rejected_link_start_does_not_replace_existing_cookie_attempt(monkeypatch):
    request, client = _request({"account_id": 1, "auth_version": 4, "csrf": "csrf"})
    request.app.state.config = SimpleNamespace(oidc_issuer="https://idp.example")
    request.app.state.control_pool = object()
    request.session[OIDC_PROTECTED_ATTEMPT_KEY] = {"state": "link.current"}

    @asynccontextmanager
    async def connection(_pool, *, lane="identity"):
        yield object()

    async def reject(_conn, **_kwargs):
        return False

    monkeypatch.setattr(auth, "control_connection", connection)
    monkeypatch.setattr(auth, "start_oidc_attempt", reject)

    with pytest.raises(HTTPException) as denied:
        asyncio.run(_oidc_protected_redirect(
            request, action="link", account={"id": 1, "auth_version": 4}
        ))
    assert denied.value.status_code == 400
    assert request.session[OIDC_PROTECTED_ATTEMPT_KEY]["state"] == "link.current"
    assert client.kwargs is None


@pytest.mark.parametrize(
    "destination",
    [
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "//attacker.example/authorize",
        "https:///authorize",
        "https://provider.example:bad/authorize",
        "https://[invalid]/authorize",
        "https://[v1.provider]/authorize",
        "https://user:password@provider.example/authorize",
        "https://provider.example/%zz",
        "https://bad_host.example/authorize",
    ],
)
def test_unsafe_authorization_destination_fails_closed_and_consumes_attempt(
    monkeypatch, destination
):
    request, client = _request({"account_id": 1, "auth_version": 4, "csrf": "csrf"})
    request.app.state.config = SimpleNamespace(oidc_issuer="https://issuer.example")
    request.app.state.control_pool = object()
    client.location = destination
    started = []
    consumed = []

    @asynccontextmanager
    async def connection(_pool, *, lane="identity"):
        yield object()

    async def start(_conn, **kwargs):
        started.append(kwargs)
        return True

    async def consume(_conn, **kwargs):
        consumed.append(kwargs)

    monkeypatch.setattr(auth, "control_connection", connection)
    monkeypatch.setattr(auth, "start_oidc_attempt", start)
    monkeypatch.setattr(auth, "consume_oidc_attempt", consume)

    with pytest.raises(HTTPException) as rejected:
        asyncio.run(_oidc_protected_redirect(
            request, action="link", account={"id": 1, "auth_version": 4}
        ))

    assert rejected.value.status_code == 502
    assert rejected.value.detail == auth.GENERIC_OIDC_ERROR
    assert len(consumed) == 1
    for key in ("action", "state", "nonce", "browser_nonce", "account_id", "auth_version"):
        assert consumed[0][key] == started[0][key]
    assert OIDC_PROTECTED_ATTEMPT_KEY not in request.session
    assert not any(key.startswith("_state_pocketid_") for key in request.session)


@pytest.mark.parametrize(
    "destination",
    [
        "http://localhost:18091/authorize",
        "https://login.provider.example/authorize",
        "https://[2001:db8::1]:8443/authorize",
    ],
)
def test_absolute_http_authorization_destinations_are_valid(destination):
    assert _validate_oidc_authorization_url(destination) == destination


def test_authorization_destination_may_use_a_different_host_than_the_issuer():
    issuer = "https://issuer.example"
    destination = "https://login.provider.example/authorize"

    assert urlsplit(issuer).hostname != urlsplit(destination).hostname
    assert _validate_oidc_authorization_url(destination) == destination


def test_link_provider_departure_failure_consumes_bound_pending_attempt(monkeypatch):
    request, client = _request({"account_id": 1, "auth_version": 4, "csrf": "csrf"})
    request.app.state.config = SimpleNamespace(oidc_issuer="https://idp.example")
    request.app.state.control_pool = object()
    consumed = []

    @asynccontextmanager
    async def connection(_pool, *, lane="identity"):
        yield object()

    async def start(_conn, **_kwargs):
        return True

    async def consume(_conn, **kwargs):
        consumed.append(kwargs)

    async def depart(_request, _redirect_uri, **_kwargs):
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(auth, "control_connection", connection)
    monkeypatch.setattr(auth, "start_oidc_attempt", start)
    monkeypatch.setattr(auth, "consume_oidc_attempt", consume)
    client.authorize_redirect = depart

    with pytest.raises(RuntimeError):
        asyncio.run(_oidc_protected_redirect(
            request, action="link", account={"id": 1, "auth_version": 4}
        ))
    assert consumed[0]["account_id"] == 1
    assert consumed[0]["auth_version"] == 4
    assert OIDC_PROTECTED_ATTEMPT_KEY not in request.session


def test_protected_invitation_keeps_bearer_out_of_session_and_provider(monkeypatch):
    request, client = _request({"account_id": 7, "auth_version": 2, "csrf": "csrf"})
    request.app.state.config = SimpleNamespace(oidc_issuer="https://idp.example")
    request.app.state.control_pool = object()
    attempts = []

    @asynccontextmanager
    async def connection(_pool, *, lane="identity"):
        yield object()

    async def start(_conn, **kwargs):
        attempts.append(kwargs)
        return True

    monkeypatch.setattr(auth, "control_connection", connection)
    monkeypatch.setattr(auth, "start_oidc_attempt", start)
    token = "private-invitation-token"
    client.location = (
        'https://idp.example/authorize?state=protected&value="'
        '><script>alert(1)</script>'
    )
    response = asyncio.run(_oidc_protected_redirect(
        request, action="invite", invite_token=token, timezone_name="UTC"
    ))

    destination = oidc_authorization_url(response)
    assert attempts[0]["invite_token"] == token
    assert attempts[0]["target"] == "UTC"
    assert token not in repr(request.session)
    assert token not in repr(client.kwargs)
    assert token not in response.body.decode("utf-8")
    assert "private-invitation-token" not in destination
    assert b"<script>alert(1)" not in response.body
    assert response.body.count(b"<script") == 1
    assert "account_id" not in request.session
    assert client.kwargs["state"].startswith("invite.")
    assert client.kwargs["nonce"]


def test_fresh_action_requests_max_age_and_reuses_browser_binding(monkeypatch):
    request, client = _request({"account_id": 7, "auth_version": 2, "csrf": "csrf"})
    request.app.state.config = SimpleNamespace(oidc_issuer="https://idp.example")
    request.app.state.control_pool = object()
    attempts = []

    @asynccontextmanager
    async def connection(_pool, *, lane="identity"):
        yield object()

    async def start(_conn, **kwargs):
        attempts.append(kwargs)
        return True

    monkeypatch.setattr(auth, "control_connection", connection)
    monkeypatch.setattr(auth, "start_oidc_attempt", start)
    account = {"id": 7, "auth_version": 2}
    first_response = asyncio.run(_oidc_protected_redirect(
        request, action="reauth", account=account,
        proof_action="change_email", target="new@example.com",
    ))
    destination = oidc_authorization_url(first_response)
    destination_params = parse_qs(urlsplit(destination).query)
    assert destination_params["max_age"] == ["0"]
    assert destination_params["prompt"] == ["login"]
    first_state = client.kwargs["state"]
    second_response = asyncio.run(_oidc_protected_redirect(
        request, action="reauth", account=account,
        proof_action="change_email", target="new@example.com",
    ))
    assert oidc_authorization_url(second_response)

    assert client.kwargs["max_age"] == 0
    assert client.kwargs["prompt"] == "login"
    assert client.kwargs["state"] != first_state
    assert attempts[0]["browser_nonce"] == attempts[1]["browser_nonce"]
    assert attempts[1]["account_id"] == 7
    assert attempts[1]["auth_version"] == 2
    assert attempts[1]["proof_action"] == "change_email"
    assert attempts[1]["target"] == "new@example.com"


def _real_oauth():
    oauth = auth.build_oauth(SimpleNamespace(
        dev_no_auth=False, oidc_configured=True, oidc_client_id="odograph",
        oidc_client_secret="client-secret", oidc_issuer="https://idp.example/",
    ))
    # Preloaded metadata keeps the client from fetching the discovery document.
    oauth.pocketid.server_metadata.update({
        "authorization_endpoint": "https://idp.example/authorize",
        "token_endpoint": "https://idp.example/token",
        "_loaded_at": time.time(),
    })
    return oauth


def _login_route_app(monkeypatch):
    @asynccontextmanager
    async def connection(_pool, *, lane="identity"):
        yield object()

    async def account_exists(_conn):
        return True

    async def identity_login_available(_conn, _issuer):
        return True

    monkeypatch.setattr(auth, "control_connection", connection)
    monkeypatch.setattr(auth, "account_exists", account_exists)
    monkeypatch.setattr(auth, "identity_login_available", identity_login_available)
    app = FastAPI()
    app.state.config = SimpleNamespace(
        dev_no_auth=False, oidc_issuer="https://idp.example/", initial_admin_signup=False,
        allowed_email="", mobile_signin=False,
    )
    app.state.oauth = _real_oauth()
    app.state.control_pool = object()
    app.add_middleware(SessionMiddleware, secret_key="test-secret", https_only=False)
    app.include_router(auth.make_router())

    @app.post("/test/session")
    async def plant(request: Request):
        request.session.update(await request.json())
        return JSONResponse({})

    @app.get("/test/session")
    async def read(request: Request):
        return JSONResponse(dict(request.session))

    return app


SIGNED_IN = {
    "account_id": 7, "auth_version": 2, "csrf": "csrf",
    "oidc_action_proof_nonce": "browser",
    "_state_pocketid_link.old": {"data": {}, "exp": 4102444800},
    OIDC_PROTECTED_ATTEMPT_KEY: {"action": "link", "state": "link.old"},
}


def _visit_login_route(app, session, headers=None):
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await client.post("/test/session", json=session)
            response = await client.get("/login/oidc", headers=headers)
            return response, (await client.get("/test/session")).json()

    return asyncio.run(run())


def _stub_account(monkeypatch, account):
    async def lookup(_conn, account_id):
        return account if account is not None and account_id == account["id"] else None

    monkeypatch.setattr(auth, "_get_report_account", lookup)


ACCOUNT = {
    "id": 7, "auth_version": 2, "is_enabled": True, "is_admin": False,
    "has_avatar": False, "avatar_updated_at": None,
}


@pytest.mark.parametrize("destination", ["/", "/mobile/authorize/confirm"])
def test_login_route_sends_a_valid_session_on_without_touching_it(monkeypatch, destination):
    app = _login_route_app(monkeypatch)
    _stub_account(monkeypatch, ACCOUNT)

    async def signed_in_destination(_request):
        return destination

    monkeypatch.setattr(auth, "signed_in_destination", signed_in_destination)

    response, session = _visit_login_route(app, SIGNED_IN)

    assert response.status_code == 303
    assert response.headers["location"] == destination
    assert session == SIGNED_IN


def test_login_route_ignores_the_page_account_header(monkeypatch):
    app = _login_route_app(monkeypatch)
    _stub_account(monkeypatch, ACCOUNT)

    response, session = _visit_login_route(app, SIGNED_IN, {"X-Odograph-Account": "8"})

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert session == SIGNED_IN


def test_login_route_adds_nothing_to_a_valid_session(monkeypatch):
    app = _login_route_app(monkeypatch)
    _stub_account(monkeypatch, ACCOUNT)
    bare = {"account_id": 7, "auth_version": 2}

    response, session = _visit_login_route(app, bare)

    assert response.status_code == 303
    assert session == bare


STALE_SESSIONS = [
    pytest.param(SIGNED_IN, {**ACCOUNT, "is_enabled": False}, id="disabled"),
    pytest.param(SIGNED_IN, {**ACCOUNT, "auth_version": 3}, id="old-version"),
    pytest.param(SIGNED_IN, None, id="no-account"),
    pytest.param({**SIGNED_IN, "account_id": "7"}, ACCOUNT, id="malformed-id"),
    pytest.param({k: v for k, v in SIGNED_IN.items() if k != "auth_version"}, ACCOUNT, id="no-version"),
    pytest.param({k: v for k, v in SIGNED_IN.items() if k != "account_id"}, ACCOUNT, id="no-id"),
]


@pytest.mark.parametrize("planted, account", [
    *STALE_SESSIONS, pytest.param({"csrf": "old", "evil": "planted"}, ACCOUNT, id="signed-out"),
])
def test_login_route_clears_any_other_session_and_starts_the_flow(monkeypatch, planted, account):
    app = _login_route_app(monkeypatch)
    _stub_account(monkeypatch, account)

    response, session = _visit_login_route(app, planted)

    assert response.status_code == 302
    state = parse_qs(urlsplit(response.headers["location"]).query)["state"][0]
    assert state.startswith("login.")
    assert list(session) == [f"_state_pocketid_{state}"]


@pytest.mark.parametrize("planted, account", [
    pytest.param(SIGNED_IN, ACCOUNT, id="valid"), *STALE_SESSIONS,
    pytest.param({"csrf": "old"}, ACCOUNT, id="signed-out"),
])
def test_login_route_is_absent_without_provider_sign_in(monkeypatch, planted, account):
    app = _login_route_app(monkeypatch)
    _stub_account(monkeypatch, account)

    async def unavailable(_conn, _issuer):
        return False

    monkeypatch.setattr(auth, "identity_login_available", unavailable)

    response, session = _visit_login_route(app, planted)

    assert response.status_code == 404
    assert session == planted


def _s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _assert_pkce(destination: str, session: dict) -> str:
    params = parse_qs(urlsplit(destination).query)
    assert params["code_challenge_method"] == ["S256"]
    state = params["state"][0]
    verifier = session[f"_state_pocketid_{state}"]["data"]["code_verifier"]
    assert params["code_challenge"] == [_s256(verifier)]
    assert verifier not in destination
    return verifier


def test_build_oauth_client_sends_s256_challenge_and_its_verifier(monkeypatch):
    oauth = _real_oauth()
    request, _ = _request({})
    request.app.state.oauth = oauth

    response = asyncio.run(_oidc_authorize_redirect(request))
    destination = response.headers["location"]
    verifier = _assert_pkce(destination, request.session)

    exchanged = []

    async def fetch_access_token(**kwargs):
        exchanged.append(kwargs)
        return {}

    monkeypatch.setattr(oauth.pocketid, "fetch_access_token", fetch_access_token)
    callback = SimpleNamespace(
        scope={"method": "GET"}, session=request.session,
        query_params={"code": "code", "state": parse_qs(urlsplit(destination).query)["state"][0]},
    )
    asyncio.run(oauth.pocketid.authorize_access_token(callback))

    assert exchanged[0]["code_verifier"] == verifier


@pytest.mark.parametrize("action,options", [
    ("link", {}),
    ("reauth", {"proof_action": "add_password", "target": ""}),
    ("invite", {"invite_token": "invitation-token", "timezone_name": "UTC"}),
])
def test_protected_flows_send_s256_challenge(monkeypatch, action, options):
    request, _ = _request({"account_id": 1, "auth_version": 4, "csrf": "csrf"})
    request.app.state.oauth = _real_oauth()
    request.app.state.config = SimpleNamespace(
        oidc_issuer="https://idp.example/", display_tz="UTC", app_version="test",
    )

    @asynccontextmanager
    async def connection(_pool, *, lane="identity"):
        yield object()

    async def start(_conn, **_kwargs):
        return True

    monkeypatch.setattr(auth, "control_connection", connection)
    monkeypatch.setattr(auth, "start_oidc_attempt", start)
    account = None if action == "invite" else {"id": 1, "auth_version": 4}

    response = asyncio.run(_oidc_protected_redirect(
        request, action=action, account=account, **options
    ))

    destination = oidc_authorization_url(response)
    _assert_pkce(destination, request.session)
    if action == "reauth":
        params = parse_qs(urlsplit(destination).query)
        assert params["max_age"] == ["0"]
        assert params["prompt"] == ["login"]
