"""Tests for update coalescing and ViewStore interaction preservation.

When multiple dispatches converge on the same subscriber view concurrently,
the second notification should be coalesced into the first rather than
producing concurrent on_state_changed / refresh / message.edit() calls.

The clear_items() override tests verify that old items keep a valid _view
reference so discord.py's ViewStore can still route interactions during the
async gap between build_ui() and message.edit().
"""

import asyncio
import contextvars
import logging
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from helpers import until

from cascadeui.components.base import StatefulButton
from cascadeui.state.store import StateStore
from cascadeui.views.layout import StatefulLayoutView
from cascadeui.views.view import StatefulView

# // ========================================( Helpers )======================================== // #


def _make_view(store, *, cls=None):
    """Create a minimal StatefulView for testing."""
    klass = cls or StatefulView
    view = klass(user_id=100, guild_id=200, state_store=store)
    view._message = MagicMock(id=999)
    view._message.edit = AsyncMock()
    return view


# // ========================================( Coalescing )======================================== // #


class TestUpdateCoalescing:
    """Concurrent state notifications coalesce into a single on_state_changed call."""

    async def test_single_notification_runs_normally(self):
        store = StateStore()
        view = _make_view(store)
        calls = []

        async def _track(state):
            calls.append("update")

        view.on_state_changed = _track

        action = {"type": "TEST", "payload": {}, "source": None, "timestamp": "t"}
        await view._handle_state_notification(store.state, action)

        assert calls == ["update"]

    async def test_concurrent_notifications_coalesce(self):
        """Second notification returns immediately when the first is in progress."""
        store = StateStore()
        view = _make_view(store)
        call_count = 0
        barrier = asyncio.Event()

        async def _slow_update(state):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # First call: wait for the second notification to arrive
                await barrier.wait()

        view.on_state_changed = _slow_update

        action = {"type": "TEST", "payload": {}, "source": None, "timestamp": "t"}

        # Start the first notification (will block at the barrier)
        task1 = asyncio.create_task(view._handle_state_notification(store.state, action))
        await asyncio.sleep(0)  # Let task1 acquire the lock

        # Fire the second notification while the first is running
        task2 = asyncio.create_task(view._handle_state_notification(store.state, action))
        await asyncio.sleep(0)  # Let task2 run and set _update_pending

        # Task2 should have returned immediately (pending flag set)
        assert task2.done()
        assert view._update_pending is True

        # Release the barrier so task1 can finish and re-run
        barrier.set()
        await task1

        # First call + one re-run from the pending flag = 2 total
        assert call_count == 2

    async def test_multiple_concurrent_notifications_coalesce_to_one_rerun(self):
        """Three concurrent notifications produce exactly 2 on_state_changed calls."""
        store = StateStore()
        view = _make_view(store)
        call_count = 0
        barrier = asyncio.Event()

        async def _slow_update(state):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                await barrier.wait()

        view.on_state_changed = _slow_update

        action = {"type": "TEST", "payload": {}, "source": None, "timestamp": "t"}

        task1 = asyncio.create_task(view._handle_state_notification(store.state, action))
        await asyncio.sleep(0)

        # Fire two more while the first is running
        task2 = asyncio.create_task(view._handle_state_notification(store.state, action))
        task3 = asyncio.create_task(view._handle_state_notification(store.state, action))
        await asyncio.sleep(0)

        assert task2.done()
        assert task3.done()

        barrier.set()
        await task1

        # Still only 2 calls: the initial run + one coalesced re-run
        assert call_count == 2

    async def test_coalesced_rerun_uses_latest_state(self):
        """The re-run after coalescing reads the current store state, not a stale snapshot."""
        store = StateStore()
        view = _make_view(store)
        observed_states = []
        barrier = asyncio.Event()

        async def _track_state(state):
            observed_states.append(state.get("version"))
            if len(observed_states) == 1:
                await barrier.wait()

        view.on_state_changed = _track_state

        # Initial state
        store.state = {"version": 1}

        action = {"type": "TEST", "payload": {}, "source": None, "timestamp": "t"}
        task1 = asyncio.create_task(view._handle_state_notification(store.state, action))
        await asyncio.sleep(0)

        # Mutate state before the second notification
        store.state = {"version": 2}

        task2 = asyncio.create_task(view._handle_state_notification(store.state, action))
        await asyncio.sleep(0)

        barrier.set()
        await task1

        # First run saw version 1, re-run saw version 2 (latest)
        assert observed_states == [1, 2]

    async def test_no_coalescing_when_sequential(self):
        """Sequential notifications both run fully (no lock contention)."""
        store = StateStore()
        view = _make_view(store)
        call_count = 0

        async def _fast_update(state):
            nonlocal call_count
            call_count += 1

        view.on_state_changed = _fast_update

        action = {"type": "TEST", "payload": {}, "source": None, "timestamp": "t"}

        await view._handle_state_notification(store.state, action)
        await view._handle_state_notification(store.state, action)

        assert call_count == 2

    async def test_pending_flag_cleared_after_rerun(self):
        """After the coalesced re-run completes, the pending flag is False."""
        store = StateStore()
        view = _make_view(store)
        barrier = asyncio.Event()

        async def _wait_once(state):
            if not barrier.is_set():
                barrier_copy = asyncio.Event()
                barrier.set()
                await asyncio.sleep(0.01)

        view.on_state_changed = _wait_once

        action = {"type": "TEST", "payload": {}, "source": None, "timestamp": "t"}
        task1 = asyncio.create_task(view._handle_state_notification(store.state, action))
        await asyncio.sleep(0)

        task2 = asyncio.create_task(view._handle_state_notification(store.state, action))
        await asyncio.sleep(0)

        await task1

        assert view._update_pending is False
        assert not view._update_lock.locked()

    async def test_a_render_closed_from_another_context_raises_nothing(self):
        """A pending render the garbage collector finalizes closes in a context
        other than the one it began in, and the reset of its lineage mark
        raised ValueError there. A destroyed render runs no cleanup: its task
        is held by its view, so it is only destroyed with the view or its
        loop, and the view's render state is left as it was."""
        store = StateStore()
        release = asyncio.Event()

        class _Waiting(StatefulView):
            async def on_state_changed(self, state):
                await release.wait()

        view = _make_view(store, cls=_Waiting)
        render = view._render_from_state()
        contextvars.copy_context().run(render.send, None)

        render.close()

        assert view._render_task is not None
        assert view._render_rounds_done < view._render_rounds


# // ========================================( ViewStore Preservation )======================================== // #


class TestClearItemsViewPreservation:
    """Verify clear_items() preserves _view on old items after send()."""

    def test_preserves_view_on_v1_items_after_send(self):
        """V1 buttons keep _view after clear_items() when view has a message."""
        store = StateStore()
        view = _make_view(store)
        btn = StatefulButton(label="Click")
        view.add_item(btn)
        assert btn.view is view

        view.clear_items()

        # Old button's _view preserved because view has _message
        assert btn.view is view
        # But the button is no longer in the view's children
        assert btn not in view.children

    def test_no_preservation_before_send(self):
        """Before send() (_message is None), clear_items() nulls _view normally."""
        store = StateStore()
        view = StatefulView(user_id=100, guild_id=200, state_store=store)
        btn = StatefulButton(label="Click")
        view.add_item(btn)

        view.clear_items()

        assert btn.view is None

    def test_preserves_view_on_v2_nested_items(self):
        """V2 buttons nested in Container > ActionRow keep _view after clear_items()."""
        store = StateStore()
        view = StatefulLayoutView(user_id=100, guild_id=200, state_store=store)
        view._message = MagicMock(id=999)
        view._message.edit = AsyncMock()

        btn = StatefulButton(label="Regenerate")
        action_row = discord.ui.ActionRow(btn)
        container = discord.ui.Container(action_row)
        view.add_item(container)

        # Container propagates _update_view to all children
        assert btn.view is view

        view.clear_items()

        # Nested button still has valid _view
        assert btn.view is view

    def test_new_items_get_correct_view_after_rebuild(self):
        """After clear + add, new items have _view=self and old items are orphaned."""
        store = StateStore()
        view = _make_view(store)
        old_btn = StatefulButton(label="Old")
        view.add_item(old_btn)

        view.clear_items()
        new_btn = StatefulButton(label="New")
        view.add_item(new_btn)

        # Both point to the same view
        assert old_btn.view is view
        assert new_btn.view is view
        # Only new button is in children
        assert new_btn in view.children
        assert old_btn not in view.children

    def test_returns_self_for_fluent_chaining(self):
        """clear_items() returns the view instance for fluent chaining."""
        store = StateStore()
        view = _make_view(store)
        result = view.clear_items()
        assert result is view


# // ========================================( Background Renders )======================================== // #


class TestBackgroundRendersThroughDispatch:
    """What a dispatch owes the views and subscribers it notifies, driven end to end.

    The acting view's render answers the click, so it lands before ``dispatch()``
    returns; every other listener is notified in the background and has drawn
    the newest state once the notifications are flushed. A plain subscriber is
    owed each action with the state it produced.
    """

    @staticmethod
    async def _boards(count):
        from cascadeui import card
        from cascadeui.state.singleton import get_store
        from cascadeui.testing import stub_interaction

        store = get_store()

        async def set_score(action, state):
            state = dict(state)
            state["application"] = {**state["application"], "score": action["payload"]["score"]}
            return state

        store._register_reducer("BOARD_SCORE_SET", set_score)

        class Board(StatefulLayoutView):
            owner_only = False
            subscribed_actions = frozenset({"BOARD_SCORE_SET"})

            def state_selector(self, state):
                return state["application"].get("score")

            def build_ui(self):
                self.clear_items()
                score = self.state_store.state["application"].get("score", 0)
                self.add_item(card(f"Score: {score}"))

        boards = []
        for i in range(count):
            board = Board(interaction=stub_interaction(user_id=1000 + i))
            await board.send()
            boards.append(board)
        return store, boards

    @staticmethod
    def _shows(board):
        return [c.content for c in board.walk_children() if hasattr(c, "content")][-1]

    async def test_the_acting_view_draws_before_dispatch_returns(self):
        store, boards = await self._boards(3)
        acting = boards[0]
        await acting.dispatch("BOARD_SCORE_SET", {"score": 7})
        assert acting.message.components and "Score: 7" in str(acting.message.components)

        await asyncio.wait_for(store._flush_notifications(), 5)
        for board in boards:
            assert "Score: 7" in str(board.message.components)

    async def test_a_burst_of_changes_ends_on_the_newest_state(self):
        store, boards = await self._boards(4)
        for score in range(1, 6):
            await store.dispatch("BOARD_SCORE_SET", {"score": score})
        await asyncio.wait_for(store._flush_notifications(), 5)
        for board in boards:
            assert self._shows(board) == "Score: 5"
            assert "Score: 5" in str(board.message.components)

    async def test_a_value_changed_and_changed_back_is_drawn(self):
        """The selector's memo moves when a notification is scheduled, so a
        notification dropped instead of drawn would leave the message on the
        value in between for good."""
        store, boards = await self._boards(2)
        for score in (1, 2, 1):
            await store.dispatch("BOARD_SCORE_SET", {"score": score})
            await asyncio.wait_for(store._flush_notifications(), 5)
            for board in boards:
                assert f"Score: {score}" in str(board.message.components)
        await store.dispatch("BOARD_SCORE_SET", {"score": 2})
        await store.dispatch("BOARD_SCORE_SET", {"score": 1})
        await asyncio.wait_for(store._flush_notifications(), 5)
        for board in boards:
            assert "Score: 1" in str(board.message.components)

    async def test_a_plain_subscriber_hears_every_action_with_its_state(self):
        store, _ = await self._boards(2)
        heard = []
        store.subscribe(
            "listener",
            lambda state, action: heard.append(
                (action["payload"]["score"], state["application"]["score"])
            ),
            action_filter={"BOARD_SCORE_SET"},
        )
        for score in (1, 2, 3):
            await store.dispatch("BOARD_SCORE_SET", {"score": score})
        await asyncio.wait_for(store._flush_notifications(), 5)
        assert heard == [(1, 1), (2, 2), (3, 3)]


class TestNotificationsMergeUntilTheyStart:
    """A view asked to render again before its notification has started renders once.

    The render reads the store's state when it runs, so the newest request
    stands for every one before it: the view draws the newest state, and each
    click that asked for the render is owed what it raises. A plain subscriber
    is not merged: it is owed each action with the state it produced.
    """

    @staticmethod
    async def _board():
        from cascadeui import card
        from cascadeui.state.singleton import get_store
        from cascadeui.testing import stub_interaction

        store = get_store()

        async def set_score(action, state):
            state = dict(state)
            state["application"] = {**state["application"], "score": action["payload"]["score"]}
            return state

        async def note(action, state):
            return state

        store._register_reducer("BOARD_SCORE_SET", set_score)
        store._register_reducer("BOARD_NOTE", note)

        class Board(StatefulLayoutView):
            owner_only = False
            subscribed_actions = frozenset({"BOARD_SCORE_SET", "BOARD_NOTE"})
            builds = 0
            fail = False

            def build_ui(self):
                type(self).builds += 1
                if type(self).fail:
                    raise ValueError("board build failed")
                self.clear_items()
                score = self.state_store.state["application"].get("score", 0)
                self.add_item(card(f"Score: {score}"))

        board = Board(interaction=stub_interaction(user_id=1000))
        await board.send()
        Board.builds = 0
        return store, board

    @staticmethod
    async def _same_turn(store, *scores):
        """Dispatch each score from a task of its own, all in one turn of the loop."""
        await asyncio.gather(*(store.dispatch("BOARD_SCORE_SET", {"score": s}) for s in scores))

    async def test_requests_made_before_the_render_starts_render_once(self):
        store, board = await self._board()
        store.enable_perf()
        await asyncio.gather(
            store.dispatch("BOARD_SCORE_SET", {"score": 1}),
            store.dispatch("BOARD_SCORE_SET", {"score": 2}),
            store.dispatch("BOARD_NOTE", {}),
        )
        await asyncio.wait_for(store._flush_notifications(), 5)
        assert type(board).builds == 1
        assert "Score: 2" in str(board.message.components)
        # One sample per render, naming the newest action it stands for.
        samples = [s for s in store._notify_samples if s["subscriber_id"] == board.id]
        assert [s["action"] for s in samples] == ["BOARD_NOTE"]

    async def test_each_click_that_asked_is_owed_the_render_error(self):
        from cascadeui.utils.errors import _CLICK_ERRORS, _ClickErrors

        store, board = await self._board()
        type(board).fail = True
        first, second = _ClickErrors(), _ClickErrors()

        async def dispatch_for(click, score):
            _CLICK_ERRORS.set((click,))
            await store.dispatch("BOARD_SCORE_SET", {"score": score})

        await asyncio.gather(dispatch_for(first, 1), dispatch_for(second, 2))
        await asyncio.wait_for(store._flush_notifications(), 5)
        assert type(board).builds == 1
        assert [str(e) for e in first.errors] == ["board build failed"]
        assert [str(e) for e in second.errors] == ["board build failed"]

    async def test_a_plain_subscriber_is_owed_each_request(self):
        store, _ = await self._board()
        heard = []
        store.subscribe(
            "listener",
            lambda state, action: heard.append(
                (action["payload"]["score"], state["application"]["score"])
            ),
            action_filter={"BOARD_SCORE_SET"},
        )
        await self._same_turn(store, 1, 2)
        await asyncio.wait_for(store._flush_notifications(), 5)
        assert sorted(heard) == [(1, 1), (2, 2)]

    async def test_a_notification_cancelled_before_it_started_takes_no_later_request(self):
        store, board = await self._board()
        await store.dispatch("BOARD_SCORE_SET", {"score": 1})
        assert board.id in store._renders._pending
        store._renders._pending[board.id].task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await self._same_turn(store, 2)
        await asyncio.wait_for(store._flush_notifications(), 5)
        assert "Score: 2" in str(board.message.components)
        assert board.id not in store._renders._pending

    def test_a_notification_whose_loop_closed_takes_no_later_request(self):
        import inspect

        held = {}

        async def first():
            store, board = await self._board()
            held.update(store=store, board=board)
            await store.dispatch("BOARD_SCORE_SET", {"score": 1})
            # The loop stops before the notification takes its first step.
            asyncio.get_running_loop().stop()
            await asyncio.Event().wait()

        loop = asyncio.new_event_loop()
        try:
            with pytest.raises(RuntimeError, match="stopped before Future completed"):
                loop.run_until_complete(first())
        finally:
            for task in asyncio.all_tasks(loop):
                coro = task.get_coro()
                if inspect.getcoroutinestate(coro) == inspect.CORO_CREATED:
                    coro.close()
            loop.close()
        store, board = held["store"], held["board"]
        assert board.id in store._renders._pending

        async def second():
            await store.dispatch("BOARD_SCORE_SET", {"score": 2})
            await asyncio.wait_for(store._flush_notifications(), 5)

        asyncio.run(second())
        assert "Score: 2" in str(board.message.components)


class TestBackgroundRendersTakeTurns:
    """Background renders start a few at a time, the channels taking turns.

    At most ``per_lane`` run for the messages of one channel and ``at_once``
    in all; the rest wait, and a channel with many waiting does not hold up
    another. A close starts its view's waiting render at once.
    """

    @staticmethod
    async def _panels(*channels, held=None):
        """One sent panel per channel given; each render records its channel and waits for ``gate``.

        ``held`` names the panels that wait; every panel waits when it is ``None``.
        """
        from types import SimpleNamespace

        from cascadeui.state.singleton import get_store
        from cascadeui.testing import stub_interaction

        store = get_store()

        async def note(action, state):
            return state

        store._register_reducer("PANEL_NOTE", note)
        run = SimpleNamespace(
            store=store, gate=asyncio.Event(), started=[], finished=[], running={}, most={}
        )

        class Panel(StatefulLayoutView):
            owner_only = False
            subscribed_actions = frozenset({"PANEL_NOTE"})

            def build_ui(self):
                self.clear_items()
                self.add_item(discord.ui.TextDisplay("panel"))

            async def on_state_changed(self, state):
                channel = self.message.channel.id
                run.started.append(channel)
                run.running[channel] = run.running.get(channel, 0) + 1
                run.most[channel] = max(run.most.get(channel, 0), run.running[channel])
                if held is None or self in held:
                    await run.gate.wait()
                # A render ends a turn after it starts, so one just started is not yet done.
                await asyncio.sleep(0)
                run.running[channel] -= 1
                run.finished.append(channel)

        run.panels = []
        for i, channel in enumerate(channels):
            panel = Panel(interaction=stub_interaction(user_id=3000 + i))
            await panel.send()
            panel.message.channel = discord.Object(id=channel)
            run.panels.append(panel)
        return run

    @staticmethod
    async def _settle():
        for _ in range(5):
            await asyncio.sleep(0)

    async def test_a_channel_runs_at_most_two_renders(self):
        run = await self._panels(10, 10, 10, 20)
        try:
            await run.store.dispatch("PANEL_NOTE", {})
            await self._settle()
            assert sorted(run.started) == [10, 10, 20]
        finally:
            run.gate.set()
            await asyncio.wait_for(run.store._flush_notifications(), 5)
        assert sorted(run.finished) == [10, 10, 10, 20]
        assert run.most == {10: 2, 20: 1}

    async def test_private_panels_are_paced_apart_from_their_channel(self):
        """A message only a token reaches is edited through its interaction, not the channel."""
        run = await self._panels(10, 10, 10)
        for panel in run.panels:
            panel._ephemeral = True
        try:
            await run.store.dispatch("PANEL_NOTE", {})
            await self._settle()
            assert run.started == [10, 10, 10]
        finally:
            run.gate.set()
            await asyncio.wait_for(run.store._flush_notifications(), 5)
        # Each was running when the flush began, so the flush waited for it.
        assert run.finished == [10, 10, 10]

    async def test_no_more_than_at_once_run_in_all(self):
        run = await self._panels(10, 20, 30)
        run.store._renders.at_once = 2
        try:
            await run.store.dispatch("PANEL_NOTE", {})
            await self._settle()
            assert run.started == [10, 20]
        finally:
            run.gate.set()
            await asyncio.wait_for(run.store._flush_notifications(), 5)
        # The flush waits for the one still waiting when it began.
        assert sorted(run.finished) == [10, 20, 30]

    async def test_the_drain_reads_a_wide_fan_out_about_once(self, monkeypatch):
        """It filtered every waiting render on each pass, and with renders
        starting a few at a time a fan-out to thousands cost a pass per start."""
        run = await self._panels(*range(100, 300))
        run.store._renders.at_once = 1
        run.gate.set()
        reads = []
        over = type(run.store._renders).over

        def counted(entry):
            reads.append(1)
            return over(entry)

        monkeypatch.setattr(type(run.store._renders), "over", staticmethod(counted))
        await run.store.dispatch("PANEL_NOTE", {})
        await asyncio.wait_for(run.store._flush_notifications(), 5)

        assert len(run.finished) == 200
        assert len(reads) < 4 * 200

    async def test_a_quiet_channel_does_not_wait_for_a_busy_one(self):
        run = await self._panels(10, 10, 10, 20)
        run.store._renders.at_once = 1
        run.store._renders.per_lane = 64
        run.gate.set()
        await run.store.dispatch("PANEL_NOTE", {})
        await asyncio.wait_for(run.store._flush_notifications(), 5)
        assert run.started == [10, 10, 20, 10]

    @pytest.mark.parametrize("bound", ["per_lane", "at_once"])
    async def test_a_render_that_never_ends_gives_its_place_up(self, bound, caplog, monkeypatch):
        """A hung database call held its place for good, and its neighbours went quiet."""
        from cascadeui.state import _scheduler

        monkeypatch.setattr(_scheduler, "_PLACE_SECONDS", 0.05)
        monkeypatch.setattr(_scheduler, "_LONG_RENDER_WARNED", set())
        holder = []
        channels = (10, 10, 10) if bound == "per_lane" else (10, 20, 30)
        run = await self._panels(*channels, held=holder)
        holder.extend(run.panels[:2])
        if bound == "at_once":
            run.store._renders.at_once = 2
        try:
            with caplog.at_level(logging.WARNING, logger="cascadeui.state._scheduler"):
                await run.store.dispatch("PANEL_NOTE", {})
                await self._settle()
                assert run.started == list(channels[:2])
                await until(lambda: run.finished)
            assert run.finished == [channels[2]]
            named = [r.getMessage() for r in caplog.records if "no longer wait" in r.getMessage()]
            assert len(named) == 1 and "Panel" in named[0]
        finally:
            run.gate.set()
            await asyncio.wait_for(run.store._flush_notifications(), 5)
        # They ran on, and each gave its place back once.
        assert len(run.finished) == 3
        await self._settle()
        assert run.store._renders._running == 0 and not run.store._renders._lanes

    async def test_a_place_given_up_is_not_given_back_again(self, monkeypatch):
        """The late end of a render that gave its place up frees no room for a third."""
        from cascadeui.state import _scheduler

        monkeypatch.setattr(_scheduler, "_PLACE_SECONDS", 0.05)
        run = await self._panels(10, 10, 10)
        run.store._renders.per_lane = 1
        late, order = asyncio.Event(), []

        async def slow(state):
            order.append("slow")
            await late.wait()
            order.append("slow ended")

        run.panels[0].on_state_changed = slow
        try:
            await run.store.dispatch("PANEL_NOTE", {})
            await self._settle()
            # Only the first render outstays its place.
            monkeypatch.setattr(_scheduler, "_PLACE_SECONDS", 30.0)
            await until(lambda: run.started)
            late.set()
            await until(lambda: "slow ended" in order)
            await self._settle()
            assert run.started == [10]
        finally:
            late.set()
            run.gate.set()
            await asyncio.wait_for(run.store._flush_notifications(), 5)
        assert run.finished == [10, 10]

    async def test_a_close_starts_its_waiting_render_at_once(self, caplog, monkeypatch):
        from cascadeui.views import _loading

        monkeypatch.setattr(_loading, "_QUEUED_RENDER_WAIT_SECONDS", 1.0)
        holder = []
        run = await self._panels(10, 20, held=holder)
        holder.append(run.panels[0])
        run.store._renders.at_once = 1
        try:
            await run.store.dispatch("PANEL_NOTE", {})
            await self._settle()
            assert run.started == [10]
            with caplog.at_level(logging.WARNING, logger="cascadeui"):
                await asyncio.wait_for(run.panels[1].exit(), 5)
            assert run.finished == [20]
            assert not [r for r in caplog.records if "went on without it" in r.getMessage()]
        finally:
            run.gate.set()
            await asyncio.wait_for(run.store._flush_notifications(), 5)

    def test_a_render_running_when_its_loop_closed_holds_no_room(self):
        import inspect

        held = {}

        async def first():
            run = held["run"] = await self._panels(10, 20, held=[])
            run.store._renders.at_once = 1
            run.panels[0].on_state_changed = lambda state: asyncio.Event().wait()
            await run.store.dispatch("PANEL_NOTE", {})
            await self._settle()
            # The loop stops with the first render running and the second waiting.
            asyncio.get_running_loop().stop()
            await asyncio.Event().wait()

        loop = asyncio.new_event_loop()
        try:
            with pytest.raises(RuntimeError, match="stopped before Future completed"):
                loop.run_until_complete(first())
        finally:
            for task in asyncio.all_tasks(loop):
                coro = task.get_coro()
                if inspect.getcoroutinestate(coro) == inspect.CORO_CREATED:
                    coro.close()
            loop.close()
        run = held["run"]
        run.started.clear()

        async def second():
            await run.store.dispatch("PANEL_NOTE", {})
            await asyncio.wait_for(run.store._flush_notifications(), 5)

        asyncio.run(second())
        assert run.started == [20]

    def test_the_bounds_are_the_ones_the_guide_states(self):
        from cascadeui.state import _scheduler

        assert (_scheduler._RENDERS_AT_ONCE, _scheduler._RENDERS_PER_LANE) == (32, 2)
        assert _scheduler._PLACE_SECONDS == 30.0


class TestABackgroundRenderKeepsItsPlace:
    """A background render is numbered when it is asked for, not when it starts.

    It may wait for its channel's turn while the view renders otherwise; a
    part of the message a render asked for later set stays as that render left
    it, as for every render made later than it was asked for.
    """

    async def test_content_set_after_the_render_was_asked_for_stays(self):
        from cascadeui.testing import stub_interaction

        run = await TestBackgroundRendersTakeTurns._panels(10)
        run.store._renders.at_once = 1

        class Board(StatefulView):
            owner_only = False
            subscribed_actions = frozenset({"PANEL_NOTE"})

            def build_ui(self):
                return {"embed": discord.Embed(title="From state")}

        board = Board(interaction=stub_interaction(user_id=3100))
        await board.send()
        try:
            await run.store.dispatch("PANEL_NOTE", {})
            await TestBackgroundRendersTakeTurns._settle()
            # The panel holds the one slot, so the board's render waits.
            assert run.store._renders.waits(board.id)
            await board.refresh(embed=discord.Embed(title="Final"))
        finally:
            run.gate.set()
            await asyncio.wait_for(run.store._flush_notifications(), 5)
        assert [e.title for e in board.message.embeds] == ["Final"]

    async def test_a_merged_render_takes_the_newest_number(self):
        from cascadeui.testing import stub_interaction

        run = await TestBackgroundRendersTakeTurns._panels(10)
        run.store._renders.at_once = 1

        class Board(StatefulView):
            owner_only = False
            subscribed_actions = frozenset({"PANEL_NOTE"})

            def build_ui(self):
                return {"embed": discord.Embed(title="From state")}

        board = Board(interaction=stub_interaction(user_id=3101))
        await board.send()
        try:
            await run.store.dispatch("PANEL_NOTE", {})
            await TestBackgroundRendersTakeTurns._settle()
            await board.refresh(embed=discord.Embed(title="Final"))
            # Asked for again after that refresh: the render stands for this request too.
            await run.store.dispatch("PANEL_NOTE", {})
        finally:
            run.gate.set()
            await asyncio.wait_for(run.store._flush_notifications(), 5)
        assert [e.title for e in board.message.embeds] == ["From state"]


class TestABlockedBotPausesBackgroundRenders:
    """A 429 with no ``Via`` header means Cloudflare blocked the bot: every request fails.

    Background renders then start nothing until the block's end, so a
    broadcast does not knock thousands of times on a closed door. A
    ``discord.RateLimited`` is one bucket's wait, usually one channel's, and
    holds back only the view it hit.
    """

    @staticmethod
    def _blocked(retry_after):
        response = MagicMock(status=429, reason="Too Many Requests")
        response.headers = {"Retry-After": str(retry_after)}
        return discord.HTTPException(response, "You are being blocked")

    @staticmethod
    async def _refused(view, error):
        """Have Discord refuse one edit of ``view`` with ``error``; later edits land."""
        stub = type(view.message)
        landed, target = stub.edit, view.message

        async def edit(self, **kwargs):
            if self is target:
                raise error
            return await landed(self, **kwargs)

        stub.edit = edit
        try:
            view.add_item(discord.ui.TextDisplay("changed"))
            await view.refresh()
        finally:
            stub.edit = landed

    async def test_a_blocked_bot_starts_no_background_render_until_the_block_ends(self):
        run = await TestBackgroundRendersTakeTurns._panels(10, 20, held=[])
        hit, other = run.panels
        await self._refused(hit, self._blocked(60))
        renders = run.store._renders
        try:
            await run.store.dispatch("PANEL_NOTE", {})
            await TestBackgroundRendersTakeTurns._settle()
            assert run.started == []
            assert renders.waits(other.id)
        finally:
            renders._resume.cancel()
            renders._end_pause()
            await asyncio.wait_for(run.store._flush_notifications(), 5)
        assert sorted(run.finished) == [10, 20]

    async def test_background_renders_start_again_when_the_block_ends(self):
        run = await TestBackgroundRendersTakeTurns._panels(10, 20, held=[])
        await self._refused(run.panels[0], self._blocked(60))
        await run.store.dispatch("PANEL_NOTE", {})
        renders = run.store._renders
        assert renders.waits(run.panels[1].id)
        # The timer's own callback, as it fires when the block ends.
        ended = renders._resume._callback
        renders._resume.cancel()
        ended()
        await until(lambda: sorted(run.finished) == [10, 20], timeout=5)

    async def test_a_longer_block_extends_the_pause_and_a_shorter_one_does_not_cut_it(self):
        run = await TestBackgroundRendersTakeTurns._panels(10)
        renders = run.store._renders
        renders.pause_for(60)
        first = renders._resume
        renders.pause_for(1)
        assert renders._resume is first
        renders.pause_for(120)
        assert renders._resume is not first and first.cancelled()
        renders._resume.cancel()
        renders._end_pause()

    async def test_a_flush_during_a_pause_waits_without_spinning(self, monkeypatch):
        """It polled the loop with no wait until the pause ended, minutes for a real block."""
        run = await TestBackgroundRendersTakeTurns._panels(10, held=[])
        run.store._renders.pause_for(0.2)
        await run.store.dispatch("PANEL_NOTE", {})
        waits, sleep = [], asyncio.sleep

        async def counted(delay, *args):
            waits.append(delay)
            await sleep(delay, *args)

        monkeypatch.setattr(asyncio, "sleep", counted)
        await asyncio.wait_for(run.store._flush_notifications(), 5)

        assert run.finished == [10]
        assert len(waits) < 50

    async def test_a_close_does_not_wait_for_the_block_to_end(self, caplog, monkeypatch):
        from cascadeui.views import _loading

        monkeypatch.setattr(_loading, "_QUEUED_RENDER_WAIT_SECONDS", 1.0)
        run = await TestBackgroundRendersTakeTurns._panels(10, held=[])
        renders = run.store._renders
        renders.pause_for(60)
        try:
            await run.store.dispatch("PANEL_NOTE", {})
            with caplog.at_level(logging.WARNING, logger="cascadeui"):
                await asyncio.wait_for(run.panels[0].exit(), 5)
            assert run.finished == [10]
            assert not [r for r in caplog.records if "went on without it" in r.getMessage()]
        finally:
            renders._resume.cancel()
            renders._end_pause()

    async def test_a_rate_limited_bucket_holds_back_only_its_own_view(self):
        run = await TestBackgroundRendersTakeTurns._panels(10, 20, held=[])
        await self._refused(run.panels[0], discord.RateLimited(60))
        assert run.store._renders._resume is None
        await run.store.dispatch("PANEL_NOTE", {})
        await asyncio.wait_for(run.store._flush_notifications(), 5)
        assert sorted(run.finished) == [10, 20]
