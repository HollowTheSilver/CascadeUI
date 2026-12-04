# // ========================================( Modules )======================================== // #


import weakref
from typing import Any, Dict, Iterator, Tuple

# // ========================================( Constants )======================================== // #


_ABSENT = object()

# // ========================================( Classes )======================================== // #


class _WeakIdentityMap:
    """Values kept for objects held weakly and matched by identity.

    Keyed by ``id()``, since a ``weakref.WeakKeyDictionary`` hashes its keys
    and an object whose class defines ``__eq__`` without ``__hash__`` is
    unhashable (a class is, when its metaclass does). An entry leaves once
    its object is collected, so an id is never matched to a later object.
    """

    __slots__ = ("_entries",)

    def __init__(self) -> None:
        self._entries: Dict[int, Tuple["weakref.ref", Any]] = {}

    def get(self, obj: Any, default: Any = None) -> Any:
        entry = self._entries.get(id(obj))
        return entry[1] if entry is not None and entry[0]() is obj else default

    def setdefault(self, obj: Any, value: Any) -> Any:
        held = self.get(obj, _ABSENT)
        if held is not _ABSENT:
            return held
        key, entries = id(obj), self._entries

        def _collected(ref: "weakref.ref") -> None:
            entry = entries.get(key)
            if entry is not None and entry[0] is ref:
                del entries[key]

        entries[key] = (weakref.ref(obj, _collected), value)
        return value

    def __contains__(self, obj: Any) -> bool:
        return self.get(obj, _ABSENT) is not _ABSENT

    def __iter__(self) -> Iterator[Any]:
        for ref, _ in list(self._entries.values()):
            obj = ref()
            if obj is not None:
                yield obj


class _WeakIdentitySet:
    """Objects held weakly and matched by identity, as :class:`_WeakIdentityMap` keys them.

    A ``weakref.WeakSet`` hashes its members, and a view or bot class that
    defines ``__eq__`` without ``__hash__`` is unhashable.
    """

    __slots__ = ("_map",)

    def __init__(self) -> None:
        self._map = _WeakIdentityMap()

    def add(self, obj: Any) -> None:
        self._map.setdefault(obj, None)

    def __contains__(self, obj: Any) -> bool:
        return obj in self._map

    def __iter__(self) -> Iterator[Any]:
        return iter(self._map)


# // ========================================( Functions )======================================== // #


def _holds(items: list, obj: Any) -> bool:
    """Whether ``items`` holds ``obj`` itself.

    ``in`` asks the items' own ``__eq__``, which a view class may define to
    call two different views equal.
    """
    return any(item is obj for item in items)


def _same_items(items: list, others: list) -> bool:
    """Whether ``items`` and ``others`` hold the same objects in the same order.

    ``==`` on two lists asks each pair's own ``__eq__``, which an item class
    may define to call different items equal.
    """
    return len(items) == len(others) and all(a is b for a, b in zip(items, others))


def _added(items: list, before: list) -> list:
    """The items of ``items`` that ``before`` does not hold itself, in order.

    ``not in`` asks each item's own ``__eq__``, which may read an attribute
    only its own class has, or call different items equal.
    """
    seen = {id(item) for item in before}
    return [item for item in items if id(item) not in seen]


def _drop(items: list, obj: Any) -> None:
    """Remove ``obj`` itself from ``items``, if it is there.

    ``list.remove`` removes the first item the items' own ``__eq__`` calls
    equal, which may be another one.
    """
    for i, item in enumerate(items):
        if item is obj:
            del items[i]
            return
