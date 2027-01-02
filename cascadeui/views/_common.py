# // ========================================( Modules )======================================== // #


import asyncio
import contextlib
import contextvars
from enum import Enum
from typing import Dict, Optional

import discord

from ..utils.guards import _checked_timeout  # noqa: F401
from ..utils.hooks import await_maybe
from ..utils.tasks import _reset_var

# How far a close takes the view's message, in increasing order: a later
# close owes only the part an earlier teardown left undone.
_MESSAGE_LEAVE, _MESSAGE_FREEZE, _MESSAGE_DELETE = 0, 1, 2

# How long a send holds a cancel landing after Discord accepted its message
# while it finishes, so a step that never returns cannot keep the cancel.
_CANCEL_HOLD_SECONDS = 5.0

# Task-manager owner for closes resumed after the holder they were left with
# was cancelled. Not the view's own id: exit() cancels that owner's tasks.
_CLOSE_RESUME_TASK_OWNER = "view_close_resume"

# Edit keywords that carry content outside the component tree, mapped to the
# part of the message each sets. Every render ships the tree as it stands, so
# only these make one render's edit differ from another's beyond it (a V1
# embed, a message's files).
_CONTENT_EDIT_FIELDS = {
    "content": "content",
    "embed": "embeds",
    "embeds": "embeds",
    "attachments": "attachments",
}

# The user_id a navigation passes for a chain with no owner. None would read as
# "not given", and the clicking interaction would then supply one.
_NO_OWNER = object()

# Interactions whose response can update the message they came from.
_ACTING_INTERACTION_TYPES = (
    discord.InteractionType.component,
    discord.InteractionType.modal_submit,
)

# What Discord does with an attachment:// reference no file in the request
# matches, as the send and edit warnings state it.
_UNRESOLVED_REFERENCE_OUTCOME = (
    "Discord refuses a request in which a component names a missing file, "
    "and an embed image naming one shows nothing."
)

# What a person hears from a view that has closed, and what they hear when the
# bot's own code ran on the modal's answer they sent it. The library cannot tell
# what that code did with the answer, so the second states only the order.
_SESSION_ENDED = "This session has ended."
_CLOSED_BEFORE_ANSWER = "This panel had already closed when you sent your answer."

# Whether that code ran, for the default on_session_ended(), whose signature
# carries the interaction alone.
_ANSWER_HANDLED: contextvars.ContextVar = contextvars.ContextVar(
    "cascadeui_answer_handled", default=False
)

# The lists open around this code: each notes a view whenever an edit of it lands, made here
# or in a task started here.
_LANDINGS: contextvars.ContextVar = contextvars.ContextVar("cascadeui_landings", default=())


@contextlib.contextmanager
def _landings_noted():
    """Yield a list of the views whose edits land from inside the block.

    ``_last_landed`` tells of any task's edit, so a render that failed while a
    click's own redraw landed beside it would read as one that had landed.
    """
    landed: list = []
    token = _LANDINGS.set((*_LANDINGS.get(), landed))
    try:
        yield landed
    finally:
        _reset_var(_LANDINGS, token)


# [view, number, task] of a render in progress that can outlast its view's close
# (see _StatefulMixin._render_scope). A task started inside the render copies
# the value.
_LATE_RENDER: contextvars.ContextVar = contextvars.ContextVar("cascadeui_late_render", default=None)

# A render made later than it was asked for. Set by _render_late, whose
# docstring lists the tuple's fields; read through _late_render.
_RENDER_ORIGIN: contextvars.ContextVar = contextvars.ContextVar(
    "cascadeui_render_origin", default=None
)


def _newer_render(seq: int, at: int, resending: bool) -> bool:
    """Whether render ``seq`` replaces what the render numbered ``at`` set.

    Every refresh() of one late render shares its number, and the later one
    wins. A render sent again carries its first attempt's number, and that
    attempt already set what it sets.
    """
    return seq > at or (seq == at and not resending)


def _running_task() -> Optional[asyncio.Task]:
    """The task running now, or ``None`` outside one (a build called with no loop running)."""
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


# // ========================================( View Registry )======================================== // #


# Maps class name -> class for navigation stack resolution
_view_class_registry: Dict[str, type] = {}


def _class_path(cls) -> str:
    """Return the import path (``module.QualName``) that identifies a class.

    The key `_view_class_registry` is built on, and the value navigation
    entries record so `pop()` can resolve them. Distinct from
    `_class_session_key()`, which names a session *family* and may be shared
    by two classes: anything reconstructing a specific class reads this.
    """
    return f"{cls.__module__}.{cls.__qualname__}"


# // ========================================( No Room )======================================== // #


def _no_room(message: str, item) -> ValueError:
    """The ``ValueError`` ``add_item`` raises for an item the message has no room for.

    A plain ``ValueError``, as discord.py's own is, marked with the item that
    did not fit so a pattern can name the hook that added it.
    """
    error = ValueError(message)
    error._cascadeui_no_room = item
    return error


def _no_room_item(error: BaseException):
    """The item a ``_no_room`` refusal could not fit, or ``None`` for any other error."""
    return getattr(error, "_cascadeui_no_room", None)


def _extras_source(extras) -> str:
    """What added the items a pattern lays beside its own, for a refusal to name.

    ``extras`` is the list a rebuild puts back, which holds the auto Exit
    button on the patterns that keep it there (a form keeps it among its
    own buttons); ``None`` is the hook's own run, before the Exit is added.
    """
    if extras is not None and any(map(_is_auto_exit, extras)):
        return "build_extra_items() and auto_exit_button"
    return "build_extra_items()"


def _is_auto_exit(item) -> bool:
    """Whether ``item`` is, or is a row holding, the Exit button ``auto_exit_button`` adds."""
    inner = item.children if isinstance(item, discord.ui.ActionRow) else (item,)
    return any(getattr(each, "_cascadeui_auto_exit", False) is True for each in inner)


# // ========================================( Render Outcome )======================================== // #


class RenderOutcome(str, Enum):
    """What a render call did with the edit it was asked to ship.

    Returned by :meth:`_StatefulMixin.refresh` and relayed by
    :meth:`_StatefulMixin.reload`, so a caller that changed something before
    rendering can tell a shipped edit from one that never left, and a reload
    that ran from one the throttle handed to a scheduled task. Members compare
    equal to their string values (``outcome == "deferred"``), so a caller can
    branch without importing the enum.

    - ``RENDERED``: the edit reached Discord.
    - ``SKIPPED``: the tree matches the last shipped render, so no edit was
      owed. That is usually what the screen shows, but an edit Discord
      applied late can leave an older render there until the next click or
      change.
    - ``DEFERRED``: no edit has shipped yet; the render runs later, when the
      active cooldown or rate-limit window closes, once a send in progress
      has created the message, or when a failed navigation hands the view
      back. From :meth:`_StatefulMixin.reload`, ``on_load`` ran and only
      its edit is held, except on a view armed for its refresh handoff,
      whose reload runs no ``on_load``.
    - ``POSTPONED``: from :meth:`_StatefulMixin.reload` only. A throttle
      window was open, so ``on_load`` has not run; the whole reload runs
      when the window closes.
    - ``DROPPED``: the edit was attempted and is not known to have landed (a
      transport failure, or a request stalled past its bound), or a send
      moved the view to another message while it was on its way. A click's
      one-request edit that stalls is sent again once the click is
      acknowledged; nothing retries the others. The definitively-dropped
      case also reports through :attr:`_StatefulMixin.refresh_degraded`; a
      stalled request is indeterminate, so only the disposition covers it.
    - ``NO_MESSAGE``: no editable message remains, and not because the view
      closed itself. The view has not been sent, the render runs inside the
      view's own ``send()`` (which ships the tree), the message was deleted
      out from under the view (a render after the teardown that deletion
      starts reports it too), or an ephemeral's webhook token has expired.
      Retrying cannot help.
    - ``CLOSED``: the view closed itself (exited, timed out, navigated away
      from, or released when its bot closed) and the render edited nothing:
      a reload or a page, tab, or step render whose turn came after the
      close, or a render after the close deleted the message or left the
      view without one. ``refresh()`` on a closed view whose message is
      still up ships the controls as the close left them and reports
      ``RENDERED``.
    """

    RENDERED = "rendered"
    SKIPPED = "skipped"
    DEFERRED = "deferred"
    POSTPONED = "postponed"
    DROPPED = "dropped"
    NO_MESSAGE = "no_message"
    CLOSED = "closed"

    def __str__(self) -> str:
        # str() of a str-mixin enum member differs across the supported
        # interpreter range; pinning it to the value keeps log and f-string
        # output stable everywhere.
        return self.value


# // ========================================( Held Cancel )======================================== // #


class _HeldCancel:
    """A cancel a send holds while it finishes after Discord accepted its message.

    Held for at most ``_CANCEL_HOLD_SECONDS``: the send is then cancelled
    again, and that cancel goes through, cutting the step running and
    skipping the rest. True once a cancel is held.
    """

    def __init__(self) -> None:
        self.expired = False
        self._task: Optional[asyncio.Task] = None
        self._timer: Optional[asyncio.TimerHandle] = None

    def __bool__(self) -> bool:
        return self._task is not None

    def hold(self) -> None:
        if self._task is None:
            self._task = asyncio.current_task()
            self._timer = asyncio.get_running_loop().call_later(_CANCEL_HOLD_SECONDS, self._expire)

    def _expire(self) -> None:
        self.expired = True
        self._task.cancel()

    def release(self) -> None:
        """Stop the timer, and take back its cancel if it fired.

        Taken back so the caller's ``asyncio.timeout()`` still counts only its
        own cancel and reports ``TimeoutError``.
        """
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
            if self.expired and hasattr(self._task, "uncancel"):
                self._task.uncancel()
