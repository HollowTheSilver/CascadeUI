"""Tests for WizardView / WizardLayoutView customization and parity."""

import asyncio
import functools
import logging
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest
from discord.ui import ActionRow, Container, TextDisplay
from helpers import make_interaction as _make_interaction
from helpers import snapshot_edits as _snapshot_edits
from helpers import until

from cascadeui import RenderOutcome, StatefulLayoutView, StatefulView, card
from cascadeui.components.base import StatefulButton
from cascadeui.state.singleton import get_store
from cascadeui.views.patterns import WizardLayoutView, WizardView
from cascadeui.views.patterns.types import WizardStep

# // ========================================( Button style validation )======================================== // #


class TestButtonStyleValidation:
    """Invalid wizard button styles raise at class definition time."""

    def test_invalid_wizard_style_raises_at_definition(self):
        with pytest.raises(TypeError, match="must be a discord.ButtonStyle"):

            class BadWizard(WizardLayoutView):
                back_button_style = "secondary"  # str, not enum

    def test_valid_wizard_style_accepted(self):
        class GoodWizard(WizardLayoutView):
            back_button_style = discord.ButtonStyle.danger
            next_button_style = discord.ButtonStyle.success
            finish_button_style = discord.ButtonStyle.primary

        assert GoodWizard.back_button_style is discord.ButtonStyle.danger


# // ========================================( Customization triples round-trip )======================================== // #


class TestAWizardButtonShowsItsEmojiAlone:
    """An empty label beside an emoji shows the emoji alone, as the pager's arrows do.

    ``""`` read as unset and drew the default word beside the emoji, so an
    emoji-only Back or Next could not be had. ``None`` keeps the word, as
    3.14.2 drew it.
    """

    @staticmethod
    def _wizard(cls, **attrs):
        async def builder():
            return [Container(TextDisplay("s"))]

        klass = type("_EmojiWizard", (cls,), {"__module__": __name__, **attrs})
        return klass(
            interaction=_make_interaction(),
            steps=[{"name": "A", "builder": builder}, {"name": "B", "builder": builder}],
        )

    @pytest.mark.parametrize("cls", [WizardView, WizardLayoutView], ids=["V1", "V2"])
    def test_an_empty_label_with_an_emoji_shows_the_emoji_alone(self, cls):
        view = self._wizard(
            cls,
            back_button_label="",
            back_button_emoji="\N{LEFTWARDS BLACK ARROW}",
            next_button_label="",
            next_button_emoji="\N{BLACK RIGHTWARDS ARROW}",
        )
        assert view._back_btn.label is None
        assert view._next_btn.label is None
        assert str(view._next_btn.emoji) == "\N{BLACK RIGHTWARDS ARROW}"

    @pytest.mark.parametrize("cls", [WizardView, WizardLayoutView], ids=["V1", "V2"])
    def test_no_label_with_an_emoji_keeps_the_word(self, cls):
        view = self._wizard(cls, next_button_emoji="\N{BLACK RIGHTWARDS ARROW}")
        assert view._next_btn.label == "Next"

    def test_an_empty_label_with_no_emoji_keeps_the_word(self):
        view = self._wizard(WizardLayoutView, next_button_label="")
        assert view._next_btn.label == "Next"

    def test_a_label_past_eighty_characters_is_refused_at_definition(self):
        """It reached Discord's limit only at the send, naming the button's path."""
        with pytest.raises(
            ValueError, match=r"next_button_label is 81 characters, over Discord's 80"
        ):
            type("_Long", (WizardLayoutView,), {"next_button_label": "x" * 81})

    def test_a_label_past_eighty_characters_is_refused_per_instance(self):
        view = self._wizard(WizardLayoutView)
        with pytest.raises(ValueError, match=r"back_button_label is 81 characters"):
            view.set_class_attribute("back_button_label", "x" * 81)


class TestWizardLayoutViewCustomization:
    """Custom labels and styles apply to generated wizard navigation buttons."""

    async def test_back_button_label_override(self):
        async def builder():
            return [Container(TextDisplay("s"))]

        class CustomWizard(WizardLayoutView):
            back_button_label = "Previous"
            next_button_label = "Continue"
            finish_button_label = "Create"

        view = CustomWizard(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": builder},
                {"name": "B", "builder": builder},
            ],
        )

        assert view._back_btn.label == "Previous"
        assert view._next_btn.label == "Continue"

    async def test_finish_label_on_single_step(self):
        async def builder():
            return [Container(TextDisplay("s"))]

        class CustomWizard(WizardLayoutView):
            finish_button_label = "Create Character"

        view = CustomWizard(
            interaction=_make_interaction(),
            steps=[{"name": "Only", "builder": builder}],
        )

        assert view._next_btn.label == "Create Character"
        assert view._next_btn.style is discord.ButtonStyle.success  # default finish_button_style

    async def test_step_indicator_label_callable(self):
        async def builder():
            return [Container(TextDisplay("s"))]

        class CustomWizard(WizardLayoutView):
            step_indicator_label = staticmethod(lambda current, total: f"{current} of {total}")

        view = CustomWizard(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": builder},
                {"name": "B", "builder": builder},
                {"name": "C", "builder": builder},
            ],
        )

        assert view._step_indicator.label == "1 of 3"


# // ========================================( on_finish method hook grammar )======================================== // #


class TestOnFinishMethodHook:
    """on_finish method override fires when reaching the last step."""

    async def test_on_finish_method_override_fires(self):
        async def builder():
            return [Container(TextDisplay("s"))]

        calls = []

        class FinishWizard(WizardLayoutView):
            async def on_finish(self, interaction):
                calls.append(interaction)
                if not interaction.response.is_done():
                    await interaction.response.defer()

        view = FinishWizard(
            interaction=_make_interaction(),
            steps=[{"name": "Only", "builder": builder}],
        )

        nav = _make_interaction()
        await view._go_next(nav)

        assert len(calls) == 1
        assert calls[0] is nav

    async def test_on_finish_kwarg_no_longer_accepted(self):
        """``on_finish=`` is not a supported WizardView kwarg; overriding ``on_finish()`` is the extension path."""

        async def builder():
            return [Container(TextDisplay("s"))]

        with pytest.raises(TypeError):
            WizardLayoutView(
                interaction=_make_interaction(),
                steps=[{"name": "Only", "builder": builder}],
                on_finish=lambda i: None,
            )


# // ========================================( V2 button-mutation parity )======================================== // #


class TestWizardBackButtonDerivation:
    """The back button's disabled state derives from _current_step in the
    builder, so a rebuild off a non-first step leaves Back enabled instead of
    reverting to the first-step default.
    """

    async def test_back_derives_disabled_from_current_step(self):
        async def _b():
            return discord.ui.TextDisplay("step")

        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": _b},
                {"name": "B", "builder": _b},
                {"name": "C", "builder": _b},
            ],
        )
        assert view._back_btn.disabled is True  # step 0: nowhere to go back

        view._current_step = 1
        view._build_nav_buttons()
        assert view._back_btn.disabled is False

    def test_v1_back_derives_disabled_from_current_step(self):
        """V1 WizardView's builder derives the back button's disabled state from
        _current_step, mirroring the V2 fix on its own independent builder.
        """
        builder = lambda: None
        view = WizardView(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": builder},
                {"name": "B", "builder": builder},
                {"name": "C", "builder": builder},
            ],
        )
        assert view._back_btn.disabled is True  # step 0: nowhere to go back

        view._current_step = 1
        view.clear_items()
        view._build_nav_buttons()
        assert view._back_btn.disabled is False


class TestWizardLayoutViewButtonIdentity:
    """V2 variant must mutate nav buttons in place, not rebuild them."""

    async def test_button_identity_stable_across_refresh(self):
        async def builder():
            return [Container(TextDisplay("content"))]

        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": builder},
                {"name": "B", "builder": builder},
                {"name": "C", "builder": builder},
            ],
        )

        back_id = id(view._back_btn)
        next_id = id(view._next_btn)
        indicator_id = id(view._step_indicator)
        nav_row_id = id(view._nav_row)

        # Drive a refresh; edit is a no-op when _message is unset but the
        # button-mutation path runs unconditionally before refresh().
        view._message = None

        try:
            await view._refresh_wizard()
        except AttributeError:
            # refresh() short-circuits when _message is None; that's fine.
            pass

        assert id(view._back_btn) == back_id
        assert id(view._next_btn) == next_id
        assert id(view._step_indicator) == indicator_id
        assert id(view._nav_row) == nav_row_id


class TestWizardNavClicksAreBoundToTheirStep:
    """A Back or Next click acts only on the step it was drawn for.

    A client sends the custom_id it rendered, and a second click queued
    behind the first reached the same button after the first had moved the
    wizard on, so a double-click on Next skipped a step and its validator.
    """

    def _wizard(self, cls=WizardLayoutView, validator=None):
        async def builder():
            return [Container(TextDisplay("s"))]

        steps = [{"name": f"S{i}", "builder": builder} for i in range(3)]
        if validator is not None:
            steps[0]["validator"] = validator
        view = cls(interaction=_make_interaction(), steps=steps)

        async def render(**kwargs):
            view._sync_wizard_nav()

        view._refresh_wizard = render
        return view

    def _click(self, button):
        interaction = _make_interaction()
        interaction.data = {"custom_id": button.custom_id}
        return interaction

    @pytest.mark.parametrize("cls", [WizardLayoutView, WizardView])
    async def test_a_second_next_queued_behind_the_first_is_ignored(self, cls):
        view = self._wizard(cls)
        first, second = self._click(view._next_btn), self._click(view._next_btn)

        await view._next_btn.original_callback(first)
        await view._next_btn.original_callback(second)

        assert view.current_step == 1
        await view._next_btn.original_callback(self._click(view._next_btn))
        assert view.current_step == 2

    async def test_a_second_back_queued_behind_the_first_is_ignored(self):
        view = self._wizard()
        view._current_step = 2
        view._sync_wizard_nav()
        first, second = self._click(view._back_btn), self._click(view._back_btn)

        await view._back_btn.original_callback(first)
        await view._back_btn.original_callback(second)

        assert view.current_step == 1

    async def test_the_validator_runs_once_for_a_double_click(self):
        calls = []

        def validator():
            calls.append(1)
            return True

        view = self._wizard(validator=validator)
        first, second = self._click(view._next_btn), self._click(view._next_btn)

        await view._next_btn.original_callback(first)
        await view._next_btn.original_callback(second)

        assert calls == [1]

    @pytest.mark.parametrize("cls", [WizardLayoutView, WizardView])
    async def test_a_click_drawn_for_another_step_is_logged_and_not_recorded(self, cls, caplog):
        """The guard dropped the click without a log line, and the store
        recorded it as a Next press that never ran."""
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        view = self._wizard(cls)
        recorded = []

        async def hook(action, state):
            recorded.append(action["payload"]["component_id"])

        first, second = self._click(view._next_btn), self._click(view._next_btn)
        view.state_store.on("COMPONENT_INTERACTION", hook)
        try:
            await view._next_btn.callback(first)
            await view._next_btn.callback(second)
        finally:
            view.state_store.off("COMPONENT_INTERACTION", hook)

        assert view.current_step == 1
        assert recorded == [first.data["custom_id"]]
        assert any(
            "drawn for another step" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )

    def _gated(self, cls, gated_step, shown):
        """A three-step wizard whose step ``gated_step`` shows while ``shown[0]``."""

        async def builder():
            return [Container(TextDisplay("s"))]

        steps = [{"name": f"S{i}", "builder": builder} for i in range(3)]
        steps[gated_step]["condition"] = lambda view: shown[0]
        view = cls(interaction=_make_interaction(), steps=steps)
        finished = []

        async def on_finish(interaction):
            finished.append(interaction)

        async def render(**kwargs):
            view._sync_wizard_nav()

        view.on_finish = on_finish
        view._refresh_wizard = render
        return view, finished

    async def _press(self, view, button, caplog):
        recorded = []

        async def hook(action, state):
            recorded.append(action["payload"]["component_id"])

        caplog.set_level(logging.DEBUG, logger="cascadeui")
        view.state_store.on("COMPONENT_INTERACTION", hook)
        try:
            await button.callback(self._click(button))
        finally:
            view.state_store.off("COMPONENT_INTERACTION", hook)
        return recorded

    @pytest.mark.parametrize("cls", [WizardLayoutView, WizardView])
    async def test_a_next_that_would_now_finish_is_redrawn_not_run(self, cls, caplog):
        """The forward button kept one id whatever it did, so a Next drawn
        while a later step showed ran on_finish once that step hid."""
        shown = [True]
        view, finished = self._gated(cls, 2, shown)
        view._current_step = 1
        view._sync_wizard_nav()
        assert view._next_btn.label == "Next"
        shown[0] = False

        recorded = await self._press(view, view._next_btn, caplog)

        assert finished == []
        assert view.current_step == 1
        assert recorded == []
        assert view._next_btn.label == "Finish"
        assert view._next_btn.custom_id == "wizard_finish:1"
        assert any("drawn as next, now finish" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize("cls", [WizardLayoutView, WizardView])
    async def test_a_finish_that_would_now_go_on_is_redrawn_not_run(self, cls, caplog):
        shown = [False]
        view, finished = self._gated(cls, 2, shown)
        view._current_step = 1
        view._sync_wizard_nav()
        assert view._next_btn.label == "Finish"
        shown[0] = True

        recorded = await self._press(view, view._next_btn, caplog)

        assert finished == []
        assert view.current_step == 1
        assert recorded == []
        assert view._next_btn.label == "Next"
        assert view._next_btn.custom_id == "wizard_next:1"

    @pytest.mark.parametrize("cls", [WizardLayoutView, WizardView])
    async def test_a_back_with_nowhere_to_go_is_redrawn_disabled(self, cls, caplog):
        """It returned with nothing logged, recorded as a press, and the
        screen kept an enabled Back that did nothing."""
        shown = [True]
        view, _ = self._gated(cls, 0, shown)
        view._current_step = 1
        view._sync_wizard_nav()
        assert view._back_btn.disabled is False
        shown[0] = False

        recorded = await self._press(view, view._back_btn, caplog)

        assert view.current_step == 1
        assert recorded == []
        assert view._back_btn.disabled is True
        assert any("no earlier step to go back to" in r.getMessage() for r in caplog.records)

    async def test_another_users_next_does_not_skip_a_step_while_its_builder_awaits(self):
        """Unserialized clicks: a second Next, from another user, arrived
        while the first click's step builder awaited. The guard compared the
        click with the Next button's id, which that render only updates once
        the builder returns, so the second click passed, skipped a step, and
        ran its validator on inputs the user never saw. The second click comes
        from another user because one user's repeat is dropped earlier, as a
        double-click, and would never reach the step guard."""
        building, release = asyncio.Event(), asyncio.Event()
        validated = []

        def builder(n):
            async def build():
                if n == 1 and not release.is_set():
                    building.set()
                    await release.wait()
                return [Container(TextDisplay(f"Step {n} body"))]

            return build

        def validator(n):
            def check():
                validated.append(n)
                return True, None

            return check

        class _Wizard(WizardLayoutView):
            serialize_interactions = False
            owner_only = False

        view = _Wizard(
            interaction=_make_interaction(),
            steps=[
                {"name": str(n), "builder": builder(n), "validator": validator(n)} for n in range(3)
            ],
        )
        await view.send()

        def click(user_id):
            interaction = _make_interaction(user_id=user_id)
            interaction.data = {"custom_id": "wizard_next:0"}
            return interaction

        first = asyncio.create_task(view._scheduled_task(view._next_btn, click(100)))
        await asyncio.wait_for(building.wait(), 2)
        second = asyncio.create_task(view._scheduled_task(view._next_btn, click(101)))
        for _ in range(30):
            await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), 3)

        assert validated == [0]
        assert view.current_step == 1

    async def test_go_next_called_from_another_button_still_advances(self):
        view = self._wizard()
        interaction = _make_interaction()
        interaction.data = {"custom_id": "continue"}

        await view._go_next(interaction)

        assert view.current_step == 1


class TestWizardViewExtraItems:
    """The V1 wizard takes ``build_extra_items()`` as every other pattern
    does; it had no such hook."""

    @staticmethod
    def _wizard(auto_exit=False):
        class _WithHelp(WizardView):
            auto_exit_button = auto_exit

            def build_extra_items(self):
                self.add_item(
                    StatefulButton(label="Help", custom_id="help", row=3, callback=AsyncMock())
                )

        view = _WithHelp(
            interaction=_make_interaction(),
            steps=[{"name": n, "builder": lambda n=n: discord.Embed(title=n)} for n in "AB"],
        )

        async def render(**kwargs):
            view._sync_wizard_nav()

        view._refresh_wizard = render
        return view

    async def test_an_extra_control_stays_through_a_step_change(self):
        view = self._wizard()
        click = _make_interaction()
        click.data = {"custom_id": view._nav_id("next")}

        await view._next_btn.original_callback(click)

        assert view.current_step == 1
        assert "help" in [getattr(item, "custom_id", None) for item in view.children]

    async def test_the_auto_exit_button_follows_the_extras(self):
        view = self._wizard(auto_exit=True)

        ids = [getattr(item, "custom_id", None) for item in view.children]

        assert ids.index("help") < ids.index("wizard_exit")


class TestAWizardLeftOnAnOlderStepIsRedrawn:
    """A late edit can leave the message on a step the wizard has left. Its
    controls carry that step's ids, which the view no longer has, so each
    click was only acknowledged and the wizard stayed stuck on screen."""

    @staticmethod
    def _wizard(cls):
        if cls is WizardView:
            steps = [{"name": n, "builder": lambda n=n: discord.Embed(title=n)} for n in "AB"]
        else:
            steps = [{"name": n, "builder": lambda n=n: [Container(TextDisplay(n))]} for n in "AB"]

        class _Wizard(cls):
            auto_defer_delay = 0.05

        return _Wizard, steps

    @staticmethod
    def _shown(message_id, custom_id):
        """The click's message as Discord holds it, with one button carrying ``custom_id``."""
        from discord.components import _component_factory

        row = {
            "type": 1,
            "components": [{"type": 2, "style": 1, "custom_id": custom_id, "label": "Next"}],
        }
        return MagicMock(id=message_id, components=[_component_factory(row)])

    async def _moved_on(self, cls):
        """A sent wizard that has moved to its second step, registered as discord.py would."""
        wizard, steps = self._wizard(cls)
        bot = discord.Client(intents=discord.Intents.none())
        interaction = _make_interaction()
        interaction.client = bot
        view = wizard(interaction=interaction, steps=steps)
        await view.send()
        store = bot._connection._view_store
        store.add_view(view, view.message.id)
        before = view._nav_id("next")
        click = _make_interaction()
        click.data = {"custom_id": before}
        await view._next_btn.original_callback(click)
        assert view.current_step == 1
        store.add_view(view, view.message.id)
        assert (discord.ComponentType.button.value, before) not in store._views[view.message.id]
        return view, store, before

    @pytest.mark.parametrize("cls", [WizardLayoutView, WizardView], ids=["V2", "V1"])
    async def test_a_click_on_the_step_still_on_screen_redraws_the_current_step(self, cls):
        view, store, before = await self._moved_on(cls)
        click = _make_interaction(message=self._shown(view.message.id, before))
        edits = view.message.edit.await_count

        store.dispatch_view(discord.ComponentType.button.value, before, click)
        await until(lambda: view.message.edit.await_count > edits, timeout=2)

        assert click.response.defer.await_count == 1
        assert view.current_step == 1
        sent = view.message.edit.call_args.kwargs
        assert sent["view"] is view
        if cls is WizardView:
            assert sent["embed"].title == "B"

    @pytest.mark.parametrize("cls", [WizardLayoutView, WizardView], ids=["V2", "V1"])
    async def test_a_click_from_a_screen_already_on_the_current_step_sends_no_edit(self, cls):
        view, store, before = await self._moved_on(cls)
        click = _make_interaction(message=self._shown(view.message.id, view._nav_id("next")))
        edits = view.message.edit.await_count

        store.dispatch_view(discord.ComponentType.button.value, before, click)
        await until(lambda: click.response.defer.await_count, timeout=2)
        await asyncio.sleep(view.auto_defer_delay * 2)

        assert view.message.edit.await_count == edits
        assert view.current_step == 1


# // ========================================( Navigation hooks )======================================== // #


class TestWizardDoubleFinish:
    """A second Finish sent while the first runs does not run ``on_finish`` again.

    The step-stamped ids cannot catch it: both clicks come from the last
    step, so they carry the same id. An ``on_finish`` that leaves the view
    open (a refusal, or a result shown in place) ran once per click. The view
    drops one user's double-click on its own, so the tests of the wizard's
    hold send the two clicks from two users.
    """

    def _wizard(self, cls, *, serialize=True, validator=None, owner_only=True):
        calls = []
        owner_only_ = owner_only

        class _Wizard(cls):
            serialize_interactions = serialize
            owner_only = owner_only_

            async def on_finish(self, interaction):
                calls.append(interaction)
                # Stays open, and yields so a second click can arrive while
                # this one is still being handled.
                await asyncio.sleep(0)
                await asyncio.sleep(0)

        async def builder():
            return [Container(TextDisplay("s"))]

        step = {"name": "Only", "builder": builder}
        if validator is not None:
            step["validator"] = validator
        view = _Wizard(interaction=_make_interaction(), steps=[step])

        async def render(**kwargs):
            view._sync_wizard_nav()

        view._refresh_wizard = render
        return view, calls

    @pytest.mark.parametrize("cls", [WizardLayoutView, WizardView])
    async def test_two_finishes_at_once_run_on_finish_once(self, cls, caplog):
        """Two users: the view drops only one user's double-click, so the
        wizard's own hold is what keeps the second Finish out."""
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        view, calls = self._wizard(cls, owner_only=False)
        finish = view._next_btn

        await asyncio.gather(
            view._scheduled_task(finish, _make_interaction(user_id=100)),
            view._scheduled_task(finish, _make_interaction(user_id=101)),
        )

        assert len(calls) == 1
        assert any(
            "Dropped a click" in r.getMessage() and "a second Finish" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )

    async def test_the_dropped_finish_is_answered_without_auto_defer(self):
        # No callback of the user's ran for it, so nothing else could answer it.
        view, calls = self._wizard(WizardLayoutView, owner_only=False)
        view.auto_defer = False
        first, second = _make_interaction(user_id=100), _make_interaction(user_id=101)

        await asyncio.gather(
            view._scheduled_task(view._next_btn, first),
            view._scheduled_task(view._next_btn, second),
        )

        assert len(calls) == 1
        second.response.defer.assert_awaited()

    async def test_a_click_sent_after_the_result_runs_again(self):
        view, calls = self._wizard(WizardLayoutView)
        finish = view._next_btn
        await view._scheduled_task(finish, _make_interaction())

        await view._scheduled_task(finish, _make_interaction())

        assert len(calls) == 2

    async def test_a_finish_called_from_code_after_a_click_still_runs(self):
        """The click's number ends with the click, so later code is not taken
        for part of it."""
        view, calls = self._wizard(WizardLayoutView)
        await view._scheduled_task(view._next_btn, _make_interaction())

        await view._go_next(_make_interaction())

        assert len(calls) == 2

    async def test_a_next_that_finishes_runs_on_finish_once_for_two_clicks_at_once(self):
        """A Next whose validator hid every later step finished the wizard
        without the Finish hold, so the second click, now a Finish, ran
        on_finish again."""
        skipped = {}
        calls = []

        async def choose_express():
            await asyncio.sleep(0)
            skipped["details"] = True
            return True, None

        class _Wizard(WizardLayoutView):
            owner_only = False

            async def on_finish(self, interaction):
                calls.append(interaction)
                await asyncio.sleep(0)

        async def builder():
            return [Container(TextDisplay("s"))]

        view = _Wizard(
            interaction=_make_interaction(),
            steps=[
                {"name": "Plan", "builder": builder, "validator": choose_express},
                {"name": "Details", "builder": builder, "condition": lambda v: not skipped},
            ],
        )

        async def render(**kwargs):
            view._sync_wizard_nav()

        view._refresh_wizard = render
        next_button = view._next_btn

        await asyncio.gather(
            view._scheduled_task(next_button, _make_interaction(user_id=100)),
            view._scheduled_task(next_button, _make_interaction(user_id=101)),
        )

        assert len(calls) == 1

    async def test_unserialized_clicks_run_on_finish_once(self):
        """Without the lock the two run side by side instead of queueing."""
        view, calls = self._wizard(WizardLayoutView, serialize=False, owner_only=False)
        finish = view._next_btn

        await asyncio.gather(
            view._scheduled_task(finish, _make_interaction(user_id=100)),
            view._scheduled_task(finish, _make_interaction(user_id=101)),
        )

        assert len(calls) == 1

    async def test_unserialized_clicks_with_an_async_validator_run_on_finish_once(self):
        """The mark was taken after the validator's await, so a second
        Finish arriving while it ran passed the guard."""

        async def slow_valid():
            await asyncio.sleep(0)
            return True, None

        view, calls = self._wizard(
            WizardLayoutView, serialize=False, validator=slow_valid, owner_only=False
        )
        finish = view._next_btn

        await asyncio.gather(
            view._scheduled_task(finish, _make_interaction(user_id=100)),
            view._scheduled_task(finish, _make_interaction(user_id=101)),
        )

        assert len(calls) == 1

    async def test_a_finish_queued_after_a_fixing_click_runs(self):
        """A refused Finish is not a result the next one repeats: a class was
        picked while the first check ran, and the Finish after it was dropped
        as a double-click."""
        chosen = {}

        async def needs_a_class():
            await asyncio.sleep(0)
            return (True, None) if chosen else (False, "Pick a class.")

        view, calls = self._wizard(WizardLayoutView, validator=needs_a_class)

        async def pick(interaction):
            chosen["class"] = "Warrior"

        picker = StatefulButton(label="Warrior", callback=pick)
        view.add_item(ActionRow(picker))
        finish = view._next_btn

        await asyncio.gather(
            view._scheduled_task(finish, _make_interaction()),
            view._scheduled_task(picker, _make_interaction()),
            view._scheduled_task(finish, _make_interaction()),
        )

        assert len(calls) == 1

    async def test_a_finish_after_a_failed_validation_runs(self):
        answers = [(False, "Pick a class."), (True, None)]

        async def validator():
            return answers.pop(0)

        view, calls = self._wizard(WizardLayoutView, validator=validator)
        finish = view._next_btn
        await view._scheduled_task(finish, _make_interaction())

        await view._scheduled_task(finish, _make_interaction())

        assert len(calls) == 1

    async def test_two_refused_finishes_at_once_report_the_error_once(self):
        async def needs_a_class():
            await asyncio.sleep(0)
            return False, "Pick a class."

        view, _ = self._wizard(WizardLayoutView, validator=needs_a_class, owner_only=False)
        reported = []

        async def on_validation_failed(step_index, error, interaction=None):
            reported.append(error)

        view.on_validation_failed = on_validation_failed
        finish = view._next_btn

        await asyncio.gather(
            view._scheduled_task(finish, _make_interaction(user_id=100)),
            view._scheduled_task(finish, _make_interaction(user_id=101)),
        )

        assert reported == ["Pick a class."]

    async def test_a_refused_call_from_code_beside_a_click_leaves_finish_working(self):
        """Each put back the mark it found, and the call from code found the
        click's hold: every Finish after that was dropped for good."""
        chosen = {}

        async def needs_a_class():
            await asyncio.sleep(0.01)
            return (True, None) if chosen else (False, "Pick a class.")

        view, calls = self._wizard(WizardLayoutView, validator=needs_a_class)
        view.on_validation_failed = AsyncMock()
        clicked = asyncio.create_task(view._scheduled_task(view._next_btn, _make_interaction()))
        await asyncio.sleep(0)
        from_code = asyncio.create_task(view._go_next(_make_interaction()))
        await asyncio.gather(clicked, from_code)
        chosen["class"] = "Warrior"

        await view._scheduled_task(view._next_btn, _make_interaction())

        assert len(calls) == 1


class TestWizardNavigationHooks:
    """on_step_entered / on_step_exited / on_validation_failed fire at the expected points."""

    def _make_steps(self, count=3):
        async def builder():
            return [Container(TextDisplay("s"))]

        return [{"name": f"S{i}", "builder": builder} for i in range(count)]

    async def test_on_step_entered_fires_on_forward_nav(self):
        entered = []

        class TrackedWizard(WizardLayoutView):
            async def on_step_entered(self, step_index):
                entered.append(step_index)

        view = TrackedWizard(interaction=_make_interaction(), steps=self._make_steps(3))
        view._refresh_wizard = AsyncMock()  # stub out message.edit path

        await view._go_next(_make_interaction())

        assert entered == [1]
        assert view._current_step == 1

    async def test_on_step_entered_fires_on_back_nav(self):
        entered = []

        class TrackedWizard(WizardLayoutView):
            async def on_step_entered(self, step_index):
                entered.append(step_index)

        view = TrackedWizard(interaction=_make_interaction(), steps=self._make_steps(3))
        view._refresh_wizard = AsyncMock()
        view._current_step = 2  # start advanced so Back has somewhere to go

        await view._go_back(_make_interaction())

        assert entered == [1]
        assert view._current_step == 1

    async def test_on_step_exited_reports_old_index_on_forward(self):
        """on_step_exited fires with the step being LEFT (pre-increment)."""
        exited = []

        class TrackedWizard(WizardLayoutView):
            async def on_step_exited(self, step_index):
                exited.append(step_index)

        view = TrackedWizard(interaction=_make_interaction(), steps=self._make_steps(3))
        view._refresh_wizard = AsyncMock()

        await view._go_next(_make_interaction())

        assert exited == [0]

    async def test_on_step_exited_reports_old_index_on_back(self):
        exited = []

        class TrackedWizard(WizardLayoutView):
            async def on_step_exited(self, step_index):
                exited.append(step_index)

        view = TrackedWizard(interaction=_make_interaction(), steps=self._make_steps(3))
        view._refresh_wizard = AsyncMock()
        view._current_step = 2

        await view._go_back(_make_interaction())

        assert exited == [2]

    async def test_exit_before_enter_ordering(self):
        """on_step_exited(old) must fire before on_step_entered(new)."""
        order = []

        class TrackedWizard(WizardLayoutView):
            async def on_step_exited(self, step_index):
                order.append(("exit", step_index))

            async def on_step_entered(self, step_index):
                order.append(("enter", step_index))

        view = TrackedWizard(interaction=_make_interaction(), steps=self._make_steps(3))
        view._refresh_wizard = AsyncMock()

        await view._go_next(_make_interaction())

        assert order == [("exit", 0), ("enter", 1)]

    async def test_on_validation_failed_fires_when_validator_rejects(self):
        async def builder():
            return [Container(TextDisplay("s"))]

        failed = []

        class ValidatedWizard(WizardLayoutView):
            async def on_validation_failed(self, step_index, error, interaction=None):
                failed.append((step_index, error))

        async def bad_validator():
            return (False, "nope")

        view = ValidatedWizard(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": builder, "validator": bad_validator},
                {"name": "B", "builder": builder},
            ],
        )
        view._refresh_wizard = AsyncMock()

        await view._go_next(_make_interaction())

        # Failed at step 0 -- view should NOT advance
        assert failed == [(0, "nope")]
        assert view._current_step == 0

    async def test_on_validation_failed_does_not_fire_on_pass(self):
        async def builder():
            return [Container(TextDisplay("s"))]

        failed = []

        class ValidatedWizard(WizardLayoutView):
            async def on_validation_failed(self, step_index, error, interaction=None):
                failed.append((step_index, error))

        async def good_validator():
            return (True, "")

        view = ValidatedWizard(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": builder, "validator": good_validator},
                {"name": "B", "builder": builder},
            ],
        )
        view._refresh_wizard = AsyncMock()

        await view._go_next(_make_interaction())

        assert failed == []
        assert view._current_step == 1


# // ========================================( Conditional steps )======================================== // #


class TestConditionAritySteps:
    """A condition the visibility check cannot call is refused at declaration.

    ``_is_step_visible`` runs ``condition(view)`` inside a ``try`` whose
    ``except Exception`` treats a raising predicate as visible, so an arity
    mismatch does not surface as an error at all: the step the predicate
    meant to hide renders, with a warning as the only trace. Both
    declaration forms are checked, because a raw dict never passes through
    ``WizardStep`` and neither form is the lenient one.
    """

    @staticmethod
    def _builder():
        async def builder():
            return [Container(TextDisplay("s"))]

        return builder

    def test_zero_arg_condition_refused_in_a_raw_dict(self):
        with pytest.raises(TypeError, match=r"cannot be called with \(view\)"):
            WizardLayoutView(
                steps=[{"name": "A", "builder": self._builder(), "condition": lambda: False}],
                user_id=1,
                guild_id=2,
            )

    def test_zero_arg_condition_refused_in_a_wizard_step(self):
        with pytest.raises(TypeError, match=r"cannot be called with \(view\)"):
            WizardStep(name="A", builder=self._builder(), condition=lambda: False)

    def test_the_refusal_names_the_step_and_the_fix(self):
        with pytest.raises(TypeError) as caught:
            WizardStep(name="Payment", builder=self._builder(), condition=lambda: False)
        message = str(caught.value)
        assert "Payment" in message
        assert "condition" in message
        assert "Fix:" in message

    def test_a_condition_taking_the_view_is_accepted(self):
        """The guard must not cost the shape the contract asks for."""
        view = WizardLayoutView(
            steps=[{"name": "A", "builder": self._builder(), "condition": lambda v: False}],
            user_id=1,
            guild_id=2,
        )
        assert view._visible_step_indices() == []
        view.stop()

    def test_a_defaulted_second_parameter_is_accepted(self):
        """One declared positional is the requirement, not exactly one."""

        def condition(view, extra=None):
            return True

        WizardStep(name="A", builder=self._builder(), condition=condition)


class TestBuilderAndValidatorArity:
    """A step builder or validator the wizard cannot call is refused when declared.

    Both are called with no arguments: the builder when its step is drawn,
    the validator when Next is pressed. A wrong one on a later step raised
    a bare ``TypeError`` naming a lambda partway through a user's run.
    """

    @pytest.mark.parametrize(
        "key, refusal",
        [
            ("validator", r"WizardStep\.validator wrong cannot be called with no arguments"),
            ("condition", r"WizardStep\.condition wrong_condition cannot be called with \(view\)"),
        ],
    )
    def test_a_staticmethod_read_inside_the_class_body_is_checked(self, key, refusal):
        """A step list declared in a class body reads its staticmethods as the
        descriptors, whose signature could not be read, so every one passed.
        A zero-argument condition was then treated as visible on each render."""
        with pytest.raises(TypeError, match=refusal):

            class _Setup(WizardLayoutView):
                @staticmethod
                def intro():
                    return [TextDisplay("intro")]

                @staticmethod
                def wrong(value):
                    return True

                @staticmethod
                def wrong_condition():
                    return False

                STEPS = [
                    WizardStep(
                        "Intro",
                        builder=intro,
                        **{key: wrong if key == "validator" else wrong_condition},
                    )
                ]

    @staticmethod
    def _builder():
        async def builder():
            return [Container(TextDisplay("s"))]

        return builder

    @pytest.mark.parametrize("cls", [WizardLayoutView, WizardView])
    @pytest.mark.parametrize("key", ["builder", "validator"])
    def test_a_dict_step_on_a_later_step_is_refused_at_construction(self, cls, key):
        later = {"name": "B", "builder": self._builder(), key: lambda answers: True}
        with pytest.raises(
            TypeError, match=rf"{cls.__name__} steps\[1\]\.{key} .* cannot be called with no"
        ):
            cls(steps=[{"name": "A", "builder": self._builder()}, later], user_id=1)

    @pytest.mark.parametrize("key", ["builder", "validator"])
    def test_a_wizard_step_is_refused_naming_the_step_and_the_fix(self, key):
        fields = {"builder": self._builder(), key: lambda answers: True}
        with pytest.raises(TypeError) as caught:
            WizardStep(name="Payment", **fields)
        message = str(caught.value)
        assert f"WizardStep.{key} <lambda>(answers) cannot be called with no arguments" in message
        assert "step name='Payment'" in message
        assert "Fix:" in message

    def test_the_shapes_the_wizard_can_call_are_accepted(self):
        """The guard must not cost the shapes the contract allows: a bound
        method, a partial binding the argument, an async builder, a
        defaulted parameter."""

        class Steps:
            def build(self):
                return []

            def check(self, answers=None):
                return True

        steps = Steps()
        view = WizardLayoutView(
            steps=[
                {"name": "A", "builder": steps.build, "validator": steps.check},
                {"name": "B", "builder": functools.partial(lambda n: [], 2)},
                WizardStep(name="C", builder=self._builder(), validator=lambda: (True, None)),
            ],
            user_id=1,
        )
        assert view.step_count == 3
        view.stop()

    def test_an_unbound_method_is_refused(self):
        """The method read off the class needs ``self``, which the wizard
        never passes; the bound method read off an instance works."""

        class Steps:
            def build(self):
                return []

        with pytest.raises(TypeError, match=r"build\(self\) cannot be called with no"):
            WizardStep(name="A", builder=Steps.build)


class TestConditionalSteps:
    """Steps with a ``condition`` callable are skipped when the predicate is False."""

    def _make_builder(self):
        async def builder():
            return [Container(TextDisplay("s"))]

        return builder

    async def test_invisible_step_skipped_on_next(self):
        """Next from step 0 jumps over an invisible step 1 to step 2."""
        builder = self._make_builder()
        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": builder},
                {"name": "B", "builder": builder, "condition": lambda view: False},
                {"name": "C", "builder": builder},
            ],
        )
        view._refresh_wizard = AsyncMock()

        await view._go_next(_make_interaction())

        assert view._current_step == 2  # skipped step 1

    async def test_invisible_step_skipped_on_back(self):
        """Back from step 2 jumps over an invisible step 1 to step 0."""
        builder = self._make_builder()
        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": builder},
                {"name": "B", "builder": builder, "condition": lambda view: False},
                {"name": "C", "builder": builder},
            ],
        )
        view._refresh_wizard = AsyncMock()
        view._current_step = 2

        await view._go_back(_make_interaction())

        assert view._current_step == 0

    async def test_no_visible_steps_ahead_triggers_finish(self):
        """Next fires on_finish when every remaining step is invisible."""
        builder = self._make_builder()
        finished = []

        class FinishWizard(WizardLayoutView):
            async def on_finish(self, interaction):
                finished.append(interaction)

        view = FinishWizard(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": builder},
                {"name": "B", "builder": builder, "condition": lambda view: False},
                {"name": "C", "builder": builder, "condition": lambda view: False},
            ],
        )
        view._refresh_wizard = AsyncMock()

        await view._go_next(_make_interaction())

        assert len(finished) == 1
        assert view._current_step == 0  # did not advance -- no visible step ahead

    async def test_step_indicator_counts_visible_only(self):
        """Indicator shows '1/2' when 3 steps exist but only 2 are visible."""
        builder = self._make_builder()
        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": builder},
                {"name": "B", "builder": builder, "condition": lambda view: False},
                {"name": "C", "builder": builder},
            ],
        )

        assert view._step_indicator.label == "Step 1/2"

    async def test_condition_exception_treats_as_visible(self):
        """A condition that raises is treated as visible (safe fallback)."""
        builder = self._make_builder()

        def boom(view):
            raise RuntimeError("bad predicate")

        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": builder},
                {"name": "B", "builder": builder, "condition": boom},
                {"name": "C", "builder": builder},
            ],
        )
        view._refresh_wizard = AsyncMock()

        await view._go_next(_make_interaction())

        # Raised -> visible, so step 1 is entered, not skipped.
        assert view._current_step == 1


# // ========================================( Progress header (V2) )======================================== // #


class TestProgressHeader:
    """V2 WizardLayoutView renders a progress bar above step content by default."""

    async def test_progress_header_rendered_by_default(self):
        async def builder():
            return [Container(TextDisplay("s"))]

        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": builder},
                {"name": "B", "builder": builder},
                {"name": "C", "builder": builder},
            ],
        )
        await view._rebuild_step_content()

        # First top-level child should be the progress Container.
        top_level = list(view.children)
        assert any(isinstance(c, Container) for c in top_level)

    async def test_progress_header_hidden_when_one_visible_step(self):
        """Header auto-hides when only a single step is visible."""

        async def builder():
            return [Container(TextDisplay("only"))]

        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[{"name": "Only", "builder": builder}],
        )
        await view._rebuild_step_content()

        # Exactly one Container (from the step builder) -- no progress header.
        containers = [c for c in view.children if isinstance(c, Container)]
        assert len(containers) == 1
        assert "only" in containers[0].children[0].content

    async def test_progress_header_disabled_by_show_progress_bar(self):
        async def builder():
            return [Container(TextDisplay("s"))]

        class PlainWizard(WizardLayoutView):
            show_progress_bar = False

        view = PlainWizard(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": builder},
                {"name": "B", "builder": builder},
            ],
        )
        await view._rebuild_step_content()

        # Only the builder's Container should be present, no header.
        containers = [c for c in view.children if isinstance(c, Container)]
        assert len(containers) == 1

    async def test_progress_header_override_returns_none(self):
        """Returning None from build_progress_header suppresses the header."""

        async def builder():
            return [Container(TextDisplay("s"))]

        class NoHeaderWizard(WizardLayoutView):
            def build_progress_header(self, visible_indices):
                return None

        view = NoHeaderWizard(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": builder},
                {"name": "B", "builder": builder},
            ],
        )
        await view._rebuild_step_content()

        containers = [c for c in view.children if isinstance(c, Container)]
        assert len(containers) == 1  # builder's container only

    async def test_progress_header_reflects_current_position(self):
        """Header text updates to reflect current step position after nav."""

        async def builder():
            return [Container(TextDisplay("s"))]

        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": builder},
                {"name": "B", "builder": builder},
                {"name": "C", "builder": builder},
            ],
        )
        await view._rebuild_step_content()

        # The step's card opens with the header: the name, then the bar.
        first_header = next(c for c in view.children if isinstance(c, Container))
        first_bar_text = first_header.children[1].content

        view._current_step = 2
        await view._rebuild_step_content()

        second_header = next(c for c in view.children if isinstance(c, Container))
        second_bar_text = second_header.children[1].content

        # Percent advances from ~33% to 100% between step 1/3 and step 3/3.
        assert first_bar_text != second_bar_text
        assert "100%" in second_bar_text

    async def test_the_header_names_the_step_on_screen(self):
        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[
                {"name": "Name", "builder": lambda: "a"},
                {"name": "Race", "builder": lambda: "b"},
            ],
        )
        await view.send()
        header = view.children[0]
        assert header.children[0].content == "### Name"
        assert "50%" in header.children[1].content

        view._current_step = 1
        await view._rebuild_step_content()
        header = view.children[0]
        assert header.children[0].content == "### Race"
        assert "100%" in header.children[1].content

    @pytest.mark.parametrize("named", [{}, {"name": ""}, {"name": 3}], ids=["none", "empty", "int"])
    async def test_a_step_without_a_text_name_shows_the_bar_alone(self, named):
        """A step dict may leave its name out; the header then draws as it always has."""
        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[{**named, "builder": lambda: "a"}, {"name": "B", "builder": lambda: "b"}],
        )
        await view.send()
        header = view.children[0]
        # The bar opens the card with no heading above it, then the step under a divider.
        assert "50%" in header.children[0].content
        assert [type(c).__name__ for c in header.children] == [
            "TextDisplay",
            "Separator",
            "TextDisplay",
        ]


# // ========================================( A step is one card )======================================== // #


async def _go(interaction):
    pass


class TestAStepIsOneCard:
    """A V2 step is drawn as one card: the progress header on top, a divider,
    then the step's content. It drew the header and the step as two cards."""

    @staticmethod
    def _kinds(container):
        return [type(c).__name__ for c in container.children]

    @staticmethod
    async def _shown(steps, base=WizardLayoutView, **attrs):
        cls = type("_OneCard", (base,), dict(attrs))
        view = cls(interaction=_make_interaction(), steps=steps)
        await view._rebuild_step_content()
        return view

    @staticmethod
    def _steps(first):
        return [{"name": "One", "builder": first}, {"name": "Two", "builder": lambda: "two"}]

    async def test_a_step_card_joins_the_header_and_keeps_its_color(self):
        red = discord.Color.red()
        view = await self._shown(self._steps(lambda: card("Pick one.", color=red)))
        top = view.children
        assert len(top) == 2 and isinstance(top[0], Container) and top[1] is view._nav_row
        assert self._kinds(top[0]) == ["TextDisplay", "TextDisplay", "Separator", "TextDisplay"]
        assert top[0].children[0].content == "### One"
        assert top[0].children[3].content == "Pick one."
        assert top[0].accent_colour == red

    async def test_components_with_no_card_join_the_header_card(self):
        def build():
            return [TextDisplay("Read this."), ActionRow(StatefulButton(label="Go", callback=_go))]

        view = await self._shown(self._steps(build))
        top = view.children
        assert len(top) == 2 and isinstance(top[0], Container)
        assert self._kinds(top[0]) == [
            "TextDisplay",
            "TextDisplay",
            "Separator",
            "TextDisplay",
            "ActionRow",
        ]

    @pytest.mark.parametrize("shape", ["card_beside_row", "two_cards", "subclass"])
    async def test_a_step_that_cannot_join_keeps_its_own_layout(self, shape):
        class Fenced(Container):
            pass

        def build():
            if shape == "card_beside_row":
                return [card("A"), ActionRow(StatefulButton(label="Go", callback=_go))]
            if shape == "two_cards":
                return [card("A"), card("B")]
            return Fenced(TextDisplay("A"))

        view = await self._shown(self._steps(build))
        top = view.children
        assert self._kinds(top[0]) == ["TextDisplay", "TextDisplay"]
        assert top[0].children[0].content == "### One"
        assert top[-1] is view._nav_row and len(top) > 2

    async def test_a_header_that_is_not_one_card_keeps_its_own_place(self):
        class TextHeader(WizardLayoutView):
            def build_progress_header(self, visible_indices):
                return "Step progress"

        view = await self._shown(self._steps(lambda: "one"), base=TextHeader)
        top = view.children
        assert isinstance(top[0], TextDisplay) and top[0].content == "Step progress"
        assert isinstance(top[1], Container) and self._kinds(top[1]) == ["TextDisplay"]
        assert top[2] is view._nav_row

    async def test_nav_inside_container_puts_the_buttons_in_the_card(self):
        view = await self._shown(self._steps(lambda: "one"), nav_inside_container=True)
        top = view.children
        assert len(top) == 1 and top[0].children[-1] is view._nav_row
        assert self._kinds(top[0]) == [
            "TextDisplay",
            "TextDisplay",
            "Separator",
            "TextDisplay",
            "ActionRow",
        ]

    async def test_nav_divider_puts_a_line_above_the_buttons(self):
        view = await self._shown(
            self._steps(lambda: "one"), nav_inside_container=True, nav_divider=True
        )
        assert self._kinds(view.children[0])[-2:] == ["Separator", "ActionRow"]
        assert len([k for k in self._kinds(view.children[0]) if k == "Separator"]) == 2

    async def test_nav_divider_alone_changes_nothing(self):
        plain = await self._shown(self._steps(lambda: "one"))
        divided = await self._shown(self._steps(lambda: "one"), nav_divider=True)
        assert self._kinds(divided.children[0]) == self._kinds(plain.children[0])
        assert divided.children[-1] is divided._nav_row

    async def test_extras_and_exit_stay_below_the_card(self):
        view = await self._shown(
            self._steps(lambda: "one"), nav_inside_container=True, auto_exit_button=True
        )
        top = view.children
        assert len(top) == 2 and isinstance(top[0], Container)
        assert [b.custom_id for b in top[1].children] == ["wizard_exit"]

    async def test_with_no_header_the_buttons_still_join_the_step(self):
        view = await self._shown(
            self._steps(lambda: "one"), nav_inside_container=True, show_progress_bar=False
        )
        top = view.children
        assert len(top) == 1 and self._kinds(top[0]) == ["TextDisplay", "ActionRow"]

    async def test_with_no_header_loose_components_and_the_buttons_make_a_new_card(self):
        def build():
            return [TextDisplay("Read this."), ActionRow(StatefulButton(label="Go", callback=_go))]

        view = await self._shown(
            self._steps(build), nav_inside_container=True, show_progress_bar=False
        )
        top = view.children
        assert len(top) == 1 and isinstance(top[0], Container)
        assert self._kinds(top[0]) == ["TextDisplay", "ActionRow", "ActionRow"]
        assert top[0].children[-1] is view._nav_row

    async def test_the_buttons_stay_a_row_when_the_step_cannot_join(self):
        view = await self._shown(
            self._steps(lambda: [card("A"), card("B")]), nav_inside_container=True
        )
        top = view.children
        assert top[-1] is view._nav_row
        assert all(view._nav_row not in getattr(c, "children", []) for c in top[:-1])

    async def test_a_header_with_its_own_colour_stays_its_own_card(self):
        """The joined card took the step card's look, so a header card given
        its own colour lost it."""
        gold = discord.Color.gold()

        class Gold(WizardLayoutView):
            def build_progress_header(self, visible_indices):
                return card("### Winter Cup", color=gold)

        view = await self._shown(self._steps(lambda: "Welcome"), base=Gold)
        top = view.children
        assert len(top) == 3 and top[2] is view._nav_row
        assert top[0].accent_colour == gold and self._kinds(top[0]) == ["TextDisplay"]
        assert self._kinds(top[1]) == ["TextDisplay"]

    async def test_a_header_the_caller_built_stays_its_own_card_above_a_step_card(self):
        """A plain discord.ui.Container header was taken apart into the step's
        card and drawn in its colour, where plain discord.py draws two cards."""
        red = discord.Color.red()

        class Built(WizardLayoutView):
            def build_progress_header(self, visible_indices):
                return Container(TextDisplay("### Step 1 of 2"))

        view = await self._shown(self._steps(lambda: card("Pick one.", color=red)), base=Built)
        top = view.children
        assert len(top) == 3 and top[2] is view._nav_row
        assert top[0].accent_colour is None and self._kinds(top[0]) == ["TextDisplay"]
        assert top[1].accent_colour == red and self._kinds(top[1]) == ["TextDisplay"]

    async def test_a_card_header_with_no_colour_of_its_own_still_joins(self):
        class Themed(WizardLayoutView):
            def build_progress_header(self, visible_indices):
                return card("### Step 1 of 2")

        red = discord.Color.red()
        view = await self._shown(self._steps(lambda: card("Pick one.", color=red)), base=Themed)
        top = view.children
        assert len(top) == 2 and top[0].accent_colour == red
        assert self._kinds(top[0]) == ["TextDisplay", "Separator", "TextDisplay"]

    async def test_a_header_with_an_id_stays_its_own_card(self):
        class Tagged(WizardLayoutView):
            def build_progress_header(self, visible_indices):
                return card("### Winter Cup", id=7)

        view = await self._shown(self._steps(lambda: "Welcome"), base=Tagged)
        assert len(view.children) == 3 and view.children[0].id == 7

    @pytest.mark.parametrize("inside", [False, True], ids=["nav_below", "nav_inside"])
    async def test_a_spoiler_step_hides_neither_the_header_nor_the_buttons(self, inside):
        """A spoiler step card took the header, and under nav_inside_container
        the Back and Next buttons, inside the spoiler."""
        view = await self._shown(
            self._steps(lambda: card("Secret", spoiler=True)), nav_inside_container=inside
        )
        top = view.children
        assert [type(c).__name__ for c in top] == ["Container", "Container", "ActionRow"]
        assert top[0].spoiler is False and top[1].spoiler is True
        assert top[2] is view._nav_row

    async def test_a_spoiler_header_keeps_the_step_out_of_it(self):
        class Hidden(WizardLayoutView):
            def build_progress_header(self, visible_indices):
                return card("### Mystery step", spoiler=True)

        view = await self._shown(self._steps(lambda: [TextDisplay("Shown")]), base=Hidden)
        top = view.children
        assert top[0].spoiler is True and self._kinds(top[0]) == ["TextDisplay"]
        assert isinstance(top[1], TextDisplay) and top[1].content == "Shown"

    async def test_a_text_header_lets_the_buttons_join_the_step(self):
        class TextHeader(WizardLayoutView):
            def build_progress_header(self, visible_indices):
                return "Step progress"

        view = await self._shown(
            self._steps(lambda: "one"), base=TextHeader, nav_inside_container=True
        )
        top = view.children
        assert len(top) == 2 and isinstance(top[0], TextDisplay)
        assert top[1].children[-1] is view._nav_row

    async def test_a_step_that_fits_only_apart_is_drawn_apart(self):
        """The join's divider costs a component, so a step that fit Discord's
        40 apart raised once joined (33 lines came to 41)."""

        def lines(count):
            return lambda: [TextDisplay(f"line {n}") for n in range(count)]

        many = await self._shown(self._steps(lines(33)))
        assert len(many.children) == 35
        fewer = await self._shown(self._steps(lines(30)))
        assert len(fewer.children) == 2

    async def test_parts_drawn_apart_belong_to_no_card_left_out(self):
        """Weighing the join built the joined card, which took the parts as its
        own, and drawing them apart left them pointing at it."""
        many = await self._shown(self._steps(lambda: [TextDisplay(f"line {n}") for n in range(33)]))
        header, *rest = many.children
        assert all(child.parent is header for child in header.children)
        assert all(item.parent is None for item in rest)

    async def test_a_step_with_nothing_to_show_keeps_its_buttons_on_their_row(self):
        """The buttons went into a card of their own, framing only the row."""

        class TextHeader(WizardLayoutView):
            def build_progress_header(self, visible_indices):
                return "Step progress"

        view = await self._shown(
            [{"name": "One"}, {"name": "Two", "builder": lambda: "two"}],
            base=TextHeader,
            nav_inside_container=True,
            nav_divider=True,
        )
        assert [type(item).__name__ for item in view.children] == ["TextDisplay", "ActionRow"]
        assert view.children[1] is view._nav_row

    async def test_a_step_card_returned_every_render_does_not_grow(self):
        shared = card("Same card")
        view = await self._shown(self._steps(lambda: shared))
        first = self._kinds(view.children[0])
        await view._rebuild_step_content()
        assert self._kinds(view.children[0]) == first
        assert self._kinds(shared) == ["TextDisplay"]

    async def test_the_attributes_are_checked_when_the_class_is_defined(self):
        with pytest.raises(TypeError, match="nav_inside_container"):
            type("_BadInside", (WizardLayoutView,), {"nav_inside_container": "yes"})
        with pytest.raises(TypeError, match="nav_divider"):
            type("_BadDivider", (WizardLayoutView,), {"nav_divider": 1})

    async def test_set_class_attribute_applies_from_the_next_render(self):
        view = await self._shown(self._steps(lambda: "one"))
        assert view.children[-1] is view._nav_row
        view.set_class_attribute("nav_inside_container", True)
        await view._rebuild_step_content()
        assert len(view.children) == 1 and view.children[0].children[-1] is view._nav_row


# // ========================================( Theme context propagation )======================================== // #


class TestStepBuilderThemeContext:
    """Step builders run inside the view's theme context so ``card()`` inherits accent."""

    async def test_builder_sees_view_theme(self):
        from cascadeui.theming.context import get_current_theme
        from cascadeui.theming.core import Theme

        themed = Theme(name="test_wizard_theme", styles={"accent_colour": 0xABCDEF})
        seen = []

        async def builder():
            seen.append(get_current_theme())
            return [Container(TextDisplay("s"))]

        class ThemedWizard(WizardLayoutView):
            theme = themed

        view = ThemedWizard(
            interaction=_make_interaction(),
            steps=[{"name": "A", "builder": builder}, {"name": "B", "builder": builder}],
        )
        await view._rebuild_step_content()

        assert seen and seen[0] is themed

    async def test_theme_resets_after_rebuild(self):
        from cascadeui.theming.context import get_current_theme

        async def builder():
            return [Container(TextDisplay("s"))]

        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[{"name": "A", "builder": builder}, {"name": "B", "builder": builder}],
        )
        await view._rebuild_step_content()

        # After the rebuild returns, the context is reset.
        assert get_current_theme() is None


# // ========================================( WizardStep typed schema )======================================== // #


class TestWizardStepDataclass:
    """WizardStep construction validates name and callable fields."""

    def test_minimal_construction(self):
        from cascadeui import WizardStep

        builder = lambda: None
        s = WizardStep(name="Welcome", builder=builder)
        assert s.name == "Welcome"
        assert s.builder is builder
        assert s.validator is None
        assert s.condition is None

    def test_empty_name_raises(self):
        from cascadeui import WizardStep

        with pytest.raises(ValueError, match="name must be a non-empty string"):
            WizardStep(name="", builder=lambda: None)

    def test_non_callable_builder_raises(self):
        from cascadeui import WizardStep

        with pytest.raises(TypeError, match="builder must be callable"):
            WizardStep(name="X", builder="not a callable")

    def test_non_callable_validator_raises(self):
        from cascadeui import WizardStep

        with pytest.raises(TypeError, match="validator must be callable"):
            WizardStep(name="X", builder=lambda: None, validator="nope")

    def test_to_dict_strips_missing_optionals(self):
        from cascadeui import WizardStep

        builder = lambda: None
        s = WizardStep(name="Step", builder=builder)
        d = s.to_dict()
        assert d == {"name": "Step", "builder": builder}
        assert "validator" not in d
        assert "condition" not in d

    def test_to_dict_keeps_optionals_when_set(self):
        from cascadeui import WizardStep

        builder = lambda: None
        validator = lambda: (True, None)
        condition = lambda view: True
        s = WizardStep(name="Step", builder=builder, validator=validator, condition=condition)
        assert s.to_dict()["validator"] is validator
        assert s.to_dict()["condition"] is condition


class TestWizardStepPatternIntegration:
    """WizardStep instances pass through WizardView / WizardLayoutView cleanly."""

    def test_v1_accepts_wizardstep_list(self):
        from cascadeui import WizardStep

        builder = lambda: None
        view = WizardView(
            interaction=_make_interaction(),
            steps=[
                WizardStep(name="A", builder=builder),
                WizardStep(name="B", builder=builder),
            ],
        )
        assert len(view._steps) == 2
        assert view._steps[0]["name"] == "A"

    def test_v2_accepts_wizardstep_list(self):
        from cascadeui import WizardStep

        async def builder():
            return []

        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[WizardStep(name="Only", builder=builder)],
        )
        assert view._steps[0]["name"] == "Only"

    def test_mixed_dict_and_wizardstep(self):
        from cascadeui import WizardStep

        builder = lambda: None
        view = WizardView(
            interaction=_make_interaction(),
            steps=[
                WizardStep(name="A", builder=builder),
                {"name": "B", "builder": builder},
            ],
        )
        assert [s["name"] for s in view._steps] == ["A", "B"]

    def test_invalid_entry_type_raises(self):
        with pytest.raises(TypeError, match="step entries must be WizardStep or dict"):
            WizardView(interaction=_make_interaction(), steps=["not a step"])

    @pytest.mark.parametrize("key", ["builder", "validator", "condition"])
    def test_a_dict_step_naming_something_that_cannot_be_called_raises(self, key):
        step = {"name": "A", "builder": lambda: None, key: "not callable"}

        with pytest.raises(TypeError, match=rf"steps\[0\]\.{key} must be callable or absent"):
            WizardView(interaction=_make_interaction(), steps=[step])


class TestWizardSchema:
    """WizardSchema subclass hooks up via schema= kwarg."""

    def test_schema_subclass_feeds_steps(self):
        from cascadeui import WizardSchema, WizardStep

        builder = lambda: None

        class SetupSchema(WizardSchema):
            def get_steps(self):
                return [
                    WizardStep(name="Welcome", builder=builder),
                    WizardStep(name="Confirm", builder=builder),
                ]

        view = WizardView(interaction=_make_interaction(), schema=SetupSchema())
        assert [s["name"] for s in view._steps] == ["Welcome", "Confirm"]

    def test_base_class_get_steps_raises(self):
        from cascadeui import WizardSchema

        with pytest.raises(NotImplementedError, match="must override get_steps"):
            WizardSchema().get_steps()

    def test_schema_and_steps_together_raises(self):
        from cascadeui import WizardSchema, WizardStep

        builder = lambda: None

        class S(WizardSchema):
            def get_steps(self):
                return [WizardStep(name="A", builder=builder)]

        with pytest.raises(ValueError, match="either 'steps=' or 'schema='"):
            WizardView(
                interaction=_make_interaction(),
                steps=[{"name": "B", "builder": builder}],
                schema=S(),
            )

    def test_non_wizardschema_raises(self):
        with pytest.raises(TypeError, match="expects a WizardSchema instance"):
            WizardView(interaction=_make_interaction(), schema="not a schema")

    def test_a_wizard_given_no_steps_is_refused(self):
        """A wizard with no steps sent a lone Finish button over an empty page."""
        with pytest.raises(TypeError, match=r"WizardView needs steps=\[\.\.\.\] or schema="):
            WizardView(interaction=_make_interaction())
        with pytest.raises(ValueError, match="WizardLayoutView was given no steps"):
            WizardLayoutView(interaction=_make_interaction(), steps=[])

    @pytest.mark.parametrize(
        "steps",
        ["", 0, {}, {"A": {}}, "AB"],
        ids=["empty-str", "zero", "empty-dict", "dict", "str"],
    )
    def test_steps_that_are_no_list_are_a_type_error_even_when_falsy(self, steps):
        """Text, a number, and a mapping are the wrong type, not an empty list: the
        falsy ones read as no steps and got the "given no steps" ValueError."""
        with pytest.raises(TypeError, match=r"WizardLayoutView steps= must be a list"):
            WizardLayoutView(interaction=_make_interaction(), steps=steps)

    def test_steps_in_the_class_body_are_named(self):
        class Declared(WizardLayoutView):
            steps = [{"name": "A", "builder": lambda: "a"}]

        with pytest.raises(TypeError, match=r"Declared\.steps is set in the class body"):
            Declared(interaction=_make_interaction())

    def test_a_refused_wizard_leaves_nothing_registered(self):
        """A refused construction leaves nothing subscribed, even while the
        error is held: the init wrapper unsubscribes a view whose __init__
        raised."""
        store = get_store()
        before = set(store.subscribers)
        with pytest.raises(TypeError) as held:
            WizardLayoutView(interaction=_make_interaction())
        assert set(store.subscribers) == before
        assert held.value is not None


class TestWizardViewInitialRender:
    """V1 step content reaches the first message, not just the pop edit."""

    async def test_send_ships_the_current_step_embed(self):
        """Step builders are async, so only send() can put them on the message."""

        async def step_one():
            return discord.Embed(title="Step One")

        interaction = _make_interaction()
        view = WizardView(
            interaction=interaction,
            steps=[{"id": "one", "title": "One", "builder": step_one}],
        )

        await view.send()

        embed = interaction.response.send_message.call_args.kwargs.get("embed")
        assert embed is not None
        assert embed.title == "Step One"

    async def test_send_ships_nav_alone_for_a_builderless_step(self):
        """A step with no builder contributes no embed and must not raise."""
        interaction = _make_interaction()
        view = WizardView(
            interaction=interaction,
            steps=[{"id": "one", "title": "One"}],
        )

        await view.send()

        assert interaction.response.send_message.call_args.kwargs.get("embed") is None

    async def test_refresh_ships_the_edit_for_a_builderless_step(self):
        """The nav row still has to reach Discord when a step has no builder.

        _sync_wizard_nav relabels the buttons in memory either way; skipping
        the edit when no embed comes back leaves the cursor advanced and the
        display on the previous step.
        """
        interaction = _make_interaction()
        view = WizardView(
            interaction=interaction,
            steps=[{"id": "one", "title": "One"}, {"id": "two", "title": "Two"}],
        )
        view._message = AsyncMock()

        await view._refresh_wizard()

        assert view._message.edit.await_count == 1


class TestABuilderlessStepShowsWhatSendWasGiven:
    """A V1 step with no builder names its embed: the one send() was given, else none.

    An edit keeps the embed it does not name, so a step that named none showed
    the previous step's embed above its own buttons.
    """

    @staticmethod
    async def _sent(**send_kwargs):
        async def name_step():
            return discord.Embed(title="Your name")

        view = WizardView(
            interaction=_make_interaction(),
            steps=[{"name": "Intro"}, {"name": "Name", "builder": name_step}],
        )
        await view.send(**send_kwargs)
        edits = []

        async def edit(**kwargs):
            edits.append(dict(kwargs))
            return view._message

        view._message.edit = AsyncMock(side_effect=edit)
        return view, edits

    @staticmethod
    def _click(button):
        interaction = _make_interaction()
        interaction.data = {"custom_id": button.custom_id}
        return interaction

    async def _next_then_back(self, view):
        await view._next_btn.original_callback(self._click(view._next_btn))
        await view._back_btn.original_callback(self._click(view._back_btn))

    async def test_a_wizard_popped_back_to_shows_the_embed_send_was_given(self):
        """The embeds were kept on the wizard instead of on what navigation carries,
        so the wizard pop() rebuilt had none and the message lost its embed."""
        from cascadeui import StatefulView
        from cascadeui.testing import stub_interaction

        class Child(StatefulView):
            owner_only = False

            def build_ui(self):
                return {"embed": discord.Embed(title="Child")}

        async def name_step():
            return discord.Embed(title="Your name")

        wizard = WizardView(
            interaction=stub_interaction(
                user_id=1, guild_id=2, type=discord.InteractionType.application_command
            ),
            steps=[{"name": "Intro"}, {"name": "Name", "builder": name_step}],
        )
        await wizard.send(embed=discord.Embed(title="Welcome"))
        child = await wizard.push(Child)
        back = await child.pop()

        assert [e.title for e in back._message.embeds] == ["Welcome"]

    async def test_a_failed_send_again_keeps_the_embed_the_message_has(self):
        """The wizard's own list of send records left out the base's, so a failed
        re-send kept the embed it never posted as the one the message has."""
        view, edits = await self._sent(embed=discord.Embed(title="Welcome"))
        failing = _make_interaction()
        failing.response.send_message.side_effect = discord.HTTPException(
            MagicMock(status=500, reason="x"), "boom"
        )
        view.interaction = failing
        with pytest.raises(discord.HTTPException):
            await view.send(embed=discord.Embed(title="Never posted"))

        await self._next_then_back(view)

        assert [e.title for e in edits[-1]["embeds"]] == ["Welcome"]

    async def test_back_to_the_step_shows_the_embed_send_was_given(self):
        intro = discord.Embed(title="Welcome")
        view, edits = await self._sent(embed=intro)

        await self._next_then_back(view)

        assert edits[0]["embed"].title == "Your name"
        assert edits[-1]["embeds"] == [intro]
        assert view.current_step == 0

    async def test_back_with_no_embed_given_clears_the_last_steps(self):
        view, edits = await self._sent()

        await self._next_then_back(view)

        assert edits[0]["embed"].title == "Your name"
        assert edits[-1]["embeds"] == []

    async def test_a_redraw_on_the_step_keeps_the_embed_send_was_given(self):
        intro = discord.Embed(title="Welcome")
        view, _ = await self._sent(embeds=[intro])

        assert await view._nav_edit_kwargs() == {"embeds": [intro]}
        assert await view.nav_rebuild(view) == {"embeds": [intro]}

    async def test_a_first_send_with_nothing_given_names_no_embed(self):
        interaction = _make_interaction()
        view = WizardView(interaction=interaction, steps=[{"name": "Intro"}])

        await view.send(content="Setup")

        sent = interaction.response.send_message.call_args.kwargs
        assert sent["content"] == "Setup"
        assert "embeds" not in sent and sent.get("embed") is None


class TestWizardRedraw:
    """redraw() re-renders the current step (V1's carries the embed)."""

    async def test_v1_rerenders(self):
        async def embed_builder():
            return discord.Embed(title="step")

        view = WizardView(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": embed_builder},
                {"name": "B", "builder": embed_builder},
            ],
        )
        view.refresh = AsyncMock()
        await view.redraw()
        embed = view.refresh.call_args.kwargs.get("embed")
        assert embed is not None  # not the empty-kwargs no-op reload() shipped

    async def test_v1_reload_ships_the_embed(self):
        async def sb():
            return discord.Embed(title="step")

        view = WizardView(
            interaction=_make_interaction(),
            steps=[{"name": "A", "builder": sb}, {"name": "B", "builder": sb}],
        )
        view.refresh = AsyncMock()
        await view.reload()
        embed = view.refresh.call_args.kwargs.get("embed")
        assert embed is not None

    async def test_a_step_render_waits_for_a_reload_already_rebuilding(self):
        """Both clear and refill the tree around an awaited step builder, so
        running side by side they shipped the nav row twice."""
        builds = {"n": 0}

        async def step_one():
            builds["n"] += 1
            await asyncio.sleep(0.05 if builds["n"] == 2 else 0.01)
            return TextDisplay(f"one {builds['n']}")

        async def step_two():
            return TextDisplay("two")

        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[{"name": "One", "builder": step_one}, {"name": "Two", "builder": step_two}],
        )
        await view.on_load()
        message = MagicMock(id=1)
        message.edit = AsyncMock(return_value=message)
        view._message = message

        reloading = asyncio.create_task(view.reload())
        await asyncio.sleep(0)
        rendering = asyncio.create_task(view.redraw())
        await asyncio.wait_for(asyncio.gather(reloading, rendering), timeout=3)

        ids = [c.custom_id for c in view.walk_children() if getattr(c, "custom_id", None)]
        assert len(ids) == len(set(ids))
        # The step's text joins the progress card, once.
        steps_text = [
            c
            for c in view.walk_children()
            if isinstance(c, TextDisplay) and c.content.startswith("one ")
        ]
        assert len(steps_text) == 1

    async def test_a_step_render_leaves_an_armed_view_on_its_refresh_button(self):
        """A background update that re-rendered the current step rebuilt the
        tree over the Continue button, and an armed view drops every
        notification that could put it back."""

        async def step():
            return TextDisplay("content")

        class Wizard(WizardLayoutView):
            auto_continue_button = True

        view = Wizard(
            interaction=_make_interaction(),
            steps=[{"name": "One", "builder": step}, {"name": "Two", "builder": step}],
            timeout=None,
        )
        await view.send(ephemeral=True)
        await view._arm_continue_button()
        armed_tree = [c.label for c in view.walk_children() if isinstance(c, discord.ui.Button)]

        await view.redraw()

        assert [c.label for c in view.walk_children() if isinstance(c, discord.ui.Button)] == (
            armed_tree
        )

    async def test_explicit_embeds_are_sent_in_place_of_the_current_step(self):
        """The current step's embed was added beside them, and discord.py
        refuses ``embed`` and ``embeds`` together."""

        async def step_one():
            return discord.Embed(title="step")

        interaction = _make_interaction()
        view = WizardView(interaction=interaction, steps=[{"name": "One", "builder": step_one}])
        mine = [discord.Embed(title="mine")]

        await view.send(embeds=mine)

        sent = interaction.response.send_message.call_args.kwargs
        assert sent["embeds"] is mine
        assert "embed" not in sent

    @pytest.mark.parametrize(
        "cls, content",
        [
            (WizardView, lambda text: discord.Embed(title=text)),
            (WizardLayoutView, TextDisplay),
        ],
        ids=["v1", "v2"],
    )
    async def test_step_renders_that_outlive_an_exit_leave_no_live_controls(self, cls, content):
        """A render whose builder was running when exit() froze the panel, and
        one queued behind it, both shipped live controls onto it afterwards.
        The one already building ships its finished tree with the controls
        the close left, and the queued one never builds."""
        gate = asyncio.Event()
        builds = {"n": 0}

        async def step_one():
            builds["n"] += 1
            if builds["n"] > 1:
                await gate.wait()
            return content(f"one {builds['n']}")

        async def step_two():
            return content("two")

        view = cls(
            interaction=_make_interaction(),
            steps=[{"name": "One", "builder": step_one}, {"name": "Two", "builder": step_two}],
        )
        await view.send()
        message = view._message
        in_flight = asyncio.create_task(view.redraw())
        await asyncio.sleep(0)
        queued = asyncio.create_task(view.redraw())
        await asyncio.sleep(0)
        await view.exit()
        shipped = _snapshot_edits(view)

        gate.set()
        await asyncio.wait_for(asyncio.gather(in_flight, queued), timeout=2)

        assert len(shipped) == 1
        assert all(shipped[0]["buttons"])  # disabled, or stripped by a V1 exit
        assert builds["n"] == 2  # the queued render never built on the dead view


class TestStepCursorRewindsWhenTheEditNeverLanded:
    """The step advances before the repaint, so a dropped edit desyncs them.

    ``_refresh_wizard``'s own docstring names the hazard the unconditional
    edit exists to prevent: the cursor advancing while the display keeps the
    previous step. A swallowed transport failure reintroduces it, so the
    cursor goes back to where the screen still is.
    """

    @staticmethod
    def _wire(view):
        view.interaction = _make_interaction()
        view.user_id = 1
        view.guild_id = 2
        message = MagicMock()
        message.id = 999
        message.edit = AsyncMock()
        view._message = message
        return message

    @pytest.mark.parametrize(
        "cls,steps",
        [
            (
                WizardLayoutView,
                [
                    {"name": "a", "builder": lambda: [TextDisplay("a")]},
                    {"name": "b", "builder": lambda: [TextDisplay("b")]},
                    {"name": "c", "builder": lambda: [TextDisplay("c")]},
                ],
            ),
            (
                WizardView,
                [
                    {"name": "a", "builder": lambda: discord.Embed(title="a")},
                    {"name": "b", "builder": lambda: discord.Embed(title="b")},
                ],
            ),
        ],
        ids=["v2", "v1"],
    )
    async def test_a_dropped_next_does_not_skip_a_step(self, cls, steps):
        view = cls(steps=steps)
        message = self._wire(view)

        message.edit = AsyncMock(side_effect=aiohttp.ClientOSError(104, "reset"))
        await view._go_next(_make_interaction())
        assert view._current_step == 0, "the cursor must stay on the step still shown"

        message.edit = AsyncMock()
        await view._go_next(_make_interaction())
        assert view._current_step == 1, "the recovery press advances one step, not two"

    @pytest.mark.parametrize(
        "cls,steps",
        [
            (
                WizardLayoutView,
                [
                    {"name": "a", "builder": lambda: [TextDisplay("a")]},
                    {"name": "b", "builder": lambda: [TextDisplay("b")]},
                    {"name": "c", "builder": lambda: [TextDisplay("c")]},
                ],
            ),
            (
                WizardView,
                [
                    {"name": "a", "builder": lambda: discord.Embed(title="a")},
                    {"name": "b", "builder": lambda: discord.Embed(title="b")},
                ],
            ),
        ],
        ids=["v2", "v1"],
    )
    async def test_a_refused_next_does_not_skip_a_step(self, cls, steps):
        view = cls(steps=steps)
        message = self._wire(view)

        message.edit = AsyncMock(
            side_effect=discord.HTTPException(
                MagicMock(status=400, reason="Bad Request"), "Invalid Form Body"
            )
        )
        with pytest.raises(discord.HTTPException):
            await view._go_next(_make_interaction())
        assert view._current_step == 0, "the cursor must stay on the step still shown"
        assert view._back_btn.disabled, "the nav row must describe the first step again"

        message.edit = AsyncMock()
        await view._go_next(_make_interaction())
        assert view._current_step == 1, "the recovery press advances one step, not two"

    async def test_a_step_whose_builder_raises_leaves_the_cursor(self):
        def broken():
            raise RuntimeError("database unavailable")

        view = WizardLayoutView(
            steps=[
                {"name": "a", "builder": lambda: [TextDisplay("a")]},
                {"name": "b", "builder": broken},
            ]
        )
        message = self._wire(view)

        with pytest.raises(RuntimeError, match="database unavailable"):
            await view._go_next(_make_interaction())

        assert view._current_step == 0
        message.edit.assert_not_awaited()
        shown = [c.content for c in view.walk_children() if isinstance(c, TextDisplay)]
        assert "a" in shown

    async def test_a_step_change_that_raises_names_the_step_moved_to(self):
        """The rewind redraws the step left, which fails too when every step
        does; its error replaced the first and named the step left."""
        broken = {"now": False}

        def step(name):
            def build():
                if broken["now"]:
                    raise RuntimeError(f"cannot draw {name}")
                return [TextDisplay(name)]

            return {"name": name, "builder": build}

        view = WizardLayoutView(steps=[step("a"), step("b")])
        self._wire(view)
        broken["now"] = True

        with pytest.raises(RuntimeError, match="cannot draw b"):
            await view._go_next(_make_interaction())

        assert view._current_step == 0


# // ========================================( Indicator Label Shape )======================================== // #


class TestStepIndicatorLabelMustBeSynchronous:
    """The indicator label resolves inside the synchronous button build.

    discord.py stringifies whatever it is handed, so an async callable
    renders "<coroutine object ...>" on the button and nothing raises --
    the worst shape a wrong override can take, and the reason this one is
    refused at definition rather than backstopped at render.
    """

    def test_async_label_is_refused_at_definition(self):
        async def _labeller(current, total):
            return f"{current}/{total}"

        with pytest.raises(TypeError, match="step_indicator_label must be synchronous"):

            class _Bad(WizardLayoutView):
                step_indicator_label = _labeller

    def test_sync_label_still_defines(self):
        class _Good(WizardLayoutView):
            step_indicator_label = staticmethod(lambda current, total: f"{current} of {total}")

        assert _Good.step_indicator_label(2, 5) == "2 of 5"

    def test_an_async_method_gets_the_async_message_not_the_arity_one(self):
        """The async refusal comes before the arity checks: fixing the arity
        of an async label would still leave it refused."""
        with pytest.raises(TypeError, match="step_indicator_label must be synchronous"):

            class _Bad(WizardLayoutView):
                async def step_indicator_label(self, current, total):
                    return f"{current}/{total}"

    def test_a_method_taking_self_first_defines(self):
        class _Good(WizardLayoutView):
            def step_indicator_label(self, current, total):
                return f"{current} of {total}"

        assert _Good.__new__(_Good).step_indicator_label(2, 5) == "2 of 5"

    @pytest.mark.parametrize(
        "label, match",
        [
            ("Step {current}", "must be a callable taking"),
            (lambda current, total: "x", "is a function in the class body"),
            (functools.partial(lambda current, total: "x"), "is a functools.partial"),
            (staticmethod(lambda current: "x"), r"must take \(current, total\)"),
            (classmethod(lambda cls, current: "x"), r"must take \(current, total\)"),
        ],
        ids=["str", "bare-function", "partial", "staticmethod-arity", "classmethod-arity"],
    )
    def test_a_label_the_button_cannot_call_is_refused_at_definition(self, label, match):
        """Each defined and then failed at the first render, naming neither
        the attribute nor the fix."""
        with pytest.raises(TypeError, match=match):
            type("_Bad", (WizardLayoutView,), {"step_indicator_label": label})

    @pytest.mark.parametrize("shape", ["classmethod", "bound-method", "partialmethod"])
    def test_a_label_its_lookup_binds_defines_and_answers_through_the_instance(self, shape):
        """The render reads the label through the instance, where each of these
        takes (current, total); a check reading the descriptor itself refused
        all three."""

        class _Formatter:
            def label(self, current, total):
                return f"{current}/{total}"

        label = {
            "classmethod": classmethod(lambda cls, current, total: f"{current}/{total}"),
            "bound-method": _Formatter().label,
            "partialmethod": functools.partialmethod(
                lambda self, prefix, current, total: f"{prefix}{current}/{total}", ""
            ),
        }[shape]
        cls = type("_Good", (WizardLayoutView,), {"step_indicator_label": label})

        assert cls.__new__(cls).step_indicator_label(1, 2) == "1/2"


# // ========================================( A render that outlasts a close )======================================== // #


class TestAStepRenderThatOutlastsAClose:
    """A step render already building when its view closed shipped
    nothing after the close froze the half-built step. The finished step
    goes out with the controls as the close left them. The slow render
    builds new content: one that rebuilt what the freeze showed would have
    nothing to send."""

    @pytest.mark.parametrize("version", ["v1", "v2"])
    async def test_the_finished_step_ships_after_the_close(self, version):
        building, release = asyncio.Event(), asyncio.Event()
        slow = []

        async def step():
            text = "Step"
            if slow:
                building.set()
                await release.wait()
                text = "Finished step"
            if version == "v1":
                return discord.Embed(title=text)
            return [Container(TextDisplay(text))]

        cls = WizardView if version == "v1" else WizardLayoutView
        view = cls(
            interaction=_make_interaction(),
            steps=[{"name": "One", "builder": step}, {"name": "Two", "builder": step}],
        )
        await view.send()
        slow.append(True)
        render = asyncio.create_task(view.redraw())
        await asyncio.wait_for(building.wait(), 2)
        await view.exit(delete_message=False)
        shipped = _snapshot_edits(view)
        release.set()
        await asyncio.wait_for(render, 2)

        assert len(shipped) == 1
        if version == "v1":
            assert shipped[0]["embed"].title == "Finished step"
            assert shipped[0]["buttons"] == []  # an exit strips a V1 panel's controls
        else:
            assert "Finished step" in shipped[0]["texts"]
            assert shipped[0]["buttons"] and all(shipped[0]["buttons"])

    async def test_a_v2_step_finishing_after_a_closing_card_does_not_build_under_it(self):
        """A V2 step render built into the live tree while it waited for its
        builder, so one that then declined had put its content under the
        closing card, and an exit closing an attached view froze both."""
        building, release, child_closing = asyncio.Event(), asyncio.Event(), asyncio.Event()
        slow = []

        async def step():
            if slow:
                building.set()
                await release.wait()
            return [Container(TextDisplay("Step body"))]

        steps = [{"name": "One", "builder": step}, {"name": "Two", "builder": step}]
        view = WizardLayoutView(interaction=_make_interaction(), steps=steps)
        await view.send()
        child = WizardLayoutView(interaction=_make_interaction(), steps=steps, parent=view)
        await child.send()

        async def slow_close(*args, **kwargs):
            child_closing.set()
            await asyncio.sleep(0.05)

        child._message.edit = AsyncMock(side_effect=slow_close)
        child._message.delete = AsyncMock(side_effect=slow_close)
        shipped = _snapshot_edits(view)
        slow.append(True)
        render = asyncio.create_task(view.redraw())
        await asyncio.wait_for(building.wait(), 2)
        view.clear_items()
        view.add_item(TextDisplay("Goodbye"))
        await view.refresh()
        closing = asyncio.create_task(view.exit(delete_message=False))
        await asyncio.wait_for(child_closing.wait(), 2)
        release.set()
        await asyncio.wait_for(asyncio.gather(render, closing), 3)

        assert all(edit["texts"] == ["Goodbye"] for edit in shipped)

    async def test_a_v1_step_keeps_its_embed_when_a_newer_render_set_only_the_tree(self):
        """Another task's refresh() covered the step's tree before the close,
        and the late render then sent nothing, so the step's embed never
        reached the frozen panel."""
        building, release = asyncio.Event(), asyncio.Event()
        slow = []

        async def step():
            if slow:
                building.set()
                await release.wait()
            return discord.Embed(title="Step")

        view = WizardView(
            interaction=_make_interaction(),
            steps=[{"name": "One", "builder": step}, {"name": "Two", "builder": step}],
        )
        await view.send()
        slow.append(True)
        render = asyncio.create_task(view.redraw())
        await asyncio.wait_for(building.wait(), 2)
        view.add_item(discord.ui.Button(label="Note", disabled=True, row=4))
        assert await view.refresh() is RenderOutcome.RENDERED
        await view.exit(delete_message=False)
        shipped = _snapshot_edits(view)
        release.set()
        await asyncio.wait_for(render, 2)

        assert [edit["embed"].title for edit in shipped if edit["embed"]] == ["Step"]

    async def test_a_v1_reload_whose_load_outlasts_the_close_ships(self):
        """reload() decided the late render ships once on_load returned, and
        the step render it went through declined it again on finding the view
        closed, so a V1 wizard kept the frozen panel and reported CLOSED."""
        building, release = asyncio.Event(), asyncio.Event()

        class _Loading(WizardView):
            gate = False

            async def on_load(self):
                await super().on_load()
                if self.gate:
                    building.set()
                    await release.wait()

        steps = [
            {"name": "One", "builder": lambda: discord.Embed(title="one")},
            {"name": "Two", "builder": lambda: discord.Embed(title="two")},
        ]
        view = _Loading(interaction=_make_interaction(), steps=steps)
        await view.send()
        view.gate = True
        reload = asyncio.create_task(view.reload())
        await asyncio.wait_for(building.wait(), 2)
        await view.exit(delete_message=False)
        shipped = _snapshot_edits(view)
        release.set()

        assert await asyncio.wait_for(reload, 2) is RenderOutcome.RENDERED
        assert [edit["embed"].title for edit in shipped] == ["one"]


class TestAStepRenderShowsTheStepItBuilt:
    """A Next click moved the cursor while another render's builder
    awaited, and that render then labelled the nav row and the progress
    bar for the new step over the body it had built: a live panel showed
    the mismatch for one edit, and a panel that closed meanwhile kept it."""

    @pytest.mark.parametrize("mode", ["reload", "redraw", "close"])
    async def test_every_edit_labels_the_step_it_shows(self, mode):
        building, release = asyncio.Event(), asyncio.Event()
        slow = []

        def builder(n):
            async def build():
                if n == 1 and slow:
                    building.set()
                    await release.wait()
                return [Container(TextDisplay(f"Step {n} body"))]

            return build

        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[{"name": str(n), "builder": builder(n)} for n in (1, 2, 3)],
        )
        await view.send()
        shipped = []

        def edit(**kwargs):
            tree = list(kwargs["view"].walk_children())
            indicator = [
                b.label
                for b in tree
                if isinstance(b, discord.ui.Button) and b.custom_id == "wizard_indicator"
            ]
            texts = [c.content for c in tree if isinstance(c, TextDisplay)]
            shipped.append((indicator, texts))
            return view._message

        view._message.edit = AsyncMock(side_effect=edit)
        slow.append(True)
        first = asyncio.create_task(view.reload() if mode == "reload" else view.redraw())
        await asyncio.wait_for(building.wait(), 2)
        click = _make_interaction()
        click.data = {"custom_id": view._next_btn.custom_id}
        moving = asyncio.create_task(view._next_clicked(click))
        for _ in range(10):
            await asyncio.sleep(0)
        running = [first, moving]
        if mode == "close":
            running.append(asyncio.create_task(view.on_timeout()))
            for _ in range(10):
                await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(asyncio.gather(*running), 3)

        assert shipped, "no edit was sent"
        percent = {1: "33%", 2: "67%"}
        for indicator, texts in shipped:
            step = next(int(t.split()[1]) for t in texts if t.endswith(" body"))
            assert indicator == [f"Step {step}/3"], shipped
            assert any(t.endswith(percent[step]) for t in texts), shipped


# // ========================================( What a step builder returns )======================================== // #


def _texts(view):
    """Every TextDisplay's text in the view's tree, in order."""
    return [item.content for item in view.walk_children() if isinstance(item, TextDisplay)]


class TestWhatAStepBuilderReturns:
    """A V2 step builder may return one component, a list, a tuple or generator,
    text, or None; a V1 one an Embed, a list of them, or None.

    Anything else reached discord.py, which raised 'expected Item not tuple' or
    "'str' object has no attribute 'to_dict'" from inside the send, naming
    neither the step nor its builder.
    """

    @pytest.mark.parametrize(
        "builder, shown",
        [
            (lambda: (TextDisplay("a"), TextDisplay("b")), ["a", "b"]),
            (lambda: (TextDisplay(c) for c in "ab"), ["a", "b"]),
            (lambda: "plain text", ["plain text"]),
            (lambda: [TextDisplay("a"), "loose text"], ["a", "loose text"]),
            (lambda: None, []),
        ],
        ids=["tuple", "generator", "text", "mixed list", "none"],
    )
    async def test_v2_shapes_render(self, builder, shown):
        view = WizardLayoutView(
            interaction=_make_interaction(), steps=[{"name": "A", "builder": builder}]
        )
        await view.send()
        assert _texts(view) == shown

    @pytest.mark.parametrize(
        "returned, kind", [(42, "int"), ({"a": TextDisplay("x")}, "dict")], ids=["int", "mapping"]
    )
    async def test_v2_refuses_anything_else_naming_the_step(self, returned, kind):
        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": lambda: "a"},
                {"name": "B", "builder": lambda: returned},
            ],
        )
        view._current_step = 1
        view._step_settled = True
        with pytest.raises(
            TypeError,
            match=rf"WizardLayoutView steps\[1\]\.builder\(\) must return V2 components or "
            rf"strings, got {kind}",
        ):
            await view.send()

    async def test_v2_progress_header_may_return_text(self):
        class Texty(WizardLayoutView):
            def build_progress_header(self, visible_indices):
                place = visible_indices.index(self.current_step) + 1
                return f"Step {place} of {len(visible_indices)}"

        view = Texty(
            interaction=_make_interaction(),
            steps=[{"name": "A", "builder": lambda: "a"}, {"name": "B", "builder": lambda: "b"}],
        )
        await view.send()
        assert _texts(view) == ["Step 1 of 2", "a"]

    async def test_v1_a_list_of_embeds_ships_as_embeds(self):
        interaction = _make_interaction()
        view = WizardView(
            interaction=interaction,
            steps=[
                {
                    "name": "A",
                    "builder": lambda: [discord.Embed(title="x"), discord.Embed(title="y")],
                }
            ],
        )
        await view.send()
        embeds = interaction.response.send_message.call_args.kwargs.get("embeds")
        assert [e.title for e in embeds] == ["x", "y"]

    async def test_v1_none_still_removes_the_embed(self):
        """Default parity: a builder returning None edited with embed=None."""
        view = WizardView(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": lambda: discord.Embed(title="a")},
                {"name": "B", "builder": lambda: None},
            ],
        )
        view._current_step = 1
        assert await view._nav_edit_kwargs() == {"embed": None}

    @pytest.mark.parametrize(
        "returned",
        ["plain text", {"embed": discord.Embed()}, [discord.Embed(), "x"]],
        ids=["text", "dict", "mixed list"],
    )
    async def test_v1_refuses_what_is_not_an_embed_naming_the_step(self, returned):
        view = WizardView(
            interaction=_make_interaction(), steps=[{"name": "A", "builder": lambda: returned}]
        )
        with pytest.raises(
            TypeError, match=r"WizardView steps\[0\]\.builder\(\) must return a discord\.Embed"
        ):
            await view.send()

    async def test_v1_more_than_ten_embeds_is_refused(self):
        view = WizardView(
            interaction=_make_interaction(),
            steps=[{"name": "A", "builder": lambda: [discord.Embed() for _ in range(11)]}],
        )
        with pytest.raises(ValueError, match="returned 11 embeds"):
            await view.send()


# // ========================================( The steps a person moves through )======================================== // #


class TestTheStepsAPersonMovesThrough:
    """The wizard opens on its first visible step, and the counter counts the
    steps the person moves through, the step on screen included.

    A first step hidden when the wizard opened was shown anyway, and a step
    hidden by a control on it read 'Step 1/3' with Back enabled.
    """

    def _steps(self, flags, make=lambda name: name.lower()):
        return [
            {"name": "A", "builder": lambda: make("A"), "condition": lambda v: flags["a"]},
            {"name": "B", "builder": lambda: make("B"), "condition": lambda v: flags["b"]},
            {"name": "C", "builder": lambda: make("C"), "condition": lambda v: flags["c"]},
        ]

    async def test_v2_opens_on_the_first_visible_step(self):
        flags = {"a": False, "b": True, "c": True}
        view = WizardLayoutView(interaction=_make_interaction(), steps=self._steps(flags))
        await view.send()
        assert view.current_step == 1
        assert "b" in _texts(view)
        assert view._step_indicator.label == "Step 1/2"
        assert view._back_btn.disabled is True

    async def test_v1_opens_on_the_first_visible_step(self):
        flags = {"a": False, "b": True, "c": True}
        interaction = _make_interaction()
        view = WizardView(
            interaction=interaction,
            steps=self._steps(flags, make=lambda name: discord.Embed(title=name)),
        )
        await view.send()
        assert interaction.response.send_message.call_args.kwargs["embed"].title == "B"
        assert view._step_indicator.label == "Step 1/2"

    async def test_the_start_is_decided_when_the_wizard_is_drawn(self):
        """A condition reads the view as it is at the first render, not at __init__."""
        flags = {"a": True, "b": True, "c": True}
        view = WizardLayoutView(interaction=_make_interaction(), steps=self._steps(flags))
        flags["a"] = False
        await view.send()
        assert view.current_step == 1

    async def test_a_restored_step_is_kept(self):
        flags = {"a": False, "b": True, "c": True}
        view = WizardLayoutView(interaction=_make_interaction(), steps=self._steps(flags))
        view.restore_nav_state({"current_step": 2})
        await view.send()
        assert view.current_step == 2

    async def test_with_no_step_visible_the_first_shows(self):
        flags = {"a": False, "b": False, "c": False}
        view = WizardLayoutView(interaction=_make_interaction(), steps=self._steps(flags))
        await view.send()
        assert view.current_step == 0
        assert view._step_indicator.label == "Step 1/1"
        assert view._next_btn.label == "Finish"

    async def test_a_step_hidden_by_its_own_control_keeps_its_place(self):
        flags = {"a": True, "b": True, "c": True}
        view = WizardLayoutView(interaction=_make_interaction(), steps=self._steps(flags))
        await view.send()
        await view._go_next(_make_interaction())
        assert view.current_step == 1
        flags["b"] = False
        await view.redraw()
        assert view._step_indicator.label == "Step 2/3"
        assert view._back_btn.disabled is False
        assert any(text.endswith("67%") for text in _texts(view))


# // ========================================( A refused step and its reply )======================================== // #


class TestARefusedStepIsExplained:
    """A validator that refuses with no message of its own gets
    ``validation_failed_message``.

    The default reply sent the validator's error as it was, and a bare
    ``False`` has none: Discord refused the empty message (50006), so the
    person pressed Next and saw nothing happen.
    """

    def _wizard(self, validator, **attrs):
        cls = type("Checked", (WizardLayoutView,), dict(attrs))
        return cls(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": lambda: "a", "validator": validator},
                {"name": "B", "builder": lambda: "b"},
            ],
        )

    @pytest.mark.parametrize(
        "answer", [False, (False, None), (False, "")], ids=["bare", "none", "empty"]
    )
    async def test_a_refusal_with_no_message_sends_the_default(self, answer):
        view = self._wizard(lambda: answer)
        interaction = _make_interaction()
        await view._go_next(interaction)
        assert view.current_step == 0
        args, kwargs = interaction.response.send_message.call_args
        assert args[0] == "Finish this step first."
        assert kwargs.get("ephemeral") is True

    async def test_the_validators_own_message_wins(self):
        view = self._wizard(lambda: (False, "Pick a class."))
        interaction = _make_interaction()
        await view._go_next(interaction)
        assert interaction.response.send_message.call_args.args[0] == "Pick a class."

    async def test_the_message_can_be_changed_or_turned_off(self):
        view = self._wizard(lambda: False, validation_failed_message="Not yet.")
        interaction = _make_interaction()
        await view._go_next(interaction)
        assert interaction.response.send_message.call_args.args[0] == "Not yet."

        quiet = self._wizard(lambda: False, validation_failed_message=None)
        interaction = _make_interaction()
        await quiet._go_next(interaction)
        interaction.response.send_message.assert_not_called()

    def test_the_message_must_be_text(self):
        with pytest.raises(TypeError, match="validation_failed_message"):

            class Wrong(WizardLayoutView):
                validation_failed_message = 3


# // ========================================( Misspelled step keys )======================================== // #


class TestAMisspelledStepKeyIsRefused:
    """A step dict key one or two letters off a key the wizard reads is
    refused, naming the key it was probably meant to be.

    The step was let through with the key ignored: a ``"validate"`` step ran
    no check, and a ``"condtion"`` step showed when it should be hidden.
    """

    @pytest.mark.parametrize(
        "key, meant",
        [("validate", "validator"), ("condtion", "condition"), ("build", "builder")],
    )
    def test_a_near_miss_names_the_key(self, key, meant):
        step = {"name": "A", "builder": lambda: "a", key: lambda *a: True}
        if key == "build":
            del step["builder"]
        with pytest.raises(
            TypeError,
            match=rf"WizardLayoutView steps\[0\] has the key '{key}', which is not read\. "
            rf"Did you mean '{meant}'\?",
        ):
            WizardLayoutView(interaction=_make_interaction(), steps=[step])

    def test_a_key_of_your_own_is_kept(self):
        """Step dicts may carry data the builder reads."""
        step = {"name": "A", "builder": lambda: "a", "description": "First", "id": "one"}
        view = WizardLayoutView(interaction=_make_interaction(), steps=[step])
        assert view._steps[0]["description"] == "First"


# // ========================================( A label set on one view )======================================== // #


class TestAnIndicatorLabelSetOnOneView:
    """``set_class_attribute("step_indicator_label", ...)`` is checked as the
    indicator will call it, as the class body is.

    A string raised ``'str' object is not callable`` at the next render, and
    an async label put a coroutine repr on the button.
    """

    def _view(self):
        return WizardLayoutView(
            interaction=_make_interaction(),
            steps=[{"name": "A", "builder": lambda: "a"}, {"name": "B", "builder": lambda: "b"}],
        )

    def test_text_is_refused(self):
        with pytest.raises(TypeError, match="step_indicator_label must be a callable"):
            self._view().set_class_attribute("step_indicator_label", "Phase")

    def test_an_async_label_is_refused(self):
        async def label(current, total):
            return "x"

        with pytest.raises(TypeError, match="step_indicator_label must be synchronous"):
            self._view().set_class_attribute("step_indicator_label", label)

    def test_a_label_that_cannot_take_two_numbers_is_refused(self):
        with pytest.raises(TypeError, match=r"must take \(current, total\)"):
            self._view().set_class_attribute("step_indicator_label", lambda current: "x")

    def test_a_plain_function_is_called_as_it_is(self):
        """An instance attribute does not bind, so (current, total) is right here."""
        view = self._view()
        view.set_class_attribute("step_indicator_label", lambda c, t: f"Part {c} of {t}")
        assert view._resolve_step_label() == "Part 1 of 2"


# // ========================================( steps= read once )======================================== // #


class TestStepsGivenAsAGenerator:
    """``steps=`` from a generator is kept as a list for the rebuild.

    The kwargs snapshot held the spent generator, so the wizard ``pop()`` or
    the Continue rebuilt had no steps.
    """

    def test_the_rebuild_reads_the_same_steps(self):
        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=({"name": n, "builder": (lambda n=n: n)} for n in "ABC"),
        )
        kept = view._init_kwargs["steps"]
        assert isinstance(kept, list) and [s["name"] for s in kept] == ["A", "B", "C"]
        rebuilt = WizardLayoutView(interaction=_make_interaction(), **view._init_kwargs)
        assert rebuilt.step_count == 3

    def test_the_v1_rebuild_reads_the_same_steps(self):
        view = WizardView(
            interaction=_make_interaction(),
            steps=({"name": n, "builder": (lambda n=n: discord.Embed(title=n))} for n in "ABC"),
        )
        kept = view._init_kwargs["steps"]
        assert isinstance(kept, list) and [s["name"] for s in kept] == ["A", "B", "C"]
        rebuilt = WizardView(interaction=_make_interaction(), **view._init_kwargs)
        assert rebuilt.step_count == 3

    def test_a_list_is_kept_as_given(self):
        steps = [{"name": "A", "builder": lambda: "a"}]
        view = WizardLayoutView(interaction=_make_interaction(), steps=steps)
        assert view._init_kwargs["steps"] is steps

    def test_steps_none_beside_a_schema_rebuilds(self):
        """steps=None is left as it was passed, so the rebuild still names one source."""
        from cascadeui import WizardSchema, WizardStep

        class OneStep(WizardSchema):
            def get_steps(self):
                return [WizardStep(name="A", builder=lambda: "a")]

        view = WizardLayoutView(interaction=_make_interaction(), steps=None, schema=OneStep())
        assert view._init_kwargs["steps"] is None
        rebuilt = WizardLayoutView(interaction=_make_interaction(), **view._init_kwargs)
        assert rebuilt.step_count == 1


# // ========================================( Answers travel with the wizard )======================================== // #


class _HelpScreen(StatefulLayoutView):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.add_item(TextDisplay("help"))


class TestAnswersTravelWithTheWizard:
    """``answers`` comes back with the step after ``pop()`` and the Continue.

    ``pop()`` rebuilds the wizard, and only the step index travelled: back
    from a help screen on the review step, the review showed nothing
    collected and Finish would have submitted nothing.
    """

    @staticmethod
    def _survey(seed=None):
        class Survey(WizardLayoutView):
            def __init__(self, *args, **kwargs):
                if seed is not None:
                    self.answers = dict(seed)
                steps = [
                    {"name": "Name", "builder": lambda: "name"},
                    {"name": "Review", "builder": self.build_review},
                ]
                super().__init__(*args, steps=steps, **kwargs)

            def build_review(self):
                return f"review {sorted(self.answers.items())}"

        return Survey

    async def test_answers_come_back_after_a_pop(self):
        view = self._survey()(interaction=_make_interaction(user_id=1, guild_id=100))
        await view.send()
        view.answers["name"] = "Ada"
        await view._go_next(_make_interaction(user_id=1, guild_id=100))
        assert "review [('name', 'Ada')]" in _texts(view)

        child = await view.push(_HelpScreen)
        restored = await child.pop()

        assert restored is not view
        assert restored.current_step == 1
        assert restored.answers == {"name": "Ada"}
        assert "review [('name', 'Ada')]" in _texts(restored)

    async def test_v1_answers_come_back_after_a_pop(self):
        class Survey(WizardView):
            def __init__(self, *args, **kwargs):
                steps = [
                    {"name": "Name", "builder": lambda: discord.Embed(title="name")},
                    {
                        "name": "Review",
                        "builder": lambda: discord.Embed(title=str(sorted(self.answers.items()))),
                    },
                ]
                super().__init__(*args, steps=steps, **kwargs)

        class Help(StatefulView):
            pass

        view = Survey(interaction=_make_interaction(user_id=1, guild_id=100))
        await view.send()
        view.answers["name"] = "Ada"
        await view._go_next(_make_interaction(user_id=1, guild_id=100))

        child = await view.push(Help)
        restored = await child.pop()

        assert restored.current_step == 1
        assert restored.answers == {"name": "Ada"}
        assert restored._message.edit.call_args.kwargs["embed"].title == "[('name', 'Ada')]"

    async def test_a_step_shown_by_an_answer_comes_back(self):
        """The answers are restored before the step, since a condition may read them."""
        steps = [
            {"name": "Race", "builder": lambda: "race"},
            {
                "name": "Elf lore",
                "builder": lambda: "lore",
                "condition": lambda v: v.answers.get("race") == "elf",
            },
            {"name": "Review", "builder": lambda: "review"},
        ]
        view = WizardLayoutView(interaction=_make_interaction(), steps=steps)
        view.restore_nav_state({"current_step": 1, "answers": {"race": "elf"}})
        assert view.current_step == 1

    async def test_answers_set_before_super_are_kept(self):
        view = self._survey(seed={"name": "Ada"})(interaction=_make_interaction())
        assert view.answers == {"name": "Ada"}

    async def test_carried_answers_win_over_the_seed(self):
        view = self._survey(seed={"name": "?", "color": "red"})(
            interaction=_make_interaction(user_id=1, guild_id=100)
        )
        await view.send()
        view.answers["name"] = "Ada"

        child = await view.push(_HelpScreen)
        restored = await child.pop()

        assert restored.answers == {"name": "Ada", "color": "red"}


# // ========================================( A dispatched change redraws the step )======================================== // #


class TestADispatchedChangeRedrawsTheStep:
    """A state change the wizard receives runs the current step's builder again.

    The default ``on_state_changed`` refreshed the tree as it stood, so a change
    the wizard subscribed to reached the store and never the screen.
    """

    async def test_v2_builds_the_step_again(self):
        count = {"n": 0}
        entered = []

        class Wizard(WizardLayoutView):
            subscribed_actions = {"STEP_COUNT_CHANGED"}

            async def on_step_entered(self, step_index):
                entered.append(step_index)

        view = Wizard(
            interaction=_make_interaction(),
            steps=[
                {"name": "Count", "builder": lambda: f"count={count['n']}"},
                {"name": "Done", "builder": lambda: "done"},
            ],
        )
        await view.send()
        assert "count=0" in _texts(view)

        count["n"] = 3
        await get_store().dispatch("STEP_COUNT_CHANGED", {})
        await get_store()._flush_notifications()

        assert "count=3" in _texts(view)
        assert view.current_step == 0
        assert entered == []

    async def test_v1_builds_the_step_again(self):
        count = {"n": 0}

        class Wizard(WizardView):
            subscribed_actions = {"STEP_COUNT_CHANGED"}

        view = Wizard(
            interaction=_make_interaction(),
            steps=[
                {"name": "Count", "builder": lambda: discord.Embed(title=f"count={count['n']}")},
                {"name": "Done", "builder": lambda: discord.Embed(title="done")},
            ],
        )
        await view.send()

        count["n"] = 3
        await get_store().dispatch("STEP_COUNT_CHANGED", {})
        await get_store()._flush_notifications()

        assert view._message.edit.call_args.kwargs["embed"].title == "count=3"


class TestAStepsTextIsACard:
    """A V2 step builder's text shows inside the wizard's one card, in the
    theme's accent, whether it returns the text alone or in a list. 3.14.2
    drew the text alone with no box."""

    @staticmethod
    def _gold():
        from cascadeui.theming.core import Theme

        return Theme("gold", {"accent_colour": discord.Color.gold()})

    @staticmethod
    def _holding(view, text):
        return [
            item
            for item in view.children
            if isinstance(item, Container)
            and any(getattr(c, "content", None) == text for c in item.children)
        ]

    async def test_text_alone_or_in_a_list_joins_the_steps_card(self):
        cls = type("_Steps", (WizardLayoutView,), {"theme": self._gold()})
        view = cls(
            interaction=_make_interaction(),
            steps=[
                {"name": "A", "builder": lambda: "alone"},
                {"name": "B", "builder": lambda: ["listed"]},
            ],
        )
        await view.send()

        [card] = self._holding(view, "alone")
        assert card.accent_colour == discord.Color.gold()

        view._message = MagicMock(id=1)
        view._message.edit = AsyncMock()
        view._current_step = 1
        await view._refresh_wizard()

        # Listed text gets no card of its own: it joins the progress card,
        # under the step's heading, as a plain TextDisplay.
        [joined] = self._holding(view, "listed")
        assert joined.children[0].content == "### B"
        assert any(
            isinstance(item, TextDisplay) and item.content == "listed" for item in joined.children
        )


# // ========================================( A step validator of None )======================================== // #


class TestAStepValidatorOfNone:
    """``"validator": None`` in a step dict passed construction and raised
    ``TypeError`` on the Next click, so the person could not move on."""

    @pytest.mark.parametrize("cls", [WizardView, WizardLayoutView], ids=["V1", "V2"])
    async def test_next_moves_on(self, cls):
        view = cls(
            interaction=_make_interaction(),
            steps=[{"name": "A", "validator": None}, {"name": "B"}],
        )
        view.refresh = AsyncMock()
        click = _make_interaction()
        click.data = {"custom_id": view._next_btn.custom_id}

        await view._next_btn.callback(click)

        assert view.current_step == 1


class TestAStepValidatorReturningAValidationResult:
    """A step validator may return what a field validator returns, a
    ``ValidationResult``; it raised ``TypeError`` on the Next click."""

    @staticmethod
    def _wizard(result):
        failed = []

        class _Checked(WizardLayoutView):
            async def on_validation_failed(self, step, error, interaction):
                failed.append(error)

        view = _Checked(
            interaction=_make_interaction(),
            steps=[{"name": "A", "validator": lambda: result}, {"name": "B"}],
        )
        view.refresh = AsyncMock()
        return view, failed

    async def _next(self, view):
        click = _make_interaction()
        click.data = {"custom_id": view._next_btn.custom_id}
        await view._next_btn.callback(click)

    async def test_a_failing_result_stops_the_step_with_its_message(self):
        from cascadeui.validation import ValidationResult

        view, failed = self._wizard(ValidationResult(False, "Pick a class first."))
        await self._next(view)

        assert view.current_step == 0
        assert failed == ["Pick a class first."]

    async def test_a_passing_result_moves_on(self):
        from cascadeui.validation import ValidationResult

        view, failed = self._wizard(ValidationResult(True))
        await self._next(view)

        assert view.current_step == 1
        assert failed == []


# // ========================================( Conditions read before the subclass is ready )======================================== // #


def _condition_records(caplog):
    return [
        r.levelname
        for r in caplog.records
        if r.name.startswith("cascadeui") and "Step condition" in r.getMessage()
    ]


def _wizard_reading_mode(*, sets_mode):
    class _ModeWizard(WizardLayoutView):
        def __init__(self, **kwargs):
            super().__init__(
                steps=[
                    {"name": "A"},
                    {"name": "B", "condition": lambda v: v.mode == "advanced"},
                    {"name": "C"},
                ],
                **kwargs,
            )
            if sets_mode:
                self.mode = "basic"

    return _ModeWizard(interaction=_make_interaction())


class TestAConditionReadingStateSetAfterInit:
    """A condition reading an attribute the subclass sets after
    ``super().__init__()`` logged a WARNING per step on every construction,
    for a step the first render then hid."""

    async def test_construction_logs_at_debug_and_the_render_hides_the_step(self, caplog):
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        view = _wizard_reading_mode(sets_mode=True)
        assert _condition_records(caplog) and set(_condition_records(caplog)) == {"DEBUG"}

        caplog.clear()
        await view.send()

        assert _condition_records(caplog) == []
        assert view._step_indicator.label == "Step 1/2"

    async def test_a_condition_that_keeps_raising_is_an_error_at_the_render(self, caplog):
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        view = _wizard_reading_mode(sets_mode=False)
        caplog.clear()

        await view.send()

        assert "ERROR" in _condition_records(caplog)


class TestARenderReadsEachConditionOnce:
    """One render read every step condition for the label, then again for the
    Back button, the Next or Finish button, and the last-step check: 13 reads
    for five steps, 46 for twenty. A condition is read once per render, so the
    nav row and the step count also agree with each other."""

    @pytest.mark.parametrize("cls", [WizardLayoutView, WizardView], ids=["v2", "v1"])
    async def test_a_redraw_reads_each_condition_once(self, cls):
        from cascadeui.testing import stub_interaction

        reads = []

        def shown(view):
            reads.append(1)
            return True

        def builder(index):
            if cls is WizardView:
                return lambda: discord.Embed(title=f"step {index}")
            return lambda: f"step {index}"

        steps = [{"name": f"s{i}", "builder": builder(i), "condition": shown} for i in range(5)]
        view = cls(
            steps=steps,
            interaction=stub_interaction(type=discord.InteractionType.application_command),
        )
        await view.send()
        reads.clear()

        await view.redraw()

        assert 0 < len(reads) <= len(steps)


class TestShowStep:
    """A wizard had no public move: a jump was the private pair
    ``_current_step = n`` and ``redraw()``, which raised IndexError past the
    last step and drew the last step under "Step 1/5" for -1."""

    @staticmethod
    def _wizard(kind, log, *, names=("A", "B", "C", "D"), hidden=False):
        def builder_for(index, name):
            async def build():
                log.append(("build", index))
                if kind == "v1":
                    return discord.Embed(title=name)
                return TextDisplay(name)

            return build

        def validator_for(index):
            def validate():
                log.append(("validate", index))
                return False, "no"

            return validate

        steps = []
        for index, name in enumerate(names):
            step = {
                "name": name,
                "builder": builder_for(index, name),
                "validator": validator_for(index),
            }
            if index == 2:
                step["condition"] = lambda view: not view.hide
            steps.append(step)

        base = WizardView if kind == "v1" else WizardLayoutView

        class Wiz(base):
            hide = hidden

            async def on_step_exited(self, step_index):
                log.append(("exit", step_index, self.current_step))

            async def on_step_entered(self, step_index):
                log.append(("enter", step_index, self.current_step))

        return Wiz(interaction=_make_interaction(), steps=steps)

    @staticmethod
    def _sent(view, *, edit=None):
        message = MagicMock(id=1)
        message.edit = edit or AsyncMock(return_value=message)
        view._message = message
        view._step_settled = True
        return view

    @staticmethod
    def _built(log):
        return [entry[1] for entry in log if entry[0] == "build"]

    @pytest.fixture(params=["v1", "v2"])
    def kind(self, request):
        return request.param

    async def test_a_jump_draws_the_step_named(self, kind):
        log = []
        view = self._sent(self._wizard(kind, log))

        assert await view.show_step(2) is RenderOutcome.RENDERED
        assert view.current_step == 2
        assert self._built(log)[-1] == 2
        assert view._next_btn.custom_id == "wizard_next:2"

    async def test_a_step_can_be_named(self, kind):
        log = []
        view = self._sent(self._wizard(kind, log))

        await view.show_step("D")

        assert view.current_step == 3

    async def test_the_hooks_run_in_a_clicks_order(self, kind):
        log = []
        view = self._sent(self._wizard(kind, log))

        await view.show_step(2)

        assert [entry for entry in log if entry[0] != "build"] == [
            ("exit", 0, 0),
            ("enter", 2, 2),
        ]

    async def test_notify_false_calls_no_hook(self, kind):
        log = []
        view = self._sent(self._wizard(kind, log))

        await view.show_step(2, notify=False)

        assert [entry for entry in log if entry[0] in ("exit", "enter")] == []
        assert view.current_step == 2

    async def test_the_step_on_screen_is_drawn_again_with_no_hook(self, kind):
        log = []
        view = self._sent(self._wizard(kind, log))

        assert await view.show_step(0) is RenderOutcome.RENDERED

        assert self._built(log) == [0]
        assert [entry for entry in log if entry[0] in ("exit", "enter")] == []

    async def test_no_validator_runs(self, kind):
        log = []
        view = self._sent(self._wizard(kind, log))

        await view.show_step(3)
        await view.show_step(1)

        assert [entry for entry in log if entry[0] == "validate"] == []
        assert view.current_step == 1

    async def test_a_hidden_step_is_shown(self, kind):
        log = []
        view = self._sent(self._wizard(kind, log, hidden=True))

        await view.show_step(2)

        assert view.current_step == 2
        assert self._built(log)[-1] == 2

    async def test_a_hidden_step_named_before_the_send_opens_the_wizard(self, kind):
        log = []
        view = self._wizard(kind, log, hidden=True)

        assert await view.show_step(2) is RenderOutcome.NO_MESSAGE
        await view.send()

        assert view.current_step == 2
        assert self._built(log)[-1] == 2

    async def test_a_closed_wizard_moves_nothing(self, kind):
        log = []
        view = self._sent(self._wizard(kind, log))
        view.stop()
        view.state_store._unsubscribe(view.id)

        assert await view.show_step(2) is RenderOutcome.CLOSED

        assert view.current_step == 0
        assert log == []

    async def test_a_jump_whose_edit_never_lands_stays_on_the_step_shown(self, kind):
        log = []
        edit = AsyncMock(side_effect=aiohttp.ClientConnectionError("gone"))
        view = self._sent(self._wizard(kind, log), edit=edit)

        await view.show_step(2)

        assert view.current_step == 0
        assert view._next_btn.custom_id == "wizard_next:0"

    @pytest.mark.parametrize(
        "step, error, words",
        [
            (4, ValueError, "step 4 is out of range; this wizard has steps 0 to 3"),
            (-1, ValueError, "step -1 is out of range"),
            ("Z", ValueError, "no step is named 'Z'"),
            (True, TypeError, "must be an int index or a step name, got bool"),
            (1.0, TypeError, "got float"),
        ],
        ids=["past", "negative", "unknown", "bool", "float"],
    )
    async def test_a_step_it_cannot_name_is_refused_before_anything_moves(
        self, kind, step, error, words
    ):
        log = []
        view = self._sent(self._wizard(kind, log))

        with pytest.raises(error, match=words):
            await view.show_step(step)

        assert view.current_step == 0
        assert log == []

    async def test_a_name_two_steps_share_is_refused(self, kind):
        log = []
        view = self._sent(self._wizard(kind, log, names=("A", "B", "B", "D")))

        with pytest.raises(ValueError, match=r"2 steps are named 'B' \(indexes \[1, 2\]\)"):
            await view.show_step("B")

        assert view.current_step == 0
        assert log == []

    async def test_a_click_drawn_for_the_step_left_is_dropped(self, kind):
        log = []
        view = self._sent(self._wizard(kind, log))
        await view.show_step(2)
        log.clear()

        click = _make_interaction(message=view._message)
        click.data = {"custom_id": "wizard_next:0"}
        await view._next_clicked(click)

        assert view.current_step == 2
        assert log == []

    async def test_a_jump_from_a_step_builder_is_refused(self, kind):
        """Drawn inside the builder's own draw, the jump left the cursor on the
        new step under the old step's buttons, so the next Next was dropped as
        drawn for another step and the wizard could not move."""
        log = []
        view = self._sent(self._wizard(kind, log))
        builder = view._steps[1]["builder"]

        async def jumps():
            await view.show_step(3)
            return await builder()

        view._steps[1]["builder"] = jumps

        with pytest.raises(RuntimeError, match=r"show_step\(\) was called from a step's builder"):
            await view.show_step(1)

        assert view.current_step == 0
        assert view._next_btn.custom_id == "wizard_next:0"

    async def test_a_jump_from_on_step_entered_redirects(self, kind):
        log = []
        view = self._sent(self._wizard(kind, log))

        async def on_step_entered(step_index):
            if step_index == 1:
                await view.show_step(3)

        view.on_step_entered = on_step_entered

        await view.show_step(1)

        assert view.current_step == 3
        assert view._next_btn.custom_id == "wizard_finish:3"
