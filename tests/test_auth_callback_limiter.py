"""/auth/callback rate limiting (app/auth.py). Authlib's `state` check
stops a cold drive-by, but a scripted caller can loop "fetch a fresh
state-bearing session, then hand back a garbage code" indefinitely, and
each iteration is a real outbound token-exchange request to the identity
provider from this app's own egress address. These tests prove: repeated
rejected callbacks trip the shared login_limiter; a blocked caller never
reaches authorize_access_token at all (the actual outbound call); an
ALLOWED_EMAIL or unverified-email rejection also counts as a failure; and
a non-OAuthError failure (standing in for the provider being unreachable)
is not charged to the caller's ledger. With no account and no
ALLOWED_EMAIL, a sign-in callback is 404 before any provider call.

tests/test_forwarded_allow_ips_spoofing.py covers the header-spoofing
property for this same endpoint, following that file's conventions.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from authlib.integrations.base_client import OAuthError
from fastapi import FastAPI, Request, Response
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import HTMLResponse, JSONResponse

from app.auth import GENERIC_OIDC_ERROR, make_router
from app.ingest import FailedAuthLimiter

MAX_FAILURES = 3


class _RejectingOAuthClient:
    """Raises OAuthError every time, like authlib does for a garbage/
    replayed code or a mismatched state -- the abuse case this limiter
    exists to cap. Counts calls so a test can prove a blocked caller never
    reaches this at all.
    """

    def __init__(self):
        self.calls = 0

    async def authorize_access_token(self, request):
        self.calls += 1
        raise OAuthError(error="invalid_grant", description="bad code")


class _OutageOAuthClient:
    """Raises something other than OAuthError, standing in for a transport
    failure or a 5xx from the identity provider -- not the caller's fault.
    """

    def __init__(self):
        self.calls = 0

    async def authorize_access_token(self, request):
        self.calls += 1
        raise ConnectionError("idp unreachable")


class _SucceedingOAuthClient:
    def __init__(self, userinfo):
        self.calls = 0
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        self.calls += 1
        return {"userinfo": self.userinfo}


class _NoAccountCursor:
    def __init__(self):
        self.query = ""

    async def execute(self, *args, **kwargs):
        self.query = args[0] if args else ""
        return self

    async def fetchone(self):
        if "current_setting" in self.query:
            return (None,)
        if "SELECT EXISTS" in self.query:
            return (False,)
        return None


class _NoAccountConn:
    def cursor(self, row_factory=None):
        return _NoAccountCursor()

    async def execute(self, *args, **kwargs):
        cursor = _NoAccountCursor()
        return await cursor.execute(*args, **kwargs)


class _NoAccountContext:
    async def __aenter__(self):
        return _NoAccountConn()

    async def __aexit__(self, *exc_info):
        return False


class _NoAccountPool:
    def connection(self):
        return _NoAccountContext()


class _Templates:
    """Stands in for Jinja: records the rendered page and its context."""

    def __init__(self):
        self.rendered: list[tuple[str, dict]] = []

    def TemplateResponse(self, request, name, context, status_code=200, **kwargs):
        self.rendered.append((name, context))
        return HTMLResponse(
            f"<p>{context.get('error') or ''}</p>", status_code=status_code
        )


def _app(oauth_client, *, allowed_email: str = "admin@example.com"):
    app = FastAPI()
    app.state.security_link_base = ""
    app.state.templates = _Templates()
    app.add_middleware(
        SessionMiddleware, secret_key="test-secret", same_site="lax", https_only=False
    )
    app.state.config = SimpleNamespace(
        dev_no_auth=False,
        initial_admin_signup=False,
        allowed_email=allowed_email,
        oidc_issuer="https://idp.example.com",
    )
    app.state.oauth = SimpleNamespace(pocketid=oauth_client)
    app.state.control_pool = _NoAccountPool()
    app.state.login_limiter = FailedAuthLimiter(max_failures=MAX_FAILURES, window_s=900)

    # Test-only routes to plant and inspect session content around the
    # callback, same approach tests/test_auth_logout.py uses -- the real
    # session is only reachable through actual dispatch, not by calling the
    # handler function directly.
    @app.post("/test/plant-session")
    async def plant(request: Request):
        request.session["csrf"] = "preplanted-csrf"
        request.session["evil"] = "sneaky-preplanted-value"
        return Response(status_code=204)

    @app.get("/test/session")
    async def read_session(request: Request):
        return JSONResponse(dict(request.session))

    app.include_router(make_router())
    return app


async def _get_callback(app, *, peer=("203.0.113.5", 51000)):
    transport = httpx.ASGITransport(app=app, client=peer)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", follow_redirects=False
    ) as client:
        return await client.get("/auth/callback?code=garbage&state=login.whatever")


def test_repeated_rejected_callbacks_trip_the_limiter():
    oauth_client = _RejectingOAuthClient()
    app = _app(oauth_client)

    async def run():
        results = []
        for _ in range(MAX_FAILURES + 2):
            results.append((await _get_callback(app)).status_code)
        return results

    results = asyncio.run(run())
    assert results[:MAX_FAILURES] == [401] * MAX_FAILURES
    assert results[MAX_FAILURES:] == [429] * 2
    # Rejections render the sign-in page with the unchanged message.
    assert [name for name, _ in app.state.templates.rendered] == ["login.html"] * MAX_FAILURES
    assert {c["error"] for _, c in app.state.templates.rendered} == {GENERIC_OIDC_ERROR}
    # One real token-exchange attempt per rejected callback, no more.
    assert oauth_client.calls == MAX_FAILURES


def test_blocked_caller_never_reaches_authorize_access_token():
    oauth_client = _RejectingOAuthClient()
    app = _app(oauth_client)

    async def run():
        for _ in range(MAX_FAILURES):
            await _get_callback(app)
        assert oauth_client.calls == MAX_FAILURES
        blocked = await _get_callback(app)
        return blocked

    blocked = asyncio.run(run())
    assert blocked.status_code == 429
    # The whole point: a blocked caller must never trigger the outbound
    # call to the identity provider.
    assert oauth_client.calls == MAX_FAILURES


def test_callback_without_protected_flow_state_is_rejected_before_token_exchange():
    oauth_client = _SucceedingOAuthClient({"email": "admin@example.com", "sub": "1"})
    app = _app(oauth_client)

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            return await client.get("/auth/callback?code=garbage")

    response = asyncio.run(run())
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("text/html")
    assert GENERIC_OIDC_ERROR in response.text
    assert app.state.templates.rendered[-1][0] == "login.html"
    assert oauth_client.calls == 0


def test_cross_session_link_callback_is_rejected_before_token_exchange():
    oauth_client = _SucceedingOAuthClient({"email": "admin@example.com", "sub": "1"})
    app = _app(oauth_client)

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            return await client.get(
                "/auth/callback?code=valid&state=link.from-another-session"
            )

    response = asyncio.run(run())
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("text/html")
    assert GENERIC_OIDC_ERROR in response.text
    assert app.state.templates.rendered[-1][0] == "login.html"
    assert oauth_client.calls == 0


def test_rejected_allowed_email_also_counts_as_a_failure():
    oauth_client = _SucceedingOAuthClient(
        {"email": "not-the-admin@example.com", "sub": "not-admin"}
    )
    app = _app(oauth_client, allowed_email="admin@example.com")

    async def run():
        results = []
        for _ in range(MAX_FAILURES + 1):
            results.append((await _get_callback(app)).status_code)
        return results

    results = asyncio.run(run())
    assert results[:MAX_FAILURES] == [403] * MAX_FAILURES
    assert results[MAX_FAILURES] == 429
    assert {c["error"] for _, c in app.state.templates.rendered} == {
        "This instance is not configured for your account."
    }


def test_successful_callback_records_no_failure():
    oauth_client = _SucceedingOAuthClient(
        {"email": "admin@example.com", "sub": "1", "email_verified": True}
    )
    app = _app(oauth_client, allowed_email="admin@example.com")

    async def run():
        results = []
        for _ in range(MAX_FAILURES + 2):
            results.append((await _get_callback(app)).status_code)
        return results

    results = asyncio.run(run())
    # A real OIDC flow never repeats the same code, but the point here is
    # only that success itself never feeds the limiter -- every one of
    # these redirects, none is ever blocked.
    assert results == [303] * (MAX_FAILURES + 2)


@pytest.mark.parametrize("subject", [None, "", 0, False, [], {}])
def test_callback_without_valid_string_subject_fails_and_is_limited(subject):
    oauth_client = _SucceedingOAuthClient(
        {"email": "admin@example.com", "sub": subject}
    )
    app = _app(oauth_client, allowed_email="admin@example.com")

    async def run():
        return [(await _get_callback(app)).status_code for _ in range(MAX_FAILURES + 1)]

    results = asyncio.run(run())
    assert results == [401] * MAX_FAILURES + [429]


def test_non_oauth_error_failure_is_not_charged_to_the_callers_ledger():
    oauth_client = _OutageOAuthClient()
    app = _app(oauth_client)

    async def run():
        results = []
        for _ in range(MAX_FAILURES + 2):
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                results.append(
                    (
                        await client.get(
                            "/auth/callback?code=x&state=login.whatever"
                        )
                    ).status_code
                )
        return results

    results = asyncio.run(run())
    # Every attempt reaches the identity-provider call and every one
    # surfaces as the app's generic 500 (an outage is diagnosable, not a
    # rejected credential) -- none of them ever gets blocked.
    assert results == [500] * (MAX_FAILURES + 2)
    assert oauth_client.calls == MAX_FAILURES + 2


def test_successful_callback_clears_pre_login_session_and_remints_csrf():
    oauth_client = _SucceedingOAuthClient(
        {"email": "admin@example.com", "sub": "1", "email_verified": True}
    )
    app = _app(oauth_client, allowed_email="admin@example.com")

    async def run():
        transport = httpx.ASGITransport(app=app, client=("203.0.113.5", 51000))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", follow_redirects=False
        ) as client:
            await client.post("/test/plant-session")
            callback_response = await client.get(
                "/auth/callback?code=garbage&state=login.whatever"
            )
            assert callback_response.status_code == 303

            session = (await client.get("/test/session")).json()
            # session.clear() ran: the pre-planted key is gone and the CSRF
            # token minted for the now-authenticated session is a fresh one,
            # not the pre-login value a fixation attack would have planted.
            assert "evil" not in session
            assert session["legacy_oidc"]["email"] == "admin@example.com"
            assert session["legacy_oidc"]["subject"] == "1"
            assert session["legacy_oidc"]["email_verified"] is True
            assert session["csrf"] != "preplanted-csrf"

    asyncio.run(run())


def test_accountless_callback_without_allowed_email_is_404_before_token_exchange():
    oauth_client = _SucceedingOAuthClient(
        {"email": "admin@example.com", "sub": "1", "email_verified": True}
    )
    app = _app(oauth_client, allowed_email="")

    async def run():
        return [(await _get_callback(app)).status_code for _ in range(MAX_FAILURES + 1)]

    assert asyncio.run(run()) == [404] * (MAX_FAILURES + 1)
    assert oauth_client.calls == 0


@pytest.mark.parametrize(
    "userinfo",
    [
        {"email": "admin@example.com", "sub": "1"},
        {"email": "admin@example.com", "sub": "1", "email_verified": False},
        {"email": "admin@example.com", "sub": "1", "email_verified": "true"},
        {"email": "admin@example.com", "sub": "1", "email_verified": 1},
        {"email": "other@example.com", "sub": "1", "email_verified": True},
    ],
)
def test_accountless_claim_needs_allowed_email_and_verified_true(userinfo, caplog):
    oauth_client = _SucceedingOAuthClient(userinfo)
    app = _app(oauth_client)

    async def run():
        transport = httpx.ASGITransport(app=app, client=("203.0.113.5", 51000))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", follow_redirects=False
        ) as client:
            results = []
            for _ in range(MAX_FAILURES + 1):
                response = await client.get(
                    "/auth/callback?code=garbage&state=login.whatever"
                )
                results.append(response.status_code)
            session = (await client.get("/test/session")).json()
            return results, session

    with caplog.at_level("WARNING", logger="app.auth"):
        results, session = asyncio.run(run())
    assert results == [403] * MAX_FAILURES + [429]
    assert {c["error"] for _, c in app.state.templates.rendered} == {
        "This instance is not configured for your account."
    }
    warnings = [
        r for r in caplog.records
        if r.getMessage() == "Rejected legacy OIDC login from unauthorized account"
    ]
    assert len(warnings) == MAX_FAILURES
    assert "legacy_oidc" not in session
