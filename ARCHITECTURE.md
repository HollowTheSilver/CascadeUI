<!-- The docs site shows this file in three parts, around its own copies of the two drawings below: --8<-- [start:head] -->
# Architecture

CascadeUI is a state-management and UI framework built on top of
discord.py. It replaces ad-hoc view logic (scattered attribute mutation,
manual message edits, hand-rolled navigation stacks) with a centralized
store, dispatched actions, and reducer-driven updates. The architecture
borrows from the Redux family (unidirectional data flow, pure reducers,
middleware pipeline) and adapts the pattern to Discord's component model.

This document describes the main choices behind the library and how its pieces fit together. It is written
for developers evaluating the library for their own bot and for contributors who want the architectural
"why" before reading the code. The [Code
Map](https://hollowthesilver.github.io/CascadeUI/contribute/code-map/) shows which module holds each
piece.

For day-to-day usage, start with
[Your First Panel](https://hollowthesilver.github.io/CascadeUI/learn/first-panel/)
and [How CascadeUI Thinks](https://hollowthesilver.github.io/CascadeUI/learn/how-it-thinks/).
Familiarity with discord.py's `View`, `LayoutView`, `Interaction`, and
`WebhookMessage` primitives is assumed.

---

## Unidirectional Data Flow

Every dispatched action, from a click's callback or from the library, follows the same path. The
middleware chain passes it to the reducer, each middleware in the order it was given to
`setup_middleware()`. The store keeps the reducer's new state and notifies its subscribers. A view
subscribes to the actions in its `subscribed_actions`, and one whose selector reports a change, or that
has no selector, calls `on_state_changed()`, which runs `redraw()`: `build_ui()` and then `refresh()` to
edit its message.
<!-- --8<-- [end:head] -->

![Animation: Kael's counter in server 22 and Kael's badge in server 33 both show 2. Kael clicks +1. The callback's dispatch_scoped() sends a SCOPED_UPDATE action to the store. LoggingMiddleware logs it and passes it on. The reducer works on a copy of the state, and the store keeps it, with user:100 now at 3. Both views list SCOPED_UPDATE and their selectors return 3, was 2, so each redraws: the counter's edit answers the click, and the badge edits its own message.](docs/assets/learn/how-it-thinks/flow.svg)

<!-- --8<-- [start:flow] -->
The library holds the parts of that path where concurrency bugs start.
Reducers run one at a time, and a reducer registered with
`@cascade_reducer` gets a copy of the state to change and return. A
dispatch made from inside a reducer raises instead of deadlocking.

A view renders one state change at a time and folds the notifications
that arrive meanwhile into one render of the newest state, so two clicks
landing together do not race two edits of one message. The rest is
convention: a callback changes state by dispatching (or through
`set_scoped()`) rather than by writing to `store.state`, and a reducer
does no I/O.

See [How CascadeUI Thinks](https://hollowthesilver.github.io/CascadeUI/learn/how-it-thinks/)
for the pipeline in full detail.

---

## The Five Pillars

Every view-layer feature belongs to exactly one of five domains, and each
answers one question about a panel's life:
<!-- --8<-- [end:flow] -->

![Diagram: one panel's life and the question each moment asks. Kael's /hub sends the panel: how many can be open, Pillar 2, instance_limit. Mira clicks Open and is refused: who can click, Pillar 1, owner_only. Kael clicks Open, and push() shows the Settings screen on the same message: where does it go next, Pillar 5, push() and pop(). The hub and the Settings screen share one session: which views share it, Pillar 4, shared_data. Three minutes pass with no click, and the panel closes: how long does it live, Pillar 3, timeout.](docs/assets/learn/pillars/life.svg)

<!-- --8<-- [start:rest] -->
| Pillar | Question answered | Surface |
|--------|-------------------|---------|
| **Access Control** | Who can interact? | `owner_only`, `allowed_users`, `required_permissions`, `on_unauthorized` |
| **Instance Constraints** | How many exist? What happens at the limit? | `instance_limit`, `instance_scope`, `instance_policy`, `replace_policy`, `protect_attached`, `participant_limit` |
| **View Lifecycle** | What happens on timeout, error, or exit? | `timeout`, `exit_policy`, `on_timeout`, `on_error`, `auto_defer`, `enable_undo` |
| **Session Membership** | Which views share data? | `session_id`, `shared_data`, `attach_child`, `session_continuity` |
| **Navigation** | What view came before? | `push`, `pop`, `replace`, `auto_back_button` |

The pillars are independently tunable. A view with `owner_only = True` can
still have `instance_limit = None`. A view with `instance_limit = 1` can
still allow multiple users through `allowed_users`. No attribute straddles
two pillars.

See [The Five Pillars](https://hollowthesilver.github.io/CascadeUI/guide/five-pillars/)
for the full attribute tables and orthogonality examples.

---

## The discord.py Boundary

CascadeUI wraps discord.py rather than replacing it. The library adds a
state layer, a lifecycle layer, and a pattern layer. Everything below the
component interface remains discord.py.

**Inherited from discord.py (unchanged):**

- Component classes (`Button`, `Select`, `Modal`, `TextInput`)
- `View` and `LayoutView` base classes
- `Interaction`, `WebhookMessage`, and the REST adapter
- Gateway events, intents, and command registration
- `Client` / `Bot` / `commands.Cog` infrastructure

The library changes none of these classes. On a bot it is given, it
changes that one object:

- Its `close()` and `connect()`, so the bot's views are released and
  persistence finishes its writes and closes before the program ends.
- Its view store, so a click on an id the panel has since redrawn is
  acknowledged instead of failing, and Discord's echo of an older edit
  does not reach a library view.
- Its listeners, gaining four that close a view when its message,
  channel, or thread is deleted.

**Added by CascadeUI:**

- `Modal` and the six input wrappers. Each input carries its own
  validators, and the modal collects them and has its own backstop that
  acknowledges a slow submission.
- The `is_done()`-aware responder helpers (`respond()`, `respond_safe()`,
  `open_modal()`)
- Centralized `StateStore` with pub/sub subscriptions and a middleware
  pipeline
- Per-view state integration (`session_id`, the navigation stack,
  `shared_data`, `enable_undo`)
- Class attributes that set access control, instance limits,
  lifecycle, and capacity
- `_send_pipeline`, the send with its three-tier rollback on failure
- Seven pre-built patterns, each in V1 and V2 where both exist: Menu,
  Form, Wizard, Tabs, Paginated, Leaderboard, and Roles (deprecated
  since 4.0.0)
- `PersistenceBackend` Protocol with capability flags and opt-in per-slot
  routing
- Component convenience wrappers (`StatefulButton`, `StatefulSelect`),
  V2 builders (`card`, `action_section`, `key_value`, `alert`), and
  decorators (`with_loading_state`, `with_confirmation`, `with_cooldown`)
- Auto-defer safety net, interaction serialization, and refresh
  throttling

Everything CascadeUI adds can be incrementally adopted. A bot can
install the library, apply `StatefulView` to a single panel, and leave
the rest of its codebase on raw discord.py.

---

## Decision Log

The main design choices, each with the alternatives considered and the reason for the decision.

### 1. Redux-inspired state flow over hand-rolled observers

**Decision:** Centralized store, pure reducers, middleware pipeline.

**Alternatives considered:** Per-view observer callbacks, event emitters,
or direct attribute mutation with explicit `refresh()` calls.

**Reason:** Observer patterns scale poorly once multiple views share state: they produce notification
storms and ordering ambiguity. A store serializes changes through a single path, so logging, persistence,
and undo are each a middleware on that path instead of code in every view. Pure reducers are simple to
unit test, and two callbacks can no longer race to change the same attribute.

### 2. Opt-in persistence per slot

**Decision:** Persistence is off by default. Slots participate by
declaring `persistent_slots = ("slot_name",)` on the view class or by
calling `access_slot(..., persistent=True)`.

**Alternatives considered:** Opt-out (persist everything by default), or
all-or-nothing (a middleware-wide flag).

**Reason:** Opt-out is the wrong polarity for a library. Ephemeral UI
state (a paginator's page, a form's answers before Submit) should never hit disk, and
making users remember to mark data non-persistent leaks state by
default. All-or-nothing middleware flags force a choice between fully
ephemeral and fully persisted, which is too coarse for real
applications that mix both.

**Storage:** A saved slot holding a dict is stored as a row per entry,
and a write takes only the entries that changed, so processes sharing a
database never write over each other's people. Merging into one row at
write time needs a transaction per write and leaves a custom backend
without one exposed. A version check on the row finds the conflict but
cannot resolve it. Two processes changing the same entry still race,
and the later write wins.

### 3. `PersistenceBackend` as Protocol with capability flags

**Decision:** Backends implement a Python `Protocol` and declare their
capabilities via a `Capability` flag enum (`KV`, `RELATIONAL`,
`TTL_INDEX`, `SCHEMA_META`, `RAW_SQL`, `OPEN_ROWS`).

**Alternatives considered:** An abstract base class forcing a SQL-shaped
interface, or hard-coded SQLite integration.

**Reason:** A Protocol does not force inheritance, which makes adapting
existing storage libraries (Redis, Postgres, DynamoDB) a matter of
implementing the methods. Capability flags prevent the middleware from
assuming SQL semantics on a KV-only backend, or vice versa.
`InMemoryBackend` ships as the reference implementation, and the shared
backend tests run against it beside SQLite and PostgreSQL. It implements
every Protocol method (its raw SQL methods raise `NotImplementedError`,
since it declares no `RAW_SQL`), so downstream backend authors have a
working contract to match.

### 4. V1 and V2 component systems are peers, not a migration

**Decision:** Every pattern ships V1 and V2 variants, except Leaderboard
and Roles, which are V2-only. V1 is not deprecated in favor of V2.

**Alternatives considered:** A V2-only library with a compatibility shim
for V1, or a V1-only one with a slow V2 port.

**Reason:** V1 (`View` + embeds) and V2 (`LayoutView` + Containers) are
both first-class Discord component models, not successive versions of
one system. V1 is denser for embed-heavy UIs (a table of figures in one
embed, dashboards with many fields). V2 is better for component-first
UIs (interactive cards, sectioned layouts, media galleries). Forcing
migration would make the library useful only for one shape of bot.

### 5. Single `_StatefulMixin` instead of duplicated V1 and V2 bases

**Decision:** All view-agnostic logic lives in `_StatefulMixin`, which is
composed from one mixin per concern (decision 17).
`StatefulView` and `StatefulLayoutView` are thin subclasses that supply
their version-specific `send()` signature and component layout overrides.

**Alternatives considered:** Separate `StatefulView` and
`StatefulLayoutView` hierarchies with independent copies of access
control, lifecycle, session logic, and navigation.

**Reason:** Duplication would guarantee drift between the two versions
as the library evolves, and it would push responsibility for feature
parity onto every future change. The mixin holds every policy
attribute, hook, and lifecycle seam, so a new feature is added once
and both versions inherit it.

### 6. Acting-view fast path for interaction refresh

**Decision:** The subscriber whose view owns the current interaction
edits the message through `interaction.response.edit_message`,
collapsing the acknowledgement and the UI edit into a single HTTP
request.

**Alternatives considered:** Always defer and then edit through the
channel endpoint (two HTTP calls), or always edit through the webhook
endpoint.

**Reason:** The two-call path adds a round-trip to every click, which
consumes rate-limit budget and widens the window where a second click
lands mid-edit. The fast path removes the extra call for the common case
(one click, one refresh, one edit). Every other render edits the message
itself: another view's, one made after the click was already answered,
and one whose fast-path request failed. That edit goes through the channel
endpoint, or, for a panel reached only through an interaction token (an
ephemeral one, or a public one the send could not read back through its
channel), through the newest interaction that updated it.

The click being handled edits a channel message through its own token once
it was answered with an update: Discord holds each channel edit of an old
message back for seconds after the first few, and does not count a
token's. The edit goes through the channel instead while another edit of
the view is on its way there, which would otherwise land last, and when
Discord refuses the token. A render made beside it waits, as it does for a
click's answer.

Three failures are handled apart. A 429 arms the view's backoff and sends
nothing. A refused body (50035) raises, since the channel edit would
carry the same body. A request that stalls is not repeated at once, since
a second attempt would spend the click's three seconds, and the render is
sent again once the click is acknowledged.

The fast path is scoped with a `contextvars` variable set around the
interaction's callback, so only the acting subscriber takes it.

### 7. Scoped state as an organization pattern, not a persistence tier

**Decision:** Scoped data (`get_scoped`, `set_scoped`,
`dispatch_scoped`) lives under `state["application"]["scoped"]`.
Scoping is a key-routing convention, not a separate persistence
namespace.

**Alternatives considered:** Dedicated `scoped` top-level namespace
with its own persistence configuration.

**Reason:** A separate namespace would force a choice between "scoped"
and "application" when the distinction is about routing (per-user vs
per-guild vs global), not about durability. Keeping scoped under
application means the persistence opt-in (`persistent_slots =
("scoped",)` or a named scoped slot) uses the same mechanism as any
other slot.

### 8. Three-tier rollback in `_send_pipeline`

**Decision:** `send()` cleans up progressively more state as each
success stage is passed (instance-limit check, participant
registration, Discord HTTP). A failure at stage N reverses stages 1
through N-1.

**Alternatives considered:** Best-effort cleanup with logging, or no
rollback (user code handles partial failures).

**Reason:** Library code that registers state before talking to Discord
must reverse those registrations if Discord rejects the send. Leaving
half-registered views in the state store corrupts downstream reads.
The three-tier model mirrors the acquisition order so every
partial-failure path has an exact counterpart. The test suite exercises
each tier against a mock Discord client.

### 9. Armed ephemeral freeze before the 15-minute cliff

**Decision:** An ephemeral view with its refresh handoff on replaces its
panel with a Continue Session button `continue_warning_seconds` (90 seconds) before
the 15-minute token of the newest interaction that updated it runs out,
and ignores state-driven rebuilds from then on. A click on the button runs
`on_load()` and redraws the same view in place through that click's own
interaction, which becomes the panel's token. The handoff is on when `auto_continue_button` is
True, or when it is left at None and the view's `timeout` is None or
longer than 900 seconds.

**Alternatives considered:** Let the view expire silently at 15 minutes, or
reuse the webhook token (Discord does not allow it).

**Reason:** Discord's webhook tokens expire 15 minutes after the
originating interaction. A long-running ephemeral view (a settings
panel, a multi-step wizard) hits that limit with no fallback. Freezing
the UI 13.5 minutes in keeps the Continue Session button on screen, so the user can go
on without losing state. Without the freeze, a state notification
in the last 90 seconds would rebuild the component tree and discard the
button before the user reached it.

### 10. Class-attribute validation at `__init_subclass__`

**Decision:** Policy enums, numeric ranges, and boolean attributes are
validated when the subclass is defined, not when the view runs.

**Alternatives considered:** Validation at `__init__`, or none (trust
user code).

**Reason:** A typo in `instance_policy = "rejct"` should fail at module
import, not forty clicks into a game when a user triggers the limit.
Validating at subclass-definition time produces clear errors at the
right call site with zero runtime cost.

### 11. Navigation as one transaction on the message

**Decision:** A `push()` or `pop()` hands the message from one view to the
next, or leaves it where it was. Only the navigation edits the message
while it runs. The source stays subscribed, holding its renders, and is
torn down only once the destination's edit lands. A failed edit discards
the destination and leaves the source as live as it was.

**Alternatives considered:** Tear the source down before the edit, or
unsubscribe the source for the duration and re-subscribe it on failure.

**Reason:** Tearing the source down first meant a failed edit (a missed acknowledgement, an expired token,
a transient 5xx) left the message showing a view whose callbacks were already gone, so every later click
was silently dropped. Unsubscribing it for the duration needed a stand-in to catch the state changes that
arrived meanwhile, and the stand-in raced the commit. Keeping the source subscribed and settling the
outcome in one synchronous step makes navigation all-or-nothing. `replace()` is a one-way transition: it
closes its source through `exit()`, so `exit_policy`, attached views, and a persistent registration are
handled as in any other close.

### 12. Duplicate custom_id detection over auto-uniqueness

**Decision:** Two components in one view that share a `custom_id` are
refused at the view's send, refresh, or navigation edit, and two inputs
in one modal that share a label are refused when the modal is built. The
library never rewrites an id the caller chose.

**Alternatives considered:** Make ids unique by appending a per-instance
suffix, or leave it to Discord's HTTP 400 at send.

**Reason:** Persistent view reattachment matches the exact `custom_id` Discord stored on the original
message, so a new suffix at each restart would leave the button with nothing to match. Refusing reports
the collision at the send that would carry it, rather than as Discord's 400 (or, for modal inputs, a
silent value overwrite).

The ids the library generates name what a button does (its callback and
label) rather than where it sits, and skip any id already on the tree. A
modal input's generated id comes from its label, and one whose id
another label already took gets a short code of its own label added. So
only caller-supplied ids reach the refusal, where a collision is always
a mistake. Naming by behavior also means a click sent from an older
render runs the action its user saw, not whatever now occupies that
position.

### 13. Pre-flight placement validation over Discord's HTTP 400

**Decision:** V2 component trees are checked against Discord's placement
and size rules before they ship, at three seams: the initial send, every
refresh, and each navigation edit. V1 trees get the checks that apply to
them at the same seams: repeated ids and option values, select bounds, a
button with neither a label nor an emoji, and text lengths.

**Alternatives considered:** Let Discord reject the payload and surface
the 400, or validate once at send.

**Reason:** A 400 names the request, not the node, so a caller reads
"Invalid Form Body" and reverse-engineers which of forty components was
illegal. The validator names the offending node, its path, and the fix.
All three seams matter because a tree that was legal at send can be made
illegal by a rebuild, and checking only the first render would catch the
mistakes that are easiest to catch anyway.

### 14. `setup_middleware` as the single install seam

**Decision:** Middleware installs through one awaited call,
`setup_middleware()`, which runs each middleware's `initialize(store)` in
order. The bot's `setup_hook` makes that call. Nothing stops a cog from
making it too, but none should.

**Alternatives considered:** Per-middleware install functions, a
constructor-time registry, or letting each cog install what it needs.

**Reason:** Order matters, and initialization is asynchronous:
backends connect, migrations apply, and rehydration blocks before the
first view renders. One awaited seam makes both facts visible at a single
call site the bot author owns. The call belongs to the bot rather than to
a cog, since a cog that changed the store's middleware chain would change
behavior for every other cog in the process without their authors
knowing. A restarted bot's `setup_hook` makes the call again, and each
middleware takes the place of the one of its kind already installed, so
the chain comes out as a fresh process builds it.

### 15. Two throttles, split by the question they answer

**Decision:** `refresh_cooldown_ms` paces the re-renders the library
starts and exempts edits made in answer to a click. `with_cooldown` guards
one control, per clicker by default (`scope="user"`, with `"guild"`,
`"user_guild"`, and `"global"` for wider ones).

**Alternatives considered:** A single view-wide throttle governing every
edit, or one policy attribute selecting between the two behaviors.

**Reason:** One throttle cannot answer both questions. Pacing a background
re-render is a per-view concern, and stopping button-mashing a per-user
one. A view-wide throttle asked to do the second slows every viewer of a
shared panel for one person's clicking, and taxes the interaction it was
never meant to govern. Splitting them lets each tool do the job its name
claims, and is what makes the interaction exemption safe: without a
working per-control guard, exempting clicks would leave no spam control at
all.

### 16. `get_nav_state()` for what reconstruction cannot replay

**Decision:** `pop()` rebuilds a view from its constructor kwargs and
re-runs `on_load()`. Anything else that should survive is named by the
view through `get_nav_state()` / `restore_nav_state()`.

**Alternatives considered:** Hold the parent instance and restore it, or
change the captured `_init_kwargs` so a selection replays as a kwarg.

**Reason:** Holding the instance keeps its subscriptions, tasks, and
message references alive behind a screen nobody is looking at, which is
the leak the navigation stack exists to avoid. Changing captured kwargs
works until a value is not JSON-serializable, at which point the registry
row is declined and a persistent view silently fails to reattach.
`restore_nav_state()` runs before `on_load()`, so a preload reads the
restored selection rather than fetching twice to correct itself.

### 17. One module per concern behind `_StatefulMixin`

**Decision:** `_StatefulMixin` inherits one mixin per concern, each in its
own private module under `cascadeui/views/`. Pillars 1 and 2 share
`_access.py`, pillars 4 and 5 have a module each, and the view lifecycle
(pillar 3) is split by phase. The [Code Map](https://hollowthesilver.github.io/CascadeUI/contribute/code-map/#the-view-mixins)
lists each module, what it owns, and the order Python looks names up in.

**Alternatives considered:** Keep one module, or split by V1 and V2.

**Reason:** One module had grown to about 8,000 lines and 245 methods, and
its section headers no longer said what sat under them, so reviewing one
part meant reading the others around it. A module per concern lets a change
to sending or closing be read as one file. Splitting by component version
was ruled out by decision 5.

Every name `base.py` defined before the split can still be imported from it,
though, like every module behind the package root, it is internal (see the
[Stability Policy](https://hollowthesilver.github.io/CascadeUI/stability/)).
Each module logs under its own name (`cascadeui.views._refresh`, and so on),
so a level set on `cascadeui.views` covers them all.

### 18. One record of what the message shows

**Decision:** Each view keeps one record of what its message shows
(`views/_screen.py`): the digest of the tree its last landed edit sent,
or, when the view cannot know, why. An edit that stalled is unconfirmed,
one whose connection failed is missed, and a screen known to be behind
(a click from an older render, a rolled-back navigation) is stale. Every
send, edit, freeze, and navigation records how it ended through one
method, nothing changes the record except through its own methods, and
`refresh()` skips an edit only when the record shows the tree it is
about to send.

**Alternatives considered:** A flag per question (the last digest, whether
the view has rendered, the restore's baseline), or no skip at all.

**Reason:** Separate flags drifted apart. A path that wrote one and not
another left the view skipping an edit its message needed: a view given
another message, a re-send whose old edit landed late, a freeze that
failed. One record with one writer gives "what does the message show"
a single answer. Skipping is worth keeping: an unchanged redraw costs no
request and no rate-limit budget.

Two edits in flight can reach Discord in either order. Each edit carries
its place in the order the view sent its trees, so an older edit answered
after a newer one marks the record stale, and the view sends its current
render once. An older edit that never reached Discord changes nothing.

### 19. Background redraws start a few at a time, per channel

**Decision:** A state change redraws the view that dispatched it at once,
and every other view it reaches through one scheduler per store
(`state/_scheduler.py`). A view waits there for room: at most two redraws
run for the messages of one channel and thirty-two in all, the channels
taking turns. A view asked again while it waits shares the redraw it is
waiting for, which reads the newest state when it runs and keeps the place
in the render order of the request it stands for.

A close starts its own
view's waiting redraw at once. When Discord's edge blocks the bot (a 429
discord.py does not retry), no waiting redraw starts until the block ends.

**Alternatives considered:** A task per redraw, started at once (the
behavior before). One pool for the whole bot, with no per-channel limit.
Bounding the builds alone, leaving the edits to queue in discord.py.

**Reason:** Discord paces a channel's edits, and the bot's at about fifty a second. A task per redraw
built every panel in one turn of the event loop and queued every edit behind the rate limit: 5,000 panels
stalled the bot for most of a second and lost 40% of their edits to the edit timeout. One pool let a busy
channel hold every place while panels in quiet channels waited minutes behind it. Bounding only the builds
still queued the edits past their timeout.

Two per channel keeps a busy channel at its own pace
and the rest at theirs, and thirty-two in all keeps up with Discord's
pace with up to about 600 ms per request. The cost falls on a slow
`on_state_changed()`, which holds its channel's turn while it waits.

### 20. A reducer's copy is made slot by slot

**Decision:** A `@cascade_reducer` function gets a stand-in for `state`
and one for `state["application"]` (`state/_working_copy.py`). Each slot,
and each branch beside `application`, is copied whole when the function
first reads it. `access_slot(state, name, key)` and `read_slot()` copy the
entry they name. What was never read stays the same object, which saving
and undo take as unchanged.

**Alternatives considered:** Copying the whole state (the behavior
before). Opening every dict and entry one at a time. Asking reducers to
return a new state without changing the old one.

**Reason:** A full copy grew with the bot, not with the action: 150 ms at
30,000 users to change one number, with every click waiting. Opening each
entry on its own is as fast by any route, but hands a reducer a stand-in
for the bot's own data: `type(entry) is dict` turned false, and
`dict.get(slot, key)` reached the live state. Returning a new state breaks
every reducer written to change its copy.

The cost falls on a reducer that reads a very large slot by hand, which
still copies it whole. An object kept in two slots comes apart when an
action changes it in one.

---

## When CascadeUI Fits

CascadeUI is for bots where stateful, interactive UI is a main part of the product. It is worth its
complexity when:

- Multiple views share state and react to each other (a settings hub and
  its screens, a game's public board and its private fleet panels).
- Persistence is required (ticket desks and dashboards that survive
  restarts).
- Patterns repeat across views (forms with validation, paginated lists).
- Interaction timing and rate-limit behavior matter (rapid clicking,
  long-running ephemeral panels).

## When CascadeUI Is Overkill

- **Single-view bots with no shared state.** A command that sends an
  embed and exits does not need a state store. Raw discord.py is the
  right choice.
- **Purely message-based bots.** CascadeUI is about components and
  views. Bots that send only text or embeds without interactive
  elements will not use most of the library.
- **Multi-tenant plugin isolation.** Reducers are not sandboxed, and
  middleware has full state access. Applications that need per-plugin
  isolation build that layer above CascadeUI.

---

## Composition Model

The library is built in layers. Each row names what a layer holds and
what it uses. Views and the store meet where a view subscribes to the
store and dispatches into it.

| Layer | Holds | Uses |
|-------|-------|------|
| Patterns | Menu, Form, Wizard, Tabs, Paginated, Leaderboard, Roles (deprecated) | The view classes |
| Components | `StatefulButton`, `StatefulSelect`, the V2 builders, the wrappers | discord.py's items, and the store for a stateful component's dispatch |
| View classes | `StatefulView`, `StatefulLayoutView`, and their persistent forms, each supplying its version's `send()` and layout | `_StatefulMixin`, with discord.py's `View` or `LayoutView` |
| `_StatefulMixin` | Everything a view does in either version: access, instance limits, sending, rendering, closing, sessions, navigation | The store |
| `StateStore` | State, reducers, subscriptions, batching, `@computed`, the active-view registry | Its middleware chain |
| Middleware | Logging, undo, persistence, and your own | A backend, for `PersistenceMiddleware` |
| `PersistenceBackend` | `InMemoryBackend`, `SQLiteBackend`, `PostgresBackend`, or your own | Its database driver, or nothing for `InMemoryBackend` |

Each layer is replaceable:

- Patterns can be subclassed or replaced with custom implementations.
- `StatefulView` and `StatefulLayoutView` can be extended with new
  mixins or bypassed entirely, and raw discord.py views work beside
  CascadeUI views in the same bot.
- `StateStore` is a singleton, but tests build fresh instances, and the
  module-level `@computed` registry re-seeds each new store.
- `PersistenceBackend` accepts any Protocol-conforming implementation.
  Swapping SQLite for Postgres, or for a backend the library does not
  ship, requires no changes above the backend layer.

---

## Further Reading

- **[How CascadeUI Thinks](https://hollowthesilver.github.io/CascadeUI/learn/how-it-thinks/)**:
  data flow, the state tree, sessions and navigation
- **[How Discord Interactions Work](https://hollowthesilver.github.io/CascadeUI/guide/views/interactions/)**:
  the interaction lifecycle
- **[The Five Pillars](https://hollowthesilver.github.io/CascadeUI/guide/five-pillars/)**:
  attribute tables, orthogonality examples
- **[Patterns](https://hollowthesilver.github.io/CascadeUI/guide/patterns/)**: Menu, Form,
  Wizard, Tabs, Paginated, Leaderboard, Roles
- **[State](https://hollowthesilver.github.io/CascadeUI/guide/state/)**: reducers,
  subscribers, scoped state, `@computed`
- **[Persistence](https://hollowthesilver.github.io/CascadeUI/guide/persistence/)**: backend
  Protocol, opt-in slots, schema migrators
- **[Performance](https://hollowthesilver.github.io/CascadeUI/guide/performance/)**:
  profiling, selectors that cut renders, timing settings
- **[Code Map](https://hollowthesilver.github.io/CascadeUI/contribute/code-map/)**: which
  module owns each concern, the path a click takes, the tests
- **[Changelog](https://hollowthesilver.github.io/CascadeUI/changelog/)**: per-release
  diffs
- **[Contributing](https://hollowthesilver.github.io/CascadeUI/contribute/)**: design
  philosophy, API grammar, what to discuss before a pull request
<!-- --8<-- [end:rest] -->
