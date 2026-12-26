# API: Validation

Every name here is importable from `cascadeui`. The [Validation guide](../guide/validation.md) shows them in
use.

## `ValidationResult(valid, message="")` { #validationresult }

The outcome of one check, a dataclass.

- `valid` (bool): whether the answer passed
- `message` (str): what the person is told when it did not

---

## Validator Factories { #validator-factories }

Each returns a validator that takes `(value, field, all_values)` and returns a `ValidationResult`. `msg=`
replaces the message. A list, tuple, or set value is a list of picks: what a `CheckboxGroup`, a `FileUpload`,
or a `multi_select` form field submits.

### `min_length(n, msg=None)` { #min_lengthn-msgnone }

Passes text of at least `n` characters, or picks of at least `n` items. Refuses `None`. Messages:
`Must be at least n characters`, `Pick at least n`. `n` must be an int of 0 or more: `TypeError` or
`ValueError` when built.

### `max_length(n, msg=None)` { #max_lengthn-msgnone }

Passes text of at most `n` characters, or picks of at most `n` items, and `None`. Messages:
`Must be at most n characters`, `Pick at most n`. `n` is checked as for `min_length()`.

### `regex(pattern, msg=None)` { #regexpattern-msgnone }

Passes text the pattern matches whole (`re.fullmatch`). Refuses `None`. Message:
`Does not match required format`. `pattern` is a str or a compiled pattern: a bytes pattern raises
`TypeError` when built, and one that does not compile raises `re.error`.

### `choices(allowed, msg=None)` { #choicesallowed-msgnone }

Passes an answer in `allowed`, or picks that are all in it (no picks pass). Message:
`Must be one of: a, b, c`. `allowed` is read once, when built. A str, bytes, or anything not iterable raises
`TypeError`.

### `min_value(n, msg=None)` { #min_valuen-msgnone }

Passes a value that `float()` reads as `n` or more. Messages: `Must be at least n`, or
`Must be a number, at least n` for a value that is no number. `NaN` refuses. `n` is a real number or a `Decimal`,
not a bool, and finite: `TypeError` or `ValueError` when built.

### `max_value(n, msg=None)` { #max_valuen-msgnone }

Passes a value that `float()` reads as `n` or less. Messages: `Must be at most n`, or
`Must be a number, at most n`. `n` is checked as for `min_value()`.

### `emoji(msg=None)` { #emojimsgnone }

Passes one unicode emoji or a custom emoji token (`<:name:id>`, `<a:name:id>`), spaces around it ignored, and
an empty answer. Message: `Enter a single emoji or a custom server emoji.` Backed by `is_emoji()`.

---

## Runner Functions { #runner-functions }

### `validate_field(value, field_def, all_values)` *(async)* { #validate_fieldvalue-field_def-all_values }

Runs `field_def["validators"]` on `value` in order, each given `(value, field_def, all_values)`, and returns
the `ValidationResult`s that refused, or `[]`. A blank `value` (`None`, text of only spaces, or no picks)
returns `[]` without running them unless `field_def["required"]` is true.

Raises `TypeError` when `"validators"` is not a list of callables taking three arguments, and when a
validator returns something other than a `ValidationResult` or an awaitable of one.

### `validate_fields(values, field_defs)` *(async)* { #validate_fieldsvalues-field_defs }

Runs `validate_field(values.get(id), field_def, values)` for each field definition and returns a dict of
`id` to refusals, holding only the fields that have any. Raises `ValueError` for a field definition with no
`"id"`.

---

## Custom Validators { #custom-validators }

Any callable that takes `(value, field, all_values)` and returns a `ValidationResult`, or an awaitable of one
(an `async def`, an object with an async `__call__`, or a `functools.partial` of either).
`validators=` takes a list of them: one given bare, or one that cannot take those three arguments, raises
`TypeError` when the `FormField`, form field dict, or modal input is declared, naming the field. See
[Writing Your Own](../guide/validation.md#custom-validators).
