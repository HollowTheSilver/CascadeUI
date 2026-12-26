"""Tests for PaginatedView / PaginatedLayoutView customization and parity."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord
import pytest
from discord.ui import ActionRow, Button, Container, TextDisplay
from helpers import make_interaction as _make_interaction
from helpers import snapshot_edits as _snapshot_edits

from cascadeui import RenderOutcome
from cascadeui.testing import stub_interaction
from cascadeui.views.patterns import PaginatedLayoutView, PaginatedView

# // ========================================( Button style validation )======================================== // #


class TestPaginatedStyleValidation:
    """Invalid pagination button styles raise at class definition time."""

    def test_invalid_style_raises_at_definition(self):
        with pytest.raises(TypeError, match="must be a discord.ButtonStyle"):

            class BadPaginated(PaginatedLayoutView):
                next_button_style = "secondary"  # str, not enum

    def test_valid_styles_accepted(self):
        class GoodPaginated(PaginatedLayoutView):
            first_button_style = discord.ButtonStyle.success
            prev_button_style = discord.ButtonStyle.success
            indicator_button_style = discord.ButtonStyle.danger
            next_button_style = discord.ButtonStyle.success
            last_button_style = discord.ButtonStyle.success

        assert GoodPaginated.indicator_button_style is discord.ButtonStyle.danger


# // ========================================( Customization round-trip )======================================== // #


class TestPaginatedLayoutCustomization:
    """Custom labels and styles apply to generated pagination buttons."""

    def test_label_overrides_apply_to_buttons(self):
        class CustomPaginated(PaginatedLayoutView):
            prev_button_label = "Back"
            next_button_label = "Forward"

        view = CustomPaginated(
            interaction=_make_interaction(),
            pages=[[Container(TextDisplay("A"))], [Container(TextDisplay("B"))]],
        )

        assert view._prev_btn.label == "Back"
        assert view._next_btn.label == "Forward"

    def test_style_override_applies(self):
        class CustomPaginated(PaginatedLayoutView):
            next_button_style = discord.ButtonStyle.success

        view = CustomPaginated(
            interaction=_make_interaction(),
            pages=[[Container(TextDisplay("A"))], [Container(TextDisplay("B"))]],
        )

        assert view._next_btn.style is discord.ButtonStyle.success


# // ========================================( indicator_button_format )======================================== // #


class TestAPageTurnThatRaises:
    async def test_the_error_names_the_page_turned_to(self):
        # The rewind redraws the page left, which fails the same way when a
        # setting broke every page; its error replaced the first one.
        def page(n):
            return [TextDisplay(f"t{i}") for i in range(n)]

        view = PaginatedLayoutView(pages=[page(36), page(36), page(36)], user_id=1)
        view._message = MagicMock(id=9, edit=AsyncMock())
        # Assigned past set_class_attribute(), which sizes the pages first.
        view.auto_exit_button = True
        with pytest.raises(ValueError, match=r"page 2"):
            await view._go_to_page(1)
        assert view.current_page == 0


async def _noop(interaction):
    pass


class TestASettingIsSizedWhenSet:
    """A setting that puts more beside a page is checked against the pages
    given when it is set, so the call fails rather than a later page turn."""

    @staticmethod
    def _page(n):
        return [TextDisplay(f"t{i}") for i in range(n)]

    @pytest.mark.parametrize("name, value", [("jump_threshold", 2), ("auto_exit_button", True)])
    def test_a_v2_setting_a_page_has_no_room_for_is_refused(self, name, value):
        view = PaginatedLayoutView(
            pages=[self._page(30), self._page(36), self._page(30)], user_id=1
        )
        before = (getattr(view, name), list(view._extra_items), view.total_components)

        with pytest.raises(ValueError, match=rf"\('{name}', {value}\) on .* no room for page 2:"):
            view.set_class_attribute(name, value)

        assert (getattr(view, name), list(view._extra_items), view.total_components) == before
        assert name not in view._class_overrides

    @pytest.mark.parametrize("name, value", [("jump_threshold", 2), ("auto_exit_button", True)])
    async def test_a_v2_setting_the_pages_have_room_for_is_drawn_at_the_next_turn(
        self, name, value
    ):
        view = PaginatedLayoutView(pages=[self._page(30) for _ in range(3)], user_id=1)
        view._message = MagicMock(id=9, edit=AsyncMock())

        view.set_class_attribute(name, value)
        await view._go_to_page(1)

        # Thirty blocks and the page row, with two more page buttons or the Exit row.
        assert (view.current_page, view.total_components) == (1, 36)

    def test_a_v1_jump_threshold_row_0_has_no_room_for_is_refused(self):
        from cascadeui import StatefulButton

        class Pages(PaginatedView):
            def build_extra_items(self):
                for label in ("Help", "Info"):
                    self.add_item(StatefulButton(label=label, row=0, callback=_noop))

        view = Pages(pages=["a", "b", "c"], interaction=_make_interaction())

        with pytest.raises(ValueError, match=r"5 page buttons, and row 0 has room for 3"):
            view.set_class_attribute("jump_threshold", 2)

        assert view.jump_threshold == PaginatedView.jump_threshold
        assert len(view._nav_buttons) == 3

    async def test_a_v1_rebuilt_nav_keeps_its_place_on_row_0(self):
        """Discord orders a row by the view's children, and the rebuilt
        buttons went to the end, behind an extra that shared row 0."""
        from cascadeui import StatefulButton

        class Pages(PaginatedView):
            def build_extra_items(self):
                self.add_item(StatefulButton(label="Help", callback=_noop))

        view = Pages(pages=["a", "b", "c"], interaction=_make_interaction())
        await view.send()

        view.set_class_attribute("next_button_label", "More")
        await view._go_to_page(1)

        labels = [c.get("label") for c in view.to_components()[0]["components"]]
        assert labels == ["◀", "Page 2/3", "More", "Help"]

    async def test_pop_sets_back_settings_accepted_together(self):
        """pop() replayed the settings one at a time in the order each was
        first set, and the room check refused an Exit beside five page
        buttons that the later jump_threshold had already cut to three."""
        from helpers import RenderableLayoutView

        class _Detail(RenderableLayoutView):
            pass

        # Five page buttons fit beside 33 components, or three and an Exit,
        # not five and an Exit.
        view = PaginatedLayoutView(
            pages=[self._page(33) for _ in range(6)], interaction=_make_interaction(user_id=1)
        )
        await view.send()
        view.set_class_attribute("auto_exit_button", False)
        view.set_class_attribute("jump_threshold", None)
        view.set_class_attribute("auto_exit_button", True)
        detail = await view.push(_Detail, interaction=_make_interaction(user_id=1))

        back = await detail.pop(interaction=_make_interaction(user_id=1))

        assert type(back) is PaginatedLayoutView
        assert (back.jump_threshold, back.auto_exit_button) == (None, True)
        assert back.total_components == 39


class TestIndicatorButtonFormat:
    """``indicator_button_format`` renders a template instead of the "Page
    n/t" default, on both the plain indicator and the go-to button it swaps
    to once the page count crosses ``jump_threshold``."""

    def test_invalid_placeholder_rejected_at_definition(self):
        with pytest.raises(ValueError, match="indicator_button_format is not a valid"):

            class BadFormat(PaginatedLayoutView):
                indicator_button_format = "{pagee}/{total}"

    def test_unbalanced_brace_rejected_at_definition(self):
        with pytest.raises(ValueError, match="indicator_button_format is not a valid"):

            class Unbalanced(PaginatedLayoutView):
                indicator_button_format = "{page"

    def test_non_str_rejected_at_definition(self):
        with pytest.raises(TypeError, match="indicator_button_format must be a str or None"):

            class NotAString(PaginatedLayoutView):
                indicator_button_format = 5

    def test_valid_template_accepted_at_definition(self):
        class GoodFormat(PaginatedLayoutView):
            indicator_button_format = "{page} of {total}"

        assert GoodFormat.indicator_button_format == "{page} of {total}"

    def test_format_renders_on_the_plain_indicator(self):
        """Below jump_threshold, the indicator is a static (non-goto) button."""

        class Templated(PaginatedLayoutView):
            indicator_button_format = "{page} of {total}"

        pages = [[Container(TextDisplay(chr(65 + i)))] for i in range(3)]
        view = Templated(interaction=_make_interaction(), pages=pages)

        assert view._indicator_btn.label == "1 of 3"

    def test_format_renders_on_the_goto_indicator(self):
        """At/above jump_threshold, the indicator becomes the go-to button
        and resolves through ``_resolve_goto_label`` instead."""

        class Templated(PaginatedLayoutView):
            indicator_button_format = "{page} of {total}"

        pages = [[Container(TextDisplay(chr(65 + i)))] for i in range(6)]
        view = Templated(interaction=_make_interaction(), pages=pages)

        assert view._indicator_btn.label == "1 of 6"

    def test_literal_label_still_wins_over_format(self):
        """``indicator_button_label`` is checked first in both resolvers, so
        setting both keeps the frozen literal rather than the template."""

        class Both(PaginatedLayoutView):
            indicator_button_label = "Frozen"
            indicator_button_format = "{page} of {total}"

        pages = [[Container(TextDisplay(chr(65 + i)))] for i in range(3)]
        view = Both(interaction=_make_interaction(), pages=pages)

        assert view._indicator_btn.label == "Frozen"


# // ========================================( on_page_changed hook )======================================== // #


class TestOnPageChangedHook:
    """on_page_changed hook fires on navigation and defaults to no-op."""

    async def test_default_hook_is_noop(self):
        view = PaginatedLayoutView(
            interaction=_make_interaction(),
            pages=[[Container(TextDisplay("A"))], [Container(TextDisplay("B"))]],
        )
        result = await view.on_page_changed(0)
        assert result is None

    async def test_hook_fires_on_step_callback(self):
        calls = []

        class TrackedPaginated(PaginatedLayoutView):
            async def on_page_changed(self, page):
                calls.append(page)

        view = TrackedPaginated(
            interaction=_make_interaction(),
            pages=[
                [Container(TextDisplay("A"))],
                [Container(TextDisplay("B"))],
                [Container(TextDisplay("C"))],
            ],
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        callback = view._make_step_callback(1)
        await callback(_make_interaction())

        assert calls == [1]
        assert view.current_page == 1

    async def test_raising_hook_leaves_the_page_as_it_was(self):
        """The page drawn over a failed load would show the last page's data."""

        class RaisingPaginated(PaginatedLayoutView):
            async def on_page_changed(self, page):
                raise RuntimeError("boom")

        view = RaisingPaginated(
            interaction=stub_interaction(),
            pages=[[Container(TextDisplay("A"))], [Container(TextDisplay("B"))]],
        )
        message = await view.send()

        with pytest.raises(RuntimeError, match="boom"):
            await view.show_page(1)

        assert view.current_page == 0
        assert message.edits == []

    @pytest.mark.parametrize(
        "cls,formatter",
        [
            (PaginatedLayoutView, lambda chunk: [TextDisplay(str(chunk))]),
            (PaginatedView, lambda chunk: {"content": str(chunk)}),
        ],
        ids=["v2", "v1"],
    )
    async def test_show_page_without_notify_renders_without_the_hook(self, cls, formatter):
        # A jump the view makes on its own, such as a return to the first
        # page after inactivity, whose hook would re-arm the timer running it.
        calls = []

        class Tracked(cls):
            async def on_page_changed(self, page):
                calls.append(page)

        view = await Tracked.from_data(list(range(30)), per_page=5, formatter=formatter)
        view.interaction = _make_interaction()
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await view.show_page(3, notify=False)
        assert calls == []
        assert view.current_page == 3
        view._message.edit.assert_awaited()

        await view.show_page(1)
        assert calls == [1]

    @pytest.mark.parametrize(
        "cls,formatter",
        [
            (PaginatedLayoutView, lambda chunk: [TextDisplay(str(chunk))]),
            (PaginatedView, lambda chunk: {"content": str(chunk)}),
        ],
        ids=["v2", "v1"],
    )
    async def test_a_jump_to_the_page_shown_redraws_without_the_hook(self, cls, formatter):
        """A turn that did not happen is not reported, as a click on the open tab."""
        calls = []

        class Tracked(cls):
            async def on_page_changed(self, page):
                calls.append(page)

        view = await Tracked.from_data(list(range(30)), per_page=5, formatter=formatter)
        view.interaction = _make_interaction()
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await view.show_page(0)
        assert calls == []
        view._message.edit.assert_awaited()

        await view.show_page(5)
        assert calls == [5]
        await view.show_page(99)  # clamped to the last page, already shown
        assert calls == [5]
        assert view.current_page == 5


# // ========================================( V2 nav identity + extra_items preservation )======================================== // #


class TestPaginatedLayoutButtonIdentity:
    """V2 variant must mutate nav buttons in place and preserve extra items."""

    async def test_nav_identity_stable_across_page_turn(self):
        view = PaginatedLayoutView(
            interaction=_make_interaction(),
            pages=[
                [Container(TextDisplay("A"))],
                [Container(TextDisplay("B"))],
                [Container(TextDisplay("C"))],
            ],
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        prev_id = id(view._prev_btn)
        next_id = id(view._next_btn)
        indicator_id = id(view._indicator_btn)
        nav_row_id = id(view._nav_row)

        view.current_page = 1
        await view._update_page()

        assert id(view._prev_btn) == prev_id
        assert id(view._next_btn) == next_id
        assert id(view._indicator_btn) == indicator_id
        assert id(view._nav_row) == nav_row_id

    async def test_extra_items_preserved_across_page_turn(self):
        extra_marker = Container(TextDisplay("EXTRA"))

        class WithExtras(PaginatedLayoutView):
            def build_extra_items(self_inner):
                self_inner.add_item(extra_marker)

        view = WithExtras(
            interaction=_make_interaction(),
            pages=[
                [Container(TextDisplay("A"))],
                [Container(TextDisplay("B"))],
            ],
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        assert extra_marker in view._extra_items

        view.current_page = 1
        await view._update_page()

        # Extra marker must still be a child after page turn.
        assert extra_marker in list(view.children)

    async def test_indicator_label_updates_on_page_turn(self):
        view = PaginatedLayoutView(
            interaction=_make_interaction(),
            pages=[
                [Container(TextDisplay("A"))],
                [Container(TextDisplay("B"))],
                [Container(TextDisplay("C"))],
            ],
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        assert view._indicator_btn.label == "Page 1/3"

        view.current_page = 2
        await view._update_page()

        assert view._indicator_btn.label == "Page 3/3"


# // ========================================( Nav state sync on reload )======================================== // #


class TestNavStateSyncOnReload:
    """Nav disabled/label state must reflect current_page whenever the row is
    rebuilt off the page-turn path (a reload, an on_load), not revert to
    page-one defaults over later-page content. Regression for the bug where
    _build_nav_buttons hardcoded page-one states and only _update_page
    recomputed them.
    """

    def _view(self):
        return PaginatedLayoutView(
            interaction=_make_interaction(),
            pages=[
                [Container(TextDisplay("A"))],
                [Container(TextDisplay("B"))],
                [Container(TextDisplay("C"))],
            ],
        )

    def test_builder_rebuild_on_middle_page_enables_prev(self):
        view = self._view()
        view.current_page = 1
        view._build_nav_buttons()  # the reload / on_load rebuild path
        assert view._prev_btn.disabled is False
        assert view._next_btn.disabled is False

    def test_builder_rebuild_on_last_page_disables_next(self):
        view = self._view()
        view.current_page = 2
        view._build_nav_buttons()
        assert view._prev_btn.disabled is False
        assert view._next_btn.disabled is True

    def test_builder_rebuild_on_first_page_disables_prev(self):
        view = self._view()
        view._build_nav_buttons()  # current_page == 0
        assert view._prev_btn.disabled is True
        assert view._next_btn.disabled is False

    def test_builder_rebuild_syncs_indicator_label(self):
        view = self._view()
        view.current_page = 1
        view._build_nav_buttons()
        assert view._indicator_btn.label == "Page 2/3"

    async def test_page_count_growth_rebuilds_jump_button_set(self):
        """A page-count change crossing jump_threshold rebuilds the button SET
        (first/last/goto appear), not just their disabled state."""
        view = PaginatedLayoutView(
            interaction=_make_interaction(),
            pages=[[Container(TextDisplay(str(i)))] for i in range(2)],
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        assert view._show_jump is False
        assert view._first_btn is None

        # Grow past jump_threshold (default 5); the update path must rebuild.
        view.pages = [[Container(TextDisplay(str(i)))] for i in range(6)]
        await view._update_page()

        assert view._show_jump is True
        assert view._first_btn is not None
        assert view._last_btn is not None


# // ========================================( nav_divider )======================================== // #


class TestNavDivider:
    """nav_divider inserts a divider before the in-card nav row."""

    def test_divider_present_when_enabled(self):
        from discord.ui import Separator

        class Divided(PaginatedLayoutView):
            nav_inside_container = True
            nav_divider = True

        view = Divided(
            interaction=_make_interaction(),
            pages=[[Container(TextDisplay("A"))], [Container(TextDisplay("B"))]],
        )
        wrapper = list(view.children)[0]
        assert isinstance(wrapper, Container)
        assert any(isinstance(c, Separator) for c in wrapper.children)

    def test_no_divider_by_default(self):
        from discord.ui import Separator

        class Plain(PaginatedLayoutView):
            nav_inside_container = True

        view = Plain(
            interaction=_make_interaction(),
            pages=[[Container(TextDisplay("A"))], [Container(TextDisplay("B"))]],
        )
        wrapper = list(view.children)[0]
        assert not any(isinstance(c, Separator) for c in wrapper.children)


# // ========================================( Single-page nav suppression )======================================== // #


class TestPaginatedLayoutSinglePage:
    """Single-page views must not render the nav ActionRow."""

    def test_single_page_has_no_nav_row(self):
        view = PaginatedLayoutView(
            interaction=_make_interaction(),
            pages=[[Container(TextDisplay("Only"))]],
        )
        assert view._nav_row not in list(view.children)

    def test_empty_pages_has_no_nav_row(self):
        view = PaginatedLayoutView(
            interaction=_make_interaction(),
            pages=[],
        )
        assert view._nav_row not in list(view.children)

    def test_multi_page_has_nav_row(self):
        view = PaginatedLayoutView(
            interaction=_make_interaction(),
            pages=[
                [Container(TextDisplay("A"))],
                [Container(TextDisplay("B"))],
            ],
        )
        assert view._nav_row in list(view.children)

    async def test_rebuild_growing_past_one_page_attaches_nav(self):
        view = PaginatedLayoutView(
            interaction=_make_interaction(),
            pages=[[Container(TextDisplay("Only"))]],
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        assert view._nav_row not in list(view.children)

        view.pages = [
            [Container(TextDisplay("A"))],
            [Container(TextDisplay("B"))],
        ]
        await view._update_page()

        assert view._nav_row in list(view.children)

    async def test_rebuild_shrinking_to_one_page_detaches_nav(self):
        view = PaginatedLayoutView(
            interaction=_make_interaction(),
            pages=[
                [Container(TextDisplay("A"))],
                [Container(TextDisplay("B"))],
            ],
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        assert view._nav_row in list(view.children)

        view.pages = [[Container(TextDisplay("Only"))]]
        view.current_page = 0
        await view._update_page()

        assert view._nav_row not in list(view.children)


# // ========================================( nav_inside_container layout )======================================== // #


class TestPaginatedLayoutNavInsideContainer:
    """``nav_inside_container=True`` wraps page content + nav row in a
    single Container so the paginator renders as one cohesive card.
    """

    def test_default_keeps_nav_as_sibling(self):
        view = PaginatedLayoutView(
            interaction=_make_interaction(),
            pages=[
                [Container(TextDisplay("A"))],
                [Container(TextDisplay("B"))],
            ],
        )
        # Default flag: nav row is a top-level sibling of the page content.
        children = list(view.children)
        assert view._nav_row in children
        assert view.nav_inside_container is False

    def test_flag_wraps_content_and_nav_in_single_container(self):
        class _Wrapped(PaginatedLayoutView):
            nav_inside_container = True

        view = _Wrapped(
            interaction=_make_interaction(),
            pages=[
                [TextDisplay("A")],
                [TextDisplay("B")],
            ],
        )
        children = list(view.children)
        # Exactly one top-level Container that holds both the page text
        # and the nav row -- no separate sibling nav row.
        assert view._nav_row not in children
        wrappers = [c for c in children if isinstance(c, Container)]
        assert len(wrappers) == 1
        wrapper_items = list(wrappers[0].walk_children())
        assert view._nav_row in wrapper_items

    async def test_a_component_page_takes_the_themes_accent_as_a_text_page_does(self):
        """A page of components was wrapped in a plain container with no accent
        bar while a text page was a card in the theme's accent."""
        from cascadeui import Theme

        class _Wrapped(PaginatedLayoutView):
            nav_inside_container = True

        theme = Theme("accented", {"accent_colour": 0x3BA55D})
        accents = []
        for page in ([TextDisplay("A")], "A"):
            view = _Wrapped(interaction=_make_interaction(), theme=theme, pages=[page, "B"])
            await view.send()
            wrapper = next(c for c in view.children if isinstance(c, Container))
            accents.append(getattr(wrapper.accent_colour, "value", None))
            view.stop()

        assert accents == [0x3BA55D, 0x3BA55D]

    def test_flag_no_op_on_single_page(self):
        """Single-page views never render a nav row, so wrapping has nothing
        to compose -- the page content stays as a normal top-level child.
        """

        class _Wrapped(PaginatedLayoutView):
            nav_inside_container = True

        view = _Wrapped(
            interaction=_make_interaction(),
            pages=[[Container(TextDisplay("Only"))]],
        )
        # No nav row anywhere because there's only one page.
        children = list(view.children)
        assert view._nav_row not in children
        # The single Container in children is the user's page content,
        # not a wrapper added by the flag.
        assert children[0] is view.pages[0][0]

    async def test_flag_preserved_through_page_turns(self):
        class _Wrapped(PaginatedLayoutView):
            nav_inside_container = True

        view = _Wrapped(
            interaction=_make_interaction(),
            pages=[
                [TextDisplay("A")],
                [TextDisplay("B")],
                [TextDisplay("C")],
            ],
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        # Initial render: wrapped Container exists.
        wrappers = [c for c in view.children if isinstance(c, Container)]
        assert len(wrappers) == 1

        # Turn the page; the wrapping must regenerate.
        view.current_page = 1
        await view._update_page()

        wrappers = [c for c in view.children if isinstance(c, Container)]
        assert len(wrappers) == 1
        assert view._nav_row not in list(view.children)
        assert view._nav_row in list(wrappers[0].walk_children())

    def test_flag_no_container_nesting_when_formatter_returns_container(self):
        """When the formatter returns a single Container per page (e.g. the
        ``card(...)`` builder for per-page accent color), the wrapping path
        builds a fresh Container that adopts the source's children + nav row
        instead of nesting the source Container inside another Container.
        Discord rejects type-17-inside-type-17 with HTTP 400 "Invalid Form
        Body" (the field type validator only accepts (1, 9, 10, 12, 13, 14)).
        """
        import discord

        class _Wrapped(PaginatedLayoutView):
            nav_inside_container = True

        page_a = Container(TextDisplay("A"), accent_color=discord.Color.blue())
        page_b = Container(TextDisplay("B"), accent_color=discord.Color.green())

        view = _Wrapped(
            interaction=_make_interaction(),
            pages=[[page_a], [page_b]],
        )

        children = list(view.children)
        assert len(children) == 1
        wrapper = children[0]

        # The wrapper is fresh, NOT the source Container -- the source must
        # remain pristine in self.pages so revisits do not double-add nav.
        assert wrapper is not page_a

        # Wrapper inherited the source's accent color.
        assert wrapper.accent_color == page_a.accent_color

        # No Container-in-Container in the wrapper subtree.
        for child in wrapper.walk_children():
            assert not isinstance(
                child, Container
            ), f"Container-in-Container detected: {child!r} inside {wrapper!r}"

        # Nav row is inside the wrapper.
        assert view._nav_row in list(wrapper.walk_children())

    async def test_back_button_survives_page_turn(self):
        """``_update_page`` calls ``clear_items()`` to recompose the page
        tree. The auto back button added by ``push()`` (via the navigation
        mixin's ``_add_back_button``) sits as a top-level child and would
        be stripped by the clear; the rebuild path must restore it so the
        user is not stranded inside the pushed view after a page turn.
        """
        from discord.ui import ActionRow

        class _Wrapped(PaginatedLayoutView):
            nav_inside_container = True

        view = _Wrapped(
            interaction=_make_interaction(),
            pages=[
                [TextDisplay("A")],
                [TextDisplay("B")],
                [TextDisplay("C")],
            ],
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        # Simulate what _navigate_to does on push: V2 path adds an
        # ActionRow holding the back button. The seam stashes the row
        # on the view as ``_auto_back_item``.
        view.set_class_attribute("auto_back_button", True)
        view._add_back_button()
        back_row = view._auto_back_item

        # Sanity: the back row is currently a top-level child.
        assert back_row in list(view.children)

        # Page turn -> clear_items + rebuild.
        view.current_page = 1
        await view._update_page()

        # The back row must still be in the tree.
        assert back_row in list(
            view.children
        ), "auto back button was stripped by _update_page rebuild"

    async def test_flag_does_not_mutate_source_container_across_page_turns(self):
        """Page turns must not accumulate state on the source Container in
        ``self.pages``. If a previous render mutated the source by appending
        the nav row, revisiting that page would re-append it, producing
        duplicate button ``custom_id``s and tripping Discord's "Component
        custom id cannot be duplicated" reject (HTTP 400).
        """
        import discord

        class _Wrapped(PaginatedLayoutView):
            nav_inside_container = True

        page_a = Container(TextDisplay("A"), accent_color=discord.Color.blue())
        page_b = Container(TextDisplay("B"), accent_color=discord.Color.green())

        view = _Wrapped(
            interaction=_make_interaction(),
            pages=[[page_a], [page_b]],
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        # Source pages start with one child each (the TextDisplay).
        assert len(list(page_a.children)) == 1
        assert len(list(page_b.children)) == 1

        # Cycle: 0 -> 1 -> 0 -> 1.
        for target in (1, 0, 1):
            view.current_page = target
            await view._update_page()

        # Source pages must still have exactly one child each.
        assert (
            len(list(page_a.children)) == 1
        ), f"page_a mutated across renders: {list(page_a.children)}"
        assert (
            len(list(page_b.children)) == 1
        ), f"page_b mutated across renders: {list(page_b.children)}"

    def test_mixed_page_falls_back_to_sibling_layout(self):
        """A page mixing a Container with other top-level items cannot be
        wrapped -- Discord forbids Container nesting, and adopting the
        Container's children would merge deliberately separate cards.
        The flag degrades to the sibling layout for that page instead of
        composing a tree the placement validator rejects.
        """
        from cascadeui.views._placement import validate_placement

        class _Wrapped(PaginatedLayoutView):
            nav_inside_container = True

        card_a = Container(TextDisplay("A"))
        view = _Wrapped(
            interaction=_make_interaction(),
            pages=[
                [card_a, TextDisplay("caption")],
                [Container(TextDisplay("B")), TextDisplay("caption")],
            ],
        )
        children = list(view.children)
        # Sibling layout: page items and the nav row are all top-level.
        assert card_a in children
        assert view._nav_row in children
        # No Container nesting anywhere -- the composed tree is send-legal.
        validate_placement(view)

    def test_a_spoiler_page_keeps_its_buttons_outside(self):
        """A spoiler page took the nav row inside it, hiding the page buttons
        until the page was revealed."""
        from cascadeui import card

        class _Wrapped(PaginatedLayoutView):
            nav_inside_container = True

        view = _Wrapped(
            interaction=_make_interaction(),
            pages=[[card("Hidden", spoiler=True)], [TextDisplay("B")]],
        )
        children = list(view.children)
        assert view._nav_row in children
        assert children[0].spoiler is True and view._nav_row not in children[0].children

    @pytest.mark.parametrize("lines, wrapped", [(35, True), (36, False)])
    def test_a_page_that_fits_only_beside_its_buttons_keeps_them_beside(self, lines, wrapped):
        """The card that holds page and buttons is one component more, so a
        page that fit Discord's 40 beside its buttons raised once wrapped."""
        from cascadeui.views.layout import count_components

        class _Wrapped(PaginatedLayoutView):
            nav_inside_container = True

        view = _Wrapped(
            interaction=_make_interaction(),
            pages=[[TextDisplay(f"line {n}") for n in range(lines)], [TextDisplay("B")]],
        )
        assert (len(view.children) == 1) is wrapped
        assert sum(count_components(item) for item in view.children) == 40

    async def test_a_container_subclass_keeps_its_check(self):
        """The wrapper copied a subclass's children into a plain Container,
        so its interaction_check over them stopped running."""

        class HostOnly(Container):
            async def interaction_check(self, interaction):
                return False

        class _Wrapped(PaginatedLayoutView):
            nav_inside_container = True

        start = discord.ui.Button(label="Start", custom_id="start")
        page_a = HostOnly(TextDisplay("A"), discord.ui.ActionRow(start))
        view = _Wrapped(interaction=_make_interaction(), pages=[[page_a], [TextDisplay("B")]])

        children = list(view.children)
        assert page_a in children, "the subclass was copied into the wrapper"
        assert view._nav_row in children
        assert await start._run_checks(_make_interaction()) is False

    def test_the_wrapper_keeps_the_source_cards_id(self):
        class _Wrapped(PaginatedLayoutView):
            nav_inside_container = True

        page_a = Container(TextDisplay("A"), id=42)
        view = _Wrapped(interaction=_make_interaction(), pages=[[page_a], [TextDisplay("B")]])

        (wrapper,) = view.children
        assert wrapper is not page_a
        assert wrapper.id == 42

    def test_wrapped_page_follows_runtime_theme_switch(self):
        """The fresh nav wrapper inherits the source card's theme marker,
        so the render-time accent resolution reaches wrapped pages the
        same as sibling-layout pages -- a live theme switch restyles the
        wrapped card instead of freezing it at build-time color.
        """
        import discord

        from cascadeui.components.patterns.v2 import card
        from cascadeui.theming.core import Theme

        red = Theme("red", {"accent_colour": discord.Color.red()})
        blue = Theme("blue", {"accent_colour": discord.Color.blue()})

        class _Wrapped(PaginatedLayoutView):
            nav_inside_container = True
            theme = red

        view = _Wrapped(
            interaction=_make_interaction(),
            pages=[[card("A")], [card("B")]],
        )
        view._apply_theme_defaults()
        wrapper = list(view.children)[0]
        assert wrapper.accent_color == discord.Color.red()

        view.theme = blue
        view._apply_theme_defaults()
        assert wrapper.accent_color == discord.Color.blue()

    def test_wrapped_page_with_its_own_color_keeps_it_through_a_theme_switch(self):
        """A card the formatter colored itself is not theme-managed, and the
        fresh nav wrapper copies that too: a live theme switch leaves the
        wrapped card the color the formatter gave it.
        """
        import discord

        from cascadeui.components.patterns.v2 import card
        from cascadeui.theming.core import Theme

        red = Theme("red", {"accent_colour": discord.Color.red()})
        blue = Theme("blue", {"accent_colour": discord.Color.blue()})
        green = discord.Color.green()

        class _Wrapped(PaginatedLayoutView):
            nav_inside_container = True
            theme = red

        view = _Wrapped(
            interaction=_make_interaction(),
            pages=[[card("A", color=green)], [card("B", color=green)]],
        )
        view._apply_theme_defaults()
        wrapper = list(view.children)[0]
        assert wrapper.accent_color == green

        view.theme = blue
        view._apply_theme_defaults()
        assert wrapper.accent_color == green

    def test_multi_item_page_without_container_still_wraps(self):
        """Container-free multi-item pages keep the wrapped layout."""

        class _Wrapped(PaginatedLayoutView):
            nav_inside_container = True

        view = _Wrapped(
            interaction=_make_interaction(),
            pages=[
                [TextDisplay("A"), TextDisplay("A2")],
                [TextDisplay("B")],
            ],
        )
        children = list(view.children)
        assert view._nav_row not in children
        wrappers = [c for c in children if isinstance(c, Container)]
        assert len(wrappers) == 1
        assert view._nav_row in list(wrappers[0].walk_children())


# // ========================================( V2 Send Kwargs Propagation )======================================== // #


class TestPaginatedLayoutSendKwargsPropagation:
    """V2 ``PaginatedLayoutView.send`` forwards ``file=``/``files=`` to ``super().send()``.

    Sibling of ``TestSendKwargsPropagation`` in ``test_pagination.py``;
    same shape, V2 base path. Patches target the V2 base class
    (``cascadeui.views.layout.StatefulLayoutView.send``) for the same
    reason: the override calls ``super().send()`` and MRO resolves to
    the base, so the base is the only seam where forwarded kwargs land.
    """

    def _make_page(self, label: str):
        return Container(TextDisplay(label))

    async def test_files_forwarded_to_super_send(self):
        """``files=`` reaches the V2 base ``send`` call alongside paginator kwargs."""
        view = PaginatedLayoutView(
            pages=[self._make_page("A"), self._make_page("B")],
            interaction=_make_interaction(),
        )
        photo = MagicMock(spec=discord.File)

        with patch(
            "cascadeui.views.layout.StatefulLayoutView.send",
            new=AsyncMock(return_value=MagicMock()),
        ) as mock_super_send:
            await view.send(files=[photo])

        mock_super_send.assert_called_once()
        assert mock_super_send.call_args.kwargs["files"] == [photo]

    async def test_single_file_forwarded_to_super_send(self):
        """``file=`` (singular) reaches the V2 base ``send`` call."""
        view = PaginatedLayoutView(
            pages=[self._make_page("A"), self._make_page("B")],
            interaction=_make_interaction(),
        )
        photo = MagicMock(spec=discord.File)

        with patch(
            "cascadeui.views.layout.StatefulLayoutView.send",
            new=AsyncMock(return_value=MagicMock()),
        ) as mock_super_send:
            await view.send(file=photo)

        assert mock_super_send.call_args.kwargs["file"] is photo


# // ========================================( show_page (public cursor move) )======================================== // #


class TestPagerButtonsKeepTheirIds:
    """A posted persistent panel routes each click by its button's custom_id, so
    the pager buttons of the V1 and V2 paginators and of a PaginatedRegion keep
    their ids, order, labels, styles, and states. The expected values were read
    from the builders before they shared one."""

    @staticmethod
    def _shape(buttons):
        return [
            (
                b.custom_id,
                b.label,
                str(b.emoji) if b.emoji else None,
                b.style.name,
                b.disabled,
                getattr(b, "row", None),
            )
            for b in buttons
        ]

    def test_the_v1_paginator(self):
        few = PaginatedView(interaction=_make_interaction(), pages=["a", "b"])
        many = PaginatedView(interaction=_make_interaction(), pages=list("abcdef"))

        assert self._shape(few._nav_buttons) == [
            ("paginated_prev", "\u25c0", None, "secondary", True, 0),
            ("paginated_indicator", "Page 1/2", None, "secondary", True, 0),
            ("paginated_next", "\u25b6", None, "secondary", False, 0),
        ]
        assert self._shape(many._nav_buttons) == [
            ("paginated_first", "\u23ee", None, "secondary", True, 0),
            ("paginated_prev", "\u25c0", None, "secondary", True, 0),
            ("paginated_goto", "1/6", None, "primary", False, 0),
            ("paginated_next", "\u25b6", None, "secondary", False, 0),
            ("paginated_last", "\u23ed", None, "secondary", False, 0),
        ]

    def test_the_v2_paginator(self):
        few = PaginatedLayoutView(interaction=_make_interaction(), pages=["a", "b"])
        many = PaginatedLayoutView(interaction=_make_interaction(), pages=list("abcdef"))

        assert self._shape(few._nav_row.children) == [
            ("paginated_prev", "\u25c0", None, "secondary", True, None),
            ("paginated_indicator", "Page 1/2", None, "secondary", True, None),
            ("paginated_next", "\u25b6", None, "secondary", False, None),
        ]
        assert self._shape(many._nav_row.children) == [
            ("paginated_first", "\u23ee", None, "secondary", True, None),
            ("paginated_prev", "\u25c0", None, "secondary", True, None),
            ("paginated_goto", "1/6", None, "primary", False, None),
            ("paginated_next", "\u25b6", None, "secondary", False, None),
            ("paginated_last", "\u23ed", None, "secondary", False, None),
        ]

    def test_a_region_full_compact_and_below_the_threshold(self):
        from cascadeui.components.patterns import PaginatedRegion

        region = PaginatedRegion(items=list(range(30)), per_page=5, key="list")
        small = PaginatedRegion(items=list(range(10)), per_page=5, key="s")

        assert self._shape(region.control_buttons(view=None)) == [
            ("region_list_first", "\u23ee", None, "secondary", True, None),
            ("region_list_prev", "\u25c0", None, "secondary", True, None),
            ("region_list_goto", "1/6", None, "primary", False, None),
            ("region_list_next", "\u25b6", None, "secondary", False, None),
            ("region_list_last", "\u23ed", None, "secondary", False, None),
        ]
        assert self._shape(region.control_buttons(view=None, compact=True)) == [
            ("region_list_prev", "\u25c0", None, "secondary", True, None),
            ("region_list_goto", "1/6", None, "primary", False, None),
            ("region_list_next", "\u25b6", None, "secondary", False, None),
        ]
        assert self._shape(small.control_buttons(view=None)) == [
            ("region_s_prev", "\u25c0", None, "secondary", True, None),
            ("region_s_indicator", "Page 1/2", None, "secondary", True, None),
            ("region_s_next", "\u25b6", None, "secondary", False, None),
        ]


class TestSetPageIsNowShowPage:
    """The view's ``set_page()`` is ``show_page()``, the name the region uses
    for the same call; the old name warns, names the new one, and still draws."""

    def _view(self):
        pages = [[Container(TextDisplay(chr(65 + i)))] for i in range(3)]
        view = PaginatedLayoutView(interaction=_make_interaction(), pages=pages)
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        return view

    async def test_the_old_name_warns_and_still_draws(self):
        view = self._view()

        with pytest.warns(
            DeprecationWarning, match=r"set_page\(\) is deprecated since 4\.3\.0"
        ) as seen:
            await view.set_page(2)

        assert "call show_page() instead" in str(seen[0].message)
        assert view.current_page == 2
        view._message.edit.assert_awaited()

    def test_an_override_of_the_old_name_is_called_through_the_new_one(self):
        with pytest.warns(DeprecationWarning, match=r"overrides set_page\(\)"):

            class Jumper(PaginatedLayoutView):
                async def set_page(self, page, *, notify=True):
                    return "mine"

        assert Jumper.show_page is Jumper.__dict__["set_page"]


class TestSetPage:
    """show_page() clamps, fires on_page_changed, and re-renders the target page."""

    def _view(self, pages_count=3):
        pages = [[Container(TextDisplay(chr(65 + i)))] for i in range(pages_count)]
        view = PaginatedLayoutView(interaction=_make_interaction(), pages=pages)
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        return view

    async def test_renders_the_target_not_a_stale_page(self):
        view = self._view(pages_count=3)  # pages A, B, C
        await view.show_page(2)
        assert view.current_page == 2
        text = " ".join(
            getattr(t, "content", "") for t in view.walk_children() if isinstance(t, TextDisplay)
        )
        assert "C" in text
        assert "A" not in text

    async def test_clamps_out_of_range(self):
        view = self._view(pages_count=3)
        await view.show_page(99)
        assert view.current_page == 2
        await view.show_page(-5)
        assert view.current_page == 0

    async def test_fires_on_page_changed(self):
        calls = []

        class Tracked(PaginatedLayoutView):
            async def on_page_changed(self, page):
                calls.append(page)

        view = Tracked(
            interaction=_make_interaction(),
            pages=[[Container(TextDisplay("A"))], [Container(TextDisplay("B"))]],
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        await view.show_page(1)
        assert calls == [1]
        assert view.current_page == 1

    @pytest.mark.parametrize("page", [1.5, "2", True], ids=["float", "str", "bool"])
    async def test_a_page_that_is_not_an_int_is_refused_before_the_hook(self, page):
        """A float fired on_page_changed(1.5) before the page lookup raised;
        a str raised a bare comparison error naming no parameter."""
        calls = []

        class Tracked(PaginatedLayoutView):
            async def on_page_changed(self, page):
                calls.append(page)

        view = Tracked(
            interaction=_make_interaction(),
            pages=[[Container(TextDisplay("A"))], [Container(TextDisplay("B"))]],
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        with pytest.raises(TypeError, match="show_page: page must be an int"):
            await view.show_page(page)

        assert calls == []
        assert view.current_page == 0
        view._message.edit.assert_not_awaited()

    @pytest.mark.parametrize("cls", [PaginatedView, PaginatedLayoutView])
    @pytest.mark.parametrize("pages", ["abc", 5, {"a": 1}], ids=["str", "int", "mapping"])
    def test_pages_that_are_not_a_list_of_pages_are_refused(self, cls, pages):
        """A str paged one character at a time; an int raised len()'s message."""
        with pytest.raises(TypeError, match=rf"{cls.__name__}: pages must be a list of pages"):
            cls(interaction=_make_interaction(), pages=pages)

    @pytest.mark.parametrize("cls", [PaginatedView, PaginatedLayoutView])
    def test_a_refused_pages_leaves_no_subscriber(self, cls):
        """A refused constructor leaves nothing holding the view alive."""
        from cascadeui.state.singleton import get_store

        store = get_store()
        before = set(store._view_subscriptions)

        with pytest.raises(TypeError, match=rf"{cls.__name__}: pages must be a list of pages"):
            cls(interaction=_make_interaction(), pages="abc")

        assert set(store._view_subscriptions) == before

    async def test_v1_reload_ships_the_embed(self):
        view = PaginatedView(
            interaction=_make_interaction(),
            pages=[discord.Embed(title="P0"), discord.Embed(title="P1")],
        )
        view.refresh = AsyncMock()
        await view.reload()
        embed = view.refresh.call_args.kwargs.get("embed")
        assert embed is not None  # was the empty-kwargs no-op before the fix


class TestPageCursorRewindsWhenTheEditNeverLanded:
    """The cursor moves before the repaint, so a dropped edit desyncs them.

    Left alone the reader sees the old page while the view believes it
    moved, and the next press advances from the new position -- skipping a
    page the reader never saw.
    """

    @staticmethod
    async def _view(cls, formatter):
        view = await cls.from_data(list(range(30)), per_page=5, formatter=formatter)
        view.interaction = _make_interaction()
        view.user_id = 1
        view.guild_id = 2
        message = MagicMock()
        message.id = 999
        message.edit = AsyncMock()
        view._message = message
        await view.show_page(1)
        return view, message

    @pytest.mark.parametrize(
        "cls,formatter",
        [
            (PaginatedLayoutView, lambda chunk: [TextDisplay(str(chunk))]),
            (PaginatedView, lambda chunk: {"content": str(chunk)}),
        ],
        ids=["v2", "v1"],
    )
    async def test_a_dropped_page_turn_does_not_skip_a_page(self, cls, formatter):
        view, message = await self._view(cls, formatter)

        message.edit = AsyncMock(side_effect=aiohttp.ClientOSError(104, "reset"))
        await view._make_step_callback(1)(_make_interaction())
        assert view.current_page == 1, "cursor must stay where the screen still is"

        message.edit = AsyncMock()
        await view._make_step_callback(1)(_make_interaction())
        assert view.current_page == 2, "the recovery press advances one page, not two"

    @pytest.mark.parametrize(
        "cls,formatter",
        [
            (PaginatedLayoutView, lambda chunk: [TextDisplay(str(chunk))]),
            (PaginatedView, lambda chunk: {"content": str(chunk)}),
        ],
        ids=["v2", "v1"],
    )
    async def test_a_successful_page_turn_keeps_its_cursor(self, cls, formatter):
        view, _message = await self._view(cls, formatter)

        await view._make_step_callback(1)(_make_interaction())

        assert view.current_page == 2
        assert view.refresh_degraded is False

    async def test_a_rebuild_caller_moves_no_cursor_to_rewind(self):
        """``refresh_data`` passes no previous page, so nothing rewinds."""
        view, message = await self._view(
            PaginatedLayoutView, lambda chunk: [TextDisplay(str(chunk))]
        )
        message.edit = AsyncMock(side_effect=aiohttp.ClientOSError(104, "reset"))

        await view.refresh_data(list(range(30)))

        assert view.current_page == 1

    @pytest.mark.parametrize(
        "cls,formatter",
        [
            (PaginatedLayoutView, lambda chunk: [TextDisplay(str(chunk))]),
            (PaginatedView, lambda chunk: {"content": str(chunk)}),
        ],
        ids=["v2", "v1"],
    )
    async def test_a_refused_page_turn_does_not_skip_a_page(self, cls, formatter):
        # Discord refusing the edit raises out of refresh(), and the screen
        # never left page 2.
        view, message = await self._view(cls, formatter)

        message.edit = AsyncMock(
            side_effect=discord.HTTPException(
                MagicMock(status=400, reason="Bad Request"), "Invalid Form Body"
            )
        )
        with pytest.raises(discord.HTTPException):
            await view._make_step_callback(1)(_make_interaction())
        assert view.current_page == 1, "cursor must stay where the screen still is"
        if cls is PaginatedLayoutView:
            assert view._page_content_items[0].content == "[5, 6, 7, 8, 9]"
        else:
            assert "2/6" in view._indicator_btn.label

        message.edit = AsyncMock()
        await view._make_step_callback(1)(_make_interaction())
        assert view.current_page == 2, "the recovery press advances one page, not two"

    async def test_a_page_whose_fetch_raises_does_not_move_the_cursor(self):
        async def fetch(offset, limit):
            if offset >= 10:
                raise RuntimeError("database unavailable")
            return list(range(offset, offset + limit))

        view = PaginatedLayoutView.from_cursor(
            fetch,
            total=30,
            per_page=5,
            formatter=lambda chunk: [TextDisplay(str(chunk))],
            interaction=_make_interaction(),
        )
        view.user_id = 1
        view.guild_id = 2
        message = MagicMock()
        message.id = 999
        message.edit = AsyncMock()
        view._message = message
        await view.show_page(1)
        message.edit.reset_mock()

        with pytest.raises(RuntimeError, match="database unavailable"):
            await view._make_step_callback(1)(_make_interaction())

        assert view.current_page == 1
        message.edit.assert_not_awaited()
        assert view._page_content_items[0].content == "[5, 6, 7, 8, 9]"

    async def test_a_cancelled_page_turn_keeps_its_cursor(self):
        # A cancel can land after Discord applied the edit, so the outcome is
        # unknown and the cursor stays where the turn put it.
        view, message = await self._view(
            PaginatedLayoutView, lambda chunk: [TextDisplay(str(chunk))]
        )

        message.edit = AsyncMock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await view._make_step_callback(1)(_make_interaction())

        assert view.current_page == 2


# // ========================================( A render that outlasts a close )======================================== // #


class TestAPageRenderThatOutlastsAClose:
    """A cursor page render whose fetch was still running when its view
    closed shipped nothing after the close froze the page it left. The
    fetched page goes out with the controls as the close left them."""

    @pytest.mark.parametrize("version", ["v1", "v2"])
    async def test_the_fetched_page_ships_after_the_close(self, version):
        fetching, release = asyncio.Event(), asyncio.Event()

        async def fetch(offset, limit):
            if offset:
                fetching.set()
                await release.wait()
            return list(range(offset, offset + limit))

        if version == "v1":
            view = PaginatedView.from_cursor(
                fetch,
                total=10,
                per_page=5,
                formatter=lambda chunk: discord.Embed(title=str(chunk)),
                interaction=_make_interaction(),
            )
        else:
            view = PaginatedLayoutView.from_cursor(
                fetch,
                total=10,
                per_page=5,
                formatter=lambda chunk: [TextDisplay(str(chunk))],
                interaction=_make_interaction(),
            )
        await view.send()
        turn = asyncio.create_task(view.show_page(1))
        await asyncio.wait_for(fetching.wait(), 2)
        await view.exit(delete_message=False)
        shipped = _snapshot_edits(view)
        release.set()
        await asyncio.wait_for(turn, 2)

        assert len(shipped) == 1
        if version == "v1":
            assert shipped[0]["embed"].title == "[5, 6, 7, 8, 9]"
        else:
            assert "[5, 6, 7, 8, 9]" in shipped[0]["texts"]
            assert shipped[0]["buttons"] and all(shipped[0]["buttons"])

    @pytest.mark.parametrize("version", ["v1", "v2"])
    async def test_a_page_render_queued_behind_the_close_never_fetches(self, version):
        """A cursor page render that waited for the turn while its view closed
        would fetch its page from the closed view. Only the render already
        fetching ships; the queued one stops before it fetches."""
        fetching, release = asyncio.Event(), asyncio.Event()
        offsets = []

        async def fetch(offset, limit):
            offsets.append(offset)
            if offset and not release.is_set():
                fetching.set()
                await release.wait()
            return list(range(offset, offset + limit))

        if version == "v1":
            view = PaginatedView.from_cursor(
                fetch,
                total=10,
                per_page=5,
                formatter=lambda chunk: discord.Embed(title=str(chunk)),
                interaction=_make_interaction(),
            )
        else:
            view = PaginatedLayoutView.from_cursor(
                fetch,
                total=10,
                per_page=5,
                formatter=lambda chunk: [TextDisplay(str(chunk))],
                interaction=_make_interaction(),
            )
        await view.send()
        turn = asyncio.create_task(view.show_page(1))
        await asyncio.wait_for(fetching.wait(), 2)
        queued = asyncio.create_task(view.refresh_pages())
        await asyncio.sleep(0)
        await view.exit(delete_message=False)
        shipped = _snapshot_edits(view)
        fetched_before_release = len(offsets)
        release.set()
        await asyncio.wait_for(asyncio.gather(turn, queued), 2)

        assert offsets[fetched_before_release:] == []
        assert len(shipped) == 1

    async def test_a_v1_page_keeps_its_embed_when_a_newer_render_set_only_the_tree(self):
        """Another task's refresh() covered the page's tree before the close,
        and the late render then sent nothing, so the fetched page never
        reached the frozen panel."""
        fetching, release = asyncio.Event(), asyncio.Event()

        async def fetch(offset, limit):
            if offset:
                fetching.set()
                await release.wait()
            return list(range(offset, offset + limit))

        view = PaginatedView.from_cursor(
            fetch,
            total=10,
            per_page=5,
            formatter=lambda chunk: discord.Embed(title=str(chunk)),
            interaction=_make_interaction(),
        )
        await view.send()
        turn = asyncio.create_task(view.show_page(1))
        await asyncio.wait_for(fetching.wait(), 2)
        view.add_item(discord.ui.Button(label="Note", disabled=True, row=4))
        assert await view.refresh() is RenderOutcome.RENDERED
        await view.exit(delete_message=False)
        shipped = _snapshot_edits(view)
        release.set()
        await asyncio.wait_for(turn, 2)

        assert [edit["embed"].title for edit in shipped if edit["embed"]] == ["[5, 6, 7, 8, 9]"]

    async def test_a_v1_reload_whose_load_outlasts_the_close_ships(self):
        """reload() decided the late render ships once on_load returned, and
        the page render it went through declined it again on finding the view
        closed, so a V1 paginator kept the frozen panel and reported CLOSED."""
        building, release = asyncio.Event(), asyncio.Event()

        class _Loading(PaginatedView):
            gate = False

            async def on_load(self):
                await super().on_load()
                if self.gate:
                    building.set()
                    await release.wait()

        view = await _Loading.from_data(
            items=list(range(4)),
            per_page=2,
            formatter=lambda chunk: discord.Embed(title=str(chunk)),
            interaction=_make_interaction(),
        )
        await view.send()
        view.gate = True
        reload = asyncio.create_task(view.reload())
        await asyncio.wait_for(building.wait(), 2)
        await view.exit(delete_message=False)
        shipped = _snapshot_edits(view)
        release.set()

        assert await asyncio.wait_for(reload, 2) is RenderOutcome.RENDERED
        assert [edit["embed"].title for edit in shipped] == ["[0, 1]"]
