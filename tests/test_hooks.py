"""Tests for event hooks (on/off lifecycle observation)."""

import copy
import functools

import pytest
from helpers import signatures_compare_with_type, until

from cascadeui.state.singleton import get_store
from cascadeui.utils.hooks import is_async_callable


class TestEventHooks:
    """Store on/off hooks fire on matching actions and survive hook failures."""

    async def test_hook_fires_on_matching_action(self):
        store = get_store()
        received = []

        async def my_hook(action, state):
            received.append(action["type"])

        store.on("view_created", my_hook)

        # Use a simple reducer to handle the action
        async def reducer(action, state):
            new = copy.deepcopy(state)
            new["views"]["test_view"] = {"id": "test_view"}
            return new

        store._register_reducer("VIEW_CREATED", reducer)
        await store.dispatch("VIEW_CREATED", {"view_id": "test_view"})

        assert "VIEW_CREATED" in received

    async def test_off_removes_hook(self):
        store = get_store()
        received = []

        async def my_hook(action, state):
            received.append(action["type"])

        store.on("view_destroyed", my_hook)
        store.off("view_destroyed", my_hook)

        await store.dispatch("VIEW_DESTROYED", {"view_id": "x"})
        assert received == []

    async def test_failing_hook_does_not_break_dispatch(self):
        store = get_store()
        post_hook_received = []

        async def bad_hook(action, state):
            raise RuntimeError("Hook exploded")

        async def good_handler(state, action):
            post_hook_received.append(action["type"])

        store.on("MY_ACTION", bad_hook)
        store.subscribe("hook-test-sub", good_handler)

        # Dispatch should complete without raising
        result = await store.dispatch("MY_ACTION", {})
        await store._flush_notifications()
        assert result is not None
        # Subscriber still fires even when a hook raised.
        assert "MY_ACTION" in post_hook_received

    async def test_hooks_and_subscribers_both_fire(self):
        """Under fire-and-forget dispatch, hooks and subscribers run
        concurrently rather than in a strict order. Both must fire, but
        the sequence is not guaranteed -- hooks often win the race
        because they await inline while subscribers are scheduled tasks.
        """
        store = get_store()
        fired = set()

        async def subscriber(state, action):
            fired.add("subscriber")

        async def hook(action, state):
            fired.add("hook")

        store.subscribe("order-sub", subscriber)
        store.on("ORDER_TEST", hook)

        await store.dispatch("ORDER_TEST", {})
        await store._flush_notifications()

        assert fired == {"subscriber", "hook"}

    async def test_raw_action_type_as_hook_name(self):
        """You can pass the raw action type directly to on()."""
        store = get_store()
        received = []

        async def hook(action, state):
            received.append(action["type"])

        store.on("CUSTOM_ACTION", hook)
        await store.dispatch("CUSTOM_ACTION", {})
        assert "CUSTOM_ACTION" in received

    async def test_multiple_hooks_same_event(self):
        store = get_store()
        received = []

        async def hook_a(action, state):
            received.append("a")

        async def hook_b(action, state):
            received.append("b")

        store.on("MULTI_HOOK", hook_a)
        store.on("MULTI_HOOK", hook_b)

        await store.dispatch("MULTI_HOOK", {})
        assert received == ["a", "b"]

    @staticmethod
    async def _run(batched, dispatches):
        store = get_store()
        if batched:
            async with store.batch():
                for action_type in dispatches:
                    await store.dispatch(action_type, {})
        else:
            for action_type in dispatches:
                await store.dispatch(action_type, {})

    @pytest.mark.parametrize("batched", [False, True])
    async def test_a_hook_that_removes_itself_leaves_the_next_hook_called(self, batched):
        # Hooks were read from the live list, so removing one mid-pass made the
        # hook after it miss the action; a batch read them all up front, so
        # the removed hook ran again for the next action.
        store = get_store()
        calls = []

        def once(action, state):
            calls.append("once")
            store.off("PING", once)

        store.on("PING", once)
        store.on("PING", lambda action, state: calls.append("other"))
        await self._run(batched, ["PING", "PING"])
        assert calls == ["once", "other", "other"]

    @pytest.mark.parametrize("batched", [False, True])
    async def test_a_hook_removed_by_another_is_not_called_afterwards(self, batched):
        store = get_store()
        calls = []

        def later(action, state):
            calls.append(("later", action["type"]))

        def remover(action, state):
            calls.append(("remover", action["type"]))
            store.off("PING", later)
            store.off("PONG", later)

        store.on("PING", remover)
        store.on("PING", later)
        store.on("PONG", later)
        await self._run(batched, ["PING", "PONG"])
        assert calls == [("remover", "PING")]

    @pytest.mark.parametrize("batched", [False, True])
    async def test_a_hook_added_during_a_dispatch_is_called_from_the_next_action(self, batched):
        store = get_store()
        calls = []

        def added(action, state):
            calls.append(("added", action["type"]))

        def adder(action, state):
            calls.append(("adder", action["type"]))
            store.on("PING", added)
            store.on("PONG", added)

        store.on("PING", adder)
        await self._run(batched, ["PING", "PONG"])
        assert calls == [("adder", "PING"), ("added", "PONG")]

    async def test_a_hook_whose_eq_expects_its_own_type_is_called(self, monkeypatch):
        # Registrations were compared with ==, which called this __eq__ with
        # another hook, and dispatch() raised for every action. on() reads the
        # hook's signature too, which compared it with type on 3.12 and earlier.
        signatures_compare_with_type(monkeypatch)
        store = get_store()
        calls = []

        class Tagged:
            tag = "t"

            def __eq__(self, other):
                return self.tag == other.tag

            __hash__ = object.__hash__

            def __call__(self, action, state):
                calls.append("tagged")

        store.on("PING", lambda action, state: calls.append("plain"))
        store.on("PING", Tagged())
        await store.dispatch("PING", {})
        assert calls == ["plain", "tagged"]

    async def test_off_removes_one_registration_of_a_callback_registered_twice(self):
        store = get_store()
        calls = []

        def twice(action, state):
            calls.append("twice")

        def remover(action, state):
            calls.append("remover")
            if calls.count("remover") == 1:
                store.off("PING", twice)

        store.on("PING", remover)
        store.on("PING", twice)
        store.on("PING", twice)
        await store.dispatch("PING", {})
        await store.dispatch("PING", {})
        assert calls == ["remover", "twice", "remover", "twice"]

    async def test_off_of_an_equal_callback_skips_the_registration_it_removed(self):
        # off() removes the first registration equal to its argument; the
        # equal callback still registered is the one called.
        store = get_store()
        calls = []

        class Named:
            def __init__(self, name):
                self.name = name

            def __eq__(self, other):
                return isinstance(other, Named)

            __hash__ = object.__hash__

            def __call__(self, action, state):
                calls.append(self.name)

        first, second = Named("first"), Named("second")

        def remover(action, state):
            calls.append("remover")
            store.off("PING", second)

        store.on("PING", remover)
        store.on("PING", first)
        store.on("PING", second)
        await store.dispatch("PING", {})
        assert calls == ["remover", "second"]

    def test_a_hook_that_cannot_take_action_and_state_is_refused(self):
        """It raised on every matching action, logged and skipped, far from
        the on() that registered it."""
        store = get_store()
        before = list(store._hooks.get("VIEW_CREATED", []))
        with pytest.raises(
            TypeError, match=r"on\('view_created'\) .* cannot be called with \(action, state\)"
        ):
            store.on("view_created", lambda action: None)

        assert store._hooks.get("VIEW_CREATED", []) == before

    @pytest.mark.parametrize(
        "hook_name, error", [(5, TypeError), (None, TypeError), ("", ValueError)]
    )
    def test_a_hook_name_that_names_no_action_is_refused(self, hook_name, error):
        """Each registered a hook no dispatch could fire, with nothing said."""
        store = get_store()
        before = {name: list(hooks) for name, hooks in store._hooks.items()}
        with pytest.raises(error, match=r"on\(\): an action type must be a non-empty string"):
            store.on(hook_name, lambda action, state: None)

        assert {name: list(hooks) for name, hooks in store._hooks.items()} == before


class TestAHookGetsTheStateItsSubscribersGot:
    """A hook is handed the state the action's subscribers were handed.

    Hooks run after the dispatching view's redraw, and read the store's state when they
    ran: a second click's change committed during that redraw reached the first click's
    hook, so a hook counting votes counted the later one twice.
    """

    @staticmethod
    def _store_with_counter():
        store = get_store()

        async def add(action, state):
            new = copy.deepcopy(state)
            new["application"]["count"] = new["application"].get("count", 0) + 1
            return new

        store._register_reducer("COUNT_ADDED", add)
        return store

    @pytest.mark.parametrize("profiled", [False, True], ids=["plain", "profiled"])
    async def test_a_change_committed_during_the_redraw_does_not_reach_the_hook(self, profiled):
        import asyncio

        store = self._store_with_counter()
        if profiled:
            store.enable_perf()
        heard, rendered = [], []
        gate = asyncio.Event()

        async def acting(state, action):
            if action["type"] == "COUNT_ADDED":
                rendered.append(state["application"]["count"])
                if len(rendered) == 1:
                    await gate.wait()

        async def hook(action, state):
            heard.append(state["application"]["count"])

        store.subscribe("acting-view", acting)
        store.on("COUNT_ADDED", hook)
        try:
            first = asyncio.create_task(store.dispatch("COUNT_ADDED", source_id="acting-view"))
            await until(lambda: rendered or first.done())
            assert not first.done(), "the first dispatch ended before its subscriber rendered"
            await store.dispatch("COUNT_ADDED")
            gate.set()
            await first
            await store._flush_notifications()
        finally:
            gate.set()
            store.unsubscribe("acting-view")
            store.off("COUNT_ADDED", hook)
            store.disable_perf()

        assert rendered[0] == 1
        assert heard == [2, 1], "each hook reads the count its own action left"

    async def test_inside_a_batch_every_hook_gets_the_state_the_batch_left(self):
        store = self._store_with_counter()
        heard = []

        async def hook(action, state):
            heard.append((action["type"], state["application"]["count"]))

        store.on("COUNT_ADDED", hook)
        store.on("batch_complete", hook)
        try:
            async with store.batch():
                await store.dispatch("COUNT_ADDED")
                await store.dispatch("COUNT_ADDED")
        finally:
            store.off("COUNT_ADDED", hook)
            store.off("batch_complete", hook)

        assert heard == [("COUNT_ADDED", 2), ("COUNT_ADDED", 2), ("BATCH_COMPLETE", 2)]

    @pytest.mark.parametrize("profiled", [False, True], ids=["plain", "profiled"])
    async def test_a_change_committed_during_a_batch_redraw_does_not_reach_its_hooks(
        self, profiled
    ):
        import asyncio

        store = self._store_with_counter()
        if profiled:
            store.enable_perf()
        heard, rendered = [], []
        gate = asyncio.Event()

        async def acting(state, action):
            if action["type"] == "BATCH_COMPLETE":
                rendered.append(state["application"]["count"])
                await gate.wait()

        async def hook(action, state):
            heard.append((action["type"], state["application"]["count"]))

        async def batched():
            async with store.batch(source_id="acting-view"):
                await store.dispatch("COUNT_ADDED")
                await store.dispatch("COUNT_ADDED")

        store.subscribe("acting-view", acting)
        store.on("batch_complete", hook)
        try:
            batch = asyncio.create_task(batched())
            await until(lambda: rendered or batch.done())
            assert not batch.done(), "the batch ended before its subscriber rendered"
            await store.dispatch("COUNT_ADDED")
            gate.set()
            await batch
            await store._flush_notifications()
        finally:
            gate.set()
            store.unsubscribe("acting-view")
            store.off("batch_complete", hook)
            store.disable_perf()

        assert rendered[0] == 2
        assert heard == [("BATCH_COMPLETE", 2)], "the batch's hooks read the state it left"


class TestAwaitMaybe:
    """The shared helper the whole sync-or-async contract rests on.

    Fifty-eight call sites resolve a caller's return value through it. Each
    proves it indirectly at best, so a regression here would surface as
    fifty-eight unrelated symptoms rather than one named failure.
    """

    async def test_plain_value_passes_through(self):
        from cascadeui.utils.hooks import await_maybe

        assert await await_maybe(42) == 42

    async def test_none_passes_through(self):
        from cascadeui.utils.hooks import await_maybe

        assert await await_maybe(None) is None

    async def test_coroutine_is_awaited(self):
        from cascadeui.utils.hooks import await_maybe

        async def work():
            return "resolved"

        assert await await_maybe(work()) == "resolved"

    async def test_result_of_an_async_dunder_call_is_awaited(self):
        """The shape ``inspect.iscoroutinefunction`` answers False for."""
        from cascadeui.utils.hooks import await_maybe

        class AsyncCallable:
            async def __call__(self):
                return "resolved"

        assert await await_maybe(AsyncCallable()()) == "resolved"

    async def test_result_of_a_partial_around_a_coroutine_function_is_awaited(self):
        import functools

        from cascadeui.utils.hooks import await_maybe

        async def work():
            return "resolved"

        assert await await_maybe(functools.partial(work)()) == "resolved"

    async def test_a_falsy_awaitable_result_is_still_returned(self):
        """Resolution keys on awaitability, not truthiness -- a hook that
        legitimately returns False or 0 must not be mistaken for one that
        returned nothing."""
        from cascadeui.utils.hooks import await_maybe

        async def work():
            return False

        assert await await_maybe(work()) is False


class TestIsAsyncCallable:
    """The predicate the refusal seams read to reject an async override.

    It answers one question (would calling this produce a coroutine?)
    for every shape a hook can be supplied as. A shape it cannot see is a
    refusal that silently does not happen, and the failures these seams
    guard against are silent by nature: a coroutine repr rendered as a
    button label or a leaderboard row.
    """

    async def _async_fn(self):
        return "x"

    def _sync_fn(self):
        return "x"

    def test_bare_async_def(self):
        async def fn():
            return 1

        assert is_async_callable(fn) is True

    def test_staticmethod_wrapping_async(self):
        """The shape a class body must use for a plain-function hook.

        Read out of ``cls.__dict__`` the descriptor has not resolved, so
        the wrapper answers False to the naive check while calling it
        still produces a coroutine.
        """

        async def fn():
            return 1

        assert is_async_callable(staticmethod(fn)) is True

    def test_classmethod_wrapping_async(self):
        async def fn(cls):
            return 1

        assert is_async_callable(classmethod(fn)) is True

    def test_async_generator_function(self):
        """A stray ``yield`` in an ``async def``. Neither a coroutine
        function nor awaitable, and truthy when called."""

        async def fn():
            yield 1

        assert is_async_callable(fn) is True

    def test_partial_around_async(self):
        async def fn(a):
            return a

        assert is_async_callable(functools.partial(fn, 1)) is True

    def test_instance_with_async_call(self):
        class Callable:
            async def __call__(self):
                return 1

        assert is_async_callable(Callable()) is True

    @pytest.mark.parametrize(
        "supplied",
        [
            lambda: 1,
            staticmethod(lambda: 1),
            classmethod(lambda cls: 1),
            functools.partial(lambda a: a, 1),
        ],
        ids=["lambda", "staticmethod", "classmethod", "partial"],
    )
    def test_synchronous_shapes_are_not_flagged(self, supplied):
        """A false positive refuses a legitimate override at import."""
        assert is_async_callable(supplied) is False

    def test_instance_with_sync_call(self):
        class Callable:
            def __call__(self):
                return 1

        assert is_async_callable(Callable()) is False


class TestRefusalSeamsShareOnePredicate:
    """Every seam that refuses an async hook refuses the same set.

    The seams that read a hook off a class body and the seams that take one
    as an argument were hardened separately, and the argument seams kept a
    narrower check. A consumer cannot see which kind of seam they are using,
    so a shape refused at one and accepted at another is the library
    disagreeing with itself.
    """

    @staticmethod
    async def _async_fn(*args):
        return True

    @staticmethod
    async def _async_gen(*args):
        yield True

    def _shapes(self):
        class AsyncCall:
            async def __call__(self, *args):
                return True

        return [
            ("plain", self._async_fn),
            ("staticmethod", staticmethod(self._async_fn)),
            ("async generator", self._async_gen),
            ("async __call__", AsyncCall()),
        ]

    def test_collapsible_reveal_refuses_every_async_shape(self):
        from cascadeui import Collapsible

        for label, fn in self._shapes():
            with pytest.raises(TypeError, match="synchronous"):
                Collapsible(label="x", reveal=fn, key=f"probe_{label}")

    def test_wizard_step_condition_refuses_every_async_shape(self):
        from cascadeui.views.patterns.types import _normalize_steps

        for label, fn in self._shapes():
            step = {"label": "A", "builder": lambda: [], "condition": fn}
            with pytest.raises(TypeError, match="synchronous"):
                _normalize_steps([step], None, "W")

    def test_subscribe_selector_refuses_every_async_shape(self):
        from cascadeui.state.singleton import get_store

        store = get_store()

        async def _callback(state, action):
            return None

        for label, fn in self._shapes():
            with pytest.raises(TypeError, match="synchronous"):
                store.subscribe(f"probe_{label}", _callback, selector=fn)

    def test_synchronous_hooks_still_pass_every_seam(self):
        """A false positive here refuses a legitimate callable at construction."""
        from cascadeui import Collapsible
        from cascadeui.views.patterns.types import _normalize_steps

        def plain(*args):
            return []

        for label, fn in (("def", plain), ("lambda", lambda *a: [])):
            Collapsible(label="x", reveal=fn, key=f"sync_{label}")
            _normalize_steps([{"label": "A", "builder": lambda: [], "condition": fn}], None, "W")


# // ========================================( Post-event hook signatures )======================================== // #


async def _takes_nothing(self):
    pass


async def _takes_one(self, a):
    pass


async def _takes_two(self, a, b):
    pass


def _hook_cases():
    from cascadeui import Collapsible, PaginatedRegion, StatefulLayoutView, StatefulView
    from cascadeui.views.patterns import (
        FormLayoutView,
        PaginatedLayoutView,
        TabLayoutView,
        WizardLayoutView,
        WizardView,
    )

    return [
        (StatefulLayoutView, "on_replaced", _takes_one),
        (StatefulLayoutView, "on_session_ended", _takes_nothing),
        (StatefulLayoutView, "on_state_changed", _takes_two),
        (StatefulView, "on_state_changed", _takes_nothing),
        (StatefulLayoutView, "on_message_delete", _takes_one),
        (StatefulLayoutView, "on_message_gone", _takes_one),
        (PaginatedLayoutView, "on_page_changed", _takes_nothing),
        (TabLayoutView, "on_tab_switched", _takes_nothing),
        (WizardLayoutView, "on_step_entered", _takes_nothing),
        (WizardLayoutView, "on_step_exited", _takes_two),
        (WizardLayoutView, "on_validation_failed", _takes_two),
        (WizardView, "on_validation_failed", _takes_two),
        (FormLayoutView, "on_field_changed", _takes_two),
        (PaginatedRegion, "on_page_changed", _takes_nothing),
        (Collapsible, "on_toggle", _takes_nothing),
    ]


class TestPostEventHookSignatures:
    """An override of a hook the library runs after an event, which cannot
    take the hook's arguments, is refused when the class is defined.

    These hooks run where the library logs what a hook raises and goes on
    (``call_hook_safe``, a state notification, the cleanup of a deleted
    message), so the override raised ``TypeError`` on every event and never
    ran, with a log line as the only trace. A view whose ``on_message_delete``
    could not run was never torn down.
    """

    @pytest.mark.parametrize(
        "case", range(len(_hook_cases())), ids=[f"{b.__name__}.{h}" for b, h, _ in _hook_cases()]
    )
    def test_a_hook_that_cannot_take_its_arguments_is_refused(self, case):
        base, hook, bad = _hook_cases()[case]
        with pytest.raises(TypeError, match=rf"Bad\.{hook}\(\) cannot be called with"):
            type("Bad", (base,), {hook: bad})

    def test_signatures_that_take_the_arguments_are_accepted(self):
        from cascadeui import PaginatedRegion
        from cascadeui.views.patterns import WizardLayoutView

        async def with_default(self, step_index, error, interaction=None):
            pass

        async def star_args(self, *args):
            pass

        type("Defaulted", (WizardLayoutView,), {"on_validation_failed": with_default})
        type("Starred", (WizardLayoutView,), {"on_step_entered": star_args})
        type("Static", (PaginatedRegion,), {"on_page_changed": staticmethod(lambda page: None)})

        from cascadeui import StatefulLayoutView

        def plain_render(self, state):
            pass

        async def render_with_default(self, state, action=None):
            pass

        type("Plain", (StatefulLayoutView,), {"on_state_changed": plain_render})
        type("Defaulted", (StatefulLayoutView,), {"on_state_changed": render_with_default})

    def test_the_message_names_the_signature_to_write(self):
        from cascadeui.views.patterns import WizardLayoutView

        with pytest.raises(
            TypeError, match=r"Fix: async def on_validation_failed\(self, step_index, error, "
        ):
            type("Old", (WizardLayoutView,), {"on_validation_failed": _takes_two})
