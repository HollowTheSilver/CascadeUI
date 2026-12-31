# // ========================================( Modules )======================================== // #


import asyncio
import functools
import logging
import math
import re
import time
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, call

import aiohttp
import discord
import pytest
from discord.components import MediaGalleryItem
from discord.ui import (
    ActionRow,
    Container,
    File,
    MediaGallery,
    Section,
    Separator,
    TextDisplay,
    Thumbnail,
)
from helpers import RenderableLayoutView, make_interaction, still_clock, until

from cascadeui import (
    Choice,
    Collapsible,
    LeaderboardLayoutView,
    PaginatedLayoutView,
    PaginatedRegion,
    StatefulButton,
    StatefulLayoutView,
    StatefulSelect,
    TabLayoutView,
    TabView,
    Theme,
    action_section,
    alert,
    button_row,
    card,
    choice_row,
    confirm_section,
    cycle_button,
    divider,
    file_attachment,
    gallery,
    gap,
    image_section,
    key_value,
    link_section,
    progress_bar,
    render_progress,
    stats_card,
    tab_nav,
    toggle_button,
    toggle_section,
)

# // ========================================( Re-Export Symmetry )======================================== // #


class TestComponentReExports:
    """``cascadeui.components`` re-exports the same V2 surface as the
    package root. The two `MediaInput` / `EmojiInput` aliases ship as a
    matched pair; the same applies to `gallery` / `file_attachment`.
    """

    def test_emoji_input_importable_from_components(self):
        from cascadeui.components import EmojiInput  # noqa: F401

    def test_media_input_importable_from_components(self):
        from cascadeui.components import MediaInput  # noqa: F401

    def test_gallery_importable_from_components(self):
        from cascadeui.components import gallery  # noqa: F401

    def test_file_attachment_importable_from_components(self):
        from cascadeui.components import file_attachment  # noqa: F401


# // ========================================( Card )======================================== // #


class TestCard:
    """card() wraps content in a Container with accent color and auto-wrapped strings."""

    def test_returns_container(self):
        result = card("Title")
        assert isinstance(result, Container)

    def test_title_used_as_is(self):
        result = card("## Server Info")
        children = result.children
        assert isinstance(children[0], TextDisplay)
        assert children[0].content == "## Server Info"

    def test_title_accepts_any_heading_level(self):
        for prefix in ("# ", "## ", "### "):
            result = card(f"{prefix}Title")
            assert result.children[0].content == f"{prefix}Title"

    def test_children_included(self):
        sep = Separator()
        text = TextDisplay("body")
        result = card("## Title", sep, text)
        children = result.children
        assert len(children) == 3  # title + sep + text
        assert children[1] is sep
        assert children[2] is text

    def test_accent_colour(self):
        result = card("Title", color=discord.Color.green())
        assert result.accent_colour == discord.Color.green()

    def test_no_colour(self):
        result = card("Title")
        assert result.accent_colour is None

    def test_spoiler(self):
        result = card("Title", spoiler=True)
        assert result.spoiler is True


# // ========================================( Action Section )======================================== // #


class TestCardColour:
    """``color=`` takes the int form its signature has always documented.

    discord.py coerces an int in ``Embed.colour``'s setter but stores one
    verbatim on ``Container.accent_colour``, so the builders coerce to keep
    a single type in the tree.
    """

    def test_int_is_coerced_to_colour(self):
        assert card("x", color=0xD4AF37).accent_colour == discord.Colour(0xD4AF37)

    def test_colour_passes_through_untouched(self):
        colour = discord.Colour(0xD4AF37)

        assert card("x", color=colour).accent_colour is colour

    def test_stats_card_coerces_the_same_way(self):
        assert stats_card("T", {"a": 1}, color=0xD4AF37).accent_colour == discord.Colour(0xD4AF37)

    def test_a_string_colour_is_rejected(self):
        with pytest.raises(TypeError, match="card color must be a discord.Colour or an int"):
            card("x", color="#D4AF37")

    def test_a_bool_is_rejected(self):
        # bool is an int subclass, so True would otherwise become Colour(1).
        with pytest.raises(TypeError, match="got bool"):
            card("x", color=True)

    def test_an_out_of_range_int_is_rejected(self):
        with pytest.raises(ValueError, match="between 0x000000 and 0xFFFFFF"):
            card("x", color=0x1000000)


class TestCardContainerChild:
    """card() rejects a Container child at construction.

    A Container is never a legal Container child, so the mistake is
    decidable at the composing call. Before the guard it constructed
    silently and failed at whichever seam shipped the view, as a placement
    rejection naming Container indexes rather than the call -- on a pushed
    screen, a failed navigation.
    """

    def test_alert_child_rejected_naming_position(self):
        with pytest.raises(ValueError, match="card: child 1 is a Container"):
            card("## Display", alert("none yet", level="info"))

    def test_nested_card_rejected(self):
        with pytest.raises(ValueError, match="Container inside a Container"):
            card(card("inner"))

    def test_stats_card_child_rejected(self):
        with pytest.raises(ValueError, match="card: child 0 is a Container"):
            card(stats_card("T", {"a": 1}))

    def test_raw_container_child_rejected(self):
        with pytest.raises(ValueError, match="card: child 0 is a Container"):
            card(Container(TextDisplay("x")))

    def test_container_subclass_rejected_naming_subclass(self):
        class BrandedContainer(Container):
            pass

        with pytest.raises(ValueError, match="BrandedContainer"):
            card("heading", BrandedContainer(TextDisplay("x")))

    def test_message_names_sibling_placement_as_the_fix(self):
        with pytest.raises(ValueError, match="sibling"):
            card("x", alert("y"))

    def test_container_legal_children_still_accepted(self):
        result = card("## T", TextDisplay("body"), Separator(), ActionRow())
        assert isinstance(result, Container)
        assert len(result.children) == 4


class TestActionSection:
    """action_section() creates a Section with a StatefulButton accessory."""

    def _noop(self, interaction):
        pass

    def test_returns_section(self):
        result = action_section("text", label="Click", callback=self._noop)
        assert isinstance(result, Section)

    def test_text_display(self):
        result = action_section("Some text", label="Click", callback=self._noop)
        assert isinstance(result.children[0], TextDisplay)
        assert result.children[0].content == "Some text"

    def test_accessory_is_stateful_button(self):
        result = action_section("text", label="Go", callback=self._noop)
        assert isinstance(result.accessory, StatefulButton)
        assert result.accessory.label == "Go"

    def test_a_non_bool_allow_double_click_names_the_builder(self):
        with pytest.raises(TypeError, match="^action_section: allow_double_click must be a bool"):
            action_section("text", label="Go", callback=self._noop, allow_double_click=1)

    def test_custom_style(self):
        result = action_section(
            "text",
            label="Go",
            callback=self._noop,
            style=discord.ButtonStyle.primary,
        )
        assert result.accessory.style == discord.ButtonStyle.primary

    def test_default_style_is_secondary(self):
        result = action_section("text", label="Go", callback=self._noop)
        assert result.accessory.style == discord.ButtonStyle.secondary

    def test_emoji(self):
        result = action_section("text", label="Go", callback=self._noop, emoji="\U0001f504")
        assert result.accessory.emoji is not None

    def test_disabled_default_false(self):
        result = action_section("text", label="Go", callback=self._noop)
        assert result.accessory.disabled is False

    def test_disabled_true(self):
        result = action_section("text", label="Go", callback=self._noop, disabled=True)
        assert result.accessory.disabled is True

    def test_two_param_callback_refused(self):
        # The button carries no value, so a handler shaped for one is a
        # mistake caught at the builder line, not on the first click.
        async def cb(interaction, value):
            pass

        with pytest.raises(TypeError, match=r"cannot be called with \(interaction\)"):
            action_section("text", label="Go", callback=cb)


# // ========================================( Toggle Section )======================================== // #


class TestToggleSection:
    """toggle_section() creates a Section with a green/red toggle button."""

    def _noop(self, interaction):
        pass

    def test_active_renders_success(self):
        result = toggle_section("Module", active=True, on_toggle=self._noop)
        assert result.accessory.style == discord.ButtonStyle.success
        assert result.accessory.label == "Enabled"

    def test_the_old_keyword_warns_and_still_builds(self):
        with pytest.warns(DeprecationWarning) as seen:
            result = toggle_section("Module", active=True, callback=self._noop)

        assert str(seen[0].message).startswith(
            "toggle_section(callback=) is deprecated since 4.3.0; it can be removed in a minor "
            "release from 4.5.0 on"
        )
        assert str(seen[0].message).endswith("pass on_toggle= instead.")
        assert seen[0].filename.replace("\\", "/").endswith("tests/test_v2_helpers.py")
        assert result.accessory.label == "Enabled"

    def test_both_keywords_are_refused(self):
        with pytest.raises(TypeError, match=r"got both on_toggle= and callback="):
            toggle_section("Module", active=True, on_toggle=self._noop, callback=self._noop)

    def test_leaving_out_on_toggle_is_refused_naming_it(self):
        with pytest.raises(
            TypeError, match=r"missing 1 required keyword-only argument: 'on_toggle'"
        ):
            toggle_section("Module", active=True)

    def test_inactive_renders_danger(self):
        result = toggle_section("Module", active=False, on_toggle=self._noop)
        assert result.accessory.style == discord.ButtonStyle.danger
        assert result.accessory.label == "Disabled"

    def test_custom_labels(self):
        result = toggle_section(
            "Module",
            active=True,
            on_toggle=self._noop,
            labels=("On", "Off"),
        )
        assert result.accessory.label == "On"

        result2 = toggle_section(
            "Module",
            active=False,
            on_toggle=self._noop,
            labels=("On", "Off"),
        )
        assert result2.accessory.label == "Off"

    def test_text_preserved(self):
        result = toggle_section("\u2705 **Moderation**", active=True, on_toggle=self._noop)
        assert result.children[0].content == "\u2705 **Moderation**"

    def test_disabled_default_false(self):
        result = toggle_section("Module", active=True, on_toggle=self._noop)
        assert result.accessory.disabled is False

    def test_disabled_true(self):
        result = toggle_section("Module", active=True, on_toggle=self._noop, disabled=True)
        assert result.accessory.disabled is True

    async def _click(self, section):
        """Drive the accessory button's real (wrapped) callback."""
        button = section.accessory
        view = MagicMock()
        view.user_id = 1
        view.id = "view-under-test"
        view.is_finished = MagicMock(return_value=False)
        view.dispatch = AsyncMock()
        button._view = view
        await button.callback(make_interaction())

    async def test_two_param_callback_receives_the_flip_of_active(self):
        # The builder is immediate-mode: the click asks for the flip of the
        # rendered state, the value toggle_button reports post-flip.
        received = []

        async def cb(interaction, active):
            received.append(active)

        await self._click(toggle_section("Module", active=True, on_toggle=cb))
        await self._click(toggle_section("Module", active=False, on_toggle=cb))

        assert received == [False, True]

    async def test_one_param_callback_receives_one_argument(self):
        received = []

        async def cb(*args):
            received.append(args)

        await self._click(toggle_section("Module", active=True, on_toggle=cb))

        assert [len(args) for args in received] == [1]

    def test_callback_accepting_neither_shape_refused(self):
        with pytest.raises(TypeError, match=r"toggle_section: .*\(interaction, active\)"):
            toggle_section("Module", active=True, on_toggle=lambda: None)


# // ========================================( Image Section )======================================== // #


class TestImageSection:
    """image_section() creates a Section with a Thumbnail accessory."""

    def test_returns_section_with_thumbnail(self):
        result = image_section("text", url="https://example.com/img.png")
        assert isinstance(result, Section)
        assert isinstance(result.accessory, Thumbnail)

    def test_description(self):
        result = image_section("text", url="https://example.com/img.png", description="alt text")
        assert result.accessory.description == "alt text"

    def test_spoiler(self):
        result = image_section("text", url="https://example.com/img.png", spoiler=True)
        assert result.accessory.spoiler is True

    def test_spoiler_default_false(self):
        result = image_section("text", url="https://example.com/img.png")
        assert result.accessory.spoiler is False

    def test_accepts_discord_file(self):
        """``url=`` accepts a ``discord.File`` and resolves through ``.uri``."""
        photo = discord.File(BytesIO(b"fake bytes"), filename="avatar.png")
        result = image_section("text", url=photo)
        assert isinstance(result.accessory, Thumbnail)
        assert result.accessory.media.url == "attachment://avatar.png"

    def test_a_file_gives_its_own_description_and_spoiler(self):
        """Both were dropped: the thumbnail had no alt text and showed unblurred."""
        photo = discord.File(
            BytesIO(b"x"), filename="avatar.png", description="Kael's avatar", spoiler=True
        )
        thumb = image_section("text", url=photo).accessory
        assert (thumb.media.url, thumb.description, thumb.spoiler) == (
            "attachment://SPOILER_avatar.png",
            "Kael's avatar",
            True,
        )

    def test_an_argument_given_wins_over_the_files_own(self):
        photo = discord.File(BytesIO(b"x"), filename="avatar.png", description="own", spoiler=True)
        thumb = image_section("text", url=photo, description="given", spoiler=False).accessory
        assert (thumb.description, thumb.spoiler) == ("given", False)

    def test_unfurled_media_item_passes_through_unchanged(self):
        item = discord.UnfurledMediaItem("https://example.com/img.png")
        result = image_section("text", url=item)
        assert result.accessory.media is item

    def test_empty_url_rejected(self):
        """An empty reference shipped silently and 400ed at send otherwise."""
        with pytest.raises(ValueError, match="image_section: url is empty"):
            image_section("text", url="")

    def test_whitespace_url_rejected(self):
        # One notch stricter than the text builders: a URL is machine-consumed,
        # so whitespace-only is decidable garbage where whitespace text is not.
        with pytest.raises(ValueError, match="image_section: url is empty"):
            image_section("text", url="   ")

    def test_empty_unfurled_media_item_rejected(self):
        # The passthrough branch never read the wrapped url, so
        # UnfurledMediaItem("") sailed through where "" is now caught.
        with pytest.raises(ValueError, match="image_section: url is empty"):
            image_section("text", url=discord.UnfurledMediaItem(""))

    def test_no_picture_gives_the_lines_as_text(self):
        """A server with no icon has ``guild.icon`` None, and its card raised."""
        result = image_section("**Guild**", "", "12 members", url=None, description="icon", id=7)

        assert isinstance(result, TextDisplay)
        assert (result.content, result.id) == ("**Guild**\n12 members", 7)

    def test_the_text_rules_hold_without_a_picture(self):
        """A call wrong with a picture is wrong without one, so the first try shows it."""
        with pytest.raises(ValueError, match="image_section: 4 text lines"):
            image_section("a", "b", "c", "d", url=None)
        with pytest.raises(ValueError, match="image_section: at least one non-empty"):
            image_section("", url=None)


# // ========================================( Key Value )======================================== // #


class TestKeyValue:
    """key_value() renders a dict as bold-key: value TextDisplay lines."""

    def test_returns_text_display(self):
        result = key_value({"A": 1})
        assert isinstance(result, TextDisplay)

    def test_formatting(self):
        result = key_value({"Members": 42, "Roles": 5})
        assert result.content == "**Members:** 42\n**Roles:** 5"

    def test_empty_dict_rejected(self):
        # An empty dict produced a TextDisplay with no content, which Discord
        # rejects along with every component beside it. The old assertion here
        # (content == "") documented the shape that fails at send.
        with pytest.raises(ValueError, match="key_value"):
            key_value({})

    def test_non_string_values(self):
        result = key_value({"Count": 42, "Active": True})
        assert "**Count:** 42" in result.content
        assert "**Active:** True" in result.content


# // ========================================( Alert )======================================== // #


class TestAlert:
    """alert() creates a colored Container with status-themed accent."""

    def test_a_level_that_is_not_a_string_raises_type_error(self):
        """A list failed inside the style lookup with Python's own message."""
        with pytest.raises(TypeError, match=r"alert: level must be one of"):
            alert("message", level=["info"])

    def test_returns_container(self):
        result = alert("message")
        assert isinstance(result, Container)

    def test_info_default(self):
        result = alert("test")
        assert result.accent_colour == discord.Color.blurple()
        assert "\u2139\ufe0f" in result.children[0].content

    def test_success(self):
        result = alert("saved", level="success")
        assert result.accent_colour == discord.Color.green()
        assert "\u2705" in result.children[0].content

    def test_warning(self):
        result = alert("careful", level="warning")
        assert result.accent_colour == discord.Color.gold()

    def test_error(self):
        result = alert("failed", level="error")
        assert result.accent_colour == discord.Color.red()
        assert "\u274c" in result.children[0].content

    def test_message_included(self):
        result = alert("Something happened")
        assert "Something happened" in result.children[0].content

    def test_invalid_level_raises(self):
        with pytest.raises(ValueError, match="alert: level must be one of"):
            alert("msg", level="critical")


# // ========================================( Separators )======================================== // #


class TestSeparators:
    """divider() and gap() produce Separator components with correct spacing."""

    def test_divider_is_visible(self):
        result = divider()
        assert isinstance(result, Separator)
        assert result.visible is True

    def test_divider_large(self):
        from discord.enums import SeparatorSpacing

        result = divider(large=True)
        assert result.spacing == SeparatorSpacing.large

    def test_divider_default_small(self):
        from discord.enums import SeparatorSpacing

        result = divider()
        assert result.spacing == SeparatorSpacing.small

    def test_gap_is_invisible(self):
        result = gap()
        assert isinstance(result, Separator)
        assert result.visible is False

    def test_gap_large(self):
        from discord.enums import SeparatorSpacing

        result = gap(large=True)
        assert result.spacing == SeparatorSpacing.large

    def test_gap_default_small(self):
        from discord.enums import SeparatorSpacing

        result = gap()
        assert result.spacing == SeparatorSpacing.small


# // ========================================( Gallery )======================================== // #


class TestGallery:
    """gallery() creates a MediaGallery from one or more URLs."""

    def test_returns_media_gallery(self):
        result = gallery("https://example.com/a.png")
        assert isinstance(result, MediaGallery)

    def test_multiple_urls(self):
        result = gallery(
            "https://example.com/a.png",
            "https://example.com/b.png",
            "https://example.com/c.png",
        )
        assert len(result.items) == 3

    def test_descriptions(self):
        result = gallery(
            "https://example.com/a.png",
            "https://example.com/b.png",
            descriptions=["First", None],
        )
        assert result.items[0].description == "First"
        assert result.items[1].description is None

    def test_length_mismatch_raises(self):
        """Descriptions length must match URLs exactly: fail loud like emoji_grid."""
        with pytest.raises(ValueError, match="descriptions length"):
            gallery(
                "https://example.com/a.png",
                "https://example.com/b.png",
                descriptions=["Only first"],
            )

    def test_accepts_discord_file(self):
        """``*media`` accepts a ``discord.File`` and resolves through ``.uri``."""
        photo = discord.File(BytesIO(b"fake bytes"), filename="a.png")
        result = gallery(photo)
        assert len(result.items) == 1
        assert result.items[0].media.url == "attachment://a.png"

    def test_accepts_mixed_string_and_file(self):
        """A mix of URL strings and ``discord.File`` instances coexists in one call."""
        photo = discord.File(BytesIO(b"local bytes"), filename="local.png")
        result = gallery(
            "https://example.com/remote.png",
            photo,
            descriptions=["Remote", "Local"],
        )
        assert result.items[0].media.url == "https://example.com/remote.png"
        assert result.items[1].media.url == "attachment://local.png"
        assert result.items[0].description == "Remote"
        assert result.items[1].description == "Local"

    def test_a_file_gives_its_own_description_and_spoiler(self):
        """Both were dropped: the item had no alt text and showed unblurred."""
        photo = discord.File(BytesIO(b"x"), filename="a.png", description="Cover", spoiler=True)
        item = gallery(photo).items[0]
        assert (item.media.url, item.description, item.spoiler) == (
            "attachment://SPOILER_a.png",
            "Cover",
            True,
        )

    def test_an_argument_given_wins_over_the_files_own(self):
        photo = discord.File(BytesIO(b"x"), filename="a.png", description="own", spoiler=True)
        item = gallery(photo, descriptions=["given"], spoilers=[False]).items[0]
        assert (item.description, item.spoiler) == ("given", False)

    def test_a_none_entry_takes_the_files_own(self):
        cover = discord.File(BytesIO(b"x"), filename="a.png", description="Cover", spoiler=True)
        plain = discord.File(BytesIO(b"x"), filename="b.png")
        result = gallery(cover, plain, descriptions=[None, "Map"], spoilers=[None, None])
        assert [(i.description, i.spoiler) for i in result.items] == [
            ("Cover", True),
            ("Map", False),
        ]

    def test_zero_items_raises(self):
        """Empty gallery() rejected at construction (Discord requires 1-10)."""
        with pytest.raises(ValueError, match="at least one media reference"):
            gallery()

    def test_too_many_items_raises(self):
        """Gallery with 11+ items rejected at construction."""
        urls = [f"https://example.com/img{i}.png" for i in range(11)]
        with pytest.raises(ValueError, match="too many media references"):
            gallery(*urls)

    def test_empty_item_rejected_naming_index(self):
        """The per-item ``media[i]`` param name points at the blank reference."""
        with pytest.raises(ValueError, match=r"gallery: media\[1\] is empty"):
            gallery("https://example.com/a.png", "")


class TestFileAttachment:
    """file_attachment() wraps the V2 File primitive for inline attachment cards."""

    def test_returns_file(self):
        result = file_attachment("attachment://report.pdf")
        assert isinstance(result, File)

    def test_url_passthrough(self):
        result = file_attachment("attachment://report.pdf")
        # File stores media as an UnfurledMediaItem with the original URL.
        assert result.media.url == "attachment://report.pdf"

    def test_a_web_address_is_refused(self):
        """Discord's File component shows only a file uploaded with the message;
        a web address built cleanly and was refused at send."""
        with pytest.raises(
            ValueError, match="file_attachment: url is 'https://example.com/report.pdf'"
        ):
            file_attachment("https://example.com/report.pdf")

    def test_an_object_with_a_web_url_is_refused(self):
        class Asset:
            url = "https://cdn.example.com/report.pdf"

        with pytest.raises(ValueError, match="Discord's File component"):
            file_attachment(Asset())

    def test_an_unfurled_attachment_reference_is_accepted(self):
        result = file_attachment(discord.UnfurledMediaItem("attachment://report.pdf"))
        assert result.media.url == "attachment://report.pdf"

    def test_spoiler_default_false(self):
        result = file_attachment("attachment://report.pdf")
        assert result.spoiler is False

    def test_spoiler_flag(self):
        result = file_attachment("attachment://report.pdf", spoiler=True)
        assert result.spoiler is True

    def test_a_file_gives_its_own_spoiler(self):
        """The spoiler was dropped and the card showed unblurred."""
        report = discord.File(BytesIO(b"pdf"), filename="report.pdf", spoiler=True)
        result = file_attachment(report)
        assert (result.media.url, result.spoiler) == ("attachment://SPOILER_report.pdf", True)

    def test_spoiler_false_given_wins_over_the_files_own(self):
        report = discord.File(BytesIO(b"pdf"), filename="report.pdf", spoiler=True)
        assert file_attachment(report, spoiler=False).spoiler is False

    def test_composes_into_card(self):
        """file_attachment integrates with card() the same way gallery does."""
        c = card(
            "## Report",
            file_attachment("attachment://report.pdf"),
            "Released April 15.",
        )
        assert isinstance(c, Container)
        assert len(c.children) == 3
        assert isinstance(c.children[1], File)

    def test_accepts_discord_file(self):
        """``url=`` accepts a ``discord.File`` and resolves through ``.uri``."""
        report = discord.File(BytesIO(b"pdf bytes"), filename="report.pdf")
        result = file_attachment(report)
        assert isinstance(result, File)
        assert result.media.url == "attachment://report.pdf"

    def test_empty_url_rejected(self):
        with pytest.raises(ValueError, match="file_attachment: url is empty"):
            file_attachment("")


# // ========================================( Additive helpers )======================================== // #


async def _noop(interaction):
    pass


async def _noop_with_value(interaction, value):
    pass


class TestToggleSectionEmoji:
    """toggle_section gains emoji kwarg for parity with action_section."""

    def test_emoji_kwarg_passthrough(self):
        result = toggle_section("Lights", active=True, on_toggle=_noop, emoji="\U0001f4a1")
        assert isinstance(result, Section)
        # Emoji lives on the accessory button.
        button = result.accessory
        assert button.emoji is not None


class TestLinkSection:
    """Section with link-style Button accessory."""

    def test_returns_section(self):
        result = link_section("Docs", label="Open", url="https://example.com")
        assert isinstance(result, Section)

    def test_accessory_is_link_button(self):
        result = link_section("Docs", label="Open", url="https://example.com")
        assert result.accessory.style == discord.ButtonStyle.link
        assert result.accessory.url == "https://example.com"

    def test_emoji_passthrough(self):
        result = link_section("Docs", label="Open", url="https://example.com", emoji="\U0001f4d6")
        assert result.accessory.emoji is not None


class TestConfirmSection:
    """returns [TextDisplay, ActionRow] for splat-into-card composition."""

    def test_returns_list_of_two(self):
        result = confirm_section("Sure?", on_confirm=_noop, on_cancel=_noop)
        assert isinstance(result, list)
        assert len(result) == 2
        assert isinstance(result[0], TextDisplay)
        assert isinstance(result[1], ActionRow)

    def test_the_default_buttons_each_show_their_emoji(self):
        """Cancel's red cross could not be seen on a red button."""
        result = confirm_section("Sure?", on_confirm=_noop, on_cancel=_noop)
        buttons = list(result[1].children)
        assert [(b.style, str(b.emoji)) for b in buttons] == [
            (discord.ButtonStyle.success, "\N{WHITE HEAVY CHECK MARK}"),
            (discord.ButtonStyle.secondary, "\N{CROSS MARK}"),
        ]

    def test_a_red_button_takes_no_default_emoji(self):
        """A green check on a red Delete said the opposite of what it does."""
        red = discord.ButtonStyle.danger

        def faces(**given):
            row = confirm_section("Sure?", on_confirm=_noop, on_cancel=_noop, **given)[1]
            return [b.emoji and str(b.emoji) for b in row.children]

        assert faces(confirm_style=red) == [None, "\N{CROSS MARK}"]
        assert faces(cancel_style=red) == ["\N{WHITE HEAVY CHECK MARK}", None]
        assert faces(confirm_style=red, confirm_emoji="\N{WASTEBASKET}")[0] == "\N{WASTEBASKET}"
        assert faces(confirm_emoji=None, cancel_emoji=None) == [None, None]

    def test_custom_labels(self):
        result = confirm_section(
            "Delete server?",
            on_confirm=_noop,
            on_cancel=_noop,
            confirm_label="Delete",
            cancel_label="Keep",
        )
        buttons = list(result[1].children)
        assert buttons[0].label == "Delete"
        assert buttons[1].label == "Keep"

    def test_two_param_callback_refused(self):
        with pytest.raises(TypeError, match=r"cannot be called with \(interaction\)"):
            confirm_section("Sure?", on_confirm=_noop_with_value, on_cancel=_noop)


class TestButtonRow:
    """dict shorthand for an ActionRow of same-style buttons."""

    def test_returns_action_row(self):
        result = button_row({"Save": _noop, "Cancel": _noop})
        assert isinstance(result, ActionRow)
        assert len(list(result.children)) == 2

    def test_preserves_dict_order(self):
        result = button_row({"A": _noop, "B": _noop, "C": _noop})
        labels = [b.label for b in result.children]
        assert labels == ["A", "B", "C"]

    def test_a_non_bool_allow_double_click_names_the_builder(self):
        with pytest.raises(TypeError, match="^button_row: allow_double_click must be a bool"):
            button_row({"A": _noop}, allow_double_click="yes")

    def test_a_button_sets_its_own_double_click_rule_or_takes_the_rows(self):
        from cascadeui import RowButton

        entries = [
            RowButton("Step", _noop, allow_double_click=True),
            RowButton("Save", _noop, allow_double_click=False),
            RowButton("Undo", _noop),
        ]

        mixed = [b.allow_double_click for b in button_row(entries).children]
        row_on = [
            b.allow_double_click for b in button_row(entries, allow_double_click=True).children
        ]

        assert mixed == [True, False, False]
        assert row_on == [True, False, True]

    def test_a_tab_sets_its_own_double_click_rule(self):
        from cascadeui import RowButton, tab_nav

        tabs = tab_nav([RowButton("A", _noop, allow_double_click=True), RowButton("B", _noop)])

        assert [b.allow_double_click for b in tabs.children] == [True, False]

    def test_a_non_bool_entry_double_click_rule_is_refused(self):
        from cascadeui import RowButton, tab_nav

        with pytest.raises(
            TypeError,
            match="^button_row, the button at position 1: allow_double_click must be a bool",
        ):
            button_row([RowButton("A", _noop), RowButton("B", _noop, allow_double_click="yes")])
        with pytest.raises(
            TypeError, match="^tab_nav, the tab key 'a': allow_double_click must be a bool"
        ):
            tab_nav([RowButton("A", _noop, key="a", allow_double_click=1)])

    def test_a_positional_row_button_keeps_its_fields(self):
        from cascadeui import RowButton

        entry = RowButton("A", _noop, None, None, False, "a", True)

        assert (entry.key, entry.owner_only, entry.allow_double_click) == ("a", True, None)

    def test_an_entry_with_neither_a_label_nor_an_emoji_raises(self):
        """Discord refuses such a button at send (400, "label: This field
        is required", seen live), naming no builder."""
        from cascadeui import RowButton

        with pytest.raises(ValueError, match=r"^button_row: the button at position 1 has neither"):
            button_row([RowButton("Go", _noop), RowButton(None, _noop)])
        with pytest.raises(ValueError, match=r"the button key 'blank' has neither"):
            button_row([RowButton("", _noop, key="blank")], custom_id="row")

    def test_an_emoji_alone_passes_its_own_or_the_rows(self):
        from cascadeui import RowButton

        own = button_row([RowButton(None, _noop, emoji="\N{GEAR}")])
        row = button_row([RowButton(None, _noop)], emoji="\N{GEAR}")
        assert [b.label for b in own.children] == [None]
        assert str(list(row.children)[0].emoji) == "\N{GEAR}"

    def test_shared_style(self):
        result = button_row({"Go": _noop, "Stop": _noop}, style=discord.ButtonStyle.primary)
        for b in result.children:
            assert b.style == discord.ButtonStyle.primary

    def test_empty_raises(self):
        with pytest.raises(ValueError, match="must not be empty"):
            button_row({})

    def test_overflow_raises(self):
        with pytest.raises(ValueError, match="one ActionRow holds at most 5"):
            button_row({str(i): _noop for i in range(6)})

    def test_two_param_callback_refused(self):
        with pytest.raises(TypeError, match=r"cannot be called with \(interaction\)"):
            button_row({"Save": _noop_with_value})

    def test_row_buttons_set_their_own_emoji_style_and_disabled(self):
        """Every button in a row took the row's one emoji and style, so a row
        of differently decorated buttons had to be built by hand."""
        from cascadeui import RowButton

        row = button_row(
            [
                RowButton("Wins", _noop, emoji="\N{MONEY BAG}"),
                RowButton("Near Miss", _noop, style=discord.ButtonStyle.danger, disabled=True),
                ("Full Record", _noop),
            ],
            style=discord.ButtonStyle.primary,
            emoji="\N{CLIPBOARD}",
        )

        wins, near, full = row.children
        assert (str(wins.emoji), wins.style, wins.disabled) == (
            "\N{MONEY BAG}",
            discord.ButtonStyle.primary,
            False,
        )
        assert (str(near.emoji), near.style, near.disabled) == (
            "\N{CLIPBOARD}",
            discord.ButtonStyle.danger,
            True,
        )
        assert (full.label, str(full.emoji), full.style) == (
            "Full Record",
            "\N{CLIPBOARD}",
            discord.ButtonStyle.primary,
        )

    def test_a_keyed_id_stays_with_its_button_when_one_before_it_goes(self):
        """In a feed row, removing one button (Biggest Hits) moved the next
        (Near Miss) onto its id, so a press on a copy of the message drawn
        before the change opened the wrong screen."""
        from cascadeui import RowButton

        def ids(labels):
            entries = [
                RowButton(label, _noop, key=label.lower().replace(" ", "_")) for label in labels
            ]
            return {b.label: b.custom_id for b in button_row(entries, custom_id="panel").children}

        before = ids(["Wins", "Biggest Hits", "Near Miss"])
        after = ids(["Wins", "Near Miss"])

        assert after == {"Wins": "panel_wins", "Near Miss": "panel_near_miss"}
        assert after["Near Miss"] == before["Near Miss"]

    def test_entries_without_a_key_keep_numbering_by_position(self):
        from cascadeui import RowButton

        row = button_row([RowButton("A", _noop), RowButton("B", _noop, key="b")], custom_id="r")

        assert [b.custom_id for b in row.children] == ["r_0", "r_b"]

    def test_one_row_button_is_a_row_of_one(self):
        from cascadeui import RowButton

        row = button_row(RowButton("Go", _noop))

        assert [b.label for b in row.children] == ["Go"]

    def test_pairs_that_share_a_label_stay_two_buttons(self):
        """Pairs were folded into a dict, which kept the second button and
        dropped the first, callback and all, unseen."""

        async def first(interaction):
            pass

        async def second(interaction):
            pass

        row = button_row([("Open", first), ("Open", second)])

        assert [b.original_callback for b in row.children] == [first, second]

    def test_a_value_that_is_not_a_sequence_names_button_row(self):
        with pytest.raises(TypeError, match=r"^button_row buttons must be a mapping"):
            button_row(5)

    @pytest.mark.parametrize(
        "entries, error, message",
        [
            (
                [("A", "k"), ("B", "k")],
                ValueError,
                r"^button_row: buttons would share the custom_id suffix 'k'",
            ),
            ([("A", None), ("B", "0")], ValueError, r"share the custom_id suffix '0'"),
            ([("A", "")], ValueError, r"^button_row: key must not be empty \(button 'A'\)"),
            ([("A", 7)], TypeError, r"^button_row: key must be a string, got int: 7"),
        ],
    )
    def test_keys_that_cannot_make_distinct_ids_are_refused(self, entries, error, message):
        from cascadeui import RowButton

        row = [RowButton(label, _noop, key=key) for label, key in entries]
        with pytest.raises(error, match=message):
            button_row(row, custom_id="r")

    def test_repeated_keys_without_a_custom_id_compose_nothing(self):
        from cascadeui import RowButton

        row = button_row([RowButton("A", _noop, key="k"), RowButton("B", _noop, key="k")])

        assert len(row.children) == 2

    @pytest.mark.parametrize(
        "entry, error, message",
        [
            (
                dict(disabled=1),
                TypeError,
                r"^button_row, the button at position 0: disabled must be a bool",
            ),
            (dict(style="danger"), TypeError, r"^button_row: style must be a discord.ButtonStyle"),
        ],
    )
    def test_a_wrong_type_on_an_entry_names_the_builder(self, entry, error, message):
        from cascadeui import RowButton

        with pytest.raises(error, match=message):
            button_row([RowButton("A", _noop, **entry)])

    def test_an_entry_that_is_neither_a_pair_nor_a_row_button_is_refused(self):
        from cascadeui import RowButton

        with pytest.raises(TypeError, match=r"^button_row: buttons must be a mapping"):
            button_row([RowButton("A", _noop), ("B", _noop, "extra")])


class TestCycleButton:
    """The index is tracked on the button instance."""

    def test_returns_stateful_button(self):
        btn = cycle_button(values=["Low", "Med", "High"], on_change=_noop_with_value)
        assert isinstance(btn, StatefulButton)

    def test_initial_label_matches_start(self):
        btn = cycle_button(values=["Low", "Med", "High"], on_change=_noop_with_value, start=1)
        assert btn.label == "Med"
        assert btn._cycle_index == 1

    def test_custom_labels(self):
        btn = cycle_button(
            values=[1, 2, 3],
            labels=["One", "Two", "Three"],
            on_change=_noop_with_value,
        )
        assert btn.label == "One"

    def test_labels_length_mismatch_raises(self):
        with pytest.raises(ValueError, match="labels length"):
            cycle_button(values=[1, 2, 3], labels=["A", "B"], on_change=_noop_with_value)

    def test_empty_values_raises(self):
        with pytest.raises(ValueError, match="must not be empty"):
            cycle_button(values=[], on_change=_noop_with_value)

    def test_out_of_range_start_raises(self):
        with pytest.raises(ValueError, match="out of range"):
            cycle_button(values=[1, 2], on_change=_noop_with_value, start=5)

    def test_one_param_on_change_refused(self):
        # The value rides every click; a callback that cannot take it would
        # otherwise die with a bare arity TypeError on the first advance.
        with pytest.raises(
            TypeError, match=r"cycle_button: on_change callback .*\(interaction, value\)"
        ):
            cycle_button(values=[1, 2], on_change=_noop)

    @pytest.mark.parametrize("values", ["abc", 5], ids=["str", "int"])
    def test_values_that_are_not_a_list_of_values_are_refused(self, values):
        """A str cycled its characters; an int raised from a label comprehension."""
        with pytest.raises(
            TypeError, match="cycle_button: values must be a list or other iterable"
        ):
            cycle_button(values=values, on_change=_noop_with_value)

    @pytest.mark.parametrize("labels", ["ab", 5], ids=["str", "int"])
    def test_labels_that_are_not_a_list_of_labels_are_refused(self, labels):
        """A str labelled each value with one character; an int raised Python's
        own iteration error naming neither the parameter nor the builder."""
        with pytest.raises(TypeError, match="cycle_button: labels must be a list of labels"):
            cycle_button(values=[1, 2], labels=labels, on_change=_noop_with_value)

    def test_a_generator_of_values_is_read_once(self):
        """The labels read it, and the length check then met an exhausted generator."""
        btn = cycle_button(values=(v for v in ("Low", "High")), on_change=_noop_with_value)
        assert btn._cycle_values == ["Low", "High"]
        assert btn.label == "Low"

    def test_a_start_that_is_not_an_int_is_refused(self):
        with pytest.raises(TypeError, match="cycle_button: start must be an int"):
            cycle_button(values=[1, 2], on_change=_noop_with_value, start="1")

    def test_selected_shows_the_value_the_view_holds(self):
        btn = cycle_button(
            values=["Daily", "Weekly", "Monthly"], selected="Weekly", on_change=_noop_with_value
        )
        assert btn.label == "Weekly"
        assert btn._cycle_index == 1

    def test_selected_none_is_a_value_like_any_other(self):
        btn = cycle_button(
            values=["Any", None], labels=["Any", "None"], selected=None, on_change=_noop_with_value
        )
        assert btn.label == "None"

    def test_selected_takes_an_unhashable_value(self):
        btn = cycle_button(
            values=[[1], {"a": 1}],
            labels=["one", "map"],
            selected={"a": 1},
            on_change=_noop_with_value,
        )
        assert btn.label == "map"

    def test_a_selected_value_not_among_the_values_is_refused(self):
        with pytest.raises(
            ValueError, match=r"cycle_button: selected='Yearly' is not one of the values"
        ):
            cycle_button(values=["Daily", "Weekly"], selected="Yearly", on_change=_noop_with_value)

    def test_selected_and_a_start_together_are_refused(self):
        with pytest.raises(TypeError, match=r"got both selected='Weekly' and start=1"):
            cycle_button(
                values=["Daily", "Weekly"], selected="Weekly", start=1, on_change=_noop_with_value
            )

    async def test_a_redraw_from_selected_keeps_the_value_a_click_stored(self):
        """Built from a position, a redraw needed the caller to turn the value it
        stored back into one; without it the button showed the first value again."""

        class Report(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.range = "Daily"
                self.build_ui()

            def build_ui(self):
                self.clear_items()
                self.add_item(
                    ActionRow(
                        cycle_button(
                            values=["Daily", "Weekly", "Monthly"],
                            selected=self.range,
                            on_change=self.set_range,
                        )
                    )
                )

            async def set_range(self, interaction, value):
                self.range = value
                self.build_ui()
                await self.refresh()

        view = Report(interaction=make_interaction())
        await view.send()
        button = next(i for i in view.walk_children() if isinstance(i, discord.ui.Button))
        click = make_interaction(message=view._message)
        click.type = discord.InteractionType.component
        click.data = {"component_type": 2, "custom_id": button.custom_id}
        await view._scheduled_task(button, click)
        shown = next(i for i in view.walk_children() if isinstance(i, discord.ui.Button))
        assert view.range == "Weekly"
        assert shown.label == "Weekly"


class TestToggleButton:
    """standalone boolean toggle, distinct from toggle_section."""

    def test_active_initial_state(self):
        btn = toggle_button(active=True, on_toggle=_noop_with_value)
        assert btn._toggle_active is True
        assert btn.style == discord.ButtonStyle.success
        assert btn.label == "Enabled"

    def test_inactive_initial_state(self):
        btn = toggle_button(active=False, on_toggle=_noop_with_value)
        assert btn._toggle_active is False
        assert btn.style == discord.ButtonStyle.danger
        assert btn.label == "Disabled"

    def test_custom_labels(self):
        btn = toggle_button(active=True, on_toggle=_noop_with_value, labels=("Dark", "Light"))
        assert btn.label == "Dark"

    def test_disabled_greys_it_out_as_toggle_section_does(self):
        assert toggle_button(active=True, on_toggle=_noop_with_value).disabled is False
        assert (
            toggle_button(active=True, on_toggle=_noop_with_value, disabled=True).disabled is True
        )

    def test_one_param_on_toggle_refused(self):
        with pytest.raises(
            TypeError, match=r"toggle_button: on_toggle callback .*\(interaction, active\)"
        ):
            toggle_button(active=True, on_toggle=_noop)

    def test_a_missing_callback_is_refused_when_built(self):
        """Both built, then flipped their label on the click and raised
        "'NoneType' object is not callable"."""
        with pytest.raises(TypeError, match=r"toggle_button: on_toggle callback must be callable"):
            toggle_button(active=True, on_toggle=None)
        with pytest.raises(TypeError, match=r"cycle_button: on_change callback must be callable"):
            cycle_button(values=["a", "b"], on_change=None)

    def test_a_control_whose_callback_is_optional_still_takes_none(self):
        from cascadeui import Modal, PaginationControls, TextInput, ToggleGroup

        Modal(title="Form", inputs=[TextInput(label="Name")], callback=None)
        PaginationControls(page_count=2, on_page_changed=None)
        ToggleGroup(options=["a", "b"], on_select=None)


class TestDoubleClickOnAStatefulControl:
    """Two clicks from one render ask for the same state, so the second must
    not flip the toggle back.

    Each click is numbered as it reaches the view, before the lock; one that
    arrived before the same control's previous click finished repeats it.
    The view drops one user's double-click on its own, so the tests of the
    control's rule send the two clicks from two users.
    """

    @staticmethod
    def _host():
        view = RenderableLayoutView(interaction=make_interaction())
        view.owner_only = False
        return view

    @staticmethod
    async def _double(view, button):
        """Two clicks on ``button`` from one render, sent by two users."""
        await asyncio.gather(
            view._scheduled_task(button, make_interaction(user_id=100)),
            view._scheduled_task(button, make_interaction(user_id=101)),
        )

    async def test_toggle_section_with_a_one_parameter_callback(self, caplog):
        """The callback flips its own state, as the settings examples did."""
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        view = self._host()
        state = {"on": False}

        async def flip(interaction):
            state["on"] = not state["on"]
            await asyncio.sleep(0)

        section = toggle_section("Alerts", active=False, on_toggle=flip)
        view.add_item(section)

        # One user's double-click, which the per-user rule names.
        await asyncio.gather(
            view._scheduled_task(section.accessory, make_interaction()),
            view._scheduled_task(section.accessory, make_interaction()),
        )

        assert state["on"] is True
        assert any(
            "Dropped a click" in r.getMessage()
            and "the second click of a double-click" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )

    async def test_another_users_click_is_dropped_by_the_controls_own_rule(self, caplog):
        """A toggle holds one state for everyone, so a second user's click from
        the same render asks to flip what the first click flipped. The
        per-user rule lets it through; the control's own rule drops it, and its
        log line says so rather than borrowing the double-click wording."""
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        view = self._host()
        state = {"on": False}

        async def flip(interaction):
            state["on"] = not state["on"]
            await asyncio.sleep(0)

        section = toggle_section("Alerts", active=False, on_toggle=flip)
        view.add_item(section)

        await self._double(view, section.accessory)

        assert state["on"] is True
        messages = [r.getMessage() for r in caplog.records if r.name.startswith("cascadeui")]
        assert any(
            "the control's previous click had not finished when it was sent" in m for m in messages
        )
        assert not any("the second click of a double-click" in m for m in messages)

    async def test_a_toggle_that_allows_double_clicks_runs_both(self):
        """``allow_double_click`` is read on any button; ToggleButton stored it
        and kept dropping the second click through its own rule."""
        from cascadeui import ToggleButton

        view = self._host()

        async def slow(interaction):
            await asyncio.sleep(0)

        toggle = ToggleButton(
            label="Alerts", custom_id="alerts", allow_double_click=True, callback=slow
        )
        view.add_item(ActionRow(toggle))

        await self._double(view, toggle)

        assert toggle.is_toggled is False, "both clicks flipped it, back to where it started"

    async def test_a_dropped_click_names_the_id_it_carried(self, caplog):
        """A rebuild can give the clicked control another id while the click
        waits; the log names the one the person clicked."""
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        view = self._host()

        async def slow(interaction):
            await asyncio.sleep(0)

        section = toggle_section("Alerts", active=False, on_toggle=slow, custom_id="alerts")
        view.add_item(section)
        second = make_interaction(user_id=101)
        second.data = {"custom_id": "alerts_as_clicked", "component_type": 2}

        await asyncio.gather(
            view._scheduled_task(section.accessory, make_interaction(user_id=100)),
            view._scheduled_task(section.accessory, second),
        )

        assert any(
            "('alerts_as_clicked')" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui") and "Dropped a click" in r.getMessage()
        )

    @pytest.mark.parametrize("half", [0, 1], ids=["confirm", "cancel"])
    async def test_confirm_section_answer_clicked_twice_at_once_runs_once(self, half):
        """A confirm is one decision; a second click sent while the first ran
        made it again, so a delete or a payment ran twice."""
        view = self._host()
        calls = []

        async def answer(interaction):
            calls.append(interaction)
            await asyncio.sleep(0)

        _, row = confirm_section("Sure?", on_confirm=answer, on_cancel=answer)
        view.add_item(row)

        await self._double(view, row.children[half])

        assert len(calls) == 1

    async def test_confirm_section_runs_a_later_click(self):
        """Only the repeat is dropped: a click sent after the answer settled
        is a new decision on a prompt that is still up."""
        view = self._host()
        calls = []

        async def confirm(interaction):
            calls.append(interaction)

        _, row = confirm_section("Sure?", on_confirm=confirm, on_cancel=_noop)
        view.add_item(row)

        await view._scheduled_task(row.children[0], make_interaction())
        await view._scheduled_task(row.children[0], make_interaction())

        assert len(calls) == 2

    @pytest.mark.parametrize("first", [0, 1], ids=["confirm_first", "cancel_first"])
    async def test_confirm_section_takes_one_answer(self, first):
        """Each button guarded its own clicks, so a Cancel sent from the
        same render as a Confirm ran after the Confirm had already acted."""
        view = self._host()
        calls = []

        async def confirm(interaction):
            calls.append("confirm")
            await asyncio.sleep(0)

        async def cancel(interaction):
            calls.append("cancel")
            await asyncio.sleep(0)

        _, row = confirm_section("Sure?", on_confirm=confirm, on_cancel=cancel)
        view.add_item(row)
        second = 1 - first

        await asyncio.gather(
            view._scheduled_task(row.children[first], make_interaction(user_id=100)),
            view._scheduled_task(row.children[second], make_interaction(user_id=101)),
        )

        assert calls == [["confirm", "cancel"][first]]

    @pytest.mark.parametrize("control", ["toggle", "confirm"])
    async def test_a_dropped_click_records_no_component_interaction(self, control):
        """The second user's click is dropped and changes nothing, so the store
        records only the click that ran. The dropped one was recorded too: a
        toggle press by the second user, or a Cancel that never ran."""
        view = self._host()
        recorded = []

        async def answer(interaction):
            await asyncio.sleep(0)

        async def hook(action, state):
            recorded.append(action["payload"]["user_id"])

        if control == "toggle":
            section = toggle_section("Alerts", active=False, on_toggle=answer)
            view.add_item(section)
            first = second = section.accessory
        else:
            _, row = confirm_section("Sure?", on_confirm=answer, on_cancel=answer)
            view.add_item(row)
            first, second = row.children
        view.state_store.on("COMPONENT_INTERACTION", hook)
        try:
            await asyncio.gather(
                view._scheduled_task(first, make_interaction(user_id=100)),
                view._scheduled_task(second, make_interaction(user_id=101)),
            )
        finally:
            view.state_store.off("COMPONENT_INTERACTION", hook)

        assert recorded == [100]

    async def test_a_dropped_answer_is_acknowledged(self):
        """The dropped click runs none of the caller's code, so with
        ``auto_defer`` off nothing else answers it."""
        view = self._host()
        view.auto_defer = False
        cancels = []

        async def confirm(interaction):
            await interaction.response.defer()
            await asyncio.sleep(0)

        async def cancel(interaction):
            cancels.append(interaction)

        _, row = confirm_section("Sure?", on_confirm=confirm, on_cancel=cancel)
        view.add_item(row)
        dropped = make_interaction(user_id=101)

        await asyncio.gather(
            view._scheduled_task(row.children[0], make_interaction(user_id=100)),
            view._scheduled_task(row.children[1], dropped),
        )

        assert cancels == []
        dropped.response.defer.assert_awaited_once()

    async def test_confirm_section_cooldowns_are_per_answer(self):
        """``with_cooldown`` keys an unnamed control on its callback's name,
        and both answers carried the library's wrapper name, so a cooldown on
        Confirm refused the Cancel that followed."""
        from cascadeui import with_cooldown

        view = self._host()
        calls = []

        async def confirm(interaction):
            calls.append("confirm")

        async def cancel(interaction):
            calls.append("cancel")

        _, row = confirm_section("Sure?", on_confirm=confirm, on_cancel=cancel)
        view.add_item(row)
        for button in row.children:
            with_cooldown(button, seconds=30)

        await view._scheduled_task(row.children[0], make_interaction())
        await view._scheduled_task(row.children[1], make_interaction())

        assert calls == ["confirm", "cancel"]

    async def test_toggle_button_reports_the_new_state_once(self):
        view = self._host()
        seen = []

        async def on_toggle(interaction, active):
            seen.append(active)
            await asyncio.sleep(0)

        button = toggle_button(active=False, on_toggle=on_toggle)
        view.add_item(ActionRow(button))

        await self._double(view, button)

        assert seen == [True]
        assert button._toggle_active is True

    async def test_the_dropped_click_is_answered_without_auto_defer(self):
        # No callback of the user's ran for it, so nothing else could answer it.
        view = self._host()
        view.auto_defer = False
        seen = []

        async def on_toggle(interaction, active):
            seen.append(active)
            await asyncio.sleep(0)

        button = toggle_button(active=False, on_toggle=on_toggle)
        view.add_item(ActionRow(button))
        first, second = make_interaction(user_id=100), make_interaction(user_id=101)

        await asyncio.gather(
            view._scheduled_task(button, first),
            view._scheduled_task(button, second),
        )

        assert seen == [True]
        second.response.defer.assert_awaited()

    async def test_toggle_button_component_flips_once(self):
        from cascadeui import ToggleButton

        view = self._host()
        calls = []

        async def cb(interaction):
            calls.append(1)
            await asyncio.sleep(0)

        button = ToggleButton(label="Mute", callback=cb)
        view.add_item(ActionRow(button))

        await self._double(view, button)

        assert button.is_toggled is True
        assert calls == [1]

    async def test_cycle_button_advances_once(self):
        view = self._host()
        seen = []

        async def on_change(interaction, value):
            seen.append(value)
            await asyncio.sleep(0)

        button = cycle_button(values=["a", "b", "c"], on_change=on_change)
        view.add_item(ActionRow(button))

        await self._double(view, button)

        assert seen == ["b"]

    async def test_collapsible_opens_once(self):
        class _Slow(Collapsible):
            async def on_toggle(self, expanded):
                # Stands in for the edit, which is what lets the second
                # click arrive while the first is still being handled.
                await asyncio.sleep(0)

        view = self._host()
        box = _Slow(label="More", reveal=lambda: [TextDisplay("hidden")], key="more")
        row = box.render(view)[0]
        view.add_item(row)
        trigger = row.children[0]

        await self._double(view, trigger)

        assert box.expanded is True

    async def test_a_click_sent_after_the_result_flips_again(self):
        view = self._host()
        seen = []

        async def on_toggle(interaction, active):
            seen.append(active)

        button = toggle_button(active=False, on_toggle=on_toggle)
        view.add_item(ActionRow(button))
        await view._scheduled_task(button, make_interaction())

        await view._scheduled_task(button, make_interaction())

        assert seen == [True, False]

    async def test_a_multi_choice_row_rebuilt_under_the_same_ids_toggles_once(self):
        """A persistent view keeps a choice_row's ids across renders, so the
        second click of a double-click reaches the rebuilt option, whose
        snapshot already holds the first click's result, and toggled it back
        out."""
        view = self._host()
        picks = []
        rebuilt = asyncio.Event()
        release = asyncio.Event()

        def build(selected):
            async def on_select(interaction, values):
                picks.append(values)
                view.clear_items()
                view.add_item(build(values))
                rebuilt.set()
                await release.wait()

            return choice_row(
                {"Red": "r", "Blue": "b"},
                on_select=on_select,
                selected=selected,
                multi=True,
                custom_id="tags",
            )

        view.clear_items()
        view.add_item(build([]))
        old = view.children[0].children[0]
        first = asyncio.create_task(view._scheduled_task(old, make_interaction(user_id=100)))
        await asyncio.wait_for(rebuilt.wait(), 5)
        new = view.children[0].children[0]
        assert new is not old and new.custom_id == old.custom_id
        second = asyncio.create_task(view._scheduled_task(new, make_interaction(user_id=101)))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)

        assert picks == [["r"]]

    async def test_a_control_rebuilt_under_the_same_id_keeps_its_mark(self):
        """Discord routes a click by custom_id, so the second click of a
        double-click reaches the rebuilt control, a new object with no mark
        of its own; it flipped the toggle back."""
        view = self._host()
        saves = []
        rebuilt = asyncio.Event()
        release = asyncio.Event()

        def build(active):
            async def on_toggle(interaction, new):
                saves.append(new)
                view.clear_items()
                view.add_item(ActionRow(build(new)))
                rebuilt.set()
                await release.wait()

            return toggle_button(active=active, on_toggle=on_toggle, custom_id="dark")

        old = build(False)
        view.add_item(ActionRow(old))
        first = asyncio.create_task(view._scheduled_task(old, make_interaction(user_id=100)))
        await asyncio.wait_for(rebuilt.wait(), 5)
        new = view.children[0].children[0]
        assert new is not old and new.custom_id == old.custom_id
        second = asyncio.create_task(view._scheduled_task(new, make_interaction(user_id=101)))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)

        assert saves == [True]

        await view._scheduled_task(view.children[0].children[0], make_interaction())

        assert saves == [True, False]


class TestStatsCard:
    """Container composition of heading + divider + key_value."""

    def test_returns_container(self):
        result = stats_card("Stats", {"Members": 5})
        assert isinstance(result, Container)

    def test_auto_heading_prefix(self):
        result = stats_card("Server Info", {"Members": 5})
        # First child should be a TextDisplay containing "## Server Info"
        first = list(result.children)[0]
        assert isinstance(first, TextDisplay)
        assert "## Server Info" in first.content

    def test_pre_formatted_heading_preserved(self):
        result = stats_card("### Small Heading", {"Members": 5})
        first = list(result.children)[0]
        assert first.content == "### Small Heading"

    def test_footer_appended(self):
        result = stats_card("Stats", {"K": 1}, footer="Updated now")
        last = list(result.children)[-1]
        assert isinstance(last, TextDisplay)
        assert "-# Updated now" in last.content

    def test_no_footer_by_default(self):
        result = stats_card("Stats", {"K": 1})
        children = list(result.children)
        # heading, divider, key_value → 3 children
        assert len(children) == 3


class TestRenderProgress:
    """The bar as a string, for callers inlining it into a row."""

    def test_returns_a_string_not_a_component(self):
        assert isinstance(render_progress(5, 10), str)

    def test_the_builder_composes_the_same_string(self):
        """One renderer, so the two can never drift apart."""
        assert progress_bar(7, 10, width=10).content == render_progress(7, 10, width=10)

    def test_width_bounds_the_bar_however_large_the_value(self):
        """A hand-rolled glyph loop grows a cell per unit; this does not."""
        bar = render_progress(400, 5, width=5, show_percent=False)
        assert len(bar) == 7  # five cells plus the two brackets

    def test_rejects_a_non_numeric_value(self):
        with pytest.raises(TypeError, match="render_progress: value must be a number"):
            render_progress("x", 10)

    def test_rejects_a_non_positive_max(self):
        with pytest.raises(ValueError, match="render_progress: max_value must be positive"):
            render_progress(1, 0)

    @pytest.mark.parametrize("glyph", ["filled", "empty"])
    def test_a_glyph_that_is_not_a_str_is_refused(self, glyph):
        """One int glyph raised Python's operand error; two drew the bar as a number."""
        with pytest.raises(TypeError, match=rf"render_progress: {glyph} must be a str"):
            render_progress(5, 10, **{glyph: 5})

    def test_two_int_glyphs_are_refused_rather_than_drawn_as_a_number(self):
        with pytest.raises(TypeError, match="filled must be a str"):
            render_progress(5, 10, filled=1, empty=1)

    @pytest.mark.parametrize(
        "value, total, cells, percent",
        [
            (5, 8, 5, 63),
            (11, 16, 6, 69),
            (13, 16, 7, 81),
            (57, 200, 2, 29),
            (199, 200, 7, 99),
            (8, 8, 8, 100),
        ],
        ids=["half-percent", "half-cell-even", "half-cell-odd", "exact-half", "nearly", "done"],
    )
    def test_halves_round_up_and_only_a_finished_bar_is_full(self, value, total, cells, percent):
        """Rounded half to even, 5 of 8 read 62%, 13 of 16 drew the same bar as 11
        of 16, and 199 of 200 drew a full bar at 100%. 57 of 200 is an exact half
        that the float product (28.499999999999996) reads as below one."""
        assert render_progress(value, total, width=8) == (
            f"[{'█' * cells}{'░' * (8 - cells)}] {percent}%"
        )

    @pytest.mark.parametrize(
        "value, total, cells, percent",
        [(0.285, 1, 2, 29), (0.3, 0.8, 3, 38), (0.9, 1.6, 5, 56)],
        ids=["half-percent", "half-percent-of-float", "half-cell"],
    )
    def test_a_float_rounds_as_it_reads(self, value, total, cells, percent):
        """Rounded on the binary value, 0.285 of 1 read 28%: the float 0.285 sits
        a hair under 57/200, and 0.9 of 1.6 (4.5 cells) drew four."""
        assert render_progress(value, total, width=8) == (
            f"[{'█' * cells}{'░' * (8 - cells)}] {percent}%"
        )

    def test_an_infinite_max_draws_an_empty_bar(self):
        assert render_progress(5, math.inf, width=4) == "[░░░░] 0%"


class TestProgressBar:
    """text-based progress bar as TextDisplay."""

    @pytest.mark.parametrize("args", [(5, math.nan), (math.nan, 10)], ids=["max", "value"])
    def test_nan_is_refused(self, args):
        """NaN passed every comparison and drew a full bar at 100%."""
        with pytest.raises(ValueError, match="must be a number, got nan"):
            progress_bar(*args)

    @pytest.mark.parametrize("width", [2.5, math.nan, "5"], ids=["float", "nan", "str"])
    def test_a_width_that_is_not_an_int_is_refused(self, width):
        """A float width reached the glyph multiplication with Python's own message."""
        with pytest.raises(TypeError, match="width must be an int"):
            progress_bar(5, 10, width=width)

    def test_returns_text_display(self):
        result = progress_bar(5, 10)
        assert isinstance(result, TextDisplay)

    def test_percent_default(self):
        result = progress_bar(7, 10, width=10)
        assert "70%" in result.content

    def test_hide_percent(self):
        result = progress_bar(7, 10, show_percent=False)
        assert "%" not in result.content

    def test_clamp_overshoot(self):
        result = progress_bar(15, 10, width=5)
        assert "100%" in result.content

    def test_clamp_undershoot(self):
        result = progress_bar(-5, 10, width=5)
        assert "0%" in result.content

    def test_zero_max_raises(self):
        with pytest.raises(ValueError, match="max_value must be positive"):
            progress_bar(5, 0)

    def test_zero_width_raises(self):
        with pytest.raises(ValueError, match="width must be positive"):
            progress_bar(5, 10, width=0)


class TestTabNav:
    """ActionRow of tab-styled buttons for manual-control views."""

    def test_returns_action_row(self):
        result = tab_nav({"A": _noop, "B": _noop})
        assert isinstance(result, ActionRow)

    def test_a_tab_with_neither_a_label_nor_an_emoji_raises(self):
        from cascadeui import RowButton

        with pytest.raises(ValueError, match=r"^tab_nav: the tab key 'home' has neither"):
            tab_nav([RowButton("A", _noop), RowButton(None, _noop, key="home")])

    def test_first_tab_active_by_default(self):
        result = tab_nav({"A": _noop, "B": _noop})
        buttons = list(result.children)
        assert buttons[0].style == discord.ButtonStyle.primary
        assert buttons[1].style == discord.ButtonStyle.secondary

    def test_explicit_active(self):
        result = tab_nav({"A": _noop, "B": _noop, "C": _noop}, active="B")
        buttons = list(result.children)
        assert buttons[0].style == discord.ButtonStyle.secondary
        assert buttons[1].style == discord.ButtonStyle.primary
        assert buttons[2].style == discord.ButtonStyle.secondary

    def test_unknown_active_raises(self):
        with pytest.raises(ValueError, match=r"active='X' names no tab \(labels: \['A'\]\)"):
            tab_nav({"A": _noop}, active="X")

    def test_empty_raises(self):
        with pytest.raises(ValueError, match="must not be empty"):
            tab_nav({})

    def test_overflow_raises(self):
        with pytest.raises(ValueError, match="one ActionRow holds at most 5"):
            tab_nav({str(i): _noop for i in range(6)})

    def test_two_param_callback_refused(self):
        with pytest.raises(TypeError, match=r"cannot be called with \(interaction\)"):
            tab_nav({"Stats": _noop_with_value})

    def test_tabs_set_their_own_emoji_and_disabled(self):
        from cascadeui import RowButton

        row = tab_nav(
            [
                RowButton("Stats", _noop, emoji="\N{BAR CHART}"),
                RowButton("Admin", _noop, disabled=True),
            ],
            active="Admin",
        )

        stats, admin = row.children
        assert (str(stats.emoji), stats.disabled, stats.style) == (
            "\N{BAR CHART}",
            False,
            discord.ButtonStyle.secondary,
        )
        assert (admin.emoji, admin.disabled, admin.style) == (
            None,
            True,
            discord.ButtonStyle.primary,
        )

    def test_a_keyed_id_stays_with_its_tab_when_one_before_it_goes(self):
        """Tab ids named positions, so removing a tab moved the next one onto
        its id, and a press on a copy of the message drawn before the change
        opened the wrong tab."""
        from cascadeui import RowButton

        def ids(labels):
            entries = [RowButton(label, _noop, key=label.lower()) for label in labels]
            return {b.label: b.custom_id for b in tab_nav(entries, custom_id="tabs").children}

        before = ids(["Stats", "History", "Help"])
        after = ids(["Stats", "Help"])

        assert after == {"Stats": "tabs_stats", "Help": "tabs_help"}
        assert after["Help"] == before["Help"]

    def test_a_tab_that_sets_its_own_style_is_refused(self):
        """Tabs take their style from which one is active; a per-tab style
        would be accepted and never shown."""
        from cascadeui import RowButton

        with pytest.raises(ValueError, match=r"^tab_nav: tab 'A' sets a style"):
            tab_nav([RowButton("A", _noop, style=discord.ButtonStyle.danger)])

    @pytest.mark.parametrize("form", ["pairs", "entries"])
    def test_tabs_that_share_a_label_are_kept(self, form):
        """Pairs were folded into a dict, which kept the second tab and dropped
        the first unseen."""
        from cascadeui import RowButton

        tabs = (
            [("A", _noop), ("A", _noop)]
            if form == "pairs"
            else [RowButton("A", _noop, key="a1"), RowButton("A", _noop, key="a2")]
        )
        row = tab_nav(tabs)

        assert [b.label for b in row.children] == ["A", "A"]
        assert [b.style for b in row.children] == [
            discord.ButtonStyle.primary,
            discord.ButtonStyle.secondary,
        ]

    def test_an_active_naming_two_tabs_is_refused(self):
        with pytest.raises(ValueError, match=r"^tab_nav: active='A' names 2 tabs; a tab is named"):
            tab_nav([("A", _noop), ("A", _noop)], active="A")

    def test_active_names_a_tab_by_its_key(self):
        from cascadeui import RowButton

        row = tab_nav(
            [RowButton("A", _noop, key="first"), RowButton("A", _noop, key="second")],
            active="second",
        )

        assert [b.style for b in row.children] == [
            discord.ButtonStyle.secondary,
            discord.ButtonStyle.primary,
        ]

    def test_icon_only_tabs_mark_one_tab_active_and_are_named_by_key(self):
        """``active`` defaulted to the first tab's label, which every unlabelled
        tab shares, so all of them would have drawn active."""
        from cascadeui import RowButton

        tabs = [
            RowButton(None, _noop, emoji="\N{HOUSE BUILDING}", key="home"),
            RowButton(None, _noop, emoji="\N{GEAR}", key="settings"),
        ]

        assert [b.style for b in tab_nav(tabs).children] == [
            discord.ButtonStyle.primary,
            discord.ButtonStyle.secondary,
        ]
        assert [b.style for b in tab_nav(tabs, active="settings").children] == [
            discord.ButtonStyle.secondary,
            discord.ButtonStyle.primary,
        ]

    def test_an_unknown_active_lists_the_keys_too(self):
        from cascadeui import RowButton

        with pytest.raises(ValueError, match=r"names no tab \(labels: \['A'\]; keys: \['a'\]\)"):
            tab_nav([RowButton("A", _noop, key="a")], active="X")

    @pytest.mark.parametrize(
        "entry, error, message",
        [
            (dict(key="0"), ValueError, r"^tab_nav: tabs would share the custom_id suffix '0'"),
            (
                dict(disabled=1),
                TypeError,
                r"^tab_nav, the tab at position 1: disabled must be a bool",
            ),
        ],
    )
    def test_a_bad_entry_names_tab_nav(self, entry, error, message):
        from cascadeui import RowButton

        with pytest.raises(error, match=message):
            tab_nav([("A", _noop), RowButton("B", _noop, **entry)], custom_id="t")

    def test_allow_reselect_disables_no_tab_and_is_a_bool(self):
        from cascadeui import RowButton

        tabs = [RowButton("A", _noop), RowButton("B", _noop), RowButton("C", _noop, disabled=True)]

        for allow in (True, False):
            row = tab_nav(tabs, active="B", allow_reselect=allow)
            assert [b.disabled for b in row.children] == [False, False, True]
        with pytest.raises(TypeError, match="^tab_nav: allow_reselect must be a bool, got str"):
            tab_nav(tabs, allow_reselect="no")


# // ========================================( Paginated Region )======================================== // #


class _FakeHost:
    """Minimal stand-in for the StatefulLayoutView a region captures.

    Records build_ui / refresh / defer / respond / open_modal calls so the
    region's callbacks can be exercised without the full view machinery.
    """

    def __init__(self, *, finished=False, async_build=False):
        self.build_calls = 0
        self.refresh_calls = 0
        self._finished = finished
        self._async_build = async_build
        self.answered = []
        self.responded = []
        self.opened_modal = None

    def is_finished(self):
        return self._finished

    def build_ui(self):
        self.build_calls += 1
        if self._async_build:

            async def _done():
                return None

            return _done()

    async def refresh(self, **kwargs):
        self.refresh_calls += 1

    async def _render_as_answer(self, interaction, render, item):
        self.answered.append(interaction)
        await render()

    async def respond(self, interaction, content, **kwargs):
        self.responded.append(content)

    async def open_modal(self, interaction, modal):
        self.opened_modal = modal

    async def _answer_if_closed(self, interaction, item):
        return self._finished


class _OnLoadHost:
    """Host that builds in on_load (no build_ui) -- exercises reload() fallback.

    The modern preload-based view shape: a view defines ``on_load`` rather
    than ``build_ui``, so the region's ``_rerender`` must route through
    ``reload`` (on_load + refresh) instead of the build_ui seam.
    """

    def __init__(self):
        self.reload_calls = 0
        self.refresh_calls = 0
        self._finished = False

    def is_finished(self):
        return self._finished

    async def reload(self):
        self.reload_calls += 1

    async def refresh(self, **kwargs):
        self.refresh_calls += 1


def _ids(row):
    return [b.custom_id for b in row.children]


class TestPaginatedRegionConstruction:
    """PaginatedRegion validates its construction arguments at __init__."""

    def test_per_page_zero_raises(self):
        with pytest.raises(ValueError, match="per_page must be a positive int"):
            PaginatedRegion(per_page=0)

    def test_per_page_negative_raises(self):
        with pytest.raises(ValueError, match="per_page must be a positive int"):
            PaginatedRegion(per_page=-1)

    def test_per_page_bool_raises(self):
        # bool is an int subclass; True must not slip through as per_page=1.
        with pytest.raises(TypeError, match="per_page must be a positive int"):
            PaginatedRegion(per_page=True)

    def test_jump_threshold_zero_raises(self):
        # jump_threshold is a class attribute (mirrors PaginatedLayoutView);
        # a bad override fails at class-definition time, not construction.
        with pytest.raises(ValueError, match="jump_threshold must be a positive int or None"):

            class _R(PaginatedRegion):
                jump_threshold = 0

    def test_jump_threshold_bool_raises(self):
        with pytest.raises(TypeError, match="jump_threshold must be a positive int or None"):

            class _R(PaginatedRegion):
                jump_threshold = True

    def test_bad_button_style_raises(self):
        # Mirrors _BasePaginatedMixin: a bad nav-button style fails at
        # class-definition time, not when the button is built.
        with pytest.raises(TypeError, match="must be a discord.ButtonStyle"):

            class _R(PaginatedRegion):
                prev_button_style = "green"

    def test_bad_button_label_raises(self):
        # A non-str label fails at class-definition time, not at render.
        with pytest.raises(TypeError, match="must be a str or None"):

            class _R(PaginatedRegion):
                next_button_label = 42

    def test_bad_button_emoji_raises(self):
        with pytest.raises(TypeError, match="must be a str, discord.Emoji"):

            class _R(PaginatedRegion):
                next_button_emoji = 123

    def test_an_emoji_stands_in_for_the_default_arrow(self):
        """An arrow given an emoji showed its default glyph beside it."""

        class _R(PaginatedRegion):
            prev_button_emoji = "\N{LEFTWARDS BLACK ARROW}"

        region = _R(items=list(range(10)), per_page=1)
        buttons = region.control_buttons(RenderableLayoutView(interaction=make_interaction()))
        prev = next(b for b in buttons if b.custom_id.endswith("_prev"))
        after = next(b for b in buttons if b.custom_id.endswith("_next"))

        assert (prev.label, str(prev.emoji)) == (None, "\N{LEFTWARDS BLACK ARROW}")
        assert (after.label, after.emoji) == ("▶", None)

    def test_empty_key_raises(self):
        with pytest.raises(ValueError, match="key must be a non-empty str"):
            PaginatedRegion(key="")

    @pytest.mark.parametrize("items", ["abc", 5], ids=["str", "int"])
    def test_items_that_are_not_a_list_of_items_are_refused(self, items):
        """A str paged one character at a time, through the constructor and the setter."""
        with pytest.raises(TypeError, match="PaginatedRegion: items must be a list"):
            PaginatedRegion(items=items)
        region = PaginatedRegion(items=[1, 2])
        with pytest.raises(TypeError, match="PaginatedRegion: items must be a list"):
            region.items = items
        assert region.items == [1, 2]

    @pytest.mark.parametrize("index", [1.5, "1", True], ids=["float", "str", "bool"])
    async def test_a_page_index_that_is_not_an_int_is_refused(self, index):
        """A float was stored as the page; show_page then fired its hook with it."""
        calls = []

        class _R(PaginatedRegion):
            async def on_page_changed(self, page):
                calls.append(page)

        region = _R(items=list(range(30)), per_page=5)
        with pytest.raises(TypeError, match="PaginatedRegion: a page index must be an int"):
            region.set_page(index)
        assert region.page == 0

        region._view = MagicMock()
        with pytest.raises(TypeError, match="PaginatedRegion: a page index must be an int"):
            await region.show_page(index)
        assert calls == []
        assert region.page == 0

    def test_a_threshold_of_none_never_shows_the_jump_buttons(self):
        class _R(PaginatedRegion):
            jump_threshold = None

        region = _R(items=list(range(100)), per_page=1)
        ids = {b.custom_id for row in region.controls(MagicMock()) for b in row.children}

        assert {"region_page_prev", "region_page_next"} <= ids
        assert not ids & {"region_page_first", "region_page_last", "region_page_goto"}

    def test_defaults(self):
        region = PaginatedRegion()
        assert region.page == 0
        assert region.items == []
        assert region.page_count == 1

    def test_bad_indicator_format_placeholder_raises(self):
        # PaginatedRegion validates its own copy of this check -- it does
        # not inherit _StatefulMixin, so _FORMAT_ATTRS never runs here.
        with pytest.raises(ValueError, match="indicator_button_format is not a valid"):

            class _R(PaginatedRegion):
                indicator_button_format = "{pagee}/{total}"

    def test_non_str_indicator_format_raises(self):
        with pytest.raises(TypeError, match="indicator_button_format must be a str or None"):

            class _R(PaginatedRegion):
                indicator_button_format = 5

    def test_valid_indicator_format_accepted(self):
        class _R(PaginatedRegion):
            indicator_button_format = "{page} of {total}"

        assert _R.indicator_button_format == "{page} of {total}"


class TestPaginatedRegionSlicing:
    """The region owns the slice math: page_count, page_items, clamping."""

    def test_page_count_ceils(self):
        region = PaginatedRegion(per_page=3, items=list(range(10)))
        assert region.page_count == 4  # ceil(10 / 3)

    def test_page_count_minimum_one(self):
        region = PaginatedRegion(per_page=5, items=[])
        assert region.page_count == 1

    def test_page_items_first_page(self):
        region = PaginatedRegion(per_page=3, items=list(range(10)))
        assert region.page_items == [0, 1, 2]

    def test_page_items_tracks_page(self):
        region = PaginatedRegion(per_page=3, items=list(range(10)))
        region.set_page(1)
        assert region.page_items == [3, 4, 5]

    def test_set_page_clamps_high(self):
        region = PaginatedRegion(per_page=3, items=list(range(10)))
        region.set_page(99)
        assert region.page == 3  # last page
        assert region.page_items == [9]

    def test_set_page_clamps_low(self):
        region = PaginatedRegion(per_page=3, items=list(range(10)))
        region.set_page(-5)
        assert region.page == 0

    def test_items_setter_reclamps(self):
        region = PaginatedRegion(per_page=3, items=list(range(10)))
        region.set_page(3)
        # Data shrinks under the cursor -- the page must clamp back in range.
        region.items = [1, 2]
        assert region.page == 0

    def test_set_page_defers_clamping_until_items_arrive(self):
        """A host that loads items in on_load sets the page before they land.

        restore_nav_state runs ahead of on_load, so a page carried across a
        pop reaches an empty region. Clamping there would rewrite it to zero
        and lose the user's place for a list that is about to exist.
        """
        region = PaginatedRegion(per_page=3, items=[])
        region.set_page(3)
        assert region.page == 3  # held, not clamped against an empty list

        region.items = list(range(10))  # on_load lands
        assert region.page == 3
        assert region.page_items == [9]

    def test_a_from_end_index_resolves_against_the_items_that_arrive(self):
        """``set_page(-1)`` names the last page of the next render, not this one.

        ``show_page`` seeks and then re-renders, and the host's ``on_load``
        assigns fresh items during that render. Resolved against the list in
        hand, a negative index leaves the cursor on the old last page whenever
        the new list crossed a ``per_page`` boundary, so the row that prompted
        the jump renders off-screen.
        """
        region = PaginatedRegion(per_page=4, items=list(range(8)))
        region.set_page(-1)
        assert region.page == 1  # last page of the list in hand

        region.items = list(range(9))  # the render loads one more, crossing 4
        assert region.page == 2
        assert region.page_items == [8]

    def test_an_explicit_move_drops_a_pending_from_end_index(self):
        """Only an unconsumed seek re-resolves; a later move is the user's."""
        region = PaginatedRegion(per_page=4, items=list(range(8)))
        region.set_page(-1)
        region.set_page(0)

        region.items = list(range(9))
        assert region.page == 0

    def test_deferred_page_still_clamps_once_the_list_is_known(self):
        """Holding the index is not the same as trusting it."""
        region = PaginatedRegion(per_page=3, items=[])
        region.set_page(99)

        region.items = list(range(10))

        assert region.page == 3  # last real page

    def test_page_items_clamps_an_out_of_range_index_on_read(self):
        """Nothing out of range can render, even while the clamp is deferred."""
        region = PaginatedRegion(per_page=3, items=[])
        region.set_page(9)

        assert region.page_items == []
        assert region.page == 0  # the read corrected it

    def test_a_negative_index_on_an_empty_region_resolves_to_zero_and_waits(self):
        """With no items there is one page, so the immediate resolution is
        zero. The request is still held: an index counted from an end the
        region does not have yet is answered when the items arrive."""
        region = PaginatedRegion(per_page=3, items=[])
        region.set_page(-5)
        assert region.page == 0

        region.items = list(range(30))  # ten pages; -5 counts back from ten
        assert region.page == 5

    def test_carousel_per_page_one(self):
        region = PaginatedRegion(per_page=1, items=["a", "b", "c"])
        assert region.page_count == 3
        assert region.page_items == ["a"]


class TestPaginatedRegionControls:
    """controls() captures the host and returns the nav row when warranted."""

    def test_single_page_returns_empty(self):
        region = PaginatedRegion(per_page=10, items=[1, 2, 3])
        assert region.controls(_FakeHost()) == []

    def test_becomes_single_page_after_shrink(self):
        # A region that was multi-page drops its nav row once the data
        # shrinks to one page -- controls() re-evaluates page_count per call.
        region = PaginatedRegion(per_page=5, items=list(range(10)))
        region.controls(_FakeHost())  # multi-page
        region.items = [1, 2]
        assert region.controls(_FakeHost()) == []

    def test_multi_page_returns_one_row(self):
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        rows = region.controls(_FakeHost())
        assert len(rows) == 1
        assert isinstance(rows[0], ActionRow)

    def test_controls_captures_view(self):
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        host = _FakeHost()
        region.controls(host)
        assert region._view is host

    def test_below_threshold_three_buttons(self):
        # 3 pages, threshold 5 -> prev / indicator / next only.
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        rows = region.controls(_FakeHost())
        assert _ids(rows[0]) == [
            "region_page_prev",
            "region_page_indicator",
            "region_page_next",
        ]

    def test_at_threshold_five_buttons(self):
        # 5 pages, threshold 5 -> first / prev / goto / next / last.
        region = PaginatedRegion(per_page=2, items=list(range(10)))
        rows = region.controls(_FakeHost())
        assert _ids(rows[0]) == [
            "region_page_first",
            "region_page_prev",
            "region_page_goto",
            "region_page_next",
            "region_page_last",
        ]

    def test_distinct_keys_avoid_collision(self):
        left = PaginatedRegion(per_page=2, items=list(range(6)), key="left")
        right = PaginatedRegion(per_page=2, items=list(range(6)), key="right")
        lids = set(_ids(left.controls(_FakeHost())[0]))
        rids = set(_ids(right.controls(_FakeHost())[0]))
        assert lids.isdisjoint(rids)

    def test_disabled_at_first_page(self):
        region = PaginatedRegion(per_page=2, items=list(range(10)))
        row = region.controls(_FakeHost())[0]
        state = {b.custom_id: b.disabled for b in row.children}
        assert state["region_page_first"] is True
        assert state["region_page_prev"] is True
        assert state["region_page_next"] is False
        assert state["region_page_last"] is False

    def test_disabled_at_last_page(self):
        region = PaginatedRegion(per_page=2, items=list(range(10)))
        region.set_page(4)
        row = region.controls(_FakeHost())[0]
        state = {b.custom_id: b.disabled for b in row.children}
        assert state["region_page_first"] is False
        assert state["region_page_prev"] is False
        assert state["region_page_next"] is True
        assert state["region_page_last"] is True


class TestPaginatedRegionControlButtons:
    """control_buttons() returns the nav buttons unwrapped for host composition."""

    def test_single_page_returns_empty(self):
        region = PaginatedRegion(per_page=10, items=[1, 2, 3])
        assert region.control_buttons(_FakeHost()) == []

    def test_returns_bare_button_list_not_row(self):
        # Unlike controls(), control_buttons() returns the buttons directly.
        region = PaginatedRegion(per_page=2, items=list(range(10)))
        buttons = region.control_buttons(_FakeHost())
        assert not isinstance(buttons, ActionRow)
        assert all(not isinstance(b, ActionRow) for b in buttons)
        assert [b.custom_id for b in buttons] == [
            "region_page_first",
            "region_page_prev",
            "region_page_goto",
            "region_page_next",
            "region_page_last",
        ]

    def test_captures_view(self):
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        host = _FakeHost()
        region.control_buttons(host)
        assert region._view is host

    def test_compact_returns_three_buttons(self):
        # compact drops first/last and forces the clickable go-to middle.
        region = PaginatedRegion(per_page=1, items=list(range(20)))
        buttons = region.control_buttons(_FakeHost(), compact=True)
        assert [b.custom_id for b in buttons] == [
            "region_page_prev",
            "region_page_goto",
            "region_page_next",
        ]

    def test_compact_goto_is_clickable_below_threshold(self):
        # Even with few pages, compact's middle is the go-to button, not
        # the non-interactive indicator -- the jump is compact's whole point.
        region = PaginatedRegion(per_page=2, items=list(range(6)))  # 3 pages < threshold
        buttons = region.control_buttons(_FakeHost(), compact=True)
        goto = buttons[1]
        assert goto.custom_id == "region_page_goto"
        assert goto.disabled is False

    def test_compact_disabled_states(self):
        region = PaginatedRegion(per_page=1, items=list(range(20)))
        first = {b.custom_id: b.disabled for b in region.control_buttons(_FakeHost(), compact=True)}
        assert first["region_page_prev"] is True
        assert first["region_page_next"] is False
        region.set_page(19)
        last = {b.custom_id: b.disabled for b in region.control_buttons(_FakeHost(), compact=True)}
        assert last["region_page_prev"] is False
        assert last["region_page_next"] is True

    def test_full_set_matches_controls_row(self):
        # control_buttons() and controls() build the same buttons; controls()
        # just wraps them in an ActionRow.
        region = PaginatedRegion(per_page=2, items=list(range(10)))
        bare = region.control_buttons(_FakeHost())
        wrapped = region.controls(_FakeHost())[0]
        assert [b.custom_id for b in bare] == _ids(wrapped)

    def test_controls_compact_three_button_row(self):
        region = PaginatedRegion(per_page=1, items=list(range(20)))
        rows = region.controls(_FakeHost(), compact=True)
        assert len(rows) == 1
        assert _ids(rows[0]) == ["region_page_prev", "region_page_goto", "region_page_next"]

    def test_compact_fuses_with_back_exit_in_one_row(self):
        # The carousel use case: three compact pager buttons plus Back and
        # Exit pack into a single five-button ActionRow without overflowing.
        view = StatefulLayoutView()
        region = PaginatedRegion(per_page=1, items=list(range(20)), key="car")
        row = ActionRow(
            *region.control_buttons(view, compact=True),
            view.make_back_button(),
            view.make_exit_button(),
        )
        assert len(row.children) == 5

    def test_full_set_overflows_when_fused(self):
        # The full five-button set is meant for a row of its own; fusing it
        # with other buttons overflows discord.py's five-unit ActionRow cap.
        view = StatefulLayoutView()
        region = PaginatedRegion(per_page=2, items=list(range(10)), key="big")
        with pytest.raises(ValueError):
            ActionRow(*region.control_buttons(view), view.make_back_button())


class TestCompositeHostAccessor:
    """Both stateful composites expose the captured host as read-only ``host``.

    ``on_page_changed`` / ``on_toggle`` overrides that prefetch or respond
    need the host, and the documented public surface previously offered no
    path to it -- consumers reached into ``_view``. Mirrors the
    ``_BaseLeaderboardMixin.bot`` property: a read-only accessor over the
    private capture.
    """

    def test_region_host_none_before_attach(self):
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        assert region.host is None

    def test_region_host_set_by_controls(self):
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        host = _FakeHost()
        region.controls(host)
        assert region.host is host

    def test_region_host_set_by_control_buttons(self):
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        host = _FakeHost()
        region.control_buttons(host)
        assert region.host is host

    def test_region_host_is_read_only(self):
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        with pytest.raises(AttributeError):
            region.host = _FakeHost()

    async def test_region_hook_reads_host_on_page_turn(self):
        seen = []

        class Prefetching(PaginatedRegion):
            async def on_page_changed(self, page):
                seen.append(self.host)

        region = Prefetching(per_page=2, items=list(range(6)))
        host = _FakeHost()
        region.controls(host)
        await region._make_step(1)(make_interaction())
        assert seen == [host]

    def test_collapsible_host_none_before_render(self):
        collapsible = Collapsible(label="More", reveal=lambda: TextDisplay("body"))
        assert collapsible.host is None

    def test_collapsible_host_set_by_render(self):
        collapsible = Collapsible(label="More", reveal=lambda: TextDisplay("body"))
        host = _FakeHost()
        collapsible.render(host)
        assert collapsible.host is host

    def test_collapsible_host_is_read_only(self):
        collapsible = Collapsible(label="More", reveal=lambda: TextDisplay("body"))
        with pytest.raises(AttributeError):
            collapsible.host = _FakeHost()

    async def test_collapsible_hook_reads_host_on_toggle(self):
        seen = []

        class Loading(Collapsible):
            async def on_toggle(self, expanded):
                seen.append(self.host)

        collapsible = Loading(label="More", reveal=lambda: TextDisplay("body"))
        host = _FakeHost()
        collapsible.render(host)
        await collapsible._toggle(make_interaction())
        assert seen == [host]


class TestPaginatedRegionLabels:
    """Indicator and goto labels follow PaginatedLayoutView's conventions."""

    def test_a_label_past_eighty_characters_is_refused_at_definition(self):
        """It reached Discord's limit only at the send, naming the button's path."""
        with pytest.raises(ValueError, match=r"_Long\.prev_button_label is 81 characters"):
            type("_Long", (PaginatedRegion,), {"prev_button_label": "x" * 81})

    def test_indicator_label_default(self):
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        assert region._resolve_indicator_label() == "Page 1/3"

    def test_goto_label_default(self):
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        assert region._resolve_goto_label() == "1/3"

    def test_indicator_label_override(self):
        # indicator_button_label is a class attribute (mirrors the view pattern).
        class _Labeled(PaginatedRegion):
            indicator_button_label = "Items"

        region = _Labeled(per_page=2, items=list(range(6)))
        assert region._resolve_indicator_label() == "Items"
        assert region._resolve_goto_label() == "Items"


class _LoadingHost(RenderableLayoutView):
    """A host whose load writes on both sides of an await; each build records what it saw."""

    def __init__(self, *args, **kwargs):
        self.a = self.b = 0
        self.loading, self.release = asyncio.Event(), asyncio.Event()
        self.composed = []
        super().__init__(*args, **kwargs)
        self._message = AsyncMock()

    async def on_load(self):
        self.a += 1
        self.loading.set()
        await self.release.wait()
        self.b += 1

    def build_ui(self):
        self.composed.append((self.a, self.b))


async def _render_during_a_load(host, render):
    """Start ``render()`` while ``host.load()`` is halfway; return what was built before it ended."""
    load = asyncio.create_task(host.load())
    await asyncio.wait_for(host.loading.wait(), 2)
    rendering = asyncio.create_task(render())
    for _ in range(10):
        await asyncio.sleep(0)
    during = list(host.composed)
    host.release.set()
    await asyncio.wait_for(asyncio.gather(load, rendering), 2)
    return during


class TestPaginatedRegionNavigation:
    """Click callbacks mutate the index and rebuild + refresh the host."""

    async def test_a_page_turn_waits_for_a_load_in_progress(self):
        """A page turn built the host's tree beside its load, from half-loaded data."""
        host = _LoadingHost(interaction=make_interaction(), user_id=1, guild_id=2)
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        region.controls(host)
        host.composed.clear()

        during = await _render_during_a_load(host, lambda: region.show_page(1))

        assert during == []
        assert host.composed == [(1, 1)]

    async def test_a_page_turn_gathered_from_the_hosts_own_load_does_not_wait_for_it(self):
        """The load held the turn and awaited the page turn, which waited for
        the turn, so neither finished."""

        class _GatheringHost(RenderableLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.region = PaginatedRegion(
                    items=[TextDisplay(f"row {i}") for i in range(9)], per_page=3
                )
                self.jump = False

            def build_ui(self):
                self.clear_items()
                for item in self.region.page_items:
                    self.add_item(item)
                for item in self.region.controls(self):
                    self.add_item(item)

            async def on_load(self):
                self.build_ui()
                if self.jump:
                    await asyncio.gather(self.region.show_page(2))

        host = _GatheringHost(interaction=make_interaction(), user_id=1, guild_id=2)
        await host.send()
        host.jump = True

        await asyncio.wait_for(host.reload(), 2)

        assert host.region.page == 2

    def test_a_subclass_keeps_its_own_items_apart_from_the_regions(self):
        """A subclass's own ``self._items`` replaced the region's item list past its setter, so the
        list went unchecked and the page count and page items read the subclass's data."""

        class _Notes(PaginatedRegion):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self._items = ["a note of its own"]

        region = _Notes(items=[TextDisplay(f"row {i}") for i in range(9)], per_page=3)

        assert region.page_count == 3
        assert [item.content for item in region.page_items] == ["row 0", "row 1", "row 2"]
        assert region._items == ["a note of its own"]

    @pytest.mark.parametrize("from_load", [False, True], ids=["click", "gathered_from_load"])
    async def test_a_page_turn_runs_the_hosts_own_redraw(self, from_load):
        """A host overriding redraw() has it run by a page turn, as a state change runs it. It was
        skipped, so whatever the override added to the panel was missing after every page turn. Its
        super() call joins a page turn gathered from the host's own on_load() instead of waiting."""

        class _OwnRedrawHost(RenderableLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.region = PaginatedRegion(
                    items=[TextDisplay(f"row {i}") for i in range(9)], per_page=3
                )
                self.redrawn = []
                self.jump = False

            def build_ui(self):
                self.clear_items()
                for item in self.region.page_items:
                    self.add_item(item)
                for item in self.region.controls(self):
                    self.add_item(item)

            async def on_load(self):
                self.build_ui()
                if self.jump:
                    await asyncio.gather(self.region.show_page(2))

            async def redraw(self):
                self.redrawn.append(self.region.page)
                return await super().redraw()

        host = _OwnRedrawHost(interaction=make_interaction(), user_id=1, guild_id=2)
        await host.send()
        if from_load:
            host.jump = True
            await asyncio.wait_for(host.reload(), 2)
        else:
            await asyncio.wait_for(host.region.show_page(2), 2)

        assert host.region.page == 2
        # A reload then draws once more through the override, on the page the turn left.
        assert host.redrawn == ([2, 2] if from_load else [2])
        shown = [c.content for c in host.walk_children() if isinstance(c, TextDisplay)]
        assert shown == ["row 6", "row 7", "row 8"]

    @pytest.mark.parametrize("spawn", ["gather", "task"])
    async def test_a_page_turn_from_a_state_renders_child_task_does_not_wait_for_it(self, spawn):
        """The page turn waited for the state render to finish, and the render
        was awaiting the page turn, so neither finished and the view stopped
        rendering state changes."""

        class _NotifiedHost(RenderableLayoutView):
            subscribed_actions = {"JUMP"}

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.region = PaginatedRegion(
                    items=[TextDisplay(f"row {i}") for i in range(9)], per_page=3
                )

            def build_ui(self):
                self.clear_items()
                for item in self.region.page_items:
                    self.add_item(item)
                for item in self.region.controls(self):
                    self.add_item(item)

            async def on_state_changed(self, state):
                if spawn == "gather":
                    await asyncio.gather(self.region.show_page(2))
                else:
                    await asyncio.create_task(self.region.show_page(2))

        host = _NotifiedHost(interaction=make_interaction(), user_id=1, guild_id=2)
        host.build_ui()
        await host.send()

        await asyncio.wait_for(host.dispatch("JUMP"), 2)

        assert host.region.page == 2

    @pytest.mark.parametrize("where", ["on_load", "on_state_changed"])
    async def test_a_page_turn_gathered_in_a_tab_host_does_not_wait_for_it(self, where):
        """A region in a tab, turned from the host's own load or state render
        through gather(), waited for the turn that render held, so neither
        finished."""
        from cascadeui import TabLayoutView

        class _TabHost(TabLayoutView):
            subscribed_actions = {"JUMP"}

            def __init__(self, **kwargs):
                self.region = PaginatedRegion(
                    items=[f"row {i}" for i in range(9)], per_page=3, key="r"
                )
                self.jump = False
                super().__init__(tabs={"Main": self._main, "Other": self._main}, **kwargs)

            async def _main(self):
                rows = [TextDisplay(row) for row in self.region.page_items]
                return [Container(*rows), *self.region.controls(self)]

            async def on_load(self):
                await super().on_load()
                if where == "on_load" and self.jump:
                    self.jump = False
                    await asyncio.gather(self.region.show_page(2))

            async def on_state_changed(self, state):
                if where == "on_state_changed":
                    await asyncio.gather(self.region.show_page(2))
                await self.refresh()

        host = _TabHost(interaction=make_interaction(), user_id=1, guild_id=2)
        await host.send()
        host.jump = True

        if where == "on_load":
            await asyncio.wait_for(host.reload(), 2)
        else:
            await asyncio.wait_for(host.dispatch("JUMP"), 2)

        shown = [i.content for i in host.walk_children() if isinstance(i, TextDisplay)]
        assert host.region.page == 2 and "row 6" in shown

    async def test_a_page_turn_gathered_in_a_load_hosts_state_render_does_not_wait_for_it(self):
        """A region on a host that renders in on_load, turned from its state
        render through gather(), waited for that render to finish."""

        class _LoadHost(RenderableLayoutView):
            subscribed_actions = {"JUMP"}

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.region = PaginatedRegion(
                    items=[f"row {i}" for i in range(9)], per_page=3, key="r"
                )

            async def on_load(self):
                self.clear_items()
                for row in self.region.page_items:
                    self.add_item(TextDisplay(row))
                for item in self.region.controls(self):
                    self.add_item(item)

            async def on_state_changed(self, state):
                await asyncio.gather(self.region.show_page(2))

        host = _LoadHost(interaction=make_interaction(), user_id=1, guild_id=2)
        await host.send()

        await asyncio.wait_for(host.dispatch("JUMP"), 2)

        shown = [i.content for i in host.walk_children() if isinstance(i, TextDisplay)]
        assert host.region.page == 2 and "row 6" in shown

    @pytest.mark.parametrize("where", ["on_load", "on_state_changed"])
    async def test_two_page_turns_gathered_from_one_render_build_one_at_a_time(self, where):
        """Both turns joined the render and ran the host's async build_ui at
        once on one tree, and one failed on a duplicate custom_id."""

        class _TwoRegions(RenderableLayoutView):
            subscribed_actions = {"JUMP"}

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.a = PaginatedRegion(items=list(range(9)), per_page=3, key="a")
                self.b = PaginatedRegion(items=list(range(9)), per_page=3, key="b")
                self.building = self.most = 0
                self.jump = False
                self.results = None
                self._fill()

            def _fill(self):
                for region in (self.a, self.b):
                    for i in region.page_items:
                        self.add_item(TextDisplay(f"{region._key} {i}"))
                    for item in region.controls(self):
                        self.add_item(item)

            async def build_ui(self):
                self.building += 1
                self.most = max(self.most, self.building)
                try:
                    self.clear_items()
                    await asyncio.sleep(0)
                    self._fill()
                finally:
                    self.building -= 1

            async def _turn_both(self):
                self.results = await asyncio.gather(
                    self.a.show_page(1), self.b.show_page(1), return_exceptions=True
                )

            async def on_load(self):
                if where == "on_load" and self.jump:
                    self.jump = False
                    await self._turn_both()

            async def on_state_changed(self, state):
                if where == "on_state_changed":
                    await self._turn_both()

        host = _TwoRegions(interaction=make_interaction(), user_id=1, guild_id=2)
        await host.send()
        host.jump = True

        if where == "on_load":
            await asyncio.wait_for(host.reload(), 2)
        else:
            await asyncio.wait_for(host.dispatch("JUMP"), 2)

        assert not [r for r in host.results if isinstance(r, BaseException)], host.results
        assert host.most == 1
        assert (host.a.page, host.b.page) == (1, 1)

    async def test_a_page_turn_the_render_did_not_await_keeps_a_reload_out(self):
        """A turn the state render started without awaiting kept building
        after the render ended, beside a reload queued meanwhile."""
        parked, release = asyncio.Event(), asyncio.Event()

        class _Spawning(RenderableLayoutView):
            subscribed_actions = {"JUMP"}

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.region = PaginatedRegion(items=list(range(9)), per_page=3, key="r")
                self.building = self.most = 0
                self.loading = False
                self._fill()

            def _fill(self):
                for i in self.region.page_items:
                    self.add_item(TextDisplay(f"row {i}"))
                for item in self.region.controls(self):
                    self.add_item(item)

            def _enter(self):
                self.building += 1
                self.most = max(self.most, self.building)

            async def build_ui(self):
                self._enter()
                try:
                    self.clear_items()
                    if not parked.is_set():
                        parked.set()
                        await release.wait()
                    self._fill()
                finally:
                    self.building -= 1

            async def on_load(self):
                if not self.loading:
                    return
                self._enter()
                try:
                    self.clear_items()
                    await asyncio.sleep(0)
                    self._fill()
                finally:
                    self.building -= 1

            async def on_state_changed(self, state):
                self.spawned = asyncio.create_task(self.region.show_page(1))
                await asyncio.wait_for(parked.wait(), 2)

        host = _Spawning(interaction=make_interaction(), user_id=1, guild_id=2)
        await host.send()
        await asyncio.wait_for(host.dispatch("JUMP"), 2)
        host.loading = True
        reloading = asyncio.create_task(host.reload())
        for _ in range(20):
            await asyncio.sleep(0)
        assert not reloading.done(), "the reload did not wait for the page turn"
        release.set()
        await asyncio.wait_for(asyncio.gather(host.spawned, reloading), 2)

        assert host.most == 1

    @pytest.mark.parametrize("nested", ["reload", "gathered_reload", "gathered_turn"])
    async def test_a_page_turn_that_needs_the_turn_while_a_reload_waits_finishes(self, nested):
        """A turn the state render started without awaiting outlived it, a
        reload began waiting for it, and the turn's build then needed the
        turn itself: by its own reload(), a reload() it gathered, or a second
        region's page turn it gathered. The reload held the lock while it
        waited, so neither ever finished and the panel stopped changing."""
        parked, release = asyncio.Event(), asyncio.Event()

        class _Host(RenderableLayoutView):
            subscribed_actions = {"JUMP"}

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.a = PaginatedRegion(items=list(range(9)), per_page=3, key="a")
                self.b = PaginatedRegion(items=list(range(9)), per_page=3, key="b")
                self.spawned = None
                self.follow = False
                self.events = []
                self._fill()

            def _fill(self):
                for region in (self.a, self.b):
                    for i in region.page_items:
                        self.add_item(TextDisplay(f"row {i}"))
                    for item in region.controls(self):
                        self.add_item(item)

            async def on_load(self):
                self.events.append(("load", asyncio.current_task().get_name()))

            async def build_ui(self):
                self.clear_items()
                self._fill()
                if self.follow:
                    self.follow = False
                    parked.set()
                    await release.wait()
                    if nested == "reload":
                        await self.reload()
                    elif nested == "gathered_reload":
                        await asyncio.gather(self.reload())
                    else:
                        await asyncio.gather(self.b.show_page(2))
                    self.events.append("turn built")

            async def on_state_changed(self, state):
                self.follow = True
                self.spawned = asyncio.create_task(self.a.show_page(1))
                await asyncio.wait_for(parked.wait(), 2)

        host = _Host(interaction=make_interaction(), user_id=1, guild_id=2)
        await host.send()
        await asyncio.wait_for(host.dispatch("JUMP"), 2)
        reloading = asyncio.create_task(host.reload(), name="taker")
        for _ in range(20):
            await asyncio.sleep(0)
        release.set()
        _, pending = await asyncio.wait({host.spawned, reloading}, timeout=3)
        if pending:
            for task in pending:
                task.cancel()
            await asyncio.wait(pending, timeout=2)

        assert not pending, "the page turn and the reload waited on each other"
        # The waiting reload loads only once the page turn's build is done.
        assert host.events.index(("load", "taker")) > host.events.index("turn built")

    async def test_a_page_turn_queued_behind_a_reload_builds_before_it(self):
        """A load started a page turn without awaiting it, a reload queued
        behind that load, and the page turn's build then queued behind the
        reload for a reload of its own. The waiting reload took the turn as
        though the page turn were idle and loaded while that build sat half
        done."""
        parked, release, finish_load = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class _Host(RenderableLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.a = PaginatedRegion(items=list(range(9)), per_page=3, key="a")
                self.spawned = None
                self.spawn = self.follow = False
                self.events = []
                self._fill()

            def _fill(self):
                for i in self.a.page_items:
                    self.add_item(TextDisplay(f"row {i}"))
                for item in self.a.controls(self):
                    self.add_item(item)

            async def on_load(self):
                self.events.append(("load", asyncio.current_task().get_name()))
                if self.spawn:
                    self.spawn = False
                    self.follow = True
                    self.spawned = asyncio.create_task(self.a.show_page(1))
                    await asyncio.wait_for(parked.wait(), 2)
                    await finish_load.wait()

            async def build_ui(self):
                self.clear_items()
                self._fill()
                if self.follow:
                    self.follow = False
                    parked.set()
                    await release.wait()
                    await self.reload()
                    self.events.append("turn built")

        host = _Host(interaction=make_interaction(), user_id=1, guild_id=2)
        await host.send()
        host.spawn = True
        first = asyncio.create_task(host.reload(), name="first")
        await asyncio.wait_for(parked.wait(), 2)
        taker = asyncio.create_task(host.reload(), name="taker")
        for _ in range(10):
            await asyncio.sleep(0)
        release.set()
        for _ in range(10):
            await asyncio.sleep(0)
        finish_load.set()
        _, pending = await asyncio.wait({first, taker, host.spawned}, timeout=3)
        if pending:
            for task in pending:
                task.cancel()
            await asyncio.wait(pending, timeout=2)

        assert not pending, "the page turn and the reload waited on each other"
        assert host.events.index(("load", "taker")) > host.events.index("turn built")

    async def test_two_page_turns_that_each_need_the_turn_both_finish(self):
        """A load started two regions' page turns without awaiting them, and
        each turn's build called reload() while the load still held the turn.
        Each waiting turn counted the other as still building, so both waited
        for the other to leave and the panel never changed again."""
        from cascadeui.views import base as base_module

        class _Host(RenderableLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.regions = {
                    key: PaginatedRegion(items=list(range(9)), per_page=3, key=key) for key in "ab"
                }
                self.spawned = []
                self.spawn = False
                self.reloads_owed = 0
                self._fill()

            def _fill(self):
                for key, region in self.regions.items():
                    for i in region.page_items:
                        self.add_item(TextDisplay(f"{key} row {i}"))
                    for item in region.controls(self):
                        self.add_item(item)

            async def build_ui(self):
                self.clear_items()
                self._fill()
                if self.reloads_owed:
                    self.reloads_owed -= 1
                    await self.reload()

            async def on_load(self):
                if not self.spawn:
                    return
                self.spawn = False
                self.reloads_owed = len(self.regions)
                self.spawned = [asyncio.create_task(r.show_page(1)) for r in self.regions.values()]
                # Hold the turn until both builds have queued for it.
                await until(
                    lambda: all(
                        base_module._RELOAD_WAITING.get(task) is self for task in self.spawned
                    ),
                    timeout=2,
                )

        host = _Host(interaction=make_interaction(), user_id=1, guild_id=2)
        await host.send()
        host.spawn = True
        await asyncio.wait_for(host.reload(), 2)
        _, pending = await asyncio.wait(set(host.spawned), timeout=3)
        if pending:
            for task in pending:
                task.cancel()
            await asyncio.wait(pending, timeout=2)

        assert not pending, "the two page turns waited on each other"
        assert [region.page for region in host.regions.values()] == [1, 1]

    async def test_a_page_turn_the_render_did_not_await_holds_the_next_render(self):
        """A state render arriving while that turn built ran beside it, and
        ran again only once the turn ended."""
        parked, release = asyncio.Event(), asyncio.Event()

        class _Spawning(RenderableLayoutView):
            subscribed_actions = {"JUMP", "PING"}

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.region = PaginatedRegion(items=list(range(9)), per_page=3, key="r")
                self.building = self.most = self.renders = 0
                self.spawning = False
                self.spawned = None
                self._fill()

            def _fill(self):
                for i in self.region.page_items:
                    self.add_item(TextDisplay(f"row {i}"))
                for item in self.region.controls(self):
                    self.add_item(item)

            async def build_ui(self):
                self.building += 1
                self.most = max(self.most, self.building)
                try:
                    self.clear_items()
                    if self.spawning and not parked.is_set():
                        parked.set()
                        await release.wait()
                    self._fill()
                finally:
                    self.building -= 1

            async def on_state_changed(self, state):
                self.renders += 1
                if not self.spawning:
                    # Set first: an eager task factory runs the page turn
                    # inside create_task.
                    self.spawning = True
                    self.spawned = asyncio.create_task(self.region.show_page(1))
                    await asyncio.wait_for(parked.wait(), 2)
                    return
                await self.build_ui()
                await self.refresh()

        host = _Spawning(interaction=make_interaction(), user_id=1, guild_id=2)
        await host.send()
        await asyncio.wait_for(host.dispatch("JUMP"), 2)
        await asyncio.wait_for(host.dispatch("PING"), 2)
        for _ in range(20):
            await asyncio.sleep(0)
        assert host.renders == 1, "a state render ran while the page turn built"
        release.set()
        await asyncio.wait_for(host.spawned, 2)
        await until(lambda: host.renders == 2)

        assert host.most == 1

    async def test_a_page_turn_awaited_inside_another_ones_build_does_not_wait_for_it(self):
        """Joined turns take turns, and one a joined build itself awaits runs
        inside that build rather than waiting for it."""

        class _Nested(RenderableLayoutView):
            subscribed_actions = {"JUMP"}

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.a = PaginatedRegion(items=list(range(9)), per_page=3, key="a")
                self.b = PaginatedRegion(items=list(range(9)), per_page=3, key="b")
                self.follow = False

            def build_ui(self):
                self.clear_items()
                for region in (self.a, self.b):
                    for item in region.controls(self):
                        self.add_item(item)

            async def on_state_changed(self, state):
                self.follow = True
                await asyncio.gather(self.a.show_page(1))

            async def on_page_changed_a(self):
                if self.follow:
                    self.follow = False
                    await asyncio.gather(self.b.show_page(2))

        host = _Nested(interaction=make_interaction(), user_id=1, guild_id=2)
        host.build_ui()
        await host.send()
        original = host.build_ui

        async def build_then_follow():
            original()
            await host.on_page_changed_a()

        host.build_ui = build_then_follow

        await asyncio.wait_for(host.dispatch("JUMP"), 2)

        assert (host.a.page, host.b.page) == (1, 2)

    @pytest.mark.parametrize("spawn", ["await", "gather"])
    async def test_a_page_turn_inside_a_load_hosts_own_load_raises(self, spawn):
        """A host that renders in on_load would have to load again to show the
        page: a direct call raised reload()'s message naming neither the
        region nor the fix, and one through gather() waited forever."""

        class _LoadHost(RenderableLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.region = PaginatedRegion(
                    items=[f"row {i}" for i in range(9)], per_page=3, key="r"
                )
                self.jump = False

            async def on_load(self):
                self.clear_items()
                for row in self.region.page_items:
                    self.add_item(TextDisplay(row))
                for item in self.region.controls(self):
                    self.add_item(item)
                if self.jump:
                    self.jump = False
                    turn = self.region.show_page(2)
                    await (turn if spawn == "await" else asyncio.gather(turn))

        host = _LoadHost(interaction=make_interaction(), user_id=1, guild_id=2)
        await host.send()
        host.jump = True

        with pytest.raises(RuntimeError, match=r"(?s)inside the on_load\(\).*set_page\(\)"):
            await asyncio.wait_for(host.reload(), 2)
        assert host.region.page == 0

    async def test_a_page_turn_queued_behind_a_load_skips_a_host_that_closed(self):
        host = _LoadingHost(interaction=make_interaction(), user_id=1, guild_id=2)
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        region.controls(host)
        host.composed.clear()
        load = asyncio.create_task(host.load())
        await asyncio.wait_for(host.loading.wait(), 2)
        turning = asyncio.create_task(region.show_page(1))
        for _ in range(10):
            await asyncio.sleep(0)

        await host.exit(delete_message=False)
        host.release.set()
        await asyncio.wait_for(asyncio.gather(load, turning), 2)

        assert host.composed == []

    async def test_a_toggle_whose_build_outlasts_a_close_ships_it_disabled(self):
        """The close froze the half-built tree while an async build awaited.
        The finished tree goes out after it with the controls disabled, as a
        tab or step render's does."""
        building, release = asyncio.Event(), asyncio.Event()

        class _Host(RenderableLayoutView):
            slow = False

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.more = Collapsible(label="More", reveal=lambda: TextDisplay("details"))

            async def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("panel"))
                if self.slow:
                    building.set()
                    await release.wait()
                for item in self.more.render(self):
                    self.add_item(item)

        host = _Host(interaction=make_interaction(), user_id=1, guild_id=2)
        await host.build_ui()
        host._message = MagicMock(id=42)
        host._message.edit = AsyncMock(return_value=host._message)
        host.slow = True
        toggling = asyncio.create_task(host.more._toggle(make_interaction()))
        await asyncio.wait_for(building.wait(), 2)

        await host.exit(delete_message=False)
        shipped = []

        def edit(**kwargs):
            tree = list(kwargs["view"].walk_children())
            shipped.append(
                (
                    [c.content for c in tree if isinstance(c, TextDisplay)],
                    [b.disabled for b in tree if isinstance(b, discord.ui.Button)],
                )
            )
            return host._message

        host._message.edit.side_effect = edit
        release.set()
        await asyncio.wait_for(toggling, 2)

        assert shipped == [(["panel", "details"], [True])]

    async def test_step_next_advances_and_rerenders(self):
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        host = _FakeHost()
        region.controls(host)
        await region._make_step(1)(make_interaction())
        assert region.page == 1
        assert host.build_calls == 1
        assert host.refresh_calls == 1

    async def test_show_page_still_renders_for_a_host_in_its_timeout_window(self):
        """discord.py stops a view before calling ``on_timeout``.

        ``show_page`` is the programmatic jump a host reaches for from
        ``on_timeout`` ("land on the last page as this closes"), so the
        render probe has to read teardown rather than the stopped future.
        """
        builds = []

        class _Host(RenderableLayoutView):
            def build_ui(self):
                builds.append(1)

        host = _Host(interaction=make_interaction(), user_id=1, guild_id=2)
        host._message = AsyncMock()
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        region.controls(host)
        host.stop()
        builds.clear()

        await region.show_page(2)

        assert region.page == 2
        assert builds == [1]

    async def test_show_page_before_the_region_has_a_host_raises_and_moves_nothing(self):
        calls = []

        class Tracked(PaginatedRegion):
            async def on_page_changed(self, page):
                calls.append(page)

        region = Tracked(per_page=2, items=list(range(6)))

        with pytest.raises(RuntimeError, match=r"set_page\(index\)"):
            await region.show_page(2)
        assert region.page == 0
        assert calls == []

    async def test_show_page_without_notify_renders_without_the_hook(self):
        calls = []

        class Tracked(PaginatedRegion):
            async def on_page_changed(self, page):
                calls.append(page)

        region = Tracked(per_page=2, items=list(range(6)))
        host = _FakeHost()
        region.controls(host)

        await region.show_page(2, notify=False)
        assert calls == []
        assert region.page == 2
        assert host.refresh_calls == 1

        await region.show_page(1)
        assert calls == [1]

    async def test_step_prev_clamps_at_zero(self):
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        region.controls(_FakeHost())
        await region._make_step(-1)(make_interaction())
        assert region.page == 0

    async def test_jump_last_tracks_live_count(self):
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        region.controls(_FakeHost())
        await region._make_jump(lambda: region.page_count - 1)(make_interaction())
        assert region.page == 2

    async def test_the_last_button_lands_on_the_page_the_render_loads(self):
        """Resolving at click time is one render too early on a reloading host.

        The button names the last page, then the re-render reloads the host,
        which is where a grown list arrives. Resolved against the count in
        hand, the click lands one page short of the row that prompted it and
        the nav row reports there is a page after this one.
        """

        class _GrowingHost:
            def __init__(self, region, source):
                self.region, self.source = region, source

            def build_ui(self):
                self.region.items = list(self.source)

            async def refresh(self, **kwargs):
                return None

            def is_finished(self):
                return False

        source = list(range(25))
        region = PaginatedRegion(per_page=5, items=list(source))
        rows = region.controls(_GrowingHost(region, source))
        last_button = next(
            child
            for row in rows
            for child in row.children
            if (getattr(child, "custom_id", "") or "").endswith("_last")
        )

        source[:] = list(range(26))  # crosses the per_page boundary
        await last_button.callback(make_interaction())

        assert region.page == region.page_count - 1 == 5
        assert 25 in region.page_items  # the row that prompted the jump

    async def test_jump_first_returns_to_zero(self):
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        region.set_page(2)
        region.controls(_FakeHost())
        await region._make_jump(lambda: 0)(make_interaction())
        assert region.page == 0

    async def test_on_page_changed_fires(self):
        seen = []

        class _Tracked(PaginatedRegion):
            async def on_page_changed(self, page):
                seen.append(page)

        region = _Tracked(per_page=2, items=list(range(6)))
        region.controls(_FakeHost())
        await region._make_step(1)(make_interaction())
        assert seen == [1]

    async def test_a_jump_to_the_page_shown_rerenders_without_the_hook(self):
        seen = []

        class _Tracked(PaginatedRegion):
            async def on_page_changed(self, page):
                seen.append(page)

        region = _Tracked(per_page=2, items=list(range(6)))
        host = _FakeHost()
        region.controls(host)
        await region.show_page(0)
        await region._make_jump(lambda: 0)(make_interaction())
        assert seen == []
        assert host.refresh_calls == 2
        await region._make_step(1)(make_interaction())
        assert seen == [1]

    async def test_a_seek_to_the_last_page_that_moves_only_after_the_reload_is_announced(self):
        """The host's reload grows the list, so the last page is one further on than when asked."""
        seen = []

        class _Tracked(PaginatedRegion):
            async def on_page_changed(self, page):
                seen.append(page)

        region = _Tracked(per_page=2, items=list(range(6)))

        class _Growing(_FakeHost):
            def build_ui(self):
                super().build_ui()
                if self.build_calls == 2:  # the reload the seek runs brings two more rows
                    region.items = list(range(8))

        host = _Growing()
        region.controls(host)
        await region.show_page(2)
        seen.clear()
        await region.show_page(-1)
        assert region.page == 3
        assert seen == [3]
        await region.show_page(-1)
        assert seen == [3]

    async def test_rerender_skips_finished_view(self):
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        host = _FakeHost(finished=True)
        region.controls(host)
        await region._make_step(1)(make_interaction())
        # Index still advances, but no edit is shipped to a dead view.
        assert region.page == 1
        assert host.refresh_calls == 0

    async def test_rerender_awaits_async_build_ui(self):
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        host = _FakeHost(async_build=True)
        region.controls(host)
        await region._make_step(1)(make_interaction())
        assert host.build_calls == 1
        assert host.refresh_calls == 1

    async def test_rerender_uses_reload_for_on_load_host(self):
        # A host that builds in on_load (no build_ui) re-renders via reload().
        region = PaginatedRegion(per_page=2, items=list(range(6)))
        host = _OnLoadHost()
        region.controls(host)
        await region._make_step(1)(make_interaction())
        assert region.page == 1
        assert host.reload_calls == 1


class TestPaginatedRegionGoto:
    """The goto button opens a modal that jumps to a typed page number."""

    async def test_open_goto_sends_modal(self):
        region = PaginatedRegion(per_page=2, items=list(range(10)))
        host = _FakeHost()
        region.controls(host)
        await region._open_goto_modal(make_interaction())
        assert host.opened_modal is not None

    async def test_goto_submit_jumps(self):
        region = PaginatedRegion(per_page=2, items=list(range(10)))
        host = _FakeHost()
        region.controls(host)
        await region._open_goto_modal(make_interaction())
        modal = host.opened_modal
        modal.page_input._value = "3"
        await modal.on_submit(make_interaction())
        assert region.page == 2  # page 3 (1-based) -> index 2
        assert host.refresh_calls == 1
        assert len(host.answered) == 1

    async def test_goto_submit_invalid_responds(self):
        region = PaginatedRegion(per_page=2, items=list(range(10)))
        host = _FakeHost()
        region.controls(host)
        await region._open_goto_modal(make_interaction())
        modal = host.opened_modal
        modal.page_input._value = "a_b"
        await modal.on_submit(make_interaction())
        assert region.page == 0  # unchanged
        # What was typed shows as typed, not as Markdown.
        assert host.responded == ["'a\\_b' is not a valid page number."]
        assert host.refresh_calls == 0

    async def test_goto_submit_clamps_overshoot(self):
        region = PaginatedRegion(per_page=2, items=list(range(10)))  # 5 pages
        host = _FakeHost()
        region.controls(host)
        await region._open_goto_modal(make_interaction())
        modal = host.opened_modal
        modal.page_input._value = "999"
        await modal.on_submit(make_interaction())
        assert region.page == 4  # clamped to last page
        assert host.refresh_calls == 1
        assert len(host.answered) == 1

    async def test_goto_submit_clamps_undershoot(self):
        region = PaginatedRegion(per_page=2, items=list(range(10)))
        host = _FakeHost()
        region.controls(host)
        await region._open_goto_modal(make_interaction())
        modal = host.opened_modal
        modal.page_input._value = "0"  # below the 1-based minimum
        await modal.on_submit(make_interaction())
        assert region.page == 0
        assert host.refresh_calls == 1

    async def test_goto_answers_the_submission_with_the_page(self):
        """The region's go-to answered the submission, then edited the host's
        message through the channel endpoint, which is not ordered with the
        next click's edit."""
        region = PaginatedRegion(per_page=2, items=list(range(10)))

        class _Host(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay(f"rows {region.page_items}"))
                for row in region.controls(self):
                    self.add_item(row)

        host = _Host(interaction=make_interaction())
        host.build_ui()
        host._message = MagicMock()
        host._message.edit = AsyncMock()
        opening = make_interaction()
        await region._open_goto_modal(opening)
        modal = opening.response.send_modal.call_args.args[0]
        modal.page_input._value = "3"
        submit = make_interaction(message=host._message)
        submit.type = discord.InteractionType.modal_submit

        await modal.on_submit(submit)

        assert region.page == 2
        submit.response.edit_message.assert_awaited_once()
        assert "rows [4, 5]" in [
            c.content for c in host.walk_children() if isinstance(c, TextDisplay)
        ]
        submit.response.defer.assert_not_awaited()
        host._message.edit.assert_not_awaited()

    async def test_a_page_the_go_to_cannot_load_is_reported_as_a_click_is(self):
        """The modal is discord.py's own Modal, whose on_error only logs, so the
        page stayed and nothing said why."""
        region = PaginatedRegion(per_page=2, items=list(range(10)))
        reported = []

        class _Host(RenderableLayoutView):
            async def build_ui(self):
                raise ConnectionError("the database is down")

            async def on_error(self, interaction, error, item):
                reported.append((str(error), item, interaction.response.is_done()))
                await super().on_error(interaction, error, item)

        host = _Host(interaction=make_interaction())
        region.controls(host)
        opening = make_interaction()
        await region._open_goto_modal(opening)
        modal = opening.response.send_modal.call_args.args[0]
        modal.page_input._value = "3"
        submit = make_interaction()

        await modal.on_submit(submit)

        assert reported == [("the database is down", modal.page_input, False)]
        shown = submit.response.send_message.await_args.kwargs
        assert shown["embed"].title == "Something went wrong" and shown["ephemeral"] is True

    async def test_goto_submit_after_the_host_closed_says_so_and_stays(self):
        """The modal outlives the host; a page typed after it closed turned
        nothing and said nothing."""
        region = PaginatedRegion(per_page=2, items=list(range(10)))
        host = RenderableLayoutView(interaction=make_interaction())
        region.controls(host)
        opening = make_interaction()
        await region._open_goto_modal(opening)
        modal = opening.response.send_modal.call_args.args[0]
        host.stop()
        modal.page_input._value = "3"
        submit = make_interaction()

        await modal.on_submit(submit)

        assert region.page == 0
        submit.response.send_message.assert_awaited_once()
        assert submit.response.send_message.call_args.args[0] == "This session has ended."

    async def test_goto_submit_after_the_host_closed_is_answered_when_silent(self):
        """The go-to modal is a raw discord.py Modal with no trailing ack, so
        a notice set to None left the submission unanswered."""
        region = PaginatedRegion(per_page=2, items=list(range(10)))
        host = RenderableLayoutView(interaction=make_interaction())
        host.set_class_attribute("session_ended_message", None)
        region.controls(host)
        opening = make_interaction()
        await region._open_goto_modal(opening)
        modal = opening.response.send_modal.call_args.args[0]
        host.stop()
        modal.page_input._value = "3"
        submit = make_interaction()

        await modal.on_submit(submit)

        assert region.page == 0
        submit.response.send_message.assert_not_awaited()
        submit.response.defer.assert_awaited_once()


# // ========================================( Choice Row )======================================== // #


async def _noop_select(interaction, value):
    pass


class TestChoiceRowConstruction:
    """choice_row validates its inputs and rejects bad shapes."""

    def test_empty_raises(self):
        with pytest.raises(ValueError, match="must not be empty"):
            choice_row({}, on_select=_noop_select)

    def test_over_25_raises(self):
        with pytest.raises(ValueError, match="Discord takes at most 25"):
            choice_row({str(i): i for i in range(26)}, on_select=_noop_select)

    def test_max_select_options_constant_exported(self):
        from cascadeui import MAX_SELECT_OPTIONS

        assert MAX_SELECT_OPTIONS == 25

    def test_at_limit_is_accepted(self):
        # Exactly MAX_SELECT_OPTIONS is the boundary and must be accepted.
        from cascadeui import MAX_SELECT_OPTIONS

        row = choice_row({str(i): i for i in range(MAX_SELECT_OPTIONS)}, on_select=_noop_select)
        assert row is not None

    def test_bad_threshold_raises(self):
        with pytest.raises(ValueError, match="button_threshold"):
            choice_row({"a": 1}, on_select=_noop_select, button_threshold=9)

    def test_threshold_bool_raises(self):
        with pytest.raises(TypeError, match="button_threshold"):
            choice_row({"a": 1}, on_select=_noop_select, button_threshold=True)

    def test_on_select_not_callable_raises(self):
        with pytest.raises(TypeError, match="on_select callback must be callable"):
            choice_row({"a": 1}, on_select=None)

    def test_one_param_on_select_refused(self):
        with pytest.raises(
            TypeError, match=r"choice_row: on_select callback .*\(interaction, value\)"
        ):
            choice_row({"a": 1}, on_select=_noop)

    def test_star_args_on_select_accepted(self):
        row = choice_row({"a": 1}, on_select=lambda *args: None)
        assert row is not None

    def test_unreadable_signature_on_select_accepted(self):
        # ``min`` has no readable signature; the refusal fails open rather
        # than rejecting what it cannot inspect.
        row = choice_row({"a": 1}, on_select=min)
        assert row is not None

    def test_non_choice_option_raises(self):
        """A two-item pair is now converted, so the rejection needs an entry
        that carries no label and value at all."""
        with pytest.raises(TypeError, match="mapping, a sequence of Choice"):
            choice_row(["a"], on_select=_noop_select)

    def test_three_item_sequence_entry_raises(self):
        with pytest.raises(TypeError, match="mapping, a sequence of Choice"):
            choice_row([("a", 1, "extra")], on_select=_noop_select)

    def test_multi_selected_non_collection_raises(self):
        with pytest.raises(TypeError, match="must be a collection"):
            choice_row({"a": 1, "b": 2}, on_select=_noop_select, selected=1, multi=True)

    def test_multi_selected_str_raises(self):
        # A bare string is the likeliest mistake -- it is iterable, but a
        # single value is not a collection of one-character choices.
        with pytest.raises(TypeError, match="must be a collection"):
            choice_row({"a": 1, "b": 2}, on_select=_noop_select, selected="a", multi=True)

    def test_single_selected_collection_raises(self):
        # The inverse mistake: a collection passed to single-select would hit
        # an unhashable-set TypeError deep in the builder. Raise a directed
        # error at the entry point instead, naming multi=True as the fix.
        with pytest.raises(TypeError, match="must be a single value"):
            choice_row({"a": 1, "b": 2}, on_select=_noop_select, selected=["a"], multi=False)


class TestChoiceRowSingleButtons:
    """Single-select small sets render as a segmented button row."""

    def test_returns_action_row(self):
        row = choice_row({"A": 1, "B": 2}, selected=1, on_select=_noop_select)
        assert isinstance(row, ActionRow)
        assert all(isinstance(b, StatefulButton) for b in row.children)

    def test_active_is_highlighted_and_not_faded(self):
        """Discord fades a disabled button, so the picked option read as switched off."""
        row = choice_row({"A": 1, "B": 2, "C": 3}, selected=2, on_select=_noop_select)
        a, b, c = list(row.children)
        assert b.style == discord.ButtonStyle.primary and b.disabled is False
        assert a.style == discord.ButtonStyle.secondary and a.disabled is False
        assert c.style == discord.ButtonStyle.secondary and c.disabled is False

    def test_none_selected_no_active(self):
        row = choice_row({"A": 1, "B": 2}, on_select=_noop_select)
        assert all(b.style == discord.ButtonStyle.secondary for b in row.children)
        assert all(b.disabled is False for b in row.children)

    def test_custom_styles(self):
        row = choice_row(
            {"A": 1, "B": 2},
            selected=1,
            on_select=_noop_select,
            active_style=discord.ButtonStyle.success,
            inactive_style=discord.ButtonStyle.danger,
        )
        a, b = list(row.children)
        assert a.style == discord.ButtonStyle.success
        assert b.style == discord.ButtonStyle.danger

    def test_choice_input_with_emoji(self):
        row = choice_row(
            [Choice("Goals", 1, emoji="⚽"), Choice("Cards", 2)],
            on_select=_noop_select,
        )
        assert row.children[0].emoji is not None

    def test_custom_id_disambiguates(self):
        left = choice_row({"A": 1}, on_select=_noop_select, custom_id="left")
        right = choice_row({"A": 1}, on_select=_noop_select, custom_id="right")
        lids = {b.custom_id for b in left.children}
        rids = {b.custom_id for b in right.children}
        assert lids.isdisjoint(rids)

    async def test_click_passes_real_value(self):
        seen = {}

        async def on_sel(interaction, value):
            seen["v"] = value

        row = choice_row({"A": "alpha", "B": "beta"}, selected="alpha", on_select=on_sel)
        await list(row.children)[1].original_callback(make_interaction())
        assert seen["v"] == "beta"


class TestChoiceRowDisabled:
    """disabled=True greys out the whole control (buttons or dropdown)."""

    def test_button_form_all_disabled(self):
        row = choice_row(
            {"A": 1, "B": 2, "C": 3}, selected=1, on_select=_noop_select, disabled=True
        )
        assert all(b.disabled is True for b in row.children)

    def test_multi_button_form_all_disabled(self):
        # Multi toggles are never self-disabled, but disabled=True overrides.
        row = choice_row(
            {"A": 1, "B": 2}, selected={1}, on_select=_noop_select, multi=True, disabled=True
        )
        assert all(b.disabled is True for b in row.children)

    def test_dropdown_form_disabled(self):
        opts = {chr(65 + i): i for i in range(8)}  # 8 options -> dropdown
        row = choice_row(opts, on_select=_noop_select, disabled=True)
        select = list(row.children)[0]
        assert select.disabled is True


class TestChoiceRowMultiButtons:
    """Multi-select buttons are toggles; with no minimum, none is disabled."""

    def test_active_set_highlighted_none_disabled(self):
        row = choice_row(
            {"A": 1, "B": 2, "C": 3}, selected={1, 3}, on_select=_noop_select, multi=True
        )
        a, b, c = list(row.children)
        assert a.style == discord.ButtonStyle.primary
        assert b.style == discord.ButtonStyle.secondary
        assert c.style == discord.ButtonStyle.primary
        assert all(btn.disabled is False for btn in (a, b, c))

    async def test_click_active_toggles_off(self):
        seen = {}

        async def on_sel(interaction, values):
            seen["v"] = sorted(values)

        row = choice_row({"A": 1, "B": 2, "C": 3}, selected={1, 3}, on_select=on_sel, multi=True)
        await list(row.children)[0].original_callback(make_interaction())  # click A (active)
        assert seen["v"] == [3]

    async def test_click_inactive_toggles_on(self):
        seen = {}

        async def on_sel(interaction, values):
            seen["v"] = sorted(values)

        row = choice_row({"A": 1, "B": 2, "C": 3}, selected={1, 3}, on_select=on_sel, multi=True)
        await list(row.children)[1].original_callback(make_interaction())  # click B (inactive)
        assert seen["v"] == [1, 2, 3]

    def test_ids_hold_across_renders_whatever_the_selection(self):
        """Each option's callback held its button through a dict, which the id
        derivation compares by the button inside it, so every render gave every
        option a new id and a toggle sent across an unrelated render was
        dropped as a click on a control the view no longer has. The render's
        snapshot of the selection sat in the same closure, so a changed
        selection did the same."""
        view = RenderableLayoutView(interaction=make_interaction())

        def ids(selected):
            view.clear_items()
            row = choice_row(
                {"A": 1, "B": 2}, selected=selected, on_select=_noop_select, multi=True
            )
            view.add_item(row)
            view._stabilize_custom_ids()
            return [b.custom_id for b in row.children]

        first = ids({1})
        assert ids({1}) == first
        assert ids({1, 2}) == first
        assert ids(set()) == first


class _ToggleHost(StatefulLayoutView):
    """Stores the selection on_select reports and rebuilds, as the guide teaches.

    ``rows`` maps a row's name to its options, one multi-select
    ``choice_row`` each; a row's selection lives in ``picked[name]``.
    """

    def __init__(self, *args, rows=None, picked=None, lambda_select=False, min_values=0, **kwargs):
        self.rows = rows or {"main": {"one": 1, "two": 2, "three": 3, "four": 4}}
        self.picked = {name: list(v) for name, v in (picked or {"main": [1]}).items()}
        self.lambda_select = lambda_select
        self.min_values = min_values
        self.selects = []
        super().__init__(*args, **kwargs)
        self.build_ui()

    async def _pick(self, name, interaction, values):
        self.selects.append(sorted(values))
        self.picked[name] = list(values)
        self.build_ui()
        await self.refresh()

    def _on_select(self, name):
        if self.lambda_select:
            return lambda interaction, values: self._pick(name, interaction, values)
        return functools.partial(self._pick, name)

    def build_ui(self):
        self.clear_items()
        for name, options in self.rows.items():
            row = choice_row(
                options,
                selected=self.picked[name],
                multi=True,
                min_values=self.min_values,
                on_select=self._on_select(name),
            )
            self.add_item(card(f"## {name}", row))


def _labelled_button(root, label):
    """The button labelled ``label`` anywhere under ``root``, a view or a container."""
    return next(
        item
        for item in root.walk_children()
        if isinstance(item, discord.ui.Button) and item.label == label
    )


async def _press(view, item):
    """Click ``item`` on ``view``'s message through the view's own dispatch."""
    interaction = make_interaction(message=view._message)
    interaction.data = {"component_type": 2, "custom_id": item.custom_id}
    await view._scheduled_task(item, interaction)
    return interaction


class TestChoiceRowMultiToggleQueued:
    """A toggle queued behind another runs on the button of the render the
    other replaced; it keeps the other toggle's result."""

    @staticmethod
    def _button(view, label, row=0):
        rows = [c for c in view.children if isinstance(c, Container)]
        return _labelled_button(rows[row], label)

    async def _host(self, **kwargs):
        view = _ToggleHost(interaction=make_interaction(), **kwargs)
        await view.send()
        return view

    async def test_a_toggle_queued_behind_another_keeps_it(self):
        """The queued button's snapshot was the selection before the other
        toggle, so it handed on_select a selection without it."""
        view = await self._host()
        two_then = self._button(view, "two")

        await _press(view, self._button(view, "three"))
        await _press(view, two_then)

        assert sorted(view.picked["main"]) == [1, 2, 3]

    async def test_three_toggles_across_two_renders_all_count(self):
        """A selection held by each render alone loses the toggle a later
        render's button never saw."""
        view = await self._host()
        three_then = self._button(view, "three")
        await _press(view, self._button(view, "two"))
        four_next = self._button(view, "four")

        await _press(view, three_then)
        await _press(view, four_next)

        assert sorted(view.picked["main"]) == [1, 2, 3, 4]

    async def test_a_toggle_off_and_a_toggle_on_both_count(self):
        view = await self._host(picked={"main": [1, 3]})
        two_then = self._button(view, "two")

        await _press(view, self._button(view, "three"))
        await _press(view, two_then)

        assert sorted(view.picked["main"]) == [1, 2]

    async def test_two_controls_in_one_view_keep_to_their_own_renders(self):
        """Both rows use the default custom_id and the same options; only
        their callbacks tell them apart. Read as one control, the two rows'
        renders give no single answer, and the queued toggle loses the one
        before it."""
        options = {"one": 1, "two": 2, "three": 3}
        view = await self._host(
            rows={"toppings": options, "sides": options},
            picked={"toppings": [1], "sides": [1]},
        )
        sides_three_then = self._button(view, "three", row=1)

        await _press(view, self._button(view, "two", row=1))
        await _press(view, sides_three_then)

        assert sorted(view.picked["sides"]) == [1, 2, 3]
        assert view.picked["toppings"] == [1]

    async def test_a_callback_rebuilt_each_render_still_finds_its_newest_render(self):
        view = await self._host(lambda_select=True)
        two_then = self._button(view, "two")

        await _press(view, self._button(view, "three"))
        await _press(view, two_then)

        assert sorted(view.picked["main"]) == [1, 2, 3]

    async def test_two_copies_of_one_control_keep_the_render_clicked(self):
        """Two renders of one control on a tree give no single newest
        selection, so a queued toggle keeps what its own render showed rather
        than reading the copy drawn first."""
        options = {"one": 1, "two": 2, "three": 3}
        view = await self._host(
            rows={"shown": options, "main": options}, picked={"shown": [], "main": [1]}
        )
        # One callback for both rows, so the two are one control twice over.
        view._on_select = lambda name: functools.partial(view._pick, "main")
        view.build_ui()
        await view.refresh()
        two_then = self._button(view, "two", row=1)

        await _press(view, self._button(view, "three", row=1))
        await _press(view, two_then)

        assert sorted(view.picked["main"]) == [1, 2]


class TestChoiceRowMultiToggleLate:
    """A toggle sent from a screen that had not yet updated, reaching the bot
    after the previous toggle's edit landed. Every option took a new id when
    the selection changed, so outside a persistent view discord.py found no
    control for it and the toggle was dropped: the user's second option never
    reached on_select."""

    async def test_a_toggle_sent_from_an_older_render_reaches_the_newest_one(self):
        from discord.ui.view import ViewStore

        picks = []

        class Host(StatefulLayoutView):
            auto_defer_delay = 0.05

            def __init__(self, *args, **kwargs):
                self.chosen = []
                super().__init__(*args, **kwargs)
                self.build_ui()

            async def pick(self, interaction, values):
                picks.append(list(values))
                self.chosen = list(values)
                self.build_ui()
                await self.refresh()

            def build_ui(self):
                self.clear_items()
                self.add_item(Container(TextDisplay("Toppings")))
                self.add_item(
                    choice_row(
                        {"A": "a", "B": "b", "C": "c"},
                        selected=self.chosen,
                        multi=True,
                        on_select=self.pick,
                    )
                )

        def clicked(view, custom_id):
            interaction = make_interaction(message=view._message)
            interaction.data = {"component_type": 2, "custom_id": custom_id}
            return interaction

        view = Host(interaction=make_interaction())
        await view.send()
        bot = MagicMock()
        store = ViewStore(MagicMock())
        bot._connection._view_store = store
        view.state_store._wrap_view_store(bot)
        store.add_view(view, view._message.id)
        b_on_screen = _labelled_button(view, "B").custom_id

        a = _labelled_button(view, "A")
        await view._scheduled_task(a, clicked(view, a.custom_id))
        # The edit for the first toggle landed, which registers its render.
        store.add_view(view, view._message.id)
        assert _labelled_button(view, "B").custom_id == b_on_screen

        store.dispatch_view(2, b_on_screen, clicked(view, b_on_screen))
        await until(lambda: len(picks) == 2)

        assert picks == [["a"], ["a", "b"]]


class TestChoiceRowCallableSelection:
    """A host rendering through state commits each toggle to the store, but
    while another task holds the view's reload turn the render waits, and the
    merge read the selection off a tree the earlier toggle had not reached:
    clicking A then B handed on_select ["b"], and A was lost."""

    @staticmethod
    def _host(as_callable, gate):
        from cascadeui import cascade_reducer
        from cascadeui.state.slots import read_slot

        @cascade_reducer("CALLABLE_SELECTION_SET")
        async def _set(action, state):
            state["application"]["callable_selection"] = list(action["payload"])
            return state

        class Host(StatefulLayoutView):
            subscribed_actions = {"CALLABLE_SELECTION_SET"}
            loading = False

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.build_ui()

            async def on_load(self):
                if self.loading:
                    await gate.wait()

            def chosen(self):
                return read_slot(self.state_store.state, "callable_selection", default=[])

            def build_ui(self):
                self.clear_items()
                self.add_item(Container(TextDisplay("Toppings")))
                self.add_item(
                    choice_row(
                        {"A": "a", "B": "b", "C": "c"},
                        selected=self.chosen if as_callable else self.chosen(),
                        multi=True,
                        on_select=self.pick,
                    )
                )

            async def pick(self, interaction, values):
                await self.dispatch("CALLABLE_SELECTION_SET", values)

        return Host

    @pytest.mark.parametrize("as_callable", [True, False], ids=["callable", "list"])
    async def test_a_toggle_behind_a_waiting_render_merges_into_the_hosts_selection(
        self, as_callable
    ):
        gate = asyncio.Event()
        view = self._host(as_callable, gate)(interaction=make_interaction())
        await view.send()
        a, b = _labelled_button(view, "A"), _labelled_button(view, "B")
        ids = (a.custom_id, b.custom_id)
        view.loading = True
        reload = asyncio.create_task(view.reload())
        try:
            await until(lambda: view._reload_task is not None)
            await asyncio.gather(
                view._scheduled_task(a, make_interaction(message=view._message)),
                view._scheduled_task(b, make_interaction(message=view._message)),
            )
            chosen = view.chosen()
        finally:
            gate.set()
            await reload

        # The list form keeps the earlier merge, which loses A here.
        assert chosen == (["a", "b"] if as_callable else ["b"])
        assert (_labelled_button(view, "A").custom_id, _labelled_button(view, "B").custom_id) == ids

    def test_the_callable_draws_the_active_options_at_build(self):
        row = choice_row(
            {"A": "a", "B": "b"}, selected=lambda: ["b"], multi=True, on_select=_noop_select
        )
        styles = {button.label: button.style for button in row.children}
        assert styles == {"A": discord.ButtonStyle.secondary, "B": discord.ButtonStyle.primary}

    def test_an_async_callable_is_refused(self):
        async def chosen():
            return ["a"]

        with pytest.raises(TypeError, match=r"^choice_row: selected must be a plain callable"):
            choice_row({"A": "a"}, selected=chosen, multi=True, on_select=_noop_select)

    def test_a_single_select_callable_naming_no_option_is_refused(self):
        with pytest.raises(TypeError, match=r"read only with multi=True"):
            choice_row({"A": "a"}, selected=lambda: "a", on_select=_noop_select)

    def test_a_single_select_value_that_is_a_class_still_selects(self):
        class Easy:
            pass

        class Hard:
            pass

        row = choice_row({"Easy": Easy, "Hard": Hard}, selected=Hard, on_select=_noop_select)
        styles = {button.label: button.style for button in row.children}
        assert styles["Hard"] == discord.ButtonStyle.primary

    def test_a_multi_select_enum_class_stands_for_its_members(self):
        """An Enum class is callable, so the reader rule called it, and the
        build raised a TypeError naming neither ``selected`` nor
        ``choice_row``; it stands for its members, as before the rule."""
        import enum

        class Color(enum.Enum):
            RED = 1
            BLUE = 2

        row = choice_row(
            {"Red": Color.RED, "Blue": Color.BLUE, "Other": "other"},
            selected=Color,
            multi=True,
            on_select=_noop_select,
        )

        styles = {button.label: button.style for button in row.children}
        assert styles == {
            "Red": discord.ButtonStyle.primary,
            "Blue": discord.ButtonStyle.primary,
            "Other": discord.ButtonStyle.secondary,
        }

    def test_a_single_select_class_naming_no_option_selects_nothing(self):
        class Unlisted:
            pass

        row = choice_row({"A": "a", "B": "b"}, selected=Unlisted, on_select=_noop_select)

        assert {button.style for button in row.children} == {discord.ButtonStyle.secondary}


class TestChoiceRowDropdown:
    """Larger sets render as a dropdown that round-trips real values."""

    def test_over_threshold_is_select(self):
        row = choice_row({f"O{i}": i for i in range(10)}, selected=3, on_select=_noop_select)
        child = list(row.children)[0]
        assert isinstance(child, StatefulSelect)
        assert len(child.options) == 10

    def test_threshold_boundary(self):
        five = choice_row({f"O{i}": i for i in range(5)}, on_select=_noop_select)
        six = choice_row({f"O{i}": i for i in range(6)}, on_select=_noop_select)
        assert all(isinstance(b, StatefulButton) for b in five.children)
        assert isinstance(list(six.children)[0], StatefulSelect)

    def test_threshold_zero_forces_select(self):
        row = choice_row({"a": 1, "b": 2}, on_select=_noop_select, button_threshold=0)
        assert isinstance(list(row.children)[0], StatefulSelect)

    def test_selected_option_defaulted(self):
        row = choice_row({f"O{i}": i for i in range(10)}, selected=3, on_select=_noop_select)
        select = list(row.children)[0]
        defaults = [o.value for o in select.options if o.default]
        assert defaults == ["3"]  # the 4th option (index 3)

    def test_option_values_are_string_indices(self):
        row = choice_row({f"O{i}": i * 100 for i in range(8)}, on_select=_noop_select)
        select = list(row.children)[0]
        assert [o.value for o in select.options] == [str(i) for i in range(8)]

    async def test_single_select_round_trips_value(self):
        seen = {}

        async def on_sel(interaction, value):
            seen["v"] = value

        # value 700 lives at index 7; the dropdown reports option value "7"
        row = choice_row({f"O{i}": i * 100 for i in range(8)}, on_select=on_sel)
        select = list(row.children)[0]
        await select.original_callback(make_interaction(), ["7"])
        assert seen["v"] == 700

    async def test_single_select_empty_values_passes_none(self):
        seen = {"v": "unset"}

        async def on_sel(interaction, value):
            seen["v"] = value

        row = choice_row({f"O{i}": i for i in range(8)}, on_select=on_sel)
        select = list(row.children)[0]
        await select.original_callback(make_interaction(), [])
        assert seen["v"] is None

    async def test_a_re_pick_of_the_active_option_records_no_component_interaction(self):
        """It runs nothing, as the button form's disabled active option runs
        nothing, but it was recorded as a click that applied."""
        picks, recorded = [], []

        class Host(StatefulLayoutView):
            def __init__(self, *args, **kwargs):
                self.chosen = 2
                super().__init__(*args, **kwargs)
                self.build_ui()

            def build_ui(self):
                self.clear_items()
                self.add_item(
                    choice_row(
                        {"A": 1, "B": 2, "C": 3},
                        selected=self.chosen,
                        on_select=self.pick,
                        button_threshold=0,
                    )
                )

            async def pick(self, interaction, value):
                picks.append(value)
                self.chosen = value

        async def hook(action, state):
            recorded.append(action["payload"]["component_id"])

        view = Host(interaction=make_interaction())
        await view.send()
        select = next(i for i in view.walk_children() if isinstance(i, discord.ui.Select))
        active = next(o.value for o in select.options if o.default)
        view.state_store.on("COMPONENT_INTERACTION", hook)
        try:
            # B (option "1") is active; A (option "0") applies.
            for value in (active, "0"):
                interaction = make_interaction(message=view._message)
                interaction.data = {
                    "component_type": 3,
                    "custom_id": select.custom_id,
                    "values": [value],
                }
                await view._scheduled_task(select, interaction)
        finally:
            view.state_store.off("COMPONENT_INTERACTION", hook)

        assert active == "1"
        assert picks == [1]
        assert recorded == [select.custom_id]

    def test_select_callback_is_two_param(self):
        # The dropdown callback must accept (interaction, values) so
        # StatefulSelect's create_stateful_callback passes component.values
        # through. A regression to one param would silently drop the values.
        import inspect

        row = choice_row({f"O{i}": i for i in range(8)}, on_select=_noop_select)
        select = list(row.children)[0]
        params = [
            p
            for p in inspect.signature(select.original_callback).parameters.values()
            if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        ]
        assert len(params) >= 2

    def test_dropdown_custom_id_disambiguates(self):
        left = choice_row({f"O{i}": i for i in range(8)}, on_select=_noop_select, custom_id="left")
        right = choice_row(
            {f"O{i}": i for i in range(8)}, on_select=_noop_select, custom_id="right"
        )
        assert list(left.children)[0].custom_id != list(right.children)[0].custom_id

    def test_descriptions_on_options(self):
        row = choice_row(
            [Choice(f"C{i}", i, description=f"desc {i}") for i in range(8)],
            on_select=_noop_select,
        )
        select = list(row.children)[0]
        assert select.options[0].description == "desc 0"

    def test_one_of_two_options_sharing_the_active_value_is_the_default(self):
        """A single select holds one pick; marking both options that carry
        the active value sent a select with two defaults."""
        choices = [Choice(f"C{i}", i) for i in range(5)] + [Choice("A", "x"), Choice("B", "x")]
        row = choice_row(choices, selected="x", on_select=_noop_select)

        assert [o.label for o in row.children[0].options if o.default] == ["A"]

    def test_a_dropdown_refuses_a_custom_id_over_100_characters(self):
        """The button form refused one at the builder; the dropdown passed it
        on, and only a persistent view refused it, at send, naming the id."""
        with pytest.raises(ValueError, match="choice_row: custom_id '.*' is 101 characters"):
            choice_row({f"O{i}": i for i in range(8)}, on_select=_noop_select, custom_id="c" * 101)


class TestChoiceRowMultiDropdown:
    """Multi-select dropdowns set max_values and round-trip a value list."""

    def test_every_option_carrying_a_chosen_value_is_a_default(self):
        choices = [Choice(f"C{i}", i) for i in range(5)] + [Choice("A", "x"), Choice("B", "x")]
        row = choice_row(choices, selected={"x"}, on_select=_noop_select, multi=True)

        assert [o.label for o in row.children[0].options if o.default] == ["A", "B"]

    async def test_options_sharing_a_value_give_it_once(self):
        """``on_select`` received the shared value twice, and a pick of the two
        met a minimum of 2 that the buttons, counting values, held unmet."""
        seen = []

        async def on_sel(interaction, values):
            seen.append(values)

        choices = [Choice(f"C{i}", i) for i in range(4)] + [Choice("A", "x"), Choice("B", "x")]
        row = choice_row(choices, on_select=on_sel, multi=True, min_values=2, button_threshold=0)
        select = row.children[0]
        a, b = (o.value for o in select.options if o.label in ("A", "B"))

        assert select._cascadeui_pick_refusal([a, b]) == (
            "the pick holds 1, fewer than the control's minimum of 2"
        )
        await select.original_callback(make_interaction(), [a, b, "0"])
        assert seen == [["x", 0]]

    def test_min_max_values(self):
        row = choice_row(
            {f"O{i}": i for i in range(8)}, selected={2, 5}, on_select=_noop_select, multi=True
        )
        select = list(row.children)[0]
        assert select.min_values == 0
        assert select.max_values == 8

    def test_selected_set_defaulted(self):
        row = choice_row(
            {f"O{i}": i for i in range(8)}, selected={2, 5}, on_select=_noop_select, multi=True
        )
        select = list(row.children)[0]
        defaults = sorted(o.value for o in select.options if o.default)
        assert defaults == ["2", "5"]

    async def test_round_trips_value_list(self):
        seen = {}

        async def on_sel(interaction, values):
            seen["v"] = sorted(values)

        row = choice_row({f"O{i}": i for i in range(8)}, on_select=on_sel, multi=True)
        select = list(row.children)[0]
        await select.original_callback(make_interaction(), ["2", "5"])
        assert seen["v"] == [2, 5]


class TestChoiceRowMinimum:
    """``min_values`` makes a multi-select require that many picks. Without
    it the dropdown let the person clear every pick and the buttons let the
    last one be turned off, so a control that needed one pick could not say
    so and stayed hand-built."""

    ROUNDS = {"one": 1, "two": 2, "three": 3}

    @staticmethod
    async def _pick(view, select, values):
        interaction = make_interaction(message=getattr(view, "_message", None))
        interaction.data = {"component_type": 3, "custom_id": select.custom_id, "values": values}
        await view._scheduled_task(select, interaction)
        return interaction

    def test_the_dropdown_takes_the_minimum(self):
        row = choice_row(
            self.ROUNDS, on_select=_noop_select, multi=True, min_values=2, button_threshold=0
        )

        assert row.children[0].min_values == 2

    async def test_a_single_select_takes_a_minimum_of_one(self):
        """One pick is the whole of a single-select, so 1 says what it already does."""
        seen = []

        async def on_sel(interaction, value):
            seen.append(value)

        row = choice_row(self.ROUNDS, on_select=on_sel, min_values=1, button_threshold=0)
        select = row.children[0]

        assert (select.min_values, select.max_values) == (1, 1)
        assert select._cascadeui_pick_refusal(["1"]) is None
        await select.original_callback(make_interaction(), ["1"])
        assert seen == [2]

    def test_a_single_select_asked_for_several_picks_is_refused(self):
        """It built and did nothing: a minimum above one can only mean multi=True was left off."""
        with pytest.raises(
            ValueError, match=r"(?s)min_values=2 asks for several picks.*multi=True"
        ):
            choice_row(self.ROUNDS, on_select=_noop_select, min_values=2)

    def test_two_options_sharing_a_value_count_once(self):
        """Both options light for the one value; counted as two, they stayed
        enabled while every click on either was refused."""
        row = choice_row(
            {"A": 1, "B": 1, "C": 2}, selected=[1], on_select=_noop_select, multi=True, min_values=1
        )

        assert [b.disabled for b in row.children] == [True, True, False]

    @pytest.mark.parametrize("threshold", [5, 0], ids=["buttons", "dropdown"])
    def test_a_minimum_more_than_the_distinct_values_is_refused(self, threshold):
        """Two options holding one value can never make two values: the
        dropdown refused every pick and the buttons locked at the floor."""
        with pytest.raises(
            ValueError, match=r"(?s)min_values=2 is more than the 1 distinct values.*min_values=1"
        ):
            choice_row(
                {"A": 1, "B": 1},
                on_select=_noop_select,
                multi=True,
                min_values=2,
                button_threshold=threshold,
            )

    @staticmethod
    def _stable_ids(build):
        view = RenderableLayoutView(interaction=make_interaction())

        def ids(*args):
            view.clear_items()
            row = build(*args)
            view.add_item(row)
            view._stabilize_custom_ids()
            return [item.custom_id for item in row.children]

        return ids

    def test_a_toggle_keeps_its_id_when_another_option_or_the_minimum_changes(self):
        """The option values and the minimum sat in every toggle's closure,
        which ids are derived from, so changing one option gave every option
        a new id and a click from the previous screen reached none."""
        ids = self._stable_ids(
            lambda options, least: choice_row(
                options, selected=[1], on_select=_noop_select, multi=True, min_values=least
            )
        )

        first = ids({"one": 1, "two": 2, "three": 3}, 1)
        second = ids({"one": 1, "two": 2, "three": 33}, 0)

        assert second[:2] == first[:2]

    @pytest.mark.parametrize("multi", [False, True], ids=["single", "multi"])
    def test_a_dropdown_keeps_its_id_when_the_selection_changes(self, multi):
        """The selection shown sat in the dropdown's callback closure, so each
        pick gave it a new id and a second pick made before the first one's
        render landed reached nothing, as the buttons did before."""
        ids = self._stable_ids(
            lambda selected: choice_row(
                self.ROUNDS,
                selected=selected,
                on_select=_noop_select,
                multi=multi,
                button_threshold=0,
            )
        )

        assert ids([1] if multi else 1) == ids([1, 2] if multi else 2)

    @pytest.mark.parametrize(
        "value, error, says",
        [
            ("1", TypeError, r"^choice_row: min_values must be a non-negative int, got '1'"),
            (True, TypeError, r"^choice_row: min_values must be a non-negative int"),
            (1.0, TypeError, r"^choice_row: min_values must be a non-negative int"),
            (-1, ValueError, r"^choice_row: min_values must be a non-negative int, got -1"),
            (4, ValueError, r"^choice_row: min_values=4 is more than the 3 distinct values"),
        ],
    )
    def test_a_minimum_that_is_not_an_option_count_is_refused(self, value, error, says):
        with pytest.raises(error, match=says):
            choice_row(self.ROUNDS, on_select=_noop_select, multi=True, min_values=value)

    @pytest.mark.parametrize(
        "selected, disabled",
        [
            ([1], [True, False, False]),
            ([1, 2], [False, False, False]),
            ([], [False, False, False]),
        ],
        ids=["at_the_minimum", "above_it", "below_it"],
    )
    def test_buttons_at_the_minimum_cannot_be_turned_off(self, selected, disabled):
        row = choice_row(
            self.ROUNDS, selected=selected, on_select=_noop_select, multi=True, min_values=1
        )

        assert [b.disabled for b in row.children] == disabled

    def test_a_value_no_option_holds_does_not_count_toward_the_minimum(self):
        """The host may still hold a value for an option it removed; counted,
        it would let the last option shown be turned off and leave none."""
        row = choice_row(
            self.ROUNDS, selected=[1, 99], on_select=_noop_select, multi=True, min_values=1
        )

        assert [b.disabled for b in row.children] == [True, False, False]

    async def test_a_toggle_queued_onto_an_option_the_minimum_disabled_is_dropped_and_answered(
        self, caplog
    ):
        """Both toggles came from a render above the minimum. The second
        reaches the option the view holds now, which the first toggle's render
        disabled at the minimum, so it is dropped as a click on a disabled
        control, answered with that render, and reaches no ``on_select``."""
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        view = _ToggleHost(
            interaction=make_interaction(),
            rows={"main": self.ROUNDS},
            picked={"main": [1, 2]},
            min_values=1,
        )
        await view.send()
        two_then = _labelled_button(view, "two")

        await _press(view, _labelled_button(view, "one"))
        answered = await _press(view, two_then)

        assert view.selects == [[2]]
        assert view.picked["main"] == [2]
        assert _labelled_button(view, "two").disabled is True
        answered.response.edit_message.assert_awaited_once()
        assert any(
            "disabled in the view's current render" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )

    async def test_a_refused_toggle_is_answered_with_the_current_render(self):
        """The host changed its selection in code and has not drawn it, so the
        screen still offers both options. The toggle reads the host's
        selection, finds it at the minimum, and is answered with the view's
        render; a button has no other answer, where a dropdown pick left
        unanswered gets one after the callback."""
        options = self.ROUNDS
        reported = []

        class Host(StatefulLayoutView):
            def __init__(self, *args, **kwargs):
                self.rounds = [1, 2]
                super().__init__(*args, **kwargs)
                self.build_ui()

            def build_ui(self):
                self.clear_items()
                self.add_item(
                    choice_row(
                        options,
                        selected=lambda: self.rounds,
                        multi=True,
                        min_values=1,
                        on_select=self.pick,
                    )
                )

            async def pick(self, interaction, values):
                reported.append(values)

        view = Host(interaction=make_interaction())
        await view.send()
        view.rounds = [2]
        two = _labelled_button(view, "two")
        assert two.disabled is False

        answered = await _press(view, two)

        assert reported == []
        answered.response.edit_message.assert_awaited_once()

    async def test_a_refused_toggle_records_no_component_interaction(self):
        """A toggle the minimum refuses applied nothing, so the store records
        no click for it, as for a dropdown pick the minimum refuses; the next
        toggle, which applies, is recorded."""
        options = self.ROUNDS
        recorded = []

        class Host(StatefulLayoutView):
            def __init__(self, *args, **kwargs):
                self.rounds = [1, 2]
                super().__init__(*args, **kwargs)
                self.build_ui()

            def build_ui(self):
                self.clear_items()
                self.add_item(
                    choice_row(
                        options,
                        selected=lambda: self.rounds,
                        multi=True,
                        min_values=1,
                        on_select=self.pick,
                    )
                )

            async def pick(self, interaction, values):
                self.rounds = list(values)

        async def hook(action, state):
            recorded.append(action["payload"]["component_id"])

        view = Host(interaction=make_interaction())
        await view.send()
        view.rounds = [2]
        two, three = _labelled_button(view, "two"), _labelled_button(view, "three")
        view.state_store.on("COMPONENT_INTERACTION", hook)
        try:
            await _press(view, two)
            await _press(view, three)
        finally:
            view.state_store.off("COMPONENT_INTERACTION", hook)

        assert view.rounds == [2, 3]
        assert recorded == [three.custom_id]

    async def test_a_toggle_behind_a_waiting_render_is_refused_at_the_minimum(self):
        """While another task holds the reload turn, both toggles run on the
        render drawn above the minimum, where neither option is disabled. The
        second reads the host's selection, which the first already brought to
        the minimum, and would leave none."""
        from cascadeui import cascade_reducer

        @cascade_reducer("MINIMUM_SELECTION_SET")
        async def _set(action, state):
            state["application"]["minimum_selection"] = list(action["payload"])
            return state

        gate = asyncio.Event()
        reported = []

        class Host(StatefulLayoutView):
            subscribed_actions = {"MINIMUM_SELECTION_SET"}
            loading = False

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.build_ui()

            async def on_load(self):
                if self.loading:
                    await gate.wait()

            def chosen(self):
                application = self.state_store.state.get("application", {})
                return application.get("minimum_selection", ["a", "b"])

            def build_ui(self):
                self.clear_items()
                self.add_item(Container(TextDisplay("Rounds")))
                self.add_item(
                    choice_row(
                        {"A": "a", "B": "b", "C": "c"},
                        selected=self.chosen,
                        multi=True,
                        min_values=1,
                        on_select=self.pick,
                    )
                )

            async def pick(self, interaction, values):
                reported.append(list(values))
                await self.dispatch("MINIMUM_SELECTION_SET", values)

        view = Host(interaction=make_interaction())
        await view.send()
        a, b = _labelled_button(view, "A"), _labelled_button(view, "B")
        assert (a.disabled, b.disabled) == (False, False)
        view.loading = True
        reload = asyncio.create_task(view.reload())
        try:
            await until(lambda: view._reload_task is not None)
            await view._scheduled_task(a, make_interaction(message=view._message))
            await view._scheduled_task(b, make_interaction(message=view._message))
        finally:
            gate.set()
            await reload

        assert reported == [["b"]]
        assert view.chosen() == ["b"]

    async def test_a_selection_below_the_minimum_can_grow_to_it(self):
        view = _ToggleHost(
            interaction=make_interaction(),
            rows={"main": self.ROUNDS},
            picked={"main": []},
            min_values=2,
        )
        await view.send()

        await _press(view, _labelled_button(view, "one"))

        assert view.picked["main"] == [1]

    async def test_a_toggle_below_the_minimum_on_a_plain_discord_view_is_acknowledged(self):
        """No callback runs to answer it, so the interaction would fail."""
        seen = []

        async def on_sel(interaction, values):
            seen.append(values)

        view = discord.ui.LayoutView()
        row = choice_row(self.ROUNDS, selected=[1], on_select=on_sel, multi=True, min_values=1)
        view.add_item(row)
        interaction = make_interaction()

        await row.children[0].callback(interaction)

        assert seen == []
        interaction.response.defer.assert_awaited_once()

    async def test_a_dropdown_pick_below_the_minimum_is_dropped_whole(self, caplog):
        """A message drawn before the minimum was raised keeps the old one,
        and Discord submits what that message allows. Nothing of the pick
        runs: not ``on_select``, and not the ``COMPONENT_INTERACTION`` record."""
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        seen, recorded = [], []

        async def on_sel(interaction, values):
            seen.append(values)

        async def hook(action, state):
            recorded.append(action["payload"]["value"])

        view = RenderableLayoutView(interaction=make_interaction())
        await view.send()
        row = choice_row(
            self.ROUNDS, on_select=on_sel, multi=True, min_values=2, button_threshold=0
        )
        view.add_item(row)
        select = row.children[0]
        view.state_store.on("COMPONENT_INTERACTION", hook)
        try:
            answered = await self._pick(view, select, ["0"])
            assert (seen, recorded) == ([], [])
            assert any(
                "the pick holds 1, fewer than the control's minimum of 2" in r.getMessage()
                for r in caplog.records
                if r.name.startswith("cascadeui")
            )
            answered.response.edit_message.assert_awaited_once()

            await self._pick(view, select, ["0", "2"])
        finally:
            view.state_store.off("COMPONENT_INTERACTION", hook)

        assert seen == [[1, 3]]
        assert recorded == [["0", "2"]]

    async def test_the_dropdown_callback_refuses_a_short_pick_on_its_own(self):
        """A call that skipped the component wrapper runs nothing either."""
        seen = []

        async def on_sel(interaction, values):
            seen.append(values)

        row = choice_row(
            self.ROUNDS, on_select=on_sel, multi=True, min_values=2, button_threshold=0
        )

        await row.children[0].original_callback(make_interaction(), ["0"])

        assert seen == []


class TestThePickedOption:
    """A second pick of ``choice_row()``'s active option, or of ``tab_nav()``'s open tab.

    With ``allow_reselect=False`` (``choice_row``'s default) it runs nothing,
    as buttons or as a dropdown. ``allow_reselect=True`` runs the callback
    again, for one with a side effect beyond selection.
    """

    @staticmethod
    def _panel(**attrs):
        """A panel class with a choice row and a tab row, recording what ran."""
        from cascadeui import with_cooldown

        class Panel(StatefulLayoutView):
            picked = 1
            ran = ()
            again = False

            def build_ui(self):
                self.clear_items()
                self.choices = choice_row(
                    {"Metal": 1, "Plain": 2},
                    selected=self.picked,
                    on_select=self.pick,
                    allow_reselect=self.again,
                )
                self.tabs = tab_nav(
                    {"Stats": self.stats, "Log": self.log},
                    active="Stats",
                    allow_reselect=self.again,
                )
                with_cooldown(self.tabs.children[0], seconds=60)
                self.add_item(card(self.choices, self.tabs))

            async def pick(self, interaction, value):
                self.ran += (value,)
                self.picked = value
                await self.redraw()

            async def stats(self, interaction):
                self.ran += ("stats",)

            async def log(self, interaction):
                self.ran += ("log",)

        for name, value in attrs.items():
            setattr(Panel, name, value)
        return Panel

    @pytest.mark.parametrize(
        "attrs", [{}, {"auto_defer": False}, {"serialize_interactions": False}], ids=str
    )
    async def test_a_click_on_the_open_one_runs_nothing_and_is_answered_once(self, attrs):
        from cascadeui.testing import click, stub_interaction

        view = self._panel(**attrs)(interaction=stub_interaction(user_id=1))
        await view.send()

        for label in ("Metal", "Stats", "Stats"):
            answered = await click(view, label)
            assert answered.response.is_done() and answered.sends == []
        assert view.ran == ()

        # Its id holds as the pick moves, so each click reaches the option it names.
        ids = [b.custom_id for b in (*view.choices.children, *view.tabs.children)]
        for label in ("Plain", "Plain", "Metal", "Log"):
            await click(view, label)
        assert view.ran == (2, 1, "log")
        assert [b.custom_id for b in (*view.choices.children, *view.tabs.children)] == ids

    async def test_allow_reselect_runs_the_open_one(self):
        from cascadeui.testing import click, stub_interaction

        view = self._panel(again=True)(interaction=stub_interaction(user_id=1))
        await view.send()
        await click(view, "Metal")
        await click(view, "Stats")
        assert view.ran == (1, "stats")

    @pytest.mark.parametrize("label, ran", [("Plain", (2,)), ("Log", ("log",))])
    async def test_two_people_picking_one_option_pick_it_once(self, label, ran):
        """The second click was routed to the button of the older render, on which the
        option was not picked yet, and ran the pick again."""
        from cascadeui.testing import stub_interaction

        class Panel(self._panel(owner_only=False)):
            async def log(self, interaction):
                await super().log(interaction)
                self.clear_items()
                row = tab_nav(
                    {"Stats": self.stats, "Log": self.log}, active="Log", allow_reselect=False
                )
                self.add_item(row)
                await self.refresh()

        view = Panel(interaction=stub_interaction(user_id=1))
        await view.send()
        older = _labelled_button(view, label)
        clicks = [stub_interaction(user_id=n, message=view.message) for n in (1, 2)]
        for click in clicks:
            click.data = {"custom_id": older.custom_id, "component_type": 2}
            click.type = discord.InteractionType.component

        await asyncio.gather(*(view._scheduled_task(older, click) for click in clicks))

        assert view.ran == ran
        assert all(click.response.is_done() for click in clicks)

    async def test_two_people_picking_one_dropdown_option_pick_it_once(self):
        from cascadeui.testing import stub_interaction

        class Panel(StatefulLayoutView):
            owner_only = False
            picked, ran, again = 1, (), False

            def build_ui(self):
                self.clear_items()
                options = {"A": 1, "B": 2}
                self.row = choice_row(
                    options,
                    selected=self.picked,
                    on_select=self.pick,
                    button_threshold=0,
                    allow_reselect=self.again,
                )
                self.add_item(self.row)

            async def pick(self, interaction, value):
                self.ran += (value,)
                self.picked = value
                await self.redraw()

        for again, ran in ((False, (2,)), (True, (2, 2))):
            view = type("Shown", (Panel,), {"again": again})(
                interaction=stub_interaction(user_id=1)
            )
            await view.send()
            select = view.row.children[0]
            answered = [stub_interaction(user_id=n, message=view.message) for n in (1, 2)]
            for click in answered:
                values = [select.options[1].value]
                click.data = {"custom_id": select.custom_id, "component_type": 3, "values": values}
                click.type = discord.InteractionType.component
            # Both picks were made on this render, however far the first gets before the second.
            await asyncio.gather(*(view._scheduled_task(select, click) for click in answered))
            assert view.ran == ran
            assert all(click.response.is_done() for click in answered)

    @pytest.mark.parametrize("serialized", [True, False])
    async def test_without_auto_defer_the_open_tab_is_still_answered(self, serialized):
        """The callback is the bot's, so the library's timer had stood down."""
        from cascadeui.testing import click, stub_interaction

        attrs = {"auto_defer": False, "serialize_interactions": serialized}
        view = self._panel(**attrs)(interaction=stub_interaction(user_id=1))
        await view.send()
        view._ratelimit_not_before = time.monotonic() + 60
        answered = await click(view, "Stats")
        assert answered.response.is_done() and view.ran == ()

    async def test_someone_the_open_tab_is_not_for_is_told_so(self):
        from cascadeui import RowButton
        from cascadeui.testing import click, stub_interaction

        class Panel(StatefulLayoutView):
            owner_only = False

            def build_ui(self):
                self.clear_items()
                tabs = [RowButton("Staff", self.open, owner_only=True), RowButton("All", self.open)]
                self.add_item(tab_nav(tabs, allow_reselect=False))

            async def open(self, interaction):
                raise AssertionError("the open tab ran")

        view = Panel(interaction=stub_interaction(user_id=1))
        await view.send()
        refused = await click(view, "Staff", user_id=2)
        assert [s["content"] for s in refused.sends] == [Panel.unauthorized_message]

    async def test_a_plain_views_open_one_is_acknowledged(self):
        """discord.py acknowledges nothing itself, so the person saw "This interaction failed"."""
        picks = []

        async def on_select(interaction, value):
            picks.append(value)

        for threshold in (5, 0):
            view = discord.ui.LayoutView(timeout=None)
            row = choice_row(
                {"A": 1, "B": 2}, selected=1, on_select=on_select, button_threshold=threshold
            )
            view.add_item(row)
            control = row.children[0]
            interaction = make_interaction()
            if threshold == 0:
                control._values = [control.options[0].value]
            await control.callback(interaction)
            interaction.response.defer.assert_awaited_once()
        assert picks == []

    def test_allow_reselect_still_honors_whole_control_disable(self):
        # disabled=True overrides allow_reselect: the whole control locks.
        row = choice_row(
            {"A": 1, "B": 2},
            selected=1,
            on_select=_noop_select,
            allow_reselect=True,
            disabled=True,
        )
        assert all(btn.disabled is True for btn in row.children)

    async def test_dropdown_repick_active_is_noop_by_default(self):
        seen = {"fired": False}

        async def on_sel(interaction, value):
            seen["fired"] = True

        # 8 options -> dropdown; value 3 is active, option value "3" is a re-pick.
        row = choice_row({f"O{i}": i for i in range(8)}, selected=3, on_select=on_sel)
        select = list(row.children)[0]
        await select.original_callback(make_interaction(), ["3"])
        assert seen["fired"] is False  # re-pick of active value swallowed

    async def test_dropdown_pick_nonactive_fires_by_default(self):
        seen = {}

        async def on_sel(interaction, value):
            seen["v"] = value

        row = choice_row({f"O{i}": i for i in range(8)}, selected=3, on_select=on_sel)
        select = list(row.children)[0]
        await select.original_callback(make_interaction(), ["5"])
        assert seen["v"] == 5  # a real change still fires

    async def test_dropdown_repick_active_fires_with_allow_reselect(self):
        seen = {}

        async def on_sel(interaction, value):
            seen["v"] = value

        row = choice_row(
            {f"O{i}": i for i in range(8)}, selected=3, on_select=on_sel, allow_reselect=True
        )
        select = list(row.children)[0]
        await select.original_callback(make_interaction(), ["3"])
        assert seen["v"] == 3  # re-pick now fires


class TestChoiceRowKeys:
    """A ``Choice.key`` stands for its option in button ids and dropdown values."""

    @staticmethod
    def _keyed(labels):
        return [Choice(label, label.lower(), key=label.lower()) for label in labels]

    @staticmethod
    def _maps(count):
        return [f"Map{i}" for i in range(count)]

    def test_keyed_buttons_carry_their_key(self):
        row = choice_row(self._keyed(["Easy", "Hard"]), on_select=_noop_select, custom_id="level")

        assert [b.custom_id for b in row.children] == ["level_easy", "level_hard"]

    def test_keyed_dropdown_options_carry_their_key(self):
        row = choice_row(self._keyed(self._maps(7)), selected="map3", on_select=_noop_select)
        select = row.children[0]

        assert [o.value for o in select.options] == [m.lower() for m in self._maps(7)]
        assert [o.value for o in select.options if o.default] == ["map3"]

    def test_entries_without_a_key_keep_their_position(self):
        row = choice_row(
            [Choice("A", 1), Choice("B", 2, key="b")], on_select=_noop_select, custom_id="c"
        )

        assert [b.custom_id for b in row.children] == ["c_0", "c_b"]

    @pytest.mark.parametrize("count", [3, 7], ids=["buttons", "dropdown"])
    def test_without_a_custom_id_options_sharing_a_key_are_refused_in_either_form(self, count):
        """The dropdown carries each key as an option value, and a row that
        grows into a dropdown takes the same keys, so the rule holds without a
        custom_id too. The dropdown's refusal named Choice.value, which the
        caller never set."""
        choices = [Choice(f"Opt {i}", i, key="dup" if i < 2 else None) for i in range(count)]

        with pytest.raises(ValueError, match=r"^choice_row: options would share the key 'dup'"):
            choice_row(choices, on_select=_noop_select, custom_id=None)

    def test_without_a_custom_id_a_key_too_long_for_an_option_value_is_refused(self):
        """The placement validator refused it at send, naming the option's value."""
        choices = [Choice(f"Opt {i}", i, key="k" * 101 if i == 0 else None) for i in range(7)]

        with pytest.raises(
            ValueError,
            match=r"^choice_row: key 'k+' \(option 'Opt 0'\) is 101 characters, too long for "
            r"the dropdown option value",
        ):
            choice_row(choices, on_select=_noop_select, custom_id=None)

    async def test_a_keyed_pick_reaches_its_option_after_one_before_it_goes(self):
        """Dropdown option values named positions, so once an option was
        removed a pick on a copy of the message drawn before the change
        reported the option after the one picked."""
        seen = []

        async def on_sel(interaction, value):
            seen.append(value)

        maps = self._maps(8)
        row = choice_row(self._keyed(maps[:2] + maps[3:]), on_select=on_sel)

        await row.children[0].original_callback(make_interaction(), ["map5"])

        assert seen == ["map5"]

    @staticmethod
    async def _pick(view, select, values):
        interaction = make_interaction(message=getattr(view, "_message", None))
        interaction.data = {"component_type": 3, "custom_id": select.custom_id, "values": values}
        await view._scheduled_task(select, interaction)
        return interaction

    @pytest.mark.parametrize("multi", [False, True], ids=["single", "multi"])
    async def test_a_pick_naming_a_removed_option_is_dropped_whole(self, multi, caplog):
        """Resolving the rest of a multi pick would deselect what the person
        saw selected, so nothing of it runs: not ``on_select``, and not the
        ``COMPONENT_INTERACTION`` record, which the store kept with the
        unknown value while the callback ran nothing."""
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        seen, recorded = [], []

        async def on_sel(interaction, value):
            seen.append(value)

        async def hook(action, state):
            recorded.append(action["payload"]["value"])

        view = RenderableLayoutView(interaction=make_interaction())
        await view.send()
        row = choice_row(self._keyed(self._maps(7)), on_select=on_sel, multi=multi, custom_id="map")
        view.add_item(row)
        select = row.children[0]
        view.state_store.on("COMPONENT_INTERACTION", hook)
        try:
            await self._pick(view, select, ["map1", "map9"] if multi else ["map9"])
            assert (seen, recorded) == ([], [])
            assert any(
                "the pick names options the control no longer has (map9)" in r.getMessage()
                for r in caplog.records
                if r.name.startswith("cascadeui")
            )

            await self._pick(view, select, ["map1"])
        finally:
            view.state_store.off("COMPONENT_INTERACTION", hook)

        assert seen == ([["map1"]] if multi else ["map1"])
        assert recorded == [["map1"]]

    async def test_a_dropped_pick_on_a_plain_discord_view_is_acknowledged(self):
        """No callback runs to answer it, so nothing else would: the
        interaction failed in the user's client."""
        seen = []

        async def on_sel(interaction, value):
            seen.append(value)

        view = discord.ui.LayoutView()
        row = choice_row(self._keyed(self._maps(7)), on_select=on_sel, custom_id="map")
        view.add_item(row)
        select = row.children[0]

        interaction = await self._pick(view, select, ["map9"])

        assert seen == []
        interaction.response.defer.assert_awaited_once()

        await self._pick(view, select, ["map3"])
        assert seen == ["map3"]

    async def test_a_dropdown_without_a_base_id_builds_and_picks(self):
        """The buttons took ``custom_id=None``; the dropdown handed it to
        discord.py, which refused it."""
        seen = []

        async def on_sel(interaction, value):
            seen.append(value)

        row = choice_row(self._keyed(self._maps(7)), on_select=on_sel, custom_id=None)
        select = row.children[0]

        assert isinstance(select.custom_id, str) and select.custom_id
        await select.original_callback(make_interaction(), ["map4"])
        assert seen == ["map4"]

    async def test_a_positional_pick_past_the_end_is_dropped_not_raised(self):
        """A persistent dropdown keeps its id when its options shrink, and a
        pick of an option past the new end raised IndexError from the
        builder's own callback."""
        seen = []

        async def on_sel(interaction, value):
            seen.append(value)

        row = choice_row({f"O{i}": i for i in range(6)}, on_select=on_sel)

        await row.children[0].original_callback(make_interaction(), ["7"])

        assert seen == []

    async def test_a_dropped_pick_is_answered_with_the_current_render(self):
        """The pick came from a screen the view no longer shows, so the reply
        puts the current one back, as for a click on a disabled control."""
        seen, recorded = [], []

        async def on_sel(interaction, value):
            seen.append(value)

        async def hook(action, state):
            recorded.append(action)

        view = RenderableLayoutView(interaction=make_interaction())
        await view.send()
        row = choice_row(self._keyed(self._maps(7)), on_select=on_sel, custom_id="map")
        view.add_item(row)
        select = row.children[0]
        interaction = make_interaction(message=view._message)
        interaction.data = {"component_type": 3, "custom_id": select.custom_id, "values": ["map9"]}
        view.state_store.on("COMPONENT_INTERACTION", hook)
        try:
            await view._scheduled_task(select, interaction)
        finally:
            view.state_store.off("COMPONENT_INTERACTION", hook)

        # Dropped by the wrapper, before the record a pick it lets through gets.
        assert (seen, recorded) == ([], [])
        interaction.response.edit_message.assert_awaited_once()

    @pytest.mark.parametrize(
        "entries, error, message",
        [
            (
                [("A", "k"), ("B", "k")],
                ValueError,
                r"^choice_row: options would share the custom_id suffix 'k'",
            ),
            ([("A", None), ("B", "0")], ValueError, r"share the custom_id suffix '0'"),
            ([("A", "")], ValueError, r"^choice_row: key must not be empty \(option 'A'\)"),
            ([("A", 7)], TypeError, r"^choice_row: key must be a string, got int: 7"),
        ],
    )
    def test_keys_that_cannot_make_distinct_ids_are_refused(self, entries, error, message):
        """``custom_id`` defaults to ``"choice"``, so the check runs without one."""
        options = [Choice(label, i, key=key) for i, (label, key) in enumerate(entries)]

        with pytest.raises(error, match=message):
            choice_row(options, on_select=_noop_select)

    @staticmethod
    def _build_keyed(builder, key, custom_id):
        from cascadeui import RowButton

        if builder == "choice_row":
            return choice_row(
                [Choice("A", 1, key=key)], on_select=_noop_select, custom_id=custom_id
            )
        build = button_row if builder == "button_row" else tab_nav
        return build([RowButton("A", _noop, key=key)], custom_id=custom_id)

    @pytest.mark.parametrize("builder", ["button_row", "tab_nav", "choice_row"])
    def test_a_key_too_long_for_its_id_is_refused_naming_the_room_left(self, builder):
        """The length check ran on ``{custom_id}_{key}`` and said to shorten
        ``custom_id``, while the key was what had grown."""
        noun = {"button_row": "button", "tab_nav": "tab", "choice_row": "option"}[builder]
        base = "x" * 90

        row = self._build_keyed(builder, "k" * 9, base)
        assert len(row.children[0].custom_id) == 100

        with pytest.raises(ValueError, match=rf"^{builder}: key 'k{{10}}' \({noun} 'A'\)") as e:
            self._build_keyed(builder, "k" * 10, base)
        assert "Fix: shorten the key to at most 9 characters, or custom_id." in str(e.value)

        with pytest.raises(ValueError, match="Fix: shorten custom_id, which leaves no room"):
            self._build_keyed(builder, "k", "x" * 99)

    @pytest.mark.parametrize("builder", ["button_row", "tab_nav"])
    def test_without_a_base_id_a_key_names_no_id_and_any_length_passes(self, builder):
        row = self._build_keyed(builder, "k" * 150, None)
        assert "k" * 150 not in row.children[0].custom_id


# // ========================================( Collapsible )======================================== // #


def _reveal_one():
    return TextDisplay("revealed")


def _reveal_many():
    return [TextDisplay("a"), TextDisplay("b")]


class TestCollapsibleConstruction:
    """Collapsible validates its construction arguments."""

    def test_empty_label_raises(self):
        with pytest.raises(ValueError, match="label must be a non-empty str"):
            Collapsible(label="", reveal=_reveal_one)

    def test_reveal_not_callable_raises(self):
        with pytest.raises(TypeError, match="reveal must be callable"):
            Collapsible(label="Edit", reveal=None)

    def test_empty_key_raises(self):
        with pytest.raises(ValueError, match="key must be a non-empty str"):
            Collapsible(label="Edit", reveal=_reveal_one, key="")

    def test_non_bool_expanded_raises(self):
        with pytest.raises(TypeError, match="expanded must be a bool or None"):
            Collapsible(label="Edit", reveal=_reveal_one, expanded="yes")

    def test_expanded_none_states_nothing_as_leaving_it_out_does(self):
        """A wrapper that forwards its own ``expanded`` passes None through."""

        def wrapper(expanded=None):
            return Collapsible(label="Edit", reveal=_reveal_one, expanded=expanded)

        assert wrapper()._expanded is False
        assert wrapper(True)._expanded is True

    def test_empty_expanded_label_raises(self):
        with pytest.raises(ValueError, match="expanded_label must be a non-empty str"):
            Collapsible(label="Edit", reveal=_reveal_one, expanded_label="")

    def test_async_reveal_raises(self):
        async def _async_reveal():
            return TextDisplay("x")

        with pytest.raises(TypeError, match="reveal must be synchronous"):
            Collapsible(label="Edit", reveal=_async_reveal)

    def test_reveal_requiring_arguments_refused(self):
        # Unchecked, this constructs and renders collapsed cleanly, then dies
        # on the first expand click with a bare arity TypeError naming
        # neither the kwarg nor the class.
        with pytest.raises(
            TypeError, match=r"reveal callable .* cannot be called with no arguments"
        ):
            Collapsible(label="Edit", reveal=lambda x: [])

    def test_summary_requiring_arguments_refused(self):
        with pytest.raises(
            TypeError, match=r"summary callable .* cannot be called with no arguments"
        ):
            Collapsible(label="Edit", reveal=_reveal_one, summary=lambda x: "s")

    def test_bad_style_raises(self):
        with pytest.raises(TypeError, match="style must be a discord.ButtonStyle"):
            Collapsible(label="Edit", reveal=_reveal_one, style="primary")

    def test_defaults(self):
        c = Collapsible(label="Edit", reveal=_reveal_one)
        assert c.expanded is False
        # expanded_label defaults to label
        assert c._expanded_label == "Edit"

    def test_initial_expanded_state(self):
        c = Collapsible(label="Edit", reveal=_reveal_one, expanded=True)
        assert c.expanded is True


class TestCollapsibleRender:
    """render() returns the trigger collapsed, trigger + reveal expanded."""

    def test_collapsed_one_trigger_row(self):
        c = Collapsible(label="Edit", reveal=_reveal_one)
        items = c.render(_FakeHost())
        assert len(items) == 1
        assert isinstance(items[0], ActionRow)
        assert items[0].children[0].label == "Edit"

    def test_trigger_custom_id_uses_key(self):
        c = Collapsible(label="Edit", reveal=_reveal_one, key="leagues")
        items = c.render(_FakeHost())
        assert items[0].children[0].custom_id == "leagues_trigger"

    def test_expanded_shows_reveal_and_trigger(self):
        c = Collapsible(label="Edit", reveal=_reveal_one, expanded=True)
        items = c.render(_FakeHost())
        assert len(items) == 2  # trigger row + one revealed component
        assert isinstance(items[0], ActionRow)  # trigger first (default)
        assert isinstance(items[1], TextDisplay)

    def test_expanded_relabels_trigger(self):
        c = Collapsible(label="Edit", expanded_label="Done", reveal=_reveal_one, expanded=True)
        items = c.render(_FakeHost())
        assert items[0].children[0].label == "Done"

    def test_expanded_restyles_trigger(self):
        c = Collapsible(
            label="Edit",
            reveal=_reveal_one,
            style=discord.ButtonStyle.primary,
            expanded_style=discord.ButtonStyle.success,
            expanded=True,
        )
        assert c.render(_FakeHost())[0].children[0].style == discord.ButtonStyle.success
        # collapsed render uses the base style
        c.collapse()
        assert c.render(_FakeHost())[0].children[0].style == discord.ButtonStyle.primary

    def test_expanded_reemojis_trigger(self):
        c = Collapsible(
            label="Edit",
            reveal=_reveal_one,
            emoji="\U0001f512",
            expanded_emoji="\U0001f513",
            expanded=True,
        )
        # PartialEmoji.name distinguishes the two glyphs
        assert str(c.render(_FakeHost())[0].children[0].emoji) == "\U0001f513"

    def test_reveal_list_flattened(self):
        c = Collapsible(label="Edit", reveal=_reveal_many, expanded=True)
        items = c.render(_FakeHost())
        assert len(items) == 3  # trigger + two revealed components

    @pytest.mark.parametrize(
        "reveal",
        [
            lambda: (TextDisplay("a"), TextDisplay("b")),
            lambda: (TextDisplay(text) for text in ("a", "b")),
        ],
        ids=["tuple", "generator"],
    )
    def test_reveal_iterable_flattened(self, reveal):
        items = Collapsible(label="Edit", reveal=reveal, expanded=True).render(_FakeHost())
        assert [type(item) for item in items] == [ActionRow, TextDisplay, TextDisplay]
        # The host adds each entry as an item, as a card does.
        card("## Filters", *items)

    def test_reveal_none_shows_only_the_trigger(self):
        items = Collapsible(label="Edit", reveal=lambda: None, expanded=True).render(_FakeHost())
        assert len(items) == 1
        assert isinstance(items[0], ActionRow)

    def test_reveal_text_shows_as_one_text_display(self):
        items = Collapsible(label="Edit", reveal=lambda: "Region: EU", expanded=True).render(
            _FakeHost()
        )
        assert [type(item) for item in items] == [ActionRow, TextDisplay]
        assert items[1].content == "Region: EU"
        # A card takes the TextDisplay as it is.
        assert card(*items).children[1].content == "Region: EU"

    @pytest.mark.parametrize(
        "reveal",
        [lambda: {"Region": "EU"}, lambda: 42, lambda: [TextDisplay("a"), 7]],
        ids=["dict", "number", "list-holding-a-number"],
    )
    def test_reveal_that_is_no_component_raises_naming_reveal(self, reveal):
        # A dict was iterated and its keys shown as text; it is refused like any other value.
        c = Collapsible(label="Edit", reveal=reveal, expanded=True)
        with pytest.raises(TypeError, match=r"Collapsible\.reveal\(\) must return V2 components"):
            c.render(_FakeHost())

    def test_trigger_first_false_puts_trigger_last(self):
        c = Collapsible(label="Edit", reveal=_reveal_one, expanded=True, trigger_first=False)
        items = c.render(_FakeHost())
        assert isinstance(items[-1], ActionRow)
        assert items[-1].children[0].custom_id.endswith("_trigger")

    def test_distinct_keys_avoid_collision(self):
        left = Collapsible(label="x", reveal=_reveal_one, key="left").render(_FakeHost())
        right = Collapsible(label="x", reveal=_reveal_one, key="right").render(_FakeHost())
        assert left[0].children[0].custom_id != right[0].children[0].custom_id

    def test_render_captures_view(self):
        c = Collapsible(label="Edit", reveal=_reveal_one)
        host = _FakeHost()
        c.render(host)
        assert c._view is host


class TestCollapsibleSummary:
    """A summary callable renders the trigger as an in-card action_section."""

    def test_summary_renders_action_section(self):
        c = Collapsible(label="Edit", reveal=_reveal_one, summary=lambda: "Flagged: Bob", key="rep")
        trigger = c.render(_FakeHost())[0]
        assert isinstance(trigger, Section)
        assert trigger.children[0].content == "Flagged: Bob"
        assert isinstance(trigger.accessory, StatefulButton)
        assert trigger.accessory.label == "Edit"
        assert trigger.accessory.custom_id == "rep_trigger"

    def test_no_summary_stays_bare_button(self):
        c = Collapsible(label="Edit", reveal=_reveal_one)
        assert isinstance(c.render(_FakeHost())[0], ActionRow)

    def test_empty_summary_falls_back_to_bare_button(self):
        # A summary that yields nothing (e.g. data not loaded yet) degrades to
        # the bare button rather than emitting an empty Section.
        c = Collapsible(label="Edit", reveal=_reveal_one, summary=lambda: "")
        assert isinstance(c.render(_FakeHost())[0], ActionRow)

    def test_summary_section_relabels_on_expand(self):
        c = Collapsible(
            label="Edit",
            expanded_label="Done",
            reveal=_reveal_one,
            summary=lambda: "text",
            expanded=True,
        )
        trigger = c.render(_FakeHost())[0]
        assert isinstance(trigger, Section)
        assert trigger.accessory.label == "Done"

    def test_summary_section_restyles_on_expand(self):
        # Style parity with the bare-button path: the Section accessory carries
        # the expanded style when open and the base style when collapsed.
        c = Collapsible(
            label="Edit",
            reveal=_reveal_one,
            summary=lambda: "text",
            style=discord.ButtonStyle.primary,
            expanded_style=discord.ButtonStyle.success,
            expanded=True,
        )
        assert c.render(_FakeHost())[0].accessory.style == discord.ButtonStyle.success
        c.collapse()
        assert c.render(_FakeHost())[0].accessory.style == discord.ButtonStyle.primary

    def test_summary_section_reemojis_on_expand(self):
        c = Collapsible(
            label="Edit",
            reveal=_reveal_one,
            summary=lambda: "text",
            emoji="\U0001f512",
            expanded_emoji="\U0001f513",
            expanded=True,
        )
        assert str(c.render(_FakeHost())[0].accessory.emoji) == "\U0001f513"

    def test_summary_trigger_first_false_puts_section_last(self):
        c = Collapsible(
            label="Edit",
            reveal=_reveal_one,
            summary=lambda: "text",
            expanded=True,
            trigger_first=False,
        )
        items = c.render(_FakeHost())
        assert isinstance(items[-1], Section)
        assert items[-1].accessory.custom_id.endswith("_trigger")

    def test_none_summary_falls_back_to_bare_button(self):
        # The fallback fires on None as well as empty string.
        c = Collapsible(label="Edit", reveal=_reveal_one, summary=lambda: None)
        assert isinstance(c.render(_FakeHost())[0], ActionRow)

    def test_summary_trigger_fuses_into_card(self):
        c = Collapsible(label="Edit", reveal=_reveal_one, summary=lambda: "summary", expanded=True)
        result = card("### Title", *c.render(_FakeHost()))
        assert isinstance(result, Container)

    def test_summary_given_as_text_renders_that_text(self):
        c = Collapsible(label="Edit", reveal=_reveal_one, summary="Advanced options")
        trigger = c.render(_FakeHost())[0]
        assert isinstance(trigger, Section)
        assert trigger.children[0].content == "Advanced options"

    def test_summary_neither_text_nor_callable_raises(self):
        with pytest.raises(
            TypeError, match="^Collapsible: summary must be a str, a callable, or None"
        ):
            Collapsible(label="Edit", reveal=_reveal_one, summary=5)

    def test_async_summary_raises(self):
        async def _async_summary():
            return "x"

        with pytest.raises(TypeError, match="^Collapsible: summary must be synchronous"):
            Collapsible(label="Edit", reveal=_reveal_one, summary=_async_summary)


class TestBlankTextFromAHookIsNothing:
    """A hook's text Discord would refuse to show (empty, or spaces alone) is
    nothing, as ``None`` is. A falsy ``summary()`` already fell back while a
    blank ``reveal()``, frame hook, or tab builder was refused at the send,
    and a ``summary()`` of spaces raised: one family, three answers."""

    @staticmethod
    def _placed(view):
        from cascadeui.views._placement import validate_placement

        validate_placement(view)
        texts = [c.content for c in view.walk_children() if isinstance(c, TextDisplay)]
        assert all(text.strip() for text in texts), texts

    @pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "spaces"])
    def test_a_blank_reveal_shows_the_trigger_alone(self, blank):
        c = Collapsible(label="Edit", reveal=lambda: blank, expanded=True)
        items = c.render(_FakeHost())
        assert len(items) == 1 and isinstance(items[0], ActionRow)

    @pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "spaces"])
    def test_a_blank_summary_falls_back_to_the_bare_button(self, blank):
        c = Collapsible(label="Edit", reveal=_reveal_one, summary=lambda: blank)
        assert isinstance(c.render(_FakeHost())[0], ActionRow)

    @pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "spaces"])
    def test_a_blank_text_in_a_reveal_list_is_left_out(self, blank):
        c = Collapsible(label="Edit", reveal=lambda: [blank, "kept"], expanded=True)
        items = c.render(_FakeHost())
        assert [i.content for i in items[1:]] == ["kept"]

    @pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "spaces"])
    async def test_a_blank_tab_builder_draws_the_tab_row_alone(self, blank):
        async def builder():
            return blank

        view = TabLayoutView(interaction=make_interaction(), tabs={"A": builder, "B": builder})
        await view.on_load()
        self._placed(view)

    @pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "spaces"])
    async def test_a_blank_menu_header_adds_nothing(self, blank):
        from cascadeui.views.patterns import MenuLayoutView

        class _Sub(StatefulLayoutView):
            pass

        class _Menu(MenuLayoutView):
            def build_header(self):
                return blank

        view = _Menu(interaction=make_interaction(), categories=[{"label": "Stats", "view": _Sub}])
        await view.on_load()
        self._placed(view)


class TestCollapsibleToggle:
    """The trigger toggles state and re-renders the host."""

    def test_collapse_expand_methods(self):
        c = Collapsible(label="Edit", reveal=_reveal_one)
        c.expand()
        assert c.expanded is True
        c.collapse()
        assert c.expanded is False

    async def test_a_toggle_waits_for_a_load_in_progress(self):
        """A toggle built the host's tree beside its load, from half-loaded data."""
        host = _LoadingHost(interaction=make_interaction(), user_id=1, guild_id=2)
        c = Collapsible(label="Edit", reveal=_reveal_one)
        c.render(host)
        host.composed.clear()

        during = await _render_during_a_load(host, lambda: c._toggle(make_interaction()))

        assert during == []
        assert host.composed == [(1, 1)]

    async def test_toggle_expands_and_rerenders(self):
        c = Collapsible(label="Edit", reveal=_reveal_one)
        host = _FakeHost()
        c.render(host)
        await c._toggle(make_interaction())
        assert c.expanded is True
        assert host.build_calls == 1
        assert host.refresh_calls == 1

    async def test_toggle_collapses_when_open(self):
        c = Collapsible(label="Edit", reveal=_reveal_one, expanded=True)
        host = _FakeHost()
        c.render(host)
        await c._toggle(make_interaction())
        assert c.expanded is False

    async def test_toggle_uses_reload_for_on_load_host(self):
        c = Collapsible(label="Edit", reveal=_reveal_one)
        host = _OnLoadHost()
        c.render(host)
        await c._toggle(make_interaction())
        assert c.expanded is True
        assert host.reload_calls == 1

    async def test_toggle_skips_finished_view(self):
        c = Collapsible(label="Edit", reveal=_reveal_one)
        host = _FakeHost(finished=True)
        c.render(host)
        await c._toggle(make_interaction())
        # State still flips, but no edit ships to a dead view (the finished
        # guard, not a missing view: build_ui is not called either).
        assert c.expanded is True
        assert host.build_calls == 0
        assert host.refresh_calls == 0

    async def test_toggle_fires_on_toggle_hook(self):
        seen = []

        class _Tracked(Collapsible):
            async def on_toggle(self, expanded):
                seen.append(expanded)

        c = _Tracked(label="Edit", reveal=_reveal_one)
        c.render(_FakeHost())
        await c._toggle(make_interaction())
        await c._toggle(make_interaction())
        assert seen == [True, False]


class TestPairSequenceAcceptance:
    """The {key: value} builders take the same data written as ordered pairs.

    tab_nav resolved ``active`` against the raw argument before normalizing,
    so a pair sequence bound it to a (label, callback) tuple: no tab matched,
    none rendered active, and an explicit active= was rejected for not being
    a key. choice_row advertised the pair form in its annotation and refused
    it in its body.
    """

    @staticmethod
    async def _cb(interaction):
        pass

    @staticmethod
    async def _cb2(interaction, value):
        pass

    def test_tab_nav_pairs_mark_the_first_tab_active(self):
        row = tab_nav([("Overview", self._cb), ("Stats", self._cb)])
        assert [b.style for b in row.children] == [
            discord.ButtonStyle.primary,
            discord.ButtonStyle.secondary,
        ]

    def test_tab_nav_pairs_honour_an_explicit_active(self):
        row = tab_nav([("Overview", self._cb), ("Stats", self._cb)], active="Stats")
        assert [b.style for b in row.children] == [
            discord.ButtonStyle.secondary,
            discord.ButtonStyle.primary,
        ]

    def test_tab_nav_mapping_form_is_unchanged(self):
        row = tab_nav({"Overview": self._cb, "Stats": self._cb}, active="Stats")
        assert [b.style for b in row.children] == [
            discord.ButtonStyle.secondary,
            discord.ButtonStyle.primary,
        ]

    def test_choice_row_accepts_pairs(self):
        row = choice_row([("Easy", 1), ("Hard", 2)], on_select=self._cb2)
        assert [b.label for b in row.children] == ["Easy", "Hard"]

    def test_choice_row_still_accepts_choice_and_mapping(self):
        assert [
            b.label for b in choice_row([Choice(label="A", value=1)], on_select=self._cb2).children
        ] == ["A"]
        assert [b.label for b in choice_row({"X": 1}, on_select=self._cb2).children] == ["X"]

    def test_choice_row_rejects_a_non_pair_entry(self):
        with pytest.raises(TypeError, match="mapping, a sequence of Choice"):
            choice_row(["Easy"], on_select=self._cb2)

    def test_button_row_and_key_value_accept_pairs(self):
        assert [b.label for b in button_row([("Save", self._cb)]).children] == ["Save"]
        assert key_value([("k", "v")]).content == "**k:** v"

    def test_choice_row_pairs_that_share_a_label_stay_two_options(self):
        row = choice_row([("A", 1), ("A", 2)], on_select=self._cb2)
        assert [b.label for b in row.children] == ["A", "A"]

    def test_key_value_pairs_that_share_a_label_stay_two_lines(self):
        """Labels often come from data (two players with one display name),
        and a mapping kept only the last of them."""
        assert key_value([("Alex", 3), ("Alex", 5)]).content == "**Alex:** 3\n**Alex:** 5"

    def test_key_value_refuses_what_is_not_pairs_naming_itself(self):
        with pytest.raises(TypeError, match=r"^key_value data must be a mapping"):
            key_value([("a", 1, 2)])

    def test_stats_card_names_itself_for_what_key_value_refuses(self):
        """stats_card() hands stats to key_value(), whose refusals named key_value's data."""
        with pytest.raises(TypeError, match=r"^stats_card stats must be a mapping"):
            stats_card("Stats", 5)
        with pytest.raises(ValueError, match=r"^stats_card: stats is empty"):
            stats_card("Stats", {})
        assert stats_card("Stats", [("Wins", 1), ("Wins", 2)]).children[2].content == (
            "**Wins:** 1\n**Wins:** 2"
        )

    def test_pairs_with_an_unhashable_key_are_refused_naming_the_owner(self):
        with pytest.raises(TypeError, match=r"^Theme 't' styles must be a mapping"):
            Theme("t", [(["primary_color"], 1)])

    @pytest.mark.parametrize(
        "build, owner",
        [
            (lambda pairs: Theme("t", pairs), "Theme 't' styles"),
            (
                lambda pairs: TabLayoutView(
                    interaction=make_interaction(), tabs=[(k, lambda: []) for k, _ in pairs]
                ),
                "TabLayoutView tabs",
            ),
            (
                lambda pairs: TabView(
                    interaction=make_interaction(), tabs=[(k, lambda: None) for k, _ in pairs]
                ),
                "TabView tabs",
            ),
        ],
        ids=["Theme", "TabLayoutView", "TabView"],
    )
    def test_pairs_that_repeat_a_key_are_refused_where_a_mapping_is_built(self, build, owner):
        """A dict built from them kept the last pair and dropped the first unseen."""
        build([("A", 1), ("B", 2)])

        with pytest.raises(ValueError, match=rf"^{owner} repeats the key 'A'; as a mapping"):
            build([("A", 1), ("B", 2), ("A", 3)])


class TestCompositeCursorRewindsWhenTheEditNeverLanded:
    """The V2 composites hold their own cursor and repaint through the host.

    Same shape as the paginated/wizard/tab patterns: state moves before the
    host's edit ships, so a dropped edit leaves it pointing somewhere the
    screen never went.
    """

    @staticmethod
    def _host(child, *, kind):
        class Host(RenderableLayoutView):
            def __init__(self, *, child=None, **kw):
                self.child = child
                super().__init__(**kw)

            def build_ui(self):
                self.clear_items()
                items = child.controls(self) if kind == "region" else child.render(self)
                for item in items:
                    self.add_item(item)

        host = Host(child=child, interaction=make_interaction(), user_id=1, guild_id=2)
        host.build_ui()
        message = MagicMock()
        message.id = 999
        message.edit = AsyncMock(side_effect=aiohttp.ClientOSError(104, "reset"))
        host._message = message
        return host, message

    async def test_paginated_region_rewinds_its_page(self):
        region = PaginatedRegion(items=list(range(30)), per_page=5)
        _host, message = self._host(region, kind="region")

        await region._make_step(1)(make_interaction())
        assert region.page == 0, "the cursor must stay on the slice still shown"

        message.edit = AsyncMock()
        await region._make_step(1)(make_interaction())
        assert region.page == 1, "the recovery press advances one page, not two"

    async def test_collapsible_rewinds_its_toggle(self):
        collapsible = Collapsible(label="More", reveal=lambda: [TextDisplay("body")], key="c")
        _host, message = self._host(collapsible, kind="collapsible")

        await collapsible._toggle(make_interaction())
        assert collapsible.expanded is False, "the trigger on screen never opened"

        message.edit = AsyncMock()
        await collapsible._toggle(make_interaction())
        assert collapsible.expanded is True

    async def test_paginated_region_rewinds_when_the_edit_is_refused(self):
        region = PaginatedRegion(items=list(range(30)), per_page=5)
        _host, message = self._host(region, kind="region")
        message.edit = AsyncMock(
            side_effect=discord.HTTPException(
                MagicMock(status=400, reason="Bad Request"), "Invalid Form Body"
            )
        )

        with pytest.raises(discord.HTTPException):
            await region._make_step(1)(make_interaction())
        assert region.page == 0, "the cursor must stay on the slice still shown"

        message.edit = AsyncMock()
        await region._make_step(1)(make_interaction())
        assert region.page == 1, "the recovery press advances one page, not two"

    async def test_collapsible_rewinds_when_its_reveal_raises(self):
        def broken():
            raise RuntimeError("database unavailable")

        collapsible = Collapsible(label="More", reveal=broken, key="c")
        _host, message = self._host(collapsible, kind="collapsible")
        message.edit = AsyncMock()

        with pytest.raises(RuntimeError, match="database unavailable"):
            await collapsible._toggle(make_interaction())

        assert collapsible.expanded is False, "the trigger on screen never opened"
        message.edit.assert_not_awaited()


class TestACompositeBuiltEachRenderKeepsItsState:
    """A composite the view builds anew in each render takes the state of the one it replaces.

    Built inside ``build_ui()`` (or ``on_load()``, or a tab builder), each redraw made a
    new one in its first state, so a click opened or paged only the old one and the
    screen never changed, with nothing logged above DEBUG.
    """

    @staticmethod
    def _labels(view):
        return [c.label for c in view.walk_children() if isinstance(c, discord.ui.Button)]

    @staticmethod
    def _texts(view):
        return [c.content for c in view.walk_children() if isinstance(c, TextDisplay)]

    @staticmethod
    def _queue(made=None):
        queue = Collapsible(label="Up Next", expanded_label="Hide", reveal=lambda: "queued")
        if made is not None:
            made.append(queue)
        return queue

    async def test_a_collapsible_built_in_build_ui_opens_stays_open_and_closes(self):
        class Player(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(
                    card(
                        "player", *TestACompositeBuiltEachRenderKeepsItsState._queue().render(self)
                    )
                )

        view = Player(interaction=make_interaction())
        await view.send()

        await _press(view, _labelled_button(view, "Up Next"))
        assert self._labels(view) == ["Hide"]
        assert "queued" in self._texts(view)

        # A redraw for something else (a timer, a state change) keeps it open.
        view.build_ui()
        await view.refresh()
        assert self._labels(view) == ["Hide"]

        await _press(view, _labelled_button(view, "Hide"))
        assert self._labels(view) == ["Up Next"]
        assert "queued" not in self._texts(view)

    async def test_a_view_built_while_another_draws_keeps_its_own_composites(self):
        # A view constructed in another's on_load() or build_ui() is no part of that
        # render: its composites, made in its own __init__ under the same default keys,
        # start in their own first state, not the open state and page the other shows.
        made = []

        class Detail(StatefulLayoutView):
            def __init__(self, *args, **kwargs):
                self.queue = Collapsible(label="Detail", reveal=lambda: "detail")
                self.pager = PaginatedRegion(items=list(range(9)), per_page=3)
                super().__init__(*args, **kwargs)

        class Player(StatefulLayoutView):
            async def on_load(self):
                made.append(Detail(interaction=make_interaction()))

            def build_ui(self):
                made.append(Detail(interaction=make_interaction()))
                queue = TestACompositeBuiltEachRenderKeepsItsState._queue()
                pager = PaginatedRegion(items=list(range(9)), per_page=3)
                self.clear_items()
                self.add_item(card("player", *queue.render(self), *pager.controls(self)))

        view = Player(interaction=make_interaction())
        await view.send()
        await _press(view, _labelled_button(view, "Up Next"))
        await _press(view, _labelled_button(view, "▶"))
        assert self._labels(view)[:2] == ["Hide", "◀"]

        made.clear()
        # The load, the reload's own draw, and the build below each make one.
        await view.reload()
        view.build_ui()
        assert len(made) == 3
        assert [(d.queue.expanded, d.pager.page) for d in made] == [(False, 0)] * 3

    async def test_a_region_built_in_build_ui_pages_before_its_rows_are_read(self):
        class Tasks(StatefulLayoutView):
            def build_ui(self):
                pager = PaginatedRegion(items=[f"task {n}" for n in range(9)], per_page=3)
                rows = [TextDisplay(task) for task in pager.page_items]
                self.clear_items()
                self.add_item(card("## Tasks", *rows, *pager.controls(self)))

        view = Tasks(interaction=make_interaction())
        await view.send()

        await _press(view, _labelled_button(view, "▶"))
        assert self._texts(view)[1:] == ["task 3", "task 4", "task 5"]
        assert "Page 2/3" in self._labels(view)

        view.build_ui()
        await view.refresh()
        assert self._texts(view)[1:] == ["task 3", "task 4", "task 5"]

    async def test_a_collapsible_built_in_a_tab_builder_opens(self):
        class Tabs(TabLayoutView):
            def __init__(self, **kw):
                super().__init__(tabs={"Queue": self._queue_tab, "Other": lambda: "other"}, **kw)

            def _queue_tab(self):
                return [
                    card(
                        "player", *TestACompositeBuiltEachRenderKeepsItsState._queue().render(self)
                    )
                ]

        view = Tabs(interaction=make_interaction())
        await view.send()

        await _press(view, _labelled_button(view, "Up Next"))
        assert "Hide" in self._labels(view)
        assert "queued" in self._texts(view)

    async def test_a_collapsible_built_in_on_load_opens(self):
        class Loaded(StatefulLayoutView):
            async def on_load(self):
                self.clear_items()
                self.add_item(
                    card(
                        "player", *TestACompositeBuiltEachRenderKeepsItsState._queue().render(self)
                    )
                )

        view = Loaded(interaction=make_interaction())
        await view.send()

        await _press(view, _labelled_button(view, "Up Next"))
        assert self._labels(view) == ["Hide"]

    async def test_a_collapsible_built_in_an_async_build_ui_opens(self):
        class Player(StatefulLayoutView):
            async def build_ui(self):
                self.clear_items()
                self.add_item(
                    card(
                        "player", *TestACompositeBuiltEachRenderKeepsItsState._queue().render(self)
                    )
                )

        view = Player(interaction=make_interaction())
        await view.build_ui()
        await view.send()

        await _press(view, _labelled_button(view, "Up Next"))
        assert self._labels(view) == ["Hide"]

    async def test_a_collapsible_built_in_a_build_ui_returning_a_coroutine_opens(self):
        class Player(StatefulLayoutView):
            def build_ui(self):
                return self._build()

            async def _build(self):
                self.clear_items()
                self.add_item(
                    card(
                        "player", *TestACompositeBuiltEachRenderKeepsItsState._queue().render(self)
                    )
                )

        view = Player(interaction=make_interaction())
        await view.build_ui()
        await view.send()

        await _press(view, _labelled_button(view, "Up Next"))
        assert self._labels(view) == ["Hide"]

    async def test_a_collapsible_built_in_a_wizard_step_opens(self):
        from cascadeui import WizardLayoutView

        class Setup(WizardLayoutView):
            def __init__(self, **kw):
                super().__init__(steps=[{"name": "Queue", "builder": self._step}], **kw)

            def _step(self):
                return [
                    card(
                        "player", *TestACompositeBuiltEachRenderKeepsItsState._queue().render(self)
                    )
                ]

        view = Setup(interaction=make_interaction())
        await view.send()

        await _press(view, _labelled_button(view, "Up Next"))
        assert "Hide" in self._labels(view)
        assert "queued" in self._texts(view)

    async def test_a_collapse_on_the_one_last_shown_reaches_the_next_render(self):
        """Code that kept the newest one and changed it is heard, as a click is."""

        class Player(StatefulLayoutView):
            def build_ui(self):
                self.queue = TestACompositeBuiltEachRenderKeepsItsState._queue()
                self.clear_items()
                self.add_item(card("player", *self.queue.render(self)))

        view = Player(interaction=make_interaction())
        await view.send()

        view.queue.expand()
        view.build_ui()
        assert self._labels(view) == ["Hide"]

    @pytest.mark.parametrize("unwrapped", [False, True], ids=["controls", "control_buttons"])
    async def test_a_set_page_on_the_region_last_shown_reaches_the_next_render(self, unwrapped):
        class Tasks(StatefulLayoutView):
            def build_ui(self):
                self.pager = PaginatedRegion(items=[f"task {n}" for n in range(9)], per_page=3)
                rows = [TextDisplay(task) for task in self.pager.page_items]
                nav = (
                    [ActionRow(*self.pager.control_buttons(self))]
                    if unwrapped
                    else self.pager.controls(self)
                )
                self.clear_items()
                self.add_item(card("## Tasks", *rows, *nav))

        view = Tasks(interaction=make_interaction())
        await view.send()

        view.pager.set_page(-1)
        view.build_ui()
        assert self._texts(view)[1:] == ["task 6", "task 7", "task 8"]

    async def test_a_given_expanded_is_the_views_to_set_on_every_render(self):
        """``expanded=self.open`` keeps working as it did: the view's value wins over the carry."""

        class Player(StatefulLayoutView):
            open = False

            def build_ui(self):
                queue = Collapsible(
                    label="Up Next",
                    expanded_label="Hide",
                    reveal=lambda: "queued",
                    expanded=self.open,
                )
                self.clear_items()
                self.add_item(card("player", *queue.render(self)))

        view = Player(interaction=make_interaction())
        await view.send()

        view.open = True  # an "Expand all" elsewhere on the panel
        view.build_ui()
        assert self._labels(view) == ["Hide"]

        view.open = False
        view.build_ui()
        assert self._labels(view) == ["Up Next"]

    @pytest.fixture
    def warned(self, monkeypatch, caplog):
        from cascadeui.components.patterns import v2

        monkeypatch.setattr(v2, "_UNDONE_WARNED", set())
        caplog.set_level(logging.WARNING, logger="cascadeui")
        return lambda: [
            r
            for r in caplog.records
            if r.name.startswith("cascadeui") and "the redraw built" in r.message
        ]

    async def test_a_click_the_build_undoes_warns_once(self, warned):
        class Player(StatefulLayoutView):
            def build_ui(self):
                queue = Collapsible(
                    label="Up Next", expanded_label="Hide", reveal=lambda: "queued", expanded=False
                )
                self.clear_items()
                self.add_item(card("player", *queue.render(self)))

        view = Player(interaction=make_interaction())
        await view.send()

        await _press(view, _labelled_button(view, "Up Next"))
        await _press(view, _labelled_button(view, "Up Next"))

        assert self._labels(view) == ["Up Next"]
        assert len(warned()) == 1
        assert "Player" in warned()[0].message and "on_toggle()" in warned()[0].message

    async def test_a_page_the_build_sets_back_warns(self, warned):
        class Tasks(StatefulLayoutView):
            def build_ui(self):
                pager = PaginatedRegion(items=[f"task {n}" for n in range(9)], per_page=3)
                pager.set_page(0)
                rows = [TextDisplay(task) for task in pager.page_items]
                self.clear_items()
                self.add_item(card("## Tasks", *rows, *pager.controls(self)))

        view = Tasks(interaction=make_interaction())
        await view.send()

        await _press(view, _labelled_button(view, "▶"))

        assert self._texts(view)[1:] == ["task 0", "task 1", "task 2"]
        assert len(warned()) == 1 and "on_page_changed()" in warned()[0].message

    async def test_a_list_that_shrank_under_the_click_does_not_warn(self, warned):
        class Tasks(StatefulLayoutView):
            tasks = [f"task {n}" for n in range(9)]

            def build_ui(self):
                pager = PaginatedRegion(items=self.tasks, per_page=3)
                rows = [TextDisplay(task) for task in pager.page_items]
                self.clear_items()
                self.add_item(card("## Tasks", *rows, *pager.controls(self)))

        view = Tasks(interaction=make_interaction())
        await view.send()
        await _press(view, _labelled_button(view, "▶"))
        view.tasks = view.tasks[:4]  # two pages now, while page 3 is asked for

        await _press(view, _labelled_button(view, "▶"))

        assert self._texts(view)[1:] == ["task 3"]
        assert warned() == []

    async def test_two_made_up_front_keep_their_own_state_under_one_key(self):
        class Modes(StatefulLayoutView):
            def __init__(self, **kw):
                super().__init__(**kw)
                self.first = Collapsible(label="A", reveal=lambda: "a body", expanded=True)
                self.second = Collapsible(label="B", reveal=lambda: "b body")
                self.showing = self.first

            def build_ui(self):
                self.clear_items()
                self.add_item(card("modes", *self.showing.render(self)))

        view = Modes(interaction=make_interaction())
        await view.send()
        assert "a body" in self._texts(view)

        view.showing = view.second
        view.build_ui()
        assert view.second.expanded is False
        assert "b body" not in self._texts(view)

    async def test_a_collapse_in_the_build_wins_over_the_state_it_took(self):
        class Player(StatefulLayoutView):
            done = False

            def build_ui(self):
                queue = TestACompositeBuiltEachRenderKeepsItsState._queue()
                if self.done:
                    queue.collapse()
                self.clear_items()
                self.add_item(card("player", *queue.render(self)))

        view = Player(interaction=make_interaction())
        await view.send()
        await _press(view, _labelled_button(view, "Up Next"))
        assert self._labels(view) == ["Hide"]

        view.done = True
        view.build_ui()
        assert self._labels(view) == ["Up Next"]

    async def test_a_click_from_the_screen_before_a_redraw_still_opens(self):
        """The click reaches the collapsible it was drawn with, which a redraw since replaced."""

        class Player(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(
                    card(
                        "player", *TestACompositeBuiltEachRenderKeepsItsState._queue().render(self)
                    )
                )

        view = Player(interaction=make_interaction())
        await view.send()
        drawn = _labelled_button(view, "Up Next")
        view.build_ui()

        await _press(view, drawn)
        assert self._labels(view) == ["Hide"]

    async def test_a_page_turn_from_the_screen_before_a_redraw_still_pages(self):
        class Tasks(StatefulLayoutView):
            def build_ui(self):
                pager = PaginatedRegion(items=[f"task {n}" for n in range(9)], per_page=3)
                rows = [TextDisplay(task) for task in pager.page_items]
                self.clear_items()
                self.add_item(card("## Tasks", *rows, *pager.controls(self)))

        view = Tasks(interaction=make_interaction())
        await view.send()
        drawn = _labelled_button(view, "▶")
        view.build_ui()

        await _press(view, drawn)
        assert self._texts(view)[1:] == ["task 3", "task 4", "task 5"]

    async def test_a_build_that_opens_it_by_its_own_flag_can_close_it(self):
        # The host keeps the open state itself and opens the picker only while its
        # flag is set, so a pick that clears the flag closes it, as it did when each
        # new collapsible started closed.
        class Picker(Collapsible):
            async def on_toggle(self, expanded):
                self.host.showing = expanded

        class Host(StatefulLayoutView):
            showing = False

            def build_ui(self):
                picker = Picker(label="Choose", expanded_label="Close", reveal=self._options)
                if self.showing:
                    picker.expand()
                self.clear_items()
                self.add_item(card("host", *picker.render(self)))

            def _options(self):
                return ActionRow(StatefulButton(label="Red", callback=self._pick))

            async def _pick(self, interaction):
                self.showing = False
                self.build_ui()
                await self.refresh()

        view = Host(interaction=make_interaction())
        await view.send()
        await _press(view, _labelled_button(view, "Choose"))
        assert self._labels(view) == ["Close", "Red"]

        await _press(view, _labelled_button(view, "Red"))
        assert self._labels(view) == ["Choose"]

    async def test_a_build_that_sets_the_page_by_its_own_flag_can_go_back_to_the_first(self):
        class Pager(PaginatedRegion):
            async def on_page_changed(self, page):
                self.host.page_shown = page

        class Tasks(StatefulLayoutView):
            page_shown = 0

            def build_ui(self):
                pager = Pager(items=[f"task {n}" for n in range(9)], per_page=3)
                if self.page_shown:
                    pager.set_page(self.page_shown)
                rows = [TextDisplay(task) for task in pager.page_items]
                reset = ActionRow(StatefulButton(label="Reset", callback=self._reset))
                self.clear_items()
                self.add_item(card("## Tasks", *rows, *pager.controls(self), reset))

            async def _reset(self, interaction):
                self.page_shown = 0
                self.build_ui()
                await self.refresh()

        view = Tasks(interaction=make_interaction())
        await view.send()
        await _press(view, _labelled_button(view, "▶"))
        assert self._texts(view)[1:] == ["task 3", "task 4", "task 5"]

        await _press(view, _labelled_button(view, "Reset"))
        assert self._texts(view)[1:] == ["task 0", "task 1", "task 2"]

    async def test_each_tab_keeps_its_own_collapsible_under_one_key(self):
        class Tabs(TabLayoutView):
            def __init__(self, **kw):
                super().__init__(tabs={"Alpha": self._alpha, "Beta": self._beta}, **kw)

            def _alpha(self):
                return Collapsible(label="Alpha details", reveal=lambda: "alpha body").render(self)

            def _beta(self):
                return Collapsible(label="Beta details", reveal=lambda: "beta body").render(self)

        view = Tabs(interaction=make_interaction())
        await view.send()
        await _press(view, _labelled_button(view, "Alpha details"))
        assert "alpha body" in self._texts(view)

        await view.show_tab("Beta")
        assert "Beta details" in self._labels(view)
        assert "beta body" not in self._texts(view)

        await view.show_tab("Alpha")
        assert "alpha body" in self._texts(view)

    async def test_each_tab_keeps_its_own_region_page_under_one_key(self):
        class Tabs(TabLayoutView):
            def __init__(self, **kw):
                super().__init__(tabs={"Alpha": self._alpha, "Beta": self._beta}, **kw)

            def _rows(self, name):
                pager = PaginatedRegion(items=[f"{name} {n}" for n in range(9)], per_page=3)
                return [*(TextDisplay(row) for row in pager.page_items), *pager.controls(self)]

            def _alpha(self):
                return self._rows("alpha")

            def _beta(self):
                return self._rows("beta")

        view = Tabs(interaction=make_interaction())
        await view.send()
        await _press(view, _labelled_button(view, "▶"))
        assert "alpha 3" in self._texts(view)

        await view.show_tab("Beta")
        assert "beta 0" in self._texts(view)

        await view.show_tab("Alpha")
        assert "alpha 3" in self._texts(view)

    async def test_each_step_keeps_its_own_collapsible_under_one_key(self):
        from cascadeui import WizardLayoutView

        class Setup(WizardLayoutView):
            def __init__(self, **kw):
                steps = [
                    {"name": "One", "builder": self._one},
                    {"name": "Two", "builder": self._two},
                ]
                super().__init__(steps=steps, **kw)

            def _one(self):
                return Collapsible(label="One details", reveal=lambda: "one body").render(self)

            def _two(self):
                return Collapsible(label="Two details", reveal=lambda: "two body").render(self)

        view = Setup(interaction=make_interaction())
        await view.send()
        await _press(view, _labelled_button(view, "One details"))
        assert "one body" in self._texts(view)

        forward = next(
            item
            for item in view.walk_children()
            if str(getattr(item, "custom_id", "")).startswith("wizard_next")
        )
        await _press(view, forward)
        assert "Two details" in self._labels(view)
        assert "two body" not in self._texts(view)

    async def test_a_toggle_whose_edit_never_landed_is_not_taken_by_the_next_render(self):
        made = []

        class Player(RenderableLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(
                    card(
                        "player",
                        *TestACompositeBuiltEachRenderKeepsItsState._queue(made).render(self),
                    )
                )

        view = Player(interaction=make_interaction(), user_id=1, guild_id=2)
        view.build_ui()
        message = MagicMock()
        message.id = 999
        message.edit = AsyncMock(side_effect=aiohttp.ClientOSError(104, "reset"))
        view._message = message

        await made[-1]._toggle(make_interaction())
        assert view.refresh_degraded

        view.build_ui()
        assert made[-1].expanded is False, "the trigger on screen never opened"
        assert self._labels(view) == ["Up Next"]

    async def test_a_page_whose_edit_never_landed_is_not_taken_by_the_next_render(self):
        made = []

        class Tasks(RenderableLayoutView):
            def build_ui(self):
                pager = PaginatedRegion(items=list(range(30)), per_page=5)
                made.append(pager)
                self.clear_items()
                self.add_item(card("tasks", *pager.controls(self)))

        view = Tasks(interaction=make_interaction(), user_id=1, guild_id=2)
        view.build_ui()
        message = MagicMock()
        message.id = 999
        message.edit = AsyncMock(side_effect=aiohttp.ClientOSError(104, "reset"))
        view._message = message

        await made[-1]._make_step(1)(make_interaction())

        view.build_ui()
        assert made[-1].page == 0, "the region must stay on the slice still shown"

    async def test_one_a_render_replaced_still_moves_what_the_panel_shows(self):
        """A hook holds the region it ran on, and a redraw meanwhile built another: a
        move made on the first went by the page it was built with, or changed nothing."""

        class Host(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                self.pager = PaginatedRegion(items=list("abcd"), per_page=1)
                self.more = Collapsible(label="More", reveal=lambda: TextDisplay("more"))
                for item in (*self.pager.controls(self), *self.more.render(self)):
                    self.add_item(item)

        view = Host(interaction=make_interaction())
        await view.send()
        pager, more = view.pager, view.more
        await view.redraw()
        await view.pager.show_page(2)
        assert view.pager is not pager

        pager.set_page(3)
        more.expand()
        assert (view.pager.page, view.more.expanded) == (3, True)
        more.collapse()
        assert view.more.expanded is False

        await view.pager.show_page(1)
        await pager._make_step(1)(make_interaction())
        assert view.pager.page == 2

    @pytest.mark.parametrize("per_render", [False, True], ids=["kept", "per_render"])
    async def test_a_seek_to_the_last_page_a_reload_moves_is_announced(self, per_render):
        """A seek to the last page that only the host's reload moves is announced
        after the render. A host building its region in each ``on_load()``
        resolved it on the new region, while the announce read the old one,
        which still showed the earlier last page: the hook never ran."""
        heard = []

        class Region(PaginatedRegion):
            async def on_page_changed(self, page):
                heard.append((page, self is self.host.pager))
                self.host.loaded = page

        class Host(StatefulLayoutView):
            loaded = None

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.rows, self.grow = 15, False
                self.pager = None if per_render else Region(per_page=3)

            async def on_load(self):
                if self.grow:
                    self.rows, self.grow = self.rows + 3, False
                items = [f"row {n}" for n in range(self.rows)]
                if per_render:
                    self.pager = Region(items=items, per_page=3)
                else:
                    self.pager.items = items
                self.clear_items()
                self.add_item(card("## Rows", *self.pager.page_items, *self.pager.controls(self)))
                self.add_item(TextDisplay(f"loaded {self.loaded}"))

        view = Host(interaction=make_interaction())
        await view.send()
        await view.pager.show_page(-1)
        assert (view.pager.page, view.pager.page_count) == (4, 5)
        heard.clear()

        view.grow = True
        await view.pager.show_page(-1)

        assert (view.pager.page, view.pager.page_count) == (5, 6)
        assert heard == [(5, True)]
        # Drawn again, since the page was on screen before its data was loaded.
        assert view.children[-1].content == "loaded 5"

    async def test_another_views_render_from_a_dispatch_runs_in_its_own_context(self):
        """A view that dispatched from its ``on_load()`` passed its render context to
        every other subscriber's render: one drawing its composites by hand took the
        first view's collapsible state and page, and its theme."""
        from cascadeui.state.singleton import get_store
        from cascadeui.theming.context import _rendering_view, get_current_theme

        seen = []

        class _Board(StatefulLayoutView):
            subscribed_actions = frozenset({"PROBE_SCORES_LOADED"})

            async def on_state_changed(self, state):
                seen.append((_rendering_view(), get_current_theme()))

        class _Hub(StatefulLayoutView):
            async def on_load(self):
                await self.dispatch("PROBE_SCORES_LOADED", {})

            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("hub"))

        board_theme = Theme("board", {})
        board = _Board(interaction=make_interaction(user_id=2), theme=board_theme)
        board.add_item(TextDisplay("board"))
        await board.send()
        hub = _Hub(interaction=make_interaction(user_id=1), theme=Theme("hub", {}))
        await hub.send()
        await get_store()._flush_notifications()

        assert seen == [(board, board_theme)]


@pytest.fixture
def undrawn(monkeypatch, caplog):
    """The "did not draw it again" warnings logged so far, as text."""
    from cascadeui.components.patterns import v2

    monkeypatch.setattr(v2, "_UNDRAWN_WARNED", set())
    caplog.set_level(logging.WARNING, logger="cascadeui")
    return lambda: [
        r.getMessage()
        for r in caplog.records
        if r.name.startswith("cascadeui") and "did not draw it again" in r.getMessage()
    ]


def _with_own_redraw(view, body, **attrs):
    """``view`` built again from a subclass whose ``redraw()`` calls ``body``."""

    async def redraw(self):
        if body == "super":
            return await super(host, self).redraw()
        return await getattr(self, body)()

    host = type("Own", (type(view),), {"redraw": redraw, **attrs})
    return host(interaction=make_interaction(), **view._init_kwargs)


class TestACompositeInAPatternHookRedrawsOnItsClick:
    """A composite a pattern's own hook drew is drawn again by its click.

    The patterns keep ``build_extra_items()``'s items from ``__init__``, build a
    leaderboard's header and footer into its pages, and compose a page only when
    what it is built from changes, so a collapsible placed there answered its
    click and the panel never changed, built once or anew, with nothing logged.
    """

    KINDS = [
        "paginator extras",
        "tabs extras",
        "wizard extras",
        "form extras",
        "board header",
        "board footer",
        "paginator page",
    ]

    @staticmethod
    def _host(kind, each):
        from cascadeui import (
            FormLayoutView,
            LeaderboardLayoutView,
            PaginatedLayoutView,
            WizardLayoutView,
        )

        class Queue:
            def drawn(self):
                if each or not hasattr(self, "_queue"):
                    self._queue = Collapsible(
                        label="Up Next", expanded_label="Hide", reveal=lambda: "queued"
                    )
                return [card("queue", *self._queue.render(self))]

        class Extras(Queue):
            def build_extra_items(self):
                for item in self.drawn():
                    self.add_item(item)

        class Pager(Extras, PaginatedLayoutView):
            pass

        class Tabs(Extras, TabLayoutView):
            pass

        class Setup(Extras, WizardLayoutView):
            pass

        class Signup(Extras, FormLayoutView):
            pass

        class BoardHeader(Queue, LeaderboardLayoutView):
            def build_header(self, page):
                return self.drawn()

        class BoardFooter(Queue, LeaderboardLayoutView):
            def build_footer(self, page):
                return self.drawn()

        class PagedQueue(Queue, PaginatedLayoutView):
            def __init__(self, **kw):
                super().__init__(pages=[self.drawn, lambda: "two"], **kw)

        made = {
            "paginator extras": lambda i: Pager(interaction=i, pages=["one", "two"]),
            "tabs extras": lambda i: Tabs(interaction=i, tabs={"A": lambda: "a", "B": lambda: "b"}),
            "wizard extras": lambda i: Setup(
                interaction=i, steps=[{"name": "A", "builder": lambda: ["a"]}]
            ),
            "form extras": lambda i: Signup(
                interaction=i, fields=[{"id": "name", "label": "Name", "type": "text"}]
            ),
            "board header": lambda i: BoardHeader(interaction=i, entries=[(1, {"wins": 3})]),
            "board footer": lambda i: BoardFooter(interaction=i, entries=[(1, {"wins": 3})]),
            "paginator page": lambda i: PagedQueue(interaction=i),
        }
        return made[kind](make_interaction())

    @staticmethod
    def _labels(view):
        return [c.label for c in view.walk_children() if isinstance(c, discord.ui.Button)]

    @pytest.mark.parametrize("own", [None, "reload", "super"])
    @pytest.mark.parametrize("each", [False, True], ids=["built once", "built each time"])
    @pytest.mark.parametrize("kind", KINDS)
    async def test_the_click_opens_and_closes_it(self, kind, each, own, undrawn):
        """``own``: what the host's own ``redraw()`` calls, which the click then runs.

        A paginator composed its tree only when an input changed, and a leaderboard
        built its pages only when the entries did, so such a click changed nothing.
        """
        view = self._host(kind, each)
        if own:
            view = _with_own_redraw(view, own)
        await view.send()

        await _press(view, _labelled_button(view, "Up Next"))
        assert "Hide" in self._labels(view)
        assert "queued" in [c.content for c in view.walk_children() if isinstance(c, TextDisplay)]

        await _press(view, _labelled_button(view, "Hide"))
        assert "Up Next" in self._labels(view) and "Hide" not in self._labels(view)
        assert undrawn() == []

    async def test_an_opened_extra_stays_open_through_a_page_turn(self, undrawn):
        view = self._host("paginator extras", each=False)
        await view.send()
        await _press(view, _labelled_button(view, "Up Next"))

        await _press(view, _labelled_button(view, "▶"))

        assert "Hide" in self._labels(view) and "Page 2/2" in self._labels(view)

    async def test_a_click_a_cooldown_postpones_does_not_warn(self, undrawn):
        """A reload inside a cooldown window waits for its end: no acting click waives it.

        A leaderboard header is built from the entries, so its composite still reloads;
        the other patterns draw theirs through ``redraw()`` and answer at once.
        """
        from helpers import still_clock

        view = self._host("board header", each=False)
        view.set_class_attribute("refresh_cooldown_ms", 60_000)
        await view.send()
        with still_clock():
            # A background edit (a ticker's) lands and opens the window.
            view.add_item(TextDisplay("ticker"))
            await view.refresh()

            await _press(view, _labelled_button(view, "Up Next"))

            assert view._reload_pending is True, "the click's reload waits for the window"
            assert view._queue.expanded is True
            assert undrawn() == []
        await view.exit()

    async def test_a_view_that_never_draws_it_again_warns_once(self, undrawn):
        class Once(StatefulLayoutView):
            async def on_load(self):
                if not self.children:
                    self.queue = Collapsible(
                        label="Up Next", expanded_label="Hide", reveal=lambda: "queued"
                    )
                    self.add_item(card("queue", *self.queue.render(self)))

        view = Once(interaction=make_interaction())
        await view.send()

        await _press(view, _labelled_button(view, "Up Next"))
        await _press(view, _labelled_button(view, "Up Next"))

        assert self._labels(view) == ["Up Next"]
        assert len(undrawn()) == 1
        assert "Once" in undrawn()[0] and "build_ui()" in undrawn()[0]

    async def test_a_render_that_takes_it_away_does_not_warn(self, undrawn):
        class Picker(StatefulLayoutView):
            def __init__(self, **kw):
                super().__init__(**kw)
                host = self

                class Closing(Collapsible):
                    async def on_toggle(self, expanded):
                        host.done = expanded

                self.done = False
                self.queue = Closing(label="Up Next", reveal=lambda: "queued")

            def build_ui(self):
                self.clear_items()
                self.add_item(card("picker", *([] if self.done else self.queue.render(self))))

        view = Picker(interaction=make_interaction())
        await view.send()

        await _press(view, _labelled_button(view, "Up Next"))

        assert "Up Next" not in self._labels(view)
        assert undrawn() == []


_composite_host = TestACompositeInAPatternHookRedrawsOnItsClick._host
_button_labels = TestACompositeInAPatternHookRedrawsOnItsClick._labels


class _Counted(LeaderboardLayoutView):
    def __init__(self, **kw):
        self.calls = []
        super().__init__(**kw)

    def build_header(self, page):
        self.calls.append("header")
        if not hasattr(self, "_queue"):
            self._queue = Collapsible(
                label="Up Next", expanded_label="Hide", reveal=lambda: "queued"
            )
        return [card("queue", *self._queue.render(self))]

    def build_extra_items(self):
        self.calls.append("extras")
        if not hasattr(self, "_extra"):
            self._extra = Collapsible(
                label="More", expanded_label="Less", reveal=lambda: "more", key="more"
            )
        for item in self._extra.render(self):
            self.add_item(item)


class TestACompositeChangeIsDrawnOnce:
    """A pattern draws a changed composite again at its next draw, once, in the hook that drew it.

    A pattern keeps what its hooks drew, and did not see a composite in it change, so
    ``collapse()`` in a callback and then ``redraw()`` left the section open.
    """

    async def _board(self, cls=_Counted):
        view = cls(interaction=make_interaction(), entries=[(1, {"wins": 3})])
        await view.send()
        view.calls.clear()
        return view

    async def test_an_unchanged_redraw_or_reload_runs_no_hook(self):
        view = await self._board()
        await _press(view, _labelled_button(view, "Up Next"))
        await _press(view, _labelled_button(view, "More"))
        view.calls.clear()

        await view.redraw()
        await view.reload()
        await view.show_page(0)

        assert view.calls == []

    async def test_a_header_click_leaves_the_extras_hook_alone(self):
        view = await self._board()

        await _press(view, _labelled_button(view, "Up Next"))

        assert "Hide" in _button_labels(view)
        assert view.calls == ["header"]

    async def test_an_extras_click_builds_a_boards_page_too(self):
        """As the forced reload did: a header can show what the extras composite's hook changed."""
        view = await self._board()

        await _press(view, _labelled_button(view, "More"))

        assert "Less" in _button_labels(view)
        assert sorted(view.calls) == ["extras", "header"]

    async def test_a_build_that_sets_the_state_itself_builds_once(self):
        """``expand()`` inside the build is the build's own state: no draw is owed for it."""

        class Opens(LeaderboardLayoutView):
            calls = 0

            def build_header(self, page):
                type(self).calls += 1
                queue = Collapsible(label="Up Next", expanded_label="Hide", reveal=lambda: "q")
                queue.expand()
                return [card("queue", *queue.render(self))]

        view = Opens(interaction=make_interaction(), entries=[(1, {"wins": 3})])
        await view.send()
        Opens.calls = 0

        await view.redraw()
        await view.redraw()

        assert Opens.calls == 0

    async def test_a_draw_nothing_made_is_made_by_the_next_one(self, undrawn):
        """An override that only refreshes leaves the click undrawn; the view's next load draws it."""
        made = _composite_host("paginator extras", each=False)

        view = _with_own_redraw(made, "refresh")
        await view.send()

        await _press(view, _labelled_button(view, "Up Next"))
        assert "Hide" not in _button_labels(view)
        assert len(undrawn()) == 1 and "Own.redraw()" in undrawn()[0]

        await view.reload()
        assert "Hide" in _button_labels(view)

    @pytest.mark.parametrize("kind", ["board header", "tabs extras", "paginator extras"])
    async def test_a_click_whose_edit_was_dropped_is_drawn_back(self, kind):
        """The failed render drew the open state into the tree and the click was put back."""
        view = _composite_host(kind, each=False)
        await view.send()
        down = aiohttp.ClientConnectionError("down")
        edit, view._message.edit = view._message.edit, type(view._message.edit)(side_effect=down)
        button = _labelled_button(view, "Up Next")
        interaction = make_interaction(message=view._message)
        interaction.response.edit_message.side_effect = down
        interaction.data = {"component_type": 2, "custom_id": button.custom_id}

        await view._scheduled_task(button, interaction)
        assert view._queue.expanded is False
        view._message.edit = edit

        await view.redraw()

        assert "Hide" not in _button_labels(view) and "Up Next" in _button_labels(view)

    @pytest.mark.parametrize("kind", ["tabs extras", "paginator extras"])
    async def test_a_click_whose_way_back_failed_too_is_drawn_back(self, kind):
        """The hook raised for the state gone back to, so nothing was drawn from it then."""
        view = _composite_host(kind, each=False)
        await view.send()
        view._queue.on_toggle = AsyncMock(side_effect=[None, RuntimeError("still down"), None])
        down = aiohttp.ClientConnectionError("down")
        edit, view._message.edit = view._message.edit, AsyncMock(side_effect=down)
        button = _labelled_button(view, "Up Next")
        interaction = make_interaction(message=view._message)
        interaction.response.edit_message.side_effect = down
        interaction.data = {"component_type": 2, "custom_id": button.custom_id}

        await view._scheduled_task(button, interaction)
        assert view._queue.on_toggle.await_args_list == [call(True), call(False)]
        view._message.edit = edit
        await view.redraw()

        assert "Hide" not in _button_labels(view) and "Up Next" in _button_labels(view)

    @pytest.mark.parametrize("call", ["redraw", "reload"])
    @pytest.mark.parametrize("kind", TestACompositeInAPatternHookRedrawsOnItsClick.KINDS)
    async def test_a_state_set_from_code_shows_on_the_next_draw(self, kind, call):
        """``expand()`` or ``collapse()`` in a callback, then the view's own draw."""
        view = _composite_host(kind, each=False)
        await view.send()

        view._queue.expand()
        await getattr(view, call)()
        assert "Hide" in _button_labels(view)

        view._queue.collapse()
        await getattr(view, call)()
        assert "Up Next" in _button_labels(view) and "Hide" not in _button_labels(view)

    async def test_a_click_while_another_reload_fetches_still_draws(self, undrawn):
        """The reload already running took its entries before the click; the click's own draws it."""
        parked, gate = asyncio.Event(), asyncio.Event()
        made = _composite_host("board header", each=False)

        async def get_entries(self):
            if self.slow:
                self.slow = False
                parked.set()
                await gate.wait()
            return [(1, {"wins": 3})]

        view = _with_own_redraw(made, "reload", get_entries=get_entries)
        view.slow = False
        await view.send()
        view.slow = True
        running = asyncio.create_task(view.reload())
        await parked.wait()

        click = asyncio.create_task(_press(view, _labelled_button(view, "Up Next")))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(running, click)

        assert "Hide" in _button_labels(view)
        assert undrawn() == []

    @pytest.mark.parametrize("kind", ["board header", "paginator extras", "paginator page"])
    async def test_a_click_a_cooldown_postponed_draws_at_the_window_end(self, kind, undrawn):
        """The override returns nothing, so only the pending reload says the click is waiting."""
        made = _composite_host(kind, each=False)

        async def redraw(self):
            await self.reload()

        host = type("Own", (type(made),), {"redraw": redraw})
        view = host(interaction=make_interaction(), **made._init_kwargs)
        await view.send()
        with still_clock() as now:
            view._cooldown_not_before = now[0] + 0.05

            await _press(view, _labelled_button(view, "Up Next"))
            assert view._reload_pending is True
            assert undrawn() == []

            now[0] += 1
            await asyncio.wait_for(view._deferred_refresh_task, 5)
        assert "Hide" in _button_labels(view)
        await view.exit()

    async def test_a_build_that_closes_what_a_click_opened_builds_once(self):
        """The build's own ``collapse()`` is shown by the build running, so it owes no draw."""

        class Closes(LeaderboardLayoutView):
            calls = 0

            def build_header(self, page):
                type(self).calls += 1
                if not hasattr(self, "_queue"):
                    self._queue = Collapsible(label="Up Next", reveal=lambda: "q")
                self._queue.collapse()
                return [card("queue", *self._queue.render(self))]

        view = Closes(interaction=make_interaction(), entries=[(1, {"wins": 3})])
        await view.send()
        await _press(view, _labelled_button(view, "Up Next"))
        Closes.calls = 0

        await view.redraw()

        assert Closes.calls == 0


class _Paged:
    """A region of six letters, two a page, drawn by whichever hook the host names."""

    def drawn(self):
        self.draws = getattr(self, "draws", 0) + 1
        if not hasattr(self, "_region"):
            self._region = PaginatedRegion(items=list("abcdef"), per_page=2)
        return [card("".join(self._region.page_items), *self._region.controls(self))]


class _RegionBoard(_Paged, LeaderboardLayoutView):
    def build_header(self, page):
        return self.drawn()


class _RegionPager(_Paged, PaginatedLayoutView):
    def build_extra_items(self):
        for item in self.drawn():
            self.add_item(item)


class _RegionPage(_Paged, PaginatedLayoutView):
    def __init__(self, **kw):
        super().__init__(**{**kw, "pages": [lambda: self.drawn()]})


def _region_host(kind, body=None):
    if kind == "board header":
        view = _RegionBoard(interaction=make_interaction(), entries=[(1, {"wins": 3})])
    else:
        host = _RegionPage if kind == "paginator page" else _RegionPager
        view = host(interaction=make_interaction(), pages=["one"])
    return _with_own_redraw(view, body) if body else view


def _texts(view):
    return [c.content for c in view.walk_children() if isinstance(c, TextDisplay)]


class TestARegionInAPatternHookTurnsItsPage:
    """The same for a ``PaginatedRegion``: its page, and the items it is given."""

    @pytest.mark.parametrize("body", ["reload", "super"])
    @pytest.mark.parametrize("kind", ["board header", "paginator extras"])
    async def test_under_the_hosts_own_redraw(self, kind, body):
        view = _region_host(kind, body)
        await view.send()
        turn = next(
            c for c in view.walk_children() if getattr(c, "custom_id", None) == "region_page_next"
        )

        await _press(view, turn)

        assert "cd" in _texts(view)

    @pytest.mark.parametrize("kind", ["board header", "paginator extras"])
    async def test_set_page_from_code_shows_on_the_next_redraw(self, kind):
        view = _region_host(kind)
        await view.send()

        view._region.set_page(2)
        await view.redraw()
        assert "ef" in _texts(view)

        view.draws = 0
        view._region.set_page(2)
        await view.redraw()
        assert view.draws == 0, "a seek to the page already shown asks for no draw"

    @pytest.mark.parametrize("where", ["callback", "on_load", "on_state_changed"])
    @pytest.mark.parametrize("kind", ["board header", "paginator extras", "paginator page"])
    async def test_new_items_are_drawn(self, kind, where):
        """Items given in ``on_load()`` are the documented shape, and the hook drew the old ones."""
        base = type(_region_host(kind))
        fresh = ["xy"]

        class Host(base):
            subscribed_actions = {"ITEMS_TEST_CHANGED"}

            async def on_load(self):
                if where == "on_load" and hasattr(self, "_region"):
                    self._region.items = list(fresh[0])
                await super().on_load()

            async def on_state_changed(self, state):
                if where == "on_state_changed":
                    self._region.items = list(fresh[0])
                await super().on_state_changed(state)

        view = Host(interaction=make_interaction(), **_region_host(kind)._init_kwargs)
        await view.send()
        fresh[0] = "pq"

        if where == "callback":
            view._region.items = list(fresh[0])
            await view.redraw()
        elif where == "on_load":
            await view.reload()
        else:
            await view.dispatch("ITEMS_TEST_CHANGED")

        assert "pq" in _texts(view)

    @pytest.mark.parametrize("kind", ["board header", "paginator extras"])
    async def test_a_turn_whose_edit_was_dropped_is_drawn_back(self, kind):
        """The failed render drew page two into the tree and the region went back to page one."""
        view = _region_host(kind)
        await view.send()
        down = aiohttp.ClientConnectionError("down")
        turn = next(
            c for c in view.walk_children() if getattr(c, "custom_id", None) == "region_page_next"
        )
        interaction = make_interaction(message=view._message)
        interaction.response.edit_message.side_effect = down
        interaction.data = {"component_type": 2, "custom_id": turn.custom_id}
        edit, view._message.edit = view._message.edit, AsyncMock(side_effect=down)

        await view._scheduled_task(turn, interaction)
        assert view._region.page == 0
        view._message.edit = edit
        await view.redraw()

        assert "ab" in _texts(view) and "cd" not in _texts(view)

    async def test_a_turn_whose_way_back_failed_too_is_drawn_back(self):
        """The hook raised for the page gone back to, so nothing was drawn from it then."""
        view = _region_host("paginator extras")
        await view.send()
        changed = AsyncMock(side_effect=[None, RuntimeError("still down"), None])
        view._region.on_page_changed = changed
        down = aiohttp.ClientConnectionError("down")
        turn = next(
            c for c in view.walk_children() if getattr(c, "custom_id", None) == "region_page_next"
        )
        interaction = make_interaction(message=view._message)
        interaction.response.edit_message.side_effect = down
        interaction.data = {"component_type": 2, "custom_id": turn.custom_id}
        edit, view._message.edit = view._message.edit, AsyncMock(side_effect=down)

        await view._scheduled_task(turn, interaction)
        assert changed.await_args_list == [call(1), call(0)]
        view._message.edit = edit
        await view.redraw()

        assert "ab" in _texts(view) and "cd" not in _texts(view)

    @pytest.mark.parametrize("kind", ["board header", "paginator extras"])
    async def test_items_from_a_task_the_hook_started_are_drawn(self, kind):
        """The task copied the hook's context, and runs on after the hook's draw."""
        go = asyncio.Event()

        class Host(type(_region_host(kind))):
            ticker = None

            def drawn(self):
                items = super().drawn()
                if self.ticker is None:
                    self.ticker = asyncio.create_task(self.tick())
                return items

            async def tick(self):
                await go.wait()
                self._region.items = list("pq")
                await self.redraw()

        view = Host(interaction=make_interaction(), **_region_host(kind)._init_kwargs)
        await view.send()
        go.set()
        await view.ticker

        assert "pq" in _texts(view)

    @pytest.mark.parametrize("kind", ["board header", "paginator extras"])
    async def test_a_hook_that_gives_the_items_itself_is_not_run_again(self, kind):
        """The hook's own draw shows them, so the next load owes nothing."""

        class Host(type(_region_host(kind))):
            def drawn(self):
                if hasattr(self, "_region"):
                    self._region.items = list("abcdef")
                return super().drawn()

        view = Host(interaction=make_interaction(), **_region_host(kind)._init_kwargs)
        await view.send()
        view._region.set_page(1)
        view.draws = 0
        await view.reload()
        assert view.draws == 1 and "cd" in _texts(view)

        await view.reload()
        await view.redraw()

        assert view.draws == 1


def _style_seams():
    """Each place a button style reaches the library, as (name, build(style), owner text)."""
    from cascadeui import (
        PaginatedLayoutView,
        PaginatedRegion,
        RoleCategory,
        RolesLayoutView,
        RowButton,
        StatefulButton,
    )
    from cascadeui.components.patterns.v1 import ConfirmationButtons
    from cascadeui.components.wrappers import with_confirmation

    def host():
        return StatefulLayoutView(interaction=make_interaction())

    def class_attribute(style):
        type("Pager", (PaginatedLayoutView,), {"next_button_style": style})

    def instance_override(style):
        pager = PaginatedLayoutView(
            interaction=make_interaction(),
            pages=[[TextDisplay("a")], [TextDisplay("b")]],
        )
        pager.set_class_attribute("prev_button_style", style)

    def region(style):
        cls = type("Region", (PaginatedRegion,), {"next_button_style": style})
        cls(items=list(range(12)), per_page=2).controls(host())

    def role_hook(style):
        class Panel(RolesLayoutView):
            categories = [RoleCategory(name="Hues", roles={"Red": 1})]

            @classmethod
            def format_button_style(cls, role_name, role_id, category):
                return style

        Panel.build_category_card(Panel.categories[0])

    return [
        ("button_row", lambda s: button_row({"A": _noop}, style=s), "button_row: style"),
        (
            "RowButton.style",
            lambda s: button_row([RowButton("A", _noop, style=s)]),
            "button_row: style",
        ),
        (
            "action_section",
            lambda s: action_section("t", label="A", callback=_noop, style=s),
            "action_section: style",
        ),
        (
            "confirm_section",
            lambda s: confirm_section("t", on_confirm=_noop, on_cancel=_noop, confirm_style=s),
            "confirm_section: confirm_style",
        ),
        (
            "cycle_button",
            lambda s: cycle_button(values=["a", "b"], on_change=_noop_with_value, style=s),
            "cycle_button: style",
        ),
        (
            "choice_row",
            lambda s: choice_row({"a": 1}, on_select=_noop_with_value, active_style=s),
            "choice_row: active_style",
        ),
        ("tab_nav", lambda s: tab_nav({"A": _noop}, inactive_style=s), "tab_nav: inactive_style"),
        (
            "Collapsible",
            lambda s: Collapsible(label="C", reveal=lambda: [], expanded_style=s),
            "Collapsible: expanded_style",
        ),
        ("PaginatedRegion class attribute", region, "Region: next_button_style"),
        ("view class attribute", class_attribute, "Pager: next_button_style"),
        ("set_class_attribute", instance_override, "PaginatedLayoutView: prev_button_style"),
        (
            "StatefulButton",
            lambda s: StatefulButton(label="Go", style=s, callback=_noop),
            "StatefulButton 'Go': style",
        ),
        (
            "make_exit_button",
            lambda s: host().make_exit_button(style=s),
            "StatefulButton 'Exit': style",
        ),
        (
            "V1 ConfirmationButtons",
            lambda s: ConfirmationButtons(on_confirm=_noop, on_cancel=_noop, cancel_style=s),
            "StatefulButton 'No': style",
        ),
        (
            "with_confirmation",
            lambda s: with_confirmation(StatefulButton(label="x", callback=_noop), cancel_style=s),
            "with_confirmation: cancel_style",
        ),
        (
            "RoleCategory",
            lambda s: RoleCategory(name="Hues", roles={"Red": 1}, button_style=s),
            "RoleCategory 'Hues': button_style",
        ),
        ("format_button_style()", role_hook, "Panel: format_button_style()"),
    ]


class TestAStyleThatSendsNoClickIsRefused:
    """A link or premium style on a button the library gives a custom_id built,
    and the send was refused by Discord with an HTTP 400 naming no builder:
    those buttons take a url or a sku_id instead, and send no click. Every
    place a style enters refuses it, naming itself; the same places refuse a
    style that is not a ButtonStyle, which built and failed at send."""

    @pytest.mark.parametrize("style", [discord.ButtonStyle.link, discord.ButtonStyle.premium])
    @pytest.mark.parametrize("seam", _style_seams(), ids=lambda seam: seam[0])
    def test_a_link_or_premium_style_is_refused_naming_where_it_was_given(self, seam, style):
        _name, build, owner = seam

        with pytest.raises(ValueError, match=rf"^{re.escape(owner)} is {style}, which Discord"):
            build(style)

    @pytest.mark.parametrize("seam", _style_seams(), ids=lambda seam: seam[0])
    def test_a_style_that_is_not_a_button_style_is_refused(self, seam):
        name, build, owner = seam
        # The view's class-attribute table words its refusal Cls.attr.
        if name in ("view class attribute", "set_class_attribute"):
            owner = owner.replace(": ", ".")

        with pytest.raises(TypeError, match=rf"^{re.escape(owner)} must be a discord\.ButtonStyle"):
            build("danger")

    def test_a_button_that_carries_its_own_url_or_sku_is_left_alone(self):
        from cascadeui import LinkButton, StatefulButton

        assert LinkButton("Docs", "https://example.com").url == "https://example.com"
        assert link_section("t", label="Docs", url="https://example.com").accessory.url
        linked = StatefulButton(label="Docs", url="https://example.com")
        assert linked.style is discord.ButtonStyle.link
        premium = discord.ui.Button(sku_id=123)
        assert premium.style is discord.ButtonStyle.premium


class TestACompositeKeyTooLongForItsIds:
    """A composite builds its ids from its caller's key. discord.py stores an
    id unchecked, so a V1 view sent one past Discord's cap and the send was
    refused with HTTP 400 naming no component, and a V2 view's placement check
    refused it at send, naming the id rather than the key."""

    @pytest.mark.parametrize(
        "build, longest, fix",
        [
            (
                lambda key: PaginatedRegion(items=[1, 2], key=key),
                83,
                "shorten key to at most 83 characters",
            ),
            (
                lambda key: Collapsible(label="More", reveal=lambda: [], key=key),
                92,
                "shorten key to at most 92 characters",
            ),
            (
                lambda key: _toggle_group(["A"], key=key),
                98,
                "shorten key, or the option label",
            ),
        ],
        ids=["PaginatedRegion", "Collapsible", "ToggleGroup"],
    )
    def test_the_longest_key_that_fits_builds_and_one_more_is_refused(self, build, longest, fix):
        build("k" * longest)

        with pytest.raises(ValueError, match=rf"is 101 characters.*\n  Fix: {re.escape(fix)}"):
            build("k" * (longest + 1))

    def test_a_toggle_group_option_label_counts_toward_its_id(self):
        with pytest.raises(ValueError, match=r"^ToggleGroup: custom_id 'toggle_o+'"):
            _toggle_group(["O" * 95])


def _toggle_group(options, **kwargs):
    from cascadeui.components.patterns.v1 import ToggleGroup

    async def picked(interaction, value):
        pass

    return ToggleGroup(options, on_select=picked, **kwargs)


# // ========================================( Labels shown after a click )======================================== // #


async def _any_callback(*args):
    pass


_AFTER_CLICK = [
    (
        lambda label: cycle_button(values=["a", label], on_change=_any_callback),
        r"cycle_button: the label for values\[1\]",
    ),
    (
        lambda label: cycle_button(values=["a", "b"], labels=["a", label], on_change=_any_callback),
        r"cycle_button: the label for values\[1\]",
    ),
    (
        lambda label: toggle_button(active=True, on_toggle=_any_callback, labels=("on", label)),
        r"toggle_button: labels\[1\]",
    ),
    (
        lambda label: toggle_section(
            "t", active=False, on_toggle=_any_callback, labels=(label, "off")
        ),
        r"toggle_section: labels\[0\]",
    ),
    (
        lambda label: Collapsible(label="a", reveal=lambda: "x", expanded_label=label),
        r"Collapsible expanded_label",
    ),
]


class TestALabelShownAfterAClickIsChecked:
    """A label a control shows only once clicked reached Discord unchecked,
    so the click that showed it was refused and the control stopped answering."""

    @pytest.mark.parametrize("make, where", _AFTER_CLICK, ids=lambda case: "")
    def test_past_the_cap_is_refused_when_built(self, make, where):
        with pytest.raises(ValueError, match=rf"{where} is 81 characters, over Discord's 80"):
            make("x" * 81)

    @pytest.mark.parametrize("make, where", _AFTER_CLICK, ids=lambda case: "")
    def test_at_the_cap_is_built(self, make, where):
        make("x" * 80)


class TestACompositeOnAPatternDrawsThroughItsRedraw:
    """A region or collapsible a pattern draws through its own seam (a step builder,
    a page callable, ``build_extra_items()``) is drawn again by the pattern's
    ``redraw()``. Its click went through ``reload()`` instead: ``on_load()`` ran
    again on every click, and a ``refresh_cooldown_ms`` window turned the click
    into a bare acknowledgement with the section opening only at the window's end."""

    @staticmethod
    def _hosts():
        from cascadeui import FormLayoutView, PaginatedLayoutView, WizardLayoutView

        def section():
            return Collapsible(label="More", reveal=lambda: "revealed text")

        class Counting:
            refresh_cooldown_ms = 60000

            async def on_load(self):
                self.loads = getattr(self, "loads", 0) + 1
                await super().on_load()

        class Wizard(Counting, WizardLayoutView):
            def __init__(self, **kwargs):
                self.section = section()
                super().__init__(steps=[{"name": "a", "builder": self.step}], **kwargs)

            def step(self):
                self.drawn = getattr(self, "drawn", 0) + 1
                return [card(f"step {self.drawn}"), *self.section.render(self)]

        class Pages(Counting, PaginatedLayoutView):
            def __init__(self, **kwargs):
                self.section = section()
                super().__init__(pages=[self.page, "second"], **kwargs)

            def page(self):
                self.drawn = getattr(self, "drawn", 0) + 1
                return [card(f"page {self.drawn}"), *self.section.render(self)]

        class Form(Counting, FormLayoutView):
            def __init__(self, **kwargs):
                self.section = section()
                super().__init__(fields=[{"id": "n", "type": "text", "label": "Name"}], **kwargs)

            def build_extra_items(self):
                for item in self.section.render(self):
                    self.add_item(item)

        class Tabs(Counting, TabLayoutView):
            def __init__(self, **kwargs):
                self.section = section()
                super().__init__(tabs={"A": self.tab, "B": self.tab}, **kwargs)

            def tab(self):
                self.drawn = getattr(self, "drawn", 0) + 1
                return [card(f"tab {self.drawn}"), *self.section.render(self)]

        return [Wizard, Pages, Form, Tabs]

    @pytest.mark.parametrize("index", [0, 1, 2, 3], ids=["wizard", "paginator", "form", "tabs"])
    async def test_the_click_opens_the_section_in_one_request(self, index):
        from cascadeui.testing import click, stub_interaction

        host = self._hosts()[index](
            interaction=stub_interaction(type=discord.InteractionType.application_command)
        )
        await host.send()
        (
            await host.set_form_error("warm")
            if hasattr(host, "set_form_error")
            else await host.redraw()
        )
        # An edit landed, so the cooldown window is open.
        assert host.message.edits
        loads = host.loads

        clicked = await click(host, "More")

        assert host.section.expanded is True
        assert (len(clicked.edits), clicked.deferred) == (1, False)
        assert any(
            isinstance(item, TextDisplay) and item.content == "revealed text"
            for item in host.walk_children()
        )
        assert host.loads == loads
