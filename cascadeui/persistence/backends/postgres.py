"""PostgreSQL-backed persistence backend.

Implements the full :class:`PersistenceBackend` Protocol against
PostgreSQL via ``asyncpg``. The Protocol-conformance suite at
``tests/test_backends.py`` runs against both this backend and
``SQLiteBackend`` without an adapter layer.

Requires the ``asyncpg`` extra::

    pip install "pycascadeui[postgres]"

Connection model: an :class:`asyncpg.Pool` for queries plus a separate
dedicated :class:`asyncpg.Connection` for ``LISTEN``/``NOTIFY``. The
listener stays outside the pool because ``LISTEN`` registrations are
session-scoped (per ``postgresql.org/docs/current/sql-listen.html``,
"A session's listen registrations are automatically cleared when the
session ends") -- a pooled connection released back to rotation would
unsubscribe immediately. ``listener_dsn`` lets that one connection reach
PostgreSQL directly while the pool goes through a pooler such as PgBouncer
in transaction mode, which drops notifications.

Cross-process invalidation: every write (key-value, registry, and slot
rows) broadcasts a ``cascadeui_invalidation`` notification with a JSON
payload naming the namespace and key. The channel carries the backend's
``table_prefix``, so deployments sharing one database stay off each
other's bus the same way they stay out of each other's tables. Other
CascadeUI processes listening on the same database receive the
notification: persistence reads a saved slot another process changed
back into its store, and :meth:`set_invalidation_callback` registers a
callback for anything else.
"""

# // ========================================( Modules )======================================== // #


import asyncio
import inspect
import json
import logging
import time
import uuid
from contextvars import ContextVar
from typing import Any, AsyncIterator, Callable, ClassVar, Optional

import asyncpg  # hard import -- backends/__init__.py catches ImportError

from ...exceptions import PersistenceInitError
from ...utils.guards import _called_too_soon
from ...utils.overrides import check_private_names
from ...utils.tasks import _bounded_wait, _destroyed, _reset_var
from ..protocols import Capability
from ..schema import (
    SLOT_KEY_COLUMNS,
    TABLE_APPLICATION_SLOTS,
    TABLE_KV,
    TABLE_SCHEMA_META,
    apply_table_prefix,
    validate_table_prefix,
)
from ..schema_postgres import DDL_OBJECTS_PG, JSONB_COLUMNS

logger = logging.getLogger(__name__)


# // ========================================( Constants )======================================== // #


CHANNEL_INVALIDATION: str = "cascadeui_invalidation"
"""Base LISTEN/NOTIFY channel name, resolved per backend under its
``table_prefix``. Hard-coded rather than composed from user state so no
identifier-injection vector crosses the seam; the prefix is the only
caller-supplied part, and it is the same value the table names carry."""


_IDENTIFIER_MAX_BYTES: int = 63
"""PostgreSQL's identifier limit (``NAMEDATALEN - 1``). Longer table and index
names are cut to it silently; a longer ``NOTIFY`` channel is refused."""


_CLOSE_WAIT_SECONDS: float = 5.0
"""How long ``close()`` lets a transaction already running finish before
terminating its connection."""


_LISTENER_CLOSE_SECONDS: float = 2.0
"""How long ``close()`` waits for the listening connection to close cleanly
before aborting it. It holds no transaction, so a live server answers at once;
with the pool's wait it stays under the persistence manager's per-backend bound."""


_LISTENER_PING_SECONDS: float = 10.0
"""How long the listener's health check waits for its query. A connection whose
path a NAT or load balancer dropped without a reset still reads as open, so the
check runs a query and treats no answer as a drop."""


_DDL_LOCK_KEY: int = 0x43415343_41444555
"""The advisory lock a start holds while it creates the library's objects. One key
for every deployment in a database; a start takes it only when an object is
missing, so starts with nothing to create never wait for it."""

_DDL_WAIT_WARN_SECONDS: float = 30.0
"""How long creating the library's objects waits before a WARNING names the wait."""

_RELATION_IN_CREATION_SCHEMA: str = "SELECT to_regclass(quote_ident(current_schema()) || '.' || $1)"
"""Finds a table or index named ``$1``, spelled as the DDL spells it, in the
schema an unqualified ``CREATE`` uses. ``NULL`` when there is none."""


_NOTIFY_PAYLOAD_LIMIT_BYTES: int = 7900
"""Conservative ceiling under PostgreSQL's documented 8000-byte payload
limit (``postgresql.org/docs/current/sql-notify.html``: "In the default
configuration it must be shorter than 8000 bytes"). Margin absorbs UTF-8
multi-byte expansion in slot keys."""


_NOTIFY_CHECK_SECONDS: float = 2.0
"""How long a backend with an invalidation callback waits for its own test
notification before warning that notifications do not reach it."""


_CURRENT_TXN: ContextVar[dict] = ContextVar("cascadeui_pg_txn", default={})
"""The outermost ``_PostgresTransaction`` of this task's open
``backend.transaction()`` block on each backend. Raw-SQL methods on a backend
route onto its transaction's connection while it is active, and acquire their
own from the pool otherwise; one backend's transaction leaves another's in
place. A task started inside the block copies this value, which is why the
transaction carries its own ``_active`` flag. Never changed in place:
entering a transaction sets a new mapping. Keyed by ``id(backend)``, so a
backend need not be hashable; the transaction an entry holds keeps its backend
alive, so the id is not reused while the entry exists."""


# // ========================================( Helpers )======================================== // #


def _quote_ident(name: str) -> str:
    """Double-quote a PostgreSQL identifier, escaping embedded double
    quotes by doubling them. The SQL-99 quoting rule is identical to
    SQLite's.

    Rejects NUL bytes at this seam so the error surfaces as a Python
    ``ValueError`` rather than propagating to the PostgreSQL engine
    (which rejects NUL identifiers with a UTF-8 encoding error). Mirrors
    the same guard in :func:`cascadeui.persistence.backends.sqlite._quote_ident`.
    """
    if "\x00" in name:
        raise ValueError(f"identifier contains NUL byte: {name!r}")
    return '"' + name.replace('"', '""') + '"'


def _escape_like(prefix: str) -> str:
    """Escape LIKE wildcards in ``prefix`` using ``\\`` as the escape
    character. Paired with ``ESCAPE '\\\\'`` in the query. PostgreSQL's
    LIKE/ESCAPE grammar matches SQLite's per the SQL standard.
    """
    out = prefix
    for ch in ("\\", "%", "_"):
        out = out.replace(ch, "\\" + ch)
    return out


def _entry_of(namespace: str, values: dict[str, Any]) -> Optional[str]:
    """The ``slot_key`` a slots-table write or delete names, so a listener reads that row alone."""
    if namespace != TABLE_APPLICATION_SLOTS:
        return None
    entry = values.get(SLOT_KEY_COLUMNS[1])
    return None if entry is None else str(entry)


def _coerce_jsonb_for_write(table: str, row: dict[str, Any]) -> dict[str, Any]:
    """Coerce JSONB-bound dict values to JSON strings for asyncpg.

    PersistenceMiddleware pre-stringifies JSON payloads before calling
    row_upsert (see the persistence middleware's ``_build_registry_row``), so most
    incoming values are already strings. This guard catches the case
    where a caller passes a dict directly: asyncpg's default JSONB
    encoder accepts strings, not dicts, so the conversion happens here
    rather than at the asyncpg seam where the error would surface as a
    cryptic encoder failure.
    """
    cols = JSONB_COLUMNS.get(table, frozenset())
    if not cols:
        # Copy even when no coercion is needed so the backend never holds
        # a reference to the caller's dict (copy-on-store, matching the
        # JSONB branch below).
        return dict(row)
    out: dict[str, Any] = {}
    for k, v in row.items():
        if k in cols and isinstance(v, dict):
            out[k] = json.dumps(v)
        else:
            out[k] = v
    return out


def _decode_jsonb_for_read(table: str, row: dict[str, Any]) -> dict[str, Any]:
    """Normalize JSONB columns to JSON strings for cross-backend Protocol
    compatibility.

    SQLiteBackend stores JSON payloads as TEXT and returns plain strings.
    asyncpg's default JSONB decoder returns the raw JSON string (per the
    asyncpg docs: ``json, jsonb [convert to] str``). The pass-through
    branch handles this default case. The ``isinstance(v, (dict, list))``
    branch handles the case where a custom JSONB codec has been registered
    on the connection (returning Python dicts/lists) -- the function
    re-serializes those back to JSON strings so row_select's output shape
    matches SQLiteBackend's regardless of asyncpg codec configuration.
    """
    cols = JSONB_COLUMNS.get(table, frozenset())
    if not cols:
        return row
    out: dict[str, Any] = {}
    for k, v in row.items():
        if k in cols and isinstance(v, (dict, list)):
            out[k] = json.dumps(v)
        else:
            out[k] = v
    return out


# // ========================================( Class )======================================== // #


class PostgresBackend:
    """Persistent PostgreSQL implementation of :class:`PersistenceBackend`.

    Opens an :class:`asyncpg.Pool` in :meth:`initialize` plus a separate
    listener connection for ``LISTEN``/``NOTIFY``. Both close cleanly on
    :meth:`close`.

    Declares relational rows, TTL index support, schema metadata, the KV
    surface, and raw SQL, so any namespace config works against it
    without configuration.

    Cross-process invalidation: writes broadcast on the
    ``cascadeui_invalidation`` channel, prefixed by ``table_prefix`` when
    one is set. Persistence reads a saved slot another process changed back
    into the store; register a callback with
    :meth:`set_invalidation_callback` for anything else.
    """

    capabilities: ClassVar[Capability] = (
        Capability.KV
        | Capability.RELATIONAL
        | Capability.TTL_INDEX
        | Capability.SCHEMA_META
        | Capability.RAW_SQL
    )

    placeholder_style: ClassVar[str] = "numeric"

    # Listener tunables a subclass may override: seconds between health checks of
    # the listener connection (each runs one small query on it), and seconds
    # before reconnecting after an error.
    listener_poll_seconds: ClassVar[float] = 10.0
    listener_retry_seconds: ClassVar[float] = 5.0

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        check_private_names(cls)

    def __init__(
        self,
        dsn: str,
        *,
        pool_kwargs: Optional[dict[str, Any]] = None,
        table_prefix: str = "",
        listener_dsn: Optional[str] = None,
    ) -> None:
        """Construct a PostgresBackend.

        :param dsn: PostgreSQL connection string. Supports the standard
            libpq URL format (``postgresql://user:pass@host:port/db?sslmode=...``).
            See ``postgresql.org/docs/current/libpq-connect.html`` for the
            full parameter list. Production deployments should use
            ``sslmode=verify-full``.
        :param pool_kwargs: Extra keyword arguments forwarded to
            :func:`asyncpg.create_pool`. Library defaults
            (``min_size=2``, ``max_size=10``, ``statement_cache_size=1024``)
            apply first; ``pool_kwargs`` overrides on a per-key basis.
            Set ``statement_cache_size=0`` behind PgBouncer in transaction
            mode when its ``max_prepared_statements`` is 0: asyncpg's cached
            statements are then lost between transactions. Statement mode
            cannot carry this backend's writes, which run in transactions,
            so :meth:`initialize` refuses it.
        :param table_prefix: Prepended to every table and index name this
            backend creates and queries. Empty by default, which leaves the
            names unchanged. The default names all carry the ``cascadeui_``
            prefix; ``table_prefix`` keeps two CascadeUI deployments sharing
            one database apart.
        :param listener_dsn: Connection string for the one connection that
            listens for notifications, ``dsn`` when left out. Behind PgBouncer
            in transaction mode, notifications never reach a listener that
            connects through it, so this points at PostgreSQL directly.
        """
        if not isinstance(dsn, str):
            raise TypeError(f"dsn must be str, got {type(dsn).__name__}")
        if not dsn:
            raise ValueError("dsn must be non-empty")
        if pool_kwargs is not None and not isinstance(pool_kwargs, dict):
            raise TypeError(f"pool_kwargs must be dict, got {type(pool_kwargs).__name__}")
        if listener_dsn is not None and not isinstance(listener_dsn, str):
            raise TypeError(f"listener_dsn must be str or None, got {type(listener_dsn).__name__}")
        if listener_dsn == "":
            raise ValueError("listener_dsn must be non-empty; leave it out to listen through dsn")

        self._dsn = dsn
        self._listen_dsn = dsn if listener_dsn is None else listener_dsn
        validate_table_prefix(table_prefix, "PostgresBackend")
        room = _IDENTIFIER_MAX_BYTES - len(CHANNEL_INVALIDATION)
        if len(table_prefix) > room:
            # PostgreSQL refuses a channel past its identifier limit at every
            # NOTIFY, and each write sends one, so no write would land.
            raise ValueError(
                f"PostgresBackend table_prefix {table_prefix!r} is {len(table_prefix)} "
                f"characters; at most {room} fit.\n"
                f"  The notification channel {table_prefix + CHANNEL_INVALIDATION!r} must "
                f"stay within PostgreSQL's {_IDENTIFIER_MAX_BYTES}-byte identifier limit.\n"
                f"  Fix: use a prefix of {room} characters or fewer."
            )
        self.table_prefix = table_prefix
        # Prefixed like the tables: the payload names the logical namespace, so
        # on a shared channel two deployments would take each other's
        # invalidations, and the oversized-payload fallback's empty key drops a
        # whole namespace.
        self._channel = f"{table_prefix}{CHANNEL_INVALIDATION}"
        self._pool_kwargs: dict[str, Any] = {
            "min_size": 2,
            "max_size": 10,
            "statement_cache_size": 1024,
            **(pool_kwargs or {}),
        }

        self._pool: Optional[asyncpg.Pool] = None
        self._listen_conn: Optional[asyncpg.Connection] = None
        # Background task set follows the PersistenceMiddleware convention:
        # ``add_done_callback(set.discard)`` keeps the set self-pruning when
        # tasks exit normally, and ``close()`` iterates the live set to
        # cancel survivors.
        self._tasks: set[asyncio.Task] = set()
        self._invalidation_callback: Optional[Callable[[str, str], Any]] = None
        # The persistence manager's own listener, told of every notification
        # and whether this backend sent it. Called with a namespace of None
        # after the listening connection comes back, since notifications sent
        # while it was down are lost.
        self._library_listener: Optional[Callable[[Optional[str], str, bool], None]] = None
        # Sent with every notification, so this backend knows its own writes.
        self._origin = uuid.uuid4().hex
        self._closing: bool = False
        # Test notifications this process sent and is waiting to hear, by token,
        # and whether this opening of the backend has sent one.
        self._checks: dict[str, asyncio.Future] = {}
        self._notifications_checked: bool = False

    def _table(self, name: str) -> str:
        """Quote ``name`` under this backend's table prefix.

        Every table this backend reads or writes resolves here, including
        the namespace a row operation is given, since a namespace names its
        own table.
        """
        return _quote_ident(f"{self.table_prefix}{name}")

    # // ========================================( Lifecycle )======================================== // #

    async def initialize(self) -> None:
        """Open the pool, create missing tables, start the LISTEN/NOTIFY listener.

        Safe to call more than once -- the second call is a no-op. Only the
        tables and indexes that do not exist yet are created, so a role
        without CREATE on the schema runs against tables the owner made.
        Raises :class:`~cascadeui.PersistenceInitError` naming the object
        when one is missing and the role cannot create it. A call that
        raises closes what it opened, so a later call starts over.

        Startup ordering follows the LISTEN race-condition rule from
        ``postgresql.org/docs/current/sql-listen.html`` notes:
        listener connection is opened and ``LISTEN`` committed before
        rehydrate inspects database state. Subsequent NOTIFY events fire
        after the LISTEN commit point, so the consumer-side rehydrate
        path observes a consistent snapshot.
        """
        if self._pool is not None:
            return
        # A backend initialized again after close() would otherwise start a
        # listener loop that exits at once and never reconnects.
        self._closing = False
        self._notifications_checked = False

        self._pool = await asyncpg.create_pool(self._dsn, **self._pool_kwargs)
        try:
            async with self._pool.acquire() as conn:
                # First, so a server that cannot run a transaction is refused by name
                # before the transaction below meets it.
                await self._check_transactions(conn)
                if await self._objects_missing(conn):
                    await self._create_objects(conn)

            # Listener connection is separate from the pool. add_listener
            # auto-issues LISTEN and commits.
            self._listen_conn = await asyncpg.connect(self._listen_dsn)
            await self._listen_conn.add_listener(self._channel, self._on_notify)
        except GeneratorExit:
            raise
        except BaseException:
            # Left open, the pool would make the next initialize() return at once.
            await self.close()
            raise
        self._spawn(self._listen_loop())
        if self._invalidation_callback is not None or self._library_listener is not None:
            self._start_notification_check()

        logger.debug(
            f"PostgresBackend initialized: pool min/max="
            f"{self._pool_kwargs['min_size']}/{self._pool_kwargs['max_size']}, "
            f"listener attached"
        )

    async def _check_transactions(self, conn: asyncpg.Connection) -> None:
        """Refuse a server that will not run a transaction, which every write needs.

        PgBouncer in statement mode closes the connection at the first statement
        of a transaction, so the start would succeed and every write after it fail.
        """
        try:
            async with conn.transaction():
                await conn.execute("SELECT 1")
        except asyncpg.ConnectionDoesNotExistError as error:
            raise PersistenceInitError(
                f"PostgresBackend could not run a transaction at startup: {error}\n"
                f"  Every write runs in a transaction, and PgBouncer in statement mode "
                f"closes the connection at the first one.\n"
                f"  Fix: set PgBouncer's pool_mode to session or transaction, or connect "
                f"to PostgreSQL directly."
            ) from error

    def _spawn(self, coro: Any) -> asyncio.Task:
        """Run ``coro`` on a task this backend cancels at close."""
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _objects_missing(self, conn: asyncpg.Connection) -> bool:
        """Whether any of the library's tables or indexes is missing from the schema.

        Read before the lock, so a start with nothing to create waits for no
        other start: ``to_regclass`` sees only committed objects, and only
        starts that create can race.
        """
        for name, _ in DDL_OBJECTS_PG:
            name = apply_table_prefix(name, self.table_prefix)
            if await conn.fetchval(_RELATION_IN_CREATION_SCHEMA, name) is None:
                return True
        return False

    async def _create_objects(self, conn: asyncpg.Connection) -> None:
        """Create the missing objects, one start at a time, saying so when that waits.

        Without the advisory lock, two processes starting on an empty database
        would both find a table missing, and PostgreSQL would fail the second
        CREATE with a unique violation. The
        lock is held to the commit, so a start behind it finds every object
        made. Waiting for it (another start creating) or for a table lock a
        CREATE INDEX needs (an open transaction, a migration) has no bound, so
        a WARNING names it at ``_DDL_WAIT_WARN_SECONDS``.
        """
        warning = asyncio.get_running_loop().call_later(
            _DDL_WAIT_WARN_SECONDS, self._warn_creation_waits
        )
        try:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock($1)", _DDL_LOCK_KEY)
                for name, stmt in DDL_OBJECTS_PG:
                    await self._create_if_missing(conn, name, stmt)
        finally:
            if _destroyed():
                raise
            warning.cancel()

    def _warn_creation_waits(self) -> None:
        hi, lo = divmod(_DDL_LOCK_KEY, 1 << 32)
        logger.warning(
            f"PostgresBackend has waited {_DDL_WAIT_WARN_SECONDS:g}s to create its tables; "
            f"the bot does not start until it can. Another start may be creating them, "
            f"holding the advisory lock, or a transaction holds a lock on one of them."
            f"\n  Fix: find the session with SELECT pid, state, query FROM pg_stat_activity "
            f"WHERE pid IN (SELECT pid FROM pg_locks WHERE granted AND (locktype = 'advisory' "
            f"AND classid = {hi} AND objid = {lo} OR relation::regclass::text LIKE "
            f"'%cascadeui_%')), and let it finish or end it."
        )

    async def _create_if_missing(self, conn: asyncpg.Connection, name: str, ddl: str) -> None:
        """Run ``ddl`` unless ``name`` is already a relation in the schema it would create in."""
        name = apply_table_prefix(name, self.table_prefix)
        if await conn.fetchval(_RELATION_IN_CREATION_SCHEMA, name) is not None:
            return
        try:
            await conn.execute(apply_table_prefix(ddl, self.table_prefix))
        except asyncpg.InsufficientPrivilegeError as error:
            raise PersistenceInitError(
                f"PostgresBackend cannot create {name}: {error}\n"
                f"  Fix: run the bot once as the role that owns the tables, so it creates "
                f"them. A role with CONNECT on the database, USAGE on the schema, and "
                f"SELECT, INSERT, UPDATE, DELETE on the four tables can run it from then on."
            ) from error

    async def close(self) -> None:
        """Close the listener task, listener connection, and pool. Safe
        to call multiple times.
        """
        if self._pool is None and self._listen_conn is None:
            return

        self._closing = True

        try:
            # A copy: the done-callback removes tasks from the set during the loop.
            if self._tasks:
                tasks = list(self._tasks)
                for task in tasks:
                    task.cancel()
                # asyncio.wait rather than awaiting each task: a cancel of this
                # close still reaches its caller instead of being taken as the
                # task's own.
                await asyncio.wait(tasks)
                for task in tasks:
                    if not task.cancelled():
                        task.exception()
                self._tasks.clear()

            if self._listen_conn is not None:
                # Bounded whole: asyncpg's close first waits, unbounded, for the
                # cancel request of a health check the loop's cancel cut off, and
                # it aborts the connection when the wait is cut.
                try:
                    await _bounded_wait(self._listen_conn.close(), _LISTENER_CLOSE_SECONDS)
                except Exception as exc:
                    logger.debug(f"PostgresBackend listener close: {exc!r}")
                self._listen_conn = None

            if self._pool is not None:
                # The pool waits for every acquired connection to be released; a
                # transaction that never finishes would hold shutdown with it.
                # asyncpg terminates the pool when this wait is cut short.
                try:
                    await _bounded_wait(self._pool.close(), _CLOSE_WAIT_SECONDS)
                except asyncio.TimeoutError:
                    logger.warning(
                        f"PostgresBackend closed with a transaction still open after "
                        f"{_CLOSE_WAIT_SECONDS:g}s; its connection was terminated"
                    )
                self._pool = None
        finally:
            if _destroyed():
                raise
            # A close cut off part way still lets go of both, or initialize()
            # would find the pool and return with no listener running.
            if self._listen_conn is not None:
                self._listen_conn.terminate()
                self._listen_conn = None
            if self._pool is not None:
                self._pool.terminate()
                self._pool = None

        logger.debug("PostgresBackend closed")

    # // ========================================( Pool accessor )======================================== // #

    def _pool_or_raise(self) -> asyncpg.Pool:
        """Return the live pool or raise if uninitialized. Every public
        method routes through here so the error points at the setup bug
        rather than a misleading ``AttributeError`` on a NoneType.
        """
        if self._pool is None:
            raise RuntimeError(
                "PostgresBackend used before initialize() or after close(). "
                "Install PersistenceMiddleware via setup_middleware() or "
                "await backend.initialize() first."
            )
        return self._pool

    def _txn_conn(self) -> Optional[asyncpg.Connection]:
        """The connection this task's open transaction on this backend runs on, or ``None``."""
        txn = _CURRENT_TXN.get().get(id(self))
        if txn is None or not txn._active:
            return None
        if txn._pool is not self._pool:
            raise RuntimeError(
                "PostgresBackend closed while this transaction was open; nothing it "
                "wrote was committed."
            )
        return txn._conn

    # // ========================================( Key-value surface )======================================== // #

    async def kv_read(self, namespace: str, key: str) -> Optional[bytes]:
        pool = self._pool_or_raise()
        table = self._table(TABLE_KV)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT value FROM {table} WHERE namespace = $1 AND key = $2",
                namespace,
                key,
            )
        return bytes(row["value"]) if row is not None else None

    async def kv_write(self, namespace: str, key: str, value: bytes) -> None:
        pool = self._pool_or_raise()
        table = self._table(TABLE_KV)
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    f"""
                    INSERT INTO {table} (namespace, key, value)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (namespace, key) DO UPDATE SET value = excluded.value
                    """,
                    namespace,
                    key,
                    value,
                )
                await self._notify_invalidation(conn, namespace, key)

    async def kv_delete(self, namespace: str, key: str) -> None:
        pool = self._pool_or_raise()
        table = self._table(TABLE_KV)
        async with pool.acquire() as conn:
            async with conn.transaction():
                result: str = await conn.execute(
                    f"DELETE FROM {table} WHERE namespace = $1 AND key = $2",
                    namespace,
                    key,
                )
                # Skip NOTIFY when no row was deleted -- the Protocol's
                # "silent no-op if the row does not exist" contract
                # forbids spurious cross-process invalidations.
                if _parse_command_tag_count(result) > 0:
                    await self._notify_invalidation(conn, namespace, key)

    async def kv_scan(self, namespace: str, prefix: str = "") -> AsyncIterator[tuple[str, bytes]]:
        pool = self._pool_or_raise()
        table = self._table(TABLE_KV)
        async with pool.acquire() as conn:
            if prefix:
                pattern = _escape_like(prefix) + "%"
                rows = await conn.fetch(
                    f"""
                    SELECT key, value FROM {table}
                    WHERE namespace = $1 AND key LIKE $2 ESCAPE '\\'
                    """,
                    namespace,
                    pattern,
                )
            else:
                rows = await conn.fetch(
                    f"SELECT key, value FROM {table} WHERE namespace = $1",
                    namespace,
                )

        # Snapshot before yielding so caller mutation during iteration
        # is safe (Protocol contract: scan-snapshot safety).
        for row in rows:
            yield row["key"], bytes(row["value"])

    # // ========================================( Relational surface )======================================== // #

    def _build_upsert_sql(self, namespace: str, cols: list[str], key_columns: list[str]) -> str:
        """Assemble an excluded-table upsert INSERT for ``cols`` with ``$n``
        placeholders. Non-key columns are overwritten on conflict; an
        all-key-column row resolves to DO NOTHING."""
        table = self._table(namespace)
        placeholders = ", ".join(f"${i + 1}" for i in range(len(cols)))
        col_list = ", ".join(_quote_ident(c) for c in cols)

        update_cols = [c for c in cols if c not in key_columns]
        if update_cols:
            set_clause = ", ".join(
                f"{_quote_ident(c)} = excluded.{_quote_ident(c)}" for c in update_cols
            )
            conflict_sql = (
                f"ON CONFLICT ({', '.join(_quote_ident(k) for k in key_columns)}) "
                f"DO UPDATE SET {set_clause}"
            )
        else:
            conflict_sql = (
                f"ON CONFLICT ({', '.join(_quote_ident(k) for k in key_columns)}) DO NOTHING"
            )

        return f"INSERT INTO {table} ({col_list}) VALUES ({placeholders}) {conflict_sql}"

    async def row_upsert(
        self,
        namespace: str,
        row: dict[str, Any],
        key_columns: list[str],
    ) -> None:
        if not row:
            raise ValueError("row_upsert requires at least one column")
        if not key_columns:
            raise ValueError("row_upsert requires at least one key column")

        coerced = _coerce_jsonb_for_write(namespace, row)
        cols = list(coerced.keys())
        sql = self._build_upsert_sql(namespace, cols, key_columns)

        pool = self._pool_or_raise()
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(sql, *(coerced[c] for c in cols))
                # Broadcast invalidation keyed by namespace + first key
                # column value. Consumer-side filtering decides whether
                # the row is interesting.
                await self._notify_invalidation(
                    conn,
                    namespace,
                    str(coerced.get(key_columns[0], "")),
                    _entry_of(namespace, coerced),
                )

    async def row_upsert_many(
        self,
        namespace: str,
        rows: list[dict[str, Any]],
        key_columns: list[str],
    ) -> None:
        if not rows:
            return
        if not key_columns:
            raise ValueError("row_upsert_many requires at least one key column")

        # Coerce up front and group by column signature so each executemany
        # shares one statement. Flush rows are homogeneous, so this is
        # usually a single group; a mixed-shape batch produces one group per
        # column set.
        coerced_rows: list[dict[str, Any]] = []
        groups: dict[tuple, list[dict[str, Any]]] = {}
        for row in rows:
            if not row:
                raise ValueError("row_upsert_many requires at least one column per row")
            coerced = _coerce_jsonb_for_write(namespace, row)
            coerced_rows.append(coerced)
            groups.setdefault(tuple(coerced.keys()), []).append(coerced)

        pool = self._pool_or_raise()
        # One connection acquire + one transaction for the whole batch
        # instead of one per row. The NOTIFYs ride the same connection and
        # deliver on commit. The listener contract is keyed per (namespace,
        # key), so each row still emits its own invalidation.
        async with pool.acquire() as conn:
            async with conn.transaction():
                for cols, group in groups.items():
                    sql = self._build_upsert_sql(namespace, list(cols), key_columns)
                    await conn.executemany(sql, [tuple(r[c] for c in cols) for r in group])
                for coerced in coerced_rows:
                    await self._notify_invalidation(
                        conn,
                        namespace,
                        str(coerced.get(key_columns[0], "")),
                        _entry_of(namespace, coerced),
                    )

    async def row_select(
        self,
        namespace: str,
        where: Optional[dict[str, Any]] = None,
    ) -> list[dict[str, Any]]:
        pool = self._pool_or_raise()
        table = self._table(namespace)
        if where:
            cols = list(where.keys())
            clause = " AND ".join(f"{_quote_ident(c)} = ${i + 1}" for i, c in enumerate(cols))
            sql = f"SELECT * FROM {table} WHERE {clause}"
            params = tuple(where[c] for c in cols)
        else:
            sql = f"SELECT * FROM {table}"
            params = ()

        async with pool.acquire() as conn:
            records = await conn.fetch(sql, *params)

        # asyncpg.Record -> plain dict so callers can mutate freely without
        # touching the cursor's backing buffer. Matches SQLiteBackend's
        # copy-on-return contract. JSONB columns are restringified so the
        # output shape matches SQLiteBackend's TEXT-stored JSON columns.
        return [_decode_jsonb_for_read(namespace, dict(r)) for r in records]

    async def row_delete(
        self,
        namespace: str,
        where: dict[str, Any],
    ) -> int:
        if not where:
            raise ValueError("row_delete requires a non-empty where clause")

        pool = self._pool_or_raise()
        table = self._table(namespace)
        cols = list(where.keys())
        clause = " AND ".join(f"{_quote_ident(c)} = ${i + 1}" for i, c in enumerate(cols))
        sql = f"DELETE FROM {table} WHERE {clause}"
        async with pool.acquire() as conn:
            async with conn.transaction():
                result: str = await conn.execute(sql, *(where[c] for c in cols))
                count = _parse_command_tag_count(result)
                # Notify when rows actually changed so cross-process
                # listeners observe the deletion and invalidate caches.
                if count > 0:
                    key_repr = str(where[cols[0]]) if cols else ""
                    await self._notify_invalidation(
                        conn, namespace, key_repr, _entry_of(namespace, where)
                    )
        return count

    async def row_delete_where_lt(
        self,
        namespace: str,
        column: str,
        value: Any,
    ) -> int:
        # NULL-safe natively: PostgreSQL treats ``NULL < anything`` as NULL
        # (never true), so rows without a value in ``column`` are preserved.
        # Same SQL standard semantic SQLiteBackend relies on.
        pool = self._pool_or_raise()
        table = self._table(namespace)
        col = _quote_ident(column)
        sql = f"DELETE FROM {table} WHERE {col} < $1"
        async with pool.acquire() as conn:
            async with conn.transaction():
                result: str = await conn.execute(sql, value)
                count = _parse_command_tag_count(result)
                # Bulk delete may affect many rows; emit a namespace-only
                # NOTIFY (empty key = "invalidate everything in this
                # namespace") so listeners drop their caches without
                # tracking individual row keys.
                if count > 0:
                    await self._notify_invalidation(conn, namespace, "")
        return count

    # // ========================================( Schema metadata surface )======================================== // #

    async def get_schema_version(self, table: str) -> int:
        pool = self._pool_or_raise()
        meta = self._table(TABLE_SCHEMA_META)
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT schema_version FROM {meta} WHERE table_name = $1",
                table,
            )
        return int(row["schema_version"]) if row is not None else 0

    async def set_schema_version(self, table: str, version: int) -> None:
        pool = self._pool_or_raise()
        meta = self._table(TABLE_SCHEMA_META)
        applied_at = int(time.time())
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    f"""
                    INSERT INTO {meta} (table_name, schema_version, applied_at)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (table_name) DO UPDATE SET
                        schema_version = excluded.schema_version,
                        applied_at = excluded.applied_at
                    """,
                    table,
                    version,
                    applied_at,
                )

    # // ========================================( Raw SQL surface )======================================== // #

    async def execute(self, sql: str, *params: Any) -> int:
        """Execute an SQL statement. Caller-supplied SQL runs verbatim
        with the provided positional ``params`` bound through asyncpg.
        Use ``$1``, ``$2`` placeholders to match PostgreSQL's parameter
        style.

        Returns the affected-row count parsed from asyncpg's command tag
        string. DDL statements (CREATE/ALTER/DROP) return ``0``. Inside
        a ``transaction()`` block on this backend the call routes onto the
        transaction's connection; outside one a connection is acquired
        from the pool for the duration of the call.
        """
        if not sql:
            raise ValueError("execute requires a non-empty sql string")
        txn_conn = self._txn_conn()
        if txn_conn is not None:
            result: str = await txn_conn.execute(sql, *params)
        else:
            pool = self._pool_or_raise()
            async with pool.acquire() as conn:
                result = await conn.execute(sql, *params)
        return _parse_command_tag_count(result)

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        """Execute an SQL query and return all rows as dicts. Returns
        an empty list for queries that yield no rows. Each dict's keys
        are column names from the query (or aliases via ``AS``); rows
        are defensive copies independent of asyncpg's record buffers.
        """
        if not sql:
            raise ValueError("fetch requires a non-empty sql string")
        txn_conn = self._txn_conn()
        if txn_conn is not None:
            records = await txn_conn.fetch(sql, *params)
        else:
            pool = self._pool_or_raise()
            async with pool.acquire() as conn:
                records = await conn.fetch(sql, *params)
        return [dict(r) for r in records]

    async def executemany(self, sql: str, params_list: list[tuple]) -> int:
        """Execute an SQL statement against multiple parameter sets in
        one round trip. Returns ``len(params_list)`` as a best-effort
        approximation -- asyncpg's executemany does not report
        per-statement row counts. Empty ``params_list`` is a no-op
        returning ``0``. Inside a transaction the call routes onto the
        transaction's connection.
        """
        if not sql:
            raise ValueError("executemany requires a non-empty sql string")
        if not params_list:
            return 0
        txn_conn = self._txn_conn()
        if txn_conn is not None:
            await txn_conn.executemany(sql, params_list)
        else:
            pool = self._pool_or_raise()
            async with pool.acquire() as conn:
                await conn.executemany(sql, params_list)
        return len(params_list)

    async def fetch_one(self, sql: str, *params: Any) -> Optional[dict[str, Any]]:
        """Execute an SQL query and return the first row as a dict, or
        ``None`` if the query yields no rows. The empty-result return
        is the contract; callers enforce single-row constraints
        explicitly.
        """
        if not sql:
            raise ValueError("fetch_one requires a non-empty sql string")
        txn_conn = self._txn_conn()
        if txn_conn is not None:
            record = await txn_conn.fetchrow(sql, *params)
        else:
            pool = self._pool_or_raise()
            async with pool.acquire() as conn:
                record = await conn.fetchrow(sql, *params)
        return dict(record) if record is not None else None

    def transaction(self) -> "_PostgresTransaction":
        """Open an explicit transaction context.

        Outermost entries acquire a connection from the pool; raw-SQL
        methods on this backend within the block route onto that
        connection. Nested entries reuse the outer connection and create
        savepoints via asyncpg's native ``Connection.transaction()``
        nesting support.

        Only the raw-SQL methods (``execute``, ``fetch``,
        ``executemany``, ``fetch_one``) participate in the transaction.
        Namespace API methods (``row_upsert``, ``row_select``,
        ``kv_*``) acquire their own connections and auto-commit per
        call.

        The connection is held for the lifetime of the ``async with``
        block. Long-running transactions starve the pool; keep
        transaction bodies short.
        """
        return _PostgresTransaction(self)

    # // ========================================( LISTEN / NOTIFY )======================================== // #

    def set_invalidation_callback(self, callback: Optional[Callable[[str, str], Any]]) -> None:
        """Register a callback that fires for each cross-process
        invalidation notification.

        The callback receives ``(namespace, key)`` as positional args and may
        be a plain function or an ``async def``; an awaitable it returns runs
        on a task the backend cancels at :meth:`close`. An error it raises is
        logged at ERROR. Pass ``None`` to clear any registered callback.

        Once the backend is open, registering a callback sends one test
        notification, and a WARNING is logged when it does not come back
        within two seconds: notifications are not reaching this process.

        :raises TypeError: if ``callback`` is neither None nor callable, or
            cannot be called with ``(namespace, key)``.
        """
        if callback is not None and not callable(callback):
            raise TypeError(
                f"callback must be callable or None, got "
                f"{type(callback).__name__}{_called_too_soon(callback)}"
            )
        if callback is not None:
            from ...state.store import _check_store_callable

            _check_store_callable(
                "PostgresBackend.set_invalidation_callback():", callback, 2, "(namespace, key)"
            )
        self._invalidation_callback = callback
        if callback is not None and self._pool is not None:
            self._start_notification_check()

    def _start_notification_check(self) -> None:
        """Send one test notification on a task, once per opening of the backend."""
        if self._notifications_checked:
            return
        self._notifications_checked = True
        self._spawn(self._check_notifications())

    def _what_goes_unheard(self) -> str:
        """What stops working while notifications do not reach this process."""
        lost = []
        if self._library_listener is not None:
            lost.append("saved slots another process changes are not read back")
        if self._invalidation_callback is not None:
            lost.append("the invalidation callback is not called")
        if not lost:
            return "no notification reaches this process"
        if self._invalidation_callback is None:
            lost[-1] += " (a bot running one process loses nothing by it)"
        return " and ".join(lost)

    async def _check_notifications(self) -> None:
        """Warn when a notification this process sends does not come back to it."""
        token = uuid.uuid4().hex
        heard = asyncio.get_running_loop().create_future()
        self._checks[token] = heard
        try:
            pool = self._pool_or_raise()
            async with pool.acquire() as conn:
                await conn.execute(
                    "SELECT pg_notify($1, $2)", self._channel, json.dumps({"check": token})
                )
            try:
                await _bounded_wait(asyncio.shield(heard), _NOTIFY_CHECK_SECONDS)
            except asyncio.TimeoutError:
                logger.warning(
                    f"PostgresBackend sent a test notification on {self._channel!r} and did "
                    f"not hear it within {_NOTIFY_CHECK_SECONDS:g}s, so "
                    f"{self._what_goes_unheard()}. Behind PgBouncer in transaction mode "
                    f"notifications never arrive: pass listener_dsn= a connection string that "
                    f"reaches PostgreSQL directly."
                )
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, RuntimeError) as exc:
            logger.debug(f"PostgresBackend could not send its test notification: {exc}")
        finally:
            if _destroyed():
                raise
            self._checks.pop(token, None)

    async def _notify_invalidation(
        self, conn: asyncpg.Connection, namespace: str, key: str, entry: Optional[str] = None
    ) -> None:
        """Emit a NOTIFY for the (namespace, key) pair. Called inside the
        same transaction as the write so consumers observe the post-write
        state when the notification arrives.

        ``entry`` names the one slot row written, by its ``slot_key``, for the
        persistence manager to read that row alone; the invalidation callback
        receives ``(namespace, key)`` without it.

        Per ``postgresql.org/docs/current/sql-notify.html``: "if a NOTIFY
        is executed inside a transaction, the notify events are not
        delivered until and unless the transaction is committed."
        """
        data = {"namespace": namespace, "key": key, "origin": self._origin}
        if entry is not None:
            data["entry"] = entry
        payload = json.dumps(data)
        if entry is not None and len(payload.encode("utf-8")) > _NOTIFY_PAYLOAD_LIMIT_BYTES:
            # Too long to name the row: the listener reads the whole slot.
            del data["entry"]
            payload = json.dumps(data)
        if len(payload.encode("utf-8")) > _NOTIFY_PAYLOAD_LIMIT_BYTES:
            # Fallback to namespace-only payload; consumers treat empty
            # key as "invalidate everything in this namespace."
            payload = json.dumps({"namespace": namespace, "key": "", "origin": self._origin})
        await conn.execute("SELECT pg_notify($1, $2)", self._channel, payload)

    def _set_library_listener(
        self, listener: Optional[Callable[[Optional[str], str, bool, Optional[str]], None]]
    ) -> None:
        """Set the persistence manager's listener, which runs before the invalidation callback."""
        self._library_listener = listener
        if listener is not None and self._pool is not None:
            self._start_notification_check()

    def _tell_library(
        self, namespace: Optional[str], key: str, own: bool, entry: Optional[str] = None
    ) -> None:
        """Pass a notification to the library listener, logging an error it raises."""
        listener = self._library_listener
        if listener is None:
            return
        try:
            listener(namespace, key, own, entry)
        except Exception:
            logger.error(
                f"PostgresBackend could not pass the notification ({namespace!r}, {key!r}) "
                f"to persistence",
                exc_info=True,
            )

    def _on_notify(
        self,
        conn: asyncpg.Connection,
        pid: int,
        channel: str,
        payload: str,
    ) -> None:
        """Async-listener callback invoked by asyncpg on each NOTIFY.

        Parses the JSON payload and forwards ``(namespace, key)`` to the
        registered consumer callback. A test notification resolves its own
        check and goes no further. Malformed payloads are logged and
        dropped, and so is an error the callback raises: neither reaches
        asyncpg's listener machinery.
        """
        try:
            data = json.loads(payload)
            check = data.get("check")
            namespace = data.get("namespace", "")
            key = data.get("key", "")
            origin = data.get("origin")
            entry = data.get("entry")
        except (json.JSONDecodeError, AttributeError, TypeError) as exc:
            logger.warning(f"PostgresBackend dropped malformed invalidation payload: {exc}")
            return
        if check is not None:
            heard = self._checks.get(check) if isinstance(check, str) else None
            if heard is not None and not heard.done():
                heard.set_result(True)
            return
        self._tell_library(
            namespace, key, origin == self._origin, entry if isinstance(entry, str) else None
        )
        callback = self._invalidation_callback
        if callback is None:
            return
        name = getattr(callback, "__qualname__", repr(callback))
        try:
            result = callback(namespace, key)
        except Exception:
            logger.error(
                f"PostgresBackend invalidation callback {name} raised on "
                f"({namespace!r}, {key!r})",
                exc_info=True,
            )
            return
        if inspect.isawaitable(result):
            task = self._spawn(result)
            task.add_done_callback(lambda done: self._report_callback(done, name, namespace, key))

    @staticmethod
    def _report_callback(task: asyncio.Task, name: str, namespace: Any, key: Any) -> None:
        """Log an error an async invalidation callback ended with."""
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.error(
                f"PostgresBackend invalidation callback {name} raised on "
                f"({namespace!r}, {key!r})",
                exc_info=error,
            )

    async def _listener_answers(self, conn: asyncpg.Connection) -> bool:
        """Whether the listening connection answers a query within the ping bound.

        ``is_closed()`` reads a local flag, so a connection whose network path
        went quiet without a reset reads as open while no notification reaches
        it. The query also keeps a NAT or load balancer from dropping the
        connection as idle.
        """
        try:
            await _bounded_wait(conn.fetchval("SELECT 1"), _LISTENER_PING_SECONDS)
        except (
            asyncio.TimeoutError,
            asyncpg.PostgresError,
            asyncpg.InterfaceError,
            OSError,
        ) as exc:
            logger.info(
                f"PostgresBackend listener did not answer a health check ({exc!r}); reconnecting"
            )
            return False
        except Exception:
            # asyncpg raises others (InternalClientError, ProtocolError); a
            # connection that cannot run a query is not listening either.
            logger.warning(
                "PostgresBackend listener health check raised; reconnecting", exc_info=True
            )
            return False
        return True

    async def _listen_loop(self) -> None:
        """Maintain the listener connection across drops.

        On reconnect, re-issues ``LISTEN`` via ``add_listener``. The race
        rule from ``postgresql.org/docs/current/sql-listen.html`` (first
        commit LISTEN, then inspect database state) holds at startup. After
        the brief drop/reconnect window, missed invalidations show as cache
        misses on the next read; the rehydrate path remains the source of
        truth.
        """
        while not self._closing:
            try:
                if self._listen_conn is None or self._listen_conn.is_closed():
                    # Through a local, so a close() cancelling the connect or
                    # add_listener cannot orphan the new connection: it moves to
                    # ``self._listen_conn`` only once add_listener returns, and
                    # any exception closes it first.
                    new_conn = None
                    try:
                        new_conn = await asyncpg.connect(self._listen_dsn)
                        await new_conn.add_listener(self._channel, self._on_notify)
                        self._listen_conn = new_conn
                        new_conn = None
                        logger.info("PostgresBackend listener reconnected")
                        self._tell_library(None, "", False)
                    except GeneratorExit:
                        raise
                    except BaseException:
                        # Terminated, not closed: it never finished LISTEN, so
                        # nothing is lost, and a close would wait on a quiet path.
                        if new_conn is not None:
                            new_conn.terminate()
                        raise
                await asyncio.sleep(self.listener_poll_seconds)
                # After the sleep, so a connection just opened is not checked
                # at once; a terminated one reconnects at the top of the loop.
                conn = self._listen_conn
                if conn is not None and not conn.is_closed():
                    if not await self._listener_answers(conn):
                        conn.terminate()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    f"PostgresBackend listener error: {exc}; "
                    f"retrying in {self.listener_retry_seconds}s"
                )
                await asyncio.sleep(self.listener_retry_seconds)


# // ========================================( Helpers )======================================== // #


def _parse_command_tag_count(tag: str) -> int:
    """Parse asyncpg's ``execute()`` return string into a row count.

    asyncpg returns SQL command tags like ``DELETE 3``, ``UPDATE 1``,
    ``INSERT 0 5``. The integer count is the last whitespace-separated
    token. Returns 0 when the tag has no numeric tail.
    """
    if not tag:
        return 0
    parts = tag.split()
    if not parts:
        return 0
    try:
        return int(parts[-1])
    except ValueError:
        return 0


# // ========================================( Transaction helper )======================================== // #


class _PostgresTransaction:
    """PostgreSQL transaction context. Outermost entries acquire a pool
    connection and start an asyncpg transaction; nested entries reuse
    the outer connection and create savepoints natively (asyncpg's
    ``Connection.transaction()`` supports nesting via savepoints).

    Concurrent transactions in different asyncio Tasks isolate
    correctly: each Task that constructs its own ``backend.transaction()``
    acquires its own pool connection, and raw SQL on another backend runs
    outside this one.

    A task started inside the block copies its context, so its raw SQL runs
    as part of the block while the block is open, one statement at a time
    (asyncpg refuses a second operation on a connection already in use), and
    on a pool connection of its own from the moment the block's body ends,
    while its commit is still running. It cannot open a transaction of its
    own while the block is open.

    When ``close()`` cuts the block off, nothing it wrote is committed, and
    its next statement or its exit raises ``RuntimeError`` saying so.
    """

    def __init__(self, backend: "PostgresBackend") -> None:
        self._backend = backend
        self._conn: Optional[asyncpg.Connection] = None
        self._txn: Optional[Any] = None
        self._token: Optional[Any] = None
        self._pool_acquire: Optional[Any] = None
        # The pool the connection came from; close() and a reopen replace it.
        self._pool: Optional[asyncpg.Pool] = None
        self._is_outermost: bool = False
        self._active: bool = False
        self._task: Optional[asyncio.Task] = None

    async def __aenter__(self) -> "_PostgresTransaction":
        backend = self._backend
        existing = backend._txn_conn()
        task = asyncio.current_task()
        if existing is not None:
            outer = _CURRENT_TXN.get()[id(backend)]
            if outer._task is not task:
                # A savepoint on another task's transaction commits with it,
                # and its release fails once that transaction has given its
                # connection back to the pool.
                raise RuntimeError(
                    "A task spawned inside a PostgresBackend transaction cannot open one "
                    "of its own while the outer one is open. Open it after the outer "
                    "transaction ends, or run its statements as part of the outer one."
                )
            self._conn = existing
            self._pool = outer._pool
            self._is_outermost = False
        else:
            pool = backend._pool_or_raise()
            self._pool_acquire = pool.acquire()
            self._conn = await self._pool_acquire.__aenter__()
            self._pool = pool
            self._is_outermost = True
            self._task = task
            self._active = True
            self._token = _CURRENT_TXN.set({**_CURRENT_TXN.get(), id(backend): self})
        try:
            self._txn = self._conn.transaction()
            await self._txn.__aenter__()
        except GeneratorExit:
            raise
        except BaseException:
            # A cancel during BEGIN included: the pool connection goes back.
            if self._is_outermost:
                self._active = False
                if self._pool_acquire is not None:
                    await self._pool_acquire.__aexit__(None, None, None)
                self._reset_marker()
            raise
        return self

    async def __aexit__(
        self,
        exc_type: Optional[type],
        exc_val: Optional[BaseException],
        exc_tb: Optional[Any],
    ) -> None:
        if self._is_outermost:
            # A task started inside the block still holds this transaction in
            # its copied context; from here on it uses a connection of its own.
            self._active = False
        if self._backend._pool is not self._pool:
            # close() cut this transaction off and terminated its connection,
            # so there is nothing to commit to or give back to the pool.
            if self._is_outermost:
                self._reset_marker()
            if exc_type is None:
                raise RuntimeError(
                    "PostgresBackend closed while this transaction was open; nothing it "
                    "wrote was committed."
                )
            return
        try:
            if self._txn is not None:
                await self._txn.__aexit__(exc_type, exc_val, exc_tb)
        finally:
            if _destroyed():
                raise
            if self._is_outermost:
                try:
                    if self._pool_acquire is not None:
                        await self._pool_acquire.__aexit__(exc_type, exc_val, exc_tb)
                finally:
                    if _destroyed():
                        raise
                    self._reset_marker()

    def _reset_marker(self) -> None:
        if self._token is None:
            return
        _reset_var(_CURRENT_TXN, self._token)
