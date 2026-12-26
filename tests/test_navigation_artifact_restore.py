"""Cross-pattern regression: rebuild paths preserve the auto back button.

Every pattern that overrides ``clear_items()`` and rebuilds the component
tree from scratch must call :meth:`_restore_navigation_artifacts` before
returning. Without that step, the auto back button injected by ``push()``
gets stripped on the first state-driven rebuild and the user is stranded
inside the pushed view with no way to navigate back.

The bug class is generic: paginated page turns, tab switches, form
re-layout, menu refresh, role panel rebuild, and wizard step advance all
share the same shape. This file exercises every affected rebuild seam
with the same asserting harness so the contract stays uniform.
"""

# // ========================================( Modules )======================================== // #


import logging
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ui import ActionRow, Container, TextDisplay
from helpers import arm, forget_screen
from helpers import make_interaction as _make_interaction
from helpers import snapshot_edits

from cascadeui import StatefulButton, StatefulLayoutView, StatefulView
from cascadeui.views import _navigation
from cascadeui.views.patterns import (
    FormLayoutView,
    MenuLayoutView,
    PaginatedLayoutView,
    RolesLayoutView,
    TabLayoutView,
    WizardLayoutView,
)
from cascadeui.views.patterns.menu import MenuView
from cascadeui.views.patterns.types import RoleCategory

# // ========================================( Helpers )======================================== // #


def _attach_message(view) -> None:
    """Stub the view's message ref so refresh()'s edit call resolves."""
    view._message = MagicMock()
    view._message.edit = AsyncMock()


def _give_auto_back(view) -> None:
    """Add the auto Back button as push() does, on a view with auto_back_button on."""
    view.set_class_attribute("auto_back_button", True)
    view._add_back_button()


# // ========================================( Tests )======================================== // #


class TestBackButtonSurvivesRebuild:
    """Each pattern's rebuild path restores the auto back button."""

    async def test_paginated_layout_view(self):
        view = PaginatedLayoutView(
            interaction=_make_interaction(),
            pages=[
                [TextDisplay("A")],
                [TextDisplay("B")],
            ],
        )
        _attach_message(view)
        _give_auto_back(view)
        back_row = view._auto_back_item
        assert back_row in list(view.children)

        view.current_page = 1
        await view._update_page()

        assert back_row in list(view.children)

    async def test_tab_layout_view(self):
        async def build_a():
            return TextDisplay("Tab A content")

        async def build_b():
            return TextDisplay("Tab B content")

        view = TabLayoutView(
            interaction=_make_interaction(),
            tabs={"A": build_a, "B": build_b},
        )
        _attach_message(view)
        _give_auto_back(view)
        back_row = view._auto_back_item
        assert back_row in list(view.children)

        await view._refresh_tabs()

        assert back_row in list(view.children)

    async def test_tab_layout_view_send(self):
        """send() recomposes the tree through on_load() (it builds the first
        tab's content), the seam a push's edit also runs, so, like
        _refresh_tabs, it must restore the back button."""

        async def build_a():
            return TextDisplay("Tab A content")

        view = TabLayoutView(
            interaction=_make_interaction(),
            tabs={"A": build_a},
        )
        _attach_message(view)
        _give_auto_back(view)
        back_row = view._auto_back_item
        assert back_row in list(view.children)

        await view.send()

        assert back_row in list(view.children)

    async def test_wizard_layout_view(self):
        async def step_one():
            return TextDisplay("Step 1")

        async def step_two():
            return TextDisplay("Step 2")

        view = WizardLayoutView(
            interaction=_make_interaction(),
            steps=[
                {"name": "One", "builder": step_one},
                {"name": "Two", "builder": step_two},
            ],
        )
        _attach_message(view)
        _give_auto_back(view)
        back_row = view._auto_back_item
        assert back_row in list(view.children)

        await view._rebuild_step_content()

        assert back_row in list(view.children)

    def test_form_layout_view(self):
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[{"id": "username", "label": "Username", "type": "text"}],
        )
        _attach_message(view)
        _give_auto_back(view)
        back_row = view._auto_back_item
        assert back_row in list(view.children)

        view._rebuild_display()

        assert back_row in list(view.children)

    def test_menu_layout_view(self):
        async def open_child(interaction):
            pass

        from cascadeui.views.layout import StatefulLayoutView

        class _Child(StatefulLayoutView):
            pass

        view = MenuLayoutView(
            interaction=_make_interaction(),
            categories=[
                {"label": "First", "view": _Child, "callback": open_child},
                {"label": "Second", "view": _Child, "callback": open_child},
            ],
        )
        _attach_message(view)
        _give_auto_back(view)
        back_row = view._auto_back_item
        assert back_row in list(view.children)

        view.build_ui()

        assert back_row in list(view.children)

    def test_menu_view_v1(self):
        async def open_child(interaction):
            pass

        from cascadeui.views.view import StatefulView

        class _Child(StatefulView):
            pass

        view = MenuView(
            interaction=_make_interaction(),
            categories=[
                {"label": "First", "view": _Child, "callback": open_child},
                {"label": "Second", "view": _Child, "callback": open_child},
            ],
        )
        _attach_message(view)
        _give_auto_back(view)
        back_btn = view._auto_back_item
        assert back_btn in list(view.children)

        view.build_ui()

        assert back_btn in list(view.children)

    def test_roles_layout_view(self):
        # ``RolesLayoutView`` declares ``categories`` as a class attribute
        # (validated in ``__init_subclass__``), not a constructor kwarg.
        class _Roles(RolesLayoutView):
            categories = [
                RoleCategory(name="Colors", roles={"Red": 111, "Blue": 222}),
            ]

        view = _Roles(interaction=_make_interaction())
        _attach_message(view)
        _give_auto_back(view)
        back_row = view._auto_back_item
        assert back_row in list(view.children)

        view.build_ui()

        assert back_row in list(view.children)


class TestRestoreHelperIdempotency:
    """``_restore_navigation_artifacts`` must be safe to call from any
    rebuild context, including views that were never pushed.
    """

    def test_no_op_when_back_item_unset(self):
        """A view that never went through push() has no _auto_back_item.
        The helper must short-circuit cleanly, not raise AttributeError.
        """
        view = PaginatedLayoutView(
            interaction=_make_interaction(),
            pages=[[TextDisplay("A")]],
        )
        # Sanity: no back item registered.
        assert getattr(view, "_auto_back_item", None) is None

        # Should not raise.
        view._restore_navigation_artifacts()

    def test_no_double_add_when_already_present(self):
        """Calling the helper twice must not duplicate the back item in
        the children list.
        """
        view = PaginatedLayoutView(
            interaction=_make_interaction(),
            pages=[[TextDisplay("A")]],
        )
        _give_auto_back(view)
        back_row = view._auto_back_item
        count_before = list(view.children).count(back_row)
        assert count_before == 1

        view._restore_navigation_artifacts()
        view._restore_navigation_artifacts()

        count_after = list(view.children).count(back_row)
        assert count_after == 1


async def _noop(interaction):
    pass


class _AlwaysEqual(TextDisplay):
    """A user item whose ``__eq__`` calls any other object equal."""

    def __eq__(self, other):
        return True

    __hash__ = TextDisplay.__hash__


class _Screen(StatefulLayoutView):
    """A plain V2 screen whose build_ui() clears and rebuilds the tree."""

    auto_back_button = True
    extra = None
    # Lines added below the text and the Go row (three components); 36 fills
    # the message to 39 of Discord's 40, one short of Back's row.
    fill = 0

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.renders = 0
        self.build_ui()

    def build_ui(self):
        # The text changes on every render, so a redraw always ships an edit.
        self.renders += 1
        self.clear_items()
        self.add_item(TextDisplay(f"{type(self).__name__} {self.renders}"))
        self.add_item(ActionRow(StatefulButton(label="Go", callback=_noop)))
        if self.extra is not None:
            self.add_item(self.extra("odd"))
        for line in range(self.fill):
            self.add_item(TextDisplay(f"line {line}"))


class _V1Screen(StatefulView):
    auto_back_button = True
    row_4_full = False

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.build_ui()

    def build_ui(self):
        self.clear_items()
        self.add_item(StatefulButton(label="Go", callback=_noop))
        if self.row_4_full:
            for slot in range(5):
                self.add_item(StatefulButton(label=f"Slot {slot}", row=4, callback=_noop))
        return {"embed": discord.Embed(title="Screen")}


def _backs(view) -> list:
    return [i for i in view.walk_children() if getattr(i, "_cascadeui_back_button", False)]


async def _pushed(screen_cls):
    root = screen_cls(interaction=_make_interaction(user_id=1, guild_id=100))
    await root.send()
    return await root.push(type("Child", (screen_cls,), {}))


class TestBackButtonFollowsThePushedView:
    """``auto_back_button`` keeps Back on any view that has somewhere to go back to.

    Only the patterns put it back after their own rebuild, so a plain view's
    ``build_ui()`` redraw stranded the person on the pushed screen, and a pop
    to a view that was itself pushed rebuilt it with no Back at all.
    """

    @pytest.mark.parametrize("screen", [_Screen, _V1Screen], ids=["v2", "v1"])
    async def test_a_plain_views_redraw_keeps_its_back(self, screen):
        child = await _pushed(screen)
        shipped = snapshot_edits(child)

        await child.on_state_changed(child.state_store.state)

        assert len(_backs(child)) == 1
        assert shipped and shipped[-1]["buttons"] == [False, False]

    async def test_a_pop_to_a_view_that_is_itself_pushed_keeps_its_back(self):
        middle = await _pushed(_Screen)
        top = await middle.push(type("Top", (_Screen,), {}))

        back_to_middle = await top.pop()

        assert back_to_middle._nav_stack
        assert [b.disabled for b in _backs(back_to_middle)] == [False]

    async def test_a_pop_to_the_root_shows_no_back(self):
        child = await _pushed(_Screen)

        root = await child.pop()

        assert root._nav_stack == []
        assert _backs(root) == []

    async def test_an_item_that_calls_everything_equal_does_not_hide_the_missing_back(self):
        child = await _pushed(type("WithOddItem", (_Screen,), {"extra": _AlwaysEqual}))

        await child.on_state_changed(child.state_store.state)

        assert len(_backs(child)) == 1

    async def test_turning_auto_back_button_off_leaves_back_out_of_the_next_rebuild(self):
        child = await _pushed(_Screen)
        child.set_class_attribute("auto_back_button", False)

        await child.on_state_changed(child.state_store.state)

        assert _backs(child) == []

    async def test_a_stopped_view_gets_no_back_put_back(self):
        child = await _pushed(_Screen)
        child.build_ui()
        child.stop()

        await child.refresh()

        assert _backs(child) == []

    async def test_an_armed_view_gets_no_back_beside_its_continue_button(self):
        """The armed panel is the Continue button alone; the render seams'
        restore must not add Back beside it."""

        class _Armed(_Screen):
            auto_continue_button = True

        view = _Armed(interaction=_make_interaction())
        _give_auto_back(view)
        _attach_message(view)
        await view.refresh()
        await arm(view)
        forget_screen(view)

        await view.refresh()

        assert _backs(view) == []
        buttons = [b.label for b in view.walk_children() if isinstance(b, discord.ui.Button)]
        assert buttons == [view.continue_button_label]

    async def test_a_full_v2_tree_renders_without_back_and_warns_once(self, monkeypatch, caplog):
        monkeypatch.setattr(_navigation, "_back_without_room_warned", set())

        with caplog.at_level(logging.WARNING, logger="cascadeui.views._navigation"):
            child = await _pushed(type("Full", (_Screen,), {"fill": 36}))
            shipped = snapshot_edits(child)
            await child.on_state_changed(child.state_store.state)
            await child.on_state_changed(child.state_store.state)

        assert _backs(child) == []
        assert len(shipped) == 2
        warned = [
            r
            for r in caplog.records
            if r.name == "cascadeui.views._navigation" and "auto Back" in r.getMessage()
        ]
        assert len(warned) == 1
        assert "auto_back_button = False" in warned[0].getMessage()

    async def test_a_full_row_4_moves_a_v1_back_to_a_row_with_room(self):
        child = await _pushed(type("Crowded", (_V1Screen,), {"row_4_full": True}))
        shipped = snapshot_edits(child)

        await child.on_state_changed(child.state_store.state)

        [back] = _backs(child)
        assert back._rendered_row == 0
        assert shipped and shipped[-1]["buttons"].count(False) == 7

        child.row_4_full = False
        await child.on_state_changed(child.state_store.state)

        [back] = _backs(child)
        assert back._rendered_row == 4

    async def test_a_pop_to_a_view_with_no_room_lands_without_back(self, monkeypatch):
        monkeypatch.setattr(_navigation, "_back_without_room_warned", set())
        middle = await _pushed(_Screen)
        top = await middle.push(type("Top", (_Screen,), {}))
        type(middle).fill = 36

        back_to_middle = await top.pop()

        assert type(back_to_middle) is type(middle)
        assert back_to_middle._nav_stack
        assert _backs(back_to_middle) == []
