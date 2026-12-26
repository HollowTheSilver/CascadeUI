<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/docs/assets/banner-outline-dark.png">
    <img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/docs/assets/banner-outline-light.png" alt="CascadeUI - A Redux-Inspired Framework for discord.py" width="100%">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/HollowTheSilver/CascadeUI/stargazers"><img src="https://img.shields.io/github/stars/HollowTheSilver/CascadeUI?logo=github&label=stars" alt="Stars"></a>
  <a href="https://github.com/sponsors/HollowTheSilver"><img src="https://img.shields.io/badge/Sponsor-%E2%9D%A4-ea4aaa?logo=githubsponsors&logoColor=white" alt="Sponsor"></a>
  <a href="https://pypi.org/project/pycascadeui/"><img src="https://img.shields.io/pypi/dm/pycascadeui?logo=pypi&logoColor=white&label=downloads" alt="Downloads"></a>
  <a href="https://pypi.org/project/pycascadeui/"><img src="https://img.shields.io/pypi/v/pycascadeui?logo=pypi&logoColor=white" alt="PyPI"></a>
  <a href="https://github.com/Rapptz/discord.py"><img src="https://img.shields.io/badge/discord.py-2.7+-738adb.svg?logo=discord&logoColor=white" alt="discord.py 2.7+"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.10%20|%203.11%20|%203.12%20|%203.13%20|%203.14-blue.svg?logo=python&logoColor=white" alt="Python 3.10-3.14"></a>
  <a href="https://discord.com/invite/9Xj68BpKRb"><img src="https://img.shields.io/discord/1405822635920855040?logo=discord&logoColor=white&label=Discord&color=5865F2" alt="Discord"></a>
  <a href="https://hollowthesilver.github.io/CascadeUI/"><img src="https://img.shields.io/badge/docs-GitHub%20Pages-8A2BE2?logo=readthedocs" alt="Docs"></a>
  <a href="https://github.com/HollowTheSilver/CascadeUI/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/HollowTheSilver/CascadeUI/ci.yml?logo=github&label=CI" alt="CI"></a>
  <a href="https://opensource.org/licenses/MIT"><img src="https://img.shields.io/badge/License-MIT-yellow.svg" alt="License: MIT"></a>
</p>

<p align="center">
  <strong>Build predictable, state-driven interfaces with <a href="https://github.com/Rapptz/discord.py">discord.py</a>.</strong><br>
  A Redux-inspired UI framework that introduces centralized state, access control, lifecycle control, and predictable data flow to Discord applications.<br>
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/hero.svg" alt="A Community Goal panel in Discord, close up. Its Contribute button is clicked, and the change drops into the store, drawn as the CascadeUI mark lying flat. The landing sends a ripple out past five more panels standing around it. Top Contributors, Rewards, Team Race, and a chart of the week's points each redraw as it reaches them, and the goal panel with them; a music player, whose data did not change, stays as it is. The ripple draws back in and becomes the mark, its two arcs swinging into place while more like them cascade outward in outline." width="700">
</p>

<p align="center">
  <a href="https://hollowthesilver.github.io/CascadeUI/"><strong>Documentation</strong></a>
  &nbsp;&middot;&nbsp;
  <a href="#quick-start">Quick Start</a>
  &nbsp;&middot;&nbsp;
  <a href="https://hollowthesilver.github.io/CascadeUI/examples/">Example Cogs</a>
</p>

---

## Built with CascadeUI

<div align="center">
<table>
<tr>
<td valign="top" align="center">
<a href="https://www.youtube.com/watch?v=sQwwZUjYRf0"><img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/berrypacks.jpg" alt="Watch the BerryPacks trailer on YouTube" width="400"></a><br>
<b><a href="https://www.youtube.com/watch?v=sQwwZUjYRf0">BerryPacks</a></b><br>
<sub>A Celeste card-collecting game for Discord from Celeste Modding Central.</sub><br>
<sub><a href="https://www.youtube.com/watch?v=sQwwZUjYRf0">Trailer</a> · <a href="https://discord.gg/uSU4Xx4C76">Discord</a></sub>
</td>
</tr>
</table>
</div>

---

## Why CascadeUI

discord.py provides views, buttons, and message edits. CascadeUI adds the structure around them that a bot would otherwise build by hand.

| | discord.py on its own | With CascadeUI |
|---|---|---|
| **Shared state** | Each view keeps its own attributes, and other messages are edited by hand | One store, and every subscribed view redraws, in any server |
| **Restarts** | Each persistent view class is added back in `setup_hook`, its state rebuilt by hand | Persistent interfaces come back on their own messages |
| **Who can click** | Anyone, unless the view writes `interaction_check` | Only the person who opened it, unless `allowed_users` lets others in (a persistent interface answers anyone) |
| **Copies** | Nothing stops a second copy | `instance_limit` replaces the old one or refuses the new one |
| **The 3-second deadline** | A slow callback calls `defer()` first, or the click fails | Clicks are acknowledged automatically |
| **Double clicks** | Each click runs the callback | A quick second click is dropped |
| **Ephemeral replies** | The bot can no longer edit one 15 minutes after its last click | A Continue button carries the interface on |
| **Navigation** | The bot swaps views and tracks the way back | A `push()` / `pop()` stack on one message, with Back built in |
| **Undo** | Not available | `enable_undo = True` |
| **Common interfaces** | Built from scratch | Menus, forms, wizards, tabs, pages, and leaderboards |

---

## Quick Start

```bash
pip install pycascadeui
```

Python 3.10+ and discord.py 2.7+. For a database backend, install `"pycascadeui[sqlite]"` or `"pycascadeui[postgres]"`.

A counter that redraws on every click. Only the person who opened it can click, opening a second one in the same server closes their first, and it freezes after three minutes without a click.

<p align="center">
  <img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/docs/assets/learn/first-panel/counter.svg" alt="A counter panel whose count goes up from 0 to 3 as its +1 button is clicked" width="246">
</p>

```python
import discord

from cascadeui import StatefulButton, StatefulLayoutView, card


class CounterView(StatefulLayoutView):
    instance_limit = 1

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.count = 0

    def build_ui(self):
        self.clear_items()
        self.add_item(card(f"Count: **{self.count}**"))
        self.add_item(
            discord.ui.ActionRow(
                StatefulButton(
                    label="+1",
                    style=discord.ButtonStyle.primary,
                    callback=self.increment,
                    allow_double_click=True,  # every click counts, even a quick second one
                )
            )
        )

    async def increment(self, interaction: discord.Interaction):
        self.count += 1
        await self.redraw()


@bot.tree.command(description="Open a counter")  # bot is your commands.Bot
async def counter(interaction: discord.Interaction):
    await CounterView(interaction=interaction).send()
```

<details>
<summary>The same counter with discord.py on its own</summary>

```python
import discord

open_counters = {}  # (user id, server id) -> the counter open there


class CounterView(discord.ui.LayoutView):
    def __init__(self, owner_id: int, key: tuple):
        super().__init__(timeout=180)
        self.owner_id = owner_id
        self.key = key
        self.message = None
        self.count = 0
        self.build_ui()

    def build_ui(self):
        self.clear_items()
        self.add_item(discord.ui.Container(discord.ui.TextDisplay(f"Count: **{self.count}**")))
        button = discord.ui.Button(label="+1", style=discord.ButtonStyle.primary)
        button.callback = self.increment
        self.add_item(discord.ui.ActionRow(button))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:  # refuses everyone but the owner
            await interaction.response.send_message("You cannot interact with this.", ephemeral=True)
            return False
        return True

    async def increment(self, interaction: discord.Interaction):
        self.count += 1
        self.build_ui()
        await interaction.response.edit_message(view=self)  # has to reach Discord within 3 seconds

    async def on_timeout(self):  # without this, the button stays enabled and a click on it fails
        if open_counters.get(self.key) is self:
            del open_counters[self.key]
        for item in self.walk_children():
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        await self.message.edit(view=self)


@bot.tree.command(description="Open a counter")  # bot is your commands.Bot
async def counter(interaction: discord.Interaction):
    key = (interaction.user.id, interaction.guild_id)
    old = open_counters.pop(key, None)  # one counter per person in each server
    if old is not None:
        old.stop()
        await old.message.delete()
    view = CounterView(interaction.user.id, key)
    await interaction.response.send_message(view=view)
    sent = await interaction.original_response()
    view.message = await sent.fetch()  # one the bot can still edit after 15 minutes
    open_counters[key] = view
```

[Coming from discord.py](https://hollowthesilver.github.io/CascadeUI/learn/from-discord-py/) walks through what replaces each part.

</details>

[Your First Panel](https://hollowthesilver.github.io/CascadeUI/learn/first-panel/) builds it step by step, with the whole bot file.

---

## Highlights

### Centralized State

Keep state for each person, each server, or everyone. Every interface that shows it redraws on its own, wherever it was posted.

```python
class CounterView(StatefulLayoutView):
    state_scope = "user"  # one count for each person, in every server
    subscribed_actions = {"SCOPED_UPDATE"}

    def build_ui(self):
        count = self.scoped_state.get("count", 0)
        ...  # the card and the +1 button, as in the Quick Start

    async def increment(self, interaction):
        await self.dispatch_scoped(lambda current: {"count": current.get("count", 0) + 1})
```

<p align="center">
  <img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/docs/assets/learn/shared-state/badge.svg" alt="Kael&#x27;s counter in one server and Kael&#x27;s score badge in another both show 2, and Mira&#x27;s badge shows 5. Kael clicks +1: Kael&#x27;s counter and badge redraw to show 3, and Mira&#x27;s badge, whose count did not change, is left alone.">
</p>

### Scalability

Thousands of interfaces can share one store. An action an interface does not subscribe to costs the event loop a few microseconds at most, and one whose `state_selector()` returns the same value costs a few more. The interfaces a change does reach redraw a few at a time, two per channel, at Discord's pace.

A bot split into processes by shard restores only the interfaces on its own shards. Processes sharing one database save a dict entry by entry, so none overwrites another's changes. On PostgreSQL, each process also reads what the others save into its own store.

```python
import os

from discord.ext import commands

from cascadeui import (
    PersistenceMiddleware,
    PostgresBackend,
    StatefulLayoutView,
    read_slot,
    setup_middleware,
)


class ScoreBadge(StatefulLayoutView):
    subscribed_actions = {"SCORE_CHANGED"}  # every other action passes this interface by

    def state_selector(self, state):
        return read_slot(state, "scores", self.user_id)  # redraws only when this person's score changes


class MyBot(commands.AutoShardedBot):
    async def setup_hook(self):
        backend = PostgresBackend(os.environ["DATABASE_URL"])  # one database for every process
        await setup_middleware(PersistenceMiddleware(backend=backend, bot=self))
```

<p align="center">
  <img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/scale.svg" alt="A wall of real Discord panels, first one, then dozens as the view pulls back. Events rain across it and nearly all pass by, because each panel gets only the actions it subscribes to: a few land, and each redraws one panel. A burst of changes falls on one panel and it redraws once. The changes' saves line up and go into the database together. The wall parts into two processes over that database, a change saved by one redraws a panel of the other, and it closes again." width="700">
</p>

### Persistent Interfaces

discord.py answers clicks after a restart only for views the bot registers again itself, with their state rebuilt by hand. CascadeUI records each persistent interface it posts and restores it on its own message, built with the arguments it was posted with. Turning persistence on is one line in `setup_hook`.

```python
import discord
from discord.ext import commands

from cascadeui import (
    PersistenceMiddleware,
    PersistentLayoutView,
    SQLiteBackend,
    StatefulButton,
    card,
    setup_middleware,
)


class MyBot(commands.Bot):
    async def setup_hook(self):
        await setup_middleware(PersistenceMiddleware(backend=SQLiteBackend("cascadeui.db"), bot=self))


class TicketDesk(PersistentLayoutView):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        button = StatefulButton(label="Open Ticket", custom_id="desk:open", callback=self.open_ticket)
        self.add_item(card("## Support", "Click the button to open a ticket.", discord.ui.ActionRow(button)))

    async def open_ticket(self, interaction):
        await self.respond(interaction, "Ticket opened.", ephemeral=True)


await TicketDesk(context=ctx, persistence_key=f"desk:{ctx.guild.id}").send()  # in a command
```

<p align="center">
  <img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/docs/assets/guide/persistence/panels/restart.svg" alt="Kael posts the support desk, and its row is written to the database. Mira clicks Open Ticket, and the panel answers. The bot restarts while the message stays in the channel: the panel is put back on the same message, and Ren&#x27;s click is answered again.">
</p>

### Access Control

By default an interface answers only the person who opened it (a persistent one answers anyone), and `allowed_users` lets others in. Anyone else gets a private reply, and the callback never runs. `instance_limit` caps how many copies can be open at once.

```python
class MatchView(StatefulLayoutView):
    instance_limit = 1  # each person can have opened one match in each server
    unauthorized_message = "This match is between two other players."

    def __init__(self, *, opponent, **kwargs):
        super().__init__(**kwargs)
        self.allowed_users = {self.user_id, opponent}
        forfeit = StatefulButton(label="Forfeit", callback=self.forfeit)
        self.add_item(card(f"<@{self.user_id}> challenged {opponent.mention}."))
        self.add_item(discord.ui.ActionRow(forfeit))

    async def forfeit(self, interaction):
        await self.respond(interaction, f"{interaction.user.mention} forfeits.", ephemeral=False)
        await self.exit()
```

<p align="center">
  <img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/access.svg" alt="Kael's challenge to Mira. Ren clicks Forfeit and gets a reply only Ren sees, and the panel does not change. Mira clicks Forfeit: the channel is told that Mira forfeits, and the panel closes with its button disabled." width="387">
</p>

### Navigation

A navigation stack on one message. `push()` adds a screen, `pop()` rebuilds the previous one from its constructor arguments, and `make_nav_row()` adds Back and Exit buttons.

```python
class HubView(StatefulLayoutView):
    def build_ui(self):
        self.clear_items()
        about = "Theme, language, and alerts"
        settings = action_section(about, label="Settings", callback=self.open_settings)
        self.add_item(card("## 🏠 Hub", divider(), settings))

    async def open_settings(self, interaction):
        await self.push(SettingsView, interaction)


class SettingsView(StatefulLayoutView):
    def build_ui(self):
        self.clear_items()
        about = "Mentions and direct messages"
        alerts = action_section(about, label="Alerts", callback=self.open_alerts)
        self.add_item(card("## ⚙️ Settings", divider(), alerts))
        self.add_item(self.make_nav_row())  # Back and Exit

    async def open_alerts(self, interaction):
        await self.push(AlertsView, interaction)  # as many screens deep as you like
```

<p align="center">
  <img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/navigation.svg" alt="A navigation stack on one Discord message. Kael clicks Settings on the Hub, and push() slides the Settings screen over it. Kael clicks Alerts, and a second push() slides the Alerts screen over that, each earlier screen's title still in sight behind. Back calls pop(), which rebuilds Settings, and Back again rebuilds the Hub." width="560">
</p>

### Long-Lived Ephemeral Interfaces

Discord lets a bot edit an ephemeral reply for 15 minutes after the last click that updated it. An ephemeral interface with no timeout offers a Continue button before then, and one click brings the same interface back, on the same message, with 15 more minutes.

```python
class SettingsView(StatefulLayoutView):
    timeout = None  # a Continue button carries it past 15 minutes

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.add_item(card("## Settings", "Only you can see this panel."))
        self.add_item(discord.ui.ActionRow(self.make_exit_button()))


await SettingsView(interaction=interaction).send(ephemeral=True)
```

<p align="center">
  <img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/docs/assets/guide/views/ephemeral/continue.svg" alt="A Settings panel only Kael sees. At 13.5 minutes without a click, a Continue Session button replaces it. Kael clicks it: the same panel comes back on the same message, with 15 more minutes from the click.">
</p>

### Undo and Redo

With undo on, every action a view dispatches becomes a step, holding only the keys it changed. An undo reverts those and leaves what other views wrote since. A `batch()` is one step.

```python
class NotificationsPanel(StatefulLayoutView):
    enable_undo = True  # with UndoMiddleware installed in setup_hook

    def build_ui(self):
        ...  # the toggles, and Undo and Redo buttons that call the two methods below

    async def undo_last(self, interaction):
        await self.undo()

    async def redo_last(self, interaction):
        await self.redo()
```

<p align="center">
  <img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/undo.svg" alt="Kael's notifications panel beside a line of the changes made to it. Kael enables Direct messages, then disables Mentions and Weekly digest, and each becomes a step on the line. Undo enables Weekly digest again, a second Undo enables Mentions, and the marker moves back along the line. Redo moves it forward, and Mentions is disabled again." width="620">
</p>

### Components V2 and Embeds

`StatefulLayoutView` builds the whole message from components, with text and controls together in cards. `StatefulView` sends embeds with rows of buttons under them. Both read the same store, so one poll written both ways stays in step.

<p align="center">
  <img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/docs/assets/guide/views/index/kinds.svg" alt="The same lunch poll twice in one channel: on the left a card with a Vote button beside each dish, on the right an embed listing the dishes with Pizza, Tacos, and Sushi buttons under it. Kael votes Tacos on the card and both panels show Tacos 1. Mira votes Pizza under the embed and both panels show Pizza 1.">
</p>

### Developer Tools

An inspector and an owner-only `/cascadeui` command group show open views, sessions, the action history, and render timings without leaving Discord.

```python
await bot.add_cog(DevToolsCog(bot))
```

<p align="center">
  <img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/inspector.svg" alt="The /cascadeui inspect panel. Kael clicks through its tabs, each drawn in one edit: Overview counts the views and sessions, Views lists the open ones, Sessions who is in each, History the last actions with the view that sent each, and Config the reducers, middleware, and persistence." width="560">
</p>

---

## Patterns

Prebuilt views for the interfaces most bots need. Subclass one and fill in the parts that change. Composites and grids are components you add to any view.

<table>
<tr>
<td width="50%" valign="top" align="center">
<b><a href="https://hollowthesilver.github.io/CascadeUI/guide/patterns/menu/">Menu</a></b><br>
<sub>Each category pushes its own screen, and Back pops to the menu.</sub><br><br>
<img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/menu.svg" alt="A Settings menu of Appearance and Notifications buttons. Kael opens Appearance on the same message, goes Back to the menu, then opens Notifications." width="400">
</td>
<td width="50%" valign="top" align="center">
<b><a href="https://hollowthesilver.github.io/CascadeUI/guide/patterns/tabs/">Tabs</a></b><br>
<sub>Several tabs on one message, each drawn when it is opened.</sub><br><br>
<img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/tabs.svg" alt="A profile with Overview, Stats, and Badges tabs, opening on Clyde's avatar, level, games, and win rate. Clyde clicks Stats, then Badges, and each click redraws the panel with that tab highlighted." width="349">
</td>
</tr>
<tr>
<td valign="top" align="center">
<b><a href="https://hollowthesilver.github.io/CascadeUI/guide/patterns/form/">Form</a></b><br>
<sub>Buttons, toggles, and modal fields, radio groups and checkboxes included, with validators on any field.</sub><br><br>
<img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/form.svg" alt="A sign-up form in one card. Kael clicks Edit, and one modal opens with a text box for Name, a radio group for Role, and checkboxes for Interests. Kael types Ada, picks Coach, ticks Ranked and Events, and submits it; the card shows the three answers. Kael clicks Submit; the bot replies &quot;Welcome, Ada!&quot; and the form closes. A new form scrolls the finished one away." width="400">
</td>
<td valign="top" align="center">
<b><a href="https://hollowthesilver.github.io/CascadeUI/guide/patterns/wizard/">Wizard</a></b><br>
<sub>Steps with an optional check before each Next, and a progress bar.</sub><br><br>
<img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/wizard.svg" alt="The character creator from the wizard example on its Class step: Clyde, an Elf, with a portrait and a character sheet. Kael picks Wizard, and a Subclass row appears while the sheet reads Elf Wizard. Kael picks Evoker, and the sheet reads Elf Wizard, Evoker. Kael clicks Continue, and the Attributes step opens with the progress bar at 60%." width="400">
</td>
</tr>
<tr>
<td valign="top" align="center">
<b><a href="https://hollowthesilver.github.io/CascadeUI/guide/patterns/paginated/">Paginated</a></b><br>
<sub>Any list a page at a time, or pages fetched from a database.</sub><br><br>
<img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/pages.svg" alt="An inventory card, each item with its icon and value, opens at Page 1/3. Kael clicks the next-page arrow twice, and on Page 3/3 the arrow greys out." width="360">
</td>
<td valign="top" align="center">
<b><a href="https://hollowthesilver.github.io/CascadeUI/guide/components/composites/">Paginated Region</a></b><br>
<sub>Page buttons for one card, while the rest of the interface stays as it is.</sub><br><br>
<img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/region.svg" alt="Three cards with page buttons in the middle one. Kael turns the page twice, and only the middle card changes, to ranks 6 to 10 and then 11 to 15." width="360">
</td>
</tr>
<tr>
<td valign="top" align="center">
<b><a href="https://hollowthesilver.github.io/CascadeUI/guide/patterns/leaderboard/">Leaderboard</a></b><br>
<sub>Ranked pages built from a list of scores, with avatars when given the bot.</sub><br><br>
<img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/leaderboard.svg" alt="An Arena Rankings board in one card, five players to a page, each with an avatar, a record, and a win-rate bar. Kael turns the page to ranks 6 to 10." width="363">
</td>
<td valign="top" align="center">
<b><a href="https://hollowthesilver.github.io/CascadeUI/guide/components/composites/">Collapsible</a></b><br>
<sub>A section that opens and closes inside the card.</sub><br><br>
<img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/disclosure.svg" alt="A Filters card showing Region EU. Kael clicks Edit Region and a row of regions opens inside the card. Picking North America closes it with Region NA." width="400">
</td>
</tr>
<tr>
<td valign="top" align="center">
<b><a href="https://hollowthesilver.github.io/CascadeUI/guide/components/grids/">Button Grid</a></b><br>
<sub>A board of buttons, each built from its row and column.</sub><br><br>
<img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/grid_buttons.svg" alt="A Daily Chest card holding nine buttons marked with a question mark. Kael picks three cells, and each opens in green to show its prize, an emoji and a number, while the rewards line under the board lists what was found. After the third pick the closed cells are disabled." width="400">
</td>
<td valign="top" align="center">
<b><a href="https://hollowthesilver.github.io/CascadeUI/guide/components/grids/">Emoji Grid</a></b><br>
<sub>An emoji board that rewrites its own text when a cell changes.</sub><br><br>
<img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/grid_emoji.svg" alt="A five-by-five emoji board with rows A to E and columns 1 to 5. Kael clicks Fire twice, and each shot lands on the board." width="367">
</td>
</tr>
</table>

The [Patterns guide](https://hollowthesilver.github.io/CascadeUI/guide/patterns/) covers each pattern and the hooks it offers, and the [Components guide](https://hollowthesilver.github.io/CascadeUI/guide/components/) covers composites and grids.

---

## Under the Hood

Every change to the store is an action. Middleware sees it first, a reducer turns it into the new state, and each subscribed view redraws its own message from that state.

<p align="center">
  <img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/docs/assets/learn/how-it-thinks/flow.svg" alt="Kael clicks +1 on a counter. The callback dispatches a SCOPED_UPDATE action: LoggingMiddleware logs it, the reducer writes Kael&#x27;s new count, and the store keeps it. Kael&#x27;s counter and Kael&#x27;s score badge in another server both listen for the action, see the count change from 2 to 3, and redraw.">
</p>

<details>
<summary><b>Coming From Redux or React?</b></summary>

<br>

CascadeUI brings Redux's design to Discord. Most of its core pieces have a close analogue in Redux or React:

| CascadeUI | Closest Redux / React Analogue |
|-----------|-------------------------------|
| `StateStore` | Redux store |
| `@cascade_reducer` | Redux reducer |
| `@computed` | Reselect / `useMemo` |
| `build_ui()` | React component `render()` |
| `on_state_changed` | `componentDidUpdate` + auto re-render |
| `push()` / `pop()` / `replace()` | React Router navigation |
| Middleware chain | `applyMiddleware` |
| `PersistenceMiddleware` | `redux-persist` (opt-in per slot) |

The analogues stop where Discord does not resemble a browser. Middleware can await, saved state outlives the process as Discord messages do, and the interaction model has no React or Redux equivalent: a 3-second deadline to acknowledge a click, webhook tokens that expire after 15 minutes, and per-channel rate limits. [How CascadeUI Thinks](https://hollowthesilver.github.io/CascadeUI/learn/how-it-thinks/) covers those on their own terms.

</details>

---

## What's Included

| Area | What It Covers | Guide |
|---|---|---|
| State | One store, actions and reducers, `@computed` values, scoped state (per person, per server, or global), batching, middleware, undo and redo | [State](https://hollowthesilver.github.io/CascadeUI/guide/state/) |
| Views | Both message layouts, redraws from `build_ui()`, navigation, ephemeral views past 15 minutes, child views, timeouts | [Views](https://hollowthesilver.github.io/CascadeUI/guide/views/) |
| Access and limits | Owner-only clicks by default, `allowed_users`, participant caps, instance limits that replace or refuse | [Who Can Click](https://hollowthesilver.github.io/CascadeUI/guide/views/access/), [How Many Can Exist](https://hollowthesilver.github.io/CascadeUI/guide/views/instances/) |
| Components | Buttons, selects, modals and their inputs with validators, layout builders, choice and toggle controls, files and media, grids, composites | [Components](https://hollowthesilver.github.io/CascadeUI/guide/components/), [Validation](https://hollowthesilver.github.io/CascadeUI/guide/validation/) |
| Patterns | Menu, form, wizard, tabs, pages from a list or a database, leaderboard | [Patterns](https://hollowthesilver.github.io/CascadeUI/guide/patterns/) |
| Persistence | Persistent interfaces, saved state, and backends for SQLite, PostgreSQL, in-memory, or your own | [Persistence](https://hollowthesilver.github.io/CascadeUI/guide/persistence/) |
| Theming | Themes for cards, separators, and embeds | [Theming](https://hollowthesilver.github.io/CascadeUI/guide/theming/) |
| Running a bot | The DevTools inspector and `/cascadeui` commands, a profiler, logging, performance notes | [DevTools](https://hollowthesilver.github.io/CascadeUI/guide/devtools/), [Performance](https://hollowthesilver.github.io/CascadeUI/guide/performance/) |
| Testing | Stand-ins that drive a view, a modal, or the store with no Discord connection | [Testing](https://hollowthesilver.github.io/CascadeUI/api/testing/) |

---

## Example Cogs

The repository has 20 example cogs, each a complete feature a bot can load, from settings menus and dashboards to multiplayer games with hidden information.

<table>
<tr>
<td width="50%" valign="top" align="center">
<sub><a href="https://github.com/HollowTheSilver/CascadeUI/blob/main/examples/v2_tictactoe.py"><code>v2_tictactoe.py</code></a></sub><br>
<sub>Two players take turns on one board, and everyone else's clicks are refused.</sub><br><br>
<img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/tictactoe.svg" alt="Tic-tac-toe in a Discord channel. Kael challenges Mira, and Mira accepts. They take turns on a board of nine buttons, the card naming whose turn it is, until Kael completes the top row: it turns green, and the card says Kael wins the game. A new challenge scrolls the finished game away." width="343">
</td>
<td width="50%" valign="top" align="center">
<sub><a href="https://github.com/HollowTheSilver/CascadeUI/blob/main/examples/v2_player.py"><code>v2_player.py</code></a></sub><br>
<sub>A card its own timer redraws, with Back, Pause, Skip, and a queue.</sub><br><br>
<img src="https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/readme/player.svg" alt="A music player card: cover art, the track and artist, a progress bar, and Back, Pause, and Skip buttons. With no click, the bar fills and the time moves on, from 1:10 to 1:38. Kael clicks Pause, and the card reads Paused with a Play button. Kael clicks Skip, and the next track's cover and title show from 0:00. Kael clicks Up Next, and the queue opens inside the card." width="415">
</td>
</tr>
</table>

<a href="https://hollowthesilver.github.io/CascadeUI/examples/">Example Cogs</a> lists every cog and the bot that loads them.

---

## Documentation

- https://hollowthesilver.github.io/CascadeUI/

---

## Support

- Discord: https://discord.com/invite/9Xj68BpKRb
- Issues: https://github.com/HollowTheSilver/CascadeUI/issues

---

## Development

```bash
git clone https://github.com/HollowTheSilver/CascadeUI.git
cd CascadeUI
pip install -e ".[dev,sqlite,postgres]"

pytest tests/ -n auto --dist loadgroup
black cascadeui/
isort cascadeui/
```

---

## Developer's Note

> I built CascadeUI on more than ten years of Python and roughly fifteen years of development experience. This project uses Anthropic agents across the entire codebase, and I don't attempt to hide that. The design and every decision that ships are exclusively my own. The agents are amplifiers, not substitutes.
>
> *-- Hollow*

---

<p align="center">
  MIT License
  <br>
  <sub>CascadeUI is not affiliated with or endorsed by Discord Inc. Discord and the Discord logo are trademarks of Discord Inc.</sub>
</p>
