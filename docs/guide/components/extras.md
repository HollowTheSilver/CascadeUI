# Wrappers, Emoji, and V1 Composites

Three smaller tools. A wrapper adds a behavior to a button you already have: a question before it acts, a
cooldown, or a loading state while it works. Every emoji argument in the library takes the same forms
discord.py's buttons take. And the V1 composites are prebuilt button groups for V1 views.

This button asks before it empties the inventory, and empties it at most once every 30 seconds:

```python
import discord
from discord.ui import ActionRow

from cascadeui import StatefulButton, StatefulLayoutView, card, with_confirmation, with_cooldown


class Inventory(StatefulLayoutView):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.items = ["Sword", "Shield", "Potion"]

    def build_ui(self):
        self.clear_items()
        clear = StatefulButton(label="Clear", style=discord.ButtonStyle.danger, callback=self.clear)
        with_cooldown(clear, seconds=30)  # (1)!
        with_confirmation(clear, message="Throw away every item?")
        self.add_item(card("## Inventory", ", ".join(self.items) or "Empty.", ActionRow(clear)))

    async def clear(self, interaction):
        self.items.clear()
        await self.redraw()
        await self.respond(interaction, "Inventory cleared.", ephemeral=True)
```

1. Added first, the cooldown sits inside the question. A click inside the 30 seconds is told how long to
   wait and gets no question, and the 30 seconds start at Yes, so a No leaves the button free.

![Animation: Kael uses /inventory and the Inventory card shows Sword, Shield, Potion over a red Clear button. Kael clicks Clear: with_confirmation answers with a private prompt, a Confirm Action embed reading Throw away every item? over Yes and No, and nothing is cleared yet. Kael clicks Yes: the prompt changes to Confirmed., clear() empties the list, one edit shows the card reading Empty., and a private reply says Inventory cleared. The 30-second cooldown started at Yes. Kael clicks Clear again: a private reply says the action is on cooldown, try again in 26.4 seconds, and no question is asked](../../assets/guide/components/extras/asking.svg)

## Adding a Behavior to a Button { #adding-a-behavior-to-a-button }

A wrapper takes a button, puts its own step in front of the button's callback, and returns the button. Wrap
a button where you build it. A view that rebuilds its buttons on every redraw wraps each new one, and a
wrapper applied twice to the same button acts once.

A click the button itself refuses (its [`owner_only`](../../api/views.md#shared-class-attributes), for one) gets only the refusal: no question, no
cooldown, no loading state.

### Asking First { #asking-first }

[`with_confirmation(button, ...)`](../../api/components.md#with_confirmation) answers a click with a private prompt, an embed titled `title` with
`message` under it, and Yes and No buttons. Yes changes the prompt to `confirmed_message` and runs the
button's callback with the Yes click. No changes it to `cancelled_message` and calls `on_cancel`, when
given, with the No click. The prompt takes one answer, and its buttons are disabled once `timeout` seconds
(60 by default) pass unanswered.

The panel can change while the prompt is open, and what Yes does depends on the panel then:

| The panel | Yes |
|---|---|
| Is still running another click | Waits for it, as a click on the panel would |
| Has closed | Runs nothing, and the prompt shows the panel's [`session_ended_message`](../../api/views.md#shared-class-attributes) |
| Moved to another screen with `push()` | Runs nothing, and the prompt loses its buttons |
| Turned to a page with the same button on it | Runs nothing, and the prompt shows `cancelled_message`. A callback that carries its entry still runs, on that entry |

Outside a persistent panel, giving the button a `custom_id` says it does the same on every page, so Yes then runs for
the page shown. Leave the `custom_id` out on a button such as Delete.

No changes the prompt at once, and its `on_cancel` waits its turn. On a closed panel `on_cancel` still runs, since its
cleanup may be owed.

The callback receives the Yes click, which has already been answered by the change to the prompt, so a [`self.respond()`](../../api/views.md#respond) in it replies as a followup, and a [`self.redraw()`](../../api/views.md#redraw) redraws the panel. An
error in it, or in `on_cancel`, goes to the panel's [`on_error()`](../../api/views.md#on_error), so the person is told
after the prompt reads "Confirmed."

`confirm_label`, `cancel_label`, `confirm_style`, `cancel_style`, and `color` change the prompt's look. A link
or premium style is refused, since those buttons send the bot no click.

### A Cooldown { #a-cooldown }

[`with_cooldown(button, seconds=5, message=None, scope="user", key=None)`](../../api/components.md#with_cooldown) lets a person use the button once
per `seconds`. A click inside the cooldown is answered privately with `message`, whose `{remaining}` is the
time left rounded up to a tenth of a second, so it never reads shorter than the real wait: 2.41 seconds
left reads `2.5`. Without `message` the answer is "This action is on cooldown. Try again in {remaining}
seconds."

`scope` says who shares a cooldown:

- `"user"`, the default: each person has their own
- `"guild"`: everyone in a server shares one
- `"user_guild"`: each person has one in each server
- `"global"`: everyone shares one

The cooldown is kept on the view, so a button rebuilt by the next redraw keeps it. A new copy of the view, including
one [`pop()`](../../api/views.md#pop) rebuilds, starts without one. Its name is the `key=` you give, else the
`custom_id` you gave the button, else your callback's name (other wrappers do not change it), and buttons with the
same name share one cooldown.

So when a loop builds several buttons around one callback, give each its own `custom_id=` or `key=`. If buttons with
different callbacks share a name you did not set, the first click the cooldown turns away logs a warning naming the
fix. A test reads the name with [`cooldown_key()`](../../api/testing.md#cooldown_key).

[`refresh_cooldown_ms`](../../api/views.md#shared-class-attributes) looks like a cooldown and is not one: it paces a view's redraws and lets the edit a
click asks for through. See
[Pacing a Panel vs. Guarding a Button](../performance.md#pacing-a-panel-vs-guarding-a-button).

### Showing That It Is Working { #showing-that-it-is-working }

[`with_loading_state(button, loading_label="Loading...", loading_emoji=None)`](../../api/components.md#with_loading_state) disables the button and shows
`loading_label` while the callback runs, then puts both back, whether the callback returns or raises. Use it
on a button whose work takes seconds.

On a CascadeUI view the loading state and the restore are two edits of the message, and the click's answer
is left to the callback, so `respond()` and [`open_modal()`](../../api/views.md#open_modal) work as they do without the wrapper. An edit the
callback makes while it runs still shows the loading label, and the restore follows it.

Only that button changes, so the others still look live. A click on one waits for the callback to finish, then runs on
the panel as it is by that time, or does nothing if its button is gone. With `serialize_interactions = False` it runs
at once.

![Animation: Kael uses /report and the Weekly Report card shows 1,204 orders this week over an Export button wrapped with with_loading_state(export, loading_label="Exporting..."). Kael clicks Export: the first edit shows Exporting..., disabled, before export() runs. export() does its work and respond() answers the click with a private reply, Exported 1,204 orders to orders.csv. When export() returns, a second edit puts Export back](../../assets/guide/components/extras/loading.svg)

### Stacking Wrappers { #stacking-wrappers }

The wrapper added last runs first. For a question and a cooldown the order decides one thing, when
the cooldown starts:

| Added first | The cooldown starts | A No |
|---|---|---|
| `with_cooldown()`, as in the opener | At a Yes | Leaves the button free |
| `with_confirmation()` | At the click | Spends the cooldown |

![Animation: two Inventory panels side by side, with_cooldown() added first on the left, as in the opener, and with_confirmation() added first on the right. Kael clicks Clear on each and both ask the same private question. Kael answers No on each: both prompts read Cancelled. and nothing is cleared. Kael clicks Clear again on each: the left asks again, since its cooldown waits for a Yes, while the right says the action is on cooldown, try again in 27.0 seconds, since its cooldown started at the first click](../../assets/guide/components/extras/order.svg)

Either way a click inside the cooldown is told how long to wait and gets no question. A question checks
a cooldown added before it at the click and again at Yes: a Yes on a second prompt left open, once the
first prompt's Yes started the cooldown, changes that prompt to the wait notice instead of
`confirmed_message`. A `with_loading_state()` added after a cooldown shows no loading state for a click
the cooldown turns away.

## Emoji { #emoji }

Every `emoji=` or `*_emoji=` argument and every `*_emoji` class attribute takes what discord.py's buttons
take (the [`EmojiInput`](../../api/components.md#emojiinput) type): a string, a `discord.Emoji`, or a `discord.PartialEmoji`. So does each option's
emoji:
[`Choice(emoji=)`](../../api/components.md#choice) in [`choice_row()`](../../api/components.md#choice_row) (the `{label: value}` form has no place for one), [`RowButton(emoji=)`](../../api/components.md#rowbutton) in
[`button_row()`](../../api/components.md#button_row) and [`tab_nav()`](../../api/components.md#tab_nav), the `"emoji"` key of a select option or a menu category, and a roles
panel's `format_button_emoji()`. A leaderboard's `podium_emojis` and a role category's `icon` are text.

| Form | Written as |
|---|---|
| A standard emoji | `"🔥"`, or `"\N{FIRE}"` in Python |
| A custom emoji | `"<:fire:1234567890123456789>"` |
| An animated custom emoji | `"<a:dance:1234567890123456789>"` |

- In an `emoji=` argument discord.py also reads `":fire:1234567890123456789"` and
  `"fire:1234567890123456789"` as the same custom emoji. In text (a card, an embed, a leaderboard's
  `podium_emojis`, a role category's `icon`) Discord draws a custom emoji written with or without its
  angle brackets.
- discord.py reads the id only when it has 13 to 20 digits (a real one has 17 to 19). With a shorter one,
  the whole string is sent as the emoji's name, and no emoji has a name like `<:fire:12345>`.
- Discord refuses a button or a select option (HTTP 400, "Invalid emoji") whose emoji is empty, a plain
  word such as `"fire"`, or a custom emoji with an id discord.py cannot read. The library refuses those
  three where they are written: the button, option, builder call, or class attribute raises `ValueError`
  naming the component. A raw discord.py button or option is refused before the send.
- A `discord.Emoji` from `bot.get_emoji()` works as it is, and `str(emoji)` gives the bracketed form for
  text.
- A button shows a standard emoji or a custom emoji the bot can use. A symbol that some fonts draw is not
  always an emoji: `"↻"` is a symbol, `"🔄"` an emoji. A symbol that is not an emoji, and a custom emoji
  whose id names no emoji, are left for Discord to refuse.

### Emoji the Bot Owns { #emoji-the-bot-owns }

A bot can use custom emoji from the servers it is in, and its application's own emoji everywhere. An emoji
uploaded to the application keeps working in every server and does not depend on the bot staying in another
one. Upload it once with discord.py, and keep its id:

```python
@bot.event
async def on_ready():
    with open("fire.png", "rb") as image:
        emoji = await bot.create_application_emoji(name="fire", image=image.read())
    print(emoji, emoji.id)
```

Then use the printed form in any emoji slot. `bot.fetch_application_emojis()` lists the application's emoji,
and `bot.fetch_application_emoji(emoji_id)` fetches one.

## V1 Composites { #v1-composites }

Three button groups and a progress bar for V1 views ([`StatefulView`](../../api/views.md#statefulview)), each with a V2 counterpart:

| V1 | What it is | On a V2 view |
|---|---|---|
| [`ConfirmationButtons(on_confirm, on_cancel)`](../../api/components.md#confirmationbuttons) | A Yes and a No button | [`confirm_section()`](layout-builders.md#asking-to-confirm) |
| [`PaginationControls(page_count, on_page_changed=...)`](../../api/components.md#paginationcontrols) | Previous, a page label, Next | [`PaginatedRegion`](composites.md#paging-one-section) |
| [`ToggleGroup(options, on_select=...)`](../../api/components.md#togglegroup) | One highlighted option of several | [`choice_row()`](choice-controls.md#picking-one-option) |
| [`ProgressBar(total=100, width=20)`](../../api/components.md#progressbar) | Text, not a component: `bar.render(40)` | [`progress_bar()`](layout-builders.md#progress-bars) |

![The four V1 groups, each under the call that made it. ConfirmationButtons is a green Yes and a red No. PaginationControls with five pages is Previous, disabled on the first page, a Page 1/5 label, and Next. ToggleGroup is Daily, Weekly, and Monthly with Weekly highlighted. ProgressBar(width=10).render(40) in an embed's description is four filled blocks, six empty, and 40%](../../assets/guide/components/extras/v1.svg)

[`add_to_view(view, row=None)`](../../api/components.md#compositecomponent) adds a group's buttons to the view, all on `row` when one is given:

```python
from cascadeui import ConfirmationButtons, StatefulView


class Delete(StatefulView):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        ConfirmationButtons(on_confirm=self.delete, on_cancel=self.keep).add_to_view(self, row=1)

    async def delete(self, interaction):
        await self.respond(interaction, "Deleted.")
        await self.exit()

    async def keep(self, interaction):
        await self.exit()
```

- **`ConfirmationButtons`** takes one answer: once one button's callback runs, a click on either sent
  before it finishes is dropped.
- **`PaginationControls`** calls `on_page_changed(interaction, page)`, page counting from 0, and the
  callback draws the page. When it raises, the controls go back to the page they left.
- **`ToggleGroup`** highlights the option clicked and calls `on_select(interaction, value)`. The click's one
  answer shows the new highlight with whatever `on_select` draws.
- **`ProgressBar.render(current)`** returns the bar and a percentage, such as `████░░░░░░ 40%`, for an embed
  field or a description, rounded as `progress_bar()` rounds it.

On a V2 view a send refuses their buttons, since a V2 button must sit in an action row. Use the
counterparts there.

??? note "Less common cases"
    **A wrapper on a plain discord.py view.** The loading state answers the click itself, so the callback
    finds the interaction answered: reply through `interaction.followup.send()`. A reply through
    `interaction.response` raises a `RuntimeError` naming that fix.

    **V1 composites on a panel that survives a restart.** `ConfirmationButtons` and `PaginationControls`
    take `custom_id=` as the base of their buttons' ids (`{custom_id}_confirm`, `{custom_id}_prev`, and so
    on), and `ToggleGroup` builds its ids from `key=` and each option. Rebuilt after a restart,
    `PaginationControls` starts from its `current_page` while the message shows the page it was on. Keep
    the page where `__init__` can read it, or redraw in [`on_restore()`](../../api/views.md#on_restore).

    **Building your own group.** [`CompositeComponent`](../../api/components.md#compositecomponent) is the base the three button groups share: [`add_component()`](../../api/components.md#compositecomponent) collects
    components and `add_to_view()` adds them. [`register_component(name, cls)`](../../api/utilities.md#register_component) and [`get_component(name)`](../../api/utilities.md#register_component)
    keep classes under a name.

    **Refused when built.** Each of these raises at the call that passed it:

    - `with_cooldown`: a `scope` outside the four, a `seconds` that is negative or not a number, or a
      `message` that is not text or that `{remaining}` cannot fill (another placeholder, or a format
      such as `{remaining:.0f}`).
    - `with_confirmation`: a negative `timeout` or one that is neither a number nor `None`, a style that
      is not a `discord.ButtonStyle` or is a link or premium style, or an `on_cancel` that cannot take
      `(interaction)`.
    - `ConfirmationButtons` and `PaginationControls`: a `custom_id` that is not text or leaves the
      suffixed ids past 100 characters, a callback that cannot take `(interaction)` or
      `(interaction, page)`, or a `page_count` or `current_page` that is not a whole number.
    - `ToggleGroup`: `options` that is empty or not a list of text, a `default` not among them, an id
      (`{key}_{option}`) past 100 characters, or an `on_select` that cannot take `(interaction, value)`.
    - `ProgressBar`: a `total` that is not a number, a `width` that is not a whole number above 0, or a
      `fill_char` or `empty_char` that is not text.

## Related

- [Buttons and Selects](buttons-selects.md): `owner_only` on a button, and the callbacks wrappers sit in
  front of.
- [Choice and Toggle Controls](choice-controls.md): the V2 controls for picking and toggling.
- [Pacing a Panel vs. Guarding a Button](../performance.md#pacing-a-panel-vs-guarding-a-button).
- [Wrappers and composites in the API reference](../../api/components.md): every parameter.
