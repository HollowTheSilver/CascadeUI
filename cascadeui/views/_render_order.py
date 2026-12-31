# // ========================================( Modules )======================================== // #


import asyncio
import logging
from typing import Any, Awaitable, Dict, Optional, Tuple

from ..utils.errors import _CLICK_ERRORS, _note_click_error, _with_asking_clicks
from ..utils.tasks import _destroyed, _reset_var
from ._common import _CONTENT_EDIT_FIELDS, _RENDER_ORIGIN, RenderOutcome, _newer_render
from ._tree import _with_own_files

logger = logging.getLogger(__name__)


# // ========================================( Mixin )======================================== // #


class _RenderOrderMixin:
    """The order a stateful view's renders reach Discord in.

    Holds the rule for when a render may run now, the renders held while a
    send or navigation runs and their replay, and the numbers that order
    renders by when they were asked for, which a render made late keeps.
    """

    # // ==================( Holding Renders )================== // #

    def _may_render_now(self) -> bool:
        """Whether a state-driven render may run in this task now.

        Not while a push or pop moves this view's message: the source
        records the render for a rollback, and the destination records it
        for the navigation to replay once it owns the message, since a
        render before its ``on_load`` would ship an unloaded tree. Not for a
        torn-down or armed view, or one an ``exit()`` or ``replace()`` is
        closing, whose own dispatches (a registration it retires) would
        otherwise rebuild it mid-teardown. Not while another task holds the
        reload turn, waits for it, or is sending the view either, and then the
        render is recorded for a release to replay: a send's registration
        runs without the turn, and a render there would rebuild the tree
        the send is about to validate. A waiter counts, because between a
        release and the woken waiter running the lock reads free, and a
        render started then would run beside it.
        """
        if self._away_for_navigation:
            self._missed_while_away = True
            self._defer_render(after_turn=False)
            return False
        if self._arriving_from is not None:
            self._defer_render()
            return False
        if self._torn_down() or self._continue_armed:
            return False
        if self._closing:
            # An exit() or replace() is closing the view; one cut off before
            # the view stops replays what it declined here.
            self._defer_render()
            return False
        holder = self._reload_task or self._sending_task
        if (
            (holder is not None and holder is not asyncio.current_task())
            or self._turn_claims
            or self._building_elsewhere()
        ):
            self._defer_render()
            return False
        return True

    def _another_task_renders(self, own: Optional[asyncio.Task] = None) -> bool:
        """Whether another task is building this view's tree to render it.

        A reload or load holding or queued for the reload turn, a state
        render, or a region or collapsible render that joined one. That
        render ships the tree once it is built; a render made now would ship
        it part built. ``own`` counts as this task: the task running a late
        render whose ``refresh()`` was handed to ``asyncio.gather()``.
        """
        current = asyncio.current_task()
        return (
            any(
                task is not None and task is not current and task is not own
                for task in (self._reload_task, self._render_task)
            )
            or bool(self._turn_claims)
            or self._building_elsewhere()
        )

    def _leave_to_build_elsewhere(
        self, kwargs: Optional[Dict[str, Any]] = None, origin: int = 0, resending: bool = False
    ) -> None:
        """Leave an edit to the render another task is building, and owe it a replay.

        ``kwargs`` are held as a refresh asked for at ``origin``; without
        them the edit is a redraw asked for at ``origin``, owed whole, which
        runs again with what the view shows then. The replay runs once the
        reload turn is released, or once the state render ends.
        """
        if kwargs is None:
            self._redraw_later(origin)
        else:
            self._hold_for_replay(kwargs, origin, resending)
        self._replay_when_built()

    def _replay_when_built(self) -> None:
        """Owe the replay that runs once another task's build ends: at its turn's release, or after its state render."""
        self._render_after_turn = True
        self._replay_click_errors = _with_asking_clicks(self._replay_click_errors)
        render = self._render_task
        if render is not None and render is not asyncio.current_task():
            self._replay_after_render = True

    def _defer_render(self, *, after_turn: bool = True) -> None:
        """Record a state render for the replay, numbered as of now.

        The number orders it against content held for the replay. The
        replay's state render deferred again keeps the one it had, read from
        the late render this task is making. A source away for a push or pop
        records it for the rollback, which replays it, rather than for a
        turn's release.
        """
        late = self._late_render()
        if late is not None:
            origin = late[1]
        else:
            self._render_seq += 1
            origin = self._render_seq
        if after_turn:
            self._render_after_turn = True
        self._deferred_origin = max(self._deferred_origin, origin)
        self._replay_click_errors = _with_asking_clicks(self._replay_click_errors)

    def _edit_held(self, kwargs: Dict[str, Any], seq: int, resending: bool = False) -> bool:
        """Whether an edit of this view's message waits for a push or pop.

        A source that is away holds it for a rollback to ship, as a send
        holds one; a commit drops it, since the message is the
        destination's. A destination that has not arrived records it for the
        navigation to replay once it owns the message, with one exception:
        the navigation's own fallback edit, made through :meth:`refresh` in
        the destination's turn once the navigation's request has left. An
        edit from the destination's ``on_load`` or a rebuild hook comes
        earlier and is held; otherwise a navigation that then failed would
        leave the discarded view on screen.
        """
        if self._away_for_navigation:
            self._missed_while_away = True
            self._hold_for_replay(kwargs, seq, resending)
            return True
        source = self._arriving_from
        if source is not None and not (
            source._nav_edit_started and self._reload_task is asyncio.current_task()
        ):
            self._defer_render()
            return True
        return False

    def _hold_for_replay(
        self, kwargs: Dict[str, Any], origin: int, resending: bool = False
    ) -> None:
        """Hold a refresh deferred during a send or a push, by the part of the message it sets.

        Per part, since ``embed=`` and ``embeds=`` set one part and an edit
        refuses both, and the newer render of a part wins, by when it was
        asked for rather than when it arrived. Mention rules stay with what
        they govern: an edit rebuilds mentions from its content in V1 and
        from the tree in V2, under that edit's own ``allowed_mentions``
        (Discord's Edit Message reference). A V2 call's rules are kept for
        the view rather than with its content, and only from a call at
        least as new as the one already kept, so a late render never
        replaces a newer call's. Two refreshes of one late render share its
        number, and the later one's rules win; a render sent again, such as
        a stalled answer, keeps the rules it set when first tried.
        """
        layout = self._is_layout()
        explicit = kwargs.get("allowed_mentions")
        kwargs = _with_own_files(kwargs)
        self._replay_click_errors = _with_asking_clicks(self._replay_click_errors)
        pieces: Dict[str, Dict[str, Any]] = {}
        for key, value in kwargs.items():
            part = _CONTENT_EDIT_FIELDS.get(key)
            if part is not None:
                pieces.setdefault(part, {})[key] = value
        if not kwargs:
            # A refresh() with no keywords ships the tree as it then stands.
            pieces["tree"] = {}
        elif explicit is not None:
            if not layout and "content" in pieces:
                pieces["content"]["allowed_mentions"] = explicit
            elif layout and not pieces:
                pieces["mentions"] = {"allowed_mentions": explicit}
        for part, piece in pieces.items():
            current = self._held.get(part)
            if current is None or origin >= current[1]:
                self._held[part] = (piece, origin)
        current = self._held_mention_rules
        if layout and (current is None or _newer_render(origin, current[1], resending)):
            digest = self._shown_digest()
            if kwargs:
                self._held_mention_rules = (explicit, origin, digest)
            elif current is not None and digest != current[2]:
                self._held_mention_rules = (None, origin, digest)

    def _stop_holding(self) -> None:
        """End the send's hold on other tasks' renders, keeping the mention rules they left.

        At once, before another task can render: those renders are newer than
        anything that reached the message, so a render after them compares
        its tree with theirs, and their held content replays under their
        rules on whichever message the view ends on.
        """
        self._sending_task = None
        # A send that posted replaces every render asked for before it began,
        # and calls made since apply after its post; one that did not leaves
        # the message as its last render did. The post's number is never below
        # the send's start, so the earlier of the two is the floor either way.
        self._take_held_rules(min(self._mention_rules[1], self._send_start))

    def _take_held_rules(self, floor: int) -> None:
        """Keep the mention rules held renders left, if their call is at least as new as ``floor``.

        A held call numbered at ``floor`` is a later refresh of the late
        render whose earlier refresh set the rules there.
        """
        rules, self._held_mention_rules = self._held_mention_rules, None
        if rules is not None and _newer_render(rules[1], floor, False):
            self._mention_rules = rules

    # // ==================( Replay )================== // #

    def _replay_if_owed(self) -> None:
        """Schedule a render deferred for the turn, once nothing holds or claims it.

        With a claim still open, that claimant's release replays instead.
        Also runs the redraw and arms the Continue button a close declined,
        once the close is undone.
        """
        if self._render_after_turn and self._reload_task is None and not self._turn_claims:
            self._render_after_turn = False
            self._deliver_later(self._replay_render())
        if self._reclaim_declined and not self._closed():
            self._reclaim_declined = False
            if self._reclaim_pending:
                self._deliver_later(self._reclaim_message(render=False))
        if self._arm_after_close and not self._closed():
            self._arm_after_close = False
            if not self._continue_armed:
                self._schedule_continue_button()

    def _deliver_later(self, delivery: Awaitable[Any]) -> None:
        """Schedule ``delivery`` of what was deferred for the message: a replay or a redraw.

        A teardown that freezes the message, or tears down a view that had
        already stopped, leaves it running, so content held for the message
        still reaches it, with the controls as the teardown left them. Every
        other teardown cancels it: one that deletes the message, hands it to
        another view, discards a navigation's destination, leaves it for a
        restart, or rolls a send back.
        """
        task = self.task_manager.create_task(self.id, delivery)
        self._deliveries.add(task)
        task.add_done_callback(self._deliveries.discard)

    async def _replay_render(self) -> None:
        """Run what this view deferred: state renders, and refreshes held during a send or a push.

        The task copies the context of whichever task scheduled it, often a
        click callback, so the bound interaction is cleared first: the replay
        is background work, owed no cooldown waiver and no share of that
        click's response slot. A raise is logged with its traceback, as the
        notification it stands in for would have been.

        An armed view ships its tree as it stands, since a rebuild would
        replace the Continue button. The render owed is then an edit the view
        could not make, such as the arming edit's retry held while a push or
        pop from it was in flight.

        Each deferred render keeps the number of when it was asked for: the
        state render that of the newest state change deferred, a held refresh
        its own. A part of the message a newer render set stays as that render
        left it, so a refresh asked for before a send that posted does not
        reach the message it posted. While a send is running, everything stays
        held for the replay after it.

        Once a close has begun, the state render is declined, as every render
        from state is then, and held content ships under the controls as the
        close left them.
        """
        if self._sending_task is not None:
            # A send began after this was scheduled: the replay after it runs
            # this, against the message it posts, or the one it stays on.
            self._render_after_turn = True
            return
        # The task copies the releasing task's context; an error the replay
        # raises belongs to the clicks that asked for what it runs.
        asking, self._replay_click_errors = self._replay_click_errors, ()
        token = _CLICK_ERRORS.set(asking)
        try:
            await self._run_replay()
        finally:
            if _destroyed():
                raise
            _reset_var(_CLICK_ERRORS, token)

    async def _run_replay(self) -> None:
        """The body of :meth:`_replay_render`, under the clicks that asked for it."""
        held, self._held = self._held, {}
        origin, self._deferred_origin = self._deferred_origin, 0
        redraw, self._redraw_owed = self._redraw_owed, None
        if self._continue_armed:
            try:
                await self.refresh()
            except Exception as e:
                self._log_render_failure(e)
            return
        if redraw is not None and not self._closed():
            if origin > redraw and self._redraws_from_state():
                # That redraw is a state render, so the one deferred after it
                # stands for both, with the redraw's fallback.
                await self._run_deferred(origin, held, from_state=True)
                return
            # First: it renders the view as it is, and a part a render asked
            # for later sets again is dropped from it as older.
            try:
                await self._send_current_render(redraw)
            except Exception as e:
                self._log_render_failure(e)
        await self._run_deferred(origin, held)

    async def _run_deferred(
        self,
        origin: int,
        held: Dict[str, Tuple[Dict[str, Any], int]],
        *,
        from_state: bool = False,
    ) -> None:
        """Run the state render deferred at ``origin`` and ship ``held``, in the order asked for.

        Content held from before the render ships first, so a render that
        navigates leaves it on the message it was asked of. Each runs even
        when another raises. With ``from_state`` the render is the redraw a
        V1 view owes without ``nav_rebuild``, which renders by default when
        the view's own ``on_state_changed()`` sends nothing; a failed
        navigation's redraw left to the render ships its tree in that case.
        """
        if origin:
            older = {part: entry for part, entry in held.items() if entry[1] < origin}
            if older:
                await self._ship_held(older)
                held = {part: entry for part, entry in held.items() if part not in older}
            asked = self._render_seq
            ran = False
            try:
                # Stands for the state changes deferred, at the newest one's number.
                render = self._redraw_from_state() if from_state else self._render_from_state()
                ran = await self._render_late(render, origin)
            except Exception as e:
                self._log_render_failure(e)
            if self._successor is not None:
                # That render handed the message on: what was held after it
                # is dropped, as a commit drops it.
                return
            owed, self._reclaim_tree_owed = self._reclaim_tree_owed, 0
            if owed and ran and self._render_seq == asked:
                try:
                    await self._render_late(self._ship_redraw_tree(), owed, waive_cooldown=True)
                except Exception as e:
                    self._log_reclaim_failure(e)
        await self._ship_held(held)

    async def _ship_redraw_tree(self) -> None:
        """Ship a redraw a state render left unsent: a V1 view's default render, or the tree."""
        if self._redraws_from_state():
            await self._render_by_default()
        else:
            await self.refresh()

    def _redraws_from_state(self) -> bool:
        """Whether this view's redraw is its state render: V1 content no ``nav_rebuild`` names.

        An armed view is left out, since its tree is the Continue button and a
        state render would replace it.
        """
        return (
            not self._is_layout()
            and getattr(self, "nav_rebuild", None) is None
            and not self._continue_armed
        )

    async def _ship_held(self, held: Dict[str, Tuple[Dict[str, Any], int]]) -> None:
        """Ship refreshes held for a replay: a bare one's tree, then content by number, oldest first.

        Each edit on its own, so one that raises leaves the others to ship.
        None waits out a ``refresh_cooldown_ms`` window, since each has
        already waited for the send or navigation it was held behind.
        """
        tree = held.pop("tree", None)
        if tree is not None:
            try:
                await self._render_late(self.refresh(), tree[1], waive_cooldown=True)
            except Exception as e:
                self._log_held_failure(e)
        for at in sorted({at for _, at in held.values()}):
            kwargs: Dict[str, Any] = {}
            for piece, piece_at in held.values():
                if piece_at == at:
                    kwargs.update(piece)
            try:
                await self._ship_stalled_render(kwargs, at)
            except Exception as e:
                self._log_held_failure(e)

    def _log_held_failure(self, error: Exception) -> None:
        """Log a held refresh that could not be sent; quietly when the view's bot has closed."""
        level = logging.DEBUG if self._closed_session(error) else logging.WARNING
        logger.log(level, f"Could not send a refresh held for {type(self).__name__}: {error}")

    def _log_render_failure(self, error: Exception) -> None:
        """Log a state render that raised; quietly when the view's bot has closed."""
        if self._closed_session(error):
            logger.debug(f"A render of {type(self).__name__} was not sent: its bot closed.")
        else:
            logger.error(
                f"Error notifying subscriber {self.id} ({type(self).__name__}): {error}",
                exc_info=error,
            )
            _note_click_error(error)

    # // ==================( Render Numbers )================== // #

    async def _render_late(
        self,
        render: Awaitable[Any],
        origin: int,
        *,
        resending: bool = False,
        waive_cooldown: bool = False,
    ) -> Any:
        """Await ``render`` as the render numbered ``origin``, asked for earlier.

        Returns what ``render`` returns. With ``waive_cooldown`` the edit is
        not held back by a ``refresh_cooldown_ms`` window, as an edit
        answering a click is not.
        The origin is the tuple (view, the number of the render it stands for,
        whether it is that render sent again, the task running it, a cell
        holding True until it returns, whether it skips the cooldown). A render
        sent again (a stalled answer, content held during a send or a build),
        and a failed navigation's redraw skip the cooldown, since each has
        already waited and the message shows an older screen until it lands.
        """
        running = [True]
        token = _RENDER_ORIGIN.set(
            (self, origin, resending, asyncio.current_task(), running, waive_cooldown)
        )
        try:
            return await render
        finally:
            if _destroyed():
                raise
            running[0] = False
            _RENDER_ORIGIN.reset(token)

    def _late_render(self) -> Optional[tuple]:
        """The late render of this view that a refresh() made now belongs to, or ``None``.

        A refresh() belongs to it, and takes its number, when made in the
        task running it, or, while it runs, in a task whose whole body is
        one of this view's refresh() calls, which is what ``asyncio.gather``
        (and ``asyncio.wait_for`` before Python 3.12) makes of a refresh
        handed to it. A task the render started for other work is a call of
        its own when it calls refresh() itself, but a refresh it hands to
        ``asyncio.gather`` while the render still runs takes the render's
        number: asyncio does not record which task started which. Every
        refresh() once the render has returned is a call of its own, since
        every task started inside it copies the marker.
        """
        late = _RENDER_ORIGIN.get()
        if late is None or late[0] is not self:
            return None
        task = asyncio.current_task()
        if late[3] is task or (late[4][0] and self._runs_a_refresh(task)):
            return late
        return None

    def _late_render_task(self) -> Optional[asyncio.Task]:
        """The task running the late render of this view the running code was started inside.

        Wider than :meth:`_late_render`: any task carrying the render's
        marker counts while the render runs, since the render may be waiting
        on it (a ``refresh()`` override that hands the base refresh to a
        helper task). ``None`` outside a late render or once it has returned.
        """
        late = _RENDER_ORIGIN.get()
        if late is None or late[0] is not self or not late[4][0]:
            return None
        return late[3]

    def _number_for_now(self) -> int:
        """The number of an edit made now: the late render's own when made in it, else a new one."""
        late = self._late_render()
        if late is not None:
            return late[1]
        self._render_seq += 1
        return self._render_seq

    def _runs_a_refresh(self, task: Optional[asyncio.Task]) -> bool:
        """Whether ``task`` was started on one of this view's ``refresh()`` calls."""
        frame = getattr(task.get_coro(), "cr_frame", None) if task is not None else None
        return (
            frame is not None
            and frame.f_code.co_name == "refresh"
            and frame.f_locals.get("self") is self
        )

    def _mark_render(self, kwargs: dict, seq: int) -> None:
        """Record that render ``seq`` reached the message.

        Also called for a render that stalled and will be sent again, and for
        an owed redraw a teardown edit is about to carry.
        """
        for field in {
            "tree",
            *(_CONTENT_EDIT_FIELDS[k] for k in kwargs if k in _CONTENT_EDIT_FIELDS),
        }:
            self._superseded_at[field] = max(self._superseded_at[field], seq)
        self._note_own_render("_landed")

    def _set_since_navigation(self) -> set:
        """The message parts set by renders asked for after the owed redraw's navigation began.

        An owed redraw puts back the screen from before that navigation, so
        it leaves these parts as the newer render did. A part counts once
        that render reached it or stalled on it, and while a held render is
        waiting to set it; a held render ships the tree as well.
        """
        began = self._reclaim_began
        parts = {part for part, at in self._superseded_at.items() if at > began}
        held = {part for part, (_, at) in self._held.items() if at > began}
        if held:
            parts |= held | {"tree"}
        return parts

    @staticmethod
    def _without_parts(content: Dict[str, Any], parts: set) -> Dict[str, Any]:
        """``content`` without the keywords that set one of ``parts``."""
        return {k: v for k, v in content.items() if _CONTENT_EDIT_FIELDS.get(k) not in parts}

    async def _declined_late(
        self, began: list, content: Optional[dict] = None
    ) -> Optional["RenderOutcome"]:
        """The disposition of a render whose build outlasted a close, or ``None``.

        Checked once a render has built. One already building when its view
        closed still ships, since the close froze whatever part of the tree
        it found: ``refresh()`` sends the finished tree with the controls as
        the close left them. Like every late render, it never covers another
        edit asked for after it began, usually a closing card sent through
        ``refresh()``. ``content`` holds the keywords the render sends with
        the tree (a V1 embed). A keyword whose part a render numbered above
        ``began[1]`` has set since, before or after the close, is dropped from
        it in place, and the render declines only when the tree is covered
        too and nothing is left to send.

        ``began[1]`` starts at the number the render began under and moves
        forward with each edit made by the render or by a task it started
        (see :meth:`_render_scope`), since that edit already covered any
        render asked for before it. ``began`` is what :meth:`_render_scope` yielded.
        A failed navigation's redraw that a close carries counts once its edit
        has landed, so a render deciding while that edit is in flight waits
        for it.
        """
        if not (self._closed() or self._torn_down()):
            return None
        landing = self._redraw_landing
        if landing is not None:
            await asyncio.wait({landing})
        content = content if content is not None else {}
        for key in [k for k in content if k in _CONTENT_EDIT_FIELDS]:
            if self._superseded_at[_CONTENT_EDIT_FIELDS[key]] > began[1]:
                del content[key]
        if self._superseded_at["tree"] > began[1] and not content:
            return self._closed_outcome()
        return None

    def _redrew_after_pick(self, seq: int) -> None:
        """Settle a select pick's owed redraw once a render asked for after it lands."""
        if self._pick_owed is not None and seq > self._pick_owed:
            self._settle_pick()

    def _settle_pick(self) -> None:
        """Forget the pick owed a redraw, with the click and tree it was made on."""
        self._pick_owed = self._picked_by = self._pick_digest = None
