"""Tests for TaskManager: tracking, cleanup, cancellation, and error handling.

The manager schedules each coroutine directly (wrapped only on a loop with a
task factory) and cleans up through a done-callback, so completion/cancellation
cleanup lands one event-loop tick after the task finishes. Tests await
``asyncio.sleep(0)`` to let that callback run before asserting on the tracking
state.
"""

import asyncio
import gc
import inspect
import logging
import os
import sys
import types
import warnings
import weakref

import pytest
from helpers import eager_tasks, lazy_tasks, needs_eager_tasks

import cascadeui.utils.tasks as tasks_module
from cascadeui.utils.tasks import TaskManager, _bounded_wait, _destroyed, get_task_manager


class TestTaskTracking:
    """Tasks are tracked while in flight and dropped once they finish."""

    async def test_create_task_is_tracked_while_running(self):
        tm = TaskManager()
        started = asyncio.Event()

        async def work():
            started.set()
            await asyncio.sleep(60)

        task = tm.create_task("owner", work())
        await asyncio.wait_for(started.wait(), 5)
        assert tm.get_task_count("owner") == 1

        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_completed_task_is_cleaned_up(self):
        tm = TaskManager()

        async def work():
            return 42

        task = tm.create_task("owner", work())
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)  # let the done-callback run

        assert tm.get_task_count("owner") == 0
        assert task.result() == 42

    async def test_get_task_count_per_owner_and_total(self):
        tm = TaskManager()

        async def work():
            await asyncio.sleep(60)

        tm.create_task("a", work())
        tm.create_task("a", work())
        tm.create_task("b", work())

        assert tm.get_task_count("a") == 2
        assert tm.get_task_count("b") == 1
        assert tm.get_task_count() == 3
        assert tm.get_task_count("missing") == 0

        tm.cancel_tasks("a")
        tm.cancel_tasks("b")
        await asyncio.sleep(0)


class TestCancellation:
    """cancel_tasks cancels in-flight tasks and clears their tracking."""

    async def test_cancel_tasks_cancels_and_cleans_up(self):
        tm = TaskManager()

        async def work():
            await asyncio.sleep(60)

        task = tm.create_task("owner", work())
        await asyncio.sleep(0)  # let it start

        cancelled = tm.cancel_tasks("owner")
        assert cancelled == 1

        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)

        assert tm.get_task_count("owner") == 0
        assert task.cancelled()

    async def test_cancel_tasks_unknown_owner_returns_zero(self):
        tm = TaskManager()
        assert tm.cancel_tasks("nobody") == 0

    async def test_cancel_before_first_step_cleans_up(self):
        """A task cancelled before it runs is still cleaned up, and its
        coroutine never executes a single statement."""
        tm = TaskManager()
        ran = False

        async def work():
            nonlocal ran
            ran = True
            await asyncio.sleep(60)

        task = tm.create_task("owner", work())
        task.cancel()  # before the loop ever runs the task
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)

        assert ran is False
        assert task.cancelled()
        assert tm.get_task_count("owner") == 0

    async def test_cancel_before_first_step_emits_no_orphan_warning(self):
        """A cancel-before-first-step closes the coroutine through the task,
        not a wrapper, so no 'coroutine was never awaited' RuntimeWarning
        fires."""
        tm = TaskManager()

        async def work():
            await asyncio.sleep(60)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            task = tm.create_task("owner", work())
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.sleep(0)
            del task
            gc.collect()

        never_awaited = [w for w in caught if "never awaited" in str(w.message)]
        assert never_awaited == []
        assert tm.get_task_count("owner") == 0

    async def test_under_a_task_factory_a_cancel_before_first_step_closes_the_coroutine(self):
        """With a task factory installed the task first waits for its record,
        so a cancel before its first step never reaches the coroutine it was
        given; that coroutine is closed, not left to warn it was never awaited."""
        loop = asyncio.get_running_loop()
        factory = loop.get_task_factory()
        loop.set_task_factory(lambda loop, coro, **kwargs: asyncio.Task(coro, loop=loop, **kwargs))
        tm = TaskManager()
        ran = False

        async def work():
            nonlocal ran
            ran = True

        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                coro = work()
                task = tm.create_task("owner", coro)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await asyncio.sleep(0)
                del task
                gc.collect()
        finally:
            loop.set_task_factory(factory)

        assert ran is False
        assert inspect.getcoroutinestate(coro) == inspect.CORO_CLOSED
        assert [w for w in caught if "never awaited" in str(w.message)] == []


class TestATaskStartedEagerly:
    """A task factory may run a task inside ``create_task`` (asyncio's
    ``eager_task_factory``), before ``TaskManager`` has recorded it."""

    @pytest.mark.skipif(not os.environ.get("CASCADEUI_EAGER_TASKS"), reason="the eager CI job only")
    async def test_the_eager_job_runs_every_task_eagerly(self):
        """A switch that stopped reaching the loop would pass the eager job
        with nothing run eagerly."""
        ran = []

        async def body():
            ran.append("body")

        task = asyncio.create_task(body())
        assert ran == ["body"]
        await task

    async def test_without_a_task_factory_the_coroutine_is_scheduled_as_given(self):
        tm = TaskManager()

        async def work():
            pass

        coro = work()
        with lazy_tasks():
            task = tm.create_task("owner", coro)
        assert task.get_coro() is coro
        await task

    @needs_eager_tasks
    async def test_the_task_is_recorded_before_its_body_runs(self):
        """Its body ran before the task was recorded, so a teardown or a
        navigation that moves it, run from the body, could not find it."""
        tm = TaskManager()
        seen = []

        async def work():
            seen.append(tm._owners.get(asyncio.current_task()))

        with eager_tasks():
            task = tm.create_task("owner", work())
        await task

        assert seen == ["owner"]


class TestErrorHandling:
    """A failing task is logged once and does not break tracking cleanup."""

    async def test_error_in_task_is_logged(self, caplog):
        tm = TaskManager()

        async def boom():
            raise ValueError("kaboom")

        with caplog.at_level(logging.ERROR, logger="cascadeui.tasks"):
            task = tm.create_task("owner", boom())
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.sleep(0)

        records = [r for r in caplog.records if r.name == "cascadeui.tasks"]
        # Named by its coroutine: an owner is a view's id, which says nothing.
        assert [r.message for r in records] == [
            f"Task error in {boom.__qualname__} for owner owner: kaboom"
        ]
        # Retrieving the error stops asyncio's own log, which carries the traceback.
        assert records[0].exc_info[1] is task.exception()
        assert tm.get_task_count("owner") == 0

    async def test_a_task_a_factory_wraps_is_named_by_its_own_coroutine(self, caplog):
        """With a task factory the task runs a wrapper around the coroutine, whose
        name would say nothing about the failing code."""
        tm = TaskManager()
        loop = asyncio.get_running_loop()

        async def ticker():
            raise ValueError("kaboom")

        loop.set_task_factory(lambda loop, coro, **kw: asyncio.Task(coro, loop=loop, **kw))
        try:
            with caplog.at_level(logging.ERROR, logger="cascadeui.tasks"):
                task = tm.create_task("owner", ticker())
                await asyncio.gather(task, return_exceptions=True)
                await asyncio.sleep(0)
        finally:
            loop.set_task_factory(None)

        records = [r for r in caplog.records if r.name == "cascadeui.tasks"]
        assert [r.message for r in records] == [
            f"Task error in {ticker.__qualname__} for owner owner: kaboom"
        ]
        assert tm._coro_names == {}

    async def test_cancelled_task_is_not_logged_as_error(self, caplog):
        tm = TaskManager()

        async def work():
            await asyncio.sleep(60)

        with caplog.at_level(logging.ERROR, logger="cascadeui.tasks"):
            task = tm.create_task("owner", work())
            await asyncio.sleep(0)
            tm.cancel_tasks("owner")
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.sleep(0)

        assert [
            r
            for r in caplog.records
            if r.levelno >= logging.ERROR and r.name.startswith("cascadeui")
        ] == []


class TestWaitTasks:
    """wait_tasks awaits in-flight tasks and swallows their errors."""

    async def test_wait_tasks_awaits_inflight(self):
        tm = TaskManager()
        done = []

        async def work(n):
            await asyncio.sleep(0.01)
            done.append(n)

        tm.create_task("owner", work(1))
        tm.create_task("owner", work(2))

        await tm.wait_tasks("owner")
        assert sorted(done) == [1, 2]

    async def test_wait_tasks_swallows_errors(self):
        tm = TaskManager()

        async def boom():
            raise ValueError("ignored")

        tm.create_task("owner", boom())
        await tm.wait_tasks("owner")  # must not raise

    async def test_wait_tasks_no_tasks_is_noop(self):
        tm = TaskManager()
        await tm.wait_tasks("nobody")  # must not raise


class TestOwnershipTransfer:
    """A running task can move to another owner and is cancelled with that one."""

    async def test_a_transferred_task_belongs_to_its_new_owner(self):
        tm = TaskManager()
        task = tm.create_task("a", asyncio.sleep(60))

        assert tm._transfer(task, "a", "b") is True
        assert tm.get_task_count("a") == 0
        assert tm.get_task_count("b") == 1

        tm.cancel_tasks("a")
        await asyncio.sleep(0)
        assert not task.done()
        tm.cancel_tasks("b")
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)  # let the done-callback run
        assert tm.get_task_count() == 0

    async def test_a_task_another_owner_holds_is_not_transferred(self):
        tm = TaskManager()
        task = tm.create_task("a", asyncio.sleep(60))

        assert tm._transfer(task, "z", "b") is False
        assert tm.get_task_count("a") == 1

        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class TestTeardownScope:
    """A teardown that cancels its owner's tasks holds back the one running it."""

    async def test_the_running_task_is_cancelled_when_the_scope_closes(self):
        from cascadeui.utils.tasks import _teardown_scope

        tm = TaskManager()
        log = []

        async def teardown():
            with _teardown_scope():
                tm._cancel_for_teardown("owner")
                await asyncio.sleep(0)
                log.append("finished")
            await asyncio.sleep(0)
            log.append("ran on")

        with pytest.raises(asyncio.CancelledError):
            await tm.create_task("owner", teardown())
        assert log == ["finished"]

    async def test_outside_a_scope_the_running_task_is_cancelled_at_once(self):
        tm = TaskManager()
        log = []

        async def teardown():
            tm._cancel_for_teardown("owner")
            await asyncio.sleep(0)
            log.append("finished")

        with pytest.raises(asyncio.CancelledError):
            await tm.create_task("owner", teardown())
        assert log == []

    async def test_a_task_spawned_inside_a_scope_is_not_covered_by_it(self):
        """A spawned task copies its creator's context, scope included."""
        from cascadeui.utils.tasks import _teardown_scope

        tm = TaskManager()
        log = []

        async def spawned():
            tm._cancel_for_teardown("child")
            await asyncio.sleep(0)
            log.append("spawned finished")

        async def teardown():
            with _teardown_scope():
                child = tm.create_task("child", spawned())
                await asyncio.gather(child, return_exceptions=True)

        await asyncio.create_task(teardown())
        assert log == []

    def test_a_scope_destroyed_with_its_loop_cancels_nothing(self):
        """A teardown held back its own task's cancel, then its loop closed
        without cancelling it. Closing the coroutine ran the held cancel on the
        closed loop, which raised "Event loop is closed" in place of the
        GeneratorExit the coroutine is closed with."""
        from cascadeui.utils.tasks import _teardown_scope

        tm = TaskManager()
        loop = asyncio.new_event_loop()

        async def teardown():
            with _teardown_scope():
                tm._cancel_for_teardown("owner")
                await asyncio.Event().wait()

        async def start():
            tm.create_task("owner", teardown())
            for _ in range(5):
                await asyncio.sleep(0)

        loop.run_until_complete(start())
        loop.close()
        for task in asyncio.all_tasks(loop):
            task._log_destroy_pending = False  # destroyed with its loop, by design here
            task.get_coro().close()


class TestTimers:
    """``_call_later`` runs a callback after a delay, and the owner's cancel takes it."""

    async def test_a_timer_runs_its_callback_and_is_no_longer_tracked(self):
        tm = TaskManager()
        fired = asyncio.Event()
        tm._call_later("owner", 0.01, fired.set)
        assert len(tm._timers["owner"]) == 1

        await asyncio.wait_for(fired.wait(), 2)

        assert "owner" not in tm._timers

    @pytest.mark.parametrize("cancel", ["cancel_tasks", "_cancel_for_teardown"])
    async def test_the_owners_cancel_takes_its_timers_only(self, cancel):
        tm = TaskManager()
        fired = []
        mine = tm._call_later("owner", 0.01, fired.append, "mine")
        theirs = tm._call_later("other", 10, fired.append, "theirs")

        getattr(tm, cancel)("owner")
        await asyncio.sleep(0.05)

        assert mine.cancelled()
        assert fired == []
        assert not theirs.cancelled()
        tm.cancel_tasks("other")

    def test_a_timer_pending_when_its_loop_closes_keeps_nothing_alive(self):
        # Held strongly, a timer still waiting when asyncio.run ended kept its
        # callback's owner, a view, alive for as long as the process ran.
        tm = TaskManager()

        class Owner:
            def arm(self):
                pass

        owner = Owner()
        gone = weakref.ref(owner)

        async def schedule():
            tm._call_later("owner", 60, owner.arm)

        asyncio.run(schedule())
        del owner
        gc.collect()

        assert gone() is None
        assert list(tm._timers.get("owner", ())) == []


class TestTasksFromAClosedLoop:
    """A loop that closed before a task ran left it tracked, though it can
    never run: waiting on the owner's tasks from the next loop raised, and the
    task was still counted as active."""

    @staticmethod
    def _left_by_a_closed_loop():
        tm = TaskManager()
        loop = asyncio.new_event_loop()

        async def start():
            tm.create_task("owner", asyncio.sleep(0))

        loop.run_until_complete(start())
        loop.close()
        [left] = tm._tasks["owner"]
        left._log_destroy_pending = False  # it never runs, by design here
        left.get_coro().close()
        return tm

    def test_waiting_on_the_owner_skips_it(self):
        tm = self._left_by_a_closed_loop()

        async def later():
            await asyncio.wait_for(tm.wait_tasks("owner"), 2)

        asyncio.run(later())
        assert tm.get_task_count("owner") == 0

    @pytest.mark.parametrize("owner", ["owner", None])
    def test_it_is_not_counted(self, owner):
        tm = self._left_by_a_closed_loop()

        assert tm.get_task_count(owner) == 0

    @pytest.mark.parametrize("cancel", ["cancel_tasks", "_cancel_for_teardown"])
    def test_it_is_not_counted_as_cancelled(self, cancel):
        tm = self._left_by_a_closed_loop()

        async def later():
            return getattr(tm, cancel)("owner")

        assert asyncio.run(later()) == 0


class TestBoundedWait:
    """The library's bound on its own awaits. ``asyncio.wait_for`` on 3.10 and
    3.11 returned the result when its caller was cancelled as the work
    finished, so a teardown's cancel was lost and the task ran on. Each case
    runs on both ways the bound is taken: ``asyncio.timeout`` from 3.12 and a
    task before it."""

    @pytest.fixture(params=["timeout", "task"])
    def path(self, request, monkeypatch):
        if request.param == "timeout" and sys.version_info < (3, 11):
            pytest.skip("asyncio.timeout needs 3.11")
        monkeypatch.setattr(tasks_module, "_TIMEOUT_CONTEXT", request.param == "timeout")
        return request.param

    async def test_a_cancel_as_the_work_finishes_goes_through(self, path):
        inner = asyncio.get_running_loop().create_future()
        outer = asyncio.ensure_future(_bounded_wait(inner, 10))
        for _ in range(3):
            await asyncio.sleep(0)
        inner.set_result("done")
        outer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer

    async def test_a_lock_acquire_racing_its_timeout_is_not_left_held(self, path):
        lock = asyncio.Lock()
        await lock.acquire()
        asyncio.get_running_loop().call_later(0.05, lock.release)
        try:
            await _bounded_wait(lock.acquire(), 0.05)
        except asyncio.TimeoutError:
            assert not lock.locked()
        else:
            assert lock.locked()
            lock.release()

    async def test_a_lock_taken_as_the_caller_is_cancelled_is_not_left_held(self, path):
        # On the task path the lock was taken in a task of its own and the
        # cancel dropped it, so nothing released it.
        lock = asyncio.Lock()
        await lock.acquire()

        async def caller():
            await _bounded_wait(lock.acquire(), 10)
            try:
                await asyncio.sleep(10)
            finally:
                lock.release()

        outer = asyncio.ensure_future(caller())
        for _ in range(3):
            await asyncio.sleep(0)
        lock.release()  # hands the lock to the waiting acquire
        outer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer
        assert not lock.locked()

    async def test_a_stall_times_out_and_stops_the_work(self, path):
        work = asyncio.ensure_future(asyncio.sleep(10))
        with pytest.raises(asyncio.TimeoutError):
            await _bounded_wait(work, 0.01)
        await asyncio.sleep(0)
        assert work.cancelled()

    async def test_the_works_own_error_comes_through_unchanged(self, path):
        class ConnectTimeout(ConnectionError, asyncio.TimeoutError):
            pass

        async def fail():
            await asyncio.sleep(0)
            raise ConnectTimeout("socket")

        with pytest.raises(ConnectTimeout):
            await _bounded_wait(fail(), 5)

    async def test_work_that_finishes_as_its_timeout_lands_returns_its_result(self, path):
        # A lock acquire that won the race had taken the lock; reporting a
        # timeout left it held with no one to release it.
        async def finishes_anyway():
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                return "finished"

        assert await _bounded_wait(finishes_anyway(), 0.01) == "finished"

    @pytest.mark.skipif(
        not (3, 11) <= sys.version_info < (3, 12),
        reason="3.11.0 to 3.11.2's asyncio.timeout, emulated on the 3.11 line",
    )
    async def test_a_timeout_after_a_caught_cancel_on_3_11_0_is_a_timeout(self, monkeypatch):
        # asyncio.timeout on 3.11.0 to 3.11.2 reported its own expiry as a
        # cancel in a task that had caught one, so a close retried after a
        # cancel raised CancelledError and left its connection open.
        import asyncio.timeouts as timeouts

        async def exit_as_on_3110(self, exc_type, exc_val, exc_tb):
            if self._timeout_handler is not None:
                self._timeout_handler.cancel()
                self._timeout_handler = None
            if self._state is timeouts._State.EXPIRING:
                self._state = timeouts._State.EXPIRED
                if self._task.uncancel() == 0 and exc_type is asyncio.CancelledError:
                    raise TimeoutError
            elif self._state is timeouts._State.ENTERED:
                self._state = timeouts._State.EXITED
            return None

        monkeypatch.setattr(timeouts.Timeout, "__aexit__", exit_as_on_3110)
        outcome = []

        async def retried_after_a_cancel():
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                pass  # caught, as a close's retry does
            try:
                await _bounded_wait(asyncio.sleep(10), 0.01)
            except asyncio.TimeoutError:
                outcome.append("timeout")

        task = asyncio.ensure_future(retried_after_a_cancel())
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.wait({task}, timeout=2)

        assert outcome == ["timeout"]


class TestDestroyedCheck:
    """``_destroyed()`` is True only in a frame a ``GeneratorExit`` unwinds
    through, which in a coroutine means it is being destroyed unfinished. Code
    a live loop runs while one is handled further up, as when a caller leaves
    an async generator early, reads False and cleans up as usual."""

    def test_true_in_each_frame_a_destroyed_coroutine_unwinds(self):
        seen = {}

        @types.coroutine
        def suspend():
            yield

        async def inner():
            try:
                await suspend()
            finally:
                seen["inner finally"] = _destroyed()

        async def outer():
            try:
                await inner()
            except GeneratorExit:
                seen["outer handler"] = _destroyed()
                raise
            finally:
                seen["outer finally"] = _destroyed()

        coro = outer()
        coro.send(None)
        coro.close()

        assert seen == {"inner finally": True, "outer handler": True, "outer finally": True}

    async def test_false_when_a_coroutine_ends_or_is_cancelled(self):
        seen = []

        async def ends():
            try:
                pass
            finally:
                seen.append(_destroyed())

        async def cancelled():
            try:
                raise asyncio.CancelledError()
            finally:
                seen.append(_destroyed())

        await ends()
        with pytest.raises(asyncio.CancelledError):
            await cancelled()

        assert seen == [False, False]

    async def test_false_in_the_cleanup_of_an_async_generator_left_early(self):
        # The loop closes it with GeneratorExit, handled in the generator's own
        # frame: a close it awaits, and an async with exit, run on a live loop.
        seen = {}

        async def close():
            try:
                await asyncio.sleep(0)
            finally:
                seen["awaited close"] = _destroyed()

        class Block:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                try:
                    await asyncio.sleep(0)
                finally:
                    seen["exit"] = _destroyed()

        async def rows():
            async with Block():
                try:
                    yield 1
                finally:
                    await close()

        gen = rows()
        await gen.__anext__()
        await gen.aclose()

        assert seen == {"awaited close": False, "exit": False}


class TestAcquiresAtOnce:
    """``_acquires_at_once`` reads asyncio's own test for whether ``acquire()``
    waits. A count the library kept beside the lock stayed raised when a
    coroutine waiting for it was destroyed, since a destroyed coroutine runs
    no cleanup, and every answer that takes the lock then skipped for the
    view's life."""

    @staticmethod
    def _acquire_returns_at_once(lock):
        """Run ``lock.acquire()`` one step: True when it took the lock without waiting."""
        coro = lock.acquire()
        try:
            coro.send(None)
        except StopIteration:
            lock.release()
            return True
        coro.close()
        return False

    async def test_it_agrees_with_acquire_in_every_state(self):
        from cascadeui.utils.tasks import _acquires_at_once

        lock = asyncio.Lock()
        seen = []

        def check(state):
            expected = self._acquire_returns_at_once(lock)
            seen.append((state, _acquires_at_once(lock), expected))

        check("fresh")
        await lock.acquire()
        check("held")
        ran = asyncio.Event()

        async def waiter():
            async with lock:
                ran.set()

        task = asyncio.create_task(waiter())
        await asyncio.sleep(0)
        check("held, a click in line")
        lock.release()
        assert not lock.locked()
        check("handed to the click in line")
        await task
        check("after the click in line ran")

        await lock.acquire()
        cancelled = asyncio.create_task(waiter())
        await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        lock.release()
        check("after a cancelled waiter")

        assert seen == [
            ("fresh", True, True),
            ("held", False, False),
            ("held, a click in line", False, False),
            ("handed to the click in line", False, False),
            ("after the click in line ran", True, True),
            ("after a cancelled waiter", True, True),
        ]

    async def test_a_waiter_destroyed_while_queued_leaves_nothing_behind(self):
        from cascadeui.utils.tasks import _acquires_at_once

        lock = asyncio.Lock()
        await lock.acquire()

        async def waiter():
            await lock.acquire()

        coro = waiter()
        coro.send(None)
        assert not _acquires_at_once(lock)
        coro.close()
        lock.release()

        assert _acquires_at_once(lock)


class TestSingleton:
    """get_task_manager returns a process-wide singleton."""

    def test_returns_same_instance(self):
        assert get_task_manager() is get_task_manager()
