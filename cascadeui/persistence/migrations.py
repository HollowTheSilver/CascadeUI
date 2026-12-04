"""Schema migration registries and runner for the persistence layer.

Two registries cover the two migration surfaces:

- :data:`_MIGRATORS` -- library-owned schema migrators keyed by
  ``(table_name, from_version)``. Run automatically during
  :meth:`PersistenceMiddleware.initialize`.
- :data:`_KWARGS_MIGRATORS` -- user-defined migrators for
  PersistentView ``init_kwargs`` blobs, keyed by
  ``(view_class_qualname, from_version)``. Run lazily during
  registry rehydrate.

Migrators register via :func:`register_migrator` and
:func:`register_kwargs_migrator` decorators. The library's own
migrators live at the bottom of this module, so importing it
registers them before :meth:`PersistenceManager.apply_migrations`
looks any of them up.
"""

from typing import TYPE_CHECKING, Any, Awaitable, Callable, Optional, Union

from ..utils.guards import _require_int
from .protocols import Capability
from .schema import (
    CURRENT_SCHEMA_VERSIONS,
    LEGACY_TABLE_RENAMES,
    MIGRATED_TABLES,
    TABLE_PERSISTENT_VIEWS,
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
            f"Table {table!r} was renamed to {current!r}; key the migrator "
            f"on the current name -- one keyed on {table!r} is never looked up."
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
    and the library registers ``("cascadeui_persistent_views", 1)`` itself.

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
    runs the migrator during rehydrate before calling the view's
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
                f"Kwargs migrator already registered for " f"{view_class_qualname} v{from_version}"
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
