"""Tests for PaginatedLayoutView (V2 pagination)."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ui import ActionRow, Container, LayoutView, TextDisplay
from helpers import make_interaction as _make_interaction

from cascadeui.views.layout import StatefulLayoutView
from cascadeui.views.patterns import PaginatedLayoutView


def _tree_text(view) -> str:
    """Every TextDisplay in the view's tree, joined.

    A page turn is only correct if the body changed, and the edit call
    reports nothing about what the edit carried.
    """
    return "\n".join(item.content for item in view.walk_children() if isinstance(item, TextDisplay))


class TestPaginatedLayoutViewInit:
    """Basic init and inheritance tests."""

    def test_is_subclass_of_stateful_layout_view(self):
        assert issubclass(PaginatedLayoutView, StatefulLayoutView)

    def test_is_subclass_of_layout_view(self):
        assert issubclass(PaginatedLayoutView, LayoutView)

    def test_init_with_string_pages(self):
        interaction = _make_interaction()
        pages = ["Page 1", "Page 2", "Page 3"]
        view = PaginatedLayoutView(interaction=interaction, pages=pages)

        assert view.current_page == 0
        assert len(view.pages) == 3

    def test_init_with_component_pages(self):
        interaction = _make_interaction()
        pages = [
            [Container(TextDisplay("Page 1"))],
            [Container(TextDisplay("Page 2"))],
        ]
        view = PaginatedLayoutView(interaction=interaction, pages=pages)

        assert len(view.pages) == 2

    def test_has_navigation_buttons(self):
        """View should contain at least one ActionRow with nav buttons."""
        interaction = _make_interaction()
        pages = ["Page 1", "Page 2"]
        view = PaginatedLayoutView(interaction=interaction, pages=pages)

        action_rows = [c for c in view.children if isinstance(c, ActionRow)]
        assert len(action_rows) >= 1

    def test_empty_pages(self):
        interaction = _make_interaction()
        view = PaginatedLayoutView(interaction=interaction, pages=[])

        assert view.current_page == 0

    def test_a_page_callable_the_render_cannot_call_is_refused(self):
        """A page callable runs with no arguments when its page is drawn, so
        a wrong one on a later page raised on the page turn that reached it,
        naming neither the page nor pages=."""
        pages = [[Container(TextDisplay("one"))], lambda guild: [TextDisplay("two")]]
        with pytest.raises(
            TypeError,
            match=r"PaginatedLayoutView: pages\[1\] <lambda>\(guild\) cannot be called with no",
        ):
            PaginatedLayoutView(interaction=_make_interaction(), pages=pages)

    def test_an_async_page_callable_is_refused(self):
        """A page is drawn synchronously: an async one put a coroutine where
        the page's items go, raising ``expected Item not coroutine`` at
        construction for page one and on the page turn for any later page."""

        async def later_page():
            return [TextDisplay("two")]

        with pytest.raises(TypeError, match=r"pages\[1\] later_page\(\) is async"):
            PaginatedLayoutView(
                interaction=_make_interaction(),
                pages=[[Container(TextDisplay("one"))], later_page],
            )

    def test_a_page_callable_taking_nothing_is_accepted_and_drawn(self):
        """The guard must not cost the shape the render calls."""
        view = PaginatedLayoutView(
            interaction=_make_interaction(), pages=[lambda: [Container(TextDisplay("drawn"))]]
        )
        assert "drawn" in _tree_text(view)
        view.stop()

    async def _later_page_raises(self, page, refusal):
        view = PaginatedLayoutView(
            interaction=_make_interaction(),
            pages=[[Container(TextDisplay("one"))], [Container(TextDisplay("two"))]],
        )
        view.pages[1] = page
        with pytest.raises(TypeError, match=rf"PaginatedLayoutView: pages\[1\] .*{refusal}"):
            await view._go_to_page(1)
        view.stop()

    async def test_a_page_callable_set_after_construction_is_refused_when_drawn(self):
        """Pages assigned in on_load() or by refresh_data() skip the
        constructor's check; one that cannot be called with no arguments
        raised Python's own message, naming neither the page nor pages=."""

        def needs_row(row):
            return [TextDisplay("two")]

        await self._later_page_raises(needs_row, r"cannot be called with no arguments")

    async def test_an_async_page_callable_set_after_construction_is_refused_when_drawn(self):
        """It put a coroutine where the page's items go and raised
        ``expected Item not coroutine``, with a never-awaited warning."""

        async def later():
            return [TextDisplay("two")]

        await self._later_page_raises(later, r"is async")


class TestPaginatedLayoutViewNavigation:
    """Page navigation tests."""

    async def test_update_page_changes_content(self):
        interaction = _make_interaction()
        pages = ["Page 1", "Page 2", "Page 3"]
        view = PaginatedLayoutView(interaction=interaction, pages=pages)
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        assert "Page 1" in _tree_text(view)

        view.current_page = 1
        await view._update_page()

        view._message.edit.assert_called_once()
        # The name promises content. Asserting the edit fired would pass on
        # an _update_page that shipped the same tree it already had.
        rendered = _tree_text(view)
        assert "Page 2" in rendered
        assert "Page 1" not in rendered

    async def test_update_page_rebuilds_view(self):
        interaction = _make_interaction()
        pages = ["Page A", "Page B"]
        view = PaginatedLayoutView(interaction=interaction, pages=pages)
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        initial_children = list(view.children)

        view.current_page = 1
        await view._update_page()

        assert view._message.edit.called
        # The tree is recomposed from scratch, so the old children are gone
        # rather than mutated in place.
        assert view.children != initial_children
        assert "Page B" in _tree_text(view)


class TestPaginatedLayoutViewFromData:
    """from_data classmethod tests."""

    async def test_from_data_creates_view(self):
        items = list(range(25))

        def formatter(chunk):
            text = "\n".join(str(x) for x in chunk)
            return [Container(TextDisplay(text))]

        interaction = _make_interaction()
        view = await PaginatedLayoutView.from_data(
            items=items,
            per_page=10,
            formatter=formatter,
            interaction=interaction,
        )

        assert isinstance(view, PaginatedLayoutView)
        assert len(view.pages) == 3  # 10 + 10 + 5

    async def test_from_data_async_formatter(self):
        items = ["a", "b", "c"]

        async def formatter(chunk):
            return [Container(TextDisplay(", ".join(chunk)))]

        interaction = _make_interaction()
        view = await PaginatedLayoutView.from_data(
            items=items,
            per_page=2,
            formatter=formatter,
            interaction=interaction,
        )

        assert len(view.pages) == 2  # ["a","b"] and ["c"]

    async def test_refresh_data(self):
        items = list(range(20))

        def formatter(chunk):
            return [Container(TextDisplay(str(len(chunk))))]

        interaction = _make_interaction()
        view = await PaginatedLayoutView.from_data(
            items=items, per_page=10, formatter=formatter, interaction=interaction
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        assert len(view.pages) == 2

        await view.refresh_data(list(range(30)))
        assert len(view.pages) == 3

    async def test_refresh_data_takes_what_from_data_takes(self):
        """A generator reached len() and raised; from_data has always read one into a list."""

        def formatter(chunk):
            return [Container(TextDisplay(",".join(map(str, chunk))))]

        view = await PaginatedLayoutView.from_data(
            items=[1, 2], per_page=2, formatter=formatter, interaction=_make_interaction()
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await view.refresh_data(n for n in range(5))

        assert len(view.pages) == 3
        with pytest.raises(TypeError, match="refresh_data: items must be a sequence"):
            await view.refresh_data(5)

    @pytest.mark.parametrize("method", ["from_data", "refresh_data"])
    async def test_a_mapping_is_refused_naming_the_method(self, method):
        """Chunking sliced the dict, which raised KeyError naming a slice."""

        def formatter(chunk):
            return [Container(TextDisplay(",".join(map(str, chunk))))]

        view = await PaginatedLayoutView.from_data(
            items=[1, 2], per_page=1, formatter=formatter, interaction=_make_interaction()
        )
        with pytest.raises(TypeError, match=rf"(?s){method}: items must be a sequence.*values\(\)"):
            if method == "from_data":
                await PaginatedLayoutView.from_data(
                    items={"a": 1, "b": 2}, per_page=1, formatter=formatter
                )
            else:
                await view.refresh_data({"a": 1, "b": 2})

    async def test_refresh_data_clamps_page(self):
        items = list(range(30))

        def formatter(chunk):
            return [Container(TextDisplay("x"))]

        interaction = _make_interaction()
        view = await PaginatedLayoutView.from_data(
            items=items, per_page=10, formatter=formatter, interaction=interaction
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        view.current_page = 2  # Last page

        # Shrink data so page 2 no longer exists
        await view.refresh_data(list(range(5)))
        assert view.current_page == 0

    async def test_refresh_data_requires_from_data(self):
        interaction = _make_interaction()
        view = PaginatedLayoutView(interaction=interaction, pages=["A", "B"])

        with pytest.raises(RuntimeError, match="from_data"):
            await view.refresh_data([1, 2, 3])

    async def test_overlapping_refresh_data_calls_leave_the_last_one_on_screen(self):
        """With an async formatter, an earlier call that formatted more slowly
        finished last and put the older data back on screen."""
        release_older = asyncio.Event()

        async def formatter(chunk):
            if chunk == ["old"]:
                await release_older.wait()
            return [Container(TextDisplay(",".join(chunk)))]

        view = await PaginatedLayoutView.from_data(
            items=["first"], per_page=5, formatter=formatter, interaction=_make_interaction()
        )
        await view.send()
        older = asyncio.create_task(view.refresh_data(["old"]))
        await asyncio.sleep(0)
        newer = asyncio.create_task(view.refresh_data(["new"]))
        await asyncio.sleep(0)
        release_older.set()
        await asyncio.gather(older, newer)

        shown = [
            item.content
            for item in view.pages[0][0].walk_children()
            if isinstance(item, TextDisplay)
        ]
        assert shown == ["new"]


class TestWhatAPageTakes:
    """A V2 page takes what the other V2 builders take, and anything else is
    refused naming its place in ``pages``. These shapes raised discord.py's
    ``expected Item not tuple`` from inside the library, naming no page."""

    @pytest.mark.parametrize(
        "make, shown",
        [
            (lambda: (Container(TextDisplay("A")),), "A"),
            (lambda: ["text A"], "text A"),
            (lambda: (lambda: (Container(TextDisplay("A")),)), "A"),
            (lambda: (lambda: "text A"), "text A"),
            (lambda: (lambda: (x for x in [TextDisplay("A")])), "A"),
        ],
        ids=["tuple", "text-in-list", "callable-tuple", "callable-text", "callable-generator"],
    )
    async def test_a_page_shaped_as_the_other_builders_take_is_drawn(self, make, shown):
        view = PaginatedLayoutView(pages=[make(), make()], interaction=_make_interaction())
        view._message = MagicMock(id=1)
        view._message.edit = AsyncMock()

        await view.show_page(1)

        assert shown in _tree_text(view)
        view._message.edit.assert_called_once()

    @pytest.mark.parametrize(
        "page, refusal",
        [
            ({"content": "A"}, r"(?s)pages\[1\] is dict.*PaginatedView \(V1\) page"),
            (5, r"pages\[1\] is int"),
            ((x for x in [TextDisplay("A")]), r"pages\[1\] is a generator"),
            ([TextDisplay("A"), 5], r"pages\[1\] is a list holding int"),
        ],
        ids=["dict", "int", "generator", "list-holding-int"],
    )
    def test_a_page_of_another_type_is_refused_when_the_view_is_built(self, page, refusal):
        with pytest.raises(TypeError, match=refusal):
            PaginatedLayoutView(pages=["first", page], interaction=_make_interaction())

    def test_a_blank_text_page_is_refused_naming_the_page(self):
        """Refused as None is, but the message named card(), which the caller never wrote."""
        with pytest.raises(ValueError, match=r"^PaginatedLayoutView: pages\[1\] is empty text\."):
            PaginatedLayoutView(pages=["first", "   "], interaction=_make_interaction())

    async def test_a_page_callable_that_returns_nothing_is_refused_when_its_page_is_drawn(self):
        view = PaginatedLayoutView(pages=["first", lambda: None], interaction=_make_interaction())
        view._message = MagicMock(id=1)
        view._message.edit = AsyncMock()

        with pytest.raises(TypeError, match=r"pages\[1\] returned None\."):
            await view.show_page(1)

        assert view.current_page == 0, "the cursor stays on the page still shown"

    async def test_a_formatter_that_returns_nothing_is_refused_naming_the_page(self):
        """None marks a page not loaded yet, so a from_data() page of None
        showed "Loading..." with nothing to replace it."""
        with pytest.raises(TypeError, match=r"formatter returned None for page 2"):
            await PaginatedLayoutView.from_data(
                ["a", "b"], 1, lambda chunk: None if chunk == ["b"] else chunk[0]
            )

    async def test_refresh_data_refuses_a_page_of_nothing_and_keeps_its_pages(self):
        view = await PaginatedLayoutView.from_data(
            ["a"], 1, lambda chunk: chunk[0], interaction=_make_interaction()
        )
        view._formatter = lambda chunk: None

        with pytest.raises(TypeError, match=r"formatter returned None for page 1"):
            await view.refresh_data(["b"])

        assert view.pages == ["a"]

    def test_a_page_of_none_given_directly_still_reads_as_not_loaded(self):
        """``pages=[None, ...]`` is how a view that fills its own pages
        marks one it has not loaded; only a formatter's None is refused."""
        view = PaginatedLayoutView(pages=[None, "B"], interaction=_make_interaction())

        assert "Loading..." in _tree_text(view)


class TestATextPageIsACard:
    """A page given as text is drawn as ``card(text)``, in the theme's accent,
    as are the "Loading..." and "No pages." placeholders. 3.14.2 drew all three
    in a plain container with no accent bar."""

    @staticmethod
    def _gold():
        from cascadeui.theming.core import Theme

        return Theme("gold", {"accent_colour": discord.Color.gold()})

    def _view(self, pages):
        cls = type("_Pages", (PaginatedLayoutView,), {"theme": self._gold()})
        return cls(pages=pages, interaction=_make_interaction())

    @staticmethod
    def _cards(view):
        return [item for item in view.children if isinstance(item, Container)]

    async def test_a_text_page_shows_the_themes_accent_on_every_page(self):
        view = self._view(["A", "B"])
        view._message = MagicMock(id=1)
        view._message.edit = AsyncMock()

        assert [c.accent_colour for c in self._cards(view)] == [discord.Color.gold()]
        await view.show_page(1)

        assert _tree_text(view).startswith("B")
        assert [c.accent_colour for c in self._cards(view)] == [discord.Color.gold()]

    def test_the_placeholders_show_the_themes_accent(self):
        loading = self._view([None, "B"])
        empty = self._view([])

        assert [c.accent_colour for c in self._cards(loading)] == [discord.Color.gold()]
        assert [c.accent_colour for c in self._cards(empty)] == [discord.Color.gold()]

    def test_a_container_the_caller_built_keeps_its_own_look(self):
        view = self._view([Container(TextDisplay("A")), "B"])

        assert [c.accent_colour for c in self._cards(view)] == [None]


class TestEmptyingThePages:
    """``refresh_data([])`` and ``refresh_pages(new_total=0)`` sent no edit,
    so the message kept showing the last page's items."""

    async def test_refresh_data_to_nothing_shows_the_no_pages_card(self):
        view = await PaginatedLayoutView.from_data(
            ["a", "b", "c"], 1, lambda chunk: chunk[0], interaction=_make_interaction()
        )
        view._message = MagicMock(id=1)
        view._message.edit = AsyncMock()

        await view.refresh_data([])

        view._message.edit.assert_called_once()
        assert _tree_text(view) == "No pages."
        assert not any(isinstance(item, ActionRow) for item in view.children)

    async def test_refresh_pages_to_no_rows_shows_the_no_pages_card(self):
        async def fetch(offset, limit):
            return ["row"]

        view = PaginatedLayoutView.from_cursor(
            fetch,
            total=3,
            per_page=1,
            formatter=lambda chunk: chunk[0],
            interaction=_make_interaction(),
        )
        await view.on_load()
        view._message = MagicMock(id=1)
        view._message.edit = AsyncMock()

        await view.refresh_pages(new_total=0)

        view._message.edit.assert_called_once()
        assert _tree_text(view) == "No pages."

    async def test_a_setting_changed_on_a_sent_empty_v1_view_still_ships(self):
        """The record that the message already says "No pages." skipped the
        render before the controls were matched, so an Exit button turned on
        never appeared."""
        from cascadeui import PaginatedView, RenderOutcome
        from cascadeui.testing import stub_interaction

        view = PaginatedView(pages=[], interaction=stub_interaction())
        await view.send()
        view.set_class_attribute("auto_exit_button", True)

        assert await view.redraw() is RenderOutcome.RENDERED
        assert "Exit" in [getattr(item, "label", None) for item in view.children]

    @pytest.mark.parametrize("layout", [False, True], ids=["v1", "v2"])
    async def test_a_state_change_on_a_sent_empty_view_edits_nothing(self, layout):
        """The empty state is drawn once: V2 by the tree's digest, V1 by its
        record, since a V1 edit carries its text, which no digest skips."""
        from cascadeui import PaginatedView
        from cascadeui.testing import stub_interaction

        cls = PaginatedLayoutView if layout else PaginatedView
        view = cls(pages=[], interaction=stub_interaction())
        await view.send()
        edits = len(view.message.edits)

        await view.on_state_changed(view.state_store.state)
        await view.on_state_changed(view.state_store.state)

        assert len(view.message.edits) == edits

    async def test_the_empty_state_comes_back_after_other_text_replaced_it(self):
        """The record that the message shows the empty state outlived an edit of
        the caller's that replaced the text, so redraw() skipped the message."""
        from cascadeui import PaginatedView, RenderOutcome
        from cascadeui.testing import stub_interaction

        view = PaginatedView(pages=[], interaction=stub_interaction())
        await view.send()
        await view.refresh(content="Loading...")

        assert await view.redraw() == RenderOutcome.RENDERED
        assert view.message.content == "No pages."
        edits = len(view.message.edits)
        await view.on_state_changed(view.state_store.state)
        assert len(view.message.edits) == edits

    async def test_the_text_send_was_given_shows_above_the_empty_state(self):
        """A V1 view sent with text and no pages showed the text alone, and one
        whose pages emptied later showed "No pages." alone: the same state drew
        two messages, each missing one of the two."""
        from cascadeui import PaginatedView, RenderOutcome
        from cascadeui.testing import stub_interaction

        view = PaginatedView(pages=[], interaction=stub_interaction())
        await view.send(content="Header")
        assert view.message.content == "Header\nNo pages."
        edits = len(view.message.edits)
        await view.on_state_changed(view.state_store.state)
        assert len(view.message.edits) == edits

        emptied = await PaginatedView.from_data(
            [discord.Embed(title="P1")],
            per_page=1,
            formatter=lambda chunk: chunk[0],
            interaction=stub_interaction(),
        )
        await emptied.send(content="Header")
        assert await emptied.refresh_data([]) == RenderOutcome.RENDERED
        assert emptied.message.content == "Header\nNo pages."

        edits = len(emptied.message.edits)
        await emptied.on_state_changed(emptied.state_store.state)
        assert len(emptied.message.edits) == edits

        await emptied.refresh_data([discord.Embed(title="P2")])
        assert emptied.message.content == "Header"

    async def test_popping_back_to_an_empty_view_shows_the_empty_state(self):
        """A pop back to an empty V1 view named no text of its own, so the
        message showed the header alone, with nothing saying it was empty."""
        from cascadeui import PaginatedView, StatefulView
        from cascadeui.testing import stub_interaction

        view = PaginatedView(pages=[], interaction=stub_interaction())
        await view.send(content="Header")
        message = view.message
        child = await view.push(
            StatefulView, interaction=stub_interaction(), rebuild=lambda v: {"content": "Child"}
        )
        assert message.content == "Child"

        await child.pop(interaction=stub_interaction())
        assert message.content == "Header\nNo pages."

    async def test_text_with_no_room_for_the_empty_state_shows_alone(self):
        """Discord refuses content past 2000 characters, so text that leaves no
        room for the empty state's line keeps the message to itself."""
        from cascadeui import PaginatedView
        from cascadeui.testing import stub_interaction

        header = "h" * 1995
        view = PaginatedView(pages=[], interaction=stub_interaction())
        await view.send(content=header)
        assert view.message.content == header

    async def test_a_message_given_since_is_not_taken_for_the_empty_state(self):
        """The view moved to another message, and a bare refresh landed its buttons
        there: the record must not still say the text there is the empty state."""
        from cascadeui import PaginatedView, RenderOutcome
        from cascadeui.testing import stub_interaction, stub_message

        view = PaginatedView(pages=[], interaction=stub_interaction())
        await view.send()
        other = stub_message()
        other.content = "Something else"
        assert other.id != view.message.id
        view.message = other
        await view.refresh()

        assert await view.redraw() == RenderOutcome.RENDERED
        assert other.content == "No pages."


class TestArrowEmoji:
    """An arrow given an emoji showed its default glyph beside it, and a
    label of None or "" fell back to the glyph, so no arrow could show an
    emoji alone (a custom server emoji cannot be a label)."""

    def _arrows(self, view):
        return {
            button.custom_id: (button.label, str(button.emoji) if button.emoji else None)
            for button in view._nav_row.children
        }

    def test_an_emoji_stands_in_for_the_default_glyph(self):
        class Arrows(PaginatedLayoutView):
            prev_button_emoji = "\N{LEFTWARDS BLACK ARROW}"
            last_button_emoji = "\N{BLACK RIGHTWARDS ARROW}"

        arrows = self._arrows(Arrows(pages=list("abcdef"), interaction=_make_interaction()))

        assert arrows["paginated_prev"] == (None, "\N{LEFTWARDS BLACK ARROW}")
        assert arrows["paginated_last"] == (None, "\N{BLACK RIGHTWARDS ARROW}")
        assert arrows["paginated_next"] == ("▶", None), "an arrow with no emoji is unchanged"

    def test_a_label_of_its_own_is_kept_beside_an_emoji(self):
        class Labeled(PaginatedLayoutView):
            prev_button_label = "Back"
            prev_button_emoji = "\N{LEFTWARDS BLACK ARROW}"
            next_button_label = ""

        arrows = self._arrows(Labeled(pages=["a", "b"], interaction=_make_interaction()))

        assert arrows["paginated_prev"] == ("Back", "\N{LEFTWARDS BLACK ARROW}")
        assert arrows["paginated_next"] == (
            "▶",
            None,
        ), "an empty label with no emoji keeps the glyph"


class TestPaginatedLayoutViewJump:
    """Jump buttons and go-to-page threshold tests."""

    def test_jump_buttons_appear_above_threshold(self):
        interaction = _make_interaction()
        pages = [f"Page {i}" for i in range(10)]
        view = PaginatedLayoutView(interaction=interaction, pages=pages)

        # Find the navigation ActionRow (last one usually)
        nav_row = None
        for child in view.children:
            if isinstance(child, ActionRow):
                # Check if it has paginated buttons
                for item in child.children:
                    if getattr(item, "custom_id", None) == "paginated_prev":
                        nav_row = child
                        break

        assert nav_row is not None
        custom_ids = [getattr(c, "custom_id", None) for c in nav_row.children]
        assert "paginated_first" in custom_ids
        assert "paginated_last" in custom_ids
        assert "paginated_goto" in custom_ids

    def test_no_jump_buttons_below_threshold(self):
        interaction = _make_interaction()
        pages = ["A", "B", "C"]
        view = PaginatedLayoutView(interaction=interaction, pages=pages)

        all_custom_ids = []
        for child in view.children:
            if isinstance(child, ActionRow):
                for item in child.children:
                    cid = getattr(item, "custom_id", None)
                    if cid:
                        all_custom_ids.append(cid)

        assert "paginated_first" not in all_custom_ids
        assert "paginated_last" not in all_custom_ids
        assert "paginated_indicator" in all_custom_ids


class TestPaginatedLayoutViewCursorRestore:
    """Cursor mode preloads the current page through ``on_load``.

    The V2 half of the contract ``TestFromCursor`` covers for V1: both
    versions restore a page index across a ``pop`` through the shared mixin,
    so both owe a fetch for the slot that index lands on.
    """

    @staticmethod
    def _make_fetch(total_items, track_calls=None):
        async def fetch(offset: int, limit: int):
            if track_calls is not None:
                track_calls.append((offset, limit))
            return list(range(offset, min(offset + limit, total_items)))

        return fetch

    @staticmethod
    def _formatter(chunk):
        return TextDisplay(f"Items: {chunk}")

    async def test_on_load_fetches_the_page_restored_across_a_pop(self):
        """The restored slot is fetched and the tree recomposed around it."""
        calls = []
        view = PaginatedLayoutView.from_cursor(
            self._make_fetch(40, track_calls=calls),
            total=40,
            per_page=4,
            formatter=self._formatter,
            interaction=_make_interaction(),
        )
        assert view.pages[7] is None

        view.restore_nav_state({"current_page": 7})
        await view.on_load()

        assert calls == [(28, 4)]
        assert isinstance(view.pages[7], TextDisplay)

    async def test_on_load_is_a_no_op_for_an_already_loaded_page(self):
        """No refetch, and no recompose, for a slot the cache already holds."""
        calls = []
        view = PaginatedLayoutView.from_cursor(
            self._make_fetch(40, track_calls=calls),
            total=40,
            per_page=4,
            formatter=self._formatter,
            interaction=_make_interaction(),
        )
        await view._ensure_page_loaded(0)
        calls.clear()

        await view.on_load()

        assert calls == []

    async def test_a_formatter_that_returns_nothing_is_refused_when_the_page_loads(self):
        """None is the unloaded placeholder, so the page showed "Loading..."
        and was fetched again on every render, with nothing raised."""
        view = PaginatedLayoutView.from_cursor(
            self._make_fetch(8),
            total=8,
            per_page=4,
            formatter=lambda chunk: None,
            interaction=_make_interaction(),
        )

        with pytest.raises(TypeError, match=r"formatter returned None for page 1"):
            await view.on_load()
        assert view.pages[0] is None
        view.stop()


class TestPopAfterRefreshData:
    async def test_pop_back_shows_the_refreshed_items(self):
        """pop() rebuilt the paginator from its constructor kwargs, which still
        held the items refresh_data had replaced."""
        from helpers import RenderableLayoutView

        class _Detail(RenderableLayoutView):
            pass

        def fmt(chunk):
            return [TextDisplay(", ".join(chunk))]

        view = await PaginatedLayoutView.from_data(
            ["old-a", "old-b"], 1, fmt, interaction=_make_interaction(user_id=1, guild_id=100)
        )
        await view.send()
        await view.refresh_data(["new-a", "new-b", "new-c"])
        detail = await view.push(_Detail, interaction=_make_interaction(user_id=1, guild_id=100))

        back = await detail.pop(interaction=_make_interaction(user_id=1, guild_id=100))

        texts = [c.content for c in back.walk_children() if isinstance(c, TextDisplay)]
        assert len(back.pages) == 3
        assert texts[0] == "new-a"

    async def test_pop_back_keeps_the_total_refresh_pages_set(self):
        """pop() rebuilt a cursor paginator from its constructor kwargs, which
        still held the total refresh_pages(new_total=) had replaced."""
        from helpers import RenderableLayoutView

        class _Detail(RenderableLayoutView):
            pass

        async def fetch(offset, limit):
            return [f"row-{offset}"]

        view = PaginatedLayoutView.from_cursor(
            fetch,
            total=2,
            per_page=1,
            formatter=lambda chunk: chunk[0],
            interaction=_make_interaction(user_id=1, guild_id=100),
        )
        await view.send()
        await view.refresh_pages(new_total=5)
        detail = await view.push(_Detail, interaction=_make_interaction(user_id=1, guild_id=100))

        back = await detail.pop(interaction=_make_interaction(user_id=1, guild_id=100))

        assert len(back.pages) == 5


# // ========================================( An empty paginator's theme )======================================== // #


class TestAnEmptyPaginatorReadsItsThemeAtTheRender:
    """The "No pages." card was drawn under ``get_theme()`` in ``__init__``,
    so an override reading a field set after ``super().__init__()`` raised
    from the constructor. The card takes the theme when it is sent."""

    async def test_it_constructs_and_sends_in_its_theme(self):
        from cascadeui import Theme

        class _Late(PaginatedLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.palette = Theme("late", {"accent_colour": discord.Color.gold()})

            def get_theme(self):
                return self.palette

        view = _Late(pages=[], interaction=_make_interaction())
        await view.send()

        cards = [item for item in view.children if isinstance(item, Container)]
        assert [card.accent_colour for card in cards] == [discord.Color.gold()]
