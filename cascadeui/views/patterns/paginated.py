# // ========================================( Modules )======================================== // #


import contextlib
import inspect
import logging
from collections import OrderedDict
from collections.abc import Iterator
from typing import Any, Callable, ClassVar, Iterable, List, Mapping, Optional, Tuple

import discord
from discord import Interaction
from discord.ui import ActionRow, Button, Container, TextDisplay

from ...components.base import StatefulButton, _arrow_label, _describe_callback
from ...components.patterns.v2 import _built_join, _join_plan, card, divider
from ...components.types import MAX_MESSAGE_COMPONENTS, EmojiInput
from ...utils.deprecation import renamed_from
from ...utils.guards import (
    _ACTION_ROW_MAX_ITEMS,
    _MESSAGE_CONTENT_MAX_CHARS,
    _MESSAGE_MAX_EMBEDS,
    _TEXTDISPLAY_MAX_CHARS,
    _called_too_soon,
    _is_blank,
    _refuse_misspelled_keys,
    _require_callable,
    _require_int,
)
from ...utils.hooks import await_maybe, can_accept_positional, is_async_callable
from ...utils.identity import _added, _holds
from .._common import _extras_source, _no_room, _no_room_item, _rewind_and_raise
from .._sending import _fill_send_fields
from ..base import RenderOutcome, _library_load, _StatefulMixin
from ..layout import (
    StatefulLayoutView,
    _components_in,
    _fits_first,
    _room_beside,
    count_components,
)
from ..view import StatefulView

logger = logging.getLogger(__name__)

# // ========================================( Shared Mixin )======================================== // #


def _pageable(method: str, items: Any) -> Any:
    """Return ``items`` in a form chunking can read more than once.

    A sequence (list, tuple, range, string) passes as it is; any other
    iterable, a generator for one, is read into a list, since a second read
    would yield nothing. A mapping is refused, since reading it as an
    iterable would page its keys.
    """
    if isinstance(items, Mapping):
        raise TypeError(
            f"{method}: items must be a sequence, got {type(items).__name__}"
            "\n  Fix: pass list(items.values()) or list(items.items())."
        )
    if hasattr(items, "__len__") and hasattr(items, "__getitem__"):
        return items
    try:
        return list(items)
    except TypeError:
        raise TypeError(
            f"{method}: items must be a sequence or an iterable of them, got "
            f"{type(items).__name__}"
        ) from None


def _page_list(owner: str, pages: Any) -> Any:
    """Return the ``pages=`` the view indexes, ``[]`` for ``None``.

    Read as it is, since the constructor's captured kwargs hold the same
    object and rebuild the view from it: a generator read here would rebuild
    empty. A str would index one character per page, and a mapping by key.
    """
    if pages is None:
        return []
    if isinstance(pages, (str, bytes, Mapping)) or not (
        hasattr(pages, "__len__") and hasattr(pages, "__getitem__")
    ):
        raise TypeError(
            f"{owner}: pages must be a list of pages, got {type(pages).__name__}: {pages!r:.60}"
            "\n  Fix: pass a list, one entry per page ([text] for a single page of text)."
        )
    return pages


def _paging_source(kwargs: dict) -> Tuple[Any, Any, Any, Any, int]:
    """Take the keywords ``from_data()`` and ``from_cursor()`` pass out of a constructor's kwargs.

    Returns ``(per_page, formatter, fetch_fn, total, cache_size)``. They come back on a rebuild
    from the captured kwargs, and stay out of the public signature.
    """
    return (
        kwargs.pop("_per_page", None),
        kwargs.pop("_formatter", None),
        kwargs.pop("_fetch_fn", None),
        kwargs.pop("_cursor_total", None),
        kwargs.pop("_cache_size", 10),
    )


def _check_page_callable(owner: str, index: int, page: Any) -> None:
    """Refuse a page callable the render cannot call, naming its place in ``pages``.

    A V2 page given as a callable is called with no arguments each time its
    page is drawn, synchronously, so a wrong one would raise from inside the
    library on the page turn that reached it, naming neither the page nor
    ``pages=``. An async one would return a coroutine where the page's items
    go (``expected Item not coroutine``).
    """
    if is_async_callable(page):
        raise TypeError(
            f"{owner}: pages[{index}] {_describe_callback(page)} is async, and a page "
            f"is drawn synchronously.\n"
            f"  Fix: load async data with from_cursor() or in on_load(), and draw "
            f"the page from what it loaded."
        )
    if can_accept_positional(page, 0) is False:
        raise TypeError(
            f"{owner}: pages[{index}] {_describe_callback(page)} cannot be called "
            f"with no arguments.\n"
            f"  Fix: the page is drawn by calling it with no arguments; bind what "
            f"it reads (functools.partial, or a closure)."
        )


# Shown where a paginator has no pages: a card on V2, the message text on V1.
_NO_PAGES = "No pages."

# The second fix a refusal names when a page and build_extra_items() pass 40 components.
_LESS_PER_PAGE = "put less on each page"

# The settings that can leave a page no room: more page buttons, or an Exit
# beside them. nav_inside_container and nav_divider cannot, since a page that
# cannot join its buttons in one card is drawn beside them, which takes fewer.
_PAGE_ROOM_SETTINGS = frozenset({"jump_threshold", "auto_exit_button"})

# What PaginatedView._build_navigation_buttons() binds on the view.
_V1_NAV_BUILT = (
    "_nav_buttons",
    "_nav_built_for",
    "_show_jump",
    "_first_btn",
    "_prev_btn",
    "_indicator_btn",
    "_next_btn",
    "_last_btn",
)


async def _format_page(owner: str, formatter: Callable, chunk: Any, index: int, theme: Any) -> Any:
    """Run ``formatter`` over one page's items, refusing a page it leaves empty.

    The formatter runs inside ``theme`` (the view's, or ``None`` before a view
    whose ``get_theme()`` is overridden exists), as builders elsewhere do, so
    ``divider()`` and ``get_current_theme()`` read it.

    ``None`` marks a page not loaded yet, so a page the formatter returned as
    ``None`` would show nothing, or "Loading..." on V2, with nothing to replace it.

    No view is rendering: the page is kept and shown as built, so a composite
    in it is the same one on every render.
    """
    from ...theming.context import theme_context

    with theme_context(theme, view=None):
        page = await await_maybe(formatter(chunk))
    if page is None:
        raise TypeError(
            f"{owner}: the formatter returned None for page {index + 1}.\n"
            f"  Fix: return the page from the formatter."
        )
    return page


def _check_page_text(where: str, text: str, cap: int, place: str, fix: str) -> None:
    """Refuse a page's text past the cap Discord sets for ``place``, naming the page.

    discord.py sends any length, and Discord's 400 comes on the click that
    turns to the page, naming no page.
    """
    if len(text) > cap:
        raise ValueError(
            f"{where} is {len(text)} characters; Discord shows at most {cap} in "
            f"{place}.\n  Fix: {fix}"
        )


def _check_v1_page_content(where: str, content: str) -> None:
    """Refuse a V1 page's text past the cap on a message's content."""
    _check_page_text(
        where,
        content,
        _MESSAGE_CONTENT_MAX_CHARS,
        "a message's content",
        "split the text across pages, or put it in an embed's description.",
    )


def _check_v2_page_text(where: str, text: str) -> None:
    """Refuse a V2 page's text past the cap on one text display."""
    _check_page_text(
        where,
        text,
        _TEXTDISPLAY_MAX_CHARS,
        "one text display",
        "split the text across pages, or into several TextDisplay items.",
    )


def _page_items(owner: str, index: int, page: Any, *, built: bool = False) -> list:
    """The components one V2 page shows.

    Text is a ``card()``, with the theme's accent, and a component stands
    alone; a list or tuple holds
    components, text among them shown as a ``TextDisplay``, as the other V2
    builders take it. ``built`` marks what a page callable returned, which may
    also be any other iterable, since the callable builds it again each time
    the page is drawn. A generator given as the page itself is refused: it
    would show nothing the second time.
    """
    where = f"{owner}: pages[{index}]" + (" returned" if built else " is")
    text = f"{owner}: " + (f"the text pages[{index}] returned" if built else f"pages[{index}]")
    if isinstance(page, str):
        if _is_blank(page):
            # Blank text shows nothing, as None would; refused here so the
            # message names the page rather than card(), which the caller never wrote.
            raise ValueError(
                f"{where} empty text.\n  Fix: give the page its text, or leave it out."
            )
        _check_v2_page_text(text, page)
        return [card(page)]
    if isinstance(page, discord.ui.Item):
        return [page]
    if page is None:
        raise TypeError(f"{where} None.\n  Fix: return the page's components.")
    if isinstance(page, (list, tuple)) or (
        built and isinstance(page, Iterable) and not isinstance(page, (bytes, Mapping))
    ):
        items = []
        for position, item in enumerate(page):
            if isinstance(item, str):
                _check_v2_page_text(f"{text}[{position}]", item)
                item = TextDisplay(item)
            items.append(item)
        for item in items:
            if not isinstance(item, discord.ui.Item):
                raise TypeError(
                    f"{where} a list holding {type(item).__name__}: {item!r:.60}; a page's "
                    f"list holds components and text.\n"
                    f"  Fix: build the item with card(...) or another builder."
                )
        return items
    if isinstance(page, Iterator):
        raise TypeError(
            f"{where} a {type(page).__name__}, which can be read once, and a page is "
            f"read each time it is shown.\n  Fix: pass a list, or a callable that builds "
            f"the page."
        )
    fix = (
        "a dict page is a PaginatedView (V1) page; give this one components"
        if isinstance(page, Mapping)
        else "return card(...) or a list of components"
    )
    shown = f"{type(page).__name__}: {page!r:.60}"
    fix_line = _called_too_soon(page) or f"\n  Fix: {fix}."
    raise TypeError(
        f"{where} {shown}; a V2 page is text, a component, a list of them, or a callable "
        f"that returns one.{fix_line}"
    )


class _BasePaginatedMixin:
    """Version-agnostic paginated logic shared by ``PaginatedView`` and
    ``PaginatedLayoutView``.

    Holds the customization triples, the ``on_page_changed`` hook, label
    resolvers, callback factories, the goto modal, and the ``from_data``
    / ``refresh_data`` / ``on_state_changed`` surface. V1 and V2 subclasses
    supply only the button construction and content rendering paths that
    genuinely differ between component systems.

    Internal. Not exported. The public hierarchy
    (``PaginatedView`` / ``PaginatedLayoutView``) is unchanged.
    """

    _SYNC_HOOKS: ClassVar[tuple] = ("build_extra_items",)

    # Minimum page count at which first/last and go-to-page buttons appear;
    # None never shows them.
    jump_threshold: Optional[int] = 5
    _POSITIVE_INT_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._POSITIVE_INT_ATTRS,
        "jump_threshold",
    )

    # // ----( Customization triples - nav buttons )---- // #

    first_button_label: ClassVar[Optional[str]] = "\u23ee"
    first_button_emoji: ClassVar[EmojiInput] = None
    first_button_style: ClassVar[discord.ButtonStyle] = discord.ButtonStyle.secondary

    prev_button_label: ClassVar[Optional[str]] = "\u25c0"
    prev_button_emoji: ClassVar[EmojiInput] = None
    prev_button_style: ClassVar[discord.ButtonStyle] = discord.ButtonStyle.secondary

    indicator_button_label: ClassVar[Optional[str]] = None  # a literal, frozen every page
    indicator_button_format: ClassVar[Optional[str]] = None  # a template, e.g. "{page}/{total}"
    indicator_button_emoji: ClassVar[EmojiInput] = None
    indicator_button_style: ClassVar[discord.ButtonStyle] = discord.ButtonStyle.primary

    next_button_label: ClassVar[Optional[str]] = "\u25b6"
    next_button_emoji: ClassVar[EmojiInput] = None
    next_button_style: ClassVar[discord.ButtonStyle] = discord.ButtonStyle.secondary

    last_button_label: ClassVar[Optional[str]] = "\u23ed"
    last_button_emoji: ClassVar[EmojiInput] = None
    last_button_style: ClassVar[discord.ButtonStyle] = discord.ButtonStyle.secondary

    _BUTTON_STYLE_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._BUTTON_STYLE_ATTRS,
        "first_button_style",
        "prev_button_style",
        "indicator_button_style",
        "next_button_style",
        "last_button_style",
    )
    _STR_OR_NONE_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._STR_OR_NONE_ATTRS,
        "first_button_label",
        "prev_button_label",
        "indicator_button_label",
        "next_button_label",
        "last_button_label",
    )
    # One-based to match the rendered defaults and the go-to modal's
    # "Page number (1-N)" prompt. on_page_changed is zero-based, which is
    # why the display placeholders are named rather than positional.
    _FORMAT_ATTRS: ClassVar[dict] = {
        **_StatefulMixin._FORMAT_ATTRS,
        "indicator_button_format": {"page": 1, "total": 1},
    }
    _EMOJI_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._EMOJI_ATTRS,
        "first_button_emoji",
        "prev_button_emoji",
        "indicator_button_emoji",
        "next_button_emoji",
        "last_button_emoji",
    )

    # Adds the library's Exit button, kept through every re-render.
    auto_exit_button: ClassVar[bool] = False

    # What the nav buttons are built from besides the page count. A change,
    # including an instance override, rebuilds them at the next render.
    _NAV_BUILD_ATTRS: ClassVar[tuple] = (
        "jump_threshold",
        "first_button_label",
        "first_button_emoji",
        "first_button_style",
        "prev_button_label",
        "prev_button_emoji",
        "prev_button_style",
        "indicator_button_label",
        "indicator_button_format",
        "indicator_button_emoji",
        "indicator_button_style",
        "next_button_label",
        "next_button_emoji",
        "next_button_style",
        "last_button_label",
        "last_button_emoji",
        "last_button_style",
    )

    _BOOL_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._BOOL_ATTRS,
        "nav_inside_container",
        "nav_divider",
        "auto_exit_button",
    )
    _HOOK_CALLS: ClassVar[dict] = {"on_page_changed": "page"}

    # // ----( Override hook )---- // #

    async def on_page_changed(self, page: int) -> None:
        """Called after ``self.current_page`` updates, before the refresh.

        ``page`` is the zero-based index of the new current page. Default
        is a no-op. Override for analytics or async prefetch that should
        run on every page turn. It cannot stop the turn: one that raises is
        logged and the page still changes. A jump to the page already shown
        (``set_page()`` with the current index, or a go-to number past the
        end while on the last page) redraws and does not call it.

        Fires before the repaint, so it reports the page the user asked
        for. When that repaint's edit never reaches Discord the cursor is
        rewound and the user stays where they were, and this hook is not
        called again -- an override that counts turns or writes state will
        have recorded one the user never saw. Read ``refresh_degraded``
        after the turn if that matters.
        """
        return None

    # // ----( Label resolvers )---- // #

    def _page_position(self) -> tuple:
        """The one-based page shown and the page count, ``(0, 0)`` with no pages."""
        total = len(self.pages)
        return (self.current_page + 1 if total else 0), total

    def _resolve_indicator_label(self) -> str:
        current, total = self._page_position()
        if self.indicator_button_label is not None:
            return self.indicator_button_label
        if self.indicator_button_format is not None:
            return self.indicator_button_format.format(page=current, total=total)
        return f"Page {current}/{total}"

    def _resolve_goto_label(self) -> str:
        current, total = self._page_position()
        if self.indicator_button_label is not None:
            return self.indicator_button_label
        if self.indicator_button_format is not None:
            return self.indicator_button_format.format(page=current, total=total)
        return f"{current}/{total}"

    # // ----( Nav state )---- // #

    def _rewind_page(self, previous: Optional[int], *, raised: bool = False) -> None:
        """Roll the cursor back when a page turn's edit did not land.

        The cursor advances before the repaint, so a dropped edit, or a
        render that raised (``raised``), would otherwise leave the user
        looking at the old page while the view believes it moved: the next
        press advances from the new position and silently skips a page. The
        cursor goes back where the screen still is, and the tree is matched
        to it so a later refresh does not ship the page the cursor no longer
        names. No second edit is sent.

        ``on_page_changed`` is not re-fired. It reports the navigation the
        user asked for, which did happen; only the render did not.
        """
        if not self._edit_never_landed(previous, self.current_page, cursor="Page", raised=raised):
            return
        self.current_page = previous
        self._match_page_tree()

    def _match_page_tree(self) -> None:
        """Re-derive the tree for the current page after a rewind.

        Nav state is the only tree-resident page artifact in V1 (the body
        rides the embed kwarg), so re-deriving it is the whole restore.
        """
        self._sync_nav_state()

    def _sync_nav_state(self) -> None:
        """Derive every nav button's disabled state and the indicator label
        from ``current_page`` / ``len(pages)``.

        The single source of truth for nav state, shared by the builders
        (``_build_navigation_buttons`` / ``_build_nav_buttons``) and the
        page-turn handlers (``_update_page``). Every render path that rebuilds
        the row runs the same computation, so a rebuild triggered off the
        page-turn path (a reload, an ``on_load``) cannot leave the
        buttons at page-one defaults while the content shows a later page.
        Buttons are already constructed by the time any caller runs this, so
        the only guards are the ``_first_btn`` / ``_last_btn`` None-checks for
        views below the jump threshold.
        """
        self._clamp_page()
        total = len(self.pages)
        at_first = self.current_page == 0
        at_last = self.current_page >= total - 1
        self._prev_btn.disabled = at_first
        self._next_btn.disabled = at_last
        if self._first_btn is not None:
            self._first_btn.disabled = at_first
        if self._last_btn is not None:
            self._last_btn.disabled = at_last
        if self._show_jump:
            self._indicator_btn.label = self._resolve_goto_label()
        else:
            self._indicator_btn.label = self._resolve_indicator_label()

    def _nav_inputs(self) -> tuple:
        """What the nav buttons are built from, compared at each render.

        The page count can cross ``jump_threshold``, which adds or removes the
        first, last, and go-to buttons, and any of ``_NAV_BUILD_ATTRS`` can be
        overridden on the instance after the buttons exist.
        """
        return (len(self.pages), *(getattr(self, name) for name in self._NAV_BUILD_ATTRS))

    def _nav_is_stale(self) -> bool:
        return self._nav_inputs() != getattr(self, "_nav_built_for", None)

    def _shows_jump(self, total: int) -> bool:
        """Whether ``total`` pages get the first, last, and go-to buttons."""
        return self.jump_threshold is not None and total >= self.jump_threshold

    def _page_button_count(self, total: int) -> int:
        """How many page buttons ``total`` pages get: previous, indicator, and next, plus the jumps."""
        return 5 if self._shows_jump(total) else 3

    def _check_pages_fit(self, pages) -> None:
        """Refuse a page the message has no room for; a V1 page takes no components."""

    # // ----( Navigation state )---- // #

    def get_nav_state(self) -> dict:
        """Carry the user's page across a ``pop``.

        ``current_page`` is assigned in ``__init__`` and is not a constructor
        kwarg, so a reconstruction reverts it to zero: page through to four,
        open a detail view, press Back, and land on page one. The pages
        themselves survive (they ride the kwargs snapshot); only the cursor
        into them is lost.
        """
        return {"current_page": self.current_page}

    def restore_nav_state(self, state: dict) -> None:
        """Restore the page index, clamping once the page list is known.

        The list can be shorter than it was at push time (a reconstruction
        re-runs ``from_data``'s formatter over whatever the source holds now,
        and rows may have been deleted meanwhile), so a stale index must
        never reach an indexing read.

        Clamping waits while ``pages`` is empty. A subclass that fetches its
        pages in ``on_load`` (the leaderboard does) has none yet: this runs
        first. The index is held rather than discarded, and ``_clamp_page``
        re-runs from the render seams once the real list exists.
        """
        page = state.get("current_page")
        if page is None:
            return
        self.current_page = max(0, int(page))
        if self.pages:
            self._clamp_page()
            self._sync_nav_state()

    @_library_load
    async def on_load(self) -> None:
        """Fetch the current page before the view renders.

        Only cursor mode has anything to do here: an eager view holds every
        page already, while a cursor view holds ``None`` in any slot it has
        not fetched or has since evicted. ``restore_nav_state`` can land the
        cursor on such a slot across a ``pop``, which would otherwise render
        the "Loading..." placeholder with nothing left to replace it.
        """
        self._take_refetch_request()
        # Only a cursor view indexes the list here. An eager view's list can
        # still grow after this returns (an override that fetches after it).
        if self._is_cursor_mode and self.pages:
            self._clamp_page()
        if self._is_cursor_mode and self.pages and self.pages[self.current_page] is None:
            await self._load_current_page()

    def _clamp_page(self) -> None:
        """Pull ``current_page`` back into range for the current page list.

        Called from the render seams rather than only from the writers,
        because the page can be set before the list it indexes exists.
        """
        if not self.pages:
            return
        self.current_page = max(0, min(self.current_page, len(self.pages) - 1))

    # // ----( Callback factories )---- // #

    async def set_page(self, page: int, *, notify: bool = True) -> None:
        """Jump to a zero-based page index and re-render.

        Clamps to the valid range, fires the ``on_page_changed`` hook when the
        page moves, and edits the message (a jump to the page shown redraws it
        and fires no hook). The public counterpart to the nav buttons, for a
        subclass that needs a programmatic "jump to page N" control (a search
        hit, a "find me" button). Setting ``current_page`` directly does not
        re-render; this is the supported way to move the cursor.

        ``notify=False`` skips ``on_page_changed``, for a jump the view makes
        on its own (back to the first page after a period of inactivity)
        rather than one a user asked for. The render, and the rewind when
        its edit does not land, are the same either way.

        Not to be confused with ``PaginatedRegion.set_page``, which is
        synchronous and moves the cursor without rendering; the region's
        rendering equivalent is ``PaginatedRegion.show_page``.

        Raises ``TypeError`` for a ``page`` that is not an int (a ``bool``
        included), before anything moves or fires.
        """
        if isinstance(page, bool) or not isinstance(page, int):
            raise TypeError(f"set_page: page must be an int, got {type(page).__name__}: {page!r}")
        if not self.pages:
            return
        await self._go_to_page(page, notify=notify)

    async def _go_to_page(self, page: int, *, notify: bool = True) -> None:
        """Move to ``page``, clamped, fire ``on_page_changed``, and re-render.

        The body of :meth:`set_page`, which the nav controls call directly so
        a subclass overriding ``set_page`` does not intercept them.
        """
        target = max(0, min(len(self.pages) - 1, page))
        previous = self.current_page
        self.current_page = target
        # A jump to the page already shown redraws and fires no hook, as a click
        # on the open tab does.
        if notify and target != previous:
            await self._call_hook_safe(self.on_page_changed, target)
        await self._update_page(previous_page=previous)

    def _make_step_callback(self, delta: int):
        async def callback(interaction: Interaction):
            await self._go_to_page(self.current_page + delta)

        return callback

    def _make_jump_callback(self, target_resolver):
        # target_resolver is either an int (set at build time) or a callable
        # (re-resolved at click time). Callables let `_last_btn` track index
        # drift when `pages` changes via refresh_data().
        async def callback(interaction: Interaction):
            if callable(target_resolver):
                await self._go_to_page(target_resolver())
            else:
                await self._go_to_page(target_resolver)

        return callback

    async def _open_goto_modal(self, interaction: Interaction):
        """Open a modal for direct page number input."""
        total = len(self.pages)
        parent = self

        class _GotoModal(discord.ui.Modal, title="Go to Page"):
            page_input = discord.ui.TextInput(
                label=f"Page number (1\u2013{total})",
                placeholder=str(parent.current_page + 1),
                min_length=1,
                max_length=len(str(total)),
                required=True,
            )

            async def on_submit(modal_self, modal_interaction: Interaction):
                if await parent._answer_if_closed(modal_interaction):
                    return
                value = modal_self.page_input.value.strip()
                try:
                    page_num = int(value)
                except ValueError:
                    await parent.respond(
                        modal_interaction,
                        f"'{value}' is not a valid page number.",
                        ephemeral=True,
                    )
                    return
                await parent._render_as_answer(
                    modal_interaction, lambda: parent._go_to_page(page_num - 1)
                )

        await self.open_modal(interaction, _GotoModal())

    # // ----( Data-driven construction )---- // #

    @classmethod
    async def from_data(
        cls,
        items: Iterable[Any],
        per_page: int,
        formatter: Callable,
        **kwargs,
    ):
        """Create a paginated view by chunking items and applying a formatter.

        ``items`` may be any sequence: a list, tuple, range, or string is
        paged as it arrives. A one-shot iterable, a generator for one, is read
        into a list first, since chunking reads it more than once. A mapping
        (which would page its keys) or anything that is not iterable raises
        ``TypeError``.

        A coroutine, because the formatter runs here (once per chunk, up
        front) and it may itself be async. Its sibling ``from_cursor`` is
        *not* a coroutine: it formats nothing at construction, so it has
        nothing to await. The await-ness of the two is the eager/lazy
        difference, not an inconsistency::

            view = await PaginatedView.from_data(items, 10, fmt)   # awaited
            view = PaginatedView.from_cursor(fetch, total=n, ...)  # not
        """
        _require_callable("from_data: formatter", formatter)
        _require_int(per_page, f"per_page must be a positive int, got {per_page!r}", minimum=1)
        items = _pageable("from_data", items)

        chunks = [items[i : i + per_page] for i in range(0, len(items), per_page)]
        theme = cls._theme_before_init(kwargs.get("theme"))
        pages = []
        for index, chunk in enumerate(chunks):
            pages.append(await _format_page(cls.__name__, formatter, chunk, index, theme))
        return cls(pages=pages, _per_page=per_page, _formatter=formatter, **kwargs)

    @classmethod
    def from_cursor(
        cls,
        fetch_fn: Callable,
        *,
        total: int,
        per_page: int,
        formatter: Callable,
        cache_size: int = 10,
        **kwargs,
    ):
        """Create a paginated view that loads pages lazily through a cursor.

        Not a coroutine, unlike ``from_data``: nothing is fetched or
        formatted here, so there is nothing to await. Call it without
        ``await`` and await ``send()`` as usual (the example below shows the
        shape). ``from_data`` awaits because it applies the formatter to
        every chunk up front; this one defers both the fetch and the format
        to the first render.

        Instead of pre-chunking an in-memory list (``from_data``), cursor
        mode calls ``fetch_fn(offset, limit)`` on demand as the caller
        navigates. Pages are cached up to ``cache_size`` entries and
        evicted in LRU order -- the page currently displayed is never
        evicted, so revisiting it always avoids a refetch.

        Appropriate for database-backed pagination where loading the
        full dataset into memory is wasteful or impossible. The fetch
        signature matches SQL / REST / Firestore idioms so typical
        backends drop in unchanged::

            async def fetch_users(offset: int, limit: int) -> list[dict]:
                return await db.fetch(
                    "SELECT id, name FROM users ORDER BY name "
                    "LIMIT $1 OFFSET $2",
                    limit, offset,
                )

            total = await db.fetchval("SELECT count(*) FROM users")
            view = PaginatedView.from_cursor(
                fetch_users,
                total=total,
                per_page=10,
                formatter=format_users_page,
            )
            await view.send()

        ``total`` is required because ``jump_threshold``, the goto modal,
        the ``Page N/M`` indicator, and the first/last buttons all need
        the total page count at construction time. Query alongside the
        first page fetch; it is cheap for most backends.

        When data changes at runtime, call ``refresh_pages(new_total=N)``
        to invalidate the cache and resize the pages list. Use
        ``refresh_pages()`` (no ``new_total``) when only the contents
        changed, not the row count.

        Args:
            fetch_fn: Async callable ``(offset, limit) -> list[T]`` that
                returns the items for one page slice. ``offset`` is the
                zero-based item offset; ``limit`` equals ``per_page``.
            total: Total item count across all pages. Used to size the
                pages list and enable jump UX. Must be non-negative.
            per_page: Items per page. Must be positive.
            formatter: Sync or async callable ``chunk -> page_content``
                matching the ``from_data`` formatter contract.
            cache_size: Maximum cached pages. Defaults to 10. Older
                entries evict LRU; the current page is protected.
            **kwargs: Forwarded to the constructor (``timeout``,
                ``allowed_users``, subclass kwargs, etc.).

        Raises:
            TypeError: ``fetch_fn`` or ``formatter`` is not callable, or cannot
                be called with the arguments cursor mode passes it.
            TypeError: ``total``, ``per_page``, or ``cache_size`` is not an int
                (a bool included).
            ValueError: ``total``, ``per_page``, or ``cache_size`` fails
                range validation.
            TypeError: when a page loads, ``formatter`` returned ``None``
                for it (``None`` marks a page not loaded yet).

        Returns:
            A paginated view instance with lazy page loading. Page 0
            loads during ``send()`` before the first Discord message
            is shipped.
        """
        _require_callable("from_cursor: fetch_fn", fetch_fn)
        # Checked where the mistake is made: cursor mode first calls it from
        # inside the page loader.
        if can_accept_positional(fetch_fn, 2) is False:
            raise TypeError(
                f"from_cursor: fetch_fn {_describe_callback(fetch_fn)} cannot be "
                f"called with (offset, limit).\n"
                f"  Fix: accept (offset, limit) -- cursor mode asks for one page "
                f"at a time and passes both."
            )
        _require_callable("from_cursor: formatter", formatter)
        if can_accept_positional(formatter, 1) is False:
            raise TypeError(
                f"from_cursor: formatter {_describe_callback(formatter)} cannot be "
                f"called with (chunk).\n"
                f"  Fix: accept (chunk) -- the formatter renders one page's "
                f"items into page content."
            )
        _require_int(total, f"total must be a non-negative int, got {total!r}", minimum=0)
        _require_int(per_page, f"per_page must be a positive int, got {per_page!r}", minimum=1)
        _require_int(
            cache_size, f"cache_size must be a positive int, got {cache_size!r}", minimum=1
        )

        total_pages = (total + per_page - 1) // per_page
        pages = [None] * total_pages

        return cls(
            pages=pages,
            _per_page=per_page,
            _formatter=formatter,
            _fetch_fn=fetch_fn,
            _cursor_total=total,
            _cache_size=cache_size,
            **kwargs,
        )

    # // ----( Cursor-mode cache + fetch )---- // #

    @property
    def _is_cursor_mode(self) -> bool:
        """True when the view was constructed via ``from_cursor``."""
        return getattr(self, "_fetch_fn", None) is not None

    async def _update_page(
        self, *, previous_page: Optional[int] = None, show_empty: bool = False
    ) -> Optional[RenderOutcome]:
        """Load the current page if needed and render it.

        A cursor-mode view runs this under its reload turn, since the load
        awaits ``fetch_fn`` and writes the page cache afterwards: two loads
        running at once let the one that read older rows finish last and
        overwrite the newer page. An eager view fetches nothing here, so a
        page turn never waits behind a reload.

        ``show_empty`` is for the calls that replace the pages: with none
        left, the message shows that there are none instead of keeping the
        page it had. Other renders of a view with no pages edit nothing.
        """
        async with self._page_load_turn("a page load"):
            declined = self._declined_render()
            if declined is not None:
                return declined
            if show_empty and not self.pages:
                return await self._render_empty()
            try:
                return await self._render_page(previous_page=previous_page)
            except Exception as error:
                await _rewind_and_raise(
                    error, lambda: self._rewind_page(previous_page, raised=True)
                )

    def _page_load_turn(self, method: str):
        """The view's reload turn in cursor mode, or no lock in eager mode."""
        if self._is_cursor_mode:
            return self._within_reload_turn(method)
        return contextlib.nullcontext()

    async def _ensure_page_loaded(self, page_idx: int) -> None:
        """Fetch and cache the page at ``page_idx`` if not already resident.

        No-op for eager mode and for cached cursor pages. On cache miss,
        awaits ``fetch_fn(offset, limit)``, runs the formatter, stores
        the content in ``self.pages[page_idx]``, touches the LRU order,
        and evicts older entries when the cache exceeds ``_cache_size``.
        """
        if not self._is_cursor_mode:
            return
        if page_idx < 0 or page_idx >= len(self.pages):
            return
        if self.pages[page_idx] is not None:
            self._touch_cache(page_idx)
            return

        offset = page_idx * self._per_page
        chunk = await await_maybe(self._fetch_fn(offset, self._per_page))
        # Cached as None, the page would also be fetched again on every render.
        content = await _format_page(
            type(self).__name__, self._formatter, chunk, page_idx, self.get_theme()
        )

        self.pages[page_idx] = content
        self._touch_cache(page_idx)
        self._evict_if_needed()

    async def _load_current_page(self) -> None:
        """Load the page ``current_page`` names, following a turn made meanwhile.

        A page turn queued behind this load moves the cursor before it waits,
        so the page fetched first may no longer be the one to show, and a
        render would show a page never loaded. On a closed view no later turn
        loads anything, so the cursor goes back to the page this load fetched.
        """
        page = self.current_page
        await self._ensure_page_loaded(page)
        while self.current_page != page:
            if self._torn_down():
                self.current_page = page
                return
            page = self.current_page
            await self._ensure_page_loaded(page)

    def _touch_cache(self, page_idx: int) -> None:
        """Mark ``page_idx`` as most-recently-used in the LRU tracker."""
        self._page_cache_order.pop(page_idx, None)
        self._page_cache_order[page_idx] = None

    def _evict_if_needed(self) -> None:
        """Evict LRU pages until the cache fits ``_cache_size``.

        The current page is never evicted -- the user is looking at it
        and re-loading on refresh would produce a visible flicker. When
        only the current page remains cached, the loop exits even if
        the cache still exceeds the nominal size (one-over is the
        unavoidable floor).
        """
        while len(self._page_cache_order) > self._cache_size:
            evicted = None
            for page_idx in self._page_cache_order:
                if page_idx != self.current_page:
                    evicted = page_idx
                    break
            if evicted is None:
                break
            self._page_cache_order.pop(evicted)
            self.pages[evicted] = None

    async def refresh_data(self, items: Iterable[Any]):
        """Re-paginate with new data using the original per_page and formatter.

        Eager mode only (views created via ``from_data``). Cursor-mode
        views raise ``RuntimeError`` -- use ``refresh_pages`` instead
        because the data lives behind ``fetch_fn``, not in a caller-owned
        list.

        ``items`` takes what ``from_data`` takes: any sequence as it is, any
        other iterable read into a list first, and ``TypeError`` for a
        mapping or anything that is not iterable.
        """
        if self._is_cursor_mode:
            raise RuntimeError(
                "refresh_data() requires a view created via from_data(); "
                "this view uses from_cursor() -- call refresh_pages() instead."
            )
        if self._per_page is None or self._formatter is None:
            raise RuntimeError("refresh_data() requires a view created via from_data()")
        items = _pageable("refresh_data", items)

        # One refresh at a time, in the order called: with an async formatter
        # an earlier call finishing last would put the older data on screen.
        async with self._within_reload_turn("refresh_data()"):
            chunks = [items[i : i + self._per_page] for i in range(0, len(items), self._per_page)]
            theme = self.get_theme()
            pages = []
            for index, chunk in enumerate(chunks):
                pages.append(
                    await _format_page(type(self).__name__, self._formatter, chunk, index, theme)
                )
            self._check_pages(pages)
            self._check_pages_fit(pages)

            self.pages = pages or []
            # A rebuild (a pop back to this view) replays the constructor's
            # kwargs, which would otherwise still hold the old pages.
            self._init_kwargs["pages"] = self.pages
            if self.current_page >= len(self.pages):
                self.current_page = max(0, len(self.pages) - 1)

            await self._update_page(show_empty=True)

    async def refresh_pages(self, *, new_total: Optional[int] = None) -> None:
        """Invalidate the cursor-mode page cache and re-render.

        Cursor mode only (views created via ``from_cursor``). Eager-mode
        views raise ``RuntimeError`` -- use ``refresh_data(items)``
        instead because the data lives in a caller-owned list, not
        behind a fetch callable.

        Pass ``new_total`` when the underlying row count has changed
        (rows inserted, rows deleted). The pages list resizes to match,
        jump-button state rebuilds against the new total, and the
        indicator label reflects the new ``N/M``. The current page is
        preserved when it still exists in the resized list, otherwise
        clamps to the last available page.

        Omit ``new_total`` when only page contents changed. Either way the
        cache empties, the page on screen is fetched again and re-rendered,
        and other pages are fetched as they are visited.
        """
        if not self._is_cursor_mode:
            raise RuntimeError(
                "refresh_pages() requires a view created via from_cursor(); "
                "this view uses from_data() -- call refresh_data(items) instead."
            )

        if new_total is not None:
            _require_int(
                new_total, f"new_total must be a non-negative int, got {new_total!r}", minimum=0
            )

        # Invalidated inside the turn: a load already in flight would
        # otherwise write its older page into the fresh cache, where this
        # refresh would then find it and render it as current.
        async with self._within_reload_turn("refresh_pages()"):
            if new_total is not None:
                new_page_count = (new_total + self._per_page - 1) // self._per_page
                # Before anything changes, as refresh_data() does: a V1 count
                # past jump_threshold may need page buttons row 0 has no room for.
                self._check_pages_fit([None] * new_page_count)
                self._cursor_total = new_total
                self.pages = [None] * new_page_count
                # A rebuild replays the constructor's kwargs, which would
                # otherwise still hold the old total.
                self._init_kwargs["_cursor_total"] = new_total
                self._init_kwargs["pages"] = [None] * new_page_count
            else:
                self.pages = [None] * len(self.pages)

            self._page_cache_order.clear()
            if self.current_page >= len(self.pages):
                self.current_page = max(0, len(self.pages) - 1)

            await self._update_page(show_empty=True)

    async def reload(self, **kwargs) -> Optional[RenderOutcome]:
        """Load the pages again and show the current one.

        A cursor view (``from_cursor``) fetches the page on screen again and
        drops the other cached pages, as :meth:`refresh_pages` does without
        ``new_total``; pass a changed row count to ``refresh_pages()``. A
        ``from_data`` view holds no source to read again: its ``on_load()``
        runs, and new items go through :meth:`refresh_data`.
        """
        # Recorded for the next on_load() to act on inside the reload turn: a
        # cache emptied here, outside the turn, would be refilled by a load
        # already running.
        if self._is_cursor_mode:
            self.__dict__["_cascadeui_refetch_wanted"] = True
        return await super().reload(**kwargs)

    def _take_refetch_request(self) -> None:
        """Empty the page cache when a :meth:`reload` asked for the pages again."""
        if self.__dict__.pop("_cascadeui_refetch_wanted", False) and self._is_cursor_mode:
            self.pages = [None] * len(self.pages)
            self._page_cache_order.clear()

    async def redraw(self) -> Optional[RenderOutcome]:
        """Draw the current page again from the pages the view holds and show it.

        A page already loaded is not fetched again: ``refresh_data()`` takes
        new items, and a cursor view's ``refresh_pages()`` fetches the page
        again. With no pages left it shows the empty state, as
        ``refresh_data([])`` does. It waits for a ``reload()`` already running.
        """
        async with self._within_reload_turn("redraw()", lineage=True):
            return await self._update_page(show_empty=True)

    async def on_state_changed(self, state):
        """Update pagination when state changes: runs :meth:`redraw`."""
        await await_maybe(self.redraw())


# // ========================================( V1: PaginatedView )======================================== // #


class PaginatedView(_BasePaginatedMixin, StatefulView):
    """A view for paginated content.

    Pages can be:
    - ``discord.Embed`` objects
    - ``str`` for plain text content
    - ``dict`` giving ``"embed"``, ``"embeds"``, or ``"content"`` for mixed content

    When the page count reaches ``jump_threshold`` or above, first/last jump
    buttons and a go-to-page modal button are shown automatically;
    ``jump_threshold = None`` never shows them.

    Customization:
        Each of the five navigation buttons (``first``, ``prev``, ``indicator``,
        ``next``, ``last``) exposes a ``{label,emoji,style}`` class-attribute
        triple, matching the ``refresh_button_*`` / ``text_edit_button_*``
        grammar elsewhere in the library.

    Override hook:
        ``async def on_page_changed(self, page: int)`` runs after the
        ``current_page`` cursor is updated, before the refresh. Default
        is a no-op. Use for analytics or prefetch; it cannot stop a turn.

    Use the ``from_data`` classmethod to auto-paginate a list of items.
    """

    _SYNC_HOOKS: ClassVar[tuple] = ("page_kwargs",)

    _send_records = ("_page_fields_shown", "_sent_fields", "_no_pages_shown")
    # Whether the message already shows the empty state, so a redraw with the
    # same controls edits nothing.
    _no_pages_shown = False

    def __init__(self, *args, pages=None, **kwargs):
        _per_page, _formatter, _fetch_fn, _cursor_total, _cache_size = _paging_source(kwargs)
        pages = _page_list(type(self).__name__, pages)
        # A cursor view's pages are placeholders until each one loads.
        if _fetch_fn is None:
            self._check_pages(pages)
        super().__init__(*args, **kwargs)

        self.pages = pages
        self.current_page = 0

        # Restored from _init_kwargs on pop, or set by from_data() / from_cursor()
        self._per_page: Optional[int] = _per_page
        self._formatter: Optional[Callable] = _formatter
        self._fetch_fn: Optional[Callable] = _fetch_fn
        self._cursor_total: Optional[int] = _cursor_total
        self._cache_size: int = _cache_size
        self._page_cache_order: OrderedDict = OrderedDict()
        # The message fields ("content", "embeds") this view's own pages may
        # have left on the message, so the next page clears what it does not set.
        self._page_fields_shown: set = set()

        self._build_navigation_buttons()
        for btn in self._nav_buttons:
            self.add_item(btn)
        self._run_extras_hook("the page buttons")
        if self.auto_exit_button:
            self._add_auto_exit_button("paginated_exit", row=4)

    def build_extra_items(self):
        """Hook for subclasses to add components below the navigation buttons.

        Called once during init. Nav buttons are mutated in place on page
        turns so items added here survive without needing to be rebuilt.
        The default implementation does nothing.
        """
        pass

    _build_extra_items = renamed_from("build_extra_items")

    def _build_navigation_buttons(self):
        """Build navigation buttons into instance attributes and ``self._nav_buttons``.

        Pure builder: assigns ``self._first_btn`` / ``self._prev_btn`` /
        ``self._indicator_btn`` / ``self._next_btn`` / ``self._last_btn``
        and populates ``self._nav_buttons`` with the ordered attach list,
        but does NOT call ``self.add_item()``. Callers are responsible for
        iterating ``self._nav_buttons`` and attaching each entry.

        Separating build from attach lets subclasses that finalize
        ``self.pages`` after ``__init__`` (e.g. async page builders) re-invoke
        the builder against the real page count before shipping the first
        render. Mirrors the V2 ``_build_nav_buttons`` contract.
        """
        total = len(self.pages)
        show_jump = self._shows_jump(total)
        self._show_jump = show_jump

        self._first_btn: Optional[StatefulButton] = None
        self._last_btn: Optional[StatefulButton] = None
        self._nav_buttons: list = []

        if show_jump:
            self._first_btn = StatefulButton(
                label=_arrow_label(self.first_button_label, self.first_button_emoji, "\u23ee"),
                emoji=self.first_button_emoji,
                style=self.first_button_style,
                custom_id="paginated_first",
                disabled=True,
                row=0,
                callback=self._make_jump_callback(0),
            )
            self._nav_buttons.append(self._first_btn)

        self._prev_btn = StatefulButton(
            label=_arrow_label(self.prev_button_label, self.prev_button_emoji, "\u25c0"),
            emoji=self.prev_button_emoji,
            style=self.prev_button_style,
            custom_id="paginated_prev",
            disabled=True,
            row=0,
            callback=self._make_step_callback(-1),
            allow_double_click=True,
        )
        self._nav_buttons.append(self._prev_btn)

        if show_jump:
            self._indicator_btn = StatefulButton(
                label=self._resolve_goto_label(),
                emoji=self.indicator_button_emoji,
                style=self.indicator_button_style,
                custom_id="paginated_goto",
                row=0,
                callback=self._open_goto_modal,
            )
        else:
            self._indicator_btn = discord.ui.Button(
                label=self._resolve_indicator_label(),
                style=discord.ButtonStyle.secondary,
                custom_id="paginated_indicator",
                disabled=True,
                row=0,
            )
        self._nav_buttons.append(self._indicator_btn)

        self._next_btn = StatefulButton(
            label=_arrow_label(self.next_button_label, self.next_button_emoji, "\u25b6"),
            emoji=self.next_button_emoji,
            style=self.next_button_style,
            custom_id="paginated_next",
            disabled=total <= 1,
            row=0,
            callback=self._make_step_callback(1),
            allow_double_click=True,
        )
        self._nav_buttons.append(self._next_btn)

        if show_jump:
            self._last_btn = StatefulButton(
                label=_arrow_label(self.last_button_label, self.last_button_emoji, "\u23ed"),
                emoji=self.last_button_emoji,
                style=self.last_button_style,
                custom_id="paginated_last",
                disabled=total <= 1,
                row=0,
                callback=self._make_jump_callback(lambda: len(self.pages) - 1),
            )
            self._nav_buttons.append(self._last_btn)

        # Derive the disabled/label state from current_page so a re-invoke
        # of this builder after the page has moved reflects the real page,
        # not page one.
        self._sync_nav_state()
        self._nav_built_for = self._nav_inputs()

    def page_kwargs(self, page) -> dict:
        """Return the message keywords that show ``page``, one entry of ``pages``.

        An ``Embed`` becomes the embed and a str the content; a dict gives
        its ``embed``, ``embeds``, and ``content``, and its other keys are
        left alone. Only the fields a page names are returned; a page turn
        also clears what the view's previous page set and this one does not,
        and keeps content passed to ``send()``. A subclass whose pages are another type
        overrides this, and its pages are then not checked when the view is
        built.

        Raises:
            TypeError: ``page`` is another type; a dict giving none of
                ``embed``, ``embeds``, and ``content``, or both ``embed`` and
                ``embeds``; an ``embed`` that is not an ``Embed``; or
                ``embeds`` that is not a list or tuple of ``Embed``.
            ValueError: ``embeds`` holds more than 10, Discord's cap.
        """
        return self._page_fields(page, self.current_page)

    _extract_page = renamed_from("page_kwargs")

    def _page_fields(self, page, index: int) -> dict:
        """``page_kwargs()`` for the page at ``index``, which its errors name.

        A page that shows nothing would leave the previous page's content on
        screen under the new page number.
        """
        where = f"{type(self).__name__}: pages[{index}]"
        if page is None and self._is_cursor_mode:
            # Not loaded yet; the render loads it before it is shown.
            return {}
        if isinstance(page, discord.Embed):
            return {"embed": page}
        if isinstance(page, str):
            _check_v1_page_content(where, page)
            return {"content": page}
        if isinstance(page, dict):
            # Other keys are the page's own; one a letter off a read key
            # ("contnet") would be dropped on every render, so it is refused.
            _refuse_misspelled_keys(where, page, ("embed", "embeds", "content"))
            fields = {
                key: page[key]
                for key in ("embed", "embeds", "content")
                if page.get(key) is not None
            }
            if "embed" in fields and "embeds" in fields:
                raise TypeError(
                    f"{where} gives both 'embed' and 'embeds'.\n"
                    f"  Fix: put the embed in the 'embeds' list."
                )
            if not fields:
                raise TypeError(
                    f"{where} is a dict giving none of 'embed', 'embeds', or "
                    f"'content'.\n  Fix: give the page one of the three; its other keys "
                    f"are left alone."
                )
            # discord.py reads these only when the page is shown, and its
            # errors then name no page.
            embed = fields.get("embed")
            if embed is not None and not isinstance(embed, discord.Embed):
                raise TypeError(
                    f"{where} gives 'embed' as {type(embed).__name__}: {embed!r:.60}; it "
                    f"takes a discord.Embed.\n  Fix: pass an Embed, or the text as 'content'."
                )
            embeds = fields.get("embeds")
            if embeds is not None:
                if not isinstance(embeds, (list, tuple)) or not all(
                    isinstance(item, discord.Embed) for item in embeds
                ):
                    raise TypeError(
                        f"{where} gives 'embeds' as {type(embeds).__name__}: "
                        f"{embeds!r:.60}; it takes a list of discord.Embed.\n"
                        f"  Fix: pass a list of Embeds, or one Embed as 'embed'."
                    )
                if len(embeds) > _MESSAGE_MAX_EMBEDS:
                    raise ValueError(
                        f"{where} gives {len(embeds)} embeds; Discord shows at most "
                        f"{_MESSAGE_MAX_EMBEDS} on a message.\n"
                        f"  Fix: split them across pages."
                    )
            content = fields.get("content")
            if isinstance(content, str):
                _check_v1_page_content(f"{where} 'content'", content)
            return fields
        if page is None:
            raise TypeError(
                f"{where} is None (a formatter that returns nothing makes one); a V1 "
                f"page is an Embed, a str, or a dict with 'embed', 'embeds', or "
                f"'content'.\n  Fix: return the page from the formatter."
            )
        shown = f"{type(page).__name__}: {page!r:.60}"
        raise TypeError(
            f"{where} is {shown}; a V1 page is an Embed, a str, or a dict with "
            f"'embed', 'embeds', or 'content'.\n"
            f"  Fix: a callable or a list of components is a PaginatedLayoutView page; "
            f"for a page type of another kind, override page_kwargs()."
        )

    def _check_pages(self, pages) -> None:
        """Refuse a page ``page_kwargs()`` could not show, naming its place.

        An override of ``page_kwargs()`` decides what its pages may be.
        """
        if type(self).page_kwargs is not PaginatedView.page_kwargs:
            return
        for index, page in enumerate(pages):
            self._page_fields(page, index)

    def _current_page_kwargs(self) -> dict:
        """``page_kwargs()`` for the page on screen, refused when it is no mapping.

        An override returning anything else would fail in the render with an
        ``AttributeError`` naming neither the hook nor the fix.
        """
        fields = self.page_kwargs(self.pages[self.current_page])
        if isinstance(fields, Mapping):
            return fields
        if inspect.iscoroutine(fields):
            fields.close()
            raise TypeError(
                f"{type(self).__name__}.page_kwargs() returned a coroutine, and a page is "
                f"drawn where nothing can wait for it.\n  Fix: return the page's keywords; "
                f"load what they read in on_load() or a cursor page's fetch."
            )
        raise TypeError(
            f"{type(self).__name__}.page_kwargs() must return a dict of message keywords "
            f"(content, embed, embeds), got {type(fields).__name__}."
        )

    def _fields_to_show(self, fields: dict) -> dict:
        """``fields`` plus replacing what this view's last page left and these do not set.

        A page edit names only its own fields and Discord keeps the rest, so a
        text page after an embed page would show above that embed. Only fields
        this view's own pages set are replaced, by what the caller passed to
        ``send()`` for that field, else cleared.
        """
        shown = dict(fields)
        if "content" in self._page_fields_shown and "content" not in shown:
            shown["content"] = self._sent_fields.get("content")
        if "embeds" in self._page_fields_shown and not {"embed", "embeds"} & shown.keys():
            shown["embeds"] = self._sent_fields.get("embeds", [])
        return shown

    def _note_page_fields(self, fields: dict, outcome: Optional[RenderOutcome]) -> None:
        """Record the fields ``fields`` put on the message for the next page to clear.

        An edit that did not land leaves the old fields where they were, so
        they stay on the record beside the new ones.
        """
        set_now = set()
        if fields.get("content") is not None:
            set_now.add("content")
        if fields.get("embed") is not None or fields.get("embeds"):
            set_now.add("embeds")
        if outcome is not RenderOutcome.RENDERED:
            set_now |= self._page_fields_shown
        else:
            self._no_pages_shown = False
        self._page_fields_shown = set_now

    async def _render_empty(self) -> Optional[RenderOutcome]:
        """Show that there are no pages, clearing what the last page left.

        A V1 edit carries its text, which no tree digest skips, so a message
        already saying so is not edited again on each state change.
        """
        self._match_controls()
        if self._no_pages_shown and self._compute_tree_digest() == self._last_tree_digest:
            # The controls the setting changes still ship (an Exit turned on).
            return RenderOutcome.SKIPPED
        fields = self._fields_to_show({"content": _NO_PAGES})
        outcome = await self.refresh(**fields)
        self._note_page_fields(fields, outcome)
        if outcome is RenderOutcome.RENDERED:
            self._no_pages_shown = True
        return outcome

    async def _preload_send_content(self, send_kwargs: dict) -> None:
        """Send the current page with the message, in the fields the caller leaves out.

        The current page is the one the buttons show, so a view sent again
        from page 2 posts page 2, and a ``current_page`` past the end sends the
        last page. Cursor mode may not have loaded the page yet, so it is
        fetched here and the message ships real content instead of the
        ``None`` placeholder. With no pages the message says so. What the
        caller passes wins where the two meet: its ``content`` over the page's
        text, its ``embed`` or ``embeds`` over the page's embeds. A later page
        that sets none of a field shows the caller's again.
        """
        if self.pages:
            self._clamp_page()
            await self._load_current_page()
        self._match_controls()
        # A new message carries nothing from an earlier page.
        self._page_fields_shown = set()
        fields = self._current_page_kwargs() if self.pages else {"content": _NO_PAGES}
        self._note_page_fields(_fill_send_fields(send_kwargs, fields), RenderOutcome.RENDERED)
        self._no_pages_shown = not self.pages

    def _match_controls(self) -> None:
        """Bring the buttons in line with what they are built from, at a render.

        V1 mutates the tree in place, so a stale nav set (a page count past
        ``jump_threshold``, an instance override) is removed and rebuilt where
        it stood, and otherwise re-synced to the current page.
        """
        if self._nav_is_stale():
            # Everything the builder rebinds: the page sync writes through the
            # handles, so a refused set puts them back with the tree.
            kept = {name: self.__dict__.get(name) for name in _V1_NAV_BUILT}
            built: list = []
            at = self._place_of(self._nav_buttons)
            try:
                with self._tree_kept_on_raise():
                    for btn in self._nav_buttons:
                        self.remove_item(btn)
                    self._build_navigation_buttons()
                    built = self._nav_buttons
                    for btn in built:
                        self.add_item(btn)
                    self._move_to(built, at)
            except Exception as error:
                self.__dict__.update(kept)
                item = _no_room_item(error) if isinstance(error, ValueError) else None
                if item is None or not any(button is item for button in built):
                    raise
                raise _no_room(
                    f"{type(self).__name__} has no room on row 0 for its "
                    f"{len(built)} page buttons beside the other "
                    f"items there (build_extra_items() puts an item given no row on the first "
                    f"row with room).\n  Fix: give those items a row of their own (row=1 to 4).",
                    item,
                ) from error
        else:
            self._sync_nav_state()
        self._match_auto_exit("paginated_exit", row=4)

    def _check_setting(self, name: str, value) -> None:
        # The buttons are the view's only components, so the rows as they stand
        # are the rows the next render lays out.
        super()._check_setting(name, value)
        if name == "auto_exit_button":
            self._check_auto_exit_room(value, "paginated_exit")
        elif name == "jump_threshold":
            with self._trying_setting(name, value):
                wanted = self._page_button_count(len(self.pages))
            row_0 = self._View__weights.weights[0] - sum(
                button.width for button in self._nav_buttons if _holds(self._children, button)
            )
            if row_0 + wanted > _ACTION_ROW_MAX_ITEMS:
                raise ValueError(
                    f"set_class_attribute('jump_threshold', {value!r}) on "
                    f"{type(self).__name__} gives its {len(self.pages)} pages {wanted} page "
                    f"buttons, and row 0 has room for {_ACTION_ROW_MAX_ITEMS - row_0} beside "
                    f"the other items there (build_extra_items() puts an item given no row on "
                    f"the first row with room).\n  Fix: give those items a row of their own "
                    f"(row=1 to 4)."
                )

    def _check_pages_fit(self, pages) -> None:
        """Refuse new pages whose page buttons have no room beside the other items.

        A V1 page takes no components, but crossing ``jump_threshold`` adds
        the first, last, and go-to buttons to row 0. Tried before the pages
        change, so ``refresh_data()`` keeps the pages shown when it refuses.
        """
        shown = self.pages
        self.pages = pages
        try:
            self._match_controls()
        finally:
            self.pages = shown
            self._match_controls()

    nav_rebuild = staticmethod(lambda v: v._nav_edit_kwargs())

    async def _nav_edit_kwargs(self) -> dict:
        """The embed/content a navigation edit needs to show the current page.

        ``pop()`` passes no rebuild of its own, so without this the edit
        would swap the buttons and leave whatever the child view put on the
        message. V1 content lives in the embed, so the embed is the render.

        The navigation edit path awaits this. This implementation does no
        I/O: its pages are formatted up front.
        """
        self._clamp_page()
        if not self.pages:
            return {}
        self._match_controls()
        fields = self._fields_to_show(self._current_page_kwargs())
        # Whether the edit lands is not known here, so both stay on the record.
        self._note_page_fields(fields, None)
        return fields

    async def _reload_render(self) -> Optional[RenderOutcome]:
        return await self._render_page()

    async def _render_page(self, *, previous_page: Optional[int] = None) -> Optional[RenderOutcome]:
        """Mutate nav buttons in place and refresh the page content.

        ``previous_page`` is the cursor value the caller moved away from.
        Navigation callbacks pass it so a page turn whose edit never reached
        Discord can put the cursor back; rebuild callers (``refresh_data``,
        ``rebuild_pages``) leave it ``None`` because they moved no cursor.

        Returns the :class:`RenderOutcome` of the edit, or ``None`` when
        there are no pages to render.
        """
        if not self.pages:
            return None

        # The cursor can be set before the list it indexes exists (a page
        # carried across a pop lands before the pages do), so clamp ahead of
        # both the fetch and the read.
        self._clamp_page()

        # Cursor mode: load the target page before extracting content. No-op
        # for eager mode and for cached cursor pages.
        with self._render_scope() as began:
            await self._load_current_page()
        fields = self._fields_to_show(self._current_page_kwargs())
        declined = await self._declined_late(began, fields)
        if declined is not None:
            return declined

        self._match_controls()
        outcome = await self.refresh(**fields)
        self._note_page_fields(fields, outcome)
        self._rewind_page(previous_page)
        return outcome


# // ========================================( V2: PaginatedLayoutView )======================================== // #


class PaginatedLayoutView(_BasePaginatedMixin, StatefulLayoutView):
    """A V2 layout view for paginated content.

    The V2 equivalent of ``PaginatedView``. Pages are lists of V2 components
    (Container, TextDisplay, etc.) that replace the view's content on each
    page turn.

    Pages can be:
    - A list of V2 items (Container, TextDisplay, etc.)
    - A synchronous callable taking no arguments that returns a list of V2
      items, called each time the page is drawn (async data loads through
      ``from_cursor()`` or ``on_load()``)
    - A ``str``, drawn as a ``card()`` in the theme's accent

    Customization + override hook mirror ``PaginatedView``.

    V2-only attributes:
        nav_inside_container: When ``True``, page content and the nav row
            are wrapped in a single ``Container`` so the paginator renders
            as one cohesive card. When ``False`` (default), page content
            and the nav row are separate top-level children of the view --
            the original layout. ``build_extra_items`` items remain
            outside the wrapping Container in either mode. A page that
            mixes a Container with other top-level items cannot be
            wrapped (Discord forbids Container nesting); such pages keep
            the sibling layout with the nav row as a separate row.
        nav_divider: When ``True`` (and ``nav_inside_container`` is on), a
            divider renders between the card content and the in-card nav
            row, giving the control strip a visual separator. Default
            ``False`` keeps the flush look. No effect in sibling layout.
    """

    nav_inside_container: ClassVar[bool] = False
    nav_divider: ClassVar[bool] = False

    def __init__(self, *args, pages=None, **kwargs):
        _per_page, _formatter, _fetch_fn, _cursor_total, _cache_size = _paging_source(kwargs)
        pages = _page_list(type(self).__name__, pages)
        self._check_pages(pages)
        super().__init__(*args, **kwargs)

        self.pages = pages
        self.current_page = 0
        self._per_page: Optional[int] = _per_page
        self._formatter: Optional[Callable] = _formatter
        self._fetch_fn: Optional[Callable] = _fetch_fn
        self._cursor_total: Optional[int] = _cursor_total
        self._cache_size: int = _cache_size
        self._page_cache_order: OrderedDict = OrderedDict()

        self._page_content_items: List = []
        self._extra_items: List = []
        self._nav_row: Optional[ActionRow] = None

        # Nav row first, since the composition and the page check read it; the
        # same seam renders every page turn, so the first render matches them.
        self._build_nav_buttons()
        self._check_pages_fit(self.pages)
        self._compose_pagination_tree()

        # Snapshot extras: anything added by the subclass in
        # build_extra_items() is preserved through page turns.
        pre_extra = list(self.children)
        self._run_extras_hook(self._page_named(), _LESS_PER_PAGE)
        if self.auto_exit_button:
            self._add_auto_exit_button("paginated_exit")
        self._extra_items = _added(self.children, pre_extra)
        self._tree_built_for = self._tree_inputs()
        self._page_built_for = self.current_page
        if self._extra_items:
            self._check_pages_fit(self.pages)

    def build_extra_items(self):
        """Hook for subclasses to add components below the navigation row.

        Called ONCE during init. Items added here are snapshotted by the
        framework and preserved through every page turn; the nav row is
        mutated in place. Override to add select menus, buttons, or other
        components that should live alongside the paginated content. A
        click on a ``Collapsible`` or ``PaginatedRegion`` drawn here runs
        this hook again, so the click shows.
        """
        pass

    _build_extra_items = renamed_from("build_extra_items")

    def _check_pages(self, pages) -> None:
        """Refuse a page callable the render could not call, naming its place in ``pages``.

        What a callable returns is checked when its page is drawn. Every other
        page is read once, by ``_check_pages_fit()``, which refuses a page of
        the wrong type as it sizes it.
        """
        owner = type(self).__name__
        for index, page in enumerate(pages):
            if callable(page) and not isinstance(page, discord.ui.Item):
                _check_page_callable(owner, index, page)

    def _resolve_page(self, page):
        """Resolve a page entry to a list of V2 items.

        A ``None`` entry is a cursor-mode placeholder for a not-yet-loaded
        page; it renders as a transient "Loading..." card that is replaced
        by real content once ``_ensure_page_loaded`` completes. Sync init
        can therefore run before any fetch has happened. Pages assigned after
        construction (in ``on_load()``) meet the constructor's checks here.
        """
        if page is None:
            return [card("Loading...")]
        owner, index = type(self).__name__, self.current_page
        if callable(page) and not isinstance(page, discord.ui.Item):
            _check_page_callable(owner, index, page)
            return _page_items(owner, index, page(), built=True)
        return _page_items(owner, index, page)

    def _compose_pagination_tree(self):
        """Add page content + nav row to the view in the configured layout.

        Single seam shared by ``__init__`` and ``_recompose_page_tree``, so
        the ``nav_inside_container`` flag governs every render path.

        With ``nav_inside_container=False`` (default): page content items
        are added as separate top-level children, then the nav row is
        appended as a sibling -- the original layout.

        With ``nav_inside_container=True`` AND multiple pages exist: page
        content + nav row are wrapped in one ``Container`` and that
        Container is the only child added here. Pages of one (no nav row)
        and the empty-pages placeholder are unaffected -- nothing to wrap.
        Mixed pages that a Container cannot legally hold fall back to the
        sibling layout; see :meth:`_build_nav_wrapper`.

        Extras from ``build_extra_items`` stay outside the wrapping
        Container; the caller adds them after this method returns.
        """
        from ...theming.context import theme_context

        self._page_content_items = []
        if not self.pages:
            with theme_context(self._render_theme(), view=self):
                placeholder = card(_NO_PAGES)
            self.add_item(placeholder)
            self._page_content_items.append(placeholder)
            return

        # The cursor can be set before the list it indexes exists -- a page
        # carried across a pop is restored before on_load fetches the pages.
        # Clamp before indexing rather than trusting the writer.
        self._clamp_page()

        # Callable page formatters run inside the view's theme context
        # so card() calls in user formatters inherit the view's accent.
        with theme_context(self._render_theme(), view=self):
            items = self._resolve_page(self.pages[self.current_page])
        show_nav = len(self.pages) > 1

        if self.nav_inside_container and show_nav:
            wrapper = self._build_nav_wrapper(items)
            if wrapper is not None:
                self.add_item(wrapper)
                self._page_content_items.append(wrapper)
                return
            # Mixed page: the wrap is impossible, so the sibling layout
            # below renders the page unchanged with the nav row as a
            # separate top-level row.

        for item in items:
            self.add_item(item)
            self._page_content_items.append(item)
        if show_nav:
            self.add_item(self._nav_row)

    def _build_nav_wrapper(self, items) -> Optional[Container]:
        """Build the ``nav_inside_container`` wrapper, or decline with ``None``.

        Two page shapes wrap cleanly. A page of one plain ``Container`` gets a
        fresh wrapper that copies the source Container's metadata (accent,
        spoiler, ``id``) and adopts its children alongside the nav row: Discord
        rejects Container-in-Container (type 17 inside type 17) with HTTP
        400 "Invalid Form Body", and the source Container in ``self.pages``
        is never mutated -- page turns rebuild the wrapper from scratch each
        render, so the nav row never accumulates across visits to the same
        source page (which would duplicate its button custom_ids and trip
        Discord's "Component custom id cannot be duplicated" reject). A page
        with no Containers at all wraps directly.

        A mixed page (a Container alongside other top-level items, e.g. a
        rankings card plus ``build_header``/``build_footer`` frames or a
        standalone summary card) cannot be wrapped: nesting the Container
        is forbidden, and adopting its children would merge deliberately
        separate cards into one. Neither can a ``Container`` subclass, whose
        ``interaction_check`` over its children the wrapper would not carry.
        Nor a page card marked as a spoiler, which would hide the page
        buttons until the page is revealed. Nor a page that fits Discord's
        40 components only in the sibling layout, since the new card is one
        more. Returns ``None`` so the caller falls back to the sibling layout
        with the page content intact.
        """
        layouts = self._page_layouts(items, len(self.pages))
        plan = layouts[0][1]
        if plan is not None:
            sizes = [size for size, _ in layouts]
            if _fits_first(sizes, _room_beside(self, self._extra_items)) != 1:
                return _built_join(plan)
        if not getattr(self, "_nav_wrap_declined", False):
            self._nav_wrap_declined = True
            logger.debug(
                f"nav_inside_container declined for {type(self).__name__}: the page is a "
                f"spoiler card, a Container subclass, a Container beside other top-level "
                f"items, or fits the message only beside its buttons; rendering the sibling "
                f"layout."
            )
        return None

    def _page_layouts(self, items, total: int) -> list:
        """Each way a page of ``items`` can be drawn among ``total`` pages, as ``(size, plan)``.

        In the order the render tries them: under ``nav_inside_container``
        the page joined into one card with its buttons (``plan`` is the join,
        see ``_join_plan``), then the page beside its buttons (``plan`` is
        ``None``). Sizes count the buttons ``total`` pages get, so a page list
        can be sized before the buttons are built for it. The join builds
        nothing, so counting a page never adopts its items.
        """
        shown = total > 1
        buttons = self._nav_size(total) if shown else 0
        layouts = []
        if self.nav_inside_container and shown:
            # A fresh divider each call keeps it single-owned across renders.
            tail = ((divider(),) if self.nav_divider else ()) + (self._nav_row,)
            plan = _join_plan(None, items, tail)
            if plan is not None:
                joined = _components_in(plan[1]) - count_components(self._nav_row)
                layouts.append((1 + joined + buttons, plan))
        layouts.append((_components_in(items) + buttons, None))
        return layouts

    def _nav_size(self, total: int) -> int:
        """What the page buttons ``_build_nav_buttons`` draws for ``total`` pages take."""
        return 1 + self._page_button_count(total)

    def _capacity_fixes(self, item) -> list:
        return [*super()._capacity_fixes(item), _LESS_PER_PAGE]

    def _page_named(self) -> str:
        """The page on screen, as a refusal names it."""
        if len(self.pages) > 1:
            return f"page {self.current_page + 1} and its buttons"
        return "the page"

    def _check_pages_fit(self, pages, *, extras=None, setting: Optional[str] = None) -> None:
        """Refuse a page that cannot be drawn beside its buttons and the extras.

        Checked when the pages are given (construction, ``refresh_data()``)
        and when a setting that sizes them changes (``setting`` names the
        call, ``extras`` the items the render would lay beside them), so a
        page past Discord's 40 components fails at the call that made it
        rather than at the click that turns to it. Pages drawn later (a page
        callable, a page a cursor fetches) are checked when drawn.
        """
        owner = type(self).__name__
        extra_items = self._extra_items if extras is None else extras
        beside = _room_beside(self, extra_items)
        for index, page in enumerate(pages):
            if page is None or (callable(page) and not isinstance(page, discord.ui.Item)):
                continue
            items = _page_items(owner, index, page)
            sizes = [size for size, _ in self._page_layouts(items, len(pages))]
            if _fits_first(sizes, beside) >= 0:
                continue
            size, extras = min(sizes), beside[0]
            if setting is not None:
                also = f", and the items beside it take {extras} more" if extras else ""
                raise ValueError(
                    f"set_class_attribute({setting}) on {owner} leaves no room for page "
                    f"{index + 1}: the page and its buttons would take {size} of Discord's "
                    f"{MAX_MESSAGE_COMPONENTS} components{also}.\n  Fix: {_LESS_PER_PAGE}, or "
                    f"leave the setting as it is."
                )
            if extras:
                raise ValueError(
                    f"{owner} cannot draw page {index + 1} beside the items from "
                    f"{_extras_source(extra_items)}: the page and its buttons "
                    f"take {size} of Discord's {MAX_MESSAGE_COMPONENTS} components, and those "
                    f"items take {extras} more.\n  Fix: move items out of build_extra_items(), or "
                    f"{_LESS_PER_PAGE}."
                )
            raise ValueError(
                f"{owner} cannot draw page {index + 1}: the page and its buttons take "
                f"{size} components, past Discord's {MAX_MESSAGE_COMPONENTS}.\n"
                f"  Fix: {_LESS_PER_PAGE}."
            )

    def _build_nav_buttons(self):
        """Build nav buttons into a fresh ``self._nav_row`` ActionRow.

        Pure builder: assigns ``self._nav_row`` but does NOT attach it to
        the view tree. Callers are responsible for ``self.add_item(self._nav_row)``
        when ``len(self.pages) > 1``.

        Callable more than once -- subclasses that populate ``self.pages``
        asynchronously (e.g. ``LeaderboardLayoutView`` awaits
        ``get_avatar_url``) re-invoke this after ``send()``-time page
        construction so ``_show_jump`` and the initial ``disabled`` /
        label state reflect the final page count, not the empty-list
        snapshot taken at ``__init__``. Buttons are mutated in place on
        page turns by ``_update_page``.
        """
        total = len(self.pages)
        show_jump = self._shows_jump(total)
        self._show_jump = show_jump

        self._first_btn: Optional[StatefulButton] = None
        self._last_btn: Optional[StatefulButton] = None
        buttons: List = []

        if show_jump:
            self._first_btn = StatefulButton(
                label=_arrow_label(self.first_button_label, self.first_button_emoji, "\u23ee"),
                emoji=self.first_button_emoji,
                style=self.first_button_style,
                custom_id="paginated_first",
                disabled=True,
                callback=self._make_jump_callback(lambda: 0),
            )
            buttons.append(self._first_btn)

        self._prev_btn = StatefulButton(
            label=_arrow_label(self.prev_button_label, self.prev_button_emoji, "\u25c0"),
            emoji=self.prev_button_emoji,
            style=self.prev_button_style,
            custom_id="paginated_prev",
            disabled=True,
            callback=self._make_step_callback(-1),
            allow_double_click=True,
        )
        buttons.append(self._prev_btn)

        if show_jump:
            self._indicator_btn = StatefulButton(
                label=self._resolve_goto_label(),
                emoji=self.indicator_button_emoji,
                style=self.indicator_button_style,
                custom_id="paginated_goto",
                callback=self._open_goto_modal,
            )
        else:
            self._indicator_btn = Button(
                label=self._resolve_indicator_label(),
                style=discord.ButtonStyle.secondary,
                custom_id="paginated_indicator",
                disabled=True,
            )
        buttons.append(self._indicator_btn)

        self._next_btn = StatefulButton(
            label=_arrow_label(self.next_button_label, self.next_button_emoji, "\u25b6"),
            emoji=self.next_button_emoji,
            style=self.next_button_style,
            custom_id="paginated_next",
            disabled=total <= 1,
            callback=self._make_step_callback(1),
            allow_double_click=True,
        )
        buttons.append(self._next_btn)

        if show_jump:
            self._last_btn = StatefulButton(
                label=_arrow_label(self.last_button_label, self.last_button_emoji, "\u23ed"),
                emoji=self.last_button_emoji,
                style=self.last_button_style,
                custom_id="paginated_last",
                disabled=total <= 1,
                callback=self._make_jump_callback(lambda: len(self.pages) - 1),
            )
            buttons.append(self._last_btn)

        # Buttons are built unconditionally so identity survives a
        # rebuild_pages() that grows total from 1 to 2+. Callers attach
        # the row to the tree when pagination is meaningful.
        self._nav_row = ActionRow(*buttons)

        # Sync disabled/label state here (not just in _update_page) so a
        # rebuild off the page-turn path (LeaderboardLayoutView.on_load,
        # any reload) reflects the current page instead of page one.
        self._sync_nav_state()
        self._nav_built_for = self._nav_inputs()

    def restore_nav_state(self, state: dict) -> None:
        """Restore the page index and rebuild the tree to match it.

        The base restores the cursor; a V2 view is its components, so the
        tree has to be recomposed against the restored page or the message
        would render page one under a nav row that reads page four.
        """
        super().restore_nav_state(state)
        if self.pages:
            self._recompose_page_tree()

    @_library_load
    async def on_load(self) -> None:
        """Fetch the current page, then rebuild the tree around it.

        The base does the fetch; a V2 view *is* its component tree, so a slot
        that arrives here empty leaves a "Loading..." card the recompose has
        to replace. Only recompose when something was fetched or what the tree
        is built from has changed (an instance override): this runs on every
        navigation edit, and an eager view usually has nothing to do.
        """
        self._take_refetch_request()
        if self._is_cursor_mode and self.pages:
            self._clamp_page()
        needs_recompose = (
            self._is_cursor_mode and self.pages and self.pages[self.current_page] is None
        )
        # Taken before the first await, so a click asking while this load runs
        # leaves its request for the next one.
        asked = self.__dict__.pop("_cascadeui_recompose_wanted", False)
        await super().on_load()
        # An on_return() can move the page after a pop rebuilt the view. A
        # page past the list is left alone: a load after super() may still grow it.
        moved = self.current_page != self._page_built_for and self.current_page < len(self.pages)
        if needs_recompose or asked or moved or self._tree_inputs() != self._tree_built_for:
            self._sync_nav_state()
            self._recompose_page_tree()

    async def _reload_for_composite(self) -> Optional[RenderOutcome]:
        """Reload for a region or collapsible, composing the page again.

        One drawn by a page callable or ``build_extra_items()`` is drawn when
        the page is composed, which a load skips while nothing the tree is
        built from has changed.
        """
        self.__dict__["_cascadeui_recompose_wanted"] = True
        return await super()._reload_for_composite()

    def _tree_inputs(self) -> tuple:
        """What the tree is composed from besides the page itself."""
        return (
            self._nav_inputs(),
            self.nav_inside_container,
            self.nav_divider,
            self.auto_exit_button,
        )

    def _check_setting(self, name: str, value) -> None:
        super()._check_setting(name, value)
        if name in _PAGE_ROOM_SETTINGS:
            self._check_pages_for_setting(name, value)

    def _check_pages_for_setting(self, name: str, value) -> None:
        """Size the given pages with ``name`` read as ``value``, beside the extras the render would lay out."""
        with self._trying_setting(name, value):
            extras = list(self._extra_items)
            self._match_auto_exit("paginated_exit", extras=extras)
            self._check_pages_fit(self.pages, extras=extras, setting=f"{name!r}, {value!r}")

    def _recompose_page_tree(self, *, rebuild_nav: bool = False) -> None:
        """Clear the tree and re-add page content, extras, and the back button.

        The single recompose sequence shared by ``on_load`` (cursor
        preload), ``restore_nav_state``, the page-turn render,
        ``_match_page_tree``, and ``LeaderboardLayoutView.on_load``.
        ``rebuild_nav=True`` re-runs ``_build_nav_buttons`` first, for
        callers whose page count may have changed since construction (the
        leaderboard, whose entries are fetched async in ``on_load``).
        ``_restore_navigation_artifacts`` re-adds the auto back button when
        ``push()`` injected one and is a no-op otherwise. A nav set gone
        stale (see ``_nav_inputs``) is rebuilt without being asked.
        """
        with self._tree_kept_on_raise():
            self.clear_items()
            if rebuild_nav or self._nav_is_stale():
                self._build_nav_buttons()
            self._compose_pagination_tree()
            self._match_auto_exit("paginated_exit", extras=self._extra_items)
            self._add_extra_items(self._page_named(), _LESS_PER_PAGE)
            self._restore_navigation_artifacts()
        self._tree_built_for = self._tree_inputs()
        self._page_built_for = self.current_page

    async def _render_page(self, *, previous_page: Optional[int] = None) -> Optional[RenderOutcome]:
        """Mutate nav in place, rebuild page content, preserve extra items.

        Removes only the current page-content children and re-adds new
        ones; the nav row and any ``build_extra_items``-registered items
        keep their identity across page turns.

        ``previous_page`` is the cursor value the caller moved away from, so
        a page turn whose edit never reached Discord can put it back. Rebuild
        callers leave it ``None``.
        """
        if not self.pages:
            return None

        # Cursor mode: load the target page before reading its content.
        # No-op for eager mode and for cached cursor pages.
        with self._render_scope() as began:
            await self._load_current_page()
        declined = await self._declined_late(began)
        if declined is not None:
            return declined

        # A stale nav set (the page count crossed jump_threshold, or an
        # override changed a button) is rebuilt by the recompose: syncing
        # only mutates the buttons that exist.
        if not self._nav_is_stale():
            self._sync_nav_state()
        self._recompose_page_tree()
        outcome = await self.refresh()
        self._rewind_page(previous_page)
        return outcome

    def _match_page_tree(self) -> None:
        # A V2 tree IS the content, so the restore rebuilds it or the next
        # refresh would ship the page the cursor no longer names.
        self._sync_nav_state()
        self._recompose_page_tree()

    async def _render_empty(self) -> Optional[RenderOutcome]:
        """Show the "No pages." card in place of the page the message had."""
        self._recompose_page_tree()
        return await self.refresh()
