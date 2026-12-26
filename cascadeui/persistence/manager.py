"""Persistence coordinator for the two-namespace architecture.

:class:`PersistenceManager` owns the lifecycle of every configured
backend and coordinates the two namespaces (registry, application
slots) against the store. The manager is constructed by
:class:`~cascadeui.state.middleware.PersistenceMiddleware` from the
two namespace configs and a store reference; callers interact with
the manager for explicit prunes, slot-policy registration, and
shutdown.

When any registered :class:`SlotPolicy` carries ``ttl_days``, the
manager starts a daily background TTL sweeper during
:meth:`PersistenceMiddleware.initialize`. The sweeper calls
``row_delete_where_lt(TABLE_APPLICATION_SLOTS, "expires_at", now)``
once per 24 hours, so rows with ``expires_at=NULL`` (no TTL) are
never touched by contract. ``expires_at`` is an absolute wall-clock
timestamp written at write-time, so TTL does not restart across
bot restarts. :meth:`rehydrate` issues one prune pass before reading
so rows that expired while the bot was offline are dropped rather
than loaded into memory.

Lifecycle phases, driven by :meth:`PersistenceMiddleware.initialize`
when the middleware is installed via :func:`setup_middleware`:

1. :meth:`initialize_backends` -- dedup by backend identity, call
   :meth:`~PersistenceBackend.initialize` once per unique instance.
2. :meth:`apply_migrations` -- for each configured namespace, run any
   registered schema migrators to bring the table from the on-disk
   version to :data:`CURRENT_SCHEMA_VERSIONS`.
3. :meth:`rehydrate` -- blocking read from each namespace into the
   in-memory store. Returns only when the store is fully restored.
4. The restore pass (:meth:`reattach` runs it again) -- (requires ``bot``)
   walks the registry, re-fetches messages, reconstructs view instances.

Runtime surface: :meth:`prune_application`, :meth:`prune_registry`,
:meth:`register_slot_policy`, :meth:`close`. Each prune dispatches its
corresponding bookkeeping action (:data:`APPLICATION_SLOTS_PRUNED`,
:data:`REGISTRY_PRUNED`) so subscribers observe the event.
"""

# // ========================================( Modules )======================================== // #


import asyncio
import contextlib
import contextvars
import functools
import inspect
import json
import logging
import math
import time
from collections import Counter
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Optional

from ..exceptions import (
    PersistenceConfigError,
    PersistenceInitError,
    PersistenceRehydrateError,
    PersistenceSchemaError,
)
from ..state._batching import _ACTIVE_BATCHES
from ..state.actions import ActionCreators
from ..utils.deprecation import refuse_removed
from ..utils.errors import _explain
from ..utils.guards import _called_too_soon, _require_int
from ..utils.hooks import await_maybe
from ..utils.overrides import check_private_names
from ..utils.responses import DISCORD_CALL_ERRORS, _refused_by_closed_session
from ..utils.tasks import (
    _acting_for_caller,
    _bounded_wait,
    _destroyed,
    _is_own_task,
    _outside_starter,
    _stop_acting_for,
)
from ._slot_rows import _has_row, _rowless, _SlotRecord
from .config import (
    NAMESPACE_APPLICATION,
    NAMESPACE_REGISTRY,
    ApplicationPersistence,
    RegistryPersistence,
    SlotPolicy,
    _validate_capabilities,
)
from .migrations import (
    check_slot_keys,
    get_kwargs_migrator,
    get_schema_migrator,
    physical_table,
    split_slot_rows,
)
from .protocols import Capability, PersistenceBackend
from .schema import (
    CURRENT_SCHEMA_VERSIONS,
    LEGACY_TABLE_RENAMES,
    SLOT_BASE_KEY,
    SLOT_KEY_COLUMNS,
    TABLE_APPLICATION_SLOTS,
    TABLE_PERSISTENT_VIEWS,
    TABLE_SCHEMA_META,
    apply_table_prefix,
)

if TYPE_CHECKING:
    from ..state.store import StateStore

logger = logging.getLogger(__name__)


# Captured kwargs a registry row does not carry: ``persistence_key`` has its own
# column, ``theme`` and ``bot`` are live objects (``bot`` returns through
# ``on_bind``), and a persistent view refuses a ``timeout``, which a stored
# row can still carry. Stripped at write by the middleware, and at read by
# ``_reattach_one`` so the column's value is not passed twice.
_NON_PERSISTABLE_KWARGS: frozenset[str] = frozenset({"persistence_key", "theme", "bot", "timeout"})

# How long a backend's close() may take before persistence closes without it.
# It runs inside the bot's close, so a close that never returns would keep the
# bot from ever exiting. Above the built-in SQL backends' own five-second wait.
_BACKEND_CLOSE_SECONDS = 10.0

# How long a reattach() or prune_unreachable() waits for a walk already running
# before it warns. A sweep over a large backlog runs for a while legitimately.
_REGISTRY_WALK_WAIT_WARN_SECONDS = 60.0

# How long a prune reads a row back after its delete raised or was cancelled,
# and how long a walk reads back one key its prune did not report.
_READ_BACK_SECONDS = 5.0

# How long a prune holds back a cancel while its REGISTRY_PRUNED announcement
# runs, and how long close() waits for announcements still running. The rows
# are already gone from disk, so a cut announcement would leave the store
# mirror describing them and later hooks unaware.
_ANNOUNCE_HOLD_SECONDS = 5.0

# How many times prune_registry() re-reads a key whose row changed between its
# read and its delete before it gives up on that key.
_PRUNE_ATTEMPTS = 3

# How long the slot reload waits before reading again after a read failed.
_RELOAD_RETRY_SECONDS = 5.0

# Entries of one slot waiting to be read again are read with a select each up
# to the larger of these, and past it as the whole slot in one select. Measured
# on PostgreSQL 16: a select of one row takes about 0.4 ms, and a whole slot
# about 0.008 ms an entry, so one select each wins up to one entry in 50.
_ENTRY_READS_MAX = 32
_ENTRY_READS_SHARE = 50

# The hooks register_hook() takes: how many arguments the middleware passes
# each, and the call its error message names.
_HOOK_CALLS = {
    "on_flush": (3, "(namespace, upsert_count, delete_count)"),
    "on_error": (2, "(namespace, exc)"),
}


class _PruneCaller:
    """A library walk's prune in progress, as prune_registry() sees it.

    Both walks (a reattach pass and the unreachable sweep) prune through that
    public method so a subclass override still sees them. A prune call is the
    walk's only while the walk's call runs and only when every key it names is
    one of the walk's. Such a call carries the walk's ``source`` and, when it
    names none, its ``reason``; deletes each row only while it still names the
    message the walk verified (``rows``); and records what it reports deleted
    in ``deleted``, unless it is still finishing after the walk's call
    returned. The walk also records each row its read-back finds gone, so a
    reattach pass cut off later still lists it as removed. ``task`` is the
    walk's own task, which a call in another task (an override's
    ``asyncio.gather``) acts for while the walk's call runs. ``acting`` holds
    those tasks, so once the walk's call returns, a call still running stops
    acting for the walk, as it already stops carrying the walk's label.
    """

    __slots__ = ("source", "reason", "rows", "keys", "deleted", "running", "task", "acting")

    def __init__(self, source: str, rows: dict[str, dict[str, Any]], reason: str) -> None:
        self.source = source
        self.reason = reason
        self.rows = rows
        self.keys = frozenset(rows)
        self.deleted: dict[str, dict[str, Optional[str]]] = {}
        self.running = True
        self.task: Optional[asyncio.Future] = None
        self.acting: set = set()


_PRUNE_CALLER: contextvars.ContextVar[Optional[_PruneCaller]] = contextvars.ContextVar(
    "_PRUNE_CALLER", default=None
)


def _restorable_kwargs(init_kwargs: dict[str, Any]) -> dict[str, Any]:
    """The saved arguments a restore passes to the constructor.

    The middleware drops the others at write too; a row an older release
    wrote can still carry them.
    """
    return {k: v for k, v in init_kwargs.items() if k not in _NON_PERSISTABLE_KWARGS}


# Classes already warned, on Python 3.10, that a restore's draw of them failed.
_restore_draw_warned: set = set()

# Classes already warned that a restore left them with nothing to click.
_restore_empty_warned: set = set()


async def _ready_as_restored(
    view: Any,
    *,
    user_id: Optional[int] = None,
    guild_id: Optional[int] = None,
    message: Any = None,
) -> None:
    """Draw and check a view a restore just built, before it meets its message.

    The owner and guild the row recorded are set first, as a send has them
    before it draws, so a ``build_ui()`` reading ``self.guild_id`` draws the
    panel for its own server. A V2 panel that draws only in ``build_ui()`` is
    drawn as its send drew it, or discord.py would route the message's clicks
    to no items. The custom_ids are checked before discord.py attaches the
    view, so a subclass whose ids changed fails here instead of swallowing
    clicks. Last, the tree is recorded as a restore's, not yet on screen: until
    its first render the message shows the run before. ``build_as_restored()``
    runs the same steps.
    """
    # ``is not None`` (not truthy), so a stored user_id of 0 still restores.
    if user_id is not None:
        view.user_id = user_id
    if guild_id is not None:
        view.guild_id = guild_id
    try:
        await view._draw_if_empty()
    except Exception as error:
        name = type(view).__name__
        _explain(
            error,
            f"This was raised while a restore drew {name} from build_ui(). A restore runs no "
            f"on_load(), so build_ui() sees only what __init__ set. Draw the controls from what "
            f"__init__ sets, and load data in on_restore(), for example with await self.reload().",
            warned=_restore_draw_warned,
            key=f"{type(view).__module__}.{type(view).__qualname__}",
            log=logger,
        )
        raise
    from ..views.persistent import _PersistentMixin

    # An on_restore() of the panel's own may draw it, so it is judged after that.
    if getattr(view.on_restore, "__func__", None) is _PersistentMixin.on_restore:
        _warn_nothing_to_click(view, message)
    view._validate_custom_ids()
    # The tree __init__ or build_ui() produced, before on_restore() renders
    # anything. A pick or a teardown ahead of that render is judged against it
    # (_pick_refusal, _teardown_edit_target).
    view._screen.restore(view._compute_tree_digest(ignore_disabled=True))


def _warn_nothing_to_click(view: Any, message: Any) -> None:
    """Warn once per class of a restored panel that no click can reach.

    A panel whose controls wait for on_load() comes back with nothing to route
    clicks to, under a message that still shows them.
    """
    from ..views._interaction import _controls_shown

    key = f"{type(view).__module__}.{type(view).__qualname__}"
    empty = view._is_layout() and not view.children
    unrouted = not view.is_dispatchable() and any(c.custom_id for c in _controls_shown(message))
    if (empty or unrouted) and key not in _restore_empty_warned:
        _restore_empty_warned.add(key)
        logger.warning(
            f"{type(view).__name__} was restored with nothing to click: a restore runs no "
            f"on_load(), and neither __init__ nor build_ui() drew a control, so clicks on its "
            f"message (panel {view._persistence_key!r}) reach nothing until something draws "
            f"one. Fix: draw the controls in "
            f"__init__ or build_ui() before any data is loaded, and load data in on_restore(), "
            f"for example with await self.reload()."
        )


def _bot_closed(bot: Any) -> bool:
    """Whether ``bot`` has closed. Read with ``is True``: a stand-in without a
    real ``is_closed`` reads as open."""
    is_closed = getattr(bot, "is_closed", None)
    return is_closed is not None and is_closed() is True


def _on_other_shard(bot: Any, guild_id: Any) -> bool:
    """Whether a panel in ``guild_id`` belongs to a shard ``bot`` does not run.

    Discord sends a guild's interactions to shard ``(guild_id >> 22) % shard_count``
    and a DM's to shard 0, so a panel on another process's shard never receives
    a click here. A bot that runs every shard, or whose shard count is not known
    yet (an auto-sharded bot before it connects), runs them all.
    """
    count = getattr(bot, "shard_count", None)
    if type(count) is not int or count < 2:
        return False
    ids = getattr(bot, "shard_ids", None)
    if ids is None:
        shard_id = getattr(bot, "shard_id", None)
        if type(shard_id) is not int:
            return False
        ids = (shard_id,)
    try:
        shard = (int(guild_id) >> 22) % count if guild_id else 0
    except (TypeError, ValueError):
        return False
    return shard not in ids


def _validate_prune_unreachable_after_days(value: Any, bot: Any) -> None:
    """Refuse a bad ``prune_unreachable_after_days`` where it is passed.

    It takes days as ``prune_unreachable()`` does, a fraction included, but
    not less than one: the sweep deletes unattended, and a deletion needs the
    failed fetch that stamped the row plus the sweep's own. The first sweep
    runs as the gateway becomes ready, often minutes after a start stamped the
    row, so a shorter cutoff would let two failures that close together delete
    it. A sweep without a bot has nothing to re-verify against, and no
    reattach pass ever stamps a row for it to find.
    """
    if value is None:
        return
    _check_cutoff_days("prune_unreachable_after_days=", value, minimum=1)
    if bot is None:
        raise ValueError(
            "prune_unreachable_after_days= needs bot=: the sweep re-verifies each "
            "unreachable row against Discord before deleting it."
        )


def _check_cutoff_days(name: str, value: Any, *, minimum: int = 0) -> None:
    """Refuse a cutoff age that is not a number of days, ``minimum`` or more.

    ``name`` is the parameter as the error shows it. A fraction of a day is a
    cutoff like any other. A bool is refused although Python reads it as 0 or
    1, and a negative number moves the cutoff into the future, which counts
    rows that have not expired as old enough to delete.
    """
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise TypeError(f"{name} must be an int or a float; got {type(value).__name__}.")
    # Only a float can be non-finite, and math.isfinite() raises for an int
    # past a float's range.
    if value < minimum or (isinstance(value, float) and not math.isfinite(value)):
        floor = "zero or greater" if minimum == 0 else f"{minimum} or more"
        raise ValueError(f"{name} must be a finite number, {floor}; got {value!r}.")


def _days_ago(days: float) -> int:
    """The whole epoch second ``days`` days before now, or 0 when that is earlier.

    Every time a row stores is later than 0, so the floor changes nothing a
    prune deletes, and it keeps the cutoff an integer SQLite can bind: it
    refuses one past 64 bits.
    """
    now = time.time()
    seconds = days * 86400
    return int(now - seconds) if seconds < now else 0


def _validate_restore_concurrency(value: Any, owner: str) -> None:
    """Refuse a bad ``restore_concurrency`` where it is passed.

    It bounds a semaphore the restore waits on, so zero would hang the first
    restore and a str would raise from inside it naming neither the parameter
    nor the fix.
    """
    _require_int(
        value, f"{owner} restore_concurrency= must be a positive int, got {value!r}.", minimum=1
    )


async def _settle(task: asyncio.Task) -> None:
    """Wait for a task this close cancelled, without taking its outcome as the
    caller's: a cancel of the caller still reaches the caller."""
    await asyncio.wait({task})
    if not task.cancelled():
        task.exception()


def _read_entry_rows(rows: Any) -> tuple[list, list, list]:
    """The keys, values, and texts of a slot's entry rows.

    Parsed as one JSON array. When the rows hold the texts the library writes,
    as a backend that stores the text it is given does, those texts are kept;
    otherwise (PostgreSQL's ``JSONB`` writes a character past ASCII as itself,
    where the library escapes it) each value is serialized again. A row that
    does not parse raises ``ValueError`` naming its entry.
    """
    keys = [row[SLOT_KEY_COLUMNS[1]] for row in rows]
    payloads = [row["payload"] for row in rows]
    try:
        values = json.loads("[" + ",".join(payloads) + "]")
    except (TypeError, ValueError):
        values = None
    if values is None or len(values) != len(keys):
        # One row is unreadable, or holds more than one value: find it.
        values = []
        for key, payload in zip(keys, payloads):
            try:
                values.append(json.loads(payload))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"entry {key!r}: {exc}") from exc
    if json.dumps(values) == "[" + ", ".join(payloads) + "]":
        return keys, values, payloads
    return keys, values, [json.dumps(entry) for entry in values]


def _parse_slot_rows(rows: list) -> tuple[list, list]:
    """Build each saved slot from its rows.

    A slot is its base row (``slot_key`` empty) with, when that row holds a
    dict, each key row as one entry over it. Key rows of a slot with no base
    row, or whose base holds no dict, belong to no value and are left out.

    Returns ``(base row, value, record)`` for each slot whose rows parse, and
    ``(slot name, error)`` for each with a row that does not. The record
    holds the rows as read, serialized again so a backend that normalizes
    JSON does not make them differ from a later change of the slot. A base
    holding entries that have rows of their own (stored whole by an earlier
    release) records only the others, so the next change writes those rows.
    """
    bases: dict = {}
    key_rows: dict = {}
    for row in rows:
        # A row an earlier release wrote to an open-row backend has no slot_key.
        if (row.get(SLOT_KEY_COLUMNS[1]) or SLOT_BASE_KEY) == SLOT_BASE_KEY:
            bases[row["slot_name"]] = row
        else:
            key_rows.setdefault(row["slot_name"], []).append(row)
    parsed, corrupt = [], []
    for name, base in bases.items():
        try:
            value = json.loads(base["payload"])
        except (TypeError, ValueError) as exc:
            corrupt.append((name, exc))
            continue
        base_text = json.dumps(value)
        entries = None
        if isinstance(value, dict):
            entries = {key: json.dumps(value[key]) for key in _rowless(value)}
            try:
                keys, values, texts = _read_entry_rows(key_rows.get(name, ()))
            except ValueError as exc:
                corrupt.append((name, exc))
                continue
            value.update(zip(keys, values))
            entries.update(zip(keys, texts))
        parsed.append((base, value, _SlotRecord(json.dumps(value), base_text, entries)))
    return parsed, corrupt


async def _finish_holding_cancels(
    awaitable: Any, hold: Optional[float] = None, *, cancelled: bool = False
) -> tuple[asyncio.Future, Optional[asyncio.CancelledError]]:
    """Run ``awaitable`` in a task of its own, holding back a cancel of the caller.

    Returns the task and the cancel held, if any, for the caller to raise
    once it has acted on the result. Without ``hold`` the task is waited to
    its end, so ``awaitable`` must be bounded (a read-back that decides
    whether a deleted row is reported). With it, a cancel is held for at
    most ``hold`` seconds, and past that the task is returned still running.
    With ``cancelled`` the caller already holds a cancel it caught earlier,
    so the hold starts at once.
    """
    task = asyncio.ensure_future(awaitable)
    held: Optional[asyncio.CancelledError] = None
    loop = asyncio.get_running_loop()
    deadline: Optional[float] = loop.time() + hold if hold is not None and cancelled else None
    while not task.done():
        timeout = None
        if deadline is not None:
            timeout = deadline - loop.time()
            if timeout <= 0:
                break
        try:
            await asyncio.wait({task}, timeout=timeout)
        except asyncio.CancelledError as cancel:
            held = cancel
            if hold is not None and deadline is None:
                deadline = loop.time() + hold
    return task, held


# PostgreSQL's catalog rather than information_schema for finding the tables a
# legacy rename reads: information_schema lists only tables the role holds a
# grant on, so a role with none on an old-named table would start on new, empty
# tables and leave every row in the old one, logging nothing.
_PG_TABLE_EXISTS_SQL = (
    "SELECT 1 AS present FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = current_schema() AND c.relname = $1 AND c.relkind IN ('r', 'p')"
)
_PG_COLUMNS_SQL = (
    "SELECT a.attname AS name FROM pg_catalog.pg_attribute a "
    "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = current_schema() AND c.relname = $1 "
    "AND a.attnum > 0 AND NOT a.attisdropped"
)
_SQLITE_TABLE_EXISTS_SQL = "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?"
# The dialects the library's own SQL speaks, by placeholder style. A raw-SQL
# backend in any other dialect is left alone by the statements keyed on this.
_TABLE_EXISTS_SQL = {"qmark": _SQLITE_TABLE_EXISTS_SQL, "numeric": _PG_TABLE_EXISTS_SQL}
_STAMP_PLACEHOLDERS = {"qmark": ("?", "?"), "numeric": ("$1", "$2")}


def _table_exists_sql(backend: PersistenceBackend) -> str:
    """The query that finds a table by name, for the backend's SQL dialect."""
    return _TABLE_EXISTS_SQL[backend.placeholder_style]


def _log_late_announcement(task: asyncio.Task) -> None:
    """Report a ``REGISTRY_PRUNED`` dispatch that failed after its prune went on."""
    if not task.cancelled() and task.exception() is not None:
        logger.warning(
            f"REGISTRY_PRUNED failed after the prune that dispatched it was cancelled: "
            f"{task.exception()}",
            exc_info=task.exception(),
        )


# // ========================================( Manager )======================================== // #


class PersistenceManager:
    """Owns backend lifecycle and namespace routing for the store."""

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        refuse_removed(
            cls,
            "reattach_persistent_views",
            "4.0.0",
            instead="setup_middleware() runs the restore pass, and reattach() runs it again",
            fix="remove it; reattach() returns each later pass's summary, and "
            "total_reattach_summary holds every pass.",
        )
        refuse_removed(
            cls,
            "reseed_registry_mirror",
            "4.0.0",
            instead="/cascadeui reset rebuilds the registry mirror itself",
            fix="remove it.",
        )
        check_private_names(cls)

    def __init__(
        self,
        store: "StateStore",
        registry: Optional[RegistryPersistence] = None,
        application: Optional[ApplicationPersistence] = None,
        bot: Any = None,
        restore_concurrency: int = 8,
        prune_unreachable_after_days: Optional[float] = None,
    ) -> None:
        _validate_prune_unreachable_after_days(prune_unreachable_after_days, bot)
        _validate_restore_concurrency(restore_concurrency, "PersistenceManager")
        self._store = store
        self._bot = bot
        # Bounds per-row Discord round-trips across both restore phases; see
        # _run_post_ready_restore for the per-channel serialization the
        # repaint adds on top of this bound.
        self.restore_concurrency = restore_concurrency
        # Cutoff the daily unreachable sweep passes to prune_unreachable();
        # None leaves the sweep off.
        self.prune_unreachable_after_days = prune_unreachable_after_days
        # Held by every walk that can delete or re-attach registry rows
        # (a reattach pass and prune_unreachable), so a sweep cannot delete a
        # row a concurrent reattach just found reachable again. Taken
        # through _loop_lock("registry_walk"). This attribute is the task running
        # the walk; the REGISTRY_PRUNED dispatches the walk awaits act for it.
        self._registry_walk_task: Optional[asyncio.Task] = None
        # REGISTRY_PRUNED dispatches still running, which close() waits for
        # before the backends their hooks may write through go away.
        self._announcements: set[asyncio.Task] = set()
        # prune_registry() calls running, each a future resolved when it ends,
        # mapped to its task: one in another task dispatches after close() began.
        self._prunes: dict[asyncio.Future, Optional[asyncio.Task]] = {}

        # Default to opted-out configs so every namespace has a config
        # object. Avoids None-branching at every call site.
        self.registry: RegistryPersistence = registry or RegistryPersistence(backend=None)
        self.application: ApplicationPersistence = application or ApplicationPersistence(
            backend=None
        )

        # Dedup backends by identity. A single SQLiteBackend serving
        # both namespaces should receive one initialize() call, not two.
        self._unique_backends: dict[int, PersistenceBackend] = {}
        for ns_cfg in (self.registry, self.application):
            if ns_cfg.backend is not None:
                self._unique_backends[id(ns_cfg.backend)] = ns_cfg.backend

        self._initialized: bool = False
        self._rehydrated: bool = False
        self._closed: bool = False
        self._loop_locks: dict[str, tuple] = {}
        # A close that began and was cut off before it finished still needs
        # a reopen, though _closed is set only at the end.
        self._close_started: bool = False
        # Calls to close(), counted even when persistence was already closed.
        self._closes_asked: int = 0
        # The middleware's reopen on a new event loop while it runs; close() waits for it.
        self._reopening: Optional[asyncio.Task] = None
        self._registry_rows: list[dict[str, Any]] = []
        # The rows of each application slot as last loaded or queued for a
        # write. PersistenceMiddleware routes through it and writes only the rows
        # that changed. A record marked rewritten is a slot loaded or saved under
        # another policy: its next change writes its base row, and a reload still
        # knows this process holds it.
        self._slot_payloads: dict[str, _SlotRecord] = {}
        # The expires_at of each slot with a TTL, as last loaded or queued, so an
        # expired slot can be dropped from the running bot as well as from disk.
        self._slot_expiry: dict[str, int] = {}
        # Slots already logged as having no registered policy.
        self._unpolicied_slots: set[str] = set()
        # Keys restored across reattach passes. reattach() re-drives the
        # reattach and skips these so an already-live panel is never re-fetched
        # or double-registered on a second pass.
        self._restored_keys: set[str] = set()
        # Which reattach pass is running. The first is the library's own,
        # during initialize(); later ones come from reattach(). A class
        # missing on the first is expected and on a later one is not.
        self._reattach_passes: int = 0
        # The most recent pass's summary, readable after setup_middleware
        # returns: REGISTRY_PRUNED fires inside it, before on_ready can listen.
        self.last_reattach_summary: Optional[dict[str, list[str]]] = None
        # Every key a pass has reported, under its most recent outcome; read
        # through total_reattach_summary. Outlives the attribute above across
        # a re-drive, which is what keeps a removed key reconcilable.
        self._reattach_outcomes: dict[str, str] = {}
        # The message each key a pass removed was on; reattach_removed_messages
        # reads the entries whose key is still under "removed".
        self._removed_messages: dict[str, dict[str, Optional[str]]] = {}

        # Slot policy registry, seeded from ApplicationPersistence.slots
        # and extended at runtime by register_slot_policy.
        self._slot_policies: dict[str, SlotPolicy] = dict(self.application.slots)

        # persistent=True registers the slot as persistent_slots and access_slot
        # do. Here rather than in initialize(), which a pre-built manager skips.
        for slot_name, policy in self._slot_policies.items():
            if policy.persistent:
                self._register_persistent_slot(slot_name)

        # TTL sweeper task. Started during PersistenceMiddleware.initialize()
        # only when at least one slot declares ttl_days > 0. Cancelled by close().
        self._ttl_sweeper_task: Optional[asyncio.Task] = None
        # Daily unreachable-row sweep. Started with the TTL sweeper only when
        # prune_unreachable_after_days is set. Cancelled by close().
        self._unreachable_sweeper_task: Optional[asyncio.Task] = None
        # Slots another process changed, waiting to be read again (see
        # _reload_slots): each to the entries to read, or None for the whole
        # slot; every slot when _reload_all is set. Read by one task at a
        # time; cancelled by close().
        self._reload_wanted: dict[str, Optional[set]] = {}
        # Slots a read found gone, or holding no entries, while a change to them
        # waited: what this process holds of them is not known to be stored, so the
        # next read takes them whole.
        self._found_gone: set = set()
        self._reload_all: bool = False
        self._reload_task: Optional[asyncio.Task] = None
        # Whether the application backend tells this manager of writes.
        self._hears_writes: bool = False
        # Post-ready on_restore render tasks. Each reattach call schedules its
        # own and tracks it here (mirrors PersistenceMiddleware._tasks), so a
        # second reattach never drops a batch. Cancelled by close().
        self._post_ready_restore_tasks: set = set()

        # Observability hooks for operators/devtools. Read by the
        # persistence middleware via _fire_hook(). Empty by default;
        # users register via register_hook().
        self._hooks: dict[str, list[Callable[..., Any]]] = {}

        # Middleware handle, set by PersistenceMiddleware.initialize once it
        # has resolved this manager. Stays None only for a manager built
        # directly in a test or a custom harness, where flush_all() and
        # close() then have no buffers to drain.
        self._middleware: Any = None

    # // ========================================( Introspection )======================================== // #

    @property
    def is_rehydrated(self) -> bool:
        return self._rehydrated

    @property
    def namespaces(self) -> dict[str, Any]:
        return {
            NAMESPACE_REGISTRY: self.registry,
            NAMESPACE_APPLICATION: self.application,
        }

    @property
    def backends(self) -> tuple[PersistenceBackend, ...]:
        """Unique backend instances in registration order."""
        return tuple(self._unique_backends.values())

    # // ========================================( Slot policy )======================================== // #

    def register_slot_policy(self, name: str, policy: SlotPolicy) -> None:
        """Register a slot policy at runtime. Raises :class:`ValueError`
        on re-registration so accidental overwrites surface immediately.

        ``initialize()`` starts the daily sweeper only when a registered
        policy has a TTL, so a TTL policy registered later starts it here.
        The sweep itself deletes every expired row, whatever its policy.
        Idempotent: ``_start_ttl_sweeper`` is a no-op when the task is
        already alive or when the application backend is opted out.

        Raises :class:`PersistenceConfigError` for a persistent policy with
        ``ttl_days`` when the application backend does not declare
        :data:`Capability.TTL_INDEX`, as :class:`ApplicationPersistence`
        does for the same policy in ``slots``.
        """
        if not isinstance(name, str):
            raise TypeError(f"slot name must be str, got {type(name).__name__}")
        if not isinstance(policy, SlotPolicy):
            raise TypeError(f"policy must be a SlotPolicy, got {type(policy).__name__}")
        if name in self._slot_policies:
            raise ValueError(f"Slot policy already registered for {name!r}")
        if policy.persistent and policy.ttl_days is not None:
            _validate_capabilities(
                f"register_slot_policy({name!r}) with ttl_days",
                Capability.TTL_INDEX,
                self.application.backend,
            )
        self._slot_policies[name] = policy
        # The stored base row was written under the fallback policy: marking it
        # lets the next action that copies the state (any @cascade_reducer)
        # rewrite it with this one's expiry.
        if name in self._slot_payloads:
            self._slot_payloads[name] = self._slot_payloads[name].rewritten()
        if policy.persistent:
            self._register_persistent_slot(name)

        if policy.persistent and policy.ttl_days is not None:
            self._start_ttl_sweeper()

    @staticmethod
    def _register_persistent_slot(name: str) -> None:
        """Add ``name`` to the sticky opt-in set the middleware scans."""
        from ..state.slots import _PERSISTENT_SLOTS

        _PERSISTENT_SLOTS.add(name)

    def get_slot_policy(self, name: str) -> SlotPolicy:
        """Return the policy for ``name`` or the :class:`SlotPolicy`
        default when unregistered. First-write-without-policy: the slot
        is accepted under the namespace default TTL until an explicit
        policy registers; the fallback case is logged at DEBUG.
        """
        policy = self._slot_policies.get(name)
        if policy is None:
            # DEBUG because users who never declare slots still get sane
            # behavior; once per slot, since every write of the slot asks.
            if name not in self._unpolicied_slots:
                self._unpolicied_slots.add(name)
                logger.debug(f"No slot policy registered for {name!r}; using SlotPolicy()")
            return SlotPolicy()
        return policy

    # // ========================================( Lifecycle )======================================== // #

    async def initialize_backends(self) -> None:
        """Call :meth:`initialize` on every unique backend exactly once.

        Raises :class:`PersistenceInitError` wrapping the original
        exception so callers see a persistence-domain error rather
        than a raw connection failure. One the backend raised itself
        passes through as it is.
        """
        if self._initialized:
            return
        # Set before the backend opens, so no notification arriving between
        # its LISTEN and the end of rehydrate is missed.
        app = self.application.backend
        listen = getattr(type(app), "_set_library_listener", None)
        if listen is not None:
            listen(app, self._on_slot_notification)
            self._hears_writes = True
        for backend in self._unique_backends.values():
            try:
                await backend.initialize()
            except PersistenceInitError:
                raise
            except Exception as exc:
                raise PersistenceInitError(
                    f"Failed to initialize {type(backend).__name__}: {exc}"
                ) from exc
        self._initialized = True
        logger.debug(f"Initialized {len(self._unique_backends)} backend(s)")

    async def _reconcile_legacy_table_names(self) -> None:
        """Rename tables created under the pre-prefix names to the current ones.

        The registry and slots tables shipped as ``persistent_views`` and
        ``application_slots``; both now carry the ``cascadeui_`` prefix. A
        database created under the old names still holds every row a posted
        panel needs to reattach, so each configured namespace is checked
        before schema versions resolve -- this cannot be a versioned
        migrator, because migrators are keyed by table name and the name is
        what changes.

        Per table, the rename runs only when the old name exists, the old
        table carries the library's column signature, and the current name
        is absent or empty. ``initialize()`` runs the DDL before this, so on
        the first boot after an upgrade the current name always exists as a
        just-created empty shell; a table with zero rows is dropped to make
        way, which loses nothing by construction. Shell drop, rename, index
        swap, and version-row move commit as one transaction: a crash leaves
        either the old database or the finished rename, never a half state.

        The other combinations are left alone. An old table without the
        signature columns is a consumer's own and is never touched -- the
        case the prefixed names exist to protect. A populated table under
        both names is ambiguous: the library uses the current name and logs
        at WARNING so an operator can reconcile. No old table means a fresh
        install or a database already renamed, and nothing happens.
        """
        for ns_cfg, table in (
            (self.registry, TABLE_PERSISTENT_VIEWS),
            (self.application, TABLE_APPLICATION_SLOTS),
        ):
            backend = ns_cfg.backend
            if backend is None:
                continue
            if Capability.RAW_SQL not in backend.capabilities:
                # No SQL surface means no tables to rename: InMemoryBackend
                # holds nothing across restarts, and a custom non-SQL backend
                # keys rows by namespace string, which its author moves.
                logger.debug(
                    f"Skipping legacy-name reconciliation for {table} on "
                    f"{type(backend).__name__} (no raw-SQL surface)"
                )
                continue
            if backend.placeholder_style not in _TABLE_EXISTS_SQL:
                logger.debug(
                    f"Skipping legacy-name reconciliation for {table} on "
                    f"{type(backend).__name__} (placeholder style "
                    f"{backend.placeholder_style!r} is neither SQLite's nor PostgreSQL's)"
                )
                continue
            if getattr(backend, "table_prefix", ""):
                # table_prefix arrived with the current names, so a prefixed
                # database never held the old ones. An old name found under a
                # prefix is another deployment's current table (one whose
                # prefix plus "cascadeui_" is this one's) or the consumer's.
                logger.debug(
                    f"Skipping legacy-name reconciliation for {table} on "
                    f"{type(backend).__name__} (table_prefix is set)"
                )
                continue
            try:
                await self._reconcile_one_legacy_table(backend, table)
            except Exception as exc:
                legacy_name = physical_table(backend, LEGACY_TABLE_RENAMES[table].old_name)
                # A second process booting alongside can commit the rename
                # between the probes and the transaction. Losing that race is
                # healthy; reported as a failure it would read as a GRANT problem.
                if await self._legacy_rename_already_done(backend, legacy_name, table):
                    logger.debug(
                        f"Another process renamed {legacy_name!r} to "
                        f"{physical_table(backend, table)!r} first; nothing to do."
                    )
                    continue
                # Wrapped like every other pipeline step: the driver's own type
                # names neither the table nor the step, and on a role that cannot
                # rename, this is the first DDL to fail.
                raise PersistenceSchemaError(
                    f"Renaming {legacy_name!r} to {physical_table(backend, table)!r} "
                    f"failed: {type(exc).__name__}: {exc}. The rename commits as one "
                    f"transaction, so the database is unchanged and it retries on the "
                    f"next start. A rename runs DDL: on PostgreSQL that needs table "
                    f"ownership, which the usual SELECT/INSERT/UPDATE/DELETE grants do "
                    f"not confer."
                ) from exc
            # Outside the rename path on purpose: a database renamed under an
            # earlier release early-returns at the old_exists probe and would
            # never reach a repair living inside that transaction.
            await self._normalize_pkey_name(backend, table)

    async def _legacy_rename_already_done(
        self, backend: PersistenceBackend, legacy_name: str, table: str
    ) -> bool:
        """Report whether another process completed this rename first.

        Answered by the state on disk rather than by the exception, because
        the drivers spell a missing table differently and a message match
        would go stale on a driver upgrade. Any failure here answers False,
        so the caller reports the original error rather than swallowing it
        behind a diagnostic that could not run.
        """
        try:
            sql = _table_exists_sql(backend)
            old_gone = await backend.fetch_one(sql, legacy_name) is None
            new_there = await backend.fetch_one(sql, physical_table(backend, table)) is not None
            return old_gone and new_there
        except Exception:
            return False

    async def _reconcile_one_legacy_table(self, backend: PersistenceBackend, table: str) -> None:
        """Probe one table's rename preconditions, then rename atomically.

        See :meth:`_reconcile_legacy_table_names` for the decision table.
        """
        legacy = LEGACY_TABLE_RENAMES[table]
        prefix = getattr(backend, "table_prefix", "")
        phys_old = physical_table(backend, legacy.old_name)
        phys_new = physical_table(backend, table)
        qmark = backend.placeholder_style == "qmark"

        # Probes run before the transaction opens: a failed statement inside
        # a PostgreSQL transaction aborts the whole block, and the signature
        # probe below fails by design on a consumer's table.
        exists_sql = _table_exists_sql(backend)
        old_exists = await backend.fetch_one(exists_sql, phys_old) is not None
        if not old_exists:
            return
        new_exists = await backend.fetch_one(exists_sql, phys_new) is not None

        cols = ", ".join(legacy.signature_columns)
        if qmark:
            try:
                await backend.fetch(f"SELECT {cols} FROM {phys_old} LIMIT 0")
                signed = True
            except Exception:
                # The driver's own vendor type makes this except broad, so it
                # cannot tell a missing column from a table a concurrent boot
                # just renamed; existence is read again below.
                signed = False
        else:
            # From the catalog, which every role can read: a SELECT on a table
            # the role has no grant on fails the same way a missing column does.
            found = await backend.fetch(_PG_COLUMNS_SQL, phys_old)
            signed = set(legacy.signature_columns) <= {row["name"] for row in found}
        if not signed:
            if await backend.fetch_one(exists_sql, phys_old) is None:
                logger.debug(
                    f"Table {phys_old!r} went away between the existence check "
                    f"and the column probe; another process reconciled it."
                )
                return
            logger.info(
                f"Table {phys_old!r} exists but does not carry the library's "
                f"columns ({cols}); leaving it alone. The library uses "
                f"{phys_new!r}."
            )
            return

        if new_exists and await backend.fetch_one(f"SELECT 1 AS present FROM {phys_new} LIMIT 1"):
            logger.warning(
                f"Both {phys_old!r} and {phys_new!r} exist and hold rows. The "
                f"library reads and writes {phys_new!r} and will not touch "
                f"{phys_old!r}. Reconcile manually: move any rows still needed "
                f"into {phys_new!r}, then drop {phys_old!r}."
            )
            return

        ph1 = "?" if qmark else "$1"
        ph2 = "?" if qmark else "$2"
        meta = physical_table(backend, TABLE_SCHEMA_META)
        ver_sql = f"SELECT schema_version FROM {meta} WHERE table_name = {ph1}"
        old_ver = await backend.fetch_one(ver_sql, legacy.old_name)
        new_ver = await backend.fetch_one(ver_sql, table)

        async with backend.transaction():
            if new_exists:
                # The empty shell this boot's CREATE TABLE IF NOT EXISTS just
                # created; its index drops with it.
                await backend.execute(f"DROP TABLE {phys_new}")
            await backend.execute(f"ALTER TABLE {phys_old} RENAME TO {phys_new}")
            # A rename keeps the index under its old name on both engines, and
            # the next boot's CREATE INDEX IF NOT EXISTS would add a second one.
            # An index is derived state, so it is dropped and recreated.
            await backend.execute(
                f"DROP INDEX IF EXISTS {physical_table(backend, legacy.old_index)}"
            )
            await backend.execute(apply_table_prefix(legacy.index_ddl, prefix))
            if old_ver is not None:
                # The version record moves with its data, or the renamed table
                # reads as unversioned and its migrators re-run. A record under
                # the current name can only describe the shell dropped above.
                if new_ver is not None:
                    await backend.execute(f"DELETE FROM {meta} WHERE table_name = {ph1}", table)
                await backend.execute(
                    f"UPDATE {meta} SET table_name = {ph1} WHERE table_name = {ph2}",
                    table,
                    legacy.old_name,
                )
        logger.info(f"Renamed legacy table {phys_old!r} to {phys_new!r}")

    async def _normalize_pkey_name(self, backend: PersistenceBackend, table: str) -> None:
        """Rename a primary-key constraint left under a table's legacy name.

        ``ALTER TABLE ... RENAME TO`` renames the table and nothing else on
        PostgreSQL: the inline PRIMARY KEY's auto-named constraint keeps
        ``persistent_views_pkey``, so an upgraded database and a fresh
        install diverge in the catalog by upgrade path alone. SQLite's
        autoindex follows the table through a rename, so only PostgreSQL
        needs this. ``RENAME CONSTRAINT`` renames the backing index with
        the constraint and needs the same table ownership the table rename
        needed, so it rides the same grant story.

        Failures log and return rather than raise: the table rename guards
        data reachability, but a constraint name guards only catalog
        uniformity (no library SQL names the primary-key index), so a
        stale name degrades nothing at runtime, and the normalization
        retries on the next start.
        """
        # placeholder_style stands in for "speaks pg_catalog SQL", the same
        # engine discriminator the existence probes above read. Positive
        # match, so an unknown engine skips rather than receiving this SQL.
        if backend.placeholder_style != "numeric":
            return

        # Never prefixed: the reconciliation that calls this skips a prefixed
        # backend, so the name is the library's own, well under PostgreSQL's
        # 63-byte identifier limit.
        phys = physical_table(backend, table)
        desired = f"{phys}_pkey"
        # Keyed on the table's own relation, never on a hardcoded old name:
        # PostgreSQL uniquifies auto-names (persistent_views_pkey1) when the
        # plain one is taken, and those must normalize too.
        conname_sql = (
            "SELECT c.conname AS conname "
            "FROM pg_constraint c "
            "JOIN pg_class t ON t.oid = c.conrelid "
            "JOIN pg_namespace n ON n.oid = t.relnamespace "
            "WHERE c.contype = 'p' AND t.relname = $1 "
            "AND n.nspname = current_schema()"
        )
        try:
            row = await backend.fetch_one(conname_sql, phys)
            if row is None:
                # Table absent, or a consumer's table with no primary key.
                return
            conname = row["conname"]
            if conname == desired:
                return
            # Index names are relations, so a squatter on the desired name
            # makes the rename fail; warn and leave the legacy name in place.
            taken = await backend.fetch_one(
                "SELECT 1 AS present FROM pg_class r "
                "JOIN pg_namespace n ON n.oid = r.relnamespace "
                "WHERE r.relname = $1 AND n.nspname = current_schema()",
                desired,
            )
            if taken is not None:
                logger.warning(
                    f"The primary-key constraint on {phys!r} keeps its legacy "
                    f"name {conname!r}: another relation already holds "
                    f"{desired!r} in this schema. Rename or drop that relation "
                    f"and the next start normalizes the constraint."
                )
                return
        except Exception as exc:
            logger.warning(
                f"Could not read the primary-key constraint name on {phys!r}: "
                f"{type(exc).__name__}: {exc}. Retried on the next start."
            )
            return

        # The discovered name is catalog data; quote it the way the backends
        # quote identifiers. The desired name is library-constructed.
        quoted = '"' + conname.replace('"', '""') + '"'
        try:
            # The rename takes ACCESS EXCLUSIVE, so any open read blocks it, and
            # unbounded it would hang the boot instead of warning. SET LOCAL
            # inside the transaction leaves nothing set on a pooled connection.
            async with backend.transaction():
                await backend.execute("SET LOCAL lock_timeout = '3s'")
                await backend.execute(f"ALTER TABLE {phys} RENAME CONSTRAINT {quoted} TO {desired}")
        except Exception as exc:
            # Same shape as _legacy_rename_already_done: a second booting
            # process can commit the rename between the probe and the ALTER.
            try:
                again = await backend.fetch_one(conname_sql, phys)
            except Exception:
                again = None
            if again is not None and again["conname"] == desired:
                logger.debug(
                    f"Another process renamed the primary-key constraint on "
                    f"{phys!r} to {desired!r} first; nothing to do."
                )
                return
            logger.warning(
                f"Renaming the primary-key constraint on {phys!r} from "
                f"{conname!r} to {desired!r} failed: {type(exc).__name__}: "
                f"{exc}. The stale name affects only catalog uniformity and "
                f"the rename retries on the next start. Renaming a constraint "
                f"needs table ownership, the same grant the table rename "
                f"needed."
            )
            return
        logger.info(f"Renamed primary-key constraint {conname!r} to {desired!r} on {phys!r}")

    async def apply_migrations(self) -> None:
        """Run registered schema migrators up to current version for
        each configured namespace. No-op when on-disk version equals
        current.

        Migrators are pulled from :mod:`cascadeui.persistence.migrations`
        via :func:`get_schema_migrator`. The loop advances one version
        per iteration so multi-step upgrades (v1 -> v3) run v1->v2
        then v2->v3 sequentially.

        A pending migration also checks the backend's capability
        declaration: :data:`Capability.OPEN_ROWS` means the migrator can
        skip its DDL, :data:`Capability.RAW_SQL` means it can run it, and
        a backend declaring neither raises
        :class:`~cascadeui.exceptions.PersistenceConfigError` here rather
        than rejecting registry writes after the version is recorded. The
        check never fires for a backend with nothing to migrate.

        A missing version row is not automatically a fresh install: a
        table with rows predates the version record (a partial restore, a
        hand-edited schema table) and is assumed to sit at v1, walked
        forward by the migrator chain from there. So is a table on a
        raw-SQL backend, with rows or without: every release creates all
        four tables, so the table of a namespace configured for the first
        time can be an earlier release's, and each migrator is a no-op
        against a table already in its shape. An empty table on any other
        backend is a fresh install, recorded directly at the current
        version. The row probe runs only on the boot that writes the
        record.

        Version resolution is keyed by table name, so
        :meth:`_reconcile_legacy_table_names` runs first: a database
        created under the pre-prefix table names is renamed, version
        record and all, before anything below reads it.
        """
        await self._reconcile_legacy_table_names()

        for ns_cfg, table in (
            (self.registry, TABLE_PERSISTENT_VIEWS),
            (self.application, TABLE_APPLICATION_SLOTS),
        ):
            if ns_cfg.backend is None:
                continue
            current = CURRENT_SCHEMA_VERSIONS[table]
            # A custom backend's lookup naturally gives None for a table it has no record of.
            on_disk = await ns_cfg.backend.get_schema_version(table) or 0

            if on_disk == 0:
                # Rows without a version record walk forward from v1 (see the
                # docstring), and so does any SQL table: every release creates
                # all four, so an empty one can predate this release's shape.
                # A wrong guess only re-runs migrators, and every one is idempotent.
                sql = Capability.RAW_SQL in ns_cfg.backend.capabilities
                if sql or await ns_cfg.backend.row_select(table):
                    on_disk = 1
                    await ns_cfg.backend.set_schema_version(table, on_disk)
                else:
                    if table == TABLE_APPLICATION_SLOTS:
                        await check_slot_keys(ns_cfg.backend)
                    await ns_cfg.backend.set_schema_version(table, current)
                    continue

            while on_disk < current:
                migrator = get_schema_migrator(table, on_disk)
                if migrator is None:
                    raise PersistenceSchemaError(
                        f"No migrator registered for {table} "
                        f"v{on_disk} -> v{on_disk + 1}; cannot upgrade"
                    )
                caps = ns_cfg.backend.capabilities
                if table == TABLE_APPLICATION_SLOTS and not caps & Capability.RAW_SQL:
                    await check_slot_keys(ns_cfg.backend)
                    if not caps & Capability.OPEN_ROWS:
                        # Its author keyed the table; the rows move through the row API.
                        migrator = split_slot_rows
                elif not caps & (Capability.OPEN_ROWS | Capability.RAW_SQL):
                    # With no raw-SQL surface the migrator cannot run its DDL,
                    # and skipping it is safe only for open-mapping rows. Unrefused,
                    # the first registry write carrying the new column would fail.
                    raise PersistenceConfigError(
                        f"{table} has a pending schema migration "
                        f"(v{on_disk} -> v{on_disk + 1}), and backend "
                        f"{type(ns_cfg.backend).__name__} declares neither "
                        f"Capability.OPEN_ROWS nor Capability.RAW_SQL. Declare "
                        f"OPEN_ROWS if rows are open mappings (unknown columns "
                        f"round-trip through row_upsert/row_select and a missing "
                        f"column reads as None), or declare RAW_SQL and implement "
                        f"the raw-SQL surface so the migrator can alter the table."
                    )
                try:
                    await await_maybe(migrator(ns_cfg.backend))
                except PersistenceSchemaError:
                    raise
                except Exception as exc:
                    # Unwrapped, the driver's own error leaves setup_hook
                    # naming neither the table nor the step, so it is wrapped
                    # as initialize_backends wraps its failures.
                    raise PersistenceSchemaError(
                        f"Migrating {table} from v{on_disk} to v{on_disk + 1} failed: "
                        f"{type(exc).__name__}: {exc}. The on-disk version is unchanged, "
                        f"so the migration retries on the next start. A migrator runs DDL: "
                        f"on PostgreSQL that needs table ownership, which the usual "
                        f"SELECT/INSERT/UPDATE/DELETE grants do not confer."
                    ) from exc
                on_disk += 1
                await ns_cfg.backend.set_schema_version(table, on_disk)
                logger.info(f"Migrated {table} to v{on_disk}")

            if on_disk > current:
                # DB was written by a newer CascadeUI release. Refuse
                # to run rather than silently downgrade data.
                raise PersistenceSchemaError(
                    f"{table} on-disk schema v{on_disk} is newer than "
                    f"library version v{current}; upgrade CascadeUI."
                )

    # // ========================================( Rehydrate )======================================== // #

    async def rehydrate(self) -> None:
        """Restore every configured namespace into the in-memory store.

        Blocking by design: callers downstream of
        :meth:`~cascadeui.state.middleware.PersistenceMiddleware.initialize`
        see a store with all persisted state already present.
        """
        if self.application.backend is not None:
            await self._rehydrate_application()
        if self.registry.backend is not None:
            await self._rehydrate_registry()
        self._rehydrated = True
        self._start_reload()

    async def _rehydrate_application(self) -> None:
        # Under the write lock, so a rehydrate run again while the bot is up
        # waits for a write in flight instead of loading the row it replaces.
        ns = getattr(self._middleware, "_ns_application", None)
        async with ns.writes("rehydrate()") if ns is not None else contextlib.nullcontext():
            await self._load_application_rows()

    def _stored_under_current_policy(self, slot_name: str, row: dict) -> bool:
        """Whether ``row``'s expiry is the one the slot's current policy would write."""
        ttl_days = self.get_slot_policy(slot_name).ttl_days
        expires_at = row.get("expires_at")
        if ttl_days is None:
            return expires_at is None
        updated_at = row.get("updated_at")
        return (
            expires_at is not None
            and updated_at is not None
            and expires_at - updated_at == ttl_days * 86400
        )

    async def _load_application_rows(self) -> None:
        backend = self.application.backend
        assert backend is not None

        # Expired rows go before the select: loaded, an expired slot would be
        # served until the next daily sweep. A row carries its own expiry, so
        # the prune runs whatever policies are registered by now; gated on
        # them, a TTL policy registered after the start would find its expired
        # slot already loaded.
        if Capability.TTL_INDEX in backend.capabilities:
            cutoff = int(time.time())
            try:
                await backend.row_delete_where_lt(TABLE_APPLICATION_SLOTS, "expires_at", cutoff)
            except Exception as exc:
                # A failed prune does not block the start: the next start or
                # the daily sweep takes the rows.
                logger.warning(f"Pre-rehydrate TTL prune failed: {exc}")
            else:
                # A rehydrate run again while the bot is up: the expired slots
                # the select no longer returns leave memory too.
                await self._drop_slots(expired_before=cutoff)

        try:
            rows = await backend.row_select(TABLE_APPLICATION_SLOTS)
        except Exception as exc:
            raise PersistenceRehydrateError(
                f"Failed to read {TABLE_APPLICATION_SLOTS}: {exc}"
            ) from exc
        await self._remove_orphan_entries(rows)

        parsed, corrupt = _parse_slot_rows(rows)
        if corrupt:
            slot_name, exc = corrupt[0]
            raise PersistenceRehydrateError(
                f"Corrupt payload for slot {slot_name!r}: {exc}"
            ) from exc
        slots = {}
        expiry = {}
        payloads = {}
        for row, value, saved in parsed:
            slot_name = row["slot_name"]
            slots[slot_name] = value
            if row.get("expires_at") is not None:
                expiry[slot_name] = row["expires_at"]
            # A base row written under another TTL policy is recorded to be
            # written again, so the next action that copies the state rewrites it
            # with the current policy's expiry.
            if self._stored_under_current_policy(slot_name, row):
                payloads[slot_name] = saved
            else:
                payloads[slot_name] = saved.rewritten()
        loaded = []

        def write():
            # A change still waiting to be written is newer than its row, so a
            # rehydrate run again while the bot is up leaves that slot alone.
            pending = self._pending_slots()
            fresh = {name: value for name, value in slots.items() if name not in pending}
            self._store.state.setdefault("application", {}).update(fresh)
            self._slot_payloads.update((n, p) for n, p in payloads.items() if n in fresh)
            self._slot_expiry.update((n, at) for n, at in expiry.items() if n in fresh)
            loaded.append(len(fresh))

        # In the state turn: a reducer awaiting in another task would
        # otherwise commit a state without these slots.
        await self._store._write_in_turn(write, "rehydrating application slots")
        logger.info(f"Rehydrated {loaded[0]} application slot(s)")

    def _pending_rows(self) -> set:
        """The ``(slot_name, slot_key)`` rows with a write or delete still waiting."""
        ns = getattr(self._middleware, "_ns_application", None)
        return set(ns.dirty_rows) if ns is not None else set()

    def _pending_slots(self) -> set:
        """The application slots with a write or delete still waiting."""
        ns = getattr(self._middleware, "_ns_application", None)
        if ns is None:
            return set()
        return {slot_name for slot_name, _ in ns.dirty_rows} | ns.deleted_keys

    def _registry_write_waiting(self, persistence_key: str) -> bool:
        """Whether a registry write for ``persistence_key`` is queued, or any registry write runs.

        A running write has taken its rows out of the queue, so which keys it
        carries is not known here.
        """
        ns = getattr(self._middleware, "_ns_registry", None)
        if ns is None:
            return False
        return persistence_key in ns.dirty_rows or ns.write_lock.locked()

    async def _drop_slots(self, names=(), *, expired_before: Optional[int] = None) -> list:
        """Remove slots from the running bot, with any write still waiting for them.

        ``names`` drops those slots. ``expired_before`` drops every slot whose
        recorded expiry is earlier, read at the moment of the drop, so a slot
        changed since then carries its new expiry and stays. Runs in the state
        turn, so no action lands between the slot leaving memory and its
        waiting write being dropped. Returns the names that were in memory.
        """
        dropped: list = []

        def write():
            if expired_before is None:
                chosen = list(names)
            else:
                chosen = [name for name, at in self._slot_expiry.items() if at < expired_before]
            ns = getattr(self._middleware, "_ns_application", None)
            dropping = set(chosen)
            for name in chosen:
                self._slot_payloads.pop(name, None)
            if ns is not None and dropping:
                for row_key in [key for key in ns.dirty_rows if key[0] in dropping]:
                    del ns.dirty_rows[row_key]
            state = self._store.state
            application = state.get("application") or {}
            present = [name for name in chosen if name in application]
            if present:
                kept = {k: v for k, v in application.items() if k not in present}
                self._store.state = {**state, "application": kept}
            dropped.extend(present)

        await self._store._write_in_turn(write, "dropping pruned application slots")
        return dropped

    # // ========================================( Slot reload )======================================== // #

    def _on_slot_notification(
        self, namespace: Optional[str], key: str, own: bool, entry: Optional[str] = None
    ) -> None:
        """Queue a read of a saved slot another process wrote or removed.

        Called by a backend that sends notifications: ``key`` names the slot,
        an empty one every slot (an expiry sweep), and a ``namespace`` of
        ``None`` says notifications may have been missed. ``entry`` names the
        one row written, by its ``slot_key``; without it the whole slot is
        read. This process's own writes are skipped.
        """
        if namespace is None:
            self._reload_all = True
        elif namespace != TABLE_APPLICATION_SLOTS or own or not isinstance(key, str):
            return
        elif key:
            self._want_read(key, entry if isinstance(entry, str) else None)
        else:
            self._reload_all = True
        self._start_reload()

    def _want_read(self, name: str, entry: Optional[str]) -> None:
        """Queue ``entry`` of slot ``name`` to be read again, or the whole slot for ``None``."""
        if entry is None or self._reload_wanted.get(name, ()) is None:
            self._reload_wanted[name] = None
        else:
            self._reload_wanted.setdefault(name, set()).add(entry)

    def _start_reload(self) -> None:
        """Start the reload task when slots are waiting to be read and none runs."""
        if not self._rehydrated or self._closed or self._close_started:
            return
        if not (self._reload_all or self._reload_wanted):
            return
        if self._reload_task is not None and not self._reload_task.done():
            return
        task = asyncio.create_task(self._reload_loop())
        task.add_done_callback(self._on_reload_done)
        self._reload_task = task

    def _on_reload_done(self, task: asyncio.Task) -> None:
        if self._reload_task is task:
            self._reload_task = None
        if not task.cancelled() and task.exception() is not None:
            logger.error(f"Slot reload crashed: {task.exception()}", exc_info=task.exception())

    async def _reload_loop(self) -> None:
        """Read the slots waiting to be read until none are left.

        A notification during a read adds to the next one, so a busy slot is
        read twice, not once per notification.
        """
        while not (self._closed or self._close_started):
            if self._reload_all:
                names = None
                self._reload_all = False
                self._reload_wanted.clear()
            elif self._reload_wanted:
                names = self._reload_wanted
                self._reload_wanted = {}
            else:
                return
            try:
                changed = await self._reload_slots(names)
            except Exception as exc:
                logger.warning(
                    f"Could not read saved slots another process changed: {exc}; "
                    f"trying again in {_RELOAD_RETRY_SECONDS:g}s"
                )
                if names is None:
                    self._reload_all = True
                else:
                    for name, entries in names.items():
                        for entry in (None,) if entries is None else entries:
                            self._want_read(name, entry)
                await asyncio.sleep(_RELOAD_RETRY_SECONDS)
                continue
            if not changed:
                continue
            try:
                await self._store.dispatch(
                    "APPLICATION_SLOTS_RELOADED",
                    ActionCreators.application_slots_reloaded(changed),
                )
            except Exception:
                logger.error(
                    f"APPLICATION_SLOTS_RELOADED for {changed} raised; the slots are in the "
                    f"store, but subscribers may not have been notified",
                    exc_info=True,
                )

    async def _reload_slots(self, names: Any) -> list:
        """Bring the slots another process changed into the store; the names changed.

        ``names`` maps a slot to the entries (``slot_key`` values) to read
        again, or to ``None`` for the whole slot; a set of names reads those
        slots whole, and ``None`` every slot. Held under the namespace's write
        lock, so no write of this process lands between the read and the store
        taking the values. An entry this process has a write waiting for is
        left as it is: that write lands after the other process's and wins, as
        the later write does, and the slot's other entries are taken. A slot
        with its removal waiting is left whole. A slot whose base row is gone
        leaves the store when this process had stored or loaded it. What is
        taken is recorded as stored, so it is not written back.
        """
        backend = self.application.backend
        if backend is None:
            return []
        if names is not None and not isinstance(names, dict):
            names = dict.fromkeys(names)
        ns = getattr(self._middleware, "_ns_application", None)
        changed: list = []
        async with ns.write_lock if ns is not None else contextlib.nullcontext():
            waiting = self._pending_rows()
            removing = set(ns.deleted_keys) if ns is not None else set()
            parts: dict = {}
            if names is None:
                rows = await backend.row_select(TABLE_APPLICATION_SLOTS)
            else:
                rows = []
                for name, entries in sorted(names.items()):
                    if name in removing:
                        continue
                    if (
                        entries is not None
                        and name not in self._found_gone
                        and self._holds_entries(name)
                        and len(entries) <= self._entry_reads_max(name)
                    ):
                        mine = {entry for slot, entry in waiting if slot == name}
                        read = await self._read_entries(backend, name, entries - mine)
                        if read is not None:
                            parts[name] = read
                            continue
                    rows.extend(
                        await backend.row_select(TABLE_APPLICATION_SLOTS, {"slot_name": name})
                    )
            parsed, corrupt = await asyncio.to_thread(_parse_slot_rows, rows)
            for name, exc in corrupt:
                logger.warning(f"Saved slot {name!r} another process wrote is unreadable: {exc}")

            def write():
                waiting = self._pending_rows()
                pending = self._pending_slots()
                removing = set(ns.deleted_keys) if ns is not None else set()
                state = self._store.state
                application = state.get("application") or {}
                updated = dict(application)
                found = {name for name, _ in corrupt} | set(parts)
                replaced = set()
                for row, value, saved in parsed:
                    name = row["slot_name"]
                    found.add(name)
                    if name in removing:
                        continue
                    current = self._slot_payloads.get(name)
                    mine = {entry for slot, entry in waiting if slot == name}
                    if mine:
                        # The other entries are taken; this process's own write
                        # of the rest lands after the other process's.
                        if saved.entries is not None and self._holds_entries(name, application):
                            taken = {key: (value[key], t) for key, t in saved.entries.items()}
                            gone = set(current.entries) - set(saved.entries)
                            if self._take_entries(
                                updated, name, taken, gone, mine, row, saved.base
                            ):
                                changed.append(name)
                        elif saved.entries is None:
                            replaced.add(name)
                        continue
                    if name in application and current is not None and current == saved:
                        continue
                    updated[name] = value
                    # A base row written under another TTL policy is recorded to be
                    # written again, as at a start, so this process's next change does.
                    if self._stored_under_current_policy(name, row):
                        self._slot_payloads[name] = saved
                    else:
                        self._slot_payloads[name] = saved.rewritten()
                    if row.get("expires_at") is None:
                        self._slot_expiry.pop(name, None)
                    else:
                        self._slot_expiry[name] = row["expires_at"]
                    changed.append(name)
                for name, read in parts.items():
                    if name in removing:
                        continue
                    if not self._holds_entries(name, application):
                        # Changed in memory since the read began: read it whole.
                        self._want_read(name, None)
                        continue
                    mine = {entry for slot, entry in waiting if slot == name}
                    taken, gone, base_row, base_text = {}, set(), None, None
                    for key, (row, entry) in read.items():
                        if key == SLOT_BASE_KEY:
                            base_row, base_text = row, json.dumps(entry)
                            held = _rowless(entry)
                            taken.update((k, (entry[k], json.dumps(entry[k]))) for k in held)
                            gone.update(
                                set(_rowless(self._slot_payloads[name].entries)).difference(held)
                            )
                        elif row is None:
                            gone.add(key)
                        else:
                            taken[key] = (entry, json.dumps(entry))
                    if self._take_entries(updated, name, taken, gone, mine, base_row, base_text):
                        changed.append(name)
                asked = set(self._slot_payloads) if names is None else set(names)
                # Left as they are: the change waiting lands later. Another process can
                # write the slot again first, without the entries it had removed.
                self._found_gone -= found
                self._found_gone |= replaced | ((asked - found) & pending)
                for name in sorted(asked - found - pending):
                    if name not in self._slot_payloads:
                        continue
                    self._slot_payloads.pop(name, None)
                    self._slot_expiry.pop(name, None)
                    if name in updated:
                        del updated[name]
                        changed.append(name)
                if changed:
                    self._store.state = {**state, "application": updated}

            await self._store._write_in_turn(write, "reloading application slots")
        return changed

    def _entry_reads_max(self, name: str) -> int:
        """How many entries of slot ``name`` are read one select each before the slot is read whole."""
        return max(_ENTRY_READS_MAX, len(self._slot_payloads[name].entries) // _ENTRY_READS_SHARE)

    def _holds_entries(self, name: str, application: Optional[dict] = None) -> bool:
        """Whether slot ``name`` is a dict in memory with its entries recorded, so entries can be taken."""
        if application is None:
            application = self._store.state.get("application") or {}
        record = self._slot_payloads.get(name)
        return (
            isinstance(application.get(name), dict)
            and record is not None
            and record.entries is not None
        )

    async def _read_entries(self, backend: Any, name: str, entries: set) -> Optional[dict]:
        """Read the rows of ``entries`` of slot ``name``: ``{entry: (row, value)}``.

        A row that is gone reads ``(None, None)``. ``None`` when the slot is
        to be read whole instead: its base row is gone (the slot was
        removed), holds no dict, or is unreadable. An unreadable entry is
        left as it is, with a warning.
        """
        read: dict = {}
        for entry in sorted(entries):
            rows = await backend.row_select(
                TABLE_APPLICATION_SLOTS, {"slot_name": name, SLOT_KEY_COLUMNS[1]: entry}
            )
            row = rows[0] if rows else None
            if row is None:
                if entry == SLOT_BASE_KEY:
                    return None
                read[entry] = (None, None)
                continue
            try:
                value = json.loads(row["payload"])
            except (TypeError, ValueError) as exc:
                if entry == SLOT_BASE_KEY:
                    return None
                logger.warning(
                    f"Saved slot {name!r} another process wrote is unreadable: "
                    f"entry {entry!r}: {exc}"
                )
                continue
            if entry == SLOT_BASE_KEY and not isinstance(value, dict):
                return None
            read[entry] = (row, value)
        return read

    def _take_entries(
        self,
        updated: dict,
        name: str,
        taken: dict,
        gone: set,
        mine: set,
        base_row: Optional[dict],
        base_text: Optional[str],
    ) -> bool:
        """Take entries another process wrote or removed into slot ``name``; whether it changed.

        ``taken`` maps an entry to its value and text, ``gone`` names entries
        removed; ``mine`` (this process's waiting writes) is left as it is.
        A base row read records its expiry and text, the text only when it
        was stored under the slot's current policy.
        """
        record = self._slot_payloads[name]
        entries = dict(record.entries)
        if SLOT_BASE_KEY in mine:
            # The base row waiting carries every entry with no row of its own.
            mine = mine.union(_rowless(entries), (key for key in taken if not _has_row(key)))
        value: Optional[dict] = None
        for key, (entry, entry_text) in taken.items():
            if key in mine or entries.get(key) == entry_text:
                continue
            if value is None:
                value = dict(updated[name])
            value[key] = entry
            entries[key] = entry_text
        for key in gone:
            if key in mine or key not in entries:
                continue
            if value is None:
                value = dict(updated[name])
            value.pop(key, None)
            del entries[key]
        base = record.base
        if base_row is not None and SLOT_BASE_KEY not in mine:
            if self._stored_under_current_policy(name, base_row):
                base = base_text
            else:
                base = None
            if base_row.get("expires_at") is None:
                self._slot_expiry.pop(name, None)
            else:
                self._slot_expiry[name] = base_row["expires_at"]
        if value is None and base == record.base:
            return False
        # The whole text is left unknown: the next change compares entry by entry.
        self._slot_payloads[name] = _SlotRecord(None, base, entries)
        if value is None:
            return False
        updated[name] = value
        return True

    async def _rehydrate_registry(self) -> None:
        backend = self.registry.backend
        assert backend is not None
        try:
            rows = await backend.row_select(TABLE_PERSISTENT_VIEWS)
        except Exception as exc:
            raise PersistenceRehydrateError(
                f"Failed to read {TABLE_PERSISTENT_VIEWS}: {exc}"
            ) from exc

        # The rows the restore pass restores from, so that pass needs no
        # backend read of its own.
        self._registry_rows: list[dict[str, Any]] = list(rows)

        # The store's mirror of every row, in the entry shape
        # reduce_persistent_view_registered writes (ids as strings). Without it a
        # restored view's exit() would change no state and its row would never
        # be deleted. A key a send already registered keeps its live entry.
        seeded = self._mirror_entries(rows)

        # Written in place, not dispatched: a dispatch would route these rows
        # back to disk as new registrations. Taken in the state turn, so an
        # awaiting reducer cannot commit over it.
        def write():
            state = self._store.state
            state["persistent_views"] = {**seeded, **state.get("persistent_views", {})}

        await self._store._write_in_turn(write, "rehydrating the registry")
        logger.info(f"Rehydrated {len(rows)} persistent view row(s)")

    # // ========================================( Reattach )======================================== // #

    async def _reattach_persistent_views(self) -> dict[str, list[str]]:
        """The restore pass: ``PersistenceMiddleware.initialize()`` runs it at
        start, and :meth:`reattach` runs it again. Returns the summary
        :meth:`reattach` describes."""
        return await self._serialized_walk("reattach", self._reattach_pass)

    async def reattach(self) -> dict[str, list[str]]:
        """Re-drive persistent-view reattach after the initial pass.

        The initial reattach (during :meth:`PersistenceMiddleware.initialize`)
        can only attach view classes already imported at that point; a class
        whose module loads later (a cog loaded after ``setup_middleware``) lands
        in ``summary["skipped"]`` and its posted message stays dead until the
        next restart. Call this once the classes are imported, e.g. at the end
        of ``setup_hook`` after every cog loads, to attach those panels
        without a restart, so import order stops mattering.

        Idempotent: keys restored on a prior pass are skipped, so an
        already-live panel is never re-fetched or double-registered.
        Transiently ``unreachable`` / ``failed`` rows are retried. Each pass
        also re-drives dynamic-item registration, so a late-imported
        ``DynamicPersistentButton`` subclass recovers the same way. A post-boot
        reconcile reads :attr:`total_reattach_summary` instead of the return:
        this pass cannot re-report a row the boot pass deleted, so its
        ``removed`` list is empty of them.

        Returns a summary dict with five lists of ``persistence_key`` values,
        covering only the rows this pass processed:

        - ``restored`` -- reattached successfully.
        - ``skipped`` -- view class not imported OR missing kwargs
          migrator. Row stays on disk so the next restart can pick it
          up once the import or migrator is fixed.
        - ``failed`` -- construction or a migrator raised during reattach, or
          a 404-verdicted row could not be re-read or pruned because the
          backend raised. (``on_restore`` runs later, in a post-ready
          background task; its failures are logged there, not reflected in
          this bucket.) Row stays on disk; the next pass retries it.
        - ``removed`` -- channel or message returned a definitive 404
          (``discord.NotFound``). Row deleted from disk, and ``REGISTRY_PRUNED``
          dispatched with ``reason="gone"`` and ``source="reattach"``.
        - ``unreachable`` -- channel or message could not be fetched for a
          transient reason (``Forbidden``, any other error in
          ``DISCORD_CALL_ERRORS``, a channel type discord.py cannot read, or a
          non-messageable channel), or the row was rewritten mid-pass (re-posted under its
          stable key while this pass held a 404 verdict against the message it
          replaced) and points at a message this pass never fetched. The row is
          left on disk so a clean restart retries; nothing is pruned, and a
          rewritten row is not stamped.

        Requires ``self._bot``. No-op when bot is absent (data-only
        persistence mode). Every pass also re-registers the full
        ``DynamicPersistentButton`` registry with the bot via
        ``add_dynamic_items``, so dynamic-item dispatch stays current
        across re-drives.

        Serialized with :meth:`prune_unreachable`, the other walk that acts
        on registry rows.
        """
        return await self._reattach_persistent_views()

    def _finish_reattach_pass(
        self,
        summary: dict[str, list[str]],
        restored_views: list,
        bot: Any,
        removed_messages: Optional[dict[str, dict[str, Optional[str]]]] = None,
    ) -> None:
        """Schedule the repaint of the views a pass restored, and record its outcomes."""
        # on_restore reads the bot cache, cold during setup_hook, so each render
        # waits for the gateway; the views already route clicks. A bot that
        # closed during the pass never becomes ready.
        if restored_views and not _bot_closed(bot):
            # Outside the caller's context: a reattach() from a click callback
            # would otherwise hand that click to every on_restore() repaint.
            task = _outside_starter().run(
                asyncio.create_task, self._run_post_ready_restore(restored_views)
            )
            task.add_done_callback(self._on_post_ready_restore_done)
            self._post_ready_restore_tasks.add(task)

        # Remember what this pass restored so a later reattach() skips it,
        # but not a panel its bot's close released during the pass.
        self._restored_keys.update(
            key for key in summary["restored"] if self._store._holds_persistence_key(key)
        )
        for outcome, keys in summary.items():
            for key in keys:
                self._reattach_outcomes[key] = outcome
        self._removed_messages.update(removed_messages or {})

    @staticmethod
    def _mirror_entries(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Registry rows in the entry shape the store's mirror holds.

        Ids are strings there and the row's are integers, and ``registered_at``
        is the ISO string an action timestamp carries, so a row cannot be put
        into the mirror as it comes off disk.
        """

        def snowflake(value):
            return None if value is None else str(value)

        def iso(epoch):
            return (
                None if epoch is None else datetime.fromtimestamp(epoch, timezone.utc).isoformat()
            )

        return {
            row["persistence_key"]: {
                "persistence_key": row["persistence_key"],
                "class_name": row.get("view_class"),
                "message_id": snowflake(row.get("message_id")),
                "channel_id": snowflake(row.get("channel_id")),
                "guild_id": snowflake(row.get("guild_id")),
                "user_id": snowflake(row.get("user_id")),
                "registered_at": iso(row.get("created_at")),
            }
            for row in rows
        }

    def _reseed_registry_mirror(self) -> int:
        """Rebuild the store's registry mirror from the rows this process knows.

        For a caller that rebuilds state from scratch: the mirror is part of
        that state, and dropping it leaves stored rows nothing in the process
        knows about, so a later exit under one of those keys retires nothing
        and a re-send skips its orphan cleanup. Returns the entry count.
        """
        entries = self._mirror_entries(self._registry_rows)

        def write():
            self._store.state["persistent_views"] = entries

        # Lands after a reducer running in another task commits, which would
        # otherwise replace it.
        self._store._write_when_free(write)
        return len(entries)

    def _remember_registry_row(self, persistence_key: str, row: dict[str, Any]) -> None:
        """Record a row this process wrote into the boot mirror.

        The counterpart of ``_forget_registry_row``: without it the mirror only
        ever shrinks, so a registration handed back to a live predecessor sits
        on disk while this process's reattach candidates no longer name it, and
        only the next boot finds it again.
        """
        for i, existing in enumerate(self._registry_rows):
            if existing.get("persistence_key") == persistence_key:
                self._registry_rows[i] = dict(row)
                return
        self._registry_rows.append(dict(row))

    def _forget_registry_row(self, persistence_key: str) -> None:
        """Drop a row this process deleted from the boot mirror.

        The mirror is filled once at rehydrate and is what every reattach pass
        walks, so a row deleted afterwards is still a reattach candidate: a key
        left pending at boot, re-posted in this process and later retired, would
        be restored onto the message the first row named, with no row behind it.
        ``prune_registry`` already drops what it deletes; this is the other
        deletion, an ``exit()`` that unregisters. The middleware calls it for a
        removal the reducer accepted, so a superseded panel's exit, which the
        reducer refuses, leaves the mirror alone.
        """
        self._registry_rows = [
            r for r in self._registry_rows if r.get("persistence_key") != persistence_key
        ]

    @property
    def total_reattach_summary(self) -> dict[str, list[str]]:
        """Every key reattach has reported, under its most recent outcome.

        The same five buckets :meth:`reattach` returns, across
        every pass rather than the latest one. A key moves between buckets as
        later passes check it again (``skipped`` on the boot pass, ``restored``
        once its class imports) and appears in exactly one.

        This is the read for post-boot reconciliation. ``removed`` is the case
        that needs it: only the pass that deletes a row can report it, so a
        consumer reading ``last_reattach_summary`` after a :meth:`reattach`
        re-drive sees an empty list and reconciles nothing. The pass's own
        deletion also dispatches ``REGISTRY_PRUNED`` with ``reason="gone"``,
        so a subscriber registered before a pass ran gets its removals
        both ways: act on reattach removals from one of the two, or skip a
        key already handled. :attr:`reattach_removed_messages` names the
        message each key under ``removed`` was on.

        Reattach passes only, the one the unreachable sweep runs for the rows
        it finds reachable again included; that one restores onto the
        messages the sweep just fetched, so it deletes nothing. A row deleted
        after its pass read it back keeps the outcome that pass gave it,
        whoever deleted it: the unreachable sweep, :meth:`prune_registry`, or
        a ``prune_registry()`` call an override left running after the pass
        returned (that pass can list the key as ``failed``). Those deletions
        arrive only as ``REGISTRY_PRUNED``, dispatched as they happen, so a
        subscriber registered after startup misses any made during it.
        The two together cover every row a reattach pass deletes (this
        property for the boot passes a late subscriber missed) and every later
        deletion made while a subscriber is registered. A panel that closes while
        the bot runs (its ``exit()``, including the one a deletion of its
        message runs) retires its own row instead, which neither reports; its
        ``exit()`` or ``on_message_delete()`` is the place to clear a record
        of it.
        """
        totals: dict[str, list[str]] = {
            "restored": [],
            "skipped": [],
            "failed": [],
            "removed": [],
            "unreachable": [],
        }
        for key, outcome in self._reattach_outcomes.items():
            totals.setdefault(outcome, []).append(key)
        return totals

    @property
    def reattach_removed_messages(self) -> dict[str, dict[str, Optional[str]]]:
        """The message each key in ``total_reattach_summary["removed"]`` was on.

        Maps every one of those keys to ``{"message_id": ..., "channel_id": ...}``
        (strings, ``None`` where the row stored none), as the pass verified the
        row before pruning it. The pass deletes only that row, so this is the
        message ``REGISTRY_PRUNED``'s ``messages`` names. A key reused across
        posts can then be checked against the message a caller's own record
        stores, so a newer post under the key is not cleared for an older one.
        A key a later pass reports under another outcome leaves this map along
        with ``removed``.
        """
        return {
            key: dict(message)
            for key, message in self._removed_messages.items()
            if self._reattach_outcomes.get(key) == "removed"
        }

    async def _serialized_walk(self, name: str, walk: Callable[[], Any]) -> Any:
        """Run one registry walk at a time, refusing a re-entry that would deadlock.

        Both walks await ``REGISTRY_PRUNED`` while they hold the lock, so a
        hook that starts another walk would wait forever on its own caller.
        A walk started from the walk's task or from one of its announcements
        raises instead, naming the fix; a walk started from any other task
        simply waits. A task the running walk awaits for other work
        (``asyncio.gather``, or ``wait_for`` before Python 3.12) looks like
        any other task here, so a long wait logs a warning after a minute
        that names this cause.
        """
        current = asyncio.current_task()
        if _is_own_task(self._registry_walk_task):
            raise RuntimeError(
                f"{name}() was called from inside a running reattach pass or "
                f"prune_unreachable() (from a REGISTRY_PRUNED hook, for example), "
                f"where it would wait forever for the walk that called it. Start "
                f"it on a task of its own and do not await that task from inside "
                f"the walk."
            )
        lock = self._loop_lock("registry_walk")
        watchdog = None
        if lock.locked():
            watchdog = asyncio.get_running_loop().call_later(
                _REGISTRY_WALK_WAIT_WARN_SECONDS, self._warn_long_walk_wait, name
            )
        try:
            async with lock:
                if watchdog is not None:
                    watchdog.cancel()
                self._registry_walk_task = current
                try:
                    return await walk()
                finally:
                    if _destroyed():
                        raise
                    self._registry_walk_task = None
        finally:
            if _destroyed():
                raise
            if watchdog is not None:
                watchdog.cancel()

    @staticmethod
    def _warn_long_walk_wait(name: str) -> None:
        logger.warning(
            f"{name}() has waited {_REGISTRY_WALK_WAIT_WARN_SECONDS:.0f}s for a reattach pass "
            f"or prune_unreachable() already running. If that walk awaits this call "
            f"through a task it started (asyncio.gather, or wait_for before Python "
            f"3.12), the two wait on each other: start the call without awaiting it."
        )

    async def _reattach_pass(
        self, prefetched: Optional[dict[str, tuple]] = None
    ) -> dict[str, list[str]]:
        """One reattach pass over the pending rows.

        With ``prefetched`` (persistence key -> the ``(channel, message)`` a
        fetch just returned), only those rows are restored, onto those
        messages, with no fetch of their own: nothing in the pass can find
        a 404, so it deletes nothing.
        """
        summary: dict[str, list[str]] = {
            "restored": [],
            "skipped": [],
            "failed": [],
            "removed": [],
            "unreachable": [],
        }
        # Publish the summary now (a live reference, mutated in place below) so
        # it is reachable even on the early returns. A consumer reads
        # last_reattach_summary["removed"] after setup_middleware to reconcile
        # records for messages deleted while the bot was down.
        self.last_reattach_summary = summary
        bot = self._bot
        if bot is None:
            return summary
        # The view store the panels restore onto is wrapped too: after the
        # bot's clear() it is a new one, which no send has wrapped yet.
        self._store._wrap_view_store(bot)

        # Re-driven every pass, so a DynamicPersistentButton class imported later
        # routes clicks without a restart. discord.py keys dynamic items by their
        # template, so passing the full registry again is an idempotent write.
        # Lazy import breaks the components <-> persistence cycle.
        from ..components.base import _dynamic_button_classes

        if _dynamic_button_classes:
            self._bot.add_dynamic_items(*_dynamic_button_classes.values())

        # Keys a prior pass restored are skipped, and so are keys a live view
        # holds: a send under a key pending from boot rewrites its row, and
        # re-driving it would attach a second instance to the live panel's
        # message, or prune the key on a 404 for the message it replaced.
        live_keys = self._store._live_persistence_keys()
        rows = [
            r
            for r in self._registry_rows
            if r.get("persistence_key") not in self._restored_keys
            and r.get("persistence_key") not in live_keys
            and (prefetched is None or r.get("persistence_key") in prefetched)
        ]
        # A panel on another process's shard is that process's to restore: this
        # one would fetch its message and hold a view no click reaches.
        elsewhere = [r for r in rows if _on_other_shard(bot, r.get("guild_id"))]
        if elsewhere:
            logger.debug(
                f"Left {len(elsewhere)} panel row(s) to the processes running their shards"
            )
            rows = [r for r in rows if not _on_other_shard(bot, r.get("guild_id"))]
        if not rows:
            return summary

        # Late import breaks the views <-> persistence cycle. The class
        # registry is populated by _PersistentMixin.__init_subclass__ at
        # import time, so user modules must be imported before this
        # method runs (standard setup_hook ordering).
        from ..views.persistent import _persistent_view_classes

        removed_keys: list[str] = []
        unreachable_keys: list[str] = []
        # Stored view_class strings no imported class registered under, counted
        # per string. summary["skipped"] also collects rows a kwargs migrator
        # turned away, so it cannot answer "which class is missing" on its own.
        missing_classes: Counter = Counter()
        # Fetch succeeded, whatever construction then did: a panel whose view
        # raised still has a reachable message, and its stamp must not age.
        reachable_keys: list[str] = []

        # Phase 1 (concurrent, bounded by restore_concurrency): resolve the
        # class, migrate kwargs, and fetch channel and message for each row; a
        # bad row lands in the summary and never aborts the fan-out. Fetches need
        # no per-channel order: read buckets report their limits in headers.
        self._reattach_passes += 1
        sem = asyncio.Semaphore(self.restore_concurrency)

        async def _prepare(row: dict[str, Any]) -> Optional[tuple]:
            # ``persistence_key`` is read defensively for the failure log;
            # the strict ``row[...]`` reads happen inside the try so a
            # malformed row (missing key) lands in summary["failed"] instead
            # of escaping the gather and aborting every other row's reattach.
            persistence_key = row.get("persistence_key", "<unknown>")
            try:
                persistence_key = row["persistence_key"]
                class_name = row["view_class"]
                view_cls = _persistent_view_classes.get(class_name)
                if view_cls is None:
                    # Expected for a cog loading after setup_middleware, which
                    # reattach() picks up. The aggregate warning below carries
                    # the signal, so each row logs at DEBUG.
                    logger.debug(
                        f"Persistent view class {class_name!r} not imported yet for "
                        f"persistence_key {persistence_key!r}; leaving it for reattach()."
                    )
                    summary["skipped"].append(persistence_key)
                    # Keyed by str: an OPEN_ROWS backend can store a NULL here,
                    # and a mixed-type Counter cannot be sorted for the message.
                    missing_classes[str(class_name)] += 1
                    return None

                migrated = await self._migrate_init_kwargs(row, view_cls, summary)
                if migrated is None:
                    # Summary list already populated by _migrate_init_kwargs.
                    return None

                if prefetched is not None:
                    fetched = prefetched[persistence_key]
                else:
                    async with sem:
                        fetched = await self._fetch_restore_message(
                            row, removed_keys, unreachable_keys
                        )
                if fetched is None:
                    # Already appended to removed_keys or unreachable_keys.
                    return None
                _channel, message = fetched
                reachable_keys.append(persistence_key)
                return (row, view_cls, migrated, message)
            except Exception as exc:
                if _bot_closed(bot) and _refused_by_closed_session(exc):
                    # A fetch through a closed client raises; the row stays
                    # pending for the next bot rather than reading as failed.
                    logger.debug(f"Left {persistence_key!r} for the next bot: its bot closed")
                    return None
                logger.error(
                    f"Failed to prepare persistent view {persistence_key!r}: {exc}",
                    exc_info=True,
                )
                summary["failed"].append(persistence_key)
                return None

        restored_views: list = []
        removed_messages: dict[str, dict[str, Optional[str]]] = {}
        try:
            prepared = await asyncio.gather(*(_prepare(row) for row in rows))

            # Phase 2 (serial): construct + register each prepared view. Store
            # mutation (add_view, _register_view) must stay serial -- concurrent
            # dispatches would race the shared registries.
            for item in prepared:
                if item is None:
                    continue
                if _bot_closed(bot):
                    break
                row, view_cls, init_kwargs, message = item
                # A send under the key while the fetches ran made its own panel;
                # a second one here would share the message it took.
                if self._store._holds_persistence_key(row["persistence_key"]):
                    continue
                outcome = await self._reattach_one(
                    row, view_cls, init_kwargs, message, row["view_class"], restored_views
                )
                if outcome is not None:
                    summary[outcome].append(row["persistence_key"])

            # Rows whose channel or message disappeared while offline are pruned.
            # Nothing here may escape the pass: phase 2 already registered views,
            # and an error here would raise out of setup_middleware.
            if removed_keys:
                verdicted = {r.get("persistence_key"): r for r in rows}
                confirmed, rewritten, unverified, vanished = await self._confirm_unchanged(
                    removed_keys, verdicted
                )

                def note_removed(keys: list[str]) -> None:
                    # Each message as the pass verified it, which is the
                    # row the prune deleted and REGISTRY_PRUNED names.
                    summary["removed"].extend(keys)
                    removed_messages.update(
                        {key: self._pruned_message(verdicted[key]) for key in keys}
                    )

                if vanished:
                    # Deleted by another hand since the fetch: removed, and
                    # dispatched under this pass's source too.
                    note_removed(vanished)
                    await self._report_found_gone(
                        {key: self._pruned_message(verdicted[key]) for key in vanished},
                        "gone",
                        vanished,
                        "reattach",
                    )
                if confirmed:
                    caller = _PruneCaller(
                        "reattach", {key: verdicted[key] for key in confirmed}, "gone"
                    )
                    failure: Optional[Exception] = None
                    try:
                        try:
                            await self._prune_as(caller, confirmed)
                        except Exception as exc:
                            failure = exc
                    except asyncio.CancelledError:
                        try:
                            await self._gone_after_cut(confirmed, verdicted, caller)
                        finally:
                            if _destroyed():
                                raise
                            note_removed([key for key in confirmed if key in caller.deleted])
                        raise
                    try:
                        removed, reposted, left = await self._what_the_prune_left(
                            confirmed, verdicted, caller
                        )
                    except asyncio.CancelledError:
                        # Nothing more is awaited: the record holds what is
                        # known to be gone.
                        note_removed([key for key in confirmed if key in caller.deleted])
                        raise
                    note_removed(removed)
                    # Posted again while the prune ran, so treated as rewritten.
                    rewritten.extend(reposted)
                    summary["failed"].extend(left)
                    self._log_prune_outcome(
                        "gone",
                        " mid-reattach",
                        "The next pass checks them again.",
                        len(confirmed),
                        len(removed),
                        left,
                        failure,
                    )
                # A rewritten row names a message this pass never fetched: reported
                # unreachable and kept for the next pass, with no stamp, since
                # nothing about the new message failed.
                summary["unreachable"].extend(rewritten)
                summary["failed"].extend(unverified)
            # Transiently unreachable rows are NOT pruned -- they stay on disk so a
            # clean restart retries the fetch. Reported separately so a consumer
            # does not mistake a momentary glitch for a definitive deletion.
            if unreachable_keys:
                summary["unreachable"].extend(unreachable_keys)
                await self._write_unreachable_stamps(unreachable_keys, int(time.time()))
            if prefetched is not None:
                # The sweep's restore: the sweep stamped these rows when their
                # messages answered, and a stamp clears only for a panel that
                # came back.
                restored = set(summary["restored"])
                reachable_keys = [key for key in reachable_keys if key in restored]
            if reachable_keys:
                await self._write_unreachable_stamps(reachable_keys, None)
        finally:
            if _destroyed():
                raise
            # On every exit, a cancel included: the views restored so far stay
            # live and route clicks, so their repaint is scheduled and their
            # outcomes recorded.
            self._finish_reattach_pass(summary, restored_views, bot, removed_messages)

        # One aggregate summary (counts, not the full key lists) so a bot with
        # hundreds of persistent views does not flood startup; per-view detail
        # is at DEBUG.
        logger.info(
            f"Persistent view reattach complete: {len(summary['restored'])} restored, "
            f"{len(summary['skipped'])} skipped, {len(summary['failed'])} failed, "
            f"{len(summary['removed'])} removed, {len(summary['unreachable'])} unreachable"
        )
        # A missing class is news only after reattach() had its chance to import
        # it, so only a later pass warns. It names each stored string, which is
        # what a class must register under or session_class_key pins to.
        if missing_classes and self._reattach_passes > 1:
            unresolved = ", ".join(
                f"{name} ({count} row{'s' if count != 1 else ''})"
                for name, count in sorted(missing_classes.items(), key=lambda kv: str(kv[0]))
            )
            logger.warning(
                f"{sum(missing_classes.values())} persistent view row(s) still have "
                f"no imported class on a reattach pass after the first; their messages "
                f"stay dead until a class registers under the stored name. Unresolved: "
                f"{unresolved}. A moved or renamed class re-registers by setting "
                f"session_class_key to the stored name. The keys are logged at DEBUG."
            )
        if summary["unreachable"]:
            logger.warning(
                f"{len(summary['unreachable'])} persistent view(s) could not be reached "
                f"(missing permissions, no answer from Discord, a rate limit or server "
                f"error, or a row re-posted mid-pass); the rows are kept and retried "
                f"next restart. The keys are logged at DEBUG."
            )
        return summary

    async def _migrate_init_kwargs(
        self,
        row: dict[str, Any],
        view_cls: type,
        summary: dict[str, list[str]],
    ) -> Optional[dict[str, Any]]:
        """Walk the kwargs migrator chain from stored version to class
        version. Returns the migrated kwargs dict, or ``None`` when a
        migrator is missing or raised (summary already updated)."""
        persistence_key = row["persistence_key"]
        class_name = row["view_class"]

        raw = row.get("init_kwargs") or "{}"
        try:
            init_kwargs: dict[str, Any] = json.loads(raw)
        except (TypeError, ValueError) as exc:
            logger.error(f"Corrupt init_kwargs for {persistence_key!r}: {exc}")
            summary["failed"].append(persistence_key)
            return None
        if not isinstance(init_kwargs, dict):
            logger.error(
                f"init_kwargs for {persistence_key!r} is not a JSON object "
                f"(got {type(init_kwargs).__name__})"
            )
            summary["failed"].append(persistence_key)
            return None

        row_version = int(row.get("kwargs_schema_version") or 1)
        class_version = int(getattr(view_cls, "kwargs_schema_version", 1))

        while row_version < class_version:
            migrator = get_kwargs_migrator(class_name, row_version)
            if migrator is None:
                logger.warning(
                    f"No kwargs migrator registered for {class_name} "
                    f"v{row_version} -> v{row_version + 1}; skipping "
                    f"{persistence_key!r}"
                )
                summary["skipped"].append(persistence_key)
                return None
            try:
                init_kwargs = await await_maybe(migrator(init_kwargs))
            except Exception as exc:
                logger.error(
                    f"Kwargs migrator {class_name} v{row_version} raised "
                    f"for {persistence_key!r}: {exc}",
                    exc_info=True,
                )
                summary["failed"].append(persistence_key)
                return None
            if not isinstance(init_kwargs, dict):
                logger.error(
                    f"Kwargs migrator {class_name} v{row_version} returned "
                    f"{type(init_kwargs).__name__}, expected dict"
                )
                summary["failed"].append(persistence_key)
                return None
            row_version += 1
        return init_kwargs

    async def _fetch_restore_message(
        self,
        row: dict[str, Any],
        removed_keys: list[str],
        unreachable_keys: list[str],
        unanswered_keys: Optional[list[str]] = None,
    ) -> Optional[tuple[Any, Any]]:
        """Fetch the target channel and message for a registry row.

        Returns ``None`` when the channel or message cannot be fetched. A
        definitive ``discord.NotFound`` appends to ``removed_keys`` and the row
        is pruned. A transient failure (any other error in ``DISCORD_CALL_ERRORS``,
        ``Forbidden`` included, a channel type the installed discord.py cannot
        read, or a non-messageable channel) appends to
        ``unreachable_keys`` instead, which leaves the row on disk so a clean
        restart can retry it. A momentary permission change or 5xx during the
        startup mass-fetch must not delete a still-existing panel.

        With ``unanswered_keys``, a failure that says nothing about the
        message (no answer from Discord, a rate limit, a server error, a
        channel type the installed discord.py cannot read) goes there
        instead; only ``Forbidden`` and a channel that cannot hold messages
        stay in ``unreachable_keys``."""
        import discord

        persistence_key = row["persistence_key"]
        channel_id = row["channel_id"]
        message_id = row["message_id"]

        def file_unreachable(exc: Optional[BaseException]) -> None:
            # ``exc`` is None for a channel that cannot hold messages.
            said_nothing = exc is not None and not isinstance(exc, discord.Forbidden)
            if said_nothing and unanswered_keys is not None:
                unanswered_keys.append(persistence_key)
            else:
                unreachable_keys.append(persistence_key)

        try:
            channel = self._bot.get_channel(int(channel_id))
            if channel is None:
                channel = await self._bot.fetch_channel(int(channel_id))
        except discord.NotFound:
            logger.warning(f"Channel {channel_id} for {persistence_key!r} is gone; pruning entry.")
            removed_keys.append(persistence_key)
            return None
        except (
            discord.Forbidden,
            discord.InvalidData,
            *DISCORD_CALL_ERRORS,
        ) as exc:
            # InvalidData, RateLimited, aiohttp's transport errors, and its total
            # timeout are not HTTPException subclasses: uncaught they would log
            # the row as failed, with a traceback and no unreachable stamp.
            # Transport errors are likeliest at boot, before the host has its
            # connection.
            logger.debug(
                f"Could not reach channel {channel_id} for {persistence_key!r} "
                f"({type(exc).__name__}); leaving the entry for the next restart."
            )
            file_unreachable(exc)
            return None

        if not isinstance(channel, discord.abc.Messageable):
            logger.warning(
                f"Channel {channel_id} for {persistence_key!r} is not messageable "
                f"({type(channel).__name__}); leaving the entry for the next restart."
            )
            file_unreachable(None)
            return None

        try:
            message = await channel.fetch_message(int(message_id))
        except discord.NotFound:
            logger.warning(f"Message {message_id} for {persistence_key!r} is gone; pruning entry.")
            removed_keys.append(persistence_key)
            return None
        except (discord.Forbidden, *DISCORD_CALL_ERRORS) as exc:
            logger.warning(
                f"Could not reach message {message_id} for {persistence_key!r} "
                f"({type(exc).__name__}); leaving the entry for the next restart."
            )
            file_unreachable(exc)
            return None

        return channel, message

    async def _confirm_unchanged(
        self, keys: list[str], verdicted: dict[str, dict]
    ) -> tuple[list[str], list[str], list[str], list[str]]:
        """Split keys into confirmed, rewritten, unverified, and vanished against live rows.

        Every reachability verdict costs a Discord fetch, so by the time one is
        acted on the snapshot behind it can be old -- minutes old on a real
        backlog. A panel re-posted under its stable key in that window writes a
        fresh row the verdict knows nothing about, and deleting by key alone
        would remove a live panel because the message it replaced returned a
        404. Every destructive path re-reads before it acts, and its delete
        matches only the row it confirmed.

        A rewritten key's mirror row is refreshed with the fresh coordinates,
        so a later pass fetches the message the row now points at instead of
        re-404ing the one the verdict was about, warning per pass that it is
        pruning an entry it never prunes.

        A re-read that fails is logged and the key returned as unverified,
        never confirmed. The caller is mid-pass and still owes its summary,
        and the safe direction is the one that does not delete: the row stays
        on disk and the next pass checks it again from scratch.

        A key whose row vanished from disk between the verdict and this
        re-read is vanished: the deletion it was headed for already happened
        by another hand, and the walk reports it removed, as it reports a row
        its read-back finds gone. A row this process has queued and not yet
        written is no deletion, so while a registry write waits or runs a
        missing row is unverified instead.
        """
        backend = self.registry.backend
        if backend is None:
            return list(keys), [], [], []

        confirmed: list[str] = []
        rewritten: list[str] = []
        unverified: list[str] = []
        vanished: list[str] = []
        for key in keys:
            before = verdicted[key]
            try:
                current = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": key})
            except Exception as exc:
                logger.warning(
                    f"Could not re-read {key!r} to confirm its prune: {exc}. "
                    f"The row is kept; the next pass checks it again."
                )
                unverified.append(key)
                continue
            if not current:
                if self._registry_write_waiting(key):
                    logger.debug(f"Row for {key!r} is not written yet; the next pass decides.")
                    unverified.append(key)
                else:
                    logger.debug(f"Row for {key!r} vanished from disk before its prune.")
                    vanished.append(key)
                continue
            if not self._names_same_message(current[0], before):
                logger.info(
                    f"Skipping prune of {key!r}: the row was rewritten while this pass "
                    f"was running, so the verdict describes a message it no longer "
                    f"points at."
                )
                self._refresh_registry_row(key, current[0])
                rewritten.append(key)
                continue
            confirmed.append(key)
        return confirmed, rewritten, unverified, vanished

    async def _write_unreachable_stamps(
        self, keys: list[str], stamp: Optional[int], *, start_over: bool = False
    ) -> None:
        """Set or clear ``first_unreachable_at`` on registry rows.

        ``stamp=None`` clears. Setting preserves an existing value, because
        the column records the FIRST failure: refreshing it on every boot
        would reset the age of exactly the rows that have earned one.
        ``start_over`` replaces it, so the age counts from ``stamp``: the
        sweep's re-check found the row's message, and the restore clears the
        stamp only for a panel it brings back.

        Each row is read back from disk and written whole. A partial upsert
        is not an option: ``InMemoryBackend`` replaces the stored row, so a
        two-key dict would delete the panel's message reference, and a SQL
        backend would fail the row's NOT NULL columns on a missing key.

        A write that fails is logged and skipped rather than raised. The
        caller is a reattach pass that still owes its summary, and a lost
        stamp self-heals: the row is still unreachable next boot, so it is
        stamped then, one boot later, which only prunes more conservatively.
        """
        backend = self.registry.backend
        if backend is None or not keys:
            return

        mirror = {r.get("persistence_key"): r for r in self._registry_rows}

        def written(current: Optional[int]) -> bool:
            if start_over and stamp is not None:
                return current == stamp
            return (stamp is None) == (current is None)

        for key in keys:
            cached = mirror.get(key)
            if cached is not None:
                # Cheap agreement check first: the common boot writes nothing.
                if written(cached.get("first_unreachable_at")):
                    continue
            try:
                found = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": key})
                if not found:
                    continue
                current = found[0]

                # The verdict was rendered against the row read at rehydrate.
                # A re-post under the same key writes a new channel/message to
                # disk without refreshing that copy, so stamping blind would
                # age a panel that is live somewhere else.
                if cached is not None and (
                    current.get("channel_id") != cached.get("channel_id")
                    or current.get("message_id") != cached.get("message_id")
                ):
                    logger.debug(
                        f"Skipping unreachable stamp for {key!r}: the row was rewritten "
                        f"since this pass read it."
                    )
                    continue

                if written(current.get("first_unreachable_at")):
                    continue

                # placeholder_style is read only behind RAW_SQL: a backend without
                # raw SQL need not define it.
                placeholders = (
                    _STAMP_PLACEHOLDERS.get(backend.placeholder_style)
                    if Capability.RAW_SQL in backend.capabilities
                    else None
                )
                if placeholders is not None:
                    # One column only: a whole-row write would revert a registry
                    # flush landing between the read and the write, leaving the
                    # row on a replaced message for the next boot to prune.
                    ph, ph2 = placeholders
                    # Raw SQL does no prefixing of its own; the logical name
                    # targets the wrong table under a table_prefix.
                    stamp_table = physical_table(backend, TABLE_PERSISTENT_VIEWS)
                    await backend.execute(
                        f"UPDATE {stamp_table} SET first_unreachable_at = {ph} "
                        f"WHERE persistence_key = {ph2}",
                        stamp,
                        key,
                    )
                else:
                    # No await between the read and the write, so no flush lands
                    # between them. These backends replace on upsert, so the row
                    # goes whole: a partial one would drop its message reference.
                    updated = dict(current)
                    updated["first_unreachable_at"] = stamp
                    await backend.row_upsert(TABLE_PERSISTENT_VIEWS, updated, ["persistence_key"])
                if cached is not None:
                    cached["first_unreachable_at"] = stamp
            except Exception as exc:
                logger.warning(f"Could not update the unreachable stamp for {key!r}: {exc}")

    @property
    def unreachable_since(self) -> dict[str, int]:
        """Registry keys currently carrying an unreachable stamp, epoch seconds.

        Read from this process's view of the rows, so it reflects rehydrate
        plus whatever this process has observed since. That can over-report
        a row another process has already recovered; it cannot under-report
        one, and nothing destructive reads it -- :meth:`prune_unreachable`
        goes to disk.
        """
        return {
            r["persistence_key"]: r["first_unreachable_at"]
            for r in self._registry_rows
            if r.get("persistence_key") and r.get("first_unreachable_at") is not None
        }

    async def _reattach_one(
        self,
        row: dict[str, Any],
        view_cls: type,
        init_kwargs: dict[str, Any],
        message: Any,
        class_name: str,
        restored_views: list,
    ) -> Optional[str]:
        """Construct + register a single view. Returns the summary
        bucket name (``"restored"`` or ``"failed"``), or ``None`` when the
        bot closed during it and the row stays pending for the next bot.

        ``on_restore`` is NOT run here. It reads the gateway cache, which is
        cold on the ``setup_hook`` critical path, so it is deferred to a
        post-ready background task (see :meth:`_run_post_ready_restore`). A
        successfully registered view is appended to ``restored_views`` for
        that deferred render.
        """
        persistence_key = row["persistence_key"]
        view = None
        # Set once the view is in the store's active-view index. From then a failure's
        # rollback goes through _destroy_view, since a raise or cancel inside
        # _register_state can leave SESSION_CREATED or VIEW_CREATED committed.
        registered = False
        try:
            view = view_cls(persistence_key=persistence_key, **_restorable_kwargs(init_kwargs))
            await _ready_as_restored(
                view,
                user_id=None if row.get("user_id") is None else int(row["user_id"]),
                guild_id=None if row.get("guild_id") is None else int(row["guild_id"]),
                message=message,
            )

            # Set _message, not the public message setter, to avoid firing a
            # VIEW_UPDATED dispatch before _register_state runs.
            view._message = message
            view._registry_message_id = str(message.id)

            # The recorded session is rejoined. A row without one keeps the
            # session __init__ derived, derived again for the owner set above.
            persisted = row.get("session_id")
            if persisted:
                view.session_id = persisted

            # _register_view first so the instance index is complete before
            # _register_state's VIEW_CREATED notifies subscribers. Mirrors
            # the order used by _send_pipeline -- subscribers and instance
            # limit checks see a consistent state row at every step.
            self._store._register_view(view)
            registered = True

            # One BATCH_COMPLETE per restored view instead of three notification
            # cycles, sourced from the view as _send_pipeline's batch is.
            async with self._store.batch(source_id=view.id):
                try:
                    await view._register_state()
                    await view._update_message_state(message)
                    # Stamped before the hook so the view can reach the client
                    # even when the override does not store it. A restored view
                    # has no interaction and no context, so this is the only
                    # route to the bot's own allowed_mentions on later refreshes.
                    view._bot = self._bot
                    # on_bind runs here so runtime deps are available before the
                    # deferred on_restore render. Supports sync or async overrides.
                    bind_result = view.on_bind(self._bot)
                    if inspect.isawaitable(bind_result):
                        await bind_result
                except GeneratorExit:
                    raise
                except BaseException:
                    # Before the batch closes: it announces what committed, and
                    # a view that rendered it would edit the panel's message.
                    self._store._unsubscribe(view.id)
                    raise

            # After on_bind, as a send binds before it posts: a reattach() while
            # the bot is connected would otherwise route a click to a panel whose
            # on_bind had not yet set what its callbacks read. A view finished by
            # then (its bot's close released it) is not routed; discord.py
            # refuses one.
            if not view.is_finished():
                self._bot.add_view(view, message_id=message.id)

            # on_restore is deferred to _run_post_ready_restore (after
            # wait_until_ready) so its gateway-cache reads land warm.
            # The view routes interactions from here; only the render waits.
            restored_views.append(view)
            # DEBUG, not INFO: at scale (hundreds of guilds x many views) a
            # per-view INFO line floods startup. The pass logs one aggregate
            # summary instead.
            logger.debug(f"Reattached persistent view {persistence_key!r} ({class_name})")
            return "restored"

        except GeneratorExit:
            raise
        except BaseException as exc:
            # A cancel (the manager closing during an unreachable sweep's
            # restore) rolls the view back too, then propagates; the row
            # stays pending.
            failed = isinstance(exc, Exception)
            # An on_bind that reaches Discord through a closed bot raises.
            closed = failed and _bot_closed(self._bot) and _refused_by_closed_session(exc)
            if not failed:
                logger.debug(f"Restore of {persistence_key!r} was cut off; rolling it back")
            elif closed:
                logger.debug(f"Left {persistence_key!r} for the next bot: its bot closed")
            else:
                logger.error(
                    f"Failed to restore persistent view {persistence_key!r}: {exc}",
                    exc_info=True,
                )
            if view is not None:
                # __init__ subscribed the view and added its undo row, and
                # _register_view filed it in the active-view index: all of it
                # goes back before the next row is tried.
                self._store._unsubscribe(view.id)
                self._store._undo_enabled_views.pop(view.id, None)
                # Work on_bind started under the view's id would outlive it.
                view.task_manager._cancel_for_teardown(view.id, keep_caller=True)
                # Stopped, so code that kept the view (on_bind may store it)
                # reads it as finished. discord.py never had it: add_view runs
                # after on_bind.
                view.stop()
                if registered:
                    # _destroy_view clears the registry entry only once state
                    # confirms the removal, and drops a session left memberless,
                    # including one whose VIEW_CREATED never committed.
                    await self._store._destroy_view(view.id)
                else:
                    self._store._unregister_view(view.id)
            if not failed:
                raise
            return None if closed else "failed"

    def register_hook(self, name: str, callback: Callable[..., Any]) -> None:
        """Register an observability hook.

        Supported names: ``on_flush`` (fires after a successful flush
        with ``namespace, upsert_count, delete_count``) and ``on_error``
        (fires on flush exception with ``namespace, exc``). Hooks run
        under the middleware's write lock; keep them fast and
        non-blocking.

        Raises:
            TypeError: ``name`` is not a str, ``callback`` is not callable,
                or it cannot take the hook's arguments.
            ValueError: ``name`` is not one of the two hooks.
        """
        if not isinstance(name, str):
            raise TypeError(f"register_hook(): hook name must be str, got {type(name).__name__}")
        if name not in _HOOK_CALLS:
            raise ValueError(
                f"register_hook(): {name!r} is not a persistence hook, so nothing would "
                f"call it.\n  Fix: use 'on_flush' or 'on_error'."
            )
        if not callable(callback):
            raise TypeError(
                f"register_hook(): hook callback must be callable, got "
                f"{type(callback).__name__}{_called_too_soon(callback)}"
            )
        from ..state.store import _check_store_callable

        arity, call = _HOOK_CALLS[name]
        _check_store_callable(f"register_hook({name!r}) callback", callback, arity, call)
        self._hooks.setdefault(name, []).append(callback)

    # // ========================================( TTL sweeper )======================================== // #

    def _start_sweepers(self) -> None:
        """Start every background sweep this configuration asks for. Idempotent."""
        self._start_ttl_sweeper()
        self._start_unreachable_sweeper()

    def _start_ttl_sweeper(self) -> None:
        """Spawn the daily TTL sweeper task when at least one persistent
        slot declares ``ttl_days``. Idempotent: second call is a no-op
        if the task is already running. No-op when the application
        backend is opted out or no slot needs sweeping.
        """
        if self._ttl_sweeper_task is not None:
            return
        if self.application.backend is None:
            return
        if not any(p.ttl_days is not None and p.persistent for p in self._slot_policies.values()):
            return
        task = asyncio.create_task(self._ttl_sweeper_loop())
        task.add_done_callback(
            functools.partial(self._on_sweeper_done, "TTL sweeper", "_ttl_sweeper_task")
        )
        self._ttl_sweeper_task = task

    def _start_unreachable_sweeper(self) -> None:
        """Spawn the daily unreachable-row sweep when
        ``prune_unreachable_after_days`` is set. Idempotent. No-op when the
        registry backend is opted out.
        """
        if self._unreachable_sweeper_task is not None:
            return
        if self.prune_unreachable_after_days is None or self.registry.backend is None:
            return
        task = asyncio.create_task(self._unreachable_sweeper_loop())
        task.add_done_callback(
            functools.partial(
                self._on_sweeper_done, "Unreachable sweeper", "_unreachable_sweeper_task"
            )
        )
        self._unreachable_sweeper_task = task

    def _on_sweeper_done(self, name: str, field: str, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(f"{name} crashed: {exc}", exc_info=exc)
        setattr(self, field, None)

    # // ========================================( Post-ready restore )======================================== // #

    async def _run_post_ready_restore(self, views: list) -> None:
        """Run ``on_restore`` for reattached views once the gateway is ready.

        ``on_restore`` is documented for post-restore rendering and fresh-data
        fetch, both of which read the gateway cache (``get_user``, members,
        channels). That cache is empty on the ``setup_hook`` critical path
        where reattach runs, so rendering there paints cold: default avatars,
        missing member names. This waits for ``wait_until_ready`` off the
        critical path (in a background task, so ``setup_hook`` returns and the
        gateway can connect), then renders warm. Each view is already
        registered, so interactions route during the wait. ``on_restore``
        failures are logged per view and never abort the rest.

        Repaints group by channel: panels sharing a channel render one at a
        time, in registry row order (message edits rate-bucket per channel),
        while panels in distinct channels render concurrently under
        ``restore_concurrency``.
        """
        try:
            await self._bot.wait_until_ready()
        except Exception as e:
            # Every restored view stays registered and interactive; only the
            # warm re-render is skipped. Silence here made that look like a
            # restore that had simply found nothing to render.
            logger.warning(
                f"Post-ready restore skipped: waiting for the gateway raised "
                f"{type(e).__name__}: {e}. {len(views)} restored view(s) keep "
                f"their cold render until something re-renders them."
            )
            return
        start = time.monotonic()
        # Batches are task-scoped, so each panel's on_restore flushes its own.
        # Bounded by restore_concurrency, the fetch phase's ceiling.
        semaphore = asyncio.Semaphore(self.restore_concurrency)

        async def _render(view) -> bool:
            persistence_key = getattr(view, "_persistence_key", "?")
            async with semaphore:
                # Read after the wait: a panel can close or push to another
                # screen while it queues behind the others.
                if view.is_finished():
                    return False
                try:
                    async with self._store.batch(source_id=view.id):
                        await await_maybe(view.on_restore(self._bot))
                    if not view.is_finished():
                        _warn_nothing_to_click(view, view._message)
                    return True
                except Exception as exc:
                    logger.error(
                        f"on_restore failed for persistent view {persistence_key!r}: {exc}",
                        exc_info=exc,
                    )
                    return False

        # Message edits bucket per channel, with sub-limits response headers do
        # not report, so a same-channel burst 429s however the HTTP layer paces.
        # A view whose message was deleted during the wait has no channel and
        # repaints in a group of its own.
        groups: dict[Any, list] = {}
        for view in views:
            channel = getattr(getattr(view, "_message", None), "channel", None)
            channel_id = getattr(channel, "id", None)
            groups.setdefault(channel_id if channel_id is not None else object(), []).append(view)

        async def _render_channel(channel_views: list) -> int:
            count = 0
            for view in channel_views:
                if await _render(view):
                    count += 1
            return count

        rendered = sum(await asyncio.gather(*(_render_channel(g) for g in groups.values())))
        # The repaint runs on already-interactive views, so its duration is
        # surfaced rather than guarded. Startup is unaffected (this runs
        # post-ready).
        if rendered:
            logger.info(
                f"Post-ready restore rendered {rendered} view(s) in "
                f"{time.monotonic() - start:.1f}s"
            )

    def _on_post_ready_restore_done(self, task: asyncio.Task) -> None:
        self._post_ready_restore_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(f"Post-ready restore render crashed: {exc}", exc_info=exc)

    async def _ttl_sweeper_loop(self) -> None:
        """24-hour sleep loop that sweeps expired application slots.

        Errors are logged and the loop continues: transient backend hiccups
        must not silently kill the sweeper.
        """
        try:
            while not self._closed:
                try:
                    await asyncio.sleep(86400)
                except asyncio.CancelledError:
                    return
                if self._closed:
                    return
                if self.application.backend is None:
                    return
                try:
                    await self._sweep_expired_slots()
                except Exception as exc:
                    logger.error(f"TTL sweeper error: {exc}", exc_info=True)
        except asyncio.CancelledError:
            return

    async def _remove_orphan_entries(self, rows: Optional[list] = None) -> None:
        """Delete the entry rows of slots whose base row is gone.

        An expiry delete takes base rows alone, since only they carry the
        expiry. One statement on a backend that speaks SQLite's or PostgreSQL's
        SQL; otherwise a read (or ``rows``, read already) and a delete per
        row, where a slot written again between the two can lose an entry,
        which takes two processes on such a backend. A failure is logged and
        left to the next sweep: such rows belong to no slot, so nothing reads
        them.
        """
        backend = self.application.backend
        key = SLOT_KEY_COLUMNS[1]
        try:
            if (
                Capability.RAW_SQL in backend.capabilities
                and backend.placeholder_style in _TABLE_EXISTS_SQL
            ):
                table = physical_table(backend, TABLE_APPLICATION_SLOTS)
                await backend.execute(
                    f"DELETE FROM {table} WHERE {key} <> '' AND slot_name NOT IN "
                    f"(SELECT slot_name FROM {table} WHERE {key} = '')"
                )
                return
            if rows is None:
                rows = await backend.row_select(TABLE_APPLICATION_SLOTS)
            # A row with no slot_key is a base row an earlier release wrote.
            bases = {row["slot_name"] for row in rows if not row.get(key)}
            for row in rows:
                if row.get(key) and row["slot_name"] not in bases:
                    await backend.row_delete(
                        TABLE_APPLICATION_SLOTS, {"slot_name": row["slot_name"], key: row[key]}
                    )
        except Exception as exc:
            logger.warning(
                f"Could not delete the entries of expired slots: {exc}; "
                f"the next sweep or start tries again"
            )

    def _application_writes(self, method: str):
        """Hold the application's writes while ``method`` deletes expired slots.

        A write landing between the delete of a slot's base row and that of its
        entries would lose the entries it wrote. Called from a persistence hook,
        which runs inside a write that has landed, there is nothing to wait for.
        """
        ns = getattr(self._middleware, "_ns_application", None)
        if ns is None or ns.writer is asyncio.current_task():
            return contextlib.nullcontext()
        return ns.writes(method)

    async def _sweep_expired_slots(self) -> None:
        """Delete expired slot rows, then drop the expired slots from the running bot.

        Rows with ``expires_at=NULL`` are never touched by the backend
        contract, so slots without a TTL are safe.
        """
        cutoff = int(time.time())
        async with self._application_writes("The expiry sweep"):
            deleted = await self.application.backend.row_delete_where_lt(
                TABLE_APPLICATION_SLOTS, "expires_at", cutoff
            )
            await self._remove_orphan_entries()
            dropped = await self._drop_slots(expired_before=cutoff)
        if deleted or dropped:
            await self._store.dispatch(
                "APPLICATION_SLOTS_PRUNED",
                ActionCreators.application_slots_pruned(deleted, cutoff=cutoff, slots=dropped),
            )

    async def _unreachable_sweeper_loop(self) -> None:
        """Run :meth:`prune_unreachable` once the gateway is ready, then daily.

        The first run waits for ready rather than running during
        ``setup_hook``: a fetch that fails while the gateway is up says the
        channel is unreachable, not the host, and every reattach re-drive a
        consumer issues in ``setup_hook`` has finished by then. Errors are
        logged and the loop continues, as the TTL sweeper does.
        """
        try:
            try:
                await self._bot.wait_until_ready()
            except Exception as exc:
                logger.warning(
                    f"Unreachable sweeper could not wait for the gateway ({exc}); "
                    f"no automatic prune runs this session."
                )
                return
            while not self._closed:
                try:
                    await self.prune_unreachable(older_than_days=self.prune_unreachable_after_days)
                except Exception as exc:
                    logger.error(f"Unreachable sweeper error: {exc}", exc_info=True)
                await asyncio.sleep(86400)
        except asyncio.CancelledError:
            return

    # // ========================================( Prune surface )======================================== // #

    async def prune_application(
        self,
        *,
        slot: Optional[str] = None,
        older_than_days: Optional[float] = None,
    ) -> int:
        """Delete application slots, from storage and from the running bot.

        When ``slot`` is given, removes that one slot (any age): its row, any
        write still waiting for it, and its value in memory. When
        ``older_than_days`` is given, deletes rows whose ``expires_at`` passed
        more than that many days ago and drops those slots from memory too. The two
        modes are mutually exclusive. Returns the number of slots deleted from
        storage, and dispatches ``APPLICATION_SLOTS_PRUNED`` only when a slot
        was removed, from storage or from memory.

        Raises ``ValueError`` when both are given. ``older_than_days`` takes an
        int or a float: anything else, a bool included, raises ``TypeError``,
        and a negative or non-finite number ``ValueError``. Both checks run
        whether or not a backend is configured. With ``slot``, raises
        ``RuntimeError`` from an application persistence hook, which runs
        while the write this waits for waits on it.
        """
        if slot is not None and older_than_days is not None:
            raise ValueError("prune_application: pass slot OR older_than_days, not both")
        if older_than_days is not None:
            _check_cutoff_days("prune_application older_than_days", older_than_days)
        backend = self.application.backend
        if backend is None:
            return 0

        if slot is not None:
            # Under the write lock, so a flush already holding the slot's row
            # lands, or puts it back after a failure, before the delete; the
            # slot leaves memory and its waiting write only once the row is
            # gone, so a delete that raises leaves everything as it was.
            ns = getattr(self._middleware, "_ns_application", None)
            writes = ns.writes("prune_application()") if ns is not None else None
            async with writes if writes is not None else contextlib.nullcontext():
                # Its base row and a row per entry: one slot.
                rows = await backend.row_delete(TABLE_APPLICATION_SLOTS, {"slot_name": slot})
                deleted = 1 if rows else 0
                dropped = await self._drop_slots([slot])
            cutoff = None
        elif older_than_days is not None:
            cutoff = _days_ago(older_than_days)
            # Only base rows carry an expiry, so this counts slots.
            async with self._application_writes("prune_application()"):
                deleted = await backend.row_delete_where_lt(
                    TABLE_APPLICATION_SLOTS, "expires_at", cutoff
                )
                await self._remove_orphan_entries()
                dropped = await self._drop_slots(expired_before=cutoff)
        else:
            return 0

        if deleted or dropped:
            await self._store.dispatch(
                "APPLICATION_SLOTS_PRUNED",
                ActionCreators.application_slots_pruned(deleted, cutoff=cutoff, slots=dropped),
            )
        return deleted

    async def prune_registry(
        self,
        *,
        persistence_keys: Optional[list[str]] = None,
        reason: Optional[str] = None,
    ) -> int:
        """Delete cascadeui_persistent_views rows. When ``persistence_keys`` is given,
        only those rows are removed; otherwise clears the whole
        registry (destructive, rarely wanted).

        Rows are chosen by key, so this deletes whatever holds a key at the
        moment it runs, including the row of a panel still running.
        It is meant for a key no live panel holds: retire a live one through
        its own ``exit()``, which retires the registration only while that
        panel owns it, and ask
        ``StateStore.get_active_view(persistence_key=...)`` whether there is
        one. A prune that does take a live panel's row logs a warning.

        Each row is read before its delete and deleted only while it still
        names the message that read found, read again when the key was posted
        again in between, so ``REGISTRY_PRUNED`` names the row deleted. A
        delete that raises, or is cancelled while it waits for the reply, is
        checked by reading the row again, and dispatched when the row is gone.
        A key named twice is pruned once. Nothing is dispatched when nothing
        was deleted; the return value counts the rows this call's deletes
        removed.

        ``reason`` labels the ``REGISTRY_PRUNED`` dispatch so a subscriber can
        tell why a row went. Left unset it defaults to ``"explicit"`` for a
        targeted prune and ``"clear_all"`` for a full wipe. The library's own
        prunes pass ``"gone"`` when a reattach pass or :meth:`prune_unreachable`
        deleted rows whose channel or message returned a 404, and
        ``"unreachable"`` when :meth:`prune_unreachable` deleted rows that
        stayed unreachable past its cutoff. The dispatch's ``source`` names
        the call that pruned: ``"prune_registry"`` for a direct call,
        ``"reattach"`` for a reattach pass, and ``"prune_unreachable"`` for
        the sweep.

        A reattach pass and the sweep both prune through this method, so an
        override sees every prune the library makes. While the pass's call is
        running, a ``super()`` call naming only keys the override was given
        carries the pass's ``source``, and its ``reason`` when the ``super()``
        call passes none (one call per key, a retry, or several through
        ``asyncio.gather``). Any other call (one naming another key, one made
        or still running after the pass's call returns, or one a
        ``REGISTRY_PRUNED`` hook makes) reports ``"prune_registry"``. Those
        ``super()`` calls delete a row only while it still names the message
        the pass checked. The pass reports a key removed when it finds the
        row gone, whether its prune deleted it or the override deleted it
        some other way (also when the pass is cancelled before the override
        returns), and a row still stored is not reported removed, whether or
        not the override raised.

        A row this call knows it deleted is reported. A delete that raises is
        reported only when a second read finds the row gone, so one whose key
        was posted again meanwhile is not. When two prunes race on one row,
        both can report it, so a subscriber should act on a key only
        while the message it recorded matches the one in ``messages``: that
        also skips a deletion of an older post under a key posted again.

        Raises ``TypeError`` for a ``str`` or ``bytes`` ``persistence_keys``,
        which would otherwise be read one character at a time, and for a key
        that is not a ``str``."""
        if isinstance(persistence_keys, (str, bytes)):
            raise TypeError(
                f"prune_registry() persistence_keys takes a list of keys, not a "
                f"{type(persistence_keys).__name__}.\n  Fix: pass [{persistence_keys!r}]."
            )
        if persistence_keys is not None:
            persistence_keys = list(persistence_keys)
            for key in persistence_keys:
                # Keys are stored as text: SQLite would match 123 to "123" and
                # delete the row, while both mirrors, keyed by str, would keep it.
                if not isinstance(key, str):
                    raise TypeError(
                        f"prune_registry() persistence_keys holds str keys, not "
                        f"{type(key).__name__} {key!r}.\n  Fix: pass the key the panel "
                        f"registered under, a str."
                    )
            # Each key once: a repeat would delete a panel posted again between
            # the two, and one call announces one row per key.
            persistence_keys = list(dict.fromkeys(persistence_keys))
        caller = _PRUNE_CALLER.get()
        if not (
            caller is not None
            and caller.running
            and persistence_keys is not None
            and caller.keys.issuperset(persistence_keys)
        ):
            caller = None
        # A labelled call made in a task the walk awaits through gather acts
        # for the walk, so a hook that re-enters the walk is refused there too.
        current = asyncio.current_task()
        walk = None
        if caller is not None:
            walk = caller.task
            caller.acting.add(current)
        with self._prune_in_flight(), _acting_for_caller(current, walk):
            return await self._prune_registry(
                persistence_keys,
                reason if reason is not None or caller is None else caller.reason,
                source=caller.source if caller is not None else "prune_registry",
                caller=caller,
            )

    @contextlib.contextmanager
    def _prune_in_flight(self):
        """Count a prune as running, for :meth:`close` to wait for with the dispatches."""
        ended = asyncio.get_running_loop().create_future()
        self._prunes[ended] = asyncio.current_task()
        try:
            yield
        finally:
            del self._prunes[ended]
            ended.set_result(None)

    async def _prune_as(self, caller: _PruneCaller, persistence_keys: list[str]) -> int:
        """Prune through :meth:`prune_registry` as the walk ``caller`` describes."""
        caller.task = asyncio.current_task()
        token = _PRUNE_CALLER.set(caller)
        try:
            # A copy: an override may consume the list it is given, and the
            # walk reads its own list afterwards.
            return await self.prune_registry(
                persistence_keys=list(persistence_keys), reason=caller.reason
            )
        finally:
            if _destroyed():
                raise
            # A task the call started can outlive it; its prunes are its own,
            # and so are its hooks, which no longer count as the walk's.
            caller.running = False
            _stop_acting_for(caller.acting, caller.task)
            _PRUNE_CALLER.reset(token)

    async def _prune_registry(
        self,
        persistence_keys: Optional[list[str]],
        reason: Optional[str],
        *,
        source: str,
        caller: Optional[_PruneCaller] = None,
    ) -> int:
        """:meth:`prune_registry`, with the ``source`` its dispatch names.

        A walk's call (``caller``) deletes each row only while it still names
        the message the walk verified. Any other call deletes whatever holds
        each key, reading the row first and deleting it only while it is
        unchanged, so the dispatch names the row it deleted.
        """
        backend = self.registry.backend
        if backend is None:
            return 0

        # What REGISTRY_PRUNED reports: each key deleted, with the message its row named.
        pruned: dict[str, dict[str, Optional[str]]] = {}
        deleted = 0
        # The row a delete is out for, read back if the delete raises or is
        # cancelled: it can reach the database and still fail on the way back.
        in_flight: Optional[tuple[str, dict[str, Any]]] = None
        try:
            if persistence_keys is None:
                # Clear all: rare (test cleanup, admin tooling). A row that changed
                # since this read is read again before its delete.
                rows = await backend.row_select(TABLE_PERSISTENT_VIEWS)
                targets = [(r["persistence_key"], r, False) for r in rows]
            elif caller is not None:
                targets = [(key, caller.rows[key], True) for key in persistence_keys]
            else:
                targets = [(key, None, False) for key in persistence_keys]
            for key, row, verified in targets:
                for _attempt in range(_PRUNE_ATTEMPTS):
                    if row is None:
                        # Read from disk: the store's copies already describe
                        # a registration whose flush may not have written it.
                        found = await backend.row_select(
                            TABLE_PERSISTENT_VIEWS, {"persistence_key": key}
                        )
                        if not found:
                            break
                        row = found[0]
                    in_flight = (key, row)
                    removed = await backend.row_delete(
                        TABLE_PERSISTENT_VIEWS, self._row_match(key, row)
                    )
                    in_flight = None
                    if removed:
                        deleted += 1
                        pruned[key] = self._pruned_message(row)
                        break
                    if verified:
                        # Posted again since the walk checked it: not the
                        # walk's to delete.
                        break
                    row = None
                else:
                    logger.warning(
                        f"prune_registry left {key!r}: its row changed between each of "
                        f"{_PRUNE_ATTEMPTS} reads and the delete that followed."
                    )
        except (Exception, asyncio.CancelledError) as error:
            # A second cancel during the read-back still leaves the rows
            # deleted so far to be recorded and announced.
            cancelled: Optional[asyncio.CancelledError] = None
            if in_flight is not None:
                key, row = in_flight
                # The delete may or may not have reached the row; a row that is
                # gone is reported, though another prune may report it too. A
                # second cancel waits for the read, which is bounded.
                read, cancelled = await _finish_holding_cancels(self._delete_landed(key))
                # A read cancelled on its own (a program's end) says nothing.
                if not read.cancelled() and read.result():
                    pruned[key] = self._pruned_message(row)
            # The rows deleted before the failure are gone from disk, so they
            # leave the mirrors and are announced before the error goes on.
            if pruned:
                try:
                    await self._record_pruned(
                        pruned,
                        reason,
                        persistence_keys,
                        source,
                        caller,
                        cancelled=cancelled is not None
                        or isinstance(error, asyncio.CancelledError),
                    )
                except Exception as exc:
                    logger.warning(
                        f"Could not announce {len(pruned)} registry row(s) pruned before "
                        f"the prune failed: {exc}",
                        exc_info=exc,
                    )
            if cancelled is not None:
                raise cancelled
            raise
        await self._record_pruned(pruned, reason, persistence_keys, source, caller)
        return deleted

    @staticmethod
    def _pruned_message(row: dict) -> dict[str, Optional[str]]:
        """The message and channel a registry row read from disk names.

        Ids are strings, as the store's mirror holds them; a missing one is
        ``None``.
        """
        return {
            field: None if row.get(field) is None else str(row[field])
            for field in ("message_id", "channel_id")
        }

    @staticmethod
    def _is_pruned_row(row: Optional[dict[str, Any]], message: dict[str, Optional[str]]) -> bool:
        """Whether ``row``, a registry row or the store's entry for one, is the row a prune deleted.

        Read by message id, as an unregister is; a row naming none is taken
        to be the deleted one.
        """
        if row is None or row.get("message_id") is None:
            return True
        return str(row["message_id"]) == message.get("message_id")

    def _drop_boot_rows(self, gone: dict[str, dict[str, Optional[str]]]) -> None:
        """Drop each deleted row from the boot mirror, matched by its message.

        A key posted again whose write is still queued names another message,
        and its entry stays: a reattach walks this mirror.
        """
        self._registry_rows = [
            r
            for r in self._registry_rows
            if r.get("persistence_key") not in gone
            or not self._is_pruned_row(r, gone[r["persistence_key"]])
        ]

    @staticmethod
    def _row_match(persistence_key: str, row: dict[str, Any]) -> dict[str, Any]:
        """The delete clause for ``persistence_key``'s row while it names ``row``'s message.

        A missing id is left out: SQL's ``= NULL`` matches nothing.
        """
        where: dict[str, Any] = {"persistence_key": persistence_key}
        for field in ("message_id", "channel_id"):
            if row.get(field) is not None:
                where[field] = row[field]
        return where

    @staticmethod
    def _names_same_message(current: dict[str, Any], before: dict[str, Any]) -> bool:
        """Whether two reads of one key's row name the same message."""
        return current.get("channel_id") == before.get("channel_id") and current.get(
            "message_id"
        ) == before.get("message_id")

    def _refresh_registry_row(self, persistence_key: str, row: dict[str, Any]) -> None:
        """Replace the boot mirror's copy of a row rewritten on disk.

        A later pass then fetches the message the row points at now. A key the
        mirror does not hold is not added: the mirror bounds what a reattach
        re-drive walks, and a row this process never mirrored stays outside it.
        """
        for i, r in enumerate(self._registry_rows):
            if r.get("persistence_key") == persistence_key:
                self._registry_rows[i] = dict(row)
                return

    async def _delete_landed(self, persistence_key: str) -> bool:
        """Whether a delete that raised removed ``persistence_key``'s row anyway.

        Only an absent row answers yes. A row naming another message may be a
        post that replaced the row the delete never reached, and a read that
        fails or times out says nothing either.
        """
        try:
            current = await _bounded_wait(
                self.registry.backend.row_select(
                    TABLE_PERSISTENT_VIEWS, {"persistence_key": persistence_key}
                ),
                _READ_BACK_SECONDS,
            )
        except Exception as exc:
            logger.debug(f"Could not re-read {persistence_key!r} after a failed delete: {exc}")
            return False
        return not current

    @staticmethod
    def _log_prune_outcome(
        label: str,
        during: str,
        next_run: str,
        total: int,
        removed: int,
        left: list[str],
        failure: Optional[Exception],
    ) -> None:
        """Warn about a walk's prune that left rows behind or raised."""
        if left:
            cause = f": {failure}" if failure is not None else " although prune_registry() returned"
            logger.warning(
                f"{len(left)} of {total} {label} row(s) were not pruned{during}{cause}. {next_run}",
                exc_info=failure,
            )
        elif failure is not None:
            logger.warning(
                f"{removed} {label} row(s) were pruned{during}, but the prune then raised: "
                f"{failure}",
                exc_info=failure,
            )

    async def _what_the_prune_left(
        self,
        keys: list[str],
        verified: dict[str, dict[str, Any]],
        caller: _PruneCaller,
    ) -> tuple[list[str], list[str], list[str]]:
        """Split a walk's pruned keys into removed, posted again, and left.

        A key the walk's prune reported deleting is removed. Any other key is
        read back. No row means it went: the walk reports it under its own
        ``source`` and lists it removed, whoever deleted it (another prune
        that deleted it reports it as well). A row naming another message
        means the panel was posted again under the key; the verified row, or a
        read that fails, means it is still there. With no backend nothing is
        stored, so every key is removed.
        """
        backend = self.registry.backend
        if backend is None:
            return list(keys), [], []
        removed: list[str] = []
        reposted: list[str] = []
        left: list[str] = []
        found: dict[str, dict[str, Optional[str]]] = {}
        held: Optional[asyncio.CancelledError] = None
        try:
            for key in keys:
                if key in caller.deleted:
                    removed.append(key)
                    continue
                # A cancel waits for the key being read, then stops the walk.
                read, held = await _finish_holding_cancels(
                    _bounded_wait(
                        backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": key}),
                        _READ_BACK_SECONDS,
                    )
                )
                failure = asyncio.CancelledError() if read.cancelled() else read.exception()
                if failure is not None:
                    logger.debug(f"Could not re-read {key!r} after its prune: {failure!r}")
                    left.append(key)
                elif not read.result():
                    found[key] = self._pruned_message(verified[key])
                    # Into the record too, so a reattach pass cut off later
                    # still lists it; a copy, since the announcement hands
                    # found to hooks.
                    caller.deleted[key] = dict(found[key])
                    removed.append(key)
                elif not self._names_same_message(read.result()[0], verified[key]):
                    self._refresh_registry_row(key, read.result()[0])
                    reposted.append(key)
                else:
                    left.append(key)
                if held is not None:
                    break
        finally:
            if _destroyed():
                raise
            # Announced even when a cancel cuts the read-back short: a row an
            # override deleted its own way has no other report.
            await self._report_found_gone(
                found, caller.reason, keys, caller.source, cancelled=held is not None
            )
        if held is not None:
            raise held
        return removed, reposted, left

    async def _gone_after_cut(
        self, keys: list[str], verified: dict[str, dict[str, Any]], caller: _PruneCaller
    ) -> None:
        """Report what a walk's prune deleted before a cancel cut it off.

        An override can delete rows its own way before the cancel lands, and
        nothing else reports them. One bounded read of the registry finds the
        keys not yet recorded whose rows are gone; they join the record and
        are dispatched under the walk's ``source``. A second cancel waits for
        the read. The caller raises its own cancel afterwards.
        """
        backend = self.registry.backend
        unknown = [key for key in keys if key not in caller.deleted]
        if backend is None or not unknown:
            return
        read, _ = await _finish_holding_cancels(
            _bounded_wait(backend.row_select(TABLE_PERSISTENT_VIEWS), _READ_BACK_SECONDS)
        )
        if read.cancelled() or read.exception() is not None:
            failure = asyncio.CancelledError() if read.cancelled() else read.exception()
            logger.debug(f"Could not read the registry back after a cut prune: {failure!r}")
            return
        stored = {row.get("persistence_key") for row in read.result()}
        found = {key: self._pruned_message(verified[key]) for key in unknown if key not in stored}
        caller.deleted.update({key: dict(message) for key, message in found.items()})
        await self._report_found_gone(found, caller.reason, keys, caller.source, cancelled=True)

    async def _report_found_gone(
        self,
        found: dict[str, dict[str, Optional[str]]],
        reason: str,
        keys: list[str],
        source: str,
        *,
        cancelled: bool = False,
    ) -> None:
        """Dispatch rows a walk found deleted, logging a dispatch that fails."""
        if not found:
            return
        try:
            await self._record_pruned(found, reason, keys, source, cancelled=cancelled)
        except Exception as exc:
            logger.warning(
                f"Could not announce {len(found)} registry row(s) found deleted: {exc}",
                exc_info=exc,
            )

    async def _record_pruned(
        self,
        pruned: dict[str, dict[str, Optional[str]]],
        reason: Optional[str],
        persistence_keys: Optional[list[str]],
        source: str,
        caller: Optional[_PruneCaller] = None,
        *,
        cancelled: bool = False,
    ) -> None:
        """Drop pruned rows from both mirrors and dispatch ``REGISTRY_PRUNED``.

        A walk's call records them for the walk first: the rows are gone
        whether or not the dispatch goes through. A call still finishing after
        the walk's call returned is the override's own: it is dispatched with
        ``source="prune_registry"`` and the walk lists the key by what its
        read-back found. Nothing is dispatched for an empty ``pruned``.

        A cancel arriving while the dispatch runs waits for it to end, for at
        most ``_ANNOUNCE_HOLD_SECONDS``; past that the cancel goes on and the
        dispatch keeps running, and :meth:`close` waits for it. With
        ``cancelled`` the caller already holds a cancel, so the hold starts at
        once and this returns, past it, for the caller to raise that cancel.
        """
        if not pruned:
            return
        if caller is not None and not caller.running:
            caller, source = None, "prune_registry"
        if caller is not None:
            caller.deleted.update({key: dict(message) for key, message in pruned.items()})
        # Drop the pruned rows from this process's mirror. Without it a later
        # reattach() re-drive walks rows whose messages are already gone and
        # spends one HTTP fetch per dead row per pass, which is the same cost
        # the unreachable stamp exists to stop paying.
        self._drop_boot_rows(pruned)
        # Matched by store ownership rather than by a lookup for the panel
        # instance, since a pushed child holds its panel's key through
        # _registry_message_id. Losing the row leaves the panel live now and
        # absent after the next restart, which nothing else reports.
        live = self._store._live_persistence_keys()
        mirror = self._store.state.get("persistent_views", {})
        held = sorted(
            key
            for key in pruned
            if key in live and self._is_pruned_row(mirror.get(key), pruned[key])
        )
        if held:
            logger.warning(
                f"prune_registry deleted the registration of {len(held)} live "
                f"panel(s) ({', '.join(map(repr, held))}); each stays on screen "
                f"now and is not restored after a restart. prune_registry matches "
                f"by key, so it is meant for a key no live panel holds: exit() "
                f"retires a live one, and get_active_view(persistence_key=...) "
                f"says whether there is one."
            )

        # The dispatch runs in a task of its own, so a cancel of this prune
        # cannot cut it between the mirror drop above and its last hook. That
        # task starts with _PRUNE_CALLER unset, so a prune a hook makes (and
        # any task the dispatch or a hook starts) is its own. It also starts
        # outside any batch the caller opened, since that batch's exit would
        # run the hooks in the caller's task, where the cancel lands.
        action = ActionCreators.registry_pruned(
            len(pruned),
            reason or ("explicit" if persistence_keys is not None else "clear_all"),
            keys=list(pruned),
            source=source,
            messages=pruned,
        )
        recorded = asyncio.Event()
        token = _PRUNE_CALLER.set(None)
        batches = _ACTIVE_BATCHES.set(())
        try:
            announcement = asyncio.ensure_future(self._announce(recorded, action))
        finally:
            if _destroyed():
                raise
            _ACTIVE_BATCHES.reset(batches)
            _PRUNE_CALLER.reset(token)
        self._announcements.add(announcement)
        announcement.add_done_callback(self._announcements.discard)
        # Its hooks act for this prune's caller while the caller waits: a
        # hook re-entering a walk, or a turn the caller holds, is refused
        # rather than left waiting on the caller forever.
        with _acting_for_caller(announcement):
            recorded.set()
            announcement, held = await _finish_holding_cancels(
                announcement, hold=_ANNOUNCE_HOLD_SECONDS, cancelled=cancelled
            )
        if announcement.done() and held is None:
            announcement.result()
            return
        if not announcement.done():
            logger.warning(
                f"REGISTRY_PRUNED for {len(pruned)} pruned row(s) was still running "
                f"{_ANNOUNCE_HOLD_SECONDS:g}s after the prune that dispatched it was "
                f"cancelled; the dispatch keeps running, and the cancel is raised now."
            )
        announcement.add_done_callback(_log_late_announcement)
        if held is not None:
            raise held

    async def _announce(self, recorded: asyncio.Event, action: dict[str, Any]) -> None:
        """Dispatch ``REGISTRY_PRUNED`` once its caller is recorded.

        A task factory that starts tasks eagerly runs this inside
        ``ensure_future``, before the caller can record that the hooks act
        for it; waiting on ``recorded`` holds the hooks until then.
        """
        await recorded.wait()
        await self._store.dispatch("REGISTRY_PRUNED", action)

    async def prune_unreachable(self, *, older_than_days: float) -> dict[str, Any]:
        """Delete registry rows that have stayed unreachable past a cutoff.

        Candidates are rows carrying a ``first_unreachable_at`` stamp, set
        when a reattach pass cannot fetch the row's channel or message for a
        non-definitive reason and cleared when a reattach pass fetches it.
        Every candidate is re-verified against Discord before anything is
        deleted:

        - the fetch succeeds: the row is kept, its stamp replaced with the
          time of this check, and its panel restored as a :meth:`reattach`
          pass restores it, which clears the stamp (``recovered``). A row
          whose restore fails or is cut off keeps the new stamp (``kept``),
          so the next sweep tries it again and its age counts from now;
        - ``discord.NotFound``: deleted whatever its age (``pruned``), the
          same definitive verdict a reattach pass already prunes on;
        - still unreachable: deleted only when the stamp predates the cutoff
          (``pruned``), kept otherwise (``kept``). A row rewritten mid-pass
          (including one posted again under its key while the prune runs),
          or one whose pre-delete re-read failed at the backend, is kept too:
          neither verdict describes the row as it stands. So is a row whose
          re-check got no verdict on the message (no answer, a rate limit, a
          server error): only ``Forbidden``, or a channel that cannot hold
          messages, counts as still unreachable.

        Re-verifying is what makes this safe to run. A stamp records one
        observation, so a host that simply has not rebooted for a month
        carries a month-old stamp on the strength of a single failure. The
        second look turns that into "unreachable then, and unreachable now",
        and guarantees a row that answers today cannot be deleted.

        Returns ``{"pruned": [...], "gone": [...], "recovered": [...],
        "kept": [...], "messages": {...}}``. The lists hold persistence keys;
        ``gone`` lists the pruned keys whose channel or message returned a
        404, and ``messages`` maps every pruned key to the ``message_id`` and
        ``channel_id`` its row named, in the same shape as
        ``reattach_removed_messages``. The deletions dispatch ``REGISTRY_PRUNED`` with
        ``source="prune_unreachable"``: one with ``reason="gone"`` for those,
        as a reattach pass reports them, and one with ``reason="unreachable"``
        for the rows that aged past the cutoff.

        A row whose key a live panel in this process holds is kept: the panel
        owns the key, so a failed fetch says nothing about whether its row
        should go. Serialized with :meth:`reattach`, the other
        walk that acts on registry rows.

        A deletion that fails part way is logged as a warning, not raised: the
        sweep reports the rows deleted before the failure under ``pruned`` and
        ``messages`` (and under ``gone`` when their message returned a 404)
        and the rest under ``kept``, and still restores the recovered panels.

        ``older_than_days`` takes an int or a float. Raises ``TypeError`` for
        anything else, a bool included, ``ValueError`` for a negative or
        non-finite number, and ``RuntimeError`` when the middleware was built
        without ``bot=``, since re-verification needs the client. A registry
        with no backend returns the empty summary.
        """
        _check_cutoff_days("prune_unreachable older_than_days", older_than_days)

        summary: dict[str, Any] = {
            "pruned": [],
            "gone": [],
            "recovered": [],
            "kept": [],
            "messages": {},
        }
        backend = self.registry.backend
        if backend is None:
            return summary
        if self._bot is None:
            raise RuntimeError(
                "prune_unreachable() requires a middleware constructed with bot=; "
                "without a client there is nothing to re-verify against, and without "
                "one no reattach pass runs, so no rows are ever stamped."
            )

        return await self._serialized_walk(
            "prune_unreachable",
            lambda: self._prune_unreachable_pass(older_than_days, summary),
        )

    async def _prune_unreachable_pass(
        self, older_than_days: float, summary: dict[str, Any]
    ) -> dict[str, Any]:
        backend = self.registry.backend
        # From disk, never the in-memory mirror: a re-send in this process
        # clears the stamp on disk without refreshing the copy, and the
        # destructive path has to read the authority.
        rows = await backend.row_select(TABLE_PERSISTENT_VIEWS)
        # The process running a panel's shard checks it, as it restores it.
        stamped = [
            r
            for r in rows
            if r.get("first_unreachable_at") is not None
            and not _on_other_shard(self._bot, r.get("guild_id"))
        ]
        live_keys = self._store._live_persistence_keys()
        summary["kept"].extend(
            r["persistence_key"] for r in stamped if r["persistence_key"] in live_keys
        )
        candidates = [r for r in stamped if r["persistence_key"] not in live_keys]
        if not candidates:
            return summary

        cutoff = _days_ago(older_than_days)
        kill: list[str] = []
        gone: set[str] = set()
        # The messages fetched below belong to this client.
        bot = self._bot

        # Bounded fan-out, the same shape the reattach pass uses for the same
        # two fetches: this walk holds the registry lock, and its candidate
        # set is largest exactly when an outage or a permission change stamped
        # rows in bulk. Verdicts stay serial below, in row order.
        sem = asyncio.Semaphore(self.restore_concurrency)

        async def _verify(row: dict[str, Any]) -> tuple[Optional[Any], list[str], bool]:
            removed_scratch: list[str] = []
            unanswered: list[str] = []
            try:
                async with sem:
                    fetched = await self._fetch_restore_message(
                        row, removed_scratch, [], unanswered
                    )
            except Exception as exc:
                # Reported as unverified, not as a failed fetch: an aged row
                # whose re-check never produced an answer would otherwise fall
                # through to the cutoff below and be deleted on no evidence.
                if _bot_closed(bot) and _refused_by_closed_session(exc):
                    logger.debug(
                        f"Left {row.get('persistence_key')!r} for the next bot: its bot closed"
                    )
                    return None, [], False
                logger.warning(
                    f"Re-verifying {row.get('persistence_key')!r} for the unreachable "
                    f"sweep failed; keeping the row: {exc}",
                    exc_info=exc,
                )
                return None, [], False
            # A re-check Discord never answered, or answered with a rate limit
            # or a server error, says nothing about the message, so the row is
            # kept like an unverified one.
            return fetched, removed_scratch, not unanswered

        verified = await asyncio.gather(*(_verify(row) for row in candidates))

        # Persistence key -> the (channel, message) the re-check fetched.
        recovered: dict[str, tuple] = {}
        for row, (fetched, removed_scratch, checked) in zip(candidates, verified):
            key = row.get("persistence_key")
            if not checked:
                summary["kept"].append(key)
            elif fetched is not None:
                recovered[key] = fetched
            elif removed_scratch:
                # A definitive 404. Age is irrelevant; the message is gone.
                kill.append(key)
                gone.add(key)
            elif row["first_unreachable_at"] <= cutoff:
                kill.append(key)
            else:
                summary["kept"].append(key)

        if recovered:
            # These messages answered, so the old age no longer describes their
            # rows: a new one starts now, before anything below can be cut off.
            # The restore clears it for each panel it brings back.
            await self._write_unreachable_stamps(list(recovered), int(time.time()), start_over=True)

        if kill:
            # Re-read before deleting -- see _confirm_unchanged for why. The
            # reattach pass guards this same shape on its own 404s; this is
            # the second destructive caller and needs the identical guard.
            verdicted = {r["persistence_key"]: r for r in candidates}
            done: set[str] = set()
            confirmed, rewritten, unverified, vanished = await self._confirm_unchanged(
                kill, verdicted
            )
            summary["kept"].extend(rewritten)
            # Unverified means the re-read itself failed, so the verdict was
            # never checked against the live row. Kept, not pruned: deleting
            # on an unread verdict is the blindness the re-read prevents.
            summary["kept"].extend(unverified)
            groups = (
                ("gone", "gone", lambda key: key in gone),
                ("unreachable", "aged", lambda key: key not in gone),
            )
            # Deleted by another hand since the fetch: pruned, and dispatched
            # under the sweep's source too. Both groups' rows go out before any
            # prune can be cut off, since no later walk finds a row already off
            # disk, and a cancel during one report still lets the other go out.
            cut: Optional[BaseException] = None
            for reason, _label, group in groups:
                before = [key for key in vanished if group(key)]
                if not before:
                    continue
                done.update(before)
                try:
                    await self._report_found_gone(
                        {key: self._pruned_message(verdicted[key]) for key in before},
                        reason,
                        before,
                        "prune_unreachable",
                        cancelled=cut is not None,
                    )
                except asyncio.CancelledError as exc:
                    cut = cut or exc
            if cut is not None:
                raise cut
            for reason, label, group in groups:
                keys = [key for key in confirmed if group(key)]
                if not keys:
                    continue
                caller = _PruneCaller(
                    "prune_unreachable", {key: verdicted[key] for key in keys}, reason
                )
                failure: Optional[Exception] = None
                try:
                    await self._prune_as(caller, keys)
                except asyncio.CancelledError:
                    await self._gone_after_cut(keys, verdicted, caller)
                    raise
                except Exception as exc:
                    # Reported, not raised, so the other group and the
                    # recovered panels still run.
                    failure = exc
                removed, reposted, left = await self._what_the_prune_left(keys, verdicted, caller)
                done.update(removed)
                summary["kept"].extend(reposted + left)
                self._log_prune_outcome(
                    label,
                    "",
                    "The next sweep checks them again.",
                    len(keys),
                    len(removed),
                    left,
                    failure,
                )
            pruned = [key for key in kill if key in done]
            summary["pruned"].extend(pruned)
            summary["gone"].extend(key for key in pruned if key in gone)
            # Each message as the sweep confirmed it against disk, just before
            # the prune.
            summary["messages"].update(
                {key: self._pruned_message(verdicted[key]) for key in pruned}
            )

        restored: set[str] = set()
        if recovered and (self._bot is not bot or _bot_closed(bot)):
            # Messages fetched through a client that has closed would carry its
            # closed session into every edit. The rows stay for the next bot.
            logger.debug(
                f"Left {len(recovered)} recovered panel(s) for the next bot: "
                f"the bot closed during the sweep"
            )
        elif recovered:
            # The message answers again, so its panel comes back now instead of
            # at the next restart, onto the message just fetched: the restore
            # fetches nothing, so it prunes nothing, and every deletion in a
            # sweep is the sweep's own. Inside this walk, which already holds
            # the lock a reattach() re-drive would wait on.
            try:
                restore = await self._reattach_pass(prefetched=recovered)
            except Exception as exc:
                logger.warning(
                    f"Restoring {len(recovered)} recovered panel(s) failed: {exc}. "
                    f"The next sweep, reattach(), or a restart restores them.",
                    exc_info=exc,
                )
            else:
                restored = set(restore["restored"])
                # A row the restore never took up (a panel in this process
                # holds its key, this process never read the row, or the
                # bot closed first) is not the sweep's to restore, and its
                # message answered.
                tried = restored | set(restore["skipped"]) | set(restore["failed"])
                untried = [key for key in recovered if key not in tried]
                if untried:
                    await self._write_unreachable_stamps(untried, None)
        # A row whose panel did not come back keeps the new stamp, so the next
        # sweep tries the restore again.
        summary["recovered"].extend(key for key in recovered if key in restored)
        summary["kept"].extend(key for key in recovered if key not in restored)

        logger.info(
            f"prune_unreachable: {len(summary['pruned'])} pruned, "
            f"{len(summary['recovered'])} recovered, {len(summary['kept'])} kept (inside "
            f"the {older_than_days}d cutoff, not confirmed unreachable, or not deleted)."
        )
        logger.debug(f"prune_unreachable keys: {summary}")
        return summary

    # // ========================================( Shutdown )======================================== // #

    async def flush_all(self) -> None:
        """Write every namespace's pending changes now, and return once they are written.

        Call from devtools or operator-facing commands that want an immediate
        disk write without tearing the manager down. No-op for a manager
        built outside the middleware, which owns the buffers this drains.
        """
        self._refuse_from_hook("flush_all()")
        if self._middleware is not None:
            await self._middleware._flush_all()

    def _refuse_from_hook(self, method: str) -> None:
        """Raise when called from a persistence hook, whose flush ``method`` would wait on."""
        for name in ("_ns_registry", "_ns_application"):
            ns = getattr(self._middleware, name, None)
            if ns is not None:
                ns.refuse_own_writer(method)

    async def close(self) -> None:
        """Flush the middleware, then close every unique backend.

        Ordering matters: the middleware must drain its dirty buffers
        *before* the backends close, or in-flight writes get lost when
        the connection underneath them goes away. The middleware sets its
        closed flag first, so a change arriving during the final flush is
        held for a reopen instead of scheduling a write.

        Safe to call twice, and from two tasks at once: the second waits
        for the first. One misbehaving backend is logged and does not
        block the others from closing cleanly. A ``REGISTRY_PRUNED``
        dispatch still running, or a prune in flight in another task, is
        waited for first, for at most five seconds, since a hook may write
        through the backends; a sweep cut during a delete reads that row
        back first, which can add up to five seconds more.

        Raises ``RuntimeError`` from a persistence hook, which runs while the
        flush this waits for waits on it; the hook schedules it as a task.
        """
        self._refuse_from_hook("close()")
        # Counted even when already closed: a change after this close does not
        # reopen persistence on a later event loop by itself.
        self._closes_asked += 1
        reopening = self._reopening
        if (
            reopening is not None
            and not reopening.done()
            and reopening is not asyncio.current_task()
            and reopening.get_loop() is asyncio.get_running_loop()
        ):
            # A change just before this close reopened persistence on a new
            # event loop: it opens, and this close then writes the change.
            await asyncio.wait([reopening])
        async with self._lifecycle_lock():
            if self._closed:
                return
            await self._close_now()

    def _lifecycle_lock(self) -> asyncio.Lock:
        """The lock :meth:`close` and :meth:`_reopen` share."""
        return self._loop_lock("lifecycle")

    def _loop_lock(self, name: str) -> asyncio.Lock:
        """The lock kept under ``name``, made for the running loop.

        A bot run twice through ``asyncio.run`` uses two loops, and a lock
        one loop waited on refuses the other.
        """
        loop = asyncio.get_running_loop()
        held = self._loop_locks.get(name)
        if held is None or held[0] is not loop:
            held = (loop, asyncio.Lock())
            self._loop_locks[name] = held
        return held[1]

    async def _close_now(self) -> None:
        self._close_started = True
        # Cancel the sweepers first. Each sleeps between runs, and a cut sweep
        # drains no buffer: rows it had not reached stay for the next boot, a
        # restore it cuts off rolls its view back, and rows it deleted are
        # announced before the cancel goes on (see _record_pruned). They are
        # waited for below, with the dispatches whose hold they may be in.
        sweepers = []
        for field in ("_ttl_sweeper_task", "_unreachable_sweeper_task"):
            task = getattr(self, field)
            if task is None:
                continue
            task.cancel()
            sweepers.append(task)
            setattr(self, field, None)
        # The slot reload too, unless this close runs inside it (a hook of its
        # announcement): it stops at its next check of the close.
        reload, self._reload_task = self._reload_task, None
        if reload is not None and not _is_own_task(reload):
            reload.cancel()
            sweepers.append(reload)

        # Cancel any post-ready restore renders still waiting on the gateway
        # (or mid-render) when shutdown begins. Iterate a copy -- the done
        # callback discards from the set as each cancelled task settles. One
        # this close runs inside (a hook of a prune an on_restore made) is
        # left to finish once the close returns.
        for task in list(self._post_ready_restore_tasks):
            if _is_own_task(task):
                continue
            task.cancel()
            await _settle(task)
        self._post_ready_restore_tasks.clear()

        # One deadline covers sweeps and dispatches: a cancelled sweep holds its
        # cancel while its dispatch runs, and the settle below waits out a sweep
        # cut during a delete. A sweep, prune, or dispatch this close runs inside
        # (a hook that closes the bot) waits on this close, so it is not waited for.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _ANNOUNCE_HOLD_SECONDS
        while True:
            waiting = {
                task
                for task in (*sweepers, *self._announcements)
                if not task.done() and not _is_own_task(task)
            }
            waiting.update(
                ended
                for ended, task in self._prunes.items()
                if not ended.done() and not _is_own_task(task)
            )
            remaining = deadline - loop.time()
            if not waiting or remaining <= 0:
                break
            # Woken by each one that ends, since a cut sweep can start the
            # dispatch for rows it deleted after this wait began.
            await asyncio.wait(waiting, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
        for task in sweepers:
            if not _is_own_task(task):
                await _settle(task)
        # Counted after the sweepers settle, since a sweep cut during its
        # read-back waits for its own dispatch.
        running = [
            task for task in self._announcements if not task.done() and not _is_own_task(task)
        ]
        if running:
            logger.warning(
                f"{len(running)} REGISTRY_PRUNED dispatch(es) still running after "
                f"{_ANNOUNCE_HOLD_SECONDS:g}s; persistence closed without them."
            )

        if self._middleware is not None:
            try:
                await self._middleware._flush_for_close()
            except Exception as exc:
                logger.error(f"Error closing persistence middleware: {exc}")

        await self._close_backends()

        self._closed = True
        logger.debug("PersistenceManager closed")

    async def _close_backends(self) -> None:
        for backend in self._unique_backends.values():
            try:
                await _bounded_wait(backend.close(), _BACKEND_CLOSE_SECONDS)
            except asyncio.TimeoutError:
                logger.warning(
                    f"Closing {type(backend).__name__} timed out after at most "
                    f"{_BACKEND_CLOSE_SECONDS:g} seconds; persistence closed without it."
                )
            except Exception as exc:
                logger.error(f"Error closing {type(backend).__name__}: {exc}")

    async def _reopen(self) -> bool:
        """Open the backends again after :meth:`close`; ``True`` when it did.

        The middleware calls this when ``setup_middleware`` runs again (the
        new bot a restart in the same process builds) and when a close finds
        a restart began while it ran. It waits out a close still running,
        since a restart command closes from its own task. State is still in
        memory, so nothing is rehydrated and no migration runs; the sweepers
        are restarted by the caller.
        """
        async with self._lifecycle_lock():
            if not (self._closed or self._close_started):
                return False
            self._initialized = False
            try:
                await self.initialize_backends()
            except GeneratorExit:
                raise
            except BaseException:
                # A backend that opened before another failed would keep a
                # SQLite worker thread alive with nothing left to close it.
                await self._close_backends()
                raise
            self._closed = False
            self._close_started = False
        logger.debug("PersistenceManager reopened")
        if self._hears_writes:
            # Notifications sent while persistence was closed were not heard.
            self._reload_all = True
            self._start_reload()
        return True
