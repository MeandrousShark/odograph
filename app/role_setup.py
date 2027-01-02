"""Managed role identities and the connections that use them.

DATABASE_URL is the only installation secret input; managed role passwords are
stored in protected database state and consequently travel with a full
database dump.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from uuid import UUID

from psycopg import AsyncConnection, sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg_pool import AsyncConnectionPool

from app.account_context import CONTROL_ROLE, MIGRATE_ROLE, RUNTIME_ROLE

BOOTSTRAP_ROLE = "odograph_bootstrap"
ALL_ROLES = (MIGRATE_ROLE, BOOTSTRAP_ROLE, CONTROL_ROLE, RUNTIME_ROLE)


class RoleSetupError(RuntimeError):
    """A sanitized setup, connection, or security-contract failure."""


@dataclass(frozen=True)
class ManagedRoleState:
    database_name: str
    installation_id: UUID
    contract_version: str
    owner_role: str
    runtime_password: str = field(default="", repr=False)
    control_password: str = field(default="", repr=False)


@dataclass(frozen=True)
class RolePools:
    control: AsyncConnectionPool
    runtime: AsyncConnectionPool


class _SafeConnection(AsyncConnection):
    @classmethod
    async def connect(cls, *args, **kwargs):
        try:
            return await super().connect(*args, **kwargs)
        except Exception:
            raise RoleSetupError("database connection failed") from None


async def disable_session_jit(conn) -> None:
    # JIT compilation of the trip archive query costs seconds and its own work is milliseconds.
    await conn.execute("SET jit = off")


def role_conninfo(database_url: str, state: ManagedRoleState, role: str) -> str:
    """Build a restricted connection internally; never print the result."""
    if role not in (CONTROL_ROLE, RUNTIME_ROLE):
        raise RoleSetupError("unknown restricted identity")
    try:
        params = conninfo_to_dict(database_url)
        params.update(user=role, password=(state.control_password if role == CONTROL_ROLE
                                          else state.runtime_password),
                      dbname=state.database_name, connect_timeout="5")
        return make_conninfo(**params)
    except Exception:
        raise RoleSetupError("invalid database connection configuration") from None


async def _identities(conn, *, quarantine=False):
    created = set()
    for role in ALL_ROLES:
        cur = await conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,))
        if await cur.fetchone() is None:
            created.add(role)
            await conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        await conn.execute(sql.SQL(
            "ALTER ROLE {} {} NOSUPERUSER NOBYPASSRLS NOCREATEDB "
            "NOCREATEROLE NOREPLICATION INHERIT"
        ).format(sql.Identifier(role),sql.SQL("LOGIN" if not quarantine and role in (CONTROL_ROLE,RUNTIME_ROLE) else "NOLOGIN")))
        cur = await conn.execute(
            "SELECT parent.rolname FROM pg_auth_members m "
            "JOIN pg_roles parent ON parent.oid=m.roleid "
            "JOIN pg_roles member ON member.oid=m.member WHERE member.rolname=%s", (role,)
        )
        for (parent,) in await cur.fetchall():
            await conn.execute(sql.SQL("REVOKE {} FROM {}").format(
                sql.Identifier(parent), sql.Identifier(role)))
        cur = await conn.execute(
            "SELECT member.rolname FROM pg_auth_members m JOIN pg_roles member ON member.oid=m.member "
            "JOIN pg_roles parent ON parent.oid=m.roleid WHERE parent.rolname=%s", (role,))
        for (member,) in await cur.fetchall():
            await conn.execute(sql.SQL("REVOKE {} FROM {}").format(sql.Identifier(role),sql.Identifier(member)))
        await conn.execute(sql.SQL("ALTER ROLE {} RESET ALL").format(sql.Identifier(role)))
        cur = await conn.execute(
            "SELECT d.datname FROM pg_db_role_setting s JOIN pg_database d ON d.oid=s.setdatabase "
            "WHERE s.setrole=(SELECT oid FROM pg_roles WHERE rolname=%s)", (role,)
        )
        for (database,) in await cur.fetchall():
            await conn.execute(sql.SQL("ALTER ROLE {} IN DATABASE {} RESET ALL").format(
                sql.Identifier(role), sql.Identifier(database)))

    return created


def _policy_expression(value):
    return re.sub(r"[\s()]", "", value or "")
