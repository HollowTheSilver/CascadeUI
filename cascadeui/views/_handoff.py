# // ========================================( Modules )======================================== // #


import functools
import hashlib
import logging
import time
from typing import Optional

import discord
from discord import Interaction

from ..components.base import StatefulButton
from ..state.store import _CURRENT_INTERACTION
from ..utils.deprecation import renamed_from
from ..utils.hooks import await_maybe
from ..utils.responses import (
    _MESSAGE_UPDATES,
    ACK_DEADLINE_SECONDS,
    DISCORD_CALL_ERRORS,
    _reply_privately,
    _rewind_files,
    _token_expiry,
    describe_discord_error,
)
from ..utils.tasks import _destroyed, _reset_var
from ._common import (
    _ANSWER_HANDLED,
    _CLOSED_BEFORE_ANSWER,
    _SESSION_ENDED,
    RenderOutcome,
    _class_path,
    _view_class_registry,
)

logger = logging.getLogger(__name__)

# Wait before re-attempting an arming edit that never reached Discord. Short
# because the webhook token dies ~90 seconds after the handoff arms, and the
# view has no other way to put the Continue button on screen once armed.
_ARMING_RETRY_SECONDS = 5.0

# How far apart two readings of one token's expiry can be. Each subtracts an age read on
# the wall clock from the monotonic clock, which moves in steps of about 16 ms on Windows
# before Python 3.13, so a click made right after its command could read as the older.
_EXPIRY_NOISE_SECONDS = 0.05

# Added to a click's acknowledgement window, so the answer's request can come
# back before the deadline timer decides without it.
_ANSWER_GRACE_SECONDS = 1.0

# The Continue button's custom_id names its view class, so a click that reaches
# no view (the bot restarted, or the view closed when no token reached its
# message) is still answered (StateStore._answer_orphaned_continue).
_CONTINUE_ID_PREFIX = "cascadeui_continue:"


def _continue_id(cls: type) -> str:
    """The Continue button's ``custom_id`` for a view class."""
    digest = hashlib.blake2b(_class_path(cls).encode("utf-8"), digest_size=5).hexdigest()
    return _CONTINUE_ID_PREFIX + digest


def _continue_class(custom_id: str) -> Optional[type]:
    """The view class a Continue button's ``custom_id`` names, or ``None``."""
    return next(
        (c for c in list(_view_class_registry.values()) if _continue_id(c) == custom_id), None
    )


# // ========================================( Mixin )======================================== // #


class _HandoffMixin:
    """The ephemeral refresh handoff for stateful views.

    Holds the tokens an ephemeral message is reached through, the Continue
    button the view shows before the newest one expires, the arming that
    puts it on screen, and the Continue itself, which resumes the panel in
    place.
    """

    # // ==================( Token Handle )================== // #

    def _reached_by_token(self) -> bool:
        """Whether only an interaction token reaches the view's message.

        An ephemeral message is reached no other way, and neither is a public
        one the send could not fetch again through its channel (a
        user-installed app reads no channel). A fetched channel message is
        edited through the channel, which has no expiry.
        """
        return self._ephemeral or isinstance(
            self._message, (discord.InteractionMessage, discord.WebhookMessage)
        )

    def _adopt_handle(self, interaction) -> None:
        """Reach the view's message through ``interaction`` from now on, when its answer updated it.

        A click or modal submission answered with an update (``edit_message()``
        or ``defer()``) makes the clicked message that interaction's original
        response, so its token edits and deletes the message for fifteen
        minutes from the click, past the send's own. One answered with a reply
        makes the reply its original response instead, and is not taken.
        """
        message = self._message
        if message is None or not self._reached_by_token():
            return
        if getattr(interaction.response, "type", None) not in _MESSAGE_UPDATES:
            return
        if getattr(getattr(interaction, "message", None), "id", None) != message.id:
            return
        if interaction is self._handle:
            return
        expires = _token_expiry(interaction)
        if expires < self._token_expires - _EXPIRY_NOISE_SECONDS:
            return
        self._handle, self._token_expires = interaction, expires
        self._token_renewed()

    def _note_click_arrived(self, interaction) -> None:
        """Record a click or submission on the view as in flight until it settles."""
        if self._clicks_in_flight is None:
            self._clicks_in_flight = {}
        self._clicks_in_flight[id(interaction)] = (interaction, time.monotonic())

    def _note_click_settled(self, interaction) -> None:
        """Settle a click on this view, or on the view a push or pop handed it to."""
        view = self
        while view is not None:
            pending = view._clicks_in_flight
            if pending and pending.get(id(interaction), (None,))[0] is interaction:
                del pending[id(interaction)]
                return
            view = view._successor

    def _adopt_answered_clicks(self) -> None:
        """Take the token of any click in flight already answered with an update.

        A click's answer can land long before its callback ends (a render the
        callback awaits past, the backstop's defer of a slow callback), and
        its token reaches the message from then on.
        """
        if self._clicks_in_flight:
            for interaction, _ in list(self._clicks_in_flight.values()):
                self._adopt_handle(interaction)

    def _unanswered_click_due(self) -> Optional[float]:
        """When the last click in flight not answered yet stops being answerable, or ``None``."""
        now = time.monotonic()
        due = None
        for interaction, arrived in (self._clicks_in_flight or {}).values():
            by = arrived + ACK_DEADLINE_SECONDS
            if by > now and not interaction.response.is_done():
                due = by if due is None else max(due, by)
        return due

    def _live_handle(self):
        """The interaction whose token reaches the view's message now, or ``None``.

        ``None`` leaves the edit to the message itself: a channel message, the
        send's own token, or no token that still works.
        """
        handle = self._handle
        message = self._message
        if handle is None or message is None or not self._reached_by_token():
            return None
        if time.monotonic() >= self._token_expires:
            return None
        if getattr(getattr(handle, "message", None), "id", None) != message.id:
            return None
        return handle

    async def _take_click_as_handle(self) -> None:
        """Acknowledge the click being handled as an update when no held token outlives it.

        A panel used after its tokens ran out (its handoff turned off) reaches
        its message through nothing the view holds, so a close inside a click
        would leave it on screen. The click's own token reaches the message
        once the click is answered as an update.
        """
        interaction = _CURRENT_INTERACTION.get()
        if not self._acts_on_message(interaction) or not self._reached_by_token():
            return
        if time.monotonic() < self._token_expires - self.continue_warning_seconds:
            return
        await self.safe_defer(interaction)
        self._adopt_handle(interaction)

    def _message_edit(self, own=None):
        """The call that edits the view's message.

        A token-bound message is edited through the newest token that reaches
        it. A channel message is edited through its channel, except for the
        click being handled, once that click was answered with an update (the
        timer's defer of a slow callback, or an edit before this one): its own
        token then edits the message, and Discord's limits on a channel's
        edits, which hold each one of an old message back for seconds, do not
        count it. Not while another edit of this view is on its way (``own`` is
        a render's), a close's freeze included: one held back in the channel
        would land over the newer.
        """
        self._adopt_answered_clicks()
        handle = self._live_handle()
        if handle is not None:
            return handle.edit_original_response
        click = self._click_reaching_message(own)
        if click is None:
            return self._message.edit
        return functools.partial(self._edit_through_click, click, self._message)

    def _click_reaching_message(self, own=None):
        """The click to edit this view's channel message through (:meth:`_message_edit`), or ``None``."""
        click = _CURRENT_INTERACTION.get()
        if self._reached_by_token() or not self._acts_on_message(click):
            return None
        if getattr(click.response, "type", None) not in _MESSAGE_UPDATES:
            return None
        if any(edit is not own for edit in self._edits_pending):
            return None
        # A close makes its own edit with no ``own``.
        if own is not None and self._close_edit_in_flight():
            return None
        # The expiry first: it reads the clock itself, so an ended token's reads as now.
        return click if _token_expiry(click) > time.monotonic() else None

    async def _edit_through_click(self, click, message, **kwargs):
        """Edit ``message`` through ``click``, or through its channel when Discord refuses the token."""
        try:
            return await click.edit_original_response(**kwargs)
        except DISCORD_CALL_ERRORS as error:
            if not self._token_refused(error):
                raise
            _rewind_files(kwargs)
            return await message.edit(**kwargs)

    def _token_refused(self, error) -> bool:
        """Whether Discord refused a click's token, so the edit goes through the channel instead."""
        if not isinstance(error, discord.HTTPException):
            return False
        # 10008 is the message itself gone, which the channel would say too.
        if error.status not in (401, 403, 404) or error.code == 10008:
            return False
        logger.debug(
            f"{type(self).__name__} edits its message through the channel: Discord refused "
            f"the click's token ({describe_discord_error(error)})"
        )
        return True

    def _message_delete(self):
        """The call that deletes the view's message, through the newest token that reaches it."""
        self._adopt_answered_clicks()
        handle = self._live_handle()
        return self._message.delete if handle is None else handle.delete_original_response

    async def _posting_interaction(self, private: bool = False):
        """The interaction a send posts through, or ``None`` when none still works.

        The view's own (a context's, for a view built with ``context=``) while
        its token works. Past that (a panel kept open by clicks, or resumed by
        Continue, sent again more than fifteen minutes after its command), the
        click on its message being handled, acknowledged as an update first
        when nothing answered it yet, else the newest interaction that reaches
        the message. Discord shows a private followup only to the person whose
        interaction posts it, so a ``private`` send takes only that person's.
        """
        own = self.interaction or getattr(self.context, "interaction", None)
        # The clock is read after each expiry, which reads it itself.
        if _token_expiry(own) > time.monotonic():
            return own
        person = getattr(getattr(own, "user", None), "id", None)

        def usable(interaction) -> bool:
            if _token_expiry(interaction) <= time.monotonic():
                return False
            return not private or getattr(getattr(interaction, "user", None), "id", None) == person

        click = _CURRENT_INTERACTION.get()
        if self._acts_on_message(click) and usable(click):
            await self.safe_defer(click)
            self._adopt_handle(click)
            return click
        self._adopt_answered_clicks()
        handle = self._live_handle()
        return handle if handle is not None and usable(handle) else None

    # // ==================( Refresh Handoff )================== // #

    @property
    def _refresh_handoff(self) -> Optional[bool]:
        """Effective refresh-handoff policy for this view.

        ``auto_continue_button`` is the author's declaration and the
        library never assigns to it; an explicit ``True``/``False``
        (including a ``set_class_attribute`` pin applied after send)
        always wins. ``None`` falls through to
        ``_refresh_handoff_resolved``, the library's own resolution:
        derived from ``timeout`` at each ephemeral send, inherited from
        the immediate source on push/pop. ``None`` from this property
        means nothing has resolved the policy yet.
        """
        declared = self.auto_continue_button
        if declared is not None:
            return declared
        return self._refresh_handoff_resolved

    def build_continue_button(self) -> StatefulButton:
        """Build the Continue button shown when an ephemeral session is about to expire.

        Override to customize beyond the ``continue_button_*`` class
        attributes (row placement, a custom ``custom_id``). Start from
        ``super().build_continue_button()`` or keep the callback: the button
        must still call the handoff, since clicking it is what resumes the
        panel. May be sync or async. Return
        the button itself, not a row: a V2 view wraps it in one. A button
        that cannot be built or placed is logged, and the panel stays as it
        was instead of arming.

        A button with no ``custom_id`` of its own gets one naming the view's
        class, so a click after the view is gone (a restart) is still
        answered with ``session_ended_message``. A ``custom_id`` given here
        is kept, and such a click is left to the bot.
        """
        return StatefulButton(
            label=self.continue_button_label,
            style=self.continue_button_style,
            emoji=self.continue_button_emoji,
            callback=self._resume_on_continue,
        )

    build_refresh_button = renamed_from("build_continue_button", since="4.3.0")

    def _install_continue_button(self, button: StatefulButton) -> None:
        """Install the Continue button into the cleared view.

        V1 adds it directly; the V2 mixin overrides this to wrap it in an ActionRow.
        """
        self.add_item(button)

    def _disarm(self) -> None:
        """Put back the panel the arming replaced, its controls enabled again.

        A send of an armed view posts a message with a token of its own, so
        the Continue button describes the message it leaves. :meth:`_rearm`
        undoes this when the send fails.
        """
        if not self._continue_armed:
            return
        self._put_children(self._armed_from)
        for item in self._armed_disabled:
            item.disabled = False
        self._continue_armed = False

    def _rearm(self) -> None:
        """Put the armed panel back after a send that did not go out."""
        self._put_children(self._armed_children)
        for item in self._armed_disabled:
            item.disabled = True
        self._continue_armed = True

    def _acts_before_token_ends(self) -> bool:
        """Whether the view has something to do shortly before its newest token expires.

        A view whose refresh handoff is engaged, or not resolved yet, arms the
        Continue button then. One that declines it and has a timeout is timed
        out then if its own timeout would come later (see
        :meth:`_time_out_before_token_ends`). ``is False`` rather than falsy,
        because an unresolved ``None`` keeps the timer running.
        """
        return self._refresh_handoff is not False or bool(self.timeout)

    def _schedule_continue_button(self) -> None:
        """Wait for ``_ephemeral_arm_deadline``, ``continue_warning_seconds`` before the newest token ends.

        An ephemeral message is reached only through an interaction token,
        each good for 15 minutes (900 s): the send's, then each later click
        answered with an update (:meth:`_adopt_handle`). Each one adopted moves
        the deadline, so a panel in use never arms. Navigation carries the
        deadline, so a re-schedule after a failed-navigation rollback waits only
        the time left.

        Scheduling is a plain call and the wait a loop callback, so no task
        waits for the deadline: one still pending when a program ends is
        reported as destroyed, while a pending callback goes with the loop.

        What the timer does is decided when it fires (:meth:`_arm_when_due`),
        since the view can finish, lose its message, be sent publicly, have
        its handoff policy pinned, or take a newer deadline meanwhile.
        """
        if not self._acts_before_token_ends():
            return
        deadline = self._ephemeral_arm_deadline
        if deadline is None:
            # Every scheduler stamps or requires a deadline before this
            # runs; reaching here without one means a direct call with
            # nothing to arm against.
            return
        delay = max(1, deadline - time.monotonic())
        # One timer per view: an earlier one waits for a deadline a re-send
        # replaced, or for this same one.
        self.task_manager._cancel_timers(self.id)
        self.task_manager._call_later(self.id, delay, self._arm_when_due, deadline)

    def _arm_when_due(self, deadline: float) -> None:
        """At the deadline, arm the Continue button, or time a declining view out, as still owed.

        A click in flight that answered the message with an update moves the
        deadline first, and one not answered yet is waited for while it still
        can be, so a panel in use is not armed or timed out under its click.
        """
        self._adopt_answered_clicks()
        if self._token_deadline_current(deadline) and self._wait_for_answer(deadline):
            return
        if self._nothing_to_continue() and self._handoff_still_owed(deadline):
            # Closes with no edit, so the card stays readable where a Continue
            # button would take its place.
            if not self._stand_down_while_away():
                self._dispatch_timeout()
        elif self._handoff_still_owed(deadline):
            self.task_manager.create_task(self.id, self._arm_at_deadline(deadline))
        elif self._token_deadline_current(deadline):
            self._time_out_before_token_ends()

    def _nothing_to_continue(self) -> bool:
        """Whether the panel is a finished card, which a Continue button would only cover.

        ``DisplayLayoutView`` answers for a card with no controls. Any
        other view may still redraw from the store, which needs a new token.
        """
        return False

    def _wait_for_answer(self, deadline: float) -> bool:
        """Put the deadline's decision off while a click in flight can still answer; True when put off."""
        due = self._unanswered_click_due()
        if due is None:
            return False
        delay = due - time.monotonic() + _ANSWER_GRACE_SECONDS
        self.task_manager._cancel_timers(self.id)
        self.task_manager._call_later(self.id, delay, self._arm_when_due, deadline)
        return True

    def _time_out_before_token_ends(self) -> None:
        """Time out now a view whose own timeout would come after its newest token ends.

        No edit reaches an ephemeral message once its tokens have expired, so
        a timeout then would leave its controls on screen answering nothing.
        Timed out ``continue_warning_seconds`` before the newest token ends,
        the freeze still lands. A view whose timeout comes sooner is left to
        it.
        """
        if not self.timeout or self._stand_down_while_away():
            return
        due = self._timeout_due()
        if due is not None and due <= time.monotonic():
            return
        self._dispatch_timeout()

    def _token_renewed(self) -> None:
        """Wait for the deadline of the token that reaches the message now.

        Called when a click's token is adopted. An armed view keeps its
        Continue button, and a send still running stamps its own deadline.
        """
        if not self._ephemeral or self._continue_armed or self.is_finished():
            return
        if self._ephemeral_arm_deadline is None:
            return
        self._ephemeral_arm_deadline = self._token_expires - self.continue_warning_seconds
        self._schedule_continue_button()

    async def _arm_at_deadline(self, deadline: float) -> None:
        async with self._within_reload_turn("arming the Continue button"):
            # Checked again with the turn held: a send of this instance, or a
            # push or pop from it, can start while the arming waits for it.
            if self._stand_down_while_away() or not self._handoff_still_owed(deadline):
                return
            await self._arm_continue_button()

    def _stand_down_while_away(self) -> bool:
        """Leave the arming to a rollback while a push or pop from this view is in flight.

        Arming then would edit the message the navigation is about to hand
        over. A navigation that lands cancels this timer and schedules the
        destination's; one that rolls back arms here.
        """
        if self._away_for_navigation:
            self._arm_after_rollback = True
            return True
        return False

    def _token_deadline_current(self, deadline: float) -> bool:
        """Whether the timer that waited for ``deadline`` still describes this view."""
        if self.is_finished() or self._continue_armed or not self._message:
            return False
        if not self._ephemeral:
            # A same-instance public re-send flips this; arming would put the
            # Continue button over a live public panel.
            return False
        # Deadline equality stands in for timer identity: every send clears or
        # restamps it, an adopted click moves it, and navigation carries it
        # unchanged. Acting on a stale one would arm a panel in use.
        return self._ephemeral_arm_deadline == deadline

    def _handoff_still_owed(self, deadline: float) -> bool:
        """Whether the timer that waited for ``deadline`` still owes this view its Continue button."""
        # set_class_attribute can pin the policy off, or a second ephemeral
        # send can re-derive it against a shorter timeout.
        return self._token_deadline_current(deadline) and self._refresh_handoff is not False

    async def _arm_continue_button(self) -> None:
        """Replace the view's components with the Continue button.

        A V1 message keeps its embed, which the arming edit does not touch.

        Best-effort: any error during the swap is logged and swallowed. The
        worst case is that the user sees the original (now-stale) view until
        their client times it out, as happens to a view with the handoff off.

        If Discord rejects the button's emoji (error 50035), retries once
        without the emoji so a bad user-supplied ``continue_button_emoji``
        does not silently break the handoff.

        Runs under the view's reload turn. A reload or load already running
        finishes first; one queued behind the arming finds the view armed
        and leaves the button in place. Otherwise an ``on_load`` in flight
        rebuilds the tree over the button, and the armed flag then drops
        every notification that could put it back.
        """
        async with self._within_reload_turn("arming the Continue button"):
            await self._arm_continue_button_in_turn()

    def _warn_continue_button_failed(self) -> None:
        logger.error(
            f"build_continue_button() failed in {type(self).__name__}; "
            f"the Continue button is not armed",
            exc_info=True,
        )

    async def _arm_continue_button_in_turn(self) -> None:
        """Body of :meth:`_arm_continue_button`, run under the reload turn."""
        if self._continue_armed:
            return
        deadline = self._ephemeral_arm_deadline
        try:
            button = await await_maybe(self.build_continue_button())
        except Exception:
            self._warn_continue_button_failed()
            return
        # Only an id naming the class lets a click be answered once the view
        # is gone. An id the button was given is left as it is.
        if isinstance(button, discord.ui.Button) and not button._provided_custom_id:
            button.custom_id = _continue_id(type(self))
        # The one control an armed panel shows, so a refusal of its only person
        # would leave them nothing to click (_AccessMixin.is_way_out).
        button._cascadeui_way_out = True
        # An edit already on its way would land over the button, and an armed
        # view renders nothing that could put it back. The wait gives up at half
        # the token's remaining life and arms anyway, so a stuck edit cannot
        # keep the button off until the token is gone.
        now = time.monotonic()
        expires = (now if deadline is None else deadline) + self.continue_warning_seconds
        await self._wait_for_own_edits(
            "Arming the Continue button on",
            timeout=max(0.0, (expires - now) / 2),
            until_idle=True,
        )
        # The timer's checks held when it called this, and the build and the
        # wait above are awaits: an exit() meanwhile would otherwise be frozen
        # over a Continue button, and a re-send would be armed early. A close
        # that can still be undone arms the button when it is.
        if self._closed():
            self._arm_after_close = not self.is_finished()
            return
        # A click that arrived during the wait may have answered with an update,
        # which moves the deadline, or may still answer.
        self._adopt_answered_clicks()
        if deadline is not None and (
            not self._handoff_still_owed(deadline) or self._wait_for_answer(deadline)
        ):
            return
        # The swapped tree is checked before the flag is set, with nothing
        # awaited from the wait to here: once armed, the view drops every
        # notification, so a button that fails here would leave a frozen
        # panel with no Continue button on it.
        previous = list(self.children)
        # The panel's controls are disabled as they leave the tree: a click
        # on one can still arrive while the arming edit is on its way, and an
        # armed view renders nothing for it, so it is dropped as a click on a
        # disabled control instead of running.
        disabled = []
        self._disable_items(self, changed=disabled)
        try:
            self.clear_items()
            self._install_continue_button(button)
            self._check_placement()
        except Exception:
            for item in disabled:
                item.disabled = False
            self._put_children(previous)
            self._warn_continue_button_failed()
            return
        self._armed_disabled = disabled
        self._armed_from = previous
        self._armed_children = list(self.children)
        self._continue_armed = True
        try:
            # The cooldown is cleared: an armed view has no background renders
            # left to pace, and the token expires continue_warning_seconds from
            # here. The rate-limit window is not. A 429 queues this edit for the
            # boundary, and that deferred render ships the tree as it is, button
            # included.
            self._cooldown_not_before = 0.0
            await self.refresh()
            if self.refresh_degraded:
                # Once armed, nothing else can put the button on screen. A
                # transport failure carries no retry-after, so the retry runs on
                # a short fixed window of its own, not the rate-limit one.
                self._queue_deferred_refresh(_ARMING_RETRY_SECONDS)
        except discord.NotFound:
            pass
        except discord.HTTPException as e:
            if e.code == 50035 and "emoji" in str(e).lower():
                logger.warning(
                    f"Continue button emoji rejected by Discord "
                    f"({self.continue_button_emoji!r}); retrying without emoji"
                )
                try:
                    # The button on screen is the one Discord refused, so it
                    # loses its emoji in place.
                    button.emoji = None
                    await self.refresh()
                except Exception as retry_err:
                    logger.warning(f"Continue button retry failed: {retry_err}")
            elif e.status >= 500:
                self._retry_arming(e)
            else:
                # By the T+810s arming point the webhook token is at or near
                # the 900s cliff, so an arming-edit failure is the expected
                # terminal state of an ephemeral view, not an error. DEBUG.
                logger.debug(f"Could not arm the Continue button: {e}")
        except Exception:
            logger.warning(
                f"Could not arm the Continue button in {type(self).__name__}",
                exc_info=True,
            )

    def _retry_arming(self, error: discord.HTTPException) -> None:
        """Queue the arming edit again after a server error.

        discord.py has already retried the 5xx itself by then, and the token
        can still carry an edit, so the arming tries again as it does after a
        transport drop. Callers pass only a 5xx; past the cliff the edit
        answers 401, which ends the chain.
        """
        logger.debug(f"Arming edit hit a server error in {type(self).__name__}; retrying: {error}")
        self._queue_deferred_refresh(_ARMING_RETRY_SECONDS)

    # // ==================( Continue )================== // #

    async def _resume_on_continue(self, interaction: Interaction) -> None:
        """Resume the panel under the Continue click: the Continue button's callback.

        The same view takes its panel back on the same message. The panel the
        arming replaced is put back, ``on_load()`` runs, and the state render
        answers the click, whose token edits the message for fifteen minutes
        more. State changes made while the button showed appear, and the view
        keeps its navigation, session, participants, and attached views.

        When the resume does not land (``on_load()`` or the render raises, or
        no token still reaches the message), the Continue button stays and
        :meth:`on_continue_failure` runs. A raise after the render landed is the
        callback's own error and reaches :meth:`on_error`, since the panel
        resumed. A click that arrives after the panel resumed comes from a
        screen still showing the button, and is answered with the panel.
        """
        if not self._continue_armed:
            self._log_dropped_click(
                (interaction.data or {}).get("custom_id"), "the panel has already resumed"
            )
            if (
                not self._closed()
                and self.serialize_interactions
                and not interaction.response.is_done()
            ):
                try:
                    await self._redraw_for_click(interaction)
                except Exception:
                    logger.warning(
                        f"Could not answer a Continue click on {type(self).__name__} with "
                        f"its panel",
                        exc_info=True,
                    )
            return
        self._disarm()
        asked = self._render_seq
        # Bound so the render answers the click in one request, whatever
        # button the Continue was built from.
        token = _CURRENT_INTERACTION.set(interaction)
        failed, error = False, None
        try:
            if await self.load() and await self._render_from_state():
                # A state render that edited nothing (an override that renders
                # only some changes) leaves the button on screen.
                outcome = await self.refresh()
                # No token reached the message: the click's answer failed, and
                # the older tokens have expired.
                failed = outcome is RenderOutcome.NO_MESSAGE and self._message is not None
        except Exception as e:
            failed, error = True, e
        finally:
            if _destroyed():
                raise
            _reset_var(_CURRENT_INTERACTION, token)
        if not failed or self._closed():
            return
        if error is not None and self._superseded_at["tree"] > asked:
            # The render answered the click with the panel before the raise.
            raise error
        name = type(self).__name__
        if error is None:
            logger.warning(
                f"Continue on {name} could not resume its panel: no interaction token still "
                f"edits its message. The Continue button stays."
            )
        else:
            logger.error(
                f"Continue on {name} could not resume its panel "
                f"({type(error).__name__}: {error}); the Continue button stays.",
                exc_info=error,
            )
        self._rearm()
        await self._answer_with_hook(
            self.on_continue_failure,
            interaction,
            error,
            item=next((c for c in self.walk_children() if isinstance(c, discord.ui.Button)), None),
        )

    async def on_continue_failure(
        self, interaction: Interaction, error: Exception | None = None
    ) -> None:
        """Called when the Continue button cannot resume the panel.

        ``error`` is what stopped the resume (``on_load()`` or the render
        raising, Discord refusing the edit), or ``None`` when no token still
        reaches the message. The Continue button stays on screen, so the
        person can click it again. A raise after the redraw reached the
        message goes to ``on_error()``. The default replies privately with
        ``continue_failure_message``, or sends nothing when it is ``None``.
        Override for a localized reply or logging. May be ``async def`` or
        plain ``def``; a raise goes to :meth:`on_error`, whose reply the
        person gets instead.
        """
        await _reply_privately(
            interaction,
            self.continue_failure_message,
            what="Continue failure reply",
            owner=type(self).__name__,
            send=self.respond,
            log=logger,
        )

    on_reopen_failure = renamed_from("on_continue_failure", since="4.3.0")

    async def on_session_ended(self, interaction: Interaction) -> None:
        """Called when a user reaches this view's session after it ended.

        That is a modal submitted after the view closed, or a Yes on a
        ``with_confirmation`` prompt opened from it. The default sends
        ``session_ended_message`` as an ephemeral, or nothing when it is
        ``None``. While the class keeps that message's default, a modal whose
        callback ran tells the user "This panel had already closed when you
        sent your answer." instead. Override for a localized reply, an embed,
        or logging. May be ``async def`` or plain ``def``; a raise goes to
        :meth:`on_error`, whose reply the person gets instead.

        A Continue button clicked after its view is gone runs no hook, since
        no view is left to run it on: the button turns grey, and
        ``session_ended_message`` goes out only while the class keeps this
        default.
        """
        message = self.session_ended_message
        if message == _SESSION_ENDED and _ANSWER_HANDLED.get():
            message = _CLOSED_BEFORE_ANSWER
        await _reply_privately(
            interaction,
            message,
            what="session ended reply",
            owner=type(self).__name__,
            send=self.respond,
            log=logger,
        )
