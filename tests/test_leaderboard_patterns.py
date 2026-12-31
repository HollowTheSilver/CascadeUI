"""Tests for LeaderboardLayoutView and PersistentLeaderboardLayoutView."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ui import (
    Container,
    LayoutView,
    MediaGallery,
    Section,
    Separator,
    TextDisplay,
    Thumbnail,
)
from helpers import forget_screen
from helpers import make_interaction as _make_interaction
from helpers import real_member

from cascadeui import MAX_MESSAGE_COMPONENTS
from cascadeui.state.singleton import get_store
from cascadeui.testing import stub_client
from cascadeui.views.layout import StatefulLayoutView
from cascadeui.views.patterns.leaderboard import (
    LeaderboardLayoutView,
    PersistentLeaderboardLayoutView,
    _BaseLeaderboardMixin,
)
from cascadeui.views.patterns.paginated import PaginatedLayoutView
from cascadeui.views.persistent import _PersistentMixin

# // ========================================( LeaderboardLayoutView )======================================== // #


SAMPLE_ENTRIES = [
    (111, {"wins": 10, "games": 15}),
    (222, {"wins": 7, "games": 12}),
    (333, {"wins": 3, "games": 8}),
]


def _page_text(view, page_idx=0):
    """Join all TextDisplay content inside a page's container(s)."""
    page = view.pages[page_idx]
    containers = [c for c in page if isinstance(c, Container)]
    texts = list(containers[0].walk_children())
    return " ".join(getattr(t, "content", "") for t in texts if isinstance(t, TextDisplay))


async def _make_view(cls=LeaderboardLayoutView, **kwargs):
    """Construct a leaderboard and build its initial page set."""
    interaction = _make_interaction()
    view = cls(interaction=interaction, **kwargs)
    await view.rebuild_pages()
    return view


async def _every_page(view):
    """Build each page no turn has built yet, as a turn to it would, and return them all.

    The board builds the page on screen and any other the first time it is
    shown, so a test reading past it builds the rest first.
    """
    if not view.pages:
        await view.rebuild_pages()
    for index, page in enumerate(view.pages):
        if page is None:
            view.pages[index] = await view._build_board_page(index)
    return view.pages


class TestLeaderboardLayoutViewInit:
    """Subclass hierarchy and basic construction."""

    def test_is_subclass_of_paginated_layout_view(self):
        assert issubclass(LeaderboardLayoutView, PaginatedLayoutView)

    def test_is_subclass_of_stateful_layout_view(self):
        assert issubclass(LeaderboardLayoutView, StatefulLayoutView)

    def test_is_subclass_of_layout_view(self):
        assert issubclass(LeaderboardLayoutView, LayoutView)

    def test_inherits_base_mixin(self):
        assert issubclass(LeaderboardLayoutView, _BaseLeaderboardMixin)

    def test_init_with_entries(self):
        interaction = _make_interaction()
        view = LeaderboardLayoutView(interaction=interaction, entries=SAMPLE_ENTRIES)
        assert view.get_entries() == SAMPLE_ENTRIES

    def test_init_without_entries_defaults_empty(self):
        interaction = _make_interaction()
        view = LeaderboardLayoutView(interaction=interaction)
        assert view.get_entries() == []

    def test_title_kwarg_overrides_class_default(self):
        interaction = _make_interaction()
        view = LeaderboardLayoutView(
            interaction=interaction, entries=SAMPLE_ENTRIES, title="Custom Title"
        )
        assert view.title == "Custom Title"

    def test_default_title(self):
        interaction = _make_interaction()
        view = LeaderboardLayoutView(interaction=interaction)
        assert view.title == "Leaderboard"

    def test_subtitle_kwarg_overrides_class_default(self):
        interaction = _make_interaction()
        view = LeaderboardLayoutView(
            interaction=interaction, entries=SAMPLE_ENTRIES, subtitle="Top Players"
        )
        assert view.subtitle == "Top Players"

    def test_default_subtitle(self):
        interaction = _make_interaction()
        view = LeaderboardLayoutView(interaction=interaction)
        assert view.subtitle == "Rankings"

    def test_subtitle_kwarg_none_explicitly_skips(self):
        """Passing ``subtitle=None`` at construction overrides the class default."""
        interaction = _make_interaction()
        view = LeaderboardLayoutView(interaction=interaction, entries=SAMPLE_ENTRIES, subtitle=None)
        assert view.subtitle is None

    def test_default_policies(self):
        interaction = _make_interaction()
        view = LeaderboardLayoutView(interaction=interaction)
        assert view.owner_only is True
        assert view.exit_policy == "delete"
        assert view.state_scope is None

    def test_default_entry_layout_is_lines(self):
        interaction = _make_interaction()
        view = LeaderboardLayoutView(interaction=interaction)
        assert view.entry_layout == "lines"

    def test_pages_empty_before_rebuild(self):
        """Async init hoist: pages are built in send(), not __init__."""
        interaction = _make_interaction()
        view = LeaderboardLayoutView(interaction=interaction, entries=SAMPLE_ENTRIES)
        assert view.pages == []

    @pytest.mark.parametrize("given", ["generator", "mapping", "members"])
    def test_a_board_rebuilt_from_its_kwargs_has_the_same_entries(self, given):
        """pop() and the Continue rebuild from the kwargs snapshot, and a
        persistent board's row saves it. A spent generator rebuilt an empty
        board, a mapping saved its ids as strings, and a member saved nothing."""
        pairs = [(111, {"wins": 10}), (222, {"wins": 7})]
        entries = {
            "generator": lambda: (pair for pair in pairs),
            "mapping": lambda: dict(pairs),
            "members": lambda: [(real_member(uid, name=f"p{uid}")[0], s) for uid, s in pairs],
        }[given]()
        view = LeaderboardLayoutView(interaction=_make_interaction(), entries=entries)

        rebuilt = LeaderboardLayoutView(**view._init_kwargs)
        restored = LeaderboardLayoutView(
            entries=json.loads(json.dumps(view._init_kwargs["entries"]))
        )

        assert [tuple(entry) for entry in view.get_entries()] == pairs
        assert [tuple(entry) for entry in rebuilt.get_entries()] == pairs
        assert [tuple(entry) for entry in restored.get_entries()] == pairs

    async def test_a_member_entry_shows_its_mention(self):
        """The default name formats the id as a mention; a Member rendered as
        <@name>, which Discord shows as plain text."""

        class Board(LeaderboardLayoutView):
            def get_entries(self):
                return [(real_member(111, name="alice")[0], {"wins": 10})]

        view = await _make_view(cls=Board)

        assert "<@111>" in _page_text(view)
        assert "alice" not in _page_text(view)

    def test_entries_of_ids_are_kept_as_given(self):
        """Entries with nothing to convert stay the caller's own list."""
        view = LeaderboardLayoutView(interaction=_make_interaction(), entries=SAMPLE_ENTRIES)
        assert view.get_entries() is SAMPLE_ENTRIES
        assert view._init_kwargs["entries"] is SAMPLE_ENTRIES


class TestLeaderboardBotProperty:
    """The read-only ``bot`` property exposes the injected client for overrides."""

    def test_returns_injected_client(self):
        interaction = _make_interaction()
        bot = MagicMock(spec=discord.Client)
        view = LeaderboardLayoutView(interaction=interaction, bot=bot)
        assert view.bot is bot

    def test_none_without_bot(self):
        interaction = _make_interaction()
        view = LeaderboardLayoutView(interaction=interaction)
        assert view.bot is None

    def test_a_subclass_property_supplies_the_client(self):
        """__init__ assigned through the setter, so a subclass that supplies
        its client with a read-only property raised AttributeError when built."""
        client = MagicMock(spec=discord.Client)

        class _Board(LeaderboardLayoutView):
            @property
            def bot(self):
                return client

        assert _Board(interaction=_make_interaction()).bot is client

    def test_a_subclass_class_attribute_supplies_the_client(self):
        """__init__ assigned through the setter, which stored None on the
        instance over a class attribute naming the client."""
        client = MagicMock(spec=discord.Client)

        class _Board(LeaderboardLayoutView):
            bot = client

        assert _Board(interaction=_make_interaction()).bot is client


class TestLeaderboardLayoutViewRendering:
    """Component tree construction via paginated pages."""

    async def test_empty_entries_renders_empty_message(self):
        view = await _make_view()
        assert len(view.pages) == 1
        assert "No entries recorded yet" in _page_text(view)

    async def test_entries_render_card_with_rankings(self):
        view = await _make_view(entries=SAMPLE_ENTRIES)
        content = _page_text(view)
        assert "<@111>" in content
        assert "<@222>" in content
        assert "<@333>" in content

    async def test_title_appears_in_rendered_card(self):
        view = await _make_view(entries=SAMPLE_ENTRIES, title="Test Board")
        assert "Test Board" in _page_text(view)

    async def test_top_n_limits_displayed_entries(self):
        class SmallBoard(LeaderboardLayoutView):
            leaderboard_top_n = 3

        many_entries = [(i, {"wins": 100 - i, "games": 100}) for i in range(20)]
        view = await _make_view(cls=SmallBoard, entries=many_entries)
        content = _page_text(view)
        assert "<@0>" in content
        assert "<@1>" in content
        assert "<@2>" in content
        assert "<@3>" not in content

    async def test_default_subtitle_renders_rankings_h3(self):
        view = await _make_view(entries=SAMPLE_ENTRIES)
        assert "### Rankings" in _page_text(view)

    async def test_class_level_subtitle_override(self):
        class HallOfFame(LeaderboardLayoutView):
            subtitle = "Hall of Fame"

        view = await _make_view(cls=HallOfFame, entries=SAMPLE_ENTRIES)
        content = _page_text(view)
        assert "### Hall of Fame" in content
        assert "### Rankings" not in content

    async def test_dynamic_subtitle_via_init(self):
        class DynamicBoard(LeaderboardLayoutView):
            def __init__(self, *args, **kwargs):
                total = len(kwargs.get("entries") or [])
                super().__init__(*args, **kwargs)
                self.subtitle = f"Top {total} of {total}"

        view = await _make_view(cls=DynamicBoard, entries=SAMPLE_ENTRIES)
        assert "### Top 3 of 3" in _page_text(view)

    async def test_subtitle_none_class_level_skips_h3(self):
        class NoSubtitle(LeaderboardLayoutView):
            subtitle = None

        view = await _make_view(cls=NoSubtitle, entries=SAMPLE_ENTRIES)
        assert "### " not in _page_text(view)

    async def test_subtitle_empty_string_skips_h3(self):
        class EmptySubtitle(LeaderboardLayoutView):
            subtitle = ""

        view = await _make_view(cls=EmptySubtitle, entries=SAMPLE_ENTRIES)
        assert "### " not in _page_text(view)

    async def test_subtitle_kwarg_none_skips_h3_at_construction(self):
        interaction = _make_interaction()
        view = LeaderboardLayoutView(interaction=interaction, entries=SAMPLE_ENTRIES, subtitle=None)
        await view.rebuild_pages()
        assert "### " not in _page_text(view)


class TestBuildSubtitle:
    """The line above the ranked rows could only be an H3 of ``subtitle``, and
    a board with no subtitle always carried a gap where it would sit."""

    @staticmethod
    def _shape(view, page_idx=0):
        """The rankings card's children: first text line, divider, gap, or section."""
        card = next(c for c in view.pages[page_idx] if isinstance(c, Container))
        shape = []
        for child in card.children:
            if isinstance(child, Separator):
                shape.append("divider" if child.visible else "gap")
            elif isinstance(child, TextDisplay):
                shape.append(child.content.split("\n")[0])
            else:
                shape.append(type(child).__name__)
        return shape

    @staticmethod
    def _board(line=None, layout="lines"):
        class _Board(LeaderboardLayoutView):
            entry_layout = layout

            def build_subtitle(self, page):
                return line

        return _Board

    @pytest.mark.parametrize("layout", ["lines", "sections"])
    async def test_by_default_the_line_follows_subtitle(self, layout):
        class _Board(LeaderboardLayoutView):
            entry_layout = layout

        with_subtitle = await _make_view(cls=_Board, entries=SAMPLE_ENTRIES)
        without = await _make_view(cls=_Board, entries=SAMPLE_ENTRIES, subtitle=None)

        assert self._shape(with_subtitle)[:3] == ["## Leaderboard", "divider", "### Rankings"]
        assert self._shape(without)[:3] == ["## Leaderboard", "divider", "gap"]

    async def test_a_returned_line_replaces_the_h3_in_the_rows_text(self):
        view = await _make_view(cls=self._board("-# Updated hourly"), entries=SAMPLE_ENTRIES)

        assert self._shape(view) == ["## Leaderboard", "divider", "-# Updated hourly"]
        assert "### Rankings" not in _page_text(view)

    @pytest.mark.parametrize("layout", ["lines", "sections"])
    async def test_an_empty_line_leaves_no_gap(self, layout):
        view = await _make_view(cls=self._board("", layout), entries=SAMPLE_ENTRIES)

        shape = self._shape(view)
        assert shape[:2] == ["## Leaderboard", "divider"]
        assert "gap" not in shape
        assert "### Rankings" not in _page_text(view)

    async def test_each_page_gets_its_own_line(self):
        class _Board(LeaderboardLayoutView):
            leaderboard_per_page = 1

            async def build_subtitle(self, page):
                return f"-# Page {page + 1}"

        view = await _make_view(cls=_Board, entries=SAMPLE_ENTRIES)
        await _every_page(view)

        assert [self._shape(view, i)[2] for i in range(3)] == [
            "-# Page 1",
            "-# Page 2",
            "-# Page 3",
        ]

    async def test_a_line_that_is_not_text_is_refused_naming_the_hook(self):
        with pytest.raises(TypeError, match=r"build_subtitle\(\) must return a str or None"):
            await _make_view(cls=self._board(TextDisplay("x")), entries=SAMPLE_ENTRIES)


class TestLeaderboardOverrideHooks:
    """Custom format_entry, build_header stats, and data-source overrides."""

    @staticmethod
    def _returning(hook, value):
        def returns(self, *args):
            return value

        return type("Board", (LeaderboardLayoutView,), {hook: returns})

    @pytest.mark.parametrize(
        "hook", ["build_title", "build_header", "build_footer", "on_leaderboard_empty"]
    )
    async def test_a_hook_returning_something_else_is_refused_naming_it(self, hook):
        """The value reached discord.py, which raised 'expected Item not int'
        from inside the library and named neither the hook nor the fix."""
        entries = [] if hook == "on_leaderboard_empty" else SAMPLE_ENTRIES
        with pytest.raises(
            TypeError, match=rf"Board\.{hook}\(\) must return V2 components or strings, got int"
        ):
            await _make_view(cls=self._returning(hook, 42), entries=entries)

    async def test_an_empty_state_hook_missing_its_return_is_refused(self):
        """None read as a cursor page still loading, so the board showed a
        'Loading...' line that never went away."""
        with pytest.raises(
            TypeError, match=r"on_leaderboard_empty\(\) must return V2 components or a string"
        ):
            await _make_view(cls=self._returning("on_leaderboard_empty", None), entries=[])

    async def test_an_empty_state_hook_returning_blank_text_is_refused_naming_it(self):
        """Blank text left the empty card with nothing in it, and a board with no
        title failed its send naming an empty Container, not the hook."""
        board = self._returning("on_leaderboard_empty", "   ")
        board.title = None
        board.subtitle = None
        with pytest.raises(ValueError, match=r"on_leaderboard_empty\(\) returned blank text"):
            await _make_view(cls=board, entries=[])

    @pytest.mark.parametrize(
        "value",
        [["Nobody yet", "Play a game"], lambda: TextDisplay("Nobody yet")],
        ids=["strings", "callable"],
    )
    async def test_an_empty_state_of_strings_or_a_callable_renders(self, value):
        view = await _make_view(cls=self._returning("on_leaderboard_empty", value), entries=[])

        assert "Nobody yet" in _page_text(view)

    async def test_custom_format_entry(self):
        class CustomFormat(LeaderboardLayoutView):
            def format_entry(self, rank, user_id, stats):
                return f"#{rank} user={user_id}"

        view = await _make_view(cls=CustomFormat, entries=SAMPLE_ENTRIES)
        assert "#1 user=111" in _page_text(view)

    async def test_build_header_renders_stats_from_ranked_entries(self):
        """build_header reads self.ranked_entries to build an Overview card."""
        from cascadeui.components.patterns.v2 import stats_card

        class StatsBoard(LeaderboardLayoutView):
            def build_header(self, page):
                if page != 0:
                    return None
                total = sum(e[1].get("games", 0) for e in self.ranked_entries)
                return stats_card("Overview", {"Total games": str(total)})

        view = await _make_view(cls=StatsBoard, entries=SAMPLE_ENTRIES)
        assert "35" in _page_text(view, page_idx=0)

    async def test_ranked_entries_exposes_loaded_slice(self):
        """self.ranked_entries is the loaded top-N slice, readable by hooks."""
        view = await _make_view(entries=SAMPLE_ENTRIES)
        assert view.ranked_entries == SAMPLE_ENTRIES[: view.leaderboard_top_n]

    async def test_no_summary_by_default(self):
        """A bare leaderboard renders just the rankings card, no stats section."""
        view = await _make_view(entries=SAMPLE_ENTRIES)
        page_0 = view.pages[0]
        containers = [c for c in page_0 if isinstance(c, Container)]
        assert len(containers) == 1  # only the rankings card, no summary

    async def test_custom_get_entries(self):
        class LiveBoard(LeaderboardLayoutView):
            def get_entries(self):
                return [(999, {"wins": 50, "games": 50})]

        view = await _make_view(cls=LiveBoard)
        assert "<@999>" in _page_text(view)

    async def test_custom_empty_message(self):
        class CustomEmpty(LeaderboardLayoutView):
            leaderboard_empty_message = "Nothing here yet!"

        view = await _make_view(cls=CustomEmpty)
        assert "Nothing here yet!" in _page_text(view)

    async def test_on_leaderboard_empty_override(self):
        """Subclass override replaces the default empty-state component tree."""
        from cascadeui.components.patterns.v2 import card

        class RichEmpty(LeaderboardLayoutView):
            def on_leaderboard_empty(self):
                return [card(TextDisplay("## Play your first game to appear here!"))]

        view = await _make_view(cls=RichEmpty)
        assert "Play your first game to appear here!" in _page_text(view)

    async def test_on_state_changed_rebuilds_pages(self):
        """on_state_changed refetches entries via get_entries() before rendering."""
        live_entries = [(1, {"wins": 5, "games": 10})]

        class LiveBoard(LeaderboardLayoutView):
            def get_entries(self):
                return live_entries

        view = await _make_view(cls=LiveBoard)
        assert "<@1>" in _page_text(view)

        live_entries.clear()
        live_entries.append((42, {"wins": 99, "games": 100}))

        view._message = None  # refresh() short-circuits with no message
        await view.on_state_changed({})

        assert "<@42>" in _page_text(view)
        assert "<@1>" not in _page_text(view)


class TestDefaultAvatarResolution:
    """The default get_avatar_url resolves avatars when a bot is provided."""

    def _bot_with_user(self, avatar_url="https://cdn.example/avatar.png"):
        user = MagicMock()
        user.display_avatar.with_size.return_value.url = avatar_url
        bot = MagicMock(spec=discord.Client)
        bot.get_user.return_value = user
        return bot

    async def test_no_bot_returns_none(self):
        # No bot -> decline resolution; the entry falls back to the
        # TextDisplay-collapse path (unchanged pre-bot behavior).
        view = LeaderboardLayoutView(interaction=_make_interaction())
        assert await view.get_avatar_url(111, {}) is None

    async def test_bot_cache_hit_returns_member_avatar(self):
        bot = self._bot_with_user()
        view = LeaderboardLayoutView(interaction=_make_interaction(), bot=bot)
        assert await view.get_avatar_url(111, {}) == "https://cdn.example/avatar.png"
        bot.get_user.assert_called_once_with(111)

    async def test_bot_cache_miss_returns_default_avatar(self):
        bot = MagicMock(spec=discord.Client)
        bot.get_user.return_value = None
        view = LeaderboardLayoutView(interaction=_make_interaction(), bot=bot)
        # user_id 111 -> (111 >> 22) % 6 == 0
        assert (
            await view.get_avatar_url(111, {}) == "https://cdn.discordapp.com/embed/avatars/0.png"
        )

    async def test_a_digit_string_id_is_looked_up_as_the_id_it_names(self):
        """JSON hands ids back as strings (scoped data after a restart). The
        default-avatar formula raised TypeError on one, on every render of a
        section board with a bot, and a cached member missed the cache."""
        bot = self._bot_with_user()
        view = LeaderboardLayoutView(interaction=_make_interaction(), bot=bot)
        assert await view.get_avatar_url("111", {}) == "https://cdn.example/avatar.png"
        bot.get_user.assert_called_once_with(111)

        bot.get_user.return_value = None
        assert (
            await view.get_avatar_url("111", {}) == "https://cdn.discordapp.com/embed/avatars/0.png"
        )

    async def test_an_id_that_names_no_user_gets_no_avatar(self):
        bot = self._bot_with_user()
        view = LeaderboardLayoutView(interaction=_make_interaction(), bot=bot)
        for user_id in ("team-a", "007"):
            assert await view.get_avatar_url(user_id, {}) is None
        bot.get_user.assert_not_called()

    async def test_bot_kwarg_stored_on_view(self):
        bot = MagicMock(spec=discord.Client)
        view = LeaderboardLayoutView(interaction=_make_interaction(), bot=bot)
        assert view._bot is bot

    def test_non_client_bot_rejected_at_construction(self):
        # A wrong-type bot fails here, not as an AttributeError deep inside
        # the section-mode avatar gather.
        with pytest.raises(TypeError, match="discord.Client"):
            LeaderboardLayoutView(interaction=_make_interaction(), bot="not-a-bot")

    def test_bot_is_stripped_from_persistence_round_trip(self):
        from cascadeui.persistence.manager import _NON_PERSISTABLE_KWARGS

        assert "bot" in _NON_PERSISTABLE_KWARGS

    async def test_persistent_on_bind_sets_bot(self):
        # The persistent variant cannot carry bot through the round-trip,
        # so on_bind injects it at send and restore for get_avatar_url.
        bot = self._bot_with_user()
        view = PersistentLeaderboardLayoutView(
            interaction=_make_interaction(), persistence_key="test-avatar-bind"
        )
        assert view._bot is None
        await view.on_bind(bot)
        assert view._bot is bot
        assert await view.get_avatar_url(111, {}) == "https://cdn.example/avatar.png"

    async def test_a_manual_on_bind_with_a_bot_that_is_not_a_client_raises(self):
        """A manual on_bind stored any object as the panel's bot, which the
        constructor and the setter both refuse. The send's own bind stores its
        bot before the hook, so a test double it hands over still passes."""
        view = PersistentLeaderboardLayoutView(
            interaction=_make_interaction(), persistence_key="test-bind-not-a-client"
        )

        with pytest.raises(TypeError, match="bot must be a discord.Client"):
            await view.on_bind(object())
        assert view.bot is None

    async def test_an_on_bind_that_skips_super_still_has_the_bot_after_send(self):
        """The send called on_bind without storing the bot, so an override that
        skipped super() left the board without avatars until a restart, whose
        reattach stores the bot before the hook."""
        bot = self._bot_with_user()
        bot.db = object()

        class Board(PersistentLeaderboardLayoutView):
            async def on_bind(self, bot):
                self.db = bot.db

        interaction = _make_interaction()
        interaction.client = bot
        view = Board(interaction=interaction, persistence_key="test-bind-skips-super")
        await view.send()

        assert view.bot is bot
        assert view.db is bot.db

    async def test_a_bare_channel_send_takes_the_bot_persistence_holds(self):
        """A send that found no bot on its context returned before storing
        one, so an override that skipped super() posted without avatars even
        after the documented manual on_bind call."""
        bot = self._bot_with_user()

        class Board(PersistentLeaderboardLayoutView):
            async def on_bind(self, bot):
                pass

        view = Board(context=self._bare_channel(), persistence_key="test-bind-bare-channel")
        self._hold_bot(view, bot)
        await view.on_bind(bot)
        await view.send()

        assert await view.get_avatar_url(111, {}) == "https://cdn.example/avatar.png"

    async def test_a_bare_channel_send_keeps_a_bot_passed_to_the_view(self):
        """The fallback only fills a view with no bot: an explicit ``bot=``
        is not replaced by the client persistence holds."""
        explicit = self._bot_with_user()
        held = self._bot_with_user()
        view = PersistentLeaderboardLayoutView(
            context=self._bare_channel(), persistence_key="test-bind-explicit", bot=explicit
        )
        self._hold_bot(view, held)
        await view.send()

        assert view.bot is explicit

    async def test_a_bare_channel_panel_reads_the_bot_persistence_holds_now(self):
        """Read when the panel renders, not stored at send: a restart in the
        same process adopts its new bot after the panel went out, and a
        stored copy kept resolving through the closed one."""
        old = self._bot_with_user("https://cdn.example/old.png")
        new = self._bot_with_user("https://cdn.example/new.png")
        view = PersistentLeaderboardLayoutView(
            context=self._bare_channel(), persistence_key="test-bind-live"
        )
        self._hold_bot(view, old)
        await view.send()
        view.state_store.persistence_manager._bot = new

        assert await view.get_avatar_url(111, {}) == "https://cdn.example/new.png"

    async def test_bot_on_a_persistent_board_is_the_client_it_was_given(self):
        """``bot`` means one thing on every view: the client the view was
        given. The persistent board's avatars still resolve through the bot
        persistence holds, but ``self.bot is None`` reads as "not given one"
        here as it does on every other view."""
        view = PersistentLeaderboardLayoutView(
            context=self._bare_channel(), persistence_key="test-bind-meaning"
        )
        self._hold_bot(view, self._bot_with_user())
        await view.send()

        assert view.bot is None
        assert await view.get_avatar_url(111, {}) == "https://cdn.example/avatar.png"

    async def test_a_leaderboard_that_is_not_persistent_reads_no_held_bot(self):
        """Without a bot a leaderboard renders entries as stacked text, so a
        fallback here would change every unbound board's layout."""
        view = LeaderboardLayoutView(interaction=_make_interaction())
        self._hold_bot(view, self._bot_with_user())

        assert view.bot is None
        assert await view.get_avatar_url(111, {}) is None

    @staticmethod
    def _bare_channel():
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 7
        channel.guild = MagicMock(id=9)
        message = MagicMock(id=555, channel=channel)
        message.edit = AsyncMock(return_value=message)
        channel.send = AsyncMock(return_value=message)
        return channel

    @staticmethod
    def _hold_bot(view, bot):
        from cascadeui.persistence import PersistenceManager

        manager = PersistenceManager(store=view.state_store)
        manager._bot = bot
        view.state_store.persistence_manager = manager

    async def test_an_on_bind_that_assigns_self_bot_sends(self):
        """The on_bind example assigned self.bot, which raised AttributeError
        on the leaderboard's read-only property at send and at restore."""
        bot = self._bot_with_user()

        class Board(PersistentLeaderboardLayoutView):
            async def on_bind(self, bot):
                self.bot = bot

        interaction = _make_interaction()
        interaction.client = bot
        view = Board(interaction=interaction, persistence_key="test-bind-assigns-bot")
        await view.send()

        assert view.bot is bot

    def test_assigning_a_bot_that_is_not_a_client_raises(self):
        view = LeaderboardLayoutView(interaction=_make_interaction())

        with pytest.raises(TypeError, match="bot must be a discord.Client"):
            view.bot = "not a client"
        assert view.bot is None


class TestASharedAvatarCache:
    """An avatar a backfill resolved serves every board on the same bot for ``avatar_cache_seconds``."""

    @staticmethod
    def _bot(url="https://real/111.png"):
        user = MagicMock()
        user.display_avatar.with_size.return_value.url = url
        bot = MagicMock(spec=discord.Client)
        bot.get_user = MagicMock(return_value=None)
        bot.fetch_user = AsyncMock(return_value=user)
        return bot

    @staticmethod
    async def _backfilled(board_class, bot, ids=(111,)):
        view = board_class(interaction=_make_interaction(), bot=bot)
        view.reload = AsyncMock()
        await view._backfill_avatars(list(ids))
        return view

    class _Board(LeaderboardLayoutView):
        avatar_backfill = True
        avatar_cache_seconds = 3600

    async def test_by_default_a_backfill_keeps_its_avatars_to_its_board(self):
        """A minor release keeps what the library did before: sharing is opt-in."""
        from cascadeui.views.patterns.leaderboard import _default_avatar_url

        class Board(LeaderboardLayoutView):
            avatar_backfill = True

        bot = self._bot()
        first = await self._backfilled(Board, bot)
        second = Board(interaction=_make_interaction(), bot=bot)

        assert Board.avatar_cache_seconds is None
        assert await first.get_avatar_url(111, {}) == "https://real/111.png"
        assert await second.get_avatar_url(111, {}) == _default_avatar_url(111)

    async def test_the_next_board_on_the_bot_shows_it_at_once(self):
        bot = self._bot()
        await self._backfilled(self._Board, bot)

        second = self._Board(interaction=_make_interaction(), bot=bot)

        assert await second.get_avatar_url(111, {}) == "https://real/111.png"
        assert await second.get_avatar_url("111", {}) == "https://real/111.png"

    async def test_another_bot_does_not_see_it(self):
        from cascadeui.views.patterns.leaderboard import _default_avatar_url

        await self._backfilled(self._Board, self._bot())
        other = self._Board(interaction=_make_interaction(), bot=self._bot())

        assert await other.get_avatar_url(111, {}) == _default_avatar_url(111)

    async def test_an_expired_avatar_gives_the_default_again(self):
        from cascadeui.views.patterns import leaderboard
        from cascadeui.views.patterns.leaderboard import _default_avatar_url

        bot = self._bot()
        await self._backfilled(self._Board, bot)
        cache = leaderboard._SHARED_AVATARS.get(bot)
        cache[(None, 111)] = (cache[(None, 111)][0], 0.0)

        second = self._Board(interaction=_make_interaction(), bot=bot)

        assert await second.get_avatar_url(111, {}) == _default_avatar_url(111)
        assert (None, 111) not in cache

    async def test_a_member_the_bot_can_see_shows_their_current_avatar(self):
        bot = self._bot()
        await self._backfilled(self._Board, bot)
        now = MagicMock()
        now.display_avatar.with_size.return_value.url = "https://now/111.png"
        bot.get_user.return_value = now

        second = self._Board(interaction=_make_interaction(), bot=bot)

        assert await second.get_avatar_url(111, {}) == "https://now/111.png"

    async def test_none_keeps_it_to_the_board_that_resolved_it(self):
        from cascadeui.views.patterns.leaderboard import _default_avatar_url

        class Board(self._Board):
            avatar_cache_seconds = None

        bot = self._bot()
        first = await self._backfilled(Board, bot)
        second = Board(interaction=_make_interaction(), bot=bot)

        assert await first.get_avatar_url(111, {}) == "https://real/111.png"
        assert await second.get_avatar_url(111, {}) == _default_avatar_url(111)

    async def test_past_the_cap_the_oldest_leaves(self, monkeypatch):
        from cascadeui.views.patterns import leaderboard

        monkeypatch.setattr(leaderboard, "_SHARED_AVATARS_MAX", 2)
        bot = self._bot()
        await self._backfilled(self._Board, bot, ids=(111, 222, 333))

        assert list(leaderboard._SHARED_AVATARS.get(bot)) == [(None, 222), (None, 333)]

    @staticmethod
    def _resolving(name):
        """A board whose own resolver records its calls and returns ``name``'s avatars."""
        calls = []

        class Board(TestASharedAvatarCache._Board):
            async def resolve_avatar_urls(self, user_ids):
                calls.append((self.guild_id, list(user_ids)))
                return {uid: f"https://{name}-{self.guild_id}/{uid}.png" for uid in user_ids}

        return Board, calls

    @staticmethod
    async def _backfilled_in(board_class, bot, guild_id, ids=(111,)):
        view = board_class(interaction=_make_interaction(guild_id=guild_id), bot=bot)
        view.reload = AsyncMock()
        await view._backfill_avatars(list(ids))
        return view

    async def test_a_boards_own_resolver_serves_only_its_own_server(self):
        """An override resolving server profile pictures served them on every board
        of the bot, other servers included, and the other boards' overrides never ran."""
        from cascadeui.views.patterns.leaderboard import _default_avatar_url

        bot = self._bot()
        Board, calls = self._resolving("profile")
        await self._backfilled_in(Board, bot, 900)

        same_server = Board(interaction=_make_interaction(guild_id=900), bot=bot)
        other_server = Board(interaction=_make_interaction(guild_id=901), bot=bot)
        library = self._Board(interaction=_make_interaction(guild_id=900), bot=bot)

        assert await same_server.get_avatar_url(111, {}) == "https://profile-900/111.png"
        assert await other_server.get_avatar_url(111, {}) == _default_avatar_url(111)
        assert await library.get_avatar_url(111, {}) == _default_avatar_url(111)
        await self._backfilled_in(Board, bot, 901)
        assert calls == [(900, [111]), (901, [111])]

    async def test_the_library_resolvers_avatars_do_not_stand_in_for_an_override(self):
        from cascadeui.views.patterns.leaderboard import _default_avatar_url

        bot = self._bot()
        await self._backfilled_in(self._Board, bot, 900)
        Board, _ = self._resolving("profile")

        mine = Board(interaction=_make_interaction(guild_id=900), bot=bot)

        assert await mine.get_avatar_url(111, {}) == _default_avatar_url(111)

    def test_the_setting_is_checked_when_the_class_is_defined(self):
        with pytest.raises(
            TypeError, match="avatar_cache_seconds must be a positive number or None"
        ):

            class Words(LeaderboardLayoutView):
                avatar_cache_seconds = "1h"

        with pytest.raises(ValueError, match="avatar_cache_seconds must be a positive number"):

            class Zero(LeaderboardLayoutView):
                avatar_cache_seconds = 0


class TestAvatarBackfill:
    """avatar_backfill renders defaults immediately, then resolves the real
    avatars off-path and reloads -- no sync-cache-defaults vs fetch-storm tradeoff.
    """

    def _capture(self, view):
        """Capture backfill scheduling on a per-instance mock task manager.

        Replaces the view's ``task_manager`` reference (instance-level) rather
        than mutating the shared singleton's ``create_task``, which would poison
        subscriber fan-out for every later test.
        """
        scheduled = []

        def _cap(owner, coro):
            scheduled.append((owner, coro))
            coro.close()  # do not leave the backfill coroutine unawaited

        view.task_manager = MagicMock()
        view.task_manager.create_task = _cap
        return scheduled

    async def test_schedules_backfill_on_cache_miss(self):
        from cascadeui.views.patterns.leaderboard import _default_avatar_url

        class _Board(LeaderboardLayoutView):
            avatar_backfill = True

        view = _Board(interaction=_make_interaction(), bot=MagicMock(spec=discord.Client))
        scheduled = self._capture(view)

        top = [(111, {}), (222, {})]
        # 111 missed the cache (default url); 222 resolved to a real url.
        avatar_urls = [_default_avatar_url(111), "https://real/222.png"]
        view._maybe_schedule_avatar_backfill(0, top, avatar_urls)

        assert len(scheduled) == 1
        assert scheduled[0][0] == view.id

    async def test_no_backfill_when_all_resolved(self):
        class _Board(LeaderboardLayoutView):
            avatar_backfill = True

        view = _Board(interaction=_make_interaction(), bot=MagicMock(spec=discord.Client))
        scheduled = self._capture(view)

        top = [(111, {})]
        view._maybe_schedule_avatar_backfill(0, top, ["https://real/111.png"])

        assert scheduled == []

    async def test_no_backfill_when_disabled(self):
        from cascadeui.views.patterns.leaderboard import _default_avatar_url

        view = LeaderboardLayoutView(
            interaction=_make_interaction(), bot=MagicMock(spec=discord.Client)
        )  # avatar_backfill defaults False
        scheduled = self._capture(view)

        view._maybe_schedule_avatar_backfill(0, [(111, {})], [_default_avatar_url(111)])

        assert scheduled == []

    async def test_signature_guard_prevents_reschedule(self):
        from cascadeui.views.patterns.leaderboard import _default_avatar_url

        class _Board(LeaderboardLayoutView):
            avatar_backfill = True

        view = _Board(interaction=_make_interaction(), bot=MagicMock(spec=discord.Client))
        scheduled = self._capture(view)

        top = [(111, {})]
        avatar_urls = [_default_avatar_url(111)]
        view._maybe_schedule_avatar_backfill(0, top, avatar_urls)
        view._maybe_schedule_avatar_backfill(0, top, avatar_urls)  # same entries: no re-schedule

        assert len(scheduled) == 1

    async def test_backfill_resolves_caches_and_reloads(self):
        class _Board(LeaderboardLayoutView):
            avatar_backfill = True

        user = MagicMock()
        user.display_avatar.with_size.return_value.url = "https://real/111.png"
        bot = MagicMock(spec=discord.Client)
        bot.fetch_user = AsyncMock(return_value=user)

        view = _Board(interaction=_make_interaction(), bot=bot)
        view.reload = AsyncMock()

        await view._backfill_avatars([111])

        assert view._avatar_cache[111] == "https://real/111.png"
        view.reload.assert_awaited_once_with(force=True)
        # get_avatar_url now serves the cached real avatar, not a default.
        assert await view.get_avatar_url(111, {}) == "https://real/111.png"

    async def test_a_digit_string_id_is_backfilled_as_the_id_it_names(self):
        """The miss check raised TypeError on a string id from the
        default-avatar formula, and the fetch asked Discord for the string."""
        from cascadeui.views.patterns.leaderboard import _default_avatar_url

        class _Board(LeaderboardLayoutView):
            avatar_backfill = True

        user = MagicMock()
        user.display_avatar.with_size.return_value.url = "https://real/111.png"
        bot = MagicMock(spec=discord.Client)
        bot.fetch_user = AsyncMock(return_value=user)
        view = _Board(interaction=_make_interaction(), bot=bot)
        scheduled = self._capture(view)

        top = [("111", {}), ("team-a", {"display_name": "Team A"})]
        view._maybe_schedule_avatar_backfill(0, top, [_default_avatar_url(111), None])
        assert len(scheduled) == 1

        view.reload = AsyncMock()
        await view._backfill_avatars(["111", "team-a"])

        bot.fetch_user.assert_awaited_once_with(111)
        assert view._avatar_cache == {"111": "https://real/111.png"}
        assert await view.get_avatar_url("111", {}) == "https://real/111.png"

    async def test_a_backfill_that_resolves_during_the_send_reaches_the_message(self):
        """The backfill is scheduled from inside the send's own on_load. When
        it resolved before that on_load finished, its reload ran a second
        on_load alongside the first, found no message to render onto, and
        the send then shipped the default avatars it had resolved earlier.
        The signature stamp kept the backfill from ever running again."""
        header_gate = asyncio.Event()

        class Board(LeaderboardLayoutView):
            entry_layout = "sections"
            avatar_backfill = True
            parked = False

            async def build_header(self, page):
                # Only the first (send-time) build is slow, so the backfill's
                # own build finishes first.
                if not self.parked:
                    self.parked = True
                    await header_gate.wait()
                return None

        user = MagicMock()
        user.display_avatar.with_size.return_value.url = "https://real/avatar.png"
        bot = stub_client()
        bot.get_user = MagicMock(return_value=None)
        bot.fetch_user = AsyncMock(return_value=user)

        interaction = _make_interaction()
        delivered = []

        async def send_message(**kwargs):
            delivered.append(str(kwargs["view"].to_components()))
            interaction.response.is_done.return_value = True

        interaction.response.send_message = AsyncMock(side_effect=send_message)
        message = interaction.original_response.return_value

        async def edit(**kwargs):
            delivered.append(str(kwargs["view"].to_components()))

        message.edit = AsyncMock(side_effect=edit)

        view = Board(interaction=interaction, bot=bot, entries=[(111, {"wins": 3})])
        send = asyncio.create_task(view.send())
        for _ in range(20):  # the backfill resolves while the header is parked
            await asyncio.sleep(0)
        header_gate.set()
        await asyncio.wait_for(send, timeout=2)
        await asyncio.wait_for(view.task_manager.wait_tasks(view.id), timeout=2)

        assert bot.fetch_user.await_count == 1  # the backfill ran during the send
        assert "https://real/avatar.png" in delivered[-1]

    async def test_a_backfill_in_flight_during_a_failed_push_still_lands(self):
        """A push cancelled the board's tasks before an edit it could still
        fail, so a rolled-back board kept default avatars until its entries
        changed."""
        from helpers import RenderableLayoutView

        gate = asyncio.Event()

        class Board(LeaderboardLayoutView):
            entry_layout = "sections"
            avatar_backfill = True

            async def resolve_avatar_urls(self, user_ids):
                await gate.wait()
                return {uid: f"https://real/{uid}.png" for uid in user_ids}

        class Detail(RenderableLayoutView):
            pass

        bot = stub_client()
        bot.get_user = MagicMock(return_value=None)
        board = Board(interaction=_make_interaction(), bot=bot, entries=[(111, {"wins": 3})])
        await board.send()

        message = board._message
        shown = []
        error = discord.HTTPException(MagicMock(status=503), "boom")

        async def channel_edit(**kwargs):
            if isinstance(kwargs.get("view"), Detail):
                raise error
            shown.append(str(kwargs["view"].to_components()))
            return message

        nav = _make_interaction(is_done=True)
        nav.edit_original_response = AsyncMock(side_effect=error)
        message.edit = AsyncMock(side_effect=channel_edit)
        await board.push(Detail, interaction=nav)
        assert not board.is_finished()

        gate.set()
        await asyncio.wait_for(board.task_manager.wait_tasks(board.id), timeout=2)

        assert shown and "https://real/111.png" in shown[-1]


class TestPageFrameHooks:
    """build_header / build_footer page-frame placement."""

    def test_default_hooks_return_none(self):
        interaction = _make_interaction()
        view = LeaderboardLayoutView(interaction=interaction)
        assert view.build_header(0) is None
        assert view.build_footer(0) is None

    async def test_defaults_add_no_frame(self):
        """None defaults leave the page shape unchanged: rankings card only."""
        view = await _make_view(entries=SAMPLE_ENTRIES)
        page_0 = view.pages[0]
        assert len(page_0) == 1
        assert isinstance(page_0[0], Container)

    async def test_header_renders_first_on_page(self):
        class Banner(LeaderboardLayoutView):
            def build_header(self, page):
                return MediaGallery(discord.MediaGalleryItem("https://example.com/banner.png"))

        view = await _make_view(cls=Banner, entries=SAMPLE_ENTRIES)
        page_0 = view.pages[0]
        assert isinstance(page_0[0], MediaGallery)
        assert isinstance(page_0[1], Container)

    async def test_footer_renders_last_inside_rankings_card(self):
        class Footed(LeaderboardLayoutView):
            def build_footer(self, page):
                return TextDisplay("-# Updated hourly")

        view = await _make_view(cls=Footed, entries=SAMPLE_ENTRIES)
        page_0 = view.pages[0]
        rankings_card = page_0[-1]
        assert isinstance(rankings_card, Container)
        # Footer rides as the last child inside the rankings card.
        assert rankings_card.children[-1].content == "-# Updated hourly"

    async def test_header_content_precedes_rankings_card(self):
        """build_header content (banner + Overview card) renders above the
        rankings card, in list order."""
        from cascadeui.components.patterns.v2 import card

        class Framed(LeaderboardLayoutView):
            def build_header(self, page):
                return [
                    MediaGallery(discord.MediaGalleryItem("https://example.com/banner.png")),
                    card(TextDisplay("## Overview")),
                ]

            def build_footer(self, page):
                return TextDisplay("-# footer")

        view = await _make_view(cls=Framed, entries=SAMPLE_ENTRIES)
        page_0 = view.pages[0]
        assert [type(c).__name__ for c in page_0] == ["MediaGallery", "Container", "Container"]
        # Footer is the last child of the rankings card, not a top-level sibling.
        assert page_0[-1].children[-1].content == "-# footer"

    async def test_list_return_is_spliced(self):
        class MultiFrame(LeaderboardLayoutView):
            def build_footer(self, page):
                return [TextDisplay("line one"), TextDisplay("line two")]

        view = await _make_view(cls=MultiFrame, entries=SAMPLE_ENTRIES)
        rankings_card = view.pages[0][-1]
        assert rankings_card.children[-2].content == "line one"
        assert rankings_card.children[-1].content == "line two"

    async def test_page_index_targets_first_page_only(self):
        class FirstPageBanner(LeaderboardLayoutView):
            leaderboard_per_page = 2

            def build_header(self, page):
                if page != 0:
                    return None
                return MediaGallery(discord.MediaGalleryItem("https://example.com/banner.png"))

        many_entries = [(i, {"wins": 10 - i, "games": 10}) for i in range(6)]
        view = await _make_view(cls=FirstPageBanner, entries=many_entries)
        await _every_page(view)
        assert isinstance(view.pages[0][0], MediaGallery)
        for page in view.pages[1:]:
            assert not any(isinstance(c, MediaGallery) for c in page)

    async def test_unconditional_frame_on_every_page(self):
        """The hook receives each page's zero-based index during the build."""

        class EveryPage(LeaderboardLayoutView):
            leaderboard_per_page = 2

            def build_footer(self, page):
                return TextDisplay(f"-# page {page}")

        many_entries = [(i, {"wins": 10 - i, "games": 10}) for i in range(6)]
        view = await _make_view(cls=EveryPage, entries=many_entries)
        await _every_page(view)
        assert len(view.pages) == 3
        for idx, page in enumerate(view.pages):
            assert page[-1].children[-1].content == f"-# page {idx}"

    async def test_framed_page_with_nav_inside_container_stays_send_legal(self):
        """The rankings card is a Container, so a framed page cannot take
        the ``nav_inside_container`` wrap; it must fall back to the sibling
        layout instead of composing a nested-Container tree the placement
        validator rejects.
        """
        from cascadeui.components.patterns.v2 import card, gallery
        from cascadeui.views._placement import validate_placement

        class FramedWrapped(LeaderboardLayoutView):
            nav_inside_container = True
            leaderboard_per_page = 2

            def build_header(self, page):
                if page != 0:
                    return None
                return [
                    gallery("https://example.com/banner.png"),
                    card(TextDisplay("## Overview")),
                ]

            def build_footer(self, page):
                return TextDisplay("-# footer")

        many_entries = [(i, {"wins": 10 - i, "games": 10}) for i in range(6)]
        view = await _make_view(cls=FramedWrapped, entries=many_entries)
        await view.on_load()
        validate_placement(view)
        # Sibling fallback: the nav row is a top-level child, not nested.
        assert view._nav_row in list(view.children)

    async def test_frames_render_on_the_empty_page(self):
        """The frames compose around the empty state as they do around the
        rankings card: the board keeps its frame while empty. A footer that
        carries board state (a pause notice on a lapsed board) is needed
        most exactly when there are no entries to render.
        """

        class Framed(LeaderboardLayoutView):
            def build_header(self, page):
                return TextDisplay("header line")

            def build_footer(self, page):
                return TextDisplay("-# paused: season lapsed")

        view = await _make_view(cls=Framed)
        page = view.pages[0]
        assert len(page) == 2
        # Header above the card, as on a page with entries.
        assert isinstance(page[0], TextDisplay)
        assert page[0].content == "header line"
        # A raw footer folds into the empty-state card below its content.
        empty_card = page[1]
        assert isinstance(empty_card, Container)
        assert empty_card.children[-1].content == "-# paused: season lapsed"
        assert "No entries recorded yet" in _page_text(view)

    async def test_container_footer_renders_as_own_card_on_empty_page(self):
        from cascadeui.components.patterns.v2 import card

        class CardFooted(LeaderboardLayoutView):
            def build_footer(self, page):
                return card(TextDisplay("standalone footer card"))

        view = await _make_view(cls=CardFooted)
        page = view.pages[0]
        assert isinstance(page[-1], Container)
        texts = [t.content for t in page[-1].walk_children() if isinstance(t, TextDisplay)]
        assert texts == ["standalone footer card"]

    async def test_empty_page_frame_hooks_see_empty_ranked_entries(self):
        seen = {}

        class Aggregating(LeaderboardLayoutView):
            def build_header(self, page):
                seen["header"] = list(self.ranked_entries)
                return None

            def build_footer(self, page):
                seen["footer"] = list(self.ranked_entries)
                return None

        await _make_view(cls=Aggregating)
        assert seen == {"header": [], "footer": []}

    async def test_framed_empty_page_is_send_legal(self):
        from cascadeui.components.patterns.v2 import card, gallery
        from cascadeui.views._placement import validate_placement

        class Framed(LeaderboardLayoutView):
            def build_header(self, page):
                return gallery("https://example.com/banner.png")

            def build_footer(self, page):
                return [TextDisplay("-# paused"), card(TextDisplay("footer card"))]

        view = await _make_view(cls=Framed)
        view._recompose_page_tree(rebuild_nav=True)
        validate_placement(view)


class TestCardMasthead:
    """banner / title / build_title masthead composition."""

    BANNER_URL = "https://example.com/banner.png"

    def _rankings_card(self, view, page_idx=0):
        containers = [c for c in view.pages[page_idx] if isinstance(c, Container)]
        return containers[-1]

    def _has_h2(self, view, page_idx=0):
        # startswith("## ") misses the H3 subtitle ("###..."), so this
        # detects only a rendered H2 title line.
        return any(
            t.content.startswith("## ")
            for t in self._rankings_card(view, page_idx).walk_children()
            if isinstance(t, TextDisplay)
        )

    @pytest.mark.parametrize("entries", [SAMPLE_ENTRIES, []], ids=["entries", "empty"])
    async def test_a_card_from_build_title_is_refused_naming_the_hook(self, entries):
        """The masthead renders inside the rankings card. A card there failed
        inside card() itself, whose message told the caller to place it as a
        sibling, which build_title cannot do."""
        from cascadeui import card

        class _Board(LeaderboardLayoutView):
            def build_title(self, page):
                return card("## Season 3")

        with pytest.raises(ValueError, match=r"_Board\.build_title\(\) returned a Container"):
            await _make_view(cls=_Board, entries=entries)

    async def test_banner_renders_above_title(self):
        view = await _make_view(entries=SAMPLE_ENTRIES, banner=self.BANNER_URL)
        children = list(self._rankings_card(view).children)
        assert isinstance(children[0], MediaGallery)
        assert isinstance(children[1], TextDisplay)
        assert children[1].content == "## Leaderboard"

    async def test_banner_only_when_title_none(self):
        view = await _make_view(entries=SAMPLE_ENTRIES, banner=self.BANNER_URL, title=None)
        children = list(self._rankings_card(view).children)
        assert isinstance(children[0], MediaGallery)
        assert not self._has_h2(view)

    async def test_title_none_without_banner_skips_masthead_and_divider(self):
        view = await _make_view(entries=SAMPLE_ENTRIES, title=None)
        children = list(self._rankings_card(view).children)
        assert not isinstance(children[0], (MediaGallery, Separator))
        assert not self._has_h2(view)

    async def test_empty_string_title_class_level_suppresses_heading(self):
        class Bare(LeaderboardLayoutView):
            title = ""

        view = await _make_view(cls=Bare, entries=SAMPLE_ENTRIES)
        assert not self._has_h2(view)

    async def test_divider_renders_under_banner_only_masthead(self):
        view = await _make_view(entries=SAMPLE_ENTRIES, banner=self.BANNER_URL, title=None)
        children = list(self._rankings_card(view).children)
        assert isinstance(children[0], MediaGallery)
        assert isinstance(children[1], Separator)

    async def test_build_title_replaces_declarative_masthead(self):
        class CustomMasthead(LeaderboardLayoutView):
            def build_title(self, page):
                return TextDisplay("# Season Finale")

        view = await _make_view(cls=CustomMasthead, entries=SAMPLE_ENTRIES, banner=self.BANNER_URL)
        children = list(self._rankings_card(view).children)
        assert children[0].content == "# Season Finale"
        # The hook wins outright: no banner gallery, no ## text title.
        assert not any(isinstance(c, MediaGallery) for c in children)
        assert "## Leaderboard" not in _page_text(view)

    async def test_build_title_none_falls_back_per_page(self):
        class FirstPageOnly(LeaderboardLayoutView):
            leaderboard_per_page = 2

            def build_title(self, page):
                if page != 0:
                    return None
                return TextDisplay("# Grand Opening")

        many_entries = [(i, {"wins": 10 - i, "games": 10}) for i in range(6)]
        view = await _make_view(cls=FirstPageOnly, entries=many_entries)
        await _every_page(view)
        assert "# Grand Opening" in _page_text(view, page_idx=0)
        assert _page_text(view, page_idx=1).startswith("## Leaderboard")

    async def test_banner_asset_like_object_coerces_to_url(self):
        asset = MagicMock()
        asset.url = self.BANNER_URL
        view = await _make_view(entries=SAMPLE_ENTRIES, banner=asset)
        children = list(self._rankings_card(view).children)
        assert isinstance(children[0], MediaGallery)
        assert children[0].items[0].media.url == self.BANNER_URL

    def test_banner_invalid_kwarg_raises_at_construction(self):
        with pytest.raises(TypeError, match=r"banner= must be"):
            LeaderboardLayoutView(
                interaction=_make_interaction(), entries=SAMPLE_ENTRIES, banner=123
            )

    def test_banner_invalid_class_value_raises_at_definition(self):
        with pytest.raises(TypeError, match=r"banner= must be"):

            class BadBanner(LeaderboardLayoutView):
                banner = 123

    def test_set_class_attribute_banner_validates(self):
        """Per-instance banner overrides run the same validator as class
        definition, so misuse fails at the call site instead of deep
        inside a later async rebuild.
        """
        view = LeaderboardLayoutView(interaction=_make_interaction(), entries=SAMPLE_ENTRIES)
        with pytest.raises(TypeError, match=r"banner= must be"):
            view.set_class_attribute("banner", 123)
        view.set_class_attribute("banner", self.BANNER_URL)
        assert view.banner == self.BANNER_URL

    def test_init_kwargs_store_coerced_banner(self):
        """The kwargs snapshot must hold the coerced URL string, not the
        raw Asset object -- a live Asset in the registry row declines the
        whole persistence write and the panel never reattaches.
        """
        asset = MagicMock()
        asset.url = self.BANNER_URL
        view = LeaderboardLayoutView(
            interaction=_make_interaction(), entries=SAMPLE_ENTRIES, banner=asset
        )
        assert view._init_kwargs["banner"] == self.BANNER_URL

    async def test_build_title_empty_list_renders_no_masthead(self):
        """An explicit empty list means "no masthead on this page" and is
        distinct from ``None`` (which falls back to the declarative pair).
        """

        class BareFirstPage(LeaderboardLayoutView):
            leaderboard_per_page = 2

            def build_title(self, page):
                return [] if page == 0 else None

        many_entries = [(i, {"wins": 10 - i, "games": 10}) for i in range(6)]
        view = await _make_view(cls=BareFirstPage, entries=many_entries, banner=self.BANNER_URL)
        await _every_page(view)
        page_0_children = list(self._rankings_card(view, 0).children)
        assert not isinstance(page_0_children[0], (MediaGallery, Separator))
        assert not self._has_h2(view, 0)
        # Page 1 falls back to the declarative banner + title pair.
        assert isinstance(list(self._rankings_card(view, 1).children)[0], MediaGallery)
        assert self._has_h2(view, 1)

    async def test_frame_hook_bare_string_wraps_in_textdisplay(self):
        class StringFooter(LeaderboardLayoutView):
            def build_footer(self, page):
                return "-# plain string caption"

        view = await _make_view(cls=StringFooter, entries=SAMPLE_ENTRIES)
        footer = view.pages[0][-1].children[-1]
        assert isinstance(footer, TextDisplay)
        assert footer.content == "-# plain string caption"

    async def test_a_board_with_no_subtitle_still_shows_its_rows(self):
        class _Board(LeaderboardLayoutView):
            subtitle = None

            def format_entry(self, rank, user_id, stats):
                return f"#{rank}:{user_id}"

        view = _Board(interaction=_make_interaction(), entries=[(1, {"s": 3}), (2, {"s": 2})])
        await view.send()

        shown = [i.content for i in view.walk_children() if isinstance(i, TextDisplay)]
        assert "#1:1\n#2:2" in shown


# // ========================================( Pagination )======================================== // #


class TestLeaderboardPagination:
    """Multi-page behavior when entries exceed per_page."""

    async def test_single_page_when_entries_fit(self):
        """Three entries with default top_n=10 produces one page."""
        view = await _make_view(entries=SAMPLE_ENTRIES)
        assert len(view.pages) == 1

    async def test_no_top_n_and_no_paging_put_every_entry_on_one_page(self):
        """Both set to None raised TypeError from inside the page build."""

        class EveryEntry(LeaderboardLayoutView):
            leaderboard_top_n = None
            leaderboard_per_page = None

        entries = [(i, {"wins": 100 - i, "games": 100}) for i in range(12)]
        view = await _make_view(cls=EveryEntry, entries=entries)

        assert len(view.pages) == 1
        assert len(view.ranked_entries) == 12

    async def test_multi_page_when_entries_exceed_per_page(self):
        """10 entries with per_page=3 produces 4 pages (3+3+3+1)."""

        class PagedBoard(LeaderboardLayoutView):
            leaderboard_top_n = 10
            leaderboard_per_page = 3

        entries = [(i, {"wins": 100 - i, "games": 100}) for i in range(10)]
        view = await _make_view(cls=PagedBoard, entries=entries)
        assert len(view.pages) == 4

    async def test_multi_page_nav_row_attached_once(self):
        """The navigation ActionRow appears in the view tree exactly once
        after the preload tree layout runs.

        ``LeaderboardLayoutView.on_load`` calls ``_compose_pagination_tree``
        to lay out the page content + nav row in a single shot. An
        earlier shape called ``_add_page_content`` and then
        ``add_item(self._nav_row)`` separately, which double-attached
        the nav row -- discord.py would render two duplicate button rows.
        """

        class PagedBoard(LeaderboardLayoutView):
            leaderboard_top_n = 10
            leaderboard_per_page = 3

        entries = [(i, {"wins": 100 - i, "games": 100}) for i in range(10)]
        view = PagedBoard(interaction=_make_interaction(), entries=entries)

        # on_load is the preload seam that lays out the tree the user sees.
        await view.on_load()

        nav_row = view._nav_row
        assert nav_row is not None
        nav_count = sum(1 for c in view.children if c is nav_row)
        assert nav_count == 1, f"Nav row attached {nav_count} times, expected 1"

    async def test_per_page_defaults_to_top_n(self):
        """When leaderboard_per_page is None, uses top_n as page size."""

        class SmallBoard(LeaderboardLayoutView):
            leaderboard_top_n = 5
            leaderboard_per_page = None

        entries = [(i, {"wins": 100 - i, "games": 100}) for i in range(5)]
        view = await _make_view(cls=SmallBoard, entries=entries)
        assert len(view.pages) == 1

    async def test_cross_page_rank_numbering(self):
        """Page 2 starts at rank per_page+1, not rank 1.

        The default ``format_rank`` renders ranks 1-3 as medal emoji and
        rank 4+ as bold numbers. Assertions split on that boundary:
        page 1 holds the podium, page 2 holds the bold-number tail.
        """

        class PagedBoard(LeaderboardLayoutView):
            leaderboard_top_n = 6
            leaderboard_per_page = 3

        entries = [(i, {"wins": 100 - i, "games": 100}) for i in range(6)]
        view = await _make_view(cls=PagedBoard, entries=entries)
        await _every_page(view)
        page1 = _page_text(view, 0)
        page2 = _page_text(view, 1)

        assert "\U0001f947" in page1
        assert "\U0001f948" in page1
        assert "\U0001f949" in page1
        assert "**4.**" in page2
        assert "**5.**" in page2
        assert "**6.**" in page2

    async def test_title_on_every_page(self):
        """Title heading appears on all pages."""

        class PagedBoard(LeaderboardLayoutView):
            leaderboard_top_n = 6
            leaderboard_per_page = 3

        entries = [(i, {"wins": 100 - i, "games": 100}) for i in range(6)]
        view = await _make_view(cls=PagedBoard, entries=entries)
        await _every_page(view)
        for page_idx in range(len(view.pages)):
            assert "Leaderboard" in _page_text(view, page_idx)

    async def test_rebuild_pages_refreshes_data(self):
        """rebuild_pages re-reads get_entries and rebuilds the page list."""
        view = await _make_view(entries=SAMPLE_ENTRIES)
        assert len(view.pages) == 1

        view._entries = [(i, {"wins": i, "games": i}) for i in range(20)]
        await view.rebuild_pages()
        assert "<@0>" in _page_text(view)

    async def test_rebuild_pages_clamps_current_page(self):
        """rebuild_pages clamps current_page when entries shrink."""

        class PagedBoard(LeaderboardLayoutView):
            leaderboard_top_n = 10
            leaderboard_per_page = 3

        entries = [(i, {"wins": i, "games": i}) for i in range(10)]
        view = await _make_view(cls=PagedBoard, entries=entries)
        view.current_page = 3
        view._entries = SAMPLE_ENTRIES
        await view.rebuild_pages()
        assert view.current_page == 0

    def test_has_paginated_nav_buttons_when_multi_page(self):
        """Multi-page leaderboards get paginated navigation buttons.

        The nav buttons are created unconditionally by the paginated base
        ``__init__``; they simply disable when only one page exists.
        Synchronous check -- no page build required.
        """

        class PagedBoard(LeaderboardLayoutView):
            leaderboard_top_n = 10
            leaderboard_per_page = 3

        interaction = _make_interaction()
        view = PagedBoard(
            interaction=interaction,
            entries=[(i, {"wins": 100 - i, "games": 100}) for i in range(10)],
        )
        assert hasattr(view, "_prev_btn")
        assert hasattr(view, "_next_btn")

    async def test_no_nav_buttons_disabled_when_single_page(self):
        """Single-page leaderboard has prev/next disabled."""
        view = await _make_view(entries=SAMPLE_ENTRIES)
        assert view._prev_btn.disabled is True
        assert view._next_btn.disabled is True


class TestLeaderboardReload:
    """on_load re-fetches + recomposes the tree; the inherited reload()
    (on_load + refresh) is the public out-of-band refresh, replacing the
    reach into _build_nav_buttons / _update_page / _entries_signature.
    """

    async def test_a_reload_whose_fetch_fails_keeps_the_page_a_click_showed(self):
        """A page turn that went out while reload() fetched was undone once
        the fetch failed: the tree went back to the one the reload began on,
        page one's rows under the "Page 2/3" the click had set, and the close
        froze that."""
        from helpers import until

        entries = [(1000 + i, {"score": 100 - i}) for i in range(15)]
        fetched = asyncio.Event()

        class _Board(LeaderboardLayoutView):
            leaderboard_top_n = 15
            leaderboard_per_page = 5
            failing = False

            async def get_entries(self):
                if self.failing:
                    self.failing = False
                    await fetched.wait()
                    raise RuntimeError("the database is down")
                return entries

        view = _Board(interaction=_make_interaction(), entries=entries)
        await view.send()
        view.failing = True
        reload = asyncio.create_task(view.reload())
        await until(lambda: not view.failing)
        await view._scheduled_task(view._next_btn, _make_interaction(message=view._message))
        page_two = list(view.children)
        fetched.set()

        with pytest.raises(RuntimeError, match="the database is down"):
            await reload

        assert view.current_page == 1
        assert list(view.children) == page_two

    async def test_a_page_turn_that_never_landed_stays_undone_when_the_reload_fails(self):
        """A page turn whose edit never reached Discord rewound to page one,
        and the reload failing after it put page two's rows back under the
        rewound "Page 1/3", which the close then froze."""
        import aiohttp
        from discord.ui import TextDisplay
        from helpers import until

        entries = [(1000 + i, {"score": 100 - i}) for i in range(15)]
        fetched = asyncio.Event()

        class _Board(LeaderboardLayoutView):
            leaderboard_top_n = 15
            leaderboard_per_page = 5
            failing = False

            async def get_entries(self):
                if self.failing:
                    self.failing = False
                    await fetched.wait()
                    raise RuntimeError("the database is down")
                return entries

        def texts(tree):
            return [c.content for c in tree.walk_children() if isinstance(c, TextDisplay)]

        view = _Board(interaction=_make_interaction(), entries=entries)
        await view.send()
        page_one = texts(view)
        view.failing = True
        reload = asyncio.create_task(view.reload())
        await until(lambda: not view.failing)
        click = _make_interaction(message=view._message)
        dropped = aiohttp.ClientConnectionError("reset")
        click.response.edit_message = AsyncMock(side_effect=dropped)
        landed = view._message.edit.side_effect
        view._message.edit.side_effect = dropped
        await view._scheduled_task(view._next_btn, click)
        view._message.edit.side_effect = landed
        assert view.current_page == 0
        fetched.set()

        with pytest.raises(RuntimeError, match="the database is down"):
            await reload

        assert view.current_page == 0
        assert texts(view) == page_one

    async def test_on_load_builds_pages_and_tree(self):
        # on_load is the preload seam: after it runs, pages are built and
        # the tree is composed -- no send() needed to be render-ready.
        view = LeaderboardLayoutView(interaction=_make_interaction(), entries=SAMPLE_ENTRIES)
        assert view.pages == []  # __init__ hands the base an empty list

        await view.on_load()

        assert len(view.pages) >= 1
        assert len(list(view.children)) >= 1  # tree composed

    async def test_reload_refetches_and_rerenders(self):
        # A live board whose get_entries() changes out-of-band: reload()
        # picks up the new data (signature changes) and edits the message.
        class LiveBoard(LeaderboardLayoutView):
            def __init__(self, *args, **kwargs):
                self._live = list(SAMPLE_ENTRIES)
                super().__init__(*args, **kwargs)

            def get_entries(self):
                return self._live

        view = LiveBoard(interaction=_make_interaction())
        await view.on_load()
        sig_before = view._entries_signature

        view._message = MagicMock()
        view._message.edit = AsyncMock()

        view._live = view._live + [(999, {"wins": 1, "games": 1})]
        await view.reload()

        assert view._entries_signature != sig_before  # re-fetched new data
        view._message.edit.assert_awaited()  # re-rendered the message

    @pytest.mark.parametrize("override", [None, "nav_divider"], ids=["plain", "instance_override"])
    async def test_a_reload_shows_a_page_the_grown_board_has(self, override):
        """A page set past the old page list was clamped to the old last page
        before a reload rebuilt the grown board, so the reload showed ranks
        6-10 instead of the page asked for. An instance override of what the
        tree is built from made the base recompose, and clamp, before the
        entries were fetched."""

        class GrowingBoard(LeaderboardLayoutView):
            leaderboard_top_n = 50
            leaderboard_per_page = 5
            size = 10

            def get_entries(self):
                return [(1000 + i, {"wins": 100 - i, "games": 100}) for i in range(self.size)]

        view = GrowingBoard(interaction=_make_interaction())
        await view.on_load()
        assert len(view.pages) == 2
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        view.size = 25
        view.current_page = 4
        if override is not None:
            view.set_class_attribute(override, True)
        await view.reload()

        assert view.current_page == 4, f"the reload moved the reader to page {view.current_page}"
        shown = [
            item.content
            for item in view.walk_children()
            if isinstance(item, discord.ui.TextDisplay) and item.content
        ]
        assert any("**21.**" in text for text in shown), f"page 5 is not on screen: {shown}"

    async def test_reload_unchanged_signature_short_circuits_rebuild(self):
        # rebuild_pages short-circuits on an unchanged entry signature, so a
        # reload() with no data change does not re-run the page build.
        view = LeaderboardLayoutView(interaction=_make_interaction(), entries=SAMPLE_ENTRIES)
        await view.on_load()
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        build_calls = {"n": 0}
        original_build = view._build_board_page

        async def _counting_build(page_idx):
            build_calls["n"] += 1
            return await original_build(page_idx)

        view._build_board_page = _counting_build

        await view.reload()

        # No signature change -> rebuild_pages short-circuits -> no rebuild.
        assert build_calls["n"] == 0

    async def test_force_rebuilds_despite_unchanged_signature(self):
        # force=True defeats the entry-signature short-circuit, so a filter or
        # a select-highlight change that does not touch the entry data still
        # rebuilds the pages (the public alternative to clearing the private
        # _entries_signature).
        view = LeaderboardLayoutView(interaction=_make_interaction(), entries=SAMPLE_ENTRIES)
        await view.on_load()  # establishes the signature + initial pages

        build_calls = {"n": 0}
        original_build = view._build_board_page

        async def _counting_build(page_idx):
            build_calls["n"] += 1
            return await original_build(page_idx)

        view._build_board_page = _counting_build

        await view.rebuild_pages()  # unchanged signature -> short-circuits
        assert build_calls["n"] == 0
        await view.rebuild_pages(force=True)  # forced -> rebuilds anyway
        assert build_calls["n"] == 1

    async def test_reload_force_rebuilds_despite_unchanged_signature(self):
        # reload(force=True) makes on_load's rebuild_pages rebuild even when
        # the data is unchanged -- the public path the persistent out-of-band
        # refresh actually calls (vs poking the private _entries_signature).
        view = LeaderboardLayoutView(interaction=_make_interaction(), entries=SAMPLE_ENTRIES)
        await view.on_load()
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        view._check_placement = lambda: None

        build_calls = {"n": 0}
        original_build = view._build_board_page

        async def _counting_build(page_idx):
            build_calls["n"] += 1
            return await original_build(page_idx)

        view._build_board_page = _counting_build

        await view.reload()  # unchanged signature -> short-circuits
        assert build_calls["n"] == 0
        await view.reload(force=True)  # forced -> rebuilds
        assert build_calls["n"] == 1

    async def test_a_forced_reload_queued_behind_a_running_one_still_rebuilds(self):
        """The running reload stamps the entry signature when its build
        finishes. A force applied by clearing that signature was erased by
        the stamp, so the queued forced reload short-circuited onto pages
        built before the data it was forced to show."""
        parked = asyncio.Event()
        release = asyncio.Event()

        class Board(LeaderboardLayoutView):
            label = "before"
            park = False

            def build_footer(self, page):
                return TextDisplay(f"footer={self.label}")

            async def _build_board_page(self, page_idx):
                pages = await super()._build_board_page(page_idx)
                if self.park:
                    # Built, not yet stamped: the window the queued reload lands in.
                    self.park = False
                    parked.set()
                    await release.wait()
                return pages

        view = Board(interaction=_make_interaction(), entries=SAMPLE_ENTRIES)
        await view.on_load()
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        # New entries, so the running reload rebuilds on its own and parks
        # between building and stamping the signature.
        view.park = True
        view._entries = [*SAMPLE_ENTRIES, (444, {"wins": 1, "games": 2})]
        running = asyncio.create_task(view.reload())
        await asyncio.wait_for(parked.wait(), timeout=2)

        view.label = "after"  # data outside the entries changed
        forced = asyncio.create_task(view.reload(force=True))
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(asyncio.gather(running, forced), timeout=2)

        texts = [i.content for i in view.walk_children() if isinstance(i, TextDisplay)]
        assert "footer=after" in texts

    async def test_a_notification_rebuild_waits_for_a_reload_already_fetching(self):
        """A reload read the entries and stalled; newer entries landed and
        were announced. The notification's rebuild ran beside the reload and
        finished first, then the stalled reload overwrote it with the older
        entries."""
        store = get_store()

        async def score(action, state):
            return {**state, "application": {**state["application"], "score": 2}}

        store._register_reducer("SCORE_CHANGED", score)
        data = {"wins": 1}
        gate = asyncio.Event()

        class Board(LeaderboardLayoutView):
            subscribed_actions = {"SCORE_CHANGED"}
            stall_next = False

            async def get_entries(self):
                snapshot = dict(data)
                if self.stall_next:
                    self.stall_next = False
                    await gate.wait()
                return [(111, snapshot)]

            def state_selector(self, state):
                return state["application"].get("score")

        view = Board(interaction=_make_interaction(), entries=[(111, {"wins": 1})])
        await view.send()

        view.stall_next = True
        reload = asyncio.create_task(view.reload(force=True))  # reads wins=1
        await asyncio.sleep(0)
        data["wins"] = 2
        await store.dispatch("SCORE_CHANGED", {})
        for _ in range(10):
            await asyncio.sleep(0)
        gate.set()
        await asyncio.wait_for(reload, timeout=2)
        await asyncio.wait_for(store._flush_notifications(), timeout=2)

        rows = [
            i.content
            for i in view.walk_children()
            if isinstance(i, TextDisplay) and "<@111>" in i.content
        ]
        assert "2W" in rows[0]

    async def test_a_notification_from_inside_the_boards_own_reload_rebuilds(self):
        """A dispatch the board makes during its own on_load notifies it
        inline, in the task already holding the reload turn. The rebuild runs
        inside that turn instead of raising for re-entering it."""
        store = get_store()

        async def stamp(action, state):
            return {**state, "application": {**state["application"], "stamped": True}}

        store._register_reducer("BOARD_STAMPED", stamp)
        rebuilds = []

        class Board(LeaderboardLayoutView):
            subscribed_actions = {"BOARD_STAMPED"}

            async def get_entries(self):
                if not self.state_store.state["application"].get("stamped"):
                    await self.dispatch("BOARD_STAMPED", {})
                return [(111, {"wins": 1})]

            async def rebuild_pages(self, *, force=False):
                rebuilds.append(force)
                await super().rebuild_pages(force=force)

            def state_selector(self, state):
                return state["application"].get("stamped")

        view = Board(interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await asyncio.wait_for(view.reload(), timeout=2)

        # The reload's rebuild, then the inline notification's inside it.
        assert len(rebuilds) == 2

    async def test_a_dispatch_from_a_task_inside_on_load_does_not_hang(self):
        """The dispatch notifies the board inline in the gathered task, not the
        one holding the turn, and the board's rebuild takes the turn. It waited
        on the load that was awaiting it, forever and without a log line."""
        store = get_store()

        async def ping(action, state):
            return {**state, "application": {**state["application"], "pinged": True}}

        store._register_reducer("BOARD_PINGED", ping)
        fetches = []

        class Board(LeaderboardLayoutView):
            subscribed_actions = {"BOARD_PINGED"}

            def get_entries(self):
                fetches.append(self._reload_task)
                return [(111, {"wins": 1})]

            async def on_load(self):
                if not fetches:
                    await asyncio.gather(self.dispatch("BOARD_PINGED", {}))
                await super().on_load()

            def state_selector(self, state):
                return state["application"].get("pinged")

        view = Board(interaction=_make_interaction())
        assert await asyncio.wait_for(view.load(), timeout=2) is True
        await asyncio.wait_for(view.task_manager.wait_tasks(view.id), timeout=2)

        # The load's own fetch, then the notification's rebuild once it released.
        assert len(fetches) == 2

    async def test_force_reaches_an_on_load_that_rebuilds_directly(self):
        """A subclass on_load that calls rebuild_pages itself, without
        chaining to the base on_load, still gets the forced rebuild."""
        build_calls = {"n": 0}

        class Board(LeaderboardLayoutView):
            async def on_load(self):
                await self.rebuild_pages()
                self._recompose_page_tree(rebuild_nav=True)

            async def _build_board_page(self, page_idx):
                build_calls["n"] += 1
                return await super()._build_board_page(page_idx)

        view = Board(interaction=_make_interaction(), entries=SAMPLE_ENTRIES)
        await view.on_load()
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        build_calls["n"] = 0

        await view.reload(force=True)
        assert build_calls["n"] == 1

    async def test_failed_build_retries_on_next_rebuild(self):
        """A raising hook leaves the entry signature unstamped, so the next
        rebuild retries instead of short-circuiting onto the stale pages."""
        data = [(1, {"wins": 1, "games": 1})]

        class FlakyBoard(LeaderboardLayoutView):
            boom = False

            def get_entries(self):
                return list(data)

            def build_header(self, page):
                if self.boom:
                    raise RuntimeError("transient hook failure")
                return None

        view = FlakyBoard(interaction=_make_interaction())
        await view.on_load()

        data.append((2, {"wins": 9, "games": 9}))
        view.boom = True
        with pytest.raises(RuntimeError):
            await view.rebuild_pages()

        view.boom = False
        await view.rebuild_pages()  # same data, no force -- must retry
        assert "<@2>" in _page_text(view)

    async def test_a_rebuild_that_waited_for_the_turn_skips_a_view_torn_down_meanwhile(self):
        """A notification can pass its checks in the instant a released turn
        has a waiter not yet running, then queue behind that waiter. The view
        exited while it waited, and the rebuild ran the board's hooks on it."""
        from helpers import until

        calls = []
        read = asyncio.Event()
        read.set()

        class Board(LeaderboardLayoutView):
            async def get_entries(self):
                calls.append("torn_down" if self._torn_down() else "live")
                await read.wait()
                return [(1, {"score": 1}), (2, {"score": 2})]

        view = Board(interaction=_make_interaction())
        await view.send()
        calls.clear()
        read.clear()
        release = asyncio.Event()

        async def holder():
            async with view._reload_turn("reload()"):
                await release.wait()
                # A notification whose first step lands before the waiter runs.
                asyncio.create_task(view._render_from_state())

        holding = asyncio.create_task(holder())
        await asyncio.sleep(0)
        waiting = asyncio.create_task(view.load())
        await asyncio.sleep(0)
        release.set()
        await until(lambda: calls)  # the load holds the turn, inside get_entries
        exiting = asyncio.create_task(view.exit())
        await until(view._torn_down)
        read.set()
        await asyncio.wait_for(asyncio.gather(holding, waiting, exiting), timeout=5)
        await asyncio.sleep(0.1)

        assert calls == ["live"]


# // ========================================( PersistentLeaderboardLayoutView )======================================== // #


class TestPersistentLeaderboardLayoutView:
    """MRO composition and persistent defaults."""

    def test_inherits_persistent_mixin(self):
        assert issubclass(PersistentLeaderboardLayoutView, _PersistentMixin)

    def test_inherits_leaderboard_layout_view(self):
        assert issubclass(PersistentLeaderboardLayoutView, LeaderboardLayoutView)

    def test_inherits_paginated_layout_view(self):
        assert issubclass(PersistentLeaderboardLayoutView, PaginatedLayoutView)

    def test_inherits_base_mixin(self):
        assert issubclass(PersistentLeaderboardLayoutView, _BaseLeaderboardMixin)

    def test_persistent_flag_is_true(self):
        assert PersistentLeaderboardLayoutView._persistent is True

    def test_default_owner_only_is_false(self):
        assert PersistentLeaderboardLayoutView.owner_only is False

    async def test_on_restore_renders_to_restore_components(self):
        # on_restore must reload() so reattach's placeholder tree is replaced
        # by a real render whose edit re-stores the components. rebuild_pages()
        # alone (the pre-fix behavior) ships no edit, so a restored panel would
        # drop clicks until the next state change.
        view = PersistentLeaderboardLayoutView(
            interaction=_make_interaction(),
            entries=SAMPLE_ENTRIES,
            persistence_key="board:restore-test",
        )
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        view._check_placement = lambda: None
        forget_screen(view)  # reattach state: no digest baseline yet

        await view.on_restore(MagicMock())

        view._message.edit.assert_awaited()  # the re-store edit shipped

    def test_default_exit_policy_is_disable(self):
        assert PersistentLeaderboardLayoutView.exit_policy == "disable"

    def test_requires_persistence_key(self):
        interaction = _make_interaction()
        with pytest.raises(ValueError, match="persistence_key"):
            PersistentLeaderboardLayoutView(interaction=interaction, entries=SAMPLE_ENTRIES)

    def test_constructs_with_persistence_key(self):
        interaction = _make_interaction()
        view = PersistentLeaderboardLayoutView(
            interaction=interaction,
            entries=SAMPLE_ENTRIES,
            persistence_key="leaderboard:test:200",
            title="Test Leaderboard",
        )
        assert view.get_entries() == SAMPLE_ENTRIES
        assert view.title == "Test Leaderboard"


# // ========================================( Split Format Hooks )======================================== // #


class TestFormatHooks:
    """Split-hook surface: format_rank, format_name, format_stats, format_accessory."""

    def _make_view(self, entries):
        return LeaderboardLayoutView(interaction=_make_interaction(), entries=entries)

    def test_default_format_rank_returns_gold_for_rank_one(self):
        view = self._make_view(SAMPLE_ENTRIES)
        assert view.format_rank(1) == "\U0001f947"

    def test_default_format_rank_returns_silver_for_rank_two(self):
        view = self._make_view(SAMPLE_ENTRIES)
        assert view.format_rank(2) == "\U0001f948"

    def test_default_format_rank_returns_bronze_for_rank_three(self):
        view = self._make_view(SAMPLE_ENTRIES)
        assert view.format_rank(3) == "\U0001f949"

    def test_default_format_rank_falls_back_to_bold_at_rank_four(self):
        view = self._make_view(SAMPLE_ENTRIES)
        assert view.format_rank(4) == "**4.**"

    def test_default_format_rank_bold_for_large_ranks(self):
        view = self._make_view(SAMPLE_ENTRIES)
        assert view.format_rank(42) == "**42.**"

    def test_default_format_name_returns_mention(self):
        view = self._make_view(SAMPLE_ENTRIES)
        assert view.format_name(111, {"wins": 1, "games": 1}) == "<@111>"

    def test_format_name_returns_display_name_verbatim(self):
        view = self._make_view(SAMPLE_ENTRIES)
        stats = {"wins": 1, "games": 1, "display_name": "Demo Player"}
        assert view.format_name(111, stats) == "Demo Player"

    def test_format_name_passes_markdown_through_verbatim(self):
        view = self._make_view(SAMPLE_ENTRIES)
        stats = {"wins": 1, "games": 1, "display_name": "**Bold Name**"}
        assert view.format_name(111, stats) == "**Bold Name**"

    def test_default_format_stats_returns_wins_games(self):
        view = self._make_view(SAMPLE_ENTRIES)
        assert view.format_stats(111, {"wins": 7, "games": 10}) == "7W / 10G"

    def test_default_format_accessory_returns_none(self):
        view = self._make_view(SAMPLE_ENTRIES)
        assert view.format_accessory(111, {"wins": 1, "games": 1}) is None

    def test_format_entry_composes_all_four_hooks(self):
        view = self._make_view(SAMPLE_ENTRIES)
        line = view.format_entry(1, 111, {"wins": 7, "games": 10})
        assert "\U0001f947" in line
        assert "<@111>" in line
        assert "7W / 10G" in line

    def test_format_entry_omits_accessory_when_none(self):
        view = self._make_view(SAMPLE_ENTRIES)
        line = view.format_entry(4, 111, {"wins": 7, "games": 10})
        assert not line.endswith(" ")
        assert line == "**4.** <@111> • 7W / 10G"

    def test_format_entry_appends_accessory_when_present(self):
        class FlaggedBoard(LeaderboardLayoutView):
            def format_accessory(self, user_id, stats):
                return "\U0001f525"

        view = FlaggedBoard(interaction=_make_interaction(), entries=SAMPLE_ENTRIES)
        line = view.format_entry(4, 111, {"wins": 7, "games": 10})
        assert line == "**4.** <@111> • 7W / 10G \U0001f525"

    def test_custom_format_rank_reaches_default_format_entry(self):
        """Overriding one hook propagates through the default composition."""

        class NumericBoard(LeaderboardLayoutView):
            def format_rank(self, rank):
                return f"#{rank}"

        view = NumericBoard(interaction=_make_interaction(), entries=SAMPLE_ENTRIES)
        line = view.format_entry(1, 111, {"wins": 7, "games": 10})
        assert line.startswith("#1 ")
        assert "\U0001f947" not in line

    def test_custom_format_stats_reaches_default_format_entry(self):
        class MmrBoard(LeaderboardLayoutView):
            def format_stats(self, user_id, stats):
                return f"{stats['mmr']} MMR"

        mmr_entries = [(111, {"mmr": 1500, "wins": 0, "games": 0})]
        view = MmrBoard(interaction=_make_interaction(), entries=mmr_entries)
        line = view.format_entry(1, 111, {"mmr": 1500, "wins": 0, "games": 0})
        assert "1500 MMR" in line

    def test_format_rank_default_inherited_by_battleship_style_subclass(self):
        """A subclass that overrides only format_stats still gets medal ranks."""

        class StatOnlyBoard(LeaderboardLayoutView):
            def format_stats(self, user_id, stats):
                return "CUSTOM"

        view = StatOnlyBoard(interaction=_make_interaction(), entries=SAMPLE_ENTRIES)
        line = view.format_entry(1, 111, {"wins": 0, "games": 0})
        assert line.startswith("\U0001f947 ")
        assert "CUSTOM" in line


# // ========================================( progress_bar Integration )======================================== // #


class TestProgressBarInEntry:
    """progress_bar().content embedded inside a format_stats override."""

    def test_progress_bar_content_renders_inline(self):
        from cascadeui import progress_bar

        class BarBoard(LeaderboardLayoutView):
            def format_stats(self, user_id, stats):
                bar = progress_bar(
                    stats["wins"], stats["games"] or 1, width=6, show_percent=True
                ).content
                return f"{stats['wins']}W / {stats['games']}G \u2022 {bar}"

        view = BarBoard(
            interaction=_make_interaction(),
            entries=[(111, {"wins": 3, "games": 6})],
        )
        line = view.format_entry(1, 111, {"wins": 3, "games": 6})
        assert "3W / 6G" in line
        assert "50%" in line


# // ========================================( entry_layout Validation )======================================== // #


class TestTextAttributeValidation:
    """A wrong shape was rendered as its repr, mangled every row, or crashed
    inside the render naming neither the attribute nor the fix."""

    @pytest.mark.parametrize(
        "name, value, message",
        [
            ("podium_emojis", "gold", "podium_emojis must map ranks"),
            ("podium_emojis", {"1": "gold"}, "podium_emojis must map ranks"),
            ("entry_separator", 7, "entry_separator must be a str"),
            # Rendered as the empty board's text, which Discord refuses as
            # anything but a string with a 400 naming nothing.
            ("leaderboard_empty_message", None, "leaderboard_empty_message must be a str"),
            ("leaderboard_empty_message", 5, "leaderboard_empty_message must be a str"),
            ("title", ["Top"], "title must be a str or None"),
            ("subtitle", 42, "subtitle must be a str or None"),
            # card() refused it at the first send, naming card.
            pytest.param(
                "card_color",
                "red",
                "_Board card_color must be a discord.Colour or an int",
                id="card_color-str",
            ),
        ],
    )
    def test_a_wrong_shape_is_refused_at_definition(self, name, value, message):
        with pytest.raises(TypeError, match=message):
            type("_Board", (LeaderboardLayoutView,), {name: value, "__module__": __name__})

    def test_a_card_color_out_of_range_is_refused_at_definition(self):
        with pytest.raises(
            ValueError, match="_Board card_color must be between 0x000000 and 0xFFFFFF"
        ):
            type(
                "_Board",
                (LeaderboardLayoutView,),
                {"card_color": 0x1000000, "__module__": __name__},
            )

    @pytest.mark.parametrize("value", [None, 0x3498DB, discord.Color.blue()])
    def test_a_card_color_the_card_takes_is_accepted(self, value):
        board = type(
            "_Board", (LeaderboardLayoutView,), {"card_color": value, "__module__": __name__}
        )
        assert board.card_color == value

    def test_set_class_attribute_refuses_a_wrong_card_color(self):
        view = LeaderboardLayoutView(entries=[])
        with pytest.raises(TypeError, match="card_color must be a discord.Colour or an int"):
            view.set_class_attribute("card_color", "red")

    @pytest.mark.parametrize("name", ["title", "subtitle"])
    def test_a_masthead_kwarg_of_the_wrong_shape_is_refused(self, name):
        with pytest.raises(TypeError, match=f"{name} must be a str or None"):
            LeaderboardLayoutView(**{name: ["Top"]})

    def test_an_empty_subtitle_still_skips_the_line(self):
        class _Board(LeaderboardLayoutView):
            subtitle = ""

        assert _Board.subtitle == ""


class TestEntryLayoutValidation:
    """entry_layout validation, and the component budget a page of rows is held to."""

    def test_default_entry_layout_is_lines(self):
        assert LeaderboardLayoutView.entry_layout == "lines"

    def test_explicit_lines_is_accepted(self):
        class LinesBoard(LeaderboardLayoutView):
            entry_layout = "lines"

        assert LinesBoard.entry_layout == "lines"

    def test_explicit_sections_is_accepted(self):
        class SectionsBoard(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = 5

        assert SectionsBoard.entry_layout == "sections"

    def test_typo_entry_layout_rejected_at_class_definition(self):
        """Invalid enum string fails at class-definition time via __init_subclass__."""
        with pytest.raises(ValueError, match="entry_layout"):

            class TypoBoard(LeaderboardLayoutView):
                entry_layout = "section"  # missing trailing 's'

    async def test_sections_takes_more_than_five_rows_when_they_fit(self):
        """A class-definition cap of five refused boards that render: eight
        section rows and the default frame fit the budget with a bot bound."""

        class Eight(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = 8

        entries = [(1000 + i, {"score": 1}) for i in range(10)]
        view = Eight(entries=entries, user_id=1, guild_id=2, bot=stub_client())
        await view.on_load()

        assert len(view.pages) == 2
        assert view.total_components <= MAX_MESSAGE_COMPONENTS

    @pytest.mark.parametrize("route", ["class", "instance"])
    async def test_a_section_page_over_the_budget_is_refused_when_it_builds(self, route):
        """Every route to ten section rows a page meets one check, made where
        the board knows whether a client is bound."""
        attrs = {"entry_layout": "sections", "leaderboard_top_n": 20}
        if route == "class":
            attrs["leaderboard_per_page"] = 10
        board = type("OverBudgetBoard", (LeaderboardLayoutView,), attrs)
        entries = [(1000 + i, {"score": 1}) for i in range(20)]
        view = board(entries=entries, user_id=1, guild_id=2, bot=stub_client())
        if route == "instance":
            view.set_class_attribute("leaderboard_per_page", 10)

        with pytest.raises(ValueError, match="composes 10 entries per page"):
            await view.on_load()

    async def test_an_over_budget_board_ranking_every_entry_says_how_to_rank_fewer(self):
        """With no ``leaderboard_top_n`` the advice cannot name a value to lower."""

        class EveryEntry(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_top_n = None
            leaderboard_per_page = None

        entries = [(1000 + i, {"score": 1}) for i in range(12)]
        view = EveryEntry(entries=entries, user_id=1, guild_id=2, bot=stub_client())
        with pytest.raises(ValueError, match="set leaderboard_top_n to rank fewer") as caught:
            await view.on_load()

        assert "currently None" not in str(caught.value)

    async def test_an_over_budget_board_with_one_fix_offers_it_alone(self):
        """A page past the budget whose only trim is fewer rows per page read
        "Fix: , or lower leaderboard_per_page"."""

        class Wide(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_top_n = None
            leaderboard_per_page = 40

        entries = [(1000 + i, {"score": 1}) for i in range(90)]
        view = Wide(entries=entries, user_id=1, guild_id=2)
        with pytest.raises(ValueError) as caught:
            await view.on_load()

        assert "  Fix: lower leaderboard_per_page (currently 40)" in str(caught.value)

    async def test_a_setting_on_a_full_board_is_left_to_its_render(self):
        """A board's pages are rebuilt from its entries at every load, so the
        pages a set-time check would read are not the next render's: here the
        entries shrink, and the Exit fits."""
        from cascadeui.components.base import StatefulButton

        class Board(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = None
            leaderboard_top_n = None
            rows = 9

            async def get_entries(self):
                return [(1000 + i, {"score": i}) for i in range(self.rows)]

        view = Board(user_id=1, guild_id=2, bot=stub_client())
        await view.on_load()
        assert view.total_components == 40

        view.set_class_attribute("auto_exit_button", True)
        view.rows = 3
        await view.on_load()

        exits = [
            b for b in view.walk_children() if isinstance(b, StatefulButton) and b.label == "Exit"
        ]
        assert len(exits) == 1

    async def test_sections_over_budget_names_the_leaderboard_attributes(self):
        """A board that overflows reports it in leaderboard terms.

        ``leaderboard_per_page=None`` collapses the board onto one page of
        ``leaderboard_top_n``. The layout error the tree raises names
        components and suggests folding text nodes, advice that does not
        apply to a board whose size is set by how many entries a page carries.
        """
        entries = [(1000 + i, {"score": 1}) for i in range(10)]

        class OverBudget(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = None
            leaderboard_top_n = 10

        view = OverBudget(entries=entries, user_id=1, guild_id=2, bot=stub_client())
        with pytest.raises(ValueError, match="leaderboard_per_page") as caught:
            await view.on_load()
        # A None per_page has nothing to lower; the advice has to name the
        # action that reaches a paged board from an unpaged one.
        assert "lower leaderboard_per_page" not in str(caught.value)
        assert "set leaderboard_per_page" in str(caught.value)
        # One page holds every ranked entry, so top_n sets that page's rows.
        assert "lower leaderboard_top_n (currently 10)" in str(caught.value)

    async def test_a_paged_board_is_not_told_to_lower_top_n(self):
        """With more pages than one, lowering leaderboard_top_n shortens only
        the last page, so the advice sent the reader to a knob that changes
        nothing on the page that overflowed. The message also gives the rows'
        share and names the rest of the page, where a header card's
        components go."""
        entries = [(1000 + i, {"score": 1}) for i in range(25)]

        class OverBudget(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = 9
            leaderboard_top_n = 25

        view = OverBudget(entries=entries, user_id=1, guild_id=2, bot=stub_client())
        with pytest.raises(ValueError, match="entries per page") as caught:
            await view.on_load()
        message = str(caught.value)
        assert "leaderboard_top_n" not in message
        assert "4 component(s) per row, 36 in all" in message
        assert "build_header" in message and "trim build_header / build_footer" in message

    async def test_rows_past_the_budget_alone_are_not_told_to_trim_the_frame(self):
        entries = [(1000 + i, {"score": 1}) for i in range(11)]

        class OverBudget(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = None
            leaderboard_top_n = 11

        view = OverBudget(entries=entries, user_id=1, guild_id=2, bot=stub_client())
        with pytest.raises(ValueError, match="44 in all") as caught:
            await view.on_load()
        assert "trim build_header" not in str(caught.value)

    async def test_a_board_whose_avatars_do_not_resolve_is_not_priced_as_sections(self):
        """A bound client lets an avatar resolve; it does not guarantee one did.

        A ``get_avatar_url`` override returning nothing degrades every row
        to a stacked text node costing one component, with the client still
        bound. Pricing those rows at four blames them for a page whose
        weight is in its frame, and points at two knobs that would not help.
        """

        class BlankAvatars(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = None
            leaderboard_top_n = 30

            async def get_entries(self):
                return [(1000 + i, {"score": 1}) for i in range(30)]

            def format_entry(self, rank, user_id, stats):
                return f"{rank}. {user_id}"

            def get_avatar_url(self, user_id, stats):
                return "   "

            def build_header(self, page):
                return [TextDisplay(f"h{i}") for i in range(11)]

        view = BlankAvatars(user_id=1, guild_id=2, bot=stub_client())
        with pytest.raises(ValueError) as caught:
            await view.on_load()
        message = str(caught.value)

        assert "1 component(s) per row" in message
        # The two clauses that only make sense for a real Section row.
        assert "resolves an avatar into a thumbnail" not in message
        assert "entry_layout='lines'" not in message

    async def test_the_budget_message_reaches_the_automatic_rebuild_path(self):
        """A board grows through state changes, not only through on_load.

        ``on_state_changed`` rebuilds via ``_update_page``, which the
        leaderboard does not override, so wrapping the ``on_load`` call
        site alone left the more common path reporting the overflow in the
        vocabulary of a hand-composed view.
        """

        class Growing(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = None
            leaderboard_top_n = 20
            count = 5

            def get_entries(self):
                return [(1000 + i, {"score": i}) for i in range(self.count)]

        view = Growing(user_id=1, guild_id=2, bot=stub_client())
        await view.on_load()
        view.count = 20

        with pytest.raises(ValueError, match="leaderboard_per_page"):
            await view.on_state_changed(view.state_store.state)

    async def test_frame_over_budget_names_the_page_frame_hooks(self):
        """When the entries are a minority of the overflow, the message
        points at build_header/build_footer/build_extra_items instead of
        the rows -- the sibling branch of the "rows" message above, reached
        only when rows_cost <= half the component budget."""
        from discord.ui import TextDisplay

        class FrameHeavy(LeaderboardLayoutView):
            entry_layout = "lines"
            leaderboard_per_page = None
            leaderboard_top_n = 5

            def build_header(self, page):
                return [TextDisplay(f"x{i}") for i in range(40)]

        entries = [(1000 + i, {"score": 1}) for i in range(5)]
        view = FrameHeavy(entries=entries, user_id=1, guild_id=2)

        with pytest.raises(ValueError, match="rest is page frame") as exc_info:
            await view.on_load()
        # Discriminates against the "rows" branch's message, which never
        # mentions the frame hooks and instead opens with "composes N
        # entries per page in entry_layout=..." -- both branches' Fix lines
        # mention leaderboard_per_page, so that phrase alone cannot tell
        # the branches apart.
        assert "entries per page in entry_layout=" not in str(exc_info.value)

    async def test_sections_at_the_budget_renders(self):
        """Nine section rows land exactly on the cap, so nine still ships.

        A row costs four components and the single-page frame four more: (40 - 4) // 4.
        """
        at_budget = 9
        entries = [(1000 + i, {"score": 1}) for i in range(at_budget)]

        class AtBudget(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = None
            leaderboard_top_n = at_budget

        view = AtBudget(entries=entries, user_id=1, guild_id=2, bot=stub_client())
        await view.on_load()

        assert view.total_components == MAX_MESSAGE_COMPONENTS

    async def test_sections_without_a_client_is_not_refused(self):
        """An unbound board costs one component per row, so it is not over budget.

        The budget depends on whether a client is bound, which no
        class-definition check can see. A guard placed there would refuse
        this board, which renders.
        """
        entries = [(1000 + i, {"score": 1}) for i in range(20)]

        class Unbound(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = None
            leaderboard_top_n = 20

        view = Unbound(entries=entries, user_id=1, guild_id=2)
        await view.on_load()

        assert view.total_components <= MAX_MESSAGE_COMPONENTS

    def test_lines_mode_allows_larger_per_page(self):
        """The cap is a sections-only concern; lines mode is unconstrained."""

        class WideLinesBoard(LeaderboardLayoutView):
            entry_layout = "lines"
            leaderboard_per_page = 20

        assert WideLinesBoard.leaderboard_per_page == 20


# // ========================================( Section Render Mode )======================================== // #


class TestSectionRender:
    """entry_layout = 'sections' renders Section+Thumbnail components."""

    async def test_sections_render_section_instances_with_avatars(self):
        """Each entry becomes a Section with Thumbnail when avatars resolve."""

        class AvatarBoard(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = 5

            async def get_avatar_url(self, user_id, stats):
                return f"https://example.test/{user_id}.png"

        view = await _make_view(cls=AvatarBoard, entries=SAMPLE_ENTRIES)
        container = [c for c in view.pages[0] if isinstance(c, Container)][0]
        sections = [c for c in container.walk_children() if isinstance(c, Section)]
        assert len(sections) == len(SAMPLE_ENTRIES)

    async def test_sections_primary_and_secondary_content(self):
        """Default format_primary shows rank+name; format_secondary shows stats."""

        class AvatarBoard(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = 5

            async def get_avatar_url(self, user_id, stats):
                return f"https://example.test/{user_id}.png"

        view = await _make_view(cls=AvatarBoard, entries=SAMPLE_ENTRIES)
        container = [c for c in view.pages[0] if isinstance(c, Container)][0]
        sections = [c for c in container.walk_children() if isinstance(c, Section)]
        first = sections[0]
        texts = [t for t in first.walk_children() if isinstance(t, TextDisplay)]
        body = " ".join(t.content for t in texts)
        assert "<@111>" in body
        assert "10W / 15G" in body

    async def test_no_avatar_falls_back_to_stacked_textdisplay(self):
        """Default get_avatar_url returns None: no Section, stacked text instead."""

        class SectionsBoard(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = 5

        view = await _make_view(cls=SectionsBoard, entries=SAMPLE_ENTRIES)
        container = [c for c in view.pages[0] if isinstance(c, Container)][0]
        sections = [c for c in container.walk_children() if isinstance(c, Section)]
        thumbnails = [c for c in container.walk_children() if isinstance(c, Thumbnail)]
        assert sections == []
        assert thumbnails == []
        # Entry content still lands in stacked TextDisplay form.
        joined = " ".join(
            t.content for t in container.walk_children() if isinstance(t, TextDisplay)
        )
        assert "<@111>" in joined
        assert "10W / 15G" in joined

    async def test_get_avatar_url_attaches_thumbnail(self):
        """Returning a URL attaches a Thumbnail accessory to the section."""

        class AvatarBoard(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = 5

            async def get_avatar_url(self, user_id, stats):
                return f"https://example.test/avatar/{user_id}.png"

        view = await _make_view(cls=AvatarBoard, entries=SAMPLE_ENTRIES)
        container = [c for c in view.pages[0] if isinstance(c, Container)][0]
        thumbnails = [c for c in container.walk_children() if isinstance(c, Thumbnail)]
        assert len(thumbnails) == len(SAMPLE_ENTRIES)

    async def test_get_avatar_url_partial_returns_mixed(self):
        """Returning URL for some entries and None for others produces a mixed page."""

        class MixedBoard(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = 5

            async def get_avatar_url(self, user_id, stats):
                return f"https://example.test/{user_id}.png" if user_id == 111 else None

        view = await _make_view(cls=MixedBoard, entries=SAMPLE_ENTRIES)
        container = [c for c in view.pages[0] if isinstance(c, Container)][0]
        thumbnails = [c for c in container.walk_children() if isinstance(c, Thumbnail)]
        assert len(thumbnails) == 1

    async def test_format_primary_override(self):
        """Overriding format_primary changes the section's top line."""

        class CustomPrimary(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = 5

            def format_primary(self, rank, user_id, stats):
                return f"ENTRY #{rank}"

            async def get_avatar_url(self, user_id, stats):
                return f"https://example.test/{user_id}.png"

        view = await _make_view(cls=CustomPrimary, entries=SAMPLE_ENTRIES)
        container = [c for c in view.pages[0] if isinstance(c, Container)][0]
        sections = [c for c in container.walk_children() if isinstance(c, Section)]
        first_texts = [t for t in sections[0].walk_children() if isinstance(t, TextDisplay)]
        assert any("ENTRY #1" in t.content for t in first_texts)

    async def test_format_secondary_override(self):
        """Overriding format_secondary changes the section's bottom line."""

        class CustomSecondary(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = 5

            def format_secondary(self, rank, user_id, stats):
                return f"subtitle-{user_id}"

            async def get_avatar_url(self, user_id, stats):
                return f"https://example.test/{user_id}.png"

        view = await _make_view(cls=CustomSecondary, entries=SAMPLE_ENTRIES)
        container = [c for c in view.pages[0] if isinstance(c, Container)][0]
        sections = [c for c in container.walk_children() if isinstance(c, Section)]
        first_texts = [t for t in sections[0].walk_children() if isinstance(t, TextDisplay)]
        assert any("subtitle-111" in t.content for t in first_texts)

    async def test_sections_mode_pagination(self):
        """Sections mode still paginates when entries exceed per_page."""

        class PagedSections(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_top_n = 6
            leaderboard_per_page = 3

            async def get_avatar_url(self, user_id, stats):
                return f"https://example.test/{user_id}.png"

        entries = [(i, {"wins": 100 - i, "games": 100}) for i in range(6)]
        view = await _make_view(cls=PagedSections, entries=entries)
        await _every_page(view)
        assert len(view.pages) == 2

        for page_idx in (0, 1):
            container = [c for c in view.pages[page_idx] if isinstance(c, Container)][0]
            sections = [c for c in container.walk_children() if isinstance(c, Section)]
            assert len(sections) == 3


# // ========================================( Tier 1 Modularity Attributes )======================================== // #


class TestPodiumEmojis:
    """podium_emojis class attribute drives format_rank without method override."""

    async def test_default_emojis_for_top_three(self):
        view = await _make_view(entries=SAMPLE_ENTRIES)
        assert view.format_rank(1) == "\U0001f947"
        assert view.format_rank(2) == "\U0001f948"
        assert view.format_rank(3) == "\U0001f949"

    async def test_default_fallback_for_lower_ranks(self):
        view = await _make_view(entries=SAMPLE_ENTRIES)
        assert view.format_rank(4) == "**4.**"
        assert view.format_rank(99) == "**99.**"

    async def test_subclass_override_changes_podium(self):
        class TrophyBoard(LeaderboardLayoutView):
            podium_emojis = {1: "\U0001f3c6", 2: "⭐", 3: "✨"}

        view = await _make_view(cls=TrophyBoard, entries=SAMPLE_ENTRIES)
        assert view.format_rank(1) == "\U0001f3c6"
        assert view.format_rank(2) == "⭐"
        assert view.format_rank(3) == "✨"
        # Lower ranks still fall through to the bold-number default
        assert view.format_rank(4) == "**4.**"

    async def test_subclass_can_extend_podium_to_more_ranks(self):
        class TopFive(LeaderboardLayoutView):
            podium_emojis = {1: "\U0001f947", 2: "\U0001f948", 3: "\U0001f949", 4: "4️⃣", 5: "5️⃣"}

        view = await _make_view(cls=TopFive, entries=SAMPLE_ENTRIES)
        assert view.format_rank(4) == "4️⃣"
        assert view.format_rank(5) == "5️⃣"
        assert view.format_rank(6) == "**6.**"


class TestEntrySeparator:
    """entry_separator class attribute drives format_entry without method override."""

    async def test_default_separator_is_a_bullet(self):
        view = await _make_view(entries=SAMPLE_ENTRIES)
        line = view.format_entry(1, 111, {"wins": 10, "games": 15})
        assert " • " in line

    async def test_subclass_override_changes_separator(self):
        class PipeBoard(LeaderboardLayoutView):
            entry_separator = " | "

        view = await _make_view(cls=PipeBoard, entries=SAMPLE_ENTRIES)
        line = view.format_entry(1, 111, {"wins": 10, "games": 15})
        assert " | " in line
        assert " -- " not in line


class TestCardColor:
    """card_color class attribute changes the rankings card's accent."""

    async def test_default_card_color_is_none(self):
        view = await _make_view(entries=SAMPLE_ENTRIES)
        # Default falls through to the theme accent (None at the call site).
        assert view.card_color is None

    async def test_subclass_override_sets_card_color(self):
        red = discord.Color.red()

        class RedBoard(LeaderboardLayoutView):
            card_color = red

        view = await _make_view(cls=RedBoard, entries=SAMPLE_ENTRIES)
        # The rankings card on each page has the override accent.
        for page in view.pages:
            container = [c for c in page if isinstance(c, Container)][-1]
            assert container.accent_colour == red


class TestFooterInsideCard:
    """build_footer content folds INTO the rankings card as trailing children,
    always, so the footer stays attached to the entries it annotates instead
    of floating between the card and the nav row. Decoupled from
    nav_inside_container: the fold happens in both layouts.
    """

    def _footer_in_card(self, page0, needle):
        # True when a TextDisplay carrying `needle` rides inside a Container,
        # false when it sits as a top-level sibling.
        sibling = any(
            isinstance(c, TextDisplay) and needle in getattr(c, "content", "") for c in page0
        )
        in_card = any(
            isinstance(c, Container)
            and any(
                isinstance(ch, TextDisplay) and needle in getattr(ch, "content", "")
                for ch in c.walk_children()
            )
            for c in page0
        )
        return in_card and not sibling

    async def test_footer_folds_into_card_under_nav_inside_container(self):
        class FooterBoard(LeaderboardLayoutView):
            nav_inside_container = True

            def build_footer(self, page):
                return TextDisplay("-# data source: live")

        view = await _make_view(cls=FooterBoard, entries=SAMPLE_ENTRIES)
        assert self._footer_in_card(view.pages[0], "data source")

    async def test_footer_folds_into_card_in_default_layout(self):
        """The fold applies in the default layout too, not just under nav_inside_container."""

        class FooterBoard(LeaderboardLayoutView):
            def build_footer(self, page):
                return TextDisplay("-# data source: live")

        view = await _make_view(cls=FooterBoard, entries=SAMPLE_ENTRIES)
        assert self._footer_in_card(view.pages[0], "data source")

    async def test_container_footer_renders_as_standalone_card(self):
        """A Container return renders as its own card below the rankings, not
        folded inside."""
        from cascadeui.components.patterns.v2 import card

        class CardFooter(LeaderboardLayoutView):
            def build_footer(self, page):
                return card(TextDisplay("-# standalone footer"))

        view = await _make_view(cls=CardFooter, entries=SAMPLE_ENTRIES)
        page0 = view.pages[0]
        footer_card, rankings_card = page0[-1], page0[-2]
        # The Container footer is its own top-level card below the rankings...
        assert isinstance(footer_card, Container)
        assert any(
            isinstance(ch, TextDisplay) and "standalone footer" in getattr(ch, "content", "")
            for ch in footer_card.walk_children()
        )
        # ...not nested inside the rankings card.
        assert not any(
            isinstance(ch, TextDisplay) and "standalone footer" in getattr(ch, "content", "")
            for ch in rankings_card.walk_children()
        )


class TestThemeAccentSeam:
    """The page build inherits the view's theme, whichever caller runs it."""

    async def test_rankings_card_inherits_view_theme_accent(self):
        """A themed board renders a themed rankings card with no
        ``card_color`` override -- the page build establishes the theme
        context itself, so ``rebuild_pages`` callers (``on_state_changed``,
        ``reload``) are covered the same as ``on_load``.
        """
        from cascadeui.theming.core import Theme

        gold = Theme("gold", {"accent_colour": discord.Color.gold()})

        class ThemedBoard(LeaderboardLayoutView):
            theme = gold

        view = await _make_view(cls=ThemedBoard, entries=SAMPLE_ENTRIES)
        rankings = [c for c in view.pages[0] if isinstance(c, Container)][-1]
        assert rankings.accent_colour == discord.Color.gold()

    async def test_explicit_card_color_still_wins(self):
        from cascadeui.theming.core import Theme

        gold = Theme("gold", {"accent_colour": discord.Color.gold()})

        class PinnedBoard(LeaderboardLayoutView):
            theme = gold
            card_color = discord.Color.dark_red()

        view = await _make_view(cls=PinnedBoard, entries=SAMPLE_ENTRIES)
        rankings = [c for c in view.pages[0] if isinstance(c, Container)][-1]
        assert rankings.accent_colour == discord.Color.dark_red()


class TestShowTitleDivider:
    """show_title_divider class attribute toggles the divider below the title."""

    async def test_default_renders_divider(self):
        view = await _make_view(entries=SAMPLE_ENTRIES)
        # First child of the rankings card is the title TextDisplay; the
        # second is the divider when show_title_divider is True.
        container = [c for c in view.pages[0] if isinstance(c, Container)][-1]
        children = list(container.walk_children())
        # children[0] is title, children[1] should be a Separator (divider).
        assert isinstance(children[0], TextDisplay)
        # Divider returns a Separator-like component
        from discord.ui import Separator

        assert isinstance(children[1], Separator)

    async def test_subclass_can_disable_divider(self):
        class DenseBoard(LeaderboardLayoutView):
            show_title_divider = False

        view = await _make_view(cls=DenseBoard, entries=SAMPLE_ENTRIES)
        container = [c for c in view.pages[0] if isinstance(c, Container)][-1]
        children = list(container.walk_children())
        # children[0] is title; with divider disabled, children[1] is whatever
        # comes next in the build (gap or first content row), not a Separator.
        from discord.ui import Separator

        assert isinstance(children[0], TextDisplay)
        assert not isinstance(children[1], Separator)


class TestEmptySecondaryDoesNotFailThePage:
    """``format_secondary`` returning "" must shorten one row, not break the page.

    The hook is typed ``-> str`` with no non-empty requirement, and the
    condition is data-triggered: a board renders for nine players and fails
    when a tenth arrives whose optional fields all happen to be absent.
    Discord rejects an empty text display and fails the whole message, so
    that one row would take every other component down with it.
    """

    @staticmethod
    def _entries(n=3):
        return [(700000000000000000 + i, {"wins": i, "games": i * 2}) for i in range(n)]

    def _build(self, cls):
        return cls(interaction=_make_interaction(), entries=self._entries(), title="Board")

    async def test_section_row_drops_the_empty_half(self):
        from cascadeui.views._placement import validate_placement

        class Board(LeaderboardLayoutView):
            entry_layout = "sections"

            def format_secondary(self, rank, user_id, stats):
                # Every optional chip absent for one entry.
                return "" if rank == 2 else f"{stats['wins']}W"

            async def get_avatar_url(self, user_id, stats):
                return "https://cdn.example/a.png"

        view = self._build(Board)
        await view.on_load()

        # Assert the shape directly, not just that the validator is quiet:
        # the row must carry no empty child at all.
        blanks = [c for c in view.walk_children() if isinstance(c, TextDisplay) and c.content == ""]
        assert blanks == []
        validate_placement(view)

    async def test_stacked_fallback_drops_the_empty_half(self):
        """The no-avatar path stacks the two halves; an empty one is skipped
        rather than joined into a dangling newline.
        """
        from cascadeui.views._placement import validate_placement

        class Board(LeaderboardLayoutView):
            entry_layout = "sections"

            def format_secondary(self, rank, user_id, stats):
                return ""

            async def get_avatar_url(self, user_id, stats):
                return None

        view = self._build(Board)
        await view.on_load()

        validate_placement(view)
        stacked = [c for c in view.walk_children() if isinstance(c, TextDisplay)]
        assert all(not c.content.endswith("\n") for c in stacked)


class TestEmptyBoardKeepsItsMasthead:
    """An empty board carries the same identity a populated one does.

    The empty-state short-circuit returned before the masthead composed, so
    a board with a banner rendered it while it had entries and dropped it
    while it had none. The masthead composes at the page seam rather than
    inside the default hook, so an override inherits it.
    """

    BANNER = "https://example.invalid/banner.png"

    @staticmethod
    def _card_children(view):
        """The children of the empty page's one card, where the masthead sits."""
        cards = [c for c in view.pages[0] if isinstance(c, Container)]
        assert len(cards) == 1, view.pages[0]
        return list(cards[0].children)

    async def test_banner_renders_on_an_empty_board(self):
        class Board(LeaderboardLayoutView):
            banner = TestEmptyBoardKeepsItsMasthead.BANNER
            title = "Season Standings"

        view = await _make_view(cls=Board)
        children = self._card_children(view)
        assert isinstance(children[0], MediaGallery), "empty board dropped its banner"
        assert children[0].items[0].media.url == self.BANNER

    async def test_title_heading_renders_on_an_empty_board(self):
        class Board(LeaderboardLayoutView):
            title = "Season Standings"

        view = await _make_view(cls=Board)
        headings = [c.content for c in self._card_children(view) if isinstance(c, TextDisplay)]
        assert headings[0] == "## Season Standings"

    async def test_an_override_inherits_the_masthead(self):
        """The point of composing outside the hook: a replaced body keeps it."""
        from cascadeui.components.patterns.v2 import card

        class Board(LeaderboardLayoutView):
            banner = TestEmptyBoardKeepsItsMasthead.BANNER
            title = "Season Standings"

            def on_leaderboard_empty(self):
                return [card(TextDisplay("Play your first match!"))]

        view = await _make_view(cls=Board)
        children = self._card_children(view)
        assert isinstance(children[0], MediaGallery)
        assert children[-1].content == "Play your first match!"

    async def test_build_title_empty_list_opts_out(self):
        """The existing per-page opt-out governs the empty page too."""

        class Board(LeaderboardLayoutView):
            banner = TestEmptyBoardKeepsItsMasthead.BANNER
            title = "Season Standings"

            def build_title(self, page):
                return []

        view = await _make_view(cls=Board)
        page = view.pages[0]
        assert not [c for c in page if isinstance(c, MediaGallery)]
        assert not [c for c in page if isinstance(c, Separator)]

    async def test_ranked_entries_clears_when_the_board_empties(self):
        """A populated build leaves a slice behind; the empty build must not
        hand it to build_title or build_header as if it were current."""
        rows = [(1, {"wins": 3, "games": 4})]

        class Board(LeaderboardLayoutView):
            def get_entries(self):
                return rows

        view = await _make_view(cls=Board)
        assert view.ranked_entries

        rows.clear()
        await view.rebuild_pages(force=True)
        assert view.ranked_entries == []

    async def test_a_bare_component_return_still_renders(self):
        """The hook's return accepts the non-list shapes every page value
        accepts (a bare component wraps, same as _resolve_page)."""
        from cascadeui.components.patterns.v2 import card

        class Board(LeaderboardLayoutView):
            banner = TestEmptyBoardKeepsItsMasthead.BANNER

            def on_leaderboard_empty(self):
                return card(TextDisplay("bare, not a list"))

        view = await _make_view(cls=Board)
        children = self._card_children(view)
        assert isinstance(children[0], MediaGallery)
        assert children[-1].content == "bare, not a list"

    async def test_empty_page_composes_a_valid_tree(self):
        """The masthead moves into the empty-state card, so the composed tree
        must clear the placement validator's Container rules."""
        from cascadeui.views._placement import validate_placement

        class Board(LeaderboardLayoutView):
            banner = TestEmptyBoardKeepsItsMasthead.BANNER
            title = "Season Standings"

        view = Board(interaction=_make_interaction())
        await view.on_load()
        validate_placement(view)


class TestEmptyBoardMatchesAPopulatedOne:
    """An empty board lays out the way a board with entries does.

    The empty page put the masthead and frames at its top level above a
    separate empty-state card, so a board changed shape on its first entry,
    and the default card ignored ``card_color``. It now composes one card,
    as a page with entries does.
    """

    @staticmethod
    def _describe(item):
        if isinstance(item, TextDisplay):
            return ("text", item.content)
        if isinstance(item, Container):
            return ("card",)
        return (type(item).__name__,)

    async def test_the_default_empty_card_matches_the_rankings_card(self):
        empty = LeaderboardLayoutView(interaction=_make_interaction(), entries=[])
        await empty.on_load()
        full = LeaderboardLayoutView(interaction=_make_interaction(), entries=SAMPLE_ENTRIES)
        await full.on_load()

        (empty_card,) = empty.pages[0]
        (rankings,) = full.pages[0]
        described = [self._describe(c) for c in empty_card.children]
        assert described == [
            ("text", "## Leaderboard"),
            ("Separator",),
            ("text", "No entries recorded yet."),
        ]
        assert [self._describe(c) for c in rankings.children][:2] == described[:2]
        assert empty_card.accent_color == rankings.accent_color
        assert empty_card._cascadeui_theme_accent and rankings._cascadeui_theme_accent

    async def test_the_default_empty_card_takes_card_color(self):
        class Gold(LeaderboardLayoutView):
            card_color = discord.Color.gold()

        view = await _make_view(cls=Gold)
        (empty_card,) = view.pages[0]
        assert empty_card.accent_color == discord.Color.gold()
        assert not empty_card._cascadeui_theme_accent

    async def test_a_returned_card_keeps_its_own_accent(self):
        """Read after the render seam re-resolves themed cards: a copy that
        lost the source's explicit color would be re-themed there."""
        from cascadeui.components.patterns.v2 import card

        class Red(LeaderboardLayoutView):
            card_color = discord.Color.gold()

            def on_leaderboard_empty(self):
                return [card("Play your first match!", color=discord.Color.red())]

        view = Red(interaction=_make_interaction(), entries=[])
        await view.on_load()
        view._apply_theme_defaults()

        (empty_card,) = [c for c in view.children if isinstance(c, Container)]
        assert empty_card.accent_color == discord.Color.red()
        assert empty_card.children[0].content == "## Leaderboard"
        assert empty_card.children[-1].content == "Play your first match!"

    async def test_a_spoiler_card_leaves_the_title_outside_it(self):
        """The title went inside the spoiler, hidden until the card was revealed."""
        from cascadeui.components.patterns.v2 import card

        class Hidden(LeaderboardLayoutView):
            def on_leaderboard_empty(self):
                return [card("Scores reveal on Friday.", spoiler=True)]

        view = await _make_view(cls=Hidden)

        page = view.pages[0]
        assert page[0].content == "## Leaderboard"
        (hidden,) = [c for c in page if isinstance(c, Container)]
        assert hidden.spoiler is True
        assert [c.content for c in hidden.children] == ["Scores reveal on Friday."]

    async def test_a_card_returned_on_every_build_is_copied_not_changed(self):
        """An override that hands back one stored card gets one masthead per
        page, however many times the board rebuilds."""
        from cascadeui.components.patterns.v2 import card

        shared = card("cached body")

        class Cached(LeaderboardLayoutView):
            def on_leaderboard_empty(self):
                return [shared]

        view = await _make_view(cls=Cached)
        await view.rebuild_pages(force=True)
        await view.rebuild_pages(force=True)

        assert [c.content for c in shared.children] == ["cached body"]
        (empty_card,) = view.pages[0]
        assert empty_card is not shared
        headings = [
            c
            for c in empty_card.children
            if isinstance(c, TextDisplay) and c.content == "## Leaderboard"
        ]
        assert len(headings) == 1

    async def test_a_container_subclass_ships_as_returned(self):
        """A copy into a plain card dropped the subclass's interaction_check,
        so a host-only button inside a gated card opened to everyone."""

        class HostOnly(Container):
            async def interaction_check(self, interaction):
                return False

        gated = HostOnly(TextDisplay("Nobody has played yet."))
        start = discord.ui.Button(label="Start", custom_id="start")
        gated.add_item(discord.ui.ActionRow(start))

        class Gated(LeaderboardLayoutView):
            def on_leaderboard_empty(self):
                return [gated]

        view = await _make_view(cls=Gated)

        assert gated in view.pages[0], "the subclass was copied into a plain card"
        assert await start._run_checks(_make_interaction()) is False

    async def test_a_returned_cards_id_carries_to_the_copy(self):
        from cascadeui.components.patterns.v2 import card

        class WithId(LeaderboardLayoutView):
            def on_leaderboard_empty(self):
                return [card("empty", id=42)]

        view = await _make_view(cls=WithId)

        (empty_card,) = view.pages[0]
        assert empty_card.id == 42

    async def test_a_theme_managed_card_still_follows_the_theme(self):
        """The copy keeps the theme marker, so a theme set after the build
        reaches the empty card at the next render."""
        from cascadeui.theming.core import Theme

        view = LeaderboardLayoutView(interaction=_make_interaction(), entries=[])
        await view.on_load()
        view.theme = Theme("gold", {"accent_colour": discord.Color.gold()})
        view._apply_theme_defaults()

        (empty_card,) = [c for c in view.children if isinstance(c, Container)]
        assert empty_card.accent_color == discord.Color.gold()

    async def test_raw_components_are_wrapped_in_a_card_color_card(self):
        from discord.ui import ActionRow

        from cascadeui.views._placement import validate_placement

        class Raw(LeaderboardLayoutView):
            card_color = discord.Color.gold()

            def on_leaderboard_empty(self):
                return [
                    TextDisplay("No games yet."),
                    ActionRow(discord.ui.Button(label="Play", custom_id="play_first")),
                ]

        view = Raw(interaction=_make_interaction(), entries=[])
        await view.on_load()
        validate_placement(view)

        (empty_card,) = view.pages[0]
        assert empty_card.accent_color == discord.Color.gold()
        assert [self._describe(c) for c in empty_card.children] == [
            ("text", "## Leaderboard"),
            ("Separator",),
            ("text", "No games yet."),
            ("ActionRow",),
        ]

    async def test_a_string_return_is_wrapped_in_a_card(self):
        class Plain(LeaderboardLayoutView):
            def on_leaderboard_empty(self):
                return "Nobody has played yet."

        view = await _make_view(cls=Plain)
        (empty_card,) = view.pages[0]
        assert empty_card.children[0].content == "## Leaderboard"
        assert empty_card.children[-1].content == "Nobody has played yet."
        assert empty_card._cascadeui_theme_accent

    async def test_two_cards_keep_the_masthead_at_the_top_level(self):
        from cascadeui.components.patterns.v2 import card

        class Two(LeaderboardLayoutView):
            def build_footer(self, page):
                return TextDisplay("-# footer")

            def on_leaderboard_empty(self):
                return [card("first"), card("second")]

        view = await _make_view(cls=Two)
        assert [self._describe(c) for c in view.pages[0]] == [
            ("text", "## Leaderboard"),
            ("Separator",),
            ("card",),
            ("card",),
            ("text", "-# footer"),
        ]

    async def test_the_empty_page_renders_no_subtitle_line(self):
        class Subtitled(LeaderboardLayoutView):
            def build_subtitle(self, page):
                return "### Season 3"

        view = await _make_view(cls=Subtitled)
        assert "Season 3" not in _page_text(view)


# // ========================================( Hook Async Shapes )======================================== // #


class TestHooksAcceptEitherShape:
    """Overridable hooks resolve whether the override is sync or async.

    The seams that run user code award them the shape the work needs: a
    board reading a database writes ``async def``, a board reading memory
    writes ``def``, and neither has to know which one the library expected.
    """

    ROWS = [(700000000000000000 + i, {"score": 100 - i}) for i in range(6)]

    async def test_async_get_entries_resolves(self):
        """The hook is documented for live data sources, and a live source
        is the one thing a synchronous method cannot read."""

        class Board(LeaderboardLayoutView):
            async def get_entries(self):
                return TestHooksAcceptEitherShape.ROWS

        view = Board()
        await view.rebuild_pages()
        assert view.pages
        assert len(view.ranked_entries) == len(TestHooksAcceptEitherShape.ROWS)

    async def test_one_rebuild_reads_get_entries_once(self):
        """rebuild_pages read the hook for the signature and the page build
        read it again, which is two queries per rebuild once the hook does
        real I/O, against a signature describing the first of the two."""
        reads = {"n": 0}

        class Board(LeaderboardLayoutView):
            async def get_entries(self):
                reads["n"] += 1
                return TestHooksAcceptEitherShape.ROWS

        view = Board()
        await view.rebuild_pages()
        assert reads["n"] == 1

    async def test_sync_get_avatar_url_resolves(self):
        """Sections mode gathered the hook's results directly, so an override
        returning a plain string (no await needed) failed the gather with a
        message naming neither the hook nor the class."""

        class Board(LeaderboardLayoutView):
            entry_layout = "sections"

            def get_avatar_url(self, user_id, stats):
                return f"https://cdn.example.invalid/{user_id}.png"

        view = Board(entries=TestHooksAcceptEitherShape.ROWS)
        pages = await _every_page(view)
        assert pages

    async def test_async_format_entry_resolves(self):
        """Lines mode built its rows in a comprehension that never awaited."""

        class Board(LeaderboardLayoutView):
            async def format_entry(self, rank, user_id, stats):
                return f"{rank}. scored {stats['score']}"

        view = Board(entries=TestHooksAcceptEitherShape.ROWS)
        pages = await _every_page(view)
        assert "1. scored 100" in _page_text_from(pages)

    async def test_every_named_frame_and_row_hook_accepts_async(self):
        """Every frame and row hook resolves an async override in one build.

        Each site awaits through its own `await_maybe(...)` call rather than
        a shared helper, so one can regress without the others; all are
        driven together.
        """

        class Board(LeaderboardLayoutView):
            entry_layout = "sections"
            leaderboard_per_page = 3

            async def build_title(self, page):
                return [TextDisplay("## async-title")]

            async def build_header(self, page):
                return "async-header"

            async def build_footer(self, page):
                return "async-footer"

            async def format_primary(self, rank, user_id, stats):
                return f"async-primary-{rank}"

            async def format_secondary(self, rank, user_id, stats):
                return "async-secondary"

            async def get_avatar_url(self, user_id, stats):
                return "https://cdn.example.invalid/a.png"

        view = Board(entries=TestHooksAcceptEitherShape.ROWS)
        text = _page_text_from(await _every_page(view))
        for expected in (
            "async-title",
            "async-header",
            "async-footer",
            "async-primary-1",
            "async-secondary",
        ):
            assert expected in text, f"{expected} missing -- that hook did not resolve"

    async def test_empty_board_hook_accepts_async(self):
        """on_leaderboard_empty renders on its own page, so it needs its
        own drive: the populated build never reaches it."""

        class Board(LeaderboardLayoutView):
            async def on_leaderboard_empty(self):
                return "async-empty"

        view = Board(entries=[])
        assert "async-empty" in _page_text_from(await _every_page(view))

    def test_async_format_rank_is_refused_at_definition(self):
        """format_rank composes inside the synchronous format_entry, which
        cannot await it. An async one is not loud there (the coroutine
        formats into the row and renders as its repr), so it is refused
        where the mistake is still visible."""
        with pytest.raises(TypeError, match="format_rank must be synchronous"):

            class Board(LeaderboardLayoutView):
                async def format_rank(self, rank):
                    return f"#{rank}"


def _page_text_from(pages) -> str:
    """Every string rendered anywhere in a built page list.

    Recurses, and reads Section accessories: a row's text sits two levels
    below the page, so a one-level walk misses the row hooks entirely and
    an assertion against it fails for the wrong reason.
    """

    def walk(node, out):
        content = getattr(node, "content", None)
        if isinstance(content, str):
            out.append(content)
        for child in getattr(node, "children", None) or []:
            walk(child, out)
        accessory = getattr(node, "accessory", None)
        if accessory is not None:
            walk(accessory, out)

    collected: list = []
    for page in pages:
        for component in page:
            walk(component, collected)
    return " ".join(collected)


class TestABannerFileTravelsWithTheBoard:
    """A ``banner=`` given as a ``discord.File`` was turned into its reference
    and the file dropped, so a ``pop()`` back to the board went out naming a
    file it did not carry."""

    BYTES = b"banner image bytes"

    @classmethod
    def _file(cls):
        import io

        return discord.File(io.BytesIO(cls.BYTES), filename="banner.png")

    @staticmethod
    def _sent_files(interaction):
        files = interaction.response.send_message.call_args.kwargs.get("files") or []
        return [(f.filename, f.fp.read()) for f in files]

    async def test_a_send_carries_the_banner_without_files(self):
        view = LeaderboardLayoutView(
            interaction=_make_interaction(), entries=SAMPLE_ENTRIES, banner=self._file()
        )
        await view.send()

        assert self._sent_files(view.interaction) == [("banner.png", self.BYTES)]

    async def test_a_file_the_caller_sends_and_closes_stays_uploadable(self):
        """discord.py may close a file it sent; the board keeps its own copy."""
        banner = self._file()
        view = LeaderboardLayoutView(
            interaction=_make_interaction(), entries=SAMPLE_ENTRIES, banner=banner
        )
        # discord.py's File.close() after a send puts the stream's own close()
        # back, and aiohttp 3.11 closes a stream it writes.
        banner.close()
        banner.fp.close()
        assert banner.fp.closed

        await view.send()

        assert self._sent_files(view.interaction) == [("banner.png", self.BYTES)]

    async def test_a_pop_back_to_the_board_carries_the_banner(self):
        class Detail(StatefulLayoutView):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.add_item(TextDisplay("detail"))
                self.add_item(discord.ui.ActionRow(self.make_back_button()))

        board = LeaderboardLayoutView(
            interaction=_make_interaction(), entries=SAMPLE_ENTRIES, banner=self._file()
        )
        await board.send()
        await board.push(Detail, interaction=_make_interaction(message=board._message))
        detail = board.current_view
        await detail.pop(interaction=_make_interaction(message=detail._message))

        restored = detail.current_view
        assert isinstance(restored, LeaderboardLayoutView)
        (file,) = restored.get_files()
        file.fp.seek(0)
        assert (file.filename, file.fp.read()) == ("banner.png", self.BYTES)

    def test_a_persistent_board_saves_the_banner_as_its_reference(self):
        import json

        from cascadeui.state.middleware.persistence import PersistenceMiddleware

        view = PersistentLeaderboardLayoutView(
            interaction=_make_interaction(),
            persistence_key="board",
            entries=SAMPLE_ENTRIES,
            banner=self._file(),
        )
        mw = PersistenceMiddleware.__new__(PersistenceMiddleware)
        row = mw._build_registry_row(
            {
                "class_name": "PersistentLeaderboardLayoutView",
                "message_id": "1",
                "channel_id": "2",
                "persistence_key": "board",
            },
            view,
        )

        assert row is not None, "the row was declined over the file"
        assert json.loads(row["init_kwargs"])["banner"] == "attachment://banner.png"
        assert isinstance(view._init_kwargs["banner"], discord.File)

    async def test_an_override_adds_its_files_to_the_banner(self):
        import io

        chart = discord.File(io.BytesIO(b"chart"), filename="chart.png")

        class Board(LeaderboardLayoutView):
            def get_files(self):
                return [*(super().get_files() or []), chart]

        view = Board(interaction=_make_interaction(), entries=SAMPLE_ENTRIES, banner=self._file())

        assert [f.filename for f in view.get_files()] == ["banner.png", "chart.png"]


class TestTheBannerKeepsItsDescriptionAndSpoiler:
    """The drawn banner was ``gallery(media)`` alone, so a ``discord.File``
    banner's description and spoiler never reached it, and there was no way to
    give the banner alt text at all."""

    @staticmethod
    def _file(**kwargs):
        import io

        return discord.File(io.BytesIO(b"png"), filename="banner.png", **kwargs)

    @staticmethod
    def _banner_item(view):
        card = [c for c in view.pages[0] if isinstance(c, Container)][-1]
        (gallery,) = [g for g in card.walk_children() if isinstance(g, MediaGallery)]
        (item,) = gallery.items
        return item

    @staticmethod
    def _row_kwargs(view):
        import json

        from cascadeui.state.middleware.persistence import PersistenceMiddleware

        mw = PersistenceMiddleware.__new__(PersistenceMiddleware)
        row = mw._build_registry_row(
            {
                "class_name": type(view).__name__,
                "message_id": "1",
                "channel_id": "2",
                "persistence_key": "board",
            },
            view,
        )
        return json.loads(row["init_kwargs"])

    async def test_a_file_banner_shows_its_own_description(self):
        view = await _make_view(entries=SAMPLE_ENTRIES, banner=self._file(description="Season 3"))

        assert self._banner_item(view).description == "Season 3"

    async def test_banner_description_wins_over_the_file(self):
        view = await _make_view(
            entries=SAMPLE_ENTRIES,
            banner=self._file(description="Season 3"),
            banner_description="Spring cup",
        )

        assert self._banner_item(view).description == "Spring cup"

    async def test_a_url_banner_takes_banner_description_from_the_class(self):
        class Board(LeaderboardLayoutView):
            banner = "https://example.com/banner.png"
            banner_description = "Spring cup"

        view = await _make_view(cls=Board, entries=SAMPLE_ENTRIES)

        assert self._banner_item(view).description == "Spring cup"

    @pytest.mark.parametrize(
        "banner",
        [lambda f: f(spoiler=True), lambda f: "attachment://SPOILER_banner.png"],
        ids=["file", "restored-reference"],
    )
    async def test_a_spoiler_banner_shows_blurred(self, banner):
        view = await _make_view(entries=SAMPLE_ENTRIES, banner=banner(self._file))

        assert self._banner_item(view).spoiler is True

    async def test_a_plain_banner_is_not_blurred(self):
        view = await _make_view(entries=SAMPLE_ENTRIES, banner=self._file())

        assert self._banner_item(view).spoiler is False

    async def test_a_restored_board_keeps_the_file_description(self):
        view = PersistentLeaderboardLayoutView(
            interaction=_make_interaction(),
            persistence_key="board",
            entries=SAMPLE_ENTRIES,
            banner=self._file(description="Season 3"),
        )
        kwargs = self._row_kwargs(view)
        assert kwargs["banner_description"] == "Season 3"

        restored = await _make_view(
            cls=PersistentLeaderboardLayoutView, persistence_key="board", **kwargs
        )
        assert self._banner_item(restored).description == "Season 3"

    def test_the_row_leaves_the_description_to_a_class_that_sets_one(self):
        class Board(PersistentLeaderboardLayoutView):
            banner_description = "Class words"

        view = Board(
            interaction=_make_interaction(),
            persistence_key="board",
            entries=SAMPLE_ENTRIES,
            banner=self._file(description="Season 3"),
        )

        assert "banner_description" not in self._row_kwargs(view)

    def test_the_row_leaves_out_a_keyword_the_constructor_does_not_take(self):
        """A restore passes the row's keywords to the constructor, so one it does
        not take would make the restore raise."""

        class Board(PersistentLeaderboardLayoutView):
            def __init__(
                self, *, interaction=None, persistence_key=None, entries=None, banner=None
            ):
                super().__init__(
                    interaction=interaction,
                    persistence_key=persistence_key,
                    entries=entries,
                    banner=banner,
                )

        view = Board(
            interaction=_make_interaction(),
            persistence_key="board",
            entries=SAMPLE_ENTRIES,
            banner=self._file(description="Season 3"),
        )

        kwargs = self._row_kwargs(view)
        assert "banner_description" not in kwargs
        Board(interaction=_make_interaction(), persistence_key="board", **kwargs)

    @pytest.mark.parametrize(
        ("value", "error", "match"),
        [
            (5, TypeError, "must be a str or None"),
            ("d" * 1025, ValueError, "is 1025 characters"),
        ],
        ids=["not-text", "too-long"],
    )
    def test_a_wrong_banner_description_is_refused_at_every_route(self, value, error, match):
        with pytest.raises(error, match=match):
            LeaderboardLayoutView(interaction=_make_interaction(), banner_description=value)
        with pytest.raises(error, match=match):
            type("Board", (LeaderboardLayoutView,), {"banner_description": value})
        view = LeaderboardLayoutView(interaction=_make_interaction())
        with pytest.raises(error, match=match):
            view.set_class_attribute("banner_description", value)


class TestARestoredBannerTravelsToANewMessage:
    """A persistent board restored after a restart holds its File banner as the
    ``attachment://`` reference its row saved. Its own message resolves that,
    but a send to a new message went out naming a file it did not carry, which
    Discord refuses."""

    BYTES = b"banner image bytes"

    @staticmethod
    def _saved_kwargs(banner):
        """The kwargs a restore rebuilds the board from: the row's JSON."""
        import io
        import json

        from cascadeui.state.middleware.persistence import PersistenceMiddleware

        original = PersistentLeaderboardLayoutView(
            interaction=_make_interaction(),
            persistence_key="board",
            entries=SAMPLE_ENTRIES,
            banner=discord.File(io.BytesIO(b"original"), filename=banner),
        )
        mw = PersistenceMiddleware.__new__(PersistenceMiddleware)
        row = mw._build_registry_row(
            {
                "class_name": "PersistentLeaderboardLayoutView",
                "message_id": "1000",
                "channel_id": "888",
                "persistence_key": "board",
            },
            original,
        )
        original.stop()
        return json.loads(row["init_kwargs"])

    @staticmethod
    def _message(message_id, uploads=()):
        """A posted message whose fetch returns Discord's copy of it, parsed by
        discord.py: a container holding a gallery of each upload. The copy the
        board already holds carries the links as they were at the restore,
        whose signatures the CDN no longer accepts.

        The fetched copy is a real ``discord.Message`` built from a payload, as
        ``fetch_message`` builds it, and the held copy carries a real message's
        components: they carry no connection, so ``read()`` on a media item
        raises. A fixture building the components with one would pass while
        every real read-back fails."""
        from discord.message import Message

        state = MagicMock()
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 888
        blobs = {}

        def parsed(signed):
            items = []
            for name, data in uploads:
                url = f"https://cdn.discordapp.com/attachments/888/{message_id}/{name}?ex={signed}"
                if signed == "fresh":
                    blobs[url] = data
                items.append({"media": {"url": url, "proxy_url": url, "attachment_id": "77"}})
            container = {
                "type": 17,
                "id": 1,
                "components": [{"type": 10, "id": 3, "content": "## Board"}],
            }
            if items:
                container["components"].insert(0, {"type": 12, "id": 2, "items": items})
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
                "timestamp": "2026-10-22T00:00:00+00:00",
                "edited_timestamp": None,
                "flags": 1 << 15,
                "components": [container],
            }
            return Message(state=state, channel=channel, data=data)

        def cdn(url):
            if url not in blobs:
                raise discord.NotFound(MagicMock(status=404, reason="Not Found"), "expired")
            return blobs[url]

        state.http.get_from_cdn = AsyncMock(side_effect=cdn)
        message = MagicMock(id=message_id, channel=MagicMock(id=888))
        message.components = parsed("stale").components
        message._state = state
        message.edit = AsyncMock(return_value=message)
        message.delete = AsyncMock()
        message.fetch = AsyncMock(return_value=parsed("fresh"))
        message.cdn = state.http.get_from_cdn
        return message

    @staticmethod
    def _restored(kwargs, message, posts, cls=PersistentLeaderboardLayoutView):
        """The board as a restore leaves it: built from the row, on its message, registered."""
        context = MagicMock()
        context.author = MagicMock(id=1)
        context.guild = MagicMock(id=100)
        context.send = AsyncMock(side_effect=posts)
        board = cls(context=context, persistence_key="board", **kwargs)
        board._message = message
        board._registry_message_id = str(message.id)
        board.state_store._register_view(board)
        return board

    @staticmethod
    def _posted_files(board):
        files = board.context.send.call_args.kwargs.get("files") or []
        return [(f.filename, f.fp.read()) for f in files]

    @pytest.mark.parametrize("name", ["banner.png", "SPOILER_banner.png"])
    async def test_a_restored_board_sent_to_a_new_message_carries_its_banner(self, name, caplog):
        kwargs = self._saved_kwargs(name)
        assert kwargs["banner"] == f"attachment://{name}"
        first = self._message(1000, [(name, self.BYTES)])
        second, third = self._message(2000, [(name, self.BYTES)]), self._message(3000)
        board = self._restored(kwargs, first, [second, third])

        with caplog.at_level("WARNING", logger="cascadeui"):
            assert await board.send() is second

        assert self._posted_files(board) == [(name, self.BYTES)]
        assert not [r for r in caplog.records if r.name.startswith("cascadeui")]
        # The file rode that send alone: the board keeps its reference, and
        # the next send reads the upload back from the message it is on now.
        assert board.banner == f"attachment://{name}"
        assert board._init_kwargs["banner"] == f"attachment://{name}"
        assert await board.send() is third
        assert self._posted_files(board) == [(name, self.BYTES)]
        assert first.fetch.await_count == 1
        assert second.fetch.await_count == 1

    async def test_a_send_that_fails_after_the_read_back_leaves_the_board_as_it_was(self):
        """The board adopted the file it read back before the post, so a post
        Discord refused left it holding that file on its old message, and its
        next edit uploaded the banner alone, replacing the message's other
        uploads."""
        first = self._message(1000, [("banner.png", self.BYTES)])
        board = self._restored(self._saved_kwargs("banner.png"), first, [self._message(2000)])
        board.context.send = AsyncMock(
            side_effect=discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "denied")
        )

        with pytest.raises(discord.Forbidden):
            await board.send()

        assert board._message is first
        assert board.banner == "attachment://banner.png"
        assert board._init_kwargs["banner"] == "attachment://banner.png"
        assert board._files_from_hook() == {}

    async def test_a_send_that_carries_the_banner_reads_nothing_back(self):
        import io

        first = self._message(1000, [("banner.png", self.BYTES)])
        board = self._restored(self._saved_kwargs("banner.png"), first, [self._message(2000)])

        await board.send(files=[discord.File(io.BytesIO(b"given"), filename="banner.png")])

        first.fetch.assert_not_awaited()
        assert self._posted_files(board) == [("banner.png", b"given")]

    async def test_a_banner_get_files_supplies_reads_nothing_back(self):
        import io

        class Board(PersistentLeaderboardLayoutView):
            def get_files(self):
                return [discord.File(io.BytesIO(b"hooked"), filename="banner.png")]

        first = self._message(1000, [("banner.png", self.BYTES)])
        board = self._restored(
            self._saved_kwargs("banner.png"), first, [self._message(2000)], cls=Board
        )

        await board.send()

        first.fetch.assert_not_awaited()
        assert self._posted_files(board) == [("banner.png", b"hooked")]

    async def test_a_banner_that_cannot_be_read_back_is_named_in_a_warning(self, caplog):
        first = self._message(1000, [("banner.png", self.BYTES)])
        first.cdn.side_effect = discord.NotFound(MagicMock(status=404, reason="Not Found"), "gone")
        board = self._restored(self._saved_kwargs("banner.png"), first, [self._message(2000)])

        with caplog.at_level("WARNING", logger="cascadeui.views.patterns.leaderboard"):
            await board.send()

        (record,) = [r for r in caplog.records if r.name == "cascadeui.views.patterns.leaderboard"]
        assert "could not read its banner back from message 1000" in record.getMessage()
        assert "send(files=[...])" in record.getMessage()
        assert board.banner == "attachment://banner.png"
        assert self._posted_files(board) == []

    async def test_a_message_that_shows_no_such_upload_leaves_the_banner_alone(self, caplog):
        """The read-back gave up without saying so, where a failed fetch beside
        it names the message and the fix."""
        first = self._message(1000, [("other.png", self.BYTES)])
        board = self._restored(self._saved_kwargs("banner.png"), first, [self._message(2000)])

        with caplog.at_level("WARNING", logger="cascadeui.views.patterns.leaderboard"):
            await board.send()

        first.cdn.assert_not_awaited()
        assert board.banner == "attachment://banner.png"
        assert self._posted_files(board) == []
        (record,) = [r for r in caplog.records if r.name == "cascadeui.views.patterns.leaderboard"]
        assert "message 1000, which has no upload named 'banner.png'" in record.getMessage()
        assert "send(files=[...])" in record.getMessage()


# // ========================================( Board attributes set on the instance )======================================== // #


class TestBoardAttributesSetOnTheInstance:
    """``set_class_attribute()`` on a board's own attributes showed only once
    the entries changed: the rebuild skipped on an unchanged entry list."""

    @staticmethod
    def _headings(view):
        return [
            item.content
            for item in view.walk_children()
            if isinstance(item, TextDisplay) and item.content.startswith("## ")
        ]

    async def test_a_new_title_and_page_size_show_at_the_next_reload(self):
        entries = [(i, {"wins": 20 - i, "games": 20}) for i in range(1, 9)]
        view = LeaderboardLayoutView(entries=entries, interaction=_make_interaction())
        await view.send()
        assert len(view.pages) == 2

        view.set_class_attribute("title", "Season 2")
        view.set_class_attribute("leaderboard_per_page", 8)
        await view.reload()

        assert self._headings(view) == ["## Season 2"]
        assert len(view.pages) == 1

    async def test_a_board_with_nothing_changed_keeps_its_pages(self):
        view = LeaderboardLayoutView(entries=SAMPLE_ENTRIES, interaction=_make_interaction())
        await view.send()
        pages = view.pages

        await view.reload()

        assert view.pages is pages


class TestALeaderboardReadsItsThemeAtTheRender:
    """A board starts with no pages, and its empty card was drawn under
    ``get_theme()`` in ``__init__``, so an override reading a field set after
    ``super().__init__()`` raised from the constructor."""

    def test_a_get_theme_reading_a_later_field_constructs(self):
        from cascadeui import Theme

        class _Late(LeaderboardLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.palette = Theme("late", {"accent_colour": discord.Color.gold()})

            def get_theme(self):
                return self.palette

        view = _Late(entries=SAMPLE_ENTRIES, interaction=_make_interaction())
        assert view.get_theme().name == "late"


class TestABoardReadsOnlyWhatItShows:
    """A board shows its first ``leaderboard_top_n`` entries, and its redraw
    compared every entry to decide whether the pages changed: 7.5 ms at 5,000
    entries for a board showing ten. It compares the entries it shows, and a
    changed redraw checks the entries' shape once instead of twice."""

    @staticmethod
    def _board(entries):
        from cascadeui.testing import stub_interaction

        class Board(LeaderboardLayoutView):
            leaderboard_top_n = 3
            data = entries
            headers = 0

            def get_entries(self):
                return self.data

            def build_header(self, page):
                type(self).headers += 1
                return []

        return Board(interaction=stub_interaction(type=discord.InteractionType.application_command))

    async def test_a_change_past_the_shown_entries_builds_nothing(self):
        view = self._board([(100 + i, {"score": 10 - i}) for i in range(8)])
        await view.send()
        built = type(view).headers

        view.data = [*view.data[:6], (106, {"score": 99}), view.data[7]]
        await view.redraw()
        assert type(view).headers == built

        view.data = [(100, {"score": 77}), *view.data[1:]]
        await view.redraw()
        assert type(view).headers > built

    async def test_a_malformed_entry_the_board_never_shows_is_left_alone(self):
        """The board refused to draw over a row it would never show."""
        rows = [(100 + i, {"score": 10 - i}) for i in range(3)]
        view = self._board([*rows, (999, "not a mapping")])
        await view.send()
        assert view.message is not None

        broken = self._board([(999, "not a mapping"), *rows])
        with pytest.raises(TypeError, match=r"get_entries\(\)\[0\] stats must be a mapping"):
            await broken.send()

    def test_entries_given_to_the_constructor_are_all_checked(self):
        """They are kept for a rebuild, and a later leaderboard_top_n can show any of them."""
        with pytest.raises(TypeError, match=r"entries=\[3\] stats must be a mapping"):
            LeaderboardLayoutView(
                interaction=_make_interaction(),
                entries=[*[(100 + i, {"score": i}) for i in range(3)], (999, "not a mapping")],
            )

    async def test_a_changed_redraw_checks_the_entries_once(self, monkeypatch):
        from cascadeui.views.patterns import leaderboard

        view = self._board([(100 + i, {"score": 10 - i}) for i in range(8)])
        await view.send()
        checked = []
        real = leaderboard._normalize_entries

        def counted(*args, **kwargs):
            checked.append(1)
            return real(*args, **kwargs)

        monkeypatch.setattr(leaderboard, "_normalize_entries", counted)
        view.data = [(100, {"score": 77}), *view.data[1:]]
        await view.redraw()

        assert len(checked) == 1


# // ========================================( Pages Built On Demand )======================================== // #


def _rows(first_id, count):
    return [(first_id + i, {"score": 1000 - i}) for i in range(count)]


def _screen(view) -> str:
    """The text the board's tree shows now."""
    return " ".join(item.content for item in view.walk_children() if isinstance(item, TextDisplay))


class TestPagesBuiltOnDemand:
    """A board ranking every entry built every page on each changed redraw:
    5,000 entries cost 1,000 build_header() calls and about 275 ms to show
    five rows. The page on screen is built when the entries are read, any
    other the first time it is shown."""

    @staticmethod
    def _board(entries, **attrs):
        calls = []

        class Board(LeaderboardLayoutView):
            leaderboard_top_n = None
            leaderboard_per_page = 5
            data = entries

            def get_entries(self):
                return self.data

            def format_entry(self, rank, user_id, stats):
                return f"#{rank}:{user_id}"

            def build_header(self, page):
                calls.append(page)
                return None

        for name, value in attrs.items():
            setattr(Board, name, value)
        view = Board(interaction=_make_interaction())
        return view, calls

    async def test_a_send_builds_only_the_page_on_screen(self):
        view, calls = self._board(_rows(1000, 100))
        await view.send()

        assert len(view.pages) == 20
        assert calls == [0]
        assert [index for index, page in enumerate(view.pages) if page is not None] == [0]

    async def test_a_turn_to_a_page_not_built_shows_its_rows(self):
        view, calls = self._board(_rows(1000, 100))
        await view.send()

        await view._scheduled_task(view._next_btn, _make_interaction(message=view._message))

        assert view.current_page == 1
        assert "#6:1005" in _screen(view)
        assert "Loading" not in _screen(view)
        assert calls == [0, 1]

    async def test_every_page_turned_to_shows_its_own_ranks(self):
        view, _ = self._board(_rows(1000, 23))
        await view.send()

        for page in range(5):
            await view.show_page(page)
            first = page * 5 + 1
            last = min(first + 4, 23)
            assert f"#{first}:{1000 + first - 1}" in _screen(view)
            assert f"#{last}:{1000 + last - 1}" in _screen(view)

    async def test_the_pages_kept_stay_bounded_and_keep_the_one_on_screen(self):
        view, _ = self._board(_rows(1000, 100))
        await view.send()

        for page in range(1, 16):
            await view.show_page(page)

        built = [index for index, page in enumerate(view.pages) if page is not None]
        assert len(built) <= view._cache_size + 1
        assert 15 in built

    async def test_a_page_dropped_from_the_kept_set_is_built_again_when_shown(self):
        view, calls = self._board(_rows(1000, 100))
        await view.send()
        for page in range(1, 16):
            await view.show_page(page)
        calls.clear()

        await view.show_page(1)

        assert calls == [1]
        assert "#6:1005" in _screen(view)

    async def test_changed_entries_redraw_the_page_on_screen_from_them(self):
        view, calls = self._board(_rows(1000, 100))
        await view.send()
        await view.show_page(7)
        calls.clear()

        view.data = _rows(2000, 100)
        await view.redraw()

        assert view.current_page == 7
        assert "#36:2035" in _screen(view)
        assert calls == [7]

    async def test_entries_shrinking_below_the_cursor_show_the_last_page(self):
        view, _ = self._board(_rows(1000, 100))
        await view.send()
        await view.show_page(15)

        view.data = _rows(2000, 12)
        await view.redraw()

        assert view.current_page == 2
        assert "#11:2010" in _screen(view)

    async def test_a_cursor_set_directly_is_built_by_the_next_reload(self):
        view, _ = self._board(_rows(1000, 100))
        await view.send()

        view.current_page = 5
        await view.reload()

        assert "Loading" not in _screen(view)
        assert "#26:1025" in _screen(view)

    async def test_an_unchanged_redraw_builds_nothing_and_keeps_the_pages(self):
        view, calls = self._board(_rows(1000, 100))
        await view.send()
        await view.show_page(3)
        kept = list(view.pages)
        calls.clear()

        await view.redraw()

        assert calls == []
        assert all(a is b for a, b in zip(view.pages, kept))

    async def test_a_forced_reload_builds_a_page_again_when_it_is_next_shown(self):
        view, calls = self._board(_rows(1000, 100))
        await view.send()
        await view.show_page(1)
        await view.show_page(2)
        calls.clear()

        await view.reload(force=True)
        await view.show_page(1)

        assert calls == [2, 1]

    async def test_a_hook_raising_for_a_later_page_raises_at_the_turn_to_it(self):
        view, _ = self._board(_rows(1000, 100))

        def build_header(self, page):
            if page == 2:
                raise RuntimeError("no header for page 3")
            return None

        type(view).build_header = build_header
        await view.send()
        await view.show_page(1)

        with pytest.raises(RuntimeError, match="no header for page 3"):
            await view.show_page(2)

        assert view.current_page == 1
        assert "#6:1005" in _screen(view)
        await view.show_page(3)
        assert "#16:1015" in _screen(view)

    async def test_a_turn_made_while_a_rebuild_waits_lands_on_a_page_of_the_new_entries(self):
        parked, release = asyncio.Event(), asyncio.Event()
        view, _ = self._board(_rows(1000, 100))

        async def build_header(self, page):
            if self.park and page == 0:
                self.park = False
                parked.set()
                await release.wait()
            return None

        type(view).build_header = build_header
        type(view).park = False
        await view.send()

        view.park = True
        view.data = _rows(2000, 100)
        # reload() composes from the rebuilt list straight after it, with no load between.
        rebuild = asyncio.create_task(view.reload())
        await parked.wait()
        await view.show_page(3)
        release.set()
        await rebuild

        assert view.current_page == 3
        assert "Loading" not in _screen(view)
        assert "#16:2015" in _screen(view)
        assert "#16:1015" not in _screen(view)

    async def test_a_page_built_while_a_rebuild_waits_reads_the_entries_its_list_holds(self):
        """The page a turn builds meanwhile belongs to the list on screen, so
        its rows and its hooks read that list's entries, and the rebuild's
        list never takes it."""
        parked, release = asyncio.Event(), asyncio.Event()
        seen = {}
        view, _ = self._board(_rows(1000, 100))

        async def build_header(self, page):
            if self.park and page == 0:
                self.park = False
                parked.set()
                await release.wait()
            seen.setdefault(page, []).append(self.ranked_entries[0][0])
            return None

        type(view).build_header = build_header
        type(view).park = False
        await view.send()

        view.park = True
        view.data = _rows(2000, 100)
        rebuild = asyncio.create_task(view.rebuild_pages())
        await parked.wait()
        old_pages = view.pages
        await view._ensure_page_loaded(4)
        assert old_pages[4] is not None
        rows = " ".join(
            item.content
            for item in old_pages[4][0].walk_children()
            if isinstance(item, TextDisplay)
        )
        assert "#21:1020" in rows
        release.set()
        await rebuild

        assert seen[4] == [1000]
        assert seen[0][-1] == 2000
        assert view.pages is not old_pages
        assert view.pages[4] is None

    async def test_a_page_whose_build_outlasts_a_rebuild_is_not_kept_in_the_new_list(self):
        rebuild_parked, rebuild_go = asyncio.Event(), asyncio.Event()
        page_parked, page_go = asyncio.Event(), asyncio.Event()
        view, _ = self._board(_rows(1000, 100))

        async def build_header(self, page):
            if self.park and page == 0:
                self.park = False
                rebuild_parked.set()
                await rebuild_go.wait()
            if page == 4:
                page_parked.set()
                await page_go.wait()
            return None

        type(view).build_header = build_header
        type(view).park = False
        await view.send()

        view.park = True
        view.data = _rows(2000, 100)
        rebuild = asyncio.create_task(view.rebuild_pages())
        await rebuild_parked.wait()
        page = asyncio.create_task(view._ensure_page_loaded(4))
        await page_parked.wait()
        rebuild_go.set()
        await rebuild
        page_go.set()
        await page

        assert view.pages[4] is None
        assert 4 not in view._page_cache_order

    async def test_a_page_turn_does_not_wait_for_a_reload_still_fetching(self):
        fetched = asyncio.Event()
        view, _ = self._board(_rows(1000, 100))

        async def get_entries(self):
            if self.slow:
                await fetched.wait()
            return self.data

        type(view).get_entries = get_entries
        type(view).slow = False
        await view.send()

        view.slow = True
        reload = asyncio.create_task(view.reload())
        await asyncio.sleep(0)
        await asyncio.wait_for(view.show_page(4), timeout=2)
        assert "#21:1020" in _screen(view)
        fetched.set()
        await reload

    def test_an_override_of_the_all_pages_builder_is_refused(self):
        for name in ("_build_leaderboard_pages", "_build_leaderboard_pages_inner"):
            with pytest.raises(TypeError, match=rf"{name}\(\).*first time it is shown"):
                type(
                    "Board",
                    (LeaderboardLayoutView,),
                    {name: lambda self, entries=None: None, "__module__": __name__},
                )


class TestBackfillPerPage:
    """A backfill on a board ranking every entry asked Discord for every
    ranked member the cache missed, one request each, to show five rows."""

    @staticmethod
    def _board(entries, asked):
        class Board(LeaderboardLayoutView):
            leaderboard_top_n = None
            leaderboard_per_page = 5
            entry_layout = "sections"
            avatar_backfill = True

            async def resolve_avatar_urls(self, user_ids):
                asked.append(list(user_ids))
                return {}

        bot = MagicMock(spec=discord.Client)
        bot.get_user.return_value = None
        return Board(interaction=_make_interaction(), entries=entries, bot=bot)

    async def test_a_backfill_asks_for_the_page_on_screen_only(self):
        asked = []
        view = self._board(_rows(1000, 100), asked)
        await view.send()
        await view.task_manager.wait_tasks(view.id)

        assert asked == [[1000 + i for i in range(5)]]

    async def test_an_avatar_that_never_resolves_is_asked_for_once(self):
        asked = []
        view = self._board(_rows(1000, 100), asked)
        await view.send()
        await view.task_manager.wait_tasks(view.id)
        # The page on screen is built again from the same entries.
        await view.reload(force=True)
        await view.task_manager.wait_tasks(view.id)

        assert asked == [[1000 + i for i in range(5)]]

    async def test_a_page_opened_later_asks_for_its_own_misses(self):
        asked = []
        view = self._board(_rows(1000, 100), asked)
        await view.send()
        await view.task_manager.wait_tasks(view.id)

        await view.show_page(3)
        await view.task_manager.wait_tasks(view.id)

        assert asked == [[1000 + i for i in range(5)], [1015 + i for i in range(5)]]
