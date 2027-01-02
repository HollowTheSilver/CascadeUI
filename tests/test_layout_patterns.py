"""Tests for TabLayoutView and WizardLayoutView (V2 patterns)."""

import asyncio
import subprocess
import sys
import time
import warnings
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ui import ActionRow, Container, LayoutView, TextDisplay
from helpers import make_interaction as _make_interaction

from cascadeui.components.base import StatefulButton
from cascadeui.views.layout import StatefulLayoutView
from cascadeui.views.patterns import (
    MenuLayoutView,
    MenuView,
    PaginatedLayoutView,
    PaginatedView,
    TabLayoutView,
    TabView,
    WizardLayoutView,
    WizardView,
)
from cascadeui.views.view import StatefulView


async def _noop(interaction):
    pass


# // ========================================( TabLayoutView )======================================== // #


class TestTabLayoutViewInit:
    """Basic init and tab switching tests."""

    def test_is_subclass_of_stateful_layout_view(self):
        assert issubclass(TabLayoutView, StatefulLayoutView)

    def test_is_subclass_of_layout_view(self):
        assert issubclass(TabLayoutView, LayoutView)

    def test_init_with_tabs(self):
        async def builder_a():
            return [Container(TextDisplay("Tab A"))]

        async def builder_b():
            return [Container(TextDisplay("Tab B"))]

        interaction = _make_interaction()
        view = TabLayoutView(
            interaction=interaction,
            tabs={"Tab A": builder_a, "Tab B": builder_b},
        )

        assert view.active_tab == "Tab A"
        assert view._active_tab == 0

    def test_has_tab_buttons(self):
        async def builder():
            return [Container(TextDisplay("content"))]

        interaction = _make_interaction()
        view = TabLayoutView(
            interaction=interaction,
            tabs={"First": builder, "Second": builder},
        )

        # Should have an ActionRow with tab buttons
        action_rows = [c for c in view.children if isinstance(c, ActionRow)]
        assert len(action_rows) >= 1

        # Check tab button custom_ids
        tab_row = action_rows[0]
        custom_ids = [getattr(c, "custom_id", None) for c in tab_row.children]
        assert "tab_0" in custom_ids
        assert "tab_1" in custom_ids

    def test_active_tab_property(self):
        async def builder():
            return [Container(TextDisplay("x"))]

        interaction = _make_interaction()
        view = TabLayoutView(
            interaction=interaction,
            tabs={"Alpha": builder, "Beta": builder, "Gamma": builder},
        )

        assert view.active_tab == "Alpha"
        view._active_tab = 2
        assert view.active_tab == "Gamma"


class TestTabLayoutViewRefresh:
    """Tab switching refresh tests."""

    async def test_refresh_tabs_updates_content(self):
        async def builder_a():
            return [Container(TextDisplay("Content A"))]

        async def builder_b():
            return [Container(TextDisplay("Content B"))]

        interaction = _make_interaction()
        view = TabLayoutView(
            interaction=interaction,
            tabs={"A": builder_a, "B": builder_b},
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        view._active_tab = 1
        await view._refresh_tabs()

        view._message.edit.assert_called_once()


# // ========================================( WizardLayoutView )======================================== // #


class TestWizardLayoutViewInit:
    """Basic init tests."""

    def test_is_subclass_of_stateful_layout_view(self):
        assert issubclass(WizardLayoutView, StatefulLayoutView)

    def test_is_subclass_of_layout_view(self):
        assert issubclass(WizardLayoutView, LayoutView)

    def test_init_with_steps(self):
        async def builder():
            return [Container(TextDisplay("Step content"))]

        interaction = _make_interaction()
        view = WizardLayoutView(
            interaction=interaction,
            steps=[
                {"name": "Step 1", "builder": builder},
                {"name": "Step 2", "builder": builder},
            ],
        )

        assert view.current_step == 0
        assert view.step_count == 2

    def test_has_nav_buttons(self):
        async def builder():
            return [Container(TextDisplay("x"))]

        interaction = _make_interaction()
        view = WizardLayoutView(
            interaction=interaction,
            steps=[{"name": "S1", "builder": builder}],
        )

        # Find nav ActionRow with wizard buttons
        all_custom_ids = []
        for child in view.children:
            if isinstance(child, ActionRow):
                for item in child.children:
                    cid = getattr(item, "custom_id", None)
                    if cid:
                        all_custom_ids.append(cid)

        # Back and the forward button carry the step they were drawn for, and
        # the forward button what it does (one step: finish).
        assert "wizard_back:0" in all_custom_ids
        assert "wizard_indicator" in all_custom_ids
        assert "wizard_finish:0" in all_custom_ids

    def test_single_step_shows_finish(self):
        async def builder():
            return [Container(TextDisplay("only step"))]

        interaction = _make_interaction()
        view = WizardLayoutView(
            interaction=interaction,
            steps=[{"name": "Only", "builder": builder}],
        )

        assert view._next_btn.custom_id == "wizard_finish:0"
        assert view._next_btn.label == "Finish"


class TestWizardLayoutViewNavigation:
    """Step navigation tests."""

    async def test_go_next_advances_step(self):
        async def builder():
            return [Container(TextDisplay("step"))]

        interaction = _make_interaction()
        view = WizardLayoutView(
            interaction=interaction,
            steps=[
                {"name": "Step 1", "builder": builder},
                {"name": "Step 2", "builder": builder},
                {"name": "Step 3", "builder": builder},
            ],
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        nav_interaction = _make_interaction()
        await view._go_next(nav_interaction)

        assert view._current_step == 1

    async def test_go_back_decrements_step(self):
        async def builder():
            return [Container(TextDisplay("step"))]

        interaction = _make_interaction()
        view = WizardLayoutView(
            interaction=interaction,
            steps=[
                {"name": "Step 1", "builder": builder},
                {"name": "Step 2", "builder": builder},
            ],
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        # Go to step 2
        nav_interaction = _make_interaction()
        await view._go_next(nav_interaction)
        assert view._current_step == 1

        # Go back to step 1
        back_interaction = _make_interaction()
        await view._go_back(back_interaction)
        assert view._current_step == 0

    async def test_go_back_at_first_step_noop(self):
        async def builder():
            return [Container(TextDisplay("step"))]

        interaction = _make_interaction()
        view = WizardLayoutView(
            interaction=interaction,
            steps=[{"name": "Only", "builder": builder}],
        )

        nav_interaction = _make_interaction()
        await view._go_back(nav_interaction)

        assert view._current_step == 0

    async def test_finish_calls_on_finish(self):
        async def builder():
            return [Container(TextDisplay("step"))]

        finish_called = []

        class FinishWizard(WizardLayoutView):
            async def on_finish(self, interaction):
                finish_called.append(True)
                if not interaction.response.is_done():
                    await interaction.response.defer()

        interaction = _make_interaction()
        view = FinishWizard(
            interaction=interaction,
            steps=[{"name": "Only", "builder": builder}],
        )

        nav_interaction = _make_interaction()
        await view._go_next(nav_interaction)

        assert len(finish_called) == 1

    async def test_validator_blocks_next(self):
        async def builder():
            return [Container(TextDisplay("step"))]

        async def failing_validator():
            return False, "Validation failed"

        interaction = _make_interaction()
        view = WizardLayoutView(
            interaction=interaction,
            steps=[
                {"name": "Step 1", "builder": builder, "validator": failing_validator},
                {"name": "Step 2", "builder": builder},
            ],
        )

        nav_interaction = _make_interaction()
        await view._go_next(nav_interaction)

        # Should not advance
        assert view._current_step == 0
        nav_interaction.response.send_message.assert_called_once_with(
            "Validation failed", ephemeral=True
        )


class TestCompositeHostSeams:
    """The V2 composites probe host render seams by name, not by type.

    The component layer cannot import views without a cycle, so
    ``_rerender_host`` duck-types each seam. That makes the seam names a
    cross-package contract: renaming one silently stops composites from
    re-rendering inside that host.
    """

    def test_probed_host_seams_still_exist(self):
        """A rename check only. The behavior these seams drive is covered
        end to end by ``test_collapsible_toggle_rebuilds_tab`` in
        ``tests/test_tab_patterns.py``; this catches the cheaper failure of
        one of the three names disappearing, which that test would report
        as a confusing render failure rather than a missing attribute.
        """
        from cascadeui.views._loading import _LoadingMixin
        from cascadeui.views.layout import StatefulLayoutView
        from cascadeui.views.patterns.tabs import TabLayoutView

        assert TabLayoutView.redraw is not _LoadingMixin.redraw
        assert hasattr(_LoadingMixin, "_reload_for_composite")
        assert hasattr(StatefulLayoutView, "reload")
        assert hasattr(StatefulLayoutView, "refresh")

    def test_probe_order_prefers_a_redraw_then_build_ui_then_reload(self):
        """The seam order is load-bearing: a pattern draws its composites through
        its own redraw(), and the reload after build_ui would fetch through
        on_load() again on every click, so the redraw has to be probed first.
        """
        import inspect

        from cascadeui.components.patterns import v2

        # The body after the docstring, which names the seams in its own order.
        src = inspect.getsource(v2._rerender_host).split('"""', 2)[2]
        positions = [src.index(name) for name in ("_pattern_redraw", "build_ui", "reload")]
        assert positions == sorted(positions)


class TestGotoModalHookIsGuarded:
    """The goto-modal fires ``on_page_changed`` after moving the cursor.

    A raising override leaves the page as it was, as on the Next button, and
    the person who sent the modal is told.
    """

    async def test_a_raising_hook_leaves_the_page_and_is_answered(self):
        import discord

        from cascadeui import PaginatedView

        class Raising(PaginatedView):
            async def on_page_changed(self, page):
                raise RuntimeError("hook failed")

        pages = [discord.Embed(title=str(i)) for i in range(10)]
        view = Raising(pages=pages, interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        opener = _make_interaction()
        goto = next(c for c in view.children if getattr(c, "custom_id", None) == "paginated_goto")
        await goto.callback(opener)
        modal = opener.response.send_modal.call_args.args[0]
        modal.page_input._value = "3"

        submission = _make_interaction()
        await modal.on_submit(submission)

        assert view.current_page == 0
        embed = submission.response.send_message.call_args.kwargs["embed"]
        assert embed.description == view.error_message


class TestAutoExitButton:
    """``auto_exit_button`` adds the library's Exit button to a pattern and
    keeps it through every re-render, as ``MenuView`` already did."""

    @staticmethod
    def _exits(view):
        from cascadeui.components.base import StatefulButton

        return [
            b for b in view.walk_children() if isinstance(b, StatefulButton) and b.label == "Exit"
        ]

    @staticmethod
    async def _paginated_v2(flag):
        from cascadeui.views.patterns import PaginatedLayoutView

        class _View(PaginatedLayoutView):
            auto_exit_button = flag

        view = await _View.from_data(
            list(range(20)),
            per_page=5,
            formatter=lambda chunk: [TextDisplay(str(chunk))],
            interaction=_make_interaction(),
        )
        return view, lambda: view.show_page(1)

    @staticmethod
    async def _paginated_v1(flag):
        import discord

        from cascadeui.views.patterns import PaginatedView

        class _View(PaginatedView):
            auto_exit_button = flag

        pages = [discord.Embed(title=str(i)) for i in range(4)]
        view = _View(pages=pages, interaction=_make_interaction())
        return view, lambda: view.show_page(1)

    @staticmethod
    async def _tabs_v2(flag):
        class _View(TabLayoutView):
            auto_exit_button = flag

        async def builder():
            return [Container(TextDisplay("tab"))]

        view = _View(interaction=_make_interaction(), tabs={"A": builder, "B": builder})
        await view.on_load()
        return view, lambda: view.show_tab("B")

    @staticmethod
    async def _tabs_v1(flag):
        import discord

        from cascadeui.views.patterns import TabView

        class _View(TabView):
            auto_exit_button = flag

        async def builder():
            return discord.Embed(title="tab")

        view = _View(interaction=_make_interaction(), tabs={"A": builder, "B": builder})
        return view, lambda: view.show_tab("B")

    @staticmethod
    async def _wizard_v2(flag):
        class _View(WizardLayoutView):
            auto_exit_button = flag

        async def builder():
            return [Container(TextDisplay("step"))]

        view = _View(
            interaction=_make_interaction(),
            steps=[{"name": "A", "builder": builder}, {"name": "B", "builder": builder}],
        )
        await view.on_load()
        return view, lambda: view._go_next(_make_interaction())

    @staticmethod
    async def _wizard_v1(flag):
        import discord

        from cascadeui.views.patterns import WizardView

        class _View(WizardView):
            auto_exit_button = flag

        async def builder():
            return discord.Embed(title="step")

        view = _View(
            interaction=_make_interaction(),
            steps=[{"name": "A", "builder": builder}, {"name": "B", "builder": builder}],
        )
        return view, lambda: view._go_next(_make_interaction())

    @staticmethod
    async def _form(cls_name, flag):
        from cascadeui.views import patterns

        base = getattr(patterns, cls_name)

        class _View(base):
            auto_exit_button = flag

        view = _View(
            interaction=_make_interaction(),
            fields=[{"id": "n", "type": "text", "label": "Name"}],
        )
        view.refresh = AsyncMock()
        return view, view._update_form_display

    FACTORIES = [
        "_paginated_v2",
        "_paginated_v1",
        "_tabs_v2",
        "_tabs_v1",
        "_wizard_v2",
        "_wizard_v1",
        "form:FormLayoutView",
        "form:FormView",
    ]

    async def _build(self, name, flag):
        if name.startswith("form:"):
            return await self._form(name.split(":")[1], flag)
        return await getattr(self, name)(flag)

    @pytest.mark.parametrize("name", FACTORIES)
    async def test_the_exit_survives_a_re_render(self, name):
        view, re_render = await self._build(name, True)
        assert len(self._exits(view)) == 1

        result = re_render()
        if hasattr(result, "__await__"):
            await result

        assert len(self._exits(view)) == 1

    @pytest.mark.parametrize("name", FACTORIES)
    async def test_off_by_default(self, name):
        view, _ = await self._build(name, False)

        assert self._exits(view) == []

    def test_a_non_bool_value_is_refused_at_class_definition(self):
        from cascadeui.views.patterns import FormLayoutView, PaginatedLayoutView, TabView

        for base in (PaginatedLayoutView, TabView, WizardLayoutView, FormLayoutView):
            with pytest.raises(TypeError, match="auto_exit_button must be a bool"):
                type("_Bad", (base,), {"auto_exit_button": 1})

    EXIT_IDS = {
        "_paginated_v2": "paginated_exit",
        "_paginated_v1": "paginated_exit",
        "_tabs_v2": "tab_exit",
        "_tabs_v1": "tab_exit",
        "_wizard_v2": "wizard_exit",
        "_wizard_v1": "wizard_exit",
        "form:FormLayoutView": "form_exit",
        "form:FormView": "form_exit",
    }

    @pytest.mark.parametrize("name", FACTORIES)
    async def test_the_exit_has_a_fixed_id(self, name):
        """A generated id changes every run, so on a persistent panel the
        Exit button stopped answering after a restart."""
        view, _ = await self._build(name, True)

        assert [b.custom_id for b in self._exits(view)] == [self.EXIT_IDS[name]]

    @staticmethod
    def _menu(cls, **attrs):
        page_base = StatefulLayoutView if issubclass(cls, StatefulLayoutView) else StatefulView
        _Page = type("_Page", (page_base,), {})
        menu_cls = type("_Menu", (cls,), attrs)
        return menu_cls(interaction=_make_interaction(), categories=[{"label": "A", "view": _Page}])

    @pytest.mark.parametrize("cls", [MenuView, MenuLayoutView])
    def test_the_menu_exit_has_a_fixed_id(self, cls):
        view = self._menu(cls)

        assert [b.custom_id for b in self._exits(view)] == ["menu_exit"]

    @staticmethod
    async def _render(re_render):
        result = re_render()
        if hasattr(result, "__await__"):
            await result

    @pytest.mark.parametrize("name", FACTORIES)
    async def test_an_instance_override_adds_the_exit_at_the_next_render(self, name):
        """The button was added while the view was built, so a value set on
        the instance afterwards was accepted and did nothing."""
        view, re_render = await self._build(name, False)

        view.set_class_attribute("auto_exit_button", True)
        await self._render(re_render)
        await self._render(re_render)

        assert len(self._exits(view)) == 1

    @pytest.mark.parametrize("name", FACTORIES)
    async def test_an_instance_override_removes_the_exit_at_the_next_render(self, name):
        view, re_render = await self._build(name, True)

        view.set_class_attribute("auto_exit_button", False)
        await self._render(re_render)

        assert self._exits(view) == []

    @staticmethod
    def _fills_row_4(self):
        for i in range(5):
            self.add_item(StatefulButton(label=f"Extra {i}", row=4, callback=_noop))

    def test_a_full_row_4_names_the_attribute(self):
        """discord.py's own error names only the row, not the setting that put
        a sixth button on it."""
        import discord

        from cascadeui.views.patterns import PaginatedView, TabView

        async def builder():
            return discord.Embed(title="tab")

        builds = [
            lambda: type(
                "_P",
                (PaginatedView,),
                {"auto_exit_button": True, "build_extra_items": self._fills_row_4},
            )(pages=[discord.Embed(title="1")], interaction=_make_interaction()),
            lambda: type(
                "_T",
                (TabView,),
                {"auto_exit_button": True, "build_extra_items": self._fills_row_4},
            )(interaction=_make_interaction(), tabs={"A": builder}),
            lambda: self._menu(MenuView, build_extra_items=self._fills_row_4),
        ]
        for build in builds:
            with pytest.raises(ValueError, match="auto_exit_button puts an Exit button on row 4"):
                build()

    # The wizard's step buttons take three of row 4.
    @pytest.mark.parametrize("pattern, room", [("paginated", 5), ("tabs", 5), ("wizard", 2)])
    def test_an_exit_a_v1_row_has_no_room_for_is_refused_when_set(self, pattern, room):
        """A V1 pattern's controls are built once, so row 4 as it stands is
        the row the next render lays out, and the call fails, not a click."""
        import discord

        from cascadeui.views.patterns import PaginatedView, TabView, WizardView

        def fills(view):
            for i in range(room):
                view.add_item(StatefulButton(label=f"Extra {i}", row=4, callback=_noop))

        async def embed():
            return discord.Embed(title="x")

        base = {"paginated": PaginatedView, "tabs": TabView, "wizard": WizardView}[pattern]
        cls = type("_V", (base,), {"build_extra_items": fills})
        view = {
            "paginated": lambda: cls(
                pages=[discord.Embed(title="1")], interaction=_make_interaction()
            ),
            "tabs": lambda: cls(interaction=_make_interaction(), tabs={"A": embed}),
            "wizard": lambda: cls(
                interaction=_make_interaction(),
                steps=[{"name": "A", "builder": embed}, {"name": "B", "builder": embed}],
            ),
        }[pattern]()
        before = [id(item) for item in view.children]

        with pytest.raises(ValueError, match=r"\('auto_exit_button', True\) on _V puts an Exit"):
            view.set_class_attribute("auto_exit_button", True)

        assert view.auto_exit_button is False
        assert "auto_exit_button" not in view._class_overrides
        assert [id(item) for item in view.children] == before

    @pytest.mark.parametrize("name", FACTORIES[:6])
    async def test_a_callers_button_with_the_exit_id_is_kept(self, name, monkeypatch):
        """The Exit was found by its id alone, so with the setting off a
        caller's own button that used the same id was removed at the first
        render."""
        exit_id = self.EXIT_IDS[name]

        def extras(view):
            quit_button = StatefulButton(label="Quit", custom_id=exit_id, callback=_noop)
            view.add_item(ActionRow(quit_button))

        base = {
            "_paginated_v2": "PaginatedLayoutView",
            "_tabs_v2": "TabLayoutView",
            "_wizard_v2": "WizardLayoutView",
        }.get(name)
        if base is not None:
            from cascadeui.views import patterns

            monkeypatch.setattr(getattr(patterns, base), "build_extra_items", extras)
            view, re_render = await self._build(name, False)
        else:
            view, re_render = await self._build(name, False)
            view.add_item(StatefulButton(label="Quit", custom_id=exit_id, row=3, callback=_noop))

        await self._render(re_render)
        await self._render(re_render)

        quits = [b for b in view.walk_children() if getattr(b, "label", None) == "Quit"]
        assert [b.custom_id for b in quits] == [exit_id]


class TestInstanceOverridesApply:
    """An attribute set with ``set_class_attribute()`` after construction takes
    effect from the next render. Each was read only while the view was built,
    so the override was accepted and the first message showed the class value."""

    @staticmethod
    def _buttons(view):
        import discord

        walk = view.walk_children() if hasattr(view, "walk_children") else view.children
        return [c for c in walk if isinstance(c, discord.ui.Button)]

    @staticmethod
    def _text(view):
        return " ".join(c.content for c in view.walk_children() if isinstance(c, TextDisplay))

    @pytest.mark.parametrize("version", ["v1", "v2"])
    async def test_a_paginated_nav_label_shows_in_the_first_message(self, version):
        import discord

        from cascadeui.views.patterns import PaginatedLayoutView, PaginatedView

        if version == "v2":
            view = await PaginatedLayoutView.from_data(
                list(range(6)),
                per_page=1,
                formatter=lambda chunk: [TextDisplay(str(chunk))],
                interaction=_make_interaction(),
            )
        else:
            view = PaginatedView(
                pages=[discord.Embed(title=str(i)) for i in range(6)],
                interaction=_make_interaction(),
            )
        view.set_class_attribute("next_button_label", "Onward")
        view.set_class_attribute("jump_threshold", 100)

        await view.send()

        labels = [b.label for b in self._buttons(view)]
        assert "Onward" in labels
        assert len(labels) == 3  # prev, indicator, next: no jump buttons under 100 pages

    async def test_a_paginated_layout_flag_shows_in_the_first_message(self):
        from cascadeui.views.patterns import PaginatedLayoutView

        view = await PaginatedLayoutView.from_data(
            list(range(3)),
            per_page=1,
            formatter=lambda chunk: [TextDisplay(str(chunk))],
            interaction=_make_interaction(),
        )
        view.set_class_attribute("nav_inside_container", True)

        await view.send()

        assert [type(c) for c in view.children] == [Container]

    async def test_the_wizards_back_label_shows_in_the_first_message(self):
        async def builder():
            return [Container(TextDisplay("step"))]

        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[{"name": "A", "builder": builder}, {"name": "B", "builder": builder}],
        )
        view.set_class_attribute("back_button_label", "Previous")

        await view.send()

        assert "Previous" in [b.label for b in self._buttons(view)]

    @pytest.mark.parametrize("cls_name", ["FormLayoutView", "FormView"])
    async def test_the_forms_edit_label_shows_in_the_first_message(self, cls_name):
        from cascadeui.views import patterns

        view = getattr(patterns, cls_name)(
            interaction=_make_interaction(),
            fields=[{"id": "n", "type": "text", "label": "Name"}],
        )
        view.set_class_attribute("text_edit_button_label", "Type it")

        await view.send()

        assert "Type it" in [b.label for b in self._buttons(view)]

    async def test_the_tab_row_layout_shows_in_the_first_message(self):
        async def builder():
            return [Container(TextDisplay("tab"))]

        view = TabLayoutView(
            interaction=_make_interaction(), tabs={f"T{i}": builder for i in range(7)}
        )
        view.set_class_attribute("tab_overflow_policy", (2, 5))

        await view.send()

        rows = [len(c.children) for c in view.children if isinstance(c, ActionRow)]
        assert rows[:2] == [2, 5]

    async def test_a_v1_tab_row_layout_shows_in_the_first_message(self):
        import discord

        from cascadeui.views.patterns import TabView

        async def builder():
            return discord.Embed(title="tab")

        view = TabView(interaction=_make_interaction(), tabs={f"T{i}": builder for i in range(7)})
        view.set_class_attribute("tab_overflow_policy", (2, 5))

        await view.send()

        rows = [b.row for b in self._buttons(view) if (b.custom_id or "").startswith("tab_")]
        assert [rows.count(0), rows.count(1)] == [2, 5]

    async def test_a_v1_tab_row_layout_assigned_in_init_shows_in_the_first_message(self):
        """An assignment bypasses set_class_attribute's re-lay, so only the render's
        check against the layout the rows were built from applies it."""
        import discord

        from cascadeui.views.patterns import TabView

        async def builder():
            return discord.Embed(title="tab")

        class _Assigned(TabView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.tab_overflow_policy = (2, 5)

        view = _Assigned(interaction=_make_interaction(), tabs={f"T{i}": builder for i in range(7)})

        await view.send()

        rows = [b.row for b in self._buttons(view) if (b.custom_id or "").startswith("tab_")]
        assert [rows.count(0), rows.count(1)] == [2, 5]

    def test_an_invalid_tab_row_layout_is_refused(self):
        """The class body refused it; the instance override skipped that check."""
        view = TabLayoutView(interaction=_make_interaction(), tabs={"A": lambda: []})

        with pytest.raises(ValueError, match="not a valid preset"):
            view.set_class_attribute("tab_overflow_policy", "select")

    @pytest.mark.parametrize("cls", [MenuLayoutView, MenuView])
    async def test_the_menu_style_shows_in_the_first_message(self, cls):
        import discord

        # A menu pushes only within its own version.
        screen = type(
            "_Screen", (StatefulLayoutView if cls is MenuLayoutView else StatefulView,), {}
        )
        view = cls(interaction=_make_interaction(), categories=[{"label": "Go", "view": screen}])
        view.set_class_attribute("menu_style", discord.ButtonStyle.danger)

        await view.send()

        assert discord.ButtonStyle.danger in [b.style for b in self._buttons(view)]

    @pytest.mark.parametrize("cls", [MenuLayoutView, MenuView])
    async def test_a_menu_without_its_exit_sends_without_it(self, cls):
        screen = type(
            "_Screen", (StatefulLayoutView if cls is MenuLayoutView else StatefulView,), {}
        )
        view = cls(interaction=_make_interaction(), categories=[{"label": "Go", "view": screen}])
        view.set_class_attribute("auto_exit_button", False)

        await view.send()

        assert "menu_exit" not in [b.custom_id for b in self._buttons(view)]

    async def test_a_role_panel_title_shows_in_the_first_message(self):
        from cascadeui import RoleCategory, RolesLayoutView

        class _Panel(RolesLayoutView):
            categories = [RoleCategory(name="OverrideTitleProbe", roles={"A": 1})]

        view = _Panel(interaction=_make_interaction())
        view.set_class_attribute("title", "Pick your roles")

        await view.send()

        assert "Pick your roles" in self._text(view)

    def test_undo_turned_on_for_one_instance_is_tracked(self):
        view = StatefulView(interaction=_make_interaction())

        view.set_class_attribute("enable_undo", True)
        view.set_class_attribute("undo_limit", 7)

        assert view.state_store._undo_enabled_views[view.id] == 7
        view.set_class_attribute("enable_undo", False)
        assert view.id not in view.state_store._undo_enabled_views

    def test_a_subscription_override_reaches_the_store(self):
        class _Watcher(StatefulView):
            subscribed_actions = {"A"}

        view = _Watcher(interaction=_make_interaction())

        view.set_class_attribute("subscribed_actions", {"B"})

        assert view.state_store.subscribers[view.id][1] == {"B"}

    def test_a_subscription_override_works_without_a_class_declaration(self):
        """The base class did not declare the attribute, so the override was
        refused as an unknown name on a class that kept the default."""

        class _Plain(StatefulView):
            pass

        view = _Plain(interaction=_make_interaction())

        view.set_class_attribute("subscribed_actions", {"B"})

        assert view.state_store.subscribers[view.id][1] == {"B"}
        assert _Plain.subscribed_actions == set()

    def test_a_mixin_listed_after_the_view_class_sets_the_subscription(self):
        """The base class's declared default sits ahead of such a mixin in the
        MRO, so the mixin's actions were dropped and the view stopped
        rendering on them, with nothing raised."""

        class _ScoreActions:
            subscribed_actions = {"SCORE_CHANGED"}

        class _Board(StatefulView, _ScoreActions):
            pass

        view = _Board(interaction=_make_interaction())

        assert view.state_store.subscribers[view.id][1] == {"SCORE_CHANGED"}

    async def test_an_override_on_an_exited_view_leaves_the_store_alone(self):
        """A subscription override on an exited view raised ``KeyError`` (its
        subscriber was gone), and an undo override tracked a dead view again."""

        class _Watcher(StatefulView):
            subscribed_actions = {"A"}

        view = _Watcher(interaction=_make_interaction())
        await view.send()
        await view.exit()

        view.set_class_attribute("subscribed_actions", {"B"})
        view.set_class_attribute("enable_undo", True)

        assert view.id not in view.state_store._undo_enabled_views

    @pytest.mark.parametrize("given", ["no_content", "explicit_embed"])
    async def test_a_v1_tab_exit_override_shows_in_the_first_message(self, given):
        """With content of the caller's own, the first message went out before
        the controls were matched to the override, so it had no Exit."""
        import discord

        from cascadeui.views.patterns import TabView

        async def builder():
            return discord.Embed(title="tab")

        view = TabView(interaction=_make_interaction(), tabs={"A": builder, "B": builder})
        view.set_class_attribute("auto_exit_button", True)
        kwargs = {"embed": discord.Embed(title="welcome")} if given == "explicit_embed" else {}

        await view.send(**kwargs)

        assert "tab_exit" in [b.custom_id for b in self._buttons(view)]


class TestTextPassedToSendShowsAboveTheBody:
    """A V1 pattern sent with content= posted that text alone: its own embed
    did not show until a click redrew the panel."""

    @staticmethod
    def _view(kind, interaction):
        import discord

        from cascadeui.views.patterns import FormView, PaginatedView, TabView, WizardView

        body = discord.Embed(title="body")
        return {
            "paginated": lambda: PaginatedView(
                pages=[body, discord.Embed(title="two")], interaction=interaction
            ),
            "tabs": lambda: TabView(
                tabs={"A": lambda: body, "B": lambda: body}, interaction=interaction
            ),
            "wizard": lambda: WizardView(
                steps=[
                    {"name": "One", "builder": lambda: body},
                    {"name": "Two", "builder": lambda: body},
                ],
                interaction=interaction,
            ),
            "form": lambda: FormView(
                fields=[{"id": "name", "label": "Name", "type": "text"}], interaction=interaction
            ),
            "menu": lambda: MenuView(
                categories=[{"label": "A", "view": StatefulView}], interaction=interaction
            ),
        }[kind]()

    @pytest.mark.parametrize("kind", ["paginated", "tabs", "wizard", "form", "menu"])
    async def test_content_goes_out_with_the_views_embed(self, kind):
        interaction = _make_interaction()
        view = self._view(kind, interaction)

        await view.send(content="Header")

        sent = interaction.response.send_message.call_args.kwargs
        assert sent["content"] == "Header"
        assert sent.get("embed") is not None

    @pytest.mark.parametrize("kind", ["paginated", "tabs", "wizard", "form", "menu"])
    async def test_an_embed_passed_to_send_wins_over_the_views_embed(self, kind):
        import discord

        interaction = _make_interaction()
        view = self._view(kind, interaction)
        mine = [discord.Embed(title="mine")]

        await view.send(embeds=mine)

        sent = interaction.response.send_message.call_args.kwargs
        assert sent["embeds"] is mine
        assert "embed" not in sent


class TestOverridingABuildSeamStillSends:
    """A subclass that replaces a pattern's build step without calling
    ``super()`` never reached the step that records what the tree was built
    from, and its first ``send()`` raised ``AttributeError``."""

    @staticmethod
    async def _sent(view):
        await view.send()
        return view

    async def test_a_menu_whose_build_ui_skips_super(self):
        class _Menu(MenuLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("custom"))

        view = await self._sent(
            _Menu(
                interaction=_make_interaction(),
                categories=[{"label": "A", "view": StatefulLayoutView}],
            )
        )

        assert [c.content for c in view.children if isinstance(c, TextDisplay)] == ["custom"]

    async def test_a_role_panel_whose_build_ui_skips_super(self):
        from cascadeui import RoleCategory, RolesLayoutView

        class _Panel(RolesLayoutView):
            categories = [RoleCategory(name="SkipSuperProbe", roles={"A": 1})]

            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("custom"))

        view = await self._sent(_Panel(interaction=_make_interaction()))

        assert [c.content for c in view.children if isinstance(c, TextDisplay)] == ["custom"]

    async def test_a_v1_form_whose_build_skips_the_controls(self):
        from cascadeui.views.patterns import FormView

        class _Form(FormView):
            def _build_form(self):
                pass

        view = await self._sent(
            _Form(
                interaction=_make_interaction(),
                fields=[{"id": "n", "type": "text", "label": "Name"}],
            )
        )

        assert view.children == []

    async def test_a_v2_form_whose_display_is_its_own(self):
        from cascadeui.views.patterns import FormLayoutView

        class _Form(FormLayoutView):
            def _rebuild_display(self):
                self.clear_items()
                self.add_item(TextDisplay("custom"))

        view = await self._sent(
            _Form(
                interaction=_make_interaction(),
                fields=[{"id": "n", "type": "text", "label": "Name"}],
            )
        )

        assert [c.content for c in view.children if isinstance(c, TextDisplay)] == ["custom"]


class TestInstanceOverrideEdges:
    async def test_a_v2_indicator_label_applies_on_reload(self):
        """The indicator's label and format were left out of what the nav is
        built from, so a reload kept the old label until the next page turn."""
        from cascadeui.views.patterns import PaginatedLayoutView

        view = await PaginatedLayoutView.from_data(
            list(range(60)),
            per_page=1,
            formatter=lambda chunk: [TextDisplay(str(chunk))],
            interaction=_make_interaction(),
        )
        await view.send()

        view.set_class_attribute("indicator_button_label", "Pick a page")
        await view.reload()

        assert view._indicator_btn.label == "Pick a page"

    async def test_a_v1_tab_layout_the_rows_cannot_hold_is_refused_where_it_is_set(self):
        """The re-lay raised discord.py's row error inside a later click,
        naming neither the attribute nor the fix, and left a tab off the view."""
        import discord

        from cascadeui.views.patterns import TabView

        class _Tabs(TabView):
            def build_extra_items(self):
                for i in range(5):
                    self.add_item(StatefulButton(label=f"Extra {i}", row=4, callback=_noop))

        async def builder():
            return discord.Embed(title="tab")

        view = _Tabs(interaction=_make_interaction(), tabs={f"T{i}": builder for i in range(5)})
        await view.send()

        with pytest.raises(ValueError, match=r"tab_overflow_policy \(1, 1, 1, 1, 1\) puts a tab"):
            view.set_class_attribute("tab_overflow_policy", (1, 1, 1, 1, 1))

        assert view.tab_overflow_policy == "fill"
        tabs = [c.label for c in view.children if (c.custom_id or "").startswith("tab_")]
        assert tabs == ["T0", "T1", "T2", "T3", "T4"]
        await view.show_tab("T4")


class TestOverridesSurviveARebuild:
    """``pop()`` and the Continue button rebuild a view from its constructor
    kwargs, which cannot carry ``set_class_attribute()`` overrides, so the
    rebuilt view read its class values again."""

    async def test_a_label_override_is_still_shown_after_back(self):
        import discord
        from helpers import RenderableLayoutView

        from cascadeui.views.patterns import PaginatedLayoutView

        pages = await PaginatedLayoutView.from_data(
            list(range(30)),
            per_page=5,
            formatter=lambda chunk: [TextDisplay(str(chunk))],
            interaction=_make_interaction(),
        )
        pages.set_class_attribute("next_button_label", "Suivant")
        await pages.send()

        child = await pages.push(RenderableLayoutView, _make_interaction())
        back = await child.pop(_make_interaction())

        labels = [c.label for c in back.walk_children() if isinstance(c, discord.ui.Button)]
        assert "Suivant" in labels

    async def test_a_limit_override_holds_on_the_root_after_back(self):
        from helpers import RenderableLayoutView

        class Root(RenderableLayoutView):
            pass

        root = Root(interaction=_make_interaction())
        root.set_class_attribute("instance_limit", 1)
        root.set_class_attribute("participant_limit", 2)
        await root.send()

        child = await root.push(RenderableLayoutView, _make_interaction())
        back = await child.pop(_make_interaction())
        again = await back.push(RenderableLayoutView, _make_interaction())

        assert (back.instance_limit, back.participant_limit) == (1, 2)
        assert again._root_instance_limit() == 1


# // ========================================( Renamed Hooks )======================================== // #


class TestContentWrittenInTheClassBody:
    """A pattern reads its content from its constructor. A form or a paginator given
    it in the class body showed an empty panel, where the others said why."""

    @pytest.mark.parametrize(
        "pattern, name, value",
        [
            ("FormLayoutView", "fields", [{"id": "name", "label": "Name"}]),
            ("FormView", "fields", [{"id": "name", "label": "Name"}]),
            ("PaginatedLayoutView", "pages", ["one"]),
            ("PaginatedView", "pages", ["one"]),
        ],
    )
    async def test_it_is_refused_naming_the_fix(self, pattern, name, value):
        import cascadeui

        Declared = type("Declared", (getattr(cascadeui, pattern),), {name: value})

        with pytest.raises(
            TypeError, match=rf"(?s)Declared\.{name} is set in the class body.*{name}="
        ):
            Declared()
        assert getattr(Declared(**{name: value}), name)


class TestPatternHooksArePublic:
    """The pattern hooks the guides taught under private names are public; the
    old names keep working with a DeprecationWarning through their deprecation window."""

    HOOKS = [
        ("PaginatedView", "_build_extra_items", "build_extra_items"),
        ("PaginatedLayoutView", "_build_extra_items", "build_extra_items"),
        ("TabView", "_build_extra_items", "build_extra_items"),
        ("TabLayoutView", "_build_extra_items", "build_extra_items"),
        ("TabLayoutView", "_build_tab_rows", "build_tab_rows"),
        ("WizardLayoutView", "_build_extra_items", "build_extra_items"),
        ("WizardLayoutView", "_build_progress_header", "build_progress_header"),
        ("MenuView", "_build_extra_items", "build_extra_items"),
        ("MenuView", "_build_category_button", "build_category_button"),
        ("MenuLayoutView", "_build_category_item", "build_category_item"),
        ("MenuLayoutView", "_build_category_card", "build_menu_card"),
        ("StatefulLayoutView", "_freeze_components", "freeze_components"),
        ("TabView", "refresh_content", "redraw"),
        ("TabLayoutView", "refresh_content", "redraw"),
        ("WizardView", "refresh_content", "redraw"),
        ("WizardLayoutView", "refresh_content", "redraw"),
    ]

    @pytest.mark.parametrize("base_name, old, new", HOOKS)
    def test_an_override_of_the_old_name_is_called_through_the_new_one(self, base_name, old, new):
        import cascadeui

        base = getattr(cascadeui, base_name)

        def legacy(self, *args, **kwargs):
            return getattr(base, new)(self, *args, **kwargs)

        with pytest.warns(DeprecationWarning, match=rf"rename it {new}\(\)") as caught:
            cls = type("_Legacy", (base,), {old: legacy})

        assert cls.__dict__[new] is legacy
        assert caught[0].filename == __file__

    @pytest.mark.parametrize("base_name, old, new", HOOKS)
    def test_a_subclass_that_overrides_neither_name_draws_no_warning(self, base_name, old, new):
        import cascadeui

        base = getattr(cascadeui, base_name)
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            type("_Plain", (base,), {})

    def test_importing_the_library_draws_none_of_its_own_deprecations(self):
        """The pattern classes hold each old name as an alias, which the
        library defining them is not overriding."""
        code = "\n".join(
            [
                "import warnings",
                "with warnings.catch_warnings(record=True) as caught:",
                "    warnings.simplefilter('always')",
                "    import cascadeui",
                "ours = [str(w.message) for w in caught if 'deprecated since' in str(w.message)]",
                "print(ours)",
                "raise SystemExit(1 if ours else 0)",
            ]
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=120,
            stdin=subprocess.DEVNULL,
            cwd=Path(__file__).resolve().parents[1],
        )
        assert result.returncode == 0, result.stdout + result.stderr

    def test_a_view_without_the_hook_keeps_its_own_method_of_that_name(self):
        """A pattern's old hook name on a view of no such pattern is the view's
        own method: it is neither mapped nor warned about."""
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)

            class _Own(StatefulLayoutView):
                def _build_extra_items(self):
                    return "mine"

        assert "build_extra_items" not in _Own.__dict__

    @pytest.mark.parametrize("base_name", ["WizardView", "FormView", "FormLayoutView"])
    def test_a_pattern_that_never_had_the_old_name_keeps_the_subclass_method(self, base_name):
        """These patterns took build_extra_items() without ever having the
        private name, so a subclass method of that name is its own: mapping it
        ran an unrelated helper at construction under a false deprecation."""
        import cascadeui

        base = getattr(cascadeui, base_name)
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            cls = type("_Own", (base,), {"_build_extra_items": lambda self: "mine"})

        assert "build_extra_items" not in cls.__dict__

    def test_calling_an_old_name_warns_and_runs_the_library_hook(self):
        view = StatefulLayoutView(interaction=_make_interaction())
        view.add_item(ActionRow(StatefulButton(label="Go", callback=_noop)))

        with pytest.warns(
            DeprecationWarning, match=r"call freeze_components\(\) instead"
        ) as caught:
            assert view._freeze_components() == 1

        assert caught[0].filename == __file__
        assert view.freeze_components() == 0

    def test_super_under_the_old_name_reaches_the_library_default(self):
        async def builder():
            return [Container(TextDisplay("A"))]

        with pytest.warns(DeprecationWarning, match="rename it build_tab_rows"):

            class _Rows(TabLayoutView):
                def _build_tab_rows(self, buttons):
                    return super()._build_tab_rows(buttons)

        view = _Rows(interaction=_make_interaction(), tabs={"A": builder})
        buttons = [StatefulButton(label=str(i), callback=_noop) for i in range(3)]

        with pytest.warns(DeprecationWarning, match="call build_tab_rows"):
            rows = view.build_tab_rows(buttons)

        assert [len(row) for row in rows] == [3]


class TestABuildThatRaisesKeepsTheTree:
    """A build clears the tree and adds to it, so one that raised part way
    (a style or key refused while building, a formatter raising) left the
    items added so far: a valid tree, and the next freeze or bare render
    shipped the cut-short panel."""

    async def test_a_build_ui_that_raises_leaves_the_panel_whole_for_the_close(self):
        import discord

        class _Panel(StatefulLayoutView):
            web = False

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.build_ui()

            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("## Header"))
                style = discord.ButtonStyle.link if self.web else discord.ButtonStyle.success
                self.add_item(ActionRow(StatefulButton(label="Act", style=style)))
                self.add_item(TextDisplay("footer"))

        view = _Panel(interaction=_make_interaction())
        view._message = MagicMock(id=6060, edit=AsyncMock())
        whole = list(view.children)
        view.web = True

        with pytest.raises(ValueError, match="ButtonStyle.link"):
            view.build_ui()
        assert view.children == whole

        await view.exit()

        shipped = view._message.edit.await_args.kwargs["view"]
        assert len(shipped.children) == 3

    @pytest.mark.parametrize("path", ["reload", "send_again"])
    async def test_an_on_load_that_raises_leaves_the_panel_whole(self, path):
        """A fetch that failed part way through on_load() left the header it
        had added, and the close then froze that header alone."""

        class _Panel(StatefulLayoutView):
            fail = False

            async def on_load(self):
                self.clear_items()
                self.add_item(TextDisplay("## Header"))
                if self.fail:
                    raise RuntimeError("the fetch failed")
                self.add_item(ActionRow(StatefulButton(label="Act")))
                self.add_item(TextDisplay("footer"))

        view = _Panel(interaction=_make_interaction())
        await view.send()
        whole = list(view.children)
        view.fail = True

        with pytest.raises(RuntimeError, match="the fetch failed"):
            if path == "reload":
                await view.reload()
            else:
                view.interaction = _make_interaction()
                await view.send()
        assert view.children == whole

        await view.exit()

        shipped = view._message.edit.await_args.kwargs["view"]
        assert len(shipped.children) == 3

    @pytest.mark.parametrize("raises", ["before building", "part way through"])
    @pytest.mark.parametrize("render", ["landed", "in flight", "sent again"])
    async def test_a_tree_sent_while_the_build_waited_is_the_one_kept(self, render, raises):
        """The guard put back the tree the build began on, so a build that
        waited (a fetch), saw another task's render or send go out, and then
        raised left the older tree, which the next bare render shipped over
        the newer one."""
        import asyncio

        from helpers import until

        from cascadeui import RenderOutcome

        fetched = asyncio.Event()

        class _Dash(StatefulLayoutView):
            mode = "A"
            failing = False

            async def build_ui(self):
                if self.failing:
                    self.failing = False
                    await fetched.wait()
                    if raises == "part way through":
                        self.clear_items()
                        self.add_item(TextDisplay("part"))
                    raise RuntimeError("the fetch failed")
                self.clear_items()
                self.add_item(TextDisplay(f"mode {self.mode}"))

        view = _Dash(interaction=_make_interaction())
        await view.build_ui()
        await view.send()
        view.failing = True
        failed = asyncio.create_task(view.build_ui())
        await until(lambda: not view.failing)

        view.mode = "B"
        await view.build_ui()
        landed = asyncio.Event()
        landed.set()
        if render == "sent again":
            view.interaction = _make_interaction()
            await view.send()
        else:
            if render == "in flight":
                landed.clear()

                async def held(**kwargs):
                    await landed.wait()

                view._message.edit = AsyncMock(side_effect=held)
            view._message.edit.reset_mock()
            rendering = asyncio.create_task(view.refresh())
            await until(lambda: view._message.edit.await_count == 1)
        fetched.set()

        with pytest.raises(RuntimeError, match="the fetch failed"):
            await failed

        assert [item.content for item in view.children] == ["mode B"]
        landed.set()
        if render != "sent again":
            await rendering
        assert await view.refresh() == RenderOutcome.SKIPPED

    async def test_a_destroyed_build_puts_nothing_back(self):
        """A build closed with GeneratorExit (its task dropped unfinished as
        the loop closed) put the tree back from inside the destroyed
        coroutine, and at interpreter shutdown the import in clear_items()
        raised a traceback through library internals."""
        import asyncio

        never = asyncio.Event()

        class _Panel(StatefulLayoutView):
            async def on_load(self):
                self.clear_items()
                self.add_item(TextDisplay("part"))
                await never.wait()

        view = _Panel(interaction=_make_interaction())
        view.add_item(TextDisplay("whole"))
        load = view.on_load()
        load.send(None)

        load.close()

        assert [item.content for item in view.children] == ["part"]

    async def test_a_build_that_changed_nothing_keeps_a_build_finished_meanwhile(self):
        """A background build that raised before changing the tree put back
        the tree it began on, so a click's finished rebuild was thrown away
        and the click's own refresh then skipped the tree as unchanged."""
        import asyncio

        from helpers import until

        from cascadeui import RenderOutcome

        fetched = asyncio.Event()

        class _Dash(StatefulLayoutView):
            mode = "A"
            failing = False

            async def build_ui(self):
                if self.failing:
                    self.failing = False
                    await fetched.wait()
                    raise RuntimeError("the fetch failed")
                self.clear_items()
                self.add_item(TextDisplay(f"mode {self.mode}"))

        view = _Dash(interaction=_make_interaction())
        await view.build_ui()
        await view.send()
        view.failing = True
        failed = asyncio.create_task(view.build_ui())
        await until(lambda: not view.failing)

        view.mode = "B"
        await view.build_ui()
        fetched.set()
        with pytest.raises(RuntimeError, match="the fetch failed"):
            await failed

        assert [item.content for item in view.children] == ["mode B"]
        assert await view.refresh() == RenderOutcome.RENDERED

    async def test_a_build_that_changed_nothing_leaves_a_reload_in_progress_alone(self):
        """A click's build that raised put the tree it began on back under a
        reload() half way through its on_load(), which then added to it and
        shipped a mix of both trees."""
        import asyncio

        from helpers import until

        stats = asyncio.Event()
        fetched = asyncio.Event()

        class _Profile(StatefulLayoutView):
            loads = 0

            async def on_load(self):
                self.loads += 1
                self.clear_items()
                self.add_item(TextDisplay(f"card v{self.loads}"))
                if self.loads == 2:
                    await stats.wait()
                self.add_item(TextDisplay(f"stats v{self.loads}"))

            async def build_ui(self):
                # The click's build fails; the reload's own draw keeps what its load built.
                if not fetched.is_set():
                    await fetched.wait()
                    raise RuntimeError("the fetch failed")

        view = _Profile(interaction=_make_interaction())
        await view.send()
        building = asyncio.create_task(view.build_ui())
        await asyncio.sleep(0)
        reloading = asyncio.create_task(view.reload())
        await until(lambda: [item.content for item in view.children] == ["card v2"])
        fetched.set()
        with pytest.raises(RuntimeError, match="the fetch failed"):
            await building
        stats.set()
        await reloading

        shipped = view._message.edit.await_args.kwargs["view"]
        assert [item.content for item in shipped.children] == ["card v2", "stats v2"]

    async def test_a_build_that_raised_keeps_the_screen_a_push_sent(self):
        """A destination's own background rebuild that raised put back the
        tree from before the push's rebuild hook, and the next bare refresh
        shipped it over the screen the push had sent."""
        import asyncio

        from helpers import RenderableLayoutView

        from cascadeui import RenderOutcome

        fetched = asyncio.Event()

        class _Dest(StatefulLayoutView):
            auto_back_button = False

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.add_item(TextDisplay("dest initial"))
                self.calls = 0
                self.background = None

            async def build_ui(self):
                self.calls += 1
                if self.calls == 1:
                    await fetched.wait()
                    raise RuntimeError("the fetch failed")
                self.clear_items()
                self.add_item(TextDisplay("dest full"))

            async def on_load(self):
                self.background = asyncio.create_task(self.build_ui())
                await asyncio.sleep(0)

        source = RenderableLayoutView(interaction=_make_interaction())
        await source.send()
        click = _make_interaction(message=source._message)
        dest = await source.push(_Dest, click, rebuild=lambda v: v.build_ui())
        fetched.set()
        with pytest.raises(RuntimeError, match="the fetch failed"):
            await dest.background

        assert [item.content for item in dest.children] == ["dest full"]
        assert await dest.refresh() == RenderOutcome.SKIPPED

    async def test_a_build_that_raised_after_a_close_keeps_the_frozen_screen(self):
        """A ticker's rebuild that raised after a click had moved the panel on
        and closed it put back the tree it began on, and the ticker's refresh
        shipped the screen the user had left onto the closed panel."""
        import asyncio

        fetched = asyncio.Event()

        class _Dash(StatefulLayoutView):
            mode = "A"
            fetches = 0

            async def build_ui(self):
                self.fetches += 1
                if self.fetches == 2:
                    await fetched.wait()
                    raise RuntimeError("the fetch failed")
                mode = self.mode
                self.clear_items()
                self.add_item(TextDisplay(f"mode {mode}"))
                self.add_item(ActionRow(StatefulButton(label="Go")))

            async def on_load(self):
                await self.build_ui()

        async def ticker(view):
            try:
                await view.build_ui()
            except RuntimeError:
                pass
            return await view.refresh()

        view = _Dash(interaction=_make_interaction())
        await view.send()
        ticking = asyncio.create_task(ticker(view))
        await asyncio.sleep(0)
        view.mode = "B"
        await view.build_ui()
        await view.exit(delete_message=False)
        edit = view._message.edit
        edit.reset_mock()
        fetched.set()
        await ticking

        def texts(tree):
            return [c.content for c in tree.walk_children() if isinstance(c, TextDisplay)]

        assert texts(view) == ["mode B"]
        assert all(texts(call.kwargs["view"]) == ["mode B"] for call in edit.await_args_list)

    async def test_a_build_undoes_its_own_changes_after_another_task_sent_them(self):
        """A build that cleared the tree and added a header before its fetch
        failed kept that header once another task's refresh had shipped it,
        and the close froze the header alone."""
        import asyncio

        fetched = asyncio.Event()

        class _Dash(StatefulLayoutView):
            fetches = 0

            async def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("## Dashboard"))
                self.fetches += 1
                if self.fetches == 2:
                    await fetched.wait()
                    raise RuntimeError("the fetch failed")
                self.add_item(TextDisplay("rows 1-5"))
                self.add_item(ActionRow(StatefulButton(label="Go")))

            async def on_load(self):
                await self.build_ui()

        view = _Dash(interaction=_make_interaction())
        await view.send()
        building = asyncio.create_task(view.build_ui())
        await asyncio.sleep(0)
        await view.refresh()
        fetched.set()
        with pytest.raises(RuntimeError, match="the fetch failed"):
            await building

        assert [c.content for c in view.walk_children() if isinstance(c, TextDisplay)] == [
            "## Dashboard",
            "rows 1-5",
        ]

    async def test_a_build_leaves_a_tree_another_task_changed_after_it(self):
        """Two builds that both clear the tree first: the one that raised put
        back the tree from before its own first change over the other's
        finished rebuild."""
        import asyncio

        from helpers import until

        fetched = asyncio.Event()

        class _Dash(StatefulLayoutView):
            mode = "A"
            failing = False

            async def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("loading"))
                if self.failing:
                    self.failing = False
                    await fetched.wait()
                    raise RuntimeError("the fetch failed")
                self.clear_items()
                self.add_item(TextDisplay(f"mode {self.mode}"))

        view = _Dash(interaction=_make_interaction())
        await view.build_ui()
        await view.send()
        view.failing = True
        failed = asyncio.create_task(view.build_ui())
        await until(lambda: not view.failing)
        view.mode = "B"
        await view.build_ui()
        fetched.set()
        with pytest.raises(RuntimeError, match="the fetch failed"):
            await failed

        assert [item.content for item in view.children] == ["mode B"]

    @pytest.mark.parametrize("kind", ["V1", "V2", "V2 async", "V2 returns a coroutine"])
    async def test_build_ui_that_raises_puts_the_tree_back(self, kind):
        base = StatefulView if kind == "V1" else StatefulLayoutView
        item = StatefulButton(label="kept") if kind == "V1" else TextDisplay("kept")

        def build(self):
            self.clear_items()
            self.add_item(item)
            if self.fail:
                self.add_item(item.__class__(label="part") if kind == "V1" else TextDisplay("x"))
                raise RuntimeError("refused while building")

        if kind == "V2 async":

            async def build_ui(self):
                build(self)

        elif kind == "V2 returns a coroutine":

            def build_ui(self):
                async def body():
                    build(self)

                return body()

        else:

            def build_ui(self):
                build(self)

        view = type("_Built", (base,), {"build_ui": build_ui, "fail": False})(
            interaction=_make_interaction()
        )
        awaited = kind.startswith("V2 a") or kind.endswith("coroutine")
        await view.build_ui() if awaited else view.build_ui()
        before = list(view.children)
        view.fail = True

        with pytest.raises(RuntimeError, match="refused while building"):
            await view.build_ui() if awaited else view.build_ui()

        assert view.children == before

    async def test_a_page_recompose_that_raises_puts_the_tree_back(self):
        from cascadeui.views.patterns import PaginatedLayoutView

        view = await PaginatedLayoutView.from_data(
            list(range(12)),
            per_page=5,
            formatter=lambda chunk: [TextDisplay(str(chunk))],
            interaction=_make_interaction(),
        )
        before = list(view.children)

        def compose():
            view.add_item(TextDisplay("part"))
            raise RuntimeError("formatter refused")

        view._compose_pagination_tree = compose
        with pytest.raises(RuntimeError, match="formatter refused"):
            view._recompose_page_tree()

        assert view.children == before

    @pytest.mark.parametrize("kind", ["V1", "V2"])
    def test_a_form_rebuild_that_raises_puts_the_tree_back(self, kind):
        from cascadeui.views.patterns import FormLayoutView, FormView

        fields = [{"id": "name", "type": "text", "label": "Name"}]
        view = (FormView if kind == "V1" else FormLayoutView)(
            interaction=_make_interaction(), fields=fields
        )
        before = list(view.children)

        def create(*_args):
            raise ValueError("option values repeat")

        view._create_form_controls = create
        with pytest.raises(ValueError, match="option values repeat"):
            if kind == "V1":
                view._controls_built_for = None
                view._match_controls()
            else:
                view._rebuild_display()

        assert view.children == before

    def test_a_tab_or_step_tree_that_raises_puts_the_tree_back(self):
        async def builder():
            return [Container(TextDisplay("x"))]

        tabs = TabLayoutView(interaction=_make_interaction(), tabs={"A": builder, "B": builder})
        wizard = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[{"name": "One", "builder": builder}, {"name": "Two", "builder": builder}],
        )
        for view, apply in ((tabs, tabs._apply_tab_tree), (wizard, wizard._apply_step_tree)):
            before = list(view.children)

            # The add_item refusal, raised after "part" went in: a TypeError
            # from the call itself would leave the tree untouched anyway.
            with pytest.raises(TypeError, match="expected Item"):
                apply(0, [TextDisplay("part"), object()])

            assert view.children == before


# // ========================================( An on_load override that skips super() )======================================== // #


def _all_text(view):
    return " ".join(item.content for item in view.walk_children() if isinstance(item, TextDisplay))


class TestAnOnLoadOverrideWithoutSuper:
    """A pattern's own ``on_load`` work runs after an override that never calls it.

    The patterns draw their content there, or apply an instance override, so an
    override that skipped ``super().on_load()`` sent a bare nav row, or a
    panel without the change.
    """

    async def test_a_tab_view_draws_its_tab(self):
        class Tabs(TabLayoutView):
            async def on_load(self):
                self.loaded = True

        view = Tabs(interaction=_make_interaction(), tabs={"A": lambda: "tab a"})
        await view.send()

        assert view.loaded is True
        assert "tab a" in _all_text(view)

    async def test_a_wizard_draws_its_step_after_a_plain_def(self):
        class Wizard(WizardLayoutView):
            def on_load(self):
                self.loaded = True

        view = Wizard(
            interaction=_make_interaction(),
            steps=[{"name": "S", "builder": lambda: "step one"}],
        )
        await view.send()

        assert view.loaded is True
        assert "step one" in _all_text(view)

    async def test_a_cursor_paginator_fetches_its_page(self):
        from cascadeui.views.patterns import PaginatedLayoutView

        calls = []

        async def fetch(offset, limit):
            calls.append((offset, limit))
            return [f"item {i}" for i in range(offset, offset + limit)]

        class Pages(PaginatedLayoutView):
            async def on_load(self):
                pass

        view = Pages.from_cursor(
            fetch,
            total=8,
            per_page=4,
            formatter=lambda chunk: TextDisplay(", ".join(chunk)),
            interaction=_make_interaction(),
        )
        await view.send()

        assert calls == [(0, 4)]
        assert "item 0" in _all_text(view)

    async def test_a_leaderboard_fetches_its_entries(self):
        from cascadeui.views.patterns import LeaderboardLayoutView

        class Board(LeaderboardLayoutView):
            def get_entries(self):
                return [(111, {"wins": 3})]

            async def on_load(self):
                pass

        view = Board(interaction=_make_interaction())
        await view.send()

        assert "<@111>" in _all_text(view)

    async def test_a_menu_shows_an_instance_style(self):
        import discord

        class Menu(MenuLayoutView):
            async def on_load(self):
                pass

        view = Menu(
            interaction=_make_interaction(),
            categories=[{"label": "One", "view": StatefulLayoutView}],
        )
        view.set_class_attribute("menu_style", discord.ButtonStyle.success)
        await view.send()

        styles = {
            item.style
            for item in view.walk_children()
            if isinstance(item, discord.ui.Button) and item.custom_id != "menu_exit"
        }
        assert styles == {discord.ButtonStyle.success}

    async def test_a_form_shows_an_instance_label(self):
        import discord

        from cascadeui.views.patterns import FormLayoutView

        class Form(FormLayoutView):
            async def on_load(self):
                pass

        view = Form(
            interaction=_make_interaction(),
            fields=[{"id": "name", "type": "text", "label": "Name"}],
        )
        view.set_class_attribute("text_edit_button_label", "Change")
        await view.send()

        labels = [
            item.label for item in view.walk_children() if isinstance(item, discord.ui.Button)
        ]
        assert "Change" in labels

    async def test_an_override_that_calls_super_first_keeps_what_it_adds(self):
        builds = []

        def tab():
            builds.append(1)
            return "tab a"

        class Tabs(TabLayoutView):
            async def on_load(self):
                await super().on_load()
                self.add_item(TextDisplay("added after"))

        view = Tabs(interaction=_make_interaction(), tabs={"A": tab})
        await view.send()

        assert builds == [1]
        assert "added after" in _all_text(view)

    async def test_a_subclass_whose_parent_skips_super_draws_once(self):
        builds = []

        def tab():
            builds.append(1)
            return "tab a"

        class Parent(TabLayoutView):
            async def on_load(self):
                pass

        class Child(Parent):
            async def on_load(self):
                await super().on_load()

        view = Child(interaction=_make_interaction(), tabs={"A": tab})
        await view.send()

        assert builds == [1]
        assert "tab a" in _all_text(view)

    async def test_a_v1_cursor_paginator_fetches_a_restored_page(self):
        import discord

        from cascadeui.views.patterns import PaginatedView

        calls = []

        async def fetch(offset, limit):
            calls.append((offset, limit))
            return [f"item {i}" for i in range(offset, offset + limit)]

        class Pages(PaginatedView):
            async def on_load(self):
                pass

        view = Pages.from_cursor(
            fetch,
            total=8,
            per_page=4,
            formatter=lambda chunk: discord.Embed(title=", ".join(chunk)),
            interaction=_make_interaction(),
        )
        view.restore_nav_state({"current_page": 1})
        await view.on_load()

        assert calls == [(4, 4)]
        assert view.pages[1].title == "item 4, item 5, item 6, item 7"


def _sync_hook_pairs():
    from cascadeui import (
        FormLayoutView,
        FormView,
        LeaderboardLayoutView,
        PaginatedLayoutView,
        PaginatedView,
        RolesLayoutView,
        TabView,
        WizardView,
    )

    return [
        (StatefulLayoutView, "get_theme"),
        (PaginatedView, "build_extra_items"),
        (PaginatedView, "page_kwargs"),
        (PaginatedLayoutView, "build_extra_items"),
        (LeaderboardLayoutView, "build_extra_items"),
        (TabView, "build_tab_rows"),
        (TabView, "build_extra_items"),
        (TabLayoutView, "build_tab_rows"),
        (TabLayoutView, "build_extra_items"),
        (WizardView, "build_extra_items"),
        (WizardLayoutView, "build_extra_items"),
        (WizardLayoutView, "build_progress_header"),
        (FormView, "build_extra_items"),
        (FormLayoutView, "build_extra_items"),
        (MenuView, "build_embed"),
        (MenuView, "build_category_button"),
        (MenuView, "build_extra_items"),
        (MenuLayoutView, "build_header"),
        (MenuLayoutView, "build_footer"),
        (MenuLayoutView, "build_category_item"),
        (MenuLayoutView, "build_menu_card"),
        (RolesLayoutView, "build_category_card"),
    ]


class TestSyncHooksRefuseAsync:
    """A hook the library calls while it builds or draws is refused as an ``async def``.

    ``build_extra_items()`` items never appeared; the rest failed at the
    first draw, two with an ``AttributeError`` naming neither the hook nor
    the fix.
    """

    @staticmethod
    def _define(base, hook, fn):
        as_declared = classmethod(fn) if hook == "build_category_card" else fn
        return type("Custom", (base,), {hook: as_declared})

    @pytest.mark.parametrize(
        "base, hook", _sync_hook_pairs(), ids=lambda v: getattr(v, "__name__", v)
    )
    def test_an_async_override_is_refused_when_the_class_is_defined(self, base, hook):
        async def hook_fn(self, *args):
            return None

        with pytest.raises(TypeError, match=rf"^Custom\.{hook} must be synchronous"):
            self._define(base, hook, hook_fn)

    @pytest.mark.parametrize(
        "base, hook", _sync_hook_pairs(), ids=lambda v: getattr(v, "__name__", v)
    )
    def test_a_plain_override_is_accepted(self, base, hook):
        def hook_fn(self, *args):
            return None

        assert self._define(base, hook, hook_fn).__dict__[hook] is not None

    def test_a_hook_the_pattern_awaits_stays_open_to_async(self):
        """The leaderboard awaits its ``build_header()``; the menu's is drawn in place."""
        from cascadeui import LeaderboardLayoutView

        async def build_header(self, page):
            return None

        self._define(LeaderboardLayoutView, "build_header", build_header)
        with pytest.raises(TypeError, match="build_header must be synchronous"):
            self._define(MenuLayoutView, "build_header", build_header)


# // ========================================( Extras are told apart by identity )======================================== // #


class _ReadsTheOtherSide(ActionRow):
    def __init__(self):
        super().__init__(StatefulButton(label="Help", custom_id="help_x", callback=AsyncMock()))
        self.key = "x"

    def __eq__(self, other):
        return self.key == other.key

    __hash__ = object.__hash__


class _AnswersTrue(ActionRow):
    def __init__(self):
        super().__init__(StatefulButton(label="Help", custom_id="help_x", callback=AsyncMock()))

    def __eq__(self, other):
        return True

    __hash__ = object.__hash__


class TestExtrasAreToldApartByIdentity:
    """``build_extra_items()`` items were told from the pattern's own with
    ``in``, which calls the item's ``__eq__``: one reading the other side's
    attribute raised from the library, and one answering ``True`` was taken
    for a pattern item and gone at the first re-render."""

    @staticmethod
    def _pattern(name):
        from cascadeui.views.patterns import FormLayoutView, PaginatedLayoutView

        async def text():
            return "a"

        return {
            "tabs": (TabLayoutView, {"tabs": {"A": text, "B": text}}, lambda v: v.show_tab("B")),
            "pages": (PaginatedLayoutView, {"pages": ["one", "two"]}, lambda v: v.show_page(1)),
            "wizard": (WizardLayoutView, {"steps": [{"name": "A"}]}, lambda v: v.on_load()),
            "form": (
                FormLayoutView,
                {"fields": [{"id": "ok", "type": "boolean", "label": "Ready"}]},
                lambda v: v._update_form_display(),
            ),
        }[name]

    @pytest.mark.parametrize("extra", [_ReadsTheOtherSide, _AnswersTrue], ids=["reads", "true"])
    @pytest.mark.parametrize("name", ["tabs", "pages", "wizard", "form"])
    async def test_an_extra_stays_through_a_render(self, name, extra):
        base, kwargs, render = self._pattern(name)

        class _WithExtra(base):
            def build_extra_items(self):
                self.add_item(extra())

        view = _WithExtra(interaction=_make_interaction(), **kwargs)
        view.refresh = AsyncMock()
        await render(view)

        ids = [getattr(item, "custom_id", None) for item in view.walk_children()]
        assert ids.count("help_x") == 1


def _fourteen_rows(view):
    """42 components, past the room any V2 message has."""
    from discord.ui import Button

    for n in range(14):
        view.add_item(
            ActionRow(Button(label="a", custom_id=f"x{n}a"), Button(label="b", custom_id=f"x{n}b"))
        )


def _twenty_six_buttons(view):
    """One past the 25 slots of a V1 message."""
    from discord.ui import Button

    for n in range(26):
        view.add_item(Button(label=f"v{n}", custom_id=f"v{n}"))


def _five_rows(view):
    """20 components: room beside a short page, none beside a 25-component one."""
    from discord.ui import Button

    for n in range(5):
        view.add_item(
            ActionRow(*[Button(label=f"{n}{k}", custom_id=f"r{n}_{k}") for k in range(3)])
        )


class TestExtrasWithNoRoomNameTheHook:
    """``build_extra_items()`` items past the message's room were refused with
    the layout error alone, which names components and trims but not the hook
    that added them; and an eager page the items did not fit beside was refused
    only when someone turned to it."""

    @staticmethod
    def _first_run(name):
        from cascadeui.views.patterns import (
            FormLayoutView,
            FormView,
            PaginatedLayoutView,
            PaginatedView,
            TabView,
            WizardView,
        )

        async def text():
            return "a"

        class _Sub(MenuView):
            pass

        boolean = {"fields": [{"id": "ok", "type": "boolean", "label": "Ready"}]}
        return {
            "pages": (PaginatedLayoutView, {"pages": ["one", "two"]}, "page 1 and its buttons"),
            "tabs": (TabLayoutView, {"tabs": {"A": text, "B": text}}, "the tab buttons"),
            "wizard": (WizardLayoutView, {"steps": [{"name": "A"}]}, "the step buttons"),
            "form": (FormLayoutView, boolean, "the form's own controls"),
            "v1_pages": (PaginatedView, {"pages": ["one", "two"]}, "the page buttons"),
            "v1_tabs": (TabView, {"tabs": {"A": text, "B": text}}, "the tab buttons"),
            "v1_wizard": (WizardView, {"steps": [{"name": "A"}]}, "the step buttons"),
            "v1_form": (FormView, boolean, "the form's own controls"),
            "v1_menu": (
                MenuView,
                {"categories": [{"label": "A", "view": _Sub}]},
                "the category buttons",
            ),
        }[name]

    @pytest.mark.parametrize(
        "name",
        [
            "pages",
            "tabs",
            "wizard",
            "form",
            "v1_pages",
            "v1_tabs",
            "v1_wizard",
            "v1_form",
            "v1_menu",
        ],
    )
    def test_the_hooks_own_run_names_it(self, name):
        base, kwargs, beside = self._first_run(name)
        extras = _twenty_six_buttons if name.startswith("v1") else _fourteen_rows
        klass = type("_Crowded", (base,), {"build_extra_items": extras})

        with pytest.raises(ValueError) as caught:
            klass(interaction=_make_interaction(), **kwargs)

        message = str(caught.value)
        assert type(caught.value) is ValueError
        assert f"_Crowded has no room beside {beside}" in message
        assert "for the items from build_extra_items()" in message
        assert "Fix: move items out of build_extra_items()" in message

    def test_an_unrelated_value_error_from_the_hook_passes_through(self):
        from cascadeui.views.patterns import PaginatedLayoutView

        class _Raises(PaginatedLayoutView):
            def build_extra_items(self):
                raise ValueError("the hook's own")

        with pytest.raises(ValueError) as caught:
            _Raises(interaction=_make_interaction(), pages=["one", "two"])

        assert str(caught.value) == "the hook's own"

    async def test_a_page_drawn_later_names_the_page_and_its_count(self):
        from cascadeui.views.patterns import PaginatedLayoutView

        class _Extra(PaginatedLayoutView):
            build_extra_items = _five_rows

        big = [Container(*[TextDisplay(f"line {n}") for n in range(20)])]
        view = _Extra(interaction=_make_interaction(), pages=["one", lambda: big])
        await view.send()

        with pytest.raises(ValueError) as caught:
            await view.show_page(1)

        message = str(caught.value)
        assert (
            "has no room beside page 2 and its buttons (25 of Discord's 40 components)" in message
        )
        assert "for the items from build_extra_items(), which need 20 more" in message
        assert "Fix: move items out of build_extra_items(), or put less on each page." in message

    async def test_a_page_drawn_later_names_the_exit_it_puts_back(self):
        from cascadeui.views.patterns import PaginatedLayoutView

        class _Extra(PaginatedLayoutView):
            auto_exit_button = True
            build_extra_items = _five_rows

        big = [Container(*[TextDisplay(f"line {n}") for n in range(20)])]
        view = _Extra(interaction=_make_interaction(), pages=["one", lambda: big])
        await view.send()

        with pytest.raises(ValueError, match=r"build_extra_items\(\) and auto_exit_button, which"):
            await view.show_page(1)

    async def test_a_tab_drawn_later_names_the_tab(self):
        class _Extra(TabLayoutView):
            build_extra_items = _five_rows

        async def small():
            return [TextDisplay("one")]

        async def big():
            return [Container(*[TextDisplay(f"line {n}") for n in range(20)])]

        view = _Extra(interaction=_make_interaction(), tabs={"Small": small, "Big": big})
        await view.send()

        with pytest.raises(ValueError) as caught:
            await view.show_tab("Big")

        message = str(caught.value)
        assert "has no room beside tab 'Big' and the tab buttons (24 of" in message
        assert "Fix: move items out of build_extra_items(), or have the tab's builder" in message

    async def test_a_step_drawn_later_names_the_step(self):
        class _Extra(WizardLayoutView):
            build_extra_items = _five_rows

        async def small():
            return [TextDisplay("one")]

        async def big():
            return [Container(*[TextDisplay(f"line {n}") for n in range(20)])]

        view = _Extra(
            interaction=_make_interaction(),
            steps=[{"name": "Small", "builder": small}, {"name": "Big", "builder": big}],
        )
        await view.send()

        with pytest.raises(ValueError) as caught:
            await view._go_next(_make_interaction())

        message = str(caught.value)
        assert "has no room beside step 'Big' and its buttons" in message
        assert "Fix: move items out of build_extra_items(), or have the step's builder" in message


class TestPagesAreSizedWhenGiven:
    """An eager V2 page with no room beside its buttons and the
    ``build_extra_items()`` items was refused only by the click that turned to
    it, with the layout error's advice to split the content across messages."""

    @staticmethod
    def _extra():
        from cascadeui.views.patterns import PaginatedLayoutView

        class _Extra(PaginatedLayoutView):
            build_extra_items = _five_rows

        return _Extra

    def test_a_page_with_no_room_beside_the_extras_is_refused_at_construction(self):
        big = [Container(*[TextDisplay(f"line {n}") for n in range(20)])]

        with pytest.raises(ValueError) as caught:
            self._extra()(interaction=_make_interaction(), pages=["one", big])

        assert str(caught.value) == (
            "_Extra cannot draw page 2 beside the items from build_extra_items(): the page and "
            "its buttons take 25 of Discord's 40 components, and those items take 20 more.\n"
            "  Fix: move items out of build_extra_items(), or put less on each page."
        )

    def test_the_first_page_too_big_for_its_buttons_is_named(self):
        from cascadeui.views.patterns import PaginatedLayoutView

        huge = Container(*[TextDisplay(f"line {n}") for n in range(39)])

        with pytest.raises(
            ValueError, match="cannot draw page 1: the page and its buttons take 44"
        ):
            PaginatedLayoutView(interaction=_make_interaction(), pages=[huge, "two"])

        # Alone it has no buttons beside it, and 40 components fit.
        PaginatedLayoutView(interaction=_make_interaction(), pages=[huge])

    def test_a_page_callable_is_left_to_its_render(self):
        big = [Container(*[TextDisplay(f"line {n}") for n in range(20)])]

        view = self._extra()(interaction=_make_interaction(), pages=["one", lambda: big])

        assert len(view.pages) == 2

    async def test_refresh_data_refuses_a_page_and_keeps_the_pages(self):
        def formatter(chunk):
            return [Container(*[TextDisplay(str(item)) for item in chunk])]

        view = await self._extra().from_data(
            list(range(5)), per_page=20, formatter=formatter, interaction=_make_interaction()
        )
        before = list(view.pages)

        with pytest.raises(ValueError, match="cannot draw page 1 beside the items"):
            await view.refresh_data(list(range(40)))

        assert view.pages == before

    async def test_a_page_drawn_later_without_extras_is_told_to_hold_less(self):
        from cascadeui.views.patterns import PaginatedLayoutView

        huge = [Container(*[TextDisplay(f"line {n}") for n in range(39)])]
        view = PaginatedLayoutView(interaction=_make_interaction(), pages=["one", lambda: huge])
        await view.send()

        with pytest.raises(ValueError, match="put less on each page"):
            await view.show_page(1)

    @pytest.mark.parametrize(
        "total, threshold", [(2, 5), (4, 5), (5, 5), (9, 5), (9, None)], ids=str
    )
    def test_the_buttons_counted_are_the_buttons_drawn(self, total, threshold):
        from cascadeui.views.layout import count_components
        from cascadeui.views.patterns import PaginatedLayoutView

        klass = type("_Jump", (PaginatedLayoutView,), {"jump_threshold": threshold})
        view = klass(interaction=_make_interaction(), pages=[f"p{n}" for n in range(total)])

        assert view._nav_size(total) == count_components(view._nav_row)


class TestMovingAndDrawingReportsTheDraw:
    """A method that moves a view and draws it hands back how the draw went, as
    redraw(), refresh() and reload() do, so a caller can tell a page that
    reached the message from one a throttle or a closed view held back."""

    @staticmethod
    def _sent(view):
        view._message = MagicMock(id=1)
        view._message.edit = AsyncMock()
        return view

    async def test_a_paginators_show_page(self):
        from cascadeui import RenderOutcome
        from cascadeui.views.patterns import PaginatedLayoutView

        view = self._sent(
            PaginatedLayoutView(interaction=_make_interaction(), pages=["one", "two"])
        )

        assert await view.show_page(1) is RenderOutcome.RENDERED

    async def test_refresh_data(self):
        from cascadeui import RenderOutcome
        from cascadeui.views.patterns import PaginatedLayoutView

        view = await PaginatedLayoutView.from_data(
            ["a", "b"],
            per_page=1,
            formatter=lambda chunk: chunk[0],
            interaction=_make_interaction(),
        )
        self._sent(view)

        assert await view.refresh_data(["c", "d"]) is RenderOutcome.RENDERED

    async def test_refresh_pages(self):
        from cascadeui import RenderOutcome
        from cascadeui.views.patterns import PaginatedLayoutView

        async def fetch(offset, limit):
            return ["row"]

        view = PaginatedLayoutView.from_cursor(
            fetch,
            total=2,
            per_page=1,
            formatter=lambda chunk: chunk[0],
            interaction=_make_interaction(),
        )
        await view.on_load()
        self._sent(view)

        assert await view.refresh_pages(new_total=3) is RenderOutcome.RENDERED

    async def test_show_tab(self):
        from cascadeui import RenderOutcome

        view = self._sent(
            TabLayoutView(
                interaction=_make_interaction(),
                tabs={
                    "A": lambda: [Container(TextDisplay("a"))],
                    "B": lambda: [Container(TextDisplay("b"))],
                },
            )
        )
        await view.on_load()

        assert await view.show_tab("B") is RenderOutcome.RENDERED

    async def test_show_page(self):
        from cascadeui import RenderOutcome
        from cascadeui.components.patterns import PaginatedRegion

        class Host(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(Container(*[TextDisplay(str(n)) for n in self.region.page_items]))
                for row in self.region.controls(self):
                    self.add_item(row)

        host = Host(interaction=_make_interaction())
        host.region = PaginatedRegion(items=list(range(10)), per_page=2)
        host.build_ui()
        self._sent(host)

        assert await host.region.show_page(2) is RenderOutcome.RENDERED

        # A host that closed reports it as the view's own methods do, not as None.
        host.stop()
        host.state_store._unsubscribe(host.id)
        assert await host.region.show_page(3) is RenderOutcome.CLOSED

    async def test_set_form_error_and_set_field_error(self):
        from cascadeui import RenderOutcome
        from cascadeui.views.patterns import FormLayoutView

        view = self._sent(
            FormLayoutView(
                interaction=_make_interaction(),
                fields=[{"id": "n", "type": "text", "label": "Name"}],
            )
        )

        assert await view.set_form_error("dates overlap") is RenderOutcome.RENDERED
        assert await view.set_field_error("n", "too short") is RenderOutcome.RENDERED


class TestAClosedPatternMovesNothing:
    """A pattern closed by ``exit()`` draws nothing, as its own ``redraw()`` already
    did: the move-and-draw methods moved the cursor and ran the hook first, and
    the form's error setters edited the closed message."""

    @staticmethod
    def _command():
        import discord

        from cascadeui.testing import stub_interaction

        return stub_interaction(type=discord.InteractionType.application_command)

    async def test_a_paginators_show_page_keeps_the_page_and_runs_no_hook(self):
        from cascadeui import RenderOutcome
        from cascadeui.views.patterns import PaginatedLayoutView

        turned = []

        class Pages(PaginatedLayoutView):
            async def on_page_changed(self, page):
                turned.append(page)

        view = Pages(pages=["one", "two", "three"], interaction=self._command())
        await view.send()
        await view.exit()
        edits = len(view.message.edits)

        assert await view.show_page(2) is RenderOutcome.CLOSED
        assert (view.current_page, turned, len(view.message.edits)) == (0, [], edits)

    async def test_an_empty_closed_paginator_says_closed(self):
        from cascadeui import RenderOutcome
        from cascadeui.views.patterns import PaginatedLayoutView

        view = PaginatedLayoutView(pages=[], interaction=self._command())
        await view.send()
        await view.exit()

        assert await view.show_page(1) is RenderOutcome.CLOSED

    async def test_show_tab_keeps_the_tab_and_runs_no_hook(self):
        from cascadeui import RenderOutcome, card

        switched = []

        class Tabs(TabLayoutView):
            async def on_tab_switched(self, index):
                switched.append(index)

        view = Tabs(
            tabs={"A": lambda: card("a"), "B": lambda: card("b")}, interaction=self._command()
        )
        await view.send()
        await view.exit()

        assert await view.show_tab("B") is RenderOutcome.CLOSED
        assert (view.active_tab, switched) == ("A", [])

    async def test_show_page_keeps_the_page_and_runs_no_hook(self):
        from cascadeui import RenderOutcome
        from cascadeui.components.patterns import PaginatedRegion

        turned = []

        class Region(PaginatedRegion):
            async def on_page_changed(self, page):
                turned.append(page)

        class Host(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(Container(*[TextDisplay(str(n)) for n in self.region.page_items]))
                for row in self.region.controls(self):
                    self.add_item(row)

        host = Host(interaction=self._command())
        host.region = Region(items=list(range(10)), per_page=2)
        host.build_ui()
        await host.send()
        await host.exit()

        assert await host.region.show_page(3) is RenderOutcome.CLOSED
        assert (host.region.page, turned) == (0, [])

    @pytest.mark.parametrize("layout", [True, False], ids=["v2", "v1"])
    async def test_the_form_error_setters_leave_a_closed_form_alone(self, layout):
        from cascadeui import RenderOutcome
        from cascadeui.views.patterns import FormLayoutView, FormView

        kind = FormLayoutView if layout else FormView
        view = kind(
            fields=[{"id": "n", "type": "text", "label": "Name"}], interaction=self._command()
        )
        await view.send()
        await view.exit()
        edits = len(view.message.edits)

        assert await view.set_form_error("dates overlap") is RenderOutcome.CLOSED
        assert await view.set_field_error("n", "too short") is RenderOutcome.CLOSED
        assert len(view.message.edits) == edits


class TestAFormDrawsAfterAReload:
    """A form change made while ``reload()`` is inside ``on_load()`` waits for it,
    as a tab or page click does: it drew beside the half-loaded form."""

    async def test_a_field_click_waits_for_the_reload(self):
        import asyncio

        import discord

        from cascadeui.testing import click, stub_interaction
        from cascadeui.views.patterns import FormLayoutView

        gate = asyncio.Event()

        class Form(FormLayoutView):
            loading = False

            async def on_load(self):
                if self.loading:
                    await gate.wait()
                await super().on_load()

        view = Form(
            fields=[{"id": "b", "label": "B", "type": "boolean"}],
            interaction=stub_interaction(type=discord.InteractionType.application_command),
        )
        await view.send()
        view.loading = True
        reloading = asyncio.create_task(view.reload())
        await asyncio.sleep(0)
        edits = len(view.message.edits)
        clicking = asyncio.create_task(click(view, "Yes"))
        for _ in range(20):
            await asyncio.sleep(0)

        assert not clicking.done()
        assert len(view.message.edits) == edits

        gate.set()
        await reloading
        await clicking
        assert view.values.get("b") is True


class TestAMenuReloadShowsItsCard:
    """``reload()`` on a V1 menu shipped the buttons alone, so the card it drew
    from ``build_embed()`` never reached the message; every other V1 pattern
    sends its embed."""

    async def test_reload_carries_the_embed(self):
        import discord

        from cascadeui.testing import stub_interaction

        drawn = [0]

        class Destination(StatefulView):
            pass

        class Hub(MenuView):
            def build_embed(self):
                drawn[0] += 1
                return discord.Embed(title=f"Hub {drawn[0]}")

        view = Hub(
            categories=[{"label": "A", "view": Destination}],
            interaction=stub_interaction(type=discord.InteractionType.application_command),
        )
        await view.send()
        shown, edits = drawn[0], len(view.message.edits)

        await view.reload()

        assert len(view.message.edits) == edits + 1
        assert view.message.edits[-1]["embed"].title == f"Hub {drawn[0]}"
        assert drawn[0] > shown


def _pattern_for_state_change(kind):
    """A sent-ready pattern of ``kind`` listening for ``E3_PING``, recording each redraw."""
    from discord.ui import TextDisplay

    from cascadeui.testing import stub_interaction
    from cascadeui.views.patterns.form import FormLayoutView
    from cascadeui.views.patterns.leaderboard import LeaderboardLayoutView
    from cascadeui.views.patterns.paginated import PaginatedLayoutView
    from cascadeui.views.patterns.tabs import TabLayoutView
    from cascadeui.views.patterns.wizard import WizardLayoutView

    base, kwargs = {
        "tabs": (TabLayoutView, {"tabs": {"A": lambda: [TextDisplay("a")]}}),
        "wizard": (
            WizardLayoutView,
            {"steps": [{"name": "A", "builder": lambda: [TextDisplay("a")]}]},
        ),
        "pages": (PaginatedLayoutView, {"pages": ["one", "two"]}),
        "form": (FormLayoutView, {"fields": [{"id": "name", "label": "Name", "type": "text"}]}),
        "board": (LeaderboardLayoutView, {"entries": [(1, {"score": 3})]}),
    }[kind]
    drawn = []

    async def redraw(self):
        drawn.append(kind)
        return await base.redraw(self)

    cls = type(
        f"_Listening{base.__name__}",
        (base,),
        {"subscribed_actions": frozenset({"E3_PING"}), "redraw": redraw},
    )
    return cls(interaction=stub_interaction(), **kwargs), drawn


class TestADispatchRedrawsEveryPattern:
    """A state change a pattern hears runs its ``redraw()``, through the base ``on_state_changed()``."""

    @pytest.mark.parametrize("kind", ["tabs", "wizard", "pages", "form", "board"])
    async def test_a_dispatched_action_runs_the_patterns_redraw(self, kind):
        view, drawn = _pattern_for_state_change(kind)
        await view.send()
        drawn.clear()

        await view.state_store.dispatch("E3_PING", {})
        await view.state_store._flush_notifications()

        assert drawn == [kind]


class TestAMoveUndoneIsAMoveBack:
    """A page, tab, step, or toggle whose edit never lands leaves the data where the screen is.

    The hook loads what the new screen shows. When the edit was dropped the
    cursor went back and the data did not, so a click on the page still
    shown acted on the page nobody saw: a pick was locked at another
    fight's price.
    """

    @staticmethod
    def _offline(monkeypatch, error=None):
        """Every edit fails until the returned call: by a dropped connection, or by ``error``."""
        import aiohttp

        from cascadeui.testing import StubMessage, StubResponse

        real = StubResponse.edit_message, StubMessage.edit

        async def fails(self, *args, **kwargs):
            raise error or aiohttp.ClientConnectionError("gone")

        monkeypatch.setattr(StubResponse, "edit_message", fails)
        monkeypatch.setattr(StubMessage, "edit", fails)

        def online():
            monkeypatch.setattr(StubResponse, "edit_message", real[0])
            monkeypatch.setattr(StubMessage, "edit", real[1])

        return online

    @staticmethod
    def _host(tabbed=False, loads=False):
        """One fight a page: the region's hook loads its price, and Lock records what it reads."""
        from functools import partial

        from cascadeui import PaginatedRegion

        prices = {"fight 1": -400, "fight 2": 300}

        class Fights(PaginatedRegion):
            async def on_page_changed(self, page):
                self.host.heard.append(page)
                await self.host.load_price()

        class Shared:
            def _begin(self):
                self.fights = Fights(items=list(prices), per_page=1)
                self.price, self.heard, self.locked = prices["fight 1"], [], []

            async def load_price(self):
                await asyncio.sleep(0)
                self.price = prices[self.fights.page_items[0]]

            async def lock(self, fight, interaction):
                self.locked.append((fight, self.price))

            def drawn(self):
                fight = self.fights.page_items[0]
                button = StatefulButton(label="Lock", callback=partial(self.lock, fight))
                return [
                    TextDisplay(f"{fight} at {self.price}"),
                    ActionRow(button),
                    *self.fights.controls(self),
                ]

        if tabbed:

            class Host(Shared, TabLayoutView):
                def __init__(self, **kwargs):
                    self._begin()
                    super().__init__(tabs={"Fights": self.build_fights}, **kwargs)

                async def build_fights(self):
                    return self.drawn()

        elif loads:

            class Host(Shared, StatefulLayoutView):
                def __init__(self, **kwargs):
                    super().__init__(**kwargs)
                    self._begin()

                async def on_load(self):
                    self.clear_items()
                    for item in self.drawn():
                        self.add_item(item)

        else:

            class Host(Shared, StatefulLayoutView):
                def __init__(self, **kwargs):
                    super().__init__(**kwargs)
                    self._begin()

                def build_ui(self):
                    self.clear_items()
                    for item in self.drawn():
                        self.add_item(item)

        return Host

    @staticmethod
    async def _sent(cls, **kwargs):
        from cascadeui.testing import stub_interaction

        view = cls(interaction=stub_interaction(), **kwargs)
        await view.send()
        return view

    @staticmethod
    def _texts(view):
        return [c.content for c in view.walk_children() if isinstance(c, TextDisplay)]

    @staticmethod
    async def _press(view, name):
        from cascadeui.testing import click

        await click(view, f"region_page_{name}")

    @pytest.mark.parametrize("host", ["plain", "tabbed", "loads"])
    async def test_a_click_on_the_page_still_shown_uses_that_pages_data(self, host, monkeypatch):
        from cascadeui.testing import click

        view = await self._sent(self._host(tabbed=host == "tabbed", loads=host == "loads"))
        lock = next(c for c in view.walk_children() if getattr(c, "label", None) == "Lock")
        shown = lock.custom_id
        online = self._offline(monkeypatch)

        await self._press(view, "next")
        online()

        assert (view.fights.page, view.price, view.heard) == (0, -400, [1, 0])
        assert "fight 1 at -400" in self._texts(view)
        await click(view, shown)
        await self._press(view, "prev")
        await click(view, "Lock")
        assert view.locked == [("fight 1", -400)] * 2

        await self._press(view, "next")
        await click(view, "Lock")
        assert view.locked[-1] == ("fight 2", 300)

    async def test_an_edit_discord_refuses_is_undone_and_raises_its_own_error(self, monkeypatch):
        refused = discord.HTTPException(MagicMock(status=400, reason="Bad Request"), "no")
        refused.code = 50035
        view = await self._sent(self._host())
        online = self._offline(monkeypatch, refused)

        with pytest.raises(discord.HTTPException) as raised:
            await view.fights.show_page(1)
        online()

        assert raised.value is refused
        assert (view.fights.page, view.price) == (0, -400)
        assert "fight 1 at -400" in self._texts(view)

    async def test_nothing_is_sent_for_the_page_still_shown(self, monkeypatch):
        view = await self._sent(self._host())
        edits = []
        online = self._offline(monkeypatch)
        from cascadeui.testing import StubMessage

        real = StubMessage.edit

        async def counted(self, *args, **kwargs):
            edits.append(kwargs)
            return await real(self, *args, **kwargs)

        monkeypatch.setattr(StubMessage, "edit", counted)
        outcome = await view.fights.show_page(1)
        assert (outcome, len(edits), view.refresh_degraded) == ("dropped", 1, True)

        online()
        await view.redraw()
        assert _shown_text(view) == ["fight 1 at -400"]

    async def test_a_page_another_render_showed_meanwhile_is_corrected(self, monkeypatch):
        """While the price loads again, a redraw of another task's pairs it with the wrong page."""
        view = await self._sent(self._host())
        online = self._offline(monkeypatch)
        load, turns = view.load_price, []

        async def load_price():
            turns.append(view.fights.page)
            if len(turns) == 2:
                online()
                await asyncio.create_task(view.redraw())
                assert _shown_text(view) == ["fight 1 at 300"]
            await load()

        view.load_price = load_price
        await view.fights.show_page(1)

        assert turns == [1, 0]
        assert _shown_text(view) == ["fight 1 at -400"]

    async def test_a_move_made_without_the_hook_is_undone_without_it(self, monkeypatch):
        view = await self._sent(self._host())
        self._offline(monkeypatch)

        await view.fights.show_page(1, notify=False)

        assert (view.fights.page, view.heard) == (0, [])
        assert "fight 1 at -400" in self._texts(view)

    async def test_a_collapsible_hears_that_it_is_closed_again(self, monkeypatch):
        from cascadeui import Collapsible
        from cascadeui.testing import click

        class Details(Collapsible):
            async def on_toggle(self, expanded):
                self.host.detail = "loaded" if expanded else None

        class Host(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.detail = None
                self.more = Details(label="More", reveal=lambda: TextDisplay("more"), key="more")

            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay(f"detail: {self.detail}"))
                for item in self.more.render(self):
                    self.add_item(item)

        view = await self._sent(Host)
        self._offline(monkeypatch)
        await click(view, "more_trigger")

        assert (view.more.expanded, view.detail) == (False, None)
        assert self._texts(view) == ["detail: None"]

    @pytest.mark.parametrize("version", ["v1", "v2"])
    @pytest.mark.parametrize("kind", ["page", "tab", "step"])
    async def test_every_pattern_loads_for_the_screen_still_shown(self, kind, version, monkeypatch):
        """``shown`` is what the hook loaded last, and the tree is drawn from it."""
        v1 = version == "v1"

        class Loads:
            loaded, heard, left = 0, (), ()

            async def _load(self, index):
                self.heard = (*self.heard, index)
                self.loaded = index

            on_page_changed = on_tab_switched = on_step_entered = _load

            async def on_step_exited(self, index):
                self.left = (*self.left, index)

        def body(view, index):
            text = f"{index} with {view.loaded}"
            return discord.Embed(title=text) if v1 else TextDisplay(text)

        if kind == "page":
            base = PaginatedView if v1 else PaginatedLayoutView

            class View(Loads, base):
                pass

            pages = (
                [discord.Embed(title=str(n)) for n in range(3)]
                if v1
                else [[TextDisplay(str(n))] for n in range(3)]
            )
            view = await self._sent(View, pages=pages)
            move, now = view.show_page, lambda: view.current_page
        elif kind == "tab":
            base = TabView if v1 else TabLayoutView

            class View(Loads, base):
                def __init__(self, **kwargs):
                    tabs = {str(n): (lambda n=n: body(self, n)) for n in range(3)}
                    super().__init__(tabs=tabs, **kwargs)

            view = await self._sent(View)
            move, now = view.show_tab, lambda: view.current_tab
        else:
            base = WizardView if v1 else WizardLayoutView

            class View(Loads, base):
                def __init__(self, **kwargs):
                    steps = [
                        {"name": str(n), "builder": (lambda n=n: body(self, n))} for n in range(3)
                    ]
                    super().__init__(steps=steps, **kwargs)

            view = await self._sent(View)
            move, now = view.show_step, lambda: view.current_step
        online = self._offline(monkeypatch)

        await move(2)
        online()

        assert (now(), view.loaded, view.heard) == (0, 0, (2, 0))
        # The step nobody saw is not left: on_step_exited() commits a step's answers.
        assert view.left == ((0,) if kind == "step" else ())
        if not v1 and kind != "page":
            assert "0 with 0" in self._texts(view)

    async def test_a_hook_may_reload_for_the_screen_still_shown(self, monkeypatch):
        """It runs once the view's reload turn is free, as it does for the move."""

        class Tabs(TabLayoutView):
            data = 0

            def __init__(self, **kwargs):
                tabs = {str(n): self.build for n in range(2)}
                super().__init__(tabs=tabs, **kwargs)

            async def on_load(self):
                self.data = self.current_tab
                await super().on_load()

            async def on_tab_switched(self, index):
                await self.reload()

            def build(self):
                return TextDisplay(f"data {self.data}")

        view = await self._sent(Tabs)
        self._offline(monkeypatch)
        await view.show_tab(1)

        assert (view.current_tab, view.data) == (0, 0)
        assert self._texts(view) == ["data 0"]

    # // ==================( The Hook Fails )================== // #

    @pytest.mark.parametrize("host", ["plain", "tabbed", "loads"])
    async def test_a_page_whose_load_fails_is_not_shown(self, host):
        """It was drawn with the last page's price, and a pick locked at it."""
        from cascadeui.testing import click

        view = await self._sent(self._host(tabbed=host == "tabbed", loads=host == "loads"))
        load = view.load_price

        async def down():
            raise ConnectionError("database down")

        view.load_price = down
        pressed = await click(view, "region_page_next", raise_errors=False)
        view.load_price = load

        assert (view.fights.page, view.price) == (0, -400)
        assert _shown_text(view) == ["fight 1 at -400"]
        assert pressed.response.is_done()
        assert pressed.sends[-1]["embed"].description == view.error_message
        await click(view, "Lock")
        await self._press(view, "next")
        await click(view, "Lock")
        assert view.locked == [("fight 1", -400), ("fight 2", 300)]

    async def test_a_load_that_failed_part_way_is_loaded_again(self):
        view = await self._sent(self._host())
        load = view.load_price

        async def half():
            await load()
            if view.fights.page == 1:
                raise ConnectionError("lost half way")

        view.load_price = half
        with pytest.raises(ConnectionError, match="half way"):
            await view.fights.show_page(1)

        assert (view.fights.page, view.price) == (0, -400)

    async def test_code_that_moves_the_page_gets_the_first_error(self):
        view = await self._sent(self._host())

        async def down():
            raise ConnectionError(f"page {view.fights.page}")

        view.load_price = down
        with pytest.raises(ConnectionError, match="page 1"):
            await view.fights.show_page(1)

    async def test_a_last_page_only_the_render_found_goes_back_when_its_load_fails(self):
        from cascadeui import PaginatedRegion

        class Rows(PaginatedRegion):
            async def on_page_changed(self, page):
                if page == 2:
                    raise ConnectionError("database down")

        class Host(StatefulLayoutView):
            count = 2

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.rows = Rows(per_page=1)

            async def on_load(self):
                self.rows.items = [f"row {n}" for n in range(self.count)]
                self.clear_items()
                self.add_item(TextDisplay(self.rows.page_items[0]))
                for item in self.rows.controls(self):
                    self.add_item(item)

        view = await self._sent(Host)
        await view.rows.show_page(1)
        view.count = 3
        with pytest.raises(ConnectionError):
            await view.rows.show_page(-1)

        assert view.rows.page == 1
        assert _shown_text(view) == ["row 1"]

    async def test_a_region_on_a_plain_discord_view_goes_back_too(self):
        from cascadeui import PaginatedRegion

        class Rows(PaginatedRegion):
            async def on_page_changed(self, page):
                raise ConnectionError("database down")

        view = LayoutView()
        rows = Rows(items=["a", "b"], per_page=1)
        rows.controls(view)
        with pytest.raises(ConnectionError):
            await rows._make_step(1)(None)
        assert rows.page == 0

    async def test_a_section_whose_load_fails_stays_closed(self):
        from cascadeui import Collapsible
        from cascadeui.testing import click

        class Details(Collapsible):
            async def on_toggle(self, expanded):
                raise ConnectionError("database down")

        class Host(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.more = Details(label="More", reveal=lambda: TextDisplay("more"), key="more")

            def build_ui(self):
                self.clear_items()
                for item in self.more.render(self):
                    self.add_item(item)

        view = await self._sent(Host)
        with pytest.raises(ConnectionError):
            await click(view, "more_trigger")
        assert view.more.expanded is False
        assert _shown_text(view) == []

    @pytest.mark.parametrize("version", ["v1", "v2"])
    async def test_a_tab_whose_load_fails_is_not_opened(self, version, monkeypatch):
        """Pressed, since a tab button and show_tab() were two copies of one move."""
        from cascadeui.testing import click

        base = TabView if version == "v1" else TabLayoutView
        body = discord.Embed if version == "v1" else (lambda title: TextDisplay(title))

        class Tabs(base):
            loaded, fails = 0, True

            def __init__(self, **kwargs):
                tabs = {f"T{n}": (lambda: body(title=f"data {self.loaded}")) for n in range(2)}
                super().__init__(tabs=tabs, **kwargs)

            async def on_tab_switched(self, index):
                if self.fails and index == 1:
                    raise ConnectionError("database down")
                self.loaded = index

        view = await self._sent(Tabs)
        with pytest.raises(ConnectionError):
            await click(view, "T1")
        assert (view.current_tab, view.loaded) == (0, 0)

        view.fails = False
        online = self._offline(monkeypatch)
        await click(view, "T1")
        online()
        assert (view.current_tab, view.loaded) == (0, 0), "an edit that never landed is undone too"
        await click(view, "T1")
        assert (view.current_tab, view.loaded) == (1, 1)

    @pytest.mark.parametrize("cls", [WizardView, WizardLayoutView], ids=["v1", "v2"])
    @pytest.mark.parametrize("hook", ["on_step_exited", "on_step_entered", "on_validation_failed"])
    async def test_a_step_whose_hook_fails_is_not_left(self, cls, hook):
        """on_step_exited() saves a step's answers: a failed save was logged and the wizard went on."""
        from cascadeui.testing import click

        class Wizard(cls):
            def __init__(self, **kwargs):
                body = discord.Embed if cls is WizardView else (lambda title: TextDisplay(title))
                steps = [
                    {
                        "name": str(n),
                        "builder": (lambda n=n: body(title=str(n))),
                        "validator": lambda: (hook != "on_validation_failed", "no"),
                    }
                    for n in range(2)
                ]
                super().__init__(steps=steps, **kwargs)

        async def fails(self, *args):
            raise ConnectionError("database down")

        setattr(Wizard, hook, fails)
        view = await self._sent(Wizard)
        pressed = await click(view, "Next", raise_errors=False)

        assert view.current_step == 0
        assert pressed.sends[-1]["embed"].description == view.error_message


class TestMovesThatOverlap:
    """What a move put back may undo, and what the message shows once it is.

    A move was taken for undone by comparing page numbers, so one that failed
    late put a newer page back, and the correction went unsent when anything
    had been drawn while the page loaded.
    """

    @staticmethod
    def _pages(kind="pages", **attrs):
        """Three pages, a tab a page, or a region of them, whose hook loads what ``gate`` lets through."""
        from cascadeui import PaginatedRegion

        names = ["one", "two", "three"]

        class Loads:
            data, heard, fails = 0, (), ()

            async def heard_page(self, page):
                self.heard = (*self.heard, page)
                gate = getattr(self, "gates", {}).pop(page, None)
                if gate is not None:
                    await gate(self)
                if page in self.fails:
                    raise ConnectionError(f"page {page}")
                self.data = page

        if kind == "region":

            class Region(PaginatedRegion):
                async def on_page_changed(self, page):
                    await self.host.heard_page(page)

            class View(Loads, StatefulLayoutView):
                def __init__(self, **kwargs):
                    super().__init__(**kwargs)
                    self.region = Region(items=names, per_page=1)

                def build_ui(self):
                    self.clear_items()
                    self.add_item(TextDisplay(f"{self.region.page_items[0]} with {self.data}"))
                    for item in self.region.controls(self):
                        self.add_item(item)

                async def show_page(self, page, **kwargs):
                    return await self.region.show_page(page, **kwargs)

                @property
                def current_page(self):
                    return self.region.page

        else:

            class View(Loads, TabLayoutView):
                def __init__(self, **kwargs):
                    tabs = {name: self._built(name) for name in names}
                    super().__init__(tabs=tabs, **kwargs)

                def _built(self, name):
                    return lambda: TextDisplay(f"{name} with {self.data}")

                async def on_tab_switched(self, index):
                    await self.heard_page(index)

                async def show_page(self, page, **kwargs):
                    return await self.show_tab(page, **kwargs)

                @property
                def current_page(self):
                    return self.current_tab

        for name, value in attrs.items():
            setattr(View, name, value)
        return View

    _sent = staticmethod(TestAMoveUndoneIsAMoveBack._sent)
    _offline = staticmethod(TestAMoveUndoneIsAMoveBack._offline)

    @staticmethod
    def _agrees(view, name, page):
        """The cursor, the view's data and tree, and the message all name one page."""
        from cascadeui.testing import flush_notifications  # noqa: F401

        text = f"{name} with {page}"
        assert (view.current_page, view.data) == (page, page)
        assert _shown_text(view) == [text]
        assert text in TestAMoveUndoneIsAMoveBack._texts(view)

    @pytest.mark.parametrize("kind", ["tabs", "region"])
    async def test_a_loading_screen_is_replaced_when_the_load_fails(self, kind):
        async def loading(view):
            await view.redraw()

        view = await self._sent(self._pages(kind))
        view.gates, view.fails = {1: loading}, (1,)
        with pytest.raises(ConnectionError):
            await view.show_page(1)
        self._agrees(view, "one", 0)

    async def test_a_builders_own_loading_screen_is_replaced(self):
        """The library's own hook hears nothing back, and the screen drawn is still not the one left."""

        class Tabs(TabLayoutView):
            def __init__(self, **kwargs):
                super().__init__(tabs={"A": lambda: TextDisplay("a"), "B": self.slow}, **kwargs)

            async def slow(self):
                self.clear_items()
                self.add_item(TextDisplay("Loading"))
                await self.refresh()
                raise ConnectionError("down")

        view = await self._sent(Tabs)
        with pytest.raises(ConnectionError):
            await view.show_tab(1)
        assert _shown_text(view) == ["a"]

    async def test_an_edit_on_the_wire_does_not_land_on_the_correction(self, monkeypatch):
        from cascadeui.testing import StubMessage

        view = await self._sent(self._pages())
        real, going, land = StubMessage.edit, asyncio.Event(), asyncio.Event()

        async def slow(self, *args, **kwargs):
            # The request carries the screen as it was when it left.
            sent = LayoutView()
            sent.add_item(TextDisplay("a ticker's"))
            going.set()
            await land.wait()
            return await real(self, view=sent)

        async def ticks(view):
            monkeypatch.setattr(StubMessage, "edit", slow)
            view.clear_items()
            view.add_item(TextDisplay("a ticker's"))
            view.ticker = asyncio.create_task(view.refresh())
            await going.wait()
            monkeypatch.setattr(StubMessage, "edit", real)

        view.gates, view.fails = {1: ticks}, (1,)
        moving = asyncio.create_task(view.show_page(1))
        await going.wait()
        for _ in range(5):
            await asyncio.sleep(0)
        land.set()
        with pytest.raises(ConnectionError):
            await moving
        await view.ticker
        self._agrees(view, "one", 0)

    @pytest.mark.parametrize("fails", [True, False], ids=["fails", "loads late"])
    @pytest.mark.parametrize("kind", ["tabs", "region"])
    async def test_an_older_move_leaves_the_newer_page(self, kind, fails):
        """The older load ends last either way, so its data is replaced by the shown page's."""
        view = await self._sent(self._pages(kind))
        late = asyncio.Event()

        async def waits(view):
            await late.wait()

        view.gates, view.fails = {1: waits}, (1,) if fails else ()
        older = asyncio.create_task(view.show_page(1))
        await asyncio.sleep(0)
        await view.show_page(2)
        late.set()
        [ended] = await asyncio.gather(older, return_exceptions=True)

        assert isinstance(ended, ConnectionError) is fails
        assert view.heard == (1, 2, 2)
        self._agrees(view, "three", 2)

    async def test_two_moves_that_fail_go_back_to_the_page_on_screen(self):
        """The newer one started from a page whose own load then failed."""
        view = await self._sent(self._pages())
        first, second = asyncio.Event(), asyncio.Event()
        view.gates = {1: lambda view: first.wait(), 2: lambda view: second.wait()}
        view.fails = (1, 2)
        moves = [asyncio.create_task(view.show_page(1))]
        await asyncio.sleep(0)
        moves.append(asyncio.create_task(view.show_page(2)))
        await asyncio.sleep(0)
        first.set()
        await asyncio.wait(moves[:1])
        second.set()
        ended = await asyncio.gather(*moves, return_exceptions=True)

        assert [type(e) for e in ended] == [ConnectionError] * 2
        assert view.heard == (1, 2, 0), "the load still running settles what the first one left"
        self._agrees(view, "one", 0)

    async def test_a_click_let_in_while_a_load_runs_keeps_its_page(self):
        """On default settings, through release_turn()."""
        from cascadeui.testing import click

        view = await self._sent(self._pages())
        late = asyncio.Event()

        async def waits(view):
            async with view.release_turn():
                await late.wait()

        view.gates, view.fails = {1: waits}, (1,)
        older = asyncio.create_task(click(view, "two", raise_errors=False))
        for _ in range(5):
            await asyncio.sleep(0)
        await click(view, "three")
        late.set()
        await older
        self._agrees(view, "three", 2)

    @pytest.mark.parametrize("kind", ["tabs", "region"])
    async def test_a_hook_that_goes_back_itself_is_not_told_again(self, kind):
        """A locked page that sends the person home landed; nothing was put back."""

        async def home(view):
            await view.show_page(0)

        view = await self._sent(self._pages(kind))
        view.gates = {1: home}
        await view.show_page(1)
        assert view.heard == (1, 0)

    async def test_a_hook_that_moves_on_ends_while_nothing_reaches_discord(self, monkeypatch):
        """Put back, it heard the page again and moved on again, for 220 loads from one
        call. The page it moved on from is heard back by the move that began it."""

        class View(self._pages()):
            async def on_tab_switched(self, index):
                self.heard = (*self.heard, index)
                if index == 1:
                    await self.show_tab(2)

        view = await self._sent(View)
        self._offline(monkeypatch)
        await view.show_page(1)
        assert view.heard == (1, 2, 0)
        assert view.current_page == 0

    async def test_a_section_closed_by_its_own_hook_stays_closed(self):
        from cascadeui import Collapsible
        from cascadeui.testing import click

        heard = []

        class Empty(Collapsible):
            async def on_toggle(self, expanded):
                heard.append(expanded)
                self.collapse()

        class Host(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.more = Empty(label="More", reveal=lambda: TextDisplay("more"), key="more")

            def build_ui(self):
                self.clear_items()
                for item in self.more.render(self):
                    self.add_item(item)

        await click(await self._sent(Host), "more_trigger")
        assert heard == [True]

    @pytest.mark.parametrize("kind", ["tabs", "region"])
    async def test_a_move_cancelled_while_it_loads_is_not_made(self, kind):
        view = await self._sent(self._pages(kind))
        view.gates = {1: lambda view: asyncio.sleep(30)}
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(view.show_page(1), 0.01)
        assert view.current_page == 0

    async def test_a_view_closed_while_it_loads_hears_nothing_more(self):
        async def closes(view):
            await view.exit()

        view = await self._sent(self._pages())
        view.gates, view.fails = {1: closes}, (1,)
        with pytest.raises(ConnectionError):
            await view.show_page(1)
        assert (view.current_page, view.heard) == (0, (1,))

    async def test_a_dropped_jump_to_a_page_only_the_load_found_is_drawn_back(self, monkeypatch):
        from cascadeui import PaginatedRegion

        class Host(StatefulLayoutView):
            rows = ("a", "b")

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.region = PaginatedRegion(per_page=1)

            async def on_load(self):
                self.region.items = self.rows
                self.clear_items()
                self.add_item(TextDisplay(self.region.page_items[0]))
                for item in self.region.controls(self):
                    self.add_item(item)

        view = await self._sent(Host)
        await view.region.show_page(1)
        view.rows = ("a", "b", "c")
        online = self._offline(monkeypatch)
        await view.region.show_page(-1)
        online()

        assert view.region.page == 1
        await view.refresh()
        assert _shown_text(view) == ["b"]

    @pytest.mark.parametrize("lost", [False, True], ids=["load fails", "edit lost"])
    async def test_what_the_second_load_changed_is_shown(self, lost, monkeypatch):
        """It loads the live value, so the screen left may show an older one: the
        person read one price and Lock recorded another."""

        class View(self._pages("region")):
            price = 100

            async def heard_page(self, page):
                self.price += 10
                if page and not lost:
                    raise ConnectionError("down")
                self.data = self.price

        view = await self._sent(View)
        online = self._offline(monkeypatch) if lost else None
        gate = view.heard_page

        async def back_online(page):
            await gate(page)
            if page == 0 and online is not None:
                online()

        view.heard_page = back_online
        if lost:
            await view.show_page(1)
        else:
            with pytest.raises(ConnectionError):
                await view.show_page(1)
        assert view.data == 120
        assert _shown_text(view) == ["one with 120"]

    @pytest.mark.parametrize("kind", ["tabs", "region"])
    async def test_a_redraw_of_the_page_being_loaded_is_not_a_move(self, kind):
        """It became the newest move, and the load that failed no longer put the page back."""

        async def draws_itself(view):
            await view.show_page(1)

        view = await self._sent(self._pages(kind))
        view.gates, view.fails = {1: draws_itself}, (1,)
        with pytest.raises(ConnectionError):
            await view.show_page(1)
        assert view.heard == (1, 0)
        self._agrees(view, "one", 0)

    async def test_a_hook_that_goes_to_a_page_already_open_loaded_nothing(self):
        """Going there moved nothing, so its own page passed for loaded once the other load had failed."""

        failing, opened = asyncio.Event(), asyncio.Event()

        class View(self._pages()):
            async def heard_page(self, page):
                self.heard = (*self.heard, page)
                if page == 2:
                    await failing.wait()
                    raise ConnectionError("down")
                if self.heard == (1,):
                    await opened.wait()
                    await self.show_page(2)
                    failing.set()
                    await asyncio.wait([second])
                    return
                self.data = page

        view = await self._sent(View)
        first = asyncio.create_task(view.show_page(1))
        await asyncio.sleep(0)
        second = asyncio.create_task(view.show_page(2))
        await asyncio.sleep(0)
        opened.set()
        await asyncio.gather(first, second, return_exceptions=True)
        assert view.heard == (1, 2, 1)
        self._agrees(view, "two", 1)

    async def test_a_region_built_since_goes_back_too(self):
        """It held the page whose load failed, so moving there again looked like staying."""

        class View(self._pages("region")):
            def build_ui(self):
                self.region = type(self.region)(items=["one", "two", "three"], per_page=1)
                super().build_ui()

        async def redrawn(view):
            await asyncio.create_task(view.redraw())

        view = await self._sent(View)
        view.gates, view.fails = {1: redrawn}, (1,)
        built = []
        draw = view.build_ui

        def build_ui():
            draw()
            built.append(view.region)

        view.build_ui = build_ui
        with pytest.raises(ConnectionError):
            await view.show_page(1)
        assert [region.page for region in built] == [0, 0]

    async def test_a_load_that_ended_in_order_is_not_repeated(self):
        """The first page's edit is still out when the next page has loaded."""
        view = await self._sent(self._pages())
        first = asyncio.create_task(view.show_page(1))
        await asyncio.sleep(0)
        await view.show_page(2)
        await first
        assert view.heard == (1, 2)
        self._agrees(view, "three", 2)

    async def test_a_page_opened_while_the_old_one_loads_again_keeps_its_data(self):
        view = await self._sent(self._pages())
        again = asyncio.Event()
        view.gates, view.fails = {0: lambda view: again.wait()}, (1,)
        older = asyncio.create_task(view.show_page(1))
        for _ in range(5):
            await asyncio.sleep(0)
        assert view.heard == (1, 0), "the second load is under way"
        await view.show_page(2)
        again.set()
        await asyncio.gather(older, return_exceptions=True)
        assert view.heard == (1, 0, 2, 2)
        self._agrees(view, "three", 2)

    async def test_a_tab_opened_while_a_lost_switch_is_undone_stays_open(self, monkeypatch):
        """The tab gone back to has a slow builder, and the cursor was put back again after it."""
        builds, slow = [], asyncio.Event()

        class Tabs(TabLayoutView):
            def __init__(self, **kwargs):
                tabs = {
                    "A": self.first,
                    "B": lambda: TextDisplay("b"),
                    "C": lambda: TextDisplay("c"),
                }
                super().__init__(tabs=tabs, **kwargs)

            async def first(self):
                builds.append(1)
                if len(builds) > 1:
                    await slow.wait()
                return TextDisplay("a")

        view = await self._sent(Tabs)
        online = self._offline(monkeypatch)
        lost = asyncio.create_task(view.show_tab(1))
        for _ in range(5):
            await asyncio.sleep(0)
        assert (view.current_tab, len(builds)) == (0, 2)
        online()
        opened = asyncio.create_task(view.show_tab(2))
        await asyncio.sleep(0)
        slow.set()
        await asyncio.gather(lost, opened)
        assert view.current_tab == 2
        assert _shown_text(view) == ["c"]

    async def test_a_timer_a_hook_armed_moves_as_any_code_does(self, monkeypatch):
        """Armed while a page was heard back, its own lost move was never heard back."""
        view = await self._sent(self._pages())
        go, timers = asyncio.Event(), []

        async def later(view):
            await go.wait()
            await view.show_page(2)

        async def arms(view):
            timers.append(asyncio.create_task(later(view)))

        view.gates, view.fails = {0: arms}, (1,)
        with pytest.raises(ConnectionError):
            await view.show_page(1)
        self._offline(monkeypatch)
        go.set()
        await timers[0]
        assert view.heard == (1, 0, 2, 0)
        assert (view.current_page, view.data) == (0, 0)

    async def test_a_cancelled_move_another_render_drew_is_corrected(self):
        async def drawn_then_waits(view):
            await asyncio.create_task(view.redraw())
            await asyncio.sleep(30)

        view = await self._sent(self._pages())
        view.gates = {1: drawn_then_waits}
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(view.show_page(1), 0.05)
        for _ in range(20):
            await asyncio.sleep(0)
        assert len(view._message.edits) == 2, "the other render's, and the correction"
        self._agrees(view, "one", 0)

    async def test_a_silent_move_vouches_for_its_own_data(self):
        """``notify=False``: the caller loaded what the page shows, and the hook stays quiet."""
        view = await self._sent(self._pages())
        view.data = 2
        await view.show_page(2, notify=False)
        assert view.heard == ()
        self._agrees(view, "three", 2)


def _shown_text(view):
    """The text on the view's message, which records what each landed edit put there."""
    found, pending = [], list(view._message.components)
    while pending:
        component = pending.pop(0)
        if getattr(component, "content", None):
            found.append(component.content)
        pending[:0] = getattr(component, "children", None) or ()
    return found


class TestAPageTheLibraryMovesIsHeard:
    """A list that shrinks under the page on screen moves it, and ``on_page_changed`` loads for the new one.

    The page moved in silence, so it was drawn with the data of the page the
    person had left.
    """

    @staticmethod
    def _loading(base):
        class Loading(base):
            heard = ()
            down = False
            price = "price 0"

            async def on_page_changed(self, page):
                self.heard = (*self.heard, page)
                if self.down:
                    raise ConnectionError("database down")
                self.price = f"price {page}"

        return Loading

    async def test_refresh_data(self):
        from cascadeui.testing import stub_interaction

        cls = self._loading(PaginatedLayoutView)
        view = await cls.from_data(list("abcde"), 1, lambda c: c[0], interaction=stub_interaction())
        await view.send()
        await view.show_page(4)

        await view.refresh_data(["x", "y"])

        assert (view.current_page, view.heard, view.price) == (1, (4, 1), "price 1")

    async def test_refresh_data_whose_hook_raises_keeps_the_old_pages(self):
        from cascadeui.testing import stub_interaction

        cls = self._loading(PaginatedLayoutView)
        view = await cls.from_data(list("abcde"), 1, lambda c: c[0], interaction=stub_interaction())
        await view.send()
        await view.show_page(4)
        view.down = True
        pages, kwargs = view.pages, dict(view._init_kwargs)

        with pytest.raises(ConnectionError):
            await view.refresh_data(["x", "y"])

        assert (view.pages, view.current_page, view.price) == (pages, 4, "price 4")
        assert view._init_kwargs == kwargs

    async def test_refresh_pages(self):
        from cascadeui.testing import stub_interaction

        async def fetch(offset, limit):
            return list(range(offset, offset + limit))

        view = self._loading(PaginatedLayoutView).from_cursor(
            fetch, total=5, per_page=1, formatter=str, interaction=stub_interaction()
        )
        await view.send()
        await view.show_page(4)
        view.down = True

        with pytest.raises(ConnectionError):
            await view.refresh_pages(new_total=2)
        assert (len(view.pages), view.current_page, view._cursor_total) == (5, 4, 5)

        view.down = False
        await view.refresh_pages(new_total=2)
        assert (view.current_page, view.price) == (1, "price 1")

    async def test_pages_assigned_from_code(self):
        from cascadeui.testing import stub_interaction

        view = self._loading(PaginatedLayoutView)(
            pages=list("abcde"), interaction=stub_interaction()
        )
        await view.send()
        await view.show_page(4)
        view.pages = ["x", "y"]

        await view.redraw()

        assert (view.current_page, view.heard, view.price) == (1, (4, 1), "price 1")

    @pytest.mark.parametrize("route", ["redraw", "reload"])
    async def test_a_leaderboard_that_lost_entries(self, route):
        from cascadeui import LeaderboardLayoutView
        from cascadeui.testing import stub_interaction

        class Board(self._loading(LeaderboardLayoutView)):
            leaderboard_per_page = 1

            rows = [(n, {"score": n}) for n in range(1, 6)]

            def get_entries(self):
                return self.rows

            def build_footer(self, page):
                return self.price

        board = Board(interaction=stub_interaction())
        await board.send()
        await board.show_page(4)
        board.rows = board.rows[:2]

        await getattr(board, route)()

        texts = [c.content for c in board.walk_children() if isinstance(c, TextDisplay)]
        assert (board.current_page, board.heard) == (1, (4, 1))
        assert "price 1" in texts

    async def test_a_page_opened_past_the_list_is_left_to_on_load(self):
        """Nothing was on screen to load for: ``on_load()`` loads for the page a view opens on."""
        from cascadeui import LeaderboardLayoutView
        from cascadeui.testing import stub_interaction

        class Board(self._loading(LeaderboardLayoutView)):
            leaderboard_per_page = 1

        board = Board(entries=[(n, {}) for n in range(1, 4)], interaction=stub_interaction())
        board.current_page = 7
        await board.send()
        await board.redraw()

        assert (board.current_page, board.heard) == (2, ())

    @staticmethod
    def _region_host(inside):
        from cascadeui import PaginatedRegion

        class Region(PaginatedRegion):
            async def on_page_changed(self, page):
                self.host.heard.append(page)
                self.host.price = f"price {page}"

        class Host(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.names, self.heard, self.price = list("abcde"), [], "price 0"
                self.region = Region(items=self.names, per_page=1)

            def build_ui(self):
                self.clear_items()
                if inside:
                    self.region.items = self.names
                self.add_item(TextDisplay(f"{self.region.page_items[0]} {self.price}"))
                for row in self.region.controls(self):
                    self.add_item(row)

        return Host

    @pytest.mark.parametrize("inside", [False, True], ids=["before", "in build_ui"])
    async def test_a_region_given_fewer_items(self, inside):
        from cascadeui.testing import stub_interaction

        host = self._region_host(inside)(interaction=stub_interaction())
        await host.send()
        await host.region.show_page(4)
        if inside:
            host.names = ["x", "y"]
        else:
            host.region.items = ["x", "y"]

        await host.redraw()
        assert host.children[0].content == "y price 1"
        await host.redraw()

        assert host.heard == [4, 1]

    @pytest.mark.parametrize("settled", [False, True])
    async def test_a_host_whose_load_covers_the_page_says_so(self, settled):
        """Fewer items inside on_load() ran the hook after it, for a page the load had read."""
        from cascadeui import PaginatedRegion
        from cascadeui.testing import stub_interaction

        class Names(PaginatedRegion):
            async def on_page_changed(self, page):
                loads.append(("hook", page))

        class Host(StatefulLayoutView):
            rows = list("abcd")

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.region = Names(per_page=1)

            async def on_load(self):
                self.region.items = self.rows
                if settled:
                    self.region.set_page(self.region.page)
                loads.append(("load", self.region.page))

            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay(f"{self.region.page_items}"))
                for row in self.region.controls(self):
                    self.add_item(row)

        loads = []
        host = Host(interaction=stub_interaction())
        await host.send()
        await host.region.show_page(3)
        loads.clear()
        host.rows = ["x", "y"]
        await host.reload()
        assert loads == [("load", 1)] + ([] if settled else [("hook", 1)])

    @pytest.mark.parametrize("moved", ["fewer items", "set_page()", "both", "current_page"])
    @pytest.mark.parametrize("cut", [False, True], ids=["raises", "cancelled"])
    async def test_a_load_that_fails_after_moving_the_page_covers_nothing(self, moved, cut):
        """``set_page()`` in on_load() said the load covered the page, though its read then
        failed: the next draw showed the new page over the old page's rows."""
        from cascadeui import PaginatedRegion
        from cascadeui.testing import stub_interaction

        class Loads:
            down, seen = False, None

            async def read(self, page):
                await asyncio.sleep(0)
                if self.down:
                    raise asyncio.CancelledError if cut else ConnectionError("database down")
                self.seen = page

        class Names(PaginatedRegion):
            async def on_page_changed(self, page):
                await self.host.read(page)

        class Host(Loads, StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.region = Names(per_page=1)
                self.region.items = list("abcd")

            async def on_load(self):
                if self.down and moved != "set_page()":
                    self.region.items = ["x", "y"]
                if self.down and moved != "fewer items":
                    self.region.set_page(1)
                await self.read(self.region.page)

            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay(f"page {self.region.page}, read {self.seen}"))
                for row in self.region.controls(self):
                    self.add_item(row)

        class Pages(Loads, PaginatedLayoutView):
            async def on_page_changed(self, page):
                await self.read(page)

            async def on_load(self):
                await super().on_load()
                if self.down:
                    self.current_page = 1
                await self.read(self.current_page)

        if moved == "current_page":
            view = Pages(pages=list("abcd"), interaction=stub_interaction())
            await view.send()
            await view.show_page(3)
        else:
            view = Host(interaction=stub_interaction())
            await view.send()
            await view.region.show_page(3)
        assert view.seen == 3

        view.down = True
        with pytest.raises(asyncio.CancelledError if cut else ConnectionError):
            await view.reload()
        view.down = False
        await view.redraw()

        assert view.seen == 1
        if moved != "current_page":
            assert view.children[0].content == "page 1, read 1"


class TestAMoveNoTokenCouldCarry:
    async def test_the_page_goes_back(self):
        """A private panel past its token shows the page it showed, so the view holds that one."""
        from cascadeui.testing import StubMessage, stub_interaction

        class Pages(PaginatedLayoutView):
            auto_continue_button = False
            heard = ()

            async def on_page_changed(self, page):
                self.heard = (*self.heard, page)

        view = Pages(pages=list("abcde"), interaction=stub_interaction())
        await view.send(ephemeral=True)
        gone = discord.HTTPException(MagicMock(status=401), {"code": 50027, "message": "gone"})
        gone.status = 401

        with patch.object(StubMessage, "edit", AsyncMock(side_effect=gone)):
            outcome = await view.show_page(3)

        assert str(outcome) == "no_message"
        assert (view.current_page, view.heard) == (0, (3, 0))


class TestAPressMadeAsThePageTurns:
    """A generated id counts the page drawn: a control that looks the same on every page has one for each.

    Its callback reads the page as it runs, so a press sent from page one ran for page two."""

    @staticmethod
    def _find(view, label):
        return next(c for c in view.walk_children() if getattr(c, "label", None) == label)

    @staticmethod
    async def _late(view, item, turn=None, **data):
        """Press ``item`` as the screen before ``turn()`` showed it, routed as discord.py routes it."""
        from cascadeui.testing import stub_interaction

        sent = {"component_type": item.type.value, "custom_id": item.custom_id, **data}
        if turn is not None:
            await turn()
        press = stub_interaction(type=discord.InteractionType.component, message=view.message)
        press.data = sent
        await view._scheduled_task(item, press)

    async def _sent(self, cls, **kwargs):
        from cascadeui.testing import stub_interaction

        view = cls(interaction=stub_interaction(), **kwargs)
        view.ran = []
        await view.send()
        return view

    def _cards(self, base):
        class Cards(base):
            def build_extra_items(self):
                async def lock(interaction):
                    self.ran.append(self.current_page)

                button = StatefulButton(label="Lock", callback=lock)
                own = StatefulButton(label="Own", callback=lock, custom_id="own")
                away = self.make_exit_button()
                for item in (button, own, away):
                    self.add_item(ActionRow(item) if base is PaginatedLayoutView else item)

        return Cards

    @pytest.mark.parametrize("base", [PaginatedView, PaginatedLayoutView])
    async def test_a_button_kept_across_pages(self, base):
        view = await self._sent(self._cards(base), pages=["a", "b", "c"])
        first = self._find(view, "Lock").custom_id

        await self._late(view, self._find(view, "Lock"), view.redraw)
        assert view.ran == [0]
        await self._late(view, self._find(view, "Lock"), lambda: view.show_page(1))
        assert view.ran == [0]
        await self._late(view, self._find(view, "Lock"))
        assert view.ran == [0, 1]
        await view.show_page(0)
        assert self._find(view, "Lock").custom_id == first

    @pytest.mark.parametrize("base", [PaginatedView, PaginatedLayoutView])
    async def test_an_id_of_its_own_and_exit_answer_from_any_page(self, base):
        view = await self._sent(self._cards(base), pages=["a", "b"])
        await self._late(view, self._find(view, "Own"), lambda: view.show_page(1))
        assert view.ran == [1]
        await self._late(view, self._find(view, "Exit"), lambda: view.show_page(0))
        assert view.is_finished()

    async def test_a_dropdown_with_the_same_options_on_every_page(self):
        from cascadeui import PaginatedRegion
        from cascadeui.components.selects import Dropdown

        class Matches(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.pager = PaginatedRegion(items=["ada", "bob"], per_page=1)

            def build_ui(self):
                async def decide(interaction, values):
                    self.ran.append((self.pager.page_items[0], values))

                self.clear_items()
                options = [discord.SelectOption(label=n) for n in ("Win", "Lose")]
                self.add_item(ActionRow(Dropdown(options=options, callback=decide)))
                for row in self.pager.controls(self):
                    self.add_item(row)

        def dropdown():
            return next(c for c in view.walk_children() if isinstance(c, discord.ui.Select))

        view = await self._sent(Matches)
        await self._late(view, dropdown(), lambda: view.pager.show_page(1), values=["Win"])
        assert view.ran == []
        await self._late(view, dropdown(), values=["Win"])
        assert view.ran == [("bob", ["Win"])]

    @pytest.mark.parametrize("cls", [TabView, TabLayoutView, WizardView, WizardLayoutView])
    async def test_a_button_every_tab_or_step_shows(self, cls):
        tabbed = cls in (TabView, TabLayoutView)
        layout = issubclass(cls, StatefulLayoutView)

        class Screens(cls):
            def build_extra_items(self):
                async def go(interaction):
                    self.ran.append(self.active_tab if tabbed else self.current_step)

                button = StatefulButton(label="Go", callback=go)
                self.add_item(ActionRow(button) if layout else button)

        async def draw():
            return TextDisplay("x") if layout else discord.Embed(title="x")

        given = (
            {"tabs": {"A": draw, "B": draw}}
            if tabbed
            else {"steps": [{"name": n, "builder": draw} for n in "AB"]}
        )
        view = await self._sent(Screens, **given)
        turn = view.show_tab if tabbed else view.show_step
        await self._late(view, self._find(view, "Go"), lambda: turn("B"))
        assert view.ran == []
        await self._late(view, self._find(view, "Go"))
        assert view.ran == ["B" if tabbed else 1]

    async def test_v1_pagination_controls(self):
        """Their own Next keeps its id, so it can be pressed again before the turn shows."""
        from cascadeui import PaginationControls

        class Review(StatefulView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.draw(0)

            def draw(self, page):
                async def approve(interaction):
                    self.ran.append(self.pager.current_page)

                async def turned(interaction, page):
                    self.draw(page)
                    await self.refresh(content=str(page))

                self.clear_items()
                self.pager = PaginationControls(4, page, on_page_changed=turned)
                self.pager.add_to_view(self)
                self.add_item(StatefulButton(label="Approve", callback=approve))

        view = await self._sent(Review)
        following = self._find(view, "Next")
        turn = lambda: self._late(view, self._find(view, "Next"))
        await self._late(view, self._find(view, "Approve"), turn)
        assert view.ran == [] and view.pager.current_page == 1
        await self._late(view, self._find(view, "Approve"), view.refresh)
        assert view.ran == [1]
        assert self._find(view, "Next").custom_id == following.custom_id

    async def test_a_redraw_while_the_next_page_loads_keeps_the_page_shown(self):
        """The page moves before its hook loads; the tree, and so the ids, are the old page's until drawn."""
        seen = []

        class Slow(self._cards(PaginatedLayoutView)):
            async def on_page_changed(self, page):
                await self.refresh()
                seen.append(lock.custom_id)

        view = await self._sent(Slow, pages=["a", "b"])
        lock = self._find(view, "Lock")
        first = lock.custom_id
        await view.show_page(1)
        assert seen == [first] and lock.custom_id != first

    async def test_a_page_drawn_and_not_yet_sent(self):
        """A rate limit holds the edit, so the screen still shows page one while the view holds page two."""

        class Drawn(PaginatedLayoutView):
            def button(self):
                async def lock(interaction):
                    self.ran.append(self.current_page)

                return ActionRow(StatefulButton(label="Lock", callback=lock))

        view = await self._sent(Drawn, pages=["a"])
        view.pages = [view.button, view.button]
        await view.redraw()
        lock = self._find(view, "Lock")
        view._ratelimit_not_before = time.monotonic() + 60
        await self._late(view, lock, lambda: view.show_page(1))
        assert view.ran == []

    async def test_a_region_on_its_first_page_changes_no_id(self):
        from cascadeui import PaginatedRegion

        class Log(StatefulLayoutView):
            shown = False

            def build_ui(self):
                self.clear_items()
                self.add_item(ActionRow(StatefulButton(label="Join", callback=_noop)))
                if self.shown:
                    for row in PaginatedRegion(items=[1, 2], per_page=1).controls(self):
                        self.add_item(row)

        view = await self._sent(Log)
        before = self._find(view, "Join").custom_id
        view.shown = True
        await view.redraw()
        assert self._find(view, "Join").custom_id == before

    async def test_an_id_set_after_the_first_draw_is_kept(self):
        view = await self._sent(self._cards(PaginatedLayoutView), pages=["a", "b"])
        self._find(view, "Lock").custom_id = "mine"
        await view.show_page(1)
        assert self._find(view, "Lock").custom_id == "mine"

    @pytest.mark.parametrize("builder", ["button_row", "choice_row", "tab_nav"])
    async def test_a_builder_given_an_id_answers_from_any_page(self, builder):
        from cascadeui import RowButton, button_row, choice_row, tab_nav

        class Cards(PaginatedLayoutView):
            def build_extra_items(self):
                async def go(interaction, value=None):
                    self.ran.append(self.current_page)

                self.add_item(
                    {
                        "button_row": lambda: button_row([RowButton("Go", go)], custom_id="t"),
                        "choice_row": lambda: choice_row(
                            {"Go": 1, "B": 2}, on_select=go, custom_id="t"
                        ),
                        "tab_nav": lambda: tab_nav({"Go": go, "B": go}, active="B", custom_id="t"),
                    }[builder]()
                )

        view = await self._sent(Cards, pages=["a", "b"])
        await self._late(view, self._find(view, "Go"), lambda: view.show_page(1))
        assert view.ran == [1]

    async def test_a_choice_row_given_none_does_not(self):
        from cascadeui import choice_row

        class Cards(PaginatedLayoutView):
            def build_extra_items(self):
                async def decide(interaction, value):
                    self.ran.append((self.current_page, value))

                self.add_item(choice_row({"Win": "w", "Lose": "l"}, on_select=decide))

        view = await self._sent(Cards, pages=["a", "b"])
        await self._late(view, self._find(view, "Win"), lambda: view.show_page(1))
        assert view.ran == []

    @pytest.mark.parametrize("own", [{}, {"custom_id": "like"}])
    async def test_a_row_kept_while_its_label_counts(self, own):
        """Two people press at once: the first press changes the label the second one carries."""
        from cascadeui import choice_row

        class Post(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.row = choice_row({"Like (0)": 1, "Share": 2}, on_select=self.like, **own)
                self.add_item(self.row)

            async def like(self, interaction, value):
                self.ran.append(value)
                self.row.children[0].label = f"Like ({len(self.ran)})"
                await self.refresh()

        view = await self._sent(Post)
        button = view.row.children[0]
        await self._late(view, button, lambda: self._late(view, button))
        assert view.ran == [1, 1]

    @pytest.mark.parametrize("kind", ["page", "tab", "step", "region"])
    async def test_a_press_while_the_next_page_loads(self, kind):
        """The screen still shows page one, and the callback already read page two."""
        from cascadeui import PaginatedRegion

        loading, done = asyncio.Event(), asyncio.Event()

        async def load(view):
            loading.set()
            await done.wait()

        def button(view, reads):
            async def lock(interaction):
                view.ran.append(reads())

            return ActionRow(StatefulButton(label="Lock", callback=lock))

        async def draw():
            return "x"

        class Cards(PaginatedLayoutView):
            def build_extra_items(self):
                self.add_item(button(self, lambda: self.current_page))

            async def on_page_changed(self, page):
                await load(self)

        class Tabs(TabLayoutView):
            def build_extra_items(self):
                self.add_item(button(self, lambda: self.active_tab))

            async def on_tab_switched(self, name):
                await load(self)

        class Steps(WizardLayoutView):
            def build_extra_items(self):
                self.add_item(button(self, lambda: self.current_step))

            async def on_step_entered(self, step):
                if step:
                    await load(self)

        class Region(PaginatedRegion):
            async def on_page_changed(self, page):
                await load(self.host)

        class Host(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.pager = Region(items=[1, 2], per_page=1)

            def build_ui(self):
                self.clear_items()
                self.add_item(button(self, lambda: self.pager.page))
                for row in self.pager.controls(self):
                    self.add_item(row)

        cls, given, turn = {
            "page": (Cards, {"pages": ["a", "b"]}, lambda v: v.show_page(1)),
            "tab": (Tabs, {"tabs": {"A": draw, "B": draw}}, lambda v: v.show_tab("B")),
            "step": (
                Steps,
                {"steps": [{"name": n, "builder": draw} for n in "AB"]},
                lambda v: v.show_step("B"),
            ),
            "region": (Host, {}, lambda v: v.pager.show_page(1)),
        }[kind]
        view = await self._sent(cls, **given)
        turning = asyncio.create_task(turn(view))
        await asyncio.wait_for(loading.wait(), 5)
        await self._late(view, self._find(view, "Lock"))
        assert view.ran == []
        done.set()
        await turning
        await self._late(view, self._find(view, "Lock"))
        assert view.ran == ["B" if kind == "tab" else 1]


@pytest.mark.parametrize("cls", [WizardView, WizardLayoutView])
async def test_pointing_the_wizards_buttons_reads_each_condition_once(cls):
    reads = []

    def step(name):
        async def draw():
            return discord.Embed(title=name) if cls is WizardView else name

        return {"name": name, "builder": draw, "condition": lambda view: reads.append(name) or True}

    view = cls(interaction=_make_interaction(), steps=[step(n) for n in "abc"])
    reads.clear()
    view._sync_shown()
    assert sorted(reads) == ["a", "b", "c"]


class TestAPollWithCountsInItsLabels:
    """A persistent row keeps its ids by place, and a new label there read as another button."""

    @staticmethod
    async def _poll(row):
        from cascadeui import PersistentLayoutView
        from cascadeui.testing import stub_interaction

        class Poll(PersistentLayoutView):
            names = ("Yes", "No")

            def build_ui(self):
                self.clear_items()
                self.add_item(row(self))

            async def vote(self, interaction, name):
                self.votes.append(name)
                await self.redraw()

        view = Poll(persistence_key="poll", interaction=stub_interaction())
        view.votes = []
        await view.send()
        return view

    @staticmethod
    async def _at_once(view, people, before=None):
        """Everyone presses the first button on the screen as first sent."""
        import copy

        from cascadeui.testing import stub_interaction

        # A copy each: a press's edit lands on the message object it carries.
        screens = [copy.copy(view.message) for _ in range(people)]
        for screen in screens:
            screen.components = list(view.message.components)
        if before is not None:
            view.names = before
            await view.redraw()
        for person, seen in enumerate(screens):
            button = next(c for c in view.walk_children() if isinstance(c, discord.ui.Button))
            press = stub_interaction(
                person + 1, type=discord.InteractionType.component, message=seen
            )
            press.data = {"component_type": 2, "custom_id": button.custom_id}
            await view._scheduled_task(button, press)
        return view.votes

    @staticmethod
    def _choices(view):
        from cascadeui import Choice, choice_row

        return choice_row(
            [Choice(f"{n} ({view.votes.count(n)})" if view.votes else n, n) for n in view.names],
            on_select=view.vote,
            custom_id="poll",
        )

    @staticmethod
    def _buttons(view):
        import functools

        from cascadeui import button_row

        return button_row(
            {
                f"{n} ({view.votes.count(n)})": functools.partial(view.vote, name=n)
                for n in view.names
            },
            custom_id="poll",
        )

    @pytest.mark.parametrize("row", ["_choices", "_buttons"])
    async def test_every_vote_counts(self, row):
        """The labels move under four of the five, whose screens still show the first count."""
        view = await self._poll(getattr(self, row))
        assert await self._at_once(view, 5) == ["Yes"] * 5

    @pytest.mark.parametrize("row", ["_choices", "_buttons"])
    async def test_another_entry_in_its_place_is_refused(self, row):
        view = await self._poll(getattr(self, row))
        assert await self._at_once(view, 1, before=("Ada", "Bob")) == []

    async def test_buttons_with_no_text_go_by_their_emoji(self):
        from cascadeui import RowButton, button_row

        def row(view):
            return button_row(
                [
                    RowButton(None, view.press, emoji=e)
                    for e in (
                        "\N{DOG FACE}\N{CAT FACE}"
                        if view.names[0] == "Yes"
                        else "\N{COW FACE}\N{PIG FACE}"
                    )
                ],
                custom_id="poll",
            )

        view = await self._poll_pressing(row)
        assert await self._at_once(view, 1) == ["press"]
        assert await self._at_once(view, 1, before=("x", "y")) == ["press"]

    async def _poll_pressing(self, row):
        async def press(interaction):
            view.votes.append("press")

        def drawn(v):
            v.press = press
            return row(v)

        view = await self._poll(drawn)
        return view


class TestAConfirmationAnsweredOnAnotherPage:
    """The prompt can stay open while anyone turns the page, and Yes then acted on the page shown."""

    @staticmethod
    async def _panel(carries, own=None):
        import functools

        from cascadeui import with_confirmation
        from cascadeui.testing import stub_interaction

        class Tasks(PaginatedLayoutView):
            def row(self, page):
                async def delete(interaction, entry=None):
                    self.gone.append(self.current_page if entry is None else entry)

                callback = functools.partial(delete, entry=page) if carries else delete
                button = StatefulButton(label="Delete", callback=callback, custom_id=own)
                with_confirmation(button)
                return ActionRow(button)

        view = Tasks(pages=["x"], interaction=stub_interaction())
        view.gone = []
        view.pages = [lambda: [view.row(0)], lambda: [view.row(1)]]
        await view.send()
        return view

    @staticmethod
    async def _answer_yes(view, turn=None):
        from cascadeui.testing import click, stub_interaction

        asked = await click(view, "Delete")
        prompt = asked.sends[-1]["view"]
        if turn is not None:
            await turn()
        yes = stub_interaction(type=discord.InteractionType.component)
        await prompt.children[0].callback(yes)
        return yes

    async def test_yes_after_the_page_turned(self):
        view = await self._panel(carries=False)
        yes = await self._answer_yes(view, lambda: view.show_page(1))
        assert view.gone == []
        assert yes.edits[-1]["content"] == "Cancelled."
        await self._answer_yes(view)
        assert view.gone == [1]

    async def test_one_that_carries_its_entry_still_applies(self):
        view = await self._panel(carries=True)
        await self._answer_yes(view, lambda: view.show_page(1))
        assert view.gone == [0]

    async def test_one_with_an_id_of_its_own_answers_from_any_page(self):
        view = await self._panel(carries=False, own="delete")
        await self._answer_yes(view, lambda: view.show_page(1))
        assert view.gone == [1]


async def test_a_page_put_back_past_a_list_that_shrank():
    """The hook heard page four of two again, and page two showed that page's data."""
    from cascadeui.testing import stub_interaction

    class Cards(PaginatedLayoutView):
        async def on_page_changed(self, page):
            heard.append(page)
            if len(self.pages) > 2:
                self.pages = self.pages[:2]
                raise ConnectionError("the list was cut as it loaded")

    heard = []
    view = Cards(pages=["a", "b", "c", "d"], interaction=stub_interaction())
    await view.send()
    await view.show_page(3, notify=False)
    with pytest.raises(ConnectionError):
        await view.show_page(0)
    assert heard == [0, 1] and view.current_page == 1


class TestALoadAMovePutBackStillOwes:
    """The next page loaded, its edit never landed, and loading the page gone back to failed too.

    The view held one fight's name and the next one's price, and Lock stored them together."""

    PRICES = (-400, 300)

    def _view(self, kind):
        from cascadeui import PaginatedRegion

        test = self

        class Fights:
            price, fails = -400, 0

            async def load(self, page):
                self.loads.append(page)
                if page == 0 and self.fails:
                    self.fails -= 1
                    raise ConnectionError("database down")
                self.price = test.prices[page]

            def fight(self):
                async def lock(interaction):
                    self.locked.append((self.at(), self.price))

                return [
                    TextDisplay(f"fight {self.at()} at {self.price}"),
                    ActionRow(StatefulButton(label="Lock", callback=lock, custom_id=test.own)),
                ]

        class Pages(Fights, PaginatedLayoutView):
            at = lambda self: self.current_page
            turn = lambda self, n: self.show_page(n)

            def __init__(self, **kwargs):
                super().__init__(pages=[self.fight, self.fight], **kwargs)

            async def on_page_changed(self, page):
                await self.load(page)

        class Tabs(Fights, TabLayoutView):
            at = lambda self: self.current_tab
            turn = lambda self, n: self.show_tab(n)

            def __init__(self, **kwargs):
                async def draw():
                    return self.fight()

                super().__init__(tabs={"a": draw, "b": draw}, **kwargs)

            async def on_tab_switched(self, tab):
                await self.load(tab)

        class Region(PaginatedRegion):
            async def on_page_changed(self, page):
                await self.host.load(page)

        class Host(Fights, StatefulLayoutView):
            at = lambda self: self.pager.page
            turn = lambda self, n: self.pager.show_page(n)

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.pager = Region(items=[0, 1], per_page=1)

            def build_ui(self):
                self.clear_items()
                for item in [*self.fight(), *self.pager.controls(self)]:
                    self.add_item(item)

        return {"page": Pages, "tab": Tabs, "region": Host}[kind]

    async def _left(self, monkeypatch, kind, own=None, fails=1):
        """A view back on page one, whose load failed as the turn to page two was put back."""
        from cascadeui.testing import stub_interaction

        self.prices, self.own = list(self.PRICES), own
        view = self._view(kind)(interaction=stub_interaction())
        view.loads, view.locked = [], []
        await view.send()
        view.sent, view.fails = view._screen.confirmed, fails
        online = TestAMoveUndoneIsAMoveBack._offline(monkeypatch)
        with pytest.raises(ConnectionError, match="database down"):
            await view.turn(1)
        online()
        assert view.loads == [1, 0] and view.at() == 0 and view.price == 300
        return view

    @pytest.mark.parametrize("own", [None, "lock"])
    @pytest.mark.parametrize("kind", ["page", "tab", "region"])
    async def test_a_press_loads_first_and_then_runs(self, monkeypatch, kind, own):
        from cascadeui.testing import click

        view = await self._left(monkeypatch, kind, own)
        await click(view, "Lock")
        assert view.locked == [(0, -400)]
        await click(view, "Lock")
        assert view.loads == [1, 0, 0]

    async def test_a_price_that_changed_is_shown_and_not_locked(self, monkeypatch):
        from cascadeui.testing import click

        view = await self._left(monkeypatch, "page")
        self.prices[0] = -350
        await click(view, "Lock")
        assert view.locked == [] and _shown_text(view)[0] == "fight 0 at -350"
        await click(view, "Lock")
        assert view.locked == [(0, -350)]

    async def test_a_v1_view_shows_it_before_anyone_locks(self, monkeypatch):
        """Its price is in the embed, which the check for a changed screen does not read."""
        from cascadeui.testing import click, stub_interaction

        class Fights(PaginatedView):
            price, fails = -400, 0

            def build_extra_items(self):
                async def lock(interaction):
                    self.locked.append((self.current_page, self.price))

                self.add_item(StatefulButton(label="Lock", callback=lock))

            def page_kwargs(self, page):
                return {"content": f"{page} at {self.price}"}

            async def on_page_changed(self, page):
                if page == 0 and self.fails:
                    self.fails -= 1
                    raise ConnectionError("database down")
                self.price = prices[page]

        prices = [-400, 300]
        view = Fights(pages=["one", "two"], interaction=stub_interaction())
        view.locked = []
        await view.send()
        view.fails, prices[0] = 1, -350
        online = TestAMoveUndoneIsAMoveBack._offline(monkeypatch)
        with pytest.raises(ConnectionError, match="database down"):
            await view.show_page(1)
        online()
        await click(view, "Lock")
        assert view.locked == [] and view.message.content == "one at -350"
        await click(view, "Lock")
        assert view.locked == [(0, -350)]

    async def test_a_load_that_fails_again_is_the_presss_error(self, monkeypatch):
        from cascadeui.testing import click

        view = await self._left(monkeypatch, "page", fails=2)
        pressed = await click(view, "Lock", raise_errors=False)
        assert view.locked == []
        assert pressed.sends[-1]["embed"].description == view.error_message
        await click(view, "Lock")
        assert view.locked == [(0, -400)]

    @pytest.mark.parametrize("draw", ["redraw", "reload"])
    @pytest.mark.parametrize("kind", ["page", "tab", "region"])
    async def test_a_redraw_loads_first(self, monkeypatch, kind, draw):
        """A state change drew the page over the other page's price."""
        view = await self._left(monkeypatch, kind)
        await getattr(view, draw)()
        assert view.price == -400
        assert "fight 0 at -400" in _shown_text(view)

    async def test_the_page_buttons_still_leave_it(self, monkeypatch):
        """A page that can never load again would hold everyone on it."""
        from cascadeui.testing import click

        view = await self._left(monkeypatch, "page", fails=99)
        await click(view, "paginated_next")
        await click(view, "Lock")
        assert view.locked == [(1, 300)]

    @pytest.mark.parametrize("kind", ["page", "tab", "region"])
    async def test_the_tree_is_the_one_still_on_screen(self, monkeypatch, kind):
        """A bare refresh sent the page nobody had reached."""
        view = await self._left(monkeypatch, kind)
        assert "fight 0 at -400" in _shown_text(view)
        assert view._tree_digests()[0] == view.sent

    async def test_yes_on_a_prompt_loads_first(self, monkeypatch):
        from cascadeui import with_confirmation
        from cascadeui.testing import click, stub_interaction

        self.prices, self.own = list(self.PRICES), None
        cls = self._view("page")

        class Asking(cls):
            def fight(self):
                text, row = super().fight()
                with_confirmation(row.children[0])
                return [text, row]

        view = Asking(interaction=stub_interaction())
        view.loads, view.locked, view.fails = [], [], 0
        await view.send()
        asked = await click(view, "Lock")
        view.fails = 1
        online = TestAMoveUndoneIsAMoveBack._offline(monkeypatch)
        with pytest.raises(ConnectionError):
            await view.turn(1)
        online()
        yes = stub_interaction(type=discord.InteractionType.component)
        await asked.sends[-1]["view"].children[0].callback(yes)
        assert view.locked == [(0, -400)]

    @pytest.mark.parametrize("through", ["submit()", "discord.py", "a discord.ui.Modal"])
    async def test_a_dialog_loads_first(self, monkeypatch, through):
        from cascadeui import Modal, TextInput
        from cascadeui.testing import stub_interaction

        view = await self._left(monkeypatch, "page")

        async def save(interaction, values=None):
            view.locked.append((view.at(), view.price))

        if through == "a discord.ui.Modal":
            modal = discord.ui.Modal(title="Stake")
            modal.add_item(discord.ui.TextInput(label="Stake"))
            modal.on_submit = save
        else:
            modal = Modal("Stake", [TextInput("Stake")], callback=save)
        await view.open_modal(stub_interaction(type=discord.InteractionType.component), modal)
        submission = stub_interaction(message=view.message)
        if through == "submit()":
            await modal.submit(submission, {"Stake": "5"})
        else:
            await modal._scheduled_task(submission, [], {})
        assert view.locked == [(0, -400)]

    async def test_a_load_cut_off_part_way(self, monkeypatch):
        """A cancelled turn puts the page back, and its load may have written half."""
        from cascadeui.testing import click, stub_interaction

        self.prices, self.own = list(self.PRICES), None

        class Slow(self._view("page")):
            async def on_page_changed(self, page):
                await super().on_page_changed(page)
                if page:
                    await asyncio.Event().wait()

        view = Slow(interaction=stub_interaction())
        view.loads, view.locked = [], []
        await view.send()
        turning = asyncio.create_task(view.show_page(1))
        for _ in range(5):
            await asyncio.sleep(0)
        turning.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turning
        await click(view, "Lock")
        assert view.locked == [(0, -400)]
