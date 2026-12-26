"""Tests for TabView / TabLayoutView customization and parity."""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest
from discord.ui import Container, TextDisplay
from helpers import make_interaction as _make_interaction
from helpers import owe_redraw
from helpers import snapshot_edits as _snapshot_edits

from cascadeui import RenderOutcome, StatefulButton, StatefulView
from cascadeui.state.singleton import get_store
from cascadeui.views.patterns import TabLayoutView
from cascadeui.views.patterns.tabs import TabView


async def _builder():
    return [Container(TextDisplay("content"))]


async def _noop(interaction):
    return None


# // ========================================( Button style validation )======================================== // #


class TestTabStyleValidation:
    """Invalid tab button styles raise at class definition time."""

    def test_invalid_style_raises_at_definition(self):
        with pytest.raises(TypeError, match="must be a discord.ButtonStyle"):

            class BadTabs(TabLayoutView):
                active_tab_style = "primary"  # str, not enum

    def test_valid_styles_accepted(self):
        class GoodTabs(TabLayoutView):
            active_tab_style = discord.ButtonStyle.success
            inactive_tab_style = discord.ButtonStyle.danger

        assert GoodTabs.active_tab_style is discord.ButtonStyle.success

    @pytest.mark.parametrize("cls", [TabView, TabLayoutView])
    @pytest.mark.parametrize(
        "builder", [5, "x", lambda interaction: []], ids=["int", "str", "takes-an-argument"]
    )
    def test_a_builder_that_cannot_be_called_with_nothing_is_refused(self, cls, builder):
        """The builder runs only when its tab renders, so a wrong one raised
        from inside the library on the send or the first click on that tab."""
        store = get_store()
        before = set(store._view_subscriptions)

        with pytest.raises(TypeError, match=rf"{cls.__name__}: tab 'B' needs a builder callable"):
            cls(interaction=_make_interaction(), tabs={"A": lambda: [], "B": builder})

        assert set(store._view_subscriptions) == before

    def test_the_refusal_shows_the_builder_and_the_fix(self):
        """It printed the function's repr, an address, with no Fix line as the
        other callable refusals give."""

        def per_row(row):
            return []

        with pytest.raises(TypeError) as caught:
            TabLayoutView(interaction=_make_interaction(), tabs={"A": per_row})

        message = str(caught.value)
        assert "per_row(row)" in message
        assert "Fix: the builder is called with no arguments" in message
        assert " at 0x" not in message

    @pytest.mark.parametrize("cls", [TabView, TabLayoutView])
    def test_sync_and_async_builders_are_both_accepted(self, cls):
        async def later():
            return []

        view = cls(interaction=_make_interaction(), tabs={"A": lambda: [], "B": later})
        assert list(view._tabs) == ["A", "B"]


# // ========================================( Style application )======================================== // #


class TestTabStyleApplication:
    """Custom active/inactive tab styles apply to generated buttons."""

    async def test_initial_styles_follow_customization(self):
        class ThemedTabs(TabLayoutView):
            active_tab_style = discord.ButtonStyle.success
            inactive_tab_style = discord.ButtonStyle.secondary

        view = ThemedTabs(
            interaction=_make_interaction(),
            tabs={"A": _builder, "B": _builder, "C": _builder},
        )

        assert view._tab_buttons[0].style is discord.ButtonStyle.success
        assert view._tab_buttons[1].style is discord.ButtonStyle.secondary
        assert view._tab_buttons[2].style is discord.ButtonStyle.secondary

    async def test_styles_mutate_on_switch(self):
        view = TabLayoutView(
            interaction=_make_interaction(),
            tabs={"A": _builder, "B": _builder},
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        view._active_tab = 1
        await view._refresh_tabs()

        assert view._tab_buttons[0].style is discord.ButtonStyle.secondary
        assert view._tab_buttons[1].style is discord.ButtonStyle.primary

    async def test_builder_derives_active_from_cursor(self):
        """The builder styles the active tab from _active_tab, not position 0,
        so a rebuild off a non-zero tab highlights the right button.
        """
        view = TabLayoutView(
            interaction=_make_interaction(),
            tabs={"A": _builder, "B": _builder, "C": _builder},
        )
        view._active_tab = 2
        view._tab_buttons = []
        view.clear_items()
        view._build_tab_buttons()

        assert view._tab_buttons[2].style is discord.ButtonStyle.primary
        assert view._tab_buttons[0].style is discord.ButtonStyle.secondary


class TestTabButtonDerivationV1:
    """V1 TabView's builder styles the active tab from _active_tab, mirroring
    the V2 fix. The two builders are independent implementations, so the V1
    path needs its own coverage.
    """

    def test_v1_builder_derives_active_from_cursor(self):
        view = TabView(
            interaction=_make_interaction(),
            tabs={"A": _builder, "B": _builder, "C": _builder},
        )
        view._active_tab = 2
        view._tab_buttons = []
        view.clear_items()
        view._build_tab_buttons()

        assert view._tab_buttons[2].style is view.active_tab_style
        assert view._tab_buttons[0].style is view.inactive_tab_style


# // ========================================( on_tab_switched hook )======================================== // #


class TestOnTabSwitchedHook:
    """on_tab_switched hook fires on tab change and defaults to no-op."""

    async def test_default_hook_is_noop(self):
        """Default hook must not raise or mutate state."""
        view = TabLayoutView(
            interaction=_make_interaction(),
            tabs={"A": _builder, "B": _builder},
        )
        result = await view.on_tab_switched(0)
        assert result is None

    async def test_raising_hook_leaves_the_tab_as_it_was(self):
        """The tab drawn over a failed load would show the last tab's data."""

        class RaisingTabs(TabLayoutView):
            async def on_tab_switched(self, index):
                raise RuntimeError("boom")

        from cascadeui.testing import stub_interaction

        view = RaisingTabs(
            interaction=stub_interaction(),
            tabs={"A": _builder, "B": _builder},
        )
        message = await view.send()

        with pytest.raises(RuntimeError, match="boom"):
            await view.show_tab(1)

        assert view._active_tab == 0
        assert message.edits == []

    async def test_hook_fires_on_show_tab(self):
        calls = []

        class TrackedTabs(TabLayoutView):
            async def on_tab_switched(self, index):
                calls.append(index)

        view = TrackedTabs(
            interaction=_make_interaction(),
            tabs={"A": _builder, "B": _builder},
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await view.show_tab("B")

        assert calls == [1]

    @pytest.mark.parametrize("cls", [TabView, TabLayoutView])
    async def test_the_old_name_warns_and_opens_the_tab(self, cls):
        """Published code passes the tab by position or as ``name=``."""
        view = cls(tabs={"A": lambda: None, "B": lambda: None}, user_id=1, guild_id=2)
        view.refresh = AsyncMock()

        with pytest.warns(DeprecationWarning, match=r"switch_tab\(\) .* call show_tab\(\) instead"):
            await view.switch_tab("B")
        assert (view.active_tab, view.current_tab, view.tab_count) == ("B", 1, 2)
        with pytest.warns(DeprecationWarning, match="show_tab"):
            await view.switch_tab(name="A", notify=False)
        assert view.current_tab == 0

    async def test_an_override_of_the_old_name_is_called_through_the_new_one(self):
        opened = []
        with pytest.warns(DeprecationWarning, match=r"rename it show_tab\(\)"):

            class Legacy(TabLayoutView):
                async def switch_tab(self, name, *, notify=True):
                    opened.append(name)

        await Legacy(tabs={"A": lambda: None}, user_id=1, guild_id=2).show_tab("A")
        assert opened == ["A"]

    async def test_a_subclass_with_its_own_current_tab_keeps_it(self):
        """A plain property would refuse the assignment a 4.2 bot already makes."""

        class Panel(TabLayoutView):
            tab_count = 9

            def __init__(self, **kwargs):
                super().__init__(tabs={"A": lambda: None, "B": lambda: None}, **kwargs)
                self.current_tab = "mine"

        view = Panel(user_id=1, guild_id=2)
        view.refresh = AsyncMock()
        await view.show_tab("B")
        assert (view.current_tab, view.tab_count, view.active_tab) == ("mine", 9, "B")

    async def test_show_tab_without_notify_renders_without_the_hook(self):
        calls = []

        class TrackedTabs(TabLayoutView):
            async def on_tab_switched(self, index):
                calls.append(index)

        view = TrackedTabs(
            interaction=_make_interaction(),
            tabs={"A": _builder, "B": _builder},
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await view.show_tab("B", notify=False)

        assert calls == []
        assert view._active_tab == 1
        assert view._message.edit.called

    @pytest.mark.parametrize("cls", [TabView, TabLayoutView], ids=["V1", "V2"])
    async def test_a_click_on_the_open_tab_draws_it_again_without_the_hook(self, cls):
        """Nothing moved, so the hook that reports a switch stays quiet; the tab
        is still drawn again. It ran as a switch, so a visit count grew on
        every click of the tab already open."""
        calls, drawn = [], []

        class Tracked(cls):
            async def on_tab_switched(self, index):
                calls.append(index)

        def builder():
            drawn.append(1)
            return discord.Embed(title="t") if cls is TabView else [Container(TextDisplay("t"))]

        view = Tracked(interaction=_make_interaction(), tabs={"A": builder, "B": builder})
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await view._make_switch_callback(0)(_make_interaction())
        await view.show_tab("A")
        assert calls == []
        assert len(drawn) == 2

        await view.show_tab("B")
        assert calls == [1]

    @pytest.mark.parametrize("cls", [TabView, TabLayoutView], ids=["V1", "V2"])
    async def test_show_tab_takes_the_index_its_hook_reports(self, cls):
        """show_tab(1) raised "Tab '1' not found" while show_step(1) and show_page(1) worked."""
        calls = []

        class Tracked(cls):
            async def on_tab_switched(self, index):
                calls.append(index)

        def builder():
            return discord.Embed(title="t") if cls is TabView else [Container(TextDisplay("t"))]

        view = Tracked(interaction=_make_interaction(), tabs={"A": builder, "B": builder})
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await view.show_tab(1)
        assert calls == [1] and view.active_tab == "B"

        with pytest.raises(
            ValueError, match=r"show_tab: tab 2 is out of range; this view has tabs 0 to 1"
        ):
            await view.show_tab(2)
        for wrong in (True, None, 1.0):
            with pytest.raises(
                TypeError, match=r"show_tab: tab must be an int index or a tab name"
            ):
                await view.show_tab(wrong)
        with pytest.raises(ValueError, match=r"show_tab: no tab is named 'C'"):
            await view.show_tab("C")
        assert calls == [1] and view.active_tab == "B"


# // ========================================( V2 button identity parity )======================================== // #


class TestTabLayoutButtonIdentity:
    """V2 variant must mutate buttons in place, not rebuild them."""

    async def test_button_identity_stable_across_refresh(self):
        view = TabLayoutView(
            interaction=_make_interaction(),
            tabs={"A": _builder, "B": _builder, "C": _builder},
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        ids_before = [id(b) for b in view._tab_buttons]
        row_ids = [id(r) for r in view._tab_rows]

        view._active_tab = 2
        await view._refresh_tabs()

        ids_after = [id(b) for b in view._tab_buttons]
        assert ids_before == ids_after
        assert [id(r) for r in view._tab_rows] == row_ids


# // ========================================( Multi-row spill )======================================== // #


class TestTabLayoutRowSpill:
    """Tab buttons must chunk into multiple ActionRows past five tabs.

    Discord caps ``ActionRow`` at five interactive children, so
    a six-tab ``TabLayoutView`` has to spill into a second row.
    """

    def test_three_tabs_one_row(self):
        view = TabLayoutView(
            interaction=_make_interaction(),
            tabs={"A": _builder, "B": _builder, "C": _builder},
        )
        assert len(view._tab_rows) == 1
        assert len(view._tab_rows[0].children) == 3

    def test_five_tabs_one_row(self):
        tabs = {name: _builder for name in "ABCDE"}
        view = TabLayoutView(interaction=_make_interaction(), tabs=tabs)
        assert len(view._tab_rows) == 1
        assert len(view._tab_rows[0].children) == 5

    def test_six_tabs_two_rows(self):
        tabs = {name: _builder for name in "ABCDEF"}
        view = TabLayoutView(interaction=_make_interaction(), tabs=tabs)
        assert len(view._tab_rows) == 2
        assert len(view._tab_rows[0].children) == 5
        assert len(view._tab_rows[1].children) == 1

    def test_ten_tabs_two_full_rows(self):
        tabs = {f"tab{i}": _builder for i in range(10)}
        view = TabLayoutView(interaction=_make_interaction(), tabs=tabs)
        assert len(view._tab_rows) == 2
        assert len(view._tab_rows[0].children) == 5
        assert len(view._tab_rows[1].children) == 5

    async def test_callback_routes_correctly_across_rows(self):
        """Button index 7 (second row) must still flip ``_active_tab`` to 7."""
        tabs = {f"tab{i}": _builder for i in range(8)}
        view = TabLayoutView(interaction=_make_interaction(), tabs=tabs)
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        # The 8th button lives on the second row at position 2.
        target = view._tab_buttons[7]
        mock_interaction = _make_interaction()
        await target.callback(mock_interaction)

        assert view._active_tab == 7


# // ========================================( Tab overflow validation )======================================== // #


class TestTabOverflowValidation:
    """Static validation of ``tab_overflow_policy`` at class-definition time."""

    def test_unknown_preset_rejected(self):
        with pytest.raises(ValueError, match="not a valid preset"):

            class BadPreset(TabLayoutView):
                tab_overflow_policy = "squish"

    def test_empty_tuple_rejected(self):
        with pytest.raises(ValueError, match="at least one row width"):

            class EmptyTuple(TabLayoutView):
                tab_overflow_policy = ()

    def test_tuple_with_zero_rejected(self):
        with pytest.raises(ValueError, match="row widths must be >= 1"):

            class ZeroTuple(TabLayoutView):
                tab_overflow_policy = (3, 0, 2)

    def test_tuple_with_negative_rejected(self):
        with pytest.raises(ValueError, match="row widths must be >= 1"):

            class NegTuple(TabLayoutView):
                tab_overflow_policy = (3, -1)

    def test_tuple_width_over_five_rejected(self):
        with pytest.raises(ValueError, match="at most 5 buttons"):

            class OverWide(TabLayoutView):
                tab_overflow_policy = (6, 1)

    def test_tuple_length_over_five_rejected_on_v1(self):
        with pytest.raises(ValueError, match=r"has 6 rows; .*at most 5 component rows in a V1"):

            class OverTall(TabView):
                tab_overflow_policy = (1, 1, 1, 1, 1, 1)

    def test_tuple_length_over_five_accepted_on_v2(self):
        """A V2 message has no row limit; the policy refused six rows anyway."""

        class Tall(TabLayoutView):
            tab_overflow_policy = (1, 1, 1, 1, 1, 1)

        assert Tall.tab_overflow_policy == (1, 1, 1, 1, 1, 1)

    def test_non_int_tuple_entry_rejected(self):
        with pytest.raises(TypeError, match="must be integers"):

            class FloatTuple(TabLayoutView):
                tab_overflow_policy = (3.0, 2)

    def test_bool_tuple_entry_rejected(self):
        with pytest.raises(TypeError, match="must be integers"):

            class BoolTuple(TabLayoutView):
                tab_overflow_policy = (True, 2)

    def test_wrong_type_rejected(self):
        with pytest.raises(TypeError, match="must be a preset string"):

            class ListPolicy(TabLayoutView):
                tab_overflow_policy = [3, 3]

    def test_valid_preset_accepted(self):
        class Balanced(TabLayoutView):
            tab_overflow_policy = "balance"

        assert Balanced.tab_overflow_policy == "balance"

    def test_valid_tuple_accepted(self):
        class Fixed(TabLayoutView):
            tab_overflow_policy = (2, 3)

        assert Fixed.tab_overflow_policy == (2, 3)


# // ========================================( Tab overflow policy behavior )======================================== // #


class TestTabOverflowPolicy:
    """Row splitting honors the declared policy at build time."""

    def _tabs(self, n: int):
        return {f"tab{i}": _builder for i in range(n)}

    def test_fill_preset_six_tabs_five_one(self):
        view = TabLayoutView(interaction=_make_interaction(), tabs=self._tabs(6))
        widths = [len(r.children) for r in view._tab_rows]
        assert widths == [5, 1]

    def test_balance_preset_six_tabs_three_three(self):
        class Balanced(TabLayoutView):
            tab_overflow_policy = "balance"

        view = Balanced(interaction=_make_interaction(), tabs=self._tabs(6))
        widths = [len(r.children) for r in view._tab_rows]
        assert widths == [3, 3]

    def test_balance_preset_seven_tabs_four_three(self):
        class Balanced(TabLayoutView):
            tab_overflow_policy = "balance"

        view = Balanced(interaction=_make_interaction(), tabs=self._tabs(7))
        widths = [len(r.children) for r in view._tab_rows]
        assert widths == [4, 3]

    def test_pin_first_six_tabs_one_five(self):
        class PinFirst(TabLayoutView):
            tab_overflow_policy = "pin_first"

        view = PinFirst(interaction=_make_interaction(), tabs=self._tabs(6))
        widths = [len(r.children) for r in view._tab_rows]
        assert widths == [1, 5]

    def test_pin_last_six_tabs_five_one(self):
        class PinLast(TabLayoutView):
            tab_overflow_policy = "pin_last"

        view = PinLast(interaction=_make_interaction(), tabs=self._tabs(6))
        widths = [len(r.children) for r in view._tab_rows]
        assert widths == [5, 1]

    def test_pin_last_seven_tabs_differs_from_fill(self):
        """At N=7, pin_last = [5,1,1] while fill = [5,2]."""

        class PinLast(TabLayoutView):
            tab_overflow_policy = "pin_last"

        pin_view = PinLast(interaction=_make_interaction(), tabs=self._tabs(7))
        fill_view = TabLayoutView(interaction=_make_interaction(), tabs=self._tabs(7))
        assert [len(r.children) for r in pin_view._tab_rows] == [5, 1, 1]
        assert [len(r.children) for r in fill_view._tab_rows] == [5, 2]

    def test_tuple_exact_match(self):
        class Fixed(TabLayoutView):
            tab_overflow_policy = (3, 3)

        view = Fixed(interaction=_make_interaction(), tabs=self._tabs(6))
        widths = [len(r.children) for r in view._tab_rows]
        assert widths == [3, 3]

    def test_tuple_asymmetric(self):
        class Fixed(TabLayoutView):
            tab_overflow_policy = (1, 5)

        view = Fixed(interaction=_make_interaction(), tabs=self._tabs(6))
        widths = [len(r.children) for r in view._tab_rows]
        assert widths == [1, 5]

    async def test_a_v2_layout_of_more_than_five_rows_renders(self):
        """The five-row limit is a V1 message's; a V2 message has only its
        40-component cap."""

        class SixRows(TabLayoutView):
            tab_overflow_policy = (1, 1, 1, 1, 1, 1)

        view = SixRows(interaction=_make_interaction(), tabs=self._tabs(6))
        await view.on_load()

        rows = [c for c in view.children if isinstance(c, discord.ui.ActionRow)]
        assert [len(row.children) for row in rows] == [1] * 6

    def test_tuple_short_declaration_greedy_fills(self, caplog):
        class ShortTuple(TabLayoutView):
            tab_overflow_policy = (2, 2)

        with caplog.at_level(logging.WARNING, logger="cascadeui.views.patterns.tabs"):
            view = ShortTuple(interaction=_make_interaction(), tabs=self._tabs(7))

        widths = [len(r.children) for r in view._tab_rows]
        assert widths == [2, 2, 3]
        assert any("packed via fill" in rec.message for rec in caplog.records)

    def test_tuple_long_declaration_drops_trailing(self, caplog):
        class LongTuple(TabLayoutView):
            tab_overflow_policy = (3, 3, 3)

        with caplog.at_level(logging.WARNING, logger="cascadeui.views.patterns.tabs"):
            view = LongTuple(interaction=_make_interaction(), tabs=self._tabs(5))

        widths = [len(r.children) for r in view._tab_rows]
        assert widths == [3, 2]
        assert any("trailing row widths dropped" in rec.message for rec in caplog.records)


# // ========================================( V1 / V2 parity ) ======================================== // #


class TestTabOverflowParity:
    """V1 and V2 produce the same row shape for the same tab_overflow_policy."""

    def test_v1_balance_six_tabs_three_three(self):
        class V1Balanced(TabView):
            tab_overflow_policy = "balance"

        tabs = {f"tab{i}": _builder for i in range(6)}
        view = V1Balanced(interaction=_make_interaction(), tabs=tabs)
        rows_by_index: dict[int, int] = {}
        for button in view._tab_buttons:
            rows_by_index[button.row] = rows_by_index.get(button.row, 0) + 1
        widths = [rows_by_index[i] for i in sorted(rows_by_index)]
        assert widths == [3, 3]

    def test_v1_six_tabs_default_fill_spans_two_rows(self):
        """V1 previously hardcoded row=0 for every tab button; with
        ``build_tab_rows`` it now respects the ActionRow cap."""
        tabs = {f"tab{i}": _builder for i in range(6)}
        view = TabView(interaction=_make_interaction(), tabs=tabs)
        rows_by_index: dict[int, int] = {}
        for button in view._tab_buttons:
            rows_by_index[button.row] = rows_by_index.get(button.row, 0) + 1
        widths = [rows_by_index[i] for i in sorted(rows_by_index)]
        assert widths == [5, 1]


# // ========================================( The rows build_tab_rows() returns )======================================== // #


def _row_widths(view):
    if isinstance(view, TabLayoutView):
        return [len(row.children) for row in view._tab_rows]
    rows: dict[int, int] = {}
    for button in view._tab_buttons:
        rows[button.row] = rows.get(button.row, 0) + 1
    return [rows[i] for i in sorted(rows)]


class TestBuildTabRowsIsChecked:
    """The rows are checked before any tab is laid out, naming the hook or the tabs.

    A sixth button in a row or a sixth V1 row raised from inside discord.py
    naming neither, a flat list failed while unpacking a button, a tab left
    out of every row had no button to open it, and an empty V2 row reached
    Discord as an empty action row. An empty V1 row leaves that row free, as
    discord.py does.
    """

    SHAPES = [
        ("six-in-a-row", lambda b: [b[:6], b[6:]], ValueError, r"put 6 tabs in row 0"),
        ("flat-list", lambda b: b, TypeError, r"returned a button where row 0 belongs"),
        ("tab-left-out", lambda b: [b[:2], b[3:]], ValueError, r"left out the tab\(s\) 'T2'"),
        ("tab-twice", lambda b: [b[:3], b[2:5], b[5:]], ValueError, r"put the tab 'T2' in two"),
        (
            "not-a-tab-button",
            lambda b: [b[:4] + [discord.ui.Button(label="x")], b[4:]],
            ValueError,
            r"put the Button 'x' in row 0",
        ),
        ("None", lambda b: None, TypeError, r"returned NoneType, where a list belongs"),
    ]

    @pytest.mark.parametrize("cls", [TabView, TabLayoutView], ids=["V1", "V2"])
    @pytest.mark.parametrize(
        "rows, error, match", [s[1:] for s in SHAPES], ids=[s[0] for s in SHAPES]
    )
    def test_a_return_that_cannot_show_every_tab_is_refused(self, cls, rows, error, match):
        Custom = type("Custom", (cls,), {"build_tab_rows": lambda self, b: rows(b)})
        with pytest.raises(error, match=rf"Custom\.build_tab_rows\(\) {match}"):
            Custom(interaction=_make_interaction(), tabs={f"T{i}": _builder for i in range(8)})

    def test_an_empty_v2_row_is_refused(self):
        Custom = type("Custom", (TabLayoutView,), {"build_tab_rows": lambda self, b: [[], b]})
        with pytest.raises(ValueError, match=r"returned row 0 empty, and Discord refuses"):
            Custom(interaction=_make_interaction(), tabs={f"T{i}": _builder for i in range(4)})

    def test_an_empty_v1_row_is_left_free(self):
        Custom = type("Custom", (TabView,), {"build_tab_rows": lambda self, b: [[], b[:5], b[5:]]})
        view = Custom(interaction=_make_interaction(), tabs={f"T{i}": _builder for i in range(8)})
        assert sorted({button.row for button in view._tab_buttons}) == [1, 2]

        # The empty row still counts toward the five a V1 message holds.
        Six = type("Six", (TabView,), {"build_tab_rows": lambda self, b: [[], *([x] for x in b)]})
        with pytest.raises(ValueError, match=r"Six\.build_tab_rows\(\) returned 6 rows"):
            Six(interaction=_make_interaction(), tabs={f"T{i}": _builder for i in range(5)})

    @pytest.mark.parametrize("cls", [TabView, TabLayoutView], ids=["V1", "V2"])
    def test_rows_of_any_iterable_are_laid_out(self, cls):
        def in_fours(self, buttons):
            return (iter(buttons[i : i + 4]) for i in range(0, len(buttons), 4))

        Custom = type("Custom", (cls,), {"build_tab_rows": in_fours})
        view = Custom(interaction=_make_interaction(), tabs={f"T{i}": _builder for i in range(8)})
        assert _row_widths(view) == [4, 4]

    def test_a_v1_view_that_needs_six_rows_is_refused_naming_the_tabs(self):
        with pytest.raises(ValueError, match=r"'fill' lays the 26 tabs out in 6 rows"):
            TabView(interaction=_make_interaction(), tabs={f"T{i}": _builder for i in range(26)})

        class PinFirst(TabView):
            tab_overflow_policy = "pin_first"

        with pytest.raises(ValueError, match=r"'pin_first' lays the 25 tabs out in 6 rows"):
            PinFirst(interaction=_make_interaction(), tabs={f"T{i}": _builder for i in range(25)})

        view = TabView(interaction=_make_interaction(), tabs={f"T{i}": _builder for i in range(25)})
        assert _row_widths(view) == [5, 5, 5, 5, 5]

    def test_a_v1_layout_set_later_that_needs_six_rows_keeps_the_old_one(self):
        view = TabView(interaction=_make_interaction(), tabs={f"T{i}": _builder for i in range(7)})

        with pytest.raises(ValueError, match=r"lays the 7 tabs out in 6 rows"):
            view.set_class_attribute("tab_overflow_policy", (1, 1, 1, 1, 1))

        assert view.tab_overflow_policy == "fill"
        assert _row_widths(view) == [5, 2]

    async def test_a_v1_layout_refused_when_set_is_not_set_again_by_pop(self):
        """The refused value stayed in what pop() sets on the view it
        rebuilds, so returning to the view raised the same error."""

        class Tabs(TabView):
            def build_extra_items(self):
                for i in range(4):
                    self.add_item(StatefulButton(label=f"X{i}", callback=_noop, row=1))

        async def page():
            return discord.Embed(description="tab")

        view = Tabs(interaction=_make_interaction(), tabs={name: page for name in "ABCDEF"})
        await view.send()

        with pytest.raises(ValueError, match=r"tab_overflow_policy 'balance' puts a tab on a row"):
            view.set_class_attribute("tab_overflow_policy", "balance")

        assert "tab_overflow_policy" not in view._class_overrides
        child = await view.push(StatefulView, interaction=_make_interaction())
        back = await child.pop(interaction=_make_interaction())
        assert type(back) is Tabs
        assert back.tab_overflow_policy == "fill"

    async def test_a_v1_layout_set_later_keeps_the_tabs_ahead_of_a_rowless_extra(self):
        """Laid out again, the tabs went behind an item build_extra_items()
        had put on their row, so the row read Help, A, B."""

        class Tabs(TabView):
            def build_extra_items(self):
                self.add_item(StatefulButton(label="Help", callback=_noop))

        view = Tabs(interaction=_make_interaction(), tabs={"A": _builder, "B": _builder})
        before = [c.get("label") for c in view.to_components()[0]["components"]]

        view.set_class_attribute("tab_overflow_policy", "balance")

        after = [c.get("label") for c in view.to_components()[0]["components"]]
        assert before == after == ["A", "B", "Help"]


# // ========================================( Composites inside tabs )======================================== // #


class TestCompositesInsideTabs:
    """V2 stateful composites re-render correctly when placed inside a tab.

    A ``TabLayoutView`` rebuilds its active tab through ``_refresh_tabs``,
    not ``build_ui``/``on_load``. The shared ``_rerender_host`` probe must
    recognize that seam so a ``Collapsible`` (or ``PaginatedRegion``) click
    inside a tab rebuilds the tab instead of refreshing a stale tree.
    """

    async def test_collapsible_toggle_rebuilds_tab(self):
        from cascadeui import Collapsible, card

        class DemoTabs(TabLayoutView):
            owner_only = False

            def __init__(self, **kwargs):
                self.box = Collapsible(
                    label="More",
                    expanded_label="Less",
                    reveal=lambda: TextDisplay("REVEALED"),
                )
                super().__init__(tabs={"T": self.build_t}, **kwargs)

            async def build_t(self):
                return [card("## Tab", *self.box.render(self))]

        view = DemoTabs(interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        await view._refresh_tabs()  # initial build, collapsed

        def has_revealed():
            return any(
                isinstance(c, TextDisplay) and "REVEALED" in (c.content or "")
                for c in view.walk_children()
            )

        assert has_revealed() is False
        await view.box._toggle(_make_interaction())  # internal composite toggle
        assert has_revealed() is True  # the tab was rebuilt via _refresh_tabs


class TestTabViewInitialRender:
    """V1 tab content reaches the first message, not just the pop edit."""

    async def test_send_ships_the_active_tab_embed(self):
        """Tab builders are async, so only send() can put them on the message.

        The tab row is added in __init__ and always ships; the embed is the
        content. Without it the first message is a row of tab buttons over an
        empty body, while a later pop (which routes through
        nav_rebuild) renders correctly.
        """

        async def tab_a():
            return discord.Embed(title="Tab A")

        interaction = _make_interaction()
        view = TabView(interaction=interaction, tabs={"A": tab_a, "B": tab_a})

        await view.send()

        embed = interaction.response.send_message.call_args.kwargs.get("embed")
        assert embed is not None
        assert embed.title == "Tab A"

    async def test_explicit_embed_wins(self):
        """A caller-supplied embed is not replaced by the tab builder."""

        async def tab_a():
            return discord.Embed(title="Tab A")

        interaction = _make_interaction()
        view = TabView(interaction=interaction, tabs={"A": tab_a})

        await view.send(embed=discord.Embed(title="Caller"))

        embed = interaction.response.send_message.call_args.kwargs.get("embed")
        assert embed.title == "Caller"


# // ========================================( redraw (public re-render) )======================================== // #


class TestTabRedraw:
    """redraw() re-renders in place: V1 ships the embed, V2 the tree."""

    @pytest.mark.parametrize("delete", [False, True], ids=["freeze", "delete"])
    async def test_a_reload_whose_tab_finishes_after_the_view_exits(self, delete):
        """A render that found its view closed reported NO_MESSAGE, the
        outcome of a message deleted out from under the view. One that was
        already building ships the finished tab, unless the close deleted
        the message."""
        building, release = asyncio.Event(), asyncio.Event()
        builds = []

        async def tab_a():
            builds.append(True)
            if len(builds) > 1:
                building.set()
                await release.wait()
            return discord.Embed(title="A")

        view = TabView(interaction=_make_interaction(), tabs={"A": tab_a})
        await view.send()
        reload = asyncio.create_task(view.reload())
        await asyncio.wait_for(building.wait(), 2)
        await view.exit(delete_message=delete)
        release.set()

        assert await asyncio.wait_for(reload, 2) == ("closed" if delete else "rendered")

    async def test_a_render_waiting_its_turn_when_the_view_exits_reports_closed(self):
        """A render queued behind a reload that finds its view closed once it
        holds the turn reported NO_MESSAGE, the outcome of a message deleted out
        from under the view, though the view's own exit closed it."""
        building, release = asyncio.Event(), asyncio.Event()
        builds = []

        async def tab_a():
            builds.append(True)
            if len(builds) > 1:
                building.set()
                await release.wait()
            return discord.Embed(title="A")

        view = TabView(interaction=_make_interaction(), tabs={"A": tab_a})
        await view.send()
        reload = asyncio.create_task(view.reload())
        await asyncio.wait_for(building.wait(), 2)
        queued = asyncio.create_task(view._refresh_tabs())
        await asyncio.sleep(0)
        await view.exit(delete_message=False)
        release.set()
        await asyncio.wait_for(reload, 2)

        assert await asyncio.wait_for(queued, 2) == RenderOutcome.CLOSED
        assert len(builds) == 2

    async def test_v1_ships_the_embed(self):
        async def embed_builder():
            return discord.Embed(title="V1 content")

        view = TabView(
            interaction=_make_interaction(),
            tabs={"A": embed_builder, "B": embed_builder},
        )
        view.refresh = AsyncMock()
        await view.redraw()
        embed = view.refresh.call_args.kwargs.get("embed")
        assert embed is not None
        assert embed.title == "V1 content"

    async def test_v2_recomposes_the_active_tab(self):
        state = {"text": "before"}

        async def builder():
            return [Container(TextDisplay(state["text"]))]

        view = TabLayoutView(
            interaction=_make_interaction(),
            tabs={"A": builder, "B": builder},
        )
        view.refresh = AsyncMock()
        state["text"] = "after"
        await view.redraw()
        tree = " ".join(
            getattr(t, "content", "") for t in view.walk_children() if isinstance(t, TextDisplay)
        )
        assert "after" in tree
        view.refresh.assert_awaited()

    async def test_v1_reload_ships_the_embed(self):
        async def eb():
            return discord.Embed(title="reloaded")

        view = TabView(interaction=_make_interaction(), tabs={"A": eb, "B": eb})
        view.refresh = AsyncMock()
        await view.reload()
        embed = view.refresh.call_args.kwargs.get("embed")
        assert embed is not None  # was the empty-kwargs no-op before the fix
        assert embed.title == "reloaded"

    async def test_a_tab_render_waits_for_a_reload_already_rebuilding(self):
        """Both clear and refill the tree around an awaited builder, so running
        side by side they interleaved and shipped duplicated components."""
        builds = {"n": 0}

        async def tab_a():
            builds["n"] += 1
            await asyncio.sleep(0.05 if builds["n"] % 2 else 0.01)
            return TextDisplay(f"A{builds['n']}")

        async def tab_b():
            return TextDisplay("B")

        class Tabs(TabLayoutView):
            def build_extra_items(self):
                self.add_item(
                    discord.ui.ActionRow(discord.ui.Button(label="extra", custom_id="extra_btn"))
                )

        view = Tabs(interaction=_make_interaction(), tabs={"A": tab_a, "B": tab_b})
        await view.on_load()
        message = MagicMock(id=1)
        message.edit = AsyncMock(return_value=message)
        view._message = message

        reloading = asyncio.create_task(view.reload())
        await asyncio.sleep(0)  # the reload has cleared and awaits the builder
        rendering = asyncio.create_task(view.redraw())
        await asyncio.wait_for(asyncio.gather(reloading, rendering), timeout=3)

        ids = [c.custom_id for c in view.walk_children() if getattr(c, "custom_id", None)]
        assert ids.count("extra_btn") == 1
        assert sum(isinstance(c, TextDisplay) for c in view.children) == 1

    @pytest.mark.parametrize(
        "cls, content",
        [
            (TabView, lambda text: discord.Embed(title=text)),
            (TabLayoutView, TextDisplay),
        ],
        ids=["v1", "v2"],
    )
    async def test_tab_renders_that_outlive_an_exit_leave_no_live_controls(self, cls, content):
        """A render whose builder was running when exit() froze the panel, and
        one queued behind it, both shipped live controls onto it afterwards.
        The one already building ships its finished tree with the controls
        the close left, and the queued one never builds."""
        gate = asyncio.Event()
        builds = {"n": 0}

        async def tab_a():
            builds["n"] += 1
            if builds["n"] > 1:
                await gate.wait()
            return content(f"A{builds['n']}")

        async def tab_b():
            return content("B")

        view = cls(interaction=_make_interaction(), tabs={"A": tab_a, "B": tab_b})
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

    async def test_a_tab_render_leaves_an_armed_view_on_its_refresh_button(self):
        """A background update that re-rendered the active tab rebuilt the tree
        over the Continue button, and an armed view drops every notification
        that could put it back."""

        async def tab():
            return TextDisplay("content")

        class Tabs(TabLayoutView):
            auto_continue_button = True

        view = Tabs(interaction=_make_interaction(), tabs={"A": tab, "B": tab}, timeout=None)
        await view.send(ephemeral=True)
        await view._arm_continue_button()
        armed_tree = [c.label for c in view.walk_children() if isinstance(c, discord.ui.Button)]

        await view.redraw()

        assert [c.label for c in view.walk_children() if isinstance(c, discord.ui.Button)] == (
            armed_tree
        )

    async def test_the_first_tab_embed_reads_the_seeded_state(self):
        """The first embed was built before seed_initial_state ran, so a tab
        reading seeded state sent without it."""
        from cascadeui import access_slot, read_slot

        class Tabs(TabView):
            async def seed_initial_state(self, state):
                access_slot(state, "greetings", self.id)["text"] = "seeded"

        holder = {}

        async def overview():
            view = holder["view"]
            text = read_slot(view.state_store.state, "greetings", view.id, "text", default="none")
            return discord.Embed(title=text)

        interaction = _make_interaction()
        view = Tabs(interaction=interaction, tabs={"Overview": overview})
        holder["view"] = view
        await view.send()

        assert interaction.response.send_message.call_args.kwargs["embed"].title == "seeded"

    async def test_explicit_embeds_are_sent_in_place_of_the_active_tab(self):
        """The active tab's embed was added beside them, and discord.py refuses
        ``embed`` and ``embeds`` together."""

        async def tab_a():
            return discord.Embed(title="tab")

        interaction = _make_interaction()
        view = TabView(interaction=interaction, tabs={"A": tab_a})
        mine = [discord.Embed(title="mine")]

        await view.send(embeds=mine)

        sent = interaction.response.send_message.call_args.kwargs
        assert sent["embeds"] is mine
        assert "embed" not in sent

    async def test_a_state_change_during_the_first_tab_build_reaches_the_message(self):
        """A V1 tab view builds its first embed before the message exists. A
        change arriving meanwhile was rendered with nowhere to go, and the
        send then shipped the embed built before it."""
        store = get_store()

        async def bump(action, state):
            return {**state, "application": {**state["application"], "count": 1}}

        store._register_reducer("FIRST_TAB_BUMPED", bump)
        in_build = asyncio.Event()
        gate = asyncio.Event()

        class Tabs(TabView):
            subscribed_actions = {"FIRST_TAB_BUMPED"}

            def state_selector(self, state):
                return state["application"].get("count")

            async def on_state_changed(self, state):
                await self.redraw()

            async def on_pre_send(self, interaction):
                await asyncio.sleep(0.01)  # a permission check against a database
                return True

        async def tab_a():
            count = store.state["application"].get("count", 0)
            if not in_build.is_set():
                in_build.set()
                await gate.wait()
            return discord.Embed(title=f"count={count}")

        view = Tabs(interaction=_make_interaction(), tabs={"A": tab_a})
        send = asyncio.create_task(view.send())
        await asyncio.wait_for(in_build.wait(), timeout=2)
        await store.dispatch("FIRST_TAB_BUMPED", {})
        await store._flush_notifications()
        gate.set()
        await asyncio.wait_for(send, timeout=2)
        await asyncio.wait_for(view.task_manager.wait_tasks(view.id), timeout=2)

        titles = [
            call.kwargs["embed"].title
            for call in view._message.edit.await_args_list
            if "embed" in call.kwargs
        ]
        assert titles[-1:] == ["count=1"]


class TestTabCursorRewindsWhenTheEditNeverLanded:
    """The active tab moves before the repaint, so a dropped edit desyncs them."""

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
        "cls,tabs",
        [
            (
                TabLayoutView,
                {
                    "x": lambda: [TextDisplay("x")],
                    "y": lambda: [TextDisplay("y")],
                    "z": lambda: [TextDisplay("z")],
                },
            ),
            (
                TabView,
                {
                    "x": lambda: discord.Embed(title="x"),
                    "y": lambda: discord.Embed(title="y"),
                    "z": lambda: discord.Embed(title="z"),
                },
            ),
        ],
        ids=["v2", "v1"],
    )
    async def test_a_dropped_switch_leaves_the_cursor_on_the_visible_tab(self, cls, tabs):
        view = cls(tabs=tabs)
        message = self._wire(view)

        message.edit = AsyncMock(side_effect=aiohttp.ClientOSError(104, "reset"))
        await view._make_switch_callback(2)(_make_interaction())
        assert view._active_tab == 0

        message.edit = AsyncMock()
        await view._make_switch_callback(2)(_make_interaction())
        assert view._active_tab == 2

    @pytest.mark.parametrize(
        "cls,tabs",
        [
            (
                TabLayoutView,
                {
                    "x": lambda: [TextDisplay("x")],
                    "y": lambda: [TextDisplay("y")],
                    "z": lambda: [TextDisplay("z")],
                },
            ),
            (
                TabView,
                {
                    "x": lambda: discord.Embed(title="x"),
                    "y": lambda: discord.Embed(title="y"),
                    "z": lambda: discord.Embed(title="z"),
                },
            ),
        ],
        ids=["v2", "v1"],
    )
    async def test_a_refused_switch_leaves_the_cursor_on_the_visible_tab(self, cls, tabs):
        view = cls(tabs=tabs)
        message = self._wire(view)

        message.edit = AsyncMock(
            side_effect=discord.HTTPException(
                MagicMock(status=400, reason="Bad Request"), "Invalid Form Body"
            )
        )
        with pytest.raises(discord.HTTPException):
            await view._make_switch_callback(2)(_make_interaction())
        assert view._active_tab == 0
        assert view._tab_buttons[0].style == view.active_tab_style

        message.edit = AsyncMock()
        await view._make_switch_callback(2)(_make_interaction())
        assert view._active_tab == 2

    async def test_a_tab_whose_builder_raises_leaves_the_cursor_on_the_visible_tab(self):
        def broken():
            raise RuntimeError("database unavailable")

        view = TabLayoutView(tabs={"x": lambda: [TextDisplay("x")], "z": broken})
        message = self._wire(view)

        with pytest.raises(RuntimeError, match="database unavailable"):
            await view._make_switch_callback(1)(_make_interaction())

        assert view._active_tab == 0
        message.edit.assert_not_awaited()
        shown = [c.content for c in view.walk_children() if isinstance(c, TextDisplay)]
        assert "x" in shown

    async def test_a_switch_that_raises_names_the_tab_switched_to(self):
        """The rewind redraws the tab left, which fails too when every tab
        does; its error replaced the first and named the tab left."""
        broken = {"now": False}

        def tab(name):
            def build():
                if broken["now"]:
                    raise RuntimeError(f"cannot draw {name}")
                return [TextDisplay(name)]

            return build

        view = TabLayoutView(tabs={"A": tab("A"), "C": tab("C")})
        self._wire(view)
        broken["now"] = True

        with pytest.raises(RuntimeError, match="cannot draw C"):
            await view._make_switch_callback(1)(_make_interaction())

        assert view._active_tab == 0


# // ========================================( A render that outlasts a close )======================================== // #


class TestATabRenderThatOutlastsAClose:
    """A tab render already building when its view closed shipped nothing,
    while the close had frozen the tab buttons with no content under them.
    The finished tab goes out with the controls as the close left them,
    unless a render asked for after it began has landed or stalled, before
    or after the close. A slow V2 render builds new content: one that
    rebuilt what the freeze showed would have nothing to send."""

    @staticmethod
    async def _closed_mid_build(version, after_close=None, before_close=None):
        building, release = asyncio.Event(), asyncio.Event()
        slow = []

        async def tab_a():
            body = "A body"
            if slow:
                building.set()
                await release.wait()
                body = "A finished"
            if version == "v1":
                return discord.Embed(title="A")
            return [Container(TextDisplay(body))]

        cls = TabView if version == "v1" else TabLayoutView
        view = cls(interaction=_make_interaction(), tabs={"A": tab_a, "B": tab_a})
        await view.send()
        slow.append(True)
        render = asyncio.create_task(view.redraw())
        await asyncio.wait_for(building.wait(), 2)
        if before_close is not None:
            await before_close(view)
        await view.exit(delete_message=False)
        shipped = _snapshot_edits(view)
        if after_close is not None:
            await after_close(view)
        release.set()
        await asyncio.wait_for(render, 2)
        return shipped

    @pytest.mark.parametrize("version", ["v1", "v2"])
    async def test_the_finished_tab_ships_after_the_close(self, version):
        shipped = await self._closed_mid_build(version)

        assert len(shipped) == 1
        if version == "v1":
            assert shipped[0]["embed"].title == "A"
            assert shipped[0]["buttons"] == []  # an exit strips a V1 panel's controls
        else:
            assert "A finished" in shipped[0]["texts"]
            assert shipped[0]["buttons"] and all(shipped[0]["buttons"])

    async def test_a_final_card_sent_after_the_close_is_not_covered(self):
        async def goodbye(view):
            view.clear_items()
            view.add_item(TextDisplay("Goodbye"))
            await view.refresh()

        shipped = await self._closed_mid_build("v2", after_close=goodbye)

        assert [edit["texts"] for edit in shipped] == [["Goodbye"]]

    async def test_a_render_that_landed_before_the_close_is_not_covered(self):
        """A refresh() from another task reached the message after the tab
        began building and before the close. The finished tab is older than
        that edit, so it does not ship over it."""

        async def other_task_render(view):
            view.add_item(TextDisplay("Notice"))
            assert await view.refresh() is RenderOutcome.RENDERED

        shipped = await self._closed_mid_build("v2", before_close=other_task_render)

        assert shipped == []

    async def test_a_v1_tab_keeps_its_embed_when_a_newer_render_set_only_the_tree(self):
        """A bare refresh() from another task covered the tab's tree, and the
        late render then sent nothing at all, so the tab's embed never reached
        the frozen panel."""

        async def tree_only(view):
            view._tab_buttons[1].label = "B (new)"
            assert await view.refresh() is RenderOutcome.RENDERED

        shipped = await self._closed_mid_build("v1", before_close=tree_only)

        assert [edit["embed"].title for edit in shipped if edit["embed"]] == ["A"]

    @pytest.mark.parametrize("lands", [True, False])
    @pytest.mark.parametrize("decides", ["after_the_freeze", "while_the_freeze_is_in_flight"])
    async def test_a_late_tab_yields_to_a_carried_redraw_only_once_it_lands(self, decides, lands):
        """The redraw a close carried for a failed navigation was marked
        before its edit was sent, so a tab render finishing after the close
        declined even when that edit failed, and the panel kept neither."""
        building, release = asyncio.Event(), asyncio.Event()
        freezing, freeze_result = asyncio.Event(), asyncio.Event()
        slow = []

        async def tab_a():
            if slow:
                building.set()
                await release.wait()
            return discord.Embed(title="A")

        view = TabView(interaction=_make_interaction(), tabs={"A": tab_a, "B": tab_a})
        await view.send()
        view.nav_rebuild = lambda v: {"embed": discord.Embed(title="Redraw")}
        landed_embeds = []

        async def edit(**kwargs):
            if kwargs.get("embed") is not None and kwargs["embed"].title == "Redraw":
                freezing.set()
                await freeze_result.wait()
                if not lands:
                    raise discord.HTTPException(MagicMock(status=500, reason="err"), "down")
            if kwargs.get("embed") is not None:
                landed_embeds.append(kwargs["embed"].title)
            return view._message

        view._message.edit = AsyncMock(side_effect=edit)
        slow.append(True)
        render = asyncio.create_task(view.redraw())
        await asyncio.wait_for(building.wait(), 2)
        owe_redraw(view)
        closing = asyncio.create_task(view.exit(delete_message=False))
        await asyncio.wait_for(freezing.wait(), 2)
        if decides == "while_the_freeze_is_in_flight":
            release.set()
            for _ in range(20):
                await asyncio.sleep(0)
            assert not render.done(), "the render decided before the redraw's edit settled"
            freeze_result.set()
        else:
            freeze_result.set()
            await asyncio.wait_for(closing, 2)
            release.set()
        await asyncio.wait_for(asyncio.gather(render, closing), 2)

        assert landed_embeds == (["Redraw"] if lands else ["A"])

    @pytest.mark.parametrize("close", ["exit", "on_timeout"])
    async def test_a_redraw_no_freeze_carried_does_not_hold_back_a_late_tab(self, close):
        """A close with nothing to freeze sent no edit, yet the redraw it had
        gathered stayed marked, and a tab render finishing after it sent
        nothing."""
        building, release = asyncio.Event(), asyncio.Event()
        slow = []

        async def tab_a():
            if slow:
                building.set()
                await release.wait()
            return [Container(TextDisplay("A body"))]

        view = TabLayoutView(interaction=_make_interaction(), tabs={"A": tab_a, "B": tab_a})
        await view.send()

        def redraw(v):
            v.clear_items()
            v.add_item(TextDisplay("Redraw"))

        view.nav_rebuild = redraw
        view._teardown_edit_target = lambda **_: None
        slow.append(True)
        render = asyncio.create_task(view.redraw())
        await asyncio.wait_for(building.wait(), 2)
        owe_redraw(view)
        await getattr(view, close)()
        shipped = _snapshot_edits(view)
        release.set()
        await asyncio.wait_for(render, 2)

        assert any("A body" in edit["texts"] for edit in shipped)

    async def test_a_v1_tab_does_not_cover_an_embed_a_newer_render_set(self):
        async def newer_embed(view):
            assert await view.refresh(embed=discord.Embed(title="Notice")) is RenderOutcome.RENDERED

        shipped = await self._closed_mid_build("v1", before_close=newer_embed)

        assert not [edit for edit in shipped if edit["embed"] is not None]

    async def test_a_closing_card_sent_before_the_close_is_not_covered(self):
        """The guide's closing shape: a card through refresh(), then
        exit(delete_message=False). The tab render that was building shipped
        over the card once it finished."""

        async def card(view):
            view.clear_items()
            view.add_item(TextDisplay("Goodbye"))
            await view.refresh()

        shipped = await self._closed_mid_build("v2", before_close=card)

        assert shipped == []

    async def test_a_click_render_sent_again_after_the_close_is_not_covered(self):
        """A click's render, asked for while the tab was building, stalled
        before the close and goes out again after it. The tab render began
        first, so it does not ship over the click's edit."""
        building, release = asyncio.Event(), asyncio.Event()
        slow = []

        async def tab_a():
            if slow:
                building.set()
                await release.wait()
            return discord.Embed(title="A")

        async def stall(**kwargs):
            await asyncio.sleep(60)

        async def place(interaction):
            await view.refresh(embed=discord.Embed(title="Order placed"))
            await view.exit()

        class _Tabs(TabView):
            auto_defer_delay = 1.5

        view = _Tabs(interaction=_make_interaction(), tabs={"A": tab_a, "B": tab_a})
        await view.send()
        button = StatefulButton(label="Place", custom_id="place", callback=place)
        view.add_item(button)
        slow.append(True)
        render = asyncio.create_task(view.redraw())
        await asyncio.wait_for(building.wait(), 2)
        shipped = _snapshot_edits(view)
        click = _make_interaction(message=MagicMock(id=view._message.id))
        click.type = discord.InteractionType.component
        click.response.edit_message = AsyncMock(side_effect=stall)

        await view._scheduled_task(button, click)
        release.set()
        await asyncio.wait_for(render, 2)

        assert [e["embed"].title for e in shipped if e["embed"] is not None] == ["Order placed"]

    async def test_a_v1_reload_whose_load_outlasts_the_close_ships(self):
        """reload() decided the late render ships once on_load returned, and
        the tab render it went through declined it again on finding the view
        closed, so a V1 tab view kept the frozen panel and reported CLOSED."""
        building, release = asyncio.Event(), asyncio.Event()

        class _Loading(TabView):
            gate = False

            async def on_load(self):
                await super().on_load()
                if self.gate:
                    building.set()
                    await release.wait()

        async def tab_a():
            return discord.Embed(title="A")

        view = _Loading(interaction=_make_interaction(), tabs={"A": tab_a, "B": tab_a})
        await view.send()
        view.gate = True
        reload = asyncio.create_task(view.reload())
        await asyncio.wait_for(building.wait(), 2)
        await view.exit(delete_message=False)
        shipped = _snapshot_edits(view)
        release.set()

        assert await asyncio.wait_for(reload, 2) is RenderOutcome.RENDERED
        assert [edit["embed"].title for edit in shipped] == ["A"]

    async def test_a_v1_reload_keeps_a_card_sent_while_it_loaded(self):
        """A card went out while the reload's on_load ran, and the view closed
        while the tab's builder ran. The tab render took its own number after
        on_load, missed the card, and shipped over it."""
        loading, load_go, building, build_go = (asyncio.Event() for _ in range(4))
        gate = []

        async def tab_a():
            if gate:
                building.set()
                await build_go.wait()
            return discord.Embed(title="A")

        class _Loading(TabView):
            async def on_load(self):
                await super().on_load()
                if gate:
                    loading.set()
                    await load_go.wait()

        view = _Loading(interaction=_make_interaction(), tabs={"A": tab_a, "B": tab_a})
        await view.send()
        shipped = _snapshot_edits(view)
        gate.append(True)
        reload = asyncio.create_task(view.reload())
        await asyncio.wait_for(loading.wait(), 2)
        await view.refresh(embed=discord.Embed(title="Goodbye"))
        load_go.set()
        await asyncio.wait_for(building.wait(), 2)
        await view.exit(delete_message=False)
        build_go.set()

        assert await asyncio.wait_for(reload, 2) is RenderOutcome.CLOSED
        assert [e["embed"].title for e in shipped if e["embed"] is not None] == ["Goodbye"]

    async def test_a_v1_tab_finishing_while_the_exit_closes_a_child_keeps_the_card(self):
        """An exit closes its attached views before it tears this one down. A
        tab render finishing in between counted the view as open and shipped
        over the closing card."""
        building, release, child_closing = asyncio.Event(), asyncio.Event(), asyncio.Event()
        slow = []

        async def tab_a():
            if slow:
                building.set()
                await release.wait()
            return discord.Embed(title="A")

        view = TabView(interaction=_make_interaction(), tabs={"A": tab_a, "B": tab_a})
        await view.send()
        child = TabView(interaction=_make_interaction(), tabs={"A": tab_a}, parent=view)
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
        await view.refresh(embed=discord.Embed(title="Goodbye"))
        closing = asyncio.create_task(view.exit(delete_message=False))
        await asyncio.wait_for(child_closing.wait(), 2)
        release.set()
        await asyncio.wait_for(asyncio.gather(render, closing), 3)

        assert [e["embed"].title for e in shipped if e["embed"] is not None] == ["Goodbye"]

    async def test_a_v2_tab_finishing_while_the_exit_closes_a_child_keeps_the_card(self):
        """A V2 tab render built into the live tree while it waited for its
        builder, so one that then declined had already put its content under
        the closing card, and the exit froze both."""
        building, release, child_closing = asyncio.Event(), asyncio.Event(), asyncio.Event()
        slow = []

        async def tab_a():
            if slow:
                building.set()
                await release.wait()
            return [Container(TextDisplay("Tab body"))]

        view = TabLayoutView(interaction=_make_interaction(), tabs={"A": tab_a, "B": tab_a})
        await view.send()
        child = TabLayoutView(interaction=_make_interaction(), tabs={"A": tab_a}, parent=view)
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

    async def test_a_close_during_a_tab_build_freezes_the_tab_on_screen(self):
        """The render cleared the tree to its tab row before awaiting the
        builder, so a close meanwhile froze the tab row with nothing under it."""
        building, release = asyncio.Event(), asyncio.Event()

        async def tab_a():
            return [Container(TextDisplay("A body"))]

        async def tab_b():
            building.set()
            await release.wait()
            return [Container(TextDisplay("B body"))]

        view = TabLayoutView(interaction=_make_interaction(), tabs={"A": tab_a, "B": tab_b})
        await view.send()
        shipped = _snapshot_edits(view)
        switch = asyncio.create_task(view.show_tab("B"))
        await asyncio.wait_for(building.wait(), 2)
        await view.on_timeout()
        release.set()
        await asyncio.wait_for(switch, 2)

        assert [edit["texts"] for edit in shipped] == [["A body"], ["B body"]]

    async def test_a_redraw_rebuilt_in_place_by_the_close_is_not_covered(self):
        """A V2 nav_rebuild that rebuilds the tree in place and returns None
        did not count as a render, so the tab already building shipped over
        the redraw the close carried. The owed redraw is set directly; in a
        bot, a push whose edit outcome is unknown owes it."""

        def redraw(view):
            view.clear_items()
            view.add_item(TextDisplay("Redraw"))

        async def owe_the_redraw(view):
            view.nav_rebuild = redraw
            owe_redraw(view)

        shipped = await self._closed_mid_build("v2", before_close=owe_the_redraw)

        assert shipped == []


class TestATabRenderShowsTheTabItBuilt:
    """A tab click moved the cursor while another render's builder awaited,
    and that render then styled the row for the clicked tab over the body
    it had built: a live panel showed the mismatch for one edit, and a
    panel that closed meanwhile kept it."""

    @pytest.mark.parametrize("mode", ["reload", "redraw", "close"])
    async def test_every_edit_highlights_the_tab_it_shows(self, mode):
        building, release = asyncio.Event(), asyncio.Event()
        slow = []

        async def tab_a():
            if slow:
                building.set()
                await release.wait()
            return [Container(TextDisplay("A body"))]

        async def tab_b():
            return [Container(TextDisplay("B body"))]

        view = TabLayoutView(interaction=_make_interaction(), tabs={"A": tab_a, "B": tab_b})
        await view.send()
        shipped = []

        def edit(**kwargs):
            tree = list(kwargs["view"].walk_children())
            active = [
                b.label
                for b in tree
                if isinstance(b, discord.ui.Button)
                and b.style == view.active_tab_style
                and b.label in ("A", "B")
            ]
            body = [c.content for c in tree if isinstance(c, TextDisplay)]
            shipped.append((active, body))
            return view._message

        view._message.edit = AsyncMock(side_effect=edit)
        slow.append(True)
        first = asyncio.create_task(view.reload() if mode == "reload" else view.redraw())
        await asyncio.wait_for(building.wait(), 2)
        click = asyncio.create_task(view._make_switch_callback(1)(_make_interaction()))
        for _ in range(10):
            await asyncio.sleep(0)
        running = [first, click]
        if mode == "close":
            running.append(asyncio.create_task(view.on_timeout()))
            for _ in range(10):
                await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(asyncio.gather(*running), 3)

        assert shipped, "no edit was sent"
        assert all(active == [body[0][0]] for active, body in shipped), shipped


# // ========================================( What a tab builder returns )======================================== // #


def _texts(view):
    """Every TextDisplay's text in the view's tree, in order."""
    return [item.content for item in view.walk_children() if isinstance(item, TextDisplay)]


class TestWhatATabBuilderReturns:
    """A V2 tab builder may return one component, a list, a tuple or generator,
    text, or None; a V1 one an Embed, a list of them, or None.

    Anything else reached discord.py, which raised 'expected Item not tuple' or
    "'str' object has no attribute 'to_dict'" from inside the send, naming
    neither the tab nor its builder.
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
        view = TabLayoutView(interaction=_make_interaction(), tabs={"A": builder, "B": builder})
        await view.send()
        assert _texts(view) == shown

    @pytest.mark.parametrize(
        "returned, kind", [(42, "int"), ({"a": TextDisplay("x")}, "dict")], ids=["int", "mapping"]
    )
    async def test_v2_refuses_anything_else_naming_the_tab(self, returned, kind):
        view = TabLayoutView(
            interaction=_make_interaction(), tabs={"A": lambda: "a", "B": lambda: returned}
        )
        await view.send()
        with pytest.raises(
            TypeError,
            match=rf"TabLayoutView tab 'B'\.builder\(\) must return V2 components or "
            rf"strings, got {kind}",
        ):
            await view.show_tab("B")

    async def test_v1_a_list_of_embeds_ships_as_embeds(self):
        interaction = _make_interaction()
        view = TabView(
            interaction=interaction,
            tabs={"A": lambda: [discord.Embed(title="x"), discord.Embed(title="y")]},
        )
        await view.send()
        embeds = interaction.response.send_message.call_args.kwargs.get("embeds")
        assert [e.title for e in embeds] == ["x", "y"]

    async def test_v1_none_still_removes_the_embed(self):
        """Default parity: a builder returning None edited with embed=None."""
        view = TabView(
            interaction=_make_interaction(),
            tabs={"A": lambda: discord.Embed(title="a"), "B": lambda: None},
        )
        view._active_tab = 1
        assert await view._nav_edit_kwargs() == {"embed": None}

    @pytest.mark.parametrize(
        "returned",
        ["plain text", {"embed": discord.Embed()}, [discord.Embed(), "x"]],
        ids=["text", "dict", "mixed list"],
    )
    async def test_v1_refuses_what_is_not_an_embed_naming_the_tab(self, returned):
        view = TabView(interaction=_make_interaction(), tabs={"A": lambda: returned})
        with pytest.raises(
            TypeError, match=r"TabView tab 'A'\.builder\(\) must return a discord\.Embed"
        ):
            await view.send()

    async def test_v1_switching_to_a_tab_that_returns_text_names_it(self):
        view = TabView(
            interaction=_make_interaction(),
            tabs={"A": lambda: discord.Embed(title="a"), "B": lambda: "plain text"},
        )
        await view.send()
        with pytest.raises(
            TypeError, match=r"TabView tab 'B'\.builder\(\) must return a discord\.Embed"
        ):
            await view.show_tab("B")


# // ========================================( A tab view with no tabs )======================================== // #


class TestATabViewNeedsTabs:
    """A tab view given no tabs is refused when it is built, naming ``tabs=``.

    It raised ``IndexError`` from inside its first send, and a ``tabs``
    mapping declared in the class body was never read.
    """

    @pytest.mark.parametrize("cls", [TabView, TabLayoutView], ids=["V1", "V2"])
    def test_no_tabs_is_refused(self, cls):
        with pytest.raises(TypeError, match=rf"{cls.__name__} needs tabs=\{{name: builder"):
            cls(interaction=_make_interaction())
        with pytest.raises(ValueError, match=rf"{cls.__name__} was given no tabs"):
            cls(interaction=_make_interaction(), tabs={})

    @pytest.mark.parametrize("cls", [TabView, TabLayoutView], ids=["V1", "V2"])
    @pytest.mark.parametrize("tabs", ["", 0, "Stats"], ids=["empty-str", "zero", "str"])
    def test_a_value_that_is_no_mapping_is_a_type_error_even_when_falsy(self, cls, tabs):
        """Text and 0 are the wrong type, not an empty mapping: read as no tabs, they
        got the "given no tabs" ValueError."""
        with pytest.raises(TypeError, match=rf"{cls.__name__} tabs must be a mapping"):
            cls(interaction=_make_interaction(), tabs=tabs)

    def test_tabs_in_the_class_body_are_named(self):
        class Declared(TabLayoutView):
            tabs = {"A": lambda: "a"}

        with pytest.raises(TypeError, match=r"Declared\.tabs is set in the class body"):
            Declared(interaction=_make_interaction())

    def test_a_refused_tab_view_leaves_nothing_registered(self):
        """A refused construction leaves nothing subscribed, even while the
        error is held: the init wrapper unsubscribes a view whose __init__
        raised."""
        store = get_store()
        before = set(store.subscribers)
        with pytest.raises(TypeError) as held:
            TabLayoutView(interaction=_make_interaction())
        assert set(store.subscribers) == before
        assert held.value is not None


# // ========================================( What tabs= takes )======================================== // #


class TestWhatTabsTakes:
    """Each name is its tab button's label, and the view keeps its own copy of ``tabs=``."""

    @pytest.mark.parametrize("cls", [TabView, TabLayoutView], ids=["V1", "V2"])
    @pytest.mark.parametrize("name", ["", None, "   "], ids=["empty", "None", "spaces"])
    def test_a_name_that_gives_no_label_is_refused(self, cls, name):
        """Discord refuses a button with neither a label nor an emoji, at the send, and reads
        a label of spaces alone as none."""
        with pytest.raises(ValueError, match=rf"{cls.__name__}: a tab is named {name!r}"):
            cls(interaction=_make_interaction(), tabs={name: _builder, "B": _builder})

    @pytest.mark.parametrize("cls", [TabView, TabLayoutView], ids=["V1", "V2"])
    def test_a_name_past_the_label_cap_is_refused(self, cls):
        with pytest.raises(ValueError, match=r"is 81 characters, over Discord's 80"):
            cls(interaction=_make_interaction(), tabs={"x" * 81: _builder})

        view = cls(interaction=_make_interaction(), tabs={"x" * 80: _builder})
        assert view.active_tab == "x" * 80

    async def test_a_change_to_the_callers_mapping_does_not_reach_the_view(self):
        """The view kept the caller's dict, so deleting a key afterwards made
        the next render raise ``KeyError``."""
        mine = {"A": _builder, "B": _builder}
        view = TabLayoutView(interaction=_make_interaction(), tabs=mine)
        del mine["A"]
        mine["C"] = _builder

        await view.on_load()

        assert view.active_tab == "A"
        assert list(view._tabs) == ["A", "B"]


# // ========================================( A dispatched change redraws the open tab )======================================== // #


class TestADispatchedChangeRedrawsTheOpenTab:
    """A state change the tab view receives runs the open tab's builder again.

    The default ``on_state_changed`` refreshed the tree as it stood, so a change
    the view subscribed to reached the store and never the screen.
    """

    async def test_v2_builds_the_open_tab_again(self):
        count = {"n": 0}
        switched = []

        class Tabs(TabLayoutView):
            subscribed_actions = {"TAB_COUNT_CHANGED"}

            async def on_tab_switched(self, index):
                switched.append(index)

        view = Tabs(
            interaction=_make_interaction(),
            tabs={"Board": lambda: f"count={count['n']}", "Other": lambda: "other"},
        )
        await view.send()
        assert "count=0" in _texts(view)

        count["n"] = 3
        await get_store().dispatch("TAB_COUNT_CHANGED", {})
        await get_store()._flush_notifications()

        assert "count=3" in _texts(view)
        assert view.active_tab == "Board"
        assert switched == []

    async def test_v1_builds_the_open_tab_again(self):
        count = {"n": 0}

        class Tabs(TabView):
            subscribed_actions = {"TAB_COUNT_CHANGED"}

        view = Tabs(
            interaction=_make_interaction(),
            tabs={
                "Board": lambda: discord.Embed(title=f"count={count['n']}"),
                "Other": lambda: discord.Embed(title="other"),
            },
        )
        await view.send()

        count["n"] = 3
        await get_store().dispatch("TAB_COUNT_CHANGED", {})
        await get_store()._flush_notifications()

        assert view._message.edit.call_args.kwargs["embed"].title == "count=3"


class TestATabsTextIsACard:
    """A V2 tab builder that returns text shows it as ``card(text)``, in the
    theme's accent, as a paginator's text page is; text inside a list stays a
    plain ``TextDisplay``. 3.14.2 drew the text alone with no box."""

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

    async def test_text_is_a_card_and_text_in_a_list_is_not(self):
        cls = type("_Tabs", (TabLayoutView,), {"theme": self._gold()})
        view = cls(
            interaction=_make_interaction(),
            tabs={"A": lambda: "alone", "B": lambda: ["listed"]},
        )
        await view.send()

        [card] = self._holding(view, "alone")
        assert card.accent_colour == discord.Color.gold()

        view._message = MagicMock(id=1)
        view._message.edit = AsyncMock()
        view._active_tab = 1
        await view._refresh_tabs()

        assert not self._holding(view, "listed")
        assert any(
            isinstance(item, TextDisplay) and item.content == "listed" for item in view.children
        )


# // ========================================( tabs= read once )======================================== // #


class TestTabsGivenAsAGenerator:
    """``tabs=`` from a generator of pairs is kept as a dict for the rebuild.

    The kwargs snapshot held the spent generator, so ``pop()`` back to the
    tab view rebuilt it with no tabs, which raises.
    """

    @pytest.mark.parametrize("cls", [TabView, TabLayoutView], ids=["V1", "V2"])
    def test_the_rebuild_reads_the_same_tabs(self, cls):
        view = cls(interaction=_make_interaction(), tabs=((n, _builder) for n in "AB"))
        rebuilt = cls(interaction=_make_interaction(), **view._init_kwargs)
        assert list(rebuilt._tabs) == ["A", "B"]

    def test_a_mapping_is_kept_as_given(self):
        tabs = {"A": _builder}
        view = TabLayoutView(interaction=_make_interaction(), tabs=tabs)
        assert view._init_kwargs["tabs"] is tabs
