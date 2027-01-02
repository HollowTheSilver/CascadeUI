# Middleware

A middleware is a function the store runs around every reducer. It sees each action on its way to the reducer, can
change the action or stop it, and runs again once the reducer has committed.

## How Middleware Works { #how-middleware-works }

A middleware takes three arguments: the `action` being dispatched, the `state` it is handed, and `next_fn`, which
passes the action on to the next middleware or, from the last one, to the reducer. One that cannot take all three
is refused with `TypeError` when it is installed.

```python
import logging
import time

logger = logging.getLogger("bot.timing")


async def time_reducers(action, state, next_fn):
    started = time.perf_counter()  # (1)!
    result = await next_fn(action, state)
    elapsed = (time.perf_counter() - started) * 1000
    logger.info(f"{action['type']} took {elapsed:.1f} ms")  # (2)!
    return result
```

1. Before `next_fn`, the action has not reached the reducer.
2. After `next_fn`, the reducer has committed, and `result` is the store's state with the change in it.

![Animation: one action through two middlewares. Kael votes, and VOTE_CAST passes LoggingMiddleware and the page's rate limiter on its way in, the reducer commits it, raising the votes from 0 to 1, and it passes back out through the limiter and the logger. Then the panel redraws and the hook runs. Kael votes again a moment later: the logger passes it on, and the limiter returns the state without passing it on, so the reducer does not run, the panel does not redraw, and the hook does not run.](../assets/guide/middleware/chain.svg)

Each middleware wraps the one installed after it. With two installed, the first one's code before `next_fn` runs,
then the second one's, then the reducer, then the second one's code after `next_fn`, then the first one's.
Subscribers and [`store.on()`](../api/store.md#on) hooks get the action once the whole chain has returned.

What a middleware returns goes back to the middleware before it and is not stored, and [`dispatch()`](../api/views.md#dispatch) returns the
store's state. To change the state, pass on an action a reducer handles.

A middleware can be a plain `def`. Returning `next_fn(action, state)` passes the action on, and returning `state`
stops it.

## Changing an Action { #changing-an-action }

Whatever action a middleware passes on takes the original's place. Its type picks the reducer, and subscribers, hooks,
undo, persistence, and `store.history` all get it. Build a new action rather than changing the one you were handed,
whose payload is the caller's own dict:

```python
async def clamp_scores(action, state, next_fn):
    if action["type"] == "SCORE_UPDATED":
        score = max(0, action["payload"].get("score", 0))
        action = {**action, "payload": {**action["payload"], "score": score}}
    return await next_fn(action, state)
```

A `SCORE_UPDATED` dispatched with a score of `-5` reaches the reducer, every subscriber and hook, and the history with `0`,
and the dict the caller passed still holds `-5`.

- A new type runs that type's reducer and reaches that type's subscribers and hooks. Renaming `PLUS` to `ADD` runs the `ADD`
  reducer, and hooks for `PLUS` do not run.
- An action built with only a `type` keeps the dispatch's `source` (the view that dispatched it, which redraws
  first) and `timestamp`, and its `payload` is `{}`.
- Passing on anything that is not an action, or calling `next_fn(state, action)` with the two swapped, raises
  `TypeError` naming the middleware.

### Short-Circuiting { #short-circuiting }

Return without calling `next_fn` to stop an action:

```python
async def block_spam(action, state, next_fn):
    if action["type"] == "SPAM_ACTION":
        return state  # (1)!
    return await next_fn(action, state)
```

1. The action never reaches the reducer.

A stopped action changes nothing and is not announced: no subscriber is told and no `store.on()` hook runs. It
stays in `store.history` as it was dispatched.

Stop only your own action types. The library keeps its record of views, sessions, and persistent panels through actions
of its own, and stopping one would leave a closed view holding its place in its instance limit for good, or a panel
missing from the registry after a restart. So a middleware that returns without passing one of these on, or passes it on
under another type, raises `RuntimeError`, naming the middleware and the action:
[`SESSION_CREATED`](../api/actions.md#session_created), [`VIEW_CREATED`](../api/actions.md#view_created),
[`VIEW_UPDATED`](../api/actions.md#view_updated), [`VIEW_DESTROYED`](../api/actions.md#view_destroyed),
[`PERSISTENT_VIEW_REGISTERED`](../api/actions.md#persistent_view_registered),
[`PERSISTENT_VIEW_UNREGISTERED`](../api/actions.md#persistent_view_unregistered),
[`REGISTRY_PRUNED`](../api/actions.md#registry_pruned), and
[`INSPECTOR_PURGED_STALE`](../api/actions.md#inspector_purged_stale).

The send that registers a view raises it. Once Discord has accepted the message, and during a close, it is
logged at ERROR instead, and a close keeps the view registered.

### Awaiting Before `next_fn` { #awaiting-before-next_fn }

A middleware can await before passing the action on, to write an audit row or check a rate limit. Other
dispatches run and commit while it waits. When it passes on the `state` it was handed, the next middleware and the
reducer get the store's current state instead, so a change another dispatch made meanwhile is kept.

![Diagram: two votes while a middleware awaits. Kael's VOTE_CAST reaches an audit middleware, which waits 1 second on its write. Mira's VOTE_CAST is sent 0.2 seconds later, its write takes 0.25 seconds, and its reducer commits Mira's vote first. Kael's write then finishes and Kael's action reaches the reducer with the store's current state, so the store ends with both votes. A middleware before the audit that passed on a mapping of its own would have handed the reducer the state from before Mira's vote, and that vote would be lost.](../assets/guide/middleware/awaiting.svg)

- A middleware that passes on a mapping of its own (`{**state, ...}`) has that mapping reduced as it is. A change
  another dispatch commits while a middleware after it awaits is not in that mapping, and is lost. Install a
  middleware that builds a mapping after any middleware that awaits.
- Each call to `next_fn` applies the action to the state current at that call, so calling it twice applies the
  action twice.

### When a Middleware Raises { #when-a-middleware-raises }

- One that raises before `next_fn` stops the action as a return would, and `dispatch()` raises its error.
- One that raises after `next_fn` leaves the change in place: subscribers, hooks, and persistence still see it,
  and then `dispatch()` raises. An action that changes nothing, such as a broadcast only hooks handle, is
  announced the same way.
- A dispatch cancelled after the reducer ran keeps the change and tells subscribers. Hooks that had not started
  when the cancel landed do not run.
- Persistence saves what a reducer commits, so a change a middleware makes by assigning `store.state` is not
  saved.

A middleware can dispatch another action from its body. That action runs the whole chain, this middleware
included, and is committed and announced before the first one goes on, so dispatch only for a type the middleware
does not act on again.

## Adding Middleware { #adding-middleware }

Install middleware with [`setup_middleware`](../api/store.md#setup_middleware), once, from the bot's `setup_hook`:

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

It adds each middleware to the chain in the order given, then awaits its `initialize(store)` method when it has
one. That is where a middleware does its async startup: a backend opens, migrations run, saved data loads.
`initialize()` runs on every call, so it must be safe to run twice.

After a bot closes, a call puts a new middleware in the place of the one installed before of the same kind: the
same class, or for a function the same code, so a closure a factory builds again counts. The second of a kind
in one call takes the place of the second installed. A restart in the same process needs exactly that:
discord.py cannot log a closed bot in again, so the new bot's `setup_hook` builds every middleware again, and the
chain comes out as a fresh process builds it, with no middleware left holding the old bot.

While one bot runs, a middleware is added beside any of its kind, so two cogs that each install their own both run.
The store sees a bot's close once the bot has sent a view or been given to [`PersistenceMiddleware(bot=)`](../api/persistence.md#persistencemiddleware). A bot
that closes before either has the next call's middleware added beside the old ones, so each runs twice.

- A middleware that keeps state of its own starts fresh when a call passes a new instance. Pass the same object
  to keep it.
- [`UndoMiddleware`](../api/store.md#undomiddleware), `PersistenceMiddleware`, [`LoggingMiddleware`](../api/store.md#loggingmiddleware), and [`DirectWriteCheck`](../api/store.md#directwritecheck) are one per store: a new one always takes
  the installed one's place. `PersistenceMiddleware` keeps its open backends and takes the new instance's bot.
- [`store.has_middleware()`](../api/store.md#has_middleware) answers whether one is installed. Given a class, any instance of it or of a subclass counts.
  Given a function, one built from the same code counts, and a `functools.partial` counts as the function it wraps.

!!! warning "Cogs do not install middleware"
    Middleware install belongs to the bot author, not a cog. A cog that called `setup_middleware(...)` inside its
    own `setup(bot)` would change the bot's store without the author knowing. Name the middleware the cog needs
    in its docstring instead, and let the bot's `setup_hook` install it.

## Built-in Middleware { #built-in-middleware }

| Middleware | What it does | Its page |
|---|---|---|
| `LoggingMiddleware` | Logs every action | [below](#logging-middleware) |
| `UndoMiddleware` | Records each change a view's actions make | [Undo and Redo](state/undo.md#undo-middleware) |
| `PersistenceMiddleware` | Saves state and restores panels after a restart | [Setup and Shutdown](persistence/setup.md) |
| `DirectWriteCheck` | Reports state changed without an action, while you develop | [below](#direct-write-check) |

### Logging Middleware { #logging-middleware }

```python
from cascadeui import LoggingMiddleware, setup_middleware

await setup_middleware(LoggingMiddleware())
```

It logs each action's type, its source, and its payload's keys (never the values) on the `cascadeui.actions`
logger, at `INFO` by default. The `level` is the level the lines are written at, not a filter:
`LoggingMiddleware(level="DEBUG")` keeps routine traffic out of an INFO log. [`setup_logging()`](../api/utilities.md#setup_logging) installs one at
`INFO` when none is installed (`actions=False` leaves it out, and `actions="DEBUG"` picks the level), so a
`setup_middleware(LoggingMiddleware(level="DEBUG"))` after it takes its place.

### Finding Direct Writes { #direct-write-check }

`self.scoped_state["count"] = 99` changes the store with no action behind it, so nothing redraws, undo cannot take
it back, and it may never be saved. Nothing raises either, which makes it hard to find. Turn the check on while you
develop:

```python
from cascadeui import DirectWriteCheck, setup_middleware

await setup_middleware(DirectWriteCheck())
```

At the next action it logs an error naming what changed, such as `application['scoped']['user:1']['count']`, and
never the values. A slot added, replaced, or deleted whole (`store.state["application"]["score"] = 5`) is named too. A
write made to a scoped entry that does not exist yet goes nowhere, so there is nothing to find.

It writes every slot out around each action, about 80 ms with 30,000 users, so leave it off a live bot.

## Custom Middleware Examples { #custom-middleware-examples }

### Rate Limiting { #rate-limiting }

```python
import time

_last_vote = {}


async def one_vote_a_second(action, state, next_fn):
    if action["type"] == "VOTE_CAST":  # (1)!
        user = action["payload"]["user"]
        now = time.monotonic()  # (2)!
        if now - _last_vote.get(user, float("-inf")) < 1.0:
            return state
        _last_vote[user] = now
    return await next_fn(action, state)
```

1. It acts on its own action type only, and every other action, the library's included, passes on.
2. A change to the system clock does not move a monotonic clock.

### Action Validation { #action-validation }

```python
async def require_amount(action, state, next_fn):
    if action["type"] == "DONATION_MADE":
        amount = action["payload"].get("amount")
        if not isinstance(amount, int) or amount <= 0:
            raise ValueError(f"DONATION_MADE needs a positive whole amount, got {amount!r}")
    return await next_fn(action, state)
```

Raised before `next_fn`, the error stops the action and reaches the code that dispatched it, so a mistake fails
where it was made. To correct a value instead, change the action as in [Changing an Action](#changing-an-action).

### Analytics { #analytics }

Work that follows a change belongs in a `store.on()` hook, not after `next_fn`:

```python
from cascadeui import get_store


async def record_purchase(action, state):
    await send_to_analytics(action["payload"])


get_store().on("PURCHASE_COMPLETED", record_purchase)
```

The panel that dispatched an action redraws once the chain returns, so a middleware awaiting a one-second call
after `next_fn` makes the person who clicked wait a second for the panel to change. A hook runs after that redraw.
See [Code That Runs After an Action](state/batching.md#event-hooks).

## Middleware Order { #middleware-order }

Middleware runs in the order passed to `setup_middleware`, and each one sees the action as the middleware before
it passed it on.

```python
await setup_middleware(
    LoggingMiddleware(),  # (1)!
    one_vote_a_second,
    UndoMiddleware(),
    PersistenceMiddleware(backend=SQLiteBackend("data.db"), bot=self),
)
```

1. First, so it logs the votes `one_vote_a_second` stops as well.

- A `LoggingMiddleware` placed first logs every action, those a later middleware stops included, and logs a
  changed action as it was dispatched. Placed last, it logs what reaches the reducer, as it reaches it.
- `UndoMiddleware` and `PersistenceMiddleware` record what the reducer commits, so their place in the chain
  changes nothing they record.

## Related

- [Store, Actions, and Reducers](state/store.md): what a dispatch does
- [Batching, Hooks, and Computed Values](state/batching.md): code that runs after an action
- [Undo and Redo](state/undo.md): the history `UndoMiddleware` records
- [Setup and Shutdown](persistence/setup.md): installing `PersistenceMiddleware`
