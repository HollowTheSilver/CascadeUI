# API: Testing

Stand-ins for driving a view, a modal, or the store in a test with no Discord connection, imported from
`cascadeui.testing`. Its fifteen names are public under the [stability policy](../stability.md#what-is-public).

## `stub_client()` { #stub_client }

Returns a new [`StubClient`](#stubclient). A pattern that draws a different tree with a client bound is measured
with one: pass it as `bot=` where the pattern takes one (the leaderboard and its persistent variant), or assign it
to any view's [`bot`](views.md#bot). [Counting What a Panel Holds](../guide/components/layout-rules.md#counting-what-a-panel-holds)
shows the count.

```python
from cascadeui import MAX_MESSAGE_COMPONENTS
from cascadeui.testing import stub_client

view = MyLeaderboard(user_id=1, guild_id=2, bot=stub_client())
await view.on_load()
view.validate()
assert view.total_components <= MAX_MESSAGE_COMPONENTS
```

## `StubClient` { #stubclient }

A `discord.Client`, built with the guilds intent alone, that opens no connection and needs no token. Its user cache is empty, as
a live bot's is for a member it has not seen, so the tree drawn with it is the one a live bot sends. A section-style
leaderboard row is four components with a client and one without, so a five-row page counts 24 with the stub and 9
with none.

The library calls through a view's client: it re-registers dynamic buttons when the view stops. A
`discord.Client` subclass whose `__init__` skips `super().__init__()` raises `AttributeError` naming `_connection`
there, and the stub takes those calls.

It sends nothing to Discord. `fetch_channel()` returns a channel from its cache, as Discord returns one the bot
can see, and raises `discord.NotFound` for any other. Every other request raises `RuntimeError` naming the route.
A plain client that never logged in fails inside discord.py instead, with an `AttributeError` that names nothing.

## `stub_interaction(user_id=1, guild_id=2, *, type=InteractionType.modal_submit, message=None, guild=None, permissions=None, client=None, app_permissions=None, channel_id=None)` { #stub_interaction }

Returns a new [`StubInteraction`](#stubinteraction): what [`Modal.submit()`](components.md#submit) takes, and an
interaction a view can be built with.

- `user_id` (int): the id of `interaction.user`, which owns a view built with it
- `guild_id` (int or None): `interaction.guild_id`. `None` stands in for a DM
- `type` (`discord.InteractionType`): what it stands in for. `application_command` is a slash command, whose defer
  posts a thinking message, and `component` a click on `message`
- `message`: the message the interaction came from, such as a view's message. `channel_id` is its channel's id
- `guild`: what code reads as `interaction.guild`. Its id must be `guild_id`, as on a real interaction
- `permissions` (`discord.Permissions`): what the person holds in the channel, `interaction.permissions`, which
  [`required_permissions`](views.md#shared-class-attributes) reads. Left out, none, as in a DM. With
  `administrator=True`, every permission, as Discord sends an administrator's
- `client` (`discord.Client`): the bot the interaction carries, `interaction.client`. Left out, `None`. Pass the
  bot a check reads, such as a `commands.Bot` built with `owner_id=` (or `owner_ids=`) for
  `interaction.client.is_owner()`
- `app_permissions` (`discord.Permissions`): what the bot holds, `interaction.app_permissions`. Left out, every
  permission, so a check on the bot's permissions passes until a test sets them

Raises `TypeError` when `type` is not a `discord.InteractionType`, `permissions` or `app_permissions` is not a
`discord.Permissions`, or `client` is not a `discord.Client`, and `ValueError` when `guild`'s id is not `guild_id`.

```python
from cascadeui import Modal, TextInput, min_length
from cascadeui.testing import stub_interaction

modal = Modal(title="Rename", inputs=[TextInput(label="Name", validators=[min_length(5)])])
interaction = stub_interaction()

assert await modal.submit(interaction, {"Name": "ab"}) is False
assert "at least 5 characters" in interaction.replies[0]
```

[Testing a Modal Offline](../guide/components/modals.md#testing-a-modal-offline) teaches it.

## `StubInteraction` { #stubinteraction }

An interaction that records what is said through it instead of sending it. Each call is checked against the
discord.py method it stands for, so a call discord.py refuses before sending raises here too:

- a misspelled keyword
- `embed` with `embeds`, or `file` with `files`
- more than ten embeds
- a second answer to the response slot (`discord.InteractionResponded`)

| Attribute | Value |
|---|---|
| `id` | A different number on each one, as a real interaction's |
| `user` | A `discord.User` with the `user_id` given, so a callback can mention or name the person: `user7`, `<@7>` |
| `guild_id`, `guild` | The ones given. `guild` is `None` when left out: there is no guild cache offline. A `click()` carries the one the view's own interaction has |
| `type` | The one given, by default `discord.InteractionType.modal_submit` |
| `message` | The one given, by default `None`, the shape of a modal opened from a slash command |
| `channel`, `channel_id` | The `channel_id` given, else the message's: a channel with an `id` and a `mention`, and its id. `None` without either. A view sent with one gives it to its clicks |
| `client` | The one given, by default `None`. Give the bot a check reads, such as `interaction.client.is_owner()` |
| `permissions` | The one given, by default none (`discord.Permissions.none()`), as in a DM. Every permission with `administrator=True` |
| `app_permissions` | The bot's own: the one given, by default every permission (`discord.Permissions.all()`), so a check on the bot's permissions passes until a test sets them |
| `command` | `None`, as on a real interaction that is not a slash command. Set it where code reads the command |
| `data` | `{}` |
| `custom_id`, `command_id` | Read from `data` as discord.py reads them: the component's id on a click or a modal submission, the command's id on a slash command, `None` otherwise |
| `created_at`, `expires_at` | When it was built, and fifteen minutes later. `is_expired()` reads `expires_at`, as on a real interaction |

[`click()`](#click) and [`pick()`](#pick) build the click on a view's message for you. Give an
`application_command` one as `interaction=` to a `commands.Context` to run a hybrid command as a slash command: the context's `send()` answers through it. A keyword given as discord.py's
`MISSING`, which that `send()` passes for each keyword it was not given, counts as left out, as discord.py counts it.

What it records:

| Attribute | What it holds |
|---|---|
| `replies` | The text of each message sent through `response.send_message()` or `followup.send()`, and `""` for one with no text (an embed alone) |
| `sends` | The keywords of each of those messages, with `content` as passed (`None` when absent), as in `interaction.sends[0]["files"]` |
| `edits` | The keywords of each edit, through `response.edit_message()`, `edit_original_response()`, or `followup.edit_message()` |
| `defers` | The keywords of each `response.defer()`, `thinking` always present |
| `modals` | Each modal sent through `response.send_modal()` |
| `deferred` | `True` once `response.defer()` answered it |
| `deleted` | `True` once `delete_original_response()` deleted the original response |
| `answered` | `True` once anything was sent, edited, deferred, or opened through it |

`replies` holds the response and the followups in one list. Which one carries a validator's refusal depends on
whether the acknowledgement timer answered first, so a test checks the text without predicting where it went.

`response.is_done()` and `response.type` track the response slot as discord.py does, and `response.defer()` and
`response.edit_message()` answer only the interaction types discord.py answers for them, leaving the slot open
otherwise.

Each reply posts a [`StubMessage`](#stubmessage) in the interaction's `channel_id` and `guild_id`. A reply through
`response.send_message()` is the original response from then on, so a view sent through the double gets that
message, and each later edit the view makes is recorded on it:

```python
interaction = stub_interaction()
message = await Scoreboard(interaction=interaction).send()

assert message is await interaction.original_response()
```

`followup.send(wait=True)` returns the message it posted, and `None` without `wait`, as discord.py does. With no
reply, the original response is `message`, the one a click came from. With neither, or once the original response is
deleted, `original_response()`, `edit_original_response()`, and `delete_original_response()` raise
`discord.NotFound` (code 10008), as Discord does for a response with no message.

A deferred reply (a command's `defer()`, a click's `defer(thinking=True)`) posts a "thinking" message, with
`flags.loading` set and the defer's visibility, which is the original response until something replaces it. A
followup sent while it stands takes its place, as on Discord: it is the original response from then on and keeps the
defer's visibility, whatever `ephemeral` it asked for. Once the thinking message is deleted (the library deletes its
own public one before a private reply), a followup posts as it asked.

## `stub_message(channel_id=None, guild_id=2, *, ephemeral=False)` { #stub_message }

Returns a new [`StubMessage`](#stubmessage), for a view built without a send: a test that starts with the view's data
loaded, or with a click to drive, gives the view one as its [`message`](views.md#shared-properties), and each edit is recorded
there.

- `channel_id`, `guild_id` (int or None): the ids of the message's `channel` and `guild`. A `guild_id` of `None`
  stands in for a DM
- `ephemeral` (bool): whether the message is private, read from its `flags`

```python
from cascadeui.testing import stub_message

view = Scoreboard(user_id=1, guild_id=2)
view.message = stub_message()
await view.reload()

assert view.message.edits
```

## `StubMessage` { #stubmessage }

A `discord.Message`, built with no connection, that records each edit instead of sending it.

| Attribute | Value |
|---|---|
| `id` | A different number on each one, as a real message's |
| `channel`, `guild` | A `discord.Object` with the id given, or `None` |
| `flags` | `discord.MessageFlags`: `ephemeral` as posted, and `components_v2` once a layout view is sent or edited in |
| `content`, `embeds`, `components` | What the message holds now. `components` are the ones discord.py builds from the view sent or edited in |
| `attachments` | Empty: it keeps no uploads |
| `edits` | The keywords of each edit, by whatever route it reached the message: its own `edit()`, or an interaction's `response.edit_message()`, `edit_original_response()`, or `followup.edit_message()` |
| `deleted` | `True` once `delete()` deleted it, or an interaction deleted it as its original response |
| `refused_edits` | The keywords of each edit refused because the message was deleted, by any of the routes `edits` lists. A test reads it to confirm a render tried to reach the deleted message |

An edit keeps what it leaves out, as on Discord: an edit with `view=` alone keeps the content and embeds. `edit()`
is checked against discord.py's, so a keyword discord.py refuses raises here too.

`fetch()` returns the message itself. Once the message is deleted, `edit()`, `delete()`, and `fetch()` raise
`discord.NotFound` (code 10008). Other `discord.Message` methods, such as `reply()`, need a connection and raise.

## `stub_context(user_id=1, guild_id=2, *, channel_id=None, bot=None)` { #stub_context }

Returns a new [`StubContext`](#stubcontext): a prefix command's context, for a view sent with `context=`. The view
takes its owner and guild from it, and its `send()` posts a `StubMessage` the view's later edits are recorded on.

```python
from cascadeui.testing import stub_context

view = Scoreboard(context=stub_context(user_id=7))
message = await view.send()

assert view.user_id == 7 and message is view.message
```

## `StubContext` { #stubcontext }

What the library reads off a `commands.Context`, recording what it sends:

| Attribute | Value |
|---|---|
| `author` | A `discord.User` with the `user_id` given |
| `guild`, `channel` | A `discord.Object` with the id given, or `None` |
| `bot` | The `bot` given, the client a view sent through it uses |
| `interaction` | `None`, as for a command typed with a prefix |
| `replies`, `sends` | What `send()` was given, as on [`StubInteraction`](#stubinteraction) |

`send()` is checked against `commands.Context.send`, and posts publicly whatever `ephemeral` asks, as discord.py posts
a prefix command's send. It is not a `commands.Context`, which needs a real message to build. A hybrid command run as
a slash command takes a real `commands.Context` given a [`stub_interaction()`](#stub_interaction) instead.

## `flush_notifications(store=None)` *(async)* { #flush_notifications }

Waits for the state notifications other views are running in the background. `dispatch()` runs the render of the
view that dispatched before it returns and every other subscriber on a task of its own, so a test that checks what
another view did waits for those first. [How an Action Reaches the Views](../guide/performance.md#how-the-dispatch-pipeline-handles-notifications)
explains the order.

- `store` (StateStore): the store whose notifications to wait for, by default the library's

```python
from cascadeui.testing import flush_notifications

await panel.dispatch("SCORE_ADDED", {"points": 3})
await flush_notifications()

assert scoreboard.total == 3
```

It waits for the notifications running when it is called. A notification that dispatches again starts tasks of its
own, which a second call waits for.

Raises `TypeError` when `store` is not a `StateStore`.

## `click(view, control, *, user_id=None, permissions=None, client=None, app_permissions=None, raise_errors=True)` *(async)* { #click }

Clicks a button on a sent view, the way a person's click arrives: through discord.py's dispatch
and everything the library adds between a click and the callback (the access checks, the double-click and
disabled-control drops, the one-at-a-time lock, the acknowledgement, and the answer the library sends when the callback
sends none). A test calling the callback itself skips all of that. Returns the [`StubInteraction`](#stubinteraction)
the click used, once the click and the store's notifications to other views have finished.

- `view`: a CascadeUI view with a message: sent through [`stub_interaction()`](#stub_interaction), or given one with
  [`stub_message()`](#stub_message)
- `control`: the button itself, its `custom_id`, or its label when no other button carries it. A builder's id is
  found as written (`button_row(custom_id="tools")` gives `tools_0`, `tools_1`, ...), although a view that is not
  persistent shows a generated one
- `user_id` (int): the person clicking, by default the view's owner. Another id drives a refusal
- `permissions` (`discord.Permissions`): what the person holds in the channel, for a view with
  `required_permissions`. Left out, none. With `administrator=True`, every permission, as Discord sends an
  administrator's
- `client`: the bot the click carries as `interaction.client`. Left out, the view's own: the client of the
  interaction or command it was sent with, else its [`bot`](views.md#bot), as a click carries the client that
  received it. A check that asks `interaction.client.is_owner()` needs a `commands.Bot` built with `owner_id=` (or
  `owner_ids=`), which answers with no network call
- `app_permissions` (`discord.Permissions`): what the bot holds, as [`stub_interaction()`](#stub_interaction)
  takes it. Left out, every permission
- `raise_errors` (bool): `False` returns the interaction when the click raised, for a test of the error reply

```python
from cascadeui.testing import click

interaction = await click(view, "Confirm")

assert view.confirmed
assert interaction.answered
```

A [dynamic button](components.md#dynamicpersistentbutton) is clicked through discord.py's own dispatch: it is built
from its `custom_id` against a copy of the message's components, as on Discord, so its `self.view` is that copy and
not the panel. A stopped view takes no click, as discord.py routes none to it, and the interaction comes back
unanswered. Timing is real: a callback that runs past `auto_defer_delay` meets the acknowledgement it meets on
Discord. To drive a double-click, start the first `click()` as a task with a callback that waits, then call
`click()` again.

An error the click caused is raised once everything has run: one its callback or the view's check raised (after
[`on_error()`](views.md#on_error) has answered it, as on Discord), or one raised by what it set off: a reducer, a
`store.on()` hook, a hook such as `on_page_changed()`, or a state render. On Discord the person sees the error
reply and the log holds the traceback, so a test that reads neither would pass with the callback unfinished. A
test of the reply itself passes `raise_errors=False` and reads the interaction. An error `on_error()` itself raises
is raised either way, since the reply never went.

When one render shows the changes of two overlapping clicks, both get its error. What runs after `click()` returns is not waited for: a render held behind a `reload()`, send, or
navigation the test is still running, or a task the callback started without awaiting it. Their errors go to the
log, never to another click.

A click Discord never sends is refused, so a test cannot pass on one:

- `ValueError`: no control matches (the message lists the view's ids and labels), two controls carry it, it is one
  control's `custom_id` and another button's label, or the control given is not on the view.
- `TypeError`: `view` is not a CascadeUI view, `control` is neither an item nor a str, the control is not a button
  or is a link or premium button (which sends the bot no click), `permissions=`, `app_permissions=`, or `client=`
  is not what [`stub_interaction()`](#stub_interaction) takes, or `raise_errors` is not a bool.
- `RuntimeError`: the view has no message, its message was deleted, the control is on the view but not on the
  message (added since the last render: `await view.refresh()` puts it there), or a dynamic button shows disabled
  there. A mock message, which records no components, is not checked, except for a dynamic button, which needs a
  sent view or a `stub_message()` a render has drawn on.

## `pick(view, control, values, *, user_id=None, permissions=None, client=None, app_permissions=None, raise_errors=True)` *(async)* { #pick }

Picks `values` from a select, as [`click()`](#click) clicks a button. `control` is the select itself or its
`custom_id`. For a string select, `values` are the strings Discord sends: each option's `value`, which for a
[`choice_row()`](components.md#choice_row) dropdown is the option's key or position, so the library maps each back
to the value the option was built with, as it does on Discord. `[]` is a pick cleared.

```python
from cascadeui.testing import pick

await pick(view, "size", ["large"])

assert view.size == "large"
```

For a user, role, channel, or mentionable select, `values` are the picked objects or their ids. discord.py builds
what the callback reads from the click's resolved data, as on Discord: a `Member` in a server and a `User` outside
one, a `Role`, an `AppCommandChannel` or `AppCommandThread`. Only the id and the name carry over, and a member
arrives with no roles. A mentionable select takes objects, since an id alone names no kind:
`discord.Object(id, type=discord.Role)` stands for a role.

```python
await pick(view, "log_channel", [log_channel.id])

assert view.log_channel_id == log_channel.id
```

A picked channel is also cached in the server the pick came from, as a bot with the `guilds` intent would hold
it: `values[0].resolve()` returns it, `fetch()` finds it whichever client the click carries, and
`permissions_for(interaction.guild.me)` answers with `app_permissions`. A picked thread comes with its parent
channel. So a check on the bot's permissions runs as written:

```python
import discord

from cascadeui.testing import pick


async def set_log_channel(self, interaction, values):
    channel = values[0].resolve() or await values[0].fetch()
    if not channel.permissions_for(interaction.guild.me).send_messages:
        await self.respond(interaction, "I can't post there.", ephemeral=True)
        return
    self.log_channel_id = channel.id

interaction = await pick(view, "log_channel", [1234], app_permissions=discord.Permissions.none())

assert "I can't post there." in interaction.replies
```

A value no option holds, and a count outside the select's `min_values` and `max_values`, are passed on, since a pick
sent from a screen drawn with other options or bounds carries them. A pick Discord never sends is refused:

- `TypeError`: `values` is a str, or neither a list nor a tuple, a string select's value is not a str, a typed select's value is
  neither an object nor an id or is of a kind the select does not offer, or the control is not a select.
- `ValueError`: `values` names one value twice, a channel is of a type the select's `channel_types` leaves out, or a
  role is picked outside a server.
- `RuntimeError`: the installed discord.py cannot read the picks this helper builds, so the callback would get raw
  ids instead of objects.

Otherwise it raises as `click()` does.

## `pushed(parent, view_or_class, *, rebuild=None, permissions=None, **kwargs)` *(async)* { #pushed }

Pushes `view_or_class` from the sent view `parent` and returns the view it shows. The push is the real one, made
from a click by `parent`'s owner on `parent`'s message, so the new view has the navigation stack, the session, and the
Back button production gives it, and its `on_load()` runs. `view_or_class` and `rebuild` are what
[`push()`](views.md#push) takes, `permissions` is what the person pushing holds, as [`click()`](#click) takes it, and
`kwargs` go to the new view's constructor. The click comes from `parent`'s server and client.

```python
from cascadeui.testing import pushed

detail = await pushed(hub, DetailView, item_id=7)

assert detail.item_id == 7
```

It returns once the push and the store's notifications to other views have finished. Raises what `push()` raises, and:

- `TypeError` when `parent` is not a CascadeUI view, or `permissions` is not a `discord.Permissions`
- `TypeError` when `permissions` is passed for a view whose constructor takes a keyword of that name. Build the view and
  push the instance
- `RuntimeError` when `parent` has no message, or the new view requires a permission the person lacks

A screen whose `on_load()` reads a database loads here too, since a push runs it and a screen without its data is
one Discord never shows. For a test of the screen's frame alone, such as its Back button, stand in for what
`on_load()` reads: patch the function it calls, or pass a stub through the constructor's keywords.

```python
from unittest.mock import AsyncMock


async def test_history_has_a_way_back(monkeypatch):
    monkeypatch.setattr(history, "load_matches", AsyncMock(return_value=[]))

    screen = await pushed(profile, HistoryView)

    assert screen.nav_depth == 1
```

## `visible_text(view)` { #visible_text }

Returns the text a person reads on a V2 screen or in a modal: every `TextDisplay`, cards and sections included, from
top to bottom with a newline between each. A modal's title, labels, and descriptions count as text. The words on
buttons, selects, and pictures are left out, since [`click()`](#click) finds a button by its label:

```python
from cascadeui.testing import click, visible_text

await click(view, "Save")

assert "Saved" in visible_text(view)
```

`view` is a view as it stands now, a modal, or one component, such as a card a helper of yours returns. Raises `TypeError` for
anything else. A V1 view is refused too: its text is in the embeds sent beside it.

## `cooldown_key(component)` { #cooldown_key }

Returns the name [`with_cooldown()`](components.md#with_cooldown) keeps `component`'s deadline under, or `None` when
the control is not wrapped. Controls that share a name share a deadline, so a test checks that a family meant to
share one does:

```python
from cascadeui.testing import cooldown_key

assert {cooldown_key(select) for select in selects} == {"drift"}
```

The name is the `key=` given, else the control's own `custom_id`, else its callback's qualified name. Raises
`TypeError` when `component` is not a `discord.ui.Item`.

## `build_as_restored(view_class, persistence_key, *, bot=None, user_id=None, guild_id=None, **kwargs)` *(async)* { #build_as_restored }

Builds a persistent panel the way a restart's [restore](../guide/persistence/panels.md#what-a-restart-does) builds it,
with no Discord connection. It runs the restore's own steps, in its order:

1. The class is built from the saved arguments (`kwargs`, with `theme`, `bot`, and `timeout`, which a saved row
   never holds, dropped).
2. It gets the owner and guild the row recorded.
3. A V2 panel nothing has drawn yet is drawn from its `build_ui()`, which can read `self.guild_id`.
4. Its custom_ids are checked, then `on_bind(bot)` runs.

A `build_ui()` that reads something only `on_bind()` supplies fails here as it fails at a restart.

- `view_class` (type): a persistent view class
- `persistence_key` (str): the key the panel was posted under
- `bot` (`discord.Client`): the bot `on_bind()` receives, `None` to skip it
- `user_id`, `guild_id` (int): the owner and guild the saved row recorded

```python
from cascadeui.testing import build_as_restored, stub_client

view = await build_as_restored(TicketPanel, "tickets", bot=stub_client())
view.validate()   # the tree a restarted panel routes clicks to
```

The panel is not registered and has no message. Set `view.message = stub_message()` to click or pick on it as people
do before its first redraw, while the message still shows what the last run drew: a pick of an option only that run
offered reaches the callback, as at a restart. `on_restore()`, which a restart runs once the bot is ready, is not run.
Call it to test a redraw.

Raises `TypeError` when `view_class` is not a persistent view class, and `ValueError` when a control's custom_id
would not survive a restart.
