# Dynamic Persistent Buttons

A dynamic button keeps what it needs in its own `custom_id`. When someone clicks it, the library builds a new button
from that id and runs its [`on_click`](../../api/components.md#on_click), so the click works after a restart with no saved row and no panel to restore.
It suits a button that differs from its siblings only by an id: a Close Ticket button on each ticket, a button for each
role.

![Diagram: after a restart, Mira clicks Close Ticket on a ticket posted before it. The click carries the id ticket:close:4521. discord.py matches the whole id against CloseTicket's template, and the template's group channel_id reads 4521 as a number. from_custom_id builds CloseTicket(channel_id=4521), and its on_click answers: Closing ticket 4521.](../../assets/guide/persistence/dynamic-buttons/click.svg)

## A Button That Carries Its Data { #pattern-3-click-routing-via-dynamicpersistentbutton }

```python
import discord

from cascadeui import DynamicPersistentButton


class CloseTicket(
    DynamicPersistentButton,
    template=r"ticket:close:(?P<channel_id>[0-9]+)",  # (1)!
):
    def __init__(self, *, channel_id: int):  # (2)!
        super().__init__(
            discord.ui.Button(
                label="Close Ticket",
                style=discord.ButtonStyle.danger,
                custom_id=f"ticket:close:{channel_id}",
            )
        )
        self.channel_id = channel_id

    async def on_click(self, interaction):
        await self.respond(interaction, f"Closing ticket {self.channel_id}.", ephemeral=True)
```

1. The template is a regular expression that must match the whole `custom_id`. Each named group in it becomes a
   keyword argument to `__init__`.
2. `channel_id` comes in as an `int`. A group is read as a number when `__init__` annotates its parameter `int` or
   `Optional[int]`, and always when it is named `user_id`, `guild_id`, `channel_id`, `role_id`, or `message_id`. The
   rest come in as `str`.

Add it to a view like any other button, inside an `ActionRow` on a V2 view. A click needs only the class, not the
view: the button answers for as long as its message shows it enabled, and a view that closes or times out shows it
disabled.

## What a Click Does { #what-a-click-does }

1. discord.py tries the click's `custom_id` against the template of every dynamic button class the bot knows.
2. For each class whose template matches the whole id, [`from_custom_id`](../../api/components.md#from_custom_id) builds a new button from the named groups.
3. `on_click` runs on that button. If it has not answered after [`auto_defer_delay`](../../api/components.md#dynamicpersistentbutton) (a class attribute, 2.5 seconds
   by default), the library acknowledges the click.

Answer through [`self.respond()`](../../api/components.md#dynamic-respond) and [`self.open_modal()`](../../api/components.md#dynamic-open_modal), which still work once the click is acknowledged. A bare
`interaction.response.send_message()` or `edit_message()` raises `InteractionResponded` then. The button `on_click` runs on is not the
one you added, and `self.view` is a copy of the message's components rather than your panel: to reach the panel,
look it up with [`get_store().get_active_view(persistence_key=...)`](../../api/store.md#get_active_view).

To change the message the button is on, call [`self.edit_message()`](../../api/components.md#dynamic-edit_message). It edits that message however
the click was answered, even after the button has replied:

```python
    # With `from cascadeui import card` at the top of the file
    async def on_click(self, interaction):
        await archive(self.channel_id)  # may take longer than 2.5 seconds
        closed = discord.ui.LayoutView()
        closed.add_item(card("## Ticket Closed"))
        await self.edit_message(interaction, view=closed)
```

![Timeline: Kael clicks Close Ticket, and on_click() takes 3 seconds. The library acknowledges the click at 2.5 seconds, before Discord's 3-second limit. self.edit_message() then changes the message to Ticket Closed, where interaction.response.edit_message() raises InteractionResponded.](../../assets/guide/persistence/dynamic-buttons/slow-click.svg)

If a live panel owns that message, change what the panel shows instead and redraw it: its next redraw replaces
the edit.

A person's second click, while their first is still running and has shown them nothing, is dropped. Set
`allow_double_click = True` on the class to run every click. A click also restarts the timeout of a live view on
the same message.

## After a Restart { #after-a-restart }

A class is registered when it is defined, and the bot learns it at one of these points:

| The class is | Its buttons answer once |
|---|---|
| Imported before [`setup_middleware()`](../../api/store.md#setup_middleware) | `setup_middleware(PersistenceMiddleware(..., bot=bot))` runs, before the bot connects |
| In a cog loaded later | `await get_store().persistence_manager.reattach()` runs |
| Used with no persistence set up | `bot.add_dynamic_items(CloseTicket)` runs in `setup_hook` |

A start without `bot=` logs a WARNING naming the classes whose buttons will not answer.

## Template Rules { #template-rules }

| Rule | Otherwise |
|---|---|
| The template matches the whole `custom_id` | The build raises `ValueError` |
| No other class's template matches the id (the roles panel's buttons use `roles:`) | The build raises `ValueError` naming both classes |
| Every named group is a keyword `__init__` takes, and every keyword it needs is a group | `TypeError` when the class is defined, unless it overrides `from_custom_id()` |
| A group named after an id (`user_id`, `role_id`, ...) matches digits only | A click with letters there fails, and discord.py logs the `ValueError` |
| Any other group annotated `int` matches digits only | Letters are passed as text, with one WARNING |
| The `custom_id` is at most 100 characters | [`send()`](../../api/views.md#send) raises `ValueError` |
| Every subclass names its own `template=` | `TypeError` when the class is defined |

A button `from_custom_id()` builds for a click stands for one already posted, so its id is not checked again. A click
that fails before a button is built, such as letters in an id group or a raise in `from_custom_id()`, shows "didn't
respond in time" to the person who clicked.

## Building From the Id Yourself { #dynamicpersistentbutton-timer-cannot-cover-from_custom_id }

The default `from_custom_id` calls the class with the named groups, as numbers or text. Override it when `__init__`
takes something else, such as an enum member:

```python
from enum import Enum


class Priority(Enum):
    LOW = "low"
    HIGH = "high"


class SetPriority(
    DynamicPersistentButton,
    template=r"ticket:(?P<ticket>[0-9]+):(?P<priority>low|high)",
):
    def __init__(self, *, ticket: int, priority: Priority):
        super().__init__(
            discord.ui.Button(label=priority.name.title(), custom_id=f"ticket:{ticket}:{priority.value}")
        )
        self.ticket, self.priority = ticket, priority

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(ticket=int(match["ticket"]), priority=Priority(match["priority"]))

    async def on_click(self, interaction):
        await save_priority(self.ticket, self.priority)
        await self.respond(interaction, f"Ticket {self.ticket} is {self.priority.value} priority.", ephemeral=True)
```

`item` is the button discord.py found on the message, and `match` is the template's match. `from_custom_id` runs
before the library starts timing the click, so a slow lookup there counts against Discord's three seconds with
nothing to acknowledge the click. Do slow work in `on_click`.

## Turning Something On or Off { #turning-something-on-or-off }

Put what the button does in its id, rather than flipping what is stored:

```python
class PauseButton(
    DynamicPersistentButton, template=r"desk:(?P<action>pause|open):(?P<guild_id>[0-9]+)"
):
    def __init__(self, *, action: str, guild_id: int):
        label = "Pause Desk" if action == "pause" else "Reopen Desk"
        super().__init__(discord.ui.Button(label=label, custom_id=f"desk:{action}:{guild_id}"))
        self.action, self.guild_id = action, guild_id

    async def on_click(self, interaction):
        await save_paused(self.guild_id, self.action == "pause")
```

Two moderators who both see Pause Desk and both click it then pause it twice, which changes nothing. With a flip,
the second click would open the desk again. The panel draws whichever button fits, as the help desk in
[v2_persistence.py](../../examples.md#v2_persistencepy) does.

## Who Can Click { #who-can-click }

A panel's access rules do not reach a dynamic button on it: with `owner_only = True` on the panel, anyone who can see
the button can click it. To keep it for staff, set the permissions a click must hold. The button answers anyone else
with its [`missing_permissions_message`](../../api/components.md#dynamicpersistentbutton), by default "You need the
**Manage Channels** permission to use this.", here replaced with words of its own:

```python
    required_permissions = discord.Permissions(manage_channels=True)
    missing_permissions_message = "Only staff can close tickets."
```

`required_permissions` is read on each click from what Discord resolved for that person, as on
[views](../views/access.md#requiring-permissions). For a rule of your own, return `False` from
[`interaction_check`](../../api/components.md#dynamic-interaction_check), which runs before the permissions are
read, as a view checks its owner first. A click it refuses gets `unauthorized_message`,
"You cannot interact with this." by default, as on views. Either message set to `None` acknowledges the click with
no reply, and a check that replies itself gets no second one.

When the check or `on_click()` raises, the person gets the private "Something went wrong" reply a panel's click
gets, and the log has the traceback. `error_message` sets its text, and
[`on_error(interaction, error)`](../../api/components.md#dynamic-on_error) replaces it.

A modal the button opens through its `open_modal()` is checked the same way when it is submitted, so a modal
left open does not outlive a permission the person lost.

For a reply that depends on who clicked, override
[`on_missing_permissions(interaction, missing)`](../../api/components.md#dynamic-on_missing_permissions) for a click
without the permissions, or [`on_unauthorized(interaction)`](../../api/components.md#dynamic-on_unauthorized) for one
your own `interaction_check` refuses; each is the button's form of the view hook of that name, and its default sends
the matching message:

```python
    async def on_missing_permissions(self, interaction, missing):
        await self.respond(
            interaction, f"Only staff can close ticket {self.channel_id}.", ephemeral=True
        )
```

`missing` holds only the permissions the person lacks. An override that sends nothing leaves the click
acknowledged, and one that raises gets the person the "Something went wrong" reply.

## View or Button { #pattern-2-vs-pattern-3-which-to-reach-for }

| The click needs | Use |
|---|---|
| Only what fits in its `custom_id` | A dynamic button |
| The panel's state, or to redraw the panel | A control on a [persistent panel](panels.md) |
| The panel's access rules | A control on a persistent panel |

The two combine: the help desk in [v2_persistence.py](../../examples.md#v2_persistencepy) is a persistent panel
whose topic buttons are dynamic, one class answering every topic.
