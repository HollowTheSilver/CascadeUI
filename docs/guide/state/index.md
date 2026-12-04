# State

The store keeps the data your panels show, in one place. Code changes it by dispatching an action, a reducer
turns the action into the new state, and the views that listen redraw. These pages cover each step, and the four
places a value can be kept. [How CascadeUI Thinks](../../learn/how-it-thinks.md#data-flow) follows one click
through the whole path.

![Animation: Kael picks French on a /settings panel, which keeps fr in four places: the hub's lang attribute, the panel's session data, Kael's scoped entry, and a langs slot. Kael opens Profile, a new screen with no lang attribute, and Back builds a new hub, which has none either. Kael clicks Exit: the panel closes and its session ends. Kael runs /settings again, and the new hub draws French from scoped state. After a restart with nothing saved, all four are empty. With persistence saving them, Kael's scoped entry and the slot come back.](../../assets/guide/state/index/places.svg)

## Where Data Lives { #where-data-lives }

A value a panel shows can be kept in four places. They differ in who can read the value and in what ends it:

| Place | Written with | Reaches | After push and pop | After close and reopen | After a restart | Undo takes it back |
|---|---|---|---|---|---|---|
| An attribute on the view | `self.lang = "fr"` | that screen | gone | gone | gone | no |
| [Session data](session.md) | [`update_session()`](../../api/views.md#session-data) | the screens of one panel | kept | gone | gone | yes |
| [Scoped state](scoped.md) | [`dispatch_scoped()`](../../api/views.md#dispatch_scoped) | one person, one server, or the whole bot, in every panel | kept | kept | kept when saved | yes |
| An [application slot](subscribers-slots.md#application-slots) | [`dispatch()`](../../api/views.md#dispatch) and your reducer | every view | kept | kept | kept when saved | yes |

An attribute is gone after a push and pop because [`pop()`](../../api/views.md#pop) builds the screen again from the arguments it was
first built with. A panel opened again starts a new session. Saving needs
[persistence set up](../persistence/setup.md) and the place marked: see
[Saving Across a Restart](scoped.md#persistence) for scoped state and
[Slots That Survive a Restart](subscribers-slots.md#persistent-slots) for a slot. Undo needs
`enable_undo = True` on the view and the [`UndoMiddleware`](../../api/store.md#undomiddleware) installed (see [Undo and Redo](undo.md)).

A setting a person expects to find again, such as their language, is scoped state, which needs no reducer.
Data with a shape of your own, such as each player's wins kept by a reducer, goes in a slot. A choice one screen
hands to the screens after it is session data, and a value only one screen uses can stay on the view.

## Pages { #pages }

| Page | For |
|---|---|
| [Store, Actions, and Reducers](store.md) | The store, the actions that change it, and the reducers you write |
| [Subscribers and Slots](subscribers-slots.md) | Which views redraw after an action, and where reducers keep their data |
| [Scoped State](scoped.md) | Data kept for each person or server, with no reducer of your own |
| [Session Data](session.md) | Data the screens of one panel share |
| [Batching, Hooks, and Computed Values](batching.md) | Several actions heard as one, code run after an action, and values derived from the state |
| [Undo and Redo](undo.md) | Taking a view's changes back one step at a time |
| [Middleware](../middleware.md) | Code the store runs around every reducer |

## Related

- [How CascadeUI Thinks](../../learn/how-it-thinks.md): the path from a click to a redraw
- [Persistence](../persistence/index.md): saving state across a restart
- [State Store API](../../api/store.md): every method and helper the pages use
- [Built-in Actions](../../api/actions.md): the actions the library dispatches
