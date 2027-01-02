# // ========================================( Modules )======================================== // #


import asyncio
import contextlib
import contextvars
import copy
import functools
import hashlib
import inspect
import logging
from typing import Any, Callable, ClassVar, Dict, List, Optional, Union

import discord
from discord import CheckboxGroupOption, Interaction, RadioGroupOption, TextStyle
from discord.ui.select import BaseSelect

from ..state.store import _CURRENT_INTERACTION
from ..utils.guards import (
    _CUSTOM_ID_MAX_CHARS,
    _INPUT_HINT_MAX_CHARS,
    _MODAL_TEXT_MAX_CHARS,
    _OPTION_TEXT_MAX_CHARS,
    _SELECT_PLACEHOLDER_MAX,
    _TEXT_INPUT_MAX_CHARS,
    _check_custom_id_length,
    _check_default_length,
    _check_message_text,
    _check_modal_item,
    _check_select_values,
    _checked_timeout,
    _is_blank,
    _refuse_misspelled_keys,
    _refuse_no_modal,
)
from ..utils.hooks import await_maybe, is_async_callable
from ..utils.overrides import check_private_names
from ..utils.responses import (
    _FAILED_MODAL,
    DISCORD_CALL_ERRORS,
    _answer_pick,
    _answered_on_screen,
    _collect_replies,
    _collect_skipped_answers,
    _collect_stalled_renders,
    _explain_late_answer,
    _owing_pick,
    _send_error_reply,
    ack_backstop,
    answer_with_skipped_render,
    describe_discord_error,
    respond_safe,
    ship_stalled_renders,
    trailing_ack,
    validate_ack_delay,
)
from ..utils.strings import slugify
from ..utils.tasks import _destroyed, _reset_var
from ..validation import _check_validators, validate_fields
from .base import (
    _EMPTY_SELECT_VALUE,
    StatefulComponent,
    _refuse_shared_values,
    _require_bool,
    require_value_callback,
)
from .selects import _as_select_options

logger = logging.getLogger(__name__)


# // ========================================( Helpers )======================================== // #


def _validate_range(owner: str, name: str, value: Optional[int], lo: int, hi: int) -> None:
    """Reject an out-of-range numeric bound at construction time.

    Discord accepts these bounds only within ``[lo, hi]`` and 400s the modal
    open otherwise; raising here surfaces the mistake where the value is set.
    ``None`` (Discord's server default) is always allowed. A non-int raises
    ``TypeError``, a ``bool`` or ``float`` included, since Discord rejects
    both as they serialize.
    """
    # Before the comparison: a bool or float would pass it and be rejected by
    # Discord, and a non-number would fail inside it naming neither the field
    # nor the bound.
    if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
        raise TypeError(
            f"{owner} {name} must be an int or None, got {type(value).__name__}: {value!r}"
        )
    if value is not None and not lo <= value <= hi:
        raise ValueError(f"{owner} {name}={value} is out of range; Discord accepts {lo}-{hi}.")


def _validate_text(owner: str, name: str, value: str) -> None:
    """Reject a modal title or label Discord will not accept.

    A non-string raises ``TypeError``: a list or bytestring would otherwise
    pass the length tests and reach Discord as a label it cannot render.
    """
    if not isinstance(value, str):
        raise TypeError(f"{owner} {name} must be a str, got {type(value).__name__}: {value!r}")
    if not value:
        raise ValueError(f"{owner} {name} must not be empty; Discord rejects a blank {name}.")
    if len(value) > _MODAL_TEXT_MAX_CHARS:
        raise ValueError(
            f"{owner} {name} is {len(value)} characters, over Discord's "
            f"{_MODAL_TEXT_MAX_CHARS}-character cap. Shorten it, or move the detail "
            f"into the placeholder or description."
        )


def _validate_optional_text(owner: str, name: str, value: Optional[str], cap: int) -> None:
    """Reject an optional text set past Discord's cap; ``None`` is left alone.

    discord.py stores these unchecked, and Discord refuses the modal when it
    opens, in front of the person who clicked.
    """
    if value is None:
        return
    if not isinstance(value, str):
        raise TypeError(
            f"{owner} {name} must be a str or None, got {type(value).__name__}: {value!r}"
        )
    if len(value) > cap:
        raise ValueError(
            f"{owner} {name} is {len(value)} characters, over Discord's {cap}-character cap."
        )


def _validate_option_texts(owner: str, options: list) -> None:
    """Reject an option whose label, value, or description is not text or is past Discord's cap.

    discord.py sends an int value as a JSON number, which Discord refuses when
    the modal opens, in front of the person who clicked.
    """
    for index, option in enumerate(options):
        for name in ("label", "value", "description"):
            text = getattr(option, name, None)
            if text is not None and not isinstance(text, str):
                raise TypeError(
                    f"{owner} options[{index}] {name} must be a str, got "
                    f"{type(text).__name__}: {text!r}"
                )
            if isinstance(text, str) and len(text) > _OPTION_TEXT_MAX_CHARS:
                raise ValueError(
                    f"{owner} options[{index}] {name} is {len(text)} characters, over "
                    f"Discord's {_OPTION_TEXT_MAX_CHARS}-character cap."
                )


def _validate_bound_order(owner: str, low_name: str, low, high_name: str, high) -> None:
    """Reject a minimum above its maximum, which no answer can meet."""
    if low is not None and high is not None and low > high:
        raise ValueError(
            f"{owner} {low_name}={low} is above {high_name}={high}, so no answer can meet both."
        )


def _validate_required_minimum(owner: str, required: bool, min_values: Optional[int]) -> None:
    """Reject ``min_values=0`` on a required input, a pair Discord refuses when the modal opens."""
    if min_values == 0 and required:
        raise ValueError(
            f"{owner} min_values=0 asks for no pick while required=True, a pair Discord "
            f"refuses when the modal opens.\n  Fix: pass required=False to let the person "
            f"leave it empty, or set min_values to 1 or more."
        )


def _input_id(input_item, label: str, key: Optional[str]) -> str:
    """A modal input's ``custom_id``: its ``key`` when given, else ``input_`` and the label slug."""
    input_item.key = key
    if key is None:
        return TextInput._slug(label)
    owner = f"{type(input_item).__name__} {label!r}"
    if not isinstance(key, str):
        raise TypeError(f"{owner} key must be a str, got {type(key).__name__}: {key!r}")
    if not key.strip() or len(key) > _CUSTOM_ID_MAX_CHARS:
        raise ValueError(
            f"{owner} key {key!r} is not a usable custom_id: Discord takes 1 to "
            f"{_CUSTOM_ID_MAX_CHARS} characters, not all of them spaces.\n"
            f'  Fix: pass a short name such as key="name".'
        )
    return key


# // ========================================( Classes )======================================== // #


class TextInput(StatefulComponent):
    """A modal text input with state management and optional validators.

    Renders as a ``discord.ui.Label`` wrapping a ``discord.ui.TextInput``
    inside a :class:`Modal`. The label string moves to ``ui.Label.text``;
    the optional ``description`` populates ``ui.Label.description`` for
    the secondary helper line beneath the title.

    Parameters
    ----------
    label:
        Field label shown above the input (rendered as ``ui.Label.text``).
    description:
        Optional secondary helper text beneath the label. Renders as
        ``ui.Label.description``.
    placeholder, default, required, min_length, max_length, style:
        Standard ``discord.ui.TextInput`` passthroughs.
    validators:
        Optional list of validator callables attached to this field. Each
        callable receives ``(value, field_def, all_values)`` and returns a
        :class:`~cascadeui.ValidationResult` (or an awaitable that resolves
        to one). :class:`Modal` auto-collects these at construction time --
        a ``Modal`` built from ``TextInput`` instances needs no further
        wiring. Reused by :class:`~cascadeui.FormView` and
        :class:`~cascadeui.FormLayoutView` when rendering ``"text"`` fields
        through the grouped text-edit modal.
    key:
        Optional name for this input. It becomes the input's ``custom_id``
        and its key in the ``values`` the modal's callback receives, in
        place of ``input_`` and the label's slug, so renaming the label
        changes neither.
    """

    def __init__(
        self,
        label: str,
        placeholder: Optional[str] = None,
        default: Optional[str] = None,
        required: bool = True,
        min_length: Optional[int] = None,
        max_length: Optional[int] = None,
        style: TextStyle = TextStyle.short,
        validators: Optional[List[Callable]] = None,
        description: Optional[str] = None,
        key: Optional[str] = None,
    ):
        self.label = label
        self.description = description
        self.placeholder = placeholder
        self.default = default
        self.required = required
        self.min_length = min_length
        self.max_length = max_length
        owner = f"TextInput {label!r}"
        _validate_text(owner, "label", label)
        _validate_optional_text(owner, "description", description, _INPUT_HINT_MAX_CHARS)
        _validate_optional_text(owner, "placeholder", placeholder, _INPUT_HINT_MAX_CHARS)
        _validate_optional_text(owner, "default", default, _TEXT_INPUT_MAX_CHARS)
        _validate_range(owner, "min_length", min_length, 0, _TEXT_INPUT_MAX_CHARS)
        _validate_range(owner, "max_length", max_length, 1, _TEXT_INPUT_MAX_CHARS)
        _validate_bound_order(owner, "min_length", min_length, "max_length", max_length)
        _check_default_length(owner, default, min_length, max_length)
        # discord.py stores any style and reads ``.value`` off it only when
        # the modal opens, so a string would raise AttributeError naming nothing.
        if not isinstance(style, TextStyle):
            raise TypeError(
                f"{owner} style must be a discord.TextStyle, got "
                f"{type(style).__name__}: {style!r}\n"
                f"  Fix: pass discord.TextStyle.short or discord.TextStyle.paragraph."
            )
        self.style = style
        self.validators: List[Callable] = _check_validators(f"TextInput {label!r}", validators)
        self.custom_id = _input_id(self, label, key)
        # Populated by Modal.on_submit after validation passes. ``None`` until
        # the user submits a modal containing this input; stable across
        # re-submissions so callers can read ``text_input.value`` directly
        # instead of round-tripping through a slug-keyed dict.
        self.value: Optional[str] = None

    @classmethod
    def _slug(cls, label: str) -> str:
        """Derive a stable ``custom_id`` slug from a field label.

        Single source of truth for the modal-input slug rule. Prefixes
        ``input_`` and delegates to :func:`slugify`, so modal inputs share
        the one safe lowercase-alphanumeric derivation the rest of the
        library uses.
        """
        return f"input_{slugify(label)}"

    def _create_discord_component(self):
        """Build a ``ui.Label`` wrapping the inner ``ui.TextInput``."""
        inner = discord.ui.TextInput(
            placeholder=self.placeholder,
            default=self.default,
            required=self.required,
            min_length=self.min_length,
            max_length=self.max_length,
            style=self.style,
            custom_id=self.custom_id,
        )
        return discord.ui.Label(text=self.label, component=inner, description=self.description)


class Checkbox(StatefulComponent):
    """A modal checkbox with state management and optional validators.

    Renders as a ``discord.ui.Label`` wrapping a single
    ``discord.ui.Checkbox`` inside a :class:`Modal`. The submitted
    ``.value`` is ``True`` or ``False``.

    Parameters
    ----------
    label:
        Field label rendered as ``ui.Label.text`` and used to derive the
        ``custom_id`` slug.
    description:
        Optional secondary helper text beneath the label.
    default:
        Whether the checkbox is pre-selected. Defaults to ``False``.
    validators:
        Optional list of validator callables. Each receives
        ``(value, field_def, all_values)`` and returns a
        :class:`~cascadeui.ValidationResult`.
    key:
        Optional name for this input. It becomes the input's ``custom_id``
        and its key in the ``values`` the modal's callback receives, in
        place of ``input_`` and the label's slug, so renaming the label
        changes neither.
    """

    def __init__(
        self,
        label: str,
        default: bool = False,
        validators: Optional[List[Callable]] = None,
        description: Optional[str] = None,
        key: Optional[str] = None,
    ):
        self.label = label
        _validate_text(f"Checkbox {label!r}", "label", label)
        _validate_optional_text(
            f"Checkbox {label!r}", "description", description, _INPUT_HINT_MAX_CHARS
        )
        self.description = description
        self.default = default
        self.validators: List[Callable] = _check_validators(f"Checkbox {label!r}", validators)
        self.custom_id = _input_id(self, label, key)
        self.value: Optional[bool] = None

    def _create_discord_component(self):
        """Build a ``ui.Label`` wrapping the inner ``ui.Checkbox``."""
        inner = discord.ui.Checkbox(
            default=self.default,
            custom_id=self.custom_id,
        )
        return discord.ui.Label(text=self.label, component=inner, description=self.description)


class CheckboxGroup(StatefulComponent):
    """A modal checkbox group with state management and optional validators.

    Renders as a ``discord.ui.Label`` wrapping a
    ``discord.ui.CheckboxGroup`` inside a :class:`Modal`. The submitted
    ``.values`` is a list of selected option value strings.

    Options can be passed as :class:`discord.CheckboxGroupOption` instances
    or as plain dicts with ``label``, ``value``, ``description``, and
    ``default`` keys (matching :class:`~cascadeui.Dropdown`'s dict
    shorthand).

    Parameters
    ----------
    label:
        Field label rendered as ``ui.Label.text`` and used to derive the
        ``custom_id`` slug.
    description:
        Optional secondary helper text beneath the label.
    options:
        List of :class:`discord.CheckboxGroupOption` or dicts.
    required:
        Whether at least one option must be selected. Defaults to ``True``.
    min_values:
        Minimum selections required (0-10); 0 needs ``required=False``.
    max_values:
        Maximum selections allowed (1-10).
    validators:
        Optional list of validator callables.
    key:
        Optional name for this input. It becomes the input's ``custom_id``
        and its key in the ``values`` the modal's callback receives, in
        place of ``input_`` and the label's slug, so renaming the label
        changes neither.
    """

    def __init__(
        self,
        label: str,
        options: List[Union[CheckboxGroupOption, Dict[str, Any]]],
        required: bool = True,
        min_values: Optional[int] = None,
        max_values: Optional[int] = None,
        validators: Optional[List[Callable]] = None,
        description: Optional[str] = None,
        key: Optional[str] = None,
    ):
        self.label = label
        owner = f"CheckboxGroup {label!r}"
        _validate_text(owner, "label", label)
        _validate_optional_text(owner, "description", description, _INPUT_HINT_MAX_CHARS)
        self.description = description
        self.options = self._process_options(options, CheckboxGroupOption)
        # Discord rejects an out-of-range option count with HTTP 400 when
        # the modal opens; raising here surfaces the mistake at its source.
        if not 1 <= len(self.options) <= 10:
            raise ValueError(
                f"CheckboxGroup {label!r} has {len(self.options)} options; Discord "
                f"accepts 1-10.\n"
                f"  Fix: trim the list, or split the choices across inputs."
            )
        _validate_option_texts(owner, self.options)
        self.required = required
        self.min_values = min_values
        self.max_values = max_values
        _validate_range(owner, "min_values", min_values, 0, 10)
        _validate_range(owner, "max_values", max_values, 1, 10)
        _validate_bound_order(owner, "min_values", min_values, "max_values", max_values)
        _validate_required_minimum(owner, required, min_values)
        if min_values is not None and min_values > len(self.options):
            raise ValueError(
                f"{owner} min_values={min_values} is above its {len(self.options)} "
                f"options, so no answer can meet it."
            )
        self.validators: List[Callable] = _check_validators(f"CheckboxGroup {label!r}", validators)
        self.custom_id = _input_id(self, label, key)
        self.values: Optional[List[str]] = None

    @staticmethod
    def _process_options(raw, option_cls):
        """Convert dicts to option instances, rejecting anything else.

        A pass-through branch would accept whatever it was handed, so a list
        of plain strings would reach Discord as options with no label and no
        value. A single option dict passed without its list is worse:
        iterating a mapping yields its keys, so ``{"label": "A", "value":
        "a"}`` would produce two options named ``"label"`` and ``"value"``,
        which the count check would then count and approve. Both would fail
        at modal-open with an attribute error from inside discord.py, and
        the user would see "didn't respond in time".
        """
        if hasattr(raw, "items"):
            raise TypeError(
                f"{option_cls.__name__} options must be a list of option dicts, "
                f"not a single mapping. Iterating a mapping yields its keys.\n"
                f"  Fix: wrap it in a list, e.g. options=[{{'label': ..., 'value': ...}}]."
            )
        processed = []
        for index, opt in enumerate(raw):
            if isinstance(opt, dict):
                _refuse_misspelled_keys(
                    f"{option_cls.__name__} options[{index}]",
                    opt,
                    ("label", "value", "description", "default"),
                )
                processed.append(
                    option_cls(
                        label=opt.get("label", "Option"),
                        value=opt.get("value", opt.get("label", "Option")),
                        description=opt.get("description"),
                        default=opt.get("default", False),
                    )
                )
            elif isinstance(opt, option_cls):
                processed.append(opt)
            else:
                raise TypeError(
                    f"{option_cls.__name__} options[{index}] must be a dict or a "
                    f"{option_cls.__name__}, got {type(opt).__name__}: {opt!r}\n"
                    f"  Fix: pass {{'label': ..., 'value': ...}} per option."
                )
        return processed

    def _create_discord_component(self):
        """Build a ``ui.Label`` wrapping the inner ``ui.CheckboxGroup``."""
        inner = discord.ui.CheckboxGroup(
            options=self.options,
            required=self.required,
            min_values=self.min_values,
            max_values=self.max_values,
            custom_id=self.custom_id,
        )
        return discord.ui.Label(text=self.label, component=inner, description=self.description)


class RadioGroup(StatefulComponent):
    """A modal radio group with state management and optional validators.

    Renders as a ``discord.ui.Label`` wrapping a ``discord.ui.RadioGroup``
    inside a :class:`Modal`. The submitted ``.value`` is the selected
    option's value string, or ``None`` if nothing was selected.

    Options can be passed as :class:`discord.RadioGroupOption` instances
    or as plain dicts (same shorthand as :class:`CheckboxGroup`).

    Parameters
    ----------
    label:
        Field label rendered as ``ui.Label.text`` and used to derive the
        ``custom_id`` slug.
    description:
        Optional secondary helper text beneath the label.
    options:
        List of :class:`discord.RadioGroupOption` or dicts.
    required:
        Whether a selection is required. Defaults to ``True``.
    validators:
        Optional list of validator callables.
    key:
        Optional name for this input. It becomes the input's ``custom_id``
        and its key in the ``values`` the modal's callback receives, in
        place of ``input_`` and the label's slug, so renaming the label
        changes neither.
    """

    def __init__(
        self,
        label: str,
        options: List[Union[RadioGroupOption, Dict[str, Any]]],
        required: bool = True,
        validators: Optional[List[Callable]] = None,
        description: Optional[str] = None,
        key: Optional[str] = None,
    ):
        self.label = label
        owner = f"RadioGroup {label!r}"
        _validate_text(owner, "label", label)
        _validate_optional_text(owner, "description", description, _INPUT_HINT_MAX_CHARS)
        self.description = description
        self.options = CheckboxGroup._process_options(options, RadioGroupOption)
        # Discord rejects an out-of-range option count with HTTP 400 when
        # the modal opens; raising here surfaces the mistake at its source.
        if not 2 <= len(self.options) <= 10:
            raise ValueError(
                f"RadioGroup {label!r} has {len(self.options)} options; Discord "
                f"requires 2-10.\n"
                f"  Fix: use a Checkbox for a single yes/no choice, or trim the list."
            )
        _validate_option_texts(owner, self.options)
        self.required = required
        self.validators: List[Callable] = _check_validators(f"RadioGroup {label!r}", validators)
        self.custom_id = _input_id(self, label, key)
        self.value: Optional[str] = None

    def _create_discord_component(self):
        """Build a ``ui.Label`` wrapping the inner ``ui.RadioGroup``."""
        inner = discord.ui.RadioGroup(
            options=self.options,
            required=self.required,
            custom_id=self.custom_id,
        )
        return discord.ui.Label(text=self.label, component=inner, description=self.description)


class SelectInput(StatefulComponent):
    """A modal dropdown with state management and optional validators.

    Renders as a ``discord.ui.Label`` wrapping a select inside a
    :class:`Modal`. Pass ``options`` for a list of choices, or ``select``
    for one of discord.py's own (a role, channel, user, or mentionable
    select)::

        SelectInput("Period", options=[{"label": "1 day", "value": "1"}], key="period")
        SelectInput("Moderators", select=discord.ui.UserSelect(max_values=3), key="mods")

    The modal's callback and the validators receive one value from a
    dropdown that takes one pick, ``None`` when it was left empty, and a
    list from one that takes more: an option's value, or the role, channel,
    member, or user picked. ``.value`` and ``.values`` hold them after a
    submission; ``select`` itself is copied into each modal and holds none.

    Parameters
    ----------
    label:
        Field label rendered as ``ui.Label.text`` and used to derive the
        ``custom_id`` slug.
    options:
        1 to 25 :class:`discord.SelectOption` objects or dicts with
        ``label``, ``value``, ``description``, ``emoji``, and ``default``, as
        :class:`~cascadeui.Dropdown` takes.
    select:
        A select to show in place of ``options``. Its own ``placeholder``,
        ``min_values``, ``max_values``, and defaults apply, so those are not
        passed here beside it. ``required`` is read from this input alone,
        since discord.py's selects start with different ones.
    placeholder:
        The grey text of an empty dropdown.
    required:
        Whether at least one pick is needed. Defaults to ``True``.
    min_values, max_values:
        How many picks the dropdown takes, 0 to 25 and 1 to 25. The minimum
        is 1 when ``required``, else 0.
    validators:
        Optional list of validator callables.
    description:
        Optional secondary helper text beneath the label.
    key:
        Optional name for this input. It becomes the input's ``custom_id``
        and its key in the ``values`` the modal's callback receives, in
        place of ``input_`` and the label's slug, so renaming the label
        changes neither. A ``select`` given a ``custom_id`` keeps it.

    Raises:
        TypeError: Neither ``options`` nor ``select``, or both; or ``select``
            is not a select component.
        ValueError: ``placeholder``, ``min_values``, or ``max_values`` beside
            ``select``; a ``select`` with a callback, with no options, or
            whose own ``required`` was changed from discord.py's default and
            differs from this one; or anything else Discord would refuse when
            the modal opens, such as a count out of range.
    """

    def __init__(
        self,
        label: str,
        options: Optional[List[Union[discord.SelectOption, Dict[str, Any]]]] = None,
        *,
        select: Optional[BaseSelect] = None,
        placeholder: Optional[str] = None,
        required: bool = True,
        min_values: Optional[int] = None,
        max_values: Optional[int] = None,
        validators: Optional[List[Callable]] = None,
        description: Optional[str] = None,
        key: Optional[str] = None,
    ):
        self.label = label
        owner = f"SelectInput {label!r}"
        _validate_text(owner, "label", label)
        _validate_optional_text(owner, "description", description, _INPUT_HINT_MAX_CHARS)
        if isinstance(options, BaseSelect):
            raise TypeError(
                f"{owner} got a {type(options).__name__} as its options.\n"
                f"  Fix: pass it by name, select={type(options).__name__}(...)."
            )
        if (options is None) == (select is None):
            raise TypeError(
                f"{owner} takes options= or select=, "
                f"{'got neither' if select is None else 'not both'}.\n"
                f"  Fix: pass options=[{{'label': ..., 'value': ...}}] for a list of choices, or "
                f"select=discord.ui.RoleSelect() (or another select) for Discord's own."
            )
        self.description = description
        self.required = required
        self.custom_id = _input_id(self, label, key)
        if select is None:
            low = (1 if required else 0) if min_values is None else min_values
            high = 1 if max_values is None else max_values
            if max_values is None and type(low) is int and low > 1:
                raise ValueError(
                    f"{owner} min_values={low} needs max_values= too: a dropdown takes one pick "
                    f"unless it is set.\n"
                    f"  Fix: pass max_values={low} or more."
                )
            _validate_optional_text(owner, "placeholder", placeholder, _SELECT_PLACEHOLDER_MAX)
            select = discord.ui.Select(
                options=_as_select_options(owner, options),
                placeholder=placeholder,
                min_values=low,
                max_values=high,
                required=required,
            )
        else:
            self._check_own_select(owner, select, placeholder, min_values, max_values, required)
            if key is None and select._provided_custom_id:
                self.custom_id = _input_id(self, label, select.custom_id)
        self.select = select
        _check_modal_item(owner, self._create_discord_component())
        self._check_picks(owner, select)
        _validate_required_minimum(owner, required, select.min_values)
        self.validators: List[Callable] = _check_validators(owner, validators)
        self.values: Optional[List[Any]] = None

    @staticmethod
    def _check_own_select(owner, select, placeholder, min_values, max_values, required) -> None:
        if not isinstance(select, BaseSelect):
            raise TypeError(
                f"{owner} select must be a select component, got {type(select).__name__}: "
                f"{select!r:.60}\n"
                f"  Fix: pass discord.ui.RoleSelect() or another select, or options=[...] for a "
                f"list of choices."
            )
        given = {"placeholder": placeholder, "min_values": min_values, "max_values": max_values}
        for name, value in given.items():
            if value is not None:
                raise ValueError(
                    f"{owner} got {name}= beside select=, which carries its own.\n"
                    f"  Fix: set {name} on the select."
                )
        # A list select starts required and the others do not, so only the other value was asked for.
        if select.required is not isinstance(select, discord.ui.Select) and (
            select.required is not required
        ):
            raise ValueError(
                f"{owner} got a select with required={select.required}, and reads required from "
                f"SelectInput alone.\n"
                f"  Fix: pass required={select.required} to SelectInput."
            )
        if isinstance(select, discord.ui.Select) and (
            {option.value for option in select.options} <= {_EMPTY_SELECT_VALUE}
        ):
            raise ValueError(
                f"{owner} select has no options, so it offers nothing to pick.\n"
                f"  Fix: give it at least one, or leave it out of the modal."
            )
        if getattr(select.callback, "__func__", None) is not discord.ui.Item.callback:
            raise ValueError(
                f"{owner} select has a callback, which never runs: Discord sends a modal's "
                f"picks with its submission.\n"
                f"  Fix: read the pick in the modal's callback, and leave the select's out."
            )

    @staticmethod
    def _check_picks(owner, select) -> None:
        """Refuse what Discord would only when the modal opens, in front of the person who clicked."""
        low, high = select.min_values, select.max_values
        _check_select_values(owner, low, high)
        if not isinstance(select, discord.ui.Select):
            return
        options = select.options
        _validate_option_texts(owner, options)
        for index, option in enumerate(options):
            if _is_blank(option.label) or not option.value:
                raise ValueError(
                    f"{owner} options[{index}] needs a label and a value, got "
                    f"{option.label!r} and {option.value!r}."
                )
        _refuse_shared_values(owner, options)
        if low > len(options):
            raise ValueError(
                f"{owner} min_values={low} is above its {len(options)} options, so no answer "
                f"can meet it."
            )
        marked = sum(1 for option in options if option.default is True)
        if marked > high:
            raise ValueError(
                f"{owner} has {marked} options marked default and takes {high}.\n"
                f"  Fix: mark at most {high} option(s) default, or raise max_values."
            )

    @property
    def options(self) -> Optional[List[discord.SelectOption]]:
        """The choices of a list, as ``RadioGroup`` holds its own; ``None`` for Discord's own selects."""
        return self.select.options if isinstance(self.select, discord.ui.Select) else None

    @property
    def takes_many(self) -> bool:
        """Whether the dropdown takes more than one pick, so its answer is a list."""
        return self.select.max_values > 1

    @property
    def value(self) -> Any:
        """The pick of a dropdown that takes one, ``None`` when empty; the list of one that takes more."""
        return self._answer(self.values)

    def _answer(self, picked) -> Any:
        """``picked`` as the callback takes it."""
        if self.takes_many:
            return picked
        return picked[0] if picked else None

    def _create_discord_component(self):
        """Build a ``ui.Label`` wrapping a copy of the select, so each modal reads its own."""
        inner = copy.copy(self.select)
        inner._underlying = copy.copy(inner._underlying)
        inner.custom_id, inner.required = self.custom_id, self.required
        return discord.ui.Label(text=self.label, component=inner, description=self.description)


class FileUpload(StatefulComponent):
    """A modal file upload with state management and optional validators.

    Renders as a ``discord.ui.Label`` wrapping a ``discord.ui.FileUpload``
    inside a :class:`Modal`. The submitted ``.values`` is a list of
    :class:`discord.Attachment` objects.

    .. warning::

        Attachment objects are ephemeral -- they contain CDN URLs that
        expire and cannot be serialized to JSON. Read attachment data
        in the modal callback; do not store attachments in the state
        store or expect them to persist.

    Parameters
    ----------
    label:
        Field label rendered as ``ui.Label.text`` and used to derive the
        ``custom_id`` slug.
    description:
        Optional secondary helper text beneath the label.
    required:
        Whether at least one file must be uploaded. Defaults to ``True``.
    min_values:
        Minimum uploads required (0-10); 0 needs ``required=False``.
    max_values:
        Maximum uploads allowed (1-10).
    validators:
        Optional list of validator callables.
    key:
        Optional name for this input. It becomes the input's ``custom_id``
        and its key in the ``values`` the modal's callback receives, in
        place of ``input_`` and the label's slug, so renaming the label
        changes neither.
    """

    def __init__(
        self,
        label: str,
        required: bool = True,
        min_values: Optional[int] = None,
        max_values: Optional[int] = None,
        validators: Optional[List[Callable]] = None,
        description: Optional[str] = None,
        key: Optional[str] = None,
    ):
        self.label = label
        owner = f"FileUpload {label!r}"
        _validate_text(owner, "label", label)
        _validate_optional_text(owner, "description", description, _INPUT_HINT_MAX_CHARS)
        self.description = description
        self.required = required
        self.min_values = min_values
        self.max_values = max_values
        _validate_range(owner, "min_values", min_values, 0, 10)
        _validate_range(owner, "max_values", max_values, 1, 10)
        _validate_bound_order(owner, "min_values", min_values, "max_values", max_values)
        _validate_required_minimum(owner, required, min_values)
        self.validators: List[Callable] = _check_validators(f"FileUpload {label!r}", validators)
        self.custom_id = _input_id(self, label, key)
        self.values: Optional[List] = None

    def _create_discord_component(self):
        """Build a ``ui.Label`` wrapping the inner ``ui.FileUpload``."""
        inner = discord.ui.FileUpload(
            required=self.required,
            min_values=self.min_values,
            max_values=self.max_values,
            custom_id=self.custom_id,
        )
        return discord.ui.Label(text=self.label, component=inner, description=self.description)


# // ========================================( Wrapper Base )======================================== // #

# The six modal input wrappers, which share one contract (label-derived
# custom_id, validators, a ui.Label render, value write-back on submit);
# Modal.__init__ recognizes any of them through this tuple.
_WRAPPED_INPUT_TYPES = (TextInput, Checkbox, CheckboxGroup, RadioGroup, SelectInput, FileUpload)


def _unwrap_label(item):
    """Return the inner component of a ``ui.Label`` or pass through.

    Modal child traversal needs to look inside ``ui.Label`` wrappers to
    reach the actual input component carrying the submitted value. Raw
    discord.py items added directly (the escape hatch path) pass through
    unchanged.
    """
    if isinstance(item, discord.ui.Label):
        return item.component
    return item


_SUBMIT_VERDICT: contextvars.ContextVar = contextvars.ContextVar(
    "cascadeui_submit_verdict", default=None
)
"""What ``Modal.on_submit`` decided on this task: True accepted, False
rejected by a validator, None never ran.

Task-scoped rather than held on the modal, because a modal instance is
shared by every submission it receives. A context is copied into a task
at creation, so discord.py dispatching a real submission cannot overwrite
the verdict an offline drive is waiting to read, while a write inside a
coroutine awaited on the same task stays visible to its awaiter.
"""

_DISPATCH_BACKSTOP: contextvars.ContextVar = contextvars.ContextVar(
    "cascadeui_modal_backstop", default=None
)
"""``(interaction, task)``: the ack backstop ``Modal._scheduled_task`` armed
for the submission it is dispatching, which ``on_submit`` runs on the same
task and reads instead of arming a second one."""


def _label_text(item):
    """Return the display name a modal input can be addressed by.

    A ``ui.Label`` carries it as ``text``. A CascadeUI wrapper carries it
    as a plain ``label`` attribute on the instance, which is read out of
    the instance dictionary rather than through ``getattr``: a raw
    discord.py component exposes ``label`` as a deprecated class property
    whose getter forces a ``DeprecationWarning`` past any filter a caller
    sets, so an ordinary attribute read would put a warning in every
    consumer's test output for an attribute they never touched. Going
    through ``__dict__`` cannot invoke a property at all, which makes the
    distinction structural rather than a list of types to keep current.

    A raw component with no ``ui.Label`` therefore has no alias, which
    costs nothing: its custom_id is its identity and always resolves.
    """
    if isinstance(item, discord.ui.Label):
        return getattr(item, "text", None)
    return getattr(item, "__dict__", {}).get("label")


def _assign_submitted_value(inner, key: str, value) -> None:
    """Write a submitted value onto a discord.py modal component.

    Discord delivers these from the gateway payload, so a modal component
    exposes its value as a read-only property over a private attribute of
    the same name. Writing that attribute is what ``_refresh_state`` does
    upstream, and there is no public setter to prefer over it.

    Which property carries the value is read off the component rather than
    matched against a list of known types: a multi-select and a file
    upload expose ``values`` where a text input exposes ``value``, and any
    modal component discord.py adds later answers for itself.

    The storage attribute is confirmed present before the write. Absent,
    it means discord.py moved it, and a plain assignment would create a
    fresh attribute nothing reads while the submission ran against
    defaults and reported success. Reading the value back instead would
    not answer this: a property that coerces its input (a text input
    returns ``''`` for ``None``) reports no change for a write that
    landed, and one holding a default reports no change for a write that
    did not.
    """
    prop = "values" if hasattr(type(inner), "values") else "value"
    storage = f"_{prop}"
    if not hasattr(inner, storage):
        raise RuntimeError(
            f"Modal.submit could not set {key!r}: {type(inner).__name__} has no "
            f"{storage!r} behind its {prop!r} property.\n"
            f"  This means discord.py moved the attribute. The submission would "
            f"otherwise run against default values and report success."
        )
    setattr(inner, storage, value)


def _is_typed_select(inner) -> bool:
    """Whether ``inner`` is one of Discord's own selects: of roles, channels, or people."""
    return isinstance(inner, BaseSelect) and not isinstance(inner, discord.ui.Select)


def _option_values(inner) -> Optional[List[str]]:
    """The option values a choice input offers, or ``None`` for an input with no options."""
    options = getattr(inner, "options", None)
    if not isinstance(options, list) or not options:
        return None
    return [option.value for option in options]


def _opening_options(inner) -> Optional[List[str]]:
    """The option values marked as defaults, which the modal opens on; ``None`` without options."""
    if _option_values(inner) is None:
        return None
    return [option.value for option in inner.options if getattr(option, "default", False) is True]


def _check_option_values(inner, key: str, value) -> None:
    """Refuse a submitted value that names no option, as Discord sends only option values."""
    allowed = _option_values(inner)
    if allowed is None:
        return
    many = hasattr(type(inner), "values")
    if many and (isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple))):
        raise TypeError(
            f"Modal.submit: {key!r} takes a list of option values, got "
            f"{type(value).__name__}.\n  Fix: pass a list of these: {allowed}."
        )
    for pick in value if many else ([] if value is None else [value]):
        if not isinstance(pick, str):
            raise TypeError(
                f"Modal.submit: {key!r} takes option values as text, got {pick!r}.\n"
                f"  Fix: pass one of {allowed}."
            )
        if pick not in allowed:
            raise ValueError(
                f"Modal.submit: {pick!r} is not an option of {key!r}.\n"
                f"  Fix: pass one of {allowed}."
            )
    if many:
        # Discord sends each option once.
        if len(set(value)) != len(value):
            raise ValueError(
                f"Modal.submit: {key!r} names an option more than once: {list(value)}.\n"
                f"  Fix: pass each option once."
            )
        _check_pick_count(inner, key, value)


def _check_pick_count(inner, key: str, value) -> None:
    """Refuse more picks than a control takes, or fewer than its minimum once any is picked.

    The client refuses a pick under the minimum, but sends an optional
    control left empty.
    """
    most = getattr(inner, "max_values", None)
    if most is not None and len(value) > most:
        raise ValueError(
            f"Modal.submit: {key!r} takes at most {most} picks, got {len(value)}.\n"
            f"  Fix: pass {most} or fewer."
        )
    least = getattr(inner, "min_values", None)
    if least is not None and 0 < len(value) < least:
        raise ValueError(
            f"Modal.submit: {key!r} takes at least {least} picks once any is "
            f"picked, got {len(value)}.\n"
            f"  Fix: pass {least} or more, or none."
        )


def _acked_by(backstop: Optional[asyncio.Task]) -> bool:
    """Whether the acknowledgement timer ``backstop`` is what answered the submission."""
    return (
        backstop is not None
        and backstop.done()
        and not backstop.cancelled()
        and backstop.result() is True
    )


class _DialogSteps:
    """The steps every modal the library opens takes when it is submitted.

    :class:`Modal` inherits them, and a plain ``discord.ui.Modal`` gets them
    through :class:`_PlainDialog` when ``open_modal()`` opens it, so a modal
    is checked, ordered with the panel's clicks, and answered the same way
    whichever class it is.
    """

    # Whether a redraw inside the submission's own code answers it. A plain
    # modal's code answers through interaction.response, as it does without the
    # library, and a redraw before that would have taken the response.
    _redraw_answers: ClassVar[bool] = True

    @property
    def _shown_modal(self) -> discord.ui.Modal:
        """The modal discord.py shows."""
        return self

    def _first_input(self) -> Optional[discord.ui.Item]:
        """An input of the modal, the control an ``on_error()`` is told of."""
        first = next(iter(self._shown_modal.children), None)
        return getattr(first, "component", first)

    async def _auto_defer_timer(self, interaction: Interaction) -> bool:
        """Defer the submission if ``on_submit`` has not responded in time.

        discord.py's modal dispatch has no auto-defer; a slow async validator
        or the ``MODAL_SUBMITTED`` fan-out runs on the 3s interaction clock.
        Without this timer a slow validator drops the submit (10062).
        """
        return await ack_backstop(
            interaction, self.auto_defer_delay, owner=type(self._shown_modal).__name__, log=logger
        )

    async def _wait_beside(self, wait: Callable) -> bool:
        """Run discord.py's ``wait()`` with the opener's click turn given up, as ``Modal.wait()`` says."""
        from ..views._interaction import _TurnReleased

        view = self._opened_by
        if getattr(view, "release_turn", None) is None:
            return await wait()
        released = _TurnReleased(view, "Modal.wait()")
        async with released:
            self._paused_turn = released._turn
            try:
                return await wait()
            finally:
                if _destroyed():
                    raise
                self._paused_turn = None

    async def _take_submission(self, interaction, dispatch: Callable) -> None:
        """Arm the ack backstop before discord.py's dispatcher runs ``interaction_check``.

        discord.py's ``Modal._scheduled_task`` awaits ``interaction_check``
        before ``on_submit``, and ``on_error`` after either raises, so
        ``on_submit``'s own timer cannot cover a slow ``interaction_check``
        or ``on_error`` override. This arms a backstop for the whole
        dispatch and, in the ``finally``, acks any interaction the dispatch
        left unanswered. ``on_submit`` uses this backstop and arms its own
        only when called without it. ``dispatch`` runs discord.py's own.

        A submission from someone a library helper did not open this modal
        for is refused before discord.py writes its values onto the inputs:
        discord.py files a modal by its custom_id alone, so a second modal
        opened with the same ``custom_id=`` replaced this one, and the first
        person's submission arrived here.
        """
        if self._opened_for and interaction.user.id not in self._opened_for:
            await self._refuse_stale_submission(interaction)
            return
        defer_task = None
        if not interaction.response.is_done():
            defer_task = asyncio.create_task(self._auto_defer_timer(interaction))
        armed = _DISPATCH_BACKSTOP.set((interaction, defer_task))
        self._opener_tree = None
        opener = None if self._opened_by is None else self._opened_by._last_successor()
        if opener is not None:
            opener._note_click_arrived(interaction)
        replied: set = set()
        try:
            try:
                with _collect_replies(replied):
                    try:
                        refused = await self._opener_refuses(interaction)
                    except Exception as error:
                        # As discord.py treats its own check raising: reported, nothing runs.
                        await await_maybe(self.on_error(interaction, error))
                        refused = True
                    if not refused:
                        async with self._opener_turn(interaction):
                            try:
                                await self._load_opener()
                            except Exception as error:
                                await await_maybe(self.on_error(interaction, error))
                            else:
                                await dispatch()
                    if self._opened_by is not None:
                        # Refused by a check once acknowledged. The opener's runs before the
                        # submission's turn, so another click may hold it.
                        if (
                            refused
                            and self._opened_by._said_refused(interaction)
                            and self._opened_by._behind_another_click(interaction)
                        ):
                            await self._opened_by._put_back_checked_pick(interaction)
                        else:
                            await self._opened_by._put_back_refused_pick(
                                interaction, self._opened_by._pick_baseline(interaction)
                            )
            except (discord.InteractionResponded, discord.HTTPException) as failure:
                # Raised by on_error(): discord.py's dispatch catches everything
                # else. An answer through interaction.response after this timer
                # (or a defer earlier in the submission) acknowledged it would
                # leave the person with nothing and an unreported task error.
                late = isinstance(failure, discord.InteractionResponded) or failure.code == 40060
                if not late or _answered_on_screen(interaction, replied):
                    raise
                logger.warning(
                    f"on_error() of {type(self._shown_modal).__name__} answered through "
                    f"interaction.response after the submission was acknowledged "
                    f"({describe_discord_error(failure)}), so the default error reply was sent "
                    f"in its place. Reply through respond(), which sends a followup once the "
                    f"submission is acknowledged: by its timer {self.auto_defer_delay}s after it "
                    f"arrives, or by a defer earlier in the submission."
                )
                await self._reply_with_error(interaction)
        finally:
            if _destroyed():
                raise
            _DISPATCH_BACKSTOP.reset(armed)
            if defer_task is not None and not defer_task.done():
                defer_task.cancel()
            # Ack anything the dispatch left unanswered (an on_error() that sends
            # nothing). Reuses the is_done-aware post-submit helper.
            await self._safe_post_submit_defer(interaction)
            # A submission answered as an update reaches the opener's message
            # past the send's token, as a click does.
            if self._opened_by is not None:
                self._opened_by._last_successor()._adopt_handle(interaction)
            if opener is not None:
                opener._note_click_settled(interaction)

    async def _load_opener(self) -> None:
        """Load the data the opener still owes, before the submission's code reads it."""
        opener = self._opener()
        if getattr(opener, "_hear_owed", None) is not None and not opener._closed():
            await opener._hear_owed()

    def _opener_turn(self, interaction: Interaction):
        """The turn this submission takes on the view that opened it; no turn for any other opener."""
        if self._opened_by is None:
            return contextlib.nullcontext()
        return self._opened_by._dialog_turn(
            interaction, opened_in=self._opened_in, control=self._shown_modal
        )

    def _opener(self):
        """The panel a submission acts on: the screen now on the view that opened it, or its dynamic button."""
        if self._opened_by is not None:
            return self._opened_by._last_successor()
        return self._opened_by_button

    async def _opener_refuses(self, interaction: Interaction) -> bool:
        """Whether the opener's access check refuses this submission, which it answers itself.

        The check the click passed is read again, since a modal stays open for
        as long as Discord keeps it: a person removed from the panel, or one who
        lost a permission it requires, is refused here with the words a click
        gets, and the callback does not run.
        """
        opener = self._opener()
        if opener is None:
            return False
        button = self._opened_by_button if opener is self._opened_by_button else None
        if button is not None:
            # A check that raises is this modal's error, as a view's is.
            button._checking_submission = True
        try:
            allowed = await await_maybe(opener.interaction_check(interaction))
        finally:
            if _destroyed():
                raise
            if button is not None:
                button._checking_submission = False
            # A dynamic button's check arms a click's acknowledgement timer for
            # its callback to take over; a submission has a timer of its own.
            timer = getattr(button, "_ack_timer", None)
            if timer is not None and not timer.done():
                timer.cancel()
        return not allowed

    def _has_own_error_message(self) -> bool:
        return self.error_message != Modal.error_message

    async def _hand_error_to_opener(self, interaction: Interaction, error: Exception) -> bool:
        """Run the opener's ``on_error()``; ``False`` when no ``open_modal()`` opened this modal."""
        opener = self._opener()
        if opener is None:
            return False
        _explain_late_answer(
            error,
            interaction,
            owner=f"{type(self._shown_modal).__name__} {self.title!r}",
            delay=self.auto_defer_delay,
            fix="answer through respond(), which sends a followup then",
        )
        view = None if opener is self._opened_by_button else opener
        item = () if view is None else (self._first_input(),)
        # The submission holds the turn of the view that opened the modal. Another
        # screen on the panel has clicks of its own, which wait for its on_error().
        turn = (
            contextlib.nullcontext()
            if view is None or view is self._opened_by
            else view._dialog_turn(interaction, control=self._shown_modal)
        )
        asked: list = []
        before = interaction.response.is_done(), _answered_on_screen(interaction)
        failed = _FAILED_MODAL.set((interaction, self, asked))
        # A redraw in on_error() answers the submission in one request, as it does a click.
        acting = None if view is None else _CURRENT_INTERACTION.set(interaction)
        try:
            async with turn:
                with _collect_replies() as replied:
                    try:
                        with self._owing_opener_pick(
                            interaction, settled=False, found=self._opener_tree
                        ):
                            await opener._report_error(interaction, error, *item)
                    except Exception:
                        await self._answer_silent_error(interaction, before, replied, asked)
                        raise
                    # An on_error() that moved the panel to another screen has shown the person that.
                    if view is None or view._last_successor() is view:
                        await self._answer_silent_error(interaction, before, replied, asked)
        finally:
            if _destroyed():
                raise
            if acting is not None:
                _reset_var(_CURRENT_INTERACTION, acting)
            _reset_var(_FAILED_MODAL, failed)
        return True

    async def _answer_silent_error(
        self, interaction: Interaction, before: tuple, replied, asked: list
    ) -> None:
        """Tell the person their submission failed when the opener's ``on_error()`` showed them nothing.

        Discord closes a modal as it is submitted, so an acknowledgement alone
        reads as if the answer were kept. ``asked`` holds an entry when the
        default reply was already asked for: it had no words
        (``error_message = None``) or could not be sent. A pick that opened
        the modal is then still drawn back.

        ``before`` is whether the submission was answered, and had shown
        something, as ``on_error()`` was called: a reply the callback made
        before it failed says nothing of the failure. A handler that deferred
        the submission itself is taken to follow it up, as a callback is.
        """
        done, shown = before
        if id(interaction) in replied or (not shown and _answered_on_screen(interaction)):
            return
        dispatched = _DISPATCH_BACKSTOP.get()
        backstop = None if dispatched is None else dispatched[1]
        if not done and interaction.response.is_done() and not _acked_by(backstop):
            return
        if not asked:
            await self._reply_with_error(interaction)
        owed = None if id(interaction) in replied else self._owed_pick(interaction)
        if owed is not None:
            opener, found = self._opened_by, self._opener_tree
            await _answer_pick(
                opener,
                owed,
                interaction,
                opener._pick_baseline(interaction) if found is None else found[0],
                opener._picked_by,
                settled=False,
            )

    async def _reply_with_error(self, interaction: Interaction) -> None:
        """Send ``error_message``, the opener's when this modal sets none of its own."""
        text = self.error_message
        opener = self._opener()
        if opener is not None and not self._has_own_error_message():
            text = opener.error_message
        # A pick that opened the modal is drawn back first, as for a reply from the
        # callback, and only while the tree is as the callback found it.
        with self._owing_opener_pick(interaction, settled=False, found=self._opener_tree):
            await _send_error_reply(
                interaction,
                text,
                owner=f"{type(self._shown_modal).__name__} {self.title!r}",
                log=logger,
            )

    async def _refuse_stale_submission(self, interaction: Interaction) -> None:
        """Tell a person their submission reached a modal opened for someone else."""
        logger.warning(
            f"Modal {self.title!r} (custom_id {self.custom_id!r}) refused a submission "
            f"from user {interaction.user.id}, for whom it was not opened: another "
            f"modal opened with the same custom_id replaced theirs. Leave custom_id= "
            f"unset, or give each open a custom_id of its own."
        )
        try:
            if self.stale_submission_message is None:
                await trailing_ack(interaction, owner=type(self._shown_modal).__name__, log=logger)
            else:
                await respond_safe(interaction, self.stale_submission_message, ephemeral=True)
        except DISCORD_CALL_ERRORS as e:
            logger.debug(
                f"Could not answer the refused submission to {self.title!r}: "
                f"{describe_discord_error(e)}"
            )

    def _owed_pick(self, interaction: Interaction) -> Optional[int]:
        """The render number of a pick that opened this modal and is still owed, or None.

        A dropdown option that opens a modal leaves the pick on the client
        until the opener's message is edited, so the submission answers with
        the opener's render when it acts on that message.
        """
        opener = self._opened_by
        if opener is None or opener._pick_owed is None or not opener._acts_on_message(interaction):
            return None
        return opener._pick_owed

    def _owing_opener_pick(
        self, interaction: Interaction, *, settled: bool, found: Optional[tuple] = None
    ):
        """Mark ``interaction`` as owing the opener's render for the pick that opened this modal.

        ``settled`` for a reply made before the callback runs, which with no
        click on the opener running sends the opener's full render. A reply
        from the callback may come part-way through a change to the opener's
        tree, so it sends the tree only while it is as the callback found it:
        ``found`` holds that tree's digest, read before the callback ran, and
        without it the tree now is the one compared with.
        """
        owed = self._owed_pick(interaction)
        if owed is None:
            return _owing_pick(interaction, None, None)
        opener = self._opened_by
        return _owing_pick(
            interaction,
            opener,
            owed,
            baseline=opener._pick_baseline(interaction) if found is None else found[0],
            picked_by=opener._picked_by,
            settled=settled,
        )

    def _backstop_for(self, interaction: Interaction) -> tuple:
        """The timer acknowledging ``interaction``, and the one the caller must cancel, if it armed it.

        discord.py's modal dispatch arms none. A real submission's was armed
        earlier by ``_take_submission()`` with the same delay, so it fires
        first; ``submit()`` and a direct ``on_submit()`` call arm one here.
        """
        dispatched = _DISPATCH_BACKSTOP.get()
        if dispatched is not None and dispatched[0] is interaction and dispatched[1] is not None:
            return dispatched[1], None
        timer = asyncio.create_task(self._auto_defer_timer(interaction))
        return timer, timer

    def _answer_reaches_the_bot(self) -> bool:
        """Whether a submission runs code of the bot's own, not the library's alone.

        A form's Edit modal writes to its form, so once that has closed the
        answer has nowhere to go.
        """
        from ..views._interaction import _from_library

        return self.user_callback is not None and not _from_library(self.user_callback)

    async def _run_answered(
        self,
        interaction: Interaction,
        call: Optional[Callable],
        backstop,
        *,
        before=None,
        handled: bool = True,
    ) -> None:
        """Run the submission's own code, ``call()``, and answer the person for it.

        A redraw inside it answers the submission in one request, a reply or a
        redraw it left out is made up for, and a view that closed while the
        person typed says so. ``before`` runs first, outside the part that answers.
        ``handled`` is whether ``call()`` is the bot's own code, which picks the
        words of that notice.
        """
        stalled: dict = {}
        try:
            with _collect_stalled_renders() as stalled, _collect_skipped_answers() as skipped:
                if before is not None:
                    await before()

                # Read before the callback, which may close or move the view itself.
                closed_before = self._opened_by is not None and self._opened_by._closed()
                # A reply through respond() answers a pick that opened the
                # modal with the opener's render first, as the errors do.
                if self._opened_by is not None:
                    self._opener_tree = (self._opened_by._pick_baseline(interaction),)
                owing = self._owing_opener_pick(interaction, settled=False, found=self._opener_tree)
                # A re-render inside the callback answers the submission with
                # its edit, as it answers a click. Not a render the dispatch
                # above drove, which would take the answer from a callback
                # that replies or defers first; and not once the view has
                # closed, when the notice below is the answer.
                acting = (
                    _CURRENT_INTERACTION.set(interaction)
                    if self._redraw_answers and not closed_before
                    else None
                )
                try:
                    with _collect_replies() as replied, owing:
                        if call:
                            await await_maybe(call())
                except Exception:
                    if self._opened_by is not None:
                        await self._opened_by._put_back_refused_pick(
                            interaction, self._opener_tree[0]
                        )
                    raise
                finally:
                    if _destroyed():
                        raise
                    if acting is not None:
                        _CURRENT_INTERACTION.reset(acting)
                # A re-render the callback skipped as unchanged answers the
                # submission unless a click holds the view. This runs inside
                # the stalled-render block, so a stalled answer is sent again.
                # With nothing skipped, a modal a select pick opened is answered
                # by the opener's render: the client shows that pick until the
                # message is edited. The pick's own click may still be waiting
                # on this modal, and then the opener's tree goes only as the
                # pick left it.
                owed = None if skipped else self._owed_pick(interaction)
                if owed is not None:
                    opener = self._opened_by
                    baseline = opener._pick_baseline(interaction)
                    await _answer_pick(
                        opener, owed, interaction, baseline, opener._picked_by, settled=True
                    )
                    await opener._put_back_refused_pick(interaction, baseline)
                else:
                    await answer_with_skipped_render(skipped, interaction, take_lock=True)

            # The closed-view notice, unless the callback replied or deferred
            # the submission itself (the prelude to a raw followup, which
            # respond_safe does not see); a defer the backstop made does not count.
            deferred_itself = interaction.response.is_done() and not _acked_by(backstop)
            if closed_before and id(interaction) not in replied and not deferred_itself:
                await self._opened_by._answer_if_closed(
                    interaction, self._first_input(), handled=handled
                )
            # Ack the submission if nothing above responded. The validation-error
            # path already responded via respond() and returned; a fast callback
            # here may have edited via the channel endpoint without acking.
            await self._safe_post_submit_defer(interaction)
        finally:
            if _destroyed():
                raise
            # After a raise too, as a render that landed would have stayed. The
            # raise path is answered by on_error, so the response slot is left
            # to it: this edit goes through the view's message.
            await ship_stalled_renders(stalled)

    async def _safe_post_submit_defer(self, interaction: Interaction) -> None:
        """Acknowledge the modal submission if the callback left it unanswered.

        The submission's state dispatch has already landed, so a dead or
        already-acked interaction on the trailing ack must not turn a
        successful submit into an unhandled error routed to ``on_error``.
        """
        await trailing_ack(interaction, owner=type(self._shown_modal).__name__, log=logger)


def _awaitable_method(method):
    """``method``, a ``def`` or an ``async def``, as the coroutine method discord.py awaits.

    discord.py's dispatch awaits a modal's methods itself, so a plain ``def``
    ran and then failed on its return value.
    """
    bind = getattr(method, "__get__", None)

    async def call(self, *args):
        return await await_maybe((bind(self, type(self)) if bind is not None else method)(*args))

    return functools.update_wrapper(call, getattr(method, "__func__", method))


class Modal(discord.ui.Modal, StatefulComponent, _DialogSteps):
    """A modal with stateful inputs and auto-collected validation.

    Validators are attached per-field on each wrapped input (TextInput,
    Checkbox, CheckboxGroup, RadioGroup, SelectInput, FileUpload) and auto-collected
    at construction time -- building a ``Modal`` from these instances
    requires no further validator wiring. Raw ``discord.ui.TextInput``
    items are still accepted as an escape hatch for features the library
    does not yet wrap, but they cannot carry validators; use
    :class:`TextInput` with ``validators=[...]`` for any field that needs
    validation.

    Each wrapped input renders as a ``discord.ui.Label`` containing the
    inner component, so the modal's component tree carries
    ``ui.Label`` children for wrapped inputs and raw items for the
    escape hatch.

    A wrapped input's ``custom_id`` is ``input_`` plus its label's ASCII
    letters and digits. An input whose id an earlier input already holds
    (a label in another script, or one differing only in punctuation or
    case) takes a code made from its label after the id. Read submitted
    values from each input's ``.value`` / ``.values`` rather than by id.

    A modal takes one submission: discord.py stops it once a submission
    returns, so build a new one for each open. discord.py files an open
    modal by its ``custom_id`` alone, so a modal opened through a library
    helper refuses a submission from anyone it was not opened for, replying
    with ``stale_submission_message``.

    Parameters
    ----------
    title:
        The modal title shown to the user.
    inputs:
        List of wrapped CascadeUI inputs (``TextInput``, ``Checkbox``, ...)
        or raw ``discord.ui.TextInput`` / ``discord.ui.Label`` items.
    callback:
        Async function called with ``(interaction, values)`` after validation passes.
        If omitted, the interaction is deferred automatically.
    timeout:
        Modal timeout in seconds (``None`` for no timeout).
    view_id:
        If provided, a ``MODAL_SUBMITTED`` action is dispatched to the store
        with ``source_id`` set to the same view id, so custom reducers and
        subscribers can distinguish per-view submissions.
    custom_id:
        Forwarded to ``discord.ui.Modal``. Omit it to let discord.py
        generate one.

    The signature is closed: an unrecognized keyword raises ``TypeError``
    naming it. ``on_submit`` is the method discord.py subclasses override,
    so it is the natural wrong guess for ``callback``, and dropped
    silently it would leave the modal acknowledging every submission while
    running nothing.

    Raises:
        TypeError: An unrecognized keyword, a non-``str`` title, ``inputs``
            given as a single wrapper rather than a list, a ``callback``
            that cannot receive ``(interaction, values)``, an input
            carrying no ``custom_id`` and therefore no value to collect, a
            ``custom_id`` that is not a ``str``, or a ``timeout`` that is not a
            number.
        ValueError: An empty title, a ``custom_id`` over 100 characters,
            two inputs sharing a label or a ``custom_id``, or a ``timeout``
            that is NaN or negative. Two such inputs would collect their
            values under one key, and the second would silently replace
            the first.
    """

    # Ack backstop for discord.py's modal dispatch, which has no auto-defer
    # timer. A slow async validator or the MODAL_SUBMITTED fan-out runs on the
    # 3s interaction clock; this timer acks before the wall.
    auto_defer_delay: float = 2.5
    # Sent to a person whose submission reached a modal opened for someone
    # else; None acknowledges without a reply.
    stale_submission_message: Optional[str] = "This form is no longer open. Please open it again."
    # The text of the default reply to a submission whose validator, check, or callback
    # raised; None logs the error and sends nothing. Left as it is, the opener's
    # error_message is used.
    error_message: Optional[str] = "That didn't work because of an error in the bot."

    def __init_subclass__(cls, **kwargs):
        """Reject an unusable ``auto_defer_delay`` at subclass-definition time.

        A value at or below zero, the wrong type, or one at or past Discord's
        3s ack deadline silently defeats the ack backstop, so it fails when the
        subclass is defined rather than as a dropped interaction at runtime.
        Shares :func:`~cascadeui.utils.responses.validate_ack_delay` with the
        view side's ``_ACK_DELAY_ATTRS`` check.
        """
        super().__init_subclass__(**kwargs)
        check_private_names(cls)
        for name in ("interaction_check", "on_submit", "on_error"):
            if not is_async_callable(getattr(cls, name)):
                setattr(cls, name, _awaitable_method(inspect.getattr_static(cls, name)))
        validate_ack_delay(cls.__name__, "auto_defer_delay", cls.auto_defer_delay)
        for name in ("error_message", "stale_submission_message"):
            _check_message_text(f"{cls.__name__}.{name}", getattr(cls, name))

    def __init__(
        self,
        title: str,
        inputs: list,
        callback: Optional[Callable] = None,
        timeout: Optional[float] = None,
        view_id: Optional[str] = None,
        custom_id: Optional[str] = None,
    ):
        _validate_text("Modal", "title", title)
        _checked_timeout(type(self), timeout)
        _check_custom_id_length(custom_id, "Modal")
        if custom_id == "":
            raise ValueError(
                f"Modal custom_id is empty; Discord takes 1 to {_CUSTOM_ID_MAX_CHARS} "
                f"characters.\n  Fix: pass a non-empty id, or leave custom_id out to have "
                f"one generated."
            )
        # discord.py generates a custom_id when none is supplied, and its
        # sentinel default is not None, so the caller's value is forwarded
        # only when there is one.
        if custom_id is None:
            super().__init__(title=title, timeout=timeout)
        else:
            super().__init__(title=title, timeout=timeout, custom_id=custom_id)

        self.view_id = view_id
        # The view that opened this modal through open_modal(), if one did.
        self._opened_by = None
        # And the click turn it was opened in, which may be waiting for the submission.
        self._opened_in = None
        # The digest of that view's tree as the submission's callback found it, in a
        # tuple since a tree being rebuilt has none.
        self._opener_tree: Optional[tuple] = None
        # The dynamic button that opened it through its open_modal(), if one did.
        self._opened_by_button = None
        # The opener's click turn, while wait() has given it up.
        self._paused_turn = None
        # Ids of the people a library helper opened this modal for.
        self._opened_for: set = set()
        self.inputs: Dict[str, Any] = {}
        self.validators: Dict[str, List[Callable]] = {}
        # Pairs each wrapped CascadeUI input (TextInput, Checkbox, etc.)
        # with the inner discord.py component (extracted from the
        # ``ui.Label`` wrapper) so ``on_submit`` can write back to the
        # original instances without traversing the Label every time.
        self._wrapped_pairs: List[tuple] = []
        # Populated during ``on_submit``: {wrapper instance: submitted value}.
        # Preferred over the slug-keyed ``values`` dict passed to callbacks.
        self.values_by_input: Dict[Any, Any] = {}
        # The field each input answers, by field id, on a modal from_fields() built.
        self._field_specs: Dict[str, Dict[str, Any]] = {}

        # A single wrapper passed without its list is not iterable, so the
        # loop below fails on the argument rather than naming it.
        if isinstance(inputs, _WRAPPED_INPUT_TYPES):
            raise TypeError(
                f"Modal inputs must be a list, got a single "
                f"{type(inputs).__name__}.\n"
                f"  Fix: wrap it in a list, e.g. "
                f"inputs=[{type(inputs).__name__}(...)]."
            )
        for input_item in inputs:
            if isinstance(input_item, _WRAPPED_INPUT_TYPES):
                self._claim_input_id(input_item)
                label_wrapper = input_item._create_discord_component()
                inner = label_wrapper.component
                self.add_item(label_wrapper)
                self.inputs[input_item.custom_id] = input_item
                self._wrapped_pairs.append((input_item, inner))
                if input_item.validators:
                    self.validators[input_item.custom_id] = list(input_item.validators)
            else:
                # Raw items: ui.Label, ui.TextInput, or any other discord.py
                # modal-compatible component the user constructed directly.
                inner = _unwrap_label(input_item)
                self.add_item(input_item)
                if isinstance(input_item, discord.ui.TextDisplay):
                    # Shown as text; it submits nothing to collect.
                    continue
                if not hasattr(inner, "custom_id"):
                    raise TypeError(
                        f"Modal: {type(inner).__name__} carries no custom_id, so "
                        f"its value cannot be collected on submission.\n"
                        f"  Fix: pass an input component (a CascadeUI wrapper, "
                        f"or a raw discord.ui input, optionally inside a ui.Label), "
                        f"or a discord.ui.TextDisplay for text."
                    )
                self._reject_duplicate_input(inner.custom_id)
                self.inputs[inner.custom_id] = input_item

        # on_submit calls this with the collected values on every submit,
        # so a one-parameter callback is broken from the first one.
        require_value_callback(callback, "Modal", "callback", "values", optional=True)
        self.user_callback = callback

    @classmethod
    def from_fields(
        cls,
        title: str,
        fields: list,
        *,
        callback: Optional[Callable] = None,
        values: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        view_id: Optional[str] = None,
        custom_id: Optional[str] = None,
    ) -> "Modal":
        """Build a modal from the field list a ``FormView`` takes.

        Each field becomes the input a form's Edit modal gives it: a text
        box for ``text``, ``integer``, ``float`` and ``date``, a Yes/No radio
        group for ``boolean``, a radio group for ``select``, a checkbox group
        for ``multi_select``, and a dropdown for options those cannot hold.
        The callback receives the answers keyed by field id and parsed as a
        form's ``on_submit`` gets them: an ``int`` or ``float``, a date as
        its ISO text, ``True`` / ``False``, an option's value, a list of
        them, and ``None`` for a field left blank. A field's ``validators``
        run on the parsed answer. Text that does not parse is refused like a
        failing validator: the reply names the field and says what is wrong,
        in the field's ``invalid_message`` when it has one, and the callback
        does not run. A field's ``description`` shows under its label.

        Args:
            title: The modal title shown to the user.
            fields: Field dicts or ``FormField`` objects, at most five.
            callback: Called with ``(interaction, values)`` once every answer
                parses and passes its validators.
            values: Current answers by field id, which the modal opens on.
                A field left out opens on its ``default``. Text that does
                not fit a field's length bounds opens its box empty, and a
                pick its options do not offer opens unmarked.
            timeout, view_id, custom_id: As for :class:`Modal`.

        Returns:
            An instance of the class this is called on, built through its
            constructor's ``title``, ``inputs``, ``callback``, ``timeout``,
            ``view_id`` and ``custom_id``.

        Raises:
            TypeError: ``fields`` is not a list of dicts or ``FormField``
                objects, a field's ``id``, ``label``, ``type``, ``options``,
                ``validators``, ``description`` or ``invalid_message`` has
                the wrong type, a boolean field's
                ``default`` is not a bool, or ``values`` is not a mapping.
            ValueError: No fields or more than five, a select with no options
                or more than 25, two fields sharing an id or a label, an id
                that cannot be an input's ``custom_id``, a misspelled key, a
                ``default`` the field cannot hold, a key of ``values`` that
                is no field's id, or a field that sets ``group`` or
                ``secret``, which only a form's panel reads.
        """
        from ._fields import _dialog_inputs, _fields_for_dialog

        owner = f"{cls.__name__}.from_fields(...)"
        specs = _fields_for_dialog(owner, fields)
        modal = cls(
            title=title,
            inputs=_dialog_inputs(owner, specs, values),
            callback=callback,
            timeout=timeout,
            view_id=view_id,
            custom_id=custom_id,
        )
        modal._field_specs = {field["id"]: field for field in specs}
        for field in specs:
            if field.get("validators"):
                modal.validators[field["id"]] = list(field["validators"])
        return modal

    def add_item(self, item):
        """Add a component, refusing a button or a bare select: Discord rejects both in a modal."""
        if isinstance(_unwrap_label(item), discord.ui.Button):
            # It carries a custom_id, so the constructor's own check would
            # accept it, and Discord rejects the modal when it opens.
            raise TypeError(
                f"Modal: a Button is a message component, and Discord rejects "
                f"a modal that contains one.\n"
                f"  Fix: keep the button on the view that opens the modal, and "
                f"pass the modal input components only."
            )
        if isinstance(item, BaseSelect):
            # discord.py sends it in an action row, which a modal accepts
            # only around a text input.
            raise TypeError(
                f"Modal: a {type(item).__name__} passed on its own is sent "
                f"in an action row, and Discord accepts a select in a modal "
                f"only inside a ui.Label.\n"
                f"  Fix: pass SelectInput(label, select=...)."
            )
        inner = _unwrap_label(item)
        _validate_required_minimum(
            f"Modal: {type(inner).__name__}",
            getattr(inner, "required", False) is True,
            getattr(inner, "min_values", None),
        )
        return super().add_item(item)

    def _claim_input_id(self, item) -> None:
        """Give a wrapped input an id no earlier input on this modal holds.

        The id keeps only a label's ASCII letters and digits, so labels in
        another script, emoji, and labels that differ only in punctuation or
        case derive the same one. Such an input takes a code made from its
        whole label after the id, the same on every build. Two inputs
        sharing a label are refused, since nothing would tell their values
        apart, and so is a ``key`` an earlier input's id already holds.
        """
        holder = self.inputs.get(item.custom_id)
        if holder is None:
            return
        key = getattr(item, "key", None)
        if key is not None:
            raise ValueError(
                f"Modal: the key {key!r} is already the custom_id of the input "
                f"labeled {_label_text(holder)!r}, so one value would silently "
                f"replace the other.\n"
                f"  Fix: give each input its own key."
            )
        if _label_text(holder) == item.label:
            raise ValueError(
                f"Modal: two inputs share the label {item.label!r}, so one value "
                f"would silently replace the other.\n"
                f"  Fix: give each input its own label."
            )
        code = hashlib.blake2b(item.label.encode("utf-8"), digest_size=6).hexdigest()
        item.custom_id = f"{item.custom_id.rstrip('_')}_{code}"
        self._reject_duplicate_input(item.custom_id)

    def _reject_duplicate_input(self, custom_id: str) -> None:
        """Raise before a second input takes a custom_id one already holds.

        The second would silently replace the first in ``self.inputs``, and
        its submitted value would be lost at ``on_submit``.
        """
        if custom_id in self.inputs:
            held_by = _label_text(self.inputs[custom_id])
            raise ValueError(
                f"Modal: two inputs carry the custom_id {custom_id!r}"
                + (f" (the first is labeled {held_by!r})" if held_by else "")
                + ", so one value would silently replace the other.\n"
                f"  Fix: give each input its own custom_id."
            )

    def _parse_values(self, values: Dict[str, Any]) -> tuple:
        """Return the answers as the callback and validators take them, and those refused.

        The refused answers map a key to its list of failed
        :class:`~cascadeui.ValidationResult`, as :func:`validate_fields`
        returns them, and are listed in the reply with any validator's. A
        modal built from inputs hands the answers over as submitted and
        refuses none; one :meth:`from_fields` built parses each answer by its
        field's type.
        """
        if not self._field_specs:
            return values, {}
        from ._fields import _parsed_answers

        # Each answer is on the discord.py component its wrapper made.
        items = {wrapped.custom_id: inner for wrapped, inner in self._wrapped_pairs}
        return _parsed_answers(self._field_specs, items, values)

    async def wait(self) -> bool:
        """Wait until the modal is submitted or times out, as discord.py's ``wait()``.

        Called from a click on the view that opened the modal (through
        ``open_modal()``), it gives up that view's click turn while it waits
        and takes it back before returning, so other clicks on the view run
        in the meantime, as on a plain discord.py view, and the code after
        ``wait()`` runs after them. Discord sends nothing when the person
        closes the modal, so a dismissed modal's ``wait()`` never returns;
        holding the turn would stop every later click on the view. It is the
        view's ``release_turn()`` around discord.py's ``wait()``, so a timeout
        around it resumes the callback holding the turn again.
        """
        return await self._wait_beside(super().wait)

    async def _scheduled_task(self, interaction, components, resolved):
        dispatch = functools.partial(super()._scheduled_task, interaction, components, resolved)
        await self._take_submission(interaction, dispatch)

    def release_turn(self):
        """Give up the turn this modal's callback holds around a long wait, and take it back after.

        A modal's callback takes its turn with the clicks on the view that
        opened it, so a callback that waits a long time (a request to another
        service, a bulk delete) keeps every later click there waiting. This is
        that view's ``release_turn()``, for a ``Modal`` subclass that was not
        handed the view::

            class DeleteMessages(Modal):
                def __init__(self, channel):
                    super().__init__("Delete", [TextInput("Reason")], callback=self.delete)
                    self.channel = channel

                async def delete(self, interaction, values):
                    await self.respond(interaction, "Deleting...", ephemeral=True)
                    async with self.release_turn():
                        await self.channel.purge(limit=100)

        Does nothing for a modal no view opened, and wherever the view's
        own does nothing.
        """
        if self._opened_by is None:
            return contextlib.nullcontext()
        return self._opened_by.release_turn()

    async def on_error(self, interaction: Interaction, error: Exception, /) -> None:
        """Called when a validator, a check, or the callback of a submission raises.

        The default hands the error to the ``on_error()`` of the view or
        dynamic button that opened this modal, or of the screen that view's
        panel shows now. Unless that is overridden, the error is logged and the
        person gets an ephemeral embed of this modal's ``error_message``, or of
        the opener's when this modal sets none (``None`` sends nothing). An
        override that shows the person nothing is followed by the same reply. A
        modal no ``open_modal()`` opened logs the error and replies itself.

        Override to answer for this modal alone, replying through
        ``self.respond(interaction, ...)``; the submission is acknowledged
        after it when the override sends nothing.
        """
        if await self._hand_error_to_opener(interaction, error):
            return
        _explain_late_answer(
            error,
            interaction,
            owner=f"{type(self).__name__} {self.title!r}",
            delay=self.auto_defer_delay,
            fix="answer through respond(), which sends a followup then",
        )
        logger.error(
            f"Error in the modal {self.title!r} ({type(self).__name__}): {error}",
            exc_info=(type(error), error, error.__traceback__),
        )
        await self._reply_with_error(interaction)

    async def respond(
        self,
        interaction: Interaction,
        content=None,
        *,
        ephemeral: Optional[bool] = None,
        refused: bool = False,
        **kwargs,
    ) -> Optional[discord.Message]:
        """Send an interaction response, falling back to followup if already acked.

        ``on_submit`` arms an auto-defer timer before the validators and the
        user callback run, so a direct ``interaction.response.send_message``
        raises ``InteractionResponded`` once that timer has acked. This checks
        ``interaction.response.is_done()`` and routes to
        ``interaction.followup.send`` when the slot is already consumed. A
        ``Modal`` subclass overriding ``on_submit`` calls ``self.respond(...)``
        for replies; mirrors ``_StatefulMixin.respond``, returning the message
        the reply posted, or None when Discord returned none. With
        ``ephemeral`` left out, the ``ephemeral_replies`` of the view or
        dynamic button that opened this modal decides. ``refused=True`` turns
        down the select pick that opened this modal, so its dropdown goes back.
        """
        _require_bool(f"{type(self).__name__}.respond()", "refused", refused)
        owing = contextlib.nullcontext()
        if refused and self._opened_by is not None:
            self._opened_by._note_refused(interaction)
            owing = self._opened_by._owing_refusal(interaction)
        if ephemeral is None:
            ephemeral = getattr(self._opener(), "ephemeral_replies", False)
        with owing:
            return await respond_safe(interaction, content, ephemeral=ephemeral, **kwargs)

    async def on_submit(self, interaction: Interaction):
        """Handle modal submission with optional validation."""
        backstop, defer_task = self._backstop_for(interaction)
        try:
            # Collect values from the underlying discord.py components,
            # unwrapping ``ui.Label`` to reach the actual input carrying
            # the submitted value.
            values = {}
            for child in self.children:
                inner = _unwrap_label(child)
                if isinstance(inner, (discord.ui.TextInput, discord.ui.RadioGroup)):
                    values[inner.custom_id] = inner.value
                elif isinstance(inner, (discord.ui.CheckboxGroup, discord.ui.FileUpload)):
                    values[inner.custom_id] = inner.values
                elif isinstance(inner, BaseSelect):
                    wrapper = self.inputs.get(inner.custom_id)
                    values[inner.custom_id] = (
                        wrapper._answer(inner.values)
                        if isinstance(wrapper, SelectInput)
                        else inner.values
                    )
                elif isinstance(inner, discord.ui.Checkbox):
                    values[inner.custom_id] = inner.value

            # Discord accepts a required input holding only spaces, so it is
            # refused here. An empty value is left alone: a real submission
            # cannot carry one, and submit() leaves an unsupplied field as it was.
            blank = {
                inner.custom_id: (
                    getattr(self.inputs.get(inner.custom_id), "label", None)
                    or getattr(inner, "label", None)
                    or inner.custom_id
                )
                for inner in map(_unwrap_label, self.children)
                if isinstance(inner, discord.ui.TextInput)
                and inner.required
                and inner.value
                and not inner.value.strip()
            }
            # Each answer is read as the callback takes it before any validator
            # sees it; an answer refused there skips its validators and is
            # listed with theirs.
            values, errors = self._parse_values(values)
            if self.validators:
                field_defs = [
                    {
                        "id": field_id,
                        "validators": field_validators,
                        "required": getattr(self.inputs.get(field_id), "required", False),
                    }
                    for field_id, field_validators in self.validators.items()
                    if field_id not in blank and field_id not in errors
                ]
                errors = {**errors, **await validate_fields(values, field_defs)}
            if blank or errors:
                # The form cannot be reopened from a view that has closed, so
                # the notice replaces a list of fields to fix.
                if self._opened_by is not None and await self._opened_by._answer_if_closed(
                    interaction, self._first_input()
                ):
                    _SUBMIT_VERDICT.set(False)
                    return
                lines = [f"**{label}**: This field is required." for label in blank.values()]
                for field_id, field_errors in errors.items():
                    # Field label ("Emoji"), not the derived custom_id slug ("input_emoji").
                    field = self.inputs.get(field_id)
                    # A raw ui.Label carries its name as text.
                    name = getattr(field, "label", None) or _label_text(field) or field_id
                    for err in field_errors:
                        lines.append(f"**{name}**: {err.message}")
                # is_done-aware: the auto-defer timer may have acked during a
                # slow validator, so a bare send_message would raise
                # InteractionResponded. A pick that opened the modal is
                # answered with the opener's render before the errors.
                with self._owing_opener_pick(interaction, settled=True):
                    await self.respond(interaction, "\n".join(lines), ephemeral=True)
                _SUBMIT_VERDICT.set(False)
                return

            # After validation, so a rejected value never reaches the wrappers.
            _SUBMIT_VERDICT.set(True)
            self.values_by_input = {}
            for wrapped, discord_input in self._wrapped_pairs:
                if isinstance(wrapped, SelectInput):
                    wrapped.values = discord_input.values
                    self.values_by_input[wrapped] = wrapped.value
                elif isinstance(wrapped, (CheckboxGroup, FileUpload)):
                    wrapped.values = discord_input.values
                    self.values_by_input[wrapped] = discord_input.values
                else:
                    wrapped.value = discord_input.value
                    self.values_by_input[wrapped] = discord_input.value

            announce = None
            if self.view_id:

                async def announce():
                    from ..state.singleton import get_store

                    payload = {
                        "view_id": self.view_id,
                        "values": values,
                        "user_id": interaction.user.id,
                    }
                    await get_store().dispatch("MODAL_SUBMITTED", payload, source_id=self.view_id)

            await self._run_answered(
                interaction,
                self.user_callback and (lambda: self.user_callback(interaction, values)),
                backstop,
                before=announce,
                # A form's own Edit modal writes to the form, which has closed.
                handled=self._answer_reaches_the_bot(),
            )
        finally:
            if _destroyed():
                raise
            # Only the timer armed here: the dispatch's also covers on_error.
            if defer_task is not None and not defer_task.done():
                defer_task.cancel()

    async def submit(
        self, interaction: Interaction, values: Dict[str, Any], *, raise_errors: bool = True
    ) -> bool:
        """Drive a submission offline, through the pipeline a real one takes.

        For testing a modal without Discord, alongside ``on_load()``,
        ``validate()``, and ``cascadeui.testing.stub_client()``. A test that
        calls the stored callback itself skips what :meth:`on_submit` does
        first, the validators included, and passes on input they would have
        refused.

        This assigns the supplied values onto the underlying components
        and then calls :meth:`on_submit`, so whatever a real submission
        runs, this runs.

        Args:
            interaction: The interaction to hand the pipeline. A test
                double is expected here; nothing about this method
                requires a live one.
            values: Field values, keyed by either the input's ``label``
                ("Emoji") or its derived ``custom_id`` ("input_emoji").
                A custom_id is the identity and always resolves to its own
                input; a label is an alias, and takes only a name no
                custom_id has claimed. A field left out keeps whatever
                value it holds, so a test supplies only the fields it
                cares about; a choice never given a value holds its
                defaults, which the modal opens on.
                A choice takes its options' values (``"yes"``, not
                ``True``): a list of them for a raw select or a checkbox
                group, even one that takes a single pick, one value for a
                radio group, and either for a ``SelectInput`` that takes
                one. A role, channel, or member select takes ids or the
                objects.
            raise_errors: ``False`` returns ``False`` when a validator, a
                check, or the callback raised, for a test of the reply
                ``on_error()`` sends. ``on_error()`` runs either way, as for
                a real submission, and an error it raises itself is raised.

        Returns:
            ``True`` when the submission was accepted and the callback
            ran, ``False`` when a validator rejected it or it was refused
            where a real submission is: from someone the modal was not
            opened for, by the access check of the view or dynamic button
            that opened it, or by the modal's own ``interaction_check``. A
            rejection is not an error: it is the outcome under test.

            The verdict is what :meth:`on_submit` records as it runs, so
            a subclass overriding that method must call up to it. One that
            does not leaves nothing recorded, and is refused rather than
            reported as a rejection.

            The verdict is scoped to the calling task, so a submission
            arriving from Discord while this one is in flight cannot be
            read as its answer. The submitted values are not: they live on
            the components, as they do for a real submission, so drive one
            modal one submission at a time.

        Raises:
            Exception: What a validator, a check, or the callback raised,
                once ``on_error()`` has run, unless ``raise_errors`` is
                ``False``.
            TypeError: ``values`` is not a mapping, a choice's value is
                not text, or not a list of text for a raw select or a checkbox
                group, or ``raise_errors`` is not a bool.
            ValueError: A key matches no input on this modal, two keys
                name the same input (its label and its custom_id both), a
                choice's value is none of its options, or a list names an
                option twice, names more options than the input's
                ``max_values``, or names some but fewer than its
                ``min_values``.
                Raised before any value is written, so a mapping carrying
                one bad key leaves the modal untouched.
            RuntimeError: The component has no storage behind its value
                property, meaning discord.py moved the attribute; or the
                submit pipeline did not run, leaving no verdict to return.
                Both are raised rather than reported, since either would
                otherwise pass as an ordinary result.
        """
        if not isinstance(raise_errors, bool):
            raise TypeError(f"Modal.submit: raise_errors must be a bool, got {raise_errors!r}.")
        if not hasattr(values, "items"):
            raise TypeError(
                f"Modal.submit expects a mapping of field to value, got "
                f"{type(values).__name__}.\n"
                f"  Fix: pass {{'Field Label': value}} -- keys are an input's "
                f"label or its custom_id."
            )
        targets = self._resolve_submit_keys()

        # Resolved in full before anything is written, so a bad key leaves
        # the modal untouched rather than half-populated up to whichever
        # key the mapping happened to reach first.
        resolved = []
        claimed = {}
        for key, value in values.items():
            inner = targets.get(key)
            if inner is None:
                raise ValueError(
                    f"Modal.submit: no input named {key!r} on {self.title!r}.\n"
                    f"  Fix: key by an input's label or custom_id -- "
                    f"{sorted(targets)}"
                )
            if id(inner) in claimed:
                # Its label and its custom_id both name this input, and
                # assigning both would silently keep only the last.
                raise ValueError(
                    f"Modal.submit: {claimed[id(inner)]!r} and {key!r} both name "
                    f"the same input on {self.title!r}, so one value would be "
                    f"lost.\n"
                    f"  Fix: pass that field once."
                )
            claimed[id(inner)] = key
            wrapper = self.inputs.get(inner.custom_id)
            if isinstance(wrapper, SelectInput):
                # Given as the callback receives it: one value, or None for an empty one.
                if not wrapper.takes_many and not isinstance(value, (list, tuple)):
                    value = [] if value is None else [value]
                if not isinstance(value, (list, tuple)):
                    raise TypeError(
                        f"Modal.submit: {key!r} takes a list of picks, got "
                        f"{type(value).__name__}.\n  Fix: pass a list, empty for none."
                    )
                _check_pick_count(inner, key, value)
            _check_option_values(inner, key, value)
            if _is_typed_select(inner):
                value = self._picked_objects(interaction, inner, key, value)
            resolved.append((inner, key, value))
        # Refused where a real submission is, before its values are written.
        if self._opened_for and interaction.user.id not in self._opened_for:
            await self._refuse_stale_submission(interaction)
            return False
        # Armed for the whole submission, as a real one's is: on_submit() acknowledges
        # nothing it raises from, so on_error() answers the submission itself.
        timer = asyncio.create_task(self._auto_defer_timer(interaction))
        armed = _DISPATCH_BACKSTOP.set((interaction, timer))
        failed: list = []
        try:
            if await self._reported(interaction, self._opener_refuses(interaction), failed):
                return False
            async with self._opener_turn(interaction):
                await self._reported(interaction, self._load_opener(), failed)
                return await self._submit_in_turn(interaction, resolved, claimed, targets, failed)
        except Exception as error:
            if raise_errors or not any(error is one for one in failed):
                raise
            return False
        finally:
            if _destroyed():
                raise
            _DISPATCH_BACKSTOP.reset(armed)
            timer.cancel()
            await self._safe_post_submit_defer(interaction)

    async def _reported(self, interaction, step, failed: list):
        """Await one step of :meth:`submit`, handing what it raises to ``on_error()`` as discord.py does."""
        try:
            return await step
        except Exception as error:
            await await_maybe(self.on_error(interaction, error))
            failed.append(error)
            raise

    async def _submit_in_turn(self, interaction, resolved, claimed, targets, failed) -> bool:
        """The rest of :meth:`submit`, from the modal's own check on, in the opener's turn."""

        async def check():
            return await await_maybe(self.interaction_check(interaction))

        if not await self._reported(interaction, check(), failed):
            return False
        # A choice left out and never given a value holds the options the
        # modal opened on, as a text box holds its default. "Never given" is
        # read from what earlier submits wrote: a choice one of them cleared
        # holds the same empty value and keeps it.
        written = self.__dict__.setdefault("_submitted_inputs", set())
        inputs = {id(i): i for i in targets.values()}
        for inner in inputs.values():
            if id(inner) in claimed or id(inner) in written:
                continue
            if _is_typed_select(inner):
                opened = inner.default_values
                if opened and not inner._values:
                    picks = self._picked_objects(interaction, inner, inner.custom_id, opened)
                    _assign_submitted_value(inner, inner.custom_id, picks)
            elif _opening_options(inner) is not None:
                prop = "values" if hasattr(type(inner), "values") else "value"
                if getattr(inner, f"_{prop}", None) in (None, []):
                    picked = _opening_options(inner)
                    opened = picked if prop == "values" else (picked[0] if picked else None)
                    _assign_submitted_value(inner, inner.custom_id, opened)
        for inner, key, value in resolved:
            _assign_submitted_value(inner, key, value)
        written.update(inputs)

        # on_submit records its decision at both points where it decides,
        # into a channel scoped to this task, so this call's recording is
        # the only one it can read. Reading the outcome this way keeps the
        # production path unaware that anything is driving it offline.
        token = _SUBMIT_VERDICT.set(None)
        try:
            await self._reported(interaction, self.on_submit(interaction), failed)
            verdict = _SUBMIT_VERDICT.get()
        finally:
            if _destroyed():
                raise
            _SUBMIT_VERDICT.reset(token)
        if verdict is None:
            # Nothing recorded a decision, so the submit pipeline did not
            # run. No comparison of classes can detect that up front: the
            # call dispatches through the instance, and a subclass that
            # calls up records its verdict exactly as this class does.
            raise RuntimeError(
                f"Modal.submit got no verdict from {type(self).__name__}: "
                f"the submit pipeline did not run, so the validators never "
                f"ran and nothing recorded whether the input was accepted.\n"
                f"  Fix: an on_submit override must await "
                f"super().on_submit(interaction), which runs the validators "
                f"and the callback, before doing its own work."
            )
        return verdict

    def _picked_objects(self, interaction, inner, key: str, picks) -> list:
        """The roles, channels, or members :meth:`submit` was given, as discord.py builds them.

        An id, which Discord never hands a callback, becomes the object it
        names, as :func:`cascadeui.testing.pick` makes it; an object passes
        as it is.
        """
        from ..testing import _picks_as_resolved

        if isinstance(picks, (str, bytes)) or not isinstance(picks, (list, tuple)):
            raise TypeError(
                f"Modal.submit: {key!r} takes a list of picks, got {type(picks).__name__}.\n"
                f"  Fix: pass a list, empty for none."
            )
        _check_pick_count(inner, key, picks)
        opener = self._opened_by
        in_server = interaction.guild_id is not None or (
            opener is not None and opener.guild_id is not None
        )
        return _picks_as_resolved("Modal.submit()", interaction, inner, picks, in_server)

    def _resolve_submit_keys(self):
        """Map every name :meth:`submit` accepts to the component it sets.

        ``self.inputs`` is the modal's identity map: keyed by custom_id,
        carrying raw escape-hatch items alongside wrapped ones, and the
        same key space as the ``values`` mapping the callback receives.
        Building from it is what lets ``submit`` reach a raw input at all.

        Identities register first, aliases second. A raw item carries
        whatever custom_id its author chose, so a label can name an input
        already spoken for; the identity wins and the alias is simply not
        registered. Refusing the name instead would leave the input
        holding it reachable by nothing, since that name is the only one
        it has. A label two inputs share names neither of them: registering
        it would send the value to whichever was listed first, and both
        still answer to their own custom_id.

        Returns:
            Every accepted name mapped to the component it writes.
        """
        # For a wrapped input, self.inputs holds the CascadeUI wrapper,
        # whose .value is a plain attribute written back after a submit.
        # The component that CARRIES the submitted value is the discord.py
        # one underneath, which _wrapped_pairs pairs it with.
        inner_for = {wrapped: inner for wrapped, inner in self._wrapped_pairs}

        targets = {}
        for custom_id, item in self.inputs.items():
            targets[custom_id] = inner_for.get(item) or _unwrap_label(item)

        # Aliases second, once every identity is claimed.
        claimed_labels = {}
        for custom_id, item in self.inputs.items():
            label = _label_text(item)
            if not label or label in targets:
                continue
            if label in claimed_labels:
                claimed_labels[label] = None
            else:
                claimed_labels[label] = inner_for.get(item) or _unwrap_label(item)
        for label, inner in claimed_labels.items():
            if inner is not None:
                targets[label] = inner
        return targets


class _PlainDialog(_DialogSteps):
    """A plain ``discord.ui.Modal`` the library opened, taking :class:`Modal`'s steps.

    Put on the instance, so the class stays the caller's: discord.py finds
    ``_scheduled_task``, ``on_submit``, ``on_error``, and ``wait`` on the
    modal, and each runs the modal's own inside the shared steps.
    """

    error_message = Modal.error_message
    stale_submission_message = Modal.stale_submission_message

    _redraw_answers = False

    def __init__(self, modal: discord.ui.Modal) -> None:
        self._modal = modal
        self._opened_by = self._opened_in = self._opened_by_button = None
        self._paused_turn = None
        self._opened_for: set = set()
        self._opener_tree: Optional[tuple] = None
        self._left_unanswered = None
        self._own_task = modal._scheduled_task
        self._own_submit = modal.on_submit
        self._own_error = modal.on_error
        self._own_check = modal.interaction_check
        self._own_wait = modal.wait
        modal._scheduled_task = self._scheduled_task
        modal.on_submit = self.on_submit
        modal.on_error = self.on_error
        modal.interaction_check = self._run_own_check
        modal.wait = self.wait

    @property
    def _shown_modal(self) -> discord.ui.Modal:
        return self._modal

    @property
    def title(self) -> str:
        return self._modal.title

    @property
    def custom_id(self) -> str:
        return self._modal.custom_id

    @property
    def auto_defer_delay(self) -> float:
        opener = self._opener()
        return Modal.auto_defer_delay if opener is None else opener.auto_defer_delay

    async def _scheduled_task(self, interaction, components, resolved):
        dispatch = functools.partial(self._own_task, interaction, components, resolved)
        await self._take_submission(interaction, dispatch)

    async def _run_own_check(self, interaction: Interaction, /) -> bool:
        return await await_maybe(self._own_check(interaction))

    async def on_submit(self, interaction: Interaction):
        backstop, defer_task = self._backstop_for(interaction)
        try:
            await self._run_answered(interaction, lambda: self._own_submit(interaction), backstop)
        finally:
            if _destroyed():
                raise
            if defer_task is not None and not defer_task.done():
                defer_task.cancel()

    async def on_error(self, interaction: Interaction, error: Exception, /) -> None:
        """Run the class's own ``on_error()``, or the opener's when the class defines none."""
        own = getattr(self._own_error, "__func__", None) is not discord.ui.Modal.on_error
        if not own and await self._hand_error_to_opener(interaction, error):
            return
        _explain_late_answer(
            error,
            interaction,
            owner=f"{type(self._modal).__name__} {self._modal.title!r}",
            delay=self.auto_defer_delay,
            fix="answer through respond() of the view that opened it, or respond_safe(), which "
            "send a followup then",
        )
        await await_maybe(self._own_error(interaction, error))
        if own:
            self._left_unanswered = interaction
        else:
            await self._reply_with_error(interaction)

    async def _safe_post_submit_defer(self, interaction: Interaction) -> None:
        # An on_error() of the caller's that sent nothing: acknowledged, the modal
        # would close as if it had been saved, where Discord says it went wrong.
        if self._left_unanswered is not interaction:
            await super()._safe_post_submit_defer(interaction)

    async def wait(self) -> bool:
        return await self._wait_beside(self._own_wait)


def _steps_of(modal: discord.ui.Modal) -> _DialogSteps:
    """The object holding what the library records about ``modal``, made for a plain one at its first open.

    A plain modal's is kept under one name of the library's own, so nothing the
    caller's class stores on itself is read or replaced.
    """
    if isinstance(modal, _DialogSteps):
        return modal
    _refuse_no_modal(modal)
    steps = vars(modal).get("_cascadeui_steps")
    if steps is None:
        steps = modal._cascadeui_steps = _PlainDialog(modal)
    return steps
