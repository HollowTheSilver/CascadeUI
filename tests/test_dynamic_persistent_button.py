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
import io
import json
import logging
import re
import time
from typing import Optional, Union
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest
from helpers import until

from cascadeui.components.base import (
    _SNOWFLAKE_CAPTURES,
    DynamicPersistentButton,
    _dynamic_button_classes,
    _dynamic_clicks_in_flight,
)
from cascadeui.state.store import _CURRENT_INTERACTION
from cascadeui.testing import StubInteraction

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

    @staticmethod
    async def _clicked(posted):
        """The button a click on ``posted`` runs on."""
        match = posted.template.fullmatch(posted.custom_id)
        return await type(posted).from_custom_id(MagicMock(), posted.item, match)

    async def test_an_int_parameter_is_a_number_when_clicked_as_when_posted(self, clean_registry):
        """A case number was 7 on the button posted and '7' on the one clicked."""

        class Case(
            DynamicPersistentButton,
            template=r"case:(?P<number>[0-9]+):(?P<page>[0-9]+)?:(?P<code>[0-9]+):(?P<bare>[0-9]+):(?P<either>[0-9]+)",
        ):
            def __init__(
                self,
                *,
                number: int,
                page: Optional[int] = None,
                code: str,
                bare,
                either: Union[int, str],
            ):
                shown = "" if page is None else page
                super().__init__(
                    discord.ui.Button(
                        label="c", custom_id=f"case:{number}:{shown}:{code}:{bare}:{either}"
                    )
                )
                self.held = (number, page, code, bare, either)

        assert (
            await self._clicked(Case(number=7, page=2, code="007", bare="1", either="3"))
        ).held == (
            7,
            2,
            "007",
            "1",
            "3",
        )
        assert (await self._clicked(Case(number=7, code="007", bare="1", either="3"))).held[
            1
        ] is None

    async def test_an_empty_capture_is_none_for_an_optional_int(self, clean_registry):
        """It was the text '', where the button posted held None."""

        class Page(DynamicPersistentButton, template=r"page:(?P<n>[0-9]*)(?:/(?P<of>[0-9]+))?"):
            def __init__(self, *, n: Optional[int] = None, of: int = None):
                shown = f"page:{n or ''}" + (f"/{of}" if of else "")
                super().__init__(discord.ui.Button(label="p", custom_id=shown))
                self.held = (n, of)

        for given in ({}, {"n": 3}, {"n": 3, "of": 8}):
            posted = Page(**given)
            assert (await self._clicked(posted)).held == posted.held

    async def test_annotations_kept_as_text_are_read(self, clean_registry):
        """``from __future__ import annotations`` leaves the text 'int', beside names nobody can read."""
        source = """
from __future__ import annotations
import discord
from cascadeui import DynamicPersistentButton

class Poll(DynamicPersistentButton, template=r"poll:(?P<poll>[0-9]+):(?P<choice>[0-9]+):(?P<who>[0-9]+)"):
    def __init__(self, *, poll: int, choice: int | None, who: OnlyWhenTypeChecking):
        super().__init__(discord.ui.Button(label="p", custom_id=f"poll:{poll}:{choice}:{who}"))
        self.held = (poll, choice, who)
"""
        module = {"__name__": "polls_cog"}
        exec(source, module)

        clicked = await self._clicked(module["Poll"](poll=7, choice=2, who=3))

        assert clicked.held == (7, 2, "3")

    async def test_a_wrong_int_annotation_keeps_the_text_and_warns_once(
        self, clean_registry, caplog
    ):
        """A slug annotated ``int`` worked before, so its clicks go on working."""

        class Tag(DynamicPersistentButton, template=r"tag:(?P<slug>[a-z]+)"):
            def __init__(self, *, slug: int):
                super().__init__(discord.ui.Button(label="t", custom_id=f"tag:{slug}"))
                self.slug = slug

        posted = Tag(slug="art")
        with caplog.at_level("WARNING", logger="cascadeui"):
            assert (await self._clicked(posted)).slug == "art"
            assert (await self._clicked(posted)).slug == "art"

        assert [r.getMessage() for r in caplog.records] == [
            "Tag: __init__ takes 'slug' as an int, and the template captured 'art', so it was "
            "passed as text. Annotate it as str, or have the template capture a number ([0-9]+)."
        ]

    async def test_a_subclass_reads_its_own_annotations_without_a_warning(
        self, clean_registry, caplog
    ):
        class Base(DynamicPersistentButton, template=r"base:(?P<n>[0-9]+)"):
            def __init__(self, *, n: int):
                super().__init__(discord.ui.Button(label="b", custom_id=f"{self.prefix}:{n}"))
                self.n = n

            prefix = "base"

        with caplog.at_level("WARNING", logger="cascadeui"):

            class Inherits(Base, template=r"inherits:(?P<n>[0-9]+)"):
                prefix = "inherits"

            class Passes(Base, template=r"passes:(?P<n>[0-9]+)"):
                prefix = "passes"

                def __init__(self, **kwargs):
                    super().__init__(**kwargs)

            class Text(Base, template=r"text:(?P<n>[0-9]+)"):
                prefix = "text"

                def __init__(self, *, n: str):
                    super().__init__(n=n)

        assert (await self._clicked(Inherits(n=4))).n == 4
        assert (await self._clicked(Passes(n=4))).n == 4
        assert (await self._clicked(Text(n="4"))).n == "4"
        assert caplog.records == []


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

        from helpers import make_interaction

        reset_token = _CURRENT_INTERACTION.set(None)
        try:
            instance = _RaisingButton(role_id=1)
            await instance.callback(make_interaction())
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
                await until(lambda: interaction.response.defer.called)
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
                # Outlast the auto-defer timer.
                await until(lambda: interaction.response.defer.await_count)
                await self.respond(interaction, "done", ephemeral=True)

        button = _SlowButton(role_id=1)
        interaction = make_interaction(is_done=False)
        await button.callback(interaction)  # must not raise InteractionResponded
        # The timer acked mid-click, so respond routed via followup.
        interaction.followup.send.assert_awaited()


# // ========================================( edit_message() helper )======================================== // #


class _Discord:
    """Discord's side of one click, below discord.py: it takes one answer, and decides by that
    answer which message the click's original response is.

    ``messages`` holds what each message shows and ``calls`` the requests in order.
    ``before`` maps a request's name to what runs as it arrives (a wait, or a
    raise), and ``after`` to what runs once it took effect, before it returns.
    """

    def __init__(self, *, ephemeral=False, before=None, after=None, clicked=701):
        self.clicked = clicked
        self.flags = {clicked: 64 if ephemeral else 0}
        self.messages = {clicked: {"content": "Pending"}}
        self.deleted = []
        self.answer = None
        self.original = None
        self.calls = []
        self.before, self.after = before or {}, after or {}

    async def _arrive(self, name):
        self.calls.append(name)
        arrives = self.before.get(name)
        if arrives is not None:
            await arrives()

    @staticmethod
    def _refused(kind, status, code, message):
        return kind(MagicMock(status=status, reason=""), {"code": code, "message": message})

    def _message(self, message_id):
        return {
            "id": str(message_id),
            "channel_id": "888",
            "type": 0,
            "content": self.messages[message_id].get("content") or "",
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
            "flags": self.flags.get(message_id, 0),
            "components": [
                {
                    "type": 1,
                    "components": [
                        {"type": 2, "style": 1, "label": "Close", "custom_id": "edit:1"}
                    ],
                }
            ],
        }

    @staticmethod
    def _read(files):
        # A request streams its files before Discord answers it.
        return [file.fp.read() for file in files or ()]

    def _edit(self, message_id, payload, uploaded):
        if message_id not in self.messages:
            raise self._refused(discord.NotFound, 404, 10008, "Unknown Message")
        self.messages[message_id].update(payload)
        if uploaded:
            self.messages[message_id]["uploaded"] = uploaded
        return self._message(message_id)

    def _post(self, payload):
        message_id = 7000 + len(self.messages)
        self.messages[message_id] = dict(payload)
        self.flags[message_id] = payload.get("flags", 0)
        return message_id

    @staticmethod
    def _body(payload, multipart):
        if payload is None and multipart:
            return json.loads(next(p["value"] for p in multipart if p["name"] == "payload_json"))
        return payload or {}

    # The requests discord.py's webhook adapter makes for an interaction.

    async def create_interaction_response(self, interaction_id, token, *, params, **_):
        body = self._body(params.payload, params.multipart)
        kind, data = body["type"], body.get("data") or {}
        name = {4: "reply", 6: "defer", 7: "edit", 9: "modal"}[kind]
        uploaded = self._read(params.files)
        await self._arrive(name)
        if self.answer is not None:
            raise self._refused(discord.HTTPException, 400, 40060, "already been acknowledged")
        self.answer = name
        if name == "edit":
            self._edit(self.clicked, data, uploaded)
        if name in ("defer", "edit"):
            self.original = self.clicked
        elif name == "reply":
            self.original = self._post(data)
        if name in self.after:
            await self.after[name]()
        answered = {"interaction": {"id": "1", "type": 3}}
        if self.original is not None and name != "defer":
            answered["resource"] = {"type": kind, "message": self._message(self.original)}
        return answered

    async def edit_original_interaction_response(
        self, application_id, token, *, payload=None, multipart=None, files=None, **_
    ):
        uploaded = self._read(files)
        await self._arrive("edit original")
        if self.original is None:
            raise self._refused(discord.NotFound, 404, 10015, "Unknown Webhook")
        return self._edit(self.original, self._body(payload, multipart), uploaded)

    async def delete_original_interaction_response(self, application_id, token, **_):
        self.deleted.append(self.original)

    async def execute_webhook(self, webhook_id, token, *, payload=None, multipart=None, **_):
        await self._arrive("followup")
        return self._message(self._post(self._body(payload, multipart)))

    async def edit_webhook_message(
        self, webhook_id, token, message_id, *, payload=None, multipart=None, files=None, **_
    ):
        await self._arrive("edit by id")
        return self._edit(message_id, self._body(payload, multipart), self._read(files))

    # The channel request Message.edit() makes.

    async def edit_message(self, channel_id, message_id, *, params):
        await self._arrive("edit in channel")
        if self.flags.get(message_id, 0) & 64:
            raise self._refused(discord.NotFound, 404, 10008, "Unknown Message")
        uploaded = self._read(params.files)
        return self._edit(message_id, self._body(params.payload, params.multipart), uploaded)

    async def click(self, button):
        """Deliver a click on ``button`` through discord.py's own routing, and wait for it."""
        from discord.webhook import async_ as webhook_async

        bot = await _offline_bot()
        bot.add_dynamic_items(type(button))
        bot.http.edit_message = self.edit_message
        webhook_async.async_context.set(self)
        user = {"id": "200", "username": "kael", "discriminator": "0", "avatar": None}
        interaction = discord.Interaction(
            data={
                "id": str(discord.utils.time_snowflake(discord.utils.utcnow())),
                "application_id": "5",
                "type": 3,
                "token": "token",
                "version": 1,
                "channel": {"id": "888", "type": 1, "recipients": [user]},
                "channel_id": "888",
                "user": user,
                "message": self._message(self.clicked),
                "attachment_size_limit": 10_485_760,
                "authorizing_integration_owners": {},
                "entitlements": [],
                "context": 1,
                "data": {"component_type": 2, "custom_id": "edit:1"},
            },
            state=bot._connection,
        )
        store = bot._connection._view_store
        store.dispatch_view(2, "edit:1", interaction)
        tasks = list(store._ViewStore__tasks)
        assert tasks, "discord.py routed the click to no button"
        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 10)
        assert not [r for r in results if isinstance(r, BaseException)]


async def _refuse_body():
    raise _Discord._refused(discord.HTTPException, 400, 50035, "Invalid Form Body")


async def _drop_connection():
    raise aiohttp.ClientConnectionError("dropped")


async def _hang():
    await asyncio.Event().wait()


class TestAClickThatRaisesIsAnswered:
    """discord.py runs a dynamic item under a handler that only logs, so a person
    whose click failed saw nothing happen."""

    @staticmethod
    def _button(on_click=None, **attributes):
        async def raises(self, interaction):
            raise ConnectionError("the database is down")

        class _Failing(DynamicPersistentButton, template=r"edit:(?P<n>[0-9]+)"):
            def __init__(self, *, n):
                super().__init__(discord.ui.Button(label="Close", custom_id=f"edit:{n}"))

        _Failing.on_click = on_click or raises
        for name, value in attributes.items():
            setattr(_Failing, name, value)
        return _Failing(n="1")

    @staticmethod
    def _shown(server):
        """The private replies the person got, as their embeds' titles and texts."""
        return [
            (embed["title"], embed["description"])
            for number, message in server.messages.items()
            if number != server.clicked and server.flags[number] == 64
            for embed in message.get("embeds", [])
        ]

    async def test_the_person_is_told_and_the_error_is_logged(self, clean_registry, caplog):
        server = _Discord()

        with caplog.at_level(logging.ERROR, logger="cascadeui"):
            await server.click(self._button())

        assert server.calls == ["reply"]
        assert self._shown(server) == [
            ("Something went wrong", DynamicPersistentButton.error_message)
        ]
        [record] = [r for r in caplog.records if "_Failing" in r.getMessage()]
        assert record.name == "cascadeui.components.base"
        assert record.exc_info[0] is ConnectionError

    async def test_error_message_sets_the_text_and_none_sends_nothing(self, clean_registry):
        server = _Discord()
        button = self._button(error_message="The ticket is still open.")
        await server.click(button)
        assert self._shown(server) == [("Something went wrong", "The ticket is still open.")]

        type(button).error_message = None
        server = _Discord()
        await server.click(button)
        assert server.calls == ["defer"]

    async def test_an_error_after_a_reply_keeps_the_reply(self, clean_registry):
        async def on_click(self, interaction):
            await self.respond(interaction, "Closing.")
            raise ConnectionError("the database is down")

        server = _Discord()
        await server.click(self._button(on_click))

        assert "Closing." in [m.get("content") for m in server.messages.values()]
        assert len(self._shown(server)) == 1

    async def test_an_answer_that_came_too_late_says_why_it_failed(
        self, clean_registry, caplog, monkeypatch
    ):
        """In the error's own note, or before Python 3.11 in a warning logged once per class."""
        monkeypatch.setattr("cascadeui.utils.responses._LATE_ANSWER_EXPLAINED", set())

        async def on_click(self, interaction):
            await until(interaction.response.is_done)
            await interaction.response.send_message("Closed.")

        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            await _Discord().click(self._button(on_click, auto_defer_delay=0.05))

        [error] = {r.exc_info[1] for r in caplog.records if r.exc_info}
        notes = "".join(getattr(error, "__notes__", []))
        assert "already acknowledged" in caplog.text + notes

    async def test_an_on_error_answering_too_late_gets_the_default_sent(
        self, clean_registry, caplog
    ):
        """Its answer through interaction.response is refused once the click is
        acknowledged, so the person would see nothing."""

        async def on_error(self, interaction, error):
            await until(interaction.response.is_done)
            await interaction.response.send_message("Sorry!", ephemeral=True)

        server = _Discord()
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            await server.click(self._button(on_error=on_error, auto_defer_delay=0.05))

        assert len(self._shown(server)) == 1
        assert any("respond()" in r.getMessage() for r in caplog.records)

    async def test_the_button_takes_a_new_press_once_the_error_is_shown(self, clean_registry):
        """A second press is dropped while the first has shown nothing. An on_error()
        that replied and went on working (a report to the owner) has shown something."""
        from helpers import make_interaction

        ran, reported = [], asyncio.Event()

        async def on_click(self, interaction):
            ran.append(interaction)
            await interaction.response.defer()
            raise ConnectionError("the database is down")

        async def on_error(self, interaction, error):
            await self.respond(interaction, "Not closed.", ephemeral=True)
            await reported.wait()

        button = self._button(on_click, on_error=on_error)
        message = MagicMock(id=701)
        first, second = (make_interaction(user_id=5, message=message) for _ in range(2))

        clicks = [asyncio.create_task(button.callback(first))]
        await until(lambda: first.followup.send.await_count)
        clicks.append(asyncio.create_task(button.callback(second)))
        try:
            await until(lambda: len(ran) == 2)
        finally:
            reported.set()
            await asyncio.gather(*clicks)

    async def test_an_on_error_that_raises_on_a_failed_check_is_logged(
        self, clean_registry, caplog
    ):
        """discord.py drops what a dynamic item's check raises without logging it,
        which would lose both errors."""

        async def check(self, interaction):
            raise ConnectionError("the database is down")

        async def on_error(self, interaction, error):
            raise RuntimeError("and so is the reporter")

        class _Checked(DynamicPersistentButton, template=r"edit:(?P<n>[0-9]+)"):
            interaction_check = check

            def __init__(self, *, n):
                super().__init__(discord.ui.Button(label="Close", custom_id=f"edit:{n}"))

        _Checked.on_error = on_error
        server = _Discord()
        with caplog.at_level(logging.ERROR, logger="discord"):
            await server.click(_Checked(n="1"))

        assert server.calls == ["defer"]
        (record,) = [r for r in caplog.records if "on_error() of _Checked" in r.getMessage()]
        assert isinstance(record.exc_info[1], RuntimeError)
        assert isinstance(record.exc_info[1].__context__, ConnectionError)


class TestEditMessage:
    """``edit_message()`` changes the message the button is on, whatever answered the click.

    discord.py's ``response.edit_message`` raises once the click is acknowledged,
    and its ``edit_original_response`` fails before that and, once the button has
    replied, overwrites the reply.
    """

    @staticmethod
    def _button(click, delay=0.05):
        class _Edit(DynamicPersistentButton, template=r"edit:(?P<n>[0-9]+)"):
            auto_defer_delay = delay
            raised = None

            def __init__(self, *, n: str):
                super().__init__(discord.ui.Button(label="Close", custom_id=f"edit:{n}"))

            async def on_click(self, interaction):
                try:
                    await click(self, interaction)
                except Exception as error:
                    type(self).raised = error

        return _Edit(n="1")

    @pytest.mark.parametrize("ephemeral", [False, True], ids=["public", "private"])
    async def test_a_quick_edit_answers_the_click_in_one_request(self, clean_registry, ephemeral):
        edited = []

        async def click(button, interaction):
            edited.append(await button.edit_message(interaction, content="Done"))

        server = _Discord(ephemeral=ephemeral)
        await server.click(self._button(click, delay=2.5))

        assert server.messages[701]["content"] == "Done"
        assert server.calls == ["edit"]
        assert (edited[0].id, edited[0].content) == (701, "Done")

    @pytest.mark.parametrize("ephemeral", [False, True], ids=["public", "private"])
    async def test_an_edit_after_the_backstop_acked_still_lands(self, clean_registry, ephemeral):
        edited = []

        async def click(button, interaction):
            await until(lambda: interaction.response.is_done())
            edited.append(await button.edit_message(interaction, content="Done", view=None))

        server = _Discord(ephemeral=ephemeral)
        button = self._button(click)
        await server.click(button)

        assert type(button).raised is None
        assert server.calls == ["defer", "edit original"]
        assert list(server.messages) == [701]
        assert (server.messages[701]["content"], server.messages[701]["components"]) == ("Done", [])
        assert edited[0].id == 701

    async def test_discord_pys_own_edit_raises_after_the_backstop_acked(self, clean_registry):
        """The control: the same click and server, with the edit discord.py teaches."""

        async def click(button, interaction):
            await until(lambda: interaction.response.is_done())
            await interaction.response.edit_message(content="Done")

        server = _Discord()
        button = self._button(click)
        await server.click(button)

        assert isinstance(type(button).raised, discord.InteractionResponded)
        assert server.messages[701]["content"] == "Pending"

    @pytest.mark.parametrize("ephemeral", [False, True], ids=["public", "private"])
    async def test_an_edit_after_a_reply_leaves_the_reply(self, clean_registry, ephemeral):
        async def click(button, interaction):
            await button.respond(interaction, "Working on it", ephemeral=ephemeral)
            await button.edit_message(interaction, content="Done")

        server = _Discord(ephemeral=ephemeral)
        await server.click(self._button(click, delay=2.5))

        shown = [message["content"] for message in server.messages.values()]
        assert shown == ["Done", "Working on it"]

    async def test_an_edit_beside_a_reply_on_its_way_leaves_the_reply(self, clean_registry):
        """Discord took the reply and its answer has not come back, so discord.py records none."""
        replied, go = asyncio.Event(), asyncio.Event()

        async def hold():
            replied.set()
            await go.wait()

        async def click(button, interaction):
            reply = asyncio.create_task(button.respond(interaction, "Working on it"))
            await replied.wait()
            await button.edit_message(interaction, content="Done")
            go.set()
            await reply

        server = _Discord(after={"reply": hold})
        await server.click(self._button(click, delay=2.5))

        shown = [message["content"] for message in server.messages.values()]
        assert shown == ["Done", "Working on it"]

    async def test_an_edit_the_backstop_overtakes_on_the_wire_lands(self, clean_registry):
        """Both requests were sent before either came back, and Discord took the defer."""

        async def click(button, interaction):
            await button.edit_message(interaction, content="Done")

        server = _Discord()

        async def until_deferred():
            while server.answer is None:
                await asyncio.sleep(0.01)

        server.before["edit"] = until_deferred
        button = self._button(click)
        await server.click(button)

        assert type(button).raised is None
        assert server.calls == ["edit", "defer", "edit original"]
        assert server.messages[701]["content"] == "Done"

    async def test_a_slot_taken_as_the_edit_starts_falls_through(self, clean_registry, monkeypatch):
        """Before Python 3.12 the bounded edit starts a loop turn after the slot was read."""

        async def click(button, interaction):
            await interaction.response.defer()
            monkeypatch.setattr(discord.InteractionResponse, "is_done", lambda response: False)
            await button.edit_message(interaction, content="Done")

        server = _Discord()
        button = self._button(click, delay=2.5)
        await server.click(button)

        assert type(button).raised is None
        assert server.messages[701]["content"] == "Done"

    @pytest.mark.parametrize("failure", [_drop_connection, _hang], ids=["dropped", "stalled"])
    async def test_an_edit_discord_never_answered_is_sent_again(self, clean_registry, failure):
        """With its file, which the first request read to the end."""

        async def click(button, interaction):
            file = discord.File(io.BytesIO(b"chart"), filename="chart.png")
            await button.edit_message(interaction, content="Done", attachments=[file])

        server = _Discord(before={"edit": failure})
        button = self._button(click)
        await server.click(button)

        assert type(button).raised is None
        assert server.calls == ["edit", "defer", "edit original"]
        assert server.messages[701]["content"] == "Done"
        assert server.messages[701]["uploaded"] == [b"chart"]

    async def test_an_edit_discord_refuses_raises_and_is_not_repeated(self, clean_registry):
        async def click(button, interaction):
            await button.edit_message(interaction, content="Done")

        server = _Discord(before={"edit": _refuse_body})
        button = self._button(click, delay=2.5)
        await server.click(button)

        assert type(button).raised.code == 50035
        assert server.calls == ["edit", "defer"]

    @pytest.mark.parametrize("slow", [False, True], ids=["quick", "acked"])
    async def test_delete_after_works_whatever_answered_the_click(self, clean_registry, slow):
        async def click(button, interaction):
            if slow:
                await interaction.response.defer()
            await button.edit_message(interaction, content="Closed", delete_after=0.01)

        server = _Discord()
        button = self._button(click, delay=2.5)
        await server.click(button)
        await until(lambda: server.deleted)

        assert type(button).raised is None
        assert server.deleted == [701]

    async def test_a_second_click_after_the_edit_runs(self, clean_registry):
        """The edit showed the person something, so the next click is no double-click."""
        edited, go = asyncio.Event(), asyncio.Event()
        ran = []

        async def click(button, interaction):
            ran.append(interaction)
            if len(ran) == 1:
                await interaction.response.defer()
                await button.edit_message(interaction, content="Working")
                edited.set()
                await go.wait()

        button = self._button(click, delay=2.5)
        first = asyncio.create_task(_Discord().click(button))
        await asyncio.wait_for(edited.wait(), 5)
        await _Discord().click(button)
        go.set()
        await first

        assert len(ran) == 2

    @pytest.mark.parametrize("ephemeral", [False, True], ids=["public", "private"])
    async def test_a_test_can_click_a_button_that_replies_and_then_edits(
        self, clean_registry, ephemeral
    ):
        """Through ``cascadeui.testing``, as a bot's own test presses it."""
        from discord.ui import ActionRow, LayoutView, TextDisplay

        from cascadeui import StatefulLayoutView, card
        from cascadeui.testing import click as press
        from cascadeui.testing import stub_interaction

        async def click(button, interaction):
            await button.respond(interaction, "Closing", ephemeral=True)
            closed = LayoutView()
            closed.add_item(card("## Ticket Closed"))
            await button.edit_message(interaction, view=closed)

        panel = StatefulLayoutView(interaction=stub_interaction(user_id=1, guild_id=2))
        panel.add_item(ActionRow(self._button(click, delay=2.5)))
        await panel.send(ephemeral=ephemeral)

        pressed = await press(panel, "edit:1")

        assert pressed.replies == ["Closing"]
        edit = panel._message.edits[-1]
        shown = [c.content for c in edit["view"].walk_children() if isinstance(c, TextDisplay)]
        assert shown == ["## Ticket Closed"]
        await panel.exit()

    async def test_a_test_can_click_a_button_on_no_message(self, clean_registry):
        """The edit went out, and then read the id of a message that was not there."""

        async def click(button, interaction):
            await button.edit_message(interaction, content="Done")

        button = self._button(click, delay=2.5)
        interaction = StubInteraction(user_id=1)
        await button.callback(interaction)

        assert type(button).raised is None
        assert [edit["content"] for edit in interaction.edits] == ["Done"]

    async def test_a_live_panel_on_the_message_draws_over_the_edit(self, clean_registry):
        """Its tree did not change, so without a note its next redraw matched and sent nothing."""
        from helpers import make_interaction

        from cascadeui import RenderOutcome, StatefulLayoutView, card

        class Panel(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(card("## Queue"))

        panel = Panel(interaction=make_interaction())
        await panel.send()
        assert await panel.redraw() is RenderOutcome.SKIPPED

        async def click(button, interaction):
            await button.edit_message(interaction, content="Closed")

        await _Discord(clicked=panel._message.id).click(self._button(click, delay=2.5))

        assert await panel.redraw() is RenderOutcome.RENDERED
        await panel.exit()

    async def test_an_edit_the_panel_had_on_its_way_is_drawn_again_too(self, clean_registry):
        """Answered after the button's edit, it was recorded as what the message shows."""
        from helpers import make_interaction

        from cascadeui import RenderOutcome, StatefulLayoutView, card

        class Panel(StatefulLayoutView):
            count = 0

            def build_ui(self):
                self.clear_items()
                self.add_item(card(f"## Queue {self.count}"))

        panel = Panel(interaction=make_interaction())
        await panel.send()
        sent, answer = asyncio.Event(), asyncio.Event()

        async def slow(**kwargs):
            sent.set()
            await answer.wait()

        panel._message.edit = AsyncMock(side_effect=slow)
        panel.count = 1
        drawing = asyncio.create_task(panel.redraw())
        await sent.wait()

        async def click(button, interaction):
            await button.edit_message(interaction, content="Closed")

        await _Discord(clicked=panel._message.id).click(self._button(click))
        answer.set()
        await drawing

        assert await panel.redraw() is RenderOutcome.RENDERED
        await panel.exit()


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

            def __init__(self, *, channel_id: int):
                super().__init__(discord.ui.Button(label="s", custom_id=f"staff:{channel_id}"))

            async def interaction_check(self, interaction):
                cls = type(self)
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

    async def test_an_override_that_raises_is_logged_and_the_person_told(
        self, clean_registry, caplog
    ):
        """It was logged and the click acknowledged, so the refused person read nothing."""

        async def on_unauthorized(self, interaction):
            raise RuntimeError("hook broke")

        cls, _ = self._staff(on_unauthorized=on_unauthorized)

        with caplog.at_level(logging.ERROR, logger="cascadeui"):
            interaction = await self._clicked(cls)

        assert _replies(interaction) == [None]  # the error reply is an embed
        interaction.response.defer.assert_not_awaited()
        assert any(isinstance((r.exc_info or (0, 0))[1], RuntimeError) for r in caplog.records)

    async def test_an_on_error_that_raises_too_still_leaves_the_default_reply(
        self, clean_registry, caplog
    ):
        async def broken(self, interaction, *error):
            raise RuntimeError("hook broke")

        cls, _ = self._staff(on_unauthorized=broken, on_error=broken)

        with caplog.at_level(logging.ERROR, logger="cascadeui"):
            interaction = await self._clicked(cls)

        assert _replies(interaction) == [None]
        assert "on_error() of" in caplog.text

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

    async def test_a_check_that_raises_refuses_the_click_and_answers_it(self, clean_registry):
        cls, ran = self._staff(broken=True)

        interaction = await self._clicked(cls)

        assert ran == []
        shown = interaction.response.send_message.await_args.kwargs["embed"]
        assert shown.title == "Something went wrong"

    async def test_the_timer_counts_from_the_check(self, clean_registry):
        # The 3 seconds count from the click; a timer armed only once the
        # callback starts lands late behind a slow check.
        cls, ran = self._staff(allow=True)
        seen = []
        original = cls.interaction_check

        async def watching(self, interaction):
            allowed = await original(self, interaction)
            await until(lambda: interaction.response.defer.await_count)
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
            await until(lambda: interaction.response.is_done())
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
            await until(lambda: interaction.response.is_done())
            await self.respond(interaction, "Ask a moderator.", ephemeral=True)
            raise discord.InteractionResponded(interaction)

        cls.on_unauthorized = on_unauthorized
        bot = await _offline_bot()
        bot.add_dynamic_items(cls)

        interaction = await _click(bot, "staff:9")

        # The error itself still reaches on_error(), as it does on a view.
        assert _replies(interaction) == ["Ask a moderator.", None]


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


class TestADynamicButtonsDialogKeepsItsRule:
    """A modal a dynamic button opened was checked only at the click, so a
    person who lost the permission the button requires still submitted it."""

    MANAGE = discord.Permissions(manage_channels=True)

    @staticmethod
    def _button():
        class _Edit(DynamicPersistentButton, template=r"edit:(?P<channel_id>[0-9]+)"):
            required_permissions = TestADynamicButtonsDialogKeepsItsRule.MANAGE

            def __init__(self, *, channel_id: int):
                super().__init__(discord.ui.Button(label="e", custom_id=f"edit:{channel_id}"))

        return _Edit(channel_id=9)

    @staticmethod
    def _submission(permissions):
        from helpers import make_interaction

        interaction = make_interaction(user_id=100, permissions=permissions)
        interaction.type = discord.InteractionType.modal_submit
        payload = [{"type": 18, "component": {"type": 4, "custom_id": "input_name", "value": "x"}}]
        return interaction, payload

    async def _opened(self, ran):
        from helpers import make_interaction

        from cascadeui import Modal, TextInput

        async def save(interaction, values):
            ran.append(interaction.user.id)

        button = self._button()
        modal = Modal(title="Edit", inputs=[TextInput("Name")], callback=save)
        await button.open_modal(make_interaction(user_id=100, permissions=self.MANAGE), modal)
        return button, modal

    async def test_a_permission_lost_while_the_dialog_was_open_is_refused(self, clean_registry):
        ran = []
        button, modal = await self._opened(ran)

        interaction, payload = self._submission(discord.Permissions.none())
        await modal._scheduled_task(interaction, payload, {})

        assert ran == []
        assert _replies(interaction) == ["You need the **Manage Channels** permission to use this."]

    async def test_a_holder_submits_and_the_buttons_click_timer_is_let_go(self, clean_registry):
        ran = []
        button, modal = await self._opened(ran)

        interaction, payload = self._submission(self.MANAGE)
        await modal._scheduled_task(interaction, payload, {})

        assert ran == [100]
        await asyncio.sleep(0)
        assert button._ack_timer.done()


class TestAHookThatCannotRunIsRefused:
    """An ``on_error(self, error)`` was accepted and raised on the click it was
    there to answer, so the person got no reply."""

    @pytest.mark.parametrize("on_mixin", [False, True])
    @pytest.mark.parametrize(
        "name", ["on_click", "on_error", "on_unauthorized", "on_missing_permissions"]
    )
    def test_each_hook_is_checked_when_the_class_is_defined(self, name, on_mixin):
        async def hook(self):
            pass

        bases, body = (DynamicPersistentButton,), {name: hook}
        if on_mixin:
            bases, body = (type("Mixin", (), body), *bases), {}
        with pytest.raises(TypeError, match=rf"{name}\(\) cannot be called with \(interaction"):
            type("Broken", bases, body, template=r"hooks:broken")

    def test_one_that_takes_more_is_accepted(self):
        class Fine(DynamicPersistentButton, template=r"hooks:fine"):
            def __init__(self):
                super().__init__(discord.ui.Button(label="Fine", custom_id="hooks:fine"))

            async def on_error(self, *args):
                pass

        assert Fine is not None
