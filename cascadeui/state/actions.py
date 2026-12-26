# // ========================================( Modules )======================================== // #


from typing import Any, Dict, Iterable, List, Optional

from ..utils.coercion import _id_of
from .types import ComponentId, GuildId, ScopedData, SessionId, UserId, ViewId

# Type alias for action payloads
ActionPayload = Dict[str, Any]


# // ========================================( Classes )======================================== // #


class ActionCreators:
    """Helper methods to create standardized actions."""

    @staticmethod
    def view_created(
        view_id: ViewId,
        view_type: str,
        user_id: Optional[UserId] = None,
        session_id: Optional[SessionId] = None,
        guild_id: GuildId = None,
        **props,
    ) -> ActionPayload:
        """Create a VIEW_CREATED action payload."""
        return {
            "view_id": view_id,
            "view_type": view_type,
            "user_id": user_id,
            "session_id": session_id,
            "guild_id": guild_id,
            "props": props,
        }

    @staticmethod
    def view_updated(view_id: ViewId, **updates) -> ActionPayload:
        """Create a VIEW_UPDATED action payload."""
        return {"view_id": view_id, **updates}

    @staticmethod
    def view_destroyed(view_id: ViewId, session_id: Optional[SessionId] = None) -> ActionPayload:
        """Create a VIEW_DESTROYED action payload.

        ``session_id`` names a session to drop when the view never reached the
        state and the session has no member.
        """
        if session_id is None:
            return {"view_id": view_id}
        return {"view_id": view_id, "session_id": session_id}

    @staticmethod
    def session_created(
        session_id: SessionId,
        user_id: Optional[UserId] = None,
        guild_id: GuildId = None,
        **data,
    ) -> ActionPayload:
        """Create a SESSION_CREATED action payload."""
        return {
            "session_id": session_id,
            "user_id": user_id,
            "guild_id": guild_id,
            "shared_data": data,
        }

    @staticmethod
    def session_updated(session_id: SessionId, **data) -> ActionPayload:
        """Create a SESSION_UPDATED action payload."""
        return {"session_id": session_id, "shared_data": data}

    @staticmethod
    def navigation_replace(destination: str, **params) -> ActionPayload:
        """Create a NAVIGATION_REPLACE action payload."""
        return {"destination": destination, "params": params}

    @staticmethod
    def component_interaction(
        component_id: ComponentId,
        view_id: ViewId,
        user_id: Optional[UserId] = None,
        value: Any = None,
        **extra,
    ) -> ActionPayload:
        """Create a COMPONENT_INTERACTION action payload.

        ``value`` is the component's value at the end of the callback: a
        select's chosen options, a toggle's new state, ``True`` for a
        plain button. Any other keyword lands beside it under its own
        name.
        """
        return {
            "component_id": component_id,
            "view_id": view_id,
            "user_id": user_id,
            "value": value,
            **extra,
        }

    @staticmethod
    def persistent_view_registered(
        persistence_key: str,
        class_name: str,
        message_id: str,
        channel_id: str,
        guild_id: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> ActionPayload:
        """Create a PERSISTENT_VIEW_REGISTERED action payload."""
        return {
            "persistence_key": persistence_key,
            "class_name": class_name,
            "message_id": message_id,
            "channel_id": channel_id,
            "guild_id": guild_id,
            "user_id": user_id,
        }

    @staticmethod
    def persistent_view_unregistered(
        persistence_key: str, message_id: Optional[str] = None
    ) -> ActionPayload:
        """Create a PERSISTENT_VIEW_UNREGISTERED action payload.

        ``message_id`` scopes the removal to the registration that message
        holds; without it the key is removed whatever message it points at.
        """
        return {
            "persistence_key": persistence_key,
            "message_id": message_id,
        }

    @staticmethod
    def navigation_push(
        session_id: SessionId,
        class_name: str,
        module: Optional[str] = None,
        kwargs: Optional[Dict[str, Any]] = None,
        state_snapshot: Optional[Any] = None,
    ) -> ActionPayload:
        """Create a NAVIGATION_PUSH action payload."""
        return {
            "session_id": session_id,
            "class_name": class_name,
            "module": module,
            "kwargs": kwargs or {},
            "state_snapshot": state_snapshot,
        }

    @staticmethod
    def navigation_pop(session_id: SessionId) -> ActionPayload:
        """Create a NAVIGATION_POP action payload."""
        return {
            "session_id": session_id,
        }

    @staticmethod
    def application_slots_pruned(
        deleted: int, cutoff: Optional[int] = None, slots: Iterable[str] = ()
    ) -> ActionPayload:
        """Create an APPLICATION_SLOTS_PRUNED action payload.

        Fires after the persistence manager deletes application slots.
        ``deleted`` is the number of slots removed from storage; ``cutoff`` is
        the ``expires_at`` threshold used (epoch seconds) or ``None`` for a
        single-slot prune;
        ``slots`` names the slots removed from the running bot, which happens
        before the action is dispatched.
        """
        return {"deleted": deleted, "cutoff": cutoff, "slots": list(slots)}

    @staticmethod
    def application_slots_reloaded(slots: Iterable[str]) -> ActionPayload:
        """Create an APPLICATION_SLOTS_RELOADED action payload.

        Fires after the persistence manager reads saved slots another process
        changed or removed. ``slots`` names the slots it changed in the running
        bot, which happens before the action is dispatched.
        """
        return {"slots": list(slots)}

    @staticmethod
    def registry_pruned(
        deleted: int,
        reason: str,
        keys: Optional[List[str]] = None,
        source: Optional[str] = None,
        messages: Optional[Dict[str, Dict[str, Optional[str]]]] = None,
    ) -> ActionPayload:
        """Create a REGISTRY_PRUNED action payload.

        Fires after the persistence manager deletes rows from the
        cascadeui_persistent_views namespace. ``deleted`` is the row count removed,
        ``keys`` is the list of ``persistence_key`` values actually pruned (so
        a subscriber can reconcile its own records surgically), ``messages``
        maps each of those keys to the ``message_id`` and ``channel_id`` its
        row named (strings, ``None`` where unknown), and ``reason``
        is a short tag naming what motivated the prune: ``"explicit"`` for a
        targeted prune, ``"clear_all"`` for a full wipe, ``"gone"`` when a
        reattach pass or the unreachable sweep deleted rows whose channel or
        message returned a 404, and ``"unreachable"`` when the sweep deleted
        rows that stayed unreachable past its cutoff. ``source`` names the
        call that pruned: ``"reattach"``, ``"prune_unreachable"``, or
        ``"prune_registry"``, so a subscriber that takes a reattach pass's
        deletions from ``total_reattach_summary`` can skip them here.
        """
        return {
            "deleted": deleted,
            "keys": keys or [],
            "reason": reason,
            "source": source,
            "messages": messages or {},
        }

    @staticmethod
    def scoped_update(
        scope: str,
        identifiers: Dict[str, Any],
        data: ScopedData,
        *,
        slot_name: str = "scoped",
    ) -> ActionPayload:
        """Create a SCOPED_UPDATE action payload.

        ``identifiers`` carries the kwargs consumed by
        ``StateStore._build_scope_key`` for the given ``scope``:

            "user"       -> {"user_id": ...}
            "guild"      -> {"guild_id": ...}
            "user_guild" -> {"user_id": ..., "guild_id": ...}
            "global"     -> {}

        An identifier given as an object with an integer ``.id`` (a
        ``Member``, a ``Guild``) is carried as that id, so the payload
        names the scope the way the key it builds does.

        ``data`` is a dict of the keys to change, or a function that takes
        a copy of the slice's current value and returns that dict; the
        reducer calls it.

        ``slot_name`` routes the write to a named bucket under
        ``state["application"]``. Defaults to the shared ``"scoped"``
        bucket so generic callers keep working; views with a
        ``scoped_slot`` class attribute supply their own bucket for
        subsystem isolation.
        """
        return {
            "scope": scope,
            "identifiers": {name: _id_of(value) for name, value in identifiers.items()},
            "data": data,
            "slot_name": slot_name,
        }
