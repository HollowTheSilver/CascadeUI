# // ========================================( Modules )======================================== // #


import asyncio
import logging
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

import discord
from discord.ui import ActionRow, Container, Item, LayoutView, Section, Separator, TextDisplay
from discord.ui.view import BaseView
from discord.utils import MISSING

from ..components.base import StatefulButton, _default_emoji
from ..components.types import MAX_MESSAGE_COMPONENTS, EmojiInput
from ..utils.guards import _any_of, _as_frame_items, _is_blank
from ._common import _extras_source, _no_room
from .base import _StatefulMixin

logger = logging.getLogger(__name__)

_FEWER_ROWS = (
    "use fewer rows of buttons or selects (a row costs one component plus one per item in it)"
)

# // ========================================( Helpers )======================================== // #


def _trims_in(top: list, adding: Optional[Item] = None) -> list:
    """The ways to shrink a tree whose top-level items are ``top``, each one it has.

    Fewer rows is offered for a tree of more than one row, first when
    ``adding``, the item that did not fit, is a row itself (a grid).
    """
    nodes = []
    for node in top:
        nodes.append(node)
        nodes.extend(getattr(node, "walk_children", lambda: ())())
    groups = [top, *(n.children for n in nodes if isinstance(n, (Container, Section)))]
    fixes = []
    many_rows = sum(isinstance(n, ActionRow) for n in nodes) > 1
    if many_rows and isinstance(adding, ActionRow):
        fixes.append(_FEWER_ROWS)
        many_rows = False
    if any(
        isinstance(a, TextDisplay) and isinstance(b, TextDisplay)
        for group in groups
        for a, b in zip(group, group[1:])
    ):
        fixes.append("fold adjacent TextDisplays into one")
    if any(isinstance(n, Separator) for n in nodes):
        fixes.append("remove a divider")
    if any(isinstance(n, Section) for n in nodes):
        fixes.append("show a Section's text without its accessory")
    if any(
        isinstance(n, discord.ui.Button)
        and (n.custom_id or "").startswith("region_")
        and n.custom_id.endswith("_first")
        for n in nodes
    ):
        fixes.append(
            "compact the pager to prev / go-to / next with "
            "PaginatedRegion.control_buttons(view, compact=True)"
        )
    if many_rows:
        fixes.append(_FEWER_ROWS)
    return fixes


def count_components(item: Item) -> int:
    """Count *item* and everything under it, the way Discord counts.

    Matches discord.py's own accounting: the node itself plus every
    descendant, including a Section's accessory. Leaf items report 1.

    Pairs with :attr:`StatefulLayoutView.total_components` for a budget
    check before composing: what the view already holds, plus what this
    subtree would add, against
    :data:`~cascadeui.MAX_MESSAGE_COMPONENTS`. Those are the same two
    numbers the over-capacity message reports, so a caller's own check and
    the library's enforcement cannot disagree by transcription.

    Raises:
        TypeError: *item* is a view rather than a component. A view is not
            a node in its own tree, so counting one here reports a total
            one higher than Discord's -- the transcription error this
            pairing exists to remove. Read
            :attr:`StatefulLayoutView.total_components` instead.
    """
    if isinstance(item, BaseView):
        raise TypeError(
            f"count_components expects a component, got {type(item).__name__}, "
            f"which is a view.\n"
            f"  Fix: read view.total_components, which leaves out the view itself "
            f"as Discord does."
        )
    if not isinstance(item, Item):
        raise TypeError(
            f"count_components expects a component, got {type(item).__name__}.\n"
            f"  Fix: build the component first (card(...), TextDisplay(...)), and "
            f"count that."
        )
    walk = getattr(item, "walk_children", None)
    if walk is None:
        return 1
    return 1 + sum(1 for _ in walk())


def _fits_first(sizes: Iterable[int], beside: Tuple[int, int]) -> int:
    """The index of the first layout size that fits the message, or -1 when none does.

    ``sizes`` are candidate layouts in the order the pattern prefers them,
    read lazily so a caller can build each one only when it is asked for.
    ``beside`` is what the rest of the tree takes without and with the auto
    Back button. A layout that fits beside Back wins; failing that, the first
    that fits without it, since the Back button is left off a tree with no
    room for it (``_place_back_item``).
    """
    without_back, with_back = beside
    seen: list = []
    for index, size in enumerate(sizes):
        if size + with_back <= MAX_MESSAGE_COMPONENTS:
            return index
        seen.append(size)
    for index, size in enumerate(seen):
        if size + without_back <= MAX_MESSAGE_COMPONENTS:
            return index
    return -1


def _components_in(parts: Iterable[Any]) -> int:
    """What ``parts`` take, counting anything that is no component as one.

    A layout is sized before it is built, and the build's ``add_item`` is
    what refuses a part that is no component, naming its type.
    """
    return sum(count_components(part) if isinstance(part, Item) else 1 for part in parts)


def _room_beside(view, extras: Iterable[Item]) -> Tuple[int, int]:
    """What ``extras`` take, without and then with the auto Back button ``view`` places, for :func:`_fits_first`."""
    taken = sum(count_components(item) for item in extras)
    back = getattr(view, "_auto_back_item", None)
    if back is not None and view.auto_back_button:
        return taken, taken + count_components(back)
    return taken, taken


def count_characters(item: Item) -> int:
    """Sum the display text in *item* and everything under it.

    The character counterpart of :func:`count_components`, and it counts
    what discord.py counts: ``TextDisplay`` content, and nothing else.
    Text in a button label, a select placeholder, or an option label
    occupies the message without reaching this total, exactly as it does
    not reach :meth:`discord.ui.LayoutView.content_length`.

    Pairs with that method for a budget check before composing, the way
    :func:`count_components` pairs with
    :attr:`StatefulLayoutView.total_components`::

        if view.content_length() + count_characters(card) > MAX_MESSAGE_CHARACTERS:
            card = shorter_card()

    Measuring a subtree by adding it to a throwaway view instead borrows
    that view's component limit, so a subtree over the component budget
    fails a character measurement with an error about components.

    Raises:
        TypeError: *item* is a view rather than a component. Read
            ``view.content_length()`` for a view's own total.
    """
    if isinstance(item, BaseView):
        raise TypeError(
            f"count_characters expects a component, got {type(item).__name__}, "
            f"which is a view.\n"
            f"  Fix: call view.content_length(), discord.py's total for a view."
        )
    if not isinstance(item, Item):
        raise TypeError(
            f"count_characters expects a component, got {type(item).__name__}.\n"
            f"  Fix: build the component first (card(...), TextDisplay(...)), and "
            f"count that."
        )
    total = len(item.content) if isinstance(item, TextDisplay) else 0
    walk = getattr(item, "walk_children", None)
    if walk is None:
        return total
    return total + sum(len(child.content) for child in walk() if isinstance(child, TextDisplay))


# // ========================================( Classes )======================================== // #


class StatefulLayoutView(_StatefulMixin, LayoutView):
    """Base class for all stateful V2 UI views.

    V2 views define their content via V2 components (Container, Section,
    TextDisplay, etc.) added as children. There are no content/embed/embeds
    parameters -- the component tree IS the message content.

    Interactive components (buttons, selects) must be wrapped in an
    ``ActionRow`` before being added to the view.

    Ready-made views build on this one, each with its own controls:
    ``PaginatedLayoutView`` (a list in pages), ``MenuLayoutView``,
    ``TabLayoutView``, ``FormLayoutView``, ``WizardLayoutView``, and
    ``LeaderboardLayoutView``. ``PersistentLayoutView`` keeps a panel
    working after the bot restarts.
    """

    # Subclass config: before each send and edit, raise ValueError, naming the
    # node, on a tree Discord would reject with a 400 (the teardown freeze and
    # the Continue arming log instead). Turn off only when the validator lags
    # a discord.py or Discord change.
    validate_placement: bool = True

    # ``validate_placement`` is V2-only -- ``_BOOL_ATTRS`` extends the
    # mixin's tuple so the validator's class-time bool check fires for
    # ``StatefulLayoutView`` subclasses without touching the V1 surface.
    _BOOL_ATTRS = _StatefulMixin._BOOL_ATTRS + ("validate_placement",)

    async def send(
        self,
        *,
        file: Optional[discord.File] = None,
        files: Optional[Sequence[discord.File]] = None,
        allowed_mentions: Optional[discord.AllowedMentions] = None,
        ephemeral: bool = False,
    ):
        """Send this V2 view as a message.

        Unlike V1's ``send()``, there are no
        ``content``/``embed``/``embeds`` parameters -- V2 views carry
        their display content as children (Container, TextDisplay,
        Section, etc.).

        A cancel landing once Discord has accepted the message cuts the step
        it lands in; the steps after it, such as registering the view, still
        run for at most five seconds, and the cancel is raised after them.
        See ``_StatefulMixin._send_pipeline`` for the full
        exception contract and rollback semantics.

        Args:
            file: Single attachment uploaded with the message. Pair with
                ``"attachment://<filename>"`` references inside
                ``gallery()``, ``image_section()``, or
                ``file_attachment()`` to render local files inline.
                Mutually exclusive with ``files``.
            files: Sequence of attachments uploaded with the message.
                Mutually exclusive with ``file``. discord.py raises
                ``TypeError`` when both are supplied.
            allowed_mentions: Mention rules for this message. Overrides
                the ``allowed_mentions`` class attribute; when both are
                ``None`` the bot's client-level rules apply.
            ephemeral: Whether the message should be ephemeral
                (interaction-context only). From a command invoked by
                prefix, discord.py posts the panel publicly, and the view
                is a public panel.

        Returns:
            The sent ``discord.Message`` on success, or ``None`` when a
            policy gate blocked the send and the library handled the
            user response internally.
        """
        send_kwargs: Dict[str, Any] = {"view": self}
        if file is not None:
            send_kwargs["file"] = file
        if files is not None:
            send_kwargs["files"] = files
        mentions = self._resolve_allowed_mentions(allowed_mentions)
        if mentions is not None:
            send_kwargs["allowed_mentions"] = mentions
        return await self._send_pipeline(send_kwargs, ephemeral=ephemeral)

    @property
    def total_components(self) -> int:
        """How many components this view currently holds, counted recursively.

        The number Discord counts and discord.py enforces against: every
        Container, Section, ActionRow, button, select, and text node, a
        Section's accessory included, and never the view itself.

        Read it with :data:`~cascadeui.MAX_MESSAGE_COMPONENTS` and
        :func:`count_components` for a budget check before adding a
        subtree::

            if view.total_components + count_components(card) > MAX_MESSAGE_COMPONENTS:
                card = trimmed_card()

        A tree can never exist over the cap, since ``add_item`` refuses the
        node that would cross it, so this reports a live count rather than
        a violation to discover later.
        """
        return getattr(self, "_total_children", 0) or 0

    def add_item(self, item: Item):
        """Add a top-level child, with a friendlier 40-component message.

        Discord caps a V2 message at 40 components, counted recursively,
        and discord.py raises a terse ``ValueError`` from ``add_item`` the
        moment the tree would cross it, before the send and before the
        placement validator runs. This override re-raises with the running
        count and a directed fix. It is the aggregate-size sibling of
        ``validate_placement``'s per-node checks, with the same error shape
        (count plus a one-line fix) at the construction seam instead of the
        pre-flight seam: discord.py owns the enforcement, the library owns
        the message.
        """
        try:
            return super().add_item(item)
        except ValueError as exc:
            if "maximum number of children exceeded" not in str(exc):
                raise
            raise _no_room(self._over_capacity_message(item), item) from exc

    def _over_capacity_message(self, item: Item) -> str:
        """Explain a 40-component rejection in terms of the two counts.

        Reporting only the view's own count reads as a contradiction when
        the overflow arrives as one oversized subtree: an empty view
        genuinely holds zero components. The size of what is being added is
        the number that explains the rejection.
        """
        held = self.total_components
        incoming = count_components(item)
        fixes = [*self._capacity_fixes(item), "split the content across more than one message"]
        fix = _any_of(fixes)
        return (
            f"Invalid V2 layout: this LayoutView would exceed Discord's "
            f"{MAX_MESSAGE_COMPONENTS}-component limit for a single message. It holds {held} "
            f"component(s) and {type(item).__name__} adds {incoming} more "
            f"({held + incoming} > {MAX_MESSAGE_COMPONENTS}), counted recursively across every "
            f"Container, Section, ActionRow, button, and text node "
            f"(a Section's accessory counts too).\n"
            f"  Fix: {fix}."
        )

    def _extras_no_room_message(self, item: Item, beside: str, held: int, extras, fix: str) -> str:
        """Name ``build_extra_items()`` when its items pass 40 components beside the pattern's own."""
        if extras is None:
            # The hook stopped at the item that did not fit, so its whole share is unknown.
            added = self.total_components - held + count_components(item)
            need = f"at least {added}"
        else:
            need = str(sum(count_components(item) for item in extras))
        return (
            f"{type(self).__name__} has no room beside {beside} ({held} of Discord's "
            f"{MAX_MESSAGE_COMPONENTS} components) for the items from "
            f"{_extras_source(extras)}, which need {need} more.\n"
            f"  Fix: move items out of build_extra_items(), or {fix}."
        )

    def _capacity_fixes(self, item: Item) -> list:
        """The trims this tree and ``item`` offer, so the message names none it lacks."""
        return _trims_in([*self.children, item], adding=item)

    def _install_continue_button(self, button: StatefulButton) -> None:
        """V2 wraps the Continue button in an ActionRow before adding it."""
        self.add_item(ActionRow(button))

    # // ==================( V2 Layout Helpers )================== // #

    def _add_back_button(self):
        """Add a back button wrapped in an ActionRow for V2 layout views."""
        action_row = ActionRow(self.make_back_button(custom_id=f"nav_back_{self.id[:8]}"))
        # Stash the row so paginated / tabbed / wizard rebuild paths that
        # call ``clear_items()`` can restore the navigation back button
        # after recomposing their own component tree.
        self._auto_back_item = action_row
        self._place_back_item(action_row)

    def make_nav_row(
        self,
        *,
        back: Optional[bool] = True,
        exit: bool = True,
        back_label: str = "Back",
        exit_label: str = "Exit",
        back_style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        back_emoji: EmojiInput = "◀",
        exit_style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        exit_emoji: EmojiInput = MISSING,
        delete_message: Optional[bool] = None,
        back_custom_id: Optional[str] = None,
        exit_custom_id: Optional[str] = None,
    ) -> ActionRow:
        """Return an ``ActionRow`` combining a Back and/or an Exit button.

        Builds the common pushed-sub-view footer (a Back button that pops
        the navigation stack next to an Exit button) in one call. Both
        buttons are on by default; set ``back=False`` or ``exit=False`` to
        drop either. ``back=None`` adds Back only when there is a screen to go
        back to, for a view both pushed and opened by its own command. Build
        that row in ``build_ui()``: a pushed view has no stack yet in its
        ``__init__``. With :meth:`on_load` defined, Back re-reads the restored
        parent's data automatically, so no rebuild callback is needed.

        ``back_label`` / ``back_style`` / ``back_emoji`` (and the ``exit_``
        equivalents) customize each button -- a relabeled Back such as
        ``make_nav_row(back_label="Leagues", back_emoji="\U0001f3e0")`` needs
        no manual composition. ``delete_message`` defaults to ``None``, which
        defers the Exit button to the view's ``exit_policy``. For persistent
        subclasses, pass ``back_custom_id`` / ``exit_custom_id`` so the
        buttons survive a restart.
        """
        if back is None:
            if not exit:
                raise ValueError(
                    "make_nav_row(back=None, exit=False) has no button on a screen with "
                    "nothing to go back to, and Discord refuses an empty row.\n"
                    "  Fix: when self.nav_depth is above 0, add make_nav_row(exit=False)."
                )
            back = bool(self.nav_depth)
        if not back and not exit:
            raise ValueError("make_nav_row() requires at least one of back= or exit=.")
        buttons = []
        if back:
            buttons.append(
                self.make_back_button(
                    label=back_label,
                    style=back_style,
                    emoji=back_emoji,
                    custom_id=back_custom_id,
                )
            )
        if exit:
            buttons.append(
                self.make_exit_button(
                    label=exit_label,
                    style=exit_style,
                    emoji=_default_emoji(exit_emoji, "❌", exit_style),
                    delete_message=delete_message,
                    custom_id=exit_custom_id,
                )
            )
        return ActionRow(*buttons)

    def add_exit_button(
        self,
        label="Exit",
        style=discord.ButtonStyle.secondary,
        emoji=MISSING,
        delete_message=None,
        custom_id=None,
    ):
        """Add a button that exits this view, wrapped in an ActionRow.

        Thin wrapper over :meth:`make_exit_button` that attaches the
        result inside an ``ActionRow``. ``delete_message=None`` (the
        default) defers to the view's ``exit_policy``. For
        ``PersistentLayoutView`` subclasses, pass a ``custom_id``.

        Takes no ``row``: V2 lays out by tree position, not row index, so
        a V1-style ``row=`` argument raises here rather than being
        accepted and ignored.
        """
        emoji = _default_emoji(emoji, "\u274c", style)
        button = self.make_exit_button(
            label=label,
            style=style,
            emoji=emoji,
            delete_message=delete_message,
            custom_id=custom_id,
        )
        self.add_item(ActionRow(button))
        return button

    def clear_row(self, row: int):
        """No-op for V2 layout views.

        V2 views use a tree structure (Container > ActionRow > Button) rather
        than the flat row-based layout of V1. Use ``clear_items()`` or remove
        specific children instead.
        """
        pass


# How long a card with no controls and no timeout stays registered after its
# last edit: the 15 minutes Discord lets a private one be edited.
_CARD_KEPT_SECONDS = 900.0


class DisplayLayoutView(StatefulLayoutView):
    """No-subclass V2 view that shows what it is given.

    Use when the goal is to ``send()`` a V2 card (typically as an ephemeral
    response) without authoring a full ``StatefulLayoutView`` subclass.
    ``container`` is a component, text (shown in a card), or a list of them.
    Buttons inside work as on any view. Assign :attr:`container` and call
    ``redraw()`` to show something else.

    One default differs from ``StatefulLayoutView``: ``owner_only`` is
    ``False``, since a display card is usually public.

    A card with no controls needs no cleanup: it closes at its
    ``timeout`` with no edit, so it stays on screen as it is. With
    ``timeout=None`` it closes 15 minutes after its last edit, since nothing
    else would let it go before the bot restarts, and a private one never
    gives its place to a Continue button.

    Example:
        body = card(
            TextDisplay("## Stats"),
            key_value({"Games": "5", "Wins": "3"}),
        )
        await DisplayLayoutView(context=context, container=body).send(ephemeral=True)
    """

    owner_only = False

    @classmethod
    def _validate_class_attributes(cls) -> None:
        super()._validate_class_attributes()
        # Set in a class body, the name hides the property that holds the card.
        own = cls._declarations().get("container")
        if own is not None and not isinstance(own, property):
            raise TypeError(
                f"{cls.__name__}.container is set in the class body, where a DisplayLayoutView "
                f"keeps the card it shows.\n"
                f"  Fix: pass the card when the view is built, as container=..., or give an "
                f"attribute of your own another name."
            )

    def __init__(self, *args, container: Union[Item, str, Iterable[Union[Item, str]]], **kwargs):
        super().__init__(*args, **kwargs)
        self.container = container
        self._build_ui_sync()

    @property
    def container(self) -> Union[Item, List[Item]]:
        """What the card shows: the component it was given, or the list of them.

        Text reads back as the card it is shown in. Assigning takes what the
        constructor takes, and the next ``redraw()`` shows it, as it shows a
        change made to the component or the list itself.
        """
        return self._cascadeui_container

    @container.setter
    def container(self, value: Union[Item, str, Iterable[Union[Item, str]]]) -> None:
        from ..components.patterns.v2 import card

        name = type(self).__name__
        if isinstance(value, str) and not _is_blank(value):
            items = [card(value)]
        else:
            items = _as_frame_items(value, name, "container", takes=f"{name}(container=) takes")
        if not items:
            raise ValueError(
                f"{name}(container=) got nothing to show ({value!r}).\n"
                f"  Fix: pass card(...), text, or a list of components."
            )
        # One component reads back as itself, so a subclass that keeps its card
        # under this name can go on adding to it.
        self._cascadeui_container = shown = items[0] if isinstance(value, (Item, str)) else items
        # A pop() back to the card builds it again from its keywords, which
        # hold what it shows now (and a generator would be spent).
        if "_init_kwargs" in self.__dict__:
            self._init_kwargs["container"] = shown

    def build_ui(self) -> None:
        self.clear_items()
        shown = self._cascadeui_container
        for item in shown if isinstance(shown, list) else [shown]:
            self.add_item(item)

    def _nothing_to_continue(self) -> bool:
        # A subclass drawing its own tree may still change it from the store.
        return type(self).build_ui is DisplayLayoutView.build_ui and not self.is_dispatchable()

    def _note_landed(self) -> None:
        super()._note_landed()
        # A subclass is the developer's own view, and a card attached to
        # another view closes with it: both keep the timeout they declare.
        if (
            self._idle_timer is None
            and not self.timeout
            and not self.is_finished()
            and type(self) is DisplayLayoutView
            and self._nothing_to_continue()
        ):
            self._idle_timer = asyncio.get_running_loop().call_later(
                _CARD_KEPT_SECONDS, self._let_go
            )

    def _let_go(self) -> None:
        """Close a card with no controls and no timeout, ``_CARD_KEPT_SECONDS`` after its last edit."""
        self._idle_timer = None
        if self.is_finished() or self.timeout or self.parent is not None:
            return
        if not self._nothing_to_continue():
            return
        left = self._last_landed + _CARD_KEPT_SECONDS - time.monotonic()
        if left > 0:
            self._idle_timer = asyncio.get_running_loop().call_later(left, self._let_go)
            return
        self._dispatch_timeout()
