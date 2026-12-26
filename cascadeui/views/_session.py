# // ========================================( Modules )======================================== // #


import logging
import uuid
from typing import Any, Dict, Optional

from discord import Interaction

from ..exceptions import InstanceLimitError
from ..utils.coercion import _coerce_user_id
from ..utils.hooks import await_maybe
from ..utils.identity import _drop, _holds
from ..utils.tasks import _destroyed

logger = logging.getLogger(__name__)

# A field a view built to take another's place set from its caller instead.
_NOT_COPIED = object()


# // ========================================( Mixin )======================================== // #


class _SessionMixin:
    """Session membership for stateful views.

    Holds the session's shared data, the participants a view admits, and the
    views attached to it, with what a view hands to the one that takes its
    place.
    """

    # // ==================( Session Data )================== // #

    def _derive_session_id(self) -> str:
        """The session id of a view opened with none given to it.

        Keyed by the class (``module.QualName``, or its ``session_class_key``)
        and the owner, with a suffix of its own for each open unless the class
        sets ``session_continuity``. A view with no owner leaves the owner out,
        and continues per guild: one key for the class would hand one server's
        session data to every other server. With neither, each open has its own.
        """
        key = type(self)._class_session_key()
        continues = type(self).session_continuity
        if self.user_id is not None:
            key = f"{key}:user_{self.user_id}"
        elif continues and self.guild_id is not None:
            key = f"{key}:guild_{self.guild_id}"
        else:
            continues = False
        if continues:
            return key
        return f"{key}:{uuid.uuid4().hex[:8]}"

    def _rederive_session(self) -> None:
        """Derive the session again for an owner set before the view registers.

        Only the id ``__init__`` derived is replaced: a session given to the
        view, set on it since, or already opened in the store stays.
        """
        derived = self.__dict__.get("_derived_session_id")
        if derived is None or self.session_id != derived or self.__dict__.get("_registered", True):
            return
        self.session_id = self._derived_session_id = self._derive_session_id()

    def _session_seed(self) -> Optional[Dict[str, Any]]:
        """Session data written before the session exists, or ``None`` once it does.

        A view's session opens when the view registers at its send, after its
        first ``on_load()``; writes made before then are kept here and become
        the session's data when it opens.
        """
        if self.__dict__.get("_registered", True):
            return None
        if self.session_id in self.state_store.state.get("sessions", {}):
            return None
        return self.__dict__.setdefault("_held_shared_data", {})

    @property
    def shared_data(self) -> Dict[str, Any]:
        """Read the current session's ``shared_data`` dict.

        Shared data lives on the session and is visible to every view
        attached to the same ``session_id``. Before the view's send opens
        its session, returns what ``update_session()`` has written so far.
        Once the session has ended, an empty dict, except inside the view's
        own ``on_closed()``, which reads what it held.
        """
        seed = self._session_seed()
        if seed is not None:
            return seed
        session = self.state_store.state.get("sessions", {}).get(self.session_id)
        if session is None:
            return self._session_data_at_close or {}
        return session.get("shared_data", {})

    async def update_session(self, **data) -> Any:
        """Merge key-value pairs into the current session's ``shared_data`` dict.

        Dispatches ``SESSION_UPDATED``, which shallow-merges ``data``
        into ``state["sessions"][session_id]["shared_data"]`` and
        updates ``updated_at``. Other views subscribing to
        ``SESSION_UPDATED`` are notified and can react to the change.
        Before the view's send opens its session (from ``__init__`` or a
        first ``on_load()``), the values are kept and the session opens with
        them. After the session has ended, nothing is written.

        Args:
            **data: Key-value pairs to merge into the session's shared data.
        """
        seed = self._session_seed()
        if seed is not None:
            seed.update(data)
            return self.state_store.state
        # Built here rather than through ActionCreators.session_updated(), whose
        # own session_id parameter would refuse a key of that name.
        payload = {"session_id": self.session_id, "shared_data": data}
        return await self.dispatch("SESSION_UPDATED", payload)

    # // ==================( Participants )================== // #

    @property
    def participants(self) -> frozenset:
        return frozenset(self._cascadeui_participants)

    async def register_participant(
        self, user_id, *, interaction: Optional[Interaction] = None
    ) -> bool:
        """Register a non-owner user as a participant in this view's session.

        Participants are tracked in the instance index so that instance limiting
        applies to them. For example, in a two-player game, the opponent should
        not be able to join a second game while already in one.

        Returns ``True`` on success and ``False`` on rejection. Two rejection
        paths are checked, in order:

        1. **Per-user session overflow** -- if the participant already has an
           active session of this view type, ``on_instance_limit`` fires with
           a ``InstanceLimitError`` (default response: ephemeral message on the
           supplied interaction). Returns ``False``.
        2. **View capacity overflow** -- if ``participant_limit`` is set and
           adding this user would exceed it, ``on_participant_limit`` fires.
           Returns ``False``.

        The owner is counted toward ``participant_limit``: a view with
        ``participant_limit = 4`` and a non-None ``user_id`` accepts at most
        three additional participants. Calling ``register_participant`` with
        the owner's own ID is a no-op that returns ``True``.

        Args:
            user_id: The Discord user ID (or any ``Snowflake``-shaped
                object) to register as a participant.
            interaction: Optional interaction to respond on if the
                registration is rejected. The default ``on_instance_limit``
                and ``on_participant_limit`` hooks both prefer this
                interaction over ``self.interaction`` so the joiner, not
                the view owner, sees the rejection ephemeral.

        Returns:
            ``True`` if the participant was registered (or is already the
            owner), ``False`` if either limit blocked the registration.

        Raises:
            TypeError: If *user_id* is not an ``int`` or ``Snowflake``-shaped
                object.
        """
        user_id = _coerce_user_id(user_id, "register_participant()")
        if user_id == self.user_id:
            return True  # Owner is already tracked via register_view

        # 1. Per-user session overflow check. A view reached by push() is
        # indexed under its chain's root, so the root's limit is the one that
        # holds there; the pushed class's own would let a participant join
        # past it.
        limit = self._root_instance_limit()
        if limit is not None:
            scope_key = self.state_store._build_instance_scope_key(self, user_id=user_id)
            owner_key = self.state_store._build_instance_scope_key(self)
            if scope_key is not None and scope_key != owner_key:
                view_type = self._instance_root_class or type(self)._class_session_key()
                existing = self.state_store._get_active_views(view_type, scope_key)
                if len(existing) >= limit:
                    error = InstanceLimitError(type(self).__name__, limit, blocked_user_id=user_id)
                    # Temporarily swap the bound interaction so the default
                    # ``on_instance_limit`` responds to the joiner, not the
                    # owner. Subclass overrides see the same swap.
                    saved_interaction = self.interaction
                    if interaction is not None:
                        self.interaction = interaction
                    try:
                        await await_maybe(self.on_instance_limit(error))
                    finally:
                        if _destroyed():
                            raise
                        self.interaction = saved_interaction
                    return False

        # 2. View capacity overflow check (participant_limit). Owner counts.
        if self.participant_limit is not None:
            current = len(self._cascadeui_participants) + (1 if self.user_id is not None else 0)
            if current >= self.participant_limit:
                await await_maybe(self.on_participant_limit(user_id, interaction=interaction))
                return False

        self._cascadeui_participants.add(user_id)
        self.state_store._register_participant(self, user_id)
        return True

    async def _auto_register_participants(self) -> bool:
        """Auto-register every non-owner ID in ``allowed_users``.

        Called by ``send()`` when ``auto_register_participants = True``.
        Iterates the set, claiming each participant slot in turn. On the
        first rejection, every previously claimed slot is rolled back so
        the failure leaves zero side effects, and the method returns
        ``False``. The caller is responsible for unregistering the view
        and skipping the Discord send.

        Returns:
            ``True`` if every participant claimed successfully, ``False``
            if any single registration was rejected (and rollback ran).
        """
        if not self.allowed_users:
            return True

        claimed: list[int] = []
        for uid in self.allowed_users:
            if uid == self.user_id:
                continue
            ok = await self.register_participant(uid, interaction=self.interaction)
            if not ok:
                for already in claimed:
                    self.unregister_participant(already)
                return False
            claimed.append(uid)
        return True

    def unregister_participant(self, user_id) -> None:
        """Remove a participant from this view's session tracking.

        Args:
            user_id: The Discord user ID (or any ``Snowflake``-shaped
                object) to unregister, as ``register_participant`` takes.

        Raises:
            TypeError: If *user_id* is not an ``int`` or ``Snowflake``-shaped
                object.
        """
        user_id = _coerce_user_id(user_id, "unregister_participant()")
        self._cascadeui_participants.discard(user_id)
        self.state_store._unregister_participant(self, user_id)

    # // ==================( Attachments )================== // #

    @property
    def parent(self):
        """The view this one is attached to, or ``None``.

        Read-only. A child constructed with ``parent=`` reads it before the
        send that attaches it, and every child reads it after. Reach for this
        rather than storing the same view a second time under a name of your
        own: a child panel that needs its parent to read state or call
        ``respond`` already has it here.

        Mutation goes through ``attach_child`` on the parent, which enforces
        the invariants a plain assignment cannot (no self-attachment, no
        cycles, clean re-parenting). A parent that handed its panel on (a
        ``push()`` or ``pop()``) reads as the view that took its place.
        """
        if self._attached_to is not None:
            return self._attached_to
        if self._pending_parent is not None:
            return self._pending_parent._last_successor()
        return None

    def _has_other_users_attached(self, requester_id) -> bool:
        """Check if any participant or attached child belongs to a different user."""
        if any(p != requester_id for p in self._cascadeui_participants):
            return True
        return any(
            c.user_id is not None and c.user_id != requester_id
            for c in self._attached_children
            if not c.is_finished()
        )

    def _check_attachment(self, child_view) -> None:
        """Raise if attaching ``child_view`` would corrupt the parent chain.

        Split out of ``attach_child`` so the ``parent=`` kwarg can be
        checked before the Discord send rather than after it. ``send()``
        attaches once the message is live, and a rejection there would
        report a failure for a message that had already arrived.
        """
        if child_view is self:
            raise ValueError("A view cannot attach itself as its own child")

        # A cycle (A->B->C->A) would make every walk up the parent chain, this
        # one included, loop forever. The chain is collected for the message,
        # which names views by id since two instances of one class share a
        # type name.
        ancestor = self._attached_to
        chain = [self]
        while ancestor is not None:
            if ancestor is child_view:
                chain.append(ancestor)
                path = " -> ".join(f"{type(v).__name__}({v.id})" for v in reversed(chain))
                raise ValueError(
                    f"Circular attachment: {type(child_view).__name__}({child_view.id}) "
                    f"is already an ancestor of {type(self).__name__}({self.id}). "
                    f"Chain: {path} -> {type(child_view).__name__}({child_view.id})."
                    f"\n  Fix: detach the existing link, or attach to a view outside this chain."
                )
            chain.append(ancestor)
            ancestor = ancestor._attached_to

    def attach_child(self, child_view):
        """Register a child view for automatic cleanup on exit or timeout.

        When this view exits or times out, all attached children that
        haven't already finished are exited with ``delete_message=True``.

        Prefer the ``parent=`` kwarg on the child's constructor for the
        common case -- ``send()`` will call ``attach_child`` automatically
        on success. Use this method directly when attaching after send or
        when the child was not constructed with ``parent=``.

        Calling ``attach_child`` with a view that is already attached to
        this parent is a no-op. Calling it with a view attached to a
        *different* parent re-parents the child (removes it from the old
        parent's list first).

        A view that navigated away with ``push()`` or ``pop()`` stands for
        the view that took its place, on either side: that is the one that
        exits later, and the one a cascade has to reach.

        Args:
            child_view: The child view to attach.
        """
        if not hasattr(child_view, "_last_successor"):
            raise TypeError(
                f"attach_child() takes a CascadeUI view, got {type(child_view).__name__}"
            )
        parent = self._last_successor()
        child_view = child_view._last_successor()
        parent._check_attachment(child_view)

        if _holds(parent._attached_children, child_view):
            return

        # Re-parent: detach from old parent if attached elsewhere
        old_parent = child_view._attached_to
        if old_parent is not None and old_parent is not parent:
            _drop(old_parent._attached_children, child_view)

        parent._attached_children.append(child_view)
        child_view._attached_to = parent

    async def exit_children(self, *, delete_message: bool | None = True) -> None:
        """Exit every view attached to this one, and leave this view open.

        The same cascade this view's own ``exit()`` and timeout run, for a
        parent that stays up while its companions go: a game view closing
        its players' private panels when a round ends. A child with a push
        or pop in flight is waited out, and the view that took its place is
        the one closed. A state change dispatched before the call reaches
        each child before it closes, unless a ``batch()`` it was dispatched
        in is still open. A view attached while this runs, or
        afterwards, belongs to a new set, closed by the next call or by this
        view's own exit.

        A view that handed its panel on (a ``push()`` or ``pop()`` from it)
        handed its children to the view that took its place, so on it this
        closes nothing.

        Args:
            delete_message: Passed to the ``exit()`` of each child still
                open. ``True`` (the default, as in the cascade) deletes its
                message, ``False`` freezes it, and ``None`` leaves it to the
                child's ``exit_policy``. A child that already closed, by its
                own timeout or ``exit()``, keeps what that close left.

        Raises:
            RuntimeError: Called from inside a push or pop a child takes
                part in: from the new view's ``on_load()`` or a ``rebuild=``
                or ``nav_rebuild`` hook.
        """
        self._warn_if_handed_over("exit_children()")
        method = "A parent's exit_children()"
        self._refuse_cascade_into_own_navigation(method)
        await self._cleanup_attached_children(
            delete_message=delete_message, method=method, leave_new=True
        )

    async def _cleanup_attached_children(
        self,
        *,
        delete_message: bool | None = True,
        method: str = "A parent's exit()",
        leave_new: bool = False,
    ):
        """Exit all tracked child views that are still alive.

        Finished entries are dropped silently. Stale references can accumulate
        across long-lived parents (e.g. a game view that opens an ephemeral
        fleet panel for each round); pruning here keeps the list bounded
        without requiring callers to manually untrack.

        Each child stays in the list until its close returns, so another
        cascade running at the same time (the parent's own exit during an
        ``exit_children()``), the scan ``exit()`` makes first, and a later
        cleanup after a cancel all still find it. A view attached while the
        cascade runs is closed too, unless ``leave_new`` is set: that is
        ``exit_children()``, where this view stays open and a view attached
        after the call began belongs to the next set.

        The cascade is wrapped in ``store.batch()`` so N cascading
        ``VIEW_DESTROYED`` dispatches collapse into one ``BATCH_COMPLETE``
        notification. Subscribers see the final post-cleanup state once.

        No ``source_id`` is threaded: every child unsubscribes before its own
        ``VIEW_DESTROYED`` dispatch, so no subscriber in the fan-out owns the
        interaction's ack, and fire-and-forget is the right shape for this
        batch.
        """
        async with self.state_store.batch():
            # id -> view: holding the view keeps its id from being reused by
            # one attached later in the same cascade.
            seen = {}
            pending = [c for c in self._attached_children if c is not None]
            while True:
                if not pending:
                    if leave_new:
                        break
                    pending = [
                        c for c in self._attached_children if c is not None and id(c) not in seen
                    ]
                    if not pending:
                        break
                listed = pending.pop(0)
                if id(listed) in seen:
                    continue
                seen[id(listed)] = listed
                # The state changes dispatched before the close reach the child
                # while its parent link still answers: its render may read it.
                await listed._last_successor()._deliver_queued_renders(method)
                # A push or pop in flight hands the child's place to its
                # destination if the edit lands, reading the parent link, so the
                # link stays until the outcome is known.
                await listed._wait_out_navigation(method)
                child = listed
                while child._successor is not None and id(child._successor) not in seen:
                    child = child._successor
                    seen[id(child)] = child
                # Cleared before the close, not after: a child that kept the
                # back-pointer while tearing down would name a parent that is
                # dropping it.
                child._attached_to = None
                if child.is_finished():
                    # Torn down fully, not only unsubscribed: later cleanups skip
                    # a view that reads as torn down, so one left in the
                    # registries would stay there. Its own close runs it once,
                    # and a timeout still to run freezes it afterwards.
                    await child._close_stopped()
                else:
                    try:
                        await child._exit_or_successor(delete_message=delete_message)
                    except Exception as e:
                        # Dropped below either way, so a child that cannot
                        # tear itself down leaves nothing else to find it by.
                        logger.debug(
                            f"Attached child {type(child).__name__} failed to exit "
                            f"under {type(self).__name__}: {type(e).__name__}: {e}"
                        )
                for view in (listed, child):
                    _drop(self._attached_children, view)

    # // ==================( Hand-Over )================== // #

    def _carry_participants_to(self, new_view) -> None:
        """Move this view's participants onto a successor.

        Call after the successor is registered. The membership guard keeps
        it idempotent against participants the successor already claimed
        for itself.
        """
        for pid in self._cascadeui_participants:
            if pid not in new_view._cascadeui_participants:
                new_view._cascadeui_participants.add(pid)
                self.state_store._register_participant(new_view, pid)

    def _identity_copy(self, *, user_id=True, guild_id=True, carried=None):
        """What a view built to take this one's place copies of its identity now.

        ``carried`` names the participants the copy gave the new view, or is
        ``None`` where participants are carried later or not at all.
        """
        return (
            self.user_id if user_id else _NOT_COPIED,
            self.guild_id if guild_id else _NOT_COPIED,
            None if carried is None else frozenset(self._cascadeui_participants),
            frozenset(carried or ()),
        )

    def _carry_identity_changes_to(self, new_view, copied) -> None:
        """Give ``new_view`` what changed in this view's identity since it copied it.

        An owner, guild, or participant set on this view while ``new_view``
        was being built and loaded would otherwise stay with this view, which
        is handing over. A value ``new_view`` set for itself since is kept.
        """
        user_id, guild_id, participants, carried = copied
        if user_id is not _NOT_COPIED and self.user_id != user_id and new_view.user_id == user_id:
            new_view.user_id = self.user_id
        if (
            guild_id is not _NOT_COPIED
            and self.guild_id != guild_id
            and new_view.guild_id == guild_id
        ):
            new_view.guild_id = self.guild_id
        if participants is None:
            return
        held = self._cascadeui_participants
        left = {pid for pid in carried if pid not in held}
        joined = {pid for pid in held if pid not in participants and pid != new_view.user_id}
        if left & new_view._cascadeui_participants or joined - new_view._cascadeui_participants:
            new_view._cascadeui_participants -= left
            new_view._cascadeui_participants |= joined
            self.state_store._reindex_instance(new_view)

    def _carry_attachments_to(self, new_view) -> None:
        """Move this view's parent and child links onto a successor.

        Without the hand-off, this view's ``exit()`` cascades into
        ``_cleanup_attached_children`` and deletes children that should
        outlive the swap, and a parent still tracking this view skips the
        successor as untracked, leaving an orphan panel behind.

        Destructive on this view's own tracking, so callers run it only
        once the swap is confirmed: a rolled-back navigation must find the
        source still holding its children and its parent link. The child
        list is snapshotted because ``attach_child`` prunes it while
        re-parenting.
        """
        for child in list(self._attached_children):
            if child is new_view:
                # The successor taking over the message supersedes its old
                # child link; attach_child rejects self-attachment.
                continue
            if child._torn_down():
                # Closed while the navigation ran (an exit_children() the
                # commit cut off): dropped, as the cascade drops it.
                continue
            new_view.attach_child(child)
        parent = self._attached_to
        if parent is not None and not parent.is_finished():
            parent.attach_child(new_view)
            _drop(parent._attached_children, self)
        self._attached_to = None
        if new_view._attached_to is self:
            new_view._attached_to = None
        self._attached_children.clear()

    def _check_hand_off(self, new_view) -> None:
        """Raise when the commit could not carry this view's links to ``new_view``.

        Checked before a navigation's edit, the same links
        :meth:`_carry_attachments_to` creates, so a link that would close a
        cycle rolls the navigation back instead of raising at the commit,
        after the edit landed and with the navigation half-settled.
        """
        for child in self._attached_children:
            if child is not new_view:
                new_view._check_attachment(child._last_successor())
        parent = self._attached_to
        if parent is not None and not parent.is_finished():
            parent._last_successor()._check_attachment(new_view)
