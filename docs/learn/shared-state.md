# Adding Shared State

On [Your First Panel](first-panel.md) the count lives on the view: only that panel can read it, and a new
counter starts again at 0. This page moves the count into CascadeUI's store, kept for each person. Every counter
a person opens then shows their count, in any server, and a second panel can show it too.

![Animation: Kael's counter in server 22 and Kael's score badge in server 33 both show 2, and Mira's badge in server 22 shows 5. Kael clicks +1. dispatch_scoped() writes user:100, and the count there becomes 3. Each panel runs its selector: Kael's counter and badge return 3, was 2, and redraw to show 3. Mira's badge returns 5, was 5, and nothing runs.](../assets/learn/shared-state/badge.svg)

## Move the Count Into the Store { #step-1-build-the-view }

Start from the counter you built. The count leaves `__init__` and moves into the store:

```python
import discord

from cascadeui import StatefulButton, StatefulLayoutView, StateStore, card


class CounterView(StatefulLayoutView):
    instance_limit = 1
    state_scope = "user"  # (1)!
    subscribed_actions = {"SCOPED_UPDATE"}  # (2)!

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.build_ui()

    def build_ui(self):
        count = self.scoped_state.get("count", 0)  # (3)!
        self.clear_items()
        self.add_item(card(f"Count: **{count}**"))
        self.add_item(
            discord.ui.ActionRow(
                StatefulButton(
                    label="+1",
                    style=discord.ButtonStyle.primary,
                    callback=self.increment,
                    allow_double_click=True,
                )
            )
        )

    async def increment(self, interaction: discord.Interaction):
        await self.dispatch_scoped(lambda current: {"count": current.get("count", 0) + 1})  # (4)!
```

1. Keeps one entry for each person, under the key `user:<user id>`. A person's counters in every server share it.
   [Choosing a Scope](../guide/state/scoped.md#setup) lists the other scopes.
2. A write through [`dispatch_scoped()`](../api/views.md#dispatch_scoped) is a [`SCOPED_UPDATE`](../api/actions.md#scoped_update) action. A view hears only the action types it lists,
   and the list starts empty: without this line the count is stored, but the panel never redraws.
3. [`scoped_state`](../api/views.md#shared-properties) comes with every view: the person's entry, `{}` until their
   first click.
4. The function receives the entry as the store holds it when the write runs, and returns the keys to change.
   [Values Computed From the Current One](../guide/state/scoped.md#computed-from-the-current-value) shows why a
   count is written this way.

The callback no longer redraws the panel. The store takes the write and tells every view that listens, and a
view's default [`on_state_changed()`](../api/views.md#on_state_changed) calls [`build_ui()`](../api/views.md#build_ui) and then [`refresh()`](../api/views.md#refresh). That refresh answers the click, in one
request, as before.

<a id="the-data-flow"></a>
[How CascadeUI Thinks](how-it-thinks.md#data-flow) follows one click through each of those steps.

## Redraw Only When the Count Changes { #selector }

Every person's write is a `SCOPED_UPDATE`, so as it stands, each click by anyone rebuilds every open counter. A
rebuilt panel that matches the screen sends no edit, but each one still runs `build_ui()`. A selector tells the
store what the panel shows:

```python
class CounterView(StatefulLayoutView):
    # ... instance_limit, state_scope, and subscribed_actions, as above

    def state_selector(self, state):  # (1)!
        return StateStore.get_scoped_from(state, "user", user_id=self.user_id).get("count", 0)
```

1. [`StateStore.get_scoped_from()`](../api/store.md#get_scoped_from) reads an entry from the state it is given: here, the state the store hands the
   selector.

After each action the counter hears, the store calls [`state_selector()`](../api/views.md#state_selector) and compares the result with the last
one. When the two match, the panel is left alone, and when the count changed, it redraws. The first action a panel
hears after it is sent redraws it whatever the selector returns, and that redraw matches the screen, so no edit
goes out. [Selectors](../guide/state/subscribers-slots.md#selectors) has the rules.

## Show the Count on a Second Panel { #second-panel }

Any view with `state_scope = "user"` reads the same entry. A badge that shows the count and has nothing to click:

```python
class ScoreView(StatefulLayoutView):
    instance_limit = 1
    timeout = None  # (1)!
    state_scope = "user"
    subscribed_actions = {"SCOPED_UPDATE"}

    def state_selector(self, state):
        return StateStore.get_scoped_from(state, "user", user_id=self.user_id).get("count", 0)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.build_ui()

    def build_ui(self):
        count = self.scoped_state.get("count", 0)
        self.clear_items()
        self.add_item(card(f"Score: **{count}**"))


@bot.tree.command(description="Show your score")
async def score(interaction: discord.Interaction):
    await ScoreView(interaction=interaction).send()
```

1. A view closes once its [`timeout`](../api/views.md#timeout) passes with no click, and each redraw starts the wait again. A badge has
   nothing to click, so with the default 180 seconds it would close three minutes after it was sent or last
   redrawn, and stop following the count with nothing on screen to show it. `None` keeps it open until the bot
   stops, and `instance_limit = 1` keeps one badge per person in each server.

Kael clicks **+1** on the counter. The store writes Kael's entry, the counter answers the click with the new
count, and Kael's badge in another server redraws to match. Mira's badge reads Mira's own entry: that count did
not change, so the badge is left alone.

## Try It { #try-it }

1. Run the file below. Type `/counter` in your server, then `/score` in the same server or another one.
2. Click **+1**. The counter and the badge both show the new count.
3. Ask someone else to type `/score`. Their badge shows their own count, 0, and stays at 0 while you click.
4. Type `/counter` again. The new counter replaces the old one and shows your count, not 0.
5. Restart the bot and type `/counter`. The count is back at 0: the store lives in the bot's memory.

## Keep the Count Across a Restart { #persistence }

To keep the count, save the slot it lives in: set up persistence in `setup_hook` with [`PersistenceMiddleware`](../api/persistence.md#persistencemiddleware), and
add `persistent_slots = ("scoped",)` to `CounterView`. [Saving Across a Restart](../guide/state/scoped.md#persistence)
shows both lines, and [Persistence](../guide/persistence/index.md) covers the setup and where the data is kept.

## The Whole File { #the-whole-file }

```python
import discord
from discord.ext import commands

from cascadeui import StatefulButton, StatefulLayoutView, StateStore, card

bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())


class CounterView(StatefulLayoutView):
    instance_limit = 1
    state_scope = "user"
    subscribed_actions = {"SCOPED_UPDATE"}

    def state_selector(self, state):
        return StateStore.get_scoped_from(state, "user", user_id=self.user_id).get("count", 0)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.build_ui()

    def build_ui(self):
        count = self.scoped_state.get("count", 0)
        self.clear_items()
        self.add_item(card(f"Count: **{count}**"))
        self.add_item(
            discord.ui.ActionRow(
                StatefulButton(
                    label="+1",
                    style=discord.ButtonStyle.primary,
                    callback=self.increment,
                    allow_double_click=True,
                )
            )
        )

    async def increment(self, interaction: discord.Interaction):
        await self.dispatch_scoped(lambda current: {"count": current.get("count", 0) + 1})


class ScoreView(StatefulLayoutView):
    instance_limit = 1
    timeout = None
    state_scope = "user"
    subscribed_actions = {"SCOPED_UPDATE"}

    def state_selector(self, state):
        return StateStore.get_scoped_from(state, "user", user_id=self.user_id).get("count", 0)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.build_ui()

    def build_ui(self):
        count = self.scoped_state.get("count", 0)
        self.clear_items()
        self.add_item(card(f"Score: **{count}**"))


@bot.tree.command(description="Open a counter")
async def counter(interaction: discord.Interaction):
    await CounterView(interaction=interaction).send()


@bot.tree.command(description="Show your score")
async def score(interaction: discord.Interaction):
    await ScoreView(interaction=interaction).send()


@bot.event
async def setup_hook():
    await bot.tree.sync()  # registers /counter and /score with Discord


bot.run("YOUR_BOT_TOKEN")
```

## Next { #next-steps }

[How CascadeUI Thinks](how-it-thinks.md) follows a click from the callback to the edit and maps the store's state
tree. [Scoped State](../guide/state/scoped.md) covers the other scopes and reading another person's entry, and
[Subscribers and Slots](../guide/state/subscribers-slots.md) covers views that listen for actions of your own.
