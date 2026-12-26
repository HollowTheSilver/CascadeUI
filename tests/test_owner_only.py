"""Tests for interaction ownership: owner_only check on StatefulView."""

from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord
import pytest
from helpers import make_interaction as _make_interaction
from helpers import until

from cascadeui.state.singleton import get_store
from cascadeui.views.persistent import PersistentView
from cascadeui.views.view import StatefulView

# // ========================================( Owner Can Interact )======================================== // #


class TestOwnerCanInteract:
    """The view's owner passes interaction_check without rejection."""

    async def test_owner_passes_check(self):
        """The user who created the view should pass interaction_check."""
        view = StatefulView(interaction=_make_interaction(user_id=100))
        owner_interaction = _make_interaction(user_id=100)

        result = await view.interaction_check(owner_interaction)
        assert result is True

    async def test_owner_no_ephemeral_sent(self):
        """Owner interactions should not trigger a rejection message."""
        view = StatefulView(interaction=_make_interaction(user_id=100))
        owner_interaction = _make_interaction(user_id=100)

        await view.interaction_check(owner_interaction)
        owner_interaction.response.send_message.assert_not_called()


# // ========================================( Non-Owner Rejected )======================================== // #


class TestNonOwnerRejected:
    """Non-owner users are rejected with an ephemeral message."""

    async def test_non_owner_fails_check(self):
        """A different user should be rejected by interaction_check."""
        view = StatefulView(interaction=_make_interaction(user_id=100))
        other_interaction = _make_interaction(user_id=999)

        result = await view.interaction_check(other_interaction)
        assert result is False

    async def test_non_owner_gets_ephemeral(self):
        """Rejected users should receive an ephemeral message."""
        view = StatefulView(interaction=_make_interaction(user_id=100))
        other_interaction = _make_interaction(user_id=999)

        await view.interaction_check(other_interaction)
        other_interaction.response.send_message.assert_called_once_with(
            view.unauthorized_message, ephemeral=True
        )

    async def test_custom_rejection_message(self):
        """Subclasses can customize the rejection message."""

        class _CustomView(StatefulView):
            unauthorized_message = "Hands off!"

        view = _CustomView(interaction=_make_interaction(user_id=100))
        other_interaction = _make_interaction(user_id=999)

        await view.interaction_check(other_interaction)
        other_interaction.response.send_message.assert_called_once_with(
            "Hands off!", ephemeral=True
        )

    async def test_a_respond_override_naming_its_text_its_own_way_still_replies(self):
        """The library hands respond() the text positionally, so an override that names that
        parameter differently and passes it to super() gets the refusal and the error reply out;
        sent by keyword, both raised TypeError and the person saw neither."""

        class _Wrapped(StatefulView):
            async def respond(self, interaction, text=None, **kwargs):
                return await super().respond(interaction, text, **kwargs)

        view = _Wrapped(interaction=_make_interaction(user_id=100))
        refused = _make_interaction(user_id=999)
        await view.interaction_check(refused)
        refused.response.send_message.assert_called_once_with(
            view.unauthorized_message, ephemeral=True
        )

        failed = _make_interaction(user_id=100)
        await view._send_error_reply(failed)
        (embed,) = [c.kwargs["embed"] for c in failed.response.send_message.call_args_list]
        assert embed.description == view.error_message


# // ========================================( Opt-Out )======================================== // #


class TestOwnerOnlyOptOut:
    """owner_only=False allows any user to interact."""

    async def test_owner_only_false_allows_anyone(self):
        """Setting owner_only=False should let any user interact."""

        class _PublicView(StatefulView):
            owner_only = False

        view = _PublicView(interaction=_make_interaction(user_id=100))
        other_interaction = _make_interaction(user_id=999)

        result = await view.interaction_check(other_interaction)
        assert result is True

    async def test_opt_out_no_message_sent(self):
        """With owner_only=False, no rejection message should be sent."""

        class _PublicView(StatefulView):
            owner_only = False

        view = _PublicView(interaction=_make_interaction(user_id=100))
        other_interaction = _make_interaction(user_id=999)

        await view.interaction_check(other_interaction)
        other_interaction.response.send_message.assert_not_called()


# // ========================================( PersistentView Default )======================================== // #


class TestPersistentViewDefault:
    """PersistentView defaults to owner_only=False."""

    async def test_persistent_view_allows_anyone(self):
        """PersistentView defaults to owner_only=False."""

        class _Panel(PersistentView):
            pass

        assert _Panel.owner_only is False

    async def test_persistent_view_any_user_passes(self):
        """Any user should be able to interact with a PersistentView."""

        class _Panel(PersistentView):
            pass

        view = _Panel(
            interaction=_make_interaction(user_id=100),
            persistence_key="test_panel",
        )
        other_interaction = _make_interaction(user_id=999)

        result = await view.interaction_check(other_interaction)
        assert result is True


# // ========================================( None user_id )======================================== // #


class TestNoneUserId:
    """Views with user_id=None skip ownership checks entirely."""

    async def test_none_user_id_skips_check(self):
        """Views with no user_id (e.g. restored) should skip ownership check."""
        view = StatefulView()  # No context or interaction: user_id is None
        assert view.user_id is None

        other_interaction = _make_interaction(user_id=999)
        result = await view.interaction_check(other_interaction)
        assert result is True

    async def test_none_user_id_no_message(self):
        """No rejection message when user_id is None."""
        view = StatefulView()
        other_interaction = _make_interaction(user_id=999)

        await view.interaction_check(other_interaction)
        other_interaction.response.send_message.assert_not_called()


# // ========================================( Allowed Users )======================================== // #


class TestAllowedUsers:
    """allowed_users set gates interaction access independently of owner_only."""

    async def test_allowed_user_passes(self):
        """A user in allowed_users should pass interaction_check."""
        view = StatefulView(interaction=_make_interaction(user_id=100))
        view.allowed_users = {100, 200}

        result = await view.interaction_check(_make_interaction(user_id=200))
        assert result is True

    async def test_non_allowed_user_rejected(self):
        """A user not in allowed_users should be rejected."""
        view = StatefulView(interaction=_make_interaction(user_id=100))
        view.allowed_users = {100, 200}

        result = await view.interaction_check(_make_interaction(user_id=999))
        assert result is False

    async def test_non_allowed_gets_ephemeral(self):
        """Rejected users should receive the unauthorized_message."""
        view = StatefulView(interaction=_make_interaction(user_id=100))
        view.allowed_users = {100, 200}

        other = _make_interaction(user_id=999)
        await view.interaction_check(other)
        other.response.send_message.assert_called_once_with(
            view.unauthorized_message, ephemeral=True
        )

    async def test_allowed_overrides_owner_only_true(self):
        """allowed_users takes priority over owner_only=True."""

        class _RestrictedView(StatefulView):
            owner_only = True  # Would normally reject user 200

        view = _RestrictedView(interaction=_make_interaction(user_id=100))
        view.allowed_users = {100, 200}

        # User 200 is not the owner, but IS in allowed_users: should pass
        result = await view.interaction_check(_make_interaction(user_id=200))
        assert result is True

    async def test_allowed_empty_set_rejects_all(self):
        """An empty set should reject everyone, including the owner."""
        view = StatefulView(interaction=_make_interaction(user_id=100))
        view.allowed_users = set()

        result = await view.interaction_check(_make_interaction(user_id=100))
        assert result is False

    async def test_allowed_none_falls_through_to_owner_only(self):
        """allowed_users=None should defer to the owner_only check."""
        view = StatefulView(interaction=_make_interaction(user_id=100))
        assert view.allowed_users is None

        # owner_only=True (default) should reject non-owner
        result = await view.interaction_check(_make_interaction(user_id=999))
        assert result is False

        # But allow the owner
        result = await view.interaction_check(_make_interaction(user_id=100))
        assert result is True

    async def test_allowed_users_runtime_mutation(self):
        """Reassigning allowed_users at runtime should take effect.

        ``allowed_users`` is a frozenset coerced via the property setter.
        The supported mutation path is reassignment (which goes through
        the setter and re-coerces). Direct ``.add()`` is not possible --
        frozen-by-convention prevents the "I mutated the set and nothing
        happened" footgun.
        """
        view = StatefulView(interaction=_make_interaction(user_id=100))
        view.allowed_users = {100}

        # User 200 not allowed yet
        result = await view.interaction_check(_make_interaction(user_id=200))
        assert result is False

        # Add user 200 via reassignment (supported mutation path)
        view.allowed_users = view.allowed_users | {200}
        result = await view.interaction_check(_make_interaction(user_id=200))
        assert result is True

    async def test_allowed_users_coerces_member_objects(self):
        """Passing Member-shaped objects in allowed_users should coerce to int IDs."""
        member_a = MagicMock()
        member_a.id = 10
        member_b = MagicMock()
        member_b.id = 20
        view = StatefulView(interaction=_make_interaction(user_id=100))
        view.allowed_users = {member_a, member_b, 30}
        assert view.allowed_users == frozenset({10, 20, 30})
        assert isinstance(view.allowed_users, frozenset)

    async def test_a_class_body_declaration_keeps_members_turned_into_ids(self):
        """A class body that declared allowed_users hid the property, so members
        assigned in __init__ were kept as objects and every one was refused."""
        member = MagicMock()
        member.id = 200

        class _Duel(StatefulView):
            allowed_users = None

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.allowed_users = {self.user_id, member}

        view = _Duel(interaction=_make_interaction(user_id=100))

        assert view.allowed_users == frozenset({100, 200})
        assert await view.interaction_check(_make_interaction(user_id=200)) is True

    @pytest.mark.parametrize("declared_on", ["the class body", "a mixin"])
    async def test_a_declared_allowlist_is_the_default(self, declared_on):
        """A declared allowlist hid the property, so a member in it was kept as
        an object and the member was refused."""
        member = MagicMock()
        member.id = 200

        class _Pair:
            allowed_users = {100, member}

        if declared_on == "the class body":

            class _Fixed(StatefulView):
                allowed_users = {100, member}

        else:

            class _Fixed(_Pair, StatefulView):
                pass

        view = _Fixed(interaction=_make_interaction(user_id=100))

        assert isinstance(view.allowed_users, frozenset)
        assert view.allowed_users == frozenset({100, 200})
        assert await view.interaction_check(_make_interaction(user_id=200)) is True
        assert await view.interaction_check(_make_interaction(user_id=300)) is False

    async def test_allowed_users_none_reassignable(self):
        """Reassigning allowed_users back to None should clear it."""
        view = StatefulView(interaction=_make_interaction(user_id=100))
        view.allowed_users = {200}
        view.allowed_users = None
        assert view.allowed_users is None

    async def test_allowed_users_invalid_element_raises_typeerror(self):
        """Non-coercible elements in allowed_users should raise at the call site."""
        view = StatefulView(interaction=_make_interaction(user_id=100))
        with pytest.raises(TypeError, match="Snowflake"):
            view.allowed_users = {1, "not-an-id"}

    async def test_allowed_users_with_persistent_view(self):
        """allowed_users should work on PersistentView (owner_only=False by default)."""

        class _Panel(PersistentView):
            pass

        view = _Panel(
            interaction=_make_interaction(user_id=100),
            persistence_key="test_panel",
        )
        view.allowed_users = {100, 200}

        # User in set passes
        result = await view.interaction_check(_make_interaction(user_id=200))
        assert result is True

        # User not in set rejected
        result = await view.interaction_check(_make_interaction(user_id=999))
        assert result is False


# // ========================================( Required Permissions )======================================== // #


MANAGE = discord.Permissions(manage_guild=True)


def _real_click(permissions=None):
    """A real discord.Interaction built from a click payload, as the gateway delivers one.

    With ``permissions`` it is a server member whose payload carries what Discord
    resolved for them (no role cache, as where a user installed the bot); without,
    a direct message, whose user is a ``discord.User``.
    """
    state = MagicMock()
    state.member_cache_flags.joined = False
    state._get_guild.return_value = None
    user = {"id": "100", "username": "u", "discriminator": "0", "avatar": None}
    data = {
        "id": "900000000000000001",
        "application_id": "5",
        "type": 3,
        "token": "t",
        "version": 1,
        "channel_id": "888",
        "data": {"custom_id": "x", "component_type": 2},
        "app_permissions": "0",
        "locale": "en-US",
        "attachment_size_limit": 8388608,
        "authorizing_integration_owners": {},
    }
    if permissions is None:
        data["user"] = user
    else:
        data["guild_id"] = "222"
        data["member"] = {
            "user": user,
            "roles": ["111"],
            "joined_at": None,
            "flags": 0,
            "permissions": str(permissions.value),
        }
    return discord.Interaction(data=data, state=state)


class _Staff(StatefulView):
    required_permissions = MANAGE


# discord.py attribute, and the label Discord's role settings show for it (read 2026-12-06).
_SETTINGS_LABELS = [
    ("moderate_members", "Timeout Members"),
    ("send_tts_messages", "Send Text-to-Speech Messages"),
    ("stream", "Video"),
    ("use_voice_activation", "Use Voice Activity"),
    ("create_instant_invite", "Create Invite"),
    ("use_external_emojis", "Use External Emoji"),
    ("request_to_speak", "Request to Speak"),
]


class TestRequiredPermissions:
    """A view with ``required_permissions`` admits a click only when the person
    holds them too, read from what Discord resolved on every click."""

    async def test_a_holder_passes(self):
        view = _Staff(interaction=_make_interaction(user_id=100))
        click = _make_interaction(user_id=100, permissions=MANAGE)

        assert await view.interaction_check(click) is True
        click.response.send_message.assert_not_called()

    async def test_the_owner_without_them_is_told_what_they_lack(self):
        view = _Staff(interaction=_make_interaction(user_id=100))
        click = _make_interaction(user_id=100)

        assert await view.interaction_check(click) is False
        click.response.send_message.assert_called_once_with(
            "You need the **Manage Server** permission to use this.", ephemeral=True
        )

    async def test_only_the_permissions_they_lack_are_named(self):
        class _Both(StatefulView):
            required_permissions = discord.Permissions(manage_guild=True, ban_members=True)

        view = _Both(interaction=_make_interaction(user_id=100))
        click = _make_interaction(user_id=100, permissions=discord.Permissions(ban_members=True))

        assert await view.interaction_check(click) is False
        click.response.send_message.assert_called_once_with(
            "You need the **Manage Server** permission to use this.", ephemeral=True
        )

    async def test_two_permissions_lacked_are_both_named(self):
        class _Both(StatefulView):
            required_permissions = discord.Permissions(manage_guild=True, ban_members=True)

        view = _Both(interaction=_make_interaction(user_id=100))
        click = _make_interaction(user_id=100)

        assert await view.interaction_check(click) is False
        click.response.send_message.assert_called_once_with(
            "You need the **Ban Members** and **Manage Server** permissions to use this.",
            ephemeral=True,
        )

    @pytest.mark.parametrize(
        "flag, label", _SETTINGS_LABELS, ids=[flag for flag, _ in _SETTINGS_LABELS]
    )
    def test_a_permission_is_named_as_discords_role_settings_name_it(self, flag, label):
        from cascadeui.utils.guards import _permission_phrase

        assert (
            _permission_phrase(discord.Permissions(**{flag: True})) == f"the **{label}** permission"
        )

    def test_a_permission_the_settings_do_not_list_is_named_from_its_attribute(self):
        from cascadeui.utils.guards import _permission_phrase

        missing = discord.Permissions(view_creator_monetization_analytics=True)
        assert (
            _permission_phrase(missing) == "the **View Creator Monetization Analytics** permission"
        )

    def test_a_bit_discord_py_does_not_name_is_named_by_its_position(self):
        """A permission Discord added before discord.py named it left the phrase empty, and
        every refused click raised."""
        from cascadeui.utils.guards import _permission_phrase

        # A bit the installed discord.py names no flag for; a later release may name any one.
        bit = max(b for b in range(64) if not discord.Permissions.all().value >> b & 1)

        assert _permission_phrase(discord.Permissions(1 << bit)) == (
            f"the **Unnamed Permission (bit {bit})** permission"
        )
        assert _permission_phrase(discord.Permissions((1 << bit) | MANAGE.value)) == (
            f"the **Manage Server** and **Unnamed Permission (bit {bit})** permissions"
        )

    @pytest.mark.parametrize("refusal", ["permissions", "owner"])
    async def test_a_refusal_that_sends_nothing_is_answered_with_auto_defer_off(self, refusal):
        """A refused click is a drop, which the library answers under ``auto_defer = False``
        too; left unanswered, the person saw "This interaction failed"."""
        from discord.ui import ActionRow

        from cascadeui import StatefulButton, StatefulLayoutView
        from cascadeui.testing import click, stub_interaction

        ran = []

        class _Quiet(StatefulLayoutView):
            auto_defer = False
            required_permissions = MANAGE
            missing_permissions_message = None
            unauthorized_message = None

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.add_item(ActionRow(StatefulButton(label="Go", callback=self.go)))

            async def go(self, interaction):
                ran.append(interaction)

        view = _Quiet(interaction=stub_interaction(user_id=100))
        await view.send()

        # The stranger holds the permissions, so only the owner rule refuses them.
        if refusal == "permissions":
            interaction = await click(view, "Go", user_id=100)
        else:
            interaction = await click(view, "Go", user_id=200, permissions=MANAGE)

        assert interaction.answered and interaction.replies == [] and ran == []

    @pytest.mark.parametrize("private", [True, False], ids=["own-screen", "shared-screen"])
    async def test_a_rule_of_ones_own_can_let_a_person_leave_their_own_screen(self, private):
        """required_permissions let Exit through and an interaction_check() override
        had no way to ask, so losing a role shut a person in their own screen."""
        from discord.ui import TextDisplay

        from cascadeui import StatefulLayoutView
        from cascadeui.testing import click, stub_interaction

        class _Staff(StatefulLayoutView):
            owner_only = private

            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("notes"))
                self.add_exit_button()

            async def interaction_check(self, interaction):
                if not await super().interaction_check(interaction):
                    return False
                if self.is_way_out(interaction):
                    return True
                await self.respond(interaction, "Staff only.", ephemeral=True)
                return False

        view = _Staff(interaction=stub_interaction(user_id=100))
        await view.send()

        interaction = await click(view, "Exit", user_id=100)

        assert view.is_finished() is private
        assert interaction.replies == ([] if private else ["Staff only."])

    async def test_a_method_of_the_bots_own_by_a_new_name_decides_nothing(self):
        """The library's check asked the public is_way_out(), so a game's own method
        by that name let a click past required_permissions; scoped_state read
        through a scoped_state_from() of the bot's own the same way."""
        from discord.ui import ActionRow

        from cascadeui import StatefulButton, StatefulLayoutView
        from cascadeui.testing import click, stub_interaction

        ran = []

        class _Maze(StatefulLayoutView):
            required_permissions = MANAGE
            state_scope = "user"

            def is_way_out(self, tile):
                return True

            def scoped_state_from(self, save):
                return "a save file"

            def build_ui(self):
                self.clear_items()
                self.add_item(ActionRow(StatefulButton(label="Open", callback=self.open_door)))

            async def open_door(self, interaction):
                ran.append(interaction)

        view = _Maze(interaction=stub_interaction(user_id=100, permissions=MANAGE))
        await view.send()

        interaction = await click(view, "Open", user_id=100, permissions=discord.Permissions.none())

        assert not ran
        assert interaction.replies
        assert view.scoped_state == {}

    @pytest.mark.parametrize("rule", ["permissions", "own-check"])
    async def test_a_lost_permission_does_not_shut_a_person_behind_continue(self, rule):
        """A panel showing its Continue button has nothing else to click, so refusing
        that click left the person stuck on it."""
        from discord.ui import ActionRow

        from cascadeui import StatefulButton, StatefulLayoutView
        from cascadeui.testing import click, stub_interaction

        ran = []

        class _Panel(StatefulLayoutView):
            required_permissions = MANAGE if rule == "permissions" else None

            def build_ui(self):
                self.clear_items()
                self.add_item(ActionRow(StatefulButton(label="Save", callback=self.save)))
                self.add_exit_button()

            async def save(self, interaction):
                ran.append(interaction)

            async def interaction_check(self, interaction):
                if not await super().interaction_check(interaction):
                    return False
                if rule == "permissions" or self.is_way_out(interaction):
                    return True
                await self.respond(interaction, "Staff only.", ephemeral=True)
                return False

        view = _Panel(interaction=stub_interaction(user_id=100, permissions=MANAGE), timeout=None)
        await view.send(ephemeral=True)
        await view._arm_continue_button()
        assert view._continue_armed

        resumed = await click(view, "Continue Session", user_id=100)
        assert not view._continue_armed and resumed.replies == []

        refused = await click(view, "Save", user_id=100)
        assert ran == [] and len(refused.replies) == 1
        await click(view, "Exit", user_id=100)
        assert view.is_finished()

    @pytest.mark.parametrize("control", ["button", "select"])
    async def test_a_controls_own_refusal_that_sends_nothing_is_answered_with_auto_defer_off(
        self, control
    ):
        from discord.ui import ActionRow

        from cascadeui import StatefulButton, StatefulLayoutView, StatefulSelect
        from cascadeui.testing import click, pick, stub_interaction

        ran = []

        class _Open(StatefulLayoutView):
            auto_defer = False
            owner_only = False
            unauthorized_message = None

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.add_item(
                    ActionRow(StatefulButton(label="Mine", owner_only=True, callback=self.go))
                )
                self.add_item(
                    ActionRow(
                        StatefulSelect(
                            custom_id="mine_pick",
                            options=[discord.SelectOption(label="A", value="a")],
                            owner_only=True,
                            callback=self.go,
                        )
                    )
                )

            async def go(self, interaction, values=None):
                ran.append(interaction)

        view = _Open(interaction=stub_interaction(user_id=100))
        await view.send()

        if control == "button":
            interaction = await click(view, "Mine", user_id=200)
        else:
            interaction = await pick(view, "mine_pick", ["a"], user_id=200)

        assert interaction.answered and interaction.replies == [] and ran == []

    async def test_a_controls_slow_refusal_is_acknowledged_while_it_runs(self):
        """With auto_defer off, the click's timer stood down before the control refused, so a
        slow on_unauthorized() outran Discord's 3 seconds."""
        from discord.ui import ActionRow

        from cascadeui import StatefulButton, StatefulLayoutView
        from cascadeui.testing import click, stub_interaction

        acked_while_refusing = []

        class _Slow(StatefulLayoutView):
            auto_defer = False
            auto_defer_delay = 0.05
            owner_only = False
            unauthorized_message = None

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.add_item(
                    ActionRow(StatefulButton(label="Mine", owner_only=True, callback=self.go))
                )

            async def go(self, interaction):
                pass

            async def on_unauthorized(self, interaction):
                await until(interaction.response.is_done, timeout=5)
                acked_while_refusing.append(interaction.response.is_done())

        view = _Slow(interaction=stub_interaction(user_id=100))
        await view.send()

        interaction = await click(view, "Mine", user_id=200)

        assert acked_while_refusing == [True] and interaction.answered

    def test_every_label_names_a_permission_discord_py_has(self):
        """A flag discord.py renamed would leave its label unread and the attribute's name shown."""
        from cascadeui.utils.guards import _PERMISSION_LABELS

        flags = {name for name, _ in discord.Permissions.all()}
        assert set(_PERMISSION_LABELS) <= flags

    async def test_a_refusal_for_permissions_is_not_an_unauthorized_one(self):
        """``on_unauthorized`` stays for someone the view does not admit."""
        view = _Staff(interaction=_make_interaction(user_id=100))
        view.on_unauthorized = AsyncMock()
        view.on_missing_permissions = AsyncMock()
        click = _make_interaction(user_id=100)

        assert await view.interaction_check(click) is False
        view.on_unauthorized.assert_not_awaited()
        view.on_missing_permissions.assert_awaited_once_with(click, MANAGE)

    async def test_a_message_of_none_sends_nothing(self):
        class _Quiet(_Staff):
            missing_permissions_message = None

        view = _Quiet(interaction=_make_interaction(user_id=100))
        click = _make_interaction(user_id=100)

        assert await view.interaction_check(click) is False
        click.response.send_message.assert_not_called()

    async def test_a_template_naming_another_field_is_refused_at_definition(self):
        with pytest.raises(ValueError, match=r"missing_permissions_message is not a valid format"):

            class _Typo(_Staff):
                missing_permissions_message = "You need {perms}."

    async def test_an_instance_takes_its_own_message_through_set_class_attribute(self):
        view = _Staff(interaction=_make_interaction(user_id=100))
        with pytest.raises(ValueError, match=r"missing_permissions_message is not a valid format"):
            view.set_class_attribute("missing_permissions_message", "{perms}")
        view.set_class_attribute("missing_permissions_message", "Ask staff for {permissions}.")
        click = _make_interaction(user_id=100)

        assert await view.interaction_check(click) is False
        click.response.send_message.assert_called_once_with(
            "Ask staff for the **Manage Server** permission.", ephemeral=True
        )

    async def test_the_owner_rule_still_comes_first(self):
        """Holding the permissions does not open someone else's panel."""
        view = _Staff(interaction=_make_interaction(user_id=100))
        view.on_unauthorized = AsyncMock()

        assert (
            await view.interaction_check(_make_interaction(user_id=999, permissions=MANAGE))
            is False
        )
        view.on_unauthorized.assert_awaited_once()

    async def test_a_permission_lost_between_clicks_refuses_the_next(self):
        view = _Staff(interaction=_make_interaction(user_id=100))

        assert await view.interaction_check(_make_interaction(user_id=100, permissions=MANAGE))
        assert not await view.interaction_check(_make_interaction(user_id=100))

    async def test_an_open_panel_takes_anyone_holding_them(self):
        class _Open(_Staff):
            owner_only = False

        view = _Open(interaction=_make_interaction(user_id=100))

        assert await view.interaction_check(_make_interaction(user_id=5, permissions=MANAGE))
        assert not await view.interaction_check(_make_interaction(user_id=6))

    async def test_a_direct_message_is_refused_without_an_attribute_error(self):
        class _Open(_Staff):
            owner_only = False

        view = _Open(interaction=_make_interaction(user_id=100))
        view.on_missing_permissions = AsyncMock()

        click = _real_click()
        assert await view.interaction_check(click) is False
        view.on_missing_permissions.assert_awaited_once_with(click, MANAGE)

    async def test_a_member_with_no_role_cache_is_read_from_discords_answer(self):
        """Where a user installed the bot, ``guild_permissions`` misses the roles;
        the click's resolved permissions do not."""

        class _Open(_Staff):
            owner_only = False

        view = _Open(interaction=_make_interaction(user_id=100))

        assert await view.interaction_check(_real_click(MANAGE)) is True

    async def test_a_view_with_none_never_reads_them(self):
        view = StatefulView(interaction=_make_interaction(user_id=100))
        click = _make_interaction(user_id=100)
        type(click).permissions = PropertyMock(side_effect=AssertionError("read"))

        assert await view.interaction_check(click) is True

    @pytest.mark.parametrize(
        "value", ["manage_guild", ("manage_guild",), 32, {"manage_guild": True}]
    )
    def test_a_value_that_is_not_permissions_is_refused_at_definition(self, value):
        with pytest.raises(
            TypeError, match=r"_Bad\.required_permissions must be a discord\.Permissions"
        ):

            class _Bad(StatefulView):
                required_permissions = value

    def test_empty_permissions_are_refused_since_everyone_holds_them(self):
        with pytest.raises(ValueError, match="names no permission"):

            class _Bad(StatefulView):
                required_permissions = discord.Permissions()

    async def test_set_class_attribute_checks_the_value_and_applies_it(self):
        view = StatefulView(interaction=_make_interaction(user_id=100))

        with pytest.raises(TypeError, match="must be a discord.Permissions"):
            view.set_class_attribute("required_permissions", "manage_guild")
        view.set_class_attribute("required_permissions", MANAGE)

        assert not await view.interaction_check(_make_interaction(user_id=100))
        assert await view.interaction_check(_make_interaction(user_id=100, permissions=MANAGE))

    async def test_an_instance_value_survives_pop(self):
        from cascadeui.testing import click, pushed, stub_interaction
        from cascadeui.views.layout import StatefulLayoutView

        class _Hub(StatefulLayoutView):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.add_item(discord.ui.TextDisplay("Hub"))

        class _Detail(StatefulLayoutView):
            auto_back_button = True

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.add_item(discord.ui.TextDisplay("Detail"))

        hub = _Hub(interaction=stub_interaction(user_id=100))
        hub.set_class_attribute("required_permissions", MANAGE)
        await hub.send()
        detail = await pushed(hub, _Detail)
        back = next(i for i in detail.walk_children() if getattr(i, "label", None) == "Back")

        await click(detail, back.custom_id, user_id=100)

        assert isinstance(detail.current_view, _Hub)
        assert detail.current_view.required_permissions == MANAGE

    async def test_the_testing_click_carries_them(self):
        from cascadeui.components.base import StatefulButton
        from cascadeui.testing import click, stub_interaction
        from cascadeui.views.layout import StatefulLayoutView

        ran = []

        class _Panel(StatefulLayoutView):
            required_permissions = MANAGE

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)

                async def go(interaction):
                    ran.append(interaction.user.id)

                self.add_item(
                    discord.ui.ActionRow(StatefulButton(label="Go", custom_id="go", callback=go))
                )

        view = _Panel(interaction=stub_interaction(user_id=100))
        await view.send()

        refused = await click(view, "go")
        await click(view, "go", permissions=MANAGE)

        assert ran == [100]
        assert refused.replies == ["You need the **Manage Server** permission to use this."]


class TestALateRawReplyInOnUnauthorized:
    """An ``on_unauthorized()`` answering through ``interaction.response`` after
    the click was acknowledged raised ``InteractionResponded`` out of the access
    check, and the refused person was shown the generic error card."""

    async def test_unauthorized_message_is_sent_in_its_place_with_a_warning(self, caplog):
        import logging

        class _Raw(StatefulView):
            async def on_unauthorized(self, interaction):
                raise discord.InteractionResponded(interaction)

        view = _Raw(interaction=_make_interaction(user_id=100))
        click = _make_interaction(user_id=999, is_done=True)

        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            assert await view.interaction_check(click) is False

        click.followup.send.assert_awaited_once()
        assert click.followup.send.call_args.args[0] == view.unauthorized_message
        assert any("respond()" in r.getMessage() for r in caplog.records)

    async def test_the_missing_permissions_hook_is_answered_for_the_same_way(self, caplog):
        import logging

        class _Raw(_Staff):
            async def on_missing_permissions(self, interaction, missing):
                raise discord.InteractionResponded(interaction)

        view = _Raw(interaction=_make_interaction(user_id=100))
        click = _make_interaction(user_id=100, is_done=True)

        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            assert await view.interaction_check(click) is False

        click.followup.send.assert_awaited_once()
        assert click.followup.send.call_args.args[0] == (
            "You need the **Manage Server** permission to use this."
        )
        assert any(
            "on_missing_permissions()" in r.getMessage()
            and "missing_permissions_message" in r.getMessage()
            for r in caplog.records
        )

    async def test_a_second_answer_the_override_made_itself_still_raises(self):
        """Only a late answer is answered for: one after the override's own reply is its mistake."""

        class _Twice(StatefulView):
            async def on_unauthorized(self, interaction):
                interaction.response.type = discord.InteractionResponseType.channel_message
                raise discord.InteractionResponded(interaction)

        view = _Twice(interaction=_make_interaction(user_id=100))

        with pytest.raises(discord.InteractionResponded, match="already been responded"):
            await view.interaction_check(_make_interaction(user_id=999, is_done=True))

    async def test_a_reply_the_override_made_first_is_not_followed_by_another(self):
        """The rescue did not know the override had replied as a followup, so a
        late raw send after it sent the refusal a second time."""

        class _Both(StatefulView):
            async def on_unauthorized(self, interaction):
                await self.respond(interaction, "Ask the host.", ephemeral=True)
                raise discord.InteractionResponded(interaction)

        view = _Both(interaction=_make_interaction(user_id=100))
        click = _make_interaction(user_id=999, is_done=True)

        with pytest.raises(discord.InteractionResponded, match="already been responded"):
            await view.interaction_check(click)

        assert [c.args[0] for c in click.followup.send.call_args_list] == ["Ask the host."]
