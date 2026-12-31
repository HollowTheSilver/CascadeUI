<p align="center">
  <img src="assets/banner-cascade-light.png#only-light" alt="CascadeUI - A Redux-Inspired Framework for discord.py" width="100%">
  <img src="assets/banner-cascade-dark.png#only-dark" alt="CascadeUI - A Redux-Inspired Framework for discord.py" width="100%">
</p>

CascadeUI is a framework for building [discord.py](https://github.com/Rapptz/discord.py) panels. Views
read their data from one store, changes go through dispatched actions and reducers, and each subscribed
view redraws. The model comes from Redux, adapted to Discord's components.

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

    def build_ui(self):
        self.clear_items()
        self.add_item(card(f"Count: **{self.count}**"))
        self.add_item(
            discord.ui.ActionRow(
                StatefulButton(
                    label="+1",
                    style=discord.ButtonStyle.primary,
                    callback=self.increment,
                    allow_double_click=True,  # (2)!
                )
            )
        )

    async def increment(self, interaction: discord.Interaction):
        self.count += 1
        await self.redraw()


@bot.tree.command(description="Open a counter")  # (3)!
async def counter(interaction: discord.Interaction):
    await CounterView(interaction=interaction).send()
```

1. One counter per person in each server: opening a second one closes the first.
2. Two quick clicks count twice. By default the second click of a double-click is dropped.
3. `bot` is your `commands.Bot`. [Your First Panel](learn/first-panel.md#the-whole-file) has the whole file.

That is the whole panel. Only the person who opened it can click it, and each click is answered and the message
edited in one request, with no `interaction.response` call or `message.edit()` to write.
[Your First Panel](learn/first-panel.md) builds it step by step, and
[Adding Shared State](learn/shared-state.md) moves the count into the store, so a second panel can show it and
it can survive a restart.

## Why { #why }

A plain discord.py view keeps its data in attributes, its buttons stop working when the bot restarts, and it
leaves you to check who clicked, count the panels open, and answer Discord in time. CascadeUI takes those jobs
on:

- **One store.** Views read their data from one [store](guide/state/store.md), and an action dispatched
  from one view redraws every view subscribed to it whose selector sees a change.
- **Changes you can follow.** A dispatched action passes the middleware (logging, saving, undo) and a reducer
  applies it, so each change has one place to read it.
- **Rules you declare.** Class attributes say who may click
  ([`owner_only`](api/views.md#shared-class-attributes)), how many panels can be open
  ([`instance_limit`](api/views.md#shared-class-attributes)), how many people may join
  ([`participant_limit`](api/views.md#shared-class-attributes)), and whether a Back button appears
  ([`auto_back_button`](api/views.md#shared-class-attributes)). [The Five Pillars](guide/five-pillars.md)
  lists them all.
- **Patterns.** [Menus, forms, wizards, tabs, paginated views, and leaderboards](guide/patterns/index.md) come
  ready to subclass.
- **Panels that survive restarts.** SQLite and PostgreSQL backends save the slots you choose, and panels attach
  to their messages again after a restart ([Persistence](guide/persistence/index.md)).

![Each pattern's first screen, side by side: a settings menu with Appearance and Notifications buttons, a sign-up form, a wizard's welcome step, a profile with Overview, Stats, and Badges tabs, page 1 of an inventory, and a season leaderboard](assets/guide/patterns/gallery.svg)

<a id="when-it-earns-its-keep"></a>
Even a bot with one panel gets the owner rule and an answer to every click without writing either. The store,
the patterns, and persistence are there when it grows.

## Data Flow { #data-flow }

![Animation: a Community Goal panel. Clicking Contribute changes the store, drawn as the CascadeUI mark, and a ripple spreads from it. The goal panel redraws, and so do four of the five panels around it as the ripple arrives. The fifth, a music player whose data did not change, stays as it is.](assets/readme/hero.svg)

A click changes the data in one place, the store, and every panel whose data it changes redraws while the
others stay as they are. Up close, with the names each step uses:

![Animation: Kael clicks +1 on a counter in server 22. dispatch_scoped() sends a SCOPED_UPDATE action to the store, LoggingMiddleware logs it, and the reducer returns a new state with Kael's count at 3. The counter and Kael's badge in server 33 both subscribe to the action, and their selectors return 3, was 2, so both redraw: the counter's edit answers the click, and the badge edits its own message.](assets/learn/how-it-thinks/flow.svg)

A click runs your callback, its action passes the middleware and the reducer, and every view subscribed to
it whose selector sees a change redraws. The clicked view's edit answers the click, and each other view
edits its own message. [How CascadeUI Thinks](learn/how-it-thinks.md#data-flow) follows each step.

## At Scale { #at-scale }

![Animation: one Discord panel, then thousands as the view pulls back. Closer in again, events rain across them and nearly all pass by, because each panel gets only the actions it subscribes to. A burst of changes to one panel redraws it once, and the saves go into the database together. The wall parts into two processes sharing that database, and changes saved by each redraw panels in the other.](assets/readme/scale.svg)

Thousands of panels can share one store. A view that is not subscribed to an action, or whose
`state_selector()` returns the same value, costs a few microseconds and does not redraw. The rest redraw a
few at a time, two per channel, at Discord's pace, and once for all the actions of one
[`batch()`](guide/state/batching.md#action-batching).

Saves go to the database in batches. Processes sharing one database save a dict entry by entry, so none
overwrites another's changes, and on PostgreSQL each reads back the slots the others save.
[Performance](guide/performance.md) has the measurements.

## Start Here { #start-here }

| You want to | Start with |
|---|---|
| Build your first panel | [Installation](guide/installation.md), then [Your First Panel](learn/first-panel.md) and [Adding Shared State](learn/shared-state.md) |
| Move a bot from discord.py | [Coming from discord.py](learn/from-discord-py.md), then [Views](guide/views/index.md) and [Patterns](guide/patterns/index.md) |
| Upgrade a bot to a newer CascadeUI | [Upgrading](upgrading.md) |
| Build a feature | The Guide: [Views](guide/views/index.md), [Components](guide/components/index.md), [Patterns](guide/patterns/index.md), [State](guide/state/index.md), [Persistence](guide/persistence/index.md) |
| Look up a name | The Reference, starting at [Views](api/views.md) |
| Run a bot in production | [DevTools](guide/devtools.md), [Performance](guide/performance.md), [Troubleshooting](guide/troubleshooting.md), [Known Limitations](guide/known-limitations.md) |
| Read working code | [Example Cogs](examples.md): twenty runnable cogs, from a counter to a full Battleship game |
| Work on CascadeUI | [Contributing](contribute/index.md), then [How It Is Built](contribute/architecture.md) and [Code Map](contribute/code-map.md) |

## Support { #support }

- [Discord Server](https://discord.com/invite/9Xj68BpKRb): help, discussion, and updates
- [GitHub Issues](https://github.com/HollowTheSilver/CascadeUI/issues): bug reports and feature requests
