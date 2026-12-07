"""Protocol conformance tests for persistence backends.

Exercises :class:`~cascadeui.persistence.protocols.PersistenceBackend`
against every library-shipped implementation. One parametrized class
runs the full Protocol surface against :class:`InMemoryBackend`,
:class:`SQLiteBackend`, and :class:`PostgresBackend` (when Docker is
available), so any future backend author can drop their class into the
``backend`` fixture and see the same coverage.

Four contract items have their own classes because they are subtle
enough to warrant explicit coverage: copy-on-store (row_upsert must
defensively copy inputs), NULL-safe TTL prune (row_delete_where_lt
must not sweep rows whose column is missing/None), scan-snapshot
safety (kv_scan must not RuntimeError when the caller writes mid-iter),
and deletes matching what a read returned (row_delete must match a where
built from the values row_select returned).
"""

import asyncio
import logging
import os
import time

import pytest

from cascadeui.exceptions import PersistenceSchemaError
from cascadeui.persistence import Capability, InMemoryBackend
from cascadeui.persistence.config import ApplicationPersistence, RegistryPersistence
from cascadeui.persistence.manager import PersistenceManager
from cascadeui.persistence.migrations import physical_table
from cascadeui.persistence.schema import (
    ALL_DDL,
    CURRENT_SCHEMA_VERSIONS,
    TABLE_APPLICATION_SLOTS,
    TABLE_KV,
    TABLE_PERSISTENT_VIEWS,
    TABLE_SCHEMA_META,
    apply_table_prefix,
    validate_table_prefix,
)
from cascadeui.state.singleton import get_store

# // ========================================( Backend fixtures )======================================== // #


sqlite_available = False
try:
    import aiosqlite  # noqa: F401

    from cascadeui.persistence.backends.sqlite import SQLiteBackend

    sqlite_available = True
except ImportError:
    SQLiteBackend = None  # type: ignore[assignment]


postgres_available = False
try:
    import asyncpg  # noqa: F401

    from cascadeui.persistence.backends.postgres import PostgresBackend
    from tests._pg_helpers import PostgresContainer  # noqa: F401

    postgres_available = True
except ImportError:
    PostgresBackend = None  # type: ignore[assignment]


def _backend_ids():
    ids = ["InMemoryBackend"]
    if sqlite_available:
        ids.append("SQLiteBackend")
    if postgres_available:
        ids.append("PostgresBackend")
    return ids


@pytest.fixture(params=_backend_ids())
async def backend(request, tmp_path):
    """Protocol-parametrized backend instance, initialized and closed
    around each test. SQLiteBackend is left out of the parameters when
    aiosqlite cannot be imported, and PostgresBackend when asyncpg or
    testcontainers cannot, so neither leaves a skip line; a PostgresBackend
    case skips when Docker is not running.
    """
    if request.param == "PostgresBackend":
        # Resolve the SYNC postgres_container fixture lazily so the InMemory
        # and SQLite branches never pay the container cost, then build the
        # per-test DB inline: getfixturevalue on the async postgres_dsn
        # fixture raises "Runner.run() cannot be called from a running event
        # loop" under pytest-asyncio.
        from tests._pg_helpers import postgres_test_db

        container = request.getfixturevalue("postgres_container")
        async with postgres_test_db(container) as dsn:
            inst = PostgresBackend(dsn)
            await inst.initialize()
            try:
                yield inst
            finally:
                await inst.close()
        return

    if request.param == "InMemoryBackend":
        inst = InMemoryBackend()
    elif request.param == "SQLiteBackend":
        inst = SQLiteBackend(str(tmp_path / "proto.db"))
    else:
        pytest.skip(f"Unknown backend: {request.param}")
    await inst.initialize()
    try:
        yield inst
    finally:
        await inst.close()


# // ========================================( Protocol conformance )======================================== // #


class TestBackendProtocolConformance:
    """Every library backend passes the full Protocol surface."""

    @pytest.mark.parametrize(
        "call, message",
        [
            (
                lambda b: b.row_delete(TABLE_APPLICATION_SLOTS, {}),
                "row_delete requires a non-empty where clause",
            ),
            (
                lambda b: b.row_upsert(TABLE_APPLICATION_SLOTS, {"slot_name": "a"}, []),
                "row_upsert requires at least one key column",
            ),
            (
                lambda b: b.row_upsert_many(TABLE_APPLICATION_SLOTS, [{"slot_name": "a"}], []),
                "row_upsert_many requires at least one key column",
            ),
            (
                lambda b: b.row_upsert(TABLE_APPLICATION_SLOTS, {}, ["slot_name"]),
                "row_upsert requires at least one column",
            ),
        ],
        ids=["delete_no_where", "upsert_no_keys", "upsert_many_no_keys", "upsert_no_columns"],
    )
    async def test_an_empty_where_or_key_set_is_refused(self, backend, call, message):
        """The reference backend deleted every row, or overwrote the first, on
        input both SQL backends refuse."""
        with pytest.raises(ValueError, match=message):
            await call(backend)

    async def test_declares_capability_flag(self, backend):
        assert isinstance(backend.capabilities, Capability)
        # KV and SCHEMA_META are the baseline every shipped backend carries.
        assert Capability.KV in backend.capabilities
        assert Capability.SCHEMA_META in backend.capabilities

    async def test_kv_write_then_read_round_trips_bytes(self, backend):
        await backend.kv_write("testns", "k1", b"payload")
        value = await backend.kv_read("testns", "k1")
        assert value == b"payload"

    async def test_a_closed_backend_opens_again(self, backend):
        # A bot closed and started again in the same process reopens
        # persistence on the same backend objects.
        await backend.kv_write("testns", "before", b"1")
        await backend.close()
        await backend.initialize()
        await backend.kv_write("testns", "after", b"2")
        assert await backend.kv_read("testns", "before") == b"1"
        assert await backend.kv_read("testns", "after") == b"2"

    async def test_a_reopened_postgres_backend_keeps_its_listener(self, backend):
        if not (postgres_available and isinstance(backend, PostgresBackend)):
            pytest.skip("the invalidation listener is PostgresBackend's")
        await backend.close()
        await backend.initialize()
        await asyncio.sleep(0.05)
        # The loop reconnects a dropped listener; one that exits at once
        # leaves invalidation dead after the first drop.
        assert [task for task in backend._tasks if not task.done()]

    async def test_close_does_not_wait_forever_on_a_stuck_postgres_transaction(
        self, backend, monkeypatch
    ):
        if not (postgres_available and isinstance(backend, PostgresBackend)):
            pytest.skip("asyncpg's pool close waits for every acquired connection")
        import cascadeui.persistence.backends.postgres as postgres_module

        monkeypatch.setattr(postgres_module, "_CLOSE_WAIT_SECONDS", 0.2, raising=False)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def stuck():
            async with backend.transaction():
                entered.set()
                await release.wait()

        task = asyncio.create_task(stuck())
        await asyncio.wait_for(entered.wait(), 5)
        try:
            await asyncio.wait_for(backend.close(), 5)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    async def test_kv_read_missing_returns_none(self, backend):
        assert await backend.kv_read("testns", "absent") is None

    async def test_kv_delete_is_silent_on_missing(self, backend):
        # No raise, no return value convention.
        await backend.kv_delete("testns", "ghost")
        assert await backend.kv_read("testns", "ghost") is None

    async def test_kv_scan_filters_by_prefix(self, backend):
        await backend.kv_write("testns", "user:1", b"a")
        await backend.kv_write("testns", "user:2", b"b")
        await backend.kv_write("testns", "guild:7", b"c")
        seen = {k: v async for k, v in backend.kv_scan("testns", prefix="user:")}
        assert seen == {"user:1": b"a", "user:2": b"b"}

    async def test_kv_scan_empty_prefix_yields_all(self, backend):
        await backend.kv_write("ns2", "a", b"1")
        await backend.kv_write("ns2", "b", b"2")
        keys = [k async for k, _ in backend.kv_scan("ns2")]
        assert set(keys) == {"a", "b"}

    async def test_row_upsert_insert(self, backend):
        await backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": "pref",
                "payload": "{}",
                "schema_version": 1,
                "updated_at": 100,
                "expires_at": None,
            },
            ["slot_name"],
        )
        rows = await backend.row_select(TABLE_APPLICATION_SLOTS)
        assert len(rows) == 1
        assert rows[0]["slot_name"] == "pref"

    async def test_row_upsert_updates_on_conflict(self, backend):
        base = {
            "slot_name": "pref",
            "payload": "{}",
            "schema_version": 1,
            "updated_at": 100,
            "expires_at": None,
        }
        await backend.row_upsert(TABLE_APPLICATION_SLOTS, base, ["slot_name"])
        await backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {**base, "payload": '{"v": 2}', "updated_at": 200},
            ["slot_name"],
        )
        rows = await backend.row_select(TABLE_APPLICATION_SLOTS)
        assert len(rows) == 1
        assert rows[0]["payload"] == '{"v": 2}'
        assert rows[0]["updated_at"] == 200

    async def test_row_upsert_many_inserts_batch(self, backend):
        rows = [
            {
                "slot_name": n,
                "payload": "{}",
                "schema_version": 1,
                "updated_at": 1,
                "expires_at": None,
            }
            for n in ("a", "b", "c")
        ]
        await backend.row_upsert_many(TABLE_APPLICATION_SLOTS, rows, ["slot_name"])
        got = await backend.row_select(TABLE_APPLICATION_SLOTS)
        assert {r["slot_name"] for r in got} == {"a", "b", "c"}

    async def test_row_upsert_many_mixes_insert_and_update(self, backend):
        base = {
            "slot_name": "pref",
            "payload": "{}",
            "schema_version": 1,
            "updated_at": 1,
            "expires_at": None,
        }
        await backend.row_upsert(TABLE_APPLICATION_SLOTS, base, ["slot_name"])
        await backend.row_upsert_many(
            TABLE_APPLICATION_SLOTS,
            [
                {**base, "payload": '{"v": 2}', "updated_at": 2},  # conflict -> update
                {**base, "slot_name": "new"},  # insert
            ],
            ["slot_name"],
        )
        got = {r["slot_name"]: r for r in await backend.row_select(TABLE_APPLICATION_SLOTS)}
        assert got["pref"]["payload"] == '{"v": 2}'
        assert got["pref"]["updated_at"] == 2
        assert "new" in got

    async def test_row_upsert_many_empty_is_noop(self, backend):
        await backend.row_upsert_many(TABLE_APPLICATION_SLOTS, [], ["slot_name"])
        assert await backend.row_select(TABLE_APPLICATION_SLOTS) == []

    async def test_row_upsert_many_copy_on_store(self, backend):
        # Mutating the caller's dict after the batch must not change the row.
        row = {
            "slot_name": "z",
            "payload": "{}",
            "schema_version": 1,
            "updated_at": 1,
            "expires_at": None,
        }
        await backend.row_upsert_many(TABLE_APPLICATION_SLOTS, [row], ["slot_name"])
        row["payload"] = "MUTATED"
        got = await backend.row_select(TABLE_APPLICATION_SLOTS)
        assert got[0]["payload"] == "{}"

    async def test_row_select_where_filters(self, backend):
        for name, payload in [("a", "{}"), ("b", "{}"), ("c", "{}")]:
            await backend.row_upsert(
                TABLE_APPLICATION_SLOTS,
                {
                    "slot_name": name,
                    "payload": payload,
                    "schema_version": 1,
                    "updated_at": 1,
                    "expires_at": None,
                },
                ["slot_name"],
            )
        rows = await backend.row_select(TABLE_APPLICATION_SLOTS, {"slot_name": "b"})
        assert len(rows) == 1
        assert rows[0]["slot_name"] == "b"

    async def test_row_select_empty_returns_all(self, backend):
        for name in ("x", "y"):
            await backend.row_upsert(
                TABLE_APPLICATION_SLOTS,
                {
                    "slot_name": name,
                    "payload": "{}",
                    "schema_version": 1,
                    "updated_at": 1,
                    "expires_at": None,
                },
                ["slot_name"],
            )
        rows = await backend.row_select(TABLE_APPLICATION_SLOTS)
        assert {r["slot_name"] for r in rows} == {"x", "y"}

    async def test_row_delete_returns_count(self, backend):
        for name in ("a", "b", "c"):
            await backend.row_upsert(
                TABLE_APPLICATION_SLOTS,
                {
                    "slot_name": name,
                    "payload": "{}",
                    "schema_version": 1,
                    "updated_at": 1,
                    "expires_at": None,
                },
                ["slot_name"],
            )
        deleted = await backend.row_delete(TABLE_APPLICATION_SLOTS, {"slot_name": "b"})
        assert deleted == 1
        rows = await backend.row_select(TABLE_APPLICATION_SLOTS)
        assert {r["slot_name"] for r in rows} == {"a", "c"}

    async def test_row_delete_nonexistent_returns_zero(self, backend):
        deleted = await backend.row_delete(TABLE_APPLICATION_SLOTS, {"slot_name": "never"})
        assert deleted == 0

    async def test_row_delete_where_lt_ttl_prune(self, backend):
        # Three rows with different expires_at. Prune cutoff at 150
        # should delete only the row expiring at 100.
        for name, exp in (("old", 100), ("mid", 200), ("new", 300)):
            await backend.row_upsert(
                TABLE_APPLICATION_SLOTS,
                {
                    "slot_name": name,
                    "payload": "{}",
                    "schema_version": 1,
                    "updated_at": 1,
                    "expires_at": exp,
                },
                ["slot_name"],
            )
        deleted = await backend.row_delete_where_lt(TABLE_APPLICATION_SLOTS, "expires_at", 150)
        assert deleted == 1
        rows = await backend.row_select(TABLE_APPLICATION_SLOTS)
        assert {r["slot_name"] for r in rows} == {"mid", "new"}

    async def test_schema_version_fresh_returns_zero(self, backend):
        # Unknown table name: 0 is the Protocol contract for "never set".
        assert await backend.get_schema_version("never_touched") == 0

    async def test_schema_version_round_trip(self, backend):
        await backend.set_schema_version("some_table", 3)
        assert await backend.get_schema_version("some_table") == 3


# // ========================================( Contract items )======================================== // #


class TestBackendCopyOnStore:
    """row_upsert must not retain references to caller-owned dicts.

    A backend that stores the reference would leak later mutations
    into its storage, producing ghost writes on the next select. The four
    contract classes run against every shipped backend.
    """

    async def test_input_mutation_does_not_affect_storage(self, backend):
        row = {
            "slot_name": "pref",
            "payload": '{"v": 1}',
            "schema_version": 1,
            "updated_at": 1,
            "expires_at": None,
        }
        await backend.row_upsert(TABLE_APPLICATION_SLOTS, row, ["slot_name"])
        row["payload"] = '{"v": 999}'  # caller mutation after store
        rows = await backend.row_select(TABLE_APPLICATION_SLOTS)
        assert rows[0]["payload"] == '{"v": 1}'

    async def test_returned_rows_are_independent(self, backend):
        await backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": "pref",
                "payload": "{}",
                "schema_version": 1,
                "updated_at": 1,
                "expires_at": None,
            },
            ["slot_name"],
        )
        first = await backend.row_select(TABLE_APPLICATION_SLOTS)
        first[0]["payload"] = "mutated"
        second = await backend.row_select(TABLE_APPLICATION_SLOTS)
        assert second[0]["payload"] == "{}"


class TestBackendNullSafeTTLPrune:
    """row_delete_where_lt must not sweep NULL/missing rows.

    SQL treats ``NULL < value`` as NULL (never true), so a TTL prune
    naturally preserves rows without an expiration. The in-memory
    backend mirrors that explicitly so the contract holds across
    implementations.
    """

    async def test_null_expires_at_survives_prune(self, backend):
        await backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": "forever",
                "payload": "{}",
                "schema_version": 1,
                "updated_at": 1,
                "expires_at": None,
            },
            ["slot_name"],
        )
        await backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": "expiring",
                "payload": "{}",
                "schema_version": 1,
                "updated_at": 1,
                "expires_at": 100,
            },
            ["slot_name"],
        )
        deleted = await backend.row_delete_where_lt(TABLE_APPLICATION_SLOTS, "expires_at", 10_000)
        assert deleted == 1
        rows = await backend.row_select(TABLE_APPLICATION_SLOTS)
        assert rows[0]["slot_name"] == "forever"


class TestPruneApplicationCutoffOnEveryBackend:
    """The cutoff ``prune_application(older_than_days=)`` passes is one every
    backend can compare: an integer epoch second inside 64 bits, whatever
    number of days the caller gave."""

    async def _seed(self, backend, *expired_days_ago):
        now = int(time.time())
        for days in expired_days_ago:
            await backend.row_upsert(
                TABLE_APPLICATION_SLOTS,
                {
                    "slot_name": f"{days}d",
                    "payload": "{}",
                    "schema_version": 1,
                    "updated_at": 1,
                    "expires_at": now - days * 86400,
                },
                ["slot_name"],
            )

    def _mgr(self, backend):
        return PersistenceManager(
            store=get_store(), application=ApplicationPersistence(backend=backend)
        )

    async def test_a_fraction_of_a_day_is_a_cutoff(self, backend):
        await self._seed(backend, 2, 1)
        cutoffs = []
        get_store().on(
            "APPLICATION_SLOTS_PRUNED",
            lambda action, state: cutoffs.append(action["payload"]["cutoff"]),
        )
        assert await self._mgr(backend).prune_application(older_than_days=1.5) == 1
        rows = await backend.row_select(TABLE_APPLICATION_SLOTS)
        assert [r["slot_name"] for r in rows] == ["1d"]
        assert [type(c) for c in cutoffs] == [int]

    async def test_a_cutoff_before_1970_deletes_nothing(self, backend):
        await self._seed(backend, 2)
        assert await self._mgr(backend).prune_application(older_than_days=10**20) == 0
        rows = await backend.row_select(TABLE_APPLICATION_SLOTS)
        assert [r["slot_name"] for r in rows] == ["2d"]


class TestBackendScanSnapshotSafety:
    """kv_scan must not raise RuntimeError when callers write mid-iter.

    Snapshotting the keys up-front lets a caller rewrite the namespace
    while it scans. On SQLite a scan that held the connection's lock
    while yielding would leave the write inside the loop waiting on it.
    """

    async def test_concurrent_write_during_scan(self, backend):
        for i in range(5):
            await backend.kv_write("ns", f"k{i}", b"v")

        seen = []
        async for key, _ in backend.kv_scan("ns"):
            seen.append(key)
            # Mid-iteration write must not RuntimeError.
            await backend.kv_write("ns", f"new-{key}", b"x")

        assert len(seen) == 5


class TestBackendDeleteMatchesWhatItRead:
    """row_delete must match a where built from the values row_select returned.

    A registry prune deletes a row only while it still names the message it
    checked, by passing back the snowflake ids it read. A backend that
    converts a column one way on read and another way in a where clause
    matches nothing, and the prune never removes the row. Runs against every
    shipped backend, since that conversion is where they differ.
    """

    async def test_row_delete_matches_every_column_by_the_values_read_back(self, backend):
        await backend.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "panel",
                "view_class": "MyPanel",
                "custom_id": None,
                "message_id": 1234567890123456789,
                "channel_id": 987654321098765432,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": "{}",
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1,
                "updated_at": 1,
                "first_unreachable_at": None,
            },
            ["persistence_key"],
        )
        read = (await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "panel"}))[0]
        where = {
            "persistence_key": "panel",
            "message_id": read["message_id"],
            "channel_id": read["channel_id"],
        }

        assert (
            await backend.row_delete(
                TABLE_PERSISTENT_VIEWS, {**where, "message_id": read["message_id"] + 1}
            )
            == 0
        )
        assert await backend.row_delete(TABLE_PERSISTENT_VIEWS, where) == 1
        assert await backend.row_select(TABLE_PERSISTENT_VIEWS) == []

    async def test_a_none_in_the_where_clause_matches_no_row(self, backend):
        """SQL's ``col = NULL`` is never true, while InMemoryBackend, the
        reference a backend author reads, matched a stored None with it."""
        await backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": "slot",
                "payload": "{}",
                "schema_version": 1,
                "updated_at": 1,
                "expires_at": None,
            },
            ["slot_name"],
        )
        read = (await backend.row_select(TABLE_APPLICATION_SLOTS, {"slot_name": "slot"}))[0]
        where = {"slot_name": "slot", "expires_at": read["expires_at"]}

        assert await backend.row_select(TABLE_APPLICATION_SLOTS, where) == []
        assert await backend.row_delete(TABLE_APPLICATION_SLOTS, where) == 0
        assert len(await backend.row_select(TABLE_APPLICATION_SLOTS)) == 1


# // ========================================( SQLiteBackend persistence )======================================== // #


@pytest.mark.skipif(not sqlite_available, reason="aiosqlite not installed")
class TestSQLiteBackendPersistence:
    """SQLiteBackend persists across instances for the same file."""

    async def test_two_closes_at_once_both_return(self, tmp_path):
        # A second aiosqlite close() queues a stop its stopped worker thread
        # never answers, which hung a bot closed twice at once.
        backend = SQLiteBackend(str(tmp_path / "twice.db"))
        await backend.initialize()
        await asyncio.wait_for(asyncio.gather(backend.close(), backend.close()), 5)

    async def test_two_closes_cut_off_by_one_transaction_both_return(self, tmp_path, monkeypatch):
        # Both closes stop waiting for the lock the stuck transaction holds. The
        # second closed the connection again while the first was still closing
        # it, and neither returned.
        import cascadeui.persistence.backends.sqlite as sqlite_module

        monkeypatch.setattr(sqlite_module, "_CLOSE_WAIT_SECONDS", 0.05)
        backend = SQLiteBackend(str(tmp_path / "twice_cut.db"))
        await backend.initialize()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def stuck():
            async with backend.transaction():
                entered.set()
                await release.wait()

        task = asyncio.create_task(stuck())
        await asyncio.wait_for(entered.wait(), 5)
        try:
            await asyncio.wait_for(asyncio.gather(backend.close(), backend.close()), 5)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    async def test_close_waits_for_a_transaction_in_flight(self, tmp_path):
        path = str(tmp_path / "inflight.db")
        backend = SQLiteBackend(path)
        await backend.initialize()
        await backend.execute("CREATE TABLE t (x INTEGER)")
        entered = asyncio.Event()

        async def writer():
            async with backend.transaction():
                entered.set()
                await asyncio.sleep(0.1)
                await backend.execute("INSERT INTO t VALUES (?)", 1)

        task = asyncio.create_task(writer())
        await asyncio.wait_for(entered.wait(), 5)
        await backend.close()
        await task

        reader = SQLiteBackend(path)
        await reader.initialize()
        try:
            assert await reader.fetch("SELECT x FROM t") == [{"x": 1}]
        finally:
            await reader.close()

    async def test_a_transaction_close_cut_off_leaves_the_reopened_backend_alone(
        self, tmp_path, monkeypatch
    ):
        import cascadeui.persistence.backends.sqlite as sqlite_module

        monkeypatch.setattr(sqlite_module, "_CLOSE_WAIT_SECONDS", 0.05, raising=False)
        backend = SQLiteBackend(str(tmp_path / "stuck.db"))
        await backend.initialize()
        await backend.execute("CREATE TABLE t (x INTEGER)")
        entered = asyncio.Event()
        release = asyncio.Event()

        async def stuck():
            async with backend.transaction():
                entered.set()
                await release.wait()

        task = asyncio.create_task(stuck())
        await asyncio.wait_for(entered.wait(), 5)
        await backend.close()
        await backend.initialize()
        try:
            # Neither the old transaction's write lock nor its depth carries over.
            await asyncio.wait_for(backend.execute("INSERT INTO t VALUES (?)", 2), 1)
            release.set()
            with pytest.raises(RuntimeError, match="closed while this transaction was open"):
                await task
            async with backend.transaction():
                await backend.execute("INSERT INTO t VALUES (?)", 3)
            assert await backend.fetch("SELECT x FROM t ORDER BY x") == [{"x": 2}, {"x": 3}]
        finally:
            release.set()
            await backend.close()

    async def test_a_call_after_a_cut_off_close_fails_at_once(self, tmp_path, monkeypatch):
        # The transaction the close cut off still holds the old write lock; a
        # call queued on that lock waited for the transaction to end instead of
        # reporting the closed backend.
        import cascadeui.persistence.backends.sqlite as sqlite_module

        monkeypatch.setattr(sqlite_module, "_CLOSE_WAIT_SECONDS", 0.05)
        backend = SQLiteBackend(str(tmp_path / "after_cut.db"))
        await backend.initialize()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def stuck():
            async with backend.transaction():
                entered.set()
                await release.wait()

        task = asyncio.create_task(stuck())
        await asyncio.wait_for(entered.wait(), 5)
        try:
            await backend.close()
            with pytest.raises(RuntimeError, match="after close"):
                await asyncio.wait_for(backend.kv_read("ns", "k"), 1)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    async def test_a_statement_still_running_at_the_close_is_interrupted(
        self, tmp_path, monkeypatch
    ):
        """The close waited for a statement running on the worker thread, so one
        long query held the close, and a bot's shutdown, for as long as it ran."""
        import sqlite3

        import cascadeui.persistence.backends.sqlite as sqlite_module

        monkeypatch.setattr(sqlite_module, "_CLOSE_WAIT_SECONDS", 0.05)
        backend = SQLiteBackend(str(tmp_path / "running.db"))
        await backend.initialize()
        conn = backend._db()
        loop = asyncio.get_running_loop()
        running = asyncio.Event()

        def progress():
            loop.call_soon_threadsafe(running.set)
            return 0  # anything truthy aborts the statement

        await conn.set_progress_handler(progress, 1000)
        endless = (
            "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT count(*) FROM c"
        )
        query = asyncio.create_task(backend.fetch(endless))
        close = None
        try:
            await asyncio.wait_for(running.wait(), 5)
            close = asyncio.create_task(backend.close())
            done, _ = await asyncio.wait({close}, timeout=30)
            assert close in done
            with pytest.raises(sqlite3.OperationalError, match="interrupted"):
                await query
        finally:
            if close is None or not close.done():
                await conn.interrupt()
                await asyncio.wait({query}, timeout=5)
                if close is not None:
                    await close
                else:
                    await backend.close()

    @pytest.mark.parametrize("window", ["closing", "closed"])
    @pytest.mark.parametrize("call", ["_reading", "_writing"])
    async def test_a_call_cut_off_by_the_close_raises_its_own_error(
        self, tmp_path, monkeypatch, call, window
    ):
        """A read's cleanup asked the connection the close had shut whether a transaction
        was open, and the error that raised replaced the read's own: sqlite3's while the
        close was still finishing, aiosqlite's once it had. A write's cleanup must keep
        its own error the same way."""
        import sqlite3

        import cascadeui.persistence.backends.sqlite as sqlite_module

        monkeypatch.setattr(sqlite_module, "_CLOSE_WAIT_SECONDS", 0.05)
        backend = SQLiteBackend(str(tmp_path / "cut_off.db"))
        await backend.initialize()
        conn = backend._db()
        try:
            with pytest.raises(sqlite3.OperationalError, match="interrupted"):
                async with getattr(backend, call)():
                    if window == "closing":
                        # close() claims the connection before its first await, and the
                        # worker shuts sqlite3 while aiosqlite still holds the handle.
                        backend._conn = None
                        await conn._execute(conn._conn.close)
                    else:
                        # The call holds the lock, so the close waits it out, interrupts,
                        # and finishes before the call's error reaches its cleanup.
                        await backend.close()
                    raise sqlite3.OperationalError("interrupted")
        finally:
            if window == "closing":
                await conn.close()

    async def test_a_task_spawned_inside_a_transaction_writes_on_its_own_after_it(self, tmp_path):
        # The child copies the parent's context, transaction marker included.
        # Once that transaction has ended, the child's write must not join the
        # next one another task opens and roll back with it.
        backend = SQLiteBackend(str(tmp_path / "child.db"))
        await backend.initialize()
        await backend.execute("CREATE TABLE t (x INTEGER)")
        other_open = asyncio.Event()

        async def child():
            await other_open.wait()
            await backend.execute("INSERT INTO t VALUES (?)", 1)

        async with backend.transaction():
            spawned = asyncio.create_task(child())

        async def failing():
            with pytest.raises(RuntimeError):
                async with backend.transaction():
                    await backend.execute("INSERT INTO t VALUES (?)", 2)
                    other_open.set()
                    await asyncio.sleep(0.05)
                    raise RuntimeError("rolled back")

        try:
            await asyncio.wait_for(asyncio.gather(failing(), spawned), 5)
            assert await backend.fetch("SELECT x FROM t") == [{"x": 1}]
        finally:
            await backend.close()

    async def test_a_namespace_call_inside_its_own_transaction_is_refused(self, tmp_path):
        # SQLite has one connection: kv_write would wait forever on the write
        # lock the task's own transaction holds.
        backend = SQLiteBackend(str(tmp_path / "ns.db"))
        await backend.initialize()
        try:
            async with backend.transaction():
                with pytest.raises(RuntimeError, match=r"kv_write\(\) cannot run inside"):
                    await asyncio.wait_for(backend.kv_write("ns", "k", b"v"), 1)
            await backend.kv_write("ns", "k", b"v")
            assert await backend.kv_read("ns", "k") == b"v"
        finally:
            await backend.close()

    @pytest.mark.parametrize(
        "read",
        ["kv_read", "kv_scan", "row_select", "get_schema_version", "fetch", "fetch_one"],
    )
    async def test_a_read_waits_out_another_tasks_transaction(self, tmp_path, read):
        # SQLite has one connection: a read beside another task's open
        # transaction would see rows its rollback then discards. Inside the
        # task's own transaction the same read sees them.
        backend = SQLiteBackend(str(tmp_path / "reads.db"))
        await backend.initialize()
        kv = physical_table(backend, TABLE_KV)
        meta = physical_table(backend, TABLE_SCHEMA_META)
        empty = {
            "kv_read": None,
            "kv_scan": [],
            "row_select": [],
            "get_schema_version": 0,
            "fetch": [],
            "fetch_one": None,
        }[read]

        async def do_read():
            if read == "kv_read":
                return await backend.kv_read("ns", "k")
            if read == "kv_scan":
                return [pair async for pair in backend.kv_scan("ns")]
            if read == "row_select":
                return await backend.row_select(TABLE_KV)
            if read == "get_schema_version":
                return await backend.get_schema_version("t")
            if read == "fetch":
                return await backend.fetch(f"SELECT key FROM {kv}")
            return await backend.fetch_one(f"SELECT key FROM {kv}")

        own = []
        wrote = asyncio.Event()
        release = asyncio.Event()

        async def failing():
            with pytest.raises(RuntimeError, match="the command fails"):
                async with backend.transaction():
                    await backend.execute(
                        f"INSERT INTO {kv} (namespace, key, value) VALUES ('ns', 'k', x'00')"
                    )
                    await backend.execute(
                        f"INSERT INTO {meta} (table_name, schema_version, applied_at) "
                        "VALUES ('t', 5, 0)"
                    )
                    own.append(await asyncio.wait_for(do_read(), 1))
                    wrote.set()
                    await release.wait()
                    raise RuntimeError("the command fails")

        try:
            command = asyncio.create_task(failing())
            await asyncio.wait_for(wrote.wait(), 2)
            assert own[0] != empty
            reading = asyncio.create_task(do_read())
            await asyncio.sleep(0.05)
            assert not reading.done()
            release.set()
            await command
            assert await asyncio.wait_for(reading, 2) == empty
        finally:
            release.set()
            await backend.close()

    async def test_a_write_inside_a_cut_off_transaction_is_refused_after_reopen(
        self, tmp_path, monkeypatch
    ):
        # Written on the reopened connection, it would commit on its own,
        # outside the transaction that failed.
        import cascadeui.persistence.backends.sqlite as sqlite_module

        monkeypatch.setattr(sqlite_module, "_CLOSE_WAIT_SECONDS", 0.05)
        backend = SQLiteBackend(str(tmp_path / "orphan.db"))
        await backend.initialize()
        await backend.execute("CREATE TABLE t (x INTEGER)")
        entered = asyncio.Event()
        release = asyncio.Event()

        async def stuck():
            async with backend.transaction():
                entered.set()
                await release.wait()
                await backend.execute("INSERT INTO t VALUES (?)", 1)

        task = asyncio.create_task(stuck())
        await asyncio.wait_for(entered.wait(), 5)
        await backend.close()
        await backend.initialize()
        try:
            release.set()
            with pytest.raises(RuntimeError, match="closed while this transaction was open"):
                await task
            assert await backend.fetch("SELECT x FROM t") == []
        finally:
            await backend.close()

    async def test_a_transaction_queued_across_a_cut_off_close_takes_the_new_lock(
        self, tmp_path, monkeypatch
    ):
        # Queued behind the transaction the close cut off, it wakes holding the
        # old lock; beginning on the reopened connection with it would run
        # beside a transaction that holds the new one.
        import cascadeui.persistence.backends.sqlite as sqlite_module

        monkeypatch.setattr(sqlite_module, "_CLOSE_WAIT_SECONDS", 0.05)
        backend = SQLiteBackend(str(tmp_path / "queued.db"))
        await backend.initialize()
        await backend.execute("CREATE TABLE t (x INTEGER)")
        stuck_in = asyncio.Event()
        stuck_out = asyncio.Event()
        current_in = asyncio.Event()
        current_out = asyncio.Event()

        async def stuck():
            async with backend.transaction():
                stuck_in.set()
                await stuck_out.wait()

        async def queued():
            async with backend.transaction():
                await backend.execute("INSERT INTO t VALUES (?)", 1)

        async def current():
            async with backend.transaction():
                current_in.set()
                await current_out.wait()
                await backend.execute("INSERT INTO t VALUES (?)", 2)

        first = asyncio.create_task(stuck())
        await asyncio.wait_for(stuck_in.wait(), 5)
        waiting = asyncio.create_task(queued())
        await asyncio.sleep(0.01)
        await backend.close()
        await backend.initialize()
        try:
            holder = asyncio.create_task(current())
            await asyncio.wait_for(current_in.wait(), 2)
            stuck_out.set()
            await asyncio.gather(first, return_exceptions=True)
            await asyncio.sleep(0.05)
            current_out.set()
            await asyncio.wait_for(asyncio.gather(holder, waiting), 2)
            assert await backend.fetch("SELECT x FROM t ORDER BY x") == [{"x": 1}, {"x": 2}]
        finally:
            stuck_out.set()
            current_out.set()
            await backend.close()

    async def test_data_survives_reopen(self, tmp_path):
        path = str(tmp_path / "survive.db")
        a = SQLiteBackend(path)
        await a.initialize()
        await a.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": "prefs",
                "payload": '{"k":1}',
                "schema_version": 1,
                "updated_at": 1,
                "expires_at": None,
            },
            ["slot_name"],
        )
        await a.close()

        b = SQLiteBackend(path)
        await b.initialize()
        rows = await b.row_select(TABLE_APPLICATION_SLOTS)
        await b.close()
        assert len(rows) == 1
        assert rows[0]["payload"] == '{"k":1}'


@pytest.mark.skipif(not sqlite_available, reason="aiosqlite not installed")
class TestTablePrefix:
    """``table_prefix`` moves every object the backend owns.

    The default names all carry the ``cascadeui_`` prefix; the kwarg keeps
    two CascadeUI deployments sharing one database apart, and covers a
    consumer schema that collides with a library name outright --
    ``CREATE TABLE IF NOT EXISTS`` adopts a same-named table without a word.
    """

    async def _object_names(self, path):
        import sqlite3

        conn = sqlite3.connect(path)
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type IN ('table', 'index') AND name NOT LIKE 'sqlite_%'"
            )
            return sorted(r[0] for r in rows)
        finally:
            conn.close()

    async def test_a_prefix_starting_with_idx_names_tables_once(self, tmp_path):
        """The index pass ran after the table pass and prefixed again every
        table name such a prefix had produced: the tables were created as
        ``idx_idx_cascadeui_*`` and every call addressed ``idx_cascadeui_*``."""
        path = str(tmp_path / "idx.db")
        backend = SQLiteBackend(path, table_prefix="idx_")
        await backend.initialize()
        try:
            await backend.kv_write("ns", "k", b"v")
            assert await backend.kv_read("ns", "k") == b"v"
            assert await backend.row_select(TABLE_PERSISTENT_VIEWS) == []
        finally:
            await backend.close()

        names = await self._object_names(path)
        assert "idx_cascadeui_kv" in names
        assert "idx_idx_cascadeui_kv" not in names
        assert "idx_idx_cascadeui_persistent_views_message" in names

    async def test_default_names_are_unchanged(self, tmp_path):
        """Default parity: a consumer who sets nothing sees what shipped."""
        path = str(tmp_path / "default.db")
        backend = SQLiteBackend(path)
        await backend.initialize()
        await backend.close()

        names = await self._object_names(path)
        assert TABLE_PERSISTENT_VIEWS in names
        assert TABLE_APPLICATION_SLOTS in names
        assert not [n for n in names if n.startswith("pfx_")]

    async def test_prefix_moves_tables_and_indexes(self, tmp_path):
        """Indexes carry their table's name, so a prefix that misses them
        leaves two prefixed databases colliding on the index."""
        path = str(tmp_path / "prefixed.db")
        backend = SQLiteBackend(path, table_prefix="pfx_")
        await backend.initialize()
        await backend.close()

        names = await self._object_names(path)
        assert names, "no objects created"
        assert all(n.startswith("pfx_") for n in names), names
        assert f"pfx_{TABLE_PERSISTENT_VIEWS}" in names

    async def test_rows_round_trip_under_a_prefix(self, tmp_path):
        path = str(tmp_path / "rows.db")
        backend = SQLiteBackend(path, table_prefix="pfx_")
        await backend.initialize()
        await backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": "prefs",
                "payload": '{"k":1}',
                "schema_version": 1,
                "updated_at": 1,
                "expires_at": None,
            },
            ["slot_name"],
        )
        rows = await backend.row_select(TABLE_APPLICATION_SLOTS)
        await backend.kv_write("ns", "k", b"v")
        value = await backend.kv_read("ns", "k")
        await backend.close()

        assert len(rows) == 1 and rows[0]["payload"] == '{"k":1}'
        assert value == b"v"

    async def test_a_migrator_runs_against_the_prefixed_table(self, tmp_path):
        """Migrators issue raw SQL, which does no prefixing of its own.

        Reading the logical name there targets the unprefixed table: absent
        on a prefixed database, or a consumer's own table of that name --
        the one the prefix was set to stay away from. Latent while one
        migrator exists and every schema bump makes it certain.
        """
        import sqlite3

        from cascadeui.persistence.migrations import get_schema_migrator

        path = str(tmp_path / "migrate.db")
        conn = sqlite3.connect(path)
        conn.execute(f"CREATE TABLE {TABLE_PERSISTENT_VIEWS} (id INTEGER PRIMARY KEY, note TEXT)")
        conn.commit()
        conn.close()

        backend = SQLiteBackend(path, table_prefix="pfx_")
        await backend.initialize()
        await get_schema_migrator(TABLE_PERSISTENT_VIEWS, 1)(backend)
        await backend.close()

        conn = sqlite3.connect(path)
        try:
            consumer = [r[1] for r in conn.execute(f"PRAGMA table_info({TABLE_PERSISTENT_VIEWS})")]
            library = [
                r[1] for r in conn.execute(f"PRAGMA table_info(pfx_{TABLE_PERSISTENT_VIEWS})")
            ]
        finally:
            conn.close()

        assert "first_unreachable_at" not in consumer, "the migrator altered the consumer's table"
        assert "first_unreachable_at" in library

    async def test_a_consumer_table_of_the_same_name_stays_separate(self, tmp_path):
        """The case the kwarg exists for, driven end to end."""
        import sqlite3

        path = str(tmp_path / "shared.db")
        conn = sqlite3.connect(path)
        conn.execute(f"CREATE TABLE {TABLE_PERSISTENT_VIEWS} (id INTEGER PRIMARY KEY, note TEXT)")
        conn.execute(f"INSERT INTO {TABLE_PERSISTENT_VIEWS} (note) VALUES ('consumer row')")
        conn.commit()
        conn.close()

        backend = SQLiteBackend(path, table_prefix="pfx_")
        await backend.initialize()
        await backend.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "panel",
                "view_class": "m.C",
                "message_id": 1,
                "channel_id": 2,
                "init_kwargs": "{}",
                "created_at": 0,
                "updated_at": 0,
            },
            ["persistence_key"],
        )
        rows = await backend.row_select(TABLE_PERSISTENT_VIEWS)
        await backend.close()

        assert len(rows) == 1 and rows[0]["persistence_key"] == "panel"

        conn = sqlite3.connect(path)
        try:
            kept = conn.execute(f"SELECT note FROM {TABLE_PERSISTENT_VIEWS}").fetchall()
        finally:
            conn.close()
        assert kept == [("consumer row",)], "the consumer's own table was touched"


class TestTablePrefixValidation:
    """``validate_table_prefix`` rejects a prefix that resolves differently
    across the DDL's unquoted substitution and a backend's quoted identifier
    path, so a deployment cannot silently split its data across two casings
    of the same table name."""

    def test_empty_prefix_is_the_default_and_is_accepted(self):
        validate_table_prefix("", "SQLiteBackend")

    def test_lowercase_prefix_is_accepted(self):
        validate_table_prefix("staging_", "SQLiteBackend")

    def test_digits_and_underscores_are_accepted(self):
        validate_table_prefix("_bot_2", "SQLiteBackend")

    def test_uppercase_prefix_is_rejected(self):
        with pytest.raises(ValueError, match="not a usable identifier prefix"):
            validate_table_prefix("Bot_", "SQLiteBackend")

    def test_leading_digit_is_rejected(self):
        with pytest.raises(ValueError, match="not a usable identifier prefix"):
            validate_table_prefix("2bot_", "SQLiteBackend")

    def test_hyphen_is_rejected(self):
        with pytest.raises(ValueError, match="not a usable identifier prefix"):
            validate_table_prefix("bot-", "SQLiteBackend")

    def test_quote_is_rejected(self):
        with pytest.raises(ValueError, match="not a usable identifier prefix"):
            validate_table_prefix('bot"_', "SQLiteBackend")

    def test_non_str_raises_typeerror(self):
        with pytest.raises(TypeError, match="table_prefix must be a str"):
            validate_table_prefix(5, "SQLiteBackend")

    def test_owner_name_reaches_the_message(self):
        """The refusal names the constructing backend, not a generic label."""
        with pytest.raises(ValueError, match="PostgresBackend table_prefix"):
            validate_table_prefix("Bad!", "PostgresBackend")

    @pytest.mark.skipif(not sqlite_available, reason="aiosqlite not installed")
    def test_sqlite_backend_construction_rejects_a_bad_prefix(self):
        with pytest.raises(ValueError, match="not a usable identifier prefix"):
            SQLiteBackend("unused.db", table_prefix="Bad-Prefix")

    @pytest.mark.skipif(not postgres_available, reason="asyncpg not installed")
    def test_postgres_backend_construction_rejects_a_bad_prefix(self):
        """Construction only -- no connection is opened before the raise."""
        with pytest.raises(ValueError, match="not a usable identifier prefix"):
            PostgresBackend("postgresql://localhost/db", table_prefix="Bad-Prefix")


# // ========================================( Legacy table rename )======================================== // #


def _sql_backend_ids():
    ids = []
    if sqlite_available:
        ids.append("SQLiteBackend")
    if postgres_available:
        ids.append("PostgresBackend")
    return ids


@pytest.fixture(params=_sql_backend_ids())
async def sql_backend(request, tmp_path):
    """SQL-capable backend, initialized and closed around each test.

    The reconciliation under test runs only on backends declaring
    ``Capability.RAW_SQL``, so ``InMemoryBackend`` is not a param here;
    its skip branch has its own test.
    """
    if request.param == "PostgresBackend":
        from tests._pg_helpers import postgres_test_db

        container = request.getfixturevalue("postgres_container")
        async with postgres_test_db(container) as dsn:
            inst = PostgresBackend(dsn)
            await inst.initialize()
            try:
                yield inst
            finally:
                await inst.close()
        return

    inst = SQLiteBackend(str(tmp_path / "legacy.db"))
    await inst.initialize()
    try:
        yield inst
    finally:
        await inst.close()


async def _table_names(backend):
    if backend.placeholder_style == "qmark":
        rows = await backend.fetch(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    else:
        rows = await backend.fetch(
            "SELECT table_name AS name FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'"
        )
    return {r["name"] for r in rows}


async def _index_names(backend):
    if backend.placeholder_style == "qmark":
        rows = await backend.fetch(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
        )
    else:
        rows = await backend.fetch(
            "SELECT indexname AS name FROM pg_indexes WHERE schemaname = current_schema()"
        )
    return {r["name"] for r in rows}


async def _pg_pkey(backend, table):
    """Primary-key (constraint name, backing index name) for ``table`` on
    PostgreSQL, or ``(None, None)`` when the table has no primary key.
    Resolves the backend's ``table_prefix``, so callers pass logical names.
    """
    row = await backend.fetch_one(
        "SELECT c.conname AS conname, cls.relname AS index_name "
        "FROM pg_constraint c "
        "JOIN pg_class t ON t.oid = c.conrelid "
        "JOIN pg_namespace n ON n.oid = t.relnamespace "
        "JOIN pg_class cls ON cls.oid = c.conindid "
        "WHERE c.contype = 'p' AND t.relname = $1 AND n.nspname = current_schema()",
        physical_table(backend, table),
    )
    if row is None:
        return (None, None)
    return (row["conname"], row["index_name"])


async def _rewind_to_legacy(backend):
    """Rewind a freshly initialized database to the pre-rename shape.

    Drops the current tables, recreates the two renamed ones under their
    old names (current column set, old index names), seeds one row each,
    records their versions under the old names, then re-runs the DDL a
    boot against this database would run before ``apply_migrations`` --
    which recreates the current names as the empty shells the
    reconciliation has to see past.
    """
    old_reg = physical_table(backend, "persistent_views")
    old_slots = physical_table(backend, "application_slots")
    await backend.execute(f"DROP TABLE {physical_table(backend, TABLE_PERSISTENT_VIEWS)}")
    await backend.execute(f"DROP TABLE {physical_table(backend, TABLE_APPLICATION_SLOTS)}")

    await backend.execute(f"""
        CREATE TABLE {old_reg} (
            persistence_key TEXT PRIMARY KEY,
            view_class TEXT NOT NULL,
            custom_id TEXT,
            message_id BIGINT NOT NULL,
            channel_id BIGINT NOT NULL,
            guild_id BIGINT,
            user_id BIGINT,
            session_id TEXT,
            init_kwargs TEXT NOT NULL,
            kwargs_schema_version BIGINT NOT NULL DEFAULT 1,
            schema_version BIGINT NOT NULL DEFAULT 1,
            created_at BIGINT NOT NULL,
            updated_at BIGINT NOT NULL,
            first_unreachable_at BIGINT
        )
        """)
    await backend.execute(
        f"CREATE INDEX {physical_table(backend, 'idx_persistent_views_message')} "
        f"ON {old_reg}(channel_id, message_id)"
    )
    await backend.execute(f"""
        CREATE TABLE {old_slots} (
            slot_name TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            schema_version BIGINT NOT NULL DEFAULT 1,
            updated_at BIGINT NOT NULL,
            expires_at BIGINT
        )
        """)
    await backend.execute(
        f"CREATE INDEX {physical_table(backend, 'idx_application_slots_expires')} "
        f"ON {old_slots}(expires_at)"
    )
    await backend.execute(
        f"INSERT INTO {old_reg} (persistence_key, view_class, message_id, channel_id, "
        f"init_kwargs, created_at, updated_at) VALUES ('legacy-panel', 'm.Cls', 1, 2, '{{}}', 0, 0)"
    )
    await backend.execute(
        f"INSERT INTO {old_slots} (slot_name, payload, updated_at) VALUES ('prefs', '{{}}', 0)"
    )
    await backend.set_schema_version("persistent_views", 2)
    await backend.set_schema_version("application_slots", 1)

    if backend.placeholder_style == "qmark":
        boot_ddl = ALL_DDL
    else:
        from cascadeui.persistence.schema_postgres import ALL_DDL_PG

        boot_ddl = ALL_DDL_PG
    for stmt in boot_ddl:
        await backend.execute(apply_table_prefix(stmt, backend.table_prefix))


def _manager_for(backend):
    return PersistenceManager(
        store=get_store(),
        registry=RegistryPersistence(backend=backend),
        application=ApplicationPersistence(backend=backend),
    )


class TestLegacyTableRename:
    """``apply_migrations`` renames a pre-prefix database to the current names.

    The registry and slots tables shipped as ``persistent_views`` and
    ``application_slots``. The reconciliation renames them (version rows
    and indexes included) exactly when the old table carries the library's
    columns and the current name holds no rows, and refuses everything else.
    """

    async def test_a_prefixed_deployment_leaves_another_deployments_tables(self, tmp_path):
        """A prefix that is another deployment's plus ``cascadeui_`` made the
        old-name probe find that deployment's current tables, and the rename
        took them, its rows included, with nothing logged above INFO."""
        if SQLiteBackend is None:
            pytest.skip("aiosqlite is not installed")
        path = str(tmp_path / "shared.db")
        first = SQLiteBackend(path)
        await first.initialize()
        await _manager_for(first).apply_migrations()
        row = {
            "slot_name": "prefs",
            "payload": "{}",
            "schema_version": 1,
            "updated_at": 1,
            "expires_at": None,
        }
        await first.row_upsert(TABLE_APPLICATION_SLOTS, row, ["slot_name"])
        second = SQLiteBackend(path, table_prefix="cascadeui_")
        try:
            await second.initialize()
            await _manager_for(second).apply_migrations()

            slots = await first.row_select(TABLE_APPLICATION_SLOTS)
            assert [r["slot_name"] for r in slots] == ["prefs"]
            assert await second.row_select(TABLE_APPLICATION_SLOTS) == []
        finally:
            await second.close()
            await first.close()

    async def test_a_raw_sql_backend_in_another_dialect_starts(self):
        """The rename speaks SQLite and PostgreSQL. A raw-SQL backend whose
        placeholders are neither (a MySQL driver's ``format``) was sent
        PostgreSQL's catalog query, which failed, and every start raised
        ``PersistenceSchemaError``."""
        sent = []

        class _OtherDialect(InMemoryBackend):
            capabilities = InMemoryBackend.capabilities | Capability.RAW_SQL
            placeholder_style = "format"

            async def fetch(self, sql, *args):
                sent.append(sql)
                raise RuntimeError("syntax error near '$1'")

            async def fetch_one(self, sql, *args):
                sent.append(sql)
                raise RuntimeError("syntax error near '$1'")

        backend = _OtherDialect()
        await backend.initialize()
        await _manager_for(backend).apply_migrations()
        assert sent == []

    async def test_a_fresh_install_creates_only_the_prefixed_names(self, sql_backend):
        names = await _table_names(sql_backend)
        assert TABLE_PERSISTENT_VIEWS in names
        assert TABLE_APPLICATION_SLOTS in names
        assert "persistent_views" not in names
        assert "application_slots" not in names
        indexes = await _index_names(sql_backend)
        assert "idx_cascadeui_persistent_views_message" in indexes
        assert "idx_cascadeui_application_slots_expires" in indexes

    async def test_a_legacy_database_is_renamed_and_its_version_row_moves(self, sql_backend):
        await _rewind_to_legacy(sql_backend)
        await _manager_for(sql_backend).apply_migrations()

        names = await _table_names(sql_backend)
        assert TABLE_PERSISTENT_VIEWS in names
        assert TABLE_APPLICATION_SLOTS in names
        assert "persistent_views" not in names
        assert "application_slots" not in names

        rows = await sql_backend.row_select(TABLE_PERSISTENT_VIEWS)
        assert [r["persistence_key"] for r in rows] == ["legacy-panel"]
        slots = await sql_backend.row_select(TABLE_APPLICATION_SLOTS)
        assert [r["slot_name"] for r in slots] == ["prefs"]

        # The version record moved with the data; the old key reads unset.
        assert await sql_backend.get_schema_version(TABLE_PERSISTENT_VIEWS) == 2
        assert await sql_backend.get_schema_version(TABLE_APPLICATION_SLOTS) == 1
        assert await sql_backend.get_schema_version("persistent_views") == 0
        assert await sql_backend.get_schema_version("application_slots") == 0

    async def test_the_rename_swaps_the_index_to_the_current_name(self, sql_backend):
        await _rewind_to_legacy(sql_backend)
        await _manager_for(sql_backend).apply_migrations()

        indexes = await _index_names(sql_backend)
        assert "idx_cascadeui_persistent_views_message" in indexes
        assert "idx_cascadeui_application_slots_expires" in indexes
        assert "idx_persistent_views_message" not in indexes
        assert "idx_application_slots_expires" not in indexes

    async def test_a_consumer_table_without_our_columns_is_untouched(self, sql_backend):
        consumer = physical_table(sql_backend, "persistent_views")
        await sql_backend.execute(f"CREATE TABLE {consumer} (id BIGINT PRIMARY KEY, note TEXT)")
        await sql_backend.execute(f"INSERT INTO {consumer} (id, note) VALUES (1, 'mine')")

        await _manager_for(sql_backend).apply_migrations()

        rows = await sql_backend.fetch(f"SELECT id, note FROM {consumer}")
        assert rows == [{"id": 1, "note": "mine"}]
        # The library's own table resolved as a fresh install beside it.
        assert (
            await sql_backend.get_schema_version(TABLE_PERSISTENT_VIEWS)
            == CURRENT_SCHEMA_VERSIONS[TABLE_PERSISTENT_VIEWS]
        )

    async def test_both_tables_with_rows_rename_nothing_and_warn(self, sql_backend, caplog):
        await _rewind_to_legacy(sql_backend)
        # Occupy the current name too: written through the namespace API,
        # this lands in the just-recreated current table.
        await sql_backend.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "new-panel",
                "view_class": "m.New",
                "message_id": 9,
                "channel_id": 9,
                "init_kwargs": "{}",
                "created_at": 0,
                "updated_at": 0,
            },
            ["persistence_key"],
        )

        with caplog.at_level(logging.WARNING):
            await _manager_for(sql_backend).apply_migrations()

        # Neither registry table was touched; the library reads the new one.
        old_reg = physical_table(sql_backend, "persistent_views")
        legacy_rows = await sql_backend.fetch(f"SELECT persistence_key FROM {old_reg}")
        assert [r["persistence_key"] for r in legacy_rows] == ["legacy-panel"]
        rows = await sql_backend.row_select(TABLE_PERSISTENT_VIEWS)
        assert [r["persistence_key"] for r in rows] == ["new-panel"]

        warned = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        # Quoted, because the message interpolates {phys_old!r} and the bare
        # name is a substring of the current one: an assertion on
        # "persistent_views" passes on a warning naming only the new table.
        assert any("'persistent_views'" in m for m in warned), warned

        # The slots table had no such conflict and renamed independently.
        names = await _table_names(sql_backend)
        assert TABLE_APPLICATION_SLOTS in names
        assert "application_slots" not in names

    @pytest.mark.skipif(not sqlite_available, reason="aiosqlite not installed")
    async def test_a_prefixed_backend_renames_nothing(self, tmp_path):
        """``table_prefix`` came with the current names, so no release left a
        prefixed table under an old one: a table the probe finds there, even
        one with the library's columns, belongs to something else."""
        backend = SQLiteBackend(str(tmp_path / "pfx.db"), table_prefix="pfx_")
        await backend.initialize()
        try:
            await _rewind_to_legacy(backend)
            await _manager_for(backend).apply_migrations()

            names = await _table_names(backend)
            assert {"pfx_persistent_views", "pfx_application_slots"} <= names
            assert await backend.row_select(TABLE_PERSISTENT_VIEWS) == []
            assert await backend.row_select(TABLE_APPLICATION_SLOTS) == []
            legacy = await backend.fetch("SELECT persistence_key FROM pfx_persistent_views")
            assert [r["persistence_key"] for r in legacy] == ["legacy-panel"]

            indexes = await _index_names(backend)
            assert "pfx_idx_persistent_views_message" in indexes
        finally:
            await backend.close()

    async def test_a_backend_without_raw_sql_skips_reconciliation(self):
        # Regression guard for the new skip branch: passes on any tree where
        # apply_migrations completes on a backend with no raw-SQL surface.
        backend = InMemoryBackend()
        await backend.initialize()
        await _manager_for(backend).apply_migrations()
        assert (
            await backend.get_schema_version(TABLE_PERSISTENT_VIEWS)
            == CURRENT_SCHEMA_VERSIONS[TABLE_PERSISTENT_VIEWS]
        )

    async def test_a_rename_another_process_finished_is_not_a_failure(self, sql_backend):
        """The probes run before the transaction, so on PostgreSQL a second
        booting process can commit the rename in between and this one fails
        on a table that is already gone. Losing that race is the healthy
        outcome; reporting it as a rename failure sends an operator after
        GRANTs. SQLite cannot reach it (one writer at a time), so the
        decision is asserted directly rather than raced.
        """
        mgr = _manager_for(sql_backend)
        already_done = mgr._legacy_rename_already_done

        # Fresh install: the current name exists, the old one never did.
        assert await already_done(sql_backend, "persistent_views", TABLE_PERSISTENT_VIEWS)

        await sql_backend.execute("CREATE TABLE persistent_views (persistence_key TEXT)")
        assert not await already_done(sql_backend, "persistent_views", TABLE_PERSISTENT_VIEWS)

        class _Unreachable:
            placeholder_style = sql_backend.placeholder_style

            async def fetch_one(self, *args, **kwargs):
                raise RuntimeError("connection gone")

        # A diagnostic that cannot run must not swallow the error it explains.
        assert not await already_done(_Unreachable(), "persistent_views", TABLE_PERSISTENT_VIEWS)

    async def test_a_failed_rename_raises_a_schema_error_naming_both_tables(self, sql_backend):
        """The rename runs before the version loop, so on a role that cannot
        rename it is the first DDL to fail and the one an operator sees."""
        await _rewind_to_legacy(sql_backend)
        old_name = physical_table(sql_backend, "persistent_views")
        original = sql_backend.execute

        async def refuse_the_rename(sql, *args, **kwargs):
            if "RENAME TO" in sql:
                raise RuntimeError("must be owner of table persistent_views")
            return await original(sql, *args, **kwargs)

        sql_backend.execute = refuse_the_rename
        try:
            with pytest.raises(PersistenceSchemaError, match="Renaming") as excinfo:
                await _manager_for(sql_backend).apply_migrations()
        finally:
            sql_backend.execute = original

        message = str(excinfo.value)
        assert old_name in message and TABLE_PERSISTENT_VIEWS in message
        assert "ownership" in message
        assert "must be owner of table" in message

        # The message claims the database is unchanged; hold it to that.
        names = await _table_names(sql_backend)
        assert "persistent_views" in names
        rows = await sql_backend.fetch(f"SELECT persistence_key FROM {old_name}")
        assert [r["persistence_key"] for r in rows] == ["legacy-panel"]

    async def test_a_table_that_vanishes_mid_probe_is_not_reported_as_a_consumer_table(
        self, sql_backend, caplog
    ):
        """A concurrent boot renaming the table between the existence check and
        the column probe is the one other failure the broad except sees."""
        await _rewind_to_legacy(sql_backend)
        old_name = physical_table(sql_backend, "persistent_views")
        original = sql_backend.fetch

        async def drop_it_first(sql, *args, **kwargs):
            # The column probe: a SELECT of the columns on SQLite, the catalog on PostgreSQL.
            if sql.startswith("SELECT persistence_key, view_class") or "pg_attribute" in sql:
                sql_backend.fetch = original
                await sql_backend.execute(f"DROP TABLE {old_name}")
            return await original(sql, *args, **kwargs)

        sql_backend.fetch = drop_it_first
        try:
            with caplog.at_level(logging.DEBUG, logger="cascadeui.persistence.manager"):
                await _manager_for(sql_backend).apply_migrations()
        finally:
            sql_backend.fetch = original

        assert "does not carry the library's columns" not in caplog.text
        assert "went away between the existence check" in caplog.text

    async def test_the_rename_normalizes_the_pkey_constraint_name(self, sql_backend):
        """``ALTER TABLE ... RENAME TO`` keeps the auto-named primary-key
        constraint under the legacy name on PostgreSQL, so the reconciliation
        renames it (and its backing index) to the fresh-install name."""
        if sql_backend.placeholder_style == "qmark":
            pytest.skip("SQLite's autoindex follows the table rename")
        await _rewind_to_legacy(sql_backend)
        await _manager_for(sql_backend).apply_migrations()

        for table in (TABLE_PERSISTENT_VIEWS, TABLE_APPLICATION_SLOTS):
            expected = f"{physical_table(sql_backend, table)}_pkey"
            assert await _pg_pkey(sql_backend, table) == (expected, expected)

        rows = await sql_backend.fetch(
            "SELECT relname AS name FROM pg_class r "
            "JOIN pg_namespace n ON n.oid = r.relnamespace "
            "WHERE n.nspname = current_schema()"
        )
        relnames = {r["name"] for r in rows}
        assert "persistent_views_pkey" not in relnames
        assert "application_slots_pkey" not in relnames

    async def test_a_database_upgraded_under_the_previous_release_is_normalized(self, sql_backend):
        """A database whose table rename already committed never re-enters the
        rename path: its old_exists probe finds nothing. The constraint repair
        runs outside that path, so it reaches this database too."""
        if sql_backend.placeholder_style == "qmark":
            pytest.skip("SQLite's autoindex follows the table rename")
        # Reproduce what the earlier release left behind: renamed tables,
        # legacy constraint names, no legacy table anywhere.
        for table, legacy_pkey in (
            (TABLE_PERSISTENT_VIEWS, "persistent_views_pkey"),
            (TABLE_APPLICATION_SLOTS, "application_slots_pkey"),
        ):
            phys = physical_table(sql_backend, table)
            await sql_backend.execute(
                f"ALTER TABLE {phys} RENAME CONSTRAINT {phys}_pkey TO {legacy_pkey}"
            )

        await _manager_for(sql_backend).apply_migrations()

        for table in (TABLE_PERSISTENT_VIEWS, TABLE_APPLICATION_SLOTS):
            expected = f"{physical_table(sql_backend, table)}_pkey"
            assert await _pg_pkey(sql_backend, table) == (expected, expected)

    async def test_pkey_normalization_survives_a_uniquified_legacy_name(self, sql_backend):
        """A decoy squatting ``persistent_views_pkey`` makes PostgreSQL
        auto-name the legacy table's constraint ``persistent_views_pkey1``.
        Discovery keys on the table's own relation, so the uniquified name
        normalizes; a hardcoded legacy name would miss this table forever."""
        if sql_backend.placeholder_style == "qmark":
            pytest.skip("SQLite's autoindex follows the table rename")
        await sql_backend.execute("CREATE TABLE decoy (x BIGINT)")
        await sql_backend.execute("CREATE INDEX persistent_views_pkey ON decoy(x)")
        await _rewind_to_legacy(sql_backend)
        # Setup guard: the legacy table's pkey was born under the uniquified
        # name, so the final assertion tests the repair, not the setup.
        born, _ = await _pg_pkey(sql_backend, "persistent_views")
        assert born == "persistent_views_pkey1"

        await _manager_for(sql_backend).apply_migrations()

        expected = f"{physical_table(sql_backend, TABLE_PERSISTENT_VIEWS)}_pkey"
        assert await _pg_pkey(sql_backend, TABLE_PERSISTENT_VIEWS) == (expected, expected)
        # The squatter was never the library's and stays untouched.
        assert "persistent_views_pkey" in await _index_names(sql_backend)

    async def test_pkey_normalization_is_idempotent_across_boots(self, sql_backend, caplog):
        if sql_backend.placeholder_style == "qmark":
            pytest.skip("SQLite's autoindex follows the table rename")
        await _rewind_to_legacy(sql_backend)
        await _manager_for(sql_backend).apply_migrations()

        with caplog.at_level(logging.INFO, logger="cascadeui.persistence.manager"):
            await _manager_for(sql_backend).apply_migrations()

        for table in (TABLE_PERSISTENT_VIEWS, TABLE_APPLICATION_SLOTS):
            expected = f"{physical_table(sql_backend, table)}_pkey"
            assert await _pg_pkey(sql_backend, table) == (expected, expected)
        # The second boot is the every-boot no-op: no repair, no complaint.
        assert not [
            r
            for r in caplog.records
            if r.levelno >= logging.WARNING and r.name.startswith("cascadeui")
        ]
        assert "Renamed primary-key constraint" not in caplog.text

    @pytest.mark.skipif(not postgres_available, reason="asyncpg or testcontainers not installed")
    async def test_a_prefixed_backend_leaves_old_names_and_pkeys_alone(self, postgres_container):
        """A prefixed database never held the old names, so an old-named table
        under the prefix is another deployment's and is left as it is; the
        library's own tables keep the primary-key names PostgreSQL gave them."""
        from tests._pg_helpers import postgres_test_db

        async with postgres_test_db(postgres_container) as dsn:
            backend = PostgresBackend(dsn, table_prefix="pfx_")
            await backend.initialize()
            try:
                await _rewind_to_legacy(backend)
                await _manager_for(backend).apply_migrations()

                old = await backend.fetch_one(
                    "SELECT count(*) AS n FROM " + physical_table(backend, "persistent_views")
                )
                assert old["n"] == 1
                for table in (TABLE_PERSISTENT_VIEWS, TABLE_APPLICATION_SLOTS):
                    expected = f"pfx_{table}_pkey"
                    assert await _pg_pkey(backend, table) == (expected, expected)
            finally:
                await backend.close()

    async def test_a_taken_pkey_target_warns_and_boots(self, sql_backend, caplog):
        """A relation squatting the desired constraint name would fail the
        rename, so the repair warns and leaves the legacy name in place."""
        if sql_backend.placeholder_style == "qmark":
            pytest.skip("SQLite's autoindex follows the table rename")
        phys = physical_table(sql_backend, TABLE_PERSISTENT_VIEWS)
        await sql_backend.execute(
            f"ALTER TABLE {phys} RENAME CONSTRAINT {phys}_pkey TO persistent_views_pkey"
        )
        await sql_backend.execute("CREATE TABLE decoy (x BIGINT)")
        await sql_backend.execute(f"CREATE INDEX {phys}_pkey ON decoy(x)")

        with caplog.at_level(logging.WARNING, logger="cascadeui.persistence.manager"):
            await _manager_for(sql_backend).apply_migrations()

        # Boot completed; the constraint keeps its legacy name until the
        # squatter moves.
        assert await _pg_pkey(sql_backend, TABLE_PERSISTENT_VIEWS) == (
            "persistent_views_pkey",
            "persistent_views_pkey",
        )
        warned = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        # Quoted, because the bare legacy name is a substring of the desired
        # one: an unquoted assertion passes on a warning naming only the new.
        assert any("'persistent_views_pkey'" in m and f"'{phys}_pkey'" in m for m in warned), warned


@pytest.mark.skipif(not postgres_available, reason="asyncpg not installed")
class TestPostgresTransactionReleasesItsConnection:
    """The pooled connection goes back however the transaction ends."""

    async def test_a_cancel_during_begin_returns_the_connection(self):
        from cascadeui.persistence.backends.postgres import _PostgresTransaction

        released = []

        class _Acquire:
            async def __aenter__(self):
                return _Conn()

            async def __aexit__(self, *exc):
                released.append(True)

        class _Begin:
            async def __aenter__(self):
                raise asyncio.CancelledError()

        class _Conn:
            def transaction(self):
                return _Begin()

        class _Pool:
            def acquire(self):
                return _Acquire()

        class _Backend:
            def _pool_or_raise(self):
                return _Pool()

            def _txn_conn(self):
                return None

        with pytest.raises(asyncio.CancelledError):
            async with _PostgresTransaction(_Backend()):
                pass
        assert released == [True]


@pytest.mark.skipif(not postgres_available, reason="asyncpg or testcontainers not installed")
class TestPostgresCancelledDelete:
    """A delete cut off while it runs leaves the row as it was."""

    async def test_a_delete_cancelled_while_it_waits_on_a_lock_leaves_the_row(
        self, postgres_container
    ):
        """asyncpg cancels the statement on the server when the call awaiting
        it is cancelled. A registry prune reads a row back after a delete it
        lost track of, so a delete still waiting there would land after the
        read and make it wrong."""
        from tests._pg_helpers import postgres_test_db

        container = postgres_container
        where = {"slot_name": "cancelled"}
        async with postgres_test_db(container) as dsn:
            backend = PostgresBackend(dsn)
            await backend.initialize()
            holder = await asyncpg.connect(dsn)
            watcher = await asyncpg.connect(dsn)
            try:
                await backend.row_upsert(
                    TABLE_APPLICATION_SLOTS, TestSQLiteBatchAtomicity._SLOT, ["slot_name"]
                )
                table = physical_table(backend, TABLE_APPLICATION_SLOTS)
                lock = holder.transaction()
                await lock.start()
                await holder.execute(
                    f"SELECT 1 FROM {table} WHERE slot_name = 'cancelled' FOR UPDATE"
                )
                task = asyncio.create_task(backend.row_delete(TABLE_APPLICATION_SLOTS, where))

                async def deletes_running(count):
                    while count != await watcher.fetchval(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                        " AND state = 'active' AND query LIKE 'DELETE FROM%'"
                    ):
                        await asyncio.sleep(0.01)

                await asyncio.wait_for(deletes_running(1), 5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                # Nothing is left on the server to land once the lock goes.
                await asyncio.wait_for(deletes_running(0), 5)
                await lock.rollback()

                assert len(await backend.row_select(TABLE_APPLICATION_SLOTS, where)) == 1
                assert await backend.row_delete(TABLE_APPLICATION_SLOTS, where) == 1
                assert await backend.row_select(TABLE_APPLICATION_SLOTS, where) == []
            finally:
                await watcher.close()
                await holder.close()
                await backend.close()


@pytest.mark.skipif(not sqlite_available, reason="aiosqlite not installed")
class TestSQLiteBatchAtomicity:
    """A SQLite write that fails or is cancelled before its commit leaves nothing behind."""

    async def test_partial_batch_does_not_leak(self, tmp_path):
        backend = SQLiteBackend(str(tmp_path / "atomic.db"))
        await backend.initialize()
        good = {
            "slot_name": "A",
            "payload": "{}",
            "schema_version": 1,
            "updated_at": 1,
            "expires_at": None,
        }
        # A second column-signature group carrying a non-existent column fails
        # the second executemany; the first group must not stay committed.
        bad = {**good, "slot_name": "B", "NOPE": 1}
        with pytest.raises(Exception):
            await backend.row_upsert_many(TABLE_APPLICATION_SLOTS, [good, bad], ["slot_name"])

        assert await backend.row_select(TABLE_APPLICATION_SLOTS) == []  # atomic rollback

        # The connection recovers for the next write after the rollback.
        await backend.row_upsert(TABLE_APPLICATION_SLOTS, good, ["slot_name"])
        assert len(await backend.row_select(TABLE_APPLICATION_SLOTS)) == 1
        await backend.close()

    async def test_schema_version_survives_reopen(self, tmp_path):
        path = str(tmp_path / "schemav.db")
        a = SQLiteBackend(path)
        await a.initialize()
        await a.set_schema_version(TABLE_PERSISTENT_VIEWS, 2)
        await a.close()

        b = SQLiteBackend(path)
        await b.initialize()
        v = await b.get_schema_version(TABLE_PERSISTENT_VIEWS)
        await b.close()
        assert v == 2

    _SLOT = {
        "slot_name": "cancelled",
        "payload": "{}",
        "schema_version": 1,
        "updated_at": 1,
        "expires_at": None,
    }

    WRITES = {
        "execute": lambda b: b.execute("INSERT INTO t VALUES (1)"),
        "executemany": lambda b: b.executemany("INSERT INTO t VALUES (?)", [(1,), (2,)]),
        "kv_write": lambda b: b.kv_write("ns", "cancelled", b"v"),
        "row_upsert": lambda b: b.row_upsert(
            TABLE_APPLICATION_SLOTS, TestSQLiteBatchAtomicity._SLOT, ["slot_name"]
        ),
        "row_upsert_many": lambda b: b.row_upsert_many(
            TABLE_APPLICATION_SLOTS, [TestSQLiteBatchAtomicity._SLOT], ["slot_name"]
        ),
    }

    @staticmethod
    async def _cancelled_write_left(backend):
        """What the cancelled write left: rows in ``t``, the kv key, the slot."""
        rows = await backend.fetch("SELECT x FROM t WHERE x < 90")
        kv = await backend.kv_read("ns", "cancelled")
        slots = await backend.row_select(TABLE_APPLICATION_SLOTS, {"slot_name": "cancelled"})
        return rows, kv, slots

    @pytest.mark.parametrize("write", list(WRITES))
    async def test_a_write_cancelled_before_its_commit_leaves_nothing(
        self, tmp_path, monkeypatch, write
    ):
        """Cut off between its statement and its commit, a write stayed open
        on the one connection: the next write's commit took it along, and a
        transaction() failed to begin until then."""
        import aiosqlite

        backend = SQLiteBackend(str(tmp_path / "cancel.db"))
        await backend.initialize()
        try:
            await backend.execute("CREATE TABLE t (x INTEGER)")
            real_commit = aiosqlite.Connection.commit
            reached = asyncio.Event()

            async def commit(conn):
                if not reached.is_set():
                    reached.set()
                    await asyncio.Event().wait()
                return await real_commit(conn)

            monkeypatch.setattr(aiosqlite.Connection, "commit", commit)
            task = asyncio.create_task(self.WRITES[write](backend))
            await asyncio.wait_for(reached.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            async with backend.transaction():
                await backend.execute("INSERT INTO t VALUES (99)")

            assert await self._cancelled_write_left(backend) == ([], None, [])
        finally:
            await backend.close()

    async def test_a_delete_cancelled_before_its_commit_leaves_the_row(self, tmp_path, monkeypatch):
        """A registry prune reads a row back after a delete it lost track of.
        On the one connection an open delete reads as done, so the row must be
        rolled back, and stay put through the next write's commit."""
        import aiosqlite

        backend = SQLiteBackend(str(tmp_path / "cancel_delete.db"))
        await backend.initialize()
        where = {"slot_name": "cancelled"}
        try:
            await backend.row_upsert(TABLE_APPLICATION_SLOTS, self._SLOT, ["slot_name"])
            real_commit = aiosqlite.Connection.commit
            reached = asyncio.Event()

            async def commit(conn):
                if not reached.is_set():
                    reached.set()
                    await asyncio.Event().wait()
                return await real_commit(conn)

            monkeypatch.setattr(aiosqlite.Connection, "commit", commit)
            task = asyncio.create_task(backend.row_delete(TABLE_APPLICATION_SLOTS, where))
            await asyncio.wait_for(reached.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            assert len(await backend.row_select(TABLE_APPLICATION_SLOTS, where)) == 1
            await backend.kv_write("ns", "after", b"v")
            assert len(await backend.row_select(TABLE_APPLICATION_SLOTS, where)) == 1
            assert await backend.row_delete(TABLE_APPLICATION_SLOTS, where) == 1
        finally:
            await backend.close()

    async def test_a_write_cancelled_while_still_queued_leaves_nothing(self, tmp_path):
        """aiosqlite runs a queued statement even when the call awaiting it is
        cancelled, so the rollback has to follow it rather than depend on a
        transaction being open at the cancel."""
        import threading

        backend = SQLiteBackend(str(tmp_path / "queued.db"))
        await backend.initialize()
        worker_free = threading.Event()
        try:
            await backend.execute("CREATE TABLE t (x INTEGER)")
            db = backend._db()
            # aiosqlite offers no public way to hold its worker thread. If its
            # private _execute changes, the queued wait below fails loudly.
            blocker = asyncio.ensure_future(db._execute(worker_free.wait, 5))
            queued = asyncio.Event()
            real_execute = db._execute

            async def execute(fn, *args, **kwargs):
                queued.set()
                return await real_execute(fn, *args, **kwargs)

            db._execute = execute
            task = asyncio.create_task(backend.execute("INSERT INTO t VALUES (1)"))
            await asyncio.wait_for(queued.wait(), 5)
            del db._execute
            assert not db.in_transaction
            task.cancel()
            # The task takes the cancel and queues its rollback while the worker
            # is still held, so the statement has not run when the rollback is chosen.
            await asyncio.sleep(0)
            worker_free.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            await blocker

            await backend.execute("INSERT INTO t VALUES (98)")

            assert await backend.fetch("SELECT x FROM t WHERE x < 90") == []
        finally:
            worker_free.set()
            await backend.close()

    async def test_a_transaction_cancelled_while_its_begin_is_queued_leaves_nothing(self, tmp_path):
        """BEGIN runs even when the transaction waiting for it is cancelled, and
        the lock was released with no rollback behind it, so the next
        transaction() failed to begin."""
        import threading

        backend = SQLiteBackend(str(tmp_path / "begin.db"))
        await backend.initialize()
        worker_free = threading.Event()
        try:
            await backend.execute("CREATE TABLE t (x INTEGER)")
            db = backend._db()
            # aiosqlite offers no public way to hold its worker thread. If its
            # private _execute changes, the queued wait below fails loudly.
            blocker = asyncio.ensure_future(db._execute(worker_free.wait, 5))
            queued = asyncio.Event()
            real_execute = db._execute

            async def execute(fn, *args, **kwargs):
                queued.set()
                return await real_execute(fn, *args, **kwargs)

            async def opens():
                async with backend.transaction():
                    await backend.execute("INSERT INTO t VALUES (1)")

            db._execute = execute
            task = asyncio.create_task(opens())
            await asyncio.wait_for(queued.wait(), 5)
            del db._execute
            task.cancel()
            worker_free.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            await blocker

            assert not db.in_transaction
            async with backend.transaction():
                await backend.execute("INSERT INTO t VALUES (2)")
            assert await backend.fetch("SELECT x FROM t") == [{"x": 2}]
        finally:
            worker_free.set()
            await backend.close()


class TestInMemoryBatchAtomicity:
    """The reference backend honors the all-or-nothing batch contract.

    The middleware's retry re-enqueues the whole batch, so a partial
    commit would be re-applied on top of itself. This backend is also
    what a new backend author reads to learn the contract.
    """

    async def test_failed_batch_commits_nothing(self):
        from cascadeui.persistence.backends.memory import InMemoryBackend

        backend = InMemoryBackend()
        await backend.initialize()
        await backend.row_upsert("ns", {"k": "pre", "v": 0}, ["k"])

        with pytest.raises(Exception):
            await backend.row_upsert_many(
                "ns", [{"k": "a", "v": 1}, {"k": "b", "v": 2}, "malformed"], ["k"]
            )

        assert [r["k"] for r in await backend.row_select("ns")] == ["pre"]

    async def test_successful_batch_still_commits(self):
        from cascadeui.persistence.backends.memory import InMemoryBackend

        backend = InMemoryBackend()
        await backend.initialize()
        await backend.row_upsert_many("ns", [{"k": "a"}, {"k": "b"}], ["k"])

        assert sorted(r["k"] for r in await backend.row_select("ns")) == ["a", "b"]
