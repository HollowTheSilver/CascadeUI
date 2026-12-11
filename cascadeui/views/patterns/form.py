# // ========================================( Modules )======================================== // #


import hashlib
import logging
import math
from typing import Any, ClassVar, Dict, List, Optional

import discord
from discord import Interaction
from discord.ui import ActionRow

from ...components.base import StatefulButton, StatefulSelect, run_unless_repeat
from ...components.inputs import CheckboxGroup as CascadeCheckboxGroup
from ...components.inputs import Modal as CascadeModal
from ...components.inputs import RadioGroup as CascadeRadioGroup
from ...components.inputs import TextInput as CascadeTextInput
from ...components.inputs import _validate_optional_text, _validate_text
from ...components.patterns.v2 import (
    _ALERT_STYLES,
    Choice,
    action_section,
    card,
    choice_row,
    divider,
    toggle_section,
)
from ...components.types import MAX_MESSAGE_COMPONENTS, MAX_SELECT_OPTIONS, EmojiInput
from ...utils.guards import (
    _ACTION_ROW_MAX_ITEMS,
    _BUTTON_LABEL_MAX_CHARS,
    _CUSTOM_ID_MAX_CHARS,
    _MESSAGE_CONTENT_MAX_CHARS,
    _MESSAGE_MAX_ROWS,
    _MODAL_TEXT_MAX_CHARS,
    _TEXT_INPUT_MAX_CHARS,
    _check_default_length,
    _is_blank,
    _refuse_misspelled_keys,
)
from ...utils.hooks import await_maybe
from ...utils.identity import _added, _same_items
from ...utils.tasks import _destroyed
from .._sending import _preload_nav_embed
from ..base import RenderOutcome, _library_load, _StatefulMixin
from ..layout import StatefulLayoutView, _fits_first, _room_beside, count_components
from ..view import StatefulView
from .types import _FIELD_KEYS, FormSchema, _normalize_fields

logger = logging.getLogger(__name__)

# Discord hard limit on TextInput items per Modal. Forms with more than this
# many modal-rendered fields (``"text"``, ``"integer"``, ``"float"``,
# ``"date"``) raise ``ValueError`` at construction so the failure surfaces
# at definition time rather than on first click.
MAX_TEXT_FIELDS = 5


# Escaped asterisk for required-field markers in TextDisplay and embed
# field names. Unescaped ``*`` in Discord markdown triggers italics when
# multiple markers appear on adjacent lines.
_REQUIRED_MARKER = " \\*"

# Field types that render through the shared form modal rather than as
# inline components. Integer / float / date ride the same TextInput tray
# as "text"; the submit callback parses each value per type before
# writing to ``form.values``.
_MODAL_TYPES = frozenset({"text", "integer", "float", "date"})

# Discord's radio group holds 2 to 10 options and its checkbox group 1 to 10. A
# select outside that range goes into the dialog as a dropdown.
_RADIO_OPTIONS = range(2, 11)
_CHECKBOX_OPTIONS = range(1, 11)

# An answer longer than this shows cut, with an ellipsis, wherever the form
# shows it. A text input takes 4000 characters, which is a V2 text display's
# whole cap and four times a V1 embed field's.
_ANSWER_SHOWN_MAX_CHARS = 100
_EMBED_FIELD_MAX_CHARS = 1024

# The ids of controls that published forms did not have join their parts with
# ":", which an id kept from those forms never holds after its "form" prefix.
# A part that holds ":", starts with "#", or runs past this length is given as
# "#" and a code of its text, so no field id or option value can make two of
# these controls share an id or pass Discord's 100 characters.
_ID_PART_MAX_CHARS = 40

# The dense card's yes/no buttons, to a row: each label carries its field's
# name and answer, which five to a row would squeeze.
_DENSE_ROW_BUTTONS = 3

# The second fix a refusal names when the form and build_extra_items() do not fit.
_FORM_SPLIT = "split the fields across a WizardLayoutView or two forms"

# Settings that change which controls a form draws, so set_class_attribute()
# checks the form can draw them before one lands.
_DRAW_SETTINGS = frozenset({"auto_exit_button", "fields_in_modal"})


# // ========================================( Module Helpers )======================================== // #


def _v1_rows(owner: str, field_rows: List[tuple], buttons: List[tuple]) -> List[tuple]:
    """Where a ``FormView``'s controls go, as ``(row, items)``; raises when they do not fit.

    Each field's controls take a row of their own, then the buttons take
    the rows after them and share the last row once all five are used.
    Whether a form fits depends on what shares that row, so the whole
    layout is planned before anything is added.
    """
    placed = []
    widths: List[int] = []
    for field_id, items in field_rows:
        if len(widths) == _MESSAGE_MAX_ROWS:
            raise ValueError(
                f"{owner} field {field_id!r} does not fit: a V1 form "
                f"has {_MESSAGE_MAX_ROWS} component rows, and each select or boolean field "
                f"takes one. Use fewer select and boolean fields, or a V2 "
                f"FormLayoutView, which holds more."
            )
        placed.append((len(widths), items))
        widths.append(sum(item.width for item in items))
    for name, button in buttons:
        if len(widths) < _MESSAGE_MAX_ROWS:
            placed.append((len(widths), [button]))
            widths.append(button.width)
        elif widths[-1] + button.width <= _ACTION_ROW_MAX_ITEMS:
            placed.append((len(widths) - 1, [button]))
            widths[-1] += button.width
        else:
            raise ValueError(
                f"{owner}'s {name} button does not fit: its select "
                f"and boolean fields take all {_MESSAGE_MAX_ROWS} component rows, and the "
                f"last has no room beside it. Use fewer select and boolean "
                f"fields, or a V2 FormLayoutView, which holds more."
            )
    return placed


def _first_without_room(widths: List[int], items) -> Optional[Any]:
    """The first of ``items`` no row has room for, placing the rest into ``widths``.

    The rule discord.py's ``View.add_item`` lays a V1 item out by: on the row
    it names, else on the first row with room. Only ``row`` and ``width`` are
    read, so a check leaves the items as they are.
    """
    for item in items:
        if item.row is not None:
            if widths[item.row] + item.width > _ACTION_ROW_MAX_ITEMS:
                return item
            widths[item.row] += item.width
            continue
        row = next(
            (n for n, used in enumerate(widths) if used + item.width <= _ACTION_ROW_MAX_ITEMS),
            None,
        )
        if row is None:
            return item
        widths[row] += item.width
    return None


def _collect_modal_fields(fields: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return fields whose ``type`` renders through the shared form modal."""
    return [f for f in fields if f.get("type") in _MODAL_TYPES]


def _validate_modal_field_count(
    cls_name: str, fields: List[Dict[str, Any]], group: Optional[str] = None
) -> None:
    """Raise ``ValueError`` if one Edit dialog's ``fields`` pass ``MAX_TEXT_FIELDS``.

    ``group`` names the group whose Edit button opens them, when a form
    opens one dialog per group.
    """
    count = len(fields)
    if count > MAX_TEXT_FIELDS:
        where = "" if group is None else f" in group {group!r}"
        raise ValueError(
            f"{cls_name} defines {count} modal fields (text/integer/float/date){where}, "
            f"but Discord modals allow at most {MAX_TEXT_FIELDS} text inputs per modal."
        )


def _validate_modal_field_labels(cls_name: str, fields: List[Dict[str, Any]]) -> None:
    """Raise ``ValueError`` if two fields of one Edit dialog share a label.

    The edit modal refuses two inputs with one label, since nothing would
    tell their values apart. Catching it at construction names both fields,
    rather than raising on the Edit button's first click.
    """
    seen: Dict[str, Any] = {}
    for field in fields:
        label = str(field.get("label", field.get("id")))
        if label in seen:
            raise ValueError(
                f"{cls_name} has two modal fields with the label {label!r}: "
                f"{seen[label]!r} and {field.get('id')!r}. Give each its own label."
            )
        seen[label] = field.get("id")


def _resolve_modal_edit_label(override: Optional[str], modal_fields: List[Dict[str, Any]]) -> str:
    """Resolve the grouped modal-edit button label.

    Precedence: explicit override -> singular ``"Edit {label}"`` when
    exactly one modal field exists -> ``"Edit Text Fields"`` when every
    modal field is ``type="text"`` -> ``"Edit Fields"`` for mixed or
    purely typed forms.
    """
    if override is not None:
        return override
    if len(modal_fields) == 1:
        only = modal_fields[0]
        singular = f"Edit {only.get('label', only.get('id'))}"
        # Doubles as the modal title, which Discord caps at 45. A long
        # field label would otherwise compose a title the caller never
        # typed and cannot see, so fall back to the generic form rather
        # than failing the modal open.
        if len(singular) <= _MODAL_TEXT_MAX_CHARS:
            return singular
        return "Edit Fields"
    if all(f.get("type") == "text" for f in modal_fields):
        return "Edit Text Fields"
    return "Edit Fields"


def _option_value(option: Dict[str, Any]):
    """A select option's value: its ``value``, else its label, as ``Dropdown`` reads it."""
    return option.get("value", option.get("label"))


def _id_part(text: str) -> str:
    """``text`` as one ``:``-joined part of a control id, or ``#`` and a code of it."""
    if text and len(text) <= _ID_PART_MAX_CHARS and ":" not in text and text[0] != "#":
        return text
    return "#" + hashlib.blake2b(text.encode("utf-8"), digest_size=6).hexdigest()


def _toggle_id(field_id: str) -> str:
    """The id of a V2 form's yes/no toggle for ``field_id``, in either card."""
    return f"form:toggle:{_id_part(field_id)}"


def _fit_label(text: str, room: int) -> str:
    """``text`` in at most ``room`` characters, cut with an ellipsis."""
    if len(text) <= room:
        return text
    return text[: room - 1].rstrip() + "\N{HORIZONTAL ELLIPSIS}"


def _cut_answer(text: str) -> str:
    """``text`` as an answer shows: at most ``_ANSWER_SHOWN_MAX_CHARS``, cut with an ellipsis."""
    return _fit_label(text, _ANSWER_SHOWN_MAX_CHARS)


def _shows_as_buttons(field: Dict[str, Any]) -> bool:
    """Whether a V2 form draws a select field as a row of buttons.

    A button has no description line and a shorter label than an option, so
    a select that needs either keeps its dropdown, as does one with more
    options than a row holds.
    """
    options = field.get("options") or []
    return (
        field.get("type") == "select"
        and 1 <= len(options) <= _ACTION_ROW_MAX_ITEMS
        and not any(option.get("description") for option in options)
        and all(len(option.get("label", "")) <= _BUTTON_LABEL_MAX_CHARS for option in options)
    )


def _embed_field_values(lines: List[str]) -> List[str]:
    """``lines`` joined into embed field values within Discord's 1024 characters each.

    A value breaks between lines; a single line past the cap is cut with an
    ellipsis. The V1 form shows a group in one field, and ten long answers
    under 45-character labels come to 1500 characters.
    """
    values: List[str] = []
    current = ""
    for line in lines:
        if len(line) > _EMBED_FIELD_MAX_CHARS:
            line = line[: _EMBED_FIELD_MAX_CHARS - 1].rstrip() + "\N{HORIZONTAL ELLIPSIS}"
        joined = f"{current}\n{line}" if current else line
        if current and len(joined) > _EMBED_FIELD_MAX_CHARS:
            values.append(current)
            joined = line
        current = joined
    values.append(current)
    return values


def _title_fits(text) -> bool:
    """Whether ``text`` can stand as a dialog's title."""
    return isinstance(text, str) and not _is_blank(text) and len(text) <= _MODAL_TEXT_MAX_CHARS


def _check_fields_in_modal(cls_name: str, fields: List[Dict[str, Any]]) -> None:
    """Refuse a form whose fields cannot all be answered in one dialog."""
    if len(fields) > MAX_TEXT_FIELDS:
        raise ValueError(
            f"{cls_name}.fields_in_modal puts every field in the Edit dialog, which "
            f"Discord caps at {MAX_TEXT_FIELDS} inputs, and the form has {len(fields)}.\n"
            f"  Fix: leave fields_in_modal off, or split the form."
        )
    for field in fields:
        owner = f"{cls_name} field {field.get('id')!r}"
        # Every field becomes a labelled input, and Discord caps the label.
        _validate_text(owner, "label", field.get("label", field.get("id")))
        if field.get("type") not in ("select", "multi_select"):
            continue
        count = len(field.get("options") or ())
        if not count:
            raise ValueError(
                f"{owner} has no options, so its input in the Edit dialog would "
                f"offer nothing to pick.\n  Fix: give it options."
            )
        if count > MAX_SELECT_OPTIONS:
            raise ValueError(
                f"{owner} has {count} options, and its dropdown in the Edit dialog holds "
                f"{MAX_SELECT_OPTIONS}.\n  Fix: trim the options, or split them across two "
                f"fields."
            )
    _validate_modal_field_labels(cls_name, fields)


def _changed(old, new) -> bool:
    """Whether a field's new value differs from its old one (no picks reads as none)."""
    if isinstance(new, list):
        return list(old or []) != new
    return old != new


def _dialog_option(option: Dict[str, Any], default: bool) -> Dict[str, Any]:
    return {
        "label": option.get("label"),
        "value": _option_value(option),
        "description": option.get("description"),
        "default": default,
    }


def _dialog_input(form, field: Dict[str, Any]):
    """The input a field is answered in inside the Edit dialog.

    A typed field takes a text box. With ``fields_in_modal`` the rest come
    too: a boolean takes a Yes/No radio group, which an optional field may
    leave blank (a checkbox has no blank, so it would answer No for a
    question left alone), a select a radio group, a multi-select a checkbox
    group, and a select whose options those cannot hold a dropdown inside a
    label.
    """
    ftype = field.get("type", "text")
    label = field.get("label", field.get("id"))
    if ftype in _MODAL_TYPES:
        placeholder = field.get("placeholder")
        if placeholder is None:
            if ftype == "date":
                placeholder = "YYYY-MM-DD"
            elif ftype in ("integer", "float"):
                placeholder = "0"
        return CascadeTextInput(
            label=label,
            placeholder=placeholder,
            default=_prefill_text(form, field),
            required=field.get("required", False),
            min_length=field.get("min_length"),
            max_length=field.get("max_length"),
            style=field.get("style", discord.TextStyle.short),
        )
    current = form.values.get(field.get("id"))
    required = field.get("required", False)
    if ftype == "boolean":
        return CascadeRadioGroup(
            label,
            [
                {"label": "Yes", "value": "yes", "default": current is True},
                {"label": "No", "value": "no", "default": current is False},
            ],
            required=required,
        )
    options = field.get("options") or []
    if ftype == "select":
        picked = {current}
        if len(options) in _RADIO_OPTIONS:
            return CascadeRadioGroup(
                label,
                [_dialog_option(o, _option_value(o) in picked) for o in options],
                required=required,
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
            )
    select = discord.ui.Select(
        options=[
            discord.SelectOption(
                label=o.get("label"),
                value=_option_value(o),
                description=o.get("description"),
                default=_option_value(o) in picked,
            )
            for o in options
        ],
        min_values=1 if required else 0,
        max_values=most,
        required=required,
    )
    return discord.ui.Label(text=label, component=select)


def _dialog_answer(field: Dict[str, Any], item):
    """What the dialog input for a select, multi-select, or boolean field submitted."""
    ftype = field.get("type")
    if ftype == "boolean":
        return {"yes": True, "no": False}.get(item.value)
    if isinstance(item, discord.ui.Label):
        picked = list(item.component.values or [])
    elif ftype == "multi_select":
        picked = list(item.values or [])
    else:
        picked = [] if item.value is None else [item.value]
    if ftype == "multi_select":
        return picked
    return picked[0] if picked else None


def _answer_still_accepted(field: Dict[str, Any], value):
    """Return what of a held answer ``field`` still accepts as it stands now, else ``None``.

    ``update_field()`` keeps an answer only where the changed settings would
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


def _parse_field_value(field: Dict[str, Any], raw: Optional[str]):
    """Parse a modal input string per field type.

    Returns ``(parsed_value, error_message_or_None)``. Empty / missing
    inputs yield ``(None, None)`` -- required enforcement lives in
    ``_validate_form`` so the two concerns stay separated.

    For ``type="text"`` the raw string passes through unchanged. Integer
    and float parse via ``int()`` / ``float()``; a parsed number outside
    the ``min_value`` and ``max_value`` field keys is refused with the
    message the field shows. ``date`` uses
    :meth:`datetime.date.fromisoformat` (YYYY-MM-DD) and stores the
    canonical ISO string back so values round-trip through persistence
    without a datetime serializer.
    """
    ftype = field.get("type", "text")
    if raw is None:
        return None, None
    raw = raw.strip()
    if raw == "":
        return None, None

    if ftype == "text":
        return raw, None

    if ftype == "integer":
        try:
            parsed = int(raw)
        except ValueError:
            return None, f"Must be a whole number, got {_cut_answer(raw)!r}."
        min_v = field.get("min_value")
        max_v = field.get("max_value")
        if min_v is not None and parsed < min_v:
            return None, f"Must be at least {min_v}."
        if max_v is not None and parsed > max_v:
            return None, f"Must be at most {max_v}."
        return parsed, None

    if ftype == "float":
        try:
            parsed = float(raw)
        except ValueError:
            return None, f"Must be a number, got {_cut_answer(raw)!r}."
        # float() accepts "nan"/"inf", which slip past min/max (nan compares
        # False to everything) and serialize to invalid JSON.
        if not math.isfinite(parsed):
            return None, f"Must be a finite number, got {_cut_answer(raw)!r}."
        min_v = field.get("min_value")
        max_v = field.get("max_value")
        if min_v is not None and parsed < min_v:
            return None, f"Must be at least {min_v}."
        if max_v is not None and parsed > max_v:
            return None, f"Must be at most {max_v}."
        return parsed, None

    if ftype == "date":
        from datetime import date as _date

        try:
            parsed = _date.fromisoformat(raw)
        except ValueError:
            return None, f"Must be YYYY-MM-DD, got {_cut_answer(raw)!r}."
        return parsed.isoformat(), None

    # Any other modal-registered type passes through as a raw string.
    return raw, None


def _checked_default(cls_name: str, field: Dict[str, Any]):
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
    where = f"{cls_name} field {field.get('id')!r}"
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
        parsed, error = _parse_field_value(field, str(default))
        if error is not None:
            raise ValueError(
                f"{where} has default {default!r}, which the field refuses as typed input: {error}"
            )
        # The edit dialog shows the parsed value as text, inside these bounds.
        shown = str(parsed)
        named = where if shown == str(default) else f"{where} (its default shows as {shown!r})"
        # The edit dialog would refuse it on the click; the prefill opens empty instead.
        _validate_optional_text(named, "default", shown, _TEXT_INPUT_MAX_CHARS)
        _check_default_length(named, shown, field.get("min_length"), field.get("max_length"))
        return parsed
    return default


def _prefill_text(form, field: Dict[str, Any]) -> Optional[str]:
    """The text a modal field's edit dialog opens on, or None for an empty box.

    A draft that did not parse comes first, then the text the field was last
    answered with while it still parses to the stored value ("0042" for 42),
    then the stored value as text. Discord refuses a dialog whose prefilled
    text falls outside the input's length bounds, so a value whose text does
    not fit (one set from code, say) opens the box empty.
    """
    fid = field.get("id")
    if fid in form._raw_drafts:
        return form._raw_drafts[fid]
    value = form.values.get(fid, field.get("default"))
    if value is None:
        return None
    typed = form._typed.get(fid)
    if typed is not None:
        parsed, error = _parse_field_value(field, typed)
        if error is None and type(parsed) is type(value) and parsed == value:
            return typed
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


def _build_form_modal(
    form, title: str, fields: Optional[List[Dict[str, Any]]] = None
) -> CascadeModal:
    """Build the edit dialog: one input per field in ``fields``.

    ``fields`` defaults to every typed field (text, integer, float, date),
    each answered in a ``TextInput``; ``fields_in_modal`` passes them all,
    and :func:`_dialog_input` picks each one's input.

    On submit, each typed input's raw string is parsed per its declared type.
    Successful parses write the parsed value into ``form.values``; parse
    failures write the raw string instead so the next modal open shows
    what the user typed, then repopulate ``_field_errors`` so the error
    surfaces inline on the form body. A pick writes what it submitted, and
    a choice left blank writes ``None``.

    The modal dispatches ``MODAL_SUBMITTED`` with ``view_id=form.id`` so
    devtools and user-registered hooks see the event; the undo middleware
    already skips ``MODAL_SUBMITTED``, so form-edit hops do not pollute
    the undo stack.

    Validators declared on individual fields run in this callback against
    the fields that parsed, and their errors merge with the parse errors, so
    one submit surfaces every mistake. A field that failed to parse shows its
    parse error and is skipped by its validators here.
    """
    dialog_fields = _collect_modal_fields(form.fields) if fields is None else list(fields)
    field_by_id: Dict[Any, Dict[str, Any]] = {f.get("id"): f for f in dialog_fields}
    inputs: List[Any] = []
    # (input, field id), in the dialog's order.
    answered_by: List[tuple] = []
    field_validators: Dict[Any, List] = {}

    for field in dialog_fields:
        field_id = field.get("id")
        item = _dialog_input(form, field)
        answered_by.append((item, field_id))
        inputs.append(item)
        validators = field.get("validators")
        if validators:
            field_validators[field_id] = validators

    async def on_modal_submit(interaction: Interaction, values: Dict[str, Any]) -> None:
        changes: List[tuple] = []
        parse_errors: Dict[Any, List[str]] = {}

        # The fields as they stand now: update_field() can change one while the
        # dialog is open, and an answer the change refuses is not stored.
        current = {f.get("id"): f for f in form.fields}
        for item, field_id in answered_by:
            field = current.get(field_id, field_by_id[field_id])
            old_value = form.values.get(field_id)
            if field.get("type", "text") not in _MODAL_TYPES:
                picked = _dialog_answer(field, item)
                if picked is not None:
                    picked = _answer_still_accepted(field, picked)
                    if picked is None:
                        continue
                form.values[field_id] = picked
                if _changed(old_value, picked):
                    changes.append((field_id, old_value, picked))
                continue
            raw = item.value
            parsed, parse_error = _parse_field_value(field, raw)
            if parse_error is not None:
                # Hold the raw text in _raw_drafts, not values: the next modal
                # open prefills what the user typed, but values keeps the last
                # valid value rather than a string in a typed field.
                form._raw_drafts[field_id] = raw
                parse_errors[field_id] = [parse_error]
                continue
            form._raw_drafts.pop(field_id, None)
            form._typed[field_id] = raw
            form.values[field_id] = parsed
            if old_value != parsed:
                changes.append((field_id, old_value, parsed))

        # The errors of the fields this dialog holds are recomputed below, so
        # theirs and the form-level summary clear; any other field's error
        # stays, since the dialog did not touch that field.
        for fid in field_by_id:
            form._field_errors.pop(fid, None)
        form._form_error = None

        for field_id, old_value, new_value in changes:
            await form._call_hook_safe(form.on_field_changed, field_id, old_value, new_value)

        # Parse and validator errors surface together, so one submit shows every
        # mistake. A field that failed to parse keeps its last valid value, not
        # what was typed, so its validators do not run; its parse error is the
        # one it shows.
        field_errors: Dict[Any, List[str]] = dict(parse_errors)

        to_validate = {
            fid: validators
            for fid, validators in field_validators.items()
            if fid not in parse_errors
        }
        if to_validate:
            from ...validation import validate_fields

            field_defs = [
                {
                    "id": fid,
                    "validators": fv,
                    "required": field_by_id[fid].get("required", False),
                }
                for fid, fv in to_validate.items()
            ]
            errors = await validate_fields(form.values, field_defs)
            for fid, errs in errors.items():
                field_errors.setdefault(fid, []).extend(e.message for e in errs)

        if field_errors:
            # Merge, not replace: an error cleared above stays gone, and one
            # left standing for a field outside the dialog is kept.
            form._field_errors.update(field_errors)
            await form._update_form_display()
            return

        await form._update_form_display()

    modal = CascadeModal(
        title=title,
        inputs=inputs,
        callback=on_modal_submit,
        view_id=form.id,
    )
    # Carry the form's configured backstop onto the modal instance; the value is
    # validated on the form subclass via _ACK_DELAY_ATTRS before it lands here.
    modal.auto_defer_delay = form.text_edit_modal_auto_defer_delay
    return modal


# // ========================================( Shared Mixin )======================================== // #


class _BaseFormMixin:
    """Version-agnostic form logic shared by ``FormView`` and ``FormLayoutView``.

    Holds the ``__init__`` body, the ``on_submit`` default hook, the
    text-edit button triple, the grouped-modal opener, the validation
    pipeline, and the state-driven refresh entry point. V1 and V2
    subclasses supply only the control-construction and display paths
    that genuinely differ between component systems.

    Internal. Not exported. The public hierarchy
    (``FormView`` / ``FormLayoutView``) is unchanged.
    """

    _SYNC_HOOKS: ClassVar[tuple] = ("build_extra_items",)

    text_edit_button_label: ClassVar[Optional[str]] = None
    text_edit_button_emoji: ClassVar[EmojiInput] = "\u270f\ufe0f"
    text_edit_button_style: ClassVar[discord.ButtonStyle] = discord.ButtonStyle.secondary
    # The pattern builds its text-edit modal internally, so this is the only
    # surface a subclass has to raise that modal's ack backstop for a slow
    # async field validator. Must stay under Discord's 3s ack deadline.
    text_edit_modal_auto_defer_delay: ClassVar[float] = 2.5
    # _clicks_received when the last Submit settled, and how many are running.
    _submit_mark: int = 0
    _submitting: int = 0
    _BUTTON_STYLE_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._BUTTON_STYLE_ATTRS,
        "text_edit_button_style",
    )
    _STR_OR_NONE_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._STR_OR_NONE_ATTRS,
        "text_edit_button_label",
    )
    _EMOJI_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._EMOJI_ATTRS,
        "text_edit_button_emoji",
    )
    # Adds the library's Exit button, kept through every re-render.
    auto_exit_button: ClassVar[bool] = False
    # Answers every field in the Edit dialog: the panel lists the answers with
    # one Edit and one Submit button. Discord's dialog holds five inputs.
    fields_in_modal: ClassVar[bool] = False
    _BOOL_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._BOOL_ATTRS,
        "auto_exit_button",
        "fields_in_modal",
    )
    _HOOK_CALLS: ClassVar[dict] = {"on_field_changed": "field_name, old, new"}
    _ACK_DELAY_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._ACK_DELAY_ATTRS,
        "text_edit_modal_auto_defer_delay",
    )

    def __init__(
        self,
        *args,
        title="Form",
        fields=None,
        schema: Optional[FormSchema] = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)

        self.title = title
        self.fields = _normalize_fields(fields, schema, type(self).__name__)
        self._keep_for_rebuild("fields", fields, list(self.fields))
        # Seed declared defaults so a field with a ``default`` starts filled:
        # the display shows it, the required-check counts it, and select
        # defaults render.
        self.values = {}
        for field in self.fields:
            if field.get("default") is not None:
                seeded = _checked_default(type(self).__name__, field)
                if seeded is not None:
                    self.values[field["id"]] = seeded

        # Raw text a modal field failed to parse, held apart from ``values``
        # so ``values`` only ever carries parsed values. The next modal open
        # prefills from here; ``values`` keeps the field's last valid value.
        self._raw_drafts: Dict[str, str] = {}
        # The text each modal field was last answered with, which the edit
        # dialog reopens on while it still parses to the stored value: a
        # parse can change the text ("0042" stores 42), and the stored
        # value's own text may no longer fit the field's length bounds.
        self._typed: Dict[str, str] = {}
        # What update_field() changed, by field id, carried across a pop so
        # the rebuilt form offers what this one did.
        self._field_changes: Dict[str, Dict[str, Any]] = {}

        # Inline validation error state. ``_field_errors`` maps field id
        # to list[str]; ``_form_error`` holds a form-level message used
        # for "complete all required fields" style errors. Both are
        # cleared on any field change and repopulated on submit failure.
        self._field_errors: Dict[str, List[str]] = {}
        self._form_error: Optional[str] = None

        self._check_drawable()

        self._extra_items: List = []
        # The form is drawn at its smallest while build_extra_items() runs, so
        # the hook's items find room, then drawn again once their share of the
        # message is known.
        self._extras_unknown = True
        try:
            self._build_form()
            # Anything build_extra_items() adds is put back after every rebuild of
            # the controls.
            pre_extra = list(self.children)
            self._run_extras_hook("the form's own controls", _FORM_SPLIT)
            self._extra_items = _added(self.children, pre_extra)
        finally:
            self._extras_unknown = False
        self._draw_with_extras(pre_extra)
        # Stamped here as well as by the control builder, which an override may skip.
        self._controls_built_for = self._control_inputs()

    @classmethod
    def _validate_str_or_none(cls, name: str, value) -> None:
        # The label is also the edit modal's title, so a label a button takes but a
        # modal title does not would raise when the Edit button is clicked, and an
        # empty one would raise from Modal naming its title. Checked before the base's
        # 80-character button cap, which would name the wrong limit.
        if name == "text_edit_button_label" and isinstance(value, str):
            if not value:
                raise ValueError(
                    f"{cls.__name__}.text_edit_button_label is empty; it is also the edit "
                    f"modal's title, which Discord refuses blank.\n"
                    f"  Fix: give it text, or None for the default label."
                )
            if len(value) > _MODAL_TEXT_MAX_CHARS:
                raise ValueError(
                    f"{cls.__name__}.text_edit_button_label is {len(value)} characters; it is "
                    f"also the edit modal's title, which Discord caps at {_MODAL_TEXT_MAX_CHARS}."
                )
        super()._validate_str_or_none(name, value)

    def _check_edit_dialog(self, *, every_field: bool) -> None:
        """Build the Edit dialog once, so a field it cannot hold raises where it is declared.

        The dialog is built when its button is clicked, so a field its inputs
        refuse (a placeholder past Discord's cap, min_length above max_length,
        more fields than the dialog holds) would otherwise raise in front of
        the person who clicked.
        """
        if every_field:
            _check_fields_in_modal(type(self).__name__, self.fields)
            if self.fields:
                _build_form_modal(self, self._dialog_title(), self.fields)
            return
        for title, _, dialog_fields in self._edit_dialogs():
            _build_form_modal(self, title, dialog_fields)

    def _draw_with_extras(self, built: list) -> None:
        """Draw the form again now that ``build_extra_items()`` has added its items.

        ``built`` is the tree :meth:`_build_form` left.
        """

    def _check_drawable(self) -> None:
        """Refuse a form its fields and settings cannot draw.

        The constructor runs these, and :meth:`set_class_attribute` runs them
        with a setting's new value before it lands.
        """
        if self.fields_in_modal:
            # Its refusal names the attribute, so it comes before the count's.
            _check_fields_in_modal(type(self).__name__, self.fields)
        for _, group, dialog_fields in self._edit_dialogs():
            _validate_modal_field_count(type(self).__name__, dialog_fields, group)
            _validate_modal_field_labels(type(self).__name__, dialog_fields)
        self._check_edit_dialog(every_field=self.fields_in_modal)
        self._check_control_ids()

    def _check_fits(self) -> None:
        """Refuse a form too big for one message, as each version lays it out."""

    def _drawn_ids(self) -> List[tuple]:
        """Each ``(custom_id, what draws it)`` the form can draw under an id published forms used.

        Those ids join the field id to ``form_``, so a field id can make one
        equal another (a select named ``submit`` and the Submit button). Ids
        new in this layout cannot meet them: see ``_ID_PART_MAX_CHARS``.
        """
        drawn = []
        if not self.fields_in_modal:
            for field in self.fields:
                if field.get("type") in ("select", "multi_select"):
                    drawn.append((f"form_{field['id']}", f"field {field['id']!r}"))
        if self.fields if self.fields_in_modal else _collect_modal_fields(self.fields):
            drawn.append(("form_edit_text", "the Edit button"))
        drawn.append(("form_submit", "the Submit button"))
        if self.auto_exit_button:
            drawn.append(("form_exit", "the Exit button"))
        return drawn

    def _check_control_ids(self) -> None:
        """Refuse a field whose control would share its id with another control, or pass 100 characters.

        Discord refuses the whole message for either, at send, naming
        neither field.
        """
        owners: Dict[str, str] = {}
        for custom_id, owner in self._drawn_ids():
            if len(custom_id) > _CUSTOM_ID_MAX_CHARS:
                raise ValueError(
                    f"{type(self).__name__}: {owner} draws its control with the custom_id "
                    f"{custom_id!r}, {len(custom_id)} characters, and Discord takes "
                    f"{_CUSTOM_ID_MAX_CHARS}.\n  Fix: give the field a shorter id."
                )
            if custom_id in owners:
                both = owners[custom_id].startswith("field") and owner.startswith("field")
                fields = "one of the fields" if both else "the field"
                raise ValueError(
                    f"{type(self).__name__}: {owners[custom_id]} and {owner} would both draw "
                    f"a control with the custom_id {custom_id!r}, and Discord refuses a "
                    f"message whose controls share an id.\n  Fix: give {fields} another id."
                )
            owners[custom_id] = owner

    def _edit_dialogs(self) -> List[tuple]:
        """Each dialog an Edit button opens for typed fields, as ``(title, group, fields)``.

        ``FormView`` opens one dialog holding every typed field, as does a
        form with ``fields_in_modal``, whose dialog the typed fields share
        with every other field.
        """
        modal_fields = _collect_modal_fields(self.fields)
        if not modal_fields:
            return []
        title = _resolve_modal_edit_label(self.text_edit_button_label, modal_fields)
        return [(title, None, modal_fields)]

    def _dialog_title(self) -> str:
        """The ``fields_in_modal`` dialog's title: the button's label when set, else the form's."""
        if self.text_edit_button_label is not None:
            return self.text_edit_button_label
        return self.title if _title_fits(self.title) else "Edit Fields"

    def _check_setting(self, name: str, value) -> None:
        # Refused as the constructor refuses the same form.
        super()._check_setting(name, value)
        if name in _DRAW_SETTINGS:
            with self._trying_setting(name, value, "_controls_built_for"):
                self._check_drawable()
                self._check_fits()

    def build_extra_items(self):
        """Hook for subclasses to add components alongside the form's controls.

        Called once during init, after the controls. The items stay through
        every rebuild of the controls (a V2 form rebuilds on each field
        change), and a click on a ``Collapsible`` or ``PaginatedRegion``
        drawn here runs this hook again, so the click shows. While it runs,
        a V2 form is drawn as its smallest card, so the items find room, and
        the form is drawn again once their share of the message is known:
        read the form's tree after ``__init__``, not here. The default
        implementation does nothing.
        """
        pass

    # // ----( Navigation state )---- // #

    def get_nav_state(self) -> dict:
        """Carry entered-but-unsubmitted values across a ``pop``.

        ``values`` is assigned in ``__init__`` and is not a constructor
        kwarg, so a reconstruction hands back an empty form: fill three
        fields, open a picker or a help screen, press Back, and the typing
        is gone with nothing to say it ever happened.

        The values, any pending raw drafts (input the user typed that
        has not parsed yet), and the text each field was answered with all
        travel, so a field carried across a pop renders and reopens the same
        either way. Validation errors do not: they are
        the output of a submit that has not run against this data yet, and
        re-showing them beside values the user may have come back to fix
        would be stale. The next submit recomputes them. What
        :meth:`update_field` changed travels too, so the rebuilt form offers
        the options and bounds this one did.
        """
        return {
            "values": dict(self.values),
            "raw_drafts": dict(self._raw_drafts),
            "typed": dict(self._typed),
            "field_changes": {fid: dict(changed) for fid, changed in self._field_changes.items()},
        }

    def _sync_select_defaults(self) -> None:
        """Point every select's marked option at the value the form holds.

        V1 ships an embed edit rather than rebuilding its controls, and
        Discord re-renders a select from whatever the edit payload carries.
        The options were marked once at construction, so without this the
        control reverts to its seeded selection on the very edit that
        confirms the new one in the embed: the user picks B, the summary
        reads B, and the dropdown beside it still shows A. A multi-select
        cleared its ticks entirely.

        Keyed off the ``form_{field_id}`` custom_id the controls are built
        with, so nothing extra is stored. V2 needs no equivalent because
        ``_rebuild_display`` reconstructs the controls from ``values`` on
        every update.
        """
        for item in self.children:
            if not isinstance(item, StatefulSelect):
                continue
            custom_id = getattr(item, "custom_id", "") or ""
            if not custom_id.startswith("form_"):
                continue
            item.set_selected(self.values.get(custom_id[len("form_") :]))

    def restore_nav_state(self, state: dict) -> None:
        """Restore entered values and pending drafts for fields the form
        still declares.

        Fields are filtered against the current declaration because a
        reconstruction can build a different set than it had at push time
        (a schema change, a conditional field). A value with no field to
        render it would sit in ``values`` and reach the submit payload
        without ever being shown. The fields' :meth:`update_field` changes
        are applied first, and an answer the fields as they stand refuse is
        dropped, as ``update_field`` drops one.
        """
        for field_id, changed in (state.get("field_changes") or {}).items():
            try:
                self.update_field(field_id, **changed)
            except (TypeError, ValueError) as error:
                # The rebuilt form declares other fields than the one that changed them.
                logger.warning(
                    f"{type(self).__name__} could not apply update_field({field_id!r}) "
                    f"again after a pop: {error}"
                )
        by_id = {field.get("id"): field for field in self.fields}
        known = set(by_id)
        for field_id, value in (state.get("values") or {}).items():
            field = by_id.get(field_id)
            if field is None:
                continue
            kept = value if value is None else _answer_still_accepted(field, value)
            if value is None or kept is not None:
                self.values[field_id] = kept
        drafts = state.get("raw_drafts")
        if drafts:
            self._raw_drafts.update({k: v for k, v in drafts.items() if k in known})
        typed = state.get("typed")
        if typed:
            self._typed.update({k: v for k, v in typed.items() if k in known})
        # The controls were built before the values arrived, so a form popped
        # back to renders its restored entries in the body over selects still
        # marked with whatever they were seeded with.
        self._sync_select_defaults()

    # // ----( Group + error helpers )---- // #

    def _iter_field_groups(self):
        """Yield ``(group_name_or_None, [fields])`` in declaration order.

        Consecutive fields sharing the same ``"group"`` key form a single
        run; interleaved groups render as separate runs (no merging).
        Fields without a ``group`` key land in a ``None`` run.
        """
        runs = []
        current_name = None
        current_fields = []
        started = False
        for field in self.fields:
            group = field.get("group")
            if not started or group != current_name:
                if started:
                    runs.append((current_name, current_fields))
                current_name = group
                current_fields = [field]
                started = True
            else:
                current_fields.append(field)
        if started:
            runs.append((current_name, current_fields))
        return runs

    def _has_field_groups(self) -> bool:
        return any(field.get("group") is not None for field in self.fields)

    def _format_field_value(self, field: Dict[str, Any], value: Any) -> str:
        """Render a single field's value as display text.

        An answer past ``_ANSWER_SHOWN_MAX_CHARS`` shows cut, ending in an
        ellipsis; ``values`` and the Edit dialog keep it whole.
        """
        return _cut_answer(self._answer_text(field, value))

    def _answer_text(self, field: Dict[str, Any], value: Any) -> str:
        # A secret field masks its value in the display (password, token).
        # Fixed-width dots so the length is not revealed either; a blank
        # field still shows "Not set" via the paths below.
        if field.get("secret") and value is not None:
            return "\N{BULLET}" * 8
        ftype = field.get("type")
        if ftype == "boolean":
            if value is True:
                return "Yes"
            if value is False:
                return "No"
            return "Not set"
        # A picked option shows by the label the person picked it by; values
        # are often ids. Option values are text, so only text can match.
        labels = {_option_value(o): o.get("label") for o in field.get("options") or ()}

        def shown(v: Any) -> str:
            return str(labels.get(v, v)) if isinstance(v, str) else str(v)

        if ftype == "multi_select":
            if not value:
                return "Not set"
            if isinstance(value, (list, tuple, set)):
                return ", ".join(shown(v) for v in value)
            return shown(value)
        return "Not set" if value is None else shown(value)

    def _format_field_lines(self, field: Dict[str, Any], *, bold: bool = False) -> List[str]:
        """Return a field's display line, label and value, then its error line if it has one.

        ``bold`` sets the label in bold, as the V2 card shows it.
        """
        fid = field.get("id")
        # A parse-failed field holds what the user typed in _raw_drafts rather
        # than self.values, so read the draft first: a typed field with an
        # unparseable value shows the entered text like a text field does,
        # instead of reading as "Not set".
        raw = self._raw_drafts.get(fid)
        value = raw if raw is not None else self.values.get(fid)
        fvalue = self._format_field_value(field, value)
        label = self._field_label(field)
        return [f"**{label}:** {fvalue}" if bold else f"{label}: {fvalue}", *self._error_lines(fid)]

    def _field_label(self, field: Dict[str, Any]) -> str:
        """A field's label, marked when the field is required."""
        required = _REQUIRED_MARKER if field.get("required", False) else ""
        return f"{field.get('label', field.get('id'))}{required}"

    def _error_lines(self, fid) -> List[str]:
        if fid not in self._field_errors:
            return []
        return [f"\u26a0\ufe0f {', '.join(self._field_errors[fid])}"]

    def _clear_errors(self) -> None:
        self._field_errors = {}
        self._form_error = None

    def _clear_field_error(self, fid) -> None:
        """Clear only the error state a change to ``fid`` invalidates.

        Another field's validator result still holds because its value did
        not change, so its message stays on screen instead of vanishing
        when the user edits an unrelated field. The form-level required
        summary can go stale when a change fills a missing field, so it
        clears and recomputes on the next submit.
        """
        self._field_errors.pop(fid, None)
        self._form_error = None

    async def set_form_error(self, message: Optional[str]) -> None:
        """Set a form-level (cross-field) error and re-render so it shows.

        Use inside an ``on_submit`` override for a check that spans fields
        and cannot be expressed as a per-field validator: set the message
        and return, and the form stays open with the error at the top. Pass
        ``None`` to clear. Re-rendering runs through ``_update_form_display``,
        the only path the error state reaches the display through. Any value
        but ``None`` is an error, shown as text (an exception shows its
        message) and keeping the form open.
        """
        self._form_error = message
        await self._update_form_display()

    async def set_field_error(self, field_id: str, *messages: str) -> None:
        """Set inline error(s) under one field and re-render the form.

        Call with no ``messages`` to clear that field's errors. Raises
        ``ValueError`` for an id the form does not declare, since such an
        error shows nowhere and still keeps the form open after a submit,
        and ``TypeError`` for a message that is not a str, before anything
        is stored: stored, it would fail every later render of the form.
        """
        known = [field.get("id") for field in self.fields]
        if field_id not in known:
            raise ValueError(
                f"{type(self).__name__}.set_field_error: no field has the id {field_id!r}; "
                f"the form's fields are {known!r}."
            )
        for message in messages:
            if not isinstance(message, str):
                raise TypeError(
                    f"{type(self).__name__}.set_field_error: each message must be a str, got "
                    f"{type(message).__name__}: {message!r}"
                )
        if messages:
            self._field_errors[field_id] = list(messages)
        else:
            self._field_errors.pop(field_id, None)
        await self._update_form_display()

    def update_field(self, field_id: str, **changes) -> None:
        """Change one field's settings (label, placeholder, options), without redrawing.

        Takes the keys a field is declared with (those of :class:`FormField`)
        and checks the field as the constructor checks it, before anything
        changes. The change shows from the next render: inside
        ``on_field_changed()`` the render that follows it shows it, and
        elsewhere :meth:`redraw` does.

        A held answer the new settings refuse is dropped, and the rest is kept:
        picks the options still offer, at most ``max_values`` of them, a number
        or date the field still parses, text within its length bounds. A
        declared ``default`` the new settings refuse is dropped the same way,
        unless the call gives one. A new ``default`` fills a field left with
        no answer, as the constructor does. A ``pop()`` back to the form
        applies the changes again, so it offers what the form offered.

        Raises ``ValueError`` for an id the form does not declare, and for
        ``id`` or ``type``, which the form's values and controls are keyed
        by; otherwise what the constructor raises for the same field.
        """
        cls_name = type(self).__name__
        known = [field.get("id") for field in self.fields]
        if field_id not in known:
            raise ValueError(
                f"{cls_name}.update_field: no field has the id {field_id!r}; "
                f"the form's fields are {known!r}."
            )
        fixed = sorted({"id", "type"} & changes.keys())
        if fixed:
            raise ValueError(
                f"{cls_name}.update_field cannot change {', '.join(fixed)} of {field_id!r}: "
                f"the form keys its values and controls by them. Declare a field of its own "
                f"for a different one."
            )
        # Checked against the call first, so a typo names update_field, not fields[i].
        _refuse_misspelled_keys(f"{cls_name}.update_field({field_id!r})", changes, _FIELD_KEYS)
        index = known.index(field_id)
        candidate = [dict(field) for field in self.fields]
        candidate[index].update(changes)
        fields = _normalize_fields(candidate, None, cls_name)
        field = fields[index]
        if field.get("default") is not None:
            try:
                _checked_default(cls_name, field)
            except ValueError:
                if "default" in changes:
                    raise
                # Valid under the old settings, so it is dropped, as a held answer they refuse is.
                field["default"] = None
        with self._trying_setting("fields", fields, "_controls_built_for"):
            self._check_drawable()
            self._check_fits()
        self.fields = fields
        self._field_changes.setdefault(field_id, {}).update(changes)
        if field_id in self.values:
            kept = _answer_still_accepted(field, self.values[field_id])
            if kept is None:
                del self.values[field_id]
                self._typed.pop(field_id, None)
            else:
                self.values[field_id] = kept
        if (
            field_id not in self.values
            and "default" in changes
            and field.get("default") is not None
        ):
            # As the constructor seeds it: an unanswered field starts from its default.
            seeded = _checked_default(cls_name, field)
            if seeded is not None:
                self.values[field_id] = seeded
        # The next render draws the controls again from the new fields.
        self._controls_built_for = None

    def _build_form(self):
        """Draw the form's first tree, before ``build_extra_items()`` runs.

        ``FormView`` builds its controls (the embed is sent later);
        ``FormLayoutView`` draws its card through ``_rebuild_display``, at
        its smallest until the hook's items are known. An override that
        draws a tree of its own keeps it; ``build_extra_items()`` is the hook
        for adding items beside the form's controls.
        """
        raise NotImplementedError

    def _create_form_controls(self, compact: bool = False):
        """Create the form's controls and hand them to :meth:`_add_control_rows`."""
        self._add_control_rows(*self._form_controls(compact))
        self._controls_built_for = self._control_inputs()

    def _form_controls(self, compact: bool = False) -> tuple:
        """The form's controls as ``(field_rows, buttons)``, built and not added.

        Each select, multi-select, or boolean field's controls come from
        :meth:`_field_controls`, followed by the Edit, Submit, and Exit
        buttons. With ``fields_in_modal`` every field is answered in the
        Edit dialog, so only the buttons are built. ``compact`` asks for the
        controls that take the fewest components.
        """
        field_rows: List[tuple] = []
        if not self.fields_in_modal:
            for field in self.fields:
                items = self._field_controls(field, compact)
                if items:
                    field_rows.append((field.get("id"), items))
        return field_rows, self._form_buttons()

    def _form_buttons(self) -> List[tuple]:
        """The Edit, Submit, and Exit buttons the form shows, as ``(name, button)``."""
        buttons: List[tuple] = []
        edit_button = self._edit_button()
        if edit_button is not None:
            buttons.append(("Edit", edit_button))
        buttons.append(("Submit", self._submit_button()))
        if self.auto_exit_button:
            buttons.append(("Exit", self._make_auto_exit_button("form_exit")))
        return buttons

    def _field_controls(self, field: Dict[str, Any], compact: bool) -> list:
        """The controls a select, multi-select, or boolean field is answered with.

        A typed field has none: it is answered in the Edit dialog.
        """
        ftype = field.get("type")
        if ftype == "select":
            return [self._select_control(field)]
        if ftype == "multi_select":
            return [self._multi_select_control(field)]
        if ftype == "boolean":
            return self._boolean_buttons(field)
        return []

    async def _change_field(self, field_id, new_value) -> None:
        """Store a field's new value, run ``on_field_changed`` when it differs, and re-render.

        A pick made on a render drawn before an :meth:`update_field` change is
        checked against the field as it stands, as the change checked the answer
        it found.
        """
        field = next((f for f in self.fields if f.get("id") == field_id), None)
        if new_value is not None and field is not None:
            new_value = _answer_still_accepted(field, new_value)
            if new_value is None:
                # Nothing picked is still offered: the answer stays, and the
                # render shows the field as it stands.
                await self._update_form_display()
                return
        old_value = self.values.get(field_id)
        self.values[field_id] = new_value
        if _changed(old_value, new_value):
            self._clear_field_error(field_id)
            await self._call_hook_safe(self.on_field_changed, field_id, old_value, new_value)
        await self._update_form_display()

    def _select_control(self, field: Dict[str, Any]) -> StatefulSelect:
        """A dropdown for a select field, its picked option marked so a rebuild keeps it shown."""
        field_id = field.get("id")
        current = self.values.get(field_id)
        options = [
            discord.SelectOption(
                label=opt.get("label"),
                value=_option_value(opt),
                description=opt.get("description"),
                default=(current is not None and _option_value(opt) == current),
            )
            for opt in field.get("options") or []
        ]

        async def callback(interaction, values):
            # An optional select (min_values=0) delivers an empty list when the
            # user clears it; None is the "not set" value the display and
            # required-check already expect.
            await self._change_field(field_id, values[0] if values else None)

        return StatefulSelect(
            placeholder=field.get("placeholder", f"Select {field.get('label', field_id)}..."),
            options=options,
            min_values=1 if field.get("required", False) else 0,
            max_values=1,
            custom_id=f"form_{field_id}",
            callback=callback,
        )

    def _multi_select_control(self, field: Dict[str, Any]) -> StatefulSelect:
        """A dropdown for a multi-select field, its picked options marked."""
        field_id = field.get("id")
        current_values = self.values.get(field_id) or []
        if not isinstance(current_values, (list, tuple, set)):
            current_values = [current_values]
        current_set = set(current_values)
        options = [
            discord.SelectOption(
                label=opt.get("label"),
                value=_option_value(opt),
                description=opt.get("description"),
                default=(_option_value(opt) in current_set),
            )
            for opt in field.get("options") or []
        ]
        max_values = field.get("max_values")
        if max_values is None:
            max_values = max(1, len(options))

        async def callback(interaction, values):
            await self._change_field(field_id, list(values))

        return StatefulSelect(
            placeholder=field.get("placeholder", f"Select {field.get('label', field_id)}..."),
            options=options,
            min_values=1 if field.get("required", False) else 0,
            max_values=max_values,
            custom_id=f"form_{field_id}",
            callback=callback,
        )

    def _boolean_buttons(self, field: Dict[str, Any]) -> List[StatefulButton]:
        """A Yes and a No button for a boolean field."""
        field_id = field.get("id")
        field_label = field.get("label", field_id)

        def answer(value):
            async def callback(interaction):
                await self._change_field(field_id, value)

            return callback

        return [
            StatefulButton(
                label=f"{field_label}: Yes",
                style=discord.ButtonStyle.success,
                custom_id=f"form_{field_id}_yes",
                callback=answer(True),
            ),
            StatefulButton(
                label=f"{field_label}: No",
                style=discord.ButtonStyle.danger,
                custom_id=f"form_{field_id}_no",
                callback=answer(False),
            ),
        ]

    def _edit_button(self) -> Optional[StatefulButton]:
        """The button that opens the Edit dialog, or None when no field is answered there."""
        if self.fields_in_modal:
            if not self.fields:
                return None
            label = self.text_edit_button_label
            if label is None:
                label = "Edit"
        else:
            modal_fields = _collect_modal_fields(self.fields)
            if not modal_fields:
                return None
            label = _resolve_modal_edit_label(self.text_edit_button_label, modal_fields)
        return StatefulButton(
            label=label,
            emoji=self.text_edit_button_emoji,
            style=self.text_edit_button_style,
            custom_id="form_edit_text",
            callback=self._open_text_modal,
        )

    def _submit_button(self) -> StatefulButton:
        async def submit_callback(interaction):
            if not self._arrived_after(math.inf if self._submitting else self._submit_mark):
                # Sent while a Submit runs, or before the last one settled: the
                # second Submit of one double-click on a form that stayed open.
                self._log_dropped_click(
                    (interaction.data or {}).get("custom_id"), "a second Submit"
                )
                return
            # Counted before validation's first await, so a Submit arriving
            # while async validators run is refused too.
            self._submitting += 1
            refused = False
            try:
                # Always re-validated, drafts included, so a submit shows every
                # outstanding error; unparsed input never reaches a validator.
                valid, field_errors, form_error = await self._validate_form()

                if valid:
                    # Validation passed, so clear any stale error state: an
                    # error present after on_submit is one on_submit set itself.
                    self._clear_errors()
                    await await_maybe(self.on_submit(interaction, self.values))
                    # An on_submit that refused a cross-field rule (through
                    # set_form_error or set_field_error) keeps the form open; the
                    # setter already re-rendered. One that closed or navigated
                    # skips the exit below.
                    # As the display reads it: None is the only clear.
                    if self._form_error is not None or self._field_errors:
                        refused = True
                        return
                    if not self.is_finished():
                        await self.exit()
                else:
                    refused = True
                    self._field_errors = field_errors
                    self._form_error = form_error
                    await self._update_form_display()
            finally:
                if _destroyed():
                    raise
                self._submitting -= 1
                self._submit_mark = (
                    self._mark_after_refusal(self._submit_mark)
                    if refused
                    else self._clicks_received
                )

        return StatefulButton(
            label="Submit",
            style=discord.ButtonStyle.primary,
            custom_id="form_submit",
            callback=submit_callback,
        )

    def _control_inputs(self) -> tuple:
        """The attributes the form's tree is built from, compared at each render.

        An instance override of any of them rebuilds the controls at the
        next render instead of waiting for a field to change.
        """
        return (
            self.title,
            self.text_edit_button_label,
            self.text_edit_button_emoji,
            self.text_edit_button_style,
            self.auto_exit_button,
            self.fields_in_modal,
        )

    def _add_control_rows(self, field_rows: List[tuple], buttons: List[tuple]) -> None:
        """Lay out the form's controls.

        ``field_rows`` holds ``(field_id, items)`` for each select,
        multi-select, or boolean field, and ``buttons`` holds
        ``(name, button)`` for the Edit, Submit, and Exit buttons, in order.
        Each version lays them out its own way.
        """
        raise NotImplementedError

    async def on_submit(self, interaction: Interaction, values: Dict[str, Any]) -> None:
        """Called when the user clicks Submit and every validator passes.

        Default implementation replies "Submitted." with the answers listed
        as the form shows them (a ``secret`` field's as dots), cut to
        Discord's 2000-character message limit. Override to persist the
        form, send a receipt, or transition to another view. ``on_*`` is
        reserved for method hooks, so form examples should subclass and
        override this rather than passing a callable in.
        """
        text = "\n".join(["Submitted.", "", *self._summary_lines(values)])
        if len(text) > _MESSAGE_CONTENT_MAX_CHARS:
            text = text[: _MESSAGE_CONTENT_MAX_CHARS - 1] + "\N{HORIZONTAL ELLIPSIS}"
        await self.respond(interaction, text, ephemeral=True)

    def _summary_lines(self, values: Dict[str, Any]) -> List[str]:
        """The form's lines for ``values``: group headings and ``Label: answer``."""
        lines: List[str] = []
        for group_name, group_fields in self._iter_field_groups():
            if group_name:
                lines.append(f"**{group_name}**")
            for field in group_fields:
                fid = field.get("id")
                answer = self._format_field_value(field, values.get(fid))
                lines.append(f"{field.get('label', fid)}: {answer}")
        return lines

    async def on_field_changed(self, field_name: str, old: Any, new: Any) -> None:
        """Called when a field's value changes in response to user input.

        Fires after ``self.values[field_name]`` is updated by a select,
        boolean, or text-modal callback. ``old`` is the previous value
        (or ``None`` if unset); ``new`` is the value just written.
        Only fires when ``old != new`` so repeated identical submissions
        do not trigger redundant work.

        Runs before the form re-renders, so a change it makes to
        ``self.values`` shows in that render. An exception it raises is
        logged and swallowed, and the form re-renders anyway.

        Default is a no-op. Override to persist live deltas, dispatch
        an analytics action, trigger inter-field recomputation, or
        surface warnings before the user submits.
        """

    async def _open_text_modal(self, interaction: Interaction) -> None:
        """Open the Edit dialog: every field with ``fields_in_modal``, else every typed field."""
        if self.fields_in_modal:
            modal = _build_form_modal(self, self._dialog_title(), self.fields)
        else:
            modal_fields = _collect_modal_fields(self.fields)
            title = _resolve_modal_edit_label(self.text_edit_button_label, modal_fields)
            modal = _build_form_modal(self, title)
        await self.open_modal(interaction, modal)

    def _is_field_empty(self, field: Dict[str, Any]) -> bool:
        """Return True when ``self.values[field_id]`` is missing or empty.

        Empty means ``None``, absent key, or (for ``multi_select``) an
        empty sequence. A value that failed to parse is held in
        ``_raw_drafts``, not ``self.values``, so it reads as empty here and
        a required field with unparsed input surfaces as required.
        """
        field_id = field.get("id")
        if field_id not in self.values:
            return True
        value = self.values[field_id]
        if value is None:
            return True
        if field.get("type") == "multi_select" and isinstance(value, (list, tuple, set)):
            return len(value) == 0
        return False

    async def _validate_form(self):
        """Validate the form, surfacing required and validator errors together.

        Returns ``(valid, field_errors, form_error)``. ``field_errors`` maps
        a field id to its validator messages; ``form_error`` is the
        form-level "complete all required fields" summary, or ``None``. A
        blank required field and a bad value elsewhere both appear at once,
        so fixing one does not hide the other until the next submit.

        A field the user entered that failed to parse holds its raw string
        in ``_raw_drafts``. Such a field is invalid, not missing, so its
        specific parse error (a typed field's ``min_value`` / ``max_value``
        range, a bad integer) is re-derived here rather than degrading to
        the generic required-field summary. This keeps the Submit path in
        step with the modal path, which reports the same specific message.
        """
        # Re-derive the specific parse error for every drafted field so the
        # Submit path matches what the modal showed for the same bad input.
        draft_errors: Dict[str, List[str]] = {}
        for field in self.fields:
            fid = field.get("id")
            raw = self._raw_drafts.get(fid)
            if raw is not None:
                _, err = _parse_field_value(field, raw)
                if err:
                    draft_errors.setdefault(fid, []).append(err)

        missing_ids = {
            field.get("id")
            for field in self.fields
            if field.get("required", False)
            and self._is_field_empty(field)
            and field.get("id") not in draft_errors
        }
        missing_labels = [
            field.get("label", field.get("id"))
            for field in self.fields
            if field.get("id") in missing_ids
        ]

        field_errors: Dict[str, List[str]] = {fid: list(errs) for fid, errs in draft_errors.items()}

        # Validators run only on fields that parsed and are not already
        # flagged missing: a missing field's error is the required-field
        # summary alone, and a drafted field's is its parse message.
        to_check = [
            field
            for field in self.fields
            if field.get("id") not in missing_ids
            and field.get("id") not in self._raw_drafts
            and field.get("validators")
        ]
        if to_check:
            from ...validation import validate_fields

            errors = await validate_fields(self.values, to_check)
            for fid, errs in errors.items():
                field_errors.setdefault(fid, []).extend(e.message for e in errs)

        form_error = None
        if missing_labels:
            form_error = f"Please complete all required fields: {', '.join(missing_labels)}"

        valid = not missing_labels and not field_errors
        return valid, field_errors, form_error

    async def redraw(self) -> Optional[RenderOutcome]:
        """Draw the form again from its values and show it.

        It waits for a ``reload()`` already running, and draws nothing on a
        closed view.
        """
        async with self._within_reload_turn("redraw()", lineage=True):
            declined = self._declined_render()
            if declined is not None:
                return declined
            return await self._update_form_display()

    async def on_state_changed(self, state):
        """Update form display when state changes: runs :meth:`redraw`."""
        await await_maybe(self.redraw())


# // ========================================( V1: FormView )======================================== // #


class FormView(_BaseFormMixin, StatefulView):
    """A view for collecting form data from users.

    Supports field types: ``"text"``, ``"integer"``, ``"float"``,
    ``"date"``, ``"boolean"``, ``"select"``, and ``"multi_select"``.

    Text, integer, float, and date fields cannot render inline (Discord
    restricts ``TextInput`` to modals), so one grouped edit button opens a
    single :class:`cascadeui.Modal` containing one input per such field;
    ``text_edit_button_label`` sets its label. The 5-input modal cap is
    enforced at construction time.

    Fields can include a ``validators`` list of callables for per-field
    validation. See ``cascadeui.validation`` for built-in validators.
    """

    def _build_form(self):
        self._create_form_controls()

    def _drawn_ids(self) -> List[tuple]:
        drawn = super()._drawn_ids()
        if not self.fields_in_modal:
            for field in self.fields:
                if field.get("type") == "boolean":
                    fid = field["id"]
                    drawn.append((f"form_{fid}_yes", f"field {fid!r}"))
                    drawn.append((f"form_{fid}_no", f"field {fid!r}"))
        return drawn

    def _add_control_rows(self, field_rows: List[tuple], buttons: List[tuple]) -> None:
        """Give each field's controls a row of its own, then the buttons (see :func:`_v1_rows`)."""
        for row, items in _v1_rows(type(self).__name__, field_rows, buttons):
            for item in items:
                item.row = row
                self.add_item(item)

    def _check_fits(self) -> None:
        """Refuse a setting whose controls, or the extras beside them, find no row."""
        widths = [0] * _MESSAGE_MAX_ROWS
        for row, items in _v1_rows(type(self).__name__, *self._form_controls()):
            widths[row] += sum(item.width for item in items)
        item = _first_without_room(widths, self._extra_items)
        if item is not None:
            raise ValueError(
                self._extras_no_room_message(
                    item, "the form's own controls", None, self._extra_items, _FORM_SPLIT, widths
                )
            )

    def _build_form_embed(self) -> discord.Embed:
        """Render the current values as the form's embed.

        Fields group by consecutive ``"group"`` runs when any field declares
        a group, falling back to a flat field list when none do. Inline field
        errors surface as an italic warning line under the offending field
        value; the form-level error becomes the embed's red-tinted
        description.

        Kept separate from shipping it: a navigation edit needs the embed
        without the refresh, and a field change needs both.
        """
        has_form_error = self._form_error is not None
        colour = discord.Color.red() if has_form_error or self._field_errors else None
        embed = discord.Embed(title=self.title, color=colour)

        if has_form_error:
            embed.description = f"\u26a0\ufe0f {self._form_error}"

        if self._has_field_groups():
            for group_name, group_fields in self._iter_field_groups():
                group_lines = []
                for field in group_fields:
                    group_lines.extend(self._format_field_lines(field))
                heading = f"**{group_name}**" if group_name else "\u200b"
                # A group too long for one field goes on in fields with no name.
                for index, value in enumerate(_embed_field_values(group_lines)):
                    embed.add_field(
                        name=heading if index == 0 else "\u200b", value=value, inline=False
                    )
        else:
            for field in self.fields:
                lines = self._format_field_lines(field)
                required = _REQUIRED_MARKER if field.get("required", False) else ""
                field_label = field.get("label", field.get("id"))
                # First line already embeds label+value; use the bare value
                # portion for the embed-field body so the label rendered by
                # Discord's bold field name is not duplicated.
                value_line = lines[0].split(":", 1)[-1].strip()
                for index, value in enumerate(_embed_field_values([value_line, *lines[1:]])):
                    name = f"{field_label}{required}" if index == 0 else "\u200b"
                    embed.add_field(name=name, value=value, inline=False)

        return embed

    async def _reload_render(self) -> Optional[RenderOutcome]:
        return await self._update_form_display()

    async def _update_form_display(self) -> Optional[RenderOutcome]:
        """Rebuild the form embed and ship it."""
        self._sync_select_defaults()
        return await self.refresh(**await self._nav_edit_kwargs())

    _preload_send_content = _preload_nav_embed

    def _match_controls(self) -> None:
        """Rebuild the controls when an attribute they are built from changed."""
        if self._control_inputs() != self._controls_built_for:
            with self._tree_kept_on_raise():
                self.clear_items()
                self._create_form_controls()
                self._add_extra_items("the form's own controls", _FORM_SPLIT)
                self._restore_navigation_artifacts()

    nav_rebuild = staticmethod(lambda v: v._nav_edit_kwargs())

    async def _nav_edit_kwargs(self) -> dict:
        """The embed a navigation edit needs to show the current values.

        ``pop()`` passes no rebuild of its own, so without this the edit
        would restore the controls and leave whatever the child view put on
        the message. V1 form content lives in the embed, so the embed is the
        render.
        """
        self._match_controls()
        # An on_return() may have set an answer after the pop restored them.
        self._sync_select_defaults()
        return {"embed": self._build_form_embed()}


# // ========================================( V2: FormLayoutView )======================================== // #


class FormLayoutView(_BaseFormMixin, StatefulLayoutView):
    """A V2 layout view for collecting form data from users.

    The V2 equivalent of ``FormView``. The form is one card: its title, then
    each group of fields under a heading, then a Submit button. A group's
    typed answers (text, integer, float, date) sit together beside an Edit
    button that opens them in one :class:`cascadeui.Modal`. A select with
    five short options or fewer, none with a description, is a row of
    buttons with the pick highlighted; a longer one, or a multi-select, is a
    dropdown; a boolean is an On/Off toggle. A form-level message (a refused
    Submit, :meth:`set_form_error`) shows under the title.

    A form whose card would pass Discord's 40 components draws every select
    as a dropdown, and past that a denser card: each dropdown under its
    label (named in its group's answers when the labels do not fit), each
    boolean as one button showing its answer, and the Edit buttons beside
    Submit. A form too big even for that raises
    ``ValueError`` when it is built. What a card takes depends on the
    fields, never on their answers or errors, so a form that builds keeps
    its card.

    With ``fields_in_modal`` the card lists every answer, with one Edit and
    one Submit button, and the Edit dialog holds every field.

    Supports field types: ``"text"``, ``"integer"``, ``"float"``,
    ``"date"``, ``"boolean"``, ``"select"``, and ``"multi_select"``. Each
    group's dialog holds five inputs, checked at construction time.
    """

    def _build_form(self):
        self._rebuild_display()
        # Read by _draw_with_extras: the tree the form's own draw left.
        self._drawn_by_form = list(self.children)

    @_library_load
    async def on_load(self) -> None:
        """Rebuild the tree before a render when what the form shows may have changed.

        An instance override of an attribute the tree is built from, or a
        value an ``on_load()`` override filled in, shows from the first message
        rather than the first field change. A click on a composite
        ``build_extra_items()`` drew rebuilds it too, which runs that hook
        again.
        """
        if self._control_inputs() != self._controls_built_for or self.__dict__.get(
            "_cascadeui_redraw_extras"
        ):
            self._rebuild_display()
        else:
            await self._redraw_if_changed(self._rebuild_display)

    def _add_control_rows(self, field_rows: List[tuple], buttons: List[tuple]) -> None:
        """Keep the controls for :meth:`_form_card`, which places them in the card."""
        self._card_controls = (dict(field_rows), [button for _, button in buttons])

    def _edit_button(self) -> Optional[StatefulButton]:
        # Each group's typed answers carry an Edit button of their own.
        if not self.fields_in_modal:
            return None
        return super()._edit_button()

    def _field_controls(self, field: Dict[str, Any], compact: bool) -> list:
        """A field's blocks in the card: its label over its control, or a toggle beside it.

        ``compact`` draws a select as a dropdown, which takes fewer of the
        message's components than a row of buttons.
        """
        ftype = field.get("type")
        if ftype == "boolean":
            return [self._boolean_toggle(field)]
        if ftype == "select" and not compact and _shows_as_buttons(field):
            return [self._field_heading(field), self._select_buttons(field)]
        controls = super()._field_controls(field, compact)
        if not controls:
            return []
        return [self._field_heading(field), ActionRow(*controls)]

    def _field_heading(self, field: Dict[str, Any], *, unset: bool = False) -> str:
        """A field's label in bold, a "Not set" line when ``unset``, then its error line."""
        lines = [f"**{self._field_label(field)}**"]
        if unset:
            lines.append("-# Not set")
        return "\n".join([*lines, *self._error_lines(field.get("id"))])

    def _select_buttons(self, field: Dict[str, Any]) -> ActionRow:
        """A select field's options as a row of buttons, the picked one highlighted."""
        field_id = field.get("id")
        required = field.get("required", False)

        async def on_pick(interaction, value):
            # Picking the option already picked clears an optional select, as
            # it does in Discord's own dropdown.
            if value == self.values.get(field_id) and not required:
                value = None
            await self._change_field(field_id, value)

        # Keyed by the option's value, not its place, so a posted panel's button
        # keeps its answer when the options are reordered between restarts.
        part = _id_part(field_id)
        return choice_row(
            [
                Choice(
                    option.get("label"),
                    _option_value(option),
                    key=f"{part}:{_id_part(_option_value(option))}",
                )
                for option in field["options"]
            ],
            selected=self.values.get(field_id),
            on_select=on_pick,
            allow_reselect=True,
            custom_id="form:pick",
        )

    def _boolean_toggle(self, field: Dict[str, Any]):
        """A boolean field's label beside an On/Off toggle; an unanswered one reads "Not set"."""
        field_id = field.get("id")
        value = self.values.get(field_id)

        async def on_toggle(interaction, active):
            await self._change_field(field_id, active)

        return toggle_section(
            self._field_heading(field, unset=value is None),
            active=value is True,
            labels=("On", "Off"),
            callback=on_toggle,
            custom_id=_toggle_id(field_id),
        )

    def _edit_dialogs(self) -> List[tuple]:
        # Each group's typed answers open a dialog of their own, so the
        # five-input cap and the one-label rule hold per group.
        if self.fields_in_modal:
            return super()._edit_dialogs()
        dialogs = []
        for group_name, group_fields in self._iter_field_groups():
            typed = [field for field in group_fields if field.get("type") in _MODAL_TYPES]
            if typed:
                dialogs.append((self._typed_title(group_name, typed), group_name, typed))
        return dialogs

    def _typed_title(self, group_name, fields: List[Dict[str, Any]]) -> str:
        """The title of the dialog a group's Edit button opens."""
        if self.text_edit_button_label is not None:
            return self.text_edit_button_label
        if _title_fits(group_name):
            return group_name
        return _resolve_modal_edit_label(None, fields)

    def _open_group_dialog(self, group_name, fields: List[Dict[str, Any]]):
        """The callback of the Edit button that opens a group's typed ``fields``."""
        title = self._typed_title(group_name, fields)

        async def open_dialog(interaction):
            await self.open_modal(interaction, _build_form_modal(self, title, fields))

        return open_dialog

    def _typed_section(self, group_name, fields: List[Dict[str, Any]]):
        """A group's typed answers beside the Edit button that opens them."""
        label = self.text_edit_button_label
        return action_section(
            "\n".join(
                line for field in fields for line in self._format_field_lines(field, bold=True)
            ),
            label="Edit" if label is None else label,
            emoji=self.text_edit_button_emoji,
            style=self.text_edit_button_style,
            callback=self._open_group_dialog(group_name, fields),
            custom_id=self._edit_id(fields),
        )

    def _edit_id(self, fields: List[Dict[str, Any]]) -> str:
        """The id of the Edit button that opens ``fields``, a group's typed fields.

        The dialog holding the form's first typed field keeps the id the
        form's one Edit button had, so a posted panel's Edit button still
        opens it; any other is keyed by its own first typed field, so a
        posted panel's button opens the same answers when the groups are
        reordered between restarts.
        """
        if fields[0]["id"] == _collect_modal_fields(self.fields)[0]["id"]:
            return "form_edit_text"
        return f"form:edit:{_id_part(fields[0]['id'])}"

    def _title_block(self) -> List[str]:
        """The title and a refused Submit's message, which share one text block.

        Sharing it means a message never changes how many components the card takes.
        """
        head = [f"## {self.title}"]
        if self._form_error is not None:
            head.append(f"{_ALERT_STYLES['error'][0]} {self._form_error}")
        return head

    def _form_card(self, compact: bool):
        """The form's card: the title, each group's answers and controls, then the buttons."""
        self._create_form_controls(compact)
        controls, buttons = self._card_controls
        parts: List[Any] = ["\n".join(self._title_block())]
        if self.fields_in_modal:
            lines = []
            for group_name, group_fields in self._iter_field_groups():
                if group_name:
                    lines.append(f"### {group_name}")
                for field in group_fields:
                    lines.extend(self._format_field_lines(field, bold=True))
            if lines:
                parts += [divider(), "\n".join(lines)]
        else:
            for group_name, group_fields in self._iter_field_groups():
                parts.append(divider())
                if group_name:
                    parts.append(f"### {group_name}")
                typed = [field for field in group_fields if field.get("type") in _MODAL_TYPES]
                picks = [
                    block for field in group_fields for block in controls.get(field.get("id"), ())
                ]
                if typed:
                    parts.append(self._typed_section(group_name, typed))
                    if picks:
                        parts.append(divider())
                parts.extend(picks)
        parts += [divider(), ActionRow(*buttons)]
        return card(*parts)

    def _dense_card(self, labelled: bool = False):
        """The form's card when the others would pass Discord's 40 components.

        Each group's answers are one text block, each select is a dropdown,
        each yes/no field one button that shows its answer and flips it,
        three to a row, and each group's Edit button sits beside Submit. It
        takes fewer components than a layout of one row per control and a
        Yes and a No button per yes/no field. ``labelled`` puts each
        dropdown under its label, as the fuller cards do, in place of its
        line in the group's text block: one more component per dropdown.
        """
        self._controls_built_for = self._control_inputs()
        head = self._title_block()
        groups = self._iter_field_groups()
        # An ungrouped form's answers share the title's text block.
        apart = len(groups) != 1 or groups[0][0] is not None
        listed = _MODAL_TYPES if labelled else _MODAL_TYPES | {"select", "multi_select"}
        body: List[Any] = []
        dialogs: List[tuple] = []
        for group_name, group_fields in groups:
            # A group with no heading and no answer listed in text has no text block of
            # its own, so an error on a yes/no field joins the title's: an error never adds one.
            own = apart and bool(
                group_name or any(field.get("type") in listed for field in group_fields)
            )
            lines = [] if own else head
            if group_name:
                lines.append(f"### {group_name}")
            controls: List[Any] = []
            toggles: List[StatefulButton] = []
            for field in group_fields:
                ftype = field.get("type")
                if ftype == "boolean":
                    # The button shows the answer; the text names it only beside an error.
                    if field.get("id") in self._field_errors:
                        lines.extend(self._format_field_lines(field, bold=True))
                    toggles.append(self._dense_toggle(field))
                    continue
                if labelled and ftype in ("select", "multi_select"):
                    controls.append(self._field_heading(field))
                else:
                    lines.extend(self._format_field_lines(field, bold=True))
                if ftype == "select":
                    controls.append(ActionRow(self._select_control(field)))
                elif ftype == "multi_select":
                    controls.append(ActionRow(self._multi_select_control(field)))
            if own:
                body.append("\n".join(lines))
            body.extend(controls)
            body.extend(
                ActionRow(*toggles[start : start + _DENSE_ROW_BUTTONS])
                for start in range(0, len(toggles), _DENSE_ROW_BUTTONS)
            )
            typed = [field for field in group_fields if field.get("type") in _MODAL_TYPES]
            if typed:
                dialogs.append((group_name, typed))
        names = self._dialog_names(dialogs) if len(dialogs) > 1 else [None] * len(dialogs)
        last = [
            self._dense_edit_button(group_name, typed, name)
            for (group_name, typed), name in zip(dialogs, names)
        ]
        last += [button for _, button in self._form_buttons()]
        body.extend(
            ActionRow(*last[start : start + _ACTION_ROW_MAX_ITEMS])
            for start in range(0, len(last), _ACTION_ROW_MAX_ITEMS)
        )
        return card("\n".join(head), *body)

    def _dialog_names(self, dialogs: List[tuple]) -> List[str]:
        """What each of the dense card's Edit buttons names, so no two read alike.

        A group's name, when it has one no other dialog's group shares; else
        the label of its first typed field, which the button's id also keys on.
        """
        named = [
            group_name if isinstance(group_name, str) and not _is_blank(group_name) else None
            for group_name, _ in dialogs
        ]
        return [
            (
                name
                if name is not None and named.count(name) == 1
                else str(typed[0].get("label", typed[0]["id"]))
            )
            for name, (_, typed) in zip(named, dialogs)
        ]

    def _dense_toggle(self, field: Dict[str, Any]) -> StatefulButton:
        """A yes/no field as one button: its label and answer, green when on."""
        field_id = field.get("id")
        value = self.values.get(field_id)
        answer = "On" if value is True else "Off" if value is False else "Not set"
        name = str(field.get("label", field_id))
        if field.get("required", False):
            name += " *"
        name = _fit_label(name, _BUTTON_LABEL_MAX_CHARS - len(answer) - 2)

        async def flip(interaction):
            await run_unless_repeat(button, lambda: self._change_field(field_id, value is not True))

        button = StatefulButton(
            label=f"{name}: {answer}",
            style=discord.ButtonStyle.success if value is True else discord.ButtonStyle.secondary,
            custom_id=_toggle_id(field_id),
            callback=flip,
        )
        return button

    def _dense_edit_button(
        self, group_name, fields: List[Dict[str, Any]], name: Optional[str]
    ) -> StatefulButton:
        """The Edit button for a group's typed ``fields``, followed by ``name`` when it has company.

        In the dense card every Edit button sits in the last rows, away from
        the answers it opens, so beside another the label names what it opens.
        """
        label = "Edit" if self.text_edit_button_label is None else self.text_edit_button_label
        if name is not None:
            label = f"{label} {_fit_label(name, _BUTTON_LABEL_MAX_CHARS - len(label) - 1)}"
        return StatefulButton(
            label=label,
            emoji=self.text_edit_button_emoji,
            style=self.text_edit_button_style,
            custom_id=self._edit_id(fields),
            callback=self._open_group_dialog(group_name, fields),
        )

    def _rebuild_display(self):
        """Rebuild the full view tree from current form state.

        V2 ``LayoutView`` merges display and controls into a single flat
        component tree, so any display change forces a full rebuild.
        Construction is cheap and callbacks close over ``self.values``,
        so rebuilding controls each update is the canonical immediate-mode
        pattern. Interaction routing is stable across rebuilds via
        deterministic ``custom_id`` values. A form whose select buttons would
        pass the message's 40 components draws its selects as dropdowns, and
        one that would pass them still draws its dense card
        (:meth:`_dense_card`).

        The entire rebuild runs inside the view's theme context so the
        card takes the view's accent colour without an explicit ``color=``.
        """
        from ...theming.context import theme_context

        with theme_context(self._render_theme(), view=self), self._tree_kept_on_raise():
            self.clear_items()
            self.add_item(self._fitting_card())
            self._add_extra_items("the form's own controls", _FORM_SPLIT)
            # Restore the navigation back button if push() added one.
            self._restore_navigation_artifacts()
            self._note_drawn()

    def _fitting_card(self):
        """The fullest card that leaves room in the message for the extras and the Back button.

        The labelled card, then one with every select as a dropdown, then the
        dense card with each dropdown under its label, then without, keeping
        the Back button over a fuller card (see :func:`_fits_first`). While
        ``build_extra_items()`` has yet to run, the smallest dense card, so
        the hook's items find room. What a card takes
        depends on the fields and settings, never on answers or errors, so
        the card chosen is built alone until a setting, the extras, or the
        Back button changes.
        """
        builders = [self._dense_card]
        if self.fields_in_modal:
            builders = [lambda: self._form_card(compact=False)]
        elif not self._extras_unknown:
            builders = [
                lambda: self._form_card(compact=False),
                lambda: self._form_card(compact=True),
                lambda: self._dense_card(labelled=True),
                self._dense_card,
            ]
        beside = _room_beside(self, self._extra_items)
        key = (self._extras_unknown, self._control_inputs(), beside)
        cards: List[Any] = []

        def sizes(order):
            for index in order:
                cards.append(builders[index]())
                yield count_components(cards[-1])

        chosen = self.__dict__.get("_card_chosen")
        if chosen is not None and chosen[0] == key:
            if _fits_first(sizes([chosen[1]]), beside) == 0:
                return cards[0]
            cards.clear()
        index = _fits_first(sizes(range(len(builders))), beside)
        if index < 0:
            extras = ", or move items out of build_extra_items()" if self._extra_items else ""
            raise ValueError(
                f"{type(self).__name__} does not fit in one message: drawn as densely as it "
                f"can be, it takes {count_components(cards[-1]) + beside[0]} components, and "
                f"Discord takes {MAX_MESSAGE_COMPONENTS}.\n  Fix: split the fields across a "
                f"WizardLayoutView or two forms{extras}."
            )
        self._card_chosen = (key, index)
        return cards[index]

    def _draw_with_extras(self, built: list) -> None:
        # A _build_form() of a subclass's own drew its own tree, which stands.
        drawn = self.__dict__.pop("_drawn_by_form", None)
        if drawn is not None and _same_items(built, drawn):
            self._rebuild_display()

    def _check_fits(self) -> None:
        self._fitting_card()

    def restore_nav_state(self, state: dict) -> None:
        """Restore entered values and rebuild the tree to show them.

        The base restores the values; a V2 view is its components, so the
        tree has to be recomposed or the message would render the empty
        fields ``__init__`` built while the restored values sat unseen in
        ``values`` and reached the next submit anyway.
        """
        super().restore_nav_state(state)
        self._rebuild_display()

    async def _update_form_display(self) -> Optional[RenderOutcome]:
        """Rebuild the form's cards and ship them."""
        self._rebuild_display()
        return await self.refresh()
