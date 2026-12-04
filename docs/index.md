<p align="center">
  <img src="assets/banner-cascade-light.png#only-light" alt="CascadeUI - A Redux-Inspired Framework for discord.py" width="100%">
  <img src="assets/banner-cascade-dark.png#only-dark" alt="CascadeUI - A Redux-Inspired Framework for discord.py" width="100%">
</p>

CascadeUI is a framework for building [discord.py](https://github.com/Rapptz/discord.py) panels. Views read
their data from one store, changes go through dispatched actions and reducers, and each view that listens
draws itself again. The model comes from Redux, adapted to Discord's components.

## A Working View { #a-working-view }

![A counter panel whose count goes up from 0 to 3 as its +1 button is clicked](assets/learn/first-panel/counter.svg){ width="246" }

```python
import discord

from cascadeui import StatefulButton, StatefulLayoutView, card


class CounterView(StatefulLayoutView):
    instance_limit = 1  # (1)!

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.count = 0
        self.build_ui()

    def build_ui(self):
        self.clear_items()
        self.add_item(card(f"Count: **{self.count}**"))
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
        self.count += 1
        self.build_ui()
        await self.refresh()


@bot.tree.command(description="Open a counter")  # (2)!
async def counter(interaction: discord.Interaction):
    await CounterView(interaction=interaction).send()
```

1. One counter per person in each server: opening a second one closes the first.
2. `bot` is your `commands.Bot`. [Your First Panel](learn/first-panel.md#the-whole-file) has the whole file.

That is the whole panel. Only the person who opened it can click it, and each click is answered and the message
edited in one request, with no `interaction.response` call or `message.edit()` to write.
[Your First Panel](learn/first-panel.md) builds it step by step, and
[Adding Shared State](learn/shared-state.md) moves the count into the store, so a second panel can show it and
it can survive a restart.

## Why { #why }

A plain discord.py view keeps its data in attributes, its buttons stop working when the bot restarts, and it
leaves you to check who clicked, count the panels open, and answer Discord in time. CascadeUI takes those jobs
on:

- **One store.** Views read their data from one [store](guide/state/store.md), and a change dispatched from one
  view redraws every view that lists the action and whose selector sees a change.
- **Changes you can follow.** A dispatched action passes the middleware (logging, saving, undo) and a reducer
  applies it, so each change has one place to read it.
- **Rules you declare.** Who may click, how many can be open, how many may join, and whether a Back button
  appears are class attributes ([`owner_only`](api/views.md#shared-class-attributes), [`instance_limit`](api/views.md#shared-class-attributes), [`participant_limit`](api/views.md#shared-class-attributes), [`auto_back_button`](api/views.md#shared-class-attributes)).
  [The Five Pillars](guide/five-pillars.md) lists them all.
- **Patterns.** [Menus, forms, wizards, tabs, paginated views, and leaderboards](guide/patterns/index.md) come
  ready to subclass.
- **Panels that survive restarts.** SQLite and PostgreSQL backends save the slots you choose, and panels attach
  to their messages again after a restart ([Persistence](guide/persistence/index.md)).

![Each pattern's first screen, side by side: a settings menu with Appearance and Notifications buttons, a sign-up form, a wizard's welcome step, a profile with Overview, Stats, and Badges tabs, page 1 of an inventory, and a season leaderboard](assets/guide/patterns/gallery.svg)

<a id="when-it-earns-its-keep"></a>
Even a bot with one panel gets the owner rule and an answer to every click without writing either. The store,
the patterns, and persistence are there when it grows.

## Data Flow { #data-flow }

![Animation: one panel, close up. A click on its button sends one change down into the store, and the view pulls back to twelve panels of different kinds under the store, in tiers that widen as they fall. The change flows down tier by tier: each panel whose data it changes lights up and redraws (a bar grows, two leaderboard rows swap, a grid cell fills, a switch turns on), the clicked panel redraws too, and the three whose data it does not change stay quiet.](assets/readme/hero.svg)

A click changes the data in one place, the store, and every panel whose data it changes redraws while the
others stay as they are. Up close, with the names each step uses:

![Animation: Kael's counter in server 22 and Kael's badge in server 33 both show 2. Kael clicks +1. The callback's dispatch_scoped() sends a SCOPED_UPDATE action to the store. LoggingMiddleware logs it and passes it on. The reducer works on a copy of the state, and the store keeps it, with user:100 now at 3. Both views list SCOPED_UPDATE and their selectors return 3, was 2, so each redraws: the counter's edit answers the click, and the badge edits its own message.](assets/learn/how-it-thinks/flow.svg)

A click runs your callback, its action passes the middleware and the reducer, and every view that lists the
action and whose selector sees a change draws itself again. The clicked view's edit answers the click, and each other view edits its own message.
[How CascadeUI Thinks](learn/how-it-thinks.md#data-flow) follows each step.

## At Scale { #at-scale }

![Animation: a steady stream of events flows into a bot's process from the left. A first gate lets through only the events a panel listens for, and the rest fall away. A second lets through only the changes that alter what a panel shows. Changes that arrive together share one redraw of a panel on the right, and their saves wait in a queue and go to the database in one batch. The view pulls back to a second process sharing that database, and a batch it saves reaches the first process.](assets/readme/scale.svg)

A view that leaves an action out of `subscribed_actions`, or whose `state_selector()` returns what it did last
time, costs a few microseconds and does not redraw, so thousands of panels share one store and only the ones a
change reaches redraw. A view redraws once for all the actions dispatched in one
[`batch()`](guide/state/batching.md#action-batching), saves go to the database in batches, and on PostgreSQL
several processes share one database, each reading back the slots the others save.
[Performance](guide/performance.md) has the measurements.

## Start Here { #start-here }

| You want to | Start with |
|---|---|
| Build your first panel | [Installation](guide/installation.md), then [Your First Panel](learn/first-panel.md) and [Adding Shared State](learn/shared-state.md) |
| Move a bot from discord.py | [Coming from discord.py](learn/from-discord-py.md), then [Views](guide/views/index.md) and [Patterns](guide/patterns/index.md) |
| Upgrade a bot from CascadeUI 3.x | [Upgrading from 3.x](upgrading.md) |
| Build a feature | The Guide: [Views](guide/views/index.md), [Components](guide/components/index.md), [Patterns](guide/patterns/index.md), [State](guide/state/index.md), [Persistence](guide/persistence/index.md) |
| Look up a name | The Reference, starting at [Views](api/views.md) |
| Run a bot in production | [DevTools](guide/devtools.md), [Performance](guide/performance.md), [Troubleshooting](guide/troubleshooting.md), [Known Limitations](guide/known-limitations.md) |
| Read working code | [Example Cogs](examples.md): nineteen runnable cogs, from a counter to a full Battleship game |
| Work on CascadeUI | [Contributing](contribute/index.md), then [How It Is Built](contribute/architecture.md) and [Code Map](contribute/code-map.md) |

## Support { #support }

- [Discord Server](https://discord.com/invite/9Xj68BpKRb): help, discussion, and updates
- [GitHub Issues](https://github.com/HollowTheSilver/CascadeUI/issues): bug reports and feature requests
