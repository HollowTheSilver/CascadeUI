# // ========================================( Modules )======================================== // #


import asyncio
import functools
import logging
import time
from typing import Any, Awaitable, Dict, Optional, Tuple

import aiohttp
import discord

from ..utils.errors import _note_click_error
from ..utils.hooks import await_maybe
from ..utils.responses import _rewind_files, describe_discord_error
from ..utils.tasks import _destroyed, _in_teardown_scope, _is_own_task, _outside_starter
from ._common import (
    _CLOSE_RESUME_TASK_OWNER,
    _CONTENT_EDIT_FIELDS,
    _LANDINGS,
    _MESSAGE_DELETE,
    _MESSAGE_FREEZE,
    _MESSAGE_LEAVE,
    _checked_timeout,
    _newer_render,
)
from ._screen import _ScreenStatus

logger = logging.getLogger(__name__)

# Task -> the view whose close it is waiting to run. A close about to wait
# follows holder -> waited-on view -> holder through it; reaching its own task
# means the holder waits on it, so it leaves its request with the holder.
_CLOSE_WAITING: Dict[asyncio.Task, Any] = {}

# How long a close waits for another close of the same view before it leaves
# its request with that one, so a wait the walk cannot see through still ends.
_CLOSE_WAIT_SECONDS = 30.0

# Task-manager owner for teardowns scheduled when an edit finds a view's
# message deleted. Not the view's own id: exit() cancels that owner's tasks.
_MESSAGE_GONE_TASK_OWNER = "view_message_gone"


def _merge_close(request, exit: bool, message: int) -> Tuple[bool, int]:
    """A close request that asks for everything ``request`` and the new one ask."""
    if request is not None:
        exit = exit or request[0]
        message = max(message, request[1])
    return exit, message


# // ========================================( Mixin )======================================== // #


class _ClosingMixin:
    """How a stateful view ends.

    Holds ``exit()`` and the close turn every teardown takes, timeouts, the
    edit that freezes the message at a close, a message deleted out from
    under the view, and the release when the view's bot closes.
    """

    # // ==================( Exit )================== // #

    @_in_teardown_scope
    async def exit(self, delete_message: bool | None = None):
        """Cleanly exit and clean up this view.

        When ``delete_message`` is ``None`` (the default), the view's
        ``exit_policy`` decides: ``"disable"`` (the default) freezes
        the existing components in place, ``"delete"`` removes the
        message. Pass an explicit ``True`` or ``False`` to override
        the policy entirely.

        A state change dispatched before the call reaches the view first: the
        close waits, for up to 30 seconds, for the render it asked for. One
        dispatched inside a ``batch()`` still open is announced when the batch
        closes, after this close.

        This is the teardown seam for a live view, not discord.py's
        ``stop()``: ``stop()`` only cancels the timeout task and leaves
        the view registered in the active-view registry, so a view stopped
        without ``exit()`` (or a natural timeout) leaks that entry. A static
        display view freezes nothing, so ``exit(delete_message=False)`` tears
        down its state without a cosmetic message edit.

        A view is torn down once. Called while another ``exit()`` or a
        timeout is closing the view, this waits for it, for up to 30
        seconds, after which that close carries this one out when it
        finishes. Called after one, it does only what that teardown left
        undone: it retires a registration the view still carries (a timeout
        keeps one), freezes a message nothing froze, and deletes the message
        when asked. Called while the view is being sent, the send carries
        the close out and ``send()`` returns ``None``: before the view has
        loaded, nothing is posted; after that, the send posts and then closes
        the message.

        Content another task passed to :meth:`refresh` while the view was
        being sent, or while a push or pop from it was in flight, still
        reaches a frozen message, under the frozen controls.

        Raises:
            RuntimeError: Called from inside a push or pop this view, or a
                view attached to it, takes part in: from the new view's
                ``on_load()`` or a ``rebuild=`` or ``nav_rebuild`` hook. Close
                the view once the navigation has returned.
        """
        await self._begin_exit("exit()")
        if delete_message is None:
            delete_message = self.exit_policy == "delete"
        await self._close(exit=True, message=_MESSAGE_DELETE if delete_message else _MESSAGE_FREEZE)
        return True

    async def _exit_body(self, delete_message: bool) -> None:
        """Tear the view down for ``exit()``, retiring its registration."""
        # Set again: a close cut off while this one waited resets it.
        self._closing = True
        # Exit tracked child views first. The registration goes only once the
        # children have closed, so an exit cut off before the view stops
        # leaves it registered as well as live.
        await self._cleanup_attached_children()
        await self._retire_registration()

        # Cancel the tasks this view owns. A freeze leaves its deliveries
        # running; a delete leaves them nothing to edit.
        self.task_manager._cancel_for_teardown(
            self.id, spare=() if delete_message else self._deliveries
        )

        # Stop this view (also repairs the dynamic-item registry, see stop()).
        # Only after the children have closed, and with nothing awaited before
        # the unsubscribe below: stop() resolves View.wait(), and a waiter
        # that opens the panel again must find its instance limit free.
        if self._close_reason == "timeout" and not self.is_finished():
            self._answer_wait_as_timeout()
        self.stop()

        # Unsubscribe before tearing down so the view's own subscriber does
        # not react to its own VIEW_DESTROYED.
        self.state_store._unsubscribe(self.id)
        self.state_store._undo_enabled_views.pop(self.id, None)

        # Before the message edit, which can take up to edit_timeout, so the
        # view's state row and registry entry are gone while it runs (the
        # unsubscribe above already freed its instance slot).
        await self.state_store._destroy_view(self.id, source_id=self.id)

        await self._close_message(delete_message)

    def stop(self) -> None:
        """Stop the view and repair discord.py's dynamic-item registry.

        ``super().stop()`` reaches discord.py's ``ViewStore.remove_view``
        via the cancel callback set in ``_start_listening_from_store``,
        which pops every dynamic-item pattern THIS view contributed from a
        dict keyed by compiled template, shared by every message carrying
        a matching ``DynamicPersistentButton`` subclass, with no refcount
        against other live views using the same pattern. Wrapping the one
        choke point every teardown path reaches (``exit()``, ``replace()``,
        ``_commit_navigation()``, or a caller's own direct ``stop()``
        call) means no future teardown path can reintroduce the gap by
        forgetting the repair. discord.py's own timeout dispatch bypasses
        this method entirely (it invokes the cancel callback directly, not
        ``stop()``), so :meth:`_dispatch_timeout` carries its own explicit
        repair. The library's own timeout for a view discord.py never stored
        is cancelled here, as discord.py cancels its timer.
        """
        super().stop()
        self._cancel_idle_timer()
        self._redrive_dynamic_items()

    # // ==================( Close Turn )================== // #

    def _request_close(self, *, exit: bool, message: int) -> None:
        """Record a close for whoever holds this view's turn to carry out."""
        self._close_request = _merge_close(self._close_request, exit, message)

    def _leave_close(self, *, exit: bool, message: int) -> None:
        """Mark a recorded close as left with the turn's holder by another caller."""
        self._left_close = _merge_close(self._left_close, exit, message)

    async def _close(self, *, exit: bool, message: int) -> None:
        """Record a close and carry it out, or leave it with the turn's holder.

        ``exit`` retires the registration the view carries, and ``message``
        says how far its message closes. A view already torn down does only
        what the earlier teardown left undone: a registration a timeout kept,
        a freeze or a delete asked for since.
        """
        self._request_close(exit=exit, message=message)
        if not await self._take_close_turn():
            self._leave_close(exit=exit, message=message)
            return
        try:
            # Recorded again: a close cut off while this one waited dropped it.
            self._request_close(exit=exit, message=message)
            await self._carry_out_close()
        finally:
            if _destroyed():
                raise
            self._release_lifecycle_turn()

    async def _close_stopped(self) -> None:
        """Tear down a view that stopped without a teardown, leaving its message as it is."""
        await self._close(exit=False, message=_MESSAGE_LEAVE)

    async def _carry_out_close(self) -> None:
        """Tear the view down as the recorded closes ask, then settle what they still owe.

        Run by the turn's holder. A close cut off before it tore anything
        down drops its own request, and the view is live again unless another
        close is still owed. The closes other callers left here, when the
        cut-off was a cancel, were not cancelled and carry on in a task of
        their own, and so does the view's own close once it has stopped,
        since it cannot take clicks again. That includes a view already torn
        down whose message edit was cut off: it may never have reached
        Discord, so the resumed close makes it again.
        """
        message_closed = self._message_closed
        reclaim_owed = self._reclaim_pending
        try:
            retired = False
            if not self._torn_down():
                self._close_began = True
                # The session can end with the view, before on_closed() reads it.
                self._session_data_at_close = self.shared_data
                exit_requested, message = self._close_request
                if exit_requested:
                    await self._exit_body(message == _MESSAGE_DELETE)
                    retired = True
                elif message == _MESSAGE_FREEZE:
                    await self._timeout_body()
                else:
                    await self._tear_down_stopped()
            elif self._still_registered() and not self._destroy_in_flight:
                # A teardown whose destroy was cut off or failed (a cancel
                # while a middleware awaited, a middleware that raised) leaves
                # the view registered after it unsubscribed; this close
                # finishes it rather than leaving a ghost. A destroy a
                # navigation is running is left to it.
                await self.state_store._destroy_view(self.id, source_id=self.id)
            # What the teardown finished stays finished if the settle is cut.
            message_closed, reclaim_owed = self._message_closed, self._reclaim_pending
            try:
                await self._tell_closed()
            finally:
                if _destroyed():
                    raise
                self._session_data_at_close = None
            await self._settle_close_request(retired)
        except GeneratorExit:
            raise
        except BaseException as e:
            left, self._left_close = self._left_close, None
            cancelled = isinstance(e, asyncio.CancelledError)
            own, self._close_request = self._close_request, None
            if cancelled and self.is_finished() and own is not None:
                left = _merge_close(left, *own)
                self._message_closed = message_closed
                # The resumed close redraws what this one's freeze had taken.
                self._reclaim_pending = self._reclaim_pending or reclaim_owed
            if cancelled and left is not None:
                self._resume_close(*left)
            else:
                self._end_closing_if_unowed()
            raise
        self._left_close = None

    async def _tell_closed(self) -> None:
        """Run ``on_closed()`` once, when this view's own close has torn it down.

        A view a push or pop handed on, one a bot's restart released, and one
        never shown were not closed by a close, so none of them runs it.
        """
        if self._closed_told or not (self._close_began and self._registered and self._torn_down()):
            return
        self._closed_told = True
        reason = self._close_reason
        if reason is None:
            if self._timed_out:
                reason = "timeout"
            else:
                reason = "message_deleted" if self._message_deleted else "exit"
        try:
            await await_maybe(self.on_closed(reason))
        except Exception as error:
            # An error, not the warning other hooks get: cleanup that failed is
            # reported even by a bot that never set up logging.
            logger.error(
                f"on_closed() of {type(self).__name__} raised, so its cleanup may be unfinished: {error}",
                exc_info=error,
            )
            _note_click_error(error)

    async def on_closed(self, reason: str) -> None:
        """Called once, after the view has closed, however it closed.

        The place for cleanup that must run whichever way a panel ends: stop a
        game, release a lock, save a result. ``reason`` is ``"exit"`` (its
        ``exit()``, or its parent closed), ``"timeout"``, ``"replaced"`` (a
        newer panel took its place) or ``"message_deleted"``.

        The view has left the store and its message is frozen or deleted by
        then, so draw a last screen before the close, in ``exit()`` or
        ``on_timeout()``. ``dispatch()`` still works, and ``shared_data`` reads
        what the session held. A push or pop hands the message to another view
        and closes nothing, so it does not run this, and a panel that closes
        on a pushed screen runs that screen's alone. The bot shutting down
        does not run it. An error raised here is logged.
        """

    def _close_waiting(self) -> bool:
        """Whether another close of this view waits for its turn."""
        return any(view is self for view in _CLOSE_WAITING.values())

    def _end_closing_if_unowed(self) -> None:
        """Hand a view a close was cut off on back, unless another close will finish it.

        The view takes clicks and navigation again and renders what it
        declined meanwhile. A close holding the turn, or waiting for it, or
        resumed and not yet started, finishes it instead.
        """
        holder = self._lifecycle_task
        if self._torn_down() or self._close_waiting():
            return
        if holder is not None and holder is not asyncio.current_task():
            return
        self._closing = False
        self._replay_if_owed()

    def _resume_close(self, exit: bool, message: int) -> None:
        """Carry out a close on a task of its own.

        For closes left with a holder that was cancelled, and for a view
        stopped while it was away for a navigation, whose teardown nothing
        else will run. Counted as waiting for the turn until it reaches it.
        """
        task = self.task_manager.create_task(
            _CLOSE_RESUME_TASK_OWNER, self._close(exit=exit, message=message)
        )
        _CLOSE_WAITING[task] = self
        task.add_done_callback(lambda done: _CLOSE_WAITING.pop(done, None))

    async def _take_close_turn(self) -> bool:
        """Take this view's turn for a close; ``False`` leaves the close with its holder.

        The holder carries out every recorded close before letting go. A
        close another task is running is waited out, so the caller returns
        once the view has closed, and one cut off hands the turn on. The
        close is left with the holder instead of waiting when the holder is a
        send, is this task, or waits (through other views' closes) on one
        this task holds, and after ``_CLOSE_WAIT_SECONDS``.
        """
        current = asyncio.current_task()
        # A resumed close counted as waiting until it got here.
        _CLOSE_WAITING.pop(current, None)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _CLOSE_WAIT_SECONDS
        while True:
            holder = self._lifecycle_task
            if holder is None:
                self._lifecycle_task = current
                self._lifecycle_idle.clear()
                return True
            if _is_own_task(holder) or self._lifecycle_sending or self._close_wait_cycle(current):
                return False
            remaining = deadline - loop.time()
            if remaining <= 0:
                logger.warning(
                    f"A close of {type(self).__name__} has waited {_CLOSE_WAIT_SECONDS:g}s "
                    f"for another close of it to finish, and leaves its request with that "
                    f"one to carry out. That close may be waiting on "
                    f"a slow Discord edit, or on this call (a hook or override awaits a "
                    f"task that closes this view), in which case the view closes once this "
                    f"call returns."
                )
                return False
            _CLOSE_WAITING[current] = self
            idle = asyncio.ensure_future(self._lifecycle_idle.wait())
            try:
                # Not wait_for: before Python 3.12 it can swallow a cancellation
                # that lands as the wait ends, and the close then runs anyway.
                await asyncio.wait({idle}, timeout=remaining)
            except asyncio.CancelledError:
                # A holder cut off meanwhile left the view to this close,
                # which is cut off too.
                _CLOSE_WAITING.pop(current, None)
                self._end_closing_if_unowed()
                raise
            finally:
                if _destroyed():
                    raise
                idle.cancel()
                _CLOSE_WAITING.pop(current, None)

    def _close_wait_cycle(self, current) -> bool:
        """Whether this view's turn holder waits, through other closes, on ``current``."""
        view, seen = self, set()
        while True:
            holder = view._lifecycle_task
            if holder is None:
                return False
            if holder is current or _is_own_task(holder):
                return True
            view = _CLOSE_WAITING.get(holder)
            if view is None or id(view) in seen:
                return False
            seen.add(id(view))

    def _release_lifecycle_turn(self) -> None:
        """Let go of this view's turn and wake the closes waiting for it."""
        self._lifecycle_task = None
        self._lifecycle_sending = False
        self._lifecycle_idle.set()

    async def _settle_close_request(self, retired: bool) -> None:
        """Carry out what recorded closes still owe once the view is torn down.

        ``retired`` says whether the teardown retired the registration. A
        timeout keeps it, so an ``exit()`` recorded alongside still retires
        it. The message closes as far as the furthest request asks, past what
        a teardown already did: a stopped child the parent's cleanup tore
        down is frozen by the timeout that stopped it. A close recorded while
        this runs is settled too. One cut off by a cancel puts back the request
        it had not finished, so the close that resumes it makes that edit
        again, retiring the registration again if that was where it stopped.
        """
        while self._close_request is not None:
            exit_requested, message = self._close_request
            self._close_request = None
            try:
                if exit_requested and not retired:
                    await self._retire_registration()
                    retired = True
                if message <= self._message_closed:
                    continue
                if exit_requested or message == _MESSAGE_DELETE:
                    await self._close_message(message == _MESSAGE_DELETE)
                else:
                    await self._freeze_for_timeout()
            except GeneratorExit:
                raise
            except BaseException:
                self._close_request = _merge_close(self._close_request, exit_requested, message)
                raise

    async def _tear_down_stopped(self) -> None:
        """Tear down a view that stopped without a teardown, leaving its message."""
        # Its own children close with it: a timeout still to run finds the
        # view torn down and would not reach them.
        await self._cleanup_attached_children()
        self.task_manager._cancel_for_teardown(self.id, spare=self._deliveries)
        self.state_store._unsubscribe(self.id)
        self.state_store._undo_enabled_views.pop(self.id, None)
        await self.state_store._destroy_view(self.id, source_id=self.id)

    async def _close_message(self, delete_message: bool) -> None:
        """Delete the view's message, or freeze it, as an exit's last step."""
        self._message_closed = max(
            self._message_closed, _MESSAGE_DELETE if delete_message else _MESSAGE_FREEZE
        )
        landing = self._begin_close_edit()
        try:
            await self._close_message_now(delete_message)
        finally:
            if _destroyed():
                raise
            self._end_close_edit(landing)

    async def _close_message_now(self, delete_message: bool) -> None:
        """The body of :meth:`_close_message`."""
        if not delete_message:
            if not self._is_layout():
                # A render started during the wait lands after it and strips
                # the controls too, as the freeze below does.
                self._controls_removed = True
            # A render still in flight would land after the freeze and put
            # live-looking buttons back on a closed view's message.
            await self._wait_for_own_edits("Closing")
        if not self._message:
            return
        await self._take_click_as_handle()
        if not self._message:
            return
        try:
            if delete_message:
                await self._bounded(self._message_delete()())
            elif self._is_layout():
                # V2 messages are their components: edit(view=None) would send an
                # empty message (50006), so _teardown_edit_target freezes instead
                # and picks what ships. A deletion while the redraw hook awaits
                # takes the message.
                content, redrawn = await self._reclaim_content()
                # A changed file is owed as content is, though the tree is the same.
                owed = any(k in _CONTENT_EDIT_FIELDS for k in content) or self._files_owed()
                target = self._teardown_edit_target(owed=owed) if self._message else None
                if target is not None:
                    await self._ship_freeze(target, content, redrawn)
                else:
                    self._take_back_redraw()
            else:
                content, _ = await self._reclaim_content()
                if not self._message:
                    self._take_back_redraw()
                    return
                edit = self._ship_with_files(
                    functools.partial(self._message_edit(), view=None),
                    content,
                    self._message.id,
                    quiet=True,
                )
                await self._carry_redraw(self._bounded(edit))
                # The message shows no components now, as a closed V1 view's
                # tree does once refresh() clears it.
                stripped, _ = self._tree_digests(walk=())
                self._note_edit(
                    _ScreenStatus.LANDED,
                    self._render_seq,
                    digest=stripped,
                    message_id=getattr(self._message, "id", None),
                )
        except discord.NotFound:
            # Expected lifecycle: user dismissed the ephemeral, an
            # admin deleted the message, or the channel was deleted.
            # Nothing left to clean up on Discord's side.
            pass
        except asyncio.TimeoutError as e:
            # aiohttp's connect and socket timeouts are TimeoutErrors too and
            # fire below edit_timeout, so they get the transport message, not
            # a stall past a ceiling never reached.
            if isinstance(e, aiohttp.ClientError):
                logger.warning(
                    f"Exit cleanup edit did not reach Discord for "
                    f"{type(self).__name__}: {describe_discord_error(e)}. "
                    f"View torn down regardless."
                )
            else:
                logger.warning(
                    f"Exit cleanup edit stalled past {self.edit_timeout}s for "
                    f"{type(self).__name__}; view torn down regardless."
                )
        except discord.HTTPException as e:
            if self._ephemeral and getattr(e, "status", None) == 401:
                # An ephemeral past its 15-minute token cannot be edited: an
                # expected end, logged at DEBUG rather than as an error.
                logger.debug(
                    f"Exit cleanup skipped: ephemeral webhook token "
                    f"expired for {type(self).__name__}."
                )
            else:
                logger.error(f"Error cleaning up the message of {type(self).__name__}: {e}")
        except Exception as e:
            # No refusal of Discord's: a fault in code, which its traceback places.
            logger.error(
                f"Error cleaning up the message of {type(self).__name__}: "
                f"{type(e).__name__}: {e}",
                exc_info=True,
            )

    # // ==================( Teardown Freeze )================== // #

    def _teardown_edit_target(self, *, owed: bool = False):
        """Pick what a teardown freeze edit ships: a view, or ``None`` to skip.

        Owns the freeze so each branch reads the tree at the right moment:
        the restore check compares content before anything is disabled, and
        step 4 compares the frozen tree against the last render.

        1. A view restored from persistence that has not rendered and whose
           content still matches the tree it was restored with did not put
           its own tree on screen. The message shows the render from before
           the restart, so that is what gets frozen (see
           :meth:`_frozen_on_screen_view`).
        2. Otherwise the view's own tree is the candidate, frozen. A tree
           Discord would reject never ships: an empty V2 tree is error
           50006 whatever produced it, and anything ``_check_placement``
           refuses is a 400. The other render seams raise on these;
           teardown has already destroyed the view's state, so it logs
           instead. The empty check runs even when placement validation is
           turned off. A restored view that never rendered still has the
           pre-restart panel on screen, so it freezes that rather than
           leaving live-looking controls up; any other view skips.
        3. A freeze that disabled something ships.
        4. A view that has rendered ships when its tree differs from the
           last render, or when ``owed`` (a failed navigation's redraw has
           content for the message). Whether the view has rendered is the
           gate, not whether its record holds a digest: the record holds none
           after a stalled edit or a transport failure either.
        5. Any other view ships: a restored view whose teardown override
           composed new content, or a view bound to a message without
           rendering (the ``message`` setter), whose farewell card has to
           reach the screen.
        """
        restored_unrendered = self._restored_unrendered()
        if (
            restored_unrendered
            and self._compute_tree_digest(ignore_disabled=True) == self._screen.restored
        ):
            self.freeze_components()
            return self._frozen_on_screen_view()

        name = type(self).__name__
        froze = self.freeze_components()
        if self._is_layout() and not self.children:
            rejected = "an empty component tree"
        else:
            try:
                self._check_placement()
                rejected = None
            except ValueError as e:
                rejected = f"a tree Discord would reject ({e})"
        if rejected is not None:
            if restored_unrendered:
                logger.warning(
                    f"{name} was torn down with {rejected}; freezing the panel "
                    f"already on screen instead."
                )
                return self._frozen_on_screen_view()
            if self._screen.rendered or self.children:
                logger.warning(
                    f"{name} was torn down with {rejected}; the freeze edit was "
                    f"skipped, so the message keeps its last render."
                )
            else:
                logger.debug(f"{name} was torn down before rendering a tree; no edit sent.")
            return None
        if froze:
            return self
        if self._screen.rendered:
            changed = owed or not self._screen.shows(self._compute_tree_digest())
            return self if changed else None
        return self

    async def _ship_freeze(self, target, content: Dict[str, Any], redrawn: int) -> None:
        """Edit this view's message to the frozen ``target``, with an owed redraw's ``content``.

        The redraw's own ``allowed_mentions`` win over the view's. A V2
        freeze's rules are recorded at the freeze's number, unless a newer
        render's are, so content a spared delivery ships after it goes out
        under them. Made inside a late render, the freeze takes that
        render's number, so the render's own later edits are not older than
        it. ``redrawn`` is the redraw's number, recorded once the edit lands.
        """
        kwargs = {**self._freeze_edit_kwargs(target), **content}
        number = self._render_seq
        if self._is_layout():
            number = at = self._number_for_now()
            if _newer_render(at, self._mention_rules[1], False):
                self._mention_rules = (content.get("allowed_mentions"), at, self._shown_digest())
        # A final card can show a file the message does not have yet. A copy
        # of what the message showed names only files it already has.
        message_id = self._message.id if target is self else None
        send = self._message_edit()
        shipped: list = []

        async def freeze() -> None:
            # Digested in the step that serializes the tree, as an edit's is.
            # A copy of what the message showed is not the view's tree.
            if target is self:
                shipped.append(self._frozen_digest())
            await self._ship_with_files(send, kwargs, message_id, quiet=True)

        await self._carry_redraw(self._bounded(freeze()))
        self._redrawn_at = max(self._redrawn_at, redrawn)
        if shipped and shipped[0] is not None:
            self._note_edit(_ScreenStatus.LANDED, number, digest=shipped[0], message_id=message_id)

    def _frozen_digest(self) -> Optional[int]:
        """The digest of the frozen tree a teardown edit ships, or ``None`` if it cannot be read."""
        try:
            return self._tree_digests()[0]
        except Exception:
            return None

    def _freeze_edit_kwargs(self, view=None) -> Dict[str, Any]:
        """Edit kwargs for a teardown edit that ships the frozen tree.

        The teardown edits (``on_timeout``, ``exit()``'s V2 branch) hand
        Discord the same mention-bearing tree ``refresh()`` does, so they owe
        the same mention rules. Without them the last edit a view ever makes is the
        one edit that ignores the view's own ``allowed_mentions``. ``view``
        defaults to this view; a restored view that never rendered passes
        the frozen copy of its message instead, which still owes this
        view's rules.
        """
        kwargs: Dict[str, Any] = {"view": self if view is None else view}
        mentions = self._resolve_allowed_mentions(None)
        if mentions is not None:
            kwargs["allowed_mentions"] = mentions
        return kwargs

    async def _reclaim_content(self) -> Tuple[Dict[str, Any], int]:
        """The content an owed redraw would have shipped, for a teardown edit, and its number.

        A failed navigation owes the view a redraw with the content its
        ``nav_rebuild`` names. A freeze that begins before the redraw runs
        that hook, or runs in its place for a view its own timeout stopped,
        carries the content instead, or a V1 message keeps the discarded
        view's embed. Gathered before the freeze, so a hook that rebuilds the
        tree is frozen with it, and numbered as the navigation began (or as
        the late render it runs in), so a render asked for before then does
        not ship over it afterwards. The number comes back only when the
        hook changed what the tree shows; the edit that carries the redraw
        records it in ``_redrawn_at`` once it lands. A part set by a render
        asked for after the navigation began, before or while the hook ran,
        is left out, since the redraw puts back the screen from before the
        navigation. A V2 hook, which rebuilds the whole tree, does not run
        once such a render has set the tree.
        """
        if not self._reclaim_pending:
            return {}, 0
        self._reclaim_pending = False
        nav_rebuild = getattr(self, "nav_rebuild", None)
        if nav_rebuild is None and not self._is_layout() and getattr(self, "build_ui", None):
            # A V1 view's content lives outside its tree. With no hook naming
            # it, a close cannot run the state render a live redraw runs, but
            # it can run the build_ui() whose dict that render ships.
            nav_rebuild = type(self).build_ui
        newer = self._set_since_navigation()
        if nav_rebuild is None or (self._is_layout() and "tree" in newer):
            return {}, 0
        shown, redrawn = self._shown_digest(), 0
        children = list(self.children)
        try:
            result = await await_maybe(nav_rebuild(self))
        except Exception as e:
            # The view's own tree as it was before the hook (which may have
            # rebuilt part of it) is frozen in place of the discarded view's.
            self._put_children(children)
            logger.error(
                f"nav_rebuild for {type(self).__name__}'s teardown edit raised: {e}",
                exc_info=True,
            )
            return {}, 0
        try:
            # The screen from before the navigation, unless this runs in a
            # late render, which the redraw then shares a number with.
            late = self._late_render()
            at = late[1] if late is not None else self._reclaim_began
            if self._shown_digest() != shown:
                redrawn = at
            if not isinstance(result, dict):
                if redrawn:
                    # A V2 hook that rebuilt the tree in place is a render too.
                    self._mark_redraw({}, at)
                return {}, redrawn
            # Read again: a render can land while the hook awaits.
            result = self._without_parts(result, self._set_since_navigation())
            self._reject_non_portable_edit_kwargs(result)
            self._mark_redraw(result, at)
            # A file the hook returned may have gone out with an earlier edit.
            content = dict(result)
            _rewind_files(content)
            return content, redrawn
        except Exception as e:
            logger.error(
                f"nav_rebuild for {type(self).__name__}'s teardown edit raised: {e}",
                exc_info=True,
            )
            return {}, redrawn

    def _mark_redraw(self, kwargs: dict, at: int) -> None:
        """Mark an owed redraw before the teardown edit that carries it is sent.

        Marked now, so content held from before it does not ship over it
        while that edit is in flight. What it covered is kept, for
        :meth:`_take_back_redraw` to restore if the edit does not land.
        """
        fields = {"tree", *(_CONTENT_EDIT_FIELDS[k] for k in kwargs if k in _CONTENT_EDIT_FIELDS)}
        self._redraw_marks = ({field: self._superseded_at[field] for field in fields}, at)
        self._mark_render(kwargs, at)

    def _take_back_redraw(self) -> None:
        """Undo an owed redraw's marks: nothing carried it to the message.

        A mark a newer render has moved since stays.
        """
        marks, self._redraw_marks = self._redraw_marks, None
        if marks is None:
            return
        before, at = marks
        for field, value in before.items():
            if self._superseded_at[field] == at:
                self._superseded_at[field] = value

    async def _carry_redraw(self, edit: Awaitable[Any]) -> Any:
        """Await a teardown edit that carries an owed redraw.

        A late render deciding whether the redraw covered it waits for the
        outcome (:meth:`_declined_late`), and an edit that does not land
        takes the redraw's marks back.
        """
        if self._redraw_marks is None:
            return await edit
        landing = self._redraw_landing = asyncio.get_running_loop().create_future()
        landed = False
        try:
            result = await edit
            landed = True
            self._redraw_marks = None
            return result
        finally:
            if _destroyed():
                raise
            if not landed:
                self._take_back_redraw()
            landing.set_result(None)
            if self._redraw_landing is landing:
                self._redraw_landing = None

    # // ==================( Timeout )================== // #

    @_in_teardown_scope
    async def on_timeout(self) -> None:
        """Called when the view times out. Disables all components and cleans up state.

        ``timeout_policy`` decides what happens to the message: ``"disable"``
        (the default) freezes it and ``"delete"`` removes it. ``exit_policy``
        governs an ``exit()``. A timeout that fires while
        an ``exit()`` is closing the view waits for it and adds nothing. A
        state change dispatched before it is rendered first, as for
        ``exit()``.
        Called directly, it refuses clicks and navigation at once and stops
        the view once its attached views have closed, as the timer would.
        """
        await self._deliver_queued_renders("on_timeout()")
        # A push or pop from this view may be about to hand its message over.
        await self._wait_out_navigation("on_timeout()")
        if not self._closing and not self._torn_down():
            self._close_reason = self._close_reason or "timeout"
        if self.timeout_policy == "delete":
            # Its registration goes too: the message it names is deleted.
            await self._close(exit=True, message=_MESSAGE_DELETE)
        else:
            await self._close(exit=False, message=_MESSAGE_FREEZE)

    def _answer_wait_as_timeout(self) -> None:
        """Make ``wait()`` answer True, as for a timeout; ``stop()`` alone answers False."""
        stopped = self._BaseView__stopped
        if stopped is not None:
            stopped.set_result(True)

    async def _timeout_body(self) -> None:
        """Tear the view down for ``on_timeout()``: freeze, keep the registration."""
        # Closing, as an exit() is, so the view takes no clicks or navigation
        # while its children close, and one cut off before it stops is live
        # again rather than stopped.
        self._closing = True

        # Exit tracked child views first
        await self._cleanup_attached_children()

        # Before the freeze edit, as in exit(), so the instance slot is free
        # while that edit runs.
        self.task_manager._cancel_for_teardown(self.id, spare=self._deliveries)
        # discord.py stops a view before its timer calls on_timeout(); a direct
        # call has not, and discord.py would keep routing the view's clicks.
        if not self.is_finished():
            self._answer_wait_as_timeout()
            self.stop()
        self.state_store._unsubscribe(self.id)
        self.state_store._undo_enabled_views.pop(self.id, None)
        await self.state_store._destroy_view(self.id, source_id=self.id)
        await self._freeze_for_timeout()

    async def _freeze_for_timeout(self) -> None:
        """Freeze the message as a timeout leaves it: every component disabled."""
        self._message_closed = max(self._message_closed, _MESSAGE_FREEZE)
        landing = self._begin_close_edit()
        try:
            await self._freeze_for_timeout_now()
        finally:
            if _destroyed():
                raise
            self._end_close_edit(landing)

    def _begin_close_edit(self) -> asyncio.Future:
        """Mark a close's freeze or strip as under way, for a stalled render sent again to wait on."""
        landing = asyncio.get_running_loop().create_future()
        self._close_landing = landing
        return landing

    @staticmethod
    def _end_close_edit(landing: asyncio.Future) -> None:
        """Mark a close's freeze or strip as done, however it ended."""
        if not landing.done():
            landing.set_result(None)

    def _close_edit_in_flight(self) -> bool:
        """Whether the latest close's freeze or strip has begun and not ended.

        Until it ends the screen record cannot say what the message shows: a freeze
        that lands records the frozen tree, and one that fails records nothing.
        """
        landing = self._close_landing
        return landing is not None and not landing.done()

    async def _freeze_for_timeout_now(self) -> None:
        """The body of :meth:`_freeze_for_timeout`."""
        # A render still in flight would land after the freeze.
        await self._wait_for_own_edits("Timing out")
        # _teardown_edit_target owns the freeze and decides what, if anything, ships.
        content, redrawn = await self._reclaim_content() if self._message else ({}, 0)
        owed = any(k in _CONTENT_EDIT_FIELDS for k in content) or self._files_owed()
        target = self._teardown_edit_target(owed=owed) if self._message else None
        if target is None:
            self._take_back_redraw()
        else:
            try:
                await self._ship_freeze(target, content, redrawn)
            except discord.NotFound:
                pass  # Message was already deleted
            except asyncio.TimeoutError as e:
                if isinstance(e, aiohttp.ClientError):
                    # aiohttp's connect and socket timeouts are TimeoutErrors
                    # too: a network failure, not a stall past edit_timeout.
                    logger.warning(
                        f"Disabling components on timeout did not reach Discord "
                        f"for {type(self).__name__}: {describe_discord_error(e)}. "
                        f"View torn down regardless."
                    )
                else:
                    logger.warning(
                        f"Timed out disabling components on timeout for "
                        f"{type(self).__name__}; view torn down regardless."
                    )
            except Exception as e:
                # An ephemeral's edit fails once its 15-minute token is gone,
                # so any failure on an ephemeral is DEBUG; on any other view
                # it is a WARNING.
                if self._ephemeral:
                    logger.debug(
                        f"Skipped disabling components on timeout for "
                        f"{type(self).__name__}: {e}. The interaction token "
                        f"likely expired (15-minute limit); ephemeral messages "
                        f"cannot be edited afterward."
                    )
                else:
                    logger.warning(f"Could not disable components on timeout: {e}.")

    def _dispatch_timeout(self):
        """Repair the dynamic-item registry at the actual discord.py choke point.

        discord.py's internal timer calls this method directly (not
        ``stop()``) to invoke the cancel callback and then schedule
        ``on_timeout()`` as a separate task. ``on_timeout()`` is a
        documented override point ("Override this method to delete the
        message on timeout instead"), so a subclass overriding it without
        calling ``super()`` would silently skip a repair placed there.
        Overriding this method instead runs the repair unconditionally,
        synchronously, right after ``super()._dispatch_timeout()`` returns
        -- after discord.py's own pop and after ``on_timeout`` has been
        scheduled as a task, but before that task gets a chance to run,
        regardless of what any override of the public hook does.

        A view pushed onto a persistent panel's message returns to the panel
        instead of timing out, since the message is the panel's and it never
        times out: frozen, it would stay dead for everyone until a restart. The
        return runs here, before discord.py stops the view, because a stopped
        view cannot navigate.
        """
        depth = self._panel_to_return_to()
        if depth is not None:
            self.task_manager.create_task(self.id, self._return_to_panel(depth))
            return
        self._time_out()

    def _time_out(self) -> None:
        """Time the view out: stop it and schedule ``on_timeout()``."""
        self._timed_out = True
        self._cancel_idle_timer()
        # discord.py schedules on_timeout() here, in the timer's context, and starts
        # that timer inside the edit that stored the view: a click's, often. Started
        # outside it, on_timeout() runs as the library's own tasks do, answering no click.
        _outside_starter().run(super()._dispatch_timeout)
        # discord.py calls this from its timer task, which ends with it. From
        # anywhere else (a failed return to the panel), a timer restarted
        # meanwhile would run on past the view.
        timer = self._BaseView__timeout_task
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()
            self._BaseView__timeout_task = None
        self._redrive_dynamic_items()

    def _panel_to_return_to(self) -> Optional[int]:
        """The navigation depth of the persistent panel an idle timeout returns to, or ``None``.

        A view carrying a panel's registration was pushed onto that panel's
        message, and the panel's own entry is in its navigation stack. A view
        that defines its own ``on_timeout()`` times out as it says instead.
        """
        carried = self._registry_message_id
        if carried is None or not self._nav_stack:
            return None
        if getattr(self.on_timeout, "__func__", None) is not _ClosingMixin.on_timeout:
            return None
        keys = set(self.state_store._persistence_keys_for_message(carried))
        for depth in range(len(self._nav_stack) - 1, -1, -1):
            kwargs = self._nav_stack[depth].get("kwargs") or {}
            if kwargs.get("persistence_key") in keys:
                return depth
        return None

    async def _return_to_panel(self, depth: int) -> None:
        """Navigate back to the panel at ``depth``; time out as usual if that fails.

        A view that navigated away while this waited has stopped. One an
        ``exit()`` began closing times out as it would have without the
        return, so an exit cut off afterwards does not leave it live with its
        timer already spent.
        """
        try:
            await self._wait_to_navigate("A timeout")
            if not self._closed():
                await self._pop_to(depth, None, None)
        except Exception as e:
            logger.warning(
                f"{type(self).__name__} could not return to its panel on timeout "
                f"({type(e).__name__}: {e}); timing it out instead.",
                exc_info=e,
            )
        if not self.is_finished():
            self._time_out()

    @property
    def timeout(self) -> Optional[float]:
        """Seconds from the last click or landed edit until the view times out.

        ``None`` means no timeout. Assigning it restarts the count from the
        assignment, so a shorter timeout ends the view sooner and a longer one
        later; ``None`` or ``0`` stops the count.
        """
        return super().timeout

    @timeout.setter
    def timeout(self, value: Optional[float]) -> None:
        _checked_timeout(type(self), value)
        if not hasattr(self, "_BaseView__timeout_task"):
            # Assigned in a subclass's __init__ before super().__init__(),
            # where discord.py's state does not exist yet: the constructor
            # takes it as its default.
            self._timeout_before_init = value
            return
        super(_ClosingMixin, type(self)).timeout.fset(self, value)
        if self.is_finished():
            return
        store = self._view_store()
        if store is not None:
            if value:
                # discord.py's timer sleeps to the deadline it last read, so a
                # shorter timeout would wait out the longer one; restarting it
                # reads the new one.
                self._start_listening_from_store(store)
            elif self._BaseView__timeout_task is not None:
                # discord.py's setter makes 0 a deadline of now, which its
                # timer acts on when it wakes.
                self._BaseView__timeout_task.cancel()
                self._BaseView__timeout_task = None
                self._BaseView__timeout_expiry = None
        elif self._last_landed:
            # The library's own timer, for a view discord.py never stored.
            self._last_landed = time.monotonic()
            self._cancel_idle_timer()
            if value:
                self._idle_timer = asyncio.get_running_loop().call_later(
                    value, self._time_out_unstored
                )

    def _note_landed(self) -> None:
        """Record a post or edit that landed, and put the view's timeout off.

        A view times out ``timeout`` seconds after its last click or landed
        edit. discord.py runs the timer only for a view it stores (every
        interaction response, and any other send or edit of a view with
        something to click), and its edits restart it only while the view has
        a control, so a stored view with none (a card sent as a command's
        response, a screen whose buttons came off) has its expiry moved here,
        as a click moves it. A view discord.py never stored (a card sent to a
        channel or as a followup) would stay registered until ``exit()``, so
        the library runs the timer itself; that timer stands down once
        discord.py stores the view, and ``stop()`` and a timeout cancel it.
        """
        self._last_landed = now = time.monotonic()
        for landed in _LANDINGS.get():
            landed.append(self)
        if not self.timeout or self.is_finished():
            return
        if self._view_store() is not None:
            self._BaseView__timeout_expiry = now + self.timeout
        elif self._idle_timer is None:
            # The view's own loop handle, not a TaskManager timer: the
            # ephemeral handoff cancels the view's TaskManager timers when it
            # schedules its own.
            self._idle_timer = asyncio.get_running_loop().call_later(
                self.timeout, self._time_out_unstored
            )

    def _timeout_due(self) -> Optional[float]:
        """When the view's own timeout ends it (monotonic), or ``None`` when no timer runs."""
        if self._view_store() is not None:
            return self._BaseView__timeout_expiry
        if self._idle_timer is not None:
            return self._last_landed + self.timeout
        return None

    def _cancel_idle_timer(self) -> None:
        """Cancel the library's timeout for a view discord.py never stored."""
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _time_out_unstored(self) -> None:
        """Time out a view discord.py never stored, ``timeout`` seconds after its last edit."""
        self._idle_timer = None
        if self.is_finished() or not self.timeout or self._view_store() is not None:
            return
        left = self._last_landed + self.timeout - time.monotonic()
        if left > 0:
            self._idle_timer = asyncio.get_running_loop().call_later(left, self._time_out_unstored)
            return
        self._dispatch_timeout()

    # // ==================( Message Gone )================== // #

    async def on_message_delete(self) -> None:
        """Called when the view's message is deleted externally.

        Triggered when the message this view is attached to is removed: by
        the gateway's message-delete events (a delete or a bulk purge, which
        Discord reports only to a bot holding the message intents), by the
        deletion of the channel or thread holding it, or by an edit that
        finds the message already gone, after ``on_message_gone`` has run. The
        default implementation closes the view with ``exit(delete_message=False)``
        since the message is already gone, and when a push or pop from it lands
        while that exit waits, closes the view it handed the message to as well.
        A view already torn down is not called again.

        Override for custom behavior (logging, re-sending to a new
        message, notifying the owner). If you override without calling
        ``exit()``, the view stays registered as a ghost in the state
        store -- call ``super().on_message_delete()`` or ``exit()``
        explicitly to clean up.
        """
        # The message is already gone -- null the reference so exit()
        # skips the edit/delete block entirely (no stale NotFound error).
        self._message = None
        await self._exit_or_successor(delete_message=False)

    async def on_message_gone(self) -> None:
        """Called when an edit observes the view's message is already gone.

        ``refresh()`` issues the edit that fails with ``discord.NotFound``
        when the message was deleted out from under the view; a message the
        view's own close deleted does not call it. The library
        nulls ``self._message`` and calls this hook so a consumer that records
        the message elsewhere (its own database row, an external index) can
        reconcile that reference. Key the reconciliation on the view's stable
        identity, such as ``persistence_key``, since ``self._message`` is
        already nulled.

        Default is a no-op. The hook runs on a task of its own once the render
        that found the message gone has returned, so an override may dispatch,
        reload, or send the view again. It is not called when the view is on
        a message again by then. Once it returns, the library tears the view
        down through ``on_message_delete``, the same path the gateway's
        deletion events take, unless the override sent the view again, so an
        override never needs to exit and a bot without message intents still
        retires the view. The ``REGISTRY_PRUNED``
        action is the restart-time counterpart, fired when reattach finds a
        persistent view's message gone. Make the reconciliation idempotent,
        since a deletion the gateway also reports can reach a consumer twice.
        """
        return

    def _schedule_message_gone_teardown(self) -> None:
        """Call ``on_message_gone()``, then tear the view down, after an edit
        found its message deleted.

        The gateway's message-delete event cannot do it once the edit has
        nulled ``_message``, and a bot without message intents never receives
        that event at all. Both run as their own task so they never execute
        inside the render's turn or a navigation still settling (a hook that
        sends the view again would wait on the render calling it), and the
        task is owned by the store rather than the view: ``exit()``
        cancels every task the view owns, which would cancel the teardown
        partway through its own dispatch.
        """
        current = self._message_gone_task
        if current is None or current.done():
            self._message_gone_task = self.task_manager.create_task(
                _MESSAGE_GONE_TASK_OWNER, self._teardown_after_message_gone()
            )

    async def _teardown_after_message_gone(self) -> None:
        # A send in flight may be moving the view to a new message, and a view
        # on one again has left the message found deleted.
        await self._send_finished()
        if self._message is not None:
            return
        try:
            await await_maybe(self.on_message_gone())
        except Exception as exc:
            logger.error(
                f"on_message_gone failed for {type(self).__name__}: {exc}",
                exc_info=exc,
            )
        # The gateway event may have torn the view down first, and the hook
        # may have sent the view again.
        if self._torn_down() or self._message is not None:
            return
        try:
            await await_maybe(self.on_message_delete())
        except Exception as exc:
            logger.error(
                f"on_message_delete failed for {type(self).__name__} after its message "
                f"was found deleted: {exc}",
                exc_info=exc,
            )

    # // ==================( Restart )================== // #

    def _release_for_restart(self) -> None:
        """Take this view out of the process, as a process restart would.

        The bot it was sent through has closed. Its timer and tasks stop,
        code awaiting ``wait()`` ends as it does when the process ends, it
        leaves the subscribers, freeing its instance slot, and nothing is
        edited, since its client cannot make the edit. The registration id is
        dropped, so an ``exit()`` on it later leaves alone the panel restored
        on that message; the persistent row itself is kept for the restore.
        """
        # A task of this view that closed the bot goes on after the close.
        self.task_manager._cancel_for_teardown(self.id, keep_caller=True)
        stopped = getattr(self, "_BaseView__stopped", None)
        if stopped is not None and not stopped.done():
            stopped.cancel()
        self.stop()
        self.state_store._unsubscribe(self.id)
        self.state_store._undo_enabled_views.pop(self.id, None)
        self._message = None
        self._registry_message_id = None
