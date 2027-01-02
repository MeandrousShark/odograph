"""Maintenance commands surface every schema refusal without a database."""
from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager

import pytest

import app.application_roles as application_roles
import app.diagnose as diagnose
import app.manage_account as manage_account
import app.reprocess_detector as reprocess_detector
import app.resnap as resnap
from app.db import (
    EMPTY_DATABASE_SQL,
    SchemaDamagedError, SchemaPendingError, SchemaTooNewError, SchemaTooOldError, SchemaUnversionedError,
)
from app.role_setup import RoleSetupError

REFUSALS = [SchemaTooNewError(53, 52), SchemaTooOldError(51), SchemaDamagedError(30), SchemaUnversionedError(),
            SchemaPendingError(100)]


def _refusing(refusal):
    async def refuse(*args, **kwargs):
        raise refusal
    return refuse


def _refusing_pools(refusal):
    @asynccontextmanager
    async def pools(*args, **kwargs):
        raise refusal
        yield  # pragma: no cover
    return pools


class _FakeConnection:
    def __init__(self):
        self.statements = []

    @classmethod
    async def connect(cls, *args, **kwargs):
        return cls._instance

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, statement, params=None):
        self.statements.append(statement)
        return self

    async def fetchone(self):
        return (True,)

    async def fetchall(self):
        return [(10_000,)]


def test_prepare_application_roles_passes_the_refusal_through_unwrapped(monkeypatch):
    conn = _FakeConnection()
    _FakeConnection._instance = conn

    monkeypatch.setattr(application_roles, "_SafeConnection", _FakeConnection)

    with pytest.raises(SchemaTooNewError) as failure:
        asyncio.run(application_roles.prepare_application_roles("postgresql://unused"))
    assert not isinstance(failure.value, RoleSetupError)
    # Only the role check, the locks and the ledger read ran: no contract check
    # and no write.
    assert "rolsuper" in conn.statements[0]
    assert all("pg_advisory_xact_lock" in statement for statement in conn.statements[1:3])
    assert conn.statements[3] == EMPTY_DATABASE_SQL
    assert len(conn.statements) == 6
    assert all(statement.startswith("SELECT") and "schema_migrations" in statement
               for statement in conn.statements[4:])


@pytest.mark.parametrize("command,target", [
    ("verify", "application_role_pools"),
    ("finalize-restore", "finalize_application_restore"),
])
def test_application_roles_command_prints_the_message(monkeypatch, capsys, command, target):
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    monkeypatch.setattr(sys, "argv", ["app.application_roles", command])
    refusing = _refusing_pools if target == "application_role_pools" else _refusing
    for refusal in REFUSALS:
        monkeypatch.setattr(application_roles, target, refusing(refusal))
        with pytest.raises(SystemExit) as exit_info:
            application_roles.main()
        assert exit_info.value.code == 1
        assert capsys.readouterr().err == f"{refusal}\n"


def test_application_roles_command_keeps_role_setup_errors(monkeypatch, capsys):
    async def failing(*args, **kwargs):
        raise RoleSetupError("application database setup failed")

    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    monkeypatch.setattr(sys, "argv", ["app.application_roles", "finalize-restore"])
    monkeypatch.setattr(application_roles, "finalize_application_restore", failing)
    with pytest.raises(SystemExit) as exit_info:
        application_roles.main()
    assert exit_info.value.code == 1
    assert capsys.readouterr().err == "application database setup failed\n"


@pytest.mark.parametrize("argv,target", [
    (["create-admin"], "_create_admin"),
    (["list-accounts"], "_list_accounts"),
    (["reset-password", "7"], "_reset_password"),
])
def test_manage_account_prints_the_message(monkeypatch, capsys, argv, target):
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    for refusal in REFUSALS:
        monkeypatch.setattr(manage_account, target, _refusing(refusal))
        assert manage_account.main(argv) == 1
        captured = capsys.readouterr()
        assert captured.err == f"error: {refusal}\n"
        assert captured.out == ""


def test_manage_account_keeps_other_failures_generic(monkeypatch, capsys):
    async def failing(*args, **kwargs):
        raise RuntimeError("postgresql://secret@host")

    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    monkeypatch.setattr(manage_account, "_list_accounts", failing)
    assert manage_account.main(["list-accounts"]) == 1
    assert capsys.readouterr().err == "error: account operation failed\n"


@pytest.mark.parametrize("command,argv,target", [
    (reprocess_detector, ["--account", "1"], "_reprocess"),
    (resnap, ["--account", "1", "--device", "1"], "_resnap"),
    (resnap, ["--account", "1", "--declined"], "_clear_declined"),
], ids=["reprocess", "resnap", "resnap-declined"])
def test_reprocess_and_resnap_print_the_message(monkeypatch, capsys, command, argv, target):
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    monkeypatch.setenv("SESSION_SECRET", "test-session-secret-long-enough-for-config")
    for refusal in REFUSALS:
        monkeypatch.setattr(command, target, _refusing(refusal))
        assert command.main(argv) == 1
        assert capsys.readouterr().err == f"error: {refusal}\n"


def test_reprocess_detector_keeps_other_failures_to_the_type(monkeypatch, capsys):
    async def failing(*args, **kwargs):
        raise RuntimeError("postgresql://secret@host")

    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    monkeypatch.setenv("SESSION_SECRET", "test-session-secret-long-enough-for-config")
    monkeypatch.setattr(reprocess_detector, "_reprocess", failing)
    assert reprocess_detector.main(["--account", "1"]) == 1
    assert capsys.readouterr().err == "error: detector reprocess failed (RuntimeError)\n"


@pytest.mark.parametrize("error,finding", [
    *((refusal, True) for refusal in REFUSALS),
    (RuntimeError("postgresql://secret@host"), False),
])
def test_diagnose_reports_a_refused_schema_as_a_finding(monkeypatch, capsys, error, finding):
    @asynccontextmanager
    async def pools(*args, **kwargs):
        raise error
        yield  # pragma: no cover

    async def no_connectivity(*args, **kwargs):
        return []

    async def no_ledger(database_url):
        return None

    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    monkeypatch.setenv("SESSION_SECRET", "test-session-secret-long-enough-for-config")
    monkeypatch.setattr(diagnose, "application_role_pools", pools)
    monkeypatch.setattr(diagnose, "run_connectivity_checks", no_connectivity)
    monkeypatch.setattr(diagnose, "_installed_ledger", no_ledger)
    asyncio.run(diagnose._main())
    captured = capsys.readouterr()
    assert f"database: FAILED ({type(error).__name__})" in captured.out
    assert captured.err == (f"error: {error}\n" if finding else "")
    assert "secret" not in captured.out + captured.err


@pytest.mark.parametrize("applied,status", [
    (set(range(1, 53)) | {10_000}, "unknown_migration"),
    (set(range(1, 52)), "too_old"),
    (set(range(1, 53)) - {30}, "damaged"),
    (set(), "unversioned"),
])
def test_diagnose_reads_the_ledger_before_role_setup(monkeypatch, capsys, applied, status):
    def role_setup_reached(*args, **kwargs):
        raise AssertionError("diagnose reached role setup")

    async def no_connectivity(*args, **kwargs):
        return []

    async def ledger(database_url):
        return applied

    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    monkeypatch.setenv("SESSION_SECRET", "test-session-secret-long-enough-for-config")
    monkeypatch.setattr(diagnose, "application_role_pools", role_setup_reached)
    monkeypatch.setattr(diagnose, "run_connectivity_checks", no_connectivity)
    monkeypatch.setattr(diagnose, "_installed_ledger", ledger)
    asyncio.run(diagnose._main())
    captured = capsys.readouterr()
    assert f"migrations: {status}\n" in captured.out
    assert f"  applied: {sorted(applied)}\n" in captured.out
    assert captured.err.startswith("error: ")
