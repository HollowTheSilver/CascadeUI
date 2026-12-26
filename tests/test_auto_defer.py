"""Tests for auto-defer safety net on StatefulView."""

import asyncio
import functools
import io
import logging
import time
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord
import pytest
from helpers import (
    confirm_screen,
    forget_screen,
)
from helpers import make_interaction as _make_interaction
from helpers import (
    refused_by_closed_session,
    reuse_file,
    schedule_bounded_waits_as_before_312,
    still_clock,
    until,
)

from cascadeui.components.inputs import Modal, TextInput
from cascadeui.state.singleton import get_store
from cascadeui.utils.responses import open_modal_safe, respond_safe
from cascadeui.views.base import RenderOutcome
from cascadeui.views.view import StatefulView


def _make_item(callback, view):
    """A button on ``view`` whose click runs ``callback``.

    On the view because a click is judged against the control the view holds:
    a control it does not hold is dropped, unrun.
    """
    item = discord.ui.Button(label="Go")
    item.callback = callback
    if isinstance(view, discord.ui.LayoutView):
        view.add_item(discord.ui.ActionRow(item))
    else:
        view.add_item(item)
    return item


def _http_error(status, code):
    """Build a ``discord.HTTPException`` carrying a specific status/code.

    The post-callback defer classifies errors by ``code`` (40060 is the
    benign already-acknowledged race), so tests need to control it directly.
    """

    class _Err(discord.HTTPException):
        def __init__(self):
            Exception.__init__(self, str(status))
            self.status = status
            self.code = code
            self.retry_after = 0

    return _Err()


# // ========================================( Timer Fires )======================================== // #


class TestAckBackstopRecordsWhatItCosts:
    """Three outcomes, each recorded to match what it costs.

    The fired branch is the one worth a line: the handler used its whole
    budget and the interaction was rescued rather than lost, which is the
    state a surface passes through on its way to expiring and the only
    one that shows up while the user still sees everything working.
    """

    async def test_a_fired_backstop_names_the_surface(self, caplog):
        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 0.05
        view.owner_only = False
        interaction = _make_interaction(is_done=False)

        async def slow_callback(inter):
            await until(lambda: inter.response.defer.await_count)

        with caplog.at_level(logging.INFO, logger="cascadeui.views._interaction"):
            await view._scheduled_task(_make_item(slow_callback, view), interaction)

        interaction.response.defer.assert_called_once_with()
        assert "Auto-defer backstop acked for StatefulView" in caplog.text

    async def test_a_failed_backstop_names_the_error(self, caplog):
        """The failure line named the surface alone, so a defer refused as
        already answered (a send raced it) read like any other failure."""
        from cascadeui.utils.responses import ack_backstop

        interaction = _make_interaction(is_done=False)
        interaction.response.defer = AsyncMock(side_effect=_http_error(400, 40060))
        log = logging.getLogger("cascadeui.test_backstop")

        with caplog.at_level(logging.DEBUG, logger="cascadeui.test_backstop"):
            acked = await ack_backstop(interaction, 0, owner="Panel", log=log)

        assert acked is False
        assert "Auto-defer failed for interaction in Panel: status=400 code=40060" in caplog.text

    async def test_a_failure_that_is_not_discords_is_named_by_its_type(self, caplog):
        """``status=? code=?`` told nothing about an error with neither."""
        from cascadeui.utils.responses import ack_backstop

        interaction = _make_interaction(is_done=False)
        interaction.response.defer = AsyncMock(side_effect=RuntimeError("Session is closed"))
        log = logging.getLogger("cascadeui.test_backstop")

        with caplog.at_level(logging.DEBUG, logger="cascadeui.test_backstop"):
            await ack_backstop(interaction, 0, owner="Panel", log=log)

        assert "in Panel: RuntimeError: Session is closed" in caplog.text

    @staticmethod
    def _panel():
        from cascadeui import StatefulButton

        class Panel(StatefulView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.add_item(StatefulButton(label="Repost", callback=self.repost))
                self.add_item(StatefulButton(label="Members", callback=self.members))

            async def repost(self, interaction):
                await until(lambda: interaction.response.defer.await_count)

            async def members(self, interaction):
                pass

        view = Panel(interaction=_make_interaction())
        view.auto_defer_delay = 0.05
        return view, {c.label: c for c in view.children}

    async def test_a_fired_backstop_names_the_control_among_several(self, caplog):
        """A view with several handlers logged its class alone, so the slow
        handler could not be told from the others."""
        view, controls = self._panel()

        with caplog.at_level(logging.INFO, logger="cascadeui.views._interaction"):
            await view._scheduled_task(controls["Repost"], _make_interaction(is_done=False))

        lines = [r.getMessage() for r in caplog.records if "backstop acked" in r.getMessage()]
        assert len(lines) == 1, lines
        assert "Panel.repost)" in lines[0] and "members" not in lines[0]

    async def test_a_failed_trailing_ack_names_the_control(self, caplog):
        view, controls = self._panel()
        interaction = _make_interaction(is_done=False)
        interaction.response.defer.side_effect = _http_error(500, 0)

        with caplog.at_level(logging.WARNING, logger="cascadeui.views._interaction"):
            await view._scheduled_task(controls["Members"], interaction)

        lines = [r.getMessage() for r in caplog.records if "Post-callback defer" in r.getMessage()]
        assert len(lines) == 1, lines
        assert "Panel.members)" in lines[0] and "repost" not in lines[0]

    def test_a_raw_discord_button_is_named_by_its_label(self):
        """A plain discord.py button runs discord.py's own no-op callback,
        whose name says nothing about the view, so it was named ``Item.callback``."""
        view = StatefulView(interaction=_make_interaction())
        button = discord.ui.Button(label="Go", custom_id="go")

        assert view._click_owner(button) == "StatefulView ('Go')"

    async def test_a_toggle_without_a_callback_names_its_view(self, caplog):
        """A ToggleButton with no callback acknowledges the click itself, and
        that line named only the button's class, not the view it sits on."""
        from cascadeui import ToggleButton

        view = StatefulView(interaction=_make_interaction())
        view.owner_only = False
        toggle = ToggleButton(label="Mute")
        view.add_item(toggle)
        interaction = _make_interaction(is_done=False)
        interaction.response.defer.side_effect = _http_error(500, 0)

        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            await view._scheduled_task(toggle, interaction)

        lines = [r.getMessage() for r in caplog.records if "Post-callback defer" in r.getMessage()]
        assert lines, "the failed acknowledgement logged nothing"
        assert all("StatefulView (" in line for line in lines), lines

    async def test_a_cancelled_backstop_stays_silent(self, caplog):
        """The healthy path is every click that answers in time; a line
        here would be one per interaction."""
        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 0.30
        view.owner_only = False
        interaction = _make_interaction(is_done=False)

        async def prompt_callback(inter):
            await inter.response.defer()

        with caplog.at_level(logging.DEBUG, logger="cascadeui.views._interaction"):
            await view._scheduled_task(_make_item(prompt_callback, view), interaction)

        assert "Auto-defer backstop acked" not in caplog.text


class TestTheBackstopCountsFromTheClick:
    """Discord's 3 seconds start when the person clicks, not when the library
    starts handling the click. The backstop counted ``auto_defer_delay`` from
    its own start, so a click that waited (a busy event loop, a slow gateway)
    was acknowledged past the deadline."""

    @staticmethod
    async def _slept(interaction, delay, **kwargs):
        """The sleep ``ack_backstop`` asked for, without sleeping it."""
        from cascadeui.utils import responses

        slept = []

        async def record(seconds, *args, **kw):
            slept.append(seconds)

        with patch.object(responses.asyncio, "sleep", record):
            await responses.ack_backstop(interaction, delay, owner="Panel", **kwargs)
        return slept[0]

    @pytest.fixture
    def held(self, monkeypatch):
        """The wall clock a click's age is read from, stopped, so a stall between a click and its reading costs nothing."""
        now = discord.utils.utcnow()
        monkeypatch.setattr(discord.utils, "utcnow", lambda: now)

    @staticmethod
    def _clock_agrees():
        """A host whose clock reads as Discord's, learned from earlier clicks: offset exactly 0."""
        from cascadeui.utils import responses

        responses._note_click_age(0.0)

    @classmethod
    async def _clicks_seen(cls, ahead=0.0, count=3):
        """Clicks a running host has handled, ``ahead`` seconds being its clock's lead on Discord's."""
        import datetime

        for _ in range(count):
            quiet = _make_interaction(is_done=False)
            quiet.created_at = discord.utils.utcnow() - datetime.timedelta(seconds=ahead)
            await cls._slept(quiet, 2.5)

    async def test_a_host_clock_far_ahead_still_waits_the_whole_delay(self, held):
        """Every click read as older than the deadline on a host 2.6 s ahead, so each
        was acknowledged at once and a modal opened from it was refused."""
        import datetime

        await self._clicks_seen(ahead=2.6)
        interaction = _make_interaction(is_done=False)
        interaction.created_at = discord.utils.utcnow() - datetime.timedelta(seconds=2.6)

        assert await self._slept(interaction, 2.5) == pytest.approx(2.5, abs=0.05)

    async def test_a_host_clock_stepped_ahead_is_learned_again(self, held):
        """Ages seen before the clock moved stop counting once the window passes them."""
        import datetime

        from cascadeui.utils import responses

        now = [time.monotonic()]
        wall = time.time() - now[0]
        # The clock drifts ahead, as a slow time sync moves it, with no jump to notice.
        with (
            patch.object(responses.time, "monotonic", lambda: now[0]),
            patch.object(responses.time, "time", lambda: now[0] + wall),
        ):
            await self._clicks_seen(ahead=0.0)
            now[0] += responses._CLOCK_WINDOW_SECONDS + 1
            await self._clicks_seen(ahead=2.6)
            interaction = _make_interaction(is_done=False)
            interaction.created_at = discord.utils.utcnow() - datetime.timedelta(seconds=2.6)

            assert await self._slept(interaction, 2.5) == pytest.approx(2.5, abs=0.05)

    async def test_a_host_clock_set_ahead_is_noticed_at_the_next_click(self, held):
        """A time sync moved the clock 5 s, every click then read 5 s old for ten
        minutes, and each was acknowledged at once, so no modal could open."""
        import datetime

        from cascadeui.utils import responses

        await self._clicks_seen(ahead=0.0)
        real = time.time
        with patch.object(responses.time, "time", lambda: real() + 5.0):
            interaction = _make_interaction(is_done=False)
            interaction.created_at = discord.utils.utcnow() - datetime.timedelta(seconds=5.0)

            assert await self._slept(interaction, 2.5) == pytest.approx(2.5, abs=0.05)

    async def test_a_click_that_waited_on_a_host_ahead_counts_only_the_wait(self, held):
        import datetime

        await self._clicks_seen(ahead=1.0)
        interaction = _make_interaction(is_done=False)
        interaction.created_at = discord.utils.utcnow() - datetime.timedelta(seconds=2.5)

        assert await self._slept(interaction, 2.5) == pytest.approx(1.0, abs=0.05)

    async def test_an_old_click_is_acknowledged_sooner(self):
        import datetime

        self._clock_agrees()
        interaction = _make_interaction(is_done=False)
        # Bracketed by the wall clock the age is read from, exact at any resolution.
        before = discord.utils.utcnow()
        interaction.created_at = before - datetime.timedelta(seconds=2.0)
        waited = await self._slept(interaction, 2.5)
        after = discord.utils.utcnow()

        assert 0.5 - (after - before).total_seconds() <= waited <= 0.5

    async def test_a_click_older_than_the_delay_is_acknowledged_at_once(self):
        import datetime

        self._clock_agrees()
        interaction = _make_interaction(is_done=False)
        interaction.created_at = discord.utils.utcnow() - datetime.timedelta(seconds=4)

        assert await self._slept(interaction, 2.5) == 0

    async def test_an_interaction_with_no_creation_time_waits_the_whole_delay(self):
        interaction = _make_interaction(is_done=False)

        assert await self._slept(interaction, 2.5) == 2.5

    async def test_a_creation_time_ahead_of_this_clock_waits_the_whole_delay(self):
        """This machine's clock behind Discord's makes a click look newer than
        it is; it is never read as more time than the delay."""
        import datetime

        interaction = _make_interaction(is_done=False)
        interaction.created_at = discord.utils.utcnow() + datetime.timedelta(seconds=5)

        assert await self._slept(interaction, 2.5) == 2.5

    async def test_a_send_counts_from_the_earlier_of_the_click_and_its_start(self):
        """The send pipeline gave the backstop what was left since ``send()``
        began; the command's interaction is older than that."""
        import datetime

        self._clock_agrees()
        loop = asyncio.get_running_loop()
        # Each case is bracketed by the clock the code reads (the click's age
        # by the wall clock, the send's start by the loop's), so the bounds
        # hold at any clock resolution. ``ulp`` absorbs float rounding only: the
        # code and the bracket subtract the same instants in different orders.
        ulp = 1e-9
        interaction = _make_interaction(is_done=False)
        before = discord.utils.utcnow()
        interaction.created_at = before - datetime.timedelta(seconds=2.0)
        began = loop.time() - 1.0
        waited = await self._slept(interaction, 2.5, since=began)
        after = discord.utils.utcnow()
        assert 0.5 - (after - before).total_seconds() - ulp <= waited <= 0.5 + ulp

        no_stamp = _make_interaction(is_done=False)
        before = loop.time()
        began = before - 1.0
        waited = await self._slept(no_stamp, 2.5, since=began)
        after = loop.time()
        assert 1.5 - (after - before) - ulp <= waited <= 1.5 + ulp

    async def test_a_click_on_a_view_is_timed_from_the_click(self):
        """The view's own timer goes through the same rule."""
        import datetime

        from cascadeui.utils import responses

        self._clock_agrees()
        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 2.5
        interaction = _make_interaction(is_done=False)
        interaction.created_at = discord.utils.utcnow() - datetime.timedelta(seconds=4)
        slept = []

        async def record(seconds, *args, **kw):
            slept.append(seconds)

        with patch.object(responses.asyncio, "sleep", record):
            await view._auto_defer_timer(interaction)

        assert slept == [0]
        interaction.response.defer.assert_called_once_with()


class TestAutoDeferFires:
    """Auto-defer timer fires when callbacks take longer than the delay threshold."""

    async def test_timer_defers_slow_callback(self):
        """Auto-defer fires when callback hasn't responded in time."""
        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 0.05  # 50ms for fast tests
        view.owner_only = False

        interaction = _make_interaction(is_done=False)

        # A callback still running when the timer acknowledges the click
        async def slow_callback(inter):
            await until(lambda: inter.response.defer.await_count)

        item = _make_item(slow_callback, view)
        await view._scheduled_task(item, interaction)

        interaction.response.defer.assert_called_once_with()

    async def test_timer_defers_without_ephemeral(self):
        """Auto-defer calls defer() without ephemeral (component interactions ignore it)."""
        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 0.05
        view.owner_only = False

        interaction = _make_interaction(is_done=False)

        async def slow_callback(inter):
            await until(lambda: inter.response.defer.await_count)

        item = _make_item(slow_callback, view)
        await view._scheduled_task(item, interaction)

        interaction.response.defer.assert_called_once_with()

    async def test_custom_delay_honored(self):
        """A shorter auto_defer_delay fires sooner."""
        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 0.02
        view.owner_only = False

        interaction = _make_interaction(is_done=False)
        fired = False

        original_defer = interaction.response.defer

        async def tracking_defer(**kwargs):
            nonlocal fired
            fired = True
            return await original_defer(**kwargs)

        interaction.response.defer = tracking_defer

        async def slow_callback(inter):
            await until(lambda: fired, timeout=2)

        item = _make_item(slow_callback, view)
        await view._scheduled_task(item, interaction)

        assert fired


# // ========================================( Timer Arms Before Checks )======================================== // #


class TestAutoDeferArmsBeforeChecks:
    """The auto-defer timer is armed before ``interaction_check``, so a slow
    access-control check (an uncached ``guild.fetch_member`` in a role-based
    override) still gets an ack backstop inside the 3s window.
    """

    async def test_timer_fires_during_slow_interaction_check(self):
        """A slow ``interaction_check`` triggers the auto-defer timer while the
        check is still running, proving the timer is armed before the check.

        Under the old ordering (timer armed after the checks) no timer exists
        while the check runs, so the check's wait for ``defer`` times out.
        """

        class SlowCheckView(StatefulView):
            async def interaction_check(self, interaction):
                # Simulate an uncached member/role lookup on the 3s clock.
                await until(lambda: interaction.response.defer.await_count)
                # Record whether the timer already acked mid-check.
                self._deferred_during_check = interaction.response.defer.called
                return True

        view = SlowCheckView(interaction=_make_interaction())
        view.auto_defer_delay = 0.05  # the check waits for it
        view.owner_only = False
        view._deferred_during_check = None

        interaction = _make_interaction(is_done=False)

        async def fast_callback(inter):
            pass

        item = _make_item(fast_callback, view)
        await view._scheduled_task(item, interaction)

        assert view._deferred_during_check is True

    async def test_rejected_check_still_acks_via_post_callback_defer(self):
        """A silent-False check (an override that rejects without responding)
        now leaves the interaction acked, not stranded: the widened finally
        posts a defer once the check returns False.
        """

        class RejectView(StatefulView):
            async def interaction_check(self, interaction):
                return False  # reject, send nothing

        view = RejectView(interaction=_make_interaction())
        view.auto_defer_delay = 10  # timer would not fire on its own
        view.owner_only = False

        interaction = _make_interaction(is_done=False)

        called = False

        async def callback(inter):
            nonlocal called
            called = True

        item = _make_item(callback, view)
        await view._scheduled_task(item, interaction)

        assert called is False  # rejected: callback never ran
        interaction.response.defer.assert_called_once()  # but the interaction was acked


# // ========================================( Ack First )======================================== // #


class TestAckFirst:
    """``ack_first`` acks the interaction before the checks and callback run,
    so a callback that synchronously blocks the loop still lands its ack.
    """

    async def test_ack_first_defers_before_callback(self):
        class _AckFirst(StatefulView):
            ack_first = True

        view = _AckFirst(interaction=_make_interaction())
        view.owner_only = False

        interaction = _make_interaction(is_done=False)

        async def flip_done(*args, **kwargs):
            interaction.response.is_done.return_value = True

        interaction.response.defer = AsyncMock(side_effect=flip_done)

        acked_before_callback = {}

        async def callback(inter):
            acked_before_callback["value"] = inter.response.is_done()

        item = _make_item(callback, view)
        await view._scheduled_task(item, interaction)

        assert acked_before_callback["value"] is True

    async def test_default_does_not_pre_defer(self):
        """The default (ack_first=False) leaves the response slot open for the
        callback, preserving the acting-view one-call refresh path.
        """
        view = StatefulView(interaction=_make_interaction())
        view.owner_only = False
        view.auto_defer_delay = 10  # timer would not fire during the fast callback

        interaction = _make_interaction(is_done=False)

        acked_before_callback = {}

        async def callback(inter):
            acked_before_callback["value"] = inter.response.is_done()

        item = _make_item(callback, view)
        await view._scheduled_task(item, interaction)

        assert acked_before_callback["value"] is False


# // ========================================( Post-Callback Defer )======================================== // #


class TestLibraryControlsAreAnswered:
    """With ``auto_defer`` off, a click on a control the library built is still
    answered: no code of the user's is there to answer it. A render the library
    ships answers it in one request; one that sends nothing (a dropdown re-pick,
    a wizard click from an earlier step) gets the library's own ack."""

    async def test_a_click_on_the_active_tab_is_answered(self):
        from discord.ui import Container, TextDisplay

        from cascadeui import TabLayoutView

        async def tab_a():
            return [Container(TextDisplay("A"))]

        async def tab_b():
            return [Container(TextDisplay("B"))]

        class _Tabs(TabLayoutView):
            auto_defer = False

        view = _Tabs(interaction=_make_interaction(), tabs={"A": tab_a, "B": tab_b})
        await view.on_load()
        message = MagicMock(id=5)
        message.edit = AsyncMock(return_value=message)
        view._message = message
        confirm_screen(view)
        tab = next(c for c in view.walk_children() if getattr(c, "label", None) == "A")
        interaction = _make_interaction(message=MagicMock(id=5))
        interaction.data = {"custom_id": tab.custom_id}

        await view._scheduled_task(tab, interaction)

        # The tab on screen is sent again as the answer, the one request the
        # click is owed, which puts back a screen a late edit changed.
        interaction.response.edit_message.assert_awaited_once()
        interaction.response.defer.assert_not_awaited()

    async def test_a_repick_of_the_selected_dropdown_option_is_answered(self):
        from discord.ui import ActionRow  # noqa: F401
        from helpers import RenderableLayoutView

        from cascadeui import choice_row

        picks = []

        async def on_select(interaction, value):
            picks.append(value)

        class _Host(RenderableLayoutView):
            auto_defer = False

        view = _Host(interaction=_make_interaction())
        row = choice_row({f"opt{i}": i for i in range(7)}, on_select=on_select, selected=0)
        view.add_item(row)
        select = row.children[0]
        interaction = _make_interaction()
        interaction.data = {"custom_id": select.custom_id, "component_type": 3, "values": ["0"]}

        await view._scheduled_task(select, interaction)

        assert picks == []
        interaction.response.defer.assert_awaited_once()

    async def test_a_wizard_click_from_an_earlier_step_is_answered(self):
        from discord.ui import Container, TextDisplay

        from cascadeui.views.patterns import WizardLayoutView

        async def step():
            return [Container(TextDisplay("step"))]

        class _Wizard(WizardLayoutView):
            auto_defer = False

        view = _Wizard(
            interaction=_make_interaction(),
            steps=[{"name": "A", "builder": step}, {"name": "B", "builder": step}],
        )
        await view.on_load()
        stale_id = view._next_btn.custom_id
        view._current_step = 1
        view._sync_wizard_nav()
        interaction = _make_interaction()
        interaction.data = {"custom_id": stale_id}

        await view._scheduled_task(view._next_btn, interaction)

        assert view._current_step == 1
        interaction.response.defer.assert_awaited_once()

    async def test_a_page_step_queued_behind_another_click_is_acked_while_it_waits(self):
        """A click waiting on the interaction lock runs no code of the user's,
        so its timer is the library's to arm whatever auto_defer says. The
        page step went unanswered until the click ahead of it finished, which
        can be past Discord's three seconds."""
        from discord.ui import ActionRow, TextDisplay

        from cascadeui import StatefulButton
        from cascadeui.views.patterns import PaginatedLayoutView

        gate = asyncio.Event()

        async def slow(interaction):
            await gate.wait()

        view = await PaginatedLayoutView.from_data(
            list(range(12)),
            per_page=5,
            formatter=lambda chunk: [TextDisplay(str(chunk))],
            interaction=_make_interaction(),
        )
        view.auto_defer = False
        view.auto_defer_delay = 0.05
        holder = StatefulButton(label="Hold", callback=slow)
        view.add_item(ActionRow(holder))
        await view.send()
        step = next(
            c
            for c in view.walk_children()
            if isinstance(c, discord.ui.Button) and (c.custom_id or "").endswith("next")
        )
        queued_click = _make_interaction(message=view._message)
        first = asyncio.create_task(
            view._scheduled_task(holder, _make_interaction(message=view._message))
        )
        queued = None
        try:
            await until(view._interaction_lock.locked, timeout=2)
            queued = asyncio.create_task(view._scheduled_task(step, queued_click))
            await until(queued_click.response.is_done, timeout=2)
            assert view._interaction_lock.locked(), "the click ahead finished first"
        finally:
            gate.set()
            await asyncio.gather(first, *([queued] if queued else []))

        queued_click.response.defer.assert_awaited_once()

    async def test_a_slow_page_load_is_acked_while_it_runs(self):
        """A library control's own callback, a page whose fetch is slow, is the
        library's to answer, so its backstop stays armed while it runs."""
        from discord.ui import TextDisplay

        from cascadeui.views.patterns import PaginatedLayoutView

        gate, fetching = asyncio.Event(), asyncio.Event()

        async def fetch(offset, limit):
            if offset:
                fetching.set()
                await gate.wait()
            return list(range(offset, offset + limit))

        view = PaginatedLayoutView.from_cursor(
            fetch,
            total=12,
            per_page=5,
            formatter=lambda chunk: [TextDisplay(str(chunk))],
            interaction=_make_interaction(),
        )
        view.auto_defer = False
        view.auto_defer_delay = 0.05
        await view.send()
        step = next(
            c
            for c in view.walk_children()
            if isinstance(c, discord.ui.Button) and (c.custom_id or "").endswith("next")
        )
        click = _make_interaction(message=view._message)
        turning = asyncio.create_task(view._scheduled_task(step, click))
        try:
            await until(fetching.is_set, timeout=2)
            await until(click.response.is_done, timeout=2)
            assert not gate.is_set()
        finally:
            gate.set()
            await turning

        click.response.defer.assert_awaited_once()

    @staticmethod
    def _own_button_behind_a_click():
        """A view with auto_defer off, one click holding the lock, and the user's
        own button clicked behind it; returns what the queued callback saw."""
        from cascadeui import StatefulButton

        gate = asyncio.Event()
        seen = {}

        async def slow(interaction):
            await gate.wait()

        async def mine(interaction):
            seen["done"] = interaction.response.is_done()

        view = StatefulView(interaction=_make_interaction())
        view.owner_only = False
        view.auto_defer = False
        view.auto_defer_delay = 0.05
        holder = StatefulButton(label="Hold", callback=slow)
        own = StatefulButton(label="Mine", callback=mine)
        view.add_item(holder)
        view.add_item(own)
        queued = _make_interaction(is_done=False)
        return view, holder, own, queued, gate, seen

    async def test_the_users_own_button_queued_behind_a_click_is_acked_while_it_waits(self):
        """With auto_defer off, a click on the user's own button that waited for an
        earlier click's callback got nothing until its own callback ran, which can
        be past Discord's three seconds."""
        view, holder, own, queued, gate, seen = self._own_button_behind_a_click()
        first = asyncio.create_task(view._scheduled_task(holder, _make_interaction()))
        waiting = None
        try:
            await until(view._interaction_lock.locked, timeout=2)
            waiting = asyncio.create_task(view._scheduled_task(own, queued))
            await until(queued.response.is_done, timeout=2)
            assert view._interaction_lock.locked(), "the click ahead finished first"
        finally:
            gate.set()
            await asyncio.gather(first, *([waiting] if waiting else []))

        queued.response.defer.assert_awaited_once()
        assert seen == {"done": True}

    async def test_the_backstop_stands_down_before_a_callback_that_did_not_wait(self):
        """The negative case: a click that did not wait keeps the whole of its time,
        and a slow callback is left to answer it."""
        from cascadeui import StatefulButton

        seen = {}

        async def slow_own(interaction):
            await asyncio.sleep(0.2)  # four times auto_defer_delay
            seen["done"] = interaction.response.is_done()

        view = StatefulView(interaction=_make_interaction())
        view.owner_only = False
        view.auto_defer = False
        view.auto_defer_delay = 0.05
        button = StatefulButton(label="Mine", callback=slow_own)
        view.add_item(button)
        interaction = _make_interaction(is_done=False)

        await view._scheduled_task(button, interaction)

        assert seen == {"done": False}
        interaction.response.defer.assert_not_awaited()

    async def test_a_defer_on_the_wire_when_the_wait_ends_finishes_before_the_callback(self):
        """Cancelled mid-defer, the backstop left is_done() False on an interaction
        Discord may have acknowledged, and the callback's own reply would fail."""
        view, holder, own, queued, gate, seen = self._own_button_behind_a_click()
        deferring, release = asyncio.Event(), asyncio.Event()
        land = queued.response.defer.side_effect

        async def slow_defer(*args, **kwargs):
            deferring.set()
            await release.wait()
            return land(*args, **kwargs)

        queued.response.defer.side_effect = slow_defer
        first = asyncio.create_task(view._scheduled_task(holder, _make_interaction()))
        waiting = None
        try:
            await until(view._interaction_lock.locked, timeout=2)
            waiting = asyncio.create_task(view._scheduled_task(own, queued))
            await until(deferring.is_set, timeout=2)
            gate.set()
            await asyncio.wait_for(first, 2)
            for _ in range(10):
                await asyncio.sleep(0)
            assert not seen, "the callback ran while the defer was on the wire"
            release.set()
            await asyncio.wait_for(waiting, 2)
        finally:
            gate.set()
            release.set()

        assert seen == {"done": True}

    async def test_a_callback_of_the_users_is_left_to_answer(self):
        """The rule reads whose code the callback is; a button built with the
        user's own callback keeps what ``auto_defer = False`` promises."""
        from cascadeui import StatefulButton

        view = StatefulView(interaction=_make_interaction())
        view.owner_only = False
        view.auto_defer = False
        calls = []

        async def mine(interaction):
            calls.append(interaction)

        button = StatefulButton(label="Mine", callback=mine)
        view.add_item(button)
        interaction = _make_interaction(is_done=False)

        await view._scheduled_task(button, interaction)

        assert calls == [interaction]
        interaction.response.defer.assert_not_awaited()


class TestClicksOnADisabledItemAreDropped:
    """Discord offers no click on a disabled component, so one that arrives is stale.

    It was sent from an older render where the item was enabled: a board
    that has since ended, or a cell that has since been played. Running it
    acted on state the user never saw, so it is answered and dropped.
    """

    def _view_with_button(self, calls, gate=None):
        from cascadeui import StatefulButton

        view = StatefulView(interaction=_make_interaction())
        view.owner_only = False

        async def play(interaction):
            calls.append(interaction)
            if gate is not None:
                await gate.wait()
            button.disabled = True

        button = StatefulButton(label="Cell", callback=play)
        view.add_item(button)
        return view, button

    async def test_a_click_on_a_disabled_item_is_answered_and_dropped(self, caplog):
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        calls = []
        view, button = self._view_with_button(calls)
        # No lock to queue behind, so only the check at dispatch can drop it.
        view.serialize_interactions = False
        button.disabled = True
        interaction = _make_interaction(is_done=False)

        await view._scheduled_task(button, interaction)

        assert calls == []
        interaction.response.defer.assert_awaited()
        assert any(
            "Dropped a click" in r.getMessage()
            and "disabled in the view's current render" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )

    @staticmethod
    def _echo(view, button, *, disabled):
        """Deliver discord.py's echo of an edit showing ``button`` as given.

        Goes through the path a MESSAGE_UPDATE takes for a tracked message,
        ``ViewStore.update_from_message``, on a view store the library has
        wrapped as it wraps a bot's store at the first send.
        """
        from discord.ui.view import ViewStore

        store = ViewStore(MagicMock())
        bot = MagicMock()
        bot._connection._view_store = store
        get_store()._wrap_view_store(bot)
        store._synced_message_views[1] = view
        row = {
            "type": 1,
            "components": [
                {
                    "type": 2,
                    "custom_id": button.custom_id,
                    "style": 2,
                    "label": "Cell",
                    "disabled": disabled,
                }
            ],
        }
        store.update_from_message(1, [row])

    async def test_an_echo_of_an_older_edit_leaves_the_control_disabled(self):
        """discord.py copies each edit of a tracked message back onto the view's
        items. An older edit Discord applied late echoed the control enabled,
        so the view read it as enabled and a queued click on it ran: a
        one-shot action ran twice."""
        calls = []
        view, button = self._view_with_button(calls)
        view.serialize_interactions = False
        button.disabled = True

        self._echo(view, button, disabled=False)
        await view._scheduled_task(button, _make_interaction(is_done=False))

        assert button.disabled is True
        assert calls == []

    async def test_an_echo_changes_nothing_the_view_set(self):
        """The view renders the message, so an echo is never a source of state:
        a control the view enabled stays enabled under an echo showing it
        disabled, and its click runs."""
        calls = []
        view, button = self._view_with_button(calls)
        view.serialize_interactions = False

        self._echo(view, button, disabled=True)
        assert button.disabled is False
        await view._scheduled_task(button, _make_interaction(is_done=False))

        assert len(calls) == 1

    async def test_an_echo_never_calls_a_method_the_view_names_refresh(self):
        """discord.py hands an echo to the view's ``_refresh``. A view of the
        library's that defined its own ``_refresh`` with one argument raised
        a TypeError out of the gateway's message-update handler, which ended
        the bot's connection loop on the first edit of the panel."""
        calls = []
        view, button = self._view_with_button(calls)
        refreshed = []
        view._refresh = lambda: refreshed.append(True)

        self._echo(view, button, disabled=True)

        assert refreshed == []
        assert button.disabled is False

    async def test_an_echo_still_reaches_a_plain_discord_view(self):
        """Only the library's views ignore the echo: a plain discord.py view
        on the same bot gets it as discord.py sends it."""
        plain = discord.ui.View()
        button = discord.ui.Button(label="Cell", custom_id="cell")
        plain.add_item(button)

        self._echo(plain, button, disabled=True)

        assert button.disabled is True

    async def test_a_click_already_answered_sends_no_render(self):
        """The current render answers a dropped click only while its reply is
        owed. Once the click is answered (the backstop acked it while it waited
        for the lock), sending the render would be a second request, an edit on
        the channel's bucket. A V1 page edit carries its embed, and the digest
        skip never applies to an edit with keywords, so only the reply-owed
        check keeps this edit from shipping."""
        from cascadeui.views.patterns import PaginatedView

        view = PaginatedView(
            pages=[discord.Embed(title=f"Page {i + 1}") for i in range(5)],
            interaction=_make_interaction(),
        )
        view.owner_only = False
        view._message = MagicMock(id=111)
        view._message.edit = AsyncMock(return_value=view._message)
        assert view._first_btn.disabled
        interaction = _make_interaction(is_done=True, message=view._message)

        await view._scheduled_task(view._first_btn, interaction)

        interaction.response.edit_message.assert_not_awaited()
        view._message.edit.assert_not_awaited()

    async def test_a_click_queued_while_the_view_closes_leaves_its_last_screen(self):
        """A click that waited for the lock while the view closed is dropped
        without the current render: sent as its answer, a V1 page would cover
        the embed the close left on screen."""
        from cascadeui.views.patterns import PaginatedView

        view = PaginatedView(
            pages=[discord.Embed(title=f"Page {i + 1}") for i in range(5)],
            interaction=_make_interaction(),
        )
        view.owner_only = False
        view._message = MagicMock(id=111)
        view._message.edit = AsyncMock(return_value=view._message)
        click = _make_interaction(message=view._message)

        async with view._interaction_lock:
            queued = asyncio.create_task(view._scheduled_task(view._first_btn, click))
            for _ in range(5):
                await asyncio.sleep(0)
            await view.exit()
        await queued

        click.response.edit_message.assert_not_awaited()

    @staticmethod
    def _paged(**attrs):
        """A V1 paginator on page 1, whose first-page button is disabled."""
        from cascadeui.views.patterns import PaginatedView

        view = PaginatedView(
            pages=[discord.Embed(title=f"Page {i + 1}") for i in range(5)],
            interaction=_make_interaction(),
        )
        view.owner_only = False
        for name, value in attrs.items():
            setattr(view, name, value)
        view._message = MagicMock(id=111)
        view._message.edit = AsyncMock(return_value=view._message)
        assert view._first_btn.disabled
        return view

    async def test_an_unserialized_view_answers_a_disabled_click_without_a_render(self):
        """Without serialize_interactions nothing orders an answering render
        with the next click's edit, so the render could land after that edit
        and put an older one back."""
        view = self._paged(serialize_interactions=False)
        click = _make_interaction(is_done=False, message=view._message)

        await view._scheduled_task(view._first_btn, click)

        click.response.edit_message.assert_not_awaited()
        click.response.defer.assert_awaited_once()

    async def test_each_click_of_a_burst_on_a_disabled_control_answers_with_the_render(self):
        """A click queued behind another answers for itself: leaving the render
        to the later click would leave the screen uncorrected whenever that
        click did not end in a render."""
        view = self._paged()
        first = _make_interaction(is_done=False, message=view._message)
        second = _make_interaction(is_done=False, message=view._message)

        async with view._interaction_lock:
            queued = [
                asyncio.create_task(view._scheduled_task(view._first_btn, click))
                for click in (first, second)
            ]
            for _ in range(5):
                await asyncio.sleep(0)
        await asyncio.gather(*queued)

        first.response.edit_message.assert_awaited_once()
        second.response.edit_message.assert_awaited_once()

    async def test_a_redraw_that_raises_leaves_the_click_acknowledged(self, caplog):
        """The render answering a dropped click is the library's own work, so a
        failure in it is logged and the click acknowledged; it never reaches
        on_error, which would send an error card for a click the view drops."""
        caplog.set_level(logging.WARNING, logger="cascadeui")
        view = self._paged()
        view.refresh = AsyncMock(side_effect=RuntimeError("render failed"))
        view.on_error = AsyncMock()
        click = _make_interaction(is_done=False, message=view._message)

        await view._scheduled_task(view._first_btn, click)

        view.on_error.assert_not_awaited()
        click.response.defer.assert_awaited_once()
        assert any(
            "Could not answer the interaction" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )

    async def test_a_dropped_click_leaves_the_timeout_alone(self):
        """A click that arrived on a disabled control is dropped even when the
        control is enabled again while its checks run, so it does not count as
        activity on the view."""
        calls = []
        view, button = self._view_with_button(calls)
        view.timeout = 600
        button.disabled = True

        async def check(interaction):
            button.disabled = False
            return True

        view.interaction_check = check
        expiry = time.monotonic() + 5
        view._BaseView__timeout_expiry = expiry

        await view._scheduled_task(button, _make_interaction(is_done=False))

        assert calls == []
        assert view._BaseView__timeout_expiry == expiry

    async def test_a_click_on_a_control_disabled_when_it_arrived_stays_dropped(self):
        """A click that arrived on a disabled control came from a screen that
        showed it disabled, so a callback that re-enabled the control while
        the click waited does not make the click fresh. Running it would run
        the user's callback on a click the screen offered as unavailable."""
        calls = []
        view, button = self._view_with_button(calls)
        button.disabled = True
        click = _make_interaction(is_done=False)

        async with view._interaction_lock:
            queued = asyncio.create_task(view._scheduled_task(button, click))
            for _ in range(5):
                await asyncio.sleep(0)
            button.disabled = False
        await queued

        assert calls == []

    async def test_a_click_on_a_closed_view_is_logged_when_dropped(self, caplog):
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        calls = []
        view, button = self._view_with_button(calls)
        view.serialize_interactions = False
        await view.exit()

        await view._scheduled_task(button, _make_interaction(is_done=False))

        assert calls == []
        assert any(
            "Dropped a click" in r.getMessage() and "the view has closed" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )

    async def test_a_refused_click_is_logged_with_the_user(self, caplog):
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        calls = []
        view, button = self._view_with_button(calls)
        interaction = _make_interaction(is_done=False)
        view.allowed_users = {interaction.user.id + 1}

        await view._scheduled_task(button, interaction)

        assert calls == []
        assert any(
            "Dropped a click" in r.getMessage()
            and f"refused user {interaction.user.id}" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )

    async def test_a_click_a_controls_owner_only_refuses_is_logged(self, caplog):
        from discord.ui import ActionRow
        from helpers import RenderableLayoutView

        from cascadeui import StatefulButton

        caplog.set_level(logging.DEBUG, logger="cascadeui")
        calls = []

        class _View(RenderableLayoutView):
            owner_only = False
            auto_defer_delay = 0.05

        async def mine(interaction):
            calls.append(interaction)

        view = _View(interaction=_make_interaction(user_id=1))
        button = StatefulButton(label="Mine", custom_id="mine", owner_only=True, callback=mine)
        view.add_item(ActionRow(button))
        await view.send()

        await view._scheduled_task(button, _make_interaction(user_id=99))

        assert calls == []
        assert any(
            "Dropped a click" in r.getMessage() and "owner_only refused user 99" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )

    async def test_a_dropped_click_is_answered_without_auto_defer(self):
        # No callback of the user's ran for it, so nothing else could answer it.
        calls = []
        view, button = self._view_with_button(calls)
        view.serialize_interactions = False
        view.auto_defer = False
        button.disabled = True
        interaction = _make_interaction(is_done=False)

        await view._scheduled_task(button, interaction)

        assert calls == []
        interaction.response.defer.assert_awaited()

    async def test_a_disabled_click_waiting_for_the_lock_is_answered_without_auto_defer(self):
        """The library answers a click on a control already disabled, and with
        serialization on it waits for the lock first. Without the timer, a
        lock held past Discord's three seconds failed the click, since no
        code of the user's could answer it."""
        calls = []
        view, button = self._view_with_button(calls)
        view.auto_defer = False
        view.auto_defer_delay = 0.05
        button.disabled = True
        interaction = _make_interaction(is_done=False)

        async with view._interaction_lock:
            queued = asyncio.create_task(view._scheduled_task(button, interaction))
            await until(lambda: interaction.response.defer.await_count, timeout=2)
        await queued

        assert calls == []

    async def test_a_disabled_click_whose_acknowledgement_failed_redraws_through_the_channel(
        self,
    ):
        """The backstop's acknowledgement met an expired interaction, which
        leaves its response slot open, so the redraw spent a request answering
        it before falling back to the message edit."""
        from discord.ui import ActionRow
        from helpers import RenderableLayoutView

        from cascadeui.components.base import StatefulButton

        class Panel(RenderableLayoutView):
            auto_defer_delay = 0.05

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.add_item(ActionRow(StatefulButton(label="Go", custom_id="go", disabled=True)))

        view = Panel(interaction=_make_interaction())
        await view.send()
        edits = view._message.edit.await_count
        button = next(c for c in view.walk_children() if isinstance(c, discord.ui.Button))
        click = _make_interaction(message=MagicMock(id=view._message.id))
        click.response.defer.side_effect = _http_error(404, 10062)
        click.response.edit_message.side_effect = _http_error(404, 10062)

        async with view._interaction_lock:
            queued = asyncio.create_task(view._scheduled_task(button, click))
            await until(lambda: click.response.defer.await_count, timeout=2)
        await queued

        click.response.edit_message.assert_not_awaited()
        assert view._message.edit.await_count == edits + 1

    @pytest.mark.parametrize("auto_defer", [True, False])
    async def test_a_click_queued_behind_one_that_disabled_the_item_is_dropped(
        self, auto_defer, caplog
    ):
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        calls = []
        gate = asyncio.Event()
        view, button = self._view_with_button(calls, gate)
        view.auto_defer = auto_defer
        first, second = _make_interaction(), _make_interaction()

        running = asyncio.create_task(view._scheduled_task(button, first))
        await until(lambda: calls)
        # The second click passes dispatch while the item is still enabled and
        # waits on the lock; the first disables the item before releasing it.
        queued = asyncio.create_task(view._scheduled_task(button, second))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not button.disabled
        gate.set()
        await asyncio.gather(running, queued)

        assert calls == [first]
        second.response.defer.assert_awaited()
        assert any(
            "Dropped a click" in r.getMessage()
            and "disabled in the view's current render" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )

    async def test_a_click_queued_behind_a_push_from_elsewhere_is_dropped(self, caplog):
        """A Back click waiting for the lock ran after a push from outside the
        view (a command, a background task) handed the panel on, and its pop()
        logged an ERROR telling the user to fix code they did not write."""
        from helpers import RenderableLayoutView

        caplog.set_level(logging.DEBUG, logger="cascadeui")
        loading = asyncio.Event()

        class Detail(RenderableLayoutView):
            auto_back_button = True

        class Other(RenderableLayoutView):
            async def on_load(self):
                await loading.wait()

        root = RenderableLayoutView(interaction=_make_interaction())
        await root.send()
        child = await root.push(Detail, interaction=_make_interaction())
        back = next(i for i in child.walk_children() if getattr(i, "_cascadeui_back_button", False))
        await child._interaction_lock.acquire()
        click = asyncio.create_task(child._scheduled_task(back, _make_interaction()))
        for _ in range(10):
            await asyncio.sleep(0)
        pushing = asyncio.create_task(child.push(Other, interaction=_make_interaction()))
        for _ in range(10):
            await asyncio.sleep(0)
        child._interaction_lock.release()
        for _ in range(10):
            await asyncio.sleep(0)
        loading.set()
        await asyncio.wait_for(asyncio.gather(click, pushing), 5)

        records = [r for r in caplog.records if r.name.startswith("cascadeui")]
        assert [r.getMessage() for r in records if r.levelno >= logging.ERROR] == []
        assert any("Dropped a click" in r.getMessage() for r in records)

    async def test_a_click_during_a_send_of_the_view_runs_at_once(self):
        """Every click waited, inside the lock, for a send of the view in
        flight, so a button that opens a modal got the fallback reply while
        the panel was sent again."""
        from discord.ui import ActionRow
        from helpers import RenderableLayoutView

        from cascadeui.components.base import StatefulButton

        loading = None
        opened = []

        class Panel(RenderableLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                edit = StatefulButton(label="Edit", custom_id="p:edit", callback=self._edit)
                self.add_item(ActionRow(edit))

            async def on_load(self):
                if loading is not None:
                    await loading.wait()

            async def _edit(self, interaction):
                modal = Modal(title="Edit", inputs=[TextInput(label="Name")])
                opened.append(await self.open_modal(interaction, modal))

        view = Panel(interaction=_make_interaction())
        await view.send()
        loading = asyncio.Event()
        again = _make_interaction()
        again.original_response.return_value.id = 1001
        view.interaction = again
        sending = asyncio.create_task(view.send())
        for _ in range(10):
            await asyncio.sleep(0)
        button = next(i for i in view.walk_children() if getattr(i, "custom_id", None) == "p:edit")
        click = _make_interaction(message=view.message)
        clicking = asyncio.create_task(view._scheduled_task(button, click))
        try:
            try:
                await until(lambda: opened, timeout=2)
            except asyncio.TimeoutError:
                pass
            assert opened == [True], "the click waited for the send to finish"
            assert not sending.done()
        finally:
            loading.set()
        await asyncio.wait_for(asyncio.gather(sending, clicking), 5)

        click.response.send_modal.assert_awaited_once()

    @staticmethod
    def _rebuilt_panel(after, *, shape="row", double_clicks=True):
        """A V2 panel whose control's callback rebuilds the tree. ``after`` is what
        the rebuild leaves in the control's place: ``"enabled"``, ``"disabled"``, or
        ``"removed"``. ``shape`` places the control: a button in an ActionRow
        (``"row"``), a Section accessory (``"section"``), a button in a row inside
        a Container (``"container"``), or a select in an ActionRow (``"select"``).
        ``double_clicks`` sets the button's ``allow_double_click``; left True, a
        second click is judged by the disabled-control rule alone."""
        from discord.ui import ActionRow, Container, TextDisplay

        from cascadeui import PrimaryButton, StatefulLayoutView, StatefulSelect, action_section

        class Panel(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.runs = []
                self.posted = False
                self.gate = asyncio.Event()
                self.build_ui()

            def build_ui(self):
                self.clear_items()
                if self.posted and after == "removed":
                    self.add_item(TextDisplay("Posted."))
                    return
                disabled = self.posted and after == "disabled"
                if shape == "section":
                    self.add_item(
                        action_section(
                            "Results",
                            label="Post",
                            callback=self._post,
                            disabled=disabled,
                            allow_double_click=double_clicks,
                        )
                    )
                elif shape == "select":
                    self.add_item(
                        ActionRow(
                            StatefulSelect(
                                placeholder="Post",
                                options=[discord.SelectOption(label="Now", value="now")],
                                callback=self._post,
                                disabled=disabled,
                            )
                        )
                    )
                else:
                    row = ActionRow(
                        PrimaryButton(
                            "Post",
                            callback=self._post,
                            disabled=disabled,
                            allow_double_click=double_clicks,
                        )
                    )
                    self.add_item(
                        Container(TextDisplay("Results"), row) if shape == "container" else row
                    )

            async def _post(self, interaction):
                self.runs.append(interaction)
                await self.gate.wait()
                self.posted = True
                self.build_ui()

            def control(self):
                return next(
                    c
                    for c in self.walk_children()
                    if isinstance(c, (discord.ui.Button, discord.ui.Select))
                )

        return Panel(interaction=_make_interaction())

    @pytest.mark.parametrize("shape", ["row", "section", "container", "select"])
    @pytest.mark.parametrize("after, runs", [("disabled", 1), ("removed", 1), ("enabled", 2)])
    async def test_a_click_queued_behind_a_rebuild_is_judged_by_what_replaced_its_control(
        self, after, runs, shape
    ):
        """A rebuild replaces the controls and keeps their custom_ids. The queued
        click read ``disabled`` off the object discord.py routed it to, which the
        rebuild left enabled and off the tree, so a one-shot action ran twice.
        A control the rebuild kept enabled takes both clicks. One it removed is
        on no view here (the panel was never sent, so ``clear_items()`` left the
        old objects detached) and its click is dropped: it ran, with no view to
        check it."""
        view = self._rebuilt_panel(after, shape=shape)
        target = view.control()
        first, second = _make_interaction(), _make_interaction()

        running = asyncio.create_task(view._scheduled_task(target, first))
        await until(lambda: view.runs)
        queued = asyncio.create_task(view._scheduled_task(target, second))
        for _ in range(5):
            await asyncio.sleep(0)
        view.gate.set()
        await asyncio.wait_for(asyncio.gather(running, queued), 5)

        assert len(view.runs) == runs
        if after != "removed":
            assert view.control() is not target
            assert view.control().custom_id == target.custom_id
        if runs == 1:
            second.response.defer.assert_awaited()

    @pytest.mark.parametrize("after, dropped", [("disabled", True), ("removed", True)])
    async def test_without_serialization_a_replaced_control_is_judged_by_what_replaced_it(
        self, after, dropped
    ):
        """No lock to queue behind: the rebuild lands in memory before the click
        is handled, while discord.py still routes it to the old control. A
        removed control is on no view here, which drops its click without the
        lock too."""
        view = self._rebuilt_panel(after)
        view.serialize_interactions = False
        view.timeout = 600
        view.gate.set()
        target = view.control()
        view.posted = True
        view.build_ui()
        expiry = time.monotonic() + 5
        view._BaseView__timeout_expiry = expiry

        await asyncio.wait_for(view._scheduled_task(target, _make_interaction()), 5)

        assert len(view.runs) == (0 if dropped else 1)
        # A click the view refuses when it arrives is not activity on it. One
        # judged runnable is, even when a click ahead of it then disables its
        # control and it is dropped under the lock.
        assert (view._BaseView__timeout_expiry == expiry) is dropped

    async def test_a_click_refused_on_arrival_is_acknowledged_while_it_waits(self):
        """Under ``auto_defer = False`` the timer armed only when the routed object
        was disabled. discord.py still routes to the enabled object a rebuild left
        off the tree, so a click the view already refused waited for the lock with
        nothing acknowledging it, past the deadline behind a slow callback."""
        view = self._rebuilt_panel("disabled")
        view.auto_defer = False
        view.auto_defer_delay = 0.05
        target = view.control()
        view.posted = True
        view.build_ui()
        click = _make_interaction(is_done=False)

        async with view._interaction_lock:
            queued = asyncio.create_task(view._scheduled_task(target, click))
            await until(lambda: click.response.defer.await_count, timeout=2)
        await asyncio.wait_for(queued, 5)

        assert view.runs == []

    async def test_a_dropped_click_on_a_sent_view_is_answered_with_its_render(self):
        """The click whose control the rebuild disabled is answered with the
        view's current render, one request that puts a stale screen right."""
        view = self._rebuilt_panel("disabled")
        await view.send()
        target = view.control()
        first = _make_interaction(message=view.message)
        second = _make_interaction(message=view.message)

        running = asyncio.create_task(view._scheduled_task(target, first))
        await until(lambda: view.runs)
        queued = asyncio.create_task(view._scheduled_task(target, second))
        for _ in range(5):
            await asyncio.sleep(0)
        view.gate.set()
        await asyncio.wait_for(asyncio.gather(running, queued), 5)

        assert len(view.runs) == 1
        answer = second.response.edit_message.await_args
        assert answer is not None, "the dropped click got a bare acknowledgement"
        assert answer.kwargs["view"] is view
        assert view.control().disabled is True

    async def test_a_v1_view_whose_state_render_sends_nothing_answers_with_its_tree(self):
        """The answer went through the view's own on_state_changed(), and one
        that renders only on some changes sent nothing: the click got a bare
        acknowledgement and the screen kept the control enabled."""
        from cascadeui import StatefulView
        from cascadeui.components.base import StatefulButton

        class _Quiet(StatefulView):
            async def on_state_changed(self, state):
                pass

        view = _Quiet(interaction=_make_interaction(user_id=1, guild_id=100))
        button = StatefulButton(label="Go", custom_id="go", disabled=True)
        view.add_item(button)
        await view.send(embed=discord.Embed(title="panel"))
        view._message.edit = AsyncMock(return_value=view._message)
        click = _make_interaction(user_id=1, guild_id=100, message=view._message)

        await view._scheduled_task(button, click)

        answer = click.response.edit_message.await_args
        assert answer is not None, "the dropped click got a bare acknowledgement"
        assert answer.kwargs["view"] is view
        await view.exit(delete_message=False)


class TestAClickOnARemovedControlIsDropped:
    """A click discord.py routed to a control before the edit that removed it
    landed ran that control. ``clear_items()`` keeps the old objects routable
    until the edit lands, and with no control in its place the routed object
    was judged on its own: a Lock button reading the fight on screen locked the
    next fight's pick from the previous fight's screen. A control that
    ``remove_item()`` detached ran with no view at all, so its own
    ``owner_only`` was never asked."""

    FIGHTS = ["Ali vs Frazier", "Holmes vs Spinks", "Tyson vs Spinks"]

    @classmethod
    def _carousel(cls, version="v2", *, label="fight", cooldown=None, serialize=True):
        """A sent-to-be panel showing one fight, its Lock button, and Next.

        ``label="fight"`` names the fight on Lock, so its generated id changes
        with the page; ``"same"`` keeps the label and the id; ``"partial"`` and
        ``"default"`` keep the label and pass the fight to the callback, so the
        id changes with the page while the label does not. Next rebuilds
        outside ``build_ui()``, as a pattern's page turn does, so the new ids
        settle when it renders. ``loading`` makes ``on_load()`` clear the tree
        and wait before drawing it again."""
        from discord.ui import ActionRow, Container, TextDisplay

        from cascadeui import StatefulLayoutView
        from cascadeui.components.base import StatefulButton

        fights = cls.FIGHTS
        base = StatefulLayoutView if version == "v2" else StatefulView

        class Carousel(base):
            auto_defer_delay = 0.05
            refresh_cooldown_ms = cooldown
            serialize_interactions = serialize

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.current = 0
                self.locked = []
                self.gate = asyncio.Event()
                self.gate.set()
                self.loading = None
                self.draw()

            def draw(self):
                self.clear_items()
                fight = fights[self.current]
                if label in ("partial", "default"):
                    lock = StatefulButton(label="Lock", callback=self.carrying(fight))
                else:
                    lock = StatefulButton(
                        label=f"Lock {fight}" if label == "fight" else "Lock", callback=self.lock
                    )
                turn = StatefulButton(label="Next", callback=self.next_fight)
                if version == "v2":
                    self.add_item(Container(TextDisplay(f"## {fight}"), ActionRow(lock)))
                    self.add_item(ActionRow(turn))
                else:
                    self.add_item(lock)
                    self.add_item(turn)

            async def on_load(self):
                if self.loading is not None:
                    self.clear_items()
                    await self.loading.wait()
                    self.draw()

            async def lock(self, interaction):
                self.locked.append(fights[self.current])

            def carrying(self, fight):
                if label == "partial":
                    return functools.partial(self.lock_fight, fight)

                async def lock(interaction, fight=fight):
                    self.locked.append(fight)

                return lock

            async def lock_fight(self, fight, interaction):
                self.locked.append(fight)

            async def next_fight(self, interaction):
                await self.gate.wait()
                self.current += 1
                self.draw()
                await self.refresh()

            def button(self, start):
                return next(
                    c
                    for c in self.walk_children()
                    if isinstance(c, discord.ui.Button) and (c.label or "").startswith(start)
                )

        return Carousel(interaction=_make_interaction())

    @staticmethod
    async def _behind_next(view, item, click):
        """Click ``item`` while a Next click holds the view's turn: both were
        routed before Next's edit landed."""
        view.gate.clear()
        turning = asyncio.create_task(
            view._scheduled_task(view.button("Next"), _make_interaction())
        )
        await until(lambda: view._interaction_lock.locked())
        queued = asyncio.create_task(view._scheduled_task(item, click))
        for _ in range(5):
            await asyncio.sleep(0)
        view.gate.set()
        await asyncio.wait_for(asyncio.gather(turning, queued), 5)

    @pytest.mark.parametrize("version", ["v1", "v2"])
    async def test_a_click_on_a_control_the_turn_removed_is_dropped(self, version, caplog):
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        view = self._carousel(version)
        await view.send()
        lock = view.button("Lock")
        click = _make_interaction()

        await self._behind_next(view, lock, click)

        assert view.current == 1
        assert lock.view is view, "the old object stayed routable, as clear_items() keeps it"
        assert view.locked == []
        assert click.response.is_done()
        assert any(
            "the control is not on the view's current render" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )

    async def test_a_click_on_a_control_that_kept_its_id_runs(self):
        """The id names what the click does: a Lock with one label and a
        callback that reads the fight on screen is the same control on every
        page, so the click counts on the page shown now, as the vote in the
        Generated Ids guide does. A callback carrying its fight changes the id."""
        view = self._carousel(label="same")
        await view.send()
        lock = view.button("Lock")

        await self._behind_next(view, lock, _make_interaction())

        assert view.button("Lock").custom_id == lock.custom_id
        assert view.locked == [self.FIGHTS[1]]

    @pytest.mark.parametrize("label", ["partial", "default"])
    async def test_a_click_on_a_control_carrying_its_fight_is_dropped(self, label):
        """One label on every page, with the callback carrying the fight it was
        drawn for, as the Generated Ids guide teaches: the id changes with the
        page, so a click from the page before is dropped instead of locking the
        fight shown now. A click on the page shown locks its own fight."""
        view = self._carousel(label=label)
        await view.send()
        lock = view.button("Lock")

        await self._behind_next(view, lock, _make_interaction())

        assert view.current == 1
        assert view.button("Lock").label == lock.label
        assert view.button("Lock").custom_id != lock.custom_id
        assert view.locked == []

        await view._scheduled_task(view.button("Lock"), _make_interaction())
        assert view.locked == [self.FIGHTS[1]]

    async def test_a_click_on_a_control_whose_id_has_not_settled_runs(self):
        """A render the cooldown deferred leaves the rebuilt Next with
        discord.py's random id. The click from the screen still on Discord
        reaches the old Next, and the Next waiting to render does the same
        thing, so it is not dropped."""
        view = self._carousel(cooldown=60_000)
        await view.send()
        turn = view.button("Next")
        with still_clock():
            view._stamp_cooldown()
            await view._scheduled_task(turn, _make_interaction())
            assert view.current == 1
            assert any(
                view._derives_custom_id(c) and not getattr(c, "_cascadeui_stabilized", False)
                for c in view.walk_children()
            ), "the turn's render ran, so no id was left unsettled"

            await view._scheduled_task(turn, _make_interaction())

        assert view.current == 2
        await view.exit(delete_message=False)

    async def test_a_click_while_another_task_builds_the_tree_is_judged_by_its_control(self):
        """A reload part way through has cleared the tree and not yet drawn
        the same page again. The click is on the page shown, and dropping it
        would lose it."""
        view = self._carousel()
        await view.send()
        lock = view.button("Lock")
        view.loading = asyncio.Event()
        reloading = asyncio.create_task(view.reload())
        await until(lambda: not list(view.walk_children()))

        await asyncio.wait_for(view._scheduled_task(lock, _make_interaction()), 5)
        view.loading.set()
        await asyncio.wait_for(reloading, 5)

        assert view.locked == [self.FIGHTS[0]]

    async def test_a_restored_panels_control_a_tree_since_left_out_is_dropped(self):
        """A restored panel's controls came from an earlier run's send. Once
        this run sends a tree without one, a click routed to it is dropped as
        on a panel this run sent."""
        view = self._carousel()
        message = MagicMock()
        message.id = 999
        message.edit = AsyncMock()
        view._message = message
        lock = view.button("Lock")

        await self._behind_next(view, lock, _make_interaction())

        assert view.current == 1
        assert view.locked == []

    async def test_a_click_while_the_views_own_code_rebuilds_runs(self):
        """A ticker or a modal callback clears the tree and awaits before
        drawing it again. No tree sent since left the control out, so the
        click is on the screen shown, and dropping it would lose it."""
        view = self._carousel()
        await view.send()
        lock = view.button("Lock")
        fetched = asyncio.Event()

        async def ticker():
            view.clear_items()
            await fetched.wait()
            view.draw()
            await view.refresh()

        rebuilding = asyncio.create_task(ticker())
        await until(lambda: not list(view.walk_children()))

        await asyncio.wait_for(view._scheduled_task(lock, _make_interaction()), 5)
        fetched.set()
        await asyncio.wait_for(rebuilding, 5)

        assert view.locked == [self.FIGHTS[0]]

    async def test_without_serialization_a_removed_control_on_the_view_is_judged_on_its_own(self):
        """Without the lock, another click's callback can be part way through
        a rebuild, and nothing tells the judgment so; a control the view
        still lets route is judged as before."""
        view = self._carousel(serialize=False)
        await view.send()
        lock = view.button("Lock")
        await view._scheduled_task(view.button("Next"), _make_interaction())

        await asyncio.wait_for(view._scheduled_task(lock, _make_interaction()), 5)

        assert lock.view is view
        assert view.locked == [self.FIGHTS[1]]

    @staticmethod
    def _public_panel(*, serialize=True, readd=False, generated=False, cooldown=None):
        """A public panel with an owner_only Delete; Hide takes Delete's row
        away with ``remove_item()``, and with ``readd`` puts a new Delete with
        the same id in its place. ``generated`` leaves Delete's id to the
        library, which settles it when the view renders."""
        from discord.ui import ActionRow, TextDisplay
        from helpers import RenderableLayoutView

        from cascadeui.components.base import StatefulButton

        class Panel(RenderableLayoutView):
            owner_only = False
            auto_defer_delay = 0.05
            serialize_interactions = serialize
            refresh_cooldown_ms = cooldown

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.deleted_by = []
                self.gate = asyncio.Event()
                self.gate.set()
                self.add_item(TextDisplay("A public panel"))
                self.delete_row = self._delete_row()
                self.add_item(self.delete_row)
                self.add_item(ActionRow(StatefulButton(label="Hide", callback=self.hide)))

            def _delete_row(self):
                given = {} if generated else {"custom_id": "delete"}
                return ActionRow(
                    StatefulButton(label="Delete", owner_only=True, callback=self.delete, **given)
                )

            async def delete(self, interaction):
                self.deleted_by.append(interaction.user.id)

            async def hide(self, interaction):
                await self.gate.wait()
                self.remove_item(self.delete_row)
                if readd:
                    self.delete_row = self._delete_row()
                    self.add_item(self.delete_row)
                await self.refresh()

            def button(self, label):
                return next(c for c in self.walk_children() if getattr(c, "label", None) == label)

        return Panel(interaction=_make_interaction(user_id=100))

    @pytest.mark.parametrize("serialize", [True, False])
    async def test_an_owner_only_control_another_click_detached_does_not_run(
        self, serialize, caplog
    ):
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        view = self._public_panel(serialize=serialize)
        await view.send()
        delete = view.button("Delete")
        click = _make_interaction(user_id=555)

        if serialize:
            view.gate.clear()
            hiding = asyncio.create_task(
                view._scheduled_task(view.button("Hide"), _make_interaction(user_id=100))
            )
            await until(lambda: view._interaction_lock.locked())
            queued = asyncio.create_task(view._scheduled_task(delete, click))
            for _ in range(5):
                await asyncio.sleep(0)
            view.gate.set()
            await asyncio.wait_for(asyncio.gather(hiding, queued), 5)
        else:
            await view._scheduled_task(view.button("Hide"), _make_interaction(user_id=100))
            await asyncio.wait_for(view._scheduled_task(delete, click), 5)

        assert delete.view is None
        assert view.deleted_by == []
        assert click.response.is_done()
        messages = [r.getMessage() for r in caplog.records if r.name.startswith("cascadeui")]
        assert any("the control is on no view" in m for m in messages)
        assert not any("Ran the callback of" in m for m in messages)

    @pytest.mark.parametrize("user_id, runs", [(100, True), (555, False)])
    async def test_a_detached_control_with_one_in_its_place_runs_that_one(
        self, user_id, runs, caplog
    ):
        """``remove_item()`` and a new control with the same id: the click is
        the new control's, which runs with the view's checks and its own
        ``owner_only``, where the detached one ran with neither."""
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        view = self._public_panel(readd=True)
        await view.send()
        delete = view.button("Delete")
        await view._scheduled_task(view.button("Hide"), _make_interaction(user_id=100))
        assert delete.view is None and view.button("Delete") is not delete

        await asyncio.wait_for(view._scheduled_task(delete, _make_interaction(user_id=user_id)), 5)

        assert view.deleted_by == ([user_id] if runs else [])
        assert not any("Ran the callback of" in r.getMessage() for r in caplog.records)

    async def test_a_detached_control_whose_successor_has_not_rendered_runs_that_one(self):
        """The new Delete's generated id settles only when it renders, and a
        render the cooldown deferred leaves it unsettled: it is still the
        control in the detached one's place, so it takes the click."""
        view = self._public_panel(readd=True, generated=True, cooldown=60_000)
        await view.send()
        delete = view.button("Delete")
        with still_clock():
            view._stamp_cooldown()
            await view._scheduled_task(view.button("Hide"), _make_interaction(user_id=100))
            assert delete.view is None
            assert not getattr(view.button("Delete"), "_cascadeui_stabilized", False)

            await asyncio.wait_for(view._scheduled_task(delete, _make_interaction(user_id=100)), 5)

        assert view.deleted_by == [100]
        await view.exit(delete_message=False)

    async def test_a_callback_called_directly_with_no_view_runs_and_warns(self, caplog):
        """Code calling a component's callback itself gets the call it asked
        for, as a plain function call would; a warning, not an error, says no
        view or owner_only check ran."""
        from cascadeui.components.base import StatefulButton

        caplog.set_level(logging.DEBUG, logger="cascadeui")
        calls = []
        button = StatefulButton(label="Go", custom_id="go", owner_only=True, callback=calls.append)

        await button.callback(_make_interaction())

        assert len(calls) == 1
        levels = [r.levelno for r in caplog.records if "Ran the callback of go" in r.getMessage()]
        assert levels == [logging.WARNING]

    @pytest.mark.parametrize(
        "disabled_first", [True, False], ids=["disabled_first", "enabled_first"]
    )
    async def test_a_click_on_the_enabled_twin_of_a_disabled_control_runs(self, disabled_first):
        """Two controls that do the same thing, one disabled: while a rebuild
        outside ``build_ui()`` waits to send, the click on the enabled one was
        matched to the first twin built, the disabled one, and dropped."""
        from discord.ui import ActionRow, TextDisplay

        from cascadeui import StatefulLayoutView
        from cascadeui.components.base import StatefulButton

        class _Seats(StatefulLayoutView):
            auto_defer_delay = 0.05

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.joined = 0
                self.gate = asyncio.Event()
                self.draw()

            def draw(self):
                self.clear_items()
                flags = (True, False) if disabled_first else (False, True)
                self.add_item(TextDisplay("seats"))
                self.add_item(
                    ActionRow(
                        *[
                            StatefulButton(label="Join", callback=self.join, disabled=d)
                            for d in flags
                        ]
                    )
                )

            async def join(self, interaction):
                self.joined += 1

            async def tick(self):
                self.draw()
                await self.gate.wait()
                await self.refresh()

        view = _Seats(interaction=_make_interaction())
        await view.send()
        shown = next(
            c for c in view.walk_children() if isinstance(c, discord.ui.Button) and not c.disabled
        )
        ticking = asyncio.create_task(view.tick())
        await asyncio.sleep(0)
        click = _make_interaction(message=view._message)
        click.data = {"component_type": 2, "custom_id": shown.custom_id}

        await view._scheduled_task(shown, click)
        view.gate.set()
        await ticking

        assert view.joined == 1


class TestADoubleClickIsDropped:
    """A user's second click on a button, sent before their first click on it
    finished, ran the button again on whatever the first left: the next item
    in a list nobody had seen, or an IndexError past its end."""

    @staticmethod
    def _panel(after="enabled", **kwargs):
        return TestClicksOnADisabledItemAreDropped._rebuilt_panel(
            after, double_clicks=False, **kwargs
        )

    @staticmethod
    async def _clicks(view, target, first=None, second=None):
        first, second = first or _make_interaction(), second or _make_interaction()
        running = asyncio.create_task(view._scheduled_task(target, first))
        await until(lambda: view.runs)
        queued = asyncio.create_task(view._scheduled_task(target, second))
        for _ in range(5):
            await asyncio.sleep(0)
        view.gate.set()
        await asyncio.wait_for(asyncio.gather(running, queued), 5)
        return first, second

    @pytest.mark.parametrize("shape", ["row", "section", "container"])
    @pytest.mark.parametrize("after", ["enabled", "removed"])
    async def test_the_second_click_is_dropped_and_answered(self, after, shape, caplog):
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        view = self._panel(after, shape=shape)

        _, second = await self._clicks(view, view.control())

        assert len(view.runs) == 1
        assert second.response.is_done()
        # A removed control is on no view, which drops the click first.
        reason = "the control is on no view" if after == "removed" else "second click of a"
        assert any(
            reason in r.getMessage() for r in caplog.records if r.name.startswith("cascadeui")
        )

    async def test_without_serialization_the_second_click_is_dropped(self):
        view = self._panel()
        view.serialize_interactions = False

        await self._clicks(view, view.control())

        assert len(view.runs) == 1

    async def test_a_select_takes_every_pick(self):
        # A pick carries its values, so a second one is a request of its own.
        view = self._panel(shape="select")

        await self._clicks(view, view.control())

        assert len(view.runs) == 2

    async def test_another_users_click_runs(self):
        view = self._panel()
        view.set_class_attribute("owner_only", False)

        await self._clicks(
            view, view.control(), _make_interaction(user_id=100), _make_interaction(user_id=101)
        )

        assert len(view.runs) == 2

    async def test_a_users_click_after_their_first_finished_runs_beside_another_users(self):
        """One user votes, another votes, and the first votes again after their
        own vote landed: a request of its own, though another user's vote on
        the button is still being handled when it arrives."""
        from discord.ui import ActionRow

        from cascadeui import PrimaryButton, StatefulLayoutView

        class Poll(StatefulLayoutView):
            owner_only = False

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.runs = []
                self.gates = {100: asyncio.Event(), 101: asyncio.Event()}
                self.vote = PrimaryButton("Vote", custom_id="vote", callback=self._vote)
                self.add_item(ActionRow(self.vote))

            async def _vote(self, interaction):
                self.runs.append(interaction.user.id)
                await self.gates[interaction.user.id].wait()

        view = Poll(interaction=_make_interaction(user_id=100))
        first = asyncio.create_task(view._scheduled_task(view.vote, _make_interaction(user_id=101)))
        await until(lambda: view.runs)
        other = asyncio.create_task(view._scheduled_task(view.vote, _make_interaction(user_id=100)))
        for _ in range(5):
            await asyncio.sleep(0)
        view.gates[101].set()
        await until(lambda: len(view.runs) == 2)
        again = asyncio.create_task(view._scheduled_task(view.vote, _make_interaction(user_id=101)))
        for _ in range(5):
            await asyncio.sleep(0)
        view.gates[100].set()
        await asyncio.wait_for(asyncio.gather(first, other, again), 5)

        assert view.runs == [101, 100, 101]

    @pytest.mark.parametrize("serialize", [True, False])
    @pytest.mark.parametrize(
        "answer, runs",
        [
            ("send_modal", 2),
            ("send_message", 2),
            ("edit_message", 2),
            ("launch_activity", 2),
            ("defer", 1),
        ],
    )
    async def test_a_click_after_the_first_showed_the_user_something_runs(
        self, serialize, answer, runs
    ):
        """A callback that opens a modal and waits for it never ends when the
        modal is dismissed (Discord reports nothing), so every later click of
        that user's on the button was dropped. A reply, an edit, or an activity
        it launched reached the user just as a modal does; a deferral shows
        nothing."""
        from discord.ui import ActionRow

        from cascadeui import PrimaryButton, StatefulLayoutView

        class Panel(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.runs = 0
                self.gate = asyncio.Event()
                self.edit = PrimaryButton("Edit", custom_id="edit", callback=self._edit)
                self.add_item(ActionRow(self.edit))

            async def _edit(self, interaction):
                self.runs += 1
                if not interaction.response.is_done():
                    await getattr(interaction.response, answer)()
                await self.gate.wait()

        view = Panel(interaction=_make_interaction())
        view.serialize_interactions = serialize
        first = asyncio.create_task(view._scheduled_task(view.edit, _make_interaction()))
        await until(lambda: view.runs)
        second = asyncio.create_task(view._scheduled_task(view.edit, _make_interaction()))
        for _ in range(5):
            await asyncio.sleep(0)
        view.gate.set()
        await asyncio.wait_for(asyncio.gather(first, second), 5)

        assert view.runs == runs

    @pytest.mark.parametrize("serialize", [True, False])
    @pytest.mark.parametrize(
        "show, runs",
        [
            ("respond", 2),
            ("respond_delete_after", 2),
            ("send", 2),
            ("refresh", 2),
            ("open_modal", 2),
            ("nothing", 1),
        ],
    )
    async def test_a_click_that_showed_something_after_its_ack_lets_the_next_run(
        self, serialize, show, runs
    ):
        """Once the auto-defer took the slot, a slow callback's reply went out
        as a followup and its edit through the message, and neither moved the
        response type off the defer, so the user's deliberate next click (the
        answer to "type your answer below") was dropped as a double-click. The
        same reply or edit made before the auto-defer counted."""
        from discord.ui import ActionRow, TextDisplay

        from cascadeui import PrimaryButton, StatefulLayoutView

        message = MagicMock(id=999, channel=MagicMock(id=888))
        message.edit = AsyncMock(return_value=message)

        class Panel(StatefulLayoutView):
            auto_defer_delay = 0.01

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.runs = 0
                self.shown = asyncio.Event()
                self.gate = asyncio.Event()
                self.note = TextDisplay("Ready")
                self.ask = PrimaryButton("Ask", custom_id="ask", callback=self._ask)
                self.add_item(self.note)
                self.add_item(ActionRow(self.ask))

            async def _ask(self, interaction):
                self.runs += 1
                await until(lambda: interaction.response.is_done())
                if show == "respond":
                    await self.respond(interaction, "Type your answer below.")
                elif show == "respond_delete_after":
                    # The followup that returns a message for the delete timer.
                    await self.respond(interaction, "Type your answer below.", delete_after=0)
                elif show == "send":
                    card = StatefulLayoutView(interaction=interaction, timeout=300)
                    card.add_item(TextDisplay("Type your answer below."))
                    await card.send(ephemeral=True)
                elif show == "refresh":
                    self.note.content = f"Type your answer below. ({self.runs})"
                    await self.refresh()
                elif show == "open_modal":
                    modal = Modal(title="Answer", inputs=[TextInput(label="Answer")])
                    await self.open_modal(interaction, modal)
                self.shown.set()
                await self.gate.wait()

        view = Panel(interaction=_make_interaction())
        view._message = message
        view.serialize_interactions = serialize

        def click():
            interaction = _make_interaction(message=message)
            interaction.followup.send = AsyncMock(
                return_value=MagicMock(id=777, delete=AsyncMock())
            )
            return interaction

        first = asyncio.create_task(view._scheduled_task(view.ask, click()))
        await asyncio.wait_for(view.shown.wait(), 5)
        second = asyncio.create_task(view._scheduled_task(view.ask, click()))
        for _ in range(5):
            await asyncio.sleep(0)
        view.gate.set()
        await asyncio.wait_for(asyncio.gather(first, second), 5)

        assert view.runs == runs

    async def test_a_panel_sent_as_a_followup_after_a_40060_is_recorded(self):
        """The send's 40060 branch posts through the followup too; the click
        that sent it showed its user a panel."""
        from helpers import RenderableLayoutView

        from cascadeui.utils.responses import _collect_replies

        interaction = _make_interaction(is_done=False)
        err = discord.HTTPException(MagicMock(status=400), {"code": 40060, "message": "x"})
        interaction.response.send_message = AsyncMock(side_effect=err)
        interaction.followup.send = AsyncMock(return_value=MagicMock())

        with _collect_replies() as replied:
            await RenderableLayoutView(interaction=interaction).send()

        assert id(interaction) in replied

    def test_a_reply_recorded_inside_a_hook_still_counts_for_the_click(self):
        """A collector opened around a hook replaced the click's, so a reply the
        hook sent was not counted for the click it ran in."""
        from cascadeui.utils.responses import _collect_replies, _note_reply

        interaction = object()
        with _collect_replies() as click:
            with _collect_replies() as hook:
                _note_reply(interaction)
            assert id(interaction) in hook

        assert id(interaction) in click

    async def test_a_click_arriving_while_on_error_still_runs_is_not_a_double_click(self):
        """``on_error()``'s reply reached the click's record only when it returned,
        so a second click arriving while it still ran (posting to a log channel)
        read the first as showing nothing and was dropped."""
        from discord.ui import ActionRow, TextDisplay
        from helpers import until

        from cascadeui import PrimaryButton, StatefulLayoutView

        message = MagicMock(id=999, channel=MagicMock(id=888))
        message.edit = AsyncMock(return_value=message)

        class _Panel(StatefulLayoutView):
            auto_defer_delay = 0.01

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.runs = 0
                self.shown = asyncio.Event()
                self.logged = asyncio.Event()
                self.ask = PrimaryButton("Ask", custom_id="ask", callback=self._ask)
                self.add_item(TextDisplay("x"))
                self.add_item(ActionRow(self.ask))

            async def _ask(self, interaction):
                self.runs += 1
                await until(interaction.response.is_done)
                raise RuntimeError("boom")

            async def on_error(self, interaction, error, item):
                await self.respond(interaction, "Something failed, try again.", ephemeral=True)
                self.shown.set()
                await self.logged.wait()

        view = _Panel(interaction=_make_interaction())
        view._message = message

        def click():
            interaction = _make_interaction(message=message)
            interaction.followup.send = AsyncMock(return_value=MagicMock(id=777))
            return interaction

        first = asyncio.create_task(view._scheduled_task(view.ask, click()))
        await asyncio.wait_for(view.shown.wait(), 5)
        second = asyncio.create_task(view._scheduled_task(view.ask, click()))
        for _ in range(5):
            await asyncio.sleep(0)
        view.logged.set()
        await asyncio.wait_for(asyncio.gather(first, second), 5)

        assert view.runs == 2

    async def test_a_double_click_is_judged_by_the_click_still_running(self):
        """With a modal still open on the first click, a second click runs
        beside it; the first finishing settled the mark for both, so a quick
        repeat of the second, sent while it still ran, ran too."""
        from discord.ui import ActionRow

        from cascadeui import PrimaryButton, StatefulLayoutView

        class Panel(StatefulLayoutView):
            serialize_interactions = False

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.runs = 0
                self.gates = [asyncio.Event(), asyncio.Event(), asyncio.Event()]
                self.edit = PrimaryButton("Edit", custom_id="edit", callback=self._edit)
                self.add_item(ActionRow(self.edit))

            async def _edit(self, interaction):
                self.runs += 1
                gate = self.gates[self.runs - 1]
                if self.runs == 1:
                    await interaction.response.send_modal(MagicMock())
                await gate.wait()

        view = Panel(interaction=_make_interaction())
        first = asyncio.create_task(view._scheduled_task(view.edit, _make_interaction()))
        await until(lambda: view.runs == 1)
        second = asyncio.create_task(view._scheduled_task(view.edit, _make_interaction()))
        await until(lambda: view.runs == 2)
        view.gates[0].set()
        await first
        third = asyncio.create_task(view._scheduled_task(view.edit, _make_interaction()))
        for _ in range(5):
            await asyncio.sleep(0)
        for gate in view.gates:
            gate.set()
        await asyncio.wait_for(asyncio.gather(second, third), 5)

        assert view.runs == 2

    async def test_a_click_after_the_first_finished_runs_and_nothing_is_kept(self):
        view = self._panel()
        view.gate.set()

        await view._scheduled_task(view.control(), _make_interaction())
        await view._scheduled_task(view.control(), _make_interaction())

        assert len(view.runs) == 2
        assert view._double_click_marks is None and view._last_press is None

    async def test_a_click_on_another_control_between_makes_the_next_one_its_own(self):
        """Fixing something and clicking again is a new request, not a repeat."""
        from discord.ui import ActionRow

        from cascadeui import PrimaryButton, StatefulLayoutView

        class Panel(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.runs = []
                self.gate = asyncio.Event()
                self.post = PrimaryButton("Post", custom_id="post", callback=self._post)
                self.fix = PrimaryButton("Fix", custom_id="fix", callback=self._fix)
                self.add_item(ActionRow(self.post, self.fix))

            async def _post(self, interaction):
                self.runs.append("post")
                await self.gate.wait()

            async def _fix(self, interaction):
                self.runs.append("fix")

        view = Panel(interaction=_make_interaction())
        running = asyncio.create_task(view._scheduled_task(view.post, _make_interaction()))
        await until(lambda: view.runs)
        queued = [
            asyncio.create_task(view._scheduled_task(view.fix, _make_interaction())),
            asyncio.create_task(view._scheduled_task(view.post, _make_interaction())),
        ]
        for _ in range(5):
            await asyncio.sleep(0)
        view.gate.set()
        await asyncio.wait_for(asyncio.gather(running, *queued), 5)

        assert view.runs == ["post", "fix", "post"]

    def test_the_builders_pass_the_setting_to_their_buttons(self):
        from cascadeui import action_section, button_row

        async def noop(interaction):
            pass

        assert action_section("x", label="Go", callback=noop).accessory.allow_double_click is False
        assert action_section(
            "x", label="Go", callback=noop, allow_double_click=True
        ).accessory.allow_double_click
        row = button_row({"A": noop, "B": noop}, allow_double_click=True)
        assert all(button.allow_double_click for button in row.children)

    async def test_page_steps_take_every_click(self):
        from discord.ui import TextDisplay

        from cascadeui import (
            PaginatedLayoutView,
            PaginatedRegion,
            PaginatedView,
            StatefulLayoutView,
        )
        from cascadeui.components.patterns.v1 import PaginationControls

        layout = await PaginatedLayoutView.from_data(
            list(range(40)),
            per_page=5,
            formatter=lambda chunk: [TextDisplay(str(chunk))],
            interaction=_make_interaction(),
        )
        classic = await PaginatedView.from_data(
            list(range(40)),
            per_page=5,
            formatter=lambda chunk: discord.Embed(title=str(chunk)),
            interaction=_make_interaction(),
        )
        for view in (layout, classic):
            assert view._prev_btn.allow_double_click and view._next_btn.allow_double_click
            assert not view._first_btn.allow_double_click

        host = StatefulLayoutView(interaction=_make_interaction())
        region = PaginatedRegion(items=list(range(40)), per_page=5, key="r")
        steps = {b.custom_id: b.allow_double_click for b in region.control_buttons(host)}
        assert steps["region_r_prev"] and steps["region_r_next"]
        assert not steps["region_r_first"]

        async def on_page_changed(interaction, page):
            pass

        controls = PaginationControls(page_count=4, on_page_changed=on_page_changed)
        assert controls.prev_button.allow_double_click and controls.next_button.allow_double_click


class TestADestroyedClickRunsNoCleanup:
    """A click whose loop closed without cancelling it is closed from another
    context. A context variable's reset in the stalled-render collector raised
    there and replaced the GeneratorExit the click's own cleanup reads, so the
    cleanup ran against the dead loop and called the view's on_error with
    "Event loop is closed"."""

    def test_the_click_closes_without_running_its_cleanup(self):
        from discord.ui import ActionRow

        from cascadeui import PrimaryButton, StatefulLayoutView

        errors = []

        class Panel(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.go = PrimaryButton("Go", custom_id="go", callback=self._go)
                self.add_item(ActionRow(self.go))

            async def _go(self, interaction):
                await asyncio.Event().wait()

            async def on_error(self, interaction, error, item):
                errors.append(error)

        loop = asyncio.new_event_loop()

        async def start():
            view = Panel(interaction=_make_interaction())
            asyncio.get_running_loop().create_task(
                view._scheduled_task(view.go, _make_interaction())
            )
            for _ in range(10):
                await asyncio.sleep(0)

        loop.run_until_complete(start())
        loop.close()
        for task in asyncio.all_tasks(loop):
            task._log_destroy_pending = False  # destroyed with its loop, by design here
            task.get_coro().close()

        assert errors == []


class TestContentOfARenderDeferredDuringASend:
    """A click runs while its view is being sent again, and a V1 click
    renders through ``refresh(embed=...)``. That refresh is deferred until
    the send finishes, and the replay renders from state with no keywords,
    so the click's embed reached no message."""

    @staticmethod
    def _panel(loading):
        from cascadeui.components.base import StatefulButton

        class Panel(StatefulView):
            auto_defer_delay = 0.05

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.count = 0
                self.add_item(StatefulButton(label="+1", custom_id="p:inc", callback=self._inc))

            async def on_load(self):
                if loading.is_set() is False and getattr(self, "_hold", False):
                    await loading.wait()

            async def _inc(self, interaction):
                self.count += 1
                await self.refresh(embed=discord.Embed(title=f"count={self.count}"))

        return Panel

    @staticmethod
    def _titles(*mocks):
        return [
            call.kwargs["embed"].title
            for mock in mocks
            for call in mock.await_args_list
            if call.kwargs.get("embed") is not None
        ]

    async def _click_during_resend(self, panel_cls, loading):
        view = panel_cls(interaction=_make_interaction())
        await view.send(embed=discord.Embed(title="count=0"))
        old = view.message
        view._hold = True
        again = _make_interaction()
        again.original_response.return_value.id = 1001
        view.interaction = again
        sending = asyncio.create_task(view.send(embed=discord.Embed(title="reposted")))
        for _ in range(10):
            await asyncio.sleep(0)
        button = next(i for i in view.children if getattr(i, "custom_id", None) == "p:inc")
        click = _make_interaction(message=old)
        clicking = asyncio.create_task(view._scheduled_task(button, click))
        await until(lambda: view.count == 1, timeout=2)
        loading.set()
        await asyncio.wait_for(asyncio.gather(sending, clicking), 5)
        await view.state_store._flush_notifications()
        for _ in range(20):
            await asyncio.sleep(0)
        new = view.message
        assert new is not old
        return view, new, again

    async def test_the_clicks_embed_reaches_the_new_message(self):
        loading = asyncio.Event()
        view, new, again = await self._click_during_resend(self._panel(loading), loading)

        shipped = self._titles(new.edit, again.edit_original_response)
        assert shipped[-1:] == [
            "count=1"
        ], f"the click's embed never reached the message: {shipped}"

    async def test_a_render_after_the_send_wins_over_the_held_content(self):
        loading = asyncio.Event()
        base = self._panel(loading)

        class Rendering(base):
            subscribed_actions = {"COMPONENT_INTERACTION"}

            async def on_state_changed(self, state):
                await self.refresh(embed=discord.Embed(title=f"state count={self.count}"))

        # The click's dispatch, after its refresh, is a state change deferred
        # during the send: the replay renders it, and it sets the embed last.
        view, new, again = await self._click_during_resend(Rendering, loading)

        shipped = self._titles(new.edit, again.edit_original_response)
        assert (
            shipped and shipped[-1] == "state count=1"
        ), f"older held content shipped over a newer render: {shipped}"

    # Sent from a context, so every message is the return of context.send.

    @staticmethod
    def _message(message_id):
        message = MagicMock(id=message_id, channel=MagicMock(id=888))
        message.edit = AsyncMock(return_value=message)
        message.delete = AsyncMock()
        return message

    @staticmethod
    def _context(post):
        context = MagicMock()
        context.author = MagicMock(id=1)
        context.guild = MagicMock(id=100)
        context.send = AsyncMock(side_effect=post)
        return context

    @staticmethod
    def _gated():
        from cascadeui.components.base import StatefulButton

        class Gated(StatefulView):
            auto_defer_delay = 0.05
            load_gate = None
            presend_gate = None
            presend_answer = True

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.add_item(StatefulButton(label="+1", custom_id="g:inc", callback=self._noop))

            async def _noop(self, interaction):
                pass

            async def on_pre_send(self, interaction):
                if self.presend_gate is not None:
                    await self.presend_gate.wait()
                return self.presend_answer

            async def on_load(self):
                if self.load_gate is not None:
                    await self.load_gate.wait()

        return Gated

    @staticmethod
    def _live_after_edits(message):
        """Record, per edit that names a view, whether it shipped an enabled control."""
        message.live = []

        async def edit(**kwargs):
            if "view" in kwargs:
                view = kwargs["view"]
                children = [] if view is None else view.children
                message.live.append(any(getattr(c, "disabled", True) is False for c in children))
            return message

        message.edit = AsyncMock(side_effect=edit)
        return message

    @staticmethod
    def _content(message):
        shipped = []
        for call in message.edit.await_args_list:
            item = {}
            if call.kwargs.get("embed") is not None:
                item["embed"] = call.kwargs["embed"].title
            if "embeds" in call.kwargs:
                item["embeds"] = [e.title for e in call.kwargs["embeds"]]
            if item:
                shipped.append(item)
        return shipped

    @staticmethod
    async def _settle(view):
        await asyncio.sleep(0.2)
        await view.state_store._flush_notifications()
        for _ in range(20):
            await asyncio.sleep(0)

    async def test_embed_and_embeds_deferred_in_one_send_ship_as_one_field(self):
        """Held content merged per keyword, so embed=A and then embeds=[B]
        deferred during one send replayed as one edit carrying both, which
        discord.py refuses: an ERROR, and neither reached the message."""
        first, second = self._message(1000), self._message(2000)
        context = self._context([first, second])
        view = self._gated()(context=context)
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        sending = asyncio.create_task(view.send(embed=discord.Embed(title="S1")))
        for _ in range(10):
            await asyncio.sleep(0)
        await view.refresh(embed=discord.Embed(title="A"))
        await view.refresh(embeds=[discord.Embed(title="B")])
        view.load_gate.set()
        await asyncio.wait_for(sending, 5)
        await self._settle(view)

        assert self._content(second) == [
            {"embeds": ["B"]}
        ], f"the held embed and embeds did not ship as one field: {self._content(second)}"

    async def test_a_resend_that_posted_nothing_shows_what_it_deferred_where_the_view_stays(self):
        """A render deferred during a re-send that on_pre_send vetoed stayed
        owed, so the panel still live did not show it; a later send then
        re-stamped the held embed as its own and edited it over the embed
        that send posted."""
        first, third = self._message(1000), self._message(3000)
        context = self._context([first, third])
        view = self._gated()(context=context)
        await view.send(embed=discord.Embed(title="S0"))
        view.presend_gate = asyncio.Event()
        view.presend_answer = False
        vetoed = asyncio.create_task(view.send(embed=discord.Embed(title="vetoed")))
        for _ in range(10):
            await asyncio.sleep(0)
        await view.refresh(embed=discord.Embed(title="A"))
        view.presend_gate.set()
        assert await asyncio.wait_for(vetoed, 5) is None
        await self._settle(view)

        assert self._content(first) == [
            {"embed": "A"}
        ], f"the deferred embed never reached the message the view stayed on: {self._content(first)}"

        view.presend_gate = None
        view.presend_answer = True
        await view.send(embed=discord.Embed(title="B"))
        await self._settle(view)
        assert self._content(third) == [], f"older content covered the send: {self._content(third)}"

    async def test_content_held_past_a_send_that_did_not_post_does_not_cover_the_next(self):
        """When a reload held the view's turn, a vetoed re-send could not
        replay what it deferred, and the next send re-stamped that content
        as its own: the older embed was edited over the one it posted."""
        first, third = self._message(1000), self._message(3000)
        context = self._context([first, third])
        view = self._gated()(context=context)
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        reloading = asyncio.create_task(view.reload())
        for _ in range(10):
            await asyncio.sleep(0)
        assert view._reload_task is reloading
        view.presend_gate = asyncio.Event()
        view.presend_answer = False
        vetoed = asyncio.create_task(view.send(embed=discord.Embed(title="vetoed")))
        for _ in range(10):
            await asyncio.sleep(0)
        await view.refresh(embed=discord.Embed(title="A"))
        view.presend_gate.set()
        assert await asyncio.wait_for(vetoed, 5) is None

        view.presend_gate = None
        view.presend_answer = True
        second = asyncio.create_task(view.send(embed=discord.Embed(title="B")))
        for _ in range(10):
            await asyncio.sleep(0)
        view.load_gate.set()
        view.load_gate = None
        assert await asyncio.wait_for(second, 5) is third
        await asyncio.wait_for(reloading, 5)
        await self._settle(view)

        assert self._content(third) == [], f"older content covered the send: {self._content(third)}"

    async def test_content_deferred_during_the_next_send_does_not_carry_older_content(self):
        """A refresh deferred during the next send merged into the content held
        from the send before it, so the older embed took the new send's mark
        and was edited over the embed that send posted."""
        first, third = self._message(1000), self._message(3000)
        context = self._context([first, third])
        view = self._gated()(context=context)
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        reloading = asyncio.create_task(view.reload())
        for _ in range(10):
            await asyncio.sleep(0)
        view.presend_gate = asyncio.Event()
        view.presend_answer = False
        vetoed = asyncio.create_task(view.send(embed=discord.Embed(title="vetoed")))
        for _ in range(10):
            await asyncio.sleep(0)
        await view.refresh(embed=discord.Embed(title="A"))
        view.presend_gate.set()
        assert await asyncio.wait_for(vetoed, 5) is None

        view.presend_gate = None
        view.presend_answer = True
        second = asyncio.create_task(view.send(embed=discord.Embed(title="B")))
        for _ in range(10):
            await asyncio.sleep(0)
        await view.refresh(content="during B")
        view.load_gate.set()
        view.load_gate = None
        assert await asyncio.wait_for(second, 5) is third
        await asyncio.wait_for(reloading, 5)
        await self._settle(view)

        assert self._content(third) == [], f"older content covered the send: {self._content(third)}"
        shipped = [c.kwargs["content"] for c in third.edit.await_args_list if "content" in c.kwargs]
        assert shipped == ["during B"], f"the content deferred during the send was lost: {shipped}"

    async def test_content_held_past_a_send_does_not_cover_the_next_from_the_same_task(self):
        """The hold named the task running the send, so one task sending twice
        re-stamped content held from its first send as the second's own, and
        the older embed was edited over the one the second send posted."""
        first, third = self._message(1000), self._message(3000)
        context = self._context([first, third])
        view = self._gated()(context=context)
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        reloading = asyncio.create_task(view.reload())
        for _ in range(10):
            await asyncio.sleep(0)
        gate = view.presend_gate = asyncio.Event()
        view.presend_answer = False
        second_started = asyncio.Event()

        async def send_twice():
            vetoed = await view.send(embed=discord.Embed(title="vetoed"))
            await asyncio.sleep(0.05)
            view.presend_gate = None
            view.presend_answer = True
            second_started.set()
            return vetoed, await view.send(embed=discord.Embed(title="B"))

        sending = asyncio.create_task(send_twice())
        for _ in range(10):
            await asyncio.sleep(0)
        await view.refresh(embed=discord.Embed(title="A"))
        gate.set()
        await asyncio.wait_for(second_started.wait(), 5)
        for _ in range(10):
            await asyncio.sleep(0)
        view.load_gate.set()
        view.load_gate = None
        vetoed, posted = await asyncio.wait_for(sending, 5)
        await asyncio.wait_for(reloading, 5)
        await self._settle(view)

        assert vetoed is None and posted is third
        assert self._content(third) == [], f"older content covered the send: {self._content(third)}"

    async def test_a_held_allowed_mentions_leaves_the_next_deferred_refresh_working(self):
        """The per-field merge looked every held keyword up as a content field,
        so a held allowed_mentions made the next deferred refresh() raise
        KeyError, and that update was lost."""
        first, second = self._message(1000), self._message(2000)
        context = self._context([first, second])
        view = self._gated()(context=context)
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        sending = asyncio.create_task(view.send(embed=discord.Embed(title="S1")))
        for _ in range(10):
            await asyncio.sleep(0)
        quiet = discord.AllowedMentions.none()
        await view.refresh(content="tick 1", allowed_mentions=quiet)
        await view.refresh(content="tick 2", allowed_mentions=quiet)
        view.load_gate.set()
        await asyncio.wait_for(sending, 5)
        await self._settle(view)

        shipped = [
            c.kwargs["content"] for c in second.edit.await_args_list if "content" in c.kwargs
        ]
        assert shipped == ["tick 2"], f"the newest deferred content did not ship: {shipped}"

    async def test_content_deferred_while_a_first_send_loads_reaches_the_message(self):
        """The release after on_load replayed while the first send was still
        posting: the view had no message, so the held embed was dropped."""
        posted = self._message(2000)

        async def post(**kwargs):
            # A real post is an HTTP request, so the send suspends here.
            await asyncio.sleep(0.05)
            return posted

        context = self._context(post)
        view = self._gated()(context=context)
        view.load_gate = asyncio.Event()
        sending = asyncio.create_task(view.send(embed=discord.Embed(title="S")))
        for _ in range(10):
            await asyncio.sleep(0)
        await view.refresh(embed=discord.Embed(title="A"))
        view.load_gate.set()
        await asyncio.wait_for(sending, 5)
        await self._settle(view)

        assert self._content(posted) == [
            {"embed": "A"}
        ], f"the embed deferred during the load was dropped: {self._content(posted)}"

    async def test_content_replayed_as_the_next_send_starts_does_not_cover_it(self):
        """The replay after a send renders from state before it ships the
        content held during the send. A send of the view that began during
        that render held the older embed as its own and edited it over the
        embed that send posted."""
        first, second, third = self._message(1000), self._message(2000), self._message(3000)

        async def slow_edit(**kwargs):
            await asyncio.sleep(0.2)
            return second

        second.edit = AsyncMock(side_effect=slow_edit)
        context = self._context([first, second, third])

        class Rendering(self._gated()):
            renders = 0

            async def on_state_changed(self, state):
                # A changed label, so the state render edits the message.
                self.renders += 1
                self.children[0].label = f"+1 ({self.renders})"
                await self.refresh()

        view = Rendering(context=context)
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        resend = asyncio.create_task(view.send(embed=discord.Embed(title="S2")))
        for _ in range(10):
            await asyncio.sleep(0)
        await view.refresh(embed=discord.Embed(title="A"))
        view.load_gate.set()
        await asyncio.wait_for(resend, 5)
        view.load_gate = None
        await asyncio.wait_for(view.send(embed=discord.Embed(title="B")), 5)
        await self._settle(view)

        assert (
            self._content(third) == []
        ), f"older content was edited over the embed the send posted: {self._content(third)}"

    async def test_a_stalled_click_render_does_not_cover_the_embed_a_resend_posts(self):
        """A click's one-request edit stalled and a re-send of the view began
        before the click re-sent its render. The re-sent render was held as
        the new send's own and edited over the embed that send posted."""
        first, second = self._message(1000), self._message(2000)
        context = self._context([first, second])

        class Clicky(self._gated()):
            async def _noop(self, interaction):
                await self.refresh(embed=discord.Embed(title="click"))

        view = Clicky(context=context)
        await view.send(embed=discord.Embed(title="S0"))
        hang = asyncio.Event()

        async def stuck(**kwargs):
            await hang.wait()

        # The context's author owns the view.
        click = _make_interaction(user_id=1, message=first)
        click.response.edit_message = AsyncMock(side_effect=stuck)
        button = next(i for i in view.children if getattr(i, "custom_id", None) == "g:inc")
        view.load_gate = asyncio.Event()
        try:
            clicking = asyncio.create_task(view._scheduled_task(button, click))
            await until(lambda: click.response.edit_message.await_count == 1, timeout=2)
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="B")))
            for _ in range(10):
                await asyncio.sleep(0)
            await asyncio.wait_for(clicking, 5)
            view.load_gate.set()
            await asyncio.wait_for(sending, 5)
        finally:
            view.load_gate.set()
            hang.set()
        await self._settle(view)

        assert (
            self._content(second) == []
        ), f"the stalled click's embed was edited over the re-send's: {self._content(second)}"

    async def test_a_stalled_render_resent_during_a_send_keeps_what_the_send_holds(
        self, monkeypatch
    ):
        """A click's render stalled before a send began and was re-sent while
        the send held another task's newer embed. The re-sent render replaced
        that embed in the hold, and neither reached the new message. Run with
        the pre-3.12 scheduling, where the re-send's hold merge is reached on
        every interpreter."""
        schedule_bounded_waits_as_before_312(monkeypatch)
        first, second = self._message(1000), self._message(2000)
        context = self._context([first, second])

        class Clicky(self._gated()):
            async def _noop(self, interaction):
                await self.refresh(embed=discord.Embed(title="click"))

        view = Clicky(context=context)
        await view.send(embed=discord.Embed(title="S0"))
        hang = asyncio.Event()

        async def stuck(**kwargs):
            await hang.wait()

        click = _make_interaction(user_id=1, message=first)
        click.response.edit_message = AsyncMock(side_effect=stuck)
        button = next(i for i in view.children if getattr(i, "custom_id", None) == "g:inc")
        view.load_gate = asyncio.Event()
        try:
            clicking = asyncio.create_task(view._scheduled_task(button, click))
            await until(lambda: click.response.edit_message.await_count == 1, timeout=2)
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="B")))
            for _ in range(10):
                await asyncio.sleep(0)
            await view.refresh(embed=discord.Embed(title="A"))
            await asyncio.wait_for(clicking, 5)
            view.load_gate.set()
            await asyncio.wait_for(sending, 5)
        finally:
            view.load_gate.set()
            hang.set()
        await self._settle(view)

        assert self._content(second) == [
            {"embed": "A"}
        ], f"the embed deferred during the send did not reach its message: {self._content(second)}"

    @staticmethod
    def _final(message):
        """What ``message`` shows after its edits, for the content and embed fields."""
        state = {}
        for call in message.edit.await_args_list:
            if call.kwargs.get("embed") is not None:
                state["embed"] = call.kwargs["embed"].title
            if "content" in call.kwargs:
                state["content"] = call.kwargs["content"]
        return state

    @pytest.mark.parametrize("field", ["content", "embed"])
    @pytest.mark.parametrize("order", ["own_first", "stall_first"])
    async def test_a_vetoed_send_keeps_a_stalled_render_for_the_message_it_stays_on(
        self, order, field
    ):
        """A send that did not post left the view on its message. A click
        render that stalled before the send belongs there beside the content
        another task deferred during the send, and beneath that content where
        both set the embed. Whichever was held first, the click's content was
        dropped."""
        first, second = self._message(1000), self._message(2000)
        context = self._context([first, second])
        clicked = (
            {"content": "click"} if field == "content" else {"embed": discord.Embed(title="click")}
        )
        expected = {"embed": "A", "content": "click"} if field == "content" else {"embed": "A"}

        class Clicky(self._gated()):
            async def _noop(self, interaction):
                await self.refresh(**clicked)

        view = Clicky(context=context)
        await view.send(embed=discord.Embed(title="S0"))
        hang = asyncio.Event()

        async def stuck(**kwargs):
            await hang.wait()

        click = _make_interaction(user_id=1, message=first)
        click.response.edit_message = AsyncMock(side_effect=stuck)
        button = next(i for i in view.children if getattr(i, "custom_id", None) == "g:inc")
        view.presend_gate = asyncio.Event()
        view.presend_answer = False
        try:
            clicking = asyncio.create_task(view._scheduled_task(button, click))
            await until(lambda: click.response.edit_message.await_count == 1, timeout=2)
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="B")))
            for _ in range(10):
                await asyncio.sleep(0)
            if order == "own_first":
                await view.refresh(embed=discord.Embed(title="A"))
                await asyncio.wait_for(clicking, 5)
            else:
                await asyncio.wait_for(clicking, 5)
                await view.refresh(embed=discord.Embed(title="A"))
            view.presend_gate.set()
            assert await asyncio.wait_for(sending, 5) is None
        finally:
            view.presend_gate.set()
            hang.set()
        await self._settle(view)

        assert (
            self._final(first) == expected
        ), f"the message the view stayed on shows the wrong content: {self._final(first)}"

    async def test_a_vetoed_send_keeps_what_the_send_before_it_held(self):
        """One task sent the view twice in a row, so the second send began
        before the replay of what the first send held. The second send held
        content of its own and was vetoed, and its content replaced the first
        send's, which belonged on the message the view stayed on."""
        first, second, third = self._message(1000), self._message(2000), self._message(3000)
        context = self._context([first, second, third])
        view = self._gated()(context=context)
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        vetoing = asyncio.Event()

        async def both():
            await view.send(embed=discord.Embed(title="S2"))
            view.load_gate = None
            view.presend_gate = vetoing
            view.presend_answer = False
            return await view.send(embed=discord.Embed(title="B"))

        sending = asyncio.create_task(both())
        try:
            for _ in range(10):
                await asyncio.sleep(0)
            await view.refresh(embed=discord.Embed(title="A"))
            view.load_gate.set()
            await until(lambda: view.presend_gate is vetoing and view._sending_task is sending)
            await view.refresh(content="X")
            vetoing.set()
            assert await asyncio.wait_for(sending, 5) is None
        finally:
            view.load_gate = None
            vetoing.set()
        await asyncio.wait_for(view.task_manager.wait_tasks(view.id), 5)
        await self._settle(view)

        assert self._final(second) == {
            "embed": "A",
            "content": "X",
        }, f"the message the view stayed on lost content: {self._final(second)}"

    @pytest.mark.parametrize("replayed", [False, True], ids=["held_left", "replayed"])
    async def test_a_vetoed_send_keeps_what_an_earlier_send_held(self, replayed):
        """Content held during one send waits for the replay after it. A later
        send that began before that replay finished held content of its own
        and was vetoed. The earlier content was dropped, though it belonged on
        the message the view stayed on. In the replayed case a state change
        deferred during the first send makes the replay render from state,
        slowly, and the later send begins while that render is in flight."""
        first, second, third = self._message(1000), self._message(2000), self._message(3000)

        async def slow_edit(**kwargs):
            await asyncio.sleep(0.2)
            return second

        second.edit = AsyncMock(side_effect=slow_edit)
        context = self._context([first, second, third])

        class Rendering(self._gated()):
            renders = 0

            async def on_state_changed(self, state):
                # A changed label, so the replay's state render edits the message.
                self.renders += 1
                self.children[0].label = f"+1 ({self.renders})"
                await self.refresh()

        view = Rendering(context=context)
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        resend = asyncio.create_task(view.send(embed=discord.Embed(title="S2")))
        for _ in range(10):
            await asyncio.sleep(0)
        if replayed:
            # A state notification, deferred while the send runs, asked for
            # before A, so the replay renders it first.
            await view._render_from_state()
        await view.refresh(embed=discord.Embed(title="A"))
        view.load_gate.set()
        await asyncio.wait_for(resend, 5)
        view.load_gate = None
        view.presend_gate = asyncio.Event()
        view.presend_answer = False
        vetoed = asyncio.create_task(view.send(embed=discord.Embed(title="B")))
        try:
            for _ in range(5):
                await asyncio.sleep(0)
            if replayed:
                # The replay's state render lands, then A is held again for the
                # replay after this send.
                await asyncio.wait_for(view.task_manager.wait_tasks(view.id), 5)
                assert view.renders == 1
            await view.refresh(content="X")
            view.presend_gate.set()
            assert await asyncio.wait_for(vetoed, 5) is None
        finally:
            view.presend_gate.set()
        # The replay after the vetoed send ships the held edits.
        await asyncio.wait_for(view.task_manager.wait_tasks(view.id), 5)
        await self._settle(view)

        assert self._final(second) == {
            "embed": "A",
            "content": "X",
        }, f"the message the view stayed on lost content: {self._final(second)}"

    async def test_content_a_post_replaced_does_not_return_after_the_next_send(self):
        """A click render that stalled before a send was held as older than it.
        The send posted, which replaced it, but the hold outlived the post: the
        next send of the view was vetoed, and the click's content shipped onto
        the posted message, where it never belonged."""
        first, second, third = self._message(1000), self._message(2000), self._message(3000)
        context = self._context([first, second, third])

        class Clicky(self._gated()):
            entered = ()

            async def _noop(self, interaction):
                await self.refresh(content="click")

            async def on_load(self):
                self.entered += (("load", self.load_gate),)
                await super().on_load()

            async def on_pre_send(self, interaction):
                self.entered += (("presend", self.presend_gate),)
                return await super().on_pre_send(interaction)

        view = Clicky(context=context)
        await view.send(embed=discord.Embed(title="S0"))
        hang = asyncio.Event()

        async def stuck(**kwargs):
            await hang.wait()

        click = _make_interaction(user_id=1, message=first)
        click.response.edit_message = AsyncMock(side_effect=stuck)
        button = next(i for i in view.children if getattr(i, "custom_id", None) == "g:inc")
        posting, vetoing = asyncio.Event(), asyncio.Event()

        async def sends():
            view.load_gate = posting
            await view.send(embed=discord.Embed(title="S2"))
            view.load_gate = None
            view.presend_gate = vetoing
            view.presend_answer = False
            return await view.send(embed=discord.Embed(title="S3"))

        try:
            clicking = asyncio.create_task(view._scheduled_task(button, click))
            await until(lambda: click.response.edit_message.await_count == 1, timeout=2)
            sending = asyncio.create_task(sends())
            await until(lambda: ("load", posting) in view.entered)
            await asyncio.wait_for(clicking, 5)
            await view.refresh(embed=discord.Embed(title="A"))
            posting.set()
            await until(lambda: ("presend", vetoing) in view.entered)
            await view.refresh(embed=discord.Embed(title="Y"))
            vetoing.set()
            assert await asyncio.wait_for(sending, 5) is None
        finally:
            posting.set()
            vetoing.set()
            hang.set()
        await asyncio.wait_for(view.task_manager.wait_tasks(view.id), 5)
        await self._settle(view)

        assert self._final(second) == {
            "embed": "Y"
        }, f"content the post replaced came back on its message: {self._final(second)}"

    async def test_what_a_vetoed_send_held_does_not_outlive_the_next_post(self):
        """One task sent the view again right after a vetoed send, so the
        content the vetoed send held was still waiting when the second send
        posted, which replaced it. A reload queued at that send's release kept
        it waiting past the post, and a stalled click re-sent during a third
        send gave it the click's newer number: the vetoed third send shipped
        it onto the second send's message."""
        first, second = self._message(1000), self._message(2000)
        posting, slow = asyncio.Event(), []
        posts = iter([first, second])

        async def post(*args, **kwargs):
            if slow:
                await posting.wait()
            return next(posts)

        class Clicky(self._gated()):
            # Long enough that the stall below ends when the test says so.
            auto_defer_delay = 2.9
            entered = ()

            async def _noop(self, interaction):
                await self.refresh(embed=discord.Embed(title="click"))

            async def on_pre_send(self, interaction):
                self.entered += (("presend", self.presend_gate),)
                return await super().on_pre_send(interaction)

        context = self._context(post)
        view = Clicky(context=context)
        await view.send(embed=discord.Embed(title="S0"))
        vetoing, third_send, vetoing_again, loading, stalled = (asyncio.Event() for _ in range(5))

        async def stall(**kwargs):
            await stalled.wait()
            raise asyncio.TimeoutError()

        async def sends():
            view.presend_gate, view.presend_answer = vetoing, False
            vetoed = await view.send(embed=discord.Embed(title="B1"))
            view.presend_gate, view.presend_answer = None, True
            slow.append(True)
            posted = await view.send(embed=discord.Embed(title="S2"))
            await third_send.wait()
            view.presend_gate, view.presend_answer = vetoing_again, False
            return vetoed, posted, await view.send(embed=discord.Embed(title="B3"))

        click = _make_interaction(user_id=1, message=second)
        click.response.edit_message = AsyncMock(side_effect=stall)
        button = next(i for i in view.children if getattr(i, "custom_id", None) == "g:inc")
        try:
            sending = asyncio.create_task(sends())
            await until(lambda: ("presend", vetoing) in view.entered)
            await view.refresh(content="h1")
            vetoing.set()
            await until(lambda: context.send.await_count == 2)
            view.load_gate = loading
            reloading = asyncio.create_task(view.reload())
            await until(lambda: view._turn_claims == 1)
            posting.set()
            await until(lambda: view.message is second and view._sending_task is None)
            clicking = asyncio.create_task(view._scheduled_task(button, click))
            await until(lambda: click.response.edit_message.await_count == 1, timeout=2)
            third_send.set()
            await until(lambda: ("presend", vetoing_again) in view.entered)
            stalled.set()
            await asyncio.wait_for(clicking, 5)
            vetoing_again.set()
            assert await asyncio.wait_for(sending, 5) == (None, second, None)
            loading.set()
            await asyncio.wait_for(reloading, 5)
        finally:
            for gate in (vetoing, posting, third_send, vetoing_again, loading, stalled):
                gate.set()
        await asyncio.wait_for(view.task_manager.wait_tasks(view.id), 5)
        await self._settle(view)

        assert self._final(second) == {
            "embed": "click"
        }, f"content the post replaced came back on its message: {self._final(second)}"

    async def test_a_refused_older_edit_still_ships_the_sends_own_content(self):
        """Content older than a vetoed send ships before the send's own. When
        Discord refused that older edit, the send's own content was never sent
        and the failure was logged as a subscriber error."""
        first, second = self._message(1000), self._message(2000)
        landed = []

        async def edit(**kwargs):
            if kwargs.get("content") == "click":
                raise discord.HTTPException(MagicMock(status=400, reason="Bad Request"), "refused")
            if kwargs.get("embed") is not None:
                landed.append(kwargs["embed"].title)
            return first

        first.edit = AsyncMock(side_effect=edit)
        context = self._context([first, second])

        class Clicky(self._gated()):
            async def _noop(self, interaction):
                await self.refresh(content="click")

        view = Clicky(context=context)
        await view.send(embed=discord.Embed(title="S0"))
        hang = asyncio.Event()

        async def stuck(**kwargs):
            await hang.wait()

        click = _make_interaction(user_id=1, message=first)
        click.response.edit_message = AsyncMock(side_effect=stuck)
        button = next(i for i in view.children if getattr(i, "custom_id", None) == "g:inc")
        view.presend_gate = asyncio.Event()
        view.presend_answer = False
        try:
            clicking = asyncio.create_task(view._scheduled_task(button, click))
            await until(lambda: click.response.edit_message.await_count == 1, timeout=2)
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="B")))
            for _ in range(10):
                await asyncio.sleep(0)
            await view.refresh(embed=discord.Embed(title="A"))
            await asyncio.wait_for(clicking, 5)
            view.presend_gate.set()
            assert await asyncio.wait_for(sending, 5) is None
        finally:
            view.presend_gate.set()
            hang.set()
        await asyncio.wait_for(view.task_manager.wait_tasks(view.id), 5)
        await self._settle(view)

        assert "A" in landed, f"the send's own content never shipped: {landed}"

    async def test_a_click_edit_that_fails_after_a_resend_stays_off_the_new_message(self):
        """A click's one-request edit was in flight when the view was sent
        again, then failed with a 500. The edit fell back to the view's
        message as it was by then, and the click's embed landed on the
        message the send had just posted."""
        first, second = self._message(1000), self._message(2000)
        context = self._context([first, second])

        class Clicky(self._gated()):
            outcome = None

            async def _noop(self, interaction):
                self.outcome = await self.refresh(embed=discord.Embed(title="click"))

        view = Clicky(context=context)
        await view.send(embed=discord.Embed(title="S0"))
        release = asyncio.Event()

        async def failing(**kwargs):
            await release.wait()
            raise discord.HTTPException(MagicMock(status=500, reason="Server Error"), "boom")

        click = _make_interaction(user_id=1, message=first)
        click.response.edit_message = AsyncMock(side_effect=failing)
        button = next(i for i in view.children if getattr(i, "custom_id", None) == "g:inc")
        try:
            clicking = asyncio.create_task(view._scheduled_task(button, click))
            await until(lambda: click.response.edit_message.await_count == 1, timeout=2)
            # The send waits for the click's edit before it closes the message
            # it left, so the edit fails once the new message is posted.
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="S1")))
            await until(lambda: view.message is second, timeout=2)
            release.set()
            await asyncio.wait_for(clicking, 5)
            assert await asyncio.wait_for(sending, 5) is second
        finally:
            release.set()
        await self._settle(view)

        assert view.outcome is RenderOutcome.DROPPED
        assert self._content(second) == [], f"the click's embed reached the new message"

    async def test_held_content_replays_in_the_order_it_was_asked_for(self):
        """Two refreshes held during a send set different parts of the
        message, and the replay sends them as they were made, older first."""
        first = self._message(1000)
        view = self._gated()(context=self._context([first]))
        await view.send(embed=discord.Embed(title="S0"))
        view.presend_gate = asyncio.Event()
        view.presend_answer = False
        try:
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="S1")))
            await until(lambda: view._sending_task is not None, timeout=2)
            await view.refresh(content="one")
            await view.refresh(embed=discord.Embed(title="two"))
            view.presend_gate.set()
            assert await asyncio.wait_for(sending, 5) is None
        finally:
            view.presend_gate.set()
        await self._settle(view)

        parts = [
            "content" if "content" in c.kwargs else "embed"
            for c in first.edit.await_args_list
            if "content" in c.kwargs or c.kwargs.get("embed") is not None
        ]
        assert parts == ["content", "embed"], parts

    async def test_a_click_edit_that_fails_after_an_interaction_resend_stays_off_it(self):
        """The same, with the view sent again from an interaction: the click's
        embed landed on the message the send had just posted."""
        first, second = self._message(1000), self._message(2000)

        class Clicky(self._gated()):
            outcome = None

            async def _noop(self, interaction):
                self.outcome = await self.refresh(embed=discord.Embed(title="click"))

        view = Clicky(context=self._context([first]))
        await view.send(embed=discord.Embed(title="S0"))
        release = asyncio.Event()

        async def failing(**kwargs):
            await release.wait()
            raise discord.HTTPException(MagicMock(status=500, reason="Server Error"), "boom")

        click = _make_interaction(user_id=1, message=first)
        click.response.edit_message = AsyncMock(side_effect=failing)
        posted = MagicMock(spec=discord.InteractionMessage)
        posted.id = 2000
        posted.edit = AsyncMock(return_value=posted)
        posted.channel.fetch_message = AsyncMock(return_value=second)
        again = _make_interaction(user_id=1)
        again.original_response = AsyncMock(return_value=posted)
        button = next(i for i in view.children if getattr(i, "custom_id", None) == "g:inc")
        try:
            clicking = asyncio.create_task(view._scheduled_task(button, click))
            await until(lambda: click.response.edit_message.await_count == 1, timeout=2)
            view.context = None
            view.interaction = again
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="S1")))
            await until(lambda: view.message is second, timeout=2)
            release.set()
            await asyncio.wait_for(clicking, 5)
            assert await asyncio.wait_for(sending, 5) is second
        finally:
            release.set()
        await self._settle(view)

        assert view.outcome is RenderOutcome.DROPPED
        clicked = [
            c for c in posted.edit.await_args_list if getattr(c.kwargs.get("embed"), "title", None)
        ]
        assert clicked == [], "the click's embed reached the new message"
        assert self._content(second) == []

    # Mention rules: a V1 edit rebuilds mentions from its content and a V2 edit
    # from its tree, each under that edit's own rules (Discord's Edit Message
    # reference). Replaying held calls owes the rules their own edits had.

    _USERS = discord.AllowedMentions(everyone=False, users=True, roles=False, replied_user=False)
    _QUIET = discord.AllowedMentions.none()

    @staticmethod
    def _rules(message, key):
        """The mention rules of each edit of ``message`` that carried ``key``."""
        return [
            call.kwargs["allowed_mentions"].to_dict()
            for call in message.edit.await_args_list
            if key in call.kwargs
        ]

    async def _two_refreshes_during_a_send(self, view_cls, first, second, calls):
        context = self._context([first, second])
        view = view_cls(context=context)
        await view.send()
        view.load_gate = asyncio.Event()
        sending = asyncio.create_task(view.send())
        for _ in range(10):
            await asyncio.sleep(0)
        for kwargs in calls:
            await view.refresh(**kwargs)
        view.load_gate.set()
        await asyncio.wait_for(sending, 5)
        await self._settle(view)
        return view

    def _quiet_v1(self):
        class Quiet(self._gated()):
            allowed_mentions = discord.AllowedMentions.none()

        return Quiet

    @staticmethod
    def _quiet_v2():
        from cascadeui.views.layout import StatefulLayoutView

        class QuietLayout(StatefulLayoutView):
            auto_defer_delay = 0.05
            allowed_mentions = discord.AllowedMentions.none()
            load_gate = None
            presend_gate = None
            presend_answer = True
            seed_gate = None
            seeding = False

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.add_item(discord.ui.TextDisplay("<@5> and <@6>"))

            async def on_pre_send(self, interaction):
                if self.presend_gate is not None:
                    await self.presend_gate.wait()
                return self.presend_answer

            async def seed_initial_state(self, state):
                if self.seed_gate is not None:
                    self.seeding = True
                    await self.seed_gate.wait()

            async def on_load(self):
                if self.load_gate is not None:
                    await self.load_gate.wait()

        return QuietLayout

    async def test_held_content_keeps_the_mention_rules_it_was_given_with(self):
        """A held call's mention rules were applied to a later call's content
        that set none, so its mentions were parsed under rules that content
        never had."""
        first, second = self._message(1000), self._message(2000)
        await self._two_refreshes_during_a_send(
            self._quiet_v1(),
            first,
            second,
            [
                {"content": "<@5> one", "allowed_mentions": self._USERS},
                {"content": "<@6> two"},
            ],
        )

        shipped = [
            c.kwargs["content"] for c in second.edit.await_args_list if "content" in c.kwargs
        ]
        assert shipped == ["<@6> two"], shipped
        assert self._rules(second, "content") == [
            self._QUIET.to_dict()
        ], "the newer content was parsed under the older call's mention rules"

    async def test_a_v1_edit_without_content_does_not_change_its_mention_rules(self):
        """Mention rules passed with an embed-only call were applied to content
        held from an earlier call. Discord rebuilds V1 mentions only when the
        content is edited, so that call's rules never governed it."""
        first, second = self._message(1000), self._message(2000)
        await self._two_refreshes_during_a_send(
            self._quiet_v1(),
            first,
            second,
            [
                {"content": "<@5> one"},
                {"embed": discord.Embed(title="E"), "allowed_mentions": self._USERS},
            ],
        )

        assert self._rules(second, "content") == [
            self._QUIET.to_dict()
        ], "the held content was parsed under an embed-only call's mention rules"

    async def test_a_v2_replay_uses_the_newest_calls_mention_rules(self):
        """A V2 edit rebuilds mentions from the whole tree, so the newest call
        governs. A held call's rules outlived a newer call that set none."""
        first, second = self._message(1000), self._message(2000)
        await self._two_refreshes_during_a_send(
            self._quiet_v2(),
            first,
            second,
            [
                {"attachments": [], "allowed_mentions": self._USERS},
                {"attachments": []},
            ],
        )

        assert self._rules(second, "attachments") == [
            self._QUIET.to_dict()
        ], "the replayed tree was parsed under an older call's mention rules"

    async def test_a_v2_replay_applies_mention_rules_a_newer_call_set(self):
        """The newer call of two set mention rules and passed no V1 content.
        A V2 edit rebuilds mentions from the tree under that call's rules, so
        the replay owes them even though no ``content`` came with them."""
        first, second = self._message(1000), self._message(2000)
        await self._two_refreshes_during_a_send(
            self._quiet_v2(),
            first,
            second,
            [
                {"attachments": []},
                {"attachments": [], "allowed_mentions": self._USERS},
            ],
        )

        assert self._rules(second, "attachments") == [
            self._USERS.to_dict()
        ], "the replayed tree dropped the mention rules its newest call set"

    async def test_a_later_v2_refresh_that_changes_nothing_keeps_the_mention_rules(self):
        """A plain refresh() of a V2 view whose tree did not change ships no
        edit, so it changes no mention rules; the held call's rules stand."""
        first, second = self._message(1000), self._message(2000)
        await self._two_refreshes_during_a_send(
            self._quiet_v2(),
            first,
            second,
            [{"attachments": [], "allowed_mentions": self._USERS}, {}],
        )

        assert self._rules(second, "attachments") == [
            self._USERS.to_dict()
        ], "a refresh() that edits nothing replaced the held call's mention rules"

    async def test_a_vetoed_send_replays_a_held_call_under_its_rules(self):
        """A V2 call held while a send was vetoed replays on the message the
        view stays on. The replayed edit carries no rules of its own, and the
        rules the call was made with were left with the vetoed send, so the
        edit went out under the view's default."""
        first = self._message(1000)
        view = self._quiet_v2()(context=self._context([first]))
        await view.send()
        view.presend_gate = asyncio.Event()
        view.presend_answer = False
        try:
            sending = asyncio.create_task(view.send())
            await until(lambda: view._sending_task is not None, timeout=2)
            held = await view.refresh(attachments=[], allowed_mentions=self._USERS)
            assert held is RenderOutcome.DEFERRED
            view.presend_gate.set()
            assert await asyncio.wait_for(sending, 5) is None
        finally:
            view.presend_gate.set()
        await self._settle(view)

        assert view.message is first
        assert self._rules(first, "attachments") == [
            self._USERS.to_dict()
        ], "the held call replayed under the view's default rules"

    async def test_a_send_cancelled_before_posting_replays_a_held_call_under_its_rules(self):
        """A send cancelled while another task's reload held the turn it
        waits for, before anything was posted, left the rules of a V2 call
        held during it behind, and the call replayed under the view's
        default."""
        from cascadeui.views.base import _RELOAD_WAITING

        first = self._message(1000)
        view = self._quiet_v2()(context=self._context([first]))
        await view.send()
        view.seed_gate = asyncio.Event()
        try:
            sending = asyncio.create_task(view.send())
            await until(lambda: view.seeding, timeout=2)
            # Takes the turn the send gave up after its own on_load().
            view.load_gate = asyncio.Event()
            reloading = asyncio.create_task(view.reload())
            await until(lambda: view._reload_task is reloading, timeout=2)
            view.seed_gate.set()
            await until(lambda: _RELOAD_WAITING.get(sending) is view, timeout=2)
            held = await view.refresh(attachments=[], allowed_mentions=self._USERS)
            assert held is RenderOutcome.DEFERRED
            sending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sending
            view.load_gate.set()
            await asyncio.wait_for(reloading, 5)
        finally:
            view.seed_gate.set()
            if view.load_gate is not None:
                view.load_gate.set()
        await self._settle(view)

        assert view.message is first
        assert self._rules(first, "attachments") == [
            self._USERS.to_dict()
        ], "the held call replayed under the view's default rules"

    async def test_a_state_render_the_replay_defers_again_keeps_its_place(self):
        """The replay after a send found the turn taken by a reload that
        started as the send ended, so its state render and a held call with
        mention rules both waited for that reload. Numbered anew, the state
        render came after that call and put the view's default rules back,
        though the state changed first."""
        from cascadeui.views.layout import StatefulLayoutView

        shipped = []

        class Counting(StatefulLayoutView):
            auto_defer_delay = 0.05
            allowed_mentions = discord.AllowedMentions.none()
            veto_gate = None
            load_gate = None
            reloading = None

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.count = 0
                self.add_item(discord.ui.TextDisplay("<@5> count=0"))

            async def on_pre_send(self, interaction):
                if self.veto_gate is None:
                    return True
                await self.veto_gate.wait()
                # Queued ahead of the replay the vetoed send schedules.
                self.reloading = asyncio.create_task(self.reload())
                return False

            async def on_load(self):
                if self.load_gate is not None:
                    await self.load_gate.wait()

            async def on_state_changed(self, state):
                self.children[0].content = f"<@5> count={self.count}"
                await self.refresh()

        first = self._message(1000)

        async def recording(**kwargs):
            rules = kwargs.get("allowed_mentions")
            shipped.append(
                (view.children[0].content, "attachments" in kwargs, rules and rules.to_dict())
            )
            return first

        first.edit = AsyncMock(side_effect=recording)
        view = Counting(context=self._context([first]))
        await view.send()
        view.veto_gate = asyncio.Event()
        try:
            sending = asyncio.create_task(view.send())
            await until(lambda: view._sending_task is not None, timeout=2)
            view.count = 1
            await view._render_from_state()
            held = await view.refresh(attachments=[], allowed_mentions=self._USERS)
            assert held is RenderOutcome.DEFERRED
            view.load_gate = asyncio.Event()
            view.veto_gate.set()
            assert await asyncio.wait_for(sending, 5) is None
            # The replay the vetoed send scheduled has run and deferred again.
            await until(lambda: view.reloading is not None and not view._deliveries, timeout=2)
            assert view._render_after_turn
            assert not any(attached for _, attached, _ in shipped), "shipped mid-reload"
            view.load_gate.set()
            await asyncio.wait_for(view.reloading, 5)
        finally:
            view.veto_gate.set()
            if view.load_gate is not None:
                view.load_gate.set()
        await self._settle(view)

        assert shipped[-1] == ("<@5> count=1", True, self._USERS.to_dict()), shipped

    async def test_the_sends_own_rebuild_is_not_a_change_after_a_held_call(self):
        """A call held while the send loaded set mention rules, the send's
        on_load then rebuilt the tree (new text, a button with a generated id
        the post renames), and a refresh() with no keywords held after the
        post changed nothing. The rebuild belongs to the send, so the held
        rules stand."""
        from cascadeui.components.base import StatefulButton
        from cascadeui.views.layout import StatefulLayoutView

        first, second = self._message(1000), self._message(2000)
        posting = asyncio.Event()
        posts = iter([first, second])

        async def post(**kwargs):
            message = next(posts)
            if message is second:
                await posting.wait()
            return message

        class Loaded(StatefulLayoutView):
            auto_defer_delay = 0.05
            allowed_mentions = discord.AllowedMentions.none()
            load_gate = None
            loads = 0

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self._compose()

            def _compose(self):
                # Built outside build_ui(), so the button keeps discord.py's
                # random id until a render ships the tree.
                self.clear_items()
                self.add_item(discord.ui.TextDisplay(f"<@5> load {self.loads}"))
                self.add_item(discord.ui.ActionRow(StatefulButton(label="go", callback=self._go)))

            async def _go(self, interaction):
                pass

            async def on_load(self):
                if self.load_gate is not None:
                    await self.load_gate.wait()
                self.loads += 1
                self._compose()

        context = self._context(post)
        view = Loaded(context=context)
        await view.send()
        view.load_gate = asyncio.Event()
        sending = asyncio.create_task(view.send())
        try:
            await until(lambda: view._reload_task is sending, timeout=2)
            held = await view.refresh(attachments=[], allowed_mentions=self._USERS)
            assert held is RenderOutcome.DEFERRED
            view.load_gate.set()
            await until(lambda: context.send.await_count == 2, timeout=2)
            assert await view.refresh() is RenderOutcome.DEFERRED
            posting.set()
            assert await asyncio.wait_for(sending, 5) is second
        finally:
            view.load_gate.set()
            posting.set()
        await self._settle(view)

        assert self._rules(second, "attachments") == [
            self._USERS.to_dict()
        ], "the send's own rebuild replaced the held call's mention rules"

    @staticmethod
    def _texted():
        from cascadeui.views.layout import StatefulLayoutView

        class Texted(StatefulLayoutView):
            auto_defer_delay = 0.05
            allowed_mentions = discord.AllowedMentions.none()
            load_gate = None
            render_gate = None
            rendering = False

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.text = "<@5> t0"
                self.add_item(discord.ui.TextDisplay(self.text))

            async def on_load(self):
                if self.load_gate is not None:
                    await self.load_gate.wait()

            async def on_state_changed(self, state):
                if self.render_gate is not None:
                    self.rendering = True
                    await self.render_gate.wait()
                self.children[0].content = self.text
                await self.refresh()

        return Texted

    async def test_a_late_render_held_by_the_next_send_keeps_a_newer_calls_rules(self):
        """The replay of a state change deferred during one send was still
        rendering when the next send began, and a V2 call with mention rules
        was held during that send. The late render, asked for before the
        call, was held after it and replaced the call's rules, so the call's
        attachments went out under the view's default."""
        first, second, third = self._message(1000), self._message(2000), self._message(3000)
        view = self._texted()(context=self._context([first, second, third]))
        await view.send()
        view.load_gate = asyncio.Event()
        view.render_gate = asyncio.Event()
        try:
            sending = asyncio.create_task(view.send())
            await until(lambda: view._reload_task is sending, timeout=2)
            view.text = "<@5> s1"
            await view._render_from_state()
            view.load_gate.set()
            assert await asyncio.wait_for(sending, 5) is second
            await until(lambda: view.rendering, timeout=2)
            view.load_gate = asyncio.Event()
            resending = asyncio.create_task(view.send())
            await until(lambda: view._sending_task is resending, timeout=2)
            held = await view.refresh(attachments=[], allowed_mentions=self._USERS)
            assert held is RenderOutcome.DEFERRED
            view.render_gate.set()
            await until(lambda: view._render_task is None, timeout=2)
            view.load_gate.set()
            assert await asyncio.wait_for(resending, 5) is third
        finally:
            view.load_gate.set()
            view.render_gate.set()
        await self._settle(view)

        assert [c.kwargs["allowed_mentions"].to_dict() for c in third.edit.await_args_list] == [
            self._USERS.to_dict()
        ], "an older render held by the send replaced the newer call's mention rules"

    async def test_a_task_a_late_render_starts_renders_as_its_own_call(self):
        """A state render replayed after a send started a task that fetched
        and then set an embed. The task copied the render's context and
        rendered as that older render, so an embed a click set meanwhile
        kept the newest call's embed off the message."""

        class Spawning(self._gated()):
            title = None
            fetched = None
            task = None

            async def on_state_changed(self, state):
                if self.title is None:
                    return
                if self.fetched is not None and self.task is None:
                    self.task = asyncio.create_task(self._fetch())
                await self.refresh(embed=discord.Embed(title=self.title))

            async def _fetch(self):
                await self.fetched.wait()
                await self.refresh(embed=discord.Embed(title="F"))

        first, second = self._message(1000), self._message(2000)
        view = Spawning(context=self._context([first, second]))
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        view.fetched = asyncio.Event()
        try:
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="S1")))
            await until(lambda: view._reload_task is sending, timeout=2)
            view.title = "st"
            await view._render_from_state()
            view.load_gate.set()
            assert await asyncio.wait_for(sending, 5) is second
            await until(lambda: view.task is not None, timeout=2)
            assert await view.refresh(embed=discord.Embed(title="C")) is RenderOutcome.RENDERED
            view.fetched.set()
            await asyncio.wait_for(view.task, 5)
        finally:
            view.load_gate.set()
            view.fetched.set()
        await self._settle(view)

        assert self._content(second)[-1:] == [
            {"embed": "F"}
        ], f"the spawned task's embed did not reach the message: {self._content(second)}"

    async def test_a_held_plain_refresh_keeps_its_place_after_a_replayed_edit_fails(self):
        """During a send, a state change was deferred, a plain refresh()
        changed the tree, and a call set mention rules. The replayed state
        render's edit failed at the transport, which clears the render
        baseline, so the held plain refresh shipped too. Numbered anew, it
        came after the call that set the rules and put the default back."""
        first, second = self._message(1000), self._message(2000)
        failures = [aiohttp.ClientConnectionError("connection reset")]

        async def edit(**kwargs):
            if failures:
                raise failures.pop()
            return second

        second.edit = AsyncMock(side_effect=edit)
        view = self._texted()(context=self._context([first, second]))
        await view.send()
        view.load_gate = asyncio.Event()
        try:
            sending = asyncio.create_task(view.send())
            await until(lambda: view._reload_task is sending, timeout=2)
            view.text = "<@5> s1"
            await view._render_from_state()
            view.children[0].content = "<@5> tb"
            assert await view.refresh() is RenderOutcome.DEFERRED
            assert await view.refresh(allowed_mentions=self._USERS) is RenderOutcome.DEFERRED
            view.load_gate.set()
            assert await asyncio.wait_for(sending, 5) is second
        finally:
            view.load_gate.set()
        await self._settle(view)

        assert not failures, "the replayed state render made no edit"
        last = second.edit.await_args_list[-1].kwargs["allowed_mentions"]
        assert (
            last.to_dict() == self._USERS.to_dict()
        ), "the held plain refresh put the default rules back over the newer call's"

    @pytest.mark.parametrize("after", ["sent_elsewhere", "refilled"])
    async def test_a_file_held_during_a_send_uploads_what_was_passed(self, after):
        """The held refresh kept the caller's own File, and the replay read it
        once the send finished, after the caller had sent it elsewhere (the
        replay raised on the closed stream) or refilled it (the replay
        uploaded the next image)."""
        first, second = self._message(1000), self._message(2000)
        view = self._gated()(context=self._context([first, second]))
        await view.send(embed=discord.Embed(title="S0"))
        chart = discord.File(io.BytesIO(b"chart v1"), filename="chart.png")
        view.load_gate = asyncio.Event()
        try:
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="S1")))
            await until(lambda: view._reload_task is sending, timeout=2)
            assert await view.refresh(attachments=[chart]) is RenderOutcome.DEFERRED
            reuse_file(chart, after)
            view.load_gate.set()
            await asyncio.wait_for(sending, 5)
        finally:
            view.load_gate.set()
        await self._settle(view)

        uploads = [
            f.fp.getvalue()
            for call in second.edit.await_args_list
            for f in call.kwargs.get("attachments") or ()
        ]
        assert uploads == [b"chart v1"], uploads

    async def test_a_close_during_a_send_still_shows_what_it_held(self):
        """An exit() made while a re-send loaded was carried out by the send,
        which posted nothing. The replay of an embed held meanwhile was a task
        the close's teardown cancelled, so the embed never reached the
        message the view stayed on."""
        first = self._live_after_edits(self._message(1000))
        second = self._message(2000)
        view = self._gated()(context=self._context([first, second]))
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        try:
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="S1")))
            await until(lambda: view._reload_task is sending, timeout=2)
            assert await view.refresh(embed=discord.Embed(title="H")) is RenderOutcome.DEFERRED
            assert await asyncio.wait_for(view.exit(), 5) is True
            view.load_gate.set()
            assert await asyncio.wait_for(sending, 5) is None
        finally:
            view.load_gate.set()
        await self._settle(view)

        assert view.message is first
        assert self._content(first) == [{"embed": "H"}], self._content(first)
        assert first.live and not first.live[-1], f"the message kept live controls: {first.live}"

    async def test_a_close_during_the_post_still_shows_what_the_send_held(self):
        """An exit() made while a re-send's post was in flight: the send
        posted and then closed the new message, and the close cancelled the
        replay of an embed held while the send loaded, so the embed never
        reached the message it was asked for on."""
        first = self._message(1000)
        second = self._live_after_edits(self._message(2000))
        posting, posted = asyncio.Event(), asyncio.Event()
        posts = iter([first, second])

        async def post(**kwargs):
            message = next(posts)
            if message is second:
                posted.set()
                await posting.wait()
            return message

        view = self._gated()(context=self._context(post))
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        try:
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="S1")))
            await until(lambda: view._reload_task is sending, timeout=2)
            assert await view.refresh(embed=discord.Embed(title="H")) is RenderOutcome.DEFERRED
            view.load_gate.set()
            await asyncio.wait_for(posted.wait(), 5)
            assert await asyncio.wait_for(view.exit(), 5) is True
            posting.set()
            assert await asyncio.wait_for(sending, 5) is None
        finally:
            view.load_gate.set()
            posting.set()
        await self._settle(view)

        assert self._content(second) == [{"embed": "H"}], self._content(second)
        assert second.live and not second.live[-1], f"the message kept live controls: {second.live}"

    async def test_a_timeout_during_a_send_still_shows_what_it_held(self):
        """on_timeout() called while a re-send loaded: as with an exit(), the
        close's teardown cancelled the replay of an embed held meanwhile."""
        first = self._live_after_edits(self._message(1000))
        second = self._message(2000)
        view = self._gated()(context=self._context([first, second]))
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        try:
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="S1")))
            await until(lambda: view._reload_task is sending, timeout=2)
            assert await view.refresh(embed=discord.Embed(title="H")) is RenderOutcome.DEFERRED
            await asyncio.wait_for(view.on_timeout(), 5)
            view.load_gate.set()
            assert await asyncio.wait_for(sending, 5) is None
        finally:
            view.load_gate.set()
        await self._settle(view)

        assert self._content(first) == [{"embed": "H"}], self._content(first)
        assert first.live and not first.live[-1], f"the message kept live controls: {first.live}"

    async def test_a_delete_during_a_send_edits_nothing_before_deleting(self):
        """A close that deletes the message leaves no replay running to edit
        it first with content held during the send, even when its teardown
        waits on a hook."""
        first, second = self._message(1000), self._message(2000)
        view = self._gated()(context=self._context([first, second]))
        await view.send(embed=discord.Embed(title="S0"))

        async def slow_hook(action, state):
            for _ in range(5):
                await asyncio.sleep(0)

        view.state_store.on("view_destroyed", slow_hook)
        view.load_gate = asyncio.Event()
        try:
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="S1")))
            await until(lambda: view._reload_task is sending, timeout=2)
            assert await view.refresh(embed=discord.Embed(title="H")) is RenderOutcome.DEFERRED
            assert await asyncio.wait_for(view.exit(delete_message=True), 5) is True
            view.load_gate.set()
            assert await asyncio.wait_for(sending, 5) is None
        finally:
            view.load_gate.set()
            view.state_store.off("view_destroyed", slow_hook)
        await self._settle(view)

        first.delete.assert_awaited_once()
        assert first.edit.await_count == 0, first.edit.await_args_list

    async def test_a_raising_state_render_leaves_held_content_to_ship(self, caplog):
        """A state change and an embed were both deferred during a re-send.
        The replay ran the state render and the held content under one try,
        so an on_state_changed that raised also dropped the embed."""

        class Raising(self._gated()):
            async def on_state_changed(self, state):
                raise KeyError("missing row")

        first, second = self._message(1000), self._message(2000)
        view = Raising(context=self._context([first, second]))
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        try:
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="S1")))
            await until(lambda: view._reload_task is sending, timeout=2)
            await view._render_from_state()
            assert view._deferred_origin, "the state render was not deferred"
            assert await view.refresh(embed=discord.Embed(title="H")) is RenderOutcome.DEFERRED
            view.load_gate.set()
            assert await asyncio.wait_for(sending, 5) is second
        finally:
            view.load_gate.set()
        await self._settle(view)

        assert any("missing row" in r.getMessage() for r in caplog.records), "nothing raised"
        assert self._content(second)[-1:] == [{"embed": "H"}], self._content(second)

    async def test_a_held_plain_refresh_that_fails_leaves_held_content_to_ship(self):
        """A plain refresh() and an embed were both held during a re-send, and
        the replayed plain refresh's edit failed. Its raise left the replay
        before the embed shipped."""
        first, second = self._message(1000), self._message(2000)
        posts = iter([first, second])
        failures = [discord.HTTPException(MagicMock(status=503, reason="Unavailable"), "busy")]

        async def post(**kwargs):
            message = next(posts)
            if message is second:
                # Another task changes the tree while the post is in flight.
                view.children[0].label = "changed"
            return message

        async def edit(**kwargs):
            if "embed" not in kwargs and failures:
                raise failures.pop()
            return second

        second.edit = AsyncMock(side_effect=edit)
        view = self._gated()(context=self._context(post))
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        try:
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="S1")))
            await until(lambda: view._reload_task is sending, timeout=2)
            assert await view.refresh() is RenderOutcome.DEFERRED
            assert await view.refresh(embed=discord.Embed(title="H")) is RenderOutcome.DEFERRED
            view.load_gate.set()
            assert await asyncio.wait_for(sending, 5) is second
        finally:
            view.load_gate.set()
        await self._settle(view)

        assert not failures, "the plain refresh never reached the message"
        assert self._content(second)[-1:] == [{"embed": "H"}], self._content(second)

    async def test_a_late_render_made_through_gather_keeps_its_number(self, monkeypatch):
        """A state change and then an embed were deferred during a re-send.
        The replayed on_state_changed rendered through asyncio.gather(), whose
        child task did not count as the late render, so the render took a
        number newer than the embed's and the embed never shipped. The child's
        edit also counted the state render's own task as another task
        building the tree and held itself behind that render; the gathered
        refresh renders in place and reports RENDERED, as the same call
        awaited directly does."""
        schedule_bounded_waits_as_before_312(monkeypatch)
        gathered = []

        class Gathering(self._gated()):
            async def on_state_changed(self, state):
                gathered.extend(
                    await asyncio.gather(self.refresh(embed=discord.Embed(title="state")))
                )

        first, second = self._message(1000), self._message(2000)
        view = Gathering(context=self._context([first, second]))
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        try:
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="S1")))
            await until(lambda: view._reload_task is sending, timeout=2)
            await view._render_from_state()
            assert view._deferred_origin, "the state render was not deferred"
            assert await view.refresh(embed=discord.Embed(title="H")) is RenderOutcome.DEFERRED
            view.load_gate.set()
            assert await asyncio.wait_for(sending, 5) is second
        finally:
            view.load_gate.set()
        await self._settle(view)

        assert gathered == [RenderOutcome.RENDERED], gathered
        assert self._content(second)[-1:] == [{"embed": "H"}], self._content(second)

    @staticmethod
    def _cascade_warnings(caplog):
        return [
            r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui") and r.levelno >= logging.WARNING
        ]

    async def test_a_task_a_late_render_starts_is_its_own_call_while_it_runs(self):
        """A state change was deferred behind a reload, a click then set an
        embed, and the replayed state render started a task that set another
        embed while the render was still running. That task took the late
        render's older number, so its embed, the newest, was dropped under
        the click's."""
        state_fetch, spawn_fetch, in_render = asyncio.Event(), asyncio.Event(), asyncio.Event()
        results = []

        class Spawning(self._gated()):
            title = None
            task = None

            async def on_state_changed(self, state):
                if self.title is None:
                    return
                if self.task is None:
                    self.task = asyncio.create_task(self._later())
                in_render.set()
                await state_fetch.wait()
                await self.refresh(embed=discord.Embed(title=self.title))

            async def _later(self):
                await spawn_fetch.wait()
                results.append(await self.refresh(embed=discord.Embed(title="F")))

        first = self._message(1000)
        view = Spawning(context=self._context([first]))
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        try:
            reloading = asyncio.create_task(view.reload())
            await until(lambda: view._reload_task is reloading, timeout=2)
            view.title = "st"
            await view._render_from_state()
            assert view._deferred_origin, "the state render was not deferred"
            assert await view.refresh(embed=discord.Embed(title="C")) is RenderOutcome.RENDERED
            view.load_gate.set()
            await asyncio.wait_for(reloading, 5)
            await asyncio.wait_for(in_render.wait(), 2)
            spawn_fetch.set()
            await until(lambda: results, timeout=2)
            state_fetch.set()
        finally:
            view.load_gate.set()
            spawn_fetch.set()
            state_fetch.set()
        await self._settle(view)

        assert results == [RenderOutcome.RENDERED], results
        assert self._content(first)[-1:] == [{"embed": "F"}], self._content(first)

    async def test_every_refresh_a_late_render_makes_takes_its_number(self):
        """A replayed state render made two refreshes after a click had set
        the content. The second took a number of its own, so the content the
        late render asked for put back what the newer click replaced."""

        class Twice(self._gated()):
            go = False

            async def on_state_changed(self, state):
                if self.go:
                    self.go = False
                    await self.refresh(embed=discord.Embed(title="st"))
                    await self.refresh(content="B")

        first = self._message(1000)
        view = Twice(context=self._context([first]))
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        try:
            reloading = asyncio.create_task(view.reload())
            await until(lambda: view._reload_task is reloading, timeout=2)
            view.go = True
            await view._render_from_state()
            assert view._deferred_origin, "the state render was not deferred"
            assert await view.refresh(content="C") is RenderOutcome.RENDERED
            view.load_gate.set()
            await asyncio.wait_for(reloading, 5)
        finally:
            view.load_gate.set()
        await self._settle(view)

        contents = [
            c.kwargs["content"] for c in first.edit.await_args_list if "content" in c.kwargs
        ]
        assert contents[-1:] == ["C"], contents

    async def test_a_render_that_coalesced_into_a_late_render_is_a_call_of_its_own(self):
        """A replayed state render, numbered for a change deferred behind a
        reload, showed nothing; a click set an embed while it fetched; and a
        newer state change coalesced into it. The re-run kept the late
        render's older number, so the newest change's embed was dropped under
        the click's."""
        fetching, fetched = asyncio.Event(), asyncio.Event()

        class Coalescing(self._gated()):
            armed = False
            title = None

            async def on_state_changed(self, state):
                if not self.armed:
                    return
                title = self.title
                fetching.set()
                await fetched.wait()
                if title is not None:
                    await self.refresh(embed=discord.Embed(title=title))

        first = self._message(1000)
        view = Coalescing(context=self._context([first]))
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        try:
            reloading = asyncio.create_task(view.reload())
            await until(lambda: view._reload_task is reloading, timeout=2)
            view.armed = True
            await view._render_from_state()
            assert view._deferred_origin, "the state render was not deferred"
            view.load_gate.set()
            await asyncio.wait_for(reloading, 5)
            await asyncio.wait_for(fetching.wait(), 2)
            assert await view.refresh(embed=discord.Embed(title="C")) is RenderOutcome.RENDERED
            view.title = "N"
            await view._render_from_state()
            assert view._update_pending, "the newer change did not coalesce"
            fetched.set()
        finally:
            view.load_gate.set()
            fetched.set()
        await self._settle(view)

        assert self._content(first)[-1:] == [{"embed": "N"}], self._content(first)

    async def test_a_task_a_late_render_starts_is_its_own_call_once_the_render_returns(self):
        """A replayed state render started a task, and after the render had
        returned and a click had set an embed, that task refreshed through
        asyncio.gather(). The gathered refresh took the late render's older
        number, so its embed, the newest, was dropped under the click's, and
        every later one the task made would have been too."""
        tick = asyncio.Event()
        results = []

        class Ticking(self._gated()):
            go = False
            task = None

            async def on_state_changed(self, state):
                if self.go and self.task is None:
                    self.task = asyncio.create_task(self._tick())

            async def _tick(self):
                await tick.wait()
                (outcome,) = await asyncio.gather(self.refresh(embed=discord.Embed(title="T")))
                results.append(outcome)

        first = self._message(1000)
        view = Ticking(context=self._context([first]))
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        try:
            reloading = asyncio.create_task(view.reload())
            await until(lambda: view._reload_task is reloading, timeout=2)
            view.go = True
            await view._render_from_state()
            assert view._deferred_origin, "the state render was not deferred"
            assert await view.refresh(embed=discord.Embed(title="C")) is RenderOutcome.RENDERED
            view.load_gate.set()
            await asyncio.wait_for(reloading, 5)
            await until(lambda: view.task is not None, timeout=2)
            # The replayed render has returned; the task it started renders now.
            await self._settle(view)
            tick.set()
            await until(lambda: results, timeout=2)
        finally:
            view.load_gate.set()
            tick.set()
        await self._settle(view)

        assert results == [RenderOutcome.RENDERED], results
        assert self._content(first)[-1:] == [{"embed": "T"}], self._content(first)

    async def test_a_coalesced_render_deferred_after_a_late_render_is_a_call_of_its_own(self):
        """A replayed state render, numbered for a change deferred behind a
        reload, showed nothing; a click set an embed while it fetched; a newer
        state change coalesced into it; and another reload then took the
        turn. The coalesced re-run was deferred under the late render's older
        number, so when that reload released, the newest change's embed was
        dropped under the click's."""
        fetching, fetched = asyncio.Event(), asyncio.Event()

        class Coalescing(self._gated()):
            armed = False
            title = None

            async def on_state_changed(self, state):
                if not self.armed:
                    return
                title = self.title
                fetching.set()
                await fetched.wait()
                if title is not None:
                    await self.refresh(embed=discord.Embed(title=title))

        first = self._message(1000)
        view = Coalescing(context=self._context([first]))
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        try:
            reloading = asyncio.create_task(view.reload())
            await until(lambda: view._reload_task is reloading, timeout=2)
            view.armed = True
            await view._render_from_state()
            assert view._deferred_origin, "the state render was not deferred"
            view.load_gate.set()
            await asyncio.wait_for(reloading, 5)
            await asyncio.wait_for(fetching.wait(), 2)
            assert await view.refresh(embed=discord.Embed(title="C")) is RenderOutcome.RENDERED
            view.title = "N"
            await view._render_from_state()
            assert view._update_pending, "the newer change did not coalesce"
            view.load_gate = asyncio.Event()
            # Waiting for the render to finish, the reload claims the turn.
            again = asyncio.create_task(view.reload())
            await until(lambda: view._turn_claims, timeout=2)
            fetched.set()
            await until(lambda: view._reload_task is again, timeout=2)
            assert view._deferred_origin, "the coalesced re-run was not deferred"
            view.load_gate.set()
            await asyncio.wait_for(again, 5)
        finally:
            view.load_gate.set()
            fetched.set()
        await self._settle(view)

        assert self._content(first)[-1:] == [{"embed": "N"}], self._content(first)

    async def test_another_views_render_inside_a_late_render_keeps_its_number(self):
        """A replayed state render, numbered for a change deferred behind a
        reload, updated a second view's session. That view rendered inline,
        and a notification that coalesced into its render re-ran it, which
        cleared the late render's number in the task they shared, so the late
        render's embed covered the newer click's."""
        b_gate, in_b = asyncio.Event(), asyncio.Event()

        class Other(self._gated()):
            subscribed_actions = None
            armed = False
            runs = 0

            async def on_state_changed(self, state):
                if not self.armed:
                    return
                self.runs += 1
                if self.runs == 1:
                    in_b.set()
                    await b_gate.wait()

        class Late(self._gated()):
            go = False
            other = None

            async def on_state_changed(self, state):
                if not self.go:
                    return
                self.go = False
                await self.other.update_session(seen=1)
                await self.refresh(embed=discord.Embed(title="st"))

        first = self._message(1000)
        view = Late(context=self._context([first]))
        await view.send(embed=discord.Embed(title="S0"))
        other = Other(context=self._context([self._message(1100)]))
        await other.send(embed=discord.Embed(title="B0"))
        view.other = other
        await self._settle(view)
        view.load_gate = asyncio.Event()
        try:
            reloading = asyncio.create_task(view.reload())
            await until(lambda: view._reload_task is reloading, timeout=2)
            view.go = True
            await view._render_from_state()
            assert view._deferred_origin, "the state render was not deferred"
            assert await view.refresh(embed=discord.Embed(title="C")) is RenderOutcome.RENDERED
            other.armed = True
            view.load_gate.set()
            await asyncio.wait_for(reloading, 5)
            await asyncio.wait_for(in_b.wait(), 3)
            await other._render_from_state()
            assert other._update_pending, "the second view's notification did not coalesce"
            b_gate.set()
        finally:
            view.load_gate.set()
            b_gate.set()
        await self._settle(view)
        await self._settle(other)

        assert other.runs == 2, other.runs
        assert self._content(first)[-1:] == [{"embed": "C"}], self._content(first)

    async def test_a_late_render_that_refreshes_twice_ships_the_later_mention_rules(self):
        """A state change deferred behind a reload was rendered late through
        two refreshes, the second with its own mention rules. The two share
        the late render's number, and the second's rules were ignored as
        though older, so the result went out under the first call's."""
        users = discord.AllowedMentions(everyone=False, users=True, roles=False)
        roles = discord.AllowedMentions(everyone=False, users=False, roles=True)

        class Twice(self._quiet_v2()):
            go = False

            async def on_state_changed(self, state):
                if self.go:
                    self.go = False
                    self.children[0].content = "<@5> x"
                    await self.refresh(allowed_mentions=users)
                    self.children[0].content = "<@5> y"
                    await self.refresh(allowed_mentions=roles)

        first = self._message(1000)
        view = Twice(context=self._context([first]))
        await view.send()
        view.load_gate = asyncio.Event()
        try:
            reloading = asyncio.create_task(view.reload())
            await until(lambda: view._reload_task is reloading, timeout=2)
            view.go = True
            await view._render_from_state()
            assert view._deferred_origin, "the state render was not deferred"
            view.load_gate.set()
            await asyncio.wait_for(reloading, 5)
        finally:
            view.load_gate.set()
        await self._settle(view)

        assert self._rules(first, "view")[-2:] == [users.to_dict(), roles.to_dict()], self._rules(
            first, "view"
        )

    async def test_a_replayed_render_that_navigates_sends_nothing_held_after_it(self, caplog):
        """During a re-send a plain refresh() was held and a state change was
        deferred. The replay's state render pushed another view, which took
        the message, and the replay then sent the held refresh through the
        view that had handed it on, warning about a call the user never
        made."""

        class Results(StatefulView):
            pass

        class Game(self._gated()):
            over = False
            pushed = None

            async def on_state_changed(self, state):
                if self.over:
                    self.over = False
                    self.pushed = await self.push(Results)

        first, second = self._message(1000), self._message(2000)
        view = Game(context=self._context([first, second]))
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        try:
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="S1")))
            await until(lambda: view._reload_task is sending, timeout=2)
            assert await view.refresh() is RenderOutcome.DEFERRED
            view.over = True
            await view._render_from_state()
            assert view._deferred_origin, "the state render was not deferred"
            view.load_gate.set()
            assert await asyncio.wait_for(sending, 5) is second
            await until(lambda: view.pushed is not None, timeout=2)
        finally:
            view.load_gate.set()
        await self._settle(view)

        assert view.current_view is view.pushed
        assert not self._cascade_warnings(caplog), self._cascade_warnings(caplog)

    async def test_held_content_a_closed_bot_cannot_send_is_not_a_warning(self, caplog):
        """An embed held during a re-send was still to ship when the view's
        bot closed. Its edit failed on the closed session and was logged as a
        warning, which no other edit the library makes after its bot closed
        is."""
        closed = []
        first, second = self._message(1000), self._message(2000)

        async def edit(**kwargs):
            closed.append(True)
            await refused_by_closed_session()

        second.edit = AsyncMock(side_effect=edit)
        view = self._gated()(context=self._context([first, second]))
        view._client_closed = lambda: bool(closed)
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        try:
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="S1")))
            await until(lambda: view._reload_task is sending, timeout=2)
            assert await view.refresh(embed=discord.Embed(title="H")) is RenderOutcome.DEFERRED
            view.load_gate.set()
            assert await asyncio.wait_for(sending, 5) is second
        finally:
            view.load_gate.set()
        await self._settle(view)

        assert second.edit.await_count == 1, "the held embed was never tried"
        assert not self._cascade_warnings(caplog), self._cascade_warnings(caplog)

    async def test_a_render_a_closed_bot_cannot_send_is_not_an_error(self, caplog):
        """A state change reached a view after its bot had closed, and the
        render's edit failed on the closed session. The failure reached the
        store as an error with a traceback, which no other edit the library
        makes after its bot closed is."""
        closed = []

        class Rendering(self._gated()):
            async def on_state_changed(self, state):
                await self.refresh(embed=discord.Embed(title="st"))

        first = self._message(1000)

        async def edit(**kwargs):
            if closed:
                await refused_by_closed_session()
            return first

        first.edit = AsyncMock(side_effect=edit)
        view = Rendering(context=self._context([first]))
        view._client_closed = lambda: bool(closed)
        await view.send(embed=discord.Embed(title="S0"))
        closed.append(True)
        await view._handle_state_notification(view.state_store.state, {"type": "TEST"})

        assert first.edit.await_count >= 1, "the render never reached the closed session"
        errors = [
            r
            for r in caplog.records
            if r.levelno >= logging.ERROR and r.name.startswith("cascadeui")
        ]
        assert not errors, [r.getMessage() for r in errors]

    async def test_a_postponed_render_a_closed_bot_cannot_send_is_not_an_error(self, caplog):
        """A state change was deferred behind a reload, and the bot closed
        before the reload released. The replayed render's edit failed on the
        closed session and was logged as an error with a traceback."""
        closed, tried = [], []

        class Rendering(self._gated()):
            go = False

            async def on_state_changed(self, state):
                if self.go:
                    await self.refresh(embed=discord.Embed(title="st"))

        first = self._message(1000)

        async def edit(**kwargs):
            if closed and "embed" in kwargs:
                tried.append(True)
                await refused_by_closed_session()
            return first

        first.edit = AsyncMock(side_effect=edit)
        view = Rendering(context=self._context([first]))
        view._client_closed = lambda: bool(closed)
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        try:
            reloading = asyncio.create_task(view.reload())
            await until(lambda: view._reload_task is reloading, timeout=2)
            view.go = True
            await view._render_from_state()
            assert view._deferred_origin, "the state render was not deferred"
            closed.append(True)
            view.load_gate.set()
            await asyncio.wait_for(reloading, 5)
        finally:
            view.load_gate.set()
        await self._settle(view)

        assert tried, "the replayed render never reached the closed session"
        errors = [
            r
            for r in caplog.records
            if r.levelno >= logging.ERROR and r.name.startswith("cascadeui")
        ]
        assert not errors, [r.getMessage() for r in errors]

    async def test_a_freeze_after_held_v2_content_ends_under_the_views_rules(self):
        """A V2 view was sent again, another task's refresh with a file and
        its own mention rules was held during the post, and the view was
        closed meanwhile. The close froze the new message under the view's
        rules, and the held edit, sent after it, put its own rules back, so
        the frozen panel ended under rules its last render never set."""
        from cascadeui.components.base import StatefulButton

        users = discord.AllowedMentions(everyone=False, users=True, roles=False)
        first, second = self._message(1000), self._message(2000)
        posting, posted = asyncio.Event(), asyncio.Event()
        posts = iter([first, second])

        async def post(**kwargs):
            message = next(posts)
            if message is second:
                posting.set()
                await posted.wait()
            return message

        class WithControls(self._quiet_v2()):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                # Something to disable, so the close sends a freeze.
                button = StatefulButton(label="+1", custom_id="q:inc", callback=self._noop)
                self.add_item(discord.ui.ActionRow(button))

            async def _noop(self, interaction):
                pass

        view = WithControls(context=self._context(post))
        await view.send()
        try:
            sending = asyncio.create_task(view.send())
            await asyncio.wait_for(posting.wait(), 2)
            held = await view.refresh(
                attachments=[discord.File(io.BytesIO(b"h"), filename="h.txt")],
                allowed_mentions=users,
            )
            assert held is RenderOutcome.DEFERRED
            closing = asyncio.create_task(view.exit())
            for _ in range(10):
                await asyncio.sleep(0)
            posted.set()
            await asyncio.wait_for(sending, 5)
            await asyncio.wait_for(closing, 5)
        finally:
            posted.set()
        await self._settle(view)

        edits = [c.kwargs for c in second.edit.await_args_list if "view" in c.kwargs]
        shipped = [(sorted(e), e["allowed_mentions"].to_dict()) for e in edits]
        # The held edit lands before or after the freeze depending on the
        # interpreter's scheduling; either way the message ends under the
        # view's rules with the file on it.
        assert any("attachments" in e for e in edits), f"the held edit never shipped: {shipped}"
        assert shipped[-1][1] == discord.AllowedMentions.none().to_dict(), shipped

    async def test_a_late_render_that_closes_its_view_keeps_newer_mention_rules(self):
        """A state change was deferred behind a reload, and while it waited
        another task refreshed the view under its own mention rules. The late
        render then closed the view and put up a bare final card. The freeze
        recorded the view's rules over the newer call's, so the card went out
        under rules older than the ones the message already had."""
        from cascadeui.components.base import StatefulButton

        users = discord.AllowedMentions(everyone=False, users=True, roles=False)
        shown = []

        class Late(self._quiet_v2()):
            go = False
            outcome = None

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                button = StatefulButton(label="+1", custom_id="q:inc", callback=self._noop)
                self.add_item(discord.ui.ActionRow(button))

            async def _noop(self, interaction):
                pass

            async def on_state_changed(self, state):
                if self.go:
                    self.go = False
                    await self.exit()
                    self.children[0].content = "over"
                    self.outcome = await self.refresh()

        first = self._message(1000)

        async def edit(**kwargs):
            if "view" in kwargs:
                shown.append((kwargs["view"].children[0].content, kwargs.get("allowed_mentions")))
            return first

        first.edit = AsyncMock(side_effect=edit)
        view = Late(context=self._context([first]))
        await view.send()
        view.load_gate = asyncio.Event()
        try:
            reloading = asyncio.create_task(view.reload())
            await until(lambda: view._reload_task is reloading, timeout=2)
            view.go = True
            await view._render_from_state()
            assert view._deferred_origin, "the state render was not deferred"
            view.children[0].content = "newer"
            await view.refresh(allowed_mentions=users)
            view.load_gate.set()
            await asyncio.wait_for(reloading, 5)
            await until(lambda: view.outcome is not None, timeout=2)
        finally:
            view.load_gate.set()
        await self._settle(view)

        assert view.outcome is RenderOutcome.RENDERED, view.outcome
        text, rules = shown[-1]
        assert text == "over", shown
        assert rules is not None and rules.to_dict() == users.to_dict(), shown

    async def test_content_held_before_a_replayed_render_that_navigates_lands_first(self):
        """During a re-send an embed was held and then a state change was
        deferred. The replay's state render pushed another view first, and
        the embed, asked for before that render, was dropped instead of
        reaching the message ahead of the push."""

        class Results(StatefulView):
            pass

        class Game(self._gated()):
            over = False
            pushed = None

            async def on_state_changed(self, state):
                if self.over:
                    self.over = False
                    self.pushed = await self.push(Results)

        first, second = self._message(1000), self._message(2000)
        view = Game(context=self._context([first, second]))
        await view.send(embed=discord.Embed(title="S0"))
        view.load_gate = asyncio.Event()
        try:
            sending = asyncio.create_task(view.send(embed=discord.Embed(title="S1")))
            await until(lambda: view._reload_task is sending, timeout=2)
            assert await view.refresh(embed=discord.Embed(title="H")) is RenderOutcome.DEFERRED
            view.over = True
            await view._render_from_state()
            assert view._deferred_origin, "the state render was not deferred"
            view.load_gate.set()
            assert await asyncio.wait_for(sending, 5) is second
            await until(lambda: view.pushed is not None, timeout=2)
        finally:
            view.load_gate.set()
        await self._settle(view)

        assert {"embed": "H"} in self._content(second), self._content(second)

    @pytest.mark.parametrize("close", ["exit", "timeout"])
    async def test_a_late_render_that_closes_its_view_still_ships_its_final_card(self, close):
        """A state change deferred behind a reload ended the session: its
        render closed the view, then put up a final card with its own mention
        rules. The card was skipped as older than the close's freeze, and then,
        once it shipped, it went out under the freeze's rules instead of its
        own."""
        from cascadeui.components.base import StatefulButton

        roles = discord.AllowedMentions(everyone=False, users=False, roles=True)
        shown = []

        class Late(self._quiet_v2()):
            go = False
            outcome = None

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                button = StatefulButton(label="+1", custom_id="q:inc", callback=self._noop)
                self.add_item(discord.ui.ActionRow(button))

            async def _noop(self, interaction):
                pass

            async def on_state_changed(self, state):
                if self.go:
                    self.go = False
                    await (self.exit() if close == "exit" else self.on_timeout())
                    self.children[0].content = "over"
                    self.outcome = await self.refresh(allowed_mentions=roles)

        first = self._message(1000)

        async def edit(**kwargs):
            if "view" in kwargs:
                view = kwargs["view"]
                live = [
                    item
                    for item in view.walk_children()
                    if isinstance(item, discord.ui.Button) and not item.disabled
                ]
                shown.append((view.children[0].content, bool(live), kwargs.get("allowed_mentions")))
            return first

        first.edit = AsyncMock(side_effect=edit)
        view = Late(context=self._context([first]))
        await view.send()
        view.load_gate = asyncio.Event()
        try:
            reloading = asyncio.create_task(view.reload())
            await until(lambda: view._reload_task is reloading, timeout=2)
            view.go = True
            await view._render_from_state()
            assert view._deferred_origin, "the state render was not deferred"
            view.load_gate.set()
            await asyncio.wait_for(reloading, 5)
            await until(lambda: view.outcome is not None, timeout=2)
        finally:
            view.load_gate.set()
        await self._settle(view)

        assert view.outcome is RenderOutcome.RENDERED, view.outcome
        text, live, rules = shown[-1]
        assert (text, live) == ("over", False), shown
        assert rules.to_dict() == roles.to_dict(), shown

    async def test_a_stopped_child_its_parent_closes_still_shows_what_it_held(self):
        """A child sent again had an embed held during its post, and user code
        stopped it while the replay's edit was in flight. The parent's exit
        then tore the stopped child down, which cancelled the replay, so the
        embed never reached the child's message."""
        parent = self._gated()(context=self._context([self._message(500)]))
        await parent.send(embed=discord.Embed(title="P"))
        first, second = self._message(1000), self._message(2000)
        post_started, posting, edit_gate = asyncio.Event(), asyncio.Event(), asyncio.Event()
        posts = iter([first, second])
        landed = []

        async def post(**kwargs):
            message = next(posts)
            if message is second:
                post_started.set()
                await posting.wait()
            return message

        async def edit(**kwargs):
            await edit_gate.wait()
            embed = kwargs.get("embed")
            landed.append(embed.title if embed else None)
            return second

        second.edit = AsyncMock(side_effect=edit)
        child = self._gated()(context=self._context(post), parent=parent)
        await child.send(embed=discord.Embed(title="S0"))
        try:
            sending = asyncio.create_task(child.send(embed=discord.Embed(title="S1")))
            await asyncio.wait_for(post_started.wait(), 2)
            assert await child.refresh(embed=discord.Embed(title="H")) is RenderOutcome.DEFERRED
            posting.set()
            assert await asyncio.wait_for(sending, 5) is second
            await until(lambda: any(not t.done() for t in child._deliveries), timeout=2)
            child.stop()
            assert await asyncio.wait_for(parent.exit(), 5) is True
            edit_gate.set()
            await child.task_manager.wait_tasks(child.id)
        finally:
            posting.set()
            edit_gate.set()

        assert child._torn_down()
        assert "H" in landed, f"the held embed never reached the child's message: {landed}"

    async def test_a_late_call_held_by_a_vetoed_send_keeps_its_rules(self):
        """A state change arrived while a re-send's post was in flight, and
        its replay's on_state_changed made a V2 call with mention rules while
        the next send was being vetoed. The view stayed on its message, and
        the call's attachments replayed under the view's default instead of
        the rules it was made with."""
        users = self._USERS

        class Late(self._texted()):
            presend_gate = None

            async def on_pre_send(self, interaction):
                if self.presend_gate is None:
                    return True
                await self.presend_gate.wait()
                return False

            async def on_state_changed(self, state):
                if self.render_gate is not None:
                    self.rendering = True
                    await self.render_gate.wait()
                await self.refresh(attachments=[], allowed_mentions=users)

        first, second = self._message(1000), self._message(2000)
        posting, posted = asyncio.Event(), asyncio.Event()
        posts = iter([first, second])

        async def post(**kwargs):
            message = next(posts)
            if message is second:
                posted.set()
                await posting.wait()
            return message

        view = Late(context=self._context(post))
        await view.send()
        view.render_gate = asyncio.Event()
        try:
            sending = asyncio.create_task(view.send())
            await asyncio.wait_for(posted.wait(), 5)
            # Deferred, numbered after the post serialized its tree.
            await view._render_from_state()
            posting.set()
            assert await asyncio.wait_for(sending, 5) is second
            await until(lambda: view.rendering, timeout=2)
            view.presend_gate = asyncio.Event()
            vetoed = asyncio.create_task(view.send())
            await until(lambda: view._sending_task is vetoed, timeout=2)
            view.render_gate.set()
            await until(lambda: view._render_task is None, timeout=2)
            view.presend_gate.set()
            assert await asyncio.wait_for(vetoed, 5) is None
        finally:
            posting.set()
            view.render_gate.set()
            if view.presend_gate is not None:
                view.presend_gate.set()
        await self._settle(view)

        assert view.message is second
        assert self._rules(second, "attachments") == [
            users.to_dict()
        ], "the late call replayed under the view's default rules"


class TestClicksFromAnEarlierRenderAreAnswered:
    """A generated id follows the button's label, so a label that counts
    something gives the button a new id on each render. A click sent from
    the render before carried an id discord.py no longer knew, and it was
    dropped unanswered: "This interaction failed" (a rematch vote's second
    click, on the live test bot)."""

    @pytest.fixture(autouse=True)
    async def _stop_stored_views(self, monkeypatch):
        """A view a real view store holds runs discord.py's timeout task,
        which a test leaving the view open leaves pending at the loop's close."""
        from discord.ui.view import ViewStore

        stored = []
        add_view = ViewStore.add_view

        def _add_view(store, view, message_id=None):
            stored.append(view)
            return add_view(store, view, message_id)

        monkeypatch.setattr(ViewStore, "add_view", _add_view)
        yield
        for view in stored:
            view.stop()
        await asyncio.sleep(0)

    @staticmethod
    def _bot():
        # A real client, never logged in: the send wires only a discord.Client.
        return discord.Client(intents=discord.Intents.none())

    @staticmethod
    def _game(calls):
        from discord.ui import ActionRow
        from helpers import RenderableLayoutView

        from cascadeui.components.base import StatefulButton

        class Game(RenderableLayoutView):
            auto_defer_delay = 0.05

            def __init__(self, **kwargs):
                self.votes = 0
                super().__init__(**kwargs)
                self.build_ui()

            def build_ui(self):
                self.clear_items()
                label = f"Rematch ({self.votes}/2)" if self.votes else "Rematch"
                self.add_item(ActionRow(StatefulButton(label=label, callback=self._rematch)))

            async def _rematch(self, interaction):
                calls.append(interaction)

        return Game

    @staticmethod
    def _button_id(view):
        return next(i.custom_id for i in view.walk_children() if hasattr(i, "custom_id"))

    async def _voted(self, bot, calls):
        interaction = _make_interaction()
        interaction.client = bot
        view = self._game(calls)(interaction=interaction)
        await view.send()
        store = bot._connection._view_store
        message_id = view.message.id
        store.add_view(view, message_id)
        before = self._button_id(view)
        view.votes = 1
        view.build_ui()
        await view.refresh()
        # discord.py registers the view again when the edit lands.
        store.add_view(view, message_id)
        assert (discord.ComponentType.button.value, before) not in store._views[message_id]
        return view, store, before

    async def test_a_click_from_before_the_label_changed_is_answered(self, caplog):
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        calls = []
        view, store, before = await self._voted(self._bot(), calls)
        click = _make_interaction(message=MagicMock(id=view.message.id))

        store.dispatch_view(discord.ComponentType.button.value, before, click)
        try:
            await until(lambda: click.response.defer.await_count, timeout=2)
        except asyncio.TimeoutError:
            pass

        assert click.response.defer.await_count == 1, "the click went unanswered"
        assert calls == []
        assert any(
            "Dropped a click" in r.getMessage() and "not on the message any more" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )

    async def test_a_failed_answer_to_a_stale_click_names_the_control(self, caplog):
        caplog.set_level(logging.WARNING, logger="cascadeui")
        view, store, before = await self._voted(self._bot(), [])
        click = _make_interaction(message=MagicMock(id=view.message.id))
        click.response.defer.side_effect = _http_error(500, 0)

        store.dispatch_view(discord.ComponentType.button.value, before, click)
        await until(lambda: click.response.defer.await_count, timeout=2)
        await until(lambda: any("Post-callback defer" in r.getMessage() for r in caplog.records))

        lines = [r.getMessage() for r in caplog.records if "Post-callback defer" in r.getMessage()]
        assert repr(before) in lines[0], lines

    async def test_a_click_on_a_button_removed_before_its_edit_landed_is_answered(self, caplog):
        """remove_item() detaches a button at once, while discord.py keeps it
        routable until the edit lands; a click in between found no view and
        was discarded with only discord.py's warning."""
        from discord.ui import ActionRow
        from helpers import RenderableLayoutView

        from cascadeui.components.base import StatefulButton

        class Panel(RenderableLayoutView):
            auto_defer_delay = 0.05

        caplog.set_level(logging.DEBUG, logger="cascadeui")
        calls = []
        bot = self._bot()
        interaction = _make_interaction()
        interaction.client = bot
        view = Panel(interaction=interaction)
        keep = StatefulButton(label="Keep", custom_id="keep", callback=calls.append)
        gone = ActionRow(StatefulButton(label="Go", custom_id="go", callback=calls.append))
        view.add_item(ActionRow(keep))
        view.add_item(gone)
        await view.send()
        store = bot._connection._view_store
        store.add_view(view, view.message.id)
        view.remove_item(gone)
        assert (
            store._views[view.message.id][(discord.ComponentType.button.value, "go")].view is None
        )
        click = _make_interaction(message=MagicMock(id=view.message.id))

        store.dispatch_view(discord.ComponentType.button.value, "go", click)
        try:
            await until(lambda: click.response.defer.await_count, timeout=2)
        except asyncio.TimeoutError:
            pass

        assert click.response.defer.await_count == 1, "the click went unanswered"
        assert calls == []

    async def test_a_bot_handler_that_answers_the_click_keeps_the_response_slot(self):
        """discord.py dispatches ``on_interaction`` after the view store has
        looked the click up, so an answer made at once took the slot from a
        bot's own handler for unknown clicks, whose reply then failed with
        40060."""
        calls = []
        bot = self._bot()
        view, store, before = await self._voted(bot, calls)
        click = _make_interaction(message=MagicMock(id=view.message.id))
        handled = []

        @bot.event
        async def on_interaction(interaction):
            if not interaction.response.is_done():
                await interaction.response.send_message("handled by the bot")
                handled.append(interaction)

        # Entering the client gives it a loop to schedule events on; it does
        # not log in. The two calls are the order discord.py's
        # parse_interaction_create uses.
        async with bot:
            store.dispatch_view(discord.ComponentType.button.value, before, click)
            bot.dispatch("interaction", click)
            await asyncio.sleep(view.auto_defer_delay * 4)

        assert handled == [click], "the bot's own handler found the click already answered"
        click.response.defer.assert_not_awaited()
        assert calls == []

    @staticmethod
    def _shown(message_id, custom_id):
        """The click's message as Discord holds it, with one button carrying ``custom_id``."""
        from discord.components import _component_factory

        row = {
            "type": 1,
            "components": [{"type": 2, "style": 1, "custom_id": custom_id, "label": "Rematch"}],
        }
        return MagicMock(id=message_id, components=[_component_factory(row)])

    async def test_a_stale_click_on_a_private_panel_becomes_its_token(self):
        """Acknowledged as an update, the click's token reaches the message the redraw edits."""
        from helpers import RenderableLayoutView

        class _View(RenderableLayoutView):
            auto_defer_delay = 0.05

        view = _View(interaction=_make_interaction())
        await view.send(ephemeral=True)
        click = _make_interaction(message=self._shown(view._message.id, "old"))
        try:
            view._answer_stale_click("old", click)
            await until(lambda: click.response.is_done(), timeout=2)
            await until(lambda: view._handle is click, timeout=2)
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_click_on_an_older_render_discord_still_shows_redraws_the_message(self):
        """An edit Discord applied after a newer one leaves the message on an
        older render, every control of which carries an id the view no longer
        has. Each click was only acknowledged, so the screen stayed wrong
        until something else rendered (a wizard stuck on a step)."""
        calls = []
        view, store, before = await self._voted(self._bot(), calls)
        click = _make_interaction(message=self._shown(view.message.id, before))
        edits = view.message.edit.await_count

        store.dispatch_view(discord.ComponentType.button.value, before, click)
        await until(lambda: view.message.edit.await_count > edits, timeout=2)

        assert click.response.defer.await_count == 1
        assert view.message.edit.call_args.kwargs["view"] is view
        assert calls == []

    async def test_a_click_from_a_render_discord_already_replaced_sends_no_edit(self):
        """Discord's copy shows the current render: the user's screen was a
        step behind and catches up by itself."""
        calls = []
        view, store, before = await self._voted(self._bot(), calls)
        click = _make_interaction(message=self._shown(view.message.id, self._button_id(view)))
        edits = view.message.edit.await_count

        store.dispatch_view(discord.ComponentType.button.value, before, click)
        await until(lambda: click.response.defer.await_count, timeout=2)
        await asyncio.sleep(view.auto_defer_delay * 2)

        assert view.message.edit.await_count == edits
        assert calls == []

    async def test_a_view_closed_before_the_answer_keeps_its_closing_render(self):
        calls = []
        view, store, before = await self._voted(self._bot(), calls)
        click = _make_interaction(message=self._shown(view.message.id, before))

        store.dispatch_view(discord.ComponentType.button.value, before, click)
        await view.exit()
        edits = view.message.edit.await_count
        await until(lambda: click.response.defer.await_count, timeout=2)
        await asyncio.sleep(view.auto_defer_delay * 2)

        assert view.message.edit.await_count == edits

    async def test_a_view_that_does_not_serialize_its_clicks_only_acknowledges(self):
        """Nothing orders an unserialized redraw with the next click's edit,
        so the click on an older render is acknowledged and the screen is
        left to the view's next render."""
        calls = []
        view, store, before = await self._voted(self._bot(), calls)
        view.set_class_attribute("serialize_interactions", False)
        click = _make_interaction(message=self._shown(view.message.id, before))
        edits = view.message.edit.await_count

        store.dispatch_view(discord.ComponentType.button.value, before, click)
        await until(lambda: click.response.defer.await_count, timeout=2)
        await asyncio.sleep(view.auto_defer_delay * 2)

        assert click.response.defer.await_count == 1
        assert view.message.edit.await_count == edits
        assert calls == []

    async def test_clicks_that_raced_one_render_send_one_redraw(self):
        """A click made just before a render landed carries the id that
        render replaced, so each click of a burst on a counting label sent its
        own edit of the same tree, holding the click lock while it ran."""
        view, store, before = await self._voted(self._bot(), [])
        edits = view.message.edit.await_count
        clicks = [_make_interaction(message=self._shown(view.message.id, before)) for _ in range(3)]

        for click in clicks:
            store.dispatch_view(discord.ComponentType.button.value, before, click)
        await until(lambda: all(c.response.defer.await_count for c in clicks), timeout=2)
        await asyncio.sleep(view.auto_defer_delay * 2)

        assert view.message.edit.await_count == edits + 1

    async def test_a_redraw_waits_out_the_refresh_cooldown(self):
        """The redraw answered as the click itself, which waives the cooldown,
        although the click was already acknowledged."""
        view, store, before = await self._voted(self._bot(), [])
        view.refresh_cooldown_ms = 60000
        view._cooldown_not_before = time.monotonic() + 60
        edits = view.message.edit.await_count
        click = _make_interaction(message=self._shown(view.message.id, before))

        store.dispatch_view(discord.ComponentType.button.value, before, click)
        await until(lambda: click.response.defer.await_count, timeout=2)
        await asyncio.sleep(view.auto_defer_delay * 2)

        assert view.message.edit.await_count == edits
        await view.exit()

    async def test_a_redraw_after_a_failed_acknowledgement_edits_through_the_channel(self):
        """A failed acknowledgement leaves the response slot open, so the
        redraw spent a request answering an interaction Discord had already
        given up on before falling back to the message edit."""
        view, store, before = await self._voted(self._bot(), [])
        edits = view.message.edit.await_count
        click = _make_interaction(message=self._shown(view.message.id, before))
        click.response.defer.side_effect = _http_error(404, 10062)
        click.response.edit_message.side_effect = _http_error(404, 10062)

        store.dispatch_view(discord.ComponentType.button.value, before, click)
        await until(lambda: view.message.edit.await_count > edits, timeout=2)

        click.response.edit_message.assert_not_awaited()

    async def test_a_redraw_waits_for_a_build_another_task_has_started(self):
        """The redraw sent the tree as it stood, so while a render in another
        task had cleared it and was still filling it, the message showed a
        panel with no controls."""
        from discord.ui import ActionRow, TextDisplay
        from helpers import RenderableLayoutView

        from cascadeui.components.base import StatefulButton

        class Slow(RenderableLayoutView):
            auto_defer_delay = 0.05

            def __init__(self, **kwargs):
                self.gate = asyncio.Event()
                self.building = False
                super().__init__(**kwargs)

            async def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("header"))
                self.building = True
                await self.gate.wait()
                self.add_item(ActionRow(StatefulButton(label="Go", custom_id="go")))

        view = Slow(interaction=_make_interaction())
        shipped = []

        async def edit(**kwargs):
            shipped.append([type(i).__name__ for i in kwargs["view"].walk_children()])
            return view._message

        view._message = MagicMock(id=999, edit=AsyncMock(side_effect=edit))
        render = asyncio.create_task(view._render_from_state())
        await until(lambda: view.building, timeout=2)

        view._answer_stale_click("old", _make_interaction(message=self._shown(999, "old")))
        await asyncio.sleep(view.auto_defer_delay * 4)
        assert shipped == []

        view.gate.set()
        await render
        assert shipped and "StatefulButton" in shipped[-1]

    async def test_a_redraw_left_to_a_load_reaches_the_message(self):
        """The redraw left the edit to the task holding the reload turn, and
        a ``load()`` renders nothing, so the message kept the older render."""
        from helpers import RenderableLayoutView

        class Loading(RenderableLayoutView):
            auto_defer_delay = 0.05

            def __init__(self, **kwargs):
                self.gate = None
                super().__init__(**kwargs)

            async def on_load(self):
                if self.gate is not None:
                    await self.gate.wait()

        view = Loading(interaction=_make_interaction())
        await view.send()
        edits = view._message.edit.await_count
        view.gate = asyncio.Event()
        load = asyncio.create_task(view.load())
        await until(lambda: view._reload_task is not None, timeout=2)

        view._answer_stale_click("old", _make_interaction(message=self._shown(999, "old")))
        await asyncio.sleep(view.auto_defer_delay * 4)
        assert view._message.edit.await_count == edits

        view.gate.set()
        await load
        await until(lambda: view._message.edit.await_count > edits, timeout=2)
        await view.exit()

    async def test_a_redraw_left_to_a_state_render_reaches_the_message(self):
        """A state render already past its edit does not edit again, so the
        redraw it was left to never reached the message."""
        from helpers import RenderableLayoutView

        class Auditing(RenderableLayoutView):
            auto_defer_delay = 0.05

            def __init__(self, **kwargs):
                self.gate = None
                self.past_edit = False
                super().__init__(**kwargs)

            async def on_state_changed(self, state):
                await self.refresh()
                if self.gate is not None:
                    self.past_edit = True
                    await self.gate.wait()

        view = Auditing(interaction=_make_interaction())
        await view.send()
        view.gate = asyncio.Event()
        render = asyncio.create_task(view._render_from_state())
        await until(lambda: view.past_edit, timeout=2)
        edits = view._message.edit.await_count

        view._answer_stale_click("old", _make_interaction(message=self._shown(999, "old")))
        await asyncio.sleep(view.auto_defer_delay * 4)
        assert view._message.edit.await_count == edits

        view.gate.set()
        await render
        await until(lambda: view._message.edit.await_count > edits, timeout=2)
        await view.exit()

    async def test_a_v1_view_without_nav_rebuild_redraws_its_embed(self):
        """A V1 view's embed lives outside the tree, so with no ``nav_rebuild``
        to name it the redraw sent the buttons alone and the embed stayed on
        the older render."""
        from cascadeui import StatefulView
        from cascadeui.components.base import StatefulButton

        class Counter(StatefulView):
            auto_defer_delay = 0.05

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.add_item(StatefulButton(label="+1", custom_id="inc"))

            async def on_state_changed(self, state):
                await self.refresh(embed=discord.Embed(title="count"))

        view = Counter(interaction=_make_interaction())
        view._message = MagicMock(id=999, edit=AsyncMock())

        view._answer_stale_click("old", _make_interaction(message=self._shown(999, "old")))
        await until(lambda: view._message.edit.await_count, timeout=2)

        assert "embed" in view._message.edit.call_args.kwargs

    async def test_a_v1_view_whose_state_render_sends_nothing_redraws_its_tree(self):
        """The redraw went through the view's own on_state_changed(), and one
        that renders only on some changes sent nothing, leaving the older
        render on the message."""
        from cascadeui import StatefulView
        from cascadeui.components.base import StatefulButton

        class Quiet(StatefulView):
            auto_defer_delay = 0.05

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.add_item(StatefulButton(label="+1", custom_id="inc"))

            async def on_state_changed(self, state):
                pass

        view = Quiet(interaction=_make_interaction())
        view._message = MagicMock(id=999, edit=AsyncMock())

        view._answer_stale_click("old", _make_interaction(message=self._shown(999, "old")))
        await until(lambda: view._message.edit.await_count, timeout=2)

        assert view._message.edit.call_args.kwargs["view"] is view

    @staticmethod
    def _record(view):
        """Point the view at message 999 and record each edit as (embed title, button labels)."""
        shipped = []

        async def edit(**kwargs):
            embed = kwargs.get("embed")
            buttons = [
                b.label for b in kwargs["view"].walk_children() if isinstance(b, discord.ui.Button)
            ]
            shipped.append((embed.title if embed else None, buttons))
            return view._message

        view._message = MagicMock(id=999, edit=AsyncMock(side_effect=edit))
        return shipped

    @staticmethod
    def _v1_panel(**attributes):
        """A V1 panel with one button, an ``on_load`` held while ``gate`` is set, and ``attributes``."""
        from cascadeui.components.base import StatefulButton

        class Panel(StatefulView):
            auto_defer_delay = 0.05

            def __init__(self, **kwargs):
                self.gate = None
                self.count = 3
                super().__init__(**kwargs)
                self.add_item(StatefulButton(label="Go", custom_id="go"))

            async def on_load(self):
                if self.gate is not None:
                    await self.gate.wait()

        return type("Panel", (Panel,), dict(attributes))(interaction=_make_interaction())

    @staticmethod
    async def _stale_click_handled(view):
        """Wait until the stale click is acknowledged and its redraw has gone out or is owed."""
        from cascadeui.views._interaction import _STALE_CLICK_TASK_OWNER

        await asyncio.wait_for(view.task_manager.wait_tasks(_STALE_CLICK_TASK_OWNER), 2)

    async def _stale_click_during_a_load(self, view):
        """Send a stale click while ``load()`` holds the view, then let the load finish."""
        view.gate = asyncio.Event()
        load = asyncio.create_task(view.load())
        await until(lambda: view._reload_task is not None, timeout=2)
        view._answer_stale_click("old", _make_interaction(message=self._shown(999, "old")))
        await self._stale_click_handled(view)
        assert view._redraw_owed is not None
        view.gate.set()
        await load

    async def test_a_redraw_left_to_a_load_reaches_a_view_whose_state_render_sends_nothing(self):
        """The redraw was owed as a state render, and an on_state_changed()
        that renders only on some changes sent nothing, so the message kept
        the older render."""
        from helpers import RenderableLayoutView

        class Quiet(RenderableLayoutView):
            auto_defer_delay = 0.05

            def __init__(self, **kwargs):
                self.gate = None
                super().__init__(**kwargs)

            async def on_load(self):
                if self.gate is not None:
                    await self.gate.wait()

            async def on_state_changed(self, state):
                pass

        view = Quiet(interaction=_make_interaction())
        shipped = self._record(view)

        await self._stale_click_during_a_load(view)
        await until(lambda: shipped, timeout=2)

    async def test_a_redraw_left_to_a_load_keeps_the_embed_nav_rebuild_names(self):
        """The state render the redraw was left to never runs nav_rebuild, so
        the buttons were redrawn under the older embed."""
        view = self._v1_panel(
            nav_rebuild=staticmethod(lambda v: {"embed": discord.Embed(title=f"count={v.count}")})
        )
        shipped = self._record(view)

        await self._stale_click_during_a_load(view)
        await until(lambda: shipped, timeout=2)

        assert shipped[-1] == ("count=3", ["Go"]), shipped

    async def test_a_redraw_held_by_the_cooldown_keeps_the_embed_nav_rebuild_names(self):
        """The window's deferred render ran from state, which carries none of
        what nav_rebuild names."""
        view = self._v1_panel(
            nav_rebuild=staticmethod(lambda v: {"embed": discord.Embed(title=f"count={v.count}")})
        )
        shipped = self._record(view)
        view.refresh_cooldown_ms = 60000

        with still_clock() as now:
            view._cooldown_not_before = now[0] + 0.2
            view._answer_stale_click("old", _make_interaction(message=self._shown(999, "old")))
            await asyncio.sleep(view.auto_defer_delay * 2)
            assert shipped == []

            now[0] += 1
            await until(lambda: any(title for title, _ in shipped), timeout=2)
        assert shipped[-1] == ("count=3", ["Go"]), shipped

    async def test_a_redraw_held_by_the_cooldown_reaches_a_view_whose_state_render_sends_nothing(
        self,
    ):
        """At the window's end the redraw ran as a state render, which an
        on_state_changed() rendering only on some changes left unsent."""
        from helpers import RenderableLayoutView

        class Quiet(RenderableLayoutView):
            auto_defer_delay = 0.05

            async def on_state_changed(self, state):
                pass

        view = Quiet(interaction=_make_interaction())
        shipped = self._record(view)
        view.refresh_cooldown_ms = 60000

        with still_clock() as now:
            view._cooldown_not_before = now[0] + 0.2
            view._answer_stale_click("old", _make_interaction(message=self._shown(999, "old")))
            await asyncio.sleep(view.auto_defer_delay * 2)
            assert shipped == []

            now[0] += 1
            await until(lambda: shipped, timeout=2)

    async def test_a_redraw_whose_nav_rebuild_outlasts_the_start_of_a_build_waits_for_it(self):
        """The redraw checked for another build only before nav_rebuild ran,
        so a load() begun while the hook awaited had its half-built tree sent:
        the panel showed no buttons. Held instead, it would ship what the hook
        read before the load changed it."""

        async def nav_rebuild(v):
            v.hook_entered.set()
            await v.hook_gate.wait()
            return {"embed": discord.Embed(title=f"count={v.count}")}

        view = self._v1_panel(nav_rebuild=staticmethod(nav_rebuild))
        shipped = self._record(view)
        view.hook_gate, view.hook_entered = asyncio.Event(), asyncio.Event()
        building, load_gate = asyncio.Event(), asyncio.Event()

        async def on_load():
            view.clear_items()
            building.set()
            await load_gate.wait()
            from cascadeui.components.base import StatefulButton

            view.count = 4
            view.add_item(StatefulButton(label="Go", custom_id="go"))

        view._answer_stale_click("old", _make_interaction(message=self._shown(999, "old")))
        await asyncio.wait_for(view.hook_entered.wait(), 2)
        view.on_load = on_load
        load = asyncio.create_task(view.load())
        await asyncio.wait_for(building.wait(), 2)
        view.hook_gate.set()
        await self._stale_click_handled(view)
        assert view._redraw_owed is not None
        load_gate.set()
        await load
        await until(lambda: shipped, timeout=2)

        assert all(buttons == ["Go"] for _, buttons in shipped), shipped
        assert shipped[-1] == ("count=4", ["Go"]), shipped

    async def test_a_redraw_keeps_an_embed_a_newer_render_set_while_nav_rebuild_ran(self):
        """The redraw shipped what the hook read before it awaited, over the
        newer embed a state render had sent meanwhile."""

        async def nav_rebuild(v):
            title = f"count={v.count}"
            v.hook_entered.set()
            await v.hook_gate.wait()
            return {"embed": discord.Embed(title=title)}

        async def on_state_changed(self, state):
            await self.refresh(embed=discord.Embed(title=f"count={self.count}"))

        view = self._v1_panel(
            nav_rebuild=staticmethod(nav_rebuild), on_state_changed=on_state_changed
        )
        shipped = self._record(view)
        view.hook_gate, view.hook_entered = asyncio.Event(), asyncio.Event()

        view._answer_stale_click("old", _make_interaction(message=self._shown(999, "old")))
        await asyncio.wait_for(view.hook_entered.wait(), 2)
        view.count = 4
        await view._render_from_state()
        view.hook_gate.set()
        await self._stale_click_handled(view)
        await self._window_ends(view)

        titles = [title for title, _ in shipped if title]
        assert titles and titles[-1] == "count=4", shipped

    async def test_a_redraw_owed_beside_a_deferred_state_render_ships_once(self):
        """A V1 view's redraw without nav_rebuild is its state render, so a
        redraw and a state change both left to a load ran that render twice,
        sending the same screen in two edits."""

        def build_ui(self):
            return {"embed": discord.Embed(title=f"count={self.count}")}

        view = self._v1_panel(build_ui=build_ui)
        shipped = self._record(view)
        view.gate = asyncio.Event()
        load = asyncio.create_task(view.load())
        await until(lambda: view._reload_task is not None, timeout=2)

        view._answer_stale_click("old", _make_interaction(message=self._shown(999, "old")))
        await self._stale_click_handled(view)
        assert view._redraw_owed is not None
        view.count = 4
        await view._render_from_state()
        view.gate.set()
        await load
        await until(lambda: shipped, timeout=2)
        await self._window_ends(view)

        assert shipped == [("count=4", ["Go"])], shipped

    async def test_a_v1_view_whose_state_render_sends_nothing_redraws_with_build_ui(self):
        """The redraw sent the buttons alone, under an older embed, although
        build_ui() names the embed the default render would send."""

        def build_ui(self):
            return {"embed": discord.Embed(title=f"count={self.count}")}

        async def on_state_changed(self, state):
            pass

        view = self._v1_panel(build_ui=build_ui, on_state_changed=on_state_changed)
        shipped = self._record(view)

        view._answer_stale_click("old", _make_interaction(message=self._shown(999, "old")))
        await until(lambda: shipped, timeout=2)

        assert shipped[-1] == ("count=3", ["Go"]), shipped

    @staticmethod
    async def _window_ends(view):
        """Wait until no render is left for a cooldown window's end."""
        await until(
            lambda: view._deferred_refresh_task is None or view._deferred_refresh_task.done(),
            timeout=3,
        )
        await view.task_manager.wait_tasks(view.id)

    async def test_an_owed_redraw_leaves_what_a_later_render_set(self):
        """A redraw owed behind a load took its number when it ran, so it
        counted as newer than an embed the view sent after the click and put
        nav_rebuild's older embed back over it."""
        view = self._v1_panel()
        view.nav_rebuild = lambda v: {"embed": discord.Embed(title="rebuilt")}
        shipped = self._record(view)
        view.gate = asyncio.Event()
        load = asyncio.create_task(view.load())
        await until(lambda: view._reload_task is not None, timeout=2)

        view._answer_stale_click("old", _make_interaction(message=self._shown(999, "old")))
        await self._stale_click_handled(view)
        assert view._redraw_owed is not None
        await view.refresh(embed=discord.Embed(title="special"))
        view.gate.set()
        await load
        await view.task_manager.wait_tasks(view.id)

        assert shipped == [("special", ["Go"])], shipped

    async def test_a_v1_redraw_the_cooldown_holds_is_the_windows_state_render(self):
        """At the window's end the redraw ran as a state render and the
        window's own state render ran after it, so the same embed went out
        twice and on_state_changed() ran an extra time."""
        renders = []

        def build_ui(self):
            return {"embed": discord.Embed(title=f"count={self.count}")}

        async def on_state_changed(self, state):
            renders.append(self.count)
            await self.refresh(**self.build_ui())

        view = self._v1_panel(
            build_ui=build_ui, on_state_changed=on_state_changed, refresh_cooldown_ms=200
        )
        shipped = self._record(view)

        with still_clock() as now:
            view._cooldown_not_before = now[0] + 0.2
            view._answer_stale_click("old", _make_interaction(message=self._shown(999, "old")))
            await self._stale_click_handled(view)
            # The window held the redraw.
            assert shipped == [] and view._deferred_refresh_task is not None

            now[0] += 1
            await until(lambda: shipped, timeout=2)
            # Closes a window the redraw's own edit opened, so a second render would ship.
            now[0] += 1
            await self._window_ends(view)

        assert shipped == [("count=3", ["Go"])], shipped
        assert renders == [3]

    async def test_a_redraw_the_cooldown_holds_beside_a_postponed_reload_keeps_its_embed(self):
        """A reload postponed into the same window took the window's end, and
        the redraw owed to it, which carries nav_rebuild's embed, was dropped."""
        view = self._v1_panel(refresh_cooldown_ms=150)
        view.nav_rebuild = lambda v: {"embed": discord.Embed(title="current")}
        shipped = self._record(view)

        with still_clock() as now:
            await view.refresh(embed=discord.Embed(title="current"))
            shipped.clear()
            # The message shows an older render, as a stale click's redraw finds it.
            forget_screen(view)

            await view._send_current_render()
            assert await view.reload() is RenderOutcome.POSTPONED
            assert shipped == []

            now[0] += 1
            await until(lambda: shipped, timeout=2)
            # Closes a window the redraw's own edit opened, so a second render would ship.
            now[0] += 1
            await self._window_ends(view)

        assert shipped == [("current", ["Go"])], shipped

    async def test_a_click_on_the_current_render_still_runs(self, caplog):
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        calls = []
        view, store, _ = await self._voted(self._bot(), calls)
        click = _make_interaction(message=MagicMock(id=view.message.id))

        store.dispatch_view(discord.ComponentType.button.value, self._button_id(view), click)
        await until(lambda: calls, timeout=2)

        assert calls == [click]
        assert not any("not on the message any more" in r.getMessage() for r in caplog.records)

    async def test_a_stale_click_on_a_plain_discord_view_is_left_to_discord(self):
        bot = self._bot()
        get_store()._wrap_view_store(bot)
        store = bot._connection._view_store
        plain = discord.ui.View()
        plain.add_item(discord.ui.Button(label="Go", custom_id="go"))
        store.add_view(plain, 555)
        click = _make_interaction(message=MagicMock(id=555))

        store.dispatch_view(discord.ComponentType.button.value, "gone", click)
        for _ in range(10):
            await asyncio.sleep(0)

        click.response.defer.assert_not_awaited()

    async def test_an_id_a_dynamic_item_matches_is_left_to_it(self):
        """A roles panel's buttons are dynamic items, and answering their
        click here would take the response slot their own reply needs."""
        import re

        calls = []
        view, store, before = await self._voted(self._bot(), calls)
        click = _make_interaction(message=MagicMock(id=view.message.id))
        store._dynamic_items[re.compile(r"role:(?P<id>\d+)")] = object

        found = get_store()._stale_click_view(store, 2, "role:42", click)

        assert found is None
        assert get_store()._stale_click_view(store, 2, before, click) is view

    async def test_a_store_a_bots_clear_replaced_is_wrapped_at_the_next_send(self):
        from discord.ui.view import ViewStore

        bot = self._bot()
        calls = []
        await self._voted(bot, calls)
        # What a bot's clear() does.
        replaced = ViewStore(bot._connection)
        bot._connection._view_store = replaced

        await self._voted(bot, calls)

        assert "dispatch_view" in vars(replaced)


class TestPostCallbackDefer:
    """Post-callback defer catches fast callbacks that never touch the interaction response."""

    async def test_fast_callback_deferred_after_completion(self):
        """Fast callbacks that don't respond are deferred after completion.

        This covers the dispatch → on_state_changed → refresh() pattern
        where the callback edits the message via the channel endpoint
        (not the interaction response) and finishes before the timer fires.
        """
        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 10  # Timer would never fire
        view.owner_only = False

        interaction = _make_interaction(is_done=False)

        async def dispatch_style_callback(inter):
            # Simulates: self.dispatch(...) → on_state_changed → refresh()
            # Uses message.edit(), never touches interaction.response
            pass

        item = _make_item(dispatch_style_callback, view)
        await view._scheduled_task(item, interaction)

        # Post-callback defer fires because the callback didn't respond
        interaction.response.defer.assert_called_once()

    async def test_post_defer_skipped_when_callback_responds(self):
        """Post-callback defer does not fire when the callback already responded."""
        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 10
        view.owner_only = False

        interaction = _make_interaction(is_done=False)

        async def responding_callback(inter):
            await inter.response.defer()

        item = _make_item(responding_callback, view)
        await view._scheduled_task(item, interaction)

        # Only the callback's own defer call, not a post-callback one
        interaction.response.defer.assert_called_once()

    async def test_post_defer_skipped_when_auto_defer_disabled(self):
        """With auto_defer=False, post-callback defer does not fire."""
        view = StatefulView(interaction=_make_interaction())
        view.auto_defer = False
        view.owner_only = False

        interaction = _make_interaction(is_done=False)

        async def silent_callback(inter):
            pass

        item = _make_item(silent_callback, view)
        await view._scheduled_task(item, interaction)

        interaction.response.defer.assert_not_called()

    async def test_post_defer_40060_race_logged_at_debug(self, caplog):
        """A 40060 (already acknowledged) on the post-callback defer is the
        benign cancellation race the acting-view fast path can produce.
        Logged at debug, never warning, so a successful fast-path edit does
        not spam warnings on every interaction.
        """
        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 10
        view.owner_only = False
        await view.send(content="Panel")

        interaction = _make_interaction(is_done=False)
        interaction.response.defer = AsyncMock(side_effect=_http_error(400, 40060))

        async def silent_callback(inter):
            pass

        item = _make_item(silent_callback, view)
        with caplog.at_level(logging.DEBUG, logger="cascadeui.views._interaction"):
            await view._scheduled_task(item, interaction)

        assert any(
            rec.levelno == logging.DEBUG and "40060" in rec.getMessage() for rec in caplog.records
        )
        assert not any(
            rec.levelno >= logging.WARNING and rec.name.startswith("cascadeui")
            for rec in caplog.records
        )

    async def test_post_defer_genuine_failure_logged_at_warning(self, caplog):
        """A non-40060 HTTP failure is a real ack failure (the user saw an
        interaction-failed toast), so it surfaces at warning with the
        status and code instead of vanishing at debug.
        """
        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 10
        view.owner_only = False

        interaction = _make_interaction(is_done=False)
        interaction.response.defer = AsyncMock(side_effect=_http_error(404, 10062))

        async def silent_callback(inter):
            pass

        item = _make_item(silent_callback, view)
        with caplog.at_level(logging.WARNING, logger="cascadeui.views._interaction"):
            await view._scheduled_task(item, interaction)

        assert any(
            rec.levelno == logging.WARNING and "status=404" in rec.getMessage()
            for rec in caplog.records
        )


# // ========================================( Timer Skipped )======================================== // #


class TestAutoDeferSkipped:
    """Auto-defer timer is skipped or cancelled when the callback responds first."""

    async def test_timer_skipped_when_callback_responds_fast(self):
        """If the callback responds before the timer, defer is not called by auto-defer."""
        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 0.1
        view.owner_only = False

        interaction = _make_interaction(is_done=False)

        async def fast_callback(inter):
            # Simulate responding immediately: flip is_done so timer skips
            await inter.response.defer()
            inter.response.is_done.return_value = True

        item = _make_item(fast_callback, view)
        await view._scheduled_task(item, interaction)

        # defer was called once by the callback itself, not by auto-defer
        interaction.response.defer.assert_called_once()

    async def test_timer_skipped_when_auto_defer_disabled(self):
        """With auto_defer=False, no auto-defer fires even on slow callbacks."""
        view = StatefulView(interaction=_make_interaction())
        view.auto_defer = False
        view.auto_defer_delay = 0.01
        view.owner_only = False

        interaction = _make_interaction(is_done=False)

        async def slow_callback(inter):
            await asyncio.sleep(0.05)

        item = _make_item(slow_callback, view)
        await view._scheduled_task(item, interaction)

        interaction.response.defer.assert_not_called()

    async def test_timer_cancelled_on_fast_completion(self):
        """The timer task is cancelled when the callback finishes quickly."""
        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 10  # Would never fire naturally
        view.owner_only = False

        interaction = _make_interaction(is_done=False)

        async def fast_callback(inter):
            await inter.response.defer()
            inter.response.is_done.return_value = True

        item = _make_item(fast_callback, view)
        await view._scheduled_task(item, interaction)

        # Reaching this point confirms the timer was cancelled
        interaction.response.defer.assert_called_once()


# // ========================================( Error Handling )======================================== // #


class TestAutoDeferErrorHandling:
    """Auto-defer handles expired interactions and callback errors gracefully."""

    async def test_handles_expired_interaction_gracefully(self):
        """If the interaction expired, the auto-defer timer catches the error."""
        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 0.01
        view.owner_only = False

        interaction = _make_interaction(is_done=False)

        import discord

        interaction.response.defer = AsyncMock(side_effect=discord.NotFound(MagicMock(), ""))

        # Timer should not crash
        await view._auto_defer_timer(interaction)

    async def test_ack_miss_logs_warning_with_elapsed(self, caplog):
        """When the timer's own defer hits 10062 (the interaction expired before
        the ack landed), it surfaces at WARNING with elapsed-since-creation, so
        an operator sees the ack missed and by how much, not only the downstream
        post-callback echo.
        """
        import datetime

        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 0.01
        view.owner_only = False

        interaction = _make_interaction(is_done=False)
        interaction.created_at = discord.utils.utcnow() - datetime.timedelta(seconds=4)
        interaction.response.defer = AsyncMock(side_effect=discord.NotFound(MagicMock(), ""))

        with caplog.at_level(logging.WARNING, logger="cascadeui.views._interaction"):
            await view._auto_defer_timer(interaction)

        assert any(
            rec.levelno == logging.WARNING and "since interaction creation" in rec.getMessage()
            for rec in caplog.records
        )

    async def test_safe_defer_bounds_a_stalled_ack(self):
        """``safe_defer`` cancels a stalled defer at ``auto_defer_delay`` and
        swallows the timeout, so a hung Discord ack endpoint cannot pin the
        interaction lock on the socket lifetime.
        """
        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 0.05
        view.owner_only = False

        interaction = _make_interaction(is_done=False)

        async def stall(*args, **kwargs):
            await asyncio.sleep(60)

        interaction.response.defer = AsyncMock(side_effect=stall)

        before = time.monotonic()
        await view.safe_defer(interaction)  # must return, not hang
        elapsed = time.monotonic() - before

        assert elapsed < 2.0  # bounded by auto_defer_delay, not the 60s stall

    async def test_safe_defer_swallows_dead_interaction(self):
        """A dead interaction (10062) on the ack must not propagate. The token
        is already gone, so there is nothing to acknowledge -- the navigation
        deferred-edit path routes its ack through here, and a raised NotFound
        would surface a recoverable ack miss as an unhandled callback error.
        """
        import discord

        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 1.0
        view.owner_only = False

        interaction = _make_interaction(is_done=False)
        interaction.response.defer = AsyncMock(side_effect=discord.NotFound(MagicMock(), ""))

        await view.safe_defer(interaction)  # must not raise

    async def test_safe_defer_swallows_other_http_ack_failure(self):
        """Any non-NotFound HTTP ack failure (e.g. 40060 already-acked) is also
        absorbed: a defer that cannot land is useless, and the auto-defer timer
        outside the lock is the backstop.
        """
        import discord

        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 1.0
        view.owner_only = False

        interaction = _make_interaction(is_done=False)
        interaction.response.defer = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(status=400), {"code": 40060})
        )

        await view.safe_defer(interaction)  # must not raise

    async def test_callback_error_still_triggers_on_error(self):
        """When the callback raises, on_error is called even with auto-defer active."""
        view = StatefulView(interaction=_make_interaction())
        view.auto_defer_delay = 1.0
        view.owner_only = False
        view.on_error = AsyncMock()

        interaction = _make_interaction(is_done=False)

        async def failing_callback(inter):
            raise ValueError("test error")

        item = _make_item(failing_callback, view)
        await view._scheduled_task(item, interaction)

        view.on_error.assert_called_once()
        args = view.on_error.call_args[0]
        assert args[0] is interaction
        assert isinstance(args[1], ValueError)

    @staticmethod
    def _refusing(interaction):
        """Refuse a second answer with InteractionResponded, as discord.py does."""
        for name in ("defer", "send_message", "send_modal", "edit_message"):
            answer = getattr(interaction.response, name)

            async def refuse(*args, _answer=answer, **kwargs):
                if interaction.response.is_done():
                    raise discord.InteractionResponded(interaction)
                return await _answer(*args, **kwargs)

            setattr(interaction.response, name, AsyncMock(side_effect=refuse))
        return interaction

    @staticmethod
    async def _failing(interaction):
        raise ValueError("boom")

    async def test_an_override_answers_through_the_response_as_in_discord_py(self):
        """The click was acknowledged before on_error ran, so an override
        written the way discord.py teaches raised InteractionResponded: the
        person saw no error message, and the exception escaped the click."""
        sent = []

        class Panel(StatefulView):
            owner_only = False

            async def on_error(self, interaction, error, item):
                await interaction.response.send_message(f"Error: {error}", ephemeral=True)
                sent.append(str(error))

        view = Panel(interaction=_make_interaction())
        interaction = self._refusing(_make_interaction())

        await view._scheduled_task(_make_item(self._failing, view), interaction)

        assert sent == ["boom"]
        interaction.response.send_message.assert_awaited_once()
        interaction.response.defer.assert_not_awaited()

    async def test_a_click_on_error_leaves_unanswered_is_acknowledged_after_it(self):
        view = StatefulView(interaction=_make_interaction())
        view.owner_only = False
        interaction = _make_interaction()
        seen = []

        async def on_error(interaction, error, item):
            seen.append(interaction.response.is_done())

        view.on_error = on_error

        await view._scheduled_task(_make_item(self._failing, view), interaction)

        assert seen == [False]
        interaction.response.defer.assert_awaited_once()

    async def test_a_check_that_raises_reaches_on_error_before_the_acknowledgement(self):
        """An interaction_check override that raises went to on_error after the
        trailing acknowledgement, as a callback's error did."""
        seen = []

        class Panel(StatefulView):
            owner_only = False

            async def interaction_check(self, interaction):
                raise RuntimeError("the member fetch failed")

            async def on_error(self, interaction, error, item):
                seen.append((type(error), interaction.response.is_done()))

        view = Panel(interaction=_make_interaction())
        interaction = _make_interaction()
        ran = []

        async def callback(inter):
            ran.append(inter)

        await view._scheduled_task(_make_item(callback, view), interaction)

        assert seen == [(RuntimeError, False)]
        assert ran == []
        interaction.response.defer.assert_awaited_once()

    async def test_an_on_error_that_raises_is_not_handed_its_own_error(self):
        view = StatefulView(interaction=_make_interaction())
        view.owner_only = False
        view.on_error = AsyncMock(side_effect=RuntimeError("the report failed"))
        interaction = _make_interaction()

        with pytest.raises(RuntimeError, match="the report failed"):
            await view._scheduled_task(_make_item(self._failing, view), interaction)

        view.on_error.assert_awaited_once()
        assert isinstance(view.on_error.call_args.args[1], ValueError)
        interaction.response.defer.assert_awaited_once()

    async def test_a_slow_on_error_is_still_backed_by_the_click_timer(self):
        view = StatefulView(interaction=_make_interaction())
        view.owner_only = False
        view.auto_defer_delay = 0.05
        interaction = _make_interaction()
        answered_by, deferred_in, seen = interaction.response.defer.side_effect, [], []

        def recording(*args, **kwargs):
            deferred_in.append(asyncio.current_task())
            return answered_by(*args, **kwargs)

        interaction.response.defer.side_effect = recording

        async def on_error(interaction, error, item):
            # The trailing acknowledgement runs in the click's own task and the
            # timer in a task of its own, so only the timer may answer first.
            seen.append(asyncio.current_task() in deferred_in)
            await self._until_acknowledged(interaction)
            seen.append(interaction.response.is_done())

        view.on_error = on_error

        await view._scheduled_task(_make_item(self._failing, view), interaction)

        assert seen == [False, True]
        interaction.response.defer.assert_awaited_once()
        assert asyncio.current_task() not in deferred_in

    @staticmethod
    async def _until_acknowledged(interaction):
        for _ in range(500):
            if interaction.response.is_done():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("the click's timer never acknowledged the click")

    async def test_an_answer_the_timer_beat_gets_the_default_reply(self, caplog):
        """An override that answered through interaction.response after the
        click's timer had acknowledged the click raised InteractionResponded
        out of the click: the person saw nothing, and the log named no cause."""
        view = StatefulView(interaction=_make_interaction())
        view.owner_only = False
        view.auto_defer_delay = 0.05
        await view.send(content="Panel")
        interaction = self._refusing(_make_interaction())

        async def on_error(interaction, error, item):
            await self._until_acknowledged(interaction)
            await interaction.response.send_message("Sorry!", ephemeral=True)

        view.on_error = on_error
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            await view._scheduled_task(_make_item(self._failing, view), interaction)

        interaction.followup.send.assert_awaited_once()
        assert interaction.followup.send.await_args.kwargs["embed"].title == "Something went wrong"
        warnings = [
            r
            for r in caplog.records
            if r.name.startswith("cascadeui") and r.levelno == logging.WARNING
        ]
        assert len(warnings) == 1
        assert "respond()" in warnings[0].getMessage()
        assert warnings[0].exc_info[0] is ValueError

    async def test_error_message_none_sends_nothing(self):
        """As None does for every other message attribute; it sent a red card with a
        title and no text."""
        from helpers import RenderableLayoutView, make_interaction

        class _Quiet(RenderableLayoutView):
            error_message = None

        view = _Quiet(interaction=make_interaction())
        interaction = make_interaction()

        await view.on_error(interaction, RuntimeError("boom"), MagicMock())

        interaction.response.send_message.assert_not_awaited()

    async def test_an_answer_refused_with_40060_gets_the_default_reply(self, caplog):
        """Discord refuses with 40060 when the click's acknowledgement was
        still on the wire as the override's answer arrived."""
        view = StatefulView(interaction=_make_interaction())
        view.owner_only = False
        interaction = _make_interaction()
        interaction.response.send_message = AsyncMock(side_effect=_http_error(400, 40060))

        async def on_error(interaction, error, item):
            await interaction.response.send_message("Sorry!", ephemeral=True)

        view.on_error = on_error
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            await view._scheduled_task(_make_item(self._failing, view), interaction)

        interaction.followup.send.assert_awaited_once()
        assert any(
            "code=40060" in r.getMessage() and "respond()" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui") and r.levelno == logging.WARNING
        )

    async def test_an_override_answering_twice_itself_still_raises(self):
        """The default reply stands in only for an answer the acknowledgement
        beat: an override that answers twice by itself raises, as in
        discord.py, and nothing is sent for it."""
        view = StatefulView(interaction=_make_interaction())
        view.owner_only = False
        interaction = self._refusing(_make_interaction())

        async def on_error(interaction, error, item):
            await interaction.response.send_message("one", ephemeral=True)
            await interaction.response.send_message("two", ephemeral=True)

        view.on_error = on_error
        with pytest.raises(discord.InteractionResponded):
            await view._scheduled_task(_make_item(self._failing, view), interaction)

        interaction.followup.send.assert_not_awaited()

    async def test_a_followup_the_override_sent_first_is_not_followed_by_the_default(self):
        """The rescue did not know the override had replied as a followup, so a
        raw send after it sent the error card as well."""
        view = StatefulView(interaction=_make_interaction())
        view.owner_only = False
        interaction = self._refusing(_make_interaction(is_done=True))

        async def on_error(interaction, error, item):
            await view.respond(interaction, "Something broke.", ephemeral=True)
            await interaction.response.send_message("raw", ephemeral=True)

        view.on_error = on_error
        with pytest.raises(discord.InteractionResponded, match="already been responded"):
            await view._scheduled_task(_make_item(self._failing, view), interaction)

        assert [c.args[0] for c in interaction.followup.send.call_args_list] == ["Something broke."]


# // ========================================( Default Config )======================================== // #


class TestAutoDeferDefaults:
    """Default auto-defer configuration values and subclass overrides."""

    async def test_default_auto_defer_enabled(self):
        """Auto-defer is enabled by default."""
        view = StatefulView(interaction=_make_interaction())
        assert view.auto_defer is True

    async def test_default_delay(self):
        """Default delay is 2.5 seconds."""
        view = StatefulView(interaction=_make_interaction())
        assert view.auto_defer_delay == 2.5

    async def test_subclass_can_disable(self):
        """Subclass can set auto_defer = False."""

        class NoAutoDefer(StatefulView):
            auto_defer = False

        view = NoAutoDefer(interaction=_make_interaction())
        assert view.auto_defer is False


# // ========================================( Respond Helper )======================================== // #


class TestRespond:
    """respond() routes to interaction.response or followup based on is_done state."""

    async def test_the_modal_and_dynamic_button_replies_return_the_message_too(self):
        """Both say they mirror the view's respond(), which returns the message
        it posted; theirs returned nothing, so a reply could not be edited."""
        from cascadeui import Modal, TextInput
        from cascadeui.components.base import DynamicPersistentButton

        modal = Modal(title="Report", inputs=[TextInput(label="Reason")])
        for respond in (modal.respond, DynamicPersistentButton.respond):
            interaction = _make_interaction(is_done=True)
            args = (interaction,) if hasattr(respond, "__self__") else (None, interaction)

            posted = await respond(*args, "noted", ephemeral=True)

            assert posted is interaction.followup.send.return_value

    async def test_uses_response_when_not_done(self):
        """respond() routes to interaction.response.send_message when available."""
        view = StatefulView(interaction=_make_interaction())
        interaction = _make_interaction(is_done=False)

        await view.respond(interaction, "hello", ephemeral=True)

        interaction.response.send_message.assert_called_once_with("hello", ephemeral=True)
        interaction.followup.send.assert_not_called()

    async def test_uses_followup_when_done(self):
        """respond() falls back to interaction.followup.send when already deferred."""
        view = StatefulView(interaction=_make_interaction())
        interaction = _make_interaction(is_done=True)

        await view.respond(interaction, "hello", ephemeral=True)

        interaction.followup.send.assert_called_once_with("hello", ephemeral=True, wait=True)
        interaction.response.send_message.assert_not_called()

    async def test_forwards_kwargs(self):
        """respond() passes extra kwargs (embed, view, etc.) through."""
        view = StatefulView(interaction=_make_interaction())
        interaction = _make_interaction(is_done=False)
        mock_embed = MagicMock()

        await view.respond(interaction, embed=mock_embed, ephemeral=True)

        interaction.response.send_message.assert_called_once_with(
            None, ephemeral=True, embed=mock_embed
        )

    async def test_forwards_kwargs_to_followup(self):
        """respond() passes extra kwargs through to followup path too."""
        view = StatefulView(interaction=_make_interaction())
        interaction = _make_interaction(is_done=True)
        mock_embed = MagicMock()

        await view.respond(interaction, embed=mock_embed, ephemeral=True)

        interaction.followup.send.assert_called_once_with(
            None, ephemeral=True, wait=True, embed=mock_embed
        )

    async def test_non_ephemeral(self):
        """respond() works for public (non-ephemeral) responses."""
        view = StatefulView(interaction=_make_interaction())
        interaction = _make_interaction(is_done=False)

        await view.respond(interaction, "public message")

        interaction.response.send_message.assert_called_once_with("public message", ephemeral=False)

    async def test_content_only(self):
        """respond() works with just content, no kwargs."""
        view = StatefulView(interaction=_make_interaction())
        interaction = _make_interaction(is_done=True)

        await view.respond(interaction, "fallback")

        interaction.followup.send.assert_called_once_with("fallback", ephemeral=False, wait=True)


def _real_modal() -> discord.ui.Modal:
    """A discord.py modal with one input, as open_modal() is given one in a bot."""
    modal = discord.ui.Modal(title="Test")
    modal.add_item(discord.ui.TextInput(label="Name"))
    return modal


class TestOpenModal:
    """open_modal() sends modal or ephemeral fallback based on response slot availability."""

    async def test_sends_modal_when_slot_available(self):
        """open_modal() sends the modal when the response slot is free."""
        view = StatefulView(interaction=_make_interaction())
        interaction = _make_interaction(is_done=False)
        modal = _real_modal()

        result = await view.open_modal(interaction, modal)

        assert result is True
        interaction.response.send_modal.assert_called_once_with(modal)
        interaction.followup.send.assert_not_called()

    async def test_sends_fallback_when_slot_consumed(self):
        """open_modal() sends an ephemeral fallback when already deferred."""
        view = StatefulView(interaction=_make_interaction())
        interaction = _make_interaction(is_done=True)
        modal = _real_modal()

        result = await view.open_modal(interaction, modal)

        assert result is False
        interaction.response.send_modal.assert_not_called()
        interaction.followup.send.assert_called_once_with(
            "Could not open the form. Please try again.", ephemeral=True
        )

    async def test_custom_fallback_message(self):
        """open_modal() uses custom fallback text when provided."""
        view = StatefulView(interaction=_make_interaction())
        interaction = _make_interaction(is_done=True)
        modal = _real_modal()

        await view.open_modal(interaction, modal, fallback_message="Try later.")

        interaction.followup.send.assert_called_once_with("Try later.", ephemeral=True)


def _command_interaction(*, loading=True):
    """A slash command whose defer shows a loading message, and a list of what was done to it.

    Discord shows a command's first followup in place of its loading message
    with the defer's visibility, so the order of the delete and the followup
    is what decides whether a private reply stays private.
    """
    interaction = _make_interaction()
    interaction.type = discord.InteractionType.application_command
    done = []

    def _deferred(*args, **kwargs):
        interaction.response.is_done.return_value = True
        interaction.response.type = discord.InteractionResponseType.deferred_channel_message

    interaction.response.defer = AsyncMock(side_effect=_deferred)
    shown = MagicMock(flags=discord.MessageFlags(loading=loading))
    interaction.original_response = AsyncMock(return_value=shown)
    interaction.delete_original_response = AsyncMock(side_effect=lambda: done.append("delete"))
    interaction.followup.send = AsyncMock(
        side_effect=lambda *a, **k: done.append(("followup", k.get("ephemeral")))
    )
    return interaction, done


class TestASendThatPostsNothingLeavesNoLoadingMessage:
    """A view that closed itself in a slow ``on_load()`` posted nothing, and the
    loading message the library's own defer put up stayed for fifteen minutes."""

    @staticmethod
    def _view(interaction, close=True):
        from discord.ui import TextDisplay

        from cascadeui import StatefulLayoutView

        class _Slow(StatefulLayoutView):
            auto_defer_delay = 0.02

            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("game"))

            async def on_load(self):
                await until(lambda: self.interaction.response.is_done())
                if close:
                    await self.exit()

        return _Slow(interaction=interaction)

    @pytest.mark.parametrize("ephemeral", [False, True])
    async def test_it_is_taken_down(self, ephemeral):
        interaction, done = _command_interaction()
        shown = discord.MessageFlags(loading=True, ephemeral=ephemeral)
        interaction.original_response.return_value.flags = shown

        assert await self._view(interaction).send(ephemeral=ephemeral) is None
        assert done == ["delete"]

    async def test_a_reply_posted_in_its_place_stays(self):
        interaction, done = _command_interaction(loading=False)

        assert await self._view(interaction).send() is None
        assert done == []

    async def test_a_send_that_posts_deletes_nothing(self):
        interaction, done = _command_interaction()
        interaction.followup.send = AsyncMock(return_value=MagicMock(id=7100))

        assert await self._view(interaction, close=False).send() is not None
        assert "delete" not in done


class TestAPrivateReplyAfterTheLibrarysPublicDefer:
    """A public send from a slash command that outlasts ``auto_defer_delay`` is
    deferred publicly by the library, and Discord gives the first followup the
    defer's visibility: a private refusal was shown to the whole channel. The
    library deletes its own loading message first, so the reply keeps its own
    flag: Discord posts it private once the loading message is gone.
    """

    async def test_a_refusal_after_a_slow_public_send_stays_private(self):
        class _View(StatefulView):
            instance_limit = 1
            instance_scope = "user_guild"
            instance_policy = "reject"
            auto_defer_delay = 0.05

            async def on_load(self):
                await until(lambda: self.interaction.response.defer.await_count)

        await _View(interaction=_make_interaction()).send()
        interaction, done = _command_interaction()

        assert await _View(interaction=interaction).send() is None

        interaction.response.defer.assert_awaited_once_with()
        assert done == ["delete", ("followup", True)]

    async def test_a_private_panel_after_a_refused_public_send_stays_private(self):
        """The send pipeline's own private post takes the loading message down too."""
        from helpers import RenderableLayoutView

        class _Panel(RenderableLayoutView):
            instance_limit = 1
            instance_scope = "user_guild"
            instance_policy = "reject"
            auto_defer_delay = 0.05

            async def on_load(self):
                await until(lambda: self.interaction.response.defer.await_count)

            async def on_instance_limit(self, error):
                pass

        await _Panel(interaction=_make_interaction()).send()
        interaction, done = _command_interaction()

        def _posted(*args, **kwargs):
            done.append(("followup", kwargs.get("ephemeral")))
            message = MagicMock(spec=discord.WebhookMessage)
            message.id, message.channel = 4321, None
            # The defer's visibility while its loading message stands, the post's own after.
            private = "delete" in done and kwargs.get("ephemeral")
            message.flags = discord.MessageFlags(ephemeral=bool(private))
            return message

        interaction.followup.send = AsyncMock(side_effect=_posted)
        assert await _Panel(interaction=interaction).send() is None
        notice = RenderableLayoutView(interaction=interaction)

        await notice.send(ephemeral=True)

        assert done == ["delete", ("followup", True)]
        assert notice._ephemeral is True

    async def test_a_public_reply_keeps_the_loading_message(self):
        from cascadeui.utils.responses import ack_backstop

        interaction, done = _command_interaction()
        await ack_backstop(interaction, 0, owner="t")

        await respond_safe(interaction, "Posted.", ephemeral=False)

        assert done == [("followup", False)]
        interaction.original_response.assert_not_awaited()

    async def test_the_commands_own_defer_is_left_alone(self):
        """A defer the command made is its own choice of visibility."""
        interaction, done = _command_interaction()
        await interaction.response.defer()

        await respond_safe(interaction, "Not yours.", ephemeral=True)

        assert done == [("followup", True)]
        interaction.original_response.assert_not_awaited()

    async def test_a_loading_message_already_replaced_is_kept(self):
        """Something posted in the loading message's place is someone's reply."""
        from cascadeui.utils.responses import ack_backstop

        interaction, done = _command_interaction(loading=False)
        await ack_backstop(interaction, 0, owner="t")

        await respond_safe(interaction, "Not yours.", ephemeral=True)

        assert done == [("followup", True)]

    async def test_a_double_without_an_id_gets_its_private_reply(self):
        """Every interaction Discord sends carries an id; a hand-built test double may not."""
        interaction, done = _command_interaction()
        del interaction.id
        await interaction.response.defer()

        await respond_safe(interaction, "Not yours.", ephemeral=True)

        assert done == [("followup", True)]

    async def test_a_double_without_an_id_is_deferred_by_the_backstop(self):
        from cascadeui.utils.responses import ack_backstop

        interaction, done = _command_interaction()
        del interaction.id

        assert await ack_backstop(interaction, 0, owner="t") is True

        interaction.response.defer.assert_awaited_once()

    async def test_a_double_without_an_id_has_no_reply_on_its_way(self):
        from cascadeui.utils.responses import _reply_on_its_way, _replying

        interaction, _ = _command_interaction()
        del interaction.id

        assert _reply_on_its_way(interaction) is False
        with pytest.raises(aiohttp.ClientOSError):
            with _replying(interaction):
                raise aiohttp.ClientOSError()

    async def test_a_click_shows_no_loading_message(self):
        from cascadeui.utils.responses import ack_backstop

        interaction, done = _command_interaction()
        interaction.type = discord.InteractionType.component
        await ack_backstop(interaction, 0, owner="t")

        await respond_safe(interaction, "Not yours.", ephemeral=True)

        assert done == [("followup", True)]
        interaction.original_response.assert_not_awaited()

    async def test_a_failed_read_leaves_the_reply_as_it_was(self):
        from cascadeui.utils.responses import ack_backstop

        interaction, done = _command_interaction()
        interaction.original_response.side_effect = aiohttp.ClientOSError()
        await ack_backstop(interaction, 0, owner="t")

        await respond_safe(interaction, "Not yours.", ephemeral=True)

        assert done == [("followup", True)]

    async def test_the_modal_fallback_notice_stays_private_too(self):
        from cascadeui.utils.responses import ack_backstop

        interaction, done = _command_interaction()
        await ack_backstop(interaction, 0, owner="t")

        assert await open_modal_safe(interaction, _real_modal()) is False

        assert done == ["delete", ("followup", True)]


class TestRespondDeleteAfter:
    """``delete_after`` works on both respond paths.

    ``Webhook.send`` does not take it, and which path runs depends on
    whether the ack backstop fired first, outside the caller's control.
    """

    async def test_send_message_path_forwards_natively(self):
        from cascadeui.utils.responses import respond_safe

        interaction = _make_interaction(is_done=False)
        await respond_safe(interaction, "hi", delete_after=5)

        assert interaction.response.send_message.await_args.kwargs["delete_after"] == 5

    async def test_followup_path_deletes_on_a_timer(self):
        from cascadeui.utils.responses import respond_safe

        interaction = _make_interaction(is_done=True)
        message = MagicMock()
        message.delete = AsyncMock()
        interaction.followup.send = AsyncMock(return_value=message)

        await respond_safe(interaction, "hi", delete_after=0.02)

        # delete_after is consumed here, not handed to a method without it.
        assert "delete_after" not in interaction.followup.send.await_args.kwargs
        assert interaction.followup.send.await_args.kwargs["wait"] is True
        await asyncio.sleep(0.08)
        assert message.delete.await_count == 1

    async def test_followup_path_without_delete_after_returns_the_reply(self):
        """The caller keeps the reply to edit or delete it: after a pick's
        render answered the interaction, original_response() reads the view's
        own message, not the reply."""
        from cascadeui.utils.responses import respond_safe

        interaction = _make_interaction(is_done=True)
        posted = MagicMock()
        interaction.followup.send = AsyncMock(return_value=posted)

        assert await respond_safe(interaction, "hi", ephemeral=True) is posted
        assert interaction.followup.send.await_args.kwargs["wait"] is True

    async def test_response_path_returns_the_message_the_response_carries(self):
        from cascadeui.utils.responses import respond_safe

        interaction = _make_interaction(is_done=False)
        posted = MagicMock(spec=discord.InteractionMessage)
        interaction.response.send_message = AsyncMock(return_value=MagicMock(resource=posted))

        assert await respond_safe(interaction, "hi", ephemeral=True) is posted

    async def test_a_file_the_lost_reply_read_is_sent_whole_as_a_followup(self):
        """The attempt that lost the ack race had read the file, and the
        followup uploaded it from where that read stopped: zero bytes."""
        import io

        payload = b"\x89PNG-weekly-report"
        interaction = _make_interaction(is_done=False)

        async def lost_race(*args, file=None, **kwargs):
            file.fp.read()
            raise discord.HTTPException(MagicMock(status=400), {"code": 40060, "message": "x"})

        interaction.response.send_message = AsyncMock(side_effect=lost_race)
        uploaded = []

        async def followup(*args, file=None, **kwargs):
            uploaded.append(file.fp.read())

        interaction.followup.send = AsyncMock(side_effect=followup)

        await respond_safe(
            interaction, "report", file=discord.File(io.BytesIO(payload), filename="report.png")
        )

        assert uploaded == [payload]


class TestSafeDeferSwallowsInteractionResponded:
    """``InteractionResponded`` is a sibling of ``HTTPException``.

    The auto-defer timer can ack inside this call's own await window, and
    on 3.10/3.11 ``wait_for`` widens that window enough to lose the race.
    The slot ends up acked either way, which is all ``safe_defer`` wanted,
    so its docstring promise that a failed ack is never propagated has to
    hold for this type too.
    """

    async def test_interaction_responded_is_absorbed(self):
        view = StatefulView(interaction=_make_interaction())
        interaction = _make_interaction(is_done=False)
        interaction.response.defer = AsyncMock(
            side_effect=discord.InteractionResponded(MagicMock())
        )

        await view.safe_defer(interaction)

    def test_interaction_responded_is_not_an_http_exception(self):
        """The reason the explicit clause is needed rather than inherited."""
        assert not issubclass(discord.InteractionResponded, discord.HTTPException)


class TestSafeDeferOldNameRemoved:
    """safe_defer() is the public name. The private _safe_defer() the guides
    once taught warned through 3.14.x and is gone; the library acks through
    safe_defer() (ack_first, navigation), so an override left under the old
    name would never run."""

    def test_the_old_name_is_gone(self):
        assert not hasattr(StatefulView, "_safe_defer")

    def test_a_view_overriding_the_old_name_is_refused(self):
        with pytest.raises(
            TypeError, match=r"(?s)_Legacy defines _safe_defer\(\).*rename it safe_defer"
        ):

            class _Legacy(StatefulView):
                async def _safe_defer(self, interaction):
                    pass

    async def test_a_view_defining_both_names_acks_through_the_new_one(self):
        acked = []

        class _Both(StatefulView):
            ack_first = True

            async def safe_defer(self, interaction):
                acked.append("new")
                await super().safe_defer(interaction)

            async def _safe_defer(self, interaction):
                acked.append("own helper")

        view = _Both(interaction=_make_interaction())
        view.owner_only = False
        interaction = _make_interaction(is_done=False)

        await view._scheduled_task(_make_item(AsyncMock(), view), interaction)

        assert acked == ["new"]
        interaction.response.defer.assert_awaited_once()


# A request Discord never answered: the connection failed, or aiohttp's total
# timeout ran out (discord.py sets none, so aiohttp's 300 s default applies),
# which raises a plain TimeoutError that is not an aiohttp.ClientError.
_UNANSWERED = pytest.mark.parametrize(
    "error",
    [
        aiohttp.ClientOSError(104, "reset"),
        ConnectionResetError(104, "reset"),
        asyncio.TimeoutError(),
    ],
    ids=["reset", "bare-reset", "total-timeout"],
)


class TestRespondersDegradeOnTransportFailure:
    """A reply Discord never answered must not become an error card.

    These run inside component callbacks, where an escaping exception
    reaches ``on_error``. A dropped notice is the cheaper failure.
    """

    @_UNANSWERED
    async def test_respond_safe_swallows_and_does_not_retry_on_followup(self, caplog, error):
        interaction = _make_interaction()
        interaction.response.send_message.side_effect = error

        with caplog.at_level(logging.WARNING):
            await respond_safe(interaction, "hello")

        # Not retried: whether the first send landed is unknowable here, and a
        # duplicate reply is worse than a missing transient notice.
        interaction.followup.send.assert_not_called()
        assert "got no answer from Discord" in caplog.text

    @_UNANSWERED
    async def test_respond_safe_swallows_a_failing_followup(self, caplog, error):
        interaction = _make_interaction()
        interaction.response.is_done.return_value = True
        interaction.followup.send.side_effect = error

        with caplog.at_level(logging.WARNING):
            await respond_safe(interaction, "hello")

        assert "got no answer from Discord" in caplog.text

    @_UNANSWERED
    async def test_open_modal_safe_reports_non_delivery(self, caplog, error):
        interaction = _make_interaction()
        interaction.response.send_modal.side_effect = error
        modal = Modal(title="T", inputs=[TextInput(label="x")])

        with caplog.at_level(logging.WARNING):
            opened = await open_modal_safe(interaction, modal)

        assert opened is False
        # The fallback notice would travel the same connection.
        interaction.followup.send.assert_not_called()
        assert "got no answer from Discord" in caplog.text

    @_UNANSWERED
    async def test_open_modal_safe_swallows_a_failing_fallback_notice(self, caplog, error):
        interaction = _make_interaction(is_done=True)
        interaction.followup.send.side_effect = error
        modal = Modal(title="T", inputs=[TextInput(label="x")])

        with caplog.at_level(logging.WARNING):
            opened = await open_modal_safe(interaction, modal)

        assert opened is False
        assert "got no answer from Discord" in caplog.text


class TestAClickQueuedBehindAFastOneIsAnsweredOnce:
    """A click that waits for an earlier click is acknowledged only when the wait
    nears the deadline. Acknowledging it the moment it starts waiting would cost
    a click queued behind a fast one its one-request answer, and a modal it
    opens, since Discord takes a modal only as the first answer."""

    async def test_the_queued_click_is_answered_by_the_edit(self):
        from discord.ui import ActionRow

        from cascadeui import StatefulButton, StatefulLayoutView, card
        from cascadeui.testing import click, stub_interaction

        class Panel(StatefulLayoutView):
            owner_only = False

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.count = 0
                self.build_ui()

            def build_ui(self):
                self.clear_items()
                self.add_item(card(f"count {self.count}"))
                self.add_item(ActionRow(StatefulButton(label="Add", callback=self.add)))

            async def add(self, interaction):
                if self.count == 0:
                    await asyncio.sleep(0.1)
                self.count += 1
                await self.redraw()

        view = Panel(interaction=stub_interaction(type=discord.InteractionType.application_command))
        await view.send()
        first = asyncio.create_task(click(view, "Add", user_id=11))
        await until(view._interaction_lock.locked, timeout=2)

        queued = await click(view, "Add", user_id=22)
        await first

        assert view.count == 2
        assert (len(queued.edits), queued.deferred) == (1, False)


class TestAClickThatWaitedKeepsItsBackstop:
    """With auto_defer off, the user's own button answers its own click, and the
    backstop stood down when its callback started. A click that first waited for
    an earlier click or a push had spent part of Discord's three seconds in line,
    so a slow callback after a short wait left the click unanswered. A click that
    waited keeps its backstop; one that did not still owns its answer."""

    @staticmethod
    def _view(callback):
        from helpers import RenderableLayoutView

        from cascadeui import StatefulButton

        view = RenderableLayoutView(interaction=_make_interaction())
        view.owner_only = False
        view.auto_defer = False
        view.auto_defer_delay = 0.5
        hold = asyncio.Event()

        async def holding(interaction):
            await hold.wait()

        holder = StatefulButton(label="Hold", callback=holding)
        own = StatefulButton(label="Mine", callback=callback)
        view.add_item(discord.ui.ActionRow(holder, own))
        return view, holder, own, hold

    @staticmethod
    async def _slow(interaction):
        await asyncio.sleep(1.0)

    async def test_a_click_that_waited_for_the_lock(self):
        view, holder, own, hold = self._view(self._slow)
        await view.send()
        first = asyncio.create_task(view._scheduled_task(holder, _make_interaction()))
        await until(view._interaction_lock.locked, timeout=2)
        queued = _make_interaction(is_done=False)
        waiting = asyncio.create_task(view._scheduled_task(own, queued))
        for _ in range(5):
            await asyncio.sleep(0)
        hold.set()
        await asyncio.gather(first, waiting)

        assert queued.response.is_done()

    async def test_a_click_that_waited_for_a_push(self):
        from helpers import RenderableLayoutView

        loading = asyncio.Event()

        class Refused(RenderableLayoutView):
            async def on_load(self):
                await loading.wait()
                raise RuntimeError("not today")

        view, holder, own, hold = self._view(self._slow)
        await view.send()
        pushing = asyncio.create_task(view.push(Refused, interaction=_make_interaction()))
        await until(lambda: view._navigation_in_flight() is not None, timeout=2)
        queued = _make_interaction(is_done=False)
        waiting = asyncio.create_task(view._scheduled_task(own, queued))
        for _ in range(5):
            await asyncio.sleep(0)
        loading.set()
        results = await asyncio.gather(pushing, waiting, return_exceptions=True)

        assert isinstance(results[0], RuntimeError)
        assert queued.response.is_done()

    async def test_a_click_that_did_not_wait_still_owns_its_answer(self):
        view, holder, own, hold = self._view(self._slow)
        await view.send()
        clicked = _make_interaction(is_done=False)

        await view._scheduled_task(own, clicked)

        assert not clicked.response.is_done()
