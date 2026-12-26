# // ========================================( Modules )======================================== // #


from contextvars import ContextVar
from typing import Optional, Sequence

import discord
from discord import Embed
from discord.ui import Item, View

from ..utils.guards import _refuse_misspelled_keys
from ..utils.hooks import await_maybe
from ..utils.tasks import _destroyed, _reset_var
from ._common import _extras_source, _no_room
from ._sending import _fill_send_fields
from .base import _StatefulMixin

# discord.py's three messages for a V1 item no row has room for: placed
# automatically, placed on the row it names, and the 26th component.
_NO_ROOM_MARKERS = (
    "could not find open space",
    "would not fit at row",
    "maximum number of children exceeded",
)

# Whether this task's send() was given mention rules. The send resolves the
# view's own rules into its keywords before build_ui() runs, so the keywords
# cannot tell a caller's rules, which win, from the default the dict's beat.
_SEND_GIVEN_RULES: ContextVar[bool] = ContextVar("_SEND_GIVEN_RULES", default=False)

# // ========================================( Classes )======================================== // #


class StatefulView(_StatefulMixin, View):
    """Base class for all stateful V1 UI views.

    Ready-made views build on this one, each with its own controls:
    ``PaginatedView`` (a list in pages), ``MenuView``, ``TabView``,
    ``FormView``, and ``WizardView``. ``PersistentView`` keeps a panel
    working after the bot restarts.
    """

    def add_item(self, item: Item):
        """Add a child, naming the view and its rows when none has room.

        discord.py lays a V1 view out in five rows of width 5 and raises a
        terse ``ValueError`` from ``add_item`` when an item does not fit. This
        override re-raises it naming the view, the item, and what each row
        holds, so a full row from a pattern's own controls is visible.
        """
        try:
            return super().add_item(item)
        except ValueError as exc:
            if not any(marker in str(exc) for marker in _NO_ROOM_MARKERS):
                raise
            raise _no_room(self._no_room_message(item), item) from exc

    def _no_room_message(self, item: Item) -> str:
        """Explain a full-row rejection by the width each row uses."""
        return (
            f"Invalid V1 layout: {type(self).__name__} has no room for {self._no_room_detail(item)}"
            f"\n  Fix: give it a row with room (row=...), use fewer components, or use a "
            f"V2 layout view, which has no row limit."
        )

    def _no_room_detail(self, item: Item, weights: Optional[list] = None) -> str:
        """The item, the row it asked for, and what each row holds (``weights``, else the view's)."""
        if weights is None:
            weights = getattr(getattr(self, "_View__weights", None), "weights", None)
        rows = (
            ", ".join(f"row {index}: {used}/5" for index, used in enumerate(weights))
            if weights is not None
            else "row use unavailable"
        )
        name = getattr(item, "label", None) or getattr(item, "placeholder", None)
        described = f"{type(item).__name__} {name!r}" if name else type(item).__name__
        where = f"row {item.row}" if item.row is not None else "any row"
        return (
            f"{described} (width {item.width}) on {where}. A V1 message holds five rows, "
            f"each of width 5 ({rows})."
        )

    def _extras_no_room_message(
        self, item: Item, beside: str, held, extras, fix: str, weights: Optional[list] = None
    ) -> str:
        """Name ``build_extra_items()`` when its items find no row beside the pattern's own."""
        return (
            f"{type(self).__name__} has no room beside {beside} for the items from "
            f"{_extras_source(extras)}: {self._no_room_detail(item, weights)}\n"
            f"  Fix: move items out of build_extra_items(), give them a row with room "
            f"(row=...), or use a V2 layout view, which has no row limit."
        )

    async def send(
        self,
        content: Optional[str] = None,
        *,
        embed: Optional[Embed] = None,
        embeds: Optional[Sequence[Embed]] = None,
        file: Optional[discord.File] = None,
        files: Optional[Sequence[discord.File]] = None,
        allowed_mentions: Optional[discord.AllowedMentions] = None,
        ephemeral: bool = False,
    ):
        """Send this view as a message using the stored context or interaction.

        This is the preferred way to display a ``StatefulView``. It
        handles state registration, participant claiming, message
        re-fetching, and Discord-side delivery automatically.

        Args:
            content: Text content for the message.
            embed: A single embed to include.
            embeds: A list of embeds to include.
            file: Single attachment uploaded with the message. Mutually
                exclusive with ``files``.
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

        The dict ``build_ui()`` returns supplies the content and embeds the
        call leaves out, as it does for every redraw: ``send(content="Hi")``
        posts the text above the view's own embed.

        A cancel landing once Discord has accepted the message cuts the step
        it lands in; the steps after it, such as registering the view, still
        run for at most five seconds, and the cancel is raised after them.

        See ``_StatefulMixin._send_pipeline`` for the full exception
        contract and rollback semantics.
        """
        send_kwargs = {"view": self}
        if content is not None:
            send_kwargs["content"] = content
        if embed is not None:
            send_kwargs["embed"] = embed
        if embeds is not None:
            send_kwargs["embeds"] = embeds
        if file is not None:
            send_kwargs["file"] = file
        if files is not None:
            send_kwargs["files"] = files
        mentions = self._resolve_allowed_mentions(allowed_mentions)
        if mentions is not None:
            send_kwargs["allowed_mentions"] = mentions

        token = _SEND_GIVEN_RULES.set(allowed_mentions is not None)
        try:
            return await self._send_pipeline(send_kwargs, ephemeral=ephemeral)
        finally:
            if _destroyed():
                raise
            _reset_var(_SEND_GIVEN_RULES, token)

    async def _preload_send_content(self, send_kwargs: dict) -> None:
        """Send the content ``build_ui()`` returns, in the fields the caller leaves out.

        A V1 view keeps its embed in the dict ``build_ui()`` returns, which the
        default ``on_state_changed()`` passes to every redraw, so the first
        message takes it too: sent without it, the panel would show its
        controls over an empty body. Sent with none of ``content``, ``embed``,
        and ``embeds``, a view whose ``build_ui()`` gives no content, or that has
        none, sends the dict its ``nav_rebuild`` returns, the content ``pop()``
        restores it with; a send given some of them asks ``build_ui()`` alone,
        since a ``nav_rebuild`` written for ``pop()`` may read the posted
        message. The dict's ``content``, ``embed``, and ``embeds`` are used,
        and its ``allowed_mentions`` with the content they were written for;
        files go through ``send(files=...)`` or ``get_files()``. What the caller
        passes to ``send()`` wins where the two meet: its ``content`` over the
        dict's, its ``embed`` or ``embeds`` over the dict's embeds, its
        ``allowed_mentions`` over the dict's. With all of them passed, neither
        hook runs.

        A key a letter or two off one the edits take (``"contnet"``) raises in
        either dict, and ``build_ui()``'s raises for any key ``refresh()``
        refuses, since every redraw sends that dict: dropped here, it would
        post the message without it and raise only at the first redraw.
        """
        given = send_kwargs.keys()
        if "content" in given and {"embed", "embeds"} & given:
            return
        hooks = [("build_ui", ())]
        if not {"content", "embed", "embeds"} & given:
            hooks.append(("nav_rebuild", (self,)))
        for name, call in hooks:
            hook = getattr(self, name, None)
            if hook is None:
                continue
            result = await await_maybe(hook(*call))
            if isinstance(result, dict):
                self._check_content_dict(name, result)
                content = {k: v for k, v in result.items() if k in ("content", "embed", "embeds")}
                if content:
                    added = _fill_send_fields(send_kwargs, content)
                    rules = result.get("allowed_mentions")
                    if "content" in added and rules is not None and not _SEND_GIVEN_RULES.get():
                        send_kwargs["allowed_mentions"] = rules
                    return

    def _check_content_dict(self, hook: str, result: dict) -> None:
        """Refuse a key in ``hook``'s dict that the view's edits would refuse."""
        owner = f"{type(self).__name__}.{hook}()"
        _refuse_misspelled_keys(f"{owner}'s dict", result, self._PORTABLE_EDIT_KWARGS)
        if hook != "build_ui":
            # pop() edits with nav_rebuild's dict in one request where it can,
            # and that endpoint takes keys refresh() does not.
            return
        stray = [key for key in result if key not in self._PORTABLE_EDIT_KWARGS]
        if stray:
            raise TypeError(
                f"{owner} returned {', '.join(map(repr, stray))}, which refresh() cannot send, "
                f"and every redraw sends this dict to refresh(). It takes "
                f"{', '.join(sorted(self._PORTABLE_EDIT_KWARGS))}.\n"
                f"  Fix: drop the key; files go through send(files=...) or get_files()."
            )
