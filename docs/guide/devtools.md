# DevTools

Two tools for seeing inside a running bot: the `/cascadeui` commands, which answer in one message, and the inspector, a panel of six tabs you click through. Both read the library's store, and only the bot's owner can run them.

![The /cascadeui inspect panel. Kael clicks through its tabs, each drawn in one edit: Overview counts the views and sessions, Views lists the open ones, Sessions their shared data, History the last actions with the view that sent each, and Config the reducers, middleware, and persistence.](../assets/guide/devtools/inspector.svg)

## A Bot for Development { #recommended-dev-bot-setup }

A small bot for working on panels: debug logging, saved data kept in memory, and the commands loaded from the first run.

```python
import discord
from discord.ext import commands

from cascadeui import (
    DevToolsCog,
    InMemoryBackend,
    PersistenceMiddleware,
    setup_logging,
    setup_middleware,
)

TEST_SERVER = discord.Object(id=123456789012345678)  # (1)!


class DevBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True  # (2)!
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        setup_logging(level="DEBUG")
        await setup_middleware(PersistenceMiddleware(backend=InMemoryBackend(), bot=self))
        await self.add_cog(DevToolsCog(self))
        self.tree.copy_global_to(guild=TEST_SERVER)  # (3)!
        await self.tree.sync(guild=TEST_SERVER)


DevBot().run("YOUR_BOT_TOKEN")
```

1. The id of the server you test in.
2. Only the `!cascadeui` prefix form needs it. It is a privileged intent: until Message Content is switched on for the bot in the Discord developer portal, discord.py stops the login with `PrivilegedIntentsRequired`. Leave the line out to use the slash form alone.
3. Discord shows slash commands only once the command tree is synced. Copying them to the test server and syncing there makes them appear in that server at once.

[`InMemoryBackend`](../api/persistence.md#inmemorybackend) keeps what the library saves for as long as the process runs and writes nothing to disk, so every run starts clean. To try a restart, use [`SQLiteBackend()`](../api/persistence.md#sqlitebackend), which saves to `cascadeui.db`.

At `DEBUG`, a click the library answers without running its callback logs one line naming the view, the control's `custom_id`, and the reason:

```text
Dropped a click on FleetPanel ('fleet_place'): the view has closed
```

The reasons are:

- a view that has closed
- a control that is disabled or no longer on the message (the click came from an older render)
- a page, tab, or step the view has turned from since the click ([When the Page Turns](components/layout-rules.md#when-the-page-turns))
- a dropdown choice the control no longer offers, or a row button another entry has replaced
- a page whose data had to load again and came back different
- a repeat of a click still being handled (a double-click, a second Finish or Submit)
- an access check or a control's [`owner_only`](../api/views.md#shared-class-attributes) refusing the person

It is the line to look for when a button seems to do nothing.

## Logging { #customizing-log-output }

[`setup_logging()`](../api/utilities.md#setup_logging) takes `colors=` and `template=`, each a preset name or an object of its own:

| `colors=` | Lines drawn in |
|---|---|
| `"default"` | Red time, yellow function, green logger name |
| `"ocean"` | Blues and cyan |
| `"forest"` | Greens and yellow |
| `"none"` | No color |

| `template=` | Each line shows |
|---|---|
| `"default"` | The time, level, function, logger name, and message |
| `"minimal"` | The level, logger name, and message |
| `"detailed"` | What `"default"` shows, plus the file and line |
| `"compact"` | The time, level, and message |

A name that is no preset raises `ValueError` listing the presets, before the earlier setup is taken down. For anything else, pass a [`ColorScheme`](../api/utilities.md#colorscheme) or a [`FormatTemplate`](../api/utilities.md#formattemplate), and for one JSON object per line in the log file, a [`JSONFormatter`](../api/utilities.md#jsonformatter) as `file_formatter=`:

```python
from cascadeui import ColorScheme, JSONFormatter, setup_logging

setup_logging(
    colors=ColorScheme(info="\x1b[36;1m"),  # cyan INFO lines
    template="minimal",
    file_formatter=JSONFormatter(),
)
```

All four import from the package root, and [API: Utilities](../api/utilities.md#logging) lists every parameter. The file sink writes through a queue on another thread, which formats each record before the `JSONFormatter` sees it, so a traceback lands inside the `message` field. Pass `handler=` a handler of your own, with the `JSONFormatter` set on it, for a separate `exception` key.

### Tracing Clicks { #when-to-enable-tracing }

`setup_logging(trace=True)`, or `/cascadeui trace on` while the bot runs, wraps discord.py's view store so a click that reaches a control whose view is already gone logs a `WARNING` with the store's whole dispatch table. A click whose `custom_id` no control on its message has logs one too, with the ids the message's controls do have. discord.py drops both without a word. At `DEBUG`, it also logs a line for each id the library keeps stable and each item it puts back on a rebuild. A click that routes normally logs nothing.

Turn it on when:

- A click does nothing and the normal log is silent.
- A persistent panel does not answer after a restart, and you want the `custom_id` the click carries beside the ones discord.py holds.

At `DEBUG` a panel that rebuilds on every state change logs often enough to bury the rest, so turn tracing off again once the question is answered.

## The `/cascadeui` Commands { #cascadeui-commands }

<a id="devtoolscog"></a>
Load the cog in `setup_hook`, as the bot above does:

```python
await self.add_cog(DevToolsCog(self))
```

Only the bot's owner can run the commands: the group carries discord.py's `is_owner()` check, which covers every subcommand. Discord has no owner-only setting for slash commands, so the group also sets no default permissions, which shows `/cascadeui` in the command picker only to server administrators. The `!cascadeui` prefix form works for the owner in any server.

[`DevToolsCog.is_owner_tool`](../api/utilities.md#devtoolscog) is `True`. A bot that handles owner-only cogs apart from the rest, syncing them to a control server, say, reads `getattr(cog, "is_owner_tool", False)` rather than the class name, and an owner-only cog of your own can carry the same attribute.

`!cascadeui` with no subcommand lists them all; Discord offers no bare `/cascadeui`. A slash command's reply is visible only to you, except the inspector, which posts in the channel for everyone there, with the ids it shows. A prefix command's reply is always public.

### Views and Sessions { #core-lifecycle-visual-inspector }

| Command | What it does |
|---|---|
| `/cascadeui inspect [scope]` | Opens the [inspector](#inspectorview) for this server, or for the server id `scope` names (`global` or `all` for every server) |
| `/cascadeui views` | Lists the views in this server, a green dot for live and red for one left only in the store |
| `/cascadeui exit <view_id>` | Closes the view whose id starts with `view_id`, or removes it from the store when only the store holds it |
| `/cascadeui exitall` | Closes every view in this server and removes the ones left only in the store |
| `/cascadeui sessions` | Lists the sessions in this server and how many views each holds |
| `/cascadeui clear <session_id>` | Closes every view in the session and removes it |
| `/cascadeui flush` | Writes what persistence is holding now, without waiting |
| `/cascadeui purge` | Removes the store's records of past clicks and modal submissions |
| `/cascadeui reset [confirm]` | Closes every view and empties the store, with `confirm:True` only |

In a direct message, `views`, `sessions`, and `exitall` cover every server. `exit` takes any start of an id that names one view, and asks for more characters when it names two. `reset` covers every server, and also clears every [`@computed`](state/batching.md#computed-values) value and every subscriber's last selected value.

### Registries { #registry-introspection }

| Command | What it does |
|---|---|
| `/cascadeui persistent` | Lists the bot's persistent view classes by module and name, then counts the library's own |
| `/cascadeui unreachable [prune_older_than_days]` | Lists saved panels whose message could not be reached, and for how long. With the number, it re-checks each against Discord and deletes those unreachable that many days |
| `/cascadeui scoped [slot_name]` | Shows a [scoped state](state/scoped.md) slot (default `scoped`), its keys counted by scope |
| `/cascadeui computed [name]` | Lists the `@computed` values and whether each has been read, or reads the one named. A long value is cut |
| `/cascadeui middleware` | Lists the installed middleware in the order an action passes through it |

`unreachable` is the command form of [`prune_unreachable()`](persistence/maintenance.md).

### Diagnostics { #diagnostics }

| Command | What it does |
|---|---|
| `/cascadeui history [limit]` | The last `limit` actions (20 when left out, at most the store's `history_limit`, 100 by default), oldest first, with the view that sent each. When they do not fit one message, the newest that do |
| `/cascadeui perf [action]` | `on`, `off`, `clear`, or `status` (the default) for [profiling](performance.md) |
| `/cascadeui trace [action]` | `on`, `off`, or `status` (the default) for [tracing](#when-to-enable-tracing) |
| `/cascadeui subscribers` | Each subscriber and what it subscribes to: named actions, all actions, or its own undo only |

## The Inspector { #inspectorview }

`/cascadeui inspect` opens a [`TabLayoutView`](patterns/tabs.md) with six tabs. Each person has one inspector per server: opening a second one replaces the first. Every tab ends with a Close button.

<a id="history-tab"></a>
| Tab | Shows | Controls |
|---|---|---|
| **Overview** | The scope, the views and sessions in it, every server's component records, the top-level keys of application state, the store's size, and how full the history is | Refresh, and when they apply Purge Stale, Flush to Disk, and Clear History |
| **Views** | Up to 8 views, each with a green dot for live or red for store-only, its owner, channel, and message, then a View Registry card | A select, Exit Selected, Exit All |
| **Sessions** | Up to 6 sessions, each with its member count, when it was created, and up to five of its shared-data keys | A select, Clear Selected |
| **History** | The last 20 actions, newest first, each with its time, type, and the view that sent it | Refresh |
| **Performance** | Profiling status, sample counts, and timings | Enable or Disable, Export Report, Clear Samples, Refresh |
| **Config** | The reducers, the middleware in order, how many hooks and `@computed` values there are, and persistence | None |

A session's id is the view class and its owner, as `cogs.profile.ProfileView:user_1234:9f2c1a7b`. [Session](state/session.md) explains the parts. Times are Discord timestamps, so each person reads them in their own time zone. The Export Report writes them in UTC.

### Overview { #overview-tab }

On a server-scoped inspector, Overview also counts the views and sessions in every server, and Modals appears when there are any. Purge Stale appears when there are click or modal records to remove, and drops every one but the inspector's own. Flush to Disk appears when persistence is set up, and Clear History when the history holds anything.

### Views and Sessions { #views-tab }

A red dot marks a view the store still lists with nothing behind it, usually one whose close a middleware stopped. Exit Selected and Exit All close live views and remove red ones from the store. The View Registry card counts the live views, the instance-limit index, and the store's subscribers across every server, so on a server-scoped inspector its title says "(all guilds)". <a id="sessions-tab"></a>Clear Selected on the Sessions tab closes every view in the picked session.

### Performance { #performance-tab }

Profiling is off until you click Enable. The tab then shows three cards:

- **Dispatch**: reducer, middleware, notify, hooks, and total times, and the ten most recent actions
- **Subscriber**: the ten slowest subscribers, each by its view's class and the start of its id, as `FleetPanel f3f5d7f0`
- **Refresh**: each view class's edit times

It leaves out only the inspector's own work, so the bot's clicks are counted.

Export Report sends every sample as a Markdown file with the raw JSON at the end, visible only to you. [Performance](performance.md) explains what the numbers mean.

### Config { #config-tab }

The Persistence card is green and names the backend the Registry and Application namespaces each save to, or Opted out, beside the count of saved panels. Without persistence, it is red and reads Disabled. Config has no Refresh button: switch tabs and back to redraw it.

## Scope { #scope-and-filtering }

The inspector shows the views and sessions of the server `/cascadeui inspect` ran in. `scope` widens or moves it: a server id for that server, `global` or `all` for every server.

Opened in a direct message, it shows every server. A view or session from a direct message has no server, so only the every-server scope shows it. A scope that is neither a server id nor a keyword falls back to this server, and Overview's Scope line says which scope you are seeing.

No inspector lists itself or another inspector: the Views and Sessions tabs leave out every inspector, History leaves out this inspector's own actions (those it sent and the two that opened it), and Performance its samples.

## Live Updates { #live-auto-refresh }

The inspector redraws its open tab when a view is created, updated, or closed, when a panel pushes, pops, or replaces a screen, and when a session is created or its data changes. It names those eight actions in [`subscribed_actions`](../api/views.md#shared-class-attributes) and subscribes to nothing else. Its [`state_selector`](../api/views.md#state_selector) returns the ids of the views and sessions it shows, with each session's data keys, not how many there are: a push closes one view and opens another, so the count does not change while the tabs do. A dashboard of your own that watches views it does not own needs the same: select the ids, not a count.

## Opening It From Code { #direct-use }

[`InspectorView`](../api/utilities.md#inspectorview) is a view like any other:

```python
from cascadeui import InspectorView

view = InspectorView(context=ctx, scope_guild_id=ctx.guild.id)
await view.send()
```

Left out, `scope_guild_id` shows every server, where the command defaults to the server it ran in. It takes a server id or a `Guild`.

## Where to Look { #debugging-tips }

| What you see | Where to look |
|---|---|
| A button does nothing | The `DEBUG` line for a dropped click, then `/cascadeui trace on` |
| A view does not update | History shows whether the action was dispatched, `/cascadeui subscribers` whether the view subscribes to it |
| A middleware seems not to run | `/cascadeui middleware`, for the order an action passes through |
| Red dots on the Views tab | Exit All, or `/cascadeui exitall` |
| A saved panel stopped answering after a restart | `/cascadeui unreachable` |
| A click feels slow | The Performance tab |

## Related

- [Performance](performance.md): reading the Performance tab's numbers
- [Session](state/session.md): what a session holds
- [Migrations, Pruning, and Observability](persistence/maintenance.md): `prune_unreachable()` and the daily sweep
- [API: Utilities](../api/utilities.md#logging): every `setup_logging()` parameter
