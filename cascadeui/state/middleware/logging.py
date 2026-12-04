# // ========================================( Modules )======================================== // #


import logging
from typing import Callable, Union

from ...utils.logging import _resolve_level
from ...utils.overrides import check_private_names
from ..types import Action, StateData

# // ========================================( Middleware )======================================== // #


class LoggingMiddleware:
    """Middleware that logs every dispatched action.

    Each action is logged at the configured ``level`` (default ``INFO``). The
    level sets the *emission* level of the action stream, not a threshold: set
    ``level="DEBUG"`` to keep routine action traffic out of INFO-level logs (it
    surfaces only when DEBUG logging is enabled), or leave it at ``INFO`` to
    include the stream in standard output. Visibility is governed by the
    handlers on the ``cascadeui.actions`` logger and its ``cascadeui`` parent,
    the same as every other library logger -- this middleware does not pin the
    logger's threshold. A level name logging does not know raises
    ``ValueError``; an int is used as given.

    Usage:
        from cascadeui import LoggingMiddleware, setup_middleware

        await setup_middleware(LoggingMiddleware())
        await setup_middleware(LoggingMiddleware(level="DEBUG"))
    """

    # Two would log every action twice, so a repeat install takes the
    # installed one's place (setup_logging() installs one too).
    _one_per_store = True

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        check_private_names(cls)

    def __init__(self, level: Union[int, str] = "INFO"):
        self._logger = logging.getLogger("cascadeui.actions")
        self._level = _resolve_level(level, "LoggingMiddleware")

    async def __call__(self, action: Action, state: StateData, next_fn: Callable) -> StateData:
        # Keys only, so a payload's values stay out of the log; a payload that
        # is not a dict is named by its type.
        payload = action.get("payload")
        shown = (
            f"payload_keys={list(payload.keys())}"
            if isinstance(payload, dict)
            else f"payload={type(payload).__name__}"
        )
        self._logger.log(
            self._level, f"[{action['type']}] source={action.get('source', 'N/A')} {shown}"
        )
        return await next_fn(action, state)
