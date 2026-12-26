"""Schema migration registries and runner for the persistence layer.

Two registries cover the two migration surfaces:

- :data:`_MIGRATORS` -- library-owned schema migrators keyed by
  ``(table_name, from_version)``. Run automatically during
  :meth:`PersistenceMiddleware.initialize`.
- :data:`_KWARGS_MIGRATORS` -- user-defined migrators for
  PersistentView ``init_kwargs`` blobs, keyed by
  ``(view_class_qualname, from_version)``. Run for a row when its view
  is restored.

Migrators register via :func:`register_migrator` and
:func:`register_kwargs_migrator` decorators. The library's own
migrators live at the bottom of this module, so importing it
registers them before :meth:`PersistenceManager.apply_migrations`
looks any of them up.
"""

import json
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Optional, Union

from ..exceptions import PersistenceSchemaError
from ..utils.guards import _require_int
from ._slot_rows import _rowless
from .protocols import Capability
from .schema import (
    CURRENT_SCHEMA_VERSIONS,
    DDL_APPLICATION_SLOTS,
    DDL_APPLICATION_SLOTS_INDEX,
    LEGACY_TABLE_RENAMES,
    MIGRATED_TABLES,
    SLOT_BASE_KEY,
    SLOT_KEY_COLUMNS,
    TABLE_APPLICATION_SLOTS,
    TABLE_PERSISTENT_VIEWS,
    apply_table_prefix,
)

# // ========================================( Modules )======================================== // #


if TYPE_CHECKING:
    from .protocols import PersistenceBackend


# // ========================================( Type aliases )======================================== // #


# A schema migrator moves one table from version N to N+1. Row rewrites work on
# any RELATIONAL backend; DDL goes through RAW_SQL and returns early on OPEN_ROWS,
# never on RAW_SQL's absence (see _persistent_views_1_to_2). One with several
# statements groups them in one transaction(): the version is recorded only after
# it returns, so one that fails partway is re-run against whatever it left.
Migrator = Callable[["PersistenceBackend"], Optional[Awaitable[None]]]


# A kwargs migrator rewrites a single PersistentView's stored
# init_kwargs dict from version N to version N+1. Pure function of
# the kwargs payload: no backend access needed. Either kind may be
# a plain def or an async def.
KwargsMigrator = Callable[[dict[str, Any]], Union[dict[str, Any], Awaitable[dict[str, Any]]]]


# // ========================================( Registries )======================================== // #


# Library-owned schema migrators. Key: (table_name, from_version).
# Value: callable that takes a backend and upgrades the table
# from from_version to from_version + 1.
_MIGRATORS: dict[tuple[str, int], Migrator] = {}


# User-defined init_kwargs migrators. Key: (view_class_qualname,
# from_version). Value: callable that takes the stored kwargs
# dict and returns the upgraded dict.
_KWARGS_MIGRATORS: dict[tuple[str, int], KwargsMigrator] = {}


# Old table name -> current name, for the registration guard below. A
# migrator keyed on a pre-rename name would never match a lookup: the
# pending step raises "No migrator registered" naming only the current
# table, with nothing pointing at the stale key as the cause.
_RENAMED_TABLES: dict[str, str] = {
    legacy.old_name: current for current, legacy in LEGACY_TABLE_RENAMES.items()
}


# // ========================================( Registration decorators )======================================== // #


def _check_migrator(owner: str, fn: Any, call: str) -> None:
    """Refuse a migrator that cannot be called with ``call``.

    A migrator runs at a later start, or once per restored row, so a wrong one
    would fail there, long after the line that registered it.
    """
    from ..state.store import _check_store_callable

    _check_store_callable(owner, fn, 1, call)


def _check_schema_step(owner: str, table: Any, from_version: Any) -> None:
    """Refuse a schema step that :meth:`PersistenceManager.apply_migrations` never takes.

    The migration walks only :data:`MIGRATED_TABLES`, one step at a time from the
    stored version (1 or more) up to the table's current version (in
    :data:`CURRENT_SCHEMA_VERSIONS`), so a step outside that range would be
    accepted and never run.
    """
    if not isinstance(table, str):
        raise TypeError(f"{owner}: table must be a str, got {type(table).__name__}.")
    current = _RENAMED_TABLES.get(table)
    if current is not None:
        raise ValueError(
            f"Table {table!r} was renamed to {current!r}, so a migrator keyed on "
            f"{table!r} would never run.\n"
            f"  Fix: key the migrator on {current!r}."
        )
    if not isinstance(from_version, int) or isinstance(from_version, bool):
        raise TypeError(f"{owner}: from_version must be an int, got {type(from_version).__name__}.")
    fix = (
        "\n  Fix: schema migrators move the library's own tables to the version a release "
        "expects, and the library registers the ones it needs. To change what a panel "
        "stores, use register_kwargs_migrator()."
    )
    if table not in MIGRATED_TABLES:
        raise ValueError(
            f"{owner} would never run: only {' and '.join(MIGRATED_TABLES)} are migrated, "
            f"and a table of your own is yours to create and change.{fix}"
        )
    latest = CURRENT_SCHEMA_VERSIONS[table]
    if latest == 1:
        raise ValueError(
            f"{owner} would never run: {table} is at version 1 in this release, its first, "
            f"so no step runs.{fix}"
        )
    if not 1 <= from_version < latest:
        span = "1" if latest == 2 else f"1 to {latest - 1}"
        raise ValueError(
            f"{owner} would never run: {table} is at version {latest} in this release, "
            f"so a step runs only from version {span}.{fix}"
        )


def _check_kwargs_step(owner: str, view_class_qualname: Any, from_version: Any) -> None:
    """Refuse a kwargs step no saved row can look up.

    The restore looks a migrator up by the row's ``view_class`` text and its
    ``kwargs_schema_version``, a positive int, so any other key is never found.
    """
    if not isinstance(view_class_qualname, str):
        raise TypeError(
            f"{owner}: view_class_qualname must be a str, the view_class a saved row "
            f"names, got {type(view_class_qualname).__name__}."
        )
    if not view_class_qualname:
        raise ValueError(f"{owner}: view_class_qualname is empty, so no saved row names it.")
    _require_int(
        from_version,
        f"{owner}: from_version must be an int of 1 or more, the kwargs_schema_version "
        f"a saved row carries, got {from_version!r}.",
        minimum=1,
    )


def register_migrator(table: str, from_version: int) -> Callable[[Migrator], Migrator]:
    """Register a library schema migrator for ``table``.

    The migrator runs when on-disk ``schema_version == from_version``
    and the library's current version is higher. Migrators are called
    in sequence (``from_version=N`` then ``from_version=N+1``, etc.)
    until the on-disk version matches current.

    Schema migrators move the library's own tables, and the library
    registers the ones a release needs. A step the migration never takes
    raises ``ValueError`` naming why: a table other than
    ``cascadeui_persistent_views`` and ``cascadeui_application_slots``, or
    a ``from_version`` outside 1 to one below the table's current version (in
    :data:`CURRENT_SCHEMA_VERSIONS`). A ``from_version`` that is not an ``int``
    raises ``TypeError``.
    A change to what a panel stores goes through
    :func:`register_kwargs_migrator`.

    The row API resolves a namespace to its table, so ``row_select`` and
    ``row_upsert`` need nothing extra. Raw SQL names its own table, and the
    logical name is not the physical one under a ``table_prefix``: resolve
    it through :func:`physical_table` first, or the statement runs against
    the unprefixed table, which on a prefixed deployment is either absent
    or a consumer's own.

    The pre-rename table names (``persistent_views``,
    ``application_slots``) are refused with a ``ValueError`` naming the
    current name; a migrator keyed on one would never be looked up. A
    ``(table, from_version)`` already registered raises ``ValueError`` too,
    and the library registers ``("cascadeui_persistent_views", 1)`` and
    ``("cascadeui_application_slots", 1)`` itself.

    A migrator that changes columns should return early on a backend
    declaring ``Capability.OPEN_ROWS``, and one with several statements
    should group them in one ``transaction()``: the new version is recorded
    only after it returns, so one that fails partway is re-run against
    whatever it left.

    The migrator may be a plain ``def`` or an ``async def``; one that is not
    callable, or cannot be called with ``(backend)``, raises ``TypeError``
    here rather than at the next start.

    The shape of a step, as the library writes its own::

        @register_migrator("cascadeui_persistent_views", 1)
        async def _persistent_views_1_to_2(backend):
            if Capability.OPEN_ROWS in backend.capabilities:
                return
            table = physical_table(backend, "cascadeui_persistent_views")
            async with backend.transaction():
                await backend.execute(f"ALTER TABLE {table} ADD COLUMN ...")
    """

    def decorator(fn: Migrator) -> Migrator:
        owner = f"register_migrator({table!r}, {from_version!r})"
        _check_migrator(owner, fn, "(backend)")
        _check_schema_step(owner, table, from_version)
        key = (table, from_version)
        if key in _MIGRATORS:
            raise ValueError(f"Migrator already registered for {table} v{from_version}")
        _MIGRATORS[key] = fn
        return fn

    return decorator


def register_kwargs_migrator(
    view_class_qualname: str, from_version: int
) -> Callable[[KwargsMigrator], KwargsMigrator]:
    """Register a user migrator for a PersistentView's ``init_kwargs``.

    When a restored row's ``kwargs_schema_version`` is less than the
    current version AND a matching migrator is registered, the library
    runs the migrator when it restores the view, before calling its
    ``__init__``. Missing migrator: the row is logged at WARNING and
    skipped for re-attachment (leaving the row on disk for later
    recovery).

    ``view_class_qualname`` must match the stored ``view_class`` column
    exactly -- typically ``f"{module}.{cls.__qualname__}"``.

    The migrator may be a plain ``def`` or an ``async def`` returning the new
    dict; one that is not callable, or cannot be called with ``(kwargs)``,
    raises ``TypeError`` here rather than failing every row it would migrate.
    A ``view_class_qualname`` that is not a ``str``, or a ``from_version``
    that is not an ``int``, raises ``TypeError``; an empty name or a
    ``from_version`` below 1 raises ``ValueError``. No saved row would ever
    find such a migrator.

    Example::

        @register_kwargs_migrator("mybot.views.TicketPanel", from_version=1)
        async def migrate_ticket_panel_1_to_2(kwargs):
            # Rename a kwarg that was renamed in __init__
            kwargs["channel_id"] = kwargs.pop("target_channel_id")
            return kwargs
    """

    def decorator(fn: KwargsMigrator) -> KwargsMigrator:
        owner = f"register_kwargs_migrator({view_class_qualname!r}, {from_version!r})"
        _check_migrator(owner, fn, "(kwargs)")
        _check_kwargs_step(owner, view_class_qualname, from_version)
        key = (view_class_qualname, from_version)
        if key in _KWARGS_MIGRATORS:
            raise ValueError(
                f"Kwargs migrator already registered for {view_class_qualname} v{from_version}"
            )
        _KWARGS_MIGRATORS[key] = fn
        return fn

    return decorator


# // ========================================( Lookup helpers )======================================== // #


def get_schema_migrator(table: str, from_version: int) -> Migrator | None:
    """Return the registered schema migrator for a table+version, or
    ``None`` if no migrator handles that step."""
    return _MIGRATORS.get((table, from_version))


def get_kwargs_migrator(view_class_qualname: str, from_version: int) -> KwargsMigrator | None:
    """Return the registered kwargs migrator for a view class+version,
    or ``None`` if no migrator handles that step."""
    return _KWARGS_MIGRATORS.get((view_class_qualname, from_version))


# // ========================================( Library migrators )======================================== // #


def physical_table(backend: Any, table: str) -> str:
    """Resolve a logical table name to the one this backend actually reads.

    Migrators are keyed and versioned by the logical name, and issue their
    SQL through the raw surface, which does no prefixing of its own. A
    backend configured with ``table_prefix`` therefore has to be asked, or
    the statement runs against the unprefixed name: absent on that database,
    or worse, a consumer's own table of the same name, which is exactly what
    the prefix was set to stay away from.
    """
    return f"{getattr(backend, 'table_prefix', '')}{table}"


@register_migrator(TABLE_PERSISTENT_VIEWS, 1)
async def _persistent_views_1_to_2(backend: Any) -> None:
    """Add ``first_unreachable_at`` to the registry table.

    A row the reattach pass cannot fetch is kept rather than pruned,
    because a permission blip at boot must not delete a live panel. The
    stamp is what lets an operator tell a blip from a channel the bot
    will never see again, so the column is nullable with no default:
    ``NULL`` means reachable, or never yet observed otherwise.

    Open-row backends need no DDL: a key that was never written already
    reads as ``NULL``, which is exactly what the nullable column means.
    """
    # apply_migrations rejects a backend declaring neither OPEN_ROWS nor
    # RAW_SQL before this runs, so falling through the skip means the
    # raw-SQL surface exists.
    if Capability.OPEN_ROWS in backend.capabilities:
        return

    # The version is recorded after this returns, so a crash in between re-runs
    # it, and SQLite has no ADD COLUMN IF NOT EXISTS: the probe makes the re-run
    # a no-op. Broad, for the driver's vendor type; any other failure resurfaces
    # on the ALTER below.
    table = physical_table(backend, TABLE_PERSISTENT_VIEWS)
    try:
        await backend.fetch(f"SELECT first_unreachable_at FROM {table} LIMIT 1")
        return
    except Exception:
        pass

    # Two processes booting together can both pass the probe; on PostgreSQL IF
    # NOT EXISTS keeps the loser of the ALTER from failing its startup. SQLite
    # has no such clause, and a single-file database makes the race rarer; other
    # engines get the plain statement too.
    guard = "IF NOT EXISTS " if backend.placeholder_style == "numeric" else ""
    await backend.execute(f"ALTER TABLE {table} ADD COLUMN {guard}first_unreachable_at BIGINT")


# The engine a raw-SQL backend speaks, by a statement only that engine answers.
# placeholder_style picks the probe; alone it would send SQLite's table rebuild
# to any engine that also binds with "?".
_ENGINE_PROBES: dict[str, tuple[str, str]] = {
    "qmark": ("sqlite", "SELECT sqlite_version() AS version"),
    "numeric": ("postgres", "SELECT 1 AS present FROM pg_catalog.pg_class LIMIT 1"),
}


async def _sql_engine(backend: Any) -> Optional[str]:
    """Return ``"sqlite"`` or ``"postgres"`` for a backend on that engine, else ``None``."""
    engine, probe = _ENGINE_PROBES.get(getattr(backend, "placeholder_style", None), (None, None))
    if probe is None:
        return None
    try:
        await backend.fetch_one(probe)
    except Exception:
        return None
    return engine


# The table's primary-key constraint and its columns in key order. Looked up
# through the table's own relation: a table renamed from application_slots can
# keep application_slots_pkey, and PostgreSQL shortens a name past 63 bytes.
_PG_PRIMARY_KEY_SQL = (
    "SELECT c.conname AS conname, ARRAY("
    "SELECT a.attname::text FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord) "
    "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum "
    "ORDER BY k.ord) AS columns "
    "FROM pg_constraint c "
    "JOIN pg_class t ON t.oid = c.conrelid "
    "JOIN pg_namespace n ON n.oid = t.relnamespace "
    "WHERE c.contype = 'p' AND t.relname = $1 AND n.nspname = current_schema()"
)


async def _key_slots_sqlite(backend: Any, table: str) -> None:
    """Rebuild the slots table under its two-column key. SQLite cannot alter a primary key."""
    prefix = getattr(backend, "table_prefix", "")
    staging = f"{table}_rebuild"
    create = apply_table_prefix(DDL_APPLICATION_SLOTS, prefix).replace(
        f"IF NOT EXISTS {table}", staging, 1
    )
    async with backend.transaction():
        # A write before the first read takes the write lock, so a second start
        # waits here and then reads the finished table. A start that read first
        # could no longer write once this transaction committed.
        await backend.execute(f"UPDATE {table} SET slot_name = slot_name WHERE 0")
        columns = await backend.fetch("SELECT name FROM pragma_table_info(?)", table)
        if any(column["name"] == SLOT_KEY_COLUMNS[1] for column in columns):
            return
        await backend.execute(create)
        await backend.execute(
            f"INSERT INTO {staging} "
            f"(slot_name, slot_key, payload, schema_version, updated_at, expires_at) "
            f"SELECT slot_name, '{SLOT_BASE_KEY}', payload, schema_version, updated_at, "
            f"expires_at FROM {table}"
        )
        # The table's index drops with it.
        await backend.execute(f"DROP TABLE {table}")
        await backend.execute(f"ALTER TABLE {staging} RENAME TO {table}")
        await backend.execute(apply_table_prefix(DDL_APPLICATION_SLOTS_INDEX, prefix))


async def _key_slots_postgres(backend: Any, table: str) -> None:
    """Add ``slot_key`` to the slots table and move its primary key to both columns."""
    async with backend.transaction():
        # Conflicts with itself and with ALTER TABLE, not with reads: a second
        # start waits here and then reads the key this one left. A role holding
        # UPDATE on the table may take it, so a re-run needs no ownership.
        await backend.execute(f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE")
        key = await backend.fetch_one(_PG_PRIMARY_KEY_SQL, table)
        if key is not None and tuple(key["columns"]) == SLOT_KEY_COLUMNS:
            return
        await backend.execute(
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS slot_key TEXT NOT NULL "
            f"DEFAULT '{SLOT_BASE_KEY}'"
        )
        drop = ""
        if key is not None:
            # The name is catalog data, quoted the way the backends quote identifiers.
            quoted = '"' + key["conname"].replace('"', '""') + '"'
            drop = f"DROP CONSTRAINT {quoted}, "
        await backend.execute(f"ALTER TABLE {table} {drop}ADD PRIMARY KEY (slot_name, slot_key)")


async def _key_open_slot_rows(backend: Any) -> None:
    """Give every stored slot row the base ``slot_key``.

    An open-row backend has no column to add, but a row stored without the
    key matches no write made under both key columns, which would add a
    second row for its slot.
    """
    for row in await backend.row_select(TABLE_APPLICATION_SLOTS):
        if row.get(SLOT_KEY_COLUMNS[1]) is None:
            await backend.row_upsert(
                TABLE_APPLICATION_SLOTS,
                {**row, SLOT_KEY_COLUMNS[1]: SLOT_BASE_KEY},
                [SLOT_KEY_COLUMNS[0]],
            )


# The schema_version a split writes on each row it touches. Always 2, not the
# current version: a split leaves the rows in version 2's layout.
_SPLIT_ROW_VERSION = 2


def _split_entries(payload: Any) -> Optional[tuple[str, list]]:
    """A slot payload stored whole, as its base payload and ``(key, entry JSON)`` pairs.

    ``None`` for a payload that holds no dict, or only entries the base row
    keeps, which is already stored as a base row alone.
    """
    try:
        value = json.loads(payload)
    except (TypeError, ValueError):
        # Left for the start to refuse, naming the slot.
        return None
    if not isinstance(value, dict):
        return None
    base = {key: value[key] for key in _rowless(value)}
    entries = [(key, json.dumps(entry)) for key, entry in value.items() if key not in base]
    return (json.dumps(base), entries) if entries else None


async def _split_slots_sql(backend: Any, table: str, engine: str) -> None:
    """Store each slot holding a dict as its base row and one row per key, on SQLite or PostgreSQL.

    One transaction under the table's lock, taken before the first read, so
    a second start waits and then finds every slot split. A key row already
    present is kept: it was written since the slot was stored whole.
    """

    def mark(n: int) -> str:
        return "?" if engine == "sqlite" else f"${n}"

    async with backend.transaction():
        if engine == "sqlite":
            await backend.execute(f"UPDATE {table} SET slot_name = slot_name WHERE 0")
        else:
            await backend.execute(f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE")
        bases = await backend.fetch(
            f"SELECT slot_name, payload, updated_at FROM {table} WHERE slot_key = {mark(1)}",
            SLOT_BASE_KEY,
        )
        for row in bases:
            split = _split_entries(row["payload"])
            if split is None:
                continue
            base, entries = split
            await backend.execute(
                f"UPDATE {table} SET payload = {mark(1)}, schema_version = {mark(2)} "
                f"WHERE slot_name = {mark(3)} AND slot_key = {mark(4)}",
                base,
                _SPLIT_ROW_VERSION,
                row["slot_name"],
                SLOT_BASE_KEY,
            )
            await backend.executemany(
                f"INSERT INTO {table} "
                f"(slot_name, slot_key, payload, schema_version, updated_at, expires_at) "
                f"VALUES ({mark(1)}, {mark(2)}, {mark(3)}, {mark(4)}, {mark(5)}, NULL) "
                f"ON CONFLICT (slot_name, slot_key) DO NOTHING",
                [
                    (row["slot_name"], key, entry, _SPLIT_ROW_VERSION, row["updated_at"])
                    for key, entry in entries
                ],
            )


async def split_slot_rows(backend: Any) -> None:
    """Store each slot holding a dict as its base row and one row per key, through the row API.

    The row API has no lock to take; the library's own open-row backend serves
    one process. The base row, which holds the whole slot until then, is written
    last: a start cut off part way finds it whole and splits it again.
    """
    key_columns = list(SLOT_KEY_COLUMNS)
    stored = await backend.row_select(TABLE_APPLICATION_SLOTS)
    if any(row.get(SLOT_KEY_COLUMNS[1]) is None for row in stored):
        # Beside a base row written later, it would be a second copy of its slot.
        raise _slot_keys_refusal(backend, physical_table(backend, TABLE_APPLICATION_SLOTS))
    for row in stored:
        if row[SLOT_KEY_COLUMNS[1]] != SLOT_BASE_KEY:
            continue
        split = _split_entries(row["payload"])
        if split is None:
            continue
        base, entries = split
        name = row["slot_name"]
        present = {other[SLOT_KEY_COLUMNS[1]] for other in stored if other["slot_name"] == name}
        rows = [
            {
                **row,
                SLOT_KEY_COLUMNS[1]: key,
                "payload": entry,
                "schema_version": _SPLIT_ROW_VERSION,
                "expires_at": None,
            }
            for key, entry in entries
            if key not in present
        ]
        rows.append({**row, "payload": base, "schema_version": _SPLIT_ROW_VERSION})
        upsert_many = getattr(backend, "row_upsert_many", None)
        if upsert_many is not None:
            await upsert_many(TABLE_APPLICATION_SLOTS, rows, key_columns)
        else:
            for each in rows:
                await backend.row_upsert(TABLE_APPLICATION_SLOTS, each, key_columns)


# The slot check_slot_keys() writes and removes.
_CHECKED_SLOT = "cascadeui:two rows of one slot"


def _slot_keys_refusal(
    backend: Any, table: str, cause: Optional[Exception] = None
) -> PersistenceSchemaError:
    """The error for a backend that does not keep a row per ``(slot_name, slot_key)``.

    ``cause`` is what it raised, named in the first sentence: it may be no more
    than a database that is down.
    """
    raised = "" if cause is None else f" (it raised {type(cause).__name__}: {cause})"
    return PersistenceSchemaError(
        f"{type(backend).__name__} did not keep two rows of {table} with one slot_name "
        f"and different slot_key values{raised}, and version 2 of that table stores a saved slot "
        f"as a row per entry. The library changes the table itself only through raw SQL "
        f"on SQLite or PostgreSQL.\n"
        f"  Fix: key {table} by (slot_name, slot_key). In fixed columns, add a text column "
        f"slot_key that is never NULL and defaults to '' (every existing row takes ''), and "
        f"make (slot_name, slot_key) the primary key in place of slot_name. Where rows are "
        f"open mappings, file a row under every column row_upsert() gets in key_columns, "
        f"not the first alone. The next start finds the key and records version 2."
    )


async def check_slot_keys(backend: Any) -> None:
    """Refuse a backend that keeps one row per slot, before any slot is stored as several.

    Two small rows of one slot are written, read back, and deleted. Kept as one,
    every saved slot would shrink to its last entry, with nothing raised.
    """
    key_columns = list(SLOT_KEY_COLUMNS)
    name = {SLOT_KEY_COLUMNS[0]: _CHECKED_SLOT}
    common = {**name, "schema_version": 2, "updated_at": 0, "expires_at": None}
    keys = (SLOT_BASE_KEY, "entry")
    found, cause = set(), None
    try:
        for key in keys:
            row = {**common, SLOT_KEY_COLUMNS[1]: key, "payload": "{}"}
            await backend.row_upsert(TABLE_APPLICATION_SLOTS, row, key_columns)
        stored = await backend.row_select(TABLE_APPLICATION_SLOTS, dict(name))
        found = {row.get(SLOT_KEY_COLUMNS[1]) for row in stored}
    except Exception as exc:
        # Broad, for the driver's own error on a column the table lacks.
        cause = exc
    try:
        await backend.row_delete(TABLE_APPLICATION_SLOTS, dict(name))
    except Exception as exc:
        cause = cause or exc
    if found != set(keys):
        table = physical_table(backend, TABLE_APPLICATION_SLOTS)
        raise _slot_keys_refusal(backend, table, cause) from cause


@register_migrator(TABLE_APPLICATION_SLOTS, 1)
async def _application_slots_1_to_2(backend: Any) -> None:
    """Key the slots table by ``(slot_name, slot_key)``.

    Every existing row becomes its slot's base row, ``slot_key = ''``. SQLite
    gets a table rebuild and PostgreSQL an ``ALTER``, each in one transaction
    and a no-op against a table that already has the key. An open-row backend
    has its stored rows given the base key through the row API. Each slot
    holding a dict is then split into its base row and one row per key, so
    two processes changing different keys write different rows.

    The library alters only the two engines its own backends run on. A
    backend on any other engine with fixed columns raises
    :class:`~cascadeui.exceptions.PersistenceSchemaError` naming the column
    and the key to add, until its table has the ``slot_key`` column.
    """
    if Capability.OPEN_ROWS in backend.capabilities:
        await _key_open_slot_rows(backend)
        await split_slot_rows(backend)
        return

    table = physical_table(backend, TABLE_APPLICATION_SLOTS)
    engine = await _sql_engine(backend)
    if engine == "sqlite":
        await _key_slots_sqlite(backend, table)
        await _split_slots_sql(backend, table, engine)
        return
    if engine == "postgres":
        await _key_slots_postgres(backend, table)
        await _split_slots_sql(backend, table, engine)
        return

    # The backend's author keyed the table, so its rows move through the row API.
    await check_slot_keys(backend)
    await split_slot_rows(backend)
