# API: Built-in Actions

The actions the library dispatches itself, with the payload each carries and what its reducer does to the
state. [Store, Actions, and Reducers](../guide/state/store.md#built-in-actions) lists them by when they happen.
Every action is a dict of four keys:

```python
{
    "type": "VIEW_CREATED",                           # the action's type
    "payload": {...},                                 # what the action carries, below
    "source": "abc123",                               # the dispatching view's id, or None
    "timestamp": "2026-01-01T12:00:00.000000+00:00",  # when it was dispatched, ISO 8601 in UTC
}
```

A built-in type cannot take a custom reducer: `@cascade_reducer` raises `ValueError` for one. A bot's own types
sit beside them.

Event hooks run for every built-in action, and middleware every one but `BATCH_COMPLETE`. Each takes its lower-case
name in [`store.on()`](store.md#onevent_name-callback): `store.on("view_created", ...)` is
`store.on("VIEW_CREATED", ...)`. [`ActionCreators`](store.md#actioncreators) builds most payloads, and an entry
names the method that builds its own.

| Group | Actions |
|---|---|
| [Lifecycle](#lifecycle) | `VIEW_CREATED`, `VIEW_UPDATED`, `VIEW_DESTROYED`, `SESSION_CREATED`, `SESSION_UPDATED` |
| [Navigation](#navigation) | `NAVIGATION_PUSH`, `NAVIGATION_POP`, `NAVIGATION_REPLACE` |
| [State](#state) | `SCOPED_UPDATE`, `COMPONENT_INTERACTION`, `MODAL_SUBMITTED` |
| [Persistence](#persistence) | `PERSISTENT_VIEW_REGISTERED`, `PERSISTENT_VIEW_UNREGISTERED`, `REGISTRY_PRUNED`, `APPLICATION_SLOTS_PRUNED`, `APPLICATION_SLOTS_RELOADED` |
| [Inspector](#inspector) | `INSPECTOR_PURGED_STALE` |
| [Undo and redo](#undo-redo) | `UNDO`, `REDO` |
| [Batches](#notification-only) | `BATCH_COMPLETE` |

---

## Lifecycle { #lifecycle }

### `VIEW_CREATED` { #view_created }

Dispatched when a view is registered: its first send, the view a push, pop, or replace moves to, and a panel restored
after a restart. It has no `source`.

Built by `ActionCreators.view_created(view_id, view_type, user_id=None, session_id=None, guild_id=None, **props)`.

| Key | Type | Meaning |
|---|---|---|
| `view_id` | `str` | The view's id |
| `view_type` | `str` | The class's name, such as `"SettingsView"` |
| `user_id` | `int` or `None` | The owner |
| `session_id` | `str` | The view's session |
| `guild_id` | `int` or `None` | The server the view was opened in |
| `props` | `dict` | The creator's other keywords. The library sends `{}` |

Writes `state["views"][view_id]` with `id`, `type`, `user_id`, `guild_id`, `session_id`, `props`, `created_at`,
`updated_at`, `message_id`, and `channel_id` (the last two `None` until `VIEW_UPDATED` names the message), and
adds the view to its session's `members` when the session exists.

### `VIEW_UPDATED` { #view_updated }

Dispatched when a view's record changes: the message it was sent to, an owner or server assigned after the send, or the
undo history a push or pop carries to the new view.

Built by `ActionCreators.view_updated(view_id, **updates)`.

| Key | Type | Meaning |
|---|---|---|
| `view_id` | `str` | The view to update |
| any other | any | Written into the view's record under its own name |

Writes every key but `view_id` into `state["views"][view_id]` and sets `updated_at`. A view with no record is left
alone.

### `VIEW_DESTROYED` { #view_destroyed }

Dispatched when a view closes: `exit()`, a timeout, its message deleted, or a navigation away from it.

Built by `ActionCreators.view_destroyed(view_id, session_id=None)`.

| Key | Type | Meaning |
|---|---|---|
| `view_id` | `str` | The view that closed |
| `session_id` | `str` | Given only when the view never reached the state (a send rolled back first): the session to drop if it has no member |

Removes the view's record, its `state["components"]` and `state["modals"]` entries, and its place in its
session's `members`, and removes the session once no member is left. A push or pop registers the new view
before the old one's `VIEW_DESTROYED`, so the session they share never empties on the way.

### `SESSION_CREATED` { #session_created }

Dispatched with `VIEW_CREATED` when a view is registered, every view having a session. It has no `source`.

Built by `ActionCreators.session_created(session_id, user_id=None, guild_id=None, **data)`, whose `data` becomes
`shared_data`.

| Key | Type | Meaning |
|---|---|---|
| `session_id` | `str` | `<module.QualName>:user_<id>:<8 hex>`, or `<module.QualName>:<8 hex>` for a view with no owner. With `session_continuity = True` the hex part is left off, and a view with no owner takes `:guild_<id>` in its place (one with neither keeps the hex part) ([Session](../guide/state/session.md)) |
| `user_id` | `int` or `None` | The session's owner |
| `guild_id` | `int` or `None` | Its server |
| `shared_data` | `dict` | What `update_session()` wrote before the view's send |

Writes `state["sessions"][session_id]` with `id`, `user_id`, `guild_id`, `created_at`, `updated_at`, `members`
(empty, filled by `VIEW_CREATED`), and `shared_data`. A session that exists already is left as it is, so the views
of a push and pop chain share one.

### `SESSION_UPDATED` { #session_updated }

Dispatched by [`update_session()`](views.md#session-data), at once unless the view is not sent yet and its session does
not exist. Then the data waits: the session opens with it in `SESSION_CREATED`, or, when another view opened that
session meanwhile, the view's registration sends it as `SESSION_UPDATED` with no `source`, so it makes no undo
step.

Built by `ActionCreators.session_updated(session_id, **data)`.

| Key | Type | Meaning |
|---|---|---|
| `session_id` | `str` | The session |
| `shared_data` | `dict` | The keys to change |

Merges `shared_data` one level deep into the session's `shared_data` and sets `updated_at`. A session with no
record is left alone.

---

## Navigation { #navigation }

The three tell subscribers and hooks a navigation began, before the new view's `VIEW_CREATED` and the old view's
`VIEW_DESTROYED`. None changes the state: the navigation stack lives on the views
([Navigation](../guide/views/navigation.md)).

### `NAVIGATION_PUSH` { #navigation_push }

Dispatched by `push()`. Built by `ActionCreators.navigation_push(session_id, class_name, module=None, kwargs=None,
state_snapshot=None)`.

| Key | Type | Meaning |
|---|---|---|
| `session_id` | `str` | The session |
| `class_name` | `str` | The pushing view's class, as `module.QualName` |
| `module` | `str` | Its module |
| `kwargs` | `dict` | The constructor keywords `pop()` rebuilds it with |
| `state_snapshot` | any | The creator's argument. The library sends `None` |

### `NAVIGATION_POP` { #navigation_pop }

Dispatched by `pop()`. Built by `ActionCreators.navigation_pop(session_id)`, its one key `session_id`.

### `NAVIGATION_REPLACE` { #navigation_replace }

Dispatched by `replace()`. Built by `ActionCreators.navigation_replace(destination, **params)`.

| Key | Type | Meaning |
|---|---|---|
| `destination` | `str` | The new view's class name |
| `params` | `dict` | The creator's other keywords. The library sends `{}` |

---

## State { #state }

### `SCOPED_UPDATE` { #scoped_update }

Dispatched by [`dispatch_scoped()`](views.md#dispatch_scoped). Built by `ActionCreators.scoped_update(scope,
identifiers, data, *, slot_name="scoped")`, which turns an identifier given as a `Member` or `Guild` into its id.

| Key | Type | Meaning |
|---|---|---|
| `scope` | `str` | `"user"`, `"guild"`, `"user_guild"`, or `"global"` |
| `identifiers` | `dict` | The ids the scope's key holds, such as `{"user_id": 123}` |
| `data` | `dict` or function | The keys to change, or a function of a copy of the entry's current value that returns them |
| `slot_name` | `str` | The slot under `state["application"]`: `"scoped"`, or the view's `scoped_slot` |

Merges `data` one level deep into `state["application"][slot_name][key]`, `key` being
[`StateStore.scope_key(scope, **identifiers)`](store.md#scope_key). An unknown scope or a missing id raises in the
reducer, which the store logs at ERROR, and changes nothing ([Scoped State](../guide/state/scoped.md)).

### `COMPONENT_INTERACTION` { #component_interaction }

Dispatched when a library control's callback finishes: a `StatefulButton`, a `StatefulSelect`, or a builder's control.
A click the library drops sends none:

- a double-click
- a repeat on a toggle or confirm prompt
- a second Submit, Finish, or Continue
- a pick or toggle its control refuses
- a second pick of a `choice_row()`'s picked option, unless the row sets `allow_reselect=True`
- a click on the open tab of a `tab_nav(allow_reselect=False)`
- a wizard Back or Next drawn for a step the wizard has left
- a click on a control the view holds disabled

Nor does a click whose callback closed the view or moved its panel to another screen (Exit, Back, a push).

Built by `ActionCreators.component_interaction(component_id, view_id, user_id=None, value=None, **extra)`, whose
other keywords join the payload under their own names.

| Key | Type | Meaning |
|---|---|---|
| `component_id` | `str` | The control's `custom_id` |
| `view_id` | `str` | Its view |
| `user_id` | `int` or `None` | Who clicked |
| `value` | any | The control's value once the callback ended: a select's picks, a toggle's new state, `True` for a button |

Adds `{user_id, view_id, value, timestamp}` to `state["components"][component_id]["interactions"]`, keeping the
last 50, and sets `last_interaction`. The record keeps those four whatever else the payload carries.

### `MODAL_SUBMITTED` { #modal_submitted }

Dispatched when a [`Modal`](components.md#modal) built with `view_id=` is submitted and its validators pass, with that
view as its `source`.

| Key | Type | Meaning |
|---|---|---|
| `view_id` | `str` | The modal's view |
| `user_id` | `int` | Who submitted |
| `values` | `dict` | Each input's `custom_id` to its value |

Adds `{user_id, values, timestamp}` to `state["modals"][view_id]["submissions"]`, keeping the last 50, and sets
`last_submission`.

---

## Persistence { #persistence }

### `PERSISTENT_VIEW_REGISTERED` { #persistent_view_registered }

Dispatched when a persistent panel's send lands, when a panel sent again moves the registrations it carried to its new
message, and when an exit hands a key back to the panel before it under `retire_previous_on_send = False`
([Panels That Survive Restarts](../guide/persistence/panels.md)).

Built by `ActionCreators.persistent_view_registered(persistence_key, class_name, message_id, channel_id,
guild_id=None, user_id=None)`.

| Key | Type | Meaning |
|---|---|---|
| `persistence_key` | `str` | The panel's key |
| `class_name` | `str` | The class's session key: `module.QualName`, or its `session_class_key` |
| `message_id` | `str` | The panel's message |
| `channel_id` | `str` | Its channel |
| `guild_id` | `str` or `None` | Its server, `None` in a DM |
| `user_id` | `str` or `None` | Its owner |

Writes `state["persistent_views"][persistence_key]` with these and `registered_at`. `PersistenceMiddleware` writes
the registry at once, with no debounce.

### `PERSISTENT_VIEW_UNREGISTERED` { #persistent_view_unregistered }

Dispatched by a persistent panel's `exit()`, and by the close of a screen pushed from a panel, which retires the
registration it carries. Built by `ActionCreators.persistent_view_unregistered(persistence_key, message_id=None)`.

| Key | Type | Meaning |
|---|---|---|
| `persistence_key` | `str` | The panel's key |
| `message_id` | `str` or `None` | The message the closing panel registered under. `None` removes the key whatever message it names |

Removes `state["persistent_views"][persistence_key]`, unless `message_id` is given and the entry names another
message: a panel posted again under the key owns the registration then. Written at once, as the registration is.

### `REGISTRY_PRUNED` { #registry_pruned }

Dispatched when the persistence manager deletes rows from the panel registry: a restore removing a panel whose channel
or message is gone, the unreachable sweep, or a `prune_registry()` call ([Cleaning Up Your Own
Records](../guide/persistence/maintenance.md#cleaning-up-your-own-records)). A prune that deletes nothing sends nothing.
Two prunes racing on one row can both report it, so a hook acts on a key only while the message it recorded matches the
one in `messages`. A `message_id` of `None` (a row written outside the library) was deleted by its key alone, so it
matches any record.

Built by `ActionCreators.registry_pruned(deleted, reason, keys=None, source=None, messages=None)`.

| Key | Type | Meaning |
|---|---|---|
| `deleted` | `int` | How many rows went |
| `keys` | `list[str]` | The keys removed. A key asked for but not on disk is left out |
| `reason` | `str` | `"explicit"` for named keys, `"clear_all"` for every row, `"gone"` for a 404 found by a restore or the sweep, `"unreachable"` for rows the sweep found out of reach past its cutoff. `prune_registry(reason=)` passes any string through, so treat the set as open |
| `source` | `str` | The call that pruned: `"reattach"`, `"prune_unreachable"`, or `"prune_registry"` |
| `messages` | `dict[str, dict]` | Each key in `keys` to `{"message_id": ..., "channel_id": ...}` of the row deleted, as strings (`None` for an id the row lacked) |

Removes each pruned key's `state["persistent_views"]` entry when it names the deleted row's message, or none. An
entry naming another message (the key posted again) stays.

The dispatch runs on a task of its own, outside any `batch()` the pruning code opened. It runs to its end even when
the prune is cancelled: the cancel waits up to five seconds for it.

When the pruning code awaited the prune, a hook is held to the same rules as that code. If the code is loading,
sending, or navigating a view, a hook that reloads, navigates, or closes that view raises the same `RuntimeError` the
code would.

A restore's prunes are dispatched inside `setup_middleware()`. A hook registered in a cog's `setup()` runs for them, and
one registered in `on_ready` does not. Code that starts later reads `total_reattach_summary["removed"]` and
`reattach_removed_messages` ([What the Restore Reports](../guide/persistence/panels.md#what-the-restore-reports)).

### `APPLICATION_SLOTS_PRUNED` { #application_slots_pruned }

Dispatched by `prune_application()` and the TTL sweep when they removed a slot from the database or from memory.
Removing nothing sends nothing. It has no reducer: the slots leave `state["application"]` before it is sent
([Pruning](../guide/persistence/maintenance.md#pruning)).

Built by `ActionCreators.application_slots_pruned(deleted, cutoff=None, slots=())`.

| Key | Type | Meaning |
|---|---|---|
| `deleted` | `int` | How many slots left the database |
| `cutoff` | `int` or `None` | The `expires_at` cutoff in epoch seconds, `None` for a prune of one slot |
| `slots` | `list[str]` | The slots removed from the running bot |

### `APPLICATION_SLOTS_RELOADED` { #application_slots_reloaded }

Dispatched after the persistence manager reads back saved slots another process changed or removed, on a backend that
sends notifications ([Several Processes](../guide/persistence/backends.md#cross-process-invalidation)). A read
that changed nothing sends nothing. It has no reducer, makes no undo step, and writes nothing back: the slots
change in `state["application"]` before it is sent.

Built by `ActionCreators.application_slots_reloaded(slots)`, its one key `slots` (`list[str]`): the slots changed
or removed.

---

## Inspector { #inspector }

### `INSPECTOR_PURGED_STALE` { #inspector_purged_stale }

Dispatched by the [DevTools](../guide/devtools.md) inspector's Purge Stale button and by `/cascadeui purge`.

| Key | Type | Meaning |
|---|---|---|
| `inspector_id` | `str` or `None` | An inspector whose own rows stay. `None` purges every row |

Empties `state["components"]` and `state["modals"]` of every entry the inspector does not own, leaving
`state["views"]` alone. A payload without the key changes nothing.

---

## Undo and Redo { #undo-redo }

Dispatched by a view's [`undo()`](views.md#undo) and `redo()` when its history holds a step
([Undo](../guide/state/undo.md)). Both payloads are `view_id` (the view whose history it is) and `session_id`
(the session whose data the step puts back).

### `UNDO` { #undo }

Takes the top entry off the view's `undo_stack`, puts back what it changed in the application slots and the
session's data, and pushes the inverse onto `redo_stack`. Only what the undone step changed comes back, key by key
inside a dict at every depth, so another user's scoped data or a session key another view wrote since stays. A
slot that is not a dict comes back whole.

### `REDO` { #redo }

The mirror of `UNDO`: takes the top entry off `redo_stack`, applies it, and pushes the inverse onto `undo_stack`.

---

## Batches { #notification-only }

### `BATCH_COMPLETE` { #batch_complete }

Announces a [`batch()`](store.md#batch) when its outermost block ends. `payload["actions"]` holds the actions
dispatched inside it, in the order they committed, and `action["source"]` is the batch's `source_id`. It goes to
subscribers and hooks only: no middleware, no reducer, and no entry in `store.history`.

A subscriber whose filter names an action in the batch gets it, as does one naming `BATCH_COMPLETE`, and redraws
once for the batch. Hooks for the batch's actions run first, then those for `BATCH_COMPLETE`. A batch that
dispatched nothing sends none.

---

## What the Built-in Middleware Does With Them { #middleware-behavior }

- [`PersistenceMiddleware`](persistence.md) saves what five of them change: `PERSISTENT_VIEW_REGISTERED` and
  `PERSISTENT_VIEW_UNREGISTERED` in the registry, written at once, and `SCOPED_UPDATE`, `UNDO`, and `REDO` in the
  application slots, written after a 2 second debounce with a 10 second ceiling. The others change nothing a
  restart keeps. A slot is saved only when it is marked persistent
  ([Saving Data](../guide/persistence/saving-data.md)).
- `UndoMiddleware` records an undo step for two of them, `SCOPED_UPDATE` and `SESSION_UPDATED`, and for a bot's own
  actions, when the dispatching view has `enable_undo = True`.
- `LoggingMiddleware` logs every action that reaches it ([Logging Middleware](../guide/middleware.md#logging-middleware)).

A custom middleware that returns without passing on `SESSION_CREATED`, `VIEW_CREATED`, `VIEW_UPDATED`,
`VIEW_DESTROYED`, `PERSISTENT_VIEW_REGISTERED`, `PERSISTENT_VIEW_UNREGISTERED`, `REGISTRY_PRUNED`, or
`INSPECTOR_PURGED_STALE`, or passes one on under another type, raises `RuntimeError`: the library's records would
no longer match its state
([Short-Circuiting](../guide/middleware.md#short-circuiting)).

## Who Hears an Undo { #action-filters-and-undo }

An `UNDO` or `REDO` reaches the view whose history it is and every subscriber whose `action_filter` (a view's
`subscribed_actions`) holds a type the step takes back, as that action reached it. A subscriber with no filter
gets every action. The selector comparison still runs, so a view whose selected state did not change does not
redraw ([Who Redraws After an Undo](../guide/state/undo.md#who-redraws)).
