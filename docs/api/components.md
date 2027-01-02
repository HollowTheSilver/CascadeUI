# API: Components

The controls, modal inputs, builders, and composites a view is built from. [Components](../guide/components/index.md)
teaches them. Every callback and hook on this page may be a plain `def` or an `async def`, unless its entry asks for
a synchronous one: the library reads what a function returns, not what kind of function it is, so a callable object
with an async `__call__` and a `functools.partial` around one work too
([Sync or Async, Your Choice](../guide/conventions.md#sync-or-async-your-choice)).

| Kind | Names |
|---|---|
| [Controls](#statefulbutton) | `StatefulButton`, `StatefulSelect`, `Dropdown`, the four typed selects, the convenience buttons, `DynamicPersistentButton` |
| [Modal inputs](#modal) | `Modal`, `TextInput`, `Checkbox`, `CheckboxGroup`, `RadioGroup`, `SelectInput`, `FileUpload` |
| [Layout builders](#v2-helpers) | `card`, `key_value`, `stats_card`, `alert`, `divider`, `gap`, the four sections, `confirm_section`, `gallery`, `file_attachment`, `progress_bar`, `render_progress` |
| [Choice controls](#choice-controls) | `choice_row`, `Choice`, `toggle_button`, `cycle_button`, `button_row`, `RowButton`, `tab_nav` |
| [Grids](#grids) | `emoji_grid`, `EmojiGrid`, `button_grid` |
| [Composites](#v2-composite-components) | `PaginatedRegion` and `Collapsible` (V2), `CompositeComponent`, its three groups, and `ProgressBar` (V1) |
| [Wrappers](#wrappers) | `with_loading_state`, `with_confirmation`, `with_cooldown` |

---

## Types and Limits { #type-aliases }

Every name here is exported from the package root.

### `EmojiInput` { #emojiinput }

```python
EmojiInput = Optional[Union[str, discord.Emoji, discord.PartialEmoji]]
```

What every `emoji=` parameter takes, the union `discord.ui.Button` takes. [Emoji](../guide/components/extras.md#emoji)
shows the three string forms and emoji the bot owns.

### `MediaInput` { #mediainput }

```python
MediaInput = Union[str, discord.File, discord.UnfurledMediaItem]
```

What every media parameter takes: `gallery(*media)`, `image_section(url=)`, `file_attachment(url)`, and
`LeaderboardLayoutView(banner=)`.

- A str is used as it is: a web address, or an `attachment://name.ext` reference
- A `discord.File` stands for its `.uri`, and an `UnfurledMediaItem` passes through
- Any other object with a str `.url` is read from it, so `member.display_avatar` works where
  `member.display_avatar.url` was meant

Anything else raises `TypeError`, and an empty or blank reference `ValueError`, when the builder runs, naming the
builder and the argument. `LeaderboardLayoutView(banner=)` alone reads a blank value as no banner. A `discord.File`
supplies the reference only: its bytes go out through `view.send(files=[...])`, `view.refresh(attachments=[...])`,
or the view's `get_files()` ([Uploading a File](../guide/components/files.md#uploading-a-file)).

### `MAX_SELECT_OPTIONS` { #max_select_options }

```python
MAX_SELECT_OPTIONS = 25
```

The most options one select holds. `StatefulSelect`, `Dropdown`, and `choice_row` raise `ValueError` past it.

### `MAX_COMPONENT_ID` { #max_component_id }

```python
MAX_COMPONENT_ID = 2**31 - 1
```

The largest component `id` Discord takes. See [Naming a Component](#naming-a-component).

### `MAX_MESSAGE_COMPONENTS` { #max_message_components }

```python
MAX_MESSAGE_COMPONENTS = 40
```

The most components one V2 message holds, counted through the whole tree: every container, section, row, button,
select, and text, a section's accessory included. Exactly 40 is legal. discord.py raises from `add_item` at the
41st, so the constant is for checking a budget before building, with
[`total_components`](views.md#total_components) and [`count_components()`](views.md#count_components).

### `MAX_MESSAGE_CHARACTERS` { #max_message_characters }

```python
MAX_MESSAGE_CHARACTERS = 4000
```

The most display text in one V2 message or modal, summed over every `TextDisplay`, each of which also caps at 4000 on its
own: ten short texts pass every per-text check and can still cross this one. Discord refuses a message over it, so the
library raises `ValueError` first, naming the total, at a send, an edit, or `open_modal()`. Compare it with discord.py's
running total, `LayoutView.content_length()`, to check before building. The total counts `TextDisplay` text alone, so a
button label, a placeholder, or an option label adds nothing to it.

### `MAX_MEDIA_DESCRIPTION_CHARACTERS` { #max_media_description_characters }

```python
MAX_MEDIA_DESCRIPTION_CHARACTERS = 1024
```

The longest alt text a `Thumbnail` or a gallery item takes. discord.py's docstrings say 256 and Discord's reference
says 1024. The placement check refuses a longer description whenever the view sends or edits, so cut one to this
length before building with it.

### `EntryList` { #entrylist }

```python
EntryList = List[Tuple[int, dict]]
```

What `LeaderboardLayoutView.get_entries()` returns: `(user_id, stats)` pairs. An `async def` override annotates it
the same way, since a return annotation names what the coroutine resolves to.

```python
from cascadeui import EntryList, LeaderboardLayoutView

class GuildRankings(LeaderboardLayoutView):
    async def get_entries(self) -> EntryList:
        return await self.fetch_rankings()
```

---

## Naming a Component { #naming-a-component }

Every V2 builder that returns one component takes `id=`: an int naming that component within its message, which
Discord otherwise numbers from 1 in order. Pass one when something outside the builder needs to find that node.

```python
from cascadeui import card, image_section

card("Standings", id=10)
image_section("Avatar", url=member.display_avatar, id=11)
```

An `id` that is not an int (a bool included) raises `TypeError`, and one outside 1 to `MAX_COMPONENT_ID` raises
`ValueError`, when the builder runs, naming the builder. Two components sharing an id in one message raise when the
view is sent or edited. `confirm_section` and `button_grid` return a list and take no `id=`: set `.id` on the
components they return.

---

## Controls { #controls }

### `StatefulComponent` { #statefulcomponent }

The base every stateful component extends: `StatefulButton`, `StatefulSelect`, the six modal inputs, and `Modal`.
Subclass it beside a `discord.ui` primitive the library does not ship, to give that component the same click
handling.

```python
import discord

from cascadeui import StatefulComponent


class TimeSelect(StatefulComponent, discord.ui.Select):
    def __init__(self, *, callback=None, **kwargs):
        super().__init__(**kwargs)
        if callback:
            self.callback = self.create_stateful_callback(self, callback)
```

A class that defines `create_discord_component()`, itself or through a mixin, raises `TypeError` when it is
defined, since `Modal` builds each input itself and calls no such method. To put any other input in a
modal, pass a `discord.ui.Label` around it to `Modal(inputs=[...])`.

#### `create_stateful_callback(component, original_callback=None)` { #create_stateful_callback }

<a id="create_stateful_callbackcomponent-original_callbacknone"></a>

Returns a callback that runs `original_callback`, dispatches `COMPONENT_INTERACTION` for the click, and binds the
interaction so the view's own refresh answers it in one request. A select's callback that declares a second
parameter gets the component's `values`.

Raises `TypeError` for a callback that cannot be called, or cannot take what the component calls it with:
`(interaction)` for a button, `(interaction)` or `(interaction, values)` for a select. A callable whose signature
cannot be read is let through. For a method called by mistake (`callback=self.on_click()`), the error says to drop
the `()`, and the coroutine it made is closed.

### `StatefulButton(*args, callback=None, owner_only=False, allow_double_click=False, **kwargs)` { #statefulbutton }

A `discord.ui.Button` that dispatches a `COMPONENT_INTERACTION` action on every click. [Buttons](../guide/components/buttons-selects.md#buttons)
teaches it.

- `callback`: takes the interaction alone. A button carries no value, so a callback that requires a second
  argument (or an unbound method still expecting `self`) raises `TypeError` at construction. Close over extra
  data, or use `toggle_button`, `cycle_button`, or `choice_row` when the callback needs the control's value
- `owner_only` (bool): only the view's owner may click. Anyone else's click goes to the view's `on_unauthorized()`
- `allow_double_click` (bool): run every click, the second of a double-click included, for a button where each
  click is a request of its own (a counter, a page step)
- `**kwargs`: `discord.ui.Button`'s own: `label`, `style` (default `ButtonStyle.secondary`), `custom_id` (required
  in a persistent view), `emoji`, `disabled`, `row`

Raises `TypeError` for a `style` that is not a `discord.ButtonStyle` and for an `owner_only` or
`allow_double_click` that is not a bool. Raises `ValueError` for `ButtonStyle.link` or `ButtonStyle.premium`:
Discord takes those only with a url or a sku_id and no `custom_id`, and they send the bot no click, so a link is a
[`LinkButton`](#convenience-buttons). Every builder's style, `RowButton.style`, a pattern's `*_button_style`
attributes, `RoleCategory.button_style`, and a roles panel's `format_button_style()` are checked the same way.

The dispatch is skipped once the view has finished, and for each click the library drops, which
[`COMPONENT_INTERACTION`](actions.md#component_interaction) lists.

A person's second click on a button, sent while their first is still running and has shown them no reply, edit, or
modal, is dropped and answered with the current render. Another person's click runs, and so does one sent after
the person clicked another control in between, or after Discord accepted the first click's reply, edit, modal, or
activity. A reply or edit the library sent after the click was acknowledged counts, and a raw
`interaction.followup.send()` does not.

A confirm button that takes its arm button's place needs a callback of its own. The view reads
`allow_double_click` from any button, so a plain `discord.ui.Button` opts out with `button.allow_double_click =
True`. See [Double Clicks](../guide/views/responding.md#double-clicks).

### `StatefulSelect(*args, callback=None, owner_only=False, **kwargs)` { #statefulselect }

A `discord.ui.Select` that dispatches a `COMPONENT_INTERACTION` action on every pick. [Selects](../guide/components/buttons-selects.md#selects)
teaches it.

- `callback`: takes `(interaction)`, or `(interaction, values)` to receive the picked values as a list of str.
  Only a callback declaring a second positional parameter gets `values`, so a variadic `*args` callback gets the
  interaction alone. One that can take neither raises `TypeError` at construction
- `owner_only` (bool): as on `StatefulButton`
- `**kwargs`: `discord.ui.Select`'s own: `options` (`SelectOption` instances), `placeholder`, `custom_id`
  (required in a persistent view), `min_values` (default 1), `max_values` (default 1), `disabled`, `row`

Raises:

- `ValueError` for more than `MAX_SELECT_OPTIONS` options, or two options with the same value
- `ValueError` for a `min_values` outside 0 to 25, a `max_values` outside 1 to 25, or a minimum above the maximum
- `TypeError` for an option that is not a `SelectOption`, naming its index
- `TypeError` for a bound that is not an int (a bool included), or an `owner_only` that is not a bool

`options=[]` shows one disabled placeholder option, so the select is disabled and its bounds fit that option
(`max_values` 1, `min_values` at most 1).

<a id="two-parameter-callbacks"></a>

```python
async def on_select(interaction, values):
    chosen = values[0]
```

#### `set_selected(value)` { #set_selected }

<a id="set_selectedvalue"></a>

Marks which options show as picked (`default=True`). `value` is a str for one option, an iterable of str for a
multi-select, or `None`, `""`, or an empty iterable to clear them. A value no option has is ignored, so a rebuild
from saved state survives an option removed since.

#### `get_selected()` { #get_selected }

<a id="get_selected-liststr"></a>

Returns the values of the options marked picked, as a list of str, like discord.py's `Select.values`.

### `Dropdown(options, placeholder=None, callback=None, **kwargs)` { #dropdown }

<a id="select-variants"></a>

A `StatefulSelect` that also takes options as dicts (`{"label": ..., "value": ...}`) and converts them, with every
check `StatefulSelect` makes. A dict key a letter or two off one it reads (`"valeu"` for `"value"`) raises
`TypeError` naming the option; other keys are left alone.

### `RoleSelect(placeholder=None, callback=None, default_values=None, owner_only=False, **kwargs)` { #typed-selects }

<a id="pre-populated-defaults-specialized-selects"></a>

`RoleSelect`, `ChannelSelect`, `UserSelect`, and `MentionableSelect` take the same arguments and extend the
discord.py select of the same name. [Role, Channel, User, and Mentionable Selects](../guide/components/buttons-selects.md#role-channel-user-and-mentionable-selects)
teaches them.

- `default_values`: what shows as picked. Each entry is an int id (not on `MentionableSelect`, which cannot tell
  a user's id from a role's), an object with an `.id` (a `Member`, `User`, `Role`, or channel), or a
  `discord.SelectDefaultValue`, passed through. The library gives each entry the type its select needs. A bare
  `discord.Object` names no kind, so `MentionableSelect` refuses one
- `owner_only` (bool): only the view's owner may pick; anyone else gets `on_unauthorized()`, as on
  `StatefulSelect`. Raises `TypeError` when not a bool
- `**kwargs`: the discord.py select's own, with its `min_values` and `max_values` checked as on `StatefulSelect`

```python
from cascadeui import MentionableSelect, RoleSelect

RoleSelect(default_values=[123456789, role])
MentionableSelect(default_values=[member, role])
```

#### `set_default_values(values)` { #set_default_values }

Replaces what shows as picked, taking what `default_values` takes. `None` or `[]` clears it.

### Convenience Buttons { #convenience-buttons }

`PrimaryButton`, `SecondaryButton`, `SuccessButton`, and `DangerButton` are `StatefulButton`s in that style,
taking `(label, callback=None, **kwargs)`.

#### `LinkButton(label, url, **kwargs)` { #linkbutton }

A button that opens `url`. Discord opens it on the person's side and sends the bot no click, so it is a plain
`discord.ui.Button` and takes no `callback` and no `owner_only`. Raises `ValueError` for an empty or blank `url`
and `TypeError` for one that is not a str: Discord would refuse the whole message naming no component.
`link_section` checks its `url` the same way.

#### `ToggleButton(label, toggled_label=None, toggled=False, callback=None, **kwargs)` { #togglebutton }

A button that flips between two states on each click, green while on. [Toggle Buttons](../guide/components/buttons-selects.md#toggle-buttons)
teaches it.

- `label`, `toggled_label`: the text while off and while on, `toggled_label` defaulting to `label` with a check
  mark after it (`"Alerts ✓"`). A toggled label over 80 characters, the default one included, raises
  `ValueError` at construction, since it shows only after a click
- `toggled` (bool): the state it starts in
- `callback`: takes `(interaction)`, or `(interaction, toggled)` to receive the state after the flip. One that can
  take neither raises `TypeError` at construction

`value` and `is_toggled` read the current state. The second click of a double-click is dropped rather than
flipping the button back, and a click the callback leaves unanswered is answered with the view's current render
(one the library acknowledged first is redrawn with an edit), so the new label shows without a `refresh()`.

---

## `DynamicPersistentButton` { #dynamicpersistentbutton }

A button whose state lives in its `custom_id`. Each click builds a new instance from the id, so the button answers
after a restart with no saved row and no view. A subclass passes a `template=` regular expression, whose named
groups become keyword arguments to `__init__`. [Dynamic Persistent Buttons](../guide/persistence/dynamic-buttons.md)
teaches it.

```python
from cascadeui import DynamicPersistentButton


class CloseTicket(
    DynamicPersistentButton,
    template=r"ticket:close:(?P<channel_id>[0-9]+)",
):
    def __init__(self, *, channel_id: int):
        super().__init__(discord.ui.Button(label="Close Ticket", custom_id=f"ticket:close:{channel_id}"))
        self.channel_id = channel_id

    async def on_click(self, interaction):
        await self.respond(interaction, f"Closing ticket {self.channel_id}.", ephemeral=True)
```

| Class attribute | Default | Meaning |
|---|---|---|
| `auto_defer_delay` | `2.5` | Seconds after the click (as Discord timed it) before the library acknowledges a click `on_click` has not answered. A number above 0 and under 3.0, Discord's deadline |
| `allow_double_click` | `False` | Run a person's second click while their first is still running and has shown them nothing. By default it is dropped, judged per person, button, and message |
| `ephemeral_replies` | `False` | Whether `respond()`, here and in a modal the button opened, replies privately when the call gives no `ephemeral=` |
| `unauthorized_message` | `"You cannot interact with this."` | The ephemeral reply the default `on_unauthorized()` sends to a click `interaction_check` refused. `None` acknowledges the click with no reply |
| `error_message` | `"That didn't work because of an error in the bot."` | The text of the default `on_error()`'s ephemeral reply to a click whose code raised. `None` logs the error and acknowledges the click with no reply |
| `required_permissions` | `None` | A `discord.Permissions` every click must hold, read from `interaction.permissions` on each click. A click `interaction_check` admits without them is refused, and answered by `on_missing_permissions()` |
| `missing_permissions_message` | `"You need {permissions} to use this."` | The ephemeral reply the default `on_missing_permissions()` sends to a click without `required_permissions`; `{permissions}` names only what the person lacks, in bold, as Discord's role settings name each permission ("the **Manage Channels** permission"). `None` acknowledges the click with no reply |

Raises `TypeError` or `ValueError` when the class is defined for:

- a class attribute of the wrong type or value
- a subclass with no `template=` (discord.py's check)
- with the default `from_custom_id`, a template group `__init__` cannot take, or a keyword `__init__` needs that
  no group supplies

Building a button, or assigning its `custom_id`, raises `ValueError` when the template matches only the start of
the id or another class's template matches it too, since discord.py sends a click to every class whose template
matches the whole id. A button `from_custom_id` builds for a click is not checked.

<a id="auto-registration"></a>

Each subclass is registered when it is defined. `setup_middleware(PersistenceMiddleware(..., bot=bot))` hands every
registered class to the bot, and `PersistenceManager.reattach()` hands any defined since. Without persistence, call
`bot.add_dynamic_items()` in `setup_hook`.

#### `interaction_check(interaction, /)` *(async, override)* { #dynamic-interaction_check }

<a id="interaction_checkinteraction-bool"></a>

Return `False` to refuse the click, which `on_unauthorized()` then answers. The default returns `True`. A check
that raises refuses the click, which [`on_error()`](#dynamic-on_error) answers. The click's acknowledgement timer
starts before the check.

#### `on_unauthorized(interaction)` *(async, override)* { #dynamic-on_unauthorized }

Answers a click `interaction_check` refused. The default sends `unauthorized_message` as an ephemeral reply, or
nothing when it is `None`. It is not called when the check answered the click itself.

An override may reply through `respond()`. One that answers through `interaction.response` after the click was
acknowledged gets `unauthorized_message` sent in its place, with a WARNING naming `respond()`. One that sends nothing leaves the click
acknowledged, and one that raises goes to [`on_error()`](#dynamic-on_error), so the person gets `error_message`.

#### `on_missing_permissions(interaction, missing)` *(async, override)* { #dynamic-on_missing_permissions }

Answers a click `interaction_check` admits that lacks `required_permissions`. `missing` is a
`discord.Permissions` holding only what the clicker lacks. The default sends `missing_permissions_message`, its
`{permissions}` naming them, as an ephemeral reply, or nothing when it is `None`. An override is handled as
`on_unauthorized()` is: a late raw answer gets the default sent in its place, one that sends nothing leaves the click
acknowledged, and one that raises goes to `on_error()`.

#### `on_error(interaction, error)` *(async, override)* { #dynamic-on_error }

Runs when `on_click()`, or the `interaction_check` before it, raises; a check that raises refuses the click. The
default logs the error with its traceback and replies with `error_message` in the private embed a
[view's `on_error()`](views.md#on_error) sends. It also runs for an error in a modal the button opened, unless that
modal has an `on_error()` of its own. An override is handled as `on_unauthorized()` is, except that
what it raises itself is logged: by discord.py after `on_click()`, by the library after a check.

#### `on_click(interaction)` *(async, override)* { #on_click }

<a id="on_clickinteraction-none"></a>

Handles the click on the instance `from_custom_id` built. The default does nothing. `self.view` there is a copy of
the message's components, not the panel's view.

#### `respond(interaction, content=None, *, ephemeral=None, refused=False, **kwargs)` *(async)* { #dynamic-respond }

<a id="await-respondinteraction-contentnone-ephemeralfalse-kwargs"></a>

Sends a reply, as a followup once the click is acknowledged, where a bare `interaction.response.send_message()`
raises `InteractionResponded`. Takes what `send_message()` takes and returns the message it posted, or `None`.
Without `ephemeral=`, the class's `ephemeral_replies` decides, public by default. `refused` is there so a reply reads
the same as on a view, and does nothing on a button.

#### `edit_message(interaction, *, content=..., embed=..., embeds=..., attachments=..., view=..., allowed_mentions=..., delete_after=None)` *(async)* { #dynamic-edit_message }

Edits the message the button is on. It answers the click when nothing has, and otherwise edits the message
itself, where a bare `interaction.response.edit_message()` raises `InteractionResponded` and
`interaction.edit_original_response()` would change the button's own reply. What is not given stays as it is, and
`view=None` removes the buttons.

Returns the edited message, or `None` when Discord's answer carried none. Raises `discord.HTTPException` when
Discord refuses the edit. An edit that gets no answer while it acknowledges the click is sent once more, and if that
one gets none either, its error is raised (one of [`DISCORD_CALL_ERRORS`](errors.md#discord_call_errors)). A
live view on the message draws over the edit at its next redraw.

#### `open_modal(interaction, modal, *, fallback_message=None)` *(async)* { #dynamic-open_modal }

<a id="await-open_modalinteraction-modal-fallback_messagenone-bool"></a>

Opens `modal` and returns `True`. Once the click is acknowledged a modal can no longer open, so it sends
`fallback_message` as an ephemeral reply ("Could not open the form. Please try again." when `None`) and returns
`False`. Raises `ValueError` for a modal with no inputs or with an item Discord would refuse, as
[`open_modal()`](views.md#open_modal) does, and `RuntimeError` for one that already took a submission or timed out.

#### `from_custom_id(interaction, item, match, /)` *(async, classmethod)* { #from_custom_id }

<a id="from_custom_idcls-interaction-item-match-cls-classmethod"></a>

Builds the instance for a click by calling the class with the template's named groups. A group is an `int` when
`__init__` annotates its parameter `int` or `Optional[int]`, and always when it is named `user_id`, `guild_id`,
`channel_id`, `role_id`, or `message_id`. The rest are `str`.

`item` is the button discord.py found on the message and `match` the template's match. It runs before the library
times the click, so keep it fast: an exception here is logged by discord.py and the click goes unanswered.

---

## Modal Inputs { #modal-inputs }

### `Modal(title, inputs, callback=None, timeout=None, view_id=None, custom_id=None)` { #modal }

A `discord.ui.Modal` that runs each input's validators on a submission and hands the callback the values.
[Modals and Inputs](../guide/components/modals.md) teaches it.

- `title` (str): the modal's title
- `inputs` (list): the inputs on this page, or discord.py's own: a `discord.ui.TextInput`, or a
  `discord.ui.Label` around any modal input. For a select, [`SelectInput`](#selectinput) does that for you. A `discord.ui.TextDisplay`
  among them is shown as text and submits nothing. Discord caps a modal at 5 top-level inputs
- `callback`: takes `(interaction, values)`, a dict of submitted values keyed by each input's `custom_id`. Left
  out, the submission is acknowledged and nothing runs
- `timeout` (float): seconds the modal waits for a submission, or `None` for never
- `view_id` (str): the view whose state the modal belongs to. A `MODAL_SUBMITTED` action is dispatched before the
  callback runs
- `custom_id` (str): the modal's id, generated when left out. discord.py files an open modal by its `custom_id`
  alone, so two people with a modal of the same `custom_id` open share one entry: leave it unset unless one person
  at a time can have the modal open

Raises `TypeError` for:

- a `title` or `custom_id` that is not a str, or a `timeout` that is not a number
- an input that submits no value (a button, a select passed without its `Label`)
- a callback that cannot take `(interaction, values)`
- an unknown keyword (`on_submit=` is discord.py's method to override and the likely wrong guess for `callback=`)

Raises `ValueError` for:

- a `title` that is empty or over 45 characters
- a `custom_id` that is empty or over 100 characters
- two inputs with the same label, or two raw items with the same `custom_id`
- a `timeout` that is NaN or negative

| Class attribute | Default | Meaning |
|---|---|---|
| `auto_defer_delay` | `2.5` | Seconds after the submission (as Discord timed it) before the library acknowledges one nothing has answered, across the access check, the validators, and the callback. A number above 0 and under 3.0, checked when the class is defined: raise it on a subclass with a slow validator |
| `error_message` | `"That didn't work because of an error in the bot."` | The text of the default ephemeral reply to a submission whose validator, check, or callback raised. A modal that leaves it as it is uses the `error_message` of the view or dynamic button that opened it. `None` logs the error and acknowledges the submission with no reply |
| `stale_submission_message` | `"This form is no longer open. Please open it again."` | The ephemeral reply to a submission from someone the modal was not opened for. `None` acknowledges it with no reply |

What a submission does:

- Each validator gets what its input submits (`str` for text, `bool` for a checkbox, `list[str]` for a checkbox
  group, `list[discord.Attachment]` for an upload). On a failure the person gets an ephemeral error and the callback
  is skipped. A required input holding only spaces is refused too, naming the field, with its validators skipped
- A modal opened through `open_modal()` refuses a submission from anyone it was not opened for, replies with
  `stale_submission_message`, and logs a warning naming the `custom_id`
- A modal takes one submission: discord.py stops it once a submission returns, a rejected one included, so build a
  new `Modal` for each open. One a person closed without submitting is let go when they open another through
  `open_modal()`, unless someone else still has it open (Discord sends nothing when a modal closes). It is not
  stopped, so it can be opened again
- A modal opened from a button on a view answers its submission with that view's re-render, in one request, when
  the callback re-renders the view, as a click is answered. The callback then replies with `respond()`, since
  `interaction.response` raises `InteractionResponded` there. A view reacting to `MODAL_SUBMITTED` re-renders before
  the callback runs, leaving the answer to the callback
- When the view has closed by the time the callback runs, the callback still runs, and the person is told the
  session ended unless the callback answered (see [When the View Closes First](../guide/components/modals.md#when-the-view-closes-first))

Open a modal from a callback with [`self.open_modal(interaction, modal)`](views.md#open_modal), and from a slash
command with [`open_modal_safe(interaction, modal)`](views.md#open_modal_safe). Both send a fallback message when the
interaction was already acknowledged, which `interaction.response.send_modal()` does not.

#### `on_error(interaction, error)` *(async, override)* { #modal-on_error }

Runs when a validator, a check, or the callback raises. The default hands the error to the `on_error()` of what opened
the modal: the [view's](views.md#on_error), or that of the screen its panel shows now, or the
[dynamic button's](#dynamic-on_error). When that one shows the person nothing, the default reply follows it, since the
modal has closed as if its answer were kept.

A modal opened another way, such as with [`open_modal_safe()`](views.md#open_modal_safe), logs the error with its
traceback and replies with `error_message` itself.

Override it to answer for this modal alone, through `self.respond(interaction, ...)`: an answer through
`interaction.response` after the submission was acknowledged gets the default sent in its place, with a WARNING.
[`submit()`](#submit) runs it too, and then raises the error to the test.

#### `submit(interaction, values, *, raise_errors=True)` *(async)* { #submit }

<a id="await-modalsubmitinteraction-values-bool"></a>

Runs a submission offline, through the pipeline a real one takes: the validators, the values written back to the
inputs, the `MODAL_SUBMITTED` dispatch, and the acknowledgement timer. [Testing a Modal Offline](../guide/components/modals.md#testing-a-modal-offline)
teaches it.

- `values` (dict): keyed by an input's `label` (`"Emoji"`) or its `custom_id` (`"input_emoji"`). An input left out
  keeps the value it holds, and a choice never given one holds its defaults. A choice takes its
  options' values (`"yes"`, not `True`): a list of them for a raw select or a checkbox group, even one that takes a
  single pick, one value for a radio group, and either for a `SelectInput` that takes one. A role, channel, or member
  select takes ids, as [`pick()`](testing.md#pick) does, or the objects. A label comes from a `discord.ui.Label`'s text or an input's own label, never from a
  raw component's deprecated `label`, and when a raw input's `custom_id` equals another input's label, the
  `custom_id` wins
- `raise_errors` (bool): `False` returns `False` when a validator, a check, or the callback raised, for a test of
  the reply `on_error()` sends

Returns `True` when the submission was accepted and the callback ran, `False` when a validator refused it.
It also returns `False` for a submission refused where a real one is: from someone the modal was not opened for,
by the access check of the view or dynamic button that opened it, or by the modal's own `interaction_check`.

An error a validator, a check, or the callback raised is raised here once `on_error()` has run, unless
`raise_errors` is `False`. An error `on_error()` itself raises is raised either way.

Raises `ValueError` for:

- a key naming no input, listing the ones that exist
- a choice value no option has
- a list Discord never sends: one that names an option twice, more options than the control's `max_values`, or some
  but fewer than its `min_values`. An empty list for an optional control is accepted

Discord's modal checks an input's `min_length` and `max_length`, and that a required one is filled, before it sends
anything. `submit()` does not, so only a [validator](validation.md) can refuse text here.

Raises `TypeError` for a choice value that is not text, or not a list of text for a raw select or a checkbox group, and
for a `raise_errors` that is not a bool. Raises `RuntimeError` when an input has no storage behind its value
(discord.py moved the attribute), and when the pipeline never ran: an `on_submit()` override must `await
super().on_submit(interaction)`. Calling the stored callback directly skips the validators, and a test written that
way passes on input the modal would refuse.

```python
from cascadeui import Modal, TextInput, min_length

modal = Modal("Rename", [TextInput("Name", validators=[min_length(3)])])

assert await modal.submit(interaction, {"Name": "ab"}) is False   # the validator refuses it
assert await modal.submit(interaction, {"Name": "Ada"}) is True
```

#### `wait()` *(async)* { #modal-wait }

Returns once the modal is submitted (`False`) or times out (`True`), as discord.py's `wait()` does. Awaited in a
click's callback on the view that opened it through `open_modal()`, a plain `discord.ui.Modal`'s too, it gives up the view's
[click turn](../guide/views/responding.md#clicks-take-turns) while it waits and takes it back before returning, so
other clicks on the view run meanwhile and the code after `wait()` runs after them. Discord sends nothing when the
person closes the modal, so that `wait()` never returns, and the view goes on working without it.

It is the view's [`release_turn()`](views.md#release_turn) around discord.py's `wait()`, so a timeout around it
(`asyncio.timeout()`, or `asyncio.wait_for()` from Python 3.12) resumes the callback holding the turn again. Before
3.12 `wait_for()` runs the wait in a task of its own, which keeps the turn, so give the modal a `timeout` there.

#### `release_turn()` { #modal-release_turn }

The [`release_turn()`](views.md#release_turn) of the view that opened this modal, for a subclass that was not handed
the view: other clicks on the panel run while its work waits. It does nothing for a modal no view opened.

```python
from cascadeui import Modal, TextInput


class DeleteMessages(Modal):
    def __init__(self, channel):
        super().__init__("Delete Messages", [TextInput("Reason")], callback=self.delete)
        self.channel = channel

    async def delete(self, interaction, values):
        await self.respond(interaction, "Deleting...", ephemeral=True)
        async with self.release_turn():
            await self.channel.purge(limit=100)
```

#### `on_submit(interaction)` *(async, override)* { #on_submit }

Runs the validators and the callback for a submission. An override calls `await super().on_submit(interaction)`
and replies with `respond()`.

#### `respond(interaction, content=None, *, ephemeral=None, refused=False, **kwargs)` *(async)* { #modal-respond }

Sends a reply, as a followup once the submission is acknowledged (by a slow validator's acknowledgement timer, for
instance), where `interaction.response.send_message()` raises `InteractionResponded`. Returns the message it posted,
or `None`. Without `ephemeral=`, the `ephemeral_replies` of the view or dynamic button that opened the modal decides.
`refused=True` turns down the dropdown pick that opened the modal, so the dropdown goes back.

#### `from_fields(title, fields, *, callback=None, values=None, timeout=None, view_id=None, custom_id=None)` *(classmethod)* { #from_fields }

Builds a modal from the field list a [`FormView`](patterns.md#formview) takes: dicts or `FormField` objects, up to
five. Each field becomes the input a form's Edit modal gives it, keyed by its `id`.

The callback receives the answers keyed by field id and parsed by type, as a form's `on_submit` gets them; an answer
that does not parse is refused like a failing validator. `values` maps field ids to current answers to open on. Called
on a subclass, it returns that subclass. See [A Modal From a Field List](../guide/components/modals.md#from-fields).

Raises `TypeError` and `ValueError` as a form does for its fields, and `ValueError` for no fields or more than five,
a key of `values` that is no field's id, and a field setting `group` or `secret`.

#### `add_item(item)` { #modal-add_item }

discord.py's `add_item`, refusing a button and a select passed without its `Label` with `TypeError`, since Discord
refuses a modal holding either when it opens. A raw checkbox group, file upload, or string select whose
`min_values` is 0 while it is required raises `ValueError`, since no pick can satisfy both. A modal holds five
items, and discord.py raises `ValueError` at a sixth.

### `TextInput(label, placeholder=None, default=None, required=True, min_length=None, max_length=None, style=TextStyle.short, validators=None, description=None, key=None)` { #textinput }

A text field. Inside a `Modal` it is a `discord.ui.Label` around a `discord.ui.TextInput`.
[TextInput](../guide/components/modals.md#textinput) teaches it.

- `label` (str): the field's title
- `placeholder` (str): shown while the field is empty, up to 100 characters
- `default` (str): the field's starting text, up to 4000 characters and within `min_length` and `max_length`. An
  empty one is not sent
- `required` (bool): Discord refuses the submission while the field is empty
- `min_length` (int, 0 to 4000), `max_length` (int, 1 to 4000): the answer's length
- `style` (`discord.TextStyle`): `TextStyle.long` for several lines
- `validators` (list): functions each taking `(value, field, all_values)`. `Modal` collects them, keyed by the
  input's `custom_id`. See [Validation](validation.md)
- `description` (str): a line of help under the title, up to 100 characters. Every input takes it

Raises `ValueError` for:

- a bound out of range, or a `min_length` above `max_length`
- a text past its length
- a `default` longer than `max_length` or, unless it is empty, shorter than `min_length`

Raises `TypeError` for a text that is not a str and a `style` that is not a `discord.TextStyle`.

The `custom_id` is `input_` and the label's ASCII letters and digits, lowercased, each other run of characters one
underscore (`"Preferred Roles"` gives `input_preferred_roles`). When an earlier input on the same modal already
holds that id (a label in another script or of emoji, or one differing only in punctuation or case), the later
input takes a code made from its label after it.

With `key=` the `custom_id` is the key itself, and the
callback's `values` holds the answer under it; a key that is not a str of 1 to 100 characters, not all spaces,
raises, and so does one an earlier input on the modal already holds. Every input takes `key=`. After a
submission `.value` holds the answer, a str.

### `Checkbox(label, default=False, validators=None, description=None, key=None)` { #checkbox }

A single checkbox. `default` (bool) is its starting state. After a submission `.value` holds a bool.

### `CheckboxGroup(label, options, required=True, min_values=None, max_values=None, validators=None, description=None, key=None)` { #checkboxgroup }

A group of checkboxes, any number picked. [CheckboxGroup and RadioGroup](../guide/components/modals.md#checkboxgroup)
teaches it.

- `options` (list): dicts (`{"label": ..., "value": ..., "default": False}`) or `discord.CheckboxGroupOption`
  instances, 1 to 10 of them
- `min_values` (int, 0 to 10), `max_values` (int, 1 to 10): how many may be picked; 0 needs `required=False`. Left
  out, Discord takes 1 and the number of options

Raises:

- `ValueError` for an option count or a bound out of range
- `ValueError` for a `min_values` above `max_values` or above the option count, or of 0 while `required` is `True`
- `ValueError` for an option's label, value, or description over 100 characters
- `TypeError` for an option dict key a letter or two off one it reads (`"valeu"`)

After a submission `.values` holds the picked values, a list of str.

### `RadioGroup(label, options, required=True, validators=None, description=None, key=None)` { #radiogroup }

A group of options, one picked. `options` takes what `CheckboxGroup`'s takes, 2 to 10 of them, and raises
`ValueError` as it does. After a submission `.value` holds the picked value, a str, or `None` when nothing was
picked.

### `SelectInput(label, options=None, *, select=None, placeholder=None, required=True, min_values=None, max_values=None, validators=None, description=None, key=None)` { #selectinput }

A dropdown. [A Dropdown](../guide/components/modals.md#dropdown) shows both kinds.

- `options` (list): 1 to 25 dicts or `discord.SelectOption` objects, as [`Dropdown`](#dropdown) takes
- `select`: a `discord.ui.RoleSelect`, `ChannelSelect`, `UserSelect`, or another select, in place of `options`. Its own
  `placeholder`, `min_values`, `max_values`, and defaults apply, and it keeps its `custom_id` when `key` is left out
- `placeholder` (str): the grey text of an empty dropdown, up to 150 characters
- `required` (bool): whether a pick is needed. Set it here, not on `select`
- `min_values`, `max_values` (int): the fewest and most picks it takes. Left out, the most is one, and the fewest is one
  when `required`, else none

After a submission `.value` holds the pick, or `None` when it was left empty, and a list when `max_values` is above 1.
`.values` is always the list, and `.options` the choices of a dropdown given `options`. The modal's callback and the validators receive what `.value` holds.

`select` is copied into each modal, so read the pick from the `SelectInput`, not from it.

Raises `TypeError` for neither or both of `options` and `select`, and `ValueError` for:

- `placeholder`, `min_values`, or `max_values` beside `select`
- a `select` whose own `required` was changed from discord.py's default and differs from this one. One equal to that
  default cannot be told from one left alone, so this one applies
- a `select` with a callback, which a modal never runs, or with no options
- a count Discord refuses, or a `min_values` no answer can meet
- anything else Discord would refuse when the modal opens: a disabled `select`, one with more or fewer `default_values`
  than it takes, text over its cap

### `FileUpload(label, required=True, min_values=None, max_values=None, validators=None, description=None, key=None)` { #fileupload }

A file picker. `min_values` (int, 0 to 10) and `max_values` (int, 1 to 10) set how many files, and raise
`ValueError` out of range, out of order, or at 0 while `required` is `True`. After a submission `.values` holds a list of `discord.Attachment`.
Read the files in the callback and keep the attachments out of the state store.

---

## Layout Builders { #v2-helpers }

Functions that return discord.py's own V2 components, for a `StatefulLayoutView`. [Layout Builders](../guide/components/layout-builders.md)
teaches them. Each that returns one component takes `id=` ([Naming a Component](#naming-a-component)), and each that
takes a `custom_id` raises `TypeError` for one that is not a str, as discord.py's components do. Inside a persistent
view, pass `custom_id=` to every builder that makes a button: generated ids do not survive a restart.

### `card(*children, color=None, spoiler=False, id=None)` { #card }

<a id="cardchildren-colornone-spoilerfalse"></a>

A `Container` around `children`, a str becoming a `TextDisplay`. [Cards](../guide/components/layout-builders.md#cards)
teaches it.

- `color` (`discord.Colour` or int): the accent stripe, `0x5865F2` as good as `discord.Colour(0x5865F2)`. Left out,
  the view's theme decides, or outside a view the default theme, once the bot has set one
- `spoiler` (bool): hide the whole card behind a spoiler

Raises `ValueError` for a `Container` among the children (Discord refuses a container inside a container, so
`alert()`, `card()`, and `stats_card()` go beside a card, never in one) and for a `color` outside `0x000000` to
`0xFFFFFF`. Raises `TypeError` for a `color` of another type, a bool included.

```python
from discord.ui import TextDisplay

from cascadeui import divider

card(
    "## Title",
    TextDisplay("Content"),
    divider(),
    color=discord.Colour.blurple(),
)
```

### `key_value(data, id=None)` { #key_value }

<a id="key_valuedata"></a>

A `TextDisplay` with one line per pair, the label in bold. `data` is a dict, or a sequence of `(label, value)`
pairs where a label may repeat (two players with one name), each value shown through `str()`.
[Labeled Values](../guide/components/layout-builders.md#labeled-values) teaches it. Raises `ValueError` for empty
`data`, since Discord takes no empty text: show a line of your own for someone with no numbers yet.

```python
from cascadeui import key_value

key_value({"Status": "Online", "Users": 42})   # **Status:** Online / **Users:** 42
```

### `stats_card(title, stats, *, color=None, footer=None, spoiler=False, id=None)` { #stats_card }

<a id="stats_cardtitle-stats-colornone-footernone-spoilerfalse"></a>

A `card` with `title` as its heading, `stats` shown as `key_value` shows it, and `footer` as small text below. An
empty `title` gives no heading, and `color` and `spoiler` work as on `card`. A refused `stats`, an empty one
included, raises naming `stats_card`.

```python
from cascadeui import stats_card

stats_card("Match Stats", {"Goals": 3, "Shots": 11}, footer="Updated live")
```

### `alert(message, level="info", id=None)` { #alert }

<a id="alertmessage-levelinfo"></a>

A colored `Container` with an emoji before `message`. `level` is `"success"` (green), `"warning"` (gold),
`"error"` (red), or `"info"` (blurple). [Status Messages](../guide/components/layout-builders.md#status-messages)
teaches it. Raises `ValueError` for another `level`.

### `divider(large=None, id=None)` { #divider }

<a id="dividerlargenone"></a>

A visible `Separator`. `large=True` gives large spacing and `False` small. Left out, the view's theme's
`separator_spacing` decides. Outside a view the default theme's does, once the bot has set one, and it is small
before that.

### `gap(large=None, id=None)` { #gap }

<a id="gaplargenone"></a>

A `Separator` with no line, its spacing set as `divider()`'s is.

### `action_section(text, *, label, callback, style=ButtonStyle.secondary, emoji=None, custom_id=None, disabled=False, allow_double_click=False, owner_only=False, id=None)` { #action_section }

<a id="action_sectiontext-label-callback-emojinone-stylesecondary-custom_idnone-disabledfalse-allow_double_clickfalse"></a>

A `Section` with `text` beside a `StatefulButton`. `callback` takes the interaction alone, and one that requires
a second argument raises `TypeError`. `disabled=True` greys the button out, and `allow_double_click` and
`owner_only` work as on `StatefulButton`. [A Button](../guide/components/layout-builders.md#a-button) teaches it.

```python
from cascadeui import action_section

action_section("Click to refresh", label="Refresh", callback=self.on_refresh, emoji="\N{ANTICLOCKWISE DOWNWARDS AND UPWARDS OPEN CIRCLE ARROWS}")
```

### `toggle_section(text, *, active, on_toggle, labels=("Enabled", "Disabled"), emoji=None, custom_id=None, disabled=False, id=None)` { #toggle_section }

<a id="toggle_sectiontext-active-callback-labelsenabled-disabled-emojinone-custom_idnone-disabledfalse"></a>

A `Section` with `text` beside a button, green while `active` and red otherwise. [An On/Off Switch](../guide/components/layout-builders.md#an-onoff-switch)
teaches it.

- `on_toggle`: takes `(interaction)`, or `(interaction, active)` to receive the state the click asks for (the flip
  of the drawn `active`), the keyword `toggle_button` takes. One that can take neither raises `TypeError`, as does
  leaving it out. `callback=` is its old name, deprecated since 4.3.0: it warns, and passing both raises `TypeError`
- `labels`: the button's text while active and while not

Raises `TypeError` for `labels` given as a str or as no sequence, and `ValueError` for a sequence that does not hold
two str or holds one over 80 characters (checked when built, since one of the two shows only after a click). The
second click of a double-click is dropped rather than flipping the toggle back, since both clicks
come from the same render.

### `link_section(text, *, label, url, emoji=None, disabled=False, id=None)` { #link_section }

<a id="link_sectiontext-label-url-emojinone-disabledfalse"></a>

A `Section` with `text` beside a link button that opens `url`. It takes no callback, since Discord opens the link
itself, and checks `url` as `LinkButton` does. [A Link](../guide/components/layout-builders.md#a-link) teaches it.

### `image_section(text, *more_text, url, description=None, spoiler=None, id=None)` { #image_section }

<a id="image_sectiontext-more_text-url-descriptionnone-spoilerfalse"></a>

A `Section` with `text`, and up to two `more_text` lines, beside a `Thumbnail`. A fourth text raises `ValueError`,
since Discord's section holds three. [A Thumbnail](../guide/components/layout-builders.md#a-thumbnail) teaches it.

- `url` (`MediaInput`): the image, a web address, a `discord.File`, or an object with a `.url` such as
  `member.display_avatar`. `None`, as `guild.icon` can be, returns the lines as one `TextDisplay`
- `description` (str): the thumbnail's alt text, up to `MAX_MEDIA_DESCRIPTION_CHARACTERS`
- `spoiler` (bool): blur the thumbnail

Left out, `description` and `spoiler` take a `discord.File`'s own, and a value given wins.

### `confirm_section(text, *, on_confirm, on_cancel, confirm_label="Confirm", cancel_label="Cancel", confirm_emoji=..., cancel_emoji=..., confirm_style=ButtonStyle.success, cancel_style=ButtonStyle.secondary, custom_id=None)` { #confirm_section }

<a id="confirm_sectiontext-on_confirm-on_cancel-confirm_labelconfirm-cancel_labelcancel-confirm_emoji-cancel_emoji-confirm_stylebuttonstylesuccess-cancel_stylebuttonstyledanger-custom_idnone"></a>

A confirm prompt: returns `[TextDisplay, ActionRow]`, the prompt and its two buttons, to splat into `card(...)` or
add to the view. Both callbacks take the interaction alone, and one that requires a second argument raises
`TypeError`. The prompt takes one answer: once one button's callback runs, a click on either button sent before it
finishes is dropped, whoever sent it. [Asking to Confirm](../guide/components/layout-builders.md#asking-to-confirm)
teaches it.

The default styles suit a constructive prompt. A destructive one passes `confirm_style=ButtonStyle.danger`, or the
button that deletes shows green.

Confirm shows ✅ and Cancel ❌ unless you pass another emoji, or `None` for none. A red button has none by default.

```python
from cascadeui import confirm_section

card(
    "## Reset settings?",
    *confirm_section("This cannot be undone.", on_confirm=self.do_reset, on_cancel=self.keep),
)
```

### `gallery(*media, descriptions=None, spoilers=None, id=None)` { #gallery }

<a id="gallerymedia-descriptionsnone-spoilersnone"></a>

A `MediaGallery` of the images passed as separate arguments (not a list), each a [`MediaInput`](#mediainput).
`descriptions` and `spoilers` are sequences beside `media`: alt text and a blur flag per image. A `discord.File`
whose entry is `None`, or left out, gives its own, and `False` shows it unblurred. [Images and Files](../guide/components/layout-builders.md#images-and-files)
teaches it.

### `file_attachment(url, *, spoiler=None, id=None)` { #file_attachment }

<a id="file_attachmenturl-spoilerfalse"></a>

A `File` component: a file shown in the panel for people to download. `url` is an `attachment://<filename>`
reference, a `discord.File` (its `.uri`), or an `UnfurledMediaItem` carrying one, and the file itself goes out with
the send or through `get_files()` ([Files and Media](../guide/components/files.md)). `spoiler=True` blurs it, and
left out, a `discord.File`'s own `spoiler` decides.

Raises `ValueError` for an empty reference and for any other address, since Discord's File component shows only a
file uploaded with the message. Raises `TypeError` for a reference of another type.

### `progress_bar(value, max_value, *, width=20, filled="█", empty="░", show_percent=True, id=None)` { #progress_bar }

<a id="progress_barvalue-max_value-width20-filled-empty-show_percenttrue"></a>

A `TextDisplay` holding a text bar. [Progress Bars](../guide/components/layout-builders.md#progress-bars) teaches it.

- `value`, `max_value` (int or float): the progress and its full mark. A `value` outside 0 to `max_value` is
  clamped
- `width` (int): the cells in the bar
- `filled`, `empty` (str): the cell glyphs
- `show_percent` (bool): add the percentage after the bar

The cells and the percentage round to the nearest whole, halves up (5 of 8 reads 63%), and a value short of
`max_value` never shows a full bar or 100%.

Raises:

- `TypeError` for a `value` or `max_value` that is not a number (a bool included)
- `TypeError` for a `width` that is not an int, or a glyph that is not a str
- `ValueError` for NaN, and for a `max_value` or `width` of 0 or less

```python
from cascadeui import progress_bar

progress_bar(7, 10)   # [██████████████░░░░░░] 70%
```

### `render_progress(value, max_value, *, width=20, filled="█", empty="░", show_percent=True)` { #render_progress }

<a id="render_progressvalue-max_value-width20-filled-empty-show_percenttrue"></a>

The same bar as a str, for text a caller is already building: a leaderboard row's second line, a `key_value` value.
`progress_bar` is built from it, so the two never draw differently and refuse the same inputs, each naming itself.

```python
from cascadeui import render_progress

f"{name} {render_progress(wins, games, width=6)}"   # Ada [████░░] 66%
```

---

## Choice Controls { #choice-controls }

Controls that show which option is picked. [Choice and Toggle Controls](../guide/components/choice-controls.md)
teaches them.

### `choice_row(options, *, on_select, selected=None, multi=False, min_values=0, disabled=False, allow_reselect=False, button_threshold=5, active_style=ButtonStyle.primary, inactive_style=ButtonStyle.secondary, placeholder=None, custom_id="choice", id=None)` { #choice_row }

<a id="choice_rowoptions-on_select-selectednone-multifalse-min_values0-disabledfalse-allow_reselectfalse-button_threshold5-active_styleprimary-inactive_stylesecondary-placeholdernone-custom_idchoice"></a>

One `ActionRow` that picks one option, or several: a row of buttons, the picked ones highlighted, at or below
`button_threshold` options, and a dropdown for more, up to 25.

- `options`: a `{label: value}` dict, `(label, value)` pairs, or [`Choice`](#choice) entries. A value may be any
  Python object, an unhashable one included. The builder turns it to a str for Discord and back, so `on_select`
  gets the value itself
- `on_select`: takes `(interaction, value)`, the picked value, or a list of them with `multi=True`. One that cannot
  take both raises `TypeError`
- `selected`: the picked value, or with `multi=True` a collection of them. With `multi=True` it may be a function
  taking no arguments that returns that collection (`selected=lambda: self.picked`), read when built and at every
  toggle, so a toggle merges into the selection the view holds even while a `reload()` in another task holds back
  the render of an earlier toggle. With a plain collection a toggle merges into what the newest render shows. A
  class is never called: an `Enum` class stands for its members
- `multi` (bool): pick any number. The buttons toggle, and the dropdown takes up to every option
- `min_values` (int): the fewest a multi-select may hold. The dropdown passes it to Discord, and the buttons
  disable the picked options while the selection holds that many or fewer. A selection that starts below it can
  still grow to it. A single-select takes 0 or 1. Options sharing a value count, and reach `on_select`, as one
- `disabled` (bool): grey the whole control out
- `allow_reselect` (bool): `True` makes a second pick of a single-select's picked option call `on_select` again. By
  default that pick does nothing, though the option keeps its full color. A multi-select ignores this
- `button_threshold` (int, 0 to 5): the most options drawn as buttons
- `active_style`, `inactive_style` (`ButtonStyle`): the buttons' colors. A dropdown has no per-option style
- `placeholder` (str): the dropdown's placeholder
- `custom_id` (str): the base of the ids. Each option's suffix is its `Choice.key`, else its position: a button's
  id is `{custom_id}_{suffix}`, and a dropdown option's value is the suffix. Inside a persistent view the ids are
  kept, so give each control its own `custom_id` and its options keys (or a fixed order), since a position names
  whichever option sits there now. Outside one, the ids come from what each option does, and passing a `custom_id`
  other than the default `"choice"` keeps a click made just as the page turns, for a control that does the same on
  every page ([When the Page Turns](../guide/components/layout-rules.md#when-the-page-turns))

A pick that would leave a multi-select under `min_values` (sent from a copy of the message drawn before the
minimum changed, from behind another toggle, or a dropdown pick of options sharing a value), and a dropdown pick
naming an option the control no longer has, run nothing and are answered with the view's current render. The
second click of a double-click on one option is dropped rather than toggling it back.

Raises `ValueError` for:

- an empty `options`, or more than 25
- a `button_threshold` outside 0 to 5
- a `min_values` above the distinct option values (or above 1 without `multi=True`, naming it)
- an empty `key`, or a `key` too long for `{custom_id}_{key}` to fit 100 characters (with `custom_id=None`, too
  long for a dropdown value, which Discord caps at 100)
- two options that would share a suffix
- in the dropdown form, a `custom_id` over 100 characters

The key rules hold in both forms, so a row that grows into a dropdown takes the same keys.

Raises `TypeError` for:

- an `on_select` that is not callable
- a `key` that is not a str, or a `button_threshold` or `min_values` that is not an int
- an async `selected`, or a single-select `selected` that is callable and no option's value

[Picking One Option](../guide/components/choice-controls.md#picking-one-option) teaches it.

```python
from cascadeui import choice_row

choice_row(
    {"Easy": Difficulty.EASY, "Hard": Difficulty.HARD},
    selected=self.difficulty,
    on_select=self.set_difficulty,
)
```

### `Choice(label, value, emoji=None, description=None, key=None)` { #choice }

An option for `choice_row` (a `NamedTuple`), for one that needs an emoji, a dropdown description, or, in a
persistent view, a `key` that keeps its id and its dropdown value when another option is removed or the list
reordered. `description` shows on the dropdown alone. A `key` is a non-empty str, `None` meaning the option's
position.

```python
from cascadeui import Choice

Choice("Goals", Event.GOAL, emoji="\N{SOCCER BALL}", description="Match goals", key="goals")
```

### `toggle_button(*, active, on_toggle, labels=("Enabled", "Disabled"), emoji=None, disabled=False, custom_id=None, id=None)` { #toggle_button }

<a id="toggle_button-active-on_toggle-labelsenabled-disabled-emojinone-custom_idnone"></a>

A button that switches between `labels`, green while `active`: the `toggle_section` button without its text, for
an `ActionRow`. `on_toggle` takes `(interaction, active)`, the new state, and one that cannot take both raises
`TypeError`. `disabled=True` greys it out, as on `toggle_section`.

`labels` is checked as `toggle_section` checks it. The second click of a double-click is dropped, and a click the
callback leaves unanswered is answered with the view's current render (one the library acknowledged first is
redrawn with an edit), so the new label shows without a `refresh()`. [An On/Off Button](../guide/components/choice-controls.md#an-onoff-button) teaches it.

```python
from discord.ui import ActionRow

from cascadeui import toggle_button

ActionRow(toggle_button(active=self.notify, on_toggle=self.set_notify))
```

### `cycle_button(*, values, on_change, selected=..., labels=None, style=ButtonStyle.secondary, emoji=None, start=0, custom_id=None, id=None)` { #cycle_button }

<a id="cycle_button-values-on_change-selected-labelsnone-stylesecondary-emojinone-start0-custom_idnone"></a>

A button that steps through `values`, one per click, wrapping at the end, for a setting with three or more
options where a select is more than it needs. [A Button That Steps Through Values](../guide/components/choice-controls.md#a-button-that-steps-through-values)
teaches it.

- `values`: the values, any iterable but a str (which would step one character at a time)
- `on_change`: takes `(interaction, value)`, the value just stepped to. One that cannot take both raises
  `TypeError`
- `selected`: the value the button shows, so a view that rebuilds it on each redraw passes the value it holds.
  Left out, the first value. The `...` in the signature means left out, since `None` can be a value: passing
  `...` itself names a value no button holds, and raises
- `labels`: the button text per value, `str(value)` by default
- `start` (int): a position to show in place of `selected`, for a caller holding one

Raises:

- `TypeError` for `values` or `labels` given as a str, or a `start` that is not an int
- `TypeError` for both `selected` and a nonzero `start`
- `ValueError` for a `selected` not among `values`, or a `start` past its end
- `ValueError` for empty `values`, or `labels` that do not match them one for one
- `ValueError` for a label over 80 characters (every label is checked when built, since each shows only once the
  button reaches its value)

The second click of a double-click is dropped rather than skipping a value, and a click the callback leaves
unanswered is answered with the view's current render.

```python
from cascadeui import cycle_button

cycle_button(values=["Low", "Medium", "High"], selected=self.preset, on_change=self.set_preset)
```

### `button_row(buttons, *, style=ButtonStyle.secondary, emoji=None, custom_id=None, allow_double_click=False, id=None)` { #button_row }

<a id="button_rowbuttons-stylesecondary-emojinone-custom_idnone-allow_double_clickfalse"></a>

An `ActionRow` of up to five `StatefulButton`s. [A Row of Buttons](../guide/components/choice-controls.md#a-row-of-buttons)
teaches it.

- `buttons`: a `{label: callback}` dict, `(label, callback)` pairs, or [`RowButton`](#rowbutton) entries. Each
  callback takes the interaction alone, and one that requires a second argument raises `TypeError`
- `style`, `emoji`: for entries that set none
- `custom_id` (str): inside a persistent view, the base of each button's id, `{custom_id}_{key}` with its
  `RowButton.key`, else its position. Outside one, each id comes from what the button does, and passing a `custom_id`
  keeps a click made just as the page turns, for buttons that do the same on every page
  ([When the Page Turns](../guide/components/layout-rules.md#when-the-page-turns))
- `allow_double_click` (bool): for every button, as on `StatefulButton`

Raises `ValueError` for:

- no buttons, or more than five
- an entry showing neither a label nor an emoji (its own or the row's), which Discord refuses
- with `custom_id`, two buttons sharing a suffix, or a key too long for `{custom_id}_{key}` to fit 100 characters

```python
from cascadeui import button_row

button_row({"Save": self.save, "Reset": self.reset}, style=discord.ButtonStyle.primary)
```

### `RowButton(label, callback, emoji=None, style=None, disabled=False, key=None, owner_only=False, allow_double_click=None)` { #rowbutton }

An entry for `button_row` and `tab_nav` (a `NamedTuple`), for a button that needs its own emoji, style,
`disabled`, `owner_only`, or `allow_double_click` (as on `StatefulButton`), or, in a persistent view, a `key` that
keeps its id when another button is removed or the row reordered. `label` may be `None` for a button showing its
emoji alone, `emoji`, `style`, and `allow_double_click` left out take the row's (a tab's double-click rule is off),
and `key` left out means the position. A `key` is a non-empty str, and `disabled`, `owner_only`, and an
`allow_double_click` given are bools. `tab_nav` refuses a `style`, since a tab's style follows which tab is open.

```python
from cascadeui import RowButton

RowButton("Wins", self.show_wins, emoji="\N{MONEY BAG}", style=discord.ButtonStyle.success, key="wins")
```

### `tab_nav(tabs, *, active=None, active_style=ButtonStyle.primary, inactive_style=ButtonStyle.secondary, allow_reselect=True, custom_id=None, id=None)` { #tab_nav }

<a id="tab_navtabs-activenone-active_styleprimary-inactive_stylesecondary-custom_idnone"></a>

An `ActionRow` of tab buttons, lighter than a `TabLayoutView`. [Tabs](../guide/components/choice-controls.md#tabs)
teaches it.

- `tabs`: a `{label: callback}` dict, `(label, callback)` pairs, or `RowButton` entries, each callback taking the
  interaction alone
- `active` (str): the tab drawn open, named by its key or its label. Left out, the first
- `active_style`, `inactive_style` (`ButtonStyle`): the open tab's style and the rest's
- `allow_reselect` (bool): `False` makes a click on the open tab do nothing. By default it runs the tab's callback again
- `custom_id` (str): as on `button_row`

Raises `ValueError` for:

- a tab showing neither a label nor an emoji
- a `RowButton` that sets a `style`
- an `active` naming no tab or more than one (two tabs sharing the label it names)
- with `custom_id`, two tabs sharing an id, or a key too long to fit

```python
from cascadeui import tab_nav

tab_nav({"Overview": self.show_overview, "Settings": self.show_settings}, active="Overview")
```

---

## Grids { #grids }

[Grids](../guide/components/grids.md) teaches them.

### `emoji_grid(rows, cols, *, fill="⬛", row_labels=None, col_labels=None, corner=None, cell_sep=" ", id=None)` { #emoji_grid }

<a id="emoji_gridrows-cols-fill-row_labelsnone-col_labelsnone-cornernone-cell_sep"></a>

Returns an [`EmojiGrid`](#emojigrid), a board of cells drawn in one `TextDisplay`, for a `card()` or a `Container`.

- `rows`, `cols` (int): the board's size
- `fill` (str): every cell's starting glyph
- `row_labels`, `col_labels`: `"alpha"` (letters, up to 26), `"numeric"` (keycaps, up to 10), or a list of
  label strings
- `corner` (str): the glyph where the two label axes meet, `fill` by default. It takes both axes labeled
- `cell_sep` (str): what goes between cells

Raises `TypeError` for a size that is not an int (a bool included) and for labels that are no sequence or hold a
non-str. Raises `ValueError` for:

- a size below 1
- any other str as labels, so a mistyped preset is caught rather than drawn one character per row
- more labels than a preset has, or a list of labels that is not one per row or column
- a `corner` without both axes labeled
- a board past 4000 characters

```python
from cascadeui import emoji_grid

grid = emoji_grid(10, 10, fill="\N{LARGE BLUE SQUARE}", row_labels="alpha", col_labels="numeric")
grid[3, 5] = "\N{COLLISION SYMBOL}"
```

### `EmojiGrid` { #emojigrid }

The `TextDisplay` subclass `emoji_grid` returns. It redraws its text on every change.

- `grid[key]` reads a cell and `grid[key] = glyph` sets one. A key is a `(row, col)` pair or a flat index, and a
  list of keys sets several cells at once
- `fill_rect(top_left, bottom_right, value)` sets every cell in the rectangle, each corner a key
- `clear()` puts every cell back to `fill`
- `rows` and `cols` read the board's size, labels left out

A key out of range raises `IndexError`, a glyph that is not a str `TypeError`, and a tuple of coordinates (several
cells passed as one key) `TypeError` pointing to a list.

### `button_grid(rows, cols, cell_factory)` { #button_grid }

<a id="button_gridrows-cols-cell_factory"></a>

Returns a list of `ActionRow`s holding a button per cell, each built by `cell_factory(row, col)`. `cols` runs 1 to
5, the buttons one row holds, and `rows` up to `40 // (cols + 1)`, since each row is a component beside its
buttons in the 40 a message holds (6 rows of 5, 20 of 1). Raises `TypeError` for a size that is not an int (a bool
included) or a `cell_factory` that returns anything but a `discord.ui.Button`, naming the cell, and `ValueError`
for a size outside those bounds.

```python
from cascadeui import StatefulButton, button_grid

for row in button_grid(3, 3, lambda r, c: StatefulButton(label=board[r][c], callback=self.on_cell)):
    self.add_item(row)
```

---

## V2 Composites { #v2-composite-components }

Objects that live inside a `StatefulLayoutView` and keep their own state across clicks.
[Composites](../guide/components/composites.md) teaches them. Build one once in `__init__`, or anew on every render.

One made during a render (in `build_ui()`, `on_load()`, `on_state_changed()`, or a tab or step builder) takes the page
or open state of the one the view last showed under the same `key` in the same tab or step. Two kinds start as built
instead: a collapsible given `expanded=True` or `False`, and each one made after a build has set the state itself
(`expand()`, `collapse()`, `set_page()`).

### `PaginatedRegion(*, items=None, per_page=10, key="page")` { #paginatedregion }

Pages one part of a view's tree while the view owns the rest, with its own page index. The V2 counterpart of
`PaginationControls`. [Paging One Section](../guide/components/composites.md#paging-one-section) teaches it.

- `items`: the items to page, any iterable but a str (which would page one character at a time). Settable later
  as `.items`
- `per_page` (int): items per page, `1` for a carousel
- `key` (str): tells two regions in one view apart. The buttons' ids are `region_{key}_first`, `_prev`, `_goto`,
  `_indicator`, `_next`, and `_last`

Raises `TypeError` for `items` given as a str and a `per_page` that is not an int (a bool or a float included),
and `ValueError` for a `per_page` below 1 and a `key` that is empty or over 83 characters. A subclass whose label
is over 80 characters raises `ValueError` when it is defined, and one whose label or emoji is of the wrong type
raises `TypeError`.

Drive it from the view's `build_ui()` or `on_load()`:

- `items` reads the whole list and `page_items` the current page's slice
- `page` reads the zero-based page index and `page_count` the page count (at least 1)
- `host` reads the view `controls()` or `control_buttons()` captured, `None` before the first

Its buttons are set as a paginated view's are: subclass and set `{first,prev,indicator,next,last}_button_{label,emoji,style}`,
`indicator_button_format`, or `jump_threshold` (default 5: the page count at which first, last, and go-to-page
appear, `None` for never).

```python
def build_ui(self):
    self.clear_items()
    self.pager.items = self.tasks
    rows = [action_section(t.title, label="Open", callback=self.opener(t)) for t in self.pager.page_items]
    self.add_item(card("## Tasks", *rows, *self.pager.controls(self)))
```

A click moves the index and redraws the view: its `redraw()` override, else a tab, wizard, paginator, or form
view's own redraw, else its `build_ui()`, else `on_load()` again. The new slice renders before the edit.

#### `controls(view, *, compact=False)` { #controls-method }

Captures `view` and returns a list holding one nav `ActionRow`, or `[]` on a single page. `compact` works as on
`control_buttons()`, for a compact pager in a row of its own.

#### `control_buttons(view, *, compact=False)` { #control_buttons }

<a id="control_buttonsview-compactfalse-list"></a>

The same buttons as a bare list, `[]` on a single page, so a view short of components packs them into a row it
owns. `compact=True` returns three (previous, go-to-page, next), which fit beside Back and Exit in one five-button
row. The full set is up to five buttons and wants a row of its own.

```python
self.add_item(ActionRow(*self.pager.control_buttons(self, compact=True), self.make_back_button(), self.make_exit_button()))
```

#### `on_page_changed(page)` *(async, override)* { #on_page_changed }

<a id="async-on_page_changedpage-none"></a>

Runs after the index moves, before the refresh, to load what the page shows or to count views (read `self.host` for
the view). The default does nothing.

When it raises or the re-render does not land, the region goes back to the page still on screen and the hook runs
again with that page, so data loaded here matches it. A raise also gets a click the view's `on_error()` reply. It runs
too at the view's next `redraw()` when fewer `items` moved the region off its page.

#### `show_page(index, *, notify=True) -> RenderOutcome | None` *(async)* { #show_page }

<a id="await-show_pageindex-notifytrue"></a>

Jumps to a zero-based page, calls `on_page_changed`, and re-renders the view: a nav click made from code, for a search
hit or a "find me" button. `notify=False` skips the hook, for a jump the view makes on its own, such as a timer that
returns to the first page. When the edit does not land, the index goes back to the page on screen. Returns the view
render's [`RenderOutcome`](views.md#renderoutcome), or `CLOSED` with nothing moved once the view has closed.

The render goes through the view's own [`redraw()`](views.md#redraw): an override, or a tab, wizard, paginator, or form
view's. A plain view with no `build_ui()`, and a leaderboard, render by running `on_load()` again. The render waits for
a reload or a state render another task is running, unless the call was made inside that one.

Raises `RuntimeError`, with the page left where it was. Call `set_page()` instead:

- before `controls()` has given the region a view
- inside the `on_load()` of a view that renders by running `on_load()`

#### `set_page(index)` { #set_page }

<a id="set_pageindex-page-page_count"></a>

Moves the index to a zero-based page without re-rendering, for before the region is attached (restoring a page in
`restore_nav_state`). It never runs `on_page_changed()`. Called with the current page right after setting fewer `items`,
it stops the hook from loading a page your own code has loaded. It and `show_page()` raise `TypeError` for an index that is not an int (a bool included),
before anything moves.

### `Collapsible(*, label, reveal, summary=None, expanded_label=None, style=ButtonStyle.secondary, expanded_style=ButtonStyle.secondary, emoji=None, expanded_emoji=None, expanded=None, trigger_first=True, key="collapsible")` { #collapsible }

<a id="collapsible-label-reveal-summarynone-expanded_labelnone-stylesecondary-expanded_stylesecondary-emojinone-expanded_emojinone-expandedfalse-trigger_firsttrue-keycollapsible"></a>

A button that opens and closes a part of the view, keeping its own state. [Opening a Section](../guide/components/composites.md#opening-a-section)
teaches it.

- `label`, `style`, `emoji`: the button while closed
- `expanded_label`, `expanded_style`, `expanded_emoji`: the button while open. The label and emoji default to the
  closed ones
- `reveal`: a function taking no arguments that returns what shows while open: a component, text (shown as a
  `TextDisplay`), a list or other iterable of them, or `None` for nothing. Blank text, which Discord will not
  show, counts as nothing too. It runs on every render, so it reads
  data the view loaded in `on_load()`. Anything else, a dict included, raises `TypeError` when it renders
- `summary`: text, or a function taking no arguments that returns it, shown beside the button in an
  `action_section` (the button in a row of its own when left out, or while it returns nothing or blank text)
- `expanded` (bool or None): start open. `None`, or left out, states nothing: one made during a render takes the
  state of the one it replaces under its `key`. A bool is the view's value on every render, as
  `choice_row(selected=)` is. A wrapper that forwards its own `expanded` passes `None` through
- `trigger_first` (bool): the button above what it reveals, or below
- `key` (str): tells two in one view apart. The button's id is `{key}_trigger`

Raises `TypeError` for a `reveal` or `summary` that is async or requires arguments, and for an `expanded` that is
neither a bool nor `None`. Raises `ValueError` for:

- an empty `label`, or a `label` or `expanded_label` over 80 characters
- a `key` that is empty or over 92 characters
- a link or premium style

- `render(view)` captures `view` and returns the button, plus `reveal()`'s components while open
- `expand()` and `collapse()` set the state, and `expanded` reads it. The view decides when to close it again
- `host` reads the captured view, `None` before the first `render()`

A click flips the state, calls `on_toggle`, and re-runs the view's render, as `PaginatedRegion` does, waiting for a
reload or a state render the view is already running and rendering nothing when the view closed meanwhile. The
second click of a double-click is dropped rather than closing what the first opened.

```python
from cascadeui import Collapsible

self.picker = Collapsible(
    label="Edit Leagues",
    expanded_label="Done",
    reveal=lambda: choice_row(LEAGUES, selected=self.league, on_select=self.pick),
)

def build_ui(self):
    self.clear_items()
    self.add_item(card("### Leagues", *self.picker.render(self)))
```

#### `on_toggle(expanded)` *(async, override)* { #on_toggle }

<a id="async-on_toggleexpanded-none"></a>

Runs after the state flips, before the re-render, to load data on open or record the change (read `self.host` for
the view). The default does nothing. When it raises or the re-render does not land, the state flips back to match the
screen and the hook runs again with it. A raise also gets the click the view's `on_error()` reply.

---

## V1 Composites { #v1-composite-components }

Groups of buttons for a `StatefulView`, laid out in rows. They do not work in a V2 view.
[V1 Composites](../guide/components/extras.md#v1-composites) teaches them.

### `CompositeComponent` { #compositecomponent }

The base the three button groups below share (`ProgressBar` draws text and holds no components), and the one
to subclass for a custom group. `components` holds what it adds, in order.

- `add_component(component)` adds a component, or another composite, and returns the composite, so calls chain
- `add_to_view(view, row=None)` adds every component to `view` in order, a nested composite's in its place, on
  `row` when given, and returns `view`

A class that defines `create_discord_components()`, itself or through a mixin, raises `TypeError` when it is
defined, since `add_to_view()` collects the components itself and calls no such method.

### `ConfirmationButtons(on_confirm=None, on_cancel=None, confirm_label="Yes", cancel_label="No", confirm_style=ButtonStyle.success, cancel_style=ButtonStyle.danger, custom_id=None)` { #confirmationbuttons }

A confirm and a cancel button. Both callbacks take the interaction alone, and one that requires a second argument
raises `TypeError`. The prompt takes one answer: once one button's callback runs, a click on either sent before it
finishes is dropped, whoever sent it. A persistent view refuses generated ids, so pass `custom_id` there: the ids
are `{custom_id}_confirm` and `{custom_id}_cancel`, and a `custom_id` over 92 characters raises `ValueError`.

```python
from cascadeui import ConfirmationButtons

ConfirmationButtons(on_confirm=self.confirm, on_cancel=self.cancel).add_to_view(view)
```

### `PaginationControls(page_count, current_page=0, on_page_changed=None, custom_id=None)` { #paginationcontrols }

Previous, page, and next buttons. `on_page_changed` takes `(interaction, page)`, the new zero-based page, and one
that cannot take both raises `TypeError`. It draws the page, so when it raises, the controls go back to the page
they left before the error goes on. `on_page_change` is its old name, deprecated since 4.3.0: it warns, and
passing both raises `TypeError`.

`page_count` and `current_page` take any int, clamped into range, and anything else raises `TypeError`. The ids
are `{custom_id}_prev`, `{custom_id}_indicator`, and `{custom_id}_next`, and a `custom_id` over 90 characters
raises `ValueError`.

Controls a restart rebuilds start from `current_page` while the message still shows the page it was on, so the
first click on a restored panel moves from `current_page`. Repaint the panel in `on_restore()`, or keep the page
where `__init__` can read it after a restart (a saved slot, read with `read_slot`) and pass it as
`current_page`.

### `ToggleGroup(options, on_select=None, default=None, row=None, key="toggle")` { #togglegroup }

A row of buttons of which one is picked, highlighted. `options` is a list of str labels and `default` the one
picked first (the first option when left out), and `selected` reads the picked one.

`on_select` takes `(interaction, value)`, the option clicked, and one that cannot take both raises
`TypeError`. `row` puts the buttons on a V1 row. Each id is `{key}_{option}`, the option lowercased with
spaces as underscores.

On a CascadeUI view the click's one answer shows the new highlight with whatever
`on_select` draws, as for [`ToggleButton`](#togglebutton). On a plain discord.py view the click is acknowledged when
there is no `on_select`, and otherwise `on_select` answers it.

Raises `TypeError` for `options` given as a str (a button per character) or holding a non-str. Raises `ValueError`
for no options, a `default` that is not one of them, and an id over 100 characters.

```python
from cascadeui import ToggleGroup

ToggleGroup(options=["A", "B", "C"], on_select=self.pick, default="B").add_to_view(view)
```

### `ProgressBar(total=100, width=20, fill_char="█", empty_char="░")` { #progressbar }

A text bar for an embed. `render(current)` returns it as a str, `"████████░░░░░░░░░░░░ 40%"`, rounding as
`progress_bar()` does: halves up, and full only at `total`.

A `total` of 0 or less draws an empty bar at 0%.

Raises:

- `TypeError` for a `total` that is not a number, a `width` that is not an int, or a glyph that is not a str
- `TypeError` from `render()` for a `current` that is not a number
- `ValueError` for a NaN `total` or `current`, and for a `width` of 0 or less

---

## Wrappers { #wrappers }

Functions that wrap a button's callback with a behavior, and return the button.
[Adding a Behavior to a Button](../guide/components/extras.md#adding-a-behavior-to-a-button) teaches them. A click
the button itself refuses (its `owner_only`) reaches no wrapper. On a CascadeUI view, `with_loading_state` shows
its loading state and the restore as edits of the message and leaves the click's answer to the callback, and
`with_confirmation`'s prompt and `with_cooldown`'s notice go out through `respond()`, so reply from a wrapped
callback with `self.respond(interaction, ...)`.

### `with_loading_state(component, loading_label="Loading...", loading_emoji=None)` { #with_loading_state }

<a id="with_loading_statecomponent-loading_labelloading-loading_emojinone"></a>

Disables the button and shows `loading_label` and `loading_emoji` while the callback runs, then puts it back. A
`loading_label` over 80 characters raises `ValueError` when the wrapper is applied, since it shows only on a click.

### `with_confirmation(component, title="Confirm Action", message="Are you sure?", color=discord.Colour.yellow(), confirm_label="Yes", cancel_label="No", confirm_style=ButtonStyle.success, cancel_style=ButtonStyle.danger, confirmed_message="Confirmed.", cancelled_message="Cancelled.", on_cancel=None, timeout=60.0)` { #with_confirmation }

<a id="with_confirmationcomponent-titleconfirm-action-messageare-you-sure"></a>

Asks a yes-or-no question in an ephemeral embed before the callback runs. The prompt takes one answer: a click on
either button sent before the first answer landed is dropped. [Asking First](../guide/components/extras.md#asking-first)
teaches it.

Yes runs in the view's click turn, so on a view with `serialize_interactions` on it waits for a click still running
(acknowledged at once, answered when that click ends). Yes on a view that has closed runs nothing: the prompt shows
the view's `session_ended_message`, or, when its class overrides `on_session_ended()`, loses its buttons while the
override answers. On a view that moved to another screen, the session goes on there, and the prompt only loses
its buttons. When the page, tab, or step turned to one showing the same button, Yes runs nothing and the prompt shows
`cancelled_message`, unless the callback carries its entry or, outside a persistent view, the button has a `custom_id`
of its own.

An error in the callback, or in `on_cancel`, goes to the panel's [`on_error()`](views.md#on_error), so the person is
told after the prompt reads `confirmed_message`.

- `title`, `message`, `color`: the prompt's embed
- `confirm_label`, `cancel_label`, `confirm_style`, `cancel_style`: its buttons, styles checked as on
  `StatefulButton`
- `confirmed_message`, `cancelled_message`: the text that replaces the prompt after an answer
- `on_cancel`: runs on No, in the panel's click turn while the panel is open, and still on a closed panel
- `timeout` (float): seconds the prompt waits, or `None`

Raises `TypeError` for a `timeout` that is not a number, or an `on_cancel` that cannot be called with the No
click's interaction, and `ValueError` for a `timeout` that is NaN or negative, or for a `confirm_label` or
`cancel_label` over 80 characters (the prompt is sent on the click, so they are checked here).

### `with_cooldown(component, seconds=5, message=None, scope="user", key=None)` { #with_cooldown }

<a id="with_cooldowncomponent-seconds5-messagenone-scopeuser-keynone"></a>

Turns away a click inside `seconds` of the last accepted one, with an ephemeral notice: the spam guard for one
expensive button. `refresh_cooldown_ms` is a different tool, which paces a whole view's background re-renders.
[A Cooldown](../guide/components/extras.md#a-cooldown) teaches it.

- `seconds` (float): the wait. The notice shows the time left rounded up to a tenth of a second, so it never shows
  a wait shorter than the real one (2.41 seconds shows as 2.5)
- `message` (str): the notice, with `{remaining}` for the time left
- `scope` (str): whose clicks share a cooldown: `"user"`, `"guild"`, `"user_guild"`, or `"global"`, the four
  values `state_scope` and `instance_scope` take
- `key` (str): names the cooldown on the view. Left out, the `custom_id` when one was given, else the wrapped
  callback's qualified name, both stable across rebuilds. Pass one when neither names this button alone: several
  buttons wired to one callback, or callables made per item (closures, lambdas, partials), which share a qualified
  name

Raises `TypeError` for a `seconds` that is not a number (a bool included) and `ValueError` for one that is NaN or
negative, for an unknown `scope`, and for a `message` with a placeholder other than `{remaining}`, when the wrap is
applied. On a refused click, one warning per view class is logged when two or more
buttons share a defaulted key while calling different callbacks. A `key=` or `custom_id=` given stays silent.

The cooldowns live on the view, so wrapping a button the build makes fresh each render works, and they last as
long as the view: a fresh open, or a `pop()` that rebuilds the view, starts clean. Expired ones are dropped.

### Stacking Wrappers { #stacking-wrappers }

The wrapper applied last runs first. A cooldown is keyed on the button's own callback, never on another wrapper's, so
`with_loading_state`, `with_confirmation`, and `with_cooldown` on one button keep their state apart.

A `with_confirmation` checks a `with_cooldown` applied before it at the click and again at Yes, which starts it: a
click inside the cooldown gets the notice and no prompt, a No leaves the button free, and a Yes the cooldown turns
away changes the prompt to the notice. Applied after the confirmation, the cooldown runs first and starts at the
click. A `with_loading_state` applied after a cooldown shows no loading state for a click the cooldown turns away.
[Stacking Wrappers](../guide/components/extras.md#stacking-wrappers) teaches it.
