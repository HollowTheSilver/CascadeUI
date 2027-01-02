# API: Views

Every view class takes the arguments, methods, hooks, and attributes on this page. A panel built from
components subclasses `StatefulLayoutView`, one built from an embed and rows of buttons `StatefulView`, and each
has a form that survives a restart. [Views](../guide/views/index.md) teaches them.

| Class | What it is |
|---|---|
| [`StatefulLayoutView`](#statefullayoutview) | A panel built from components (Discord's Components V2) |
| [`StatefulView`](#statefulview) | A panel built from an embed and rows of buttons |
| [`PersistentLayoutView`](#persistentlayoutview), [`PersistentView`](#persistentview) | Their forms that come back after a restart |
| [`DisplayLayoutView`](#displaylayoutview) | A one-off card, sent without a subclass |

The [patterns](patterns.md) are views too, so everything here applies to them.

---

## Constructing a View { #shared-constructor-parameters }

```python
StatefulLayoutView(*, context=None, interaction=None, timeout=180.0, theme=None,
                   persistence_key=None, parent=None, user_id=None, guild_id=None)
```

- `context` (`commands.Context`): the command the view answers. The view takes its owner from the author, its
  guild, and the interaction behind a slash or hybrid command. A channel passed here gives the view its guild
  and no owner
- `interaction` (`discord.Interaction`): the interaction the view answers, from a slash command or a click, in
  place of `context`
- `timeout` (float): seconds without a click or a landed edit before the view times out, or `None` for never. See
  [`timeout`](#timeout)
- `theme` (`Theme`): the view's theme, in place of its class's `theme`
- `persistence_key` (str): the name a persistent view is saved under. See
  [`PersistentLayoutView`](#persistentlayoutview)
- `parent` (view): the view to attach this one to once its send succeeds. See [`attach_child()`](#attach_child)
- `user_id`, `guild_id`: the owner and guild, when they are not the ones `context` or `interaction` gives. Each
  takes an `int` or an object with an `int` `.id`, such as a `Member` or a `Guild`

Raises `TypeError` for:

- a `theme` that is not a `Theme`
- a `persistence_key` that is not a str
- a `parent` that is not a CascadeUI view
- a `user_id` or `guild_id` that is not an id
- a `timeout` that is not a number (a bool included)

Raises `ValueError` for an empty `persistence_key` and a `timeout` that is NaN or negative.
[Building and Sending](../guide/views/building.md) shows a view from start to finish.

!!! warning "Keywords the library reserves"
    `context`, `interaction`, `state_store`, `session_id`, `user_id`, `guild_id`, and `parent` belong to the
    library. Any value passed under one of them is read for what it names: a database id passed as
    `user_id` becomes an owner no one can click as. Application data goes under names the library does not reserve.

    Naming an owner who is not the person running the command is supported: widen `allowed_users` to whoever
    should click. The library warns at the send when a `user_id` is not a Discord id
    ([`is_snowflake()`](utilities.md#is_snowflake)) and keeps out the person who built the view.

A subclass's `__init__` passes its keywords on with `super().__init__(**kwargs)`. One that returns without
reaching the library's, itself or through a mixin, raises `TypeError` when the view is built, naming the
`__init__` that ended the chain. A `typing.Protocol` the class also lists goes after the view base
(`class Panel(StatefulLayoutView, Renders)`): listed before it, a `super().__init__()` that reaches the
Protocol's `__init__` ends there and raises the same way, and a method the Protocol declares takes the place of
a library method of the same name.

---

## Sending { #shared-methods }

#### `send(*, file=None, files=None, allowed_mentions=None, ephemeral=False)` *(async)* { #send }

Posts the view and registers it with the store, its session, and its instance limit. Await it.
[Sending a View](../guide/views/building.md#sending) explains it.

- `file`, `files` (`discord.File`): files to upload with the message, for the `attachment://` references in the
  view. [`get_files()`](#get_files) supplies the ones a call leaves out
- `allowed_mentions` (`discord.AllowedMentions`): this message's mention rules, in place of the
  [`allowed_mentions`](#allowed_mentions) attribute
- `ephemeral` (bool): show the panel only to the person who ran the command. A send through a prefix command
  posts it publicly. See [Ephemeral Views](../guide/views/ephemeral.md)

A `StatefulView` also takes `content`, `embed`, and `embeds`: see [its `send()`](#sendcontentnone-embednone-embedsnone-filenone-filesnone-allowed_mentionsnone-ephemeralfalse).

Returns the posted `discord.Message`, or `None` when no live view came of it:

- `on_pre_send()` returned `False`
- the instance limit refused the view
- an `auto_register_participants` claim failed
- the view was closed or stopped while it was being sent

The store keeps nothing for a `None` send, and a view already live on a message stays there.
[When Nothing Is Sent](../guide/views/building.md#when-nothing-is-sent) lists the cases.

Raises `RuntimeError` for a send on a view:

- that has closed, one whose earlier send failed or was refused included
- whose timeout is running
- that handed its panel on through `push()`, `pop()`, or a restart
- that is already being sent
- that was built with neither `interaction=` nor `context=`

It raises the same for a private send no interaction reaches any more: past the command's 15 minutes, with no
click on the panel answered or being answered (see
[The 15-Minute Limit](../guide/views/ephemeral.md#ephemeral-editability-expires-after-15-minutes)).

A send made while a push or pop on the view is in flight waits for it. Once the message is posted, a failure in
the bookkeeping after it is logged and the message is still returned.

A view already live on a message moves: once the new message is posted, the old one closes as `exit()` would,
frozen or deleted by `exit_policy`, and stops answering clicks. Sent from a select pick's callback, the new view
first answers the pick with the picked panel as it stands, so the pick does not stay in its dropdown, and is
then posted as a followup. `interaction.original_response()` then reads the picked panel, so keep the message
`send()` returns.

#### `on_pre_send(interaction)` *(async, override)* { #on_pre_send }

<a id="await-on_pre_sendinteraction-override"></a>

Runs first in the send (after a persistent view's [`on_bind()`](#on_bind)), before `on_load()` and before anything
is posted or registered. Return `False` to stop
the send with nothing left behind. The interaction is still unanswered, so the override can explain with
`respond()`.

`interaction` is the command's interaction, or `None` for a prefix command or a channel send. The default
returns `True`.

```python
async def on_pre_send(self, interaction):
    if not await self.repo.user_has_access(self.user_id):
        await self.respond(interaction, "You don't have access.", ephemeral=True)
        return False
    return True
```

#### `seed_initial_state(state)` *(async, override)* { #seed_initial_state }

<a id="await-seed_initial_statestate-override"></a>

Runs once in the send, after the view is registered and its participants are claimed, and before its first
notification, so the view's first render already shows what it seeds. `state` is the store's live state. Dispatches made here join the send's
batch, and a [saved slot](../guide/persistence/saving-data.md#slot-policies) changed in place on `state` is
saved once the hook returns, as a dispatch's change is.

A send refused by an instance limit or a busy participant never reaches it. When Discord refuses the message, `send()`
raises and what the hook wrote stays, since [`on_closed()`](#on_closed) does not run for a panel that was never posted.

A tree built here is the one the placement check reads, and a persistent panel's `custom_id` check reads it
too. The default does nothing. [Application
Slots](../guide/state/subscribers-slots.md#application-slots) shows it.

```python
async def seed_initial_state(self, state):
    if "leaderboard" not in state["application"]:
        await self.dispatch("LEADERBOARD_SEED", {"entries": []})
```

#### `validate()` { #validate }

Raises `ValueError` when the view's tree is one Discord would refuse, running the checks the library runs at
every send, `refresh()`, and push or pop edit:

- unique `custom_id`s that fit their length, and unique component `id`s
- select option values that do not repeat, and select bounds that can be met
- buttons that show a label or an emoji
- the placement walk and the text of the whole message, on a V2 view
- an explicit `custom_id` on every control, on a persistent view

It adds no check of its own, and lets a test reach them offline. Bind a client before calling it on a pattern
whose tree depends on one, such as a leaderboard with avatars, or the tree measured is not the one that ships:
pass [`stub_client()`](testing.md#stub_client) as `bot=`, or assign it to [`bot`](#bot).
[Counting What a Panel Holds](../guide/components/layout-rules.md#counting-what-a-panel-holds) shows it.

```python
from cascadeui import MAX_MESSAGE_COMPONENTS
from cascadeui.testing import stub_client

view = MyLeaderboard(user_id=1, guild_id=2, bot=stub_client())
await view.on_load()          # composes the tree
view.validate()               # raises if Discord would refuse it
assert view.total_components <= MAX_MESSAGE_COMPONENTS
```

#### `validate_view(view)` { #validate_view }

Runs the same checks on any view, one from plain discord.py included: a `discord.ui.LayoutView`, a `discord.ui.View`, or
a modal. Those get no check of their own, so Discord's refusal is the first sign that one is too long. Exported from the
package root, and it needs no connection, so a test can hold a card at its fullest to Discord's limits:

```python
from cascadeui import validate_view

def test_the_fullest_summary_fits():
    validate_view(summary_card(entries=longest_entries()))
```

Raises `ValueError` for the first thing Discord would refuse, and `TypeError` for anything but a built view. A library view
is checked by its own `validate()`. It does not check that a file the view names is sent along.

#### `total_components` *(V2)* { #total_components }

How many components the view holds, counted as Discord counts: every Container, Section, ActionRow, button,
select, and text node, a Section's accessory included, never the view itself. `add_item()` refuses the node that
would pass `MAX_MESSAGE_COMPONENTS`, so the count never exceeds it.

#### `count_components(item) -> int` { #count_components }

Counts `item` and everything under it as `total_components` counts, so a budget check can ask what a subtree
adds before adding it. Raises `TypeError` for a view, whose count is `total_components`. Exported from the
package root.

```python
from cascadeui import MAX_MESSAGE_COMPONENTS, count_components

if view.total_components + count_components(card) > MAX_MESSAGE_COMPONENTS:
    card = trimmed_card()
view.add_item(card)
```

#### `count_characters(item) -> int` { #count_characters }

Sums the `TextDisplay` text in `item` and everything under it, as `content_length()` counts a view, so a
button label or a placeholder counts toward neither. Exported from the package root. Passing a view raises
`TypeError`: read `view.content_length()` for that.

```python
from cascadeui import MAX_MESSAGE_CHARACTERS, count_characters

if view.content_length() + count_characters(card) > MAX_MESSAGE_CHARACTERS:
    card = shorter_card()
```

---

## Drawing and Redrawing { #drawing-and-redrawing }

#### `refresh(**kwargs) -> RenderOutcome` *(async)* { #refresh }

Edits the view's message to show the view as it stands, and returns a [`RenderOutcome`](#renderoutcome). It does
not rebuild the tree: [`redraw()`](#redraw) runs `build_ui()` and then this, and is what a callback that changed
the view's data calls. [Redrawing](../guide/views/building.md#redrawing) explains it.

- `kwargs`: `content`, `embed`, `embeds`, `attachments`, and `allowed_mentions`. `refresh()` picks between the
  interaction, webhook, and channel endpoints at run time, so any other keyword (`suppress`, `delete_after`)
  raises `TypeError` rather than working only on some. Edit `view.message` directly for an edit that needs one.

A deleted message makes the view close, as Discord's report of the deletion does: `on_message_gone()` runs,
then `on_message_delete()`. A request that never reaches Discord is not raised: the edit is dropped,
[`refresh_degraded`](#refresh_degraded) is set, and the next render ships again
([A Request That Never Reaches Discord](../guide/known-limitations.md#transport-failures-degrade-quietly)). Any
other Discord error is raised.

A refresh another task makes while the view is being sent, or while a push or pop from it is in flight, is held
and runs once the message exists or a failed navigation hands the view back, never over an edit asked for after
it ([Renders That Run Late](../guide/known-limitations.md#renders-that-run-late)). On a closed view the edit
still ships, with the controls as the close left them, so an `on_timeout()` override can send a final card; a
refresh that changes nothing since the close returns `SKIPPED`. Inside a
cooldown or rate-limit window, a closed view's render ships when the window ends, and one Discord refuses with a 429
is dropped with a warning.
On an ephemeral view showing its Continue button, a rebuilt tree is put back to the button and the call's
keywords are dropped.

#### `RenderOutcome` { #renderoutcome }

What `refresh()`, `redraw()`, and `reload()` report. Its members compare equal to their string values (`outcome ==
"deferred"`). Exported from the package root.

- `RENDERED`: the edit reached Discord
- `SKIPPED`: the tree matches the last render the view shipped. Never returned while a select pick on the
  view's own message waits for its redraw, since the client shows the pick until the message is edited
- `DEFERRED`: nothing shipped yet. The render runs later: at the end of a cooldown or rate-limit window, once a
  send in progress has posted the message, or when a failed navigation hands the view back. From `reload()`,
  `on_load()` has run and only its edit waits, except on a view showing its Continue button, whose reload runs
  no `on_load()`
- `POSTPONED`: from `reload()` only. A cooldown or rate-limit window was open, so `on_load()` has not run, and
  the whole reload runs at the window's end
- `DROPPED`: attempted, not known to have landed, nothing scheduled
- `NO_MESSAGE`: no editable message remains, and not because the view closed itself (not sent yet, deleted
  out from under it, or an ephemeral past its 15 minutes), so retrying cannot help
- `CLOSED`: the view closed itself (an exit, a timeout, a navigation, or a restart) before the render could
  ship, or its close deleted the message

`reload()` returns `None` when a subclass's render override reports nothing. A minor release can add an outcome, and
code that sorts outcomes by listing one side files a new one wrong without a word: listing the failures counts it
as success, and listing the successes counts it as failure. A test that pins the members
(`assert set(RenderOutcome) == {...}`) fails when one is added, which is the cue to place it.

A click, pick, or submission the callback leaves unanswered can be answered with the view's current render
instead: [A Callback That Answers Nothing](../guide/views/responding.md#a-callback-that-answers-nothing).

#### `redraw() -> RenderOutcome | None` *(async)* { #redraw }

Draws the panel again from the view's data and shows it, for a callback that changed what the view shows. It runs
`build_ui()` and then `refresh()`, and a `StatefulView`'s `build_ui()` dict goes with the edit. A view with no
`build_ui()` sends its tree as it stands.

The patterns answer with their own render: the open tab, the current wizard step, the current page (a
leaderboard reads its entries again first), the form.
`redraw()` loads nothing; `reload()` runs `on_load()` first.

```python
async def add(self, interaction):
    self.count += 1
    await self.redraw()
```

The default [`on_state_changed()`](#on_state_changed) runs it, so overriding `redraw()` changes how the view
draws after a state change too. An override may be a plain `def`; one that requires an argument is refused when
its class is defined. Returns what `refresh()` returned, or `None` from a render that reports nothing.

It waits for a `reload()` already running. On a closed view the base builds and ships as `build_ui()` then
`refresh()` do, with the controls as the close left them, so a closing card `build_ui()` draws still shows. The
tab, wizard, paginator, leaderboard, and form views draw nothing there.

#### `reload(**kwargs) -> RenderOutcome | None` *(async)* { #reload }

Runs `on_load()` and then [`redraw()`](#redraw) (your override too), so `build_ui()` draws what the load fetched:
for a Refresh button, or a callback that changed data `on_load()` fetches, such as a row in your database. A
pattern's `on_load()` is its draw, so a pattern ships what its load built. A change to the view's own attributes
needs only [`redraw()`](#redraw).

Returns a [`RenderOutcome`](#renderoutcome). [Loading Data](../guide/views/building.md#loading-data)
explains it.

- `kwargs`: keywords a subclass's own `reload()` reads, such as a leaderboard's `force=True`. Inside a cooldown
  window the coalesced reload passes them on, a boolean set by any call in the window staying set

Each view runs one `on_load()` at a time, whichever of the send, a push or pop, `reload()`, or `load()` started
it, so the last to run shows the freshest data. Inside a `refresh_cooldown_ms` window or a rate limit, the whole
reload, `on_load()` included, runs at the window's end and the call returns `POSTPONED`. A reload made while the
view is being sent waits while the send loads or posts, and otherwise loads at once and returns `DEFERRED`, its
render shipping once the message exists. One made while a push or pop from the view is in flight loads at once and
returns `DEFERRED`.

A reload started while another task's `on_state_changed()` runs waits for it. When an exit or timeout closes the
view during the reload's `on_load()`, what it loaded still goes out after the close, with the controls as the
close left them, unless a render asked for after the reload began has already reached the message. Work that
needs what `on_load()` loaded belongs in `on_load()`, which runs whatever happens to the edit. On a view showing
its Continue button, the outcome is the button's render.

Raises `RuntimeError`:

- from inside the view's own `on_load()`
- from `on_return()` or a `rebuild=` or `nav_rebuild` hook on a navigation to it
- when two views' `on_load()` would each wait on the other's reload

A cycle routed through `asyncio.gather()` or a task is not caught and logs a warning after 30 seconds.

```python
async def on_refresh(self, interaction):
    await self.reload()
```

#### `load() -> bool` *(async)* { #load }

<a id="await-load"></a>

Runs `on_load()` without editing the message, taking its turn with the view's other loads: for a view whose
data another view draws. No throttle applies, since a load ships nothing. Returns `True` when `on_load()` ran, or
`False` without running it on a view showing its Continue button or one that has closed. Raises `RuntimeError`
where `reload()` does.

Nothing is drawn either. To show what a load fetched, call [`reload()`](#reload), or `load()` and then
[`redraw()`](#redraw): a [`refresh()`](#refresh) sends the components as they are, so it shows the old data.

```python
from cascadeui import StatefulLayoutView


class Controls(StatefulLayoutView):
    async def on_load(self):
        await self.rankings.load()  # takes its turn with the rankings' own reloads
```

#### `build_ui()` *(override)* { #build_ui }

Builds the view's tree from its attributes. A `StatefulView` may also return its message's content as a dict of
the keywords [`refresh()`](#refresh) takes, and any other key raises `TypeError` at the send. It runs inside the
view's theme, so `card()` takes the theme's accent.

The base classes define none, and the library calls the one you write in four places:

- [`redraw()`](#redraw), which the default [`on_state_changed()`](#on_state_changed) runs
- a `StatefulLayoutView` still empty at its first render (the send, a push or pop, a restore)
- a `StatefulView`'s first send, for the content the call leaves out
- a `StatefulView`'s push or pop with no `nav_rebuild` (a `rebuild=` dict then replaces what it names)

[Drawing the Panel](../guide/views/building.md#drawing-the-panel) explains it.

It may be a plain `def` or an `async def`, except on the three views that build in `__init__`
([Sync or Async, Your Choice](../guide/conventions.md#sync-or-async-your-choice)). One that raises part way puts the tree back,
as [`on_state_changed()`](#on_state_changed) describes.

#### `on_load()` *(async, override)* { #on_load }

<a id="await-on_load-override"></a>

Loads the view's data: before the first send, on a view pushed or popped to (before the message changes), and
in `reload()` and `load()`. A plain view draws in `build_ui()`, which the send and `reload()` run after it; a
pattern's `on_load()` is its draw. A state change, page turn, or tab switch draws from what was
last loaded.

On a send, a `StatefulLayoutView` still empty after `on_load()` and
[`seed_initial_state()`](#seed_initial_state) is drawn from its `build_ui()`, so the draw reads what the seed
wrote. On a push or pop it is drawn after `on_load()`.

The default does nothing. The tab, wizard, paginator, leaderboard, form, menu, and roles patterns load here,
and a subclass that never calls `super().on_load()` has the pattern's load run after its override returns.
[Loading Data](../guide/views/building.md#loading-data) explains it.

```python
async def on_load(self):
    self.rows = await self.repo.list_tasks()
```

#### `on_state_changed(state)` *(async, override)* { #on_state_changed }

<a id="on_state_changedstate-override"></a>

Runs when an action the view subscribes to changes what its `state_selector()` returns. The default calls
[`redraw()`](#redraw): `build_ui()` (sync or async) and then `refresh()`, passing on the dict a V1 `build_ui()`
returns, and the patterns redraw their page, tab, step, or fields. It also runs for the view's first action, and for the next one
after a redraw that failed (see [Selectors](../guide/state/subscribers-slots.md#selectors)).

A second change that arrives while one runs makes it run once more with the newest state. An override, sync or
async, takes `(self, state)`, and one that cannot raises `TypeError` when its class is defined. It runs in the
view's own render context, as `build_ui()` does: [`get_current_theme()`](theming.md#get_current_theme) returns the
view's theme, and a `Collapsible` or `PaginatedRegion` it builds by hand keeps the state of the one the view last
showed. [Redrawing When State Changes](../guide/views/building.md#redrawing-when-state-changes) explains it.

A `build_ui()` that raises part way puts the tree back as it was before its first change, so the panel stays
whole for the next render or close, and the exception goes on. One whose tree another task changed while it
waited is left alone. The library's own rebuilds and an `on_load()` that raises part way keep the tree the same
way.

#### `state_selector(state)` *(override)* { #state_selector }

<a id="state_selectorstate-override"></a>

Returns the part of the state the view shows, so `on_state_changed()` runs only when it changes. A theme from
`get_theme()` joins the comparison, so a theme switch redraws. Must be synchronous and take `(state)`: an
`async def`, or one that cannot be called so, raises `TypeError` when the class is defined.

After an action, it runs only when [`subscribed_actions`](#shared-class-attributes) lets the action through (every
action when it is `None`). It also runs when the view is built and around each draw, to tell whether the panel shows an
older value, so keep it a lookup that changes nothing. A view that defines one with `subscribed_actions` empty, the default, logs a warning when it is first shown,
unless `enable_undo` is on, since that view still gets its own undo.
[Selectors](../guide/state/subscribers-slots.md#selectors) explains it.

#### `get_files()` *(override)* { #get_files }

Returns the `discord.File` objects the view's `attachment://` references name: a list, one file, or `None` (the
default). The library asks on every send and every edit that ships the view, a close's final edit included, so
the files travel where no caller passes them. An edit uploads only when
a reference is new or a file's contents changed, and then uploads every file the tree names. A V2 view's files
the panel does not show go up too, while the request has room under ten.

Must be synchronous: an `async def` raises `TypeError` when the class is defined, and a return that is not files
raises `TypeError` at the send or edit. [Files the View
Supplies](../guide/components/files.md#files-the-view-supplies) explains it.

```python
import io

import discord

from cascadeui import card, gallery


async def on_load(self):
    self.chart = discord.File(io.BytesIO(await self.render_chart()), filename="chart.png")
    self.clear_items()
    self.add_item(card(gallery("attachment://chart.png")))

def get_files(self):
    return [self.chart]
```

#### `restore_on_dropped_render(*attributes, rebuild=None)` { #restore_on_dropped_render }

<a id="restore_on_dropped_renderattributes"></a>

A context manager that puts the named attributes back when the render inside its block did not land. A two-click control
then cannot run on one click, and a click cannot act on a choice whose load failed. It restores after:

- a request that never reached Discord
- an edit that stalled past `edit_timeout`
- a private panel no token reaches any more
- a block that raised, or was cancelled, before a render of its own landed

[Two-Click Controls in Your Own Code](../guide/known-limitations.md#two-press-controls) has a full example. Only the
block's own renders count: a render from another task, such as a timer's `refresh()`, neither keeps the change nor
undoes it. If someone else turned the page meanwhile, a block naming `current_page` goes back to the page now on the
message. If two of your own tasks change the same attribute, open a block naming it in each, so the library sees both.

- `attributes` (str): the names to snapshot on entry. A name rebound inside the block comes back, and a list edited
  in place does not
- `rebuild`: a synchronous callable run after every restore, one for a raise included, to recompose the tree, which a V2
  view needs. Not rendered: the next render carries it

Nothing is restored once the block's latest render has landed, whatever the block raises after it. If an earlier one
landed and the latest did not, the attributes go back to what the earlier one showed. The block's error is raised
either way.

Entry clears `refresh_degraded`. The block's value has `restored`, `True` after the block when it put the attributes
back: read it, not `refresh_degraded`, when there is more to undo, since an edit cut off at `edit_timeout` leaves that
one `False`.

A reply through `respond()` inside the block never counts as its render. With two views, open the block on the
one whose `refresh()` the block waits on. Raises `TypeError` when `rebuild` is not callable or is async.

```python
with self.restore_on_dropped_render("confirming", rebuild=self.build_ui):
    self.confirming = True
    await self.redraw()
```

#### `refresh_degraded` { #refresh_degraded }

`True` when the latest `refresh()` was dropped because the request never reached Discord. Reset at the start of
every `refresh()`. Read it when something changed before the render should not stand if the render never
landed.

```python
before = self.current_page
await self.refresh()
if self.refresh_degraded:
    self.current_page = before
```

#### `freeze_components() -> int` { #freeze_components }

Disables every control in the view, nested ones included, and returns how many it disabled. Link buttons stay enabled.
Call `refresh()` after it to show the change.

A V2 `exit()` and every timeout run it before their last edit. A class that overrides the old name
`_freeze_components()` is called through this one, with a `DeprecationWarning` when it is defined. [What a Closed
Panel Looks Like](../guide/views/lifecycle.md#what-a-closed-panel-looks-like) shows it.

#### `get_theme() -> Theme` { #get_theme }

Returns the theme the view renders with: the `theme=` it was built with, else its class's `theme`, else the
default theme, else a bare `Theme("fallback")`. Never `None`. Override it to take the theme from state, with a
plain `def`, since a draw reads it (an `async def` raises `TypeError` when the class is defined):
[Changing the Theme While a Panel Is Up](../guide/theming.md#dynamic-themes) shows how.

#### `add_item(item)`, `remove_item(item)`, `clear_items()` { #add_item }

<a id="add_itemitem"></a>

As discord.py's. Anything that is not a component raises `TypeError`, naming the `async def` that returned it when
it is a coroutine. A `StatefulLayoutView` past Discord's 40-component cap, or a `StatefulView` with no room in its
five rows, raises `ValueError` naming the view, the item, and what fits, with discord.py's own error as its
cause. `clear_items()` keeps the old items answering a click that arrives before the next edit.

---

## Answering a Click { #answering-a-click }

#### `respond(interaction, content=None, *, ephemeral=None, refused=False, **kwargs)` *(async)* { #respond }

<a id="respondinteraction-contentnone-ephemeralfalse-kwargs"></a>

Replies to an interaction, as a followup when something already answered it, so it never raises
`InteractionResponded`. Use it in place of `interaction.response.send_message()` in a CascadeUI callback.
[Replying: respond()](../guide/views/responding.md#replying-respond) explains it.

- `content` (str): the reply's text
- `ephemeral` (bool): show the reply only to the person who clicked. Left out, the view's
  [`ephemeral_replies`](#shared-class-attributes) decides, public by default. After the library deferred a slash command
  publicly, it deletes that "thinking" message first, which the reply would otherwise replace in public (see
  [After the Answer](../guide/views/interactions.md#after-the-response))
- `refused` (bool): the reply turns a select pick down. The dropdown goes back, even after a slow callback, and no
  warning is logged (see [Keeping a Pick on Screen](../guide/components/buttons-selects.md#keeping-a-pick-on-screen))
- `kwargs`: anything `send_message()` and `followup.send()` both take (`embed=`, `file=`, `view=`). A
  CascadeUI view passed as `view=` logs a warning, since it skips the view's own `send()` and its registration,
  so send it through `send()`

Returns the message the reply posted, or `None` when Discord returned none. Keep it to edit the reply later:
`interaction.original_response()` reads whatever answered first, which can be the panel itself.

```python
notice = await self.respond(interaction, "Working on it...", ephemeral=True)
if notice is not None:
    await notice.edit(content="Done.")
```

#### `respond_safe(interaction, content=None, *, ephemeral=False, **kwargs)` *(async)* { #respond_safe }

`respond()` for code with no view in hand, such as the `@classmethod` hooks on `RolesLayoutView`. Takes and
returns what `respond()` does. Exported from the package root.

#### `open_modal(interaction, modal, *, fallback_message=None) -> bool` *(async)* { #open_modal }

Opens a modal, or sends `fallback_message` as an ephemeral reply when something already answered the interaction,
since a modal must be its first answer. Use it in place of `interaction.response.send_modal()`. [Opening a
Modal](../guide/views/responding.md#opening-a-modal-open_modal) explains it.

The submission passes the [access rules](../guide/views/access.md#requiring-permissions) of the screen then on the
panel, refused as a click would be. It takes its turn with the panel's clicks, is acknowledged for you, and an error
in its code is answered with the view's `error_message`. Reply through `respond()`, which works after that
acknowledgement.

- `modal` (`discord.ui.Modal`): a modal that has not finished, a [`Modal`](components.md#modal) or your own
  `discord.ui.Modal` class. An error in it runs this view's `on_error()`, or your class's own when it has one
- `fallback_message` (str): the reply when the modal cannot open, by default
  `"Could not open the form. Please try again."`

Returns `True` when the modal opened. Raises:

- `ValueError` for a modal with no inputs, or with an item Discord would refuse, naming the item: a text past its
  cap, a default outside its input's length bounds, a select with no options or more than 25, a select disabled in
  a `Label`, an option emoji Discord refuses, or an empty `TextDisplay`
- `TypeError` for a modal whose `custom_id` is not a str (it opens, and its submission never arrives)
- `RuntimeError` for one that already took a submission or timed out, since discord.py never takes it back: build
  a new one for each open

A modal submitted after its view closed still runs its callback, then `on_session_ended()` runs unless the
callback replied or deferred ([Modals and Inputs](../guide/components/modals.md) explains it).

```python
await self.open_modal(interaction, modal, fallback_message="Try again.")
```

#### `open_modal_safe(interaction, modal, *, fallback_message=None) -> bool` *(async)* { #open_modal_safe }

`open_modal()` for code with no view in hand, such as a slash or right-click command. Takes, returns, and raises what
`open_modal()` does. With no view behind it there are no access rules to check and no turn to take: only the person it
was opened for can submit it, and an error in its code is answered. Exported from the package root.

```python
from discord import app_commands

from cascadeui import Modal, TextInput, open_modal_safe


@app_commands.command()
async def report(self, interaction):
    await open_modal_safe(interaction, Modal("Report", [TextInput("Reason")], callback=self.save))
```

#### `safe_defer(interaction)` *(async)* { #safe_defer }

<a id="safe_deferinteraction-async"></a>

Defers the interaction unless something already answered it, for a callback whose work runs past a second or so.
A callback that rebuilds and refreshes quickly should not call it: the defer takes the slot the
one-request edit answers with.

A defer that fails or stalls past `auto_defer_delay` is logged at DEBUG, not raised. [Slow
Work](../guide/views/responding.md#slow-work-safe_defer) explains it. A class that defines `_safe_defer()`
without this method raises `TypeError` when it is defined.

```python
async def on_export(self, interaction):
    await self.safe_defer(interaction)
    rows = await self.fetch_report()
    await self.respond(interaction, f"Exported {len(rows)} rows.", ephemeral=True)
```

#### `release_turn()` { #release_turn }

Returns an async context manager that gives up this click's [turn](../guide/views/responding.md#clicks-take-turns)
around a long wait and takes it back after, so other clicks on the view run while a callback waits on something that
may take minutes or never come (`bot.wait_for()` for a message, another view's `wait()`). The code after the block
runs once the turn is free again.

```python
import asyncio

try:
    async with self.release_turn():
        reply = await interaction.client.wait_for("message", check=from_them, timeout=120)
except asyncio.TimeoutError:
    await self.respond(interaction, "No reply came in time.", ephemeral=True)
    return
self.answer = reply.content
await self.redraw()
```

- Other clicks draw the view while the turn is given up: leave it whole before the block and change it after.
- Sending another view inside it, such as a private screen built from a slow query, is a wait like these: the send
  answers this click and leaves this view as it is, so other clicks on the panel are answered meanwhile.
- The view can close or move to another screen meanwhile. The block still ends normally, and `is_finished()` and
  [`current_view`](#current_view) say what happened.
- An exception or a cancel inside the block takes the turn back before it leaves; a second cancel during that wait
  ends it. A timeout belongs inside the block or on the awaited call.
- It does nothing outside a click or a modal's callback, inside another `release_turn()` block, and with
  `serialize_interactions` off. Called in a task the click started (a `gather()` child, or `asyncio.wait_for()` before
  Python 3.12), it keeps the turn and logs a warning, since the click's own code may still be running.

A click that waits 30 seconds for its turn logs a warning naming the click or modal that holds it, and a modal
that held it that long gives it up. A modal that waits 30 seconds for its turn runs without it.

#### `interaction_check(interaction)` *(async, override)* { #interaction_check }

<a id="interaction_checkinteraction-override"></a>

Runs before every component callback and returns `True` to let the click through. The default admits `allowed_users`
when it is set, else only the owner when `owner_only` is on, else everyone, and then, when `required_permissions` is
set, only a click holding those permissions, or one on the library's Back or Exit by the only person the view is for. It
runs again when a modal the view opened is submitted, with `interaction.type` as `discord.InteractionType.modal_submit`.
[Your Own Rule](../guide/views/access.md#your-own-rule) shows an override.

#### `is_way_out(interaction) -> bool` { #is_way_out }

Whether the click is on the library's Back, Exit, or Continue, by the only person the view is for: a private
message, an `owner_only` view's owner, or the one member of `allowed_users`. Continue counts because a panel showing
it has no other button. `required_permissions` lets such a click through, and an `interaction_check()` of your own can ask the same before it refuses, as
[Your Own Rule](../guide/views/access.md#your-own-rule) does.

#### `on_unauthorized(interaction)` *(async, override)* { #on_unauthorized }

<a id="on_unauthorizedinteraction-async-override"></a>

Runs when someone the view does not admit clicks it, after the click is already refused, and changes only what
that person sees. The default sends `unauthorized_message` as an ephemeral. An override that answers through
`interaction.response` after the click was acknowledged gets `unauthorized_message` sent in its place, with a
WARNING naming `respond()`, which replies either way.
[Changing the Refusal](../guide/views/access.md#changing-the-refusal) shows it.

#### `on_missing_permissions(interaction, missing)` *(async, override)* { #on_missing_permissions }

Runs when someone the view admits lacks [`required_permissions`](#shared-class-attributes), after the click is
already refused, or when a [`push()`](#push) onto it was, with `missing` holding only what they lack. The default sends `missing_permissions_message` as an
ephemeral, its `{permissions}` naming them, or nothing when it is `None`. A late answer through
`interaction.response` is handled as in `on_unauthorized()`, and
[Requiring Permissions](../guide/views/access.md#requiring-permissions) shows it.

#### `on_error(interaction, error, item)` *(async, override)* { #on_error }

<a id="on_errorinteraction-error-item-async-override"></a>

Runs when a component callback, or a check before it, raises. It runs before the library acknowledges the
click, in the click's turn, so with `serialize_interactions` on the view's next click waits for it. An answer
through `interaction.response` works until the click's timer answers. `respond()` works either way, and one
through `interaction.response` that comes too late is replaced by the default reply, with a warning naming
`respond()`.

The default logs the error with its traceback and sends an ephemeral embed of `error_message`, or nothing when it is
`None`. A confirmation prompt's answer reports here too, and so does a modal the view opened, with its first input as
`item`, unless the modal has an [`on_error()`](components.md#modal-on_error) of its own. An override that shows the
person nothing for a modal gets the default reply sent after it, unless `error_message` is `None`.

The persistence layer's [`register_hook("on_error", ...)`](persistence.md#register_hookname-callback) is a different
hook. [When a Callback Raises](../guide/views/lifecycle.md#when-a-callback-raises) explains it.

---

## Navigation { #navigation }

#### `push(view_or_class, interaction=None, *, rebuild=None, **kwargs)` *(async)* { #push }

<a id="pushview_or_class-interaction-rebuildnone-kwargs"></a>

Puts the view on the navigation stack and shows another on its message, returning the new view. One it could not
show is returned closed, and [`current_view`](#current_view) is then still the view you pushed from.
[Navigation](../guide/views/navigation.md) explains it.

- `view_or_class`: a view class, built with `kwargs`, or a view built already (with no `kwargs`, or
  `TypeError`), such as one from `from_data()`. A view goes on one message once
- `interaction` (`discord.Interaction`): the click driving it. Without one, the click being handled is used.
  With no click, or one from another message, the edit goes through the channel
- `rebuild`: a callable, sync or async, run on the new view before the edit and before its own content
  ([`nav_rebuild`](#nav_rebuild), or a V1 view's `build_ui()` dict), so that content can read what it set up.
  What its returned dict names replaces that content in the edit's keywords
- `kwargs`: the new view's constructor keywords, kept so `pop()` can rebuild it

The new view's `on_load()` runs before the edit, and while the edit is in flight the current view's renders are
held: a failed edit leaves it working on the message, and a landed one hands the message and any persistent
registration to the new view.

A new view only the person behind `interaction` could use, whose `required_permissions` they lack, is not shown:
they get its [`on_missing_permissions()`](#on_missing_permissions) reply and the current view keeps the message. Its
`on_load()` has run by then. A class that overrides `interaction_check()` is left to it.

Raises:

- `TypeError` between a V1 and a V2 view
- `RuntimeError` on a view that has closed or handed its panel on
- `RuntimeError` for a view built already that has been sent, pushed, or closed
- `TypeError`, before anything changes, for a class whose `__init__` cannot take the keywords the library builds
  it with (`interaction`, `user_id`, `guild_id`, `session_id`, `state_store`): give it `**kwargs` and pass them to
  `super().__init__()`
- `RuntimeError` from inside a navigation or a send the view takes part in (the new view's `on_return()` or
  `on_load()`, a rebuild hook, `on_pre_send()`)
- `discord.HTTPException` when Discord refuses the new view's contents (code 50035), once the current view has
  the message back

A push made while the view is still being sent waits for the send. [While a Navigation
Runs](../guide/views/navigation.md#how-it-works) lists what waits and what raises.

#### `pop(interaction=None, *, rebuild=None, result=...)` *(async)* { #pop }

<a id="popinteraction-rebuildnone"></a>

Shows the view below this one on the stack, rebuilt from its constructor keywords, and returns it, or
returns `None` when the stack is empty. It hands the message over as `push()` does and raises where `push()`
does. What the view had selected comes back only through [`get_nav_state()`](#get_nav_state).

`result` goes to the rebuilt view's [`on_return()`](#on_return), for this pop only. Any value counts, `None`
included; leave it out and `on_return()` is not called.
[What Comes Back on pop()](../guide/views/navigation.md#what-a-pop-restores-and-what-it-does-not) explains it.

#### `replace(view_or_class, interaction=None, **kwargs)` *(async)* { #replace }

<a id="replaceview_or_class-interactionnone-kwargs"></a>

Closes this view as its `exit()` would and returns another to send, with no stack history: `view_or_class` and
`kwargs` as for `push()`. The returned view has no message yet, so call its `send()`. A failed `replace()`
leaves the current view working.

Raises `TypeError`, before anything changes, for a class whose `__init__` cannot take the library's keywords, as
`push()` does, and `RuntimeError` on a view that handed its panel on and on the view a failed push or pop
returned. A closed
view can still be replaced, which is how an `on_timeout()` override swaps its panel for a new message.
[Replacing the Panel](../guide/views/navigation.md#push-vs-replace) explains it.

#### `current_view` { #current_view }

The view now showing this view's panel: this view, or the one it handed the panel to through `push()`, `pop()`,
or a restart, followed through every hand-off. Code that kept a reference closes the screen
now on the panel with `await panel.current_view.exit()`. After `replace()` the old view reads as itself.

On a view that handed its panel on, `refresh()`, `reload()`, `load()`, `exit()`, and `exit_children()` do
nothing, and the first such call logs a warning, while `push()`, `pop()`, `replace()`, and `send()` raise `RuntimeError`.
[One View Owns the Message](../guide/views/navigation.md#one-view-owns-the-message) explains it.

#### `nav_depth`, `undo_depth`, `redo_depth` { #nav_depth }

Read-only counts: the views beneath this one on the navigation stack (zero on a view opened directly), and the
steps `undo()` and `redo()` can take. `nav_depth` is already right inside `on_load()`.
[Leaving Back Out](../guide/views/navigation.md#knowing-whether-back-belongs) uses it.

#### `nav_rebuild` *(class attribute)* { #nav_rebuild }

The content this view's navigation edits carry: a callable taking the view, whose returned dict joins the edit. A
caller's `rebuild=` runs before it, and what its dict names replaces this one's. A field neither names shows
what the view's `send()` was given, or is cleared. It is `None` by default, and a V2 view leaves it so, since
its tree is its content.

A V1 view without one is drawn from the dict its `build_ui()` returns, and one whose embed comes from anywhere
else names it here. A first `send()` given no content of its own, whose `build_ui()` gives none, takes this
dict too. The V1 patterns set one. [What the Screen Shows](../guide/views/navigation.md#the-rebuild-callback)
explains it.

```python
from cascadeui import StatefulView


class Hub(StatefulView):
    nav_rebuild = staticmethod(lambda v: {"embed": v.build_embed()})
```

Wrap it in `staticmethod()` (a `classmethod` taking `(cls, view)` and another object's bound method work too), since a
bare lambda in a class body receives `self`. One that cannot be called with the view raises `TypeError` when the
class is defined. Set on one view with `set_class_attribute()`, a plain function works as it is.

#### `get_nav_state() -> dict` *(override)* { #get_nav_state }

<a id="get_nav_state-override"></a>

Returns what should survive a `pop()` back to this view, captured when the view is pushed away from. The default
returns `{}`. The mapping rides the stack and is never saved, so it may hold live objects. The paginators, tabs,
wizards, and forms carry their page, tab, step, and entered values here, so an override on one calls `super()`.

```python
def get_nav_state(self):
    return {"severity": self._severity}
```

#### `restore_nav_state(state)` *(override)* { #restore_nav_state }

<a id="restore_nav_statestate-override"></a>

Puts back what `get_nav_state()` captured, on the view `pop()` built, after `__init__` and before `on_load()`. The
default does nothing. Treat every key as optional. An override that raises costs the restore, not the
navigation.

```python
def restore_nav_state(self, state):
    self._severity = state.get("severity", self._severity)
```

#### `on_return(result)` *(async, override)* { #on_return }

Runs on the view `pop()` built when that `pop()` was given `result=`, with what it passed (`None` included, for
a screen that hands back "nothing chosen"). A return without one, such as the Back button, a plain `pop()`, or a
pushed screen's timeout returning to its panel, does not call it; `on_load()` runs on every return either way. It
runs after `restore_nav_state()` and before `on_load()`, so the load reads what it set and a pattern's first draw
shows it. The default does nothing; an override may be sync or async, and one that cannot take `result` is
refused when its class is defined.

```python
async def on_return(self, result):
    self.tier = result
```

It runs inside the navigation, so `push()`, `pop()`, `reload()`, and `exit()` from it raise `RuntimeError`. An
exception it raises rolls the pop back, as one from `on_load()` does. `push()` never calls it.

A value it stores lasts until the next `pop()` back to this view, which rebuilds the view: name it in
[`get_nav_state()`](#get_nav_state) to keep it.

#### `make_back_button(label="Back", style=ButtonStyle.secondary, emoji="◀", custom_id=None, row=None)` { #make_back_button }

<a id="make_back_buttonlabelback-stylebuttonstylesecondary-emoji-custom_idnone-rownone"></a>

Returns a `StatefulButton` that runs `pop()`, not yet added to the view, for a custom row or card. It is
disabled while the stack is empty, and a click that still finds it empty is acknowledged and leaves the panel as
it is.

Pass `custom_id` on a persistent view. Set `auto_back_button = True` instead for a Back button the library
places. [Back Buttons](../guide/views/navigation.md#auto-back-button) explains it.

#### `make_exit_button(label="Exit", style=ButtonStyle.secondary, emoji=..., delete_message=None, custom_id=None, row=None)` { #make_exit_button }

<a id="make_exit_buttonlabelexit-stylebuttonstylesecondary-emoji-delete_messagenone-custom_idnone-rownone"></a>

Returns a `StatefulButton` that runs `exit()`, not yet added to the view, for a custom row or card.
`delete_message=None` follows `exit_policy`, and `True` or `False` overrides it for this button. Pass `custom_id` on a
persistent view.

The emoji is ❌ unless you pass another, or `None` for none. A red button (`style=ButtonStyle.danger`) has none by
default, since a red cross does not show on it.

#### `add_exit_button(label="Exit", style=ButtonStyle.secondary, emoji=..., delete_message=None, custom_id=None)` { #add_exit_button }

<a id="add_exit_buttonlabelexit-stylebuttonstylesecondary-rownone-emoji-delete_messagenone-custom_idnone"></a>

Adds an Exit button at the top level: in its own row on a `StatefulLayoutView`, at `row` on a `StatefulView`,
whose version takes `row` after `style`. `row` on a `StatefulLayoutView` raises `TypeError`.

---

## Closing { #closing }

#### `exit(delete_message=None)` *(async)* { #exit }

<a id="await-exitdelete_messagenone"></a>

Closes the view: it leaves the store and its instance limit, its tasks stop, its attached views close, and its
message is frozen or deleted. [Closing a View](../guide/views/lifecycle.md#closing-a-view) explains it.

- `delete_message` (bool): `True` deletes the message, `False` freezes it, and `None` (the default) follows
  `exit_policy`. A `StatefulLayoutView` freezes with its controls disabled, and a `StatefulView` keeps its
  embed with the controls removed

A state change dispatched before the call reaches the view first, for up to 30 seconds, and one dispatched inside a
`batch()` still open is announced after the close. A view closes once: a second `exit()` does only what the first
left undone, and one made while another close runs waits for it, for up to 30 seconds. `VIEW_DESTROYED` reaches
hooks and subscribers once.

An `exit()` during the view's send is carried out by the send. On a view that handed its panel on, `exit()` does
nothing: close the screen through the view the navigation returned or through `current_view`. The library's own
closes (an instance-limit replacement, a parent's close, a persistent panel's retirement, the devtools exits) close
the view now on the panel. Raises `RuntimeError` from inside a push or pop the view or one attached to it takes
part in.

#### `on_timeout()` *(async, override)* { #on_timeout }

<a id="on_timeout-async-override"></a>

Runs when the view's timeout ends. The default closes the view, and `timeout_policy` decides what happens to its
message. `exit_policy` does not apply, since a timeout is no close a person asked for.

A view pushed onto a persistent panel's message returns to the panel with `pop()` instead, unless it defines its own
`on_timeout()`, and a return that fails times out as usual. An override that neither calls `super().on_timeout()` nor
`exit()` leaves the view registered and holding its place in its instance limit. Draw a final card before calling
either, since both end the view's subscription. [When the Timeout
Ends](../guide/views/lifecycle.md#when-the-timeout-ends) explains it.

#### `on_closed(reason)` *(async, override)* { #on_closed }

Runs once, after the view has closed, however it closed: the place for cleanup such as stopping a game or saving
a result. The default does nothing. `reason` is one of:

- `"exit"`: `exit()`, or its parent closed
- `"timeout"`: its timeout ended, an `on_timeout()` override that calls `exit()` included
- `"replaced"`: a newer panel took its place, through the instance limit, `replace()`, or its `persistence_key`
- `"message_deleted"`: someone deleted its message

By then the view has left the store and its message is frozen or deleted, so draw a last screen in `exit()` or
`on_timeout()`. `dispatch()` still works, and [`shared_data`](#session-data) reads what the session held. An error it
raises is logged.

A push or pop hands the message to another view and closes nothing, so neither runs it, and the bot shutting down
does not either. A panel that closes on a pushed screen runs that screen's `on_closed()` alone. [Cleanup When a Panel Closes](../guide/views/lifecycle.md#on-closed) shows it.

#### `stop()` { #stop }

As discord.py's: the view stops answering clicks and its timeout ends. It does not close the view, which stays in the
store and keeps its place in its instance limit, so close a view with `exit()`. A view stopped while it is being sent is
closed by the send.

#### `on_message_delete()` *(async, override)* { #on_message_delete }

<a id="on_message_delete-async-override"></a>

Runs when the view's message is deleted: by a delete or a purge the gateway reports (which needs the message
intents), by deleting its channel or thread, or by an edit that finds it gone (after `on_message_gone()`). The
default closes the view with `exit(delete_message=False)`, and closes the view a push or pop handed the message
to meanwhile.

A view already closed is not called. An override that calls neither `exit()` nor `super()` leaves the view
registered, and one that requires an argument raises `TypeError` when its class is defined.
[When the Message Is Deleted](../guide/views/lifecycle.md#message-deletion) explains it.

#### `on_message_gone()` *(async, override)* { #on_message_gone }

<a id="on_message_gone-async-override"></a>

Runs when an edit finds the view's message deleted (not when the view's own close deleted it), before the view
closes, so code that tracks the message
elsewhere can let go of it, keyed on `persistence_key`, since `message` already reads `None`. It runs on a
task of its own, so it may dispatch, reload, or send the view again, and the view closes afterwards unless it was
sent again. A deletion the gateway also reports reaches both hooks, so keep the cleanup idempotent.

The default does nothing. An override that requires an argument raises `TypeError` when its class is defined.

#### `create_task(coro, *, key=None) -> asyncio.Task` { #create_task }

<a id="create_taskcoro"></a>

Starts a task the view owns: it is cancelled when the view closes, times out, or hands its message to a `push()`
or `pop()`. An `exit()` or `on_timeout()` called from the task finishes first, and a push or pop from it carries on
as the new view's. Keep the returned task to cancel a timer without touching the view's others.

A keyed task that closes its view and then starts its successor under its own key has that successor cancelled
before it starts, so a timer that closes its view stops there. Any other task started after a close runs, such as
work an `on_timeout()` or `exit()` override starts after `super()`. A task carried to a new view starts its successor on `current_view`, and its key
moves there unless the new view already holds one.

With `key`, the view keeps one task under it: a task started under a key cancels the earlier one under that key if
it is still running. Work started from `on_load()`, which runs again on every `reload()`, `load()`, and Continue, then does not pile
up. A task that starts its own successor under its key runs on. A timer that must keep its pace across reloads
checks its own task instead (`if self.ticker is None or self.ticker.done()`), since a key restarts it.

The task runs outside any render, as a click callback does, even when `on_load()` or `build_ui()` starts it:
[`get_current_theme()`](theming.md#get_current_theme) returns `None` there. To draw, it calls `redraw()` or
`reload()`, which build in the view's theme. Started from a click callback, it does not carry the click: its
refreshes keep the view's `refresh_cooldown_ms`.

#### `cancel_task(key) -> bool` { #cancel_task }

Cancels the task started under `key` without starting another, for a timer that is re-armed only sometimes:
`create_task(..., key=)` when it should run, `cancel_task(key)` when it should not. Returns `True` when it cancelled a
task under `key`. Called from that task itself, it releases the key, returns `False`, and the task runs on.

---

## Child Views { #child-views }

#### `attach_child(child_view)` { #attach_child }

<a id="attach_childchild_view"></a>

Attaches a view to this one, so it closes when this one exits or times out (deleted, unless it already closed
itself). The child's `parent=` does this once its send succeeds.

Attaching a view to itself or to one of its own children raises `ValueError`, and attaching one with a parent
moves it. A view that handed its panel on stands for the view that took its place, on either side. [Child
Views](../guide/views/lifecycle.md#child-views) explains it.

#### `exit_children(*, delete_message=True)` *(async)* { #exit_children }

<a id="exit_children-delete_messagetrue-async"></a>

Closes every view attached to this one and leaves this one open, such as a game closing its players' private
panels when a round ends. `delete_message` goes to each open child's `exit()`, and `None` follows the child's
`exit_policy`. A child that already closed keeps what its close left, and one with a push or pop in flight is
waited out, closing the view now on its panel.

A state change dispatched before the call reaches each
child first. A view attached while it runs is left for the next call. Raises `RuntimeError` from inside a push
or pop a child takes part in.

#### `parent` { #parent }

The view this one is attached to, or `None`. A child built with `parent=` reads it before its send. A parent that
handed its panel on reads as the view that took its place. Change it with `attach_child()` on the parent.

---

## Participants and Limits { #participants-and-limits }

#### `register_participant(user_id, *, interaction=None) -> bool` *(async)* { #register_participant }

<a id="await-register_participantuser_id-interactionnone-bool"></a>

Counts a person as taking part, so `participant_limit` and the instance limit apply to them. Returns `True` on
success (and for the owner, who is skipped), `False` when refused. It does not let them click: `allowed_users`
and `owner_only` decide that. [Participants](../guide/views/access.md#participants) explains it.

- `user_id`: an `int`, or an object with an `int` `.id` such as a `Member`. A role, server, channel, interaction,
  or message raises `TypeError`, as does anything else
- `interaction` (`discord.Interaction`): the joiner's click, so the refusal answers them. A joiner already in
  another view of the class runs `on_instance_limit()`, and a full view runs `on_participant_limit()`

#### `unregister_participant(user_id)` { #unregister_participant }

<a id="unregister_participantuser_id"></a>

Stops counting a person, such as a player who leaves. Takes and raises what `register_participant()` does.

#### `participants` { #participants }

A `frozenset` of the ids registered as taking part, the owner not included. Change it through
`register_participant()` and `unregister_participant()`.

#### `check_instance_available(*, user_id=None, guild_id=None, session_origin=None, state_store=None) -> bool` *(classmethod)* { #check_instance_available }

<a id="check_instance_available-user_idnone-guild_idnone-session_originnone-state_storenone-classmethod"></a>

Reports whether a new view of the class would fit its `instance_limit`, before building one whose `__init__` is
costly. Owners and participants both count. Returns `True` with no limit or when an id the scope needs is
missing. A `"user_guild"` check with no `guild_id` counts the person's DMs, as the send does.

`session_origin` is the key of a navigation chain's root (`f"{cls.__module__}.{cls.__qualname__}"`, or its
`session_class_key`), so a class reached by `push()` is checked under its root. A limit set on one view with
`set_class_attribute()` is not visible to it. [Checking Before Building the
View](../guide/views/instances.md#pre-checking-availability-command-level-guard) explains it.

#### `on_instance_limit(error)` *(async, override)* { #on_instance_limit }

<a id="on_instance_limiterror-async-override"></a>

Runs with the `InstanceLimitError` when the instance limit refuses `send()`, or when `register_participant()`
finds the person in another view of the class. The default sends `instance_limit_message`, or
`error.default_message`, as an ephemeral on the view's interaction or command, and names a refused player who is not
the person reading it, with mentions off. With neither, as for a view built with a channel, it raises the error to
the caller of `send()` or `register_participant()`.
[Changing the Refusal](../guide/views/instances.md#handling-rejection-on_instance_limit) shows it.

#### `on_participant_limit(user_id, interaction=None)` *(async, override)* { #on_participant_limit }

<a id="on_participant_limituser_id-interactionnone-async-override"></a>

Runs when `participant_limit` refuses `register_participant()`. The default sends `participant_limit_message` as
an ephemeral on `interaction`, or nothing without one.

#### `on_replaced()` *(async, override)* { #on_replaced }

<a id="on_replaced-async-override"></a>

Runs on an older view `instance_policy = "replace"` is about to close, while it is whole. The default sends
`replaced_message` to the channel when it is set and the view has participants. Its errors are logged and never
stop the new view's `send()`. [Panels With Players](../guide/views/instances.md#attachment-protection-protect_attached)
explains it.

---

## State { #state }

#### `dispatch(action_type, payload=None)` *(async)* { #dispatch }

<a id="dispatchaction_type-payloadnone"></a>

[`StateStore.dispatch()`](store.md#dispatchaction_type-payloadnone-source_idnone) with this view as the
source, so this view is notified before `dispatch()` returns and its redraw can answer the click. Returns
the state after the action, and raises what the store's `dispatch()` raises.

#### `batch()` { #batch }

Returns an async context manager that announces the view's dispatches inside it as one action, with this view
as the acting view: [`StateStore.batch(source_id=self.id)`](store.md#batch). This view redraws once, before the
block's exit returns. [Several Changes as One](../guide/state/batching.md#action-batching) explains it.

#### `undo()`, `redo()` *(async)* { #undo }

<a id="redo"></a>

`undo()` takes back the newest step in the view's history, what one action or one batch changed, and `redo()`
puts back the newest step `undo()` took back. The view redraws, and so does every view subscribed to an action
the step takes back.

Each does nothing when there is no step, and waits up to 30 seconds for another task's batch on the view to
close. Raises `RuntimeError` when `UndoMiddleware` is not installed. [Undo and Redo](../guide/state/undo.md)
explains it.

#### `dispatch_scoped(data, *, scope=None, **ids)` *(async)* { #dispatch_scoped }

<a id="dispatch_scopeddata-scopenone-identifiers"></a>

Dispatches `SCOPED_UPDATE`, which merges `data` into a scoped entry one level deep: a key in `data` replaces
the entry's key, and keys `data` leaves out stay. Returns the state after the action.
[Scoped State](../guide/state/scoped.md#writing) explains it.

- `data` (dict, or function): the keys to change, or a plain function that takes a copy of the entry's current
  value and returns them. The function runs inside the reducer, after every write before it
- `scope` (str): the scope to write, by default the class's `state_scope`
- `ids`: `user_id=` and `guild_id=`, by default the view's own. An `int`, a string of digits, or an object with
  an `int` `.id`

Raises `TypeError` for:

- `data` that is neither a dict nor a function of one argument (an `async def` included)
- a `scope` that is not a str
- an id that is no Discord id

Raises `ValueError` when there is no scope, an unknown one, or a missing id. What a function raises comes out of
the await as itself, and one that returns something other than a dict raises `TypeError` there. Either way
nothing is written and nothing is announced.

```python
await self.dispatch_scoped(lambda current: {"count": current.get("count", 0) + 1})
```

#### `dispatch_scoped_as(action_type, data, *, scope=None, **ids)` *(async)* { #dispatch_scoped_as }

<a id="dispatch_scoped_asaction_type-data-scopenone-identifiers"></a>

`dispatch_scoped()` under a custom action type, for a reducer and the views subscribed to that type. The payload is
`{"scope", "identifiers", "data", "slot_name"}`, which [`StateStore.merge_scoped()`](store.md#merge_scoped) reads back.
Takes and raises what `dispatch_scoped()` does.

#### `scoped_state_from(state) -> dict` { #scoped_state_from }

Returns the view's own entry from the state given, for a [`state_selector()`](#state_selector). It is what `scoped_state`
reads, following the view's `state_scope` and `scoped_slot`:

```python
def state_selector(self, state):
    return self.scoped_state_from(state).get("count", 0)
```

Returns `{}` without a `state_scope`, an id the scope needs, or an entry.

#### `scoped_state_for(scope, **ids) -> dict` { #scoped_state_for }

Returns the view's entry in `scope`, which need not be the view's `state_scope`. `ids` default to the view's
own, and one passed as `None` counts as missing. Returns `{}` when the entry does not exist or an id is missing, and
raises `ValueError` for an unknown scope. Reads the view's `scoped_slot`.

#### Named Scoped-State Accessors { #named-scoped-state-accessors }

`scoped_state_for()` with the scope in the name. Each takes the view's own ids when given none, and returns `{}`
when the entry does not exist or an id is missing:

- `user_scoped_state(user_id=None) -> dict`
- `guild_scoped_state(guild_id=None) -> dict`
- `user_guild_scoped_state(user_id=None, guild_id=None) -> dict`
- `global_scoped_state() -> dict`

Each returns the store's own entry, not a copy: change it through `dispatch_scoped()`.

#### Session Data { #session-data }

- `shared_data` (property, dict): the session's data, shared by every screen of the view's push and pop chain.
  The store's own dict: change it through `update_session()`, since a change made in place reaches no listener
  and no undo step
- `update_session(**data)` *(async)*: merges `data` into the session's data one level deep (a nested dict given
  again replaces the old one) and dispatches `SESSION_UPDATED`, returning the state after it. Before the view's
  send the values wait, and the session opens with them. Once the session has ended, nothing is written. It
  does not redraw the view that calls it

```python
lang = self.shared_data.get("lang", "en")
await self.update_session(lang="fr", difficulty="hard")
```

[Session](../guide/state/session.md) explains it.

#### `set_class_attribute(name, value)` { #set_class_attribute }

<a id="set_class_attributename-value"></a>

Sets a class attribute (`participant_limit`, `instance_policy`, a pattern's labels) on one view, checked as the
class body is, such as a limit taken from a command's argument. It applies from the view's next render, and
`pop()` sets it again on the view it builds. A restored panel reads its class, so for an
override that outlives a restart, take the value as a constructor keyword and set it in `__init__`.
[Changing a Setting for One View](../guide/views/class-settings.md#changing-a-setting-for-one-view) explains it.

Raises `ValueError` for:

- a view's own data (`user_id`, `guild_id`, `allowed_users`)
- an attribute the library reads with no view in hand (`session_continuity`, `persistent_slots`,
  `session_class_key`, a persistent view's `kwargs_schema_version`, and the roles panel's `categories`,
  `*_message`, and `hint_*`)
- a name the class does not have
- a method or property other than `timeout` and `nav_rebuild`

A bad value raises the attribute's own `TypeError` or `ValueError`, and a pattern raises `ValueError` for a value
it has no room to draw when what it draws is already known: a paginator's pages; the button rows of a V1
paginator, tab view, or wizard; a form's fields. A menu, a leaderboard, and a V2 tab view or wizard draw their
content only at a render, so the render refuses the value. A refused value is not kept, so `pop()` does not set it again.

```python
view = LobbyView(context=ctx)
view.set_class_attribute("participant_limit", player_count)
```

---

## The Continue Button { #the-continue-button }

Only an interaction reaches an ephemeral message: the one that sent it, or a later click on it that the view
answered by changing the panel, each for 15 minutes. The view edits through the newest. Shortly before it runs
out, a view that should stay open shows a Continue button, whose click brings the same view back on the same
message. [The Continue Button](../guide/views/ephemeral.md#auto-refresh-for-long-lived-ephemerals) explains it.

Each name here replaced one that still works, with a `DeprecationWarning`: `auto_refresh_ephemeral`,
`refresh_warning_seconds`, `refresh_button_label`, `refresh_button_emoji`, `refresh_button_style`,
`reopen_failure_message`, `build_refresh_button()`, and `on_reopen_failure()`
([Deprecations](../stability.md#deprecations)).

#### `auto_continue_button` *(class attribute)* { #auto_refresh_ephemeral }

<a id="auto_refresh_ephemeral-class-attribute"></a>

Whether an ephemeral view shows the Continue button. `None` (the default) decides at the send from `timeout`: on
for `None` or more than 900 seconds, off for 900 or less. `True` and `False` pin it.

The library never changes the attribute. A view with the button off is timed out `continue_warning_seconds` before its newest interaction runs
out, when its own timeout would come later, so the close still disables its controls.

A `push()` destination left at `None` takes the policy of the view it came from, and a `pop()` destination the one
it had. Each click answered by changing the panel moves the button's arming on. [Turning It On or
Off](../guide/views/ephemeral.md#turning-it-on-or-off) explains it.

| Attribute | Default | What it sets |
|---|---|---|
| `continue_warning_seconds` | `90` | How long before the newest interaction runs out the button arms, or a view with it off times out, in whole seconds: an int of 1 or more, checked when the class is defined |
| `continue_button_label` | `"Continue Session"` | The button's label |
| `continue_button_emoji` | `"🔄"` | The button's emoji |
| `continue_button_style` | `ButtonStyle.primary` | The button's style |

Discord refuses some Unicode symbols as button emoji though they render as text. When it refuses the emoji at
arming, the library arms the button again without it and logs a warning.

#### `build_continue_button()` *(override)* { #build_refresh_button }

<a id="build_refresh_button-override"></a>

Builds the Continue button. The default is a `StatefulButton` from the four attributes above. An override starts from
`super().build_continue_button()`, so the button still runs the Continue, and returns the button itself, which a V2
view wraps in a row. May be `async def`.

The default button's `custom_id` names the view's class, so a click on it after the view is gone is answered
([A Continue With No Panel Behind It](../guide/views/ephemeral.md#a-continue-with-no-panel-behind-it)). A button
given a `custom_id` of its own leaves that click to the bot.

A button that cannot be built or placed is logged as a warning and the panel stays as it was. A class that
defines `_build_refresh_button()` without this method raises `TypeError` when it is defined.
[Changing the Button](../guide/views/ephemeral.md#changing-the-button) shows it.

#### `build_reopen_view(interaction)` *(removed)* { #build_reopen_view }

<a id="build_reopen_viewinteraction-override"></a>

The Continue brings back the view itself, so nothing is built in its place. A class that still defines
`build_reopen_view()` raises `TypeError` when it is defined. Its work moves into `on_load()`, which runs at every
Continue: [What the Panel Keeps](../guide/views/ephemeral.md#what-carries-over) shows it.

#### `on_continue_failure(interaction, error=None)` *(async, override)* { #on_reopen_failure }

<a id="on_reopen_failureinteraction-errornone-async-override"></a>

Runs when the Continue does not bring the panel back. `error` is the exception when `on_load()` or the redraw
raised, or Discord refused the edit, and `None` when no interaction still reaches the message. The Continue button
stays either way. A raise after the redraw reached the message goes to [`on_error()`](#on_error) instead.

The default replies privately with `continue_failure_message`, or sends nothing when it is `None`. May be
`async def` or `def`. When it raises, [`on_error()`](#on_error) replies in its place.
[When the Continue Fails](../guide/views/ephemeral.md#handling-refresh-failures-on_reopen_failure) explains it.

#### `on_session_ended(interaction)` *(async, override)* { #on_session_ended }

<a id="on_session_endedinteraction-async-override"></a>

Runs when someone reaches the view's session after it ended: a modal submitted after the view closed, or a Yes on a
[`with_confirmation`](components.md#with_confirmation) prompt opened from it. The default sends
`session_ended_message` as an ephemeral, or nothing when it is `None`. May be `async def` or `def`, and one that
cannot take `interaction` raises `TypeError` when its class is defined. A raise goes to `on_error()`, and the interaction is
still acknowledged.

A Continue button clicked after its view is gone runs no hook, since no view is left to run it on: the button turns
grey, and `session_ended_message` goes out only while the class keeps this default
([A Continue With No Panel Behind It](../guide/views/ephemeral.md#a-continue-with-no-panel-behind-it)).

---

## Properties { #shared-properties }

- `id` (str): the view's own id, unique per view
- `user_id` (int | None): the owner's id. Assigning takes a `Member`, a `User`, or an object with an `int` `.id`,
  and raises `TypeError` for anything else, a role, server, channel, interaction, or message included. A
  participant made owner stops counting as a participant. On a sent
  view, the instance limit counts it for the new owner from then on, while the session stays the one it opened with,
  and a restored panel keeps the owner it was registered with. Assigned while a push, pop, or `replace()` loads
  the next screen, the new owner goes to that screen too, unless the call passed `user_id=` or the
  screen set its own
- `guild_id` (int | None): the guild's id, `None` outside one. Takes a `Guild` or an id on assignment, as
  `user_id` takes a member, and a sent view is counted for the new guild from then on
- `session_id` (str): the view's session, `<module.QualName>:user_<id>:<8hex>` with an owner and
  `<module.QualName>:<8hex>` without, each open with a suffix of its own unless `session_continuity` is on (then
  `<module.QualName>:user_<id>`, or `<module.QualName>:guild_<id>` with no owner). A
  screen reached by `push()` or `pop()` takes its panel's session. See [Session](../guide/state/session.md)
- `persistence_key` (str): the name the view is saved under, from the constructor or the class body, else the
  view's own `id`, which is new each time the view is built
- `message` (`discord.Message` | None): the message the view is on, or `None` before the send and once a push or pop
  hands the message on
- `state_store` (`StateStore`): the store
- `scoped_state` (dict): the view's entry in its `state_scope`, read each time, and `{}` without a `state_scope`, an
  entry, or an id the scope needs. The store's own entry, not a copy
- `shared_data` (dict): the session's data (see [Session Data](#session-data))
- [`bot`](#bot), [`current_view`](#current_view), [`parent`](#parent), [`participants`](#participants),
  [`nav_depth`](#nav_depth), [`refresh_degraded`](#refresh_degraded), [`timeout`](#timeout)

#### `bot` { #bot }

The `discord.Client` the view was given, or `None`. The library gives a persistent view its bot at every send that
resolves a client and at every restore, before `on_bind()`, and a leaderboard takes one as `bot=`. Any view can be given one by assigning it,
before or after `super().__init__()`. A plain view's send gives it none, since the click's bot is
`interaction.client`.

Assigning anything but a `discord.Client` or `None` raises `TypeError`, so a view that kept something else under
`self.bot` needs another name for it. The library keeps the value in the view's `_bot` and reads it there as the
view's client, so a subclass stores nothing else under `_bot`, and reads and assigns its bot through `self.bot`.
`bot` is `None` until the view is given a client, on every class. A test passes
[`stub_client()`](testing.md#stub_client) or `MagicMock(spec=commands.Bot)`, and a bare `MagicMock()` raises.

```python
class TicketPanel(StatefulLayoutView):
    def __init__(self, *args, bot, **kwargs):
        super().__init__(*args, **kwargs)
        self.bot = bot

    async def on_load(self):
        self.tickets = await self.bot.db.open_tickets(self.guild_id)
```

---

## Class Attributes { #shared-class-attributes }

A class body's values are checked when the class is defined: a wrong type (`owner_only = 1`, `instance_limit =
"3"`) raises `TypeError`, and a value of the right type that is not allowed (`instance_limit = 0`,
`instance_policy = "rejct"`) raises `ValueError`, each naming the class, the attribute, and what it takes. The
check reads what the class declares, a plain mixin listed before the view base included, and costs nothing per
view. [Changing a Setting for One View](../guide/views/class-settings.md#changing-a-setting-for-one-view) sets one on a
single view.

**Who may click** ([Who Can Click](../guide/views/access.md))

- `owner_only` (bool, `True`): only the owner may click. `False` on persistent views and `DisplayLayoutView`
- `allowed_users` (set of ids, `None`): when set, only these people may click and `owner_only` is not read. An
  empty set admits no one, so assign `None` to clear it, and code testing membership checks for `None` first.
  Takes ids or members and keeps a `frozenset`. To add a person, assign a new set
  (`view.allowed_users = view.allowed_users | {member}`). A role, server, channel, interaction, or message raises `TypeError`: to admit a
  role's members, check the role in an `interaction_check()` override
- `required_permissions` (`discord.Permissions`, `None`): permissions a click must also hold once `owner_only` or
  `allowed_users` admits it, read from `interaction.permissions` on each click (none in a direct message). A
  string or other type raises `TypeError` and an empty `discord.Permissions()` raises `ValueError`. See
  [Requiring Permissions](../guide/views/access.md#requiring-permissions)
- `missing_permissions_message` (str or `None`, `"You need {permissions} to use this."`): what the default
  [`on_missing_permissions()`](#on_missing_permissions) sends someone the view admits who lacks
  `required_permissions`. `{permissions}` names only what they lack, in bold, as Discord's role settings name each
  permission ("the **Manage Messages** permission", "the **Timeout Members** permission" for `moderate_members`);
  `None` sends nothing. Another placeholder raises `ValueError` when
  the class is defined or through `set_class_attribute()`
- `unauthorized_message` (str or `None`, `"You cannot interact with this."`): what the default `on_unauthorized()` sends; `None` sends nothing

**How many may exist** ([How Many Can Exist](../guide/views/instances.md))

- `instance_limit` (int, `None`): the most views of the class open at once in one `instance_scope`, or `None` for no
  limit. A scope that names a person counts nothing on a view with no owner, and `"guild"` nothing in a DM; each
  logs a warning
- `instance_scope` (str, `"user_guild"`): whose views count together: `"user"`, `"guild"`, `"user_guild"`, or
  `"global"`
- `instance_policy` (str, `"replace"`): at the limit, `"replace"` closes the oldest and `"reject"` refuses the
  send
- `replace_policy` (str, `"delete"`): what a replaced view's message does: `"delete"` or `"disable"` (frozen)
- `protect_attached` (bool, `True`): a view with another person's participants or attached views is not
  replaced, and with none left to replace the send is refused
- `replaced_message` (str, `None`): a channel notice the default `on_replaced()` sends when a view with
  participants is replaced
- `instance_limit_message` (str, `None`): what the default `on_instance_limit()` sends. `None` or `""` uses
  `InstanceLimitError.default_message`, worded for who the limit counts
- `participant_limit` (int, `None`): the most people a view holds, the owner included
- `participant_limit_message` (str or `None`, `"This session is full."`): what the default `on_participant_limit()` sends; `None` sends nothing
- `auto_register_participants` (bool, `False`): the send registers everyone in `allowed_users`, and if one is
  refused, none is, and the send returns `None` with nothing posted

**Answering clicks** ([Responding to Clicks](../guide/views/responding.md))

- `auto_defer` (bool, `True`): acknowledge a click its callback has not answered by `auto_defer_delay`. With it off:
      - A control with a callback you wrote answers its own clicks. A click that waited for an earlier one, or for a
        push or pop, is still acknowledged `auto_defer_delay` after it was made, unless its callback answered first
      - The library still acknowledges a click on a control it built, one it drops, and one an access check refuses
        (the view's, a control's `owner_only`, or your own `interaction_check()`)
      - A `send()` from a slash command leaves its 3 seconds to the view's `on_load()` and hooks. The library
        acknowledges only its own long waits before the post (an older panel's exit under `"replace"`, a restored
        leaderboard reading its banner back), and the post is then a followup
- `auto_defer_delay` (float, `2.5`): seconds before that acknowledgement, counted from the click as Discord timed
  it, so a click that waited on a busy bot is acknowledged sooner. A value at or past `3.0`, Discord's deadline,
  raises `ValueError`
- `ack_first` (bool, `False`): acknowledge every click before the checks and the callback, for a callback that
  blocks the event loop. Costs the one-request edit, and leaves no first answer for `open_modal()`
- `serialize_interactions` (bool, `True`): the view's clicks, and the modals it opened, run one at a time. Without it, a
  click on a disabled control, on an older render, or a double-click's second click is only acknowledged, with no redraw
- `ephemeral_replies` (bool, `False`): whether [`respond()`](#respond), here and in the modals the view opens, replies
  privately when the call gives no `ephemeral=`
- `error_message` (str or `None`, `"That didn't work because of an error in the bot."`): the default
  `on_error()` embed's text

**Rendering** ([Redrawing](../guide/views/building.md#redrawing))

- `subscribed_actions` (set of str, empty): the action types the view subscribes to, beside an undo or redo of its own
  history. `None` subscribes to every action. Each one runs `on_state_changed()`, so name only the actions that change
  what the view shows
- `refresh_cooldown_ms` (positive int, `None`): the least time between the library's background edits of the view.
  Edits asked for inside the window wait for its end: the content the calls passed ships then, the newest for each
  part of the message, and the view renders once from its state. An edit answering a click on the view ships at
  once, while a `reload()` waits for the window. It paces renders, and is no spam guard: wrap one control in `with_cooldown` for that.
  The rate-limit backoff runs either way
- `edit_timeout` (float, `60.0`): the most seconds one edit may stall before it is cancelled. `None` leaves
  aiohttp's five minutes
- `allowed_mentions` (`discord.AllowedMentions`, `None`): see [`allowed_mentions`](#allowed_mentions)
- `theme` (`Theme`, `None`): the class's theme, read by [`get_theme()`](#get_theme)

**State** ([State](../guide/state/index.md))

- `state_scope` (str, `None`): whose entry `scoped_state` and `dispatch_scoped()` use: `"user"`, `"guild"`,
  `"user_guild"`, or `"global"`. `None` leaves `dispatch_scoped()` needing `scope=`
- `scoped_slot` (str, `None`): the slot under `state["application"]` the view's scoped reads and writes use,
  or `None` for `"scoped"`. A subsystem with its own slot can save it without saving every other subsystem's data,
  and listing `"scoped"` in `persistent_slots` instead raises `ValueError`
- `persistent_slots` (tuple of str, `()`): the slots under `state["application"]` saved across a restart. See
  [Saving Data](../guide/persistence/saving-data.md)
- `enable_undo` (bool, `False`): record the view's changes for `undo()` and `redo()`, which needs `UndoMiddleware`
- `undo_limit` (int, `20`): how many steps the view keeps, or `None` for every one
- `session_continuity` (bool, `False`): one owner's opens of the class share a session while any is open, and
  with no owner, one server's opens do. See
  [One Session Across Opens](../guide/state/session.md#session-continuity)
- `session_class_key` (str, unset): the name the class goes by in session ids, the instance index, and saved
  panels' rows, in place of `module.QualName`. Read from the class's own body, and one on a mixin raises
  `ValueError`. Pin it to the old name when moving or renaming a persistent class. See
  [Keeping the Class Findable](../guide/persistence/panels.md#class-identity-rows-resolve-by-the-name-they-recorded)

**Closing and navigation** ([Lifecycle](../guide/views/lifecycle.md))

- `timeout` (float, `180.0`): see [`timeout`](#timeout)
- `exit_policy` (str, `"disable"`): what an `exit()` with no `delete_message` does: `"disable"` freezes and
  `"delete"` deletes. A view sent to a new message closes the one it left the same way
- `timeout_policy` (str, `"disable"`): what a timeout does to the message: `"disable"` freezes it and
  `"delete"` deletes it
- `auto_back_button` (bool, `False`): show a Back button while the view has somewhere to go back to, kept through
  every redraw. A V1 Back takes row 4, or the first row with room. With no room the view renders without it and
  logs a warning once per class
- `continue_failure_message` (str or `None`, `"Could not continue this session. Try again, or reopen it from the original command."`): what
  the default `on_continue_failure()` sends; `None` sends nothing
- `session_ended_message` (str, `"This session has ended."`): what the default `on_session_ended()` sends, what a
  `with_confirmation` prompt answered after the close shows, and what a Continue clicked after its view is gone
  sends while the class keeps the default `on_session_ended()`, or nothing for `None`
- [`auto_continue_button`](#auto_refresh_ephemeral) and the Continue button's four attributes

#### `timeout` { #timeout }

Seconds from the view's last click or landed edit until it times out, or `None` for never (discord.py's default is
`180`). A value in the class body becomes the constructor's default, as does one assigned to `self.timeout` before
`super().__init__()`, and the constructor keyword wins over both. Assigning it on a running view, or through
`set_class_attribute()`, restarts the count from then, so a shorter value ends the view sooner and `None` or `0`
stops it. A click on a `DynamicPersistentButton` the view drew counts as a click.

A str or a bool raises `TypeError`, NaN or a negative number `ValueError`, wherever it is set. A persistent view
raises `ValueError` for any number but `0`, which it reads as `None` when the view is built. Read it from a view: on the class it is the
property. [Timeout](../guide/views/lifecycle.md#timeout) explains it.

#### `allowed_mentions` { #allowed_mentions }

The mention rules for the view's message, on its send and every edit after: a `discord.AllowedMentions`, or `None`
(the default) for the bot's own rules. A V2 edit sends the rules of the newest render that changed the message.
`LeaderboardLayoutView` sets `AllowedMentions.none()`, since its rows can name people.

`send(allowed_mentions=)` overrides it for one message. Name every field: `discord.AllowedMentions(users=True)`
leaves the others to inherit, which with no client default allows `@everyone` and role pings. It has nothing to do
with `allowed_users`. [Mention Rules](../guide/views/building.md#mention-rules) explains it.

```python
class RosterPanel(StatefulLayoutView):
    allowed_mentions = discord.AllowedMentions.none()  # names render, nobody is pinged
```

---

## V2 Views { #v2-views }

### `StatefulLayoutView` { #statefullayoutview }

The base for a panel built from components, extending `discord.ui.LayoutView`. The view is its message's
content, so `send()` takes no text or embed. [Drawing the Panel](../guide/views/building.md#drawing-the-panel)
explains it.

```python
StatefulLayoutView(*, context=None, interaction=None, **kwargs)
```

- `validate_placement` (bool, `True`): check the tree against Discord's placement rules and size limits before
  every send, `refresh()`, and push or pop edit, raising `ValueError` with the path to the node and a fix. Turn it
  off only while its rules lag a discord.py or Discord change. The checks V1 views get as well (unique ids,
  option values, select bounds, button faces, text caps) still run. [What Is Checked](../guide/components/layout-rules.md#what-is-checked)
  lists the rules, and [Turning the Check Off](../guide/components/layout-rules.md#turning-the-check-off) the cost.

<a id="v2-specific-class-attributes"></a>
<a id="v2-specific-methods"></a>

#### `make_nav_row(*, back=True, exit=True, back_label="Back", exit_label="Exit", back_style=ButtonStyle.secondary, back_emoji="◀", exit_style=ButtonStyle.secondary, exit_emoji=..., delete_message=None, back_custom_id=None, exit_custom_id=None)` { #make_nav_row }

<a id="make_nav_row-backtrue-exittrue-back_labelback-exit_labelexit-back_stylesecondary-back_emoji-exit_stylesecondary-exit_emoji-delete_messagenone-back_custom_idnone-exit_custom_idnone"></a>

Returns one `ActionRow` holding a Back button, an Exit button, or both, as [`make_back_button()`](#make_back_button)
and [`make_exit_button()`](#make_exit_button) build them, with the `back_*` and `exit_*` keywords going to each.
`back=None` adds Back only when there is a screen to go back to. Raises `ValueError` for `exit=False` with `back` set
to `False` or `None`, on every screen.

```python
def build_ui(self):
    self.clear_items()
    self.add_item(card("## Inventory", *self.rows))
    self.add_item(self.make_nav_row())
```

#### `clear_row(row)` { #clear_row }

<a id="clear_rowrow"></a>

Does nothing on a `StatefulLayoutView`, which lays out by tree rather than rows.

---

### `DisplayLayoutView` { #displaylayoutview }

```python
DisplayLayoutView(*, context=None, interaction=None, container, **kwargs)
```

Sends a card without a subclass, for a one-off reply. `owner_only` is `False`, since a card is usually public.
[One-Off Cards](../guide/views/building.md#one-off-cards) explains it.

- `container`: what the view shows: a component, text (shown in a card), or a list of them. Reading
  `view.container` gives it back (text as its card), and assigning it changes what the next `redraw()` shows
- `context` also takes a channel or a user to post to

Raises `TypeError` for anything else, such as an embed, and for a `container` set in the class body, and
`ValueError` for nothing to show.

A card with nothing to click closes at its `timeout` without an edit. With `timeout=None` it closes 15 minutes
after its last edit, and a private one never shows the Continue button. A subclass, or a card attached to another
view, keeps the timeout it declares.

```python
from cascadeui import DisplayLayoutView

view = DisplayLayoutView(context=ctx, container=card("Done!"))
await view.send(ephemeral=True)
```

---

### `PersistentLayoutView` { #persistentlayoutview }

```python
PersistentLayoutView(*, persistence_key, **kwargs)
```

A `StatefulLayoutView` that comes back after a restart, re-attached to its message.
[Panels That Survive Restarts](../guide/persistence/panels.md) explains it.

- `persistence_key` (str): the name the panel is saved under. One set in the class body is the default and the
  constructor's wins. A key missing or empty raises `ValueError`, one that is not a str `TypeError`, a class body's
  when the class is defined
- `owner_only` is `False` by default, and the panel never times out: a `timeout` number other than `0` raises
  `ValueError`, and `0` reads as `None`
- Every control needs an explicit `custom_id`, checked at the send and by `validate()`
- `send(ephemeral=True)` raises `ValueError`, since an ephemeral message cannot be re-attached
- A send under a key another panel holds retires that panel and any view it pushed onto its message, or cleans up
  a message left from before a restart, unless `retire_previous_on_send` is `False`
- `exit()` also removes the panel's saved registration, while the panel still owns it
- `retire_previous_on_send` (bool, `True`): `False` leaves the previous panel for the bot to retire. See
  [Posting Again Under Its Key](../guide/persistence/panels.md#replacing-a-panel-under-its-own-key)
- `kwargs_schema_version` (int, `1`): the version of the constructor keywords a saved panel was stored with. Bump
  it and register a migrator when `__init__` changes. See
  [Changing a Panel's Arguments](../guide/persistence/maintenance.md#kwargs-migrations-for-persistentview-subclasses)

<a id="methods_2"></a>
<a id="methods_3"></a>

#### `on_bind(bot)` *(async, override)* { #on_bind }

<a id="on_bindbot-override"></a>

Supplies what the panel needs at run time and cannot save, such as a database pool, from `bot`: at the send, with
the client the send resolves, and at a restore, before `on_restore()`. The view's `bot` is already set.

Call `super().on_bind(bot)` first, since a pattern binds its own there. The default does nothing. [Dependencies
Through on_bind](../guide/persistence/panels.md#runtime-dependencies-via-on_bind) explains it.

#### `on_restore(bot)` *(async, override)* { #on_restore }

<a id="on_restorebot-override"></a>
<a id="on_restorebot-override_1"></a>

Runs after the panel is restored onto its message: at startup, after `reattach()`, and when the unreachable
sweep finds its message again, so it can run while the bot is up. It runs once `bot.wait_until_ready()` returns,
so the cache is warm, and after the panel already answers clicks. `exit()` here closes the panel and retires its
registration.

A restore runs no `on_load()`, so a panel that loads its data there calls `await self.reload()` here, which also draws it. [What a Restart Does](../guide/persistence/panels.md#what-a-restart-does) explains it.

---

## V1 Views { #v1-views-classic }

### `StatefulView` { #statefulview }

The base for a panel built from an embed and rows of buttons, extending `discord.ui.View`.

```python
StatefulView(*, context=None, interaction=None, **kwargs)
```

<a id="v1-specific-methods"></a>

#### `send(content=None, *, embed=None, embeds=None, file=None, files=None, allowed_mentions=None, ephemeral=False)` *(async)* { #sendcontentnone-embednone-embedsnone-filenone-filesnone-allowed_mentionsnone-ephemeralfalse }

The [shared `send()`](#send), plus the message's text and embeds.

The dict `build_ui()` returns fills the fields the call leaves out: `content=` shows above the view's embed, and
`embed=` or `embeds=` takes its embeds' place (`embeds=[]` sends the text alone). A send given none of them takes
`nav_rebuild`'s dict when `build_ui()` gives no content, and one given content and an embed runs no `build_ui()`.

The dict's `allowed_mentions` go with its `content` unless `allowed_mentions=` is passed. Raises `TypeError` for a
key in either dict a letter or two off one an edit takes (`"contnet"`), and for a key in `build_ui()`'s dict that
`refresh()` refuses, since every redraw sends it. The V1 patterns send their first page, tab, step, or card the same
way. [Sending a View](../guide/views/building.md#sending) explains it.

<a id="add_itemitem_1"></a>

#### `clear_row(row)` { #clear_rowrow-int }

Removes every component on `row`, to rebuild one row.

---

### `PersistentView` { #persistentview }

```python
PersistentView(*, persistence_key, **kwargs)
```

A `StatefulView` that comes back after a restart. It takes and does what
[`PersistentLayoutView`](#persistentlayoutview) does, `on_bind()` and `on_restore()` included.
