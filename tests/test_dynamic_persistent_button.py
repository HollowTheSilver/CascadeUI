"""Tests for ``cascadeui.components.base.DynamicPersistentButton``.

Covers the primitive's contracts:

- Subclass registration into ``_dynamic_button_classes`` at class-
  definition time via ``__init_subclass__``.
- ``discord.py``'s ``template=`` requirement is enforced on every
  subclass; there is no "abstract intermediate base" pattern.
- Default ``from_custom_id`` extracts and snowflake-coerces captures.
- ``callback`` binds ``_CURRENT_INTERACTION`` during ``on_click``.
- Bot registration rides the persistent-view reattach pass: driven by
  ``PersistenceMiddleware.initialize``, re-driven by
  ``PersistenceManager.reattach`` for late-imported subclasses.
"""

# // ========================================( Modules )======================================== // #


import asyncio
import functools
import logging
import re
import time
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cascadeui.components.base import (
    _SNOWFLAKE_CAPTURES,
    DynamicPersistentButton,
    _dynamic_button_classes,
    _dynamic_clicks_in_flight,
)
from cascadeui.state.store import _CURRENT_INTERACTION

# // ========================================( Fixtures )======================================== // #


@pytest.fixture
def clean_registry():
    """Snapshot ``_dynamic_button_classes`` and the click hold, and restore both after each test.

    Test classes defined inside a test function accumulate into the
    module-level registry; without this snapshot, later tests would see
    classes defined by earlier tests and the registration assertions
    would drift. A click a test leaves held would otherwise drop the
    next test's first click on the same button.
    """
    snapshot = dict(_dynamic_button_classes)
    held = dict(_dynamic_clicks_in_flight)
    yield
    _dynamic_button_classes.clear()
    _dynamic_button_classes.update(snapshot)
    _dynamic_clicks_in_flight.clear()
    _dynamic_clicks_in_flight.update(held)


@pytest.fixture
def role_registries():
    """Snapshot the roles panel's registries, which a panel class fills when defined."""
    from cascadeui.views.patterns import roles

    categories = dict(roles._role_category_registry)
    classes = dict(roles._role_view_class_registry)
    yield
    roles._role_category_registry.clear()
    roles._role_category_registry.update(categories)
    roles._role_view_class_registry.clear()
    roles._role_view_class_registry.update(classes)


def _build_match(template: str, custom_id: str) -> re.Match:
    """Compile *template* and return the match against *custom_id*.

    Mirrors how discord.py's dispatcher produces the ``match`` argument
    passed to ``from_custom_id``.
    """
    m = re.match(template, custom_id)
    assert m is not None, f"template {template!r} did not match {custom_id!r}"
    return m


# // ========================================( Subclass Registration )======================================== // #


class TestSubclassRegistration:
    """Subclasses auto-register into the module-level registry."""

    def test_subclass_registers(self, clean_registry):
        class _ConcreteButton(
            DynamicPersistentButton,
            template=r"concrete:(?P<role_id>[0-9]+)",
        ):
            def __init__(self, *, role_id: int):
                super().__init__(
                    discord.ui.Button(
                        label="x",
                        custom_id=f"concrete:{role_id}",
                        style=discord.ButtonStyle.primary,
                    )
                )
                self.role_id = role_id

        key = f"{_ConcreteButton.__module__}.{_ConcreteButton.__qualname__}"
        assert key in _dynamic_button_classes
        assert _dynamic_button_classes[key] is _ConcreteButton

    def test_base_class_itself_not_in_registry(self, clean_registry):
        # __init_subclass__ runs for subclasses, not for the declaring
        # class. DynamicPersistentButton's never-match sentinel template
        # satisfies discord.py's requirement but the class is never added
        # to the registry because its own __init_subclass__ does not fire
        # on itself.
        assert not any(cls is DynamicPersistentButton for cls in _dynamic_button_classes.values())

    def test_missing_template_kwarg_rejected_by_discord_py(self, clean_registry):
        # discord.py enforces template= on every DynamicItem subclass at
        # class-definition time. This confirms the library's contract
        # lines up with the upstream constraint -- there is no
        # "abstract intermediate base" pattern available.
        with pytest.raises(TypeError, match="template"):

            class _MissingTemplate(DynamicPersistentButton):  # noqa: F841
                pass

    def test_non_positive_auto_defer_delay_rejected(self, clean_registry):
        with pytest.raises(ValueError, match="auto_defer_delay"):

            class _BadDelay(
                DynamicPersistentButton,
                template=r"baddelay:(?P<role_id>[0-9]+)",
            ):
                auto_defer_delay = -5

    def test_qualified_key_prevents_bare_name_collision(self, clean_registry):
        # The registry key includes module + qualname so two classes
        # with the same bare name in different module paths do not
        # clobber each other.
        class _NamedButton(
            DynamicPersistentButton,
            template=r"named:(?P<role_id>[0-9]+)",
        ):
            def __init__(self, *, role_id: int):
                super().__init__(
                    discord.ui.Button(
                        label="n",
                        custom_id=f"named:{role_id}",
                        style=discord.ButtonStyle.primary,
                    )
                )
                self.role_id = role_id

        key = f"{_NamedButton.__module__}.{_NamedButton.__qualname__}"
        assert "TestSubclassRegistration" in key, "qualname must include enclosing class"


# // ========================================( from_custom_id Coercion )======================================== // #


class TestFromCustomIdCoercion:
    """Default ``from_custom_id`` extracts captures and coerces snowflakes."""

    async def test_role_id_coerced_to_int(self, clean_registry):
        class _RoleButton(
            DynamicPersistentButton,
            template=r"role:(?P<role_id>[0-9]+)",
        ):
            def __init__(self, *, role_id: int):
                super().__init__(
                    discord.ui.Button(
                        label="r", custom_id=f"role:{role_id}", style=discord.ButtonStyle.primary
                    )
                )
                self.role_id = role_id

        match = _build_match(r"role:(?P<role_id>[0-9]+)", "role:123456789")
        item = MagicMock()
        item.custom_id = "role:123456789"
        interaction = MagicMock()

        instance = await _RoleButton.from_custom_id(interaction, item, match)

        assert isinstance(instance, _RoleButton)
        assert instance.role_id == 123456789
        assert isinstance(instance.role_id, int)

    async def test_snowflake_capture_set_pins_canonical_names(self, clean_registry):
        # _SNOWFLAKE_CAPTURES is the contract for which named groups get
        # int-coerced in from_custom_id. Pin the set to its canonical
        # five names so adding a new snowflake-shaped name without
        # extending the set is caught.
        assert _SNOWFLAKE_CAPTURES == {
            "user_id",
            "guild_id",
            "channel_id",
            "role_id",
            "message_id",
        }

    async def test_non_snowflake_capture_preserved_as_string(self, clean_registry):
        class _CategoryButton(
            DynamicPersistentButton,
            template=r"cat:(?P<category>[a-z_]+):(?P<role_id>[0-9]+)",
        ):
            def __init__(self, *, category: str, role_id: int):
                super().__init__(
                    discord.ui.Button(
                        label="c",
                        custom_id=f"cat:{category}:{role_id}",
                        style=discord.ButtonStyle.primary,
                    )
                )
                self.category = category
                self.role_id = role_id

        match = _build_match(r"cat:(?P<category>[a-z_]+):(?P<role_id>[0-9]+)", "cat:mod_staff:42")
        item = MagicMock()
        item.custom_id = "cat:mod_staff:42"
        interaction = MagicMock()

        instance = await _CategoryButton.from_custom_id(interaction, item, match)

        assert instance.category == "mod_staff"
        assert isinstance(instance.category, str)
        assert instance.role_id == 42
        assert isinstance(instance.role_id, int)


# // ========================================( callback / on_click )======================================== // #


class TestCallbackContextVar:
    """``callback`` binds ``_CURRENT_INTERACTION`` around ``on_click``."""

    async def test_current_interaction_bound_during_on_click(self, clean_registry):
        captured = {}

        class _BindingButton(
            DynamicPersistentButton,
            template=r"bind:(?P<role_id>[0-9]+)",
        ):
            def __init__(self, *, role_id: int):
                super().__init__(
                    discord.ui.Button(
                        label="b", custom_id=f"bind:{role_id}", style=discord.ButtonStyle.primary
                    )
                )
                self.role_id = role_id

            async def on_click(self, interaction):
                captured["live"] = _CURRENT_INTERACTION.get()

        # Baseline: contextvar is None before the callback fires so
        # the binding is detectable and the reset is verifiable after.
        reset_token = _CURRENT_INTERACTION.set(None)
        try:
            instance = _BindingButton(role_id=99)
            interaction = MagicMock()
            await instance.callback(interaction)
            assert captured["live"] is interaction
            assert _CURRENT_INTERACTION.get() is None, "contextvar must reset after callback"
        finally:
            _CURRENT_INTERACTION.reset(reset_token)

    async def test_a_stalled_render_ships_once_the_click_is_answered(self, clean_registry):
        """A render abandoned on a stall waited for the view's next render."""
        import asyncio

        from helpers import RenderableLayoutView, make_interaction

        class _Slow(RenderableLayoutView):
            auto_defer_delay = 1.5

        view = _Slow(interaction=make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        class _RenderingButton(
            DynamicPersistentButton,
            template=r"render:(?P<role_id>[0-9]+)",
        ):
            def __init__(self, *, role_id: int):
                super().__init__(
                    discord.ui.Button(
                        label="g", custom_id=f"render:{role_id}", style=discord.ButtonStyle.primary
                    )
                )
                self.role_id = role_id

            async def on_click(self, interaction):
                await view.refresh()

        async def _stall_forever(*args, **kwargs):
            await asyncio.sleep(60)

        interaction = make_interaction(message=view._message)
        interaction.response.edit_message = AsyncMock(side_effect=_stall_forever)

        await _RenderingButton(role_id=1).callback(interaction)

        interaction.response.defer.assert_awaited_once()
        view._message.edit.assert_awaited_once()

    async def test_a_stalled_render_ships_when_on_click_raises_after_it(self, clean_registry):
        import asyncio

        from helpers import RenderableLayoutView, make_interaction

        class _Slow(RenderableLayoutView):
            auto_defer_delay = 1.5

        view = _Slow(interaction=make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        class _RaisingAfterRender(
            DynamicPersistentButton,
            template=r"after:(?P<role_id>[0-9]+)",
        ):
            def __init__(self, *, role_id: int):
                super().__init__(
                    discord.ui.Button(
                        label="a", custom_id=f"after:{role_id}", style=discord.ButtonStyle.primary
                    )
                )
                self.role_id = role_id

            async def on_click(self, interaction):
                await view.refresh()
                raise RuntimeError("after the render")

        async def _stall_forever(*args, **kwargs):
            await asyncio.sleep(60)

        interaction = make_interaction(message=view._message)
        interaction.response.edit_message = AsyncMock(side_effect=_stall_forever)

        with pytest.raises(RuntimeError, match="after the render"):
            await _RaisingAfterRender(role_id=1).callback(interaction)

        view._message.edit.assert_awaited_once()

    async def test_context_resets_even_on_on_click_exception(self, clean_registry):
        class _RaisingButton(
            DynamicPersistentButton,
            template=r"raise:(?P<role_id>[0-9]+)",
        ):
            def __init__(self, *, role_id: int):
                super().__init__(
                    discord.ui.Button(
                        label="r", custom_id=f"raise:{role_id}", style=discord.ButtonStyle.primary
                    )
                )
                self.role_id = role_id

            async def on_click(self, interaction):
                raise RuntimeError("boom")

        reset_token = _CURRENT_INTERACTION.set(None)
        try:
            instance = _RaisingButton(role_id=1)
            interaction = MagicMock()
            with pytest.raises(RuntimeError, match="boom"):
                await instance.callback(interaction)
            assert _CURRENT_INTERACTION.get() is None, "contextvar must reset on exception"
        finally:
            _CURRENT_INTERACTION.reset(reset_token)


# // ========================================( Timeout )======================================== // #


class TestAClickPutsOffTheViewsTimeout:
    """A dynamic button's click reaches its class, never the view that drew
    it, so the view timed out counting from its last edit while its buttons
    were in use."""

    async def test_a_click_restarts_the_count_of_the_view_on_its_message(self, clean_registry):
        from helpers import RenderableLayoutView, make_interaction

        class _CountedButton(
            DynamicPersistentButton,
            template=r"counted:(?P<role_id>[0-9]+)",
        ):
            def __init__(self, *, role_id: int):
                super().__init__(
                    discord.ui.Button(
                        label="c", custom_id=f"counted:{role_id}", style=discord.ButtonStyle.primary
                    )
                )
                self.role_id = role_id

            async def on_click(self, interaction):
                pass

        shown = RenderableLayoutView(interaction=make_interaction(), timeout=60)
        other = RenderableLayoutView(interaction=make_interaction(), timeout=60)
        for view, message_id in ((shown, 4001), (other, 4002)):
            await view.send()
            view._message = MagicMock(id=message_id)
            view._BaseView__timeout_expiry = 0.0  # long past

        before = time.monotonic()
        await _CountedButton(role_id=1).callback(make_interaction(message=shown._message))

        assert before + 60 <= shown._BaseView__timeout_expiry <= time.monotonic() + 60
        assert other._BaseView__timeout_expiry == 0.0
        await shown.exit()
        await other.exit()

    async def test_a_click_on_a_private_panel_becomes_its_token(self, clean_registry):
        """The click is answered as an update, so its token reaches the panel's message."""
        from helpers import RenderableLayoutView, make_interaction

        class _HandedButton(
            DynamicPersistentButton,
            template=r"handed:(?P<role_id>[0-9]+)",
        ):
            def __init__(self, *, role_id: int):
                super().__init__(
                    discord.ui.Button(
                        label="h", custom_id=f"handed:{role_id}", style=discord.ButtonStyle.primary
                    )
                )

            async def on_click(self, interaction):
                pass

        panel = RenderableLayoutView(interaction=make_interaction())
        await panel.send(ephemeral=True)
        click = make_interaction(message=panel._message)

        await _HandedButton(role_id=1).callback(click)

        assert panel._handle is click
        await panel.exit()


class TestADynamicButtonDropsADoubleClick:
    """A user's second click on a dynamic button while their first was still
    handled ran ``on_click`` twice: a claim made twice, a toggle turned back."""

    @staticmethod
    def _button(allow=False, answer=None):
        gate = asyncio.Event()
        runs = []

        class _Gated(DynamicPersistentButton, template=r"gated:(?P<role_id>[0-9]+)"):
            allow_double_click = allow

            def __init__(self, *, role_id: int):
                super().__init__(
                    discord.ui.Button(
                        label="g", custom_id=f"gated:{role_id}", style=discord.ButtonStyle.primary
                    )
                )

            async def on_click(self, interaction):
                runs.append(interaction.user.id)
                if answer is not None:
                    await getattr(interaction.response, answer)()
                await gate.wait()

        return _Gated, gate, runs

    async def _clicks(self, cls, gate, runs, first, second):
        from helpers import until

        running = asyncio.create_task(cls(role_id=1).callback(first))
        await until(lambda: runs)
        queued = asyncio.create_task(cls(role_id=1).callback(second))
        for _ in range(5):
            await asyncio.sleep(0)
        gate.set()
        await asyncio.wait_for(asyncio.gather(running, queued), 5)

    async def test_the_second_click_is_dropped_and_acknowledged(self, clean_registry):
        from helpers import make_interaction

        cls, gate, runs = self._button()
        second = make_interaction(user_id=5)

        await self._clicks(cls, gate, runs, make_interaction(user_id=5), second)

        assert runs == [5]
        second.response.defer.assert_awaited()

    async def test_another_users_click_runs(self, clean_registry):
        from helpers import make_interaction

        cls, gate, runs = self._button()

        await self._clicks(
            cls, gate, runs, make_interaction(user_id=5), make_interaction(user_id=6)
        )

        assert runs == [5, 6]

    @pytest.mark.parametrize("second_message, expected", [(222, [5, 5]), (111, [5])])
    async def test_the_same_button_on_another_message_takes_its_own_click(
        self, clean_registry, second_message, expected
    ):
        """The hold was keyed by user and custom_id alone, so one user's click
        on another post of the button (a second ticket's Close, the panel
        posted in another channel) was dropped while their click on the first
        post was still being handled, and its action never ran."""
        from helpers import make_interaction

        cls, gate, runs = self._button()

        await self._clicks(
            cls,
            gate,
            runs,
            make_interaction(user_id=5, message=MagicMock(id=111)),
            make_interaction(user_id=5, message=MagicMock(id=second_message)),
        )

        assert runs == expected

    async def test_allow_double_click_runs_every_click(self, clean_registry):
        from helpers import make_interaction

        cls, gate, runs = self._button(allow=True)

        await self._clicks(
            cls, gate, runs, make_interaction(user_id=5), make_interaction(user_id=5)
        )

        assert runs == [5, 5]

    @pytest.mark.parametrize(
        "answer, runs_expected",
        [
            ("send_modal", [5, 5]),
            ("send_message", [5, 5]),
            ("edit_message", [5, 5]),
            ("launch_activity", [5, 5]),
            ("defer", [5]),
        ],
    )
    async def test_a_click_after_the_first_showed_the_user_something_runs(
        self, clean_registry, answer, runs_expected
    ):
        """An on_click that opens a modal and waits for it never ends when the
        modal is dismissed (Discord reports nothing), so the hold kept that
        user's clicks on the id dropped, on every post of the panel, until the
        bot restarted. A deferral shows nothing."""
        from helpers import make_interaction

        cls, gate, runs = self._button(answer=answer)

        await self._clicks(
            cls, gate, runs, make_interaction(user_id=5), make_interaction(user_id=5)
        )

        assert runs == runs_expected

    async def test_a_click_that_replied_after_its_ack_lets_the_next_run(self, clean_registry):
        """A reply sent through respond_safe once the button's backstop had
        deferred went out as a followup, which leaves the response type at the
        defer, so that user's next click was dropped while the first still ran."""
        from helpers import make_interaction, until

        from cascadeui.utils.responses import respond_safe

        gate = asyncio.Event()
        replied = asyncio.Event()
        runs = []

        class _Asking(DynamicPersistentButton, template=r"asking:(?P<role_id>[0-9]+)"):
            auto_defer_delay = 0.01

            def __init__(self, *, role_id: int):
                super().__init__(
                    discord.ui.Button(
                        label="a", custom_id=f"asking:{role_id}", style=discord.ButtonStyle.primary
                    )
                )

            async def on_click(self, interaction):
                runs.append(interaction.user.id)
                await until(lambda: interaction.response.is_done())
                await respond_safe(interaction, "Type your answer below.", ephemeral=True)
                replied.set()
                await gate.wait()

        def click():
            interaction = make_interaction(user_id=5)
            interaction.followup.send = AsyncMock()
            return interaction

        running = asyncio.create_task(_Asking(role_id=1).callback(click()))
        await asyncio.wait_for(replied.wait(), 5)
        again = asyncio.create_task(_Asking(role_id=1).callback(click()))
        for _ in range(5):
            await asyncio.sleep(0)
        gate.set()
        await asyncio.wait_for(asyncio.gather(running, again), 5)

        assert runs == [5, 5]

    def test_a_click_destroyed_with_its_loop_holds_nothing(self, clean_registry):
        """A click whose loop closed without cancelling it runs no cleanup, so
        its entry in the module-level hold stayed, and that user's clicks on
        the id in the next loop (a restart in the same process) were dropped."""
        from helpers import make_interaction

        cls, _, _ = self._button()
        loop = asyncio.new_event_loop()

        async def start():
            asyncio.get_running_loop().create_task(
                cls(role_id=1).callback(make_interaction(user_id=5))
            )
            for _ in range(10):
                await asyncio.sleep(0)

        loop.run_until_complete(start())
        loop.close()
        for task in asyncio.all_tasks(loop):
            task._log_destroy_pending = False  # destroyed with its loop, by design here
            task.get_coro().close()

        again, gate, runs = self._button()

        async def restart():
            gate.set()
            await again(role_id=1).callback(make_interaction(user_id=5))

        asyncio.run(restart())
        assert runs == [5]

    async def test_a_click_after_the_first_finished_runs(self, clean_registry):
        from helpers import make_interaction

        cls, gate, runs = self._button()
        gate.set()

        await cls(role_id=1).callback(make_interaction(user_id=5))
        await cls(role_id=1).callback(make_interaction(user_id=5))

        assert runs == [5, 5]

    def test_a_setting_that_is_not_a_bool_is_refused(self, clean_registry):
        with pytest.raises(TypeError, match="allow_double_click must be a bool, got str"):

            class _Wrong(DynamicPersistentButton, template=r"wrong:(?P<role_id>[0-9]+)"):
                allow_double_click = "yes"


# // ========================================( Bot Registration )======================================== // #


class TestBotRegistration:
    """The reattach pass registers subclasses with the bot.

    ``PersistenceMiddleware.initialize`` drives the initial pass;
    ``PersistenceManager.reattach`` re-drives it so subclasses imported
    after initialize still route clicks.
    """

    async def test_add_dynamic_items_called_with_registered_subclasses(self, clean_registry):
        # Declare a fresh subclass the middleware should register.
        class _RegBotButton(
            DynamicPersistentButton,
            template=r"regbot:(?P<role_id>[0-9]+)",
        ):
            def __init__(self, *, role_id: int):
                super().__init__(
                    discord.ui.Button(
                        label="rb",
                        custom_id=f"regbot:{role_id}",
                        style=discord.ButtonStyle.primary,
                    )
                )
                self.role_id = role_id

        from cascadeui.persistence.backends.memory import InMemoryBackend
        from cascadeui.state.middleware.persistence import PersistenceMiddleware
        from cascadeui.state.singleton import get_store

        # ``add_dynamic_items`` is the contract under test; let the
        # middleware's initialize pipeline drive the call.
        # ``spec=discord.Client`` satisfies the constructor's isinstance
        # check and auto-vivifies ``add_dynamic_items`` (which exists
        # on Client). Pre-flagging the cleanup listener as installed
        # short-circuits ``_install_message_cleanup`` before it
        # tries to call ``bot.listen`` (which is on commands.Bot, not
        # Client, and would raise AttributeError on the spec'd mock).
        bot = MagicMock(spec=discord.Client)
        store = get_store()
        store._cleanup_listener_bots.add(bot)

        middleware = PersistenceMiddleware(backend=InMemoryBackend(), bot=bot)
        await middleware.initialize(store)

        bot.add_dynamic_items.assert_called_once()
        passed_classes = bot.add_dynamic_items.call_args.args
        assert _RegBotButton in passed_classes

    async def test_reattach_re_drives_late_registered_subclass(self, clean_registry):
        # A subclass imported AFTER initialize() lands in the module
        # registry but missed the initial add_dynamic_items pass; its
        # clicks would never route. reattach() must re-drive registration
        # with the late class included -- the same recovery the view path
        # gets for late-imported PersistentView classes.
        from cascadeui.persistence.backends.memory import InMemoryBackend
        from cascadeui.state.middleware.persistence import PersistenceMiddleware
        from cascadeui.state.singleton import get_store

        bot = MagicMock(spec=discord.Client)
        store = get_store()
        store._cleanup_listener_bots.add(bot)

        middleware = PersistenceMiddleware(backend=InMemoryBackend(), bot=bot)
        await middleware.initialize(store)
        bot.add_dynamic_items.assert_called_once()

        # Defined after initialize: stands in for a cog loaded later.
        class _LateButton(
            DynamicPersistentButton,
            template=r"late:(?P<role_id>[0-9]+)",
        ):
            def __init__(self, *, role_id: int):
                super().__init__(
                    discord.ui.Button(
                        label="lt",
                        custom_id=f"late:{role_id}",
                        style=discord.ButtonStyle.primary,
                    )
                )
                self.role_id = role_id

        await store.persistence_manager.reattach()

        assert bot.add_dynamic_items.call_count == 2
        assert _LateButton in bot.add_dynamic_items.call_args.args


# // ========================================( Custom ID Stabilization )======================================== // #


class TestCustomIdStabilization:
    """``DynamicPersistentButton`` instances must report
    ``_provided_custom_id = True`` so the parent view's stabilizer
    skips them. The custom_id is template-matched and rewriting it
    fails the regex match -- discord.py raises on assignment.
    """

    def test_provided_custom_id_flag_set_on_construction(self, clean_registry):
        class _StableButton(
            DynamicPersistentButton,
            template=r"stable:(?P<role_id>[0-9]+)",
        ):
            def __init__(self, *, role_id: int):
                super().__init__(
                    discord.ui.Button(
                        label="s",
                        custom_id=f"stable:{role_id}",
                        style=discord.ButtonStyle.primary,
                    )
                )

        item = _StableButton(role_id=999)
        assert item._provided_custom_id is True


# // ========================================( Ack Backstop )======================================== // #


class TestDynamicButtonAckBackstop:
    """The dynamic-dispatch path has no ``_scheduled_task`` timer, so
    ``callback`` arms its own auto-defer timer before ``on_click``. A slow
    handler (a role toggle's REST mutations) still acks within the 3s window,
    and a fast silent handler is acked by the post-callback defer.
    """

    def _mock_interaction(self):
        interaction = MagicMock()
        interaction.response.is_done = MagicMock(return_value=False)

        def answered(*args, **kwargs):
            interaction.response.is_done.return_value = True

        interaction.response.defer = AsyncMock(side_effect=answered)
        return interaction

    async def test_timer_fires_during_slow_on_click(self, clean_registry):
        """A slow ``on_click`` (simulating a role-mutation REST call) triggers
        the auto-defer timer while it runs, proving the timer is armed before
        ``on_click``. A trailing defer alone could not ack in time.
        """
        deferred_during = {}

        class _SlowButton(
            DynamicPersistentButton,
            template=r"slow:(?P<role_id>[0-9]+)",
        ):
            auto_defer_delay = 0.05

            def __init__(self, *, role_id: int):
                super().__init__(discord.ui.Button(label="x", custom_id=f"slow:{role_id}"))
                self.role_id = role_id

            async def on_click(self, interaction):
                await asyncio.sleep(0.15)
                deferred_during["value"] = interaction.response.defer.called

        button = _SlowButton(role_id=1)
        interaction = self._mock_interaction()
        await button.callback(interaction)

        assert deferred_during["value"] is True
        # The trailing defer finds the click answered by the timer.
        interaction.response.defer.assert_called_once()

    async def test_post_callback_defer_acks_fast_silent_handler(self, clean_registry):
        """A fast ``on_click`` that edits via the channel endpoint (never
        touching the interaction response) is acked by the post-callback defer.
        """

        class _FastButton(
            DynamicPersistentButton,
            template=r"fast:(?P<role_id>[0-9]+)",
        ):
            def __init__(self, *, role_id: int):
                super().__init__(discord.ui.Button(label="x", custom_id=f"fast:{role_id}"))
                self.role_id = role_id

            async def on_click(self, interaction):
                pass

        button = _FastButton(role_id=1)
        # Set on the instance so the timer cannot fire during the test; a
        # class-level value this large is refused at definition time.
        button.auto_defer_delay = 10
        interaction = self._mock_interaction()
        await button.callback(interaction)

        interaction.response.defer.assert_called_once()

    def test_delay_at_the_3s_deadline_rejected_at_definition(self, clean_registry):
        with pytest.raises(ValueError, match="auto_defer_delay"):

            class _Bad(
                DynamicPersistentButton,
                template=r"baddelay:(?P<role_id>[0-9]+)",
            ):
                auto_defer_delay = 3.0


# // ========================================( respond() helper )======================================== // #


class TestRespond:
    """``respond()`` is is_done-aware, so a reply survives the auto-defer timer."""

    def _make_button(self):
        class _RespondButton(
            DynamicPersistentButton,
            template=r"respondbtn:(?P<role_id>[0-9]+)",
        ):
            def __init__(self, *, role_id: int):
                super().__init__(discord.ui.Button(label="x", custom_id=f"respondbtn:{role_id}"))
                self.role_id = role_id

        return _RespondButton(role_id=1)

    async def test_open_slot_uses_send_message(self, clean_registry):
        from helpers import make_interaction

        button = self._make_button()
        interaction = make_interaction(is_done=False)
        await button.respond(interaction, "hi", ephemeral=True)
        interaction.response.send_message.assert_awaited_once()
        interaction.followup.send.assert_not_awaited()

    async def test_acked_slot_uses_followup(self, clean_registry):
        from helpers import make_interaction

        button = self._make_button()
        interaction = make_interaction(is_done=True)
        await button.respond(interaction, "hi", ephemeral=True)
        interaction.followup.send.assert_awaited_once()
        interaction.response.send_message.assert_not_awaited()

    async def test_slow_on_click_using_respond_survives_the_timer(self, clean_registry):
        from helpers import make_interaction

        class _SlowButton(
            DynamicPersistentButton,
            template=r"slowbtn:(?P<role_id>[0-9]+)",
        ):
            auto_defer_delay = 0.05

            def __init__(self, *, role_id: int):
                super().__init__(discord.ui.Button(label="x", custom_id=f"slowbtn:{role_id}"))
                self.role_id = role_id

            async def on_click(self, interaction):
                await asyncio.sleep(0.15)  # outlast the auto-defer timer
                await self.respond(interaction, "done", ephemeral=True)

        button = _SlowButton(role_id=1)
        interaction = make_interaction(is_done=False)
        await button.callback(interaction)  # must not raise InteractionResponded
        # The timer acked mid-click, so respond routed via followup.
        interaction.followup.send.assert_awaited()


# // ========================================( Clicks Through discord.py )======================================== // #


async def _offline_bot():
    from discord.ext import commands

    bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
    await bot._async_setup_hook()
    return bot


def _posted(*custom_ids, message_id=701):
    """A message carrying buttons with ``custom_ids``, built from a payload as ``fetch_message`` builds it."""
    from discord.message import Message

    data = {
        "id": str(message_id),
        "channel_id": "888",
        "type": 0,
        "content": "",
        "author": {"id": "5", "username": "bot", "discriminator": "0", "avatar": None},
        "attachments": [],
        "embeds": [],
        "mentions": [],
        "mention_roles": [],
        "pinned": False,
        "mention_everyone": False,
        "tts": False,
        "timestamp": "2026-11-04T00:00:00+00:00",
        "edited_timestamp": None,
        "flags": 0,
        "components": [
            {
                "type": 1,
                "components": [
                    {"type": 2, "style": 1, "label": cid, "custom_id": cid} for cid in custom_ids
                ],
            }
        ],
    }
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 888
    return Message(state=MagicMock(), channel=channel, data=data)


async def _click(bot, custom_id, message=None, permissions=None):
    """Deliver a click on ``custom_id`` as the gateway does, and wait for what it starts."""
    from helpers import make_interaction

    interaction = make_interaction(
        user_id=200,
        guild_id=22,
        message=message or _posted(custom_id),
        permissions=permissions,
    )
    interaction.data = {"component_type": 2, "custom_id": custom_id}
    store = bot._connection._view_store
    before = set(store._ViewStore__tasks)
    store.dispatch_view(discord.ComponentType.button.value, custom_id, interaction)
    started = [t for t in store._ViewStore__tasks if t not in before]
    await asyncio.wait_for(asyncio.gather(*started, return_exceptions=True), 5)
    return interaction


def _replies(interaction):
    calls = (
        interaction.response.send_message.call_args_list + interaction.followup.send.call_args_list
    )
    return [c.args[0] if c.args else c.kwargs.get("content") for c in calls]


# // ========================================( The Id and Its Template )======================================== // #


class TestTheIdMatchesItsTemplateWhole:
    """discord.py's own check at the build reads only the start of the id, while
    its dispatch sends a click only to a template matching the whole id, so a
    button built with a longer id posted and never answered a click."""

    @staticmethod
    def _part():
        class _Part(DynamicPersistentButton, template=r"part:(?P<channel_id>[0-9]+)"):
            def __init__(self, *, channel_id: int, tail: str = ""):
                super().__init__(discord.ui.Button(label="p", custom_id=f"part:{channel_id}{tail}"))

        return _Part

    def test_a_build_whose_id_the_template_matches_only_the_start_of_raises(self, clean_registry):
        cls = self._part()

        with pytest.raises(ValueError, match=r"matches only the start of the custom_id 'part:5:x'"):
            cls(channel_id=5, tail=":x")

        assert cls(channel_id=5).custom_id == "part:5"

    def test_the_setter_refuses_an_id_matched_only_at_the_start(self, clean_registry):
        button = self._part()(channel_id=5)

        with pytest.raises(ValueError, match="matches only the start"):
            button.custom_id = "part:6:y"
        assert button.custom_id == "part:5"
        button.custom_id = "part:7"
        assert button.custom_id == "part:7"

    def test_ids_with_no_match_keep_discord_pys_own_errors(self, clean_registry):
        button = self._part()(channel_id=5)

        with pytest.raises(ValueError, match="must match the template"):
            button.custom_id = "other"
        with pytest.raises(TypeError, match="must be a str"):
            button.custom_id = 5

    async def test_a_button_from_custom_id_builds_for_a_click_is_not_checked(self, clean_registry):
        # A build for a click stands for a button already posted; refusing it
        # would fail every click on a button whose clicks work.
        ran = []

        class _Rebuilds(DynamicPersistentButton, template=r"rebuild:(?P<n>[0-9]+)"):
            def __init__(self, custom_id):
                super().__init__(discord.ui.Button(label="r", custom_id=custom_id))

            @classmethod
            async def from_custom_id(cls, interaction, item, match, /):
                return cls(f"rebuild:{match['n']}:next")

            async def on_click(self, interaction):
                ran.append(self.custom_id)

        bot = await _offline_bot()
        bot.add_dynamic_items(_Rebuilds)
        await _click(bot, "rebuild:3")

        assert ran == ["rebuild:3:next"]
        with pytest.raises(ValueError, match="matches only the start"):
            _Rebuilds("rebuild:4:next")


class TestAnotherClassMatchingTheId:
    """discord.py sends a click to every class whose template matches the whole
    id, so a button whose id another class's template also matched ran both
    handlers on every click."""

    @staticmethod
    def _old_example():
        ran = []

        class _OldExample(
            DynamicPersistentButton,
            template=r"roles:(?P<category>[a-z_]+):(?P<role_id>[0-9]+)",
        ):
            def __init__(self, *, category: str, role_id: int):
                super().__init__(
                    discord.ui.Button(label="t", custom_id=f"roles:{category}:{role_id}")
                )

            async def on_click(self, interaction):
                ran.append(self.custom_id)
                await self.respond(interaction, "Toggled!", ephemeral=True)

        return _OldExample, ran

    def test_a_build_another_template_matches_raises_naming_both(self, clean_registry):
        cls, _ = self._old_example()

        with pytest.raises(ValueError, match=r"_OldExample: .*roles\._RoleToggleButton"):
            cls(category="mod", role_id=5)

    def test_a_roles_panel_built_beside_such_a_class_names_it(
        self, clean_registry, role_registries
    ):
        from cascadeui import RoleCategory, RolesLayoutView

        self._old_example()

        class _Panel(RolesLayoutView):
            categories = [RoleCategory(name="Pings", roles={"News": 111})]

        with pytest.raises(ValueError, match="_OldExample"):
            _Panel()

    def test_a_class_defined_again_under_its_name_is_not_another_class(self, clean_registry):
        made = []
        for _ in range(2):

            class _Twice(DynamicPersistentButton, template=r"twice:(?P<n>[0-9]+)"):
                def __init__(self, *, n: int):
                    super().__init__(discord.ui.Button(label="t", custom_id=f"twice:{n}"))

            made.append(_Twice)

        assert made[0](n=1).custom_id == made[1](n=1).custom_id == "twice:1"

    async def test_a_posted_button_still_gets_its_click(self, clean_registry):
        cls, ran = self._old_example()
        bot = await _offline_bot()
        bot.add_dynamic_items(cls)

        interaction = await _click(bot, "roles:mod:5")

        assert ran == ["roles:mod:5"]
        assert _replies(interaction) == ["Toggled!"]

    async def test_the_roles_button_leaves_an_unregistered_slug_to_the_other_class(
        self, clean_registry, caplog
    ):
        from cascadeui.views.patterns.roles import _RoleToggleButton

        caplog.set_level(logging.DEBUG, logger="cascadeui")
        cls, ran = self._old_example()
        bot = await _offline_bot()
        bot.add_dynamic_items(cls, _RoleToggleButton)

        interaction = await _click(bot, "roles:mod:5")

        assert ran == ["roles:mod:5"]
        assert _replies(interaction) == ["Toggled!"]
        ours = [r for r in caplog.records if r.name.startswith("cascadeui")]
        assert not [r for r in ours if r.levelno >= logging.WARNING]
        assert any("Left a click on 'roles:mod:5'" in r.getMessage() for r in ours)

    async def test_the_roles_button_still_answers_an_unregistered_slug_nothing_else_matches(
        self, clean_registry
    ):
        from cascadeui.views.patterns.roles import _RoleToggleButton

        bot = await _offline_bot()
        bot.add_dynamic_items(_RoleToggleButton)

        interaction = await _click(bot, "roles:gone:5")

        assert _replies(interaction) == [
            "This role panel is out of date. An admin needs to re-post it."
        ]

    async def test_a_registered_slug_still_reaches_the_roles_panel(
        self, clean_registry, role_registries, monkeypatch
    ):
        # A roles panel posted before the other class was defined keeps its
        # clicks: the slug says the id is the panel's.
        from cascadeui import RoleCategory, RolesLayoutView
        from cascadeui.views.patterns.roles import _RoleToggleButton

        class _Panel(RolesLayoutView):
            categories = [RoleCategory(name="Pings", roles={"News": 111})]

        _Panel()
        cls, ran = self._old_example()
        reached = []

        async def on_click(self, interaction):
            reached.append(self.custom_id)

        monkeypatch.setattr(_RoleToggleButton, "on_click", on_click)
        bot = await _offline_bot()
        bot.add_dynamic_items(cls, _RoleToggleButton)

        await _click(bot, "roles:pings:111")

        assert reached == ["roles:pings:111"]
        assert ran == ["roles:pings:111"]


# // ========================================( Template Groups and __init__ )======================================== // #


class TestTemplateGroupsMatchInit:
    """Every click builds ``cls(**groups)``, while the developer's own build names
    its keywords, so a group ``__init__`` did not take built fine and failed
    every click."""

    def test_a_group_init_does_not_take_raises_when_the_class_is_defined(self, clean_registry):
        with pytest.raises(
            TypeError, match=r"takes no keyword 'ticket'; no group supplies 'channel_id'"
        ):

            class _Wrong(DynamicPersistentButton, template=r"w:(?P<ticket>[0-9]+)"):
                def __init__(self, *, channel_id: int):
                    super().__init__(discord.ui.Button(label="w", custom_id=f"w:{channel_id}"))

        assert not any(key.endswith("_Wrong") for key in _dynamic_button_classes)

    def test_a_required_parameter_no_group_supplies_raises(self, clean_registry):
        with pytest.raises(TypeError, match=r"no group supplies 'b'"):

            class _Missing(DynamicPersistentButton, template=r"m:(?P<a>[0-9]+)"):
                def __init__(self, *, a: int, b: int):
                    super().__init__(discord.ui.Button(label="m", custom_id=f"m:{a}"))

    def test_a_class_with_no_init_of_its_own_raises(self, clean_registry):
        with pytest.raises(TypeError, match=r"takes no keyword 'a'; no group supplies 'item'"):

            class _NoInit(DynamicPersistentButton, template=r"ni:(?P<a>[0-9]+)"):
                pass

    def test_keyword_catch_alls_and_defaults_pass(self, clean_registry):
        class _Any(DynamicPersistentButton, template=r"any:(?P<a>[0-9]+)"):
            def __init__(self, **kwargs):
                super().__init__(discord.ui.Button(label="a", custom_id=f"any:{kwargs['a']}"))

        class _Default(DynamicPersistentButton, template=r"dflt:(?P<a>[0-9]+)"):
            def __init__(self, *, a: int, label: str = "x"):
                super().__init__(discord.ui.Button(label=label, custom_id=f"dflt:{a}"))

        assert _Any(a=1).custom_id == "any:1"
        assert _Default(a=1).custom_id == "dflt:1"

    def test_an_override_of_from_custom_id_is_not_checked(self, clean_registry):
        class _Own(DynamicPersistentButton, template=r"own:(?P<poll>[0-9]+)"):
            def __init__(self, poll_id: int):
                super().__init__(discord.ui.Button(label="o", custom_id=f"own:{poll_id}"))

            @classmethod
            async def from_custom_id(cls, interaction, item, match, /):
                return cls(int(match["poll"]))

        class _Inherits(_Own, template=r"inherits:(?P<poll>[0-9]+)"):
            pass

        assert f"{_Inherits.__module__}.{_Inherits.__qualname__}" in _dynamic_button_classes


# // ========================================( Refused Clicks )======================================== // #


class TestARefusedClickIsAnswered:
    """discord.py leaves a click its button's ``interaction_check`` refused
    unanswered, and the person saw "This interaction failed"."""

    @staticmethod
    def _staff(**settings):
        ran = []

        class _Staff(DynamicPersistentButton, template=r"staff:(?P<channel_id>[0-9]+)"):
            auto_defer_delay = 0.05
            allow = False
            reply_itself = False
            broken = False
            slow = 0.0

            def __init__(self, *, channel_id: int):
                super().__init__(discord.ui.Button(label="s", custom_id=f"staff:{channel_id}"))

            async def interaction_check(self, interaction):
                cls = type(self)
                if cls.slow:
                    await asyncio.sleep(cls.slow)
                if cls.broken:
                    raise RuntimeError("check broke")
                if cls.reply_itself:
                    await interaction.response.send_message("Staff only.", ephemeral=True)
                return cls.allow

            async def on_click(self, interaction):
                ran.append(self.custom_id)
                await self.respond(interaction, "Closing.", ephemeral=True)

        for name, value in settings.items():
            setattr(_Staff, name, value)
        return _Staff, ran

    async def _clicked(self, cls):
        bot = await _offline_bot()
        bot.add_dynamic_items(cls)
        return await _click(bot, "staff:9")

    async def test_a_refused_click_gets_unauthorized_message(self, clean_registry):
        cls, ran = self._staff()

        interaction = await self._clicked(cls)

        assert _replies(interaction) == ["You cannot interact with this."]
        assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True
        assert ran == []

    async def test_none_acknowledges_with_no_reply(self, clean_registry):
        cls, _ = self._staff(unauthorized_message=None)

        interaction = await self._clicked(cls)

        assert _replies(interaction) == []
        interaction.response.defer.assert_awaited_once()

    async def test_an_on_unauthorized_override_answers_the_refusal(self, clean_registry):
        """It was never called; the refusal always sent unauthorized_message."""
        seen = []

        async def on_unauthorized(self, interaction):
            seen.append(self.custom_id)
            await self.respond(interaction, "Ask a moderator.", ephemeral=True)

        cls, ran = self._staff(on_unauthorized=on_unauthorized)

        interaction = await self._clicked(cls)

        assert seen == ["staff:9"]
        assert _replies(interaction) == ["Ask a moderator."]
        assert ran == []

    async def test_an_override_that_sends_nothing_leaves_the_click_acknowledged(
        self, clean_registry
    ):
        async def on_unauthorized(self, interaction):
            return None

        cls, _ = self._staff(on_unauthorized=on_unauthorized)

        interaction = await self._clicked(cls)

        assert _replies(interaction) == []
        interaction.response.defer.assert_awaited_once()

    async def test_an_override_that_raises_is_logged_and_the_click_acknowledged(
        self, clean_registry, caplog
    ):
        async def on_unauthorized(self, interaction):
            raise RuntimeError("hook broke")

        cls, _ = self._staff(on_unauthorized=on_unauthorized)

        with caplog.at_level(logging.ERROR, logger="cascadeui"):
            interaction = await self._clicked(cls)

        interaction.response.defer.assert_awaited_once()
        record = next(r for r in caplog.records if "on_unauthorized() of" in r.getMessage())
        assert isinstance(record.exc_info[1], RuntimeError)

    async def test_a_check_that_answered_gets_no_second_reply(self, clean_registry):
        cls, _ = self._staff(reply_itself=True)

        interaction = await self._clicked(cls)

        assert _replies(interaction) == ["Staff only."]

    async def test_a_check_calling_super_answers_once(self, clean_registry):
        base, _ = self._staff(unauthorized_message="Only staff.")

        class _Senior(base, template=r"senior:(?P<channel_id>[0-9]+)"):
            def __init__(self, *, channel_id: int):
                DynamicPersistentButton.__init__(
                    self, discord.ui.Button(label="s", custom_id=f"senior:{channel_id}")
                )

            async def interaction_check(self, interaction):
                return await super().interaction_check(interaction)

        bot = await _offline_bot()
        bot.add_dynamic_items(_Senior)
        interaction = await _click(bot, "senior:9")

        assert _replies(interaction) == ["Only staff."]

    async def test_a_check_chain_arms_one_timer(self, clean_registry):
        # Each wrapper in a super() chain arming its own timer left the
        # outer one's without a reference, running after the click ended.
        base, _ = self._staff(allow=True)
        armed = []

        class _Senior(base, template=r"senior:(?P<channel_id>[0-9]+)"):
            def __init__(self, *, channel_id: int):
                DynamicPersistentButton.__init__(
                    self, discord.ui.Button(label="s", custom_id=f"senior:{channel_id}")
                )

            async def interaction_check(self, interaction):
                return await super().interaction_check(interaction)

            def _auto_defer_timer(self, interaction):
                armed.append(interaction)
                return base._auto_defer_timer(self, interaction)

        bot = await _offline_bot()
        bot.add_dynamic_items(_Senior)
        await _click(bot, "senior:9")

        assert len(armed) == 1

    async def test_a_check_that_raises_is_logged_and_acknowledged(self, clean_registry, caplog):
        caplog.set_level(logging.ERROR, logger="cascadeui")
        cls, ran = self._staff(broken=True)

        interaction = await self._clicked(cls)

        assert ran == []
        assert _replies(interaction) == []
        interaction.response.defer.assert_awaited_once()
        assert any(
            "interaction_check() of _Staff raised" in r.getMessage() and r.exc_info
            for r in caplog.records
        )

    async def test_the_timer_counts_from_the_check(self, clean_registry):
        # The 3 seconds count from the click; a timer armed only once the
        # callback starts lands late behind a slow check.
        cls, ran = self._staff(allow=True, slow=0.15)
        seen = []
        original = cls.interaction_check

        async def watching(self, interaction):
            allowed = await original(self, interaction)
            seen.append(interaction.response.defer.await_count)
            return allowed

        cls.interaction_check = watching

        interaction = await self._clicked(cls)

        assert seen == [1]
        assert ran == ["staff:9"]
        assert _replies(interaction) == ["Closing."]

    async def test_a_plain_def_check_and_build_work(self, clean_registry):
        # discord.py awaits both, so a plain def refused every click (the
        # check) or failed it (the build).
        ran = []

        class _Plain(DynamicPersistentButton, template=r"plain:(?P<n>[0-9]+)"):
            allow = True

            def __init__(self, n):
                super().__init__(discord.ui.Button(label="p", custom_id=f"plain:{n}"))

            @classmethod
            def from_custom_id(cls, interaction, item, match, /):
                return cls(int(match["n"]))

            def interaction_check(self, interaction):
                return type(self).allow

            async def on_click(self, interaction):
                ran.append(self.custom_id)

        bot = await _offline_bot()
        bot.add_dynamic_items(_Plain)
        await _click(bot, "plain:4")
        _Plain.allow = False
        refused = await _click(bot, "plain:4")

        assert ran == ["plain:4"]
        assert _replies(refused) == ["You cannot interact with this."]

    async def test_an_allowed_click_runs_once(self, clean_registry):
        cls, ran = self._staff(allow=True)

        interaction = await self._clicked(cls)

        assert ran == ["staff:9"]
        assert _replies(interaction) == ["Closing."]

    async def test_an_allowed_click_arms_one_timer(self, clean_registry):
        base, _ = self._staff(allow=True)
        armed = []

        class _Counted(base, template=r"counted:(?P<channel_id>[0-9]+)"):
            def __init__(self, *, channel_id: int):
                DynamicPersistentButton.__init__(
                    self, discord.ui.Button(label="c", custom_id=f"counted:{channel_id}")
                )

            # Counted when the timer is made: one cancelled before its first
            # step never runs its body.
            def _auto_defer_timer(self, interaction):
                armed.append(interaction)
                return base._auto_defer_timer(self, interaction)

        bot = await _offline_bot()
        bot.add_dynamic_items(_Counted)
        await _click(bot, "counted:9")

        assert len(armed) == 1


class TestASlowRefusalIsStillAcknowledged:
    """The acknowledgement timer was stopped before ``on_unauthorized()`` ran, so
    an override that looked something up before replying could pass Discord's
    three seconds with nothing answering the click."""

    async def test_an_on_unauthorized_that_waits_is_acknowledged_and_its_reply_follows(
        self, clean_registry
    ):
        cls, ran = TestARefusedClickIsAnswered._staff()

        async def on_unauthorized(self, interaction):
            await asyncio.sleep(0.3)
            await self.respond(interaction, "Ask a moderator.", ephemeral=True)

        cls.on_unauthorized = on_unauthorized
        bot = await _offline_bot()
        bot.add_dynamic_items(cls)

        interaction = await _click(bot, "staff:9")

        assert ran == []
        assert interaction.response.defer.await_count == 1
        assert _replies(interaction) == ["Ask a moderator."]


class TestADynamicButtonCanRequirePermissions:
    """A staff button on a public panel has no view, so the rule sits on the button."""

    MANAGE = discord.Permissions(manage_channels=True)

    @staticmethod
    def _close(**body):
        ran = []

        class _Close(DynamicPersistentButton, template=r"close:(?P<channel_id>[0-9]+)"):
            auto_defer_delay = 0.05
            required_permissions = TestADynamicButtonCanRequirePermissions.MANAGE

            def __init__(self, *, channel_id: int):
                super().__init__(discord.ui.Button(label="c", custom_id=f"close:{channel_id}"))

            async def on_click(self, interaction):
                ran.append(self.custom_id)
                await self.respond(interaction, "Closing.", ephemeral=True)

        for name, value in body.items():
            setattr(_Close, name, value)
        return _Close, ran

    async def _clicked(self, cls, permissions=None):
        bot = await _offline_bot()
        bot.add_dynamic_items(cls)
        return await _click(bot, "close:9", permissions=permissions)

    async def test_a_holder_runs_on_click(self, clean_registry):
        cls, ran = self._close()

        interaction = await self._clicked(cls, self.MANAGE)

        assert ran == ["close:9"]
        assert _replies(interaction) == ["Closing."]

    async def test_anyone_else_is_told_what_they_lack(self, clean_registry):
        cls, ran = self._close()

        interaction = await self._clicked(cls)

        assert ran == []
        assert _replies(interaction) == ["You need the **Manage Channels** permission to use this."]

    async def test_the_missing_permissions_hook_gets_only_what_they_lack(self, clean_registry):
        seen = []

        async def told(self, interaction, missing):
            seen.append(missing)
            await self.respond(interaction, "Staff only.", ephemeral=True)

        cls, ran = self._close(
            required_permissions=discord.Permissions(manage_channels=True, ban_members=True),
            on_missing_permissions=told,
        )

        interaction = await self._clicked(cls, discord.Permissions(ban_members=True))

        assert ran == [] and seen == [self.MANAGE]
        assert _replies(interaction) == ["Staff only."]

    async def test_a_message_of_none_acknowledges_with_no_reply(self, clean_registry, caplog):
        import logging

        cls, ran = self._close(missing_permissions_message=None)

        with caplog.at_level(logging.ERROR, logger="cascadeui"):
            interaction = await self._clicked(cls)

        assert ran == [] and _replies(interaction) == []
        assert interaction.response.is_done()
        # Nothing sent on purpose, not a reply that failed and was logged.
        assert not [r for r in caplog.records if r.name.startswith("cascadeui")]

    def test_a_template_naming_another_field_is_refused_at_definition(self, clean_registry):
        with pytest.raises(ValueError, match=r"missing_permissions_message is not a valid format"):

            class _Typo(DynamicPersistentButton, template=r"typo:(?P<n>[0-9]+)"):
                missing_permissions_message = "Need {perm}."

                def __init__(self, *, n: int):
                    super().__init__(discord.ui.Button(label="t", custom_id=f"typo:{n}"))

    async def test_the_buttons_own_check_comes_before_the_permissions(self, clean_registry):
        """The button's own check runs first, as a view checks its owner first: someone it
        refused was told to get a permission, then refused again once they had it."""
        admit = []

        class _Close(DynamicPersistentButton, template=r"close:(?P<channel_id>[0-9]+)"):
            auto_defer_delay = 0.05
            required_permissions = self.MANAGE

            def __init__(self, *, channel_id: int):
                super().__init__(discord.ui.Button(label="c", custom_id=f"close:{channel_id}"))

            async def interaction_check(self, interaction):
                return bool(admit)

            async def on_click(self, interaction):
                await self.respond(interaction, "Closing.", ephemeral=True)

        not_theirs = await self._clicked(_Close)
        admit.append(True)
        lacking = await self._clicked(_Close)
        allowed = await self._clicked(_Close, self.MANAGE)

        assert _replies(not_theirs) == ["You cannot interact with this."]
        assert _replies(lacking) == ["You need the **Manage Channels** permission to use this."]
        assert _replies(allowed) == ["Closing."]

    def test_a_value_that_is_not_permissions_is_refused_at_definition(self, clean_registry):
        with pytest.raises(
            TypeError, match=r"_Bad\.required_permissions must be a discord\.Permissions"
        ):

            class _Bad(DynamicPersistentButton, template=r"bad:(?P<n>[0-9]+)"):
                required_permissions = "manage_channels"

                def __init__(self, *, n: int):
                    super().__init__(discord.ui.Button(label="b", custom_id=f"bad:{n}"))

    def test_empty_permissions_are_refused(self, clean_registry):
        with pytest.raises(ValueError, match="names no permission"):

            class _Bad(DynamicPersistentButton, template=r"bad:(?P<n>[0-9]+)"):
                required_permissions = discord.Permissions()

                def __init__(self, *, n: int):
                    super().__init__(discord.ui.Button(label="b", custom_id=f"bad:{n}"))


class TestAMixinsCheckIsTheButtonsCheck:
    """``__init_subclass__`` read only the class body for ``interaction_check``,
    so a check from a mixin was never wrapped (its refusals went unanswered),
    and with ``required_permissions`` set it was replaced by one admitting
    every click."""

    MANAGE = discord.Permissions(manage_channels=True)

    @staticmethod
    def _button(required=None):
        ran = []

        class _StaffOnly:
            async def interaction_check(self, interaction):
                return False

        class _Close(
            _StaffOnly, DynamicPersistentButton, template=r"mclose:(?P<channel_id>[0-9]+)"
        ):
            auto_defer_delay = 0.05
            required_permissions = required

            def __init__(self, *, channel_id: int):
                super().__init__(discord.ui.Button(label="c", custom_id=f"mclose:{channel_id}"))

            async def on_click(self, interaction):
                ran.append(self.custom_id)

        return _Close, ran

    async def _clicked(self, cls, permissions=None):
        bot = await _offline_bot()
        bot.add_dynamic_items(cls)
        return await _click(bot, "mclose:9", permissions=permissions)

    async def test_with_required_permissions_the_mixins_check_still_refuses(self, clean_registry):
        cls, ran = self._button(required=self.MANAGE)

        interaction = await self._clicked(cls, permissions=self.MANAGE)

        assert ran == []
        assert _replies(interaction) == ["You cannot interact with this."]

    async def test_a_mixins_refusal_is_answered(self, clean_registry):
        cls, ran = self._button()

        interaction = await self._clicked(cls)

        assert ran == []
        assert _replies(interaction) == ["You cannot interact with this."]


class TestALateRawReplyInOnUnauthorized:
    """An ``on_unauthorized()`` that answered through ``interaction.response``
    after the click was acknowledged raised ``InteractionResponded``: on a
    dynamic button it was logged and the person saw nothing."""

    async def test_the_refusal_is_sent_in_its_place_with_a_warning(self, clean_registry, caplog):
        cls, ran = TestARefusedClickIsAnswered._staff()

        async def on_unauthorized(self, interaction):
            await asyncio.sleep(0.2)
            if interaction.response.is_done():
                raise discord.InteractionResponded(interaction)

        cls.on_unauthorized = on_unauthorized
        bot = await _offline_bot()
        bot.add_dynamic_items(cls)

        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            interaction = await _click(bot, "staff:9")

        assert ran == []
        assert _replies(interaction) == ["You cannot interact with this."]
        assert any("respond()" in r.getMessage() for r in caplog.records)
        assert not any(r.levelno >= logging.ERROR for r in caplog.records)

    async def test_a_reply_the_override_made_first_is_not_followed_by_another(self, clean_registry):
        """Only the check's replies were counted, so one the override sent before
        a late raw send was followed by the refusal a second time."""
        cls, ran = TestARefusedClickIsAnswered._staff()

        async def on_unauthorized(self, interaction):
            await asyncio.sleep(0.2)
            await self.respond(interaction, "Ask a moderator.", ephemeral=True)
            raise discord.InteractionResponded(interaction)

        cls.on_unauthorized = on_unauthorized
        bot = await _offline_bot()
        bot.add_dynamic_items(cls)

        interaction = await _click(bot, "staff:9")

        assert _replies(interaction) == ["Ask a moderator."]


class TestACheckInAnyShapeIsTheButtonsCheck:
    """A check written as a ``staticmethod`` or ``partialmethod`` was taken for
    no check at all: with ``required_permissions`` set it was replaced by one
    admitting every holder, and without, its refusal went unanswered."""

    @staticmethod
    def _button(shape, required):
        ran = []

        async def refuse(*args):
            return False

        check = staticmethod(refuse) if shape == "static" else functools.partialmethod(refuse)

        class _Close(DynamicPersistentButton, template=r"sclose:(?P<channel_id>[0-9]+)"):
            auto_defer_delay = 0.05
            required_permissions = required
            interaction_check = check

            def __init__(self, *, channel_id: int):
                super().__init__(discord.ui.Button(label="c", custom_id=f"sclose:{channel_id}"))

            async def on_click(self, interaction):
                ran.append(self.custom_id)

        return _Close, ran

    @pytest.mark.parametrize("shape", ["static", "partialmethod"])
    @pytest.mark.parametrize("gated", [False, True], ids=["open", "gated"])
    async def test_the_check_runs_and_its_refusal_is_answered(self, shape, gated, clean_registry):
        manage = discord.Permissions(manage_channels=True)
        cls, ran = self._button(shape, manage if gated else None)
        bot = await _offline_bot()
        bot.add_dynamic_items(cls)

        interaction = await _click(bot, "sclose:9", permissions=manage)

        assert ran == []
        assert _replies(interaction) == ["You cannot interact with this."]
