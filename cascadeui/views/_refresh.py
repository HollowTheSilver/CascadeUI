# // ========================================( Modules )======================================== // #


import asyncio
import contextlib
import contextvars
import functools
import inspect
import logging
import time
import weakref
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Optional

import aiohttp
import discord

from ..state.store import _CURRENT_INTERACTION
from ..utils.guards import _called_too_soon
from ..utils.hooks import is_async_callable
from ..utils.identity import _same_items
from ..utils.responses import (
    _CONNECTION_ERRORS,
    DISCORD_CALL_ERRORS,
    _note_reply,
    _note_skipped_answer,
    _note_stalled_render,
    _refused_as_malformed,
    _rewind_files,
    describe_discord_error,
)
from ..utils.tasks import _bounded_wait, _destroyed, _reset_var
from ._common import (
    _ACTING_INTERACTION_TYPES,
    _CONTENT_EDIT_FIELDS,
    _LATE_RENDER,
    _MESSAGE_DELETE,
    RenderOutcome,
    _newer_render,
)
from ._handoff import _ARMING_RETRY_SECONDS
from ._interaction import _UNCHANGED_TREE, _answers_for, _TreeChanged
from ._moves import _DRAWN_AGAIN
from ._screen import _ScreenStatus
from ._tree import _with_own_files

logger = logging.getLogger(__name__)

# What the skip test passes the mention rules when it read no digest.
_UNREAD = object()


def _stamped(stamp: list) -> Optional[int]:
    """The generation an edit stamped as it serialized its tree, or None if it never got that far."""
    return stamp[0] if stamp else None


# After a stalled one-request edit logs at INFO, the view's stalls log at DEBUG
# for this many seconds, so a long-lived panel still reports a later slowdown.
_STALL_INFO_SECONDS = 3600.0

# Backoff for a 429 with no ``Retry-After``. discord.py retries ordinary rate
# limits itself; the 429 it raises without one is its Cloudflare case (no
# ``Via`` header, or a body that is not JSON): the whole bot blocked at the
# edge, typically for hours, acks included. So this sets how often a banned
# bot knocks, not UI pacing, and each 429 counts toward the budget that set the
# ban: minutes, not seconds.
_CLOUDFLARE_BAN_BACKOFF = 60.0

# The least time a request that carries a click's acknowledgement is given.
_ACK_REQUEST_MIN_SECONDS = 0.5

# How long content a window held waits to be tried again after the edit
# carrying it failed (a transport drop, a stall, a 5xx), so an outage is not
# met with an edit on every turn of the loop. Each failure in a row doubles
# the wait, up to the ceiling.
_HELD_RETRY_SECONDS = 5.0
_HELD_RETRY_MAX_SECONDS = 300.0


# // ========================================( Mixin )======================================== // #


class _Restore:
    """What a ``restore_on_dropped_render()`` block hands its body.

    Also the block's record of its own renders of ``_view``: whether the
    latest was dropped, and whether one was sent or landed since the last
    drop. The view's own ``refresh_degraded`` describes the latest render of
    any task. ``_values`` holds what each named attribute goes back to, and
    ``_drawn`` what the newest tree sent was drawn from. A page turn keeps
    one too (:meth:`_RefreshMixin._drawing`).
    """

    __slots__ = ("restored", "_view", "_values", "_drawn", "_open", "_dropped", "_landed", "_sent")

    def __init__(self, view: Any, values: Dict[str, Any]):
        self.restored = False
        self._view, self._values = view, values
        self._drawn: Dict[str, Any] = {}
        self._open = True
        self._dropped = self._landed = self._sent = False


# The restore_on_dropped_render() blocks open in this task. A task started
# inside a block copies them, so a render handed to gather() counts as the block's.
_RESTORING: contextvars.ContextVar = contextvars.ContextVar("cascadeui_restoring", default=())


class _RefreshMixin:
    """``refresh()`` and the edits it makes for stateful views.

    Holds the edit paths (one-request answer, then the message's own), the bounds
    on each, the cooldown and 429 backoff, and what a dropped or stalled
    edit leaves owed.
    """

    # // ==================( Refresh )================== // #

    async def refresh(self, **kwargs) -> "RenderOutcome":
        """Edit the view's message to reflect the current component state.

        Passes ``view=self`` along with any extra *kwargs* (``embed``,
        ``content``, etc.) to ``message.edit()``. A message deleted out
        from under the view (``discord.NotFound``) returns ``NO_MESSAGE``
        and closes the view: :meth:`on_message_gone` runs, then
        :meth:`on_message_delete`.

        Returns a :class:`RenderOutcome` naming what happened to the edit:
        ``RENDERED`` (shipped), ``SKIPPED`` (render-hash match, nothing
        owed), ``DEFERRED`` (a throttle or rate-limit window holds it and a
        scheduled task re-renders at the boundary), ``DROPPED`` (attempted
        and not known to have landed, nothing scheduled), ``NO_MESSAGE`` (no
        editable message remains), or ``CLOSED`` (the view's close deleted the
        message or left it without one). Callers that only repaint can ignore
        it; callers that must know the edit landed read it instead of
        inferring from a normal return.

        Also swallows a transport failure: a request that never reached
        Discord, which raises from aiohttp and carries no HTTP status. The
        edit is dropped, the render baseline is cleared so the next state
        change re-ships, and :attr:`refresh_degraded` reports it. Raising
        instead would put ``on_error``'s failure card in front of the user
        over a repaint that merely needs repeating. Read
        :attr:`refresh_degraded` when the caller changed something before
        the render that should not stand if the render never landed.

        This does **not** rebuild components: :meth:`redraw` runs
        ``build_ui()`` and then this.

        On a stopped view (exited, timed out, or ``stop()``) the edit still
        ships, showing the controls as the close left them: disabled, with
        link buttons still clickable, or removed where a V1 ``exit()``
        stripped them. Inside a cooldown or rate-limit window it ships when
        the window ends; one Discord itself refuses with a 429 is dropped
        with a warning. When the close deleted the message it sends nothing.

        When the caller has rebuilt the tree of an ephemeral view armed for
        its refresh handoff, the call puts the Continue button back in place
        of that tree and drops every keyword it passed, so the message stays
        as the arming left it. A stopped view is left out: its final render
        ships as described above.

        Renders that answer a click are ordered with the view's other edits.
        A call made while a click's one-request edit, or the library's
        answer to an interaction on this view (its current render, sent for
        a skipped render, a click on a disabled control, or a select pick),
        is on the wire waits for that request to come back, so the older
        render does not land after this one; past 30 seconds it goes on and
        logs a warning. A call that answers a click in one request first
        waits for the view's edits already on the wire, for at most part of
        the time the click has to be answered; past that it goes at once.

        Calls landing inside an active cooldown window (from
        ``refresh_cooldown_ms`` or a prior 429) are deferred via a single
        scheduled task that re-enters :meth:`on_state_changed` once the
        window expires, so the deferred edit reflects the latest store
        state rather than kwargs captured at the deferred call's site.

        Args:
            **kwargs: Additional keyword arguments forwarded to
                ``message.edit()`` (e.g. ``embed=``, ``content=``).
        """
        late = self._late_render()
        resending = late is not None and late[2]
        self._warn_if_handed_over("refresh()")
        # Ahead of the no-message return, so a bad kwarg raises the same way
        # whether or not the view has been sent yet. Leaving it below would
        # reintroduce, in miniature, the send-state-dependent behavior this
        # guard exists to remove.
        self._reject_non_portable_edit_kwargs(kwargs)
        if _DRAWN_AGAIN.get() is not None:
            self._stabilize_custom_ids()
            self._apply_theme_defaults()
            self._sync_back_buttons()
            if self._shown_already(any(key in _CONTENT_EDIT_FIELDS for key in kwargs)):
                return RenderOutcome.SKIPPED
        library_answer = _answers_for(self)
        # Ordered as the docstring states. A render of the view's own that
        # answers a click in one request spends its ack bound on these waits
        # (under auto_defer off nothing else acknowledges a user's own button);
        # the library's answer always has a click or modal timer behind it and
        # waits the answers out, since one may be answering the same click.
        answer_by = self._answer_deadline()
        await self._wait_out_answer(
            None if answer_by is None or library_answer else answer_by - _ACK_REQUEST_MIN_SECONDS
        )
        answer_by = await self._wait_to_answer(answer_by)
        if not library_answer:
            self._forget_drop()
        self._render_seq += 1
        # Edits are ordered by when they were asked for, so a render made
        # later keeps the number of the one it stands for.
        seq = self._render_seq if late is None else late[1]
        began = _LATE_RENDER.get()
        if began is not None and began[0] is self:
            # A render's own edit is not one it would cover (_declined_late).
            began[1] = max(began[1], seq)
        if late is not None:
            # A part of the message a newer render set stays as it left it.
            for key in [k for k in kwargs if k in _CONTENT_EDIT_FIELDS]:
                if self._superseded_at[_CONTENT_EDIT_FIELDS[key]] > seq:
                    del kwargs[key]
            # A close shipped a redraw that rebuilt the tree after this render
            # was asked for (a failed navigation's nav_rebuild).
            if self._redrawn_at > seq and not any(k in _CONTENT_EDIT_FIELDS for k in kwargs):
                return RenderOutcome.SKIPPED
        # A file an earlier call sent was left at its end.
        _rewind_files(kwargs)
        # The call as made, for a hold: an edit that falls through has
        # resolved its mention rules into ``kwargs`` by then.
        asked = dict(kwargs)

        if self._edit_held(asked, seq, resending):
            return RenderOutcome.DEFERRED

        # The view's own close deleted the message.
        if self._message_closed >= _MESSAGE_DELETE:
            return self._closed_outcome()

        # During a send, another task's render replays against the new
        # message and the send's own renders ship with it. A message a
        # re-send is leaving never shows what on_load() rebuilt for the send.
        sending = self._sending_task
        if sending is not None or not self._message:
            if sending is not None and sending is not asyncio.current_task():
                self._render_after_turn = True
                self._hold_for_replay(kwargs, seq, resending)
                return RenderOutcome.DEFERRED
            return self._without_message()

        # A render made late (a stalled answer sent again, content held for a
        # replay, a failed navigation's redraw) builds nothing, so while
        # another task builds the tree it would ship it part built.
        if late is not None and self._another_task_renders(own=late[3]):
            self._leave_to_build_elsewhere(kwargs, seq, resending)
            return RenderOutcome.DEFERRED

        if self.is_finished():
            # A render after the close (a modal submitted late, a caller's own
            # update loop) shows the controls as the close left them: removed
            # where a V1 exit stripped them, otherwise disabled.
            if self._controls_removed:
                self.clear_items()
            else:
                self._disable_items(self)
            if self._torn_down():
                self._closed_render_kwargs = _with_own_files(kwargs)

        # Ships the armed tree, not the caller's, so the button survives; the
        # render goes on in case the arming's own edit never landed.
        if (
            self._continue_armed
            and not self.is_finished()
            and not _same_items(self.children, self._armed_children)
        ):
            self._put_children(self._armed_children)
            kwargs.clear()
            asked.clear()

        # Whether this edit answers a click (or a modal opened from one) on
        # this view's own message. Resolved before the gate, which it
        # decides. Broader than the one-request test below: an acked slot
        # still has a user waiting and only changes the endpoint.
        interaction = _CURRENT_INTERACTION.get()
        acting = self._acts_on_message(interaction)

        # An edit answering a click waives the cooldown but never a 429 window.
        answering = acting or resending or (late is not None and late[5])
        now = time.monotonic()
        wait = self._throttle_until(acting=answering) - now
        if wait > 0:
            self._queue_deferred_refresh(wait)
            self._hold_for_window(asked, seq, resending)
            return RenderOutcome.DEFERRED
        # The window's end ships what it held with this edit, if this is its render.
        # Its files may have gone out on an edit refused with a 429, read to the end.
        merged = self._merge_window_held(kwargs)
        if merged is not None:
            _rewind_files(kwargs)

        store = self.state_store
        perf_on = getattr(store, "_perf_enabled", False)
        t0 = time.perf_counter() if perf_on else 0.0
        skipped = False
        shown = _UNREAD
        rendering = None
        # Set where the edit carrying what the window held failed in a way a
        # later attempt can fix, so the content is held for that attempt.
        retry_merged = False
        # The message this render is for. One the view leaves while the edit
        # is in flight does not get the render's fallback edit.
        bound = self._message

        try:
            # Rebuilds outside build_ui (page turns, tab switches, step
            # changes) create items with random ids; a click sent from the
            # previous render would then match no item. Idempotent.
            self._stabilize_custom_ids()

            # Theme-managed accents resolve against the live view theme
            # before the digest, so a runtime theme change alters the
            # digest and ships as a re-render instead of being skipped.
            self._apply_theme_defaults()
            self._sync_back_buttons()

            # Skipped when the tree matches the last render. Not with kwargs:
            # embed or content live outside the tree the digest covers. Not
            # while a select pick waits for a redraw either (see _pick_owed):
            # a callback that refused it and redrew the same tree would
            # leave it on screen. Another person's button is not made to answer
            # for that pick, since its callback may open a modal. A skip that could have answered the click
            # leaves the reply to the callback (a modal after a dispatch
            # needs it); the click and modal handlers that collect skips
            # answer with this render if nothing else did and the view
            # serializes its clicks. _redraw_for_click sends that answer.
            # The answer would land before a freeze the channel holds back, and the
            # older screen would stay.
            slot_open = (
                acting and not interaction.response.is_done() and not self._close_edit_in_flight()
            )
            if (
                not kwargs
                and not (slot_open and library_answer)
                and (
                    self._pick_owed is None
                    or (slot_open and self._refusing_click(interaction) is None)
                )
                and self._screen.confirmed is not None
                and not self._rules_owed(seq, resending)
            ):
                current_digest, shown = self._tree_digests()
                # A file get_files() changed is a change the digest cannot see.
                # Nor is an edit of another tree on its way, which lands on the shown one.
                if (
                    self._screen.shows(current_digest)
                    and not self._files_owed()
                    and (not self._edits_pending or self._sent_digest == current_digest)
                ):
                    if slot_open:
                        _note_skipped_answer(self, seq)
                    skipped = True
                    return RenderOutcome.SKIPPED

            # A tree Discord would refuse raises here, naming the node,
            # instead of coming back as an HTTP 400.
            self._check_placement()

            # Explicit on every path: ``Message.edit`` forwards the client's
            # default only with ``content``, which a V2 view never passes.
            # After the digest skip, which requires empty kwargs.
            rules = kwargs.pop("allowed_mentions", None)
            if self._is_layout():
                rules = self._layout_mention_rules(kwargs, rules, seq, resending, shown)
            mentions = self._resolve_allowed_mentions(rules)
            if mentions is not None:
                kwargs["allowed_mentions"] = mentions
            # ``kwargs`` stays the call's own keywords. Each attempt edits with
            # a copy that get_files()'s files join as the edit is made, so they
            # match the tree that attempt serializes, and a stalled edit is sent
            # again with the call's own keywords.

            # In flight from here to the last request, so a close waiting on it
            # also waits for an attempt that falls through. Taken before the
            # first request: before Python 3.12 the bound starts it a tick late.
            rendering = asyncio.get_running_loop().create_future()
            self._edits_pending.add(rendering)
            task = asyncio.current_task()
            if (library_answer or slot_open) and task is not None:
                # Renders made beside the answer wait for these requests.
                self._answers_in_flight[rendering] = weakref.ref(task)
            # One request both answers the click and edits the message
            # (docs/guide/performance.md). It is scoped to this click's own
            # token, so an ephemeral view qualifies too. The bound sits below
            # auto_defer_delay because the ack rides it, less any wait for
            # edits on the wire, and discord.py marks the response done only
            # after the await, so a cancelled attempt leaves the interaction
            # unanswered for the timer to ack. Nothing is awaited between the
            # skip's read of slot_open and here.
            if slot_open:
                fast_path_timeout = self._answer_time_left(answer_by)
                sent = dict(kwargs)
                stamp: list = []
                try:
                    shipped_digest = await _bounded_wait(
                        self._edit_and_digest(
                            lambda **kw: interaction.response.edit_message(view=self, **kw),
                            sent,
                            bound.id,
                            stamp,
                        ),
                        timeout=fast_path_timeout,
                    )
                    self._note_edit(
                        _ScreenStatus.LANDED,
                        seq,
                        digest=shipped_digest,
                        generation=_stamped(stamp),
                        message_id=bound.id,
                        keeps_content=not _CONTENT_EDIT_FIELDS.keys() & sent.keys(),
                    )
                    self._redrew_after_pick(seq)
                    if perf_on:
                        store._record_edit()
                    self._stamp_cooldown(acting=answering)
                    self._mark_render(sent, seq)
                    self._release_left_message(interaction.message.id)
                    self._redrive_dynamic_items()
                    return RenderOutcome.RENDERED
                except asyncio.TimeoutError as e:
                    if isinstance(e, aiohttp.ClientError):
                        self._note_transport_failure(
                            e, seq, where="Refresh", message_id=bound.id, generation=_stamped(stamp)
                        )
                        return RenderOutcome.DROPPED
                    now = time.monotonic()
                    first = (
                        self._stall_reported_at is None
                        or now - self._stall_reported_at >= _STALL_INFO_SECONDS
                    )
                    if first:
                        self._stall_reported_at = now
                    logger.log(
                        logging.INFO if first else logging.DEBUG,
                        f"Acting-view fast path exceeded {fast_path_timeout:.2f}s "
                        f"in {type(self).__name__}; the interaction is acknowledged and "
                        f"the render sent again"
                        + (" (stalls on this view in the next hour log at DEBUG)" if first else ""),
                    )
                    # No second attempt: on top of the cancelled one it spends
                    # the timer's ack budget (an ephemeral's webhook edit can
                    # take up to edit_timeout), and under Discord-side latency
                    # the click can fail.
                    # Whether Discord applied the cancelled edit is unknown,
                    # so the baseline is cleared, and the code that answered
                    # the interaction sends the render again once acked.
                    self._note_edit(
                        _ScreenStatus.UNCONFIRMED,
                        seq,
                        generation=_stamped(stamp),
                        message_id=bound.id,
                    )
                    self._mark_render(sent, seq)
                    _note_stalled_render(self, _with_own_files(kwargs), seq)
                    return RenderOutcome.DROPPED
                except discord.InteractionResponded:
                    # The timer acked between is_done() and edit_message's own
                    # guard, which raises before any request (and is not an
                    # HTTPException): nothing shipped, so the next path does.
                    pass
                except DISCORD_CALL_ERRORS as e:
                    if self._handle_rate_limit(e):
                        self._hold_for_window(asked, seq, resending)
                        self._put_back_window_held(merged)
                        return RenderOutcome.DEFERRED
                    if _refused_as_malformed(e):
                        # The channel edit carries the same body.
                        raise
                    # Any other HTTP error falls through to the channel path
                    # so a transient failure on the interaction endpoint does
                    # not lose the edit entirely. The failed request streamed
                    # any file it carried.
                    _rewind_files(kwargs)

            if acting and not slot_open and not interaction.response.is_done():
                # The edit leaves the answer's route to a close's freeze, and with
                # auto_defer off nothing else acknowledges a user's own control.
                await self.safe_defer(interaction)
            # A fast path that falls through has awaited: a push or pop can have
            # begun, or a concurrent refresh found the message deleted.
            if self._edit_held(asked, seq, resending):
                self._put_back_window_held(merged, again=False)
                return RenderOutcome.DEFERRED
            if self._left_message(bound):
                return RenderOutcome.DROPPED
            message = self._message
            if message is None:
                return self._without_message()
            if acting:
                # A click acknowledged as an update (the timer's defer) can edit
                # the message past the send's token.
                self._adopt_handle(interaction)
            click = self._click_reaching_message(rendering)
            edit = self._message_edit(rendering) if click is None else click.edit_original_response
            if click is not None and task is not None:
                # By another endpoint than the channel's, so renders beside it wait.
                self._answers_in_flight[rendering] = weakref.ref(task)
            try:
                while True:
                    sent = dict(kwargs)
                    stamp = []
                    try:
                        shipped_digest = await self._bounded(
                            self._edit_and_digest(
                                functools.partial(edit, view=self), sent, message.id, stamp
                            )
                        )
                        break
                    except DISCORD_CALL_ERRORS as e:
                        if click is None or not self._token_refused(e):
                            raise
                    # Sent again by the channel, digested anew: the tree may have
                    # changed while Discord refused the token.
                    _rewind_files(kwargs)
                    own = None if late is None else late[3]
                    # A render of the library's sends its own tree, so nothing waits for it.
                    if not self._another_task_renders(own=own):
                        await self._wait_out_builds()
                    click, edit = None, message.edit
                    if self._edit_held(asked, seq, resending):
                        self._put_back_window_held(merged, again=False)
                        return RenderOutcome.DEFERRED
                    if self._left_message(message):
                        return RenderOutcome.DROPPED
                    if self._another_task_renders(own=own):
                        # Its tree may be part built by now, and it ships when whole.
                        self._leave_to_build_elsewhere(asked, seq, resending)
                        self._put_back_window_held(merged, again=False)
                        return RenderOutcome.DEFERRED
                self._note_edit(
                    _ScreenStatus.LANDED,
                    seq,
                    digest=shipped_digest,
                    generation=_stamped(stamp),
                    message_id=message.id,
                    keeps_content=not _CONTENT_EDIT_FIELDS.keys() & sent.keys(),
                )
                self._redrew_after_pick(seq)
                if perf_on:
                    store._record_edit()
                self._stamp_cooldown(acting=answering)
                self._mark_render(sent, seq)
                self._release_left_message(message.id)
                self._redrive_dynamic_items()
                if acting:
                    _note_reply(interaction)
                return RenderOutcome.RENDERED
            except discord.NotFound:
                if self._left_message(message):
                    # Sent anew while the edit was in flight: the deleted
                    # message is one the view has left, and the send shipped
                    # its tree to the new one.
                    return RenderOutcome.DROPPED
                if self._message_closed >= _MESSAGE_DELETE:
                    # The view's own close deleted it while this edit was in
                    # flight: not a deletion the hook reports.
                    return self._closed_outcome()
                # Deleted out from under the view. Null the ref so later
                # refreshes stop at the top-of-method guard; the hook and the
                # teardown run on their own task, outside this render's turn.
                self._message = None
                self._message_deleted = True
                self._schedule_message_gone_teardown()
                return RenderOutcome.NO_MESSAGE
            except asyncio.TimeoutError as e:
                if isinstance(e, aiohttp.ClientError):
                    self._note_transport_failure(
                        e, seq, where="Refresh", message_id=message.id, generation=_stamped(stamp)
                    )
                else:
                    self._note_stalled_edit(
                        seq, where="Edit", message_id=message.id, generation=_stamped(stamp)
                    )
                retry_merged = True
                return RenderOutcome.DROPPED
            except DISCORD_CALL_ERRORS as e:
                if self._ephemeral and getattr(e, "status", None) == 401:
                    # An ephemeral past its 15-minute token: an expected end,
                    # as exit() and on_timeout() treat it. Raising would log
                    # an ERROR through the subscriber wrapper on every dispatch.
                    logger.debug(
                        f"Refresh skipped: ephemeral webhook token expired "
                        f"for {type(self).__name__}."
                    )
                    self._note_own_render("_dropped")
                    return RenderOutcome.NO_MESSAGE
                elif isinstance(e, _CONNECTION_ERRORS):
                    # Discord never answered and the state is
                    # committed, so the next refresh re-ships it. Raising would
                    # put on_error's failure card over a repaint.
                    self._note_transport_failure(
                        e, seq, where="Refresh", message_id=message.id, generation=_stamped(stamp)
                    )
                    retry_merged = True
                    return RenderOutcome.DROPPED
                elif not self._handle_rate_limit(e):
                    # A refusal below 500 (a 403 in a channel that lost permissions, a
                    # malformed body) comes back on every try, and retrying it every few
                    # seconds spends Discord's invalid-request allowance for the bot.
                    status = getattr(e, "status", None)
                    retry_merged = not isinstance(e, discord.HTTPException) or (
                        isinstance(status, int) and status >= 500
                    )
                    raise
                self._hold_for_window(asked, seq, resending)
                self._put_back_window_held(merged)
                return RenderOutcome.DEFERRED
        finally:
            if _destroyed():
                raise
            if merged is not None and retry_merged:
                # What the window held was taken for this edit and did not land:
                # held again, tried once the retry delay has passed.
                self._put_back_window_held(merged)
                wait = min(_HELD_RETRY_SECONDS * 2**self._held_retries, _HELD_RETRY_MAX_SECONDS)
                self._held_retries += 1
                self._held_retry_at = time.monotonic() + wait
            elif merged is not None:
                self._held_retries = 0
            self._release_render(rendering)
            if perf_on:
                store._refresh_samples.append(
                    {
                        "view_id": self.id,
                        "view_class": type(self).__name__,
                        "refresh_ms": (time.perf_counter() - t0) * 1000,
                        "skipped": skipped,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                )

    def _acts_on_message(self, interaction) -> bool:
        """Whether ``interaction`` is a click, or a modal opened from one, on this view's message."""
        return (
            interaction is not None
            and interaction.type in _ACTING_INTERACTION_TYPES
            and interaction.message is not None
            and self._message is not None
            and interaction.message.id == self._message.id
        )

    async def _edit_and_digest(
        self, edit, kwargs=None, message_id=None, stamp: Optional[list] = None
    ) -> Optional[int]:
        """Digest the tree, then start ``edit(**kwargs)`` in the same step; return the digest.

        An edit serializes the tree synchronously when its coroutine first
        runs. Bounded before Python 3.12, which runs the edit as a task, that
        first step lands on a later loop iteration, and a digest taken before the
        wrap could certify a tree other work had since rebuilt. Running
        both inside the wrapped coroutine keeps them in one step on every
        interpreter. Callers bind the message the edit targets before the
        wrap (``functools.partial``): read inside it, the attribute could
        already be ``None`` from a concurrent refresh that found it deleted.
        A landed edit restarts the timeout the library runs for a view
        discord.py does not time (:meth:`_note_landed`). The files
        ``get_files()`` owes message ``message_id`` join ``kwargs`` in that
        step too (:meth:`_ship_with_files`), so a caller can read what went out.
        An answer sent while a callback may still be changing the tree goes
        only with the tree it was checked against, so a change since then
        raises :class:`_TreeChanged` here and nothing is sent.
        """
        items: list = []
        digest, _ = self._shipped_digests(items)
        unchanged = _UNCHANGED_TREE.get()
        if (
            unchanged is not None
            and unchanged[0] is self
            and unchanged[2][0]
            and digest != unchanged[1]
        ):
            raise _TreeChanged
        self._note_tree_sent(items if digest is not None else None)
        self._sent_digest = digest
        if stamp is not None:
            # The tree's place in the order it was sent, kept when the edit raises.
            stamp.append(self._trees_sent)
        try:
            await self._ship_with_files(edit, {} if kwargs is None else kwargs, message_id)
        except GeneratorExit:
            raise
        except BaseException as error:
            # The message may show the tree before this one.
            self._forget_state_selection(error)
            raise
        self._note_landed()
        return digest

    def _release_render(self, rendering: Optional[asyncio.Future]) -> None:
        """Stop counting a render as in flight, once its last request is done."""
        if rendering is not None and not rendering.done():
            self._edits_pending.discard(rendering)
            rendering.set_result(None)
        self._answers_in_flight.pop(rendering, None)

    def _left_message(self, bound: Any) -> bool:
        """Whether a send posted meanwhile, moving the view off ``bound``."""
        message = self._message
        return message is not None and message.id != bound.id

    def _layout_mention_rules(
        self, kwargs: dict, explicit: Any, seq: int, resending: bool = False, shown: Any = _UNREAD
    ) -> Optional[discord.AllowedMentions]:
        """The mention rules for a V2 edit: the newest render's that changed the message.

        A V2 edit rebuilds mentions from the whole tree under its own rules
        (Discord's Edit Message reference), so an edit carrying content
        asked for earlier must not put back rules a newer render replaced. A
        render with keywords sets them; a ``refresh()`` with none sets the
        view's own only when it changes the tree, as it would edit nothing
        otherwise. A render asked for before the one that set them ships the
        tree under them and sets nothing, and so does a render sent again
        (a stalled answer, or content held with its keywords): it set them
        when first tried. Two refreshes of one late render share its number, and
        the later one's rules win. An older render whose tree a newer render
        has changed since ships that change under the older rules, so the
        newer render still ships once to set its own (:meth:`_rules_owed`).
        """
        rules, at, tree = self._mention_rules
        digest = self._shown_digest() if shown is _UNREAD else shown
        if _newer_render(seq, at, resending):
            if kwargs or explicit is not None:
                self._mention_rules = (explicit, seq, digest)
            elif digest != tree:
                self._mention_rules = (None, seq, digest)
            self._rules_behind = None
        elif digest != tree:
            self._rules_behind = self._mention_rules
        return self._mention_rules[0]

    def _rules_owed(self, seq: int, resending: bool) -> bool:
        """Whether render ``seq`` owes the message its mention rules though its tree is shown."""
        record = self._mention_rules
        return self._rules_behind is record and _newer_render(seq, record[1], resending)

    def _resolve_allowed_mentions(
        self, explicit: Optional[discord.AllowedMentions] = None
    ) -> Optional[discord.AllowedMentions]:
        """Pick the mention rules for one send or edit.

        An explicit argument wins, then the ``allowed_mentions`` class
        attribute, then the bot's own client-level rules.

        That last tier is not redundant. discord.py threads
        ``Client.allowed_mentions`` into every send and into two of the
        three edit endpoints on its own, but ``Message.edit`` forwards it
        only when ``content`` is supplied, and a V2 view never supplies
        content, because the tree is the content. Without this fallback a
        bot that configured suppression globally would still get it on
        send and lose it on any refresh that took the channel endpoint.
        """
        if explicit is not None:
            return explicit
        if self.allowed_mentions is not None:
            return self.allowed_mentions
        rules = getattr(self._given_client(), "allowed_mentions", None)
        # Type-checked rather than truthiness-checked: the interaction,
        # context, and ``_bot`` tiers return whatever the caller supplied, and
        # only a real AllowedMentions is safe to put on the wire.
        return rules if isinstance(rules, discord.AllowedMentions) else None

    # Edit kwargs every endpoint refresh() can route to will accept.
    # ``view`` is library-owned and never comes from a caller.
    _PORTABLE_EDIT_KWARGS = frozenset(
        {"allowed_mentions", "attachments", "content", "embed", "embeds"}
    )

    @classmethod
    def _reject_non_portable_edit_kwargs(cls, kwargs: dict) -> None:
        """Reject an edit kwarg only some of the three endpoints accept.

        ``refresh()`` picks its endpoint at runtime from conditions the
        caller cannot see: whether an interaction is bound, whether its
        response slot is open, whether the view is ephemeral. A kwarg the
        chosen endpoint does not take raises a ``TypeError`` from inside
        discord.py, so the same call site works for months and then fails
        when the ack race flips. Rejecting here makes the answer the same
        every time.

        Known asymmetries in discord.py 2.7: ``suppress_embeds`` is
        accepted only by ``InteractionResponse.edit_message``, and
        ``suppress`` only by ``Message.edit``.
        """
        stray = sorted(set(kwargs) - cls._PORTABLE_EDIT_KWARGS)
        if not stray:
            return
        raise TypeError(
            f"{cls.__name__}.refresh() cannot forward {', '.join(stray)}: "
            f"the three edit endpoints refresh() chooses between at runtime "
            f"do not all accept it, so whether the call works would depend on "
            f"which one ran. Portable kwargs: "
            f"{', '.join(sorted(cls._PORTABLE_EDIT_KWARGS))}.\n"
            f"  Fix: edit self.message directly when the view is not being "
            f"re-rendered, or drop the argument."
        )

    async def _bounded(self, coro):
        """Await a Discord HTTP coroutine under the ``edit_timeout`` ceiling.

        The bound cancels the request when it stalls past
        ``edit_timeout`` seconds; aiohttp closes the connection on
        cancellation, so a hung socket cannot pin the awaiting code.
        ``edit_timeout = None`` awaits the coroutine directly with no
        ceiling. Raises ``asyncio.TimeoutError`` on stall so the caller
        can release the interaction lock and recover on the next edit.
        """
        if self.edit_timeout is None:
            return await coro
        return await _bounded_wait(coro, self.edit_timeout)

    async def _ack_bounded(self, coro):
        """Await an ack-coupled ``interaction.response.edit_message`` under the
        3s ack deadline.

        When the ack rides the same request as the edit, a stall must not pin
        the interaction past Discord's 3s deadline, so the bound is derived from
        ``auto_defer_delay`` (not ``edit_timeout``, which can be 60s). Raises
        ``asyncio.TimeoutError`` on stall so the caller falls through to the
        deferred path; the auto-defer timer (outside the lock) acks. Mirrors the
        bound the acting-view fast path in ``refresh()`` uses.
        """
        return await _bounded_wait(coro, timeout=self._ack_budget())

    def _ack_budget(self) -> float:
        """How long a request that carries a click's acknowledgement may take.

        Below ``auto_defer_delay``, so the auto-defer timer acks a click
        whose request stalls, and never under ``_ACK_REQUEST_MIN_SECONDS``.
        """
        return max(_ACK_REQUEST_MIN_SECONDS, self.auto_defer_delay - 1.0)

    def _answer_time_left(self, answer_by: Optional[float]) -> float:
        """The bound on a one-request answer whose budget ends at loop time ``answer_by``."""
        if answer_by is None:
            return self._ack_budget()
        left = answer_by - asyncio.get_running_loop().time()
        return max(_ACK_REQUEST_MIN_SECONDS, left)

    def _answer_deadline(self) -> Optional[float]:
        """The loop time a render answering a click in one request must be acknowledged by.

        ``None`` when the render answers nothing in one request: no click of
        this view's message is bound, or its response is already sent.
        """
        interaction = _CURRENT_INTERACTION.get()
        if not self._acts_on_message(interaction) or interaction.response.is_done():
            return None
        return asyncio.get_running_loop().time() + self._ack_budget()

    async def _wait_to_answer(self, answer_by: Optional[float]) -> Optional[float]:
        """Wait for this view's edits on the wire before a render answers a click in one request.

        An edit already on the wire went by another endpoint, carrying an
        older tree, and the answer could land before it and leave that older
        tree on screen. This wait, the wait for answers on the wire before
        it, and the answer's own request share the bound the request alone
        had (:meth:`_ack_budget`, ending at ``answer_by``), the request
        keeping at least ``_ACK_REQUEST_MIN_SECONDS``, so the click is
        acknowledged no later than without the waits. An edit still on the
        wire when the waits' part runs out is not waited for. Returns
        ``answer_by``, or ``None`` when the render answers nothing in one
        request (the click's response was sent while it waited).
        """
        if answer_by is None or self._answer_deadline() is None:
            return None
        loop = asyncio.get_running_loop()
        give_up = answer_by - _ACK_REQUEST_MIN_SECONDS
        while True:
            pending = [f for f in self._edits_pending if not f.done() and f.get_loop() is loop]
            remaining = give_up - loop.time()
            if not pending or remaining <= 0:
                return answer_by
            # Edits started meanwhile count too: each carries a tree older
            # than the one this render serializes once it stops waiting.
            await asyncio.wait(pending, timeout=remaining)

    # // ==================( Throttling )================== // #

    def _throttle_until(self, *, acting: bool = False) -> float:
        """The monotonic timestamp before which no edit should ship.

        Background edits answer to both windows. An *acting* edit (one made
        in direct response to a user's click on this view's own message)
        waives the library's cooldown but never Discord's rate limit: a user
        who clicked a button is owed a response, while an endpoint returning
        429 is owed silence regardless of who asked.
        """
        if acting:
            return self._ratelimit_not_before
        return max(self._cooldown_not_before, self._ratelimit_not_before)

    def _stamp_cooldown(self, *, acting: bool = False) -> None:
        """Arm the proactive cooldown window after a successful edit.

        No-op when ``refresh_cooldown_ms`` is ``None``, so zero-config
        views never touch the throttle state on the hot path.

        Also a no-op for an *acting* edit. The window paces the library's
        own background re-renders, and an edit a user just asked for is not
        one of them. Stamping it here would let someone holding a button
        push the window ahead of every background reload indefinitely,
        starving the updates the cooldown was configured to pace.
        """
        if acting:
            return
        if self.refresh_cooldown_ms:
            self._cooldown_not_before = time.monotonic() + (self.refresh_cooldown_ms / 1000)

    def _hold_for_window(self, kwargs: dict, seq: int, resending: bool) -> None:
        """Keep a call's keywords for the end of the window that held its edit back.

        The window's end runs a state render, which ships only what
        ``on_state_changed()`` builds, so content that came from anywhere else
        (a callback's ``refresh(embed=...)``, a failed navigation's
        ``nav_rebuild``, a stalled answer sent again) would never ship. Held
        by the part of the message it sets, as a send holds a refresh; a part
        the window's end render sets itself is left to that newer render. A
        closed view's last render is kept in ``_closed_render_kwargs``
        instead.

        The task that ships it at the window's end is then a delivery, which a
        close that freezes the message leaves running, so the content still
        reaches the message, under the controls as the close left them.
        """
        if not kwargs or self._torn_down():
            return
        self._hold_for_replay(kwargs, seq, resending)
        self._held_for_window = True
        self._keep_through_close()

    def _keep_through_close(self) -> None:
        """Make the pending window task a delivery, which a close that freezes the message leaves running."""
        task = self._deferred_refresh_task
        if task is not None and not task.done() and task not in self._deliveries:
            self._deliveries.add(task)
            task.add_done_callback(self._deliveries.discard)

    def _take_window_held(self) -> Optional[tuple]:
        """Take what this view holds for the window's end: the held parts and a V2 call's rules.

        While a send or a navigation holds this view's edits, the edit that
        carries them is held again, for the replay after it.
        """
        self._held_for_window = False
        if not self._held:
            return None
        held, self._held = self._held, {}
        rules, self._held_mention_rules = self._held_mention_rules, None
        return held, rules

    def _put_back_window_held(self, taken: Optional[tuple], *, again: bool = True) -> None:
        """Hold again what a window's end took and could not ship, keeping anything held since.

        With ``again`` the next window's end ships it; otherwise the replay
        that already owes this view's held edits does.
        """
        if taken is None:
            return
        held, rules = taken
        for part, (piece, at) in held.items():
            current = self._held.get(part)
            if current is None or current[1] < at:
                self._held[part] = (piece, at)
        current = self._held_mention_rules
        if rules is not None and (current is None or current[1] < rules[1]):
            self._held_mention_rules = rules
        if again:
            self._held_for_window = True
            self._keep_through_close()

    def _merge_window_held(self, kwargs: dict) -> Optional[tuple]:
        """Add what the window's end holds to the edit its own render is making, and return it.

        Only the first edit the window's end task makes past the gate carries
        it, so the window spends one edit. A part this edit sets is its own,
        and a part a newer render set since stays as that render left it. A V2
        call's rules go on an edit that names none, as they would have before
        the edit that follows.
        """
        pending = self._window_merge
        if pending is None or pending[2] is not asyncio.current_task():
            return None
        self._window_merge = None
        held, rules, _ = pending
        own = {_CONTENT_EDIT_FIELDS[key] for key in kwargs if key in _CONTENT_EDIT_FIELDS}
        for key, value in self._held_content(held, rules, own).items():
            kwargs.setdefault(key, value)
        return held, rules

    def _held_content(self, held: dict, rules: Optional[tuple], skip: set = frozenset()) -> dict:
        """The keywords that ship the held parts: each part from the newest call that set it,
        left out where a newer render has set it since, or where ``skip`` names it.

        A V2 edit parses mentions from the whole tree under its own rules, so
        a held call's rules go on the edit only while the tree is the one
        they were set for (``rules[2]``). After a newer render changed it, the
        edit carries none and takes the view's rules, as the newer render's
        own edit would have.
        """
        layout = self._is_layout()
        content: dict = {}
        for part, (piece, at) in held.items():
            if layout and part == "mentions":
                continue
            if part not in skip and self._superseded_at.get(part, 0) <= at:
                content.update(piece)
        if (
            layout
            and rules is not None
            and rules[0] is not None
            and rules[2] == self._shown_digest()
        ):
            content.setdefault("allowed_mentions", rules[0])
        return content

    async def _at_window_end(self, render: Optional[Callable[[], Awaitable[Any]]]) -> None:
        """Run the window's end ``render`` with what the window held merged into its edit.

        When ``render`` makes no edit (an ``on_state_changed()`` that decides
        nothing changed, a render folded into one another task runs) or
        raises, the held parts ship in one edit of their own, which starts the
        next window. A cancel leaves them held for the next window's end.
        """
        taken = self._take_window_held()
        if taken is None:
            if render is not None:
                await render()
            return
        self._window_merge = (*taken, asyncio.current_task())
        try:
            if render is not None:
                await render()
        except GeneratorExit:
            raise
        except Exception:
            # Held content is the caller's, not the render's: a failing fetch
            # or build does not stop it, and a render that fails every time
            # would otherwise hold it for good.
            left, self._window_merge = self._window_merge, None
            if left is not None:
                await self._ship_held_alone(*left[:2])
            raise
        except BaseException:
            left, self._window_merge = self._window_merge, None
            self._put_back_window_held(None if left is None else left[:2])
            raise
        left, self._window_merge = self._window_merge, None
        if left is not None:
            await self._ship_held_alone(*left[:2])

    def _replay_owes_held(self) -> bool:
        """Whether a send or a navigation away holds this view's edits for a replay after it.

        The window's end render, held there too, has already marked that
        replay owed.
        """
        sending = self._sending_task
        return (
            sending is not None and sending is not asyncio.current_task()
        ) or self._away_for_navigation

    async def _ship_held_alone(self, held: dict, rules: Optional[tuple]) -> None:
        """Ship the held parts in one edit, numbered as the newest call among them.

        While a send or a navigation away holds this view's edits, the parts
        go back to the replay it owes, each keeping its own number: shipped as
        one edit, they would all be held again at the newest one, and a part
        asked for before the send or the push would then pass for newer than
        what that send posted or that rollback redrew.
        """
        if self._replay_owes_held():
            self._put_back_window_held((held, rules), again=False)
            return
        if self._another_task_renders():
            # The build ends with a replay, which ships them; a window's end queued
            # for them meanwhile would run again on every turn of the loop.
            self._put_back_window_held((held, rules), again=False)
            self._replay_when_built()
            return
        newest = max(at for _, at in held.values())
        # Merged into a bare refresh, as into the window end's own render, so
        # an edit that fails holds them again the same way.
        self._window_merge = (held, rules, asyncio.current_task())
        try:
            await self._render_late(self.refresh(), newest)
        except Exception as e:
            self._log_held_failure(e)
        finally:
            if _destroyed():
                raise
            left, self._window_merge = self._window_merge, None
            if left is not None:
                # The refresh stopped before its edit (a new window, a send or a
                # push begun meanwhile): held for the next window's end.
                self._put_back_window_held(left[:2])

    def _queue_held_retry(self) -> None:
        """Queue a window's end for content still held for one, after any window and retry delay."""
        if self._held_for_window and not self._torn_down() and self._message:
            now = time.monotonic()
            self._queue_deferred_refresh(
                max(0.0, self._throttle_until() - now, self._held_retry_at - now)
            )
            self._keep_through_close()

    def _queue_deferred_refresh(self, wait: float) -> None:
        """Own the single deferred-refresh slot.

        One task, whoever is asking (the cooldown gate, the reload gate, or
        a rate-limit that just discarded an edit), so a burst queues one
        retry rather than one per caller.

        The running task may replace itself. Without that, a deferred render
        blocked on re-entry finds itself registered as the pending retry,
        declines, and then clears the slot on its way out: the edit is lost
        with nothing left to ship it and nothing to report it. The ``finally``
        in :meth:`_deferred_refresh` only disowns the slot when it still
        points at the outgoing task, so a successor scheduled here survives.
        """
        current = self._deferred_refresh_task
        if current is None or current.done() or current is asyncio.current_task():
            self._deferred_refresh_task = self.task_manager.create_task(
                self.id, self._deferred_refresh(wait)
            )

    async def _deferred_refresh(self, wait: float) -> None:
        """Sleep until the window's end, then re-render.

        Re-enters :meth:`reload` when a reload was coalesced into this window
        (so the deferred render re-fetches via ``on_load``), otherwise
        :meth:`on_state_changed` (so ``build_ui()`` re-runs against the latest
        store state). Either way the deferred edit ships what the view should
        look like *at the moment it fires*, not what it looked like when the
        window opened. Content a held call carried (:meth:`_hold_for_window`)
        rides on that render's edit, or ships in an edit of its own when the
        render makes none, so the newest call of a burst shows even when its
        content lives outside the view's state, and the window spends one edit.

        A torn-down view cannot re-render from state, so the last render asked
        of it (an ``on_timeout()`` override's final card) ships as the tree
        stands, with the keywords it was called with.

        An armed view is the exception: its tree is deliberately frozen on
        the Continue button, so the edit ships as-is with no rebuild.
        ``_handle_state_notification`` enforces that freeze for notifications,
        but this path calls ``on_state_changed`` directly and would otherwise
        walk straight past it.

        The sleep re-checks the window rather than trusting the *wait* it was
        handed, because the window can grow while this task sleeps (a 429 on
        a concurrent edit, a background stamp). A render made into the open
        window would be deferred again, and :meth:`_queue_deferred_refresh`
        lets this task hand the slot to that successor rather than drop it.
        """
        try:
            while True:
                await asyncio.sleep(wait)
                if not self._message or (
                    self._torn_down() and self._closed_render_kwargs is None and not self._held
                ):
                    return
                wait = self._throttle_until() - time.monotonic()
                if wait <= 0:
                    break
            # A redraw the window held runs whole, with what it names now,
            # rather than as the state render, which carries none of it.
            redraw, self._redraw_owed = self._redraw_owed, None
            if self._torn_down():
                # The render asked after the close carries what was held before it.
                kwargs, self._closed_render_kwargs = self._closed_render_kwargs, None
                await self._at_window_end(
                    None if kwargs is None else functools.partial(self.refresh, **kwargs)
                )
                return
            if self._continue_armed:
                # Rebuilding here would clear the Continue button, and the
                # armed flag then drops every notification that could put it
                # back, leaving a stale panel with nothing to click once its
                # token expires.
                try:
                    await self._at_window_end(self.refresh)
                except discord.HTTPException as e:
                    if e.status < 500:
                        raise
                    self._retry_arming(e)
                    return
                if self.refresh_degraded:
                    # A transport drop retries while the token can carry an
                    # edit (a 429 re-queues through _handle_rate_limit). Past
                    # the cliff the edit answers 401, which this flag does not
                    # report, so the chain ends there.
                    self._queue_deferred_refresh(_ARMING_RETRY_SECONDS)
            else:
                from_state = redraw is not None and self._redraws_from_state()
                if (
                    redraw is not None
                    and not self._closed()
                    and (self._reload_pending or not from_state)
                ):
                    # First: it renders the view as it is. The render after it
                    # waits out the window its edit starts.
                    await self._send_current_render(redraw)
                if self._reload_pending:
                    self._reload_pending = False
                    kwargs = self._pending_reload_kwargs
                    self._pending_reload_kwargs = {}
                    await self._at_window_end(functools.partial(self.reload, **kwargs))
                elif from_state:
                    # That redraw is a state render: made now, it is the
                    # window's state render too, with the redraw's fallback.
                    await self._at_window_end(None if self._closed() else self._send_current_render)
                else:
                    # Through the notification entry, so a render landing while
                    # another task loads the view waits for it, and one landing
                    # during a notification's render coalesces into it.
                    await self._at_window_end(self._render_from_state)
            if (
                self._reload_pending
                and not self._continue_armed
                and not self._torn_down()
                and self._message
            ):
                # A reload coalesced during the render above found this task
                # alive and queued nothing, so it would stay latched with no
                # task to run it. Not while armed: the armed branch never
                # clears the flag, and successors would respawn until the cliff.
                self._queue_deferred_refresh(max(0.0, self._throttle_until() - time.monotonic()))
            # A call held while this window's end ran found this task alive and
            # queued nothing; its content would wait for an unrelated render.
            self._queue_held_retry()
        except Exception:
            # The window end's edit raised after putting back what it carried.
            self._queue_held_retry()
            raise
        finally:
            if _destroyed():
                raise
            # Only disown the slot if it still points at this task. The render
            # above can be rate-limited, and that path schedules a successor
            # into this same slot -- clearing it unconditionally would drop the
            # replacement and leave nothing to ship the edit.
            if self._deferred_refresh_task is asyncio.current_task():
                self._deferred_refresh_task = None

    def _handle_rate_limit(self, error: BaseException) -> bool:
        """Detect a rate-limit and arm the reactive backoff window.

        Returns ``True`` when ``error`` is a rate-limit and the next-allowed
        timestamp has been stamped (caller should swallow the exception).
        Returns ``False`` for any other HTTP error (caller should re-raise
        or handle per its own contract).

        Three exception types reach here, since the shared catch-tuple covers
        transport failures, and only one of them carries the delay as an
        attribute. A failed connection is never a rate limit, so it
        falls straight through to ``False`` and its caller degrades.
        ``discord.RateLimited`` exposes ``retry_after`` directly. It appears
        only when the client sets ``max_ratelimit_timeout``, and from either
        side of the request: the bucket can predict the wait is too long and
        refuse to send, or a real 429 can come back asking for longer than
        the ceiling allows. Either way the delay it carries is authoritative. It subclasses
        ``DiscordException`` rather than ``HTTPException``, so every seam
        that calls this names it explicitly in its ``except``. It is one
        bucket's wait (one route, usually one channel), so only this view
        waits it out.

        A 429 ``HTTPException`` means the bot is blocked: discord.py absorbs
        and retries every ordinary rate-limit itself, and raises one only when
        the reply carries no ``Via`` header, its own test for a request
        Cloudflare refused before Discord saw it. Every request fails until
        the block ends, so the store's background renders pause too
        (``_RenderScheduler.pause_for``). It carries no ``retry_after``
        (discord.py's parser keeps only ``code`` and ``message`` from the
        body), so the delay is read from the ``Retry-After`` response header,
        falling back to ``_CLOUDFLARE_BAN_BACKOFF``: minutes, since each
        refused request counts toward the block.
        """
        if isinstance(error, discord.RateLimited):
            self._ratelimit_not_before = time.monotonic() + error.retry_after
            self._schedule_backoff_retry()
            return True
        if getattr(error, "status", None) != 429:
            return False
        headers = getattr(getattr(error, "response", None), "headers", None) or {}
        try:
            retry = max(0.0, float(headers.get("Retry-After", _CLOUDFLARE_BAN_BACKOFF)))
        except (TypeError, ValueError):
            retry = _CLOUDFLARE_BAN_BACKOFF
        self._ratelimit_not_before = time.monotonic() + retry
        self.state_store._renders.pause_for(retry)
        self._schedule_backoff_retry()
        return True

    def _schedule_backoff_retry(self) -> None:
        """Queue the edit this rate-limit just discarded to ship at the boundary.

        Every seam that catches a 429 stamps the window and returns, so the
        edit in flight is dropped. Most views live through that: their next
        state notification renders whatever is current and the loss is
        invisible. One view does not. ``_arm_continue_button`` sets
        ``_continue_armed`` *before* its edit, and that flag then drops every
        notification that could repair it, so a 429 on the arming edit
        leaves a frozen panel with no Continue button and nothing left to give
        it one, which is exactly the outcome the 810s handoff exists to
        prevent.

        Shares the single ``_deferred_refresh_task`` slot with the cooldown
        path, so a burst of 429s queues one retry rather than one per failure,
        and re-entry from inside that task is allowed -- a retry that is
        rate-limited again schedules its own successor, so the view recovers
        whenever the block finally lifts instead of giving up after one try.
        Automatic retry is only defensible because the window is
        minutes-scale (see ``_CLOUDFLARE_BAN_BACKOFF``): at a one-second
        backoff this would be a bot hammering a ban that 429s help sustain.
        """
        if not self._message:
            return
        if self._torn_down():
            # A closed view's render Discord refused is not replayed: discord.py
            # closes the files a sent edit carried, and no teardown would ever
            # end a chain of retries. One the window held before sending is
            # replayed by _deferred_refresh.
            if self._closed_render_kwargs is not None:
                self._closed_render_kwargs = None
                logger.warning(
                    f"Discord rate-limited the last render of {type(self).__name__}, "
                    f"which has closed; the render was dropped."
                )
            return
        wait = self._ratelimit_not_before - time.monotonic()
        if wait > 0:
            self._queue_deferred_refresh(wait)

    # // ==================( Failed Edits )================== // #

    def _note_edit(
        self,
        outcome: _ScreenStatus,
        number: int,
        *,
        digest: Optional[int] = None,
        generation: Optional[int] = None,
        message_id: Any = None,
        keeps_content: bool = False,
    ) -> None:
        """Record how an edit of this view's tree ended, once the request has returned or failed.

        ``outcome`` is ``LANDED``, ``UNCONFIRMED`` (a stall, or an edit cut off on
        the wire) or ``MISSED`` (the connection failed before Discord answered).
        ``digest`` is the one taken in the step that serialized the landed tree. An edit of
        ``message_id``, a message the view has left since (a send moved it, or
        it was given another), says nothing about the one it is on.
        ``keeps_content`` says the edit carried no content, so a pattern's name
        for what the message shows still holds.
        """
        if message_id is not None and getattr(self._message, "id", None) != message_id:
            return
        if self._screen.note(
            outcome, number, digest=digest, generation=generation, keeps_content=keeps_content
        ):
            self._swapped = True
            if not self._swap_redraw:
                self._swap_redraw = True
                self.task_manager.create_task(self.id, self._redraw_after_swap())

    def _note_transport_failure(
        self,
        error: BaseException,
        seq: int,
        *,
        where: str,
        message_id: Any = None,
        generation: Optional[int] = None,
    ) -> None:
        """Record an edit whose connection failed before Discord answered.

        Clears the render baseline so the next refresh ships unconditionally,
        and raises the flag :attr:`refresh_degraded` reports. Shared by every
        seam that can see one, including the timeout handlers: aiohttp's
        connect and socket timeouts inherit BOTH ``ClientError`` and
        ``asyncio.TimeoutError``, so a timeout clause placed first sees them
        before the transport clause ever runs. A connect that never completed
        sent nothing; a connection reset part way may have sent the edit, and
        the next refresh ships either way.
        """
        logger.warning(
            f"{where} did not reach Discord for {type(self).__name__}: "
            f"{describe_discord_error(error)}. The next refresh re-ships."
        )
        self._note_edit(_ScreenStatus.MISSED, seq, message_id=message_id, generation=generation)
        if not _answers_for(self):
            # The library's answer is not a render the caller made.
            self._refresh_degraded = True
            self._note_own_render("_dropped")

    def _note_stalled_edit(
        self, seq: int, *, where: str, message_id: Any = None, generation: Optional[int] = None
    ) -> None:
        """Record an edit cut off at ``edit_timeout``, which Discord may not have applied.

        Clears the render baseline so the next refresh ships, and records the
        stall for :meth:`restore_on_dropped_render`. :attr:`refresh_degraded`
        is left alone: it reports only an edit that never reached Discord.
        """
        logger.warning(
            f"{where} stalled past {self.edit_timeout}s in "
            f"{type(self).__name__}; the next refresh re-ships."
        )
        self._note_edit(
            _ScreenStatus.UNCONFIRMED, seq, message_id=message_id, generation=generation
        )
        self._note_own_render("_dropped")

    def _forget_drop(self) -> None:
        """Clear the previous render's drop marks as a new render begins."""
        self._refresh_degraded = False
        self._note_own_render("_dropped", False)

    def _note_own_render(self, mark: str, value: bool = True) -> None:
        """Record ``mark`` on the ``restore_on_dropped_render()`` blocks of this view the task carries.

        The library's own answer to a click is left out, since no block asked
        for it. A task that outlives its block still marks that block, but no
        longer changes what the view's open blocks go back to.
        """
        for block in _RESTORING.get():
            if block._view is not self or _answers_for(self):
                continue
            setattr(block, mark, value)
            if mark == "_dropped" and value:
                # What the view holds now is on no screen, whatever landed before.
                block._sent = block._landed = False
            elif mark == "_sent" and block._open:
                block._drawn = {n: getattr(self, n) for n in block._values if hasattr(self, n)}
            elif mark == "_landed" and block._open:
                self._note_shown(block._drawn)

    # The restore_on_dropped_render() blocks open on this view, in any task.
    _restores_open: tuple = ()

    def _note_shown(self, values: Dict[str, Any]) -> None:
        """Make ``values``, now on the message, what each open block naming them goes back to.

        Going back to the value held on entry would undo a page another person
        turned to meanwhile, while that page is still on the screen.
        """
        for block in self._restores_open:
            block._values.update({n: v for n, v in values.items() if n in block._values})

    @contextlib.contextmanager
    def _drawing(self, name: str):
        """Tell the open blocks what ``name`` was drawn as, once a render made inside this lands."""
        record = _Restore(self, {name: None})
        inside = _RESTORING.set((*_RESTORING.get(), record))
        try:
            yield
        finally:
            record._open = False
            _reset_var(_RESTORING, inside)

    def _fit_cursor(self) -> None:
        """Clamp a restored page cursor to the pages now held; only paginators have one."""

    @contextlib.contextmanager
    def restore_on_dropped_render(self, *attributes: str, rebuild: Optional[Callable] = None):
        """Undo view-local writes when the render that would show them is dropped.

        A callback that changes the view and then renders has two states to
        keep together: the attribute and the screen. ``refresh()`` swallows a
        transport failure, so the attribute can move while the screen does
        not, and the next click reads a view the user never saw.

        The sharp case is a control armed on one click and executed on the
        next. If the arming render never reaches Discord, the button on
        screen still looks unarmed, so the obvious response is to click it
        again -- and that click executes, because the flag is already set. A
        dropped packet turns a two-click confirmation into one, on exactly
        the controls that ask for confirmation because they are destructive.

        Snapshots each named attribute on entry and rebinds it if the render
        was dropped: a transport failure, or an edit cut off at
        ``edit_timeout`` that Discord may not have applied. Rebinding after an
        edit that did land costs one more click (the confirmation asks
        again); keeping the write after one that did not would run the action
        on a single click. A one-request edit answering a click that stalls is
        not dropped here: it is sent again once the click is acknowledged.
        Pass ``rebuild`` to recompose the tree from the restored
        values, after a drop or a raise alike, which a V2 view needs and a V1 view carrying its body on an
        ``embed`` kwarg does not::

            with self.restore_on_dropped_render("_confirming", rebuild=self.build_ui):
                self._confirming = True
                await self.redraw()

        Without it the attribute goes back and the tree does not, so the two
        describe different states: a V2 tree IS the content, so the next
        ``refresh()`` that does not rebuild first ships a screen the restored
        attribute no longer names. ``rebuild`` runs only on a restore, after the
        attributes are back, and is not re-rendered -- the render that failed
        is the one being undone, and the next one ships the corrected tree.

        The snapshot holds each attribute's value, so a name rebound inside
        the block comes back and a list or dict mutated in place does not.
        Flags and cursors are what this is for; rebuild a collection from the
        restored cursor rather than editing it under the manager.

        The block's value says whether it put them back, for a caller with more
        to undo (a timer to cancel, a filter to clear)::

            with self.restore_on_dropped_render("filter") as drop:
                self.filter = picked
                await self.redraw()
            if drop.restored:
                self.cancel_task("filter_reset")

        Read it rather than :attr:`refresh_degraded`, which stays ``False``
        for an edit cut off at ``edit_timeout``.

        Only the block's own renders count, including any it hands to
        ``asyncio.gather()`` or to a task of its own. A render another
        task makes meanwhile neither keeps the write nor undoes it. When that
        render showed a named attribute its own task had changed, the block
        goes back to the value shown: a page turned to with ``show_page()``,
        or an attribute the other task names in a block of its own. The
        library cannot see any other write, so two tasks that change the same
        attribute should each open a block naming it.

        A block that raises before any of its renders reached the message puts
        them back too, and the error goes on to its caller: a choice stored
        ahead of a ``reload()`` whose load failed would otherwise stay stored
        while the screen shows the old one, and the next click would act on it.
        Name what the load stores as well, since a redraw that never lands comes
        after the load worked::

            with self.restore_on_dropped_render("league", "rows", rebuild=self.build_ui):
                self.league = int(values[0])
                await self.reload()

        Nothing is restored once the block's latest render has landed, whatever
        the block raises after it, since the screen then shows the new values.
        The same holds for a block cancelled while an edit of its own is out,
        since that edit may have landed. When an earlier render landed and the
        latest was dropped, the attributes go back to what the earlier one
        showed. Entry clears :attr:`refresh_degraded`.

        Binding matters when two views are involved: the manager follows the
        renders of the view it is called on, so a caller deciding on one view
        while a sibling's render is the one that matters opens the block on
        whichever view performs the refresh.
        """
        if rebuild is not None:
            if not callable(rebuild):
                fix = _called_too_soon(rebuild) or (
                    "\n  Fix: pass the bound method itself, as in rebuild=self.build_ui."
                )
                raise TypeError(
                    f"restore_on_dropped_render rebuild must be callable; "
                    f"got {type(rebuild).__name__}.{fix}"
                )
            if is_async_callable(rebuild):
                # The restore runs at the exit of a synchronous context
                # manager, which has no way to await. Rejecting here names the
                # problem at the call; returning an un-awaited coroutine would
                # leave the tree unrebuilt and say nothing.
                raise TypeError(
                    f"restore_on_dropped_render rebuild must be synchronous; "
                    f"{getattr(rebuild, '__qualname__', rebuild)} is async.\n  Fix: rebuild "
                    f"after the block instead, when the attribute is back to its old value."
                )
        answer = _Restore(self, {name: getattr(self, name) for name in attributes})
        self._refresh_degraded = False
        inside = _RESTORING.set((*_RESTORING.get(), answer))
        self._restores_open = (*self._restores_open, answer)

        def put_back() -> None:
            answer.restored = True
            for name, value in answer._values.items():
                setattr(self, name, value)
            self._fit_cursor()
            # A block opened while this write was in place would otherwise go back to it.
            self._note_shown(answer._values)

        try:
            yield answer
        except GeneratorExit:
            raise
        except BaseException as error:
            # On a cancel, an edit the block already sent may still land.
            shown = answer._landed if isinstance(error, Exception) else answer._sent
            if not shown:
                put_back()
                if rebuild is not None:
                    self._rebuild_after(rebuild)
            raise
        finally:
            answer._open = False
            self._restores_open = tuple(b for b in self._restores_open if b is not answer)
            _reset_var(_RESTORING, inside)
        if not answer._dropped:
            return
        put_back()
        if rebuild is not None:
            result = rebuild()
            if inspect.isawaitable(result):
                # An instance whose __call__ is async clears the check above.
                # Close it so it does not also warn about never being awaited,
                # then say what happened: the attributes are back and the tree
                # is not, which is the state the rebuild existed to prevent.
                result.close()
                raise TypeError(
                    f"restore_on_dropped_render rebuild returned an awaitable; the restore "
                    f"cannot await it, so the tree still renders the value that was rolled "
                    f"back.\n  Fix: pass a synchronous rebuild, or rebuild after the block "
                    f"when the attribute is back to its old value."
                )
        if attributes:
            logger.debug(
                f"Render dropped in {type(self).__name__}; restored "
                f"{', '.join(attributes)} to match the screen."
            )

    def _rebuild_after(self, rebuild: Callable) -> None:
        """Run a restore's ``rebuild`` for a block that raised, whose error is the one to report."""
        try:
            result = rebuild()
            if inspect.isawaitable(result):
                result.close()
                raise TypeError("rebuild returned an awaitable, which a restore cannot await")
        except Exception:
            logger.exception(
                f"restore_on_dropped_render() of {type(self).__name__} could not rebuild its tree"
            )

    @property
    def refresh_degraded(self) -> bool:
        """Whether the last :meth:`refresh` was dropped by a transport failure.

        A request that never reached Discord raises from aiohttp rather than
        discord.py, and ``refresh()`` swallows it: the tree is unchanged on
        screen, the state it renders is already committed, and the next state
        change re-ships it. Raising instead would put a failure card in front
        of the user over a repaint that merely needs repeating.

        Read this when the caller changed something *before* the render that
        should not stand if the render never landed. A paginated view is the
        worked example. The page cursor advances first, so a dropped edit
        otherwise leaves the user on the previous page with the cursor
        already moved::

            before = self.current_page
            await self.refresh()
            if self.refresh_degraded:
                self.current_page = before

        Restoring the cursor is the whole rollback only when the rendered
        body rides an ``embed`` / ``content`` kwarg. A V2 tree IS the
        content, so a pattern that already recomposed its tree for the new
        cursor has to recompose it back as well, or the next refresh ships
        the state the cursor no longer names.
        :meth:`restore_on_dropped_render` does both.

        Reset at the top of every ``refresh()``, so it always describes the
        most recent call. The render the library sends to answer an
        interaction leaves it as it was.
        """
        return self._refresh_degraded

    async def _ship_stalled_render(self, kwargs: dict, seq: int) -> None:
        """Send a render whose one-request answer stalled, now the interaction is answered.

        A later render that reached the message has already replaced this
        one's tree. Content in its keywords (a V1 embed) is replaced only by a
        later render that set the same part of the message, and a render that
        shipped nothing (deferred, dropped) replaces nothing, so only the
        keywords still owed are sent. Every render marks the tree, so when no
        content is owed the tree is not owed either. The replay after a send
        ships the content of a refresh deferred during it the same way. What
        is owed is read once the view's edits already on the wire (answers
        among them) are back, since one of them may set it, and renders made
        from the start of that wait until this one lands wait for it.
        """
        sent = asyncio.get_running_loop().create_future()
        task = asyncio.current_task()
        if task is not None:
            self._answers_in_flight[sent] = weakref.ref(task)
            self._resend_claims.add(sent)
        try:
            await self._wait_for_own_edits("A render sent again for")
            fields = {k: _CONTENT_EDIT_FIELDS[k] for k in kwargs if k in _CONTENT_EDIT_FIELDS}
            owed = {k for k, field in fields.items() if self._superseded_at[field] <= seq}
            if (fields and not owed) or (not fields and self._superseded_at["tree"] > seq):
                return
            kwargs = {k: v for k, v in kwargs.items() if k not in fields or k in owed}
            content = bool(owed)
            # A message the view left is owed nothing, and a close's freeze or strip
            # on the wire will show the final tree, so only content it lacks goes out
            # beside it. Once that edit ends, refresh() skips a tree it showed and
            # sends one it failed to. After a delete refresh() sends nothing.
            if self._message is None:
                return
            if not content and self._close_edit_in_flight():
                return
            await self._render_late(self.refresh(**kwargs), seq, resending=True)
        finally:
            if _destroyed():
                raise
            self._answers_in_flight.pop(sent, None)
            self._resend_claims.discard(sent)
            sent.set_result(None)
