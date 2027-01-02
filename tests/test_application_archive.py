"""Restore the complete activated application schema from a real PG16 archive."""
from __future__ import annotations

import asyncio
import hashlib
from datetime import timedelta

import psycopg
import pytest
from psycopg import sql

from app.account_context import AccountPool, AccountPrincipal
from app.application_roles import (
    OWNED_TABLES, RESTORE_AUTH_VERSION_STEP, TABLES, application_role_pools, contract_entries,
    finalize_application_restore, prepare_application_restore, prepare_application_roles,
)
from app.db import make_pool
from app.portable.export import _fetch_export_trips
from test_account_context_archive import (
    DB_OWNER, DB_OWNER_PASSWORD, _Clusters, _assert_pg16_clients,
    _dump_archive, _restore_archive, _role_password,
)

pytestmark = pytest.mark.ops


def _snapshot(database_url):
    """Compare all rows and sequence states without exposing credential values."""
    with psycopg.connect(database_url) as conn:
        rows = []
        for schema, table in [("public", table) for table in TABLES] + [
            ("odograph_service", "managed_role_state"),
            ("odograph_service", "recovery_metadata"),
        ]:
            # Restore reconciliation starts a fresh transaction baseline.
            # Its previous transaction's counters and xid are transient.
            if table == "storage_quota_baseline":
                continue
            data = conn.execute(sql.SQL("SELECT * FROM {}.{}").format(
                sql.Identifier(schema), sql.Identifier(table))).fetchall()
            rows.append((schema, table, sorted(data, key=repr)))
        for (sequence,) in conn.execute(
            "SELECT sequencename FROM pg_sequences WHERE schemaname='public' ORDER BY sequencename"
        ).fetchall():
            rows.append((sequence, conn.execute(sql.SQL("SELECT last_value,is_called FROM {}").format(
                sql.Identifier("public", sequence))).fetchone()))
        return hashlib.sha256(repr(rows).encode()).hexdigest()


async def _seed(database_url):
    from app.accounts import create_admin
    from app.tracking import create_device
    pool = make_pool(database_url)
    await pool.open(wait=True)
    try:
        await prepare_application_roles(database_url)
        async with application_role_pools(database_url) as roles:
            async with roles.control.connection() as conn:
                first = await create_admin(conn, "a@example.invalid", "synthetic-hash")
            # Test-only member account inserted directly by the owner role.
            async with pool.connection() as conn:
                await conn.execute("INSERT INTO accounts(id,email,password_hash,is_admin) VALUES(73,'b@example.invalid','synthetic-hash',false)")
                await conn.execute("INSERT INTO account_settings(account_id) VALUES(73)")
            for owner in (first["id"], 73):
                bound = AccountPool(roles.runtime, AccountPrincipal(owner, True, 1))
                async with bound.connection() as conn:
                    issued = await create_device(conn, "same-label")
                    message_id = (await (await conn.execute(
                        "INSERT INTO raw_messages(account_id,tracking_device_id,payload) "
                        "VALUES(%s,%s,'{\"_type\":\"waypoint\"}'::jsonb) RETURNING id",
                        (owner, issued.tracking_device_id),
                    )).fetchone())[0]
                    await conn.execute("SELECT public.storage_record_replay(%s,%s,'device',%s)",
                                       (owner, message_id, str(issued.tracking_device_id)))
                    trip_id = (await (await conn.execute(
                        "INSERT INTO trips(account_id,device,source,started_at,ended_at,distance_m,category) "
                        "VALUES(%s,'portable provenance','manual','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z',%s,'business') "
                        "RETURNING id",
                        (owner, owner * 100),
                    )).fetchone())[0]
                    await conn.execute(
                        "INSERT INTO trip_warning_acks(account_id,trip_id,kind,trip_started_at,trip_ended_at) "
                        "VALUES(%s,%s,'recording_gap','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
                        (owner, trip_id),
                    )
                    await conn.execute(
                        "INSERT INTO geocode_retry(account_id,rounded_lat,rounded_lon,attempted_at,"
                        "next_attempt_at,failure_count,failure_reason,capacity_paused,capacity_needed_bytes) "
                        "VALUES(%s,35.1234,139.5678,'2026-01-01','2026-01-01T01:00Z',4,'transport',true,128)",
                        (owner,),
                    )
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE geocode_discovery SET cursor_trip_id=73,generation=5,round_generation=4,"
                    "scanned_generation=3,last_unit='discovery'")
                assert await (await conn.execute(
                    "SELECT public.storage_usage_consistent()")).fetchone() == (True,)
            return first["id"], roles.runtime.conninfo
    finally:
        await pool.close()


def _row_security(database_url):
    """RLS flags on every table and every policy, as the catalog reports them."""
    with psycopg.connect(database_url) as conn:
        flags = conn.execute(
            "SELECT relname,relrowsecurity,relforcerowsecurity FROM pg_class "
            "WHERE relnamespace='public'::regnamespace AND relname=ANY(%s) ORDER BY relname",
            (list(TABLES),)).fetchall()
        policies = conn.execute(
            "SELECT tablename,policyname,roles::text,cmd,qual,with_check FROM pg_policies "
            "WHERE schemaname='public' ORDER BY 1,2").fetchall()
        return flags, policies


async def _verify(database_url, first, version=1):
    async with application_role_pools(database_url) as roles:
        # Unscoped SQL on the runtime role: only the restored policies isolate.
        async with roles.runtime.connection() as conn:
            for table in OWNED_TABLES:
                count = (await (await conn.execute(sql.SQL("SELECT count(*) FROM {}").format(
                    sql.Identifier(table)))).fetchone())[0]
                assert count == 0, table
        for owner, other in ((first, 73), (73, first)):
            bound = AccountPool(roles.runtime, AccountPrincipal(owner, True, version))
            async with bound.connection() as conn:
                owners = await (await conn.execute(
                    "SELECT (SELECT array_agg(DISTINCT account_id) FROM trips),"
                    "(SELECT array_agg(DISTINCT account_id) FROM tracking_devices),"
                    "(SELECT array_agg(DISTINCT account_id) FROM ingest_credentials)")).fetchone()
                assert owners == ([owner], [owner], [owner])
                assert await (await conn.execute(
                    "SELECT account_id,failure_count,failure_reason::text,next_attempt_at-attempted_at "
                    "FROM geocode_retry")).fetchall() == [(owner, 4, "transport", timedelta(hours=1))]
                assert await (await conn.execute(
                    "SELECT account_id,cursor_trip_id,generation,round_generation,scanned_generation,last_unit::text "
                    "FROM geocode_discovery")).fetchall() == [(owner, 73, 5, 4, 3, "discovery")]
                assert await (await conn.execute(
                    "SELECT account_id,capacity_paused,capacity_needed_bytes FROM geocode_retry"
                )).fetchall() == [(owner, True, 128)]
                assert await (await conn.execute(
                    "SELECT a.account_id,a.kind::text FROM trip_warning_acks a "
                    "JOIN trips t ON t.account_id=a.account_id AND t.id=a.trip_id"
                )).fetchall() == [(owner, "recording_gap")]
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    async with conn.transaction():
                        await conn.execute("SELECT * FROM raw_replay_receipts")
                message_id, device_id, payload = (await (await conn.execute(
                    "SELECT id,tracking_device_id,payload::text FROM raw_messages"
                )).fetchone())
                assert await (await conn.execute(
                    "SELECT public.storage_find_replay(%s,'device',%s,%s,%s)",
                    (owner, str(device_id), hashlib.sha256(payload.encode()).digest(), payload),
                )).fetchone() == (message_id,)
                assert (await conn.execute("UPDATE trips SET notes='cross' WHERE account_id=%s",
                                           (other,))).rowcount == 0
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    async with conn.transaction():
                        await conn.execute(
                            "INSERT INTO trips(account_id,device,source,started_at,ended_at,distance_m) "
                            "VALUES(%s,'cross','manual','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z',1)",
                            (other,))
        for owner in (first, 73):
            bound = AccountPool(roles.runtime, AccountPrincipal(owner, True, version))
            async with bound.connection() as conn:
                trips = await _fetch_export_trips(conn)
            assert len(trips) == 1
            assert trips[0]["distance_m"] == owner * 100
        async with roles.control.connection() as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                async with conn.transaction():
                    await conn.execute("SELECT * FROM trips")


def test_application_archive_preserves_rows_credentials_sequences_and_restricted_sessions(tmp_path):
    clusters = _Clusters()
    try:
        source, target = clusters.start_many(2)
        _assert_pg16_clients(source)
        first, runtime_info = asyncio.run(_seed(source.database_url))
        with psycopg.connect(source.database_url) as conn:
            conn.execute(
                "UPDATE storage_grants SET limit_mode='custom',account_limit_bytes=1,raw_limit_bytes=1,"
                "enhancement_limit_bytes=1 WHERE account_id=73")
        before = _snapshot(source.database_url)
        security_before = _row_security(source.database_url)
        assert [row[0] for row in security_before[0] if row[1:] == (True, True)] == sorted(
            table for table, entry in contract_entries().items() if entry.policies is not None)
        assert {row[:2] for row in security_before[1]} == {
            (table, name) for table, entry in contract_entries().items() for name in entry.policies or ()}
        archive = tmp_path / "application.dump"
        result = _dump_archive(source, user=DB_OWNER, password=DB_OWNER_PASSWORD, archive=archive)
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        restricted = _dump_archive(source, user="odograph_runtime", password=_role_password(runtime_info),
                                   archive=tmp_path / "restricted.dump")
        assert restricted.returncode != 0
        del runtime_info
        asyncio.run(prepare_application_restore(target.database_url))
        restored = _restore_archive(target, archive)
        assert restored.returncode == 0, restored.stderr.decode(errors="replace")
        asyncio.run(finalize_application_restore(target.database_url))
        # Finalization signs every account out: sessions issued before the
        # restore, including any revoked after the backup, no longer match.
        with psycopg.connect(target.database_url) as conn:
            [restored_version] = conn.execute(
                "SELECT array_agg(DISTINCT auth_version) FROM accounts").fetchone()[0]
            step = restored_version - 1
            assert RESTORE_AUTH_VERSION_STEP == 1_000_000_000
            assert RESTORE_AUTH_VERSION_STEP <= step < RESTORE_AUTH_VERSION_STEP + 2**48
            conn.execute("UPDATE accounts SET auth_version=auth_version-%s", (step,))
            assert conn.execute("SELECT public.storage_usage_consistent()").fetchone() == (True,)
            assert conn.execute("SELECT COUNT(*) FROM storage_quota_baseline").fetchone() == (2,)
            assert conn.execute(
                "SELECT count(*) FROM account_usage u JOIN storage_grants g USING(account_id) "
                "WHERE u.actual_bytes+u.reserved_bytes>g.account_limit_bytes"
            ).fetchone() == (1,)
        assert _snapshot(target.database_url) == before
        with psycopg.connect(target.database_url) as conn:
            conn.execute("UPDATE accounts SET auth_version=auth_version+%s", (step,))
        assert _row_security(target.database_url) == security_before
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            asyncio.run(_verify(target.database_url, first))
        asyncio.run(_verify(target.database_url, first, restored_version))
    finally:
        clusters.close()
