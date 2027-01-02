# // ========================================( Modules )======================================== // #


import builtins
import difflib
import inspect
import string
from collections.abc import Iterable, Mapping
from typing import Any, Dict, List, Optional, Tuple

import discord

from .deprecation import _in_library

# // ========================================( Functions )======================================== // #


def _pairs_in_order(value: Any, *, owner: str, param: str) -> List[Tuple[Any, Any]]:
    """Resolve a ``{key: value}`` argument to its pairs in order, repeated keys kept.

    For a builder that renders each pair rather than looking one up by
    key, where a key repeated by data (two players with one display name)
    is two entries, not a mistake.

    Raises:
        TypeError: The value is neither a mapping nor a sequence of pairs.
    """
    if hasattr(value, "items"):
        return list(value.items())
    try:
        # Text iterates, and an empty str would read as no pairs at all.
        if isinstance(value, (str, bytes, bytearray)):
            raise TypeError
        return [(key, item) for key, item in value]
    except (TypeError, ValueError):
        raise TypeError(
            f"{owner} {param} must be a mapping of {{key: value}}, or a sequence "
            f"of (key, value) pairs; got {type(value).__name__}: {value!r}"
        ) from None


def normalize_mapping(value: Any, *, owner: str, param: str) -> Dict[Any, Any]:
    """Resolve a ``{key: value}`` argument, absorbing the pair-sequence form.

    Several builders take a mapping of label to callback or label to text.
    A sequence of two-item pairs is the same data in the order the caller
    wrote it, and reads naturally enough that it is a common first guess;
    left alone it fails on ``.items()`` with an ``AttributeError`` naming a
    method rather than a parameter. The pair form is unambiguous, so it is
    converted rather than refused. Pairs that repeat a key are not a
    mapping: building one would keep the last and drop the others unseen,
    so they are refused.

    Any mapping passes through untouched, not only ``dict``: the builders
    have always accepted one, and narrowing to a concrete type here would
    reject every ``Mapping`` subclass that works today.

    Args:
        value: The caller's argument.
        owner: Builder or class name for the error message.
        param: Parameter name for the error message.

    Returns:
        The mapping itself, or a new ``dict`` built from a pair sequence.

    Raises:
        TypeError: The value is neither a mapping nor a sequence of pairs.
        ValueError: The pairs repeat a key.
    """
    if hasattr(value, "items"):
        return value
    pairs = _pairs_in_order(value, owner=owner, param=param)
    try:
        mapping = dict(pairs)
    except TypeError:
        raise TypeError(
            f"{owner} {param} must be a mapping of {{key: value}}, or a sequence "
            f"of (key, value) pairs; got {type(value).__name__}: {value!r}"
        ) from None
    if len(mapping) != len(pairs):
        repeated = []
        seen = set()
        for key, _ in pairs:
            if key in seen and key not in repeated:
                repeated.append(key)
            seen.add(key)
        raise ValueError(
            f"{owner} {param} repeats the key {', '.join(map(repr, repeated))}; as a "
            f"mapping it would keep only the last.\n  Fix: give each pair its own key."
        )
    return mapping


def _refuse_misspelled_keys(
    label: str, entry: Mapping[Any, Any], known, *, keep_suffixed: bool = False
) -> None:
    """Refuse a key that misspells a key the library reads.

    A mapping the library reads by key keeps keys of its own, so an unknown
    key is left alone, but one a letter or two off a read key is a typo that
    would be ignored: a ``"validate"`` step or field would run no check, a
    ``"requried"`` field would be optional, and a theme's ``"accent_color"``
    would leave the default accent.
    ``known`` is the keys the library reads: for the forms with a typed
    twin, the dataclass's fields, since the typed form refuses the same
    mistake (``unexpected keyword argument``).

    With ``keep_suffixed``, a read key followed by ``_`` and more
    (``"primary_color_dark"``) is a key of the caller's own: a theme keeps
    variants of its colours, which score as close as a typo.
    """
    # A plural is compared as its singular too: "validate" is one letter off
    # "validator" and too far from "validators".
    read_keys = set(known)
    spellings = {read.removesuffix("s"): read for read in known} | {read: read for read in known}
    for key in entry:
        if not isinstance(key, str) or key in read_keys:
            continue
        if keep_suffixed and any(key.startswith(f"{read}_") for read in read_keys):
            continue
        close = difflib.get_close_matches(key, spellings, n=1, cutoff=0.8)
        if close:
            raise TypeError(
                f"{label} has the key {key!r}, which is not read. Did you mean "
                f"{spellings[close[0]]!r}?\n  Fix: rename it to {spellings[close[0]]!r}."
            )


def coerce_colour(value: Any, *, owner: str, param: str) -> Optional[discord.Colour]:
    """Resolve a colour argument to ``discord.Colour``, absorbing the int form.

    discord.py coerces an ``int`` in ``Embed.colour``'s setter but stores one
    verbatim on ``Container.accent_colour``, so the same hex literal that
    themes a V1 embed leaves a bare ``int`` on a V2 container and every
    reader downstream has to handle both types. Coercing at the boundary
    keeps one type in the tree.

    ``Colour`` itself range-checks nothing: ``Colour(True)`` serializes as
    ``true`` and an out-of-range int as a number Discord rejects, both
    surfacing as an HTTP 400 far from the literal that caused it.

    Args:
        value: ``None``, a ``discord.Colour``, or a 24-bit ``int``.
        owner: Builder or class name for the error message.
        param: Parameter name for the error message.

    Returns:
        ``None``, or the value as a ``discord.Colour``.

    Raises:
        TypeError: The value is neither a ``Colour`` nor an ``int``.
        ValueError: The int falls outside Discord's 24-bit colour range.
    """
    if value is None or isinstance(value, discord.Colour):
        return value
    # bool is an int subclass, so True would otherwise become Colour(1).
    if isinstance(value, int) and not isinstance(value, bool):
        if not 0 <= value <= 0xFFFFFF:
            raise ValueError(
                f"{owner} {param} must be between 0x000000 and 0xFFFFFF; got {value:#x}"
            )
        return discord.Colour(value)
    raise TypeError(
        f"{owner} {param} must be a discord.Colour or an int; "
        f"got {type(value).__name__}: {value!r}"
    )


def _checked_permissions(owner: str, value: Any) -> None:
    """Refuse a ``required_permissions`` that is not ``None`` or a non-empty ``discord.Permissions``.

    A name such as ``"manage_guild"`` would fail only at the first click, comparing
    ``Permissions`` with a str, and an empty ``Permissions()`` is held by
    everyone, so it would read as a rule while admitting every click.
    """
    if value is None:
        return
    if not isinstance(value, discord.Permissions):
        raise TypeError(
            f"{owner} must be a discord.Permissions or None, got {type(value).__name__} {value!r}\n"
            f"  Fix: required_permissions = discord.Permissions(manage_guild=True)"
        )
    if not value.value:
        raise ValueError(
            f"{owner} names no permission, so every click would pass it\n"
            f"  Fix: name one, discord.Permissions(manage_guild=True), or use None for no rule."
        )


def _holds_permissions(interaction: Any, required: Any) -> bool:
    """Whether the person behind ``interaction`` holds every permission in ``required``.

    Reads ``interaction.permissions``, what Discord resolved for them in that
    channel, as discord.py's ``has_permissions`` does: empty in a direct
    message, and right where a user installed the bot and the server's roles
    are not cached (``Member.guild_permissions`` misses them there).
    """
    held = getattr(interaction, "permissions", None)
    return isinstance(held, discord.Permissions) and required <= held


def _missing_permissions(interaction: Any, required: Any) -> Any:
    """The permissions in ``required`` the person behind ``interaction`` does not hold."""
    held = getattr(interaction, "permissions", None)
    held_value = held.value if isinstance(held, discord.Permissions) else 0
    return discord.Permissions(required.value & ~held_value)


# Each permission as Discord's role settings name it, the name a member looks for
# there: discord.py's attribute names differ for many ("moderate_members" is
# "Timeout Members"). Read from the settings screen, 2026-12-06.
_PERMISSION_LABELS = {
    # General Server Permissions
    "read_messages": "View Channels",
    "manage_channels": "Manage Channels",
    "manage_roles": "Manage Roles",
    "create_expressions": "Create Expressions",
    "manage_expressions": "Manage Expressions",
    "view_audit_log": "View Audit Log",
    "view_guild_insights": "View Server Insights",
    "manage_webhooks": "Manage Webhooks",
    "manage_guild": "Manage Server",
    # Membership Permissions
    "create_instant_invite": "Create Invite",
    "change_nickname": "Change Nickname",
    "manage_nicknames": "Manage Nicknames",
    "kick_members": "Kick, Approve, and Reject Members",
    "ban_members": "Ban Members",
    "moderate_members": "Timeout Members",
    # Text Channel Permissions
    "send_messages": "Send Messages and Create Posts",
    "send_messages_in_threads": "Send Messages in Threads and Posts",
    "create_public_threads": "Create Public Threads",
    "create_private_threads": "Create Private Threads",
    "embed_links": "Embed Links",
    "attach_files": "Attach Files",
    "add_reactions": "Add Reactions",
    "external_emojis": "Use External Emoji",
    "external_stickers": "Use External Stickers",
    "mention_everyone": "Mention @everyone, @here, and All Roles",
    "manage_messages": "Manage Messages",
    "pin_messages": "Pin Messages",
    "bypass_slowmode": "Bypass Slowmode",
    "manage_threads": "Manage Threads and Posts",
    "read_message_history": "Read Message History",
    "send_tts_messages": "Send Text-to-Speech Messages",
    "send_voice_messages": "Send Voice Messages",
    "send_polls": "Create Polls",
    # Voice Channel Permissions
    "connect": "Connect",
    "speak": "Speak",
    "stream": "Video",
    "use_soundboard": "Use Soundboard",
    "use_external_sounds": "Use External Sounds",
    "use_voice_activation": "Use Voice Activity",
    "priority_speaker": "Priority Speaker",
    "mute_members": "Mute Members",
    "deafen_members": "Deafen Members",
    "move_members": "Move Members",
    "set_voice_channel_status": "Set Voice Channel Status",
    # Apps Permissions
    "use_application_commands": "Use Application Commands",
    "use_embedded_activities": "Use Activities",
    "use_external_apps": "Use External Apps",
    # Stage Channel Permissions
    "request_to_speak": "Request to Speak",
    # Events Permissions
    "create_events": "Create Events",
    "manage_events": "Manage Events",
    # Advanced Permissions
    "administrator": "Administrator",
}


def _permission_phrase(missing: Any) -> str:
    """Name ``missing`` for a person, as Discord's role settings name each permission.

    ``"the **Timeout Members** permission"``, ``"the **Ban Members** and
    **Manage Server** permissions"``: each name in bold, so one with commas of
    its own ("Kick, Approve, and Reject Members") reads as one name. A
    permission the settings do not list is named from discord.py's attribute,
    ``guild`` read as ``server``, and a bit discord.py has no attribute for
    (a permission Discord added before discord.py named it) by its position.
    """
    names = [
        _PERMISSION_LABELS.get(name) or name.replace("_", " ").replace("guild", "server").title()
        for name, held in missing
        if held
    ]
    unnamed = missing.value & ~discord.Permissions.all().value
    names += [
        f"Unnamed Permission (bit {bit})"
        for bit in range(unnamed.bit_length())
        if unnamed >> bit & 1
    ]
    names = [f"**{name}**" for name in names]
    if len(names) == 1:
        return f"the {names[0]} permission"
    return f"the {', '.join(names[:-1])} and {names[-1]} permissions"


def _refuse_no_modal(modal: Any) -> None:
    """Refuse a modal class, or a value that is no modal, where a built one is opened."""
    if isinstance(modal, type) or not hasattr(modal, "__dict__"):
        given = f"the class {modal.__name__}" if isinstance(modal, type) else repr(modal)
        raise TypeError(f"open_modal: modal must be a built Modal, got {given}")


def _check_message_text(where: str, value: Any) -> None:
    """Refuse a message attribute with no text of its own, such as an embed or a number.

    Sent as it is, one reaches the person as its ``repr``. An object that
    defines ``__str__`` passes, so a lazily translated string keeps working.
    """
    if value is None or isinstance(value, str):
        return
    if type(value).__str__ is object.__str__ or isinstance(value, (bytes, bytearray)):
        raise TypeError(f"{where} must be a str or None, got {type(value).__name__}")


def _check_format_template(where: str, value: Any, sample: dict) -> None:
    """Refuse a ``str.format`` template that would fail when rendered with ``sample``'s names.

    Checked where the template is declared rather than inside a click, where
    a typo'd placeholder raises a bare ``KeyError`` naming neither the
    attribute nor the fix. ``str.format`` reports four exception types for
    the four ways a template can be wrong, so the catch is broad on purpose.
    """
    if value is None:
        return
    if not isinstance(value, str):
        raise TypeError(f"{where} must be a str or None, got {type(value).__name__}")
    try:
        value.format(**sample)
    except Exception as exc:
        allowed = ", ".join("{" + key + "}" for key in sample)
        raise ValueError(
            f"{where} is not a valid format template ({type(exc).__name__}: {exc}). "
            f"Valid placeholders: {allowed}."
        ) from exc


def _checked_timeout(owner: Any, value: Any, *, subject: Optional[str] = None) -> Any:
    """Return ``value`` as a timeout for ``owner``, or raise naming it.

    ``owner`` is the class or function the value is given to, and the errors
    name ``owner.timeout`` unless ``subject`` says how the caller passed it
    (a function takes it as a keyword, not an attribute). Two timers read
    it: discord.py's for a view or modal it stores, the library's for a view
    it does not. NaN never times a modal out and times a view out at once on
    one interpreter and stops the event loop on another, a negative number
    ends either at once, and a string fails only once the message or modal is
    sent. A persistent view never times out, so it takes ``None`` or ``0``
    only.
    """
    if value is None:
        return value
    subject = subject or f"{owner.__name__}.timeout"
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise TypeError(
            f"{subject} must be a number of seconds or None, "
            f"got {type(value).__name__} {value!r}"
        )
    # NaN compares false to everything.
    if value != value or value < 0:
        raise ValueError(
            f"{subject} must be a non-negative number of seconds or None, got {value!r}"
        )
    if value and getattr(owner, "_persistent", False):
        raise ValueError(
            f"{owner.__name__} is a persistent view, which never times out, so its timeout "
            f"must be None or 0, got {value!r}.\n  Fix: remove the timeout; exit() closes the panel."
        )
    return value


def _class_declarations(cls: type, root: type) -> Dict[str, Any]:
    """The names ``cls`` declares: its class body's, and its own plain mixins'.

    A plain mixin (``class Panel(Defaults, StatefulLayoutView)``) gives ``cls``
    the values attribute lookup reads from it, so the checks a class runs when
    it is defined read them too. As in attribute lookup, the first class in the
    MRO that names an attribute decides it, so a mixin listed after the base is
    read only for names the library leaves undeclared. Classes an ancestor
    ``root`` class already had, which its own definition checked, and library,
    discord.py, and built-in classes, whose values are not the user's, are left
    out.
    """
    checked: set = set()
    for base in cls.__mro__[1:]:
        if issubclass(base, root):
            checked.update(base.__mro__)
    declared: Dict[str, Any] = {}
    seen: set = set()
    for klass in cls.__mro__:
        module = klass.__module__
        own = klass is cls or not (
            klass in checked
            or _in_library(module)
            or module.split(".")[0] == "discord"
            or getattr(builtins, klass.__qualname__, None) is klass
        )
        for name, value in vars(klass).items():
            if name not in seen:
                seen.add(name)
                if own:
                    declared[name] = value
    return declared


def _require_int(value: Any, message: str, *, minimum: int, maximum: Optional[int] = None) -> None:
    """Refuse ``value`` with ``message`` unless it is an int in ``minimum..maximum``.

    ``TypeError`` for anything that is not an int, a bool included (``True``
    is an int to Python and a mistake here), and ``ValueError`` for an int
    outside the range. Both carry the same message, which states the whole
    requirement.
    """
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(message)
    if value < minimum or (maximum is not None and value > maximum):
        raise ValueError(message)


def _called_too_soon(value: Any) -> str:
    """The Fix line for a coroutine or async generator given where its function belongs, else ``""``.

    ``builder=self.build_step()`` hands over what an ``async def`` returned
    instead of the method (an async generator, when its body has a
    ``yield``). A coroutine is closed here, so it does not also warn "was
    never awaited" when it is collected; an async generator never started
    warns nothing.
    """
    if inspect.iscoroutine(value):
        value.close()
    elif not inspect.isasyncgen(value):
        return ""
    name = getattr(value, "__name__", None) or "the function"
    return f"\n  Fix: pass {name} without the () after it; the library calls it."


def _require_callable(where: str, value: Any, *, optional: bool = False) -> None:
    """Refuse a ``value`` the library will call that cannot be called.

    The signature checks read an uncallable value as unreadable and let it
    through, so this runs before them. ``optional`` lets ``None`` pass.
    """
    if callable(value) or (optional and value is None):
        return
    fix = _called_too_soon(value) or "\n  Fix: pass a function, or a method without calling it."
    raise TypeError(f"{where} must be callable, got {type(value).__name__}{fix}")


def _any_of(choices: List[str]) -> str:
    """``choices`` as a Fix line offers them: ``"a"``, ``"a, or b"``, ``"a, b, or c"``.

    Each choice is a clause, so the comma keeps the last one from reading as
    part of the one before it.
    """
    if len(choices) == 1:
        return choices[0]
    return f"{', '.join(choices[:-1])}, or {choices[-1]}"


def _require_nonempty_str(value: Any, message: str) -> None:
    """Refuse ``value`` with ``message`` unless it is a non-empty str.

    ``TypeError`` for anything that is not a str and ``ValueError`` for the
    empty one, with the same message.
    """
    if not isinstance(value, str):
        raise TypeError(message)
    if not value:
        raise ValueError(message)


def _require_custom_id(custom_id: Any, owner: str) -> None:
    """Refuse a ``custom_id`` that is neither ``None`` nor a str.

    discord.py refuses one on a button or a select, but a modal stores it,
    and the submission, which carries the id as text, is then discarded as
    unknown. Every builder calls this before it measures or suffixes the
    id: a measured int would raise ``len()``'s message naming nothing, and
    a suffixed one would ship as ``"5_confirm"``.
    """
    if custom_id is not None and not isinstance(custom_id, str):
        raise TypeError(
            f"{owner}: custom_id must be a str, got {type(custom_id).__name__}: {custom_id!r}"
        )


class _Unset:
    """Stands for an argument left out where None is a value a caller can pass.

    Prints as ``...`` (discord.py's ``MISSING`` does too), so ``help()`` and a
    signature show ``selected: Any = ...`` as the API reference writes it.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "..."


_UNSET: Any = _Unset()


# Discord's limits that more than one module checks, each written once.
# discord.py refuses some of them itself when an item is added (ActionRow
# width, V1 rows, gallery items); the rest it stores unchecked, and a value
# past one constructs cleanly and fails only at HTTP send.
# custom_id, for components and modals alike.
_CUSTOM_ID_MAX_CHARS = 100
# A TextDisplay's content.
_TEXTDISPLAY_MAX_CHARS = 4000
# A select option's label, value, and description, each.
_OPTION_TEXT_MAX_CHARS = 100
# A button's label.
_BUTTON_LABEL_MAX_CHARS = 80


def _check_button_label(where: str, label: Any) -> None:
    """Refuse a button label longer than Discord takes, naming where it was set.

    discord.py stores any length, and the pre-flight walk refuses it at the
    send naming only the button's path in the tree.
    """
    if isinstance(label, str) and len(label) > _BUTTON_LABEL_MAX_CHARS:
        raise ValueError(
            f"{where} is {len(label)} characters, over Discord's "
            f"{_BUTTON_LABEL_MAX_CHARS}-character cap for a button label.\n"
            f"  Fix: shorten it to {_BUTTON_LABEL_MAX_CHARS} characters or fewer."
        )


def _is_blank(text: Any) -> bool:
    """Whether ``text`` is a str Discord reads as empty: nothing, or ASCII whitespace alone.

    Discord refuses text of spaces alone, so it trims before it checks, and
    every common trim removes spaces, tabs, and line breaks. Whether it also
    removes the wider Unicode spaces (no-break, em, ideographic) depends on
    which trim it uses, and those are the characters people choose on purpose
    as invisible text, so they are left for Discord to judge.
    """
    return isinstance(text, str) and not text.strip(string.whitespace)


def _emoji_refusal(emoji: Any) -> Optional[str]:
    """Why Discord refuses ``emoji`` on a component, or ``None`` when it may be sent.

    The emoji is read as discord.py sends it: a string is a custom emoji only
    when ``PartialEmoji.from_str`` finds an id of 13 to 20 digits, and is
    otherwise sent whole as a unicode name. Discord refuses a name that is
    empty or plain text with HTTP 400 ("emoji.name: Invalid emoji"). Every
    unicode emoji carries a character outside ASCII, so the text test never
    refuses one. A well-formed id that names no emoji, and a symbol that is
    not an emoji, are left for Discord to judge.
    """
    if emoji is None:
        return None
    parsed = discord.PartialEmoji.from_str(emoji) if isinstance(emoji, str) else emoji
    if getattr(parsed, "id", None) is not None:
        return None
    name = getattr(parsed, "name", None)
    if not isinstance(name, str):
        return None
    if _is_blank(name):
        return "is empty"
    if not name.isascii():
        return None
    if any(c in "<>:" for c in name):
        return "is a custom emoji written wrong (its id needs 13 to 20 digits)"
    if any(c.isalpha() for c in name):
        return "is a word, not an emoji"
    return None


def _check_emoji(where: str, emoji: Any) -> None:
    """Refuse an emoji Discord would refuse on the component ``where`` names."""
    reason = _emoji_refusal(emoji)
    if reason is not None:
        # A refused emoji has no id, so its name is what the caller wrote;
        # discord.py prints an empty PartialEmoji as "_".
        name = getattr(emoji, "name", None)
        shown = emoji if isinstance(emoji, str) else name if isinstance(name, str) else str(emoji)
        raise ValueError(
            f"{where}: emoji {shown!r} {reason}, and Discord refuses the component.\n"
            f"  Fix: pass a unicode emoji, a custom emoji as <:name:id> with its full id, "
            f"or a discord.Emoji; leave emoji out for none."
        )


# Items in one MediaGallery.
_MEDIA_GALLERY_MAX_ITEMS = 10
# A modal's title and an input's label.
_MODAL_TEXT_MAX_CHARS = 45
# Buttons in one ActionRow.
_ACTION_ROW_MAX_ITEMS = 5
# Component rows in one V1 message (a V2 message has only its 40-component cap).
_MESSAGE_MAX_ROWS = 5
# A select's min_values (0 up to this) and max_values (1 up to this).
_SELECT_VALUES_MAX = 25
# Embeds on one message.
_MESSAGE_MAX_EMBEDS = 10
# A message's content.
_MESSAGE_CONTENT_MAX_CHARS = 2000
# A text input's value, its default included, and the most its length bounds ask.
_TEXT_INPUT_MAX_CHARS = 4000
# A text input's placeholder and an input's description.
_INPUT_HINT_MAX_CHARS = 100
# A select's placeholder.
_SELECT_PLACEHOLDER_MAX = 150
# A media reference to a file uploaded with the message, the only kind
# Discord's File component takes.
_ATTACHMENT_SCHEME = "attachment://"


def _check_select_values(owner: str, low: Any, high: Any) -> None:
    """Refuse a select's ``min_values`` / ``max_values`` that Discord would not take.

    Each must be an int (``TypeError`` otherwise, a bool included),
    ``min_values`` from 0 to 25 and ``max_values`` from 1 to 25, with the
    minimum at or below the maximum (``ValueError``). discord.py's constructor
    stores both unchecked, and Discord refuses the send.
    """
    for name, value, floor in (("min_values", low, 0), ("max_values", high, 1)):
        message = (
            f"{owner}: {name} must be an int from {floor} to {_SELECT_VALUES_MAX}, "
            f"got {value!r}."
        )
        _require_int(value, message, minimum=floor, maximum=_SELECT_VALUES_MAX)
    if low > high:
        raise ValueError(
            f"{owner}: min_values={low} is above max_values={high}, so no pick can "
            f"satisfy it.\n  Fix: set min_values at or below max_values."
        )


def _check_custom_id_length(custom_id: Optional[str], owner: str) -> Optional[str]:
    """Refuse a ``custom_id`` that is not a str or is past Discord's cap.

    For an id used as given, with no suffix appended: a builder that emits
    one control, and ``Modal``. Builders that compose ids check the
    composed result instead.
    """
    _require_custom_id(custom_id, owner)
    if custom_id is not None and len(custom_id) > _CUSTOM_ID_MAX_CHARS:
        raise ValueError(
            f"{owner}: custom_id {custom_id!r} is {len(custom_id)} characters, over "
            f"Discord's {_CUSTOM_ID_MAX_CHARS}-character cap.\n"
            f"  Fix: shorten custom_id to at most {_CUSTOM_ID_MAX_CHARS} "
            f"characters."
        )
    return custom_id


def _check_modal_text(where: str, name: str, value: Any, cap: int, *, needed: bool = False) -> None:
    """Refuse a modal text past ``cap``, or empty where Discord needs one; other values pass."""
    if not isinstance(value, str):
        return
    if needed and not value:
        raise ValueError(
            f"{where}: {name} is empty, and Discord refuses the modal.\n"
            f"  Fix: give it some text."
        )
    if len(value) > cap:
        raise ValueError(
            f"{where}: {name} is {len(value)} characters, over Discord's {cap}-character "
            f"cap, and Discord refuses the modal.\n"
            f"  Fix: shorten it to {cap} characters or fewer."
        )


def _check_default_length(where: str, default: Any, low: Any, high: Any) -> None:
    """Refuse a text input's prefilled text outside its length bounds.

    discord.py stores both unchecked, and Discord refuses the modal when it
    opens, in front of the person who clicked. An empty default is not sent
    at all, so it passes; a bound that is not an int is left to its own check.
    """
    if not isinstance(default, str) or not default:
        return
    length = len(default)
    counted = f"{length} character{'' if length == 1 else 's'}"
    # A bool is an int to isinstance() and no length; type() keeps it out.
    high = high if type(high) is int else None
    low = low if type(low) is int else None
    if high is not None and length > high:
        raise ValueError(
            f"{where}: default is {counted}, longer than max_length={high}, "
            f"and Discord refuses the modal when it opens.\n"
            f"  Fix: shorten the default, or raise max_length."
        )
    if low is not None and length < low:
        raise ValueError(
            f"{where}: default is {counted}, shorter than min_length={low}, "
            f"and Discord refuses the modal when it opens.\n"
            f"  Fix: lengthen the default, lower min_length, or leave the default out."
        )


def _check_text_total(where: str, items: Iterable, *, holder: str, fix: str) -> None:
    """Refuse text displays that together pass Discord's cap on one ``holder``.

    ``holder`` is what they share, a message or a modal. Discord sums them and
    refuses the whole with a 400 that names no component. The sum is
    discord.py's ``content_length()``: ``TextDisplay`` content alone.
    """
    from ..components.types import MAX_MESSAGE_CHARACTERS

    sizes = [
        len(item.content)
        for item in items
        if isinstance(item, discord.ui.TextDisplay) and isinstance(item.content, str)
    ]
    total = sum(sizes)
    if total <= MAX_MESSAGE_CHARACTERS:
        return
    displays = "one text display" if len(sizes) == 1 else f"{len(sizes)} text displays"
    raise ValueError(
        f"{where} holds {total} characters across {displays}, "
        f"{total - MAX_MESSAGE_CHARACTERS} over the {MAX_MESSAGE_CHARACTERS} Discord takes "
        f"in one {holder}.\n"
        f"  Fix: {fix}"
    )


def _check_modal_item(where: str, item: Any) -> None:
    """Refuse one modal item Discord would refuse; :func:`_check_modal_items` lists what is checked."""
    from discord.ui.select import BaseSelect

    from ..components.types import MAX_SELECT_OPTIONS

    inner = item
    if isinstance(item, discord.ui.Label):
        _check_modal_text(where, "text", item.text, _MODAL_TEXT_MAX_CHARS, needed=True)
        _check_modal_text(where, "description", item.description, _INPUT_HINT_MAX_CHARS)
        inner = item.component
        if isinstance(inner, BaseSelect) and inner.disabled is True:
            raise ValueError(
                f"{where}: the select is disabled, and Discord refuses a disabled "
                f"select in a modal.\n"
                f"  Fix: leave it enabled, or leave it out of the modal."
            )
    _check_modal_text(where, "custom_id", getattr(inner, "custom_id", None), _CUSTOM_ID_MAX_CHARS)
    if isinstance(inner, discord.ui.TextInput):
        # The payload, since a raw text input's label property warns as deprecated.
        sent = inner.to_component_dict()
        _check_modal_text(where, "label", sent.get("label"), _MODAL_TEXT_MAX_CHARS)
        _check_modal_text(where, "placeholder", sent.get("placeholder"), _INPUT_HINT_MAX_CHARS)
        _check_modal_text(where, "value", sent.get("value"), _TEXT_INPUT_MAX_CHARS)
        _check_default_length(
            where, sent.get("value"), sent.get("min_length"), sent.get("max_length")
        )
    elif isinstance(inner, BaseSelect):
        _check_modal_text(where, "placeholder", inner.placeholder, _SELECT_PLACEHOLDER_MAX)
        low, high = inner.min_values, inner.max_values
        marked = len(getattr(inner, "default_values", ()))
        if marked and type(low) is type(high) is int and not low <= marked <= high:
            raise ValueError(
                f"{where}: the select starts with {marked} default value(s), and Discord "
                f"takes from min_values={low} to max_values={high}.\n"
                f"  Fix: pass {low if low == high else f'{low} to {high}'} default value(s), or "
                f"change the bounds."
            )
        if isinstance(inner, discord.ui.Select):
            if not 1 <= len(inner.options) <= MAX_SELECT_OPTIONS:
                raise ValueError(
                    f"{where}: the select has {len(inner.options)} options, and "
                    f"Discord takes 1 to {MAX_SELECT_OPTIONS}.\n"
                    f"  Fix: give it between 1 and {MAX_SELECT_OPTIONS} options."
                )
            for number, option in enumerate(inner.options):
                for name in ("label", "value", "description"):
                    _check_modal_text(
                        f"{where} option {number}",
                        name,
                        getattr(option, name, None),
                        _OPTION_TEXT_MAX_CHARS,
                    )
                _check_emoji(f"{where} option {number}", getattr(option, "emoji", None))
    elif isinstance(inner, discord.ui.TextDisplay):
        _check_modal_text(where, "content", inner.content, _TEXTDISPLAY_MAX_CHARS, needed=True)


def _check_modal_items(modal: discord.ui.Modal) -> None:
    """Refuse a modal that Discord would refuse when it opens, naming the item.

    discord.py stores a raw item's text and options unchecked, and Discord
    answers the open with a 400 in front of the person who clicked. The
    library's own inputs check the same caps when they are built. Checked:
    the title, a ``Label``'s text and description, a text input's label,
    placeholder, and value, a select's placeholder, options, option text,
    and how many defaults a role, channel, or member select starts with, a
    select disabled inside a ``Label``, a ``TextDisplay``'s content,
    the text of them all together, and each ``custom_id``. A type not named
    here passes.
    """
    title = f"Modal {modal.title!r}"
    _check_modal_text(title, "title", modal.title, _MODAL_TEXT_MAX_CHARS, needed=True)
    # A modal filed under a non-str id opens, and its submission never arrives.
    _require_custom_id(modal.custom_id, title)
    _check_modal_text(title, "custom_id", modal.custom_id, _CUSTOM_ID_MAX_CHARS)
    for index, item in enumerate(modal.children):
        inner = item.component if isinstance(item, discord.ui.Label) else item
        kind = "" if inner is item else "Label > "
        _check_modal_item(f"{title} item {index} ({kind}{type(inner).__name__})", item)
    _check_text_total(
        title,
        modal.walk_children(),
        holder="modal",
        fix="shorten the text, or show part of it on the message the modal opens from.",
    )


def _items_of(value: Any, message: str) -> list:
    """Return ``value`` read into a list, refusing it with ``message`` as ``TypeError``.

    Refused: anything that is not iterable, and a str or bytes, which is
    iterable one character at a time, so each character would become an
    entry. Only the ``iter()`` call is guarded, so a ``TypeError`` raised
    inside a generator's own body passes through unchanged.
    """
    if isinstance(value, (str, bytes)):
        raise TypeError(message)
    try:
        iterator = iter(value)
    except TypeError:
        raise TypeError(message) from None
    return list(iterator)


def _as_frame_items(value: Any, owner: str, hook: str, *, takes: Optional[str] = None) -> list:
    """Normalize a frame hook's or a V2 builder's return into a component list.

    The frame hooks (a leaderboard's and a menu's ``build_header`` and
    ``build_footer``, the leaderboard's ``build_title``, the wizard's
    ``build_progress_header``) and the V2 tab and step builders accept
    ``None`` (nothing), a single V2 component, or a list, tuple, or generator
    of them. A builder's text alone is a ``card()`` before it reaches here
    (``components.patterns.v2._builder_items``). A mapping is refused rather than iterated, since iterating it
    yields its keys. Bare strings wrap in ``TextDisplay``, matching
    ``card()``'s forgiveness, and blank text (:func:`_is_blank`), which
    Discord refuses to show, is nothing, as ``None`` is. Anything else raises
    ``TypeError`` naming the hook, or opening with ``takes`` for a value that
    is an argument and no hook's return.
    """
    if value is None:
        return []
    if isinstance(value, (discord.ui.Item, str)):
        items = [value]
    elif isinstance(value, Iterable) and not isinstance(value, (bytes, Mapping)):
        items = list(value)
    else:
        items = [value]
    resolved = [
        discord.ui.TextDisplay(item) if isinstance(item, str) else item
        for item in items
        if not _is_blank(item)
    ]
    for item in resolved:
        if not isinstance(item, discord.ui.Item):
            raise TypeError(
                f"{takes or f'{owner}.{hook}() must return'} V2 components or strings, "
                f"got {type(item).__name__}\n"
                f"  Fix: {'pass' if takes else 'return'} card(...), TextDisplay(...), or a list of them."
            )
    return resolved


def _as_embed_body(value: Any, owner: str, hook: str) -> dict:
    """The edit keywords a V1 wizard step's or tab's builder return gives.

    A V1 step or tab is its embed, so the builder returns a ``discord.Embed``,
    a list or tuple of them, or ``None`` (the embed is removed). discord.py
    reads ``embed=`` only when it builds the request, where any other value
    fails naming neither the builder nor its step. Text is refused rather than
    sent as content: an edit keeps the content it does not name, so a text step
    would stay on screen above the next step's embed.
    """
    if value is None or isinstance(value, discord.Embed):
        return {"embed": value}
    if isinstance(value, (list, tuple)) and all(isinstance(item, discord.Embed) for item in value):
        if len(value) > _MESSAGE_MAX_EMBEDS:
            raise ValueError(
                f"{owner}.{hook}() returned {len(value)} embeds; Discord shows at most "
                f"{_MESSAGE_MAX_EMBEDS} on a message.\n  Fix: return at most "
                f"{_MESSAGE_MAX_EMBEDS}."
            )
        return {"embeds": list(value)}
    raise TypeError(
        f"{owner}.{hook}() must return a discord.Embed, a list of them, or None, "
        f"got {type(value).__name__}: {value!r:.60}\n"
        f"  Fix: put text in an Embed's description, or use the V2 view, whose builders "
        f"return components."
    )
