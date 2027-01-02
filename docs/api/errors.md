# API: Errors { #errors }

CascadeUI reports a failure in one of three ways, and the kind says what a bot does about it.

- A mistake in how the library is called raises Python's own `TypeError`, `ValueError`, or `RuntimeError`, where the
  mistake is made. These are programming errors: the fix belongs in the code, so a bot does not catch them.
- A condition a bot may want to handle while it runs raises one of the library's [exception classes](#exception-classes).
- A Discord call that fails raises discord.py's own exceptions. The library catches them with
  [`DISCORD_CALL_ERRORS`](#discord_call_errors) wherever a failed call must not stop the work around it.

A message from the library names the class or function, the value it was given, and, where there is one, a line
starting `Fix:` with the change to make.

## Wrong Input { #wrong-input }

<a id="wrong-input-typeerror-and-valueerror"></a>

A value of the wrong type raises `TypeError`. A bool counts as the wrong type where a number is expected, since `True`
is an `int` in Python. A value of the right type that is out of range, or not one of the options, raises `ValueError`.

Each is raised at the first point the library can judge the value:

| What is checked | When it raises |
|---|---|
| A class attribute (`instance_policy`, `timeout`, `owner_only`, `error_message`, ...), and a hook that cannot take the arguments the library passes it, in the class body or a plain mixin | When the class is defined, usually at import |
| A name that starts with an underscore and replaces one the library's base class uses, in a shape the library cannot call (see [`PrivateNameWarning`](#privatenamewarning)) | When the class is defined |
| A constructor or builder argument (`card()`, `choice_row()`, `Dropdown(...)`, `FormField(...)`) | When the object is built |
| A view whose `__init__` never reaches the library's, such as one that skips `super().__init__()` | When the view is built |
| A screen class whose `__init__` cannot take the keywords `push()`, `pop()`, or `replace()` builds it with | At the call, before anything changes (see [Troubleshooting](../guide/troubleshooting.md#init-cannot-take-the-keywords)) |
| A callable the library calls later (a tab builder, a step `condition`, a validator, a store subscriber), for the arguments it will be called with | When it is passed in |
| `set_class_attribute(name, value)` | At the call, through the same checks as the class attribute, plus a pattern's check that it has room to draw the value (see [`set_class_attribute()`](views.md#set_class_attribute)) |
| An argument to a testing helper (`click()`, `pick()`, `stub_interaction()`), including a click or pick Discord never sends | At the call (see [Testing](testing.md)) |
| The finished component tree (an empty `Container`, a label past 80 characters, two components sharing an id) | At `send()` and `refresh()`, and before a `push()` or `pop()` edit, before the request reaches Discord. See [`validate()`](views.md#validate) |

## Calls From the Wrong Place { #wrong-place }

<a id="calls-made-from-the-wrong-place-runtimeerror"></a>

`RuntimeError` means the library cannot carry out a call from where it was made. Most of these would otherwise wait on
themselves forever, so the library refuses them with a message naming the call and the fix.

**A view's own work, re-entered.**

- `reload()` or `load()` from the view's own `on_load()`, or from `on_return()` or a `rebuild=` or `nav_rebuild`
  hook during a `push()` or `pop()`, and two views whose `on_load()` each reload the other.
- `push()`, `pop()`, `replace()`, `send()`, `exit()`, or `on_timeout()` from inside a `push()` or `pop()` of the same
  view (the new view's `on_return()`, `on_load()`, or a rebuild hook). A parent's `exit()` or `exit_children()` is refused the same
  way from inside a navigation of a view attached to it.
- `push()`, `pop()`, or `replace()` from inside the view's own `send()` (its `on_pre_send()`, `on_load()`, or
  `seed_initial_state()`).
- `PaginatedRegion.show_page()` before the host has rendered the region, or from inside the `on_load()` of a host
  that has no `build_ui()` and so draws by running it, where `set_page()` is the call to make.
- A wizard's [`show_step()`](patterns.md#show_step) from a step's builder, which is drawing the step on screen. Call
  it from a button callback or from `on_step_entered()`.

**A view that is done.**

- `send()` on a view that has closed (`exit()`, a timeout, `stop()`, or an earlier send that failed or was refused),
  on one already being sent, or on one that handed its panel on (a `push()` or `pop()` from it, or a restart that
  restored the panel).
- `push()` or `pop()` on a view that has closed, and `push()`, `pop()`, or `replace()` on one that handed its panel on
  or that a failed `push()` or `pop()` returned.
- `push(view)` or `replace(view)` given an instance already sent, pushed, or closed.
- `send()` on a view built with neither `interaction=` nor `context=`.

**A paginator in the other mode.** `refresh_data()` on a paginator not built by `from_data()`, and `refresh_pages()`
on one not built by `from_cursor()`. Each message names the call to make instead.

**The store.**

- `dispatch()` from inside a reducer, or from a task a reducer started while it runs.
- A middleware that returns without passing on one of the library's own records, such as `VIEW_CREATED`, or passes
  it on under another type. The send
  that registers a view raises it. Once Discord has accepted the message, and during a close, it is logged instead
  ([Short-Circuiting](../guide/middleware.md#short-circuiting) lists the records).
- `undo()` or `redo()` on a view whose store has no `UndoMiddleware`.
- A `BatchContext` entered a second time.

**Modals.**

- `open_modal()` with a modal that already took a submission or timed out, since discord.py never takes a finished
  modal back. Build a new one for each open.
- [`Modal.submit()`](components.md#submit) on a modal whose `on_submit` override does not await
  `super().on_submit(interaction)`, so the validators never ran and no verdict was recorded, and on an input whose
  value property has no storage behind it to write to, which means a discord.py release moved the attribute.

**A wrapped callback on a plain discord.py view.** A callback under `with_loading_state` that answers through
`interaction.response`, which the loading state already used there. Reply with `interaction.followup.send()`. On a
CascadeUI view the callback still has the click's answer.

**Testing.**

- [`click()`](testing.md#click) or [`pick()`](testing.md#pick) on a view with no message, since Discord delivers a
  click only to a message that exists, and [`pushed()`](testing.md#pushed) from a parent with no message, as a push
  edits the message it shows. Send the view first, or give it a message with `stub_message()`.
- `click()` or `pick()` on a view whose message was deleted.
- `click()` or `pick()` on a control the view holds but its message does not show, since no person can click it
  (put the view on its message with `await view.refresh()`), and `click()` on a dynamic button the message shows
  disabled, or on a message that records no components (a mock).
- `pick()` when the installed discord.py cannot read the picks it builds (the callback would get raw ids instead
  of objects) or the server and channel it caches for them.
- A [`StubClient`](testing.md#stubclient) asked to send a request to Discord, which it never connects to. The
  error names the route, and `fetch_channel()` answers from the cache instead. A read from Discord's CDN (an
  upload a restored panel reads back) raises the same way, naming the address.

**Persistence.**

- A backend used before `initialize()` or after `close()`, and a raw-SQL transaction whose backend closed while it was
  open (nothing it wrote was committed).
- A task started inside a `transaction()` that opens one of its own while the outer one is open, and, on SQLite, a
  namespace write made inside the task's own `transaction()`.
- `SQLiteBackend` on an SQLite that cannot turn on WAL journal mode.
- `prune_unreachable()` on a middleware built without `bot=`, and `reattach()` or `prune_unreachable()` from inside a
  running reattach pass or sweep, such as a `REGISTRY_PRUNED` hook.
- `flush_all()` or `close()` from a persistence hook (`on_flush`, `on_error`), and `rehydrate()` or
  `prune_application(slot=)` from an application hook, since each waits for the write the hook runs in. Start the call
  with `asyncio.create_task()` instead (see [Observability](../guide/persistence/maintenance.md#observability)).

## Exception Classes { #exception-classes }

Eight classes, all importable from the package root:

```text
Exception
├── InstanceLimitError
├── PersistenceError
│   ├── PersistenceConfigError
│   ├── PersistenceInitError
│   ├── PersistenceSchemaError
│   └── PersistenceRehydrateError
└── Warning
    ├── UserWarning
    │   └── PrivateNameWarning
    └── DeprecationWarning
        └── CascadeUIDeprecationWarning
```

### `InstanceLimitError(view_type, limit, blocked_user_id=None, scope=None)` { #instancelimiterror }

<a id="instancelimiterror-2"></a>

`send()` builds one when the view's `instance_limit` refuses it:

- under `instance_policy = "reject"`, once the limit is reached
- under `"replace"`, when too few of the person's own views can be replaced. A view they only take part in is not
  theirs to replace, and with `protect_attached`, neither is one other people are attached to
- under `"replace"`, when a view to replace is a persistent panel and the new view is not

`register_participant()` builds one when the person joining already fills the root class's limit, as the owner or a
participant of other views.

Either way the error goes to [`on_instance_limit()`](views.md#on_instance_limit), and the call reports the refusal
without raising: `send()` returns `None` and `register_participant()` returns `False`. The default hook replies with
`instance_limit_message`, or `default_message` when that is unset, on the view's interaction or command `ctx` (the
joiner's, when `register_participant()` is given their interaction). A refused player who is not the person reading
the reply, as when a send registers the players it lists, is named instead, with mentions off. The hook raises the
error only on a view with neither, such as one built with `context=channel`, and the error then reaches the caller of
`send()` or `register_participant()`.

An override raises it to hand the refusal to its caller.

- `view_type` (str): the class name of the view that was refused
- `limit` (int): the limit that was reached
- `blocked_user_id` (int or `None`): the person joining, for a refusal from `register_participant()`. `None` for one
  from `send()`
- `scope` (str or `None`): the `instance_scope` the limit was counted under. `None` for a refusal from
  `register_participant()`
- `default_message` (str, read-only): a rejection worded for who the limit counts: a joiner already taking part
  elsewhere, the server for `"guild"`, everyone for `"global"`, and otherwise the person. It names no class

### Persistence Errors { #persistence-errors }

<a id="exceptions"></a>

"At setup" means inside `setup_middleware(PersistenceMiddleware(...))`, which runs the middleware's `initialize()`.

| Class | Raised when |
|---|---|
| <a id="persistenceerror"></a>`PersistenceError` | Never raised itself. Catch it to handle any persistence failure |
| <a id="persistenceconfigerror"></a>`PersistenceConfigError` | A namespace config (`RegistryPersistence`, `ApplicationPersistence`) or `register_slot_policy()` needs a capability the backend does not declare, such as a saved slot's policy with `ttl_days` on a backend without `Capability.TTL_INDEX`, or, at setup, a pending schema migration needs a backend declaring neither `Capability.OPEN_ROWS` nor `Capability.RAW_SQL` |
| <a id="persistenceiniterror"></a>`PersistenceInitError` | At setup, a backend's `initialize()` failed (the driver's error is its `__cause__`), or a `PersistenceMiddleware()` with no backend configured needs the optional `aiosqlite`, which is not installed |
| <a id="persistenceschemaerror"></a>`PersistenceSchemaError` | At setup, the stored schema is newer than the library, a migration step has no migrator, a migrator raised, renaming a table from its unprefixed name failed, or a backend storing the slots table in fixed columns has no `slot_key` column yet ([Writing a Backend](../guide/persistence/custom-backends.md#writing-a-custom-backend)). A failed migrator or rename leaves the database as it was, and the step runs again on the next start |
| <a id="persistencerehydrateerror"></a>`PersistenceRehydrateError` | At setup, reading the registry or the application slots failed, or a stored slot payload is not valid JSON. A registry row that cannot be restored is not raised: it is skipped and listed under `failed` in [`last_reattach_summary`](persistence.md#last_reattach_summary-and-total_reattach_summary) |

```python
from cascadeui import (
    PersistenceError,
    PersistenceMiddleware,
    PersistenceSchemaError,
    setup_middleware,
)

try:
    await setup_middleware(PersistenceMiddleware(backend=backend))
except PersistenceSchemaError as exc:
    # The stored schema is newer than this library: stop rather than write over it.
    log.critical("Persistence schema too new: %s", exc)
    raise
except PersistenceError as exc:
    log.error("Persistence layer failed to initialize: %s", exc)
    raise
```

### Private Names { #private-names }

Names that start with an underscore belong to the class that defines them, and CascadeUI and discord.py call their
own. A class that defines one of the same name replaces what they call, which plain Python allows without a word.
When a class built on a library view, component, modal, composite, middleware, persistence backend,
`PersistenceManager`, `StateStore`, `EmojiGrid`, `DevToolsCog`, or testing stub is defined, the library compares each
such name with the one it replaces:

| Class | Issued when |
|---|---|
| <a id="privatenamewarning"></a>`PrivateNameWarning` | The replacement has a shape the library could call, or the name is one of discord.py's. The class works while the method keeps the shape it has today, which any minor release (any discord.py release, for its names) can change. A discord.py name replaced in a shape discord.py cannot call, such as an `async def` where it does not await, gets a message saying the class does not work with the discord.py installed |

A replacement of one of the library's own methods in a shape the library could never call raises `TypeError`
instead:

- a value where it calls a method
- a method where it reads a value
- an `async def` where it does not await
- a signature that takes neither the method's required arguments alone nor all of its arguments
- a plain method where the library declares a classmethod, when it cannot take a call made on the class

Either message names the class, the name, and the base. Renaming the method is the fix.

The check reads the names each class body defines. A name an instance gets in `__init__` (`self._name = ...`), an
annotation with no value (a dataclass field), or a name a metaclass or class decorator sets after the class is
created is not seen, and replaces the library's method as it does in plain Python.

A suite that replaces one on purpose filters the warning:

```python
import warnings

from cascadeui import PrivateNameWarning

warnings.filterwarnings("ignore", category=PrivateNameWarning)
```

Code that uses a name a later release removes gets a deprecation warning, attributed to its own line:

| Class | Issued when |
|---|---|
| <a id="cascadeuideprecationwarning"></a>`CascadeUIDeprecationWarning` | A deprecated name is used. A `DeprecationWarning`, so Python hides it outside `__main__` and test runners. [Deprecations](../stability.md#deprecations) shows the filter that fails a test suite on it alone |

## Discord Call Failures { #discord-call-failures }

### `DISCORD_CALL_ERRORS` { #discord_call_errors }

The exceptions a Discord API call raises when the call itself fails, as a tuple for an `except` clause:

- `discord.HTTPException`: Discord answered with an error status
- `discord.RateLimited`: a rate limit would wait longer than the client's `max_ratelimit_timeout` (raised only when
  the client sets one)
- `aiohttp.ClientError`: the connection failed before Discord answered
- `ConnectionError`: the same, when the connection's own error arrives unwrapped (a reset, a broken pipe)
- `asyncio.TimeoutError`: Discord never answered. discord.py sets no timeout of its own, so a request with no reply
  ends after aiohttp's five-minute default

The library catches with it wherever a failed call must not stop the work around it. All but the first are siblings
of `HTTPException`, not subclasses, so `except discord.HTTPException` lets them escape.

```python
from cascadeui import DISCORD_CALL_ERRORS

try:
    await member.send("Your trial has started.")
except DISCORD_CALL_ERRORS as e:
    logger.debug(f"Trial notice not delivered: {e}")
```

A programming error inside the same block (a `NameError`, an `AttributeError`) still raises, which a bare
`except Exception` would log as though the network had failed. An `asyncio.wait_for` or `asyncio.timeout()` expiry
inside the block is caught with the rest, so a block that handles its own timeout differently catches
`asyncio.TimeoutError` in a clause above this one. `discord.InteractionResponded` is not in the tuple: it means the
response slot is already used, which a caller answers with a followup (`respond()` does) rather than tolerates.

Keep database calls out of the block. A database the bot cannot reach often raises `ConnectionError` too, and it
would be handled as a message that did not send:

```python
row = await db.fetchrow("SELECT text FROM notices WHERE user_id = $1", member.id)  # raises as itself

try:
    await member.send(row["text"])
except DISCORD_CALL_ERRORS as e:
    logger.debug(f"Notice not delivered: {e}")
```

## Raised or Logged { #raised-or-logged }

<a id="what-is-raised-and-what-is-logged"></a>

Some failures happen where no caller is waiting to receive them, so the library logs them instead. Where each one goes:

| Failure | What happens |
|---|---|
| A component callback raises | The view's [`on_error()`](views.md#on_error) runs: it logs the error with its traceback and answers the click with `error_message` |
| A dynamic button's `on_click()` raises | Its own [`on_error()`](components.md#dynamic-on_error) does the same |
| A modal's validator, check, or callback raises | The `on_error()` of the view or dynamic button that opened it runs, or the [modal's own](components.md#modal-on_error) when it has one. A modal opened from a slash command with [`open_modal_safe()`](views.md#open_modal_safe) logs the error and replies itself |
| A render from a state change raises (`on_state_changed()`, `build_ui()`, or the refresh it makes) | Logged with its traceback. `dispatch()` does not raise it |
| A hook that runs for a move or an answer raises (`on_page_changed`, `on_tab_switched`, `on_step_entered`, `on_step_exited`, `on_toggle`, `on_field_changed`) | The page, tab, step, section, or answer goes back to what it was, the hook runs once more for what is kept (`on_step_exited` does not), and the error goes where a component callback's goes. From `show_page()`, `show_tab()`, or `show_step()`, it raises to the caller |
| A hook that answers the person raises (`on_validation_failed`, `on_session_ended`, `on_continue_failure`) | The view's `on_error()` runs, so they get `error_message` instead |
| `on_replaced`, `get_nav_state()`, or `restore_nav_state()` raises | Logged as an error with its traceback, and the send or navigation goes ahead |
| `on_closed()` raises | Logged as an error with its traceback, and the close finishes |
| `refresh()` or `reload()` meets a deleted message, a 429, a stalled edit, a dropped connection, or an expired ephemeral token | Nothing is raised: the call returns a [`RenderOutcome`](views.md#renderoutcome), a deleted message closes the view, and a dropped connection also sets [`refresh_degraded`](views.md#refresh_degraded). Any other Discord error, such as a 400 or a 403, is raised |
| `send()` meets a Discord error | The send rolls back, leaving no state and no live view, and the error is raised. A failure in the bookkeeping after the message is live is logged instead, and `send()` returns the message |
| `push()` or `pop()` meets a Discord error | The navigation rolls back, and the current view stays live on the message. A body Discord refused (code 50035) is then raised. Any other failure is not: the call returns the view it discarded, and [Known Limitations](../guide/known-limitations.md#transport-failures-degrade-quietly) lists the routes it tries first |
| A saved slot holds a value JSON cannot, such as a `set` | That entry is left out of the save and logged as an error naming it, and the rest of the slot is saved |
| A persistence write fails | Logged, reported to an [`on_error` hook](persistence.md#register_hook), and retried with backoff while the rows stay queued. After five failures in a row the retries pause until the next action that can change a slot. Nothing is raised into `dispatch()` |

Errors go to discord.py's log, which `bot.run()` shows, until [`setup_logging()`](utilities.md#setup_logging) or a
handler of your own listens to the library's. Warnings and the rest are silent until then.
