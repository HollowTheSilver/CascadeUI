# // ========================================( Modules )======================================== // #


import decimal
import inspect
import math
import numbers
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Union

from .utils.guards import _called_too_soon
from .utils.hooks import can_accept_positional

# // ========================================( Constants )======================================== // #


# The shapes an input submits for several picks (CheckboxGroup, FileUpload,
# a multi_select form field). The length checks count their items, choices()
# checks each one, and an empty one is blank.
_PICKS = (list, tuple, set, frozenset)

# // ========================================( Result )======================================== // #


@dataclass
class ValidationResult:
    """Outcome of a single validation check."""

    valid: bool
    message: str = ""


# // ========================================( Built-in Validators )======================================== // #


def _check_count(factory: str, n: Any) -> None:
    """Refuse a length bound a validator could not compare, when it is built."""
    if not isinstance(n, int) or isinstance(n, bool):
        raise TypeError(f"{factory}(n) takes an int; got {type(n).__name__}: {n!r:.60}")
    if n < 0:
        raise ValueError(f"{factory}(n) must be 0 or more; got {n}")


def _check_bound(factory: str, n: Any) -> None:
    """Refuse a numeric bound that would misjudge every value, when it is built.

    A str bound made every comparison raise, and the validator then reported
    every value as not a number.
    """
    if isinstance(n, bool) or not isinstance(n, (numbers.Real, decimal.Decimal)):
        raise TypeError(f"{factory}(n) takes a number; got {type(n).__name__}: {n!r:.60}")
    try:
        finite = math.isfinite(float(n))
    except (ValueError, OverflowError):
        finite = False
    if not finite:
        raise ValueError(f"{factory}(n) must be a finite number; got {n!r}")


def min_length(n: int, msg: Optional[str] = None):
    """Validate that a value has at least ``n`` characters, or ``n`` picks.

    A list, tuple, or set (a CheckboxGroup's or FileUpload's value) counts its
    items; any other value counts the characters of its text.
    """
    _check_count("min_length", n)

    def validator(value, field, all_values):
        if isinstance(value, _PICKS):
            if len(value) < n:
                return ValidationResult(False, msg or f"Pick at least {n}")
            return ValidationResult(True)
        if value is None or len(str(value)) < n:
            return ValidationResult(False, msg or f"Must be at least {n} characters")
        return ValidationResult(True)

    return validator


def max_length(n: int, msg: Optional[str] = None):
    """Validate that a value has at most ``n`` characters, or ``n`` picks.

    A list, tuple, or set counts its items; any other value counts the
    characters of its text.
    """
    _check_count("max_length", n)

    def validator(value, field, all_values):
        if isinstance(value, _PICKS):
            if len(value) > n:
                return ValidationResult(False, msg or f"Pick at most {n}")
            return ValidationResult(True)
        if value is not None and len(str(value)) > n:
            return ValidationResult(False, msg or f"Must be at most {n} characters")
        return ValidationResult(True)

    return validator


def regex(pattern: Union[str, "re.Pattern[str]"], msg: Optional[str] = None):
    """Validate that the whole value matches a regex pattern.

    The pattern must match from the first character to the last
    (``re.fullmatch``), so ``regex(r"\\d+")`` refuses ``"12abc"``. Write
    ``.*`` where any text may follow, as in ``regex(r"https?://.*")``.
    """
    compiled = re.compile(pattern)
    if isinstance(compiled.pattern, bytes):
        raise TypeError(
            "regex() takes a str pattern; a bytes pattern cannot match the text a field submits."
        )

    def validator(value, field, all_values):
        if value is None or not compiled.fullmatch(str(value)):
            return ValidationResult(False, msg or f"Does not match required format")
        return ValidationResult(True)

    return validator


def choices(allowed: List[Any], msg: Optional[str] = None):
    """Validate that the value is one of the allowed choices.

    A list, tuple, or set value (a CheckboxGroup's picks, a ``multi_select``
    field's) passes when every item is allowed; an empty one passes.
    ``allowed`` is read once, when the validator is built.
    """
    # A str would accept any part of itself, and a generator would be spent
    # by the first check.
    if isinstance(allowed, (str, bytes)):
        raise TypeError(
            f"choices() takes a collection of values; got {type(allowed).__name__} "
            f"{allowed!r:.60}, which would accept any part of it.\n"
            f"  Fix: choices([...])."
        )
    try:
        allowed = tuple(allowed)
    except TypeError:
        raise TypeError(
            f"choices() takes a collection of values; got {type(allowed).__name__}"
        ) from None
    refused = msg or f"Must be one of: {', '.join(str(a) for a in allowed)}"

    def validator(value, field, all_values):
        picked = value if isinstance(value, _PICKS) else (value,)
        if any(item not in allowed for item in picked):
            return ValidationResult(False, refused)
        return ValidationResult(True)

    return validator


def emoji(msg: Optional[str] = None):
    """Validate that a value is a single emoji or a custom Discord token.

    Backed by :func:`cascadeui.utils.is_emoji`. Intended for a ``Modal``
    ``TextInput`` collecting an arbitrary emoji -- Discord has no native emoji
    input field. An empty value passes; ``required=True`` on the input rejects
    blank, and a non-empty value that is not an emoji fails.
    """
    from .utils.strings import is_emoji

    def validator(value, field, all_values):
        text = str(value or "").strip()
        if not text or is_emoji(text):
            return ValidationResult(True)
        return ValidationResult(False, msg or "Enter a single emoji or a custom server emoji.")

    return validator


def min_value(n: Union[int, float], msg: Optional[str] = None):
    """Validate that a numeric value is at least ``n``."""
    _check_bound("min_value", n)

    def validator(value, field, all_values):
        try:
            # Phrased as ``not (>=)`` rather than ``<`` so NaN, which is
            # neither, fails the bound instead of passing it.
            if not (float(value) >= n):
                return ValidationResult(False, msg or f"Must be at least {n}")
        except (TypeError, ValueError):
            return ValidationResult(False, msg or f"Must be a number, at least {n}")
        return ValidationResult(True)

    return validator


def max_value(n: Union[int, float], msg: Optional[str] = None):
    """Validate that a numeric value is at most ``n``."""
    _check_bound("max_value", n)

    def validator(value, field, all_values):
        try:
            if not (float(value) <= n):
                return ValidationResult(False, msg or f"Must be at most {n}")
        except (TypeError, ValueError):
            return ValidationResult(False, msg or f"Must be a number, at most {n}")
        return ValidationResult(True)

    return validator


# // ========================================( Runner )======================================== // #


def _check_validators(owner: str, validators: Any) -> List[Any]:
    """Return ``validators`` as a list, refusing what a submission cannot run.

    Each runs as ``validator(value, field, all_values)`` when the form or
    modal is submitted, so a validator passed bare instead of in a list, an
    entry that is not callable, or one that cannot take those three would
    raise from inside the library on Submit, naming neither the field nor the
    validator.
    """
    if validators is None:
        return []
    message = (
        f"{owner}: validators must be a list of callables, got "
        f"{type(validators).__name__}: {validators!r:.60}\n"
        f"  Fix: put them in a list, e.g. validators=[min_length(3)]."
    )
    # Iterable, and read as one entry per character or key.
    if isinstance(validators, (str, bytes, Mapping)):
        raise TypeError(message)
    try:
        checked = list(validators)
    except TypeError:
        raise TypeError(message) from None
    for index, validator in enumerate(checked):
        if not callable(validator) or can_accept_positional(validator, 3) is False:
            from .components.base import _describe_callback

            shown = (
                _describe_callback(validator)
                if callable(validator)
                else f"{type(validator).__name__} {validator!r:.60}"
            )
            fix = _called_too_soon(validator) or (
                "\n  Fix: accept all three, as the built-in validators do; the "
                "submission passes the value, the field, and every field's value."
            )
            raise TypeError(
                f"{owner}: validators[{index}] {shown} cannot be called with "
                f"(value, field, all_values).{fix}"
            )
    return checked


async def validate_field(
    value: Any,
    field_def: Dict[str, Any],
    all_values: Dict[str, Any],
) -> List[ValidationResult]:
    """Run all validators for a single field.

    Args:
        value: The field's current value.
        field_def: The field definition dict; its ``"validators"`` is a list
            of callables taking ``(value, field, all_values)``.
        all_values: All field values (for cross-field validation).

    Returns:
        List of failed ValidationResult instances (empty if all pass).

    Raises:
        TypeError: ``"validators"`` is not a list of such callables, checked
            as an input checks it when declared.
    """
    validators = _check_validators(
        f"validate_field: field {field_def.get('id')!r}", field_def.get("validators")
    )
    errors = []

    # A blank optional field skips its validators, most of which reject blank;
    # 0 and False are values, so only None, a blank string, and an empty pick
    # count.
    is_empty = (
        value is None
        or (isinstance(value, str) and not value.strip())
        or (isinstance(value, _PICKS) and not value)
    )
    if is_empty and not field_def.get("required", False):
        return errors

    for validator in validators:
        result = validator(value, field_def, all_values)
        # Await after the call so a plain coroutine function, an async
        # ``__call__`` object (the documented awaitable shape), and a
        # ``functools.partial`` wrapping either all resolve.
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, ValidationResult):
            name = getattr(validator, "__qualname__", None) or repr(validator)
            raise TypeError(
                f"Validator {name} for field {field_def.get('id')!r} must return "
                f"a ValidationResult (or an awaitable of one), got "
                f"{type(result).__name__}."
            )
        if not result.valid:
            errors.append(result)

    return errors


async def validate_fields(
    values: Dict[str, Any],
    field_defs: List[Dict[str, Any]],
) -> Dict[str, List[ValidationResult]]:
    """Run validators for all fields.

    Args:
        values: Mapping of field_id -> value.
        field_defs: List of field definitions.

    Returns:
        Dict mapping field_id -> list of failed ValidationResult.
        Only fields with errors are included.

    Raises:
        ValueError: A field definition has no ``"id"``, so its value could
            not be read and the field would go unchecked.
    """
    errors: Dict[str, List[ValidationResult]] = {}

    for index, field_def in enumerate(field_defs):
        field_id = field_def.get("id")
        if field_id is None:
            label = field_def.get("label")
            named = f" (label {label!r})" if label is not None else ""
            raise ValueError(
                f"validate_fields: field_defs[{index}]{named} has no 'id'; each field's "
                f"value is read as values[id].\n  Fix: give it an 'id'."
            )

        value = values.get(field_id)
        field_errors = await validate_field(value, field_def, values)
        if field_errors:
            errors[field_id] = field_errors

    return errors
