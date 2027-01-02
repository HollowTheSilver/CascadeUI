# // ========================================( Modules )======================================== // #


import asyncio
import copy
import functools
import inspect
import logging
import sys
import uuid
import weakref
from collections import OrderedDict
from typing import (
    AbstractSet,
    Any,
    Callable,
    ClassVar,
    Dict,
    List,
    Mapping,
    Optional,
    Set,
    Tuple,
    Union,
)

import discord

from ..components.base import _dynamic_button_classes
from ..components.types import EmojiInput
from ..state.actions import ActionCreators
from ..state.singleton import get_store
from ..state.store import _SOURCE_VIEW, _unknown_scope
from ..state.types import ScopedData
from ..utils.coercion import _coerce_user_id, _coerce_user_ids, coerce_snowflake_id
from ..utils.deprecation import (
    _in_library,
    map_late_assignments,
    map_renamed_attributes,
    refuse_removed,
    removal_note,
    renamed_attribute,
    warn_deprecated,
)
from ..utils.guards import _called_too_soon
from ..utils.hooks import await_maybe, call_hook_safe, can_accept_positional, is_async_callable
from ..utils.identity import _WeakIdentitySet
from ..utils.overrides import check_private_names
from ..utils.responses import _refused_by_closed_session, _store_of
from ..utils.tasks import _destroyed, _reset_var, get_task_manager
from ._access import _ROOT_LIMIT_UNKNOWN, _AccessMixin
from ._attributes import _AttributesMixin
from ._closing import _ClosingMixin
from ._common import (
    _CONTENT_EDIT_FIELDS,
    _MESSAGE_LEAVE,
    _NO_OWNER,
    _checked_timeout,
    _class_path,
    _view_class_registry,
)
from ._handoff import _HandoffMixin
from ._interaction import _InteractionMixin
from ._loading import _LoadingMixin
from ._moves import _MovesMixin
from ._navigation import _NavigationMixin
from ._refresh import _RefreshMixin
from ._registration import _RegistrationMixin
from ._render_order import _RenderOrderMixin
from ._screen import _Screen
from ._sending import _SendingMixin
from ._session import _SessionMixin
from ._tree import _TreeMixin

logger = logging.getLogger(__name__)

# View classes already warned that their state_selector is never called; weak, and
# matched by identity, as the click-side warned sets are.
_HEARS_NOTHING_WARNED = _WeakIdentitySet()

# An id a scoped read takes: an int, a string of digits, or a Member, User, or Guild.
_ScopeId = Optional[Union[int, str, discord.abc.Snowflake]]

# Re-exported for code that imports them from this module.
from ._access import _class_for_session_key, _user_id_lock_out_warned  # noqa: F401
from ._closing import (  # noqa: F401
    _CLOSE_WAIT_SECONDS,
    _CLOSE_WAITING,
    _MESSAGE_GONE_TASK_OWNER,
    _merge_close,
)
from ._common import (  # noqa: F401
    _ACTING_INTERACTION_TYPES,
    _CANCEL_HOLD_SECONDS,
    _CLOSE_RESUME_TASK_OWNER,
    _LATE_RENDER,
    _MESSAGE_DELETE,
    _MESSAGE_FREEZE,
    _RENDER_ORIGIN,
    _SESSION_ENDED,
    RenderOutcome,
    _HeldCancel,
    _newer_render,
)
from ._loading import (  # noqa: F401
    _RELOAD_LINEAGE,
    _RELOAD_WAIT_WARN_SECONDS,
    _RELOAD_WAITING,
    _merge_reload_kwargs,
    _slow_on_load_warned,
    _slow_render_warned,
)
from ._navigation import _stack_seqs  # noqa: F401
from ._refresh import _CLOUDFLARE_BAN_BACKOFF, _STALL_INFO_SECONDS  # noqa: F401
from ._sending import _hold_cancel  # noqa: F401
from ._tree import _CUSTOM_ID_MAX_CHARS, _CUSTOM_ID_TOKEN_HISTORY  # noqa: F401

# Kwargs that are ephemeral per-invocation and must NOT be saved for
# push/pop reconstruction.  _navigate_to() re-supplies these when
# building the next view, so persisting them would be wrong.
_NON_RECONSTRUCTIBLE_KWARGS = frozenset(
    {
        "context",
        "interaction",
        "state_store",
        "session_id",
        "user_id",
        "guild_id",
        "parent",
    }
)

# Methods the guides taught under a private name, as (old name, public name).
# Where a library class keeps the old name as an alias, a subclass override of
# the old name is called through the public one until the old name is removed.
_RENAMED_METHODS = (
    ("_freeze_components", "freeze_components"),
    ("_build_extra_items", "build_extra_items"),
    ("_build_category_item", "build_category_item"),
    ("_build_category_button", "build_category_button"),
    ("_build_tab_rows", "build_tab_rows"),
    ("_build_progress_header", "build_progress_header"),
    ("_build_category_card", "build_menu_card"),
    ("_extract_page", "page_kwargs"),
    ("refresh_content", "redraw"),
    ("set_page", "show_page"),
    ("switch_tab", "show_tab"),
    ("build_refresh_button", "build_continue_button"),
    ("on_reopen_failure", "on_continue_failure"),
)

# Old names removed after their deprecation, as (old name, public name, the
# release that removed it). The library calls each under its public name, so
# an override left under the old one would never run; such a class is refused.
_REMOVED_METHODS = (
    ("_build_refresh_button", ("build_continue_button", "build_refresh_button"), "4.0.0"),
    ("_safe_defer", "safe_defer", "4.0.0"),
)

# No class in the chain declared a timeout, so discord.py's default applies.
_NO_TIMEOUT = object()

# Nothing in the chain declares a plain value for a name (see _declared_value).
_UNDECLARED = object()


def _default_or_fallback_theme():
    """The global default theme, or a bare ``Theme`` when no default is set."""
    from ..theming.core import Theme, get_default_theme

    return get_default_theme() or Theme("fallback")


def _register_view_class(cls):
    """Auto-register view classes for nav stack class resolution.

    Keyed by the fully-qualified class path so sibling modules can reuse
    short class names without clobbering each other in the registry.
    """
    _view_class_registry[_class_path(cls)] = cls


def _checked_persistence_key(where, value):
    """``value`` when it can key a registry row, else raise naming ``where``.

    Stored keys come back from the database as strings, so a key of any other
    type stops matching its own row after a restart. ``None`` means no key.
    """
    if value is not None and not isinstance(value, str):
        raise TypeError(
            f"{where} must be a str, got {type(value).__name__}."
            f'\n  Fix: build it as a string, e.g. persistence_key=f"panel:{{guild_id}}".'
        )
    if value == "":
        raise ValueError(f"{where} must not be empty.\n  Fix: pass a non-empty string.")
    return value


def _call_as_declared(declared, resolved):
    """The call a wrapper makes for a hook it replaces, given ``self`` first.

    A staticmethod takes no ``self`` and a classmethod takes the instance's
    class, as attribute lookup on the instance would give them; anything else
    is called with ``self``, as ``resolved`` (the class attribute) is.
    """
    if isinstance(declared, (staticmethod, classmethod)):
        return lambda self, *args, **kw: declared.__get__(self, type(self))(*args, **kw)
    return resolved


def _library_load(load):
    """Mark a pattern's ``on_load`` as work a subclass's override cannot skip.

    The work draws the pattern's content, or applies an instance override
    before the first message, so an ``on_load`` override that never calls
    ``super()`` would otherwise send a bare panel. ``__init_subclass__`` runs
    the nearest marked load after such an override; the flag set here tells
    it the override reached one itself.
    """

    @functools.wraps(load)
    async def marked(self, *args, **kw):
        self._library_load_ran = True
        return await load(self, *args, **kw)

    marked._cascadeui_library_load = True
    return marked


def _is_library_load(fn) -> bool:
    return getattr(fn, "_cascadeui_library_load", False) is True


def _stand_in_given_by(module):
    """The ``__init__`` ``module`` gives a Protocol class, or ``None`` when it gives none."""

    class _Probe(module.Protocol):
        pass

    return _Probe.__dict__.get("__init__")


# Module name -> the stand-in __init__ that module gives a Protocol class.
_PROTOCOL_STAND_INS: Dict[str, Any] = {}


def _protocol_stand_in(init) -> bool:
    """Whether ``init`` is the ``__init__`` typing gives a Protocol class.

    typing's calls no other ``__init__`` once the class being built has one of
    its own, and typing_extensions' own (3.10 to 3.12) calls none at all, so a
    ``super().__init__()`` that reaches either ends there. Each is read off a
    Protocol built here, so a version that renames or replaces it is followed.
    """
    if init is None:
        return False
    for name in ("typing", "typing_extensions"):
        module = sys.modules.get(name)
        if module is None:
            continue
        if name not in _PROTOCOL_STAND_INS:
            _PROTOCOL_STAND_INS[name] = _stand_in_given_by(module)
        if init is _PROTOCOL_STAND_INS[name]:
            return True
    return False


def _is_protocol_class(klass) -> bool:
    """Whether ``klass`` is a typing Protocol class."""
    # Read two ways, so a rename of either typing detail keeps the message right.
    return getattr(klass, "_is_protocol", False) is True or _protocol_stand_in(
        klass.__dict__.get("__init__")
    )


def _cannot_call_super(init) -> bool:
    """Whether ``init``'s code names neither ``super`` nor the zero-argument ``__class__`` cell."""
    code = getattr(init, "__code__", None)
    return code is not None and "super" not in code.co_names and "__class__" not in code.co_freevars


def _chain_stop(cls, head):
    """The class whose ``__init__`` ended the chain before the library's, and how.

    The chain starts at the ``__init__`` the kwargs wrapper calls and goes on
    through ``super()``. It ends at the first ``__init__`` whose code cannot
    call ``super()`` (``"init"``) or at the first Protocol it reaches
    (``"protocol"``). An ``__init__`` that names ``super`` is taken to call
    it; when none is certain, ``(None, None)``.
    """
    started = False
    skip_to = None
    for klass in head:
        init = klass.__dict__.get("__init__")
        if skip_to is not None:
            if klass is not skip_to:
                continue
            skip_to, started = None, True
        elif getattr(init, "_cascadeui_captures_kwargs", False):
            # The wrapper calls the __init__ it was built around, which a
            # Protocol listed first can leave on a class further along.
            init = init.__wrapped__
            owner = next((k for k in head if k.__dict__.get("__init__") is init), klass)
            if owner is not klass:
                skip_to = owner
                continue
        if init is None:
            continue
        if _is_protocol_class(klass) and (_protocol_stand_in(init) or _cannot_call_super(init)):
            if started:
                return "protocol", klass
            continue
        started = True
        if _cannot_call_super(init):
            return "init", klass
    return None, None


def _never_set_up(cls) -> str:
    """The refusal for a view whose ``__init__`` chain never reached the library's."""
    base = next((k for k in cls.__mro__ if _in_library(k.__module__)), _StatefulMixin)
    head = cls.__mro__[: cls.__mro__.index(base)]
    kind, stop = _chain_stop(cls, head)
    if kind == "protocol":
        via = next((b for b in cls.__bases__ if stop in b.__mro__), stop)

        def carries(b):
            return not _in_library(b.__module__) and any(map(_is_protocol_class, b.__mro__))

        # The class's own bases, so a reorder keeps every mixin it lists.
        bases = [b for b in cls.__bases__ if not carries(b)]
        bases += [b for b in cls.__bases__ if carries(b)]
        listed = (
            f"{stop.__name__} is a typing.Protocol"
            if via is stop
            else f"{via.__name__} inherits the typing.Protocol {stop.__name__} and is"
        )
        return (
            f"{cls.__name__}() was never set up: {listed} listed before {base.__name__}, "
            f"and the Protocol's __init__ ends the super().__init__() chain there.\n"
            f"  Fix: list {via.__name__} after the view base: "
            f"class {cls.__name__}({', '.join(b.__name__ for b in bases)})."
        )
    if kind == "init":
        return (
            f"{cls.__name__}() was never set up: {stop.__name__}.__init__ returns without "
            f"calling super().__init__(), so {base.__name__}.__init__ never runs.\n"
            f"  Fix: call super().__init__(**kwargs) from {stop.__name__}.__init__."
        )
    return (
        f"{cls.__name__}() was never set up: an __init__ in the class or one of its "
        f"mixins returned without calling super().__init__().\n"
        f"  Fix: call super().__init__(**kwargs) from it."
    )


def _settle_private_names(cls) -> None:
    """Put back the properties a declared value hid, then judge the class's private names.

    Two of the properties keep the store's message indexes current (hidden, a
    deletion or a dynamic click on the view's message would miss the view),
    and two turn a member into its id (hidden, a member assigned later would
    lock its owner out). A value in the class body or a mixin's means nothing
    per view, since ``__init__`` sets the ids itself, so the property goes
    back.

    Runs before a subclass hook calls any private method of the class, so a
    replacement the library could never call is refused by name rather than
    failing inside that call. Running it again changes nothing, so the
    persistent mixin's hook and the view's both run it.
    """
    for name, owner in (
        ("_message", _StatefulMixin),
        ("_registry_message_id", _RegistrationMixin),
        ("user_id", _StatefulMixin),
        ("guild_id", _StatefulMixin),
    ):
        if _declared_value(cls, name) is not _UNDECLARED:
            setattr(cls, name, owner.__dict__[name])
    # After the put-backs, which are the library's own.
    check_private_names(cls)


def _declared_value(cls, name):
    """The plain value the class or a mixin declares for ``name``, else ``_UNDECLARED``.

    Plain means what attribute lookup finds is no function, property, or
    other descriptor, so it would hide the library's property of that name.
    """
    declared = next((k.__dict__[name] for k in cls.__mro__ if name in k.__dict__), _UNDECLARED)
    if callable(declared) or isinstance(declared, (property, classmethod, staticmethod)):
        return _UNDECLARED
    return declared


def _refuse_unusable_hooks(cls, declarations) -> None:
    """Refuse a hook the view could never call as declared, and a removed name.

    ``declarations`` holds what the class itself declares, a plain mixin's
    declarations included. An async ``state_selector`` is refused here because
    ``subscribe()`` sees only the lambda ``_build_selector`` wraps it in.
    """
    # Dispatch compares the selector inline and awaits nothing, so an async one
    # returns a new coroutine each time and filters nothing.
    own_selector = declarations.get("state_selector")
    if own_selector is not None and is_async_callable(own_selector):
        raise TypeError(
            f"{cls.__name__}.state_selector must be synchronous; it is compared "
            f"inline during dispatch, which cannot await it, so an async one is "
            f"never resolved and the view is notified on every action."
            f"\n  Fix: read the slice from the state argument and return it "
            f"directly. Do async work in on_state_changed."
        )
    # A mixin listed after the view class supplies subscribed_actions, which
    # attribute lookup never reaches, so the attribute checks miss it.
    actions, source = cls._declared_subscribed_actions()
    if source is not _StatefulMixin:
        cls._validate_attribute_value("subscribed_actions", actions)
    # The view calls self.state_selector(state); one that cannot take it
    # would raise inside every dispatch, be logged once as a failed
    # selector, and leave the view notified on every action.
    if isinstance(own_selector, (staticmethod, classmethod)):
        selector_fn = own_selector.__func__
        takes = 1 if isinstance(own_selector, staticmethod) else 2
    else:
        selector_fn, takes = own_selector, 2
    if inspect.isfunction(selector_fn) and can_accept_positional(selector_fn, takes) is False:
        raise TypeError(
            f"{cls.__name__}.state_selector cannot be called with (state), which "
            f"the view passes it on every action."
            f"\n  Fix: def state_selector(self, state): return the slice it renders."
        )
    own_files = declarations.get("get_files")
    if own_files is not None and is_async_callable(own_files):
        raise TypeError(
            f"{cls.__name__}.get_files must be synchronous; it runs while a send "
            f"or edit is prepared, which cannot await it."
            f"\n  Fix: build the files in on_load() and return them here."
        )
    # An override on a plain mixin counts; the library's classes define only
    # the new names, so they never match.
    for old, new, removed_in in _REMOVED_METHODS:
        refuse_removed(cls, old, removed_in, new=new)
    refuse_removed(
        cls,
        "build_reopen_view",
        "4.0.0",
        instead=(
            "the Continue button resumes this same view on its own message, running "
            "on_load() and the state render"
        ),
        fix=(
            "move the work into on_load(), which runs at every Continue: it can load fresh "
            "data for the redraw, or call exit() to end the panel."
        ),
    )


def _lift_declared_values(cls) -> None:
    """Make a declared ``timeout``, ``allowed_users``, or ``persistence_key`` the default.

    A value in the class body, or a mixin's, hides the property of that name.
    For ``timeout`` that is the one discord.py and the library change a
    running view's timers through, so a later assignment would reach neither;
    for ``allowed_users`` the one that turns members into ids, so members
    assigned later would be refused; for ``persistence_key`` the one every
    registration reads, so a key passed to the constructor would never be
    saved. Each declared value becomes the constructor's default, and the
    property goes back in front of it.
    """
    declared = _declared_value(cls, "timeout")
    if declared is not _UNDECLARED:
        cls._declared_timeout = _checked_timeout(cls, declared)
        cls.timeout = _ClosingMixin.__dict__["timeout"]
    elif hasattr(cls, "_declared_timeout"):
        # Lifted on a class above, which may not have been persistent.
        _checked_timeout(cls, cls._declared_timeout)
    declared = _declared_value(cls, "allowed_users")
    if declared is not _UNDECLARED:
        cls._cascadeui_allowed_users = (
            None
            if declared is None
            else _coerce_user_ids(declared, f"{cls.__name__}.allowed_users")
        )
        cls.allowed_users = _AccessMixin.__dict__["allowed_users"]
    declared = _declared_value(cls, "persistence_key")
    if declared is not _UNDECLARED:
        cls._declared_persistence_key = _checked_persistence_key(
            f"{cls.__name__}.persistence_key", declared
        )
        cls.persistence_key = _StatefulMixin.__dict__["persistence_key"]


def _map_renamed_methods(cls) -> None:
    """Call an override of a renamed method's old name through the new one, with a warning.

    An override is found the way Python finds a method, so one on a plain
    mixin counts too; a view class above this one had its own definition
    handled already. A pattern that took the new name without ever having the
    old one keeps no alias, so a method of the old name there is the
    subclass's own.
    """
    for old, new in _RENAMED_METHODS:
        owner = next(
            (k for k in cls.__mro__ if new in k.__dict__ or old in k.__dict__),
            None,
        )
        legacy = owner.__dict__.get(old) if owner is not None else None
        alias = next(
            (
                k.__dict__[old]
                for k in cls.__mro__
                if old in k.__dict__ and _in_library(k.__module__)
            ),
            None,
        )
        if (
            legacy is not None
            and not _in_library(owner.__module__)
            and (owner is cls or not issubclass(owner, _StatefulMixin))
            and alias is not None
        ):
            if new in owner.__dict__:
                note = f"{owner.__qualname__}.{new}() is the one called"
            else:
                setattr(cls, new, legacy)
                note = "it is called through the new name until then"
            warn_deprecated(
                f"{owner.__qualname__} overrides {old}(), which is "
                f"{removal_note(alias._cascadeui_since)}: rename it {new}(); {note}."
            )


def _capture_init_kwargs(cls) -> None:
    """Wrap ``__init__`` so it records the keywords ``pop()`` rebuilds the view from."""
    # Keyed on whether a wrapper is inherited, not on cls.__dict__: a
    # pattern can take __init__ from a plain mixin. Only the outermost captures.
    resolved_init = cls.__init__
    if _protocol_stand_in(resolved_init):
        # A Protocol listed before the view base: typing finds the real
        # __init__ at a class's first construction, which a wrapper around
        # its stand-in would hide. Resolve it here instead.
        resolved_init = next(
            init
            for klass in cls.__mro__
            if (init := klass.__dict__.get("__init__")) is not None and not _protocol_stand_in(init)
        )
        cls.__init__ = resolved_init
    if not getattr(resolved_init, "_cascadeui_captures_kwargs", False):
        original_init = resolved_init

        @functools.wraps(original_init)
        def _capturing_init(self, *args, **kw):
            outermost = not hasattr(self, "_pending_init_kwargs")
            if outermost:
                # Positional args (beyond *args pass-through) cannot be
                # captured for push/pop reconstruction.  Fail fast so the
                # error is obvious at construction time, not at pop() time.
                if args:
                    raise TypeError(
                        f"{type(self).__name__}() got positional arguments {args!r}; "
                        f"pop() rebuilds a view from its keywords alone.\n"
                        f"  Fix: pass them as keyword arguments."
                    )
                self._pending_init_kwargs = {
                    k: v for k, v in kw.items() if k not in _NON_RECONSTRUCTIBLE_KWARGS
                }
                # Read by _render_theme() for the renders the body runs.
                self.__dict__["_constructing"] = True
                # A view built while another draws is no part of that render, so
                # the composites its body makes take nothing from the other view.
                from ..theming.context import _current_view

                rendering = _current_view.set(None)
            try:
                original_init(self, *args, **kw)
            except BaseException:
                # The view subscribed (and may have registered for undo)
                # before a body that raised; left, both would keep a view
                # no caller received alive. Both removals are idempotent.
                view_id = getattr(self, "id", None)
                store = getattr(self, "state_store", None)
                if view_id is not None and store is not None:
                    store._unsubscribe(view_id)
                    store._undo_enabled_views.pop(view_id, None)
                raise
            finally:
                if outermost:
                    self.__dict__.pop("_constructing", None)
                    _reset_var(_current_view, rendering)
            # The library's __init__ consumes the capture, so one left
            # here means it never ran and the view has no id or store.
            if outermost and hasattr(self, "_pending_init_kwargs"):
                del self._pending_init_kwargs
                raise TypeError(_never_set_up(type(self)))
            if outermost:
                # Unsure, since what the caller gives the view, now or before its
                # send, can be older than the state.
                self.state_store._note_selected(self.id, self._read_state_selection())
                self.state_store._doubt_selected(self.id)

        _capturing_init._cascadeui_captures_kwargs = True
        cls.__init__ = _capturing_init


def _theme_build_ui(cls, declarations) -> None:
    """Run the class's ``build_ui`` inside the view's theme, then stabilize its ids."""
    # card() and stats_card() read the theme. One from a plain mixin is
    # wrapped on this class, which reads it first; a class below this one
    # finds the wrapper here and is not wrapped again.
    if "build_ui" in declarations:
        original_build = cls.build_ui
        call_build = _call_as_declared(declarations["build_ui"], original_build)

        # The sync wrapper stays sync: three classes call build_ui() from
        # __init__. iscoroutinefunction misses a callable instance, a partial
        # around one, or a function returning a coroutine, so the sync branch
        # checks the result: with a coroutine in hand nothing is built yet.
        if inspect.iscoroutinefunction(original_build):

            @functools.wraps(original_build)
            async def _themed_build_ui(self, *args, **kw):
                from ..theming.context import theme_context

                with theme_context(self._render_theme(), view=self), self._tree_kept_on_raise():
                    result = await call_build(self, *args, **kw)
                    self._stabilize_custom_ids()
                    return result

        else:

            @functools.wraps(original_build)
            def _themed_build_ui(self, *args, **kw):
                from ..theming.context import theme_context

                build = self._tree_build()
                with (
                    theme_context(self._render_theme(), view=self),
                    self._tree_kept_on_raise(build),
                ):
                    result = call_build(self, *args, **kw)
                    if not inspect.isawaitable(result):
                        self._stabilize_custom_ids()
                        return result

                # Re-enters the theme for the body rather than holding it
                # across the await, which would leak it into whatever else
                # the awaiting task runs.
                async def _finish_themed_build():
                    with (
                        theme_context(self._render_theme(), view=self),
                        self._tree_kept_on_raise(build),
                    ):
                        value = await result
                        self._stabilize_custom_ids()
                        return value

                return _finish_themed_build()

        cls.build_ui = _themed_build_ui


def _theme_on_load(cls, declarations) -> None:
    """Run the class's ``on_load`` inside the view's theme, then any pattern load it skipped."""
    # It builds trees as build_ui does, and one that raises part way (a
    # failed fetch) leaves the tree it found.
    # Custom_id stabilization is not repeated here: send, navigation, and
    # refresh() stabilize at their own seams.
    if "on_load" in declarations:
        original_load = cls.on_load
        call_load = _call_as_declared(declarations["on_load"], original_load)
        # The pattern load an override replaces, run after it when the
        # override never reached it through super().
        library_load = None
        if not _is_library_load(original_load):
            library_load = next(
                (
                    k.__dict__["on_load"]
                    for k in cls.__mro__[1:]
                    if _is_library_load(k.__dict__.get("on_load"))
                ),
                None,
            )

        @functools.wraps(original_load)
        async def _themed_on_load(self, *args, **kw):
            from ..theming.context import theme_context

            with theme_context(self.get_theme(), view=self), self._tree_kept_on_raise():
                # The wrapper is always a coroutine function because the
                # library awaits ``on_load`` at three render seams, but the
                # override it wraps need not be: a preload with no I/O
                # reads naturally as a plain ``def``.
                if library_load is None:
                    return await await_maybe(call_load(self, *args, **kw))
                self._library_load_ran = False
                result = await await_maybe(call_load(self, *args, **kw))
                if not self._library_load_ran:
                    await library_load(self)
                return result

        cls.on_load = _themed_on_load


# // ========================================( Mixin )======================================== // #


class _StatefulMixin(
    _AttributesMixin,
    _AccessMixin,
    _SessionMixin,
    _SendingMixin,
    _LoadingMixin,
    _RenderOrderMixin,
    _RefreshMixin,
    _MovesMixin,
    _TreeMixin,
    _ClosingMixin,
    _RegistrationMixin,
    _HandoffMixin,
    _InteractionMixin,
    _NavigationMixin,
):
    """View-agnostic state management shared by StatefulView (V1) and StatefulLayoutView (V2).

    Holds the construction pipeline, the policy defaults every view reads, the
    store interface (dispatch, selectors, scoped state), and the liveness
    checks every phase of a view's life makes. The feature mixins it inherits from hold the
    rest, one concern each. Concrete view classes combine it with either
    ``discord.ui.View`` (V1) or ``discord.ui.LayoutView`` (V2) and provide a
    version-specific ``send()`` method.
    """

    # Subclass config: state scoping ("user", "guild", "user_guild", "global", or None).
    # Governs which slice of the Redux store this view reads/writes via
    # ``scoped_state`` and ``dispatch_scoped``. Distinct from
    # ``instance_scope``, which governs session-limit indexing.
    state_scope: Optional[str] = None

    # Subclass config: the slot under ``state["application"]`` this view's
    # scoped writes land in; ``None`` uses the shared ``"scoped"`` slot.
    scoped_slot: Optional[str] = None

    # Subclass config: slot names saved to disk, registered at class
    # definition (as ``access_slot(..., persistent=True)`` would).
    persistent_slots: ClassVar[tuple] = ()

    # Action types that trigger on_state_changed. Empty means none, apart from
    # an UNDO or REDO of this view's own history or of a step whose actions it
    # subscribes to. None means all.
    subscribed_actions: Optional[AbstractSet[str]] = frozenset()

    # Subclass config: enable undo/redo support
    enable_undo: bool = False
    undo_limit: Optional[int] = 20

    # Subclass config: auto-add a back button when pushed onto nav stack
    auto_back_button: bool = False

    # Subclass config: instance limiting
    instance_limit: Optional[int] = None  # None = unlimited
    instance_scope: str = "user_guild"  # "user", "guild", "user_guild", "global"
    instance_policy: str = "replace"  # "replace" or "reject"
    # Sent when a user hits the instance limit; falsy uses
    # ``InstanceLimitError.default_message``. Override on_instance_limit for more.
    instance_limit_message: Optional[str] = None

    # Subclass config: users one view can hold, owner included (a lobby cap),
    # unlike instance_limit, which counts views. ``None`` is unlimited.
    participant_limit: Optional[int] = None
    # Sent to a joiner past the cap; None sends nothing. Override
    # on_participant_limit for more.
    participant_limit_message: Optional[str] = "This session is full."

    # Subclass config: send() registers every non-owner in ``allowed_users``
    # as a participant, all or nothing, before posting.
    auto_register_participants: bool = False

    # Subclass config: a view holding other users' participants or children
    # is not replaced by the instance limit; when too few other views can be
    # replaced, the new view is rejected instead.
    protect_attached: bool = True

    # Subclass config: interaction ownership
    owner_only: bool = True  # Reject interactions from non-owners
    # Permissions every click must also hold, after owner_only / allowed_users pass;
    # None sets no rule. Checked on each click, so one lost meanwhile refuses.
    required_permissions: Optional[discord.Permissions] = None
    # Sent to a user the access check refuses; None sends nothing. Override
    # on_unauthorized for more.
    unauthorized_message: Optional[str] = "You cannot interact with this."
    # Sent to a user the view admits who lacks required_permissions; {permissions}
    # names only what they lack, None sends nothing. Override on_missing_permissions for more.
    missing_permissions_message: Optional[str] = "You need {permissions} to use this."
    # The description in on_error's default red embed; None logs the error and
    # sends nothing. Override on_error for more.
    error_message: Optional[str] = "That didn't work because of an error in the bot."

    # Subclass config: whether respond() replies privately by default, here and in
    # the modals this view opens. ephemeral= in a call wins.
    ephemeral_replies: bool = False

    # Subclass config: auto-defer safety net
    auto_defer: bool = True
    # Seconds before the timer acks an unanswered interaction, inside
    # Discord's 3s deadline (counted from the interaction's creation). The
    # one-request edit budgets are this minus 1.0.
    auto_defer_delay: float = 2.5
    # Ack before the access checks and the callback, for a callback that
    # blocks the loop. Costs the one-request refresh, and open_modal() then
    # falls back to an ephemeral message.
    ack_first: bool = False

    # Subclass config: minimum gap in milliseconds between background edits;
    # renders inside it coalesce into one at the boundary. The 429 backoff
    # is separate and always on.
    refresh_cooldown_ms: Optional[int] = None

    # Subclass config: seconds a Discord edit may stall before it is
    # cancelled. discord.py passes no timeout, so ``None`` leaves only
    # aiohttp's default of five minutes per request.
    edit_timeout: Optional[float] = 60.0

    # Subclass config: run a view's clicks one at a time.
    serialize_interactions: bool = True

    # Subclass config: repeat opens of the class by one user share a session
    # (undo, shared_data) instead of each getting its own.
    session_continuity: ClassVar[bool] = False

    # Subclass config: add a Continue button before an ephemeral's 15-minute
    # token expires. ``None`` derives from ``timeout`` at each send (engaged
    # above 900s or with no timeout). The library never assigns it.
    auto_continue_button: Optional[bool] = None
    auto_refresh_ephemeral = renamed_attribute("auto_continue_button", since="4.3.0")
    # How long before the message's newest token expires the view arms the
    # Continue button, or times out a view that declines it.
    continue_warning_seconds: int = 90
    refresh_warning_seconds = renamed_attribute("continue_warning_seconds", since="4.3.0")
    continue_button_label: str = "Continue Session"
    continue_button_emoji: EmojiInput = "\U0001f504"  # 🔄
    continue_button_style: discord.ButtonStyle = discord.ButtonStyle.primary
    refresh_button_label = renamed_attribute("continue_button_label", since="4.3.0")
    refresh_button_emoji = renamed_attribute("continue_button_emoji", since="4.3.0")
    refresh_button_style = renamed_attribute("continue_button_style", since="4.3.0")
    # Sent when the Continue button cannot resume the panel; None sends
    # nothing. Override on_continue_failure for more.
    continue_failure_message: Optional[str] = (
        "Could not continue this session. Try again, or reopen it from the original command."
    )
    reopen_failure_message = renamed_attribute("continue_failure_message", since="4.3.0")

    # Sent when a modal is submitted after this view closed. ``None`` sends
    # nothing.
    session_ended_message: Optional[str] = _SESSION_ENDED

    # What the instance limit's replacement does to the old view's message:
    # "delete", or "disable" (V2 freezes the components, V1 removes them).
    # Only that transition reads it.
    replace_policy: str = "delete"
    # Sent to the channel when a view with participants is replaced; ``None``
    # is silent. Override on_replaced for more.
    replaced_message: Optional[str] = None

    # What exit() does to the message when no delete_message is passed, and
    # how a view sent again closes the message it left. A timeout reads
    # timeout_policy instead.
    exit_policy: str = "disable"
    # What a timeout does to the message, with the same two values.
    timeout_policy: str = "disable"

    # Mention rules for this view's message, on the send and every refresh.
    # ``None`` uses the client's. Unrelated to allowed_users.
    allowed_mentions: Optional[discord.AllowedMentions] = None

    # Subclass config, wrapped in staticmethod(): the content this view supplies
    # for its own push and pop edits (a V1 view's embed). A caller's rebuild=
    # dict overrides it for the fields it names. See docs/api/views.md#nav_rebuild.
    nav_rebuild: ClassVar[Optional[Callable]] = None

    # Persistent view marker -- overridden to True by PersistentView / PersistentLayoutView
    _persistent: bool = False

    # // ==================( Construction )================== // #

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        _settle_private_names(cls)
        # Before anything reads the class's values, so a renamed attribute set
        # under its old name is validated and used as the new one.
        map_renamed_attributes(cls, cls._declarations())
        # Validated before the class is registered anywhere, so a definition
        # that is going to be refused is never left resolvable by a later
        # lookup. Subclass hooks further down the chain read the pin to key
        # their own registries, which is why its shape is settled first.
        cls._validate_session_class_key()
        cls._validate_class_attributes()
        declarations = cls._declarations()
        _refuse_unusable_hooks(cls, declarations)
        # Its warning is an error under -W error, so it too runs before the registration.
        _map_renamed_methods(cls)
        _lift_declared_values(cls)
        # After every refusal, so a refused class is never left registered.
        _register_view_class(cls)

        # Register declared persistent slot names with the module-level
        # set the middleware checks. Sticky by design -- once any class
        # declares a slot name persistent, every ``access_slot`` write to
        # that name is flushed regardless of which reducer performs it.
        slots = declarations.get("persistent_slots")
        if slots:
            from ..state.slots import _PERSISTENT_SLOTS

            for slot_name in slots:
                _PERSISTENT_SLOTS.add(slot_name)

        _capture_init_kwargs(cls)
        _theme_build_ui(cls, declarations)
        _theme_on_load(cls, declarations)

    def __init__(self, *args, **kwargs):
        map_late_assignments(type(self))
        # Extract custom arguments before passing to View/LayoutView
        self.state_store = kwargs.pop("state_store", None) or get_store()
        self.session_id = kwargs.pop("session_id", None)
        user_id = kwargs.pop("user_id", None)
        # A navigation from a view with no owner passes _NO_OWNER, so the
        # clicking interaction does not become the new view's owner.
        ownerless = user_id is _NO_OWNER
        self.user_id = None if ownerless else user_id
        # Whether user_id was explicitly supplied (vs framework-derived below
        # from the interaction/context). Drives the divergence warning after
        # coercion so a consumer repurposing this reserved kwarg for their own
        # data is flagged at the point of the mistake.
        _user_id_supplied = self.user_id is not None
        self.guild_id = kwargs.pop("guild_id", None)
        # Read by push(instance), which keeps a guild the caller named.
        self._explicit_guild_id = self.guild_id is not None
        self.context = kwargs.pop("context", None)
        self.interaction = kwargs.pop("interaction", None)
        theme = kwargs.pop("theme", None)
        if theme is not None:
            from ..theming.core import Theme

            # Read at every render (get_theme(), the card backstop), so a name
            # passed here would fail the first send with an AttributeError.
            if not isinstance(theme, Theme):
                raise TypeError(
                    f"{type(self).__name__}(theme=) must be a Theme instance or None, "
                    f"got {type(theme).__name__}: {theme!r:.60}\n"
                    f"  Fix: pass the Theme object (dark_theme); a name is what "
                    f"set_default_theme() and get_theme() take."
                )
        self.theme = theme or getattr(type(self), "theme", None)
        self._persistence_key = _checked_persistence_key(
            "persistence_key=",
            kwargs.pop("persistence_key", getattr(type(self), "_declared_persistence_key", None)),
        )
        _parent = kwargs.pop("parent", None)
        if _parent is not None and not isinstance(_parent, _StatefulMixin):
            raise TypeError(
                f"parent= must be a StatefulView or StatefulLayoutView instance, "
                f"got {type(_parent).__name__}"
            )
        self._pending_parent = _parent

        # The kwargs the __init_subclass__ wrapper captured from the most
        # derived class, before any __init__ consumed them.
        self._init_kwargs = getattr(self, "_pending_init_kwargs", {})
        if hasattr(self, "_pending_init_kwargs"):
            del self._pending_init_kwargs
        elif self.theme is not None:
            # No wrapper ran -- StatefulView used directly, capture manually
            self._init_kwargs["theme"] = self.theme
        # Every rebuild (pop(), a registry row) finds a key the class declared
        # where it finds a key that was passed.
        if self._persistence_key is not None:
            self._init_kwargs.setdefault("persistence_key", self._persistence_key)
        # The kwargs cannot carry these, so a rebuild from them (pop()) sets
        # them again.
        self._class_overrides = {}

        early = self.__dict__.pop("_timeout_before_init", _NO_TIMEOUT)
        if "timeout" not in kwargs:
            declared = early
            if declared is _NO_TIMEOUT:
                declared = getattr(type(self), "_declared_timeout", _NO_TIMEOUT)
            if declared is not _NO_TIMEOUT:
                kwargs["timeout"] = declared
        if "timeout" in kwargs:
            # discord.py stores it without its setter, so the setter's check
            # does not see it.
            _checked_timeout(type(self), kwargs["timeout"])

        # Initialize the discord.py base class (View or LayoutView)
        super().__init__(*args, **kwargs)

        # Unique identifier for this view instance
        self.id = str(uuid.uuid4())
        # Signature of what a button does -> the number its custom_id carries.
        self._custom_id_tokens: OrderedDict = OrderedDict()
        self._custom_id_token_next = 0

        # _message is the re-fetched channel message after a non-ephemeral
        # send (no token expiry); an ephemeral keeps the interaction's handle.
        # _handle is the newest interaction whose answer updated that message,
        # whose token outlives the send's (see _adopt_handle).
        self._message = None
        self._handle = None
        # When the newest token that reaches the message expires (monotonic).
        self._token_expires = 0.0
        # The message was deleted out from under the view, not by its own
        # close: a render that finds the view closed by the teardown that
        # followed still reports NO_MESSAGE (see _closed_outcome).
        self._message_deleted = False
        self._ephemeral = False
        # When the Continue button arms (continue_warning_seconds before the
        # send token's 900s window closes), so a re-schedule after a
        # rolled-back navigation sleeps only the time that remains.
        self._ephemeral_arm_deadline = None
        # discord.py times only a view it stores; one it never stored (a card sent
        # to a channel or as a followup) is timed out by the library (_note_landed).
        self._idle_timer: Optional[asyncio.TimerHandle] = None
        self._last_landed = 0.0
        # What auto_continue_button=None resolved to (from timeout, or the
        # navigation source). An explicit declaration wins over it.
        self._refresh_handoff_resolved: Optional[bool] = None

        # What the message is known to show (see views/_screen.py).
        self._screen = _Screen()
        # Two edits were answered out of order since the redraw that corrects it
        # last looked, and whether that redraw is waiting or running.
        self._swapped = False
        self._swap_redraw = False
        # When a stalled one-request edit last logged at INFO; the stalls
        # within _STALL_INFO_SECONDS after it log at DEBUG.
        self._stall_reported_at: Optional[float] = None
        # Numbers each refresh() as it begins, and records the newest render
        # that reached the message or stalled, for the tree and for content
        # carried in keywords (see _ship_stalled_render).
        self._render_seq: int = 0
        self._superseded_at: Dict[str, int] = {
            "tree": 0,
            **dict.fromkeys(_CONTENT_EDIT_FIELDS.values(), 0),
        }
        # The number of the newest redraw that rebuilt the tree and reached the
        # message in a teardown edit (a failed navigation's nav_rebuild). A
        # late render asked for before it would ship its tree over it.
        self._redrawn_at: int = 0
        # A redraw marked before the teardown edit carrying it lands: what its
        # marks replaced and its number, and the edit's outcome while in flight.
        self._redraw_marks: Optional[Tuple[Dict[str, int], int]] = None
        self._redraw_landing: Optional[asyncio.Future] = None
        # Done once the latest close's freeze or strip has ended, however it ended.
        self._close_landing: Optional[asyncio.Future] = None
        # V2: the mention rules of the newest render that changed the message,
        # its number, and what its tree showed. A V2 edit rebuilds mentions
        # from the whole tree, so every one carries these.
        self._mention_rules: Tuple[Optional[discord.AllowedMentions], int, Any] = (None, 0, None)
        # That record, once an older render has shipped a tree a newer one
        # changed: the message's rules are behind its tree, so the next newer
        # render ships to set them even when the tree is unchanged.
        self._rules_behind: Optional[tuple] = None
        # Set when refresh() swallowed a transport failure (refresh_degraded).
        self._refresh_degraded: bool = False

        # Whether state registration has been done
        self._registered = False

        # Session origin: when a view is pushed via navigation, this is set to
        # the root view's class name so the entire nav chain is tracked under
        # one instance index key.  None means this view IS the root.
        self._instance_root_class: Optional[str] = None
        # The root's instance_scope, which keys this view in the instance
        # index while it is part of the root's chain. None means its own.
        self._instance_root_scope: Optional[str] = None
        # The root's instance_limit as it stood on the root instance, so an
        # override set there holds for the chain; unknown until a push carries it.
        self._instance_root_limit = _ROOT_LIMIT_UNKNOWN
        # (source, undo seqs, redo seqs) carried onto this view by a navigation
        # in flight, settled at its commit.
        self._undo_carried = None

        # View-local navigation stack.  On push, the new view receives
        # parent._nav_stack + [entry_for_parent].  On pop, the restored
        # view receives current._nav_stack[:-1].  Each view owns its own
        # breadcrumb trail independently.
        self._nav_stack: list = []

        # Participants: non-owner users registered in the instance index.
        # Used by multi-user views (games, collaborative tools) so that
        # instance limiting applies to all participants, not just the owner.
        self._cascadeui_participants: Set[int] = set()

        # Attached children: tracked for automatic cleanup on exit/timeout.
        # Views registered via attach_child() are exited when this view exits.
        self._attached_children: list = []

        # Back-pointer to the parent that called attach_child(self), if any.
        self._attached_to = None

        self._continue_armed: bool = False
        # The top-level items the arming installed, which refresh() puts back;
        # the tree before it and the controls it disabled, which a send of the
        # armed view puts back as they were.
        self._armed_children: list = []
        self._armed_from: list = []
        self._armed_disabled: list = []

        self.task_manager = get_task_manager()

        # Interaction serialization lock -- prevents racing message edits
        # from rapid button clicks that cause "didn't respond in time"
        self._interaction_lock = asyncio.Lock()
        # The interaction the lock is held for, and the turn holding it; None while it is free.
        self._lock_held_for = None
        self._active_turn = None
        # Turns a click gave up while its code still runs (release_turn(), Modal.wait()).
        self._paused_turns = set()

        # Update coalescing -- prevents concurrent on_state_changed calls
        # on the same view when multiple dispatches converge on one subscriber
        self._update_lock = asyncio.Lock()
        self._update_pending = False
        # The clicks a testing helper delivers whose notifications folded into
        # the render running, so its re-run's errors are theirs.
        self._pending_click_errors: tuple = ()
        # What a V1 view's send() was given for the message's own fields
        # ("content", "embeds"), shown again when navigation comes back to it.
        self._sent_fields: dict = {}

        # Two windows, kept apart because only the first is waived for an
        # edit answering a click: the refresh_cooldown_ms pacing, and
        # Discord's 429 backoff. One deferred task serves any number of
        # refreshes inside a window.
        self._cooldown_not_before: float = 0.0
        self._ratelimit_not_before: float = 0.0
        self._deferred_refresh_task: Optional[asyncio.Task] = None
        # The keywords of the last render asked of a torn-down view, which the
        # deferred task ships as the tree stands: it cannot re-render from state.
        self._closed_render_kwargs: Optional[Dict[str, Any]] = None
        self._message_gone_task: Optional[asyncio.Task] = None
        # (message id, {reference: (source, digest, hooked)}) for the files on
        # this view's message: get_files()'s, and those a caller passed.
        self._files_shown: Optional[Tuple[int, Dict[str, Any]]] = None
        # (message id, references) of the last edit warned about leaving
        # references without a file, so a redraw does not log the same gap.
        self._unresolved_warned: Optional[Tuple[int, frozenset]] = None
        # Set when reload() is called inside a cooldown window so the single
        # deferred task re-fetches (via reload) at the boundary instead of a
        # plain on_state_changed re-render: coalescing a burst of out-of-band
        # reloads into one on_load fetch.
        self._reload_pending: bool = False
        # Keyword args of the reload() that got coalesced, replayed by the
        # deferred boundary task so a forwarded reload keyword (e.g. force)
        # survives the defer.
        self._pending_reload_kwargs: dict = {}
        # Reload serialization primitives (one reload's on_load + render
        # at a time); see reload() for the full contract and the
        # reentrancy raise.
        self._reload_lock = asyncio.Lock()
        self._reload_task: Optional[asyncio.Task] = None
        # The task whose reload() is drawing through redraw() now.
        self._reload_drawing: Optional[asyncio.Task] = None
        self._reload_label: Optional[str] = None
        self._reload_mark: Optional[object] = None
        # A render that could not run while another task held the reload
        # turn or was sending the view (a state notification, a refresh); the
        # turn's release, or the end of the send, replays it.
        self._render_after_turn = False
        # The number of the newest state render deferred to that replay.
        self._deferred_origin = 0
        # The clicks a testing helper delivers that asked for what the replay
        # runs, so an error it raises is theirs, not the releasing task's.
        self._replay_click_errors: tuple = ()
        # Refreshes deferred during a send, while a push or pop from this view
        # is in flight, or by a cooldown or rate-limit window, by the part of
        # the message each keyword sets (a V1 embed), with the number of the
        # render that asked for it. The replay, or the window's end, ships what
        # no newer render has set.
        self._held: Dict[str, Tuple[Dict[str, Any], int]] = {}
        # Set when a window held a call, so the window's end (or its successor)
        # ships it, and the held parts the window's end is merging into its
        # render's edit, with the task making that edit.
        self._held_for_window = False
        self._window_merge: Optional[Tuple[dict, Any, asyncio.Task]] = None
        # The earliest time content held again after a failed edit is retried,
        # and how many such edits failed in a row (each doubles the wait).
        self._held_retry_at = 0.0
        self._held_retries = 0
        # The replay and redraw tasks scheduled to ship it (_deliver_later).
        self._deliveries: Set[asyncio.Task] = set()
        # V2: _mention_rules as the renders held during a send left them.
        self._held_mention_rules: Optional[Tuple[Any, int, Any]] = None
        # The render number when the running send began: the send's post
        # replaces everything asked for before it.
        self._send_start = 0
        # The task running send() until the message exists. Another task's
        # render waits for it, and the release of its delivery turn replays
        # what was deferred.
        self._sending_task: Optional[asyncio.Task] = None
        # The per-send state a send found on a view already live on a message,
        # put back if that send fails; None for a first send.
        self._live_before_send: Optional[tuple] = None
        # "Away" while a push or pop from this view is in flight: subscribed,
        # but its renders are recorded for a rollback instead of edited, and
        # other closes, clicks and navigations wait on _navigation_settled.
        self._away_for_navigation = False
        self._missed_while_away = False
        self._arm_after_rollback = False
        # The Continue button's arming, declined while a close was under way
        # that could still be undone (a failed replace(), a close cut off).
        self._arm_after_close = False
        self._navigation_task: Optional[asyncio.Task] = None
        self._navigation_settled = asyncio.Event()
        self._navigation_settled.set()
        # Whether the push or pop in flight has sent a request yet, the
        # destination it built, for the settle, and the refusal Discord gave
        # its body, raised once the settle has run.
        self._nav_edit_started = False
        self._navigation_destination = None
        self._nav_refused = None
        # What the person pushing lacks for a destination only they could use,
        # and on that destination, that its push was refused.
        self._nav_denied = None
        self._denied = False
        # The view a landed push or pop handed this view's message to.
        self._successor = None
        self._warned_handed_over = False
        # Exits of this view the library is running (cleanup that follows a
        # push it waited out). No stale reference made them, so the
        # handed-over warning skips them.
        self._library_exits = 0
        # A navigation destination a failed push or pop discarded.
        self._discarded = False
        # A navigation is removing this view's state row, and a close leaves
        # the removal to it.
        self._destroy_in_flight = False
        # A V1 exit removed the controls from the message.
        self._controls_removed = False
        # Set once exit() has begun: the view takes no more clicks or
        # navigation while its children close, before it stops.
        self._closing = False
        # A failed navigation owes this view a redraw that has not run yet; a
        # freeze that begins first ships the content in its own edit.
        self._reclaim_pending = False
        # The render number when the last push or pop from this view began,
        # and the one the owed redraw is numbered at: renders asked for after
        # that navigation began are newer than its redraw.
        self._nav_began_at = 0
        self._reclaim_began = 0
        # The redraw found a close under way and left it to that close; an
        # undone close runs it again.
        self._reclaim_declined = False
        # On a push or pop destination, the view whose navigation is bringing
        # it in, until that navigation settles. It does not own the message
        # yet, so renders other than the navigation's own edit are recorded
        # and replayed once it does.
        self._arriving_from = None
        # Renders of this view's message awaiting Discord, one future each,
        # from a render's first request to its last. A push or pop waits for
        # them before its own edit, so an older render cannot land last.
        self._edits_pending: Set[asyncio.Future] = set()
        # The tree the newest of them carries.
        self._sent_digest: Optional[int] = None
        # Those that answer an interaction, and stalled renders sent again,
        # each with a weak reference to the task sending it: a render made
        # meanwhile waits for them.
        self._answers_in_flight: Dict[asyncio.Future, weakref.ref] = {}
        # The claims above that are stalled renders sent again: one waits only
        # for those recorded before its own, so two never wait on each other.
        self._resend_claims: Set[asyncio.Future] = set()
        # The task running a state-driven render, which takes no turn: a turn
        # taker waits for it, since that render rebuilds the tree as it goes.
        self._render_task: Optional[asyncio.Task] = None
        # That render's lineage mark, as _reload_mark is a reload turn's.
        self._render_mark: Optional[object] = None
        # Its rounds (a coalesced notification re-runs it) begun and finished,
        # and a future per wait for the round in progress to end. Futures, not
        # an event, since an event a waiter bound to a loop that has since
        # closed refuses every later wait and wake.
        self._render_rounds = 0
        self._render_rounds_done = 0
        self._round_waiters: List[asyncio.Future] = []
        # An edit left to that render runs from its replay once it ends.
        self._replay_after_render = False
        # A redraw that could not go out (another task building, a cooldown
        # window), by the number it was asked at: run whole again by the
        # replay or the deferred render, under that number.
        self._redraw_owed: Optional[int] = None
        # A failed navigation's redraw left to a deferred state render, by its
        # number: the tree ships if that render sends nothing.
        self._reclaim_tree_owed = 0
        # Tasks running inside a reload turn or state render they joined by
        # lineage, each with a mark per nested join. One the holder started
        # and did not await can outlast it, so the next turn and state render
        # wait for it.
        self._joiners: Dict[asyncio.Task, list] = {}
        self._joiner_left = asyncio.Event()
        # The task sending or closing this view, and whether it is a send. A
        # close that finds the turn held records itself: it waits out another
        # close, and a send carries it out.
        self._lifecycle_task: Optional[asyncio.Task] = None
        self._lifecycle_sending = False
        self._lifecycle_idle = asyncio.Event()
        self._lifecycle_idle.set()
        # Closes recorded and not yet carried out: None, or (exit, how far the
        # message closes). And how far a teardown has closed the message, so
        # a later close does only what an earlier one left undone.
        self._close_request: Optional[Tuple[bool, int]] = None
        self._message_closed = _MESSAGE_LEAVE
        # The part of the request other callers left with the holder, which a
        # holder cut off by a cancel hands on rather than drops.
        self._left_close: Optional[Tuple[bool, int]] = None
        # Ids of the views attached when the current send began, which a
        # refused send releases rather than closes.
        self._attached_before_send: frozenset = frozenset()
        # Stopped by its timer rather than stop(), so its on_timeout() decides.
        self._timed_out = False
        # Why the view closes, for on_closed(), where the close itself cannot tell;
        # whether a close has begun; and whether the hook has run.
        self._close_reason: Optional[str] = None
        self._close_began = False
        self._session_data_at_close: Optional[Dict[str, Any]] = None
        self._closed_told = False
        # Turn takers between entering _reload_turn and holding the lock. A
        # render does not start while there is one.
        self._turn_claims = 0

        # Derive user_id, guild_id, and session_id from context/interaction
        if self.interaction is None and self.context is not None:
            if hasattr(self.context, "interaction") and self.context.interaction:
                self.interaction = self.context.interaction

            if self.user_id is None and not ownerless and hasattr(self.context, "author"):
                self.user_id = self.context.author.id

            if self.guild_id is None and hasattr(self.context, "guild") and self.context.guild:
                self.guild_id = self.context.guild.id

        if self.interaction is not None:
            if self.user_id is None and not ownerless:
                self.user_id = self.interaction.user.id
            if self.guild_id is None:
                self.guild_id = self.interaction.guild_id

        # Recorded for _warn_if_locked_out, which runs at send once the
        # subclass __init__ has finished and allowed_users exists.
        self._explicit_user_id = _user_id_supplied

        # The id derived here, so an owner set before the send can derive it
        # again; a session given or set any other way is left alone.
        self._derived_session_id = None
        if self.session_id is None:
            self.session_id = self._derived_session_id = self._derive_session_id()

        # Copied per instance, so an override on one view leaves the class alone.
        declared, _ = type(self)._declared_subscribed_actions()
        self.subscribed_actions = None if declared is None else set(declared)

        # Build selector from the view's state_selector method (if overridden)
        selector = self._build_selector()

        # Unlike subscribe(), no first selection is taken: a state_selector may
        # read attributes the subclass sets after this returns. One is taken as
        # the constructor ends, only to tell a view whose value changed from one
        # redrawn just to be sure (the digest skips an unchanged tree).
        self.state_store._subscribe_view(
            self.id, self._handle_state_notification, self.subscribed_actions, selector
        )
        self.state_store._check_listened_types(
            f"{type(self).__name__}.subscribed_actions", self.subscribed_actions
        )

        # Register for undo tracking if this view has it enabled
        if self.enable_undo:
            self.state_store._undo_enabled_views[self.id] = self.undo_limit

    def __del__(self):
        """Drop this view's state subscriber and registration so GC can collect it.

        Only entries that are this object's: a copy shares the view's id, and
        collecting the copy leaves the original subscribed and registered.
        """
        if hasattr(self, "state_store") and hasattr(self, "id"):
            store = self.state_store
            entry = store.subscribers.get(self.id)
            if entry is not None and getattr(entry[0], "__self__", None) is self:
                store._unsubscribe(self.id)
            if store._active_views.get(self.id) is self:
                store._unregister_view(self.id)

    # // ==================( Identity )================== // #

    @property
    def persistence_key(self) -> str:
        """Stable identity token for the persistence subsystem.

        For `PersistentView` subclasses this is the registry key that
        ties a view class to its reattachment row across restarts. For
        any view that keys a persistent
        `access_slot(..., persistent=True)` on `self.persistence_key`,
        this is the lookup bucket for that slot.

        It returns the `persistence_key=` passed at construction, else
        the `persistence_key` set in the class body, else `self.id`, a
        fresh UUID generated per instance.

        The UUID fallback is stable within one instance but not across
        reconstruction. Keying a persistent slot on
        `self.persistence_key` with no key given either way
        writes under a new UUID every restart,
        orphaning the previous instance's data on disk. Pass a
        domain-stable value (e.g. `persistence_key=f"counter:{user_id}"`)
        whenever the slot is persistent.
        """
        return self._persistence_key or self.id

    @property
    def user_id(self) -> Optional[int]:
        """The id of the user the view belongs to, or ``None``.

        Assigning a ``Member``, a ``User``, or any object with an integer
        ``.id`` stores that id, as the ``user_id=`` argument does. Any other
        value that is not an ``int`` or ``None`` raises ``TypeError``. A
        participant made owner leaves the participants. On a view already
        sent, the instance limit counts it for the new owner from then on
        and its row in the store records the new owner. The view keeps the
        session it was opened with, and a persistent panel restored after a
        restart keeps the owner it was registered with.
        """
        return self.__dict__.get("_cascadeui_user_id")

    @user_id.setter
    def user_id(self, value) -> None:
        value = _coerce_user_id(value, "user_id")
        participants = self.__dict__.get("_cascadeui_participants")
        if participants and value in participants:
            # The owner is never a participant, or participant_limit would
            # count them twice. The re-file below drops their participant key.
            participants.discard(value)
        self.__dict__["_cascadeui_user_id"] = value
        self._rederive_session()
        self._identity_changed("user_id")

    @property
    def guild_id(self) -> Optional[int]:
        """The id of the guild the view belongs to, or ``None``.

        Takes a ``Guild`` or an id on assignment, as ``user_id`` takes a
        member, and a sent view is counted and recorded for the new guild
        from then on. On a view not yet sent, participants already registered
        are counted for the new guild.
        """
        return self.__dict__.get("_cascadeui_guild_id")

    @guild_id.setter
    def guild_id(self, value) -> None:
        self.__dict__["_cascadeui_guild_id"] = coerce_snowflake_id(value)
        self._rederive_session()
        self._identity_changed("guild_id")

    def _keep_for_rebuild(self, name: str, given: Any, kept: Any) -> None:
        """Keep ``kept`` in place of a one-shot iterable passed as ``name``.

        The kwargs snapshot holds what was passed, and a rebuild from it (a
        ``pop()`` back to the view) reads that again; a generator is spent
        once read, so the rebuilt view would have none of it.
        """
        if (
            given is not None
            and self._init_kwargs.get(name) is given
            and not isinstance(given, (list, tuple, Mapping))
        ):
            self._init_kwargs[name] = kept

    def _identity_changed(self, name: str) -> None:
        """Carry a new owner or guild to what was recorded from the old one.

        The setters run from ``__init__`` before the view has an id, which
        changes nothing here. A view not yet sent has its participants filed
        again; a sent view also moves its own limit key and records the value
        in its row. A view torn down has nothing left to carry, and only the
        registered object is carried: a copy shares its id.
        """
        store = getattr(self, "state_store", None)
        view_id = self.__dict__.get("id")
        if store is None or view_id is None:
            return
        registered = store._active_views.get(view_id) is self
        if not registered and self._torn_down():
            return
        store._reindex_instance(self)
        if not registered:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self.task_manager.create_task(self.id, self._record_identity(name))

    async def _record_identity(self, name: str) -> None:
        """Write a reassigned id into the view's row in the store.

        The row goes with the view, so a write cut off by a close or a
        navigation leaves nothing behind that outlives it.
        """
        value = getattr(self, name)
        await self.dispatch("VIEW_UPDATED", ActionCreators.view_updated(self.id, **{name: value}))

    @property
    def _message(self):
        """The message the view is on, or ``None``.

        Written through this setter so the store's index of views by message
        follows every write (see ``StateStore._refile_shown``).
        """
        return self.__dict__.get("_message")

    @_message.setter
    def _message(self, value) -> None:
        self.__dict__["_message"] = value
        store = getattr(self, "state_store", None)
        if store is not None:
            store._refile_shown(self)

    def __copy__(self):
        """A shallow copy whose screen record is its own, so its edits leave the original's alone."""
        twin = type(self).__new__(type(self))
        twin.__dict__.update(self.__dict__)
        twin.__dict__["_screen"] = copy.copy(self._screen)
        return twin

    @property
    def message(self):
        """Get the message associated with this view."""
        return self._message

    @message.setter
    def message(self, value):
        """Set the message associated with this view.

        A different message has never shown this view's tree, so the next
        refresh sends it; a fetched copy of the same message keeps what the
        view knows it shows.
        """
        previous = self._message
        if value is not None and getattr(previous, "id", None) != getattr(value, "id", None):
            self._screen.stale("bound to another message")
        self._message = value
        if value is not None:
            self._message_deleted = False

        # Update state with new message info
        if value:
            payload = ActionCreators.view_updated(
                view_id=self.id,
                message_id=str(value.id),
                channel_id=str(value.channel.id) if value.channel else None,
            )
            self.task_manager.create_task(self.id, self.dispatch("VIEW_UPDATED", payload))

    def get_theme(self):
        """Get the theme for this view, falling back to the global default.

        Returns a Theme instance. If no per-view theme is set and no global
        default exists, returns a bare Theme with standard defaults.
        """
        if self.theme is not None:
            return self.theme
        return _default_or_fallback_theme()

    @classmethod
    def _theme_before_init(cls, theme: Any = None):
        """The theme a view of this class built with ``theme=`` will render with.

        Read before the view exists (``from_data`` formats its pages first),
        so ``None`` when the class overrides ``get_theme()``, which may read
        what the view holds.
        """
        if cls.get_theme is not _StatefulMixin.get_theme:
            return None
        return theme or getattr(cls, "theme", None) or _default_or_fallback_theme()

    def _render_theme(self):
        """The theme a render runs inside: ``get_theme()`` once the view is constructed.

        A ``get_theme()`` override may read what a subclass sets after
        ``super().__init__()``, so a render the constructor runs takes
        ``_theme_before_init()`` instead, ``None`` for such a class. A
        ``card()`` drawn then takes the theme's accent at the send.
        """
        if self.__dict__.get("_constructing"):
            return type(self)._theme_before_init(self.theme)
        return self.get_theme()

    def _theme_key(self):
        """What the theme this view renders with now looks like, or None.

        ``get_theme`` is a render hook and takes no state argument, so a
        dynamic override reads the live store. That holds here because the
        store evaluates selectors against ``self.state`` itself, making the
        live read and the selector's argument the same object. A raising
        override degrades to None rather than poisoning the comparison.

        The name and the styles, not the ``Theme``: ``get_theme`` falls back
        to a bare ``Theme("fallback")`` built on each call, and the class
        defines no ``__eq__``, so comparing objects reports a change on every
        dispatch for any view without a registered theme. The name alone
        could not tell two themes that share one apart.
        """
        try:
            theme = self.get_theme()
        except Exception:
            return None
        styles = getattr(theme, "styles", None)
        return (
            getattr(theme, "name", None),
            tuple(styles.items()) if isinstance(styles, dict) else None,
        )

    def create_task(self, coro, *, key=None):
        """Create a task owned by this view.

        The task is cancelled when the view exits, times out, or hands its
        message to a ``push()`` or ``pop()`` destination. An ``exit()`` or
        ``on_timeout()`` called from the task itself finishes first, and the
        task is cancelled once the call returns; one that navigates the view
        away carries on as the destination's.

        With ``key``, the view keeps one task under it: a task started under
        a key cancels the one before if it is still running, so work started
        from ``on_load()``, which runs again on every ``reload()``, ``load()``,
        and Continue, does not pile up. A task that starts its own successor
        under its key is not cancelled.

        The task runs outside any render, as a click callback does, even when
        ``on_load()`` or ``build_ui()`` starts it: ``get_current_theme()``
        returns ``None`` there, and a composite it makes starts as built.
        Started from a click callback, it does not carry the click, so its
        refreshes keep the view's ``refresh_cooldown_ms``.

        A keyed task that closes its view and then starts its successor under
        its own key has that successor cancelled before it starts, as the
        teardown cancelled the view's other tasks: a timer that closes its view
        stops there. Any other task started after a close runs, such as work
        an ``on_timeout()`` or ``exit()`` override starts after ``super()``. A
        task carried to a destination starts its successor on
        ``current_view``.
        """
        task = self.task_manager.create_task(self.id, coro)
        if key is None:
            return task
        keyed = self.__dict__.setdefault("_keyed_tasks", {})
        before = keyed.get(key)
        if before is asyncio.current_task() and self._torn_down():
            task.cancel()
            return task
        if before is not None and not before.done() and before is not asyncio.current_task():
            before.cancel()
        self._keep_keyed(key, task)
        return task

    def _keep_keyed(self, key, task: asyncio.Task) -> None:
        """Record ``task`` under ``key``, dropping the record when it ends."""
        keyed = self.__dict__.setdefault("_keyed_tasks", {})
        keyed[key] = task

        def _forget(done: asyncio.Task) -> None:
            if keyed.get(key) is done:
                del keyed[key]

        task.add_done_callback(_forget)

    def _carry_keyed_task(self, new_view) -> None:
        """Move the running task's key to ``new_view``, the view it now belongs to.

        So ``new_view.cancel_task(key)`` reaches it, and a task ``new_view``
        starts under the key later replaces it rather than running beside it.
        When ``new_view`` already holds a task under the key (its ``on_load()``
        started one), the record stays here, where ``cancel_task(key)`` still
        reaches it.
        """
        keyed = self.__dict__.get("_keyed_tasks")
        current = asyncio.current_task()
        if not keyed or current is None:
            return
        for key, task in list(keyed.items()):
            if task is current and key not in new_view.__dict__.get("_keyed_tasks", {}):
                del keyed[key]
                new_view._keep_keyed(key, task)

    def cancel_task(self, key) -> bool:
        """Cancel the task started under ``key`` without starting another.

        For a timer that is re-armed only sometimes: ``create_task(..., key=)``
        when it should run, ``cancel_task(key)`` when it should not. Returns
        ``True`` when it cancelled a task under ``key``, and ``False`` when
        there is none, it has finished, or the call comes from that task
        itself, which releases the key and runs on, as ``create_task`` lets it.
        """
        task = self.__dict__.get("_keyed_tasks", {}).pop(key, None)
        if task is None or task.done() or task is asyncio.current_task():
            return False
        task.cancel()
        return True

    # // ==================( State )================== // #

    async def dispatch(self, action_type, payload=None):
        """Dispatch an action to the state store."""
        # Named for the undo step, which follows the panel from a view already
        # torn down by a push or pop: dispatch() right after push() returns.
        token = _SOURCE_VIEW.set(self)
        try:
            return await self.state_store.dispatch(action_type, payload, source_id=self.id)
        finally:
            if _destroyed():
                raise
            _SOURCE_VIEW.reset(token)

    def batch(self):
        """Announce this view's dispatches in a block as one action.

        ``StateStore.batch()`` with this view as the acting view: the view
        redraws once, before the ``async with`` block returns, so its edit can
        answer the click it is handling. Other subscribed views redraw on tasks
        of their own.

        Usage:
            async with self.batch():
                await self.dispatch("ACTION_A", payload1)
                await self.dispatch("ACTION_B", payload2)
                await self.update_session(x=1)  # transitively batched
        """
        return self.state_store.batch(source_id=self.id)

    def _hears_nothing(self) -> bool:
        """Whether no action reaches the view, so its ``state_selector()`` is never called."""
        return not (self.subscribed_actions is None or self.subscribed_actions or self.enable_undo)

    def _warn_if_hears_nothing(self) -> None:
        """Warn once per class when a ``state_selector`` can never be called.

        ``subscribed_actions`` filters before the selector runs, and its empty
        default subscribes to no action (the view's own dispatches included),
        so the selector never runs and the view never redraws
        on a state change. Checked when the view is first registered (a send,
        a push or pop to it, a restore) rather than at class definition, since
        ``set_class_attribute()`` can give one instance its filter. An
        ``enable_undo`` view is still notified of an undo of its own history, which
        the selector may be written for, so it is left alone.
        """
        if type(self).state_selector is _StatefulMixin.state_selector:
            return
        if not self._hears_nothing():
            return
        cls = type(self)
        if cls in _HEARS_NOTHING_WARNED:
            return
        _HEARS_NOTHING_WARNED.add(cls)
        logger.warning(
            f"{cls.__name__} defines state_selector() but subscribed_actions is empty, so "
            f"it subscribes to no action, its own dispatches included: the selector is never "
            f"called and the view does not redraw on a state change.\n"
            f"  Fix: name the action types it redraws for "
            f'(subscribed_actions = {{"MY_ACTION"}}), or set None to subscribe to all.'
        )

    def state_selector(self, state):
        """Extract the state slice this view cares about.

        Override this in subclasses to enable selector-based filtering.
        ``on_state_changed()`` runs when the value returned here changed, for
        the view's first action, and for the next one after the message may
        show an older value, as when a redraw failed. This method also runs
        when the view is built and around each draw, so keep it a lookup that
        changes nothing.

        Args:
            state: The full application state dict.

        Returns:
            Any value. The store compares old vs new using equality.
        """
        return None

    @classmethod
    def _declared_subscribed_actions(cls):
        """The ``subscribed_actions`` the class gives its views, and its class.

        Read past the base's own default, which sits ahead of a mixin listed
        after the view class in the MRO, so such a mixin supplies the value.
        """
        for klass in cls.__mro__:
            if klass is not _StatefulMixin and "subscribed_actions" in klass.__dict__:
                return klass.__dict__["subscribed_actions"], klass
        return _StatefulMixin.subscribed_actions, _StatefulMixin

    def _build_selector(self):
        """Build a selector function if the subclass overrides state_selector.

        Returns None if state_selector is not overridden (base implementation),
        which means the subscriber receives all matching notifications.

        The view's theme rides along with whatever the subclass selects. A
        theme is a render input that appears in no view's data, so a selector
        tracking content alone never sees a theme change and paints on with a
        stale accent. A fixed theme yields a constant key and notifies no more
        often than before; a view that sets its own colors rebuilds once and
        stops at the render hash, shipping no edit.
        """
        # Only use a selector if the subclass actually overrides state_selector
        if type(self).state_selector is not _StatefulMixin.state_selector:
            return lambda state: (self.state_selector(state), self._theme_key())
        return None

    async def _register_state(self):
        """Register this view in the state store, once.

        Runs at a send, a push or pop to the view, or a restore.
        """
        if self._registered:
            return
        self._registered = True
        self._warn_if_hears_nothing()

        if self.session_id:
            # Session data written before the session opened: the new session
            # starts with it, and a session the view joins has it merged in.
            held = self.__dict__.pop("_held_shared_data", None)
            joining = self.session_id in self.state_store.state.get("sessions", {})
            payload = ActionCreators.session_created(
                session_id=self.session_id, user_id=self.user_id, guild_id=self.guild_id
            )
            if held and not joining:
                payload["shared_data"] = dict(held)
            await self.state_store.dispatch("SESSION_CREATED", payload)
            if held and joining:
                await self.state_store.dispatch(
                    "SESSION_UPDATED", {"session_id": self.session_id, "shared_data": dict(held)}
                )

        payload = ActionCreators.view_created(
            view_id=self.id,
            view_type=self.__class__.__name__,
            user_id=self.user_id,
            session_id=self.session_id,
            guild_id=self.guild_id,
        )
        await self.state_store.dispatch("VIEW_CREATED", payload)

    async def _update_message_state(self, message):
        """Update state store with message info after sending."""
        if message is None:
            return
        payload = ActionCreators.view_updated(
            view_id=self.id,
            message_id=str(message.id),
            channel_id=self._channel_id_of(message),
        )
        await self.dispatch("VIEW_UPDATED", payload)

    # // ==================( Scoped State )================== // #

    def _resolve_scope_target(self) -> Dict[str, Any]:
        """Return the identifier kwargs for this view's own ``state_scope``.

        The no-overrides case of :meth:`_resolve_scoped_identifiers`,
        which is where the four scope values are actually handled.
        Raises ``ValueError`` when ``state_scope`` is unset or a required
        identifier is missing.
        """
        if self.state_scope is None:
            raise ValueError("Cannot resolve scope target: view has no state_scope set")
        return self._resolve_scoped_identifiers(self.state_scope, {})

    @property
    def _effective_scoped_slot(self) -> str:
        """Resolved bucket name for this view's scoped writes.

        Falls back to the shared ``"scoped"`` bucket when ``scoped_slot``
        is unset. Single source of truth so every scoped read/write on
        the view agrees on the bucket.
        """
        return self.scoped_slot or "scoped"

    @property
    def scoped_state(self) -> Dict[str, Any]:
        """Get the scoped state slice for this view based on its state_scope class var.

        Returns an empty dict if no state_scope is set or identifiers are missing.
        """
        return self._scoped_entry(self.state_store.state)

    def scoped_state_from(self, state: Dict[str, Any]) -> Dict[str, Any]:
        """Read this view's own scoped entry from the ``state`` given.

        What :attr:`scoped_state` reads, for a ``state_selector()``, whose
        argument is the state to read. It follows ``state_scope`` and
        ``scoped_slot``, so a selector keeps watching the entry the view
        writes when either changes::

            def state_selector(self, state):
                return self.scoped_state_from(state).get("count", 0)

        Returns an empty dict if no ``state_scope`` is set or identifiers are
        missing.
        """
        return self._scoped_entry(state)

    def _scoped_entry(self, state: Dict[str, Any]) -> Dict[str, Any]:
        """What :attr:`scoped_state` and :meth:`scoped_state_from` read."""
        if self.state_scope is None:
            return {}
        try:
            identifiers = self._resolve_scope_target()
        except ValueError:
            return {}
        return self.state_store.get_scoped_from(
            state,
            self.state_scope,
            slot_name=self._effective_scoped_slot,
            **identifiers,
        )

    def scoped_state_for(self, scope: str, **overrides: Any) -> Dict[str, Any]:
        """Read a scoped state slice by explicit scope value, ignoring ``state_scope``.

        Lets a view read slices from scopes other than its own ``state_scope``
        class attribute. Identifiers default to the view's ``user_id`` and
        ``guild_id``; pass explicit overrides to target a different user/guild.

        Useful for hub views that aggregate data from ``user``, ``user_guild``,
        and ``global`` slices at the same time.

        Args:
            scope: One of ``"user"``, ``"guild"``, ``"user_guild"``, ``"global"``.
            **overrides: Optional explicit ``user_id`` / ``guild_id`` values.
                When omitted, the view's own identifiers are used.

        Returns:
            The scoped state slice as a dict. Empty dict when required
            identifiers are missing (matches ``scoped_state`` semantics).
        """
        slot = self._effective_scoped_slot
        if scope == "global":
            return self.state_store.get_scoped("global", slot_name=slot)

        uid = overrides.get("user_id", self.user_id)
        gid = overrides.get("guild_id", self.guild_id)

        if scope == "user":
            if uid is None:
                return {}
            return self.state_store.get_scoped("user", slot_name=slot, user_id=uid)
        if scope == "guild":
            if gid is None:
                return {}
            return self.state_store.get_scoped("guild", slot_name=slot, guild_id=gid)
        if scope == "user_guild":
            if uid is None or gid is None:
                return {}
            return self.state_store.get_scoped(
                "user_guild", slot_name=slot, user_id=uid, guild_id=gid
            )
        raise _unknown_scope(scope)

    def user_scoped_state(self, user_id: _ScopeId = None) -> Dict[str, Any]:
        """Read the ``"user"`` scope slice for the given (or own) user id.

        Sugar over ``scoped_state_for("user", ...)`` that reads at the
        call site like plain attribute access. Defaults to the view's
        own ``user_id`` when no argument is passed; returns an empty
        dict when the identifier is missing (matches ``scoped_state``).
        """
        return self.scoped_state_for(
            "user", user_id=user_id if user_id is not None else self.user_id
        )

    def guild_scoped_state(self, guild_id: _ScopeId = None) -> Dict[str, Any]:
        """Read the ``"guild"`` scope slice for the given (or own) guild id."""
        return self.scoped_state_for(
            "guild", guild_id=guild_id if guild_id is not None else self.guild_id
        )

    def user_guild_scoped_state(
        self,
        user_id: _ScopeId = None,
        guild_id: _ScopeId = None,
    ) -> Dict[str, Any]:
        """Read the ``"user_guild"`` composite scope slice."""
        return self.scoped_state_for(
            "user_guild",
            user_id=user_id if user_id is not None else self.user_id,
            guild_id=guild_id if guild_id is not None else self.guild_id,
        )

    def global_scoped_state(self) -> Dict[str, Any]:
        """Read the ``"global"`` scope slice (single shared slot)."""
        return self.scoped_state_for("global")

    @staticmethod
    def _check_scoped_data(owner: str, data: Any) -> None:
        """Refuse ``data`` a scoped write cannot merge, at the call rather than in the reducer."""
        if isinstance(data, Mapping):
            return
        if not callable(data):
            raise TypeError(
                f"{owner} takes a dict of the keys to change, or a function that takes the "
                f"current value and returns that dict, got {type(data).__name__}: "
                f"{data!r}{_called_too_soon(data)}"
            )
        if is_async_callable(data):
            raise TypeError(
                f"{owner} runs its function inside the reducer, which cannot await; "
                f"pass a plain def or a lambda, got {data!r}"
            )
        if can_accept_positional(data, 1) is False:
            raise TypeError(
                f"{owner} calls its function with one argument, the current value; "
                f"{data!r} cannot take it"
            )

    def _resolve_scoped_identifiers(
        self, scope: Optional[str], overrides: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Return identifier kwargs for ``scope``, with overrides winning over self attrs.

        Shared resolver for ``dispatch_scoped`` and ``dispatch_scoped_as``.
        Pulls defaults from ``self.user_id`` / ``self.guild_id`` for the
        scopes that need them, then applies ``overrides`` on top so
        callers can target another user's scope by passing
        ``user_id=...``. Raises ``ValueError`` when a required identifier
        is missing after the merge.
        """
        if scope is None:
            raise ValueError(
                f"{type(self).__name__} cannot dispatch a scoped action: no scope given, and "
                f"the view sets no state_scope.\n"
                f"  Fix: pass scope='user' (or 'guild', 'user_guild', 'global'), or set "
                f"state_scope on the class."
            )
        if not isinstance(scope, str):
            raise TypeError(
                f"scope must be 'user', 'guild', 'user_guild', or 'global', "
                f"got {type(scope).__name__}: {scope!r}"
            )
        if scope == "global":
            return {}
        ids: Dict[str, Any] = {}
        if scope in ("user", "user_guild"):
            ids["user_id"] = overrides.get("user_id", self.user_id)
        if scope in ("guild", "user_guild"):
            ids["guild_id"] = overrides.get("guild_id", self.guild_id)
        if scope not in ("user", "guild", "user_guild"):
            raise _unknown_scope(scope)
        missing = [k for k, v in ids.items() if v is None]
        if missing:
            raise ValueError(
                f"Cannot resolve {scope!r} scope: missing identifiers {missing}. "
                f"Pass them as kwargs or ensure they are set on the view."
            )
        return ids

    async def dispatch_scoped(
        self,
        data: ScopedData,
        *,
        scope: Optional[str] = None,
        **identifiers: Any,
    ) -> Any:
        """Dispatch a ``SCOPED_UPDATE`` action targeting a scoped state slice.

        Args:
            data: Dict of key-value pairs to shallow-merge into the slice, or a
                function that takes a copy of the slice's current value and
                returns that dict. The function runs inside the reducer, so a
                value computed from the current one counts every write before
                it, a click on another panel included.
            scope: Override the view's ``state_scope``. Default falls back
                to ``self.state_scope``.
            **identifiers: Override identifier kwargs (``user_id``,
                ``guild_id``). Defaults to ``self.user_id`` / ``self.guild_id``
                for whichever keys the scope needs. Pass an explicit
                ``user_id=`` to write into another player's scope.

        Raises:
            TypeError: ``data`` is neither a dict nor a plain one-argument
                function, ``scope`` is not a str, or an id is no Discord id.
            ValueError: no scope, an unknown one, or a missing id.
        """
        self._check_scoped_data("dispatch_scoped()", data)
        return await self.dispatch_scoped_as("SCOPED_UPDATE", data, scope=scope, **identifiers)

    async def dispatch_scoped_as(
        self,
        action_type: str,
        data: ScopedData,
        *,
        scope: Optional[str] = None,
        **identifiers: Any,
    ) -> Any:
        """Dispatch a named scoped action with the same payload shape as SCOPED_UPDATE.

        For patterns that need a custom reducer name (for subscriber
        filtering, domain-specific side effects) but still want to write
        into scoped state. Emits the canonical
        ``{"scope", "identifiers", "data"}`` payload shape so custom
        reducers share the same decode code as built-in
        ``SCOPED_UPDATE``.

        Args:
            action_type: Reducer name to dispatch (e.g. ``"SETTINGS_UPDATED"``).
            data: Dict of key-value pairs the reducer should merge, or a
                function of the current value, which ``merge_scoped()`` runs.
            scope: Override the view's ``state_scope``. Default falls
                back to ``self.state_scope``.
            **identifiers: Override identifier kwargs (``user_id``,
                ``guild_id``). See ``dispatch_scoped`` for details.

        Raises:
            TypeError, ValueError: as :meth:`dispatch_scoped` does.
        """
        self._check_scoped_data("dispatch_scoped_as()", data)
        effective_scope = scope if scope is not None else self.state_scope
        effective_ids = self._resolve_scoped_identifiers(effective_scope, identifiers)
        # The key is built now so an id that is no Discord id raises here, not
        # in the reducer, where the store would only log it.
        self.state_store.scope_key(effective_scope, **effective_ids)
        # Built through the creator rather than inline, so the one payload
        # shape every scoped reducer decodes has a single author.
        payload = ActionCreators.scoped_update(
            effective_scope,
            effective_ids,
            data,
            slot_name=self._effective_scoped_slot,
        )
        return await self.dispatch(action_type, payload)

    # // ==================( Client )================== // #

    @property
    def bot(self) -> Optional[discord.Client]:
        """The ``discord.Client`` this view was given, or ``None``.

        Set by assigning it, by a leaderboard's ``bot=``, and on a persistent
        view by the library at every send that resolves a client and at every
        restore, before ``on_bind()``.
        A plain view is given none by sending it: the bot handling a click is
        ``interaction.client``. Assigning anything but a ``discord.Client`` or
        ``None`` raises ``TypeError``, since the library acts through it. The
        value is stored in ``_bot``, which the library reads without the check,
        so keep nothing but the bot under that name.
        """
        return getattr(self, "_bot", None)

    @bot.setter
    def bot(self, bot: Optional[discord.Client]) -> None:
        self._bot = self._checked_bot(bot)

    @staticmethod
    def _checked_bot(bot: Optional[discord.Client]) -> Optional[discord.Client]:
        if bot is not None and not isinstance(bot, discord.Client):
            raise TypeError(f"bot must be a discord.Client (or subclass), got {type(bot).__name__}")
        return bot

    def _client(self):
        """The client this view was sent through, or ``None``.

        The one routing its clicks when discord.py stores the view; a view it
        never stores (nothing clickable, sent as a followup or to a channel)
        answers by the interaction, context, or restore that sent it, or by
        the client its message was fetched through, and a view a push is still
        bringing in answers for the view it replaces.
        """
        store = self._view_store()
        if store is not None:
            return store._state._get_client()
        context = self.context
        for client in (
            getattr(self.interaction, "client", None),
            getattr(context, "bot", None),
            getattr(getattr(context, "_state", None), "_get_client", lambda: None)(),
            getattr(self, "_bot", None),
            getattr(getattr(self._message, "_state", None), "_get_client", lambda: None)(),
        ):
            if isinstance(client, discord.Client):
                return client
        source = getattr(self, "_arriving_from", None)
        return source._client() if source is not None else None

    def _given_client(self):
        """The client the view was given, else the one it was sent through.

        The interaction's client, a command context's bot, and the bot stored
        on the view (``_bot``: a bound or restored persistent view's, or a
        leaderboard's ``bot=``) come first; a view sent through a channel may
        have none of them, and :meth:`_client` then finds its client through
        the channel.
        """
        return (
            getattr(self.interaction, "client", None)
            or getattr(self.context, "bot", None)
            or getattr(self, "_bot", None)
            or self._client()
        )

    def _client_closed(self) -> bool:
        """Whether the client this view was sent through has closed.

        A request through a closed discord.py client raises ``RuntimeError``
        ("Session is closed"), which is part of the shutdown, not a failure.
        """
        client = self._client()
        return client is not None and client.is_closed() is True

    def _closed_session(self, error: BaseException) -> bool:
        """Whether ``error`` is a request refused because this view's bot has closed.

        aiohttp refuses a request on a closed session with a ``RuntimeError``
        raised in its own code, so one raised by a hook (``nav_rebuild``,
        ``on_state_changed``) while the bot closes is still reported as an error.
        """
        return _refused_by_closed_session(error) and self._client_closed()

    def _view_store(self):
        """The discord.py view store routing this view's clicks, or ``None``.

        Read off the cancel callback discord.py installs when it registers the
        view; a view it never registered has none.
        """
        return _store_of(self)

    def _reregister_dispatch(self) -> None:
        """Re-add this view's items to the discord.py view store routing its clicks.

        The store keys a message's items by custom_id, and a view stopping on
        the same message removes every key it registered, the ones this view
        reuses included, which leaves those buttons unanswered. The store is
        the one discord.py registered this view through, read off the
        callback it installed; a view it never registered has none, and
        nothing is done.
        """
        store = self._view_store()
        if store is None or self.is_finished():
            return
        store.add_view(self, self._cache_key)

    def _redrive_dynamic_items(self) -> None:
        """Repair discord.py's dynamic-item registry.

        Re-drives the full registry with the bot (the same recovery
        ``PersistenceManager.reattach()`` already performs on every pass),
        harmless and idempotent for a view that carries no dynamic item.
        Two distinct discord.py mechanisms wipe the registry, and this
        method is called from a seam covering each: :meth:`stop` and
        :meth:`_dispatch_timeout` repair the teardown-time wipe
        (``ViewStore.remove_view``, keyed on the stopping view's own
        pattern set). ``refresh()``'s three successful-edit returns and
        navigation's destination edit repair a SEPARATE, steady-state wipe:
        every live-view edit re-runs ``ViewStore.add_view``, which diffs
        the view's previous component snapshot against its new one and
        pops any dynamic-item pattern no longer present. This is reachable
        whenever a live view's tree stops carrying a
        ``DynamicPersistentButton`` class it used to; the ephemeral
        refresh-handoff timer swapping a view down to a single "Continue
        Session" button is the concrete case. Both mechanisms corrupt the
        same shared dict, and a fix for one is not a fix for the other.

        The bot is the view's client (:meth:`_given_client`), else the one
        the persistence manager holds. No-op, at debug, when neither is a
        real ``discord.Client``, matching the no-op ``PersistenceManager``
        already documents on the same shape. Silent here would leave a
        repair the rest of the codebase believes is in place quietly not
        running, and the resulting symptom is indistinguishable from the
        original defect.
        """
        if not _dynamic_button_classes:
            return
        bot = self._given_client() or getattr(
            getattr(self.state_store, "persistence_manager", None), "_bot", None
        )
        # Type-checked, not truthiness-checked: ``context``/``_bot`` are read
        # off whatever the caller supplied, and only a real Client exposes
        # add_dynamic_items with the expected contract.
        if isinstance(bot, discord.Client):
            bot.add_dynamic_items(*_dynamic_button_classes.values())
        else:
            logger.debug(
                f"{type(self).__name__} could not resolve a discord.Client to "
                f"re-drive the dynamic-item registry (the view and the "
                f"persistence manager each named no client, or named something "
                f"that isn't one); a DynamicPersistentButton this view carried "
                f"may stay unrouteable for other messages."
            )

    # // ==================( Liveness )================== // #

    def _torn_down(self) -> bool:
        """Whether teardown has run, as opposed to the view merely stopping.

        ``is_finished()`` reads discord.py's stopped future, which resolves
        *before* ``on_timeout`` is called and again on a bare ``stop()``. The
        view is intact in both cases and its message still editable, so a
        state-driven render is legitimate work. The property these seams need
        is narrower: has the teardown that clears attributes and drops the
        registry entries already run? Every teardown path unsubscribes before
        destroying the view, so the view's own subscription answers that
        directly rather than by proxy. It is read from the set only a view's
        subscription enters, since code can subscribe under a closed view's id.
        """
        return self.id not in self.state_store._view_subscriptions

    def _still_registered(self) -> bool:
        """Whether the view is still in the active-view registry or in the state."""
        store = self.state_store
        return self.id in store._active_views or self.id in store.state.get("views", {})

    def _closed(self) -> bool:
        """Whether the view has stopped, or an ``exit()`` on it has begun."""
        return self._closing or self.is_finished()

    def _adopt_running_loop(self) -> None:
        """Give a view built with no event loop running the stop future discord.py reads.

        discord.py creates it in ``__init__`` only on a running loop. Without
        it, discord.py dispatches none of the view's clicks, never times it
        out, and reads it as unfinished after ``stop()``. ``View.wait()``
        creates it the same way, on the loop that awaits.
        """
        if self._BaseView__stopped is None:  # type: ignore[attr-defined]
            self._BaseView__stopped = asyncio.get_running_loop().create_future()

    # // ==================( Hooks )================== // #

    async def _call_hook_safe(self, hook, *args) -> None:
        """Run a user hook whose failure nothing waits for, logging any exception.

        That is ``on_replaced``. ``on_closed()`` is logged by its own caller.
        """
        await call_hook_safe(hook, *args, owner=type(self).__name__, log=logger)
