"""Tests for the theming system."""

import discord
import pytest

from cascadeui.theming.context import get_current_theme
from cascadeui.theming.core import (
    Theme,
    get_default_theme,
    get_theme,
    register_theme,
    set_default_theme,
)
from cascadeui.views.layout import StatefulLayoutView
from cascadeui.views.view import StatefulView


@pytest.fixture(autouse=True)
def reset_themes():
    """Empty the global theme registry for each test, then put back what it held.

    Clearing it afterwards left later tests on the worker without the built-in
    themes registered at import.
    """
    from cascadeui.theming import core

    themes, default = dict(core._themes), core._default_theme
    core._themes.clear()
    core._default_theme = None
    yield
    core._themes.clear()
    core._themes.update(themes)
    core._default_theme = default


class TestTheme:
    """Theme stores styles, applies them to embeds, and falls back for missing keys."""

    def test_theme_has_default_colors(self):
        t = Theme("test")
        assert t.get_style("primary_color") is not None
        assert t.get_style("success_color") is not None

    def test_theme_custom_styles_override_defaults(self):
        t = Theme("custom", {"primary_color": discord.Color.purple()})
        assert t.get_style("primary_color") == discord.Color.purple()

    def test_apply_to_embed_sets_color(self):
        t = Theme("test", {"primary_color": discord.Color.red()})
        embed = discord.Embed(title="Hello")
        t.apply_to_embed(embed)
        assert embed.color == discord.Color.red()

    def test_get_style_returns_default_for_missing_key(self):
        t = Theme("test")
        assert t.get_style("nonexistent", "fallback") == "fallback"

    def test_apply_to_embed_twice_prefixes_the_emoji_once(self):
        """A view that keeps one embed and themes it on every render."""
        t = Theme("night", {"header_emoji": "\N{CRESCENT MOON}"})
        embed = discord.Embed(title="Dashboard")
        t.apply_to_embed(embed)
        t.apply_to_embed(embed)
        assert embed.title == "\N{CRESCENT MOON} Dashboard"

    def test_a_name_left_out_is_refused(self):
        """Theme({...}) built a theme of default colours named by the dict."""
        with pytest.raises(TypeError, match=r"Theme name must be a str; got dict"):
            Theme({"primary_color": 0x123456})

    @pytest.mark.parametrize("name", ["", "   "], ids=["empty", "spaces"])
    def test_an_empty_name_is_refused(self, name):
        with pytest.raises(ValueError, match="Theme name must not be empty"):
            Theme(name)

    def test_styles_that_are_not_a_mapping_are_refused_even_when_falsy(self):
        """styles=0 read as no styles."""
        with pytest.raises(TypeError, match=r"Theme 't' styles must be a mapping"):
            Theme("t", 0)

    @pytest.mark.parametrize("styles", ["", b""], ids=["str", "bytes"])
    def test_empty_text_is_refused_as_styles(self, styles):
        """An empty str iterated as zero pairs and built a theme of default colours."""
        with pytest.raises(TypeError, match=r"Theme 't' styles must be a mapping"):
            Theme("t", styles)

    def test_empty_pairs_are_no_styles(self):
        assert Theme("t", []).get_style("primary_color") == discord.Colour.blue()

    def test_empty_styles_build_the_defaults(self):
        assert Theme("t", {}).get_style("separator_spacing") == "small"
        assert Theme("t", []).get_style("separator_spacing") == "small"

    @pytest.mark.parametrize("value", ["Large", "big", ""], ids=["Large", "big", "empty"])
    def test_a_separator_spacing_other_than_small_or_large_is_refused(self, value):
        """divider() reads "large" exactly; "Large" rendered small."""
        with pytest.raises(
            ValueError, match=r"Theme 't' styles\['separator_spacing'\] must be 'small' or 'large'"
        ):
            Theme("t", {"separator_spacing": value})

    def test_a_separator_spacing_that_is_not_text_is_refused(self):
        with pytest.raises(TypeError, match=r"must be 'small' or 'large'; got bool"):
            Theme("t", {"separator_spacing": True})

    @pytest.mark.parametrize(
        "key, meant",
        [
            ("accent_color", "accent_colour"),
            ("primary_colour", "primary_color"),
            ("header_emojis", "header_emoji"),
            ("seperator_spacing", "separator_spacing"),
        ],
    )
    def test_a_style_key_a_letter_or_two_off_a_read_key_is_refused(self, key, meant):
        """accent_color was kept as a key of the caller's own, and cards took the default accent."""
        with pytest.raises(
            TypeError,
            match=rf"Theme 't' styles has the key '{key}', which is not read\. "
            rf"Did you mean '{meant}'\?",
        ):
            Theme("t", {key: "x"})

    def test_a_misspelled_key_in_pairs_is_refused(self):
        with pytest.raises(TypeError, match=r"Did you mean 'accent_colour'\?"):
            Theme("t", [("accent_color", 0xFF0000)])

    @pytest.mark.parametrize(
        "key", ["primary_color_dark", "accent_colour_hover", "warning_color", "border_color"]
    )
    def test_a_key_of_your_own_is_kept(self, key):
        """A variant of a read key scores as close as a typo, and is the caller's own."""
        t = Theme("t", {key: 0x123456})
        assert t.get_style(key) == 0x123456
        assert t.get_style("accent_colour") == discord.Colour.blue()


class TestThemeRegistry:
    """Global theme registry: register, retrieve, and set default theme."""

    def test_register_and_retrieve(self):
        t = Theme("my_theme")
        register_theme(t)
        assert get_theme("my_theme") is t

    def test_get_unknown_theme_returns_none(self):
        assert get_theme("unknown") is None

    def test_set_default_theme(self):
        t = Theme("default")
        register_theme(t)
        assert set_default_theme("default") is True
        assert get_default_theme() is t

    def test_set_default_unknown_name_raises_naming_the_registered_ones(self):
        """A typo at startup stops the start instead of leaving every panel on
        the default."""
        register_theme(Theme("dark"))
        with pytest.raises(
            ValueError, match=r"no theme named 'drak' is registered \(registered: 'dark'\)"
        ):
            set_default_theme("drak")
        assert get_default_theme() is None

    def test_set_default_takes_a_theme_and_registers_it(self):
        brand = Theme("brand")
        assert set_default_theme(brand) is True
        assert get_default_theme() is brand
        assert get_theme("brand") is brand

    def test_set_default_refuses_what_is_neither_a_name_nor_a_theme(self):
        with pytest.raises(TypeError, match=r"takes a theme's name or a Theme; got int"):
            set_default_theme(5)

    def test_register_theme_refuses_a_name(self):
        with pytest.raises(TypeError, match=r"register_theme\(\) takes a Theme; got str"):
            register_theme("dark")

    def test_registering_the_defaults_name_moves_the_default(self):
        set_default_theme(Theme("default"))
        replacement = Theme("default", {"primary_color": discord.Color.red()})
        register_theme(replacement)
        assert get_default_theme() is replacement

    def test_registering_another_name_leaves_the_default(self):
        default = Theme("default")
        set_default_theme(default)
        register_theme(Theme("dark"))
        assert get_default_theme() is default


class TestThemeContext:
    """Theme context propagation via build_ui wrapping."""

    def test_sync_build_ui_sets_context(self):
        """build_ui can read the theme context during execution."""
        red = Theme("red", {"accent_colour": discord.Color.red()})
        captured = {}

        class MyView(StatefulLayoutView):
            theme = red

            def build_ui(self):
                captured["theme"] = get_current_theme()

        view = MyView(user_id=1)
        view.build_ui()
        assert captured["theme"] is red

    def test_context_resets_after_build_ui(self):
        """Theme context is None outside build_ui execution."""
        red = Theme("red", {"accent_colour": discord.Color.red()})

        class MyView(StatefulLayoutView):
            theme = red

            def build_ui(self):
                pass

        view = MyView(user_id=1)
        view.build_ui()
        assert get_current_theme() is None

    async def test_async_build_ui_sets_context(self):
        """Async build_ui can read the theme context during execution."""
        red = Theme("red", {"accent_colour": discord.Color.red()})
        captured = {}

        class MyView(StatefulLayoutView):
            theme = red

            async def build_ui(self):
                captured["theme"] = get_current_theme()

        view = MyView(user_id=1)
        await view.build_ui()
        assert captured["theme"] is red

    async def test_async_context_resets_after_build_ui(self):
        """Theme context resets after async build_ui completes."""
        red = Theme("red", {"accent_colour": discord.Color.red()})

        class MyView(StatefulLayoutView):
            theme = red

            async def build_ui(self):
                pass

        view = MyView(user_id=1)
        await view.build_ui()
        assert get_current_theme() is None

    def test_context_none_outside_build_ui(self):
        """get_current_theme returns None when no view is building."""
        assert get_current_theme() is None


class TestClassLevelTheme:
    """Class-level theme attribute configuration."""

    def test_class_theme_preserved_without_kwarg(self):
        """Class-level theme attribute is not overridden by missing kwarg."""
        red = Theme("red", {"accent_colour": discord.Color.red()})

        class MyView(StatefulLayoutView):
            theme = red

        view = MyView(user_id=1)
        assert view.theme is red

    def test_kwarg_theme_overrides_class_level(self):
        """Explicit theme= kwarg takes precedence over class attribute."""
        red = Theme("red", {"accent_colour": discord.Color.red()})
        blue = Theme("blue", {"accent_colour": discord.Color.blue()})

        class MyView(StatefulLayoutView):
            theme = red

        view = MyView(user_id=1, theme=blue)
        assert view.theme is blue

    def test_no_class_no_kwarg_gives_none(self):
        """Views with no class-level theme and no kwarg get theme=None."""

        class MyView(StatefulLayoutView):
            pass

        view = MyView(user_id=1)
        assert view.theme is None

    def test_get_theme_falls_back_to_default(self):
        """get_theme() returns default theme when no per-view theme."""
        default = Theme("default")
        register_theme(default)
        set_default_theme("default")

        class MyView(StatefulLayoutView):
            pass

        view = MyView(user_id=1)
        assert view.get_theme() is default


class TestThemeValidation:
    """__init_subclass__ validation of theme attribute."""

    def test_string_theme_raises_type_error(self):
        with pytest.raises(TypeError, match="must be a Theme instance"):

            class BadView(StatefulLayoutView):
                theme = "dark"

    def test_int_theme_raises_type_error(self):
        with pytest.raises(TypeError, match="must be a Theme instance"):

            class BadView(StatefulLayoutView):
                theme = 42

    def test_none_theme_allowed(self):
        class GoodView(StatefulLayoutView):
            theme = None

    def test_theme_instance_allowed(self):
        t = Theme("valid")

        class GoodView(StatefulLayoutView):
            theme = t

    @pytest.mark.parametrize("base", [StatefulLayoutView, StatefulView], ids=["V2", "V1"])
    def test_a_theme_kwarg_that_is_not_a_theme_is_refused_at_construction(self, base):
        """theme="dark" failed the first send with an AttributeError on get_style."""
        with pytest.raises(
            TypeError, match=r"\(theme=\) must be a Theme instance or None, got str"
        ):
            base(theme="dark")


class TestThemeColourCoercion:
    """Colour styles are coerced at construction so every reader sees one type.

    ``accent_colour`` defaults to ``primary_color``, and a themed card takes
    its accent from the theme, so one hex literal declared here reaches every
    themed Container in an app.
    """

    def test_int_primary_colour_is_coerced(self):
        theme = Theme("brand", styles={"primary_color": 0xD4AF37})

        assert theme.get_style("primary_color") == discord.Colour(0xD4AF37)

    def test_the_derived_accent_is_coerced_too(self):
        theme = Theme("brand", styles={"primary_color": 0xD4AF37})

        assert theme.get_style("accent_colour") == discord.Colour(0xD4AF37)

    def test_an_explicit_int_accent_is_coerced(self):
        theme = Theme("brand", styles={"accent_colour": 0xD4AF37})

        assert theme.get_style("accent_colour") == discord.Colour(0xD4AF37)

    def test_non_colour_styles_are_left_alone(self):
        theme = Theme("brand", styles={"footer_text": "hi", "separator_spacing": "large"})

        assert theme.get_style("footer_text") == "hi"
        assert theme.get_style("separator_spacing") == "large"

    def test_a_string_colour_is_rejected_naming_the_theme(self):
        with pytest.raises(TypeError, match=r"Theme 'brand' styles\['primary_color'\]"):
            Theme("brand", styles={"primary_color": "#D4AF37"})


class TestBuilderThemeFallback:
    """card() and stats_card() read theme context as color fallback."""

    def test_card_uses_theme_accent_when_no_color(self):
        """card() picks up accent_colour from theme context."""
        from cascadeui.components.patterns.v2 import card
        from cascadeui.theming.context import theme_context

        red = Theme("red", {"accent_colour": discord.Color.red()})
        with theme_context(red):
            c = card("test")
            assert c.accent_colour == discord.Color.red()

    def test_card_explicit_color_overrides_theme(self):
        """Explicit color= on card() takes precedence over theme context."""
        from cascadeui.components.patterns.v2 import card
        from cascadeui.theming.context import theme_context

        red = Theme("red", {"accent_colour": discord.Color.red()})
        with theme_context(red):
            c = card("test", color=discord.Color.green())
            assert c.accent_colour == discord.Color.green()

    def test_card_no_theme_no_color_gives_none(self):
        """card() with no theme context and no color= gives None accent."""
        from cascadeui.components.patterns.v2 import card

        c = card("test")
        assert c.accent_colour is None

    def test_stats_card_uses_theme_accent(self):
        """stats_card() picks up accent_colour from theme context."""
        from cascadeui.components.patterns.v2 import stats_card
        from cascadeui.theming.context import theme_context

        red = Theme("red", {"accent_colour": discord.Color.red()})
        with theme_context(red):
            c = stats_card("Title", {"A": 1})
            assert c.accent_colour == discord.Color.red()

    def test_build_ui_propagates_to_card(self):
        """card() called inside build_ui() automatically gets theme color."""
        from cascadeui.components.patterns.v2 import card

        red = Theme("red", {"accent_colour": discord.Color.red()})
        captured = {}

        class MyView(StatefulLayoutView):
            theme = red

            def build_ui(self):
                captured["container"] = card("test")

        view = MyView(user_id=1)
        view.build_ui()
        assert captured["container"].accent_colour == discord.Color.red()


class TestThemeResolutionSeams:
    """theme_context() provider seams + the late-resolution backstop."""

    def test_theme_context_sets_and_resets(self):
        from cascadeui.theming.context import _rendering_view, theme_context

        red = Theme("red", {"accent_colour": discord.Color.red()})
        view = object()
        assert get_current_theme() is None
        with theme_context(red, view=view):
            assert get_current_theme() is red
            assert _rendering_view() is view
        assert get_current_theme() is None
        assert _rendering_view() is None

    def test_theme_context_resets_on_exception(self):
        from cascadeui.theming.context import _rendering_view, theme_context

        red = Theme("red")
        with pytest.raises(RuntimeError):
            with theme_context(red, view=object()):
                raise RuntimeError("boom")
        assert get_current_theme() is None
        assert _rendering_view() is None

    def test_theme_context_names_no_view_unless_given_one(self):
        """Code outside a view's render enters it with the theme alone, as it always could."""
        from cascadeui.theming.context import _rendering_view, theme_context

        red = Theme("red")
        with theme_context(red):
            assert get_current_theme() is red
            assert _rendering_view() is None

    async def test_on_load_runs_inside_theme_context(self):
        """on_load builds get the ambient theme, matching build_ui."""
        from cascadeui.components.patterns.v2 import card

        red = Theme("red", {"accent_colour": discord.Color.red()})
        captured = {}

        class PreloadView(StatefulLayoutView):
            theme = red

            async def on_load(self):
                captured["container"] = card("test")

        view = PreloadView(user_id=1)
        await view.on_load()
        assert captured["container"].accent_colour == discord.Color.red()

    def test_backstop_resolves_marked_container_built_anywhere(self):
        """A card() built with no context and no color renders themed once
        the view's resolution seam runs -- the tree's build site no longer
        matters.
        """
        from cascadeui.components.patterns.v2 import card

        orphan = card("built at module level")
        assert orphan.accent_colour is None

        red = Theme("red", {"accent_colour": discord.Color.red()})

        class Host(StatefulLayoutView):
            theme = red

        view = Host(user_id=1)
        view.add_item(orphan)
        view._apply_theme_defaults()
        assert orphan.accent_color == discord.Color.red()

    def test_backstop_never_touches_explicit_color(self):
        from cascadeui.components.patterns.v2 import card

        pinned = card("explicit", color=discord.Color.green())

        red = Theme("red", {"accent_colour": discord.Color.red()})

        class Host(StatefulLayoutView):
            theme = red

        view = Host(user_id=1)
        view.add_item(pinned)
        view._apply_theme_defaults()
        assert pinned.accent_color == discord.Color.green()

    def test_backstop_follows_runtime_theme_switch(self):
        """Marked containers re-resolve against the live theme, so a theme
        change lands on the next resolution pass instead of staying baked.
        """
        from cascadeui.components.patterns.v2 import card

        red = Theme("red", {"accent_colour": discord.Color.red()})
        blue = Theme("blue", {"accent_colour": discord.Color.blue()})

        class Host(StatefulLayoutView):
            theme = red

        view = Host(user_id=1)
        managed = card("managed")
        view.add_item(managed)
        view._apply_theme_defaults()
        assert managed.accent_color == discord.Color.red()

        view.theme = blue
        view._apply_theme_defaults()
        assert managed.accent_color == discord.Color.blue()

    def test_divider_and_gap_follow_theme_spacing(self):
        from discord import SeparatorSpacing

        from cascadeui.components.patterns.v2 import divider, gap
        from cascadeui.theming.context import theme_context

        roomy = Theme("roomy", {"separator_spacing": "large"})
        with theme_context(roomy, view=None):
            assert divider().spacing == SeparatorSpacing.large
            assert gap().spacing == SeparatorSpacing.large
            # Explicit values win over the theme.
            assert divider(large=False).spacing == SeparatorSpacing.small
        # Outside a theme context the default stays small.
        assert divider().spacing == SeparatorSpacing.small

    async def test_separators_built_anywhere_follow_the_view_at_send(self):
        """Only cards had the backstop: a divider built outside any view stayed
        small under a large theme."""
        from discord import SeparatorSpacing
        from helpers import make_interaction

        from cascadeui.components.patterns.v2 import card, divider, gap

        loose, pinned, hidden = divider(), divider(large=False), gap()
        nested = card("in a card", loose)

        class Roomy(StatefulLayoutView):
            theme = Theme("roomy", {"separator_spacing": "large"})

            def build_ui(self):
                self.clear_items()
                self.add_item(nested)
                self.add_item(pinned)
                self.add_item(hidden)

        view = Roomy(interaction=make_interaction(user_id=1))
        await view.send()
        assert loose.spacing == SeparatorSpacing.large
        assert hidden.spacing == SeparatorSpacing.large
        assert pinned.spacing == SeparatorSpacing.small

    async def test_separators_follow_a_runtime_theme_change(self):
        from discord import SeparatorSpacing
        from helpers import make_interaction

        from cascadeui.components.patterns.v2 import divider

        class Host(StatefulLayoutView):
            theme = Theme("roomy", {"separator_spacing": "large"})

            def build_ui(self):
                self.clear_items()
                self.line = divider()
                self.add_item(self.line)

        view = Host(interaction=make_interaction(user_id=1))
        await view.send()
        assert view.line.spacing == SeparatorSpacing.large
        view.theme = Theme("tight")
        await view.refresh()
        assert view.line.spacing == SeparatorSpacing.small


class TestFormattersRunInTheTheme:
    """Every paginator formatter runs inside the view's theme, as builders do."""

    @staticmethod
    def _recorder():
        seen = []

        def formatter(chunk):
            seen.append(getattr(get_current_theme(), "name", None))
            return f"{chunk}"

        return seen, formatter

    @pytest.mark.parametrize("pattern", ["PaginatedLayoutView", "PaginatedView"])
    async def test_from_data_formats_inside_the_class_theme(self, pattern):
        import cascadeui

        seen, formatter = self._recorder()
        night = Theme("night")
        cls = type("Pages", (getattr(cascadeui, pattern),), {"theme": night})
        await cls.from_data(list(range(4)), per_page=2, formatter=formatter)
        assert seen == ["night", "night"]

    async def test_from_data_formats_inside_a_theme_passed_to_it(self):
        from cascadeui import PaginatedLayoutView

        seen, formatter = self._recorder()
        await PaginatedLayoutView.from_data(
            [1], per_page=1, formatter=formatter, theme=Theme("passed")
        )
        assert seen == ["passed"]

    async def test_from_data_formats_inside_the_global_default(self):
        from cascadeui import PaginatedLayoutView

        set_default_theme(Theme("house"))
        seen, formatter = self._recorder()
        await PaginatedLayoutView.from_data([1], per_page=1, formatter=formatter)
        assert seen == ["house"]

    async def test_from_data_leaves_an_overridden_get_theme_unread(self):
        """The override may read what the view holds, and the view does not exist yet."""
        from cascadeui import PaginatedLayoutView

        class Dynamic(PaginatedLayoutView):
            def get_theme(self):
                return Theme("from_state")

        seen, formatter = self._recorder()
        await Dynamic.from_data([1], per_page=1, formatter=formatter)
        assert seen == [None]

    async def test_refresh_data_formats_inside_the_views_own_get_theme(self):
        from helpers import make_interaction

        from cascadeui import PaginatedLayoutView

        class Dynamic(PaginatedLayoutView):
            def get_theme(self):
                return Theme("from_state")

        seen, formatter = self._recorder()
        view = await Dynamic.from_data(
            [1], per_page=1, formatter=formatter, interaction=make_interaction(user_id=1)
        )
        await view.send()
        seen.clear()
        await view.refresh_data([1, 2])
        assert seen == ["from_state", "from_state"]

    async def test_a_cursor_page_turn_formats_inside_the_theme(self):
        """The first page formatted inside on_load()'s theme; a turned page did not."""
        from helpers import make_interaction

        from cascadeui import PaginatedLayoutView

        class Pages(PaginatedLayoutView):
            theme = Theme("night")

        async def fetch(offset, limit):
            return list(range(offset, offset + limit))

        seen, formatter = self._recorder()
        view = Pages.from_cursor(
            fetch, total=6, per_page=3, formatter=formatter, interaction=make_interaction(user_id=1)
        )
        await view.send()
        await view._go_to_page(1)
        assert seen == ["night", "night"]


class TestAConstructorDrawsInTheClassTheme:
    """The paginator with pages, the form, and the menu draw in ``__init__``.

    They read ``get_theme()`` there, so an override reading a field set after
    ``super().__init__()`` raised from the constructor. They now draw in the
    class's theme, and the cards take the view's own at the send.
    """

    GOLD = discord.Color.gold()

    @staticmethod
    def _built(name):
        import cascadeui

        class Sub(StatefulLayoutView):
            pass

        kwargs = {
            "PaginatedLayoutView": {"pages": ["a", "b"]},
            "FormLayoutView": {"fields": [{"id": "a", "type": "boolean", "label": "A"}]},
            "MenuLayoutView": {"categories": [{"label": "A", "view": Sub}]},
        }[name]
        return getattr(cascadeui, name), kwargs

    @pytest.mark.parametrize("name", ["PaginatedLayoutView", "FormLayoutView", "MenuLayoutView"])
    async def test_a_get_theme_reading_a_late_field_constructs_and_sends_in_it(self, name):
        from discord.ui import Container
        from helpers import make_interaction

        base, kwargs = self._built(name)
        gold = self.GOLD

        class Late(base):
            def __init__(self, **kw):
                super().__init__(**kw)
                self.palette = Theme("late", {"accent_colour": gold})

            def get_theme(self):
                return self.palette

        view = Late(interaction=make_interaction(user_id=1), **kwargs)
        await view.send()
        cards = [item for item in view.children if isinstance(item, Container)]
        assert cards and all(card.accent_colour == gold for card in cards)

    @pytest.mark.parametrize("name", ["PaginatedLayoutView", "FormLayoutView", "MenuLayoutView"])
    def test_a_class_theme_still_draws_at_construction(self, name):
        from discord.ui import Container
        from helpers import make_interaction

        base, kwargs = self._built(name)
        cls = type("Themed", (base,), {"theme": Theme("gold", {"accent_colour": self.GOLD})})
        view = cls(interaction=make_interaction(user_id=1), **kwargs)
        cards = [item for item in view.children if isinstance(item, Container)]
        assert cards and all(card.accent_colour == self.GOLD for card in cards)

    async def test_a_render_after_construction_reads_get_theme(self):
        from helpers import make_interaction

        from cascadeui import PaginatedLayoutView

        seen = []

        def page():
            seen.append(getattr(get_current_theme(), "name", None))
            return "a"

        class Late(PaginatedLayoutView):
            def __init__(self, **kw):
                super().__init__(**kw)
                self.palette = Theme("late")

            def get_theme(self):
                return self.palette

        view = Late(pages=[page, page], interaction=make_interaction(user_id=1))
        await view.send()
        seen.clear()
        await view._go_to_page(1)
        assert seen == ["late"]


# // ========================================( Selector theme key )======================================== // #


class TestSelectorCarriesTheme:
    """A view's theme rides its state selector, so a theme change is never
    filtered out by a selector that only tracks the view's own content."""

    @staticmethod
    def _view(selector_value, theme_name):
        """A view whose selector ignores the theme and whose theme is dynamic.

        Mirrors the shape that produced the bug: a settings sub-page tracking
        only its own toggles, painting itself with a theme resolved from state.
        """
        register_theme(Theme("dusk", {"accent_colour": discord.Color.purple()}))
        register_theme(Theme("dawn", {"accent_colour": discord.Color.gold()}))

        class _V(StatefulView):
            def state_selector(self, state):
                return selector_value

            def get_theme(self):
                return get_theme(theme_name[0]) or super().get_theme()

        return _V()

    def test_theme_key_reflects_the_resolved_theme(self):
        name = ["dusk"]
        view = self._view("static", name)
        assert view._theme_key()[0] == "dusk"

        name[0] = "dawn"
        assert view._theme_key()[0] == "dawn"

    def test_selector_value_changes_when_only_the_theme_changes(self):
        """The content half is constant; the theme half carries the change."""
        name = ["dusk"]
        view = self._view("static", name)
        selector = view._build_selector()

        before = selector({})
        name[0] = "dawn"
        after = selector({})

        assert before != after
        assert before[0] == after[0]  # content half unchanged
        assert (before[1][0], after[1][0]) == ("dusk", "dawn")

    def test_two_themes_sharing_a_name_still_change_the_key(self):
        """A per-user custom theme built as Theme("custom", colours) each time."""
        colour = [discord.Color.red()]

        class _Custom(StatefulView):
            def state_selector(self, state):
                return "static"

            def get_theme(self):
                return Theme("custom", {"accent_colour": colour[0]})

        selector = _Custom()._build_selector()
        before = selector({})
        colour[0] = discord.Color.blue()
        assert selector({}) != before

    def test_the_fallback_theme_keys_the_same_on_every_call(self):
        """get_theme() builds a fresh Theme("fallback") each call; it must not
        read as a change on every dispatch."""

        class _Bare(StatefulView):
            def state_selector(self, state):
                return "static"

        selector = _Bare()._build_selector()
        assert selector({}) == selector({})

    def test_fixed_theme_view_selector_is_stable(self):
        """A view with no dynamic theme selects the same value as before."""

        class _Fixed(StatefulView):
            def state_selector(self, state):
                return "static"

        view = _Fixed()
        selector = view._build_selector()
        assert selector({}) == selector({})

    def test_no_selector_override_still_returns_none(self):
        """Views without a selector stay unfiltered; the theme adds no gate."""
        assert StatefulView()._build_selector() is None

    def test_raising_get_theme_degrades_to_none(self):
        """A broken override must not poison the comparison."""

        class _Broken(StatefulView):
            def state_selector(self, state):
                return "static"

            def get_theme(self):
                raise RuntimeError("boom")

        assert _Broken()._theme_key() is None


class TestThemeDoesNotAdoptTheCallersMapping:
    """``Theme`` copies the styles it is given before seeding defaults.

    ``normalize_mapping`` returns a mapping untouched by contract, which
    suits its read-only callers and not the one caller that writes into
    the result. Holding the caller's own dict made construction add six
    keys to it as a side effect, and made two Themes built from one base
    share a single live mapping.
    """

    def test_construction_leaves_the_caller_dict_alone(self):
        base = {"primary_color": discord.Color.blue()}

        Theme("custom", base)

        assert list(base) == ["primary_color"]

    def test_two_themes_from_one_base_do_not_share_styles(self):
        base = {"primary_color": discord.Color.blue()}

        first = Theme("first", base)
        second = Theme("second", base)
        first.styles["accent_colour"] = discord.Color.red()

        assert first.styles is not second.styles
        assert second.styles["accent_colour"] != discord.Color.red()

    def test_pair_sequence_still_converts(self):
        theme = Theme("pairs", [("primary_color", discord.Color.gold())])

        assert theme.get_style("primary_color") == discord.Color.gold()
        assert theme.get_style("separator_spacing") == "small"


class TestARenderContextStaysWithItsRender:
    """Code another view's render starts runs outside that render, so that view's theme
    and the composites it shows (open sections, a region's page) reach no other view.
    A view drawing its composites by hand took them from whichever render started it.
    A state render runs in its own view's context, as build_ui() and on_load() do."""

    @staticmethod
    def _seen(where=None):
        from cascadeui.theming.context import _rendering_view

        rendering = _rendering_view()
        theme = get_current_theme()
        return (
            where,
            type(rendering).__name__ if rendering is not None else None,
            theme.name if theme is not None else None,
        )

    @staticmethod
    def _hub(load):
        from discord.ui import TextDisplay

        class Hub(StatefulLayoutView):
            async def on_load(self):
                await load(self)

            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("hub"))

        return Hub

    async def _board(self, seen, **hooks):
        from discord.ui import TextDisplay
        from helpers import make_interaction

        test = self

        class Board(StatefulLayoutView):
            subscribed_actions = frozenset({"RENDER_CONTEXT_PING"})

            async def on_state_changed(self, state):
                seen.append(test._seen("render"))

        for name, hook in hooks.items():
            setattr(Board, name, hook)
        board = Board(interaction=make_interaction(user_id=2), theme=Theme("board", {}))
        board.add_item(TextDisplay("board"))
        await board.send()
        return board

    async def test_a_dispatch_as_another_view_renders_it_in_its_own_context(self):
        """Dispatched as the board, the board is the acting subscriber, which
        runs inline: it ran inside the hub's render, with the hub's theme."""
        from helpers import make_interaction

        from cascadeui.state.singleton import get_store

        seen = []
        board = await self._board(seen)

        async def load(hub):
            await board.dispatch("RENDER_CONTEXT_PING", {})

        hub = self._hub(load)(interaction=make_interaction(user_id=1), theme=Theme("hub", {}))
        await hub.send()
        await get_store()._flush_notifications()

        assert seen == [("render", "Board", "board")]

    async def test_a_subscriber_notified_on_a_task_renders_in_its_own_context(self):
        from helpers import make_interaction

        from cascadeui.state.singleton import get_store

        seen = []
        await self._board(seen)

        async def load(hub):
            await hub.dispatch("RENDER_CONTEXT_PING", {})

        hub = self._hub(load)(interaction=make_interaction(user_id=1), theme=Theme("hub", {}))
        await hub.send()
        await get_store()._flush_notifications()

        assert seen == [("render", "Board", "board")]

    async def test_a_task_a_render_starts_runs_outside_it(self):
        from helpers import make_interaction

        seen = []

        async def remember():
            seen.append(self._seen("task"))

        async def load(hub):
            hub.create_task(remember())

        hub = self._hub(load)(interaction=make_interaction(user_id=1), theme=Theme("hub", {}))
        await hub.send()
        await hub.task_manager.wait_tasks(hub.id)

        assert seen == [("task", None, None)]

    async def test_a_section_built_in_on_state_changed_stays_open_across_renders(self):
        """A state render ran outside any render, so a Collapsible built by hand in
        on_state_changed() came back closed after every change, as one built in a
        click callback does, where build_ui() kept it open."""
        from discord.ui import TextDisplay
        from helpers import make_interaction

        from cascadeui import Collapsible
        from cascadeui.state.singleton import get_store

        built = []

        class Board(StatefulLayoutView):
            subscribed_actions = frozenset({"RENDER_CONTEXT_PING"})

            async def on_state_changed(self, state):
                section = Collapsible(label="Details", reveal=lambda: "Rules", key="rules")
                built.append(section)
                self.clear_items()
                for item in section.render(self):
                    self.add_item(item)
                await self.refresh()

        board = Board(interaction=make_interaction(user_id=2))
        board.add_item(TextDisplay("board"))
        await board.send()
        await board.dispatch("RENDER_CONTEXT_PING", {})
        built[-1].expand()
        await board.dispatch("RENDER_CONTEXT_PING", {})
        await get_store()._flush_notifications()

        assert len(built) == 2
        assert built[-1].expanded is True

    async def test_a_task_or_timer_a_click_starts_does_not_answer_that_click(self):
        """A ticker started from a click callback carried the click, so every
        refresh it made read as answering it and skipped the view's cooldown."""
        import asyncio

        from cascadeui.state.store import _CURRENT_INTERACTION

        view = StatefulLayoutView()
        seen = []

        async def tick():
            seen.append(("task", _CURRENT_INTERACTION.get()))

        token = _CURRENT_INTERACTION.set(object())
        try:
            task = view.create_task(tick())
            fired = asyncio.Event()
            view.task_manager._call_later(
                view.id,
                0,
                lambda: (seen.append(("timer", _CURRENT_INTERACTION.get())), fired.set()),
            )
        finally:
            _CURRENT_INTERACTION.reset(token)
        await task
        await fired.wait()

        assert sorted(seen, key=str) == [("task", None), ("timer", None)]

    async def test_a_timeout_whose_timer_a_click_started_does_not_answer_that_click(self):
        """discord.py starts a view's timer inside the edit that stores it, so a
        timer a click's render started carried the click into on_timeout(), whose
        refresh then read as answering it and skipped the view's cooldown."""
        import asyncio

        from cascadeui.state.store import _CURRENT_INTERACTION
        from cascadeui.theming.context import _rendering_view

        seen = []

        class _Timed(StatefulLayoutView):
            async def on_timeout(self):
                seen.append((_CURRENT_INTERACTION.get(), _rendering_view()))

        view = _Timed(timeout=60)
        token = _CURRENT_INTERACTION.set(object())
        try:
            view._time_out()
        finally:
            _CURRENT_INTERACTION.reset(token)
        for _ in range(5):
            await asyncio.sleep(0)

        assert seen == [(None, None)]

    async def test_a_message_gone_teardown_runs_outside_the_render_that_found_it(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        from discord.ui import TextDisplay
        from helpers import make_interaction

        seen = []

        async def on_message_gone(board):
            seen.append(self._seen("gone"))

        board = await self._board(seen, on_message_gone=on_message_gone)
        refused = discord.NotFound(MagicMock(status=404, reason="Not Found"), "Unknown Message")
        board._message.edit = AsyncMock(side_effect=refused)
        board.add_item(TextDisplay("more"))

        async def load(hub):
            await board.refresh()

        hub = self._hub(load)(interaction=make_interaction(user_id=1), theme=Theme("hub", {}))
        await hub.send()
        task = board._message_gone_task
        assert task is not None
        await asyncio.wait({task})

        assert seen == [("gone", None, None)]


class TestABuilderOutsideAView:
    """A card a background job builds takes the theme the bot chose, and none when it chose none."""

    @staticmethod
    def _built():
        from cascadeui import card, divider, gap, stats_card

        return (
            card("x").accent_colour,
            stats_card("t", {"a": 1}).accent_colour,
            divider().spacing.name,
            gap().spacing.name,
        )

    @staticmethod
    def _built_ins():
        from cascadeui.theming.themes import dark_theme, default_theme

        register_theme(default_theme)
        register_theme(dark_theme)
        set_default_theme("default")

    def test_a_bot_that_chose_no_theme_builds_plain_cards(self):
        self._built_ins()
        assert self._built() == (None, None, "small", "small")
        set_default_theme("dark")
        set_default_theme("default")
        assert self._built() == (None, None, "small", "small")

    @pytest.mark.parametrize("how", ["set", "register", "built in"])
    def test_a_chosen_default_theme_reaches_every_builder(self, how):
        """A background job that rebuilt posted panels' cards took their color off."""
        from cascadeui.theming.themes import dark_theme

        self._built_ins()
        styles = {"accent_colour": discord.Colour(0xF1C40F), "separator_spacing": "large"}
        if how == "set":
            set_default_theme(Theme("gold", styles))
        elif how == "register":
            register_theme(Theme("default", styles))
        else:
            set_default_theme("dark")
            accent = dark_theme.get_style("accent_colour")
            assert self._built() == (accent, accent, "small", "small")
            return
        gold = discord.Colour(0xF1C40F)
        assert self._built() == (gold, gold, "large", "large")
        assert get_current_theme() is None

    async def test_a_views_own_theme_still_decides_inside_it(self):
        from helpers import make_interaction

        from cascadeui import card

        self._built_ins()
        set_default_theme(Theme("gold", {"accent_colour": discord.Colour(0xF1C40F)}))
        outside, green = card("made first"), card("mine", color=discord.Colour.green())

        class Panel(StatefulLayoutView):
            theme = Theme("night", {"accent_colour": discord.Colour(0x123456)})

            def build_ui(self):
                self.clear_items()
                self.add_item(outside)
                self.add_item(green)
                self.add_item(card("made inside"))

        view = Panel(interaction=make_interaction())
        await view.send()
        night = discord.Colour(0x123456)
        assert [c.accent_colour for c in view.children] == [night, discord.Colour.green(), night]
