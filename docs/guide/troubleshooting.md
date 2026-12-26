# Troubleshooting

Find what you saw: something on Discord, a line in the bot's log, or an exception in your code. Each entry says
what causes it and links the page that explains it in full. The library's quieter lines, such as a dropped click,
log at `DEBUG`, which [`setup_logging(level="DEBUG")`](../api/utilities.md#logging) shows.

## Messages on Discord { #on-discord }

### "*Your bot* didn't respond in time" { #this-interaction-failed }

Discord shows this in red under the message, with your bot's name, when nothing answers a click within 3 seconds.
Older versions of Discord said "This interaction failed". CascadeUI answers every click for you: a quick
callback's redraw is the answer, and a callback still running at 2.5 seconds has its click acknowledged.

![A quick callback's refresh() answers the click in one request. A slow callback is acknowledged at 2.5 seconds, before Discord's 3-second limit, and its edit follows](../assets/guide/views/responding/timeline.svg)

When it still appears, the cause is one of these:

- **`auto_defer = False`.** The 3 seconds belong to your callback, which has to answer. See
  [Changing the Defaults](views/responding.md#changing-the-defaults).
- **Code that blocks the event loop**, such as heavy computation or a synchronous database call, holds up the
  2.5-second timer with everything else. Await the slow call, or set `ack_first = True`. See
  [Timing Settings](performance.md#timing-and-concurrency-knobs).
- **Many clicks queued on one view.** Each waits its turn, and an acknowledgement that reaches Discord late
  still fails, although the callback runs. See the notes under
  [Changing the Defaults](views/responding.md#changing-the-defaults).
- **A slow Discord.** When Discord is slow to accept the answer itself, no setting helps. See
  [When the Answer Is Slow Too](known-limitations.md#when-the-answer-is-slow-too).
- **A panel nothing runs anymore.** A panel sent before the bot restarted has no view behind it unless it is
  [persistent](persistence/panels.md): discord.py drops the click, and nothing answers. A private panel whose view
  closed after its [15 minutes](views/ephemeral.md#ephemeral-editability-expires-after-15-minutes) keeps buttons
  that fail the same way.
- **A dynamic button that cannot be rebuilt from its id**, such as one with letters in a group named for an id.
  discord.py logs the error. See [Template Rules](persistence/dynamic-buttons.md#template-rules).

### "You cannot interact with this." { #you-cannot-interact-with-this }

The panel answers only its owner ([`owner_only`](../api/views.md#shared-class-attributes), on by default) or the people in [`allowed_users`](../api/views.md#shared-class-attributes). Set
`owner_only = False` to open it to everyone, or list who may click. See [Who May Click](views/access.md#who-may-click),
and [Changing the Refusal](views/access.md#changing-the-refusal) for other words.

### "This session is full." { #this-session-is-full }

The owner and the players already joined fill [`participant_limit`](../api/views.md#shared-class-attributes). See
[Capping the Number of Players](views/access.md#capping-the-number-of-players).

### "You already have one of these open. Close it first." { #you-already-have-one-of-these-open }

The view's [`instance_limit`](../api/views.md#shared-class-attributes) refused a new panel: under `instance_policy = "reject"`, or under `"replace"` when the
panels filling the count are not this person's to replace. The words follow the limit and its scope, such as
"One of these is already open in this server." See
[When the Limit Is Reached](views/instances.md#instance-policy).

### "Something went wrong" { #something-went-wrong }

A private red card with this title, reading "That didn't work because of an error in the bot.",
means the code behind the click or modal raised. The log holds the traceback at `ERROR`, starting
`Error in <item> of view <Class>:` for a panel, `Error in a click on <Class>` for a dynamic button, and
`Error in the modal '<title>'` for a modal. Once [`setup_logging()`](../api/utilities.md#setup_logging) has run,
that is the library's log, and before it discord.py's.

See [When a Callback Raises](views/lifecycle.md#when-a-callback-raises).

### "This session has ended." { #this-session-has-ended }

A `with_confirmation` Yes was clicked, or a modal's answer refused, after the view that opened it closed, so nothing
ran. A [Continue button](#only-a-continue-button) clicked once its view is gone, as after a restart, says it too, and is
disabled.

### "This panel had already closed when you sent your answer." { #panel-had-already-closed }

A modal was submitted after the view that opened it closed. Its callback ran, and gave no reply of its own: see
[When the View Closes First](components/modals.md#when-the-view-closes-first).

### "Could not continue this session. Try again, or reopen it from the original command." { #could-not-refresh-this-view }

The panel did not come back at a Continue: `on_load()` or its redraw raised (the log holds the error), or
Discord refused the edit. The Continue button stays, so clicking it again tries again. See
[When the Continue Fails](views/ephemeral.md#handling-refresh-failures-on_reopen_failure).

### "This form is no longer open. Please open it again." { #this-form-is-no-longer-open }

A modal opened for one person was submitted by someone else, which modals sharing a fixed `custom_id` allow. See
[Modals and Inputs](components/modals.md#less-common-cases).

## Panels on Discord { #panels-on-discord }

### A Click That Does Nothing { #a-click-that-does-nothing }

The library answered the click without running its callback, and logged why at `DEBUG`:

```text
Dropped a click on FleetPanel ('fleet_place'): the view has closed
```

One of these happened:

- It was a second click while the person's first was still running ([Double
  Clicks](views/responding.md#double-clicks)).
- It came from an older screen, for a control the view has since disabled or removed.
- It was made on a page, tab, or step the view was turning from ([When the Page
  Turns](components/layout-rules.md#when-the-page-turns)).
- The view had closed. A button that does the
same on every page needs a `custom_id` of its own. A counter that misses quick clicks needs
`allow_double_click=True`.
[Where to Look](devtools.md#debugging-tips) shows how to follow a click further.

### The Panel Does Not Change After a Click { #the-panel-does-not-change }

The callback ran and the click was answered, but the panel looks the same:

- The callback changed the view's data and called `refresh()`, which sends the panel as it stands. Call
  [`redraw()`](../api/views.md#redraw), which runs `build_ui()` first.
- The callback dispatched an action the view does not list in
  [`subscribed_actions`](../api/views.md#shared-class-attributes), so the view did not redraw.
- It wrote to `self.scoped_state` directly. Use [`dispatch_scoped()`](state/scoped.md#writing). [`DirectWriteCheck`](middleware.md#direct-write-check) finds these.
- The view went out through discord.py's own `send_message(view=...)`, a followup, or `channel.send(view=...)`
  instead of its own `send()`, so it has no message to edit. The first click on such a view logs a warning
  naming its class (once per class).

### The Old Panel Disappeared { #the-old-panel-disappeared }

A view with an `instance_limit` and the default `instance_policy = "replace"` closes the person's oldest panel to
make room, and the default `replace_policy = "delete"` deletes its message. `"disable"` leaves it in place, closed.
See [When the Limit Is Reached](views/instances.md#instance-policy).

### The Buttons Turned Grey { #the-buttons-turned-grey }

The view closed. By default it times out 180 seconds after its last click or edit. Set a longer [`timeout`](../api/views.md#timeout), or
`timeout=None`. See [Timeout](views/lifecycle.md#timeout) and
[What a Closed Panel Looks Like](views/lifecycle.md#what-a-closed-panel-looks-like).

### Only a Continue Button { #only-a-continue-button }

A private panel meant to outlast Discord's 15-minute limit is replaced by a Continue button once 13.5 minutes
pass without a click, and a click brings the panel back on the same message. See
[The Continue Button](views/ephemeral.md#auto-refresh-for-long-lived-ephemerals).

### Buttons Stop Working After a Restart { #buttons-stop-working-after-a-restart }

Only a persistent panel comes back. A click on any other panel sent before the restart fails with "*your bot*
didn't respond in time" (a Continue button answers [This session has ended.](#this-session-has-ended)). For a persistent panel that still does not answer, check that:

- persistence is installed with `bot=` in `setup_hook` ([Setup](persistence/setup.md#setup))
- every control has a `custom_id` ([Requirements](persistence/panels.md#requirements))
- the cog defining the panel's class loads before [`setup_middleware()`](../api/store.md#setup_middleware), or
  [`get_store().persistence_manager.reattach()`](../api/persistence.md#reattach) runs after it loads
  ([Panels Loaded Later](persistence/panels.md#re-driving-reattach-after-a-runtime-cog-load))

`/cascadeui unreachable` lists the panels whose message could not be reached ([Where to Look](devtools.md#debugging-tips)).

### An Image Does Not Show { #an-image-does-not-show }

A panel names an upload as `attachment://<name>`, and the file has to travel with every send and edit that names
it. Discord refuses a request whose components name a missing file, and an embed image naming one shows nothing.
Return the files from [`get_files()`](../api/views.md#get_files) and every request the library makes carries them. See
[Uploading a File](components/files.md#uploading-a-file)
and [Files the View Supplies](components/files.md#files-the-view-supplies).

### The Panel Updates a Moment Late { #the-panel-updates-late }

Discord was slow to accept the redraw, and the library sent it again once the click was acknowledged. See
[A Click Updates Late](known-limitations.md#fast-path-stall-under-discord-edit-latency).

### A Command Does Not Appear { #a-command-does-not-appear }

A slash command reaches Discord through `await bot.tree.sync()`, as in
[The Whole File](../learn/first-panel.md#the-whole-file). A typed `!` command needs the message content intent:
`intents.message_content = True`, with the intent switched on in the Discord Developer Portal
([Send It From a Command](../learn/first-panel.md#send-it-from-a-command)).

## In the Log { #in-the-log }

### `Dropped a click on ...` { #dropped-a-click-on }

`DEBUG`. See [A Click That Does Nothing](#a-click-that-does-nothing).

### `No reducer found for action type ...` { #no-reducer-found }

`WARNING`. An action was dispatched that has no reducer, hook, or subscriber, most often a misspelled
type. See [Action History](state/store.md#action-history).

### `Overwriting existing reducer for action type ...` { #overwriting-existing-reducer }

`WARNING`. A second [`@cascade_reducer`](../api/store.md#cascade_reducer) for the same type replaced the first. The
same function defined again, as a cog reload does, replaces itself without it, while two functions a factory makes
from different values are two reducers. See
[Custom Reducers](state/store.md#custom-reducers).

### `Acting-view fast path exceeded ...` { #acting-view-fast-path-exceeded }

`INFO`. See [The Panel Updates a Moment Late](#the-panel-updates-late) and
[Watching for It](known-limitations.md#watching-for-stalls).

### `... attachment reference(s) have no matching discord.File in this send` { #attachment-references-without-a-file }

`WARNING`. See [An Image Does Not Show](#an-image-does-not-show).

### `PostgresBackend has waited ...s to create its tables` { #postgres-waited-to-create }

`WARNING`. The bot does not start while a start creates a missing table or index on PostgreSQL, and another start
is creating them, or a session holds a lock on one of the tables (a transaction left open, a migration). The
message gives the query that finds that session, and [Several Processes](persistence/backends.md#cross-process-invalidation)
says when starts wait.

### `A click on <Class> has waited 30s for its turn: ...` { #click-waited-for-its-turn }

`WARNING`, once per view class and control. Clicks and modals on a view run one at a time, and a callback still running
holds every later click, here one waiting on `bot.wait_for()`, a modal, or another view. Wrap that wait in `async with
self.release_turn():`, or give it a timeout. See [Clicks Take Turns](views/responding.md#clicks-take-turns).

The line starts `The modal '<title>' on <Class>` when a submitted modal waited, and that modal then runs beside the
click.

### `<Class> received a click but was never sent through its own send() ...` { #never-sent-through-its-own-send }

`WARNING`, once per view class. Send the view with `await View(..., interaction=interaction).send()`. See
[The Panel Does Not Change After a Click](#the-panel-does-not-change).

### `<Class> defines state_selector() but subscribed_actions is empty ...` { #selector-hears-nothing }

`WARNING` when the view is first shown (sent, pushed or popped to, or restored), once per view class. The view gets no
action, so its selector never runs. List the actions it redraws for in `subscribed_actions`, or set it to `None` to get
every action. See [Selectors](state/subscribers-slots.md#selectors).

### `<Class> could not go back after a move that failed ...` { #could-not-go-back }

`ERROR`. A page, tab, or step was put back, and its hook failed again for the one kept. The view loads that data
before the next click uses it. See
[Pages, Steps, and Tabs Step Back](known-limitations.md#pages-steps-and-tabs-step-back).

### `This was raised while pop() rebuilt <Class> ...` { #raised-while-pop-rebuilt }

A note on an error, printed with its traceback from Python 3.11, and on 3.10 a `WARNING` once per class. `pop()`
built the view below again, and something in that build raised. See
[What Comes Back on pop()](views/navigation.md#what-a-pop-restores-and-what-it-does-not).

### `<Class> was restored with nothing to click ...` { #restored-with-no-components }

`WARNING`, once per view class. The panel draws its buttons only once `on_load()` has run, which a restore does not
do, so clicks on its message reach nothing until something draws them. Draw the controls in `__init__` or
`build_ui()`, a "Loading" text beside them if the data is not there yet. See
[What a Restart Does](persistence/panels.md#what-a-restart-does).

### `This was raised while a restore drew <Class> from build_ui() ...` { #raised-while-a-restore-drew }

A note on an error, printed with its traceback from Python 3.11, and on 3.10 a `WARNING` once per class. A
restore draws a panel from `build_ui()` before anything loads it, and this `build_ui()` read data only
`on_load()` fetches. See [What a Restart Does](persistence/panels.md#what-a-restart-does).

### `Error in <item> of view <Class>: ...` { #error-in-item-of-view }

`ERROR`, with the traceback. See ["Something went wrong"](#something-went-wrong). When the line goes on to say the
library had already acknowledged the click, the callback replied through `interaction.response` too late:
reply through [`respond()`](views/responding.md#replying-respond) instead.

## In Your Code { #in-your-code }

### `TypeError` or `ValueError` When a Class Is Defined { #when-a-class-is-defined }

A class attribute or argument holds a value the library refuses, such as a misspelled [`instance_policy`](../api/views.md#shared-class-attributes). The
message names the class, the attribute, and the fix. See [Wrong Input](../api/errors.md#wrong-input).

### `ValueError` at `send()` or `refresh()` { #valueerror-at-send }

The panel's component tree breaks one of Discord's rules, and the library refused it before anything was sent. The
message names the component and the fix. See [When a Tree Is Refused](components/layout-rules.md#when-a-tree-is-refused).

### `TypeError: <Class>.__init__ cannot take the keywords push() builds it with` { #init-cannot-take-the-keywords }

`push()`, `pop()`, and `replace()` build a screen with the library's own keywords (`interaction`, `user_id`,
`guild_id`, `session_id`, `state_store`) beside yours, and this screen's `__init__` names only its own. Give it `**kwargs` and
pass them to `super().__init__()`. Nothing has changed when it is raised. See
[Opening a Screen and Going Back](views/navigation.md#navigation-stack).

### `RuntimeError` From a Call { #runtimeerror-from-a-call }

A call was made where it cannot run, such as [`reload()`](../api/views.md#reload) from the view's own [`on_load()`](../api/views.md#on_load). The message names the call
and the fix. See [Calls From the Wrong Place](../api/errors.md#wrong-place).

### `RuntimeError: ... needs UndoMiddleware` { #needs-undomiddleware }

[`undo()`](../api/views.md#undo) or [`redo()`](../api/views.md#undo) ran with no [`UndoMiddleware`](../api/store.md#undomiddleware) installed. Install it in `setup_hook` with
`await setup_middleware(UndoMiddleware())`. See [Undo Middleware](state/undo.md#undo-middleware).

### `InstanceLimitError` { #instancelimiterror }

An instance limit refused a view that has no interaction or command to answer, such as one sent to a channel, or
an [`on_instance_limit()`](../api/views.md#on_instance_limit) override raised it. A view with either replies to the person instead, and [`send()`](../api/views.md#send) returns
`None`. See [`InstanceLimitError`](../api/errors.md#instancelimiterror).

### `PersistenceInitError` { #persistenceiniterror }

Persistence could not start, for example with `aiosqlite` missing (`pip install "pycascadeui[sqlite]"`). See
[Persistence Errors](../api/errors.md#persistence-errors).

### `discord.HTTPException` 400 { #discord-httpexception-400 }

Discord refused something no check catches first, and the error names the field. The rows of
[Discord Limits](../api/discord-limits.md) marked "Discord" are those limits.

## Related

- [DevTools](devtools.md): the commands that look further
- [Known Limitations](known-limitations.md): what the library cannot change
- [Reference: Errors](../api/errors.md): every exception the library raises
