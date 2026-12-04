# // ========================================( Modules )======================================== // #


import logging
from typing import Optional

from ..state.actions import ActionCreators
from ._common import _view_class_registry

logger = logging.getLogger(__name__)


# // ========================================( Mixin )======================================== // #


class _RegistrationMixin:
    """Persistent registrations a stateful view owns or carries.

    Holds the message a view's registration names, and the moves, hand-backs,
    and retirements of registrations a panel carries across pushes, re-sends,
    and closes.
    """

    # The registration a panel's swap superseded (``retire_previous_on_send =
    # False``), carried to the views it navigated to, so closing one of them
    # hands it back as the panel's own ``exit()`` would.
    _carried_hand_back: Optional[dict] = None

    # // ==================( Registrations )================== // #

    @property
    def _registry_message_id(self) -> Optional[str]:
        """The message id of the persistent registration this view owns or carries.

        A persistent panel owns the registration it sent or was restored under;
        a view it navigated to carries the same id without the key. ``exit()``
        sends it with the unregister, so a superseded panel cannot remove the
        row its successor owns, and ``_message`` is already ``None`` by the time
        a deleted message's cleanup exits the view. Written through this setter
        so the store's lookup index follows every write.
        """
        return self.__dict__.get("_registry_message")

    @_registry_message_id.setter
    def _registry_message_id(self, value: Optional[str]) -> None:
        previous = self.__dict__.get("_registry_message")
        self.__dict__["_registry_message"] = value
        store = getattr(self, "state_store", None)
        if store is not None and previous != value:
            store._reindex_registry_message(self, previous, value)

    def _hand_back_record(self, persistence_key: str) -> Optional[dict]:
        """The superseded registration for ``persistence_key`` this view holds, or ``None``."""
        for record in (getattr(self, "_superseded_registration", None), self._carried_hand_back):
            if record is not None and record.get("persistence_key") == persistence_key:
                return record
        return None

    async def _reregister_live_predecessor(self, key: str) -> None:
        """Register the most recent other live panel under ``key``, if any.

        Called only for a panel with ``retire_previous_on_send = False``, the
        setting under which an earlier panel stays live beside it, or for a
        view such a panel pushed to. A finished panel is skipped: a caller
        that stopped it has already retired it. So is one a push is still
        bringing in, which may yet be discarded.

        A panel that has pushed no longer holds the key: the view on its
        message carries its registration instead. When no panel holding the
        key is live, the registration this panel superseded goes back to the
        view on that message, recorded with the panel's own class and
        arguments, so a restart reattaches the panel there.
        """
        for view in self.state_store._views_for_key(key):
            if (
                view is not self
                and view._message is not None
                and not view.is_finished()
                and view._arriving_from is None
            ):
                await view._register_persistent(view._message)
                return
        superseded = self._hand_back_record(key)
        if superseded is None:
            return
        message_id = superseded.get("message_id")
        for view in self.state_store._views_for_message(message_id):
            if not view.is_finished() and view._registration_source(key) is not None:
                payload = ActionCreators.persistent_view_registered(
                    persistence_key=key,
                    class_name=superseded.get("class_name"),
                    message_id=message_id,
                    channel_id=superseded.get("channel_id"),
                    guild_id=superseded.get("guild_id"),
                    user_id=superseded.get("user_id"),
                )
                await self.state_store.dispatch("PERSISTENT_VIEW_REGISTERED", payload)
                return

    async def _hand_back(self, key: str) -> None:
        """Hand ``key`` back to its live predecessor, reporting rather than raising."""
        try:
            await self._reregister_live_predecessor(key)
        except Exception as e:
            # Reported rather than raised, like the registration in send(): the
            # teardown still has to run, and a caller rolling a swap back would
            # otherwise be left with both panels live.
            logger.error(
                f"Handing {key!r} back to the live predecessor raised "
                f"{type(e).__name__}: {e}. The registration is removed and no "
                f"panel holds it, so none is restored after a restart; re-send "
                f"the panel to register it again.",
                exc_info=e,
            )

    def _registration_source(self, persistence_key: str) -> Optional[tuple]:
        """The constructor kwargs and ``kwargs_schema_version`` a registry row
        under ``persistence_key`` records for this view, or ``None``.

        The view's own when it holds the key. A view a panel pushed to carries
        the panel's registration without the key, so the panel's arguments
        are the navigation entry ``pop()`` rebuilds it from: its own would
        restore the wrong view in the panel's place.
        """
        if self._persistence_key == persistence_key:
            cls = type(self)
            version = int(getattr(cls, "kwargs_schema_version", 1))
            return cls._registry_kwargs(self._init_kwargs), version
        for entry in reversed(self._nav_stack):
            kwargs = entry.get("kwargs") or {}
            if kwargs.get("persistence_key") == persistence_key:
                cls = _view_class_registry.get(entry.get("class_name"))
                if cls is None:
                    return kwargs, 1
                version = int(getattr(cls, "kwargs_schema_version", 1))
                return cls._registry_kwargs(kwargs), version
        return None

    @classmethod
    def _registry_kwargs(cls, kwargs: dict) -> dict:
        """``kwargs`` as a registry row saves them.

        The constructor kwargs a view keeps serve two readers: a rebuild in
        this process (``pop()``), which takes live objects, and
        the registry row, which holds JSON. A class whose kwargs hold a live
        object with a JSON form returns them with that form here.
        """
        return kwargs

    async def _retire_registration(self) -> None:
        """Remove the persistent registrations this view's ``exit()`` closes.

        ``exit()`` calls it after the attached children have closed and before
        the view stops, and again when called on a view already torn down,
        so it removes only what is still registered. A view a persistent
        panel pushed to carries the panel's registration message id without
        its key, because navigation replaces the instance, and closing it
        closes the panel: the registration goes whether the exit freezes the
        message or deletes it, as the panel's own ``exit()`` would. A timeout
        does not reach here, so a view left idle keeps the panel restorable.

        Every registration naming the message goes, since a key renamed in
        place can leave two. The view's own key is skipped: a persistent view
        retires that in its override, which then calls this for a registration
        it carries under a different key.
        """
        await self._retire_carried_registrations(getattr(self, "_registry_message_id", None))

    async def _retire_registration_left_behind(self, posted) -> None:
        """Let go of the registration id for a message a re-send closed.

        The registrations carried for it were retired with the message; a
        persistent view also removes its own row, which still names it.
        """
        self._registry_message_id = None

    async def _retire_carried_registrations(self, carried: Optional[str]) -> None:
        """Remove the registrations naming message ``carried``, except the view's own key.

        Used when the view closes, and when a re-send moves it off that message.
        """
        if carried is None:
            return
        own = getattr(self, "_persistence_key", None)
        for key in self.state_store._persistence_keys_for_message(carried):
            if key == own:
                continue
            payload = ActionCreators.persistent_view_unregistered(key, message_id=carried)
            await self.dispatch("PERSISTENT_VIEW_UNREGISTERED", payload)
            # The panel that pushed here opted out of retiring its predecessor,
            # which its own exit() would now register again.
            if self._hand_back_record(key) is not None and key not in self.state_store.state.get(
                "persistent_views", {}
            ):
                await self._hand_back(key)

    async def _move_carried_registrations(self, carried: Optional[str], message) -> None:
        """Move the registrations naming message ``carried`` to ``message``, except the view's own.

        A view a persistent panel pushed to carries the panel's registration
        without its key. Sent again, it takes the panel along: Back on the
        new message rebuilds the panel there, so a restart restores it there
        too. A persistent view whose own registration did not reach
        ``message`` moves nothing, and the send retires what it carries with
        the message it left.
        """
        if carried is None or message is None:
            return
        own = self._persistence_key
        keys = [
            key for key in self.state_store._persistence_keys_for_message(carried) if key != own
        ]
        channel_id = self._channel_id_of(message)
        if not keys or channel_id is None:
            return
        if own is not None and self._registry_message_id != str(message.id):
            return
        # Before the dispatch: the registry row is built from the view that
        # carries the registration's message.
        self._registry_message_id = str(message.id)
        registry = self.state_store.state.get("persistent_views", {})
        guild = getattr(message, "guild", None)
        for key in keys:
            entry = registry.get(key, {})
            payload = ActionCreators.persistent_view_registered(
                persistence_key=key,
                class_name=entry.get("class_name"),
                message_id=str(message.id),
                channel_id=channel_id,
                guild_id=str(guild.id) if guild else None,
                user_id=entry.get("user_id"),
            )
            await self.dispatch("PERSISTENT_VIEW_REGISTERED", payload)

    def _channel_id_of(self, message) -> Optional[str]:
        """The id of the channel ``message`` was posted in, as a string.

        A channel type discord.py cannot build leaves a posted message
        without its channel; the interaction the send answered still names it.
        """
        channel_id = getattr(getattr(message, "channel", None), "id", None)
        if channel_id is None:
            channel_id = getattr(self.interaction, "channel_id", None)
        return None if channel_id is None else str(channel_id)
