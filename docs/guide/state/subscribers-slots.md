# Subscribers and Slots

A view subscribes to actions, from any panel in any server, and redraws only when the values it shows have changed. This
page covers choosing both, the same notifications for code that is not a view, and slots, the named places under
`state["application"]` where reducers keep their data.

![Animation: Kael's counter in server 22 shows 5. Three actions arrive in turn. GREETING_SET is not in the view's subscribed_actions, so nothing runs. COUNT_ADDED for server 22 makes the count 6: state_selector() returns 6, on_state_changed() runs, and the panel redraws to show 6. COUNT_ADDED for server 33 is listed too, but state_selector() still returns 6, so nothing runs.](../../assets/guide/state/subscribers-slots/hears.svg)

## What a View Hears { #subscribers }

The counter on [Store, Actions, and Reducers](store.md#a-counter-every-panel-shares) declares both:

```python
from cascadeui import StatefulLayoutView, read_slot


class CounterView(StatefulLayoutView):
    subscribed_actions = {"COUNT_ADDED"}  # (1)!

    def state_selector(self, state):  # (2)!
        return read_slot(state, "counts", str(self.guild_id), default=0)
```

1. The actions the view subscribes to. Every `COUNT_ADDED`, from any server, reaches every `CounterView`.
2. What the panel shows: this server's count. The view redraws only when it changes.

Kael's counter is in server 22 and shows 5. Three actions arrive:

- `GREETING_SET` is not in [`subscribed_actions`](../../api/views.md#shared-class-attributes), so nothing runs.
- `COUNT_ADDED` for server 22 makes it 6. [`state_selector()`](../../api/views.md#state_selector) returns 6, so the view's [`on_state_changed()`](../../api/views.md#on_state_changed) runs,
  and by default it calls [`redraw()`](../../api/views.md#redraw): [`build_ui()`](../../api/views.md#build_ui), then [`refresh()`](../../api/views.md#refresh).
- `COUNT_ADDED` for server 33 reaches it too, but `state_selector()` still returns 6, so nothing runs.

`subscribed_actions` is empty by default, so a view gets only an undo or redo of its own history. Subscribing to a type
also brings any undo of a step that holds it (see [Undo and Redo](undo.md)). With `subscribed_actions = None` a view
subscribes to every action, the library's own included, so every other view's send and close runs its
`on_state_changed()` too. [`set_class_attribute()`](../views/class-settings.md#changing-a-setting-for-one-view) changes
the list for one view.

A view gets only the exact types it names. A named type that no reducer or hook handles and nothing has
dispatched, but that is close to one that is, logs a WARNING once, when the first view listing it is built:

```text
CounterView.subscribed_actions names 'COUNT_ADED', which no reducer or hook handles and nothing has dispatched. Did you mean 'COUNT_ADDED'? An action matches only the exact type named.
```

A type that resembles nothing known passes without a word, since code that has not run yet may dispatch it.

## Selectors { #selectors }

After each action a view gets, the library calls `state_selector()` with the store's state and compares what it
returns with what it returned last time, using `==`. When the two are equal, nothing runs. Return what the panel
shows and nothing more: a change to anything else in the return value redraws the panel for nothing.

- With no `state_selector()`, every action the view lists redraws it.
- A view with a `state_selector()`, nothing in `subscribed_actions`, and `enable_undo` off never calls it, and a
  warning naming the view is logged when it is first shown.
- The first action a view gets runs `on_state_changed()` even when nothing changed, and a redraw that comes out the same
  as the panel on screen sends no edit. A view subscribed to its own send's actions (`subscribed_actions = None`, or a
  list naming [`VIEW_CREATED`](../../api/actions.md#view_created) or
  [`SESSION_CREATED`](../../api/actions.md#session_created)) gets them during the send, so after it only a changed
  selection redraws.
- The next action also runs `on_state_changed()`, changed or not, when the panel may show an older value: after a redraw
  that failed (at most once every 5 seconds), and after the value changed while the panel loaded or drew. A handler that
  does more than draw can therefore do it again after it fails.
- Panels whose value changed redraw first, ahead of those getting their first action or trying a failed redraw again.
- An edit Discord refuses on every try, as in a channel the bot can no longer see, is tried again only when the value
  changes.
- The view's theme is compared along with the selection, so a view whose [`get_theme()` follows the
  state](../theming.md#dynamic-themes) redraws when its theme changes, at the next action it gets.

Read the state from the argument. A view has no `self.state`: a selector that reads it raises `AttributeError`,
which the store logs once as an ERROR with its traceback, and until the selector stops raising, every action the view lists
redraws it.

## Code That Is Not a View { #outside-a-view }

[`store.subscribe()`](../../api/store.md#subscribesubscriber_id-callback-action_filternone-selectornone) gives any
code the same notifications. A cog that announces every hundredth count in a server:

```python
from discord.ext import commands

from cascadeui import get_store, read_slot


class Milestones(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        get_store().subscribe("milestones", self.check, action_filter={"COUNT_ADDED"})  # (1)!

    def cog_unload(self):
        get_store().unsubscribe("milestones")  # (2)!

    async def check(self, state, action):  # (3)!
        guild_id = action["payload"]["guild_id"]
        count = read_slot(state, "counts", str(guild_id), default=0)
        guild = self.bot.get_guild(guild_id)
        if count % 100 == 0 and guild and guild.system_channel:
            await guild.system_channel.send(f"This server just reached {count}!")
```

1. `check` runs after every `COUNT_ADDED`, from any server. Leave out `action_filter=` to get every action.
2. A subscriber lasts until it is removed. Subscribing again under the same id replaces it.
3. Called with the store's state just after the action, and the action. A plain `def` works too.

- The callback runs as a task of its own, so a slow one holds up no click. The task can start before
  [`dispatch()`](../../api/views.md#dispatch) returns, wherever the dispatch waits (the clicked view's own redraw, a hook that awaits). One that
  raises is logged at ERROR with its traceback, and the others still run.
- `state` is the state just after this action, even when later actions have landed by the time the callback
  runs.
- `selector=` takes its first value when you subscribe, so the callback runs only once the selection changes
  from it. A view's `state_selector()` takes none, which is why a view's first action redraws it (see
  [Selectors](#selectors)).
- An [`UNDO`](../../api/actions.md#undo) or [`REDO`](../../api/actions.md#redo) reaches a subscriber whose filter names a type of an action the step takes back (see
  [Who Redraws After an Undo](undo.md#who-redraws)). Actions dispatched inside a
  [batch](batching.md#action-batching) arrive as one [`BATCH_COMPLETE`](../../api/actions.md#batch_complete) holding all of them, when the filter names
  any of their types.
- `subscribe()` raises `TypeError` for a callback that cannot take `(state, action)` or a selector that cannot
  take `(state)`, and `ValueError` for a view's id: a view subscribes itself, and unsubscribes when it closes,
  by [`exit()`](../../api/views.md#exit) or a timeout.
- A filter type that looks like a misspelling logs the WARNING a view's list does.

## When Changes Arrive Together { #concurrent-updates }

A view redraws one change at a time. Actions that reach it before its next run has started share that run, and actions
it gets while `on_state_changed()` runs fold into one more run once it ends, which is passed the store's state as it is
then. A redraw that waits on a database call falls behind by one run at most, and two people clicking at once never
build the panel at the same time.

![Timeline: on_state_changed() awaits a 1-second database call. The first COUNT_ADDED starts a run that reads 5. Three more arrive while it runs and start no run of their own. When the first run ends, one more run starts and reads 8.](../../assets/guide/state/subscribers-slots/burst.svg)

Four `COUNT_ADDED` gave two runs here, so count from the state, never from the number of runs.

A click that lands while the panel is being rebuilt still reaches the view: the buttons on screen go on working
until the new edit lands.

Views other than the one that dispatched redraw a few at a time: at most two for the panels of one channel (a
private panel counts alone) and 32 in all, the channels taking turns, since Discord paces a channel's edits anyway. A broadcast
to thousands of panels then lands at Discord's pace without edits timing out, and a quiet channel's panel does not
wait behind a busy one.

![Timeline: one change reaches eight panels, and each edit takes half a second. In #lobby, with six panels, two redraw at a time: panels 1 and 2, then 3 and 4, then 5 and 6, done after 1.5 seconds. The one panel in #arena and Kael's private panel redraw at once and are done after half a second.](../../assets/guide/state/subscribers-slots/channels.svg)

A redraw still waiting for its turn draws the newest state when it starts, and keeps content a later
`refresh()` set on that panel.

The cost falls on a slow `on_state_changed()`: one that awaits a long call holds one of its channel's two
turns, and two of them hold up the rest of that channel. Fetch data that many panels show once, and keep it in the store. A redraw that
has run for 30 seconds gives up its turn and goes on running, and a WARNING names its class.

Closing a panel never waits for that turn. When Discord's edge blocks the bot outright (a 429 discord.py does not
retry itself), these redraws all wait for the block to end rather than each trying and failing.

## Application Slots { #application-slots }

A slot is a named place under `state["application"]` where reducers keep their data: the counter's counts sit in
the `"counts"` slot. Give each feature a name of its own, since code that uses the same name shares the slot. Three
helpers read and write slots:

| Helper | Use it in | What it does |
|---|---|---|
| [`access_slot(state, name, key)`](../../api/store.md#access_slot) | Reducers and [`seed_initial_state()`](../../api/views.md#await-seed_initial_statestate-override) | Returns `application[name][key]` to change in place, creating the slot and the entry as empty dicts when they are missing. With no key, it returns the slot. |
| [`read_slot(state, name, *path, default=None)`](../../api/store.md#read_slot) | Selectors, `@computed` functions, `build_ui()` | Walks `application[name]` along the path and returns what it finds, or `default` when any step is missing. It changes nothing. |
| [`slot_property(name, slot=, key=, default=)`](../../api/store.md#slot_property) | A view's class body | A read-only attribute that reads `application[slot][key(view)][name]` from the store each time it is read. |

Per-player wins, kept in a `"stats"` slot:

```python
from cascadeui import (
    StatefulLayoutView, access_slot, card, cascade_reducer, read_slot, slot_property,
)


@cascade_reducer("MATCH_WON")
def record_win(action, state):
    player = access_slot(state, "stats", str(action["payload"]["user_id"]))  # (1)!
    player["wins"] = player.get("wins", 0) + 1
    return state


class StatsView(StatefulLayoutView):
    subscribed_actions = {"MATCH_WON"}
    wins = slot_property("wins", slot="stats", key=lambda view: str(view.user_id), default=0)  # (2)!

    def state_selector(self, state):
        return read_slot(state, "stats", str(self.user_id), "wins", default=0)  # (3)!

    def build_ui(self):
        self.clear_items()
        self.add_item(card(f"Wins: **{self.wins}**"))
```

1. `state["application"]["stats"]["<user id>"]`, created as `{}` the first time. The reducer's state is its own
   copy, so changing this entry changes the state the store keeps. The key is a string so the slot can be saved
   ([below](#persistent-slots)).
2. Reads `state["application"]["stats"][key]["wins"]` from the store each time `self.wins` is read, or 0 when any
   part is missing. `key` is called with the view.
3. The same value, read from the state the selector is given.

![The application part of the state: the counts slot, and a stats slot holding "42" with wins: 3. access_slot(state, "stats", "42") returns the "42" entry to change. read_slot(state, "stats", "42", "wins", default=0) and the slot_property wins both read 3. read_slot(state, "stats", "42", "wins", 0), with the default passed by position, looks for a key 0 under the 3 and returns None.](../../assets/guide/state/subscribers-slots/helpers.svg)

`access_slot(..., default_factory=list)` creates a missing entry with what the function returns in place of
`{}`. For a path deeper than slot, key, and field, write a property that calls `read_slot()`:

```python
class PlayerCard(StatefulLayoutView):
    @property
    def combat_wins(self):
        return read_slot(self.state_store.state, "stats", str(self.user_id), "combat", "wins", default=0)
```

Three mistakes the helpers catch, and one they cannot:

- `access_slot()` with a key, on a slot that holds something other than a dict, raises `TypeError` naming the
  slot. So does a key of `None`, such as a `guild_id` read in a DM, before anything is written.
- A `slot_property` whose `key` cannot take the view raises `TypeError` where it is declared.
- Assigning a `slot_property` (`view.wins = 5`) raises `AttributeError`. Change the value in a reducer.
- `read_slot()`'s `default` is keyword-only. Passed by position it is one more key in the path, so
  `read_slot(state, "stats", "42", "wins", 0)` looks for a key `0` under the wins and returns `None`, with
  nothing raised.

### Slots That Survive a Restart { #persistent-slots }

With [persistence set up](../persistence/setup.md), a slot can be saved and loaded back after a restart. Mark it
in either of two places:

```python
class StatsView(StatefulLayoutView):
    persistent_slots = ("stats",)
```

or `access_slot(state, "stats", key, persistent=True)`. Either marks the name for good, so every later write to
the slot is saved, wherever it comes from. [Saving Data](../persistence/saving-data.md#slot-policies) covers a
third way and how long a saved slot is kept.

A saved slot's keys must be strings. JSON keeps every key as a string, so a slot keyed by the number 42 comes back
keyed by `"42"`, and a lookup by 42 then finds nothing. The save logs an ERROR naming the key, and writes the slot
anyway, since refusing it would lose every other entry in it too:

![Animation: before a restart, the stats slot is keyed by the number 42, and read_slot(state, "stats", 42, "wins") reads 3. The save logs an ERROR naming the key 42. After the restart the slot comes back keyed by the string "42": read_slot with 42 finds nothing and returns the default, 0, while read_slot with "42" reads 3.](../../assets/guide/state/subscribers-slots/restart.svg)

Key a saved slot by `str(user_id)`, as `record_win` above does.

## Related

- [Store, Actions, and Reducers](store.md): dispatching actions and writing the reducers that fill slots
- [Scoped State](scoped.md): data kept per person or per server without a reducer
- [Batching, Hooks, and Computed Values](batching.md): several dispatches as one, and values derived from the
  state
- [Saving Data](../persistence/saving-data.md): saved slots, how long they are kept, and pruning them
