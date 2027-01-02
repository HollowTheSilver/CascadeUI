"""Tests for auto_continue_button: button arming, emoji validation, and
session-limit replace behavior on ephemeral views.

Covers:
- Default continue_button_emoji is a valid Discord button emoji
- _arm_continue_button retries without the emoji if Discord rejects it (50035)
- Replace-policy session limiting deletes old ephemeral messages instead of
  freezing them
"""

import asyncio
import contextlib
import datetime
import importlib
import logging
import sys
import time
import warnings
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord
import pytest
from discord.ui import ActionRow, Button, TextDisplay
from helpers import RenderableLayoutView, arm, forget_screen
from helpers import make_interaction as _make_interaction
from helpers import refresh_timers, refused_by_closed_session, until, wait_for_timer

from cascadeui import InstanceLimitError, RenderOutcome
from cascadeui.components.base import StatefulButton
from cascadeui.state.actions import ActionCreators
from cascadeui.state.singleton import get_store
from cascadeui.testing import stub_client
from cascadeui.views.layout import StatefulLayoutView
from cascadeui.views.view import StatefulView

# // ========================================( Default Emoji Validity )======================================== // #


class TestDefaultRefreshEmoji:
    """Default continue_button_emoji is a valid Unicode emoji accepted by Discord."""

    def test_default_emoji_is_in_emoji_range(self):
        """The default continue_button_emoji must be a Unicode emoji code
        point (U+1F000+), not an arrow symbol like U+21BB which Discord
        rejects as an invalid button emoji with error 50035.
        """
        default = StatefulView.continue_button_emoji
        assert len(default) == 1, "Default emoji should be a single code point"
        code_point = ord(default)
        # Emoji live in the Supplementary Multilingual Plane (U+1F000+).
        # The U+2100-U+27FF symbol blocks contain glyphs that look like
        # emoji but are rejected by Discord without VS16.
        assert code_point >= 0x1F000, (
            f"Default emoji U+{code_point:04X} is outside the U+1F000+ "
            f"Unicode emoji range. Discord rejects symbols from the U+2100-"
            f"U+27FF blocks as invalid button emoji."
        )

    def test_default_emoji_matches_across_v1_and_v2(self):
        """V1 and V2 share the same default via _StatefulMixin."""
        assert StatefulView.continue_button_emoji == StatefulLayoutView.continue_button_emoji


# // ========================================( Arm Refresh Button )======================================== // #


def _make_emoji_error() -> discord.HTTPException:
    """Construct a 50035 HTTPException matching Discord's emoji rejection."""
    response = MagicMock(status=400, reason="Bad Request")
    err = discord.HTTPException(
        response,
        {
            "code": 50035,
            "message": "Invalid Form Body",
            "errors": {
                "components": {"0": {"components": {"0": {"emoji": {"name": {"_errors": []}}}}}}
            },
        },
    )
    err.code = 50035
    return err


async def _tab():
    return [TextDisplay("tab")]


class TestRefreshButtonHook:
    """build_continue_button() builds the Continue button. The private
    _build_refresh_button() the guide once taught warned through 3.14.x and is
    gone; the arming calls only the public name, so a class still defining the
    old one is refused rather than left with an override that never runs."""

    @staticmethod
    async def _armed_labels(view):
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        await view._arm_continue_button()
        # The armed panel keeps its content with the controls disabled, so the
        # button the person can press is the one enabled.
        return [c.label for c in view.walk_children() if isinstance(c, Button) and not c.disabled]

    async def test_an_override_under_the_old_name_is_armed_with_a_warning(self):
        with pytest.warns(DeprecationWarning, match=r"overrides build_refresh_button\(\)"):

            class _Old(StatefulLayoutView):
                auto_continue_button = True

                def build_refresh_button(self):
                    return StatefulButton(label="Old hook", callback=self._resume_on_continue)

        assert await self._armed_labels(_Old(interaction=_make_interaction())) == ["Old hook"]

    def test_a_failure_hook_under_the_old_name_is_called_through_the_new_one(self):
        with pytest.warns(DeprecationWarning, match=r"overrides on_reopen_failure\(\)"):

            class _Old(StatefulLayoutView):
                async def on_reopen_failure(self, interaction, error=None):
                    pass

        assert _Old.on_continue_failure is _Old.__dict__["on_reopen_failure"]

    async def test_the_removed_private_name_beside_the_deprecated_one_stays_a_helper(self):
        """A class defining ``_build_refresh_button`` beside ``build_refresh_button``
        kept the private one as its own helper in 4.0.0; renaming the public hook
        again must not turn that into a refusal."""
        with pytest.warns(DeprecationWarning):

            class _Both(StatefulLayoutView):
                auto_continue_button = True

                def build_refresh_button(self):
                    return StatefulButton(label="Public", callback=self._resume_on_continue)

                def _build_refresh_button(self):
                    return StatefulButton(label="Helper", callback=self._resume_on_continue)

        assert await self._armed_labels(_Both(interaction=_make_interaction())) == ["Public"]

    async def test_an_override_builds_the_armed_button(self):
        # The new name raises no DeprecationWarning, at definition or when armed.
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)

            class _View(StatefulLayoutView):
                auto_continue_button = True

                def build_continue_button(self):
                    button = super().build_continue_button()
                    button.label = "Keep going"
                    return button

            labels = await self._armed_labels(_View(interaction=_make_interaction()))

        assert labels == ["Keep going"]

    @pytest.mark.parametrize(
        "base_name", ["StatefulView", "StatefulLayoutView", "TabLayoutView", "PaginatedView"]
    )
    def test_a_subclass_that_overrides_neither_name_draws_no_warning(self, base_name):
        """The library's own definitions of the renamed methods are not overrides,
        whichever mixin holds them."""
        import cascadeui

        base = getattr(cascadeui, base_name)
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)

            class _Plain(base):
                pass

    def test_the_old_name_is_gone(self):
        assert not hasattr(StatefulLayoutView, "_build_refresh_button")

    @pytest.mark.parametrize("base_name", ["StatefulView", "StatefulLayoutView", "TabLayoutView"])
    def test_a_view_overriding_the_old_name_is_refused(self, base_name):
        import cascadeui

        base = getattr(cascadeui, base_name)
        with pytest.raises(
            TypeError,
            match=r"(?s)_Legacy defines _build_refresh_button\(\).*rename it build_continue",
        ):

            class _Legacy(base):
                auto_continue_button = True

                def _build_refresh_button(self):
                    return StatefulButton(label="Legacy", callback=self._resume_on_continue)

    def test_an_old_name_on_a_plain_mixin_is_refused_naming_the_mixin(self):
        class _ContinueMixin:
            def _build_refresh_button(self):
                return StatefulButton(label="Resume", callback=self._resume_on_continue)

        with pytest.raises(TypeError, match=r"_ContinueMixin defines _build_refresh_button"):

            class _View(_ContinueMixin, StatefulLayoutView):
                auto_continue_button = True

    async def test_a_class_defining_both_names_keeps_the_old_one_as_its_own(self):
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)

            class _Both(StatefulLayoutView):
                auto_continue_button = True

                def build_continue_button(self):
                    return StatefulButton(label="New", callback=self._resume_on_continue)

                def _build_refresh_button(self):
                    return StatefulButton(label="Old", callback=self._resume_on_continue)

        assert await self._armed_labels(_Both(interaction=_make_interaction())) == ["New"]

    async def test_an_override_that_raises_leaves_the_view_live_and_says_so(self, caplog):
        """The flag was set and the tree cleared before the button was built,
        so a raising override froze the panel and logged only at DEBUG."""

        class _View(StatefulLayoutView):
            auto_continue_button = True

            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("live"))

            def build_continue_button(self):
                raise KeyError("refresh_label")

        view = _View(interaction=_make_interaction())
        view.build_ui()
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            await view._arm_continue_button()

        assert view._continue_armed is False
        assert [c.content for c in view.children] == ["live"]
        record = next(r for r in caplog.records if "not armed" in r.getMessage())
        assert isinstance(record.exc_info[1], KeyError)

    @pytest.mark.parametrize("shape", ["row", "long_label"])
    async def test_a_button_that_cannot_be_placed_leaves_the_view_live(self, shape, caplog):
        """Only a raising override was caught before arming: a button Discord
        would refuse (a row where a button belongs, a label past 80
        characters) armed the view over an empty tree, logged at DEBUG."""

        class _View(StatefulLayoutView):
            auto_continue_button = True

            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("live"))
                self.add_item(ActionRow(StatefulButton(label="go", custom_id="go")))

            def build_continue_button(self):
                button = super().build_continue_button()
                if shape == "long_label":
                    # The attribute is refused when the class is defined, so a long
                    # label reaches the arming only from an override.
                    button.label = "x" * 89
                return ActionRow(button) if shape == "row" else button

        view = _View(interaction=_make_interaction())
        view.build_ui()
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            await view._arm_continue_button()

        assert view._continue_armed is False
        assert view.children[0].content == "live"
        # The arming disables the panel's controls before the swap; a refused
        # button gives them back enabled.
        assert view.children[1].children[0].disabled is False
        view._message.edit.assert_not_awaited()
        assert any("not armed" in r.getMessage() for r in caplog.records)

    def test_a_refresh_label_past_eighty_characters_is_refused_with_the_class(self):
        """It was found only at the arming, 810 seconds into the panel's life."""
        with pytest.raises(ValueError, match=r"continue_button_label is 89 characters"):
            type("_Long", (StatefulLayoutView,), {"continue_button_label": "x" * 89})

    async def test_an_async_override_builds_the_armed_button(self):
        class _View(StatefulLayoutView):
            auto_continue_button = True

            async def build_continue_button(self):
                button = super().build_continue_button()
                button.label = "Keep going"
                return button

        assert await self._armed_labels(_View(interaction=_make_interaction())) == ["Keep going"]

    def test_a_user_package_named_like_the_library_is_named_in_the_warning(self, tmp_path):
        """Frames were skipped by prefix, so a package called ``cascadeui_panels``
        read as library code and the warning named whatever imported it."""
        module = tmp_path / "cascadeui_panels.py"
        module.write_text(
            "\n".join(
                [
                    "from cascadeui import StatefulLayoutView",
                    "class Panel(StatefulLayoutView):",
                    "    def _freeze_components(self):",
                    "        return super()._freeze_components()",
                    "",
                ]
            )
        )
        sys.path.insert(0, str(tmp_path))
        try:
            with pytest.warns(DeprecationWarning) as caught:
                importlib.import_module("cascadeui_panels")
        finally:
            sys.path.remove(str(tmp_path))
            sys.modules.pop("cascadeui_panels", None)

        assert Path(caught[0].filename) == module


class TestArmRefreshButton:
    """Arming the ephemeral Continue button installs a working Continue."""

    async def test_arm_with_default_emoji_succeeds(self):
        """Arming with the default (valid) emoji should not raise and
        should leave the view with a single Continue button installed.
        """

        class _View(StatefulLayoutView):
            auto_continue_button = True

        view = _View(interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await view._arm_continue_button()

        assert view._continue_armed is True
        view._message.edit.assert_awaited_once()

    async def test_arm_ships_inside_an_active_cooldown_window(self):
        """The arming edit answers to the 900s token expiry, not to the
        library's own pacing.

        A view carrying ``refresh_cooldown_ms`` would otherwise queue its
        handoff behind the cooldown window, and a window longer than the
        90-second arming margin would strand it entirely.
        """

        class _View(StatefulLayoutView):
            auto_continue_button = True
            refresh_cooldown_ms = 120000  # longer than the 90s arming margin

        view = _View(interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        view._cooldown_not_before = time.monotonic() + 120

        await view._arm_continue_button()

        view._message.edit.assert_awaited_once()
        assert view._deferred_refresh_task is None

    async def test_deferred_refresh_does_not_rebuild_over_the_armed_tree(self):
        """An armed view is frozen on its Continue button.

        ``_handle_state_notification`` enforces that freeze, but
        ``_deferred_refresh`` calls ``on_state_changed`` directly and used to
        walk past it: the rebuild cleared the button, and the armed flag then
        dropped every notification that could put it back, leaving a dead
        panel at the token expiry.
        """
        rebuilds = []

        class _View(StatefulLayoutView):
            auto_continue_button = True

            def build_ui(self):
                rebuilds.append(1)
                self.clear_items()
                self.add_item(ActionRow(StatefulButton(label="Normal", custom_id="n")))

        view = _View(interaction=_make_interaction())
        view.build_ui()
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        await arm(view)
        forget_screen(view)  # as an arming edit that did not land leaves it
        armed_tree = list(view.children)
        rebuilds.clear()

        await view._deferred_refresh(0.01)

        assert rebuilds == []  # build_ui must not run
        assert list(view.children) == armed_tree
        view._message.edit.assert_awaited_once()

    @pytest.mark.parametrize("version", ["v1", "v2"])
    async def test_a_callers_render_keeps_the_continue_button(self, version):
        """A render from the caller's own code (a modal submitted late, a
        rebuild then refresh) replaced the Continue button with a panel that
        stops working when the token expires, and the armed view renders
        nothing after that could put the button back."""
        base = StatefulLayoutView if version == "v2" else StatefulView

        class _View(base):
            auto_continue_button = True

            def build_ui(self):
                self.clear_items()
                save = StatefulButton(label="Save", custom_id="save")
                self.add_item(ActionRow(save) if version == "v2" else save)

        view = _View(interaction=_make_interaction())
        view.build_ui()
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        await view._arm_continue_button()
        armed_tree = list(view.children)
        view._message.edit.reset_mock()

        view.build_ui()
        outcome = await view.refresh()

        assert outcome == RenderOutcome.SKIPPED
        assert list(view.children) == armed_tree
        view._message.edit.assert_not_awaited()

    @pytest.mark.parametrize("version", ["v1", "v2"])
    async def test_a_final_card_after_the_close_ships(self, version):
        """A closed view's controls are already gone, and its own final card
        was swapped for the Continue button and never sent."""
        base = StatefulLayoutView if version == "v2" else StatefulView

        class _View(base):
            auto_continue_button = True

        view = _View(interaction=_make_interaction())
        view.add_item(TextDisplay("panel") if version == "v2" else Button(label="x", custom_id="x"))
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        await arm(view)
        await view.exit()
        view._message.edit.reset_mock()
        card = discord.Embed(title="Session closed")
        if version == "v2":
            view.clear_items()
            view.add_item(TextDisplay("Session closed"))
            outcome = await view.refresh()
        else:
            outcome = await view.refresh(embed=card)

        assert outcome == RenderOutcome.RENDERED
        sent = view._message.edit.await_args.kwargs
        if version == "v2":
            assert [c.content for c in sent["view"].children] == ["Session closed"]
        else:
            assert sent["embed"] is card

    async def test_a_view_sent_again_is_not_armed(self):
        """A view armed on one message and sent again stayed armed, so every
        render of the new panel put the old message's Continue button back."""

        class _View(StatefulLayoutView):
            auto_continue_button = True
            count = 0

            async def on_load(self):
                self.build_ui()

            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay(f"count {self.count}"))
                self.add_item(
                    ActionRow(StatefulButton(label="+1", custom_id="inc", callback=self.inc))
                )

            async def inc(self, interaction):
                self.count += 1
                self.build_ui()
                await self.refresh()

        view = _View(interaction=_make_interaction())
        view.build_ui()
        view._message = MagicMock(id=1)
        view._message.edit = AsyncMock(return_value=view._message)
        view._message.delete = AsyncMock()
        await arm(view)
        view.interaction = _make_interaction()
        posted = await view.send()
        click = _make_interaction(message=MagicMock(id=posted.id))

        await view._scheduled_task(view.children[1].children[0], click)

        assert view._continue_armed is False
        assert view.children[0].content == "count 1"
        click.response.edit_message.assert_awaited_once()

    async def test_the_emoji_retry_drops_only_the_emoji(self):
        """The retry sends the button Discord refused without its emoji; it
        builds no second button."""

        class _View(StatefulLayoutView):
            auto_continue_button = True
            continue_button_emoji = "\N{CLOCKWISE RIGHTWARDS AND LEFTWARDS OPEN CIRCLE ARROWS}"
            builds = 0

            def build_continue_button(self):
                self.builds += 1
                return super().build_continue_button()

        view = _View()
        view.add_item(TextDisplay("panel"))
        view._message = MagicMock()
        sent = []

        async def edit(**kwargs):
            buttons = [i for i in kwargs["view"].walk_children() if isinstance(i, Button)]
            sent.append((list(kwargs["view"].children), [b.emoji for b in buttons]))
            if any(b.emoji for b in buttons):
                raise _make_emoji_error()
            return view._message

        view._message.edit = edit
        await view._arm_continue_button()

        children, emojis = sent[-1]
        assert view.builds == 1
        assert len(children) == 1 and isinstance(children[0], ActionRow)
        assert emojis == [None]

    async def test_a_render_after_a_failed_arming_ships_the_continue_button(self):
        """The arming edit never landed, and a caller's render that could
        have sent the button was turned into nothing."""

        class _View(StatefulLayoutView):
            auto_continue_button = True

            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("panel"))
                self.add_item(ActionRow(StatefulButton(label="go", custom_id="go")))

        view = _View(interaction=_make_interaction())
        view.build_ui()
        view._message = MagicMock()
        view._message.edit = AsyncMock(side_effect=[view._message, _http_error(503), view._message])
        await view.refresh()
        view._queue_deferred_refresh = lambda wait: None
        await view._arm_continue_button()

        view.build_ui()
        outcome = await view.refresh()

        assert outcome == RenderOutcome.RENDERED
        shipped = view._message.edit.await_args.kwargs["view"]
        labels = [b.label for row in shipped.children for b in getattr(row, "children", [])]
        assert labels == [view.continue_button_label]

    @pytest.mark.parametrize("version", ["v1", "v2"])
    async def test_the_arming_replaces_the_panel_with_the_continue_button(self, version):
        """The armed panel is the Continue button alone; the panel it replaced
        waits for a send of the view to put it back."""
        base = StatefulView if version == "v1" else StatefulLayoutView

        class _View(base):
            auto_continue_button = True

        view = _View(interaction=_make_interaction())
        go = StatefulButton(label="go", custom_id="go")
        if version == "v1":
            view.add_item(go)
        else:
            view.add_item(TextDisplay("panel"))
            view.add_item(ActionRow(go))
        panel = list(view.children)
        view._message = MagicMock()
        await arm(view)

        buttons = [b for b in view.walk_children() if isinstance(b, Button)]
        assert [b.label for b in buttons] == [view.continue_button_label]
        assert view._armed_from == panel

    async def test_the_arming_disables_the_controls_before_its_edit_lands(self):
        """A click arriving while the arming edit is on its way is dropped as a
        click on a disabled control, not run for a render the armed view drops."""

        class _View(StatefulLayoutView):
            auto_continue_button = True

        view = _View(interaction=_make_interaction())
        go = StatefulButton(label="go", custom_id="go")
        view.add_item(ActionRow(go))
        view._message = MagicMock()
        view.refresh = AsyncMock(return_value=RenderOutcome.DEFERRED)

        await view._arm_continue_button()

        assert view._continue_armed is True
        assert go.disabled is True

    async def test_a_view_sent_again_shows_its_own_panel(self):
        """The send posted the lone Continue button on a message whose token
        had just begun."""

        class _View(StatefulLayoutView):
            auto_continue_button = True

        view = _View(interaction=_make_interaction())
        go = StatefulButton(label="go", custom_id="go")
        view.add_item(TextDisplay("panel"))
        view.add_item(ActionRow(go))
        view._message = MagicMock(id=1)
        view._message.edit = AsyncMock(return_value=view._message)
        view._message.delete = AsyncMock()
        await arm(view)
        view.interaction = _make_interaction()
        await view.send()

        posted = view.interaction.response.send_message.await_args.kwargs["view"]
        buttons = [b for b in posted.walk_children() if isinstance(b, Button)]
        assert [(b.label, b.disabled) for b in buttons] == [("go", False)]
        assert view._continue_armed is False

    async def test_the_message_left_keeps_its_continue_button_frozen(self):
        """The message a re-send leaves showed the Continue button; it was frozen
        showing the panel the send had just put back for the new message."""

        class _View(StatefulLayoutView):
            auto_continue_button = True

        view = _View(interaction=_make_interaction())
        view.add_item(TextDisplay("panel"))
        view.add_item(ActionRow(StatefulButton(label="go", custom_id="go")))
        await view.send(ephemeral=True)
        left = view._message
        await arm(view)
        again = _make_interaction()
        posted = MagicMock(id=1234, channel=MagicMock(id=888))
        posted.edit = AsyncMock(return_value=posted)
        again.original_response = AsyncMock(return_value=posted)
        view.interaction = again
        left.edit.reset_mock()

        await view.send(ephemeral=True)

        await until(lambda: left.edit.await_count == 1)
        frozen = left.edit.await_args.kwargs["view"]
        buttons = [b for b in frozen.walk_children() if isinstance(b, Button)]
        assert [(b.label, b.disabled) for b in buttons] == [(view.continue_button_label, True)]
        assert not [t for t in frozen.walk_children() if isinstance(t, TextDisplay)]

    async def test_a_send_that_fails_leaves_the_panel_armed(self):
        """The message the view stays on still shows the armed panel."""

        class _View(StatefulLayoutView):
            auto_continue_button = True

        view = _View(interaction=_make_interaction())
        go = StatefulButton(label="go", custom_id="go")
        view.add_item(ActionRow(go))
        await view.send(ephemeral=True)
        await arm(view)
        armed = list(view.children)
        view.interaction = _make_interaction()
        view.interaction.response.send_message.side_effect = _http_error(500)

        with pytest.raises(discord.HTTPException):
            await view.send()

        assert view._continue_armed is True
        assert view.children == armed
        assert go.disabled is True

    async def test_arm_retries_without_emoji_on_50035(self):
        """If Discord rejects the button emoji with error 50035, the
        library should retry the arm once without the emoji and succeed.
        """

        class _View(StatefulLayoutView):
            auto_continue_button = True
            continue_button_emoji = "\u21bb"  # deliberately bad

        view = _View(interaction=_make_interaction())
        view._message = MagicMock()
        # Each edit passes the view itself, so the emoji each one carried is
        # read when it is sent. The first edit raises the emoji rejection.
        shipped = []

        async def edit(*args, **kwargs):
            buttons = [i for i in view.walk_children() if isinstance(i, discord.ui.Button)]
            shipped.append([str(b.emoji) if b.emoji else None for b in buttons])
            if len(shipped) == 1:
                raise _make_emoji_error()

        view._message.edit = AsyncMock(side_effect=edit)

        await view._arm_continue_button()

        assert view._message.edit.await_count == 2
        assert shipped == [["↻"], [None]]

    async def test_arm_does_not_retry_on_non_emoji_error(self):
        """A 50035 without 'emoji' in the message should NOT trigger the
        retry path; it logs and swallows instead.
        """

        class _View(StatefulLayoutView):
            auto_continue_button = True

        view = _View(interaction=_make_interaction())
        view._message = MagicMock()

        response = MagicMock(status=400, reason="Bad Request")
        other_err = discord.HTTPException(response, {"code": 50035, "message": "Invalid Form Body"})
        other_err.code = 50035
        view._message.edit = AsyncMock(side_effect=other_err)

        await view._arm_continue_button()

        # Only the initial attempt, no retry
        assert view._message.edit.await_count == 1

    async def test_arm_is_idempotent(self):
        """_continue_armed gate should prevent double-arming."""

        class _View(StatefulLayoutView):
            auto_continue_button = True

        view = _View(interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()

        await view._arm_continue_button()
        await view._arm_continue_button()

        # Second call should be a no-op
        view._message.edit.assert_awaited_once()


# // ========================================( Armed View Freeze )======================================== // #


class TestArmedViewFreeze:
    """An armed ephemeral view ignores subsequent state notifications.

    Once ``_arm_continue_button`` swaps the view's children for the
    Continue button, any state-driven rebuild would clobber it -- leaving
    the user with no recovery path once the interaction token expires.
    The notification handler short-circuits to keep the button visible
    inside the 90-second pre-warning window.
    """

    async def test_armed_view_drops_state_notifications(self):
        """After arming, _handle_state_notification must skip on_state_changed."""

        class _View(StatefulLayoutView):
            auto_continue_button = True

        view = _View(interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        view.on_state_changed = AsyncMock()

        view._continue_armed = True

        await view._handle_state_notification({}, {"type": "DEMO_ACTION"})

        view.on_state_changed.assert_not_awaited()

    async def test_a_tree_whose_items_call_everything_equal_keeps_the_button(self):
        """The guard compared the trees with ``==``, so an item whose ``__eq__``
        always answers True passed for the Continue button and replaced it."""

        class Loose(TextDisplay):
            def __eq__(self, other):
                return True

            __hash__ = object.__hash__

        class _View(StatefulLayoutView):
            auto_continue_button = True

        view = _View(interaction=_make_interaction())
        view.add_item(TextDisplay("panel"))
        await view.send(ephemeral=True)
        await arm(view)
        armed = list(view._armed_children)

        forget_screen(view)
        view.clear_items()
        view.add_item(Loose("the caller's own tree"))
        await view.refresh()

        shipped = view._message.edit.await_args.kwargs["view"].children
        assert len(shipped) == len(armed) and all(a is b for a, b in zip(shipped, armed))

    async def test_unarmed_view_still_runs_on_state_changed(self):
        """The guard must only fire when armed; normal flow is preserved."""

        class _View(StatefulLayoutView):
            auto_continue_button = True

        view = _View(interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        view.on_state_changed = AsyncMock()

        await view._handle_state_notification({}, {"type": "DEMO_ACTION"})

        view.on_state_changed.assert_awaited_once()


# // ========================================( Replace-Path replace_policy )======================================== // #


class TestReplacePolicyExitBehavior:
    """replace_policy controls whether instance replacement deletes or disables the old message."""

    def test_default_is_delete(self):
        """replace_policy should default to "delete" on StatefulView so
        the replace path cleanly supplants the old message.
        """
        assert StatefulView.replace_policy == "delete"
        assert StatefulLayoutView.replace_policy == "delete"

    async def test_replace_deletes_by_default(self):
        """Under replace policy with default replace_policy="delete",
        exiting the old view should pass delete_message=True.
        """

        class _View(StatefulView):
            instance_limit = 1
            instance_scope = "user_guild"

        view1 = _View(interaction=_make_interaction())
        from cascadeui.state.singleton import get_store

        get_store()._register_view(view1)

        view2 = _View(interaction=_make_interaction())
        with patch.object(view1, "exit", new_callable=AsyncMock) as mock_exit:
            await view2._enforce_instance_limit()
            mock_exit.assert_awaited_once_with(delete_message=True)

    async def test_replace_disables_when_opted_in(self):
        """Views that opt into the frozen pattern via replace_policy="disable"
        should see the old view exited with delete_message=False, leaving
        the frozen message visible in channel history.
        """

        class _View(StatefulView):
            instance_limit = 1
            instance_scope = "user_guild"
            replace_policy = "disable"

        view1 = _View(interaction=_make_interaction())
        from cascadeui.state.singleton import get_store

        get_store()._register_view(view1)

        view2 = _View(interaction=_make_interaction())
        with patch.object(view1, "exit", new_callable=AsyncMock) as mock_exit:
            await view2._enforce_instance_limit()
            mock_exit.assert_awaited_once_with(delete_message=False)


# // ========================================( Bare exit() exit_policy )======================================== // #


class TestExitPolicy:
    """exit_policy controls whether bare exit() freezes or deletes the message."""

    def test_default_is_disable(self):
        """exit_policy should default to "disable" on StatefulView so
        bare exit() calls preserve the historical safe-by-default
        freeze behavior.
        """
        assert StatefulView.exit_policy == "disable"
        assert StatefulLayoutView.exit_policy == "disable"

    async def test_bare_exit_freezes_by_default(self):
        """Bare exit() with default exit_policy="disable" should
        resolve delete_message to False, preserving the message.
        """

        class _View(StatefulView):
            pass

        view = _View(interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        view._message.delete = AsyncMock()

        await view.exit()

        view._message.delete.assert_not_awaited()
        view._message.edit.assert_awaited()

    async def test_bare_exit_deletes_when_opted_in(self):
        """Views that opt into exit_policy="delete" should have
        bare exit() calls remove the message.
        """

        class _View(StatefulView):
            exit_policy = "delete"

        view = _View(interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        view._message.delete = AsyncMock()

        await view.exit()

        view._message.delete.assert_awaited_once()

    def test_instance_limit_error_default_message_singular(self):
        """default_message should use singular phrasing when limit == 1."""
        err = InstanceLimitError("MyView", 1)
        assert "already have one" in err.default_message
        assert "MyView" not in err.default_message  # No internal class names

    def test_instance_limit_error_default_message_plural(self):
        """default_message should use plural phrasing when limit > 1."""
        err = InstanceLimitError("MyView", 3)
        assert "3" in err.default_message
        assert "MyView" not in err.default_message

    @pytest.mark.parametrize(
        "kwargs, singular, plural",
        [
            ({"scope": "guild"}, "already open in this server", "This server can only have 3"),
            ({"scope": "global"}, "One of these is already open.", "Only 3 of these"),
            ({"blocked_user_id": 7}, "already taking part", "only take part in 3"),
            ({"scope": "user_guild"}, "already have one", "only have 3"),
        ],
    )
    def test_default_message_is_worded_for_who_the_limit_counts(self, kwargs, singular, plural):
        assert singular in InstanceLimitError("MyView", 1, **kwargs).default_message
        assert plural in InstanceLimitError("MyView", 3, **kwargs).default_message

    def test_the_error_names_the_instance_limit(self):
        assert str(InstanceLimitError("Board", 2)) == "Instance limit (2) reached for Board."

    async def test_explicit_argument_overrides_policy(self):
        """An explicit delete_message argument to exit() must override
        whatever exit_policy says.
        """

        class _View(StatefulView):
            exit_policy = "delete"  # would delete by default

        view = _View(interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        view._message.delete = AsyncMock()

        # Explicit False must override the "delete" policy
        await view.exit(delete_message=False)

        view._message.delete.assert_not_awaited()
        view._message.edit.assert_awaited()

    async def test_exit_swallows_not_found(self, caplog):
        """404 on the cleanup call is expected lifecycle (dismissed
        ephemeral, admin delete, channel delete). exit() must swallow
        silently -- no ERROR log, no raised exception.
        """
        import logging

        class _View(StatefulView):
            exit_policy = "delete"

        view = _View(interaction=_make_interaction())
        view._message = MagicMock()
        response = MagicMock(status=404, reason="Not Found")
        view._message.delete = AsyncMock(side_effect=discord.NotFound(response, "Unknown Message"))

        with caplog.at_level(logging.ERROR, logger="cascadeui.views._closing"):
            await view.exit()

        assert not any(
            "Error cleaning up the message" in record.message for record in caplog.records
        )

    async def test_exit_debug_logs_ephemeral_token_expired(self, caplog):
        """401 on ephemeral cleanup is the webhook-token cliff -- expected
        lifecycle past the 15-minute wall. exit() demotes to DEBUG and
        never fires an ERROR log for this case.
        """
        import logging

        class _View(StatefulView):
            pass

        view = _View(interaction=_make_interaction())
        view._message = MagicMock()
        view._ephemeral = True
        response = MagicMock(status=401, reason="Unauthorized")
        view._message.edit = AsyncMock(
            side_effect=discord.HTTPException(response, "Invalid Webhook Token")
        )

        with caplog.at_level(logging.DEBUG, logger="cascadeui.views._closing"):
            await view.exit()

        error_records = [
            r for r in caplog.records if r.levelname == "ERROR" and r.name.startswith("cascadeui")
        ]
        debug_records = [r for r in caplog.records if r.levelname == "DEBUG"]
        assert not error_records
        assert any("webhook token expired" in r.message for r in debug_records)

    async def test_exit_error_logs_unexpected_http_error(self, caplog):
        """A genuine HTTP error (not 404, not ephemeral 401) must still
        land in the ERROR log so operators notice real problems.
        """
        import logging

        class _View(StatefulView):
            exit_policy = "delete"

        view = _View(interaction=_make_interaction())
        view._message = MagicMock()
        response = MagicMock(status=500, reason="Internal Server Error")
        view._message.delete = AsyncMock(
            side_effect=discord.HTTPException(response, "Server error")
        )

        with caplog.at_level(logging.ERROR, logger="cascadeui.views._closing"):
            await view.exit()

        assert any(
            "Error cleaning up the message" in r.message
            for r in caplog.records
            if r.levelname == "ERROR"
        )


# // ========================================( exit_policy Through Helpers )======================================== // #


class TestExitPolicyThroughHelpers:
    """The exit controls the library ships honor exit_policy.

    make_exit_button / add_exit_button / make_nav_row forward
    ``delete_message=None`` so the class attribute stays reachable. A
    concrete default here would occupy the explicit-argument tier and
    silently strand the policy.
    """

    @staticmethod
    def _armed(view):
        """Attach a mock message whose edit/delete calls are observable."""
        view._message = MagicMock()
        view._message.delete = AsyncMock()
        view._message.edit = AsyncMock()
        return view._message

    async def test_v2_add_exit_button_deletes_under_delete_policy(self):
        class _View(StatefulLayoutView):
            exit_policy = "delete"

        view = _View(interaction=_make_interaction())
        button = view.add_exit_button()
        message = self._armed(view)

        await button.callback(_make_interaction())

        assert message.delete.await_count == 1
        assert message.edit.await_count == 0

    async def test_v2_add_exit_button_freezes_under_disable_policy(self):
        class _View(StatefulLayoutView):
            exit_policy = "disable"

        view = _View(interaction=_make_interaction())
        button = view.add_exit_button()
        message = self._armed(view)

        await button.callback(_make_interaction())

        assert message.delete.await_count == 0
        assert message.edit.await_count == 1

    async def test_v1_add_exit_button_deletes_under_delete_policy(self):
        class _View(StatefulView):
            exit_policy = "delete"

        view = _View(interaction=_make_interaction())
        button = view.add_exit_button()
        message = self._armed(view)

        await button.callback(_make_interaction())

        assert message.delete.await_count == 1

    async def test_make_exit_button_deletes_under_delete_policy(self):
        class _View(StatefulLayoutView):
            exit_policy = "delete"

        view = _View(interaction=_make_interaction())
        button = view.make_exit_button()
        view.add_item(ActionRow(button))
        message = self._armed(view)

        await button.callback(_make_interaction())

        assert message.delete.await_count == 1

    async def test_make_nav_row_exit_deletes_under_delete_policy(self):
        class _View(StatefulLayoutView):
            exit_policy = "delete"

        view = _View(interaction=_make_interaction())
        row = view.make_nav_row(back=False)
        view.add_item(row)
        message = self._armed(view)

        await row.children[0].callback(_make_interaction())

        assert message.delete.await_count == 1

    async def test_explicit_true_overrides_disable_policy(self):
        """The explicit argument is the winning tier in both directions."""

        class _View(StatefulLayoutView):
            exit_policy = "disable"

        view = _View(interaction=_make_interaction())
        button = view.add_exit_button(delete_message=True)
        message = self._armed(view)

        await button.callback(_make_interaction())

        assert message.delete.await_count == 1

    async def test_explicit_false_overrides_delete_policy(self):
        class _View(StatefulLayoutView):
            exit_policy = "delete"

        view = _View(interaction=_make_interaction())
        button = view.add_exit_button(delete_message=False)
        message = self._armed(view)

        await button.callback(_make_interaction())

        assert message.delete.await_count == 0
        assert message.edit.await_count == 1

    async def test_on_timeout_freezes_regardless_of_delete_policy(self):
        """An expiry is not a close gesture, so exit_policy does not apply."""

        class _View(StatefulLayoutView):
            exit_policy = "delete"

        view = _View(interaction=_make_interaction())
        view.add_exit_button()
        message = self._armed(view)

        await view.on_timeout()

        assert message.delete.await_count == 0
        assert message.edit.await_count == 1


# // ========================================( on_instance_limit Hook )======================================== // #


class TestOnInstanceLimit:
    """on_instance_limit hook sends ephemeral rejection with default or custom messages."""

    async def test_default_sends_ephemeral_with_default_message(self):
        """The default on_instance_limit should send error.default_message
        as an ephemeral on the originating interaction when no
        instance_limit_message is set.
        """

        class _View(StatefulView):
            instance_limit = 1
            instance_scope = "user_guild"
            instance_policy = "reject"

        view1 = _View(interaction=_make_interaction())
        await view1.send()

        interaction2 = _make_interaction()
        view2 = _View(interaction=interaction2)
        result = await view2.send()

        assert result is None
        # Default message used (no class-level override)
        interaction2.response.send_message.assert_called_once()
        sent_msg = interaction2.response.send_message.call_args[0][0]
        assert "already have one" in sent_msg

    async def test_custom_message_takes_precedence(self):
        """A non-empty instance_limit_message should be sent instead
        of the default.
        """

        class _View(StatefulView):
            instance_limit = 1
            instance_scope = "user_guild"
            instance_policy = "reject"
            instance_limit_message = "Whoa there, partner."

        view1 = _View(interaction=_make_interaction())
        await view1.send()

        interaction2 = _make_interaction()
        view2 = _View(interaction=interaction2)
        await view2.send()

        interaction2.response.send_message.assert_called_once_with(
            "Whoa there, partner.", ephemeral=True
        )

    async def test_falsy_message_falls_back_to_default(self):
        """An empty string for instance_limit_message should fall back
        to error.default_message via the ``or`` chain.
        """

        class _View(StatefulView):
            instance_limit = 1
            instance_scope = "user_guild"
            instance_policy = "reject"
            instance_limit_message = ""

        view1 = _View(interaction=_make_interaction())
        await view1.send()

        interaction2 = _make_interaction()
        view2 = _View(interaction=interaction2)
        await view2.send()

        sent_msg = interaction2.response.send_message.call_args[0][0]
        assert "already have one" in sent_msg

    async def test_override_method_is_called(self):
        """A subclass that overrides on_instance_limit should have its
        override invoked instead of the default behavior.
        """
        captured: list = []

        class _View(StatefulView):
            instance_limit = 1
            instance_scope = "user_guild"
            instance_policy = "reject"

            async def on_instance_limit(self, error):
                captured.append((error.view_type, error.limit))

        view1 = _View(interaction=_make_interaction())
        await view1.send()

        view2 = _View(interaction=_make_interaction())
        result = await view2.send()

        assert result is None
        assert len(captured) == 1
        assert captured[0][1] == 1

    async def test_followup_used_when_response_done(self):
        """If interaction.response.is_done() returns True, the handler
        should fall back to followup.send.
        """

        class _View(StatefulView):
            instance_limit = 1
            instance_scope = "user_guild"
            instance_policy = "reject"

        view1 = _View(interaction=_make_interaction())
        await view1.send()

        interaction2 = _make_interaction()
        interaction2.response.is_done = MagicMock(return_value=True)
        view2 = _View(interaction=interaction2)
        await view2.send()

        interaction2.followup.send.assert_called_once()
        interaction2.response.send_message.assert_not_called()

    @staticmethod
    def _board(limit=1, message=None):
        class _Board(StatefulView):
            instance_limit = limit
            instance_scope = "user"
            instance_policy = "reject"
            auto_register_participants = True
            instance_limit_message = message

            def __init__(self, *args, players=(), **kwargs):
                super().__init__(*args, **kwargs)
                self.allowed_users = set(players)

        return _Board

    async def test_a_listed_player_refused_on_the_senders_interaction_is_named(self):
        """A send registering the players it lists answers its sender: the
        refused player is named, with mentions off, and the sender is not
        told they are the one taking part."""
        board = self._board()
        await board(interaction=_make_interaction(user_id=2001), players={2001, 2002}).send()

        sender = _make_interaction(user_id=2003)
        result = await board(interaction=sender, players={2003, 2002}).send()

        assert result is None
        sender.response.send_message.assert_called_once()
        call = sender.response.send_message.call_args
        assert call.args == ("<@2002> is already taking part in one of these.",)
        mentions = call.kwargs["allowed_mentions"]
        assert (mentions.everyone, mentions.users, mentions.roles) == (False, False, False)

    async def test_a_named_player_reads_the_limit_when_it_is_above_one(self):
        board = self._board(limit=2)
        for owner in (2001, 2004):
            await board(interaction=_make_interaction(user_id=owner), players={owner, 2002}).send()

        sender = _make_interaction(user_id=2003)
        await board(interaction=sender, players={2003, 2002}).send()

        assert sender.response.send_message.call_args.args == (
            "<@2002> can only take part in 2 of these at once.",
        )

    async def test_a_player_refused_on_their_own_click_is_addressed(self):
        board = self._board()
        await board(interaction=_make_interaction(user_id=2001), players={2001, 2002}).send()
        host = board(interaction=_make_interaction(user_id=2003))
        await host.send()

        joiner = _make_interaction(user_id=2002)
        assert await host.register_participant(2002, interaction=joiner) is False

        joiner.response.send_message.assert_called_once_with(
            "You're already taking part in one of these.", ephemeral=True
        )

    async def test_the_bots_own_message_is_sent_as_written(self):
        board = self._board(message="Someone here is busy.")
        await board(interaction=_make_interaction(user_id=2001), players={2001, 2002}).send()

        sender = _make_interaction(user_id=2003)
        await board(interaction=sender, players={2003, 2002}).send()

        sender.response.send_message.assert_called_once_with(
            "Someone here is busy.", ephemeral=True
        )

    async def test_a_command_ctx_names_the_player_to_its_author(self):
        board = self._board()
        await board(interaction=_make_interaction(user_id=2001), players={2001, 2002}).send()

        ctx = MagicMock()
        ctx.author.id = 2003
        ctx.guild.id = 200
        ctx.interaction = None
        ctx.send = AsyncMock()
        await board(context=ctx, players={2003, 2002}).send()

        ctx.send.assert_called_once()
        call = ctx.send.call_args
        assert call.args == ("<@2002> is already taking part in one of these.",)
        assert call.kwargs["allowed_mentions"].users is False


# // ========================================( Attached Views )======================================== // #


class TestAttachChildBookkeeping:
    """``attach_child()`` records the parent on the child, and the parent's
    cascade closes its attached views and clears that record.
    """

    def test_attach_child_sets_back_pointer(self):
        """attach_child should record a back-pointer on the child so it
        can find its parent later.
        """
        parent = StatefulLayoutView(interaction=_make_interaction())
        child = StatefulLayoutView(interaction=_make_interaction())

        parent.attach_child(child)

        assert child in parent._attached_children
        assert child._attached_to is parent

    def test_attach_child_is_idempotent(self):
        """Tracking the same child twice should not duplicate or rebind."""
        parent = StatefulLayoutView(interaction=_make_interaction())
        child = StatefulLayoutView(interaction=_make_interaction())

        parent.attach_child(child)
        parent.attach_child(child)

        assert parent._attached_children.count(child) == 1
        assert child._attached_to is parent

    async def test_children_their_class_calls_equal_are_each_attached_and_closed(self):
        """attach_child and the cascade compared children with ``==``, so a
        view class whose ``__eq__`` compares by value took a second child for
        the first: it was never attached and outlived its parent."""

        class _Card(StatefulLayoutView):
            def __eq__(self, other):
                return isinstance(other, _Card) and other.user_id == self.user_id

            __hash__ = object.__hash__

        parent = StatefulLayoutView(interaction=_make_interaction())
        first = _Card(interaction=_make_interaction())
        second = _Card(interaction=_make_interaction())
        assert first == second
        for child in (first, second):
            child._message = MagicMock()
            child._message.delete = AsyncMock()
            parent.attach_child(child)

        assert [id(c) for c in parent._attached_children] == [id(first), id(second)]
        await parent._cleanup_attached_children()
        assert first.is_finished() and second.is_finished()
        assert first._attached_to is None and second._attached_to is None

    async def test_cleanup_attached_children_clears_back_pointer(self):
        """After cleanup, surviving children should have no dangling
        back-pointer to the (now-finished) parent.
        """
        parent = StatefulLayoutView(interaction=_make_interaction())
        child = StatefulLayoutView(interaction=_make_interaction())
        child._message = MagicMock()
        child._message.delete = AsyncMock()

        parent.attach_child(child)
        await parent._cleanup_attached_children()

        assert parent._attached_children == []
        assert child._attached_to is None

    async def test_cleanup_attached_children_skips_already_finished(self):
        """Finished children should be silently dropped, not re-exited."""
        parent = StatefulLayoutView(interaction=_make_interaction())
        child = StatefulLayoutView(interaction=_make_interaction())

        parent.attach_child(child)
        child.stop()  # mark finished

        with patch.object(child, "exit", new=AsyncMock()) as mock_exit:
            await parent._cleanup_attached_children()
            mock_exit.assert_not_awaited()

        assert parent._attached_children == []


# // ========================================( Continue )======================================== // #


def _continue_button(view):
    """The Continue button on an armed view."""
    return next(
        item
        for item in view.walk_children()
        if isinstance(item, Button) and item.label == view.continue_button_label
    )


def _texts(view):
    return [item.content for item in view.walk_children() if isinstance(item, TextDisplay)]


async def _armed(cls):
    """Send ``cls`` privately for user 1, then arm its Continue button."""
    view = cls(interaction=_make_interaction(user_id=1))
    await view.send(ephemeral=True)
    await arm(view)
    return view


class TestContinueResumesThePanel:
    """The Continue button resumes the same view on the message it is on.

    The click's own token reaches the message for fifteen minutes more, so
    the panel comes back in place: no second message, no second view, and
    nothing of the view's to carry anywhere.
    """

    async def test_the_continue_resumes_the_same_view_on_its_message(self):
        loads = []

        class _View(RenderableLayoutView):
            auto_continue_button = True

            async def on_load(self):
                loads.append(1)

        view = await _armed(_View)
        message = view._message
        loads.clear()
        click = _make_interaction(user_id=1, message=message)

        try:
            await view._scheduled_task(_continue_button(view), click)

            assert view.current_view is view
            assert not view.is_finished()
            assert view._continue_armed is False
            assert view._message is message
            assert loads == [1]
            click.response.edit_message.assert_awaited_once()
            assert click.response.edit_message.await_args.kwargs["view"] is view
            click.response.send_message.assert_not_awaited()
            assert _texts(view) == ["test content"]
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_change_made_while_armed_shows_once_resumed(self):
        class _View(StatefulLayoutView):
            auto_continue_button = True
            label = "before"

            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay(self.label))

        view = await _armed(_View)
        view.label = "after"
        click = _make_interaction(user_id=1, message=view._message)
        shown = []
        answered = click.response.edit_message.side_effect

        def record(*args, **kwargs):
            shown.append(_texts(kwargs["view"]))
            answered(*args, **kwargs)

        click.response.edit_message.side_effect = record

        try:
            await view._scheduled_task(_continue_button(view), click)

            assert shown == [["after"]]
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_failing_load_keeps_the_continue_button_and_says_so(self, caplog):
        failures = []

        class _View(RenderableLayoutView):
            auto_continue_button = True
            broken = False

            async def on_load(self):
                if self.broken:
                    raise RuntimeError("database down")

            async def on_continue_failure(self, interaction, error=None):
                failures.append(error)
                await super().on_continue_failure(interaction, error)

        view = await _armed(_View)
        view.broken = True
        armed = [id(item) for item in view.children]
        click = _make_interaction(user_id=1, message=view._message)

        try:
            with caplog.at_level(logging.ERROR, logger="cascadeui"):
                await view._scheduled_task(_continue_button(view), click)

            assert view._continue_armed is True
            assert [id(item) for item in view.children] == armed
            assert [str(error) for error in failures] == ["database down"]
            click.response.edit_message.assert_not_awaited()
            click.response.send_message.assert_awaited_once()
            reply = click.response.send_message.await_args
            assert view.continue_failure_message in str(reply)
            assert reply.kwargs.get("ephemeral") is True
            assert "could not resume its panel" in caplog.text
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_failing_on_continue_failure_is_answered_by_on_error(self):
        """The hook tells the person the panel did not come back; when it broke too, nothing did."""

        class _View(RenderableLayoutView):
            auto_continue_button = True
            broken = False

            async def on_load(self):
                if self.broken:
                    raise RuntimeError("database down")

            async def on_continue_failure(self, interaction, error=None):
                raise ValueError("no such translation")

        view = await _armed(_View)
        view.broken = True
        click = _make_interaction(user_id=1, message=view._message)

        try:
            await view._scheduled_task(_continue_button(view), click)

            assert view._continue_armed is True
            reply = click.response.send_message.await_args
            assert reply.kwargs["embed"].description == view.error_message
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_render_discord_refuses_keeps_the_continue_button_and_says_so(self):
        """The person is told, where the old Continue logged and left them
        pressing a button that did nothing."""

        class _View(RenderableLayoutView):
            auto_continue_button = True

        view = await _armed(_View)
        click = _make_interaction(user_id=1, message=view._message)
        click.response.edit_message = AsyncMock(
            side_effect=discord.HTTPException(
                MagicMock(status=400), {"code": 50035, "message": "Invalid Form Body"}
            )
        )

        try:
            await view._scheduled_task(_continue_button(view), click)

            assert view._continue_armed is True
            click.response.send_message.assert_awaited_once()
            assert view.continue_failure_message in str(click.response.send_message.await_args)
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_resume_no_token_reaches_keeps_the_continue_button_and_says_so(self, caplog):
        """The click's own answer failed and the send's token has expired, so
        nothing put the panel back on screen."""

        class _View(RenderableLayoutView):
            auto_continue_button = True

        view = await _armed(_View)
        view._message.edit = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(status=401), "Invalid Webhook Token")
        )
        click = _make_interaction(user_id=1, message=view._message)
        click.response.edit_message = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(status=500), "Internal Server Error")
        )

        try:
            with caplog.at_level(logging.WARNING, logger="cascadeui"):
                await view._scheduled_task(_continue_button(view), click)

            assert view._continue_armed is True
            assert "no interaction token still edits its message" in caplog.text
            click.response.send_message.assert_awaited_once()
            assert view.continue_failure_message in str(click.response.send_message.await_args)
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_continue_built_from_a_plain_button_answers_the_click(self):
        """A plain button binds no interaction for the render; the resume binds
        it itself, so the click's own answer carries the panel."""

        class _View(RenderableLayoutView):
            auto_continue_button = True

            def build_continue_button(self):
                button = discord.ui.Button(label=self.continue_button_label)
                button.callback = self._resume_on_continue
                return button

        view = await _armed(_View)
        click = _make_interaction(user_id=1, message=view._message)
        view._message.edit.reset_mock()

        try:
            await view._scheduled_task(_continue_button(view), click)

            assert view._continue_armed is False
            click.response.edit_message.assert_awaited_once()
            view._message.edit.assert_not_awaited()
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_two_presses_resume_the_panel_once(self):
        loads = []

        class _View(RenderableLayoutView):
            auto_continue_button = True

            async def on_load(self):
                loads.append(1)

        view = await _armed(_View)
        loads.clear()
        first = _make_interaction(user_id=1, message=view._message)
        second = _make_interaction(user_id=1, message=view._message)

        try:
            await asyncio.gather(view._resume_on_continue(first), view._resume_on_continue(second))

            # The second press finds the panel resumed: it runs no second resume.
            assert loads == [1]
            assert view._continue_armed is False
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_the_continue_click_becomes_the_messages_token(self):
        class _View(RenderableLayoutView):
            auto_continue_button = True

        view = await _armed(_View)
        # The send's token, nearly spent by the time the person presses.
        view._token_expires = time.monotonic() + 30
        click = _make_interaction(user_id=1, message=view._message)

        try:
            await view._scheduled_task(_continue_button(view), click)

            assert view._handle is click
            assert view._ephemeral_arm_deadline == (
                view._token_expires - view.continue_warning_seconds
            )
            assert view._ephemeral_arm_deadline > time.monotonic() + 800
            assert len(refresh_timers(view)) == 1
        finally:
            view.task_manager.cancel_tasks(view.id)


class TestBuildReopenViewIsRefused:
    """The Continue's rebuild hook is gone: the Continue resumes the view itself."""

    def test_a_class_defining_build_reopen_view_is_refused(self):
        with pytest.raises(
            TypeError, match=r"defines build_reopen_view\(\), which the library"
        ) as info:

            class _Old(StatefulLayoutView):
                def build_reopen_view(self, interaction):
                    return None

        assert "on_load()" in str(info.value)
        assert "exit()" in str(info.value)

    def test_a_mixin_defining_it_is_refused_too(self):
        class _Rebuilds:
            def build_reopen_view(self, interaction):
                return None

        with pytest.raises(TypeError, match=r"_Rebuilds defines build_reopen_view\(\)"):

            class _Old(_Rebuilds, StatefulLayoutView):
                pass

    def test_a_class_without_it_is_defined_as_before(self):
        class _Plain(StatefulLayoutView):
            pass

        assert not hasattr(_Plain, "build_reopen_view")


# // ========================================( Token Handle )======================================== // #


class _Clicked(StatefulLayoutView):
    """A panel with one button whose callback answers nothing."""

    label = "one"

    def build_ui(self):
        self.clear_items()
        self.add_item(
            ActionRow(StatefulButton(label=self.label, custom_id="go", callback=self._go))
        )

    async def _go(self, interaction):
        pass


async def _sent(cls=_Clicked, *, ephemeral=True):
    view = cls(interaction=_make_interaction(user_id=1))
    await view.send(ephemeral=ephemeral)
    return view


def _go_button(view):
    return next(i for i in view.walk_children() if isinstance(i, Button) and i.custom_id == "go")


class TestTheNewestClickReachesTheMessage:
    """An ephemeral message is reached only through an interaction token.

    A click answered as an update makes the clicked message that click's
    original response, so its token edits and deletes the message for
    fifteen minutes from the click. The view uses the newest such token.
    """

    async def test_a_click_answered_with_an_update_edits_the_message_afterwards(self):
        view = await _sent()
        message = view._message
        click = _make_interaction(user_id=1, message=message)
        await view._scheduled_task(_go_button(view), click)
        assert view._handle is click
        message.edit.reset_mock()

        view.label = "two"
        view.build_ui()
        try:
            assert await view.refresh() is RenderOutcome.RENDERED

            click.edit_original_response.assert_awaited_once()
            assert click.edit_original_response.await_args.kwargs["view"] is view
            message.edit.assert_not_awaited()
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_click_answered_with_a_reply_is_not_used(self):
        class _Replying(_Clicked):
            async def _go(self, interaction):
                await self.respond(interaction, "Noted.", ephemeral=True)

        view = await _sent(_Replying)
        message = view._message
        click = _make_interaction(user_id=1, message=message)
        await view._scheduled_task(_go_button(view), click)
        message.edit.reset_mock()

        view.label = "two"
        view.build_ui()
        try:
            await view.refresh()

            assert view._handle is None
            message.edit.assert_awaited_once()
            click.edit_original_response.assert_not_awaited()
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_render_after_the_timer_answered_the_click_goes_through_it(self):
        """The backstop acknowledged a slow click as an update, so the render
        it makes reaches the message through the click once the send's own
        token has expired."""

        class _Slow(_Clicked):
            auto_defer_delay = 0.05

            async def _go(self, interaction):
                await until(lambda: interaction.response.is_done(), timeout=2)
                self.label = "two"
                self.build_ui()
                await self.refresh()

        view = await _sent(_Slow)
        message = view._message
        view._token_expires = time.monotonic() - 1
        message.edit.reset_mock()
        click = _make_interaction(user_id=1, message=message)

        try:
            await view._scheduled_task(_go_button(view), click)

            click.edit_original_response.assert_awaited_once()
            message.edit.assert_not_awaited()
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_dynamic_buttons_render_after_the_timer_answered_goes_through_its_click(self):
        """A dynamic button has no view to record its click on, so the panel
        takes the click as its handle only when the handler returns. A render
        the handler makes after the timer's defer still reaches the message
        through the click once the send's own token has expired."""
        from cascadeui import DynamicPersistentButton

        view = await _sent()
        message = view._message
        view._token_expires = time.monotonic() - 1
        message.edit.reset_mock()

        class _Slow(DynamicPersistentButton, template=r"slowdyn:(?P<n>[0-9]+)"):
            auto_defer_delay = 0.05

            def __init__(self, n: str = "1"):
                super().__init__(discord.ui.Button(label="s", custom_id=f"slowdyn:{n}"))

            async def on_click(self, interaction):
                await until(lambda: interaction.response.is_done(), timeout=2)
                view.label = "two"
                view.build_ui()
                await view.refresh()

        click = _make_interaction(user_id=1, message=message)
        try:
            await _Slow().callback(click)

            click.edit_original_response.assert_awaited_once()
            message.edit.assert_not_awaited()
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_close_inside_a_click_with_time_left_leaves_the_click_to_it(self):
        """While a held token still reaches the message, the close does not
        spend the click's answer, which the callback may still give."""

        class _Closing(_Clicked):
            async def _go(self, interaction):
                await self.exit()
                await interaction.response.send_message("Closed.", ephemeral=True)

        view = await _sent(_Closing)
        click = _make_interaction(user_id=1, message=view._message)

        await view._scheduled_task(_go_button(view), click)

        click.response.defer.assert_not_awaited()
        click.response.send_message.assert_awaited_once()

    async def test_a_click_whose_token_has_expired_is_not_used(self):
        view = await _sent()
        message = view._message
        click = _make_interaction(user_id=1, message=message)
        await view._scheduled_task(_go_button(view), click)
        assert view._handle is click
        view._token_expires = time.monotonic() - 1
        message.edit.reset_mock()

        view.label = "two"
        view.build_ui()
        try:
            await view.refresh()

            message.edit.assert_awaited_once()
            click.edit_original_response.assert_not_awaited()
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_click_older_than_the_newest_token_is_not_taken(self):
        """A click that finishes after a newer one holds a token that expires
        sooner, so the newer click keeps the message."""
        view = await _sent()
        message = view._message
        newer = _make_interaction(user_id=1, message=message)
        await view._scheduled_task(_go_button(view), newer)
        assert view._handle is newer
        older = _make_interaction(user_id=1, message=message)
        older.created_at = discord.utils.utcnow() - datetime.timedelta(seconds=120)
        try:
            await view._scheduled_task(_go_button(view), older)

            assert older.response.is_done()
            assert view._handle is newer
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_click_right_after_its_command_is_taken(self):
        """Two clocks measure a token's age, and one moves in 16 ms steps before
        Python 3.13 on Windows, so the newer click read as the older one."""
        from cascadeui.utils.responses import _token_expiry

        view = await _sent()
        click = _make_interaction(user_id=1, message=view._message)
        click.created_at = discord.utils.utcnow()
        view._token_expires = _token_expiry(click) + 0.016
        try:
            await view._scheduled_task(_go_button(view), click)

            assert view._handle is click
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_modal_opened_elsewhere_does_not_move_the_deadline(self):
        """A modal a slash command opened answers no message of the view's, so
        its token reaches nothing the view shows."""
        from cascadeui.components.inputs import Modal

        class _View(RenderableLayoutView):
            auto_continue_button = True

        view = _View(interaction=_make_interaction(user_id=1))
        await view.send(ephemeral=True)
        deadline = view._ephemeral_arm_deadline
        modal = Modal(title="Edit", inputs=[])
        modal._opened_by = view
        submit = _make_interaction(user_id=1)
        submit.message = None
        submit.type = discord.InteractionType.modal_submit

        try:
            await modal._scheduled_task(submit, [], {})

            assert submit.response.is_done()
            assert view._handle is None
            assert view._ephemeral_arm_deadline == deadline
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_public_panel_keeps_editing_through_its_own_message(self):
        view = await _sent(ephemeral=False)
        click = _make_interaction(user_id=1, message=view._message)
        try:
            await view._scheduled_task(_go_button(view), click)

            assert view._handle is None
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_exit_deletes_through_the_newest_click(self):
        class _Deleting(_Clicked):
            exit_policy = "delete"

        view = await _sent(_Deleting)
        message = view._message
        click = _make_interaction(user_id=1, message=message)
        await view._scheduled_task(_go_button(view), click)

        await view.exit()

        click.delete_original_response.assert_awaited_once()
        message.delete.assert_not_awaited()

    async def test_a_close_inside_a_click_past_the_tokens_goes_through_that_click(self):
        """No token the view holds reaches the message any more, so the click
        is acknowledged as an update and the delete goes through it."""

        class _Closing(_Clicked):
            exit_policy = "delete"

            async def _go(self, interaction):
                await self.exit()

        view = await _sent(_Closing)
        message = view._message
        view._token_expires = time.monotonic() + 5
        click = _make_interaction(user_id=1, message=message)

        await view._scheduled_task(_go_button(view), click)

        click.response.defer.assert_awaited()
        click.delete_original_response.assert_awaited_once()
        message.delete.assert_not_awaited()

    async def test_a_push_hands_the_click_to_the_new_screen(self):
        view = await _sent()
        click = _make_interaction(user_id=1, message=view._message)
        await view._scheduled_task(_go_button(view), click)
        expires = view._token_expires

        nav = _make_interaction(user_id=1, message=view._message)
        child = await view.push(RenderableLayoutView, interaction=nav)
        try:
            assert child._handle is click
            assert child._token_expires == expires
            assert view._handle is None
        finally:
            child.task_manager.cancel_tasks(child.id)

    async def test_a_modal_submitted_from_the_panel_reaches_the_message_after(self):
        from cascadeui.components.inputs import Modal

        view = await _sent()
        modal = Modal(title="Edit", inputs=[])
        modal._opened_by = view
        submit = _make_interaction(user_id=1, message=view._message)
        submit.type = discord.InteractionType.modal_submit

        try:
            await modal._scheduled_task(submit, [], {})

            assert view._handle is submit
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_resend_closes_the_message_it_left_through_that_messages_click(self):
        class _Deleting(_Clicked):
            exit_policy = "delete"

        view = await _sent(_Deleting)
        first = view._message
        click = _make_interaction(user_id=1, message=first)
        await view._scheduled_task(_go_button(view), click)

        second = MagicMock(id=1234, channel=MagicMock(id=888))
        second.edit = AsyncMock(return_value=second)
        second.delete = AsyncMock()
        again = _make_interaction(user_id=1)
        again.original_response = AsyncMock(return_value=second)
        view.interaction = again
        try:
            await view.send(ephemeral=True)

            click.delete_original_response.assert_awaited_once()
            first.delete.assert_not_awaited()
            assert view._message is second
            assert view._handle is None
        finally:
            view.task_manager.cancel_tasks(view.id)


class TestTheTokenDeadline:
    """The view acts ``continue_warning_seconds`` before the newest token
    reaching its message expires: an engaged view arms its Continue button,
    and one that declines it times out then if its own timeout would come
    later, while an edit can still freeze its message."""

    async def test_the_deadline_counts_from_when_the_interaction_was_created(self):
        class _View(RenderableLayoutView):
            auto_continue_button = True

        interaction = _make_interaction(user_id=1)
        interaction.created_at = discord.utils.utcnow() - datetime.timedelta(seconds=60)
        view = _View(interaction=interaction)
        before = time.monotonic()
        await view.send(ephemeral=True)
        after = time.monotonic()
        try:
            # 900 - 60 - 90: the minute the command waited counts against the
            # token, so the deadline is not 810 seconds from the post.
            assert before + 740 <= view._ephemeral_arm_deadline <= after + 751
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_click_moves_the_deadline_so_a_panel_in_use_does_not_arm(self):
        class _View(_Clicked):
            auto_continue_button = True

        view = await _sent(_View)
        try:
            # The send's token, nearly spent.
            view._token_expires = time.monotonic() + 100
            old = view._ephemeral_arm_deadline = view._token_expires - view.continue_warning_seconds
            view._schedule_continue_button()
            click = _make_interaction(user_id=1, message=view._message)

            await view._scheduled_task(_go_button(view), click)

            assert view._ephemeral_arm_deadline > old + 700
            assert not view._handoff_still_owed(old)
            assert view._handoff_still_owed(view._ephemeral_arm_deadline)
            assert len(refresh_timers(view)) == 1
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_declining_view_whose_timeout_comes_later_times_out_at_the_deadline(self):
        timeouts = []

        class _View(RenderableLayoutView):
            auto_continue_button = False
            timeout = 600

            async def on_timeout(self):
                timeouts.append(1)
                await super().on_timeout()

        view = _View(interaction=_make_interaction(user_id=1))
        await view.send(ephemeral=True)
        try:
            assert len(refresh_timers(view)) == 1
            assert view._timeout_due() > time.monotonic()

            view._arm_when_due(view._ephemeral_arm_deadline)
            await until(lambda: timeouts, timeout=2)

            assert view.is_finished()
            assert view._continue_armed is False
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_declining_view_whose_timeout_came_first_is_left_to_it(self):
        class _View(RenderableLayoutView):
            auto_continue_button = False
            timeout = 600

        view = _View(interaction=_make_interaction(user_id=1))
        await view.send(ephemeral=True)
        try:
            view._last_landed = time.monotonic() - 700
            assert view._timeout_due() <= time.monotonic()

            view._arm_when_due(view._ephemeral_arm_deadline)
            await asyncio.sleep(0)

            assert not view.is_finished()
        finally:
            view.task_manager.cancel_tasks(view.id)


# // ========================================( Refresh Timer )======================================== // #


class TestTheRefreshTimerWaitsWithoutATask:
    """The timer that arms the Continue button waited in a task asleep until
    its deadline. A send finishing after its cancel while the program ended
    scheduled one during asyncio's shutdown, which then reported the task
    destroyed while still pending."""

    async def test_a_scheduled_timer_leaves_no_task_waiting(self):
        class _View(RenderableLayoutView):
            timeout = None

        view = _View(interaction=_make_interaction())
        await view.send(ephemeral=True)
        try:
            assert len(refresh_timers(view)) == 1
            assert view.task_manager.get_task_count(view.id) == 0
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_exit_cancels_the_timer(self):
        class _View(RenderableLayoutView):
            timeout = None

        view = _View(interaction=_make_interaction())
        await view.send(ephemeral=True)
        await until(lambda: refresh_timers(view))
        [timer] = refresh_timers(view)

        await view.exit()

        assert timer.cancelled()
        assert refresh_timers(view) == []


# // ========================================( Ephemeral Flag Reset On Send )======================================== // #


class TestEphemeralFlagResetOnSend:
    """send() sets _ephemeral to match the current send, so a reused instance
    does not carry a stale flag from an earlier ephemeral context.
    """

    async def test_non_ephemeral_send_clears_stale_flag(self):
        """A view carrying a stale _ephemeral=True, sent non-ephemerally,
        ends with the flag cleared -- otherwise its refreshes take the
        ephemeral no-op branch and exit misclassifies real 401s.
        """
        interaction = _make_interaction()
        view = RenderableLayoutView(interaction=interaction)
        view._ephemeral = True

        await view.send(ephemeral=False)

        assert view._ephemeral is False

    async def test_ephemeral_send_sets_flag(self):
        """The ephemeral path still sets the flag."""
        interaction = _make_interaction()
        view = RenderableLayoutView(interaction=interaction)
        assert view._ephemeral is False

        await view.send(ephemeral=True)

        assert view._ephemeral is True

    @staticmethod
    def _posted(ephemeral):
        """A followup's message as discord.py returns it, flagged as Discord posted it."""
        message = MagicMock(spec=discord.WebhookMessage)
        message.id = 555
        message.flags = discord.MessageFlags(ephemeral=ephemeral)
        message.channel = MagicMock(id=888)
        fetched = MagicMock(id=555)
        fetched.edit = AsyncMock(return_value=fetched)
        message.channel.fetch_message = AsyncMock(return_value=fetched)
        message.edit = AsyncMock(return_value=message)
        return message

    def _deferred_command(self, posted_ephemeral, view_holder):
        """A command the developer deferred themselves; Discord posts the panel with the defer's flag."""
        interaction = _make_interaction(is_done=True)
        posted = self._posted(posted_ephemeral)

        def _followup(*args, **kwargs):
            # discord.py gives an ephemeral send's view 900 s, going by the argument.
            if kwargs.get("ephemeral") is True and view_holder[0].timeout is None:
                view_holder[0].timeout = 15 * 60.0
            return posted

        interaction.followup.send = AsyncMock(side_effect=_followup)
        return interaction, posted

    async def test_a_panel_asked_private_after_a_public_defer_is_public(self, caplog):
        """Discord gave the panel the defer's visibility: the view no longer
        arms a Continue over a public panel and reads it back for edits."""

        class _View(RenderableLayoutView):
            timeout = None

        holder = [None]
        interaction, posted = self._deferred_command(False, holder)
        view = holder[0] = _View(interaction=interaction)

        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            await view.send(ephemeral=True)

        assert view._ephemeral is False
        assert view.timeout is None
        assert view._ephemeral_arm_deadline is None
        assert refresh_timers(view) == []
        posted.channel.fetch_message.assert_awaited_once_with(555)
        assert "send(ephemeral=True) posted a public message" in caplog.text

    async def test_a_panel_asked_public_after_a_private_defer_is_private(self):
        class _View(RenderableLayoutView):
            timeout = None

        holder = [None]
        interaction, posted = self._deferred_command(True, holder)
        view = holder[0] = _View(interaction=interaction)

        await view.send()

        assert view._ephemeral is True
        assert view._refresh_handoff is True
        assert view._ephemeral_arm_deadline is not None
        assert len(refresh_timers(view)) == 1
        posted.channel.fetch_message.assert_not_awaited()

    async def test_a_private_panel_that_declines_the_handoff_times_out(self):
        """As one sent private does: Discord reports no dismissed panel, so
        one kept forever would hold its instance slot until a restart."""

        class _View(RenderableLayoutView):
            timeout = None
            auto_continue_button = False

        holder = [None]
        interaction, _ = self._deferred_command(True, holder)
        view = holder[0] = _View(interaction=interaction)

        await view.send()

        assert view._ephemeral is True
        assert view.timeout == 15 * 60.0

    async def test_a_public_panel_keeps_the_timeout_it_declared(self):
        """discord.py gave the view 900 s for asking private; the panel is public."""

        class _View(RenderableLayoutView):
            timeout = None
            auto_continue_button = False

        holder = [None]
        interaction, _ = self._deferred_command(False, holder)
        view = holder[0] = _View(interaction=interaction)

        await view.send(ephemeral=True)

        assert view._ephemeral is False
        assert view.timeout is None

    async def test_the_mismatch_warns_once_per_class(self, caplog):
        class _View(RenderableLayoutView):
            pass

        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            for posted_ephemeral, asked in ((False, True), (False, True), (True, True)):
                holder = [None]
                interaction, _ = self._deferred_command(posted_ephemeral, holder)
                view = holder[0] = _View(interaction=interaction)
                await view.send(ephemeral=asked)

        assert caplog.text.count("Discord gives a reply after a defer") == 1

    @staticmethod
    def _command_context(interaction):
        ctx = MagicMock()
        ctx.author.id = 100
        ctx.guild.id = 200
        ctx.interaction = interaction
        message = MagicMock()
        message.id = 555
        message.edit = AsyncMock(return_value=message)
        ctx.send = AsyncMock(return_value=message)
        return ctx

    async def test_a_prefix_command_sends_a_public_panel(self):
        """discord.py posts an ephemeral send through a prefix-invoked command
        publicly, so the view is a public panel: no Continue button arms over
        it. It armed one, which a click then turned into a private reply.
        """

        class _View(RenderableLayoutView):
            timeout = None

        ctx = self._command_context(None)
        view = _View(context=ctx)

        await view.send(ephemeral=True)

        assert "ephemeral" not in ctx.send.call_args.kwargs
        assert view._ephemeral is False
        assert view._refresh_handoff is None
        assert view._ephemeral_arm_deadline is None
        assert refresh_timers(view) == []

    async def test_a_command_invoked_as_a_slash_command_stays_ephemeral(self):
        class _View(RenderableLayoutView):
            timeout = None

        ctx = self._command_context(_make_interaction())
        view = _View(context=ctx)

        await view.send(ephemeral=True)

        try:
            assert ctx.send.call_args.kwargs.get("ephemeral") is True
            assert view._ephemeral is True
            assert view._refresh_handoff is True
            assert view._ephemeral_arm_deadline is not None
        finally:
            view.task_manager._cancel_timers(view.id)

    async def test_public_re_send_stops_a_waiting_timer_from_arming(self):
        """A timer waiting when the same instance is re-sent publicly must not
        arm when it fires. The public re-send cancels no timer, and the stale
        True resolution keeps the effective handoff True, so the policy
        backstop would arm the Continue button over the live public panel. The
        send clears the pending deadline and reassigns the flag, and either
        records that the managed message changed.

        The timer is registered during the first send, while the instance
        still manages the ephemeral send, so at its deadline the flag check
        is the gate that must decline.
        """

        class _View(RenderableLayoutView):
            timeout = None  # first send resolves the handoff True
            continue_warning_seconds = 899  # arm deadline = send + max(1, 900 - 899) = ~1s

        view = _View(interaction=_make_interaction())
        captured = []
        real_schedule = view._schedule_continue_button

        def _capture():
            captured.append(True)
            real_schedule()

        with patch.object(view, "_schedule_continue_button", side_effect=_capture):
            await view.send(ephemeral=True)

        try:
            assert view._ephemeral is True
            assert view._refresh_handoff is True
            assert len(captured) == 1

            # The send's schedule passed the entry backstop (the policy is
            # engaged, the flag is True) and the timer waits for its deadline.
            timers = refresh_timers(view)
            assert len(timers) == 1, "the entry backstop declined a timer the send engaged"
            timer = timers[0]

            view.interaction = _make_interaction()
            await view.send(ephemeral=False)

            # The re-send flipped only the flag. The stale resolution keeps
            # the effective policy True -- the exact value the policy
            # backstop reads -- so it cannot be the gate that declines.
            assert view._ephemeral is False
            assert view._refresh_handoff_resolved is True
            assert view._refresh_handoff is True
            assert view._ephemeral_arm_deadline is None

            # The second send neither cancelled nor replaced the first
            # timer; it is still waiting with ~1s left on the original
            # deadline. A fired timer here means the interleaving under test
            # was never reached.
            assert not timer.cancelled()
            assert timer in refresh_timers(
                view
            ), "harness: the timer fired before the second send finished"

            # Every guard other than the flag check is clear going into the
            # deadline, so the flag check is the deciding gate.
            assert not view.is_finished()
            assert view._continue_armed is False
            assert view._message is not None

            public_message = view._message
            try:
                await wait_for_timer(view, timer)
            except asyncio.TimeoutError:
                pytest.fail("the ephemeral refresh timer never reached its deadline")

            # Still clear after it fired, and no edit reached the public message.
            assert not view.is_finished()
            assert view._message is not None
            assert view._continue_armed is False
            public_message.edit.assert_not_awaited()
        finally:
            view.task_manager.cancel_tasks(view.id)

    @staticmethod
    def _gated_view():
        """A view that arms ~1s after an ephemeral send, and whose on_load
        waits on ``gate`` once one is set."""

        class _View(RenderableLayoutView):
            timeout = None
            continue_warning_seconds = 899
            auto_continue_button = True
            gate = None

            async def on_load(self):
                if type(self).gate is not None:
                    await type(self).gate.wait()

        return _View

    async def test_an_ephemeral_re_send_stops_a_timer_that_fires_during_it(self):
        """The timer fired while the re-send was loading, and the re-send's new
        deadline is stamped only after its message exists, so the old one
        still matched. The timer armed while the send delivered, and the
        brand-new message shipped as nothing but a Continue button."""
        view_cls = self._gated_view()
        view = view_cls(interaction=_make_interaction())
        await view.send(ephemeral=True)
        view_cls.gate = asyncio.Event()
        view.interaction = _make_interaction()
        resend = asyncio.create_task(view.send(ephemeral=True))
        try:
            await asyncio.sleep(1.3)  # the first send's timer fires mid re-send
            view_cls.gate.set()
            await asyncio.wait_for(resend, timeout=2)
            await asyncio.sleep(0.05)

            assert view._continue_armed is False
        finally:
            view.task_manager.cancel_tasks(view.id)

    @pytest.mark.parametrize("ephemeral", [False, True], ids=["public", "ephemeral"])
    async def test_a_timer_queued_for_the_turn_stands_down_for_a_re_send(self, ephemeral):
        """The timer passed its checks and then waited for the reload turn, and
        a re-send began meanwhile. Checked only before the wait, it armed
        over the view the re-send was about to ship."""
        view_cls = self._gated_view()
        view = view_cls(interaction=_make_interaction())
        await view.send(ephemeral=True)
        view_cls.gate = asyncio.Event()
        reload = asyncio.create_task(view.reload())  # holds the turn past the deadline
        try:
            await asyncio.sleep(1.3)  # the timer fired and queued for the turn
            view.interaction = _make_interaction()
            resend = asyncio.create_task(view.send(ephemeral=ephemeral))
            await asyncio.sleep(0)
            view_cls.gate.set()
            await asyncio.wait_for(asyncio.gather(reload, resend), timeout=2)
            await asyncio.sleep(0.05)

            assert view._continue_armed is False
        finally:
            view.task_manager.cancel_tasks(view.id)


class TestArmDeadlineStampedOnEveryEphemeralSend:
    """The deadline records the send token's 900s window (a fact about the
    message), so every ephemeral send stamps it. What the timer does there
    stays the policy's call: an engaged view arms its Continue button, and
    one that declines it never does.
    """

    async def test_declined_send_stamps_deadline_and_never_arms(self):
        class _Declined(RenderableLayoutView):
            auto_continue_button = False

        view = _Declined(interaction=_make_interaction())
        before = time.monotonic()
        await view.send(ephemeral=True)
        after = time.monotonic()
        try:
            # 810 = 900 - continue_warning_seconds (default 90), bracketed
            # between clock readings taken either side of the send.
            assert view._ephemeral_arm_deadline is not None
            assert before + 810 <= view._ephemeral_arm_deadline <= after + 810
            # Its timer waits to time it out if need be, never to arm it.
            assert not view._handoff_still_owed(view._ephemeral_arm_deadline)
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_engaged_send_stamps_deadline_and_schedules(self):
        runs = []

        class _Engaged(RenderableLayoutView):
            auto_continue_button = True

            def _schedule_continue_button(self):
                runs.append(True)

        view = _Engaged(interaction=_make_interaction())
        await view.send(ephemeral=True)
        for _ in range(3):
            await asyncio.sleep(0)

        assert view._ephemeral_arm_deadline is not None
        assert runs == [True]

    async def test_non_ephemeral_send_stamps_nothing(self):
        view = RenderableLayoutView(interaction=_make_interaction())
        await view.send(ephemeral=False)

        assert view._ephemeral_arm_deadline is None

    async def test_ephemeral_re_send_cancels_the_first_sends_waiting_timer(self):
        """A same-instance ephemeral re-send stamps a new token's clock and
        schedules its own timer. The first send's timer was left waiting,
        holding the view until the old deadline, where only the deadline
        comparison kept it from arming; the re-send now cancels it, and its
        own timer arms on the new deadline.
        """

        class _View(RenderableLayoutView):
            timeout = None  # both sends resolve the handoff True
            continue_warning_seconds = 899  # first arm deadline = send + ~1s

        view = _View(interaction=_make_interaction())
        await view.send(ephemeral=True)
        [timer1] = refresh_timers(view)
        first_deadline = view._ephemeral_arm_deadline
        view.set_class_attribute("continue_warning_seconds", 898)
        view.interaction = _make_interaction()
        await view.send(ephemeral=True)

        try:
            [timer2] = refresh_timers(view)
            assert timer2 is not timer1
            assert timer1.cancelled()
            assert view._ephemeral_arm_deadline != first_deadline

            second_message = view._message
            try:
                await wait_for_timer(view, timer2)
            except asyncio.TimeoutError:
                pytest.fail("the second send's timer never reached its deadline")
            assert view._continue_armed is True
            assert second_message.edit.await_count == 1
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_refused_re_send_restarts_a_timer_that_came_due_during_it(self):
        """The re-send clears the deadline, so a timer due while it ran stood
        down. Refused, the send put the deadline back and started nothing, and
        the live panel reached its token's end with no Continue button."""
        due = []

        class _View(RenderableLayoutView):
            timeout = None
            continue_warning_seconds = 899  # arm deadline = send + ~1s

            async def on_pre_send(self, interaction):
                if not due:
                    return True
                await wait_for_timer(self, due[0])
                return False

        view = _View(interaction=_make_interaction())
        await view.send(ephemeral=True)
        [timer] = refresh_timers(view)
        due.append(timer)
        view.interaction = _make_interaction()

        try:
            assert await view.send(ephemeral=True) is None
            timers = refresh_timers(view)
            assert len(timers) == 1, "the refused re-send left the panel with no refresh timer"
            await wait_for_timer(view, timers[0])
            assert view._continue_armed is True
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_view_kept_after_its_message_went_is_not_armed(self):
        """The timer armed a view whose message had gone and whose
        on_message_delete() kept it to post again: the Continue button took
        its tree for good, and an armed view takes no renders, so the panel
        posted again showed only that button."""
        kept = []

        class _View(RenderableLayoutView):
            timeout = None
            continue_warning_seconds = 899  # arm deadline = send + ~1s

            async def on_message_delete(self):
                kept.append(self)

        view = _View(interaction=_make_interaction())
        await view.send(ephemeral=True)
        timers = refresh_timers(view)
        assert len(timers) == 1
        children = list(view.children)
        response = MagicMock(status=404, reason="Not Found")
        view._message.edit = AsyncMock(side_effect=discord.NotFound(response, "Unknown Message"))
        forget_screen(view)

        try:
            await view.refresh()
            await until(lambda: kept)
            assert view._message is None and not view.is_finished()
            await wait_for_timer(view, timers[0])
            assert view._continue_armed is False
            assert view.children == children
        finally:
            view.task_manager.cancel_tasks(view.id)


# // ========================================( Declaration vs Resolution )======================================== // #


class TestDeclarationSeparateFromResolution:
    """``auto_continue_button`` is the author's declaration and the library
    never assigns to it. The ``None`` sentinel resolves into the private
    ``_refresh_handoff_resolved`` at each ephemeral send, so introspecting
    the declaration always returns what the class or the caller set, and a
    later send re-derives instead of carrying a stale answer.
    """

    async def test_derived_engagement_leaves_declaration_unset(self):
        runs = []

        class _View(RenderableLayoutView):
            timeout = None

            def _schedule_continue_button(self):
                runs.append(True)

        view = _View(interaction=_make_interaction())
        await view.send(ephemeral=True)
        for _ in range(3):
            await asyncio.sleep(0)

        assert view.auto_continue_button is None
        assert view._refresh_handoff_resolved is True
        assert runs == [True]

    async def test_derived_decline_leaves_declaration_unset(self):
        class _View(RenderableLayoutView):
            timeout = 300

        view = _View(interaction=_make_interaction())
        await view.send(ephemeral=True)
        try:
            assert view.auto_continue_button is None
            assert view._refresh_handoff_resolved is False
            assert not view._handoff_still_owed(view._ephemeral_arm_deadline)
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_explicit_engagement_records_no_resolution(self):
        """An explicit pin is its own answer. The resolution field records
        only what the library decided, which for a pin is nothing.
        """

        class _On(RenderableLayoutView):
            auto_continue_button = True
            timeout = 300

        view = _On(interaction=_make_interaction())
        await view.send(ephemeral=True)
        try:
            assert view.auto_continue_button is True
            assert view._refresh_handoff_resolved is None
            assert view._refresh_handoff is True
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_explicit_decline_records_no_resolution(self):
        class _Off(RenderableLayoutView):
            auto_continue_button = False
            timeout = None

        view = _Off(interaction=_make_interaction())
        await view.send(ephemeral=True)

        assert view.auto_continue_button is False
        assert view._refresh_handoff_resolved is None
        assert view._refresh_handoff is False

    async def test_non_ephemeral_send_resolves_nothing(self):
        view = RenderableLayoutView(interaction=_make_interaction())
        await view.send(ephemeral=False)

        assert view.auto_continue_button is None
        assert view._refresh_handoff_resolved is None
        assert view._refresh_handoff is None

    async def test_re_send_re_derives_from_the_current_timeout(self):
        """The resolution is per-send, not per-instance. A second ephemeral
        send derives against the timeout as it stands then, where writing
        the answer onto the declaration froze the first derivation forever.
        """
        runs = []

        class _View(RenderableLayoutView):
            timeout = None

            def _schedule_continue_button(self):
                runs.append(self._refresh_handoff)

        view = _View(interaction=_make_interaction())
        await view.send(ephemeral=True)
        assert view._refresh_handoff_resolved is True

        view.timeout = 300
        view.interaction = _make_interaction()
        await view.send(ephemeral=True)
        for _ in range(3):
            await asyncio.sleep(0)

        assert view._refresh_handoff_resolved is False
        assert view.auto_continue_button is None
        assert runs == [True, False]  # only the first send engaged

    async def test_second_send_decline_replaces_a_waiting_arming_timer(self):
        """A second send that re-derives the handoff to False replaces the
        timer the first send left waiting, and the new one never arms. The
        declaration is still None at that point (only the resolution flipped),
        so a check reading ``auto_continue_button`` would find None and arm
        a view whose effective policy is False; the check reads
        ``_refresh_handoff``.
        """

        class _View(RenderableLayoutView):
            timeout = None  # the first send resolves the handoff True

        view = _View(interaction=_make_interaction())
        await view.send(ephemeral=True)
        try:
            assert view._refresh_handoff is True
            (first,) = refresh_timers(view)

            view.timeout = 300
            view.interaction = _make_interaction()
            await view.send(ephemeral=True)

            assert view.auto_continue_button is None
            assert view._refresh_handoff_resolved is False
            assert view._refresh_handoff is False
            assert first.cancelled()
            assert len(refresh_timers(view)) == 1
            assert not view._handoff_still_owed(view._ephemeral_arm_deadline)
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_pin_after_send_overrides_a_derived_engagement(self):
        """``set_class_attribute`` writes the declaration, and both of the
        timer's ``is False`` backstops read the declaration -- so a pin
        applied after send wins over the derived engagement without
        disturbing the resolution record.
        """

        class _View(RenderableLayoutView):
            timeout = None

        view = _View(interaction=_make_interaction())
        await view.send(ephemeral=True)
        view.task_manager.cancel_tasks(view.id)
        assert view.auto_continue_button is None
        assert view._refresh_handoff is True

        view.set_class_attribute("auto_continue_button", False)

        assert view._refresh_handoff is False
        assert view._refresh_handoff_resolved is True  # record intact
        view._ephemeral_arm_deadline = time.monotonic() + 500
        view._schedule_continue_button()  # entry backstop returns

        assert view._continue_armed is False


class TestEphemeralRearmOnNavRollback:
    """A failed-navigation rollback re-arms the source's ephemeral refresh
    handoff when its timer came due while the push was in flight and stood
    down (``_arm_after_rollback``), so a recovered long-lived ephemeral source
    still swaps in its Continue button before the 900s token cliff. The
    re-schedule uses the original deadline, so it sleeps the remaining time
    rather than a fresh window. Every case sets that precondition, so the
    refusals below are refused for their own reason.
    """

    @staticmethod
    def _capture_schedules(view):
        scheduled: list = []
        spy = patch.object(
            view, "_schedule_continue_button", side_effect=lambda: scheduled.append(True)
        )
        return scheduled, spy

    async def test_rollback_reschedules_ephemeral_handoff(self):
        import time as _time

        class _Source(RenderableLayoutView):
            auto_continue_button = True

        source = _Source(interaction=_make_interaction(user_id=1, guild_id=100))
        await source.send()
        # Engaged handoff: deadline stamped at send, button not yet armed.
        source._ephemeral = True
        source._ephemeral_arm_deadline = _time.monotonic() + 500
        source._continue_armed = False

        source._arm_after_rollback = True  # its timer came due mid-push
        new_view = _Source(interaction=_make_interaction(user_id=1, guild_id=100))
        scheduled, spy = self._capture_schedules(source)
        with spy:
            source._roll_back_navigation(new_view, reclaim=False)

        assert len(scheduled) == 1  # the ephemeral handoff was re-scheduled

    async def test_a_timer_due_during_a_failed_push_arms_after_the_rollback(self):
        """The timer runs on through a push. Coming due mid-push it stands
        down rather than edit the message the push may hand over, and the
        rollback arms in its place."""

        class _Source(RenderableLayoutView):
            auto_continue_button = True

        class _Sub(RenderableLayoutView):
            pass

        source = _Source(interaction=_make_interaction(user_id=1, guild_id=100))
        await source.send(ephemeral=True)
        source.task_manager.cancel_tasks(source.id)
        await asyncio.sleep(0)
        # Due at the timer's one-second floor.
        source._ephemeral_arm_deadline = time.monotonic()
        source._schedule_continue_button()

        message = source._message
        gate = asyncio.Event()
        error = discord.HTTPException(MagicMock(status=503), "boom")

        async def deferred_edit(**kwargs):
            await gate.wait()
            raise error

        async def channel_edit(**kwargs):
            if isinstance(kwargs.get("view"), _Sub):
                raise error
            return message

        nav = _make_interaction(user_id=1, guild_id=100, is_done=True)
        nav.edit_original_response = AsyncMock(side_effect=deferred_edit)
        message.edit = AsyncMock(side_effect=channel_edit)
        push = asyncio.create_task(source.push(_Sub, interaction=nav))
        try:
            await asyncio.sleep(1.3)  # the timer comes due while away
            assert not source._continue_armed
            message.edit.assert_not_called()
            gate.set()
            await push
            await until(lambda: source._continue_armed, interval=0.01)

            assert source._continue_armed
        finally:
            gate.set()
            source.task_manager.cancel_tasks(source.id)

    async def test_rollback_skips_reschedule_without_handoff(self):
        # A source that never engaged the handoff (no deadline stamped) gets no
        # re-schedule on rollback.
        class _Source(RenderableLayoutView):
            pass

        source = _Source(interaction=_make_interaction(user_id=1, guild_id=100))
        await source.send()
        source._arm_after_rollback = True  # its timer came due mid-push
        new_view = _Source(interaction=_make_interaction(user_id=1, guild_id=100))

        scheduled, spy = self._capture_schedules(source)
        with spy:
            source._roll_back_navigation(new_view, reclaim=False)

        assert scheduled == []

    async def test_rollback_skips_reschedule_when_already_armed(self):
        import time as _time

        class _Source(RenderableLayoutView):
            auto_continue_button = True

        source = _Source(interaction=_make_interaction(user_id=1, guild_id=100))
        await source.send()
        source._ephemeral = True
        source._ephemeral_arm_deadline = _time.monotonic() + 500
        source._continue_armed = True  # already armed -> nothing to re-arm

        source._arm_after_rollback = True  # its timer came due mid-push
        new_view = _Source(interaction=_make_interaction(user_id=1, guild_id=100))
        scheduled, spy = self._capture_schedules(source)
        with spy:
            source._roll_back_navigation(new_view, reclaim=False)

        assert scheduled == []

    async def test_rollback_does_not_rearm_a_pinned_off_source(self):
        """The deadline is stamped for every ephemeral send, so its presence
        alone no longer implies the handoff engaged. A source that pinned the
        handoff off comes back from a rollback still pinned off.
        """

        class _Source(RenderableLayoutView):
            auto_continue_button = False

        source = _Source(interaction=_make_interaction(user_id=1, guild_id=100))
        await source.send(ephemeral=True)
        assert source._ephemeral_arm_deadline is not None
        assert source._continue_armed is False

        source._arm_after_rollback = True  # its timer came due mid-push
        new_view = _Source(interaction=_make_interaction(user_id=1, guild_id=100))
        try:
            source._roll_back_navigation(new_view, reclaim=False)

            # Its timer waits to time it out if need be, never to arm it.
            assert not source._handoff_still_owed(source._ephemeral_arm_deadline)
        finally:
            source.task_manager.cancel_tasks(source.id)

    async def test_rollback_rearms_a_derived_engaged_source(self):
        """The rollback gate reads the effective policy, so a send whose
        ``None`` declaration derived "engaged" re-arms -- with the
        declaration itself still reading ``None``.
        """

        class _Source(RenderableLayoutView):
            timeout = None

        source = _Source(interaction=_make_interaction(user_id=1, guild_id=100))
        await source.send(ephemeral=True)
        # The send-scheduled timer came due mid-push and stood down.
        source.task_manager.cancel_tasks(source.id)
        assert source.auto_continue_button is None

        source._arm_after_rollback = True  # its timer came due mid-push
        new_view = _Source(interaction=_make_interaction(user_id=1, guild_id=100))
        scheduled, spy = self._capture_schedules(source)
        with spy:
            source._roll_back_navigation(new_view, reclaim=False)

        assert len(scheduled) == 1

    async def test_rollback_does_not_rearm_a_derived_declined_source(self):
        """The other polarity: a send whose ``None`` declaration derived
        "declined" comes back declined. The deadline is present (stamped at
        every ephemeral send), so only the resolved policy can say no here.
        """

        class _Source(RenderableLayoutView):
            timeout = 300

        source = _Source(interaction=_make_interaction(user_id=1, guild_id=100))
        await source.send(ephemeral=True)
        assert source.auto_continue_button is None
        assert source._ephemeral_arm_deadline is not None
        assert source._continue_armed is False

        source._arm_after_rollback = True  # its timer came due mid-push
        new_view = _Source(interaction=_make_interaction(user_id=1, guild_id=100))
        try:
            source._roll_back_navigation(new_view, reclaim=False)

            assert not source._handoff_still_owed(source._ephemeral_arm_deadline)
        finally:
            source.task_manager.cancel_tasks(source.id)


class TestEphemeralHandoffOnNavSuccess:
    """A successful push carries the ephemeral arming deadline onto the
    destination and schedules its handoff timer at the post-commit seam in
    _commit_navigation -- the same guard shape as the rollback re-arm, but on
    the new view. The carried deadline (stamped once at the original send)
    means a mid-chain hop sleeps only the remaining time to the 900s token
    cliff, and the next hop's commit reaps the prior destination's
    timer so the chain holds one live timer.
    """

    @staticmethod
    def _http_error(status=503):
        return discord.HTTPException(MagicMock(status=status), "boom")

    async def test_push_carries_deadline_and_schedules_handoff(self):
        class _Source(RenderableLayoutView):
            auto_continue_button = True

        class _Dest(RenderableLayoutView):
            async def on_state_changed(self, state):
                pass

        source = _Source(interaction=_make_interaction(user_id=1, guild_id=100))
        await source.send()
        source._ephemeral = True
        deadline = time.monotonic() + 500
        source._ephemeral_arm_deadline = deadline

        dest = await source.push(_Dest)
        try:
            # Carried, not recomputed: the token belongs to the original send.
            assert dest._ephemeral_arm_deadline == deadline
            await until(lambda: len(refresh_timers(dest)) == 1)
        finally:
            dest.task_manager.cancel_tasks(dest.id)

    async def test_second_hop_cancels_prior_destination_timer(self):
        class _Source(RenderableLayoutView):
            auto_continue_button = True

        class _Mid(RenderableLayoutView):
            async def on_state_changed(self, state):
                pass

        class _Deep(RenderableLayoutView):
            async def on_state_changed(self, state):
                pass

        source = _Source(interaction=_make_interaction(user_id=1, guild_id=100))
        await source.send()
        source._ephemeral = True
        source._ephemeral_arm_deadline = time.monotonic() + 500

        mid = await source.push(_Mid)
        await until(lambda: refresh_timers(mid))
        [mid_timer] = refresh_timers(mid)

        deep = await mid.push(_Deep)
        try:
            # The second hop's cancel_tasks(mid.id) reaps the first
            # destination's timer; only the new destination holds one.
            for _ in range(3):
                await asyncio.sleep(0)
            assert mid_timer.cancelled()
            assert refresh_timers(mid) == []
            assert len(refresh_timers(deep)) == 1
        finally:
            deep.task_manager.cancel_tasks(deep.id)

    async def test_rollback_leaves_no_destination_timer(self):
        class _Source(RenderableLayoutView):
            auto_continue_button = True

        class _Dest(RenderableLayoutView):
            async def on_state_changed(self, state):
                pass

        source = _Source(interaction=_make_interaction(user_id=1, guild_id=100))
        await source.send(ephemeral=True)

        await until(lambda: refresh_timers(source))
        [timer] = refresh_timers(source)

        # Every edit endpoint fails -> _roll_back_navigation.
        nav = _make_interaction(user_id=1, guild_id=100, is_done=False)
        nav.response.edit_message = AsyncMock(side_effect=self._http_error())
        nav.response.defer = AsyncMock(side_effect=self._http_error())
        nav.edit_original_response = AsyncMock(side_effect=self._http_error())
        source._message.edit = AsyncMock(side_effect=self._http_error())

        dest = await source.push(_Dest, interaction=nav)
        try:
            # The deadline carried in the navigation batch, but the timer
            # never armed: scheduling is post-commit and the edit never
            # confirmed. The source's own timer ran on through the push, so
            # it is still the only one, neither cancelled nor duplicated.
            assert dest._ephemeral_arm_deadline is not None
            assert dest.task_manager.get_task_count(dest.id) == 0
            assert refresh_timers(dest) == []
            assert refresh_timers(source) == [timer]
            assert not timer.cancelled()
        finally:
            source.task_manager.cancel_tasks(source.id)


# // ========================================( Expired Token )======================================== // #


def _http_error(status: int) -> discord.HTTPException:
    """An HTTPException carrying a specific status, as Discord would raise."""
    return discord.HTTPException(MagicMock(status=status, reason="Error"), f"{status} Error")


class TestRefreshAbsorbsExpiredEphemeralToken:
    """An ephemeral past the 15-minute webhook cliff cannot be edited.

    ``exit()`` and ``on_timeout()`` both treat that 401 as expected
    lifecycle and log it at debug. ``refresh()`` re-raised it instead, so
    every state dispatch reaching such a view surfaced an ERROR and a
    traceback from the store's subscriber wrapper.
    """

    async def test_ephemeral_401_is_absorbed(self):
        view = RenderableLayoutView()
        view._ephemeral = True
        view._message = MagicMock()
        view._message.edit = AsyncMock(side_effect=_http_error(401))
        forget_screen(view)

        await view.refresh()

        view._message.edit.assert_awaited_once()

    async def test_non_ephemeral_401_still_raises(self):
        """The guard is scoped to ephemerals. A 401 elsewhere is a real error."""
        view = RenderableLayoutView()
        view._ephemeral = False
        view._message = MagicMock()
        view._message.edit = AsyncMock(side_effect=_http_error(401))
        forget_screen(view)

        with pytest.raises(discord.HTTPException):
            await view.refresh()

    async def test_ephemeral_non_401_still_raises(self):
        """Only token expiry is absorbed, not every failure on an ephemeral."""
        view = RenderableLayoutView()
        view._ephemeral = True
        view._message = MagicMock()
        view._message.edit = AsyncMock(side_effect=_http_error(500))
        forget_screen(view)

        with pytest.raises(discord.HTTPException):
            await view.refresh()


class TestArmingRetriesWhileTheTokenLives:
    """A dropped arming edit keeps retrying, the way a rate-limited one does.

    ``_handle_rate_limit`` queues a successor, so a 429 during arming heals
    itself. A transport failure carries no retry-after and took a short fixed
    window instead, and the deferred render that fired on that window did not
    look at whether its own edit landed. Two consecutive drops inside the
    90-second arming budget therefore ended the chain and left the panel
    frozen with no Continue button on it.
    """

    async def test_a_second_dropped_arming_edit_queues_another_attempt(self):
        class _View(RenderableLayoutView):
            auto_continue_button = True

        view = _View(interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock(side_effect=aiohttp.ClientOSError(104, "reset"))
        await arm(view)
        forget_screen(view)  # as an arming edit that did not land leaves it

        queued = []
        view._queue_deferred_refresh = lambda wait: queued.append(wait)

        await view._deferred_refresh(0)

        assert queued == [5.0], "the armed branch must re-queue while the token can still edit"

    async def test_a_landed_arming_edit_ends_the_chain(self):
        class _View(RenderableLayoutView):
            auto_continue_button = True

        view = _View(interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        await arm(view)
        forget_screen(view)  # as an arming edit that did not land leaves it

        queued = []
        view._queue_deferred_refresh = lambda wait: queued.append(wait)

        await view._deferred_refresh(0)

        assert queued == []

    async def test_an_expired_token_ends_the_chain(self):
        """Past the cliff the edit answers 401, which does not set the flag."""

        class _View(RenderableLayoutView):
            auto_continue_button = True

        view = _View(interaction=_make_interaction())
        view._ephemeral = True
        view._message = MagicMock()
        view._message.edit = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(status=401), "expired")
        )
        await arm(view)
        forget_screen(view)  # as an arming edit that did not land leaves it

        queued = []
        view._queue_deferred_refresh = lambda wait: queued.append(wait)

        await view._deferred_refresh(0)

        assert queued == [], "a dead token must not spin a retry loop"

    @pytest.mark.parametrize("seam", ["arming", "retry"])
    async def test_a_server_error_queues_another_attempt(self, seam):
        """A 5xx carries no retry-after either, and ended the chain at the
        first one: logged at DEBUG, with the panel left frozen."""

        class _View(RenderableLayoutView):
            auto_continue_button = True

        view = _View(interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock(side_effect=_http_error(503))
        queued = []
        view._queue_deferred_refresh = lambda wait: queued.append(wait)

        if seam == "arming":
            await view._arm_continue_button()
        else:
            await arm(view)
            forget_screen(view)  # as an arming edit that did not land leaves it
            await view._deferred_refresh(0)

        assert queued == [5.0]

    @pytest.mark.parametrize("seam", ["arming", "retry"])
    async def test_a_client_error_on_the_arming_edit_ends_the_chain(self, seam):
        class _View(RenderableLayoutView):
            auto_continue_button = True

        view = _View(interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock(side_effect=_http_error(403))
        queued = []
        view._queue_deferred_refresh = lambda wait: queued.append(wait)

        if seam == "arming":
            await view._arm_continue_button()
        else:
            await arm(view)
            forget_screen(view)  # as an arming edit that did not land leaves it
            with pytest.raises(discord.HTTPException):
                await view._deferred_refresh(0)

        assert queued == []


class _ArmedSource(RenderableLayoutView):
    """Ephemeral sender with the handoff engaged and the arming point ~1s out
    (``900 - 899``), so a destination timer fires within a short test sleep.
    """

    auto_continue_button = True
    continue_warning_seconds = 899


class _DeclinedSource(RenderableLayoutView):
    """Ephemeral sender with the handoff pinned off. The send still stamps
    the arming deadline -- the token clock is a fact about the message.
    """

    auto_continue_button = False
    continue_warning_seconds = 899


class TestHandoffPolicyAcrossNavigation:
    """``auto_continue_button`` holds on navigation destinations in both
    polarities. The arming deadline is stamped at every ephemeral send (it
    records the message's token clock, not the policy), so the post-commit
    gate can honor the destination's own flag against it: an explicit
    ``False`` stays off even when the source armed, an explicit ``True``
    engages even when the source declined, and a ``None`` push destination
    inherits the immediate source's effective policy, carried on the
    private ``_refresh_handoff_resolved`` -- the declaration itself never
    changes. The inheritance is push-only; ``TestHandoffPolicyOnPop``
    covers the pop direction, where the restored view resumes its own
    resolution instead.
    """

    @staticmethod
    async def _push_to(source_cls, dest_cls):
        source = source_cls(interaction=_make_interaction(user_id=1), user_id=1, guild_id=2)
        await source.send(ephemeral=True)
        destination = await source.push(
            dest_cls, interaction=_make_interaction(user_id=1, guild_id=2)
        )
        destination._message = MagicMock()
        destination._message.edit = AsyncMock()
        return destination

    async def test_a_pinned_off_destination_is_not_armed_by_an_armed_source(self):
        armed = []

        class _PinnedOff(RenderableLayoutView):
            auto_continue_button = False

            async def _arm_continue_button(self):
                armed.append(True)

        dest = await self._push_to(_ArmedSource, _PinnedOff)
        assert dest._ephemeral_arm_deadline is not None
        await asyncio.sleep(1.3)

        assert armed == []

    async def test_a_pinned_on_destination_is_armed_by_an_armed_source(self):
        armed = []

        class _PinnedOn(RenderableLayoutView):
            auto_continue_button = True

            async def _arm_continue_button(self):
                armed.append(True)

        await self._push_to(_ArmedSource, _PinnedOn)
        await until(lambda: armed, interval=0.01)

        assert armed == [True]

    async def test_an_unset_destination_inherits_an_armed_source(self):
        armed = []

        class _Derived(RenderableLayoutView):
            async def _arm_continue_button(self):
                armed.append(True)

        assert _Derived.auto_continue_button is None
        dest = await self._push_to(_ArmedSource, _Derived)
        # The inherited decision rides the private resolution field so the
        # next hop and a rollback re-arm read policy, never deadline
        # presence. The declaration is the author's and stays untouched.
        assert dest.auto_continue_button is None
        assert dest._refresh_handoff_resolved is True
        await until(lambda: armed, interval=0.01)

        assert armed == [True]

    async def test_a_pinned_on_destination_is_armed_by_a_declined_source(self):
        """The other polarity of the pinned-off guarantee. Fails on any tree
        where a declined send skips the deadline stamp: there is then no
        clock for the destination's ``True`` to arm against.
        """
        armed = []

        class _PinnedOn(RenderableLayoutView):
            auto_continue_button = True

            async def _arm_continue_button(self):
                armed.append(True)

        dest = await self._push_to(_DeclinedSource, _PinnedOn)
        assert dest._ephemeral_arm_deadline is not None
        await until(lambda: armed, interval=0.01)

        assert armed == [True]

    async def test_a_pinned_off_destination_stays_off_after_a_declined_source(self):
        armed = []

        class _PinnedOff(RenderableLayoutView):
            auto_continue_button = False

            async def _arm_continue_button(self):
                armed.append(True)

        dest = await self._push_to(_DeclinedSource, _PinnedOff)
        # The clock is carried even here: presence records the token window,
        # not the policy.
        assert dest._ephemeral_arm_deadline is not None
        await asyncio.sleep(1.3)

        assert armed == []

    async def test_an_unset_destination_inherits_a_declined_source(self):
        armed = []

        class _Derived(RenderableLayoutView):
            async def _arm_continue_button(self):
                armed.append(True)

        assert _Derived.auto_continue_button is None
        dest = await self._push_to(_DeclinedSource, _Derived)
        assert dest._ephemeral_arm_deadline is not None
        assert dest.auto_continue_button is None
        assert dest._refresh_handoff_resolved is False
        await asyncio.sleep(1.3)

        assert armed == []

    async def test_a_declined_decision_survives_two_unset_hops(self):
        """The carried resolution is what takes the decision past the first
        hop: a second ``None`` destination inherits from the first's
        ``_refresh_handoff_resolved``, while both declarations stay ``None``.
        Without the carry, the second hop would find no policy anywhere and
        fall back to the carried clock, arming a chain whose send declined.
        """
        armed = []

        class _Mid(RenderableLayoutView):
            pass

        class _Deep(RenderableLayoutView):
            async def _arm_continue_button(self):
                armed.append(True)

        mid = await self._push_to(_DeclinedSource, _Mid)
        deep = await mid.push(_Deep, interaction=_make_interaction(user_id=1, guild_id=2))
        deep._message = MagicMock()
        deep._message.edit = AsyncMock()
        assert mid.auto_continue_button is None
        assert deep.auto_continue_button is None
        assert deep._refresh_handoff_resolved is False
        await asyncio.sleep(1.3)

        assert armed == []

    async def test_an_engaged_decision_survives_two_unset_hops(self):
        """The engaged polarity of the two-hop carry. The mid view's own
        in-window ``timeout`` shows navigation inherits the source's
        resolution rather than re-deriving at the destination.
        """

        class _Src(RenderableLayoutView):
            timeout = None

        class _Mid(RenderableLayoutView):
            timeout = 300

        class _Deep(RenderableLayoutView):
            pass

        src = _Src(interaction=_make_interaction(user_id=1), user_id=1, guild_id=2)
        await src.send(ephemeral=True)
        mid = await src.push(_Mid, interaction=_make_interaction(user_id=1, guild_id=2))
        deep = await mid.push(_Deep, interaction=_make_interaction(user_id=1, guild_id=2))
        try:
            assert mid.auto_continue_button is None
            assert deep.auto_continue_button is None
            assert mid._refresh_handoff_resolved is True
            assert deep._refresh_handoff_resolved is True
            # The carried decision holds a live timer on the deepest hop.
            await until(lambda: len(refresh_timers(deep)) == 1)
        finally:
            deep.task_manager.cancel_tasks(deep.id)

    async def test_an_unresolved_chain_keeps_the_carried_deadline_behavior(self):
        """A deadline stamped outside the send pipeline (no resolved flag
        anywhere on the chain) keeps the presence behavior: with no policy
        to consult, the carried clock arms.
        """
        armed = []

        class _Derived(RenderableLayoutView):
            async def _arm_continue_button(self):
                armed.append(True)

        source = RenderableLayoutView(
            interaction=_make_interaction(user_id=1), user_id=1, guild_id=2
        )
        await source.send()
        source._message = MagicMock()
        source._message.edit = AsyncMock()
        source._ephemeral = True
        source._ephemeral_arm_deadline = time.monotonic() - 5
        dest = await source.push(_Derived, interaction=_make_interaction(user_id=1, guild_id=2))
        dest._message = MagicMock()
        dest._message.edit = AsyncMock()
        await until(lambda: armed, interval=0.01)

        assert armed == [True]


# // ========================================( Handoff Policy on Pop )======================================== // #


class TestHandoffPolicyOnPop:
    """Policy inheritance flows down a navigation chain, never back up it.

    A push destination with no answer of its own adopts the source's
    effective policy; a popped-to view resumes the resolution it held when
    it was pushed away from, handed back through the nav-stack entry. The
    departing child's declaration therefore never reaches the restored
    view: a derived engagement survives a round trip through a pinned-off
    child, a pinned parent's declaration stands untouched in both
    polarities, and a view that held no policy comes back holding none.
    """

    @staticmethod
    async def _round_trip(root_cls, child_cls):
        root = root_cls(interaction=_make_interaction(user_id=1), user_id=1, guild_id=2)
        await root.send(ephemeral=True)
        child = await root.push(child_cls, interaction=_make_interaction(user_id=1, guild_id=2))
        child._message = MagicMock()
        child._message.edit = AsyncMock()
        popped = await child.pop(interaction=_make_interaction(user_id=1, guild_id=2))
        assert popped is not None
        popped._message = MagicMock()
        popped._message.edit = AsyncMock()
        return child, popped

    async def test_pop_from_a_pinned_off_child_resumes_a_derived_engagement(self):
        """The freezing shape: a root whose ``None`` declaration derived
        "engaged" at its ephemeral send pushes into a child pinning the
        handoff off, then pops back. The restored root resumes its own
        resolution (the child's ``False`` does not flow up), so the
        post-commit gate schedules its timer against the carried deadline
        rather than leaving the panel frozen at the token cliff.
        """
        armed = []

        class _Root(RenderableLayoutView):
            timeout = None  # the send derives the handoff engaged
            continue_warning_seconds = 899  # arm deadline = send + ~1s

            async def _arm_continue_button(self):
                armed.append(True)

        class _PinnedOffChild(RenderableLayoutView):
            auto_continue_button = False

        _, popped = await self._round_trip(_Root, _PinnedOffChild)
        try:
            # The post-commit gate is the seam under test: it reads the
            # restored resolution, so its decision is visible before any
            # sleep -- declaration untouched, resumed resolution engaged,
            # timer scheduled.
            assert popped.auto_continue_button is None
            assert popped._refresh_handoff_resolved is True
            assert popped._refresh_handoff is True
            await until(lambda: len(refresh_timers(popped)) == 1)

            await until(lambda: armed, interval=0.01)
            assert armed == [True]
        finally:
            popped.task_manager.cancel_tasks(popped.id)

    async def test_pop_from_an_unset_child_keeps_the_engagement(self):
        """The control cell: an unset child inherits the engagement on the
        way down, and the pop hands the root back its own resolution. Both
        directions agree, so the round trip changes nothing.
        """
        armed = []

        class _Root(RenderableLayoutView):
            timeout = None
            continue_warning_seconds = 899

            async def _arm_continue_button(self):
                armed.append(True)

        class _UnsetChild(RenderableLayoutView):
            pass

        child, popped = await self._round_trip(_Root, _UnsetChild)
        try:
            assert child._refresh_handoff_resolved is True  # inherited on push
            assert popped._refresh_handoff_resolved is True  # resumed on pop
            await until(lambda: len(refresh_timers(popped)) == 1)

            await until(lambda: armed, interval=0.01)
            assert armed == [True]
        finally:
            popped.task_manager.cancel_tasks(popped.id)

    async def test_a_pinned_on_parent_acquires_no_resolution_from_the_child(self):
        """A declared parent needs no hand-back (the declaration rides the
        class through reconstruction) and must not pick up a resolution
        record it never made. The restored view arms on its own ``True``
        with the resolution still unset.
        """
        armed = []

        class _Root(RenderableLayoutView):
            auto_continue_button = True
            continue_warning_seconds = 899

            async def _arm_continue_button(self):
                armed.append(True)

        class _PinnedOffChild(RenderableLayoutView):
            auto_continue_button = False

        _, popped = await self._round_trip(_Root, _PinnedOffChild)
        try:
            assert popped._refresh_handoff is True  # the declaration decides
            assert popped._refresh_handoff_resolved is None
            await until(lambda: len(refresh_timers(popped)) == 1)

            await until(lambda: armed, interval=0.01)
            assert armed == [True]
        finally:
            popped.task_manager.cancel_tasks(popped.id)

    async def test_a_pinned_off_parent_stays_off_after_pop(self):
        """The other polarity: the parent's own ``False`` declaration
        decides at the post-commit gate, and the engaged child's ``True``
        does not flow up any more than a ``False`` does. Nothing arms.
        """

        class _Root(RenderableLayoutView):
            auto_continue_button = False
            continue_warning_seconds = 899

        class _PinnedOnChild(RenderableLayoutView):
            auto_continue_button = True

        _, popped = await self._round_trip(_Root, _PinnedOnChild)
        try:
            assert popped._refresh_handoff is False
            assert popped._refresh_handoff_resolved is None
            for _ in range(3):
                await asyncio.sleep(0)
            assert popped.task_manager.get_task_count(popped.id) == 0
            assert not popped._handoff_still_owed(popped._ephemeral_arm_deadline)
        finally:
            popped.task_manager.cancel_tasks(popped.id)

    async def test_a_parent_with_no_policy_does_not_acquire_the_childs(self):
        """A chain whose deadline was stamped outside the send pipeline has
        no resolution anywhere, so the presence fallback governs it.
        Popping back from a pinned-off child leaves the restored view
        unresolved rather than adopting the child's ``False``, and the
        carried clock still arms.
        """
        armed = []

        class _Root(RenderableLayoutView):
            async def _arm_continue_button(self):
                armed.append(True)

        class _PinnedOffChild(RenderableLayoutView):
            auto_continue_button = False

        root = _Root(interaction=_make_interaction(user_id=1), user_id=1, guild_id=2)
        await root.send()
        root._message = MagicMock()
        root._message.edit = AsyncMock()
        root._ephemeral = True
        root._ephemeral_arm_deadline = time.monotonic() + 0.5
        child = await root.push(
            _PinnedOffChild, interaction=_make_interaction(user_id=1, guild_id=2)
        )
        child._message = MagicMock()
        child._message.edit = AsyncMock()
        popped = await child.pop(interaction=_make_interaction(user_id=1, guild_id=2))
        assert popped is not None
        popped._message = MagicMock()
        popped._message.edit = AsyncMock()
        try:
            assert popped.auto_continue_button is None
            assert popped._refresh_handoff_resolved is None
            await until(lambda: len(refresh_timers(popped)) == 1)

            await until(lambda: armed, interval=0.01)
            assert armed == [True]
        finally:
            popped.task_manager.cancel_tasks(popped.id)


class _HeldClick(StatefulLayoutView):
    """A private panel whose one button waits on ``before``, renders, then waits on ``after``."""

    auto_continue_button = True
    label = "one"

    def build_ui(self):
        self.clear_items()
        self.add_item(TextDisplay(self.label))
        self.add_item(ActionRow(StatefulButton(label="go", custom_id="go", callback=self._go)))

    async def _go(self, interaction):
        await self.before.wait()
        self.label = "two"
        self.build_ui()
        await self.refresh()
        await self.after.wait()


async def _clicked(cls=_HeldClick, *, rendered_first=False):
    """Send ``cls`` privately and start a click on its button; returns the view, click, and task.

    The command was run a minute before the click, as a real one is, so the click's token
    outlives the send's whatever the clock's resolution (before 3.13 the Windows clock moves
    in 15.6 ms steps, and two reads in one step gave both tokens the same end).
    """
    command = _make_interaction(user_id=1)
    command.created_at = discord.utils.utcnow() - datetime.timedelta(seconds=60)
    view = cls(interaction=command)
    view.before, view.after = asyncio.Event(), asyncio.Event()
    if rendered_first:
        view.before.set()
    await view.send(ephemeral=True)
    click = _make_interaction(user_id=1, message=view._message)
    button = next(i for i in view.walk_children() if getattr(i, "custom_id", None) == "go")
    task = asyncio.create_task(view._scheduled_task(button, click))
    for _ in range(20):
        await asyncio.sleep(0)
    return view, click, task


class TestTheDeadlineWaitsForAClickInFlight:
    """The deadline timer never arms or times out a panel under a click still being handled.

    A click answered with an update moves the deadline the moment it is
    answered, not when its callback ends; one not answered yet is waited for
    while it still can be.
    """

    async def test_a_click_answered_before_the_deadline_moves_it(self):
        view, click, task = await _clicked(rendered_first=True)
        deadline = view._ephemeral_arm_deadline
        try:
            # The click's render has answered it; its callback is still running.
            assert click.response.edit_message.await_count == 1
            view._arm_when_due(deadline)
            for _ in range(20):
                await asyncio.sleep(0)

            assert view._continue_armed is False
            assert view._handle is click
            assert view._ephemeral_arm_deadline != deadline
        finally:
            view.after.set()
            await asyncio.wait_for(task, 5)
            view.task_manager.cancel_tasks(view.id)

    async def test_a_click_not_answered_yet_puts_the_arming_off(self):
        view, click, task = await _clicked()
        deadline = view._ephemeral_arm_deadline
        try:
            view._arm_when_due(deadline)
            for _ in range(20):
                await asyncio.sleep(0)
            assert view._continue_armed is False

            view.before.set()
            for _ in range(20):
                await asyncio.sleep(0)
            # The timer it put off fires once the click can no longer be answered.
            view._arm_when_due(deadline)
            for _ in range(20):
                await asyncio.sleep(0)

            # The click's own render showed the panel, and its token moved the deadline.
            assert view._continue_armed is False
            assert "two" in _texts(view)
            assert view._handle is click
            assert view._ephemeral_arm_deadline != deadline
        finally:
            view.before.set()
            view.after.set()
            await asyncio.wait_for(task, 5)
            view.task_manager.cancel_tasks(view.id)

    async def test_a_slow_click_the_backstop_answered_is_taken_at_the_deadline(self):
        class _Slow(_HeldClick):
            auto_defer_delay = 0.05

        view, click, task = await _clicked(_Slow)
        deadline = view._ephemeral_arm_deadline
        try:
            await until(lambda: click.response.is_done())
            assert view._handle is not click

            view._arm_when_due(deadline)
            for _ in range(20):
                await asyncio.sleep(0)

            assert view._continue_armed is False
            assert view._handle is click
            view.before.set()
            view.after.set()
            await asyncio.wait_for(task, 5)
            assert "two" in _texts(view)
        finally:
            view.before.set()
            view.after.set()
            view.task_manager.cancel_tasks(view.id)

    async def test_an_edit_made_elsewhere_goes_through_a_click_still_running(self):
        class _Slow(_HeldClick):
            auto_defer_delay = 0.05

        view, click, task = await _clicked(_Slow)
        try:
            await until(lambda: click.response.is_done())
            assert view._handle is not click

            assert view._message_edit() == click.edit_original_response
            assert view._handle is click
        finally:
            view.before.set()
            view.after.set()
            await asyncio.wait_for(task, 5)
            view.task_manager.cancel_tasks(view.id)

    async def test_a_view_declining_the_handoff_is_not_timed_out_under_a_click(self):
        class _Declining(_HeldClick):
            auto_continue_button = False

            def __init__(self, **kwargs):
                super().__init__(timeout=600, **kwargs)

        view, click, task = await _clicked(_Declining)
        deadline = view._ephemeral_arm_deadline
        try:
            view._arm_when_due(deadline)
            for _ in range(20):
                await asyncio.sleep(0)
            assert view.is_finished() is False

            view.before.set()
            view.after.set()
            await asyncio.wait_for(task, 5)
            assert view._torn_down() is False
            assert view._handle is click
        finally:
            view.before.set()
            view.after.set()
            view.task_manager.cancel_tasks(view.id)

    async def test_a_declining_view_takes_a_click_answered_before_the_deadline(self):
        class _Declining(_HeldClick):
            auto_continue_button = False

            def __init__(self, **kwargs):
                super().__init__(timeout=600, **kwargs)

        view, click, task = await _clicked(_Declining, rendered_first=True)
        deadline = view._ephemeral_arm_deadline
        try:
            view._arm_when_due(deadline)
            for _ in range(20):
                await asyncio.sleep(0)

            assert view.is_finished() is False
            assert view._handle is click
        finally:
            view.after.set()
            await asyncio.wait_for(task, 5)
            view.task_manager.cancel_tasks(view.id)

    async def test_an_arming_under_way_stands_down_for_a_click_answered_meanwhile(self):
        view, click, task = await _clicked(rendered_first=True)
        try:
            await view._arm_continue_button()

            assert view._continue_armed is False
            assert view._handle is click
        finally:
            view.after.set()
            await asyncio.wait_for(task, 5)
            view.task_manager.cancel_tasks(view.id)

    async def test_an_arming_under_way_waits_for_a_click_not_answered_yet(self):
        view, click, task = await _clicked()
        try:
            await view._arm_continue_button()

            assert view._continue_armed is False
        finally:
            view.before.set()
            view.after.set()
            await asyncio.wait_for(task, 5)
            view.task_manager.cancel_tasks(view.id)

    async def test_a_slow_submission_the_backstop_answered_is_taken_at_the_deadline(self):
        from cascadeui import Modal, TextInput

        class _Quick(Modal):
            auto_defer_delay = 0.05

        view, _, task = await _clicked(rendered_first=True)
        view.after.set()
        await asyncio.wait_for(task, 5)
        gate = asyncio.Event()

        async def saved(interaction, values):
            await gate.wait()

        modal = _Quick(title="Edit", inputs=[TextInput(label="Name")], callback=saved)
        await view.open_modal(_make_interaction(user_id=1, message=view._message), modal)
        submission = _make_interaction(user_id=1, message=view._message)
        submission.type = discord.InteractionType.modal_submit
        payload = [{"type": 18, "component": {"type": 4, "custom_id": "input_name", "value": "x"}}]
        submitted = asyncio.create_task(modal._scheduled_task(submission, payload, {}))
        deadline = view._ephemeral_arm_deadline
        try:
            await until(lambda: submission.response.is_done())
            assert view._handle is not submission

            view._arm_when_due(deadline)
            for _ in range(20):
                await asyncio.sleep(0)

            assert view._continue_armed is False
            assert view._handle is submission
        finally:
            gate.set()
            await asyncio.wait_for(submitted, 5)
            view.task_manager.cancel_tasks(view.id)

    async def test_a_slow_modal_render_the_backstop_answered_is_taken_at_the_deadline(self):
        class _Slow(_HeldClick):
            auto_defer_delay = 0.05

        view, _, task = await _clicked(_Slow, rendered_first=True)
        view.after.set()
        await asyncio.wait_for(task, 5)
        gate = asyncio.Event()
        submission = _make_interaction(user_id=1, message=view._message)
        submission.type = discord.InteractionType.modal_submit
        rendering = asyncio.create_task(view._render_as_answer(submission, gate.wait, MagicMock()))
        deadline = view._ephemeral_arm_deadline
        try:
            await until(lambda: submission.response.is_done())
            assert view._handle is not submission

            view._arm_when_due(deadline)
            for _ in range(20):
                await asyncio.sleep(0)

            assert view._continue_armed is False
            assert view._handle is submission
        finally:
            gate.set()
            await asyncio.wait_for(rendering, 5)
            view.task_manager.cancel_tasks(view.id)

    async def test_a_go_to_submission_becomes_the_handle(self):
        from cascadeui import PaginatedLayoutView

        view = PaginatedLayoutView(
            pages=[f"page {i}" for i in range(8)], interaction=_make_interaction(user_id=1)
        )
        view.auto_continue_button = True
        await view.send(ephemeral=True)
        try:
            goto = next(
                i
                for i in view.walk_children()
                if isinstance(i, Button) and "goto" in (i.custom_id or "")
            )
            click = _make_interaction(user_id=1, message=view._message)
            await view._scheduled_task(goto, click)
            modal = click.response.send_modal.await_args.args[0]
            submission = _make_interaction(user_id=1, message=view._message)
            submission.type = discord.InteractionType.modal_submit
            modal.page_input._value = "5"

            await modal.on_submit(submission)

            assert view.current_page == 4
            assert view._handle is submission
        finally:
            view.task_manager.cancel_tasks(view.id)


class TestAContinueKeepsItsClick:
    """A Continue reaches the message through its own click, whatever happens to its render."""

    async def test_a_continue_whose_render_stalls_is_sent_again_through_the_click(self):
        class _View(RenderableLayoutView):
            auto_continue_button = True
            auto_defer_delay = 1.0

        view = await _armed(_View)
        message = view._message
        # The person comes back after the send's token has expired.
        view._token_expires = time.monotonic() - 1
        message.edit = AsyncMock(
            side_effect=discord.HTTPException(
                MagicMock(status=401, reason="x"),
                {"code": 50027, "message": "Invalid Webhook Token"},
            )
        )
        click = _make_interaction(user_id=1, message=message)
        answer = click.response.edit_message.side_effect

        async def slow(*args, **kwargs):
            await asyncio.sleep(0.8)
            answer(*args, **kwargs)

        click.response.edit_message = AsyncMock(side_effect=slow)
        click.edit_original_response = AsyncMock(return_value=message)
        try:
            await asyncio.wait_for(view._scheduled_task(_continue_button(view), click), 10)

            assert view._continue_armed is False
            click.edit_original_response.assert_awaited()
            message.edit.assert_not_awaited()
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_press_on_a_screen_still_showing_the_button_gets_the_panel(self):
        class _View(RenderableLayoutView):
            auto_continue_button = True

        view = await _armed(_View)
        button = _continue_button(view)
        first = _make_interaction(user_id=1, message=view._message)
        second = _make_interaction(user_id=1, message=view._message)
        try:
            await view._scheduled_task(button, first)
            assert view._continue_armed is False

            await view._scheduled_task(button, second)

            second.response.edit_message.assert_awaited_once()
            assert second.response.edit_message.await_args.kwargs["view"] is view
            assert view._continue_armed is False
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_raise_after_the_resume_landed_reaches_on_error(self):
        errors, failures = [], []

        class _View(StatefulLayoutView):
            auto_continue_button = True
            fail = False

            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("panel"))

            async def on_state_changed(self, state):
                await super().on_state_changed(state)
                if self.fail:
                    raise RuntimeError("audit log write failed")

            async def on_error(self, interaction, error, item):
                errors.append(type(error))

            async def on_continue_failure(self, interaction, error=None):
                failures.append(error)

        view = await _armed(_View)
        view.fail = True
        click = _make_interaction(user_id=1, message=view._message)
        try:
            await view._scheduled_task(_continue_button(view), click)

            assert click.response.edit_message.await_args.kwargs["view"] is view
            assert view._continue_armed is False
            assert _texts(view) == ["panel"]
            assert errors == [RuntimeError]
            assert failures == []
        finally:
            view.task_manager.cancel_tasks(view.id)


class _Reposted(StatefulLayoutView):
    """A private panel with a button that redraws it and one that sends it again."""

    auto_continue_button = True

    def build_ui(self):
        self.clear_items()
        self.add_item(TextDisplay("panel"))
        self.add_item(
            ActionRow(
                StatefulButton(label="go", custom_id="go", callback=self._go),
                StatefulButton(label="again", custom_id="again", callback=self._again),
            )
        )

    async def _go(self, interaction):
        await self.refresh()

    async def _again(self, interaction):
        await self.send(ephemeral=True)


class TestASendPastTheCommandsToken:
    """A panel sent again after its command's fifteen minutes posts through a click.

    The command's token stops working at fifteen minutes, so a panel kept open
    by clicks, or resumed by Continue, failed with 401 when sent again.
    """

    @staticmethod
    def _button(view, custom_id):
        return next(i for i in view.walk_children() if getattr(i, "custom_id", None) == custom_id)

    async def _sent_again(self, command_age, from_click=True):
        command = _make_interaction(user_id=1)
        view = _Reposted(interaction=command)
        await view.send(ephemeral=True)
        used = _make_interaction(user_id=1, message=view._message)
        await view._scheduled_task(self._button(view, "go"), used)
        assert view._handle is used
        command.created_at = discord.utils.utcnow() - datetime.timedelta(minutes=command_age)
        again = _make_interaction(user_id=1, message=view._message)
        if from_click:
            await view._scheduled_task(self._button(view, "again"), again)
        else:
            await view.send(ephemeral=True)
        return view, command, used, again

    async def test_it_posts_through_the_newest_click_that_reaches_the_panel(self):
        """Sent outside a click, the panel goes through the click that last updated it."""
        from cascadeui.utils.responses import _token_expiry

        view, command, used, _ = await self._sent_again(20, from_click=False)
        try:
            assert used.followup.send.await_count == 1
            assert command.followup.send.await_count == 0
            # The Continue counts from the token that posted the panel.
            assert abs(view._token_expires - _token_expiry(used)) < 1
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_the_click_being_handled_comes_before_an_older_one(self):
        """Its token is the newest, so the new panel has the full fifteen minutes."""
        view, command, used, again = await self._sent_again(20)
        try:
            assert again.followup.send.await_count == 1
            assert used.followup.send.await_count == 0
            assert command.followup.send.await_count == 0
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_one_sent_while_the_command_works_posts_through_the_command(self):
        view, command, used, _ = await self._sent_again(5)
        try:
            assert command.followup.send.await_count == 1
            assert used.followup.send.await_count == 0
        finally:
            view.task_manager.cancel_tasks(view.id)


class TestAnExpiredTokenNeverReadsAsWorking:
    @pytest.mark.parametrize("uptime", [65_000.123, 131_000.123, 262_000.123])
    async def test_its_expiry_is_not_past_the_clock(self, monkeypatch, uptime):
        """Fifteen minutes added to the clock and taken off again can round to just past
        it, as a host's uptime nears a power of two seconds. Windows before Python 3.13
        reads the same clock value twice, so an expired command's token was used."""
        from cascadeui.utils import responses

        command = _make_interaction(user_id=1)
        command.created_at = discord.utils.utcnow() - datetime.timedelta(minutes=20)
        for step in range(50):
            now = uptime + step * 0.0157
            monkeypatch.setattr(responses.time, "monotonic", lambda: now)
            expires = responses._token_expiry(command)
            monkeypatch.undo()
            assert expires <= now


class TestASendWithNoTokenLeft:
    """Past the command's fifteen minutes with no click reaching the panel.

    A click on the panel being handled is acknowledged first and the send
    posts through it; with none, a private send raises rather than going out
    publicly or failing with 401.
    """

    @staticmethod
    def _button(view, custom_id):
        return next(i for i in view.walk_children() if getattr(i, "custom_id", None) == custom_id)

    async def _sent_long_ago(self):
        command = _make_interaction(user_id=1)
        view = _Reposted(interaction=command)
        await view.send(ephemeral=True)
        command.created_at = discord.utils.utcnow() - datetime.timedelta(minutes=20)
        return view, command

    async def test_it_posts_through_the_click_being_handled(self):
        view, command = await self._sent_long_ago()
        again = _make_interaction(user_id=1, message=view._message)
        try:
            await view._scheduled_task(self._button(view, "again"), again)
            assert again.followup.send.await_count == 1
            assert command.followup.send.await_count == 0
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_the_message_left_is_closed_through_that_click(self):
        view, command = await self._sent_long_ago()
        left = view._message
        again = _make_interaction(user_id=1, message=left)
        try:
            await view._scheduled_task(self._button(view, "again"), again)
            assert again.edit_original_response.await_count == 1
            assert left.edit.await_count == 0
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_private_send_outside_a_click_raises(self):
        view, command = await self._sent_long_ago()
        try:
            with pytest.raises(RuntimeError, match="no interaction reaches the person"):
                await view.send(ephemeral=True)
            assert command.followup.send.await_count == 0
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_a_public_send_outside_a_click_goes_out_as_before(self):
        view, command = await self._sent_long_ago()
        try:
            await view.send()
            assert command.followup.send.await_count == 1
        finally:
            view.task_manager.cancel_tasks(view.id)


class TestAContextViewSentAgainPastItsToken:
    """A view built with ``context=`` follows the same rule as one built with ``interaction=``.

    discord.py's ``Context.send`` posts to the channel, publicly, once the
    command's interaction has expired.
    """

    async def test_it_posts_privately_through_the_newest_click(self, monkeypatch):
        from discord.ext import commands
        from discord.ext.commands.view import StringView

        channel_posts = []

        async def channel_send(self, *args, **kwargs):
            channel_posts.append(kwargs)
            raise AssertionError("posted to the channel")

        monkeypatch.setattr(discord.abc.Messageable, "send", channel_send)
        command = _make_interaction(user_id=1)
        command.type = discord.InteractionType.application_command
        command.is_expired = MagicMock(return_value=False)
        flip = command.response.send_message.side_effect

        def answered(*args, **kwargs):
            flip(*args, **kwargs)
            return MagicMock(resource=None)  # Context.send reads the resource

        command.response.send_message = AsyncMock(side_effect=answered)
        ctx = commands.Context(
            message=MagicMock(author=MagicMock(id=1), guild=MagicMock(id=200)),
            bot=MagicMock(spec=["user"]),
            view=StringView(""),
            interaction=command,
        )
        view = _Reposted(context=ctx)
        await view.send(ephemeral=True)
        buttons = {i.custom_id: i for i in view.walk_children() if hasattr(i, "custom_id")}
        used = _make_interaction(user_id=1, message=view._message)
        await view._scheduled_task(buttons["go"], used)
        assert view._handle is used
        command.created_at = discord.utils.utcnow() - datetime.timedelta(minutes=20)
        command.is_expired = MagicMock(return_value=True)
        again = _make_interaction(user_id=1, message=view._message)
        try:
            await view._scheduled_task(buttons["again"], again)
            assert channel_posts == []
            assert again.followup.send.await_count == 1
            assert used.followup.send.await_count == 0
        finally:
            view.task_manager.cancel_tasks(view.id)


class TestAClickThatNavigatesMovesWithThePanel:
    """The destination of a push holds the click that pushed to it until the click ends.

    Its deadline timer then adopts that click instead of arming under it.
    """

    async def test_the_click_is_held_by_the_destination_and_settles_there(self):
        gate = asyncio.Event()
        pushed = []

        class _Child(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("child"))

        class _Hub(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("hub"))
                self.add_item(
                    ActionRow(StatefulButton(label="go", custom_id="go", callback=self._go))
                )

            async def _go(self, interaction):
                pushed.append(await self.push(_Child, interaction))
                await gate.wait()  # the callback's later work

        view = _Hub(interaction=_make_interaction(user_id=1))
        await view.send(ephemeral=True)
        click = _make_interaction(user_id=1, message=view._message)
        go = next(i for i in view.walk_children() if getattr(i, "custom_id", None) == "go")
        task = asyncio.ensure_future(view._scheduled_task(go, click))
        try:
            await until(lambda: pushed, timeout=3)
            child = pushed[0]
            assert id(click) in (child._clicks_in_flight or {})
            assert not view._clicks_in_flight
            gate.set()
            await task
            assert not child._clicks_in_flight
        finally:
            gate.set()
            await task
            view.task_manager.cancel_tasks(view.id)
            if pushed:
                pushed[0].task_manager.cancel_tasks(pushed[0].id)


class TestTheArmingAClickRetimedHoldsNoClick:
    """The timer a click re-times runs in a copy of that click's context.

    The click was answered long before, so the arming and the timeout it
    starts act for no click, as every other task a click schedules does.
    """

    async def test_the_arming_refresh_sees_no_click_bound(self):
        from cascadeui.state.store import _CURRENT_INTERACTION

        seen = []

        class _Soon(_Reposted):
            # Deferred first, so the render's edit takes the click as the
            # handle, and re-times the deadline, from inside the click.
            ack_first = True
            continue_warning_seconds = 899  # the deadline comes a second after the click
            presses = 0

            def build_ui(self):
                super().build_ui()
                self.add_item(TextDisplay(f"presses: {self.presses}"))

            async def _go(self, interaction):
                self.presses += 1
                self.build_ui()
                await self.refresh()

            async def refresh(self, **kwargs):
                if self._continue_armed:
                    seen.append(_CURRENT_INTERACTION.get())
                return await super().refresh(**kwargs)

        view = _Soon(interaction=_make_interaction(user_id=1))
        await view.send(ephemeral=True)
        click = _make_interaction(user_id=1, message=view._message)
        go = next(i for i in view.walk_children() if getattr(i, "custom_id", None) == "go")
        try:
            await view._scheduled_task(go, click)
            assert view._handle is click
            await until(lambda: seen, timeout=4)

            assert seen == [None]
        finally:
            view.task_manager.cancel_tasks(view.id)


class TestASendThroughAChannelContextPastTheCommandsToken:
    """A view built with ``context=`` a channel posts there whatever its interaction's age.

    A channel needs no token, so the click is neither deferred nor posted
    through.
    """

    async def test_it_posts_to_the_channel(self):
        posts = []

        async def send(**kwargs):
            posts.append(kwargs)
            message = MagicMock(spec=discord.Message)
            message.id = 5000 + len(posts)
            message.channel = MagicMock(id=888)
            message.flags = discord.MessageFlags()
            message.edit = AsyncMock(return_value=message)
            message.delete = AsyncMock()
            return message

        class _Public(_Reposted):
            async def _again(self, interaction):
                await self.send()

        channel = MagicMock(spec=["send", "id"])
        channel.id = 888
        channel.send = send
        command = _make_interaction(user_id=1)
        command.type = discord.InteractionType.application_command
        view = _Public(context=channel, interaction=command)
        await view.send()
        command.created_at = discord.utils.utcnow() - datetime.timedelta(minutes=20)
        click = _make_interaction(user_id=1, message=view._message)
        again = next(i for i in view.walk_children() if getattr(i, "custom_id", None) == "again")
        try:
            await view._scheduled_task(again, click)
            assert len(posts) == 2
            assert click.followup.send.await_count == 0
            assert command.followup.send.await_count == 0
        finally:
            view.task_manager.cancel_tasks(view.id)


class TestAPrivateResendGoesToThePersonItWasFor:
    """Discord shows a private followup only to the person whose interaction posts it.

    Past the command's fifteen minutes, a private send goes through a token
    of the command's user: their click being handled, or their newest click
    that reaches the panel, never another person's.
    """

    async def test_another_persons_newer_click_is_not_used(self):
        class _Shared(_Reposted):
            owner_only = False

        def token_bound(message_id):
            message = MagicMock(spec=discord.InteractionMessage)
            message.id = message_id
            message.channel = None
            message.flags = discord.MessageFlags()
            message.edit = AsyncMock(return_value=message)
            message.delete = AsyncMock()
            return message

        command = _make_interaction(user_id=1)
        command.type = discord.InteractionType.application_command
        command.original_response = AsyncMock(return_value=token_bound(7001))
        view = _Shared(interaction=command)
        await view.send()
        command.created_at = discord.utils.utcnow() - datetime.timedelta(minutes=20)
        buttons = {i.custom_id: i for i in view.walk_children() if getattr(i, "custom_id", None)}
        other = _make_interaction(user_id=2, message=view._message)
        try:
            await view._scheduled_task(buttons["go"], other)
            assert view._handle is other
            asker = _make_interaction(user_id=1, message=view._message)
            await view._scheduled_task(buttons["again"], asker)
            assert asker.followup.send.await_count == 1
            assert other.followup.send.await_count == 0
        finally:
            view.task_manager.cancel_tasks(view.id)

    async def test_outside_a_click_another_persons_token_is_refused(self):
        class _Shared(_Reposted):
            owner_only = False

        command = _make_interaction(user_id=1)
        command.type = discord.InteractionType.application_command
        message = MagicMock(spec=discord.InteractionMessage)
        message.id, message.channel = 7001, None
        message.flags = discord.MessageFlags()
        message.edit = AsyncMock(return_value=message)
        command.original_response = AsyncMock(return_value=message)
        view = _Shared(interaction=command)
        await view.send()
        command.created_at = discord.utils.utcnow() - datetime.timedelta(minutes=20)
        go = next(i for i in view.walk_children() if getattr(i, "custom_id", None) == "go")
        other = _make_interaction(user_id=2, message=view._message)
        try:
            await view._scheduled_task(go, other)
            assert view._handle is other
            with pytest.raises(RuntimeError, match="no interaction reaches the person"):
                await view.send(ephemeral=True)
            assert other.followup.send.await_count == 0
        finally:
            view.task_manager.cancel_tasks(view.id)


class TestANavigationDeferOfACommandIsTakenDown:
    """The library's own public defer of a command, made by a push, is taken down before a private reply.

    Discord shows a command's first followup in place of its loading message,
    publicly.
    """

    async def test_a_private_reply_after_a_push_from_a_command_stays_private(self):
        class _Hub(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("hub"))

        class _Detail(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("detail"))

        command = _make_interaction(user_id=1)
        command.type = discord.InteractionType.application_command
        command.message = None
        done = []

        def deferred(*args, **kwargs):
            done.append(("defer", kwargs))
            command.response.is_done.return_value = True
            command.response.type = discord.InteractionResponseType.deferred_channel_message

        command.response.defer = AsyncMock(side_effect=deferred)
        command.original_response = AsyncMock(
            return_value=MagicMock(flags=discord.MessageFlags(loading=True))
        )
        command.delete_original_response = AsyncMock(side_effect=lambda: done.append("delete"))
        command.followup.send = AsyncMock(
            side_effect=lambda *a, **k: done.append(("followup", k.get("ephemeral")))
        )
        hub = _Hub(interaction=_make_interaction(user_id=1))
        await hub.send()
        detail = await hub.push(_Detail, command)
        try:
            await detail.respond(command, "Opened.", ephemeral=True)
            assert done == [("defer", {}), "delete", ("followup", True)]
        finally:
            detail.task_manager.cancel_tasks(detail.id)


class TestAContinuePressedAfterItsViewIsGone:
    """A Continue button outlasts its view when the bot restarts, or when the
    view closes after its last interaction ran out and the close cannot reach
    the message. discord.py found no item for the press and dropped it, so
    the person saw "This interaction failed" on a button that still looked
    live."""

    @staticmethod
    def _bot_store():
        bot = discord.Client(intents=discord.Intents.none())
        get_store()._wrap_view_store(bot)
        return bot._connection._view_store

    @staticmethod
    def _message_with(custom_id, *, layout=True):
        from discord.components import _component_factory
        from discord.ui import LayoutView, View

        shown = LayoutView() if layout else View()
        button = Button(label="Continue Session", custom_id=custom_id)
        shown.add_item(ActionRow(button) if layout else button)
        components = [c for c in map(_component_factory, shown.to_components()) if c]
        flags = discord.MessageFlags(components_v2=layout)
        return MagicMock(id=4242, components=components, flags=flags)

    async def _press(self, view_class, custom_id=None, *, layout=True, answered_first=False):
        from cascadeui.views._handoff import _continue_id

        custom_id = custom_id or _continue_id(view_class)
        store = self._bot_store()
        click = _make_interaction(message=self._message_with(custom_id, layout=layout))
        if answered_first:
            await click.response.defer()
            click.response.defer.reset_mock()
        store.dispatch_view(discord.ComponentType.button.value, custom_id, click)
        await asyncio.sleep(getattr(view_class, "auto_defer_delay", 0.05) + 0.1)
        await asyncio.sleep(0)
        return click

    @staticmethod
    def _sent_text(click):
        call = click.followup.send.await_args
        return call.args[0] if call.args else call.kwargs.get("content")

    async def test_arming_names_the_view_class_in_the_continue_id(self):
        from cascadeui.views._handoff import _continue_class, _continue_id

        class _Panel(StatefulLayoutView):
            auto_continue_button = True

        view = _Panel(interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        await view._arm_continue_button()

        (button,) = [i for i in view.walk_children() if isinstance(i, Button)]
        assert button.custom_id == _continue_id(_Panel)
        assert _continue_class(button.custom_id) is _Panel

    async def test_a_continue_given_its_own_custom_id_keeps_it(self):
        class _Own(StatefulLayoutView):
            auto_continue_button = True

            def build_continue_button(self):
                return StatefulButton(
                    label="Back again", custom_id="my_continue", callback=self._resume_on_continue
                )

        view = _Own(interaction=_make_interaction())
        view._message = MagicMock()
        view._message.edit = AsyncMock()
        await view._arm_continue_button()

        (button,) = [i for i in view.walk_children() if isinstance(i, Button)]
        assert button.custom_id == "my_continue"

    @pytest.mark.parametrize("refusal", ["40060", "closed-session"])
    async def test_a_press_the_library_cannot_answer_logs_below_warning(self, refusal, caplog):
        # 40060: the bot's own handler answered first. A closed session: the bot
        # is shutting down. trailing_ack logs both at DEBUG; so does this answer.
        from cascadeui.views._handoff import _continue_id

        class _Gone(StatefulLayoutView):
            auto_defer_delay = 0.05

        custom_id = _continue_id(_Gone)
        store = self._bot_store()
        click = _make_interaction(message=self._message_with(custom_id))
        if refusal == "40060":
            response = MagicMock(status=400, reason="Bad Request")
            error = discord.HTTPException(response, {"code": 40060, "message": "Already acked"})
            click.response.edit_message = AsyncMock(side_effect=error)
        else:
            click.response.edit_message = AsyncMock(side_effect=refused_by_closed_session)
        with caplog.at_level(logging.DEBUG, logger="cascadeui"):
            store.dispatch_view(discord.ComponentType.button.value, custom_id, click)
            await until(lambda: click.response.edit_message.await_count)
            for _ in range(3):
                await asyncio.sleep(0)
        assert click.response.edit_message.await_count == 1
        loud = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert not [r for r in loud if r.name.startswith("cascadeui")]

    async def test_a_press_with_no_view_greys_the_button_and_says_the_session_ended(self):
        class _Gone(StatefulLayoutView):
            auto_defer_delay = 0.05
            session_ended_message = "Run /settings again."

        click = await self._press(_Gone)

        click.response.edit_message.assert_awaited_once()
        frozen = click.response.edit_message.await_args.kwargs["view"]
        buttons = [i for i in frozen.walk_children() if isinstance(i, Button)]
        assert buttons and all(b.disabled for b in buttons)
        assert frozen.is_finished(), "a stopped copy, so discord.py does not store it"
        click.followup.send.assert_awaited_once()
        assert self._sent_text(click) == "Run /settings again."
        assert click.followup.send.await_args.kwargs.get("ephemeral") is True

    async def test_a_class_that_sends_no_session_ended_message_only_greys_the_button(self):
        class _Quiet(StatefulLayoutView):
            auto_defer_delay = 0.05
            session_ended_message = None

        click = await self._press(_Quiet)

        click.response.edit_message.assert_awaited_once()
        click.followup.send.assert_not_awaited()
        click.response.send_message.assert_not_awaited()

    @pytest.mark.parametrize("shape", ["method", "staticmethod", "inherited"])
    async def test_a_class_with_its_own_on_session_ended_only_greys_the_button(self, shape):
        # The override answers people its own way (a localized reply, an embed),
        # and no view is left to run it on, so the library sends nothing in its
        # place: the default English line would contradict it. A with_confirmation
        # prompt does the same for such a class.
        calls = []

        if shape == "staticmethod":

            class _Own(StatefulLayoutView):
                auto_defer_delay = 0.05

                @staticmethod
                async def on_session_ended(interaction):
                    calls.append(interaction)

        else:

            class _Own(StatefulLayoutView):
                auto_defer_delay = 0.05

                async def on_session_ended(self, interaction):
                    calls.append(interaction)

            if shape == "inherited":

                class _Child(_Own):
                    pass

                _Own = _Child

        click = await self._press(_Own)

        click.response.edit_message.assert_awaited_once()
        frozen = click.response.edit_message.await_args.kwargs["view"]
        assert all(b.disabled for b in frozen.walk_children() if isinstance(b, Button))
        click.followup.send.assert_not_awaited()
        click.response.send_message.assert_not_awaited()
        assert calls == [], "no view instance exists to run the override on"

    async def test_a_press_the_bot_answered_itself_is_left_alone(self):
        class _Answered(StatefulLayoutView):
            auto_defer_delay = 0.05

        click = await self._press(_Answered, answered_first=True)

        click.response.edit_message.assert_not_awaited()
        click.followup.send.assert_not_awaited()

    async def test_a_v1_continue_of_a_class_no_longer_defined_is_answered_with_the_default(self):
        click = await self._press(StatefulView, "cascadeui_continue:0000000000", layout=False)

        click.response.edit_message.assert_awaited_once()
        frozen = click.response.edit_message.await_args.kwargs["view"]
        assert not frozen._is_layout()
        assert self._sent_text(click) == StatefulView.session_ended_message

    def test_a_press_a_live_view_holds_is_not_taken(self):
        from cascadeui.state.store import StateStore
        from cascadeui.views._handoff import _continue_id

        custom_id = _continue_id(StatefulLayoutView)
        key = (discord.ComponentType.button.value, custom_id)
        click = _make_interaction(message=MagicMock(id=4242))
        live = MagicMock(view=MagicMock())
        detached = MagicMock(view=None)
        view_store = MagicMock(_views={4242: {key: live}}, _dynamic_items={})

        assert not StateStore._orphaned_continue(view_store, key[0], custom_id, click)
        view_store._views = {4242: {key: detached}}
        assert StateStore._orphaned_continue(view_store, key[0], custom_id, click)
        assert not StateStore._orphaned_continue(view_store, key[0], "rematch", click)
