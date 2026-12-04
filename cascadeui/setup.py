"""Top-level install helpers.

:func:`setup_middleware` is the canonical way to register middleware
with the global store. It treats every middleware uniformly: install
into the dispatch chain (a repeat install takes the place of the
matching one), then run the middleware's own ``initialize(store)``
method when one is defined. Middlewares that need async startup (backend initialization,
migrations, blocking rehydrate) own that work themselves -- the
helper simply awaits each in declaration order.

The helper is middleware-agnostic. It knows nothing about persistence,
logging, or undo specifics; each middleware class encapsulates its own
setup. This keeps the install graph linear and the surface uniform.

Usage in ``setup_hook``::

    async def setup_hook(self):
        setup_logging(level="DEBUG")
        await setup_middleware(
            PersistenceMiddleware(backend=SQLiteBackend("data.db"), bot=self),
            UndoMiddleware(),
        )
"""

# // ========================================( Modules )======================================== // #


import logging
from typing import Any, Optional

from .state.singleton import get_store
from .state.store import _middleware_name, _same_kind
from .utils.identity import _holds

logger = logging.getLogger(__name__)

# // ========================================( Helper )======================================== // #


async def setup_middleware(*middlewares: Any, store: Optional[Any] = None) -> None:
    """Install middleware into the store's dispatch chain in order.

    For each middleware, the helper does two things:

    1. **Install, or take the place of the one an earlier bot installed.**
       A middleware is matched by its kind: its class, or for a function
       or method its code, so a closure a factory builds again is the same
       kind. Only a middleware installed before a bot last closed is
       matched: the n-th middleware of a kind in a call matches the n-th
       one of that kind installed then, and takes its place in the chain.
       One with no match is added at the end, so two cogs of one bot that
       each install a middleware of a kind both run. ``UndoMiddleware``,
       ``PersistenceMiddleware``, and ``LoggingMiddleware`` are
       one per store: a repeat install matches the installed one, and
       ``PersistenceMiddleware`` keeps its own instance, taking the new
       bot from the new one. One whose start raised takes every setting
       of the new one, so a retry starts from what the retry passed.
    2. **Initialize, always.** If the middleware now in the chain defines
       an ``async initialize(store)`` method, it is awaited. Middlewares
       that need backend init, migrations, or blocking rehydrate run
       that work here. Initialize implementations must be idempotent
       so the always-await policy is safe.

    discord.py cannot log a closed bot in again, so a restart in the same
    process builds a new bot, and its ``setup_hook`` calls this again:
    the matching leaves the chain as a fresh process builds it, with the
    new middlewares (and whatever new bot they hold) in place of the old.

    Parameters
    ----------
    *middlewares
        Middleware instances in the order they should appear in the
        dispatch chain. Variadic positional so the call site reads
        like a declarative chain definition.
    store
        Optional explicit store. Defaults to the global singleton.

    Raises
    ------
    TypeError
        A middleware cannot be called with ``(action, state, next_fn)``.

    Notes
    -----
    Idempotency is a contract on each middleware's ``initialize``, not
    on this helper. The helper always awaits initialize so that a
    direct ``store._add_middleware(...)`` call followed by
    ``setup_middleware`` still produces a fully-initialized middleware.
    """
    if store is None:
        store = get_store()

    for middleware in middlewares:
        if _holds(store._middleware, middleware):
            installed = middleware
        else:
            same = [m for m in store._middleware if _same_kind(m, middleware)]
            if not getattr(type(middleware), "_one_per_store", False):
                # Only what an earlier bot's run installed is taken: within one
                # run, a second middleware of a kind is another cog's own.
                same = [m for m in same if store._installed_before_last_close(m)]
            installed = same[0] if same else None
            if installed is None:
                store._add_middleware(middleware)
                installed = middleware
            elif getattr(installed, "_adopt", None) is not None:
                # Initializing an instance the chain never runs would build a
                # second pipeline beside the installed one.
                logger.debug(
                    f"{_middleware_name(middleware)} is already installed; it takes over "
                    "the new instance's settings"
                )
                installed._adopt(middleware)
            else:
                logger.debug(f"{_middleware_name(middleware)} takes the place of the installed one")
                store._replace_middleware(installed, middleware)
                installed = middleware
        # Kept or installed, it now counts as this run's, so a second of its kind
        # in this call takes the place of the next one an earlier run installed,
        # and a later cog's runs beside it.
        store._stamp_installed(installed)

        initialize = getattr(installed, "initialize", None)
        if initialize is not None:
            await initialize(store)
