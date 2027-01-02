"""Field definitions as modal inputs.

Checks one field dict (the shape a form's ``fields`` holds), maps it to the
input that answers it inside a modal, reads the answer that input
submitted, and parses typed text per field type. Every helper takes plain
values, so a form and a modal built from the same field list share one
mapping.
"""

# // ========================================( Modules )======================================== // #


import math
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Dict, FrozenSet, List, Optional

import discord
from discord.ui.select import BaseSelect

from ..utils.guards import (
    _CUSTOM_ID_MAX_CHARS,
    _INPUT_HINT_MAX_CHARS,
    _TEXT_INPUT_MAX_CHARS,
    _check_default_length,
    _is_blank,
    _refuse_misspelled_keys,
    _require_nonempty_str,
)
from ..validation import ValidationResult, _check_validators
from .inputs import CheckboxGroup as CascadeCheckboxGroup
from .inputs import RadioGroup as CascadeRadioGroup
from .inputs import SelectInput
from .inputs import TextInput as CascadeTextInput
from .inputs import _validate_optional_text, _validate_text
from .types import MAX_SELECT_OPTIONS

# The keys a field dict may carry: the fields of ``FormField``, in its order.
_FIELD_KEYS = (
    "id",
    "label",
    "type",
    "required",
    "default",
    "placeholder",
    "min_length",
    "max_length",
    "min_value",
    "max_value",
    "options",
    "max_values",
    "validators",
    "style",
    "group",
    "secret",
    "description",
    "invalid_message",
)

# Discord's cap on the inputs one modal holds.
_DIALOG_MAX_INPUTS = 5

# Field types answered in a modal's text box (a form's Edit modal, or a
# modal from_fields builds) rather than with a control. Integer, float, and
# date share the text box; each answer is parsed by its type on submit.
_MODAL_TYPES = frozenset({"text", "integer", "float", "date"})

# The ones whose text can fail to read as its type.
_PARSED_TYPES = frozenset({"integer", "float", "date"})

# Discord's radio group holds 2 to 10 options and its checkbox group 1 to 10. A
# select outside that range goes into the modal as a dropdown.
_RADIO_OPTIONS = range(2, 11)
_CHECKBOX_OPTIONS = range(1, 11)

# An answer longer than this shows cut, with an ellipsis, wherever the form
# shows it. A text input takes 4000 characters, which is a V2 text display's
# whole cap and four times a V1 embed field's.
_ANSWER_SHOWN_MAX_CHARS = 100


# // ========================================( Field Checks )======================================== // #


_FIELD_TYPES: FrozenSet[str] = frozenset(
    {"text", "integer", "float", "date", "boolean", "select", "multi_select"}
)


def _validate_field_values(label: str, field_id, field_label, field_type) -> None:
    """Check one form field's identity and type, whatever declared it.

    Shared by :class:`FormField` and the raw-dict path. An unknown type
    would render no control, and a missing id would surface only where the
    value is first keyed, so a dict field would fail later and more quietly
    than a ``FormField`` with the same mistake.
    """
    _require_nonempty_str(field_id, f"{label}.id must be a non-empty string (got {field_id!r})")
    _require_nonempty_str(
        field_label,
        f"{label}.label must be a non-empty string (field id={field_id!r}, got {field_label!r})",
    )
    message = (
        f"{label}.type={field_type!r} is not a valid type. "
        f"Valid types: {sorted(_FIELD_TYPES)}. (field id={field_id!r})"
    )
    # An unhashable type would fail inside the membership test.
    if not isinstance(field_type, str):
        raise TypeError(message)
    if field_type not in _FIELD_TYPES:
        raise ValueError(message)


def _validate_field_options(label: str, field_id, field_type, options) -> None:
    """Check a select field's options, whatever declared the field.

    The form reads each option with ``.get``, so a str, a pair, or a
    ``SelectOption`` would raise ``AttributeError`` naming neither the field
    nor the option, and it reads the list on every render, so a generator
    would render once and then come back empty.
    """
    if field_type not in ("select", "multi_select") or options is None:
        return
    if isinstance(options, (str, bytes)) or not isinstance(options, Sequence):
        raise TypeError(
            f"{label}.options must be a list of dicts (field id={field_id!r}), "
            f"got {type(options).__name__}: {options!r:.60}"
        )
    for index, option in enumerate(options):
        if not isinstance(option, dict):
            raise TypeError(
                f"{label}.options[{index}] must be a dict (field id={field_id!r}), "
                f"got {type(option).__name__}: {option!r}\n"
                f"  Fix: pass {{'label': ..., 'value': ...}} per option."
            )
        # "valeu" would store the label, which the value defaults to.
        _refuse_misspelled_keys(
            f"{label}.options[{index}]", option, ("label", "value", "description")
        )
        # Discord refuses an option with no label when the form is sent, and
        # sends a pick back as text, so a non-string value never matches the
        # value the form compares it with.
        for key in ("label", "value"):
            if key == "value" and key not in option:
                continue  # the value defaults to the label
            text = option.get(key)
            # Discord refuses a label of spaces alone as it does an empty one.
            if isinstance(text, str) and text and not (key == "label" and _is_blank(text)):
                continue
            raise (ValueError if isinstance(text, str) else TypeError)(
                f"{label}.options[{index}] {key} must be a non-empty string "
                f"(field id={field_id!r}), got {text!r}\n"
                f"  Fix: pass {{'label': 'Shown text', 'value': 'stored_value'}}; "
                f"'value' defaults to the label."
            )
    # A pick comes back as its value, so two options sharing one cannot be told
    # apart, and Discord refuses a select whose options share a value.
    seen: Dict[Any, Any] = {}
    for option in options:
        value = option.get("value", option.get("label"))
        if value in seen:
            raise ValueError(
                f"{label} options {seen[value]!r} and {option.get('label')!r} share the "
                f"value {value!r} (field id={field_id!r}), so a pick of either reads the same.\n"
                f"  Fix: give each option its own value."
            )
        seen[value] = option.get("label")


def _validate_field_words(label: str, field_id, field_type, description, invalid_message) -> None:
    """Check the words a field shows in a modal: its help line, and its refusal."""
    where = f"{label} (field id={field_id!r})"
    _validate_optional_text(where, "description", description, _INPUT_HINT_MAX_CHARS)
    if invalid_message is None:
        return
    _require_nonempty_str(
        # Spaces alone would show as an empty refusal.
        "" if _is_blank(invalid_message) else invalid_message,
        f"{where} invalid_message must be a non-empty string, got {invalid_message!r}",
    )
    if field_type not in _PARSED_TYPES:
        raise ValueError(
            f"{where} sets invalid_message on a {field_type} field, which refuses no answer of "
            f"its own, so it would never show.\n"
            f"  Fix: leave it out, or give a validator its own message."
        )


def _checked_field(label: str, item: Dict[str, Any]) -> Dict[str, Any]:
    """One field dict, checked, with a missing ``type`` filled to ``"text"``.

    ``label`` names the entry in every refusal (``"MyForm fields[2]"``).
    """
    _refuse_misspelled_keys(label, item, _FIELD_KEYS)
    # A dict with no "type" renders no control at all; FormField
    # defaults type="text", so fill it to match rather than mutate
    # the caller's dict.
    resolved = item if "type" in item else {**item, "type": "text"}
    # The label falls back to the id, as the form reads it.
    _validate_field_values(
        label,
        resolved.get("id"),
        resolved.get("label", resolved.get("id")),
        resolved.get("type"),
    )
    _validate_field_options(
        label,
        resolved.get("id"),
        resolved.get("type"),
        resolved.get("options"),
    )
    _validate_field_words(
        label,
        resolved.get("id"),
        resolved.get("type"),
        resolved.get("description"),
        resolved.get("invalid_message"),
    )
    if resolved.get("validators") is not None:
        checked = _check_validators(
            f"{label} (field id={resolved.get('id')!r})",
            resolved["validators"],
        )
        resolved = {**resolved, "validators": checked}
    return resolved


def _refuse_shared_ids(owner: str, fields: List[Dict[str, Any]]) -> None:
    """Refuse two fields sharing an id.

    A field keeps its value under its id, so a second field with the same
    id would overwrite the first one's value with nothing to show it.
    """
    first: Dict[str, int] = {}
    for index, entry in enumerate(fields):
        if entry["id"] in first:
            raise ValueError(
                f"{owner} fields[{first[entry['id']]}] and fields[{index}] share the "
                f"id {entry['id']!r}; each field keeps its value under its id.\n"
                f"  Fix: give each field its own id."
            )
        first[entry["id"]] = index


# // ========================================( Helpers )======================================== // #


def _option_value(option: Dict[str, Any]):
    """A select option's value: its ``value``, else its label, as ``Dropdown`` reads it."""
    return option.get("value", option.get("label"))


def _fit_label(text: str, room: int) -> str:
    """``text`` in at most ``room`` characters, cut with an ellipsis."""
    if len(text) <= room:
        return text
    return text[: room - 1].rstrip() + "\N{HORIZONTAL ELLIPSIS}"


def _cut_answer(text: str) -> str:
    """``text`` as an answer shows: at most ``_ANSWER_SHOWN_MAX_CHARS``, cut with an ellipsis."""
    return _fit_label(text, _ANSWER_SHOWN_MAX_CHARS)


def _as_typed(text: str, line_cost: int = 0) -> str:
    """``text`` a person typed, cut as an answer and showing its own ``*``, ``_``, and ``#``.

    The cut counts the escapes, and ``line_cost`` more characters for each
    line after the first, so an answer of Markdown characters or of many lines takes no more
    of the message than any other answer.
    """

    def escaped(room: int) -> str:
        # A line at a time: over several, discord.py's escape of a list's dash
        # lands on a blank line before it.
        lines = _fit_label(text, room).split("\n")
        return "\n".join(discord.utils.escape_markdown(line) for line in lines)

    def fits(shown: str) -> bool:
        return len(shown) + line_cost * shown.count("\n") <= _ANSWER_SHOWN_MAX_CHARS

    shown = escaped(_ANSWER_SHOWN_MAX_CHARS)
    if fits(shown):
        return shown
    # The longest cut whose escaped form fits.
    low, high = 1, _ANSWER_SHOWN_MAX_CHARS - 1
    while low < high:
        middle = (low + high + 1) // 2
        if fits(escaped(middle)):
            low = middle
        else:
            high = middle - 1
    return escaped(low)


def _quoted(raw: str) -> str:
    """``raw`` in quotes for an error message the person reads."""
    return discord.utils.escape_markdown(repr(_cut_answer(raw)))


def _dialog_option(option: Dict[str, Any], default: bool) -> Dict[str, Any]:
    return {
        "label": option.get("label"),
        "value": _option_value(option),
        "description": option.get("description"),
        "default": default,
    }


def _number_hint(field: Dict[str, Any]) -> str:
    """The grey text in an empty number box: the range the field takes, else ``0``."""
    low, high = field.get("min_value"), field.get("max_value")
    if low is not None and high is not None:
        hint = f"{low} to {high}"
    elif low is not None:
        hint = f"{low} or more"
    elif high is not None:
        hint = f"{high} or less"
    else:
        return "0"
    # The form's own text, so one past Discord's cap must not refuse the form.
    return hint if len(hint) <= _INPUT_HINT_MAX_CHARS else "0"


def _dialog_input(
    field: Dict[str, Any], current, prefill: Optional[str], key: Optional[str] = None
):
    """The input a field is answered in inside a modal.

    A typed field takes a text box that opens on ``prefill``. The rest show
    ``current``, the answer held for the field: a boolean takes a Yes/No
    radio group, which an optional field may leave blank (a checkbox has no
    blank, so it would answer No for a question left alone), a select a
    radio group, a multi-select a checkbox group, and a select whose options
    those cannot hold a dropdown. ``key``, when given, is the
    input's ``custom_id``; without one the input derives its id from its label.
    """
    ftype = field.get("type", "text")
    label = field.get("label", field.get("id"))
    described = {"description": field.get("description"), "key": key}
    if ftype in _MODAL_TYPES:
        placeholder = field.get("placeholder")
        if placeholder is None:
            if ftype == "date":
                placeholder = "YYYY-MM-DD"
            elif ftype in ("integer", "float"):
                placeholder = _number_hint(field)
        return CascadeTextInput(
            label=label,
            placeholder=placeholder,
            default=prefill,
            required=field.get("required", False),
            min_length=field.get("min_length"),
            max_length=field.get("max_length"),
            style=field.get("style", discord.TextStyle.short),
            **described,
        )
    required = field.get("required", False)
    if ftype == "boolean":
        return CascadeRadioGroup(
            label,
            [
                {"label": "Yes", "value": "yes", "default": current is True},
                {"label": "No", "value": "no", "default": current is False},
            ],
            required=required,
            **described,
        )
    options = field.get("options") or []
    if ftype == "select":
        picked = {current}
        if len(options) in _RADIO_OPTIONS:
            return CascadeRadioGroup(
                label,
                [_dialog_option(o, _option_value(o) in picked) for o in options],
                required=required,
                **described,
            )
        most = 1
    else:
        picked = set(current or [])
        most = field.get("max_values")
        most = len(options) if most is None else min(most, len(options))
        if len(options) in _CHECKBOX_OPTIONS:
            return CascadeCheckboxGroup(
                label,
                [_dialog_option(o, _option_value(o) in picked) for o in options],
                required=required,
                min_values=None if required else 0,
                max_values=most,
                **described,
            )
    return SelectInput(
        label,
        [_dialog_option(o, _option_value(o) in picked) for o in options],
        required=required,
        max_values=most,
        **described,
    )


def _dialog_answer(field: Dict[str, Any], item):
    """What the modal input for a select, multi-select, or boolean field submitted."""
    ftype = field.get("type")
    if ftype == "boolean":
        return {"yes": True, "no": False}.get(item.value)
    if ftype == "multi_select" or isinstance(item, (SelectInput, BaseSelect)):
        picked = list(item.values or [])
    else:
        picked = [] if item.value is None else [item.value]
    if ftype == "multi_select":
        return picked
    return picked[0] if picked else None


def _answer_still_accepted(field: Dict[str, Any], value):
    """Return what of a held answer ``field`` still accepts as it stands now, else ``None``.

    A form's ``update_field()`` keeps an answer only where the changed settings would
    have taken it: picks the options still offer (at most ``max_values``), a
    number or date the field still parses, and text within its length bounds.
    """
    ftype = field.get("type", "text")
    if ftype in ("select", "multi_select"):
        offered = {_option_value(option) for option in field.get("options") or ()}
        if isinstance(value, list):
            if not value:
                # An empty pick is an answer of its own: an optional select cleared.
                return value
            kept = [picked for picked in value if picked in offered]
            most = field.get("max_values")
            if most is not None:
                kept = kept[:most]
            return kept or None
        return value if value in offered else None
    if ftype in ("integer", "float", "date"):
        _, error = _parse_field_value(field, str(value))
        return None if error else value
    if ftype == "text" and isinstance(value, str):
        low, high = field.get("min_length"), field.get("max_length")
        if (low is not None and len(value) < low) or (high is not None and len(value) > high):
            return None
    return value


# YYYY-MM-DD, the one form a date field's hint and refusal name.
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _as_written(raw: str) -> str:
    """``raw`` for ``int()`` or ``float()``, which read ``1_000`` as Python source does."""
    if "_" in raw:
        raise ValueError(raw)
    return raw


def _parse_field_value(field: Dict[str, Any], raw: Optional[str]):
    """Parse what a person typed, as :func:`_read_typed`, refusing it in the field's own words."""
    value, error = _read_typed(field, raw)
    return value, error and (field.get("invalid_message") or error)


def _read_typed(field: Dict[str, Any], raw: Optional[str], *, quote=_quoted):
    """Parse a modal input string per field type.

    Returns ``(parsed_value, error_message_or_None)``. The message quotes what
    was typed through ``quote``, escaped for Discord by default, and leaves a
    ``secret`` field's out, since the panel shows it to everyone. Empty / missing
    inputs yield ``(None, None)`` -- required enforcement lives in
    ``_validate_form`` so the two concerns stay separated.

    For ``type="text"`` the raw string passes through unchanged. Integer
    and float parse via ``int()`` / ``float()``, without the underscores
    Python takes between digits; a parsed number outside
    the ``min_value`` and ``max_value`` field keys is refused with the
    message the field shows. ``date`` takes YYYY-MM-DD alone, where
    :meth:`datetime.date.fromisoformat` reads other forms too from Python
    3.11 on, and stores it back as text so values round-trip through
    persistence without a datetime serializer.
    """
    ftype = field.get("type", "text")
    if raw is None:
        return None, None
    raw = raw.strip()
    if raw == "":
        return None, None

    if ftype == "text":
        return raw, None

    got = "" if field.get("secret") else f", got {quote(raw)}"
    if ftype == "integer":
        try:
            parsed = int(_as_written(raw))
        except ValueError:
            return None, f"Must be a whole number{got}"
        min_v = field.get("min_value")
        max_v = field.get("max_value")
        if min_v is not None and parsed < min_v:
            return None, f"Must be at least {min_v}"
        if max_v is not None and parsed > max_v:
            return None, f"Must be at most {max_v}"
        return parsed, None

    if ftype == "float":
        try:
            parsed = float(_as_written(raw))
        except ValueError:
            return None, f"Must be a number{got}"
        # float() accepts "nan"/"inf", which slip past min/max (nan compares
        # False to everything) and serialize to invalid JSON.
        if not math.isfinite(parsed):
            return None, f"Must be a finite number{got}"
        min_v = field.get("min_value")
        max_v = field.get("max_value")
        if min_v is not None and parsed < min_v:
            return None, f"Must be at least {min_v}"
        if max_v is not None and parsed > max_v:
            return None, f"Must be at most {max_v}"
        return parsed, None

    if ftype == "date":
        from datetime import date as _date

        try:
            if not _ISO_DATE.fullmatch(raw):
                raise ValueError(raw)
            parsed = _date.fromisoformat(raw)
        except ValueError:
            return None, f"Must be a date like 2026-01-31{got}"
        return parsed.isoformat(), None

    # Any other modal-registered type passes through as a raw string.
    return raw, None


# // ========================================( Dialog Checks )======================================== // #


def _validate_modal_field_labels(
    cls_name: str, fields: List[Dict[str, Any]], noun: str = "modal fields"
) -> None:
    """Raise ``ValueError`` if two fields of one Edit modal share a label.

    The edit modal refuses two inputs with one label, since nothing would
    tell their values apart. Catching it at construction names both fields,
    rather than raising on the Edit button's first click.
    """
    seen: Dict[str, Any] = {}
    for field in fields:
        label = str(field.get("label", field.get("id")))
        if label in seen:
            raise ValueError(
                f"{cls_name} has two {noun} with the label {label!r}: "
                f"{seen[label]!r} and {field.get('id')!r}. Give each its own label."
            )
        seen[label] = field.get("id")


def _check_fields_in_dialog(
    cls_name: str,
    fields: List[Dict[str, Any]],
    *,
    too_many: str,
    dialog: str = "the Edit modal",
    noun: str = "modal fields",
) -> None:
    """Refuse fields that cannot all be answered in one modal.

    The wording is the caller's: ``too_many`` is the whole refusal for a
    list past Discord's cap, ``dialog`` names the modal in a field's
    refusal, and ``noun`` names the fields when two share a label.
    """
    if len(fields) > _DIALOG_MAX_INPUTS:
        raise ValueError(too_many)
    for field in fields:
        owner = f"{cls_name} field {field.get('id')!r}"
        # Every field becomes a labelled input, and Discord caps the label.
        _validate_text(owner, "label", field.get("label", field.get("id")))
        if field.get("type") not in ("select", "multi_select"):
            continue
        count = len(field.get("options") or ())
        if not count:
            raise ValueError(
                f"{owner} has no options, so its input in {dialog} would "
                f"offer nothing to pick.\n  Fix: give it options."
            )
        if count > MAX_SELECT_OPTIONS:
            raise ValueError(
                f"{owner} has {count} options, and its dropdown in {dialog} holds "
                f"{MAX_SELECT_OPTIONS}.\n  Fix: trim the options, or split them across two "
                f"fields."
            )
    _validate_modal_field_labels(cls_name, fields, noun)


def _fitting_text(field: Dict[str, Any], value) -> Optional[str]:
    """``value`` as the text a typed field's input opens on, or None for an empty box.

    Discord refuses a modal whose prefilled text falls outside the input's
    length bounds, so a value whose text does not fit opens the box empty.
    """
    if value is None:
        return None
    text = str(value)
    # A field with no maximum of its own still has Discord's.
    high = field.get("max_length")
    try:
        _check_default_length(
            "", text, field.get("min_length"), _TEXT_INPUT_MAX_CHARS if high is None else high
        )
    except ValueError:
        return None
    return text


def _checked_default(owner: str, field: Dict[str, Any]):
    """The value a field's ``default`` puts in ``values``, refused when the
    person could never have entered it.

    A default reaches ``values`` without passing a control or the modal's
    parser, so one the field cannot hold would show as set, satisfy
    ``required``, and reach ``on_submit``: a select default naming no
    option, a boolean default of ``"yes"`` (shown as "Not set"), an integer
    default of ``"abc"``. A typed default is parsed as typed input would be,
    so ``"7"`` on an integer field becomes ``7``; a multi-select default of
    one value becomes a one-item list, the shape a pick gives.
    """
    default = field.get("default")
    ftype = field.get("type")
    where = f"{owner} field {field.get('id')!r}"
    if ftype == "boolean":
        if not isinstance(default, bool):
            raise TypeError(
                f"{where} is a boolean field, so its default must be True or False, "
                f"got {type(default).__name__}: {default!r}"
            )
        return default
    if ftype in ("select", "multi_select"):
        allowed = [_option_value(option) for option in field.get("options") or []]
        if ftype == "select":
            picked, unknown = default, [] if default in allowed else [default]
        else:
            many = isinstance(default, (list, tuple, set, frozenset))
            items = list(default) if many else [default]
            unknown = [value for value in items if value not in allowed]
            # A set has no order; the options' order is the one the control shows.
            picked = (
                [v for v in allowed if v in items]
                if isinstance(default, (set, frozenset))
                else items
            )
        if unknown:
            raise ValueError(
                f"{where} has default {default!r}, but {unknown[0]!r} is not the value "
                f"of any of its options: {allowed!r}\n"
                f"  Fix: use an option's value (its label when it has no 'value')."
            )
        # Discord refuses a select with more options marked default than it takes;
        # a value given twice marks its option once.
        most = field.get("max_values")
        marked = sum(1 for value in allowed if value in picked)
        if ftype == "multi_select" and isinstance(most, int) and marked > most:
            raise ValueError(
                f"{where} has {marked} default values and max_values={most}, and "
                f"Discord refuses a select with more defaults than its max_values.\n"
                f"  Fix: pass at most {most} default value(s), or raise max_values."
            )
        return picked
    if ftype in _MODAL_TYPES:
        # The error reaches a traceback, not Discord, so its quote is plain.
        parsed, error = _read_typed(field, str(default), quote=repr)
        secret = field.get("secret")
        if error is not None:
            given = "a default" if secret else f"default {default!r},"
            raise ValueError(f"{where} has {given} which the field refuses as typed input: {error}")
        # The edit modal shows the parsed value as text, inside these bounds.
        shown = str(parsed)
        same = secret or shown == str(default)
        named = where if same else f"{where} (its default shows as {shown!r})"
        # Refused here, since the modal would open its box empty with nothing said.
        _validate_optional_text(named, "default", shown, _TEXT_INPUT_MAX_CHARS)
        _check_default_length(named, shown, field.get("min_length"), field.get("max_length"))
        return parsed
    return default


# // ========================================( Dialog From Fields )======================================== // #


# What each form-only setting does on a form's panel, which a modal has none of.
_FORM_ONLY_SETTINGS = {
    "group": "a group is a heading on a form's panel",
    "secret": "it masks an answer shown on a form's panel",
}


def _fields_for_dialog(owner: str, fields) -> List[Dict[str, Any]]:
    """The checked field dicts one modal is built from.

    Takes what a form's ``fields=`` takes: dicts, or objects lowered through
    their ``to_dict()`` (``FormField``). Each field faces the form's own
    checks, and the list is refused when one modal cannot hold it or a
    field carries a setting only a form's panel reads.
    """
    if isinstance(fields, (str, bytes, Mapping)) or not isinstance(fields, Iterable):
        raise TypeError(
            f"{owner} fields must be a list of FormField or dict entries "
            f"(got {type(fields).__name__})."
        )
    out: List[Dict[str, Any]] = []
    for item in fields:
        label = f"{owner} fields[{len(out)}]"
        lowered = item if isinstance(item, dict) else getattr(item, "to_dict", lambda: None)()
        if not isinstance(lowered, dict):
            raise TypeError(
                f"{owner} field entries must be FormField or dict (got {type(item).__name__})."
            )
        field = _checked_field(label, lowered)
        field_id = field["id"]
        # The id is the input's custom_id, which Discord caps and refuses blank.
        if _is_blank(field_id) or len(field_id) > _CUSTOM_ID_MAX_CHARS:
            raise ValueError(
                f"{label}.id {field_id!r} cannot name a modal input: the id becomes the "
                f"input's custom_id, which Discord takes at 1 to {_CUSTOM_ID_MAX_CHARS} "
                f"characters, not all of them spaces.\n"
                f'  Fix: use a short id such as "name".'
            )
        for setting, meaning in _FORM_ONLY_SETTINGS.items():
            value = field.get(setting)
            if value is None or value is False:
                continue
            raise ValueError(
                f"{owner} field {field_id!r} sets {setting}={value!r}, which has no meaning "
                f"in a modal: {meaning}.\n"
                f"  Fix: leave {setting} off the fields a modal takes."
            )
        out.append(field)
    if not out:
        raise ValueError(
            f"{owner} got no fields, and Discord refuses a modal with no inputs.\n"
            f"  Fix: pass at least one field."
        )
    _refuse_shared_ids(owner, out)
    _check_fields_in_dialog(
        owner,
        out,
        too_many=(
            f"{owner} puts every field in one modal, which Discord caps at "
            f"{_DIALOG_MAX_INPUTS} inputs, and it was given {len(out)}.\n"
            f"  Fix: pass {_DIALOG_MAX_INPUTS} fields or fewer, or ask the rest in a "
            f"second modal."
        ),
        dialog="the modal",
        noun="fields",
    )
    return out


def _held_pick(field: Dict[str, Any], value):
    """A current answer as a pick field's input can mark it.

    An option value is text, so a select marks nothing for anything else; a
    multi-select takes one value as a list of it and keeps what its options
    still offer. A boolean's input marks only ``True`` or ``False`` as it is.
    """
    ftype = field.get("type")
    if ftype == "boolean":
        return value
    if ftype == "select":
        return value if isinstance(value, str) else None
    many = isinstance(value, (list, tuple, set, frozenset))
    return _answer_still_accepted(field, list(value) if many else [value]) or []


def _dialog_inputs(owner: str, fields: List[Dict[str, Any]], values) -> List[Any]:
    """One input per field, keyed by the field's id and opened on its current answer.

    ``values`` maps a field id to its current answer. A field it leaves out
    opens on its ``default``, which is checked whether or not it is used.
    """
    if values is None:
        values = {}
    elif not isinstance(values, Mapping):
        raise TypeError(
            f"{owner} values must be a mapping of field id to its current answer "
            f"(got {type(values).__name__})."
        )
    known = [field["id"] for field in fields]
    unknown = [key for key in values if key not in known]
    if unknown:
        raise ValueError(
            f"{owner} values names {unknown[0]!r}, which is no field's id; the fields "
            f"are {known!r}.\n"
            f"  Fix: key values by field id."
        )
    inputs: List[Any] = []
    for field in fields:
        field_id = field["id"]
        current = None
        if field.get("default") is not None:
            current = _checked_default(owner, field)
        if field_id in values:
            current = values[field_id]
        if field["type"] in _MODAL_TYPES:
            item = _dialog_input(field, None, _fitting_text(field, current), key=field_id)
        else:
            item = _dialog_input(field, _held_pick(field, current), None, key=field_id)
        inputs.append(item)
    return inputs


def _parsed_answers(fields: Dict[str, Dict[str, Any]], items: Dict[str, Any], values):
    """A modal's submitted answers by field id, parsed as a form stores them.

    ``items`` maps a field id to the component that carries its answer.
    Returns the answers and, per field whose text did not parse, the failed
    :class:`~cascadeui.ValidationResult` list a validator would give.
    """
    parsed = dict(values)
    errors: Dict[str, List[ValidationResult]] = {}
    for field_id, field in fields.items():
        if field["type"] in _MODAL_TYPES:
            value, error = _parse_field_value(field, values.get(field_id))
            if error is not None:
                errors[field_id] = [ValidationResult(False, error)]
                continue
            parsed[field_id] = value
        else:
            parsed[field_id] = _dialog_answer(field, items[field_id])
    return parsed, errors
