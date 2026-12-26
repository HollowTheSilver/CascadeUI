# Views

A view is the code behind one panel: it draws the message, runs a callback for each click, and closes the panel
when it is done. CascadeUI's views are discord.py's `View` and `LayoutView` with state, access rules, limits,
navigation, and closing added. New to views? [Your First Panel](../../learn/first-panel.md) builds one from start
to finish.

![Diagram: a view's life, each stage labeled with its page. Building and Sending: send() runs on_load() and build_ui(), then posts, and How Many Can Exist checks the limit. While the view is open, each click passes Who Can Click, is answered in time (How Discord Interactions Work, Responding to Clicks), and redraws the panel or opens another screen (Navigation). An ephemeral panel also meets Discord's 15-minute limit (Ephemeral Views). Lifecycle and Closing: exit(), a timeout, or a deleted message ends it.](../../assets/guide/views/index/life.svg)

## Which Class { #which-class }

| You want | Start from | See |
|---|---|---|
| A panel built from components: cards, text, images, and controls together | [`StatefulLayoutView`](../../api/views.md#statefullayoutview) | [Building and Sending](building.md#two-kinds-of-view) |
| Embeds and text, with rows of buttons and selects under them | [`StatefulView`](../../api/views.md#statefulview) | [Building and Sending](building.md#two-kinds-of-view) |
| A card sent once, with no class of its own | [`DisplayLayoutView`](../../api/views.md#displaylayoutview) | [One-Off Cards](building.md#one-off-cards) |
| A panel that keeps working after the bot restarts | [`PersistentLayoutView`](../../api/views.md#persistentlayoutview), [`PersistentView`](../../api/views.md#persistentview) | [Panels That Survive Restarts](../persistence/panels.md) |
| A menu, form, wizard, tabs, pages, or leaderboard | the pattern classes | [Patterns](../patterns/index.md) |

## One Poll, Both Ways { #one-poll-both-ways }

Here is one poll written both ways. Both views subscribe to `VOTED` and read the same store, so a vote on
either panel redraws both:

```python
import functools

import discord

from cascadeui import StatefulButton, StatefulLayoutView, StatefulView, card, cascade_reducer
from cascadeui import action_section, read_slot

DISHES = ("Pizza", "Tacos", "Sushi")


@cascade_reducer("VOTED")
def count_vote(action, state):
    votes = state["application"].setdefault("lunch", {})
    dish = action["payload"]["dish"]
    votes[dish] = votes.get(dish, 0) + 1
    return state


def tally(view):
    votes = read_slot(view.state_store.state, "lunch", default={})
    return [f"{dish}: **{votes.get(dish, 0)}**" for dish in DISHES]


class LunchCard(StatefulLayoutView):
    owner_only = False
    subscribed_actions = {"VOTED"}

    def build_ui(self):
        rows = [
            action_section(line, label="Vote", callback=functools.partial(self.vote, dish))
            for dish, line in zip(DISHES, tally(self))
        ]
        self.clear_items()
        self.add_item(card("## Lunch vote", *rows))

    async def vote(self, dish, interaction):
        await self.dispatch("VOTED", {"dish": dish})


class LunchEmbed(StatefulView):
    owner_only = False
    subscribed_actions = {"VOTED"}

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        for dish in DISHES:
            self.add_item(StatefulButton(label=dish, callback=functools.partial(self.vote, dish)))

    def build_ui(self):
        return {"embed": discord.Embed(title="Lunch vote", description="\n".join(tally(self)))}

    async def vote(self, dish, interaction):
        await self.dispatch("VOTED", {"dish": dish})
```

Kael votes Tacos on the card, and Mira votes Pizza under the embed. Each vote is one `VOTED` action, both
panels redraw, and the panel that was clicked answers the click with its own edit:

![Animation: the page's poll twice in one channel, as a LunchCard on the left (a card with a Vote button beside each dish) and as a LunchEmbed on the right (an embed listing the dishes, with a Pizza, a Tacos and a Sushi button under it). Kael votes Tacos on the card: one VOTED action, and both panels show Tacos 1, the card's edit answering Kael's click. Mira votes Pizza under the embed: both panels show Pizza 1, the embed's edit answering Mira's.](../../assets/guide/views/index/kinds.svg)

## Out of the Box { #out-of-the-box }

A view with no settings does the following. Each row names what changes it and the page that covers it.

| With no settings | Changed with | See |
|---|---|---|
| Only the person who opened it can click. Anyone else gets a private reply, and the callback does not run | [`owner_only`](../../api/views.md#shared-class-attributes), [`allowed_users`](../../api/views.md#shared-class-attributes), [`interaction_check()`](../../api/views.md#interaction_check) | [Who Can Click](access.md) |
| Any number of it can be open at once | [`instance_limit`](../../api/views.md#shared-class-attributes), [`instance_policy`](../../api/views.md#shared-class-attributes), [`instance_scope`](../../api/views.md#shared-class-attributes) | [How Many Can Exist](instances.md) |
| A click its callback has not answered after 2.5 seconds is answered for it | [`auto_defer`](../../api/views.md#shared-class-attributes), [`auto_defer_delay`](../../api/views.md#shared-class-attributes) | [Responding to Clicks](responding.md) |
| Clicks run one at a time, and a double-click on a button runs once | [`serialize_interactions`](../../api/views.md#shared-class-attributes), `allow_double_click` | [Responding to Clicks](responding.md) |
| It times out 180 seconds after its last click or redraw, and its controls are left disabled | [`timeout`](../../api/views.md#timeout), [`timeout_policy`](../../api/views.md#shared-class-attributes), [`on_timeout()`](../../api/views.md#on_timeout) | [Lifecycle and Closing](lifecycle.md#timeout) |
| [`exit()`](../../api/views.md#exit) leaves the panel on screen with its controls disabled (a `StatefulView` keeps its embeds and text, and its controls are removed) | [`exit_policy`](../../api/views.md#shared-class-attributes), `exit(delete_message=)` | [Lifecycle and Closing](lifecycle.md#closing-a-view) |
| A screen opened with [`push()`](../../api/views.md#push) has no Back button | [`auto_back_button`](../../api/views.md#shared-class-attributes) | [Navigation](navigation.md#auto-back-button) |
| An ephemeral panel whose timeout is `None` or over 15 minutes swaps to a Continue button when left unused for 13.5 minutes | [`auto_continue_button`](../../api/views.md#auto_refresh_ephemeral) | [Ephemeral Views](ephemeral.md) |

`DisplayLayoutView` differs in two of these: anyone can click it, and a card with nothing to click never swaps to a
Continue button. The two persistent classes differ in three:
anyone can click them, they never time out, and they cannot be sent ephemeral.

## Pages { #pages }

| Page | For |
|---|---|
| [Building and Sending](building.md) | Drawing a panel, loading its data, sending it, and redrawing it |
| [Class Settings](class-settings.md) | The checks on a view's class attributes, and changing one for a single view |
| [Lifecycle and Closing](lifecycle.md) | How a view ends: `exit()`, a timeout, a deleted message, and the views that close with it |
| [Who Can Click](access.md) | Opening a panel to more people, requiring Discord permissions, refusing in your own words, and participants |
| [How Many Can Exist](instances.md) | Limiting how many of a view are open, and what happens at the limit |
| [Navigation](navigation.md) | Screens on one message: `push()`, [`pop()`](../../api/views.md#pop), and [`replace()`](../../api/views.md#replace) |
| [How Discord Interactions Work](interactions.md) | The rules Discord sets for answering a click, and what the library does about them |
| [Responding to Clicks](responding.md) | Answering in time, replying, opening a modal, long waits inside a click, and double-clicks |
| [Ephemeral Views](ephemeral.md) | Panels only their opener sees, and Discord's 15-minute limit |

## Related

- [Your First Panel](../../learn/first-panel.md): a view from start to finish.
- [The Five Pillars](../five-pillars.md): every view setting, grouped by what it governs.
- [Patterns](../patterns/index.md): views built for one job.
- [Components](../components/index.md): what a panel is made of.
- [State](../state/index.md): the data a view reads and writes.
- [Views API](../../api/views.md): every class, method, and setting.
