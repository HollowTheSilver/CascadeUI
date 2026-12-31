# Navigation

A panel can lead to other screens and back on the same message: [`push()`](../../api/views.md#push) opens a screen, [`pop()`](../../api/views.md#pop) returns to the
one before it, and [`replace()`](../../api/views.md#replace) swaps the panel for a new message. This page covers the stack of screens, what a
screen gets back when you return to it, and the rules while a navigation is running.

## Opening a Screen and Going Back { #navigation-stack }

```python
import discord

from cascadeui import StatefulLayoutView, action_section, card, divider, key_value


class HubView(StatefulLayoutView):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.add_item(
            card(
                "## Server Hub",
                "Everything this bot runs for the server.",
                divider(),
                action_section(
                    "**Settings**\nPrefix, language, and alerts",
                    label="Open",
                    callback=self.open_settings,
                ),
            )
        )

    async def open_settings(self, interaction: discord.Interaction):
        await self.push(SettingsView, interaction)  # (1)!


class SettingsView(StatefulLayoutView):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.add_item(
            card("## Settings", key_value({"Prefix": "!", "Language": "English", "Alerts": "On"}))
        )
        self.add_item(self.make_nav_row())  # (2)!
```

1. Builds a `SettingsView` and edits the message to show it, as the answer to the click.
2. [`make_nav_row()`](../../api/views.md#make_nav_row) comes with every V2 view: a Back button and an Exit button.
   Back calls `pop()`.

![Animation: the page's hub on one message. Kael clicks Open and push(SettingsView) edits the message to the Settings screen, while the hub's card moves to the navigation stack and becomes an entry: HubView, its class and keywords; nav_depth reads 1. Kael clicks Back and pop() builds a new HubView from that entry: its card returns to the message, and the stack is empty again.](../../assets/guide/views/navigation/push-pop.svg)

- **[`push(view_class, interaction, **kwargs)`](../../api/views.md#pushview_or_class-interaction-rebuildnone-kwargs)**
  builds the new screen with the keywords you pass, puts the current screen on the stack, and edits the
  message to show the new one.
- **[`pop(interaction)`](../../api/views.md#popinteraction-rebuildnone)** rebuilds the previous screen and edits the
  message back to it. It returns `None` when nothing is below. `result=` hands the screen below a
  value ([Handing a Result Back](#handing-a-result-back)).
- **[`replace()`](#push-vs-replace)** swaps the panel for a new message, with no way back.

`push()` and `pop()` build the screen with your keywords and the library's own (`interaction`, `user_id`, `guild_id`,
`session_id`, `state_store`), so a screen's `__init__` takes `**kwargs` and passes them to `super().__init__()`, as both
classes above do. An `__init__` without `**kwargs` is refused before anything changes, with `TypeError: <Class>.__init__
cannot take the keywords push() builds it with` (see
[Troubleshooting](../troubleshooting.md#init-cannot-take-the-keywords)).

The screens of one stack share a session, so [session data](../state/session.md) reaches all of them, and the
instance limit counts them as one panel (see [How Many Can Exist](instances.md#screens-reached-by-push)).
They share the panel's owner too. A panel posted to a channel has none, so neither do the screens it pushes,
and who may click each follows its own class. A screen about the person who clicked names them:
`push(MyStats, interaction, user_id=interaction.user.id)`.

[`nav_depth`](../../api/views.md#nav_depth) says how many screens sit below this one: `0` on a view that was sent, `1` on the first push.

### One View Owns the Message { #one-view-owns-the-message }

`push()` and `pop()` return the view now on the panel. Carry on with that one: once the edit lands, the
message belongs to it.

- The old view's `message` reads `None`, and its tasks are cancelled. A task of its own that made the call
  carries on as the new view's.
- `push()`, `pop()`, or `replace()` on the old view raises `RuntimeError`, and its [`exit()`](../../api/views.md#exit) does
  nothing but log a warning naming `current_view`.
- Code that kept a reference to the panel reaches the screen now on it through
  [`current_view`](../../api/views.md#current_view).
- An owner, guild, or participant set on the old view while the new screen loads goes to the new screen,
  unless the call passed its own `user_id=` or the new screen set its own.

## What the Screen Shows { #the-rebuild-callback }

The new screen's [`on_load()`](../../api/views.md#on_load) runs before the edit, on every push and pop. A screen that loads data loads it
each time it is shown, and Back shows the parent with fresh data (see [Loading Data](building.md#loading-data)).
A screen that draws itself in `__init__` or `on_load()` needs nothing more.

For setup that is not loading data, pass `rebuild=`, a function the library calls with the new view after its
`on_load()` and before the edit. A view set up the same way every time names its own as [`nav_rebuild`](../../api/views.md#nav_rebuild), which
runs on every push and pop to it, Back included. When both are given, `rebuild=` runs first, so `nav_rebuild`
reads what it set up, and a keyword the `rebuild=` dict returns replaces the same keyword from `nav_rebuild`. Either can be a plain function
or `async def`.

A [`StatefulView`](../../api/views.md#statefulview) keeps its content in its embed, outside its components, so its edit needs the embed too.
`nav_rebuild` returns the keywords the edit sends with the view:

```python
from cascadeui import StatefulView


class SettingsView(StatefulView):
    nav_rebuild = staticmethod(lambda v: {"embed": v.build_embed()})  # (1)!

    def build_embed(self):
        return discord.Embed(title="Settings")
```

1. The V1 patterns ([`PaginatedView`](../../api/patterns.md#paginatedview), [`TabView`](../../api/patterns.md#tabview), [`WizardView`](../../api/patterns.md#wizardview), [`FormView`](../../api/patterns.md#formview), [`MenuView`](../../api/patterns.md#menuview)) set their own.

A `StatefulView` with no `nav_rebuild` sends the dict its [`build_ui()`](../../api/views.md#build_ui) returns, as its first [`send()`](../../api/views.md#send) does.

Each screen shows only its own content, never the previous screen's. When a screen's content leaves out a field (the
text above an embed, or the embed under a text page), that field shows what the view's `send()` was given, or nothing. A
header passed as `send(content=...)` comes back when Back returns to the view. The exception is a `StatefulView` that
names no content at all (no `build_ui()` dict and no `nav_rebuild`): it leaves the message's text and embed as they
were, as a discord.py edit of the view alone does.

[`on_return()`](../../api/views.md#on_return), `on_load()`, and the rebuild hooks run inside the navigation, so they cannot start another one: `push()`,
`pop()`, `replace()`, `exit()`, [`reload()`](../../api/views.md#reload), and [`load()`](../../api/views.md#load) called from there raise `RuntimeError`. Decide where to
go before navigating, and pass anything the load reads as a constructor keyword.

## What Comes Back on pop() { #what-a-pop-restores-and-what-it-does-not }

`pop()` does not hand back the view you left. It builds a new one from the keywords the first was built with,
then runs its `on_load()` again. The data is fresh and the keywords are intact, but anything the view picked
since it was built starts over from its default:

```python
class PolicyView(StatefulLayoutView):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.severity = "high"  # (1)!
```

1. Not a keyword. Someone picks "low", opens another screen, and clicks Back: the rebuilt view shows "high".

An error raised while `pop()` rebuilds the view carries a note saying so, which names `on_load()` and
`get_nav_state()`. From Python 3.11 it prints with the traceback; on 3.10 it is logged once per class.

Name what should come back in [`get_nav_state()`](../../api/views.md#get_nav_state). The library hands it to [`restore_nav_state()`](../../api/views.md#restore_nav_state) on the rebuilt
view, before its `on_load()`, so the load reads the restored value:

```python
def get_nav_state(self):
    return {"severity": self.severity}


def restore_nav_state(self, state):
    self.severity = state.get("severity", self.severity)
```

The mapping stays in memory with the stack and is never saved, so it can hold any object. Read every key as
optional.

| What should come back | Where it goes |
|---|---|
| Something this view picked: a page, a tab, a level | `get_nav_state()` and `restore_nav_state()` |
| Something the screen you left chose | `pop(result=...)` and `on_return()`, below |
| Something several screens read | [Session data](../state/session.md), which outlives every screen of the stack |
| Setup that is not data | `rebuild=` or `nav_rebuild` |

<a id="combining-patterns-with-navigation"></a>The patterns bring their own place back: a paginated view
returns on the page the person left, tabs on the open tab, a wizard on its step, and a form with what was typed.
The page of a [`PaginatedRegion`](../../api/components.md#paginatedregion) and the state of a [`Collapsible`](../../api/components.md#collapsible) belong to the view that built them, which
decides whether a return resumes or starts fresh. When `get_nav_state()` names neither, they come back as a fresh
open shows them: a region on its first page. Name them to bring them back:

```python
def get_nav_state(self):
    return {"page": self.pager.page}


def restore_nav_state(self, state):
    self.pager.set_page(state.get("page", 0))
```

### Handing a Result Back { #handing-a-result-back }

A screen where someone chooses something passes the choice back with `pop(result=...)`. The view below gets it
in [`on_return()`](../../api/views.md#on_return), after `restore_nav_state()` and before its `on_load()`, so the
load can draw with it:

![Clicking Change Tier calls push(): the profile's keywords and its tier go on the navigation stack and the same message shows the picker. Clicking Pro calls pop(result="pro"): a new ProfileView is built from that entry, on_return("pro") sets its tier, then build_ui() draws it, and the message shows Tier: Pro](../../assets/guide/views/navigation/handing-back.svg)

```python
from cascadeui import StatefulLayoutView, action_section, card, choice_row, divider, key_value

PERKS = {"free": "5 saved panels", "pro": "Unlimited panels and priority support"}


class TierPicker(StatefulLayoutView):
    def __init__(self, current, **kwargs):
        super().__init__(**kwargs)
        self.add_item(
            card(
                "## Choose a Tier",
                f"Pro includes {PERKS['pro'].lower()}.",
                choice_row(
                    {"Free": "free", "Pro": "pro"}, selected=current, on_select=self.pick
                ),  # (1)!
            )
        )
        self.add_item(self.make_nav_row())

    async def pick(self, interaction, tier):
        await self.pop(interaction, result=tier)


class ProfileView(StatefulLayoutView):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.tier = "free"

    async def on_return(self, result):
        self.tier = result

    def get_nav_state(self):  # (2)!
        return {"tier": self.tier}

    def restore_nav_state(self, state):
        self.tier = state.get("tier", self.tier)

    def build_ui(self):
        self.clear_items()
        self.add_item(
            card(
                "## Profile",
                key_value({"Tier": self.tier.title(), "Includes": PERKS[self.tier]}),
                divider(),
                action_section("Pick another tier", label="Change Tier", callback=self.change_tier),
            )
        )

    async def change_tier(self, interaction):
        await self.push(TierPicker, interaction, current=self.tier)  # (3)!
```

1. `choice_row()` passes the picked option's value to its callback as a second argument, and `selected=` marks
   the current tier as picked. A button's callback takes the interaction alone.
2. `pop()` rebuilds this view on every return, so a value `on_return()` sets lasts only until the next return.
   Naming it here keeps it.
3. A keyword of your own reaches the new screen's `__init__`, beside the ones the library passes.

`on_return()` runs only when `pop()` is given `result=`, so the Back button leaves the tier as
`restore_nav_state()` brought it back. `pop(result=None)` still calls it, for a screen that hands back "nothing
chosen".

The library holds the result for that one pop only. A value meant for a single draw, such as a "Deleted" notice,
is cleared where `build_ui()` reads it, because `build_ui()` also runs on every redraw.
[v2_db_navigation.py](../../examples.md#v2_db_navigationpy) does this.

## Back Buttons { #auto-back-button }

There are three ways to give a screen a Back button:

- **[`make_nav_row()`](../../api/views.md#make_nav_row-backtrue-exittrue-back_labelback-exit_labelexit-back_stylesecondary-back_emoji-exit_stylesecondary-exit_emoji-delete_messagenone-back_custom_idnone-exit_custom_idnone)** returns a row with Back and Exit, as in the
  first example. `back=False` or `exit=False` leaves one out, and `back_label`, `back_emoji`, and `back_style`
  (with their `exit_` matches) change the buttons. [`StatefulLayoutView`](../../api/views.md#statefullayoutview) only.
- **[`make_back_button()`](../../api/views.md#make_back_buttonlabelback-stylebuttonstylesecondary-emoji-custom_idnone-rownone)**
  returns a Back button alone, to place in a row of your own.
- **`auto_back_button = True`** adds a Back button whenever the view has somewhere to go back to, a `pop()`
  that returns to it included, and keeps it through every redraw. A V1 Back goes on row 4, or the first row
  with room. A view with no room left draws without it and logs a warning once per class.

A Back button with nothing below it shows disabled, and a click on it does nothing.

### Leaving Back Out { #knowing-whether-back-belongs }

A screen that is sometimes pushed and sometimes opened by its own command can leave Back out when there is
nowhere to go back to:

```python
def build_ui(self):
    self.clear_items()
    self.add_item(card("## Settings"))
    self.add_item(self.make_nav_row(back=None))
```

Build the row in `build_ui()`, as here. A pushed view does not know what is below it until after its `__init__`.

## Pushing a View You Built { #pushing-pre-constructed-instances }

`push()` and `replace()` also take a view you built, for the views a classmethod builds:
[`from_data()`](../patterns/paginated.md#from_data-classmethod), which you await, or [`from_cursor()`](../../api/patterns.md#from_cursor), which you
call without awaiting.

```python
async def open_inventory(self, interaction: discord.Interaction):
    inventory = await InventoryView.from_data(
        items=ITEMS, per_page=10, formatter=format_page, interaction=interaction
    )
    await self.push(inventory, interaction)
```

The view goes as it is, so keywords passed beside it raise `TypeError`. A view goes on one message only: one
already sent, pushed, or closed raises `RuntimeError`, so build a new one each time.

## Replacing the Panel { #push-vs-replace }

`replace()` closes the current view and starts a new panel on a new message, with no way back. The new view has
no message yet, so send it:

```python
async def finish_setup(self, interaction: discord.Interaction):
    dashboard = await self.replace(DashboardView, interaction)
    await dashboard.send()
```

The current view closes as its `exit()` would, by its [`exit_policy`](lifecycle.md#closing-a-view). If the swap
fails, the current view keeps working.

| | `push()` | `replace()` |
|---|---|---|
| Message | The same one, edited | A new one, which you send |
| The current view | Its class and keywords wait on the stack for `pop()` | Closes, as its `exit()` would |
| Back | Yes | No |
| Session | Shared | Shared |
| Between `StatefulView` and `StatefulLayoutView` | Not allowed | Allowed |

### Between the Two Kinds of View { #v1-and-v2-views-cannot-pushpop-between-each-other }

`push()` and `pop()` between a `StatefulView` and a `StatefulLayoutView` raise `TypeError`. They keep one
message, and Discord does not let a message sent as a component layout go back to embeds, which a `pop()` would
need. `replace()` sends a new message, so it can move between the two.

## While a Navigation Runs { #how-it-works }

Only the navigation edits the message while it runs.

![Diagram: push(SettingsView) while its edit is on the way. Until it lands, HubView keeps the message and its tasks and holds any render asked of it, and SettingsView renders nothing. If the edit lands, SettingsView owns the message and HubView's tasks are cancelled. If it fails, or Discord refuses the new screen, HubView stays and shows what it held.](../../assets/guide/views/navigation/while-running.svg)

- The current view stays live until the edit lands. If the edit fails, it stays on the message with its tasks
  running and shows anything it was asked to render meanwhile. `push()` still returns the new view, and pushing
  from it or sending it raises `RuntimeError`. When Discord refused the new view's contents (an embed
  description past 4096 characters, for one), `push()` raises Discord's error instead, once the current view has the message back, so a
  click gets the [`on_error()`](../../api/views.md#on_error) reply.
- A screen only this person could use, whose `required_permissions` they lack, is not opened
  ([Requiring Permissions](access.md#requiring-permissions)). `push()` returns it as it returns one whose edit
  failed, and `self.current_view is self` says the panel stayed.
- The new view renders nothing until its edit lands.
- A click that reaches a view after it moved on or closed, such as a second click on Back, is acknowledged and
  dropped. `exit()`, a timeout, or a parent closing its children waits for the navigation to finish.
- A view that has closed cannot navigate: `push()` or `pop()` after `exit()`, a timeout, or [`stop()`](../../api/views.md#stop) raises
  `RuntimeError`.

??? note "Less common cases"
    **During a send.** A click can reach a view as soon as its message is posted, while `send()` is still
    finishing, and a push or pop then waits for the send. From inside the send itself (the view's `on_load()`,
    [`seed_initial_state()`](../../api/views.md#seed_initial_state), or another hook the send runs), `push()` and `pop()` raise `RuntimeError`: the view
    has no message to hand over yet.

    **With no click to answer.** A push or pop from a background task, or on a view sent to a channel, loads
    the new screen and edits the message through the channel.

    **On a persistent panel.** A screen pushed onto a persistent panel returns to the panel when it times out,
    unless it defines its own [`on_timeout()`](../../api/views.md#on_timeout). See [Timeout](lifecycle.md#timeout).

## Screens That Load From a Database { #navigating-database-backed-views }

A screen that shows rows from a database loads them in `on_load()`, so every push and pop reads them fresh:

```python
class TaskListView(StatefulLayoutView):
    def __init__(self, *, db, **kwargs):
        super().__init__(**kwargs)
        self.db = db  # (1)!
        self.rows = []

    async def on_load(self):
        self.rows = await self.db.list_tasks(self.user_id)

    def build_ui(self):
        self.clear_items()
        lines = "\n".join(f"- {row['title']}" for row in self.rows) or "No tasks yet."
        self.add_item(card("## Tasks", lines))
        self.add_item(self.make_nav_row())
```

1. A keyword of your own: `pop()` rebuilds the view from its keywords, so the handle comes back with it.

The parent passes the handle on:

```python
async def open_tasks(self, interaction: discord.Interaction):
    await self.push(TaskListView, interaction, db=self.db)
```

Back rebuilds the parent, whose `on_load()` reads its own data again before the message changes. For
`reload()`, `load()`, and the names a keyword must not use, see [Loading Data](building.md#loading-data).
[`examples/v2_db_navigation.py`](https://github.com/HollowTheSilver/CascadeUI/tree/main/examples/v2_db_navigation.py)
is a runnable cog.

## Related

- [Building and Sending](building.md): drawing a screen, and `on_load()`.
- [Lifecycle and Closing](lifecycle.md): closing a view, and the views attached to it.
- [How Many Can Exist](instances.md#screens-reached-by-push): how a pushed screen counts.
- [Session Data](../state/session.md): data the screens of one stack share.
