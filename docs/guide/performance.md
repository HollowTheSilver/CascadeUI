# Performance

When a bot slows down, measure before changing anything. The inspector's Performance tab times every action the store handles, every run of a view the action reaches, and every redraw. This page reads those numbers and names the setting that changes each one.

![Bar chart: what one action costs the event loop for each view it reaches, measured with 1,000 and 5,000 views whose on_state_changed() does nothing. A view whose subscribed_actions leave the action out costs the least, a view whose state_selector() returns the same value costs a little more, and a view that runs costs several times more, before any work of its own.](../assets/guide/performance/fanout.svg)

## Turning On Profiling { #the-performance-tab }

Profiling is off by default. Turn it on with **Enable** on the inspector's [Performance tab](devtools.md#performance-tab), with `/cascadeui perf on`, or from code:

```python
from cascadeui import get_store

store = get_store()
store.enable_perf()  # (1)!
# ... use the panels you want to measure ...
store.disable_perf()  # (2)!
for sample in store.perf_samples:  # (3)!
    print(sample["action"], f"{sample['total_ms']:.1f} ms")
```

1. From here on, each action costs a few extra reads of the clock.
2. Stops recording and keeps what was recorded. [`clear_perf()`](../api/store.md#enable_perf) empties it.
3. The last 100 actions, oldest first, each a dict of the fields in [Reading the Numbers](#reading-the-dispatch-breakdown).

The store keeps the last 100 actions, the last 100 redraws, and the last 500 runs of a view or subscriber. The tab leaves out the inspector's own records, so use the bot in another channel, then click **Refresh** on the tab. It shows three cards:

| Card | One row per | Answers |
|---|---|---|
| Dispatch Timings | Phase, then the last 10 actions | Which part of handling an action is slow |
| Subscriber Timings | Subscriber, the 10 slowest | Which view is slow to run |
| Refresh Timings | View class, slowest first | Which panel is slow to redraw |

Each card opens with the minimum, p50 (half the samples are faster), p95 (95 in 100 are faster), and maximum, in milliseconds. A row gives its count, p50, p95, and maximum.

### Exporting a Profile { #exporting-a-profile }

**Export Report** sends you a private Markdown file with every sample the store holds: the summary, a table for each kind of sample with its times in UTC, and the same records as JSON. **Clear Samples** empties the store's samples, so a run before a change and a run after it can be compared.

## Reading the Numbers { #reading-the-dispatch-breakdown }

![Timeline: Kael clicks +1 on their counter, and the click's action is measured. A middleware waits first, then the reducer runs in well under a millisecond. Kael's redraw answers the click in one edit, which Discord takes 120 ms to accept, while Mira's counter on another message redraws at the same time as a task of its own. The hook runs after Kael's edit lands, and dispatch() returns when the hook ends.](../assets/guide/performance/click.svg)

Each action records:

| Field | Times |
|---|---|
| `reducer_ms` | The reducer |
| `middleware_ms` | The middleware, less the reducer |
| `notify_ms` | Choosing the views the action reaches, starting the runs of all but one, and the clicked view's own run, its edit to Discord included |
| `hooks_ms` | The [`store.on()`](../api/store.md#on) hooks |
| `total_ms` | From the first middleware to the last hook |
| `subscribers` | How many subscribers the store had |
| `edits` | The edits to Discord the action led to, other views' included |

The timeline above is one click, measured with stand-ins for the waits a bot has: Discord takes 120 ms to accept each edit, and a middleware and a hook each sleep, as a database call would. The sample reads `middleware_ms` 35.3, `reducer_ms` 0.05, `notify_ms` 126.9, and `hooks_ms` 47.3. Kael sees the new count when that edit lands, at 162 ms. Mira's counter redraws at the same time, so its edit adds nothing to Kael's click, and [`dispatch()`](../api/views.md#dispatch) returns at 210 ms, after the hook.

Actions dispatched inside a [`batch()`](state/batching.md#action-batching) record no sample of their own. The batch records one, [`BATCH_COMPLETE`](../api/actions.md#batch_complete), with a `batch_size`, and its `reducer_ms` and `middleware_ms` read 0, since each action's reducer ran when it was dispatched.

Start with the largest field:

- **`reducer_ms`.** A [`@cascade_reducer`](state/store.md#custom-reducers) gets a copy of each slot it reads, and that copy takes longer as the slot grows. Reach one entry with [`access_slot(state, name, key)`](state/subscribers-slots.md#application-slots), which copies it alone (see [One Entry of Many](state/store.md#one-entry-of-many)). Work out derived values in a selector or a [`@computed`](state/batching.md#computed-values) value.
- **`middleware_ms`.** Every middleware runs on every action, so one that waits on a database or a file adds that wait to each one.
- **`notify_ms`.** For a click, mostly the clicked view's edit to Discord. Without a click, a large figure points at many views or slow selectors: see the Subscriber card and [At Scale](#fan-out-cost-at-scale).
- **`hooks_ms`.** A slow `store.on()` hook. `dispatch()` waits for every hook, so start work that need not finish first as a task.

### The Subscriber Card { #reading-the-subscriber-breakdown }

```text
FleetPanel f3f5d7f0 n=34 p50=1.12ms p95=48.22ms max=156.03ms
```

A view is named by its class and the first 8 characters of its id, and a [`store.subscribe()`](state/subscribers-slots.md#outside-a-view) subscriber by the id it was given. `n` counts the runs: one per action its [`subscribed_actions`](../api/views.md#shared-class-attributes) and [`state_selector()`](../api/views.md#state_selector) let through, or fewer when several reach a view before its run starts, since those share it. A view's run is its [`on_state_changed()`](../api/views.md#on_state_changed), by default its [`build_ui()`](../api/views.md#build_ui) and its edit.

- A high p95 over a low p50: usually fast, sometimes slow, often an edit waiting on Discord. If those runs change nothing on screen, a selector stops them before they start.
- A high p50: real work on every run. Make the run cheaper, or rarer.

The Refresh card times [`refresh()`](../api/views.md#refresh) by view class, including the redraws that matched the panel on screen and sent nothing.

## How an Action Reaches the Views { #how-the-dispatch-pipeline-handles-notifications }

The view whose click dispatched an action runs inside `dispatch()`, so its redraw is the click's answer, sent in one request (see [Two Ways to Edit a Message](views/interactions.md#two-ways-to-edit-a-message)). Every other view the action reaches runs as a task of its own, a few at a time ([two per channel](state/subscribers-slots.md#concurrent-updates)), so a slow one holds up no click. [`send()`](../api/views.md#send), [`push()`](../api/views.md#push), and [`pop()`](../api/views.md#pop) [batch their actions](state/batching.md#the-library-already-batches-its-own-pipelines) with the view being shown as the one that runs inside.

![Animation: one match shown on seventeen panels in four channels. Kael clicks Goal on one, which dispatches GOAL_SCORED. Its own edit answers the click, reading 2 - 1. The other score panels redraw at the same time, two at a time in each channel, and a channel's third starts once a place is free. Twelve edits in all: the Lineup panels subscribe to the action, but their selector returns what it did before, and the Rules panels leave the action out, so neither sends anything.](../assets/guide/performance/reach.svg)

Hooks run once the clicked view's run ends, alongside the other views' runs, so a hook can finish before another view has redrawn. A test that checks what another view did awaits [`flush_notifications()`](../api/testing.md#flush_notifications) first.

### At Scale { #fan-out-cost-at-scale }

Every view an action reaches costs the event loop something before any work of its own, as the chart at the top shows:

| The view | Per view, per action |
|---|---|
| Leaves the action out of `subscribed_actions` | A microsecond or a few |
| Subscribes to it, and its `state_selector()` returns what it did last time | A few microseconds |
| Subscribes to it and redraws | Tens of microseconds, before its own build and edit |

The same loop answers every click in the bot. An action that 5,000 panels subscribe to and run for takes about a fifth of a second of its time on the machine measured. The runs start a few at a time, so a click waits for a slice of that (about 25 ms at most) and not the whole, but every run is still work, so a bot with thousands of panels gives each one only the actions it needs.

## Fewer Runs { #the-primary-knob-state-selectors }

Two settings decide whether a view runs at all. [Subscribers and Slots](state/subscribers-slots.md) has their rules:

1. `subscribed_actions`, the action types the view subscribes to. It is empty by default, so a view gets only an undo of its own, and an action left out costs the least.
2. `state_selector()`, what the panel shows. When it returns what it returned last time, nothing runs.

```python
from cascadeui import StatefulLayoutView, read_slot


class MatchPanel(StatefulLayoutView):
    subscribed_actions = {"SCORE_CHANGED"}  # (1)!

    def state_selector(self, state):  # (2)!
        match = read_slot(state, "matches", str(self.guild_id), default={})
        return match.get("red", 0), match.get("blue", 0)
```

1. Every other action passes this panel by.
2. The two numbers the panel shows. A tuple of them compares in one step.

<a id="minimal-selector"></a><a id="selector-return-value-rules"></a><a id="composite-selectors"></a>The selector runs inside `dispatch()` for every view subscribed to the action, and again around each redraw, so keep it a lookup, and return the values the panel shows rather than the dict they sit in. A dict is compared entry by entry whenever it is a new object, and every dict in a slot a `@cascade_reducer` read is one, since the reducer works on a copy.

<a id="when-a-selector-returns-none"></a>`None` is a value like any other: a selector that returns it after returning it runs nothing. <a id="undo-and-redo-bypass-the-action-filter-not-the-selector"></a>An undo reaches the views [Who Redraws After an Undo](state/undo.md#who-redraws) names, and their selectors are asked as for any other action.

### Measuring a Change { #beforeafter-workflow }

1. Enable profiling, use the panel, and note its row on the Subscriber card.
2. Narrow its `subscribed_actions` or its `state_selector()`.
3. Click **Clear Samples**, repeat the same clicks, and compare the row.

A good change lowers `n` and leaves `p95` about where it was. If the panel stops showing a change, the selector leaves out a value it shows.

## Less Work per Run { #when-selectors-are-not-enough }

When a view has to run, make the run cheaper:

- [`batch()`](state/batching.md#action-batching) turns several actions into one notification. A reset that changes six settings runs six reducers and each view once.
- [`@computed`](state/batching.md#computed-values) keeps a value worked out from the state and works it out again only when what it reads changes, so a build that reads it does not repeat the work.

## Timing Settings { #timing-and-concurrency-knobs }

These class attributes set when a click is answered and how edits are paced:

| Attribute | Default | What it does | More |
|---|---|---|---|
| [`auto_defer`](../api/views.md#shared-class-attributes) | `True` | Acknowledges a click the callback leaves unanswered | [Responding](views/responding.md#changing-the-defaults) |
| [`auto_defer_delay`](../api/views.md#shared-class-attributes) | `2.5` | Seconds before that acknowledgement, under `3.0`. The redraw that answers a click gets a second less, and at least half a second | [Responding](views/responding.md#changing-the-defaults) |
| [`ack_first`](../api/views.md#shared-class-attributes) | `False` | Acknowledges every click before anything else runs | [Responding](views/responding.md#changing-the-defaults) |
| [`serialize_interactions`](../api/views.md#shared-class-attributes) | `True` | Runs clicks on one view one at a time | [Responding](views/responding.md#changing-the-defaults) |
| [`refresh_cooldown_ms`](../api/views.md#shared-class-attributes) | `None` | The shortest gap between redraws no click asked for. Redraws inside it become one, and a [`reload()`](../api/views.md#reload) inside it waits too, a click's included | [Below](#pacing-a-panel-vs-guarding-a-button) |
| [`edit_timeout`](../api/views.md#shared-class-attributes) | `60.0` | Seconds an edit may stall before it is cancelled. `None` leaves aiohttp's own five minutes | [Known Limitations](known-limitations.md) |
| [`timeout`](../api/views.md#timeout) | `180` | Seconds after the last click or edit before the view closes | [Lifecycle](views/lifecycle.md#timeout) |

[`PersistenceMiddleware(restore_concurrency=8)`](../api/persistence.md#persistencemiddleware) sets how many panels a start restores at once (see the [persistence reference](../api/persistence.md)).

The acknowledgement timer is a task on the event loop. A callback that awaits a slow call still has its click acknowledged on time, but one that blocks the loop, with heavy computation or a synchronous database call, holds up the timer with everything else. That case is what `ack_first` is for.

### Watching the Safety Net { #watching-the-safety-net }

The timer logs when it had to answer for the callback, naming the view and the callback:

```text
INFO     Auto-defer backstop acked for FleetPanel (FleetPanel.place_ship) after its code used the full 2.50s budget: 2.61s since interaction creation by local clock
WARNING  Auto-defer ack missed the 3s deadline in FleetPanel (FleetPanel.place_ship): 3.42s since interaction creation by local clock (event-loop congestion, slow pre-callback work, or a rate-limit wait inside an earlier HTTP call)
```

The INFO line means the click worked only because the timer answered it, and a callback that logs it when the bot is quiet is the one that fails when the bot is busy. The WARNING means Discord had already dropped the click and the person saw "didn't respond in time". Both count from when Discord created the click, so time the click spent waiting on a busy bot is included. A callback with no name of its own is named by its control's label, placeholder, or `custom_id`.

### Pacing a Panel vs. Guarding a Button { #pacing-a-panel-vs-guarding-a-button }

| The question | The tool | Applies to |
|---|---|---|
| "This panel redraws itself too often." | `refresh_cooldown_ms` | The whole view, for everyone looking at it |
| "People mash this one expensive button." | [`with_cooldown()`](components/extras.md#a-cooldown) | One button, for each person by default |
| "Discord is telling the bot to slow down." | Nothing: the library waits as long as Discord asks | Every edit |

![Timeline: an edit lands and opens the refresh_cooldown_ms window. Three refresh() calls arrive inside it and nothing is sent: they are held, and the newer embed replaces the older one. When the window ends, one edit carries the newest of each: embed B and the content.](../assets/guide/performance/cooldown-window.svg)

`refresh_cooldown_ms` paces a panel that redraws on its own, such as a scoreboard fed by match results. It is the wrong guard for a button: it holds the panel for everyone, and a `reload()` the button starts waits out the window too. Guard the button instead:

```python
from discord.ui import ActionRow

from cascadeui import StatefulButton, StatefulLayoutView, card, with_cooldown


class BoardView(StatefulLayoutView):
    def build_ui(self):
        self.clear_items()
        refresh = StatefulButton(label="Refresh", callback=self.refresh_scores)
        with_cooldown(refresh, seconds=5)  # (1)!
        self.add_item(card("## Scores", ActionRow(refresh)))

    async def refresh_scores(self, interaction):
        await self.reload()
```

1. Each person may refresh once every 5 seconds, and nobody else waits for it.

## Keep Requests Off the Render Path { #keep-http-off-the-render-path }

A view's `build_ui()` and [`on_load()`](../api/views.md#on_load) run before its panel appears or changes, so every request they make adds to the wait. One request per row is the costly shape, such as `bot.fetch_user()` for each of twenty rows: every `fetch_user()` shares one Discord rate-limit bucket, so `asyncio.gather()` runs only as many at once as Discord allows, and the first runs alone until Discord's answer says how many that is.

- Read from the cache: `bot.get_user()`, `guild.get_member()`, and the other `get_*` methods send no request.
- Fetch once, in `on_load()`, and draw from what it returned.

The library logs a WARNING, once per view class, when `on_load()` runs longer than `auto_defer_delay`:

```text
ProfileView.on_load() took 4.2s, over auto_defer_delay (2.5s). Slow preloads on the render path delay navigation and compete with interaction acks. Keep HTTP off the render path: resolve from cache, or batch fetches into one round-trip.
```

## Related { #see-also }

- [DevTools](devtools.md): the inspector's other tabs and the `/cascadeui` commands.
- [Subscribers and Slots](state/subscribers-slots.md): what a view subscribes to and when it redraws.
- [Known Limitations](known-limitations.md): what happens when Discord is slow or a request fails.
