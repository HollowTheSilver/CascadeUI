# // ========================================( Modules )======================================== // #


import functools
import inspect
import logging
import sys
import types
from typing import Any, Optional

logger = logging.getLogger(__name__)

# // ========================================( Constants )======================================== // #


# From 3.14 an annotation is evaluated when it is read, and one naming something
# imported only for type checking raises NameError. Every reader here counts
# parameters and never reads an annotation, so one that names nothing reads as a
# reference. Before 3.14 an annotation was already evaluated at definition, or kept as text.
if sys.version_info >= (3, 14):
    import annotationlib

    _SIGNATURE_OPTIONS = {"annotation_format": annotationlib.Format.FORWARDREF}
else:
    _SIGNATURE_OPTIONS = {}

# // ========================================( Functions )======================================== // #


async def await_maybe(result: Any) -> Any:
    """Resolve a call result that may or may not be awaitable.

    User-supplied callables arrive in both shapes. A hook documented as
    ``Callable`` is as likely to be written ``def`` as ``async def``, and
    awaiting the return of a synchronous one raises ``TypeError: 'list'
    object can't be awaited`` from inside library code, naming neither the
    hook nor the requirement.

    Takes the result rather than the callable, because the check has to
    happen after the call. ``inspect.iscoroutinefunction`` answers only
    whether the object is itself a coroutine function, so it is blind to an
    instance whose ``__call__`` is async, to a ``functools.partial`` around
    one, and to any plain function that returns a coroutine. It does see a
    ``partial`` wrapping an ``async def``, on every supported interpreter.
    All of them return an awaitable, which is what this resolves.
    """
    if inspect.isawaitable(result):
        return await result
    return result


def is_async_callable(fn: Any) -> bool:
    """Report whether calling ``fn`` produces a coroutine.

    The counterpart to :func:`await_maybe`, for the seams that must
    *refuse* an async callable rather than resolve one: a check that runs
    inline and cannot await has no way to use the answer, so it has to
    say so where the callable is supplied.

    ``inspect.iscoroutinefunction`` alone answers only whether the object
    is itself a coroutine function, so it is blind to an instance whose
    ``__call__`` is async. It does see a ``functools.partial`` around an
    ``async def``, on every supported interpreter. Both shapes are
    checked here so a caller cannot pass the one the narrow check misses.

    A ``staticmethod`` or ``classmethod`` wrapping an ``async def`` is
    unwrapped first. Read out of a class body before the descriptor
    protocol runs, the wrapper answers False to both checks while calling
    it still produces a coroutine, and supplying a hook that way is
    ordinary rather than exotic.

    An async generator function is reported too. It is neither a coroutine
    function nor awaitable, so both checks above miss it, and calling one
    returns a truthy object that a refusing seam would consume as an
    answer: a stray ``yield`` in an ``async def`` renders its own repr.
    """
    fn = getattr(fn, "__func__", fn)
    if inspect.iscoroutinefunction(fn) or inspect.isasyncgenfunction(fn):
        return True
    call = getattr(fn, "__call__", None)
    return call is not None and (
        inspect.iscoroutinefunction(call) or inspect.isasyncgenfunction(call)
    )


def accepts_second_positional(fn: Any) -> bool:
    """Report whether a control should hand its value to ``fn`` as a second argument.

    Two questions, and both have to answer yes. The callable has to DECLARE
    a second positional parameter, which is how a caller opts in to
    receiving the value, and it has to be callable WITH two arguments,
    which is whether that opt-in can be honored.

    The two can disagree, and the disagreement is not exotic: a
    ``functools.wraps`` adapter advertises the signature of the function it
    wraps, so one that narrows two parameters down to one declares a second
    and cannot take it. Electing the two-argument call on the declaration
    alone fails on the first click, from inside the library, naming the
    wrapped function rather than the wrapper that could not take the
    argument.

    Keyword-only and variadic parameters do not count toward the
    declaration, since neither is a second positional parameter a caller
    can name. A signature that cannot be read reports False, so an
    unintrospectable callable keeps the one-argument contract rather than
    being handed an argument it may not accept.
    """
    if fn is None:
        return False
    declared = _declared_from_code(fn)
    if declared is None:
        try:
            sig = _read_signature(fn)
        except (ValueError, TypeError):
            return False
        declared = sum(
            p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD) for p in sig.parameters.values()
        )
    if declared < 2:
        return False
    # The declaration above is the advertisement; this is whether the
    # callable that actually runs can honor it.
    return can_accept_positional(fn, 2) is not False


def _read_signature(fn: Any, *, follow_wrapped: bool = True) -> inspect.Signature:
    """``inspect.signature(fn)``, read without calling a callable object's own ``__eq__``.

    On Python 3.12 and earlier, ``inspect.signature()`` asks
    ``obj in (type, object)`` of the object it reads, which calls a callable
    object's ``__eq__`` with ``type``, and one that reads an attribute of the
    other side raises from inside the library. The object is reached the way
    ``inspect`` reaches it (through ``__wrapped__`` chains, and inside a
    ``functools.partial``), and read through its ``__call__``, which is what
    ``inspect`` reads once the comparison passes.
    """
    if follow_wrapped:
        fn = inspect.unwrap(
            fn,
            stop=lambda f: hasattr(f, "__signature__") or isinstance(f, types.MethodType),
        )
    return inspect.signature(_readable(fn), follow_wrapped=follow_wrapped, **_SIGNATURE_OPTIONS)


def _readable(fn: Any) -> Any:
    """``fn``, with any callable object in it replaced by its bound ``__call__``."""
    if isinstance(fn, functools.partial):
        inner = _readable(fn.func)
        return fn if inner is fn.func else functools.partial(inner, *fn.args, **fn.keywords)
    if (
        not inspect.isroutine(fn)
        and not isinstance(fn, type)
        and getattr(fn, "__signature__", None) is None
        and inspect.isfunction(getattr(type(fn), "__call__", None))
    ):
        return fn.__call__
    return fn


def _declared_from_code(fn: Any) -> Optional[int]:
    """How many positional parameters a plain function or bound method declares, or ``None``.

    The count its signature shows, the bound ``self`` left out. ``None``
    leaves it to the signature, as :func:`_positional_from_code` does, and
    also for a ``functools.wraps`` adapter, whose signature is the one it
    advertises.
    """
    shift = 0
    if type(fn) is types.MethodType:
        shift, fn = 1, fn.__func__
    if (
        type(fn) is not types.FunctionType
        or getattr(fn, "__signature__", None) is not None
        or getattr(fn, "__wrapped__", None) is not None
    ):
        return None
    code = fn.__code__
    if shift and not code.co_argcount and not code.co_flags & inspect.CO_VARARGS:
        return None
    return max(0, code.co_argcount - shift)


def _positional_from_code(fn: Any, count: int) -> Optional[bool]:
    """:func:`can_accept_positional`'s answer for a plain function or bound method, or ``None``.

    Read off the code object, the same answer binding its signature gives,
    without building one: a control's construction checks its callback this
    way. ``None`` leaves the question to the signature: any other callable,
    one carrying a ``__signature__``, and a method with no parameter to take
    its ``self`` (which ``inspect`` cannot read).
    """
    shift = 0
    if type(fn) is types.MethodType:
        shift, fn = 1, fn.__func__
    if type(fn) is not types.FunctionType or getattr(fn, "__signature__", None) is not None:
        return None
    code = fn.__code__
    takes = code.co_argcount
    rest = bool(code.co_flags & inspect.CO_VARARGS)
    if shift and not takes and not rest:
        return None
    keywords = code.co_varnames[takes : takes + code.co_kwonlyargcount]
    defaults = fn.__kwdefaults__ or {}
    if any(name not in defaults for name in keywords):
        return False
    given = count + shift
    return takes - len(fn.__defaults__ or ()) <= given and (rest or given <= takes)


def can_accept_positional(fn: Any, count: int) -> Optional[bool]:
    """Report whether ``fn`` can be called with ``count`` positional arguments.

    ``None`` means the signature could not be read, and every caller
    treats that as permission: refusing what cannot be inspected would
    reject builtins and some mock objects, which is a worse trade than
    letting a genuinely wrong signature fail at its call site.

    Binding the argument list is the real question, where a parameter
    count is only a proxy for it. Binding refuses a callable whose extra
    parameter is required and accepts one whose extra parameter has a
    default, it accounts for ``*args``, and it counts the bound ``self``
    of a method correctly while catching the unbound function pulled off a
    class body, which is the same mistake wearing a different arity.

    ``follow_wrapped`` is off because the callable that runs is the one
    that must accept the arguments. A ``functools.wraps`` adapter
    advertises the signature of the function it wraps, and a refusal that
    trusts the advertisement checks something other than what is called.
    """
    if fn is None:
        return None
    # A staticmethod read inside a class body is the descriptor itself, whose
    # signature cannot be read and which calls its function unchanged.
    if isinstance(fn, staticmethod):
        fn = fn.__func__
    read = _positional_from_code(fn, count)
    if read is not None:
        return read
    try:
        sig = _read_signature(fn, follow_wrapped=False)
    except (ValueError, TypeError):
        return None
    try:
        sig.bind(*([None] * count))
    except TypeError:
        return False
    return True


async def call_hook_safe(
    hook, *args, owner: str = "", log: Optional[logging.Logger] = None
) -> None:
    """Run a user hook nothing can be undone or answered for, logging any exception.

    For a hook called after something has settled, such as a panel another
    one replaced. A hook whose failure the person can
    be told of (a page turn's, a form answer's) is awaited where it runs
    instead, and its error goes the way a button callback's does.

    Views call it through ``_StatefulMixin._call_hook_safe``.

    Args:
        hook: The bound hook to run.
        *args: Positional arguments for the hook.
        owner: Class name for the log line, so a raising override names the
            surface it came from.
        log: Logger to report through, so failures stay filterable by
            subsystem rather than surfacing under ``cascadeui.utils``.
    """
    try:
        await await_maybe(hook(*args))
    except Exception as exc:
        name = getattr(hook, "__name__", repr(hook))
        where = f" in {owner}" if owner else ""
        (log or logger).error(f"{name} raised{where}: {exc}", exc_info=exc)
        # errors imports this module, so it is read here, on the error path only.
        from .errors import _note_click_error

        _note_click_error(exc)


def _check_hook_override(cls: type, name: str, value: Any, params: str) -> None:
    """Refuse an override of a hook the library goes on past that cannot take its arguments.

    The hook runs where the library logs what it raises and goes on
    (:func:`call_hook_safe`, a state notification, the cleanup of a deleted
    message), so an override that cannot take the arguments would raise
    ``TypeError`` there on every event and never run, with a log line as the
    only trace. Python would raise at the call; the class definition is the
    earlier point where the same mistake is known.

    ``value`` is checked as attribute lookup binds it (a function takes the
    instance, a ``staticmethod`` passes as it is). A property, a value that is
    not callable, and a signature that cannot be read are left alone.

    Args:
        cls: The class that declares the override.
        name: The hook's name.
        value: What the class declares under it.
        params: The arguments the library passes, comma separated, empty for
            none. One written ``name=...`` is passed by that name.
    """
    if isinstance(value, property):
        return
    bound = value
    if hasattr(type(value), "__get__"):
        try:
            bound = value.__get__(object(), cls)
        except Exception:
            return
    if not callable(bound):
        return
    names = [p.strip() for p in params.split(",") if p.strip()]
    keywords = {p.partition("=")[0] for p in names if "=" in p}
    count = len(names) - len(keywords)
    if _can_be_called(bound, count, keywords):
        return
    call = f"({params})" if names else "no arguments"
    # The two the library reads while it draws take no async form.
    define = "def" if name in ("get_files", "get_theme") else "async def"
    raise TypeError(
        f"{cls.__name__}.{name}() cannot be called with {call}, which the library passes it.\n"
        f"  Fix: {define} {name}(self{', ' + params if names else ''})"
    )


def _can_be_called(fn: Any, count: int, keywords: set) -> bool:
    """Whether ``fn`` takes ``count`` positionals and ``keywords`` by name; ``True`` when it cannot be read."""
    if not keywords:
        return can_accept_positional(fn, count) is not False
    try:
        sig = _read_signature(fn, follow_wrapped=False)
    except (ValueError, TypeError):
        return True
    try:
        sig.bind(*([None] * count), **dict.fromkeys(keywords))
    except TypeError:
        return False
    return True
