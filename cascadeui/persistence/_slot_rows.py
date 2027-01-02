"""
How a saved slot is laid out in the slots table.

A slot holding a dict is stored as a base row (``slot_key`` empty) and one row
per key, so two processes changing different keys of one slot write different
rows. The base row carries the slot's expiry and holds ``{}``, or the entries
whose keys cannot have a row of their own (:func:`_has_row`). Any other value is
the base row alone.
"""

# // ========================================( Modules )======================================== // #


import json
from dataclasses import dataclass
from typing import Any, Optional

from .schema import SLOT_BASE_KEY

# // ========================================( Functions )======================================== // #


# The longest key, in bytes, given a row of its own. PostgreSQL refuses an index
# entry past 2,704 bytes, and the slot's name shares it.
_ROW_KEY_MAX_BYTES = 1024


def _has_row(key: str) -> bool:
    """Whether an entry under ``key`` is stored as a row of its own.

    The empty key names the base row, and a key too long for an index, or with
    a surrogate no encoding takes (text cut inside an emoji), is refused by the
    key column. Those entries stay in the base row, which takes any JSON.
    """
    if key.isascii():
        return 0 < len(key) <= _ROW_KEY_MAX_BYTES
    try:
        return len(key.encode("utf-8")) <= _ROW_KEY_MAX_BYTES
    except UnicodeEncodeError:
        return False


def _rowless(keys: Any) -> list:
    """The keys among ``keys`` (a dict or a set of them) stored in the base row."""
    # Two passes in C over a slot of thousands of plain keys, the usual case.
    if "".join(keys).isascii() and max(map(len, keys), default=0) <= _ROW_KEY_MAX_BYTES:
        return [SLOT_BASE_KEY] if SLOT_BASE_KEY in keys else []
    return [key for key in keys if not _has_row(key)]


def _stored_key(key: Any) -> str:
    """The key as a slot's JSON writes it: ``42`` is stored as ``"42"``."""
    if isinstance(key, str):
        return key
    return next(iter(json.loads(json.dumps({key: None}))))


def _key_head(stored: str) -> str:
    """``stored`` as JSON writes a key, with the separator after it."""
    # json.dumps only escapes quotes, backslashes, control characters, and
    # (ensure_ascii) anything past ASCII; the test is cheaper than the call.
    if stored.isascii() and stored.isprintable() and '"' not in stored and "\\" not in stored:
        return f'"{stored}": '
    return f"{json.dumps(stored)}: "


def _base_text(entries: dict) -> str:
    """The base row's payload for a dict slot whose entries are ``entries``."""
    return "{" + ", ".join(_key_head(key) + entries[key] for key in _rowless(entries)) + "}"


def _entry_texts(value: dict, text: str, before: Any, known: Optional[dict]) -> dict:
    """Each entry of the dict ``value`` as its stored key and JSON text.

    ``text`` is ``json.dumps(value)``. With ``before`` (the slot before the
    change) and ``known`` (the entry texts last stored), an entry equal to its
    old value reuses the stored text, and the result is kept only when the
    texts rebuild ``text`` exactly: ``==`` misses a change such as ``1`` to
    ``True``, which serializes differently. Otherwise every entry is serialized.
    """
    if isinstance(before, dict) and known is not None:
        texts = {}
        parts = []
        missing = object()
        for key, entry in value.items():
            stored = _stored_key(key)
            old = known.get(stored)
            if old is None or before.get(key, missing) != entry:
                old = json.dumps(entry)
            texts[stored] = old
            parts.append(_key_head(stored) + old)
        if "{" + ", ".join(parts) + "}" == text:
            return texts
    return {_stored_key(key): json.dumps(entry) for key, entry in value.items()}


# // ========================================( Class )======================================== // #


@dataclass
class _SlotRecord:
    """What this process last stored or loaded for a slot.

    ``whole`` is the slot's JSON, compared with each change first; ``None``
    with ``base`` ``None`` marks a slot whose base row is to be written
    again (stored under another expiry). ``entries`` holds each entry's
    text for a dict slot, those in its base row included, and is ``None`` for
    a slot that holds no dict.
    """

    whole: Optional[str]
    base: Optional[str]
    entries: Optional[dict]

    def rewritten(self) -> "_SlotRecord":
        """This record with its base row marked to be written again."""
        return _SlotRecord(None, None, self.entries)

    def rewritten_once_changed(self) -> "_SlotRecord":
        """This record with its base row written again at the slot's next change.

        For a slot JSON refused: trying at every action would log the same
        error each time. ``base`` then holds the empty text, which matches no
        slot's JSON.
        """
        return _SlotRecord(None, "", self.entries)
