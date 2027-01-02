# Validation

<a id="form-validation"></a>

A validator checks one answer before your code sees it. Give a list of them to a [form](patterns/form.md)
field or a [modal](components/modals.md) input. When one refuses, a form shows its message under the field
and stays open, and a modal replies privately without running its callback.

![Diagram: Kael submits the Profile modal. Username reads a!, so both of its validators run and both refuse: Must be at least 3 characters, and Letters, numbers, and underscores only. Bio is required and holds only spaces, so its validator does not run and it gets This field is required. Nickname is optional and empty, so its validator does not run. The private reply lists the three messages, and save() does not run.](../assets/guide/validation/runs.svg)

## Built-in Validators { #built-in-validators }

| Validator | Passes | Message when it refuses |
|---|---|---|
| [`min_length(n)`](../api/validation.md#min_lengthn-msgnone) | text of `n` characters or more, or a list of `n` picks or more | `Must be at least n characters`, `Pick at least n` |
| [`max_length(n)`](../api/validation.md#max_lengthn-msgnone) | text of `n` characters or fewer, or a list of `n` picks or fewer | `Must be at most n characters`, `Pick at most n` |
| [`regex(pattern)`](../api/validation.md#regexpattern-msgnone) | text the pattern matches from its first character to its last | `Does not match required format` |
| [`choices(allowed)`](../api/validation.md#choicesallowed-msgnone) | an answer in `allowed`, or a list whose every pick is | `Must be one of: a, b, c` |
| [`min_value(n)`](../api/validation.md#min_valuen-msgnone) | a number of `n` or more | `Must be at least n`, or `Must be a number, at least n` for text that is no number |
| [`max_value(n)`](../api/validation.md#max_valuen-msgnone) | a number of `n` or less | `Must be at most n`, or `Must be a number, at most n` |
| [`emoji()`](../api/validation.md#emojimsgnone) | one emoji or custom server emoji, or nothing | `Enter a single emoji or a custom server emoji.` |

Each takes `msg=` to say something else. A list is what a [`CheckboxGroup`](../api/components.md#checkboxgroup), a [`FileUpload`](../api/components.md#fileupload), and a
`multi_select` form field submit. Because `regex()` matches the whole answer, `regex(r"\d+")` refuses `12abc`:
write `.*` where any text may follow.

Each checks its arguments when it is built, so `min_length("3")`, `min_value(float("nan"))`, `choices("abc")`
(which would allow `"ab"`), and a bytes pattern raise on the line that wrote them, not when someone submits.

<a id="recipe-an-emoji-input"></a>

Discord has no emoji picker in a modal, so a text input with `emoji()` collects one:

```python
from cascadeui import TextInput, emoji

TextInput("Emoji", placeholder="\N{TROPHY}", required=False, validators=[emoji()])
```

[Build an Emoji Picker](../howto/index.md#recipe-an-emoji-input) puts it behind a row of emoji to pick from.

## Giving Fields Validators { #field-definitions }

```python
from cascadeui import FormField, TextInput, choices, regex

username = FormField(
    id="username",
    label="Username",
    required=True,
    max_length=32,  # (1)!
    validators=[regex(r"\w+", "Letters, numbers, and underscores only")],
)

topic = TextInput("Topic", validators=[choices(["raids", "trading", "pvp"])])
```

1. A form field's `min_length` and `max_length` are checked by Discord before the modal can be submitted, and
   its `min_value` and `max_value` when the answer is read, so validators are for everything else.

A [`Modal`](../api/components.md#modal) takes no validators of its own: each input carries its list. A validator given bare instead of in a
list, or one that cannot take `(value, field, all_values)`, raises `TypeError` where the field or input is
declared.

What a validator receives:

| Where | The value |
|---|---|
| [`TextInput`](../api/components.md#textinput), [`RadioGroup`](../api/components.md#radiogroup) | `str` |
| [`Checkbox`](../api/components.md#checkbox) | `bool` |
| `CheckboxGroup` | `list[str]` of the picked values |
| [`SelectInput`](../api/components.md#selectinput) | the one pick, or a `list` of them when it takes several |
| `FileUpload` | `list[discord.Attachment]` |
| Form `text` and `select` | `str` |
| Form `integer`, `float` | `int`, `float`, read before the validators run |
| Form `date` | `str` as `YYYY-MM-DD`, read before the validators run |
| Form `multi_select` | `list[str]` |
| Form `boolean` | `bool` |

## When They Run { #when-they-run }

<a id="integration-with-formview"></a><a id="integration-with-modals"></a>

Every validator of a field runs, in order, so one answer can show more than one message.

- **A form** runs them at Submit, and for its text, number, and date fields also when the person submits the
  form's modal. Each message shows under its field, the form stays open, and [`on_submit()`](../api/patterns.md#on_submit) does not run. See
  [Form: Checking Answers](patterns/form.md#inline-validation).
- **A modal** runs them when it is submitted. The person gets a private reply listing each message, the
  callback does not run, and every input keeps its value. See
  [Modals and Inputs: Checking Answers](components/modals.md#checking-answers).

The modal in the drawing above:

```python
from cascadeui import Modal, TextInput, max_length, min_length, regex

modal = Modal(
    title="Profile",
    inputs=[
        TextInput("Username", validators=[min_length(3), regex(r"\w+", "Letters, numbers, and underscores only")]),
        TextInput("Bio", validators=[min_length(10)]),
        TextInput("Nickname", required=False, validators=[max_length(16)]),
    ],
    callback=save,
)
```

## Blank Answers { #blank-answers }

An optional field left blank skips its validators, since most of them refuse a blank. Blank is no answer, text
of only spaces, or an empty list. `0` and `False` are answers, so they are checked.

At a form's Submit and in a modal, a required field left blank skips them too. The form names it in a line
under its title, and the modal replies "This field is required." (Discord's client refuses an empty required
box, but accepts one of only spaces.)

## Writing Your Own { #custom-validators }

A validator is any callable that takes `(value, field, all_values)` and returns a [`ValidationResult`](../api/validation.md#validationresult):

```python
from cascadeui import ValidationResult


def no_spaces(value, field, all_values):
    if " " in value:
        return ValidationResult(False, "No spaces")
    return ValidationResult(True)
```

<a id="async-validators"></a>

It may be async, for a check that awaits something:

```python
async def unique_name(value, field, all_values):
    if await db.name_taken(value):
        return ValidationResult(False, "That name is taken")
    return ValidationResult(True)
```

An object with an async `__call__` and a `functools.partial` of either kind work the same way. A validator
that returns anything else raises `TypeError` naming it and the field.

### Checking One Answer Against Another { #cross-field-validation }

`all_values` holds every answer in the submission. A form keys it by field `id`, and a modal by each input's
`custom_id`, which is `input_email` for an input labeled Email:

```python
def matches_email(value, field, all_values):
    if value != all_values.get("input_email"):
        return ValidationResult(False, "Does not match the email above")
    return ValidationResult(True)


modal = Modal(
    title="Change Email",
    inputs=[
        TextInput("Email", validators=[regex(r"[^@\s]+@[^@\s]+", "Must be an email address")]),
        TextInput("Confirm Email", validators=[matches_email]),
    ],
    callback=save,
)
```

In a form, a check whose message belongs to the whole form goes in `on_submit()`, with [`set_form_error()`](../api/patterns.md#set_form_error).

## Running Validators Yourself { #running-validation }

<a id="single-field"></a><a id="all-fields-at-once"></a>

[`validate_field()`](../api/validation.md#validate_fieldvalue-field_def-all_values) runs one field's validators and returns their refusals. [`validate_fields()`](../api/validation.md#validate_fieldsvalues-field_defs) runs a list of
fields over a dict of answers keyed by `id`, and returns the refusals of each field that has any:

```python
from cascadeui import min_length, regex, validate_field, validate_fields

username = {"id": "username", "validators": [min_length(3), regex(r"[A-Za-z]+", "Letters only")]}

await validate_field("a!", username, {})
# [ValidationResult(valid=False, message='Must be at least 3 characters'),
#  ValidationResult(valid=False, message='Letters only')]

await validate_fields({"username": "Kael"}, [username])
# {}
```

A blank answer skips the validators unless the field sets `"required": True`, which runs them here: there is
no form to name it. Each field's validators are checked as an input's are, and a field with no `"id"` raises
`ValueError`.

## Discord's Own Checks { #discords-own-checks }

Discord checks a `TextInput`'s `required`, `min_length`, and `max_length` before the modal can be submitted,
so an answer outside them never reaches the bot. Validators cover the rest: patterns, ranges, allowed values,
and answers checked against each other or against a database.

## Related

- [Form: Checking Answers](patterns/form.md#inline-validation): what a form shows when an answer is refused
- [Modals and Inputs: Checking Answers](components/modals.md#checking-answers): the modal's reply
- [API: Validation](../api/validation.md): every name on this page
