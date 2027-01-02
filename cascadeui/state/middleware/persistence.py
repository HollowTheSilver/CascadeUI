"""Fan-out persistence middleware for the two-namespace architecture.

One middleware instance routes every dispatched action to its owning
namespace (registry, application), accumulates dirty rows per key, and
schedules per-namespace debounced flushes.

Design contracts:

- **Per-key accumulation.** The middleware tracks dirty rows by their
  primary key (``persistence_key``, or a slot's name and entry) so a
  concurrent burst on the same row collapses into one upsert. Deletes are
  tracked alongside; a key whose new rows are in the same write keeps its
  old ones until those have landed.
- **Per-namespace windows with max-age ceiling.** Registry writes fire
  immediately; application writes debounce at 2s with a 10s ceiling.
  Steady traffic that never hits the idle window still flushes when
  ``max_age`` expires.
- **Opt-in filter at the dispatch seam.** Only slots declared persistent
  reach the backend, by whichever route
  :func:`~cascadeui.state.slots.is_persistent_slot` documents. Everything
  else is skipped at routing time and the middleware never schedules a
  task for it. This mirrors the opt-in model used by ``PersistentView``.
- **Direct task ownership.** Flush tasks are created via
  ``asyncio.create_task`` and tracked on the middleware itself. Cancel
  unwinds through asyncio's own coroutine driver so shutdown leaves no
  orphaned coroutines.
- **Exponential backoff retry.** Failed flushes re-enqueue dirty rows
  and schedule a retry with backoff capped at 60s. A write still running
  after 30 seconds fails the same way. After ``MAX_RETRIES`` consecutive
  failures the namespace logs CRITICAL and resets its counter; the rows
  stay in memory, and the next change to a saved slot or row writes them.
- **Observability hooks.** The middleware fires ``on_flush`` and
  ``on_error`` on the manager so devtools or operator tooling can
  observe write cadence without scraping logs.
"""

# // ========================================( Modules )======================================== // #


import asyncio
import contextvars
import functools
import json
import logging
import signal
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Optional

from ...persistence._slot_rows import (
    _base_text,
    _entry_texts,
    _has_row,
    _rowless,
    _SlotRecord,
    _stored_key,
)
from ...persistence.manager import (
    _NON_PERSISTABLE_KWARGS,
    _validate_prune_unreachable_after_days,
    _validate_restore_concurrency,
)
from ...persistence.protocols import PersistenceBackend
from ...persistence.schema import (
    CURRENT_SCHEMA_VERSIONS,
    SLOT_BASE_KEY,
    SLOT_KEY_COLUMNS,
    TABLE_APPLICATION_SLOTS,
    TABLE_PERSISTENT_VIEWS,
)
from ...utils.deprecation import refuse_removed
from ...utils.hooks import await_maybe
from ...utils.overrides import check_private_names
from ...utils.tasks import _bounded_wait, _destroyed
from ..store import _ON_COMMIT, _WrittenInPlace
from ..types import Action, StateData

if TYPE_CHECKING:
    from ...persistence.config import ApplicationPersistence, RegistryPersistence
    from ...persistence.manager import PersistenceManager

logger = logging.getLogger(__name__)


# // ========================================( Constants )======================================== // #


# Built-in actions with nothing to save: views and sessions rebuild from registry
# rows, navigation is ephemeral, INSPECTOR_PURGED_STALE clears transient logs, the
# *_PRUNED actions report deletes already made, and APPLICATION_SLOTS_RELOADED
# reports what another process wrote. Left out: UNDO, REDO and SCOPED_UPDATE change
# slots, and the persistent-view actions write the registry.
_BOOKKEEPING_ACTIONS = frozenset(
    {
        "SESSION_CREATED",
        "SESSION_UPDATED",
        "VIEW_CREATED",
        "VIEW_UPDATED",
        "VIEW_DESTROYED",
        "COMPONENT_INTERACTION",
        "MODAL_SUBMITTED",
        "NAVIGATION_PUSH",
        "NAVIGATION_POP",
        "NAVIGATION_REPLACE",
        "BATCH_COMPLETE",
        "INSPECTOR_PURGED_STALE",
        "APPLICATION_SLOTS_PRUNED",
        "APPLICATION_SLOTS_RELOADED",
        "REGISTRY_PRUNED",
    }
)


# Flush tasks live on ``PersistenceMiddleware._tasks`` via ``_spawn``, not
# ``TaskManager``: their debounce, retry, and cancel-on-close are local here.

# How long a manager call waits for a namespace's writes while a persistence
# hook holds them before the wait is logged as one that may never end.
_HOOK_WAIT_WARN_SECONDS = 30.0


_CONTAINERS = (dict, list, tuple)


def _entries(container: Any) -> Any:
    """An iterator of a dict's ``(key, item)`` pairs, or a list's ``(index, item)`` pairs."""
    return iter(container.items()) if isinstance(container, dict) else iter(enumerate(container))


def _non_string_key(value: Any) -> Optional[tuple]:
    """The first dict key in ``value`` that is not a ``str``, with its path and dict, or ``None``.

    Walked with a stack: from Python 3.12 ``json.dumps`` writes values nested
    past the recursion limit, and a recursive walk would raise on them.
    """
    if not isinstance(value, _CONTAINERS):
        return None
    # A frame per container: its entry iterator, the container, and the trail
    # of keys and indexes that reached it, as (parent trail, step) pairs.
    stack = [(_entries(value), value, None)]
    while stack:
        entries, container, trail = stack[-1]
        keyed = isinstance(container, dict)
        for step, item in entries:
            if keyed and not isinstance(step, str):
                steps = []
                while trail is not None:
                    trail, part = trail
                    steps.append(f"[{part!r}]")
                return step, "".join(reversed(steps)), container
            if isinstance(item, _CONTAINERS):
                stack.append((_entries(item), item, (trail, step)))
                break
        else:
            stack.pop()
    return None


def _key_coercion_note(value: Any, root: str) -> Optional[str]:
    """Describe the first non-``str`` dict key in ``value``, or ``None`` when there is none.

    Written, the value still round-trips, but JSON stores every key as a
    string, so that key comes back changed after a restart.
    """
    found = _non_string_key(value)
    if found is None:
        return None
    key, path, container = found
    stored = next(iter(json.loads(json.dumps({key: None}))))
    if stored in container:
        return (
            f"has the keys {key!r} and {stored!r} at {root}{path}. JSON stores keys as "
            f"strings, so both are saved as {stored!r} and a restart keeps only one of "
            f"their values. Fix: use string keys, e.g. str(user_id)."
        )
    return (
        f"has the key {key!r} at {root}{path}. JSON stores keys as strings, so after a "
        f"restart it reads back as {stored!r} and a lookup by {key!r} misses. Fix: use "
        f"string keys, e.g. str(user_id)."
    )


def _top_level_keys(value: dict) -> dict:
    """The first key of ``value`` that is no ``str``, with the key it is stored under if present.

    Shaped for :func:`_key_coercion_note`, so a slot's own keys are described
    as an entry's are.
    """
    key = next(k for k in value if not isinstance(k, str))
    stored = _stored_key(key)
    return {key: None, stored: None} if stored in value else {key: None}


def _task_of_its_own(coro: Any) -> asyncio.Task:
    """Start ``coro`` on a task that copies none of the caller's context.

    A flush or a close started from a dispatch inside the caller's SQLite
    ``transaction()`` would otherwise carry that block's marker, and the
    backend would refuse its writes as the caller's own.
    """
    return contextvars.Context().run(asyncio.create_task, coro)


async def _close_to_the_end(manager: "PersistenceManager") -> None:
    """Close ``manager`` even when the task running this is cancelled.

    A close started by another task (a shutdown command) is still running when
    the task that owns ``async with bot`` returns, and ``asyncio.run`` then
    cancels it. That teardown waits for the cancelled task, so one more attempt
    writes the batch and closes the backends, whose SQLite worker thread would
    otherwise keep the process alive. The cancel is re-raised afterwards.
    """
    try:
        await manager.close()
    except asyncio.CancelledError:
        try:
            await manager.close()
        except Exception as exc:
            logger.error(f"Persistence did not close: {exc}", exc_info=True)
        raise
    except Exception as exc:
        logger.error(f"Persistence did not close: {exc}", exc_info=True)


# // ========================================( Per-namespace state )======================================== // #


@dataclass
class _NamespaceState:
    """Mutable state carried per namespace (registry / application).

    Each namespace has its own debounce window, dirty-row buffer, and
    flush task. Keeping them in one object simplifies the routing
    methods -- they all look like ``self._route_*`` setting fields on
    ``self._ns_*`` and calling ``_schedule(ns)``.
    """

    name: str
    backend: Optional[PersistenceBackend]
    interval: float
    max_age: float
    # Rows to write, by their key: a persistence_key for the registry, a
    # (slot_name, slot_key) pair for the application, where None deletes that
    # one row. ``deleted_keys`` holds registry keys, or slots every row of
    # which goes, deleted before the rows above are written.
    dirty_rows: dict[Any, Optional[dict[str, Any]]] = field(default_factory=dict)
    deleted_keys: set[str] = field(default_factory=set)
    first_dirty_at: Optional[float] = None
    task: Optional[asyncio.Task] = None
    # The flush past its wait and not yet holding ``write_lock``: it has not
    # taken its snapshot, so it writes every change routed before it does.
    queued: Optional[asyncio.Task] = None
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # The task flushing under ``write_lock``, which runs the persistence hooks.
    writer: Optional[asyncio.Task] = None
    # The persistence hook the writer is running, named when a wait outlasts it.
    hook: Optional[str] = None
    retry_count: int = 0
    # When the pending retry of a failed write runs. A change before then
    # waits for it rather than writing to a backend that just failed.
    retry_at: Optional[float] = None
    # The value of each slot row queued since the last write, by the row's
    # key, with where it sits in the slot, checked for keys JSON stores as
    # strings when that write takes it.
    unchecked: dict[tuple, tuple] = field(default_factory=dict)
    # The rows of each slot as last loaded or queued: the manager's own
    # record, so the slots rehydrate loads count as already stored.
    saved: dict[str, _SlotRecord] = field(default_factory=dict)
    # The expires_at of each slot with a TTL, also the manager's record, which
    # the expiry sweep reads to drop expired slots from memory.
    expiry: dict[str, int] = field(default_factory=dict)

    def refuse_own_writer(self, method: str) -> None:
        """Raise when the running task flushes this namespace, as a persistence hook does.

        ``write_lock`` is not reentrant, so a call from the hook that waits
        for it would wait on the hook's own flush for good.
        """
        if self.writer is not None and self.writer is asyncio.current_task():
            raise RuntimeError(
                f"{method} was called from a persistence hook. The hook runs while "
                f"the {self.name} writes wait on it, and {method} waits for those "
                f"writes, so it would wait on itself.\n"
                f"  Fix: start it from the hook with asyncio.create_task(...) and do "
                f"not await the task: it runs once the hook returns."
            )

    def writes(self, method: str) -> "_WritesHeld":
        """``async with`` this namespace's ``write_lock`` on behalf of ``method``.

        Refused from the hook's own task (see :meth:`refuse_own_writer`). A hook
        that awaits ``method`` through a task it started cannot be told apart
        from one that only started it, so a wait that outlasts
        ``_HOOK_WAIT_WARN_SECONDS`` while a hook runs is logged instead.
        """
        return _WritesHeld(self, method)

    def _warn_slow_hook(self, method: str) -> None:
        if self.hook is None:
            return
        logger.warning(
            f"{method} has waited {_HOOK_WAIT_WARN_SECONDS:.0f}s for the {self.name} "
            f"writes, which wait on the persistence hook {self.hook}. A hook that "
            f"awaits {method}, or a task that calls it, waits on the call while the "
            f"call waits on the hook, so neither finishes.\n"
            f"  Fix: start the call from the hook with asyncio.create_task(...) and "
            f"do not await the task."
        )


class _WritesHeld:
    """``async with`` a namespace's write lock for a manager call (see ``_NamespaceState.writes``)."""

    __slots__ = ("_ns", "_method", "_lock")

    def __init__(self, ns: _NamespaceState, method: str) -> None:
        self._ns = ns
        self._method = method
        self._lock: Optional[asyncio.Lock] = None

    async def __aenter__(self) -> None:
        ns = self._ns
        ns.refuse_own_writer(self._method)
        # The lock taken, not the attribute: a reopen replaces ``write_lock``.
        lock = ns.write_lock
        watchdog = None
        if lock.locked():
            watchdog = asyncio.get_running_loop().call_later(
                _HOOK_WAIT_WARN_SECONDS, ns._warn_slow_hook, self._method
            )
        try:
            await lock.acquire()
        finally:
            if _destroyed():
                raise
            if watchdog is not None:
                watchdog.cancel()
        self._lock = lock

    async def __aexit__(self, *exc_info) -> None:
        self._lock.release()


# // ========================================( Middleware )======================================== // #


class PersistenceMiddleware:
    """Fan-out persistence middleware for the two-namespace architecture.

    The canonical construction path is direct -- the middleware owns
    its configuration and runs its own async startup pipeline
    (initialize_backends -> apply_migrations -> rehydrate -> install
    message cleanup -> reattach persistent views) inside
    :meth:`initialize`. Pass the middleware to
    :func:`~cascadeui.setup.setup_middleware` to install it::

        await setup_middleware(
            PersistenceMiddleware(backend=SQLiteBackend("data.db"), bot=self),
            UndoMiddleware(),
        )

    A pre-built :class:`PersistenceManager` may also be supplied via
    ``manager=`` for callers that need to customize manager internals
    before install. When ``manager=`` is passed, the pipeline kwargs
    (``backend``, ``registry``, ``application``, ``bot``) are ignored.
    """

    # A failed flush retries after a wait that doubles from 1s, capped at
    # 60s. After MAX_RETRIES failures in a row the namespace logs CRITICAL
    # and stops retrying until the next action; at 5 the waits are 1, 2, 4, 8s.
    _BACKOFF_BASE: float = 1.0
    _BACKOFF_CAP: float = 60.0
    MAX_RETRIES: int = 5
    # A write still running after this long is cancelled and retried. A new
    # change does not cancel a flush past its wait, so without a bound a
    # stalled write would hold every later one behind it.
    _WRITE_TIMEOUT: float = 30.0
    # A repeat install hands its settings to the installed one (_adopt),
    # which keeps the open backends and the data already restored.
    _one_per_store = True

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        for old in ("flush_all", "close"):
            refuse_removed(
                cls,
                old,
                "4.0.0",
                instead=f"the persistence manager's {old}() reaches the batched writes itself",
                fix=f"call store.persistence_manager.{old}(), or override "
                f"PersistenceManager.{old}().",
            )
        check_private_names(cls)

    def __init__(
        self,
        manager: Optional["PersistenceManager"] = None,
        *,
        backend: Optional[PersistenceBackend] = None,
        registry: Optional["RegistryPersistence"] = None,
        application: Optional["ApplicationPersistence"] = None,
        bot: Any = None,
        migrators: Optional[dict] = None,
        restore_concurrency: int = 8,
        prune_unreachable_after_days: Optional[float] = None,
    ) -> None:
        # Validated here as well as in the manager, so the kwargs path fails at
        # construction rather than at initialize(). With manager= this, like
        # every pipeline kwarg, is ignored: set it on the manager instead.
        if manager is None:
            _validate_prune_unreachable_after_days(prune_unreachable_after_days, bot)
        elif not hasattr(manager, "rehydrate"):
            raise TypeError(
                f"PersistenceMiddleware: manager must be a PersistenceManager, got "
                f"{type(manager).__name__}.\n  Fix: pass a backend by name, as "
                f"PersistenceMiddleware(backend=...)."
            )

        _validate_restore_concurrency(restore_concurrency, "PersistenceMiddleware")

        # Registered during initialize(), before the migrations and the restore
        # read it, so a malformed map is refused here, at the construction site.
        if migrators is not None:
            if not isinstance(migrators, dict):
                raise TypeError(
                    "PersistenceMiddleware migrators= must be None or a dict with "
                    f"optional 'schema' / 'kwargs' keys, got {type(migrators).__name__!r}."
                )
            unknown = set(migrators) - {"schema", "kwargs"}
            if unknown:
                raise ValueError(
                    f"PersistenceMiddleware migrators= has unknown keys {sorted(unknown)}; "
                    "expected 'schema' and/or 'kwargs'."
                )
            from ...persistence.migrations import (
                _check_kwargs_step,
                _check_migrator,
                _check_schema_step,
                get_schema_migrator,
            )

            for kind, name in (("schema", "table"), ("kwargs", "view_class_qualname")):
                steps = migrators.get(kind) or {}
                if not isinstance(steps, dict):
                    raise TypeError(
                        f"PersistenceMiddleware migrators[{kind!r}] must be a dict, "
                        f"got {type(steps).__name__!r}."
                    )
                for key, fn in steps.items():
                    if not (isinstance(key, tuple) and len(key) == 2):
                        raise TypeError(
                            f"PersistenceMiddleware migrators[{kind!r}] keys are "
                            f"({name}, from_version) pairs, got {key!r}."
                        )
                    owner = f"PersistenceMiddleware migrators[{kind!r}] {key!r}"
                    if kind != "schema":
                        _check_kwargs_step(owner, *key)
                        _check_migrator(owner, fn, "(kwargs)")
                        continue
                    _check_schema_step(owner, *key)
                    _check_migrator(owner, fn, "(backend)")
                    if get_schema_migrator(*key) not in (None, fn):
                        raise ValueError(
                            f"{owner}: a migrator is already registered for {key[0]} "
                            f"v{key[1]}, so this one would never run."
                        )

        # A non-Client bot would otherwise fail deep inside initialize(), long
        # after this call.
        if bot is not None:
            import discord

            if not isinstance(bot, discord.Client):
                raise TypeError(
                    "PersistenceMiddleware bot= must be a discord.py Bot "
                    f"(discord.Client subclass) or None, got {type(bot).__name__!r}."
                )

        # ``manager=`` takes a pre-built manager; otherwise the config waits for
        # :meth:`initialize`, where the store is available.
        self._pending_config: Optional[dict[str, Any]]
        self._initialized: bool
        if manager is not None:
            self._use_manager(manager)
        else:
            self._manager = None  # type: ignore[assignment]
            self._store = None  # type: ignore[assignment]
            self._pending_config = {
                "backend": backend,
                "registry": registry,
                "application": application,
                "bot": bot,
                "migrators": migrators,
                "restore_concurrency": restore_concurrency,
                "prune_unreachable_after_days": prune_unreachable_after_days,
            }
            self._initialized = False
            # Namespace state is built after the manager resolves in
            # :meth:`initialize`; leave as None until then.
            self._ns_registry = None  # type: ignore[assignment]
            self._ns_application = None  # type: ignore[assignment]

        self._closed: bool = False
        self._warned_while_closed: bool = False
        # Each key note is logged once: a slot written on every change would
        # otherwise log the same ERROR each time.
        self._logged_key_notes: set = set()
        # Tasks are owned here so cancel-before-start unwinds through
        # asyncio.Task's own coroutine driver (which closes the coro
        # cleanly) rather than orphaning a never-awaited coroutine.
        self._tasks: set[asyncio.Task] = set()
        # The SIGTERM disposition installed by _close_on_sigterm, and the bot
        # close a SIGTERM started. Not in _tasks: the close cancels those.
        self._sigterm_disposition = None
        self._sigterm_close: Optional[asyncio.Task] = None
        # One future per wrapped bot close still running, resolved once
        # persistence has closed after it (see _close_with_bot).
        self._bot_closes: set = set()
        # The tasks closing persistence after a bot's close, held until done.
        self._bot_close_tasks: set[asyncio.Task] = set()
        # The event loop persistence is open on, and the generator that closes it
        # when that loop ends (see _close_with_loop). Held: one nothing references
        # is collected while the loop still runs, which closes persistence early.
        self._loop_watch: Optional[tuple] = None
        # When the loop's end closed persistence while it was open, the manager's
        # count of close() calls then: the first change on a later loop reopens it
        # there (_held_while_closed) unless a close was asked since (the bot's, or
        # the caller's). None otherwise, or after a reopen that failed.
        self._loop_end_closes: Optional[int] = None
        self._loop_reopen: Optional[asyncio.Task] = None

    def _use_manager(self, manager: "PersistenceManager") -> None:
        """Run on a pre-built ``manager=``, from the constructor or from :meth:`_adopt`."""
        self._manager = manager
        self._store = manager._store
        self._pending_config = None
        # The caller is expected to have run a pre-built manager's pipeline,
        # so :meth:`initialize` must not rehydrate over a live store.
        self._initialized = True
        # initialize() short-circuits on this path, so the back-reference
        # it normally sets has to be wired here or manager.flush_all() and
        # manager.close() stay permanent no-ops for a pre-built manager.
        manager._middleware = self
        self._build_namespaces(manager)

    def _build_namespaces(self, manager: "PersistenceManager") -> None:
        """Construct the per-namespace routing state from a resolved manager.

        Registry defaults to immediate flush: PersistentView lifecycle
        is low-frequency and losing a row strands the view across
        restart. Application debounces at 2s with a 10s ceiling because
        reducer writes come in bursts during user interaction.
        """
        self._ns_registry = _NamespaceState(
            name="registry",
            backend=manager.registry.backend,
            interval=0.0,
            max_age=0.0,
        )
        self._ns_application = _NamespaceState(
            name="application",
            backend=manager.application.backend,
            interval=2.0,
            max_age=10.0,
            saved=manager._slot_payloads,
            expiry=manager._slot_expiry,
        )

    # // ========================================( Initialize )======================================== // #

    async def initialize(self, store: Any) -> None:
        """Run the async startup pipeline for this middleware.

        Invoked by :func:`~cascadeui.setup.setup_middleware` after the
        middleware is installed into the dispatch chain. The pipeline runs
        once. A later call reopens persistence if it has closed (the new bot
        a restart in the same process builds calls it again from its
        ``setup_hook``), writes the changes held while
        it was closed, restarts the sweepers, and closes persistence with
        the bot again.

        The pipeline runs in seven phases:

        1. Build the :class:`PersistenceManager` from the stashed
           config if one was not supplied at construction.
        2. Initialize unique backends.
        3. Apply schema migrations.
        4. Blocking rehydrate: read both namespaces into the store.
        5. Install the gateway message-cleanup listener (when ``bot``
           is available) so externally-deleted messages trigger the
           view's ``on_message_delete`` hook.
        6. Stash the manager on the store for later prune, slot-policy
           registration, and shutdown.
        7. Reattach persistent views and register dynamic items (when
           ``bot`` is available).
        """
        # set_scoped() writes outside any dispatch, so no commit callback sees it.
        store._route_writes_to(self._route_outside_dispatch)
        if self._initialized:
            # A manager= install ran its own pipeline, but the sweepers are
            # the middleware's to start.
            if self._manager is not None:
                # A restart in the same process runs setup_hook again, on the
                # new bot it builds, after the old bot's close shut persistence.
                await self._reopen_with_bot(store)
            return

        cfg = self._pending_config or {}
        manager = self._resolve_manager(store, cfg)
        self._manager = manager
        self._store = store
        # The back-reference is what makes manager.flush_all() and
        # manager.close() reach the debounce buffers. Without it both are
        # permanent no-ops, and the operator-facing flush surfaces that
        # call them report a write that never happened.
        manager._middleware = self
        self._build_namespaces(manager)
        # Before the backends open, so a close of the bot from then on closes them.
        self._close_with_bot()

        # Register any caller-supplied migrators into the module registries
        # before apply_migrations (schema) and rehydrate (kwargs) consume them.
        self._register_migrators(cfg.get("migrators"))

        try:
            await manager.initialize_backends()
            await manager.apply_migrations()
            await manager.rehydrate()
        except GeneratorExit:
            raise
        except BaseException:
            # The store gets the manager only below, so nothing else could close
            # what these opened, and an open SQLite connection's worker thread
            # keeps the process from exiting. A retry builds a new manager.
            await manager._close_backends()
            raise
        # Open from here: a program that ends without closing its bot (a cancelled
        # bot.start(), no bot at all) closes it when its loop ends.
        await self._close_with_loop()

        bot = cfg.get("bot")
        # Restored views skip send() so they never trigger the lazy
        # listener installation path in _StatefulMixin. Install it
        # eagerly here so on_message_delete fires for externally-
        # deleted persistent messages.
        if bot is not None:
            store._install_message_cleanup(bot)

        # Stash on the store so later code (prune, slot-policy
        # registration, shutdown) can look the manager up without
        # threading it through every call site.
        store.persistence_manager = manager

        # Start the daily TTL sweeper when any persistent slot declares
        # ttl_days, and the unreachable-row sweep when it is configured. Each
        # is skipped when there is nothing for it to do.
        manager._start_sweepers()

        # Routing is live before the restore: a restored panel's on_bind() can
        # write a persistent slot, and that write would otherwise never be
        # saved.
        self._initialized = True

        if bot is not None:
            # The reattach pass also registers every DynamicPersistentButton
            # subclass with the bot, so dispatch-time click routing needs no
            # separate wiring here.
            await manager._reattach_persistent_views()
        else:
            # Named: the bot's own classes (importing the library registers its
            # pattern bases) and every class a saved panel names, which covers a
            # library class posted without a subclass. Lazy imports avoid a cycle.
            from ...components.base import _dynamic_button_classes
            from ...utils.deprecation import _in_library
            from ...views.persistent import _persistent_view_classes

            panels = {
                name
                for name, cls in _persistent_view_classes.items()
                if not _in_library(cls.__module__)
            } | {row["view_class"] for row in manager._registry_rows if row.get("view_class")}
            if panels:
                logger.warning(
                    f"PersistenceMiddleware initialized without bot=, but "
                    f"{len(panels)} persistent panel class(es) are registered or "
                    f"have panels saved ({', '.join(sorted(panels))}). Without a bot, "
                    "these panels will NOT be reattached on restart. Pass the bot "
                    "instance to enable reattachment."
                )

            buttons = sorted(
                name
                for name, cls in _dynamic_button_classes.items()
                if not _in_library(cls.__module__)
            )
            if buttons:
                logger.warning(
                    f"PersistenceMiddleware initialized without bot=, but "
                    f"{len(buttons)} DynamicPersistentButton subclass(es) are registered "
                    f"({', '.join(buttons)}). Without a bot, these buttons will NOT "
                    "route clicks on restart. Pass the bot instance to enable "
                    "dispatch-time click routing."
                )

        # Last: a close while the backends are still opening would find nothing
        # to close, and the backend would then open with nothing left to close
        # it.
        self._close_on_sigterm()

    async def _reopen_with_bot(self, store: Any) -> None:
        """Open persistence again after the bot's close shut it, and restore its panels.

        The persistent panels a closed bot's views held are reattached through
        the bot now running, as a process restart reattaches them at boot.
        Reached from a ``setup_middleware()`` run again (the ``setup_hook`` of
        the bot a restart in the same process builds) and from a close that
        finds a restart began while it ran.

        Nothing reopens while a close of the bot is still running, or once
        the bot is closed: a close that began first (SIGTERM while
        ``setup_hook`` runs) would leave it open with nothing to close it. A
        close still running from before a restart reopens persistence itself
        when it finishes and finds the bot running again (see
        :meth:`_close_with_bot`). Waiting for it here instead would hang a
        close that waits for the bot to be ready, which happens only after
        this returns. After a close a SIGTERM started, the process ends
        instead of reopening.
        """
        # Wired first: a new bot object adopted while an old close still runs
        # has to close persistence, and its connect() waits for the old close.
        self._close_with_bot()
        if any(not f.done() for f in self._bot_closes):
            return
        bot = getattr(self._manager, "_bot", None)
        if bot is not None and bot.is_closed():
            return
        # A SIGTERM this handled asked the process to stop, and the default is
        # back (no handler of the application's since): a restart would run
        # until the process manager kills it.
        if self._sigterm_close is not None and signal.getsignal(signal.SIGTERM) is signal.SIG_DFL:
            await self._end_after_sigterm(bot)
            return
        reopened = await self._open_again()
        # A restart may run on a loop of its own (a second asyncio.run).
        await self._close_with_loop()
        store.persistence_manager = self._manager
        self._manager._start_sweepers()
        self._close_on_sigterm()
        # The panels a closed bot left come back here, in the new bot's
        # setup_hook, as a process restart restores them at boot. A bot
        # adopted while the old one closed leaves persistence open.
        if bot is not None and (reopened or store._restore_owed):
            store._restore_owed = False
            await self._manager.reattach()
            store._link_released()

    async def _open_again(self) -> bool:
        """Open persistence a close shut. Returns whether it had closed."""
        reopened = await self._manager._reopen()
        if reopened or self._closed:
            reopened = True
            self._closed = False
            self._loop_end_closes = None
            self._warned_while_closed = False
            for ns in (self._ns_registry, self._ns_application):
                # Nothing holds it while closed, and a bot run twice
                # through asyncio.run reopens on another loop.
                ns.write_lock = asyncio.Lock()
                if ns.dirty_rows or ns.deleted_keys:
                    self._schedule(ns)
        return reopened

    async def _end_after_sigterm(self, bot: Any) -> None:
        """End the process when a bot a SIGTERM closed is started again.

        The close the SIGTERM ran wrote the batch. A change held since then is
        written next, and SIGTERM's default action then ends the process, as
        it would have without the close.
        """
        logger.info(f"{type(bot).__name__} started again after SIGTERM; ending the process")
        try:
            namespaces = (self._ns_registry, self._ns_application)
            if any(ns.dirty_rows or ns.deleted_keys for ns in namespaces):
                await self._open_again()
                await _close_to_the_end(self._manager)
        except Exception as exc:
            logger.error(f"Changes held since SIGTERM were not written: {exc}", exc_info=True)
        finally:
            if _destroyed():
                raise
            signal.raise_signal(signal.SIGTERM)

    def _resolve_manager(self, store: Any, cfg: dict[str, Any]) -> "PersistenceManager":
        """Build a :class:`PersistenceManager` from the stashed config.

        Zero-config construction defaults to aiosqlite-backed SQLite, and
        the ``backend=`` shorthand fills any namespace that was not given
        an explicit config.
        """
        from ...exceptions import PersistenceInitError
        from ...persistence.config import ApplicationPersistence, RegistryPersistence
        from ...persistence.manager import PersistenceManager

        backend = cfg.get("backend")
        registry = cfg.get("registry")
        application = cfg.get("application")
        bot = cfg.get("bot")

        # Zero-arg default: aiosqlite-backed SQLite at cascadeui.db.
        # Lazy import so the optional dependency only kicks in when
        # callers reach for the default.
        if backend is None and registry is None and application is None:
            try:
                from ...persistence.backends import SQLiteBackend
            except ImportError as exc:
                raise PersistenceInitError(
                    "PersistenceMiddleware with no backend configured "
                    "defaults to SQLiteBackend('cascadeui.db'), which "
                    "requires the optional 'aiosqlite' dependency. "
                    'Install it with: pip install "pycascadeui[sqlite]" '
                    "or pass an explicit backend= argument."
                ) from exc
            backend = SQLiteBackend("cascadeui.db")

        resolved_registry = (
            registry if registry is not None else RegistryPersistence(backend=backend)
        )
        resolved_application = (
            application if application is not None else ApplicationPersistence(backend=backend)
        )

        return PersistenceManager(
            store=store,
            registry=resolved_registry,
            application=resolved_application,
            bot=bot,
            restore_concurrency=cfg.get("restore_concurrency", 8),
            prune_unreachable_after_days=cfg.get("prune_unreachable_after_days"),
        )

    @staticmethod
    def _register_migrators(migrators: Optional[dict]) -> None:
        """Register a caller-supplied migrator map into the module registries.

        ``migrators`` is the validated dict from construction: optional
        ``"schema"`` and ``"kwargs"`` keys, each mapping a
        ``(name, from_version)`` tuple to a migrator, sync or async. Schema
        entries land in ``_MIGRATORS`` (keyed by ``(table, from_version)``,
        consumed by ``apply_migrations``); kwargs entries land in
        ``_KWARGS_MIGRATORS`` (keyed by ``(view_class_qualname,
        from_version)``, consumed during rehydrate).

        Idempotent: a schema step or kwargs key already holding the same
        migrator (via this path, the decorator, or a prior construction) is
        skipped quietly, so re-constructing the middleware does not raise. A
        kwargs key holding another migrator keeps it and logs a WARNING. New
        migrators still register.
        """
        if not migrators:
            return
        from ...persistence.migrations import (
            get_kwargs_migrator,
            get_schema_migrator,
            register_kwargs_migrator,
            register_migrator,
        )

        # A schema step already holding this migrator is skipped, so re-constructing
        # the middleware never raises; one holding another raises, as the decorator
        # does (construction refuses it first). A kwargs key already holding this
        # migrator is skipped the same way; one holding another keeps it and warns.
        for (table, from_version), fn in (migrators.get("schema") or {}).items():
            if get_schema_migrator(table, from_version) is fn:
                continue
            register_migrator(table, from_version)(fn)
        for (qualname, from_version), fn in (migrators.get("kwargs") or {}).items():
            registered = get_kwargs_migrator(qualname, from_version)
            if registered is fn:
                continue
            if registered is not None:
                logger.warning(
                    f"A kwargs migrator for {qualname} v{from_version} is already "
                    f"registered; keeping it and ignoring the one passed via "
                    f"migrators=."
                )
                continue
            register_kwargs_migrator(qualname, from_version)(fn)

    # // ========================================( Middleware entry )======================================== // #

    async def __call__(
        self,
        action: Action,
        state: StateData,
        next_fn: Callable,
    ) -> StateData:
        """Run the reducer chain, then route effects to the namespaces."""
        # Safety net: a dispatch that fires between install and
        # initialize cannot route because the namespaces have not been
        # built yet. Pass through the chain so the reducer runs, but
        # skip persistence side effects.
        if not self._initialized or self._ns_registry is None:
            return await next_fn(action, state)

        on_commit = _ON_COMMIT.get()
        if on_commit is None:
            # Called outside a dispatch: the state before and after the call.
            state_before = self._store.state
            result = await next_fn(action, state)
            self._route_commit(action, state_before, self._store.state)
            return result

        # Queued at the commit, from exactly what the reducer changed: not another
        # dispatch's commit during the chain, not skipped by a later raise, and
        # nothing for an action no reducer ran.
        routed = False

        def route(prior: StateData, committed: StateData, reduced: Action) -> None:
            nonlocal routed
            routed = True
            self._route_commit(reduced, prior, committed)

        on_commit.append(route)
        try:
            result = await next_fn(action, state)
        finally:
            if _destroyed():
                raise
            on_commit.remove(route)
        if not routed:
            # Nothing changed, and a write owed from before still goes with it.
            self._route_commit(action, self._store.state, self._store.state)
        return result

    def _route_commit(
        self, action: Action, state_before: Optional[StateData], state_after: StateData
    ) -> None:
        """Queue the writes the change from ``state_before`` to ``state_after`` calls for."""
        action_type = action["type"]
        if action_type in _BOOKKEEPING_ACTIONS:
            return

        # A closed middleware still routes: the rows are held, unscheduled,
        # until a reopen writes them.
        if action_type in ("PERSISTENT_VIEW_REGISTERED", "PERSISTENT_VIEW_UNREGISTERED"):
            changed = state_after is not state_before
            queued = changed and self._route_registry(action, state_before, state_after)
            if queued and self._closed:
                key = action["payload"].get("persistence_key")
                self._held_while_closed(f"the {action_type} for {key!r}")
        else:
            queued = self._route_application(state_before, state_after)
            if queued and self._closed:
                self._held_while_closed(f"a change to {', '.join(repr(n) for n in sorted(queued))}")
        self._schedule_left()

    def _schedule_left(self) -> None:
        """Schedule a flush for rows left waiting with none coming.

        A failed write's last retry leaves its rows so, and so does a
        ``flush_all()`` cancelled while it waits for another write. Rows with a
        flush coming keep it: scheduling again would put it off.
        """
        for ns in (self._ns_registry, self._ns_application):
            coming = any(flush and not flush.done() for flush in (ns.task, ns.queued))
            if (ns.dirty_rows or ns.deleted_keys) and not coming:
                self._schedule(ns)

    def _route_outside_dispatch(self, prior: Any, committed: StateData) -> None:
        """Queue the writes a change the store made outside a dispatch calls for.

        ``prior`` is a :class:`_WrittenInPlace` for a write made in place on the
        store's state (a view's ``seed_initial_state()``), which leaves no earlier
        state to compare, only the names of the slots it held.
        """
        if not self._initialized or self._ns_registry is None:
            return
        self._route_commit({"type": "set_scoped()"}, prior, committed)

    # // ========================================( Routing )======================================== // #

    def _route_registry(self, action: Action, before: StateData, after: StateData) -> bool:
        """Queue the registry write an action calls for; ``True`` when one was queued."""
        ns = self._ns_registry
        if ns.backend is None:
            return False
        payload = action["payload"]
        persistence_key = payload.get("persistence_key")
        if not persistence_key:
            return False

        if action["type"] == "PERSISTENT_VIEW_UNREGISTERED":
            # The removal the reducer made, not state identity: a middleware that
            # rebuilds the mapping hides a refusal, and deleting on one would take
            # the live successor's row.
            removed = persistence_key in before.get(
                "persistent_views", {}
            ) and persistence_key not in after.get("persistent_views", {})
            if not removed:
                return False
            ns.deleted_keys.add(persistence_key)
            ns.dirty_rows.pop(persistence_key, None)
            if self._manager is not None:
                self._manager._forget_registry_row(persistence_key)
        else:
            # The registering view supplies the kwargs. It stamped the message id
            # just recorded, so the lookup picks it over a superseded panel.
            view = self._store.get_active_view(persistence_key=persistence_key)
            row = self._build_registry_row(payload, view)
            if row is None:
                return False
            ns.dirty_rows[persistence_key] = row
            ns.deleted_keys.discard(persistence_key)
            if self._manager is not None:
                self._manager._remember_registry_row(persistence_key, row)

        self._schedule(ns)
        return True

    @staticmethod
    def _changed_persistent_slots(state_before: StateData, state_after: StateData) -> set[str]:
        # Only slots registered persistent are scanned; the rest stay in memory,
        # so the walk is bounded by how many slots opted in.
        from ..slots import _PERSISTENT_SLOTS

        app_before = state_before.get("application") or {}
        app_after = state_after.get("application") or {}
        return {
            slot_name
            for slot_name in _PERSISTENT_SLOTS
            if app_before.get(slot_name) is not app_after.get(slot_name)
        }

    @staticmethod
    def _owed_slots(ns: _NamespaceState, state: StateData) -> set[str]:
        """The saved slots marked to be written again though nothing changed them.

        A row stored under another expiry rule is marked so
        (:meth:`_SlotRecord.rewritten`).
        """
        from ..slots import _PERSISTENT_SLOTS

        app = state.get("application") or {}
        return {
            slot_name
            for slot_name, record in ns.saved.items()
            if record.base is None and slot_name in _PERSISTENT_SLOTS and slot_name in app
        }

    def _held_while_closed(self, what: str) -> None:
        """Hold a change that reached a closed persistence, reopening it on a later loop.

        A program that runs a second event loop (a second ``asyncio.run()``)
        can keep using persistence it set up on the first. So when the loop
        persistence was open on ended and closed it, the first change on
        another loop reopens it there, and its rows write once it has. A close
        of the bot or by the caller stays closed until ``setup_middleware()``
        reopens it.
        """
        if self._loop_reopen is not None and not self._loop_reopen.done():
            return
        watch = self._loop_watch
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if (
            self._manager._closes_asked == self._loop_end_closes
            and loop is not None
            and watch is not None
            and watch[0] is not loop
            and self._sigterm_close is None
        ):
            self._loop_reopen = self._spawn(self._reopen_on_this_loop())
            self._manager._reopening = self._loop_reopen
            return
        self._warn_held(what)

    async def _reopen_on_this_loop(self) -> None:
        """Open persistence on the running loop and close it again when this loop ends.

        The loop-end close is armed first. A change made while the loop is
        already ending (a task's ``finally`` during ``asyncio.run``'s cancel
        sweep) starts this after the sweep took its list of tasks, so nothing
        waits for it; the loop's generators close after the sweep, and that
        close waits for this to finish opening, writes the change, and closes
        the backends, so no worker thread is left to keep the process alive.

        A short run ends its loop while this is in flight, and ``asyncio.run``
        cancels it then. The reopen finishes anyway, once, as a close does
        (``_close_to_the_end``). A close asked meanwhile (the bot's, or the
        caller's) waits for it, then writes the change and closes.
        """
        cancelled: Optional[BaseException] = None
        for _ in range(2):
            try:
                await self._close_with_loop()
                await self._open_again()
                break
            except asyncio.CancelledError as e:
                if cancelled is not None:
                    raise
                cancelled = e
                task = asyncio.current_task()
                if task is not None and hasattr(task, "uncancel"):
                    task.uncancel()
            except Exception as e:
                # Not tried again on every change: held until setup_middleware() reopens it.
                self._loop_end_closes = None
                logger.warning(
                    f"Persistence could not reopen on this event loop: {type(e).__name__}: "
                    f"{e}. Changes are held in memory until setup_middleware() reopens it, "
                    f"and are lost if the process exits first."
                )
                return
        if cancelled is not None:
            # The loop is ending: no sweeper starts, and its end writes what is held.
            raise cancelled
        self._manager._start_sweepers()
        self._close_on_sigterm()
        logger.debug("Persistence reopened on a new event loop")

    def _warn_held(self, what: str) -> None:
        """Say once per closure that a change reached a closed persistence."""
        if self._warned_while_closed:
            return
        self._warned_while_closed = True
        logger.warning(
            f"Persistence is closed, so {what} is held in memory until setup_middleware() "
            "reopens it, and is lost if the process exits first. It was closed with the "
            "bot or by persistence_manager.close(). (When an event loop's end closes it, "
            "the next loop reopens it by itself.)"
        )

    def _first_key_note(self, note: str) -> bool:
        """Whether ``note`` is being logged for the first time by this middleware."""
        if note in self._logged_key_notes:
            return False
        self._logged_key_notes.add(note)
        return True

    def _route_application(self, state_before: Optional[StateData], state_after: StateData) -> list:
        """Queue the slot writes a change calls for; the names of the slots queued."""
        ns = self._ns_application
        if ns.backend is None:
            return []

        if isinstance(state_before, _WrittenInPlace):
            # Written in place: a slot keeps its identity, so every marked slot
            # the state holds, or held before the write, is compared by its saved
            # form. One it held neither before nor after (a reset emptied the
            # store) was not removed by the write and keeps its row.
            from ..slots import _PERSISTENT_SLOTS

            app = state_after.get("application") or {}
            held = state_before.held
            changed = {name for name in _PERSISTENT_SLOTS if name in app or name in held}
            app_before = {}
        else:
            changed = self._changed_persistent_slots(state_before, state_after)
            changed |= self._owed_slots(ns, state_after)
            app_before = state_before.get("application") or {}

        app_after = state_after.get("application") or {}
        now = int(time.time())
        queued = []
        for slot_name in changed:
            value = app_after.get(slot_name)
            if value is None:
                self._queue_slot_delete(ns, slot_name)
                ns.saved.pop(slot_name, None)
                ns.expiry.pop(slot_name, None)
                queued.append(slot_name)
                continue

            try:
                # No ``default=`` fallback: a non-JSON value is declined and
                # logged, not coerced into a string rehydrate cannot read, as in
                # ``_build_registry_row``.
                serialized = json.dumps(value)
            except (TypeError, ValueError, RecursionError) as exc:
                record = ns.saved.get(slot_name)
                value = self._without_unsavable(slot_name, value, record, exc)
                if value is None:
                    if record is not None and record.base is None:
                        ns.saved[slot_name] = record.rewritten_once_changed()
                    continue
                serialized = json.dumps(value)
            # A @cascade_reducer copies each slot it reads, so one it left as it
            # was arrives as a new object holding what is already stored. Writing
            # it again would also push its ttl_days expiry back.
            record = ns.saved.get(slot_name)
            if record is not None and record.whole == serialized:
                continue
            self._queue_slot_rows(
                ns, slot_name, value, serialized, app_before.get(slot_name), record, now
            )
            queued.append(slot_name)

        if queued:
            self._schedule(ns)
        return queued

    @staticmethod
    def _without_unsavable(
        slot_name: str, value: Any, record: Optional[_SlotRecord], exc: Exception
    ) -> Optional[dict]:
        """``value`` with each entry JSON cannot hold as it was last saved, or ``None`` to save nothing.

        Entries are rows of their own, so one person's bad value costs that
        entry alone. An entry never saved is left out. ``None`` answers a slot
        that is no dict, and one with nothing to save.
        """
        advice = "Store plain values, e.g. a member's .id rather than the Member."
        if not isinstance(value, dict):
            logger.error(f"Application slot {slot_name!r} was not saved: {exc}. {advice}")
            return None
        known = (record.entries if record is not None else None) or {}
        kept: dict = {}
        for key, entry in value.items():
            try:
                json.dumps({key: entry})
            except (TypeError, ValueError, RecursionError) as failure:
                stored = known.get(key) if isinstance(key, str) else None
                logger.error(
                    f"Entry {key!r} of application slot {slot_name!r} was not saved: {failure}. "
                    f"{'Its last saved value stays' if stored is not None else 'It has no row'}, "
                    f"and the slot's other entries are saved. {advice}"
                )
                if stored is not None:
                    kept[key] = json.loads(stored)
            else:
                kept[key] = entry
        return kept or None

    @staticmethod
    def _queue_slot_delete(ns: _NamespaceState, slot_name: str) -> None:
        """Queue the removal of every row of ``slot_name``, ahead of any row written after it."""
        for row_key in [key for key in ns.dirty_rows if key[0] == slot_name]:
            del ns.dirty_rows[row_key]
            ns.unchecked.pop(row_key, None)
        ns.unchecked.pop((slot_name, None), None)
        ns.deleted_keys.add(slot_name)

    def _queue_slot_rows(
        self,
        ns: _NamespaceState,
        slot_name: str,
        value: Any,
        serialized: str,
        before: Any,
        record: Optional[_SlotRecord],
        now: int,
    ) -> None:
        """Queue the rows of a changed slot that differ from ``record``, the rows last stored.

        A dict is written as its base row and one row per key, so a change to
        one person's entry writes that entry alone, and rows another process
        wrote for other keys stay. A slot moving between a dict and any other
        value, or one this process never stored that holds no dict, has every
        row it had deleted first.
        """
        policy = self._manager.get_slot_policy(slot_name)
        expires_at: Optional[int] = None
        if policy.ttl_days is not None:
            expires_at = now + (policy.ttl_days * 86400)
            ns.expiry[slot_name] = expires_at
        else:
            ns.expiry.pop(slot_name, None)

        known = record.entries if record is not None else None
        if isinstance(value, dict):
            entries = _entry_texts(value, serialized, before, known)
            base = _base_text(entries)
        else:
            entries = None
            base = serialized
        rebuilt = entries is None if record is None else (entries is None) != (known is None)
        if rebuilt:
            self._queue_slot_delete(ns, slot_name)
            known = None
        # The slot's own keys, checked with its rows when the write takes them.
        # A key that is no str differs from the key it is stored under.
        if entries is not None and entries.keys() != value.keys():
            ns.unchecked[(slot_name, None)] = (_top_level_keys(value), slot_name)
        else:
            ns.unchecked.pop((slot_name, None), None)
        version = CURRENT_SCHEMA_VERSIONS[TABLE_APPLICATION_SLOTS]

        def queue(key: str, payload: str, expiry: Optional[int], entry: Any, root: str) -> None:
            ns.dirty_rows[(slot_name, key)] = {
                "slot_name": slot_name,
                "slot_key": key,
                "payload": payload,
                "schema_version": version,
                "updated_at": now,
                # The base row carries the slot's expiry, so it is written with
                # every change of a slot that has one.
                "expires_at": expiry,
            }
            ns.unchecked[(slot_name, key)] = (entry, root)

        if rebuilt or record is None or record.base != base or expires_at is not None:
            if entries is None:
                queue(SLOT_BASE_KEY, base, expires_at, value, slot_name)
            else:
                held = {key: value[key] for key in _rowless(entries)}
                queue(SLOT_BASE_KEY, base, expires_at, held, slot_name)
        if entries is not None:
            old = known or {}
            originals = None
            rowless = set(_rowless(entries))
            for key, entry_text in entries.items():
                if key in rowless or old.get(key) == entry_text:
                    continue
                if key in value:
                    entry = value[key]
                else:
                    if originals is None:
                        originals = {_stored_key(k): v for k, v in value.items()}
                    entry = originals[key]
                queue(key, entry_text, None, entry, f"{slot_name}[{key!r}]")
            for key in old:
                if key not in entries and _has_row(key):
                    ns.dirty_rows[(slot_name, key)] = None
                    ns.unchecked.pop((slot_name, key), None)
        ns.saved[slot_name] = _SlotRecord(serialized, base, entries)

    @staticmethod
    def _partial_slots(ns: _NamespaceState, items: list, deletes: list) -> dict:
        """The slots ``items`` writes only some rows of, each with the keys it writes."""
        touched: dict = {}
        for (slot_name, key), row in items:
            written = touched.setdefault(slot_name, set())
            if row is not None:
                written.add(key)
        partial = {}
        for slot_name, written in touched.items():
            record = ns.saved.get(slot_name)
            if slot_name in deletes or record is None or record.entries is None:
                continue
            if len(written) <= len(record.entries) - len(_rowless(record.entries)):
                partial[slot_name] = written
        return partial

    @staticmethod
    def _rest_of_slot(ns: _NamespaceState, slot_name: str, written: set) -> list:
        """The rows that put back a slot gone from storage, besides those being ``written``.

        An expiry sweep, a prune, or another process removed the slot, or stored a
        value with no entries, while this one held it with a change waiting. That
        change is the later of the two, and alone it would be an entry of no slot,
        so the slot goes back whole.
        """
        record = ns.saved.get(slot_name)
        if record is None or record.entries is None:
            return []
        logger.info(
            f"Application slot {slot_name!r} was removed or replaced in storage while a "
            f"change to it waited, so it is stored again whole"
        )
        now = int(time.time())
        common = {
            "slot_name": slot_name,
            "schema_version": CURRENT_SCHEMA_VERSIONS[TABLE_APPLICATION_SLOTS],
            "updated_at": now,
        }
        rowless = set(_rowless(record.entries))
        rows = [
            {**common, "slot_key": key, "payload": text, "expires_at": None}
            for key, text in record.entries.items()
            if key not in written and key not in rowless
        ]
        if SLOT_BASE_KEY not in written:
            rows.append(
                {
                    **common,
                    "slot_key": SLOT_BASE_KEY,
                    "payload": _base_text(record.entries),
                    # A slot that expires writes its base row with every change.
                    "expires_at": None,
                }
            )
        return rows

    # // ========================================( Scheduler )======================================== // #

    def _schedule(self, ns: _NamespaceState) -> None:
        """Schedule or reschedule a debounced flush for ``ns``."""
        if self._closed:
            # The backend is closed or closing; a reopen schedules these rows.
            return
        now = time.monotonic()
        if ns.first_dirty_at is None:
            ns.first_dirty_at = now

        # Immediate flush: registry lifecycle events. Fire one task per
        # call without cancelling prior tasks so a burst of register +
        # unregister does not coalesce into a lost write.
        retrying = ns.retry_at is not None and ns.task is not None and not ns.task.done()
        if ns.interval <= 0.0:
            # The pending retry writes this change with the rows it holds.
            if not retrying:
                self._spawn(self._run_flush(ns, wait=0.0))
            return

        # Debounced flush: cancel and reschedule. The dirty-row buffer
        # carries state across cancels, so accumulated writes flush
        # together when the timer finally fires.
        if ns.task is not None and not ns.task.done():
            ns.task.cancel()

        # Window selection: smaller of (idle interval) and
        # (max_age ceiling minus already-elapsed age). The ceiling keeps
        # steady traffic from starving writes indefinitely.
        age = now - ns.first_dirty_at
        wait_idle = ns.interval
        wait_ceiling = max(0.0, ns.max_age - age)
        wait = min(wait_idle, wait_ceiling)
        # The flush replaces a pending retry, so it keeps the retry's backoff;
        # otherwise steady traffic would retry a failing backend every window.
        if retrying:
            wait = max(wait, ns.retry_at - now)

        ns.task = self._spawn(self._run_flush(ns, wait=wait))

    def _spawn(self, coro: "asyncio.coroutines.Coroutine") -> asyncio.Task:
        """Create an asyncio.Task directly and track it on ``self._tasks``.

        Bypasses ``TaskManager`` so cancellation before the first step
        still reaches the inner coroutine -- see the module header for
        the reasoning.
        """
        task = _task_of_its_own(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _run_flush(self, ns: _NamespaceState, wait: float) -> None:
        """Sleep then flush. Cancellation during sleep is a no-op."""
        try:
            # A zero wait still yields, so ns.task names this flush before the
            # check below (an eager task factory runs the body inside create_task).
            await asyncio.sleep(wait)
        except asyncio.CancelledError:
            return

        # Past its wait the flush is no longer the one a new change replaces:
        # cancelling it mid-write under steady traffic would mean no write
        # ever finishes. The next change schedules its own behind the lock.
        current = asyncio.current_task()
        if ns.task is current:
            ns.task = None
        # One flush waits for the lock at a time. A second would find the
        # buffer already drained, and during a slow write every change past
        # the max-age ceiling would queue another.
        if ns.queued is not None and not ns.queued.done():
            return
        ns.queued = current
        async with ns.write_lock:
            if ns.queued is current:
                ns.queued = None
            await self._flush_as_writer(ns)

    async def _flush_as_writer(self, ns: _NamespaceState) -> None:
        """``_flush``, with the running task recorded as the one holding ``write_lock``."""
        ns.writer = asyncio.current_task()
        try:
            await self._flush(ns)
        finally:
            if _destroyed():
                raise
            ns.writer = None

    async def _flush(self, ns: _NamespaceState) -> None:
        """Drain ``ns.dirty_rows`` and ``ns.deleted_keys`` to the backend."""
        if ns.backend is None:
            return
        if not ns.dirty_rows and not ns.deleted_keys:
            return

        # Snapshot under the write lock so retries or subsequent
        # scheduled flushes do not see half-drained state.
        items = list(ns.dirty_rows.items())
        deletes = list(ns.deleted_keys)
        ns.dirty_rows.clear()
        ns.deleted_keys.clear()
        ns.first_dirty_at = None
        rows = [row for _, row in items if row is not None]
        removals = [key for key, row in items if row is None]

        # Once per write, not per commit: the walk covers each row written. Before
        # the first await, so a cancel cannot skip it, and only while the value
        # still serializes to the written payload, since it can change in place
        # into a cycle or an unencodable key.
        unchecked, ns.unchecked = ns.unchecked, {}
        payloads = (
            {key: row["payload"] for key, row in items if row is not None} if unchecked else {}
        )
        slots_written = {key[0] for key in payloads}
        for row_key, (value, root) in unchecked.items():
            try:
                if row_key[1] is None:
                    # A slot's own keys: checked when any of its rows is written.
                    written = row_key[0] in slots_written
                else:
                    written = json.dumps(value) == payloads.get(row_key)
            except (TypeError, ValueError, RecursionError):
                written = False
            if not written:
                continue
            note = _key_coercion_note(value, root)
            if note is None:
                continue
            # Logged once per shape, not per entry: one scoped slot can hold the
            # same mistake for every user.
            slot_name = row_key[0]
            shape = note if root == slot_name else _key_coercion_note(value, f"{slot_name}[...]")
            if self._first_key_note(f"{slot_name}: {shape}"):
                # Still written: refusing would drop the entry, whatever else
                # it holds.
                logger.error(f"Application slot {slot_name!r} {note}")

        table, key_columns, delete_column = self._namespace_tables(ns.name)
        by_slot = ns.name == "application"
        partial = self._partial_slots(ns, items, deletes) if by_slot else {}

        def requeue() -> None:
            """Return the snapshot to the buffers it was drained from.

            A newer change wins. For the registry, a key lives in
            ``dirty_rows`` OR ``deleted_keys``, never both: a re-register or
            unregister that arrived while the write was in flight may have
            claimed a key for the opposite buffer, so each side skips a key
            the other side now owns, and the newer write survives the next
            flush. That guard is what keeps a re-registered persistent view
            reattaching after restart. For the application, a slot deleted
            since drops this snapshot's rows of it, and this snapshot's slot
            deletes always return: the rows queued after one assume it ran,
            and a flush runs deletes first.
            """
            for key, row in items:
                if (key[0] if by_slot else key) not in ns.deleted_keys:
                    ns.dirty_rows.setdefault(key, row)
            for key in deletes:
                if by_slot or key not in ns.dirty_rows:
                    ns.deleted_keys.add(key)

        async def write() -> None:
            # A key whose new rows are in this write keeps its old ones until those
            # have landed: a process killed between two calls would leave it with none.
            rewritten = {key[0] for key, row in items if row is not None} if by_slot else set()
            for key in deletes:
                if key not in rewritten:
                    await ns.backend.row_delete(table, {delete_column: key})
            writing = rows
            for name, written in partial.items():
                base = {delete_column: name, SLOT_KEY_COLUMNS[1]: SLOT_BASE_KEY}
                stored = await ns.backend.row_select(table, base)
                if not (stored and stored[0]["payload"].lstrip().startswith("{")):
                    writing = writing + self._rest_of_slot(ns, name, written)
            if by_slot:
                # The base row last: until it lands, entries over a plain value,
                # or of no slot, are read as nothing.
                writing = sorted(writing, key=lambda row: row[key_columns[1]] == SLOT_BASE_KEY)
            if writing:
                # Prefer the batched path (one round-trip) when the backend
                # implements it; fall back to per-row upsert so a custom
                # backend without row_upsert_many keeps working.
                upsert_many = getattr(ns.backend, "row_upsert_many", None)
                if upsert_many is not None:
                    await upsert_many(table, writing, key_columns)
                else:
                    for row in writing:
                        await ns.backend.row_upsert(table, row, key_columns)
            stale = list(removals)
            for key in rewritten.intersection(deletes):
                kept = {(row[delete_column], row[key_columns[1]]) for row in writing}
                for row in await ns.backend.row_select(table, {delete_column: key}):
                    old = (key, row[key_columns[1]])
                    if old not in kept and old not in stale:
                        stale.append(old)
            for key in stale:
                await ns.backend.row_delete(table, dict(zip(key_columns, key)))

        try:
            await _bounded_wait(write(), self._WRITE_TIMEOUT)
        except asyncio.CancelledError:
            # A cancel bypasses the retry path below, and ``_flush_all`` cancels
            # in-flight flushes before its final drain, so the drained batch goes
            # back for the next flush instead of being lost at shutdown.
            requeue()
            raise
        except Exception as exc:
            ns.retry_count += 1
            detail = str(exc) or (
                "timed out" if isinstance(exc, asyncio.TimeoutError) else type(exc).__name__
            )
            logger.error(
                f"Persistence flush failed for {ns.name!r} "
                f"(retry {ns.retry_count}/{self.MAX_RETRIES}): {detail}"
            )
            # Re-enqueue before the hook, so a cancel landing in it cannot
            # drop the rows this flush took out of the buffer.
            requeue()
            await self._fire_hook("on_error", ns.name, exc, ns=ns)

            # The final flush of a close: a retry would run against the
            # backend the close is about to shut. The rows wait for a reopen.
            if self._closed:
                return

            if ns.retry_count >= self.MAX_RETRIES:
                logger.critical(
                    f"Persistence namespace {ns.name!r} failed "
                    f"{self.MAX_RETRIES} consecutive flushes; pausing "
                    "retries. Dirty rows remain in memory and will flush "
                    "with the next action that can change a slot."
                )
                ns.retry_count = 0
                return

            backoff = min(
                self._BACKOFF_CAP,
                self._BACKOFF_BASE * (2 ** (ns.retry_count - 1)),
            )
            # A change during the write scheduled a flush. The retry replaces
            # it: left running, it would run beside the retry out of reach.
            if ns.task is not None and not ns.task.done():
                ns.task.cancel()
            ns.retry_at = time.monotonic() + backoff
            ns.task = self._spawn(self._run_flush(ns, wait=backoff))
            return

        ns.retry_count = 0
        # A flush queued behind the failed one can land while the retry still
        # sleeps; changes after it no longer wait for that retry.
        ns.retry_at = None
        await self._fire_hook("on_flush", ns.name, len(rows), len(deletes) + len(removals), ns=ns)

    # // ========================================( Helpers )======================================== // #

    def _namespace_tables(self, name: str) -> tuple[str, list[str], str]:
        """Return ``(table, key_columns, delete_column)`` for ``name``."""
        if name == "registry":
            return TABLE_PERSISTENT_VIEWS, ["persistence_key"], "persistence_key"
        if name == "application":
            return TABLE_APPLICATION_SLOTS, list(SLOT_KEY_COLUMNS), "slot_name"
        raise ValueError(f"unknown namespace: {name!r}")

    def _build_registry_row(self, payload: dict, view: Optional[Any]) -> Optional[dict[str, Any]]:
        """Assemble a registry row from the action payload and live view.

        Missing live view is logged and returns ``None`` -- the view
        exited between dispatch and middleware, so there is no init
        kwargs snapshot to persist. Rare enough in practice that
        declining the write is safer than inventing a stub row.
        """
        persistence_key = payload.get("persistence_key")
        if view is None:
            # Benign race: the view exited between its
            # PERSISTENT_VIEW_REGISTERED dispatch and this middleware
            # observing it. Declining the write is the correct fallback,
            # not an operator-actionable condition, so it logs at DEBUG.
            logger.debug(
                f"No live view found for persistence_key {persistence_key!r}; "
                "skipping registry persist"
            )
            return None

        # Read off the class: a test double answers any attribute on the instance.
        if getattr(type(view), "_registration_source", None) is not None:
            source = view._registration_source(persistence_key)
        else:
            source = (
                getattr(view, "_init_kwargs", {}),
                int(getattr(type(view), "kwargs_schema_version", 1)),
            )
        if source is None:
            logger.debug(
                f"Live view for persistence_key {persistence_key!r} holds no record of "
                f"the panel's arguments; skipping registry persist"
            )
            return None
        source_kwargs, kwargs_version = source
        # ``persistence_key`` has its own column, and ``theme`` and ``bot`` are
        # live objects no row can carry.
        init_kwargs = {k: v for k, v in source_kwargs.items() if k not in _NON_PERSISTABLE_KWARGS}
        try:
            # No ``default=`` fallback by design: any non-JSON kwarg
            # surfaces as a TypeError here so the row is declined and
            # logged, not silently coerced into a string the reattach
            # path cannot consume.
            init_kwargs_json = json.dumps(init_kwargs)
        except (TypeError, ValueError, RecursionError) as exc:
            # Enumerate the non-serializable kwargs so the error names them.
            # Runtime dependencies belong in on_bind, not the constructor.
            bad = []
            for key, value in init_kwargs.items():
                try:
                    json.dumps(value)
                except (TypeError, ValueError, RecursionError):
                    bad.append(f"{key}={type(value).__name__}")
            offenders = ", ".join(bad) if bad else str(exc)
            logger.error(
                f"Persistent view {persistence_key!r} was not saved: its constructor "
                f"kwargs are not JSON-serializable ({offenders}).\n"
                f"  Fix: set runtime objects (a database pool, the bot, a service client) "
                f"in on_bind(bot), which runs at every send and restore."
            )
            return None
        note = _key_coercion_note(init_kwargs, "kwargs")
        if note is not None and self._first_key_note(f"{persistence_key}: {note}"):
            # Still written: a declined row would leave the panel dead on the
            # next restart rather than restored with one mismatched key.
            logger.error(f"Persistent view {persistence_key!r} {note}")

        now = int(time.time())

        return {
            "persistence_key": persistence_key,
            "view_class": payload.get("class_name"),
            "custom_id": None,
            "message_id": int(payload["message_id"]),
            "channel_id": int(payload["channel_id"]),
            "guild_id": int(payload["guild_id"]) if payload.get("guild_id") else None,
            "user_id": int(payload["user_id"]) if payload.get("user_id") else None,
            "session_id": getattr(view, "session_id", None),
            "init_kwargs": init_kwargs_json,
            "kwargs_schema_version": kwargs_version,
            "schema_version": CURRENT_SCHEMA_VERSIONS[TABLE_PERSISTENT_VIEWS],
            "created_at": now,
            "updated_at": now,
            # Explicit None, not omission. A SQL upsert only writes the columns
            # it is given, so leaving this out preserves whatever stamp the row
            # already carried -- and a panel re-posted under the same key into a
            # reachable channel would inherit the dead one's age and be pruned.
            "first_unreachable_at": None,
        }

    async def _fire_hook(self, hook_name: str, *args, ns: Optional[_NamespaceState] = None) -> None:
        """Dispatch a persistence observability hook registered on the manager.

        Hooks are stored as ``manager._hooks[hook_name] = [callbacks]``.
        Errors inside a hook are logged and swallowed so one misbehaving
        observer cannot break the flush pipeline. ``ns`` records the hook
        running, which a manager call waiting on its writes names.
        """
        hooks: Optional[dict] = getattr(self._manager, "_hooks", None)
        if not hooks:
            return
        # A snapshot: a hook registered during this call first runs on the
        # next one, and one that registers itself each time cannot loop here.
        for callback in list(hooks.get(hook_name, ())):
            if ns is not None:
                named = getattr(callback, "__qualname__", None) or type(callback).__qualname__
                ns.hook = f"{named!r} ({hook_name})"
            try:
                # isawaitable, not iscoroutine: a hook returning a Future
                # or any awaitable object is still work to wait on, which
                # an iscoroutine check would drop silently.
                await await_maybe(callback(*args))
            except Exception as exc:
                logger.error(f"Persistence hook {hook_name!r} raised: {exc}")
            finally:
                if _destroyed():
                    raise
                if ns is not None:
                    ns.hook = None

    # // ========================================( Shutdown )======================================== // #

    async def _flush_all(self, *, closing: bool = False) -> None:
        """Cancel pending tasks and flush every namespace synchronously.

        Called by :meth:`~cascadeui.persistence.manager.PersistenceManager.flush_all`
        and, through :meth:`_flush_for_close`, by
        :meth:`~cascadeui.persistence.manager.PersistenceManager.close`, which
        runs when the bot closes, when the event loop persistence opened on
        ends, or when the caller closes persistence. Each
        namespace flushes under its write lock so no partial writes slip past
        the close.

        Cancelled tasks are gathered with exceptions suppressed so
        cancellation unwinds fully before backend close. Because the
        tasks own their coroutines directly (see ``_spawn``), asyncio's
        own driver closes the coroutine on cancel -- no orphaned
        "coroutine was never awaited" warnings at shutdown.
        """
        namespaces = (self._ns_registry, self._ns_application)
        # A flush already writing is left to finish, with the hooks it runs. A
        # close cuts it: a hook can hold the writes for good, and a close ends.
        writing = {ns.writer for ns in namespaces if ns is not None}
        to_cancel = [t for t in self._tasks if not t.done() and (closing or t not in writing)]
        for task in to_cancel:
            task.cancel()
        if to_cancel:
            # Not gather: it cancels the tasks it waits for when its caller is
            # cancelled, so a cut flush that awaited this call through its hook
            # would cancel it back, round the loop until the stack ran out.
            done, _ = await asyncio.wait(to_cancel)
            for task in done:
                if not task.cancelled():
                    task.exception()

        # A namespace is None until :meth:`initialize` builds it, as on a
        # shutdown after a failed boot.
        for ns in namespaces:
            if ns is None:
                continue
            async with ns.writes("close()" if closing else "flush_all()"):
                await self._flush_as_writer(ns)

    async def _flush_for_close(self) -> None:
        """Stop scheduling writes, hold new changes for a reopen, and write what is batched."""
        self._closed = True
        await self._flush_all(closing=True)

    async def _close_with_loop(self) -> None:
        """Close persistence when the event loop it is open on ends.

        A program that ends without closing its bot (``await bot.start()``
        stopped by Ctrl+C, a bot never started, no bot at all) would otherwise
        lose the application writes still batched, silently, and a SQLite
        backend's worker thread would keep the process from exiting. ``asyncio.run()`` closes
        every async generator still open after cancelling its tasks and before
        closing the loop, so the one started here gets a last turn on a live
        loop. A loop closed without ``shutdown_asyncgens()`` gives it none.

        Armed once per loop: a restart on a loop of its own (a second
        ``asyncio.run``) arms again when ``setup_middleware()`` reopens persistence.
        """
        loop = asyncio.get_running_loop()
        if self._loop_watch is not None and self._loop_watch[0] is loop:
            return
        watch = self._until_loop_ends()
        await watch.__anext__()
        self._loop_watch = (loop, watch)

    async def _until_loop_ends(self):
        """Suspend until the loop closes its async generators, then close persistence."""
        try:
            yield
        finally:
            reopening = self._loop_reopen
            if (
                reopening is not None
                and not reopening.done()
                and reopening is not asyncio.current_task()
            ):
                # A reopen started as the loop ended: let it open, then close what it opened.
                await asyncio.wait([reopening])
            manager = self._manager
            # Already closed with the bot, by SIGTERM, or by the caller: nothing to do.
            if manager is not None and not manager._closed:
                await _close_to_the_end(manager)
                self._loop_end_closes = manager._closes_asked

    def _close_with_bot(self) -> None:
        """Close persistence when the bot closes.

        discord.py has no shutdown event, so without this a stopped bot loses
        the application writes still batched, and a SQLite backend's worker
        thread keeps the process alive. The bot's ``close()`` is wrapped on
        the instance, so an override on the bot's class still runs first, and
        persistence closes after it, even when it raises. Closing twice is
        harmless, so a bot that also closes persistence itself is unaffected.

        ``connect()`` is wrapped too: a close from another task (SIGTERM, a
        shutdown command) still has persistence to close when ``connect()``
        returns and the program moves on to ending, so ``connect()`` waits
        for it. It opens nothing. By default discord.py closes a bot only on a
        gateway close code it cannot recover from, and a bot it closed cannot
        connect again, so persistence reopens for the new bot a restart
        builds (see :meth:`_reopen_with_bot`). A bot replaced by another (see
        :meth:`_adopt`) no longer closes it.
        """
        manager = self._manager
        bot = getattr(manager, "_bot", None)
        if bot is None:
            return

        closes = bot.close
        if getattr(closes, "_cascadeui_closes", None) is not manager:

            async def close(*args, **kwargs):
                # A reopen skips while this is pending, and connect() waits for it.
                closing = asyncio.get_running_loop().create_future()
                self._bot_closes.add(closing)
                finished = False
                try:
                    result = await closes(*args, **kwargs)
                    finished = True
                    return result
                finally:
                    if _destroyed():
                        raise
                    # Before a reopen restores the panels it leaves.
                    self._store._release_views_of(bot)
                    # On a task of its own, so a cancel of this call, or of a
                    # persistence hook awaiting it, cannot cut it part way.
                    after = _task_of_its_own(self._after_bot_close(bot, closing, finished))
                    self._bot_close_tasks.add(after)
                    after.add_done_callback(functools.partial(self._bot_close_done, closing))
                    # A hook that closes the bot holds the writes the close
                    # waits for, so its close goes on once the hook returns.
                    if not self._writing_here():
                        await asyncio.shield(after)

            close._cascadeui_closes = manager
            bot.close = close

        connects = bot.connect
        if getattr(connects, "_cascadeui_connects", None) is not manager:

            async def connect(*args, **kwargs):
                try:
                    return await connects(*args, **kwargs)
                finally:
                    if _destroyed():
                        raise
                    closing = [f for f in self._bot_closes if not f.done()]
                    if closing:
                        await asyncio.shield(asyncio.gather(*closing))

            connect._cascadeui_connects = manager
            bot.connect = connect

    async def _after_bot_close(self, bot, closing: asyncio.Future, finished: bool) -> None:
        """Close persistence after ``bot`` closed, then reopen it for a restart begun meanwhile."""
        manager = self._manager
        try:
            if manager._bot is bot:
                await _close_to_the_end(manager)
        finally:
            if _destroyed():
                raise
            self._settle_bot_close(closing)
        # A restart that began during this close skipped its reopen, so it
        # happens here. Not after a close cut off part way: the program is
        # ending, and SQLite would keep it alive.
        running = manager._bot
        if finished and running is not None and not running.is_closed():
            try:
                await self._reopen_with_bot(self._store)
            except Exception as exc:
                logger.error(
                    f"Could not reopen persistence after {type(running).__name__} "
                    f"restarted: {exc}. Changes are held until persistence "
                    "reopens, and lost if the process exits first.",
                    exc_info=True,
                )

    def _settle_bot_close(self, closing: asyncio.Future) -> None:
        """Mark a bot's close done for persistence: a reopen and ``connect()`` wait for it."""
        self._bot_closes.discard(closing)
        if not closing.done():
            closing.set_result(None)

    def _bot_close_done(self, closing: asyncio.Future, task: asyncio.Task) -> None:
        # Also reached for a task cancelled before it started, which ran nothing.
        self._bot_close_tasks.discard(task)
        self._settle_bot_close(closing)
        if not task.cancelled() and task.exception() is not None:
            logger.error(
                f"Persistence did not close with the bot: {task.exception()}",
                exc_info=task.exception(),
            )

    def _writing_here(self) -> bool:
        """Whether the running task flushes a namespace, as a persistence hook's does."""
        current = asyncio.current_task()
        return any(
            ns is not None and ns.writer is current
            for ns in (self._ns_registry, self._ns_application)
        )

    def _close_on_sigterm(self) -> None:
        """Close the bot, and persistence with it, when the process gets SIGTERM.

        systemd, ``docker stop``, and most process managers stop a program
        with SIGTERM, which discord.py leaves at its default: the process
        dies at once, and the writes still batched are lost. So when nothing
        else handles SIGTERM, the first one closes the bot, which ends a
        program that runs the bot as its main task, and puts the default
        back, so a second SIGTERM ends a program that is still running, and a
        bot started again after it ends the process (see
        :meth:`_end_after_sigterm`). A handler the application installs takes
        precedence, before or after this. Nothing is installed where the event
        loop cannot handle signals: Windows, or a loop not running on the main
        thread. A SIGTERM that arrives once the bot has closed ends the program
        with the default action, as it would without this.
        """
        bot = getattr(self._manager, "_bot", None)
        if bot is None:
            return
        if bot.is_closed():
            return
        if signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
            return
        try:
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, self._on_sigterm)
        except RuntimeError:
            # NotImplementedError on Windows, and the refusal off the main thread.
            return
        self._sigterm_disposition = signal.getsignal(signal.SIGTERM)

    def _on_sigterm(self) -> None:
        # asyncio still calls this after the application replaces the handler
        # with signal.signal(), so a changed disposition means it is theirs.
        if signal.getsignal(signal.SIGTERM) is not self._sigterm_disposition:
            return
        bot = getattr(self._manager, "_bot", None)
        if bot is None:
            return
        asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)
        # A close already running (a shutdown command's) writes the batch, and
        # is waited for rather than started again: a second bot.close() would
        # run the bot's own close() override twice. With nothing left to
        # close, the program still running ends, as it would without this.
        closing = [f for f in self._bot_closes if not f.done()]
        if closing:
            logger.info(f"SIGTERM received: {type(bot).__name__} is already closing")
            self._sigterm_close = asyncio.ensure_future(asyncio.gather(*closing))
            return
        if bot.is_closed():
            signal.raise_signal(signal.SIGTERM)
            return
        logger.info(f"SIGTERM received: closing {type(bot).__name__}")
        self._sigterm_close = asyncio.ensure_future(self._close_bot(bot))

    @staticmethod
    async def _close_bot(bot) -> None:
        try:
            await bot.close()
        except Exception as exc:
            logger.error(f"Closing the bot on SIGTERM failed: {exc}", exc_info=True)

    def _adopt(self, replacement: "PersistenceMiddleware") -> None:
        """Take over the bot a replacement instance was built for.

        :func:`~cascadeui.setup_middleware` keeps the installed instance when
        a restart builds a new one. A restart that builds a new bot object as
        well passes that bot here, so persistence closes with it, and its
        message deletions reach the views.

        An instance whose start never finished takes every setting of the
        replacement instead, so a retry after a failed start (another backend,
        other migrators) starts from what the retry passed.
        """
        if not self._initialized:
            # Kept, not swapped out: the failed start already wrapped the
            # bot's close and the store's outside writes around this instance.
            if replacement._pending_config is None:
                self._use_manager(replacement._manager)
            else:
                self._pending_config = replacement._pending_config
            return
        if replacement._manager is not None:
            bot = replacement._manager._bot
        else:
            bot = (replacement._pending_config or {}).get("bot")
        if bot is None or bot is self._manager._bot:
            return
        self._manager._bot = bot
        self._store._install_message_cleanup(bot)
