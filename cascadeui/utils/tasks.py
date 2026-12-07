# // ========================================( Modules )======================================== // #


import asyncio
import contextlib
import contextvars
import functools
import logging
import sys
import weakref
from typing import Any, Awaitable, Callable, Collection, Coroutine, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("cascadeui.tasks")

# From Python 3.12, the bound is asyncio.timeout, as wait_for's own is there.
# Read at each call, so a test can take the task path on any interpreter.
_TIMEOUT_CONTEXT = sys.version_info >= (3, 12)

# // ========================================( Classes )======================================== // #


class _TeardownScope:
    """The task running a teardown, and the owners whose cancel of it is held back."""

    __slots__ = ("task", "owed")

    def __init__(self, task: asyncio.Task):
        self.task = task
        self.owed: List[Tuple["TaskManager", str]] = []


_TEARDOWN: contextvars.ContextVar[Optional[_TeardownScope]] = contextvars.ContextVar(
    "cascadeui_teardown", default=None
)


@contextlib.contextmanager
def _teardown_scope():
    """Hold back cancelling the task that runs a teardown until the teardown ends.

    A teardown cancels its owner's tasks, and it can run in one of them: a
    render the view scheduled, or a task the view's own code started.
    Cancelled at once, that task stops at the teardown's next await and the
    final message edit never lands. Inside this scope the cancel waits for
    the scope to close, and a nested scope in the same task joins the
    outermost, so a parent's exit started from a child's task finishes
    before the child's task is cancelled. A task moved to another owner in
    the meantime (a navigation hands it to the destination) is not cancelled.
    """
    task = asyncio.current_task()
    scope = _TEARDOWN.get()
    # A spawned task copies its creator's context, so an inherited scope
    # belongs to another task and does not cover this one.
    if task is None or (scope is not None and scope.task is task):
        yield
        return
    scope = _TeardownScope(task)
    token = _TEARDOWN.set(scope)
    try:
        yield
    finally:
        _reset_var(_TEARDOWN, token)
        if _destroyed():
            raise
        for manager, owner_id in scope.owed:
            if manager._owners.get(task) == owner_id:
                task.cancel()
                break


def _in_teardown_scope(method):
    """Run an async teardown method inside :func:`_teardown_scope`."""

    @functools.wraps(method)
    async def wrapper(*args, **kwargs):
        with _teardown_scope():
            return await method(*args, **kwargs)

    return wrapper


# A task the library runs user code in for a caller awaiting it, mapped to that caller.
_ACTS_FOR: "weakref.WeakKeyDictionary[asyncio.Future, asyncio.Task]" = weakref.WeakKeyDictionary()


@contextlib.contextmanager
def _acting_for_caller(task: asyncio.Future, caller: Optional[asyncio.Future] = None):
    """Count ``task`` as ``caller``'s own (the running task by default) while it awaits ``task``.

    A ``REGISTRY_PRUNED`` dispatch runs its hooks in a task of its own,
    which the prune that sent it awaits. A hook that waits on a turn the
    prune's caller holds (a reload, a send, a navigation, a close of the
    view whose ``on_load`` pruned) would wait forever, so the waits that
    refuse their own task refuse this one too (:func:`_is_own_task`). A task
    already acting for another keeps that caller.
    """
    if caller is None:
        caller = asyncio.current_task()
    added = caller is not None and task is not caller and task not in _ACTS_FOR
    if added:
        _ACTS_FOR[task] = caller
    try:
        yield
    finally:
        if added and _ACTS_FOR.get(task) is caller:
            del _ACTS_FOR[task]


def _stop_acting_for(tasks, caller: Optional[asyncio.Future]) -> None:
    """End each of ``tasks``' record of acting for ``caller``, before the block that made it ends."""
    for task in tasks:
        if _ACTS_FOR.get(task) is caller:
            del _ACTS_FOR[task]


def _is_own_task(task: Optional[asyncio.Future]) -> bool:
    """Whether ``task`` is the running task, or a caller awaiting the running task.

    The callers are those :func:`_acting_for_caller` records, followed
    through a dispatch started from inside another one.
    """
    if task is None:
        return False
    current = asyncio.current_task()
    seen = set()
    while current is not None and current not in seen:
        if current is task:
            return True
        seen.add(current)
        current = _ACTS_FOR.get(current)
    return False


def _destroyed() -> bool:
    """Whether the calling frame unwinds a ``GeneratorExit``: its coroutine is being destroyed.

    A coroutine whose task was dropped unfinished (its loop closed without
    cancelling it) is closed with ``GeneratorExit``, often with no loop
    running and from another context, so cleanup that awaits, schedules,
    or resets a context variable raises instead. A coroutine's ``finally``
    opens with ``if _destroyed(): raise``, which re-raises that exception and
    skips the cleanup. Only the frames the exception unwinds through count:
    code awaited while it is handled further up, such as the cleanup of a
    user's async generator closed on a live loop, runs as usual.
    """
    exc = sys.exc_info()[1]
    if not isinstance(exc, GeneratorExit):
        return False
    caller = sys._getframe(1)
    tb = exc.__traceback__
    while tb is not None:
        if tb.tb_frame is caller:
            return True
        tb = tb.tb_next
    return False


def _acquires_at_once(lock: asyncio.Lock) -> bool:
    """Whether ``lock.acquire()`` would return without waiting, by asyncio's own test.

    A lock released to a waiting task reads as unlocked until that task
    runs, and a newcomer then queues behind it, so ``locked()`` alone does
    not say whether a caller would wait. asyncio itself drops the waiter of
    a cancelled or destroyed coroutine, so nothing is left to count.
    """
    waiters = lock._waiters
    return not lock.locked() and (waiters is None or all(w.cancelled() for w in waiters))


def _reset_var(var: contextvars.ContextVar, token: contextvars.Token) -> None:
    """Reset ``var`` to before ``token``'s set, unless this runs in another context.

    A context manager's exit runs in the context of whatever closes the
    coroutine using it, and a coroutine whose task was dropped unfinished is
    closed from another context, where the reset raises ``ValueError``. The
    set was made in a context that is gone, so nothing is left to undo, and
    the raise would replace the ``GeneratorExit`` that the coroutine's own
    ``finally`` reads through :func:`_destroyed`.
    """
    try:
        var.reset(token)
    except ValueError:
        pass


async def _bounded_wait(awaitable: Awaitable[Any], timeout: Optional[float]) -> Any:
    """Await ``awaitable``, raising ``asyncio.TimeoutError`` after ``timeout`` seconds.

    ``asyncio.wait_for`` on Python 3.10 and 3.11 returns the result when the caller
    is cancelled just as the work finishes, and the cancel is lost. This keeps
    it: from 3.12 through ``asyncio.timeout``, which ``wait_for`` itself uses
    there, and before 3.12 by running the work as a task, since on 3.11.0 to
    3.11.2 ``asyncio.timeout`` reports its expiry as a cancel in a task that
    has caught one. A timeout cancels the work and waits for it to stop; work
    that finished meanwhile returns its result. On the task path, so does work
    that finished as the caller was cancelled, and the cancel lands at the
    caller's next await, so a lock the work took reaches the caller's cleanup.
    """
    if _TIMEOUT_CONTEXT:
        async with asyncio.timeout(timeout):
            return await awaitable
    task = asyncio.ensure_future(awaitable)
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
    except asyncio.CancelledError:
        if task.done() and not task.cancelled():
            asyncio.current_task().cancel()
            return task.result()
        task.cancel()
        await asyncio.wait((task,))
        raise
    if not done:
        task.cancel()
        await asyncio.wait((task,))
        if task.cancelled():
            raise asyncio.TimeoutError
    return task.result()


def _outside_starter() -> contextvars.Context:
    """A copy of the running context without the click or render the starting code ran in.

    A task or timer started from a click callback or a render runs after that
    click was answered and that render returned. Left bound, the click would
    let its renders claim the click's answer (and skip the view's cooldown),
    and the render's theme and composite state would read as its own.
    """
    from ..state.store import _CURRENT_INTERACTION
    from ..theming.context import _leave_render_context

    context = contextvars.copy_context()
    context.run(_leave_render_context)
    context.run(_CURRENT_INTERACTION.set, None)
    return context


class TaskManager:
    """Tracks background tasks by owner ID with cancellation on teardown."""

    def __init__(self):
        self._tasks: Dict[str, Set[asyncio.Task]] = {}
        self._owners: Dict[asyncio.Task, str] = {}
        # The qualified name of each task's coroutine, for its error log: a
        # task wrapped for a task factory runs another coroutine.
        self._coro_names: Dict[asyncio.Task, str] = {}
        # Held weakly: the loop holds a timer until it fires, and one pending
        # when its loop closes goes with the loop instead of keeping its owner.
        self._timers: Dict[str, "weakref.WeakSet[asyncio.TimerHandle]"] = {}

    def _call_later(
        self, owner_id: str, delay: float, callback: Callable[..., Any], *args: Any
    ) -> asyncio.TimerHandle:
        """Run ``callback(*args)`` after ``delay`` seconds, cancelled with the owner's tasks.

        For a long wait a task would spend asleep: a timer the loop still
        holds when it closes is dropped quietly, where a task still waiting is
        reported as destroyed.
        """

        def fire():
            self._drop_timer(owner_id, handle)
            callback(*args)

        handle = asyncio.get_running_loop().call_later(delay, fire, context=_outside_starter())
        self._timers.setdefault(owner_id, weakref.WeakSet()).add(handle)
        return handle

    def _drop_timer(self, owner_id: str, handle: asyncio.TimerHandle) -> None:
        timers = self._timers.get(owner_id)
        if timers is not None:
            timers.discard(handle)
            if not timers:
                self._timers.pop(owner_id, None)

    def _cancel_timers(self, owner_id: str) -> None:
        for handle in list(self._timers.pop(owner_id, ())):
            handle.cancel()

    def create_task(self, owner_id: str, coro: Coroutine) -> asyncio.Task:
        """Create and track a background task under the given owner ID.

        A loop with a task factory may run the task's first step inside
        ``create_task`` (asyncio's ``eager_task_factory``), before the caller
        has recorded it: here, where a teardown or a navigation that moves it
        finds it, and in the caller's own bookkeeping. Such a task starts its
        body once the caller's code has run, as it does without a factory.

        The task starts outside the code that started it
        (:func:`_outside_starter`): it runs after that click or render
        returned. Every other context variable is copied, as
        ``asyncio.create_task`` copies them.
        """
        wrapped = asyncio.get_running_loop().get_task_factory() is not None
        context = _outside_starter()
        task = context.run(asyncio.create_task, self._recorded_first(coro) if wrapped else coro)
        self._tasks.setdefault(owner_id, set()).add(task)
        self._owners[task] = owner_id
        self._coro_names[task] = getattr(coro, "__qualname__", type(coro).__name__)
        task.add_done_callback(self._on_task_done)
        if wrapped:
            # A task cancelled before its first step never awaits the body.
            task.add_done_callback(lambda _: coro.close())
        return task

    async def _recorded_first(self, coro: Coroutine) -> Any:
        if asyncio.current_task() not in self._owners:
            await asyncio.sleep(0)
        return await coro

    def _on_task_done(self, task: asyncio.Task) -> None:
        """Drop a finished task from tracking and surface any error.

        Runs as a done-callback on the task itself, so cleanup lands one
        event-loop tick after the task finishes. A cancel before the first
        step closes the coroutine rather than orphaning it with a "coroutine
        was never awaited" warning: the task closes it when it was scheduled
        directly, and a second done-callback when it was wrapped for a task
        factory. ``task.exception()`` retrieves the error so
        asyncio does not separately log it as never-retrieved, and the error is
        logged here with its traceback instead; cancellation is not an error
        and is skipped. The owner is read at completion, since a
        task can change owners while it runs. The log names the coroutine
        (``MyView._ticker``), since an owner is a view's id.
        """
        owner_id = self._owners.pop(task, None)
        name = self._coro_names.pop(task, None)
        self._discard(owner_id, task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(f"Task error in {name} for owner {owner_id}: {exc}", exc_info=exc)

    def _discard(self, owner_id: Optional[str], task: asyncio.Task) -> None:
        owned = self._tasks.get(owner_id)
        if owned is not None:
            owned.discard(task)
            if not owned:
                self._tasks.pop(owner_id, None)

    def _transfer(self, task: Optional[asyncio.Task], from_owner: str, to_owner: str) -> bool:
        """Move a running task from one owner to another, if ``from_owner`` holds it."""
        if task is None or task.done() or self._owners.get(task) != from_owner:
            return False
        self._discard(from_owner, task)
        self._tasks.setdefault(to_owner, set()).add(task)
        self._owners[task] = to_owner
        return True

    def _live(self, owner_id: str) -> List[asyncio.Task]:
        """The owner's tasks, after dropping any whose loop has closed.

        A loop closed before a task ran, or before its cleanup did (a test
        runner's, or one a program closed itself), would otherwise leave it
        tracked though it can never run: counted as active, and raising when
        the next loop waits on it.
        """
        tasks = []
        for task in list(self._tasks.get(owner_id, ())):
            if task.get_loop().is_closed():
                self._owners.pop(task, None)
                self._coro_names.pop(task, None)
                self._discard(owner_id, task)
            else:
                tasks.append(task)
        return tasks

    def cancel_tasks(self, owner_id: str) -> int:
        """Cancel all tasks and timers for the given owner ID; return the tasks cancelled."""
        self._cancel_timers(owner_id)
        count = 0
        for task in self._live(owner_id):
            if not task.done():
                task.cancel()
                count += 1

        return count

    def _cancel_for_teardown(
        self, owner_id: str, *, keep_caller: bool = False, spare: Collection[asyncio.Task] = ()
    ) -> int:
        """Cancel the owner's tasks, holding back the one running this teardown.

        Behaves as :meth:`cancel_tasks` outside a :func:`_teardown_scope`
        opened in the current task. With ``keep_caller`` the running task is
        left alone entirely, for a teardown the caller goes on to handle: a
        failed send, whose caller is still handling the exception. Tasks in
        ``spare`` are left running too.
        """
        self._cancel_timers(owner_id)
        scope = _TEARDOWN.get()
        current = asyncio.current_task()
        held = scope.task if scope is not None and scope.task is current else None
        count = 0
        for task in self._live(owner_id):
            if task.done():
                continue
            if (keep_caller and task is current) or task in spare:
                continue
            if task is held:
                scope.owed.append((self, owner_id))
                continue
            task.cancel()
            count += 1
        return count

    def get_task_count(self, owner_id: Optional[str] = None) -> int:
        """Get the count of active tasks, optionally filtered by owner."""
        if owner_id is not None:
            return len(self._live(owner_id))

        return sum(len(self._live(owner)) for owner in list(self._tasks))

    async def wait_tasks(self, owner_id: str) -> None:
        """Await all in-flight tasks under the given owner.

        Snapshots the current set so tasks spawned by awaited callbacks do
        not extend the wait indefinitely. Exceptions inside tasks are already
        logged by ``_on_task_done``; this helper swallows them so a single
        failing subscriber does not abort the flush.
        """
        tasks = self._live(owner_id)
        if not tasks:
            return
        await asyncio.gather(*tasks, return_exceptions=True)


# Singleton instance
_task_manager = None


def get_task_manager():
    """Get the global task manager instance."""
    global _task_manager
    if _task_manager is None:
        _task_manager = TaskManager()
    return _task_manager
