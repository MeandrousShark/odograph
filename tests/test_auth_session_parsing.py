from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.auth import AuthRedirect, require_user, require_legacy_establishment


class _Cursor:
    def __init__(self, row):
        self.row = row

    async def execute(self, *args, **kwargs):
        return self

    async def fetchone(self):
        return self.row


class _Connection:
    def __init__(self, account):
        self.account = account

    def cursor(self, row_factory=None):
        return _Cursor(self.account)

    async def execute(self, *args, **kwargs):
        return _Cursor((None,) if "current_setting" in args[0] else (self.account is not None,))


class _ConnectionContext:
    def __init__(self, pool):
        self.pool = pool

    async def __aenter__(self):
        self.pool.connection_count += 1
        return _Connection(self.pool.account)

    async def __aexit__(self, *exc_info):
        return False


class _Pool:
    def __init__(self, account=None):
        self.account = account
        self.connection_count = 0

    def connection(self):
        return _ConnectionContext(self)


def _request(session, *, account=None, issuer="https://idp.example.com/",
             allowed_email="admin@example.com"):
    pool = _Pool(account)
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                config=SimpleNamespace(
                    dev_no_auth=False,
                    initial_admin_signup=False,
                    allowed_email=allowed_email,
                    oidc_issuer=issuer,
                ),
                oauth=object(),
                control_pool=pool,
            )
        ),
        session=dict(session),
    )
    return request, pool


@pytest.mark.parametrize(
    "session",
    [
        {"account_id": 1},
        {"auth_version": 1},
        {"account_id": True, "auth_version": 1},
        {"account_id": 1, "auth_version": False},
        {"account_id": 0, "auth_version": 1},
        {"account_id": -1, "auth_version": 1},
        {"account_id": 2**63, "auth_version": 1},
        {"account_id": 1, "auth_version": 2**63},
        {"account_id": 1, "auth_version": 0},
        {"account_id": "1", "auth_version": 1},
        {"account_id": 1, "auth_version": "é"},
        {"account_id": [], "auth_version": 1},
        {"account_id": 1, "auth_version": {}},
    ],
)
def test_malformed_account_session_fails_closed_without_database_access(session):
    request, pool = _request(session)

    with pytest.raises(AuthRedirect):
        asyncio.run(require_user(request))

    assert request.session == {}
    assert pool.connection_count == 0


def test_exact_positive_integer_account_session_is_accepted(monkeypatch):
    import app.auth

    async def bind_account(request, account):
        return app.auth._account_user(account)

    monkeypatch.setattr(app.auth, "_bind_account", bind_account)
    account = {
        "id": 1,
        "email": "admin@example.com",
        "password_hash": "hash",
        "is_admin": True,
        "is_enabled": True,
        "auth_version": 2,
        "avatar_mime": None,
        "avatar_updated_at": None,
    }
    request, pool = _request(
        {"account_id": 1, "auth_version": 2, "csrf": "csrf"}, account=account
    )

    user = asyncio.run(require_user(request))

    assert user["id"] == 1
    assert user["has_avatar"] is False
    assert user["avatar_version"] == 0
    assert pool.connection_count == 1


@pytest.mark.parametrize(
    "legacy",
    [
        None,
        True,
        "legacy",
        [],
        {},
        {"issuer": "https://idp.example.com", "subject": ""},
        {"issuer": "https://idp.example.com", "subject": 123},
        {"issuer": 123, "subject": "subject-1"},
        {"issuer": "https://old-idp.example.com", "subject": "subject-1"},
    ],
)
def test_malformed_or_wrong_issuer_legacy_session_fails_closed(legacy):
    request, pool = _request({"legacy_oidc": legacy, "csrf": "csrf"})

    with pytest.raises(AuthRedirect):
        asyncio.run(require_legacy_establishment(request))

    assert request.session == {}
    assert pool.connection_count == 0


def test_configured_issuer_change_invalidates_existing_legacy_cookie():
    request, _ = _request(
        {"legacy_oidc": _verified_legacy()},
        issuer="https://replacement.example.com",
    )

    with pytest.raises(AuthRedirect):
        asyncio.run(require_legacy_establishment(request))

    assert request.session == {}


def _verified_legacy(**overrides):
    legacy = {
        "issuer": "https://idp.example.com",
        "subject": "subject-1",
        "name": "Legacy Admin",
        "email": "Admin@Example.com",
        "email_verified": True,
    }
    legacy.update(overrides)
    return legacy


def test_valid_legacy_session_binds_to_normalized_current_issuer():
    request, pool = _request({"legacy_oidc": _verified_legacy()})

    user = asyncio.run(require_legacy_establishment(request))

    assert user["legacy_oidc"] is True
    assert pool.connection_count == 1


@pytest.mark.parametrize(
    "legacy",
    [
        _verified_legacy(email_verified=None),
        _verified_legacy(email_verified=False),
        _verified_legacy(email_verified="true"),
        _verified_legacy(email_verified=1),
        _verified_legacy(email=None),
        _verified_legacy(email="other@example.com"),
        {k: v for k, v in _verified_legacy().items() if k != "email_verified"},
    ],
)
def test_legacy_session_without_verified_allowed_email_fails_closed(legacy):
    request, pool = _request({"legacy_oidc": legacy, "csrf": "csrf"})

    with pytest.raises(AuthRedirect):
        asyncio.run(require_legacy_establishment(request))

    assert request.session == {}
    assert pool.connection_count == 0


def test_legacy_session_without_allowed_email_setting_fails_closed():
    request, _ = _request(
        {"legacy_oidc": _verified_legacy(), "csrf": "csrf"}, allowed_email=""
    )

    with pytest.raises(AuthRedirect):
        asyncio.run(require_legacy_establishment(request))

    assert request.session == {}


def test_legacy_session_after_oidc_is_removed_is_cleared():
    request, pool = _request(
        {"legacy_oidc": _verified_legacy(), "csrf": "csrf"}, issuer=""
    )
    request.app.state.oauth = None

    with pytest.raises(AuthRedirect):
        asyncio.run(require_legacy_establishment(request))

    assert request.session == {}
    assert pool.connection_count == 0


@pytest.mark.parametrize(
    "old_user",
    [
        None,
        True,
        "user",
        {},
        {"sub": ""},
        {"sub": 1},
        {"sub": False},
        {"sub": "subject-1", "name": "Old Admin", "email": "admin@example.com"},
    ],
)
def test_pre_account_user_session_is_cleared_and_never_converted(old_user):
    request, pool = _request({"user": old_user, "csrf": "csrf"})

    with pytest.raises(AuthRedirect):
        asyncio.run(require_legacy_establishment(request))

    assert request.session == {}
    assert pool.connection_count == 0


def test_accountless_legacy_session_cannot_enter_personal_routes():
    request, pool = _request({
        "legacy_oidc": {"issuer": "https://idp.example.com", "subject": "subject-1"},
        "csrf": "csrf",
    })
    with pytest.raises(AuthRedirect):
        asyncio.run(require_user(request))
    assert pool.connection_count == 0
