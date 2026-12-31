# The Five Pillars

Every setting on a view answers one of five questions: who can click it, how many can be open, how long it lives,
which views share it, and where it goes next. This page lists each setting under its question, with its default
and a link to the page that covers it. The settings that tie a view to the store follow the five, in a table of
their own.

![Diagram: one panel's life and the question each moment asks. Kael's /hub sends the panel: how many can be open, Pillar 2, instance_limit. Mira clicks Open and is refused: who can click, Pillar 1, owner_only. Kael clicks Open, and push() shows the Settings screen on the same message: where does it go next, Pillar 5, push() and pop(). The hub and the Settings screen share one session: which views share it, Pillar 4, shared_data. Three minutes pass with no click, and the panel closes: how long does it live, Pillar 3, timeout.](../assets/learn/pillars/life.svg)

## Why Pillars? { #why-pillars }

Each setting answers one question, so its name says which: [`owner_only`](../api/views.md#shared-class-attributes) decides who can click,
[`instance_limit`](../api/views.md#shared-class-attributes) how many panels can be open, [`exit_policy`](../api/views.md#shared-class-attributes) what closing does. Changing one leaves the answers to
the other four as they were. The settings go in the class body, apart from [`allowed_users`](../api/views.md#shared-class-attributes), which a view sets on
itself. To change one for a single view, call [`set_class_attribute()`](views/class-settings.md#changing-a-setting-for-one-view).

<a id="quick-reference"></a>
<a id="policy-surface"></a>
<a id="behavior-policies"></a>

## Pillar 1: Access Control { #pillar-1-access-control }

**Who can click?** Asked on every click, before the callback runs.

| Setting | Default | What it does |
|---|---|---|
| [`owner_only`](views/access.md#who-may-click) | `True` | Only the person who sent the view may click |
| [`allowed_users`](views/access.md#listing-who-may-click) | `None` | The people who may click, set on the view in `__init__`. While it is set, `owner_only` is not read |
| [`required_permissions`](views/access.md#requiring-permissions) | `None` | Discord permissions a click must also hold, such as `discord.Permissions(manage_messages=True)` |
| [`unauthorized_message`](views/access.md#changing-the-refusal) | `"You cannot interact with this."` | What a refused person is told, in a reply only they see |
| [`missing_permissions_message`](views/access.md#requiring-permissions) | `"You need {permissions} to use this."` | What someone admitted but lacking `required_permissions` is told; `{permissions}` names what they lack |

| Hook | What it does |
|---|---|
| [`on_unauthorized(interaction)`](views/access.md#changing-the-refusal) | Answers a refused click your own way |
| [`on_missing_permissions(interaction, missing)`](../api/views.md#on_missing_permissions) | Answers someone who lacks `required_permissions` your own way |
| [`interaction_check(interaction)`](views/access.md#your-own-rule) | Adds a rule of your own. Call `super()` to keep the built-in checks, and ask [`is_way_out()`](../api/views.md#is_way_out) before refusing, so a person can leave their own screen |

## Pillar 2: Instance Constraints { #pillar-2-instance-constraints }

**How many can be open?** Asked when a view is sent. A screen reached by [`push()`](../api/views.md#push) counts as the panel it started
from.

<a id="creation-cardinality"></a>
<a id="replacement-behavior"></a>
<a id="participant-capacity"></a>
<a id="protect_attached-semantics"></a>

| Setting | Default | What it does |
|---|---|---|
| [`instance_limit`](views/instances.md#limiting-open-panels) | `None` | The most panels of the class one count holds. `None` sets no limit |
| [`instance_scope`](views/instances.md#instance-scope) | `"user_guild"` | Whose count a panel joins: `"user_guild"`, `"user"`, `"guild"`, or `"global"` |
| [`instance_policy`](views/instances.md#limiting-open-panels) | `"replace"` | At the limit, `"replace"` closes the oldest panel to make room and `"reject"` refuses the new one |
| [`replace_policy`](views/instances.md#instance-policy) | `"delete"` | What a replaced panel's message becomes: `"delete"` deletes it, `"disable"` leaves it closed |
| [`protect_attached`](views/instances.md#attachment-protection-protect_attached) | `True` | Replace leaves alone a panel that holds someone else, and refuses the new send instead |
| [`replaced_message`](views/instances.md#attachment-protection-protect_attached) | `None` | A notice posted in the old panel's channel before replace closes it |
| [`instance_limit_message`](views/instances.md#handling-rejection-on_instance_limit) | `None` | The words of the refusal. `None` keeps the library's |
| [`participant_limit`](views/access.md#capping-the-number-of-players) | `None` | The most people the view holds, its owner included |
| [`participant_limit_message`](views/access.md#capping-the-number-of-players) | `"This session is full."` | What a person joining past the limit is told |
| [`auto_register_participants`](views/access.md#a-fixed-roster) | `False` | Registers the people in `allowed_users` as participants when the view is sent |

| Hook or method | What it does |
|---|---|
| [`on_instance_limit(error)`](views/instances.md#handling-rejection-on_instance_limit) | Answers a refused send your own way |
| [`on_replaced()`](views/instances.md#attachment-protection-protect_attached) | Runs on the old view before replace closes it |
| [`on_participant_limit(user_id, interaction=None)`](views/access.md#capping-the-number-of-players) | Answers a join past `participant_limit` |
| [`check_instance_available(*, user_id=None, guild_id=None, session_origin=None, state_store=None)`](views/instances.md#pre-checking-availability-command-level-guard) | A classmethod that says whether a new panel would fit, before you build it |

## Pillar 3: View Lifecycle { #pillar-3-view-lifecycle }

**How long does it live, and how does it answer?** Everything from the send to the close: loading, answering
clicks, timing out, closing.

<a id="lifecycle-and-interaction"></a>

### Loading, Timeout, and Closing { #timeout-and-exit }

| Setting | Default | What it does |
|---|---|---|
| [`timeout`](views/lifecycle.md#timeout) | `180` | Seconds after its last click or edit before the view closes. `None` never times out |
| [`exit_policy`](views/lifecycle.md#closing-a-view) | `"disable"` | What [`exit()`](../api/views.md#exit) does to the message: `"disable"` freezes the panel, `"delete"` deletes it |
| [`timeout_policy`](views/lifecycle.md#when-the-timeout-ends) | `"disable"` | What a timeout does to the message: `"disable"` freezes the panel, `"delete"` deletes it |
| [`session_ended_message`](components/modals.md#when-the-view-closes-first) | `"This session has ended."` | The reply when a modal, a `with_confirmation` Yes, or a Continue arrives after the view closed. With the default, a modal whose callback ran says "This panel had already closed when you sent your answer." `None` sends nothing |

| Hook or method | What it does |
|---|---|
| [`on_load()`](views/building.md#loading-data) | Loads what the view shows, before its send, each push or pop to it, each [`reload()`](../api/views.md#reload), and each ephemeral Continue |
| [`on_pre_send(interaction)`](views/building.md#when-nothing-is-sent) | Runs as [`send()`](../api/views.md#send) starts. Returning `False` sends nothing |
| [`on_timeout()`](views/lifecycle.md#when-the-timeout-ends) | Runs when the timeout ends. By default it freezes the panel and closes the view |
| [`exit(delete_message=None)`](views/lifecycle.md#closing-a-view) | Closes the view. The argument wins over `exit_policy` |
| [`on_closed(reason)`](views/lifecycle.md#on-closed) | Runs once after the view closes, however it closed. For cleanup |
| [`on_message_delete()`](views/lifecycle.md#message-deletion) | Runs when the view's message is deleted. By default it closes the view |
| [`on_message_gone()`](views/lifecycle.md#message-deletion) | Runs when an edit finds the message gone, before the view closes |
| [`on_session_ended(interaction)`](components/modals.md#when-the-view-closes-first) | Answers a modal, or a `with_confirmation` Yes, that arrives after the view closed |

### Errors { #error-handling }

| Setting | Default | What it does |
|---|---|---|
| [`error_message`](views/lifecycle.md#when-a-callback-raises) | `"That didn't work because of an error in the bot."` | The text of the reply a person gets when a callback raises |

| Hook | What it does |
|---|---|
| [`on_error(interaction, error, item)`](views/lifecycle.md#when-a-callback-raises) | Runs when a callback or a check raises, here or in a modal the view opened. By default it logs the error and replies |

### Answering and Drawing { #interaction-machinery }

| Setting | Default | What it does |
|---|---|---|
| [`ephemeral_replies`](views/responding.md#replying-respond) | `False` | Makes `respond()` private when a call does not say |
| [`auto_defer`](views/responding.md#changing-the-defaults) | `True` | Acknowledges a click the callback left unanswered |
| [`auto_defer_delay`](views/responding.md#changing-the-defaults) | `2.5` | Seconds after a click before it is acknowledged, under `3.0` |
| [`serialize_interactions`](views/responding.md#changing-the-defaults) | `True` | Runs clicks on one view one at a time |
| [`ack_first`](views/responding.md#changing-the-defaults) | `False` | Acknowledges every click before the access check and the callback |
| [`allowed_mentions`](views/building.md#mention-rules) | `None` | Mention rules for the send and every edit. `None` uses the bot's own |
| [`refresh_cooldown_ms`](performance.md#timing-and-concurrency-knobs) | `None` | The shortest gap between redraws no click asked for. Those inside it become one |
| [`edit_timeout`](performance.md#timing-and-concurrency-knobs) | `60.0` | Seconds an edit may stall before it is cancelled. `None` leaves aiohttp's own five minutes |
| [`validate_placement`](components/layout-rules.md#turning-the-check-off) | `True` | Checks a tree against Discord's layout rules before it is sent ([`StatefulLayoutView`](../api/views.md#statefullayoutview) only) |

### Ephemeral Panels { #ephemeral-management }

| Setting | Default | What it does |
|---|---|---|
| [`auto_continue_button`](views/ephemeral.md#turning-it-on-or-off) | `None` | Shows a Continue button on an ephemeral panel left unused for 13.5 minutes. `None` decides from `timeout` |
| [`continue_warning_seconds`](views/ephemeral.md#changing-the-button) | `90` | How many seconds before the limit the button appears, or a view without it times out |
| [`continue_button_label`](views/ephemeral.md#changing-the-button) | `"Continue Session"` | The button's label |
| [`continue_button_emoji`](views/ephemeral.md#changing-the-button) | `"🔄"` | The button's emoji |
| [`continue_button_style`](views/ephemeral.md#changing-the-button) | `ButtonStyle.primary` | The button's style |
| [`continue_failure_message`](views/ephemeral.md#changing-the-button) | `"Could not continue this session. Try again, or reopen it from the original command."` | The reply when the panel does not come back at a Continue |

| Hook | What it does |
|---|---|
| [`build_continue_button()`](views/ephemeral.md#changing-the-button) | Builds the Continue button |
| [`on_continue_failure(interaction, error=None)`](views/ephemeral.md#handling-refresh-failures-on_reopen_failure) | Answers a Continue that did not bring the panel back |

### Undo { #undoredo }

| Setting | Default | What it does |
|---|---|---|
| [`enable_undo`](state/undo.md#undoredo) | `False` | Records each change the view makes, for [`undo()`](../api/views.md#undo) and [`redo()`](../api/views.md#undo) |
| [`undo_limit`](state/undo.md#undo-redo-limit) | `20` | How many steps the view keeps. `None` keeps every step |

| Method | What it does |
|---|---|
| [`undo()`, `redo()`](state/undo.md#undoredo) | Take back the view's last step, or put it back |

## Pillar 4: Session Membership { #pillar-4-session-membership }

**Which views share it?** A view and every screen pushed from it share one session and its data. A view attached
to another closes with it.

<a id="session-vs-attachment"></a>
<a id="session-continuity"></a>

| Setting | Default | What it does |
|---|---|---|
| [`session_continuity`](state/session.md#session-continuity) | `False` | `True` gives one person's opens of the class one session while any of them is open |

| Property or method | What it does |
|---|---|
| [`session_id`](state/session.md#which-views-share-a-session) | The session the view belongs to |
| [`shared_data`](state/session.md#reading-and-writing) | The session's data, read by every screen in it |
| [`update_session(**data)`](state/session.md#reading-and-writing) | Writes to `shared_data` |
| [`parent=`, `parent`](views/lifecycle.md#child-views) | Attaches the view to a parent when it is sent. The parent's close closes it |
| [`attach_child(child_view)`](views/lifecycle.md#child-views) | Attaches a view after its send |
| [`exit_children(*, delete_message=True)`](views/lifecycle.md#child-views) | Closes the attached views and keeps this one open |
| [`register_participant(user_id, *, interaction=None)`](views/access.md#participants) | Adds a player, and returns `False` when the view refuses them |
| [`unregister_participant(user_id)`](views/access.md#participants) | Removes a player |
| [`participants`](views/access.md#participants) | The registered players, a `frozenset` of ids |

## Pillar 5: Navigation { #pillar-5-navigation }

**Where does it go next?** `push()` adds a screen to the panel's stack, [`pop()`](../api/views.md#pop) rebuilds the previous one, and
[`replace()`](../api/views.md#replace) swaps the panel for a new message, with no way back.

<a id="view-local-nav-stack"></a>
<a id="navigation-vs-attachment"></a>

| Setting | Default | What it does |
|---|---|---|
| [`auto_back_button`](views/navigation.md#auto-back-button) | `False` | Adds a Back button whenever there is somewhere to go back to |
| [`nav_rebuild`](views/navigation.md#the-rebuild-callback) | `None` | The edit keywords a screen supplies for itself when a push or pop brings it in |

| Property or method | What it does |
|---|---|
| [`push(view_or_class, interaction=None, *, rebuild=None, **kwargs)`](views/navigation.md#navigation-stack) | Shows another screen on the same message |
| [`pop(interaction=None, *, rebuild=None, result=...)`](views/navigation.md#navigation-stack) | Rebuilds the previous screen, handing `result` to its `on_return()` |
| [`replace(view_or_class, interaction=None, **kwargs)`](views/navigation.md#push-vs-replace) | Closes this view and sends a new one, with no way back |
| [`nav_depth`](views/navigation.md#navigation-stack) | How many screens sit below this one, `0` on a view that was sent |
| [`current_view`](views/navigation.md#one-view-owns-the-message) | The view now on the panel: this one, or the screen it handed the panel to |
| [`get_nav_state()`, `restore_nav_state(state)`](views/navigation.md#what-a-pop-restores-and-what-it-does-not) | What a screen names to come back on `pop()` |
| [`on_return(result)`](views/navigation.md#handing-a-result-back) | Runs on the view a `pop(result=...)` rebuilt, with what it passed |
| [`make_back_button()`, `make_nav_row()`](views/navigation.md#auto-back-button) | A Back button, or a row of Back and Exit (`make_nav_row()` on `StatefulLayoutView` only) |

## State { #state }

<a id="the-state-tree"></a>

These tie a view to the store. They belong to no pillar: the pillars are about views, and these are about data.
The store's state tree is drawn on [How CascadeUI Thinks](../learn/how-it-thinks.md#the-state-tree).

| Setting | Default | What it does |
|---|---|---|
| [`state_scope`](state/scoped.md#setup) | `None` | Whose entry [`self.scoped_state`](../api/views.md#shared-properties) reads and [`dispatch_scoped()`](../api/views.md#dispatch_scoped) writes: `"user"`, `"guild"`, `"user_guild"`, or `"global"` |
| [`scoped_slot`](state/scoped.md#named-scoped-slots) | `None` | Keeps the view's scoped entries in a slot of their own. `None` uses `"scoped"` |
| [`subscribed_actions`](state/subscribers-slots.md#subscribers) | `frozenset()` | The action types the view subscribes to. `None` subscribes to every action |
| [`persistent_slots`](state/subscribers-slots.md#persistent-slots) | `()` | The slots saved across a restart, with persistence set up |

| Hook | What it does |
|---|---|
| [`state_selector(state)`](state/subscribers-slots.md#selectors) | The part of the state the view redraws for |
| [`on_state_changed(state)`](views/building.md#redrawing-when-state-changes) | Runs for an action the view subscribes to and its selector lets through. By default [`redraw()`](../api/views.md#redraw): [`build_ui()`](../api/views.md#build_ui), then [`refresh()`](../api/views.md#refresh) |
| [`seed_initial_state(state)`](state/subscribers-slots.md#application-slots) | Writes the view's starting state, once, during its send |

## Combining Pillars { #pillar-orthogonality }

Since each setting answers one question, a panel is described by the few it relies on:

| Panel | Questions | Settings |
|---|---|---|
| A private panel, one per person | 1, 2 | `owner_only = True`, `instance_limit = 1` |
| A board for two players | 1, 2 | `allowed_users = {p1, p2}`, `participant_limit = 2`, `auto_register_participants = True` |
| A settings menu with screens of its own | 2, 5 | `instance_limit = 1`, `push()` and `pop()` |
| A confirmation that cleans up after itself | 1, 3 | `owner_only = True`, `timeout = 60`, `exit_policy = "delete"`, `timeout_policy = "delete"` |
| One status board for the whole bot | 2, 3 | `instance_limit = 1`, `instance_scope = "global"`, `timeout = None` |

## Next { #whats-next }

[Views](views/index.md) and [State](state/index.md) cover these settings page by page, and
[Patterns](patterns/index.md) shows them at work in finished panels.
