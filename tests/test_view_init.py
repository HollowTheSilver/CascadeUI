"""Tests for StatefulView initialization: _init_kwargs capture and subscribed_actions override.

Also hosts ``TestStatefulViewSend`` for V1 base-class send-time behavior
(file/files forwarding, rollback close), the V1 sibling of
``TestStatefulLayoutViewSend`` in ``test_layout_view.py``.
"""

import asyncio
import logging
import sys
import warnings
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from helpers import make_interaction as _make_interaction
from helpers import real_member

from cascadeui import (
    Collapsible,
    CompositeComponent,
    DevToolsCog,
    EmojiGrid,
    InMemoryBackend,
    LeaderboardLayoutView,
    LoggingMiddleware,
    Modal,
    PaginatedRegion,
    PersistenceManager,
    PersistenceMiddleware,
    PersistentLayoutView,
    PrivateNameWarning,
    RolesLayoutView,
    StatefulButton,
    StatefulLayoutView,
    StateStore,
    TabLayoutView,
    UndoMiddleware,
    WizardLayoutView,
    dark_theme,
    light_theme,
)
from cascadeui.state.singleton import get_store
from cascadeui.state.slots import _PERSISTENT_SLOTS
from cascadeui.testing import StubClient, StubInteraction, StubMessage
from cascadeui.theming.context import get_current_theme
from cascadeui.views._common import _view_class_registry
from cascadeui.views.patterns.tabs import _BaseTabMixin
from cascadeui.views.view import StatefulView

# Each SQL backend is an optional extra, absent from the package root without its driver.
try:
    from cascadeui.persistence.backends.sqlite import SQLiteBackend
except ImportError:
    SQLiteBackend = None  # type: ignore[assignment]
try:
    from cascadeui.persistence.backends.postgres import PostgresBackend
except ImportError:
    PostgresBackend = None  # type: ignore[assignment]

# // ========================================( Snowflake Coercion )======================================== // #


class TestSnowflakeIdCoercion:
    """``user_id`` and ``guild_id`` accept ``int`` or any
    ``Snowflake``-shaped object and coerce silently. Invalid input
    raises ``TypeError`` at the call site instead of polluting the
    state store with non-int scope keys.
    """

    async def test_user_id_member_object_coerced(self):
        member = MagicMock()
        member.id = 99
        view = StatefulView(user_id=member)
        assert view.user_id == 99
        assert isinstance(view.user_id, int)

    async def test_guild_id_object_coerced(self):
        guild = MagicMock()
        guild.id = 555
        view = StatefulView(user_id=1, guild_id=guild)
        assert view.guild_id == 555

    async def test_user_id_string_raises_typeerror(self):
        with pytest.raises(TypeError, match="Snowflake"):
            StatefulView(user_id="123")

    async def test_a_member_assigned_after_construction_stands_for_its_id(self):
        """Assigned after __init__, a Member was kept as given, so the
        access check compared the member's own click with the Member and
        refused its owner."""
        member, guild = real_member(123456789012345678, guild_id=7, name="alice")
        view = StatefulView(user_id=1, guild_id=2)

        view.user_id = member
        view.guild_id = guild

        assert type(view.user_id) is int and view.user_id == 123456789012345678
        assert type(view.guild_id) is int and view.guild_id == 7
        assert await view.interaction_check(_make_interaction(user_id=member.id)) is True

    @pytest.mark.parametrize("value", ["123", True, object()], ids=["str", "bool", "object"])
    @pytest.mark.parametrize("name", ["user_id", "guild_id"])
    async def test_an_id_assigned_that_names_no_snowflake_raises(self, name, value):
        """The constructor already refused these; assigned later, they were
        stored and read as the owner or the guild."""
        view = StatefulView(user_id=1, guild_id=2)
        before = getattr(view, name)

        with pytest.raises(TypeError, match="Snowflake"):
            setattr(view, name, value)

        assert getattr(view, name) == before

    async def test_a_sent_view_given_another_owner_records_it_in_its_row(self):
        """The row kept the ids the view was registered with, so the
        inspector's guild filter listed it under the guild it had left."""
        from helpers import until

        store = get_store()
        view = StatefulView(interaction=_make_interaction(user_id=1, guild_id=100))
        await view.send()

        view.user_id = 2
        view.guild_id = 200
        row = lambda: store.state["views"][view.id]  # noqa: E731

        await until(lambda: (row()["user_id"], row()["guild_id"]) == (2, 200))

    async def test_none_assigned_clears_the_id(self):
        view = StatefulView(user_id=1, guild_id=2)

        view.user_id = None
        view.guild_id = None

        assert view.user_id is None and view.guild_id is None

    async def test_a_class_body_id_keeps_the_ids_coerced(self):
        """A value in the class body, or a mixin's, hid the property, so a
        member given to the constructor or assigned later was stored as
        given. The declared value was never a default: __init__ always set
        the ids itself."""

        class _Ids:
            guild_id = 9

        class _Declared(_Ids, StatefulView):
            user_id: int = 8

        member, guild = real_member(123456789012345678, guild_id=7)
        assert _Declared().user_id is None and _Declared().guild_id is None

        built = _Declared(user_id=member, guild_id=guild)
        assert type(built.user_id) is int and type(built.guild_id) is int

        view = _Declared()
        view.user_id = member
        view.guild_id = guild

        assert view.user_id == 123456789012345678
        assert view.guild_id == 7


class TestUserIdLockOutWarning:
    """``user_id`` names the view's owner. Two conditions have to agree before
    the warning fires: the id cannot name a Discord user, and the author it
    locks out is the one who built the view. Either alone describes working
    code: a game the challenger owns diverges on purpose, and an application
    id is inert until an access check reads it.
    """

    # A real Discord snowflake: its timestamp bits decode to 2024, so
    # is_snowflake accepts it and the warning declines to fire.
    REAL_ID = 1239295935075582032

    @staticmethod
    def _warn_records(caplog):
        return [r.getMessage() for r in caplog.records if "cannot interact with" in r.getMessage()]

    async def test_author_locked_out_warns(self, caplog):
        """owner_only plus a foreign user_id locks the author out of their own view."""
        from cascadeui.views.base import _user_id_lock_out_warned

        class _LockedOut(StatefulView):
            owner_only = True

        _user_id_lock_out_warned.discard(_LockedOut.__qualname__)
        view = _LockedOut(interaction=_make_interaction(user_id=100), user_id=999)

        with caplog.at_level(logging.WARNING, logger="cascadeui.views._access"):
            view._warn_if_locked_out()

        msgs = self._warn_records(caplog)
        assert msgs
        assert "user_id=999" in msgs[0]

    async def test_real_snowflake_owner_is_silent(self, caplog):
        """An admin posting a panel for someone else locks themselves out on purpose."""
        from cascadeui.views.base import _user_id_lock_out_warned

        class _ForTarget(StatefulView):
            owner_only = True

        _user_id_lock_out_warned.discard(_ForTarget.__qualname__)
        view = _ForTarget(interaction=_make_interaction(user_id=100), user_id=self.REAL_ID)

        with caplog.at_level(logging.WARNING, logger="cascadeui.views._access"):
            view._warn_if_locked_out()

        assert not self._warn_records(caplog)

    async def test_divergent_owner_with_allowed_author_is_silent(self, caplog):
        """The game shape: the challenger owns it, the opponent clicked, both may play."""
        from cascadeui.views.base import _user_id_lock_out_warned

        class _Game(StatefulView):
            def __init__(self, *args, opponent_id, **kwargs):
                super().__init__(*args, **kwargs)
                self.allowed_users = {self.user_id, opponent_id}

        _user_id_lock_out_warned.discard(_Game.__qualname__)
        view = _Game(interaction=_make_interaction(user_id=100), user_id=999, opponent_id=100)

        with caplog.at_level(logging.WARNING, logger="cascadeui.views._access"):
            view._warn_if_locked_out()

        assert not self._warn_records(caplog)

    async def test_divergent_owner_without_access_control_is_silent(self, caplog):
        """No owner_only and no allowed_users means anyone can click; nothing is wrong."""
        from cascadeui.views.base import _user_id_lock_out_warned

        class _Open(StatefulView):
            owner_only = False

        _user_id_lock_out_warned.discard(_Open.__qualname__)
        view = _Open(interaction=_make_interaction(user_id=100), user_id=999)

        with caplog.at_level(logging.WARNING, logger="cascadeui.views._access"):
            view._warn_if_locked_out()

        assert not self._warn_records(caplog)

    async def test_matching_user_id_no_warning(self, caplog):
        class _Match(StatefulView):
            owner_only = True

        view = _Match(interaction=_make_interaction(user_id=100), user_id=100)

        with caplog.at_level(logging.WARNING, logger="cascadeui.views._access"):
            view._warn_if_locked_out()

        assert not self._warn_records(caplog)

    async def test_derived_user_id_no_warning(self, caplog):
        """No explicit user_id: the author owns it by derivation, nothing to check."""

        class _Derived(StatefulView):
            owner_only = True

        view = _Derived(interaction=_make_interaction(user_id=100))

        with caplog.at_level(logging.WARNING, logger="cascadeui.views._access"):
            view._warn_if_locked_out()

        assert not self._warn_records(caplog)

    async def test_allowed_users_branch_names_itself(self, caplog):
        """allowed_users overrides owner_only, so it is the rule to name.

        Both gates are on here. interaction_check rejects on allowed_users and
        never reaches owner_only, so a message blaming owner_only would point at
        the wrong line.
        """
        from cascadeui.views.base import _user_id_lock_out_warned

        class _BothGates(StatefulView):
            owner_only = True

        _user_id_lock_out_warned.discard(_BothGates.__qualname__)
        view = _BothGates(interaction=_make_interaction(user_id=100), user_id=999)
        view.allowed_users = {555}

        with caplog.at_level(logging.WARNING, logger="cascadeui.views._access"):
            view._warn_if_locked_out()

        msgs = self._warn_records(caplog)
        assert msgs
        assert "allowed_users does not include them" in msgs[0]
        assert "owner_only" not in msgs[0]

    async def test_warns_once_per_class(self, caplog):
        from cascadeui.views.base import _user_id_lock_out_warned

        class _Once(StatefulView):
            owner_only = True

        _user_id_lock_out_warned.discard(_Once.__qualname__)

        with caplog.at_level(logging.WARNING, logger="cascadeui.views._access"):
            _Once(interaction=_make_interaction(user_id=100), user_id=1)._warn_if_locked_out()
            _Once(interaction=_make_interaction(user_id=100), user_id=2)._warn_if_locked_out()

        assert len(self._warn_records(caplog)) == 1


class TestQuietMistakesAreNamed:
    """Three mistakes whose log named no fix: a state_selector that hears no
    action and a view handed to discord.py's own send (both logged nothing),
    and a reply through interaction.response after the library acknowledged
    the click (logged without the fix)."""

    @staticmethod
    def _logged(caplog, text):
        return [r.getMessage() for r in caplog.records if text in r.getMessage()]

    async def test_a_selector_that_hears_nothing_is_named_at_send(self, caplog):
        from cascadeui.testing import stub_interaction

        class Counter(StatefulLayoutView):
            def state_selector(self, state):
                return state.get("application", {}).get("count")

        view = Counter(interaction=stub_interaction())
        view.add_item(discord.ui.TextDisplay("count"))
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            await view.send()

        (message,) = self._logged(caplog, "defines state_selector()")
        assert "Counter" in message and "subscribed_actions" in message

    async def test_a_pushed_screen_that_hears_nothing_is_named_too(self, caplog):
        from cascadeui.testing import stub_interaction

        class Hub(StatefulLayoutView):
            pass

        class Screen(StatefulLayoutView):
            def state_selector(self, state):
                return state.get("application", {}).get("count")

            def build_ui(self):
                self.clear_items()
                self.add_item(discord.ui.TextDisplay("screen"))

        hub = Hub(interaction=stub_interaction())
        hub.add_item(discord.ui.TextDisplay("hub"))
        await hub.send()
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            await hub.push(Screen, stub_interaction())

        assert any("Screen defines state_selector()" in m for m in self._logged(caplog, "Screen"))

    @pytest.mark.parametrize("given", ["class", "instance", "undo"])
    async def test_a_selector_with_something_to_hear_is_silent(self, caplog, given):
        from cascadeui.testing import stub_interaction

        def state_selector(self, state):
            return state.get("application", {}).get("count")

        # Declared in the class body, so the definition-time checks read them.
        body = {"state_selector": state_selector}
        if given == "class":
            body["subscribed_actions"] = {"COUNT_ADDED"}
        elif given == "undo":
            body["enable_undo"] = True
        Counter = type("Counter", (StatefulLayoutView,), body)
        view = Counter(interaction=stub_interaction())
        if given == "instance":
            view.set_class_attribute("subscribed_actions", {"COUNT_ADDED"})
        view.add_item(discord.ui.TextDisplay("count"))
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            await view.send()

        assert not self._logged(caplog, "defines state_selector()")

    @staticmethod
    def _clickable(cls_name):
        from cascadeui import StatefulButton

        async def go(interaction):
            pass

        view_cls = type(cls_name, (StatefulLayoutView,), {})
        return view_cls, discord.ui.ActionRow(StatefulButton(label="Go", callback=go))

    async def test_a_click_on_a_view_discord_py_sent_names_send(self, caplog):
        from cascadeui.testing import stub_interaction

        view_cls, row = self._clickable("HandedOver")
        sent_by = stub_interaction(type=discord.InteractionType.application_command)
        view = view_cls(interaction=sent_by)
        view.add_item(row)
        await sent_by.response.send_message(view=view)
        button = row.children[0]
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            await view._scheduled_task(
                button, stub_interaction(type=discord.InteractionType.component)
            )

        (message,) = self._logged(caplog, "never sent through its own send()")
        assert "HandedOver" in message

    async def test_a_click_on_a_view_sent_through_send_is_silent(self, caplog):
        from cascadeui.testing import click, stub_interaction

        view_cls, row = self._clickable("SentProperly")
        view = view_cls(interaction=stub_interaction())
        view.add_item(row)
        await view.send()
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            await click(view, "Go")

        assert not self._logged(caplog, "never sent through its own send()")

    @pytest.mark.parametrize("raw_reply", [True, False])
    async def test_a_reply_after_the_ack_names_respond(self, caplog, raw_reply):
        from cascadeui import StatefulButton
        from cascadeui.testing import click, stub_interaction

        class Slow(StatefulLayoutView):
            ack_first = True

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.add_item(discord.ui.ActionRow(StatefulButton(label="Go", callback=self.go)))

            async def go(self, interaction):
                if raw_reply:
                    await interaction.response.send_message("done")
                raise ValueError("broken")

        view = Slow(interaction=stub_interaction())
        await view.send()
        with caplog.at_level(logging.ERROR, logger="cascadeui"):
            await click(view, "Go", raise_errors=False)

        (message,) = self._logged(caplog, "of view Slow")
        assert ("respond()" in message) is raw_reply


class TestInitKwargs:
    """_init_kwargs captures reconstructible kwargs and excludes internal keys."""

    async def test_captures_theme(self):
        """_init_kwargs should include theme when provided."""
        view = StatefulView(theme=dark_theme)
        assert view._init_kwargs == {"theme": dark_theme}

    async def test_captures_persistence_key(self):
        """_init_kwargs should include persistence_key when provided."""
        view = StatefulView(persistence_key="counter:user_1")
        assert view._init_kwargs == {"persistence_key": "counter:user_1"}

    async def test_captures_both(self):
        """_init_kwargs should include both theme and persistence_key."""
        view = StatefulView(theme=light_theme, persistence_key="settings:main")
        assert view._init_kwargs == {"theme": light_theme, "persistence_key": "settings:main"}

    async def test_empty_when_no_reconstructible_kwargs(self):
        """_init_kwargs should be empty when no theme or persistence_key is given."""
        view = StatefulView()
        assert view._init_kwargs == {}

    async def test_excludes_internal_keys(self):
        """_init_kwargs should not contain session_id, user_id, guild_id, state_store."""
        view = StatefulView(
            session_id="sess_1",
            user_id=12345,
            guild_id=67890,
            theme=dark_theme,
            persistence_key="test",
        )
        assert "session_id" not in view._init_kwargs
        assert "user_id" not in view._init_kwargs
        assert "guild_id" not in view._init_kwargs
        assert "state_store" not in view._init_kwargs
        assert view._init_kwargs == {"theme": dark_theme, "persistence_key": "test"}


class TestInitKwargsAutoCapture:
    """Tests for the __init_subclass__ auto-capture of subclass kwargs."""

    async def test_subclass_kwargs_auto_captured(self):
        """Custom kwargs consumed by a subclass should appear in _init_kwargs."""

        class MyView(StatefulView):
            def __init__(self, *args, pages=None, title="default", **kwargs):
                self.pages = pages
                self.title = title
                super().__init__(*args, **kwargs)

        view = MyView(pages=["a", "b"], title="hello")
        assert view._init_kwargs["pages"] == ["a", "b"]
        assert view._init_kwargs["title"] == "hello"

    async def test_subclass_excludes_non_reconstructible(self):
        """Non-reconstructible kwargs (context, interaction, etc.) are excluded."""

        class MyView(StatefulView):
            def __init__(self, *args, label="btn", **kwargs):
                self.label = label
                super().__init__(*args, **kwargs)

        view = MyView(label="test", context=None, interaction=None, user_id=123)
        assert view._init_kwargs == {"label": "test"}
        assert "context" not in view._init_kwargs
        assert "interaction" not in view._init_kwargs
        assert "user_id" not in view._init_kwargs

    async def test_deep_subclass_captures_all_kwargs(self):
        """Kwargs from the most-derived class should be captured, even when
        intermediate classes consume some of them."""

        class MiddleView(StatefulView):
            def __init__(self, *args, pages=None, **kwargs):
                self.pages = pages
                super().__init__(*args, **kwargs)

        class LeafView(MiddleView):
            def __init__(self, *args, ticket_data=None, **kwargs):
                self.ticket_data = ticket_data
                super().__init__(*args, **kwargs)

        view = LeafView(pages=["p1"], ticket_data=["t1"], theme=dark_theme)
        assert view._init_kwargs["pages"] == ["p1"]
        assert view._init_kwargs["ticket_data"] == ["t1"]
        assert view._init_kwargs["theme"] is dark_theme

    async def test_subclass_without_init_still_works(self):
        """A subclass that doesn't define __init__ should still work."""

        class PlainView(StatefulView):
            pass

        view = PlainView(theme=light_theme)
        # No wrapper ran, falls back to base class explicit capture
        assert view._init_kwargs == {"theme": light_theme}

    async def test_base_class_kwargs_included_via_wrapper(self):
        """theme and persistence_key should be captured by the wrapper when using a subclass."""

        class MyView(StatefulView):
            def __init__(self, *args, custom="val", **kwargs):
                self.custom = custom
                super().__init__(*args, **kwargs)

        view = MyView(custom="x", theme=dark_theme, persistence_key="key:1")
        assert view._init_kwargs == {"custom": "x", "theme": dark_theme, "persistence_key": "key:1"}

    async def test_positional_args_rejected(self):
        """Positional args cannot be captured for push/pop, so they raise immediately."""

        class BadView(StatefulView):
            def __init__(self, label, **kwargs):
                self.label = label
                super().__init__(**kwargs)

        with pytest.raises(TypeError, match="positional arguments"):
            BadView("hello")

    async def test_positional_args_as_kwargs_still_work(self):
        """The same parameter passed as a kwarg should work fine."""

        class OkView(StatefulView):
            def __init__(self, label="default", **kwargs):
                self.label = label
                super().__init__(**kwargs)

        view = OkView(label="hello")
        assert view._init_kwargs == {"label": "hello"}

    def test_an_init_that_raises_after_super_leaves_no_subscriber(self):
        """The view subscribed and joined the undo registry before its body
        raised; left there, both would keep alive a view no caller received."""

        class Late(StatefulView):
            enable_undo = True

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                raise ValueError("late")

        store = get_store()
        before = (set(store._view_subscriptions), set(store._undo_enabled_views))

        with pytest.raises(ValueError, match="late"):
            Late(interaction=_make_interaction())

        assert (set(store._view_subscriptions), set(store._undo_enabled_views)) == before


class TestClassAttributeValidation:
    """``__init_subclass__`` validates subclass overrides of CascadeUI
    class attributes at class-definition time, so a typo raises
    ``ValueError`` and a value of the wrong type ``TypeError`` at import
    instead of failing silently or surfacing as confusing runtime errors.
    """

    @pytest.mark.parametrize("value", [5, ["replace"], None], ids=["int", "list", "none"])
    def test_an_enum_attribute_of_the_wrong_type_raises_type_error(self, value):
        """A list failed inside the membership test with Python's own
        message, naming neither the class nor the attribute; an int raised
        ValueError."""
        with pytest.raises(TypeError, match=r"_Bad\.instance_policy must be one of"):

            class _Bad(StatefulView):
                instance_policy = value

    def test_an_enum_attribute_that_allows_none_takes_it(self):
        class _Ok(StatefulView):
            state_scope = None

        assert _Ok.state_scope is None

    def test_invalid_instance_policy_raises(self):
        with pytest.raises(ValueError, match="instance_policy"):

            class _Bad(StatefulView):
                instance_policy = "rejct"

    def test_invalid_instance_scope_raises(self):
        with pytest.raises(ValueError, match="instance_scope"):

            class _Bad(StatefulView):
                instance_scope = "user_only"

    def test_invalid_exit_policy_raises(self):
        with pytest.raises(ValueError, match="exit_policy"):

            class _Bad(StatefulView):
                exit_policy = "freeze"

    def test_instance_limit_string_raises(self):
        with pytest.raises(TypeError, match="instance_limit"):

            class _Bad(StatefulView):
                instance_limit = "5"

    def test_instance_limit_zero_raises(self):
        with pytest.raises(ValueError, match="instance_limit"):

            class _Bad(StatefulView):
                instance_limit = 0

    def test_instance_limit_none_allowed(self):
        class _Ok(StatefulView):
            instance_limit = None

        assert _Ok.instance_limit is None

    def test_refresh_warning_seconds_none_raises(self):
        """It passed the check, then an ephemeral send raised TypeError
        subtracting it from the token's 900 seconds."""
        with pytest.raises(
            TypeError, match=r"continue_warning_seconds must be a positive int, got None"
        ):

            class _Bad(StatefulView):
                continue_warning_seconds = None

    def test_refresh_warning_seconds_none_is_refused_per_instance(self):
        view = StatefulView(interaction=_make_interaction())
        with pytest.raises(TypeError, match=r"continue_warning_seconds must be a positive int"):
            view.set_class_attribute("continue_warning_seconds", None)

    def test_owner_only_non_bool_raises(self):
        with pytest.raises(TypeError, match="owner_only"):

            class _Bad(StatefulView):
                owner_only = "yes"

    def test_auto_defer_delay_negative_raises(self):
        with pytest.raises(ValueError, match="auto_defer_delay"):

            class _Bad(StatefulView):
                auto_defer_delay = -1.0

    def test_auto_defer_delay_at_the_3s_deadline_raises(self):
        """The auto-defer timer exists to beat Discord's 3s ack deadline;
        a value at or past it can never fire in time."""
        with pytest.raises(ValueError, match="auto_defer_delay"):

            class _Bad(StatefulView):
                auto_defer_delay = 3.0

    def test_auto_defer_delay_past_the_3s_deadline_raises(self):
        with pytest.raises(ValueError, match="auto_defer_delay"):

            class _Bad(StatefulView):
                auto_defer_delay = 5.0

    def test_auto_defer_delay_just_under_the_3s_deadline_is_accepted(self):
        class _Ok(StatefulView):
            auto_defer_delay = 2.9

        assert _Ok.auto_defer_delay == 2.9

    def test_edit_timeout_default_is_sixty(self):
        assert StatefulView.edit_timeout == 60.0

    def test_edit_timeout_negative_raises(self):
        with pytest.raises(ValueError, match="edit_timeout"):

            class _Bad(StatefulView):
                edit_timeout = -5.0

    def test_edit_timeout_zero_raises(self):
        with pytest.raises(ValueError, match="edit_timeout"):

            class _Bad(StatefulView):
                edit_timeout = 0

    def test_edit_timeout_none_allowed(self):
        class _Ok(StatefulView):
            edit_timeout = None

        assert _Ok.edit_timeout is None

    def test_edit_timeout_positive_allowed(self):
        class _Ok(StatefulView):
            edit_timeout = 30.0

        assert _Ok.edit_timeout == 30.0

    def test_subscribed_actions_non_set_raises(self):
        with pytest.raises(TypeError, match="subscribed_actions"):

            class _Bad(StatefulView):
                subscribed_actions = ["VIEW_DESTROYED"]

    def test_subscribed_actions_none_allowed(self):
        class _Ok(StatefulView):
            subscribed_actions = None

        assert _Ok.subscribed_actions is None

    def test_valid_overrides_accepted(self):
        class _Ok(StatefulView):
            instance_policy = "reject"
            instance_scope = "global"
            exit_policy = "delete"
            instance_limit = 3
            owner_only = False
            auto_defer_delay = 1.5
            subscribed_actions = {"FOO", "BAR"}

        assert _Ok.instance_limit == 3


class TestPlainMixinDeclarations:
    """A value a user's plain mixin gives a view is the view's own.

    Attribute lookup reads a mixin listed before the base first, so its
    values are what the view runs on. Each check made when a class is
    defined read only the class body, so a mixin's values were never
    checked, registered, or wrapped.
    """

    def test_a_wrong_value_on_a_mixin_is_refused(self):
        """``owner_only = 1`` and a misspelled policy were accepted."""

        class _Bool:
            owner_only = 1

        class _Policy:
            instance_policy = "rejct"

        with pytest.raises(TypeError, match=r"_V\.owner_only must be a bool"):

            class _V(_Bool, StatefulLayoutView):
                pass

        with pytest.raises(ValueError, match=r"_W\.instance_policy must be one of"):

            class _W(_Policy, StatefulLayoutView):
                pass

    def test_a_mixin_listed_after_the_base_is_not_read(self):
        """For a name the library declares, its own value comes first there, so
        the mixin's is never used."""

        class _Late:
            owner_only = 1

        class _V(StatefulLayoutView, _Late):
            pass

        assert _V.owner_only is True

    def test_a_mixin_after_the_base_supplies_subscribed_actions_and_it_is_checked(self):
        """A view reads subscribed_actions past the library's default, so a mixin
        listed after the base supplies it; a str there filtered on its single
        characters, and the view never heard the action it named."""

        class _LateStr:
            subscribed_actions = "SETTINGS_UPDATED"

        with pytest.raises(TypeError, match=r"_V\.subscribed_actions must be None or a set"):

            class _V(StatefulLayoutView, _LateStr):
                pass

        class _LateSet:
            subscribed_actions = {"SETTINGS_UPDATED"}

        class _W(StatefulLayoutView, _LateSet):
            pass

        view = _W()
        assert view.subscribed_actions == {"SETTINGS_UPDATED"}
        view.stop()

    @pytest.mark.parametrize("entry, error", [(5, TypeError), ("", ValueError)])
    def test_a_subscribed_action_that_names_no_action_is_refused(self, entry, error):
        """An empty type was taken and the view never heard anything by it."""
        with pytest.raises(
            error, match=r"_V\.subscribed_actions: an action type must be a non-empty string"
        ):

            class _V(StatefulLayoutView):
                subscribed_actions = {"SETTINGS_UPDATED", entry}

    def test_the_first_mixin_to_declare_a_name_decides_it(self):
        """A later mixin's value is never read, so it is not checked either."""

        class _Open:
            owner_only = False

        class _Shadowed:
            owner_only = 1

        class _V(_Open, _Shadowed, StatefulLayoutView):
            pass

        assert _V.owner_only is False

    def test_a_persistent_slot_on_a_mixin_is_registered_for_saving(self):
        """It was never registered, so nothing written to it reached disk."""

        class _Slots:
            persistent_slots = ("mixin_declared_slot",)

        class _V(_Slots, StatefulLayoutView):
            pass

        assert "mixin_declared_slot" in _PERSISTENT_SLOTS

    def test_an_async_selector_or_files_hook_on_a_mixin_is_refused(self):
        class _Selector:
            async def state_selector(self, state):
                return state

        class _Files:
            async def get_files(self):
                return None

        with pytest.raises(TypeError, match=r"state_selector must be synchronous"):

            class _V(_Selector, StatefulLayoutView):
                pass

        with pytest.raises(TypeError, match=r"get_files must be synchronous"):

            class _W(_Files, StatefulLayoutView):
                pass

    async def test_build_ui_and_on_load_from_a_mixin_run_in_the_theme(self):
        """They ran with no theme context."""
        seen = {}

        class _Build:
            def build_ui(self):
                seen["build_ui"] = get_current_theme()

            async def on_load(self):
                seen["on_load"] = get_current_theme()

        class _V(_Build, StatefulLayoutView):
            theme = dark_theme

        view = _V()
        view.build_ui()
        await view.on_load()
        view.stop()

        assert seen == {"build_ui": dark_theme, "on_load": dark_theme}

    def test_a_build_ui_from_a_mixin_that_raises_part_way_leaves_the_tree_as_it_was(self):
        """It ran without the guard that undoes a build that raises part way,
        so the half-built tree stayed for the next freeze to ship."""

        class _Build:
            def build_ui(self):
                self.add_item(discord.ui.TextDisplay("half"))
                raise RuntimeError("half built")

        class _V(_Build, StatefulLayoutView):
            pass

        view = _V()
        view.add_item(discord.ui.TextDisplay("before"))

        with pytest.raises(RuntimeError, match="half built"):
            view.build_ui()
        view.stop()

        assert [item.content for item in view.children] == ["before"]

    def test_a_class_below_is_not_wrapped_again(self):
        class _Build:
            def build_ui(self):
                pass

        class _Base(_Build, StatefulLayoutView):
            pass

        class _Child(_Base):
            pass

        assert "build_ui" in vars(_Base)
        assert "build_ui" not in vars(_Child)

    async def test_a_static_or_class_method_hook_is_called_as_declared(self):
        """The theme wrapper passed the view in, so each call raised
        ``TypeError``, from the class body as from a mixin."""

        class _Hooks:
            @staticmethod
            def build_ui():
                return "built"

            @classmethod
            async def on_load(cls):
                return cls

        class _Mixed(_Hooks, StatefulLayoutView):
            pass

        class _Body(StatefulLayoutView):
            build_ui = _Hooks.__dict__["build_ui"]
            on_load = _Hooks.__dict__["on_load"]

        for view_class in (_Mixed, _Body):
            view = view_class()
            assert view.build_ui() == "built"
            assert await view.on_load() is view_class
            view.stop()

    def test_a_mixin_after_the_base_supplies_what_the_library_leaves_undeclared(self):
        """Attribute lookup reads it for those names, so its values are the
        view's: its ``build_ui`` runs in the theme and its ``theme`` is checked."""
        seen = {}

        class _Late:
            def build_ui(self):
                seen["theme"] = get_current_theme()

        class _V(StatefulLayoutView, _Late):
            theme = dark_theme

        view = _V()
        view.build_ui()
        view.stop()
        assert seen == {"theme": dark_theme}

        class _LateTheme:
            theme = "dark"

        with pytest.raises(TypeError, match=r"_W\.theme must be a Theme"):

            class _W(StatefulLayoutView, _LateTheme):
                pass

    def test_a_mixin_defined_by_exec_is_read(self):
        """Its module reads as ``builtins``, which was taken for a built-in class."""
        namespace = {}
        exec("class Defaults:\n    owner_only = 1\n", namespace)

        with pytest.raises(TypeError, match=r"_V\.owner_only must be a bool"):

            class _V(namespace["Defaults"], StatefulLayoutView):
                pass

    def test_a_plain_subclass_of_a_pattern_mixin_is_read_by_the_view_that_lists_it(self):
        """Defining the plain subclass raised ``AttributeError``."""

        class _Rows(_BaseTabMixin):
            tab_overflow_policy = "sideways"

        with pytest.raises(ValueError, match=r"_V\.tab_overflow_policy 'sideways'"):

            class _V(_Rows, TabLayoutView):
                pass

    @pytest.mark.parametrize(
        "base, body, refusal, says",
        [
            (
                StatefulLayoutView,
                "async def state_selector(self, state): return state",
                TypeError,
                r"_Refused\.state_selector must be synchronous",
            ),
            (
                StatefulLayoutView,
                "async def get_files(self): return None",
                TypeError,
                r"_Refused\.get_files must be synchronous",
            ),
            (
                TabLayoutView,
                "tab_overflow_policy = 'sideways'",
                ValueError,
                r"_Refused\.tab_overflow_policy 'sideways'",
            ),
        ],
        ids=["state_selector", "get_files", "tab_overflow_policy"],
    )
    def test_a_refused_class_is_left_in_no_registry(self, base, body, refusal, says):
        """These refusals ran after the class was registered, so a lookup by
        name still found a class whose definition had raised."""
        namespace = {"base": base}
        with pytest.raises(refusal, match=says):
            exec(f"class _Refused(base):\n    {body}\n", namespace)

        assert not any(path.endswith("._Refused") for path in _view_class_registry)

    def test_a_class_its_rename_warning_refuses_is_left_in_no_registry(self):
        """Under warnings as errors, overriding a renamed method raises from the class
        definition, which ran after the registration and left the class registered."""
        from cascadeui import PaginatedLayoutView
        from cascadeui.utils.deprecation import CascadeUIDeprecationWarning

        namespace = {"base": PaginatedLayoutView}
        with warnings.catch_warnings():
            warnings.simplefilter("error", CascadeUIDeprecationWarning)
            with pytest.raises(CascadeUIDeprecationWarning, match=r"rename it show_page\(\)"):
                exec("class _Renamed(base):\n    def set_page(self, page): pass\n", namespace)

        assert not any(path.endswith("._Renamed") for path in _view_class_registry)

    def test_a_session_class_key_on_a_mixin_is_refused(self):
        """Read from the class body only, it pinned nothing; honored, it would
        merge the session families of every class listing the mixin."""

        class _Pin:
            session_class_key = "mybot.views.Panel"

        with pytest.raises(ValueError, match=r"takes session_class_key from _Pin, a mixin"):

            class _V(_Pin, StatefulLayoutView):
                pass

    @pytest.mark.parametrize(
        "base, mixin_body, error, refusal",
        [
            (TabLayoutView, {"tab_overflow_policy": "sideways"}, ValueError, "tab_overflow_policy"),
            (WizardLayoutView, {"step_indicator_label": "Step"}, TypeError, "step_indicator_label"),
            (
                LeaderboardLayoutView,
                {"leaderboard_empty_message": 5},
                TypeError,
                "leaderboard_empty_message",
            ),
            (
                RolesLayoutView,
                {"categories": ["Colors"]},
                TypeError,
                "categories entries must be RoleCategory",
            ),
            (
                PersistentLayoutView,
                {"kwargs_schema_version": 0},
                ValueError,
                "kwargs_schema_version",
            ),
        ],
        ids=["tabs", "wizard", "leaderboard", "roles", "persistent"],
    )
    def test_a_patterns_own_checks_read_a_mixin(self, base, mixin_body, error, refusal):
        mixin = type("_Mixin", (), mixin_body)
        with pytest.raises(error, match=refusal):
            type("_V", (mixin, base), {})

    def test_an_async_roles_hook_on_a_mixin_is_refused(self):
        class _Hooks:
            @classmethod
            async def format_button_label(cls, role_name, role_id, category):
                return role_name

        with pytest.raises(TypeError, match=r"format_button_label must be synchronous"):

            class _V(_Hooks, RolesLayoutView):
                pass

    def test_a_paginated_region_reads_a_mixin(self):
        class _Threshold:
            jump_threshold = "3"

        with pytest.raises(TypeError, match=r"jump_threshold must be a positive int"):

            class _Region(_Threshold, PaginatedRegion):
                pass


def _definition_warnings(build):
    """Define a class with every warning recorded, PrivateNameWarning included."""
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        build()
    return [w for w in seen if issubclass(w.category, PrivateNameWarning)]


class TestNamesASubclassKeepsForItself:
    """A subclass may keep its own data under the names a plain discord.py view leaves free."""

    async def test_own_data_under_the_identity_names_leaves_the_view_alone(self):
        """The owner, guild, allowed users, and participants keep their own backing names, so a
        subclass storing its data as _user_id, _guild_id, _allowed_users, or _participants changes
        none of them. Writing those names replaced the owner and the allowed users past their
        checks, and a list under _participants broke register_participant()."""

        class GameView(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.allowed_users = {100, 300}
                self._user_id = "challenger"
                self._guild_id = "home"
                self._allowed_users = ["anyone"]
                self._participants = ["red", "blue"]
                self.add_item(discord.ui.TextDisplay("Game"))

        view = GameView(interaction=_make_interaction(user_id=100, guild_id=200))

        assert (view.user_id, view.guild_id) == (100, 200)
        assert view.allowed_users == frozenset({100, 300})
        assert view.participants == frozenset()
        assert await view.register_participant(300) is True
        assert view.participants == frozenset({300})
        assert view._participants == ["red", "blue"]


class TestPrivateNamesAClassReplaces:
    """A subclass defining one of its base's private names is named when the class is defined."""

    def test_an_async_replacement_of_a_plain_method_is_refused(self):
        registered = dict(_view_class_registry)
        with pytest.raises(
            TypeError,
            match=r"(?s)StatusView\._disarm replaces StatefulLayoutView\._disarm, which "
            r"CascadeUI uses privately, and is async where the library calls it without "
            r"awaiting.*Fix: rename it",
        ):

            class StatusView(StatefulLayoutView):
                async def _disarm(self):
                    pass

        # Refused before the view registry takes the class.
        assert dict(_view_class_registry) == registered

    def test_a_signature_the_library_cannot_call_is_refused(self):
        with pytest.raises(
            TypeError, match=r"takes \(reason\) where the library calls _disarm\(\)"
        ):

            class _Extra(StatefulLayoutView):
                def _disarm(self, reason):
                    pass

    def test_a_value_where_the_library_calls_a_method_is_refused(self):
        with pytest.raises(
            TypeError, match=r"is a NoneType value where the library calls a method"
        ):

            class _Value(StatefulLayoutView):
                _disarm = None

    def test_a_method_where_the_library_reads_a_value_is_refused(self):
        with pytest.raises(TypeError, match=r"is a method where the library reads a value"):

            class _Method(StatefulLayoutView):
                def _refresh_handoff(self):
                    return None

    @pytest.mark.parametrize(
        "name", ["_validate_class_attributes", "_declarations", "_class_session_key"]
    )
    def test_a_plain_method_where_the_library_declares_a_classmethod_is_refused(self, name):
        """It warned, then failed inside the library's call on the class with
        "missing 1 required positional argument: 'self'"."""
        with pytest.raises(
            TypeError,
            match=rf"_Plain\.{name} replaces .*is an instance method where the library "
            rf"declares a classmethod: called on the class, it takes \(self\)",
        ):
            type("_Plain", (StatefulLayoutView,), {name: lambda self: None})

    def test_a_classmethod_or_a_def_taking_any_call_over_a_library_classmethod_warns(self):
        def any_call(*args):
            return None

        for member in (classmethod(lambda cls: frozenset()), any_call):
            with pytest.warns(PrivateNameWarning, match=r"_class_session_key"):
                type("_Either", (StatefulLayoutView,), {"_class_session_key": member})

    @pytest.mark.parametrize("base", [StatefulLayoutView, StatefulButton], ids=["view", "button"])
    def test_a_class_whose_metaclass_defines_eq_alone_is_defined(self, base):
        """The record of what was judged hashed the class, which raised
        "cannot use 'weakref.ReferenceType' as a dict key" from the class
        statement. Plain discord.py builds the same class."""

        class Meta(type(base)):
            def __eq__(cls, other):
                return cls is other

        with pytest.raises(TypeError):
            hash(Meta("_Probe", (base,), {}))
        Odd = Meta("Odd", (base,), {})
        assert issubclass(Odd, base)

    def test_a_mixin_listed_before_the_base_is_read(self):
        class _Mixin:
            async def _disarm(self):
                pass

        with pytest.raises(
            TypeError, match=r"_Mixin\._disarm replaces StatefulLayoutView\._disarm"
        ):

            class _Mixed(_Mixin, StatefulLayoutView):
                pass

    def test_a_mixin_first_listed_after_a_base_is_read_where_it_comes_first(self):
        # Read once behind the base, where its name replaced nothing, it was
        # never read again.
        class _Mixin:
            async def _disarm(self):
                pass

        class _Behind(StatefulLayoutView, _Mixin):
            pass

        with pytest.raises(
            TypeError, match=r"_Mixin\._disarm replaces StatefulLayoutView\._disarm"
        ):

            class _Ahead(_Mixin, StatefulLayoutView):
                pass

    def test_a_user_base_listed_ahead_of_another_base_is_read_against_it(self):
        from cascadeui import PaginatedLayoutView

        class _Base(StatefulLayoutView):
            _sync_nav_state = 1  # no name of StatefulLayoutView's

        with pytest.raises(
            TypeError,
            match=r"_Base\._sync_nav_state replaces PaginatedLayoutView\._sync_nav_state",
        ):

            class _Both(_Base, PaginatedLayoutView):
                pass

    def test_a_method_the_library_calls_by_keyword_is_read_by_keyword(self):
        # Every call writes _form_card(compact=...), which a keyword-only
        # replacement takes.
        from cascadeui import FormLayoutView

        def define():
            class _Form(FormLayoutView):
                def _form_card(self, *, compact):
                    return super()._form_card(compact=compact)

        [warning] = _definition_warnings(define)
        assert "_Form._form_card replaces FormLayoutView._form_card" in str(warning.message)
        with pytest.raises(TypeError, match=r"takes \(\*, dense\) where the library calls"):

            class _Wrong(FormLayoutView):
                def _form_card(self, *, dense):
                    pass

    @pytest.mark.parametrize(
        "base, name",
        [(StatefulLayoutView, "_declarations"), (PersistentLayoutView, "_class_session_key")],
    )
    def test_a_value_under_a_name_the_class_hook_calls_is_refused_by_name(self, base, name):
        # The hook called it before the check ran: "'int' object is not callable".
        with pytest.raises(
            TypeError, match=rf"_Hidden\.{name} replaces .*is a int value where the library"
        ):
            type("_Hidden", (base,), {name: 1})

    @pytest.mark.skipif(sys.version_info < (3, 14), reason="read when evaluated from 3.14")
    def test_a_replacement_annotated_with_a_type_checking_import_is_read(self):
        namespace = {}
        exec(
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from decimal import Decimal\n"
            "def _disarm(self, amount: Decimal = None):\n"
            "    pass\n",
            namespace,
        )

        def define():
            type("_Annotated", (StatefulLayoutView,), {"_disarm": namespace["_disarm"]})

        assert len(_definition_warnings(define)) == 1

    def test_a_replacement_of_the_same_shape_warns_at_the_class(self):
        def define():
            class _Same(StatefulLayoutView):
                def _disarm(self):
                    pass

        seen = _definition_warnings(define)

        assert len(seen) == 1
        assert "_Same._disarm replaces StatefulLayoutView._disarm" in str(seen[0].message)
        assert seen[0].filename == __file__

    def test_a_plain_def_returning_a_coroutine_where_the_library_awaits_warns(self):
        # super()'s coroutine handed back is awaited like an async def's.
        def define():
            class _Wrapped(StatefulLayoutView):
                def _replay_render(self):
                    return super()._replay_render()

        assert len(_definition_warnings(define)) == 1

    def test_a_discord_py_name_only_warns(self):
        def define():
            class _Reading(StatefulLayoutView):
                async def _refresh(self, components, extra):
                    pass

        seen = _definition_warnings(define)

        assert len(seen) == 1
        assert "which discord.py uses privately" in str(seen[0].message)

    def test_a_discord_py_name_in_a_shape_discord_py_cannot_call_says_it_does_not_work(self):
        """discord.py calls LayoutView._refresh(components) without awaiting, so an
        async replacement never runs; the warning says so rather than calling the
        class fragile."""

        def define():
            class _Reading(StatefulLayoutView):
                async def _refresh(self, components):
                    pass

        [warning] = _definition_warnings(define)
        text = str(warning.message)

        assert "is async where discord.py calls it without awaiting" in text
        assert "does not work with the discord.py installed now" in text
        assert "filter PrivateNameWarning" not in text

    def test_a_discord_py_name_with_a_signature_discord_py_cannot_call_says_so(self):
        def define():
            class _Bare(StatefulLayoutView):
                def _refresh(self):
                    pass

        [warning] = _definition_warnings(define)

        text = str(warning.message)

        # discord.py's signature is shown as declared, annotations included.
        assert "takes () where discord.py calls _refresh(components" in text
        assert "does not work with the discord.py installed now" in text

    def test_a_discord_py_name_in_a_shape_discord_py_can_call_keeps_the_fragile_warning(self):
        def define():
            class _Same(StatefulLayoutView):
                def _refresh(self, components):
                    pass

        [warning] = _definition_warnings(define)
        text = str(warning.message)

        assert "works only while discord.py uses that name as it does today" in text
        assert "does not work" not in text

    def test_a_subclass_is_not_warned_about_its_base_again(self):
        def define_base():
            class _Base(StatefulLayoutView):
                def _disarm(self):
                    pass

            return _Base

        holder = []
        assert len(_definition_warnings(lambda: holder.append(define_base()))) == 1

        def define_sub():
            class _Sub(holder[0]):
                pass

        assert _definition_warnings(define_sub) == []

    def test_a_declared_message_the_library_puts_back_is_its_own(self):
        def define():
            class _Declared(StatefulLayoutView):
                _message = None
                _registry_message_id = None

        assert _definition_warnings(define) == []

    def test_defaults_the_library_writes_from_a_class_body_are_its_own(self):
        # timeout, allowed_users, and persistence_key in a class body become
        # private defaults the library writes on the class itself.
        def define():
            class _Panel(PersistentLayoutView):
                timeout = None
                allowed_users = [1]
                persistence_key = "panel"

        assert _definition_warnings(define) == []

    def test_an_override_of_a_deprecated_name_is_left_to_its_shim(self):
        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("always")

            class _Old(StatefulLayoutView):
                def _freeze_components(self):
                    pass

        from cascadeui import CascadeUIDeprecationWarning

        assert [w.category for w in seen] == [CascadeUIDeprecationWarning]
        assert "_freeze_components" in str(seen[0].message)

    @pytest.mark.parametrize(
        "base",
        [
            StatefulLayoutView,
            LeaderboardLayoutView,
            TabLayoutView,
            WizardLayoutView,
            PaginatedRegion,
            StatefulButton,
            Modal,
            Collapsible,
            CompositeComponent,
            PersistenceManager,
            PersistenceMiddleware,
            UndoMiddleware,
            *[backend for backend in (SQLiteBackend, PostgresBackend) if backend is not None],
            StateStore,
            EmojiGrid,
            DevToolsCog,
            InMemoryBackend,
            LoggingMiddleware,
            StubInteraction,
            StubMessage,
            StubClient,
        ],
    )
    def test_a_subclass_adding_nothing_warns_nothing(self, base):
        assert _definition_warnings(lambda: type("_Plain", (base,), {})) == []

    @pytest.mark.parametrize("base, name", [(StubInteraction, "_post"), (StubMessage, "_show")])
    def test_a_testing_stub_subclass_is_read(self, base, name):
        with pytest.raises(TypeError, match=rf"_Stub\.{name} replaces {base.__name__}\.{name}"):
            type("_Stub", (base,), {name: None})

    def test_a_stub_client_subclass_is_warned_about_discord_py_names(self):
        [warning] = _definition_warnings(lambda: type("_Stub", (StubClient,), {"_get_state": None}))
        # Named on discord.py's own class, which defines it.
        assert "_Stub._get_state replaces Client._get_state, which discord.py" in str(
            warning.message
        )

    def test_a_logging_middleware_subclass_is_read(self):
        def define():
            class _Quiet(LoggingMiddleware):
                _one_per_store = False

        [warning] = _definition_warnings(define)
        assert "_Quiet._one_per_store replaces LoggingMiddleware._one_per_store" in str(
            warning.message
        )

    def test_a_store_subclass_is_read(self):
        with pytest.raises(
            TypeError, match=r"_Quiet\._notify_subscribers replaces StateStore\._notify_subscribers"
        ):

            class _Quiet(StateStore):
                _notify_subscribers = None

    def test_an_emoji_grid_subclass_is_read(self):
        with pytest.raises(
            TypeError, match=r"_Board\._render replaces EmojiGrid\._render.*is async"
        ):

            class _Board(EmojiGrid):
                async def _render(self):
                    return ""

    def test_a_devtools_cog_subclass_is_read(self):
        with pytest.raises(
            TypeError, match=r"_Tools\._scope_guild replaces DevToolsCog\._scope_guild"
        ):

            class _Tools(DevToolsCog):
                _scope_guild = "global"

    @pytest.mark.skipif(
        SQLiteBackend is None, reason="the sqlite extra (aiosqlite) is not installed"
    )
    def test_a_backend_subclass_is_read(self):
        with pytest.raises(TypeError, match=r"_Prefixed\._table replaces SQLiteBackend\._table"):

            class _Prefixed(SQLiteBackend):
                async def _table(self, name):
                    return name

    def test_a_component_subclass_warns(self):
        def define():
            class _Button(StatefulButton):
                def _refresh_state(self, interaction, data):
                    pass

        assert len(_definition_warnings(define)) == 1


class TestAProtocolListedBeforeTheBase:
    """A typing Protocol gives its class a stand-in ``__init__`` that calls no
    other once the class being built has one of its own. Listed before the
    view base, it came first in the MRO, the kwargs wrapper wrapped it, and
    construction ran no ``__init__`` at all: the view had no id and failed at
    its first use with an ``AttributeError`` naming neither cause.
    """

    @staticmethod
    def _renders():
        from typing import Protocol

        class Renders(Protocol):
            def render(self) -> str: ...

        return Renders

    @pytest.mark.parametrize("base", [StatefulLayoutView, StatefulView])
    def test_a_protocol_before_the_view_base_is_set_up(self, base):
        class Panel(self._renders(), base):
            pass

        view = Panel(timeout=30)

        assert view.id in get_store().subscribers
        assert view._init_kwargs == {"timeout": 30}

    def test_a_protocol_after_the_view_base_still_works(self):
        class Panel(StatefulLayoutView, self._renders()):
            pass

        assert Panel().id in get_store().subscribers

    def test_an_init_whose_super_call_stops_at_a_protocol_is_refused(self):
        """A super().__init__() that reaches the stand-in ends there in plain
        Python too, so this one cannot be resolved; it raises at construction,
        naming the Protocol and the reorder."""

        class Panel(self._renders(), StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)

        with pytest.raises(
            TypeError, match=r"Renders is a typing\.Protocol listed before StatefulLayoutView"
        ):
            Panel()

    def test_a_renamed_placeholder_is_still_resolved(self, monkeypatch):
        """The placeholder is found by identity with the one typing gives a
        Protocol built for the purpose, never by its name or module."""
        renders = self._renders()
        placeholder = renders.__dict__["__init__"]
        monkeypatch.setattr(placeholder, "__name__", "_renamed_init")
        monkeypatch.setattr(placeholder, "__module__", "elsewhere")

        class Panel(renders, StatefulLayoutView):
            pass

        assert Panel(timeout=30)._init_kwargs == {"timeout": 30}

    def test_the_refusal_names_the_protocol_when_its_init_is_not_recognized(self, monkeypatch):
        """A typing release could give each Protocol a placeholder of its own,
        which the identity check would miss; the class's own Protocol flag
        still names the cause, where the message would otherwise blame a
        missing super() call."""
        import cascadeui.views.base as base_module

        monkeypatch.setattr(base_module, "_protocol_stand_in", lambda init: False)

        class Panel(self._renders(), StatefulLayoutView):
            pass

        with pytest.raises(TypeError, match=r"Renders is a typing\.Protocol listed before"):
            Panel()

    def test_an_own_init_without_super_is_named_over_a_protocol(self):
        """The class's own __init__ ended the chain; the refusal blamed the
        Protocol, and following its reorder was refused again."""

        class Panel(self._renders(), StatefulLayoutView):
            def __init__(self, **kwargs):
                self.extra = kwargs

        with pytest.raises(TypeError, match=r"Panel\.__init__ returns without calling super"):
            Panel()

    def test_a_mixin_without_super_after_a_protocol_is_named(self):
        """The Protocol never ran (the class's __init__ is the mixin's, after it
        in the MRO), and the suggested reorder dropped the mixin."""

        class Mixin:
            def __init__(self, **kwargs):
                self.mixed = True

        class Panel(self._renders(), Mixin, StatefulLayoutView):
            pass

        with pytest.raises(TypeError, match=r"Mixin\.__init__ returns without calling super"):
            Panel()

    def test_the_reorder_keeps_the_class_bases(self):
        """The suggestion was built from the MRO and dropped the user's own base."""

        class UserBase(StatefulLayoutView):
            pass

        class Panel(self._renders(), UserBase):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)

        with pytest.raises(TypeError, match=r"class Panel\(UserBase, Renders\)"):
            Panel()

    def test_a_protocol_reached_through_a_base_names_that_base(self):
        """The suggestion named a Protocol the class never listed."""
        renders = self._renders()

        class Implements(renders):
            def render(self) -> str:
                return "drawn"

        class Panel(Implements, StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)

        with pytest.raises(
            TypeError,
            match=r"Implements inherits the typing\.Protocol Renders(.|\n)*"
            r"class Panel\(StatefulLayoutView, Implements\)",
        ):
            Panel()

    def test_a_typing_extensions_protocol_before_the_view_base_is_set_up(self):
        """typing_extensions has its own placeholder on 3.10 to 3.12, which
        calls no __init__ at all; elsewhere it is typing's."""
        te = pytest.importorskip("typing_extensions")

        class Renders(te.Protocol):
            def render(self) -> str: ...

        class Panel(Renders, StatefulLayoutView):
            pass

        assert Panel(timeout=30)._init_kwargs == {"timeout": 30}

    def test_an_init_that_never_calls_super_is_refused(self):
        before = set(get_store().subscribers)

        class Panel(StatefulLayoutView):
            def __init__(self, **kwargs):
                self.extra = kwargs

        with pytest.raises(TypeError, match=r"without calling super\(\)\.__init__\(\)"):
            Panel()
        assert set(get_store().subscribers) == before


class TestPersistenceKeyValidation:
    """A stored key comes back from the database as a string, so a key of
    any other type stopped matching its own row after a restart, and an
    unhashable one broke ``send()`` part way through registering."""

    @pytest.mark.parametrize("key", [5, ["a", 1], {"x": 1}], ids=["int", "list", "dict"])
    def test_a_key_that_is_not_a_string_is_refused(self, key):
        with pytest.raises(TypeError, match="persistence_key= must be a str"):
            StatefulView(persistence_key=key)

    def test_an_empty_key_is_refused(self):
        """The property read it as absent and fell back to the view's own id."""
        with pytest.raises(ValueError, match="must not be empty"):
            StatefulView(persistence_key="")

    @pytest.mark.parametrize(
        "key, error, message",
        [(5, TypeError, "must be a str"), ("", ValueError, "must not be empty")],
        ids=["int", "empty"],
    )
    def test_a_declared_key_is_checked_when_the_class_is_defined(self, key, error, message):
        with pytest.raises(error, match=rf"Panel\.persistence_key {message}"):

            class Panel(StatefulView):
                persistence_key = key

    def test_a_declared_key_is_the_default_and_a_passed_key_wins(self):
        """The declared key hid the property, so every registration read it and
        never the key the constructor was given."""

        class Panel(StatefulLayoutView):
            persistence_key = "panel:class"

        default, passed = Panel(), Panel(persistence_key="panel:passed")
        assert default.persistence_key == "panel:class"
        assert passed.persistence_key == "panel:passed"
        # pop(), the Continue, and a registry row rebuild from these.
        assert default._init_kwargs == {"persistence_key": "panel:class"}


class TestSetClassAttribute:
    """``set_class_attribute`` lets a view instance override a class-level
    policy attribute with a per-invocation value while running the same
    validator pipeline as ``__init_subclass__``. Reuses the lookup tables
    so the two paths cannot drift apart.
    """

    def test_valid_int_override_applied(self):
        view = StatefulView()
        view.set_class_attribute("participant_limit", 4)
        assert view.participant_limit == 4

    def test_valid_enum_override_applied(self):
        view = StatefulView()
        view.set_class_attribute("instance_policy", "reject")
        assert view.instance_policy == "reject"

    def test_valid_bool_override_applied(self):
        view = StatefulView()
        view.set_class_attribute("auto_register_participants", True)
        assert view.auto_register_participants is True

    async def test_auto_register_participants_set_on_the_instance_is_honored(self):
        """send() read the class, so the override registered nobody."""
        view = StatefulView(interaction=_make_interaction(user_id=1, guild_id=100))
        view.allowed_users = {1, 2}
        view.set_class_attribute("auto_register_participants", True)

        await view.send()

        assert 2 in view.participants

    @pytest.mark.parametrize(
        "name, value", [("session_continuity", True), ("persistent_slots", ("scoped",))]
    )
    def test_an_attribute_read_from_the_class_is_refused(self, name, value):
        """The instance value was accepted and never read."""
        with pytest.raises(ValueError, match="read from the class"):
            StatefulView().set_class_attribute(name, value)

    def test_a_pinned_session_class_key_is_refused(self):
        class _Pinned(StatefulView):
            session_class_key = "tests.view_init.Pinned"

        with pytest.raises(ValueError, match="read from the class"):
            _Pinned().set_class_attribute("session_class_key", "tests.view_init.Other")

    def test_invalid_enum_value_raises(self):
        view = StatefulView()
        with pytest.raises(ValueError, match="instance_policy"):
            view.set_class_attribute("instance_policy", "rejct")

    def test_invalid_int_value_raises(self):
        view = StatefulView()
        with pytest.raises(ValueError, match="participant_limit"):
            view.set_class_attribute("participant_limit", 0)

    def test_edit_timeout_override_applied(self):
        view = StatefulView()
        view.set_class_attribute("edit_timeout", 10.0)
        assert view.edit_timeout == 10.0

    def test_edit_timeout_none_override_applied(self):
        view = StatefulView()
        view.set_class_attribute("edit_timeout", None)
        assert view.edit_timeout is None

    def test_edit_timeout_zero_override_raises(self):
        view = StatefulView()
        with pytest.raises(ValueError, match="edit_timeout"):
            view.set_class_attribute("edit_timeout", 0)

    def test_auto_defer_delay_override_past_the_3s_deadline_raises(self):
        view = StatefulView()
        with pytest.raises(ValueError, match="auto_defer_delay"):
            view.set_class_attribute("auto_defer_delay", 4.0)

    def test_int_attr_string_raises(self):
        view = StatefulView()
        with pytest.raises(TypeError, match="instance_limit"):
            view.set_class_attribute("instance_limit", "3")

    def test_bool_attr_int_raises(self):
        view = StatefulView()
        with pytest.raises(TypeError, match="owner_only"):
            view.set_class_attribute("owner_only", 1)

    def test_unknown_attribute_raises(self):
        view = StatefulView()
        with pytest.raises(ValueError, match="no attribute named"):
            view.set_class_attribute("not_a_real_attr", 7)

    @pytest.mark.parametrize("view_class", [StatefulView, StatefulLayoutView])
    def test_a_theme_is_set_on_a_view_whose_class_sets_none(self, view_class):
        """It raised 'has no attribute named theme', where a class setting one took it."""
        view = view_class()
        view.set_class_attribute("theme", dark_theme)

        assert view.get_theme() is dark_theme
        assert view._class_overrides == {"theme": dark_theme}

    def test_a_theme_on_a_mixin_after_the_view_class_is_still_read(self):
        class _Dark:
            theme = dark_theme

        class _Trailing(StatefulLayoutView, _Dark):
            pass

        view = _Trailing()
        assert view.get_theme() is dark_theme
        view.set_class_attribute("theme", light_theme)
        assert view.get_theme() is light_theme

    def test_a_theme_that_is_not_a_theme_still_raises(self):
        with pytest.raises(TypeError, match="Theme"):
            StatefulLayoutView().set_class_attribute("theme", "dark")

    def test_instance_data_attribute_rejected(self):
        view = StatefulView()
        with pytest.raises(ValueError, match="instance data"):
            view.set_class_attribute("user_id", 12345)

    def test_allowed_users_rejected_as_instance_data(self):
        view = StatefulView()
        with pytest.raises(ValueError, match="instance data"):
            view.set_class_attribute("allowed_users", frozenset({1, 2}))

    def test_freeform_message_attr_accepted_without_validation(self):
        view = StatefulView()
        view.set_class_attribute("participant_limit_message", "Lobby is closed.")
        assert view.participant_limit_message == "Lobby is closed."

    def test_int_attr_none_allowed(self):
        view = StatefulView()
        view.set_class_attribute("instance_limit", None)
        assert view.instance_limit is None

    def test_override_does_not_mutate_class(self):
        """Per-instance override must not bleed into the class default."""

        class _OkView(StatefulView):
            participant_limit = 2

        view = _OkView()
        view.set_class_attribute("participant_limit", 8)
        assert view.participant_limit == 8
        assert _OkView.participant_limit == 2

    def test_method_rejected(self):
        view = StatefulView()
        with pytest.raises(ValueError, match="method, property, or other descriptor"):
            view.set_class_attribute("dispatch", "oops")

    def test_property_rejected(self):
        view = StatefulView()
        with pytest.raises(ValueError, match="method, property, or other descriptor"):
            view.set_class_attribute("shared_data", {"bad": True})

    def test_any_descriptor_rejected(self):
        """A slot_property is none of the built-in descriptor kinds; set on the
        instance, it hid the store's value from the view."""
        from cascadeui import slot_property

        class _Stats(StatefulView):
            wins = slot_property("wins", slot="stats", key=lambda self: self.user_id, default=0)

        view = _Stats()
        with pytest.raises(ValueError, match="method, property, or other descriptor"):
            view.set_class_attribute("wins", 5)


class TestARenamedClassAttribute:
    """A class attribute's old name keeps working on every route a developer
    sets or reads it by, warns at that developer's line, and always reaches
    the new name, which is the one the library reads and validates."""

    OLD, NEW = "refresh_warning_seconds", "continue_warning_seconds"

    def _this_file(self, warning):
        return warning.filename.replace("\\", "/").endswith("tests/test_view_init.py")

    def test_a_class_body_under_the_old_name_sets_the_new_one(self):
        with pytest.warns(DeprecationWarning, match="sets refresh_warning_seconds") as seen:

            class Old(StatefulLayoutView):
                refresh_warning_seconds = 60

        assert Old.__dict__[self.NEW] == 60
        assert Old().continue_warning_seconds == 60
        assert self._this_file(seen[0])

    def test_the_old_name_assigned_on_the_class_later_is_used(self):
        """An app-wide default set at import replaced the alias, and was then ignored."""

        class Later(StatefulLayoutView):
            continue_warning_seconds = 45

        class Below(Later):
            pass

        Later.refresh_warning_seconds = 60
        with pytest.warns(DeprecationWarning, match="set continue_warning_seconds") as seen:
            assert Below().continue_warning_seconds == 60
            assert Later().continue_warning_seconds == 60
        assert (
            len([w for w in seen if "refresh_warning_seconds is deprecated" in str(w.message)]) == 1
        )

    def test_the_old_value_is_validated_as_the_new_attribute(self):
        with pytest.warns(DeprecationWarning), pytest.raises(ValueError, match=self.NEW):

            class Bad(StatefulLayoutView):
                refresh_warning_seconds = 0

    def test_the_new_name_wins_when_a_class_sets_both(self):
        with pytest.warns(DeprecationWarning) as seen:

            class Both(StatefulLayoutView):
                refresh_warning_seconds = 60
                continue_warning_seconds = 45

        assert Both().continue_warning_seconds == 45
        assert len([w for w in seen if self.OLD in str(w.message)]) == 1

    def test_a_subclass_of_a_class_that_used_the_old_name_is_not_warned_again(self):
        with pytest.warns(DeprecationWarning):

            class Parent(StatefulLayoutView):
                refresh_warning_seconds = 60

        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)

            class Child(Parent):
                pass

        assert Child().continue_warning_seconds == 60

    def test_the_old_name_on_a_mixin_listed_first_is_mapped(self):
        class Timing:
            refresh_warning_seconds = 30

        with pytest.warns(DeprecationWarning, match="sets refresh_warning_seconds"):

            class Mixed(Timing, StatefulLayoutView):
                pass

        assert Mixed().continue_warning_seconds == 30

    def test_set_class_attribute_maps_the_old_name_before_anything_reads_it(self):
        view = StatefulLayoutView()

        with pytest.warns(DeprecationWarning, match="use continue_warning_seconds") as seen:
            view.set_class_attribute(self.OLD, 75)

        assert view.continue_warning_seconds == 75
        assert view._class_overrides == {self.NEW: 75}
        assert self._this_file(seen[0])

    def test_reading_or_assigning_the_old_name_reaches_the_new_one(self):
        view = StatefulLayoutView()

        with pytest.warns(DeprecationWarning) as seen:
            view.refresh_warning_seconds = 40
            read = view.refresh_warning_seconds

        assert read == 40 and view.continue_warning_seconds == 40
        assert all(self._this_file(w) for w in seen)


class TestEveryContinueSettingAnswersToItsOldName:
    """Each Continue setting renamed in 4.3.0 is reached under its old name by a
    class body and by ``set_class_attribute()``, with a value the default does
    not hold, so the value can only have come through the mapping."""

    VALUES = {
        "auto_refresh_ephemeral": ("auto_continue_button", True),
        "refresh_warning_seconds": ("continue_warning_seconds", 60),
        "refresh_button_label": ("continue_button_label", "Keep going"),
        "refresh_button_emoji": ("continue_button_emoji", "\N{BLACK RIGHT-POINTING TRIANGLE}"),
        "refresh_button_style": ("continue_button_style", discord.ButtonStyle.secondary),
        "reopen_failure_message": ("continue_failure_message", "Try the command again."),
    }

    def test_the_table_covers_every_renamed_attribute(self):
        from cascadeui import StatefulView
        from cascadeui.utils.deprecation import _RENAMED_ATTRIBUTES

        views = {old for owner, old, *_ in _RENAMED_ATTRIBUTES if issubclass(StatefulView, owner)}
        assert views == set(self.VALUES)

    @pytest.mark.parametrize("old", sorted(VALUES))
    def test_a_class_body_under_the_old_name(self, old):
        new, value = self.VALUES[old]

        with pytest.warns(DeprecationWarning, match=f"sets {old}"):
            cls = type("Old", (StatefulLayoutView,), {old: value})

        assert getattr(cls(), new) == value

    @pytest.mark.parametrize("old", sorted(VALUES))
    def test_set_class_attribute_under_the_old_name(self, old):
        new, value = self.VALUES[old]
        view = StatefulLayoutView()

        with pytest.warns(DeprecationWarning, match=f"use {new}"):
            view.set_class_attribute(old, value)

        assert getattr(view, new) == value and view._class_overrides == {new: value}


class TestSubscribedActionsOverride:
    """Class-level subscribed_actions overrides control which actions notify the view."""

    async def test_default_subscribed_actions(self):
        """Views without a class-level override should get an empty set."""
        view = StatefulView()
        assert view.subscribed_actions == set()

    async def test_class_level_override_respected(self):
        """A subclass with subscribed_actions at class level should keep its set."""

        class CustomView(StatefulView):
            subscribed_actions = {"MY_CUSTOM_ACTION", "OTHER_ACTION"}

        view = CustomView()
        assert view.subscribed_actions == {"MY_CUSTOM_ACTION", "OTHER_ACTION"}

    async def test_none_override_means_all_actions(self):
        """Setting subscribed_actions = None at class level means receive all."""

        class AllActionsView(StatefulView):
            subscribed_actions = None

        view = AllActionsView()
        assert view.subscribed_actions is None

    async def test_subclass_without_override_gets_default(self):
        """A subclass that doesn't declare subscribed_actions gets an empty set."""

        class PlainSubclass(StatefulView):
            pass

        view = PlainSubclass()
        assert view.subscribed_actions == set()

    async def test_base_class_value_inherited(self):
        """A subscribed_actions declared on a BASE class is inherited by a child
        that doesn't re-declare it. Resolved through the MRO, not the leaf
        __dict__, so a shared base value is not silently dropped."""

        class Base(StatefulView):
            subscribed_actions = {"MY_ACTION"}

        class Child(Base):  # does not re-declare
            pass

        view = Child()
        assert view.subscribed_actions == {"MY_ACTION"}

    async def test_declared_value_is_fresh_per_instance(self):
        """Two instances of a class declaring subscribed_actions do not share
        the same set object, and neither aliases the class attribute."""

        class CustomView(StatefulView):
            subscribed_actions = {"A"}

        v1 = CustomView()
        v2 = CustomView()
        assert v1.subscribed_actions == v2.subscribed_actions == {"A"}
        assert v1.subscribed_actions is not v2.subscribed_actions
        assert v1.subscribed_actions is not CustomView.subscribed_actions


class TestStatefulViewSend:
    """V1 ``StatefulView.send()`` file/files forwarding and rollback close.

    Sibling of ``TestStatefulLayoutViewSend`` in ``test_layout_view.py``;
    same shape, V1 base path.
    """

    async def test_send_forwards_files_to_discord(self):
        """``files=`` reaches the underlying send call alongside ``view=``."""
        interaction = _make_interaction()
        view = StatefulView(interaction=interaction)
        photo = MagicMock(spec=discord.File)

        await view.send(files=[photo])

        call_kwargs = interaction.response.send_message.call_args.kwargs
        assert call_kwargs["files"] == [photo]
        assert call_kwargs["view"] is view

    async def test_send_forwards_single_file_to_discord(self):
        """``file=`` (singular) reaches the underlying send call."""
        interaction = _make_interaction()
        view = StatefulView(interaction=interaction)
        photo = MagicMock(spec=discord.File)

        await view.send(file=photo)

        call_kwargs = interaction.response.send_message.call_args.kwargs
        assert call_kwargs["file"] is photo

    async def test_send_omits_files_when_unset(self):
        """Send-kwargs carry no ``file``/``files`` keys unless callers supplied them."""
        interaction = _make_interaction()
        view = StatefulView(interaction=interaction)

        await view.send()

        call_kwargs = interaction.response.send_message.call_args.kwargs
        assert "files" not in call_kwargs
        assert "file" not in call_kwargs

    async def test_send_failure_closes_file_handles(self):
        """Caller-supplied file handles get closed when the send raises before HTTP."""
        interaction = _make_interaction()
        interaction.response.send_message = AsyncMock(side_effect=Exception("fail"))
        view = StatefulView(interaction=interaction)
        photo1 = MagicMock(spec=discord.File)
        photo2 = MagicMock(spec=discord.File)

        with pytest.raises(Exception, match="fail"):
            await view.send(files=[photo1, photo2])

        photo1.close.assert_called_once()
        photo2.close.assert_called_once()

    async def test_send_failure_closes_singular_file(self):
        """``file=`` (singular) also gets closed on rollback."""
        interaction = _make_interaction()
        interaction.response.send_message = AsyncMock(side_effect=Exception("fail"))
        view = StatefulView(interaction=interaction)
        photo = MagicMock(spec=discord.File)

        with pytest.raises(Exception, match="fail"):
            await view.send(file=photo)

        photo.close.assert_called_once()

    async def test_send_takes_build_ui_content_when_given_none(self):
        """``build_ui()``'s dict is the V1 view's render: a bare ``send()``
        posted the controls over an empty body while every redraw used it."""
        interaction = _make_interaction()

        class _View(StatefulView):
            def build_ui(self):
                return {"content": "hello", "embed": discord.Embed(title="Panel")}

        await _View(interaction=interaction).send()

        call_kwargs = interaction.response.send_message.call_args.kwargs
        assert call_kwargs["content"] == "hello"
        assert call_kwargs["embed"].title == "Panel"

    @pytest.mark.parametrize("no_content", ["no-build-ui", "returns-none", "no-content-keys"])
    async def test_a_view_whose_build_ui_gives_no_content_sends_its_nav_rebuild_content(
        self, no_content
    ):
        """A view whose content came from nav_rebuild alone, the content pop()
        restores it with, posted its controls over an empty body."""
        interaction = _make_interaction()
        hooks = {
            "no-build-ui": {},
            "returns-none": {"build_ui": lambda self: None},
            "no-content-keys": {"build_ui": lambda self: {"attachments": []}},
        }[no_content]
        _View = type(
            "_View",
            (StatefulView,),
            {"nav_rebuild": staticmethod(lambda v: {"embed": discord.Embed(title="Nav")}), **hooks},
        )

        await _View(interaction=interaction).send()

        assert interaction.response.send_message.call_args.kwargs["embed"].title == "Nav"

    async def test_build_ui_content_wins_and_nav_rebuild_does_not_run(self):
        interaction = _make_interaction()
        ran = []

        class _View(StatefulView):
            nav_rebuild = staticmethod(lambda v: ran.append(1))

            def build_ui(self):
                return {"embed": discord.Embed(title="Built")}

        await _View(interaction=interaction).send()

        assert ran == []
        assert interaction.response.send_message.call_args.kwargs["embed"].title == "Built"

    async def test_content_passed_to_send_shows_above_the_build_ui_embed(self):
        """Text passed to send() took the place of the view's whole body, so a
        panel sent with a heading posted no embed."""
        interaction = _make_interaction()

        class _View(StatefulView):
            def build_ui(self):
                return {"content": "Built text", "embed": discord.Embed(title="Built")}

        await _View(interaction=interaction).send(content="mine")

        call_kwargs = interaction.response.send_message.call_args.kwargs
        assert call_kwargs["content"] == "mine"
        assert call_kwargs["embed"].title == "Built"

    @pytest.mark.parametrize("given", ["embed", "embeds"])
    async def test_an_embed_passed_to_send_wins_over_the_build_ui_embed(self, given):
        interaction = _make_interaction()
        value = {"embed": discord.Embed(title="Mine"), "embeds": []}[given]

        class _View(StatefulView):
            def build_ui(self):
                return {"content": "Built text", "embed": discord.Embed(title="Built")}

        await _View(interaction=interaction).send(**{given: value})

        call_kwargs = interaction.response.send_message.call_args.kwargs
        assert call_kwargs[given] is value
        assert call_kwargs["content"] == "Built text"
        assert "embed" not in call_kwargs or given == "embed"

    async def test_with_content_and_an_embed_passed_build_ui_does_not_run(self):
        interaction = _make_interaction()
        built = []

        class _View(StatefulView):
            nav_rebuild = staticmethod(lambda v: built.append(2))

            def build_ui(self):
                built.append(1)
                return {"embed": discord.Embed(title="Built")}

        mine = discord.Embed(title="Mine")
        await _View(interaction=interaction).send(content="mine", embed=mine)

        call_kwargs = interaction.response.send_message.call_args.kwargs
        assert built == []
        assert call_kwargs["content"] == "mine" and call_kwargs["embed"] is mine

    @pytest.mark.parametrize("given", ["content", "embed", "embeds"])
    async def test_a_send_given_content_or_an_embed_does_not_ask_nav_rebuild(self, given):
        """A nav_rebuild written for pop() reads the posted message, so asked at
        a send given only content or only an embed it raised and the panel was
        never posted, where the send had gone out with what was passed."""
        interaction = _make_interaction()
        asked = []

        def pop_only(view):
            asked.append(view)
            return {"embed": discord.Embed(title=f"Back on {view.message.id}")}

        class _View(StatefulView):
            nav_rebuild = staticmethod(pop_only)

        value = {
            "content": "mine",
            "embed": discord.Embed(title="Mine"),
            "embeds": [discord.Embed(title="Mine")],
        }[given]
        await _View(interaction=interaction).send(**{given: value})

        call_kwargs = interaction.response.send_message.call_args.kwargs
        assert asked == []
        assert call_kwargs[given] is value

    async def test_an_async_build_ui_supplies_the_content(self):
        interaction = _make_interaction()

        class _View(StatefulView):
            async def build_ui(self):
                await asyncio.sleep(0)
                return {"embed": discord.Embed(title="Loaded")}

        await _View(interaction=interaction).send()

        assert interaction.response.send_message.call_args.kwargs["embed"].title == "Loaded"

    async def test_build_ui_reads_the_state_seed_initial_state_wrote(self):
        """The content is built after ``seed_initial_state``, as a V1 pattern's
        first embed is, so it shows the seeded value."""
        interaction = _make_interaction()

        class _View(StatefulView):
            async def seed_initial_state(self, state):
                state["application"]["probe_seeded"] = "seeded"

            def build_ui(self):
                seeded = self.state_store.state["application"].get("probe_seeded")
                return {"content": seeded}

        await _View(interaction=interaction).send()

        assert interaction.response.send_message.call_args.kwargs["content"] == "seeded"

    async def test_only_the_message_content_keys_are_taken(self):
        """``attachments`` is an edit keyword with no meaning at a send, and the
        dict's mention rules go only with its content, which this dict leaves out."""
        interaction = _make_interaction()
        file = MagicMock(spec=discord.File)

        class _View(StatefulView):
            def build_ui(self):
                return {
                    "embed": discord.Embed(title="Panel"),
                    "attachments": [file],
                    "allowed_mentions": discord.AllowedMentions(users=True),
                }

        await _View(interaction=interaction).send()

        call_kwargs = interaction.response.send_message.call_args.kwargs
        assert "attachments" not in call_kwargs
        assert "allowed_mentions" not in call_kwargs
        assert call_kwargs["embed"].title == "Panel"

    async def test_the_dicts_mention_rules_go_with_its_content(self):
        """Every redraw sends the dict's content under its rules; the first send
        used the view's default, so a mention the dict silenced pinged."""
        quiet = discord.AllowedMentions.none()

        class _View(StatefulView):
            allowed_mentions = discord.AllowedMentions(users=True)

            def build_ui(self):
                return {"content": "<@123> your turn", "allowed_mentions": quiet}

        interaction = _make_interaction()
        await _View(interaction=interaction).send()

        call_kwargs = interaction.response.send_message.call_args.kwargs
        assert call_kwargs["content"] == "<@123> your turn"
        assert call_kwargs["allowed_mentions"] is quiet

    async def test_the_callers_mention_rules_win_over_the_dicts(self):
        loud = discord.AllowedMentions(users=True)

        class _View(StatefulView):
            def build_ui(self):
                return {
                    "content": "<@123> your turn",
                    "allowed_mentions": discord.AllowedMentions.none(),
                }

        interaction = _make_interaction()
        await _View(interaction=interaction).send(allowed_mentions=loud)

        assert interaction.response.send_message.call_args.kwargs["allowed_mentions"] is loud

    async def test_a_misspelled_key_in_the_dict_is_refused_at_the_send(self):
        """It posted the message without the key, and raised only at the first redraw."""

        class _View(StatefulView):
            def build_ui(self):
                return {"embed": discord.Embed(title="Panel"), "contnet": "header"}

        interaction = _make_interaction()
        with pytest.raises(
            TypeError,
            match=r"_View\.build_ui\(\)'s dict has the key 'contnet', which is not read\. "
            r"Did you mean 'content'\?",
        ):
            await _View(interaction=interaction).send()
        interaction.response.send_message.assert_not_called()

    async def test_a_key_refresh_refuses_is_refused_at_the_send(self):
        class _View(StatefulView):
            def build_ui(self):
                return {"embed": discord.Embed(title="Panel"), "file": MagicMock(spec=discord.File)}

        interaction = _make_interaction()
        with pytest.raises(
            TypeError, match=r"_View\.build_ui\(\) returned 'file', which refresh\(\) cannot send"
        ):
            await _View(interaction=interaction).send()
        interaction.response.send_message.assert_not_called()

    async def test_nav_rebuild_keeps_the_keys_pops_edit_takes(self):
        """pop() edits with nav_rebuild's dict in one request where it can, and
        that endpoint takes suppress_embeds; only a misspelled key is refused."""

        def shown(view):
            return {"embed": discord.Embed(title="Panel"), "suppress_embeds": False}

        class _Kept(StatefulView):
            nav_rebuild = staticmethod(shown)

        interaction = _make_interaction()
        await _Kept(interaction=interaction).send()
        assert interaction.response.send_message.call_args.kwargs["embed"].title == "Panel"

        class _Misspelled(StatefulView):
            nav_rebuild = staticmethod(lambda view: {"embedd": discord.Embed()})

        with pytest.raises(TypeError, match=r"Did you mean 'embed'\?"):
            await _Misspelled(interaction=_make_interaction()).send()

    @pytest.mark.parametrize("returned", [None, "text", ["list"]])
    async def test_a_build_ui_returning_no_dict_adds_nothing(self, returned):
        interaction = _make_interaction()

        class _View(StatefulView):
            def build_ui(self):
                return returned

        await _View(interaction=interaction).send()

        call_kwargs = interaction.response.send_message.call_args.kwargs
        assert not {"content", "embed", "embeds"} & call_kwargs.keys()

    async def test_a_raising_nav_rebuild_rolls_the_send_back(self):
        """With no build_ui(), the first send asks nav_rebuild for its content,
        and a hook that raises there rolls the send back as build_ui() does."""
        interaction = _make_interaction()

        def broken(view):
            raise RuntimeError("template missing")

        class _View(StatefulView):
            nav_rebuild = staticmethod(broken)

        view = _View(interaction=interaction)
        with pytest.raises(RuntimeError, match="template missing"):
            await view.send()

        assert interaction.response.send_message.await_count == 0
        assert view.id not in get_store()._active_views

    async def test_a_raising_build_ui_rolls_the_send_back(self):
        interaction = _make_interaction()

        class _View(StatefulView):
            def build_ui(self):
                raise RuntimeError("build failed")

        view = _View(interaction=interaction)
        with pytest.raises(RuntimeError, match="build failed"):
            await view.send()

        assert interaction.response.send_message.await_count == 0
        assert view.id not in get_store()._active_views

    async def test_a_build_ui_that_loads_is_named_in_the_refusal(self):
        """The first send draws its embed from build_ui() inside the send's
        reload turn, so a load() there is refused; the message named only
        on_load() and the render path."""

        class _View(StatefulView):
            async def build_ui(self):
                await self.load()
                return {"embed": discord.Embed(title="loaded")}

        view = _View(interaction=_make_interaction())
        with pytest.raises(RuntimeError, match=r"draws its first embed from build_ui\(\)"):
            await view.send()

    async def test_send_rollback_unregisters_view(self):
        """Failed send still routes through the existing rollback registry cleanup."""
        interaction = _make_interaction()
        interaction.response.send_message = AsyncMock(side_effect=Exception("fail"))
        view = StatefulView(interaction=interaction)
        store = get_store()
        photo = MagicMock(spec=discord.File)

        with pytest.raises(Exception, match="fail"):
            await view.send(files=[photo])

        assert view.id not in store._active_views
