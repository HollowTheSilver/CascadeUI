"""Pure-helper tests for ``cascadeui.utils.coercion``.

These tests cover ``coerce_snowflake_id`` and ``coerce_snowflake_id_set``
in isolation. View-level integration coverage lives in:

    - ``test_view_init.py::TestSnowflakeIdCoercion`` (user_id / guild_id)
    - ``test_owner_only.py::TestAllowedUsers`` (allowed_users coercion)
    - ``test_instance_limit.py::TestParticipantSessions`` (register_participant)
"""

# // ========================================( Modules )======================================== // #


from unittest.mock import MagicMock

import pytest

from cascadeui.utils.coercion import (
    coerce_snowflake_id,
    coerce_snowflake_id_set,
    coerce_snowflake_match,
    is_snowflake,
)

# // ========================================( Helpers )======================================== // #


def _snowflake(snowflake_id: int) -> MagicMock:
    """Build a Member/User-shaped mock with an ``int`` ``.id`` attribute."""
    obj = MagicMock()
    obj.id = snowflake_id
    return obj


# // ========================================( coerce_snowflake_id )======================================== // #


class TestCoerceSnowflakeId:
    """coerce_snowflake_id handles None, int, and .id-bearing objects."""

    def test_none_passthrough(self):
        assert coerce_snowflake_id(None) is None

    def test_int_passthrough(self):
        assert coerce_snowflake_id(42) == 42

    def test_member_shaped_object(self):
        assert coerce_snowflake_id(_snowflake(123456789)) == 123456789

    def test_rejects_string(self):
        with pytest.raises(TypeError, match="Snowflake"):
            coerce_snowflake_id("123")

    def test_rejects_dict(self):
        with pytest.raises(TypeError, match="Snowflake"):
            coerce_snowflake_id({"id": 123})

    def test_rejects_object_with_non_int_id(self):
        bad = MagicMock()
        bad.id = "not-an-int"
        with pytest.raises(TypeError, match="Snowflake"):
            coerce_snowflake_id(bad)

    def test_rejects_bool(self):
        # ``True`` is technically an ``int`` subclass, but a bool flag
        # being passed where an ID is expected is always a mistake.
        with pytest.raises(TypeError, match="Snowflake"):
            coerce_snowflake_id(True)


# // ========================================( coerce_snowflake_id_set )======================================== // #


class TestCoerceSnowflakeIdSet:
    """coerce_snowflake_id_set converts iterables of mixed types to int sets."""

    def test_none_returns_empty_set(self):
        assert coerce_snowflake_id_set(None) == set()

    def test_empty_returns_empty_set(self):
        assert coerce_snowflake_id_set([]) == set()

    def test_mixed_int_and_member(self):
        assert coerce_snowflake_id_set({_snowflake(1), _snowflake(2), 3}) == {1, 2, 3}

    def test_rejects_none_inside_collection(self):
        with pytest.raises(TypeError, match="None is not a valid snowflake"):
            coerce_snowflake_id_set([1, None, 2])

    def test_rejects_invalid_element(self):
        with pytest.raises(TypeError, match="Snowflake"):
            coerce_snowflake_id_set([1, "not-an-id", 3])


class TestUserSeamsRefuseOtherDiscordObjects:
    """A role, a server, or a channel carries an ``int`` ``.id`` too, so a seam
    naming users stored it silently: a role in ``allowed_users`` let nobody
    click, a member holding the role included."""

    @staticmethod
    def _role():
        import discord

        guild = MagicMock(spec=discord.Guild)
        guild.id = 200
        return discord.Role(
            guild=guild, state=MagicMock(), data={"id": 555, "name": "Mods", "position": 1}
        )

    @staticmethod
    def _view():
        from helpers import make_interaction

        from cascadeui import StatefulLayoutView

        return StatefulLayoutView(interaction=make_interaction(user_id=100))

    def test_allowed_users_refuses_a_role_naming_it_and_the_fix(self):
        view = self._view()
        with pytest.raises(TypeError, match=r"allowed_users names users, got the role 'Mods'"):
            view.allowed_users = {self._role()}

    def test_a_class_declaring_a_role_in_allowed_users_is_refused(self):
        from cascadeui import StatefulLayoutView

        role = self._role()
        with pytest.raises(TypeError, match=r"Panel\.allowed_users names users"):

            class Panel(StatefulLayoutView):
                allowed_users = {role}

    @pytest.mark.parametrize("seam", ["user_id", "register", "unregister"])
    async def test_every_seam_naming_a_user_refuses_a_role(self, seam):
        view = self._view()
        role = self._role()
        with pytest.raises(TypeError, match="names users, got the role"):
            if seam == "user_id":
                view.user_id = role
            elif seam == "register":
                await view.register_participant(role)
            else:
                view.unregister_participant(role)

    def test_a_server_or_channel_is_refused_too(self):
        import discord

        view = self._view()
        guild = MagicMock(spec=discord.Guild)
        guild.id = 200
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 300
        dm = MagicMock(spec=discord.DMChannel)
        dm.id = 400
        for value in (guild, channel, dm):
            with pytest.raises(TypeError, match="names users, got a"):
                view.allowed_users = {value}

    @pytest.mark.parametrize(
        "kind, fix", [("Interaction", "interaction.user"), ("Message", "message.author")]
    )
    def test_an_interaction_or_message_names_the_person_it_carries(self, kind, fix):
        """Its own id is not the person's, so ``user_id=interaction`` locked the
        owner out of their own panel with nothing said."""
        import discord

        view = self._view()
        value = MagicMock(spec=getattr(discord, kind))
        value.id = 900

        with pytest.raises(
            TypeError, match=rf"(?s)got an? {kind} \(id 900\).*Fix: pass its .*{fix}"
        ):
            view.allowed_users = {value}
        with pytest.raises(TypeError, match=fix):
            view.user_id = value

    def test_members_users_objects_and_ids_still_pass(self):
        import discord

        view = self._view()
        member = MagicMock(spec=discord.Member)
        member.id = 7
        view.allowed_users = {member, discord.Object(id=8), 9}

        assert view.allowed_users == frozenset({7, 8, 9})


# // ========================================( coerce_snowflake_match )======================================== // #


_SNOWFLAKE_KEYS = frozenset({"user_id", "guild_id", "channel_id", "role_id", "message_id"})


class TestCoerceSnowflakeMatch:
    """coerce_snowflake_match coerces named regex-capture groups to int."""

    def test_snowflake_key_coerced_to_int(self):
        out = coerce_snowflake_match({"role_id": "123456789"}, _SNOWFLAKE_KEYS)
        assert out == {"role_id": 123456789}
        assert isinstance(out["role_id"], int)

    def test_non_snowflake_key_preserved_as_string(self):
        out = coerce_snowflake_match({"category": "mod_staff", "role_id": "42"}, _SNOWFLAKE_KEYS)
        assert out == {"category": "mod_staff", "role_id": 42}
        assert isinstance(out["category"], str)
        assert isinstance(out["role_id"], int)

    def test_all_five_snowflake_names_coerced(self):
        raw = {
            "user_id": "1",
            "guild_id": "2",
            "channel_id": "3",
            "role_id": "4",
            "message_id": "5",
        }
        out = coerce_snowflake_match(raw, _SNOWFLAKE_KEYS)
        assert out == {
            "user_id": 1,
            "guild_id": 2,
            "channel_id": 3,
            "role_id": 4,
            "message_id": 5,
        }
        assert all(isinstance(v, int) for v in out.values())

    def test_none_value_preserved(self):
        # Optional regex groups match as None; coercion must not crash.
        out = coerce_snowflake_match({"role_id": None}, _SNOWFLAKE_KEYS)
        assert out == {"role_id": None}

    def test_non_digit_string_raises_value_error(self):
        # A template like ``(?P<role_id>\w+)`` would capture non-digits
        # and trip int(); this is a programmer error the helper surfaces
        # via the natural ValueError rather than silently coercing.
        with pytest.raises(ValueError):
            coerce_snowflake_match({"role_id": "not-digits"}, _SNOWFLAKE_KEYS)

    def test_input_dict_not_mutated(self):
        raw = {"role_id": "42", "category": "mod"}
        out = coerce_snowflake_match(raw, _SNOWFLAKE_KEYS)
        assert raw == {"role_id": "42", "category": "mod"}
        assert out is not raw

    def test_empty_snowflake_keys_passthrough(self):
        # When no keys are designated as snowflakes, everything stays a string.
        out = coerce_snowflake_match({"role_id": "42"}, frozenset())
        assert out == {"role_id": "42"}
        assert isinstance(out["role_id"], str)


# // ========================================( Class )======================================== // #


class TestIsSnowflake:
    """Separates real Discord IDs from an application's own identifiers."""

    @pytest.mark.parametrize(
        "value",
        [
            1239295935075582032,  # user, 2024
            267377019096268800,  # user, 2017
            1077911318827442236,  # application
            86890631690977280,  # user, 2015
        ],
    )
    def test_real_ids_accepted(self, value):
        assert is_snowflake(value) is True

    @pytest.mark.parametrize(
        "value",
        [
            0,
            1,
            42,  # database row id
            999,
            99999,  # match id
            1_000_000_000,  # application counter
            1752600000,  # unix seconds
            1752600000000,  # unix milliseconds
        ],
    )
    def test_application_ids_rejected(self, value):
        # Every one of these leaves the timestamp bits near zero, decoding to
        # Discord's epoch day.
        assert is_snowflake(value) is False

    @pytest.mark.parametrize("value", [None, "1239295935075582032", 1.5, True, False, object()])
    def test_non_integers_rejected(self, value):
        # bool is an int subclass; True must not read as a snowflake.
        assert is_snowflake(value) is False

    def test_negative_and_oversized_rejected(self):
        assert is_snowflake(-1239295935075582032) is False
        assert is_snowflake(2**64) is False

    def test_future_dated_id_rejected(self):
        # Beyond clock skew, a timestamp Discord has not reached yet cannot
        # name an entity that exists.
        assert is_snowflake((2**41 - 1) << 22) is False
