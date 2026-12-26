"""Tests for component wrappers: with_loading_state, with_cooldown, with_confirmation."""

import asyncio
import logging
import time
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ui import ActionRow
from helpers import make_interaction, until

from cascadeui.components.base import StatefulButton
from cascadeui.components.wrappers import with_confirmation, with_cooldown, with_loading_state
from cascadeui.views.base import _StatefulMixin
from cascadeui.views.layout import StatefulLayoutView

# // ========================================( Helpers )======================================== // #


def _make_button(callback=None, label="Test", emoji=None, stateful_view=False):
    """Create a minimal mock component for wrapper tests.

    ``_cascadeui_wrapped`` is seeded to a real ``set`` because a bare
    ``MagicMock`` answers every ``getattr`` with a new mock, which would let
    the wrappers' re-wrap guard read a truthy marker container that never
    stores anything: the guard would silently no-op and these tests would
    prove nothing about it.

    Args:
        stateful_view: When True, ``component.view`` is an ``AsyncMock`` spec'd
            to ``_StatefulMixin`` so ``isinstance(view, _StatefulMixin)`` checks
            inside the wrappers hit the stateful branch.
    """
    btn = MagicMock()
    btn.callback = callback or AsyncMock()
    btn.label = label
    btn.emoji = emoji
    btn.disabled = False
    btn._cascadeui_wrapped = set()
    if stateful_view:
        btn.view = AsyncMock(spec=_StatefulMixin)
        btn.view._message = MagicMock(id=555)
        btn.view.is_finished = MagicMock(return_value=False)
    else:
        # A plain (non-CascadeUI) host view. Mock it, but give the cooldown
        # store a real dict: a MagicMock would hand back a mock from
        # setdefault and the deadline comparison would raise on it.
        btn.view = MagicMock()
        btn.view.is_finished.return_value = False
        btn.view._cascadeui_cooldowns = {}
    return btn


# // ========================================( with_loading_state )======================================== // #


class TestWithLoadingState:
    """with_loading_state disables the component during callback and restores after."""

    async def test_sets_loading_appearance(self):
        """Component should be disabled with loading label while callback runs."""
        captured_states = []

        async def capture_callback(interaction):
            captured_states.append({"disabled": component.disabled, "label": component.label})

        component = _make_button(callback=capture_callback, label="Click Me")
        with_loading_state(component, loading_label="Working...")
        interaction = make_interaction()

        await component.callback(interaction)

        assert captured_states[0]["disabled"] is True
        assert captured_states[0]["label"] == "Working..."

    async def test_restores_original_state(self):
        """Component should restore original label and enabled state after callback."""
        component = _make_button(label="Original")
        with_loading_state(component, loading_label="Loading...")
        interaction = make_interaction()

        await component.callback(interaction)

        assert component.disabled is False
        assert component.label == "Original"

    async def test_restores_on_error(self):
        """Component state should be restored even if the callback raises."""

        async def failing_callback(interaction):
            raise ValueError("boom")

        component = _make_button(callback=failing_callback, label="Original")
        with_loading_state(component, loading_label="Loading...")
        interaction = make_interaction()

        with pytest.raises(ValueError, match="boom"):
            await component.callback(interaction)

        assert component.disabled is False
        assert component.label == "Original"

    async def test_uses_interaction_response_when_available(self):
        """Plain-view path: should use interaction.response.edit_message when not yet responded."""
        component = _make_button()
        with_loading_state(component)
        interaction = make_interaction(is_done=False)

        await component.callback(interaction)

        interaction.response.edit_message.assert_called_once()

    async def test_falls_back_when_already_deferred(self):
        """Plain-view path: should fall back to message.edit when interaction is already responded."""
        component = _make_button()
        with_loading_state(component)
        interaction = make_interaction(is_done=True)
        interaction.message = MagicMock()
        interaction.message.edit = AsyncMock()

        await component.callback(interaction)

        interaction.response.edit_message.assert_not_called()
        interaction.message.edit.assert_called()

    async def test_stateful_view_routes_through_refresh(self):
        """_StatefulMixin view path: pre-edit and restore both call view.refresh()."""
        component = _make_button(stateful_view=True)
        with_loading_state(component)
        interaction = make_interaction()

        await component.callback(interaction)

        # Pre-edit + restore = 2 refresh() calls through the stateful branch.
        assert component.view.refresh.await_count == 2
        # Plain-path edit_message must NOT fire when routing through refresh.
        interaction.response.edit_message.assert_not_called()

    async def test_skips_restore_when_view_finished(self):
        """Should not edit message in finally block if the view is finished."""
        component = _make_button()
        component.view.is_finished.return_value = True
        with_loading_state(component)
        interaction = make_interaction()
        interaction.message = MagicMock()
        interaction.message.edit = AsyncMock()

        await component.callback(interaction)

        interaction.message.edit.assert_not_called()

    async def test_loading_emoji(self):
        """Loading emoji should replace the original during callback."""
        captured = []

        async def capture(interaction):
            captured.append(component.emoji)

        component = _make_button(callback=capture, emoji="\u2705")
        with_loading_state(component, loading_emoji="\u23f3")
        interaction = make_interaction()

        await component.callback(interaction)

        assert captured[0] == "\u23f3"
        assert component.emoji == "\u2705"


# // ========================================( with_cooldown )======================================== // #


class TestCooldownKeyRead:
    """``cascadeui.testing.cooldown_key()`` reads the name a wrapped control's deadline is kept under."""

    def test_the_key_given_names_it_and_a_shared_key_is_shared(self):
        from cascadeui.testing import cooldown_key

        first = StatefulButton(label="Season", custom_id="drift_season", callback=AsyncMock())
        second = StatefulButton(label="League", custom_id="drift_league", callback=AsyncMock())
        with_cooldown(first, key="drift")
        with_cooldown(second, key="drift")

        assert cooldown_key(first) == cooldown_key(second) == "drift"

    def test_without_a_key_the_custom_id_names_it(self):
        from cascadeui.testing import cooldown_key

        button = StatefulButton(label="Go", custom_id="go", callback=AsyncMock())
        with_cooldown(button)

        assert cooldown_key(button) == "go"

    def test_a_control_not_wrapped_has_none(self):
        from cascadeui.testing import cooldown_key

        assert cooldown_key(StatefulButton(label="Go", callback=AsyncMock())) is None

    def test_anything_but_a_component_is_refused(self):
        from cascadeui.testing import cooldown_key

        with pytest.raises(TypeError, match="takes a component"):
            cooldown_key(object())


class TestWithCooldown:
    """with_cooldown blocks rapid re-invocations within the cooldown window."""

    async def test_allows_first_call(self):
        """First call should always pass through to the original callback."""
        original = AsyncMock()
        component = _make_button(callback=original)
        with_cooldown(component, seconds=5)
        interaction = make_interaction()

        await component.callback(interaction)

        original.assert_called_once()

    async def test_rejects_during_cooldown(self):
        """Second call within cooldown period should send rejection message."""
        original = AsyncMock()
        component = _make_button(callback=original)
        with_cooldown(component, seconds=5)
        interaction = make_interaction()

        await component.callback(interaction)

        interaction2 = make_interaction()
        await component.callback(interaction2)

        assert original.call_count == 1
        assert interaction2.response.send_message.called or interaction2.followup.send.called

    async def test_allows_after_cooldown_expires(self):
        """Calls should succeed after the monotonic clock advances past the deadline."""
        original = AsyncMock()
        component = _make_button(callback=original)
        with_cooldown(component, seconds=1)

        interaction = make_interaction()
        await component.callback(interaction)

        base = time.monotonic()
        with patch("cascadeui.components.wrappers.time.monotonic", return_value=base + 2.0):
            interaction2 = make_interaction()
            await component.callback(interaction2)

        assert original.call_count == 2

    async def test_user_scope_isolates_users(self):
        """Per-user cooldown should not affect other users."""
        original = AsyncMock()
        component = _make_button(callback=original)
        with_cooldown(component, seconds=5, scope="user")

        await component.callback(make_interaction(user_id=1))
        await component.callback(make_interaction(user_id=2))

        assert original.call_count == 2

    async def test_guild_scope(self):
        """Per-guild cooldown should block all users in the same guild."""
        original = AsyncMock()
        component = _make_button(callback=original)
        with_cooldown(component, seconds=5, scope="guild")

        await component.callback(make_interaction(user_id=1, guild_id=300))
        await component.callback(make_interaction(user_id=2, guild_id=300))

        assert original.call_count == 1

    async def test_user_guild_scope(self):
        """Per-user-per-guild scope: same user in different guilds gets independent cooldowns."""
        original = AsyncMock()
        component = _make_button(callback=original)
        with_cooldown(component, seconds=5, scope="user_guild")

        # Same user, different guilds -- both should pass.
        await component.callback(make_interaction(user_id=1, guild_id=300))
        await component.callback(make_interaction(user_id=1, guild_id=400))
        assert original.call_count == 2

        # Same user, same guild again -- blocked.
        await component.callback(make_interaction(user_id=1, guild_id=300))
        assert original.call_count == 2

    async def test_global_scope(self):
        """Global cooldown should block everyone."""
        original = AsyncMock()
        component = _make_button(callback=original)
        with_cooldown(component, seconds=5, scope="global")

        await component.callback(make_interaction(user_id=1, guild_id=300))
        await component.callback(make_interaction(user_id=2, guild_id=400))

        assert original.call_count == 1

    async def test_invalid_scope_raises_at_decoration_time(self):
        """Typo'd scope value should raise ValueError before any click arrives."""
        component = _make_button()
        with pytest.raises(ValueError, match="not a valid cooldown scope"):
            with_cooldown(component, seconds=5, scope="guld")

    async def test_custom_message(self):
        """Custom cooldown message with {remaining} placeholder."""
        original = AsyncMock()
        component = _make_button(callback=original)
        with_cooldown(component, seconds=5, message="Wait {remaining}s!")
        interaction = make_interaction()

        await component.callback(interaction)

        interaction2 = make_interaction()
        await component.callback(interaction2)

        if interaction2.response.send_message.called:
            msg = interaction2.response.send_message.call_args[0][0]
        else:
            msg = interaction2.followup.send.call_args[0][0]
        assert msg.startswith("Wait ")
        assert msg.endswith("s!")

    @pytest.mark.parametrize(
        ("left", "shown"), [(2.41, "2.5"), (0.04, "0.1"), (3.0, "3.0")], ids=["2.41", "0.04", "3.0"]
    )
    async def test_the_wait_shown_is_never_shorter_than_the_wait(self, left, shown):
        """The time left was formatted to one decimal place, so 2.41 seconds read
        "2.4" and 0.04 read "Try again in 0.0 seconds"; a click at the time shown
        was refused again."""
        component = _make_button(callback=AsyncMock())
        with_cooldown(component, seconds=5, message="Wait {remaining}s!")
        base = 1000.0
        with patch("cascadeui.components.wrappers.time.monotonic", return_value=base):
            await component.callback(make_interaction())
        refused = make_interaction()
        with patch("cascadeui.components.wrappers.time.monotonic", return_value=base + 5 - left):
            await component.callback(refused)

        assert refused.response.send_message.call_args[0][0] == f"Wait {shown}s!"

    @pytest.mark.parametrize(
        ("left", "shown"),
        [(0.1, "0.1"), (0.2, "0.2"), (0.4, "0.4"), (2.4, "2.4"), (0.1 + 0.2, "0.4"), (2.41, "2.5")],
        ids=["0.1", "0.2", "0.4", "2.4", "0.1+0.2", "2.41"],
    )
    def test_a_wait_reads_as_the_number_it_prints_as(self, left, shown):
        """Rounded up on the binary value, 0.1 second read "0.2": the float 0.1
        sits a hair over a tenth. A clock difference almost never lands on one,
        so the value goes to the formatter directly."""
        from cascadeui.components.wrappers import _wait_text

        assert _wait_text(left) == shown

    async def test_falls_back_to_followup_when_deferred(self):
        """Plain-view path: should use followup.send when interaction is already responded."""
        original = AsyncMock()
        component = _make_button(callback=original)
        with_cooldown(component, seconds=5)

        await component.callback(make_interaction())

        interaction2 = make_interaction(is_done=True)
        await component.callback(interaction2)

        interaction2.response.send_message.assert_not_called()
        interaction2.followup.send.assert_called_once()

    async def test_stateful_view_rejects_via_respond(self):
        """_StatefulMixin view path: rejection routes through view.respond()."""
        original = AsyncMock()
        component = _make_button(callback=original, stateful_view=True)
        with_cooldown(component, seconds=5)

        await component.callback(make_interaction())
        interaction2 = make_interaction()
        await component.callback(interaction2)

        component.view.respond.assert_awaited_once()
        # Raw interaction.response/followup must NOT be touched on stateful path.
        interaction2.response.send_message.assert_not_called()


# // ========================================( with_confirmation )======================================== // #


class TestWithConfirmation:
    """with_confirmation sends a confirm/cancel prompt before running the callback."""

    @pytest.mark.parametrize(
        "value, error", [("60", TypeError), (float("nan"), ValueError), (-1, ValueError)]
    )
    def test_a_prompt_timeout_no_timer_can_read_is_refused(self, value, error):
        """discord.py times the prompt on it, which it never checks. The message
        names the keyword the caller passed; it named a with_confirmation.timeout
        attribute that does not exist."""
        with pytest.raises(error, match=r"^with_confirmation: timeout must be a"):
            with_confirmation(_make_button(callback=AsyncMock()), timeout=value)

    async def test_sends_ephemeral_prompt(self):
        """Plain-view path: should send an ephemeral embed with confirm/cancel buttons."""
        original = AsyncMock()
        component = _make_button(callback=original)
        with_confirmation(component, title="Delete?", message="This is permanent.")
        interaction = make_interaction()

        await component.callback(interaction)

        interaction.response.send_message.assert_called_once()
        call_kwargs = interaction.response.send_message.call_args[1]
        assert call_kwargs["ephemeral"] is True
        assert call_kwargs["embed"].title == "Delete?"

    async def test_does_not_call_original_before_confirm(self):
        """Original callback should not fire until confirm button is clicked."""
        original = AsyncMock()
        component = _make_button(callback=original)
        with_confirmation(component)
        interaction = make_interaction()

        await component.callback(interaction)

        original.assert_not_called()

    async def test_custom_labels(self):
        """Custom confirm and cancel labels should appear on the buttons."""
        component = _make_button()
        with_confirmation(
            component,
            confirm_label="Destroy",
            cancel_label="Keep",
            confirm_style=discord.ButtonStyle.danger,
            cancel_style=discord.ButtonStyle.secondary,
        )
        interaction = make_interaction()

        await component.callback(interaction)

        call_kwargs = interaction.response.send_message.call_args[1]
        view = call_kwargs["view"]
        labels = [child.label for child in view.children]
        assert "Destroy" in labels
        assert "Keep" in labels

    async def test_uses_interaction_response(self):
        """Confirmation wrapper should consume the interaction response slot."""
        component = _make_button()
        with_confirmation(component)
        interaction = make_interaction(is_done=False)

        await component.callback(interaction)

        interaction.response.send_message.assert_called_once()

    async def test_a_prompt_sent_as_a_followup_is_the_one_its_timeout_edits(self):
        """Once the click is acknowledged the prompt goes out as a followup,
        which returned no message, so the prompt's timeout disabled its
        buttons in memory only and a late click on the prompt failed."""
        component = _make_button()
        with_confirmation(component)
        interaction = make_interaction(is_done=True)

        await component.callback(interaction)

        sent = interaction.followup.send.await_args.kwargs
        assert sent["wait"] is True
        assert sent["view"].message is interaction.followup.send.return_value

    async def test_stateful_view_prompt_uses_respond(self):
        """_StatefulMixin view path: prompt routes through view.respond() not raw send."""
        component = _make_button(stateful_view=True)
        with_confirmation(component)
        interaction = make_interaction()

        await component.callback(interaction)

        component.view.respond.assert_awaited_once()
        interaction.response.send_message.assert_not_called()

    @staticmethod
    async def _prompt(original=None, on_cancel=None):
        component = _make_button(callback=original or AsyncMock())
        with_confirmation(component, on_cancel=on_cancel)
        interaction = make_interaction()
        await component.callback(interaction)
        inner_view = interaction.response.send_message.call_args[1]["view"]
        buttons = {c.label: c for c in inner_view.children}
        return inner_view, buttons

    async def test_a_double_clicked_confirm_runs_the_action_once(self):
        """The prompt view has no click lock and stops only after the action,
        so the second click of a double-click ran the action again."""
        calls = []

        async def original(interaction):
            calls.append(interaction)
            await asyncio.sleep(0)

        inner_view, buttons = await self._prompt(original)
        second = make_interaction()

        await asyncio.gather(
            inner_view._scheduled_task(buttons["Yes"], make_interaction()),
            inner_view._scheduled_task(buttons["Yes"], second),
        )

        assert len(calls) == 1
        second.response.defer.assert_awaited_once()

    async def test_a_failed_ack_on_a_repeated_answer_names_the_wrapped_control(self, caplog):
        """The line said only ``with_confirmation``, so a bot with several
        confirmations could not tell which prompt the click was on."""

        class _ServerError(discord.HTTPException):
            def __init__(self):
                Exception.__init__(self, "500")
                self.status, self.code, self.retry_after = 500, 0, 0

        async def original(interaction):
            await asyncio.sleep(0)

        inner_view, buttons = await self._prompt(original)
        second = make_interaction()
        second.response.defer.side_effect = _ServerError()

        with caplog.at_level(logging.WARNING, logger="cascadeui.components.wrappers"):
            await asyncio.gather(
                inner_view._scheduled_task(buttons["Yes"], make_interaction()),
                inner_view._scheduled_task(buttons["Yes"], second),
            )

        lines = [r.getMessage() for r in caplog.records if "Post-callback defer" in r.getMessage()]
        assert lines, "the failed acknowledgement logged nothing"
        assert all("with_confirmation ('Test')" in line for line in lines), lines

    async def test_a_cancel_after_a_confirm_is_dropped(self):
        """A prompt takes one answer: a Cancel sent before the Confirm landed
        ran on_cancel after the action and rewrote the prompt to cancelled."""
        calls, cancels = [], []

        async def original(interaction):
            calls.append(interaction)
            await asyncio.sleep(0)

        async def on_cancel(interaction):
            cancels.append(interaction)

        inner_view, buttons = await self._prompt(original, on_cancel)

        await asyncio.gather(
            inner_view._scheduled_task(buttons["Yes"], make_interaction()),
            inner_view._scheduled_task(buttons["No"], make_interaction()),
        )

        assert len(calls) == 1
        assert cancels == []

    async def test_confirm_stops_inner_view(self):
        """Confirm branch must call stop() so the timeout task doesn't leak."""
        original = AsyncMock()
        component = _make_button(callback=original)
        with_confirmation(component)
        interaction = make_interaction()

        await component.callback(interaction)
        inner_view = interaction.response.send_message.call_args[1]["view"]
        with patch.object(inner_view, "stop") as mock_stop:
            confirm_btn = next(c for c in inner_view.children if c.label == "Yes")
            confirm_interaction = make_interaction()
            await confirm_btn.callback(confirm_interaction)
            mock_stop.assert_called_once()

    async def test_cancel_stops_inner_view(self):
        """Cancel branch must call stop() so the timeout task doesn't leak."""
        component = _make_button()
        with_confirmation(component)
        interaction = make_interaction()

        await component.callback(interaction)
        inner_view = interaction.response.send_message.call_args[1]["view"]
        with patch.object(inner_view, "stop") as mock_stop:
            cancel_btn = next(c for c in inner_view.children if c.label == "No")
            cancel_interaction = make_interaction()
            await cancel_btn.callback(cancel_interaction)
            mock_stop.assert_called_once()

    def test_an_on_cancel_that_cannot_take_the_interaction_is_refused(self):
        """It was accepted and raised inside the prompt on the first No, after
        the prompt already read "Cancelled.", while confirm_section and
        ConfirmationButtons refuse the same callback when built."""
        with pytest.raises(
            TypeError, match=r"on_cancel <lambda>\(\) cannot be called with \(interaction\)"
        ):
            with_confirmation(_make_button(), on_cancel=lambda: None)

    async def test_cancel_stops_even_on_callback_error(self):
        """stop() fires in finally so a failing on_cancel still cleans up the View."""

        async def boom(_):
            raise RuntimeError("cancel handler failed")

        component = _make_button()
        component.view = None
        with_confirmation(component, on_cancel=boom)
        interaction = make_interaction()

        await component.callback(interaction)
        inner_view = interaction.response.send_message.call_args[1]["view"]
        with patch.object(inner_view, "stop") as mock_stop:
            cancel_btn = next(c for c in inner_view.children if c.label == "No")
            with pytest.raises(RuntimeError, match="cancel handler failed"):
                await cancel_btn.callback(make_interaction())
            mock_stop.assert_called_once()

    async def test_confirm_runs_action_even_when_prompt_edit_fails(self):
        """A failed prompt edit (deleted message, dead ack, transient 5xx) must
        not skip the confirmed action -- the contract is 'on confirm, run the
        callback'. The cosmetic edit failure is contained; the action still runs."""
        original = AsyncMock()
        component = _make_button(callback=original)
        with_confirmation(component)
        interaction = make_interaction()

        await component.callback(interaction)
        inner_view = interaction.response.send_message.call_args[1]["view"]
        confirm_btn = next(c for c in inner_view.children if c.label == "Yes")

        confirm_interaction = make_interaction()
        confirm_interaction.response.edit_message = AsyncMock(
            side_effect=discord.NotFound(MagicMock(), "")
        )

        await confirm_btn.callback(confirm_interaction)  # must not raise
        original.assert_awaited_once()

    async def test_cancel_runs_hook_even_when_prompt_edit_fails(self):
        """Symmetric to the confirm path: a failed prompt edit must not skip the
        on_cancel hook."""
        on_cancel = AsyncMock()
        component = _make_button()
        with_confirmation(component, on_cancel=on_cancel)
        interaction = make_interaction()

        await component.callback(interaction)
        inner_view = interaction.response.send_message.call_args[1]["view"]
        cancel_btn = next(c for c in inner_view.children if c.label == "No")

        cancel_interaction = make_interaction()
        cancel_interaction.response.edit_message = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(status=500), "boom")
        )

        await cancel_btn.callback(cancel_interaction)  # must not raise
        on_cancel.assert_awaited_once()


# // ========================================( Idempotence )======================================== // #


class TestWrapperIdempotence:
    """Re-wrapping a component must not stack another layer.

    Every wrapper installs itself by reassigning ``component.callback``
    around the previous one, so a build method that wraps a component
    outliving the rebuild adds a layer per render. The nesting is unbounded
    and grows with session length.

    These use real ``StatefulButton`` instances rather than the module's
    ``_make_button`` mock: ``getattr`` on a ``MagicMock`` auto-creates the
    marker attribute, so the guard silently no-ops and a mock-backed test
    proves nothing.
    """

    def _depth(self, button, wrapper_name):
        """Count nested wrapper frames on the button's callback chain."""
        depth, cb = 0, button.callback
        while getattr(cb, "__closure__", None):
            nxt = None
            for cell in cb.__closure__:
                inner = cell.cell_contents
                if callable(inner) and getattr(inner, "__name__", "") == wrapper_name:
                    nxt = inner
            if nxt is None:
                break
            depth += 1
            cb = nxt
        return depth + 1

    async def test_with_cooldown_re_wrap_does_not_nest(self):
        button = StatefulButton(label="Fire", callback=AsyncMock())
        for _ in range(5):
            with_cooldown(button, seconds=5)
        assert self._depth(button, "cooldown_callback") == 1

    async def test_with_loading_state_re_wrap_does_not_nest(self):
        button = StatefulButton(label="Fire", callback=AsyncMock())
        for _ in range(5):
            with_loading_state(button)
        assert self._depth(button, "loading_callback") == 1

    async def test_with_confirmation_re_wrap_demands_one_confirmation(self):
        """Three renders used to demand three clicks of "Yes" for one action."""
        ran = []

        async def action(interaction):
            ran.append(1)

        button = StatefulButton(label="Delete", callback=action)
        button._view = None
        for _ in range(3):
            with_confirmation(button, title="Sure?")

        interaction = make_interaction()
        interaction.response.is_done.return_value = False
        interaction.original_response = AsyncMock(return_value=MagicMock())
        await button.callback(interaction)

        assert interaction.response.send_message.await_count == 1
        prompt_view = interaction.response.send_message.call_args[1]["view"]
        confirm = next(c for c in prompt_view.children if c.label == "Yes")

        confirm_interaction = make_interaction()
        confirm_interaction.response.edit_message = AsyncMock()
        await confirm.callback(confirm_interaction)

        assert ran == [1]  # one confirmation, one action

    async def test_distinct_wrappers_still_compose(self):
        """The guard is per-wrapper, not per-component: stacking a cooldown
        and a confirmation on one button stays legal.
        """
        button = StatefulButton(label="Fire", callback=AsyncMock())
        with_cooldown(button, seconds=5)
        with_confirmation(button)
        assert button._cascadeui_wrapped == {"with_cooldown", "with_confirmation"}

    async def test_fresh_instances_wrap_independently(self):
        """A rebuild that constructs a NEW component must still wrap it:
        the marker lives on the instance, not the class.
        """
        first = StatefulButton(label="Fire", callback=AsyncMock())
        second = StatefulButton(label="Fire", callback=AsyncMock())
        with_cooldown(first, seconds=5)
        with_cooldown(second, seconds=5)
        assert "with_cooldown" in first._cascadeui_wrapped
        assert "with_cooldown" in second._cascadeui_wrapped


class TestCooldownMessageTemplate:
    """``message=`` is a ``str.format`` template, checked where it is given.

    The refusal branch is the only place it renders, and that branch runs
    on a second click inside the cooldown window -- so an unrenderable
    template survives construction, survives the first click, and then
    raises from inside the wrapper naming neither this parameter nor the
    placeholder it accepts.
    """

    @staticmethod
    def _button():
        async def cb(interaction):
            pass

        return StatefulButton(label="B", custom_id="b", callback=cb)

    def test_a_typo_in_the_placeholder_is_refused(self):
        with pytest.raises(ValueError, match="cannot be rendered"):
            with_cooldown(self._button(), seconds=60, message="Wait {remaning}s")

    def test_a_message_that_is_not_a_string_raises_type_error(self):
        """It raised ValueError from the render attempt's AttributeError."""
        with pytest.raises(TypeError, match=r"with_cooldown\(message=\.\.\.\) must be a str"):
            with_cooldown(self._button(), seconds=60, message=5)

    def test_a_scope_that_is_not_a_string_raises_type_error(self):
        """A list failed inside the scope lookup with Python's own message."""
        with pytest.raises(TypeError, match=r"with_cooldown\(scope=\.\.\.\) must be one of"):
            with_cooldown(self._button(), seconds=60, scope=["user"])

    @pytest.mark.parametrize("seconds", ["5", True, None], ids=["str", "bool", "none"])
    def test_seconds_that_are_not_a_number_raise_type_error(self, seconds):
        """A str wrapped and then raised Python's operand error at every
        click, naming neither the parameter nor the wrapper."""
        button = self._button()
        callback = button.callback
        with pytest.raises(TypeError, match=r"with_cooldown\(seconds=\.\.\.\) must be a number"):
            with_cooldown(button, seconds=seconds)
        assert button.callback is callback

    @pytest.mark.parametrize("seconds", [-1, float("nan")], ids=["negative", "nan"])
    def test_seconds_that_hold_nothing_raise_value_error(self, seconds):
        """Both wrapped and held no click back."""
        with pytest.raises(
            ValueError, match=r"with_cooldown\(seconds=\.\.\.\) must be a non-negative"
        ):
            with_cooldown(self._button(), seconds=seconds)

    def test_zero_seconds_wraps(self):
        """Zero switches the cooldown off, and is accepted."""
        assert with_cooldown(self._button(), seconds=0) is not None

    def test_a_format_spec_on_the_value_is_refused(self):
        """The value arrives pre-formatted, so a spec is a type error.

        The docstring advertises one-decimal rendering, which makes
        ``{remaining:.0f}`` a natural thing to reach for, and it raised a
        ValueError about a str at click time.
        """
        with pytest.raises(ValueError, match="cannot be rendered"):
            with_cooldown(self._button(), seconds=60, message="Wait {remaining:.0f}s")

    def test_the_refusal_names_the_parameter_and_the_placeholder(self):
        with pytest.raises(ValueError) as caught:
            with_cooldown(self._button(), seconds=60, message="{nope}")
        message = str(caught.value)
        assert "with_cooldown(message=" in message
        assert "{remaining}" in message

    @pytest.mark.parametrize(
        "template",
        [
            "Wait {remaining}s",
            "on cooldown",
            "{remaining} then {remaining}",
            None,
        ],
    )
    def test_renderable_templates_are_accepted(self, template):
        """The guard must not cost a template that would have worked."""
        with_cooldown(self._button(), seconds=60, message=template)


class TestCooldownSurvivesRebuild:
    """Deadlines live on the owning view, so a rebuilt component keeps them.

    A reactive view constructs a fresh component on every render and wraps it
    again. Holding deadlines in the wrap call discarded the one recorded on
    click N before click N+1 landed. Because an accepted click is what
    triggers the rebuild, the cooldown never fired at all. It failed silently:
    no error, no warning, simply no throttling.
    """

    def _make_panel(self, seconds=999, **wrap_kwargs):
        ran = []

        class _Panel(StatefulLayoutView):
            async def _act(self, interaction):
                ran.append(1)

            def build_ui(self):
                self.clear_items()
                button = StatefulButton(label="Drift", callback=self._act, custom_id="d")
                with_cooldown(button, seconds=seconds, **wrap_kwargs)
                self.add_item(ActionRow(button))

        view = _Panel(interaction=make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        return view, ran

    def _button(self, view):
        return view.children[0].children[0]

    def _click(self, user_id=42):
        interaction = make_interaction()
        interaction.user.id = user_id
        interaction.guild_id = 7
        interaction.response.is_done.return_value = False
        return interaction

    async def test_cooldown_holds_across_a_rebuild(self):
        view, ran = self._make_panel()
        view.build_ui()
        first = self._button(view)
        await first.callback(self._click())

        view.build_ui()  # the accepted click triggers the reload that rebuilds
        second = self._button(view)
        assert first is not second

        interaction = self._click()
        await second.callback(interaction)

        assert ran == [1]  # the second click was rejected
        assert interaction.response.send_message.await_count == 1

    async def test_cooldown_is_still_per_user_across_a_rebuild(self):
        view, ran = self._make_panel(scope="user")
        view.build_ui()
        await self._button(view).callback(self._click(user_id=42))
        view.build_ui()
        await self._button(view).callback(self._click(user_id=99))

        assert ran == [1, 1]  # a different clicker is unaffected

    async def test_a_new_view_instance_starts_clean(self):
        """Deadlines last for the view instance, not forever."""
        first_view, first_ran = self._make_panel()
        first_view.build_ui()
        await self._button(first_view).callback(self._click())

        second_view, second_ran = self._make_panel()
        second_view.build_ui()
        await self._button(second_view).callback(self._click())

        assert second_ran == [1]

    async def test_two_buttons_with_distinct_callbacks_do_not_share_a_cooldown(self):
        """The default key must tell two ordinary buttons apart.

        A StatefulButton's ``callback`` is the stateful wrapper, and every
        stateful component in the library shares that wrapper's qualname,
        so keying on it gave a whole view one cooldown, and clicking Approve
        silently throttled Deny. The key has to read through to the caller's
        own function.
        """
        fired = []

        class _Panel(StatefulLayoutView):
            async def _approve(self, interaction):
                fired.append("approve")

            async def _deny(self, interaction):
                fired.append("deny")

            def build_ui(self):
                self.clear_items()
                approve = StatefulButton(label="Approve", callback=self._approve, custom_id="a")
                deny = StatefulButton(label="Deny", callback=self._deny, custom_id="d")
                with_cooldown(approve, seconds=999, scope="user")
                with_cooldown(deny, seconds=999, scope="user")
                self.add_item(ActionRow(approve, deny))

        view = _Panel(interaction=make_interaction())
        view._message = MagicMock()
        view.build_ui()
        approve, deny = view.children[0].children

        await approve.callback(self._click())
        rejection = self._click()
        await deny.callback(rejection)

        assert fired == ["approve", "deny"]  # the second button is unaffected
        assert rejection.response.send_message.await_count == 0

    @pytest.mark.parametrize(
        "first_wrapper", [with_confirmation, with_loading_state], ids=lambda w: w.__name__
    )
    async def test_composed_wrappers_keep_two_buttons_apart(self, first_wrapper):
        """A wrapper installed first must not become the cooldown's identity.

        Each wrapper replaces ``component.callback`` with its own closure, so
        the callback a later ``with_cooldown`` finds is shared by every
        component that wrapper touched. Keying on it gave the whole view one
        deadline, and clicking Approve threw a cooldown at Deny.
        """
        fired = []

        async def _approve(interaction):
            fired.append("approve")

        async def _deny(interaction):
            fired.append("deny")

        approve = discord.ui.Button(label="Approve")
        approve.callback = _approve
        deny = discord.ui.Button(label="Deny")
        deny.callback = _deny

        view = MagicMock()
        view.is_finished.return_value = False
        view._cascadeui_cooldowns = {}

        for button in (approve, deny):
            first_wrapper(button)
            with_cooldown(button, seconds=999, scope="user")
            button._view = view

        await approve.callback(self._click())
        rejection = self._click()
        await deny.callback(rejection)

        rejected = [c.args[0] for c in rejection.response.send_message.call_args_list if c.args]
        assert not any("cooldown" in str(text).lower() for text in rejected)

    async def test_custom_id_separates_controls_minted_by_one_factory(self):
        """A callback minted per item carries the factory's qualname, not its own.

        Ten buttons built in a loop are ten distinct callbacks, and every one
        of them answers to ``make_cb.<locals>.callback``, so keying on the
        qualname alone gave the whole loop one deadline. An explicit
        ``custom_id`` is the caller's own name for the control.
        """
        ran = []

        def make_cb(name):
            async def callback(interaction):
                ran.append(name)

            return callback

        class _Panel(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                row = []
                for name in ("alice", "bob"):
                    button = StatefulButton(
                        label=f"Kick {name}",
                        callback=make_cb(name),
                        custom_id=f"kick_{name}",
                    )
                    with_cooldown(button, seconds=999, scope="user")
                    row.append(button)
                self.add_item(ActionRow(*row))

        view = _Panel(interaction=make_interaction())
        view._message = MagicMock()
        view.build_ui()
        alice, bob = view.children[0].children

        await alice.callback(self._click())
        rejection = self._click()
        await bob.callback(rejection)

        assert ran == ["alice", "bob"]
        assert rejection.response.send_message.await_count == 0

    async def test_custom_id_key_survives_a_rebuild(self):
        """A custom_id key outlives the component the render replaced.

        The key names the control, not the object, so the deadline has to
        find its way back to the fresh button an accepted click rebuilt.
        """
        ran = []

        def make_cb(name):
            async def callback(interaction):
                ran.append(name)

            return callback

        class _Panel(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                button = StatefulButton(
                    label="Kick alice", callback=make_cb("alice"), custom_id="kick_alice"
                )
                with_cooldown(button, seconds=999, scope="user")
                self.add_item(ActionRow(button))

        view = _Panel(interaction=make_interaction())
        view._message = MagicMock()
        view.build_ui()

        await view.children[0].children[0].callback(self._click())

        # The accepted click is what triggers the rebuild.
        view.build_ui()
        rejection = self._click()
        await view.children[0].children[0].callback(rejection)

        assert ran == ["alice"]  # the rebuilt button is still throttled
        assert rejection.response.send_message.await_count == 1

    async def _click_two(self, view):
        first, second = view.children[0].children
        await first.callback(self._click())
        await second.callback(self._click())

    async def test_shared_default_key_warns_once(self, caplog):
        """A loop's controls answer to one name, and the log says so."""
        from cascadeui.components.wrappers import _shared_cooldown_warned

        def make_kick(name):
            async def callback(interaction):
                pass

            return callback

        class _KickPanel(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                row = []
                for name in ("alice", "bob"):
                    button = StatefulButton(label=f"Kick {name}", callback=make_kick(name))
                    with_cooldown(button, seconds=999, scope="user")
                    row.append(button)
                self.add_item(ActionRow(*row))

        _shared_cooldown_warned.clear()
        view = _KickPanel(interaction=make_interaction())
        view._message = MagicMock()
        view.build_ui()

        with caplog.at_level(logging.WARNING, logger="cascadeui.components.wrappers"):
            await self._click_two(view)

        hits = [r for r in caplog.records if "share the cooldown name" in r.getMessage()]
        assert len(hits) == 1
        assert "custom_id=" in hits[0].getMessage()

    async def test_controls_deliberately_sharing_one_callback_stay_silent(self, caplog):
        """Several controls on one callback is the shape ``key=`` documents.

        A bound method is a fresh object on every attribute read, so a
        detector comparing by identity reports this as a collision.
        """
        from cascadeui.components.wrappers import _shared_cooldown_warned

        class _Panel(StatefulLayoutView):
            async def _pick(self, interaction):
                pass

            def build_ui(self):
                self.clear_items()
                row = []
                for name in ("a", "b"):
                    button = StatefulButton(label=name, callback=self._pick)
                    with_cooldown(button, seconds=999, scope="user")
                    row.append(button)
                self.add_item(ActionRow(*row))

        _shared_cooldown_warned.clear()
        view = _Panel(interaction=make_interaction())
        view._message = MagicMock()
        view.build_ui()

        with caplog.at_level(logging.WARNING, logger="cascadeui.components.wrappers"):
            await self._click_two(view)

        assert not [r for r in caplog.records if "share the cooldown name" in r.getMessage()]

    async def test_explicit_key_separates_components_sharing_a_callback(self):
        """Several components wired to one callback share the default key
        (it derives from the callback), so each needs its own ``key`` to
        avoid throttling the others.
        """
        ran = []

        class _Panel(StatefulLayoutView):
            async def _pick(self, interaction):
                ran.append(1)

            def build_ui(self):
                self.clear_items()
                row = []
                for option in ("a", "b"):
                    button = StatefulButton(label=option, callback=self._pick, custom_id=option)
                    with_cooldown(button, seconds=999, key=f"pick_{option}")
                    row.append(button)
                self.add_item(ActionRow(*row))

        view = _Panel(interaction=make_interaction())
        view._message = MagicMock()
        view.build_ui()

        interaction = make_interaction()
        interaction.user.id = 42
        interaction.response.is_done.return_value = False
        await view.children[0].children[0].callback(interaction)

        other = make_interaction()
        other.user.id = 42
        other.response.is_done.return_value = False
        await view.children[0].children[1].callback(other)

        assert ran == [1, 1]  # distinct keys -> independent cooldowns


class TestRateLimitedIsASibling:
    """``RateLimited`` does not inherit from ``HTTPException``.

    ``except discord.HTTPException`` misses it entirely, and it reaches
    user code whenever the client was built with ``max_ratelimit_timeout``
    -- a supported upstream option. Each escape below cost more than a log
    line, so each is driven with a real ``RateLimited`` rather than
    asserted from the shape of the catch clause.
    """

    @staticmethod
    def _prompt_buttons(interaction):
        """The confirm/cancel pair, off the view the prompt was sent with."""
        return interaction.response.send_message.call_args[1]["view"].children

    def test_ratelimited_is_not_an_httpexception(self):
        """The premise every catch below depends on. If upstream ever makes
        it a subclass, those catches become redundant rather than wrong, and
        this test is what says so first."""
        assert not issubclass(discord.RateLimited, discord.HTTPException)

    async def test_confirmed_action_survives_a_rate_limited_prompt_edit(self):
        """``with_confirmation``'s own comment promises the confirmed action
        runs even when the cosmetic prompt edit fails."""
        ran = []

        async def action(interaction):
            ran.append(True)

        component = _make_button(callback=action)
        with_confirmation(component)
        opening = make_interaction()
        await component.callback(opening)

        confirm, _cancel = self._prompt_buttons(opening)
        prompt = make_interaction()
        prompt.response.edit_message = AsyncMock(side_effect=discord.RateLimited(5.0))
        await confirm.callback(prompt)

        assert ran == [True]

    async def test_cancel_hook_survives_a_rate_limited_prompt_edit(self):
        cancelled = []

        async def on_cancel(interaction):
            cancelled.append(True)

        component = _make_button(callback=AsyncMock())
        with_confirmation(component, on_cancel=on_cancel)
        opening = make_interaction()
        await component.callback(opening)

        _confirm, cancel = self._prompt_buttons(opening)
        prompt = make_interaction()
        prompt.response.edit_message = AsyncMock(side_effect=discord.RateLimited(5.0))
        await cancel.callback(prompt)

        assert cancelled == [True]

    async def test_loading_state_runs_the_action_after_a_rate_limited_pre_edit(self):
        """The loading state is cosmetic; failing to show it must not cancel
        the click that asked for the action."""
        ran = []

        async def action(interaction):
            ran.append(True)

        component = _make_button(callback=action)
        with_loading_state(component)

        interaction = make_interaction(is_done=False)
        interaction.response.edit_message = AsyncMock(side_effect=discord.RateLimited(5.0))
        await component.callback(interaction)

        assert ran == [True]


class TestDecoratorsAcceptEitherShape:
    """``with_error_boundary``, ``with_retry`` and ``cascade_component``
    take a plain ``def`` as well as an ``async def``.

    All three are public, root-exported, and awaited whatever they were
    given, so a synchronous function ran, returned, and then failed on the
    library awaiting its return value. None had a functional test of any
    kind before this.
    """

    async def test_error_boundary_runs_a_sync_function(self):
        from cascadeui import with_error_boundary

        @with_error_boundary("sync_work")
        def work(n):
            return n * 2

        assert await work(21) == 42

    async def test_error_boundary_still_reraises_from_a_sync_function(self):
        from cascadeui import with_error_boundary

        @with_error_boundary("sync_boom")
        def work():
            raise ValueError("boom")

        with pytest.raises(ValueError, match="boom"):
            await work()

    async def test_error_boundary_runs_an_async_function(self):
        from cascadeui import with_error_boundary

        @with_error_boundary("async_work")
        async def work(n):
            return n * 2

        assert await work(21) == 42

    async def test_retry_runs_a_sync_function(self):
        from cascadeui import RetryConfig, with_retry

        @with_retry(RetryConfig(max_retries=2, backoff_factor=0.0))
        def work():
            return "done"

        assert await work() == "done"

    async def test_retry_retries_a_failing_sync_function(self):
        from cascadeui import RetryConfig, with_retry

        attempts = []

        @with_retry(RetryConfig(max_retries=3, backoff_factor=0.0))
        def work():
            attempts.append(1)
            if len(attempts) < 3:
                raise RuntimeError("not yet")
            return "done"

        assert await work() == "done"
        assert len(attempts) == 3

    async def test_cascade_component_runs_a_sync_handler(self):
        from cascadeui.utils.decorators import cascade_component

        seen = []

        class Host:
            id = "view-1"

            @cascade_component("btn")
            def handler(self, interaction):
                seen.append(interaction.user.id)

            async def dispatch(self, action_type, payload):
                return None

        await Host().handler(make_interaction(user_id=7))

        assert seen == [7]


class TestErrorHelpers:
    """``with_retry``, ``RetryConfig``, ``with_error_boundary`` and ``safe_execute``."""

    @pytest.fixture
    def sleeps(self, monkeypatch):
        """Record every wait ``with_retry`` asks for, without waiting."""
        import types

        from cascadeui.utils import errors

        seen = []

        async def no_wait(seconds):
            seen.append(seconds)

        monkeypatch.setattr(
            errors,
            "asyncio",
            types.SimpleNamespace(sleep=no_wait, get_running_loop=asyncio.get_running_loop),
        )
        return seen

    @pytest.mark.parametrize("retries", [0, 1, 3])
    async def test_max_retries_counts_the_calls_after_the_first(self, retries, sleeps):
        from cascadeui import RetryConfig, with_retry

        calls = []

        @with_retry(RetryConfig(max_retries=retries, backoff_factor=0.0))
        async def work():
            calls.append(1)
            raise ValueError("boom")

        with pytest.raises(ValueError, match="boom"):
            await work()
        assert len(calls) == retries + 1
        # A wait before each retry, none after the last call.
        assert len(sleeps) == retries

    async def test_the_last_failure_logs_an_error_and_raises_the_functions_error(
        self, sleeps, caplog
    ):
        from cascadeui import RetryConfig, with_retry

        raised = []

        @with_retry(RetryConfig(max_retries=2, backoff_factor=0.0))
        async def work():
            raised.append(ValueError(f"boom {len(raised)}"))
            raise raised[-1]

        with caplog.at_level(logging.DEBUG, logger="cascadeui"):
            with pytest.raises(ValueError) as info:
                await work()
        assert info.value is raised[-1]
        records = [r for r in caplog.records if r.name == "cascadeui.utils.errors"]
        assert [r.levelname for r in records] == ["WARNING", "WARNING", "ERROR"]
        assert records[0].getMessage().startswith("Attempt 1/3 failed for work: boom 0.")
        assert records[-1].getMessage() == "work failed on all 3 attempts: boom 2"

    async def test_an_error_outside_the_list_raises_at_once(self, sleeps):
        from cascadeui import RetryConfig, with_retry

        calls = []

        @with_retry(RetryConfig(max_retries=3, exceptions_to_retry=(ConnectionError,)))
        async def work():
            calls.append(1)
            raise ValueError("not retried")

        with pytest.raises(ValueError, match="not retried"):
            await work()
        assert len(calls) == 1
        assert sleeps == []

    async def test_many_retries_wait_at_most_max_backoff(self, sleeps):
        from cascadeui import RetryConfig, with_retry

        calls = []

        @with_retry(RetryConfig(max_retries=1100, backoff_factor=1.0, max_backoff=5.0))
        async def work():
            calls.append(1)
            if len(calls) <= 1100:
                raise ValueError("again")
            return "done"

        # 2 ** 1024 does not fit in a float; the wait before that retry is capped like the rest.
        assert await work() == "done"
        assert len(calls) == 1101
        assert max(sleeps) == 5.0

    async def test_a_partial_keeps_its_own_error(self, sleeps):
        import functools

        from cascadeui import RetryConfig, with_error_boundary, with_retry

        def divide(n):
            return 1 / n

        retried = with_retry(RetryConfig(max_retries=1, backoff_factor=0.0))(
            functools.partial(divide, 0)
        )
        with pytest.raises(ZeroDivisionError):
            await retried()
        bounded = with_error_boundary()(functools.partial(divide, 0))
        with pytest.raises(ZeroDivisionError):
            await bounded()

    @pytest.mark.parametrize(
        "kwargs, error, match",
        [
            ({"max_retries": "3"}, TypeError, r"max_retries=\) must be a whole number"),
            ({"max_retries": True}, TypeError, r"max_retries=\) must be a whole number"),
            ({"max_retries": -1}, ValueError, r"max_retries=\) must be a whole number"),
            ({"backoff_factor": "1"}, TypeError, r"backoff_factor=\) must be a number"),
            ({"backoff_factor": True}, TypeError, r"backoff_factor=\) must be a number"),
            ({"backoff_factor": -1.0}, ValueError, r"backoff_factor=\) must be a finite"),
            ({"backoff_factor": float("nan")}, ValueError, r"backoff_factor=\) must be a finite"),
            ({"max_backoff": float("inf")}, ValueError, r"max_backoff=\) must be a finite"),
            ({"exceptions_to_retry": ()}, ValueError, "names no exception class"),
            ({"exceptions_to_retry": "ValueError"}, TypeError, "takes exception classes"),
            ({"exceptions_to_retry": (ValueError, 5)}, TypeError, "got int 5"),
            ({"exceptions_to_retry": asyncio.CancelledError}, TypeError, "swallow a cancel"),
            ({"exceptions_to_retry": [KeyboardInterrupt]}, TypeError, "swallow a cancel"),
        ],
        ids=[
            "retries-str",
            "retries-bool",
            "retries-negative",
            "backoff-str",
            "backoff-bool",
            "backoff-negative",
            "backoff-nan",
            "max-backoff-inf",
            "classes-empty",
            "classes-str",
            "classes-int-entry",
            "classes-cancel",
            "classes-interrupt-list",
        ],
    )
    def test_retry_config_refuses_what_it_cannot_use(self, kwargs, error, match):
        from cascadeui import RetryConfig

        with pytest.raises(error, match=match):
            RetryConfig(**kwargs)

    def test_retry_config_keeps_one_class_or_a_list_as_a_tuple(self):
        from cascadeui import RetryConfig

        assert RetryConfig(exceptions_to_retry=ValueError).exceptions_to_retry == (ValueError,)
        listed = RetryConfig(exceptions_to_retry=[ValueError, KeyError])
        assert listed.exceptions_to_retry == (ValueError, KeyError)
        assert RetryConfig(max_retries=0, backoff_factor=0, max_backoff=0).max_retries == 0

    async def test_the_decorators_refuse_a_wrong_argument(self):
        from cascadeui import with_error_boundary, with_retry

        async def work():
            return 1

        with pytest.raises(TypeError, match=r"(?s)got function .*write @with_error_boundary\(\)"):
            with_error_boundary(work)
        with pytest.raises(TypeError, match=r"(?s)got function .*write @with_retry\(\)"):
            with_retry(work)
        with pytest.raises(TypeError, match=r"name=\) must be a str or None, got int 5$"):
            with_error_boundary(5)
        with pytest.raises(TypeError, match=r"config=\) must be a RetryConfig or None, got int 5$"):
            with_retry(5)

    async def test_the_decorators_refuse_what_they_cannot_call_where_applied(self):
        """with_retry() retried a call that could never work, about seven
        seconds of WARNINGs, and with_error_boundary() failed at the call."""
        from cascadeui import with_error_boundary, with_retry

        async def fetch():
            return 1

        with pytest.raises(
            TypeError,
            match=r"with_retry\(\): the decorated function must be callable, got coroutine\n"
            r"  Fix: pass fetch without the \(\)",
        ):
            with_retry()(fetch())
        with pytest.raises(
            TypeError, match=r"with_error_boundary\(\): the decorated function must be callable"
        ):
            with_error_boundary()(5)
        assert await with_retry()(fetch)() == 1

    async def test_error_boundary_logs_the_error_once_with_its_traceback(self, caplog):
        from cascadeui import with_error_boundary

        @with_error_boundary("save")
        async def work():
            raise KeyError("k")

        with caplog.at_level(logging.DEBUG, logger="cascadeui"):
            with pytest.raises(KeyError):
                await work()
        records = [r for r in caplog.records if r.name == "cascadeui.utils.errors"]
        assert len(records) == 1
        assert records[0].levelname == "ERROR"
        assert records[0].getMessage() == "Error in save: 'k'"
        assert records[0].exc_info is not None

    async def test_safe_execute_returns_the_fallback_and_logs(self, caplog):
        from cascadeui import safe_execute

        async def fails():
            raise ValueError("boom")

        async def works():
            return "ok"

        with caplog.at_level(logging.DEBUG, logger="cascadeui"):
            assert await safe_execute(fails(), fallback="fb") == "fb"
        records = [r for r in caplog.records if r.name == "cascadeui.utils.errors"]
        assert [(r.levelname, r.exc_info is not None) for r in records] == [("ERROR", True)]
        assert await safe_execute(asyncio.ensure_future(works())) == "ok"
        caplog.clear()
        assert await safe_execute(fails(), log_error=False) is None
        assert [r for r in caplog.records if r.name.startswith("cascadeui")] == []

    async def test_safe_execute_refuses_what_it_cannot_await(self):
        from cascadeui import safe_execute

        async def fetch():
            return 1

        with pytest.raises(
            TypeError, match=r"(?s)got function .*Fix: call it: safe_execute\(fetch"
        ):
            await safe_execute(fetch, fallback="fb")
        with pytest.raises(TypeError, match=r"takes an awaitable, got int 5$"):
            await safe_execute(5)


# // ========================================( A click the component refuses )======================================== // #


class TestARefusedClickReachesNoWrapper:
    """A click the component's own checks refuse never reaches a wrapper's work.

    Each wrapper takes the component's callback, so its work ran before the
    checks inside it: a refused click started a cooldown (a global one then
    refused the owner), showed the confirmation prompt, or flashed the panel
    into its loading state.
    """

    OWNER, OTHER = 100, 200

    def _panel(self, wrap):
        class Panel(StatefulLayoutView):
            owner_only = False

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.ran = 0
                self.button = StatefulButton(label="Go", callback=self.go, owner_only=True)
                wrap(self.button)
                self.add_item(ActionRow(self.button))

            async def go(self, interaction):
                self.ran += 1

        view = Panel(user_id=self.OWNER)
        message = MagicMock(id=999)
        message.edit = AsyncMock(return_value=message)
        view._message = message
        return view

    @staticmethod
    async def _click(view, item, user, **data):
        interaction = make_interaction(user_id=user, message=view._message)
        interaction.type = discord.InteractionType.component
        if data:
            interaction.data = data
        await view._scheduled_task(item, interaction)
        return interaction

    @staticmethod
    def _said(interaction):
        return interaction.response.send_message.call_args or interaction.followup.send.call_args

    async def test_a_refused_click_starts_no_cooldown(self):
        view = self._panel(lambda b: with_cooldown(b, seconds=60, scope="global"))

        refused = await self._click(view, view.button, self.OTHER)
        await self._click(view, view.button, self.OWNER)

        assert "cannot interact" in str(self._said(refused))
        assert view.ran == 1

    async def test_a_refused_click_shows_no_confirmation_prompt(self):
        view = self._panel(with_confirmation)

        refused = await self._click(view, view.button, self.OTHER)

        said = self._said(refused)
        assert said is not None and said.kwargs.get("embed") is None
        assert "cannot interact" in str(said)

    async def test_a_refused_click_shows_no_loading_state(self):
        view = self._panel(with_loading_state)

        await self._click(view, view.button, self.OTHER)

        assert view._message.edit.await_count == 0
        assert view.button.label == "Go" and view.button.disabled is False

    async def test_a_refused_pick_starts_no_cooldown(self):
        from cascadeui import choice_row

        picks = []

        async def on_select(interaction, values):
            picks.append(values)

        class Picker(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.row = choice_row(
                    {"one": 1, "two": 2, "three": 3},
                    on_select=on_select,
                    multi=True,
                    min_values=2,
                    button_threshold=0,
                )
                self.select = self.row.children[0]
                with_cooldown(self.select, seconds=60, scope="global")
                self.add_item(self.row)

        view = Picker(user_id=self.OWNER)
        view._message = MagicMock(id=999, edit=AsyncMock())

        for values in (["0"], ["0", "1"]):
            shown = view.select.custom_id
            await self._click(
                view, view.select, self.OWNER, component_type=3, custom_id=shown, values=values
            )

        assert picks == [[1, 2]]


class TestAQuestionChecksTheCooldownInsideIt:
    """A with_cooldown applied before with_confirmation is checked before the question.

    The prompt answered Yes with ``confirmed_message`` before the cooldown
    inside it ran, so a click inside the cooldown was told "Confirmed." and
    then that the action was on cooldown, and the action never ran.
    """

    OWNER, OTHER = 100, 200

    def _panel(self, *, cooldown_first=True, scope="user", serialize=True):
        class Panel(StatefulLayoutView):
            owner_only = False
            serialize_interactions = serialize

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.ran = 0
                self.button = StatefulButton(label="Clear", callback=self.clear)
                if cooldown_first:
                    with_cooldown(self.button, seconds=60, scope=scope)
                    with_confirmation(self.button)
                else:
                    with_confirmation(self.button)
                    with_cooldown(self.button, seconds=60, scope=scope)
                self.add_item(ActionRow(self.button))

            async def clear(self, interaction):
                self.ran += 1

        view = Panel(user_id=self.OWNER)
        message = MagicMock(id=999)
        message.edit = AsyncMock(return_value=message)
        view._message = message
        return view

    async def _click(self, view, user=None):
        interaction = make_interaction(user_id=user or self.OWNER, message=view._message)
        interaction.type = discord.InteractionType.component
        await view._scheduled_task(view.button, interaction)
        return interaction

    @staticmethod
    def _said(interaction):
        call = interaction.response.send_message.call_args or interaction.followup.send.call_args
        return call.args[0] if call and call.args else None, call.kwargs if call else {}

    def _prompt(self, interaction):
        return self._said(interaction)[1].get("view")

    def _answer(self, user=None):
        return make_interaction(user_id=user or self.OWNER, message=MagicMock(id=7700))

    @staticmethod
    def _shown(answer):
        return answer.response.edit_message.call_args.kwargs.get("content")

    async def test_a_click_inside_the_cooldown_is_told_to_wait_and_gets_no_question(self):
        view = self._panel()
        first = await self._click(view)
        await self._prompt(first).children[0].callback(self._answer())

        again = await self._click(view)

        text, kwargs = self._said(again)
        assert view.ran == 1
        assert text.startswith("This action is on cooldown")
        assert kwargs.get("view") is None and kwargs.get("embed") is None

    async def test_a_no_leaves_the_button_free(self):
        view = self._panel()
        first = await self._click(view)
        await self._prompt(first).children[1].callback(self._answer())

        again = await self._click(view)
        prompt = self._prompt(again)
        await prompt.children[0].callback(self._answer())

        assert prompt is not None and view.ran == 1

    async def test_a_yes_the_cooldown_turns_away_shows_the_notice_in_the_prompt(self):
        view = self._panel()
        first, second = await self._click(view), await self._click(view)
        yes_first, yes_second = self._answer(), self._answer()

        await self._prompt(first).children[0].callback(yes_first)
        await self._prompt(second).children[0].callback(yes_second)

        assert view.ran == 1
        assert self._shown(yes_first) == "Confirmed."
        assert self._shown(yes_second).startswith("This action is on cooldown")
        assert yes_second.followup.send.await_count == 0

    async def test_a_yes_while_another_yes_holds_the_panel_waits_and_is_turned_away(self):
        """The second Yes is acknowledged at once, waits for the panel's turn,
        and finds the cooldown the first Yes started."""
        view = self._panel()
        first, second = await self._click(view), await self._click(view)
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_edit(**kwargs):
            started.set()
            await release.wait()

        yes_first, yes_second = self._answer(), self._answer()
        yes_first.response.edit_message = AsyncMock(side_effect=slow_edit)
        running = asyncio.ensure_future(self._prompt(first).children[0].callback(yes_first))
        waiting = None
        try:
            await asyncio.wait_for(started.wait(), 5)
            waiting = asyncio.ensure_future(self._prompt(second).children[0].callback(yes_second))
            await until(lambda: yes_second.response.defer.await_count == 1)
            assert not waiting.done()
        finally:
            release.set()
            await running
            if waiting is not None:
                await waiting

        assert view.ran == 1
        shown = yes_second.edit_original_response.call_args.kwargs["content"]
        assert shown.startswith("This action is on cooldown")

    async def test_a_yes_while_another_yes_is_on_the_wire_is_turned_away(self):
        """With clicks run side by side, the gate alone keeps the second Yes out."""
        view = self._panel(serialize=False)
        first, second = await self._click(view), await self._click(view)
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_edit(**kwargs):
            started.set()
            await release.wait()

        yes_first, yes_second = self._answer(), self._answer()
        yes_first.response.edit_message = AsyncMock(side_effect=slow_edit)
        running = asyncio.ensure_future(self._prompt(first).children[0].callback(yes_first))
        try:
            await asyncio.wait_for(started.wait(), 5)
            await self._prompt(second).children[0].callback(yes_second)
        finally:
            release.set()
            await running

        assert view.ran == 1
        assert self._shown(yes_second).startswith("This action is on cooldown")

    async def test_a_global_cooldown_turns_away_another_persons_question(self):
        view = self._panel(scope="global")
        first = await self._click(view)
        await self._prompt(first).children[0].callback(self._answer())

        other = await self._click(view, user=self.OTHER)

        text, kwargs = self._said(other)
        assert text.startswith("This action is on cooldown") and kwargs.get("view") is None

    async def test_a_cooldown_applied_after_still_starts_at_the_click(self):
        view = self._panel(cooldown_first=False)
        first = await self._click(view)
        await self._prompt(first).children[1].callback(self._answer())

        again = await self._click(view)

        text, kwargs = self._said(again)
        assert view.ran == 0
        assert text.startswith("This action is on cooldown") and kwargs.get("view") is None

    async def test_on_a_plain_view_the_notice_answers_the_click(self):
        ran = []

        async def clear(interaction):
            ran.append(interaction)

        button = discord.ui.Button(label="Clear")
        button.callback = clear
        with_cooldown(button, seconds=60)
        with_confirmation(button)
        discord.ui.View().add_item(button)

        first = make_interaction(user_id=self.OWNER)
        await button.callback(first)
        prompt = first.response.send_message.call_args.kwargs["view"]
        await prompt.children[0].callback(self._answer())
        again = make_interaction(user_id=self.OWNER)
        await button.callback(again)

        call = again.response.send_message.call_args
        assert len(ran) == 1
        assert call.args[0].startswith("This action is on cooldown")
        assert "view" not in call.kwargs

    def _loading_panel(self, *, confirm):
        class Panel(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.ran = 0
                self.button = StatefulButton(label="Save", callback=self.save)
                with_cooldown(self.button, seconds=60)
                with_loading_state(self.button, loading_label="Saving...")
                if confirm:
                    with_confirmation(self.button)
                self.add_item(ActionRow(self.button))

            async def save(self, interaction):
                self.ran += 1

        view = Panel(user_id=self.OWNER)
        message = MagicMock(id=999)
        message.edit = AsyncMock(return_value=message)
        view._message = message
        return view

    async def test_a_click_inside_the_cooldown_shows_no_loading_state(self):
        view = self._loading_panel(confirm=False)
        await self._click(view)
        edits = view._message.edit.await_count

        again = await self._click(view)

        text, _ = self._said(again)
        assert view.ran == 1 and text.startswith("This action is on cooldown")
        assert view._message.edit.await_count == edits

    async def test_a_loading_state_between_runs_the_action_the_question_started(self):
        view = self._loading_panel(confirm=True)
        first = await self._click(view)

        await self._prompt(first).children[0].callback(self._answer())

        assert view.ran == 1


# // ========================================( A Yes in the panel's turn )======================================== // #


class TestAYesRunsInThePanelsTurn:
    """A Yes runs its action in the panel's click turn, and not at all once the panel closed.

    The prompt stays clickable after its panel closes, so a Yes ran the
    action on a view that had torn down, and it ran beside a click still
    running on the panel.
    """

    OWNER = 100

    def _panel(self, *, ended="This session has ended.", hook=None):
        class Panel(StatefulLayoutView):
            owner_only = False
            session_ended_message = ended
            if hook is not None:
                on_session_ended = hook

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.ran, self.events = 0, []
                self.release, self.close_after = asyncio.Event(), False
                self.button = StatefulButton(label="Clear", callback=self.clear)
                with_confirmation(self.button)
                self.slow = StatefulButton(label="Slow", callback=self.hold)
                self.add_item(ActionRow(self.button, self.slow))

            async def clear(self, interaction):
                self.ran += 1
                self.events.append("clear")

            async def hold(self, interaction):
                self.events.append("slow started")
                await self.release.wait()
                if self.close_after:
                    self.stop()
                self.events.append("slow ended")

        view = Panel(user_id=self.OWNER)
        message = MagicMock(id=999)
        message.edit = AsyncMock(return_value=message)
        view._message = message
        return view

    def _click(self, view):
        interaction = make_interaction(user_id=self.OWNER, message=view._message)
        interaction.type = discord.InteractionType.component
        return interaction

    async def _prompt_for(self, view):
        interaction = self._click(view)
        await view._scheduled_task(view.button, interaction)
        call = interaction.response.send_message.call_args or interaction.followup.send.call_args
        return call.kwargs["view"]

    def _answer(self):
        return make_interaction(user_id=self.OWNER, message=MagicMock(id=7700))

    async def _hold_the_panel(self, view):
        slow = asyncio.ensure_future(view._scheduled_task(view.slow, self._click(view)))
        await until(lambda: view.events == ["slow started"])
        return slow

    @pytest.mark.parametrize("answer", ["yes", "no"])
    async def test_an_answer_whose_code_raises_is_reported_by_the_panel(self, answer):
        """The prompt's own view only logged it, so a person read "Confirmed." for
        work that had failed, and the panel's on_error() never heard."""
        reported = []

        async def boom(interaction):
            raise ConnectionError("the database is down")

        class Panel(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.button = StatefulButton(label="Clear", callback=boom)
                with_confirmation(self.button, on_cancel=boom)
                self.add_item(ActionRow(self.button))

            async def on_error(self, interaction, error, item):
                reported.append((str(error), item, self._interaction_lock.locked()))
                await super().on_error(interaction, error, item)

        view = Panel(user_id=self.OWNER)
        view._message = MagicMock(id=999)
        prompt = await self._prompt_for(view)
        click = self._answer()

        await prompt.children[0 if answer == "yes" else 1].callback(click)

        assert reported == [("the database is down", view.button, True)]
        shown = click.followup.send.await_args.kwargs
        assert shown["embed"].title == "Something went wrong" and shown["ephemeral"] is True
        assert prompt.is_finished()

    async def test_an_answer_on_a_plain_discord_view_reaches_its_on_error(self):
        """As the same button reports there without the confirmation."""
        reported = []

        async def boom(interaction):
            raise ConnectionError("the database is down")

        class Plain(discord.ui.View):
            async def on_error(self, interaction, error, item):
                reported.append((str(error), item))

        view = Plain()
        button = StatefulButton(label="Clear", callback=boom)
        with_confirmation(button)
        view.add_item(button)
        opening = make_interaction()
        await button.callback(opening)
        prompt = opening.response.send_message.call_args.kwargs["view"]

        await prompt.children[0].callback(make_interaction())

        assert reported == [("the database is down", button)]

    async def test_a_yes_on_an_open_panel_answers_in_one_request(self):
        view = self._panel()
        prompt = await self._prompt_for(view)
        yes = self._answer()

        await prompt.children[0].callback(yes)

        assert view.ran == 1
        yes.response.defer.assert_not_awaited()
        assert yes.response.edit_message.call_args.kwargs["content"] == "Confirmed."

    @pytest.mark.parametrize("close", ["stop", "exit"])
    async def test_a_yes_after_the_panel_closed_runs_nothing(self, close):
        view = self._panel()
        prompt = await self._prompt_for(view)
        if close == "stop":
            view.stop()
        else:
            await view.exit(delete_message=False)
        yes = self._answer()

        await prompt.children[0].callback(yes)

        assert view.ran == 0
        shown = yes.response.edit_message.call_args.kwargs
        assert shown == {"content": "This session has ended.", "embed": None, "view": None}

    async def test_a_yes_after_the_control_left_the_closed_panel_runs_nothing(self):
        """Removing the control from the panel clears its view; the prompt keeps its panel."""
        view = self._panel()
        prompt = await self._prompt_for(view)
        view.remove_item(view.button.parent if view.button.parent is not None else view.button)
        assert view.button.view is None
        view.stop()
        yes = self._answer()

        await prompt.children[0].callback(yes)

        assert view.ran == 0
        assert yes.response.edit_message.call_args.kwargs["content"] == "This session has ended."

    async def test_a_yes_after_the_panel_moved_to_another_screen_says_nothing(self):
        """The session goes on on the screen the panel pushed, as a modal submitted to it
        draws no notice: the prompt only loses its buttons, and the action does not run."""
        from discord.ui import TextDisplay

        class Child(StatefulLayoutView):
            owner_only = False

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.add_item(TextDisplay("child"))

        class Panel(StatefulLayoutView):
            owner_only = False

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.ran = 0
                self.add_item(TextDisplay("panel"))
                self.button = StatefulButton(label="Clear", callback=self.clear)
                with_confirmation(self.button)
                self.go = StatefulButton(label="Go", callback=self.on_go)
                self.add_item(ActionRow(self.button, self.go))

            async def clear(self, interaction):
                self.ran += 1

            async def on_go(self, interaction):
                await self.push(Child, interaction)

        view = Panel(interaction=make_interaction(user_id=self.OWNER))
        await view.send()
        prompt = await self._prompt_for(view)
        await view._scheduled_task(view.go, self._click(view))
        assert view.current_view is not view and not view.current_view._closed()
        yes = self._answer()
        try:
            await prompt.children[0].callback(yes)

            assert view.ran == 0
            assert yes.response.edit_message.call_args.kwargs == {"view": None}
        finally:
            view.current_view.task_manager.cancel_tasks(view.current_view.id)

    async def test_a_silent_panel_only_takes_the_buttons_off_the_prompt(self):
        view = self._panel(ended=None)
        prompt = await self._prompt_for(view)
        view.stop()
        yes = self._answer()

        await prompt.children[0].callback(yes)

        assert view.ran == 0
        assert yes.response.edit_message.call_args.kwargs == {"view": None}

    async def test_an_on_session_ended_override_answers_the_yes(self):
        """An override is the bot's own answer (a localized reply), so it runs
        with the Yes and the prompt only loses its buttons."""
        heard = []

        async def on_session_ended(panel, interaction):
            heard.append(interaction)

        view = self._panel(hook=on_session_ended)
        prompt = await self._prompt_for(view)
        view.stop()
        yes = self._answer()

        await prompt.children[0].callback(yes)

        assert view.ran == 0 and heard == [yes]
        assert yes.response.edit_message.call_args.kwargs == {"view": None}

    async def test_an_on_session_ended_override_that_raises_is_answered(self):
        async def on_session_ended(panel, interaction):
            raise ValueError("no such translation")

        view = self._panel(hook=on_session_ended)
        prompt = await self._prompt_for(view)
        view.stop()
        yes = self._answer()

        await prompt.children[0].callback(yes)

        embed = yes.followup.send.call_args.kwargs["embed"]
        assert embed.description == view.error_message

    async def test_a_yes_waits_for_a_click_running_on_the_panel(self):
        view = self._panel()
        prompt = await self._prompt_for(view)
        slow = await self._hold_the_panel(view)
        yes = self._answer()
        answering = asyncio.ensure_future(prompt.children[0].callback(yes))
        try:
            await until(lambda: yes.response.defer.await_count == 1)
            assert view.ran == 0 and not answering.done()
        finally:
            view.release.set()
            await slow
            await answering

        assert view.events == ["slow started", "slow ended", "clear"]
        assert yes.edit_original_response.call_args.kwargs["content"] == "Confirmed."

    async def test_a_yes_that_waited_finds_the_panel_the_click_closed(self):
        view = self._panel()
        prompt = await self._prompt_for(view)
        view.close_after = True
        slow = await self._hold_the_panel(view)
        yes = self._answer()
        answering = asyncio.ensure_future(prompt.children[0].callback(yes))
        try:
            await until(lambda: yes.response.defer.await_count == 1)
        finally:
            view.release.set()
            await slow
            await answering

        assert view.ran == 0
        assert yes.edit_original_response.call_args.kwargs["content"] == "This session has ended."

    async def test_a_plain_view_that_stopped_runs_nothing(self):
        original = AsyncMock()
        component = _make_button(callback=original)
        with_confirmation(component)
        interaction = make_interaction()
        await component.callback(interaction)
        prompt = interaction.response.send_message.call_args.kwargs["view"]
        component.view.is_finished.return_value = True
        yes = make_interaction()

        await prompt.children[0].callback(yes)

        original.assert_not_awaited()
        assert yes.response.edit_message.call_args.kwargs["content"] == "This session has ended."


class TestANoRunsItsHookInThePanelsTurn(TestAYesRunsInThePanelsTurn):
    """A No answers the prompt at once and runs on_cancel in the panel's turn.

    on_cancel ran beside a click still running on the panel. A closed panel
    still gets it, since the cleanup it does may be owed.
    """

    def _panel(self, **kwargs):
        view = super()._panel(**kwargs)

        async def cancelled(interaction):
            view.events.append("cancel")

        view.remove_item(view.children[0])
        view.button = StatefulButton(label="Clear", callback=view.clear)
        with_confirmation(view.button, on_cancel=cancelled)
        view.add_item(ActionRow(view.button, view.slow))
        return view

    async def test_a_no_while_a_click_runs_calls_on_cancel_after_it(self):
        view = self._panel()
        prompt = await self._prompt_for(view)
        slow = await self._hold_the_panel(view)
        no = self._answer()

        answering = asyncio.ensure_future(prompt.children[1].callback(no))
        await until(lambda: no.response.edit_message.await_count == 1)
        assert view.events == ["slow started"]
        view.release.set()
        await asyncio.gather(slow, answering)

        assert view.events == ["slow started", "slow ended", "cancel"]

    async def test_a_no_on_a_closed_panel_still_calls_on_cancel(self):
        view = self._panel()
        prompt = await self._prompt_for(view)
        view.stop()

        await prompt.children[1].callback(self._answer())

        assert view.events == ["cancel"]


# // ========================================( Labels shown on a click )======================================== // #


class TestWrapperLabelsAreChecked:
    """The loading label and the prompt's two labels show only on a click, so
    an 81-character one passed the send and Discord refused the click's edit
    or the prompt, which never showed."""

    @pytest.mark.parametrize(
        "wrap, where",
        [
            (lambda b, label: with_loading_state(b, loading_label=label), "loading_label"),
            (lambda b, label: with_confirmation(b, confirm_label=label), "confirm_label"),
            (lambda b, label: with_confirmation(b, cancel_label=label), "cancel_label"),
        ],
        ids=["loading", "confirm", "cancel"],
    )
    def test_a_label_past_the_cap_is_refused_when_applied(self, wrap, where):
        button = StatefulButton(label="Fire", callback=AsyncMock())
        with pytest.raises(ValueError, match=rf"{where} is 81 characters, over Discord's 80"):
            wrap(button, "x" * 81)

        wrap(StatefulButton(label="Fire", callback=AsyncMock()), "x" * 80)
