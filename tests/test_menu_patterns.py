"""Tests for MenuView / MenuLayoutView pattern."""

from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ui import Container, TextDisplay
from helpers import make_interaction as _make_interaction
from helpers import owe_redraw

from cascadeui import StatefulButton
from cascadeui.testing import StubInteraction, click
from cascadeui.views import StatefulLayoutView, StatefulView
from cascadeui.views.patterns import FormLayoutView, FormView, MenuLayoutView, MenuView


class _DummySubView(MenuView):
    """Minimal target view for push testing."""

    pass


class _DummySubLayoutView(MenuLayoutView):
    """Minimal target view for V2 push testing."""

    pass


# A menu needs at least one category.
_ONE_V1 = [{"label": "Home", "view": _DummySubView}]
_ONE_V2 = [{"label": "Home", "view": _DummySubLayoutView}]


# // ========================================( V1: MenuView )======================================== // #


class TestMenuViewInit:
    """V1 MenuView initialization, validation, and category storage."""

    def test_creates_buttons_from_categories(self):
        categories = [
            {"label": "Alpha", "view": _DummySubView},
            {"label": "Beta", "view": _DummySubView, "emoji": "\N{BELL}"},
        ]
        view = MenuView(interaction=_make_interaction(), categories=categories)

        assert len(view._category_buttons) == 2
        assert view._category_buttons[0].label == "Alpha"
        assert view._category_buttons[1].label == "Beta"
        assert view._category_buttons[1].emoji.name == "\N{BELL}"

    def test_a_menu_with_no_categories_is_refused(self):
        # It sent its Exit button alone.
        with pytest.raises(ValueError, match="MenuView was given no categories"):
            MenuView(interaction=_make_interaction(), categories=[])
        with pytest.raises(TypeError, match=r"MenuView needs categories=\[\.\.\.\]"):
            MenuView(interaction=_make_interaction())

    def test_auto_exit_button_added_by_default(self):
        view = MenuView(
            interaction=_make_interaction(),
            categories=[{"label": "A", "view": _DummySubView}],
        )
        # Exit button is the last child
        labels = [c.label for c in view.children if hasattr(c, "label")]
        assert "Exit" in labels

    def test_auto_exit_button_disabled(self):
        class NoExit(MenuView):
            auto_exit_button = False

        view = NoExit(
            interaction=_make_interaction(),
            categories=[{"label": "A", "view": _DummySubView}],
        )
        labels = [c.label for c in view.children if hasattr(c, "label")]
        assert "Exit" not in labels

    def test_categories_property(self):
        cats = [{"label": "X", "view": _DummySubView}]
        view = MenuView(interaction=_make_interaction(), categories=cats)
        assert view.categories is cats


class TestMenuViewCategoryCount:
    """Each category is one button and a V1 message holds 25, so a menu with
    more raised discord.py's row error from inside the build, naming neither
    the menu nor the count."""

    def test_more_categories_than_a_message_holds_are_refused(self):
        class NoExit(MenuView):
            auto_exit_button = False

        categories = [{"label": f"C{i}", "view": _DummySubView} for i in range(26)]
        with pytest.raises(
            ValueError, match=r"NoExit has 26 categories, and a V1 message holds at most 25"
        ):
            NoExit(interaction=_make_interaction(), categories=categories)

    def test_the_exit_button_counts_toward_the_twenty_five(self):
        # Twenty-five categories fill the message, and the Exit's own error blamed
        # build_extra_items(), which the menu never called.
        categories = [{"label": f"C{i}", "view": _DummySubView} for i in range(25)]
        with pytest.raises(ValueError) as caught:
            MenuView(interaction=_make_interaction(), categories=categories)
        message = str(caught.value)
        assert "MenuView has 25 categories and the Exit button" in message
        assert "set auto_exit_button = False" in message
        assert "build_extra_items" not in message

    def test_twenty_four_categories_and_the_exit_button_build(self):
        categories = [{"label": f"C{i}", "view": _DummySubView} for i in range(24)]
        view = MenuView(interaction=_make_interaction(), categories=categories)
        assert len(view.children) == 25
        view.stop()

    def test_a_full_message_with_no_exit_button_still_builds(self):
        class NoExit(MenuView):
            auto_exit_button = False

        categories = [{"label": f"C{i}", "view": _DummySubView} for i in range(25)]
        view = NoExit(interaction=_make_interaction(), categories=categories)
        assert len(view.children) == 25
        view.stop()


class TestMenuViewStyles:
    """V1 MenuView button style validation and customization."""

    def test_default_style_applied(self):
        view = MenuView(
            interaction=_make_interaction(),
            categories=[{"label": "A", "view": _DummySubView}],
        )
        assert view._category_buttons[0].style is discord.ButtonStyle.primary

    def test_custom_menu_style(self):
        class DangerMenu(MenuView):
            menu_style = discord.ButtonStyle.danger

        view = DangerMenu(
            interaction=_make_interaction(),
            categories=[{"label": "A", "view": _DummySubView}],
        )
        assert view._category_buttons[0].style is discord.ButtonStyle.danger

    def test_per_category_style_override(self):
        view = MenuView(
            interaction=_make_interaction(),
            categories=[
                {"label": "A", "view": _DummySubView, "style": discord.ButtonStyle.success},
            ],
        )
        assert view._category_buttons[0].style is discord.ButtonStyle.success

    def test_invalid_menu_style_raises(self):
        with pytest.raises(TypeError, match="must be a discord.ButtonStyle"):

            class BadMenu(MenuView):
                menu_style = "primary"


class TestMenuViewHooks:
    """V1 MenuView hook overrides fire on category selection."""

    async def test_on_category_selected_fires_before_push(self):
        hook_calls = []

        class TrackedMenu(MenuView):
            async def on_category_selected(self, category, index, interaction):
                hook_calls.append((category["label"], index))

        view = TrackedMenu(
            interaction=_make_interaction(),
            categories=[{"label": "Alpha", "view": _DummySubView}],
        )

        callback = view._category_buttons[0].callback
        with patch.object(view, "push", new_callable=AsyncMock):
            await callback(_make_interaction())

        assert hook_calls == [("Alpha", 0)]

    async def test_build_extra_items_hook(self):
        class ExtraMenu(MenuView):
            def build_extra_items(self):
                self.add_item(
                    discord.ui.Button(label="Extra", style=discord.ButtonStyle.secondary, row=3)
                )

        view = ExtraMenu(
            interaction=_make_interaction(),
            categories=[{"label": "A", "view": _DummySubView}],
        )
        labels = [c.label for c in view.children if hasattr(c, "label")]
        assert "Extra" in labels

    async def test_build_category_button_override(self):
        class CustomButton(MenuView):
            def build_category_button(self, category, index):
                from cascadeui import StatefulButton

                return StatefulButton(
                    label=f"Custom: {category['label']}",
                    style=discord.ButtonStyle.success,
                    row=index // 5,
                    callback=self._make_push_callback(category, index),
                )

        view = CustomButton(
            interaction=_make_interaction(),
            categories=[{"label": "A", "view": _DummySubView}],
        )
        assert view._category_buttons[0].label == "Custom: A"
        assert view._category_buttons[0].style is discord.ButtonStyle.success


class TestMenuViewBuildUi:
    """V1 MenuView embed builder and extra-items hook."""

    def test_build_ui_rebuilds_categories(self):
        view = MenuView(
            interaction=_make_interaction(),
            categories=[
                {"label": "A", "view": _DummySubView},
                {"label": "B", "view": _DummySubView},
            ],
        )
        # Simulate a rebuild
        result = view.build_ui()

        assert len(view._category_buttons) == 2
        assert "embed" in result

    def test_build_embed_default(self):
        view = MenuView(interaction=_make_interaction(), categories=_ONE_V1)
        embed = view.build_embed()
        assert embed.title == "Menu"

    def test_build_embed_override(self):
        class CustomEmbed(MenuView):
            def build_embed(self):
                return discord.Embed(title="My Settings")

        view = CustomEmbed(interaction=_make_interaction(), categories=_ONE_V1)
        embed = view.build_embed()
        assert embed.title == "My Settings"


class TestMenuViewPush:
    """V1 MenuView category push callback wiring."""

    async def test_push_callback_calls_push_with_view_class(self):
        view = MenuView(
            interaction=_make_interaction(),
            categories=[{"label": "Target", "view": _DummySubView}],
        )

        callback = view._category_buttons[0].callback
        with patch.object(view, "push", new_callable=AsyncMock) as mock_push:
            interaction = _make_interaction()
            await callback(interaction)

            mock_push.assert_called_once()
            args, kwargs = mock_push.call_args
            assert args[0] is _DummySubView
            assert args[1] is interaction
            # _DummySubView subclasses MenuView, so it inherits nav_rebuild
            # and keeps it. Routing for destinations that name none lives in
            # test_destination_naming_no_rebuild_takes_the_menu_default,
            # which this fixture cannot reach.
            assert kwargs["rebuild"] is None

    async def test_custom_rebuild_passed_through(self):
        custom_rebuild = MagicMock()
        view = MenuView(
            interaction=_make_interaction(),
            categories=[
                {"label": "A", "view": _DummySubView, "rebuild": custom_rebuild},
            ],
        )

        callback = view._category_buttons[0].callback
        with patch.object(view, "push", new_callable=AsyncMock) as mock_push:
            await callback(_make_interaction())

            _, kwargs = mock_push.call_args
            assert kwargs["rebuild"] is custom_rebuild

    async def test_destination_naming_its_own_rebuild_keeps_it(self):
        """A pattern destination renders its own way; the menu must not overrule it.

        Every V1 pattern names a ``nav_rebuild`` and none of them defines
        ``build_embed``, so a menu that forced its own embed shape onto the
        push raised ``AttributeError`` on the click.
        """
        view = MenuView(
            interaction=_make_interaction(),
            categories=[{"label": "Form", "view": FormView}],
        )

        callback = view._category_buttons[0].callback
        with patch.object(view, "push", new_callable=AsyncMock) as mock_push:
            await callback(_make_interaction())

            _, kwargs = mock_push.call_args
            # None lets _apply_navigation_edit fall back to FormView.nav_rebuild.
            assert kwargs["rebuild"] is None

    async def test_destination_naming_no_rebuild_takes_the_menu_default(self):
        """A plain view names no rebuild, so nothing else would supply its embed."""

        class _PlainPage(StatefulView):
            def build_embed(self):
                return discord.Embed(title="Plain")

        view = MenuView(
            interaction=_make_interaction(),
            categories=[{"label": "Plain", "view": _PlainPage}],
        )

        callback = view._category_buttons[0].callback
        with patch.object(view, "push", new_callable=AsyncMock) as mock_push:
            await callback(_make_interaction())

            _, kwargs = mock_push.call_args
            page = _PlainPage()
            assert kwargs["rebuild"](page)["embed"].title == "Plain"
            # Kept on the page, for the edits it makes after this push.
            assert page.nav_rebuild is MenuView.nav_rebuild

    @pytest.mark.parametrize("ui_names_the_embed", [True, False])
    async def test_a_page_is_drawn_whole_when_a_deeper_screen_returns_to_it(
        self, ui_names_the_embed
    ):
        """The return ran build_embed() alone, so the buttons stayed as built."""

        class _Deeper(StatefulView):
            auto_back_button = True

            def build_ui(self):
                return {"embed": discord.Embed(title="Deeper")}

        class _Page(StatefulView):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.add_item(StatefulButton(label="Off", custom_id="state"))

            def build_embed(self):
                return discord.Embed(title="Page")

            def build_ui(self):
                self.children[0].label = "On"
                return {"embed": self.build_embed()} if ui_names_the_embed else None

        menu = MenuView(
            interaction=StubInteraction(user_id=100),
            categories=[{"label": "Page", "view": _Page}],
        )
        await menu.send()
        await click(menu, "Page", user_id=100)
        await menu.current_view.push(_Deeper, StubInteraction(user_id=100))
        await click(menu.current_view, "Back", user_id=100)

        page = menu.current_view
        assert page.children[0].label == "On"
        assert page.message.embeds[0].title == "Page"


# // ========================================( V2: MenuLayoutView )======================================== // #


class TestAMenuNamesWhatItCannotFit:
    """A menu's own refusals name its categories, not trims that would drop a button."""

    @pytest.mark.parametrize("menu", [MenuView, MenuLayoutView], ids=["V1", "V2"])
    @pytest.mark.parametrize("key", ["descripton", "emoij", "rebiuld"])
    def test_a_misspelled_category_key_is_refused(self, menu, key):
        # The typo was read as a key of the caller's own, so the category showed no
        # description, no emoji, or the default rebuild, with nothing said.
        view = _DummySubView if menu is MenuView else _DummySubLayoutView
        with pytest.raises(TypeError, match=rf"categories\[0\] has the key '{key}'"):
            menu(categories=[{"label": "A", "view": view, key: "x"}])

    @pytest.mark.parametrize("returned", ["Hub", {"title": "Hub"}], ids=["text", "dict"])
    async def test_a_v1_hub_card_that_is_no_embed_names_the_hook(self, returned):
        """It reached discord.py's request builder, which raised naming neither."""

        class Hub(MenuView):
            def build_embed(self):
                return returned

        view = Hub(
            interaction=_make_interaction(), categories=[{"label": "A", "view": _DummySubView}]
        )
        refusal = r"Hub\.build_embed\(\) must return a discord\.Embed"
        # The send's first card, and every redraw after it.
        with pytest.raises(TypeError, match=refusal):
            await view._preload_send_content({})
        with pytest.raises(TypeError, match=refusal):
            view.build_ui()
        view.stop()

    async def test_a_v1_hub_card_may_be_several_embeds(self):
        class Hub(MenuView):
            def build_embed(self):
                return [discord.Embed(title="One"), discord.Embed(title="Two")]

        view = Hub(
            interaction=_make_interaction(), categories=[{"label": "A", "view": _DummySubView}]
        )
        sent = {}
        await view._preload_send_content(sent)
        assert [e.title for e in sent["embeds"]] == ["One", "Two"]
        view.stop()

    @pytest.mark.parametrize("menu", [MenuView, MenuLayoutView], ids=["V1", "V2"])
    def test_categories_in_the_class_body_are_refused_with_the_fix(self, menu):
        """The class body hid the categories property and the menu showed its Exit alone."""
        view = _DummySubView if menu is MenuView else _DummySubLayoutView
        hub = type("Hub", (menu,), {"categories": [{"label": "A", "view": view}]})
        with pytest.raises(TypeError, match=r"Hub\.categories is set in the class body"):
            hub(interaction=_make_interaction())

    def test_a_refused_menu_leaves_nothing_subscribed(self):
        """Even while the error is held: the init wrapper unsubscribes a view
        whose __init__ raised."""
        from cascadeui.state.singleton import get_store

        before = set(get_store()._view_subscriptions)
        with pytest.raises(ValueError) as held:
            MenuLayoutView(interaction=_make_interaction(), categories=[])
        assert set(get_store()._view_subscriptions) == before
        assert held.value is not None

    def test_a_key_of_the_callers_own_is_kept(self):
        view = MenuLayoutView(categories=[{"label": "A", "view": _DummySubLayoutView, "tag": 1}])
        assert view.categories[0]["tag"] == 1
        view.stop()

    def test_a_v2_menu_past_forty_components_names_the_categories(self):
        # Each default category is a Section (text and button), so the base advice to
        # show a Section without its accessory would drop the category's button.
        categories = [{"label": f"C{i}", "view": _DummySubLayoutView} for i in range(13)]
        with pytest.raises(ValueError) as caught:
            MenuLayoutView(categories=categories)
        message = str(caught.value)
        assert "pass fewer categories" in message
        assert "set auto_exit_button = False" in message
        assert "without its accessory" not in message


class TestMenuLayoutViewInit:
    """V2 MenuLayoutView initialization, validation, and category storage."""

    def test_creates_action_sections_from_categories(self):
        categories = [
            {
                "label": "Alpha",
                "description": "First category",
                "view": _DummySubLayoutView,
            },
            {
                "label": "Beta",
                "emoji": "\N{BELL}",
                "description": "Second category",
                "view": _DummySubLayoutView,
            },
        ]
        view = MenuLayoutView(interaction=_make_interaction(), categories=categories)

        # Should have header (empty) + 2 category items + exit button ActionRow
        assert len(view.children) >= 2

    def test_a_layout_menu_with_no_categories_is_refused(self):
        # It sent its Exit button alone.
        with pytest.raises(ValueError, match="MenuLayoutView was given no categories"):
            MenuLayoutView(interaction=_make_interaction(), categories=[])

    def test_auto_exit_button_added(self):
        view = MenuLayoutView(
            interaction=_make_interaction(),
            categories=[{"label": "A", "view": _DummySubLayoutView}],
        )
        # Walk all children to find the exit button
        found_exit = False
        for child in view.walk_children():
            if hasattr(child, "label") and child.label == "Exit":
                found_exit = True
                break
        assert found_exit

    def test_auto_exit_button_disabled(self):
        class NoExit(MenuLayoutView):
            auto_exit_button = False

        view = NoExit(
            interaction=_make_interaction(),
            categories=[{"label": "A", "view": _DummySubLayoutView}],
        )
        found_exit = False
        for child in view.walk_children():
            if hasattr(child, "label") and child.label == "Exit":
                found_exit = True
                break
        assert not found_exit

    def test_categories_property(self):
        cats = [{"label": "X", "view": _DummySubLayoutView}]
        view = MenuLayoutView(interaction=_make_interaction(), categories=cats)
        assert view.categories is cats


class TestCategoryRebuildIsChecked:
    """A category's ``rebuild`` is called with the destination on the click
    that pushes, so one that cannot take it raised from inside the
    navigation, naming no category; it is refused when the menu is built."""

    @pytest.mark.parametrize(
        "cls, target", [(MenuLayoutView, _DummySubLayoutView), (MenuView, _DummySubView)]
    )
    @pytest.mark.parametrize(
        "rebuild, shown",
        [(lambda: None, r"<lambda>\(\)"), ("build_ui", "of type str")],
        ids=["no-argument", "not-callable"],
    )
    def test_a_rebuild_that_cannot_take_the_view_is_refused(self, cls, target, rebuild, shown):
        categories = [{"label": "Stats", "view": target, "rebuild": rebuild}]
        with pytest.raises(
            TypeError, match=rf"category 'Stats' has 'rebuild' {shown}, which cannot be called"
        ):
            cls(interaction=_make_interaction(), categories=categories)

    @pytest.mark.parametrize(
        "cls, target, example",
        [
            (MenuLayoutView, _DummySubLayoutView, "lambda v: v.build_ui()"),
            (MenuView, _DummySubView, 'lambda v: {"embed": v.build_embed()}'),
        ],
        ids=["v2", "v1"],
    )
    def test_the_fix_shows_the_rebuild_for_the_menus_version(self, cls, target, example):
        """A V1 menu was shown the V2 example, whose rebuild ships no embed."""
        categories = [{"label": "Stats", "view": target, "rebuild": lambda: None}]
        with pytest.raises(TypeError) as caught:
            cls(interaction=_make_interaction(), categories=categories)

        assert f"Fix: accept the destination view ({example})" in str(caught.value)

    def test_the_shapes_a_push_can_call_are_accepted(self):
        """The guard must not cost what push(rebuild=) calls: one argument,
        an async one, or one with a defaulted second parameter."""

        async def load(view):
            return None

        categories = [
            {"label": "A", "view": _DummySubLayoutView, "rebuild": lambda v: v.build_ui()},
            {"label": "B", "view": _DummySubLayoutView, "rebuild": load},
            {"label": "C", "view": _DummySubLayoutView, "rebuild": lambda v, extra=None: None},
            {"label": "D", "view": _DummySubLayoutView, "rebuild": None},
        ]
        view = MenuLayoutView(interaction=_make_interaction(), categories=categories)
        assert len(view.categories) == 4
        view.stop()


class TestWhatOnLoadLoadsShowsFromTheFirstMessage:
    """A menu and a form draw when constructed, so their own load draws again
    after an ``on_load()`` override and keeps the draw only when it shows
    something new. A header reading what the override loaded sent "not
    loaded", and a value it filled in sent "Not set", until the next draw."""

    @staticmethod
    def _texts(view):
        return [c.content for c in view.walk_children() if isinstance(c, TextDisplay)]

    async def test_a_menu_header_reading_on_load_data_shows_it_on_the_first_send(self):
        class Lobby(MenuLayoutView):
            online = None

            async def on_load(self):
                self.online = 42

            def build_header(self):
                shown = "not loaded" if self.online is None else self.online
                return f"Players online: {shown}"

        view = Lobby(interaction=_make_interaction(), categories=_ONE_V2)
        await view.send()

        assert "Players online: 42" in self._texts(view)
        view.stop()

    async def test_a_form_value_filled_in_on_load_shows_on_the_first_send(self):
        class Profile(FormLayoutView):
            async def on_load(self):
                self.values["nickname"] = "Ada"

        view = Profile(
            interaction=_make_interaction(),
            fields=[{"id": "nickname", "type": "text", "label": "Nickname"}],
        )
        await view.send()

        assert any("Ada" in text for text in self._texts(view))
        view.stop()

    async def test_an_item_the_override_adds_stays_when_nothing_drawn_changed(self):
        class Hub(MenuLayoutView):
            async def on_load(self):
                self.add_item(TextDisplay("added in on_load"))

        view = Hub(interaction=_make_interaction(), categories=_ONE_V2)
        await view.send()

        assert "added in on_load" in self._texts(view)
        view.stop()

    async def test_a_menu_with_no_on_load_override_is_not_drawn_again(self):
        headers = []

        class Hub(MenuLayoutView):
            def build_header(self):
                headers.append(1)
                return []

        class LoadingHub(Hub):
            async def on_load(self):
                pass

        for cls in (Hub, LoadingHub):
            headers.clear()
            view = cls(interaction=_make_interaction(), categories=_ONE_V2)
            await view.send()
            view.stop()
            if cls is Hub:
                plain = len(headers)
        assert len(headers) == plain + 1


class TestMenuHeaderAndFooterTakeText:
    """The leaderboard's ``build_header()`` and ``build_footer()`` took text and
    showed it; the menu's, the same hooks by name, raised discord.py's
    'expected Item not str'."""

    def test_text_from_the_header_and_footer_shows_as_text(self):
        class Hub(MenuLayoutView):
            def build_header(self):
                return "## Settings"

            def build_footer(self):
                return ["-# One panel per person.", TextDisplay("Last line")]

        view = Hub(
            interaction=_make_interaction(),
            categories=[{"label": "A", "view": _DummySubLayoutView}],
        )
        top = view.children
        assert isinstance(top[0], TextDisplay) and top[0].content == "## Settings"
        assert [c.content for c in top[2:4]] == ["-# One panel per person.", "Last line"]
        view.stop()

    def test_a_tuple_or_generator_is_unpacked(self):
        """discord.py raised 'expected Item not tuple' for a returned tuple."""

        class Hub(MenuLayoutView):
            def build_header(self):
                return (TextDisplay("one"), "two")

            def build_footer(self):
                return (TextDisplay(c) for c in ("three", "four"))

        view = Hub(
            interaction=_make_interaction(),
            categories=[{"label": "A", "view": _DummySubLayoutView}],
        )
        top = view.children
        assert [top[0].content, top[1].content] == ["one", "two"]
        assert [c.content for c in top[3:5]] == ["three", "four"]
        view.stop()

    def test_anything_else_is_refused_naming_the_hook(self):
        class Hub(MenuLayoutView):
            def build_header(self):
                return 3

        with pytest.raises(
            TypeError, match=r"Hub\.build_header\(\) must return V2 components or strings, got int"
        ):
            Hub(
                interaction=_make_interaction(),
                categories=[{"label": "A", "view": _DummySubLayoutView}],
            )


class TestMenuLayoutViewStyles:
    """V2 MenuLayoutView button style validation and customization."""

    def test_default_style(self):
        assert MenuLayoutView.menu_style is discord.ButtonStyle.primary

    def test_custom_menu_style(self):
        class DangerMenu(MenuLayoutView):
            menu_style = discord.ButtonStyle.danger

        assert DangerMenu.menu_style is discord.ButtonStyle.danger

    def test_invalid_menu_style_raises(self):
        with pytest.raises(TypeError, match="must be a discord.ButtonStyle"):

            class BadMenu(MenuLayoutView):
                menu_style = "primary"


class TestMenuLayoutViewHooks:
    """V2 MenuLayoutView build_header/build_footer hooks and the deprecation
    shim for the underscore-prefixed pair."""

    def test_build_header_default_empty(self):
        view = MenuLayoutView(interaction=_make_interaction(), categories=_ONE_V2)
        assert view.build_header() == []

    def test_build_footer_default_empty(self):
        view = MenuLayoutView(interaction=_make_interaction(), categories=_ONE_V2)
        assert view.build_footer() == []

    def test_build_header_override(self):
        class HeaderMenu(MenuLayoutView):
            def build_header(self):
                return [TextDisplay("Header")]

        view = HeaderMenu(interaction=_make_interaction(), categories=_ONE_V2)
        header = view.build_header()
        assert len(header) == 1
        assert isinstance(header[0], TextDisplay)

    def test_build_footer_override(self):
        class FooterMenu(MenuLayoutView):
            def build_footer(self):
                return TextDisplay("Footer note")

        view = FooterMenu(interaction=_make_interaction(), categories=_ONE_V2)
        footer = view.build_footer()
        assert isinstance(footer, TextDisplay)

    async def test_on_category_selected_fires(self):
        hook_calls = []

        class TrackedMenu(MenuLayoutView):
            async def on_category_selected(self, category, index, interaction):
                hook_calls.append((category["label"], index))

        view = TrackedMenu(
            interaction=_make_interaction(),
            categories=[{"label": "Alpha", "view": _DummySubLayoutView}],
        )

        # Find the callback in the action_section's button
        callback = None
        for child in view.walk_children():
            if hasattr(child, "callback") and child.callback is not None:
                if hasattr(child, "label") and child.label == "Alpha":
                    callback = child.callback
                    break

        assert callback is not None, "Category button not found in component tree"

        with patch.object(view, "push", new_callable=AsyncMock):
            await callback(_make_interaction())

        assert hook_calls == [("Alpha", 0)]


class TestMenuLayoutViewBuildUi:
    """V2 MenuLayoutView card builder and header/footer hooks."""

    def test_build_ui_rebuilds_full_tree(self):
        view = MenuLayoutView(
            interaction=_make_interaction(),
            categories=[
                {"label": "A", "view": _DummySubLayoutView, "description": "First"},
                {"label": "B", "view": _DummySubLayoutView, "description": "Second"},
            ],
        )
        initial_count = len(view.children)

        # Rebuild
        view.build_ui()
        assert len(view.children) == initial_count

    def test_header_renders_above_categories(self):
        class OrderedMenu(MenuLayoutView):
            auto_exit_button = False

            def build_header(self):
                return [TextDisplay("HEADER")]

        view = OrderedMenu(
            interaction=_make_interaction(),
            categories=[{"label": "A", "view": _DummySubLayoutView}],
        )
        # First child should be the header TextDisplay
        assert isinstance(view.children[0], TextDisplay)
        assert view.children[0].content == "HEADER"

    def test_footer_renders_below_categories(self):
        class OrderedMenu(MenuLayoutView):
            auto_exit_button = False

            def build_footer(self):
                return [TextDisplay("FOOTER")]

        view = OrderedMenu(
            interaction=_make_interaction(),
            categories=[{"label": "A", "view": _DummySubLayoutView}],
        )
        # Last child should be the footer TextDisplay
        assert isinstance(view.children[-1], TextDisplay)
        assert view.children[-1].content == "FOOTER"


class TestMenuLayoutViewPush:
    """V2 MenuLayoutView category push callback wiring."""

    @staticmethod
    def _callback_for(view, label):
        for child in view.walk_children():
            if (
                getattr(child, "callback", None) is not None
                and getattr(child, "label", None) == label
            ):
                return child.callback
        raise AssertionError(f"no category button labelled {label!r}")

    async def test_v2_pattern_destination_gets_no_menu_rebuild(self):
        """A V2 pattern renders through on_load and defines no build_ui.

        The menu's fallback calls build_ui, so forcing it onto such a
        destination raised AttributeError on the click.
        """
        view = MenuLayoutView(
            interaction=_make_interaction(),
            categories=[{"label": "Form", "view": FormLayoutView}],
        )

        with patch.object(view, "push", new_callable=AsyncMock) as mock_push:
            await self._callback_for(view, "Form")(_make_interaction())

            _, kwargs = mock_push.call_args
            assert kwargs["rebuild"] is None

    async def test_plain_v2_destination_takes_the_menu_default(self):
        """A plain V2 view defines build_ui, so the menu's fallback fits it."""

        class _PlainPage(StatefulLayoutView):
            def build_ui(self):
                return None

        view = MenuLayoutView(
            interaction=_make_interaction(),
            categories=[{"label": "Plain", "view": _PlainPage}],
        )

        with patch.object(view, "push", new_callable=AsyncMock) as mock_push:
            await self._callback_for(view, "Plain")(_make_interaction())

            _, kwargs = mock_push.call_args
            page = _PlainPage()
            kwargs["rebuild"](page)
            assert page.nav_rebuild is MenuLayoutView.nav_rebuild

    async def test_push_callback_calls_push(self):
        view = MenuLayoutView(
            interaction=_make_interaction(),
            categories=[{"label": "Target", "view": _DummySubLayoutView}],
        )

        # Find the category button
        callback = None
        for child in view.walk_children():
            if hasattr(child, "callback") and child.callback is not None:
                if hasattr(child, "label") and child.label == "Target":
                    callback = child.callback
                    break

        assert callback is not None

        with patch.object(view, "push", new_callable=AsyncMock) as mock_push:
            interaction = _make_interaction()
            await callback(interaction)

            mock_push.assert_called_once()
            args, kwargs = mock_push.call_args
            assert args[0] is _DummySubLayoutView
            assert args[1] is interaction
            # Inherits nav_rebuild from MenuLayoutView, as the V1 sibling does.
            assert kwargs["rebuild"] is None

    async def test_custom_rebuild_per_category(self):
        custom_rebuild = MagicMock()
        view = MenuLayoutView(
            interaction=_make_interaction(),
            categories=[
                {"label": "A", "view": _DummySubLayoutView, "rebuild": custom_rebuild},
            ],
        )

        callback = None
        for child in view.walk_children():
            if hasattr(child, "callback") and child.callback is not None:
                if hasattr(child, "label") and child.label == "A":
                    callback = child.callback
                    break

        with patch.object(view, "push", new_callable=AsyncMock) as mock_push:
            await callback(_make_interaction())

            _, kwargs = mock_push.call_args
            assert kwargs["rebuild"] is custom_rebuild


class TestMenuViewInitialRender:
    """The hub card ships without the caller passing it explicitly."""

    async def test_send_ships_build_embed_by_default(self):
        """build_embed() is the menu's render; send() supplies it.

        Callers previously wrote send(embed=view.build_embed()) at every call
        site. The library owns that now; an explicit embed still wins.
        """
        interaction = _make_interaction()
        view = MenuView(
            interaction=interaction,
            categories=[{"label": "One", "view": _DummySubView}],
        )

        await view.send()

        embed = interaction.response.send_message.call_args.kwargs.get("embed")
        assert embed is not None

    async def test_explicit_embed_wins(self):
        """The pre-existing send(embed=...) call shape is unchanged."""
        interaction = _make_interaction()
        view = MenuView(
            interaction=interaction,
            categories=[{"label": "One", "view": _DummySubView}],
        )

        await view.send(embed=discord.Embed(title="Caller"))

        embed = interaction.response.send_message.call_args.kwargs.get("embed")
        assert embed.title == "Caller"

    async def test_explicit_embeds_win(self):
        """The hub card was added beside them, and discord.py refuses ``embed``
        and ``embeds`` together."""
        interaction = _make_interaction()
        view = MenuView(
            interaction=interaction,
            categories=[{"label": "One", "view": _DummySubView}],
        )
        mine = [discord.Embed(title="Caller")]

        await view.send(embeds=mine)

        sent = interaction.response.send_message.call_args.kwargs
        assert sent["embeds"] is mine
        assert "embed" not in sent


# // ========================================( Menu fallback beyond the push )======================================== // #


class TestMenuFallbackOutlivesThePush:
    """A destination the menu renders with its own fallback keeps it.

    The fallback reached only the push it was passed to, so a pop back to
    the destination rebuilt it from its class, which names no render, and
    shipped the child's content under the destination's buttons.
    """

    async def test_a_pop_back_to_a_plain_v1_destination_ships_its_embed(self):
        class _Dest(StatefulView):
            def build_embed(self):
                return discord.Embed(title="Dest")

        class _Child(StatefulView):
            nav_rebuild = staticmethod(lambda v: {"embed": discord.Embed(title="Child")})

        interaction = _make_interaction(user_id=1, guild_id=2)
        menu = MenuView(interaction=interaction, categories=[{"label": "Dest", "view": _Dest}])
        await menu.send()
        # The views hand this message down the chain, so hold on to it.
        message = menu._message
        edits = (
            message.edit,
            interaction.response.edit_message,
            interaction.edit_original_response,
        )
        await menu._category_buttons[0].original_callback(interaction)
        child = await menu._successor.push(_Child)
        for edit in edits:
            edit.reset_mock()

        restored = await child.pop()

        assert isinstance(restored, _Dest)
        shipped = [c.kwargs.get("embed") for edit in edits for c in edit.call_args_list]
        assert [e.title for e in shipped if e is not None] == ["Dest"]

    async def test_the_destination_gives_its_embed_to_its_own_redraws(self):
        class _Dest(StatefulView):
            def build_embed(self):
                return discord.Embed(title="Dest")

        interaction = _make_interaction(user_id=1, guild_id=2)
        menu = MenuView(interaction=interaction, categories=[{"label": "Dest", "view": _Dest}])
        await menu.send()
        await menu._category_buttons[0].original_callback(interaction)
        dest = menu._successor
        # What a push from it that failed leaves owed.
        owe_redraw(dest)

        content, _ = await dest._reclaim_content()

        assert content["embed"].title == "Dest"

    async def test_a_pop_back_to_a_plain_v2_destination_rebuilds_its_tree(self):
        class _Dest(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(Container(TextDisplay("dest")))

        class _Child(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.add_item(Container(TextDisplay("child")))

        interaction = _make_interaction(user_id=1, guild_id=2)
        menu = MenuLayoutView(
            interaction=interaction, categories=[{"label": "Dest", "view": _Dest}]
        )
        await menu.send()
        button = next(c for c in menu.walk_children() if getattr(c, "label", None) == "Dest")
        await button.original_callback(interaction)
        child = await menu._successor.push(_Child)

        restored = await child.pop()

        assert isinstance(restored, _Dest)
        texts = [c.content for c in restored.walk_children() if isinstance(c, TextDisplay)]
        assert "dest" in texts


class TestACategoryHookCanKeepTheMenu:
    """on_category_selected returning False keeps the menu and opens nothing.

    Raising was the only way to refuse a category, and the person then got
    on_error's reply in place of the guard's own.
    """

    @staticmethod
    async def _sent(menu_cls, dest):
        interaction = _make_interaction(user_id=1, guild_id=2)
        menu = menu_cls(interaction=interaction, categories=[{"label": "Dest", "view": dest}])
        await menu.send()
        button = next(c for c in menu.walk_children() if getattr(c, "label", None) == "Dest")
        return menu, button

    @staticmethod
    def _v2_dest():
        class _Dest(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(Container(TextDisplay("dest")))

        return _Dest

    async def test_false_keeps_the_menu_and_answers_the_click(self):
        class _Guarded(MenuLayoutView):
            async def on_category_selected(self, category, index, interaction):
                return False

        menu, button = await self._sent(_Guarded, self._v2_dest())
        click = _make_interaction(user_id=1, guild_id=2)

        with patch.object(menu, "on_error", new_callable=AsyncMock) as on_error:
            await menu._scheduled_task(button, click)

        assert menu._successor is None
        assert not menu._closed()
        on_error.assert_not_called()
        # Nothing replied, so the library acknowledged the click.
        assert click.response.type is discord.InteractionResponseType.deferred_message_update

    async def test_a_reply_from_the_hook_answers_the_click(self):
        class _Guarded(MenuLayoutView):
            async def on_category_selected(self, category, index, interaction):
                await self.respond(interaction, "Finish setup first")
                return False

        menu, button = await self._sent(_Guarded, self._v2_dest())
        click = _make_interaction(user_id=1, guild_id=2)

        await menu._scheduled_task(button, click)

        assert menu._successor is None
        assert click.response.send_message.call_args.args == ("Finish setup first",)
        click.response.defer.assert_not_called()

    async def test_a_plain_def_returning_false_keeps_the_menu(self):
        class _Dest(StatefulView):
            def build_embed(self):
                return discord.Embed(title="Dest")

        class _Guarded(MenuView):
            def on_category_selected(self, category, index, interaction):
                return False

        menu, button = await self._sent(_Guarded, _Dest)
        click = _make_interaction(user_id=1, guild_id=2)

        with patch.object(menu, "on_error", new_callable=AsyncMock) as on_error:
            await menu._scheduled_task(button, click)

        assert menu._successor is None
        # Awaiting the hook's False raises, and on_error would take the click.
        on_error.assert_not_called()
        assert click.response.type is discord.InteractionResponseType.deferred_message_update

    async def test_a_hook_returning_nothing_still_opens_the_category(self):
        seen = []

        class _Tracked(MenuLayoutView):
            async def on_category_selected(self, category, index, interaction):
                seen.append(category["label"])

        dest = self._v2_dest()
        menu, button = await self._sent(_Tracked, dest)

        await menu._scheduled_task(button, _make_interaction(user_id=1, guild_id=2))

        assert seen == ["Dest"]
        assert isinstance(menu._successor, dest)


# // ========================================( categories= read once )======================================== // #


class TestCategoriesGivenAsAGenerator:
    """``categories=`` from a generator is read once and kept as a list.

    The menu took only a list or tuple, and the kwargs snapshot would have
    held the spent generator for the ``pop()`` rebuild.
    """

    @pytest.mark.parametrize(
        "cls, sub",
        [(MenuView, _DummySubView), (MenuLayoutView, _DummySubLayoutView)],
        ids=["V1", "V2"],
    )
    def test_the_menu_and_its_rebuild_read_every_category(self, cls, sub):
        view = cls(
            interaction=_make_interaction(),
            categories=({"label": n, "view": sub} for n in "AB"),
        )
        assert [c["label"] for c in view.categories] == ["A", "B"]

        rebuilt = cls(interaction=_make_interaction(), **view._init_kwargs)
        assert [c["label"] for c in rebuilt.categories] == ["A", "B"]

    def test_a_list_is_kept_as_given(self):
        categories = [{"label": "A", "view": _DummySubLayoutView}]
        view = MenuLayoutView(interaction=_make_interaction(), categories=categories)
        assert view._init_kwargs["categories"] is categories
