# // ========================================( Modules )======================================== // #


import asyncio
import contextlib
import inspect
import logging
import time
from typing import Any, Callable, Optional, Tuple

import aiohttp
import discord
from discord import Interaction

from ..exceptions import InstanceLimitError
from ..utils.hooks import await_maybe
from ..utils.identity import _drop
from ..utils.responses import (
    DISCORD_CALL_ERRORS,
    _answer_owed_pick,
    _delete_loading,
    _note_reply,
    _replying,
    _rewind_files,
    _take_down_loading,
    _token_expiry,
    ack_backstop,
    describe_discord_error,
    ship_stalled_renders,
)
from ..utils.tasks import _bounded_wait, _destroyed, _is_own_task, _teardown_scope
from ._common import (
    _CANCEL_HOLD_SECONDS,
    _CLOSE_RESUME_TASK_OWNER,
    _MESSAGE_FREEZE,
    _UNRESOLVED_REFERENCE_OUTCOME,
    _HeldCancel,
)
from ._screen import _ScreenStatus

logger = logging.getLogger(__name__)

# A read-back that fails at the send is tried again after each of these waits,
# all well inside the 15 minutes Discord honours the reply's token for.
_REFETCH_DELAYS = (5.0, 30.0, 120.0, 300.0)
_REFETCH_SECONDS = 30.0
_REFETCH_TASK_OWNER = "view_refetch"
# Missing access repeats on every send to the same place (a user-installed
# app reads no channel), so a refused read-back warns once per view class.
_REFUSED_READ_BACK_WARNED: set = set()
# A send whose visibility differs from the defer before it repeats on every use
# of the same command, so it warns once per view class.
_VISIBILITY_MISMATCH_WARNED: set = set()


async def _refetch_later(posted: Any, error: BaseException, store: Any, name: str) -> None:
    """Read ``posted`` back through its channel for the views still holding it.

    A view on a message Discord returned for an interaction edits through
    that interaction's token, which expires after 15 minutes; the copy read
    through the channel edits for as long as the message exists. The views
    are found by message, so a push or pop that hands ``posted`` on keeps
    the retry going for the view it lands on.
    """

    def holders() -> list:
        return [view for view in store._views_showing([posted.id]) if view._message is posted]

    # Missing access stands until the bot's permissions change, so a refusal is
    # reported at once rather than asked again.
    for delay in () if isinstance(error, discord.Forbidden) else _REFETCH_DELAYS:
        await asyncio.sleep(delay)
        if not holders():
            return
        try:
            fetched = await _bounded_wait(
                posted.channel.fetch_message(posted.id), timeout=_REFETCH_SECONDS
            )
        except discord.NotFound:
            return
        except discord.Forbidden as e:
            error = e
            break
        except DISCORD_CALL_ERRORS as e:
            error = e
            continue
        for view in holders():
            view._message = fetched
        return
    message = (
        f"{name} could not read its message back through the channel "
        f"({describe_discord_error(error)}); edits made outside a click fail once the "
        f"reply's 15-minute token expires, while a click's own redraw keeps working."
    )
    if isinstance(error, discord.Forbidden):
        if name in _REFUSED_READ_BACK_WARNED:
            logger.debug(message)
            return
        _REFUSED_READ_BACK_WARNED.add(name)
        message += f" Later refusals for {name} are logged at DEBUG."
    logger.warning(message)


async def _hold_cancel(awaitable: Any, cut: _HeldCancel) -> Any:
    """Await ``awaitable``, holding a cancel landing in it in ``cut`` instead of raising it.

    A send runs the steps after its message was posted this way and raises
    the cancel once they are done. Once the hold has run out, no further step
    starts.
    """
    if cut.expired:
        # Also reached when a step swallowed the cancel the hold ran out on.
        if inspect.iscoroutine(awaitable):
            awaitable.close()
        raise asyncio.CancelledError()
    try:
        return await awaitable
    except asyncio.CancelledError:
        cut.hold()
        return None


def _given_fields(send_kwargs: dict) -> dict:
    """What a V1 send was given for the message's own fields, ``embed`` read as ``embeds``."""
    given = {}
    if send_kwargs.get("content") is not None:
        given["content"] = send_kwargs["content"]
    if send_kwargs.get("embed") is not None:
        given["embeds"] = [send_kwargs["embed"]]
    elif send_kwargs.get("embeds") is not None:
        given["embeds"] = list(send_kwargs["embeds"])
    return given


def _fill_send_fields(send_kwargs: dict, body: dict) -> dict:
    """Add the fields of a V1 view's own ``body`` that the send leaves out; return those added.

    The caller's ``content`` takes the place of the body's, and the caller's
    ``embed`` or ``embeds`` the body's embeds (the two name one field), so text
    passed to ``send()`` shows above the view's embed, as discord.py sends both.
    """
    given = send_kwargs.keys()
    added = {}
    for key, value in body.items():
        if key == "content" and "content" not in given:
            added[key] = value
        elif key in ("embed", "embeds") and not {"embed", "embeds"} & given:
            added[key] = value
    send_kwargs.update(added)
    return added


async def _preload_nav_embed(self, send_kwargs: dict) -> None:
    """The ``_preload_send_content`` of the V1 form, wizard, and tab views.

    Sends the view's own render as the first message's embed. Each keeps its
    content in the embed, so the first message would otherwise ship the
    controls over an empty body; the wizard's step builders and the tab
    builders are async, so theirs cannot render in ``__init__``. The embed is
    the one ``_nav_edit_kwargs`` supplies on a ``pop``. An ``embed`` or
    ``embeds`` passed to ``send()`` wins; ``content`` shows above the embed.
    """
    self._match_controls()
    if {"embed", "embeds"} & send_kwargs.keys():
        return
    body = await self._nav_edit_kwargs()
    shown = {key: body[key] for key in ("embed", "embeds") if body.get(key) is not None}
    if shown.get("embeds") == []:
        # A new message has no embed to clear.
        del shown["embeds"]
    _fill_send_fields(send_kwargs, shown)


# // ========================================( Mixin )======================================== // #


class _SendingMixin:
    """The send pipeline for stateful views.

    Holds ``send()``'s stages, from the checks before the post to the steps
    after Discord accepted it, the rollback when a stage fails, and what a
    view sent again does with the message it leaves.
    """

    # Attributes a send resets before its post that describe the message the
    # view is on; a failed re-send of a live view puts them back. Each class
    # lists its own, and the send reads every class's (_send_record_names).
    _send_records: tuple = ("_sent_fields",)

    @classmethod
    def _send_record_names(cls) -> set:
        """Every _send_records name the class and its bases declare."""
        return {name for klass in cls.__mro__ for name in vars(klass).get("_send_records", ())}

    # // ==================( Send Pipeline )================== // #

    async def _send_pipeline(self, send_kwargs, *, ephemeral=False):
        """Shared send pipeline for V1 and V2 views.

        Handles instance enforcement, state registration, participant
        claiming, ephemeral timeout clamping, Discord delivery (via
        context or interaction), message re-fetch for token-free editing,
        cleanup listener installation, ephemeral refresh scheduling,
        and parent auto-attach. Rolls back all state on failure at
        every stage.

        Args:
            send_kwargs: Dict of keyword arguments for the Discord send
                call. Must include ``view=self``. Both versions may add
                ``file`` / ``files`` / ``allowed_mentions``; V1 also adds
                ``content`` / ``embed`` / ``embeds``, which V2 has no
                parameters for.
            ephemeral: Whether the message should be ephemeral. A command
                invoked by prefix has no interaction to reply through, so
                its send goes out public, as discord.py posts it.

        Returns:
            The sent ``discord.Message``, or ``None`` when the send put no
            live view on a new message: a policy gate blocked it (a view sent
            again stays live on the message it was on), or the view was
            closed or stopped while it was being sent. One closed or stopped
            before it had loaded posts nothing; later, the close is carried
            out on the posted message, frozen or deleted as it asked, and a
            stopped view is frozen as a timeout leaves it.

        Raises:
            RuntimeError: The view has closed, is closing, or is already being
                sent, or the call comes from inside a push or pop the view
                takes part in.
            asyncio.CancelledError: The send was cancelled. Before Discord
                accepted the message, the send is rolled back; after, the
                step the cancel lands in is cut and the steps after it still
                run (registering and attaching the view, closing the message
                a re-send left) for at most five seconds, then it is raised.
                A cut close of the message a re-send left finishes on its own.
                A close requested during the send goes on after it returns.
        """
        self._adopt_running_loop()
        # discord.py posts an ephemeral send through a prefix-invoked command
        # publicly, so the panel is a public one and takes no Continue button.
        if (
            ephemeral
            and hasattr(self.context, "send")
            and hasattr(self.context, "interaction")
            and self.context.interaction is None
        ):
            ephemeral = False
        # The interaction's 3 seconds have been running at least since this
        # call, so every backstop the send arms counts from here.
        began = asyncio.get_running_loop().time()
        # A push or pop hands the view's message to another view, which would
        # leave this send posting a view already torn down.
        while True:
            await self._wait_out_navigation("send()")
            if self._navigation_in_flight() is None:
                break
        self._refuse_send()
        self._lifecycle_task = asyncio.current_task()
        self._lifecycle_sending = True
        self._lifecycle_idle.clear()
        # Its bound covers the close a cancelled send still carries out.
        cut = _HeldCancel()
        try:
            try:
                message = await self._run_send(
                    send_kwargs, ephemeral=ephemeral, cut=cut, began=began
                )
                if message is None and self._thinking_on is not None:
                    # A private reply took a public one down already, on record.
                    if ephemeral:
                        await _delete_loading(self._thinking_on, private=True)
                    else:
                        await _take_down_loading(self._thinking_on)
            except GeneratorExit:
                raise
            except BaseException:
                self._close_if_stopped()
                if cut.expired and self._close_request is not None:
                    # The hold on the cancel ran out: a close recorded during
                    # the send carries on in a task of its own, which takes
                    # the view's turn once this send lets go of it.
                    request, self._close_request = self._close_request, None
                    self._resume_close(*request)
                else:
                    await self._close_after_send(raising=True)
                raise
            self._close_if_stopped()
            await self._close_after_send()
            # A close that failed leaves the view live on the posted message.
            return None if self._torn_down() else message
        finally:
            if _destroyed():
                raise
            if cut.expired:
                logger.warning(
                    f"{type(self).__name__}.send() was cancelled after Discord accepted its "
                    f"message and did not finish within {_CANCEL_HOLD_SECONDS:g}s; the steps "
                    f"still running were cut, so the view may be unregistered or unattached, "
                    f"or the message it was sent from left as it was."
                )
            cut.release()
            self._release_lifecycle_turn()
            # A send that ended without posting released no turn after a
            # render was deferred during it, so the message the view stays on
            # gets that render now.
            self._replay_if_owed()

    async def _run_send(self, send_kwargs, *, ephemeral=False, cut: _HeldCancel, began: float):
        """The body of :meth:`_send_pipeline`, run while it holds the view.

        ``began`` is the loop time ``send()`` was called at.
        """
        # Diagnostics only, and cheap: the subclass __init__ has returned by
        # now, so allowed_users exists and the reserved-user_id question can
        # finally be answered. Never blocks the send.
        self._warn_if_locked_out()

        send_defer_task = None
        proceeding = False
        self._sending_task = asyncio.current_task()
        self._render_seq += 1
        self._send_start = self._render_seq
        # A view already live on a message is being sent again. A failed send
        # leaves it that way, putting back the per-send state reassigned below.
        live = (
            self._message is not None
            and not self.is_finished()
            and self.id in self.state_store._active_views
        )
        self._live_before_send = (
            (
                self._ephemeral,
                getattr(self, "_refresh_handoff_resolved", None),
                self._ephemeral_arm_deadline,
                self._continue_armed,
                {name: getattr(self, name) for name in self._send_record_names()},
            )
            if live
            else None
        )
        # What Stage 7 needs to close the message a successful send moves the
        # view off, taken now: what that message shows, before on_load()
        # rebuilds the tree (possibly for another viewer) and before an armed
        # view takes its panel back, and the view store, which a stop()
        # during the send detaches.
        left = (
            {
                "message": self._message,
                "ephemeral": self._ephemeral,
                "store": self._view_store(),
                "carried": self._registry_message_id,
                "shown": self._shown_components() if self._is_layout() else None,
            }
            if live
            else None
        )
        # The Continue button belongs to the message this send leaves; the new
        # one shows the view's own panel.
        self._disarm()
        # The command whose loading message this send's own defer puts up, taken
        # down again when the send posts nothing to replace it.
        self._thinking_on = None
        # Views attached before now outlive a send that is refused.
        self._attached_before_send = frozenset(map(id, self._attached_children))
        # A refresh handoff pending from an earlier send of this instance
        # describes that message, not the one this send creates, and its timer
        # checks the deadline it slept against. Stage 7 stamps a new one for an
        # ephemeral send.
        self._ephemeral_arm_deadline = None
        # -- Stage 0: pre-send gate --
        # on_pre_send() runs with the response slot still open, after
        # _prepare_send() (which binds a persistent view). The ack backstop
        # stands down on every exit from the pre-send stages, or it would
        # defer after send() had already returned None.
        try:
            try:
                await self._prepare_send()
                proceed = await await_maybe(self.on_pre_send(self.interaction))
            except GeneratorExit:
                raise
            except BaseException:
                # A raising or cancelled veto hook aborts the send as a False
                # does, and owes the same cleanup before the error goes on.
                await self._rollback_send()
                raise
            if not proceed:
                await self._rollback_send()
                return None

            # The slow stages ahead (on_load, instance limit, seed) run on the
            # 3s clock. Armed after the veto, whose open response slot it would
            # otherwise take, with what is left of the delay: on_bind and
            # on_pre_send spent the same seconds. A send from a click is covered
            # by the click's timer.
            if (
                self.auto_defer
                and self.interaction is not None
                and not self.interaction.response.is_done()
            ):
                send_defer_task = asyncio.create_task(self._send_defer_timer(ephemeral, began))

            # -- Stage 0a: async preload --
            # Under the reload turn, so another task's reload cannot run a
            # second on_load() beside it. Released before registration, where
            # code (a store.on() hook, seed_initial_state) may await a task that
            # reloads this view. The wait for the turn is the library's, so it is
            # acknowledged; the view's own on_load() is not.
            try:
                async with contextlib.AsyncExitStack() as loading:
                    async with self._acked_while(send_defer_task, ephemeral, began):
                        await loading.enter_async_context(self._reload_turn("send()"))
                    await self._run_on_load()
                self._validate_loaded_tree()
                self._restamp_held_rules()
            except GeneratorExit:
                raise
            except BaseException:
                await self._rollback_send()
                raise
            if self._close_request is not None or self.is_finished():
                # Closed or stopped while it loaded (its own on_load() can do
                # either). Nothing is registered or posted yet, and no other
                # view has been replaced for it, so the send stops here.
                await self._rollback_send()
                return None

            # -- Stage 1: instance enforcement --
            try:
                async with self._acked_while(send_defer_task, ephemeral, began):
                    await self._enforce_instance_limit()
            except InstanceLimitError as e:
                # In a finally: the default hook re-raises when it has neither
                # an interaction nor a context to answer on, and an override
                # may too.
                try:
                    await await_maybe(self.on_instance_limit(e))
                finally:
                    if _destroyed():
                        raise
                    await self._rollback_send()
                return None
            except GeneratorExit:
                raise
            except BaseException:
                # A cancellation while an older view is replaced for this one
                # (its on_replaced() or its exit()) leaves this view unsent.
                await self._rollback_send()
                raise

            # -- Stage 2+3: state registration and participant claiming --
            # One batch, so the registration (and a rollback's VIEW_DESTROYED)
            # reports as one notification; source_id renders this view inline.
            # The bot is wired first, so a close during the send releases the
            # view with the bot's others.
            bot = self._client()
            if bot is not None:
                self.state_store._install_message_cleanup(bot)
            try:
                async with self.state_store.batch(source_id=self.id):
                    try:
                        self.state_store._register_view(self)
                        await self._register_state()
                        # Before the seed hook, so a send a busy participant
                        # refuses has written nothing for a panel nobody sees.
                        claimed = (
                            not self.auto_register_participants
                            or await self._auto_register_participants()
                        )
                        # The seed hook fires after registration so the view exists
                        # in state, but inside the batch so any seeding dispatches
                        # join the same BATCH_COMPLETE notification. Subscribers see
                        # the seeded slot from frame one. Default is a no-op.
                        seeds = claimed and (
                            getattr(self.seed_initial_state, "__func__", None)
                            is not _SendingMixin.seed_initial_state
                        )
                        if seeds:
                            held = self.state_store._application_names()
                            await await_maybe(self.seed_initial_state(self.state_store.state))
                            # The hook was handed the state itself; a slot it
                            # changed in place is saved as a dispatch's would be,
                            # and one it removed is deleted.
                            self.state_store._note_writes_in_place(held)
                    except GeneratorExit:
                        raise
                    except BaseException:
                        # A raise or cancel here (a seed hook, a limit hook
                        # override) would leave a registered view with no
                        # message, locking its owner out under "reject". The
                        # rollback's dispatches join this batch.
                        await self._rollback_send()
                        raise
                    if not claimed:
                        await self._rollback_send()
                        return None
            except GeneratorExit:
                raise
            except BaseException:
                # A cancel in the batch's exit (a view_created hook awaiting)
                # leaves the same registered view. Running again after the
                # inner rollback lands a teardown a middleware refused once.
                await self._rollback_send()
                raise

            # -- Stage 4: ephemeral refresh-handoff resolution --
            # auto_continue_button=None derives from timeout at each
            # ephemeral send (900s is the token's life); the declaration itself
            # is never assigned. _ephemeral follows every send, so an instance
            # sent again publicly does not keep a stale True.
            self._ephemeral = ephemeral
            if ephemeral and self.auto_continue_button is None:
                self._refresh_handoff_resolved = self.timeout is None or self.timeout > 900
            proceeding = True
        finally:
            if _destroyed():
                raise
            # A send that proceeds keeps the backstop through the wait for the
            # delivery turn; _deliver_send stands it down just before posting.
            if not proceeding:
                self._stand_down(send_defer_task)
                self._stop_holding()

        # -- Stage 5 + 6: Discord send and message re-fetch --
        # Under the reload turn, so another task's reload cannot rebuild the
        # tree while it is serialized. Rollbacks release the turn first, since
        # their hooks may reload this view. A cancel once the message is posted
        # is held in ``cut`` until the rest of the send has run.
        declared_timeout = self.timeout
        delivered = False
        # What Discord posted, which a reply after a defer takes from the defer.
        posted = ephemeral
        turn = contextlib.AsyncExitStack()
        try:
            # After seed_initial_state, so a V1 pattern's first embed and a V2
            # view's first draw read the seeded state.
            async with self._acked_while(send_defer_task, ephemeral, began):
                await turn.enter_async_context(self._reload_turn("send()"))
                if await self._draw_if_empty():
                    self._restamp_held_rules()
                if not self._is_layout():
                    # Before the view's own content fills the fields it leaves out.
                    self._sent_fields = _given_fields(send_kwargs)
                with self._state_selection_watched():
                    await self._preload_send_content(send_kwargs)
                # Again on the tree the send posts: seed_initial_state() or the
                # first draw may have built it after the check above.
                self._validate_loaded_tree()
        except GeneratorExit:
            raise
        except BaseException:
            await turn.aclose()
            self._stand_down(send_defer_task)
            self._stop_holding()
            await self._rollback_send()
            raise
        async with turn:
            try:
                shipped_digest, posted_at, stalled = await self._deliver_send(
                    send_kwargs, ephemeral, send_defer_task, turn, cut=cut, left=left
                )
                delivered = True
                posted = self._ephemeral
            finally:
                if _destroyed():
                    raise
                if declared_timeout is None and (ephemeral or posted):
                    # discord.py replaces an ephemeral send's None with 900 s,
                    # going by the argument, even for a followup that then
                    # fails. A send that posted nothing leaves the view as it
                    # was, a public panel keeps None, and a view with the
                    # Continue handoff would end while its button still shows.
                    if not delivered or self._refresh_handoff or not posted:
                        # Only the value discord.py wrote: a timeout other
                        # code set meanwhile stays.
                        if self.timeout == 15 * 60.0:
                            self.timeout = None
                    elif self.timeout is None:
                        # A view that declines the handoff keeps the 900 s,
                        # which discord.py skips for a followup with nothing
                        # to click.
                        self.timeout = 15 * 60.0
                self._stand_down(send_defer_task)
                # Cleared before the turn is released, so the release replays
                # a render deferred during the send against the new message.
                self._stop_holding()

        # Everything below is bookkeeping against a message Discord has
        # already accepted, so a failure must not surface as a failed send:
        # a caller that retries on that answer posts a second copy. Each step
        # logs its own failure and the next still runs.
        try:
            # The render-hash baseline: the tree as it was serialized for the
            # send. For a V1 send with embed kwargs the embed is outside the
            # digest, which refresh() only trusts when it is passed no kwargs.
            self._note_edit(_ScreenStatus.LANDED, posted_at, digest=shipped_digest)
            self._note_landed()

            await self._post_send_step(
                "recording its message in the state store",
                lambda: self._update_message_state(self._message),
                cut,
            )

            if stalled:
                # The pick's answer stalled before the post went out; it goes
                # out again through the picked view's message.
                await self._post_send_step(
                    "sending again the render that answered a select pick",
                    lambda: ship_stalled_renders(stalled),
                    cut,
                )

            # -- Stage 7: ephemeral refresh + parent attach --
            if posted:
                # Stamped for every ephemeral send; what it owes is decided when the
                # timer fires (_arm_when_due). Counted from the interaction, so a slow
                # load before the post does not move it past the token's end.
                self._ephemeral_arm_deadline = max(
                    time.monotonic() + 1, self._token_expires - self.continue_warning_seconds
                )
                # A view stopped meanwhile (its bot closed, or a stop() it is
                # frozen for) has no panel to hand on.
                if not self.is_finished():
                    await self._post_send_step(
                        "starting the Continue button's timer",
                        self._schedule_continue_button,
                        cut,
                    )

            if self._pending_parent is not None:
                parent = self._pending_parent._last_successor()
                self._pending_parent = None
                if parent._closed() or parent._torn_down():
                    # The parent closed while this view was being sent, and
                    # its cleanup, which closes its children, has run.
                    await self._post_send_step(
                        "closing it after its parent closed",
                        lambda: self.exit(delete_message=True),
                        cut,
                    )
                else:
                    await self._post_send_step(
                        "attaching it to its parent",
                        lambda: parent.attach_child(self),
                        cut,
                    )

            # No message: a render during the send found the new one deleted.
            if self._message is not None and self._close_request is None and not self.is_finished():
                await self._post_send_step(
                    "finishing the send", lambda: self._after_send(self._message), cut
                )
                if left is not None:
                    await self._post_send_step(
                        "moving the registrations it carries",
                        lambda: self._move_carried_registrations(left["carried"], self._message),
                        cut,
                    )

            # After the registration, so closing the message left cannot hold
            # it up: a persistent panel's row moves to the new message first.
            if left is not None:
                await self._post_send_step(
                    "closing the message it left", lambda: self._leave_message(**left), cut
                )
        finally:
            if _destroyed():
                raise
            if left is not None:
                # Whatever cut the steps above short, the message the view
                # left stops acting for it.
                self._let_go_of_message(left["message"], left["store"])

        if cut:
            # The message is live and the rest of the send has run: the cancel
            # that landed after the post goes through now.
            raise asyncio.CancelledError()
        return self._message

    async def _prepare_send(self) -> None:
        """Get the view ready to send, first thing inside the send.

        Runs while the send holds the view, so a close meanwhile is carried
        out by the send. The default does nothing; a persistent view binds its
        runtime dependencies here.
        """

    async def on_pre_send(self, interaction: Optional[Interaction]) -> bool:
        """Pre-send veto hook -- gate the send before any work happens.

        Override to run a permission or data check (a database lookup, a
        cooldown, an entitlement gate) and decide whether the view should be
        sent at all. Return ``True`` to proceed (the default) or ``False`` to
        abort. An abort is clean: no Discord message ships and no state is
        registered, so a vetoed send leaves zero side effects.

        It runs first in the send pipeline (before :meth:`on_load`,
        placement validation, instance enforcement, and the Discord call),
        so a veto skips all of that cost. The interaction's response slot is
        still open here, so an override can :meth:`respond` to explain the
        veto, and, when the send proceeds, the slot stays available for the
        actual delivery (no forced ``defer``).

        The slot-open guarantee assumes the hook completes within the ack
        budget. When ``send()`` runs inside a component callback and the hook
        itself takes longer than ``auto_defer_delay``, the auto-defer timer
        acks first and the send falls back to a followup -- still correct,
        just one round-trip slower. A fast check (a cache read, an
        in-memory lookup) preserves the single-round-trip path.

        ``interaction`` is the interaction that triggered the send, or
        ``None`` for a channel or context send (a prefix command). An
        override that needs the interaction guards for ``None``.
        """
        return True

    async def seed_initial_state(self, state):
        """Initialize per-view state slots before the first subscriber notification.

        Called once during :meth:`send`, inside the registration batch, after
        the view is registered and its participants claimed, and before the
        batch's BATCH_COMPLETE notification fires. Subclasses override this to
        dispatch actions or write to ``state["application"]`` so subscribers
        see the seeded state from frame one instead of an empty slot followed
        by a separate seeding dispatch.

        The hook receives the live store state dict. Any dispatches issued
        from inside join the surrounding batch, so the seed work and the
        view's own SESSION_CREATED / VIEW_CREATED collapse into a single
        notification cycle. A saved slot the hook changes in place on
        ``state`` is saved once it returns, as a dispatch's change is.

        Default is a no-op. Args:
            state: The current application state dict.
        """
        return

    def _restamp_held_rules(self) -> None:
        """Re-take a held render's mention digest from the tree the send will post.

        Called after anything during the send rebuilds the tree (``on_load()``,
        the first draw), so a render held before the rebuild compares against
        what is posted.
        """
        held = self._held_mention_rules
        if held is not None:
            self._held_mention_rules = (held[0], held[1], self._shown_digest())

    async def _preload_send_content(self, send_kwargs: dict) -> None:
        """Add the first message's content to ``send_kwargs``, in place.

        Runs at the head of the send's delivery, after ``seed_initial_state``
        and under the turn and rollback that cover the HTTP send, so a V1
        pattern's first embed reads seeded state and a failure rolls the send
        back. The default adds nothing; a V2 view's tree is its content.
        """

    async def _deliver_send(
        self,
        send_kwargs,
        ephemeral,
        ack_timer: Optional[asyncio.Task],
        turn: contextlib.AsyncExitStack,
        *,
        cut: _HeldCancel,
        left: Optional[dict] = None,
    ) -> Tuple[Optional[int], int, Optional[dict]]:
        """Stages 5 and 6 of :meth:`_send_pipeline`: validate, send, re-fetch.

        Returns the digest of the tree as it was serialized, which becomes
        the render baseline, the render number the post took, and the renders
        that answered a select pick and stalled, for Stage 7 to send again.
        Rolls the send back and re-raises on failure, releasing ``turn`` (the
        reload turn the send holds) before the rollback. ``ack_timer`` is the send-scoped ack backstop, stood down
        immediately before the HTTP call with no await between them. Once the
        message is posted, a cancel is held in ``cut`` for the caller to
        raise after the rest of the send, not raised here. ``left`` is what
        Stage 7 closes the message the send moves off with; the token that
        reaches that message is read again once the post's own is chosen.
        """
        # -- Stage 5: Discord send --
        # The files this send carries, closed by the rollback when discord.py
        # refuses the payload before its own ``finally`` would. Bound before
        # the try, whose handler reads it; filled inside it, since filling can
        # raise (one File passed as files=) and the rollback must still run.
        files_to_close: list = []

        class_name = type(self).__name__
        stalled = None
        through = None
        try:
            if self.interaction and not (self.context and hasattr(self.context, "send")):
                # A pick this send answers shows in its view's dropdown until
                # that view's render answers it; the post then goes as a
                # followup. First, so the render it runs comes before the
                # checks and the baseline below.
                stalled = await _answer_owed_pick(self.interaction)
            # A file an earlier call sent was left at its end.
            _rewind_files(send_kwargs)
            # get_files() covers the references the call's own files leave
            # uncovered; what the post carries is recorded once it lands.
            posted_files = self._files_to_post(send_kwargs)
            if send_kwargs.get("file") is not None:
                files_to_close.append(send_kwargs["file"])
            if send_kwargs.get("files"):
                files_to_close.extend(send_kwargs["files"])
            # Checked on the final tree. Registration has run by now, so a
            # rejection rolls it back. Ids first, as refresh() does: a tree
            # built in on_load() or __init__ still has discord.py's random ids,
            # and the first refresh would otherwise rename them in an edit of
            # its own.
            self._stabilize_custom_ids()
            self._apply_theme_defaults()
            self._sync_back_buttons()
            self._check_placement()
            self._warn_unmatched_attachment_refs(send_kwargs)
            # The parent attach itself lands after the send, where a raise
            # would report a failure for a message Discord already has. The
            # chain is knowable now, so it is judged now.
            if self._pending_parent is not None:
                # Checked against the view attach_child() will attach to.
                self._pending_parent._last_successor()._check_attachment(self)

            # Renders asked for until now are in the tree the post carries. The
            # post takes a number of its own, after theirs: a render that shares
            # a number with the one that set the mention rules is a later
            # refresh of the same late render, and replaces them.
            self._render_seq += 1
            posted_at = self._render_seq
            self._stand_down(ack_timer)
            # A private panel posted after the library's own public defer of the
            # command would replace its loading message, publicly.
            answered = self.interaction or getattr(self.context, "interaction", None)
            if ephemeral and answered is not None:
                await _take_down_loading(answered)

            # Past the command's fifteen minutes a send posts through a token
            # that still works; a private one with none raises rather than
            # going out publicly, as discord.py's Context.send would post it.
            posts_itself = (
                self.context is not None
                and hasattr(self.context, "send")
                and getattr(self.context, "interaction", None) is None
            )
            own = None if posts_itself else answered
            through = None if own is None else await self._posting_interaction(ephemeral)
            if left is not None:
                # The newest click that can still edit the message left, past
                # the send's token; read here, since choosing the posting
                # interaction can adopt the click being answered.
                left["handle"] = self._live_handle()
            if own is not None and through is None:
                if ephemeral:
                    raise RuntimeError(
                        f"{class_name}.send(ephemeral=True): no interaction reaches the person "
                        f"any more. The command's token ran out fifteen minutes after it was "
                        f"used, and no click on the panel is being answered.\n"
                        f"  Fix: send it again from a click on the panel, or from a new command."
                    )
                through = own

            # The baseline certifies the tree as serialized here, after the
            # awaits above and with none before the post: a digest taken
            # earlier, or after the send, would certify a tree that other work
            # rebuilt meanwhile.
            items: list = []
            shipped_digest, posted_shows = self._shipped_digests(items)
            self._note_tree_sent(items if shipped_digest is not None else None)

            if self.context and hasattr(self.context, "send") and through is own:
                if ephemeral:
                    send_kwargs["ephemeral"] = ephemeral
                if isinstance(self.context, discord.Webhook):
                    # A webhook returns the message it posted only when asked.
                    send_kwargs.setdefault("wait", True)
                try:
                    message = await self.context.send(**send_kwargs)
                except discord.HTTPException as e:
                    # A hybrid command's context answers through its interaction,
                    # so the same 40060 race as the branch below applies: the
                    # backstop defer took the slot after Context.send read it.
                    hybrid = getattr(self.context, "interaction", None)
                    if hybrid is None or getattr(e, "code", None) != 40060:
                        raise
                    _rewind_files(send_kwargs)
                    message = await hybrid.followup.send(**send_kwargs, wait=True)
                    _note_reply(hybrid)
                if message is None:
                    # The panel may be posted, but nothing the view can edit or
                    # register came back; returning None would read as refused.
                    raise RuntimeError(
                        f"{class_name}.send(): {type(self.context).__name__}.send() returned "
                        f"no message, so the view has nothing to edit.\n"
                        f"  Fix: send through a commands.Context, an interaction, or a channel."
                    )

            elif through is not None:
                send_kwargs["ephemeral"] = ephemeral
                if not through.response.is_done():
                    try:
                        with _replying(through):
                            response = await through.response.send_message(**send_kwargs)
                    except discord.HTTPException as e:
                        # 40060: a cancelled send-scoped defer landed
                        # server-side in the narrow ack-window race, acking the
                        # slot after the is_done() check returned False. Ship via
                        # followup instead of rolling the send back.
                        if getattr(e, "code", None) != 40060:
                            raise
                        # The refused request streamed any file it carried.
                        _rewind_files(send_kwargs)
                        message = await through.followup.send(**send_kwargs, wait=True)
                        _note_reply(through)
                    else:
                        # The response carries the posted message, the one
                        # original_response() would read back.
                        message = getattr(response, "resource", None)
                        if not isinstance(message, discord.InteractionMessage):
                            # Discord sent none: read it back. Posted, so a
                            # cancel there is held rather than rolling back.
                            message = None
                            while message is None:
                                message = await _hold_cancel(through.original_response(), cut)
                else:
                    message = await through.followup.send(**send_kwargs, wait=True)
                    _note_reply(through)

            else:
                raise RuntimeError(
                    f"{class_name}.send() requires either 'context' or 'interaction' to be set.\n"
                    f"  Fix: build the view with interaction=, or with context=: a command's "
                    f"context, or the channel or user to post to."
                )
        except GeneratorExit:
            raise
        except BaseException:
            # BaseException: a send cancelled while its request is in flight
            # owes the rollback as surely as one that failed.
            for f in files_to_close:
                # Defensive double-close: discord.py closes attachments in
                # its own finally when the HTTP layer is reached. Calling
                # close() on an already-closed File is a no-op, so this
                # only changes behavior on the pre-HTTP failure path.
                try:
                    f.close()
                except Exception:
                    pass
            await turn.aclose()
            await self._rollback_send()
            raise

        ephemeral = self._take_posted_visibility(message, ephemeral)

        if posted_files is not None:
            self._files_shown = (message.id, posted_files)

        # Discord has the message: it replaces every render asked for before
        # the send began. One asked for since is newer than the send's own
        # keywords, which were fixed when it was called.
        start = self._send_start
        self._superseded_at = {part: max(mark, start) for part, mark in self._superseded_at.items()}
        self._note_own_render("_landed")
        self._mention_rules = (send_kwargs.get("allowed_mentions"), posted_at, posted_shows)

        # -- Stage 6: message re-fetch for token-free editing --
        self._message_deleted = False
        # A new message comes with a new token, so an arming of the old one is
        # over (the send put the panel back at its start).
        self._continue_armed = False
        self._armed_children = []
        self._armed_from = []
        self._armed_disabled = []
        # And it shows no pick the old one's client was holding.
        self._settle_pick()
        # No click on the old message reaches the new one; the token that
        # posted it does, until it expires.
        self._handle = None
        poster = through or self.interaction or getattr(self.context, "interaction", None)
        self._token_expires = 0.0 if poster is None else _token_expiry(poster)
        # A channel discord.py cannot resolve has nothing to fetch through; the
        # view keeps the message it has.
        if (
            not ephemeral
            and isinstance(message, (discord.InteractionMessage, discord.WebhookMessage))
            and message.channel is not None
        ):
            try:
                # Bounded: a stalled read held the send's turns, and every
                # render of the view waited, for aiohttp's 300 seconds.
                self._message = await _bounded_wait(
                    message.channel.fetch_message(message.id), timeout=_REFETCH_SECONDS
                )
            except DISCORD_CALL_ERRORS as e:
                # The send already succeeded: the view keeps the message it has
                # and reads it back again while the reply's token lasts.
                self._message = message
                if not isinstance(e, discord.Forbidden):
                    logger.debug(
                        f"{type(self).__name__} could not read its message back "
                        f"({describe_discord_error(e)}); trying again in the background."
                    )
                self.task_manager.create_task(
                    _REFETCH_TASK_OWNER,
                    _refetch_later(message, e, self.state_store, type(self).__name__),
                )
            except asyncio.CancelledError:
                # Cancelled after Discord accepted the send: the view keeps the
                # message it has, and the send raises the cancel once the rest
                # of it has run.
                self._message = message
                cut.hold()
            except GeneratorExit:
                raise
            except BaseException:
                self._message = message
                raise
        else:
            self._message = message

        return shipped_digest, posted_at, stalled

    def _take_posted_visibility(self, message: Any, asked: bool) -> bool:
        """Return the visibility Discord gave ``message``, adopting it when it differs from ``asked``.

        A reply to a deferred interaction keeps the defer's visibility, so a
        command that deferred one way and sent the panel the other way gets the
        defer's. The view then treats the panel as what is on screen: a private
        one hands off before its token expires, a public one is read back so its
        edits outlive the token.
        """
        flags = getattr(message, "flags", None)
        if not isinstance(flags, discord.MessageFlags) or flags.ephemeral == asked:
            return asked
        posted = flags.ephemeral
        self._ephemeral = posted
        if posted and self.auto_continue_button is None:
            self._refresh_handoff_resolved = self.timeout is None or self.timeout > 900
        name = type(self).__qualname__
        if name not in _VISIBILITY_MISMATCH_WARNED:
            _VISIBILITY_MISMATCH_WARNED.add(name)
            shown, deferred = ("private", "privately") if posted else ("public", "publicly")
            logger.warning(
                f"{name}.send(ephemeral={asked}) posted a {shown} message: the interaction "
                f"was deferred {deferred} before the send, and Discord gives a reply after a "
                f"defer the defer's visibility. The view treats the panel as {shown}.\n"
                f"  Fix: defer with ephemeral={asked}, or send with ephemeral={posted}."
            )
        return posted

    @staticmethod
    def _stand_down(timer: Optional[asyncio.Task]) -> None:
        """Cancel a send-scoped ack backstop that has not fired yet."""
        if timer is not None and not timer.done():
            timer.cancel()

    async def _send_defer_timer(self, ephemeral: bool, since: Optional[float] = None) -> None:
        """Defer a slow send's interaction before the 3s wall (the send's ack backstop).

        The send pipeline's pre-ack stages (on_pre_send, on_load, instance
        enforcement, seeding) run on the interaction clock when send() is
        entered from a slash command. Defers with the pending send's ephemeral
        flag so a followup after this ack renders in the right visibility.
        Cancelled before the send when the pre-send work finishes in time.
        It fires ``auto_defer_delay`` after the interaction was created, or
        after ``since`` (when ``send()`` was called) if that is earlier.
        """
        interaction = self.interaction
        if interaction is None:
            return
        acked = await ack_backstop(
            interaction,
            self.auto_defer_delay,
            owner=type(self).__name__,
            log=logger,
            ephemeral=ephemeral,
            since=since,
        )
        if acked and interaction.type is discord.InteractionType.application_command:
            self._thinking_on = interaction

    @contextlib.asynccontextmanager
    async def _acked_while(self, armed: Optional[asyncio.Task], ephemeral: bool, began: float):
        """Hold the send's ack backstop over library work that waits on Discord.

        ``auto_defer = False`` hands the interaction's 3 seconds to the view's
        own code, not to waits the library adds before the post (another
        task's ``on_load()`` the send waits to run after, an older view's exit
        for the replace policy, a restored leaderboard reading its banner
        back). Those get the backstop whatever ``auto_defer`` says, as a
        dropped click gets its acknowledgement; a defer only turns the post into
        a followup. ``armed`` is the send's own backstop, which already covers
        the work. The backstop fires ``auto_defer_delay`` after the interaction
        was created or after ``began`` (the loop time ``send()`` was called at),
        whichever is earlier, since the view's own hooks and an earlier wait
        spent the same 3 seconds.
        """
        timer = None
        if (
            armed is None
            and self.interaction is not None
            and not self.interaction.response.is_done()
        ):
            timer = asyncio.create_task(self._send_defer_timer(ephemeral, began))
        try:
            yield
        finally:
            self._stand_down(timer)

    async def _post_send_step(self, what: str, run: Callable[[], Any], cut: _HeldCancel) -> None:
        """Run one step of a send whose message Discord has accepted, logging a failure.

        The message is live, so a raise would report a send that happened,
        and one failed step does not skip the rest: a middleware raising on
        the message's state row would otherwise leave a re-sent panel's
        registration on the message the send then leaves open.
        """
        try:
            result = run()
            if inspect.isawaitable(result):
                await _hold_cancel(result, cut)
        except Exception as e:
            logger.error(
                f"{type(self).__name__} was sent, but {what} raised "
                f"{type(e).__name__}: {e}. The message is posted, and the steps after "
                f"this one still run.",
                exc_info=e,
            )

    async def _after_send(self, message) -> None:
        """Finish a send that posted ``message`` and was not closed or stopped meanwhile.

        Runs before the send lets go of the view, so a close requested
        meanwhile is carried out after it. The default does nothing; a
        persistent view registers itself here.
        """

    def _close_if_stopped(self) -> None:
        """Record a close for a view ``stop()`` stopped while it was being sent.

        discord.py routes no clicks to a stopped view, so it closes as
        ``exit()`` would rather than stay registered on screen: its message
        closed, and a registration it holds retired, since a restart would
        otherwise restore a panel nobody can use. One its timer stopped is
        left to its own ``on_timeout()``, which closes it unless an override
        says otherwise. The close is not the send's own, so a send cancelled
        while carrying it out hands it on.
        """
        if self.is_finished() and not self._torn_down() and not self._timed_out:
            self._request_close(exit=True, message=_MESSAGE_FREEZE)
            self._leave_close(exit=True, message=_MESSAGE_FREEZE)

    async def _close_after_send(self, *, raising: bool = False) -> None:
        """Carry out a close recorded while this view was being sent.

        The send holds the view, so a close from any task left its request
        here rather than run beside the send. A view the send rolled back
        is torn down already; one it posted is closed now, as the request
        asked. A failure is logged rather than raised: with ``raising`` set
        the send's own error is the one that goes on, and otherwise the
        message is posted and a raise would report a send that did happen.
        """
        if self._close_request is None:
            return
        try:
            with _teardown_scope():
                await self._carry_out_close()
        except Exception as e:
            if raising:
                outcome = "The send failed as well, and its error is the one raised."
            elif self._torn_down():
                outcome = "The view is torn down."
            else:
                outcome = "The view stays live on its posted message."
            logger.error(
                f"{type(self).__name__} was closed while it was being sent, and "
                f"closing it raised {type(e).__name__}: {e}. {outcome}",
                exc_info=e,
            )

    async def _rollback_send(self) -> None:
        """Undo what a failed ``send()`` built, judged by what exists rather than by stage.

        A view already live on a message before this send (the same instance
        sent again) owns nothing the failed send created: it stays live, and
        only the per-send state the send reassigned is put back. Otherwise
        views attached to it during the send close, as its ``exit()`` would
        close them, while views attached earlier are left as they were and
        released from it. The store subscriber and undo-tracking entry
        ``__init__`` created are released, and so is a registration, whoever
        made it: a ``replace()`` destination is registered by the navigation
        before its own send.
        """
        restore = self._live_before_send
        if restore is not None:
            (
                self._ephemeral,
                self._refresh_handoff_resolved,
                self._ephemeral_arm_deadline,
                was_armed,
                records,
            ) = restore
            for name, value in records.items():
                setattr(self, name, value)
            if was_armed:
                # The message the view stays on still shows the armed panel.
                self._rearm()
            if (
                self._ephemeral_arm_deadline is not None
                and not self._continue_armed
                and not self.is_finished()
            ):
                # The send cleared the deadline, which stood its timer down.
                self._schedule_continue_button()
            return
        # A refused or vetoed send leaves no side effects, so a view attached
        # before it began keeps its message; it outlives a parent that never
        # went live.
        for child in [c for c in self._attached_children if id(c) in self._attached_before_send]:
            _drop(self._attached_children, child)
            if child._attached_to is self:
                child._attached_to = None
        try:
            # Views its on_load() sent with parent=self close with it.
            await self._cleanup_attached_children()
        finally:
            if _destroyed():
                raise
            # A cancel or a raise in that cascade would otherwise leave a
            # registered view with no message, counted by its instance limit.
            self.stop()
            # Unconditional: on_load() at Stage 0a may have spawned a task even
            # on a path that never reached the registries. The calling task is
            # kept, since it receives this send's failure.
            self.task_manager._cancel_for_teardown(self.id, keep_caller=True)
            self.state_store._unsubscribe(self.id)
            self.state_store._undo_enabled_views.pop(self.id, None)
            # The attach never happened: it is the last stage of a successful
            # send. Left set, `parent` would name a view that does not track
            # this one and will not tear it down.
            self._pending_parent = None
            if self.id in self.state_store._active_views:
                await self.state_store._destroy_view(self.id, source_id=self.id)

    def _refuse_send(self) -> None:
        """Raise when this view cannot be sent: it has closed, or is being sent."""
        name = type(self).__name__
        if self._lifecycle_sending:
            raise RuntimeError(
                f"{name}.send() was called while the view is already being sent."
                f"\n  Fix: await the first send() before sending the view again."
            )
        if self._successor is not None or self._discarded:
            raise RuntimeError(
                f"{name}.send() was called on a view that handed its panel on (a push() "
                f"or pop() from it, or a restart "
                f"that restored the panel), or that a "
                f"failed push() or pop() returned. The panel belongs to another view."
                f"\n  Fix: construct a new view."
            )
        if self._closed():
            raise RuntimeError(
                f"{name}.send() was called on a view that has closed (exit(), a "
                f"timeout, stop(), or a send that failed or was refused), or whose "
                f"exit(), timeout, or replace() has begun. Its buttons would answer "
                f"nothing.\n  Fix: construct a new view."
            )

    async def _send_finished(self) -> None:
        """Wait until a send of this view running in another task has finished."""
        while self._lifecycle_sending and not _is_own_task(self._lifecycle_task):
            await self._lifecycle_idle.wait()

    def _warn_unmatched_attachment_refs(self, send_kwargs: dict) -> None:
        """Warn when the tree names an attachment this send does not carry.

        An ``attachment://<filename>`` reference is half of an upload: the
        matching :class:`discord.File` travels with the request that posts
        the message, from ``send(files=[...])`` or :meth:`get_files`, and
        Discord resolves the two by name. A send has both halves in hand,
        which makes the mismatch decidable here.

        A warning rather than a raise: Discord's own filename matching is
        the authority, and refusing a reference it would have resolved
        would reject a working message.
        """
        wanted = set(self._attachment_refs(send_kwargs))
        if not wanted:
            return

        supplied = []
        if send_kwargs.get("file") is not None:
            supplied.append(send_kwargs["file"])
        supplied.extend(send_kwargs.get("files") or ())
        # Compare against File.uri rather than filename: it is the string the
        # media builders emit from a File, spoiler prefix included, so the two
        # sides are built the same way.
        carried = {f.uri for f in supplied if isinstance(f, discord.File)}

        missing = sorted(wanted - carried)
        if missing:
            logger.warning(
                f"{type(self).__name__}: {len(missing)} attachment reference(s) "
                f"have no matching discord.File in this send: "
                f"{', '.join(missing)}. {_UNRESOLVED_REFERENCE_OUTCOME} Pass the "
                f"matching files via send(files=[...]), or return them from get_files()."
            )

    # // ==================( Leaving A Message )================== // #

    async def _leave_message(self, message, ephemeral: bool, store, carried, shown, handle) -> None:
        """Close the message a view sent again has moved off, as its ``exit()`` would.

        The message stops routing to this view, and a registration the view
        still carries for it retires, since the panel it named closes there
        (one the send moved to the new message stays). Then
        ``exit_policy`` decides: ``"delete"`` removes the message, and
        ``"disable"`` freezes it as it was shown when the send began
        (``shown``), every control disabled; a V1 message loses its buttons
        and keeps its embed. ``store`` is the view store as it was then, since
        a ``stop()`` during the send detaches it, and ``handle`` the newest
        click that could edit the message then. A failure is logged: the
        view is live on its new message either way.
        """
        self._let_go_of_message(message, store)
        try:
            # A bot's close clears the view's registration id, which keeps the
            # rows a restart restores from.
            if self._registry_message_id is not None:
                await self._retire_carried_registrations(carried)
            # Still naming the message it left: the send was stopped, closed,
            # or cut before the registration moved, and that message closes
            # below.
            if carried is not None and self._registry_message_id == carried:
                await self._retire_registration_left_behind(self._message)
            await self._close_left_message(message, ephemeral, shown, handle)
        except asyncio.CancelledError:
            # A cancel the send holds cuts the step it lands in. The message
            # already stopped routing to the view, so left as it is it would
            # keep controls that answer nothing: its close finishes on a task
            # of its own, which needs nothing the send holds.
            self.task_manager.create_task(
                _CLOSE_RESUME_TASK_OWNER,
                self._close_left_message(message, ephemeral, shown, handle),
            )
            raise

    async def _close_left_message(self, message, ephemeral: bool, shown, handle) -> None:
        """Close the message a re-send left by ``exit_policy``, logging a failure."""
        name = type(self).__name__
        try:
            # An edit of the old message still in flight would land after the
            # close and show live controls again; the render releases the
            # routing it re-creates itself (_release_left_message).
            await self._wait_for_own_edits("Re-sending")
            await self._close_other_message(message, shown, handle=handle)
        except discord.NotFound:
            pass
        except DISCORD_CALL_ERRORS as e:
            if ephemeral and getattr(e, "status", None) == 401:
                # The old ephemeral's webhook token has expired.
                logger.debug(f"{name} could not close the ephemeral message it was sent from.")
                return
            cause = (
                f"stalled past {self.edit_timeout}s"
                if isinstance(e, asyncio.TimeoutError) and not isinstance(e, aiohttp.ClientError)
                else describe_discord_error(e)
            )
            logger.warning(
                f"{name} moved to a new message, but closing the one it left did not reach "
                f"Discord ({cause}); that message keeps controls that no longer answer."
            )
        except RuntimeError as e:
            if not self._closed_session(e):
                raise
            logger.debug(f"{name} left its earlier message as it was: its bot closed.")

    async def _close_other_message(self, message, components, *, handle=None) -> None:
        """Delete a message this view no longer owns, or freeze it, as ``exit_policy`` says.

        The message a re-send left, or a persistent panel's from an earlier
        run. ``handle`` is a click whose token still reaches it, used in
        place of the message's own. A frozen V2 message shows
        ``components``, what it already showed, rebuilt into a stopped copy
        so the edit registers nothing.
        """
        edit = message.edit if handle is None else handle.edit_original_response
        if self.exit_policy == "delete":
            delete = message.delete if handle is None else handle.delete_original_response
            await self._bounded(delete())
        elif not self._is_layout():
            await self._bounded(edit(view=None))
        else:
            copy = self._frozen_copy_of(components)
            if copy is not None:
                await self._bounded(edit(**self._freeze_edit_kwargs(copy)))

    def _release_message(self, message_id: int, store) -> None:
        """Stop discord.py routing a message this view left to this view.

        discord.py keys a view's buttons by message, and forgets only the
        newest one when the view stops, so a message the view was sent away
        from would keep routing its clicks here. Its tracking of the message
        goes with them. Only this view's entries go; another view restored
        onto the same message keeps its.
        """
        if store is None:
            return
        if store._synced_message_views.get(message_id) is self:
            store.remove_message_tracking(message_id)
        entries = store._views.get(message_id)
        if entries:
            for key, item in list(entries.items()):
                if getattr(item, "view", None) is self:
                    del entries[key]
            if not entries:
                store._views.pop(message_id, None)

    def _let_go_of_message(self, message, store) -> None:
        """Stop a message this view was sent away from routing to it."""
        self._release_left_message(message.id, store)

    def _release_left_message(self, message_id: int, store=None) -> None:
        """Stop a message this view has left routing to it, keyed where the view now is.

        discord.py stores the view for the message on every edit that lands,
        so an edit still in flight when the view was sent again would route
        the old message's clicks to the panel now on the new one, and key the
        view to the old message. ``store`` defaults to the view's own.
        """
        current = self._message
        store = store if store is not None else self._view_store()
        if store is None or (current is not None and current.id == message_id):
            return
        if (
            current is not None
            and getattr(self, "_cache_key", None) == message_id
            and not self.is_finished()
        ):
            store.add_view(self, current.id)
        self._release_message(message_id, store)
