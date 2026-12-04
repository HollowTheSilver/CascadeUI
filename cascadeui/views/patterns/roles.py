# // ========================================( Modules )======================================== // #


import asyncio
import inspect
import logging
from typing import ClassVar, Dict, List, Optional, Union

import discord
from discord.ui import ActionRow, Container, TextDisplay

from ...components.base import (
    DynamicPersistentButton,
    _check_button_styles,
    _other_class_matching,
)
from ...components.patterns.v2 import card, divider
from ...components.types import MAX_MESSAGE_COMPONENTS, EmojiInput
from ...state.singleton import get_store
from ...utils.deprecation import REMOVED_IN, _in_library, warn_deprecated
from ...utils.guards import _ACTION_ROW_MAX_ITEMS, _check_button_label, _check_emoji, _is_blank
from ...utils.hooks import await_maybe, is_async_callable
from ...utils.responses import DISCORD_CALL_ERRORS, describe_discord_error, respond_safe
from ...utils.tasks import _acquires_at_once, _destroyed
from ..base import _library_load
from ..layout import StatefulLayoutView, count_components
from ..persistent import _PersistentMixin
from .types import _ROLE_SLUG_PATTERN, RoleCategory

logger = logging.getLogger(__name__)


# // ========================================( Registries )======================================== // #


# Maps category slug -> RoleCategory instance. The button class looks up
# cardinality flags + role list by slug at click time.
_role_category_registry: Dict[str, RoleCategory] = {}

# Maps category slug -> owning view class. The button class looks up the
# view class to dispatch hook classmethods (on_role_assigned, etc.).
# Kept disjoint from the category registry so the two can evolve
# independently if the shape ever needs to diverge.
_role_view_class_registry: Dict[str, type] = {}

# (member id, role id) -> the task handling that member's click on that role.
_role_clicks_in_flight: Dict[tuple, asyncio.Task] = {}

# (member id, category slug) -> (loop, lock): a member's clicks in one category
# take turns, the lock bound to the loop it was made on.
_role_category_turns: Dict[tuple, tuple] = {}

# The on_role_* hooks the click calls on the class, and the format hooks the
# default card calls on the class.
_ROLE_EVENT_HOOKS = (
    "on_role_assigned",
    "on_role_removed",
    "on_role_swap",
    "on_role_required_block",
    "on_role_error",
)
_ROLE_FORMAT_HOOKS = (
    "format_category_title",
    "format_category_hint",
    "format_button_label",
    "format_button_style",
    "format_button_emoji",
)


def _still_running(task: Optional[asyncio.Task]) -> bool:
    """Whether a recorded click is still being handled: a click destroyed with
    its loop runs no cleanup, so its record would otherwise hold for good."""
    return task is not None and not task.done() and not task.get_loop().is_closed()


def _category_turn(key: tuple) -> asyncio.Lock:
    """The lock a member's clicks in one category take turns on."""
    loop = asyncio.get_running_loop()
    held = _role_category_turns.get(key)
    if held is None or held[0] is not loop:
        held = _role_category_turns[key] = (loop, asyncio.Lock())
    return held[1]


def _panel_class(interaction: discord.Interaction, registered: type) -> type:
    """The class of the live panel a click came from, when it is ``registered`` or a subclass.

    A subclass inherits its parent's categories, which the registry files under
    the parent, so a click on the subclass's panel would otherwise run the
    parent's replies and hooks.
    """
    message_id = getattr(getattr(interaction, "message", None), "id", None)
    if message_id is None:
        return registered
    for view in get_store()._views_showing((message_id,)):
        if issubclass(type(view), registered):
            return type(view)
    return registered


# // ========================================( Role Toggle Button )======================================== // #


class _RoleToggleButton(
    DynamicPersistentButton,
    template=rf"roles:(?P<category_slug>{_ROLE_SLUG_PATTERN}):(?P<role_id>[0-9]+)",
):
    """Internal dynamic button that routes role-toggle clicks.

    Declared once at module import; all role buttons in every
    ``RolesLayoutView`` subclass route through this class via the
    template match. At click time the button looks up category metadata
    and the owning view class from the module registries and delegates
    to the view class's ``_handle_role_click`` classmethod.

    Not part of the public surface -- users subclass
    ``RolesLayoutView`` / ``PersistentRolesLayoutView`` instead.
    """

    def __init__(
        self,
        *,
        category_slug: str,
        role_id: int,
        label: Optional[str] = None,
        style: Optional[discord.ButtonStyle] = None,
        emoji: EmojiInput = None,
    ):
        custom_id = f"roles:{category_slug}:{role_id}"
        button = discord.ui.Button(
            label=label or None,
            custom_id=custom_id,
            style=style or discord.ButtonStyle.secondary,
            emoji=emoji,
        )
        super().__init__(button)
        self.category_slug = category_slug
        self.role_id = role_id

    async def callback(self, interaction: discord.Interaction) -> None:
        # An id no roles panel registered that another class's template also
        # matches is that class's: discord.py sends it the same click, and an
        # answer here would take the reply it owes.
        if self.category_slug not in _role_category_registry:
            owner = _other_class_matching(type(self), self.custom_id)
            if owner is not None:
                logger.debug(
                    f"Left a click on {self.custom_id!r} to {owner.__name__}: "
                    f"no roles panel registered {self.category_slug!r}"
                )
                return
        await super().callback(interaction)

    async def on_click(self, interaction: discord.Interaction) -> None:
        category = _role_category_registry.get(self.category_slug)
        view_class = _role_view_class_registry.get(self.category_slug)

        if category is None or view_class is None:
            # Stale button click against a slug that is no longer
            # registered (usually a code reload dropped the category).
            # Log and ack the interaction so the user does not see a
            # Discord "didn't respond in time" error.
            logger.warning(
                f"_RoleToggleButton click with unknown slug {self.category_slug!r}; "
                f"panel state out of sync with code"
            )
            await self.respond(
                interaction,
                "This role panel is out of date. An admin needs to re-post it.",
                ephemeral=True,
            )
            return

        # A click reads the member's roles from its own interaction, so a second
        # click sent before the first lands would repeat or undo that change. It
        # is dropped like a toggle's double-click; the trailing ack answers it.
        clicking = (interaction.user.id, self.role_id)
        if _still_running(_role_clicks_in_flight.get(clicking)):
            logger.debug(
                f"Dropped a click on {view_class.__name__} ({self.custom_id!r}): the same "
                f"role is still being toggled for this member"
            )
            return
        _role_clicks_in_flight[clicking] = asyncio.current_task()
        # Clicks on different roles of one category take turns, so the exclusive
        # and required rules see each change; one that waited reads the member's
        # roles again, since the ones its interaction carries are out of date.
        turn_key = (interaction.user.id, self.category_slug)
        turn = _category_turn(turn_key)
        waited = not _acquires_at_once(turn)
        try:
            async with turn:
                await _panel_class(interaction, view_class)._handle_role_click(
                    interaction, category, self.role_id, read_member=waited
                )
        finally:
            if _destroyed():
                raise
            _role_clicks_in_flight.pop(clicking, None)
            # A click still in line keeps the turn, or one arriving after this
            # would make a turn of its own and run beside it.
            if _acquires_at_once(turn):
                _role_category_turns.pop(turn_key, None)


# // ========================================( Shared Mixin )======================================== // #


class _BaseRolesMixin:
    """Shared role-panel machinery for the V2 pair.

    Holds class attributes, format hooks, event hooks, and the
    cardinality-enforcement logic in ``_handle_role_click``. Concrete
    subclasses ship the V2 ``build_ui`` that composes category cards.

    Internal. Not exported. The public hierarchy
    (``RolesLayoutView`` / ``PersistentRolesLayoutView``) is unchanged.

    **API grammar exception:** event hooks (``on_role_assigned``,
    ``on_role_removed``, ``on_role_swap``, ``on_role_required_block``,
    ``on_role_error``) are classmethods, not instance methods. The
    dispatch path goes through ``DynamicPersistentButton`` which has no
    view instance at click time -- the hook classmethods read class
    attributes (``cls.assigned_message``, etc.) and send responses via
    the public ``respond_safe`` helper. A hook override calls
    ``respond_safe(interaction, ...)`` for its own replies. Override
    signature uses ``cls`` instead of ``self``; ``super()`` still works
    normally.
    """

    _SYNC_HOOKS: ClassVar[tuple] = ("build_category_card",)

    # Declared by concrete subclasses; a panel built with none raises.
    categories: ClassVar[List[RoleCategory]] = []

    # === Heading ===
    title: ClassVar[Optional[str]] = "Server Roles"
    subtitle: ClassVar[Optional[str]] = None

    # === Mode hints ===
    # Text-size glyphs, not emoji: Discord draws an emoji code point (U+1F518)
    # larger than the text beside it, out of line with the asterisk.
    hint_normal: ClassVar[Optional[str]] = None
    hint_exclusive: ClassVar[Optional[str]] = "◉"  # ◉ fisheye -- "select one"
    hint_required: ClassVar[Optional[str]] = "*"
    hint_exclusive_required: ClassVar[Optional[str]] = "◉ *"  # ◉ *

    # === Response messages (format placeholders: {role}, {category}, {removed}) ===
    assigned_message: ClassVar[str] = "Gave you **{role}**."
    removed_message: ClassVar[str] = "Removed **{role}**."
    required_message: ClassVar[str] = "You must keep at least one **{category}** role."
    swap_message: ClassVar[str] = "Switched to **{role}** (removed {removed})."
    role_error_message: ClassVar[str] = "Could not update roles: {error}"

    _STR_OR_NONE_ATTRS: ClassVar[tuple] = (
        "title",
        "subtitle",
        "hint_normal",
        "hint_exclusive",
        "hint_required",
        "hint_exclusive_required",
    )
    # Each template renders inside a click handler, where a typo'd placeholder
    # would raise a bare KeyError. The test values carry the type each render
    # site passes, since a format spec valid for a str may not be for another;
    # error is tested as an exception, the stricter half of its union.
    _FORMAT_ATTRS: ClassVar[dict] = {
        **StatefulLayoutView._FORMAT_ATTRS,
        "assigned_message": {"role": "r", "category": "c"},
        "removed_message": {"role": "r", "category": "c"},
        "required_message": {"role": "r", "category": "c"},
        "swap_message": {"role": "r", "category": "c", "removed": "x"},
        "role_error_message": {"error": RuntimeError("e")},
    }
    # The role hooks and the hint router are classmethods: a role button
    # dispatches with no view instance, so they read these from the class.
    # A click finds its category in the registry the class body fills, so
    # an instance's own categories render buttons no click can resolve.
    _CLASS_ONLY_ATTRS: ClassVar[tuple] = (
        "categories",
        "assigned_message",
        "removed_message",
        "required_message",
        "swap_message",
        "role_error_message",
        "hint_normal",
        "hint_exclusive",
        "hint_required",
        "hint_exclusive_required",
    )

    # === Registration ===

    @classmethod
    def _validate_class_attributes(cls) -> None:
        """Definition-time checks for the format hooks and ``categories``.

        Collision policy: a slug already registered under a different class
        path (module + qualname) raises ``ValueError``, as do two categories
        of one class sharing a slug, since a role button finds its category
        by slug. Same path re-registration is a hot reload and overwrites.
        """
        super()._validate_class_attributes()

        # build_ui is synchronous and runs from __init__, so an async hook would
        # put a coroutine in the card text or a label, pass the validator, and
        # fail at send as unserializable JSON naming neither hook nor class.
        declared = cls._declarations()
        for name in _ROLE_FORMAT_HOOKS:
            hook = declared.get(name)
            if hook is not None and is_async_callable(hook):
                raise TypeError(
                    f"{cls.__name__}.{name} must be synchronous; the role card and "
                    f"its buttons compose inside build_ui, which runs from __init__ "
                    f"and cannot await it, so an async one reaches Discord as a "
                    f"coroutine rather than text."
                    f"\n  Fix: keep it a plain def. Resolve anything that needs "
                    f"awaiting in on_load and read the result here."
                )
        # The click and the default card call these on the class (a role button
        # has no panel instance), so a plain function would take its first
        # argument as self. A format hook is called that way only while the
        # card is the library's.
        on_class = {
            name: "a role button's click has no panel instance in hand"
            for name in _ROLE_EVENT_HOOKS
        }
        if "build_category_card" not in declared:
            on_class.update(
                {name: "the role card is built on the class" for name in _ROLE_FORMAT_HOOKS}
            )
        for name, reason in on_class.items():
            if inspect.isfunction(declared.get(name)):
                raise TypeError(
                    f"{cls.__name__}.{name} is a plain method, and the library calls it "
                    f"as cls.{name}(...), since {reason}, so its first argument would "
                    f"land in self."
                    f"\n  Fix: put @classmethod above it, with cls as its first parameter."
                )

        own_categories = declared.get("categories")
        if not own_categories:
            return

        new_path = f"{cls.__module__}.{cls.__qualname__}"
        own_slugs: Dict[str, RoleCategory] = {}
        for category in own_categories:
            if not isinstance(category, RoleCategory):
                raise TypeError(
                    f"{cls.__name__}.categories entries must be RoleCategory "
                    f"instances (got {type(category).__name__})"
                )
            if len(category.roles) > _ACTION_ROW_MAX_ITEMS:
                raise ValueError(
                    f"{cls.__name__}.categories: RoleCategory {category.name!r} has "
                    f"{len(category.roles)} roles, but a category renders as one "
                    f"ActionRow, which holds at most {_ACTION_ROW_MAX_ITEMS} buttons. Split it across "
                    f"multiple categories."
                )
            slug = category._slug()
            existing_cls = _role_view_class_registry.get(slug)
            if existing_cls is not None and existing_cls is not cls:
                existing_path = f"{existing_cls.__module__}.{existing_cls.__qualname__}"
                if existing_path != new_path:
                    raise ValueError(
                        f"RoleCategory slug collision: {category.name!r} "
                        f"(slug {slug!r}) is declared on both "
                        f"{existing_path} and {new_path}. A category's slug "
                        f"must be unique across every RolesLayoutView subclass "
                        f"in the process.\n"
                        f"  Fix: give one of them a key= of its own, or rename it."
                    )
            if slug in own_slugs:
                raise ValueError(
                    f"{cls.__name__}.categories: {own_slugs[slug].name!r} and "
                    f"{category.name!r} share the slug {slug!r}, which a role button "
                    f"names to find its category, so every click on the first one's "
                    f"buttons would reach the second and be refused. The slug is the "
                    f"category's key, or one made from its name that keeps only a-z "
                    f"and 0-9, lowercased, with other runs as '_'."
                    f"\n  Fix: give one a key= of its own, or rename one so the two "
                    f"differ in letters or digits."
                )
            own_slugs[slug] = category

    def __init_subclass__(cls, **kwargs):
        """Register each category's slug against this view class.

        The checks run in ``_validate_class_attributes``, before the base
        class registers anything, so a refused class is never registered.
        """
        super().__init_subclass__(**kwargs)
        # A plain subclass of this mixin is not a view and takes no clicks; its
        # categories register with the view class that lists it as a mixin.
        if not issubclass(cls, StatefulLayoutView):
            return
        for category in cls._declarations().get("categories") or ():
            slug = category._slug()
            _role_category_registry[slug] = category
            _role_view_class_registry[slug] = cls
        if not _in_library(cls.__module__):
            base = next(k for k in cls.__mro__[1:] if _in_library(k.__module__))
            warn_deprecated(
                f"{cls.__qualname__} subclasses {base.__name__}, which is deprecated and will "
                f"be removed in {REMOVED_IN}: build the panel from a PersistentLayoutView whose "
                f"buttons add or remove the role in their callback (a DynamicPersistentButton "
                f"keeps working after a restart)."
            )

    # === Format hooks (all classmethods; override for custom rendering) ===

    @classmethod
    def format_category_title(cls, category: RoleCategory) -> str:
        """Heading line for one category. Default: ``f"### {category.name}"``."""
        if category.icon:
            return f"### {category.icon} {category.name}"
        return f"### {category.name}"

    @classmethod
    def format_category_hint(cls, category: RoleCategory) -> Optional[str]:
        """Hint string rendered under the category heading.

        Routes to one of ``hint_normal`` / ``hint_exclusive`` /
        ``hint_required`` / ``hint_exclusive_required`` based on the
        category's boolean cardinality flags. Returns ``None`` when the
        routed hint attribute is ``None`` (no hint rendered).
        """
        if category.exclusive and category.required:
            return cls.hint_exclusive_required
        if category.exclusive:
            return cls.hint_exclusive
        if category.required:
            return cls.hint_required
        return cls.hint_normal

    @classmethod
    def format_button_label(cls, role_name: str, role_id: int, category: RoleCategory) -> str:
        """Button label. Default: ``role_name``."""
        return role_name

    @classmethod
    def format_button_emoji(
        cls, role_name: str, role_id: int, category: RoleCategory
    ) -> EmojiInput:
        """Button emoji. Default: ``None``."""
        return None

    @classmethod
    def format_button_style(
        cls, role_name: str, role_id: int, category: RoleCategory
    ) -> discord.ButtonStyle:
        """Button style. Default: ``category.button_style`` or ``secondary``."""
        return category.button_style or discord.ButtonStyle.secondary

    @classmethod
    def build_category_card(cls, category: RoleCategory) -> Container:
        """Render one category as a Container with title, hint, and buttons.

        A classmethod (like every render hook here) because the
        ``DynamicPersistentButton`` dispatch path has no view instance at
        click time. Default composes the smaller ``format_*`` hooks. Override
        only when the whole card layout needs to change (different structure,
        multiple rows, custom components); override ``format_*`` hooks for
        decorative tweaks.
        """
        items: list = [TextDisplay(cls.format_category_title(category))]

        hint = cls.format_category_hint(category)
        if hint:
            items.append(TextDisplay(hint))

        if category.description:
            items.append(TextDisplay(category.description))

        items.append(divider())

        slug = category._slug()
        buttons = []
        for role_name, role_id in category.roles.items():
            style = cls.format_button_style(role_name, role_id, category)
            _check_button_styles(cls.__name__, **{"format_button_style()": style})
            label = cls.format_button_label(role_name, role_id, category)
            emoji = cls.format_button_emoji(role_name, role_id, category)
            if (not label or _is_blank(label)) and (not emoji or _is_blank(emoji)):
                raise ValueError(
                    f"{cls.__name__}: the button for {role_name!r} in {category.name!r} has "
                    f"neither a label nor an emoji, and Discord refuses a button that shows "
                    f"nothing.\n  Fix: return text from format_button_label(), or an emoji "
                    f"from format_button_emoji() for a button that shows only the emoji."
                )
            _check_emoji(
                f"{cls.__name__}.format_button_emoji() for {role_name!r} in {category.name!r}",
                emoji,
            )
            _check_button_label(
                f"{cls.__name__}.format_button_label() for {role_name!r} in {category.name!r}",
                label,
            )
            buttons.append(
                _RoleToggleButton(
                    category_slug=slug,
                    role_id=role_id,
                    label=label,
                    style=style,
                    emoji=emoji,
                )
            )
        items.append(ActionRow(*buttons))

        return card(*items, color=category.color)

    # === Click handler (internal) ===

    @classmethod
    async def _handle_role_click(
        cls,
        interaction: discord.Interaction,
        category: RoleCategory,
        role_id: int,
        *,
        read_member: bool = False,
    ) -> None:
        """Apply cardinality, mutate roles, dispatch the right hook.

        Internal entry point called by ``_RoleToggleButton.on_click``.
        Users override the individual ``on_role_*`` hooks rather than
        this method. ``read_member`` fetches the member's roles from Discord
        instead of trusting the ones the interaction carries.
        """
        guild = interaction.guild
        if guild is None:
            await respond_safe(interaction, "Role panels only work in a server.", ephemeral=True)
            return

        member = interaction.user
        if read_member:
            try:
                member = await guild.fetch_member(member.id)
            except DISCORD_CALL_ERRORS as exc:
                logger.warning(
                    f"Could not read {member}'s roles before a role click: "
                    f"{describe_discord_error(exc)}"
                )
                await await_maybe(cls.on_role_error(interaction, exc))
                return
        role = guild.get_role(role_id)
        if role is None:
            await await_maybe(
                cls.on_role_error(
                    interaction,
                    f"Role with ID {role_id} not found in this server.",
                )
            )
            return

        category_role_ids = set(category.roles.values())
        if role_id not in category_role_ids:
            # A button from an older post of the panel, still live, can name
            # a role the category no longer offers.
            await await_maybe(
                cls.on_role_error(interaction, "That role is no longer offered on this panel.")
            )
            return
        is_present = role in member.roles
        if is_present and category.required:
            current_in_category = [r for r in member.roles if r.id in category_role_ids]
            if len(current_in_category) <= 1:
                await await_maybe(cls.on_role_required_block(interaction, member, role, category))
                return

        # Only the role change is caught: a hook that fails after it landed is
        # not a failed toggle, and on_role_error would tell the member it was.
        roles_removed: List[discord.Role] = []
        try:
            if is_present:
                await member.remove_roles(role, reason="Role panel toggle")
            else:
                if category.exclusive:
                    roles_removed = [
                        r for r in member.roles if r.id in category_role_ids and r.id != role.id
                    ]
                # The new role goes on first: when Discord refuses it (a role
                # above the bot's), the member keeps the one they had.
                await member.add_roles(role, reason="Role panel toggle")
                if roles_removed:
                    await member.remove_roles(*roles_removed, reason="Role panel swap")
        except discord.Forbidden as exc:
            logger.warning(
                f"Missing permission to toggle role {role.name!r} for " f"{member}: {exc}"
            )
            await await_maybe(cls.on_role_error(interaction, exc))
            return
        except DISCORD_CALL_ERRORS as exc:
            # RateLimited, aiohttp's transport errors, and its total timeout are
            # not HTTPException subclasses, so the tuple names them; one escaping
            # here would skip on_role_error and leave the click with a silent
            # acknowledgement.
            logger.warning(f"Could not toggle role {role.name!r}: {describe_discord_error(exc)}")
            await await_maybe(cls.on_role_error(interaction, exc))
            return

        if is_present:
            await await_maybe(cls.on_role_removed(interaction, member, role, category))
        elif roles_removed:
            await await_maybe(cls.on_role_swap(interaction, member, role, roles_removed, category))
        else:
            await await_maybe(cls.on_role_assigned(interaction, member, role, category))

    # === Event hooks (classmethods; override for custom behavior) ===

    @classmethod
    async def on_role_assigned(
        cls,
        interaction: discord.Interaction,
        member: discord.Member,
        role: discord.Role,
        category: RoleCategory,
    ) -> None:
        """Called after a role is added (no swap). Default: ephemeral assigned_message."""
        message = cls.assigned_message.format(role=role.name, category=category.name)
        await respond_safe(interaction, message, ephemeral=True)

    @classmethod
    async def on_role_removed(
        cls,
        interaction: discord.Interaction,
        member: discord.Member,
        role: discord.Role,
        category: RoleCategory,
    ) -> None:
        """Called after a role is removed. Default: ephemeral removed_message."""
        message = cls.removed_message.format(role=role.name, category=category.name)
        await respond_safe(interaction, message, ephemeral=True)

    @classmethod
    async def on_role_swap(
        cls,
        interaction: discord.Interaction,
        member: discord.Member,
        role_added: discord.Role,
        roles_removed: List[discord.Role],
        category: RoleCategory,
    ) -> None:
        """Called after an exclusive-mode swap. Default: ephemeral swap_message."""
        removed = ", ".join(f"**{r.name}**" for r in roles_removed)
        message = cls.swap_message.format(
            role=role_added.name, category=category.name, removed=removed
        )
        await respond_safe(interaction, message, ephemeral=True)

    @classmethod
    async def on_role_required_block(
        cls,
        interaction: discord.Interaction,
        member: discord.Member,
        role: discord.Role,
        category: RoleCategory,
    ) -> None:
        """Called when a required-category removal is rejected.

        Default: an ephemeral ``required_message``.
        """
        message = cls.required_message.format(role=role.name, category=category.name)
        await respond_safe(interaction, message, ephemeral=True)

    @classmethod
    async def on_role_error(
        cls,
        interaction: discord.Interaction,
        error: Union[Exception, str],
    ) -> None:
        """Called when role mutation fails. Default: ephemeral role_error_message.

        Receives either an ``Exception`` (any of ``DISCORD_CALL_ERRORS``:
        ``discord.Forbidden`` and the other ``HTTPException`` types,
        ``discord.RateLimited``, a transport error, or a timeout) or a string
        describing the failure. The default names an error that carries no
        text (a timeout) by its type.
        """
        if isinstance(error, BaseException) and not str(error):
            error = type(error).__name__
        message = cls.role_error_message.format(error=error)
        await respond_safe(interaction, message, ephemeral=True)


# // ========================================( V2 Roles )======================================== // #


class RolesLayoutView(_BaseRolesMixin, StatefulLayoutView):
    """V2 role self-assign panel with cardinality-aware category buttons.

    Declares categories via the class-level ``categories`` attribute.
    Each category renders as a Container with an accent color, the
    category title, an optional mode hint, and an ActionRow of toggle
    buttons. Every button is a ``DynamicPersistentButton`` subclass
    declared once at module import -- clicks route by template match,
    not by per-button instance tracking.

    Users who only need a session-scoped role panel (no restart
    survival) use this class directly. Users who want the panel to
    survive restarts use :class:`PersistentRolesLayoutView`.

    Example::

        class MyRoles(RolesLayoutView):
            categories = [
                RoleCategory(
                    name="Colors",
                    roles={"Red": 111, "Blue": 222},
                    exclusive=True,
                    color=discord.Color.red(),
                ),
            ]

        view = MyRoles(context=ctx)
        await view.send()

    The Roles guide page covers customization (hint strings, response
    messages, button emoji and style hooks).
    """

    owner_only = False
    exit_policy = "delete"
    state_scope = None

    def __init__(self, *args, **kwargs):
        if not self.categories:
            raise ValueError(
                f"{type(self).__name__} has no categories, so its panel would show a "
                f"heading with nothing to click.\n  Fix: list at least one RoleCategory "
                f"in the class body's categories."
            )
        super().__init__(*args, **kwargs)
        self._build_ui_sync()
        # Stamped here as well as in build_ui(), which an override may replace.
        self._heading_built_for = (self.title, self.subtitle)

    @_library_load
    async def on_load(self) -> None:
        """Rebuild before a render when ``title`` or ``subtitle`` was set on
        the instance after the panel was built, so the first message shows it."""
        if (self.title, self.subtitle) != self._heading_built_for:
            await await_maybe(self.build_ui())

    def build_ui(self) -> None:
        self.clear_items()

        if self.title:
            self.add_item(TextDisplay(f"## {self.title}"))
        if self.subtitle:
            self.add_item(TextDisplay(self.subtitle))
        self._heading_built_for = (self.title, self.subtitle)

        for category in self.categories:
            card = self.build_category_card(category)
            needed = count_components(card)
            if self.total_components + needed > MAX_MESSAGE_COMPONENTS:
                raise ValueError(
                    f"{type(self).__name__}: the {category.name!r} category does not fit in "
                    f"one message. Discord takes at most {MAX_MESSAGE_COMPONENTS} components, "
                    f"one for each card, text line, divider, button row, and button; the "
                    f"panel holds {self.total_components} before this category and its card "
                    f"needs {needed}.\n  Fix: move some categories to a second panel class, "
                    f"or leave out descriptions or set the class's hint_* attributes to None; "
                    f"each saves one component on every card that shows it."
                )
            self.add_item(card)

        # Restore the navigation back button if push() added one.
        self._restore_navigation_artifacts()


# // ========================================( Persistent Roles )======================================== // #


class PersistentRolesLayoutView(_PersistentMixin, RolesLayoutView):
    """Persistent V2 role panel that survives bot restarts.

    Compose ``_PersistentMixin`` with ``RolesLayoutView`` so the
    admin-posted panel gets ``timeout=None``, restart re-attachment,
    and ``persistence_key`` dedup -- without duplicating the rendering
    logic.

    Because role buttons are ``DynamicPersistentButton`` subclasses
    (registered globally at module import), the persistent re-attach
    path differs from other persistent views: clicks route by
    ``custom_id`` template match against the globally-registered
    button class, not through an instance tracked in
    ``_persistent_view_classes``. The view itself still re-attaches
    (for message edit / visual state), but button clicks do not
    require the view instance to be alive.

    Example::

        class ServerRoles(PersistentRolesLayoutView):
            categories = [...]
            title = "Server Roles"

        view = ServerRoles(
            context=ctx,
            persistence_key=f"roles:panel:{ctx.guild.id}",
        )
        await view.send()
    """

    owner_only = False
    exit_policy = "disable"

    async def on_restore(self, bot):
        """Re-render the message from the current ``categories`` on every restore.

        Treats the class's ``categories`` attribute as the source of
        truth across restart boundaries. Source-code edits to role IDs,
        category names, button labels, or icons propagate to the
        displayed message on the next bot start instead of remaining
        frozen at the values that were live when ``send()`` first ran.

        The restore always ships one edit per panel, changed or not: a freshly
        restored view has no render-hash baseline, so this first ``refresh()``
        never short-circuits.
        """
        self._build_ui_sync()
        await self.refresh()
