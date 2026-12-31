# Building and Sending

A view draws its panel in [`build_ui()`](../../api/views.md#build_ui), loads anything it has to wait for in [`on_load()`](../../api/views.md#on_load), and goes to
Discord with [`send()`](../../api/views.md#send). This page covers those three steps, redrawing with [`redraw()`](../../api/views.md#redraw), and the settings that
apply to every message a view sends.

## Two Kinds of View { #two-kinds-of-view }

Discord has two message layouts, and CascadeUI has a view class for each:

- **[`StatefulLayoutView`](../../api/views.md#statefullayoutview)** builds the whole message from components (Discord's
  Components V2, so the docs call it a V2 view). Text, images, and controls sit together in cards, each with its own
  accent color. Use it for new views.
- **[`StatefulView`](../../api/views.md#statefulview)** is the classic layout, called V1 in the docs: embeds and text on
  top, rows of buttons and selects underneath.

Both get every CascadeUI feature, from state and navigation to instance limits. They differ in how the
message is made:

| | `StatefulLayoutView` | `StatefulView` |
|---|---|---|
| The message's content | The view's components | Embeds and text, returned by `build_ui()` or passed to `send()` |
| Buttons and selects | Inside an `ActionRow`, anywhere in the layout | Up to 5 rows under the content |
| Components per message | 40, counting every nested one | 25 (5 rows of 5) |
| Accent color | One per card | One per embed |
| After [`exit()`](../../api/views.md#exit) | Stays on screen with its controls disabled | Keeps its embeds, and the controls are removed |

The examples on this page use `StatefulLayoutView`, with a tab for `StatefulView` where the code differs.
Prebuilt views for menus, forms, wizards, tabs, pages, and leaderboards are on the
[Patterns](../patterns/index.md) pages.

## Drawing the Panel { #drawing-the-panel }

`build_ui()` draws the panel from the view's data. After the data changes,
[`await self.redraw()`](../../api/views.md#redraw) runs `build_ui()` again and shows the result. A
`StatefulView`'s `build_ui()` returns the message's content, and the send reads it.

The send runs `build_ui()` for the first message, after `on_load()` has loaded the view's data, so `__init__` only
sets values. Calling `build_ui()` in `__init__` draws the view sooner, which a test may want. The send draws only
a view that is still empty, so a panel `__init__` drew goes out as it was then, before the data loads.

=== "StatefulLayoutView"

    ```python
    import discord

    from cascadeui import StatefulButton, StatefulLayoutView, card


    class CounterView(StatefulLayoutView):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.count = 0

        def build_ui(self):
            self.clear_items()
            self.add_item(card(f"Count: **{self.count}**"))
            self.add_item(
                discord.ui.ActionRow(StatefulButton(label="+1", callback=self.increment))
            )

        async def increment(self, interaction: discord.Interaction):
            self.count += 1
            await self.redraw()
    ```

=== "StatefulView"

    ```python
    import discord

    from cascadeui import StatefulButton, StatefulView


    class CounterView(StatefulView):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.count = 0
            self.add_item(StatefulButton(label="+1", callback=self.increment))  # (1)!

        def build_ui(self):
            return {"embed": discord.Embed(description=f"Count: **{self.count}**")}  # (2)!

        async def increment(self, interaction: discord.Interaction):
            self.count += 1
            await self.redraw()
    ```

    1. The controls are added once and stay. Only the embed changes.
    2. The message's content: `send()` posts it, and `redraw()` sends it with the edit.

What `build_ui()` does depends on the class:

- **`StatefulLayoutView`**: it removes the components with [`clear_items()`](../../api/views.md#add_item) and adds them again. Buttons and
  selects go inside a `discord.ui.ActionRow`, since Discord refuses one placed directly on the view. Builders such
  as [`button_row()`](../../api/components.md#button_rowbuttons-stylesecondary-emojinone-custom_idnone-allow_double_clickfalse)
  and [`action_section()`](../components/layout-builders.md#a-button) place buttons
  for you. [Layout Rules and Limits](../components/layout-rules.md) lists what goes where.
- **`StatefulView`**: it returns a dict of `embed=`, `embeds=`, or `content=`. `send()` posts it, and what you pass to
  `send()` takes the place of the field it names. `redraw()` and a state change send it with the edit. So does a
  [`push()`](../../api/views.md#push) or [`pop()`](../../api/views.md#pop) that shows the view, unless the view sets
  [`nav_rebuild`](navigation.md#the-rebuild-callback).

`build_ui()` draws from what the view already holds. Data you have to await is loaded in `on_load()`.

## Loading Data { #loading-data }

When the panel shows data you have to await, such as rows from a database, load it in
[`on_load()`](../../api/views.md#await-on_load-override). The library awaits it before the view is sent, so
the first panel already shows the data:

```python
class ProfileView(StatefulLayoutView):
    def __init__(self, *, db, **kwargs):
        super().__init__(**kwargs)
        self.db = db  # (1)!
        self.profile = None

    async def on_load(self):
        self.profile = await self.db.fetch_profile(self.user_id)

    def build_ui(self):
        self.clear_items()
        self.add_item(card(f"## {self.profile.name}", f"Level {self.profile.level}"))
        self.add_item(
            discord.ui.ActionRow(StatefulButton(label="Refresh", callback=self.reload_profile))
        )

    async def reload_profile(self, interaction: discord.Interaction):
        await self.reload()  # (2)!
```

1. A keyword of your own. See the warning below for the names the library reserves.
2. [`reload()`](../../api/views.md#reload) comes with every view: it runs `on_load()` again and then [`redraw()`](../../api/views.md#redraw), so `build_ui()` draws what the load fetched.

`on_load()` runs at these points:

- **Before the first send.** The panel goes out once the data is in.
- **On a view pushed or popped to.** The screen loads before the message changes to show it, so a Back button
  shows fresh data. See [Navigation](navigation.md).
- **[`reload()`](../../api/views.md#reload)** runs `on_load()` and then `redraw()`. Use it for a Refresh button, or
  after a click changed data `on_load()` fetches. A change to the view's own attributes needs only `redraw()`.
      - The redraw shows only what `build_ui()` draws, so an item `on_load()` adds on its own is gone after a reload.
      - Do not name a Refresh button's callback `reload`. The library calls `reload()` with no arguments (a persistent
        leaderboard's restore does), and one that takes the click raises `TypeError` there.
- **[`load()`](../../api/views.md#await-load)** runs `on_load()` without redrawing, for a view whose data
  another view reads.

A state change, a page turn, or a tab switch redraws from what was last loaded, without calling `on_load()`.

`on_load()` runs one at a time on each view, whichever of these started it, so two loads never mix their
results and the last to run shows the freshest data. A state change that arrives during a load redraws once
the load finishes. The library's own loading outside `on_load()` takes the same turns: a leaderboard's
rebuild, a tab or wizard step, and a [`from_cursor()`](../../api/patterns.md#from_cursor) page. An [`on_state_changed()`](../../api/views.md#on_state_changed) override that fetches data
itself does not, so fetch in `on_load()`.

So the rule for a plain view is: fetch in `on_load()`, draw in `build_ui()`. The patterns are the exception: they draw
in `on_load()` too.

![A time line of the ProfileView above, with a database call that takes 1 second. send() runs on_load() first and posts the panel at 1.0 s showing Level 4. Kael clicks Refresh at 1.5 s, and the panel is edited at 2.5 s to Level 5. A timer's reload() at 1.7 s waits for that load, then loads, and the panel is edited at 3.5 s to Level 6](../../assets/guide/views/building/loading.svg)

Fetch first and draw after, with no `await` between `clear_items()` and the last [`add_item()`](../../api/views.md#add_item). A `refresh()`
your own code makes from another task, such as a timer, sends the components as they are at that moment, and
could send a panel half drawn. A `build_ui()` that reads only what `on_load()` loaded never leaves one.

!!! warning "Keep your data off the reserved keywords"
    Seven constructor keywords already mean something to the library: `context`, `interaction`,
    `state_store`, `session_id`, [`user_id`](../../api/views.md#shared-constructor-parameters), [`guild_id`](../../api/views.md#shared-properties), and [`parent`](../../api/views.md#parent). A value passed under one of them is
    read, not stored: a database ID passed as `user_id` becomes the view's owner, and no one can click it.
    Pass your own data under names of your own, as `db=` above.

??? note "More on loading"
    **Load only the view's own data.** Calling the view's own `reload()` or `load()` from inside its
    `on_load()` raises `RuntimeError`, since a load is already running. So does an `on_load()` that awaits
    another view's `reload()` while that view's `on_load()` awaits this one: reload the other view after
    this load returns. Routed through `asyncio.gather()` or a task the `on_load()` created, the same cycle
    cannot be detected, and logs a warning naming the view after 30 seconds.

    **Reloading from `on_state_changed()`.** Await `self.reload()` directly. Awaiting a separate task that
    reloads the same view, such as `await asyncio.gather(self.reload())`, waits on a reload that is waiting
    for the redraw. Nothing raises, and a warning naming the view is logged after 30 seconds.

    **Slow loads.** An `on_load()` that takes longer than [`auto_defer_delay`](../../api/views.md#shared-class-attributes) (2.5 seconds by default) logs a
    warning naming the view, once per class. The send waits for it, and so does a click that pushes to the
    view. A slash command shows "*Bot* is thinking..." from that point until the panel takes its place (see
    [After the Answer](interactions.md#after-the-response)).

    **Reloads inside a cooldown.** On a view with
    [`refresh_cooldown_ms`](../performance.md#timing-and-concurrency-knobs) set, or one waiting out a rate
    limit, a `reload()` made inside the window runs at its end, `on_load()` included, even from a click. A
    Refresh button therefore cannot query the data source faster than the window allows. A click's
    `refresh()` still goes out at once.

## Sending a View { #sending }

Build the view with the command's `interaction` or `ctx`, so it knows who opened it and where to reply, then
call [`send()`](../../api/views.md#send):

=== "Slash command"

    ```python
    @bot.tree.command(description="Show your profile")
    async def profile(interaction: discord.Interaction):
        await ProfileView(interaction=interaction, db=bot.db).send()
    ```

=== "Prefix or hybrid command"

    ```python
    from discord.ext import commands


    @bot.hybrid_command(description="Show your profile")
    async def profile(ctx: commands.Context):
        await ProfileView(context=ctx, db=bot.db).send()
    ```

`send()` posts the panel, records who opened it, and registers the view with the store, its session, and its
instance limit, all in one call. It takes:

- **`ephemeral=True`** to show the panel only to the person who ran the command. Discord limits how long the
  bot can change it, and a prefix command posts it publicly (see [Ephemeral Views](ephemeral.md)).
- **`file=`** or **`files=`** to upload files with the message. See
  [Files and Media](../components/files.md).
- **`allowed_mentions=`** for this message's [mention rules](#mention-rules).
- On a `StatefulView`, **`content=`**, **`embed=`**, and **`embeds=`**. The dict its `build_ui()` returns
  fills what you leave out: text you pass shows above the view's embed, and an embed you pass takes its
  place. `embeds=[]` sends your text alone. A send given none of them uses its `nav_rebuild`'s dict when
  `build_ui()` gives no content. The dict's [`allowed_mentions`](../../api/views.md#allowed_mentions) go with its text unless you pass your own.

### When Nothing Is Sent { #when-nothing-is-sent }

`send()` returns the message it posted, or `None` when the send left no live view on a new message. That
happens in four cases:

1. **[`on_pre_send()`](../../api/views.md#await-on_pre_sendinteraction-override) returned `False`.**
   Nothing is posted or registered, and the command's interaction is still unanswered, so the hook can
   reply with [`respond()`](../../api/views.md#respond) to say why.
2. **The instance limit refused the view.** With `instance_policy = "reject"`, a person already at
   [`instance_limit`](../../api/views.md#shared-class-attributes) gets the view's [`on_instance_limit()`](../../api/views.md#on_instance_limit) reply instead. See
   [How Many Can Exist](instances.md).
3. **A participant was already taken.** With `auto_register_participants = True`, someone in
   [`allowed_users`](../../api/views.md#shared-class-attributes) was already in another instance of the view.
4. **The view closed while it was being sent.** Something called `exit()` on it (its own `on_load()`, another task, or a
   newer instance replacing it), or [`stop()`](../../api/views.md#stop) stopped it. Before the view finished loading,
   nothing is posted, and the person sees a failed command unless your code replied. After that, the message is posted
   and then closed the way the close asked: frozen or deleted.

In every case the library cleans up after itself: no entry in the store, no place taken in its instance limit, and no
live message. A view already live on a message, sent again and refused, stays live on its old message. So check the
result before doing anything that assumes the panel is up:

```python
view = ProfileView(interaction=interaction, db=bot.db)
if await view.send() is None:
    return  # refused, and the refusing hook replied
view.start_countdown()
```

To keep that check inside the class, override `send()` and pass its keywords on:

```python
async def send(self, **kwargs):
    message = await super().send(**kwargs)
    if message is not None:
        self.start_countdown()
    return message
```

??? note "More on sending"
    **Sending a view again.** A view that is already live on a message moves when you send it again: once
    the new message is posted, the old one closes as `exit()` would close it, frozen or deleted by
    [`exit_policy`](../../api/views.md#shared-class-attributes), and stops answering clicks. A send that fails leaves the view where it was.

    **Views that cannot be sent.** `send()` raises `RuntimeError` on a view that has closed, including one
    whose earlier send failed or was refused, and on one already being sent. Build a new view instead.

    **`on_pre_send()` runs first,** before `on_load()` and before anything is posted, so a refusal costs
    nothing. It receives the command's interaction, or `None` for a prefix command.

## Redrawing { #redrawing }

After the view changes, call [`redraw()`](../../api/views.md#redraw), which runs `build_ui()` again and edits the
message to match. It works at any time, from a click's callback or from code of your own, such as a timer.
[`refresh()`](../../api/views.md#refresh) does less of that work, and [`reload()`](../../api/views.md#reload) does
more:

![Animation: a panel reads Level 4, Not pinned, though the view is pinned by now and the database says level 5. Three steps lead to the message: on_load() fetches, build_ui() makes the components, and the edit sends them. refresh() joins at the edit: the components have not changed, so nothing is sent. redraw() joins at build_ui(), and the panel reads Pinned. reload() starts at on_load(), and the panel reads Level 5.](../../assets/guide/views/building/calls.svg)

Start a timer in `on_load()` with [`create_task()`](../../api/views.md#create_task), which ties the task to the
view: `exit()`, a timeout, and a push or pop away cancel it. `on_load()` runs again on `reload()` and an ephemeral
Continue, so keep the task it returns and start another only when that one is done, or pass `key=`, and each
call replaces the task started before under that key.
[v2_player.py](../../examples.md#v2_playerpy) moves a progress bar this way with `redraw()`, and since an edit
that changes nothing is not sent, its timer costs no requests while the player is paused.

`refresh()` sends the components as they are. It does not rebuild them: `redraw()` runs `build_ui()` first, and
a `StatefulView`'s `build_ui()` dict goes with its edit.

It accepts `content=`, `embed=`, `embeds=`, `attachments=`, and `allowed_mentions=`. `refresh()` chooses
between three ways to edit a message at run time, and other keywords, such as `suppress=` or
`delete_after=`, work with only some of them, so it raises `TypeError` for them rather than working only some
of the time. For a one-off edit that needs one, edit `view.message` directly.

`refresh()` returns a [`RenderOutcome`](../../api/views.md#refresh) saying what happened, such as [`RENDERED`](../../api/views.md#renderoutcome)
or [`SKIPPED`](../../api/views.md#renderoutcome) (nothing had changed, so nothing was sent). Most code can ignore it.

When the message has been deleted, the view closes, as it does when Discord reports the deletion (see
[When the Message Is Deleted](lifecycle.md#message-deletion)). A request that never reaches Discord, such as one lost to a network
failure, is not raised: the edit is dropped, [`refresh_degraded`](../../api/views.md#refresh_degraded) is
set, and the next change sends the panel again. See
[A Request That Never Reaches Discord](../known-limitations.md#transport-failures-degrade-quietly).

## Redrawing When State Changes { #redrawing-when-state-changes }

When a view shows data from the [state store](../state/index.md), the library redraws it for you. List the
actions the view reacts to in [`subscribed_actions`](../../api/views.md#shared-class-attributes). On each one, the default
[`on_state_changed()`](../../api/views.md#on_state_changedstate-override) calls `redraw()`, which runs
`build_ui()` and `refresh()`, passing on the dict a `StatefulView`'s `build_ui()` returns:

```python
class ScoreView(StatefulLayoutView):
    subscribed_actions = {"SCORE_CHANGED"}

    def build_ui(self):
        self.clear_items()
        score = self.state_store.state["application"].get("score", 0)
        self.add_item(card(f"Score: **{score}**"))
```

The score gets there through a reducer, the function that writes an action's change to the store. See
[A Counter Every Panel Shares](../state/store.md#a-counter-every-panel-shares) for one from start to finish.

![Code dispatches SCORE_CHANGED with no click. The view subscribes to it, so build_ui() runs and one edit changes the panel from Score 0 to Score 7. Code then dispatches THEME_CHANGED, which the view does not subscribe to: nothing runs and no edit is sent](../../assets/guide/views/building/redraw.svg)

`subscribed_actions` is empty by default, so a view redraws for no action until you list one, except an undo or
redo of its own. Every action it lists redraws it, so list only the actions that change what it shows.
[Subscribers and Slots](../state/subscribers-slots.md) covers the rest of the subscription.

Override `on_state_changed()` to do more than redraw:

```python
class MatchView(StatefulLayoutView):
    subscribed_actions = {"MATCH_UPDATED"}

    async def on_state_changed(self, state):
        if state["application"]["match"]["finished"]:
            await self.exit()
            return
        await super().on_state_changed(state)
```

## Mention Rules { #mention-rules }

Discord reads the mentions in a message again on every edit, so a panel that names users can notify them
each time it redraws: a leaderboard rebuilt on every score change, a lobby redrawn on every join. Set
[`allowed_mentions`](../../api/views.md#allowed_mentions) once on the class:

```python
class ScoreboardView(StatefulLayoutView):
    allowed_mentions = discord.AllowedMentions.none()
```

It applies to the send and to every edit the view makes after it: each `refresh()`, each push or pop, and
the edit that disables the panel when it closes. The default, `None`, uses the bot's own rules
(`commands.Bot(allowed_mentions=...)`) on every one of those edits.

To notify for one message, such as announcing a winner, pass `allowed_mentions=` to `send()` or
`refresh()`. [`LeaderboardLayoutView`](../../api/patterns.md#leaderboardlayoutview) sets `AllowedMentions.none()`, since a ranking that notified its top ten
on every update is rarely wanted, and so does [`FormLayoutView`](../../api/patterns.md#formlayoutview), whose card
shows what people typed. Set the same on any panel that shows text people typed: a typed `@everyone` would
otherwise notify through the bot's own rules. Pass that text through `discord.utils.escape_markdown()` as well, so a
`*` or `_` in it shows as typed instead of changing how the line looks.

## One-Off Cards { #one-off-cards }

For a card that needs no class of its own, such as a stats readout or a confirmation, pass it to
[`DisplayLayoutView`](../../api/views.md#displaylayoutview):

```python
from cascadeui import DisplayLayoutView, card, key_value

stats = card("## Session Stats", key_value({"Games": 5, "Wins": 3}))
await DisplayLayoutView(interaction=interaction, container=stats).send(ephemeral=True)
```

`container` also takes text, which it shows in a card, or a list, such as a mention above a card. To post outside a
command, pass `context=` the channel or the person (`context=member` sends a direct message). To show something
else later, assign it and redraw:

```python
progress = DisplayLayoutView(interaction=interaction, container="Working...")
await progress.send()
progress.container = card("## Done", "The report is ready.")
await progress.redraw()
```

Buttons inside the card work as they do on any view, with one default changed from `StatefulLayoutView`:
[`owner_only`](../../api/views.md#shared-class-attributes) is `False`, so anyone can click them. A card with nothing to click
needs no cleanup: when it times out, the library closes the view without editing the message, since there is
nothing to disable. With `timeout=None` it closes 15 minutes after its last edit. To close one sooner and leave its
message up, call `await view.exit(delete_message=False)`, not `stop()`, which leaves the view registered.

A closed card stays on screen and can still be redrawn, but a button added after that is disabled. When the last
card has buttons, give the view a `timeout` longer than the work, such as `timeout=3600`.

For log entries and other messages the bot never changes, a plain `discord.ui.LayoutView(timeout=None)` filled with
the same builders works too, and [dynamic buttons](../persistence/dynamic-buttons.md) keep working on it after a
restart. The library's checks before a send do not run for one.

## Related

- [Class Settings](class-settings.md): the checks on class attributes, and changing one for one view.
- [Responding to Clicks](responding.md): what a callback does with the click, and `respond()`.
- [Lifecycle and Closing](lifecycle.md): timeouts, `exit()`, and what a closed panel looks like.
- [Layout Builders](../components/layout-builders.md): [`card()`](../../api/components.md#card), sections, and rows.
- [Subscribers and Slots](../state/subscribers-slots.md): reading the store and choosing what to redraw for.
