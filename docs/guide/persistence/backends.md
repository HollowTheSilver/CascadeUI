# Backends

A backend is where persistence keeps what it saves: memory for tests, a SQLite file for a bot that runs as one
process, PostgreSQL for a bot that runs as several. Pass one to [`PersistenceMiddleware(backend=...)`](../../api/persistence.md#persistencemiddleware). With none, the
library uses a SQLite file named `cascadeui.db` ([Setup](setup.md#setup)).

![Diagram: the four tables a SQL backend creates and what writes each. cascadeui_persistent_views gets a panel's row at once when Kael posts the support desk: desk:22, cogs.desk.TicketDesk, message 7001. cascadeui_application_slots gets a saved slot's rows about two seconds after it changes: the scoped slot's own row, and a row for Kael's entry with a count of 3. cascadeui_schema is written at the first start and at each upgrade, and read at every start: the registry table and the slots table both at version 2. cascadeui_kv stays empty: only your own code writes it.](../../assets/guide/persistence/backends/tables.svg)

## Choosing a Backend { #backends }

<a id="built-in-backends"></a>

| Backend | Install | Suits | Your own SQL |
|---|---|---|---|
| [`InMemoryBackend`](../../api/persistence.md#inmemorybackend) | included | tests: nothing outlives the process | no |
| [`SQLiteBackend`](../../api/persistence.md#sqlitebackend) | `pip install "pycascadeui[sqlite]"` | a bot that runs as one process (the default) | yes |
| [`PostgresBackend`](../../api/persistence.md#postgresbackend) | `pip install "pycascadeui[postgres]"` | a bot that runs as several processes on one database | yes |

All three import from `cascadeui`. Your own SQL means `execute()`, `fetch()`, and `transaction()` on
tables of your own ([Custom Backends and Raw SQL](custom-backends.md#custom-tables-and-raw-sql)).

## The Tables { #the-tables-a-sql-backend-creates }

Both SQL backends create four tables and two indexes at their first start:

| Table | Holds | Written |
|---|---|---|
| `cascadeui_persistent_views` | one row per persistent panel | at once, when the panel is sent or closed |
| `cascadeui_application_slots` | one row per saved slot, and one per entry of a slot holding a dict | about 2 seconds after a change ([When a Slot Is Written](saving-data.md#when-a-slot-is-written)) |
| `cascadeui_schema` | each table's version | at the first start and at each upgrade |
| `cascadeui_kv` | keys and values of your own | only by your code ([Pattern B](custom-backends.md#pattern-b-kv-escape-hatch-recommended-for-opaque-blobs)) |

Every table name starts with `cascadeui_`, so one pattern reaches all of them in a backup filter, a grant, or a
query. The two indexes are named `idx_cascadeui_...`. To
keep two deployments apart in one database, give each a prefix:

```python
from cascadeui import PostgresBackend, SQLiteBackend

SQLiteBackend("bot.db", table_prefix="staging_")
PostgresBackend(dsn, table_prefix="staging_")
```

The prefix goes in front of every table and index (`staging_cascadeui_kv`) and, on PostgreSQL, the notification
channel. It takes lower-case letters, digits, and underscores, starting with a letter or underscore, and on PostgreSQL at
most 41 characters, so the channel's name fits PostgreSQL's 63-byte limit. Anything else raises `ValueError` when the
backend is built (`TypeError` for a prefix that is not a str), since PostgreSQL reads a capital differently in different statements and refuses a longer channel.
A new prefix on a database that holds rows starts on new, empty tables, and the old rows stay where they are.

### Tables From Older Releases { #tables-from-older-releases }

The registry and slot tables were once named `persistent_views` and `application_slots`. A start that finds one of
them with the library's columns renames it in place, with its index and version record, in one transaction. A backend
with a `table_prefix` skips this: the prefix came with the current names, so a prefixed database never held the old
ones.

A table of that name without the library's columns is your own and is left alone (logged at INFO). When the old and
new names both hold rows, nothing is renamed: the library uses the new one, and a WARNING names both for you to merge.
On PostgreSQL only the table's owner can rename it, so run the first start after the upgrade as the owner. Another
role's start fails, with the error [Database Privileges](#required-database-privileges) lists.

The slots table's version 2 keys a row by slot and entry. A start on an older slots table moves it there: every slot
is kept, and a slot holding a dict is split into a row per entry, under the table's lock, so two processes starting
together split it once. An entry whose key is over 1,024 bytes, or is not valid text, stays in the slot's own row.

On PostgreSQL this start too needs the table's owner. A release from before version 2 refuses the moved table at its start with [`PersistenceSchemaError`](../../api/errors.md#persistenceschemaerror), so going
back to one takes a copy of the database from before the upgrade.

## SQLite { #sqlite }

```python
from cascadeui import PersistenceMiddleware, SQLiteBackend, setup_middleware

await setup_middleware(PersistenceMiddleware(backend=SQLiteBackend("bot.db"), bot=bot))
```

The first start creates the file. The backend opens it in WAL mode, so another program (a backup, the `sqlite3`
shell) can read it while the bot writes. SQLite cannot tell one process about another's writes, so a bot that runs
as several processes uses PostgreSQL.

## PostgreSQL { #postgresql-backend }

```python
import os

from cascadeui import PersistenceMiddleware, PostgresBackend, setup_middleware

backend = PostgresBackend(os.environ["CASCADEUI_DATABASE_URL"])
await setup_middleware(PersistenceMiddleware(backend=backend, bot=bot))
```

The connection string is a libpq URL. To check the server's certificate, add `sslmode=verify-full` and the
certificate authority's file:

```text
postgresql://user:password@host:5432/mybot?sslmode=verify-full&sslrootcert=/path/to/ca.crt
```

### Database Privileges { #required-database-privileges }

The first start creates the tables, so its role owns them. After that, a role holding only read and write grants
on the tables runs the bot:

```sql
GRANT CONNECT ON DATABASE mybot TO bot_app;
GRANT USAGE ON SCHEMA public TO bot_app;
GRANT SELECT, INSERT, UPDATE, DELETE
    ON cascadeui_persistent_views, cascadeui_application_slots,
       cascadeui_kv, cascadeui_schema
    TO bot_app;
```

Three starts change the tables, and each needs their owner:

| Start | On the read-and-write role |
|---|---|
| The first, on an empty database | [`PersistenceInitError`](../../api/errors.md#persistenceiniterror) naming the table it cannot create |
| The first after an upgrade that changes a table | [`PersistenceSchemaError`](../../api/errors.md#persistenceschemaerror) naming the table and the step. The stored version is unchanged, so the next start tries again |
| The first on a database with the [old table names](#tables-from-older-releases) | `PersistenceInitError`, or with `CREATE` on the schema, `PersistenceSchemaError` naming the old and new names |

Run those as the owner, then go back to the smaller role. On SQLite, access to the file covers all three.

## Several Processes { #cross-process-invalidation }

Processes starting together on an empty PostgreSQL database take turns creating the tables, so each start succeeds.
A start that finds every table waits for no other, and one kept waiting logs a
[WARNING](../troubleshooting.md#postgres-waited-to-create) after 30 seconds.

Each process keeps its own copy of every saved slot in memory, read at its start. A slot holding a dict, such as the
scoped slot, is stored as a row per entry, and a write takes only the entries that changed, so two processes changing
different people's data never write over each other. On PostgreSQL, every write sends a notification through
`LISTEN`/`NOTIFY` to each process listening under the same prefix, and persistence reads the entry it names back into
that process's store:

| The notification | What persistence does |
|---|---|
| Another process wrote an entry | Reads that entry's row and puts it in the store |
| Another process removed an entry | Drops the entry from the store |
| Another process removed a slot | Drops the slot from the store, when this process loaded or saved it |
| It names no slot (an expiry sweep, or a key too long to send) | Reads every slot |
| It is this process's own write | Nothing |
| This process has a change to that entry waiting to be written | Nothing: the waiting write lands after the other process's, and wins. The slot's other entries are still read |

![Diagram: two bot processes sharing one PostgreSQL database. Kael clicks +1 on process A, and Mira clicks +1 on process B half a second later. About 2 seconds after each click, that person's row is written and the other process reads it back, so both hold both counts. When Kael runs /counter in a server process B handles, it opens on Count 3.](../../assets/guide/persistence/backends/processes.svg)

A listening connection that reconnects, and persistence opened again after a close, read every slot, since a
notification sent meanwhile is lost. A read that changed the store dispatches
[`APPLICATION_SLOTS_RELOADED`](../../api/actions.md#application_slots_reloaded) with the slots' names. A view redraws
for it when its [`subscribed_actions`](../../api/views.md#shared-class-attributes) lists it or is `None`, as for any action (see
[What a View Hears](../state/subscribers-slots.md#subscribers)). A read that fails is logged at WARNING and tried again 5
seconds later.

A read takes the rows the notifications named. When so many entries of a slot are waiting that a select for each
would be slower, it reads the whole slot at once. Measured against a local PostgreSQL 16, another process's change to
one person's entry in a scoped slot reached the store in about 3 ms with 10,000 people in the slot, and about 13 ms
with 100,000. Reading the whole slot, as after a reconnect, took about 80 ms and 0.8 seconds.

Two processes that change the same entry before either hears the other each write their own value of it, and the
later write wins. Changes to different entries all land.

SQLite and the in-memory backend send no notifications, so two processes sharing a SQLite file each keep serving their
own copy:

- A process keeps its copy after another process writes a row. Each write still takes only the entries it changed,
  so the other process's people stay in the database and come back at the next start.
- A write that would store what this process last stored is skipped, so setting an entry back to that value, after
  another process changed it, leaves the other process's value in the database.
- The expiry sweep goes by this process's own record, so a slot it recorded as expired leaves its memory even when
  another process has written the row since. The row stays.

To act on notifications yourself, for your own tables or panels another process posted, register a callback. It hears
every notification, this process's own writes included:

```python
def on_invalidate(namespace: str, key: str) -> None:
    cache.pop((namespace, key), None)


backend.set_invalidation_callback(on_invalidate)
```

`namespace` is the table (`cascadeui_application_slots`) and `key` the row's key: a slot's name (once for each
entry a write took), a panel's [`persistence_key`](../../api/views.md#shared-constructor-parameters), or your own key. An empty `key` means the whole table, sent when the key is too long for a
notification (PostgreSQL caps one at 8000 bytes) or when expired slots are swept.

The callback may be a plain function or an `async def`, and must take `(namespace, key)`, or setting it raises
`TypeError`. An error it raises is logged at ERROR naming it, and the next notification still reaches it.

Every 10 seconds the listening connection runs one small query. It reconnects when the connection drops, or when that
query gets no answer within 10 seconds: a NAT or load balancer can drop a connection without telling either end. A
notification sent while it is down never reaches the callback.

A click reaches only the process running its server's shard, so a bot split into processes by shard restores and
checks only the panels on its own shards (a panel in a DM is shard 0's). A bot running every shard, or one whose shard
count is not known when it restores, takes them all.

## Pool { #pool-tuning }

The pool opens 2 connections and grows to 10, with asyncpg's statement cache at 1024. `pool_kwargs` overrides any of
them, and takes any other `asyncpg.create_pool()` keyword:

```python
PostgresBackend(dsn, pool_kwargs={"min_size": 5, "max_size": 20})
```

The listening connection is one more, outside the pool.

## PgBouncer { #pgbouncer-compatibility }

In PgBouncer's `session` mode everything works. In `transaction` mode writes work, but notifications never arrive,
since `LISTEN` needs a session of its own. `listener_dsn` sends that one connection straight to PostgreSQL:

```python
PostgresBackend(
    "postgresql://bot@pgbouncer:6432/bot",
    listener_dsn="postgresql://bot@db:5432/bot",
)
```

With PgBouncer's `max_prepared_statements` at 0, also pass `pool_kwargs={"statement_cache_size": 0}`, or some writes
fail with `prepared statement does not exist`. `statement` mode cannot run a transaction, which every write needs, so
[`initialize()`](../../api/persistence.md#persistencebackend-protocol) raises `PersistenceInitError` there.

When it opens, the backend that saves the slots, and any with a callback set, sends itself one test notification. If
the notification does not come back within two seconds, it logs a WARNING.
