# // ========================================( Modules )======================================== // #


import asyncio
import contextlib
import functools
import logging
import math
import time
from contextvars import ContextVar
from typing import Any, Callable, List, Optional

import discord
from discord import Interaction
from discord.ui import Item
from discord.ui.select import BaseSelect

from ..components.base import _require_bool
from ..components.inputs import _steps_of
from ..state.store import _CURRENT_INTERACTION
from ..utils.errors import _note_click_error
from ..utils.hooks import await_maybe
from ..utils.identity import _WeakIdentitySet
from ..utils.responses import (
    ACK_DEADLINE_SECONDS,
    DISCORD_CALL_ERRORS,
    _answer_with_tree,
    _answered_on_screen,
    _answered_too_late,
    _collect_replies,
    _collect_skipped_answers,
    _collect_stalled_renders,
    _failed_modal,
    _note_dropped,
    _note_loading_shown,
    _owes_render,
    _owing_pick,
    _passed_over,
    _rebase_owed_pick,
    _send_error_reply,
    _token_expiry,
    _turn_to_answer,
    ack_backstop,
    answer_with_skipped_render,
    describe_discord_error,
    open_modal_safe,
    respond_safe,
    ship_stalled_renders,
    trailing_ack,
)
from ..utils.tasks import _acquires_at_once, _bounded_wait, _destroyed, _reset_var
from ._common import _ANSWER_HANDLED
from ._custom_ids import _face_of, item_signature
from ._screen import _ScreenStatus

logger = logging.getLogger(__name__)

# How long a render waits for answers on the wire before it goes on without them.
_ANSWER_WAIT_SECONDS = 30.0

# View classes already warned that a pick's answer showed the pick undone; weak, so a
# class defined per command call is not kept alive by it, and matched by identity, since
# a class whose metaclass defines __eq__ alone is unhashable.
_PICK_UNDONE_WARNED = _WeakIdentitySet()

# View classes already warned that a click reached a view never sent; held the same way.
_NEVER_SENT_WARNED = _WeakIdentitySet()

# The arrival number of the click being handled, or None outside a click.
_CLICK_ORDER: ContextVar[Optional[int]] = ContextVar("cascadeui_click_order", default=None)

# While _redraw_for_click or an unchanged-tree answer runs: the view whose
# render answers an interaction, the task answering, and whether it still
# runs. Its refresh() ships an unchanged tree instead of skipping it, has
# other renders wait for its requests, and leaves refresh_degraded as it was.
_ANSWERING_WITH_RENDER: ContextVar[Optional[tuple]] = ContextVar(
    "cascadeui_answering_with_render", default=None
)


def _answers_for(view) -> bool:
    """Whether the running code is the library's answer rendering ``view``.

    The answer's own task, or while it runs a task whose whole body is one
    of the view's ``refresh()`` calls (what ``asyncio.gather`` makes of a
    refresh handed to it). A task started inside the answer copies the
    marker and is not the answer, whether user code or the library started
    it for a later render.
    """
    answering = _ANSWERING_WITH_RENDER.get()
    if answering is None or answering[0] is not view:
        return False
    task = asyncio.current_task()
    return answering[1] is task or (answering[2][0] and view._runs_a_refresh(task))


# Set while an answer goes out with code that may change the tree still
# running: the view, the digest its tree must still have where the edit
# serializes it, and a one-item flag cleared once that answer's refresh()
# returns, so a task the refresh starts does not carry the check into a later
# render.
_UNCHANGED_TREE: ContextVar[Optional[tuple]] = ContextVar("cascadeui_unchanged_tree", default=None)


class _TreeChanged(Exception):
    """The tree changed before an answer's edit serialized it, so nothing was sent."""


_SELECT_COMPONENT_TYPES = frozenset(
    t.value
    for t in (
        discord.ComponentType.string_select,
        discord.ComponentType.user_select,
        discord.ComponentType.role_select,
        discord.ComponentType.mentionable_select,
        discord.ComponentType.channel_select,
    )
)


def _picked_message_id(interaction: Interaction) -> Optional[int]:
    """The id of the message ``interaction`` picked a select option on, or None."""
    data = getattr(interaction, "data", None)
    if not isinstance(data, dict) or data.get("component_type") not in _SELECT_COMPONENT_TYPES:
        return None
    return getattr(interaction.message, "id", None)


def _redraw_owed_on(item, interaction: Interaction) -> Optional[int]:
    """The id of the message a click on ``item`` leaves owing a redraw, or None.

    A select pick, which the client shows until the message is edited, and a
    click on a control that changes its own label or style (a toggle, a cycle
    button), which the screen shows only once the message is edited.
    """
    if getattr(item, "_cascadeui_flips_itself", False) is not True:
        return _picked_message_id(interaction)
    return getattr(interaction.message, "id", None)


def _offers(options) -> set:
    """What tells the options of one select from another's: their values, or labels where values are places.

    A list numbered ``"0"``, ``"1"`` offers the same values on every page. Any
    other value names one thing, whose label may change with every render.
    """
    if all(option.value.isdigit() and len(option.value) <= 3 for option in options):
        return {(option.label.strip(), option.value) for option in options}
    return {option.value for option in options}


def _leaves_page(item) -> bool:
    """Whether a click on ``item`` reads nothing of the page: it goes to another, or closes the panel."""
    return (
        getattr(item, "_cascadeui_way_out", False) is True
        or getattr(item, "_cascadeui_leaves_page", False) is True
    )


def _controls_shown(message):
    """Every button and select on Discord's copy of ``message``."""
    pending = list(getattr(message, "components", None) or ())
    while pending:
        component = pending.pop()
        if isinstance(component, (discord.components.Button, discord.components.SelectMenu)):
            yield component
        elif isinstance(component, discord.components.SectionComponent):
            pending.extend(component.children)
            if component.accessory is not None:
                pending.append(component.accessory)
        elif isinstance(component, (discord.components.ActionRow, discord.components.Container)):
            pending.extend(component.children)


def _control_shown(message, custom_id: str):
    """The control with ``custom_id`` on Discord's copy of ``message``, or ``None``.

    An interaction carries its message as Discord held it when the click was
    made: the render its user saw, unless a newer edit was still on its way.
    """
    return next((c for c in _controls_shown(message) if c.custom_id == custom_id), None)


# A defer acknowledges an interaction without answering the user.
_DEFERRED_RESPONSES = frozenset(
    {
        discord.InteractionResponseType.deferred_channel_message,
        discord.InteractionResponseType.deferred_message_update,
    }
)

# Owner of the answer to a click from an earlier render, apart from the view
# it came to, so that view's teardown does not cancel the answer.
_STALE_CLICK_TASK_OWNER = "view_stale_click"

# The turn the running code belongs to: set by the click that took it and copied
# into every task that click starts, so release_turn() tells such a task from a stranger.
_TURN_LINEAGE: ContextVar[Optional["_InteractionTurn"]] = ContextVar(
    "cascadeui_turn_lineage", default=None
)
# How long a view goes without a landed render before the redraw that corrects
# two edits answered out of order.
_SWAP_SETTLE_SECONDS = 1.0
# How long a click waits for its turn before a warning names the click or modal
# holding it.
_TURN_WAIT_WARN_SECONDS = 30.0
_TURN_WAIT_WARNED: set = set()
_TURN_KEPT_WARNED: set = set()


def _turn_holder(turn) -> str:
    """What a warning calls the code holding ``turn``."""
    item = getattr(turn, "_control", None)
    if isinstance(item, discord.ui.Modal):
        return f"the modal {item.title!r}"
    if item is not None:
        label = getattr(item, "label", None)
        control = repr(label) if label else repr(getattr(item, "custom_id", None))
    else:
        data = getattr(getattr(turn, "_holder", None), "data", None)
        control = repr(data.get("custom_id")) if isinstance(data, dict) else None
    return "another click" if control is None else f"the click on {control}"


def _warn_turn_waited(view, dialog=None) -> Optional[float]:
    """Name what holds ``view``'s turn, once per class and holder, past the wait bound.

    A modal that has held the turn that long gives it up, since its callback
    may be waiting for the very click in line: a late click is better than a
    panel that never answers. One that took it later keeps it, and the seconds
    it has left are returned. ``dialog`` is a modal that waited instead, and stops.
    """
    turn = view._active_turn
    if turn is None:
        # Let go in this very step; the first click in line takes it next.
        return None
    holder = _turn_holder(turn)
    if dialog is not None:
        waited, ends = f"The modal {dialog.title!r}", (
            "still holds it, so the waiting modal now runs beside it"
        )
    else:
        waited, ends = "A click", "still holds it"
        if isinstance(getattr(turn, "_control", None), discord.ui.Modal):
            remaining = turn._since + _TURN_WAIT_WARN_SECONDS - time.monotonic()
            if remaining > 0:
                return remaining
            turn._let_go()
            ends = "held it, and has now given it up"
    marker = (type(view).__qualname__, holder, waited)
    if marker in _TURN_WAIT_WARNED:
        return None
    _TURN_WAIT_WARNED.add(marker)
    logger.warning(
        f"{waited} on {type(view).__name__} has waited {_TURN_WAIT_WARN_SECONDS:g}s for its "
        f"turn: {holder} {ends}. Clicks and modals on a view run one at a time."
        f"\n  Fix: wrap that callback's long wait in `async with self.release_turn():`, "
        f"or give the wait a timeout."
    )
    return None


class _TurnReleased:
    """The click turn given up for the block of ``release_turn()``, and taken back at its end.

    Given up only by the click's own task while it holds the turn, or by a modal
    running beside the click that opened it, which then inherits nothing until
    the block ends. The turn is taken back on any exit but a destroyed
    coroutine's, a cancel included, as ``asyncio.Condition.wait()`` takes its
    lock back; a second cancel during that wait ends it and leaves the turn
    with whichever click holds it.

    A class, not an async generator, for the reason ``_InteractionTurn`` gives.
    """

    __slots__ = ("_view", "_method", "_turn", "_beside", "_expired")

    def __init__(self, view, method: str) -> None:
        self._view = view
        self._method = method
        self._turn = None
        self._beside = None
        self._expired = None

    async def __aenter__(self) -> None:
        view = self._view
        turn = view._active_turn
        mine = _TURN_LINEAGE.get()
        if turn is not None and mine in turn._guests and mine._task is asyncio.current_task():
            turn._guests.remove(mine)
            mine._host = None
            self._beside, turn = turn, mine
        elif turn is None or turn._task is not asyncio.current_task():
            # A task the click started may run beside the click's own code, which
            # the turn keeps ordered, so it keeps the turn.
            if turn is not None and turn._held and _TURN_LINEAGE.get() is turn:
                marker = (type(view).__qualname__, self._method)
                if marker not in _TURN_KEPT_WARNED:
                    _TURN_KEPT_WARNED.add(marker)
                    logger.warning(
                        f"{type(view).__name__}: {self._method} was called in a task its "
                        f"click started, so the click keeps its turn.\n  Fix: call it in the "
                        f"click's own callback, with any timeout inside the block."
                    )
            return None
        self._turn = turn
        # Paused, not finished: an answer to a pick this click made still treats
        # the click's code as running until the turn is back, until a modal it
        # waits on is known closed (see _release_modal), or until the click's
        # token runs out, past which it can answer nothing. A loop timer of its
        # own: the view's timers are cancelled whenever a click re-times its Continue.
        if self._beside is None:
            turn._let_go()
        view._paused_turns.add(turn)
        self._expired = asyncio.get_running_loop().call_later(
            max(0.0, _token_expiry(turn._holder) - time.monotonic()),
            view._paused_turns.discard,
            turn,
        )
        return None

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        turn = self._turn
        if turn is None:
            return False
        try:
            if exc_type is not GeneratorExit:
                active = self._view._active_turn
                if self._beside is not None and active is self._beside:
                    # The click it ran beside still runs, and may be waiting for it.
                    turn._host = active
                await turn._enter()
        finally:
            if _destroyed():
                raise
            self._expired.cancel()
            self._view._paused_turns.discard(turn)
        return False


class _InteractionTurn:
    """A view's interaction lock, taken for an interaction.

    Once taken, ``_lock_held_for`` names the interaction it was taken for, so
    an answer to a select pick can tell the pick's own click (its callback
    replied, or waits on a raw modal it opened) from any other.

    The view's ``_active_turn`` names the turn holding the lock, with the task
    that took it, so ``release_turn()`` (and the library ``Modal.wait()`` built
    on it) can give up the turn of the task waiting and take it back after
    (``_let_go`` / ``_take_back``). ``_held`` says whether this turn holds the
    lock now: a take-back cut off by a second cancel leaves it False, and the
    exit then releases nothing, since the lock may be another click's by then.
    A click that waits past ``_TURN_WAIT_WARN_SECONDS`` for the lock logs a
    warning naming the click or modal holding it, and a modal that held it
    that long gives it up.

    A modal submitted while the click that opened it still holds the turn runs
    beside that click (``_host``), which may be waiting for it, and inherits the
    turn when the click ends (``_guests``). So does one that waited the bound for
    any other click.

    A class, not an async generator: closing a coroutine queued on the lock
    runs an async generator's cleanup on Python 3.14 and skips it on 3.10-3.12.
    """

    __slots__ = (
        "_view",
        "_holder",
        "_control",
        "_task",
        "_held",
        "_since",
        "_lineage",
        "_host",
        "_guests",
    )

    def __init__(self, view, holder, control=None):
        self._view = view
        self._holder = holder
        self._control = control
        self._task = None
        self._held = False
        self._since = 0.0
        self._lineage = None
        # The turn this one runs beside, and those running beside this one.
        self._host = None
        self._guests = []

    async def __aenter__(self) -> None:
        await self._enter()
        self._task = asyncio.current_task()
        self._lineage = _TURN_LINEAGE.set(self)

    async def __aexit__(self, *exc_info) -> None:
        if self._lineage is not None:
            _reset_var(_TURN_LINEAGE, self._lineage)
            self._lineage = None
        if self._held:
            self._let_go()
        elif self._host is not None:
            self._host._guests.remove(self)
            self._host = None

    def _let_go(self) -> None:
        view = self._view
        self._held = False
        if self._guests:
            # A modal still running beside this click inherits the turn, so
            # no later click runs beside it.
            heir, *others = self._guests
            self._guests = []
            heir._host, heir._held, heir._guests = None, True, others
            heir._since = time.monotonic()
            for guest in others:
                guest._host = heir
            view._active_turn, view._lock_held_for = heir, heir._holder
            return
        if view._active_turn is self:
            view._active_turn = None
        view._lock_held_for = None
        view._interaction_lock.release()
        ended = view._turn_ended
        if ended is not None and not ended.done():
            ended.set_result(None)

    async def _enter(self) -> None:
        """Take the turn, or run beside the one holding it.

        A modal waits no longer than the bound: the click holding the turn may
        be waiting for what its callback does, whether or not it opened it.
        """
        view = self._view
        if self._host is None:
            # Before Python 3.12 a bounded wait starts a step late, which would let a
            # click arriving now take a free turn first.
            at_once = _acquires_at_once(view._interaction_lock)
            if at_once or not isinstance(self._control, discord.ui.Modal):
                return await self._take_back()
            try:
                return await _bounded_wait(self._take_back(watched=False), _TURN_WAIT_WARN_SECONDS)
            except asyncio.TimeoutError:
                self._host = view._active_turn
            if self._host is None:
                return await self._take_back()
            _warn_turn_waited(view, self._control)
        self._host._guests.append(self)

    async def _take_back(self, *, watched: bool = True) -> None:
        view = self._view
        watchdog = None

        def watch(seconds: float) -> None:
            nonlocal watchdog
            watchdog = asyncio.get_running_loop().call_later(seconds, waited)

        def waited() -> None:
            # Armed again whatever held it: a modal may take the turn next.
            left = _warn_turn_waited(view)
            watch(_TURN_WAIT_WARN_SECONDS if left is None else left)

        if watched and not _acquires_at_once(view._interaction_lock):
            watch(_TURN_WAIT_WARN_SECONDS)
        try:
            await view._interaction_lock.acquire()
        finally:
            if _destroyed():
                raise
            if watchdog is not None:
                watchdog.cancel()
        self._held = True
        self._since = time.monotonic()
        view._lock_held_for = self._holder
        view._active_turn = self


def _library_control(item) -> bool:
    """Whether ``item``'s callback is one the library defined.

    A page turn, a tab, wizard navigation, or the Exit button answers its click
    only when its render ships, and none of the user's code runs to answer it
    otherwise. Read from the module the callback was defined in, the one
    signal a component carries of whose code it runs.
    """
    return _from_library(getattr(item, "_cascadeui_user_callback", None))


def _from_library(callback) -> bool:
    """Whether ``callback`` was defined in this package."""
    module = getattr(_unwrapped(callback), "__module__", None)
    return isinstance(module, str) and module.startswith("cascadeui.")


def _unwrapped(callback):
    """``callback`` with a ``functools.partial`` and a bound method taken off."""
    callback = getattr(callback, "func", callback)
    return getattr(callback, "__func__", callback)


def _control_name(item) -> str:
    """What a log line calls ``item``: the callback its click runs, else its label or id.

    A view with several controls is one class, so the class alone cannot say
    which callback a line is about. The ``custom_id`` comes last: an explicit
    one says nothing of the code, and one generated for a plain discord.py
    component may name no callback.
    """
    callback = _unwrapped(
        getattr(item, "_cascadeui_user_callback", None) or getattr(item, "callback", None)
    )
    name = getattr(callback, "__qualname__", None)
    # discord.py's own no-op callback names no callback of the view's.
    if isinstance(name, str) and callback is not Item.callback:
        return name
    text = getattr(item, "label", None) or getattr(item, "placeholder", None)
    return repr(text if isinstance(text, str) else getattr(item, "custom_id", None))


# // ========================================( Mixin )======================================== // #


class _InteractionMixin:
    """Interaction machinery for stateful views.

    Houses the auto-defer safety net, the serialized-callback wrapper,
    interaction response helpers (``respond``, ``open_modal``,
    ``safe_defer``), and ``on_error``. None of these methods touch
    navigation, session, or instance-limit state directly; all
    cross-concern access goes through attributes on the composed
    ``_StatefulMixin``.

    Not a public class. ``_StatefulMixin`` inherits from this so the
    public ``StatefulView`` / ``StatefulLayoutView`` hierarchy is
    unchanged.
    """

    # Clicks this view has received, counted before the lock (see _arrived_after).
    _clicks_received: int = 0
    # custom_id -> _clicks_received when that control's last click settled
    # (see components.base.run_unless_repeat); created on first use.
    _click_marks: Optional[dict] = None
    # (custom_id, user id) -> _clicks_received when that user's last click on
    # that button finished, inf while one runs; the interactions of their clicks
    # on it still running, oldest first; and user id -> the custom_id of their
    # last click on this view (see _note_press). All three are cleared once no
    # click is pending, since then no mark can drop one.
    _double_click_marks: Optional[dict] = None
    _double_click_running: Optional[dict] = None
    _last_press: Optional[dict] = None
    # Clicks that have finished being handled, run or dropped.
    _clicks_settled: int = 0
    # id -> (interaction, arrival time) of each click and library-modal
    # submission on this view still being handled (see _HandoffMixin): its
    # answer can reach the message long before its handling ends.
    _clicks_in_flight: Optional[dict] = None
    # The render number when a select pick on this view's message arrived. The
    # client shows the pick until the message is edited, so refresh() ships even
    # an unchanged tree until a render asked for after the pick lands.
    _pick_owed: Optional[int] = None
    # The click that made that pick, and the digest of the tree when it came:
    # an answer made while that click's code runs ships an unchanged tree only.
    _picked_by: Optional[Interaction] = None
    _pick_digest: Optional[int] = None
    # The last clicks whose picks were turned down (see _note_refused).
    _picks_refused: tuple = ()
    # The click owner_only, allowed_users, or required_permissions turned away.
    _refused_by_rule: Optional[Interaction] = None
    # Set while a refused pick waits for other clicks: the newest render asked for
    # when it was refused, the unanswered click it waits behind, whether one answered
    # with an edit since, and a future the next click to end resolves.
    _refused_at: Optional[int] = None
    _refused_beside: Optional[Interaction] = None
    _edited_since: bool = False
    _turn_ended: Optional[asyncio.Future] = None

    # // ==================( Auto-Defer Safety Net )================== // #

    def _warn_if_never_sent(self) -> None:
        """Warn once per class when a click reaches a view its own ``send()`` never sent.

        A discord.py send of the view (``interaction.response.send_message``,
        a followup, a channel) stores it and routes its clicks, but skips the
        send pipeline: the view is never registered and has no message, so
        every render it makes edits nothing. A pushed, popped, or restored
        view registers through its own seam and is not caught here.
        """
        if self.__dict__.get("_registered", True) or self._message is not None:
            return
        cls = type(self)
        if cls in _NEVER_SENT_WARNED:
            return
        _NEVER_SENT_WARNED.add(cls)
        logger.warning(
            f"{cls.__name__} received a click but was never sent through its own send(), "
            f"so it has no message and its renders edit nothing. "
            f"Fix: await {cls.__name__}(..., interaction=interaction).send() rather than "
            f"passing the view to a discord.py send (send_message(view=...), "
            f"followup.send(view=...), channel.send(view=...))."
        )

    async def _scheduled_task(self, item: Item, interaction: Interaction):
        """Override discord.py's internal dispatch to add auto-defer and serialization.

        Replicates View._scheduled_task with these additions:

        1. **Auto-defer timer** -- defers the interaction if it is still
           unanswered ``auto_defer_delay`` seconds after the click arrived
           (safety net for slow callbacks). With ``auto_defer`` off it
           covers the library's own waits (the access checks, a push or pop
           in flight, the lock) and stands down before a callback of the
           user's starts. A click the library answers itself (a dropped
           click, a control the library built) keeps it throughout.
        2. **Interaction lock** -- when ``serialize_interactions`` is True, rapid
           button clicks are processed one at a time. This prevents racing
           ``message.edit()`` calls that cause "didn't respond in time" errors.
           The auto-defer timer runs *outside* the lock so queued interactions
           are deferred before the 3-second Discord timeout.
        3. **Post-callback defer** -- after the callback finishes, if the
           interaction still hasn't been responded to, defer immediately.
           Callbacks that use ``dispatch() → on_state_changed → refresh()``
           edit the message via the channel REST endpoint, not the interaction
           response. Without this fallback, fast callbacks (< 2.5s) cancel the
           timer and the interaction goes unacknowledged. Runs whenever
           ``auto_defer`` is True. A dropped click, or a click on a control
           the library built, gets it whatever ``auto_defer`` is set to,
           since no code of the user's answers those. A callback or check
           that raises reaches ``on_error()`` first, as discord.py calls it,
           so this defer answers only what ``on_error()`` left. The click's
           timer stays armed through it, unless ``_hand_over_click`` stood it
           down for a user callback under ``auto_defer = False``.
        4. **Stale-click drop** -- a click is numbered on arrival, waits out a
           push or pop in flight, and is acknowledged and dropped without
           running its callback when the view has closed or navigated away.
           It is dropped too when the control the view holds in the clicked
           one's place is disabled (a rebuild replaces the objects and keeps
           their custom_ids), when the view holds none in its place and the
           newest tree it sent left the control out (judged once the click
           holds the lock), or when it is the second click of a
           double-click: one user's click on a button sent while their
           previous click on it is still running and has had no reply,
           edit, modal, or activity, unless the button sets
           ``allow_double_click``. The rule
           runs again once a queued click holds the lock, and a click that
           arrived on a disabled control stays dropped even if the control
           was re-enabled while it waited, since it came from an older
           screen. Under ``serialize_interactions``, such a click on an
           open view whose reply is still owed is answered with the view's
           current render, which corrects a screen showing an older one.
        """
        # Numbered on arrival, before the lock, so a callback can tell a click
        # queued behind another from one sent after it finished.
        self._clicks_received += 1
        order = _CLICK_ORDER.set(self._clicks_received)
        self._warn_if_never_sent()
        self._note_click_arrived(interaction)
        repeated = self._note_press(item, interaction)
        # A dropped click ran no callback of the user's that could answer it.
        dropped = False
        # The error on_error() was called with: an exception raised after it
        # came from on_error() itself and is not handed back to it.
        reported: list = []
        try:
            try:
                item._refresh_state(interaction, interaction.data)  # type: ignore

                # Before the checks and the callback, so a callback that blocks
                # the loop still has its ack in flight.
                if self.ack_first:
                    await self.safe_defer(interaction)

                # Armed before the access checks: an interaction_check that
                # fetches a member runs on the 3s clock too, and Discord drops an
                # interaction left unacked (10062). A deferred interaction can
                # still be refused: on_unauthorized replies through a followup.
                # With auto_defer off it stands down before a user callback
                # (``woke``; item 1 of the docstring).
                defer_task = woke = None
                disabled = getattr(item, "disabled", False) is True
                # A click the control's own owner_only will refuse runs no user
                # callback, so the library answers it, as it answers its own controls:
                # the timer stays armed through a slow on_unauthorized().
                library = _library_control(item) or self._owner_only_refuses(item, interaction)
                if not interaction.response.is_done():
                    if not (self.auto_defer or library):
                        woke = [False]
                    defer_task = asyncio.create_task(
                        self._auto_defer_timer(interaction, self._click_owner(item), woke)
                    )

                try:
                    # A refusal here answers with its words alone, as discord.py's
                    # check does: an edit would restart the view's timeout for a
                    # user the view does not admit. One that says refused=True asks
                    # for a pick to go back, which sends the tree as the screen
                    # shows it and runs nothing of the view's.
                    allow = await item._run_checks(interaction) and await await_maybe(
                        self.interaction_check(interaction)
                    )
                    if not allow:
                        said = self._said_refused(interaction)
                        shown = not said and _picked_message_id(interaction) is not None
                        hint = ""
                        # The view's own rules refuse through an override that calls super() too.
                        own = self._refused_by_rule is not interaction
                        if shown and own and not _from_library(self.interaction_check):
                            hint = (
                                ", and the person still sees the pick.\n  Fix: if this view's "
                                "own check refused it, pass refused=True to respond()."
                            )
                        self._log_dropped_click(
                            item,
                            f"an interaction check refused user {interaction.user.id}{hint}",
                            interaction,
                        )
                        if said:
                            await self._put_back_checked_pick(interaction)
                        # A refusal that sent nothing is still acknowledged.
                        dropped = True
                        return

                    # A click on a view that navigated away or closed would act on
                    # a message another view owns (a second Back click would rebuild
                    # the parent twice), so it is dropped and answered by the
                    # trailing ack, once a navigation in flight has decided.
                    # A click that waits for a navigation or an earlier click
                    # spends Discord's three seconds in line, so it keeps its
                    # backstop through a callback that answers it itself.
                    waited = self._navigation_in_flight() is not None
                    await self._wait_out_navigation("A click")
                    if self._closed():
                        self._log_dropped_click(item, "the view has closed", interaction)
                        dropped = True
                        return

                    if (
                        self.timeout
                        and self._click_refusal(item, disabled, repeated, interaction=interaction)
                        is None
                    ):
                        self._BaseView__timeout_expiry = time.monotonic() + self.timeout  # type: ignore

                    if self.serialize_interactions:
                        waited = waited or not _acquires_at_once(self._interaction_lock)
                        async with self._interaction_turn(interaction, control=item):
                            # A send in flight is not waited out, so a button that
                            # opens a modal still opens it while the panel is re-sent.
                            await self._wait_out_navigation("A click")
                            refusal = self._click_refusal(
                                item, disabled, repeated, in_turn=True, interaction=interaction
                            )
                            if refusal is not None:
                                dropped = await self._drop_click(
                                    item, interaction, refusal, defer_task
                                )
                                return
                            item = self._control_to_run(item, interaction)
                            await self._hand_over_click(defer_task, woke, waited)
                            with self._running_click(item, interaction):
                                await self._run_click_callback(item, interaction, reported=reported)
                    else:
                        refusal = self._click_refusal(
                            item, disabled, repeated, interaction=interaction
                        )
                        if refusal is not None:
                            dropped = await self._drop_click(item, interaction, refusal, defer_task)
                            return
                        item = self._control_to_run(item, interaction)
                        await self._hand_over_click(defer_task, woke, waited)
                        with self._running_click(item, interaction):
                            await self._run_click_callback(item, interaction, reported=reported)
                except Exception as e:
                    if reported:
                        raise
                    reported.append(e)
                    await self._report_error(interaction, e, item)
                finally:
                    if _destroyed():
                        raise
                    if defer_task is not None and not defer_task.done():
                        defer_task.cancel()

                    # Acknowledge unresponded interactions so Discord does not
                    # show "didn't respond in time". Common when callbacks use
                    # dispatch() → on_state_changed → refresh() which edits
                    # the message via the channel endpoint, not the interaction.
                    if self.auto_defer or dropped or library:
                        await trailing_ack(interaction, owner=self._click_owner(item), log=logger)
            except Exception as e:
                # Raised before the click's timer was armed, or by on_error() itself.
                if reported:
                    raise
                return await self._report_error(interaction, e, item)
        finally:
            if _destroyed():
                raise
            _CLICK_ORDER.reset(order)
            # Answered as an update, the click's token reaches the message past
            # the send's; a push or pop hands the message on with the handle.
            self._last_successor()._adopt_handle(interaction)
            self._note_click_settled(interaction)
            self._clicks_settled += 1
            if self._clicks_settled == self._clicks_received:
                self._double_click_marks = self._double_click_running = None
                self._last_press = None

    def _control_now(self, item: Item) -> Optional[Item]:
        """The control this view holds in ``item``'s place now, or ``None`` when it holds none.

        ``item`` itself while it is on the tree. A rebuild replaces the
        objects and keeps the custom_id, which names what the control does,
        so its successor is the control with the same component type and
        custom_id: the key discord.py routes a click by. A control built
        since the last render has no settled id yet; it is the successor when
        the id it will get is ``item``'s, which is when its label and
        :func:`item_signature` match. Of two such twins, which do the same
        thing, the one a person can click is the successor: matching a
        disabled twin first would drop a click on its enabled one.
        """
        successor = None
        unsettled = []
        for child in self.walk_children():
            if child is item:
                return item
            if getattr(child, "type", None) != item.type:
                continue
            if successor is None and getattr(child, "custom_id", None) == item.custom_id:
                successor = child
            elif self._derives_custom_id(child) and not getattr(
                child, "_cascadeui_stabilized", False
            ):
                unsettled.append(child)
        if successor is not None or not unsettled:
            return successor
        label, signature = getattr(item, "label", None), item_signature(item)
        twins = [
            child
            for child in unsettled
            if getattr(child, "label", None) == label and item_signature(child) == signature
        ]
        return next((c for c in twins if getattr(c, "disabled", None) is not True), None) or next(
            iter(twins), None
        )

    def _control_to_run(self, item: Item, interaction: Interaction) -> Item:
        """The control a click on ``item`` runs: ``item``, or the one in its place when no view holds it.

        ``remove_item()`` detaches a control at once, while discord.py routes
        clicks to it until the edit lands. A detached control's callback runs
        without the view's checks or its own ``owner_only``, so the control
        the view holds in its place, which does the same thing, takes the
        click, with the click's values.
        """
        if getattr(item, "view", False) is not None:
            return item
        current = self._control_now(item)
        if current is None or current is item:
            return item
        current._refresh_state(interaction, interaction.data)  # type: ignore
        return current

    def _owner_only_refuses(self, item: Item, interaction: Interaction) -> bool:
        """Whether ``item``'s own ``owner_only`` refuses the person who clicked."""
        return (
            getattr(item, "_button_owner_only", False) is True
            and self.user_id is not None
            and interaction.user.id != self.user_id
        )

    def _click_refusal(
        self,
        item: Item,
        arrived_disabled: bool,
        repeated: Optional[tuple] = None,
        in_turn: bool = False,
        *,
        interaction: Interaction,
    ) -> Optional[str]:
        """Why a click on ``item`` is dropped rather than run, or ``None`` to run it.

        Judged on the control the view holds now in ``item``'s place, since
        a rebuild leaves the object discord.py routed the click to enabled
        and off the tree. With none in its place, a click on a control no
        view holds (``remove_item()`` took it after discord.py routed the
        click) is dropped, and so is one on a control the newest tree the
        view sent left out, once the click holds the view's turn
        (``in_turn``), since it would act on the screen that replaced the
        one clicked. So is one made on a page the view has turned since, or
        is turning from (:meth:`_from_another_page`). A
        control a build has only taken off the tree is still on that screen,
        so ``item`` itself is judged. ``repeated`` is the
        key from ``_note_press`` for a click that repeats its user's last
        one; it is dropped when that user's previous click on the button
        had not finished as it arrived. A pick is dropped when nobody could
        make it on that select (:meth:`_pick_refusal`).
        """
        if self._closed():
            return "the view has closed"
        if self._from_another_page(item, interaction):
            return "the click was made on a page the view has turned since"
        current = self._control_now(item)
        if current is None:
            if getattr(item, "view", False) is None:
                return "the control is on no view"
            if in_turn and self._sent_since(item):
                return "the control is not on the view's current render"
            current = item
        if arrived_disabled or getattr(current, "disabled", False) is True:
            return "the control is disabled in the view's current render"
        # Read on the control the view holds now: a click routed to an older render's
        # button would find that one not picked yet, and run the pick a second time.
        # One its owner_only refuses is left to the callback, which says so.
        if getattr(current, "_cascadeui_picked", False) is True and not self._owner_only_refuses(
            current, interaction
        ):
            return "it is the option already picked"
        if (
            current is not item
            and isinstance(current, discord.ui.Select)
            and getattr(current, "_cascadeui_repicks", None) is not None
            and current._cascadeui_repicks(item.values)
        ):
            return "it is the option already picked"
        if repeated is not None and not self._arrived_after(
            (self._double_click_marks or {}).get(repeated, 0)
        ):
            return "the second click of a double-click"
        return self._pick_refusal(current, interaction) or self._place_refusal(current, interaction)

    def _place_refusal(self, button: Item, interaction: Interaction) -> Optional[str]:
        """Why a click on a button known by its place was made on another one, or ``None``.

        A persistent view keeps the ids ``choice_row()`` and ``button_row()``
        compose from an entry's place, and the entry in that place can change
        with the page. The message the click carries shows which it was. A
        button that only changed its label, such as a count of votes, is the
        one clicked (:meth:`_note_placed`).
        """
        if (
            getattr(button, "_cascadeui_known_by_place", False) is not True
            or self._derives_custom_id(button)
            or self._restored_unrendered()
        ):
            return None
        shown = _control_shown(interaction.message, button.custom_id)
        if shown is None:
            return None
        was, now = _face_of(shown), _face_of(button)
        if was == now or self._same_under(button, was):
            return None
        return f"the click was made on {was!r}, and {now!r} is in its place now"

    def _pick_refusal(self, select: Item, interaction: Interaction) -> Optional[str]:
        """Why a pick could not have been made on ``select`` as it is now, or ``None``.

        A select with a ``custom_id`` of its own keeps it while its options
        change, so a pick made on the page before reaches the next page's
        select, whose callback would apply it there. One naming an option
        this select lacks is dropped, and so is one whose own message shows a
        select sharing no option with it (:func:`_offers`): an empty pick
        names no option, and values can be the same on every page.
        A panel restored from before a restart still shows that run's
        options until its first render, so its picks are left alone.
        """
        data = getattr(interaction, "data", None)
        picked = data.get("values") if isinstance(data, dict) else None
        if (
            not isinstance(select, discord.ui.Select)
            or not isinstance(picked, list)
            or self._restored_unrendered()
        ):
            return None
        offered = {option.value for option in select.options}
        unknown = [value for value in picked if value not in offered]
        if unknown:
            return (
                f"the pick names options the control no longer has ({', '.join(map(str, unknown))})"
            )
        shown = _control_shown(interaction.message, select.custom_id)
        there = getattr(shown, "options", None)
        if there and _offers(there).isdisjoint(_offers(select.options)):
            return "the pick was made on a control with other options"
        return None

    def _note_press(self, item: Item, interaction: Interaction) -> Optional[tuple]:
        """Record a click, and return its double-click key when it repeats its user's last one.

        A double-click is two clicks in a row by one user on one button, the
        second sent before the first had a reply, edit, modal, or activity. A
        click on another control in between, such as fixing a field before
        submitting again, makes the next click a request of its own, and so
        does one sent once Discord accepted the first click's reply, edit,
        modal, or activity, a moment before the user's screen shows it. A
        dismissed modal sends Discord nothing, so a callback awaiting it never
        ends; counting the modal keeps the button usable, though only without
        ``serialize_interactions``, since the callback otherwise holds the
        view's lock. A reply or an edit the library sends after the ack counts
        as well, through the record each running click keeps.
        """
        user_id = getattr(interaction.user, "id", None)
        if self._last_press is None:
            self._last_press = {}
        previous = self._last_press.get(user_id)
        self._last_press[user_id] = getattr(item, "custom_id", None)
        key = self._double_click_key(item, interaction)
        if key is None or previous != key[0]:
            return None
        running = (self._double_click_running or {}).get(key)
        if running and _answered_on_screen(*running[-1]):
            return None
        return key

    @staticmethod
    def _double_click_key(item: Item, interaction: Interaction) -> Optional[tuple]:
        """The key a click on ``item`` is judged by as a double-click, or ``None`` if it is not.

        A button's click carries no value, so a user's second
        click on one button, sent while their first is still running and has
        had no reply, edit, modal, or activity, asks for what the first is
        already doing. Keyed by user as well, so one user's click never
        drops another's. A select's pick carries its values, and a button
        with
        ``allow_double_click`` takes every click.
        """
        if not isinstance(item, discord.ui.Button):
            return None
        if getattr(item, "allow_double_click", False) is True:
            return None
        custom_id = getattr(item, "custom_id", None)
        if custom_id is None:
            return None
        return (custom_id, getattr(interaction.user, "id", None))

    @contextlib.contextmanager
    def _running_click(self, item: Item, interaction: Interaction):
        """Mark a user's click on ``item`` running, then finished at the click count when the last ends.

        While it runs, the click keeps a record of what the library showed its
        user (``_collect_replies``), which the next click's judgment reads.
        """
        key = self._double_click_key(item, interaction)
        if key is None:
            yield
            return
        if self._double_click_marks is None:
            self._double_click_marks = {}
        if self._double_click_running is None:
            self._double_click_running = {}
        marks, running = self._double_click_marks, self._double_click_running
        marks[key] = math.inf
        replied: set = set()
        running.setdefault(key, []).append((interaction, replied))
        try:
            with _collect_replies(replied):
                yield
        finally:
            left = [entry for entry in running.get(key, ()) if entry[0] is not interaction]
            if left:
                running[key] = left
            else:
                running.pop(key, None)
                marks[key] = self._clicks_received

    async def _drop_click(
        self,
        item: Item,
        interaction: Interaction,
        reason: str,
        backstop: Optional[asyncio.Task] = None,
    ) -> bool:
        """Drop a click without running its callback, and return True (the caller's ``dropped``).

        Discord offers no click on a disabled component, so a click that
        reaches a control the view holds disabled came from a screen that
        does not show the view's current render: the click raced the render
        that disabled it, or a slower edit landed after a newer one and put
        an older render back. The second click of a double-click was sent
        before the first had shown its user anything. While the click's reply
        is still owed, the current render is sent as that reply, which costs
        the same one request as the bare acknowledgement and puts the screen
        right. When the acknowledgement ``backstop`` sent did not take,
        Discord has dropped the interaction, so the render goes through the
        message edit instead, as a stale click's does. A closed view's message
        is left as its close set it. Without ``serialize_interactions`` the
        render is not sent, since nothing orders it with the next click's
        edit. A render that fails is logged and the trailing acknowledgement
        answers instead.
        """
        self._log_dropped_click(item, reason, interaction)
        if (
            not self._closed()
            and self.serialize_interactions
            and not interaction.response.is_done()
        ):
            try:
                if backstop is not None and backstop.done():
                    # The baseline matches the tree; the message does not.
                    self._screen.stale("a click came from an older screen")
                    await self._send_current_render()
                elif self._owes_data():
                    # The tree is one the view holds no data for, so it is loaded first.
                    await self._run_click_callback(
                        item, interaction, run=self._draw_owed, reported=[]
                    )
                else:
                    await self._run_click_callback(item, interaction, run=self._redraw_for_click)
            except Exception:
                logger.warning(
                    f"Could not answer the interaction with the render of {type(self).__name__}",
                    exc_info=True,
                )
        return True

    async def _load_then_run(self, item: Item, interaction: Interaction) -> None:
        """Load what the view owes, and run the click when the screen it was made on still holds.

        The view held another page's data than the one clicked. When the load
        changes what is shown, the click runs nothing and the person clicks
        again on what is drawn, and so on a V1 view, whose embed no digest
        covers. One that fails again is the click's error.
        """
        shown = self._digest_or_none() if self._is_layout() else None
        await self._draw_owed(interaction)
        if shown is None or self._digest_or_none() != shown:
            self._log_dropped_click(item, "the page's data loaded again and changed", interaction)
            return
        refusal = self._click_refusal(item, False, in_turn=True, interaction=interaction)
        if refusal is not None:
            self._log_dropped_click(item, refusal, interaction)
            return
        await self._control_to_run(item, interaction).callback(interaction)

    async def _draw_owed(self, interaction: Interaction) -> None:
        """Load what the view owes and draw it, as the answer to ``interaction``."""
        token = _CURRENT_INTERACTION.set(interaction)
        try:
            await self._hear_owed()
            await await_maybe(self.redraw())
        finally:
            if _destroyed():
                raise
            _CURRENT_INTERACTION.reset(token)

    async def _redraw_for_click(self, interaction: Interaction) -> None:
        """Send the view's current render as the answer to ``interaction``."""
        running = [True]
        token = _CURRENT_INTERACTION.set(interaction)
        answering = _ANSWERING_WITH_RENDER.set((self, asyncio.current_task(), running))
        try:
            await self._send_current_render()
        finally:
            if _destroyed():
                raise
            running[0] = False
            _ANSWERING_WITH_RENDER.reset(answering)
            _CURRENT_INTERACTION.reset(token)

    async def _send_current_render(self, number: Optional[int] = None) -> None:
        """Send the view's current render to its message.

        A redraw that cannot go out now is owed whole and runs again with what
        the view shows then. While another task is building the tree (a render
        made now would ship it part built), it runs once that build ends, with
        the baseline cleared so it ships even when the tree has not changed (a
        ``load()`` builds and renders nothing). Inside a cooldown or rate-limit
        window the redraw does not waive, it runs at the window's end.
        A V1 view's content lives outside the tree: its ``nav_rebuild`` names
        it, as for the redraw after a failed navigation, and without one the
        view's own ``on_state_changed()`` renders it, or the default render
        (``build_ui()`` and its dict) when that renders nothing, unless the
        view is armed for its refresh handoff. Numbered when it is first
        asked for, and an owed redraw keeps that ``number``, so content a
        later render set (while ``nav_rebuild`` ran, or while the redraw was
        owed) stays.
        """
        if number is None:
            number = self._number_for_now()
        if self._redraw_waits(number):
            return
        if self._redraws_from_state():
            await self._render_late(self._redraw_from_state(), number)
            return
        kwargs = {}
        nav_rebuild = getattr(self, "nav_rebuild", None)
        if not self._is_layout() and nav_rebuild is not None:
            try:
                with self._state_selection_watched():
                    result = await await_maybe(nav_rebuild(self))
            except Exception as e:
                logger.warning(
                    f"nav_rebuild for {type(self).__name__} raised while redrawing its "
                    f"message; the components are sent alone: {e}"
                )
            else:
                if isinstance(result, dict):
                    kwargs = result
            # The hook awaited: a build or a window may have begun meanwhile.
            if self._redraw_waits(number):
                return
        await self._render_late(self.refresh(**kwargs), number)

    def _redraw_waits(self, number: int) -> bool:
        """Owe the redraw asked for at ``number`` whole when it cannot go out now, and say so.

        While another task builds the tree it runs again once that build
        ends; inside a cooldown or rate-limit window it does not waive, it
        runs at the window's end.
        """
        if self._another_task_renders():
            self._screen.stale("a redraw is owed whole")
            self._leave_to_build_elsewhere(origin=number)
            return True
        answering = self._acts_on_message(_CURRENT_INTERACTION.get())
        wait = self._throttle_until(acting=answering) - time.monotonic()
        if wait > 0:
            self._redraw_later(number)
            self._queue_deferred_refresh(wait)
            return True
        return False

    def _redraw_later(self, number: int) -> None:
        """Owe a redraw asked for at ``number``; of two owed, the earlier number stands for both."""
        if self._redraw_owed is None or number < self._redraw_owed:
            self._redraw_owed = number

    def _log_dropped_click(self, item, reason: str, interaction=None) -> None:
        """Record a click the library answers without running its callback.

        Names the id the click carried when ``interaction`` is given, since a
        rebuild may have given the clicked control another one since. A drop
        made inside a component's callback (a repeated toggle, a refused
        pick, a second Submit) also tells the component the click applied
        nothing, so the store records no ``COMPONENT_INTERACTION`` for it.
        """
        _note_dropped()
        clicked = (getattr(interaction, "data", None) or {}).get("custom_id")
        if isinstance(clicked, str):
            custom_id = clicked
        else:
            custom_id = item if isinstance(item, str) else getattr(item, "custom_id", None)
        logger.debug(f"Dropped a click on {type(self).__name__} ({custom_id!r}): {reason}")

    def _answer_stale_click(self, custom_id: str, interaction: Interaction) -> None:
        """Acknowledge a click whose control is no longer on this view's message.

        It was sent from a render the view has since replaced, so nothing
        runs, as for a click on a control the view holds disabled, and the answer
        keeps Discord from showing "didn't respond in time". It waits
        ``auto_defer_delay`` first and answers only if nothing else has:
        discord.py dispatches ``on_interaction`` after this, and a bot's own
        handler for the click keeps the response slot.

        When Discord's copy of the message still carries the clicked control,
        the message may show an older render than the view's (an edit Discord
        applied after a newer one), and every control on it is stale in the
        same way; or the click only raced the view's newest render. Unless a
        render has reached the message since the click arrived, the view's
        current render follows the acknowledgement, under the rules a click
        on a disabled control is redrawn by.
        """
        self._log_dropped_click(custom_id, "the control is not on the message any more")
        behind = _control_shown(interaction.message, custom_id) is not None
        arrived = self._superseded_at["tree"]

        async def answer_if_unanswered():
            await asyncio.sleep(self.auto_defer_delay)
            if interaction.response.is_done():
                return
            await trailing_ack(
                interaction, owner=f"{type(self).__name__} ({custom_id!r})", log=logger
            )
            # Acknowledged as an update, its token reaches the message the redraw edits.
            self._adopt_handle(interaction)
            if behind:
                await self._redraw_older_screen(interaction, arrived)

        self.task_manager.create_task(_STALE_CLICK_TASK_OWNER, answer_if_unanswered())

    async def _redraw_older_screen(self, interaction: Interaction, arrived: int) -> None:
        """Send the view's current render to a message that shows an older one.

        Sent through the message as a render of the view's own, since the
        click is already acknowledged, so a refresh cooldown holds it like
        any other; and inside the interaction lock, so a click still running
        renders first. Skipped once a render numbered after ``arrived`` has
        landed or stalled: that render carried the current tree, so a burst
        of clicks that raced one render sends one redraw. The view's last
        render landed, so its baseline matches the tree while the message
        shows something else.
        """
        if not self.serialize_interactions:
            return
        async with self._interaction_turn(interaction):
            message = self._message
            if (
                self._closed()
                or message is None
                or getattr(interaction.message, "id", None) != message.id
                or self._superseded_at["tree"] > arrived
            ):
                return
            self._screen.stale("a click came from an older screen")
            try:
                await self._send_current_render()
            except Exception:
                logger.warning(
                    f"Could not send the current render of {type(self).__name__} over an "
                    f"older one",
                    exc_info=True,
                )

    async def _redraw_after_swap(self) -> None:
        """Send the view's current render after two of its edits were answered out of order.

        Two edits in flight can reach Discord in either order, so the older
        one, answered last, may be what the message shows. The redraw goes out
        once no render has landed for ``_SWAP_SETTLE_SECONDS``, so a burst of
        clicks is followed by one redraw rather than one each, and in a turn of
        its own, since a click still running may have the tree half built.
        Nothing is sent when a render landed after the swap, which carried the
        current tree.
        Its own edit can be overtaken too, and is then followed by another.
        """
        try:
            while self._swapped:
                self._swapped = False
                seen = None
                while seen != self._superseded_at["tree"]:
                    seen = self._superseded_at["tree"]
                    await asyncio.sleep(_SWAP_SETTLE_SECONDS)
                turn = contextlib.nullcontext()
                if self.serialize_interactions:
                    turn = self._interaction_turn()
                async with turn:
                    if self._screen.status is _ScreenStatus.STALE:
                        await self._send_current_render()
        except Exception:
            logger.warning(
                f"Could not send the current render of {type(self).__name__} after "
                f"its edits were answered out of order",
                exc_info=True,
            )
        finally:
            if _destroyed():
                raise
            self._swap_redraw = False

    def _interaction_turn(self, holder=None, *, control=None) -> "_InteractionTurn":
        """Hold the interaction lock, recording ``holder`` as the interaction it was taken for.

        ``control`` is the item a click runs on, which the long-wait warning names.
        """
        return _InteractionTurn(self, holder, control)

    def _dialog_turn(self, interaction, *, opened_in=None, control=None):
        """The turn a modal's submission takes on the view that opened it, as a click takes one.

        The click that opened the modal may be waiting for this submission
        while it holds the turn (``Modal.wait()`` in a task of its own, an event
        the modal's callback sets), and the two would wait on each other, so
        the submission runs beside it and inherits the turn when that click
        ends. Code already running in a turn of this view is part of that turn.
        """
        if self.serialize_interactions is not True:
            return contextlib.nullcontext()
        turn = self._interaction_turn(interaction, control=control)
        running, mine = self._active_turn, _TURN_LINEAGE.get()
        if running is not None:
            if mine is running or mine in running._guests:
                return contextlib.nullcontext()
            if opened_in is running or opened_in in running._guests:
                turn._host = running
        return turn

    async def _run_click_callback(
        self, item: Item, interaction: Interaction, run=None, *, reported: Optional[list] = None
    ) -> None:
        """Run the click's callback, or ``run(interaction)`` in its place.

        A render the callback abandoned to keep the ack in time is sent again
        once the interaction is acknowledged. A click the callback left
        unanswered after skipping an unchanged render is answered with that
        render, where the library would otherwise defer it, and so is a
        select pick the callback left unanswered while it is still owed a
        redraw: the client shows the pick until the message is edited. A
        click on a control that changes its own look is owed one the same way.

        With ``reported`` (the click's own callback), a callback that raises
        reaches ``on_error()`` here, inside the pick's reply context, before
        any answer of the library's: the response is as the raise left it,
        as discord.py leaves it, and a reply through ``respond()`` answers an
        owed pick with the render first. The error is recorded in
        ``reported`` and not raised again. An answer ``on_error()`` leaves
        unsent then carries the tree only, and only when the callback left it
        as it was, since a raise can cut a rebuild short.
        """
        with _collect_stalled_renders() as stalled, _collect_skipped_answers() as skipped:
            message = self._message
            picked = None
            if message is not None and _redraw_owed_on(item, interaction) == message.id:
                self._pick_owed = picked = self._render_seq
                self._picked_by = interaction
                self._pick_digest = self._digest_or_none()
            answering = self.auto_defer or _library_control(item)
            raised = False
            if run is None and self._owes_data() and not _leaves_page(item):
                run = functools.partial(self._load_then_run, item)
            try:
                try:
                    # A reply through respond() answers with the render first.
                    with _owing_pick(
                        interaction,
                        self,
                        picked if answering else None,
                        baseline=self._pick_digest,
                        picked_by=interaction,
                    ):
                        try:
                            await (run or item.callback)(interaction)
                        except Exception as error:
                            if reported is None:
                                raise
                            raised = True
                            reported.append(error)
                            await self._report_error(interaction, error, item)
                except Exception:
                    if answering:
                        await self._answer_with_current_render(
                            interaction, skipped, picked, raised=True
                        )
                    raise
                if answering:
                    await self._answer_with_current_render(
                        interaction, skipped, picked, raised=raised
                    )
            finally:
                if _destroyed():
                    raise
                # Inside the interaction lock, so the next queued click renders
                # after it, and after a raise too, as a render that landed would.
                if stalled:
                    # Bounded, since every queued click waits on the lock; the
                    # backstop still acks if this cannot.
                    try:
                        await _bounded_wait(
                            trailing_ack(interaction, owner=self._click_owner(item), log=logger),
                            timeout=max(0.5, self.auto_defer_delay),
                        )
                    except asyncio.TimeoutError:
                        logger.debug(
                            f"Ack after a stalled render timed out in {type(self).__name__}"
                        )
                    await ship_stalled_renders(stalled)

    async def _answer_with_current_render(
        self,
        interaction: Interaction,
        skipped: dict,
        picked: Optional[int],
        *,
        raised: bool = False,
    ) -> None:
        """Answer a click its callback left unanswered with a skipped render or an owed pick.

        After a callback that ``raised``, the tree goes as it stands, and only
        while it matches the render that was skipped, or the tree the pick came
        to.
        """
        if skipped:
            if not raised:
                await answer_with_skipped_render(skipped, interaction)
                return
            for view, seq in list(skipped.values()):
                await _answer_with_tree(view, seq, interaction, view._screen.confirmed)
        elif picked is not None:
            # An answer made during the callback (a reply through respond()
            # sends the render first) is judged here too, on the tree as the
            # callback left it.
            answered = self.__dict__.pop("_pick_answered_by", None) is interaction
            if not raised:
                shown = self._superseded_at["tree"]
                await answer_with_skipped_render({id(self): (self, picked)}, interaction)
                await self._redraw_after_bare_defer(interaction, picked)
                if answered or self._superseded_at["tree"] > shown:
                    self._warn_if_pick_shown_undone(interaction)
                return
            await _answer_with_tree(self, picked, interaction, self._pick_digest)
            await self._redraw_after_bare_defer(interaction, picked, raised=True)

    def _warn_if_pick_shown_undone(self, interaction: Interaction) -> None:
        """Warn once per class when the answer to a pick shows its select still offering the pick unmarked.

        The library's answer carried the view's current render. A select
        there that still offers a picked value and marks none of the picked
        values shows its old choice or its placeholder, which reads as the pick undone unless
        the select is meant to clear after each pick (an action menu). A pick that cleared
        the select, a select no longer in the tree, one that shows any of the
        values, and one rebuilt without the values picked (a drill-down to
        its next list) pass. A user, role, or channel select offers every
        value, so only its marks decide. One the callback turned down with
        ``respond(refused=True)`` passes too.
        """
        data = getattr(interaction, "data", None)
        if not isinstance(data, dict) or self._said_refused(interaction):
            return
        values, custom_id = data.get("values"), data.get("custom_id")
        # The class itself: two classes of one name in two modules each warn once.
        name = type(self)
        if not isinstance(values, list) or not values or name in _PICK_UNDONE_WARNED:
            return
        for item in self.walk_children():
            if not isinstance(item, BaseSelect) or item.custom_id != custom_id:
                continue
            if isinstance(item, discord.ui.Select):
                if {option.value for option in item.options}.isdisjoint(values):
                    return
                shown = {option.value for option in item.options if option.default is True}
            else:
                shown = {str(default.id) for default in item.default_values}
            if shown.isdisjoint(values):
                _PICK_UNDONE_WARNED.add(name)
                if "_cascadeui_choice_row" in vars(item):
                    # Built by choice_row(), whose caller marks a pick through selected=.
                    base = vars(item)["_cascadeui_choice_row"]
                    labels = [option.label for option in item.options[:3]]
                    more = ", ..." if len(item.options) > 3 else ""
                    control = (
                        f"the choice_row(custom_id={base!r}) dropdown"
                        if base not in (None, "choice")
                        else f"the choice_row() dropdown of {', '.join(labels)}{more}"
                    )
                    fix = (
                        "keep the pick where the view builds the row and pass it as "
                        "choice_row(selected=...)"
                    )
                else:
                    control = f"select {custom_id!r}"
                    fix = (
                        "rebuild the select with the picked options marked default=True (or "
                        "its default_values set) before the callback returns"
                    )
                logger.warning(
                    f"{type(self).__name__} answered a pick on {control} with its current "
                    f"render, where the select still offers the value picked and does not mark "
                    f"it, so the pick does not stay on screen.\n  Fix: if the pick should "
                    f"stay shown, {fix}. If the callback refused it, pass refused=True to "
                    f"respond()."
                )
            return

    async def _redraw_after_bare_defer(
        self, interaction: Interaction, picked: int, *, raised: bool = False
    ) -> None:
        """Send a pick's owed render when a bare defer took the click's answer.

        The backstop's defer (a callback that ran past ``auto_defer_delay``)
        or ``ack_first`` answered the click before the callback finished, so
        the new label reaches the message only through an edit of the view's
        own, the one a callback calling ``refresh()`` would make: the click is
        bound, so a cooldown window does not hold it and a rate-limit window
        does. Only after a defer: a reply sent the render first, and a modal's
        submission answers with it. A tree that matches the view's last render
        is sent only for a select pick turned down with
        ``respond(refused=True)``: the client shows the pick until the message
        is edited, so it would read as taken. Left unsaid, the callback may
        have edited the message itself, which the view cannot see and a
        redraw would undo. The edit sent here goes out through the click
        (:meth:`_message_edit`) and spends none of the channel's. A tree
        that cannot be read ships, as the next refresh after one does. Passed
        over as the answer is: a closed view, ``serialize_interactions`` off,
        and a later render that already carried the tree. After a callback
        that ``raised``, the tree goes as it stands and only while it digests
        as the pick left it, since a raise can cut a rebuild short.
        """
        if (
            interaction.response.type is not discord.InteractionResponseType.deferred_message_update
            or _passed_over(self, picked)
        ):
            return
        current = self._digest_or_none()
        unchanged = self._screen.shows(current)
        picked_here = self._pick_owed is not None and _picked_message_id(interaction) is not None
        if unchanged and not (picked_here and self._said_refused(interaction)):
            if picked_here:
                logger.debug(
                    f"{type(self).__name__} sent nothing for a pick its callback left alone after "
                    f"the click was acknowledged, so the person still sees it picked.\n  Fix: if "
                    f"the callback refused it, pass refused=True to respond()."
                )
            return
        try:
            if unchanged:
                await self._answer_with_unchanged_tree(interaction, current)
                return
            if raised:
                if self._pick_digest is not None:
                    await self._answer_with_unchanged_tree(interaction, self._pick_digest)
                return
            token = _CURRENT_INTERACTION.set(interaction)
            try:
                await self._send_current_render()
            finally:
                if _destroyed():
                    raise
                _CURRENT_INTERACTION.reset(token)
        except Exception:
            logger.warning(
                f"Could not send the render a pick owed {type(self).__name__} after its "
                f"click was acknowledged",
                exc_info=True,
            )

    def _owing_refusal(self, interaction: Interaction):
        """Owe ``interaction`` the screen as it stands, for a pick refused outside its own callback.

        For a ``respond(refused=True)`` in this view's own check, or in a modal the
        pick opened: the click is answered with the tree first and the words
        follow, as for one in a callback. Nothing is owed where that could send
        another screen than the one shown (a tree that changed since, a restored
        view not drawn yet), or would wait for another click.
        """
        seq = picked_by = None
        if _picked_message_id(interaction) == getattr(self._message, "id", None):
            seq, picked_by = self._render_seq, interaction
        elif self._pick_owed is not None and self._acts_on_message(interaction):
            seq, picked_by = self._pick_owed, self._picked_by
        if seq is None or _owes_render(interaction) or self._refusal_baseline(interaction) is None:
            return contextlib.nullcontext()
        return _owing_pick(
            interaction,
            self,
            seq,
            baseline=self._refusal_baseline(interaction),
            picked_by=picked_by,
        )

    def _refusal_baseline(self, interaction: Interaction) -> Optional[int]:
        """The digest of the tree when it is the one on screen and no other click may be changing it."""
        if self._closed() or not self.serialize_interactions or self._restored_unrendered():
            return None
        baseline = self._pick_baseline(interaction)
        return baseline if baseline is not None and self._screen.shows(baseline) else None

    async def _put_back_checked_pick(self, interaction: Interaction) -> None:
        """Put back a pick the view's own check refused after the click was acknowledged.

        One refused sooner went back with the answer (:meth:`_owing_refusal`).
        While another click runs, that one's own render puts the pick back, and
        :meth:`_put_back_when_idle` sends one when it ended without any. One task
        waits for every pick refused meanwhile, since one edit puts them all back:
        a later one moves ``_refused_at``, the render that would have to be newer,
        and only an edit made after it counts.
        """
        if (
            self._refusing_click(interaction) is None
            or interaction.response.type
            is not discord.InteractionResponseType.deferred_message_update
        ):
            return
        if not self._behind_another_click(interaction):
            await self._put_back_now(interaction)
            return
        waiting, self._refused_at = self._refused_at, self._render_seq
        self._refused_beside, self._edited_since = self._unanswered_holder(), False
        if waiting is None:
            self.task_manager.create_task(
                _STALE_CLICK_TASK_OWNER, self._put_back_when_idle(interaction)
            )

    async def _put_back_when_idle(self, interaction: Interaction) -> None:
        """Put back what was refused beside other clicks, once none holds the turn or waits for it.

        It never joins the line, so a refused pick holds up nobody's click. A
        click answered with an edit put every pick back with it, and the view's
        tree would undo one the bot made itself.
        """
        try:
            while not _acquires_at_once(self._interaction_lock):
                self._turn_ended = asyncio.get_running_loop().create_future()
                await self._turn_ended
                ended, self._refused_beside = self._refused_beside, self._unanswered_holder()
                if (
                    ended is not None
                    and ended.response.type is discord.InteractionResponseType.message_update
                ):
                    self._edited_since = True
            shown = not self._edited_since and not _passed_over(self, self._refused_at)
        finally:
            if _destroyed():
                raise
            self._turn_ended = self._refused_at = self._refused_beside = None
        if shown:
            await self._put_back_now(interaction)

    async def _put_back_now(self, interaction: Interaction) -> None:
        """Edit the unchanged tree in through ``interaction``, when no click holds the turn.

        The edit holds the turn, so it is bounded a second short of
        ``auto_defer_delay``: past that, the timer would answer a click waiting
        behind it, which could then open no modal. A pick it did not put back
        stays owed, and the view's next render goes out for it.
        """
        turn = _turn_to_answer(self, interaction)
        if turn is None or self._refusal_baseline(interaction) is None:
            return
        async with turn:
            self._pick_owed = self._render_seq
            # More picks than the record keeps can be refused while this one waits.
            self._note_refused(interaction)
            try:
                await _bounded_wait(
                    self._put_back_refused_pick(interaction, self._refusal_baseline(interaction)),
                    max(0.5, self.auto_defer_delay - 1),
                )
            except asyncio.TimeoutError:
                logger.debug(f"Putting back a refused pick on {type(self).__name__} took too long")

    def _picked_here(self, interaction: Interaction) -> bool:
        """Whether ``interaction`` is a select pick on the view's message."""
        picked = _picked_message_id(interaction)
        return picked is not None and picked == getattr(self._message, "id", None)

    def _unanswered_holder(self) -> Optional[Interaction]:
        """The click holding the turn, when nothing has answered it yet."""
        holder = self._lock_held_for
        return None if holder is None or holder.response.is_done() else holder

    def _refusing_click(self, interaction: Interaction) -> Optional[Interaction]:
        """The click whose pick refusing ``interaction`` turns down: its own, or the one that opened its modal."""
        if self._picked_here(interaction):
            return interaction
        if (
            interaction.type is discord.InteractionType.modal_submit
            and self._pick_owed is not None
            and self._acts_on_message(interaction)
        ):
            return self._picked_by
        return None

    def _behind_another_click(self, interaction: Interaction) -> bool:
        """Whether another click holds the turn, or waits for it, as ``interaction`` is refused.

        A click waiting on the modal it opened is not another one to that modal.
        """
        holder = self._lock_held_for
        return (
            self.serialize_interactions is True
            and not self._closed()
            and holder is not interaction
            and (holder is None or holder is not self._refusing_click(interaction))
            and not _acquires_at_once(self._interaction_lock)
        )

    def _refusal_waits(self, interaction: Interaction) -> bool:
        """Whether a pick refused now goes back only by an edit sent after the words."""
        click = self._refusing_click(interaction)
        return click is not None and (
            self._behind_another_click(interaction)
            or (
                self.serialize_interactions is True
                and not self._closed()
                and (self._turn_paused_besides(click) or self._another_task_renders())
            )
        )

    def _note_refused(self, interaction: Interaction) -> None:
        """Record that the pick ``interaction`` made was turned down.

        By ``respond(refused=True)``, or by the control itself. The last sixteen
        are kept, since others can be refused before this one's check returns.
        """
        self._picks_refused = (*self._picks_refused[-15:], interaction)

    def _said_refused(self, interaction: Interaction) -> bool:
        """Whether the pick ``interaction`` made was turned down (:meth:`_note_refused`)."""
        return any(refused is interaction for refused in self._picks_refused)

    async def _put_back_refused_pick(self, interaction: Interaction, baseline) -> None:
        """Send the unchanged tree for a pick a modal's callback, or a check, refused late.

        The acknowledgement was spent, so no answer carried the render that
        puts the pick back. This edit does, as
        :meth:`_redraw_after_bare_defer`'s does for the pick's own click.
        ``baseline`` is the digest the tree must still have, None when another
        click may be changing it. A closed view's freeze has put it back.
        """
        if (
            self._pick_owed is None
            or self._closed()
            or not self._said_refused(interaction)
            or baseline is None
            or not self.serialize_interactions
            or interaction.response.type
            is not discord.InteractionResponseType.deferred_message_update
        ):
            return
        try:
            await self._answer_with_unchanged_tree(interaction, baseline)
        except Exception:
            logger.warning(
                f"Could not put back a pick that was refused on {type(self).__name__}",
                exc_info=True,
            )

    def _digest_or_none(self) -> Optional[int]:
        """The tree's digest, or None when a user item cannot be read."""
        try:
            return self._compute_tree_digest()
        except Exception:
            return None

    def _note_own_change(self, interaction: Interaction) -> None:
        """Take the tree a control just changed for ``interaction``'s click as its baseline.

        The control changes its own look before the user's callback runs, so
        an answer made from that callback compares the tree with the one the
        control left, not the one the click found.
        """
        if self._pick_owed is None or self._picked_by is not interaction:
            return
        self._pick_digest = self._digest_or_none()
        _rebase_owed_pick(interaction, self._pick_digest)

    def _pick_baseline(self, interaction=None) -> Optional[int]:
        """The tree's digest as it stood while no click on this view was changing it.

        While the click that made the owed pick still runs (its callback waits
        on a modal it opened, with the turn held or given up), that is the tree
        the pick came to. With no click running or waiting, it is the tree now.
        While another click holds the lock or waits for it, there is none. A
        modal's submission, passed as ``interaction``, does not count as
        another click while it holds the lock.
        """
        if interaction is None or self._lock_held_for is not interaction:
            if self._picked_by is not None and self._lock_held_for is self._picked_by:
                return self._pick_digest
            if not _acquires_at_once(self._interaction_lock):
                return None
        if self._turn_paused_for(self._picked_by):
            return self._pick_digest
        return self._digest_or_none()

    def _turn_paused_for(self, holder) -> bool:
        """Whether the click taken for ``holder`` has given up its turn mid-callback."""
        return holder is not None and any(turn._holder is holder for turn in self._paused_turns)

    def _turn_paused_besides(self, holder) -> bool:
        """Whether a click besides the one taken for ``holder`` has given up its turn mid-callback.

        Its turn is given up so other clicks run, but its code is not
        finished and may be part way through a rebuild, so an answer that
        would render waits as it would for a click holding the lock.
        """
        return any(turn._holder is not holder for turn in self._paused_turns)

    async def _answer_with_unchanged_tree(self, interaction: Interaction, baseline: int) -> None:
        """Answer ``interaction`` with the tree as it stands, if it still digests to ``baseline``.

        For an answer made while code that may change the tree still runs: a
        pick's callback that replied, a task it started, a modal callback.
        The tree is compared where the edit serializes it, so a reply made
        part way through a rebuild sends nothing and the rebuild renders its
        own result. Nothing runs to build the answer (no ``build_ui()``,
        ``on_state_changed()``, or ``nav_rebuild``), and a V1 message keeps
        its embed. Sent now or not at all: while another task builds the tree,
        or inside a rate-limit window, the reply goes out alone.
        """
        if self._another_task_renders():
            return
        if self._throttle_until(acting=True) > time.monotonic():
            return
        if self._digest_or_none() != baseline:
            return
        running = [True]
        token = _CURRENT_INTERACTION.set(interaction)
        answering = _ANSWERING_WITH_RENDER.set((self, asyncio.current_task(), running))
        unchanged = _UNCHANGED_TREE.set((self, baseline, running))
        try:
            await self.refresh()
        except _TreeChanged:
            logger.debug(
                f"Did not answer the interaction with the render of {type(self).__name__}: "
                f"its tree changed before the edit went out"
            )
        finally:
            if _destroyed():
                raise
            running[0] = False
            _UNCHANGED_TREE.reset(unchanged)
            _ANSWERING_WITH_RENDER.reset(answering)
            _CURRENT_INTERACTION.reset(token)

    async def _wait_out_answer(self, give_up: Optional[float] = None) -> None:
        """Wait while requests answering an interaction for this view are on the wire.

        An answer (a click's one-request render, or the library's answer)
        carries the tree as it stood when its request left, by the
        interaction endpoint, while other code can go on beside it (a task
        the callback gathered or started, a modal it opened, a render from
        elsewhere) and render by another endpoint, so a render waits for the
        answer's requests rather than overtake them. Only those requests
        count, never the answer's build, and each has its edit's own bound.
        An answer whose task is gone or whose loop is not this one holds
        nothing, and neither does one this render belongs to (a stalled
        render sent again holds its claim across its own refresh, which may
        hand work to tasks of its own).

        A stalled render sent again waits for every request claim (a request
        waits on nothing), but for other renders sent again only when their
        claims came before its own, so two of them never wait on each other. A render of
        the view's own answering a click in one request stops waiting at
        ``give_up``, the loop time its share of the acknowledgement's bound
        runs out, and goes as it would without the wait. Any render goes on
        after ``_ANSWER_WAIT_SECONDS``, logged: a ``refresh()`` override can
        wait on a task that renders this view, which no rule here can see.
        """
        loop = asyncio.get_running_loop()
        late = self._late_render_task()
        own = (asyncio.current_task(),) if late is None else (asyncio.current_task(), late)
        held = self._claims_held(own, loop)
        if not held:
            return
        limit = loop.time() + _ANSWER_WAIT_SECONDS
        bounded = give_up is not None and give_up < limit
        stop = give_up if bounded else limit
        while held:
            remaining = stop - loop.time()
            if remaining <= 0:
                if not bounded:
                    self._warn_long_answer_wait()
                return
            await asyncio.wait(held, timeout=remaining)
            held = self._claims_held(own, loop)

    def _claims_held(self, own: tuple, loop: asyncio.AbstractEventLoop) -> list:
        """The claims a render belonging to the tasks in ``own`` still waits for."""
        held = []
        past_own = False
        for landing, task in self._answers_in_flight.items():
            holder = task()
            if holder in own:
                # Claims are kept in the order they were recorded.
                past_own = past_own or landing in self._resend_claims
                continue
            if (
                landing.done()
                or holder is None
                or landing.get_loop() is not loop
                or (past_own and landing in self._resend_claims)
            ):
                continue
            held.append(landing)
        return held

    def _warn_long_answer_wait(self) -> None:
        logger.warning(
            f"A render of {type(self).__name__} waited {_ANSWER_WAIT_SECONDS:g}s for an "
            f"answer to an interaction, or a render sent again, to land, and went on "
            f"without it, so it may land out of order. A slow Discord edit is one cause; "
            f"a refresh() override that awaits another task rendering this view is another."
        )

    def _arrived_after(self, mark: float) -> bool:
        """Whether the click being handled reached this view after ``mark``.

        ``mark`` is a value of ``_clicks_received`` taken when something
        settled. A click numbered at or below it was sent from the screen as
        it stood before then, and a call not made from a click counts as
        after.
        """
        order = _CLICK_ORDER.get()
        return order is None or order > mark

    def _mark_after_refusal(self, mark: int) -> int:
        """The mark a refused click leaves, from ``mark`` as it stood.

        A refusal is not a result a later click repeats: a click fixing the
        input can be queued between two tries. So it covers one click, the
        next to reach this view, and only if that arrived before the refusal
        settled: the second click of a double-click, sent before the error was
        on screen. A call not made from a click leaves ``mark`` as it is.
        """
        order = _CLICK_ORDER.get()
        if order is None:
            return mark
        return max(mark, min(order + 1, self._clicks_received))

    def _click_owner(self, item: Item) -> str:
        """What a click's log lines name: this view's class and the control clicked."""
        return f"{type(self).__name__} ({_control_name(item)})"

    @staticmethod
    async def _hand_over_click(
        timer: Optional[asyncio.Task], woke: Optional[List[bool]], waited: bool = False
    ) -> None:
        """Stand a click's backstop down before a callback that answers the click itself.

        ``woke`` is passed only for such a click, the user's own control under
        ``auto_defer = False``, and the backstop marks it once its sleep
        ends. One still asleep is cancelled, unless the click ``waited`` for a
        navigation or an earlier click: part of Discord's three seconds went on
        the wait, so its backstop still fires ``auto_defer_delay`` after the
        click unless the callback has answered by then. One awake is let
        finish, waited or not: its defer may be on the wire, and a cancel
        there leaves ``is_done()`` False on an interaction Discord may already
        have acknowledged, so the callback's own reply would fail. ``woke`` tells the two apart,
        not the loop's clock: asyncio wakes a sleep up to one clock
        resolution before it is due (15.6 ms on Windows before Python
        3.13), so a backstop whose due time is still ahead may already
        have woken and started its defer.
        """
        if woke is None or timer is None or timer.done():
            return
        if not woke[0]:
            if not waited:
                timer.cancel()
            return
        await asyncio.wait({timer}, timeout=ACK_DEADLINE_SECONDS)
        if not timer.done():
            timer.cancel()

    async def _auto_defer_timer(
        self,
        interaction: Interaction,
        owner: Optional[str] = None,
        woke: Optional[List[bool]] = None,
    ):
        """Background timer that defers the interaction if the callback hasn't responded.

        Warns on expiry: this timer normally acks in time, so a miss means
        the loop was congested through the whole 3s window (hot-path I/O
        elsewhere, a slow ack POST), which is worth surfacing at its source
        rather than only through the downstream post-callback echo.
        ``owner`` names the control for a click; without one the line names
        the view's class. ``woke`` goes to ``ack_backstop``.
        """
        await ack_backstop(
            interaction,
            self.auto_defer_delay,
            owner=owner or type(self).__name__,
            log=logger,
            warn_on_expiry=True,
            woke=woke,
        )

    def release_turn(self) -> "_TurnReleased":
        """Give up this click's turn around a long wait, and take it back after.

        Clicks on a view run one at a time. A callback that waits on something
        Discord may never send (``bot.wait_for()`` for a message, another
        view's ``wait()``) keeps every later click on the view waiting with
        it. Inside this block they run, and the code after the block runs once
        the turn is free again::

            try:
                async with self.release_turn():
                    reply = await interaction.client.wait_for(
                        "message", check=mine, timeout=120
                    )
            except asyncio.TimeoutError:
                await self.respond(interaction, "No reply came in time.", ephemeral=True)
                return
            self.answer = reply.content
            await self.refresh()

        Other clicks render the view while the turn is given up, so leave it
        whole before the block and change it after. Sending another view
        inside it (a private screen of its own) is a wait like these, and
        leaves this view as it is. The send answers a button's click; a
        select's pick is answered first with this view's render, and the send
        goes as a followup. The view can close or move
        to another screen meanwhile: the block still ends normally, and
        ``is_finished()`` and ``current_view`` say what happened. A timeout
        belongs inside the block or on the awaited call. An exception or a
        cancel inside the block leaves it holding the turn again.

        A modal's callback holds a turn as a click's does, so it gives it up
        the same way. Does nothing where the caller holds no turn: outside
        both, inside another ``release_turn()`` block, and with
        ``serialize_interactions`` off. Called in a task the click started, it
        keeps the turn and logs a warning, since the click's own code may
        still be running.
        """
        return _TurnReleased(self, "release_turn()")

    async def respond(
        self,
        interaction: Interaction,
        content: Optional[str] = None,
        *,
        ephemeral: Optional[bool] = None,
        refused: bool = False,
        **kwargs,
    ) -> Optional[discord.Message]:
        """Send an interaction response, falling back to followup if already deferred.

        When ``serialize_interactions`` is enabled, queued interactions may
        be auto-deferred before their callback runs. Direct calls to
        ``interaction.response.send_message()`` raise ``InteractionResponded``
        in that case. This method checks ``interaction.response.is_done()``
        and routes to ``interaction.followup.send()`` transparently.

        Safe to call in any callback regardless of auto-defer state::

            # Always works, no manual is_done() check needed
            await self.respond(interaction, "Not your turn!", ephemeral=True)

        A select pick on this view's message that no render has drawn yet
        is answered with the view's current render first, and the words go
        out as a followup, so a refused pick does not stay in the dropdown.

        Returns the message the reply posted, or None when Discord returned
        none. Keep it to edit or delete the reply later:
        ``interaction.original_response()`` reads whatever answered the
        interaction first, which for a pick is this view's own message.

        Parameters
        ----------
        interaction:
            The interaction to respond to.
        content:
            Text content of the response.
        ephemeral:
            Whether the response is ephemeral (only visible to the user).
            Left out, the view's ``ephemeral_replies`` decides, which is
            ``False`` unless the class sets it.
        refused:
            ``True`` says the reply turns a select pick down. The dropdown
            then goes back even when the callback outlasted the click's
            acknowledgement, and the log does not name the pick as one whose
            redraw was forgotten. Call it on the view that holds the select, or
            on a modal the pick opened.
        **kwargs:
            Additional keyword arguments forwarded to ``send_message``
            or ``followup.send`` (e.g. ``embed=``, ``view=``).
        """
        # A stateful view handed over as a raw view= kwarg skips _send_pipeline,
        # so it renders but is never registered: invisible to the inspector,
        # instance limits, and state cleanup, and its timeout fires a
        # VIEW_DESTROYED for a view that was never created.
        passed_view = kwargs.get("view")
        if passed_view is not None and hasattr(passed_view, "_send_pipeline"):
            name = type(passed_view).__name__
            logger.warning(
                f"{name} was passed to respond() as view=. Stateful views must be "
                f"sent through their own send() to be registered. "
                f"Fix: await {name}(..., interaction=interaction).send(ephemeral=True)"
            )

        _require_bool(f"{type(self).__name__}.respond()", "refused", refused)
        owing = contextlib.nullcontext()
        if refused:
            self._note_refused(interaction)
            if self._refusal_waits(interaction):
                # Answered with the words, the click could not edit the panel afterwards.
                await self.safe_defer(interaction)
            owing = self._owing_refusal(interaction)
        if ephemeral is None:
            ephemeral = self.ephemeral_replies
        with owing:
            return await respond_safe(interaction, content, ephemeral=ephemeral, **kwargs)

    async def open_modal(
        self,
        interaction: Interaction,
        modal: discord.ui.Modal,
        *,
        fallback_message: Optional[str] = None,
    ) -> bool:
        """Open a modal, with a fallback if the response slot is consumed.

        ``send_modal()`` must be the first response to an interaction -- it
        cannot follow a ``defer()``. Under ``serialize_interactions``, queued
        interactions may be auto-deferred before the callback runs. This
        method checks ``interaction.response.is_done()`` and sends an
        ephemeral fallback instead of raising ``InteractionResponded``.

        Returns ``True`` if the modal was sent, ``False`` if the fallback
        fired. Callers that need to branch on this can check the return
        value; most can ignore it.

        The submission passes the view's access check again (the screen now
        on the panel), with the refusal a click gets, so a modal left open
        does not outlive the panel's ``allowed_users``, ``owner_only``,
        ``required_permissions``, or ``interaction_check``. It takes its turn
        with the view's clicks, and an error in its code is answered with the
        view's ``error_message``. All of it holds for a plain
        ``discord.ui.Modal`` as for a :class:`~cascadeui.Modal`.

        Discord sends nothing when a modal closes unsubmitted, and shows
        one modal at a time on a device, so a modal opened here for someone
        who has one open from an earlier call replaces that one: it leaves
        discord.py's store, where it would otherwise stay until it timed
        out, once nobody else has it open. It is not stopped, so it can be
        opened again. An earlier modal still open on a second device can
        no longer be submitted.

        Parameters
        ----------
        interaction:
            The interaction to respond to.
        modal:
            The modal to open.
        fallback_message:
            Ephemeral text sent when the response slot is already consumed.
            Defaults to ``"Could not open the form. Please try again."``.

        Raises
        ------
        ValueError:
            The modal has no components. Discord rejects a zero-component
            modal with HTTP 400; this converts it into a directed build-time
            error. Checked here, not in ``Modal.__init__``, because a
            ``Modal(inputs=[])`` followed by ``add_item()`` is a valid build
            path and the tree is only complete at open time.
        RuntimeError:
            The modal already took a submission or timed out. discord.py
            never takes a finished modal back, so the modal would open and
            its submission would be dropped; build a new one for each open.
        """
        # Read on submission, to check it as a click and to tell the user when
        # this view closed while they were typing.
        steps = _steps_of(modal)
        steps._opened_by = self
        # And the click opening it, which may be waiting for that submission.
        steps._opened_in = _TURN_LINEAGE.get()
        return await open_modal_safe(interaction, modal, fallback_message=fallback_message)

    async def _answer_if_closed(
        self, interaction: Interaction, item: Optional[Item], *, handled: bool = False
    ) -> bool:
        """Tell the user a modal submission reached this view after it closed.

        A modal outlives the view that opened it: the view can time out or
        close while the user is still typing, and the submission then
        updates nothing on screen. Returns ``True`` when the view has
        closed, so a caller whose only work is on this view can stop.

        Runs ``on_session_ended()`` unless the interaction already carries a
        reply, or the view handed its panel on and the view that took its
        place is still open, since the session goes on there. Whatever it
        leaves unsaid, it still acknowledges the submission, because Discord
        shows an error on a modal it never hears back about. ``item`` is an
        input of the modal, for an ``on_error()`` the hook's failure reaches.
        ``handled`` says the bot's own code has taken the answer, which the
        default notice then tells the user.
        """
        if not self._closed():
            return False
        response = interaction.response
        if response.is_done() and response.type not in _DEFERRED_RESPONSES:
            return True
        successor = self._last_successor()
        if successor is self or successor._closed():
            token = _ANSWER_HANDLED.set(handled)
            try:
                await self._answer_with_hook(self.on_session_ended, interaction, item=item)
            finally:
                if _destroyed():
                    raise
                _reset_var(_ANSWER_HANDLED, token)
        await self.safe_defer(interaction)
        return True

    async def _render_as_answer(self, interaction: Interaction, render, item: Item) -> None:
        """Await ``render()`` as the answer to a library modal's submission.

        A plain ``discord.ui.Modal`` reaches ``on_submit`` with no ack timer
        and no acting interaction bound, so a re-render there could only
        answer the submission and then edit the message separately, through
        an endpoint that is not ordered with later clicks. Binding the
        submission lets ``refresh()`` answer it with the edit in one
        request, as it does a click. The backstop acks a render too slow for
        that. A render skipped as unchanged is sent as the answer once the
        render returns, on a view that serializes its clicks and that no
        click holds at that moment; the trailing ack answers one that shipped
        nothing, and an edit abandoned to keep the ack in time is sent again
        once it is in. A render that raises goes to ``on_error()``, with
        ``item`` the input submitted, as a click's does.
        """
        backstop = asyncio.create_task(self._auto_defer_timer(interaction))
        token = _CURRENT_INTERACTION.set(interaction)
        stalled: dict = {}
        self._note_click_arrived(interaction)
        try:
            async with self._dialog_turn(interaction, control=item.view):
                # A click ahead of it in line may have closed the view.
                if await self._answer_if_closed(interaction, item):
                    return
                with (
                    _collect_stalled_renders() as stalled,
                    _collect_skipped_answers() as skipped,
                ):
                    await render()
                    await answer_with_skipped_render(skipped, interaction, take_lock=True)
        except Exception as error:
            await self._report_error(interaction, error, item)
        finally:
            if _destroyed():
                raise
            _CURRENT_INTERACTION.reset(token)
            if not backstop.done():
                backstop.cancel()
            try:
                await trailing_ack(interaction, owner=type(self).__name__, log=logger)
                await ship_stalled_renders(stalled)
            finally:
                if _destroyed():
                    raise
                # Answered as an update, its token reaches the message, as a click's does.
                self._last_successor()._adopt_handle(interaction)
                self._note_click_settled(interaction)

    async def _defer_for_library(self, interaction: Interaction) -> None:
        """``safe_defer()`` for an ack the library makes itself, recording a command's loading message.

        A command's public defer shows a loading message that a private reply
        would otherwise replace, publicly; a developer's own ``safe_defer()``
        is left as they made it.
        """
        answered = interaction.response.is_done()
        await self.safe_defer(interaction)
        if (
            not answered
            and interaction.response.is_done()
            and interaction.type is discord.InteractionType.application_command
        ):
            _note_loading_shown(interaction)

    async def safe_defer(self, interaction: Interaction) -> None:
        """Defer the interaction if it hasn't been acknowledged yet.

        Call it at the top of a callback whose work routinely runs past a
        second and a half, so the click is answered at once. A callback
        that rebuilds and calls ``refresh()`` quickly should not: the
        defer takes the response slot, and the edit then goes through the
        channel instead of answering the click in one request.

        Mirrors how ``respond()`` absorbs the ``is_done()`` check for
        send operations. Prevents double-defer when auto-defer or
        ``serialize_interactions`` has already acknowledged the
        interaction before the callback runs.

        The ack is bounded by ``auto_defer_delay``: this call runs inside
        the interaction lock, and a Discord ack endpoint that stalls past
        the ack window would pin the lock on a hung socket. A defer that
        cannot land in time is useless anyway (the auto-defer timer,
        running outside the lock, is the backstop), so the stall is
        cancelled and swallowed rather than propagated.

        A failed ack is never propagated. ``NotFound`` (10062) means the
        interaction token is already gone (expired, or a duplicate ack
        landed server-side), so there is nothing left to acknowledge.
        The navigation-edit paths route their deferred ack through here;
        ``NotFound`` and any other HTTP ack failure are logged at debug and
        absorbed so a missed ack never reaches the callback's error path.
        """
        if not interaction.response.is_done():
            try:
                await _bounded_wait(
                    interaction.response.defer(), timeout=max(0.5, self.auto_defer_delay)
                )
            except asyncio.TimeoutError:
                logger.debug(
                    f"Ack defer stalled past {self.auto_defer_delay}s in "
                    f"{type(self).__name__}; auto-defer timer backstops the ack."
                )
            except discord.NotFound:
                logger.debug(
                    f"Ack defer hit a dead interaction (10062) in "
                    f"{type(self).__name__}; nothing left to acknowledge."
                )
            except discord.InteractionResponded:
                # Not an HTTPException, so the handler below cannot see it. The
                # auto-defer timer can ack inside this call (more often before
                # Python 3.12, where the bound runs it as a Task); the slot is
                # acked either way, which is all this method wanted.
                logger.debug(f"Ack defer raced an existing ack in {type(self).__name__}.")
            except DISCORD_CALL_ERRORS as e:
                logger.debug(
                    f"Ack defer failed in {type(self).__name__}: {describe_discord_error(e)}"
                )

    # // ==================( Error Handling )================== // #

    async def on_error(self, interaction: Interaction, error: Exception, item: Item) -> None:
        """Called when a component callback, or a check before it, raises an exception.

        Also called for a modal this view opened that has no ``on_error()`` of
        its own, when a validator, a check, or its callback raises. ``item`` is
        then the modal's first input, and a modal's own ``error_message``
        still sets the words of the default reply. An override that shows the
        person nothing for a modal gets that reply sent after it, since the
        modal has closed as if its answer were kept; ``error_message = None``
        sends none.

        Runs before the library acknowledges the click, as discord.py calls
        it, so an override may answer through ``interaction.response`` until
        the click's timer answers, ``auto_defer_delay`` after the click
        arrived. ``respond()`` works either way. With ``auto_defer`` on,
        whatever the override leaves unanswered is acknowledged after it
        returns; with it off, a click on a control with its own callback is
        the override's to answer, as in discord.py. An override that answers
        through ``interaction.response`` after the click was acknowledged
        gets the default error reply sent in its place, with a warning.

        Runs in the click's turn: with ``serialize_interactions`` on, the
        view's next click waits until it returns, so slow work (a DM to the
        owner, a database write) belongs in a task.

        Sends an ephemeral error embed using ``error_message`` as the
        description, or nothing when it is ``None``.  Override for fully custom UX (different embed
        layout, DM the bot owner, conditional logging, etc.).
        """
        # A reply through interaction.response after the library's acknowledgement
        # works in development and fails under load, so the log names the fix.
        fix = ""
        modal = _failed_modal(interaction)
        # A modal's error was explained as it was handed over, with the modal's own delay.
        if modal is None and _answered_too_late(error, interaction):
            fix = (
                f" The library had already acknowledged the click, as it does once a click "
                f"has had no answer for auto_defer_delay ({self.auto_defer_delay}s) or at once "
                f"under ack_first. Fix: reply through respond(), which sends a followup once "
                f"the click is acknowledged."
            )
        where = repr(item) if modal is None else f"the modal {modal.title!r}"
        logger.error(
            f"Error in {where} of view {self.__class__.__name__}: {error}{fix}",
            exc_info=(type(error), error, error.__traceback__),
        )
        await self._send_error_reply(interaction)

    async def _send_error_reply(self, interaction: Interaction) -> None:
        await _send_error_reply(
            interaction,
            self.error_message,
            owner=type(self).__name__,
            send=self.respond,
            log=logger,
        )

    async def _answer_with_hook(
        self, hook: Callable, interaction: Interaction, *args, item: Optional[Item]
    ) -> None:
        """Run a hook whose job is to tell the person something, or tell them it failed.

        A raise went to the log alone, and the click or modal ended with no
        word. ``item`` is the control used, for :meth:`on_error`. An
        ``on_error()`` that raises too is logged and answered with the default
        reply, since what called this has only an acknowledgement to send.
        """
        try:
            await await_maybe(hook(interaction, *args))
        except Exception as error:
            try:
                await self._report_error(interaction, error, item)
            except Exception:
                logger.exception(f"on_error() of {type(self).__name__} raised")
                await self._send_error_reply(interaction)

    async def _report_error(self, interaction: Interaction, error: Exception, item: Item) -> None:
        """Call ``on_error()``, and answer for it when its own answer came too late.

        An answer through ``interaction.response`` after the click was
        acknowledged (by its timer, ``ack_first``, or a defer earlier in the
        click) raises ``InteractionResponded``, or Discord's 40060 while that
        acknowledgement is still on the wire, and the person would see
        nothing. The default error reply goes out in its place, with a
        warning naming ``respond()``. Any other failure propagates, as in
        discord.py, including a second answer the override made itself.
        """
        _note_click_error(error)
        replied: set = set()
        try:
            with _collect_replies(replied):
                await await_maybe(self.on_error(interaction, error, item))
        except (discord.InteractionResponded, *DISCORD_CALL_ERRORS) as failure:
            if not _answered_too_late(failure, interaction, replied):
                raise
            modal = _failed_modal(interaction)
            what = "click" if modal is None else "submission"
            delay = (self if modal is None else modal).auto_defer_delay
            early = "by ack_first, " if modal is None else ""
            logger.warning(
                f"on_error() of {self.__class__.__name__} answered through "
                f"interaction.response after the {what} was acknowledged "
                f"({describe_discord_error(failure)}), so the default error reply was "
                f"sent in its place. Reply through respond(), which sends a followup "
                f"once the {what} is acknowledged: by its timer {delay}s "
                f"after it arrives, {early}or by a defer earlier in the {what}. "
                f"The {what}'s error:",
                exc_info=(type(error), error, error.__traceback__),
            )
            await self._send_error_reply(interaction)
