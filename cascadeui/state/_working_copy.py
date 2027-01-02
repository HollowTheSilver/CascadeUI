"""
The state a ``@cascade_reducer`` function changes in place.

A reducer may change its ``state`` anywhere, so it never gets the store's own
objects. Copying everything first costs the most where a bot is largest, for a
reducer that changes one entry. :class:`_WorkingCopy` stands in for ``state``
and for ``state["application"]`` alone, and copies a part when it is first
read: a slot, or a branch such as ``state["views"]``, whole. Everything a
reducer finds inside a part is an ordinary dict, list, or value.

``access_slot(state, name, key)`` and ``read_slot(state, name, key)`` copy the
one entry they name, through :meth:`_WorkingCopy.slot_for`.
"""

# // ========================================( Modules )======================================== // #


import copy
from typing import Any, Dict, Optional, Tuple

from ..utils.decorators import _copy_state

# // ========================================( Class )======================================== // #


class _WorkingCopy(dict):
    """A dict over ``base`` whose parts are copied when they are first read.

    Its own storage starts as ``base``'s objects, and ``_opened`` names the
    parts a reducer has read or set. CPython copies a dict subclass that
    overrides ``__iter__`` key by key, so ``dict(state)``, ``{**state}``, and
    ``state | other`` read through ``__getitem__`` too.

    Each part is copied in one call. A copy memo kept from one part to the next
    would name objects by an ``id()`` that is reused once they are gone, and an
    async reducer can await between two reads.
    """

    __slots__ = ("_base", "_is_state", "_opened", "_partial", "_reordered", "_result")

    def __init__(self, base: Dict[str, Any], *, is_state: bool = True) -> None:
        dict.__init__(self, base)
        self._base = base
        self._is_state = is_state
        self._opened: Dict[Any, None] = {}
        # Slots slot_for() copied entry by entry, each with the keys copied so far.
        self._partial: Dict[Any, Tuple[dict, Dict[Any, None]]] = {}
        # Whether a key was removed: one added back belongs at the end.
        self._reordered = False
        self._result: Optional[Dict[str, Any]] = None

    # // ========================================( Copying )======================================== // #

    def _open(self, key: Any) -> Any:
        """The part under ``key``, copied unless it already is."""
        value = dict.__getitem__(self, key)
        # Once committed, one a reducer kept is an ordinary dict.
        if key in self._opened or self._result is not None:
            return value
        # Marked open once it is copied: a value that cannot be raises, and a
        # reducer that catches that and reads again must not get the store's own.
        if key in self._partial:
            # The rest is copied into the same dict, so an entry access_slot()
            # returned stays the one the slot holds.
            slot, copied = self._partial[key]
            for name, entry in slot.items():
                if name not in copied:
                    slot[name] = _copy_state(entry)
                    copied[name] = None
            del self._partial[key]
            self._opened[key] = None
            return slot
        if self._is_state and key == "application" and type(value) is dict:
            value = _WorkingCopy(value, is_state=False)
        else:
            value = _copy_state(value)
        self[key] = value
        return value

    def _open_all(self) -> None:
        for key in list(dict.keys(self)):
            self._open(key)

    def slot_for(self, name: str, key: Any) -> Any:
        """The slot ``name`` with the entry under ``key`` copied, for the slot helpers.

        Its other entries may still be the store's own, so a caller hands out
        nothing but that entry. A slot already open, or one that is no plain
        dict, is returned as a read returns it.
        """
        slot = dict.__getitem__(self, name)
        if name in self._opened or self._result is not None or type(slot) is not dict:
            return self._open(name)
        if name not in self._partial:
            slot = dict(slot)
            dict.__setitem__(self, name, slot)
            self._partial[name] = (slot, {})
        slot, copied = self._partial[name]
        if key not in copied:
            if key in slot:
                slot[key] = _copy_state(slot[key])
            copied[key] = None
        return slot

    def committed(self) -> Dict[str, Any]:
        """This copy as a plain dict; the parts never read are ``_base``'s own.

        The dict it was made from when no part was read or set.
        """
        if self._result is None:
            if not self._opened and not self._partial:
                self._result = self._base
            else:
                changed = dict(dict.items(self)) if self._reordered else dict(self._base)
                # Set first: a reducer can store the application inside itself.
                self._result = changed
                for key in (*self._opened, *self._partial):
                    if key in self:
                        changed[key] = _committed(dict.__getitem__(self, key))
        return self._result

    # // ========================================( Reads )======================================== // #

    def __iter__(self):
        return dict.__iter__(self)

    def __getitem__(self, key: Any) -> Any:
        return self._open(key)

    def get(self, key: Any, default: Any = None) -> Any:
        return self._open(key) if key in self else default

    def items(self):
        self._open_all()
        return dict.items(self)

    def values(self):
        self._open_all()
        return dict.values(self)

    def copy(self) -> Dict[str, Any]:
        return dict(self.items())

    def __or__(self, other: Any) -> Any:
        return self.copy() | other if isinstance(other, dict) else NotImplemented

    def __ror__(self, other: Any) -> Any:
        return other | self.copy() if isinstance(other, dict) else NotImplemented

    def __reduce_ex__(self, protocol: Any) -> tuple:
        # copy.copy() and pickle make a plain dict of it.
        return dict, (self.copy(),)

    def __deepcopy__(self, memo: Dict[int, Any]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        # Set first, as for a dict: an application stored inside itself ends there.
        memo[id(self)] = out
        for key, value in dict.items(self):
            out[key] = copy.deepcopy(value, memo)
        return out

    @classmethod
    def fromkeys(cls, *args: Any) -> Dict[Any, Any]:
        return dict.fromkeys(*args)

    # // ========================================( Writes )======================================== // #

    def __setitem__(self, key: Any, value: Any) -> None:
        dict.__setitem__(self, key, value)
        self._partial.pop(key, None)
        self._opened[key] = None

    def __delitem__(self, key: Any) -> None:
        dict.__delitem__(self, key)
        self._partial.pop(key, None)
        self._opened[key] = None
        self._reordered = True

    def setdefault(self, key: Any, default: Any = None) -> Any:
        if key not in self:
            self[key] = default
        return self._open(key)

    def pop(self, key: Any, *default: Any) -> Any:
        if key not in self:
            return dict.pop(self, key, *default)
        value = self._open(key)
        del self[key]
        return value

    def popitem(self) -> Tuple[Any, Any]:
        if not self:
            return dict.popitem(self)
        key = next(reversed(dict.keys(self)))
        return key, self.pop(key)

    def clear(self) -> None:
        for key in list(dict.keys(self)):
            del self[key]

    def update(self, /, *args: Any, **kwargs: Any) -> None:
        for key, value in dict(*args, **kwargs).items():
            self[key] = value

    def __ior__(self, other: Any) -> "_WorkingCopy":
        self.update(other)
        return self


# // ========================================( Functions )======================================== // #


def _committed(value: Any) -> Any:
    """``value`` as the store keeps it: a working copy as its plain dict."""
    return value.committed() if type(value) is _WorkingCopy else value


def committed_state(result: Dict[str, Any]) -> Dict[str, Any]:
    """The state a reducer returned, with no :class:`_WorkingCopy` at its two levels.

    A reducer may return the state it was given or a dict it built from it, such
    as ``{**state, "application": {**state["application"], ...}}``.
    """
    if type(result) is not _WorkingCopy:
        for key, value in result.items():
            if type(value) is _WorkingCopy:
                result[key] = value.committed()
    return _committed(result)
