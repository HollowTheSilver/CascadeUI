# Choice and Toggle Controls

These builders make the controls a settings panel is made of: a row of buttons, a set of options to pick
from, an on/off button, a button that steps through values, and a row of tabs. Each returns a standard
discord.py component, ready for [`add_item()`](../../api/views.md#add_item) or a card.

![Animation: Kael picks Hard on the Match Settings panel, and one request draws Hard picked. Kael clicks the red Casual toggle, and it turns itself into a green Ranked](../../assets/guide/components/choice-controls/match.svg)

This panel lets someone pick a difficulty and switch ranked play on and off:

```python
from discord.ui import ActionRow

from cascadeui import StatefulLayoutView, card, choice_row, toggle_button


class MatchSettings(StatefulLayoutView):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.difficulty = "Normal"
        self.ranked = False

    def build_ui(self):
        self.clear_items()
        self.add_item(card(
            "## Match Settings",
            choice_row(
                {"Easy": "Easy", "Normal": "Normal", "Hard": "Hard"},
                selected=self.difficulty,
                on_select=self.set_difficulty,
            ),
            ActionRow(toggle_button(
                active=self.ranked,
                on_toggle=self.set_ranked,
                labels=("Ranked", "Casual"),
            )),
        ))

    async def set_difficulty(self, interaction, value):  # (1)!
        self.difficulty = value
        await self.redraw()

    async def set_ranked(self, interaction, active):  # (2)!
        self.ranked = active
```

1. Receives the value of the option picked. The row shows what `selected` says, so the view stores the pick
   and redraws.
2. The toggle changes its own label and color. The view stores the state so the next redraw keeps it.

## A Row of Buttons { #a-row-of-buttons }

[`button_row()`](../../api/components.md#button_rowbuttons-stylesecondary-emojinone-custom_idnone-allow_double_clickfalse)
turns labels and callbacks into one row of buttons, in the order given:

```python
from cascadeui import button_row

self.add_item(button_row({
    "First": self._first,
    "Second": self._second,
    "Third": self._third,
}))
```

![A row of three grey buttons: First, Second, and Third](../../assets/guide/components/choice-controls/button_row.svg)

Every button takes the row's `style` (grey by default) and `emoji`. Each callback takes the interaction
alone, since these buttons send no value. One that needs a second argument raises `TypeError` when the row is
built. A row holds up to five buttons, Discord's limit, and more, or none, raises `ValueError`.

For buttons that differ, pass [`RowButton`](../../api/components.md#rowbutton) entries. Each sets its own
`emoji` and `style` (left unset, it takes the row's), `disabled`, and a `key` that keeps its id in a
[persistent panel](#ids-in-a-persistent-panel):

```python
from cascadeui import RowButton, button_row

self.add_item(button_row(
    [
        RowButton("Wins", self._wins, emoji="💰", key="wins"),
        RowButton("Near Miss", self._near, emoji="🎯", key="near_miss"),
        RowButton("Full Record", self._full, emoji="📋", key="full"),
    ],
    custom_id="feed",
))
```

![A row of three grey buttons, each with its own emoji: Wins, Near Miss, and Full Record](../../assets/guide/components/choice-controls/rowbutton.svg)

A `RowButton` with `None` as its label shows its emoji alone. A button with neither raises `ValueError`,
since Discord refuses one.

## Picking One Option { #picking-one-option }

[`choice_row()`](../../api/components.md#choice_rowoptions-on_select-selectednone-multifalse-min_values0-disabledfalse-allow_reselectfalse-button_threshold5-active_styleprimary-inactive_stylesecondary-placeholdernone-custom_idchoice)
draws a set of options that share one callback. The option matching `selected` is highlighted, and picking it again
does nothing:

```python
from cascadeui import choice_row

self.add_item(choice_row(
    {"Easy": Difficulty.EASY, "Normal": Difficulty.NORMAL, "Hard": Difficulty.HARD},
    selected=self.difficulty,
    on_select=self._set_difficulty,
))
```

`on_select` takes `(interaction, value)` and receives the picked option's value, whatever Python object it
is: the builder turns values into the strings Discord needs and back. A callback that takes only the
interaction raises `TypeError` when the row is built.

More than five options turn into a dropdown, up to 25 ([`MAX_SELECT_OPTIONS`](../../api/components.md#max_select_options), Discord's limit for a select).
More than 25 raise `ValueError` ([More Than 25 Options](#more-than-25-options) pages them):

![Three options drawn as buttons with Normal picked, and six options drawn as a dropdown showing Round 3](../../assets/guide/components/choice-controls/threshold.svg)

Pass [`Choice`](../../api/components.md#choice) entries when an option needs an emoji, a line of description
under it in the dropdown (buttons have no room for one), or a [key](#ids-in-a-persistent-panel):

```python
from cascadeui import Choice, choice_row

self.add_item(choice_row(
    [
        Choice("Goals", Event.GOAL, emoji="⚽", description="Match goals"),
        Choice("Cards", Event.CARD, emoji="🟨", description="Yellow and red cards"),
    ],
    selected=self.event,
    on_select=self._set_event,
    button_threshold=0,  # (1)!
))
```

1. Two options would draw as buttons, which show no description. `0` draws a dropdown whatever the count.

![The dropdown open: Goals with a football and the line Match goals, checked as the pick, and Cards with a yellow square and the line Yellow and red cards](../../assets/guide/components/choice-controls/dropdown.svg)

### The View Keeps the Selection { #the-view-keeps-the-selection }

`choice_row` shows what `selected` says and remembers nothing, so `on_select` stores the pick and draws the
view again, as `set_difficulty` does in the first example. Left undrawn, the buttons keep showing the old
pick, and a dropdown goes back to it as soon as the pick is answered.

To make a second pick of the active option do something, such as reopening its editor, pass `allow_reselect=True`.
That pick then calls `on_select` again, in either form.

## Picking Several { #picking-several }

With `multi=True`, any number of options can be active. `selected` is then a collection of values, each
option turns on or off when clicked, and `on_select` receives the whole new selection as a list. Values need
not be hashable, so a list or a dict works as an option's value.

`min_values` sets the fewest options that may stay picked. The dropdown hands it to Discord, and the buttons
grey out the active options while the selection is at that minimum, so the last one cannot be turned off. A
selection that starts below it can still grow to it:

```python
choice_row(
    {"Round 1": 1, "Round 2": 2, "Round 3": 3},
    selected=lambda: self.rounds,
    multi=True,
    min_values=1,
    on_select=self._set_rounds,
)
```

![Animation: with Rounds 1 and 2 picked, Kael turns Round 2 off, and on_select is handed [1] while Round 1 greys out as the last one picked. Kael turns Round 3 on, and on_select is handed [1, 3] while Round 1 can be clicked again](../../assets/guide/components/choice-controls/rounds.svg)

### More Than 25 Options { #more-than-25-options }

Page the options with a [`PaginatedRegion`](composites.md#paging-one-section). The dropdown reports the picks of the
page it shows, so take that page's options out of the selection and put the picks back in. The other pages' picks stay:

```python
from cascadeui import Choice, PaginatedRegion, StatefulLayoutView, card, choice_row


class InviteMembers(StatefulLayoutView):
    def __init__(self, *, members, **kwargs):
        super().__init__(**kwargs)
        self.picked = set()
        self.pager = PaginatedRegion(items=members, per_page=25)

    def build_ui(self):
        self.clear_items()
        self.add_item(card(
            "## Invite Members",
            f"{len(self.picked)} picked",
            choice_row(
                [Choice(member.display_name, member.id) for member in self.pager.page_items],  # (1)!
                selected=self.picked,
                multi=True,
                on_select=self.pick,
                button_threshold=0,  # (2)!
            ),
            *self.pager.controls(self),
        ))

    async def pick(self, interaction, values):
        self.picked -= {member.id for member in self.pager.page_items}
        self.picked |= set(values)
        await self.redraw()
```

1. `Choice` entries, since two members can share a name and a dict would keep only one of them.
2. A last page of five or fewer would draw as buttons. `0` keeps it a dropdown.

### Quick Clicks { #quick-clicks }

Toggles clicked in quick succession all count: a toggle that waited behind another reads the other options from the
newest render of the row. When the view redraws from the store, that render can be held back while another task runs
[`reload()`](../../api/views.md#reload). Pass `selected` as a function there, as above, and each toggle reads the
selection the view holds when it runs.

## An On/Off Button { #an-onoff-button }

[`toggle_button()`](../../api/components.md#toggle_button-active-on_toggle-labelsenabled-disabled-emojinone-custom_idnone)
shows a green Enabled button when `active` is true and a red Disabled one when it is false:

```python
from discord.ui import ActionRow

from cascadeui import toggle_button

self.add_item(ActionRow(toggle_button(active=self.notify, on_toggle=self._set_notify)))
```

![Two toggle buttons: a green Enabled, and a red Disabled under it](../../assets/guide/components/choice-controls/toggle_button.svg)

[`on_toggle`](../../api/components.md#on_toggle) takes `(interaction, active)` and receives the new state, and one that
takes only the interaction raises `TypeError` when the button is built. Each click flips the button's label and color,
and a click the callback leaves unanswered is answered with the panel (one the library acknowledged first is redrawn
with an edit), so the change shows without a [`refresh()`](../../api/views.md#refresh). Store the state and pass it as
`active` when the view redraws, or the redraw puts the old state back. `labels=("On", "Off")` changes the two words, and
`emoji=` adds an emoji.

For a line of text with the switch beside it, use
[`toggle_section()`](layout-builders.md#an-onoff-switch). For a button that holds its own state and turns
green with a check mark, use [`ToggleButton`](buttons-selects.md#toggle-buttons).

## A Button That Steps Through Values { #a-button-that-steps-through-values }

[`cycle_button()`](../../api/components.md#cycle_button-values-on_change-selected-labelsnone-stylesecondary-emojinone-start0-custom_idnone)
moves to the next value with each click, and back to the first after the last:

```python
from discord.ui import ActionRow

from cascadeui import StatefulLayoutView, card, cycle_button

RANGES = ["Daily", "Weekly", "Monthly"]


class ReportView(StatefulLayoutView):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.range = "Daily"

    def build_ui(self):
        self.clear_items()
        self.add_item(card(f"## Report\nShowing the {self.range.lower()} totals."))
        self.add_item(ActionRow(cycle_button(
            values=RANGES,
            selected=self.range,  # (1)!
            on_change=self.set_range,
        )))

    async def set_range(self, interaction, value):
        self.range = value
        await self.redraw()
```

1. The value the button shows when it is built. Left out, every redraw goes back to the first value.

![Animation: Kael clicks the Daily button and the report shows the weekly totals under a Weekly button, then the monthly totals, then the daily totals again](../../assets/guide/components/choice-controls/cycle.svg)

`on_change` takes `(interaction, value)` and receives the new value, and one that takes only the interaction
raises `TypeError` when the button is built. A `selected` that is not one of the values raises `ValueError`.
`labels=` sets the text shown for each value (`str(value)` by default), and `start=` takes a position in
place of `selected`. Like the toggle, the button changes its own label, and the change shows without a
`refresh()`.

## Tabs { #tabs }

[`tab_nav()`](../../api/components.md#tab_navtabs-activenone-active_styleprimary-inactive_stylesecondary-custom_idnone)
draws a row of tabs. The tab `active` names is highlighted in blurple and the rest are grey, and each
callback shows its tab's content:

```python
from cascadeui import tab_nav

self.add_item(tab_nav(
    {
        "Overview": self._show_overview,
        "Members": self._show_members,
        "Settings": self._show_settings,
    },
    active="Overview",
))
```

![Animation: a row of Overview, Members, and Settings tabs over the Overview card. Kael clicks Members and its callback draws the Members card under the row, then Settings does the same](../../assets/guide/components/choice-controls/tabs.svg)

`tab_nav` draws the row and nothing else: the content below it is the view's own. Left out, `active` is the
first tab. A click on the open tab runs its callback again, unless you pass `allow_reselect=False`.

To get the tab as a value, with one callback for the whole row, use [`choice_row()`](#picking-one-option).

Each callback takes the interaction alone. One that needs a second argument raises `TypeError` when the row
is built. A row holds up to five tabs. For more, or for tabs whose content loads when they are opened, use
the [tab pattern](../patterns/tabs.md).

Tabs also take `RowButton` entries, for an emoji, `disabled`, or a key. A tab's color follows `active`, so a
`RowButton` style raises `ValueError`. `active` names a tab by its key or its label, and raises `ValueError`
when it names none or more than one, so tabs that show an emoji alone are named by their keys:

```python
from cascadeui import RowButton, tab_nav

self.add_item(tab_nav(
    [
        RowButton(None, self._show_home, emoji="🏠", key="home"),
        RowButton(None, self._show_settings, emoji="⚙️", key="settings"),
    ],
    active="home",
))
```

## Ids in a Persistent Panel { #ids-in-a-persistent-panel }

In an ordinary view each button's id comes from what it does, so none of these builders needs one unless the control
does the same thing on every page (see [When the Page Turns](layout-rules.md#when-the-page-turns)). A
[persistent panel](../persistence/panels.md) keeps its ids across restarts, so give each control in it a
`custom_id`. The view refuses a button without one when it is sent. `choice_row` has `"choice"` as its own,
so a persistent view with two needs a different one for each.

For a row, the `custom_id` is a base: each button's id is `{custom_id}_{key}`, or `{custom_id}_{position}`
for one without a key. A position names whichever button sits there now. Remove the first button and the
second takes its id, so a click on a copy of the message drawn before the change is dropped, and the person clicks
again. Give each a key and its id stays with it, so that click still counts.

![The RowButton row's ids before and after Wins is removed. Without keys, Near Miss on the old copy sends feed_1, now Full Record's id. With keys, feed_near_miss still names Near Miss](../../assets/guide/components/choice-controls/ids.svg)

The same goes for `tab_nav` tabs and `choice_row` options. A dropdown option carries its key, or its
position, as its value:

```python
choice_row(
    [Choice(name, name, key=name.lower()) for name in self.maps],
    on_select=self._pick_map,
    custom_id="map",
)
```

A dropdown pick naming an option the control no longer has runs nothing and is answered with the panel as
it is now. Two entries that would share an id (a key used twice, or a key equal to another entry's
position), or a key too long for `{custom_id}_{key}` to fit Discord's 100 characters, raise `ValueError`.
`toggle_button` and `cycle_button` take a `custom_id` of their own.

??? note "Less common cases"
    **Dropdown or buttons.** `button_threshold=` sets how many options still show as buttons, from 0 to 5,
    and `0` always draws a dropdown. `placeholder=` sets the dropdown's text before a pick, and `active_style=`
    and `inactive_style=` the colors of the buttons.

    **Greyed out.** `choice_row(disabled=True)` greys out the whole control while still showing the
    selection, for a locked or closed setting. A `RowButton(disabled=True)` greys out one button or tab, and
    `toggle_button(disabled=True)` or `toggle_section(disabled=True)` an on/off button.

    **Double clicks.** When someone clicks a button again while their first click on it is still running,
    the second is dropped, as for every button (see [Double Clicks](../views/responding.md#double-clicks)).
    `button_row(allow_double_click=True)` runs every click on the row, and a
    `RowButton(allow_double_click=)` sets the rule for one button or tab. A toggle, a cycle button, and an
    option of a multi-select also drop anyone's click that arrives while the control's last click is still
    running.

    **Other selects.** For a dropdown with a `max_values` of its own, or a select of roles, channels, or
    users, use a select from [Buttons and Selects](buttons-selects.md#selects).

    **Refused when built.** Besides the cases above:

    - a `selected` list without `multi=True`, or a string as a multi-select's `selected`
    - a `min_values` above 1 without `multi=True`, or above the options' distinct values
    - a `button_threshold` outside 0 to 5
    - a `cycle_button` with no values, a `labels` list of the wrong length, or a `start` out of range

## Related

- [Buttons and Selects](buttons-selects.md): single buttons, selects, and `ToggleButton`.
- [Layout Builders](layout-builders.md): cards, sections, and `toggle_section()`.
- [Tabs](../patterns/tabs.md): a full tabbed view whose tabs load their own content.
- [Components reference](../../api/components.md#choice_rowoptions-on_select-selectednone-multifalse-min_values0-disabledfalse-allow_reselectfalse-button_threshold5-active_styleprimary-inactive_stylesecondary-placeholdernone-custom_idchoice): every parameter.
