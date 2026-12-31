# Layout Builders

Builders are functions that return prebuilt pieces of a V2 panel: a card, a line of text with a button
beside it, a status alert, a progress bar. Each returns a standard discord.py component, so it goes anywhere
[`add_item()`](../../api/views.md#add_item) takes one, and the builders refuse shapes Discord would reject while you build them, not when
the panel is sent.

![Kael clicks the green Enabled button, and toggle_notify() is handed False and redraws, so one request draws the red Disabled. Kael clicks Reset, and reset() sets notify back to True, so one request draws Enabled again](../../assets/guide/components/layout-builders/settings.svg)

This settings panel is built from five of them:

```python
from cascadeui import StatefulLayoutView, action_section, card, divider, key_value, toggle_section


class SettingsView(StatefulLayoutView):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.notify = True

    def build_ui(self):
        self.clear_items()
        self.add_item(card(
            "## Settings",  # (1)!
            key_value({"Region": "EU West", "Tier": "Gold"}),
            divider(),
            toggle_section("Notifications", active=self.notify, on_toggle=self.toggle_notify),
            action_section("Put every setting back.", label="Reset", callback=self.reset),
        ))

    async def toggle_notify(self, interaction, active):  # (2)!
        self.notify = active
        await self.redraw()

    async def reset(self, interaction):
        self.notify = True
        await self.redraw()
```

1. A string becomes a text block, and `##` makes it a heading.
2. Receives the state the click asks for, so it assigns it.

![The settings panel with each builder named beside what it made: the string "## Settings" is the heading, key_value() the bold Region and Tier lines, divider() the thin line, toggle_section() Notifications with its Enabled button, and action_section() Put every setting back. with its Reset button. card() is the box around them, with its stripe](../../assets/guide/components/layout-builders/anatomy.svg)

## Cards { #cards }

[`card()`](../../api/components.md#cardchildren-colornone-spoilerfalse) wraps its children in a Container,
the box with a colored stripe that holds most V2 panels. A string child becomes a text block, so headings
and body text go in as plain strings:

```python
import discord

from cascadeui import card

self.add_item(card(
    "## Card",
    "A container with an accent stripe.",
    color=discord.Color.blurple(),
))
```

![A card with the heading Card and the line A container with an accent stripe., with a blurple stripe down its left edge](../../assets/guide/components/layout-builders/card.svg)

Leave `color` out and the card takes the view's [theme](../theming.md) accent when the panel is drawn, so a
theme change shows on the next redraw. `spoiler=True` hides the whole card behind a spoiler.

A card cannot hold another card. Discord refuses a Container inside a Container, so `card()` raises
`ValueError` when a child is one. [`alert()`](../../api/components.md#alert) and [`stats_card()`](../../api/components.md#stats_card) return cards too: add them beside the card,
not inside it.

## Labeled Values { #labeled-values }

[`key_value()`](../../api/components.md#key_valuedata) turns labels and values into one text block, with a
bold label on each line:

```python
from cascadeui import card, key_value

self.add_item(card("## Key Value", key_value({"Region": "EU West", "Tier": "Gold", "Rank": 14})))
```

![A card headed Key Value over three lines with bold labels: Region: EU West, Tier: Gold, Rank: 14](../../assets/guide/components/layout-builders/key_value.svg)

It takes a dict or a list of `(label, value)` pairs. Given pairs, a label can appear more than once and
each pair keeps its own line. Values are shown through `str()`.

[`stats_card()`](../../api/components.md#stats_cardtitle-stats-colornone-footernone-spoilerfalse) puts the
same block in a card under a heading:

```python
from cascadeui import stats_card

self.add_item(stats_card("Season Stats", {"Wins": 24, "Losses": 7, "Streak": "5W"}))
```

![A card headed Season Stats with a thin line under the heading, then Wins: 24, Losses: 7, and Streak: 5W](../../assets/guide/components/layout-builders/stats_card.svg)

The title becomes a `##` heading unless it already starts with `#`, with a thin line beneath it, and
`footer=` adds a line of small text at the bottom. An empty title leaves out the heading and the line, so a
computed title that comes back blank still gives a working card. Like `card()`, it takes the theme's accent
when `color` is left out.

## Text With a Control Beside It { #text-with-a-control-beside-it }

A Section is a line of text with one thing beside it, called its accessory: a button, a link, or a small
image. Four builders make one, each ready to go inside a card.

### A Button { #a-button }

[`action_section()`](../../api/components.md#action_sectiontext-label-callback-emojinone-stylesecondary-custom_idnone-disabledfalse-allow_double_clickfalse)
puts a button beside the text:

```python
from cascadeui import action_section, card

self.add_item(card(
    "## Action Section",
    action_section("Text on the left, a button on the right.", label="Open", callback=self.open),
))
```

![A card headed Action Section: the line Text on the left, a button on the right. beside an Open button](../../assets/guide/components/layout-builders/action_section.svg)

The callback takes the interaction alone, since this button sends no value. One that needs a second
argument raises `TypeError` when the section is built. `style=` and `emoji=` dress the button, and
`disabled=True` greys it out.

### An On/Off Switch { #an-onoff-switch }

[`toggle_section()`](../../api/components.md#toggle_section)
draws a green Enabled button when `active` is true and a red Disabled one when it is false:

```python
from cascadeui import card, toggle_section

self.add_item(card(
    "## Toggle Section",
    toggle_section("Notifications", active=self.notify, on_toggle=self.toggle_notify),
))
```

![Two cards headed Toggle Section: Notifications beside a green Enabled button, and Notifications beside a red Disabled button](../../assets/guide/components/layout-builders/toggle_section.svg)

The callback takes `(interaction)` or `(interaction, active)`. The second form receives the state the
click asks for, the opposite of what was drawn, so the callback assigns it as it is, as `toggle_notify`
does in the first example. A callback that can take neither raises `TypeError` when the section is built.

The section shows what `active` says, so the callback redraws the view for the switch to change.
`labels=("On", "Off")` changes the two words, `emoji=` adds an emoji, and `disabled=True` greys it out.

### A Link { #a-link }

[`link_section()`](../../api/components.md#link_sectiontext-label-url-emojinone-disabledfalse) puts a link
button beside the text. Discord opens the address itself, so no callback runs and the bot hears nothing:

```python
from cascadeui import card, link_section

self.add_item(card(
    "## Link Section",
    link_section(
        "A section whose accessory is a link button.",
        label="Docs",
        url="https://hollowthesilver.github.io/CascadeUI/",
    ),
))
```

![A card headed Link Section: the line A section whose accessory is a link button. beside a Docs button carrying the external-link mark](../../assets/guide/components/layout-builders/link_section.svg)

### A Thumbnail { #a-thumbnail }

[`image_section()`](../../api/components.md#image_sectiontext-more_text-url-descriptionnone-spoilerfalse)
puts a small image beside up to three lines of text:

```python
from cascadeui import card, image_section

self.add_item(card(image_section(f"**{member.display_name}**", "Admin", url=member.display_avatar)))
```

![A card with Kael in bold over Admin, and Kael's avatar beside them](../../assets/guide/components/layout-builders/image_section.svg)

`url` takes a web address, an uploaded file, or anything with a `.url` such as a member's avatar (see
[`MediaInput`](../../api/components.md#mediainput)), and [Files and Media](files.md) covers uploads. Empty lines
are skipped, so an optional second line can be left blank. `description=` sets the image's alt text, up to
1024 characters, and `spoiler=True` blurs it. Left out, both come from a `discord.File` passed as `url`.

With `url=None` the lines show alone, so a server with no icon needs no `if`: `image_section(f"## {guild.name}",
url=guild.icon)`.

### Both an Image and a Button { #both-an-image-and-a-button }

A Section has one accessory, so a line of text cannot show both a thumbnail and its own button. Two layouts
come close:

- **Keep the thumbnail.** Use `image_section` for each row, number the rows in their text, and put one
  [`choice_row`](choice-controls.md#picking-one-option) under the list with
  options labeled to match. It turns into a dropdown on its own past its `button_threshold`, where it costs two
  components however many options it holds. The rows cost at least three each, so about a dozen fit in a message. Pass `allow_reselect=True` when picking a row does something rather than
  marking it as the choice, or a second pick of the same row does nothing.
- **Keep the button.** Use `action_section` for each row and show the images full width with [`gallery()`](../../api/components.md#gallery)
  above or below. The images no longer read as belonging to their rows, which is usually why the first
  layout wins.

![Keep the thumbnail: three image_section rows, each a numbered name and role beside an avatar, with buttons 1, 2 and 3 under them. Keep the button: the three avatars in a gallery above three rows, each a name and role beside an Open button](../../assets/guide/components/layout-builders/keep.svg)

A row of `image_section` with its own `ActionRow` of buttons also works, but costs at least five components: the
section, its text, its image, the row, and a button, plus one for each more line of text or button. Discord's
40-component budget then holds five to seven rows inside a card.

## Asking to Confirm { #asking-to-confirm }

[`confirm_section()`](../../api/components.md#confirm_sectiontext-on_confirm-on_cancel-confirm_labelconfirm-cancel_labelcancel-confirm_emoji-cancel_emoji-confirm_stylebuttonstylesuccess-cancel_stylebuttonstyledanger-custom_idnone)
returns a prompt and a row of two buttons as a list, so `*` spreads them into a card:

```python
from cascadeui import card, confirm_section

self.add_item(card(
    "## Confirm Section",
    *confirm_section(
        "Delete this panel?",
        on_confirm=self._do_delete,
        on_cancel=self._do_cancel,
    ),
))
```

![Kael clicks Confirm, and _do_delete() starts while the library acknowledges the click. Kael clicks Cancel while it runs: the prompt takes one answer, so the click is dropped and _do_cancel() never runs. _do_delete() finishes, and one edit replaces the prompt with Panel deleted.](../../assets/guide/components/layout-builders/confirm.svg)

Each callback takes the interaction alone, and one that needs a second argument raises `TypeError` when the
prompt is built. The prompt takes one answer: once one button's callback runs, a click on either button sent
before it finishes is dropped, whoever sent it.

By default Confirm is green with a check and Cancel grey with a cross, which suits a prompt that adds
something. In a prompt that destroys something, like this one, make Confirm red, so the button that deletes is
not the green one. A red button drops the check:

```python
confirm_section(
    "Delete this panel?",
    on_confirm=self._do_delete,
    on_cancel=self._do_cancel,
    confirm_style=discord.ButtonStyle.danger,
)
```

`confirm_label`, `cancel_label`, `confirm_emoji`, and `cancel_emoji` change the rest, on a red button too.

## Status Messages { #status-messages }

[`alert()`](../../api/components.md#alertmessage-levelinfo) returns a card with an emoji and a colored stripe
for its level:

```python
from cascadeui import alert

self.add_item(alert("Settings saved.", level="success"))
```

![Four alerts, one card each: Settings saved. with a check and a green stripe, Your session ends in 2 minutes. with a warning sign and a gold stripe, Could not save the settings. with a cross and a red stripe, and Changes show on the next redraw. with an information sign and a blurple stripe](../../assets/guide/components/layout-builders/alert.svg)

| Level | Emoji | Stripe |
|---|---|---|
| `"success"` | ✅ | green |
| `"warning"` | ⚠️ | gold |
| `"error"` | ❌ | red |
| `"info"` (the default) | ℹ️ | blurple |

Any other level raises `ValueError`. An alert is a card, so it goes beside other cards, not inside one.

## Progress Bars { #progress-bars }

[`progress_bar()`](../../api/components.md#progress_barvalue-max_value-width20-filled-empty-show_percenttrue)
draws a text bar with the percentage after it:

```python
from cascadeui import card, progress_bar

self.add_item(card("## Progress Bar", progress_bar(7, 10)))  # [██████████████░░░░░░] 70%
```

![A card headed Progress Bar with the same bar at 30, 70, and 100 percent](../../assets/guide/components/layout-builders/progress_bar.svg)

A value past either end is held to it, so 12 out of 10 draws a full bar. The cells and the percentage round
to the nearest whole, halves up, so 5 out of 8 reads 63%. A bar shows full and 100% only once the value
reaches the end, so 199 out of 200 reads 99%. `width=` sets the number of cells
(20 by default), `filled=` and `empty=` change the two characters, and `show_percent=False` drops the
percentage.

To put a bar inside a line of text, use
[`render_progress()`](../../api/components.md#render_progressvalue-max_value-width20-filled-empty-show_percenttrue),
which returns the same bar as a string:

```python
from cascadeui import render_progress

def format_secondary(self, rank, user_id, stats):
    bar = render_progress(stats["wins"], stats["games"] or 1, width=6)
    return f"{stats['mmr']} MMR  {bar}"
```

`progress_bar()` is built from it, so a bar inside a line and a bar on its own look the same.

## Spacing { #spacing }

[`divider()`](../../api/components.md#dividerlargenone) draws a thin line between blocks, and
[`gap()`](../../api/components.md#gaplargenone) leaves the same space with no line:

![A card with three lines: Above the divider, then a thin line, Between, then an empty space, Below the gap](../../assets/guide/components/layout-builders/divider_gap.svg)

`large=True` gives either one more room. Left unset, both follow the theme's `separator_spacing`.

## Images and Files { #images-and-files }

[`gallery()`](../../api/components.md#gallerymedia-descriptionsnone-spoilersnone) shows up to 10 images
in a grid:

```python
from cascadeui import card, gallery

self.add_item(card(
    "## Gallery",
    gallery(
        "https://example.com/cover.png",
        "https://example.com/map.png",
        "https://example.com/team.png",
        descriptions=["Cover art", None, None],
    ),
))
```

![A card headed Gallery over three images: a large one on the left, and two smaller ones stacked on the right](../../assets/guide/components/layout-builders/gallery.svg)

Each image takes the same references as a thumbnail. `descriptions=` and `spoilers=` take one entry per
image, `None` or `False` for the ones without. A `discord.File` whose entry is `None` gives its own.

[`file_attachment()`](../../api/components.md#file_attachmenturl-spoilerfalse) shows a file people can
download, inside the panel:

```python
from cascadeui import card, file_attachment

self.add_item(card(
    "## Quarterly Report",
    file_attachment("attachment://q1_2026.pdf"),  # (1)!
    "Released April 15.",
))
```

1. Names a file sent with the panel, as [Files and Media](files.md) shows.

![A card headed Quarterly Report holding the file q1_2026.pdf, 248.05 KB, beside its page icon, over the line Released April 15.](../../assets/guide/components/layout-builders/file.svg)

Discord shows a file here only when it was uploaded with the message, so `file_attachment()` takes an
`attachment://` name or the `discord.File` itself, and raises `ValueError` for a web address. Use `gallery()`
for images to look at, and `file_attachment()` for files to download.

??? note "Less common cases"
    **A builder's `id=`.** Every builder that returns one component takes `id=`, Discord's number for a component within its message
    (1 to 2147483647, unrelated to `custom_id`). Discord numbers any component left without one.

    **Persistent panels.** Inside a persistent view, give `action_section`, `toggle_section`, and
    `confirm_section` a `custom_id=`. The view refuses a button without one when it is sent, since after a
    restart nothing could route its clicks. See [Panels That Survive Restarts](../persistence/panels.md).

    **Double clicks.** When someone clicks one of these buttons again while their first click on it is
    still running, the second is dropped, as for every button (see
    [Double Clicks](../views/responding.md#double-clicks)). `action_section(allow_double_click=True)` runs
    every click. A toggle or confirm button has no such setting, and also drops anyone's click that arrives
    while its last click is still running.

    **Refused when built.** Each of these raises where the builder is called:

    - empty text, or an empty media reference
    - more than three lines in an `image_section`
    - more than 10 gallery images, or a `descriptions=` or `spoilers=` of the wrong length
    - an `id=` out of range

## Related

- [Choice and Toggle Controls](choice-controls.md): rows of buttons, choices, toggles, and tabs.
- [Files and Media](files.md): sending the files an `attachment://` name points at.
- [Layout Rules and Limits](layout-rules.md): what goes where in a V2 panel, and the 40-component budget.
- [Components reference](../../api/components.md#mediainput): every builder's parameters.
