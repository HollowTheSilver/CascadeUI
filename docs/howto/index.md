# How-to

Recipes for jobs that use more than one part of the library. Each runs as shown.

## Find a Task { #common-patterns }

| To | See |
|---|---|
| Keep what a wizard's steps collect when the person goes Back <a id="cross-step-state"></a> | [Wizard: Keeping Answers](../guide/patterns/wizard.md#keeping-answers) |
| Page through rows from a database, and fetch again when they change <a id="dynamic-page-content"></a> | [Paginated: From a Database](../guide/patterns/paginated.md#from_cursor-classmethod) |
| Load a panel's data, and load it again from a Refresh button | [Building and Sending: Loading Data](../guide/views/building.md#loading-data) |
| Ask for typed answers | [Modals and Inputs](../guide/components/modals.md), or a whole [Form](../guide/patterns/form.md) |
| Let only some people click | [Who Can Click](../guide/views/access.md) |
| Keep one panel per person | [How Many Can Exist](../guide/views/instances.md) |
| Move between screens on one message | [Navigation](../guide/views/navigation.md) |
| Give each server its own settings | [Scoped State](../guide/state/scoped.md) |
| Keep a panel working after the bot restarts | [Panels That Survive Restarts](../guide/persistence/panels.md) |
| Let members pick their own roles | [Dynamic Persistent Buttons](../guide/persistence/dynamic-buttons.md): a button for each role |
| Test a view without Discord | [Test a View Without Discord](#test-a-view-without-discord), below |
| Let people pick an emoji, or type their own | [Build an Emoji Picker](#recipe-an-emoji-input), below |

## Test a View Without Discord { #test-a-view-without-discord }

A view is a Python object, so a test can build one, call its callback, and read what the panel would show, with
no bot and no connection. [`cascadeui.testing`](../api/testing.md) supplies the stand-ins. This test runs
[Your First Panel](../learn/first-panel.md)'s counter under pytest with pytest-asyncio:

```python
import discord
import pytest

from cascadeui.testing import stub_interaction

from mybot.counter import CounterView  # (1)!


@pytest.mark.asyncio
async def test_a_click_counts():
    view = CounterView(user_id=1, guild_id=2)  # (2)!
    await view.increment(stub_interaction())  # (3)!

    texts = [c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay)]
    assert texts == ["Count: **1**"]
    view.validate()  # (4)!
    assert view.total_components == 4
```

1. Your First Panel's `CounterView`, wherever your bot keeps it.
2. [`user_id`](../api/views.md#shared-constructor-parameters) and [`guild_id`](../api/views.md#shared-properties) stand for the person and the server a command would give the view.
3. Calls the callback as a click would. The view has no message yet, so its [`redraw()`](../api/views.md#redraw) sends nothing.
4. [`validate()`](../api/views.md#validate) comes with every view. It raises if Discord would refuse the panel, with
   the checks [`send()`](../api/views.md#send) runs first.

Calling the callback directly skips what the library does between a click and the callback: who may click, the
dropped double-click, and the answer to Discord. [`click()`](../api/testing.md#click) and
[`pick()`](../api/testing.md#pick) send a click on a sent view through all of it, by the control's `custom_id`, and
raise the error a click causes, so a broken callback fails the test. [`pushed()`](../api/testing.md#pushed) reaches
a screen through the real `push()`. Three more stand-ins cover the rest:

- A modal's validators run through [`modal.submit()`](../api/components.md#submit) with a
  [`stub_interaction()`](../api/testing.md#stub_interaction), which records the reply
  ([Testing a Modal Offline](../guide/components/modals.md#testing-a-modal-offline)).
- A leaderboard draws avatars only with a client: pass [`stub_client()`](../api/testing.md#stub_client) as `bot=`.
- When the callback dispatches an action other views listen for, `await`
  [`flush_notifications()`](../api/testing.md#flush_notifications) before checking them.

## Build an Emoji Picker { #recipe-an-emoji-input }

Discord has no emoji picker for a bot's panel, but the parts make one: a [`choice_row()`](../api/components.md#choice_row)
of the emoji you offer, and a Custom option that opens a modal whose input takes any emoji through the
[`emoji()`](../guide/validation.md#built-in-validators) validator.

![Animation: the icon panel shows Trophy picked. Kael picks Crown, and pick_icon() stores it and redraws, so one request draws Crown picked. Kael clicks Custom, and open_modal() shows the Custom Icon modal as the click's answer. Kael types the fire emoji and submits. emoji() passes it, submitted() stores it, and one request redraws the panel with Fire picked.](../assets/howto/emoji.svg)

```python
import discord

from cascadeui import Choice, Modal, StatefulLayoutView, TextInput, card, choice_row, emoji


class IconView(StatefulLayoutView):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.icon = "\N{TROPHY}"
        self.build_ui()

    def build_ui(self):
        self.clear_items()
        self.add_item(card(f"Your icon: {self.icon}"))
        self.add_item(
            choice_row(
                [
                    Choice("Trophy", "\N{TROPHY}", emoji="\N{TROPHY}"),
                    Choice("Crown", "\N{CROWN}", emoji="\N{CROWN}"),
                    Choice("Fire", "\N{FIRE}", emoji="\N{FIRE}"),
                    Choice("Custom", "custom", emoji="\N{PENCIL}"),  # (1)!
                ],
                selected=self.icon,
                on_select=self.pick_icon,
            )
        )

    async def pick_icon(self, interaction: discord.Interaction, value):
        if value == "custom":
            await self.open_modal(interaction, self.custom_modal())  # (2)!
            return
        self.icon = value
        await self.redraw()

    def custom_modal(self):
        field = TextInput(label="Emoji", validators=[emoji()])  # (3)!

        async def submitted(interaction: discord.Interaction, values):
            self.icon = field.value
            await self.redraw()  # (4)!

        return Modal(title="Custom Icon", inputs=[field], callback=submitted)
```

1. Its value is no emoji, so `pick_icon()` can tell it from the others.
2. [`open_modal()`](../api/views.md#open_modal) comes with every view: it shows the modal as the click's answer, so
   nothing else is sent.
3. `emoji()` takes one emoji or a custom server emoji, and refuses anything else before `submitted()` runs: the
   person is told "Enter a single emoji or a custom server emoji."
4. Answers the submission and redraws the panel in one request.

The emoji you offer are yours to choose. A `choice_row()` draws up to five options as buttons and more as a
dropdown. [`is_emoji()`](../api/utilities.md#is_emoji) is the check `emoji()` runs, for a value that comes
from somewhere else.

## Related

- [Reference: Testing](../api/testing.md)
- [Modals and Inputs](../guide/components/modals.md)
- [Choice and Toggle Controls](../guide/components/choice-controls.md)
- [Example Cogs](../examples.md)
