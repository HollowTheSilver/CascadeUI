# API: State Store

## `get_store()` { #get_store }

Returns the bot's `StateStore`, creating it on the first call. Every call returns the same store, as
`StateStore()` does, and a view holds it as `self.state_store`.
[The State Store](../guide/state/store.md#the-state-store) explains what it keeps.

```python
from cascadeui import get_store

store = get_store()
```

---

## `StateStore` { #statestore }

The one store in a process: the state, the reducers that change it, and the code subscribed to it. Reach
it with [`get_store()`](#get_store).

### Methods { #methods }

#### `dispatch(action_type, payload=None, source_id=None) -> dict` *(async)* { #dispatch }

<a id="dispatchaction_type-payloadnone-source_idnone"></a>

Sends an action through the middleware and the reducer for its type, notifies its subscribers and hooks, and
returns the store's state after it. The action is a dict with `type`, `payload`, `source`, and `timestamp`. A
type with no reducer changes nothing and still reaches its subscribers and hooks.
[Actions and Dispatch](../guide/state/store.md#actions-and-dispatch) explains it.

- `action_type` (str): the action's type, such as `"COUNT_ADDED"`
- `payload`: the action's data, handed on as given, with `None` becoming `{}`
- `source_id` (str): the id of the view dispatching it, kept as the action's `source`. That view is
  notified before `dispatch()` returns, so its redraw can answer the click it is handling. Other
  subscribers are notified on tasks of their own

Raises:

- `TypeError` when `action_type` is not a str, and `ValueError` when it is empty
- `RuntimeError` when called from inside a reducer, or from a task a reducer started while it runs
- whatever a middleware raises

A reducer, subscriber, or hook that raises is logged at ERROR and `dispatch()` returns. After a reducer's error
the state is as it was.

#### `subscribe(subscriber_id, callback, action_filter=None, selector=None)` { #subscribe }

<a id="subscribesubscriber_id-callback-action_filternone-selectornone"></a>

Calls `callback(state, action)` after each action, for code that is not a view: a view subscribes itself when
it is built. Returns `None`. [Code That Is Not a View](../guide/state/subscribers-slots.md#outside-a-view)
shows it.

- `subscriber_id` (str): a name for the registration, used again with `unsubscribe()`
- `callback`: a plain function or a coroutine function taking `(state, action)`. It runs on a task of its own,
  unless `subscriber_id` is the `source_id` the action was dispatched with
- `action_filter` (set of str): the action types to subscribe to, or `None` for every action. A set is
  kept as given, so adding to it later changes what the subscriber gets. A list or tuple is read as a set.
  A str, a mapping, or an entry that is not a str raises `TypeError`, since a str would match action types
  by substring. Wrap one type in a set: `{"SETTINGS_UPDATED"}`
- `selector`: a plain function `(state) -> value` picking what the subscriber shows. Its first value is taken
  when subscribing, and `callback` runs only when the value differs from the last one taken. A selector that
  raises is logged once at ERROR, and `callback` then runs on every action

An UNDO or REDO reaches the view whose history it takes a step from, and every subscriber whose filter names an
action type in that step. Inside a batch, a filtered subscriber gets one `BATCH_COMPLETE` for the batch,
carrying every action in it. A filter type that no reducer or hook handles, that nothing has dispatched, and
that is close to one that is, logs a WARNING naming the likely type.

Subscribing again under the same id replaces the earlier registration. A view's id raises `ValueError`:
replacing a view's subscription would stop it rendering. A `callback` that cannot be called with
`(state, action)`, or a `selector` that cannot be called with `(state)`, raises `TypeError` here rather than
on every action it would have received.

#### `unsubscribe(subscriber_id)` { #unsubscribe }

<a id="unsubscribesubscriber_id"></a>

Removes a registration made with `subscribe()`. Returns `None`. An id that is not subscribed is ignored, so a
cleanup path can call it more than once. Raises `ValueError` for a view's id: a view leaves the store when it
closes, so call its `exit()` instead.

#### `state` { #state }

The current state: a dict holding `sessions`, `views`, `components`, `modals`, `application`, and
`persistent_views`, with a feature's data in a [slot](#slots) under `application`. Read it anywhere and change
it through `dispatch()`. Assigning to `store.state` replaces it without an action, so no listener hears the
change and undo cannot take it back. [The State Store](../guide/state/store.md#the-state-store) describes the
tree.

#### `has_middleware(middleware) -> bool` { #has_middleware }

<a id="has_middlewaremiddleware_cls-bool"></a>

Returns `True` when a middleware of this kind is installed. Given a class, any installed instance of it or of a
subclass counts.

Given a function or a method, one built from the same code counts, so a closure a factory built again is found
too. A `functools.partial` counts as the function it wraps, on either side: `has_middleware(log)` finds an
installed `functools.partial(log, level="INFO")`. [Adding Middleware](../guide/middleware.md#adding-middleware)
shows the install.

```python
from cascadeui import UndoMiddleware

if store.has_middleware(UndoMiddleware):
    ...  # undo() and redo() have a history to work on
```

#### `batch(source_id=None)` { #batch }

Returns an async context manager that holds back the announcements of the actions dispatched inside its block.
Each action still runs its reducer at once, and when the outermost block ends one
[`BATCH_COMPLETE`](actions.md#batch_complete) carries them all in `payload["actions"]`, in the order they
committed. [Several Changes as One](../guide/state/batching.md#action-batching) explains what joins a batch and
what a raise inside one does.

- `source_id` (str): the acting view's id. That view redraws before the block's exit returns, so its edit can
  answer the click it is handling, and every other subscriber redraws on a task of its own. A view's
  [`self.batch()`](views.md#batch) passes its own id. With `None`, every subscriber redraws on a task
  of its own, a few at a time ([two per channel](../guide/state/subscribers-slots.md#concurrent-updates)).

The context manager has `closed` (bool), `True` once its block has ended, and `source_id`, which code inside
the block may set when the acting view is built during it. A block that dispatched nothing announces nothing.

A write to a saved slot is queued at its commit, as outside a batch. With the profiler on, the batch
records one sample, with `batch_size`, instead of one per action. Entering the same batch a second time raises
`RuntimeError`.

#### `on(hook_name, callback)` { #on }

<a id="onevent_name-callback"></a>

Runs `callback(action, state)` after each action of the type `hook_name` names, wherever the action came from.
[Code That Runs After an Action](../guide/state/batching.md#event-hooks) says when hooks run and with which
state.

- `hook_name` (str): an action type. The library's own actions also take a lower-case name: `view_created`,
  `view_updated`, `view_destroyed`, `session_created`, `session_updated`, `navigation_push`,
  `navigation_pop`, `navigation_replace`, `component_interaction`, `modal_submitted`, `batch_complete`,
  `scoped_update`, `undo`, `redo`, `persistent_view_registered`, `persistent_view_unregistered`,
  `inspector_purged_stale`, `application_slots_pruned`, `application_slots_reloaded`, and `registry_pruned`.
  A custom action has no lower-case form
- `callback`: a plain function or a coroutine function taking `(action, state)`. Registering it twice runs it
  twice

A name no reducer or hook handles, that nothing has dispatched, and that is close to one that is, or differs
from one only in case, logs a WARNING naming the likely type. Raises `TypeError` when `hook_name` is not a str
or `callback` cannot be called with `(action, state)`, and `ValueError` when `hook_name` is empty.

#### `off(hook_name, callback)` { #off }

<a id="offevent_name-callback"></a>

Removes one registration of `callback` for `hook_name`, so a callback registered twice takes two calls.
Returns `None`. Removing a callback that is not registered does nothing. A bound method matches another reading
of the same method (`self.on_vote` builds a new bound method object each time).

#### `get_active_views() -> Mapping[str, Any]` { #get_active_views }

<a id="get_active_views-mappingstr-any"></a>

Returns every view registered with the store, by id: a view is registered from its send, or the push, pop, or
restore that brings it in, until its close. The mapping is read-only (assigning raises `TypeError`) and live: a
view registered or closed later shows through.

```python
for view_id, view in get_store().get_active_views().items():
    print(f"{view_id}: {type(view).__name__}")
```

#### `get_active_view(*, persistence_key) -> Optional[Any]` { #get_active_view }

<a id="get_active_view-persistence_key-optionalany"></a>

Returns the open view holding `persistence_key`, or `None`, for code outside the view that needs a posted panel:
a scheduler refreshing it, or a command retiring it.

```python
panel = get_store().get_active_view(persistence_key=f"roles:panel:{guild_id}")
if panel is not None:
    await panel.reload()
```

- `persistence_key` (str): the key the view was built with. It is keyword-only, since a view's id never
  matches

A view that has closed or stopped, or one a `push()` or `pop()` is still bringing in, is never returned. With several open
views holding the key, the one the saved registration names comes back, which is the panel on screen
(during a swap under [`retire_previous_on_send = False`](../guide/persistence/panels.md#replacing-a-panel-under-its-own-key),
the old panel until the new one registers), else the newest. After a panel has pushed a screen, the view now on
its message comes back, which need not be a persistent view. It works without persistence, and costs the same
however many views are open.

#### `enable_perf()`, `disable_perf()`, `clear_perf()` { #enable_perf }

Turn profiling on and off, and empty what it recorded. While it is on, the store keeps the last 100 actions, the
last 100 redraws, and the last 500 runs of a view or subscriber, each with its timings, at the cost of a few reads
of the clock per action. `disable_perf()` keeps what was recorded. The inspector's
[Performance tab](../guide/performance.md) reads the same records.

#### `perf_samples` { #perf_samples }

The recorded actions, oldest first, as a new list of dicts with `action`, `source`, `reducer_ms`,
`middleware_ms`, `notify_ms`, `hooks_ms`, `total_ms`, `subscribers`, `edits`, and `timestamp`. A batch's
`BATCH_COMPLETE` adds `batch_size`. [Reading the Numbers](../guide/performance.md#reading-the-dispatch-breakdown)
says what each field times.

### Properties { #properties }

- `state` (dict): the current state, as [above](#state)
- `history` (list): the dispatched actions, oldest first, at most `history_limit` of them. Once it is full, the
  oldest is dropped. [Action History](../guide/state/store.md#action-history) reads it
- `history_limit` (int): how many actions `history` keeps, `100` by default
- `persistence_manager`: the [`PersistenceManager`](persistence.md#persistencemanager) once
  `PersistenceMiddleware` has initialized, else `None`
- `computed` (read-only mapping): the [`@computed`](#computed) values by name. `store.computed["vote_totals"]`
  reads one, computing it only when its selection changed. `store.computed.get(name, default)` does
  the same with a default for a name nobody registered, `"vote_totals" in store.computed` looks it up without computing, and `list(store.computed)` and
  `len(store.computed)` give the registered names. Assignment raises `TypeError`.

---

## `@cascade_reducer(action_type)` { #cascade_reducer }

<a id="cascade_reduceraction_type"></a>

Registers the function as the reducer for `action_type`. It is called with `(action, state)`, where `state`
is a copy of the store's state, and returns the state the store keeps: change the copy and return it.
[Custom Reducers](../guide/state/store.md#custom-reducers) explains them.

```python
from cascadeui import cascade_reducer


@cascade_reducer("COUNT_ADDED")
def add_to_count(action, state):
    counts = state["application"].setdefault("counts", {})
    guild = str(action["payload"]["guild_id"])
    counts[guild] = counts.get(guild, 0) + action["payload"]["amount"]
    return state
```

- The function may be a plain `def` or an `async def`.
- Each slot, and each branch beside `state["application"]`, is copied when the function first reads it. With a key,
  [`access_slot()`](#access_slot) and [`read_slot()`](#read_slot) copy that entry alone. What it never reads is not
  copied.
- `state` and `state["application"]` are `dict` subclasses, so check them with `isinstance()`. What they hold is as
  you stored it.
- One that returns anything but a dict, such as a function that ends without `return state`, is logged at
  ERROR naming the reducer and the action, and the store keeps the state it had.
- A second reducer for the same type replaces the first and logs a WARNING. The same function defined again,
  as a cog reload does, replaces itself without one, and so does a factory's function made again from the same
  values. Functions a factory makes from different values, partials, and callable objects are different reducers,
  even when they share a module and qualified name.
- Reducers run one at a time, from reading the state to committing the result, so a reducer that awaits holds
  up every other dispatch until it returns. A dispatch kept waiting 30 seconds logs a WARNING naming the
  reducer it waits for. `dispatch()` called from inside a reducer, or from a task the reducer starts while it
  runs, raises `RuntimeError`.
- The decorator returns the decorated function unchanged, so a test can call it directly on a state of its own. The
  store calls it through a wrapper that makes the copy and checks what it returns.

Raises `TypeError` at decoration when `action_type` is not a str or the function cannot be called with
`(action, state)`, and `ValueError` when `action_type` is empty or is one of the library's own action types
(see [Built-in Actions](actions.md)).

---

## `@computed(selector)` { #computed }

<a id="computedselector"></a>

Registers a value derived from the state, shared by every reader until the part of the state it reads changes.
The function's `__name__` is its name in [`store.computed`](#properties), and the decorator returns the function
unchanged. [Values Derived From State](../guide/state/batching.md#computed-values) explains when it recomputes.

```python
from cascadeui import computed, get_store, read_slot


@computed(selector=lambda s: read_slot(s, "votes", default={}))
def vote_totals(votes):
    totals = {}
    for choice in votes.values():
        totals[choice] = totals.get(choice, 0) + 1
    return totals


totals = get_store().computed["vote_totals"]
```

- `selector`: a plain function `(state) -> value` picking the part of the state the value depends on. Read it
  from the state it is given

A read runs the selector, and runs the function only when the selection differs from the one it last computed
for, compared with `==`. Otherwise it returns the stored result, the same object to every reader.

A selection whose `==` cannot become a bool is computed on every read, with one WARNING.

Raises `TypeError`:

- at decoration, when `selector` is async or cannot take `(state)`
- at decoration, when the function is async or cannot take the selected value
- at a read, when the function returns a coroutine

Raises `ValueError` when another function already registered the name, naming both, including one a factory
makes from different values. The same function defined again, as a cog reload does, replaces itself, as does a
factory's function and selector made again from the same values.

## `ComputedValue(name, selector, compute_fn)` { #computedvalue }

The object `@computed` registers on the store, one per name. Code reads values through
[`store.computed`](#properties) and does not need one.

### Methods { #methods_1 }

#### `get(state) -> Any` { #computedvalue-get }

<a id="getstate-any"></a>

Returns the value for `state`, running the function only when the selection differs from the one it last
computed for.

#### `invalidate()` { #invalidate }

Makes the next `get()` run the function whatever the selection. `/cascadeui reset` calls it on every computed
value.

---

## Slots { #slots }

A slot is a named place under `state["application"]` where reducers keep a
feature's data. All three helpers are importable from `cascadeui`.
[Application Slots](../guide/state/subscribers-slots.md#application-slots)
shows them together.

### `access_slot(state, name, key=..., *, default_factory=None, persistent=False)` { #access_slot }

Returns `state["application"][name][key]` to change in place, creating
`state["application"]` and the slot as empty dicts when they are missing.
With `key` left out, returns the slot itself.

- `state` (dict): the state to change: a reducer's copy, or the store's state
  inside [`seed_initial_state()`](views.md#await-seed_initial_statestate-override)
- `name` (str): the slot's name
- `key`: the entry under the slot. A missing entry is created with
  `default_factory()`, or as `{}`. An entry already there is returned as it is
- `default_factory` (callable): makes a missing entry, such as `list`
- `persistent` (bool): marks the slot to be saved by `PersistenceMiddleware`.
  The mark stays with the name, so every later write to the slot is saved

Raises `TypeError` naming the slot when `key` is `None` (an id read from an
action is `None` when it is missing, such as a `guild_id` in a DM), before
anything is written, and when `key` is given and the slot holds something
other than a dict.

```python
from cascadeui import access_slot


@cascade_reducer("MATCH_WON")
def record_win(action, state):
    player = access_slot(state, "stats", str(action["payload"]["user_id"]))
    player["wins"] = player.get("wins", 0) + 1
    return state
```

### `read_slot(state, name, *path, default=None)` { #read_slot }

Returns what `state["application"][name]` holds along `path`, changing
nothing. Use it in selectors, `@computed` functions, and anywhere else that
only reads.

- With no `path`, returns the slot, or `{}` when it is missing (`default` is
  not used)
- With a `path`, returns `default` when any step is missing or a step on the
  way is not a dict
- `default` is keyword-only. A value passed by position is one more key in
  the path: `read_slot(state, "stats", "42", "wins", 0)` looks for a key `0`
  under the wins and returns `None`

```python
def state_selector(self, state):
    return read_slot(state, "stats", str(self.user_id), "wins", default=0)
```

### `slot_property(name, *, slot, key, default=None)` { #slot_property }

A read-only attribute for a view's class body. Each read returns
`state["application"][slot][key(view)][name]` from the store, or `default`
when any part is missing or the view has no store yet.

- `name` (str): the field inside the entry
- `slot` (str): the slot's name
- `key` (callable): called with the view on every read, and returns the
  entry's key
- `default`: what a read returns when the value is missing

```python
from cascadeui import StatefulLayoutView, slot_property


class StatsView(StatefulLayoutView):
    wins = slot_property("wins", slot="stats", key=lambda view: str(view.user_id), default=0)
```

Raises `TypeError` where it is declared when `key` is not callable or cannot
take the view, and `AttributeError` when assigned (`view.wins = 5`): change
the value in a reducer. [`set_class_attribute()`](views.md#set_class_attributename-value)
refuses its name with `ValueError`. A `key` that raises on a read logs one
WARNING per class and reads `default` until it stops raising.

## Scoped State { #scoped-state }

Scoped entries live under `state["application"]["scoped"]`, or under a view's
`scoped_slot`, one entry per key. A view reads and writes its own through
[`scoped_state` and `dispatch_scoped()`](views.md#dispatch_scoped), and these
are the helpers for everything else. [Scoped State](../guide/state/scoped.md)
explains them together.

Every helper that takes ids takes `user_id` and `guild_id` as an `int`, a
string of digits, or an object with an `int` `.id` such as a `Member` or a
`Guild`, and raises `TypeError` naming the id for anything else. `slot_name`
is the slot under `state["application"]`, `"scoped"` by default.

### `StateStore.scope_key(scope, *, user_id=None, guild_id=None)` { #scope_key }

<a id="scope_keyscope-user_idnone-guild_idnone-optionalstr-staticmethod"></a>

Returns an entry's key: `"user:<id>"`, `"guild:<id>"`,
`"user_guild:<user id>:<guild id>"`, or `"global"`. Returns `None` when an id
the scope needs is `None`, or when `scope` is none of the four. `0` is an id,
not a missing one. A staticmethod.

### `store.get_scoped(scope, *, slot_name="scoped", **ids)` { #get_scoped }

<a id="get_scopedscope-slot_namescoped-identifiers"></a>

Returns the entry from the store's current state, or a new `{}` when it does
not exist. The entry is the store's own object, not a copy: change it through
an action. Raises `ValueError` for an unknown scope or a missing id.

### `StateStore.get_scoped_from(state, scope, *, slot_name="scoped", **ids)` { #get_scoped_from }

<a id="get_scoped_fromstate-scope-slot_namescoped-identifiers-staticmethod"></a>

`get_scoped()` reading from the `state` it is handed: a selector's argument,
a reducer's copy, or an `@computed` function's input. A staticmethod.

```python
from cascadeui import StateStore


def state_selector(self, state):
    return StateStore.get_scoped_from(state, "user", user_id=self.user_id).get("theme")
```

### `StateStore.iter_scoped(state, scope, *, slot_name="scoped", **filters)` { #iter_scoped }

<a id="iter_scopedstate-scope-slot_namescoped-filter_ids-staticmethod"></a>

Yields `(ids, entry)` for every entry of `scope`, in the order they were
written. `ids` holds the key's ids as ints, such as
`{"user_id": 42, "guild_id": 22}`. A filter keeps the entries with that id, and
an id left out matches every value. A staticmethod.

- `filters`: `user_id` and `guild_id`, only those the scope's key holds
- Raises `ValueError` for an unknown scope and `TypeError` for a filter the
  scope's key does not hold, both when called rather than when looped over
- Skips a key whose ids are not digits, such as one written by hand

```python
wins = {ids["user_id"]: entry.get("wins", 0)
        for ids, entry in StateStore.iter_scoped(state, "user_guild", guild_id=22)}
```

### `StateStore.merge_scoped(state, scope, data, *, slot_name="scoped", subkey=None, **ids)` { #merge_scoped }

<a id="merge_scopedstate-scope-data-slot_namescoped-subkeynone-identifiers"></a>

Merges `data` into the entry, creating it as `{}` when missing, and returns
`state`. For a reducer: it changes `state` in place.

- `data` (dict, or function): the keys to change, or a function that takes a
  copy of the current value and returns them
- `subkey` (str): merge into `entry[subkey]` instead, creating it as `{}`
- Raises `ValueError` for an unknown scope or a missing id. Inside a reducer
  the store logs it at ERROR, naming the action
- Raises `TypeError` when `entry[subkey]` holds something other than a dict,
  or when `data`'s function returns something other than a dict
- Inside a reducer, what `data`'s function raises (that `TypeError` included)
  comes out of the `dispatch()` await, with nothing written or announced: the
  function is the dispatching caller's code

```python
@cascade_reducer("SETTINGS_UPDATED")
def settings_updated(action, state):
    payload = action["payload"]
    return StateStore.merge_scoped(
        state, payload["scope"], payload["data"], subkey="settings", **payload["identifiers"]
    )
```

### `store.set_scoped(scope, data, *, slot_name="scoped", **ids)` { #set_scoped }

<a id="set_scopedscope-data-slot_namescoped-identifiers"></a>

Replaces the entry with a copy of `data`, outside any action. No subscriber
hears it and undo does not record it.

A saved slot is saved as after any other write. A reducer running in another
task commits first, and this write lands after it. Raises `TypeError` when
`data` is not a dict, and the errors of `get_scoped()`.

---

## `setup_middleware(*middlewares, store=None)` *(async)* { #setup_middleware }

Installs middleware into the store's dispatch chain, in the order given, and awaits each one's
`initialize(store)` when it has one. Call it from the bot's `setup_hook`.
[Adding Middleware](../guide/middleware.md#adding-middleware) explains the chain and a later call.

```python
from discord.ext import commands

from cascadeui import (
    LoggingMiddleware,
    PersistenceMiddleware,
    SQLiteBackend,
    UndoMiddleware,
    setup_middleware,
)

class MyBot(commands.Bot):
    async def setup_hook(self):
        await setup_middleware(
            LoggingMiddleware(),
            PersistenceMiddleware(backend=SQLiteBackend("data.db"), bot=self),
            UndoMiddleware(),
        )
```

- `*middlewares`: each a callable taking `(action, state, next_fn)`: an instance with `__call__`, a function, or
  a `functools.partial`
- `store` (`StateStore`): the store to install into, `get_store()` when `None`

Returns `None`. Raises `TypeError` for a middleware that cannot be called with `(action, state, next_fn)`,
which is not installed.

After a bot closes, a call replaces each middleware installed before with the new one of its kind: the
same class, or for a function the same code. The second of a kind in one call replaces the second
installed. One with no match is added at the end. A restart in the same process builds a new bot object,
and its `setup_hook` calling this again gives a chain with no middleware holding the old bot.

While one bot runs, a second of a kind is added beside the first. The store sees a bot's close once the bot has
sent a view or been given to `PersistenceMiddleware(bot=)`. Before either, a later call adds beside.

`UndoMiddleware`, `PersistenceMiddleware`, `LoggingMiddleware`, and `DirectWriteCheck` are one per store and always take the
installed one's place. The same object passed again stays where it is. `initialize()` runs on every call, on the
middleware the chain keeps, so it must be safe to run twice.

## `DirectWriteCheck()` { #directwritecheck }

For development: logs an error when `state["application"]` or a session's `shared_data` was changed with no action,
as `self.scoped_state["count"] = 99` does. The line names the slot and the first key that changed, or the slot
added, replaced, or deleted whole, never the values, and comes at the next action. A write in `seed_initial_state()` and one through `set_scoped()` are not reported.

It writes the state out around every action, which costs far more than most actions do.
[Finding Direct Writes](../guide/middleware.md#direct-write-check) shows it.

## `LoggingMiddleware(level="INFO")` { #loggingmiddleware }

Logs every action that reaches it on the `cascadeui.actions` logger, as `[TYPE] source=... payload_keys=[...]`:
the payload's keys, never its values, or its type when it is not a dict.
[Logging Middleware](../guide/middleware.md#logging-middleware) shows it beside `setup_logging()`, which
installs one.

- `level` (str or int): the level the lines are written at, a name such as `"DEBUG"` in any case, or an int.
  It is not a filter: which lines show is up to the handlers on `cascadeui.actions`

Raises `ValueError` for a name logging does not know, and `TypeError` for anything but a str or an int, a bool
included.

## `UndoMiddleware()` { #undomiddleware }

Records each change a view with `enable_undo = True` makes, so its [`undo()`](views.md#undo) can take the change
back and `redo()` put it back. It takes no arguments: a view's `undo_limit` sets how many steps it keeps.
[Undo Middleware](../guide/state/undo.md#undo-middleware) says what it records and when.

It is one per store: installing another takes the installed one's place, and the views' histories, which the
store holds, stay. A subclass that defines `finalize_batch()` raises `TypeError` when it is defined, since the
library never calls a method of that name.

## `ActionCreators` { #actioncreators }

Builds the payload of one of the library's own actions, in the shape [Built-in Actions](actions.md) lists. Each
static method is named after its action in lower case: `view_created()`, `view_updated()`, `view_destroyed()`,
`session_created()`, `session_updated()`, `navigation_push()`, `navigation_pop()`, `navigation_replace()`,
`component_interaction()`, `persistent_view_registered()`, `persistent_view_unregistered()`, `scoped_update()`,
`application_slots_pruned()`, `application_slots_reloaded()`, and `registry_pruned()`. A test that stands in for
the library dispatches one:

```python
from cascadeui import ActionCreators, get_store

await get_store().dispatch("REGISTRY_PRUNED", ActionCreators.registry_pruned(1, "gone", keys=["tickets:1"]))
```

---

## Type Aliases { #type-aliases }

### `StateData` { #statedata }

`Dict[str, Any]`: the state dict reducers, selectors, and middleware are handed. Exported from the package
root for type hints on custom reducers and `@computed` selectors.

```python
from cascadeui import StateData, cascade_reducer

@cascade_reducer("MY_ACTION")
async def my_reducer(action: dict, state: StateData) -> StateData:
    state.setdefault("application", {})["counter"] = action["payload"]
    return state
```

The other aliases live in `cascadeui.state.types`: `Action`, `ReducerFn`, `SubscriberFn`, `MiddlewareFn`,
`SelectorFn`, `HookFn`, `ScopedData` (a scoped write's dict or function), and the id types `ViewId`,
`SessionId`, `ComponentId`, `UserId`, `GuildId`, and `Timestamp`.
