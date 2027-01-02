"""Tests for PaginatedView enhancements: jump buttons, go-to modal, from_data, stacked pages."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ui import TextDisplay
from helpers import confirm_screen
from helpers import make_interaction as _make_interaction
from helpers import until

from cascadeui import RenderOutcome
from cascadeui.state.singleton import get_store
from cascadeui.views.patterns import PaginatedLayoutView, PaginatedView


def _make_embeds(n):
    """Create n simple embeds for testing."""
    return [discord.Embed(title=f"Page {i + 1}") for i in range(n)]


def _get_custom_ids(view):
    """Return set of custom_ids from a view's children."""
    return {getattr(item, "custom_id", None) for item in view.children}


def _get_item(view, custom_id):
    """Find an item by custom_id."""
    for item in view.children:
        if getattr(item, "custom_id", None) == custom_id:
            return item
    return None


# // ========================================( Basic Pages )======================================== // #


class TestBasicPages:
    """PaginatedView accepts embed and string pages and tracks current_page."""

    async def test_embed_pages(self):
        """PaginatedView accepts Embed pages."""
        pages = _make_embeds(3)
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        assert view.pages == pages
        assert view.current_page == 0

    async def test_string_pages(self):
        """PaginatedView accepts string pages."""
        pages = ["Hello", "World", "Test"]
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        assert view.pages == pages

    @pytest.mark.parametrize("layout", [False, True], ids=["v1", "v2"])
    async def test_an_on_load_that_grows_the_pages_after_super_keeps_the_page(self, layout):
        """An eager view whose on_load() calls super() and then grows its page
        list had current_page clamped against the old list first, so the view
        landed on the old last page instead of the page asked for."""
        if layout:
            base, make = PaginatedLayoutView, lambda i: [TextDisplay(f"Page {i + 1}")]
        else:
            base, make = PaginatedView, lambda i: discord.Embed(title=f"Page {i + 1}")

        class Growing(base):
            async def on_load(self):
                await super().on_load()
                self.pages = [make(i) for i in range(5)]

        view = Growing(pages=[make(i) for i in range(2)], interaction=_make_interaction())
        view.current_page = 4

        await view.load()

        assert view.current_page == 4, f"the load moved the reader to page {view.current_page}"

    async def test_stacked_page_dict(self):
        """Pages can be dicts with embed and content keys."""
        embed = discord.Embed(title="Mixed")
        pages = [{"embed": embed, "content": "Text content"}]
        view = PaginatedView(pages=pages, interaction=_make_interaction())

        result = view.page_kwargs(pages[0])
        assert result["embed"] is embed
        assert result["content"] == "Text content"

    async def test_page_kwargs_embed(self):
        """page_kwargs handles plain Embeds: only includes 'embed' key."""
        embed = discord.Embed(title="Test")
        view = PaginatedView(pages=[embed], interaction=_make_interaction())

        result = view.page_kwargs(embed)
        assert result["embed"] is embed
        assert "content" not in result

    async def test_page_kwargs_string(self):
        """page_kwargs handles strings: only includes 'content' key."""
        view = PaginatedView(pages=["text"], interaction=_make_interaction())

        result = view.page_kwargs("text")
        assert result["content"] == "text"
        assert "embed" not in result

    @pytest.mark.parametrize(
        "page, shown",
        [
            (lambda: "two", "function"),
            (2, "int"),
            ([TextDisplay("two")], "list"),
            (None, "None"),
        ],
        ids=["callable", "int", "v2-items", "none"],
    )
    def test_a_page_of_another_type_is_refused_when_the_view_is_built(self, page, shown):
        """It extracted nothing, so page one's content stayed on screen under
        "Page 2/2", first found on the click that turned to it. A formatter
        that forgets its return makes the None page."""
        with pytest.raises(TypeError, match=rf"PaginatedView: pages\[1\] is {shown}"):
            PaginatedView(pages=["one", page], interaction=_make_interaction())

    @pytest.mark.parametrize(
        "page, refusal",
        [(None, r"formatter returned None for page 1"), (2, r"pages\[0\] is int")],
        ids=["none", "int"],
    )
    async def test_a_page_set_by_refresh_data_is_checked_and_the_old_pages_kept(
        self, page, refusal
    ):
        """``None`` is refused as the formatter returns it; a page of another
        type the formatter returns is refused by the page check after it."""
        view = await PaginatedView.from_data(
            ["a", "b"],
            per_page=1,
            formatter=lambda chunk: chunk[0],
            interaction=_make_interaction(),
        )
        view._formatter = lambda chunk: page

        with pytest.raises(TypeError, match=refusal):
            await view.refresh_data(["c"])

        assert view.pages == ["a", "b"]

    def test_a_page_dict_with_keys_of_its_own_still_renders_its_embed(self):
        """A dict carrying keys of the caller's own beside its embed rendered
        before and must still render; only the embed reaches the edit."""
        embed = discord.Embed(title="Page two")
        view = PaginatedView(
            pages=["one", {"embed": embed, "title": "two"}], interaction=_make_interaction()
        )

        assert view.page_kwargs(view.pages[1]) == {"embed": embed}

    async def test_a_page_dict_shows_its_embeds(self):
        """``{"embeds": [...]}`` showed nothing, since only ``embed`` and
        ``content`` were read."""
        embeds = [discord.Embed(title="a"), discord.Embed(title="b")]
        view = PaginatedView(pages=[{"embeds": embeds}], interaction=_make_interaction())

        kwargs = {}
        await view._preload_send_content(kwargs)

        assert kwargs == {"embeds": embeds}

    @pytest.mark.parametrize(
        "page, error, refusal",
        [
            ({"title": "x"}, TypeError, "giving none of"),
            ({"embed": None}, TypeError, "giving none of"),
            (
                {"embed": discord.Embed(), "embeds": [discord.Embed()]},
                TypeError,
                "both 'embed' and 'embeds'",
            ),
            ({"embed": "text"}, TypeError, "gives 'embed' as str"),
            ({"embeds": discord.Embed()}, TypeError, "gives 'embeds' as Embed"),
            ({"embeds": [discord.Embed(), "x"]}, TypeError, "gives 'embeds' as list"),
            ({"embeds": [discord.Embed()] * 11}, ValueError, "gives 11 embeds"),
            (
                {"embed": discord.Embed(), "contnet": "header"},
                TypeError,
                r"has the key 'contnet', which is not read\. Did you mean 'content'\?",
            ),
        ],
        ids=[
            "no-field",
            "none-field",
            "embed-and-embeds",
            "embed-not-an-embed",
            "embeds-not-a-list",
            "embeds-holding-a-str",
            "embeds-past-the-cap",
            "misspelled-key",
        ],
    )
    def test_a_page_dict_that_cannot_be_shown_is_refused(self, page, error, refusal):
        """discord.py read the last four only when the page was shown, from
        its own code, naming no page; a misspelled key was dropped on every render."""
        with pytest.raises(error, match=rf"PaginatedView: pages\[0\] .*{refusal}"):
            PaginatedView(pages=[page], interaction=_make_interaction())

    @pytest.mark.parametrize(
        "page", ["x" * 2001, {"content": "x" * 2001}], ids=["str", "dict-content"]
    )
    def test_a_page_whose_text_is_past_the_message_cap_is_refused(self, page):
        """discord.py sent it, and Discord refused the edit in front of the person
        who turned to the page."""
        with pytest.raises(ValueError, match=r"pages\[1\].* is 2001 characters"):
            PaginatedView(pages=["first", page], interaction=_make_interaction())

    def test_a_page_of_exactly_the_message_cap_is_built(self):
        PaginatedView(pages=["x" * 2000], interaction=_make_interaction())

    @pytest.mark.parametrize(
        "pages, where",
        [
            (["first", "x" * 4001], r"pages\[1\]"),
            (["first", ["ok", "x" * 4001]], r"pages\[1\]\[1\]"),
        ],
        ids=["str", "list-entry"],
    )
    def test_a_v2_page_whose_text_is_past_the_display_cap_is_refused(self, pages, where):
        """A text display holds 4000 characters; discord.py sent more, and
        Discord refused the edit on the click that turned to the page."""
        with pytest.raises(ValueError, match=rf"{where} is 4001 characters"):
            PaginatedLayoutView(pages=pages, interaction=_make_interaction())

    def test_a_v2_page_of_exactly_the_display_cap_is_built(self):
        PaginatedLayoutView(pages=["x" * 4000, ["y" * 4000]], interaction=_make_interaction())

    def test_a_page_dict_keeps_keys_of_its_own(self):
        embed = discord.Embed(title="a")
        view = PaginatedView(pages=[{"embed": embed, "season": 4}], interaction=_make_interaction())
        assert view.page_kwargs(view.pages[0]) == {"embed": embed}

    def test_a_page_dict_at_the_embed_cap_is_accepted(self):
        embeds = [discord.Embed()] * 10
        view = PaginatedView(pages=[{"embeds": embeds}], interaction=_make_interaction())

        assert view.page_kwargs(view.pages[0]) == {"embeds": embeds}

    def test_a_cursor_views_unloaded_pages_are_not_refused(self):
        async def fetch(offset, limit):
            return ["x"]

        view = PaginatedView.from_cursor(
            fetch,
            total=3,
            per_page=1,
            formatter=lambda chunk: chunk[0],
            interaction=_make_interaction(),
        )

        assert view.page_kwargs(view.pages[1]) == {}

    async def test_a_cursor_formatter_that_returns_nothing_is_refused_when_the_page_loads(self):
        """None is the unloaded placeholder, so the page was cached as unloaded,
        sent nothing, and was fetched again on every turn."""

        async def fetch(offset, limit):
            return ["x"]

        view = PaginatedView.from_cursor(
            fetch,
            total=2,
            per_page=1,
            formatter=lambda chunk: None,
            interaction=_make_interaction(),
        )

        with pytest.raises(TypeError, match=r"formatter returned None for page 1"):
            await view._preload_send_content({})
        assert view.pages[0] is None

    async def test_a_subclass_with_its_own_page_type_overrides_page_kwargs(self):
        class Scores(PaginatedView):
            def page_kwargs(self, page):
                return {"content": f"score {page}"}

        view = Scores(pages=[10, 20], interaction=_make_interaction())
        kwargs = {}
        await view._preload_send_content(kwargs)

        assert kwargs["content"] == "score 10"

    async def test_a_page_kwargs_returning_a_coroutine_raises_naming_itself(self, recwarn):
        """It failed in the render as ``'coroutine' object has no attribute 'items'``.

        A plain def is what reaches the render: an ``async def`` is refused
        when the class is defined.
        """

        class Scores(PaginatedView):
            def page_kwargs(self, page):
                return self.fetch(page)

            async def fetch(self, page):
                return {"content": f"score {page}"}

        view = Scores(pages=[10, 20], interaction=_make_interaction())
        with pytest.raises(TypeError, match=r"Scores\.page_kwargs\(\) returned a coroutine"):
            await view._preload_send_content({})
        assert not [w for w in recwarn if "never awaited" in str(w.message)]

    async def test_a_page_kwargs_returning_no_mapping_raises_naming_itself(self):
        class Scores(PaginatedView):
            def page_kwargs(self, page):
                return f"score {page}"

        view = Scores(pages=[10, 20], interaction=_make_interaction())
        with pytest.raises(TypeError, match=r"Scores\.page_kwargs\(\) must return a dict"):
            await view._preload_send_content({})

    async def test_an_override_under_the_old_name_is_still_called(self):
        with pytest.warns(DeprecationWarning, match=r"_extract_page\(\).*page_kwargs\(\)"):

            class Scores(PaginatedView):
                def _extract_page(self, page):
                    return {"content": f"score {page}"}

        view = Scores(pages=[10, 20], interaction=_make_interaction())
        kwargs = {}
        await view._preload_send_content(kwargs)

        assert kwargs["content"] == "score 10"

    @pytest.mark.parametrize("cls", [PaginatedView, PaginatedLayoutView])
    def test_page_count_is_the_number_of_pages(self, cls):
        assert cls(pages=["a", "b", "c"], interaction=_make_interaction()).page_count == 3


# // ========================================( Button Visibility )======================================== // #


class TestButtonVisibility:
    """Jump buttons appear when page count reaches jump_threshold or above."""

    async def test_no_jump_buttons_below_threshold(self):
        """First/last/go-to buttons hidden when pages < jump_threshold."""
        pages = _make_embeds(3)
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        ids = _get_custom_ids(view)

        assert "paginated_prev" in ids
        assert "paginated_next" in ids
        assert "paginated_indicator" in ids
        assert "paginated_first" not in ids
        assert "paginated_last" not in ids
        assert "paginated_goto" not in ids

    async def test_just_below_threshold_no_jump(self):
        """At threshold minus one (4 pages, default threshold 5), no jumps."""
        pages = _make_embeds(4)
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        ids = _get_custom_ids(view)

        assert "paginated_first" not in ids
        assert "paginated_last" not in ids
        assert "paginated_goto" not in ids

    async def test_at_threshold_shows_jump(self):
        """At exactly threshold (5 pages), jump buttons appear."""
        pages = _make_embeds(5)
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        ids = _get_custom_ids(view)

        assert "paginated_first" in ids
        assert "paginated_last" in ids
        assert "paginated_goto" in ids
        assert "paginated_indicator" not in ids

    async def test_above_threshold_shows_jump(self):
        """Above threshold (10 pages), jump buttons visible."""
        pages = _make_embeds(10)
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        ids = _get_custom_ids(view)

        assert "paginated_first" in ids
        assert "paginated_last" in ids
        assert "paginated_goto" in ids
        assert "paginated_indicator" not in ids

    async def test_custom_threshold_override(self):
        """Subclass can override jump_threshold."""

        class CustomPaginated(PaginatedView):
            jump_threshold = 3

        pages = _make_embeds(3)
        view = CustomPaginated(pages=pages, interaction=_make_interaction())
        ids = _get_custom_ids(view)

        assert "paginated_first" in ids
        assert "paginated_goto" in ids

    @pytest.mark.parametrize("cls", [PaginatedView, PaginatedLayoutView])
    def test_a_threshold_of_none_never_shows_them(self, cls):
        """``None`` turns them off; a large number only moved the cliff further away."""

        class NoJumps(cls):
            jump_threshold = None

        pages = _make_embeds(40) if cls is PaginatedView else [f"Page {i}" for i in range(40)]
        view = NoJumps(pages=pages, interaction=_make_interaction())
        ids = {getattr(item, "custom_id", None) for item in view.walk_children()}

        assert {"paginated_prev", "paginated_next", "paginated_indicator"} <= ids
        assert not ids & {"paginated_first", "paginated_last", "paginated_goto"}

    async def test_an_instance_override_of_none_removes_them(self):
        """The render seam rebuilds the nav set when the override crosses the threshold."""
        view = PaginatedView(pages=_make_embeds(10), interaction=_make_interaction())
        view.refresh = AsyncMock()
        assert "paginated_goto" in _get_custom_ids(view)

        view.set_class_attribute("jump_threshold", None)
        await view.show_page(1)

        assert not _get_custom_ids(view) & {"paginated_first", "paginated_last", "paginated_goto"}


# // ========================================( Button States )======================================== // #


class TestButtonStates:
    """Prev/next buttons disable at page boundaries."""

    async def test_prev_disabled_at_first_page(self):
        """Previous button is disabled on the first page."""
        pages = _make_embeds(3)
        view = PaginatedView(pages=pages, interaction=_make_interaction())

        prev = _get_item(view, "paginated_prev")
        assert prev.disabled is True

    async def test_next_disabled_at_last_page(self):
        """Next button is disabled on the last page."""
        pages = _make_embeds(3)
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        view.current_page = 2

        # Simulate _update_page button state logic
        for item in view.children:
            cid = getattr(item, "custom_id", None)
            if cid == "paginated_next":
                item.disabled = view.current_page >= len(pages) - 1

        nxt = _get_item(view, "paginated_next")
        assert nxt.disabled is True

    async def test_next_enabled_at_first_page(self):
        """Next button is enabled when there are pages ahead."""
        pages = _make_embeds(3)
        view = PaginatedView(pages=pages, interaction=_make_interaction())

        nxt = _get_item(view, "paginated_next")
        assert nxt.disabled is False

    async def test_first_disabled_at_first_page(self):
        """First jump button is disabled at page 0."""
        pages = _make_embeds(10)
        view = PaginatedView(pages=pages, interaction=_make_interaction())

        first = _get_item(view, "paginated_first")
        assert first.disabled is True

    async def test_last_enabled_at_first_page(self):
        """Last jump button is enabled when not at the end."""
        pages = _make_embeds(10)
        view = PaginatedView(pages=pages, interaction=_make_interaction())

        last = _get_item(view, "paginated_last")
        assert last.disabled is False

    async def test_single_page_all_disabled(self):
        """With only 1 page, navigation buttons are disabled."""
        pages = _make_embeds(1)
        view = PaginatedView(pages=pages, interaction=_make_interaction())

        prev = _get_item(view, "paginated_prev")
        nxt = _get_item(view, "paginated_next")
        assert prev.disabled is True
        assert nxt.disabled is True


# // ========================================( Navigation )======================================== // #


class TestNavigation:
    """First, last, prev, next button callbacks navigate to correct pages."""

    @pytest.mark.parametrize("layout", [False, True], ids=["v1", "v2"])
    async def test_a_page_turn_that_lands_late_is_put_right_by_the_next_press(self, layout):
        """A press whose edit outlasted its bound was abandoned, the next press
        rendered page 1, and Discord then applied the abandoned request: the
        screen showed page 5 while the view held page 1. The First and Previous
        buttons left on screen were ones the view held disabled, so each press
        was dropped with a bare ack and the panel stayed on page 5."""
        if layout:
            view = PaginatedLayoutView(
                pages=[[TextDisplay(f"Page {i + 1}")] for i in range(5)],
                interaction=_make_interaction(),
            )
        else:
            view = PaginatedView(pages=_make_embeds(5), interaction=_make_interaction())
        view.owner_only = False
        view.auto_defer_delay = 0.6  # bounds the one-request edit at 0.5s
        view._message = MagicMock(id=111)
        view._message.edit = AsyncMock(return_value=view._message)

        async def outlasts_the_bound(**kwargs):
            await asyncio.sleep(2)

        slow = _make_interaction(message=view._message)
        slow.response.edit_message = AsyncMock(side_effect=outlasts_the_bound)
        await view._scheduled_task(view._last_btn, slow)
        await view._scheduled_task(view._first_btn, _make_interaction(message=view._message))
        assert view.current_page == 0 and view._first_btn.disabled
        # Discord applies the abandoned request here: page 5 is on screen.

        press = _make_interaction(message=view._message)
        await view._scheduled_task(view._first_btn, press)

        press.response.edit_message.assert_awaited_once()
        sent = press.response.edit_message.call_args.kwargs
        assert sent["view"] is view and view.current_page == 0
        if not layout:
            assert sent["embed"].title == "Page 1"

    async def test_first_button_goes_to_page_zero(self):
        """Clicking first button sets current_page to 0."""
        pages = _make_embeds(10)
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        view.current_page = 5
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        first_btn = _get_item(view, "paginated_first")
        await first_btn.callback(_make_interaction())

        assert view.current_page == 0

    async def test_last_button_goes_to_last_page(self):
        """Clicking last button sets current_page to the end."""
        pages = _make_embeds(10)
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        last_btn = _get_item(view, "paginated_last")
        await last_btn.callback(_make_interaction())

        assert view.current_page == 9

    async def test_prev_button_decrements(self):
        """Previous button decrements current_page."""
        pages = _make_embeds(5)
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        view.current_page = 2
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        prev_btn = _get_item(view, "paginated_prev")
        await prev_btn.callback(_make_interaction())

        assert view.current_page == 1

    async def test_next_button_increments(self):
        """Next button increments current_page."""
        pages = _make_embeds(5)
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        next_btn = _get_item(view, "paginated_next")
        await next_btn.callback(_make_interaction())

        assert view.current_page == 1

    async def test_prev_clamps_at_zero(self):
        """Previous button doesn't go below 0."""
        pages = _make_embeds(5)
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        view.current_page = 0
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        prev_btn = _get_item(view, "paginated_prev")
        await prev_btn.callback(_make_interaction())

        assert view.current_page == 0

    async def test_next_clamps_at_max(self):
        """Next button doesn't exceed last page."""
        pages = _make_embeds(5)
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        view.current_page = 4
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        next_btn = _get_item(view, "paginated_next")
        await next_btn.callback(_make_interaction())

        assert view.current_page == 4


# // ========================================( Go-to Modal )======================================== // #


class TestGotoModal:
    """Go-to button opens a modal for direct page number input."""

    async def test_goto_button_opens_modal(self):
        """Clicking the go-to button calls send_modal."""
        pages = _make_embeds(10)
        view = PaginatedView(pages=pages, interaction=_make_interaction())

        interaction = _make_interaction()
        goto_btn = _get_item(view, "paginated_goto")
        await goto_btn.callback(interaction)

        interaction.response.send_modal.assert_called_once()

    async def test_goto_label_shows_page_count(self):
        """Go-to button label shows current/total."""
        pages = _make_embeds(10)
        view = PaginatedView(pages=pages, interaction=_make_interaction())

        goto_btn = _get_item(view, "paginated_goto")
        assert goto_btn.label == "1/10"

    @staticmethod
    async def _submit(view, typed):
        interaction = _make_interaction()
        await _get_item(view, "paginated_goto").callback(interaction)
        modal = interaction.response.send_modal.call_args.args[0]
        modal.page_input._value = typed
        submit = _make_interaction()
        await modal.on_submit(submit)
        return submit

    @staticmethod
    def _sent_view(cls=PaginatedView, n=10):
        view = cls(pages=_make_embeds(n), interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        return view

    @pytest.mark.parametrize(
        "typed, page", [("3", 2), ("999", 9), ("0", 0)], ids=["jump", "overshoot", "undershoot"]
    )
    async def test_goto_submit_turns_to_the_typed_page(self, typed, page):
        view = self._sent_view()

        await self._submit(view, typed)

        assert view.current_page == page
        view._message.edit.assert_awaited()

    @staticmethod
    async def _submit_from_the_message(view, typed, submit=None):
        """Submit the go-to modal as Discord delivers it: from the view's message."""
        opener = _make_interaction()
        goto = next(
            c for c in view.walk_children() if getattr(c, "custom_id", None) == "paginated_goto"
        )
        await goto.callback(opener)
        modal = opener.response.send_modal.call_args.args[0]
        modal.page_input._value = typed
        submit = submit or _make_interaction(message=view._message)
        submit.type = discord.InteractionType.modal_submit
        await modal.on_submit(submit)
        return submit

    async def test_goto_answers_the_submission_with_the_page(self):
        """The go-to answered the submission, then edited the message through
        the channel endpoint, which is not ordered with the next click's
        edit: that edit could land first and the typed page never showed."""
        view = self._sent_view()

        submit = await self._submit_from_the_message(view, "4")

        assert view.current_page == 3
        submit.response.edit_message.assert_awaited_once()
        assert submit.response.edit_message.call_args.kwargs["embed"] is view.pages[3]
        submit.response.defer.assert_not_awaited()
        view._message.edit.assert_not_awaited()

    async def test_goto_answers_the_submission_with_the_page_on_a_layout_view(self):
        view = await PaginatedLayoutView.from_data(
            items=[f"item {i}" for i in range(10)],
            per_page=1,
            formatter=lambda chunk: [TextDisplay(chunk[0])],
            interaction=_make_interaction(),
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        submit = await self._submit_from_the_message(view, "4")

        submit.response.edit_message.assert_awaited_once()
        assert submit.response.edit_message.call_args.kwargs["view"] is view
        assert "item 3" in [c.content for c in view.walk_children() if isinstance(c, TextDisplay)]
        view._message.edit.assert_not_awaited()

    async def test_goto_to_the_page_on_screen_still_answers_the_submission(self):
        """Discord shows an error on a modal it never hears back about. The
        page the view holds is sent again as the answer, which also puts back
        a screen a late edit left on another page."""
        view = await PaginatedLayoutView.from_data(
            items=[f"item {i}" for i in range(10)],
            per_page=1,
            formatter=lambda chunk: [TextDisplay(chunk[0])],
            interaction=_make_interaction(),
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        confirm_screen(view)

        submit = await self._submit_from_the_message(view, "1")

        submit.response.edit_message.assert_awaited_once()
        submit.response.defer.assert_not_awaited()

    async def test_a_page_whose_answer_stalls_is_sent_once_the_submission_is_answered(self):
        """Answering with the page abandons the edit when Discord is slow to
        respond; the typed page then never showed until the next render."""

        class _Slow(PaginatedLayoutView):
            auto_defer_delay = 1.5

        view = await _Slow.from_data(
            items=[f"item {i}" for i in range(10)],
            per_page=1,
            formatter=lambda chunk: [TextDisplay(chunk[0])],
            interaction=_make_interaction(),
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        opener = _make_interaction()
        goto = next(
            c for c in view.walk_children() if getattr(c, "custom_id", None) == "paginated_goto"
        )
        await goto.callback(opener)
        modal = opener.response.send_modal.call_args.args[0]
        modal.page_input._value = "4"
        submit = _make_interaction(message=view._message)
        submit.type = discord.InteractionType.modal_submit

        async def _stall_forever(*args, **kwargs):
            await asyncio.sleep(60)

        submit.response.edit_message = AsyncMock(side_effect=_stall_forever)

        await modal.on_submit(submit)

        submit.response.defer.assert_awaited_once()
        view._message.edit.assert_awaited_once()
        assert "item 3" in [c.content for c in view.walk_children() if isinstance(c, TextDisplay)]

    async def test_a_slow_page_load_behind_the_goto_is_acknowledged_in_time(self):
        """The go-to deferred the submission before loading, so a slow page
        load could not miss Discord's window; answering with the page must
        not lose that."""

        class _Slow(PaginatedLayoutView):
            auto_defer_delay = 0.05

        async def fetch(offset, limit):
            if offset == 3:
                await until(lambda: submit.response.defer.await_count)
            return [f"row {offset}"]

        view = _Slow.from_cursor(
            fetch,
            total=10,
            per_page=1,
            formatter=lambda rows: [TextDisplay(rows[0])],
            interaction=_make_interaction(),
        )
        await view.on_load()
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        submit = _make_interaction(message=view._message)
        await self._submit_from_the_message(view, "4", submit)

        submit.response.defer.assert_awaited_once()
        submit.response.edit_message.assert_not_awaited()
        submit.edit_original_response.assert_awaited()
        assert "row 3" in [c.content for c in view.walk_children() if isinstance(c, TextDisplay)]

    async def test_goto_submit_that_is_not_a_number_answers_and_stays(self):
        view = self._sent_view()

        submit = await self._submit(view, "a_b")

        assert view.current_page == 0
        submit.response.send_message.assert_awaited()
        sent = submit.response.send_message.call_args
        # What was typed shows as typed, not as Markdown.
        assert "'a\\_b' is not a valid page number." in (*sent.args, *sent.kwargs.values())
        view._message.edit.assert_not_awaited()

    async def test_goto_submit_after_the_view_closed_says_so_and_stays(self):
        """The modal outlives the view; a page typed after it closed turned
        nothing and said nothing."""
        view = self._sent_view()
        interaction = _make_interaction()
        await _get_item(view, "paginated_goto").callback(interaction)
        modal = interaction.response.send_modal.call_args.args[0]
        view.stop()
        modal.page_input._value = "3"
        submit = _make_interaction()

        await modal.on_submit(submit)

        assert view.current_page == 0
        submit.response.send_message.assert_awaited_once()
        assert submit.response.send_message.call_args.args[0] == "This session has ended."

    async def test_goto_submit_after_the_view_closed_is_answered_when_silent(self):
        """The go-to modal is a raw discord.py Modal with no trailing ack, so
        a notice set to None left the submission unanswered."""
        view = self._sent_view()
        view.set_class_attribute("session_ended_message", None)
        interaction = _make_interaction()
        await _get_item(view, "paginated_goto").callback(interaction)
        modal = interaction.response.send_modal.call_args.args[0]
        view.stop()
        modal.page_input._value = "3"
        submit = _make_interaction()

        await modal.on_submit(submit)

        assert view.current_page == 0
        submit.response.send_message.assert_not_awaited()
        submit.response.defer.assert_awaited_once()


# // ========================================( from_data )======================================== // #


class TestFromData:
    """from_data classmethod chunks items and applies sync/async formatters."""

    async def test_refresh_data_past_the_jump_threshold_names_a_rowless_extra(self):
        # A button given no row takes a slot on row 0 beside the page buttons;
        # crossing jump_threshold left the buttons half built and the new pages in.
        class Pages(PaginatedView):
            def build_extra_items(self):
                self.add_item(discord.ui.Button(label="Export", custom_id="export"))

        view = await Pages.from_data(
            list(range(3)), per_page=1, formatter=lambda chunk: discord.Embed(), user_id=1
        )
        view._message = MagicMock(id=5, edit=AsyncMock())
        before = [child.label for child in view.children]
        with pytest.raises(ValueError, match=r"(?s)no room on row 0 for its 5 page buttons.*row="):
            await view.refresh_data(list(range(6)))
        assert len(view.pages) == 3
        assert [child.label for child in view.children] == before

    async def test_a_refused_refresh_data_leaves_the_buttons_following_the_page(self):
        """The refusal put back the list of buttons but not the handles the page
        sync writes through, so the buttons on the message stopped moving."""

        class Pages(PaginatedView):
            def build_extra_items(self):
                self.add_item(discord.ui.Button(label="Export", custom_id="export"))

        view = await Pages.from_data(
            list(range(3)), per_page=1, formatter=lambda chunk: discord.Embed(), user_id=1
        )
        view._message = MagicMock(id=5, edit=AsyncMock())
        with pytest.raises(ValueError, match=r"no room on row 0"):
            await view.refresh_data(list(range(6)))

        await view._go_to_page(1)

        assert [child.label for child in view.children][:3] == ["◀", "Page 2/3", "▶"]

    async def test_refresh_pages_past_the_jump_threshold_keeps_the_pages_and_total(self):
        """It swapped the pages and the saved total before the buttons were
        tried, so every later page turn raised the same refusal."""

        class Pages(PaginatedView):
            def build_extra_items(self):
                self.add_item(discord.ui.Button(label="Export", custom_id="export"))

        async def fetch(offset, limit):
            return [offset]

        view = Pages.from_cursor(
            fetch, total=3, per_page=1, formatter=lambda chunk: discord.Embed(), user_id=1
        )
        view._message = MagicMock(id=5, edit=AsyncMock())
        with pytest.raises(ValueError, match=r"no room on row 0"):
            await view.refresh_pages(new_total=6)

        assert len(view.pages) == view._cursor_total == view._init_kwargs["_cursor_total"] == 3
        await view._go_to_page(1)
        assert [child.label for child in view.children][:3] == ["◀", "Page 2/3", "▶"]

    async def test_sync_formatter(self):
        """from_data works with a sync formatter."""
        items = list(range(9))

        def formatter(chunk):
            return discord.Embed(title=f"Items: {chunk}")

        view = await PaginatedView.from_data(
            items, per_page=3, formatter=formatter, interaction=_make_interaction()
        )

        assert len(view.pages) == 3
        assert all(isinstance(p, discord.Embed) for p in view.pages)

    async def test_async_formatter(self):
        """from_data works with an async formatter."""
        items = list(range(6))

        async def formatter(chunk):
            return discord.Embed(title=f"Async: {chunk}")

        view = await PaginatedView.from_data(
            items, per_page=2, formatter=formatter, interaction=_make_interaction()
        )

        assert len(view.pages) == 3

    async def test_chunking_uneven(self):
        """from_data handles uneven item counts correctly."""
        items = list(range(7))

        def formatter(chunk):
            return discord.Embed(title=f"Count: {len(chunk)}")

        view = await PaginatedView.from_data(
            items, per_page=3, formatter=formatter, interaction=_make_interaction()
        )

        # 7 items / 3 per page = 3 pages (3, 3, 1)
        assert len(view.pages) == 3

    async def test_empty_items(self):
        """from_data with empty list produces no pages."""

        def formatter(chunk):
            return discord.Embed(title="Empty")

        view = await PaginatedView.from_data(
            [], per_page=5, formatter=formatter, interaction=_make_interaction()
        )

        assert len(view.pages) == 0

    async def test_single_page(self):
        """from_data with fewer items than per_page produces one page."""
        items = [1, 2]

        def formatter(chunk):
            return discord.Embed(title=f"Items: {chunk}")

        view = await PaginatedView.from_data(
            items, per_page=10, formatter=formatter, interaction=_make_interaction()
        )

        assert len(view.pages) == 1


# // ========================================( Update Page )======================================== // #


class TestUpdatePage:
    """_update_page edits the message with the correct page content type."""

    async def test_update_page_with_embed(self):
        """_update_page edits with embed for Embed pages: no content key sent."""
        pages = _make_embeds(3)
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await view._update_page()

        view._message.edit.assert_called_once()
        call_kwargs = view._message.edit.call_args[1]
        assert call_kwargs["embed"] is pages[0]
        assert "content" not in call_kwargs

    async def test_update_page_with_string(self):
        """_update_page edits with content for string pages: no embed key sent."""
        pages = ["Hello", "World"]
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await view._update_page()

        call_kwargs = view._message.edit.call_args[1]
        assert call_kwargs["content"] == "Hello"
        assert "embed" not in call_kwargs

    async def test_update_page_with_dict(self):
        """_update_page edits with both embed and content for dict pages."""
        embed = discord.Embed(title="Mixed")
        pages = [{"embed": embed, "content": "Both"}]
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await view._update_page()

        call_kwargs = view._message.edit.call_args[1]
        assert call_kwargs["embed"] is embed
        assert call_kwargs["content"] == "Both"

    async def test_update_page_updates_goto_label(self):
        """_update_page refreshes the go-to button label."""
        pages = _make_embeds(10)
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        view.current_page = 4
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await view._update_page()

        goto_btn = _get_item(view, "paginated_goto")
        assert goto_btn.label == "5/10"

    async def test_refresh_data_growth_rebuilds_jump_button_set(self):
        """A refresh_data that grows the page count across jump_threshold
        rebuilds the button SET (first/last/goto appear), not just their
        disabled state. Mirrors the V2 fix on the structurally distinct V1
        remove/rebuild/add path, driven through the public refresh_data entry.
        """

        def formatter(chunk):
            return discord.Embed(title=str(chunk))

        # Start below jump_threshold (default 5): 2 pages, no jump buttons.
        view = await PaginatedView.from_data(
            list(range(2)), per_page=1, formatter=formatter, interaction=_make_interaction()
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        assert view._show_jump is False
        assert view._first_btn is None

        # Grow past jump_threshold through the public entry point.
        await view.refresh_data(list(range(6)))

        assert view._show_jump is True
        assert view._first_btn is not None
        assert view._last_btn is not None
        # The rebuilt buttons are re-attached to the tree, not just constructed.
        assert _get_item(view, "paginated_first") is not None
        assert _get_item(view, "paginated_last") is not None

    async def test_update_page_updates_indicator_label(self):
        """_update_page refreshes the indicator label for small page sets."""
        pages = _make_embeds(3)
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        view.current_page = 1
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await view._update_page()

        indicator = _get_item(view, "paginated_indicator")
        assert indicator.label == "Page 2/3"


class TestPageFieldsOfTheLastPage:
    """A page edit names only its own fields and Discord keeps the rest, so a
    text page after an embed page showed above that embed, and an embed page
    kept the previous page's text above it."""

    @staticmethod
    async def _sent(pages, send_kwargs=None):
        from cascadeui.views._sending import _given_fields

        view = PaginatedView(pages=pages, interaction=_make_interaction())
        send_kwargs = send_kwargs if send_kwargs is not None else {}
        # As the send pipeline records it, just before the view's content fills the rest.
        view._sent_fields = _given_fields(send_kwargs)
        await view._preload_send_content(send_kwargs)
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        return view

    async def test_a_failed_send_again_keeps_the_record_of_the_message(self):
        """The send reset the record before its post, so after a failed re-send
        page one no longer named the text page two had left above its embed."""
        view = PaginatedView(
            pages=[discord.Embed(title="One"), "Two"], interaction=_make_interaction()
        )
        await view.send(content="Header")
        message = view._message
        await view.show_page(1)

        failing = _make_interaction()
        failing.response.send_message.side_effect = discord.HTTPException(
            MagicMock(status=500, reason="x"), "boom"
        )
        view.interaction = failing
        with pytest.raises(discord.HTTPException):
            await view.send(content="Other")
        assert view._message is message

        await view.show_page(0)
        assert message.edit.call_args.kwargs["content"] == "Header"

    async def test_a_text_page_after_an_embed_page_clears_the_embed(self):
        view = await self._sent([discord.Embed(title="One"), "Two"])

        await view.show_page(1)

        sent = view._message.edit.call_args.kwargs
        assert sent["content"] == "Two"
        assert sent["embeds"] == []

    async def test_an_embed_page_after_a_text_page_clears_the_text(self):
        embed = discord.Embed(title="Two")
        view = await self._sent(["One", embed])

        await view.show_page(1)

        sent = view._message.edit.call_args.kwargs
        assert sent["embed"] is embed
        assert sent["content"] is None

    async def test_pages_of_one_kind_send_only_their_own_field(self):
        pages = _make_embeds(3)
        view = await self._sent(pages)

        await view.show_page(1)

        sent = view._message.edit.call_args.kwargs
        assert sent["embed"] is pages[1]
        assert "content" not in sent and "embeds" not in sent

    async def test_content_passed_to_send_stays_under_the_pages(self):
        """Only fields the pages set are cleared; a header the caller sent
        with the panel is the caller's own."""
        view = await self._sent(_make_embeds(3), {"content": "Header"})

        await view.show_page(1)

        assert "content" not in view._message.edit.call_args.kwargs

    async def test_content_passed_to_send_goes_out_with_the_first_page(self):
        """Text passed to send() took the place of the first page, which did
        not show until a page turn."""
        pages = _make_embeds(2)
        sent = {"content": "Header"}

        await self._sent(pages, sent)

        assert sent["content"] == "Header" and sent["embed"] is pages[0]

    async def test_content_passed_to_send_wins_over_a_text_page(self):
        sent = {"content": "Header"}

        await self._sent(["One", discord.Embed(title="Two")], sent)

        assert sent == {"content": "Header"}

    async def test_content_passed_to_send_comes_back_after_a_text_page(self):
        embed = discord.Embed(title="Three")
        view = await self._sent([discord.Embed(title="One"), "Two", embed], {"content": "Header"})
        await view.show_page(1)
        shown_between = view._message.edit.call_args.kwargs["content"]

        await view.show_page(2)

        sent = view._message.edit.call_args.kwargs
        assert shown_between == "Two"
        assert sent["content"] == "Header" and sent["embed"] is embed

    async def test_an_embed_passed_to_send_comes_back_on_a_text_page(self):
        mine = discord.Embed(title="Mine")
        sent_with = {"embed": mine}
        view = await self._sent(
            [discord.Embed(title="One"), discord.Embed(title="Two"), "Three"], sent_with
        )
        await view.show_page(1)

        await view.show_page(2)

        sent = view._message.edit.call_args.kwargs
        assert sent_with == {"embed": mine}
        assert sent["content"] == "Three" and sent["embeds"] == [mine]

    async def test_an_edit_that_did_not_land_keeps_the_old_fields_to_clear(self):
        """The message still shows the old page's embed, so the next edit
        clears it even though the page it carried set only text."""
        view = await self._sent([discord.Embed(title="One"), "Two"])
        view.current_page = 1
        view.refresh = AsyncMock(return_value=RenderOutcome.DROPPED)
        await view._render_page()
        del view.refresh

        await view._render_page()

        assert view._message.edit.call_args.kwargs["embeds"] == []


class TestNoPagesV1:
    """An empty V1 paginator sent three greyed buttons reading "Page 1/1" and
    no content, and emptying the list left the last page on screen."""

    async def test_an_empty_paginator_says_so_when_sent(self):
        view = PaginatedView(pages=[], interaction=_make_interaction())
        kwargs = {}

        await view._preload_send_content(kwargs)

        assert kwargs == {"content": "No pages."}
        assert _get_item(view, "paginated_indicator").label == "Page 0/0"

    async def test_refresh_data_to_nothing_says_so_and_clears_the_embed(self):
        view = await PaginatedView.from_data(
            ["a", "b"],
            per_page=1,
            formatter=lambda chunk: discord.Embed(title=chunk[0]),
            interaction=_make_interaction(),
        )
        await view._preload_send_content({})
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await view.refresh_data([])

        sent = view._message.edit.call_args.kwargs
        assert sent["content"] == "No pages."
        assert sent["embeds"] == []

    async def test_pages_coming_back_clear_the_no_pages_text(self):
        view = await PaginatedView.from_data(
            ["a"],
            per_page=1,
            formatter=lambda chunk: discord.Embed(title=chunk[0]),
            interaction=_make_interaction(),
        )
        await view._preload_send_content({})
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        await view.refresh_data([])

        await view.refresh_data(["b"])

        sent = view._message.edit.call_args.kwargs
        assert sent["embed"].title == "b"
        assert sent["content"] is None


# // ========================================( From Cursor )======================================== // #


class TestFromCursor:
    """from_cursor classmethod wires lazy page loading with an LRU cache."""

    def _make_fetch(self, total_items, track_calls=None):
        """Build a fetch callable that returns a slice of range(total_items).

        When ``track_calls`` is supplied it records each ``(offset, limit)``
        tuple, letting individual tests assert which pages fetched.
        """

        async def fetch(offset: int, limit: int):
            if track_calls is not None:
                track_calls.append((offset, limit))
            end = min(offset + limit, total_items)
            return list(range(offset, end))

        return fetch

    @staticmethod
    def _embed_formatter(chunk):
        return discord.Embed(title=f"Items: {chunk}")

    # // ----( Construction )---- // #

    async def test_basic_construction(self):
        """from_cursor builds a view with placeholder pages sized to total."""
        fetch = self._make_fetch(25)

        view = PaginatedView.from_cursor(
            fetch,
            total=25,
            per_page=5,
            formatter=self._embed_formatter,
            interaction=_make_interaction(),
        )

        assert len(view.pages) == 5
        assert all(p is None for p in view.pages)
        assert view._is_cursor_mode is True
        assert view._cursor_total == 25
        assert view._cache_size == 10

    async def test_total_zero(self):
        """total=0 produces an empty pages list with no placeholders."""
        view = PaginatedView.from_cursor(
            self._make_fetch(0),
            total=0,
            per_page=5,
            formatter=self._embed_formatter,
            interaction=_make_interaction(),
        )

        assert view.pages == []
        assert view._is_cursor_mode is True

    async def test_uneven_total(self):
        """Page count rounds up when total is not a multiple of per_page."""
        view = PaginatedView.from_cursor(
            self._make_fetch(23),
            total=23,
            per_page=5,
            formatter=self._embed_formatter,
            interaction=_make_interaction(),
        )

        assert len(view.pages) == 5  # 23 / 5 = 4.6 -> 5

    async def test_custom_cache_size(self):
        """cache_size kwarg is stored on the instance."""
        view = PaginatedView.from_cursor(
            self._make_fetch(100),
            total=100,
            per_page=10,
            formatter=self._embed_formatter,
            cache_size=3,
            interaction=_make_interaction(),
        )

        assert view._cache_size == 3

    # // ----( Validation )---- // #

    async def test_non_callable_fetch_fn_raises(self):
        """TypeError when fetch_fn is not callable."""
        with pytest.raises(TypeError, match="fetch_fn must be callable"):
            PaginatedView.from_cursor(
                "not callable",
                total=10,
                per_page=5,
                formatter=self._embed_formatter,
                interaction=_make_interaction(),
            )

    async def test_wrong_arity_fetch_fn_raises_at_construction(self):
        """A callable fetch_fn that cannot take (offset, limit) is refused
        here, not from inside the page loader on the first fetch."""

        async def one_param(offset):
            return []

        with pytest.raises(TypeError, match=r"cannot be called with \(offset, limit\)"):
            PaginatedView.from_cursor(
                one_param,
                total=10,
                per_page=5,
                formatter=self._embed_formatter,
                interaction=_make_interaction(),
            )

    async def test_wrong_arity_formatter_raises_at_construction(self):
        """The formatter is stored and deferred exactly as fetch_fn is.

        Cursor mode builds its pages lazily, so the formatter's first call
        is ``_ensure_page_loaded`` -- one line below the fetch, inside the
        same page loader. A guard on one of the two stored callables and
        not the other leaves the identical failure on the identical seam.
        """

        async def fetch(offset, limit):
            return list(range(offset, offset + limit))

        with pytest.raises(TypeError, match=r"cannot be called with \(chunk\)"):
            PaginatedView.from_cursor(
                fetch,
                total=10,
                per_page=5,
                formatter=lambda: "takes nothing",
                interaction=_make_interaction(),
            )

    async def test_star_args_formatter_accepted(self):
        """The guard must not cost the shapes that already worked."""

        async def fetch(offset, limit):
            return list(range(offset, offset + limit))

        view = PaginatedView.from_cursor(
            fetch,
            total=10,
            per_page=5,
            formatter=lambda *args: {"content": str(args)},
            interaction=_make_interaction(),
        )
        assert view is not None

    async def test_star_args_fetch_fn_accepted(self):
        async def flexible(*args):
            return []

        view = PaginatedView.from_cursor(
            flexible,
            total=10,
            per_page=5,
            formatter=self._embed_formatter,
            interaction=_make_interaction(),
        )
        assert view._is_cursor_mode is True

    async def test_non_callable_formatter_raises(self):
        """TypeError when formatter is not callable."""
        with pytest.raises(TypeError, match="formatter must be callable"):
            PaginatedView.from_cursor(
                self._make_fetch(10),
                total=10,
                per_page=5,
                formatter="not callable",
                interaction=_make_interaction(),
            )

    async def test_negative_total_raises(self):
        """ValueError when total is negative."""
        with pytest.raises(ValueError, match="total must be a non-negative int"):
            PaginatedView.from_cursor(
                self._make_fetch(0),
                total=-1,
                per_page=5,
                formatter=self._embed_formatter,
                interaction=_make_interaction(),
            )

    async def test_zero_per_page_raises(self):
        """ValueError when per_page is zero."""
        with pytest.raises(ValueError, match="per_page must be a positive int"):
            PaginatedView.from_cursor(
                self._make_fetch(10),
                total=10,
                per_page=0,
                formatter=self._embed_formatter,
                interaction=_make_interaction(),
            )

    async def test_zero_cache_size_raises(self):
        """ValueError when cache_size is zero."""
        with pytest.raises(ValueError, match="cache_size must be a positive int"):
            PaginatedView.from_cursor(
                self._make_fetch(10),
                total=10,
                per_page=5,
                formatter=self._embed_formatter,
                cache_size=0,
                interaction=_make_interaction(),
            )

    async def test_bool_rejected_on_numerics(self):
        """Booleans are rejected even though bool is a subclass of int."""
        with pytest.raises(TypeError, match="total must be a non-negative int"):
            PaginatedView.from_cursor(
                self._make_fetch(10),
                total=True,  # noqa -- deliberately wrong
                per_page=5,
                formatter=self._embed_formatter,
                interaction=_make_interaction(),
            )

    # // ----( Send-time load )---- // #

    async def test_send_loads_page_zero(self):
        """send() loads page 0 and ships it as the first message's embed."""
        calls = []
        fetch = self._make_fetch(15, track_calls=calls)
        interaction = _make_interaction()
        view = PaginatedView.from_cursor(
            fetch,
            total=15,
            per_page=5,
            formatter=self._embed_formatter,
            interaction=interaction,
        )

        await view.send()

        assert calls == [(0, 5)]
        assert isinstance(view.pages[0], discord.Embed)
        assert view.pages[1] is None
        assert interaction.response.send_message.call_args.kwargs["embed"] is view.pages[0]

    async def test_a_view_opened_on_a_later_page_sends_that_page(self):
        """Only page 0 was loaded and sent, under the indicator of the page
        the view was set to."""
        calls = []
        interaction = _make_interaction()
        view = PaginatedView.from_cursor(
            self._make_fetch(15, track_calls=calls),
            total=15,
            per_page=5,
            formatter=self._embed_formatter,
            interaction=interaction,
        )
        view.current_page = 2

        await view.send()

        assert calls == [(10, 5)]
        assert interaction.response.send_message.call_args.kwargs["embed"] is view.pages[2]

    @pytest.mark.parametrize("layout", [False, True], ids=["v1", "v2"])
    async def test_a_page_set_past_the_end_sends_the_last_page(self, layout):
        """on_load() read the page before anything clamped it, so the send
        raised IndexError."""
        interaction = _make_interaction()
        if layout:
            view = PaginatedLayoutView.from_cursor(
                self._make_fetch(15),
                total=15,
                per_page=5,
                formatter=lambda chunk: [TextDisplay(f"Items: {chunk}")],
                interaction=interaction,
            )
        else:
            view = PaginatedView.from_cursor(
                self._make_fetch(15),
                total=15,
                per_page=5,
                formatter=self._embed_formatter,
                interaction=interaction,
            )
        view.current_page = 7

        await view.send()

        assert view.current_page == 2
        assert view.pages[2] is not None

    async def test_content_passed_to_send_goes_out_above_the_fetched_page_zero(self):
        """Text passed to send() took the place of the page, so a cursor
        paginator sent with a heading posted the heading alone."""
        fetch = self._make_fetch(15)
        interaction = _make_interaction()
        view = PaginatedView.from_cursor(
            fetch,
            total=15,
            per_page=5,
            formatter=self._embed_formatter,
            interaction=interaction,
        )

        await view.send(content="custom")

        sent = interaction.response.send_message.call_args.kwargs
        assert sent["content"] == "custom"
        assert sent["embed"].title == view.pages[0].title

    async def test_a_page_turn_leaves_an_armed_view_on_its_refresh_button(self):
        """A programmatic page turn rebuilt the tree over the Continue button,
        and an armed view drops every notification that could put it back."""

        class Pages(PaginatedLayoutView):
            auto_continue_button = True

        view = await Pages.from_data(
            list(range(30)),
            per_page=5,
            formatter=lambda chunk: [TextDisplay(str(chunk))],
            interaction=_make_interaction(),
        )
        await view.send(ephemeral=True)
        await view._arm_continue_button()
        armed_tree = [c.label for c in view.walk_children() if isinstance(c, discord.ui.Button)]

        await view.show_page(2)

        assert [c.label for c in view.walk_children() if isinstance(c, discord.ui.Button)] == (
            armed_tree
        )

    async def test_explicit_embeds_are_sent_in_place_of_page_zero(self):
        """Page zero's embed was added beside them, and discord.py refuses
        ``embed`` and ``embeds`` together."""
        interaction = _make_interaction()
        view = PaginatedView(pages=_make_embeds(3), interaction=interaction)
        mine = [discord.Embed(title="mine")]

        await view.send(embeds=mine)

        sent = interaction.response.send_message.call_args.kwargs
        assert sent["embeds"] is mine
        assert "embed" not in sent

    # // ----( Ensure-page-loaded )---- // #

    async def test_ensure_page_loaded_populates_cache(self):
        """First call fetches, second call is a no-op."""
        calls = []
        fetch = self._make_fetch(10, track_calls=calls)
        view = PaginatedView.from_cursor(
            fetch,
            total=10,
            per_page=5,
            formatter=self._embed_formatter,
            interaction=_make_interaction(),
        )

        await view._ensure_page_loaded(1)
        assert calls == [(5, 5)]
        assert view.pages[1] is not None

        await view._ensure_page_loaded(1)
        assert calls == [(5, 5)]  # no second fetch

    async def test_ensure_page_loaded_out_of_range_is_noop(self):
        """Out-of-range indices skip cleanly."""
        calls = []
        view = PaginatedView.from_cursor(
            self._make_fetch(10, track_calls=calls),
            total=10,
            per_page=5,
            formatter=self._embed_formatter,
            interaction=_make_interaction(),
        )

        await view._ensure_page_loaded(-1)
        await view._ensure_page_loaded(99)
        assert calls == []

    async def test_async_formatter(self):
        """Async formatters are awaited, not double-wrapped."""

        async def async_formatter(chunk):
            return discord.Embed(title=f"Async: {chunk}")

        view = PaginatedView.from_cursor(
            self._make_fetch(10),
            total=10,
            per_page=5,
            formatter=async_formatter,
            interaction=_make_interaction(),
        )

        await view._ensure_page_loaded(0)
        assert isinstance(view.pages[0], discord.Embed)
        assert view.pages[0].title == "Async: [0, 1, 2, 3, 4]"

    # // ----( LRU eviction )---- // #

    async def test_lru_eviction_evicts_oldest(self):
        """With cache_size=2 the oldest unprotected page evicts first."""
        view = PaginatedView.from_cursor(
            self._make_fetch(25),
            total=25,
            per_page=5,
            formatter=self._embed_formatter,
            cache_size=2,
            interaction=_make_interaction(),
        )
        view.current_page = 4  # last page, guarantees protection does not interfere

        await view._ensure_page_loaded(0)
        await view._ensure_page_loaded(1)
        await view._ensure_page_loaded(2)

        # Cache size is 2; adding page 2 should evict page 0 (oldest).
        assert view.pages[0] is None
        assert view.pages[1] is not None
        assert view.pages[2] is not None

    async def test_current_page_protected_from_eviction(self):
        """The current page is never evicted even under heavy churn."""
        view = PaginatedView.from_cursor(
            self._make_fetch(25),
            total=25,
            per_page=5,
            formatter=self._embed_formatter,
            cache_size=2,
            interaction=_make_interaction(),
        )
        # Current page is 0; load 0 first so it enters the cache.
        await view._ensure_page_loaded(0)
        await view._ensure_page_loaded(1)
        await view._ensure_page_loaded(2)
        await view._ensure_page_loaded(3)

        # Page 0 must survive because it is current. Older non-current entries
        # evict in its stead.
        assert view.pages[0] is not None

    # // ----( Refresh ops )---- // #

    async def test_refresh_data_in_cursor_mode_raises(self):
        """refresh_data errors in cursor mode with a directed message."""
        view = PaginatedView.from_cursor(
            self._make_fetch(10),
            total=10,
            per_page=5,
            formatter=self._embed_formatter,
            interaction=_make_interaction(),
        )

        with pytest.raises(RuntimeError, match="refresh_pages"):
            await view.refresh_data([1, 2, 3])

    async def test_refresh_pages_in_eager_mode_raises(self):
        """refresh_pages errors in eager mode with a directed message."""

        def formatter(chunk):
            return discord.Embed(title=str(chunk))

        view = await PaginatedView.from_data(
            [1, 2, 3], per_page=1, formatter=formatter, interaction=_make_interaction()
        )

        with pytest.raises(RuntimeError, match="refresh_data"):
            await view.refresh_pages()

    async def test_refresh_pages_clears_cache(self):
        """refresh_pages() clears the cache; the current page refetches."""
        calls = []
        view = PaginatedView.from_cursor(
            self._make_fetch(10, track_calls=calls),
            total=10,
            per_page=5,
            formatter=self._embed_formatter,
            interaction=_make_interaction(),
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await view._ensure_page_loaded(0)
        await view._ensure_page_loaded(1)
        assert calls == [(0, 5), (5, 5)]

        await view.refresh_pages()

        # Non-current pages stay nulled; current page re-fetched for display
        # (_update_page calls _ensure_page_loaded on self.current_page).
        assert view.pages[1] is None
        assert view.pages[view.current_page] is not None
        assert list(view._page_cache_order.keys()) == [view.current_page]
        # Third fetch proves the cache was flushed before the refetch ran.
        assert calls == [(0, 5), (5, 5), (0, 5)]

    async def test_refresh_pages_with_new_total_resizes(self):
        """new_total resizes the pages list and updates _cursor_total."""
        view = PaginatedView.from_cursor(
            self._make_fetch(25),
            total=25,
            per_page=5,
            formatter=self._embed_formatter,
            interaction=_make_interaction(),
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await view.refresh_pages(new_total=40)

        assert view._cursor_total == 40
        assert len(view.pages) == 8  # 40 / 5

    async def test_refresh_pages_with_new_total_clamps_current(self):
        """Shrinking new_total clamps current_page to the last valid index."""
        view = PaginatedView.from_cursor(
            self._make_fetch(25),
            total=25,
            per_page=5,
            formatter=self._embed_formatter,
            interaction=_make_interaction(),
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        view.current_page = 4

        await view.refresh_pages(new_total=10)

        assert len(view.pages) == 2
        assert view.current_page == 1

    async def test_refresh_pages_negative_new_total_raises(self):
        """Negative new_total fails validation."""
        view = PaginatedView.from_cursor(
            self._make_fetch(10),
            total=10,
            per_page=5,
            formatter=self._embed_formatter,
            interaction=_make_interaction(),
        )

        with pytest.raises(ValueError, match="new_total must be a non-negative int"):
            await view.refresh_pages(new_total=-1)

    # // ----( Navigation restore )---- // #

    async def test_on_load_fetches_the_page_restored_across_a_pop(self):
        """A restored cursor can land on a slot cursor mode never fetched.

        ``restore_nav_state`` lives on the mixin both versions share, so a
        popped V1 view comes back on the page it left. Cursor mode holds
        ``None`` in every slot it has not fetched, and the navigation edit
        renders whatever ``current_page`` points at -- so the preload is what
        stands between the restore and a "Loading..." card with nothing left
        to replace it.
        """
        calls = []
        view = PaginatedView.from_cursor(
            self._make_fetch(40, track_calls=calls),
            total=40,
            per_page=4,
            formatter=self._embed_formatter,
            interaction=_make_interaction(),
        )
        assert view.pages[7] is None

        view.restore_nav_state({"current_page": 7})
        await view.on_load()

        assert calls == [(28, 4)]
        assert isinstance(view.pages[7], discord.Embed)

    async def test_on_load_is_a_no_op_for_an_already_loaded_page(self):
        """The preload never refetches a slot the cache already holds."""
        calls = []
        view = PaginatedView.from_cursor(
            self._make_fetch(40, track_calls=calls),
            total=40,
            per_page=4,
            formatter=self._embed_formatter,
            interaction=_make_interaction(),
        )
        await view._ensure_page_loaded(0)
        calls.clear()

        await view.on_load()

        assert calls == []

    async def test_a_refresh_that_read_older_rows_cannot_overwrite_a_newer_one(self):
        """Two refreshes after a data change: the one that read the older rows
        stalled mid-fetch and finished last. Its page landed in the cache the
        newer refresh had just rebuilt, and the view showed the older rows."""
        data = {"version": 1}
        gate = asyncio.Event()
        stall = {"next": False}

        async def fetch(offset, limit):
            version = data["version"]
            if stall["next"]:
                stall["next"] = False
                await gate.wait()
            return [f"rows v{version}"]

        view = PaginatedView.from_cursor(
            fetch,
            total=3,
            per_page=1,
            formatter=lambda rows: rows[0],
            interaction=_make_interaction(),
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        await view._ensure_page_loaded(0)

        stall["next"] = True
        older = asyncio.create_task(view.refresh_pages())  # reads v1, stalls
        await asyncio.sleep(0)
        data["version"] = 2
        newer = asyncio.create_task(view.refresh_pages())
        for _ in range(5):
            await asyncio.sleep(0)
        gate.set()
        await asyncio.wait_for(asyncio.gather(older, newer), timeout=2)

        assert view.pages[0] == "rows v2"
        assert view._message.edit.await_args.kwargs["content"] == "rows v2"

    async def test_a_page_load_in_flight_cannot_overwrite_a_refresh(self):
        """A page turn read the older rows and stalled; the data changed and
        refresh_pages ran. The page turn's load landed afterwards in the
        cache the refresh had rebuilt."""
        data = {"version": 1}
        gate = asyncio.Event()
        stall = {"next": False}

        async def fetch(offset, limit):
            version = data["version"]
            if stall["next"]:
                stall["next"] = False
                await gate.wait()
            return [f"page {offset} v{version}"]

        view = PaginatedView.from_cursor(
            fetch,
            total=3,
            per_page=1,
            formatter=lambda rows: rows[0],
            interaction=_make_interaction(),
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        await view._ensure_page_loaded(0)

        stall["next"] = True
        view.current_page = 1
        page_turn = asyncio.create_task(view._update_page())  # reads v1, stalls
        await asyncio.sleep(0)
        data["version"] = 2
        refresh = asyncio.create_task(view.refresh_pages())
        for _ in range(5):
            await asyncio.sleep(0)
        gate.set()
        await asyncio.wait_for(asyncio.gather(page_turn, refresh), timeout=2)

        assert view.pages[1] == "page 1 v2"

    @pytest.mark.parametrize(
        "cls, formatter",
        [
            (PaginatedView, lambda rows: rows[0]),
            (PaginatedLayoutView, lambda rows: TextDisplay(rows[0])),
        ],
        ids=["v1", "v2"],
    )
    async def test_page_turns_that_outlive_an_exit_never_ship_live_controls(self, cls, formatter):
        """A page turn whose fetch was running when exit() froze the panel, and
        one queued behind it, both shipped live controls onto it afterwards.
        The running turn's page goes out with the controls as the close left
        them, and the queued one never fetches for the closed view."""
        gate = asyncio.Event()
        fetches = []

        async def fetch(offset, limit):
            fetches.append(offset)
            if len(fetches) > 1:
                await gate.wait()
            return [f"page {offset}"]

        view = cls.from_cursor(
            fetch,
            total=3,
            per_page=1,
            formatter=formatter,
            interaction=_make_interaction(),
        )
        await view.send()
        message = view._message
        in_flight = asyncio.create_task(view.show_page(1))
        await asyncio.sleep(0)
        queued = asyncio.create_task(view.show_page(2))
        await asyncio.sleep(0)
        await view.exit()
        shipped = []

        def edit(**kwargs):
            tree = list(kwargs["view"].walk_children())
            texts = [c.content for c in tree if isinstance(c, TextDisplay)]
            buttons = [b.disabled for b in tree if isinstance(b, discord.ui.Button)]
            shipped.append((kwargs.get("content"), texts, buttons))
            return message

        message.edit.side_effect = edit

        gate.set()
        await asyncio.wait_for(asyncio.gather(in_flight, queued), timeout=2)

        assert len(shipped) == 1
        content, texts, buttons = shipped[0]
        if cls is PaginatedView:
            assert content == "page 1"
            assert buttons == []  # a V1 exit strips the controls
        else:
            assert texts == ["page 1"]
            assert buttons and all(buttons)
        assert fetches == [0, 1]  # the queued turn never fetched for the dead view

    @pytest.mark.parametrize(
        "cls, formatter",
        [
            (PaginatedView, lambda rows: rows[0]),
            (PaginatedLayoutView, lambda rows: TextDisplay(rows[0])),
        ],
        ids=["v1", "v2"],
    )
    async def test_a_page_turn_overtaken_by_another_shows_no_unloaded_page(self, cls, formatter):
        """The second turn moves the cursor before it waits, and the first then
        rendered the page it named without loading it: V2 showed the
        "Loading..." card, V1 kept the old page's text under the new
        indicator, until the second turn rendered."""
        gate = asyncio.Event()

        async def fetch(offset, limit):
            if offset:
                await gate.wait()
            return [f"page {offset}"]

        view = cls.from_cursor(
            fetch,
            total=3,
            per_page=1,
            formatter=formatter,
            interaction=_make_interaction(),
        )
        await view.send()
        message = view._message
        shipped = []

        def edit(**kwargs):
            tree = list(kwargs["view"].walk_children())
            texts = [c.content for c in tree if isinstance(c, TextDisplay)]
            shipped.append(kwargs.get("content") if cls is PaginatedView else texts)
            return message

        message.edit.side_effect = edit
        first = asyncio.create_task(view.show_page(1))
        await asyncio.sleep(0)
        second = asyncio.create_task(view.show_page(2))
        await asyncio.sleep(0)
        gate.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=2)

        expected = "page 2" if cls is PaginatedView else ["page 2"]
        assert shipped and all(edit == expected for edit in shipped)


# // ========================================( Send Kwargs Propagation )======================================== // #


class TestSendKwargsPropagation:
    """``file=``/``files=`` ride the V1 ``PaginatedView`` send beside the first page."""

    async def test_files_ship_with_the_first_page(self):
        pages = _make_embeds(3)
        interaction = _make_interaction()
        view = PaginatedView(pages=pages, interaction=interaction)
        photo = MagicMock(spec=discord.File)

        await view.send(files=[photo])

        sent = interaction.response.send_message.call_args.kwargs
        assert sent["files"] == [photo]
        assert sent["embed"] is pages[0]

    async def test_a_single_file_ships_with_the_first_page(self):
        pages = _make_embeds(3)
        interaction = _make_interaction()
        view = PaginatedView(pages=pages, interaction=interaction)
        photo = MagicMock(spec=discord.File)

        await view.send(file=photo)

        sent = interaction.response.send_message.call_args.kwargs
        assert sent["file"] is photo
        assert sent["embed"] is pages[0]

    async def test_a_view_sent_again_posts_the_page_it_is_on(self):
        """A paginator sent again from page 2 posted page 1's embed under a
        "Page 2/3" indicator."""
        pages = _make_embeds(3)
        view = PaginatedView(pages=pages, interaction=_make_interaction())
        await view.send()
        view.current_page = 1
        await view._update_page()

        again = _make_interaction()
        view.interaction = again
        await view.send()

        sent = again.response.send_message.call_args.kwargs
        assert sent["embed"] is pages[1], "the re-send posted another page's embed"


class TestOnReturnMovesThePage:
    """A V2 paginator drew the restored page before on_return() ran, so one that
    moved current_page showed page one under a cursor on page three."""

    async def test_the_page_on_return_moves_to_is_drawn(self):
        from cascadeui import StatefulLayoutView, card
        from cascadeui.testing import pushed, stub_interaction, stub_message

        class Book(PaginatedLayoutView):
            async def on_return(self, result):
                if result is not None:
                    self.current_page = result

        class Index(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(card("index"))

        view = Book(user_id=1, pages=[[TextDisplay(f"page {n}")] for n in (1, 2, 3)])
        view.message = stub_message()
        child = await pushed(view, Index)
        back = await child.pop(
            stub_interaction(type=discord.InteractionType.component, message=view.message), result=2
        )

        shown = [i.content for i in back.walk_children() if isinstance(i, TextDisplay)]
        labels = [i.label for i in back.walk_children() if isinstance(i, discord.ui.Button)]
        assert "page 3" in shown and "page 1" not in shown
        assert "Page 3/3" in labels


class TestAPaginatorReloadFetchesAgain:
    """reload() on a cursor paginator read its cache and returned SKIPPED, so a
    Refresh button written from the guide did nothing; it fetches the page on
    screen again and drops the other cached pages."""

    @pytest.mark.parametrize("cls", [PaginatedView, PaginatedLayoutView])
    async def test_the_page_on_screen_is_fetched_again(self, cls):
        from cascadeui.testing import stub_interaction

        rows = {0: "a", 1: "b"}
        calls = []

        async def fetch(offset, limit):
            calls.append(offset)
            return [rows[offset]]

        if cls is PaginatedView:

            def show(chunk):
                return discord.Embed(title=chunk[0])

            def text(page):
                return page.title

        else:

            def show(chunk):
                return TextDisplay(chunk[0])

            def text(page):
                return page.content

        view = cls.from_cursor(
            fetch, total=2, per_page=1, formatter=show, interaction=stub_interaction()
        )
        await view.send()
        await view.show_page(1)
        rows[1] = "b, edited"

        outcome = await view.reload()

        assert outcome is RenderOutcome.RENDERED
        assert calls == [0, 1, 1]
        assert text(view.pages[1]) == "b, edited"
        assert view.pages[0] is None

    async def test_a_reload_queued_behind_another_still_fetches(self):
        """The request is taken inside the reload turn, so a reload asked
        while another fetches gets a fetch of its own."""
        from cascadeui.testing import stub_interaction

        calls = []
        release = asyncio.Event()

        async def fetch(offset, limit):
            calls.append(offset)
            if len(calls) == 2:
                await release.wait()
            return [offset]

        view = PaginatedLayoutView.from_cursor(
            fetch,
            total=1,
            per_page=1,
            formatter=lambda chunk: TextDisplay(str(chunk)),
            interaction=stub_interaction(),
        )
        await view.send()
        first = asyncio.ensure_future(view.reload())
        await until(lambda: len(calls) >= 2)
        second = asyncio.ensure_future(view.reload())
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), 5)

        assert calls == [0, 0, 0]


class TestARefreshOnAViewBuiltFromPages:
    """refresh_pages() named refresh_data(), which refuses such a view too."""

    @pytest.mark.parametrize("cls", [PaginatedView, PaginatedLayoutView])
    async def test_both_refusals_name_what_works(self, cls):
        view = cls(pages=["a", "b"], interaction=_make_interaction())
        await view.send()
        said = r"built with pages= -- set its pages and call redraw\(\) instead"
        with pytest.raises(RuntimeError, match=said):
            await view.refresh_pages()
        with pytest.raises(RuntimeError, match=said):
            await view.refresh_data(["c"])

        view.pages = ["c"]
        await view.redraw()
        assert view.page_count == 1
