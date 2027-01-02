# // ========================================( Modules )======================================== // #


import logging
from typing import Optional

import discord
from discord import AllowedMentions, Interaction

from ..exceptions import InstanceLimitError
from ..utils.coercion import _coerce_user_ids, is_snowflake
from ..utils.guards import _holds_permissions, _missing_permissions, _permission_phrase
from ..utils.hooks import await_maybe
from ..utils.responses import (
    DISCORD_CALL_ERRORS,
    _answered_too_late,
    _collect_replies,
    _reply_privately,
    describe_discord_error,
)
from ._common import _view_class_registry

logger = logging.getLogger(__name__)


def _class_for_session_key(key: str) -> Optional[type]:
    """The registered view class whose session key is ``key``, or ``None``."""
    return next((c for c in _view_class_registry.values() if c._class_session_key() == key), None)


# A pushed view's root limit not carried yet (None is a limit: unlimited).
_ROOT_LIMIT_UNKNOWN = object()

# Class names already warned about an author locked out of their own view.
# Dedupes to once per class so repeat opens do not spam the log.
_user_id_lock_out_warned: set = set()

# Class names already warned about a "guild" limit on a view sent outside a server.
_limit_unkeyed_warned: set = set()


# // ========================================( Mixin )======================================== // #


class _AccessMixin:
    """Who may use a stateful view, and how many of it may exist.

    Holds the access check (``owner_only``, ``allowed_users``) and the instance
    and participant limits, with the hooks that answer a refusal.
    """

    # // ==================( Access Control )================== // #

    # Assignment coerces Members, Users, and Objects to ids, so
    # ``{ctx.author, opponent}`` works. ``None`` falls back to owner_only.
    @property
    def allowed_users(self) -> Optional[frozenset]:
        return getattr(self, "_cascadeui_allowed_users", None)

    @allowed_users.setter
    def allowed_users(self, value) -> None:
        if value is None:
            self._cascadeui_allowed_users = None
        else:
            self._cascadeui_allowed_users = _coerce_user_ids(value, "allowed_users")

    async def interaction_check(self, interaction: Interaction) -> bool:
        """Called before every component callback to validate the interaction.

        Access control priority:

        1. ``allowed_users`` is not None -- only users in the set can interact.
        2. ``owner_only`` is True -- only the view creator can interact.
        3. Otherwise -- all users can interact.

        A click that passes must also hold ``required_permissions`` when it is
        set, read from ``interaction.permissions`` on every click, so someone
        who loses a permission cannot keep using a panel they opened. The
        library's Back, Exit, and Continue still work for the only person a
        view is for, so they can leave it.

        When ``allowed_users`` is set, it overrides ``owner_only`` completely.
        Set it in ``__init__`` for dynamic allowlists::

            self.allowed_users = {self.user_id, opponent.id}

        The ``owner_only`` check is skipped when ``self.user_id`` is None
        (e.g. restored PersistentViews with no originating user context).
        ``allowed_users`` is always enforced regardless of ``user_id``.

        Override this for custom access control (e.g. role-based checks),
        calling ``await super().interaction_check(interaction)`` to preserve
        the built-in checks. A rule of your own that asks :meth:`is_way_out`
        before it refuses lets a person leave a screen only they can use.
        """
        if self.allowed_users is not None:
            allowed = interaction.user.id in self.allowed_users
        elif self.owner_only and self.user_id is not None:
            allowed = interaction.user.id == self.user_id
        else:
            allowed = True
        if not allowed:
            await self._answer_access_refusal(
                "on_unauthorized", "unauthorized_message", self.on_unauthorized, (interaction,)
            )
            self._refused_by_rule = interaction
            return False
        required = self.required_permissions
        if (
            required is not None
            and not _holds_permissions(interaction, required)
            and not self._is_way_out(interaction)
        ):
            missing = _missing_permissions(interaction, required)
            await self._answer_access_refusal(
                "on_missing_permissions",
                "missing_permissions_message",
                self.on_missing_permissions,
                (interaction, missing),
            )
            self._refused_by_rule = interaction
            return False
        return True

    def _only_for(self, interaction: Interaction) -> bool:
        """Whether nobody but the person behind ``interaction`` could use this view."""
        if self._ephemeral:
            return True
        if self.allowed_users is not None:
            return self.allowed_users == {interaction.user.id}
        return self.owner_only and self.user_id == interaction.user.id

    def is_way_out(self, interaction: Interaction) -> bool:
        """Whether this is a click on the library's Back, Exit, or Continue by the only person the view is for.

        Refused too, it would leave them on a screen where nothing works until
        it times out (a panel showing its Continue button shows nothing else), so ``required_permissions`` lets it through, and an
        ``interaction_check()`` of your own can ask the same. ``False`` on a
        screen others use, where closing it is for those the rule admits.
        """
        return self._is_way_out(interaction)

    def _is_way_out(self, interaction: Interaction) -> bool:
        """What :meth:`is_way_out` answers, for the library's own check.

        Apart from the public name, so a subclass's own ``is_way_out()`` that
        means something else never decides who ``required_permissions`` admits.
        """
        data = getattr(interaction, "data", None)
        clicked = data.get("custom_id") if isinstance(data, dict) else None
        if clicked is None or not self._only_for(interaction):
            return False
        return any(
            getattr(item, "_cascadeui_way_out", False) is True and item.custom_id == clicked
            for item in self.walk_children()
        )

    def _missing_for_its_only_user(self, interaction) -> Optional[discord.Permissions]:
        """The permissions missing, when this view is only for someone who lacks them, else None.

        Read before a push shows it. A view others may use (a card for staff) is
        theirs to act on. A class with an ``interaction_check()`` of its own
        decides for itself who gets in, so it is judged on the click.
        """
        required = self.required_permissions
        if required is None or not isinstance(
            getattr(interaction, "permissions", None), discord.Permissions
        ):
            return None
        own = getattr(self.interaction_check, "__func__", None) is _AccessMixin.interaction_check
        if not own or _holds_permissions(interaction, required) or not self._only_for(interaction):
            return None
        return _missing_permissions(interaction, required)

    async def _answer_access_refusal(self, hook_name, message_name, hook, args) -> None:
        """Run a refusal hook; send its default when it answered too late through the response."""
        interaction = args[0]
        replied: set = set()
        try:
            with _collect_replies(replied):
                await await_maybe(hook(*args))
        except (discord.InteractionResponded, *DISCORD_CALL_ERRORS) as failure:
            if not _answered_too_late(failure, interaction, replied):
                raise
            logger.warning(
                f"{hook_name}() of {type(self).__name__} answered through "
                f"interaction.response after the click was acknowledged "
                f"({describe_discord_error(failure)}), so the default {hook_name}() ran in its "
                f"place ({message_name}). Reply through respond(), which sends a followup once the "
                f"click is acknowledged, {self.auto_defer_delay}s after it arrives."
            )
            await getattr(_AccessMixin, hook_name)(self, *args)

    async def on_unauthorized(self, interaction: Interaction) -> None:
        """Called when a non-allowed user tries to interact with this view.

        Default implementation sends ``unauthorized_message`` as an
        ephemeral response.  Override for custom UX (logging the attempt,
        sending a custom embed, falling back to a read-only view, etc.).

        This is *only* called when the user fails the
        ``allowed_users`` / ``owner_only`` check inside ``interaction_check``;
        a user it admits who lacks ``required_permissions`` reaches
        :meth:`on_missing_permissions` instead.  The library has already
        decided to reject the interaction by the time this method runs --
        overriding it does not allow the interaction to proceed, only
        customizes the response shown to the user. With ``unauthorized_message``
        set to ``None`` it sends nothing, and the click is still acknowledged.
        """
        await _reply_privately(
            interaction,
            self.unauthorized_message,
            what="unauthorized reply",
            owner=type(self).__name__,
            send=self.respond,
            log=logger,
        )

    async def on_missing_permissions(
        self, interaction: Interaction, missing: discord.Permissions
    ) -> None:
        """Called when a user the view admits lacks ``required_permissions``.

        ``missing`` holds only the permissions they lack. The default sends
        ``missing_permissions_message`` as an ephemeral reply, its
        ``{permissions}`` naming them ("the **Manage Messages** permission"), or
        nothing when it is ``None``. As with :meth:`on_unauthorized`, the
        click is already refused; an override only changes the answer.
        """
        if self.missing_permissions_message is None:
            return
        text = self.missing_permissions_message.format(permissions=_permission_phrase(missing))
        await _reply_privately(
            interaction,
            text,
            what="missing-permissions reply",
            owner=type(self).__name__,
            send=self.respond,
            log=logger,
        )

    def _warn_if_locked_out(self) -> None:
        """Warn once per class when a non-user ``user_id`` locks out its author.

        ``user_id`` names the view's owner, and the framework reads it for
        access control, session derivation, and instance scoping. An id that
        addresses something other than a Discord user is read the same way,
        and the access check then measures every clicker against a value none
        of them can match.

        Two conditions have to agree before this says anything, because either
        one alone describes working code. Naming an owner who is not the
        clicker is supported (the game examples hand the challenger ownership
        from the opponent's Accept click, and an admin who posts a panel for
        somebody else is doing the same thing on purpose), so a locked-out
        author proves nothing by itself. And an application's own identifier is
        inert until something reads it, so an id that fails
        :func:`~cascadeui.utils.is_snowflake` proves nothing either. Together
        they describe one thing only: an id that cannot name a Discord user,
        sitting where the access check reads it, locking out the author.

        The pairing leaves one shape quiet. An id that is not a snowflake still
        keys the instance index, so a view that sets ``instance_limit`` and
        admits its author through ``allowed_users`` scopes every user onto one
        key while this stays silent. That shape surfaces on its own: under the
        default ``instance_policy`` the second user to open the view replaces
        the first.

        Two reasons this runs from the send pipeline and nowhere else.
        ``allowed_users`` is conventionally assigned after ``super().__init__()``
        returns, so the question has no answer at the construction site. And
        ``_navigate_to`` supplies ``user_id`` as an explicit kwarg, which makes
        every pushed child of a divergent-owner parent look explicit too:
        checking there would warn once per class all the way down the nav tree.
        The root view answers for itself at its own send; its children inherit
        the owner and stay quiet.
        """
        if not self._explicit_user_id:
            return
        if self.interaction is None or self.user_id is None:
            return
        if is_snowflake(self.user_id):
            return
        author = self.interaction.user.id
        if author == self.user_id:
            return

        # Mirrors interaction_check's own order: allowed_users overrides
        # owner_only, so the branch that rejects is the one to name.
        if self.allowed_users is not None:
            blocker = "allowed_users does not include them"
            locked_out = author not in self.allowed_users
        elif self.owner_only:
            blocker = "owner_only admits only user_id"
            locked_out = True
        else:
            return
        if not locked_out:
            return

        cls_name = type(self).__qualname__
        if cls_name in _user_id_lock_out_warned:
            return
        _user_id_lock_out_warned.add(cls_name)
        logger.warning(
            f"{cls_name} was built by user {author} with user_id={self.user_id}, "
            f"which is not a Discord ID, and {author} cannot interact with the "
            f"result ({blocker}). user_id names the view's owner and is read for "
            f"access control, session identity, and instance scoping. Give "
            f"application data a kwarg name of its own."
        )

    def _warn_guild_limit_unkeyed(self) -> None:
        """Warn once per class that a ``"guild"`` limit cannot count a view outside a server."""
        cls_name = type(self).__qualname__
        if cls_name in _limit_unkeyed_warned:
            return
        _limit_unkeyed_warned.add(cls_name)
        logger.warning(
            f"{cls_name} was sent outside a server (a DM), where its instance_limit with "
            f"instance_scope='guild' counts nothing: there is no server to count it in. "
            f"Mark the command guild-only (@commands.guild_only()), or use "
            f"instance_scope='user_guild' to count each person's DMs as one place."
        )

    def _warn_ownerless_limit(self, scope: str) -> None:
        """Warn once per class that a limit counted per person has no person to count for."""
        cls_name = type(self).__qualname__
        if cls_name in _limit_unkeyed_warned:
            return
        _limit_unkeyed_warned.add(cls_name)
        logger.warning(
            f"{cls_name} was sent with no owner (context=channel, or user_id=None), where its "
            f"instance_limit with instance_scope={scope!r} counts nothing: it counts each "
            f"person's panels. Pass user_id=, or use instance_scope='guild' or 'global'."
        )

    # // ==================( Instance Limits )================== // #

    async def on_instance_limit(self, error: "InstanceLimitError") -> None:
        """Called when ``send()`` is blocked by the instance limit.

        Default implementation sends an ephemeral response using
        ``instance_limit_message`` (or ``error.default_message`` if unset)
        on the originating interaction or context.  A player refused while
        someone else's interaction is answered (a ``send()`` registering the
        players it lists) is named in the reply, with mentions switched off,
        rather than addressed as "you". Override for custom UX, e.g. dynamic
        phrasing tied to the user who already owns the existing session.

        If neither an interaction nor a command context is available (e.g.
        the view was built with ``context=channel``), the error is
        re-raised so the caller can handle it, and ``send()`` or
        ``register_participant()`` raises it.
        """
        if self.interaction is not None:
            reader = getattr(self.interaction, "user", None)
        else:
            reader = getattr(self.context, "author", None)
        reader_id = getattr(reader, "id", None)
        named = None if self.instance_limit_message else error._about_another(reader_id)
        message = named or self.instance_limit_message or error.default_message
        # Only the library's own naming reply turns mentions off; a bot's
        # message keeps the bot's mention rules.
        quiet = {"allowed_mentions": AllowedMentions.none()} if named else {}

        if self.interaction is not None:
            try:
                await self.respond(self.interaction, message, ephemeral=True, **quiet)
            except DISCORD_CALL_ERRORS as e:
                logger.debug(
                    f"Could not send instance limit response in {self.__class__.__name__}: {describe_discord_error(e)}"
                )
            return

        # A command's ctx answers its author. A bare channel has no one to
        # answer privately, and its send() takes no ephemeral=.
        if self.context is not None and hasattr(self.context, "author"):
            try:
                await self.context.send(message, ephemeral=True, **quiet)
            except DISCORD_CALL_ERRORS as e:
                logger.debug(
                    f"Could not send instance limit response in {self.__class__.__name__}: {describe_discord_error(e)}"
                )
            return

        # No interaction and no context -- nothing to respond on.  Re-raise
        # so the caller (likely a background task or raw Messageable path)
        # can decide what to do.
        raise error

    async def on_replaced(self) -> None:
        """Called when this view is about to be replaced by a new session.

        Fired by ``_enforce_instance_limit`` before ``exit()`` when
        ``instance_policy = "replace"`` evicts this view.  At this point
        the view is fully intact: ``_message``, ``_cascadeui_participants``, and
        channel access are all still live.

        Default implementation sends ``replaced_message`` to the channel
        when the attribute is set and the view has participants.
        Override for custom behavior (DMs, embeds, logging, conditional
        notification).  Errors raised here are logged but never block
        the new view's ``send()``.
        """
        # A message posted in a channel discord.py cannot build carries none.
        channel = getattr(self._message, "channel", None)
        if self.replaced_message and self._cascadeui_participants and channel is not None:
            try:
                await channel.send(self.replaced_message)
            except DISCORD_CALL_ERRORS as e:
                logger.debug(
                    f"Could not send replaced notification in {self.__class__.__name__}: {describe_discord_error(e)}"
                )

    async def _enforce_instance_limit(self):
        """Enforce instance limiting before sending.

        Called by concrete ``send()`` implementations. Exits overflow views
        under replace policy, or raises ``InstanceLimitError`` under reject policy.
        """
        if self.instance_limit is None:
            return

        # The scope the limit counts under, so the rejection is worded for it.
        scope = self._instance_root_scope or self.instance_scope
        scope_key = self.state_store._build_instance_scope_key(self)
        if scope_key is None:
            if scope == "guild" and not self.guild_id:
                self._warn_guild_limit_unkeyed()
            elif scope != "guild":
                self._warn_ownerless_limit(scope)
            return

        view_type = self._instance_root_class or type(self)._class_session_key()
        display_type = type(self).__name__
        existing = self.state_store._get_active_views(view_type, scope_key)
        # A replace() destination is registered before its caller sends it;
        # counting it would make the send exit the view it is sending.
        existing = [v for v in existing if v is not self]
        overflow = len(existing) - self.instance_limit + 1

        if overflow <= 0:
            return

        if self.instance_policy == "reject":
            raise InstanceLimitError(display_type, self.instance_limit, scope=scope)

        # Replace policy: only replace views owned by this user. Views where
        # this user is a participant (owned by someone else) are not replaceable.
        # Views with other users' investment (participants or attached children
        # belonging to a different user) are excluded when protect_attached is set.
        replaceable = [
            v
            for v in existing
            if v.user_id == self.user_id
            and not (v.protect_attached and v._has_other_users_attached(self.user_id))
        ]
        to_replace = replaceable[:overflow]

        if len(to_replace) < overflow:
            # Not enough owned views to replace (some are participant entries)
            raise InstanceLimitError(display_type, self.instance_limit, scope=scope)

        # Pre-scan: check all candidates before exiting any, so the
        # replace path never destroys views and then raises on a later
        # protected one.
        if not self._persistent:
            for old_view in to_replace:
                if getattr(old_view, "_persistent", False):
                    raise InstanceLimitError(display_type, self.instance_limit, scope=scope)

        # Notify each view before tearing it down. on_replaced fires
        # while the view is fully intact (message, participants, channel).
        # Errors are logged but never block the new view's send().
        for old_view in to_replace:
            await old_view._call_hook_safe(old_view.on_replaced)

        # Oldest first; each old view's replace_policy deletes its message or
        # closes it as exit() does. One whose push or pop lands meanwhile has
        # handed its place on, and the view that took it is exited instead.
        for old_view in to_replace:
            await old_view._exit_or_successor(
                lambda view: view.replace_policy == "delete", reason="replaced"
            )

    @classmethod
    def check_instance_available(
        cls,
        *,
        user_id: int | None = None,
        guild_id: int | None = None,
        session_origin: str | None = None,
        state_store=None,
    ) -> bool:
        """Check whether a new instance can be created without hitting the limit.

        A lightweight pre-check that avoids constructing the view. Useful
        when ``__init__`` does expensive work (database queries, API calls)
        and you want to fail fast.

        Counts both owner and participant occupancy: participants are
        tracked in the instance index under their own scope key, so a
        user who is a participant in someone else's game will correctly
        fail this check.

        Args:
            user_id: The Discord user ID for user-scoped limits.
            guild_id: The Discord guild ID for guild-scoped limits.
            session_origin: Key of a navigation chain's root view
                (``module.QualName``, or its ``session_class_key``). A view
                reached by ``push()`` counts under its root, with the root's
                ``instance_scope``; pass the root's key to check a pushed
                class the same way. Defaults to this class's own key. The
                limit read is the root class's: one set on a panel with
                ``set_class_attribute()`` is not visible here.
            state_store: Optional ``StateStore`` instance. Uses the
                singleton if not provided.

        Returns:
            ``True`` if another instance fits the limit (or no limit is set).
        """
        # A chain is indexed under its root, with the root's scope and limit,
        # so a check for the chain reads them from the root.
        governing = cls
        if session_origin is not None:
            governing = _class_for_session_key(session_origin) or cls
        if governing.instance_limit is None:
            return True

        from ..state.singleton import get_store

        store = state_store or get_store()

        scope = governing.instance_scope
        # Falsy ids are treated as absent here, matching how the instance
        # index itself keys views.
        scope_key = store._instance_key(scope, user_id=user_id or None, guild_id=guild_id or None)
        if scope_key is None:
            return True

        view_type = session_origin or cls._class_session_key()
        existing = store._get_active_views(view_type, scope_key)
        return len(existing) < governing.instance_limit

    def _root_instance_limit(self):
        """The ``instance_limit`` of this view's chain root, override included.

        A view is its own root until a push files it under another view; a
        chain whose root limit was not carried (restored or older) reads the
        root class's value.
        """
        if self._instance_root_class is None:
            return self.instance_limit
        if self._instance_root_limit is not _ROOT_LIMIT_UNKNOWN:
            return self._instance_root_limit
        root = _class_for_session_key(self._instance_root_class)
        return root.instance_limit if root is not None else self.instance_limit

    async def on_participant_limit(
        self, user_id: int, interaction: Optional[Interaction] = None
    ) -> None:
        """Called when ``register_participant`` is blocked by ``participant_limit``.

        Default implementation sends an ephemeral response using
        ``participant_limit_message`` on the supplied interaction (if any
        and not already responded). Override for custom UX: mention the
        joiner, log the rejection, redirect to a waitlist, etc.

        Unlike ``on_instance_limit``, this hook does *not* re-raise on
        missing interaction: capacity rejection is a routine lobby event,
        not an exceptional one. Callers that need to know whether the
        registration succeeded should check the bool return value of
        ``register_participant``. With ``participant_limit_message`` set to
        ``None`` it sends nothing.
        """
        if interaction is None:
            return
        await _reply_privately(
            interaction,
            self.participant_limit_message,
            what="participant limit reply",
            owner=type(self).__name__,
            send=self.respond,
            log=logger,
        )
