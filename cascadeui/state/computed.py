# // ========================================( Modules )======================================== // #


import copy
import inspect
import logging
from typing import Any, Callable, Dict, Tuple

from ..utils.deprecation import _in_library
from ..utils.guards import _called_too_soon
from ..utils.hooks import is_async_callable
from .singleton import get_store
from .types import SelectorFn, StateData

logger = logging.getLogger(__name__)

_SENTINEL = object()

# @computed recipes by function name, filled at import, so a store built later
# (a reset) seeds its own ComputedValue instances and caches from them.
_COMPUTED_REGISTRY: Dict[str, Tuple[SelectorFn, Callable[[Any], Any]]] = {}


# // ========================================( Classes )======================================== // #


class ComputedValue:
    """A value derived from the state, recomputed only when its input changes.

    Wraps a selector (picks the part of the state to watch) and a compute
    function (turns that part into the value). A read compares the selection
    with the one last computed for and returns the stored result when they
    are equal.
    """

    def __init__(self, name: str, selector: SelectorFn, compute_fn: Callable[[Any], Any]):
        self.name = name
        self._selector = selector
        self._compute_fn = compute_fn
        self._last_input: Any = _SENTINEL
        self._cached: Any = None
        self._uncomparable_warned = False

    def get(self, state: StateData) -> Any:
        """Get the computed value, recomputing only if the selector output changed.

        A compute function that raises leaves nothing cached, so the next read
        runs it again. A selection whose ``==`` cannot be read as a bool (an
        array-like value) is computed on every read, with one WARNING.

        Raises:
            TypeError: The compute function returned a coroutine or an async
                generator; a read cannot await it.
        """
        current_input = self._selector(state)
        if self._last_input is not _SENTINEL and self._unchanged(current_input):
            return self._cached
        # An independent copy: a slice mutated in place (``access_slot`` does,
        # on the live state ``seed_initial_state`` hands it) would carry a stored
        # reference along, and the check above would match forever. Copied only
        # on a miss, where the recompute runs anyway.
        try:
            last_input = copy.deepcopy(current_input)
        except Exception:
            # Something in the slice will not copy (a live client object, an
            # open handle). Recompute every time rather than trust a
            # reference this cannot verify.
            last_input = _SENTINEL
        # The input and its result are stored together, after the compute: an
        # input stored first would pair with the previous result when the
        # compute raised, and the next read would return that result as current.
        result = self._compute_fn(current_input)
        if inspect.isawaitable(result) or inspect.isasyncgen(result):
            if inspect.iscoroutine(result):
                result.close()
            raise TypeError(
                f"@computed {self.name!r} returned {type(result).__name__}; a read "
                f"returns the value at once and cannot await it."
                f"\n  Fix: make the function synchronous, and load the data it needs "
                f"into state first (in on_load() or a reducer)."
            )
        self._last_input = last_input
        self._cached = result
        return result

    def _unchanged(self, current_input: Any) -> bool:
        """Whether ``current_input`` equals the selection last computed for."""
        try:
            return bool(current_input == self._last_input)
        except Exception as e:
            if not self._uncomparable_warned:
                self._uncomparable_warned = True
                logger.warning(
                    f"@computed {self.name!r}: its selection could not be compared "
                    f"({type(e).__name__}: {e}). It is computed on every read until "
                    f"it can be."
                )
            return False

    def invalidate(self):
        """Force recomputation on next access."""
        self._last_input = _SENTINEL


# // ========================================( Decorator )======================================== // #


def _where(fn: Any) -> str:
    """Name a function by its module and qualified name."""
    module = getattr(fn, "__module__", None) or "?"
    return f"{module}.{getattr(fn, '__qualname__', repr(fn))}"


def _registered_again(before: Any, after: Any) -> bool:
    """Whether ``after`` is ``before`` defined again, as a module reload does, not another function.

    A reload compiles the function anew, so the same module and qualified
    name with a new code object. A factory makes every function from one
    code object, so the name alone does not tell its functions apart: they
    are the same function only when what they capture (closure values,
    defaults) is equal, as a cog reload calling a factory module it did not
    reload again with the same arguments makes it. A partial or a callable
    object has no code object to compare and counts as another function.
    """
    old, new = inspect.unwrap(before), inspect.unwrap(after)
    if old is new:
        return True
    if _where(before) != _where(after):
        return False
    old_code = getattr(old, "__code__", None)
    new_code = getattr(new, "__code__", None)
    if old_code is None or new_code is None:
        return False
    if old_code is not new_code:
        return True
    from ..views._custom_ids import _signature_of

    unused = object()
    return _signature_of(old, unused, ()) == _signature_of(new, unused, ())


def computed(selector: SelectorFn):
    """Decorator to register a computed value on the global store.

    Usage:
        @computed(selector=lambda s: s.get("application", {}).get("votes", {}))
        def total_votes(votes):
            return sum(votes.values())

        # Access:
        result = store.computed["total_votes"]

    The function's ``__name__`` is the value's name. Decorating the same
    function again (a cog reloaded) replaces its registration.

    Raises:
        TypeError: ``selector`` is not a synchronous callable taking
            ``(state)``, or the decorated function is async or cannot take
            the selected value.
        ValueError: Another function already registered the name.
    """

    if not callable(selector):
        raise TypeError(
            f"@computed selector= must be a callable taking the state and returning "
            f"the slice to watch, e.g. lambda s: s['application']['votes']; got "
            f"{type(selector).__name__}: {selector!r}{_called_too_soon(selector)}"
        )
    # The selector runs inside the memo comparison, which is synchronous and
    # cannot await. An async one hands back a coroutine that the compute
    # function then tries to use as data, failing somewhere downstream with
    # a message naming neither this decorator nor the argument.
    if is_async_callable(selector):
        raise TypeError(
            "@computed selector= must be synchronous; it runs inside the cache "
            "comparison, which cannot await it."
            "\n  Fix: read the slice from the state argument and return it directly. "
            "A computed value derives from state already in memory."
        )
    from .store import _check_store_callable

    _check_store_callable("@computed selector=", selector, 1, "(state)")

    def decorator(fn: Callable[[Any], Any]):
        _check_store_callable("@computed", fn, 1, "(selected)")
        if is_async_callable(fn):
            raise TypeError(
                f"@computed {_where(fn)} must be synchronous; a read returns the value "
                f"at once and cannot await it."
                "\n  Fix: load the data it needs into state first (in on_load() or a "
                "reducer), then compute from the selected value."
            )
        registered = _COMPUTED_REGISTRY.get(fn.__name__)
        if registered is not None and not (
            _registered_again(registered[1], fn) and _registered_again(registered[0], selector)
        ):
            # The library's own registrations (the inspector's totals) keep
            # their names, so the fix names the other function.
            if _in_library(getattr(registered[1], "__module__", None) or ""):
                fix = f"rename {_where(fn)}; the library registers {fn.__name__!r} itself."
            elif _in_library(getattr(fn, "__module__", None) or ""):
                fix = (
                    f"rename {_where(registered[1])}; the library registers {fn.__name__!r} itself."
                )
            else:
                fix = "rename one of the two functions."
            raise ValueError(
                f"@computed {_where(fn)} is named {fn.__name__!r}, which "
                f"{_where(registered[1])} already registered; store.computed holds "
                f"one value per name."
                f"\n  Fix: {fix}"
            )
        _COMPUTED_REGISTRY[fn.__name__] = (selector, fn)
        cv = ComputedValue(name=fn.__name__, selector=selector, compute_fn=fn)
        store = get_store()
        store._register_computed(fn.__name__, cv)
        return fn

    return decorator
