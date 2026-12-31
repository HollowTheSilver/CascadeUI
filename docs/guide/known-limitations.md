# Known Limitations

Discord and the network sometimes answer slowly, or not at all. Each section here starts with what a person sees on the
panel when that happens, then says why the library behaves as it does and what you can change.

<a id="cascadeui-constraints"></a><a id="discordpy-constraints"></a>

## A Click Updates Late { #fast-path-stall-under-discord-edit-latency }

A click on a panel is normally answered and redrawn in one request (see
[Two Ways to Edit a Message](views/interactions.md#two-ways-to-edit-a-message)). That request is also the click's
answer, which Discord needs within 3 seconds. When Discord is slow to accept it, the library stops waiting at
[`auto_defer_delay`](../api/views.md#shared-class-attributes) minus one second (1.5 seconds by default, never under half a second, less any time it first spent
waiting for an earlier edit of the same panel), answers the click on its own, and sends the same render again through
the message:

![Timeline: Kael clicks +1 while Discord is slow to accept the click's one-request edit. At 1.5 seconds the library stops waiting for it and acknowledges the click itself, which Discord accepts at about 1.7 seconds, well inside its 3-second deadline. The library then sends the same render again through the message, and Kael sees Count: 1 at about 1.8 seconds. The abandoned edit may still reach Discord later.](../assets/guide/known-limitations/stall.svg)

The answer goes out as soon as your callback returns, or at `auto_defer_delay` (2.5 seconds) if it is still running.
The person sees the update a moment late, never "didn't respond in time". The timeline above is measured, with
Discord taking 150 ms to accept each of the two later requests.

Whether Discord applied the abandoned request cannot be known, so the second send may repeat what is already on
screen, and Discord may apply the abandoned request after a later click's edit, which puts the older screen back.
With [`serialize_interactions`](../api/views.md#shared-class-attributes) on (the default), the next click corrects it: a render that changes the panel is sent as
usual, and a click whose render changed nothing, or a click on a control the current screen disables, is answered with
the current render. A click on a control the view no longer has (a wizard's step buttons, a label that counts) runs
nothing. When Discord's copy of the message still shows that control, the current render follows, once for a burst of
such clicks.

What you can change, on the view's class:

| Setting | Effect | Cost |
|---|---|---|
| `auto_defer_delay = 2.8` | Waits up to 1.8 seconds for the one request | A callback still running at 2.8 seconds leaves the library's answer 0.2 seconds to reach Discord |
| [`await self.safe_defer(interaction)`](views/responding.md#slow-work-safe_defer) at the top of a slow callback | The click is answered at once, and its redraw goes in a request of its own | Two requests for that click |
| `ack_first = True` | Every click is answered before its callback runs | Two requests per redraw, and [`open_modal()`](../api/views.md#open_modal) cannot open a modal: it sends its fallback and returns `False` |

`auto_defer_delay` must stay under 3 seconds. A class that sets 3 or more raises when it is defined.

### When the Answer Is Slow Too { #when-the-answer-is-slow-too }

The library's own answer is a request as well. When Discord is slow to accept both the one-request edit and the
answer, the click passes 3 seconds and the person sees "didn't respond in time".

Any click can meet this, including one whose callback only stores a value. Distance from Discord's servers matters
most, so a bot hosted far from them sees it more often. No setting removes it.

### Watching for It { #watching-for-stalls }

The first stall on a view in an hour logs at INFO, and the rest of that hour's stalls on it at DEBUG:

```text
Acting-view fast path exceeded 1.50s in CounterView; the interaction is acknowledged and the render sent again (stalls on this view in the next hour log at DEBUG)
```

With profiling on, a stalled redraw also shows in the [Performance tab's](performance.md#the-performance-tab) Refresh
card, at about the bound.

## An Edit That Hangs { #an-edit-that-hangs }

A panel stops updating for up to a minute, then catches up on the next render.

discord.py sets no time limit on a request, and aiohttp's own gives up after five minutes. The library bounds every
edit after the first send with [`edit_timeout`](../api/views.md#shared-class-attributes) (60 seconds by default): a stalled edit is cancelled, [`refresh()`](../api/views.md#refresh) returns
[`RenderOutcome.DROPPED`](../api/views.md#renderoutcome), and the next render sends the panel again. The one-request edit that answers a click keeps its
own, shorter bound, above.

Set `edit_timeout = None` to leave only aiohttp's five minutes, or raise it for a panel that uploads large files. The
first send has no such bound: until it returns there is no panel on screen to hold up.

## A Request That Never Reaches Discord { #transport-failures-degrade-quietly }

One update or one reply does not show, and the next click works.

A request can fail before Discord sees it: a reset connection, a failed DNS lookup, aiohttp's connect or socket
timeout. A request Discord never answers fails the same way once aiohttp's five-minute total runs out. These raise from
aiohttp, or as a bare `ConnectionError` when the connection is reset. They carry no HTTP status and are not
`discord.HTTPException`.

The library logs a WARNING and carries on, where raising would reach [`on_error()`](../api/views.md#on_error), whose error card would cover a panel
that is fine. For code of your own that wants the same tolerance, [`DISCORD_CALL_ERRORS`](../api/errors.md#discord_call_errors) holds every way a
Discord call reports that it did not land.

![Timeline: Kael clicks +1, and the store holds Count 1 at once. The click's edit fails before it reaches Discord, a reset connection with no HTTP status, and the render sent again through the message fails the same way, so it is dropped: the bot logs one WARNING and Kael still sees Count: 0. Kael clicks +1 again, the store holds Count 2, and that click's edit lands, so Kael sees Count: 2.](../assets/guide/known-limitations/transport.svg)

| Call | On such a failure |
|---|---|
| `refresh()` | The edit is dropped and [`refresh_degraded`](../api/views.md#refresh_degraded) is `True`. It returns `RenderOutcome.DROPPED`, and the next render sends the panel even when nothing changed. In a click, a one-request edit that fails this way is tried once more through the message first. Content a [cooldown or rate limit](../api/views.md#shared-class-attributes) held for the end of its window is kept, and tried again five seconds later. |
| [`send()`](../api/views.md#send) | A post that fails raises, and nothing of the view stays registered. Once Discord accepts the post, the panel is up. If reading the message back afterwards fails, the library tries again in the background over the next eight minutes. Until a read lands, the panel edits through the interaction, which works for 15 minutes. |
| [`push()`](../api/views.md#push) / [`pop()`](../api/views.md#pop) | Tries the one-request edit, then an edit through the acknowledged click, then an edit through the message. A rate limit or a refused body ends the navigation at once. A timeout on the edit through the click ends it too, since that edit may have landed. Any other failure moves on to the next route. When nothing lands, the navigation rolls back: the view it started from stays live and clickable, and redraws itself when an edit may have landed. A refused body is then raised, as `refresh()` raises it. |
| [`respond()`](../api/views.md#respond) | The reply is dropped and the call returns `None`. It is not sent again as a followup: whether the first one landed is unknown, and a doubled reply is worse than a missing notice. |
| `open_modal()` | Returns `False`, without the fallback message, since the modal may be open and the fallback would meet the same failure. |

Nothing is left half done: the state change was committed before the edit, so the next render shows it.

### Pages, Steps, and Tabs Step Back { #pages-steps-and-tabs-step-back }

A page, wizard step, or tab moves before its `on_*` hook and its redraw. If the hook raises, or the redraw never lands, the message still shows the page, step, or tab from before, and the person's next click would skip past content they never saw. So [`PaginatedView`](../api/patterns.md#paginatedview), [`PaginatedLayoutView`](../api/patterns.md#paginatedlayoutview), [`WizardView`](../api/patterns.md#wizardview),
[`WizardLayoutView`](../api/patterns.md#wizardlayoutview), [`TabView`](../api/patterns.md#tabview), [`TabLayoutView`](../api/patterns.md#tablayoutview), [`PaginatedRegion`](../api/components.md#paginatedregion), and [`Collapsible`](../api/components.md#collapsible) put the cursor back, and the next
click moves one step. That covers an edit that never landed, an edit Discord refused, and a render that raised before
its edit (a page fetch or a tab builder failing), whose exception still reaches you.

A render cancelled part way keeps the cursor, since its edit may already have landed. The V1 [`PaginationControls`](../api/components.md#paginationcontrols)
leaves its render to `on_page_changed`, so it steps back when that callback raises.

The `on_*` hook then runs again for the page, tab, or step still on screen, so data it loads matches what the person
sees. When that run raises as well, the person is told, and the view loads the data before the next click, modal, or
redraw uses it. The click goes ahead when the load left the panel showing the same thing. When it changed, or on a V1
view, the panel is redrawn and the person clicks again.

The page buttons, tabs, Back, and Exit work without that load. A data rebuild
([`refresh_data()`](../api/patterns.md#refresh_data), [`refresh_pages()`](../api/patterns.md#refresh_pages),
[`rebuild_pages()`](../api/patterns.md#rebuild_pages)) that leaves fewer pages moves the view to the last one, since
the page the person was on no longer exists, and the next draw runs the hook for it.

### Two-Click Controls in Your Own Code { #two-press-controls }

The library cannot know which of your own attributes should go back when a render is dropped. The case that matters is
a control armed by one click and run by the next. If the arming redraw never lands, the button still looks unarmed, so
the person clicks it again, and that click runs the action, because the flag is already set.
[`restore_on_dropped_render()`](../api/views.md#restore_on_dropped_renderattributes) keeps the flag and the screen
together:

```python
import discord
from discord.ui import ActionRow

from cascadeui import StatefulButton, StatefulLayoutView, card


class FleetPanel(StatefulLayoutView):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.confirming = False

    def build_ui(self):
        self.clear_items()
        label = "Click again to scrap" if self.confirming else "Scrap Fleet"
        scrap = StatefulButton(label=label, style=discord.ButtonStyle.danger, callback=self.scrap)
        self.add_item(card("## Kael's Fleet", "Five ships ready.", ActionRow(scrap)))

    async def scrap(self, interaction):
        if self.confirming:  # (1)!
            await self.respond(interaction, "Fleet scrapped.", ephemeral=True)
            await self.exit()
            return
        with self.restore_on_dropped_render("confirming", rebuild=self.build_ui):  # (2)!
            self.confirming = True
            await self.redraw()
```

1. The second click does the work.
2. If this redraw is dropped, `confirming` goes back to `False` and [`build_ui()`](../api/views.md#build_ui) runs again, so the panel and the flag
   agree and the next click asks again.

A drop here is a request that never reached Discord, or an edit cut off at `edit_timeout`, after which the
redraw may have landed and the cost is one more click. A stalled one-request edit is not a drop, since it is sent
again. A redraw from elsewhere in your bot, such as a timer's, does not count for the block. The snapshot holds each
attribute's value, so a flag or a cursor fits, and a list edited in place does not.

A block that raises before its redraw lands puts the attributes back too, and the error goes on to `on_error()`. Use it
for a choice that loads something, or the next click acts on a choice the screen never showed:

```python
async def choose_league(self, interaction, values):
    with self.restore_on_dropped_render("league", "rows", rebuild=self.build_ui):
        self.league = values[0]
        await self.reload()
```

Name everything the block changes, what `on_load()` stores included (`rows` here). A redraw that never lands comes
after the load, so with `"league"` alone the old league would show the new one's rows.

### What the Log Shows { #what-the-log-shows }

Each of these is a WARNING from the `cascadeui` logger, which [`setup_logging()`](devtools.md#customizing-log-output) shows without
any handling of your own. A burst of them means the host lost its connection to Discord, not that a panel is wrong.

| Line begins | From |
|---|---|
| `Refresh did not reach Discord for FleetPanel:` | `refresh()`, with the cause in brackets |
| `Edit stalled past 60.0s in FleetPanel` | an edit cut off at `edit_timeout` |
| `Reply got no answer from Discord:` | `respond()` |
| `Modal 'Rename' got no answer from Discord:` | `open_modal()` |
| `Navigation` | `push()` or `pop()`. A line that ends in rolling back means the panel stayed on the view it started from |
| `FleetPanel could not read its message back through the channel` | `send()`, when no read-back landed; one Discord refused for missing access warns once per view class. Edits made outside a click stop working once the interaction's 15 minutes run out |

## Renders That Run Late { #renders-that-run-late }

A render can be asked for while the view is busy: during another task's [`reload()`](../api/views.md#reload), while its message is being sent,
while a `push()` or `pop()` from it is in flight, or while it waits for [its channel's turn](state/subscribers-slots.md#concurrent-updates)
after a change that reached many panels. The library holds the render, runs it once the view is free, and
treats its edits as made when the render was asked for, so a held render never covers an edit made in the meantime.
Four cases follow from that rule.

### Refreshes Handed to Other Tasks { #refreshes-handed-to-other-tasks }

Inside a late render, `await self.refresh()` keeps the render's place in that order. A refresh handed to another task
does not always: one passed to `asyncio.gather()` or a `TaskGroup` while the render runs counts as part of it, and one
in a task that runs after the render returns counts as new.

In rare timings either can show older content until the view's next render. asyncio gives no reliable way to tell
which task started another, so the library cannot sort these out itself. Await
[`refresh()`](../api/views.md#refresh) directly.

### A Partial `nav_rebuild` After a Stalled Push { #a-partial-nav_rebuild-after-a-stalled-push }

When a push or pop's edit stalls, whether the new screen reached the message cannot be known, so the library redraws
the view the navigation started from with that view's [`nav_rebuild`](../api/views.md#nav_rebuild) content. A close that lands first sends that redraw in its own final edit. A state render that was asked for before the push,
and is still running then, is skipped as older. Two cases lose something:

- **A `nav_rebuild` that rebuilds only part of a V2 tree.** A change the skipped render made elsewhere in the tree is
  dropped. Rebuild the whole tree to avoid it.
- **A late V2 render that passes `attachments=`.** Its file goes out with its older tree, since the library's V2 edits
  always carry the tree.

A V2 `nav_rebuild` that awaits rebuilds the live tree when it resumes, so a change the view's own code adds by hand
and renders while it waits (a "Saved" banner) is lost from the message and the view. A V2 view that draws in
`on_load()` needs no `nav_rebuild`, and one that rebuilds from state rebuilds the change with everything else.

### A Close During Another Task's Reload { #a-close-during-another-tasks-reload }

A state change that arrives while another task's [`reload()`](../api/views.md#reload) holds the view waits for that
reload. An [`exit()`](../api/views.md#exit) or a timeout that lands first freezes the message without the change, since the panel is closing
anyway. Making the close wait would run your [`on_load()`](../api/views.md#on_load) and [`on_state_changed()`](../api/views.md#on_state_changed) inside the close, where they could
hang it or raise out of it.

### A Closing Card Sent Past the Library { #a-closing-card-that-bypasses-the-library }

A render still loading when its view closes (a [`reload()`](../api/views.md#reload), the render of a tab, step, or
page, or a `PaginatedRegion` page turn or `Collapsible` toggle) sends what it built once it finishes, with the controls
as the close left them, so the panel does not stay frozen half built. It never covers an edit asked for after it
began, so a closing card sent through [`refresh()`](../api/views.md#refresh), before or after `exit()`, stays on
screen. An edit made with `message.edit()` or `interaction.response.edit_message()` goes around the library: the late
render cannot see it and can land over it. Send a closing card through `refresh()`.

## A Modal Left Open on a Second Device { #a-dialog-left-open-on-a-second-device }

Someone submits a modal and sees "Something went wrong. Try again." inside it, with what they typed still there.

This happens when the same person opened a modal again on another device, such as their phone. Discord
leaves the first one open and tells the bot nothing about it. The library keeps only each person's newest modal
(see [Opening a Modal](components/modals.md#opening-a-modal)), so the earlier one can no longer be submitted. The
newest one submits as usual.

## Related { #related }

- [How Discord Interactions Work](views/interactions.md): the 3-second answer and the two ways to edit.
- [Responding to Clicks](views/responding.md): `respond()`, `safe_defer()`, and the click settings.
- [Performance](performance.md): measuring redraws and the timing settings.
