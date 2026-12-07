# // ========================================( Modules )======================================== // #


import contextlib
import contextvars
from typing import TYPE_CHECKING, Any, Optional

from ..utils.tasks import _reset_var

if TYPE_CHECKING:
    from .core import Theme

# // ========================================( Theme Context )======================================== // #


_current_theme: contextvars.ContextVar[Optional["Theme"]] = contextvars.ContextVar(
    "cascadeui_theme", default=None
)

# The view whose render the theme context belongs to, with the tab or step of it being
# built, read by a stateful composite made during that render to find the one it replaces.
_current_view: contextvars.ContextVar[Optional[tuple]] = contextvars.ContextVar(
    "cascadeui_rendering_view", default=None
)


def _rendering_view() -> Optional[Any]:
    """The view whose render is running in this context, or ``None`` outside one."""
    rendering = _current_view.get()
    return rendering[0] if rendering else None


def _rendering_part() -> Optional[tuple]:
    """The tab or step of the rendering view being built, or ``None`` for the rest of it."""
    rendering = _current_view.get()
    return rendering[1] if rendering else None


def _leave_render_context() -> None:
    """Clear the rendering view and theme in a task that copied another render's context.

    Only for a coroutine that runs as a task of its own: awaited inline, it
    would clear the caller's render as well.
    """
    _current_view.set(None)
    _current_theme.set(None)


def get_current_theme() -> Optional["Theme"]:
    """Return the theme active in the current execution context.

    Inside a ``build_ui()`` method, this returns the view's theme
    (set automatically by the ``__init_subclass__`` wrapper). Outside
    a view context, returns ``None``.

    Builder functions like ``card()`` and ``stats_card()`` call this
    as a fallback when no explicit ``color=`` argument is passed.
    """
    return _current_theme.get()


def set_current_theme(theme: Optional["Theme"]) -> contextvars.Token:
    """Set the active theme for the current execution context.

    Returns a token for resetting the context variable to its
    previous value via ``_current_theme.reset(token)``.
    """
    return _current_theme.set(theme)


@contextlib.contextmanager
def theme_context(
    theme: Optional["Theme"], *, view: Optional[Any] = None, part: Optional[tuple] = None
):
    """Establish ``theme`` as the ambient theme for the enclosed block.

    The single seam every library render path uses to make builder
    fallbacks (``card()``, ``stats_card()``, ``divider()``) resolve the
    view's theme: the ``build_ui`` / ``on_load`` wrappers and the
    pattern-internal rebuild seams all enter this context before
    invoking builder code. Restores the previous ambient theme on exit,
    exception or not.

    ``view`` is the view whose render this is, so a ``Collapsible`` or
    ``PaginatedRegion`` made during it takes the state of the one that view
    last showed under the same key. ``None`` where no view renders (a
    ``from_data`` formatter, which runs before the view exists), and by
    default. ``part`` names the tab or step a builder draws (``("tab",
    name)``, ``("step", index)``), so each keeps its own composites' state.
    """
    token = _current_theme.set(theme)
    view_token = _current_view.set(None if view is None else (view, part))
    try:
        yield theme
    finally:
        _reset_var(_current_view, view_token)
        _reset_var(_current_theme, token)
