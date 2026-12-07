"""Tests for computed state and derived values (@computed decorator)."""

import copy

import pytest

from cascadeui.state.computed import ComputedValue, computed
from cascadeui.state.singleton import get_store


class TestComputedValue:
    """ComputedValue caches derived state and invalidates on input change."""

    def test_correct_value_on_first_access(self):
        store = get_store()

        cv = ComputedValue(
            name="total",
            selector=lambda s: s.get("application", {}).get("counts", {}),
            compute_fn=lambda counts: sum(counts.values()) if counts else 0,
        )
        store._register_computed("total", cv)

        store.state["application"]["counts"] = {"a": 1, "b": 2, "c": 3}
        assert store.computed["total"] == 6

    def test_cached_when_input_unchanged(self):
        store = get_store()
        call_count = 0

        def counting_fn(counts):
            nonlocal call_count
            call_count += 1
            return sum(counts.values()) if counts else 0

        cv = ComputedValue(
            name="cached_total",
            selector=lambda s: s.get("application", {}).get("counts", {}),
            compute_fn=counting_fn,
        )
        store._register_computed("cached_total", cv)

        store.state["application"]["counts"] = {"x": 10}

        # First access computes
        assert store.computed["cached_total"] == 10
        assert call_count == 1

        # Second access with same input should use cache
        assert store.computed["cached_total"] == 10
        assert call_count == 1

    def test_recomputes_when_state_changes(self):
        store = get_store()

        cv = ComputedValue(
            name="dynamic",
            selector=lambda s: s.get("application", {}).get("val", 0),
            compute_fn=lambda v: v * 2,
        )
        store._register_computed("dynamic", cv)

        store.state["application"]["val"] = 5
        assert store.computed["dynamic"] == 10

        store.state["application"]["val"] = 7
        assert store.computed["dynamic"] == 14

    def test_decorator_registration(self):
        store = get_store()

        @computed(selector=lambda s: s.get("application", {}).get("items", []))
        def item_count(items):
            return len(items)

        store.state["application"]["items"] = [1, 2, 3]
        assert store.computed["item_count"] == 3

    def test_missing_name_raises_key_error(self):
        store = get_store()

        with pytest.raises(KeyError, match="nonexistent"):
            _ = store.computed["nonexistent"]

    def test_contains_check(self):
        store = get_store()

        cv = ComputedValue(
            name="exists",
            selector=lambda s: None,
            compute_fn=lambda _: None,
        )
        store._register_computed("exists", cv)

        assert "exists" in store.computed
        assert "nope" not in store.computed

    def test_registration_survives_store_reset(self):
        # @computed binds at module import; fresh StateStore instances (e.g.
        # between tests, or any code that replaces the singleton) must re-seed
        # from the module-level registry so previously-decorated values remain
        # accessible as store.computed[name].
        from cascadeui.state import singleton
        from cascadeui.state.computed import _COMPUTED_REGISTRY

        @computed(selector=lambda s: s.get("application", {}).get("reset_marker", 0))
        def reset_marker(val):
            return val + 1

        assert "reset_marker" in _COMPUTED_REGISTRY

        # Simulate a store reset: drop the singleton and read a fresh one.
        # BOTH holders have to go, as conftest documents. StateStore keeps
        # its own ``_instance`` on the class, so clearing only the module
        # global hands back the same object with its ``_computed`` dict
        # already populated -- the reseed loop this test names would never
        # run and the assertion below would pass without it.
        from cascadeui.state.store import StateStore

        stale = get_store()
        StateStore._instance = None
        singleton._store_instance = None
        fresh = get_store()
        assert fresh is not stale

        assert "reset_marker" in fresh.computed
        fresh.state["application"]["reset_marker"] = 10
        assert fresh.computed["reset_marker"] == 11

        # Cleanup: keep the registry clean for neighboring tests.
        _COMPUTED_REGISTRY.pop("reset_marker", None)

    def test_invalidate_forces_recompute(self):
        store = get_store()
        call_count = 0

        def counting_fn(val):
            nonlocal call_count
            call_count += 1
            return val

        cv = ComputedValue(
            name="invalidatable",
            selector=lambda s: s.get("application", {}).get("x", 0),
            compute_fn=counting_fn,
        )
        store._register_computed("invalidatable", cv)

        store.state["application"]["x"] = 42
        assert store.computed["invalidatable"] == 42
        assert call_count == 1

        # Invalidate and access again with same input
        cv.invalidate()
        assert store.computed["invalidatable"] == 42
        assert call_count == 2  # Recomputed


class TestComputedMemoAgainstInPlaceMutation:
    """The memo holds a copy of its input, not a reference to it.

    A selector returns a slice of live state. Storing that slice by
    reference made the change check compare the slice against itself, so
    a slot mutated in place (which ``access_slot`` does by design, on
    the live state ``seed_initial_state`` hands it) left the cached
    result standing. A later correct replacement did not rescue it: the
    aliased reference already equalled the new value while the cached
    result predated it, so the stale answer was permanent.
    """

    def test_in_place_mutation_invalidates(self):
        cv = ComputedValue(
            name="votes",
            selector=lambda s: s.get("application", {}).get("votes", {}),
            compute_fn=lambda v: sum(v.values()),
        )
        state = {"application": {"votes": {"a": 1}}}

        assert cv.get(state) == 1
        state["application"]["votes"]["a"] = 100
        assert cv.get(state) == 100

    def test_replacement_after_in_place_mutation_invalidates(self):
        """The half that made it permanent rather than merely stale."""
        cv = ComputedValue(
            name="votes",
            selector=lambda s: s.get("application", {}).get("votes", {}),
            compute_fn=lambda v: sum(v.values()),
        )
        state = {"application": {"votes": {"a": 1}}}

        cv.get(state)
        state["application"]["votes"]["a"] = 100
        state["application"]["votes"] = {"a": 100}
        assert cv.get(state) == 100

    def test_unchanged_input_still_hits_the_cache(self):
        calls = []

        cv = ComputedValue(
            name="counted",
            selector=lambda s: s.get("application", {}).get("x", 0),
            compute_fn=lambda v: calls.append(v) or v,
        )
        state = {"application": {"x": 7}}

        assert [cv.get(state) for _ in range(4)] == [7, 7, 7, 7]
        assert len(calls) == 1

    def test_uncopyable_input_recomputes_rather_than_trusting_a_reference(self):
        class Uncopyable:
            def __deepcopy__(self, memo):
                raise TypeError("cannot copy")

            def __eq__(self, other):
                return True

        calls = []
        payload = Uncopyable()
        cv = ComputedValue(
            name="uncopyable",
            selector=lambda s: payload,
            compute_fn=lambda v: calls.append(1) or "value",
        )

        assert cv.get({}) == "value"
        assert cv.get({}) == "value"
        assert len(calls) == 2, "an input it cannot copy is an input it cannot verify"


class TestComputedSelectorValidation:
    """``@computed`` refuses a selector it cannot call.

    The selector runs inside the memo comparison, which is synchronous.
    An async one handed back a coroutine that the compute function then
    used as data, failing downstream with a message naming neither the
    decorator nor the argument. A non-callable was not checked at all.
    """

    def test_async_selector_rejected(self):
        async def selector(state):
            return state

        with pytest.raises(TypeError, match="must be synchronous"):
            computed(selector=selector)(lambda value: value)

    def test_async_dunder_call_selector_rejected(self):
        class AsyncCallable:
            async def __call__(self, state):
                return state

        with pytest.raises(TypeError, match="must be synchronous"):
            computed(selector=AsyncCallable())(lambda value: value)

    def test_non_callable_selector_rejected(self):
        with pytest.raises(TypeError, match="must be a callable"):
            computed(selector="application")(lambda value: value)

    def test_a_selector_that_cannot_take_the_state_is_refused(self):
        with pytest.raises(
            TypeError, match=r"@computed selector= .* cannot be called with \(state\)"
        ):
            computed(selector=lambda: 1)

    def test_a_function_that_cannot_take_the_selected_value_is_refused(self):
        """Reading the value raised from inside ``store.computed[...]``,
        naming neither the decorator nor the function."""
        from cascadeui.state.computed import _COMPUTED_REGISTRY

        with pytest.raises(TypeError, match=r"@computed .* cannot be called with \(selected\)"):

            @computed(selector=lambda s: s)
            def no_argument_total():
                return 0

        assert "no_argument_total" not in _COMPUTED_REGISTRY

    def test_synchronous_selector_accepted(self):
        store = get_store()

        @computed(selector=lambda s: s.get("application", {}).get("accepted", 0))
        def accepted_total(value):
            return value + 1

        store.state["application"]["accepted"] = 4
        assert store.computed["accepted_total"] == 5


@pytest.fixture
def registry():
    """Remove the names a test registers, so the name rule sees no leftovers."""
    from cascadeui.state.computed import _COMPUTED_REGISTRY

    before = set(_COMPUTED_REGISTRY)
    yield _COMPUTED_REGISTRY
    for name in set(_COMPUTED_REGISTRY) - before:
        _COMPUTED_REGISTRY.pop(name, None)
        get_store()._computed.pop(name, None)


def _in_module(module_name, source):
    """Run ``source`` as the body of a module named ``module_name``, as a cog file is run."""
    import types

    module = types.ModuleType(module_name)
    exec(source, module.__dict__)
    return module


class TestAComputeThatRaises:
    """A compute function that raises leaves nothing cached.

    The input was stored before the function ran, so after a raise the cache paired the
    new input with the result from before it, and the next read with the same input
    returned that old result as current, with nothing raised.
    """

    def test_the_next_read_runs_the_function_again(self, registry):
        failing = {"on": False}

        @computed(selector=lambda s: s.get("application", {}).get("votes", {}))
        def raising_leader(votes):
            if failing["on"]:
                raise ZeroDivisionError("leader failed")
            return max(votes, key=votes.get) if votes else None

        store = get_store()
        store.state["application"]["votes"] = {"rs": 1}
        assert store.computed["raising_leader"] == "rs"

        store.state["application"]["votes"] = {"rs": 1, "go": 3}
        failing["on"] = True
        for _ in range(2):
            with pytest.raises(ZeroDivisionError):
                store.computed["raising_leader"]
        failing["on"] = False
        assert store.computed["raising_leader"] == "go"


class TestComputedFunctionMustBeSynchronous:
    """A read returns the value at once, so the function behind it cannot be async.

    An ``async def`` was accepted: the first read's coroutine could be awaited once, and the
    next read with the same input returned the same coroutine, which raised "cannot reuse
    already awaited coroutine".
    """

    def test_an_async_function_is_refused_when_decorated(self, registry):
        with pytest.raises(TypeError, match="must be synchronous"):

            @computed(selector=lambda s: 1)
            async def async_total(value):
                return value

        assert "async_total" not in registry

    def test_an_async_generator_function_is_refused_when_decorated(self, registry):
        with pytest.raises(TypeError, match="must be synchronous"):

            @computed(selector=lambda s: 1)
            async def async_rows(value):
                yield value

    def test_a_function_returning_a_coroutine_is_refused_when_read(self, registry, recwarn):
        import gc

        async def later():
            return 1

        @computed(selector=lambda s: s.get("application", {}).get("n", 0))
        def returns_coroutine(value):
            return later()

        store = get_store()
        with pytest.raises(TypeError, match="returned coroutine"):
            store.computed["returns_coroutine"]
        with pytest.raises(TypeError, match="returned coroutine"):
            store.computed["returns_coroutine"]
        gc.collect()
        assert not [w for w in recwarn if "never awaited" in str(w.message)]


class TestASelectionThatCannotBeCompared:
    """A selection whose ``==`` cannot become a bool is computed on every read.

    The second read raised the selection's own error from inside ``store.computed``.
    """

    def test_every_read_computes_and_one_warning_names_it(self, registry, caplog):
        class Grid:
            def __init__(self, cells):
                self.cells = cells

            def __eq__(self, other):
                class Ambiguous:
                    def __bool__(self):
                        raise ValueError("ambiguous truth value")

                return Ambiguous()

            def __deepcopy__(self, memo):
                return Grid(list(self.cells))

        runs = []
        store = get_store()
        store.state["application"]["grid"] = Grid([1, 2])

        @computed(selector=lambda s: s["application"]["grid"])
        def grid_total(grid):
            runs.append(1)
            return sum(grid.cells)

        with caplog.at_level("WARNING", logger="cascadeui"):
            assert [store.computed["grid_total"] for _ in range(3)] == [3, 3, 3]
        warned = [
            r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui") and r.levelname == "WARNING"
        ]
        assert len(runs) == 3
        assert len(warned) == 1 and "'grid_total'" in warned[0]


class TestComputedNamesBelongToOneFunction:
    """``store.computed`` holds one value per name, so a second function cannot take a name.

    A second ``@computed`` with the same function name replaced the first silently: the
    first cog's panel showed the second cog's value, and a function named like one of the
    inspector's took over its Overview.
    """

    def test_a_second_module_naming_the_same_function_is_refused(self, registry):
        _in_module(
            "cog_scores",
            "from cascadeui import computed\n"
            "@computed(selector=lambda s: 1)\n"
            "def season_summary(v):\n    return 'scores'\n",
        )
        with pytest.raises(
            ValueError, match=r"cog_polls\.season_summary .* cog_scores\.season_summary"
        ):
            _in_module(
                "cog_polls",
                "from cascadeui import computed\n"
                "@computed(selector=lambda s: 2)\n"
                "def season_summary(v):\n    return 'polls'\n",
            )
        assert get_store().computed["season_summary"] == "scores"

    def test_the_same_function_registered_again_replaces_it(self, registry):
        """A cog reloaded runs its module again, defining the same function."""
        source = (
            "from cascadeui import computed\n"
            "@computed(selector=lambda s: 1)\n"
            "def reloaded_total(v):\n    return {value!r}\n"
        )
        _in_module("cog_reloaded", source.format(value="first"))
        _in_module("cog_reloaded", source.format(value="second"))
        assert get_store().computed["reloaded_total"] == "second"

    def test_two_functions_a_factory_made_are_refused(self, registry):
        """A factory makes every function from one code object, under one module
        and qualified name; the second silently computed the first's name from
        another slot."""

        def make(slot):
            @computed(selector=lambda s: slot)
            def season_total(selected):
                return selected

        make("a")
        with pytest.raises(ValueError, match="already registered"):
            make("b")
        assert get_store().computed["season_total"] == "a"

    def test_a_factory_called_again_with_the_same_arguments_replaces_itself(self, registry):
        """A cog reloaded calls a factory in a module it did not reload again with
        the same arguments; the reload raised, naming the function twice."""

        def make(slot):
            @computed(selector=lambda s: slot)
            def reloaded_season(selected):
                return selected

        make("a")
        make("a")

        assert get_store().computed["reloaded_season"] == "a"

    def test_a_name_the_inspector_uses_is_refused(self, registry):
        """The fix names the caller's function: the library's own names stay."""
        import cascadeui.devtools  # noqa: F401  registers the inspector's values

        with pytest.raises(ValueError, match=r"cascadeui\.devtools") as raised:

            @computed(selector=lambda s: 0)
            def cascadeui_total_views(value):
                return value

        fix = str(raised.value).split("Fix: ")[1]
        assert fix.startswith(f"rename {__name__}.")
        assert "the library registers 'cascadeui_total_views' itself" in fix

    def test_a_bots_own_total_views_sits_beside_the_inspectors(self, registry):
        """The inspector's values were named total_views and the like, so a
        bot's own @computed of that name could not register (4.0.0 refused it;
        3.14.2 let it replace the inspector's)."""
        import cascadeui.devtools  # noqa: F401  registers the inspector's values

        @computed(selector=lambda s: "mine")
        def total_views(value):
            return value

        store = get_store()
        store.state["views"] = {"a": {}, "b": {}}
        assert store.computed["total_views"] == "mine"
        assert store.computed["cascadeui_total_views"] == 2


class TestComputedIsAReadOnlyMapping:
    """``store.computed`` reads as a mapping: names, ``len()``, ``get()``, ``keys()``."""

    def test_it_lists_and_counts_its_names(self, registry):
        @computed(selector=lambda s: 2)
        def listed_double(value):
            return value * 2

        names = list(get_store().computed)
        assert "listed_double" in names
        assert len(get_store().computed) == len(names)
        assert dict(get_store().computed.items())["listed_double"] == 4

    def test_get_returns_the_default_for_a_missing_name(self):
        assert get_store().computed.get("no_such_value", "fallback") == "fallback"

    def test_get_lets_a_key_error_inside_the_function_through(self, registry):
        """A ``KeyError`` from the function is not a missing name."""

        @computed(selector=lambda s: {})
        def reads_a_missing_key(d):
            return d["absent"]

        with pytest.raises(KeyError, match="absent"):
            get_store().computed.get("reads_a_missing_key", "fallback")
        assert "reads_a_missing_key" in get_store().computed

    def test_it_cannot_be_written(self):
        with pytest.raises(TypeError):
            get_store().computed["anything"] = 1
