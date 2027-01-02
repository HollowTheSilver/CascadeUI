# // ========================================( Modules )======================================== // #


import asyncio
import logging
from typing import Optional

import aiohttp
import discord

from ..components.base import StatefulButton
from ..state.actions import ActionCreators
from ..utils.errors import _explain
from ..utils.guards import _UNSET
from ..utils.hooks import _read_signature, await_maybe
from ..utils.identity import _holds
from ..utils.responses import (
    DISCORD_CALL_ERRORS,
    _original_is_clicked,
    _refused_as_malformed,
    _rewind_files,
    describe_discord_error,
)
from ..utils.tasks import _destroyed, _in_teardown_scope, _is_own_task
from ._common import (
    _ACTING_INTERACTION_TYPES,
    _MESSAGE_FREEZE,
    _NO_OWNER,
    _class_path,
    _view_class_registry,
)
from ._screen import _ScreenStatus

logger = logging.getLogger(__name__)

# Deduped per (source class, destination class) pair: the mismatch is a
# property of the stack shape, so one warning per edge is enough however
# many times a user walks it.
_exit_policy_mismatch_warned: set = set()

# Classes already warned that their tree has no room for the auto Back button.
_back_without_room_warned: set = set()

# The reload-turn label a navigation holds on its destination; _loading.py
# reads it to give a reload from a rebuild hook its own fix text.
_NAVIGATION_TURN = "push() or pop()"

# How a push or pop's edit ended. "unknown" is an edit that timed out or was
# cancelled after its request left, which Discord may or may not have applied.
_NAV_LANDED = "landed"
_NAV_FAILED = "failed"
_NAV_UNKNOWN = "unknown"

# A wait on a push or pop in flight that lasts this long is logged.
_NAVIGATION_WAIT_WARN_SECONDS = 30.0


def _stack_seqs(stack) -> tuple:
    """The commit stamps of an undo or redo stack's entries, in stack order."""
    return tuple(entry.get("seq", -1) for entry in stack or ())


def _rebuild_with_build_ui(view):
    """A V1 destination's default rebuild: its ``build_ui()``, as the state render calls it."""
    return view.build_ui()


# The keywords a navigation passes a destination class beside the caller's own.
_LIBRARY_KEYWORDS = ("interaction", "state_store", "session_id", "user_id", "guild_id")


def _refuse_narrow_init(view_class: type, method: str) -> None:
    """Refuse a screen class whose ``__init__`` cannot take a navigation's keywords.

    Checked before anything is dispatched. Python's own error names only the
    first keyword it could not bind, ``interaction``, and neither the
    navigation nor the fix. An ``__init__`` whose signature cannot be read is
    left to Python.
    """
    try:
        params = _read_signature(view_class.__init__).parameters.values()
    except (TypeError, ValueError):
        return
    if any(p.kind is p.VAR_KEYWORD for p in params):
        return
    named = {p.name for p in params if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)}
    missing = [name for name in _LIBRARY_KEYWORDS if name not in named]
    if missing:
        raise TypeError(
            f"{view_class.__name__}.__init__ cannot take the keywords {method} builds it with: "
            f"{', '.join(missing)}. A screen reached by push(), pop(), or replace() is built "
            f"with the library's own keywords beside yours."
            f"\n  Fix: def __init__(self, ..., **kwargs), and pass them on with "
            f"super().__init__(**kwargs)."
        )


def _refuse_no_screen(screen, method: str) -> None:
    """Refuse a destination that is neither a CascadeUI view nor a class of one."""
    if issubclass(screen if isinstance(screen, type) else type(screen), _NavigationMixin):
        return
    given = screen.__name__ if isinstance(screen, type) else type(screen).__name__
    raise TypeError(
        f"{method} takes a CascadeUI view class or instance, got {given}."
        f"\n  Fix: pass a StatefulLayoutView or StatefulView, or a pattern built on one."
    )


# Classes already warned, on Python 3.10, that a pop's rebuild of them failed.
_pop_rebuild_warned: set = set()


def _explain_pop_rebuild(view_cls: type, error: Exception) -> None:
    """Add a note on how ``pop()`` rebuilds to an error raised while it rebuilt ``view_cls``.

    The error is the caller's or the library's, raised before the edit. On
    Python 3.10 the text is logged once per class.
    """
    class_name = view_cls.__name__
    text = (
        f"This was raised while pop() rebuilt {class_name}. pop() does not keep the "
        f"old {class_name}: it constructs a new one with the same keywords, then runs "
        f"its on_return() and on_load(). If the error reads something the old one "
        f"gained after construction, build it in on_load(), or save what the user "
        f"picked with get_nav_state()."
    )
    _explain(error, text, warned=_pop_rebuild_warned, key=_class_path(view_cls), log=logger)


async def _step_history(view, method: str, stack: str, action: str) -> None:
    """Take one step back (``undo``) or forward (``redo``) on the view's history."""
    view._require_undo_middleware(method)
    handed = view._successor is not None
    # A batch still collecting this view's steps adds its step at its exit.
    await view.state_store._wait_for_undo_batches(view.id)
    if not handed and view._successor is not None:
        # The panel moved on during the wait, taking the history with it.
        return await getattr(view._last_successor(), method)()
    # Nothing to step through: no action is dispatched.
    if not view.state_store.state.get("views", {}).get(view.id, {}).get(stack):
        return
    await view.dispatch(action, {"view_id": view.id, "session_id": view.session_id})


# // ========================================( Mixin )======================================== // #


class _NavigationMixin:
    """Navigation machinery for stateful views.

    Houses the push/pop/replace engine, the back button helpers, the state a
    view keeps across a pop, and undo/redo with what it carries. Every
    entry point routes through ``_navigate_to`` so cleanup and kwarg
    forwarding stay consistent.

    Not a public class. ``_StatefulMixin`` inherits from this so the
    public ``StatefulView`` / ``StatefulLayoutView`` hierarchy is
    unchanged.
    """

    # // ==================( Navigation Stack )================== // #

    @property
    def nav_depth(self) -> int:
        """Number of views beneath this one on the navigation stack.

        Zero on a view opened directly, one on the first push, and so on.
        Read it to decide whether a Back button belongs on the screen at
        all: the library disables one that has nowhere to go, but a screen
        reachable both by a push and by its own command usually wants it
        absent on the root entry rather than present and greyed. On a V1
        view::

            if self.nav_depth:
                self.add_item(self.make_back_button())

        A V2 view's ``make_nav_row(back=None)`` makes the same check itself.

        A view that builds its nav row in more than one branch reads this
        in each of them, rather than tracking a separate root flag its
        constructor has to be told about.

        Safe to read inside ``on_load``: ``_navigate_to`` assigns the stack
        before it runs the destination's load hook, so the count is already
        correct by the time the tree is composed.
        """
        return len(self._nav_stack)

    async def _navigate_to(
        self,
        view_or_class,
        interaction=None,
        *,
        action_type,
        action_payload,
        defer_teardown=False,
        **kwargs,
    ):
        """Internal: clean up current view, dispatch navigation action, set up next view.

        All navigation methods (push, replace, pop) share this path so cleanup
        and kwarg forwarding stay consistent in one place.

        The first positional argument can be either a view class or a
        pre-constructed view instance. A class path constructs the view
        internally via ``view_class(**kwargs)``. An instance path uses
        the instance directly and rejects extra kwargs -- the instance
        is already built. Both paths run ``_register_view`` and
        ``_register_state`` here because ``__init__`` wires the
        subscriber and stores identity but does not dispatch
        SESSION_CREATED / VIEW_CREATED; only this method and
        ``_send_pipeline`` do.

        The whole sequence runs in one batch, so the navigation action and
        the destination's registration (and, for ``replace()``, the source's
        exit) notify once.
        The batch's source is the destination, which takes the inline
        notification: a push or pop destination records that render and
        plays it once it owns the message, and the source, still subscribed,
        records what it would have rendered.
        """
        is_instance = not isinstance(view_or_class, type)
        if is_instance:
            if kwargs:
                method = "push()" if action_type == "NAVIGATION_PUSH" else "replace()"
                raise TypeError(
                    f"{method} was given a {type(view_or_class).__name__} instance and the "
                    f"keywords {', '.join(sorted(kwargs))}, which only a constructor takes.\n"
                    f"  Fix: pass the class with those keywords, or build the instance "
                    f"with them."
                )
            new_view = view_or_class
            view_class = type(new_view)
            if new_view._used_before():
                # The navigation would take it off its own message, or bring
                # a closed view back: a cached instance pushed a second time
                # would tear the panel down onto a view that answers nothing.
                method = {"NAVIGATION_PUSH": "push()", "NAVIGATION_REPLACE": "replace()"}.get(
                    action_type, "The navigation"
                )
                raise RuntimeError(
                    f"{method} was given a {view_class.__name__} instance that has "
                    f"already been sent, pushed, or closed. A view instance goes on one "
                    f"message once.\n  Fix: construct a new instance, or pass the class."
                )
            new_view._adopt_running_loop()
        else:
            view_class = view_or_class
            new_view = None  # constructed inside the batch below
            _refuse_narrow_init(
                view_class,
                {"NAVIGATION_PUSH": "push()", "NAVIGATION_POP": "pop()"}.get(
                    action_type, "replace()"
                ),
            )

        current_interaction = interaction or self.interaction

        # Version enforcement for push/pop -- these edit the same message, so
        # crossing V1/V2 boundaries is forbidden (IS_COMPONENTS_V2 is one-way)
        if action_type in ("NAVIGATION_PUSH", "NAVIGATION_POP"):
            from discord.ui import LayoutView as _LayoutView

            self_is_v2 = isinstance(self, _LayoutView)
            target_is_v2 = issubclass(view_class, _LayoutView)
            if self_is_v2 != target_is_v2:
                source_ver = "V2 (LayoutView)" if self_is_v2 else "V1 (View)"
                target_ver = "V2 (LayoutView)" if target_is_v2 else "V1 (View)"
                raise TypeError(
                    f"Cannot push/pop between {source_ver} {self.__class__.__name__} "
                    f"and {target_ver} {view_class.__name__}. Navigation chains must "
                    f"use the same view version because the IS_COMPONENTS_V2 flag is "
                    f"one-way per message. Use replace() for cross-version transitions."
                )

        if is_instance and defer_teardown:
            # Muted before it is carried the message: it is already
            # subscribed, and owns nothing until the navigation lands. Marked
            # after the checks above, so a refused push leaves the caller's
            # instance as it was.
            new_view._arriving_from = self
            self._navigation_destination = new_view

        # replace() closes the source only once the destination is registered,
        # so it refuses clicks and navigation from here: a push landing during
        # a registration that awaits would leave two views live.
        was_closing = self._closing
        if not defer_teardown:
            self._closing = True
        # An owner or guild passed by the caller is the destination's own, as an
        # argument or given to an instance when it was built.
        if is_instance:
            copies_user = not view_or_class._explicit_user_id
            copies_guild = not view_or_class._explicit_guild_id
        else:
            copies_user = "user_id" not in kwargs
            copies_guild = "guild_id" not in kwargs

        # Reducers still run inline in the batch, so the destination registers
        # before the source is destroyed. An abort would leave replace()'s
        # half-registered destination in both registries, so replace() discards
        # it inside the batch; push() and pop() settle in _navigate_in_place.
        async with self.state_store.batch() as batch:
            try:
                await self.state_store.dispatch(action_type, action_payload, source_id=self.id)

                if not is_instance:
                    # Pass through state store, session, and scoping context
                    if "state_store" not in kwargs:
                        kwargs["state_store"] = self.state_store
                    if "session_id" not in kwargs:
                        kwargs["session_id"] = self.session_id
                    if copies_user:
                        # A chain with no owner stays without one: the click
                        # does not hand the new screen to whoever made it.
                        kwargs["user_id"] = _NO_OWNER if self.user_id is None else self.user_id
                    if copies_guild:
                        kwargs["guild_id"] = self.guild_id

                    new_view = view_class(interaction=current_interaction, **kwargs)
                    if defer_teardown:
                        new_view._arriving_from = self
                        self._navigation_destination = new_view
                else:
                    # Safe before _register_state: nothing in state names the
                    # instance's own identity yet. Without the source's session,
                    # the source's teardown would delete it (last member) and
                    # its shared_data with it.
                    new_view.session_id = self.session_id
                    if copies_user:
                        new_view.user_id = self.user_id
                    if copies_guild:
                        new_view.guild_id = self.guild_id
                    new_view.state_store = self.state_store

                    # The class path constructs with the acting interaction; the
                    # instance path binds it here, or a later navigation from
                    # this view (the interaction-or-self.interaction fallback)
                    # finds none and edits through the channel.
                    if current_interaction is not None:
                        new_view.interaction = current_interaction

                new_view._ephemeral = self._ephemeral
                # Push and pop reuse one message, so a policy disagreement decides
                # the same message's teardown by depth. replace()'s destination
                # sends a message of its own, so a differing policy there is
                # coherent and not worth a warning.
                if action_type != "NAVIGATION_REPLACE":
                    self._warn_on_exit_policy_mismatch(new_view)

                # Rebind the batch source so BATCH_COMPLETE carries the new
                # view's id -- ``_notify_subscribers`` awards the inline
                # notification slot to the subscriber that actually needs to
                # refresh the reused message.
                batch.source_id = new_view.id

                # Push/pop reuse the same Discord message, so carry both message
                # references forward. Without this, on_state_changed() can't edit
                # the message (self.message would be None on the new view).
                if action_type in ("NAVIGATION_PUSH", "NAVIGATION_POP") and self._message:
                    new_view._message = self._message
                    # And the newest click that can edit it, past the send's token.
                    new_view._handle = self._handle
                    new_view._token_expires = self._token_expires
                    # The files on the message, so the destination uploads only
                    # what it shows and the message lacks.
                    new_view._files_shown = self._files_shown
                    # A persistent panel's registration is owned by the message it
                    # registered under. Carried through non-persistent hops too, so
                    # a panel popped back to still exits as that registration's
                    # owner rather than removing whatever the key points at.
                    registry_message_id = getattr(self, "_registry_message_id", None)
                    if registry_message_id is not None:
                        new_view._registry_message_id = registry_message_id
                    hand_back = (
                        getattr(self, "_superseded_registration", None) or self._carried_hand_back
                    )
                    if hand_back is not None:
                        new_view._carried_hand_back = hand_back
                    # Carried, never recomputed: the webhook token belongs to the
                    # original send. The timer is scheduled by _commit_navigation;
                    # armed here, it would run on a destination the rollback discards.
                    new_view._ephemeral_arm_deadline = self._ephemeral_arm_deadline

                # Forward-transfer the navigation stack.  Push appends an entry
                # for the current view; pop strips the last entry.  Replace
                # starts fresh (one-way transition).
                if action_type == "NAVIGATION_PUSH":
                    entry = {
                        # The class path, not _class_session_key(): pop() resolves
                        # this against _view_class_registry, which is keyed on the
                        # import path, and a session key answers a different
                        # question -- two classes may deliberately share one.
                        "class_name": _class_path(type(self)),
                        "module": self.__class__.__module__,
                        "kwargs": self._init_kwargs if self._init_kwargs else {},
                        # Chosen after construction, so the kwargs cannot carry it.
                        # Never serialized, so live objects are fine here.
                        "view_state": await self._capture_nav_state(),
                        # pop() restores the policy this view had: inheritance
                        # flows down a chain, never back up it.
                        "refresh_handoff_resolved": self._refresh_handoff_resolved,
                        # A render hook given to this instance rather than its
                        # class (a menu's fallback for a destination that
                        # names none), so the reconstruction renders the same.
                        "nav_rebuild": self.__dict__.get("nav_rebuild"),
                        "class_overrides": dict(self._class_overrides),
                        # What this view's send() was given, which a pop shows again.
                        "sent_fields": dict(self._sent_fields),
                    }
                    new_view._nav_stack = list(self._nav_stack) + [entry]
                elif action_type == "NAVIGATION_POP":
                    new_view._nav_stack = list(self._nav_stack[:-1])

                # Propagate session origin so the entire navigation chain is tracked
                # under the root view's class name in the instance index.
                if action_type == "NAVIGATION_REPLACE":
                    # replace() is a one-way transition -- the destination view is independent
                    # and should be tracked under its own class name, not the source's.
                    new_view._instance_root_class = None
                else:
                    origin = self._instance_root_class or type(self)._class_session_key()
                    # The chain is also keyed by the root's scope: a screen with
                    # its own instance_scope would be filed where the root's
                    # limit never looks, letting one user hold two live panels.
                    origin_scope = self._instance_root_scope or self.instance_scope
                    # If the destination IS the root class (e.g. pop() back to root),
                    # clear the origin so it knows it's the root again.
                    if view_class._class_session_key() == origin:
                        new_view._instance_root_class = None
                    else:
                        new_view._instance_root_class = origin
                        new_view._instance_root_scope = origin_scope
                        new_view._instance_root_limit = self._root_instance_limit()

                # A push or pop destination never calls send(), so without this it
                # would be invisible to instance limits.
                self.state_store._register_view(new_view)

                # Propagate participants for push/pop (same users, same message).
                # replace() is a one-way transition -- participants don't carry over.
                # The membership-check guard makes the propagation idempotent for
                # pre-constructed instances that already hold participants.
                carried = None
                if action_type != "NAVIGATION_REPLACE":
                    held = set(new_view._cascadeui_participants)
                    self._carry_participants_to(new_view)
                    carried = new_view._cascadeui_participants - held
                # What changes on this view from here until the hand-over follows
                # the destination: the commit for push and pop, the exit below for
                # replace().
                copied = self._identity_copy(
                    user_id=copies_user, guild_id=copies_guild, carried=carried
                )
                if defer_teardown:
                    new_view._identity_copied = copied

                # Before the source is destroyed, so the session always keeps a
                # member and is not deleted mid-transition.
                await new_view._register_state()

                # Push/pop targets inherit the parent's message without routing
                # through _send_pipeline, so _update_message_state must fire
                # here for the new view's state row to carry message_id and
                # channel_id (otherwise the inspector shows None / None).
                if action_type in ("NAVIGATION_PUSH", "NAVIGATION_POP") and new_view._message:
                    await new_view._update_message_state(new_view._message)

                # The undo timeline stays continuous across push and pop.
                if action_type in ("NAVIGATION_PUSH", "NAVIGATION_POP"):
                    await self._carry_undo_stacks_to(new_view)

                # replace() closes the source through exit() once the destination
                # is registered; push() and pop() settle it in _navigate_in_place.
                if not defer_teardown:
                    self._carry_identity_changes_to(new_view, copied)
                    self._close_reason = "replaced"
                    await self.exit()
            except GeneratorExit:
                raise
            except BaseException:
                # A cancel leaves the destination half-registered as a raise does.
                # Inside the batch, since an abort still flushes the inline
                # notification this batch awards the destination: unsubscribed
                # first, it renders nothing for a navigation that failed.
                if not defer_teardown:
                    if new_view is not None:
                        self._discard_destination(new_view)
                        await self._destroy_settled(new_view, discarded=True)
                    self._closing = was_closing
                    if not was_closing:
                        self._replay_if_owed()
                raise

        if not defer_teardown:
            # A task this view owns that replaced it carries on as the
            # destination's, so the view it built can still be sent from it.
            self.task_manager._transfer(asyncio.current_task(), self.id, new_view.id)
            self._carry_keyed_task(new_view)
        return new_view

    async def push(self, view_or_class, interaction=None, *, rebuild=None, **kwargs):
        """Push a new view onto the navigation stack.

        The current view's class is saved so pop() can reconstruct it later.
        Use this for drill-down UIs where the user needs a "back" path.

        ``view_or_class`` accepts either a view class (constructed
        internally with ``**kwargs``) or a pre-constructed view instance
        (used directly; ``**kwargs`` must be empty). The instance form
        unblocks views built by async classmethods like
        ``PaginatedLayoutView.from_data`` and ``from_cursor``, where
        the construction step happens before the navigation call.

        Returns the new view. One that could not be shown comes back closed and
        this view keeps the message: the edit failed, or only the person behind
        ``interaction`` could use the new view and they lack its
        ``required_permissions``, which they are told.

        Args:
            view_or_class: A StatefulView subclass to construct, or a
                pre-constructed instance to use directly.
            interaction: Discord interaction for the new view.
            rebuild: Optional pre-edit hook ``callable(view)`` for views
                that need post-construction setup (a V2 view's tree, or
                a V1 view's ``embed`` / ``content`` dict for the edit). A
                V2 view still empty afterwards is drawn from its
                ``build_ui()``.
                Accepts sync or async callables. When the callable
                returns a dict, its contents flow into
                ``edit_original_response`` as extra kwargs (e.g.
                ``{"embed": view.build_embed()}``). The Discord message
                is edited with the new view regardless of whether
                ``rebuild`` is supplied.
            **kwargs: Additional kwargs passed to the new view constructor.
                Must be empty when ``view_or_class`` is an instance.

        Raises:
            RuntimeError: This view already navigated away with ``push()``
                or ``pop()`` (its message belongs to the view that call
                returned, so navigate from that one), or has closed through
                ``exit()``, a timeout, or ``stop()``, or is closing in an
                ``exit()`` still running. Also raised when called
                from inside a push or pop this view takes part in: from the
                new view's ``on_return()``, ``on_load()``, or a rebuild hook, or from inside this
                view's own ``send()``, which has not finished with its message.
        """
        _refuse_no_screen(view_or_class, "push()")
        await self._wait_to_navigate("push()")
        self._refuse_navigation("push()")

        push_payload = ActionCreators.navigation_push(
            session_id=self.session_id,
            class_name=_class_path(type(self)),
            module=self.__class__.__module__,
            kwargs=self._init_kwargs if self._init_kwargs else None,
        )

        def build():
            return self._navigate_to(
                view_or_class,
                interaction,
                action_type="NAVIGATION_PUSH",
                action_payload=push_payload,
                defer_teardown=True,
                **kwargs,
            )

        async def prepare(new_view):
            new_view._add_auto_back_button()

        return await self._navigate_in_place(
            build, interaction, rebuild, prepare=prepare, inherit_handoff=True
        )

    async def pop(self, interaction=None, *, rebuild=None, result=_UNSET):
        """Pop the current view and return to the previous one on the nav stack.

        Returns the reconstructed previous view, or None if the stack is empty.

        Args:
            interaction: Discord interaction.
            rebuild: Optional pre-edit hook ``callable(view)`` for the
                restored view. Same shape as ``push(rebuild=...)``: a V2
                view's hook changes its tree, a V1 view's returns an
                ``embed`` / ``content`` dict for the edit. The message
                is edited with the restored view regardless of whether
                ``rebuild`` is supplied.
            result: Handed to the restored view's :meth:`on_return` before
                its ``on_load()`` runs. Held for this pop only, never saved
                or kept in the session, so it may be any object, ``None``
                included. Left out, ``on_return()`` is not called.

        Raises:
            RuntimeError: This view already navigated away with ``push()``
                or ``pop()`` (its message belongs to the view that call
                returned, so navigate from that one), or has closed through
                ``exit()``, a timeout, or ``stop()``, or is closing in an
                ``exit()`` still running. Also raised when called
                from inside a push or pop this view takes part in: from the
                new view's ``on_return()``, ``on_load()``, or a rebuild hook, or from inside this
                view's own ``send()``, which has not finished with its message.
        """
        if self._denied:
            # on_missing_permissions() sending the person back: they never left.
            return None
        await self._wait_to_navigate("pop()")
        self._refuse_navigation("pop()")

        if not self._nav_stack:
            return None

        return await self._pop_to(len(self._nav_stack) - 1, interaction, rebuild, result)

    async def _pop_to(self, depth: int, interaction, rebuild, result=_UNSET):
        """Return to the navigation entry at ``depth``, dropping every entry above it.

        ``pop()`` is ``depth = len(self._nav_stack) - 1``. The caller has
        waited out any navigation in flight and checked this view may navigate.
        """
        entry = self._nav_stack[depth]

        class_name = entry.get("class_name")
        view_cls = _view_class_registry.get(class_name)

        if view_cls is None:
            logger.warning(f"Cannot pop: view class '{class_name}' not in registry")
            return None

        # Before the navigation begins, so the refusal carries no rebuild note.
        _refuse_narrow_init(view_cls, "pop()")
        pop_payload = ActionCreators.navigation_pop(self.session_id)
        saved_kwargs = entry.get("kwargs") or {}

        def build():
            return self._navigate_to(
                view_cls,
                interaction,
                action_type="NAVIGATION_POP",
                action_payload=pop_payload,
                defer_teardown=True,
                **saved_kwargs,
            )

        async def prepare(new_view):
            # The navigation trimmed one entry; a return further back trims
            # to the entry it rebuilt.
            new_view._nav_stack = list(self._nav_stack[:depth])
            new_view._apply_class_overrides(entry.get("class_overrides") or {})
            # What the parent selected since it was constructed. Before the
            # edit, so on_load and a rebuild hook read the restored value.
            await new_view._apply_nav_state(entry.get("view_state") or {})
            new_view._sent_fields = dict(entry.get("sent_fields") or {})
            # Reconstruction resets the resolution and a pop never inherits, so
            # without this a derived engagement would be lost to the token cliff.
            new_view._refresh_handoff_resolved = entry.get("refresh_handoff_resolved")
            if entry.get("nav_rebuild") is not None:
                new_view.nav_rebuild = entry["nav_rebuild"]
            # A return to a view that is itself pushed keeps its way back.
            new_view._add_auto_back_button()
            # Read once by _edit_to_destination, which runs on_return() under
            # the destination's reload turn, just before its on_load().
            if result is not _UNSET:
                new_view._returned_with = (result,)

        return await self._navigate_in_place(
            build,
            interaction,
            rebuild,
            prepare=prepare,
            inherit_handoff=False,
            explain=lambda error: _explain_pop_rebuild(view_cls, error),
        )

    async def _navigate_in_place(
        self, build, interaction, rebuild, *, prepare, inherit_handoff, explain=None
    ):
        """Run a push or pop: move this view's message to a new view, or keep it.

        A transaction on the message. While it runs this view is away: live,
        still subscribed, its tasks running, but nothing it does edits the
        message, and what it was asked to render is recorded. The new view
        arrives muted and owns nothing until its edit lands. The navigation
        ends in the ``finally`` below on every path, cancellation included,
        and settles everything other code waits on before it awaits anything:

        - landed: the message, the registration it carries, and the running
          task pass to the new view, and this view is torn down;
        - failed: the new view is discarded, and this view catches up on
          what it recorded;
        - unknown (the edit timed out or was cancelled after its request
          left): as failed, and this view re-renders, since the message may
          show the discarded view.

        ``build`` constructs and registers the new view; ``prepare`` runs on it
        before the edit. ``inherit_handoff`` lets a push destination adopt this
        view's refresh-handoff policy; a pop hands the restored view its own.
        ``explain`` is called with an error raised before any request left
        (the build, ``on_load()``, a rebuild hook, the draw, the pre-flight
        checks), to say how the new view was built.

        An edit Discord refused for its body (code 50035) is raised once the
        rollback has settled, as ``refresh()`` raises it: every route carries
        the same body, and the caller, or ``on_error()`` for a click, is told.
        """
        self._begin_navigation()
        outcome = _NAV_FAILED
        refused = None
        try:
            # An edit this view already started lands before this one, or the
            # older render would arrive last and cover the new view.
            await self._wait_for_own_edits()
            new_view = await build()
            await prepare(new_view)
            outcome = await self._apply_navigation_edit(new_view, interaction, rebuild)
        except GeneratorExit:
            raise
        except BaseException as error:
            if self._nav_edit_started:
                outcome = _NAV_UNKNOWN
            elif explain is not None and isinstance(error, Exception):
                explain(error)
            raise
        finally:
            if _destroyed():
                raise
            new_view = self._navigation_destination
            self._navigation_destination = None
            # Read before the destroy below awaits: a navigation queued behind
            # this one can run meanwhile and record a refusal of its own.
            refused, self._nav_refused = self._nav_refused, None
            denied, self._nav_denied = self._nav_denied, None
            if outcome == _NAV_LANDED:
                self._commit_navigation(new_view, inherit_handoff)
                loser = self
            else:
                self._roll_back_navigation(new_view, reclaim=outcome == _NAV_UNKNOWN)
                loser = new_view
            if loser is not None:
                await self._destroy_settled(loser, discarded=loser is not self)
        if refused is not None:
            raise refused
        if denied is not None:
            # The screen's own words, once this view is back on the message.
            new_view._denied = True
            await new_view._answer_access_refusal(
                "on_missing_permissions",
                "missing_permissions_message",
                new_view.on_missing_permissions,
                (interaction, denied),
            )
        return new_view

    async def _apply_navigation_edit(self, new_view, interaction, rebuild) -> str:
        """Load, rebuild, and edit the message to ``new_view`` under its reload turn.

        A reload or load that another task starts on the destination (an
        avatar backfill its ``on_load`` schedules) waits for the navigation
        to land instead of interleaving with this ``on_load`` or painting
        the destination onto the message before this edit or a rollback.
        """
        async with new_view._reload_turn(_NAVIGATION_TURN):
            return await self._edit_to_destination(new_view, interaction, rebuild)

    @staticmethod
    async def _adopt_clicked_message(new_view, interaction, response_message) -> None:
        """Give a destination with no message the clicked one its edit landed on, and record it.

        Only a source that was never sent carries no message onto the
        destination, so the edit goes to the message the click is on. A
        public message is kept as the click delivered it, which edits through
        the channel with no expiry; an ephemeral one is reached only through
        a token, so the edit's own response is kept, and each later click on
        it renews the token.
        """
        if new_view._message is not None:
            return
        clicked = getattr(interaction, "message", None)
        public = getattr(getattr(clicked, "flags", None), "ephemeral", None) is False
        message = clicked if public else response_message
        if message is None:
            return
        new_view._message = message
        await new_view._update_message_state(message)

    async def _edit_to_destination(self, new_view, interaction, rebuild) -> str:
        """Run the destination's content hooks, then edit the message to the new view.

        A caller's ``rebuild`` runs before the destination's own content
        (``nav_rebuild``, else a V1 view's ``build_ui()`` dict), which can read
        what the hook set up; what the hook's dict names replaces the view's own.

        Called by ``_apply_navigation_edit``. Returns ``_NAV_LANDED`` when the
        destination reached the message, ``_NAV_FAILED`` when no endpoint took
        the edit, and ``_NAV_UNKNOWN`` when an edit stalled after its request
        left. The message edit happens on every push and pop, through the
        interaction when there is one and the channel endpoint otherwise,
        whether or not a ``rebuild`` callback was supplied: the navigation
        contract is that the Discord message reflects the new view.

        The message edited is the one the source is on, carried onto the
        destination, and the interaction's own endpoints edit it only when the
        interaction is a click on that message. The channel endpoint edits it
        instead when the interaction carries another message (the ephemeral
        prompt a ``with_confirmation`` click comes from), carries none (a slash
        command, or a modal opened from one, whose original response may be a
        different message from a view sent as a followup), or there is no
        interaction at all (a push or pop from a background task). A view never
        sent has no message, and nothing is edited.

        Once the interaction is acknowledged, the edit goes through its
        original response only when that is the clicked message: the click
        was answered by updating it, or the response type is still unset
        with no library reply on its way, which means this navigation's own
        stalled edit or the timer's defer answered first (both message
        updates). After a reply, or with one on its way (a callback that
        gathered ``respond()`` with a push), even after a stall of the
        navigation's own, the original response may be the reply, so the
        edit goes through the channel, where the worst case is a rollback
        rather than the destination over the reply. An edit that fails takes
        the channel too.

        ``rebuild`` is an optional pre-edit hook for callers whose
        views need post-construction setup (a V2 view's tree, a V1
        view's ``embed``/``content`` dict); a V2 destination still
        empty after it is drawn from its ``build_ui()``. When
        ``rebuild`` returns a dict,
        its contents flow into the edit as extra kwargs, limited to the
        ones every edit endpoint accepts (``content``, ``embed``,
        ``embeds``, ``attachments``, ``allowed_mentions``).

        The destination tree is built BEFORE the interaction is acked so
        the fast path can edit + ack in one round-trip via
        ``interaction.response.edit_message`` -- the same one-request shape the
        acting-view fast path in ``refresh()`` uses. A slow rebuild lets the
        auto-defer timer ack first
        (``is_done()`` becomes True), routing to the deferred edit path.

        The destination's ``on_load()`` runs first, on every push and pop, so
        a view re-reads its data source whenever it is navigated to and needs
        no ``rebuild`` hook for loading; on a pop, ``on_return()`` runs just
        before it. A ``rebuild`` hook runs after it, for setup other than
        data loading, and then the view's own content (``nav_rebuild``, else
        a V1 view's ``build_ui()``), so that content reads what the hook set up;
        the hook's dict wins for what it names.
        """
        current_interaction = interaction or self.interaction

        returned = new_view.__dict__.pop("_returned_with", None)
        if returned is not None:
            from ..theming.context import theme_context

            with theme_context(new_view._render_theme(), view=new_view):
                await await_maybe(new_view.on_return(returned[0]))
        await new_view._run_on_load()

        # An edit keeps the embed it does not name, so a V1 destination always
        # names its own, or the message keeps the previous screen's.
        own = getattr(new_view, "nav_rebuild", None)
        if own is None and not new_view._is_layout() and getattr(new_view, "build_ui", None):
            own = _rebuild_with_build_ui

        # The caller's hook runs first, since it may set up what the view's own
        # content reads; its dict then wins over the view's for what it names.
        hooked = await await_maybe(rebuild(new_view)) if rebuild is not None else None
        owned = await await_maybe(own(new_view)) if own is not None else None
        edit_kwargs: dict = {}
        for result in (owned, hooked):
            if isinstance(result, dict):
                # This dict reaches whichever of the three edit endpoints
                # the runtime picks, so it is held to the same portable set
                # refresh() enforces.
                new_view._reject_non_portable_edit_kwargs(result)
                # embed and embeds set one field: Discord refuses both in one edit.
                if "embed" in result or "embeds" in result:
                    edit_kwargs.pop("embed", None)
                    edit_kwargs.pop("embeds", None)
                edit_kwargs.update(result)
        # A V1 field neither names shows what the view's send() was given, as a
        # paginator's page turn does, and is cleared otherwise: an edit keeps what
        # it does not name, so the screen left would show through. A view that
        # names no content and was sent with none leaves the message as it is.
        sent = new_view._sent_fields
        if not new_view._is_layout() and (edit_kwargs or sent):
            if "content" not in edit_kwargs:
                edit_kwargs["content"] = sent.get("content")
            if not {"embed", "embeds"} & edit_kwargs.keys():
                edit_kwargs["embeds"] = sent.get("embeds", [])
        # A V2 destination whose __init__ and on_load() left it empty, popped
        # back from its constructor keywords or pushed by class, is drawn as
        # its first send would draw it.
        await new_view._draw_if_empty()

        # After every hook that may set who the screen is for. A pop is let
        # through: refused, it would strand the person on the screen above.
        if interaction is not None and len(new_view._nav_stack) > len(self._nav_stack):
            self._nav_denied = new_view._missing_for_its_only_user(interaction)
            if self._nav_denied is not None:
                return _NAV_FAILED

        # The pre-flight check a send and a refresh run, on the finished tree,
        # after stabilizing ids and resolving theme accents as the send does.
        new_view._stabilize_custom_ids()
        new_view._apply_theme_defaults()
        new_view._sync_back_buttons()
        new_view._check_placement()
        # After on_load() and the rebuild hook, which can change the links the
        # commit carries: a link that would close a cycle rolls back here,
        # where raising at the commit would leave the navigation unsettled.
        self._check_hand_off(new_view)

        # The source's message, carried onto new_view in the navigation batch
        # above, is the edit target; the docstring says which endpoint edits it.
        target_message = new_view._message or self._message
        # Asked once before the first request, so a get_files() that raises
        # or returns something else rolls the navigation back as the
        # placement check does; each edit asks again as it is made.
        if current_interaction is not None and new_view._defines_get_files():
            new_view._files_from_hook()

        # Requests leave from here, so a raise or cancel past this point may
        # follow an edit Discord applied.
        self._nav_edit_started = True

        interaction_msg_id = getattr(getattr(current_interaction, "message", None), "id", None)
        if current_interaction is None and target_message is None:
            return _NAV_LANDED
        if interaction_msg_id is not None:
            foreign = target_message is not None and interaction_msg_id != target_message.id
        else:
            foreign = (
                target_message is not None
                and current_interaction is not None
                and current_interaction.type is not discord.InteractionType.component
            )
        if current_interaction is None or foreign:
            # The deferral keeps the click from failing; refresh() re-checks the
            # message match before its own fast path.
            if current_interaction is not None:
                await self._defer_for_library(current_interaction)
            try:
                result = await new_view.refresh(**edit_kwargs)
            except discord.HTTPException as e:
                if _refused_as_malformed(e):
                    self._nav_refused = e
                    return _NAV_FAILED
                # refresh() absorbs NotFound, 429, and an expired ephemeral's 401.
                # Any other error leaves a reachable message, so the navigation
                # rolls back to the live source rather than strand a dead view.
                logger.warning(
                    f"Navigation edit to the view's own message failed in "
                    f"{type(self).__name__}: status={getattr(e, 'status', '?')} "
                    f"code={getattr(e, 'code', '?')}; rolling back to source."
                )
                return _NAV_FAILED
            return self._refresh_outcome(new_view, result, "Navigation edit")

        # The destination's mention rules ride the two direct edits below.
        # They stay out of edit_kwargs deliberately: the refresh() paths above
        # and below inject their own, and a non-empty kwargs dict there would
        # defeat refresh()'s digest short-circuit on every navigation.
        nav_mentions = new_view._resolve_allowed_mentions(None)
        direct_kwargs = dict(edit_kwargs)
        if nav_mentions is not None:
            direct_kwargs["allowed_mentions"] = nav_mentions
        # A file the hook returned may have gone out with an earlier edit.
        _rewind_files(direct_kwargs)
        target_id = getattr(target_message, "id", None)
        # A stalled one-request edit may have landed all the same, so a
        # failure after it rolls back as unknown and this view redraws.
        stalled = False

        # One request edits and acks, so it is bounded at the ack deadline, not
        # edit_timeout. Gated on type because edit_message does nothing for a
        # slash-command interaction.
        fast_eligible = current_interaction.type in _ACTING_INTERACTION_TYPES
        if fast_eligible and not current_interaction.response.is_done():
            responded = {}

            async def edit_response(**kw):
                responded["response"] = await current_interaction.response.edit_message(
                    view=new_view, **kw
                )

            try:
                shipped = await self._ack_bounded(
                    new_view._edit_and_digest(edit_response, dict(direct_kwargs), target_id)
                )
                new_view._note_edit(
                    _ScreenStatus.LANDED, new_view._render_seq, digest=shipped, message_id=target_id
                )
                resource = getattr(responded.get("response"), "resource", None)
                await self._adopt_clicked_message(
                    new_view,
                    current_interaction,
                    resource if isinstance(resource, discord.InteractionMessage) else None,
                )
                new_view._redrive_dynamic_items()
                return _NAV_LANDED
            except asyncio.TimeoutError:
                stalled = True
                # Ack window blown -- fall through to the deferred path (the
                # auto-defer timer has likely acked by now) to recover the edit
                # via the original-response endpoint.
                logger.warning(
                    f"Navigation fast path stalled in {type(self).__name__}; "
                    f"falling back to the deferred edit."
                )
            except discord.InteractionResponded:
                # An ack landed between the is_done() check and edit_message's own
                # guard. InteractionResponded is not an HTTPException, so it is
                # caught by name; the deferred edit below ships the destination.
                logger.debug(
                    f"Navigation fast path raced an ack in {type(self).__name__}; "
                    f"using the deferred edit."
                )
            except DISCORD_CALL_ERRORS as e:
                # A 429 rolls back to the live source rather than retry against
                # the limit, as does a refused body, which every route carries;
                # other failures fall through to the deferred edit.
                if self._handle_rate_limit(e):
                    return _NAV_FAILED
                if _refused_as_malformed(e):
                    self._nav_refused = e
                    return _NAV_FAILED

        # Deferred path: the interaction is already acked (auto-defer timer, a
        # caller pre-defer, or a fast-path fall-through). The docstring sets
        # out which endpoint the edit goes through.
        # A fast path that ran streamed any file the edit carries.
        _rewind_files(direct_kwargs)
        await self._defer_for_library(current_interaction)
        failed = _NAV_UNKNOWN if stalled else _NAV_FAILED
        sent = {}

        async def edit_original(**kw):
            sent["message"] = await current_interaction.edit_original_response(view=new_view, **kw)

        if _original_is_clicked(current_interaction):
            try:
                shipped = await self._bounded(
                    new_view._edit_and_digest(edit_original, dict(direct_kwargs), target_id)
                )
                new_view._note_edit(
                    _ScreenStatus.LANDED, new_view._render_seq, digest=shipped, message_id=target_id
                )
                # A carried message is the parent's plain Message, which edits
                # through the channel with no expiry; the edit's response is
                # bound to the interaction token, so it is kept only for an
                # ephemeral message the source never had.
                await self._adopt_clicked_message(
                    new_view, current_interaction, sent.get("message")
                )
                new_view._redrive_dynamic_items()
                return _NAV_LANDED
            except DISCORD_CALL_ERRORS as e:
                # edit_timeout or aiohttp's total timeout ran out, and Discord
                # may have applied the edit. aiohttp's connect timeouts are also
                # ClientError: those never left the host and fall through.
                if isinstance(e, asyncio.TimeoutError) and not isinstance(e, aiohttp.ClientError):
                    logger.warning(
                        f"Navigation edit timed out in {type(self).__name__}; "
                        f"rolling back to source."
                    )
                    return _NAV_UNKNOWN
                if _refused_as_malformed(e):
                    self._nav_refused = e
                    return failed

        # Any other failure (an expired token, a rate-limited ack, a dropped
        # connection): edit through the channel via refresh().
        if new_view._message:
            try:
                result = await new_view.refresh(**edit_kwargs)
            except discord.HTTPException as e:
                if _refused_as_malformed(e):
                    self._nav_refused = e
                    return failed
                # refresh() already absorbs NotFound, 429, and an expired
                # ephemeral's 401; remaining HTTP errors mean the channel
                # endpoint also failed on a message still worth retrying.
                logger.warning(
                    f"Navigation channel-endpoint fallback failed in "
                    f"{type(self).__name__}: status={getattr(e, 'status', '?')} "
                    f"code={getattr(e, 'code', '?')}; rolling back to source."
                )
                return failed
            outcome = self._refresh_outcome(new_view, result, "Navigation channel-endpoint edit")
            return failed if outcome == _NAV_FAILED else outcome
        return failed

    def _refresh_outcome(self, new_view, result, where: str) -> str:
        """Read a navigation edit made through ``refresh()`` as an outcome.

        ``refresh()`` absorbs failures a repaint can wait out, and navigation
        cannot: the source is torn down on the strength of this edit. A
        transport failure never reached Discord, a stall may have, and a
        deferral under a rate limit sent nothing. A missing message still
        commits: there is nothing left to show the source on. An ephemeral
        message past its token is still there, showing the source, and no
        endpoint left to this navigation can edit it, so it rolls back.
        """
        if (
            result == "no_message"
            and new_view._message is not None
            and not new_view._message_deleted
        ):
            logger.debug(
                f"{where} could not reach the ephemeral message of {type(self).__name__} "
                f"past its token; rolling back to the source view."
            )
            return _NAV_FAILED
        if result == "dropped":
            if new_view._refresh_degraded:
                logger.warning(
                    f"{where} did not reach Discord in {type(self).__name__}; "
                    f"rolling back to the source view."
                )
                return _NAV_FAILED
            logger.warning(
                f"{where} stalled in {type(self).__name__}; rolling back to the source view."
            )
            return _NAV_UNKNOWN
        if result == "deferred":
            return _NAV_FAILED
        return _NAV_LANDED

    def _begin_navigation(self) -> None:
        """Mark this view away for a push or pop that is starting."""
        self._away_for_navigation = True
        self._missed_while_away = False
        self._nav_edit_started = False
        # The navigation takes a render number of its own, as a send does:
        # renders asked for before it sit below the number, those asked for
        # during it above, and a redraw it leaves owed is numbered at it.
        self._render_seq += 1
        self._nav_began_at = self._render_seq
        self._navigation_task = asyncio.current_task()
        self._navigation_settled.clear()

    def _end_navigation(self) -> None:
        """Lift the away state and release every caller waiting on it."""
        self._away_for_navigation = False
        self._navigation_task = None
        self._navigation_settled.set()

    def _navigation_in_flight(self):
        """The view running a push or pop this view takes part in, or ``None``.

        This view when it is the source, the view it arrives from when it is
        the destination.
        """
        if self._away_for_navigation:
            return self
        return self._arriving_from

    def _used_before(self) -> bool:
        """Whether this instance was already sent, pushed, or closed.

        A view instance goes on one message once: placing a used one again
        (a cached instance handed to ``push()`` or ``replace()``) would take it
        off its own message or bring a closed view back.
        """
        return (
            self._message is not None
            or self._lifecycle_task is not None
            or self._closed()
            or self._torn_down()
            or self._navigation_in_flight() is not None
        )

    async def _wait_out_navigation(self, method: str) -> None:
        """Wait until no push or pop this view takes part in is in flight.

        An ``exit()``, a timeout, a click, a parent's cleanup, or another
        navigation would otherwise act on a message about to change hands, or
        on a destination that may yet be discarded. Every waiter is woken when
        a navigation settles and one of them can start the next, so each
        re-checks before it proceeds. A wait that lasts
        ``_NAVIGATION_WAIT_WARN_SECONDS`` is logged, since one that the
        navigation is itself waiting on never ends.

        Raises:
            RuntimeError: The call comes from inside the navigation it would
                wait for (the new view's ``on_load`` or a rebuild hook), which
                would act on a message the navigation has not handed over.
        """
        source = self._navigation_in_flight()
        if source is None:
            return
        if _is_own_task(source._navigation_task):
            self._raise_inside_navigation(method, source)
        watchdog = asyncio.get_running_loop().call_later(
            _NAVIGATION_WAIT_WARN_SECONDS, self._warn_long_navigation_wait, method
        )
        try:
            while source is not None:
                await source._navigation_settled.wait()
                source = self._navigation_in_flight()
        finally:
            if _destroyed():
                raise
            watchdog.cancel()

    async def _wait_to_navigate(self, method: str) -> None:
        """Wait until no send of this view, or push or pop it takes part in, runs.

        A click reaches a view once its message is posted, while the send is
        still fetching the message back and attaching the view to its
        parent. A push or pop run then would move the message out from
        under the send, which would report a view already torn down as sent.

        Raises:
            RuntimeError: The call comes from inside the send or the
                navigation it would wait for.
        """
        while True:
            await self._wait_out_send(method)
            await self._wait_out_navigation(method)
            if not self._lifecycle_sending:
                return

    async def _wait_out_send(self, method: str) -> None:
        """Wait for a send of this view in another task; raise inside the send itself."""
        if not self._lifecycle_sending:
            return
        if _is_own_task(self._lifecycle_task):
            raise RuntimeError(
                f"{method} on {type(self).__name__} was called inside its own send(): "
                f"from its on_pre_send(), on_load(), seed_initial_state(), or a hook the "
                f"send ran. The send has not finished with the view's message.\n  Fix: "
                f"navigate once send() has returned."
            )
        watchdog = asyncio.get_running_loop().call_later(
            _NAVIGATION_WAIT_WARN_SECONDS, self._warn_long_send_wait, method
        )
        try:
            await self._send_finished()
        finally:
            if _destroyed():
                raise
            watchdog.cancel()

    def _warn_long_send_wait(self, method: str) -> None:
        logger.warning(
            f"{method} on {type(self).__name__} has waited "
            f"{_NAVIGATION_WAIT_WARN_SECONDS:g}s for the view's send() to finish. If "
            f"the send is waiting on this call (a hook it runs awaits a task that "
            f"navigates this view), the wait never ends."
        )

    def _raise_inside_navigation(self, method: str, source) -> None:
        role = "from it" if source is self else "bringing it in"
        raise RuntimeError(
            f"{method} on {type(self).__name__} was called inside the push() or pop() "
            f"{role}, by the new view's on_return(), on_load(), or a rebuild= or "
            f"nav_rebuild hook. "
            f"That navigation has not yet decided which view owns the message.\n  Fix: "
            f"decide before calling push() or pop(), or act on the view it returns "
            f"once it has returned."
        )

    async def _begin_exit(self, method: str) -> None:
        """Start an ``exit()``: wait out a navigation, then mark the view closing.

        A view closing takes no more clicks or navigation while its children
        close. Refused first, before anything is closed, when the exit would
        cascade into an attached view whose push or pop runs in this task
        (the parent's ``exit()`` called from that navigation's new view):
        the cascade would reach it only after this view had begun closing,
        and could not wait on the navigation it is part of.
        """
        await self._deliver_queued_renders(method)
        await self._wait_out_navigation(method)
        # After the waits, so a push that lands meanwhile is caught.
        self._warn_if_handed_over(method)
        self._refuse_cascade_into_own_navigation("A parent's exit()")
        self._closing = True

    def _refuse_cascade_into_own_navigation(self, method: str) -> None:
        """Raise when a cascade from this view would reach a navigation in this task.

        Checked before anything closes, so a refused call leaves every
        attached view as it was.
        """
        pending = list(self._attached_children)
        seen = set()
        while pending:
            view = pending.pop()
            if id(view) in seen:
                continue
            seen.add(id(view))
            source = view._navigation_in_flight()
            if source is not None and _is_own_task(source._navigation_task):
                view._raise_inside_navigation(method, source)
            pending.extend(view._attached_children)
            if view._successor is not None:
                pending.append(view._successor)

    def _warn_long_navigation_wait(self, method: str) -> None:
        logger.warning(
            f"{method} on {type(self).__name__} has waited "
            f"{_NAVIGATION_WAIT_WARN_SECONDS:g}s for a push() or pop() it takes part in "
            f"to finish. If that navigation is waiting on this call (the new view's "
            f"on_return, on_load, or a rebuild hook awaits a task that exits, navigates, or "
            f"clicks this view), the wait never ends."
        )

    async def _wait_for_own_edits(
        self,
        action: str = "A push() or pop() from",
        timeout: Optional[float] = None,
        *,
        until_idle: bool = False,
    ) -> bool:
        """Wait for edits this view started before an edit that must land after them.

        A push or pop edits the message to the new view, and a close freezes
        it; an older edit landing last would cover either. Only the edits in
        flight when the wait begins are waited for: one started later ships
        what the push or close has already decided (an away view's render
        only records, a closed view's ships its controls disabled), and
        waiting for those too never ends while the view keeps editing.
        ``until_idle`` also waits for edits started meanwhile, for a caller
        whose edit nothing later accounts for. Each edit is bounded by
        ``edit_timeout``; a wait with no bound that lasts
        ``_NAVIGATION_WAIT_WARN_SECONDS`` is logged, naming ``action``.
        Returns ``False`` when ``timeout`` seconds pass with an edit still in
        flight.
        """
        pending = set(self._edits_pending)
        if not pending:
            return True
        loop = asyncio.get_running_loop()
        watchdog = loop.call_later(_NAVIGATION_WAIT_WARN_SECONDS, self._warn_long_edit_wait, action)
        give_up = None if timeout is None else loop.time() + timeout
        try:
            while pending:
                remaining = None if give_up is None else give_up - loop.time()
                if remaining is not None and remaining <= 0:
                    return False
                _, pending = await asyncio.wait(pending, timeout=remaining)
                if not pending and until_idle:
                    # Another task can start an edit between the last one
                    # landing and this task running.
                    pending = set(self._edits_pending)
            return True
        finally:
            if _destroyed():
                raise
            watchdog.cancel()

    def _warn_long_edit_wait(self, action: str) -> None:
        logger.warning(
            f"{action} {type(self).__name__} has waited {_NAVIGATION_WAIT_WARN_SECONDS:g}s "
            f"for an edit the view started earlier to reach Discord, and edits the message "
            f"after it; with edit_timeout = None that edit has no bound."
        )

    def _last_successor(self):
        """The view this one's panel passed to, following each hand-off, or this view.

        A hand-off is a ``push()`` or ``pop()``, or a restart in the same
        process that restored the panel.
        """
        view = self
        while view._successor is not None:
            view = view._successor
        return view

    def _warn_if_handed_over(self, method: str) -> None:
        """Log once when a call that would do nothing reaches a view that handed its panel on.

        The panel is another view's now, so a ``refresh()`` or ``exit()`` on
        it changes nothing on screen. Code that keeps a reference to a panel
        otherwise finds its calls stop working, with nothing said, as soon as
        a user clicks into another screen. Silent for a view whose own
        timeout fired while a push was landing, since its ``on_timeout()``
        runs on the view it belonged to, and for an exit library cleanup
        drives, which follows the push to the view that took over.
        """
        if (
            self._successor is None
            or self._warned_handed_over
            or self._timed_out
            or self._library_exits
        ):
            return
        self._warned_handed_over = True
        logger.warning(
            f"{type(self).__name__}.{method} was called on a view that handed its panel "
            f"on (a push() or pop() from it, or a "
            f"restart that restored the panel), so "
            f"it did nothing: the panel now shows {type(self._last_successor()).__name__}. "
            f"Call it on current_view to reach that view."
        )

    @property
    def current_view(self):
        """The view now showing this view's panel.

        This view, or the view it handed the panel to, following each
        hand-off in turn: a ``push()`` or ``pop()``, or a restart in the
        same process that restored the panel. Code
        that keeps a reference to a panel reaches the screen now on it
        through this: the library returns the new view only to the callback
        that ran the hand-off, and the old view's ``exit()`` and navigation
        calls no longer reach the panel.
        """
        return self._last_successor()

    async def _exit_or_successor(self, delete_message=None, *, reason=None) -> bool:
        """Exit this view, or the view it handed its panel to.

        For library cleanup of a view it collected before awaiting: an
        instance-limit replacement, a persistent retire, a parent's cascade,
        the devtools exits. ``exit()`` on a view that navigated away does
        nothing, since a caller still holding it (its own timeout, code right
        after the push) refers to the view that handed its message on. A
        navigation the exit waits out can land, so the view that took over is
        exited in turn. ``delete_message`` may be a callable that picks the
        value for each view exited, and ``reason`` is what its ``on_closed()``
        is told. Returns whether a view exited.
        """
        view = self
        while True:
            view = view._last_successor()
            if view._torn_down():
                return False
            choice = delete_message(view) if callable(delete_message) else delete_message
            # Marks the view, not the context, so tasks the exit spawns and
            # later calls from user code still warn. A count, since two library
            # cleanups can exit the view at once.
            view._library_exits += 1
            if reason is not None:
                view._close_reason = reason
            try:
                await view.exit(delete_message=choice)
            finally:
                if _destroyed():
                    raise
                view._library_exits -= 1
            if view._successor is None:
                return True

    def _refuse_handed_over(self, method: str) -> None:
        """Raise when this view does not hold its panel.

        Either another view took the panel over, or this view is the
        destination a failed push or pop discarded, and the panel is still
        on the view the navigation started from.
        """
        name = type(self).__name__
        if self._discarded:
            raise RuntimeError(
                f"{name}.{method} was called on the view a failed push() or pop() "
                f"returned. The navigation rolled back, so the panel is still on the "
                f"view it started from.\n  Fix: navigate from that view."
            )
        if self._successor is None:
            return
        if self._timed_out:
            # The on_timeout() of a view whose timer fired while a push was
            # landing: the panel is live on the new view, whose own timer runs.
            fix = (
                f"the panel is live on {type(self._last_successor()).__name__}, which "
                f"keeps its own timeout, so there is nothing to replace. Check "
                f"current_view is self before navigating from on_timeout()."
            )
        else:
            fix = "navigate from that view instead."
        concurrent = (
            " Two clicks handled at once reach this when both navigate, since "
            "serialize_interactions = False runs their callbacks side by side; "
            "set it to True to queue them."
            if not self.serialize_interactions
            else ""
        )
        raise RuntimeError(
            f"{name}.{method} was called on a view that already handed its panel on "
            f"(a push() or pop() from it, or a restart "
            f"that restored the panel). "
            f"The panel belongs to the view current_view gives.\n  Fix: {fix}{concurrent}"
        )

    def _refuse_navigation(self, method: str) -> None:
        """Raise when this view no longer owns a message a push or pop could move."""
        self._refuse_handed_over(method)
        if self._closed():
            raise RuntimeError(
                f"{type(self).__name__}.{method} was called on a view that has closed "
                f"(exit(), a timeout, or stop()) or is closing in an exit() or replace() "
                f"still running. Navigating would bring its message back to life under a "
                f"new view.\n  Fix: navigate before closing it, or send a new view."
            )

    def _commit_navigation(self, new_view, inherit_handoff: bool) -> None:
        """Hand this view's message and place to ``new_view``, and tear this view down.

        Synchronous, so everything a waiting caller reads is settled before
        the caller runs. The destination takes the message, the registration
        it carries, this view's parent and child links, and the running task,
        so code after ``push()`` or ``pop()`` in a task this view owned runs
        on. This view's other tasks are cancelled. Kept, the message would let
        this view edit it after the swap: a ``refresh()`` would paint its
        stopped tree over the destination, a V1 ``exit()`` would strip the
        destination's buttons, and a persistent ``exit()`` would remove the
        registration the destination carries. Its state row is destroyed by
        the caller.

        The destination's refresh-handoff timer starts here, once its edit
        has landed, and sleeps only what is left of the carried deadline; the
        next hop's commit cancels it, so a chain holds one live timer. The
        deadline says when, the destination's ``_refresh_handoff`` says
        whether: a push destination with no policy of its own adopts this
        view's, and a pop destination adopts nothing, since ``pop()`` hands
        the restored view the resolution it held.

        An owner, guild, or participant set on this view while the destination
        loaded goes to the destination too.
        """
        copied = new_view.__dict__.pop("_identity_copied", None)
        if copied is not None:
            self._carry_identity_changes_to(new_view, copied)
        self._carry_attachments_to(new_view)
        self._settle_undo_carry(new_view)
        self._message = None
        self._handle = None
        # A click still running reaches the message through the destination now.
        if self._clicks_in_flight:
            new_view._clicks_in_flight = {
                **(new_view._clicks_in_flight or {}),
                **self._clicks_in_flight,
            }
            self._clicks_in_flight = None
        self._registry_message_id = None
        self._successor = new_view
        self._end_navigation()
        self.state_store._unsubscribe(self.id)
        self.task_manager._transfer(asyncio.current_task(), self.id, new_view.id)
        self._carry_keyed_task(new_view)
        self.task_manager._cancel_for_teardown(self.id)
        self.stop()
        # Stopping removed this view's custom_ids from the message's routing,
        # including any the destination shares.
        new_view._reregister_dispatch()
        self.state_store._undo_enabled_views.pop(self.id, None)
        # A render the destination recorded while arriving replays from its
        # turn's release, which ran just before this with nothing awaited
        # between, so the replay starts after the mute is lifted.
        new_view._arriving_from = None
        # Armed only now: a timer started before the edit landed would outlive
        # a rollback and paint over the source.
        handoff = new_view._refresh_handoff
        if handoff is None and inherit_handoff:
            handoff = self._refresh_handoff
            if handoff is not None:
                new_view._refresh_handoff_resolved = handoff
        if (
            new_view._ephemeral_arm_deadline is not None
            and not new_view._continue_armed
            and not new_view.is_finished()
        ):
            new_view._schedule_continue_button()

    def _roll_back_navigation(self, new_view, *, reclaim: bool) -> None:
        """Discard ``new_view`` and return this view to the message it kept.

        Synchronous for the same reason as the commit. This view was never
        stopped or unsubscribed, so it is live at once; it renders once if it
        recorded a render while away, and re-arms its refresh handoff if the
        timer came due meanwhile. With ``reclaim`` the message may show the
        discarded view, so this view re-renders even with nothing recorded.
        ``new_view`` is ``None`` when the destination was never built.
        """
        if new_view is not None:
            self._discard_destination(new_view)
        self._end_navigation()
        if reclaim:
            # The destination's edit may have replaced the message's files.
            self._files_shown = None
        # Before another task can render: the message stays as this view's
        # last render left it, and refreshes held meanwhile come after that.
        self._take_held_rules(self._mention_rules[1])
        missed = self._missed_while_away
        self._missed_while_away = False
        if self.is_finished():
            # Stopped while it was away: by its timer, whose teardown, waiting
            # on this navigation, runs next, or by user code, which closes it
            # here as a send closes a view stopped during it. The freeze edit
            # is the redraw, and ships even with nothing to disable once the
            # baseline no longer claims the message shows this view.
            self._arm_after_rollback = False
            if reclaim:
                self._owe_redraw()
            if reclaim and self._timed_out:
                # An on_timeout() that keeps the view freezes nothing, so the
                # redraw runs as for a live view; a freeze that begins first
                # carries it instead.
                self._deliver_later(self._reclaim_message(render=missed))
            elif missed:
                # Content held while it was away ships under the frozen controls.
                self._deliver_later(self._replay_render())
            if not self._timed_out and not self._torn_down():
                self._resume_close(True, _MESSAGE_FREEZE)
            return
        if reclaim:
            self._owe_redraw()
            self._deliver_later(self._reclaim_message(render=missed))
        elif missed:
            self._deliver_later(self._replay_render())
        # A timer that came due while this view was away stood down; the one
        # scheduled again waits only the time left.
        arm = self._arm_after_rollback
        self._arm_after_rollback = False
        if arm and self._ephemeral_arm_deadline is not None and not self._continue_armed:
            self._schedule_continue_button()

    def _owe_redraw(self) -> None:
        """Owe the redraw a failed navigation leaves, numbered as that navigation began.

        Recorded now, at the rollback, because a navigation queued behind
        this one begins before the redraw runs and moves ``_nav_began_at``.
        """
        self._screen.stale("a navigation was rolled back")
        self._reclaim_pending = True
        self._reclaim_began = self._nav_began_at

    def _discard_destination(self, new_view) -> None:
        """Take down a navigation destination that never reached the message.

        ``push()`` / ``pop()`` still return it, and it carries this view's
        message and registration id from the navigation batch, so both are
        unbound first: a later ``exit()`` on it can neither edit the message
        this view kept nor remove the registration this view still owns. Its
        tasks (an avatar backfill its ``on_load`` started) are cancelled,
        sparing the running task, which may be one it was handed. Stopped, so
        a reload on it answers that no message remains, and unsubscribed,
        since ``_destroy_view`` clears the state row and the active registry
        but not the subscriber, which holds a strong reference to the view.
        Its state row is destroyed by the caller.
        """
        new_view._message = None
        new_view._handle = None
        new_view._registry_message_id = None
        new_view._arriving_from = None
        new_view._discarded = True
        new_view.task_manager._cancel_for_teardown(new_view.id, keep_caller=True)
        new_view.stop()
        self.state_store._unsubscribe(new_view.id)
        self.state_store._undo_enabled_views.pop(new_view.id, None)

    async def _destroy_settled(self, view, *, discarded: bool) -> None:
        """Destroy the state row of the view a navigation settled against.

        A ``discarded`` destination also closes its children (a companion
        panel its ``on_load()`` sent with ``parent=``), as its ``exit()``
        would have; a source that handed its message over passed its
        children on at the commit. Shielded: this runs after the settle,
        often while a cancellation is propagating, and a second cancel would
        otherwise stop the removal part way and leave the row behind.

        While it runs, a close of that view leaves the row for it to remove.
        The mark is set before the first suspension: a close waiting on this
        navigation wakes at the settle, ahead of the shielded task's first
        step.
        """
        view._destroy_in_flight = True

        async def destroy():
            try:
                if discarded:
                    await view._cleanup_attached_children()
                await self.state_store._destroy_view(view.id, source_id=view.id)
            finally:
                if _destroyed():
                    raise
                view._destroy_in_flight = False

        await asyncio.shield(destroy())

    async def _reclaim_message(self, *, render: bool) -> None:
        """Put this view back on a message a failed navigation may have changed.

        With ``render`` the view also missed renders while away, and they run
        first, as a rollback's replay runs them. The content its
        ``nav_rebuild`` names (the content ``pop()`` restores a V1 view with)
        then ships with its tree, since those renders can leave the message
        carrying the discarded view's embed. An armed view skips them and
        ships its tree as it stands, the Continue button, which is put back
        after ``nav_rebuild`` in case the hook rebuilt the tree. A hook that
        raises leaves the tree as it was before the hook, which still ships.

        The redraw puts back the screen from before the navigation, so any part
        of the message set by a render asked for after the navigation began
        (content the view's own code sent while it waited, or while the hook
        ran) stays as that render left it. A cooldown from ``refresh_cooldown_ms`` does not
        hold the redraw back.

        A close that begins first and freezes the message runs the hook
        itself, and the freeze carries the content; one undone runs this
        again once the view is live. A teardown that leaves the message as it
        is, or deletes it, runs neither.
        """
        armed = self._continue_armed
        rendered = False
        if render and not armed:
            # Without a missed render, a deferred state render is a turn's to
            # replay at its release. A V1 view's redraw without a hook is its
            # state render, so the missed one runs as that redraw.
            origin, self._deferred_origin = self._deferred_origin, 0
            held, self._held = self._held, {}
            await self._run_deferred(origin, held, from_state=self._redraws_from_state())
            rendered = bool(origin)
        if self._closing or self._torn_down():
            self._reclaim_declined = True
            return
        self._reclaim_pending = False
        newer = self._set_since_navigation()
        kwargs = {}
        nav_rebuild = getattr(self, "nav_rebuild", None)
        # A V2 hook rebuilds the tree, the one part a V2 render sets, so it
        # does not run once a newer render has set it.
        if nav_rebuild is not None and not (self._is_layout() and "tree" in newer):
            shown = list(self.children)
            try:
                with self._state_selection_watched():
                    result = await await_maybe(nav_rebuild(self))
            except Exception as e:
                # The view's own tree as it was before the hook (which may have
                # rebuilt part of it) still replaces the discarded view's.
                self._put_children(shown)
                self._log_reclaim_failure(e)
            else:
                if armed:
                    self._put_children(shown)
                if isinstance(result, dict):
                    # refresh() drops these too; dropping them here lets the
                    # check below see that nothing is left to send.
                    kwargs = self._without_parts(result, newer)
        if not kwargs and self._deferred_origin:
            # A render deferred behind the reload turn ships the tree when
            # the turn is released; one already shipped is skipped by refresh().
            # One that sends nothing leaves this redraw's tree to ship.
            self._reclaim_tree_owed = self._reclaim_began
            return
        # A V1 view's content lives outside its tree, and with no hook naming
        # it the view's own on_state_changed() renders it, as for a redraw.
        from_state = self._redraws_from_state()
        if from_state and rendered:
            return
        try:
            # Numbered as the navigation began, so refresh() leaves out content
            # a newer render set, including one that landed while the hook ran.
            # The cooldown is waived: the message shows the discarded view
            # until this lands.
            await self._render_late(
                self._redraw_from_state() if from_state else self.refresh(**kwargs),
                self._reclaim_began,
                waive_cooldown=True,
            )
        except Exception as e:
            self._log_reclaim_failure(e)

    def _log_reclaim_failure(self, error: Exception) -> None:
        """Log a redraw after a failed navigation that raised.

        DEBUG when the bot closed meanwhile (no session to send through) or a
        close tore the view down while its hook ran (the hook may read what
        the close cleared, such as the parent link).
        """
        closed = self._closed_session(error)
        logger.log(
            logging.DEBUG if closed or self._torn_down() else logging.ERROR,
            f"Re-rendering {type(self).__name__} after a failed navigation raised: {error}",
            exc_info=not closed,
        )

    async def _clear_on_empty_back(self, interaction) -> None:
        """Acknowledge a Back click that has nowhere to go.

        Called by the back-button callback when :meth:`pop` returns ``None``
        (empty stack), with the interaction still unacked. The panel is left
        as it is: the render seams disable a Back button whose stack is
        empty, so reaching this means the button was clicked before that
        state shipped, most plausibly on a persistent view restored after a
        restart with a Back button its rebuilt stack no longer justifies.
        Tearing the panel down there would destroy a working message on a
        click that asked for nothing.

        The interaction still has to be answered or the click reports as
        failed, so the response slot is consumed with a no-op deferred
        update. Override to close the panel on a Back click instead, though
        ``exit`` and the Exit button are the surfaces built for that.
        """
        try:
            if not interaction.response.is_done():
                await self._ack_bounded(interaction.response.defer())
        except asyncio.TimeoutError:
            logger.debug(
                f"Back-navigation ack stalled past {self.auto_defer_delay}s "
                f"in {type(self).__name__}."
            )
        except discord.InteractionResponded:
            # The auto-defer timer took the slot between the guard above and
            # the call. Already acked, which is the whole job here.
            pass
        except DISCORD_CALL_ERRORS as e:
            logger.debug(
                f"Back-navigation ack failed in {type(self).__name__}: "
                f"{describe_discord_error(e)}"
            )

    def _add_auto_back_button(self) -> None:
        """Add the ``auto_back_button`` Back to a view with somewhere to go back to."""
        if (
            self._nav_stack
            and self.auto_back_button
            and getattr(self, "_auto_back_item", None) is None
        ):
            self._add_back_button()

    def _place_back_item(self, item) -> None:
        """Add the auto Back item, or render without it when the tree has no room.

        A V1 Back takes row 4 when it has room, else the first row that does.
        A tree with no room at all renders without Back and logs one warning
        per class: raising here refused every render of a panel one item
        short of the limit.
        """
        for row in (None,) if self._is_layout() else (4, None):
            item.row = row
            try:
                self.add_item(item)
                return
            except ValueError as error:
                refused = error
        name = type(self).__qualname__
        if name in _back_without_room_warned:
            return
        _back_without_room_warned.add(name)
        reason = str(refused).splitlines()[0] if str(refused) else type(refused).__name__
        logger.warning(
            f"{name} has no room for its auto Back button, so it renders without "
            f"one ({reason}). Fix: leave room for it, or set auto_back_button = "
            f"False and place make_back_button() in the tree yourself."
        )

    def _add_back_button(self):
        """Add a back button that pops the nav stack."""
        button = self.make_back_button(custom_id=f"nav_back_{self.id[:8]}", row=4)
        # Stash the item so paginated / tabbed / wizard rebuild paths that
        # call ``clear_items()`` can restore the navigation back button
        # after recomposing their own component tree.
        self._auto_back_item = button
        self._place_back_item(button)

    def make_back_button(
        self,
        label="Back",
        style=discord.ButtonStyle.secondary,
        emoji="◀",
        custom_id=None,
        row=None,
    ):
        """Return a back button without attaching it to the view.

        Mirrors :meth:`make_exit_button`. The callback pops the navigation
        stack via :meth:`pop`. Pack the returned button into a caller-owned
        container -- an ``ActionRow`` or a tab builder's return list (V2
        views can also use ``make_nav_row`` to build the Back+Exit footer in
        one call).

        The button renders disabled while the stack is empty, resolved at
        each render seam rather than here: a pushed view is constructed
        before ``_navigate_to`` assigns its stack, so reading it at build
        time would disable a button that works. A click that still reaches
        an empty stack (a persistent view restored after a restart, whose
        message shows the pre-restart render) is acknowledged without
        modifying the message. Close a panel with :meth:`exit` or an Exit
        button.

        When the destination view defines :meth:`on_load`, the restored
        parent reloads its DATA automatically on pop, so the back button
        needs no rebuild wiring for that. Selection state is a separate
        question: ``pop`` reconstructs the parent rather than restoring it,
        so anything chosen after construction returns to its default unless
        the view names it in :meth:`get_nav_state`.

        For ``PersistentView``/``PersistentLayoutView`` subclasses, pass
        ``custom_id`` so the button survives a restart.
        """

        async def back_callback(interaction):
            # No pre-defer: pop() routes through _apply_navigation_edit, whose
            # fast path edits + acks in one round-trip. Deferring here would
            # consume the response slot and force the slow two-call path.
            prev_view = await self.pop(interaction)
            if prev_view is None:
                await self._clear_on_empty_back(interaction)

        button = StatefulButton(
            label=label,
            style=style,
            row=row,
            emoji=emoji,
            custom_id=custom_id,
            callback=back_callback,
        )
        # Marked so the render seams can disable it when the stack is empty.
        # The stack is not readable here: a pushed view is constructed before
        # ``_navigate_to`` assigns it.
        button._cascadeui_back_button = True
        button._cascadeui_way_out = True
        return button

    def _sync_back_buttons(self) -> None:
        """Put back the auto Back button, and disable every Back button when the stack is empty.

        A ``build_ui()`` that clears and rebuilds the tree drops the auto
        Back button with everything else, which would leave a pushed view with
        no way back after its first redraw. The patterns restore it after their
        own recompose; this restores it at every render seam, for any view,
        except one that is closing or armed (its tree is the close's or the
        Continue button's).

        A Back button is only meaningful with somewhere to go back to, and
        the paginated and wizard controls beside it already derive their
        disabled state from their own cursor. This is the same rule applied
        to the navigation stack.

        Runs at the render seams rather than at construction because the
        stack is not known when the button is built: ``_navigate_to``
        constructs the destination view and assigns ``_nav_stack``
        afterwards, so a pushed view that composes its tree in ``__init__``
        would read an empty stack and disable a button that works.
        """
        if not self._closed() and not self._continue_armed:
            self._restore_navigation_artifacts()
        for item in self.walk_children():
            if getattr(item, "_cascadeui_back_button", False):
                item.disabled = not self._nav_stack

    def _warn_on_exit_policy_mismatch(self, new_view) -> None:
        """Warn once when a navigation step changes ``exit_policy``.

        ``exit_policy`` is declared per class, but push and pop edit ONE
        message in place, so a stack whose screens disagree tears the same
        message down differently depending on how deep the user happened to
        go. Each class is individually valid, so nothing at class-definition
        time can see the disagreement; the stack is the only place it exists.

        A warning rather than a carried-forward value: a destination that
        deliberately differs (a confirmation screen that should delete while
        the hub freezes) is a legitimate shape, and silently overriding it
        would break that. Declaring the policy on a shared base is the fix
        when every depth should agree.
        """
        try:
            if self.exit_policy == new_view.exit_policy:
                return
            edge = (type(self).__name__, type(new_view).__name__)
            if edge in _exit_policy_mismatch_warned:
                return
            _exit_policy_mismatch_warned.add(edge)
            logger.warning(
                f"{edge[0]}.exit_policy={self.exit_policy!r} but "
                f"{edge[1]}.exit_policy={new_view.exit_policy!r}. Navigation "
                f"edits one message in place, so Exit behaves differently "
                f"depending on the depth the user reached. Declare the policy "
                f"on a shared base class when every screen should agree."
            )
        except AttributeError:
            # A view type without the attribute has nothing to disagree about.
            return

    def _restore_navigation_artifacts(self) -> None:
        """Re-add auto-added navigation items stripped by ``clear_items()``.

        Pattern rebuild paths (paginated page turns, tab switches, form
        re-layout, menu refresh, role panel rebuild) clear the view's
        children and recompose the tree from scratch. The auto back
        button injected by :meth:`_add_back_button` during ``push()``
        sits as a top-level child and would be lost on every rebuild
        without this restore step. Idempotent: a no-op when no back
        button is registered or when the rebuild path already re-added
        the item by other means. Turning ``auto_back_button`` off on the
        instance stops the restore, so the next rebuild leaves it out.
        """
        back_item = getattr(self, "_auto_back_item", None)
        if back_item is not None and self.auto_back_button and not _holds(self.children, back_item):
            self._place_back_item(back_item)

    # // ==================( Navigation State )================== // #

    def get_nav_state(self) -> dict:
        """Return the view state that should survive a :meth:`pop`.

        ``pop`` does not restore the parent object -- it reconstructs one
        from the keyword arguments captured at construction and re-runs
        :meth:`on_load`. Data is therefore fresh, but anything the view
        selected *since* construction is not a constructor kwarg and reverts
        to its default: the page a user paged to, the tab they opened, the
        tier they picked. The failure is quiet and lands far from its cause,
        because the rebuilt view renders its defaults without complaint.

        Override to name what should carry across. ``push`` captures this on
        the view being pushed away from, and the matching :meth:`pop` hands
        it back to :meth:`restore_nav_state` on the reconstruction, before
        ``on_load`` runs::

            def get_nav_state(self):
                return {"severity": self._severity}

            def restore_nav_state(self, state):
                self._severity = state.get("severity", self._severity)

        The returned mapping is held on the navigation stack and never
        serialized, so it may carry live objects. It lives as long as the
        stack entry does.

        This is for view-local selection state. Data genuinely shared
        *between* a parent and its child belongs in ``shared_data`` (via
        ``update_session``), which lives on the session and already outlives
        both views.

        Default returns an empty mapping, so a view that needs none of this
        pays nothing.
        """
        return {}

    def restore_nav_state(self, state: dict) -> None:
        """Reapply the state captured by :meth:`get_nav_state`.

        Called on a view reconstructed by :meth:`pop`, after ``__init__`` and
        before :meth:`on_load`, so a preload reads the restored selection
        rather than the constructor's default. Receives whatever
        ``get_nav_state`` returned at push time (an empty mapping when the
        view did not override it).

        Read defensively -- treat every key as optional. The stack entry was
        written by an earlier version of this view, and a key the class no
        longer sets is the caller's to tolerate.

        Args:
            state: The mapping captured at push time.
        """
        return

    async def on_return(self, result) -> None:
        """Called on the view :meth:`pop` rebuilt, with the value the screen above passed back.

        Runs only when the ``pop()`` was given ``result=``, ``None`` included,
        so a screen can hand back "nothing chosen". A return without one (the
        Back button, a plain ``pop()``, a pushed screen's timeout returning to
        its panel) does not call it, and ``on_load()`` runs on every return
        either way. It runs after :meth:`restore_nav_state` and before
        :meth:`on_load`, so the load reads what it set::

            async def on_return(self, result):
                self.tier = result

        Sync or async. It runs inside the navigation, so ``push()``,
        ``pop()``, ``reload()``, and ``exit()`` from it raise ``RuntimeError``.
        An exception it raises rolls the ``pop()`` back, as one from
        ``on_load()`` does, and reaches the caller (``on_error()`` for a
        click). ``push()`` never calls it. Default does nothing.

        Args:
            result: The value passed to ``pop(result=...)``.
        """
        return

    async def _capture_nav_state(self) -> dict:
        """Run ``get_nav_state``, degrading to an empty mapping on failure.

        A broken override costs the restore, never the navigation: the user
        still reaches the view they clicked toward, and lands on the
        constructor's defaults rather than on an error.
        """
        try:
            state = await await_maybe(self.get_nav_state())
        except Exception as exc:
            logger.error(f"get_nav_state raised in {type(self).__name__}: {exc}", exc_info=exc)
            return {}
        if state is None:
            return {}
        if not isinstance(state, dict):
            logger.warning(
                f"get_nav_state in {type(self).__name__} returned "
                f"{type(state).__name__}, expected dict; nav state discarded"
            )
            return {}
        return state

    async def _apply_nav_state(self, state: dict) -> None:
        """Run ``restore_nav_state``, swallowing a raising override.

        Same containment as :meth:`_capture_nav_state`: a failed restore
        leaves the view on its defaults instead of stranding the user
        mid-navigation with no way back.
        """
        if not state:
            return
        try:
            await await_maybe(self.restore_nav_state(state))
        except Exception as exc:
            logger.error(f"restore_nav_state raised in {type(self).__name__}: {exc}", exc_info=exc)

    # // ==================( Undo/Redo )================== // #

    @property
    def undo_depth(self) -> int:
        """Number of snapshots currently on this view's undo stack."""
        views = self.state_store.state.get("views", {})
        return len(views.get(self.id, {}).get("undo_stack", []))

    @property
    def redo_depth(self) -> int:
        """Number of snapshots currently on this view's redo stack."""
        views = self.state_store.state.get("views", {})
        return len(views.get(self.id, {}).get("redo_stack", []))

    def _require_undo_middleware(self, method: str) -> None:
        """Refuse ``method`` while no ``UndoMiddleware`` is installed.

        Without it no change is recorded, so the call could never do anything.

        Raises:
            RuntimeError: ``UndoMiddleware`` is not installed on the view's store.
        """
        if self.state_store._undo_middleware is None:
            raise RuntimeError(
                f"{type(self).__name__}.{method}() needs UndoMiddleware, which is not "
                f"installed, so no change was recorded."
                f"\n  Fix: await setup_middleware(UndoMiddleware()) in the bot's setup_hook."
            )

    async def undo(self):
        """Undo the last state change for this view.

        Dispatches an UNDO action whose reducer pops the view's undo stack,
        pushes current application state to the redo stack, and restores
        the snapshot. All state changes happen inside the reducer pipeline.

        Raises:
            RuntimeError: ``UndoMiddleware`` is not installed.
        """
        await _step_history(self, "undo", "undo_stack", "UNDO")

    async def redo(self):
        """Redo the last undone state change for this view.

        Dispatches a REDO action whose reducer pops the view's redo stack,
        pushes current application state to the undo stack, and restores
        the snapshot. All state changes happen inside the reducer pipeline.

        Raises:
            RuntimeError: ``UndoMiddleware`` is not installed.
        """
        await _step_history(self, "redo", "redo_stack", "REDO")

    async def _carry_undo_stacks_to(self, new_view) -> None:
        """Move this view's undo/redo timeline onto a successor.

        Call between the successor's registration and this view's
        teardown, while both state rows exist. Routed through a
        ``VIEW_UPDATED`` dispatch so the transfer runs through the reducer
        rather than writing into the live ``state["views"]`` row in place.
        """
        old_view_state = self.state_store.state.get("views", {}).get(self.id, {})
        # What was carried, so the navigation's commit can bring the successor
        # up to date with steps this view takes while it loads.
        new_view._undo_carried = (
            self,
            _stack_seqs(old_view_state.get("undo_stack")),
            _stack_seqs(old_view_state.get("redo_stack")),
        )
        stack_updates = {}
        if old_view_state.get("undo_stack"):
            stack_updates["undo_stack"] = list(old_view_state["undo_stack"])
        if old_view_state.get("redo_stack"):
            stack_updates["redo_stack"] = list(old_view_state["redo_stack"])
        if stack_updates:
            await new_view.dispatch(
                "VIEW_UPDATED",
                ActionCreators.view_updated(new_view.id, **stack_updates),
            )

    def _settle_undo_carry(self, new_view) -> None:
        """Bring a navigation's destination up to date with undo steps taken since the carry.

        The stacks are carried when the destination is built, so a change or
        an Undo on this view while the destination loads would otherwise be
        missing from the timeline, or a step already undone kept. The
        destination keeps the steps it recorded itself since.
        """
        carried, new_view._undo_carried = new_view._undo_carried, None
        if carried is None or carried[0] is not self:
            return
        _, carried_undo, carried_redo = carried
        store = self.state_store

        def write() -> None:
            views = store.state.get("views", {})
            source, destination = views.get(self.id), views.get(new_view.id)
            if source is None or destination is None:
                return
            source_undo = list(source.get("undo_stack") or ())
            source_redo = list(source.get("redo_stack") or ())
            if (
                _stack_seqs(source_undo) == carried_undo
                and _stack_seqs(source_redo) == carried_redo
            ):
                return
            own = [
                entry
                for entry in destination.get("undo_stack") or ()
                if entry.get("seq", -1) not in carried_undo
            ]
            undo = sorted(source_undo + own, key=lambda entry: entry.get("seq", -1))
            limit = new_view.undo_limit
            if limit and len(undo) > limit:
                undo = undo[-limit:]
            # A step the destination recorded itself cleared its redo history.
            redo = [] if own else source_redo
            store.state = {
                **store.state,
                "views": {
                    **views,
                    new_view.id: {**destination, "undo_stack": undo, "redo_stack": redo},
                },
            }

        store._write_when_free(write)

    # // ==================( Transitions )================== // #

    @_in_teardown_scope
    async def replace(self, view_or_class, interaction=None, **kwargs):
        """Replace the current view with a new one (no stack history saved).

        Use this for one-way transitions where going "back" doesn't apply,
        such as welcome screen -> main dashboard.

        ``view_or_class`` accepts either a view class (constructed
        internally with ``**kwargs``) or a pre-constructed view instance
        (used directly; ``**kwargs`` must be empty). The instance form
        unblocks views built by async classmethods like
        ``PaginatedLayoutView.from_data`` and ``from_cursor``.

        The new view has no message yet: send it. This view closes as its
        ``exit()`` would, so its ``exit_policy`` freezes or deletes its
        message, a persistent panel's registration is removed, and views
        attached to it close. A state change dispatched before the call is
        rendered on this view first, unless a ``batch()`` it was dispatched in
        is still open. A swap that fails leaves this view working.

        Waits for a ``push()`` or ``pop()`` from this view that is still in
        flight. If it failed, this view is replaced as usual. If it landed,
        this view has handed its message on and ``replace()`` raises
        ``RuntimeError``, as ``push()`` and ``pop()`` do: replace from
        :attr:`current_view`. It raises too on the view a failed ``push()``
        or ``pop()`` returned, since the panel is still on the view the
        navigation started from. Waits the same way for a ``send()`` of this
        view still finishing. A view that has closed can still be replaced,
        which is how an ``on_timeout()`` override swaps the panel for a new
        message.
        """
        _refuse_no_screen(view_or_class, "replace()")
        await self._deliver_queued_renders("replace()")
        # Run beside a push in flight, its teardown and its failure path would
        # take the navigation's own state apart.
        await self._wait_to_navigate("replace()")
        # The screen on the message is another view's now: replacing from here
        # would close nothing and post a second live panel beside it.
        self._refuse_handed_over("replace()")
        destination_class = (
            view_or_class if isinstance(view_or_class, type) else type(view_or_class)
        )
        replace_payload = ActionCreators.navigation_replace(
            destination=destination_class.__name__,
        )

        return await self._navigate_to(
            view_or_class,
            interaction,
            action_type="NAVIGATION_REPLACE",
            action_payload=replace_payload,
            **kwargs,
        )
