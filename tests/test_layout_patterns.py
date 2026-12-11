"""Tests for TabLayoutView and WizardLayoutView (V2 patterns)."""

import subprocess
import sys
import warnings
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from discord.ui import ActionRow, Container, LayoutView, TextDisplay
from helpers import make_interaction as _make_interaction

from cascadeui.components.base import StatefulButton
from cascadeui.views.layout import StatefulLayoutView
from cascadeui.views.patterns import MenuLayoutView, MenuView, TabLayoutView, WizardLayoutView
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
        from cascadeui.views.layout import StatefulLayoutView
        from cascadeui.views.patterns.tabs import TabLayoutView

        assert hasattr(TabLayoutView, "_refresh_tabs")
        assert hasattr(StatefulLayoutView, "reload")
        assert hasattr(StatefulLayoutView, "refresh")

    def test_probe_order_prefers_build_ui_then_tabs_then_reload(self):
        """The seam order is load-bearing: a TabLayoutView has no build_ui
        and its bare reload() would refresh a stale tree, so _refresh_tabs
        has to be probed before reload.
        """
        import inspect

        from cascadeui.components.patterns import v2

        src = inspect.getsource(v2._rerender_host)
        positions = [src.index(name) for name in ("build_ui", "_refresh_tabs", "reload")]
        assert positions == sorted(positions)


class TestGotoModalHookIsGuarded:
    """The goto-modal fires ``on_page_changed`` after moving the cursor.

    ``safe_defer`` has already acked by that point, so a raising override
    would leave the user looking at a page that silently never turned: the
    cursor advances and ``_update_page`` never runs. The three sibling
    call sites in the same file were already guarded.
    """

    async def test_a_raising_hook_still_turns_the_page(self):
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

        await modal.on_submit(_make_interaction())

        assert view.current_page == 2
        view._message.edit.assert_awaited()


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
        return view, lambda: view.set_page(1)

    @staticmethod
    async def _paginated_v1(flag):
        import discord

        from cascadeui.views.patterns import PaginatedView

        class _View(PaginatedView):
            auto_exit_button = flag

        pages = [discord.Embed(title=str(i)) for i in range(4)]
        view = _View(pages=pages, interaction=_make_interaction())
        return view, lambda: view.set_page(1)

    @staticmethod
    async def _tabs_v2(flag):
        class _View(TabLayoutView):
            auto_exit_button = flag

        async def builder():
            return [Container(TextDisplay("tab"))]

        view = _View(interaction=_make_interaction(), tabs={"A": builder, "B": builder})
        await view.on_load()
        return view, lambda: view.switch_tab("B")

    @staticmethod
    async def _tabs_v1(flag):
        import discord

        from cascadeui.views.patterns import TabView

        class _View(TabView):
            auto_exit_button = flag

        async def builder():
            return discord.Embed(title="tab")

        view = _View(interaction=_make_interaction(), tabs={"A": builder, "B": builder})
        return view, lambda: view.switch_tab("B")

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
        await view.switch_tab("T4")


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


class TestPatternHooksArePublic:
    """The pattern hooks the guides taught under private names are public; the
    old names keep working with a DeprecationWarning until 5.0.0."""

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
                "ours = [str(w.message) for w in caught if 'will be removed in' in str(w.message)]",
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
            "tabs": (TabLayoutView, {"tabs": {"A": text, "B": text}}, lambda v: v.switch_tab("B")),
            "pages": (PaginatedLayoutView, {"pages": ["one", "two"]}, lambda v: v.set_page(1)),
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
            await view.set_page(1)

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
            await view.set_page(1)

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
            await view.switch_tab("Big")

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
            await view.set_page(1)

    @pytest.mark.parametrize(
        "total, threshold", [(2, 5), (4, 5), (5, 5), (9, 5), (9, None)], ids=str
    )
    def test_the_buttons_counted_are_the_buttons_drawn(self, total, threshold):
        from cascadeui.views.layout import count_components
        from cascadeui.views.patterns import PaginatedLayoutView

        klass = type("_Jump", (PaginatedLayoutView,), {"jump_threshold": threshold})
        view = klass(interaction=_make_interaction(), pages=[f"p{n}" for n in range(total)])

        assert view._nav_size(total) == count_components(view._nav_row)
