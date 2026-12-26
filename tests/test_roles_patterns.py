"""Tests for RolesLayoutView and PersistentRolesLayoutView."""

# // ========================================( Modules )======================================== // #


import asyncio
import collections
import logging
import time
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest
from helpers import forget_screen

from cascadeui.views.patterns.roles import (
    _ROLE_EVENT_HOOKS,
    _ROLE_FORMAT_HOOKS,
    PersistentRolesLayoutView,
    RolesLayoutView,
    _BaseRolesMixin,
    _role_category_registry,
    _role_category_turns,
    _role_clicks_in_flight,
    _role_view_class_registry,
    _RoleToggleButton,
)
from cascadeui.views.patterns.types import RoleCategory, _category_slug
from cascadeui.views.persistent import _PersistentMixin

# // ========================================( Fixtures )======================================== // #


@pytest.fixture
def clean_role_registries():
    """Snapshot both registries and restore after each test.

    Classes declared inside a test function accumulate into the
    module-level registries; without this snapshot, later tests would
    see classes from earlier tests and collision checks would drift.
    """
    cat_snap = dict(_role_category_registry)
    view_snap = dict(_role_view_class_registry)
    yield
    _role_category_registry.clear()
    _role_category_registry.update(cat_snap)
    _role_view_class_registry.clear()
    _role_view_class_registry.update(view_snap)


def _make_role(role_id: int, name: str = "SomeRole") -> MagicMock:
    """Build a Discord role mock with the fields the pattern reads."""
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    return role


def _make_member(user_id: int = 42, roles=None) -> MagicMock:
    """Build a Discord member mock with a role list and async role mutation."""
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.roles = roles or []
    member.add_roles = AsyncMock()
    member.remove_roles = AsyncMock()
    return member


def _make_interaction(member, guild_roles=None) -> MagicMock:
    """Build an interaction whose guild.get_role returns roles from a map."""
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = member
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=False)
    interaction.response.send_message = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()

    guild = MagicMock(spec=discord.Guild)
    role_map = {r.id: r for r in (guild_roles or [])}
    guild.get_role = MagicMock(side_effect=lambda rid: role_map.get(rid))
    interaction.guild = guild
    return interaction


# // ========================================( Deprecation )======================================== // #


class TestTheRolesPatternIsDeprecated:
    """The roles pattern is deprecated since 4.0.0. A panel class
    a bot defines warns once, naming the class it subclasses, at the bot's own line;
    the library's classes define without a warning."""

    @pytest.mark.parametrize("base", [RolesLayoutView, PersistentRolesLayoutView])
    def test_a_panel_class_warns_naming_its_base_and_the_release(self, base):
        categories = [RoleCategory(name=f"Deprecated {base.__name__}", roles={"Red": 1})]

        with pytest.warns(DeprecationWarning) as seen:
            type("DeprecatedPanel", (base,), {"categories": categories})

        messages = [str(w.message) for w in seen if "RolesLayoutView" in str(w.message)]
        assert len(messages) == 1
        assert f"DeprecatedPanel subclasses {base.__name__}" in messages[0]
        assert "deprecated since 4.0.0; it can be removed in a minor release from 4.2.0 on" in (
            messages[0]
        )
        attributed = [w for w in seen if "RolesLayoutView" in str(w.message)][0]
        assert attributed.filename.replace("\\", "/").endswith("tests/test_roles_patterns.py")

    def test_the_warning_is_the_librarys_own_deprecation_category(self):
        """A suite fails on the library's deprecations alone by filtering this category."""
        import warnings

        from cascadeui import CascadeUIDeprecationWarning

        categories = [RoleCategory(name="Deprecated category check", roles={"Red": 1})]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            warnings.simplefilter("error", CascadeUIDeprecationWarning)
            with pytest.raises(CascadeUIDeprecationWarning, match="deprecated since 4.0.0"):
                type("CategoryPanel", (RolesLayoutView,), {"categories": categories})
        assert issubclass(CascadeUIDeprecationWarning, DeprecationWarning)

    def test_a_class_defined_in_the_library_does_not_warn(self):
        import warnings

        categories = [RoleCategory(name="Library Defined", roles={"Red": 1})]
        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("always")
            type(
                "LibraryPanel",
                (RolesLayoutView,),
                {"categories": categories, "__module__": "cascadeui.views.patterns.roles"},
            )

        assert not [w for w in seen if "RolesLayoutView" in str(w.message)]


# // ========================================( RoleCategory Validation )======================================== // #


class TestRoleCategoryValidation:
    """RoleCategory.__post_init__ rejects bad input at construction time."""

    def test_a_color_of_the_wrong_type_is_refused_where_it_is_declared(self):
        """It was refused only when the panel was sent, naming a card color."""
        with pytest.raises(TypeError, match=r"RoleCategory 'Colors' color must be"):
            RoleCategory(name="Colors", roles={"Red": 111}, color="red")

    def test_a_hex_color_becomes_a_colour(self):
        cat = RoleCategory(name="Colors", roles={"Red": 111}, color=0xFF0000)

        assert cat.color == discord.Colour(0xFF0000)

    def test_valid_minimal(self):
        cat = RoleCategory(name="Colors", roles={"Red": 111})
        assert cat.exclusive is False
        assert cat.required is False

    def test_rejects_empty_name(self):
        with pytest.raises(ValueError, match="name must be a non-empty string"):
            RoleCategory(name="", roles={"Red": 111})

    @pytest.mark.parametrize("roles", [{}, []], ids=["dict", "list"])
    def test_rejects_empty_roles(self, roles):
        with pytest.raises(ValueError, match="roles must not be empty"):
            RoleCategory(name="Colors", roles=roles)

    def test_roles_given_as_pairs_keep_their_order(self):
        cat = RoleCategory(name="Colors", roles=[("Blue", 222), ("Red", 111)])

        assert list(cat.roles.items()) == [("Blue", 222), ("Red", 111)]

    @pytest.mark.parametrize(
        "roles",
        [collections.UserDict(Red=111), collections.OrderedDict(Red=111), (("Red", 111),)],
        ids=["UserDict", "OrderedDict", "tuple-of-pairs"],
    )
    def test_roles_take_any_mapping_or_pairs(self, roles):
        assert RoleCategory(name="Colors", roles=roles).roles == {"Red": 111}

    def test_pairs_that_repeat_a_label_are_refused(self):
        # As a dict the second pair would replace the first, and one role would get no button.
        with pytest.raises(ValueError, match="roles repeats the key 'Red'"):
            RoleCategory(name="Colors", roles=[("Red", 111), ("Red", 222)])

    @pytest.mark.parametrize(
        "roles", ["Red", "", 0, None], ids=["text", "empty-text", "zero", "None"]
    )
    def test_roles_that_are_no_mapping_are_a_type_error_even_when_falsy(self, roles):
        with pytest.raises(TypeError, match="RoleCategory 'Colors' roles must be a mapping"):
            RoleCategory(name="Colors", roles=roles)

    def test_the_category_keeps_its_own_copy_of_roles(self):
        # The panel's buttons and its click handler read the category after the class is checked.
        given = {"Red": 111}
        cat = RoleCategory(name="Colors", roles=given)
        given["Blue"] = 222

        assert cat.roles == {"Red": 111}

    def test_rejects_non_int_role_id(self):
        with pytest.raises(TypeError, match="roles values must be integer"):
            RoleCategory(name="Colors", roles={"Red": "not-an-int"})

    def test_rejects_bool_role_id(self):
        # bool is int subclass but never a valid Discord role ID
        with pytest.raises(TypeError, match="roles values must be integer"):
            RoleCategory(name="Colors", roles={"Red": True})

    def test_rejects_empty_role_label(self):
        with pytest.raises(ValueError, match="roles keys must be non-empty strings"):
            RoleCategory(name="Colors", roles={"": 111})

    def test_rejects_non_bool_exclusive(self):
        with pytest.raises(TypeError, match="exclusive must be a bool"):
            RoleCategory(name="Colors", roles={"Red": 111}, exclusive="yes")  # type: ignore

    def test_rejects_non_bool_required(self):
        with pytest.raises(TypeError, match="required must be a bool"):
            RoleCategory(name="Colors", roles={"Red": 111}, required=1)  # type: ignore

    def test_rejects_a_key_that_is_not_a_str(self):
        with pytest.raises(TypeError, match="key must be a str or None"):
            RoleCategory(name="Colors", roles={"Red": 111}, key=7)  # type: ignore

    @pytest.mark.parametrize(
        "key",
        ["", "Colors", "my colors", "caf\N{LATIN SMALL LETTER E WITH ACUTE}", "a:b"],
        ids=["empty", "uppercase", "space", "accent", "colon"],
    )
    def test_rejects_a_key_the_click_template_cannot_read(self, key):
        """A key outside the template's characters gives buttons a click never matches."""
        with pytest.raises(ValueError, match="key must be lowercase letters, digits"):
            RoleCategory(name="Colors", roles={"Red": 111}, key=key)

    def test_a_name_too_long_for_its_button_ids_is_refused_naming_key(self):
        """It was refused only when the panel was sent, by a check naming the
        id and telling the caller to shorten "the data it is composed from"."""
        snowflake = 1234567890123456789
        with pytest.raises(
            ValueError,
            match=r"run to 101 characters.*made from its name.*\n.*pass a key of 74 characters",
        ):
            RoleCategory(name="a" * 75, roles={"Red": snowflake})

    def test_a_key_too_long_for_its_button_ids_is_refused(self):
        with pytest.raises(ValueError, match=r"run to 101 characters.*middle part is its key"):
            RoleCategory(name="Colors", roles={"Red": 1234567890123456789}, key="k" * 75)

    def test_the_longest_name_that_fits_is_accepted(self):
        RoleCategory(name="a" * 74, roles={"Red": 1234567890123456789})

    def test_a_key_lets_a_long_name_fit(self):
        cat = RoleCategory(name="a" * 90, roles={"Red": 1234567890123456789}, key="colors")

        assert cat._slug() == "colors"

    def test_one_role_under_two_labels_is_refused(self):
        """Both labels built a button with the id roles:<slug>:<role>, which
        Discord refuses on the panel's send."""
        with pytest.raises(ValueError, match="lists role 1 under both 'A' and 'B'"):
            RoleCategory(name="Twice", roles={"A": 1, "B": 1})

    def test_a_description_that_is_not_text_is_refused(self):
        with pytest.raises(TypeError, match="description must be a str or None"):
            RoleCategory(name="Described", roles={"A": 1}, description=5)


# // ========================================( Subclass Registration )======================================== // #


class TestSubclassRegistration:
    """Subclasses register categories into the module-level registries."""

    def test_subclass_registers_categories(self, clean_role_registries):
        class _RegRoles(RolesLayoutView):
            categories = [
                RoleCategory(name="TestRegColors", roles={"Red": 111, "Blue": 222}),
            ]

        slug = _category_slug("TestRegColors")
        assert slug in _role_category_registry
        assert slug in _role_view_class_registry
        assert _role_view_class_registry[slug] is _RegRoles

    def test_collision_across_classes_raises(self, clean_role_registries):
        class _FirstRoles(RolesLayoutView):
            categories = [RoleCategory(name="CollidingName", roles={"A": 111})]

        with pytest.raises(ValueError, match="slug collision: 'CollidingName'"):

            class _SecondRoles(RolesLayoutView):  # noqa: F841
                categories = [RoleCategory(name="CollidingName", roles={"B": 222})]

    def test_two_categories_sharing_a_slug_are_refused(self, clean_role_registries):
        """A role button finds its category by slug, so the first category's
        buttons reached the second, which refused every click on them."""
        with pytest.raises(ValueError, match="share the slug 'shared_colors'"):

            class _Twin(RolesLayoutView):  # noqa: F841
                categories = [
                    RoleCategory(name="Shared Colors", roles={"Red": 111}),
                    RoleCategory(name="shared colors", roles={"Blue": 222}),
                ]

        assert _category_slug("Shared Colors") not in _role_view_class_registry

    def test_the_slug_refusal_names_the_characters_a_slug_keeps(self, clean_role_registries):
        """The names differed, so "give each category a distinct name" sent
        the caller to fix what was already true."""
        with pytest.raises(ValueError, match=r"keeps only a-z and 0-9.*\n.*differ in letters"):

            class _Accents(RolesLayoutView):  # noqa: F841
                categories = [
                    RoleCategory(name="Caf\N{LATIN SMALL LETTER E WITH ACUTE}", roles={"A": 1}),
                    RoleCategory(name="Caf\N{LATIN SMALL LETTER E WITH GRAVE}", roles={"B": 2}),
                ]

    @pytest.mark.parametrize(
        "name, slug",
        [
            ("\N{CYRILLIC CAPITAL LETTER TE}\N{CYRILLIC SMALL LETTER IE}", "cd38a148c7de4"),
            ("\N{GRINNING FACE}", "c5fc6498862b3"),
        ],
        ids=["cyrillic", "emoji"],
    )
    def test_a_name_with_no_ascii_letter_gets_a_slug_a_click_matches(
        self, clean_role_registries, name, slug
    ):
        """It slugged to nothing, so every button's id was ``roles::<id>``,
        which the click template never matches: the clicks did nothing. The
        slug is pinned because posted panels carry it in their ids, so it must
        come out the same in every process."""
        from cascadeui.views.patterns.roles import _RoleToggleButton

        class _Named(RolesLayoutView):
            categories = [RoleCategory(name=name, roles={"A": 111})]

        assert _category_slug(name) == slug
        assert _role_view_class_registry[slug] is _Named
        template = _RoleToggleButton.__discord_ui_compiled_template__
        assert template.fullmatch(f"roles:{slug}:111")

    def test_two_names_with_no_ascii_letter_are_told_apart(self, clean_role_registries):
        """Both slugged to nothing and were refused as sharing one slug."""

        class _Two(RolesLayoutView):  # noqa: F841
            categories = [
                RoleCategory(name="\N{CJK UNIFIED IDEOGRAPH-8272}", roles={"A": 111}),
                RoleCategory(name="\N{CJK UNIFIED IDEOGRAPH-5F62}", roles={"B": 222}),
            ]

        assert _category_slug("\N{CJK UNIFIED IDEOGRAPH-8272}") == "cc893699e0cf0"
        assert _category_slug("\N{CJK UNIFIED IDEOGRAPH-5F62}") == "c557e28812e16"

    def test_a_name_with_ascii_letters_keeps_its_slug(self):
        # Posted panels carry these ids; the fallback must not move them.
        assert _category_slug("Shared Colors") == "shared_colors"
        assert _category_slug("Caf\N{LATIN SMALL LETTER E WITH ACUTE}") == "caf"

    @staticmethod
    def _button_ids(cls):
        card = cls.build_category_card(cls.categories[0])
        return [i.item.custom_id for i in card.walk_children() if isinstance(i, _RoleToggleButton)]

    def test_a_key_keeps_the_button_ids_when_the_name_changes(self, clean_role_registries):
        """Without a key, renaming a category gave its buttons new ids, and every
        button on a panel already posted answered that the panel is out of date."""

        class _Before(RolesLayoutView):
            categories = [RoleCategory(name="Colors", roles={"Red": 111}, key="paint-v1")]

        before = self._button_ids(_Before)
        _role_category_registry.clear()
        _role_view_class_registry.clear()

        class _After(RolesLayoutView):
            categories = [RoleCategory(name="Colours", roles={"Red": 111}, key="paint-v1")]

        assert self._button_ids(_After) == before == ["roles:paint-v1:111"]
        assert _role_view_class_registry["paint-v1"] is _After
        assert _RoleToggleButton.__discord_ui_compiled_template__.fullmatch(before[0])

    def test_a_category_without_a_key_keeps_the_ids_its_name_made(self, clean_role_registries):
        class _Plain(RolesLayoutView):
            categories = [RoleCategory(name="Plain Colors", roles={"Red": 111})]

        assert self._button_ids(_Plain) == ["roles:plain_colors:111"]

    def test_a_key_tells_apart_names_that_slug_alike(self, clean_role_registries):
        class _Games(RolesLayoutView):
            categories = [
                RoleCategory(name="KeyGames!", roles={"A": 111}),
                RoleCategory(name="keygames", roles={"B": 222}, key="keygames_two"),
            ]

        assert _role_view_class_registry["keygames"] is _Games
        assert _role_view_class_registry["keygames_two"] is _Games

    def test_a_key_equal_to_another_categorys_slug_is_refused(self, clean_role_registries):
        with pytest.raises(ValueError, match=r"share the slug 'clash_colors'.*\n.*give one a key="):

            class _Clash(RolesLayoutView):  # noqa: F841
                categories = [
                    RoleCategory(name="Clash Colors", roles={"A": 111}),
                    RoleCategory(name="Other", roles={"B": 222}, key="clash_colors"),
                ]

    def test_a_key_taken_by_another_panel_is_refused_naming_key(self, clean_role_registries):
        class _First(RolesLayoutView):  # noqa: F841
            categories = [RoleCategory(name="First", roles={"A": 111}, key="shared_key")]

        with pytest.raises(
            ValueError, match=r"slug collision: 'Second' \(slug 'shared_key'\).*\n.*key= of its own"
        ):

            class _Second(RolesLayoutView):  # noqa: F841
                categories = [RoleCategory(name="Second", roles={"B": 222}, key="shared_key")]

    def test_a_refused_class_registers_none_of_its_categories(self, clean_role_registries):
        """The categories listed before the bad entry stayed registered to the
        refused class, so a corrected class under another name collided with it."""
        with pytest.raises(TypeError, match="must be RoleCategory"):

            class _Half(RolesLayoutView):  # noqa: F841
                categories = [RoleCategory(name="HalfColors", roles={"Red": 111}), "Blue"]

        assert _category_slug("HalfColors") not in _role_view_class_registry

        class _Fixed(RolesLayoutView):
            categories = [RoleCategory(name="HalfColors", roles={"Red": 111})]

        assert _role_view_class_registry[_category_slug("HalfColors")] is _Fixed

    def test_a_plain_subclass_of_the_mixin_registers_with_the_view_that_lists_it(
        self, clean_role_registries
    ):
        """Defining the plain subclass raised ``AttributeError``; it is not a
        view and takes no clicks, so its categories wait for the view."""

        class _Categories(_BaseRolesMixin):
            categories = [RoleCategory(name="JoinedColors", roles={"Red": 111})]

        assert _category_slug("JoinedColors") not in _role_view_class_registry

        class _Panel(_Categories, RolesLayoutView):
            pass

        assert _role_view_class_registry[_category_slug("JoinedColors")] is _Panel

    def test_empty_categories_does_not_register(self, clean_role_registries):
        snapshot_size = len(_role_category_registry)

        class _NoRoles(RolesLayoutView):
            pass  # inherits categories=[]

        assert len(_role_category_registry) == snapshot_size

    def test_non_role_category_entry_raises(self, clean_role_registries):
        with pytest.raises(TypeError, match="must be RoleCategory"):

            class _BadRoles(RolesLayoutView):  # noqa: F841
                categories = [{"name": "raw-dict", "roles": {"A": 111}}]  # type: ignore

    def test_category_over_five_roles_raises(self, clean_role_registries):
        # A category renders as one ActionRow (max 5 buttons); >5 roles is
        # caught at class-definition time with a directed error, not deferred
        # to discord.py's terser construction error inside build_ui().
        with pytest.raises(ValueError, match="at most 5 buttons"):

            class _TooMany(RolesLayoutView):  # noqa: F841
                categories = [
                    RoleCategory(
                        name="SixColors",
                        roles={"R": 1, "O": 2, "Y": 3, "G": 4, "B": 5, "V": 6},
                    )
                ]


# // ========================================( Format Hooks ) ======================================== // #


class _SampleRolesForHooks(RolesLayoutView):
    """Reused across format-hook tests; registers its own category slugs."""

    categories = [
        RoleCategory(name="HookNormal", roles={"A": 1001}, exclusive=False, required=False),
        RoleCategory(name="HookExclusive", roles={"B": 1002}, exclusive=True, required=False),
        RoleCategory(name="HookRequired", roles={"C": 1003}, exclusive=False, required=True),
        RoleCategory(name="HookBoth", roles={"D": 1004}, exclusive=True, required=True),
    ]


class TestTextAttributeValidation:
    @pytest.mark.parametrize(
        "name",
        ["assigned_message", "role_error_message", "hint_normal", "hint_exclusive_required"],
    )
    def test_a_per_instance_value_for_a_class_read_attribute_is_refused(self, name):
        """A role button dispatches with no panel instance, so the hooks and the
        hint router read these from the class and a per-instance value was
        accepted and never shown."""
        from helpers import make_interaction

        panel = _SampleRolesForHooks(interaction=make_interaction(user_id=1, guild_id=100))
        with pytest.raises(ValueError, match="read from the class"):
            panel.set_class_attribute(name, "text")

    def test_a_per_instance_category_list_is_refused(self):
        """A click resolves its category from the registry the class body
        fills, so the panel rendered buttons that answered "out of date", or
        ran another panel's category that shared a name."""
        from helpers import make_interaction

        panel = _SampleRolesForHooks(interaction=make_interaction(user_id=1, guild_id=100))
        extra = RoleCategory(name="NotRegistered", roles={"E": 1005})
        with pytest.raises(ValueError, match="read from the class"):
            panel.set_class_attribute("categories", [extra])

    @pytest.mark.parametrize(
        "name", ["title", "subtitle", "hint_normal", "hint_exclusive", "hint_required"]
    )
    def test_a_non_string_is_refused_at_definition(self, name):
        with pytest.raises(TypeError, match=f"{name} must be a str or None"):
            type("_Panel", (RolesLayoutView,), {name: ["x"], "__module__": __name__})


class TestFormatHooks:
    """format_* classmethods produce the expected strings."""

    def test_hint_routes_normal(self):
        cat = _SampleRolesForHooks.categories[0]
        assert _SampleRolesForHooks.format_category_hint(cat) is None

    def test_hint_routes_exclusive(self):
        cat = _SampleRolesForHooks.categories[1]
        assert _SampleRolesForHooks.format_category_hint(cat) == "◉"

    def test_hint_routes_required(self):
        cat = _SampleRolesForHooks.categories[2]
        assert _SampleRolesForHooks.format_category_hint(cat) == "*"

    def test_hint_routes_exclusive_required(self):
        cat = _SampleRolesForHooks.categories[3]
        assert _SampleRolesForHooks.format_category_hint(cat) == "◉ *"

    def test_title_includes_icon_when_set(self):
        cat = RoleCategory(name="WithIcon", roles={"X": 1}, icon="🎨")
        assert _SampleRolesForHooks.format_category_title(cat) == "### 🎨 WithIcon"

    def test_title_without_icon(self):
        cat = _SampleRolesForHooks.categories[0]
        assert _SampleRolesForHooks.format_category_title(cat) == "### HookNormal"

    def test_button_style_defaults_secondary(self):
        cat = _SampleRolesForHooks.categories[0]
        style = _SampleRolesForHooks.format_button_style("A", 1001, cat)
        assert style == discord.ButtonStyle.secondary

    def test_button_style_uses_category_style(self):
        cat = RoleCategory(
            name="StyledCat",
            roles={"X": 1},
            button_style=discord.ButtonStyle.success,
        )
        assert _SampleRolesForHooks.format_button_style("X", 1, cat) == discord.ButtonStyle.success

    @pytest.mark.parametrize(
        "name",
        [
            "format_category_title",
            "format_category_hint",
            "format_button_label",
            "format_button_style",
            "format_button_emoji",
        ],
    )
    def test_an_async_compose_hook_is_refused_at_definition(self, name, clean_role_registries):
        """All five compose inside build_ui, which runs from __init__ and
        cannot await them. An async one is not loud there: the coroutine
        becomes the card's text or a button's label, the placement validator
        skips non-string content by design, and the mistake surfaces at HTTP
        send naming neither the hook nor the class."""

        async def hook(cls, *args, **kwargs):
            return "x"

        with pytest.raises(TypeError, match=f"{name} must be synchronous"):
            type(
                "_AsyncComposeHook",
                (RolesLayoutView,),
                {
                    "categories": [RoleCategory(name="RefusalCat", roles={"A": 9001})],
                    name: classmethod(hook),
                },
            )

    def test_a_label_past_eighty_characters_names_the_hook_and_role(self):
        """The send's placement walk refused it naming only the button's path."""

        class _LongLabels(_SampleRolesForHooks):
            @classmethod
            def format_button_label(cls, role_name, role_id, category):
                return role_name * 81

        cat = _SampleRolesForHooks.categories[0]
        with pytest.raises(
            ValueError, match=r"format_button_label\(\) for 'A' in 'HookNormal' is 81 characters"
        ):
            _LongLabels.build_category_card(cat)

    def test_a_label_of_eighty_characters_builds(self):
        class _FullLabels(_SampleRolesForHooks):
            @classmethod
            def format_button_label(cls, role_name, role_id, category):
                return role_name * 80

        _FullLabels.build_category_card(_SampleRolesForHooks.categories[0])


# // ========================================( Subclass Overrides )======================================== // #


class TestAttributeOverrides:
    """Tier 1 class attribute overrides change behavior without method override."""

    def test_hint_override(self, clean_role_registries):
        class _CustomHints(RolesLayoutView):
            categories = [
                RoleCategory(name="OverrideHints", roles={"A": 1}, exclusive=True),
            ]
            hint_exclusive = "🎯 one"

        cat = _CustomHints.categories[0]
        assert _CustomHints.format_category_hint(cat) == "🎯 one"

    def test_assigned_message_override(self, clean_role_registries):
        class _CustomMessages(RolesLayoutView):
            categories = [
                RoleCategory(name="OverrideMsg", roles={"A": 1}),
            ]
            assigned_message = "✅ Got **{role}**."

        # Format the message directly to verify the override is read.
        formatted = _CustomMessages.assigned_message.format(role="TestRole", category="X")
        assert formatted == "✅ Got **TestRole**."

    def test_a_typod_message_placeholder_is_refused(self, clean_role_registries):
        """Each message renders inside a click handler, which cannot report it.

        A wrong placeholder surfaced as a bare ``KeyError`` from library
        code on the click that used it, naming neither the attribute nor
        the valid placeholders.
        """
        with pytest.raises(ValueError, match="assigned_message is not a valid format template"):

            class _Typo(RolesLayoutView):
                categories = [RoleCategory(name="Typo", roles={"A": 1})]
                assigned_message = "You now have {roles}"

    def test_an_unbalanced_message_brace_is_refused(self, clean_role_registries):
        with pytest.raises(ValueError, match="not a valid format template"):

            class _Unbalanced(RolesLayoutView):
                categories = [RoleCategory(name="Unbalanced", roles={"A": 1})]
                required_message = "Keep one {category"

    def test_a_format_spec_on_error_is_refused_at_definition(self, clean_role_registries):
        """The validation sample is an exception instance, like the runtime value.

        ``on_role_error`` formats a caught exception into the template, and
        an exception accepts only the empty format spec. A string sample
        would accept this template at definition and hand the author a bare
        ``TypeError`` on the first failing click instead.
        """
        with pytest.raises(ValueError, match="role_error_message is not a valid"):

            class _SpecOnError(RolesLayoutView):
                categories = [RoleCategory(name="SpecOnError", roles={"A": 1})]
                role_error_message = "failed: {error:>10}"

    def test_every_message_placeholder_its_render_site_passes_is_accepted(
        self, clean_role_registries
    ):
        """The table's placeholders match what the hooks actually format with."""

        class _AllPlaceholders(RolesLayoutView):
            categories = [RoleCategory(name="AllPlaceholders", roles={"A": 1})]
            assigned_message = "{role} in {category}"
            removed_message = "{role} out of {category}"
            required_message = "keep one {role} in {category}"
            swap_message = "{role} in {category}, dropped {removed}"
            role_error_message = "failed: {error}"

        assert (
            _AllPlaceholders.swap_message.format(role="r", category="c", removed="x")
            == "r in c, dropped x"
        )


# // ========================================( Cardinality Behavior )======================================== // #


class _SampleRolesForClick(RolesLayoutView):
    categories = [
        RoleCategory(name="ClickNormal", roles={"A": 2001, "B": 2002}),
        RoleCategory(
            name="ClickExclusive",
            roles={"C": 2003, "D": 2004},
            exclusive=True,
        ),
        RoleCategory(
            name="ClickRequired",
            roles={"E": 2005, "F": 2006},
            required=True,
        ),
    ]


class TestCardinalityBehavior:
    """_handle_role_click applies cardinality rules correctly."""

    async def test_normal_add(self):
        role = _make_role(2001, "A")
        member = _make_member(roles=[])
        interaction = _make_interaction(member, guild_roles=[role])
        cat = _SampleRolesForClick.categories[0]

        await _SampleRolesForClick._handle_role_click(interaction, cat, 2001)

        member.add_roles.assert_called_once()
        assert member.add_roles.call_args.args == (role,)
        # No swap occurred, so assigned_message fires (not swap_message)
        interaction.response.send_message.assert_called_once()
        msg = interaction.response.send_message.call_args.args[0]
        assert "Gave you" in msg and "A" in msg

    async def test_normal_remove(self):
        role = _make_role(2001, "A")
        member = _make_member(roles=[role])
        interaction = _make_interaction(member, guild_roles=[role])
        cat = _SampleRolesForClick.categories[0]

        await _SampleRolesForClick._handle_role_click(interaction, cat, 2001)

        member.remove_roles.assert_called_once()
        msg = interaction.response.send_message.call_args.args[0]
        assert "Removed" in msg and "A" in msg

    async def test_exclusive_swap(self):
        """Adding C when D is active adds C, then removes D."""
        role_c = _make_role(2003, "C")
        role_d = _make_role(2004, "D")
        member = _make_member(roles=[role_d])
        calls = MagicMock()
        calls.attach_mock(member.add_roles, "add")
        calls.attach_mock(member.remove_roles, "remove")
        interaction = _make_interaction(member, guild_roles=[role_c, role_d])
        cat = _SampleRolesForClick.categories[1]

        await _SampleRolesForClick._handle_role_click(interaction, cat, 2003)

        assert [(c[0], c.args) for c in calls.mock_calls] == [
            ("add", (role_c,)),
            ("remove", (role_d,)),
        ]
        # swap_message fired, not assigned_message
        msg = interaction.response.send_message.call_args.args[0]
        assert "Switched" in msg

    async def test_exclusive_add_first_fires_assigned(self):
        """Adding C when nothing in category is active fires assigned_message."""
        role_c = _make_role(2003, "C")
        member = _make_member(roles=[])
        interaction = _make_interaction(member, guild_roles=[role_c])
        cat = _SampleRolesForClick.categories[1]

        await _SampleRolesForClick._handle_role_click(interaction, cat, 2003)

        member.add_roles.assert_called_once()
        member.remove_roles.assert_not_called()
        msg = interaction.response.send_message.call_args.args[0]
        assert "Gave you" in msg

    async def test_required_block_last_removal(self):
        """Removing E when it's the only ClickRequired role is rejected."""
        role_e = _make_role(2005, "E")
        member = _make_member(roles=[role_e])
        interaction = _make_interaction(member, guild_roles=[role_e])
        cat = _SampleRolesForClick.categories[2]

        await _SampleRolesForClick._handle_role_click(interaction, cat, 2005)

        member.remove_roles.assert_not_called()
        msg = interaction.response.send_message.call_args.args[0]
        assert "must keep" in msg or "at least one" in msg

    async def test_required_allows_removal_when_another_active(self):
        """Removing E when F is also active succeeds."""
        role_e = _make_role(2005, "E")
        role_f = _make_role(2006, "F")
        member = _make_member(roles=[role_e, role_f])
        interaction = _make_interaction(member, guild_roles=[role_e, role_f])
        cat = _SampleRolesForClick.categories[2]

        await _SampleRolesForClick._handle_role_click(interaction, cat, 2005)

        member.remove_roles.assert_called_once()
        msg = interaction.response.send_message.call_args.args[0]
        assert "Removed" in msg

    async def test_role_not_found_fires_error(self):
        member = _make_member()
        interaction = _make_interaction(member, guild_roles=[])
        cat = _SampleRolesForClick.categories[0]

        await _SampleRolesForClick._handle_role_click(interaction, cat, 9999)

        member.add_roles.assert_not_called()
        member.remove_roles.assert_not_called()
        msg = interaction.response.send_message.call_args.args[0]
        assert "not found" in msg.lower() or "error" in msg.lower()

    async def test_a_role_the_category_no_longer_offers_is_refused(self):
        # A button left live from an older post of the panel carries the role
        # in its custom_id, whatever the category now lists.
        stale = _make_role(7777, "Removed")
        member = _make_member()
        interaction = _make_interaction(member, guild_roles=[stale])
        cat = _SampleRolesForClick.categories[0]

        await _SampleRolesForClick._handle_role_click(interaction, cat, 7777)

        member.add_roles.assert_not_called()
        member.remove_roles.assert_not_called()
        msg = interaction.response.send_message.call_args.args[0]
        assert "no longer offered" in msg


# // ========================================( Hook Overrides )======================================== // #


class TestHookOverrides:
    """User can override on_role_* classmethods for custom behavior."""

    async def test_on_role_assigned_override_fires(self, clean_role_registries):
        captured = {}

        class _CustomHook(RolesLayoutView):
            categories = [RoleCategory(name="HookOverride", roles={"A": 3001})]

            @classmethod
            async def on_role_assigned(cls, interaction, member, role, category):
                captured["fired"] = True
                captured["role_name"] = role.name
                captured["category_name"] = category.name
                # Still respond so the interaction is acked
                await super().on_role_assigned(interaction, member, role, category)

        role = _make_role(3001, "A")
        member = _make_member(roles=[])
        interaction = _make_interaction(member, guild_roles=[role])
        cat = _CustomHook.categories[0]

        await _CustomHook._handle_role_click(interaction, cat, 3001)

        assert captured.get("fired") is True
        assert captured["role_name"] == "A"
        assert captured["category_name"] == "HookOverride"

    async def test_a_synchronous_override_fires(self, clean_role_registries):
        """A hook that needs no await is written ``def``, and must work.

        The dispatch bare-awaited the hook, so a sync override returned
        None and the await raised TypeError. The handler catches only
        Forbidden and the transport errors, and a role button is a
        DynamicItem with no _scheduled_task beneath it, so that TypeError
        escaped to the user as "This interaction failed".
        """
        captured = {}

        class _SyncHook(RolesLayoutView):
            categories = [RoleCategory(name="SyncHook", roles={"B": 3002})]

            @classmethod
            def on_role_assigned(cls, interaction, member, role, category):
                captured["role_name"] = role.name

        role = _make_role(3002, "B")
        member = _make_member(roles=[])
        interaction = _make_interaction(member, guild_roles=[role])

        await _SyncHook._handle_role_click(interaction, _SyncHook.categories[0], 3002)

        assert captured.get("role_name") == "B"

    async def test_a_synchronous_on_role_removed_fires(self, clean_role_registries):
        """Each dispatch awaits through its own await_maybe, so a sibling
        site can regress alone. Removal is the one a member reaches by
        clicking a role they already hold."""
        captured = {}

        class _SyncRemoved(RolesLayoutView):
            categories = [RoleCategory(name="SyncRemoved", roles={"B": 3012})]

            @classmethod
            def on_role_removed(cls, interaction, member, role, category):
                captured["role_name"] = role.name

        role = _make_role(3012, "B")
        member = _make_member(roles=[role])
        interaction = _make_interaction(member, guild_roles=[role])

        await _SyncRemoved._handle_role_click(interaction, _SyncRemoved.categories[0], 3012)

        assert captured.get("role_name") == "B"

    async def test_a_synchronous_on_role_swap_fires(self, clean_role_registries):
        """An exclusive category swaps rather than adds, and reports both
        sides through its own dispatch site."""
        captured = {}

        class _SyncSwap(RolesLayoutView):
            categories = [
                RoleCategory(name="SyncSwap", roles={"B": 3022, "C": 3023}, exclusive=True)
            ]

            @classmethod
            def on_role_swap(cls, interaction, member, role_added, roles_removed, category):
                captured["swap"] = (role_added.name, [r.name for r in roles_removed])

        held = _make_role(3022, "B")
        wanted = _make_role(3023, "C")
        member = _make_member(roles=[held])
        interaction = _make_interaction(member, guild_roles=[held, wanted])

        await _SyncSwap._handle_role_click(interaction, _SyncSwap.categories[0], 3023)

        assert captured.get("swap") == ("C", ["B"])

    async def test_a_synchronous_on_role_error_fires(self, clean_role_registries):
        """The error dispatch is reached without touching Discord: a button
        naming a role the guild no longer has routes straight to it."""
        captured = {}

        class _SyncError(RolesLayoutView):
            categories = [RoleCategory(name="SyncError", roles={"B": 3032})]

            @classmethod
            def on_role_error(cls, interaction, error):
                captured["error"] = str(error)

        member = _make_member(roles=[])
        interaction = _make_interaction(member, guild_roles=[])

        await _SyncError._handle_role_click(interaction, _SyncError.categories[0], 3032)

        assert "3032" in captured.get("error", "")


# // ========================================( Persistent Variant )======================================== // #


class TestPersistentRolesLayoutView:
    """MRO composition and persistent defaults work."""

    def test_mro_includes_persistent_mixin(self):
        assert _PersistentMixin in PersistentRolesLayoutView.__mro__
        assert RolesLayoutView in PersistentRolesLayoutView.__mro__
        assert _BaseRolesMixin in PersistentRolesLayoutView.__mro__

    def test_persistent_defaults_override_base(self):
        # Base RolesLayoutView: exit_policy = "delete"
        # Persistent variant: exit_policy = "disable"
        assert RolesLayoutView.exit_policy == "delete"
        assert PersistentRolesLayoutView.exit_policy == "disable"

    def test_persistent_variant_registers_categories(self, clean_role_registries):
        class _PersistentSubclass(PersistentRolesLayoutView):
            categories = [RoleCategory(name="PersistentCat", roles={"X": 4001})]

        slug = _category_slug("PersistentCat")
        assert slug in _role_category_registry
        assert _role_view_class_registry[slug] is _PersistentSubclass

    def test_on_restore_signature_matches_persistent_base(self):
        """``on_restore`` is async with the ``(self, bot)`` shape required
        by the persistence rehydration path.
        """
        import inspect

        method = PersistentRolesLayoutView.on_restore
        assert inspect.iscoroutinefunction(method)
        sig = inspect.signature(method)
        assert list(sig.parameters.keys()) == ["self", "bot"]

    async def test_on_restore_rebuilds_and_ships_edit(self, clean_role_registries):
        """``on_restore`` re-runs ``build_ui`` and ``refresh`` so source-code
        edits to ``categories`` propagate to the displayed message on
        the next bot start.
        """

        class _RestoreRoles(PersistentRolesLayoutView):
            categories = [RoleCategory(name="RestoreCat", roles={"A": 7001, "B": 7002})]

        view = _RestoreRoles(persistence_key="test-restore-roles")

        mock_message = MagicMock()
        mock_message.id = 12345
        mock_message.edit = AsyncMock()
        view._message = mock_message

        # Bypass the render-hash short-circuit so the edit ships even
        # when the rebuilt tree matches what ``__init__``'s build_ui
        # cached. Production restart flows hit this path via either a
        # categories change or a tree_digest miss on first restore.
        forget_screen(view)

        await view.on_restore(bot=MagicMock())

        assert len(view.children) >= 2
        mock_message.edit.assert_called_once()
        assert mock_message.edit.call_args.kwargs.get("view") is view


# // ========================================( Initial Render )======================================== // #


class TestInitialRender:
    """``build_ui()`` runs at construction so ``send()`` never ships an empty
    V2 message (Discord error 50006: Cannot send an empty message).
    """

    def test_base_view_has_children_after_init(self, clean_role_registries):
        class _RenderableRoles(RolesLayoutView):
            categories = [
                RoleCategory(name="InitialCat", roles={"A": 5001, "B": 5002}),
            ]

        view = _RenderableRoles()
        # Default title TextDisplay + one Container per category
        assert len(view.children) >= 2

    def test_persistent_view_has_children_after_init(self, clean_role_registries):
        class _RenderablePersistentRoles(PersistentRolesLayoutView):
            categories = [
                RoleCategory(name="PersistentInitialCat", roles={"X": 6001}),
            ]

        view = _RenderablePersistentRoles(persistence_key="test-roles-init")
        assert len(view.children) >= 2


# // ========================================( Dynamic Button Integration )======================================== // #


class TestDynamicButtonIntegration:
    """_RoleToggleButton is registered as a DynamicPersistentButton subclass."""

    def test_role_toggle_button_in_dynamic_registry(self):
        from cascadeui.components.base import _dynamic_button_classes

        key = f"{_RoleToggleButton.__module__}.{_RoleToggleButton.__qualname__}"
        assert key in _dynamic_button_classes
        assert _dynamic_button_classes[key] is _RoleToggleButton

    def test_button_custom_id_encodes_category_and_role(self):
        button = _RoleToggleButton(category_slug="test_slug", role_id=9999, label="TestLabel")
        assert button.item.custom_id == "roles:test_slug:9999"

    async def test_a_click_on_a_keyed_button_reaches_its_category(self, clean_role_registries):
        """A click rebuilds the button from its id, so the key has to survive
        the template's match as well as the build."""
        from helpers import make_interaction

        class _Keyed(RolesLayoutView):
            categories = [RoleCategory(name="Keyed Colors", roles={"Red": 111}, key="paint-v2")]

        card = _Keyed.build_category_card(_Keyed.categories[0])
        (built,) = [i for i in card.walk_children() if isinstance(i, _RoleToggleButton)]
        assert built.item.custom_id == "roles:paint-v2:111"
        match = _RoleToggleButton.__discord_ui_compiled_template__.fullmatch(built.item.custom_id)
        click = make_interaction(message=MagicMock(id=5002))
        click.user = _make_member(roles=[])
        click.guild = MagicMock(spec=discord.Guild)
        click.guild.get_role = MagicMock(return_value=_make_role(111, "Red"))

        button = await _RoleToggleButton.from_custom_id(click, built.item, match)
        await button.callback(click)

        assert (button.category_slug, button.role_id) == ("paint-v2", 111)
        click.user.add_roles.assert_awaited_once()

    async def test_a_double_click_changes_the_role_once(self, caplog):
        """Both clicks reported the member's roles from before the first
        change, so the second granted the role again (and confirmed it again),
        or took it back once the change showed."""
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        role = _make_role(2001, "A")
        member = _make_member(roles=[])
        adding = asyncio.Event()
        release = asyncio.Event()

        async def add_roles(*roles, **kwargs):
            adding.set()
            await release.wait()
            member.roles = [*member.roles, *roles]

        member.add_roles = AsyncMock(side_effect=add_roles)
        slug = _category_slug(_SampleRolesForClick.categories[0].name)
        button = _RoleToggleButton(category_slug=slug, role_id=2001)
        first = asyncio.create_task(button.on_click(_make_interaction(member, guild_roles=[role])))
        await asyncio.wait_for(adding.wait(), 1)

        second = asyncio.create_task(button.on_click(_make_interaction(member, guild_roles=[role])))
        for _ in range(5):
            await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)

        member.add_roles.assert_awaited_once()
        member.remove_roles.assert_not_awaited()
        assert any(
            "Dropped a click" in r.getMessage() and "still being toggled" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )

    async def test_a_role_click_puts_off_a_session_panels_timeout(self):
        """Role buttons are dynamic, so a click never reached the panel, and
        a session panel froze its role buttons ``timeout`` seconds after it
        was posted while members were still using it."""
        from helpers import make_interaction

        view = _SampleRolesForClick(interaction=make_interaction(), timeout=60)
        await view.send()
        view._message = MagicMock(id=5001)
        view._BaseView__timeout_expiry = 0.0  # long past
        click = make_interaction(message=view._message)
        click.user = _make_member(roles=[])
        click.guild = MagicMock(spec=discord.Guild)
        click.guild.get_role = MagicMock(return_value=_make_role(2001, "A"))
        slug = _category_slug(_SampleRolesForClick.categories[0].name)

        before = time.monotonic()
        await _RoleToggleButton(category_slug=slug, role_id=2001).callback(click)

        assert before + 60 <= view._BaseView__timeout_expiry <= time.monotonic() + 60
        click.user.add_roles.assert_awaited_once()
        await view.exit()

    async def test_a_click_after_the_first_is_handled_toggles_again(self):
        role = _make_role(2001, "A")
        member = _make_member(roles=[])

        async def add_roles(*roles, **kwargs):
            member.roles = [*member.roles, *roles]

        member.add_roles = AsyncMock(side_effect=add_roles)
        slug = _category_slug(_SampleRolesForClick.categories[0].name)
        button = _RoleToggleButton(category_slug=slug, role_id=2001)
        await button.on_click(_make_interaction(member, guild_roles=[role]))

        await button.on_click(_make_interaction(member, guild_roles=[role]))

        member.remove_roles.assert_awaited_once()


class TestDynamicButtonsFreezeAndRender:
    """A role button is a DynamicItem: its label and disabled state live on the
    button it wraps. The teardown freeze and the render digest read the
    wrapper, so an exit left every role button live and a render that only
    disabled one was skipped as unchanged.
    """

    async def test_exit_freezes_the_role_buttons(self, clean_role_registries):
        from helpers import make_interaction as _interaction

        class _Panel(PersistentRolesLayoutView):
            categories = [RoleCategory(name="FreezeCat", roles={"A": 8001, "B": 8002})]

        panel = _Panel(persistence_key="freeze-roles", interaction=_interaction())
        await panel.send()
        message = panel._message

        await panel.exit()

        message.edit.assert_awaited()
        frozen = message.edit.await_args.kwargs["view"]
        buttons = [i.item for i in frozen.walk_children() if isinstance(i, _RoleToggleButton)]
        assert len(buttons) == 2 and all(b.disabled for b in buttons)

    async def test_a_refresh_after_disabling_a_role_button_ships(self, clean_role_registries):
        from helpers import make_interaction as _interaction

        from cascadeui import RenderOutcome

        class _Panel(RolesLayoutView):
            categories = [RoleCategory(name="DigestCat", roles={"A": 8101})]

        panel = _Panel(interaction=_interaction())
        await panel.send()
        (button,) = [i for i in panel.walk_children() if isinstance(i, _RoleToggleButton)]
        button.item.disabled = True

        assert await panel.refresh() == RenderOutcome.RENDERED


class TestRespondSafe:
    """``respond_safe`` is the public is_done-aware responder for the hook classmethods."""

    async def test_root_export(self):
        from cascadeui import respond_safe as exported

        assert callable(exported)

    async def test_open_slot_uses_send_message(self):
        from helpers import make_interaction

        from cascadeui import respond_safe

        interaction = make_interaction(is_done=False)
        await respond_safe(interaction, "hi", ephemeral=True)
        interaction.response.send_message.assert_awaited_once()
        interaction.followup.send.assert_not_awaited()

    async def test_acked_slot_uses_followup(self):
        from helpers import make_interaction

        from cascadeui import respond_safe

        interaction = make_interaction(is_done=True)
        await respond_safe(interaction, "hi", ephemeral=True)
        interaction.followup.send.assert_awaited_once()
        interaction.response.send_message.assert_not_awaited()


class _RoleErrorProbeView(RolesLayoutView):
    """Declared once: category names are globally unique per process, so a
    class defined inside a parametrized test would collide with itself."""

    categories = [RoleCategory(name="ProbeErrColors", roles={"Blue": 123})]
    seen: list = []

    @classmethod
    async def on_role_error(cls, interaction, exc):
        cls.seen.append(type(exc).__name__)


class TestRoleErrorsRouteThroughTheHook:
    """`_RoleToggleButton` is a DynamicItem with no `_scheduled_task` beneath it.

    An exception escaping `_handle_role_click` therefore reaches the user as a
    bare "interaction failed" rather than through `on_role_error`, so the catch
    owes every sibling of `HTTPException` -- including the transport errors
    that carry no HTTP status at all.
    """

    @pytest.mark.parametrize(
        "error",
        [
            discord.HTTPException(MagicMock(status=500), "boom"),
            discord.RateLimited(retry_after=1.0),
            aiohttp.ClientOSError(104, "reset"),
            aiohttp.ConnectionTimeoutError("connect"),
            # aiohttp's total timeout: a plain TimeoutError, no ClientError.
            asyncio.TimeoutError(),
        ],
        ids=["http", "ratelimited", "reset", "connect-timeout", "total-timeout"],
    )
    async def test_every_failure_shape_reaches_on_role_error(self, error):
        _RoleErrorProbeView.seen = []

        role = MagicMock()
        role.id = 123
        role.name = "Blue"
        member = MagicMock()
        member.roles = []
        member.add_roles = AsyncMock(side_effect=error)
        member.remove_roles = AsyncMock(side_effect=error)

        interaction = MagicMock()
        interaction.guild.get_role.return_value = role
        interaction.user = member

        await _RoleErrorProbeView._handle_role_click(
            interaction, _RoleErrorProbeView.categories[0], 123
        )

        assert _RoleErrorProbeView.seen == [
            type(error).__name__
        ], "the hook must see it, not the user"


class _RoleHookFailsProbeView(RolesLayoutView):
    """Role hooks that raise: a confirmation after the role change landed, and
    the required-category block, where no change is made."""

    categories = [
        RoleCategory(name="ProbeHookFails", roles={"Green": 456}),
        RoleCategory(name="ProbeHookRequired", roles={"Red": 789}, required=True),
    ]
    seen: list = []
    failure: BaseException = None

    @classmethod
    async def on_role_assigned(cls, interaction, member, role, category):
        raise cls.failure

    @classmethod
    async def on_role_required_block(cls, interaction, member, role, category):
        raise cls.failure

    @classmethod
    async def on_role_error(cls, interaction, exc):
        cls.seen.append(type(exc).__name__)


class TestARoleHookFailureIsNotAFailedToggle:
    """The change and the hook that reports it are separate steps.

    A Discord error from the hook reached ``on_role_error``, which told the
    member the toggle failed, after the role had changed or, from
    ``on_role_required_block``, when no change was made.
    """

    def _member(self, roles):
        member = MagicMock()
        member.roles = roles
        member.add_roles = AsyncMock()
        member.remove_roles = AsyncMock()
        return member

    def _interaction(self, role, member):
        interaction = MagicMock()
        interaction.guild.get_role.return_value = role
        interaction.user = member
        return interaction

    @pytest.mark.parametrize(
        "failure",
        [discord.HTTPException(MagicMock(status=500), "boom"), asyncio.TimeoutError()],
        ids=["http", "timeout"],
    )
    async def test_a_failing_assigned_hook_is_not_reported_as_a_failed_toggle(self, failure):
        _RoleHookFailsProbeView.seen = []
        _RoleHookFailsProbeView.failure = failure
        role = MagicMock(id=456)
        role.name = "Green"
        member = self._member([])

        with pytest.raises(type(failure)):
            await _RoleHookFailsProbeView._handle_role_click(
                self._interaction(role, member), _RoleHookFailsProbeView.categories[0], 456
            )

        member.add_roles.assert_awaited_once()
        assert _RoleHookFailsProbeView.seen == []

    async def test_a_failing_required_block_hook_is_not_reported_as_a_failed_toggle(self):
        _RoleHookFailsProbeView.seen = []
        _RoleHookFailsProbeView.failure = asyncio.TimeoutError()
        role = MagicMock(id=789)
        role.name = "Red"
        member = self._member([role])

        with pytest.raises(asyncio.TimeoutError):
            await _RoleHookFailsProbeView._handle_role_click(
                self._interaction(role, member), _RoleHookFailsProbeView.categories[1], 789
            )

        member.remove_roles.assert_not_awaited()
        assert _RoleHookFailsProbeView.seen == []

    async def test_the_default_error_notice_names_a_timeout(self):
        """A timeout carries no text, so the notice read "Could not update
        roles: " with nothing after it."""
        interaction = MagicMock()
        interaction.response.is_done.return_value = False
        interaction.response.send_message = AsyncMock()

        await RolesLayoutView.on_role_error(interaction, asyncio.TimeoutError())

        sent = interaction.response.send_message.await_args.args[0]
        assert sent == "Could not update roles: TimeoutError"


class TestARolesPanelWhoseOnLoadSkipsSuper:
    """The panel's own ``on_load`` runs after an override that never calls it,
    so a heading set on the instance after construction still shows in the
    first message."""

    async def test_an_instance_title_shows(self, clean_role_registries):
        from discord.ui import TextDisplay
        from helpers import make_interaction

        class _Panel(RolesLayoutView):
            categories = [RoleCategory(name="OnLoadColors", roles={"Red": 3001})]

            async def on_load(self):
                pass

        view = _Panel(interaction=make_interaction())
        view.title = "Pick a color"
        await view.send()

        texts = [i.content for i in view.walk_children() if isinstance(i, TextDisplay)]
        assert "## Pick a color" in texts


# // ========================================( Clicks Take Turns )======================================== // #


class _RoleServer:
    """A server's record of one member's roles.

    A click's member carries the roles as they were when the click was made,
    as Discord's payload does; ``fetch_member`` reads them as they are now. A
    role change waits on ``gate`` while it is applied.
    """

    def __init__(self, held, roles, *, forbidden=(), user_id=42):
        self.held = list(held)
        self.roles = list(roles)
        self.forbidden = set(forbidden)
        self.user_id = user_id
        self.gate = asyncio.Event()
        self.gate.set()
        self.changing = asyncio.Event()
        self.started = 0
        self.fetched = 0

    def member(self):
        member = _make_member(user_id=self.user_id, roles=list(self.held))

        async def add_roles(*roles, **kwargs):
            self.started += 1
            self.changing.set()
            await self.gate.wait()
            if any(r.id in self.forbidden for r in roles):
                raise discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Access")
            self.held += [r for r in roles if r not in self.held]

        async def remove_roles(*roles, **kwargs):
            self.started += 1
            self.changing.set()
            await self.gate.wait()
            self.held = [r for r in self.held if r not in roles]

        member.add_roles = AsyncMock(side_effect=add_roles)
        member.remove_roles = AsyncMock(side_effect=remove_roles)
        return member

    def click(self):
        interaction = _make_interaction(self.member(), guild_roles=self.roles)

        async def fetch_member(member_id):
            self.fetched += 1
            return self.member()

        interaction.guild.fetch_member = AsyncMock(side_effect=fetch_member)
        return interaction


def _press(category, role_id, interaction):
    slug = _category_slug(category.name)
    return _RoleToggleButton(category_slug=slug, role_id=role_id).on_click(interaction)


async def _one_after_another(server, category, first, second):
    """Click ``first``, then ``second`` while the first change is still applying.

    Both clicks are made before either lands, so both carry the member's
    roles from before.
    """
    (first_role, first_click), (second_role, second_click) = first, second
    server.gate.clear()
    running = asyncio.create_task(_press(category, first_role, first_click))
    await asyncio.wait_for(server.changing.wait(), 5)
    queued = asyncio.create_task(_press(category, second_role, second_click))
    for _ in range(5):
        await asyncio.sleep(0)
    server.gate.set()
    await asyncio.wait_for(asyncio.gather(running, queued), 5)


class TestClicksInOneCategoryTakeTurns:
    """A click's member carries the roles from before any click still in
    flight landed, so two quick clicks in one category each applied the
    exclusive and required rules to an out-of-date list: an exclusive
    category kept both roles, and a required one lost its last."""

    async def test_an_exclusive_category_ends_with_one_role(self):
        cat = _SampleRolesForClick.categories[1]
        c, d = _make_role(2003, "C"), _make_role(2004, "D")
        server = _RoleServer([], [c, d])
        second = server.click()

        await _one_after_another(server, cat, (2003, server.click()), (2004, second))

        assert server.held == [d]
        assert server.fetched == 1
        assert (
            second.response.send_message.await_args.args[0] == "Switched to **D** (removed **C**)."
        )
        assert (42, _category_slug(cat.name)) not in _role_category_turns
        assert (42, 2004) not in _role_clicks_in_flight

    async def test_a_required_category_keeps_its_last_role(self):
        cat = _SampleRolesForClick.categories[2]
        e, f = _make_role(2005, "E"), _make_role(2006, "F")
        server = _RoleServer([e, f], [e, f])
        second = server.click()

        await _one_after_another(server, cat, (2005, server.click()), (2006, second))

        assert server.held == [f]
        assert second.response.send_message.await_args.args[0] == (
            "You must keep at least one **ClickRequired** role."
        )

    async def test_a_click_arriving_while_a_queued_one_runs_waits_its_turn(self):
        """The first click's end would drop the category's turn while the
        second still waited in line, and a third click would make a turn of
        its own and run beside the second."""
        cat = _SampleRolesForClick.categories[0]
        a, b = _make_role(2001, "A"), _make_role(2002, "B")
        server = _RoleServer([], [a, b])
        server.gate.clear()
        first = asyncio.create_task(_press(cat, 2001, server.click()))
        await asyncio.wait_for(server.changing.wait(), 5)
        queued = asyncio.create_task(_press(cat, 2002, server.click()))
        for _ in range(5):
            await asyncio.sleep(0)
        # The first change goes through; the queued click's change is held.
        server.gate.set()
        await asyncio.sleep(0)
        server.gate.clear()
        await asyncio.wait_for(first, 5)
        for _ in range(5):
            await asyncio.sleep(0)
        assert server.started == 2

        third = asyncio.create_task(_press(cat, 2001, server.click()))
        for _ in range(5):
            await asyncio.sleep(0)

        assert server.started == 2
        server.gate.set()
        await asyncio.wait_for(asyncio.gather(queued, third), 5)
        assert server.held == [b]
        assert server.fetched == 2

    async def test_a_click_that_did_not_wait_reads_no_member(self):
        cat = _SampleRolesForClick.categories[1]
        c = _make_role(2003, "C")
        server = _RoleServer([], [c])

        await _press(cat, 2003, server.click())

        assert server.held == [c]
        assert server.fetched == 0

    async def test_a_click_that_cannot_read_the_member_changes_nothing(self, caplog):
        cat = _SampleRolesForClick.categories[1]
        c, d = _make_role(2003, "C"), _make_role(2004, "D")
        server = _RoleServer([], [c, d])
        second = server.click()
        unavailable = discord.HTTPException(MagicMock(status=503, reason="Unavailable"), "down")
        second.guild.fetch_member = AsyncMock(side_effect=unavailable)

        await _one_after_another(server, cat, (2003, server.click()), (2004, second))

        assert server.held == [c]
        second.user.add_roles.assert_not_awaited()
        assert second.response.send_message.await_args.args[0].startswith("Could not update roles")
        assert any(
            r.levelno == logging.WARNING and "Could not read" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )

    async def test_clicks_in_another_category_do_not_wait(self):
        normal, exclusive = _SampleRolesForClick.categories[:2]
        a, c = _make_role(2001, "A"), _make_role(2003, "C")
        server = _RoleServer([], [a, c])
        server.gate.clear()
        running = asyncio.create_task(_press(normal, 2001, server.click()))
        await asyncio.wait_for(server.changing.wait(), 5)
        other = server.click()
        beside = asyncio.create_task(_press(exclusive, 2003, other))
        for _ in range(5):
            await asyncio.sleep(0)

        other.user.add_roles.assert_awaited_once()
        server.gate.set()
        await asyncio.wait_for(asyncio.gather(running, beside), 5)
        assert server.fetched == 0

    async def test_another_members_clicks_do_not_wait(self):
        cat = _SampleRolesForClick.categories[1]
        c, d = _make_role(2003, "C"), _make_role(2004, "D")
        first, second = _RoleServer([], [c, d], user_id=1), _RoleServer([], [c, d], user_id=2)
        first.gate.clear()
        running = asyncio.create_task(_press(cat, 2003, first.click()))
        await asyncio.wait_for(first.changing.wait(), 5)

        await asyncio.wait_for(_press(cat, 2004, second.click()), 5)

        assert second.held == [d] and second.fetched == 0
        first.gate.set()
        await asyncio.wait_for(running, 5)

    def test_clicks_destroyed_with_their_loop_hold_nothing(self):
        """A click whose loop closed without cancelling it runs no cleanup, so
        its records stayed: the member's next click on that role in the next
        loop (a restart in the same process) was dropped, and the next two
        clicks in the category waited on a lock bound to the closed loop."""
        cat = _SampleRolesForClick.categories[1]
        c, d = _make_role(2003, "C"), _make_role(2004, "D")
        old = _RoleServer([], [c, d])
        loop = asyncio.new_event_loop()

        async def start():
            old.gate.clear()
            running = asyncio.get_running_loop()
            first = running.create_task(_press(cat, 2003, old.click()))
            await old.changing.wait()
            queued = running.create_task(_press(cat, 2004, old.click()))
            for _ in range(5):
                await asyncio.sleep(0)
            return first, queued

        first, queued = loop.run_until_complete(start())
        loop.close()
        # The queued click leaves the lock's line before the holder lets go.
        for task in (queued, first):
            task._log_destroy_pending = False  # destroyed with its loop, by design here
            task.get_coro().close()

        new = _RoleServer([], [c, d])

        async def restart():
            second = new.click()
            await _one_after_another(new, cat, (2003, new.click()), (2004, second))
            return second

        second = asyncio.run(restart())
        assert new.held == [d]
        assert (
            second.response.send_message.await_args.args[0] == "Switched to **D** (removed **C**)."
        )


class TestASwapAddsTheNewRoleFirst:
    """An exclusive swap removed the old role before adding the new one, so a
    new role Discord refused (one above the bot's) left the member with
    neither."""

    async def test_a_refused_new_role_leaves_the_old_one(self):
        cat = _SampleRolesForClick.categories[1]
        c, d = _make_role(2003, "C"), _make_role(2004, "D")
        server = _RoleServer([d], [c, d], forbidden={2003})
        click = server.click()

        await _press(cat, 2003, click)

        assert server.held == [d]
        click.user.remove_roles.assert_not_awaited()
        assert click.response.send_message.await_args.args[0].startswith("Could not update roles")


# // ========================================( Panel Class On Click )======================================== // #


class _DispatchBase(RolesLayoutView):
    categories = [RoleCategory(name="DispatchColors", roles={"Red": 4001})]
    assigned_message = "Base gave you {role}."


class _DispatchFriendly(_DispatchBase):
    assigned_message = "Friendly gave you {role}."


class TestAClickRunsThePanelsOwnClass:
    """The registry files a category under the class that declared it, so a
    click on a subclass's panel ran the parent's replies and hooks."""

    async def _reply(self, message):
        red = _make_role(4001, "Red")
        interaction = _make_interaction(_make_member(), guild_roles=[red])
        interaction.message = message
        await _press(_DispatchBase.categories[0], 4001, interaction)
        return interaction.response.send_message.await_args.args[0]

    async def _shown(self, cls, message_id):
        from helpers import make_interaction

        view = cls(interaction=make_interaction())
        await view.send()
        view._message = MagicMock(id=message_id, edit=AsyncMock())
        return view

    async def test_a_click_on_a_subclass_panel_runs_the_subclass(self):
        view = await self._shown(_DispatchFriendly, 5101)
        try:
            assert await self._reply(view._message) == "Friendly gave you Red."
        finally:
            await view.exit()

    async def test_a_click_with_no_live_panel_runs_the_declaring_class(self):
        assert await self._reply(MagicMock(id=5102)) == "Base gave you Red."

    async def test_another_class_on_the_message_is_not_used(self):
        view = await self._shown(_SampleRolesForClick, 5103)
        try:
            assert await self._reply(view._message) == "Base gave you Red."
        finally:
            await view.exit()


# // ========================================( Hooks Called On The Class )======================================== // #


class TestHooksCalledOnTheClass:
    """A role click has no panel instance, so the library calls these hooks on
    the class; one written as a plain method got the interaction as ``self``
    and failed on the first click (the card's format hooks, on the panel's
    first build)."""

    @staticmethod
    def _define(name, hook, *bases, **body):
        return type(
            "_Panel",
            (*bases, RolesLayoutView),
            {
                name: hook,
                "categories": [RoleCategory(name=f"Plain {name}", roles={"Red": 4101})],
                "__module__": __name__,
                **body,
            },
        )

    @pytest.mark.parametrize("name", _ROLE_EVENT_HOOKS)
    def test_a_plain_event_hook_is_refused(self, name, clean_role_registries):
        async def hook(self, *args):
            pass

        with pytest.raises(TypeError, match=rf"(?s){name} is a plain method.*@classmethod"):
            self._define(name, hook)

    @pytest.mark.parametrize("name", _ROLE_FORMAT_HOOKS)
    def test_a_plain_format_hook_is_refused(self, name, clean_role_registries):
        def hook(self, *args):
            return None

        with pytest.raises(TypeError, match=rf"(?s){name} is a plain method.*@classmethod"):
            self._define(name, hook)

    def test_a_plain_hook_on_a_mixin_is_refused(self, clean_role_registries):
        class _Replies:
            async def on_role_assigned(self, interaction, member, role, category):
                pass

        with pytest.raises(TypeError, match="on_role_assigned is a plain method"):
            type(
                "_Panel",
                (_Replies, RolesLayoutView),
                {
                    "categories": [RoleCategory(name="Mixin Colors", roles={"Red": 4102})],
                    "__module__": __name__,
                },
            )

    def test_a_static_hook_is_accepted(self, clean_role_registries):
        async def hook(interaction, member, role, category):
            pass

        self._define("on_role_assigned", staticmethod(hook))

    def test_a_plain_format_hook_beside_the_classs_own_card_is_accepted(
        self, clean_role_registries
    ):
        from discord.ui import Container, TextDisplay
        from helpers import make_interaction

        def format_category_title(self, category):
            return category.name.upper()

        def build_category_card(self, category):
            return Container(TextDisplay(self.format_category_title(category)))

        cls = self._define(
            "format_category_title",
            format_category_title,
            build_category_card=build_category_card,
        )

        view = cls(interaction=make_interaction())
        texts = [i.content for i in view.walk_children() if isinstance(i, TextDisplay)]
        assert "PLAIN FORMAT_CATEGORY_TITLE" in texts


# // ========================================( Button Faces )======================================== // #


class TestButtonFaces:
    """Discord refuses a button that shows neither a label nor an emoji; an
    empty label showed the category's slug instead."""

    @staticmethod
    def _buttons(label, emoji):
        class _Faces(RolesLayoutView):
            categories = [RoleCategory(name="Face Colors", roles={"Red": 4201})]

            @classmethod
            def format_button_label(cls, role_name, role_id, category):
                return label

            @classmethod
            def format_button_emoji(cls, role_name, role_id, category):
                return emoji

        card = _Faces.build_category_card(_Faces.categories[0])
        return [i for i in card.walk_children() if isinstance(i, _RoleToggleButton)]

    @pytest.mark.parametrize("label", ["", None])
    def test_no_label_with_an_emoji_shows_the_emoji_alone(self, label, clean_role_registries):
        (button,) = self._buttons(label, "\N{LARGE RED CIRCLE}")

        assert button.item.label is None
        assert str(button.item.emoji) == "\N{LARGE RED CIRCLE}"

    @pytest.mark.parametrize("label", ["", None, "   "], ids=["empty", "None", "spaces"])
    def test_a_button_with_neither_is_refused_when_built(self, label, clean_role_registries):
        with pytest.raises(ValueError, match="'Red' in 'Face Colors' has neither a label"):
            self._buttons(label, None)

    def test_an_emoji_discord_refuses_is_refused_when_built(self, clean_role_registries):
        with pytest.raises(ValueError, match="format_button_emoji.*emoji 'fire' is a word"):
            self._buttons("Red", "fire")


# // ========================================( Panel Size )======================================== // #


class TestAPanelWithNoCategories:
    """A panel with no categories posted a heading with nothing to click."""

    def test_the_base_class_is_refused(self):
        from helpers import make_interaction

        with pytest.raises(ValueError, match="RolesLayoutView has no categories"):
            RolesLayoutView(interaction=make_interaction())

    def test_a_persistent_panel_with_an_empty_list_is_refused(self, clean_role_registries):
        from helpers import make_interaction

        class _Empty(PersistentRolesLayoutView):
            categories = []

        with pytest.raises(ValueError, match="_Empty has no categories"):
            _Empty(persistence_key="roles:empty", interaction=make_interaction())


class TestAPanelTooBigForOneMessage:
    """A panel past Discord's 40 components raised from discord.py's
    add_item, naming a pager helper the roles panel does not have."""

    @staticmethod
    def _panel(count):
        categories = [
            RoleCategory(
                name=f"Budget {count} {c}",
                roles={f"R{r}": 4300 + count * 50 + c * 5 + r for r in range(5)},
            )
            for c in range(count)
        ]
        return type(
            f"_Budget{count}",
            (RolesLayoutView,),
            {"categories": categories, "__module__": __name__},
        )

    def test_four_full_categories_fit(self, clean_role_registries):
        from helpers import make_interaction

        assert self._panel(4)(interaction=make_interaction()).total_components == 37

    def test_the_category_that_does_not_fit_is_named(self, clean_role_registries):
        from helpers import make_interaction

        with pytest.raises(
            ValueError,
            match=(
                r"(?s)the 'Budget 5 4' category does not fit in one message.*holds 37 "
                r"before this category and its card needs 9.*second panel class"
            ),
        ):
            self._panel(5)(interaction=make_interaction())
