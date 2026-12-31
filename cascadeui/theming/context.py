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
# built, read by a stateful composite made during that render to find the one it replaces,
# and a one-item list that is true while a pattern hook whose output the view keeps runs.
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


def _drawing_view() -> Optional[Any]:
    """The view running a pattern hook whose output it keeps, or ``None`` outside one.

    Narrower than :func:`_rendering_view`, which also answers in ``on_load()``
    and ``on_state_changed()``: those run before the draw, so what they
    change is still to be drawn. A task the hook started stops answering once
    the hook ends.
    """
    rendering = _current_view.get()
    return rendering[0] if rendering and rendering[2][0] else None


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

    ``card()`` and ``stats_card()`` take this theme's accent when no
    ``color=`` is passed. Outside a view they take the default theme's, once
    the bot has chosen one.
    """
    return _current_theme.get()


def _builder_theme() -> Optional["Theme"]:
    """The theme a builder takes its look from, or ``None`` for a plain one.

    The view's while one builds. Outside a view, for a card a background job
    puts in a message, it is the default theme once the bot set one of its
    own; the built-in default would color every plain card of a bot that
    never chose a theme.
    """
    theme = _current_theme.get()
    if theme is not None:
        return theme
    from .core import get_default_theme
    from .themes import default_theme

    chosen = get_default_theme()
    return None if chosen is default_theme else chosen


@contextlib.contextmanager
def theme_context(
    theme: Optional["Theme"],
    *,
    view: Optional[Any] = None,
    part: Optional[tuple] = None,
    keeps: bool = False,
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
    ``keeps`` marks a hook whose output the pattern shows again without
    running it (``build_extra_items()``, a leaderboard's page), so a change
    that hook makes to a composite is drawn already.
    """
    # A list, so ending it reaches the tasks that copied this context.
    drawing = [keeps]
    token = _current_theme.set(theme)
    view_token = _current_view.set(None if view is None else (view, part, drawing))
    try:
        yield theme
    finally:
        drawing[0] = False
        _reset_var(_current_view, view_token)
        _reset_var(_current_theme, token)
