# // ========================================( Modules )======================================== // #


import asyncio
import contextvars
import logging
from typing import Any, Callable, Dict, List, Optional

from ..utils.deprecation import _in_library
from ..utils.hooks import await_maybe
from ..utils.identity import _same_items
from ..utils.tasks import _destroyed, _reset_var
from ._common import RenderOutcome, _running_task

logger = logging.getLogger(__name__)

# The hook run the current code belongs to, copied into every task that run starts.
_RUN: contextvars.ContextVar = contextvars.ContextVar("cascadeui_hook_run", default=None)

# (view, task, quiet, digest) while a view is drawn again for a message that may show
# the result already; read by refresh() through _shown_already().
_DRAWN_AGAIN: contextvars.ContextVar = contextvars.ContextVar("cascadeui_drawn_again", default=None)

# How long the correcting draw waits for edits already on the wire. One that lands
# after it is put right by the redraw for edits answered out of order.
_SETTLE_WAIT_SECONDS = 1.0

# What a hook that raised leaves loaded: nothing anyone can name.
_UNKNOWN = object()


# // ========================================( Functions )======================================== // #


def _same(a: Any, b: Any) -> bool:
    """Whether two positions are one: ``1`` and ``True`` are not, and nor are two that cannot be compared."""
    if a is b:
        return True
    try:
        return type(a) is type(b) and bool(a == b)
    except Exception:
        return False


# // ========================================( Classes )======================================== // #


class _Cursor:
    """One position a view can move: a page, tab, step, open section, or a field's answer.

    ``heard`` is the position its hook last finished for, which is what the
    view holds data for. ``newest`` is the last move made, and ``running``
    the runs of its hook under way. ``owed`` is what loads the data again,
    ``(now, tell)``, once a move put back could not.
    """

    __slots__ = ("heard", "newest", "running", "owed")

    def __init__(self, position: Any):
        self.heard = position
        self.newest: Optional["_Move"] = None
        self.running: List["_Run"] = []
        self.owed: Optional[tuple] = None

    def sent_on(self, position: Any) -> None:
        """Note on every run of its hook the current code is inside that it went to ``position``."""
        run = _RUN.get()
        while run is not None:
            if run.cursor is self:
                run.inner = position
            run = run.outer

    def busy(self) -> bool:
        """Whether a run is under way, whose own move settles what it leaves."""
        self.running = [r for r in self.running if r.task is None or not r.task.done()]
        return bool(self.running)


class _Run:
    """One run of a cursor's hook, from its call until it returns or raises."""

    __slots__ = ("cursor", "outer", "task", "inner")

    def __init__(self, cursor: _Cursor):
        self.cursor, self.outer = cursor, _RUN.get()
        self.task = _running_task()
        # The position of the last move the hook made itself, once that was heard.
        self.inner = _UNKNOWN


class _Move:
    """One move of a cursor, from its start until it stands or is put back.

    Two can overlap: a hook makes one of its own, ``release_turn()`` lets a
    click in while a load runs, or code moves the page beside a click. Only
    the newest may put the cursor back, so an older move that fails late
    leaves a newer page alone.
    """

    __slots__ = (
        "cursor",
        "previous",
        "back",
        "before",
        "digest",
        "landed",
        "undone",
        "children",
        "drawn",
    )

    def __init__(self, view: Any, cursor: _Cursor, previous: Any, back: Callable):
        self.cursor, self.previous, self.back = cursor, previous, back
        self.before = cursor.newest
        cursor.newest = self
        # What the message showed as the move began, and the last render on it then.
        self.digest = view._screen.confirmed
        self.landed = view._superseded_at["tree"]
        self.children, self.drawn = list(view._children), view._drawn_at
        self.undone = False

    def put_back(self) -> None:
        """Give the move up, and put the cursor back when it is this move's to put.

        An older move still under way holds the cursor again. When a newer
        one holds it, that one goes back past this move if it fails too.
        """
        if self.undone:
            return
        newest = self.cursor.newest
        if newest is self:
            self.undone = True
            self.cursor.newest = self.before
            self.back(self.previous)
            return
        while newest is not None and newest.before is not self:
            newest = newest.before
        if newest is not None:
            newest.previous, newest.before = self.previous, self.before


# // ========================================( Mixin )======================================== // #


class _MovesMixin:
    """How a page turn, tab switch, step change, toggle, or form answer is announced, drawn, and undone.

    Two questions decide what an ended move leaves to do, whatever overlapped
    it: whether the hook last finished for the position held now, and whether
    the message shows the tree drawn from that.
    """

    def _cursor_of(self, key: Any, position: Any) -> _Cursor:
        """The record of the position under ``key``, begun at ``position``, where the view's data is taken to be."""
        cursors: Dict[Any, _Cursor] = self.__dict__.setdefault("_cascadeui_cursors", {})
        cursor = cursors.get(key)
        if cursor is None:
            cursor = cursors[key] = _Cursor(position)
        return cursor

    async def _move_cursor(
        self, name: str, target: int, hook: Callable, draw: Callable, *, notify: bool = True
    ) -> Optional[RenderOutcome]:
        """Move a pattern's ``name`` attribute to ``target``, tell ``hook``, and draw.

        A call naming the position held moves nothing: it draws, calls no
        hook, and leaves a move under way its own to put back. The library's
        own hook loads nothing, so it is not told of a move put back.
        """
        previous = getattr(self, name)
        if target == previous:
            self._cursor_of(name, previous).sent_on(previous)
            return await draw()
        setattr(self, name, target)
        own = not _in_library(getattr(hook, "__module__", None) or "")
        with self._drawing(name):
            return await self._draw_move(
                name,
                previous,
                lambda move: draw(),
                now=lambda: getattr(self, name),
                back=lambda position: self._put_cursor(name, position),
                # Not redraw(), which on a leaderboard waits for a reload under way.
                again=draw,
                hook=hook if notify else None,
                tell=hook if own else None,
            )

    def _put_cursor(self, name: str, position: int) -> None:
        """Put a move's cursor back; a paginator whose list shrank meanwhile has fewer pages."""
        setattr(self, name, position)
        self._fit_cursor()
        self._note_shown({name: getattr(self, name)})

    async def _draw_move(
        self,
        key: Any,
        previous: Any,
        draw: Callable,
        *,
        now: Callable,
        back: Callable,
        again: Callable,
        hook: Optional[Callable] = None,
        tell: Optional[Callable] = None,
    ) -> Optional[RenderOutcome]:
        """Announce and draw a move, and treat one put back as a move back.

        ``hook`` hears the move and may load what the new screen shows. When
        it raises, ``back(previous)`` puts the cursor back and the error is
        raised, as a button callback's is: the page drawn over a failed load
        showed the last page's data under its own name. A render that raises
        and an edit that never reached Discord put it back too. ``tell`` then
        hears the position gone back to, and ``again`` draws it. When ``tell``
        raises as well, the view holds another position's data: nothing is
        drawn from it, and it is loaded before the next click or redraw reads
        it (:meth:`_hear_owed`). The first error is the one raised.

        A cancel while ``hook`` runs puts the cursor back, since no edit has
        gone out. One while the edit is out does not: it may have landed.
        """
        move = _Move(self, self._cursor_of(key, previous), previous, back)
        again = {"now": now, "tell": tell, "again": again}
        try:
            if hook is not None:
                await self._announce_move(move, hook, now)
            heard = move.cursor.heard
            self._refresh_degraded = False
            outcome = await draw(move)
            if (outcome in (None, RenderOutcome.DROPPED) and self.refresh_degraded) or (
                # The message is there, and no interaction token still reaches it.
                outcome is RenderOutcome.NO_MESSAGE
                and self._message is not None
            ):
                move.put_back()
            elif hook is None and move.cursor.newest is move and move.cursor.heard is heard:
                # Made without the hook, so the caller loaded what it shows.
                move.cursor.heard = now()
        except asyncio.CancelledError:
            if move.undone and tell is not None:
                move.cursor.owed = (now, tell)
            if (
                move.undone
                and not self._closed()
                and (
                    self._superseded_at["tree"] != move.landed
                    or self._tree_digests()[0] != move.digest
                )
            ):
                # Another render drew the page meanwhile, and nothing else corrects it.
                self._deliver_later(self._settle_move_later(move, again))
            raise
        except Exception as error:
            move.put_back()
            try:
                await self._settle_move(move, **again)
            except Exception:
                logger.exception(
                    f"{type(self).__name__} could not go back after a move that failed; the "
                    f"next click or redraw loads what it shows again"
                )
                self._hold_shown(move)
                raise error from None
            raise
        try:
            await self._settle_move(move, **again)
        except Exception:
            self._hold_shown(move)
            raise
        return outcome

    def _hold_shown(self, move: _Move) -> None:
        """Go back to the tree the message still shows, after a move put back that could draw nothing.

        The tree drawn for the move never reached the message, and the next
        bare refresh would send it. Left alone when another render landed since.
        """
        if not move.undone or self._superseded_at["tree"] != move.landed or self._torn_down():
            return
        if not _same_items(self._children, move.children):
            self._put_children(move.children)
        self._drawn_at = move.drawn
        for composite in (self.__dict__.get("_cascadeui_composites") or {}).values():
            if hasattr(composite, "_page_drawn"):
                composite._page_drawn = composite._page_held()
        self._sync_shown()
        self._stabilize_custom_ids()

    def _sync_shown(self) -> None:
        """Point a pattern's own buttons at the position held, for a tree not drawn again."""

    async def _announce_move(self, move: _Move, hook: Callable, now: Callable) -> None:
        """Run ``hook`` for the position ``move`` went to, and put the move back when it raises."""
        cursor, position = move.cursor, now()
        try:
            await self._run_move_hook(cursor, hook, position)
        except (Exception, asyncio.CancelledError):
            move.put_back()
            raise
        if cursor.newest is move and _same(cursor.heard, position):
            # A hook may settle the position itself: a page past a list it found
            # shorter, an answer it tidied.
            cursor.heard = now()

    async def _run_move_hook(self, cursor: _Cursor, hook: Callable, position: Any) -> None:
        """Run ``hook(position)``, and record what the view then holds data for.

        A hook that sent the person on, by a move of its own, leaves what that
        move's run loaded. One that moved to its own position loads after it.
        """
        run = _Run(cursor)
        cursor.running.append(run)
        token = _RUN.set(run)
        heard = _UNKNOWN
        try:
            await await_maybe(hook(position))
            heard = position
        finally:
            if _destroyed():
                raise
            _reset_var(_RUN, token)
            if run in cursor.running:
                cursor.running.remove(run)
            cursor.sent_on(position)
            if heard is _UNKNOWN or run.inner is _UNKNOWN or _same(run.inner, position):
                cursor.heard = heard

    async def _draw_heard(self, draw: Callable) -> Optional[RenderOutcome]:
        """Run ``draw()``, and tell each page region whose own items moved it off its page.

        The items can shrink before the draw or inside it, so it is drawn
        once more after a hook that loaded for the page it then shows. The
        hook runs with the view's reload turn free, as it does for a click.
        """
        await self._hear_owed()
        await self._hear_moved_regions()
        outcome = await draw()
        if await self._hear_moved_regions():
            outcome = await draw()
        return outcome

    async def _hear_moved_regions(self) -> bool:
        heard = False
        for composite in list((self.__dict__.get("_cascadeui_composites") or {}).values()):
            hear = getattr(composite, "_hear_clamp", None)
            heard = (hear is not None and await hear()) or heard
        return heard

    def _pages_held(self) -> list:
        """Each paged thing on the message, with its page and the page fewer items moved it off."""
        paged = [
            (region, "_page", region._page, region._clamped_from)
            for region in (self.__dict__.get("_cascadeui_composites") or {}).values()
            if hasattr(region, "_hear_clamp")
        ]
        if hasattr(self, "_hear_clamped_page") and self._message is not None:
            paged.append((self, "current_page", self.current_page, self._clamped_from))
        return paged

    def _owe_moved_pages(self, held: list) -> None:
        """Have the next draw load for each page a load that failed had moved to.

        ``set_page()`` inside ``on_load()`` says the load covers the page, which
        one that raised did not: the page would show the old page's rows.
        """
        for paged, name, page, left in held:
            if paged._clamped_from is None and (left is not None or getattr(paged, name) != page):
                paged._clamped_from = page if left is None else left

    async def _settle_move_data(
        self, cursor: _Cursor, now: Callable, tell: Optional[Callable]
    ) -> bool:
        """Run ``tell`` until the view holds data for the position held; returns whether it ran.

        Left to the last run still under way, whichever move it belongs to.
        A run that raises leaves the load owed (:meth:`_hear_owed`).
        """
        told = False
        while tell is not None and not cursor.busy() and not self._torn_down():
            position = now()
            if _same(cursor.heard, position):
                cursor.owed = None
                break
            cursor.owed = (now, tell)
            await self._run_move_hook(cursor, tell, position)
            told = True
            if _same(now(), position):
                cursor.owed = None
                break
        return told

    def _owes_data(self) -> bool:
        """Whether the view holds another position's data than the one it shows."""
        return any(
            cursor.owed is not None and not _same(cursor.heard, cursor.owed[0]())
            for cursor in (self.__dict__.get("_cascadeui_cursors") or {}).values()
        )

    async def _hear_owed(self) -> bool:
        """Load again what a move put back could not, before anything reads it; returns whether one ran.

        A callback would act on the page shown with the data of the page the
        view never reached. What the hook raises is raised, and stays owed.
        """
        told = False
        for cursor in list((self.__dict__.get("_cascadeui_cursors") or {}).values()):
            if cursor.owed is not None:
                told = await self._settle_move_data(cursor, *cursor.owed) or told
        return told

    async def _settle_move(
        self, move: _Move, *, now: Callable, tell: Optional[Callable], again: Callable
    ) -> None:
        """Leave the position, the view's data, and the message agreeing once ``move`` has ended."""
        told = await self._settle_move_data(move.cursor, now, tell)
        if not move.undone:
            # It stands: nothing before it can be gone back to.
            move.before = None
        if not (told or move.undone) or self._torn_down():
            return
        idle = await self._wait_for_own_edits("A move on", timeout=_SETTLE_WAIT_SECONDS)
        newer = self._superseded_at["tree"] != move.landed
        digest = self._screen.confirmed if newer else move.digest
        token = _DRAWN_AGAIN.set(
            (self, asyncio.current_task(), not (told or newer), digest if idle else None)
        )
        try:
            await await_maybe(again())
        finally:
            if _destroyed():
                raise
            _reset_var(_DRAWN_AGAIN, token)

    async def _settle_move_later(self, move: _Move, again: dict) -> None:
        try:
            await self._settle_move(move, **again)
        except Exception:
            logger.exception(f"{type(self).__name__} could not redraw after a cancelled move")

    def _shown_already(self, content: bool) -> bool:
        """Whether this refresh() draws again what the message shows, so nothing is sent.

        ``content`` says the edit sets text or embeds, which the tree's digest
        does not cover. With nothing told and nothing newer on the message,
        the screen left is still there. A pick is shown by the person's own
        client until the message is edited.
        """
        drawn = _DRAWN_AGAIN.get()
        if (
            drawn is None
            or drawn[0] is not self
            or drawn[1] is not asyncio.current_task()
            or self._pick_owed is not None
        ):
            return False
        _, _, quiet, digest = drawn
        return quiet or (
            not content
            and digest is not None
            and self._tree_digests()[0] == digest
            and not self._files_owed()
        )
