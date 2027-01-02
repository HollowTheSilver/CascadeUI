# Example Cogs

Twenty working discord.py cogs in the
[`examples/`](https://github.com/HollowTheSilver/CascadeUI/tree/main/examples) folder. Any of them loads into any bot, and each one takes a feature from the guide and builds it out in full.

![Tic-tac-toe in a Discord channel. Kael challenges Mira, and Mira accepts. They take turns on a board of nine buttons, the card naming whose turn it is, until Kael completes the top row: it turns green, and the card says Kael wins the game. A new challenge scrolls the finished game away.](assets/examples/tictactoe.svg)

## Start Here { #start-here }

Six examples, in an order where each adds one idea to the last:

1. [v2_hello_world.py](#v2_hello_worldpy): one button, one number that is kept.
2. [v2_library.py](#v2_librarypy): several screens on one message, with Back.
3. [v2_form.py](#v2_formpy): asking for answers and checking them.
4. [v2_db_navigation.py](#v2_db_navigationpy): rows from a database, and what happens when a load fails.
5. [v2_server_setup.py](#v2_server_setuppy): settings an admin picks for the server, saved.
6. [v2_persistence.py](#v2_persistencepy): a panel that still works after the bot restarts.

After those, take the one closest to what you are building.

## Find an Example { #find-an-example }

| To see | Example | Commands |
|---|---|---|
| **Building a screen** | | |
| A first view, its count kept in the store | [v2_hello_world.py](#v2_hello_worldpy) | `/hello` |
| Tabs, and every interactive builder | [v2_dashboard.py](#v2_dashboardpy) | `/v2dashboard` |
| Boards of buttons and of emoji | [v2_grids.py](#v2_gridspy) | `/daily_chest`, `/grid_gallery` |
| Uploaded images and files | [v2_attachments.py](#v2_attachmentspy) | `/attach_gallery`, `/attach_swap` |
| **Moving between screens** | | |
| Pages behind a menu, with Back | [v2_library.py](#v2_librarypy) | `/v2library` |
| Pages from a list, or fetched one at a time | [v2_pagination.py](#v2_paginationpy) | `/v2pages`, `/v2cursor` |
| Screens that load their rows from a database | [v2_db_navigation.py](#v2_db_navigationpy) | `/tasks` |
| **Asking for answers** | | |
| A form that checks its answers | [v2_form.py](#v2_formpy) | `/v2form` |
| A step-by-step wizard with modals | [v2_wizard.py](#v2_wizardpy) | `/v2wizard` |
| **Settings and saved data** | | |
| A setup panel for a server's admins | [v2_server_setup.py](#v2_server_setuppy) | `/serversetup` |
| A person's settings, with undo | [v2_settings.py](#v2_settingspy) | `/v2settings` |
| A panel and a count that survive a restart | [v2_persistence.py](#v2_persistencepy) | `/v2desk`, `/v2visits` |
| **Many people, or live data** | | |
| A value every view shares | [v2_computed.py](#v2_computedpy) | `/poll` |
| A lobby anyone can join | [v2_lobby.py](#v2_lobbypy) | `/lobby` |
| Two players taking turns | [v2_tictactoe.py](#v2_tictactoepy) | `/tictactoe play` |
| A game with private panels for each player | [v2_battleship.py](#v2_battleshippy) | `/battleship play` |
| A ranked board with avatars | [v2_leaderboard.py](#v2_leaderboardpy) | `/leaderboard` |
| A card its own timer redraws | [v2_player.py](#v2_playerpy) | `/player` |
| **V1 components** | | |
| A settings menu with embeds | [settings_menu.py](#settings_menupy) | `/settings` |
| Screens that share session data | [navigation.py](#navigationpy) | `/navtest` |

## V2 Examples { #v2-examples }

These use the V2 components: a [`StatefulLayoutView`](api/views.md#statefullayoutview) whose message is its tree of containers, sections, and text.

### v2_hello_world.py { #v2_hello_worldpy }

The counter that [Your First Panel](learn/first-panel.md) and [Adding Shared State](learn/shared-state.md) build,
as a cog. The count lives in the store under the person's id, so the same person sees the same count in every
server, and the click writes it with [`dispatch_scoped()`](api/views.md#dispatch_scoped) given a function of the current value. A
[`state_selector`](api/views.md#state_selector) redraws the panel only when the count changes.

**Command:** `/hello`

### v2_dashboard.py { #v2_dashboardpy }

A [`TabLayoutView`](api/patterns.md#tablayoutview) with four tabs. Overview shows [`action_section()`](api/components.md#action_section) and [`key_value()`](api/components.md#key_value), and Modules holds
[`toggle_section()`](api/components.md#toggle_section) switches and a reset behind a [`Collapsible`](api/components.md#collapsible).

Controls has the interactive builders: [`tab_nav()`](api/components.md#tab_nav), [`button_row()`](api/components.md#button_row) with [`RowButton`](api/components.md#rowbutton) entries, [`toggle_button()`](api/components.md#toggle_button),
[`cycle_button()`](api/components.md#cycle_button), and [`choice_row()`](api/components.md#choice_row). Its Save button keeps them for the person's next dashboard, after a restart too. About links out with [`link_section()`](api/components.md#link_section). Pairs with
[Tabs](guide/patterns/tabs.md) and [Choice and Toggle Controls](guide/components/choice-controls.md).

**Command:** `/v2dashboard`

### v2_settings.py { #v2_settingspy }

A settings panel: a [`MenuLayoutView`](api/patterns.md#menulayoutview) hub whose Appearance, Notifications, Locale, and Server buttons push a screen
each. The settings live in the store for each person (the Server screen's for each person in each server), with a
live theme switch, Undo on the notification toggles, a `SETTINGS_UPDATED` reducer, and [`with_confirmation`](api/components.md#with_confirmation) on Reset
All.

With persistence set up, the settings outlast a restart. The panel shares its state with
settings_menu.py, so with both open a change in one redraws the other. Pairs with [Menu](guide/patterns/menu.md) and [Undo](guide/state/undo.md).

**Command:** `/v2settings`

### v2_form.py { #v2_formpy }

A registration form on [`FormLayoutView`](api/patterns.md#formlayoutview): text fields, an integer field with a range, and a row of country buttons, every
field checked, plus one async check that a username is taken. Each group's text and integer fields open from an Edit
button beside them, and a Cancel button added in [`build_extra_items()`](api/patterns.md#build_extra_items) stays through every redraw. Pairs
with [Form](guide/patterns/form.md).

**Command:** `/v2form`

### v2_wizard.py { #v2_wizardpy }

A character creator on [`WizardLayoutView`](api/patterns.md#wizardlayoutview), with six steps: Identity, Class, Attributes, Background, Heroic Destiny
(shown only when the Background step's toggle asks for it), and Review. Later choices depend on earlier ones, the
first four steps check their answers before moving on, and a preview card fills in on every step.

Review's Edit buttons open one step with [`show_step()`](api/patterns.md#show_step) and come straight back. Its two modals hold
five of the six input types between them, a portrait upload among them. Pairs with [Wizard](guide/patterns/wizard.md).

**Command:** `/v2wizard`

### v2_pagination.py { #v2_paginationpy }

One inventory, paged two ways on [`PaginatedLayoutView`](api/patterns.md#paginatedlayoutview): [`from_data()`](api/patterns.md#from_data) splits a list up front, and [`from_cursor()`](api/patterns.md#from_cursor)
fetches one page at a time and keeps the last few (`cache_size`). Seven pages bring the first, last, and go-to
buttons, and [`auto_exit_button`](api/patterns.md#auto_exit_button) adds an Exit. Each way has its own view class, so the two commands do not share one
[`instance_limit`](api/views.md#shared-class-attributes). Pairs with [Paginated](guide/patterns/paginated.md).

**Commands:** `/v2pages` (a list), `/v2cursor` (fetched)

### v2_library.py { #v2_librarypy }

A hub of three categories, each with an Open button that pushes a paged list built with `from_data()`. [`nav_inside_container`](api/patterns.md#nav_inside_container) puts each
page and its buttons in one card, and [`auto_back_button`](api/views.md#shared-class-attributes) adds a Back button that returns to the hub from any page.
Pairs with [Navigation](guide/views/navigation.md). It is the closest match to
[@Soheab](https://github.com/Soheab)'s [CV2 paginator gist](https://gist.github.com/Soheab/891c39d7294b1bdbadc7ecf35ce51cc5).

**Command:** `/v2library`

### v2_leaderboard.py { #v2_leaderboardpy }

A server leaderboard on [`LeaderboardLayoutView`](api/patterns.md#leaderboardlayoutview): 25 players over five pages, each row a section with the player's
avatar, a stats card above the rankings, and a Toggle Bars button that redraws with [`reload(force=True)`](api/views.md#reload). Real
members fill the board when the members intent is on and the cache holds them, and demo players fill the rest,
their stats derived from their ids so every run ranks the same. Pairs with [Leaderboard](guide/patterns/leaderboard.md).

**Command:** `/leaderboard`

### v2_player.py { #v2_playerpy }

A music player card that moves with no click: a task started in [`on_load()`](api/views.md#on_load) with
[`create_task()`](api/views.md#create_task) fills the progress bar from [`render_progress()`](api/components.md#render_progress)
one cell at a time, and [`redraw()`](api/views.md#redraw) sends nothing while the card is unchanged, so a paused
player makes no requests. One edit Discord refuses does not end the timer. Back, Pause, and Skip are emoji-only [`RowButton`](api/components.md#rowbutton) entries in a
[`button_row()`](api/components.md#button_row), and a [`Collapsible`](api/components.md#collapsible) opens the queue
inside the card. Pairs with [Redrawing](guide/views/building.md#redrawing) and [Composites](guide/components/composites.md).

**Command:** `/player`

### v2_tictactoe.py { #v2_tictactoepy }

Two players on one board, as the animation above shows. The challenged player accepts first, [`allowed_users`](api/views.md#shared-class-attributes)
keeps everyone else's clicks off the board, and each move checks whose turn it is. With
[`auto_register_participants`](api/views.md#shared-class-attributes) and `instance_policy = "reject"`, a player already in a game is refused a second one.

Boards run from 3 x 3 to 5 x 5 with a chosen win length, and each player's record is ranked on a leaderboard.
Pairs with [Who Can Click](guide/views/access.md) and [How Many Can Exist](guide/views/instances.md).

**Commands:** `/tictactoe play @user [size] [win]`, `/tictactoe stats [user]`, `/tictactoe leaderboard`

### v2_battleship.py { #v2_battleshippy }

Two-player Battleship on a 10 x 10 grid drawn with [`emoji_grid()`](api/components.md#emoji_grid). Each player sees their own fleet in a private
panel sent with `parent=`, and [`exit_children()`](api/views.md#exit_children) closes those panels when the game ends. A shot redraws both
private panels, and a re-roll the public board and the re-rolling player's panel. Pairs with [Grids](guide/components/grids.md) and
[Ephemeral Views](guide/views/ephemeral.md).

**Commands:** `/battleship play @user`, `/battleship stats [user]`, `/battleship leaderboard`

### v2_lobby.py { #v2_lobbypy }

An open lobby: anyone can Join or Leave, up to [`participant_limit`](api/views.md#shared-class-attributes) players, and only the host can use Start Game and Disband.
Joining goes through [`register_participant()`](api/views.md#register_participant), whose `False` covers a full lobby and a player already in another,
and [`on_participant_limit()`](api/views.md#on_participant_limit) names the player turned away. A lobby that expires, is disbanded, or is
replaced says so, so nobody waits on a card that vanished. Pairs with [Who Can Click](guide/views/access.md#participants).

**Command:** `/lobby [max_players]` (2 to 8, default 8)

### v2_computed.py { #v2_computedpy }

A poll for the whole server, one card with a Vote button beside each choice. Two `@computed` values, the totals and
the leader, are worked out once for every open poll and keyed by server, where a `state_selector` would be worked
out again in each view. The store holds one choice for each person, so changing a vote needs no code, and a poll
that times out shows its result. Pairs with [Batching](guide/state/batching.md).

**Command:** `/poll`

### v2_db_navigation.py { #v2_db_navigationpy }

A shared task list whose screens read their rows in [`on_load()`](api/views.md#on_load), so deleting a task goes back to a list
without it, with no rebuild to write. The delete hands the task's title back with `pop(result=...)`, and the list's
[`on_return()`](api/views.md#on_return) shows it in a "Deleted" notice. Its New Task modal asks who the task is for with a
[`SelectInput`](api/components.md#selectinput) of the server's members.

A filter picks which tasks show, and a [`PaginatedRegion`](api/components.md#paginatedregion) pages them inside the screen. When a load
fails, [`restore_on_dropped_render()`](api/views.md#restore_on_dropped_render) puts the filter and its rows back to what the message still shows. Pairs with
[Building and Sending: Loading Data](guide/views/building.md#loading-data) and
[Handing a Result Back](guide/views/navigation.md#handing-a-result-back).

**Command:** `/tasks`

### v2_server_setup.py { #v2_server_setuppy }

The panel most bots need first: an admin picks the channel that greets new members and the role that counts as
staff. Each pick is saved at once under the server's own entry (`state_scope = "guild"`), and
[`required_permissions`](guide/views/access.md#requiring-permissions) keeps the panel for members with Manage Server.

A channel the bot cannot post in is refused with [`respond()`](api/views.md#respond), and the menu goes back to the last answer. One
function reads the answers anywhere else in the bot, such as the welcome message this cog sends. Pairs with
[Scoped State](guide/state/scoped.md) and [Buttons and Selects](guide/components/buttons-selects.md).

**Command:** `/serversetup`

### v2_persistence.py { #v2_persistencepy }

Both halves of persistence. `/v2desk`, for members with Manage Server, posts a help desk on
[`PersistentLayoutView`](api/views.md#persistentlayoutview) that keeps working after a restart.
Its topic buttons are dynamic buttons, one class answering every topic, and [`on_restore()`](api/views.md#on_restore) redraws the panel once the
bot is ready. Posting it again freezes the old panel, and `/v2desk_move` deletes the old one once the new one is up.

A staff button pauses and reopens the desk for members with Manage Messages
([`required_permissions`](guide/views/access.md#requiring-permissions)), and the pause is saved to disk.

`/v2visits` keeps a count in a [`persistent_slots`](api/views.md#shared-class-attributes) slot, saved to disk. Pairs with
[Panels That Survive Restarts](guide/persistence/panels.md),
[Dynamic Persistent Buttons](guide/persistence/dynamic-buttons.md), and
[Saving Data](guide/persistence/saving-data.md).

**Commands:** `/v2desk`, `/v2desk_move #channel`, `/v2visits`

### v2_grids.py { #v2_gridspy }

`/daily_chest` is the Grids page's pick board made daily: [`button_grid()`](api/components.md#button_grid) draws nine cells, the picks are kept in
the store under the player's id, and a new chest waits the next day. The other commands draw
[`emoji_grid()`](api/components.md#emoji_grid) and `button_grid()` from their arguments, and a gallery of six emoji grid layouts, each beside
the call that draws it. Pairs with [Grids](guide/components/grids.md).

**Commands:** `/daily_chest`, `/emoji_grid`, `/button_grid`, `/grid_gallery`

### v2_attachments.py { #v2_attachmentspy }

[`gallery()`](api/components.md#gallery), [`image_section()`](api/components.md#image_section), and [`file_attachment()`](api/components.md#file_attachment) with uploaded files. The tree names an `attachment://` file
and the upload carries its bytes: three commands pass their files to [`send()`](api/views.md#send), and `/attach_swap` returns them from
[`get_files()`](api/views.md#get_files), so swapping the image is a bare `reload()`. Pairs with [Files and Media](guide/components/files.md).

**Commands:** `/attach_gallery`, `/attach_section`, `/attach_download`, `/attach_swap`

## V1 Examples { #v1-examples-classic }

These use the V1 components: a [`StatefulView`](api/views.md#statefulview) with an embed and rows of buttons.

### settings_menu.py { #settings_menupy }

The V1 settings menu on [`MenuView`](api/patterns.md#menuview), with v2_settings.py's Appearance, Notifications, and Locale screens (Locale is
"Language & Region" here), undo, theme switch, and reducer, and the state they share. The Server screen is V2 only.

**Command:** `/settings`

### navigation.py { #navigationpy }

Three screens deep on one message with [`push()`](api/views.md#push) and [`pop()`](api/views.md#pop), each returning its embed from [`build_ui()`](api/views.md#build_ui). A dark mode
toggle writes [`shared_data`](api/views.md#session-data) with [`update_session()`](api/views.md#session-data), and the screen it opens reads it with nothing passed in. Start Over uses
[`replace()`](api/views.md#replace) to post a fresh menu with no Back history. Pairs with [Session Data](guide/state/session.md).

**Command:** `/navtest`

V1 [`FormView`](api/patterns.md#formview) and [`PaginatedView`](api/patterns.md#paginatedview) have no example of their own: [Form](guide/patterns/form.md) and
[Paginated](guide/patterns/paginated.md) show both versions.

## Running the Examples { #running-the-examples }

The examples are in the repository, not the package: clone it and install from the clone
([From Source](guide/installation.md#from-source)), with the `sqlite` extra the persistence example needs. Then
save this as `bot.py` at the top of the clone:

```python
import discord
from discord.ext import commands

from cascadeui import PersistenceMiddleware, SQLiteBackend, UndoMiddleware, setup_middleware

EXAMPLES = [
    "v2_hello_world", "v2_dashboard", "v2_settings", "v2_form", "v2_wizard", "v2_pagination",
    "v2_library", "v2_leaderboard", "v2_player", "v2_tictactoe", "v2_battleship", "v2_lobby",
    "v2_computed", "v2_db_navigation", "v2_server_setup", "v2_persistence", "v2_grids", "v2_attachments",
    "settings_menu", "navigation",
]


class ExampleBot(commands.Bot):
    async def setup_hook(self):
        for name in EXAMPLES:
            await self.load_extension(f"examples.{name}")
        await setup_middleware(  # (1)!
            PersistenceMiddleware(backend=SQLiteBackend("cascadeui.db"), bot=self),
            UndoMiddleware(),  # (2)!
        )
        await self.tree.sync()  # (3)!


bot = ExampleBot(command_prefix="!", intents=discord.Intents.default())
bot.run("YOUR_BOT_TOKEN")
```

1. After the loads, so the restore knows every panel class the examples define.
2. The settings examples' Undo raises without it.
3. Registers the slash commands with Discord.

Run it and type a command from the table. Three things to know:

- Both settings examples register the same `SETTINGS_UPDATED` reducer, so either one runs on its own, and loading both logs
  one warning, `Overwriting existing reducer for action type: SETTINGS_UPDATED`. The two are identical.
- The welcome message in v2_server_setup.py needs the server members intent: set `intents.members = True` and switch
  it on in the Discord Developer Portal, under Bot. The setup panel works without it.
- Typed `!` commands need the message content intent: set `intents.message_content = True` and switch it on in the
  Discord Developer Portal.

## Built Something With CascadeUI? { #built-something-with-cascadeui }

The examples are teaching material. For bots built on the library, with their own features and constraints, see
the showcase forum on the [support Discord server](https://discord.com/invite/9Xj68BpKRb), where people post what
they built and trade patterns.
