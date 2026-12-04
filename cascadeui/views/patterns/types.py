# // ========================================( Modules )======================================== // #


"""Public typed-schema surface for form, wizard, and roles patterns.

The dataclasses declared here carry typed ``FormView`` / ``WizardView``
/ ``RolesLayoutView`` inputs and validate them at class-definition
time. The existing ``fields=[dict, ...]`` / ``steps=[dict, ...]`` dict
APIs remain valid for form and wizard; patterns normalize either shape
into the same internal dict list at construction. Roles uses the
typed ``RoleCategory`` exclusively because cardinality flags
(``exclusive``, ``required``) benefit from dataclass validation.

Public exports (also re-exported from ``cascadeui``):

    - ``FormField`` -- typed dataclass for a single form field
    - ``WizardStep`` -- typed dataclass for a single wizard step
    - ``FormSchema`` -- base class for declarative form definitions
    - ``WizardSchema`` -- base class for declarative wizard definitions
    - ``RoleCategory`` -- typed dataclass for a role-assign category
"""

import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from dataclasses import fields as dataclass_fields
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple, Union

import discord

from ...components.base import _check_button_styles, _describe_callback
from ...utils.guards import (
    _CUSTOM_ID_MAX_CHARS,
    _called_too_soon,
    _is_blank,
    _refuse_misspelled_keys,
    _require_nonempty_str,
    coerce_colour,
    normalize_mapping,
)
from ...utils.hooks import can_accept_positional, is_async_callable
from ...utils.strings import slugify
from ...validation import _check_validators

# // ========================================( FormField )======================================== // #


_FIELD_TYPES: FrozenSet[str] = frozenset(
    {"text", "integer", "float", "date", "boolean", "select", "multi_select"}
)


def _validate_field_values(label: str, field_id, field_label, field_type) -> None:
    """Check one form field's identity and type, whatever declared it.

    Shared by :class:`FormField` and the raw-dict path. An unrecognised
    type rendered no control and a missing id surfaced wherever the value
    was first keyed, so the dict form failed later and more quietly than
    the typed one for the same mistake.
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
        # "valeu" stored the label, which the value defaults to.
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


@dataclass
class FormField:
    """Typed declaration of a single form field.

    Accepted by ``FormView`` / ``FormLayoutView`` in place of a raw dict::

        fields = [
            FormField(id="name", label="Your name", required=True),
            FormField(id="age", label="Your age", type="integer", min_value=0),
        ]
        FormView(fields=fields)

    The dataclass lowers to the same dict the pattern has always consumed
    via :meth:`to_dict`, so every existing helper (``_collect_modal_fields``,
    ``_parse_field_value``, ``_format_field_value``) keeps working without
    modification.

    Validation runs in ``__post_init__``: unknown ``type`` values raise
    ``ValueError`` at construction time rather than at first click.

    ``secret=True`` masks the field's value in the form display (a password
    or token), so it renders as fixed dots instead of the entered text.
    Discord modals cannot mask the input itself, so this covers the display
    only.

    Subclassing note: ``FormField`` follows standard dataclass inheritance
    rules. Adding a new *required* field in a subclass triggers Python's
    "non-default argument follows default argument" ``TypeError`` because
    the parent class's optional fields all carry defaults. To extend
    ``FormField``, either add only optional fields (with defaults) or
    redeclare the full field order in the subclass using
    ``@dataclass(kw_only=True)``.
    """

    id: str
    label: str
    type: str = "text"
    required: bool = False
    default: Any = None
    placeholder: Optional[str] = None
    min_length: Optional[int] = None
    max_length: Optional[int] = None
    min_value: Optional[float] = None
    max_value: Optional[float] = None
    options: Optional[List[Any]] = None
    max_values: Optional[int] = None
    validators: Optional[List[Callable]] = None
    style: Optional[discord.TextStyle] = None
    group: Optional[str] = None
    secret: bool = False

    def __post_init__(self) -> None:
        _validate_field_values("FormField", self.id, self.label, self.type)
        _validate_field_options("FormField", self.id, self.type, self.options)
        if self.validators is not None:
            self.validators = _check_validators(
                f"FormField (field id={self.id!r})", self.validators
            )

    def to_dict(self) -> Dict[str, Any]:
        """Return the dict shape the form pattern consumes internally.

        Keys whose value is ``None`` are stripped so the dict matches the
        hand-written shape the pattern has always accepted. ``validators``
        and ``options`` are kept as ``None`` only when explicitly absent.
        """
        out: Dict[str, Any] = {}
        for f in dataclass_fields(self):
            value = getattr(self, f.name)
            if value is None:
                continue
            out[f.name] = value
        return out


# // ========================================( WizardStep )======================================== // #


# What the wizard calls each step callable with, and the fix for one that
# cannot take it.
_STEP_CALLS = {
    "builder": (
        0,
        "no arguments",
        "the wizard calls it with no arguments to draw the step; bind what it "
        "reads (a bound method, or functools.partial).",
    ),
    "validator": (
        0,
        "no arguments",
        "the wizard calls it with no arguments when Next is pressed; read the "
        "step's inputs from the view (a bound method).",
    ),
    "condition": (
        1,
        "(view)",
        "accept the view: the wizard passes itself so the predicate can read step state.",
    ),
}


def _validate_step_arity(label: str, key: str, fn, name_note: str = "") -> None:
    """Refuse a step callable the wizard cannot call.

    Each runs on a click: the builder when its step is drawn, the validator
    on Next, the condition on every move. A wrong builder or validator
    would raise from inside the library partway through a user's run,
    naming a lambda rather than the step; a wrong condition would raise
    inside the visibility check, which treats a raising predicate as
    visible, so the step it meant to hide would render with a warning as
    the only trace.
    """
    if fn is None:
        return
    arity, call, fix = _STEP_CALLS[key]
    if can_accept_positional(fn, arity) is not False:
        return
    raise TypeError(
        f"{label}.{key} {_describe_callback(fn)} cannot be called with "
        f"{call}{name_note}.\n"
        f"  Fix: {fix}"
    )


def _validate_step_callables(label: str, step: Dict[str, Any]) -> None:
    """Check the callables a raw step dict declares, if it declares them.

    Narrower than :class:`WizardStep`'s own checks on purpose. The dict form
    reads ``name`` only for the progress header's heading, which a step
    without a text name goes without, and a step with no builder is a
    supported shape that draws no content of its own.
    What is not supported is a value under one of those keys that cannot be
    called: the builder would crash at render, the validator on Next, and the
    condition would be swallowed by the visibility guard with its step shown
    regardless.
    """
    for key in ("builder", "validator", "condition"):
        value = step.get(key)
        if value is None:
            continue
        if not callable(value):
            raise TypeError(
                f"{label}.{key} must be callable or absent, got "
                f"{type(value).__name__}{_called_too_soon(value)}"
            )
    condition = step.get("condition")
    if condition is not None and is_async_callable(condition):
        raise TypeError(
            f"{label}.condition must be synchronous; load async data in the "
            f"view's on_load() and have the predicate read the result."
        )
    for key in ("builder", "validator", "condition"):
        _validate_step_arity(label, key, step.get(key))


def _validate_step_values(label: str, name, builder, validator, condition) -> None:
    """Check one wizard step's callables and name, whatever declared it.

    Shared by :class:`WizardStep` and the raw-dict path so both answer the
    same way. The dict form is a documented alternative, not a lesser one,
    and left unchecked it would fail later and mostly in silence: a step with
    no builder would render as an empty page, a non-callable condition would
    be swallowed by the visibility guard and shown anyway, and only a
    non-callable builder would raise at all.
    """
    _require_nonempty_str(name, f"{label}.name must be a non-empty string (got {name!r})")
    if not callable(builder):
        raise TypeError(
            f"{label}.builder must be callable (step name={name!r}, "
            f"got {type(builder).__name__}){_called_too_soon(builder)}"
        )
    for field_name, value in (("validator", validator), ("condition", condition)):
        if value is not None and not callable(value):
            raise TypeError(
                f"{label}.{field_name} must be callable or None "
                f"(step name={name!r}, got {type(value).__name__}){_called_too_soon(value)}"
            )
    # The visibility check reads the predicate's answer synchronously, so an
    # async one returns a coroutine, and a coroutine is truthy: the step
    # renders whatever the predicate would have said.
    if condition is not None and is_async_callable(condition):
        raise TypeError(
            f"{label}.condition must be synchronous (step name={name!r}); "
            f"load async data in the view's on_load() and have the predicate "
            f"read the result."
        )
    for key, value in (("builder", builder), ("validator", validator), ("condition", condition)):
        _validate_step_arity(label, key, value, f" (step name={name!r})")


@dataclass
class WizardStep:
    """Typed declaration of a single wizard step.

    Accepted by ``WizardView`` / ``WizardLayoutView`` in place of a raw dict::

        steps = [
            WizardStep(name="Welcome", builder=self.build_welcome),
            WizardStep(name="Config", builder=self.build_config, validator=self.check_config),
            WizardStep(name="Confirm", builder=self.build_confirm),
        ]
        WizardView(steps=steps)

    The dataclass lowers to the same dict the pattern has always consumed
    via :meth:`to_dict`. ``builder`` is required; ``validator`` and
    ``condition`` are optional and match the dict-API semantics exactly.
    """

    name: str
    builder: Callable
    validator: Optional[Callable] = None
    condition: Optional[Callable] = None

    def __post_init__(self) -> None:
        _validate_step_values("WizardStep", self.name, self.builder, self.validator, self.condition)

    def to_dict(self) -> Dict[str, Any]:
        """Return the dict shape the wizard pattern consumes internally."""
        out: Dict[str, Any] = {"name": self.name, "builder": self.builder}
        if self.validator is not None:
            out["validator"] = self.validator
        if self.condition is not None:
            out["condition"] = self.condition
        return out


# // ========================================( FormSchema / WizardSchema )======================================== // #


class FormSchema:
    """Base class for declarative form definitions.

    Subclasses override :meth:`get_fields` to supply the list of
    :class:`FormField` instances. A schema instance is passed to
    ``FormView`` / ``FormLayoutView`` via the ``schema=`` kwarg::

        class ProfileSchema(FormSchema):
            def get_fields(self):
                return [
                    FormField(id="name", label="Your name", required=True),
                    FormField(id="bio", label="Bio", type="text"),
                ]

        FormLayoutView(schema=ProfileSchema())

    The schema object is stateless aside from what the subclass chooses to
    store; ``FormView`` calls ``get_fields()`` once at construction and
    converts the result through ``FormField.to_dict()``.
    """

    def get_fields(self) -> List[FormField]:
        """Subclasses return the list of ``FormField`` instances."""
        raise NotImplementedError(
            f"{type(self).__name__} must override get_fields() " f"to return a list[FormField]."
        )


class WizardSchema:
    """Base class for declarative wizard definitions.

    Subclasses override :meth:`get_steps` to supply the list of
    :class:`WizardStep` instances. A schema instance is passed to
    ``WizardView`` / ``WizardLayoutView`` via the ``schema=`` kwarg::

        class SetupSchema(WizardSchema):
            def __init__(self, view):
                self.view = view

            def get_steps(self):
                return [
                    WizardStep(name="Welcome", builder=self.view.build_welcome),
                    WizardStep(name="Config", builder=self.view.build_config,
                               validator=self.view.validate_config),
                    WizardStep(name="Confirm", builder=self.view.build_confirm),
                ]

        WizardLayoutView(schema=SetupSchema(self))

    The schema holds no wizard state -- it is a recipe for step
    construction. Per-step values live on the view as they always have.
    """

    def get_steps(self) -> List[WizardStep]:
        """Subclasses return the list of ``WizardStep`` instances."""
        raise NotImplementedError(
            f"{type(self).__name__} must override get_steps() " f"to return a list[WizardStep]."
        )


# // ========================================( RoleCategory )======================================== // #


# The part of a role button's id that names its category: the click template
# captures these characters, so a key holds only these.
_ROLE_SLUG_PATTERN = r"[a-z0-9_\-]+"


def _category_slug(name: str) -> str:
    """Normalize a category name to a custom_id-safe slug.

    A name with no ASCII letter or digit (Cyrillic, CJK, emoji alone) slugs to
    nothing, and a button id with an empty slug never matches the click
    template, so such a name takes a digest of itself, the same in every
    process.
    """
    slug = slugify(name)
    if slug:
        return slug
    return "c" + hashlib.blake2b(name.encode("utf-8"), digest_size=6).hexdigest()


@dataclass
class RoleCategory:
    """Typed declaration of a single role-assign category.

    Accepted by ``RolesLayoutView`` / ``PersistentRolesLayoutView`` via
    the class-level ``categories`` attribute::

        class MyRoles(PersistentRolesLayoutView):
            categories = [
                RoleCategory(
                    name="Colors",
                    roles={"Red": 111, "Blue": 222, "Green": 333},
                    exclusive=True,
                    color=discord.Color.red(),
                ),
            ]

    Cardinality is controlled by two orthogonal flags:

    - ``exclusive``: at most one role in the category may be active.
      Selecting another removes the previously-active one (swap).
    - ``required``: at least one role in the category must stay active.
      Removing the last role is rejected.

    The four combinations (free / radio-optional / required-checkbox /
    radio-required) all produce valid cardinality behavior; the pattern
    enforces whichever constraints are set.

    Each role button's id is ``roles:{key}:{role_id}``. Without a ``key``
    the middle part is made from the name, so renaming the category gives
    its buttons new ids. A persistent panel is redrawn with them when it is
    restored. On any other panel already posted, the buttons answer that the
    panel is out of date until it is posted again. A ``key`` keeps
    the ids whatever the name says, and tells apart two names that would
    otherwise make the same id (``"Games!"`` and ``"games"``).

    ``roles`` maps each button's label to its role id, as a mapping or as
    ``(label, role_id)`` pairs; the category keeps its own copy, in the
    order given, and pairs that repeat a label raise ``ValueError``.

    Validation at class-definition time: ``name`` and ``roles`` are
    required and non-empty; ``roles`` values must be integers (role
    IDs); ``exclusive`` and ``required`` must be booleans; ``color`` is
    ``None``, a ``discord.Colour``, or a 24-bit int, which becomes a
    ``Colour``; ``key`` is ``None`` or lowercase letters, digits, ``_``
    and ``-``; and every button id fits Discord's 100 characters.
    """

    name: str
    roles: Union[Mapping[str, int], Iterable[Tuple[str, int]]]
    exclusive: bool = False
    required: bool = False
    color: Optional[discord.Color] = None
    button_style: Optional[discord.ButtonStyle] = None
    icon: Optional[str] = None
    description: Optional[str] = None
    key: Optional[str] = None

    def __post_init__(self) -> None:
        _require_nonempty_str(
            self.name, f"RoleCategory.name must be a non-empty string (got {self.name!r})"
        )
        # A copy in the order given: the panel's buttons and its click handler
        # read the category after its class is defined and checked.
        self.roles = dict(
            normalize_mapping(self.roles, owner=f"RoleCategory {self.name!r}", param="roles")
        )
        if not self.roles:
            raise ValueError(f"RoleCategory.roles must not be empty (category name={self.name!r})")
        labels: Dict[int, str] = {}
        for role_name, role_id in self.roles.items():
            _require_nonempty_str(
                role_name,
                f"RoleCategory.roles keys must be non-empty strings "
                f"(category name={self.name!r}, got key {role_name!r})",
            )
            if not isinstance(role_id, int) or isinstance(role_id, bool):
                raise TypeError(
                    f"RoleCategory.roles values must be integer role IDs "
                    f"(category name={self.name!r}, role label={role_name!r}, "
                    f"got {type(role_id).__name__}: {role_id!r})"
                )
            if role_id in labels:
                raise ValueError(
                    f"RoleCategory {self.name!r} lists role {role_id} under both "
                    f"{labels[role_id]!r} and {role_name!r}; a category has one button per "
                    f"role, and two would share the button id roles:<slug>:{role_id}.\n"
                    f"  Fix: keep one label for the role."
                )
            labels[role_id] = role_name
        if self.description is not None and not isinstance(self.description, str):
            raise TypeError(
                f"RoleCategory.description must be a str or None "
                f"(category name={self.name!r}, got {type(self.description).__name__})"
            )
        if not isinstance(self.exclusive, bool):
            raise TypeError(
                f"RoleCategory.exclusive must be a bool "
                f"(category name={self.name!r}, got {type(self.exclusive).__name__})"
            )
        if not isinstance(self.required, bool):
            raise TypeError(
                f"RoleCategory.required must be a bool "
                f"(category name={self.name!r}, got {type(self.required).__name__})"
            )
        if self.button_style is not None:
            _check_button_styles(f"RoleCategory {self.name!r}", button_style=self.button_style)
        # Checked here rather than when the card is built at send, as card() takes it.
        self.color = coerce_colour(self.color, owner=f"RoleCategory {self.name!r}", param="color")
        if self.key is not None:
            if not isinstance(self.key, str):
                raise TypeError(
                    f"RoleCategory.key must be a str or None "
                    f"(category name={self.name!r}, got {type(self.key).__name__}: {self.key!r})"
                )
            if not re.fullmatch(_ROLE_SLUG_PATTERN, self.key):
                raise ValueError(
                    f"RoleCategory.key must be lowercase letters, digits, '_' and '-', the "
                    f"characters a role button's id carries, and not empty "
                    f"(category name={self.name!r}, got {self.key!r})"
                )
        slug = self._slug()
        longest = max(len(f"roles:{slug}:{role_id}") for role_id in self.roles.values())
        if longest > _CUSTOM_ID_MAX_CHARS:
            room = _CUSTOM_ID_MAX_CHARS - (longest - len(slug))
            middle = "its key" if self.key is not None else "made from its name"
            raise ValueError(
                f"RoleCategory {self.name!r}: its button ids, roles:{slug}:<role id>, run to "
                f"{longest} characters, over Discord's {_CUSTOM_ID_MAX_CHARS}-character cap "
                f"(the middle part is {middle}).\n"
                f"  Fix: pass a key of {room} characters or fewer (lowercase letters, digits, "
                f"'_' and '-'); the name still shows as written."
            )

    def _slug(self) -> str:
        """The part of each button's id that names this category."""
        return self.key if self.key is not None else _category_slug(self.name)


# // ========================================( Module Helpers )======================================== // #


_FIELD_KEYS = tuple(f.name for f in dataclass_fields(FormField))
_STEP_KEYS = tuple(f.name for f in dataclass_fields(WizardStep))


def _normalize_fields(
    fields: Optional[List[Any]],
    schema: Optional[FormSchema],
    cls_name: str,
) -> List[Dict[str, Any]]:
    """Resolve ``fields`` / ``schema`` into the internal dict list.

    Raises ``ValueError`` when both ``fields`` and ``schema`` are supplied.
    Returns an empty list when both are ``None`` -- a zero-field form is a
    valid zero-config state, not an error. Typed ``FormField`` items lower
    to dicts via ``to_dict()``; raw dicts pass through, with a missing
    ``type`` filled to ``"text"`` so a hand-written dict matches the
    ``FormField`` default and renders a control.
    """
    if schema is not None and fields is not None:
        raise ValueError(f"{cls_name} accepts either 'fields=' or 'schema=', not both.")
    if schema is not None:
        if not isinstance(schema, FormSchema):
            raise TypeError(
                f"{cls_name}(schema=...) expects a FormSchema instance "
                f"(got {type(schema).__name__})."
            )
        fields = schema.get_fields()
    if not fields:
        return []
    out: List[Dict[str, Any]] = []
    for item in fields:
        if isinstance(item, FormField):
            out.append(item.to_dict())
        elif isinstance(item, dict):
            _refuse_misspelled_keys(f"{cls_name} fields[{len(out)}]", item, _FIELD_KEYS)
            # A dict with no "type" renders no control at all; FormField
            # defaults type="text", so fill it to match rather than mutate
            # the caller's dict.
            resolved = item if "type" in item else {**item, "type": "text"}
            # The label falls back to the id, as the form reads it.
            _validate_field_values(
                f"{cls_name} fields[{len(out)}]",
                resolved.get("id"),
                resolved.get("label", resolved.get("id")),
                resolved.get("type"),
            )
            _validate_field_options(
                f"{cls_name} fields[{len(out)}]",
                resolved.get("id"),
                resolved.get("type"),
                resolved.get("options"),
            )
            if resolved.get("validators") is not None:
                checked = _check_validators(
                    f"{cls_name} fields[{len(out)}] (field id={resolved.get('id')!r})",
                    resolved["validators"],
                )
                resolved = {**resolved, "validators": checked}
            out.append(resolved)
        else:
            raise TypeError(
                f"{cls_name} field entries must be FormField or dict "
                f"(got {type(item).__name__})."
            )
    # A field keeps its value under its id, so a second field with the same
    # id would overwrite the first one's value with nothing to show it.
    first: Dict[str, int] = {}
    for index, entry in enumerate(out):
        if entry["id"] in first:
            raise ValueError(
                f"{cls_name} fields[{first[entry['id']]}] and fields[{index}] share the "
                f"id {entry['id']!r}; each field keeps its value under its id.\n"
                f"  Fix: give each field its own id."
            )
        first[entry["id"]] = index
    return out


def _normalize_steps(
    steps: Optional[List[Any]],
    schema: Optional[WizardSchema],
    cls_name: str,
) -> List[Dict[str, Any]]:
    """Resolve ``steps`` / ``schema`` into the internal dict list.

    Raises ``ValueError`` when both ``steps`` and ``schema`` are supplied.
    Returns an empty list when neither gives a step, which the wizard
    refuses with the fix for how it was declared. Typed ``WizardStep`` items
    lower to dicts via ``to_dict()``; raw dicts keep their own keys but face
    the same checks, so neither declaration form is the lenient one.
    """
    if schema is not None and steps is not None:
        raise ValueError(f"{cls_name} accepts either 'steps=' or 'schema=', not both.")
    if schema is not None:
        if not isinstance(schema, WizardSchema):
            raise TypeError(
                f"{cls_name}(schema=...) expects a WizardSchema instance "
                f"(got {type(schema).__name__})."
            )
        steps = schema.get_steps()
    # Checked before the emptiness test: "", 0, and {} are the wrong type, not no steps.
    if steps is not None and (
        isinstance(steps, (str, bytes, bytearray, Mapping)) or not isinstance(steps, Iterable)
    ):
        raise TypeError(
            f"{cls_name} steps= must be a list of WizardStep or dict entries "
            f"(got {type(steps).__name__})."
        )
    if not steps:
        return []
    out: List[Dict[str, Any]] = []
    for item in steps:
        if isinstance(item, WizardStep):
            out.append(item.to_dict())
        elif isinstance(item, dict):
            label = f"{cls_name} steps[{len(out)}]"
            _refuse_misspelled_keys(label, item, _STEP_KEYS)
            _validate_step_callables(label, item)
            out.append(item)
        else:
            raise TypeError(
                f"{cls_name} step entries must be WizardStep or dict "
                f"(got {type(item).__name__})."
            )
    return out
