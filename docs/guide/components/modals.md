# Modals and Inputs

A modal is the dialog a click opens to ask for text, choices, or files. Build one from CascadeUI's inputs,
open it with [`open_modal()`](../../api/views.md#open_modal), and read each input's value in the modal's callback.

This panel renames itself through a modal:

```python
import discord

from cascadeui import Modal, StatefulButton, StatefulLayoutView, TextInput, card, min_length


class ProfileView(StatefulLayoutView):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.name = "Unnamed"

    def build_ui(self):
        self.clear_items()
        self.add_item(card(f"## {self.name}"))
        self.add_item(discord.ui.ActionRow(StatefulButton(label="Rename", callback=self.rename)))

    async def rename(self, interaction):
        field = TextInput("Name", default=self.name, max_length=32, validators=[min_length(2)])  # (1)!

        async def save(interaction, values):  # (2)!
            self.name = field.value
            await self.redraw()  # (3)!

        await self.open_modal(interaction, Modal(title="Rename", inputs=[field], callback=save))
```

1. A new modal for each click: a modal takes one submission.
2. Runs once every validator has passed.
3. Answers the submission by redrawing the panel, as a click's [`redraw()`](../../api/views.md#redraw) does.

![Kael clicks Rename, and open_modal() shows a modal whose Name box holds the current name, Unnamed. Kael types Ada and submits. save() runs and redraw() answers the submission, so one request redraws the panel as Ada](../../assets/guide/components/modals/rename.svg)

## Opening a Modal { #opening-a-modal }

Open a modal from a view's callback with [`open_modal()`](../views/responding.md#opening-a-modal-open_modal). A modal
has to be the click's first answer, and `open_modal()` sends a short notice instead when something answered first. A
slash command has no view, so it opens one with [`open_modal_safe(interaction,
modal)`](../../api/views.md#open_modal_safe), which does the same. A modal's submission can be answered with another
modal: `open_modal()` from its callback opens the next one.

A `discord.ui.Modal` class you already have opens the same way. Its submission gets the panel's access check, takes
its turn with the panel's clicks, is acknowledged in time, and is answered when its code fails, as a `Modal`'s is. Two
things differ in a class of your own:

- `interaction.response` is yours to use, so a redraw there is a second request, where one in a `Modal`'s callback
  answers the submission.
- An `on_error()` of your own answers the person in place of the panel's, and one that sends nothing leaves Discord to
  say something went wrong.

A modal takes one submission. Once someone submits it, discord.py stops listening for it, even when a validator refused
the answer, so build a new [`Modal`](../../api/components.md#modal) each time you open one, as the example does. Opening
a modal that already took a submission raises `RuntimeError`, since the modal would show and the answer would go
nowhere.

Discord tells the bot nothing when someone closes a modal without submitting it. When the same person next opens a modal
through `open_modal()`, the library lets go of the one they closed, so a bot that opens many modals does not keep them
all. A modal the person left open on another device can then no longer be submitted: see [A Modal Left Open on a Second
Device](../known-limitations.md#a-dialog-left-open-on-a-second-device).

A modal holds up to five items, and its title is up to 45 characters.

## The Inputs { #the-five-inputs }

| Input | What the person gives | After submit |
|---|---|---|
| [`TextInput`](../../api/components.md#textinput) | a line or a paragraph of text | `.value`, a `str` |
| [`Checkbox`](../../api/components.md#checkbox) | yes or no | `.value`, a `bool` |
| [`CheckboxGroup`](../../api/components.md#checkboxgroup) | any of up to 10 options | `.values`, a `list[str]` |
| [`RadioGroup`](../../api/components.md#radiogroup) | one of 2 to 10 options | `.value`, a `str`, or `None` when nothing was picked |
| [`SelectInput`](../../api/components.md#selectinput) | one or more of up to 25 options, or of the server's roles, channels, or members | `.value`, the one picked or `None`, or a `list` when it takes several |
| [`FileUpload`](../../api/components.md#fileupload) | up to 10 files | `.values`, a `list[discord.Attachment]` |

![One modal holding five of the six inputs: TextInput (Name) gives back .value, a str. Checkbox (I agree to the rules) gives .value, a bool. CheckboxGroup (Roles) gives .values, a list of str. RadioGroup (Region) gives .value, a str. FileUpload (Portrait) gives .values, a list of discord.Attachment](../../assets/guide/components/modals/inputs.svg)

Each takes a `label` of up to 45 characters, shown above it, and an optional `description` of up to 100,
shown in smaller text beneath. Labels can be in any language. Each also takes `validators=`, covered under
[Checking Answers](#checking-answers).

### TextInput { #textinput }

```python
from cascadeui import TextInput

name = TextInput("Name", placeholder="What should we call you?", max_length=32)
bio = TextInput("Bio", style=discord.TextStyle.paragraph, required=False)
```

`placeholder` (up to 100 characters) shows in the empty box, `default` (up to 4000) fills it, and
[`min_length`](../../api/validation.md#min_lengthn-msgnone) and [`max_length`](../../api/validation.md#max_lengthn-msgnone) bound the answer (up to 4000). A required box answered with only spaces is
refused as empty: Discord accepts spaces, so the library checks it. A `default` has to fit the bounds:
one longer than `max_length`, or shorter than `min_length` unless it is empty, raises `ValueError` when
the input is built.

### Checkbox { #checkbox }

```python
from cascadeui import Checkbox

agree = Checkbox("I agree to the rules", default=False)
```

### CheckboxGroup and RadioGroup { #checkboxgroup }

```python
from cascadeui import CheckboxGroup, RadioGroup

roles = CheckboxGroup(
    "Roles",
    options=[
        {"label": "Tank", "value": "tank"},
        {"label": "Healer", "value": "healer", "default": True},
        {"label": "Damage", "value": "damage"},
    ],
    max_values=2,
)
region = RadioGroup("Region", options=[{"label": r, "value": r} for r in ("NA", "EU", "APAC")])
```

An option is a dict of `label`, `value`, and optionally `description` and `default`,
or a `discord.CheckboxGroupOption` (`discord.RadioGroupOption` for a radio group). Each text is up to 100
characters, and a `value` left out takes the label. `min_values` and `max_values` bound how many boxes a
checkbox group takes, and a `min_values` of 0 needs `required=False`. With neither set, at least one box
has to be ticked before the modal can be submitted.

### A Dropdown { #dropdown }

Past the ten options a radio group holds, or for a pick among the server's own roles, channels, and members, use a
[`SelectInput`](../../api/components.md#selectinput):

```python
from cascadeui import SelectInput

period = SelectInput(
    "How long?",
    options=[{"label": f"{n} days", "value": str(n)} for n in (1, 3, 7, 14, 30)],
    key="period",
)
moderator = SelectInput("Handled by", select=discord.ui.UserSelect(), required=False, key="by")


async def save(interaction, values):
    days = int(values["period"])
    handled_by = values["by"]  # a member, or None when left empty


modal = Modal(title="Time Out", inputs=[period, moderator, TextInput("Reason")], callback=save)
```

One that takes a single pick gives that pick, and one with `max_values` above 1 gives a list. `select=` takes any of
discord.py's selects, whose own `placeholder`, `max_values`, and defaults apply. `required` goes on the `SelectInput`.
A raw select inside a `discord.ui.Label` works too, and always gives a list.

### FileUpload { #fileupload }

```python
from cascadeui import FileUpload

portrait = FileUpload("Portrait", required=False, max_values=1)
```

Each `discord.Attachment` links to the file on Discord's servers. Read or save the file in the callback
(`await attachment.read()`), rather than keeping the attachment for later.

## Reading What Was Submitted { #reading-what-was-submitted }

The modal's callback runs once every validator has passed. It receives the submission's
interaction and the answers, and may be `async def` or a plain `def`. A callback that cannot take both is
refused when the modal is built.

Read each answer from its input, as the example does with `field.value`. The `values` argument holds the
same answers keyed by each input's id (`"input_name"` for a label of "Name"), and `modal.values_by_input`
holds them keyed by the input itself. The ids are worked out from the labels, so rewording a label changes
its key. Give an input a `key=` to name it yourself:

```python
async def on_submit(interaction, values):
    name = values["name"]

modal = Modal(title="Profile", inputs=[TextInput("What should we call you?", key="name")], callback=on_submit)
```

The key is the input's id, so two inputs on one modal cannot share one.

A modal with no callback still acknowledges every submission.

## Checking Answers { #checking-answers }

Give an input a list of validators, and the modal runs them on submit:

```python
from cascadeui import TextInput, min_length, regex

username = TextInput(
    "Username",
    description="Letters, numbers, and underscores.",
    validators=[min_length(3), regex(r"^\w+$", "Letters, numbers, and underscores only")],
)
```

When one fails, the person gets a private reply naming each field and what was wrong with it (**Username**:
Must be at least 3 characters), the callback does not run, and every input keeps the value it had. Discord
closes the modal on submit, so they open it again to fix the answer. [Validation](../validation.md) lists
the built-in validators and how to write your own.

![In the opening example, Kael types A and submits. min_length(2) refuses it, so save() never runs: the panel still reads Unnamed, and a private reply says Name: Must be at least 2 characters](../../assets/guide/components/modals/refused.svg)

A slow validator does not cost the submission: if nothing has answered it 2.5 seconds after it arrives, the
modal acknowledges it. A `Modal` subclass can change that with [`auto_defer_delay`](../../api/components.md#modal), kept under 3 seconds.

## Editing Saved Values { #editing-saved-values }

To let people edit what they saved, build the modal from the
saved values each time it opens, so a person who changes one field submits the rest as they were. A method
that returns the modal keeps the button's callback to one line. On a view that keeps `bio`, `region`,
`roles`, and `dms`:

```python
from cascadeui import Checkbox, CheckboxGroup, Modal, RadioGroup, TextInput

REGIONS = ["NA", "EU", "APAC"]
ROLES = ["Tank", "Healer", "Damage"]


class ProfileEditor(StatefulLayoutView):
    def profile_modal(self):
        bio = TextInput("Bio", style=discord.TextStyle.paragraph, default=self.bio or None, required=False)
        region = RadioGroup(
            "Region", options=[{"label": r, "value": r, "default": r == self.region} for r in REGIONS]
        )
        roles = CheckboxGroup(
            "Roles",
            max_values=2,
            options=[{"label": r, "value": r, "default": r in self.roles} for r in ROLES],
        )
        dms = Checkbox("Allow DMs", default=self.dms)

        async def save(interaction, values):
            self.bio = bio.value or ""
            self.region = region.value
            self.roles = roles.values
            self.dms = dms.value
            await self.redraw()

        return Modal(title="Edit Profile", inputs=[bio, region, roles, dms], callback=save)

    async def edit(self, interaction):
        await self.open_modal(interaction, self.profile_modal())
```

`examples/v2_wizard.py` runs this shape: its name step pairs a text input with an optional portrait upload,
and its background step puts a text box, a radio group, a checkbox group, and a checkbox in one modal.

## A Modal From a Field List { #from-fields }

A modal that asks what a form asks can be built from the same field list with
[`Modal.from_fields()`](../../api/components.md#from_fields). Each field gets the input a form's Edit modal gives
it, and the callback receives the answers keyed by field id, already read by type:

```python
PROFILE = [
    {"id": "name", "label": "Display name", "required": True, "max_length": 32},
    {"id": "age", "label": "Age", "type": "integer", "min_value": 13},
    {
        "id": "region",
        "label": "Region",
        "type": "select",
        "options": [{"label": r, "value": r} for r in REGIONS],
    },
]


class ProfileEditor(StatefulLayoutView):
    async def edit(self, interaction):
        async def save(interaction, values):
            self.name = values["name"]
            self.age = values["age"]  # an int
            self.region = values["region"]
            await self.redraw()

        current = {"name": self.name, "age": self.age, "region": self.region}
        modal = Modal.from_fields("Edit Profile", PROFILE, values=current, callback=save)
        await self.open_modal(interaction, modal)
```

A panel that then shows the name needs [mention rules](../views/building.md#mention-rules), since a person typed it.

`values=` opens the modal on the current answers, and a field it leaves out opens on its `default`. An answer
that does not read as its type, such as "abc" for the age, is refused in a private reply naming the field, as a
failing validator is, and the callback does not run. A field's `validators` see the value as read, and a date
arrives as `YYYY-MM-DD` text, as a form stores it.

A field's `description` shows under its label, and `invalid_message` is what the person reads in place of the
library's words when a number or a date does not fit:

```python
{"id": "age", "label": "Age", "type": "integer", "min_value": 13, "invalid_message": "You must be 13 or older."}
```

One modal holds up to five fields. `group` and `secret` belong to a form's panel, so a field setting either is refused.

## Replying From a Modal { #replying-from-a-modal }

A submission is an interaction of its own, with its own 3 seconds to answer. A callback that redraws the
view with `redraw()` answers it, as in the example. To say something, use [`respond()`](../../api/views.md#respond), which works before
or after a redraw:

```python
async def save(interaction, values):
    self.name = field.value
    await self.redraw()
    await self.respond(interaction, "Saved.", ephemeral=True)
```

[Responding to Clicks](../views/responding.md) covers `respond()` and the 3-second rule. The library
acknowledges the submission for you, so the callback needs no `defer()`. Defer only right before a
`followup.send()` of your own.

A callback that waits a long time keeps later clicks on the panel waiting for it. A `Modal` subclass gives its turn
up around the wait with [`self.release_turn()`](../../api/components.md#modal-release_turn), and other code with the
view's own.

## When the View Closes First { #when-the-view-closes-first }

A modal stays open after the view that opened it closes: a person can still be typing when the view times
out. Their submission still runs the callback, and then they are told "This panel had already closed when you sent your answer."
unless the callback answered them.

![Animation: Kael opens the Rename modal and types Ada. Behind the open modal the view's timeout runs out, and on_timeout() closes the panel with Rename disabled. Kael submits anyway: save() still runs and its redraw() updates the closed message to Ada, Rename still disabled, and then a private notice says "This panel had already closed when you sent your answer."](../../assets/guide/components/modals/closed.svg)

- Reply with `self.respond()`, or defer first and then send a followup, and the notice is left out. A raw
  `interaction.followup.send()` sent without a defer first is followed by the notice too.
- The notice does not say what became of the answer, which only the callback knows. To tell the person it was
  saved, or was not, reply with `self.respond()`.
- Set `session_ended_message` to words of your own, which are then sent instead.
- Override [`on_session_ended(interaction)`](../../api/views.md#on_session_ended) on the view to answer these submissions your own way, or set
  `session_ended_message = None` to send nothing. An override that cannot take the interaction is refused
  when its class is defined.
- A callback that calls `redraw()` updates the closed message, with its controls
  still disabled or removed, so the panel still reads as closed.
- An answer a validator refuses is told "This session has ended." instead of the list of fields, since the form
  cannot be opened again. So is an answer typed into a [form](../patterns/form.md)'s own Edit modal, which had only
  the closed form to go to.

## Testing a Modal Offline { #testing-a-modal-offline }

[`submit()`](../../api/components.md#submit) runs a submission without Discord, through the same validators and
callback a real one takes:

```python
from cascadeui.testing import stub_interaction

accepted = await modal.submit(stub_interaction(), {"Name": "Ada"})
```

It returns `True` when the callback ran, and `False` when the submission was refused, as a real one would be: by a
validator, by the access check of the view or button that opened the modal, by the modal's own `interaction_check()`, or
because the person is not the one it was opened for. An input's own length limits and a required input left empty are
Discord's modal to refuse, so `submit()` lets both through. Key the values by each input's label or its id. See [the
reference](../../api/components.md#await-modalsubmitinteraction-values-bool).

An error in the callback runs `on_error()` and is then raised, so a broken callback fails the test. To test the
reply the person gets, pass `raise_errors=False` and read `interaction.sends`.

A field left out keeps the value it has. A choice that was never given a value holds its defaults, as the modal opens on
them.

A choice takes its options' values (`"yes"`, not `True`): a list of them for a raw select or a checkbox group, even
one that takes a single pick, one value for a radio group, and either for a `SelectInput` that takes one. A role, channel,
or member select takes ids, and the callback gets the role, channel, or member each one names. Anything else raises at the
call.

<a id="less-common-cases"></a>

??? note "Less common cases"
    **discord.py inputs.** `inputs=` also takes a `discord.ui.TextInput`, a `discord.ui.Label` around any
    modal input (a select can go in this way too), and a `discord.ui.TextDisplay`, shown as text. A
    button, or a select outside a `Label`, raises `TypeError` when the modal is built, since Discord would
    refuse the modal. `open_modal()` checks these items against Discord's limits before the modal opens (a
    `Label`'s text up to 45 characters, a select with 1 to 25 options and not disabled, a role, channel,
    or member select whose defaults, when it has any, are as many as it takes, a `TextDisplay` with
    text, and 4000 characters of text in all) and raises `ValueError` naming what is past them.

    **A fixed `custom_id`.** discord.py files an open modal by its `custom_id` alone, so two people with a
    modal of the same `custom_id=` open share one. Leave it unset unless only one person at a time can have
    the modal open. A modal opened with `open_modal()` refuses a submission from anyone it was not opened
    for: the person is told "This form is no longer open. Please open it again." (set
    `stale_submission_message` on a `Modal` subclass to change it, or to `None` for no reply), and the log
    names the `custom_id`.

    **Recording the submission.** `view_id=self.id` makes the modal dispatch a [`MODAL_SUBMITTED`](../../api/actions.md#modal_submitted) action,
    with the answers and the person's id, before the callback runs. See
    [Built-in Actions](../../api/actions.md#modal_submitted).

    **Refused when built.** Each of these raises `ValueError` where the modal or input is built, instead of
    failing when the modal opens:

    - a label or title over 45 characters
    - a description, option text, or text box placeholder over 100, or a dropdown's placeholder over 150
    - a default over 4000 or outside its length bounds
    - a minimum above its maximum
    - two inputs with the same label

    A keyword the modal does not take, such as `on_submit=` where `callback=` was meant, raises `TypeError`.

    **A pick that opened the modal.** A dropdown option that opens a modal leaves the pick showing until
    the panel redraws, and the submission redraws it, as described in
    [Keeping a Pick on Screen](buttons-selects.md#keeping-a-pick-on-screen).

## Related

- [Responding to Clicks](../views/responding.md): `open_modal()`, `respond()`, and the 3-second rule.
- [Validation](../validation.md): the built-in validators and writing your own.
- [Form](../patterns/form.md): a panel of fields that builds its own modal.
- [Components reference](../../api/components.md#modal): every keyword and error.
