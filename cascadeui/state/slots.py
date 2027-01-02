"""Slot helpers and the slot_property descriptor.

Three tools cover slot ownership across the read/write split:

``access_slot(state, name, key)`` is the write/init helper. It walks
``state["application"][name][key]``, auto-vivifying with a default
factory along the way. Use it inside reducers and inside
``seed_initial_state`` where the state is a copy or the write is funneled
through a batch, so in-place mutation is safe.

``read_slot(state, name, *path, default=None)`` is the pure-read
counterpart. Walks an arbitrary-depth path without seeding, mutating,
or registering persistence. Use it inside ``state_selector`` methods
and ``@computed`` selectors, where the library passes the live store
state by reference -- an ``access_slot`` call there would mutate
authoritative state as a side effect of reading. Variadic beyond the
slot name, so ``read_slot(state, "stats", guild_id, user_id, "combat",
"wins")`` reads a five-level path with graceful fallback.

``slot_property(name, slot=..., key=..., default=...)`` is the read
descriptor for single-field reads on a view class. Returns the named
field from the keyed slot at attribute-access time, with a graceful
default for missing keys. Use it to replace 5-line ``@property``
accessors that all do the same
``state.get("application", {}).get("X", {}).get(self.user_id, {}).get("Y", default)``
walk. For paths deeper than the canonical three levels, declare a
plain ``@property`` and call ``read_slot`` inside it.

CascadeUI state is ephemeral by default. A slot reaches the backend only
once it is declared persistent; :func:`is_persistent_slot` names the
routes that do so. Everything else stays in memory and is skipped by
:class:`PersistenceMiddleware`.
"""

# // ========================================( Modules )======================================== // #


import logging
from collections.abc import MutableMapping
from typing import Any, Callable, Optional, Set

from ..utils.guards import _UNSET, _called_too_soon, _require_callable
from ..utils.hooks import can_accept_positional
from ._working_copy import _WorkingCopy

logger = logging.getLogger(__name__)

# // ========================================( Persistent registry )======================================== // #


# Slots ``PersistenceMiddleware`` writes through; the routes that add a name are
# listed on ``is_persistent_slot``. Module-level, so the marker is sticky: every
# later write to a slot declared persistent is saved.
_PERSISTENT_SLOTS: Set[str] = set()


def is_persistent_slot(name: str) -> bool:
    """Return True when ``name`` was declared persistent.

    All three declaration paths land here: ``access_slot(..., persistent=True)``,
    the ``persistent_slots`` class attribute on a view, and a
    ``SlotPolicy(persistent=True)`` declared in ``ApplicationPersistence.slots``
    or registered through ``PersistenceManager.register_slot_policy``.
    """
    return name in _PERSISTENT_SLOTS


# // ========================================( Functions )======================================== // #


def access_slot(
    state: dict,
    name: str,
    key: Any = _UNSET,
    *,
    default_factory: Optional[Callable[[], Any]] = None,
    persistent: bool = False,
) -> Any:
    """Return ``state["application"][name][key]``, auto-vivifying as it walks.

    With ``key`` left out, returns the slot dict at
    ``state["application"][name]`` (creating it if missing). When ``key``
    is supplied, returns the value stored at that key, calling
    ``default_factory()`` to seed it on first access. ``default_factory``
    defaults to ``dict``, so omitting it gives an empty dict per key. A
    ``key`` of ``None`` raises ``TypeError`` before anything is written: an
    id read from an action can be ``None`` (a ``guild_id`` outside a server),
    and it names no entry.

    The helper mutates ``state`` in place. Safe to call from reducers
    (which receive a copy of the state) and from ``seed_initial_state``
    (where the surrounding batch absorbs the change). In a reducer, passing
    ``key`` copies that entry alone, where reading the slot copies all of
    it, so it stays fast in a slot with thousands of entries. Calling on the live
    ``store.state`` outside a dispatch bypasses subscriber notification --
    do that only during the seed hook, which the library funnels into the
    send-pipeline batch.

    Setting ``persistent=True`` registers the slot name as write-through:
    :class:`PersistenceMiddleware` writes the slot to the backend on
    every change. The registration is sticky -- any subsequent call with
    the same ``name`` inherits persistence without needing to re-pass
    the kwarg. Declare it once (typically inside ``seed_initial_state``)
    and writes from reducers, helpers, or elsewhere flow to disk.

    A persistent slot's dict keys must be strings. JSON stores every key
    as a string, so an ``int`` key such as a user id reads back as ``"42"``
    after a restart and a lookup by ``42`` misses; the middleware logs an
    ERROR naming the key. Key a persistent slot by ``str(user_id)``.

    Args:
        state: The state dict to walk. Either a reducer's snapshot or
            ``store.state`` from inside ``seed_initial_state``.
        name: The slot name under ``state["application"]``. One slot per
            feature (e.g. ``"battleship"``, ``"settings"``).
        key: Optional sub-key. When supplied, the return value is the
            value stored at ``state["application"][name][key]``. ``None``
            raises ``TypeError``.
        default_factory: Zero-arg callable invoked to seed a missing key.
            Defaults to ``dict``. A value that cannot be called raises
            ``TypeError`` at every call, not only when a key is missing.
        persistent: When True, mark the slot write-through.
            ``PersistenceMiddleware`` persists every change to the backend.

    Returns:
        The slot dict (when ``key`` is left out) or the keyed value.
    """
    if key is None:
        raise TypeError(
            f"access_slot(state, {name!r}, key): key is None, so it names no entry "
            f"(an id read from an action is None when it is missing, such as a "
            f"guild_id outside a server).\n"
            f"  Fix: pass the id the entry is kept under, or leave key out to get "
            f"the whole slot."
        )
    _require_callable(f"access_slot({name!r}): default_factory", default_factory, optional=True)
    if persistent:
        _PERSISTENT_SLOTS.add(name)
    app = state.setdefault("application", {})
    if key is not _UNSET and isinstance(app, _WorkingCopy) and name in app:
        # A reducer's state: one entry is copied, not every one the slot holds.
        slot = app.slot_for(name, key)
    else:
        slot = app.setdefault(name, {})
    if key is _UNSET:
        return slot
    if not isinstance(slot, MutableMapping):
        raise TypeError(
            f"access_slot({name!r}, {key!r}): the slot is not a dict "
            f"({type(slot).__name__}), so it has no keys.\n"
            f"  Fix: read it whole with access_slot(state, {name!r}) or "
            f"read_slot(state, {name!r})."
        )
    if key not in slot:
        slot[key] = default_factory() if default_factory is not None else {}
    return slot[key]


def read_slot(
    state: dict,
    name: str,
    *path: Any,
    default: Any = None,
) -> Any:
    """Return ``state["application"][name][*path]`` without mutating state.

    Selector-safe counterpart to :func:`access_slot`. Walks the slot path
    via ``dict.get`` chains, never creating intermediate nodes and never
    touching ``_PERSISTENT_SLOTS``. Intended for ``state_selector`` methods
    and ``@computed`` selectors, which receive the live store state by
    reference -- any mutation there would corrupt subscriber-diff snapshots.

    When ``path`` is empty, returns the slot dict (or ``{}`` when absent).
    When ``path`` is supplied, walks each segment in order, returning
    ``default`` the moment any intermediate is missing or non-dict.

    Examples::

        read_slot(state, "visits")                   # slot dict
        read_slot(state, "visits", user_id)          # keyed sub
        read_slot(state, "visits", user_id, "count") # field
        read_slot(state, "stats", guild_id, user_id, "combat", "wins")

    Args:
        state: The state dict to read. Safe to pass ``store.state`` directly
            or a selector's ``state`` argument.
        name: The slot name under ``state["application"]``.
        *path: Zero or more segments to walk beneath the slot.
        default: Value returned when ``path`` is supplied but any
            intermediate step is missing or non-dict.

    Returns:
        The slot dict (when ``path`` is empty), the value at the walked
        path, or ``default`` when any intermediate is absent.
    """
    app = state.get("application", {})
    if path and isinstance(app, _WorkingCopy) and name in app:
        node = app.slot_for(name, path[0])
    else:
        node = app.get(name, {})
    if not path:
        return node
    sentinel = object()
    for segment in path:
        if not isinstance(node, dict):
            return default
        next_node = node.get(segment, sentinel)
        if next_node is sentinel:
            return default
        node = next_node
    return node


# // ========================================( Class )======================================== // #


class slot_property:
    """Read a field from an application slot, with a default for missing keys.

    Declared on a class as ``slot_property(name, slot=..., key=..., default=...)``.
    On attribute access, returns ``state["application"][slot][key(self)][name]``
    with ``default`` as the fallback for any missing intermediate.

    The descriptor reads from ``self.state_store.state`` and never mutates.
    Pair with :func:`access_slot` (the write/init helper) for a complete
    slot ownership story: one helper for seeding and reducer writes, one
    descriptor per readable field.

    Example::

        class BattleshipView(StatefulLayoutView):
            phase = slot_property("phase", slot="battleship",
                                  key=lambda self: self.user_id, default="setup")
            board = slot_property("board", slot="battleship",
                                  key=lambda self: self.user_id, default=None)

    The descriptor covers the canonical three-level shape
    (``application[slot][keyed][field]``). Deeper paths do not extend
    cleanly through the descriptor grammar; declare a plain ``@property``
    and call :func:`read_slot` inside it instead::

        class StatsView(StatefulLayoutView):
            @property
            def combat_wins(self):
                return read_slot(
                    self.state_store.state,
                    "stats", self.guild_id, self.user_id, "combat", "wins",
                    default=0,
                )

    The descriptor swallows ``KeyError``, ``TypeError``, and
    ``AttributeError`` along the lookup chain and returns ``default``. This
    matches the "graceful read" contract of ``dict.get`` and lets views
    safely declare slot reads before the slot has been seeded.
    """

    def __init__(
        self,
        name: str,
        *,
        slot: str,
        key: Callable[[Any], Any],
        default: Any = None,
    ):
        if not callable(key):
            raise TypeError(
                f"slot_property({name!r}) key= must be a callable taking the "
                f"instance and returning the lookup key, e.g. "
                f"lambda self: self.user_id; got {type(key).__name__}: "
                f"{key!r}{_called_too_soon(key)}"
            )
        # Called with the instance on every read: one that cannot take it
        # would raise there, and the property would read its default for good.
        if can_accept_positional(key, 1) is False:
            raise TypeError(
                f"slot_property({name!r}) key= cannot be called with the instance, "
                f"which the property passes it on every read.\n"
                f"  Fix: key=lambda self: self.user_id"
            )
        self._field = name
        self._slot = slot
        self._key = key
        self._default = default
        self._attr_name = name  # overridden by __set_name__ when used in a class body
        # Owner classes whose key= already reported raising: the descriptor is
        # read on every access, and the failure belongs to the declaration.
        # Per owner, since subclasses share it and the key may work on some.
        self._key_failed: Set[str] = set()

    def __set_name__(self, owner, name):
        self._attr_name = name

    def __get__(self, instance, owner):
        if instance is None:
            return self
        # A store not wired yet is ordinary and silent; a key= that raises is a
        # mistake in the declaration, reported once per class and then read as
        # the default.
        state = getattr(getattr(instance, "state_store", None), "state", None)
        if not isinstance(state, dict):
            return self._default
        try:
            key = self._key(instance)
        except Exception as e:
            owner_name = type(instance).__name__
            if owner_name not in self._key_failed:
                self._key_failed.add(owner_name)
                logger.warning(
                    f"slot_property {owner_name}.{self._attr_name} key= "
                    f"raised {type(e).__name__}: {e}. Reading {self._default!r} "
                    f"until it stops raising."
                )
            return self._default
        return read_slot(state, self._slot, key, self._field, default=self._default)

    def __set__(self, instance, value):
        # As a read-only @property refuses: without it, the value would sit in
        # front of the store's and be read in its place from then on.
        raise AttributeError(
            f"{type(instance).__name__}.{self._attr_name} reads "
            f"application[{self._slot!r}][key][{self._field!r}] from the store and "
            f"cannot be assigned.\n"
            f"  Fix: change it in a reducer, with "
            f"access_slot(state, {self._slot!r}, key)[{self._field!r}] = value."
        )

    def __repr__(self) -> str:
        return (
            f"slot_property(name={self._field!r}, slot={self._slot!r}, "
            f"default={self._default!r})"
        )
