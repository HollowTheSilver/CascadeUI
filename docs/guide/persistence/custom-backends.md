# Custom Backends and Raw SQL

Two jobs live on this page: keeping your bot's own data beside what CascadeUI saves, and writing a backend of your
own. A bot that saves only its panels and slots needs neither, since the [built-in backends](backends.md#backends)
cover those.

## Your Own Data { #custom-tables-and-raw-sql }

| Your data | Where it goes |
|---|---|
| Unrelated to the panels: orders, accounts, match history | a database of your own ([Pattern A](#pattern-a-separate-database-recommended-for-unrelated-domain-data)) |
| Small values you look up by a key | the backend's key-value table ([Pattern B](#pattern-b-kv-escape-hatch-recommended-for-opaque-blobs)) |
| Rows you query, in the database CascadeUI already uses | tables of your own, through raw SQL ([Pattern C](#pattern-c-raw-sql-escape-for-sql-rich-data-co-located-with-cascadeui)) |

Patterns B and C use the backend persistence was set up with:

```python
from cascadeui import get_store

backend = get_store().persistence_manager.application.backend
```

It is `None` when the application namespace is turned off (`application=ApplicationPersistence(backend=None)`).

### Pattern A: A Database of Your Own { #pattern-a-separate-database-recommended-for-unrelated-domain-data }

Open your own connection and keep your own schema. Your tables and their upgrades stay yours, and nothing the
library does at a start or an upgrade reaches them.

### Pattern B: The Key-Value Table { #pattern-b-kv-escape-hatch-recommended-for-opaque-blobs }

```python
import json

await backend.kv_write("ticket_threads", "guild:42:thread:99", json.dumps(data).encode())
raw = await backend.kv_read("ticket_threads", "guild:42:thread:99")  # bytes, or None
async for key, value in backend.kv_scan("ticket_threads", prefix="guild:42:"):
    ...
```

Values are bytes, and the first argument is a namespace name of your choosing: the library never reads or writes
this table. All three built-in backends have it, so the same code runs on each. A write goes straight to the
database, outside the store: it is not batched, not undone, and no subscriber is notified.

### Pattern C: Raw SQL { #pattern-c-raw-sql-escape-for-sql-rich-data-co-located-with-cascadeui }

SQLite and PostgreSQL run SQL you write, on tables you create. Code that may meet [`InMemoryBackend`](../../api/persistence.md#inmemorybackend) checks first:

```python
from cascadeui import Capability

if Capability.RAW_SQL not in backend.capabilities:
    raise RuntimeError("this backend runs no SQL")
```

The engines write parameters differently, and `backend.placeholder_style` says which: `"qmark"` (`?`) on SQLite,
`"numeric"` (`$1`, `$2`) on PostgreSQL.

```python
import time

ph = backend.placeholder_style

await backend.execute("""
    CREATE TABLE IF NOT EXISTS tickets (
        id INTEGER PRIMARY KEY,
        user_id BIGINT NOT NULL,
        content TEXT NOT NULL,
        created_at BIGINT NOT NULL
    )
""")
await backend.execute(
    "INSERT INTO tickets VALUES (?, ?, ?, ?)" if ph == "qmark"
    else "INSERT INTO tickets VALUES ($1, $2, $3, $4)",
    1, user_id, content, int(time.time()),
)
rows = await backend.fetch(
    "SELECT * FROM tickets WHERE user_id = ?" if ph == "qmark"
    else "SELECT * FROM tickets WHERE user_id = $1",
    user_id,
)
```

`fetch()` returns a list of dicts and `fetch_one()` one dict or `None`; a statement that writes, such as
`INSERT ... RETURNING id`, is committed by the time either returns. `executemany(sql, rows)` runs the statement once
for each tuple in `rows`.

<a id="portability-vs-vendor-specific-code"></a>

The SQL reaches the database as written, untranslated. Code meant for both engines keeps to what they share
(`INTEGER`, `BIGINT`, `TEXT`, the usual comparisons, and functions such as `COUNT` and `COALESCE`) and stores a time
as an epoch integer, since the date functions differ. Code for one engine uses that engine's features freely.

### Transactions { #atomic-groups-transactions }

```python
async with backend.transaction():
    await backend.execute(...)
    await backend.execute(...)
# Both committed, or, when the block raised, neither.
```

A `transaction()` opened inside another is a savepoint: when the inner block raises, only its own statements are
rolled back, and the outer block carries on.

What joins a transaction depends on the engine, because SQLite has one connection and PostgreSQL a pool:

![Diagram: one transaction that raises, on each engine. SQLite has one connection: the block, the tasks it starts, and its reads share it, and other tasks wait for it. PostgreSQL has a pool: the block and its tasks share one connection, and everything else runs on others. What shared the block's connection is rolled back, and the rest is kept.](../../assets/guide/persistence/custom-backends/transaction.svg)

| In or beside a `transaction()` block | SQLite | PostgreSQL |
|---|---|---|
| the block's own raw SQL | in it | in it |
| a task the block starts, while the block is open | in it | in it |
| another task's raw SQL | waits for the block, then runs on its own | runs at once, on its own |
| another backend's raw SQL | on its own | on its own |
| `row_upsert()`, `kv_write()`, and the other writes, from the block | raise `RuntimeError` | commit at once, on their own |
| `row_select()`, `kv_read()`, and the other reads, from the block | see the block's rows | do not see them |

A write on its own is kept when the block rolls back. A task the block starts cannot open a `transaction()` of its
own while the block is open (`RuntimeError`), and on PostgreSQL the block and that task share one connection, which
runs one statement at a time: await the task from the block rather than running statements in both at once. Keep
a block short. It holds its connection until it ends, and on SQLite every other command's database calls wait for
it.

### When Raw SQL Is the Wrong Tool { #when-raw-sql-is-wrong }

The panel and slot tables (`cascadeui_persistent_views`, `cascadeui_application_slots`) belong to the library. It
holds their rows in memory while the bot runs, so a row changed past it is not seen until the next start, and the
library's next save of that row writes over the change. Read and change them through persistence's own calls
([Saving Data](saving-data.md), [Migrations, Pruning, and Observability](maintenance.md)).

`InMemoryBackend` runs no SQL (its raw-SQL methods raise `NotImplementedError`), so a test of code that uses
Pattern C runs against a SQLite file in a temporary folder, or a PostgreSQL container.

## Writing a Backend { #writing-a-custom-backend }

A backend is any class with the methods its `capabilities` name. It needs no base class:

```python
from cascadeui import Capability


class MyBackend:
    capabilities = Capability.RELATIONAL | Capability.SCHEMA_META | Capability.OPEN_ROWS

    async def initialize(self) -> None: ...
    async def close(self) -> None: ...

    async def row_upsert(self, namespace, row, key_columns): ...
    async def row_select(self, namespace, where=None): ...
    async def row_delete(self, namespace, where): ...

    async def get_schema_version(self, table): ...
    async def set_schema_version(self, table, version): ...
```

That is every method the library calls for these three flags, and the backend is passed as any other is:
[`PersistenceMiddleware(backend=MyBackend())`](../../api/persistence.md#persistencemiddleware). A `namespace` names one of the library's tables, and a row is a dict
of column names to values. `row_upsert()` replaces the row whose `key_columns` match, and `row_select()` and
`row_delete()` take the rows whose columns equal every value in `where` (`row_select()` with no `where` takes all).
`get_schema_version()` returns `0` for a table with no version recorded.

These methods come from the [`PersistenceBackend`](../../api/persistence.md#persistencebackend-protocol) Protocol, imported from `cascadeui`. It is runtime-checkable, but
`isinstance()` answers `True` only for a class with every member, the raw-SQL ones included, and the library never
asks.

The library relies on five things beyond the methods' shapes. `InMemoryBackend` does all five and is the shortest
backend to read:

1. `row_upsert()` keeps a copy of the row it is given, and `row_select()` returns copies: changing either dict
   afterwards changes nothing stored.
2. `row_delete_where_lt()` never deletes a row whose column is `None`, as SQL's `NULL < value` is never true.
3. `kv_scan()` reads its rows before it yields the first, so a write made inside the loop neither raises nor waits.
4. `row_delete()` matches a `where` built from the values `row_select()` returned (the library deletes a panel's
   row by the key and message ids it read), and a `None` in a `where` matches no row in either call, as SQL's
   `= NULL` never does.
5. [`initialize()`](../../api/persistence.md#persistencebackend-protocol) works again after [`close()`](../../api/persistence.md#persistencebackend-protocol): a bot closed and started again in one process reopens the backend
   it had.

The repository's `tests/test_backends.py` runs these and the rest of the Protocol on each built-in backend through
its `backend` fixture, and a branch there for your class runs them on yours.

Persistence reads back a saved slot another process changed only on [`PostgresBackend`](../../api/persistence.md#postgresbackend) and its subclasses, which hear
PostgreSQL's notifications. A custom backend, including one that wraps a `PostgresBackend`, serves the copy each
process read at its start, as SQLite does. Each save still writes only the entries it changed, so with several
processes on one database another process's changes to other entries stay in the database
([Several Processes](backends.md#cross-process-invalidation)).

The slots table is keyed by `(slot_name, slot_key)`: a slot holding a dict is a row with `slot_key` empty and a row
per entry. File a row under every column `row_upsert()` gets in `key_columns`, not the first alone. A backend that
stores the table in fixed columns needs a text column `slot_key` that is never NULL and defaults to `''`, and
`(slot_name, slot_key)` as its primary key.

A `RAW_SQL` backend on SQLite or PostgreSQL gets that at its first
start, as the library's own do. On any other, the first start on this layout checks: it writes two small rows of one
slot, reads them back, and deletes them, and a backend that did not keep both raises
[`PersistenceSchemaError`](../../api/errors.md#persistenceschemaerror) saying what to add, before any slot is touched.

## Capability Flags { #capability-flags }

| Flag | Methods | The library needs it |
|---|---|---|
| `RELATIONAL` | `row_upsert`, `row_select`, `row_delete` | always |
| `SCHEMA_META` | `get_schema_version`, `set_schema_version` | always |
| `TTL_INDEX` | `row_delete_where_lt` | when a saved slot's [`SlotPolicy`](../../api/persistence.md#slotpolicy) has `ttl_days`, in `slots=` or [`register_slot_policy()`](../../api/persistence.md#register_slot_policy) |
| `KV` | `kv_read`, `kv_write`, `kv_delete`, `kv_scan` | never: only your code calls them ([Pattern B](#pattern-b-kv-escape-hatch-recommended-for-opaque-blobs)) |
| `RAW_SQL` | `execute`, `fetch`, `fetch_one`, `executemany`, `transaction`, `placeholder_style` | for [Pattern C](#pattern-c-raw-sql-escape-for-sql-rich-data-co-located-with-cascadeui), or an [upgrade](#upgrades) |
| `OPEN_ROWS` | none: a promise about rows | for an [upgrade](#upgrades) |

A backend missing a flag the library needs is refused with [`PersistenceConfigError`](../../api/errors.md#persistenceconfigerror) naming the flag, before any of
its methods runs: when [`RegistryPersistence(backend=...)`](../../api/persistence.md#registrypersistence) or [`ApplicationPersistence(backend=...)`](../../api/persistence.md#applicationpersistence) is built, or,
for `PersistenceMiddleware(backend=...)`, when [`setup_middleware()`](../../api/store.md#setup_middleware) runs. `InMemoryBackend` declares every flag but
`RAW_SQL`, and the two SQL backends every flag but `OPEN_ROWS`. An optional
`row_upsert_many(namespace, rows, key_columns)` saves a batch in one call. Without it the library calls
`row_upsert()` once per row.

### Upgrades { #upgrades }

A release now and then changes a table the library owns: the panels table's version 2 added a
`first_unreachable_at` column, and the slots table's version 2 keys it by slot and entry. At a start, an empty table
is recorded at the current version and needs nothing, except that the slots table's key is checked first. A table an
older release filled is brought up to date, and the backend says how.

`OPEN_ROWS` promises that `row_upsert()` keeps columns it has not seen before and `row_select()` returns them, with
`None` for one a row lacks, so the new column needs no statement. `RAW_SQL` lets the library add it with `ALTER
TABLE`. A backend declaring neither stops the start with `PersistenceConfigError` naming both, except at the slots
table's version 2, where the key you added is all it needs.

A backend that creates fixed columns creates the current set, which the SQLite statements in
`cascadeui.persistence.schema` list (`DDL_PERSISTENT_VIEWS`, `DDL_APPLICATION_SLOTS`).

The library's own SQL is written for SQLite and PostgreSQL. On a `RAW_SQL` backend whose `placeholder_style` is
neither `"qmark"` nor `"numeric"`, it sends only that `ALTER TABLE ... ADD COLUMN` and a `SELECT` that looks for the
column first, writes everything else through `row_upsert()`, and leaves tables under
[older names](backends.md#tables-from-older-releases) as they are.
