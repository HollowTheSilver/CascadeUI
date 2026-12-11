# // ========================================( Modules )======================================== // #


import asyncio
import contextvars
import functools
import inspect
import logging
import math
from typing import Any, Awaitable, Callable, Optional, Sequence, Tuple, Type, Union

from .guards import _require_callable, _require_int
from .hooks import await_maybe, is_async_callable

logger = logging.getLogger(__name__)


# // ========================================( Classes )======================================== // #


class RetryConfig:
    """How ``with_retry`` retries: how often, how long it waits, and on which errors.

    ``max_retries`` counts the calls after the first, so ``3`` makes up to
    four calls and ``0`` makes one. The wait before retry ``n`` (counting
    from 0) is ``backoff_factor * 2**n`` seconds plus up to 10% jitter,
    capped at ``max_backoff``. ``exceptions_to_retry`` is an exception class
    or a tuple or list of them, kept as a tuple; any other error raises at
    once.

    Raises ``TypeError`` for ``max_retries`` that is not an int, a backoff
    that is not a number, or ``exceptions_to_retry`` naming something that
    is not an ``Exception`` subclass (retrying ``CancelledError`` would
    swallow the cancel), and ``ValueError`` for a negative count, a
    negative or non-finite backoff, or an empty ``exceptions_to_retry``.
    """

    def __init__(
        self,
        max_retries: int = 3,
        backoff_factor: float = 1.0,
        exceptions_to_retry: Union[Type[Exception], Sequence[Type[Exception]]] = (Exception,),
        max_backoff: float = 30.0,
    ):
        _require_int(
            max_retries,
            f"RetryConfig(max_retries=) must be a whole number of retries, 0 or more, "
            f"got {type(max_retries).__name__} {max_retries!r}",
            minimum=0,
        )
        self.max_retries = max_retries
        self.backoff_factor = _seconds("backoff_factor", backoff_factor)
        self.exceptions_to_retry = _retried_classes(exceptions_to_retry)
        self.max_backoff = _seconds("max_backoff", max_backoff)


# // ========================================( Functions )======================================== // #


def _explain(
    error: BaseException, text: str, *, warned: set, key: str, log: logging.Logger
) -> None:
    """Attach ``text`` to ``error``, which keeps its type and traceback.

    Python 3.11 and later carry it as a note on the error, which every
    traceback prints. 3.10 has no notes, so there the text goes to ``log``
    once per ``key`` in ``warned``, with the error it explains.
    """
    if hasattr(error, "add_note"):
        error.add_note(text)
    elif key not in warned:
        warned.add(key)
        log.warning(f"{text} (The error: {type(error).__name__}: {error})")


class _ClickErrors:
    """The errors one click caused, collected while cascadeui.testing delivers it.

    Closed once the helper returns: a task the click started may outlive it,
    and its errors then belong to no click.
    """

    __slots__ = ("errors", "open")

    def __init__(self) -> None:
        self.errors: list = []
        self.open = True


# The collectors of the clicks the running code acts for. A task the click
# starts copies the context, so its state renders record here too; a render
# held for a later turn records the clicks that asked for it and replays under
# them, rather than under whichever task released the turn.
_CLICK_ERRORS: contextvars.ContextVar[tuple] = contextvars.ContextVar("_CLICK_ERRORS", default=())


def _note_click_error(error: BaseException, clicks: Optional[tuple] = None) -> None:
    """Record ``error`` on each open click in ``clicks`` (by default, the running code's)."""
    for collector in _CLICK_ERRORS.get() if clicks is None else clicks:
        if collector.open:
            collector.errors.append(error)


def _with_asking_clicks(held: tuple) -> tuple:
    """``held`` plus the open clicks the running code acts for, each once."""
    added = tuple(
        collector
        for collector in _CLICK_ERRORS.get()
        if collector.open and not any(collector is kept for kept in held)
    )
    return held + added if added else held


def _seconds(name: str, value: Any) -> Any:
    """Return ``value`` when it is a finite number of seconds, 0 or more."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise TypeError(
            f"RetryConfig({name}=) must be a number of seconds, "
            f"got {type(value).__name__} {value!r}"
        )
    # NaN fails every comparison, so it fails this one too.
    if not 0 <= value < math.inf:
        raise ValueError(
            f"RetryConfig({name}=) must be a finite number of seconds, 0 or more, got {value!r}"
        )
    return value


def _retried_classes(value: Any) -> Tuple[Type[Exception], ...]:
    """Return the exception classes ``value`` names, as a tuple."""
    classes = tuple(value) if isinstance(value, (tuple, list)) else (value,)
    if not classes:
        raise ValueError(
            "RetryConfig(exceptions_to_retry=) names no exception class, so nothing "
            "would be retried.\n  Fix: name the errors to retry, e.g. (ConnectionError,)."
        )
    for cls in classes:
        if not (isinstance(cls, type) and issubclass(cls, BaseException)):
            raise TypeError(
                f"RetryConfig(exceptions_to_retry=) takes exception classes, "
                f"got {type(cls).__name__} {cls!r}"
            )
        if not issubclass(cls, Exception):
            raise TypeError(
                f"RetryConfig(exceptions_to_retry=) names {cls.__name__}, which is not an "
                f"Exception: retrying it would swallow a cancel or an exit.\n"
                f"  Fix: name Exception subclasses only."
            )
    return classes


def _name_of(func: Any) -> str:
    """The name a log line gives ``func``, which may be a partial or a callable object."""
    return getattr(func, "__name__", None) or repr(func)


def _wait_before_retry(config: RetryConfig, attempt: int) -> float:
    """Seconds to wait before retry ``attempt`` (counting from 0)."""
    # 2.0 ** 1024 overflows a float, and max_backoff caps the wait long before.
    wait = min(config.backoff_factor * 2.0 ** min(attempt, 1023), config.max_backoff)
    jitter = 0.1 * wait * (asyncio.get_running_loop().time() % 1.0)
    return min(wait + jitter, config.max_backoff)


def with_error_boundary(name: Optional[str] = None):
    """Decorator that logs what a function raises, then raises it again.

    The error goes to the ``cascadeui.utils.errors`` logger at ERROR with its
    traceback, under ``name`` (default: the function's name). The function
    may be ``async def`` or a plain ``def``; the decorated one is always
    awaited.

    Raises ``TypeError`` when ``name`` is neither a str nor ``None`` (which
    also catches the decorator written without its parentheses), or when the
    decorator is applied to something that cannot be called.
    """
    if name is not None and not isinstance(name, str):
        fix = (
            "\n  Fix: write @with_error_boundary() with its parentheses." if callable(name) else ""
        )
        raise TypeError(
            f"with_error_boundary(name=) must be a str or None, "
            f"got {type(name).__name__} {name!r}{fix}"
        )

    def decorator(func: Callable[..., Any]):
        _require_callable("with_error_boundary(): the decorated function", func)
        func_name = name or _name_of(func)

        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            try:
                return await await_maybe(func(*args, **kwargs))
            except Exception as e:
                logger.error(f"Error in {func_name}: {e}", exc_info=True)
                raise

        return wrapper

    return decorator


def with_retry(config: Optional[RetryConfig] = None):
    """Decorator that calls a function again when it raises.

    ``config`` is a ``RetryConfig`` (default ``RetryConfig()``: up to three
    retries, so four calls). Each failure before the last logs a WARNING
    and waits; the last logs an ERROR and raises the error. An error outside
    ``exceptions_to_retry`` raises at once. The function may be
    ``async def`` or a plain ``def``; the decorated one is always awaited.

    Raises ``TypeError`` when ``config`` is neither a ``RetryConfig`` nor
    ``None`` (which also catches the decorator written without its
    parentheses), or when the decorator is applied to something that cannot
    be called (``with_retry()`` would otherwise retry a call that can never
    work).
    """
    if config is not None and not isinstance(config, RetryConfig):
        fix = "\n  Fix: write @with_retry() with its parentheses." if callable(config) else ""
        raise TypeError(
            f"with_retry(config=) must be a RetryConfig or None, "
            f"got {type(config).__name__} {config!r}{fix}"
        )
    retry_config = config if config is not None else RetryConfig()

    def decorator(func: Callable[..., Any]):
        _require_callable("with_retry(): the decorated function", func)
        func_name = _name_of(func)

        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            attempts = retry_config.max_retries + 1
            for attempt in range(attempts):
                try:
                    return await await_maybe(func(*args, **kwargs))
                except retry_config.exceptions_to_retry as e:
                    if attempt + 1 == attempts:
                        logger.error(
                            f"{func_name} failed on all {attempts} attempts: {e}"
                            if attempts > 1
                            else f"{func_name} failed: {e}"
                        )
                        raise
                    wait = _wait_before_retry(retry_config, attempt)
                    logger.warning(
                        f"Attempt {attempt + 1}/{attempts} failed for {func_name}: {e}. "
                        f"Retrying in {wait:.2f}s."
                    )
                    await asyncio.sleep(wait)

        return wrapper

    return decorator


async def safe_execute(coro: Awaitable[Any], fallback: Any = None, log_error: bool = True) -> Any:
    """Await ``coro`` and return its result, or ``fallback`` when it raises.

    ``coro`` is an awaitable: a called coroutine (``fetch(user_id)``), a
    task, or a future. An ``Exception`` it raises is logged at ERROR with
    its traceback (unless ``log_error`` is False) and ``fallback`` is
    returned. A cancel is not caught.

    Raises ``TypeError`` when ``coro`` is not awaitable, such as a coroutine
    function passed without calling it.
    """
    if not inspect.isawaitable(coro):
        fix = (
            f"\n  Fix: call it: safe_execute({_name_of(coro)}(...))."
            if is_async_callable(coro)
            else ""
        )
        raise TypeError(
            f"safe_execute() takes an awaitable, got {type(coro).__name__} {coro!r}{fix}"
        )
    try:
        return await coro
    except Exception as e:
        if log_error:
            logger.error(f"Error in safe_execute: {e}", exc_info=True)
        return fallback
