# // ========================================( Modules )======================================== // #


import asyncio
import contextlib
import contextvars
import logging
import time
from typing import Any, Dict, Optional

from ..state.store import _CURRENT_INTERACTION
from ..utils.errors import _CLICK_ERRORS, _note_click_error, _with_asking_clicks
from ..utils.hooks import await_maybe
from ..utils.tasks import _bounded_wait, _destroyed, _is_own_task, _reset_var
from ._common import (
    _LATE_RENDER,
    _MESSAGE_DELETE,
    _RENDER_ORIGIN,
    RenderOutcome,
    _landings_noted,
)
from ._navigation import _NAVIGATION_TURN

logger = logging.getLogger(__name__)

# Tracks view classes whose on_load() has overrun the interaction-timing budget.
# Deduped per class so a consistently-slow preload warns once, not on every
# send/navigation.
_slow_on_load_warned: set = set()

# Sibling of _slow_on_load_warned for the reactive rebuild seam (on_state_changed).
_slow_render_warned: set = set()

# Task -> the view whose reload lock it is queued on. A reload about to queue
# follows holder -> queued-on -> holder through it; reaching its own task means
# the wait could never end.
_RELOAD_WAITING: Dict[asyncio.Task, Any] = {}

# Task -> the view whose state render a close running in it waits for. A close
# follows the render through both maps, and skips its wait when the chain comes
# back to its own task.
_RENDER_WAITING: Dict[asyncio.Task, Any] = {}

# How long a wait for a view's reload turn runs before it is logged. The cycle
# walk cannot see a holder that awaits a child task instead of a lock.
_RELOAD_WAIT_WARN_SECONDS = 30.0

# How long a close waits for the state renders dispatched before it.
_QUEUED_RENDER_WAIT_SECONDS = 30.0

# Marks of the reload turns and state renders this task runs inside. A task
# started inside one copies the set, so it can tell it runs inside that turn
# or render.
_RELOAD_LINEAGE: contextvars.ContextVar = contextvars.ContextVar(
    "cascadeui_reload_lineage", default=frozenset()
)


def _wake_waiting_closes() -> None:
    """Wake every close waiting on a state render, so each walks its render's wait again."""
    if not _RENDER_WAITING:
        return
    for view in {id(view): view for view in _RENDER_WAITING.values()}.values():
        view._end_render_round()


def _merge_reload_kwargs(pending: dict, new: dict) -> dict:
    """Combine a coalesced reload's kwargs into the already-pending set.

    Boolean values OR across the calls, so a ``force=True`` request survives
    an unforced reload landing later in the same window; any other value
    takes the newest call's, since the single replay stands in for the last
    state asked for. Replacing the dict wholesale would silently drop the
    earlier call's ``force=True``.
    """
    merged = dict(pending)
    for key, value in new.items():
        previous = merged.get(key)
        if isinstance(previous, bool) and isinstance(value, bool):
            merged[key] = previous or value
        else:
            merged[key] = value
    return merged


# // ========================================( Mixin )======================================== // #


class _LoadingMixin:
    """Loading and state-driven renders for stateful views.

    Holds ``on_load()``, ``load()`` and ``reload()``, the reload turn that runs
    them one at a time per view, and the render a state change asks for.
    """

    # // ==================( Loading )================== // #

    async def on_load(self) -> None:
        """Load the view's data before it is displayed.

        Override to fetch from a database, an API, or any other async
        source, and let ``build_ui()`` draw what it stored: the library
        draws after every load. The
        library runs it when a view is sent or navigated to, and two
        methods run it on request. A state change, a page turn, or a tab
        switch re-renders from what was loaded, without calling it:

        - :meth:`send` -- before the initial Discord message ships (and
          before placement validation), so the first render reflects
          loaded data.
        - :meth:`push` / :meth:`pop` -- on the destination view before the
          navigation edit, so navigating to a child or back to a parent
          re-reads its source.
        - :meth:`reload` -- ``on_load`` then :meth:`redraw`, for
          re-fetching from inside a callback.
        - :meth:`load` -- the same serialized ``on_load`` with no edit, for
          a view whose loaded data something other than its message reads.

        Set what ``build_ui()`` reads to an empty value in ``__init__``, and
        draw nothing there: a view already drawn is not drawn again by the
        send, so its first message would show the empty panel. The default
        does nothing.
        """
        return

    async def _run_on_load(self) -> None:
        """Run ``on_load()``, warning once per class if it overruns the budget.

        ``on_load`` runs on the render path (the initial send, every push/pop
        navigation, and ``reload()``) and off it through ``load()``, whose
        callers are often a render waiting on this view's data. A preload
        slower than ``auto_defer_delay`` delays navigation and competes with
        the interaction ack, so a slow ``on_load`` is the usual silent cause
        of a sluggish panel. The warning
        surfaces it at the seam; behavior is unchanged (``on_load`` still runs
        identically, and the timing wrapper is skipped entirely for the no-op
        default).
        """
        if type(self).on_load is _LoadingMixin.on_load:
            return  # Default no-op -- skip the timing wrapper.
        start = time.monotonic()
        held = self._pages_held()
        try:
            with self._state_selection_watched():
                await await_maybe(self.on_load())
        except (Exception, asyncio.CancelledError):
            self._owe_moved_pages(held)
            raise
        elapsed = time.monotonic() - start
        if elapsed > self.auto_defer_delay:
            cls_name = type(self).__name__
            if cls_name not in _slow_on_load_warned:
                _slow_on_load_warned.add(cls_name)
                logger.warning(
                    f"{cls_name}.on_load() took {elapsed:.1f}s, over auto_defer_delay "
                    f"({self.auto_defer_delay}s). Slow preloads on the render path delay "
                    f"navigation and compete with interaction acks. Keep HTTP off the "
                    f"render path: resolve from cache, or batch fetches into one round-trip."
                )

    async def load(self) -> bool:
        """Re-run :meth:`on_load` without editing the message.

        :meth:`reload` with the render step left out, for a caller that
        needs the view's data current but has nothing to show: a view whose
        loaded state another view reads, or a cache warmed ahead of a
        render that happens elsewhere. Runs one at a time with this view's
        reloads, under the same lock, so a load never interleaves with a
        reload's ``on_load`` and a load queued behind one fetches again at
        its own turn.

        No throttle applies. The reload gate paces fetches that each end in
        an edit; a load ships nothing, so it runs as soon as its turn comes.

        Returns ``True`` when ``on_load`` ran. Returns ``False`` without
        running it while an ephemeral view shows its Continue button, since
        ``on_load`` would rebuild the tree over that button, and once the
        view has been torn down, whose ``on_load`` may read state the
        teardown cleared.

        Raises ``RuntimeError`` where :meth:`reload` does: when called from
        inside this view's own ``on_load``, a tab or wizard step builder or
        cursor page fetch running on it, or a navigation's rebuild hook, and
        when this view's reload lock is held by a task that is itself
        waiting, directly or through other views, on a lock this task holds.
        """
        self._warn_if_handed_over("load()")
        async with self._reload_turn("load()"):
            if self._continue_armed or self._torn_down():
                return False
            await self._run_on_load()
            return True

    async def reload(self, **kwargs) -> Optional["RenderOutcome"]:
        """Re-run :meth:`on_load`, then edit the message to show the result.

        The out-of-band counterpart to the automatic ``on_load`` calls on
        send/push/pop: use it inside a callback that mutates the view's
        data source and needs the display to re-fetch and re-render
        immediately (a create/edit/archive action, a manual refresh
        button). Equivalent to ``await self.on_load()`` followed by
        ``await self.redraw()``, so ``build_ui()`` draws what the load
        fetched; a pattern, whose ``on_load()`` is its draw, ships what its
        load built. A ``redraw()`` override may itself end in ``reload()``:
        the load is not run twice, and the inner call draws.

        Reloads on one view run one at a time. Interactions serialize on
        their own lock and state notifications coalesce, but a reload can
        arrive from a background task while another is mid-fetch, and two
        ``on_load`` bodies interleaving on the same view read and stamp
        each other's half-built state. A reload that finds one in flight
        waits its turn, then runs its own fetch against the source as it
        stands at run time, so the last reload to run renders the freshest
        data. A reload also waits for a state render already running on the
        view in another task, so an ``on_state_changed()`` that awaits a
        separate task reloading its own view (``asyncio.gather(self.reload())``)
        never finishes; await ``self.reload()`` directly there, which runs
        inside the render. Calling ``reload()`` from inside the view's own
        ``on_load``, from a tab or wizard step builder or a cursor page fetch
        running on it, or from a ``rebuild=`` or ``nav_rebuild`` hook on a
        navigation to it, raises ``RuntimeError``: the surrounding run
        already loads the view and ships the result. So does a reload
        that would queue behind a holder waiting, directly or through other
        views, on a lock this task holds. Two views whose ``on_load`` awaits
        the other's ``reload()`` or :meth:`load` otherwise hang each other
        with nothing logged, once both start at the same time.

        Returns a :class:`RenderOutcome` naming what happened (rendered,
        skipped as unchanged, deferred, postponed, dropped in transit, no
        message to edit, or the view closed while the reload waited), or
        ``None`` when a subclass render override reports nothing. Callers
        that must know the edit landed (a one-shot notice, a stamp written
        after the render) check the outcome instead of assuming a returned
        ``reload()`` rendered. ``POSTPONED`` means a throttle window was open
        and ``on_load`` has not run; ``DEFERRED`` means ``on_load`` ran and
        something holds only the edit of the data it loaded (a send or
        navigation in progress, a window that opened meanwhile, a rate
        limit). Work that depends on what ``on_load`` loaded belongs in
        ``on_load`` itself, which runs in both cases: at once, or at the
        window boundary. On an ephemeral view showing its Continue button,
        ``on_load`` does not run, and the outcome is that of that button's
        render.

        Respects the refresh throttle at the reload layer: a reload landing
        inside an active cooldown (``refresh_cooldown_ms`` or a 429 backoff)
        puts off the whole reload (``on_load``'s fetch included), returns
        ``RenderOutcome.POSTPONED``, and a burst collapses to one fetch +
        edit at the window boundary. The deferred boundary task replays the
        coalesced calls' keyword arguments, so a subclass that adds a reload
        keyword (e.g. ``force``) must forward it to ``super().reload(**kwargs)``
        for the replay to carry it. Boolean keywords OR across coalesced
        calls (a ``force=True`` is never dropped by a later unforced reload
        in the same window); any other keyword takes the newest call's
        value. A keyword a subclass acts on before ``super().reload()``
        should record a request that its ``on_load`` consumes, rather than
        edit state the fetch reads: a reload already running when this one
        queues can overwrite that state as it finishes, and the edit is
        lost without anything raising.
        """
        self._warn_if_handed_over("reload()")
        if self._reload_drawing is asyncio.current_task():
            # A redraw() override that ends in reload(): this one's load has run.
            return await _LoadingMixin.redraw(self)
        await self._hear_owed()
        async with self._reload_turn("reload()"):
            return await self._reload_in_turn(kwargs)

    async def _reload_in_turn(self, kwargs: dict) -> Optional["RenderOutcome"]:
        """The body of :meth:`reload`, run by a caller holding or joining the turn."""
        if self._torn_down():
            # Exited or navigated away from while this call waited: the
            # close froze the tree as it stood, and on_load would read
            # state the teardown cleared.
            return self._closed_outcome()
        # Inside the lock and ahead of the throttle gate, so the flag
        # describes this run even when it returns at the gate.
        self._forget_drop()
        # No acting waiver: the gate throttles the on_load fetch, and a
        # waiver would let a refresh button query the data source unbounded.
        if self._continue_armed:
            # The tree carries the Continue button now; on_load would rebuild
            # it away, and the armed view takes no render that could put it back.
            return await self.refresh()

        now = time.monotonic()
        wait = self._throttle_until() - now
        if wait > 0:
            if self._reload_pending:
                self._pending_reload_kwargs = _merge_reload_kwargs(
                    self._pending_reload_kwargs, kwargs
                )
            else:
                self._reload_pending = True
                self._pending_reload_kwargs = dict(kwargs)
            self._queue_deferred_refresh(wait)
            return RenderOutcome.POSTPONED
        # A V1 pattern's render inside _reload_render shares this number.
        with self._render_scope() as began:
            await self._run_on_load()
            declined = await self._declined_late(began)
            if declined is not None:
                return declined
            return await self._reload_render()

    async def _reload_for_composite(self) -> Optional["RenderOutcome"]:
        """:meth:`reload` for a region or collapsible on a host that renders in ``on_load``.

        Runs inside a state render the host is running when called from it
        or from a task it started (``asyncio.gather(region.show_page(n))``
        from ``on_state_changed()``), which ``reload()`` would wait for.
        Inside the host's own ``on_load()``, the load in progress is the
        render, so the call raises instead of loading again.
        """
        holder = self._reload_task
        if holder is not None and (
            holder is asyncio.current_task() or self._reload_mark in _RELOAD_LINEAGE.get()
        ):
            raise RuntimeError(
                f"PaginatedRegion.show_page() was called inside the on_load() of its "
                f"host {type(self).__name__} (or a task that on_load() started), and "
                f"that host renders by running on_load().\n  Fix: call the region's "
                f"set_page() before on_load() builds the tree; the load in progress "
                f"renders that page."
            )
        async with self._within_reload_turn("a region or collapsible render", lineage=True):
            return await self._reload_in_turn({})

    async def _reload_render(self) -> Optional["RenderOutcome"]:
        """Render step of :meth:`reload`, after ``on_load`` runs.

        A plain view draws through :meth:`redraw` (its own override
        included), so ``build_ui()`` shows what the load fetched and a V1
        view's embed changes with it. A pattern's load is its draw (a
        library load in the MRO), so it ships the tree that load built, with
        a bare ``refresh()``: a second draw would run a tab or step builder
        again and drop an item an ``on_load()`` override added. A V1 pattern
        whose content is an embed overrides this to route through its
        embed-carrying render. An override calls its
        render body rather than the wrapper that takes the reload turn:
        ``reload()`` already holds the turn and has decided whether a render
        that outlasted a close still ships, and the wrapper's own check
        would decline it.

        Returns the :class:`RenderOutcome` of the edit it shipped, so
        ``reload()`` can relay it. An override returns the outcome of its
        final ``refresh(...)`` call; returning ``None`` makes ``reload()``
        report nothing for the run.
        """
        from .base import _is_library_load

        if any(_is_library_load(k.__dict__.get("on_load")) for k in type(self).__mro__):
            return await self.refresh()
        self._reload_drawing = asyncio.current_task()
        try:
            return await self.redraw()
        finally:
            if _destroyed():
                raise
            self._reload_drawing = None

    def _validate_loaded_tree(self) -> None:
        """Check the tree ``on_load`` built, before the send registers anything.

        The default checks nothing here; placement runs at delivery. A
        persistent view re-runs its custom_id check, since its ``send()``
        checks before ``on_load`` and would pass a tree built there.
        """

    # // ==================( Reload Turn )================== // #

    @contextlib.asynccontextmanager
    async def _reload_turn(self, method: str):
        """Hold this view's reload lock for one ``on_load`` run.

        The shared entry for :meth:`reload`, :meth:`load`, the send, and a
        navigation onto this view. Refuses the two waits it can see will
        never end: this task already holding the lock, and a holder queued,
        through any number of other views' locks, on a lock this task holds.
        A wait it cannot see through (the holder awaiting a task this one
        runs in) logs a warning once it has lasted
        ``_RELOAD_WAIT_WARN_SECONDS``. Releasing the turn replays a render
        deferred while it was held; during a send the replay defers again,
        and the send's delivery release runs it once the message exists.
        """
        current = asyncio.current_task()
        if _is_own_task(self._reload_task):
            if self._reload_label == _NAVIGATION_TURN:
                raise RuntimeError(
                    f"{method} called while {self._reload_label} holds "
                    f"{type(self).__name__}'s reload turn in this task, from its on_return(), "
                    f"on_load(), "
                    f"a rebuild= or nav_rebuild hook, or the build_ui() a V1 view with no "
                    f"nav_rebuild is drawn with. Navigation runs on_load() itself and ships "
                    f"the view once these return, so a reload here is not needed."
                    f"\n  Fix: drop the {method}, and set any state the load reads before "
                    f"navigating (a constructor keyword, or push() a view built beforehand)."
                )
            raise RuntimeError(
                f"{method} called while {self._reload_label} holds "
                f"{type(self).__name__}'s reload turn in this task: from its own on_load() "
                f"or render path (a V1 send with no content draws its first embed from "
                f"build_ui()), or another view's reload awaited from there. That run "
                f"already loads this view.\n  Fix: keep on_load to loading this view's own "
                f"data, and reload any other view after this one returns."
            )
        cycle = self._reload_wait_cycle(current)
        if cycle is not None:
            path = " -> ".join(type(view).__name__ for view in cycle)
            raise RuntimeError(
                f"{method} on {type(self).__name__} would wait forever: the reload "
                f"holding its lock is queued on {path}, whose lock this task holds. "
                f"Views whose on_load awaits each other's reload()/load() deadlock "
                f"when both start at once.\n  Fix: keep on_load to loading this view's own "
                f"data, and reload any other view after this one returns."
            )
        render = self._live_render_task()
        watchdog = None
        if (
            self._reload_lock.locked()
            or self._turn_claims
            or (render is not None and not _is_own_task(render))
        ):
            # Any wait at all: behind a holder, behind a waiter a release has
            # woken but not yet run (the lock reads free then), or behind a
            # state render.
            watchdog = asyncio.get_running_loop().call_later(
                _RELOAD_WAIT_WARN_SECONDS, self._warn_long_reload_wait, method
            )
        if current is not None:
            _RELOAD_WAITING[current] = self
            # A close waiting on a render this task runs would wait on this
            # wait: it looks again, and goes on without the render.
            _wake_waiting_closes()
        self._turn_claims += 1
        acquired = False
        try:
            while True:
                # A state render takes no turn and rebuilds the tree as it goes,
                # so one already running finishes first. None starts meanwhile:
                # the render gate defers while this claim is open.
                while (render := self._live_render_task()) is not None and not _is_own_task(render):
                    await self._round_end()
                await self._reload_lock.acquire()
                # A joiner the last holder started may still be building. It is
                # waited for with the lock free, since its build may take the
                # turn; while the lock is held no task can join anew. A joiner
                # taking the turn skips the joiners queued for it, which would be
                # waiting on it.
                if not self._building_elsewhere(queued=current not in self._joiners):
                    break
                self._reload_lock.release()
                watchdog = await self._wait_for_joiner(method, watchdog)
            acquired = True
        finally:
            self._turn_claims -= 1
            _RELOAD_WAITING.pop(current, None)
            if watchdog is not None:
                watchdog.cancel()
            if not acquired:
                self._replay_if_owed()
        self._reload_task = current
        self._reload_label = method
        self._reload_mark = mark = object()
        lineage = _RELOAD_LINEAGE.set(_RELOAD_LINEAGE.get() | {mark})
        try:
            yield
        finally:
            self._reload_task = None
            self._reload_label = None
            self._reload_mark = None
            _reset_var(_RELOAD_LINEAGE, lineage)
            self._reload_lock.release()
            self._replay_if_owed()

    @contextlib.asynccontextmanager
    async def _within_reload_turn(self, method: str, *, lineage: bool = False):
        """Take this view's reload turn, or run inside the one this task holds.

        For a load a notification drives: the notification can fire inline
        from inside this view's own reload (its ``on_load`` dispatched), and
        that reload is already the serialized run, so taking the turn again
        would raise rather than wait. With ``lineage``, a task the holder
        started while holding the turn runs inside it as well: the holder
        may be awaiting it (``asyncio.gather()`` from ``on_load()``), and
        waiting for the turn would then never end. The same holds for a task
        a state render started, since a turn taker waits for that render.
        """
        current = asyncio.current_task()
        holder = self._reload_task
        if _is_own_task(holder):
            yield
            return
        render = self._render_task
        marks = _RELOAD_LINEAGE.get()
        if lineage and (
            (holder is not None and self._reload_mark in marks)
            or (render is not None and render is not current and self._render_mark in marks)
        ):
            # Two joiners would build one tree at once (two regions turned
            # through one gather()), so they take turns. A task one of them
            # started carries its mark and runs inside it, as it does inside
            # the holder.
            watchdog = None
            try:
                while self._building_elsewhere():
                    watchdog = await self._wait_for_joiner(method, watchdog)
            finally:
                if watchdog is not None:
                    watchdog.cancel()
            joined = object()
            self._joiners.setdefault(current, []).append(joined)
            lineage_token = _RELOAD_LINEAGE.set(_RELOAD_LINEAGE.get() | {joined})
            try:
                yield
            finally:
                _reset_var(_RELOAD_LINEAGE, lineage_token)
                stack = self._joiners[current]
                stack.remove(joined)
                if not stack:
                    del self._joiners[current]
                self._joiner_left.set()
                self._replay_if_owed()
            return
        async with self._reload_turn(method):
            yield

    async def _wait_for_joiner(self, method: str, watchdog):
        """Wait for a joiner to leave its section, and return the wait's watchdog.

        The watchdog is armed on the first wait, so a joiner whose build
        never ends is logged once ``_RELOAD_WAIT_WARN_SECONDS`` have passed;
        the caller cancels it, and a wait cut off here cancels it itself.
        """
        if watchdog is None:
            watchdog = asyncio.get_running_loop().call_later(
                _RELOAD_WAIT_WARN_SECONDS, self._warn_long_reload_wait, method, True
            )
        self._joiner_left.clear()
        try:
            await self._joiner_left.wait()
        except GeneratorExit:
            raise
        except BaseException:
            watchdog.cancel()
            raise
        return watchdog

    def _building_elsewhere(self, *, queued: bool = False) -> bool:
        """Whether another task is building inside a turn or render it joined.

        One whose section this task runs inside (it started this task) is the
        caller's own. One queued for this view's turn counts only with
        ``queued``: its build is suspended part way, which matters to a turn
        taker about to build, while a joiner waiting on it could wait forever
        (the holder that task queues behind may be awaiting that joiner).
        """
        marks = _RELOAD_LINEAGE.get()
        for task, stack in self._joiners.items():
            if _is_own_task(task) or (not queued and _RELOAD_WAITING.get(task) is self):
                continue
            if not any(mark in marks for mark in stack):
                return True
        return False

    def _reload_wait_cycle(self, current) -> Optional[list]:
        """The views ``current`` would wait through to reach its own lock, or ``None``.

        Follows this view's holder to the view that holder is queued on,
        then to that view's holder, until the chain ends or comes back to
        ``current``. A view's state render counts as its holder, since a
        turn taker waits for it.
        """
        chain = []
        holder = self._reload_task or self._live_render_task()
        seen = set()
        while holder is not None and holder not in seen:
            seen.add(holder)
            waiting_on = _RELOAD_WAITING.get(holder)
            if waiting_on is None:
                return None
            chain.append(waiting_on)
            holder = waiting_on._reload_task or waiting_on._live_render_task()
            if holder is current or _is_own_task(holder):
                return chain
        return None

    def _warn_long_reload_wait(self, method: str, joiner: bool = False) -> None:
        """Log a reload-turn wait that has lasted ``_RELOAD_WAIT_WARN_SECONDS``.

        With ``joiner`` the wait is for a page turn or toggle still building
        on the view, which ends when that build returns.
        """
        name = type(self).__name__
        if joiner:
            logger.warning(
                f"{method} on {name} has waited {_RELOAD_WAIT_WARN_SECONDS:g}s for a "
                f"region or collapsible render to finish building. It goes on until "
                f"that render's build returns."
            )
            return
        holder = self._reload_label or (
            "on_state_changed()" if self._render_task is not None else "another reload"
        )
        logger.warning(
            f"{method} on {name} has waited {_RELOAD_WAIT_WARN_SECONDS:g}s "
            f"for {holder} to release the view's reload turn. If that run is waiting on "
            f"this call (it awaits asyncio.gather() or a task it created, and that task "
            f"is the one waiting here), the wait never ends. Keep on_load and "
            f"on_state_changed to this view's own data, and reload or load any other "
            f"view after they return."
        )

    # // ==================( State Renders )================== // #

    async def _handle_state_notification(self, state, action):
        """React to state changes with update coalescing.

        When multiple dispatches trigger this callback concurrently on the
        same view (e.g. two players clicking buttons at once in a shared
        game), the second notification sets a pending flag and returns
        immediately. The first notification re-runs ``on_state_changed``
        with the latest store state after completing, capturing both
        changes in a single rebuild + edit cycle.

        Notifications that reach a torn-down view are dropped outright. The
        cross-view fan-out is fire-and-forget, so a task created ahead of a
        teardown can run after ``exit()`` completes; rebuilding then renders
        into a view that is no longer interactive, and reads attributes the
        teardown already cleared (an exited child's parent link, for
        example). A view inside its timeout window is not torn down: an
        ``on_timeout`` override that dispatches instead of delegating to
        ``super()`` keeps its subscription, and its final render ships.

        Once the Continue button has been armed, subsequent
        notifications are dropped: the view is intentionally frozen on the
        Continue button so it stays clickable inside the 90-second
        pre-warning window. Allowing rebuilds to proceed would clobber the
        button and leave the user with no recovery path once the
        interaction token expires. The check runs in ``_may_render_now``,
        before ``on_state_changed`` is called, so an override of that hook
        cannot rebuild over the button.
        """
        logger.debug(f"View '{self.id}' received state update for action '{action['type']}'")
        try:
            await self._render_from_state()
        except RuntimeError as e:
            if not self._closed_session(e):
                raise
            self._log_render_failure(e)

    async def _render_from_state(self) -> bool:
        """Run ``on_state_changed`` against current state, coalescing overlaps.

        The body of :meth:`_handle_state_notification`, and the replay a
        released reload turn schedules. Skips a torn-down or armed view.
        Returns whether ``on_state_changed`` ran here: not when the render
        was declined, deferred, or folded into one already running.

        Never waits on the reload turn. While another task holds it (a
        reload, a load, a send, or a navigation onto this view) the render
        is recorded and replayed when the turn is released, against the
        state as it stands then. Waiting instead deadlocks whenever the
        holder is awaiting the notifying task, which is what an ``on_load``
        that dispatches from ``asyncio.gather`` or a spawned task produces.

        A notification that coalesced into a render in progress re-runs it
        once that render finishes, and the re-run passes the same checks: in
        the meantime the view can have been torn down or armed, or another
        task can have taken the reload turn.
        """
        if not self._may_render_now():
            return False

        if self._update_lock.locked():
            self._update_pending = True
            self._pending_click_errors = _with_asking_clicks(self._pending_click_errors)
            return False

        async with self._update_lock:
            self._render_task = asyncio.current_task()
            self._render_mark = mark = object()
            lineage = _RELOAD_LINEAGE.set(_RELOAD_LINEAGE.get() | {mark})
            asking = None
            try:
                while True:
                    self._update_pending = False
                    self._render_rounds += 1
                    # The state can be newer than the action that asked for the render.
                    self._recheck_state_selection(self._read_state_selection())
                    landed: list = []
                    try:
                        with _landings_noted() as landed:
                            await self._run_state_changed(self.state_store.state)
                    except asyncio.CancelledError as error:
                        if not any(view is self for view in landed):
                            self._forget_state_selection(error)
                        raise
                    except Exception as error:
                        # One raised after its edit landed has nothing to draw again.
                        if not any(view is self for view in landed):
                            self._forget_state_selection(error)
                        # A round reads the state when it runs, so the clicks
                        # whose notifications folded in meanwhile asked for it too.
                        _note_click_error(error, self._pending_click_errors)
                        raise
                    self._render_rounds_done = self._render_rounds
                    self._end_render_round()
                    if not self._update_pending:
                        break
                    # The re-run, and a deferral of it the check below records,
                    # stand for the notifications that coalesced, not for a
                    # late render this one was.
                    late = _RENDER_ORIGIN.get()
                    if late is not None and late[0] is self:
                        _RENDER_ORIGIN.set(None)
                    # Likewise for the clicks whose notifications folded in,
                    # before the check below, which a deferral records from.
                    folded, self._pending_click_errors = self._pending_click_errors, ()
                    if asking is None:
                        asking = _CLICK_ERRORS.set(folded)
                    else:
                        _CLICK_ERRORS.set(folded)
                    if not self._may_render_now():
                        break
            finally:
                if _destroyed():
                    raise
                self._render_task = None
                self._render_mark = None
                _RELOAD_LINEAGE.reset(lineage)
                if asking is not None:
                    _reset_var(_CLICK_ERRORS, asking)
                # Also for a round cut short by a raise or a cancel, so a close
                # waiting on it goes on and a later close owes it nothing.
                self._render_rounds_done = self._render_rounds
                self._end_render_round()
                if self._replay_after_render:
                    self._replay_after_render = False
                    self._replay_if_owed()
        return True

    def _end_render_round(self) -> None:
        """Wake whatever waits for the state render round in progress to end.

        Also wakes a close to look again for a render waiting on it.
        """
        waiters, self._round_waiters = self._round_waiters, []
        for waiter in waiters:
            # One left by a loop that has since closed has no one to wake.
            if not waiter.done() and not waiter.get_loop().is_closed():
                waiter.set_result(None)

    async def _round_end(self, timeout: Optional[float] = None) -> None:
        """Wait for the state render round in progress to end, or for a wake."""
        waiter = asyncio.get_running_loop().create_future()
        self._round_waiters.append(waiter)
        if timeout is None:
            await waiter
        else:
            await _bounded_wait(waiter, timeout)

    def _live_render_task(self) -> Optional[asyncio.Task]:
        """The task running this view's state render, unless it can no longer run.

        A render its loop dropped unfinished runs no cleanup and leaves its
        task set; one that is done, or whose loop has closed, renders nothing.
        """
        task = self._render_task
        if task is None or task.done() or task.get_loop().is_closed():
            return None
        return task

    def _render_waits_on(self, current) -> bool:
        """Whether this view's state render waits, through other views, on ``current``.

        Follows the render to the view whose reload turn it is queued on, or
        whose render a close it runs waits for, then to that view's holder,
        as the reload turn's own walk does.
        """
        holder = self._live_render_task()
        seen = set()
        while holder is not None and holder not in seen:
            if holder is current or _is_own_task(holder):
                return True
            seen.add(holder)
            view = _RELOAD_WAITING.get(holder)
            if view is not None:
                holder = view._reload_task or view._live_render_task()
                continue
            view = _RENDER_WAITING.get(holder)
            holder = None if view is None else view._live_render_task()
        return False

    async def _deliver_queued_renders(self, method: str) -> None:
        """Let the state changes dispatched before a close reach this view first.

        A dispatch notifies every view but the acting one on a task of its
        own, so a close made right after it (``exit_children()`` after a
        final dispatch) would otherwise reach the view before that task ran,
        and the render, declined as closing, would leave the screen from
        before the change. Starts the view's notification still waiting for
        room (``_RenderScheduler.start_now``), then waits for it and for the state
        render round they are folded into: the round in progress, and the
        re-run it owes when one arrived while it ran. Later rounds stand for
        later dispatches, so a view rendering without pause does not hold its
        close. Not from inside that render or a task it started, which the
        render may be awaiting, nor for a render waiting on this close
        through another view's reload turn or close, which would never end.
        Not for a view with no message either (deleted, or never sent): there
        is nothing to show the change on, and the render would run the view's
        own build against a message that is gone.
        """
        if not self._message:
            return
        render = self._live_render_task()
        if render is not None and (
            _is_own_task(render) or self._render_mark in _RELOAD_LINEAGE.get()
        ):
            return
        # Started now, not when the store has room: the renders holding it may
        # be waiting on this close.
        renders = self.state_store._renders
        queued = renders.start_now(self.id)
        if queued is None and render is None:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _QUEUED_RENDER_WAIT_SECONDS
        current = asyncio.current_task()
        _RENDER_WAITING[current] = self
        try:
            # A queued notification becomes the render, or folds into the one
            # running, as it starts, on the loop's next turn.
            while queued is not None and renders.unstarted(self.id, queued):
                if loop.time() >= deadline:
                    raise asyncio.TimeoutError
                await asyncio.sleep(0)
            render = self._live_render_task()
            if render is not None and not _is_own_task(render):
                owed = self._render_rounds + (1 if self._update_pending else 0)
                while self._live_render_task() is not None and self._render_rounds_done < owed:
                    if self._render_waits_on(current):
                        logger.debug(
                            f"{method} on {type(self).__name__} went on without the render of a "
                            f"state change dispatched before it: the render waits on this close."
                        )
                        return
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise asyncio.TimeoutError
                    await self._round_end(remaining)
        except asyncio.TimeoutError:
            logger.warning(
                f"{method} on {type(self).__name__} waited {_QUEUED_RENDER_WAIT_SECONDS:g}s "
                f"for a state change dispatched before it to render, and went on without it."
            )
        finally:
            if _destroyed():
                raise
            _RENDER_WAITING.pop(current, None)

    async def _redraw_from_state(self) -> None:
        """Redraw a V1 view through its state render, rendering by default when that sends nothing.

        The view's own ``on_state_changed()`` renders its content, which
        lives outside the tree. An override that renders only on some
        changes, or never, would leave the redraw unsent and the message on
        the older screen it was owed for, so the default render ships then:
        ``build_ui()`` and the dict it returns, which a close freezing the
        message ships too. A render declined, deferred, or folded into one
        already running is owed elsewhere.
        """
        asked = self._render_seq
        if await self._render_from_state() and self._render_seq == asked:
            await self._render_by_default()

    async def _render_by_default(self) -> None:
        """Render as the base ``redraw()`` does, past an override of it or ``on_state_changed()``.

        Calls the base method directly, so a view's own ``redraw()`` is not run.
        """
        await _LoadingMixin.redraw(self)

    async def _run_state_changed(self, state) -> None:
        """Run ``on_state_changed()``, warning once per class if it overruns budget.

        A reactive rebuild seam (a live board rebuilding on a state change)
        competes with the interaction ack the same way ``on_load`` does, but its
        duration is otherwise only sampled under DevTools perf profiling, so a
        production board renders through no surfaced timing. This warns at the
        always-on seam when an OVERRIDE overruns ``auto_defer_delay``. The
        default ``on_state_changed`` (build_ui + refresh) is not timed here --
        its cost is the user's build_ui plus the message edit, neither of which
        this coarse budget cleanly isolates.

        The budget is an acknowledgement deadline, so the timing runs only while
        an interaction is in flight. A rebuild driven by a timeout or an
        out-of-band dispatch races no ack, and its elapsed time is dominated by
        the message edit rather than by the rebuild.

        The hook runs inside the view's own render context, as ``build_ui()``
        and ``on_load()`` do: ``get_current_theme()`` answers with the view's
        theme, and a composite it builds by hand takes the state of the one
        the view last showed, rather than whatever render dispatched.
        """
        from ..theming.context import theme_context

        with theme_context(self._render_theme(), view=self):
            if (
                type(self).on_state_changed is _LoadingMixin.on_state_changed
                or _CURRENT_INTERACTION.get() is None
            ):
                await await_maybe(self.on_state_changed(state))
                return
            start = time.monotonic()
            await await_maybe(self.on_state_changed(state))
        elapsed = time.monotonic() - start
        if elapsed > self.auto_defer_delay:
            cls_name = type(self).__name__
            if cls_name not in _slow_render_warned:
                _slow_render_warned.add(cls_name)
                logger.warning(
                    f"{cls_name}.on_state_changed() took {elapsed:.1f}s, over "
                    f"auto_defer_delay ({self.auto_defer_delay}s). A slow reactive "
                    f"rebuild competes with interaction acks. Keep HTTP off the "
                    f"render path: resolve from cache, or batch fetches into one round-trip."
                )

    async def redraw(self) -> Optional["RenderOutcome"]:
        """Draw the panel again from the view's data and show it.

        Call it after changing what the view shows, in a callback or
        anywhere else::

            async def add(self, interaction):
                self.count += 1
                await self.redraw()

        It runs ``build_ui()`` (sync or async) and then :meth:`refresh`. A
        ``StatefulView`` whose ``build_ui()`` returns a dict sends that dict
        with the edit, so the embed it builds is the one shown. A view with
        no ``build_ui()`` sends its tree as it stands. The patterns answer
        with their own render: the open tab, the current wizard step, the
        current page, the form.

        A state change runs it too, through the default
        :meth:`on_state_changed`, so overriding ``redraw()`` changes both.
        It loads nothing: :meth:`reload` runs ``on_load()`` first, for a
        Refresh button or a change to the data source.

        It takes the view's reload turn, so a ``reload()`` already running
        finishes first rather than building beside it; a ``redraw()`` the
        running reload's ``on_load()`` awaits (through ``asyncio.gather()``)
        runs inside it. On a closed view it builds and ships as
        ``build_ui()`` then ``refresh()`` do, with the controls as the
        close left them, so a closing card drawn by
        ``build_ui()`` still shows. The tab, wizard, paginator, leaderboard,
        and form views draw nothing on a closed view.

        Returns:
            What :meth:`refresh` returned, or ``None`` from a render that
            reports nothing.
        """
        return await self._draw_heard(self._redraw_in_turn)

    async def _redraw_in_turn(self) -> Optional["RenderOutcome"]:
        async with self._within_reload_turn("redraw()", lineage=True):
            build = getattr(self, "build_ui", None)
            content = {}
            if build is not None:
                result = await await_maybe(build())
                if isinstance(result, dict):
                    content = result
            return await self.refresh(**content)

    async def on_state_changed(self, state):
        """Update this view based on current state.

        The default implementation calls :meth:`redraw`: ``build_ui()`` (if
        the subclass defines it) followed by :meth:`refresh`. Override this
        method for custom state-driven updates, or override ``redraw()`` to
        change how the view draws on every route.

        ``build_ui()`` may be sync or async. If it returns a ``dict``, the
        dict is splatted as keyword arguments into :meth:`refresh` -- this
        is how V1 views pass a freshly built embed (``return {"embed":
        self._build_embed()}``) without needing a custom override. A return
        value of ``None`` (the V2 idiom: mutate the component tree, return
        nothing) calls ``refresh()`` with no extra kwargs.

        A view with no ``build_ui`` still refreshes. Its tree is composed
        elsewhere (in ``__init__``, or by a callback that rebuilds it), so
        the already-composed tree is what ships. The patterns override
        :meth:`redraw` to rebuild their own content: the form, paginator,
        leaderboard, tabs, and wizard. This is what a throttled refresh
        depends on: the
        deferred edit re-enters this method at the cooldown boundary, and
        returning without an edit would drop it. The render-hash
        short-circuit in :meth:`refresh` makes the call free when the tree
        is unchanged.

        A notification that arrives while another task is loading this view
        (a reload, a load, the send, a navigation onto it) is held and runs
        once that load finishes, so an override never sees the view
        part-way through ``on_load``.

        Args:
            state: The current application state.
        """
        await await_maybe(self.redraw())

    # // ==================( Declined Renders )================== // #

    def _declined_render(self) -> Optional["RenderOutcome"]:
        """The disposition of a render this view no longer owes, or ``None``.

        Checked by a render once it holds the reload turn, since the view can
        change while the render waits for it. A torn-down view has nothing
        left to build for: its close froze the tree as it stood. An armed
        view's tree carries its Continue button, and a rebuild would remove it
        with nothing able to bring it back. A view whose push or pop is in
        flight is neither: its render builds, and ``refresh()`` holds the
        edit for a rollback to ship, since replaying the state render would
        not re-run this one.
        """
        if self._torn_down():
            return self._closed_outcome()
        if self._continue_armed:
            return RenderOutcome.SKIPPED
        return None

    @contextlib.contextmanager
    def _render_scope(self):
        """Number a render that can outlast a close, for :meth:`_declined_late`.

        Yields ``[view, number, task]``: the number the render began under,
        which a ``refresh()`` made by the render or a task it started (an
        interim "Loading..." card) moves forward, since an edit of its own is
        not one it would cover. A render running inside another on this view
        in the same task (a V1 pattern's render inside ``reload()``) shares
        the outer one's; a render in a task that only copied it, which can
        outlive the outer render, takes a number of its own. What the render
        reads of the state is checked as it ends
        (:meth:`_state_selection_watched`).
        """
        current = _LATE_RENDER.get()
        task = asyncio.current_task()
        if current is not None and current[0] is self and current[2] is task:
            yield current
            return
        began = [self, self._render_seq, task]
        token = _LATE_RENDER.set(began)
        try:
            with self._state_selection_watched():
                yield began
        finally:
            _reset_var(_LATE_RENDER, token)

    def _closed_outcome(self) -> "RenderOutcome":
        """The disposition of a render that found its view closed.

        ``NO_MESSAGE`` when the message was deleted out from under the view,
        whose teardown followed from that, so a render reports the deletion
        however far that teardown had got; ``CLOSED`` for a close the view
        made itself.
        """
        return RenderOutcome.NO_MESSAGE if self._message_deleted else RenderOutcome.CLOSED

    def _without_message(self) -> "RenderOutcome":
        """The disposition of a render that found no message to edit.

        A closed view's (see :meth:`_closed_outcome`) when its close deleted
        the message or left it without one, as a restart's release does;
        else ``NO_MESSAGE``: not sent yet, or deleted out from under it.
        """
        if self._torn_down() or self._message_closed >= _MESSAGE_DELETE:
            return self._closed_outcome()
        return RenderOutcome.NO_MESSAGE
