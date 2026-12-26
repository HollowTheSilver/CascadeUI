"""PostgresBackend-specific behavior tests.

The cross-backend Protocol-conformance suite at ``tests/test_backends.py``
already exercises ``PostgresBackend`` against the same shape as
``InMemoryBackend`` and ``SQLiteBackend``. This file covers PostgreSQL-
specific behavior that the parametrized suite cannot reach: JSONB column
round-trips, BIGINT snowflake handling, ``LISTEN``/``NOTIFY`` single-
process and multi-process scenarios, pool exhaustion serialization, and
DDL idempotency.

Tests skip cleanly when ``asyncpg`` or ``testcontainers`` is unavailable
or when Docker is not running. The ``postgres_dsn`` fixture in
``tests/conftest.py`` handles container lifecycle and per-test database
isolation.
"""

import asyncio
import contextlib
import json
import logging
import uuid

import pytest
from helpers import slot_rows, until, whole_slot_rows

from cascadeui import PersistenceInitError
from cascadeui.persistence import Capability
from cascadeui.persistence.schema import (
    ALL_TABLES,
    TABLE_APPLICATION_SLOTS,
    TABLE_PERSISTENT_VIEWS,
)

# Skip module entirely when asyncpg / testcontainers is unavailable.
postgres_available = False
try:
    import asyncpg

    from cascadeui.persistence.backends.postgres import (
        CHANNEL_INVALIDATION,
        PostgresBackend,
    )
    from tests._pg_helpers import PostgresContainer  # noqa: F401

    postgres_available = True
except ImportError:
    pass

pytestmark = pytest.mark.skipif(
    not postgres_available, reason="asyncpg or testcontainers not installed"
)


# // ========================================( Fixture )======================================== // #


@pytest.fixture
async def pg_backend(postgres_dsn):
    """Initialized PostgresBackend wired against the per-test database."""
    backend = PostgresBackend(postgres_dsn)
    await backend.initialize()
    try:
        yield backend
    finally:
        await backend.close()


# // ========================================( Construction )======================================== // #


class TestPostgresBackendConstruction:
    """Defensive input handling at the constructor seam."""

    def test_dsn_must_be_string(self):
        with pytest.raises(TypeError):
            PostgresBackend(dsn=12345)  # type: ignore[arg-type]

    def test_dsn_must_be_non_empty(self):
        with pytest.raises(ValueError):
            PostgresBackend(dsn="")

    def test_pool_kwargs_must_be_dict(self):
        with pytest.raises(TypeError):
            PostgresBackend(dsn="postgresql://localhost", pool_kwargs="bad")  # type: ignore[arg-type]

    def test_capabilities_declared(self):
        # Class-level flag declaration; safe to assert without
        # constructing or connecting.
        caps = PostgresBackend.capabilities
        assert Capability.KV in caps
        assert Capability.RELATIONAL in caps
        assert Capability.TTL_INDEX in caps
        assert Capability.SCHEMA_META in caps

    def test_callback_validation(self):
        # Pure synchronous validation. No connection or live backend
        # needed; constructing against a never-initialized DSN is fine
        # because set_invalidation_callback never touches the pool.
        backend = PostgresBackend(dsn="postgresql://localhost/never_initialized")
        with pytest.raises(TypeError):
            backend.set_invalidation_callback("not callable")  # type: ignore[arg-type]
        # None clears the callback without raising.
        backend.set_invalidation_callback(None)

    def test_a_prefix_the_notification_channel_has_room_for_is_taken(self):
        prefix = "p" * 40 + "_"
        backend = PostgresBackend("postgresql://localhost/db", table_prefix=prefix)
        assert len(backend._channel) == 63

    def test_a_prefix_too_long_for_the_notification_channel_is_refused(self):
        # PostgreSQL refuses a NOTIFY channel past 63 bytes, and every write sends one.
        with pytest.raises(ValueError, match=r"is 42 characters; at most 41 fit"):
            PostgresBackend("postgresql://localhost/db", table_prefix="p" * 41 + "_")


# // ========================================( PostgreSQL-native behaviors )======================================== // #


class TestPostgresJSONBRoundTrip:
    """JSONB columns round-trip JSON-string payloads bit-stable for
    cross-backend compatibility with SQLiteBackend's TEXT storage.
    """

    async def test_simple_payload_round_trip(self, pg_backend):
        await pg_backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": "pref",
                "slot_key": "",
                "payload": '{"v": 1}',
                "schema_version": 1,
                "updated_at": 1,
                "expires_at": None,
            },
            ["slot_name", "slot_key"],
        )
        rows = whole_slot_rows(await pg_backend.row_select(TABLE_APPLICATION_SLOTS))
        # JSONB does not preserve whitespace; restringifying produces
        # canonical form. Test asserts json equivalence, not byte equality.
        assert json.loads(rows[0]["payload"]) == {"v": 1}

    async def test_dict_payload_coerced_to_json(self, pg_backend):
        # Caller passes a dict directly. PostgresBackend's
        # _coerce_jsonb_for_write should serialize it before insert.
        await pg_backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": "obj",
                "slot_key": "",
                "payload": {"nested": {"k": [1, 2, 3]}},
                "schema_version": 1,
                "updated_at": 1,
                "expires_at": None,
            },
            ["slot_name", "slot_key"],
        )
        rows = whole_slot_rows(await pg_backend.row_select(TABLE_APPLICATION_SLOTS))
        assert json.loads(rows[0]["payload"]) == {"nested": {"k": [1, 2, 3]}}

    async def test_jsonb_column_has_correct_type(self, pg_backend, postgres_dsn):
        # Direct database query confirming the column type is JSONB,
        # not TEXT. Guards against accidental DDL drift.
        conn = await asyncpg.connect(postgres_dsn)
        try:
            row = await conn.fetchrow(
                """
                SELECT data_type FROM information_schema.columns
                WHERE table_name = $1 AND column_name = $2
                """,
                TABLE_APPLICATION_SLOTS,
                "payload",
            )
        finally:
            await conn.close()
        assert row is not None
        assert row["data_type"] == "jsonb"


class TestPostgresBigIntSnowflakes:
    """BIGINT snowflake columns accept full Discord ID range without overflow."""

    async def test_18_digit_snowflake_round_trip(self, pg_backend):
        # Realistic Discord-shape snowflake (18 digits, well within
        # signed BIGINT 2^63-1 = 9223372036854775807).
        big_id = 999999999999999999
        await pg_backend.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "test:1",
                "view_class": "MyView",
                "custom_id": None,
                "message_id": big_id,
                "channel_id": big_id - 1,
                "guild_id": big_id - 2,
                "user_id": big_id - 3,
                "session_id": None,
                "init_kwargs": "{}",
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1700000000,
                "updated_at": 1700000000,
            },
            ["persistence_key"],
        )
        rows = await pg_backend.row_select(TABLE_PERSISTENT_VIEWS)
        assert rows[0]["message_id"] == big_id
        assert rows[0]["channel_id"] == big_id - 1


# // ========================================( LISTEN / NOTIFY )======================================== // #


class TestPostgresListenNotify:
    """Cross-process invalidation broadcasts via LISTEN/NOTIFY."""

    async def test_kv_write_fires_invalidation_callback(self, pg_backend):
        received: list[tuple[str, str]] = []
        callback_done = asyncio.Event()

        def on_invalidate(namespace: str, key: str) -> None:
            received.append((namespace, key))
            callback_done.set()

        pg_backend.set_invalidation_callback(on_invalidate)

        await pg_backend.kv_write("ns1", "k1", b"value")

        # NOTIFY delivery is asynchronous. Wait briefly for the listener
        # to receive and dispatch.
        try:
            await asyncio.wait_for(callback_done.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            pytest.fail("Invalidation callback did not fire within 5s")

        assert ("ns1", "k1") in received

    async def test_row_upsert_fires_invalidation(self, pg_backend):
        received: list[tuple[str, str]] = []
        callback_done = asyncio.Event()

        def on_invalidate(namespace: str, key: str) -> None:
            received.append((namespace, key))
            callback_done.set()

        pg_backend.set_invalidation_callback(on_invalidate)

        await pg_backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": "pref",
                "slot_key": "",
                "payload": "{}",
                "schema_version": 1,
                "updated_at": 1,
                "expires_at": None,
            },
            ["slot_name", "slot_key"],
        )

        try:
            await asyncio.wait_for(callback_done.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            pytest.fail("Invalidation callback did not fire within 5s")

        assert received[0][0] == TABLE_APPLICATION_SLOTS

    async def test_multi_process_invalidation(self, postgres_dsn):
        """Two PostgresBackend instances against the same database
        observe each other's writes via LISTEN/NOTIFY.

        Simulates the multi-process bot scenario: worker A writes,
        worker B's invalidation callback fires.
        """
        backend_a = PostgresBackend(postgres_dsn)
        backend_b = PostgresBackend(postgres_dsn)
        await backend_a.initialize()
        try:
            await backend_b.initialize()
            try:
                received: list[tuple[str, str]] = []
                done = asyncio.Event()

                def on_b_invalidate(namespace: str, key: str) -> None:
                    received.append((namespace, key))
                    done.set()

                backend_b.set_invalidation_callback(on_b_invalidate)

                # backend_b.initialize() awaits add_listener, which
                # commits LISTEN before returning. backend_a's write
                # therefore fires NOTIFY after backend_b's LISTEN commit
                # point, so backend_b receives the invalidation.
                await backend_a.kv_write("ns_x", "k_x", b"payload")

                try:
                    await asyncio.wait_for(done.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pytest.fail("Cross-process invalidation did not propagate within 5s")

                assert ("ns_x", "k_x") in received
            finally:
                await backend_b.close()
        finally:
            await backend_a.close()


def _notification_checks(backend):
    """The test-notification tasks a backend is running."""
    return [t for t in backend._tasks if "_check_notifications" in t.get_coro().__qualname__]


def _cascadeui_records(caplog, level):
    return [r for r in caplog.records if r.name.startswith("cascadeui") and r.levelno == level]


class TestPostgresInvalidationCallback:
    """The callback may be a plain function or an ``async def``, takes
    ``(namespace, key)``, and an error it raises is reported as its own."""

    def test_a_callback_that_cannot_take_namespace_and_key_raises(self):
        backend = PostgresBackend(dsn="postgresql://localhost/never_initialized")
        with pytest.raises(TypeError, match=r"cannot be called with \(namespace, key\)"):
            backend.set_invalidation_callback(lambda namespace: None)
        assert backend._invalidation_callback is None

    def test_a_malformed_payload_is_logged_as_the_payloads(self, caplog):
        backend = PostgresBackend(dsn="postgresql://localhost/never_initialized")
        heard = []
        backend.set_invalidation_callback(lambda namespace, key: heard.append((namespace, key)))
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            backend._on_notify(None, 0, backend._channel, "not json")
            backend._on_notify(None, 0, backend._channel, "[1, 2]")
        warned = [r.getMessage() for r in _cascadeui_records(caplog, logging.WARNING)]
        assert len(warned) == 2 and all("malformed invalidation payload" in m for m in warned)
        assert heard == []

    def test_a_callbacks_own_error_is_logged_as_the_callbacks(self, caplog):
        backend = PostgresBackend(dsn="postgresql://localhost/never_initialized")

        def on_invalidate(namespace, key):
            raise TypeError("the callback's own mistake")

        backend.set_invalidation_callback(on_invalidate)
        payload = json.dumps({"namespace": "cascadeui_kv", "key": "k"})
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            backend._on_notify(None, 0, backend._channel, payload)
        errors = _cascadeui_records(caplog, logging.ERROR)
        assert len(errors) == 1
        assert "invalidation callback" in errors[0].getMessage()
        assert "on_invalidate" in errors[0].getMessage()
        assert errors[0].exc_info[0] is TypeError
        assert not _cascadeui_records(caplog, logging.WARNING)

    async def test_an_async_callbacks_error_is_logged_as_the_callbacks(self, caplog):
        backend = PostgresBackend(dsn="postgresql://localhost/never_initialized")

        async def on_invalidate(namespace, key):
            raise ValueError("async mistake")

        backend.set_invalidation_callback(on_invalidate)
        payload = json.dumps({"namespace": "cascadeui_kv", "key": "k"})
        with caplog.at_level(logging.ERROR, logger="cascadeui"):
            backend._on_notify(None, 0, backend._channel, payload)
            await asyncio.gather(*backend._tasks, return_exceptions=True)
            await asyncio.sleep(0)
        errors = _cascadeui_records(caplog, logging.ERROR)
        assert len(errors) == 1 and "on_invalidate" in errors[0].getMessage()
        assert errors[0].exc_info[0] is ValueError
        assert not backend._tasks

    def test_another_processes_test_notification_reaches_no_callback(self, caplog):
        backend = PostgresBackend(dsn="postgresql://localhost/never_initialized")
        heard = []
        backend.set_invalidation_callback(lambda namespace, key: heard.append((namespace, key)))
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            backend._on_notify(None, 0, backend._channel, json.dumps({"check": "someone-else"}))
            backend._on_notify(None, 0, backend._channel, json.dumps({"check": ["unhashable"]}))
        assert heard == []
        assert not _cascadeui_records(caplog, logging.WARNING)

    async def test_an_async_callback_runs(self, pg_backend):
        done = asyncio.Event()
        received = []

        async def on_invalidate(namespace, key):
            await asyncio.sleep(0)
            received.append((namespace, key))
            done.set()

        pg_backend.set_invalidation_callback(on_invalidate)
        await pg_backend.kv_write("ns_async", "k_async", b"v")
        await asyncio.wait_for(done.wait(), timeout=5.0)
        assert ("ns_async", "k_async") in received

    async def test_close_cancels_an_async_callback_still_running(self, postgres_dsn):
        backend = PostgresBackend(postgres_dsn)
        await backend.initialize()
        started = asyncio.Event()
        cancelled = []

        async def on_invalidate(namespace, key):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(key)
                raise

        backend.set_invalidation_callback(on_invalidate)
        await backend.kv_write("ns", "slow", b"v")
        await asyncio.wait_for(started.wait(), timeout=5.0)
        await backend.close()
        assert cancelled == ["slow"]


class TestPostgresNotificationCheck:
    """With a callback set, an open backend sends itself one test notification and
    warns when it does not come back; the check never reaches the callback."""

    async def test_notifications_that_arrive_raise_no_warning(self, pg_backend, caplog):
        heard = []
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            pg_backend.set_invalidation_callback(
                lambda namespace, key: heard.append((namespace, key))
            )
            checks = _notification_checks(pg_backend)
            assert len(checks) == 1
            await asyncio.wait(checks, timeout=10)
        assert not _cascadeui_records(caplog, logging.WARNING)
        assert heard == [] and pg_backend._checks == {}

    async def test_a_listener_that_hears_nothing_warns(self, pg_backend, caplog, monkeypatch):
        from cascadeui.persistence.backends import postgres

        monkeypatch.setattr(postgres, "_NOTIFY_CHECK_SECONDS", 0.3)
        await pg_backend._listen_conn.remove_listener(pg_backend._channel, pg_backend._on_notify)
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            pg_backend.set_invalidation_callback(lambda namespace, key: None)
            await asyncio.wait(_notification_checks(pg_backend), timeout=10)
        warned = [r.getMessage() for r in _cascadeui_records(caplog, logging.WARNING)]
        assert len(warned) == 1
        assert "did not hear it within 0.3s" in warned[0] and "listener_dsn=" in warned[0]
        assert "the invalidation callback is not called" in warned[0]
        # A callback someone set is the bot's own concern, so no note says to ignore it.
        assert "loses nothing" not in warned[0]

    async def test_the_check_runs_once_per_opening(self, pg_backend):
        pg_backend.set_invalidation_callback(lambda namespace, key: None)
        pg_backend.set_invalidation_callback(lambda namespace, key: None)
        assert len(_notification_checks(pg_backend)) == 1

    async def test_a_callback_set_before_initialize_is_checked_by_it(self, postgres_dsn, caplog):
        backend = PostgresBackend(postgres_dsn)
        backend.set_invalidation_callback(lambda namespace, key: None)
        assert not backend._notifications_checked
        await backend.initialize()
        try:
            checks = _notification_checks(backend)
            assert len(checks) == 1
            with caplog.at_level(logging.WARNING, logger="cascadeui"):
                await asyncio.wait(checks, timeout=10)
            assert not _cascadeui_records(caplog, logging.WARNING)
        finally:
            await backend.close()

    async def test_the_check_runs_again_after_a_reopen(self, postgres_dsn):
        backend = PostgresBackend(postgres_dsn)
        backend.set_invalidation_callback(lambda namespace, key: None)
        await backend.initialize()
        try:
            await asyncio.wait(_notification_checks(backend), timeout=10)
            await backend.close()
            await backend.initialize()
            assert len(_notification_checks(backend)) == 1
        finally:
            await backend.close()

    async def test_no_callback_sends_no_check(self, pg_backend):
        assert _notification_checks(pg_backend) == []

    async def test_a_backend_persistence_listens_on_is_checked_when_it_opens(
        self, postgres_dsn, caplog
    ):
        backend = PostgresBackend(postgres_dsn)
        backend._set_library_listener(lambda namespace, key, own, entry: None)
        await backend.initialize()
        try:
            checks = _notification_checks(backend)
            assert len(checks) == 1
            with caplog.at_level(logging.WARNING, logger="cascadeui"):
                await asyncio.wait(checks, timeout=10)
            assert not _cascadeui_records(caplog, logging.WARNING)
        finally:
            await backend.close()

    async def test_persistence_listening_on_a_deaf_backend_warns_for_other_processes(
        self, pg_backend, caplog, monkeypatch
    ):
        from cascadeui.persistence.backends import postgres

        monkeypatch.setattr(postgres, "_NOTIFY_CHECK_SECONDS", 0.3)
        await pg_backend._listen_conn.remove_listener(pg_backend._channel, pg_backend._on_notify)
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            # Set on an open backend, as when the bot opened it before persistence did.
            pg_backend._set_library_listener(lambda namespace, key, own, entry: None)
            checks = _notification_checks(pg_backend)
            assert len(checks) == 1
            await asyncio.wait(checks, timeout=10)
        warned = [r.getMessage() for r in _cascadeui_records(caplog, logging.WARNING)]
        assert len(warned) == 1
        assert "saved slots another process changes are not read back" in warned[0]
        assert "a bot running one process loses nothing" in warned[0]
        assert "invalidation callback" not in warned[0]
        assert "listener_dsn=" in warned[0]


class TestPostgresListenerDsn:
    """``listener_dsn`` points the listening connection somewhere other than the pool."""

    def test_listener_dsn_is_checked(self):
        with pytest.raises(TypeError, match="listener_dsn must be str or None"):
            PostgresBackend("postgresql://localhost/db", listener_dsn=5)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="listener_dsn must be non-empty"):
            PostgresBackend("postgresql://localhost/db", listener_dsn="")

    async def test_the_listener_connects_with_listener_dsn(self, postgres_dsn):
        joiner = "&" if "?" in postgres_dsn else "?"
        listener_dsn = f"{postgres_dsn}{joiner}application_name=cascadeui_listener"
        backend = PostgresBackend(postgres_dsn, listener_dsn=listener_dsn)
        await backend.initialize()
        try:
            pid = backend._listen_conn.get_server_pid()
            async with backend._pool.acquire() as conn:
                names = {
                    r["pid"]: r["application_name"]
                    for r in await conn.fetch("SELECT pid, application_name FROM pg_stat_activity")
                }
                pool_pid = conn.get_server_pid()
            assert names[pid] == "cascadeui_listener"
            assert names[pool_pid] != "cascadeui_listener"
            done = asyncio.Event()
            backend.set_invalidation_callback(
                lambda namespace, key: done.set() if key == "via_listener" else None
            )
            await backend.kv_write("ns", "via_listener", b"v")
            await asyncio.wait_for(done.wait(), timeout=5.0)
        finally:
            await backend.close()

    async def test_the_listener_reconnects_with_listener_dsn(self, postgres_dsn):
        joiner = "&" if "?" in postgres_dsn else "?"
        listener_dsn = f"{postgres_dsn}{joiner}application_name=cascadeui_listener"
        backend = PostgresBackend(postgres_dsn, listener_dsn=listener_dsn)
        backend.listener_poll_seconds = 0.05
        backend.listener_retry_seconds = 0.05
        await backend.initialize()
        try:
            first = backend._listen_conn
            async with backend._pool.acquire() as conn:
                await conn.execute("SELECT pg_terminate_backend($1)", first.get_server_pid())
            await until(
                lambda: backend._listen_conn is not first and not backend._listen_conn.is_closed()
            )
            async with backend._pool.acquire() as conn:
                name = await conn.fetchval(
                    "SELECT application_name FROM pg_stat_activity WHERE pid = $1",
                    backend._listen_conn.get_server_pid(),
                )
            assert name == "cascadeui_listener"
        finally:
            await backend.close()


class _QuietingProxy:
    """A TCP hop to PostgreSQL whose open connections can go quiet without closing.

    What a NAT or load balancer does when it drops an idle connection: bytes stop
    arriving and neither end is told. Connections made after quiet() pass.
    """

    def __init__(self, dsn: str):
        from urllib.parse import urlsplit

        self._parts = urlsplit(dsn)
        self._links: list = []
        self._tasks: set = set()

    async def start(self) -> str:
        """Start listening and return a DSN that reaches PostgreSQL through this hop."""
        from urllib.parse import urlunsplit

        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        parts = self._parts
        netloc = f"{parts.username}:{parts.password}@127.0.0.1:{port}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))

    async def _handle(self, reader, writer):
        up_reader, up_writer = await asyncio.open_connection(self._parts.hostname, self._parts.port)
        quiet = [False]
        self._links.append((quiet, writer, up_writer))
        for source, target in ((reader, up_writer), (up_reader, writer)):
            task = asyncio.ensure_future(self._pump(source, target, quiet))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _pump(source, target, quiet):
        try:
            while data := await source.read(65536):
                if not quiet[0]:
                    target.write(data)
                    await target.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            if not quiet[0]:
                target.close()

    def quiet(self) -> None:
        """Stop passing bytes on every connection open now."""
        for quiet, _writer, _up_writer in self._links:
            quiet[0] = True

    async def stop(self) -> None:
        for _quiet, writer, up_writer in self._links:
            writer.transport.abort()
            up_writer.transport.abort()
        self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


class TestPostgresListenerHealth:
    """A listening connection whose network path goes quiet without closing."""

    async def test_a_listener_whose_path_goes_quiet_reconnects_and_reads_everything(
        self, postgres_dsn, monkeypatch
    ):
        monkeypatch.setattr("cascadeui.persistence.backends.postgres._LISTENER_PING_SECONDS", 0.3)
        proxy = _QuietingProxy(postgres_dsn)
        backend = PostgresBackend(postgres_dsn, listener_dsn=await proxy.start())
        backend.listener_poll_seconds = 0.05
        backend.listener_retry_seconds = 0.05
        heard = []
        backend._set_library_listener(lambda namespace, key, own, entry: heard.append(key))
        await backend.initialize()
        try:
            first = backend._listen_conn
            proxy.quiet()
            # is_closed() still reads False, so only an unanswered query shows the drop.
            assert not first.is_closed()
            await until(lambda: "" in heard)
            assert backend._listen_conn is not first
            await backend.kv_write("ns", "after_the_drop", b"v")
            await until(lambda: "after_the_drop" in heard)
        finally:
            await backend.close()
            await proxy.stop()

    async def test_a_close_with_the_listener_path_quiet_lets_go_of_both(
        self, postgres_dsn, monkeypatch
    ):
        monkeypatch.setattr("cascadeui.persistence.backends.postgres._LISTENER_CLOSE_SECONDS", 0.2)
        proxy = _QuietingProxy(postgres_dsn)
        backend = PostgresBackend(postgres_dsn, listener_dsn=await proxy.start())
        backend.listener_poll_seconds = 60.0
        await backend.initialize()
        try:
            proxy.quiet()
            # A guard only: the close it waits on never ends without the listener's bound.
            await asyncio.wait_for(backend.close(), timeout=10.0)
            assert backend._listen_conn is None
            assert backend._pool is None
        finally:
            await backend.close()
            await proxy.stop()

    async def test_a_close_cut_off_lets_go_so_initialize_listens_again(
        self, postgres_dsn, monkeypatch
    ):
        monkeypatch.setattr("cascadeui.persistence.backends.postgres._LISTENER_CLOSE_SECONDS", 60.0)
        proxy = _QuietingProxy(postgres_dsn)
        backend = PostgresBackend(postgres_dsn, listener_dsn=await proxy.start())
        backend.listener_poll_seconds = 60.0
        heard = []
        backend._set_library_listener(lambda namespace, key, own, entry: heard.append(key))
        await backend.initialize()
        try:
            proxy.quiet()
            closing = asyncio.ensure_future(backend.close())
            # Past the task cancels, waiting on the quiet listener's close.
            await until(lambda: backend._closing and not backend._tasks)
            await asyncio.sleep(0.05)
            assert not closing.done()
            closing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await closing
            assert backend._pool is None
            assert backend._listen_conn is None
            await backend.initialize()
            assert not backend._closing
            await backend.kv_write("ns", "after_the_reopen", b"v")
            await until(lambda: "after_the_reopen" in heard)
        finally:
            await backend.close()
            await proxy.stop()

    async def test_a_close_while_a_health_check_waits_on_a_quiet_path_ends_in_time(
        self, postgres_dsn, monkeypatch
    ):
        # asyncpg's close waits for the cancelled check's cancel request,
        # which a quiet path never answers.
        from cascadeui.persistence.backends import postgres

        monkeypatch.setattr(postgres, "_LISTENER_PING_SECONDS", 60.0)
        monkeypatch.setattr(postgres, "_LISTENER_CLOSE_SECONDS", 0.2)
        checking = asyncio.Event()
        answers = PostgresBackend._listener_answers

        async def spied(self, conn):
            checking.set()
            return await answers(self, conn)

        monkeypatch.setattr(PostgresBackend, "_listener_answers", spied)
        proxy = _QuietingProxy(postgres_dsn)
        backend = PostgresBackend(postgres_dsn, listener_dsn=await proxy.start())
        backend.listener_poll_seconds = 0.05
        await backend.initialize()
        try:
            proxy.quiet()
            checking.clear()
            await asyncio.wait_for(checking.wait(), timeout=5.0)
            # The check's query is on the wire before the close cancels it.
            await asyncio.sleep(0.05)
            await asyncio.wait_for(backend.close(), timeout=10.0)
            assert backend._listen_conn is None
            assert backend._pool is None
        finally:
            await backend.close()
            await proxy.stop()

    async def test_a_close_during_a_reconnect_on_a_quiet_path_ends_the_loop(
        self, postgres_dsn, monkeypatch
    ):
        proxy = _QuietingProxy(postgres_dsn)
        backend = PostgresBackend(postgres_dsn, listener_dsn=await proxy.start())
        backend.listener_poll_seconds = 0.05
        backend.listener_retry_seconds = 0.05
        await backend.initialize()
        reached = asyncio.Event()
        never = asyncio.Event()

        async def listen_on_a_path_gone_quiet(self, channel, callback):
            proxy.quiet()
            reached.set()
            await never.wait()

        try:
            monkeypatch.setattr(asyncpg.Connection, "add_listener", listen_on_a_path_gone_quiet)
            backend._listen_conn.terminate()
            await asyncio.wait_for(reached.wait(), timeout=5.0)
            await asyncio.wait_for(backend.close(), timeout=10.0)
            assert not [task for task in backend._tasks if not task.done()]
            assert backend._pool is None
        finally:
            monkeypatch.undo()
            await backend.close()
            await proxy.stop()

    async def test_a_health_check_that_raises_anything_counts_as_no_answer(self):
        from unittest.mock import AsyncMock, MagicMock

        backend = PostgresBackend("postgresql://localhost/db")
        conn = MagicMock()
        conn.fetchval = AsyncMock(side_effect=RuntimeError("protocol state"))
        assert await backend._listener_answers(conn) is False


class _ClosedAtBegin:
    """A transaction PgBouncer in statement mode ends by closing the connection."""

    async def __aenter__(self):
        raise asyncpg.ConnectionDoesNotExistError(
            "connection was closed in the middle of operation"
        )

    async def __aexit__(self, *exc):
        return False


class TestPostgresStatementModeRefused:
    """A server that closes the connection at a transaction's first statement
    (PgBouncer in statement mode) is refused when the backend opens."""

    async def test_a_connection_closed_in_a_transaction_raises_the_fix(self):
        class Conn:
            def transaction(self):
                return _ClosedAtBegin()

        backend = PostgresBackend(dsn="postgresql://localhost/never_initialized")
        with pytest.raises(
            PersistenceInitError, match=r"(?s)could not run a transaction.*statement mode"
        ):
            await backend._check_transactions(Conn())

    async def test_initialize_refuses_such_a_server_and_closes(self, postgres_dsn, monkeypatch):
        monkeypatch.setattr(
            asyncpg.connection.Connection, "transaction", lambda self, **kw: _ClosedAtBegin()
        )
        backend = PostgresBackend(postgres_dsn)
        with pytest.raises(PersistenceInitError, match="statement mode"):
            await backend.initialize()
        assert backend._pool is None and backend._listen_conn is None

    async def test_a_server_that_runs_transactions_passes(self, pg_backend):
        async with pg_backend._pool.acquire() as conn:
            await pg_backend._check_transactions(conn)


# // ========================================( Operational behaviors )======================================== // #


class TestPostgresOperational:
    """Pool, DDL idempotency, and connection-lifecycle edge cases."""

    async def test_initialize_idempotent(self, postgres_dsn):
        """Calling initialize() twice on the same backend is a no-op
        on the second call -- pool is reused, DDL re-runs are safe.
        """
        backend = PostgresBackend(postgres_dsn)
        await backend.initialize()
        try:
            first_pool = backend._pool
            await backend.initialize()  # second call should be no-op
            assert backend._pool is first_pool
        finally:
            await backend.close()

    async def test_two_first_starts_at_once_both_succeed(self, postgres_container):
        """Two processes starting on an empty database at once both found a
        table missing, and PostgreSQL failed the second CREATE with a unique
        violation (measured: one start failed in every race)."""
        from tests._pg_helpers import postgres_test_db

        for _ in range(3):
            async with postgres_test_db(postgres_container) as dsn:
                first, second = PostgresBackend(dsn), PostgresBackend(dsn)
                try:
                    results = await asyncio.gather(
                        first.initialize(), second.initialize(), return_exceptions=True
                    )
                    assert [r for r in results if isinstance(r, BaseException)] == []
                finally:
                    await first.close()
                    await second.close()

    async def test_a_start_with_nothing_to_create_waits_for_no_other_start(
        self, postgres_container
    ):
        """Every start took the creation lock, so one with every object in place
        waited, silently, behind another start creating, or behind any session
        holding the lock."""
        import asyncpg

        from cascadeui.persistence.backends.postgres import _DDL_LOCK_KEY
        from tests._pg_helpers import postgres_test_db

        async with postgres_test_db(postgres_container) as dsn:
            made = PostgresBackend(dsn)
            await made.initialize()
            await made.close()
            holder = await asyncpg.connect(dsn)
            backend = PostgresBackend(dsn)
            try:
                async with holder.transaction():
                    await holder.execute("SELECT pg_advisory_xact_lock($1)", _DDL_LOCK_KEY)
                    await asyncio.wait_for(backend.initialize(), timeout=10)
            finally:
                await backend.close()
                await holder.close()

    async def test_a_start_waiting_to_create_says_so(self, postgres_container, monkeypatch, caplog):
        """A start that must create waits for the lock with no bound; it logs a
        WARNING naming the wait instead of sitting silent."""
        import logging

        import asyncpg

        from cascadeui.persistence.backends import postgres
        from tests._pg_helpers import postgres_test_db

        monkeypatch.setattr(postgres, "_DDL_WAIT_WARN_SECONDS", 0.2)
        async with postgres_test_db(postgres_container) as dsn:
            holder = await asyncpg.connect(dsn)
            backend = PostgresBackend(dsn)
            try:
                with caplog.at_level(logging.WARNING, logger="cascadeui"):
                    async with holder.transaction():
                        await holder.execute(
                            "SELECT pg_advisory_xact_lock($1)", postgres._DDL_LOCK_KEY
                        )
                        starting = asyncio.create_task(backend.initialize())
                        await until(
                            lambda: any("waited" in r.getMessage() for r in caplog.records),
                            timeout=10,
                        )
                        assert not starting.done()
                    await asyncio.wait_for(starting, timeout=10)
                waits = [r for r in caplog.records if "waited" in r.getMessage()]
                assert len(waits) == 1
                assert "pg_locks" in waits[0].getMessage()
            finally:
                await backend.close()
                await holder.close()

    async def test_close_idempotent(self, postgres_dsn):
        """Calling close() multiple times is safe."""
        backend = PostgresBackend(postgres_dsn)
        await backend.initialize()
        await backend.close()
        # Second close should not raise.
        await backend.close()

    async def test_method_before_initialize_raises(self):
        backend = PostgresBackend(dsn="postgresql://localhost/never_initialized")
        with pytest.raises(RuntimeError, match="initialize"):
            await backend.kv_read("ns", "k")

    async def test_pool_serializes_under_min_size_one(self, postgres_dsn):
        """Pool with max_size=1 serializes concurrent reads. No
        exception, just sequential execution.
        """
        backend = PostgresBackend(
            postgres_dsn,
            pool_kwargs={"min_size": 1, "max_size": 1, "statement_cache_size": 0},
        )
        await backend.initialize()
        try:
            await backend.kv_write("ns", "a", b"1")
            await backend.kv_write("ns", "b", b"2")

            # Concurrent reads should both succeed without pool errors.
            results = await asyncio.gather(
                backend.kv_read("ns", "a"),
                backend.kv_read("ns", "b"),
            )
            assert b"1" in results
            assert b"2" in results
        finally:
            await backend.close()


@contextlib.asynccontextmanager
async def _app_role(owner_dsn, *, create=False):
    """Yield ``(dsn, grant_tables)`` for a login role holding no CREATE on the schema.

    ``grant_tables()`` gives it SELECT, INSERT, UPDATE, DELETE on the four tables
    once they exist. CREATE on ``public`` is revoked from PUBLIC first, as
    PostgreSQL 15 and later do by default, so the role is the same on any server;
    ``create`` grants it to this role alone.
    """
    role = f"cascadeui_app_{uuid.uuid4().hex[:8]}"
    scheme, rest = owner_dsn.split("://", 1)
    host_and_db = rest.split("@", 1)[1]
    db = host_and_db.rsplit("/", 1)[1]
    admin = await asyncpg.connect(owner_dsn)
    try:
        await admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'pw'")
        await admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        await admin.execute(f'GRANT CONNECT ON DATABASE "{db}" TO {role}')
        await admin.execute(f"GRANT USAGE ON SCHEMA public TO {role}")
        if create:
            await admin.execute(f"GRANT CREATE ON SCHEMA public TO {role}")

        async def grant_tables(prefix=""):
            tables = ", ".join(f"{prefix}{name}" for name in ALL_TABLES)
            await admin.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {tables} TO {role}")

        yield f"{scheme}://{role}:pw@{host_and_db}", grant_tables
    finally:
        await admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = $1", role
        )
        await admin.execute(f"DROP OWNED BY {role}")
        await admin.execute(f"DROP ROLE {role}")
        await admin.close()


class TestPostgresLeastPrivilegeRole:
    """A role with only the tables' DML runs the bot once the owner has made the tables.

    ``CREATE TABLE IF NOT EXISTS`` checks CREATE on the schema, and ``CREATE
    INDEX IF NOT EXISTS`` ownership of the table, before either looks for the
    object, so ``initialize()`` asks whether each one exists first.
    """

    @pytest.mark.parametrize("prefix", ["", "app_"], ids=["unprefixed", "prefixed"])
    async def test_a_dml_role_boots_against_tables_the_owner_made(self, postgres_dsn, prefix):
        owner = PostgresBackend(postgres_dsn, table_prefix=prefix)
        await owner.initialize()
        await owner.close()
        async with _app_role(postgres_dsn) as (app_dsn, grant_tables):
            await grant_tables(prefix)
            app = PostgresBackend(app_dsn, table_prefix=prefix)
            await app.initialize()
            try:
                await app.row_upsert(
                    TABLE_APPLICATION_SLOTS,
                    {"slot_name": "s", "payload": "{}", "updated_at": 1, "expires_at": None},
                    ["slot_name", "slot_key"],
                )
                rows = whole_slot_rows(await app.row_select(TABLE_APPLICATION_SLOTS))
                assert [row["slot_name"] for row in rows] == ["s"]
            finally:
                await app.close()

    @pytest.mark.parametrize("prefix", ["", "app_"], ids=["unprefixed", "prefixed"])
    async def test_a_role_adds_a_missing_table_beside_the_owners(self, postgres_dsn, prefix):
        """An upgrade that adds a table runs as a role that may create it and owns none
        of the others, so only the missing objects may be created."""
        owner = PostgresBackend(postgres_dsn, table_prefix=prefix)
        await owner.initialize()
        await owner.close()
        async with _app_role(postgres_dsn, create=True) as (app_dsn, grant_tables):
            await grant_tables(prefix)
            admin = await asyncpg.connect(postgres_dsn)
            try:
                await admin.execute(f"DROP TABLE {prefix}{TABLE_APPLICATION_SLOTS}")
            finally:
                await admin.close()
            app = PostgresBackend(app_dsn, table_prefix=prefix)
            await app.initialize()
            try:
                assert await app.row_select(TABLE_APPLICATION_SLOTS) == []
            finally:
                await app.close()

    async def test_a_table_the_role_cannot_create_names_the_fix(self, postgres_dsn):
        async with _app_role(postgres_dsn) as (app_dsn, _grant):
            app = PostgresBackend(app_dsn)
            with pytest.raises(
                PersistenceInitError,
                match=r"cannot create cascadeui_schema: permission denied for schema public\n"
                r"  Fix: run the bot once as the role that owns the tables",
            ):
                await app.initialize()
            assert app._pool is None

    async def test_a_failed_initialize_starts_over_once_the_tables_exist(self, postgres_dsn):
        async with _app_role(postgres_dsn) as (app_dsn, grant_tables):
            app = PostgresBackend(app_dsn)
            with pytest.raises(PersistenceInitError):
                await app.initialize()
            owner = PostgresBackend(postgres_dsn)
            await owner.initialize()
            await owner.close()
            await grant_tables()
            await app.initialize()
            try:
                assert app._listen_conn is not None
                await app.kv_write("ns", "k", b"v")
                assert await app.kv_read("ns", "k") == b"v"
            finally:
                await app.close()

    async def test_an_old_named_table_without_a_grant_raises_naming_both(self, postgres_dsn):
        """information_schema lists only tables a role holds a grant on, so the
        rename finds the old table through the catalog: unseen, the start would
        go on with new, empty tables and leave every panel's row behind."""
        from cascadeui import PersistenceSchemaError, get_store
        from cascadeui.persistence import ApplicationPersistence, RegistryPersistence
        from cascadeui.persistence.manager import PersistenceManager
        from cascadeui.persistence.schema_postgres import DDL_OBJECTS_PG

        admin = await asyncpg.connect(postgres_dsn)
        try:
            for name, ddl in DDL_OBJECTS_PG:
                if name == TABLE_PERSISTENT_VIEWS:
                    await admin.execute(ddl.replace(TABLE_PERSISTENT_VIEWS, "persistent_views"))
                elif name in ("cascadeui_schema", "cascadeui_kv"):
                    await admin.execute(ddl)
            await admin.execute(
                "INSERT INTO persistent_views (persistence_key, view_class, message_id, "
                "channel_id, init_kwargs, created_at, updated_at) "
                "VALUES ('desk:22', 'bot.Desk', 7001, 900, '{}', 1, 1)"
            )
        finally:
            await admin.close()
        async with _app_role(postgres_dsn, create=True) as (app_dsn, _grant):
            role = app_dsn.split("://", 1)[1].split(":", 1)[0]
            admin = await asyncpg.connect(postgres_dsn)
            try:
                await admin.execute(
                    f"GRANT SELECT, INSERT, UPDATE, DELETE ON cascadeui_schema, cascadeui_kv TO {role}"
                )
            finally:
                await admin.close()
            app = PostgresBackend(app_dsn)
            await app.initialize()
            try:
                manager = PersistenceManager(
                    store=get_store(),
                    registry=RegistryPersistence(backend=app),
                    application=ApplicationPersistence(backend=app),
                )
                with pytest.raises(
                    PersistenceSchemaError,
                    match=r"Renaming 'persistent_views' to 'cascadeui_persistent_views' failed",
                ):
                    await manager.apply_migrations()
            finally:
                await app.close()
        admin = await asyncpg.connect(postgres_dsn)
        try:
            assert await admin.fetchval("SELECT count(*) FROM persistent_views") == 1
        finally:
            await admin.close()


class TestPostgresTransactionsBelongToTheirBackend:
    """A transaction is marked for the backend that opened it."""

    async def test_another_backends_raw_sql_does_not_join_the_transaction(self, postgres_dsn):
        """Raw SQL on a second backend inside the first one's transaction ran
        on the first one's connection, so it rolled back with that transaction
        (and against the first one's database when the two differ)."""
        first = PostgresBackend(postgres_dsn)
        second = PostgresBackend(postgres_dsn)
        await first.initialize()
        await second.initialize()
        try:
            await second.execute("CREATE TABLE txn_backend_tbl (who TEXT)")
            with pytest.raises(RuntimeError):
                async with first.transaction():
                    await second.execute("INSERT INTO txn_backend_tbl VALUES ($1)", "second")
                    raise RuntimeError("the first backend's transaction rolls back")

            rows = await second.fetch("SELECT who FROM txn_backend_tbl")
            assert [r["who"] for r in rows] == ["second"]
        finally:
            await first.close()
            await second.close()

    @pytest.mark.parametrize("statement_after", [True, False], ids=["statement", "exit"])
    async def test_a_transaction_close_cut_off_says_so(
        self, postgres_dsn, monkeypatch, statement_after
    ):
        """close() terminating an open transaction left its next statement and
        its exit raising asyncpg's InterfaceError, which names neither the
        close nor what was lost."""
        from cascadeui.persistence.backends import postgres as pg_module

        monkeypatch.setattr(pg_module, "_CLOSE_WAIT_SECONDS", 0.2)
        backend = PostgresBackend(postgres_dsn)
        reader = PostgresBackend(postgres_dsn)
        await backend.initialize()
        await reader.initialize()
        try:
            await reader.execute("CREATE TABLE txn_cut_tbl (x INTEGER)")
            inside, closed = asyncio.Event(), asyncio.Event()

            async def body():
                async with backend.transaction():
                    await backend.execute("INSERT INTO txn_cut_tbl VALUES ($1)", 1)
                    inside.set()
                    await closed.wait()
                    if statement_after:
                        await backend.execute("INSERT INTO txn_cut_tbl VALUES ($1)", 2)

            task = asyncio.ensure_future(body())
            await asyncio.wait_for(inside.wait(), 5)
            await backend.close()
            closed.set()

            with pytest.raises(RuntimeError, match="closed while this transaction was open"):
                await asyncio.wait_for(task, 5)
            assert await reader.fetch("SELECT x FROM txn_cut_tbl") == []
        finally:
            await reader.execute("DROP TABLE IF EXISTS txn_cut_tbl")
            await backend.close()
            await reader.close()


class TestPostgresPersistenceAcrossRestarts:
    """Data survives backend close/reopen against the same database."""

    async def test_data_survives_reopen(self, postgres_dsn):
        a = PostgresBackend(postgres_dsn)
        await a.initialize()
        await a.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": "prefs",
                "slot_key": "",
                "payload": '{"k": 1}',
                "schema_version": 1,
                "updated_at": 1,
                "expires_at": None,
            },
            ["slot_name", "slot_key"],
        )
        await a.close()

        b = PostgresBackend(postgres_dsn)
        await b.initialize()
        try:
            rows = whole_slot_rows(await b.row_select(TABLE_APPLICATION_SLOTS))
            assert len(rows) == 1
            assert json.loads(rows[0]["payload"]) == {"k": 1}
        finally:
            await b.close()

    async def test_schema_version_survives_reopen(self, postgres_dsn):
        a = PostgresBackend(postgres_dsn)
        await a.initialize()
        await a.set_schema_version(TABLE_PERSISTENT_VIEWS, 2)
        await a.close()

        b = PostgresBackend(postgres_dsn)
        await b.initialize()
        try:
            assert await b.get_schema_version(TABLE_PERSISTENT_VIEWS) == 2
        finally:
            await b.close()


# // ========================================( Internal helpers )======================================== // #


class TestPostgresInternalHelpers:
    """Direct unit tests on module-level helpers."""

    def test_parse_command_tag_count_with_count(self):
        from cascadeui.persistence.backends.postgres import _parse_command_tag_count

        assert _parse_command_tag_count("DELETE 3") == 3
        assert _parse_command_tag_count("UPDATE 1") == 1
        assert _parse_command_tag_count("INSERT 0 5") == 5

    def test_parse_command_tag_count_empty(self):
        from cascadeui.persistence.backends.postgres import _parse_command_tag_count

        assert _parse_command_tag_count("") == 0

    def test_parse_command_tag_count_no_number(self):
        from cascadeui.persistence.backends.postgres import _parse_command_tag_count

        assert _parse_command_tag_count("BEGIN") == 0

    def test_quote_ident_doubles_embedded_quotes(self):
        from cascadeui.persistence.backends.postgres import _quote_ident

        assert _quote_ident("plain") == '"plain"'
        assert _quote_ident('with"quote') == '"with""quote"'

    def test_escape_like_escapes_wildcards(self):
        from cascadeui.persistence.backends.postgres import _escape_like

        assert _escape_like("plain") == "plain"
        assert _escape_like("100%") == "100\\%"
        assert _escape_like("a_b") == "a\\_b"
        assert _escape_like("c\\d") == "c\\\\d"

    def test_channel_constant(self):
        # Hardcoded channel name; bumping it would require a coordinated
        # cross-version migration, so the test pins it.
        assert CHANNEL_INVALIDATION == "cascadeui_invalidation"

    def test_channel_carries_the_table_prefix(self):
        """Prefixed deployments must not share an invalidation bus.

        The payload names the LOGICAL namespace, which the prefix does not
        touch, so a listener receiving a neighbour's notification cannot
        tell that key from one of its own. The oversized-payload fallback
        sends an empty key, meaning "drop this whole namespace", so a
        shared channel turns one large write next door into a full cache
        flush here.
        """
        from cascadeui.persistence.backends.postgres import PostgresBackend

        dsn = "postgresql://u:p@localhost/db"
        a = PostgresBackend(dsn, table_prefix="a_")
        b = PostgresBackend(dsn, table_prefix="b_")

        assert a._channel == f"a_{CHANNEL_INVALIDATION}"
        assert a._channel != b._channel

        # Default parity: an unprefixed backend listens where it always did.
        assert PostgresBackend(dsn)._channel == CHANNEL_INVALIDATION


# // ========================================( Slots another process changed )======================================== // #


class TestPostgresSlotReload:
    """A saved slot another process writes reaches this process's store on its
    notification, and this process's own writes are not read back."""

    @pytest.fixture(autouse=True)
    def _restore_slot_marks(self):
        from cascadeui.state.slots import _PERSISTENT_SLOTS

        snapshot = set(_PERSISTENT_SLOTS)
        yield
        _PERSISTENT_SLOTS.clear()
        _PERSISTENT_SLOTS.update(snapshot)

    async def _this_process(self, dsn, *slots, backend=None):
        from cascadeui import PersistenceMiddleware, setup_middleware
        from cascadeui.state.slots import _PERSISTENT_SLOTS

        backend = backend or PostgresBackend(dsn)
        middleware = PersistenceMiddleware(backend=backend)
        _PERSISTENT_SLOTS.update(slots)
        await setup_middleware(middleware)
        return middleware, middleware._manager, backend

    async def _other_process(self, dsn):
        other = PostgresBackend(dsn)
        await other.initialize()
        return other

    async def _writes(self, backend, slot, value):
        for row in slot_rows(slot, value):
            await backend.row_upsert(TABLE_APPLICATION_SLOTS, row, ["slot_name", "slot_key"])

    async def _change(self, slot, value):
        from cascadeui import get_store

        store = get_store()

        async def set_slot(action, state):
            payload = action["payload"]
            application = {**state["application"], payload["slot"]: payload["value"]}
            return {**state, "application": application}

        if "SET_SLOT" not in store._custom_reducers:
            store._register_reducer("SET_SLOT", set_slot)
        await store.dispatch("SET_SLOT", {"slot": slot, "value": value})

    def _slot(self, slot):
        from cascadeui import get_store

        return get_store().state["application"].get(slot)

    async def test_a_slot_loaded_at_the_start_writes_only_the_entry_changed(self, postgres_dsn):
        """JSONB stores a character past ASCII as itself where the library
        escapes it, so the start records each entry as the library writes it;
        taken as stored, the first change wrote every entry again."""
        other = await self._other_process(postgres_dsn)
        people = {f"user:{n}": {"name": "Zo\u00eb", "zeta": n, "alpha": [n]} for n in range(5)}
        await self._writes(other, "stats", people)
        middleware, mgr, backend = await self._this_process(postgres_dsn, "stats")
        written = []
        real = backend.row_upsert_many

        async def recording(table, rows, key_columns):
            written.extend((row["slot_name"], row["slot_key"]) for row in rows)
            return await real(table, rows, key_columns)

        backend.row_upsert_many = recording
        try:
            await self._change("stats", {**self._slot("stats"), "user:2": {"zeta": 9}})
            await middleware._flush_all()
            assert written == [("stats", "user:2")]
        finally:
            del backend.row_upsert_many
            await other.close()
            await mgr.close()

    async def test_a_notification_names_the_slot_row_written(self, postgres_dsn):
        """A key row names its slot_key, and removing the whole slot names none."""
        listening = PostgresBackend(postgres_dsn)
        heard = []
        listening._set_library_listener(
            lambda namespace, key, own, entry: heard.append((key, entry))
        )
        await listening.initialize()
        other = await self._other_process(postgres_dsn)
        try:
            # A batch, as a flush writes, and one row on its own.
            await other.row_upsert_many(
                TABLE_APPLICATION_SLOTS,
                slot_rows("stats", {"kael": 4}),
                ["slot_name", "slot_key"],
            )
            await other.row_upsert(
                TABLE_APPLICATION_SLOTS,
                slot_rows("stats", {"mira": 2})[1],
                ["slot_name", "slot_key"],
            )
            await other.row_delete(
                TABLE_APPLICATION_SLOTS, {"slot_name": "stats", "slot_key": "kael"}
            )
            await other.row_delete(TABLE_APPLICATION_SLOTS, {"slot_name": "stats"})
            expected = [
                ("stats", ""),
                ("stats", "kael"),
                ("stats", "mira"),
                ("stats", "kael"),
                ("stats", None),
            ]
            await until(lambda: [h for h in heard if h[0] == "stats"] == expected)
        finally:
            await other.close()
            await listening.close()

    async def test_another_persons_entry_arrives_while_this_process_waits(self, postgres_dsn):
        middleware, mgr, backend = await self._this_process(postgres_dsn, "stats")
        other = await self._other_process(postgres_dsn)
        try:
            await self._change("stats", {"kael": 1, "mira": 1})
            await middleware._flush_all()
            ns = middleware._ns_application
            ns.interval = ns.max_age = 60.0
            await self._change("stats", {"kael": 1, "mira": 2})
            await other.row_upsert(
                TABLE_APPLICATION_SLOTS,
                slot_rows("stats", {"kael": 7})[1],
                ["slot_name", "slot_key"],
            )
            await until(lambda: self._slot("stats") == {"kael": 7, "mira": 2})
            await middleware._flush_all()
            rows = whole_slot_rows(
                await other.row_select(TABLE_APPLICATION_SLOTS, {"slot_name": "stats"})
            )
            assert json.loads(rows[0]["payload"]) == {"kael": 7, "mira": 2}
        finally:
            await other.close()
            await mgr.close()

    async def test_another_processs_write_reaches_the_store(self, postgres_dsn):
        middleware, mgr, backend = await self._this_process(postgres_dsn, "stats")
        other = await self._other_process(postgres_dsn)
        try:
            await self._writes(other, "stats", {"kael": 4})
            await until(lambda: self._slot("stats") == {"kael": 4})
        finally:
            await other.close()
            await mgr.close()

    async def test_a_prefixed_deployment_reads_another_processs_write(self, postgres_dsn):
        # Notifications name the table unprefixed, which the reload compares with.
        prefixed = PostgresBackend(postgres_dsn, table_prefix="staging_")
        middleware, mgr, backend = await self._this_process(postgres_dsn, "stats", backend=prefixed)
        other = PostgresBackend(postgres_dsn, table_prefix="staging_")
        await other.initialize()
        try:
            await self._writes(other, "stats", {"kael": 4})
            await until(lambda: self._slot("stats") == {"kael": 4})
        finally:
            await other.close()
            await mgr.close()

    async def test_another_processs_change_survives_this_processs_next_save(self, postgres_dsn):
        middleware, mgr, backend = await self._this_process(postgres_dsn, "stats")
        other = await self._other_process(postgres_dsn)
        try:
            await self._change("stats", {"kael": 3, "mira": 0})
            await middleware._flush_all()
            await self._writes(other, "stats", {"kael": 4, "mira": 0})
            await until(lambda: self._slot("stats") == {"kael": 4, "mira": 0})
            await self._change("stats", {**self._slot("stats"), "mira": 1})
            await middleware._flush_all()
            rows = whole_slot_rows(
                await other.row_select(TABLE_APPLICATION_SLOTS, {"slot_name": "stats"})
            )
            assert json.loads(rows[0]["payload"]) == {"kael": 4, "mira": 1}
        finally:
            await other.close()
            await mgr.close()

    async def test_this_processs_own_write_is_not_read_back(self, postgres_dsn):
        middleware, mgr, backend = await self._this_process(postgres_dsn, "stats")
        heard = []
        backend.set_invalidation_callback(lambda namespace, key: heard.append(key))
        reads = []
        real = backend.row_select

        async def counting(*args, **kwargs):
            reads.append(args)
            return await real(*args, **kwargs)

        backend.row_select = counting
        try:
            await self._change("stats", {"kael": 3})
            await middleware._flush_all()
            # The invalidation callback still hears this process's own write.
            await until(lambda: "stats" in heard)
            await asyncio.sleep(0.05)
            assert mgr._reload_task is None
            assert reads == []
        finally:
            await mgr.close()

    async def test_a_write_made_while_the_listener_was_down_is_read_after_it_reconnects(
        self, postgres_dsn, monkeypatch
    ):
        backend = PostgresBackend(postgres_dsn)
        backend.listener_poll_seconds = 0.05
        backend.listener_retry_seconds = 0.05
        middleware, mgr, backend = await self._this_process(postgres_dsn, "stats", backend=backend)
        other = await self._other_process(postgres_dsn)
        gate = asyncio.Event()
        real_connect = asyncpg.connect

        async def held(*args, **kwargs):
            await gate.wait()
            return await real_connect(*args, **kwargs)

        monkeypatch.setattr(asyncpg, "connect", held)
        try:
            first = backend._listen_conn
            async with backend._pool.acquire() as conn:
                await conn.execute("SELECT pg_terminate_backend($1)", first.get_server_pid())
            await until(first.is_closed)
            await self._writes(other, "stats", {"kael": 4})
            await asyncio.sleep(0.2)
            # Sent while nothing listened, so it never arrives.
            assert self._slot("stats") is None
            gate.set()
            await until(lambda: self._slot("stats") == {"kael": 4})
        finally:
            gate.set()
            await other.close()
            await mgr.close()

    async def test_a_write_made_while_persistence_was_closed_is_read_at_the_reopen(
        self, postgres_dsn
    ):
        middleware, mgr, backend = await self._this_process(postgres_dsn, "stats")
        other = await self._other_process(postgres_dsn)
        try:
            await mgr.close()
            await self._writes(other, "stats", {"kael": 4})
            assert await mgr._reopen() is True
            await until(lambda: self._slot("stats") == {"kael": 4})
        finally:
            await other.close()
            await mgr.close()
