"""When the background state render of a view starts.

A dispatch renders the view that sent it inline and every other view it
notifies in the background. Those background renders start here, a few at a
time: at most ``per_lane`` for the messages of one channel and ``at_once`` in
all, the channels taking turns. Discord paces edits per channel: renders
started past that pace would wait on its rate limit until their edits timed
out, and would all build their trees in one turn of the loop. A render of a
view whose selection has not changed (its first action, or a redraw that
failed) runs only to be sure, and gives way to the others.
"""

# // ========================================( Modules )======================================== // #


import asyncio
import logging
from collections import deque
from functools import partial
from typing import TYPE_CHECKING, Any, Deque, Dict, Hashable, List, Optional

from ..utils.errors import _CLICK_ERRORS, _with_asking_clicks

if TYPE_CHECKING:
    from .store import StateStore

logger = logging.getLogger(__name__)

# // ========================================( Constants )======================================== // #


# Renders running at once, in all and per lane. 32 keeps up with Discord's 50
# edits a second while a request takes up to about 600 ms.
_RENDERS_AT_ONCE = 32
_RENDERS_PER_LANE = 2
# One start in this many goes to a render made only to be sure while others wait,
# or a few panels changing every second would keep it waiting for good.
_SPARE_EVERY = 8
# How long a render keeps its place: the 30 seconds a click waits before its warning.
# One that never ends (a database call with no timeout) gives its place back then.
_PLACE_SECONDS = 30.0
# The view classes a kept-too-long warning has named.
_LONG_RENDER_WARNED: set = set()

# // ========================================( Classes )======================================== // #


class _Request:
    """A view's notification that has not started, standing for every request made for it so far.

    The render reads the store's state when it runs, so the newest request's
    ``(state, action)`` stands for the ones before it. ``clicks`` holds the
    open clicks of every request, each owed what the render raises.
    ``number`` is the view's render number as of the newest request: the
    render is ordered by when it was asked for, not when it starts. ``spare``
    is whether every request so far was made only to be sure. ``view``
    is the view the callback belongs to, ``None`` for a callback of no view
    (a test's).
    """

    __slots__ = (
        "callback",
        "view",
        "action",
        "state",
        "clicks",
        "number",
        "spare",
        "lane",
        "task",
        "place",
    )

    def __init__(self, callback: Any, action: dict, state: dict):
        self.clicks: tuple = ()
        self.spare = False
        self.lane: Optional[_Lane] = None
        self.task: Optional[asyncio.Task] = None
        # The timer that ends the place it holds; None while it holds none.
        self.place: Optional[asyncio.TimerHandle] = None
        self.take(callback, action, state)

    def take(self, callback: Any, action: dict, state: dict) -> None:
        """Stand for one more request as well."""
        self.callback = callback
        self.action = action
        self.state = state
        self.clicks = _with_asking_clicks(self.clicks)
        view = self.view = getattr(callback, "__self__", None)
        self.number: Optional[int] = None
        if view is not None:
            view._render_seq += 1
            self.number = view._render_seq


class _Lane:
    """The renders whose edits go to one place: a channel, or a message only a token reaches."""

    __slots__ = ("key", "waiting", "spare", "running", "listed", "spare_listed")

    def __init__(self, key: Hashable):
        self.key = key
        # View ids in the order they asked; a dict, so a close takes one out at once.
        self.waiting: Dict[str, None] = {}
        # The same, for renders made only to be sure.
        self.spare: Dict[str, None] = {}
        self.running = 0
        self.listed = False
        self.spare_listed = False

    def line_of(self, entry: _Request) -> Dict[str, None]:
        """The line ``entry`` waits in."""
        return self.spare if entry.spare else self.waiting


class _RenderScheduler:
    """Starts the background notifications of a store's view subscribers.

    Each starts as a task of its own under the ``"state_store_notify"``
    owner, so ``flush_notifications()`` waits for it. A view asked again
    before its notification has started is not given a second one: the one
    waiting takes the request. A notification starts once its lane (the
    channel of the message it was asked for) and the store have room, and
    none starts while the bot is blocked (:meth:`pause_for`). One still running
    after ``_PLACE_SECONDS`` gives its place to the next and runs on, so a
    render that never ends does not stop the others.
    """

    __slots__ = (
        "_store",
        "_loop",
        "_pending",
        "_lanes",
        "_turns",
        "_spare_turns",
        "_running",
        "_starts",
        "_resume",
        "at_once",
        "per_lane",
    )

    def __init__(self, store: "StateStore") -> None:
        self._store = store
        self.at_once = _RENDERS_AT_ONCE
        self.per_lane = _RENDERS_PER_LANE
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._clear()

    def _clear(self) -> None:
        self._pending: Dict[str, _Request] = {}
        self._lanes: Dict[Hashable, _Lane] = {}
        # Lanes with a request waiting and room to start it, served in turn.
        self._turns: Deque[_Lane] = deque()
        # The same for renders made only to be sure, served when no other can start
        # and once in _SPARE_EVERY starts.
        self._spare_turns: Deque[_Lane] = deque()
        self._running = 0
        self._starts = 0
        # The timer that ends a pause; set while one runs.
        self._resume: Optional[asyncio.TimerHandle] = None

    def _on_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if loop is not self._loop:
            # What was asked for or running on a loop since closed never starts or ends.
            self._loop = loop
            self._clear()

    def request(
        self, view_id: str, callback: Any, action: dict, state: dict, *, spare: bool = False
    ) -> None:
        """Notify ``view_id`` about ``action``, with the state it produced.

        ``spare`` marks one made only to be sure, for a view whose selection
        has not changed: it gives way to the others.
        """
        self._on_loop()
        entry = self._pending.get(view_id)
        if entry is not None:
            entry.take(callback, action, state)
            # One given its place already is in no line.
            if entry.spare and not spare and entry.task is None:
                del entry.lane.spare[view_id]
                entry.spare = False
                entry.lane.waiting[view_id] = None
                self._settle(entry.lane)
                self._start_what_fits()
            return
        entry = self._pending[view_id] = _Request(callback, action, state)
        entry.spare = spare
        key = self._lane_key(view_id, entry)
        lane = self._lanes.get(key)
        if lane is None:
            lane = self._lanes[key] = _Lane(key)
        entry.lane = lane
        lane.line_of(entry)[view_id] = None
        self._settle(lane)
        self._start_what_fits()

    def start_now(self, view_id: str) -> Optional[_Request]:
        """Start ``view_id``'s waiting notification now, room or not, and return it.

        A close waits for the notification to start, and could otherwise wait
        on renders that wait on the close.
        """
        self._on_loop()
        entry = self._pending.get(view_id)
        if entry is not None and entry.task is None:
            del entry.lane.line_of(entry)[view_id]
            self._launch(view_id, entry)
            self._settle(entry.lane)
        return entry

    def unstarted(self, view_id: str, entry: _Request) -> bool:
        """Whether ``entry``, the notification ``view_id`` waits on, has not started."""
        return self._pending.get(view_id) is entry

    def waits(self, view_id: str) -> bool:
        """Whether a notification for ``view_id`` has not started."""
        return view_id in self._pending

    def waiting(self) -> List[_Request]:
        """The notifications that have not started."""
        self._on_loop()
        return list(self._pending.values())

    @staticmethod
    def over(entry: _Request) -> bool:
        """Whether ``entry``'s notification has run."""
        return entry.task is not None and entry.task.done()

    @staticmethod
    def _lane_key(view_id: str, entry: _Request) -> Hashable:
        view = entry.view
        message = getattr(view, "_message", None)
        channel = getattr(message, "channel", None)
        if channel is None or view._reached_by_token():
            # A token's edits are paced apart from the channel's.
            return view_id
        return channel.id

    def _settle(self, lane: _Lane) -> None:
        """List a lane that can start a request; forget one with nothing left."""
        if lane.running < self.per_lane:
            if lane.waiting and not lane.listed:
                lane.listed = True
                self._turns.append(lane)
            if lane.spare and not lane.spare_listed:
                lane.spare_listed = True
                self._spare_turns.append(lane)
        if not (lane.waiting or lane.spare or lane.running or lane.listed or lane.spare_listed):
            if self._lanes.get(lane.key) is lane:
                del self._lanes[lane.key]

    def pause_for(self, delay: float) -> None:
        """Start no notification for ``delay`` seconds: the bot is blocked from Discord.

        Every request would fail until then, and each refused one counts
        toward the block. A pause already running past that end is kept. A
        close still starts its view's notification (:meth:`start_now`).
        """
        self._on_loop()
        loop = asyncio.get_running_loop()
        ends = loop.time() + delay
        if self._resume is not None:
            if self._resume.when() >= ends:
                return
            self._resume.cancel()
        self._resume = loop.call_later(delay, self._end_pause)

    def paused_for(self) -> float:
        """The seconds left of a pause, or ``0.0`` outside one."""
        if self._resume is None:
            return 0.0
        return max(0.0, self._resume.when() - self._loop.time())

    def _end_pause(self) -> None:
        self._resume = None
        self._start_what_fits()

    def _start_what_fits(self) -> None:
        if self._resume is not None:
            return
        while (self._turns or self._spare_turns) and self._running < self.at_once:
            sparing = self._starts % _SPARE_EVERY == _SPARE_EVERY - 1
            if self._turns and not (sparing and self._spare_turns):
                lane = self._turns.popleft()
                lane.listed = False
                line = lane.waiting
            else:
                lane = self._spare_turns.popleft()
                lane.spare_listed = False
                line = lane.spare
            if line and lane.running < self.per_lane:
                view_id = next(iter(line))
                del line[view_id]
                self._launch(view_id, self._pending[view_id])
            self._settle(lane)

    def _launch(self, view_id: str, entry: _Request) -> None:
        lane = entry.lane
        lane.running += 1
        self._running += 1
        self._starts += 1
        loop = asyncio.get_running_loop()
        entry.place = loop.call_later(_PLACE_SECONDS, self._outstayed, entry)
        # The task's body starts after this call returns, a task factory's
        # included (TaskManager.create_task).
        entry.task = self._store.task_manager.create_task(
            "state_store_notify", self._start(view_id, entry)
        )
        # Also for a task cancelled before it starts, which never runs _start.
        entry.task.add_done_callback(partial(self._finished, view_id, entry))

    def _finished(self, view_id: str, entry: _Request, _task: Any = None) -> None:
        if self._pending.get(view_id) is entry:
            del self._pending[view_id]
        self._give_place_back(entry)

    def _outstayed(self, entry: _Request) -> None:
        """Take the place of a render that has run too long, leaving it running.

        Not cancelled: the change it draws would then never reach its message.
        """
        name = type(entry.view).__qualname__
        if name not in _LONG_RENDER_WARNED:
            _LONG_RENDER_WARNED.add(name)
            logger.warning(
                f"A background redraw of {name} has run for {_PLACE_SECONDS:g}s, so other panels "
                f"no longer wait for it; it goes on running."
                f"\n  Fix: give each call its build_ui() or on_state_changed() awaits a timeout. "
                f"An edit Discord is slow to answer ends by itself, after edit_timeout."
            )
        self._give_place_back(entry)

    def _give_place_back(self, entry: _Request) -> None:
        """Free the place ``entry`` holds, once, and start what then fits."""
        if entry.place is None:
            return
        entry.place.cancel()
        entry.place = None
        lane = entry.lane
        if self._lanes.get(lane.key) is not lane:
            return
        lane.running -= 1
        self._running -= 1
        self._settle(lane)
        self._start_what_fits()

    async def _start(self, view_id: str, entry: _Request) -> None:
        if self._pending.get(view_id) is entry:
            del self._pending[view_id]
        _CLICK_ERRORS.set(entry.clicks)
        render = self._store._safe_notify(view_id, entry.callback, entry.action, entry.state)
        if entry.number is not None:
            render = entry.view._render_late(render, entry.number)
        await render
        if entry.spare and any(at > entry.number for at in entry.view._superseded_at.values()):
            # A click's render asked for after this one kept its content, which was
            # drawn before this one read the state anew.
            self._store._doubt_selected(view_id)
