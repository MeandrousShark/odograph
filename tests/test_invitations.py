"""The upgrade migrations and current role contract install the same functions,
and password redemption refuses a malformed token before hashing."""
from __future__ import annotations

import asyncio
import re
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from psycopg import Error

import app.invitations as invitations
from app.application_roles import SQL_DIR
from app.db import INVITATION_EMAIL_LOCK_CLASS_ID
from tests.contract_1x import INVITATION_FUNCTIONS


def test_migrations_match_current_invitation_functions():
    current = (SQL_DIR / "member_invitations.sql").read_text()
    for function in INVITATION_FUNCTIONS:
        if "redeem_oidc" in function:
            migration_name = "032_oidc_member_invitation.sql"
        elif "redeem_member" in function:
            migration_name = "029_invitations.sql"
        else:
            migration_name = "034_admin_invitations.sql"
        migration = (SQL_DIR.parent.parent / "migrations" / migration_name).read_text()
        name = function.split("(", 1)[0]
        pattern = rf"CREATE (?:OR REPLACE )?FUNCTION {re.escape(name)}\(.*?AS\s+(\$body\$)(.*?)\1"
        migration_body = re.search(pattern, migration, re.S | re.I).group(2)
        current_body = re.search(pattern, current, re.S | re.I).group(2)
        assert migration_body == current_body


def test_invitation_email_lock_uses_registered_namespace():
    migrations = [
        (SQL_DIR.parent.parent / "migrations" / name).read_text()
        for name in ("029_invitations.sql", "032_oidc_member_invitation.sql",
                     "034_admin_invitations.sql")
    ]
    current = (SQL_DIR / "member_invitations.sql").read_text()
    lock_call = f"pg_advisory_xact_lock({INVITATION_EMAIL_LOCK_CLASS_ID},"
    assert [migration.count(lock_call) for migration in migrations] == [2, 1, 4]
    assert current.count(lock_call) == 6


class _RefusingConnection:
    def __init__(self):
        self.executed = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, query, params):
        self.executed.append(query)
        raise Error("invitation unavailable")


def _record_hashing(monkeypatch):
    hashed = []

    async def owned_thread(function, *args):
        hashed.append(args)
        return "hash"

    monkeypatch.setattr(invitations, "owned_thread", owned_thread)
    return hashed


@pytest.mark.parametrize("token", [
    None, "", "copied-bearer", "A" * 42, "A" * 44, "A" * 42 + "=", "A" * 42 + "+",
    "A" * 42 + "\u00e9", "A" * 43 + "\n", "A" * 256,
])
def test_password_redemption_refuses_malformed_token_before_hashing(monkeypatch, token):
    hashed = _record_hashing(monkeypatch)
    conn = _RefusingConnection()

    with pytest.raises(invitations.InvitationUnavailable):
        asyncio.run(invitations.redeem_invitation(conn, token, "good password"))

    assert hashed == []
    assert conn.executed == []


def test_password_redemption_hashes_for_an_issued_token_shape(monkeypatch):
    hashed = _record_hashing(monkeypatch)
    conn = _RefusingConnection()

    with pytest.raises(invitations.InvitationUnavailable):
        asyncio.run(invitations.redeem_invitation(
            conn, secrets.token_urlsafe(32), "good password"
        ))

    assert hashed == [("good password",)]
    assert len(conn.executed) == 1
