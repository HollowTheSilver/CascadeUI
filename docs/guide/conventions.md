# Conventions

A few rules hold across the library, so a behavior learned in one place works the same way in the next.

## The Three-Tier Precedence Model { #the-three-tier-precedence-model }

Where you can choose a behavior in more than one place, the later place wins:

1. **The class attribute**, the default for every view of the class.
2. **A method you override**, deciding for one view while it runs.
3. **An argument at the call**, which wins over both.

```python
from cascadeui import StatefulLayoutView, button_row, card


class Draft(StatefulLayoutView):
    exit_policy = "delete"  # (1)!

    # ... text, unsaved, and a save() callback, as the panel keeps them

    def build_ui(self):
        self.clear_items()
        self.add_item(card("## Draft", self.text, button_row({"Save": self.save})))

    async def exit(self, delete_message=None):
        if delete_message is None and self.unsaved:  # (2)!
            delete_message = False
        await super().exit(delete_message=delete_message)


# ... later, with draft a Draft that was sent
await draft.exit(delete_message=True)  # (3)!
```

1. The class: closing deletes the message.
2. The override: unsaved work stays on screen with its controls disabled. It changes only what the caller
   left as `None`, so the third tier still wins.
3. The call: deleted, saved or not.

![Diagram: the Draft panel closed three ways. With nothing unsaved, draft.exit() follows exit_policy = "delete" and the message is deleted. With unsaved work, the exit() override passes delete_message=False, so the panel stays with Save disabled. With unsaved work, draft.exit(delete_message=True) wins over the override, and the message is deleted.](../assets/guide/conventions/precedence.svg)

A `*_message` attribute and its `on_*` hook are the first two tiers: the default [`on_unauthorized()`](../api/views.md#on_unauthorized)
sends [`unauthorized_message`](../api/views.md#shared-class-attributes), and an override decides for itself. [`set_class_attribute(name, value)`](../api/views.md#set_class_attribute)
changes a class attribute for one view.

## Sync or Async, Your Choice { #sync-or-async-your-choice }

Write `async def` when the body awaits something and a plain `def` when it does not:

```python
class Standings(StatefulLayoutView):
    async def on_load(self):  # awaits, so async
        self.rows = await db.fetch_top(10)

    def build_ui(self):  # composes, so not
        self.clear_items()
        self.add_item(card(*self.rows))
```

Every place the library runs your code takes either shape: view hooks, component callbacks, store subscribers
and [`store.on()`](../api/store.md#on) hooks, reducers, middleware, validators, the pattern builders,
[`from_cursor()`](../api/patterns.md#from_cursor)'s fetch function, and migrators. The library checks what your function returns, so an
object with an async `__call__` and a `functools.partial` of an async function work too.

The places below are the exceptions. They run where nothing can wait, so each needs a plain `def`. An async
one raises `TypeError` where you hand it to the library, naming the place and the fix:

- **Selectors:** [`state_selector`](../api/views.md#state_selector), a subscriber's `selector=`, and `@computed` (its selector and its
  function).
- **What a draw reads:** a V2 paginator's page function, a wizard step's `condition`,
  `step_indicator_label`, [`Collapsible`](../api/components.md#collapsible)'s `reveal` and `summary`, [`get_theme()`](../api/views.md#get_theme), a function given as
  [`choice_row(selected=)`](../api/components.md#choice_row), [`get_files()`](../api/views.md#get_files), the leaderboard's `format_rank`, `format_name`, `format_stats`,
  and `format_accessory`, and the roles panel's `format_category_title`, `format_category_hint`,
  `format_button_label`, `format_button_style`, and `format_button_emoji`.
- **What a pattern builds without waiting:** every pattern's [`build_extra_items()`](../api/patterns.md#build_extra_items), the menu's
  [`build_header()`](../api/patterns.md#build_header), [`build_footer()`](../api/patterns.md#build_footer), [`build_category_item()`](../api/patterns.md#build_category_item), [`build_menu_card()`](../api/patterns.md#build_menu_card),
  [`build_category_button()`](../api/patterns.md#menuview), and V1 [`build_embed()`](../api/patterns.md#menuview), a tab view's [`build_tab_rows()`](../api/patterns.md#build_tab_rows), the wizard's
  [`build_progress_header()`](../api/patterns.md#build_progress_header), the V1 paginator's [`page_kwargs()`](../api/patterns.md#page_kwargs), and the roles panel's
  `build_category_card()`. The leaderboard waits for its own `build_header()` and `build_footer()`, so
  those take either shape.
- **Inside a reducer:** a function given to [`dispatch_scoped()`](../api/views.md#dispatch_scoped).
- **[`restore_on_dropped_render(rebuild=)`](../api/views.md#restore_on_dropped_render).**

[`build_ui`](../api/views.md#build_ui) takes either shape on every view but three. [`MenuLayoutView`](../api/patterns.md#menulayoutview), [`RolesLayoutView`](../api/patterns.md#roleslayoutview), and
[`DisplayLayoutView`](../api/views.md#displaylayoutview) build their tree in `__init__`, which cannot await, so an `async def build_ui` on one
of them raises `TypeError` when it is built, pointing at [`on_load()`](../api/views.md#on_load) for the work that awaits.

## Mappings and Pairs { #mappings-and-pairs }

These take a sequence of `(key, value)` pairs as well as a dict, and any other mapping (an `OrderedDict`,
a `UserDict`, a `defaultdict`), in the order given:

```python
from cascadeui import key_value

key_value({"Wins": 12, "Losses": 3})
key_value([("Wins", 12), ("Losses", 3)])  # the same lines
```

| Takes pairs | Two pairs sharing a key |
|---|---|
| [`key_value(data=)`](../api/components.md#key_value), [`stats_card(stats=)`](../api/components.md#stats_card) | two lines |
| [`button_row(buttons=)`](../api/components.md#button_row), [`tab_nav(tabs=)`](../api/components.md#tab_nav), `choice_row(options=)` | two entries |
| [`Theme(styles=)`](../api/theming.md#theme), [`TabView(tabs=)`](../api/patterns.md#tabview), [`TabLayoutView(tabs=)`](../api/patterns.md#tablayoutview), [`RoleCategory(roles=)`](../api/patterns.md#rolecategory) | `ValueError` naming the key |

The builders draw one entry per pair, so a label read from data can repeat. A theme's style, a tab's name,
or a role button's label must mean one thing, where a dict would keep only the last. Anything else, text included, raises
`TypeError` naming the builder and the argument.

## Controls That Hand You a Value { #controls-that-hand-you-a-value }

A control that holds a value names its callback after its event, and passes the value as the second argument:

| Control | Keyword | Callback |
|---|---|---|
| [`toggle_button()`](../api/components.md#toggle_button), [`toggle_section()`](../api/components.md#toggle_section) | `on_toggle` | `(interaction, active)` |
| [`cycle_button()`](../api/components.md#cycle_button) | `on_change` | `(interaction, value)` |
| [`choice_row()`](../api/components.md#choice_row), [`ToggleGroup`](../api/components.md#togglegroup) | `on_select` | `(interaction, value)` |

A callback that cannot take the value is refused when the control is built, since the value lives on the control
and would otherwise be lost. `toggle_section()` alone also takes `(interaction)`: its host passes `active=` in and
keeps the state itself.

## Names to Keep Apart { #names-to-keep-apart }

A few names share a word and mean different things:

| Name | What it is | Not to be confused with |
|---|---|---|
| [`replace()`](../api/views.md#replace) | swaps the panel for another view, sent anew | `replace_policy`: what an instance limit does to the older panel's message |
| [`exit(delete_message=)`](../api/views.md#exit) | whether closing deletes the message | the `*_message` attributes, which hold text sent to a person |
| [`on_message_gone()`](../api/views.md#on_message_gone) | runs when an edit finds the message already deleted | [`on_message_delete()`](../api/views.md#on_message_delete), which runs after it, and for every other deletion, and closes the view |

## Extension Strategies { #extension-strategies }

<a id="what-cascadeui-deliberately-does-not-subclass"></a><a id="the-mental-test"></a>How the library adds to
discord.py (subclasses, builders, wrappers, patterns, and inputs) has a page of its own:
[Extension Strategies](../contribute/extension-strategies.md).

## Related { #related }

- [Lifecycle and Closing](views/lifecycle.md): `exit_policy` and what `exit()` does with the message
- [Who Can Click](views/access.md): `unauthorized_message` and `on_unauthorized()`
- [Class Settings](views/class-settings.md): changing a class attribute for one view, and the checks on it
