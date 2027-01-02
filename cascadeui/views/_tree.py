# // ========================================( Modules )======================================== // #


import asyncio
import contextlib
import hashlib
import inspect
import io
import logging
import math
import time
from collections import OrderedDict
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import unquote, urlsplit

import discord
from discord import SeparatorSpacing
from discord.components import _component_factory
from discord.ui import ActionRow, Button, Container, DynamicItem
from discord.ui import File as UIFile
from discord.ui import Item, MediaGallery, Separator, TextDisplay, Thumbnail
from discord.ui.select import BaseSelect
from discord.utils import MISSING

from ..components.base import StatefulButton, _default_emoji
from ..state.store import _Unsure
from ..utils.deprecation import renamed_from
from ..utils.guards import _ACTION_ROW_MAX_ITEMS, _CUSTOM_ID_MAX_CHARS, _UNSET
from ..utils.hooks import await_maybe
from ..utils.identity import _added, _drop, _holds
from ..utils.responses import _rewound
from ._common import (
    _UNRESOLVED_REFERENCE_OUTCOME,
    _is_auto_exit,
    _landings_noted,
    _no_room,
    _no_room_item,
    _running_task,
)
from ._custom_ids import _face_of, item_signature

logger = logging.getLogger(__name__)

# How many recent button signatures a view remembers the numbers of.
_CUSTOM_ID_TOKEN_HISTORY = 256

# Discord's ceiling on the files one request carries: it refuses more, and
# discord.py sends more unchecked.
_MESSAGE_FILE_LIMIT = 10

# Where an edit with an attachments= list leaves a reference's file.
_UNLISTED = "have no file in this edit's attachments= list, which replaces the message's"


# // ========================================( Functions )======================================== // #


def _reference_of(item: Any) -> Optional[str]:
    """The ``attachment://`` reference an upload answers to, or ``None`` for anything else."""
    if isinstance(item, discord.File):
        return item.uri
    if isinstance(item, discord.Attachment):
        return f"attachment://{item.filename}"
    return None


def _upload_name(media: Any) -> Optional[str]:
    """The filename of the upload a fetched media item shows, or ``None`` for other media.

    A fetched message resolves an upload to a signed CDN URL and, when it
    carries components, lists no attachments of its own, so the name comes
    from that URL's path.
    """
    if getattr(media, "attachment_id", None) is None:
        return None
    return unquote(urlsplit(media.url).path.rsplit("/", 1)[-1])


def _frozen_copy(view_class: type, components, *, validate: bool):
    """Message ``components`` rebuilt into a stopped, disabled view, or ``None``.

    Three things keep the copy shippable:

    - Uploaded media (an item carrying ``attachment_id``) is re-pointed at
      ``attachment://<filename>``. A fetched message resolves it to a signed
      CDN URL, and discord.py serializes only that URL: a File component
      refuses it, and a gallery or thumbnail image breaks once the signature
      expires. The filename comes from that URL's path, because a components
      message lists no attachments of its own; Discord binds the reference
      back to the existing upload.
    - The copy runs placement validation when ``validate`` is set, the same
      check a view's own tree runs unless it sets ``validate_placement =
      False``. discord.py drops component types it does not recognize while
      rebuilding, which can leave a container empty. A copy with nothing
      interactive left needs no check: it has nothing to freeze, so no edit
      ships.
    - The copy is stopped, which keeps ``Message.edit`` from registering it
      with the view store.

    Rebuilding reads Discord's data rather than a view's own tree, so any
    failure skips the cosmetic edit instead of breaking the close that asked
    for it. It logs a warning naming ``view_class``, because the panel is
    then left up with controls that look live and no longer answer.
    """
    try:
        # from_message reads only the components.
        copy = view_class.from_message(SimpleNamespace(components=components), timeout=None)

        def pinned(media):
            name = _upload_name(media)
            return media if name is None else f"attachment://{name}"

        for item in copy.walk_children():
            if isinstance(item, (Thumbnail, UIFile)):
                item.media = pinned(item.media)
            elif isinstance(item, MediaGallery):
                for entry in item.items:
                    entry.media = pinned(entry.media)
        if copy._is_layout() and validate:
            from ._placement import validate_placement

            validate_placement(copy)
    except Exception as e:
        logger.warning(
            f"{view_class.__name__} could not freeze the panel on its message "
            f"({type(e).__name__}: {e}); no edit sent, so the panel stays unfrozen."
        )
        return None
    if not _TreeMixin._disable_items(copy):
        return None
    copy.stop()
    return copy


def _file_bytes(file: discord.File) -> Optional[bytes]:
    """The bytes ``file`` uploads, or ``None`` when they cannot be read.

    Read in one synchronous step, from where the upload starts, and left
    there. A path file a send closed is read from its path.
    """
    source = _rewound(file)
    try:
        source.reset(seek=True)
        data = source.fp.read()
        source.reset(seek=True)
    except Exception:
        return None
    finally:
        if source is not file and source.fp is not file.fp:
            source.close()
    return data if isinstance(data, bytes) else None


def _digest(data: Optional[bytes]) -> Optional[bytes]:
    return None if data is None else hashlib.blake2b(data, digest_size=16).digest()


def _caller_entry(file: discord.File, compared: bool) -> tuple:
    """The upload record's entry for a file a caller passed: a copy, and its digest if ``compared``.

    A later edit that owes the view's files uploads it again, from this copy:
    the caller's own stream may be closed by then (aiohttp 3.11 closes one it
    writes) or refilled with something else. The digest is taken only where
    ``get_files()`` names the same reference, the one case an edit compares it.
    """
    data = _file_bytes(file)
    return _copy_of(file, data), _digest(data) if compared else None, False


def _copy_of(file: discord.File, data: Optional[bytes]) -> discord.File:
    """A ``discord.File`` of its own over ``data``, named as ``file`` is.

    Every upload reads its own stream. Two edits in flight would otherwise
    read one, each moving the other's place in it, and both would upload
    the wrong bytes.
    """
    if data is None:
        return _rewound(file)
    return discord.File(
        io.BytesIO(data), filename=file.filename, spoiler=file.spoiler, description=file.description
    )


def _with_own_files(kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of edit keywords held to be sent later, each ``discord.File`` read into its own.

    A stalled answer sent again, a render held for a replay, and a closed
    view's last render all ship after the caller's code has moved on. By
    then the caller may have sent the File again, which closes its stream
    on aiohttp 3.11, or refilled it, and the held edit would fail or upload
    the new bytes.
    """
    held = dict(kwargs)
    files = held.get("attachments")
    if files:
        held["attachments"] = [
            _copy_of(f, _file_bytes(f)) if isinstance(f, discord.File) else f for f in files
        ]
    return held


# // ========================================( Classes )======================================== // #


# The least time between two tries of a redraw that failed, for actions that change nothing.
_RETRY_SECONDS = 5.0

# How often an edit about to be sent again looks whether another task's build is done.
_BUILD_CHECK_SECONDS = 0.05


def _same_selection(first: Any, second: Any) -> bool:
    """Whether two selections are known and equal, as the store's change check compares them."""
    if first is _UNSET or second is _UNSET:
        return False
    try:
        return bool(first is second or first == second)
    except Exception:
        return False


class _TreeBuild:
    """One build's record for :meth:`_TreeMixin._tree_kept_on_raise`."""

    __slots__ = ("task", "before", "changed_elsewhere", "selection")

    def __init__(self):
        self.task: Optional[asyncio.Task] = None
        # What state_selector() returned before the build read anything.
        self.selection: Any = _UNSET
        # The top-level items just before this build first changed the tree.
        self.before: Optional[list] = None
        # Whether another task changed the tree after that.
        self.changed_elsewhere = False


# // ========================================( Mixin )======================================== // #


class _TreeMixin:
    """A stateful view's component tree.

    Holds clearing and rebuilding the tree, generated custom_ids, the render
    digest, the files its ``attachment://`` references name, freezing
    controls at a close, the placement check, and the Exit button helpers.
    """

    # The number of the newest tree sent to Discord (:meth:`_note_tree_sent`).
    _trees_sent: int = 0
    # The page, tab, or step a pattern's tree was last drawn for, written as it is
    # drawn: the cursor moves first, while the tree still shows the page left.
    _drawn_at: int = 0

    # // ==================( Components )================== // #

    def clear_items(self):
        """Override that preserves ``_view`` on old items during rebuilds.

        discord.py's ``clear_items()`` calls ``_update_view(None)`` on every
        child (recursively for V2 Containers/ActionRows).  Those items are
        still registered in the ``ViewStore`` dispatch table.  During the
        async gap between ``build_ui()`` and ``message.edit()`` completing,
        any pending interaction finds the old item but sees ``_view is None``
        and is discarded with a "View interaction referencing unknown view"
        warning.

        This override restores ``_view`` on old items so they remain
        routable until ``add_view()`` snapshot-diffs them out of the
        dispatch table.  Only activates after the view has been sent
        (``_message`` is set); constructor-time ``clear_items()`` calls
        are unaffected.
        """
        self._note_tree_change()
        old_children = list(self._children) if self._message else []
        result = super().clear_items()
        for child in old_children:
            child._update_view(self)
        from ..tracing import is_viewstore_trace_enabled

        if self._message and is_viewstore_trace_enabled() and logger.isEnabledFor(logging.DEBUG):
            try:
                summary = []
                for c in old_children:
                    items = list(c.walk_children()) if hasattr(c, "walk_children") else [c]
                    for it in items:
                        if hasattr(it, "_provided_custom_id"):
                            summary.append(
                                f"{type(it).__name__}(id={id(it):x}, "
                                f"cid={getattr(it, 'custom_id', None)!r}, "
                                f"label={getattr(it, 'label', None)!r}, "
                                f"_view_was={'None' if it._view is None else 'set'})"
                            )
                logger.debug(
                    f"[viewstore-trace] clear_items view={self.id[:8]} "
                    f"cls={type(self).__name__} restored={len(summary)} :: " + "; ".join(summary)
                )
            except Exception as e:
                logger.debug(f"[viewstore-trace] clear_items trace failed: {e}")
        return result

    def _put_children(self, children: list[Item]) -> None:
        """Make ``children`` this view's top-level items, in order."""
        self.clear_items()
        for item in children:
            self.add_item(item)

    def _place_of(self, items: list) -> Optional[int]:
        """Where the first of ``items`` stands among the view's top-level items, or ``None``."""
        return next((i for i, child in enumerate(self._children) if _holds(items, child)), None)

    def _move_to(self, items: list, at: Optional[int]) -> None:
        """Put ``items``, in their order, back at the place ``_place_of()`` read for the ones they replaced.

        discord.py draws a V1 row in the order of the view's items, so a set
        of buttons removed and added again would otherwise stand behind an
        item that stood after it.
        """
        if at is None:
            return
        rest = [child for child in self._children if not _holds(items, child)]
        self._children[:] = [*rest[:at], *items, *rest[at:]]

    def _overrides_load(self) -> bool:
        """Whether user code runs before a pattern's load and may change what the hooks read.

        An ``on_load()`` override does, and so does an ``on_return()``
        override, which runs after a pop rebuilt the view and before its load.
        """
        from ._navigation import _NavigationMixin
        from .base import _is_library_load

        for klass in type(self).__mro__:
            load = klass.__dict__.get("on_load")
            if load is not None:
                if not _is_library_load(load):
                    return True
                break
        return getattr(type(self), "on_return", None) is not _NavigationMixin.on_return

    def _note_drawn(self) -> None:
        """Record what a pattern's draw shows, for :meth:`_redraw_if_changed`."""
        if self._overrides_load():
            self._last_drawn = self._shown_digest()

    async def _redraw_if_changed(self, draw) -> None:
        """Draw again after an ``on_load()`` override, keeping the draw only when it shows something new.

        A pattern that draws when it is constructed calls this from its load,
        which runs after the override, so a hook reading what the override
        loaded draws it. A draw that shows what the last one did puts the tree
        back as it was, keeping an item the override added.
        """
        if not self._overrides_load():
            return
        before = list(self.children)
        last = getattr(self, "_last_drawn", None)
        await await_maybe(draw())
        if last is not None and self._last_drawn == last:
            self._put_children(before)

    def add_item(self, item: Item):
        """Add a top-level item, telling a build open on this view of the change.

        Raises:
            TypeError: ``item`` is not a component. A coroutine, which an
                ``async def`` build hook returns, is named by its function.
        """
        if not isinstance(item, Item):
            # discord.py's V1 view reads item._is_v2() first, so a non-item
            # would raise AttributeError naming neither the item nor the hook.
            if inspect.iscoroutine(item):
                name = item.__qualname__
                item.close()
                raise TypeError(
                    f"expected Item not coroutine: {name}() is an async def, so it returned a "
                    f"coroutine where a component belongs.\n  Fix: keep {name} a plain def; "
                    f"load what it reads in on_load() and read it here."
                )
            raise TypeError(f"expected Item not {type(item).__name__}")
        self._note_tree_change()
        return super().add_item(item)

    def remove_item(self, item: Item):
        """Remove a top-level item, telling a build open on this view of the change."""
        self._note_tree_change()
        return super().remove_item(item)

    @contextlib.contextmanager
    def _extras_room(self, beside: str, extras: Optional[list] = None, fix: Optional[str] = None):
        """Name ``build_extra_items()`` when its items leave the message no room.

        ``beside`` names what the pattern drew before them ("page 2 and its
        buttons"); ``extras`` is the list a rebuild puts back, or ``None``
        while the hook itself runs. The refusal stays a ``ValueError``.
        """
        held = getattr(self, "total_components", None)
        try:
            yield
        except ValueError as error:
            item = _no_room_item(error)
            if item is None:
                raise
            message = self._extras_no_room_message(
                item, beside, held, extras, fix or "split the content across more than one message"
            )
            raise _no_room(message, item) from error

    def _snapshot_extras(
        self, beside: str, fix: Optional[str] = None, exit_id: Optional[str] = None
    ) -> list:
        """Run ``build_extra_items()`` and add the auto Exit, keeping what they add.

        The Exit is added under ``exit_id`` when one is given. The kept items
        are put back after every rebuild of the pattern's own controls;
        ``beside`` and ``fix`` word a refusal as for :meth:`_run_extras_hook`.
        Returns the children as they stood before.
        """
        before = list(self.children)
        self._run_extras_hook(beside, fix)
        if exit_id is not None and self.auto_exit_button:
            self._add_auto_exit_button(exit_id)
        self._extra_items = _added(self.children, before)
        return before

    def _composite_changes(self, *, extras: bool = False) -> int:
        """How many times a composite this view drew has changed what it shows.

        ``extras`` counts the ones ``build_extra_items()`` drew, else the rest
        (a page callable's, a leaderboard header's). A pattern keeps the count
        it drew at beside what it kept, and draws again once they differ.
        """
        name = "_cascadeui_extras_changes" if extras else "_cascadeui_changes"
        return self.__dict__.get(name, 0)

    def _run_extras_hook(self, beside: str, fix: Optional[str] = None) -> None:
        """Run ``build_extra_items()``, naming it when what it adds does not fit.

        It runs as the view's render, so a ``Collapsible`` or ``PaginatedRegion``
        it makes takes the state of the one it replaces, and each one it draws is
        noted as the hook's, so a click on it runs the hook again.
        """
        from ..theming.context import theme_context

        self.__dict__["_cascadeui_drawing_extras"] = True
        # Read before the hook: a change made while it runs draws it again.
        drawn_at = self._composite_changes(extras=True)
        try:
            with (
                theme_context(self._render_theme(), view=self, keeps=True),
                self._extras_room(beside, fix=fix),
            ):
                self.build_extra_items()
        finally:
            self.__dict__.pop("_cascadeui_drawing_extras", None)
        self._extras_drawn_at = drawn_at

    def _extras_changed(self) -> bool:
        """Whether a composite ``build_extra_items()`` drew has changed since the hook ran."""
        return self._composite_changes(extras=True) != self.__dict__.get("_extras_drawn_at", 0)

    def _add_extra_items(self, beside: str, fix: Optional[str] = None) -> None:
        """Put back the ``build_extra_items()`` items a rebuild cleared.

        Once a composite the hook drew has changed (a click on it, or
        ``expand()`` from a callback), the hook runs again in their place: the
        items kept from ``__init__`` show the composite as it was before. The
        auto Exit button the pattern adds after the hook keeps its place
        behind what the hook adds.
        """
        if self._extras_changed():
            exits = [extra for extra in self._extra_items if _is_auto_exit(extra)]
            before = list(self.children)
            self._run_extras_hook(beside, fix)
            for extra in exits:
                self.add_item(extra)
            self._extra_items = _added(self.children, before)
            return
        extras = self._extra_items
        with self._extras_room(beside, extras, fix):
            for extra in extras:
                self.add_item(extra)

    def _note_tree_change(self) -> None:
        """Tell the builds open on this view that the tree is changing."""
        builds = self.__dict__.get("_tree_builds")
        if not builds:
            return
        task = _running_task()
        for build in builds:
            if build.task is task:
                if build.before is None:
                    build.before = list(self.children)
            elif build.before is not None:
                build.changed_elsewhere = True

    def _tree_build(self) -> _TreeBuild:
        """A record that carries one build across two :meth:`_tree_kept_on_raise` blocks."""
        return _TreeBuild()

    def _read_state_selection(self) -> Any:
        """What ``state_selector()`` returns now; ``_UNSET`` without one, or when it raises."""
        selector = None if self._hears_nothing() else self._build_selector()
        if selector is None:
            return _UNSET
        try:
            return selector(self.state_store.state)
        except Exception:
            # The dispatch that reads it next reports it.
            return _UNSET

    def _recheck_state_selection(self, read: Any) -> None:
        """Forget the selection the store holds for this view unless it is ``read``.

        The store skips an action whose selection is the one it holds: that of
        the last action heard, or of the view as it was made. A draw or load
        begun on another, or a tree sent beside another, may leave the message
        on a value the store knows nothing of, so the next action the view
        hears redraws it. Only an action heard records one to skip by, so a
        check here can cost one redraw more and never skips one.
        """
        held = self.state_store._last_selected.get(self.id, _UNSET)
        if isinstance(held, _Unsure):
            held = held.selection
        if held is not _UNSET and not _same_selection(held, read):
            self.state_store._note_selected(self.id, _UNSET)

    def _forget_state_selection(self, error: BaseException) -> None:
        """Have a later action redraw the view, whose draw or edit ended in ``error``.

        Not after a refusal below 500 (a 403, an expired token), which comes
        back on every try: trying at each action would spend the bot's
        allowance of invalid requests, so such a view waits for its next
        change. A 429 is sent again by the library once its window ends.

        An action that changed nothing asks again only after
        ``_RETRY_SECONDS``, so a failing database is not asked by every open
        panel at every action.
        """
        if not (isinstance(error, discord.HTTPException) and error.status in range(400, 500)):
            self.state_store._doubt_selected(self.id, skip_for=_RETRY_SECONDS)

    @contextlib.contextmanager
    def _state_selection_watched(self):
        """Check the selection the block began with at its end, or forget it when the block raises.

        For a build that reads the state and awaits before the tree is touched, or
        that makes the embed a V1 view shows: the value it drew can have changed, and
        changed back, by the time it is sent. One that raised after an edit of it
        landed has nothing to draw again.
        """
        read = self._read_state_selection()
        with _landings_noted() as landed:
            try:
                yield
            except GeneratorExit:
                # A destroyed coroutine runs no cleanup (utils.tasks._destroyed).
                raise
            except BaseException as error:
                if not any(view is self for view in landed):
                    self._forget_state_selection(error)
                raise
            else:
                self._recheck_state_selection(read)

    async def _wait_out_builds(self) -> None:
        """Wait while another task is part way through building the tree, at most ``edit_timeout`` when set.

        For an edit about to be sent again: a build user code runs in a task of its
        own is no turn or render of the library's, and nothing else tells of it.
        """
        task = _running_task()
        bound = self.edit_timeout
        until = math.inf if bound is None else time.monotonic() + bound
        while time.monotonic() < until and any(
            build.task is not task for build in self.__dict__.get("_tree_builds", ())
        ):
            await asyncio.sleep(_BUILD_CHECK_SECONDS)

    @contextlib.contextmanager
    def _tree_kept_on_raise(self, build: Optional[_TreeBuild] = None):
        """Undo the block's own changes to the tree when it raises.

        A build clears the tree and then adds to it, so a raise part way
        leaves the items added so far: a valid tree, which the next freeze
        or bare render would ship as the cut-short panel. On a raise the tree
        goes back to what it was just before the block first changed it. A
        block that changed nothing puts nothing back, and neither does one
        whose tree another task changed since: the tree then holds that
        task's render. ``build`` (a :meth:`_tree_build`) carries one build
        across two blocks, the sync build_ui wrapper's call and the coroutine
        it returned.

        The library's draws pass here, and the loads and page fetches whose
        data a later draw shows, so the selection each began with is checked
        here too (:meth:`_recheck_state_selection`).
        """
        if build is None:
            build = _TreeBuild()
        if build.selection is _UNSET:
            build.selection = self._read_state_selection()
        build.task = _running_task()
        builds = self.__dict__.setdefault("_tree_builds", [])
        builds.append(build)
        try:
            yield
        except GeneratorExit:
            # A destroyed coroutine runs no cleanup (utils.tasks._destroyed).
            raise
        except BaseException as error:
            self._forget_state_selection(error)
            if build.before is not None and not build.changed_elsewhere:
                self._put_children(build.before)
            raise
        else:
            self._recheck_state_selection(build.selection)
        finally:
            _drop(builds, build)

    def clear_row(self, row: int):
        """Remove all components on the given row number.

        Useful for dynamically rebuilding a specific section of the view
        without affecting other rows.
        """
        for item in [c for c in self.children if getattr(c, "row", None) == row]:
            self.remove_item(item)

    async def _draw_if_empty(self) -> bool:
        """Draw a V2 view's tree from ``build_ui()`` when nothing has drawn it yet.

        A V2 message is its components, so a first render with an empty tree
        posts nothing Discord accepts. A view whose ``__init__``,
        ``on_load()``, and ``seed_initial_state()`` never called its
        ``build_ui()`` is drawn here, as a V1 view's first send takes its
        content from ``build_ui()``. A view with no ``build_ui()`` is left as
        it is, for the placement check to refuse. A tree holding only the
        automatic Back button counts as empty: a push or pop adds it before
        the first draw, and the render seam puts it back below what
        ``build_ui()`` drew. Returns whether it drew.
        """
        back = getattr(self, "_auto_back_item", None)
        if not self._is_layout() or any(child is not back for child in self.children):
            return False
        build = getattr(self, "build_ui", None)
        if build is None:
            return False
        if self.children:
            self.remove_item(back)
        await await_maybe(build())
        return True

    def _build_ui_sync(self) -> None:
        """Run ``build_ui`` from a caller that cannot await it.

        Three patterns compose their tree in ``__init__`` -- a synchronous
        frame with no way to resolve a coroutine. An async ``build_ui``
        there would run nothing: the class would construct with an empty tree,
        and the only signal would be a "never awaited" warning that most bots
        never surface. The mistake would then arrive as a placement error at
        send naming "no top-level components", which describes the symptom
        and points nowhere near the cause.

        Checks the result rather than the function, so an object with an
        async ``__call__`` and a ``partial`` around one are caught too.
        """
        result = self.build_ui()
        if not inspect.isawaitable(result):
            return
        # Closed before reporting, or a "never awaited" warning reads as a
        # second fault. The theme wrapper may hold a second coroutine (from a
        # build_ui that returns one), found by shape in its frame, not by name.
        pending = [result]
        frame = getattr(result, "cr_frame", None)
        if frame is not None:
            pending.extend(v for v in frame.f_locals.values() if inspect.isawaitable(v))
        for item in pending:
            close = getattr(item, "close", None)
            if callable(close):
                close()
        raise TypeError(
            f"{type(self).__name__} composes its component tree in __init__, which "
            f"cannot await, so build_ui must be synchronous here; it returned "
            f"{type(result).__name__}."
            f"\n  Fix: keep build_ui a plain def and move the async work into "
            f"on_load(), which the library awaits before every render."
        )

    def _apply_theme_defaults(self) -> None:
        """Resolve theme-managed accents and spacing against the view's live theme.

        ``card()`` / ``stats_card()`` mark the Containers they build
        without an explicit ``color=``, and ``divider()`` / ``gap()`` the
        Separators they build without ``large=``; this resolver stamps the
        view theme's ``accent_colour`` onto every marked top-level Container
        and its ``separator_spacing`` onto every marked Separator in the
        tree. Runs at the same seams as ``_check_placement`` (initial send,
        refresh, navigation edit), so a marked item renders themed no
        matter where its tree was built (page pre-builds, ``on_load``,
        formatters, module-level helpers), and a runtime theme change
        re-resolves on the next refresh. Explicit values are never
        marked, so they always win. V1 views hold no Containers and
        fall through untouched.
        """
        theme = self.get_theme()
        if theme is None:
            return
        accent = theme.get_style("accent_colour")
        for child in self.children:
            if isinstance(child, Container) and getattr(child, "_cascadeui_theme_accent", False):
                child.accent_color = accent
        # divider() and gap() built with large=None, anywhere in the tree.
        if not self._is_layout():
            return
        spacing = (
            SeparatorSpacing.large
            if theme.get_style("separator_spacing") == "large"
            else SeparatorSpacing.small
        )
        for item in self.walk_children():
            if isinstance(item, Separator) and getattr(item, "_cascadeui_theme_spacing", False):
                item.spacing = spacing

    # // ==================( Custom IDs )================== // #

    @staticmethod
    def _fit_custom_id(anchor: str) -> str:
        """Bring a generated anchor under Discord's 100-character cap.

        A qualname from a factory closure plus an 80-character label can
        overrun the cap on its own. Raising is not an option here (this
        runs inside every ``build_ui`` and a rebuild must not fail on a
        label the user is allowed to set), so the overflow is folded into
        a digest of the full anchor instead. Deterministic within a
        process, which is all the dispatch table needs; these ids are
        per-instance and never expected to survive a restart.
        """
        if len(anchor) <= _CUSTOM_ID_MAX_CHARS:
            return anchor
        digest = hashlib.blake2s(anchor.encode(), digest_size=6).hexdigest()
        return f"{anchor[: _CUSTOM_ID_MAX_CHARS - len(digest) - 1]}~{digest}"

    def _stabilize_custom_ids(self):
        """Rewrite auto-generated ``custom_id`` values on interactive items.

        discord.py assigns ``custom_id = os.urandom(16).hex()`` to any
        Button or Select constructed without an explicit ``custom_id=``.
        Every ``build_ui()`` rebuild produces fresh UUIDs, so the
        ``ViewStore`` dispatch table churns on every edit. During the
        async gap between the component rebuild and ``message.edit()``
        completing, a user click carrying an older ``custom_id`` is
        routed to an item the store has already evicted, triggering the
        "View interaction referencing unknown view" warning and a
        silently discarded click.

        This method runs at the ``__init_subclass__`` wrapper around
        ``build_ui`` (covers views whose rebuild routes through
        ``build_ui``), and at every render seam: the send, a push or pop
        destination's edit, and the top of :meth:`refresh`. The seams cover
        trees built elsewhere -- in ``on_load`` or ``__init__``, and the
        pattern rebuild paths that bypass ``build_ui`` (tab switches,
        paginated page flips, wizard/form step advances, menu category
        changes).

        Each auto-generated id is rewritten to a deterministic anchor built
        from the item's label and a number standing for what a click on it
        would do (see :meth:`_custom_id_token`):

        - **Unique content** gets a content-only id, which stays put when
          conditional rendering shifts the item's tree position (an alert
          row appearing above the action row).
        - **Colliding content** (items that look the same and would do the
          same thing, like the empty cells of a board whose callback reads
          the clicked cell) adds tree coordinates. A cell whose label
          changes gets a new id; its neighbors keep theirs.

        A click sent from the previous render therefore reaches a button
        only when that button looks the same and would do the same thing.
        When a list shifts or a page turns, a row's button acts on a
        different target, so its id changes and the stale click is
        dropped instead of acting on the row that took its place.

        The page drawn is part of what a click does (:meth:`_id_page`), since
        a callback can read it: a button or select that looks the same on
        every page gets an id for each, one object kept across pages
        included. A first page counts for nothing, so a view that never turns
        one has the ids it would have without this.

        Items with ``_provided_custom_id = True`` (user passed
        ``custom_id=`` explicitly) are skipped -- the escape hatch wins.
        The exception is an id a builder composed from a position
        (``choice_row``, and ``button_row`` / ``tab_nav`` given a base):
        outside a persistent view it is derived like an auto-generated one.
        """
        prefix = self.id[:8]
        drawn = self._pages(drawn=True)

        # (item, content key, top-level index, walk position) for every
        # interactive item with a generated custom_id.
        entries: list[tuple[Any, str, int, int]] = []
        # Ids already on the tree: a caller's own, and those an earlier pass
        # assigned before more items were added (in on_load, after build_ui).
        taken: set = set()
        placed: list = []
        for container_idx, top in enumerate(self._children):
            if hasattr(top, "walk_children"):
                inner = list(top.walk_children())
            else:
                inner = [top]
            for pos, item in enumerate(inner):
                page = self._id_page(item, drawn)
                # Settled here already, it is written again only once the page turns.
                if (
                    item._cascadeui_id_page == page
                    if self._settled_id(item)
                    else not self._derives_custom_id(item)
                ):
                    if isinstance(item, (Button, BaseSelect)) and item._provided_custom_id:
                        taken.add(item.custom_id)
                        if getattr(item, "_cascadeui_known_by_place", False) is True:
                            placed.append(item)
                    continue
                callback = getattr(item, "original_callback", None)
                # A partial or any other callable object carries no
                # __qualname__, and this runs inside every build_ui.
                callback_name = getattr(callback, "__qualname__", None) or "none"
                label = getattr(item, "label", "") or ""
                content_key = f"{callback_name}#{self._custom_id_token(item, page)}:{label}"
                item._cascadeui_id_page = page
                entries.append((item, content_key, container_idx, pos))

        # Count content-key collisions. Unique keys get content-only ids;
        # collisions use position as the disambiguator so label mutations
        # on one cell do not shift the ids of its neighbors.
        key_counts: dict[str, int] = {}
        for _, ck, _, _ in entries:
            key_counts[ck] = key_counts.get(ck, 0) + 1

        from ..tracing import is_viewstore_trace_enabled

        trace_on = is_viewstore_trace_enabled() and logger.isEnabledFor(logging.DEBUG)
        assigned: list[str] = []
        for item, ck, c_idx, p_idx in entries:
            anchor = self._fit_custom_id(f"{prefix}:{ck}")
            if key_counts[ck] > 1 or anchor in taken:
                anchor = self._fit_custom_id(f"{prefix}:{ck}@{c_idx}.{p_idx}")
            item.custom_id = anchor
            # Assigning sets discord.py's _provided_custom_id, so a persistent
            # view's missing-id check reads this mark instead. The ids anchor on
            # self.id: stable across rebuilds, not across a restart.
            item._cascadeui_stabilized = anchor
            if trace_on:
                assigned.append(f"{type(item).__name__}({id(item):x})={item.custom_id}")
        if assigned:
            logger.debug(
                f"[viewstore-trace] _stabilize_custom_ids view={self.id[:8]} "
                f"cls={type(self).__name__} :: " + "; ".join(assigned)
            )
        if self._persistent and placed:
            self._note_placed(placed, drawn)

    def _note_placed(self, buttons: list, drawn: frozenset) -> None:
        """Record what each button known by its place does under the face it shows now.

        A count in a label changes the face and not the button, while a page
        can put another entry in its place (:meth:`_place_refusal`). Buttons
        of one row that would do the same thing are told apart by their faces
        alone, so theirs say nothing.
        """
        faces = self.__dict__.setdefault("_cascadeui_placed", OrderedDict())
        does = [item_signature(button) for button in buttons]
        for button, act in zip(buttons, does):
            face = (button.custom_id, _face_of(button))
            faces[face] = (act, drawn) if does.count(act) == 1 else None
            faces.move_to_end(face)
        while len(faces) > _CUSTOM_ID_TOKEN_HISTORY:
            faces.popitem(last=False)

    def _same_under(self, button, face: str) -> bool:
        """Whether ``button`` did under ``face`` what it does under the one it shows now."""
        faces = self.__dict__.get("_cascadeui_placed") or {}
        now = faces.get((button.custom_id, _face_of(button)))
        return now is not None and faces.get((button.custom_id, face)) == now

    def _derives_custom_id(self, item) -> bool:
        """Whether :meth:`_stabilize_custom_ids` writes ``item``'s custom_id.

        Only Buttons and Selects carry a real custom_id; every Item sets
        ``_provided_custom_id``, so a hasattr test would take display items
        too. A caller's own id is kept, except one a builder composed from a
        position, which outside a persistent view (whose ids must survive a
        restart) is derived like a generated one. Link and premium buttons
        carry a url or sku_id and never a custom_id: Discord refuses a button
        with a custom_id beside either.
        """
        if not isinstance(item, (Button, BaseSelect)):
            return False
        if item._provided_custom_id and (
            self._persistent or not getattr(item, "_cascadeui_composed_id", False)
        ):
            return False
        return getattr(item, "url", None) is None and getattr(item, "sku_id", None) is None

    @staticmethod
    def _settled_id(item) -> bool:
        """Whether ``item``'s custom_id is one :meth:`_stabilize_custom_ids` wrote, not set since."""
        settled = getattr(item, "_cascadeui_stabilized", None)
        return isinstance(settled, str) and settled == item.custom_id

    def _page_held(self) -> int:
        """The page, tab, or step a callback reads now, ahead of the tree while the next one loads."""
        return self._drawn_at

    def _pages(self, *, drawn: bool) -> frozenset:
        """Each page past its first, the view's own and each region's: as ``drawn``, or as held now."""
        pages = {None: self._drawn_at if drawn else self._page_held()}
        for slot, composite in (self.__dict__.get("_cascadeui_composites") or {}).items():
            if hasattr(composite, "_page_drawn"):
                pages[slot] = composite._page_drawn if drawn else composite._page_held()
        # V1 PaginationControls hold their page themselves, behind their buttons.
        pagers: list = []
        for child in self._children:
            pager = getattr(child, "_cascadeui_controls", None)
            if pager is not None and not _holds(pagers, pager):
                pagers.append(pager)
                pages["pager", len(pagers)] = pager.current_page
        return frozenset((name, page) for name, page in pages.items() if page)

    @staticmethod
    def _id_page(item, drawn: frozenset) -> frozenset:
        """The pages ``item``'s generated id counts: ``drawn``, or none where a click does the same on each.

        That is a Back or Exit button; V1 ``PaginationControls``, whose Next
        is clicked again before the last turn shows; and a control of a
        builder that was given a ``custom_id``.
        """
        same = (
            getattr(item, "_cascadeui_way_out", False) is True
            or getattr(item, "_cascadeui_named", False) is True
            or getattr(item, "_cascadeui_controls", None) is not None
        )
        return frozenset() if same else drawn

    def _from_another_page(self, item, interaction) -> bool:
        """Whether a click on ``item`` was made on another page than the one its callback would read.

        The page moves before it is drawn, so this holds from the start of a
        turn whose data is still loading. discord.py finds the control by the
        id the person's screen carried, and one kept across pages is the same
        object under a new id, so the id the click sent is compared as well.
        """
        if not self._settled_id(item):
            return False
        data = getattr(interaction, "data", None)
        sent = data.get("custom_id") if isinstance(data, dict) else None
        return (isinstance(sent, str) and sent != item.custom_id) or (
            item._cascadeui_id_page != self._id_page(item, self._pages(drawn=False))
        )

    def _acts_on_page(self, item) -> frozenset:
        """The pages a prompt opened from ``item`` is about, for :meth:`_page_replaced`."""
        named = not self._persistent and item._provided_custom_id and not self._settled_id(item)
        return frozenset() if named else self._id_page(item, self._pages(drawn=False))

    def _page_replaced(self, item, page: frozenset) -> bool:
        """Whether the view left ``page`` for one where the same control stands, acting on that one.

        A control whose callback carries its entry is another control on the
        next page, so its own answer still applies.
        """
        if self._acts_on_page(item) == page:
            return False
        label, does = getattr(item, "label", None), item_signature(item)
        return any(
            child is item
            or (getattr(child, "label", None) == label and item_signature(child) == does)
            for child in self.walk_children()
            if isinstance(child, (Button, BaseSelect))
        )

    def _custom_id_token(self, item, page: frozenset = frozenset()) -> int:
        """The number standing for what a click on ``item`` would do, drawn on ``page``.

        Items with equal signatures (:func:`item_signature`) on one page get
        the same number, in this render and later ones, so an id survives a
        rebuild exactly when the button would still do the same thing. A signature
        seen for the first time takes the next unused number; numbers are
        never reused, so a button that returns after dropping out of the
        remembered history gets a new id rather than an old one.
        """
        tokens = self._custom_id_tokens
        signature = (item_signature(item), page)
        token = tokens.get(signature)
        if token is not None:
            tokens.move_to_end(signature)
            return token
        token = tokens[signature] = self._custom_id_token_next
        self._custom_id_token_next += 1
        if len(tokens) > _CUSTOM_ID_TOKEN_HISTORY:
            tokens.popitem(last=False)
        return token

    # // ==================( Digest )================== // #

    def _compute_tree_digest(
        self, *, ignore_disabled: bool = False, ignore_ids: bool = False
    ) -> int:
        """Return a structural hash of the rendered component tree.

        The digest captures only the fields Discord compares server-side
        when an edit is applied: ``custom_id``, ``label``, ``style``,
        ``disabled``, ``url``, ``placeholder``, emoji string form,
        (for ``TextDisplay``/``Container`` items) the visible text,
        (for ``MediaGallery``/``Thumbnail``/``File`` items) the media
        URL plus its description/spoiler flags, (for ``Separator``)
        spacing and visibility, and (for buttons and selects) the
        cardinality, the premium ``sku_id``, the full option state, an
        entity select's ``default_values``, and a ``ChannelSelect``'s
        ``channel_types``.
        Anything else (internal python ids, callback identity, ephemeral
        view back-references) is deliberately excluded. Two views that
        would render identical bytes on the wire must produce the same
        digest, and two views that differ in any user-visible way must
        not. ``TestRenderDigestWireCoverage`` holds that second promise to
        the serializer: it derives each type's field set from
        ``to_component_dict`` rather than from this list, so a field
        discord.py adds later fails there instead of silently skipping a
        render.

        Used by :meth:`refresh` to short-circuit the REST ``message.edit``
        call when the tree has not changed since the last send or refresh.
        Saves a Discord API round-trip and relieves rate-limit pressure
        on channels where many subscribers react to
        the same action (every Battleship shot wakes all 4 player views;
        3 of them render identical trees).

        O(n) in number of walkable items. Cheap tuple hashing dominates,
        no ``repr`` calls, no string concatenation in the hot path.

        ``ignore_disabled=True`` leaves ``disabled`` out, for the one caller
        asking whether content changed rather than whether a render is
        owed: the restore baseline in :meth:`_teardown_edit_target`, where a
        freeze is not new content.

        ``ignore_ids=True`` leaves component and custom ids out, for the V2
        mention rules, which follow what the message shows: ids are
        normalized only when a render ships, so a tree compared before that
        would otherwise differ from the same tree compared after.
        """
        full, shown = self._tree_digests(ignore_disabled=ignore_disabled)
        return shown if ignore_ids else full

    def _tree_digests(
        self,
        *,
        ignore_disabled: bool = False,
        items: Optional[List[Any]] = None,
        walk: Optional[Iterable[Any]] = None,
    ) -> Tuple[int, int]:
        """Digest the tree once, returning ``(full, shown)``; see :meth:`_compute_tree_digest`.

        ``shown`` leaves component and custom ids out and ``full`` adds them,
        so one walk answers both the render skip and the V2 mention rules.
        Each walked item is appended to ``items`` when it is given, for a
        caller that marks the items it is about to send. ``walk`` stands in
        for the tree's own items; ``()`` digests a tree with none.
        """
        parts: list = []
        ids: list = []
        for item in self.walk_children() if walk is None else walk:
            if items is not None:
                items.append(item)
            if isinstance(item, DynamicItem):
                # A dynamic button serializes as the item it wraps, which is
                # where its label, style, and disabled state live.
                item = item.item
            # ``id`` is wire-visible on every component type, so it rides the
            # walk rather than each per-type branch. Without it a rebuild that
            # renumbers nodes and changes nothing else hashes identically and
            # refresh() skips the edit, leaving Discord holding the old ids.
            ids.append(getattr(item, "id", None))
            # Typed branches come before the ``custom_id`` catch-all: which
            # classes carry one is discord.py's to change, and a display item
            # that gained one would otherwise be hashed as a button.
            if isinstance(item, TextDisplay):
                parts.append(("t", item.content))
            # Container accents are wire-visible: a theme change that only
            # recolors marked cards must produce a new digest so the
            # re-render ships.
            elif isinstance(item, Container):
                # discord.py types this Optional[Union[Colour, int]] and
                # stores an int verbatim, so both spellings arrive here from
                # a Container the caller built without a builder. Hashing
                # the int form of each keeps one colour to one digest.
                accent = item.accent_color
                if isinstance(accent, discord.Colour):
                    accent = accent.value
                parts.append(("c", accent, item.spoiler))
            # Media-carrying items: the URL is the wire-visible state. A
            # rebuild that swaps only a banner or avatar URL must change
            # the digest, or refresh() short-circuits and the stale image
            # stays on screen.
            elif isinstance(item, MediaGallery):
                parts.append(
                    ("g", tuple((g.media.url, g.description, g.spoiler) for g in item.items))
                )
            elif isinstance(item, Thumbnail):
                parts.append(("th", item.media.url, item.description, item.spoiler))
            elif isinstance(item, UIFile):
                parts.append(("f", item.media.url, item.spoiler))
            # A Separator's spacing and visibility are on the wire, so adding,
            # removing, or resizing one changes what renders.
            elif isinstance(item, Separator):
                parts.append(("s", getattr(item.spacing, "value", item.spacing), item.visible))
            # Buttons and selects: record the wire-visible attributes.
            elif hasattr(item, "custom_id"):
                ids.append(getattr(item, "custom_id", None))
                # A selection lives in opt.default, which set_selected()
                # changes. Only string selects expose options.
                options = getattr(item, "options", None)
                option_state = (
                    tuple(
                        (
                            opt.value,
                            opt.default,
                            opt.label,
                            opt.description,
                            str(opt.emoji) if opt.emoji else None,
                        )
                        for opt in options
                    )
                    if options
                    else None
                )
                # An entity select carries its selection in default_values
                # instead of an option list: the same state opt.default holds
                # for a string select, one select family over. Each entry is a
                # SelectDefaultValue whose id and type are what ship.
                defaults = getattr(item, "default_values", None)
                default_value_state = (
                    tuple((dv.id, getattr(dv.type, "value", dv.type)) for dv in defaults)
                    if defaults
                    else None
                )
                # ChannelSelect only; the filter decides which channels the
                # picker offers, so a rebuild that narrows it is visible.
                channel_types = getattr(item, "channel_types", None)
                channel_type_state = (
                    tuple(getattr(ct, "value", ct) for ct in channel_types)
                    if channel_types
                    else None
                )
                parts.append(
                    (
                        "i",
                        getattr(item, "label", None),
                        # ButtonStyle is an IntEnum; its value is what ships.
                        getattr(getattr(item, "style", None), "value", None),
                        None if ignore_disabled else getattr(item, "disabled", None),
                        getattr(item, "url", None),
                        getattr(item, "placeholder", None),
                        str(getattr(item, "emoji", None)) if getattr(item, "emoji", None) else None,
                        # Cardinality is what makes a select clearable or
                        # multi-pick; a premium button ships a sku_id and no
                        # label. Both are None on the component families that
                        # do not carry them.
                        getattr(item, "min_values", None),
                        getattr(item, "max_values", None),
                        getattr(item, "sku_id", None),
                        option_state,
                        default_value_state,
                        channel_type_state,
                    )
                )
        shown = hash(tuple(parts))
        return hash((shown, tuple(ids))), shown

    def _shipped_digests(
        self, items: Optional[List[Any]] = None
    ) -> Tuple[Optional[int], Optional[int]]:
        """Digest the tree an edit is about to serialize as ``(full, shown)``, or ``(None, None)``.

        Taken before the edit's await, so the baseline certifies what was
        sent rather than whatever the tree became while the request was in
        flight. A digest that raises (a user item's property read) must not
        stop the edit, so it logs and returns ``(None, None)``, and the next
        refresh ships unconditionally. ``items`` collects the walked items
        for :meth:`_note_tree_sent`, complete only when a digest comes back.
        """
        try:
            return self._tree_digests(items=items)
        except Exception as e:
            logger.error(
                f"{type(self).__name__} could not digest its component tree "
                f"({type(e).__name__}: {e}); the edit ships without a render "
                f"baseline, so the next refresh ships unconditionally.",
                exc_info=e,
            )
            return None, None

    def _note_tree_sent(self, items: Optional[List[Any]] = None) -> None:
        """Number the tree an edit or the send is about to serialize, and mark each item as on it.

        A control the newest tree sent leaves out is on no screen the view
        shows once that tree lands, while a control a build has only taken
        off the tree is still on the screen the click came from
        (:meth:`_click_refusal`). ``items`` is the tree's walk when the
        caller has one (:meth:`_shipped_digests`); without it the tree is
        walked here. So is the selection, since an item changed by hand passes
        no draw.
        """
        self._trees_sent += 1
        self._recheck_state_selection(self._read_state_selection())
        self._note_own_render("_sent")
        for item in self.walk_children() if items is None else items:
            item._cascadeui_sent_in = self._trees_sent

    def _sent_since(self, item) -> bool:
        """Whether a tree sent since ``item`` was last on one left it out.

        A clicked item this view never sent came from the screen it started
        with (a restored panel's message), so any tree sent since leaves it out.
        """
        return self._trees_sent > getattr(item, "_cascadeui_sent_in", 0)

    def _shown_digest(self) -> Optional[int]:
        """What the tree shows, ids left out, or ``None`` if it cannot be read.

        For the V2 mention rules. :meth:`_shipped_digests` logs a tree that
        cannot be digested when the edit ships; read as ``None`` here, it
        compares as changed.
        """
        try:
            return self._compute_tree_digest(ignore_ids=True)
        except Exception:
            return None

    # // ==================( Files )================== // #

    def get_files(self) -> Optional[Iterable[discord.File]]:
        """Return the files the view's ``attachment://`` references name.

        A ``gallery()``, ``image_section()``, or ``file_attachment()`` given a
        :class:`discord.File`, or an embed image set to
        ``attachment://<filename>``, shows a file uploaded with the message.
        The library calls this hook wherever it puts the view on a message:
        on every send and on every edit that ships the view (``refresh()``,
        ``reload()``,
        a render held back and sent later, a push or pop, the final edit of
        a timeout or ``exit()``).

        A send carries a file for each reference its own ``files=`` leaves
        uncovered. An edit uploads only when a reference is new to the
        message or its file changed since it was uploaded, and then uploads a
        file for every reference the view shows, since an edit's attachment
        list replaces the message's. In a V2 view, the files this hook returns
        that the panel does not show go up with them while the request has
        room (a message holds ten), and wait on the message unseen, so a page
        that shows one later uploads nothing; a V1 message shows every upload,
        so a V1 view sends only the files it names. A file passed to
        ``send(files=)`` or ``refresh(attachments=)`` goes out in place of this
        hook's for its name in that call; the next edit uploads the hook's
        file if the two may differ (an attachment kept from the message counts
        as different, since its contents were never read). A file passed for a name this
        hook does not supply stays on the message. The view keeps the
        contents of each file a caller passes until an upload replaces it,
        so a later edit can upload it again: a file opened from a path is
        held in memory whole, and an in-memory buffer is kept as it is.

        Return a file for every reference: the same :class:`discord.File`
        while its contents stay the same and a new one when they change (a
        new one with the same contents is not uploaded again). The hook runs
        on each of those paths and must be synchronous, so build the files
        where the data loads (``on_load()``) and return them here. Returns
        ``None`` by default, which leaves passing the files to the caller; a
        leaderboard returns its ``banner`` file, so an override there adds
        to ``super().get_files()``.
        """
        return None

    def _defines_get_files(self) -> bool:
        """Whether this view supplies its files through :meth:`get_files`."""
        return getattr(self.get_files, "__func__", None) is not _TreeMixin.get_files

    def _keeps_unshown_files(self) -> bool:
        """Whether ``get_files()``'s files the panel does not show go up with the rest.

        Discord shows a V2 message only the uploads its components name, so
        another page's image can wait on the message unseen. A V1 message
        shows every upload, so a V1 view sends only the files it names.
        """
        return isinstance(self, discord.ui.LayoutView)

    def _files_from_hook(self) -> Dict[str, discord.File]:
        """``get_files()``'s files, keyed by the ``attachment://`` reference each answers."""
        result = self.get_files()
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                result.close()
            raise TypeError(
                f"{type(self).__name__}.get_files must be synchronous; it runs while a "
                f"send or edit is prepared, which cannot await it."
                f"\n  Fix: build the files in on_load() and return them here."
            )
        if result is None:
            return {}
        if isinstance(result, discord.File):
            return {result.uri: result}
        if isinstance(result, (str, bytes, Mapping)) or not hasattr(result, "__iter__"):
            files = [result]
        else:
            files = list(result)
        for file in files:
            if not isinstance(file, discord.File):
                raise TypeError(
                    f"{type(self).__name__}.get_files() returned {type(file).__name__} "
                    f"where a discord.File belongs. It returns the files the view's "
                    f"attachment:// references name: a list of them, one, or None."
                    f"\n  Fix: return discord.File objects."
                )
        return {file.uri: file for file in files}

    @staticmethod
    def _iter_embeds(kwargs: dict):
        """Yield every embed a send or edit carries, from either keyword."""
        embed = kwargs.get("embed")
        if embed is not None:
            yield embed
        for embed in kwargs.get("embeds") or ():
            yield embed

    def _attachment_refs(self, kwargs: dict) -> list:
        """The ``attachment://`` references the tree and the embeds in ``kwargs`` name, in order."""
        refs = {}
        # V1 carries its references in embeds rather than in the component tree.
        for embed in self._iter_embeds(kwargs):
            for url in (
                getattr(getattr(embed, "image", None), "url", None),
                getattr(getattr(embed, "thumbnail", None), "url", None),
                getattr(getattr(embed, "author", None), "icon_url", None),
                getattr(getattr(embed, "footer", None), "icon_url", None),
            ):
                if isinstance(url, str) and url.startswith("attachment://"):
                    refs[url] = None
        for item in self.walk_children():
            if isinstance(item, (Thumbnail, UIFile)):
                media = [getattr(item, "media", None)]
            elif isinstance(item, MediaGallery):
                media = [getattr(entry, "media", None) for entry in item.items]
            else:
                continue
            for medium in media:
                url = getattr(medium, "url", None)
                if isinstance(url, str) and url.startswith("attachment://"):
                    refs[url] = None
        return list(refs)

    def _files_to_post(self, send_kwargs: dict) -> Optional[dict]:
        """Add ``get_files()``'s files to a send, and return what the post will carry.

        A file the call passed wins for its name. Returns ``None`` for a view
        that does not supply its files, else the record the post leaves:
        each uploaded reference mapped to the file, its digest, and whether
        ``get_files()`` supplied it. A file passed by the call is digested
        only where ``get_files()`` names the same reference, the one case a
        later edit compares it.
        """
        if not self._defines_get_files():
            return None
        wanted = self._attachment_refs(send_kwargs)
        keeps = self._keeps_unshown_files()
        given = self._files_from_hook() if wanted or keeps else {}
        single = send_kwargs.get("file")
        passed = [single] if single is not None else []
        passed.extend(send_kwargs.get("files") or ())
        covered = {_reference_of(file) for file in passed}
        record = {}
        added = []
        for uri in wanted:
            if uri in given and uri not in covered:
                data = _file_bytes(given[uri])
                added.append(_copy_of(given[uri], data))
                record[uri] = (given[uri], _digest(data), True)
        if keeps:
            # The files the panel does not show fill only the room left.
            room = _MESSAGE_FILE_LIMIT - len(passed) - len(added)
            for uri, file in given.items():
                if room <= 0:
                    break
                if uri in record or uri in covered:
                    continue
                data = _file_bytes(file)
                added.append(_copy_of(file, data))
                record[uri] = (file, _digest(data), True)
                room -= 1
        # Both keywords at once is the caller's mistake, which discord.py names.
        if added and not (single is not None and "files" in send_kwargs):
            send_kwargs.pop("file", None)
            send_kwargs["files"] = [*passed, *added]
            self._warn_past_file_limit(send_kwargs["files"], "send")
        for file in passed:
            if isinstance(file, discord.File):
                record[file.uri] = _caller_entry(file, file.uri in given)
        return record

    def _weigh_hook_files(self, wanted: list, message_id: int):
        """Compare ``get_files()``'s files for ``wanted`` with what message ``message_id`` holds.

        Returns ``(given, uploaded, record, read, owed)``: the hook's files by
        reference, the message's upload record, the entries the hook's files
        make in it, the bytes read to compare them, and whether a reference
        is new to the message or its file's contents changed.
        """
        given = self._files_from_hook() if wanted else {}
        shown = self._files_shown
        uploaded = shown[1] if shown is not None and shown[0] == message_id else {}
        read = {}
        record = {}
        owed = False
        for uri in wanted:
            file = given.get(uri)
            if file is None:
                continue
            entry = uploaded.get(uri)
            if entry is not None and entry[0] is file:
                record[uri] = entry if entry[2] else (file, entry[1], True)
                continue
            read[uri] = _file_bytes(file)
            record[uri] = (file, _digest(read[uri]), True)
            if entry is None or record[uri][1] is None or record[uri][1] != entry[1]:
                owed = True
        return given, uploaded, record, read, owed

    def _stale_hook_uploads(self, wanted: list, message_id: int) -> list:
        """The ``get_files()`` uploads on message ``message_id`` the tree no longer names.

        A V1 message shows every upload, so one left on it stays visible; a V2
        message shows only those its components name and keeps the rest.
        """
        shown = self._files_shown
        if self._keeps_unshown_files() or shown is None or shown[0] != message_id:
            return []
        return [uri for uri, entry in shown[1].items() if entry[2] and uri not in wanted]

    def _files_to_ship(self, kwargs: dict, message_id: int):
        """The attachment list an edit of message ``message_id`` owes, and the record it leaves.

        Returns ``None`` when the edit carries no attachments, else
        ``(attachments, (message_id, record))``. Without an ``attachments``
        keyword, the edit owes the files when a reference the view shows is
        new to the message or ``get_files()`` returns a file whose contents
        differ from the one uploaded; the list then holds a file for every
        reference, since it replaces the message's, and keeps each file a
        caller passed for a name ``get_files()`` does not supply. With one,
        the caller's list goes out with ``get_files()``'s files for the
        references it leaves uncovered. An edit that leaves a reference the
        view shows without a file warns, where that is known: a list that
        does not cover it, or, with no list, the record of the message.
        """
        explicit = "attachments" in kwargs
        if not self._defines_get_files():
            if explicit:
                covered = {_reference_of(item) for item in kwargs["attachments"] or ()}
                self._warn_unresolved(
                    message_id,
                    [uri for uri in self._attachment_refs(kwargs) if uri not in covered],
                    _UNLISTED,
                    "Pass a file for each in attachments=[...].",
                )
            return None
        wanted = self._attachment_refs(kwargs)
        stale = [] if explicit else self._stale_hook_uploads(wanted, message_id)
        if not explicit and not wanted and not stale:
            return None
        given, uploaded, record, read, owed = self._weigh_hook_files(wanted, message_id)
        # An upload the tree stopped naming leaves with this edit's list.
        owed = owed or bool(stale)

        def copy(uri):
            return _copy_of(given[uri], read[uri] if uri in read else _file_bytes(given[uri]))

        if not explicit:
            if not owed:
                # The record knows every file on the message only while it is
                # the record of that message (a restored panel has none).
                shown = self._files_shown
                if shown is not None and shown[0] == message_id:
                    self._warn_unresolved(
                        message_id,
                        [uri for uri in wanted if uri not in given and uri not in uploaded],
                        "have no file on its message",
                        "Return their files from get_files().",
                    )
                # The same contents in a new File: the next comparison is by identity.
                if any(uploaded.get(uri) is not entry for uri, entry in record.items()):
                    self._files_shown = (message_id, {**uploaded, **record})
                return None
            kept = {
                uri: entry for uri, entry in uploaded.items() if not entry[2] and uri not in record
            }
            missing = [uri for uri in wanted if uri not in given and uri not in kept]
            if missing:
                logger.warning(
                    f"{type(self).__name__}: get_files() returned no file for "
                    f"{len(missing)} attachment reference(s) the view shows: "
                    f"{', '.join(missing)}. This edit uploads the view's files, and "
                    f"its attachment list replaces the message's, so those lose "
                    f"theirs. Return a file for every reference."
                )
            attachments = [copy(uri) for uri in wanted if uri in given]
            if self._keeps_unshown_files():
                # The hook's files the panel does not show fill the room left;
                # a caller's file for one of their names gives way to the hook's.
                room = _MESSAGE_FILE_LIMIT - len(attachments) - len(kept)
                for uri, file in given.items():
                    if uri in record or (uri not in kept and room <= 0):
                        continue
                    if kept.pop(uri, None) is None:
                        room -= 1
                    data = _file_bytes(file)
                    attachments.append(_copy_of(file, data))
                    record[uri] = (file, _digest(data), True)
            # A file the caller passed for a name the hook does not supply stays.
            for source, _, _ in kept.values():
                if isinstance(source, discord.File):
                    source = _copy_of(source, _file_bytes(source))
                attachments.append(source)
            self._warn_past_file_limit(attachments, "edit")
            return attachments, (message_id, {**kept, **record})
        attachments = list(kwargs["attachments"] or ())
        passed = len(attachments)
        covered = {_reference_of(item) for item in attachments}
        shipped = {}
        for item in attachments:
            uri = _reference_of(item)
            if isinstance(item, discord.File):
                shipped[uri] = _caller_entry(item, uri in given)
            elif uri is not None:
                # Kept from the message: there, with contents this view never read.
                shipped[uri] = (item, None, False)
        for uri in wanted:
            if uri in given and uri not in covered:
                attachments.append(copy(uri))
                shipped[uri] = record[uri]
        if self._keeps_unshown_files():
            room = _MESSAGE_FILE_LIMIT - len(attachments)
            for uri, file in given.items():
                if room <= 0:
                    break
                if uri in shipped or uri in covered:
                    continue
                data = _file_bytes(file)
                attachments.append(_copy_of(file, data))
                shipped[uri] = (file, _digest(data), True)
                room -= 1
        self._warn_unresolved(
            message_id,
            [uri for uri in wanted if uri not in shipped],
            _UNLISTED,
            "Pass a file for each in attachments=[...], or return it from get_files().",
        )
        if len(attachments) > passed:
            self._warn_past_file_limit(attachments, "edit")
        return attachments, (message_id, shipped)

    def _warn_unresolved(self, message_id, missing: list, where: str, fix: str) -> None:
        """Warn that an edit of message ``message_id`` leaves ``missing`` without a file.

        Logged once per message and set of references: an edit that uploads
        nothing runs on every render. A gap that closes and opens again is
        logged again.
        """
        key = (message_id, frozenset(missing)) if missing else None
        if key == self._unresolved_warned:
            return
        self._unresolved_warned = key
        if missing:
            logger.warning(
                f"{type(self).__name__}: {len(missing)} attachment reference(s) the view "
                f"shows {where}: {', '.join(missing)}. {_UNRESOLVED_REFERENCE_OUTCOME} {fix}"
            )

    def _warn_past_file_limit(self, files: list, request: str) -> None:
        """Warn when a request ``get_files()`` added to carries more files than a message holds."""
        if len(files) > _MESSAGE_FILE_LIMIT:
            logger.warning(
                f"{type(self).__name__}: this {request} carries {len(files)} files with "
                f"the ones get_files() supplied, and Discord refuses a request carrying "
                f"more than {_MESSAGE_FILE_LIMIT}. Show at most {_MESSAGE_FILE_LIMIT} "
                f"uploaded files at once, or use remote URLs for the rest."
            )

    def _files_owed(self) -> bool:
        """Whether the view's next edit owes its message a file.

        A close asks it, so a change of file alone still ships when the
        freeze has nothing to disable, and so does the render digest's skip.
        It builds no attachment list and logs nothing; the edit does both. A
        ``get_files()`` that raises answers False; the close's own edit logs it.
        """
        if self._message is None or not self._defines_get_files():
            return False
        try:
            wanted = self._attachment_refs({})
            if self._stale_hook_uploads(wanted, self._message.id):
                return True
            return bool(wanted) and self._weigh_hook_files(wanted, self._message.id)[-1]
        except Exception:
            return False

    async def _ship_with_files(self, edit, kwargs: dict, message_id, *, quiet=False) -> None:
        """Add the files ``kwargs`` owes message ``message_id``, then make the edit ``edit(**kwargs)``.

        The files are decided in the step that starts the edit, so they
        match the tree it serializes, whatever another render changed while
        an earlier attempt was in flight. With ``quiet``, a ``get_files()``
        that raises is logged and the edit goes out without the files, so a
        close still ends. The record of what the edit uploads is kept once it
        lands on the view's current message; an edit of that message that
        fails or is cut off may or may not have replaced its attachments, so
        the record is dropped and the next edit uploads the files again.
        """
        files = None
        if message_id is not None:
            try:
                files = self._files_to_ship(kwargs, message_id)
            except Exception as e:
                if not quiet:
                    raise
                logger.warning(
                    f"{type(self).__name__}.get_files() failed; this edit goes out "
                    f"without its files.",
                    exc_info=e,
                )
        if files is None:
            await edit(**kwargs)
            return
        kwargs["attachments"], record = files
        try:
            await edit(**kwargs)
        except GeneratorExit:
            raise
        except BaseException:
            shown = self._files_shown
            if shown is not None and shown[0] == message_id:
                self._files_shown = None
            raise
        if self._message is not None and self._message.id == message_id:
            self._files_shown = record

    # // ==================( Freezing )================== // #

    def freeze_components(self) -> int:
        """Disable all interactive components in this view.

        V2 LayoutViews nest buttons inside ActionRow/Container, so the
        full tree is walked to reach them. V1 Views have flat children.

        Returns the count of components newly disabled. A component-less
        display view (a card of text and images) freezes nothing, so
        callers skip the cosmetic edit rather than ship a no-op PATCH that
        only re-sends an identical tree.
        """
        return self._disable_items(self)

    _freeze_components = renamed_from("freeze_components", since="4.0.0")

    @staticmethod
    def _disable_items(view, changed: Optional[list] = None) -> int:
        """Disable every interactive item in ``view``; return how many changed.

        Link buttons stay enabled: a link opens its URL with no view behind
        it, so it still works on a closed panel. Each item disabled here is
        appended to ``changed`` when one is given.
        """
        items = view.walk_children() if view._is_layout() else view.children
        frozen = 0
        for item in items:
            if isinstance(item, DynamicItem):
                # Its disabled state is the wrapped item's; the wrapper has none.
                item = item.item
            if isinstance(item, Button) and item.url is not None:
                continue
            if hasattr(item, "disabled") and not item.disabled:
                item.disabled = True
                frozen += 1
                if changed is not None:
                    changed.append(item)
        return frozen

    def _frozen_copy_of(self, components):
        """:func:`_frozen_copy` of ``components``, checked as this view's own tree is."""
        return _frozen_copy(
            type(self), components, validate=getattr(self, "validate_placement", False)
        )

    def _restored_unrendered(self) -> bool:
        """Whether the view was restored from persistence and has not rendered since.

        Its message then shows the render from before the restart, not the
        view's own tree.
        """
        return self._screen.restored_unrendered

    def _shown_components(self) -> list:
        """The components the view's message shows, to freeze it from later."""
        if self._restored_unrendered():
            return list(getattr(self._message, "components", None) or ())
        return [c for c in map(_component_factory, self.to_components()) if c is not None]

    def _frozen_on_screen_view(self):
        """The view's message as it stands, rebuilt and disabled, or ``None``.

        Used when this view never put its own tree on screen, so freezing
        ``self`` would overwrite the real panel. See :meth:`_frozen_copy_of`.
        """
        return self._frozen_copy_of(getattr(self._message, "components", None))

    # // ==================( Placement )================== // #

    def validate(self) -> None:
        """Raise if this view's tree is one Discord would reject.

        Runs the same checks the library runs before every send,
        refresh, and navigation edit: custom_id uniqueness and length,
        component id uniqueness, select option values that do not repeat,
        select bounds a pick can satisfy, and buttons that show a label or an
        emoji, on every view; and, for V2 views, the structural placement
        walk and the text of the whole message. Passing means the tree ships.
        :func:`cascadeui.validate_view` runs them on a plain discord.py view.

        The point of a public entry is testing a view without a Discord
        connection. Compose the tree first, since a view built by a
        pattern is empty until its data loads::

            from cascadeui import MAX_MESSAGE_COMPONENTS
            from cascadeui.testing import stub_client

            view = MyLeaderboard(user_id=1, guild_id=2, bot=stub_client())
            await view.on_load()          # composes the tree
            view.validate()               # raises if Discord would reject it
            assert view.total_components <= MAX_MESSAGE_COMPONENTS

        ``on_load()`` is the render seam the library itself drives, so a
        tree built this way is the tree that would be sent. Views that
        build in ``build_ui()`` call that instead.

        Bind a client to any pattern whose composition depends on one, or
        the tree measured is not the tree that ships: a section-mode
        leaderboard renders a four-node ``image_section`` per row with a
        client bound and a one-node ``TextDisplay`` without, which is
        fifteen components on a five-row page.
        :func:`cascadeui.testing.stub_client` opens no connection and
        reports the empty user cache a live bot reports for an unseen
        member, so the composed tree matches. A persistent view takes its
        client through ``on_bind`` rather than a kwarg.

        ``validate()`` counts nothing, by design: a tree can never exist
        over the per-message cap, because ``add_item`` refuses the node
        that would cross it. :attr:`total_components` is the budget read.

        Raises:
            ValueError: The first violation found, naming the component,
                the path through the tree, and the fix.
        """
        self._check_placement()

    def _check_placement(self) -> None:
        """Validate the component tree before shipping it to Discord.

        Single helper consumed by every seam that ships a tree to
        Discord: ``_send_pipeline`` (initial send), ``refresh`` (in-place
        edits), ``_apply_navigation_edit`` (push/pop edits), and
        ``_teardown_edit_target`` (the freeze edit, which logs and skips on a
        refusal instead of raising). The checks themselves are
        ``_placement.run_checks``, which a plain discord.py view reaches
        through ``validate_view()``. A V1 view lacks the
        ``validate_placement`` attribute, so the ``getattr`` default skips the
        V2 walk. The import is lazy to keep this module's import graph thin:
        the checks fire often (one walk per edit) but load their module once.
        """
        from ._placement import run_checks

        run_checks(self, placement=getattr(self, "validate_placement", False))

    # // ==================( Exit Button )================== // #

    def make_exit_button(
        self,
        label="Exit",
        style=discord.ButtonStyle.secondary,
        emoji=MISSING,
        delete_message=None,
        custom_id=None,
        row=None,
    ):
        """Return an exit button without attaching it to the view.

        Useful when the button must be packed into a caller-owned
        container (``ActionRow``, ``Section`` accessory, tab builder
        return list, etc.) rather than appended to ``self.children``
        directly. ``add_exit_button`` is the attach-to-self convenience
        wrapper; reach for this helper whenever the layout needs to own
        the button's placement.

        ``delete_message`` defaults to ``None``, which forwards the
        decision to the view's ``exit_policy``: ``"disable"`` freezes the
        components, ``"delete"`` removes the message. Pass an explicit
        ``True`` or ``False`` to override the policy for this button.

        ``emoji`` defaults to a red cross, and to none with a
        ``ButtonStyle.danger`` style, where the cross would not show.

        For ``PersistentView``/``PersistentLayoutView`` subclasses, pass
        ``custom_id`` so the button survives a restart.
        """
        emoji = _default_emoji(emoji, "\u274c", style)

        async def exit_callback(interaction):
            await self.exit(delete_message=delete_message)

        button = StatefulButton(
            label=label,
            style=style,
            row=row,
            emoji=emoji,
            custom_id=custom_id,
            callback=exit_callback,
        )
        # Never refused to the one person a screen is for (_AccessMixin.is_way_out).
        button._cascadeui_way_out = True
        return button

    def add_exit_button(
        self,
        label="Exit",
        style=discord.ButtonStyle.secondary,
        row=None,
        emoji=MISSING,
        delete_message=None,
        custom_id=None,
    ):
        """Add a button that exits this view when clicked.

        Thin wrapper over :meth:`make_exit_button` that attaches the
        result to ``self``. ``delete_message=None`` (the default) defers
        to the view's ``exit_policy``. For PersistentView subclasses,
        pass a custom_id (e.g. ``custom_id="exit"``).
        """
        # Settled before the call, for a make_exit_button() of the subclass's own.
        emoji = _default_emoji(emoji, "\u274c", style)
        button = self.make_exit_button(
            label=label,
            style=style,
            row=row,
            emoji=emoji,
            delete_message=delete_message,
            custom_id=custom_id,
        )
        self.add_item(button)
        return button

    def _make_auto_exit_button(self, custom_id: str):
        """The Exit button ``auto_exit_button`` adds, marked as the library's own."""
        button = self.make_exit_button(custom_id=custom_id)
        button._cascadeui_auto_exit = True
        return button

    def _add_auto_exit_button(self, custom_id: str, row=None) -> None:
        """Add the Exit button a pattern's ``auto_exit_button`` asks for.

        Its id is fixed, like the pattern's own controls, so the button still
        answers after a restart on a persistent panel. A V1 row with no room
        left is refused naming the attribute, which the row error does not.
        """
        if row is None:
            self.add_exit_button(custom_id=custom_id)._cascadeui_auto_exit = True
            return
        try:
            self.add_exit_button(row=row, custom_id=custom_id)._cascadeui_auto_exit = True
        except ValueError as e:
            raise ValueError(
                f"{type(self).__name__}.auto_exit_button puts an Exit button on row "
                f"{row}, which has no room left."
                f"\n  Fix: leave room on row {row} in build_extra_items(), or set "
                f"auto_exit_button = False and place one with make_exit_button(row=...)."
            ) from e

    def _check_auto_exit_room(self, value, custom_id: str, row: int = 4) -> None:
        """Refuse turning on a V1 auto Exit that ``row`` has no room for, before the setting lands.

        Used by patterns whose controls are built once, where the row as it
        stands is the row the next render lays out.
        """
        taken = self._View__weights.weights[row]
        if value is not True or any(map(_is_auto_exit, self.children)):
            return
        if taken < _ACTION_ROW_MAX_ITEMS:
            return
        raise ValueError(
            f"set_class_attribute('auto_exit_button', True) on {type(self).__name__} puts an "
            f"Exit button on row {row}, which has no room left."
            f"\n  Fix: leave room on row {row} in build_extra_items(), or place an "
            f"Exit with make_exit_button(row=...) where there is room."
        )

    def _match_auto_exit(self, custom_id: str, *, row=None, extras: Optional[list] = None) -> None:
        """Add or remove the auto Exit button so it follows ``auto_exit_button``.

        Patterns call it at each render, so an override set on an instance
        takes effect at the next one. A V2 pattern passes ``extras``, the
        snapshot its recompose re-adds; otherwise the button sits in the tree.
        """
        items = self.children if extras is None else extras
        # Found by its marker: matched by id alone, a caller's own button
        # sharing the id would be taken for the Exit and removed.
        holder = next(
            (
                item
                for item in items
                if any(
                    getattr(inner, "custom_id", None) == custom_id
                    and getattr(inner, "_cascadeui_auto_exit", False) is True
                    for inner in (item.children if isinstance(item, ActionRow) else (item,))
                )
            ),
            None,
        )
        if self.auto_exit_button == (holder is not None):
            return
        if extras is not None:
            if holder is not None:
                _drop(extras, holder)
            else:
                extras.append(ActionRow(self._make_auto_exit_button(custom_id)))
        elif holder is not None:
            self.remove_item(holder)
        else:
            self._add_auto_exit_button(custom_id, row=row)
