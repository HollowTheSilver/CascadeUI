# API: Persistence

What a bot keeps across a restart: saved slots of state, and the panels that come back on their messages. The
[Persistence guide](../guide/persistence/index.md) explains each part.

---

## `PersistenceMiddleware(manager=None, *, backend=None, registry=None, application=None, bot=None, migrators=None, restore_concurrency=8, prune_unreachable_after_days=None)` { #persistencemiddleware }

<a id="persistencemiddlewaremanagernone-backendnone-registrynone-applicationnone-botnone-migratorsnone-restore_concurrency8-prune_unreachable_after_daysnone"></a>

The middleware that saves state and restores it. Build it in `setup_hook`, after the cogs that define persistent
panels have loaded, and install it with [`setup_middleware()`](store.md#setup_middleware), which runs
[`initialize()`](#initialize). [Setup and Shutdown](../guide/persistence/setup.md) walks through it.

```python
from cascadeui import PersistenceMiddleware, SQLiteBackend, setup_middleware

await setup_middleware(PersistenceMiddleware(backend=SQLiteBackend("cascadeui.db"), bot=bot))
```

- `manager` (`PersistenceManager`): a manager the caller built and started ([below](#persistencemanager)). The
  other keywords then do nothing: set them on the manager
- `backend` (`PersistenceBackend`): serves each namespace `registry=` and `application=` leave out. With none of
  the three given, both namespaces use `SQLiteBackend("cascadeui.db")`
- `registry` ([`RegistryPersistence`](#registrypersistence)), `application`
  ([`ApplicationPersistence`](#applicationpersistence)): one namespace's settings, over `backend`. A config with
  `backend=None` turns that namespace off
- `bot` (`discord.Client`): restores persistent panels onto their messages, listens for deleted messages, and closes
  persistence when the bot closes, a SIGTERM included ([`close()`](#close)). Without it only saved data comes back,
  and closing at shutdown is the caller's job
- `migrators` (dict): `{"schema": {...}, "kwargs": {...}}`, each mapping `(name, from_version)` to a migrator, a
  plain `def` or an `async def`, registered when persistence starts as [`@register_migrator`](#register_migrator)
  and [`@register_kwargs_migrator`](#register_kwargs_migrator) register them. A key the decorator would refuse
  raises when the middleware is built. A `"kwargs"` pair holding another migrator keeps it, with a warning
- `restore_concurrency` (int, `8`): how many panels a restore fetches at a time, and how many it repaints at a time
  after the gateway is ready. Panels in one channel repaint one at a time, whatever the value
- `prune_unreachable_after_days` (int or float, `None`): runs [`prune_unreachable()`](#prune_unreachable) with this
  cutoff once the gateway is ready and daily after, until persistence closes. At least `1`, and needs `bot=`.
  [Rows That Stay Unreachable](../guide/persistence/maintenance.md#rows-that-stay-unreachable) explains it

Raises `TypeError` for:

- a `restore_concurrency` that is not an int
- a `prune_unreachable_after_days` that is not an int or a float (a bool included)
- a `bot` that is not a `discord.Client`
- a `migrators` that is not a dict of that shape

Raises `ValueError` for:

- a `restore_concurrency` below `1`
- a `prune_unreachable_after_days` below `1`, NaN, or infinite, or given without `bot=`
- a `migrators` key other than `"schema"` and `"kwargs"`
- a `"schema"` step the migration never takes or another migrator holds

Turning every namespace off is allowed.

A subclass that defines `flush_all()` or `close()` raises `TypeError` when its class is defined: the library calls
neither on the middleware, and both belong to the manager ([`flush_all()`](#flush_all), [`close()`](#close)).

### `MAX_RETRIES` { #max_retries }

`5`: a namespace whose write fails this many times in a row logs CRITICAL and stops trying until the next action
that can change a slot, which writes the waiting rows. The waits between tries are 1, 2, 4, then 8 seconds.
[Observability](../guide/persistence/maintenance.md#observability) lists what each failure logs.

### `initialize(store)` *(async)* { #initialize }

<a id="async-initializestore"></a>

The start, which [`setup_middleware()`](store.md#setup_middleware) runs:

1. Open the backends.
2. Apply schema migrations.
3. Read both namespaces into the store.
4. Listen for deleted messages (with `bot=`).
5. Set `store.persistence_manager`.
6. Start the expiry sweep and the unreachable sweep, when configured.
7. Restore the persistent panels (with `bot=`).

[What `setup_middleware()` Runs](../guide/persistence/setup.md#what-setup-middleware-runs) goes through each
step. A start that raises closes the backends it opened before the error goes on, and the next
`setup_middleware()` call starts over with the settings it passes.

A later call runs none of it again. It reopens persistence when it has closed and restores the panels a closed bot
left, which is how the new bot of a restart in the same process gets them back
([Restarting in the Same Process](../guide/persistence/setup.md#restarting-in-the-same-process)). With `manager=`,
it skips the steps the caller ran and still starts the manager's sweeps.

Raises ([Exception Classes](errors.md#exception-classes)):

- `PersistenceInitError` when the default `SQLiteBackend` needs `aiosqlite` and it is not installed, or a backend
  cannot open
- `PersistenceConfigError` when a pending schema migration needs a backend that declares neither `OPEN_ROWS` nor
  `RAW_SQL`
- `PersistenceSchemaError` when the stored schema is newer than the library, a step has no migrator, or a custom
  backend does not keep a row per `(slot_name, slot_key)`
- `PersistenceRehydrateError` when a saved row cannot be read back

---

## Namespaces { #per-namespace-configuration }

The two kinds of saved data, each with its own backend. [Two Namespaces](../guide/persistence/setup.md#per-namespace-configuration)
explains them. Each config checks its backend's [capabilities](#capability) when it is built, and raises
`PersistenceConfigError` naming a missing flag.

### `RegistryPersistence(backend)` { #registrypersistence }

<a id="registrypersistencebackend"></a>

The persistent panels: one row per `persistence_key`, kept until the panel retires or a prune deletes it.
`backend=None` turns the namespace off, and persistent panels then work but do not survive a restart. The backend
needs `RELATIONAL` and `SCHEMA_META`.

### `ApplicationPersistence(backend, slots={})` { #applicationpersistence }

<a id="applicationpersistencebackend-slots"></a>

The saved slots of `state["application"]`. `slots` maps a slot name to its [`SlotPolicy`](#slotpolicy), and a slot
with none uses `SlotPolicy()`, which saves nothing. A slot holding a dict is stored as a row per entry, and a change
writes only the entries it changed ([Several Processes](../guide/persistence/backends.md#cross-process-invalidation)).

`backend=None` turns the namespace off. The backend needs `RELATIONAL` and `SCHEMA_META`, and `TTL_INDEX` when a
saved slot has `ttl_days`. Raises `TypeError` for a `slots` that is not a dict, a key that is not a str, or a
value that is not a `SlotPolicy`.

### `SlotPolicy(ttl_days=None, persistent=False)` { #slotpolicy }

<a id="slotpolicyttl_daysnone-persistentfalse"></a>

How one slot is kept. [Ways to Mark a Slot](../guide/persistence/saving-data.md#slot-policies) compares it with
`persistent_slots` and `access_slot(..., persistent=True)`, which save a slot too.

- `persistent` (bool, `False`): saves the slot. `False` adds nothing: `persistent_slots` or
  `access_slot(..., persistent=True)` still save it, and a policy does not take that back
- `ttl_days` (int, `None`): the slot expires this many days after its last change, and the daily sweep deletes it
  from storage and from the running bot ([Expiry](../guide/persistence/saving-data.md#expiry)). `None`: it never
  expires

Raises `TypeError` for a `ttl_days` that is not an int (a bool included) or a `persistent` that is not a bool.
Raises `ValueError` for a `ttl_days` below `1`, and for one with `persistent=False`: a slot kept in memory has
nothing to expire.

---

## `PersistenceBackend` (Protocol) { #persistencebackend-protocol }

A backend is any class with a `capabilities` attribute and the methods its flags name. It needs no base class.
[Writing a Backend](../guide/persistence/custom-backends.md#writing-a-custom-backend) builds one.

```python
from typing import Any, AsyncIterator, ClassVar

from cascadeui import Capability


class MyBackend:
    capabilities: ClassVar[Capability] = (
        Capability.RELATIONAL | Capability.SCHEMA_META | Capability.OPEN_ROWS
    )

    # Every backend
    async def initialize(self) -> None: ...
    async def close(self) -> None: ...

    # Capability.RELATIONAL
    async def row_upsert(
        self, namespace: str, row: dict[str, Any], key_columns: list[str]
    ) -> None: ...
    async def row_select(
        self, namespace: str, where: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]: ...
    async def row_delete(self, namespace: str, where: dict[str, Any]) -> int: ...

    # Capability.SCHEMA_META
    async def get_schema_version(self, table: str) -> int: ...
    async def set_schema_version(self, table: str, version: int) -> None: ...

    # Optional: a write's rows in one call
    async def row_upsert_many(
        self, namespace: str, rows: list[dict[str, Any]], key_columns: list[str]
    ) -> None: ...

    # Capability.TTL_INDEX
    async def row_delete_where_lt(
        self, namespace: str, column: str, value: Any
    ) -> int: ...

    # Capability.KV (only your own code calls these)
    async def kv_read(self, namespace: str, key: str) -> bytes | None: ...
    async def kv_write(self, namespace: str, key: str, value: bytes) -> None: ...
    async def kv_delete(self, namespace: str, key: str) -> None: ...
    async def kv_scan(
        self, namespace: str, prefix: str = ""
    ) -> AsyncIterator[tuple[str, bytes]]: ...

    # Capability.RAW_SQL
    placeholder_style: str  # how a statement marks parameters, after PEP 249
    async def execute(self, sql: str, *params: Any) -> int: ...
    async def executemany(self, sql: str, params_list: list[tuple]) -> int: ...
    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]: ...
    async def fetch_one(self, sql: str, *params: Any) -> dict[str, Any] | None: ...
    def transaction(self): ...  # an async context manager, a Transaction
```

A flag the library needs and the backend does not declare raises `PersistenceConfigError` naming it, before any
backend method runs: when a namespace config is built, or, for `PersistenceMiddleware(backend=...)`, when
`setup_middleware()` runs. A flag declared without its methods is not caught there: the first call raises
`AttributeError` naming the method. The Protocol is `@runtime_checkable`, but `isinstance()` tests every member,
the raw-SQL ones included, so a backend without the raw-SQL methods fails it. The library never runs that check.

A backend owes five things beyond the signatures, all kept by `InMemoryBackend`, the reference implementation:

1. **Copies**: `row_upsert` and `row_upsert_many` store a copy of each row, and `row_select` returns copies, so
   changing either dict changes nothing stored.
2. **Expiry skips no-expiry rows**: `row_delete_where_lt` never deletes a row whose column is missing or `None`.
3. **Scans read first**: `kv_scan` reads its rows before it yields the first, so a write inside the loop neither
   raises nor waits.
4. **Deletes match what was read**: `row_delete` matches a `where` built from the values `row_select` returned, and
   a `None` in a `where` matches no row in either call.
5. **Reopen**: `initialize()` works again after `close()`, since a restart in the same process reopens persistence
   on the same backend objects. `close()` runs inside the bot's close, which waits up to ten seconds for it, then
   logs a warning and goes on.

Without `row_upsert_many` a write calls `row_upsert` once per row. The SQL backends write a batch in one
transaction.

### `Capability` { #capability }

The flags a backend declares, combined with `|`. [Capability Flags](../guide/persistence/custom-backends.md#capability-flags)
explains each.

| Flag | Methods | Needed by |
|---|---|---|
| `RELATIONAL` | `row_upsert`, `row_select`, `row_delete`, and the optional `row_upsert_many` | Both namespaces |
| `SCHEMA_META` | `get_schema_version`, `set_schema_version` | Both namespaces |
| `TTL_INDEX` | `row_delete_where_lt`, on an indexed expiry column | A saved slot with `ttl_days`, in `slots=` or [`register_slot_policy()`](#register_slot_policy) |
| `KV` | `kv_read`, `kv_write`, `kv_delete`, `kv_scan` | Nothing: only a bot's own code calls them |
| `RAW_SQL` | `execute`, `executemany`, `fetch`, `fetch_one`, `transaction()`, `placeholder_style` | A schema migration, unless the backend declares `OPEN_ROWS`. When declared, the library also uses it to rename tables still under their old names and to write the unreachable stamp |
| `OPEN_ROWS` | None: rows are open mappings, an unknown column round-trips and a missing one reads `None` | A schema migration, unless the backend declares `RAW_SQL` |

A schema migration skips its change on an `OPEN_ROWS` backend, where a new column alters nothing, and runs it
through raw SQL on a `RAW_SQL` one. When a migration is pending, a backend declaring neither raises
`PersistenceConfigError` during [`initialize()`](#initialize), except for the slots table, which asks only that a row
is kept per `(slot_name, slot_key)`. A backend with nothing to migrate is never asked for either flag.

### `Transaction` { #transaction }

What `transaction()` returns: an async context manager whose block commits when it ends and rolls back when it
raises. Its raw-SQL calls go through the backend inside the block.
[Transactions](../guide/persistence/custom-backends.md#atomic-groups-transactions) uses it.

---

## Built-in Backends { #built-in-backends }

[Choosing a Backend](../guide/persistence/backends.md#backends) compares them.

| Backend | Install | Capabilities | `placeholder_style` |
|---|---|---|---|
| `InMemoryBackend` | Built in | All but `RAW_SQL` | `"n/a"` |
| `SQLiteBackend` | `pip install "pycascadeui[sqlite]"` | All but `OPEN_ROWS` | `"qmark"` (`?`) |
| `PostgresBackend` | `pip install "pycascadeui[postgres]"` | All but `OPEN_ROWS` | `"numeric"` (`$1`) |

`placeholder_style` names how a raw-SQL statement marks its parameters, after PEP 249. The two SQL backends import
from `cascadeui` only when their driver is installed: without it the import raises `ImportError` with the `pip
install` line above.

### `InMemoryBackend()` { #inmemorybackend }

Rows in a dict, gone when the process ends: for tests and bots that need nothing kept. Its rows are open mappings
(`OPEN_ROWS`). It declares no `RAW_SQL`, and its raw-SQL methods raise `NotImplementedError`.

### `SQLiteBackend(db_path="cascadeui.db", *, table_prefix="")` { #sqlitebackend }

<a id="sqlitebackenddb_pathcascadeuidb-table_prefix"></a>

One `aiosqlite` connection to the file at `db_path`, in WAL mode with `synchronous=NORMAL` and a five-second busy
timeout. Its rows have fixed columns, so a schema change needs a migrator. [SQLite](../guide/persistence/backends.md#sqlite)
covers it.

- `table_prefix` (str): put before every table and index name the backend creates and queries, so two deployments
  share one database apart ([The Tables](../guide/persistence/backends.md#the-tables-a-sql-backend-creates))

Raises `TypeError` for a `table_prefix` that is not a str, and `ValueError` for one with anything but lower-case
letters, digits, and underscores, or one starting with a digit.

### `PostgresBackend(dsn, *, pool_kwargs=None, table_prefix="", listener_dsn=None)` { #postgresbackend }

<a id="postgresbackenddsn-pool_kwargsnone-table_prefix-listener_dsnnone"></a>

An `asyncpg` pool storing JSONB, with one more connection that listens for every write's `NOTIFY`. Each process on
the database hears the others' writes, and persistence reads a saved slot another process changed back into the
store: the backend for a bot that runs as several processes.
[PostgreSQL](../guide/persistence/backends.md#postgresql-backend) covers it.

```python
from cascadeui import PostgresBackend

backend = PostgresBackend("postgresql://user:pass@host/db?sslmode=verify-full")
```

- `dsn` (str): a libpq connection URL
- `pool_kwargs` (dict): replaces the pool's defaults (`min_size=2`, `max_size=10`, `statement_cache_size=1024`) key
  by key, and passes any other `asyncpg.create_pool()` keyword on ([Pool](../guide/persistence/backends.md#pool-tuning))
- `table_prefix` (str): as on `SQLiteBackend`, and it prefixes the notification channel too, so it takes at most 41
  characters
- `listener_dsn` (str): the connection URL for the listening connection, `dsn` when left out. Behind PgBouncer in
  transaction mode it points that connection straight at PostgreSQL
  ([PgBouncer](../guide/persistence/backends.md#pgbouncer-compatibility))

Raises:

- `TypeError` for a `dsn` that is not a str, and `ValueError` for an empty one
- `TypeError` for a `pool_kwargs` that is not a dict
- `TypeError` and `ValueError` for a `table_prefix`, as `SQLiteBackend` does
- `ValueError` for a `table_prefix` over 41 characters (the notification channel would pass PostgreSQL's 63-byte
  limit, which refuses every write's notification)
- `TypeError` for a `listener_dsn` that is not a str, and `ValueError` for an empty one

`initialize()` creates only the tables and indexes that are missing, so a role without `CREATE` on the schema runs
against tables the owner made, and a missing one the role cannot create raises `PersistenceInitError` naming it
([Database Privileges](../guide/persistence/backends.md#required-database-privileges)). It also runs one
transaction and raises `PersistenceInitError` when the server closes the connection at it, as PgBouncer in
statement mode does.

#### `set_invalidation_callback(callback)` { #set_invalidation_callback }

Calls `callback(namespace, key)` for each write's notification, this process's own included: `namespace` is the
table and `key` the row's key (for a saved slot its name, once for each entry a write took), or `""` for the whole
table (a key too long for a notification, or the expiry sweep). It may be a plain `def` or an `async def`.

An error it raises is logged at ERROR naming it, and an `async def` still running when the backend closes is
cancelled. `None` clears it. [Several Processes](../guide/persistence/backends.md#cross-process-invalidation)
uses it.

Setting one on an open backend, or opening a backend with one set, sends a test notification, and a WARNING is
logged when it does not come back within two seconds. Persistence makes the same check on the backend it saves slots
to, with or without a callback. Raises `TypeError` for a callback that is not callable or
cannot take `(namespace, key)`.

#### `listener_poll_seconds`, `listener_retry_seconds` { #listener_poll_seconds }

Class attributes a subclass may override. `listener_poll_seconds` (`10.0`) is the time between checks of the
listening connection. Each check runs one small query on it, and a query with no answer within 10 seconds counts as a
drop, so a lower value reconnects sooner for one round trip more per check. `listener_retry_seconds` (`5.0`) is the
wait before reconnecting after an error.

---

## Migrations { #migrations }

[Migrations, Pruning, and Observability](../guide/persistence/maintenance.md) explains both kinds.

### `@register_kwargs_migrator(view_class_qualname, from_version)` { #register_kwargs_migrator }

<a id="register_kwargs_migratorview_class_qualname-from_version"></a>

Registers a migrator for what a panel class stores: its constructor's keywords. A restore runs it for a row whose
`kwargs_schema_version` is older than the class's, and passes on what it returns.
[Changing a Panel's Arguments](../guide/persistence/maintenance.md#kwargs-migrations-for-persistentview-subclasses)
shows one.

```python
from cascadeui import register_kwargs_migrator


@register_kwargs_migrator("bot.cogs.tickets.TicketDesk", from_version=1)
def rename_channel(kwargs):
    kwargs["channel_id"] = kwargs.pop("target_channel_id")
    return kwargs
```

- `view_class_qualname` (str): the class as the row stores it, `f"{module}.{cls.__qualname__}"`
- `from_version` (int): the `kwargs_schema_version` the migrator starts from

The migrator takes `(kwargs)` and returns the new dict, as a plain `def` or an `async def`.

Raises `TypeError` for:

- a migrator that is not callable or cannot take `(kwargs)`
- a `view_class_qualname` that is not a str
- a `from_version` that is not an int

Raises `ValueError` for an empty name or a `from_version` below 1, which no saved row would find, and for a pair
already registered. A row whose version no migrator reaches is logged at WARNING and left on disk, not restored.

### `@register_migrator(table, from_version)` { #register_migrator }

<a id="register_migratortable-from_version"></a>

Registers a schema migrator for one of the library's tables, run when the stored version equals `from_version` and
the library's is higher. Migrators run one step at a time until the versions match. Every step a release takes is
the library's own ([The Library's Own Tables](../guide/persistence/maintenance.md#migrations)): this is how the
library registers them. The migrator takes `(backend)`, as a plain `def` or an `async def`.

Raises `TypeError` for a migrator that is not callable or cannot take `(backend)`, or a `from_version` that is not
an int. Raises `ValueError` for:

- a step the migration never takes: a table other than `cascadeui_persistent_views` and
  `cascadeui_application_slots`, or a `from_version` outside 1 to one below the table's version
- a pair already registered
- a table name from before the `cascadeui_` prefix

### `physical_table(backend, table) -> str` { #physical_table }

<a id="physical_tablebackend-table-str"></a>

The name `backend` gave a library table, its `table_prefix` applied as the backend's own SQL applies it. Raw SQL
against a library table names the table through this, or a prefixed deployment writes to the unprefixed table.

---

## `PersistenceManager` { #persistencemanager }

Restores, prunes, and closes persistence. [`initialize()`](#initialize) builds it, and it is reached as
`get_store().persistence_manager`.

Built directly, as `PersistenceManager(store, registry=None, application=None, bot=None, restore_concurrency=8,
prune_unreachable_after_days=None)`, a namespace left out has no backend. Its three start steps run in order before
`PersistenceMiddleware(manager=...)` takes it: [`initialize_backends()`](#initialize_backends),
`apply_migrations()`, and `rehydrate()`. It checks `restore_concurrency` and `prune_unreachable_after_days` as
`PersistenceMiddleware` does.

A subclass that defines `reattach_persistent_views()` or `reseed_registry_mirror()` raises `TypeError` when its
class is defined: [`reattach()`](#reattach) runs the restore again, and `/cascadeui reset` rebuilds the registry
mirror itself.

### Methods { #persistencemanager-methods }

#### `reattach() -> dict[str, list[str]]` *(async)* { #reattach }

Restores the panels the start could not: a class imported after `setup_middleware()`, such as a cog loaded later,
and a row whose message did not answer. Call it once the class is imported.

A panel already back is not fetched again, and a key a live panel holds is left alone. It registers the dynamic
buttons imported since too. [Panels Loaded
Later](../guide/persistence/panels.md#re-driving-reattach-after-a-runtime-cog-load) shows it.

```python
from cascadeui import get_store

await bot.load_extension("cogs.tickets")
await get_store().persistence_manager.reattach()
```

Returns this pass's five lists of `persistence_key`s, the ones
[What the Restore Reports](../guide/persistence/panels.md#what-the-restore-reports) describes: `restored`,
`skipped`, `failed`, `removed`, `unreachable`. Without `bot=` it returns them empty. It never runs beside
[`prune_unreachable()`](#prune_unreachable): whichever starts second waits. Raises `RuntimeError` when called from
a hook that runs inside either one, such as a `REGISTRY_PRUNED` hook ([below](#prune_unreachable)).

#### `prune_application(*, slot=None, older_than_days=None) -> int` *(async)* { #prune_application }

Deletes saved slots, from storage and from the running bot: its value in `state["application"]` and any write
still waiting for it go too.

- `slot` (str): this one slot, whatever its age
- `older_than_days` (int or float): every slot whose expiry passed more than this many days ago, `0` for every
  expired slot

Returns the number of slots deleted, and dispatches `APPLICATION_SLOTS_PRUNED` when a slot was removed. Passing
neither returns `0`. Before anything is deleted, raises:

- `ValueError` when both are given
- `TypeError` for an `older_than_days` that is not an int or a float (a bool included)
- `ValueError` for an `older_than_days` that is negative or not finite

[Pruning](../guide/persistence/maintenance.md#pruning) covers the four prunes.

#### `prune_registry(*, persistence_keys=None, reason=None) -> int` *(async)* { #prune_registry }

Deletes saved panel rows by key, whatever holds the key, a running panel included. It is for a key no live panel
holds: a live one retires through its own `exit()` ([Closing a Panel for Good](../guide/persistence/panels.md#retiring-a-registration)),
and [`get_active_view(persistence_key=...)`](store.md#get_active_view-persistence_key-optionalany) says whether one
does. A prune that takes a live panel's row logs a warning.

```python
await get_store().persistence_manager.prune_registry(persistence_keys=["tickets:desk"])
```

- `persistence_keys` (list of str): the keys to delete. Left out, every row (rarely wanted). A key named twice is
  pruned once
- `reason` (str): the `reason` of the [`REGISTRY_PRUNED`](actions.md#registry_pruned) it dispatches. Left out,
  `"explicit"`, or `"clear_all"` with no keys

Returns the number of rows its deletes removed, and dispatches `REGISTRY_PRUNED` naming each when one was. Each row
is read first and deleted only while it still names the message that read found, so the action names the row
deleted.

A delete that raises, or is cancelled while it waits, is read back and reported when the row is gone. Two prunes
racing on one row can both report it: a hook that clears its own record does so only while the message it stored
matches ([Cleaning Up Your Own Records](../guide/persistence/maintenance.md#cleaning-up-your-own-records)). Raises
`TypeError` for a `persistence_keys` that is a str or bytes, or holds a key that is not a str.

A restore and the unreachable sweep both delete through this method, so an override sees every prune the library
makes. What an override's `super()` calls report:

- **A call for keys the override was given,** made before it returns, reports the restore's or sweep's `source`, and
  its `reason` when the call passes none. It may be made once per key, retried, or through `asyncio.gather`.
- **Any other call** (another key, one still running after the override returns, or one from a `REGISTRY_PRUNED` hook)
  reports `source="prune_registry"`.

Those `super()` calls delete a row only while it names the message the pass checked, so a panel posted again
meanwhile keeps its row. A key the override removed some other way, or another prune or process deleted while the
pass ran, is reported removed under the pass's `source`, even when the pass is cancelled first. A row still stored
is `failed` for a restore and `kept` for the sweep, and checked again next time.

#### `prune_unreachable(*, older_than_days) -> dict` *(async)* { #prune_unreachable }

<a id="prune_unreachable-older_than_days"></a>

Deletes saved panel rows whose message has stayed out of reach past the cutoff, after looking at each again.
[Rows That Stay Unreachable](../guide/persistence/maintenance.md#rows-that-stay-unreachable) explains it.

```python
result = await get_store().persistence_manager.prune_unreachable(older_than_days=30)
# {"pruned": [...], "gone": [...], "recovered": [...], "kept": [...], "messages": {...}}
```

Each row is fetched again first:

| The fetch | The row | Listed under |
|---|---|---|
| Succeeds | Kept, and its panel restored as `reattach()` restores it | `recovered`, or `kept` when the restore fails |
| Discord answers 404 | Deleted, whatever its age, with `reason="gone"` | `pruned` and `gone` |
| 403, or a channel that holds no messages | Deleted with `reason="unreachable"` when first out of reach before the cutoff, else kept | `pruned`, or `kept` |
| No answer, a rate limit, or a server error | Kept | `kept` |

A row whose key a live panel in this process holds is `kept` without a fetch. So is a row posted again or changed
while the sweep runs, and one the sweep could not read back before deleting. `messages` maps every key in `pruned`
to `{"message_id": ..., "channel_id": ...}` (strings, `None` where the row stored none). A delete that fails part way
is logged as a warning, not raised: the rows deleted before it are listed under `pruned`, the rest under `kept`, and
the recovered panels are still restored.

- `older_than_days` (int or float): the cutoff. `0` is allowed: the second look, not the age, is what makes a
  deletion safe

Returns the empty lists when the registry has no backend. Raises:

- `TypeError` for an `older_than_days` that is not an int or a float (a bool included)
- `ValueError` for one that is negative or not finite
- `RuntimeError` without `bot=`

It never runs beside a [`reattach()`](#reattach) pass: whichever starts second waits. Called from a hook that runs
inside either one, such as a `REGISTRY_PRUNED` hook, it raises `RuntimeError` instead of waiting on itself. From a hook,
start it on a task of its own and do not await that task: the sweep cannot end until the hook returns, so the two would
wait on each other (a warning is logged after a minute). `PersistenceMiddleware(prune_unreachable_after_days=N)` runs it
once the gateway is ready, then daily.

#### `register_slot_policy(name, policy)` { #register_slot_policy }

<a id="register_slot_policyname-policy"></a>

Gives one slot a [`SlotPolicy`](#slotpolicy) after `setup_middleware()` returns. A persistent policy saves the slot
from its next change on, and a slot already saved is written again under the new policy, its expiry included, at
the next action that can change a slot, such as one of your own or a `dispatch_scoped()`. The library's view and
session records do not count. A policy with `ttl_days` starts the daily expiry sweep when it is not running.

Raises:

- `TypeError` for a `name` that is not a str or a `policy` that is not a `SlotPolicy`
- `ValueError` for a slot that has a policy already (one given in `slots=` included)
- `PersistenceConfigError` for a persistent policy with `ttl_days` when the application backend does not declare
  `TTL_INDEX`

#### `get_slot_policy(name) -> SlotPolicy` { #get_slot_policy }

The slot's policy, or `SlotPolicy()` when it has none.

#### `register_hook(name, callback)` { #register_hook }

<a id="register_hookname-callback"></a>

Calls `callback` around each write. `"on_flush"` is called with `(namespace, upsert_count, delete_count)`, the rows
written and deleted, after a write succeeds, and `"on_error"` with `(namespace, exc)` when one raises, its rows already queued for another try.

`namespace` is `"registry"` or `"application"`. Either may be a plain `def` or an `async def`, and runs while its
namespace's writes wait, so a slow one holds back the next write.

For the same reason a hook cannot wait on a call that waits for those writes: `flush_all()` and `close()` from any hook, and `rehydrate()` and
`prune_application(slot=)` from an application hook, raise `RuntimeError`. Start one from the hook with
`asyncio.create_task()` instead, and do not await the task: awaited, it waits on the hook, and after 30 seconds a
WARNING names the hook. `bot.close()` may be called from a hook, and persistence closes once the hook returns.
[Observability](../guide/persistence/maintenance.md#observability) uses both.

Raises `TypeError` for a `name` that is not a str or a `callback` that is not callable or cannot take the hook's
arguments, and `ValueError` for any other name. This `on_error` is persistence's own, apart from a view's
`on_error(interaction, error, item)`.

#### `flush_all()` *(async)* { #flush_all }

Writes every change still batched, now, and leaves persistence running. A write already running finishes first,
with its hooks. Does nothing on a manager no middleware installed.

#### `close()` *(async)* { #close }

<a id="async-close-and-async-flush_all"></a>

Stops the sweeps, writes every change still batched, and closes each backend. A `REGISTRY_PRUNED` hook still running,
or a prune in flight in another task, gets up to five seconds first, since it may write, and a sweep the close cuts
during a delete reads that row back first, up to five seconds more. Each backend's own close gets up to ten seconds,
and one that takes longer is logged and left.

A SQL backend waits up to five seconds for a transaction already running on it, then closes anyway: that transaction
commits nothing, its next statement or its end raises `RuntimeError` saying so, and on `PostgresBackend` its
connection is terminated. Safe to call twice, from two tasks at once.
[Shutdown](../guide/persistence/setup.md#shutdown) explains when it runs.

With `bot=`, it runs when the bot closes, after the bot's own `close()` and even when that raises, and on Linux and
macOS a SIGTERM closes the bot unless the program handles SIGTERM itself. Otherwise it runs when the event loop
persistence opened on ends through `asyncio.run()`. A loop closed by hand without `loop.shutdown_asyncgens()` runs
nothing, so await it there:

```python
await get_store().persistence_manager.close()
```

Changes made while persistence is closed are held in memory and written when it reopens, and the first logs a
warning, since they are lost if the process ends first. It reopens when `setup_middleware()` runs again in the
`setup_hook` of the bot that replaces a closed one in the same process, and the panels the closed bot left come back
through the new one. After a close a SIGTERM started, a new start ends the process instead, once the changes held
since are written.

#### `initialize_backends()`, `apply_migrations()`, `rehydrate()` *(async)* { #initialize_backends }

The start's first three steps, for a manager built directly: open each backend once, apply the schema migrations,
then read both namespaces into the store. [`initialize()`](#initialize) runs them for a manager it builds and raises
what they raise.

### Properties { #persistencemanager-properties }

- `is_rehydrated` (bool): `True` once `rehydrate()` has read the saved data into the store
- `namespaces` (dict): the two configs, keyed by table: `"cascadeui_persistent_views"` to the
  `RegistryPersistence`, `"cascadeui_application_slots"` to the `ApplicationPersistence`
- `backends` (tuple): each backend once, in the order the namespaces name them
- `restore_concurrency` (int), `prune_unreachable_after_days` (int, float, or `None`): the values the middleware
  was given
- `registry` (`RegistryPersistence`), `application` (`ApplicationPersistence`): the two configs
- `last_reattach_summary`, `total_reattach_summary`, `reattach_removed_messages`, `unreachable_since`: below

#### `last_reattach_summary`, `total_reattach_summary` { #last_reattach_summary-and-total_reattach_summary }

`last_reattach_summary` is the most recent pass's five lists (`None` before the first), the restore the unreachable
sweep runs for a reachable row included. `total_reattach_summary` covers every pass: a `dict[str, list[str]]`
built on each read, with each `persistence_key` under the outcome its latest pass gave it, in exactly one list.

Reconcile records kept outside the registry from `total_reattach_summary`, since only the pass that deletes a row
can report it: after a [`reattach()`](#reattach), the latest summary reports nothing removed. A pass's deletions
also dispatch `REGISTRY_PRUNED` with `source="reattach"`, so a hook registered before the pass hears them both ways:
act on one, for instance by skipping that `source`. A row deleted after its pass read it back keeps the outcome that
pass gave it, and the deletion arrives only as `REGISTRY_PRUNED`. A panel that closes while the bot runs retires its
own row, which neither reports: a bot clears its own record of it in the panel's `exit()` or `on_message_delete()`.

#### `reattach_removed_messages` { #reattach_removed_messages }

A dict, built on each read, mapping every key in `total_reattach_summary["removed"]` to the message its row named,
`{"message_id": ..., "channel_id": ...}` (strings, `None` where the row stored none), as the pass checked it. It is
the message `REGISTRY_PRUNED`'s `messages` names for the key, so a record kept for a newer post under the key is not
cleared for an older one. A key a later pass reports otherwise leaves `removed` and this map.

#### `unreachable_since` { #unreachable_since }

A `dict[str, int]`, built on each read, of `persistence_key` to the epoch second the row was first found out of
reach, or the sweep last found its message but could not restore its panel. A key not in it is reachable or never
seen otherwise. It is this process's view: [`prune_unreachable()`](#prune_unreachable) reads the database.
