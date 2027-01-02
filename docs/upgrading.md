# Upgrading

<a id="upgrading-from-3x"></a>

What to check when you move to a newer CascadeUI. Coming from before 4.3 with a bot that saves data, back up its
database before anything else: the first start on 4.3 or later changes how it is laid out. From 3.x, work through
[From 3.x to 4.0](#from-3x) first, then the sections for [4.3](#to-4-3), [4.4](#to-4-4), and [4.5](#to-4-5). The
[Changelog](changelog.md) has every change in full.

## From 4.4 to 4.5 { #to-4-5 }

Most bots change nothing. Look for these in your code:

| If your bot has | What is different | What to do |
|---|---|---|
| A [`FormLayoutView`](guide/patterns/form.md) | Each typed answer is quoted under its label, a yes/no field is a **Yes** and a **No** button, and Submit is green. A form already on a persistent panel keeps its old look until someone clicks it, and that first click on an old toggle only redraws it | Nothing, unless your code finds the toggle by its id: it is now `form:pick_<field id>:yes` and `:no` |
| A `description` or `invalid_message` of your own in the field dicts of a [form](guide/patterns/form.md) or `Modal.from_fields()` | The library reads both. A `description` shows as a line of help, and an `invalid_message` as the error for a number or date that does not fit. One it cannot use, or a near miss such as `descriptions`, raises an error naming the field | Rename yours if it means something else |
| A `default` such as `1_000` or `20260131` on a number or date field | It raises when the form is built, and a person who types it is asked again: a number takes no underscores, and a date is `YYYY-MM-DD` | Write it as the person would |
| One dict or list kept in two slots, or in two entries of one slot, changed by a `@cascade_reducer` action | An action that changes it in one place leaves the other as it was. Before, both changed until the bot restarted. Two entries of one slot come apart only when the reducer uses `access_slot(state, name, key)` | Keep the entry in one place and its key in the other |
| A `state_selector()` that counts, logs, or changes something | It also runs when the view is built and around each draw | Make it a plain lookup |
| A reducer that tests `type(state) is dict` | `state` and `state["application"]` are subclasses of `dict` | Use `isinstance()` |

The rest are about tests:

| If a test | What is different | What to do |
|---|---|---|
| Clicks a `FormLayoutView`'s yes/no toggle | There are two buttons. A form too big for both keeps the one, which reads `Not set` while unanswered | Click `form:pick_<field id>:yes` or `:no`, or click by label (`Yes`, `No`) when the form has only one such field |
| Reads `**Name:** Ada` from a form's card | The answer is on the line under its label | Look for the label and the answer separately |
| Reads `message.edit` after a callback that was slow, called `defer()`, or redrew twice | The redraw edits through the click | Read `interaction.edit_original_response`, or the `edits` of a [`stub_interaction()`](api/testing.md) |
| Answers a role, channel, or member select through `modal.submit()` with ids, or leaves a pre-filled one out | An id arrives as the role, channel, or member it names, not as the number, and an id given as text is refused. A pre-filled select left out gives its defaults, not nothing | Pass ids as numbers, and an empty list to clear one. A `MentionableSelect` takes an object, such as `discord.Object(id, type=discord.Role)`, since an id alone does not say which kind it is |
| Reaches a `select` field of more than ten options through the `inputs` of a `Modal.from_fields()` | It is a [`SelectInput`](api/components.md#selectinput), where it was a `discord.ui.Label` | Answer it with [`modal.submit()`](api/components.md#submit), or find the label in `modal.children` |

## From 4.3 to 4.4 { #to-4-4 }

Look for these in your code. If none is there, you are done:

| If your bot has | What is different | What to do |
|---|---|---|
| A [`DynamicPersistentButton`](guide/persistence/dynamic-buttons.md) whose `__init__` annotates a group `int`, other than the five id names (`user_id`, `guild_id`, `channel_id`, `role_id`, `message_id`) | It is a number on a click, as on the button you posted, where it was text | Use `str()` where the code treats it as text: a lookup in a dict loaded from JSON, a comparison with `"3"`, a text method. An `int()` of your own does no harm |
| An [`on_error()`](guide/views/lifecycle.md#when-a-callback-raises) on a view or dynamic button that opens modals | It also runs when one of those modals fails. Before, the modal logged the error and replied itself. `item` is then the modal's first input. If it shows the person nothing, they still get the default reply | Nothing if it treats every error alike. Give a modal that should answer for itself its own `on_error()` |
| Code or a test that finds the picked button of a [`choice_row()`](guide/components/choice-controls.md#picking-one-option) by `disabled` | The picked option is no longer disabled, which faded it. A click on it still does nothing | Read its `style` instead |
| Cards, dividers, or gaps built outside a view and sent in a plain `discord.ui.LayoutView`, in a bot that calls `set_default_theme()` | They take that theme's accent and spacing, where a card had no color and a separator was small | Nothing, or pass `color=` or `large=` |
| An `ephemeral_replies` of your own on a view or dynamic button | The library reads it: `True` makes `respond()` private, and anything but a bool raises `TypeError` when the class is defined | Rename yours if it means something else. A test that replaces `respond()` no longer sees `ephemeral=` where a call left it out: read it as the class's `ephemeral_replies`, not as public |
| A red Confirm, Cancel, or Exit button left with its default emoji | It shows its label alone | Nothing, or pass the emoji you want |

## From 4.0, 4.1 or 4.2 to 4.3 { #to-4-3 }

Most bots change no code. If yours saves data, back up its database first.

1. **Saving data with `PersistenceMiddleware`?** Stop the bot and copy the database. The first start on 4.3 moves the
   saved slots to a new layout, and an older release then refuses the database, so the copy is the only way back. On
   PostgreSQL that first start needs the [role that owns the tables](guide/persistence/backends.md#required-database-privileges).
2. **Install it** with the extras you use: `pip install --upgrade "pycascadeui[postgres]"`.
3. **Start once with warnings shown:** `python -W default::DeprecationWarning bot.py`. Old names go on working, and each
   warning names the new one.

Then look for these in your code. If none is there, you are done:

**Loading, redrawing, and hooks**

| If your bot has | What is different | What to do |
|---|---|---|
| An `on_load()` on a view that also has `build_ui()` | `reload()` now ends with `redraw()`, so `build_ui()` runs after the load. Items `on_load()` added are gone, and an `on_load()` that calls `build_ui()` itself draws twice | Remove every `self.build_ui()` call from `on_load()` and `__init__`, so `on_load()` only fetches. In `__init__` it matters for a V2 view: one already drawn there is not redrawn by `send()` or `push()`, so its first message would show the panel from before the load |
| Code of yours that calls `load()` and then `refresh()` | Once `on_load()` only fetches, nothing draws between the two, so the panel stays as it was, with no error | Call `reload()`, or `redraw()` in place of `refresh()` |
| An `on_load()` that calls `build_ui()` only when its read worked | The panel is now drawn even when the read failed. If `on_load()` clears its data before the read, the panel shows empty, where it kept the old screen before | Replace the data only once the read has worked, or let its error out: a load that raises leaves the screen as it was |
| An `on_page_changed()`, `on_tab_switched()`, `on_step_entered()`, `on_step_exited()`, `on_toggle()`, or `on_field_changed()` that can fail | The page, tab, step, section, or answer goes back and the person is told; it was only logged | Nothing if it loads or saves. Catch the errors of one whose failure should not stop the person, such as a view counter |
| Code of yours that calls `show_page()`, `show_tab()`, or `show_step()` on a view whose hook can fail | The hook's error is raised to that code, and a `tasks.loop` stops on one | Catch it there |
| An `on_page_changed()`, `on_tab_switched()`, `on_step_entered()`, `on_toggle()`, or `on_field_changed()` that counts or records changes | When it raises, or (all but `on_field_changed()`) the new page's draw never reaches Discord, it runs again for what is kept | Nothing if it loads data. One that counts moves counts two |
| A `restore_on_dropped_render()` block that can raise | Its attributes go back when no redraw landed first; they were kept | Nothing, unless your `except` around it reads the new value |
| Database calls inside `except DISCORD_CALL_ERRORS` | It now catches `ConnectionError`, so a lost database connection is caught too | Move them out of that `try` |

**Clicks and modals**

| If your bot has | What is different | What to do |
|---|---|---|
| An `interaction_check()` that limits how often someone clicks | It also runs when a modal the view opened is submitted | Skip only the limit when `interaction.type` is `discord.InteractionType.modal_submit`, and keep your access checks ([example](guide/views/access.md#your-own-rule)) |
| A paginator, tabs, or wizard with a control of your own on every page | A click made just as the page turns is dropped, where it acted on the next page | Nothing for one that acts on the page shown. Give one that does the same everywhere, such as Refresh, a [`custom_id` of its own](guide/components/layout-rules.md#when-the-page-turns) |
| A dropdown with its own `custom_id` whose option values are numbers of one to three digits and whose labels change on each redraw | A choice made as the labels change is dropped, since `"0"` and `"1"` name places in a list | Give the options values that name them, such as `"slot-1"` |
| A modal submitted after its panel closed | The person is told "This panel had already closed when you sent your answer.", where it was "This session has ended." | To say whether the answer was kept, reply with `respond()` when `self.current_view.is_finished()`. While a newer screen is open on the panel the library says nothing |
| A modal callback that waits a long time | Clicks on its panel wait for it | Wrap the wait in [`release_turn()`](api/views.md#release_turn) |
| A modal or dynamic button whose code can fail | The person is told "Something went wrong", where the error was only logged | Nothing, or set `error_message = None` on it to stay quiet |
| A `discord.ui.Modal` of your own opened with `open_modal()` | It gets what a `Modal` gets: the access check, a turn, an acknowledgement after 2.5 seconds, and a reply when its code fails | Reply with the view's `respond()`, since `interaction.response` raises once the submission is acknowledged |

**What a panel shows, and saved data**

| If your bot has | What is different | What to do |
|---|---|---|
| A V2 form meant to mention people | Its panel notifies no one | Set `allowed_mentions` on the form |
| A `confirm_section()` prompt | Its Cancel button is grey, where it was red | Nothing, or pass `cancel_style=discord.ButtonStyle.danger` |
| Code that reads a leaderboard's `pages` | A page not shown yet is `None` | Read `ranked_entries` or `page_count` |
| A leaderboard hook (`build_title()`, `build_header()`, `format_entry()`) that reads an attribute your load assigns | Pages are now built when first shown, so a page turn can run the hook while a load is unfinished or after it failed. The new heading then shows over the old rows | Assign those attributes after the load's last `await` |
| SQL of your own that reads `cascadeui_application_slots` | A slot holding a dict is now a row per entry | Read it through the store, or read each entry's row |
| A test that quotes a default message | The [error card](guide/troubleshooting.md#something-went-wrong), the replies when a modal or a Continue fails, and the hints for a wrong number or date use plainer words | Quote the new text, or set your own |

**What raises**

| If your bot has | What is different | What to do |
|---|---|---|
| A hook that cannot take the arguments the library passes it, such as `on_submit(self, values)`, or a message attribute set to something that is not text | `TypeError` when the class is defined, where it failed at the first use | Write what the error says |
| A name of your own that the library now uses: `on_closed()` or `timeout_policy` on a view, `container` on a `DisplayLayoutView`, `on_error()` or `error_message` on a dynamic button | The library calls or reads it. A method that cannot take what the library passes, and a value the library cannot use, are refused when the class is defined | Rename yours, unless that is what it is for |
| A leaderboard overriding `_build_leaderboard_pages()` | The class is refused, naming the hooks to use | Use those hooks |
| `fields` or `schema` on a form, or `pages` on a paginator, written in the class body | It raises `TypeError`; they were never read | Pass them to `super().__init__()` |
| A form field with a key a letter or two off, such as `"validate"` | It raises `TypeError` naming the right key; the field's checks never ran | Spell it as the message gives it |
| A V2 message that can pass 4,000 characters of text | It raises `ValueError` before the request, where Discord's refusal was a `discord.HTTPException` | Shorten or page the text |
| A persistence backend you wrote, with fixed columns | It is refused until its table can hold a row per entry | Add the [`slot_key` column](guide/persistence/custom-backends.md#writing-a-custom-backend) |

**Your tests**

| If your bot has | What is different | What to do |
|---|---|---|
| A test that quotes a form's error lines | A "Must be ..." line has no period at its end | Drop it |
| A test that reads a view's components right after `await view.on_load()` | Once `on_load()` only fetches, nothing has drawn the view yet | Send it as production does: build it with `interaction=stub_interaction()`, then `await view.send()`. A stand-in for `reload()` that only calls `on_load()` draws nothing either, so have it call the real one |
| A test that calls `modal.submit()` | It returns `False` for someone the modal was not opened for, or whom the panel refuses, and runs `on_error()` before it raises an error | Pass `stub_interaction(user_id=...)` of the person who opened it, with `permissions=` when the panel has `required_permissions` |
| A test that calls `pushed()` on a view with `required_permissions` | It raises `RuntimeError`, as Discord would not show the view | Pass `permissions=`. When the view's own constructor takes that keyword, build the view and push the instance |

Coming from 4.0 or 4.1, look for these too:

| If your bot has | What is different | What to do |
|---|---|---|
| A method of your own named `redraw()` or `on_return()` on a view | The library calls `redraw()` on a state change, and `on_return()` when a screen above goes back with `pop(result=...)` (since 4.2) | Rename yours, unless that is what it is for |
| Tests that use `click()` or `pick()` (new in 4.1) | They raise an error the click caused (since 4.2) | Fix the error, or pass `raise_errors=False` when testing the error reply |
| An attribute of your own named `required_permissions` or `missing_permissions_message` | The library reads and checks it (since 4.1) | Rename yours |
| A role, server, channel, or message in `allowed_users` | It raises `TypeError`, where it locked everyone out (since 4.1) | Pass the members |
| Two `@computed` functions made by one factory under one name | The second raises `ValueError` (since 4.1) | Give each its own name |
| A leaderboard whose rows you compare or parse | The default `entry_separator` is `" • "`, where it was `" -- "` (since 4.2) | Set `entry_separator` on the class to keep the old one |
| A `rebuild=` hook on `push()` or `pop()`, or a menu category's `"rebuild"` | What it returns is added to the new view's own content, where it replaced it (since 4.2) | Return only what should differ |
| A test that calls `modal.submit()` with fewer picks than an input's `min_values` | It raises, since Discord's client never sends that (since 4.2) | Submit as many picks as the input asks for |

These names changed. The old ones work for at least six months ([Deprecations](stability.md#deprecations)):

| Old name | New name |
|---|---|
| `set_page()` on a paginator view | `show_page()` |
| `switch_tab()` | `show_tab()` |
| `refresh_content()` on a tab or wizard view | `redraw()` |
| `toggle_section(callback=)` | `toggle_section(on_toggle=)` |
| `PaginationControls(on_page_change=)` | `PaginationControls(on_page_changed=)` |
| `auto_refresh_ephemeral`, `refresh_warning_seconds` | `auto_continue_button`, `continue_warning_seconds` |
| `refresh_button_label`, `_emoji`, `_style` | `continue_button_label`, `_emoji`, `_style` |
| `build_refresh_button()` | `build_continue_button()` |
| `on_reopen_failure()`, `reopen_failure_message` | `on_continue_failure()`, `continue_failure_message` |

## From 3.x to 4.0 { #from-3x }

CascadeUI 4.0.0 changes how a few things look and behave, and it refuses mistakes earlier: most input that 3.14.2
accepted and then misread now raises where it is written, naming the fix. This page sorts the changes by how you
meet them, with what to do for each. The [Changelog](changelog.md) has every change in full.

### Before You Upgrade { #before-you-upgrade }

CascadeUI 4.0.0 needs Python 3.10 or newer and discord.py 2.7 or newer, as 3.14.2 did.

1. If your bot saves data, stop it and copy the database. The newest release changes the saved slots' layout at its
   first start, and an older one then refuses the database, so the copy is the only way back. On PostgreSQL that start
   needs the [role that owns the tables](guide/persistence/backends.md#required-database-privileges).
2. Install it with the extras you use, such as `pip install --upgrade "pycascadeui[postgres]"`, and raise any
   `<4.0` cap in your requirements or constraints files.
3. Run your tests, or start the bot and open each panel once. Almost every change below raises the first time the
   code it affects runs, and most raise when a class is defined, so importing your cogs finds them.
4. Run once with deprecation warnings shown, since Python hides them outside your main script:
   `python -W default::DeprecationWarning bot.py`. Each warning names what to change and the earliest release it can be removed in.

### What Changes Without an Error { #what-changes-without-an-error }

These change what a person sees or what your code gets back, and nothing raises. Read this list first.

| Change | What to do |
|---|---|
| A person's second click on a button is dropped while their first click on it is still running and has had no reply | For a button where every quick click counts (a counter, a stepper), pass `allow_double_click=True` |
| A select pick whose callback sends nothing is answered with the view's current render, so a pick the callback only stored goes back to the placeholder | Draw the pick: mark the chosen option `default=True` and call `refresh()`. A WARNING names the select when the answer shows it unmarked |
| `on_error()` runs before the click is acknowledged | An override that replied only through `interaction.followup.send()` answers through `interaction.response` or [`respond()`](api/views.md#respond) instead |
| A screen pushed from a panel with no owner has no owner | When the screen is about the person who clicked, name them: `push(MyStats, interaction, user_id=interaction.user.id)` |
| [`regex()`](api/validation.md#regexpattern-msgnone) matches the whole value | End a pattern that checks how a value begins with `.*`, as in `r"https?://.*"` |
| `RetryConfig(max_retries=N)` retries N times, so `with_retry` makes up to N + 1 calls | Lower `max_retries` by one to keep the old count |
| `reload()` held back by the throttle returns `RenderOutcome.POSTPONED`, not `DEFERRED` | Add `POSTPONED` where code compares a reload to `DEFERRED` |
| On a class that sets `timeout` in its body, `MyView.timeout` is a property | Read the timeout from an instance: `view.timeout` |
| `@cascade_reducer` returns the decorated function unchanged | Drop an `await` on a direct call to a plain `def` reducer |
| The inspector's computed values carry the library's prefix (`cascadeui_total_views`) | Read them under the new names |
| After a bot closes, [`setup_middleware()`](api/store.md#setup_middleware) replaces each middleware it installed with the new one of its kind | Pass the same object to keep a middleware's own state |
| A scoped-state id given as a string of digits stands for its number, so `"042"` and `42` read one slice | Move data a zero-padded id wrote before the upgrade, which stays under its old key |
| An `instance_limit` under the default `instance_scope = "user_guild"` counts a person's DMs as one place, so a second panel there is refused or replaces the first | Raise `instance_limit` where a person may keep more than one panel open in DMs |
| `on_tab_switched()` and `on_page_changed()` do not run for a click on the open tab, or a jump to the page already shown | Nothing, unless an override counted those clicks: the hooks now report only a move |
| A `subscribe()` callback runs only once the selected value changes from its value at subscribe time | Read the starting value yourself after subscribing, if the callback needs it |
| `REGISTRY_PRUNED` goes out only when a row was deleted | Read what was pruned from the action, or `prune_registry()`'s return, rather than waiting for an empty one |
| `dispatch()` raises its exceptions without logging them first | Log the exception where you catch it, if you relied on the ERROR line |
| A level or filter set on the `cascadeui.views.base` logger reaches only the construction code, since each view module now logs under its own name | Set it on `cascadeui.views` |
| The library reads a view's `_bot` as its client, as the new [`bot`](api/views.md#bot) property stores it | Keep anything else under another name, and keep the bot in `self.bot` |

### What Your Panels Look Like { #what-your-panels-look-like }

Some panels draw differently. Nothing in your code needs to change unless a test reads the old layout.

| Panel | In 4.0.0 |
|---|---|
| [`FormLayoutView`](api/patterns.md#formlayoutview) | One card: each group under its heading with its own Edit button, a select of up to five short options as a row of buttons, a `boolean` as an On/Off toggle, and Submit inside the card. A test that clicked a select or a Yes or No button clicks the option button with that label, or the toggle (`form:toggle:<id>`) |
| [`WizardLayoutView`](api/patterns.md#wizardlayoutview) | One card: the step's name over its progress bar, a line, then the step, when the step returns one card or components with none. A test that read the bar as the header card's last child reads its second |
| [`PaginatedLayoutView`](api/patterns.md#paginatedlayoutview) | A page given as text, the "Loading..." page, and the empty page are drawn as a `card()` in the theme's accent |
| [`LeaderboardLayoutView`](api/patterns.md#leaderboardlayoutview) | A board with no entries keeps its masthead inside the empty-state card, which takes `card_color` |
| Ephemeral panels | The Continue button appears 13.5 minutes after the panel was last used and brings the same panel back in place |
| V1 patterns sent with `content=` | The text goes out with the view's own embed, where it went out alone until a click |
| Progress bars | Round halves up and show a full bar only when done: 5 of 8 reads 63% |
| `divider()` and `gap()` | Follow the view's `separator_spacing` wherever they were built, and a theme changed at runtime |
| Pager arrows given an emoji | Show the emoji alone, without the default arrow beside it |

### Errors When a Class Is Defined { #errors-when-a-class-is-defined }

These raise as your cogs are imported, each naming the class and the fix.

| What raises | What to do |
|---|---|
| A class attribute of the wrong type (`owner_only = 1`, `instance_limit = "3"`) raises `TypeError`, where it raised `ValueError`, and one on a plain mixin is checked too | Fix the value. Code that catches `ValueError` from these catches `TypeError` too |
| A method named like one of the library's private methods, in a shape the library cannot call (an `async def _disarm(self)`) | Rename the method. Any other such name warns with [`PrivateNameWarning`](api/errors.md#privatenamewarning) |
| An override of a hook the library runs after an event that cannot take its arguments, most often `on_validation_failed(self, step_index, error)` | Write the signature the message gives: `on_validation_failed(self, step_index, error, interaction)` |
| An `async def` override of a hook a pattern calls while it builds: `build_extra_items()`, the menu's `build_header()`, a tab view's `build_tab_rows()`, the wizard's `build_progress_header()`, and others | Make it a plain `def`, and load async data in `on_load()` |
| `_build_refresh_button()` or `_safe_defer()` defined without the new name | Rename to `build_continue_button()` or `safe_defer()` |
| `build_reopen_view()` defined | Move its work into `on_load()`, which runs at every Continue; the Continue now resumes the same view |
| `create_discord_component()` on a modal input, or `create_discord_components()` on a `CompositeComponent`, defined | Pass inputs to `Modal(inputs=[...])`, and add a composite's components with `add_component()` |
| `reattach_persistent_views()` or `reseed_registry_mirror()` on a `PersistenceManager` subclass, or `finalize_batch()` on an `UndoMiddleware` subclass, defined | Drop the override: the library no longer calls these names, and a batch's exit writes its own undo entry |
| A persistent view's `timeout` set to a number | Remove it: a persistent view does not time out (`None` and `0` are accepted) |
| `session_class_key` on a mixin | Set it on the class itself |
| `refresh_warning_seconds = None` (now `continue_warning_seconds`) | Give it a number of seconds, under the new name |
| A roles panel's two categories whose names give one slug, or an `on_role_*` hook written as a plain method | Give one category a `key=`, and make each hook a classmethod or staticmethod |
| A `DynamicPersistentButton` whose template groups its `__init__` does not take | Match the `__init__` to the template's groups |

### Errors Where You Build or Call Something { #errors-where-you-build-or-call-something }

These raise when the code runs, at the call that holds the mistake. Where 3.14.2 raised `ValueError` for a value of
the wrong type, 4.0.0 raises `TypeError`.

#### Views and Navigation { #views-and-navigation }

| What raises | What to do |
|---|---|
| A view whose `__init__` never calls `super().__init__()` | Call it |
| `view.user_id` or `view.guild_id` assigned something that is not an id | Assign an `int`, a `Member` or `User` to `user_id`, or a `Guild` to `guild_id` |
| `view.bot` assigned something that is not a `discord.Client` | Assign the bot. In tests, use [`stub_client()`](api/testing.md#stub_client) or `MagicMock(spec=commands.Bot)` |
| `send()` through a `context` whose own `send()` returns no message raises `RuntimeError` | Return the posted message from that `send()` |
| `push()` or `pop()` whose new screen Discord refuses (an embed past its limits) | Fix the screen's content; the error reaches `on_error()` like any other |
| A persistent panel whose `seed_initial_state()` builds a button with no `custom_id` | Give the button a `custom_id` |

#### Components and Callbacks { #components-and-callbacks }

| What raises | What to do |
|---|---|
| A callback that cannot be called, or a method called by mistake (`callback=self.on_click()`) | Pass the method without the `()` |
| A callback, builder, validator, or hook that cannot take the arguments it will be given | Write the signature the message gives |
| `owner_only` or `allow_double_click` that is not a bool | Pass `True` or `False` |
| A select whose `min_values` is above its `max_values` or its options | Fix the bounds |
| A str given where a list belongs: `pages=`, a region's `items`, `cycle_button(values=)`, `ToggleGroup(options=)` | Pass a list |
| `Modal.submit()` given a choice value no option has, or a select's pick not in a list | Pass the option's value (`"yes"`, not `True`), in a list for a select or a checkbox group |
| A single-select `choice_row` given a callable `selected` | Pass the selected value, or use `multi=True` to read a callable |
| A `DynamicPersistentButton` built with an id its template matches only at the start, or one another class's template also matches | Make the template match the whole id, and give each class ids of its own. Buttons already posted keep working |
| A `custom_id` that is not a str on a builder or `Modal`, `ToggleGroup` with no options, `with_cooldown(seconds=)` below 0, or an `emoji_grid` axis label given as a str other than `"alpha"` or `"numeric"` | Fix the argument, as the message says. Custom axis labels go in a list |

#### Patterns { #patterns }

| What raises | What to do |
|---|---|
| A wizard, tab view, or menu given no `steps`, `tabs`, or `categories`, or given them only in the class body, where the view does not read them | Pass at least one when the view is built |
| A roles panel whose class body lists no `categories` | List at least one `RoleCategory` there |
| A role button with neither a label nor an emoji | Give it one |
| `build_tab_rows()` leaving a tab out, or adding a button that is not a tab | Put every tab in a row, and other buttons in `build_extra_items()` |
| A page a paginator cannot show or draw, or a formatter that returns `None` | Return an `Embed`, text, or a dict of `embed`, `embeds`, or `content` (V1), or components or text (V2) |
| A form field dict with no `id`, two fields sharing an `id`, or a `default` the field cannot hold | Fix the field |
| A key a letter or two off one the library reads (`"requried"`, `"validate"`, `"accent_color"`) | Spell the key as the message gives it |
| `set_field_error()` given an id the form does not have, or a message that is not a str | Use one of the ids the message lists, and pass text |
| [`set_class_attribute()`](api/views.md#set_class_attribute) asking a paginator for buttons a page has no room for | Put less on each page, or leave the setting as it is |

#### State, Persistence, and Validation { #state-persistence-and-validation }

| What raises | What to do |
|---|---|
| An action type that is not a non-empty string | Name the action with a string |
| `store.persistence_manager.reattach_persistent_views()` or `reseed_registry_mirror()`, `PersistenceMiddleware.flush_all()` or `close()`, `UndoMiddleware.finalize_batch()`, or a batch's `add_entry()` or `add_undo_record()` called (`AttributeError`) | Call [`reattach()`](api/persistence.md#reattach), which returns the same summary, and `store.persistence_manager.flush_all()` or `close()` |
| `state["sessions"][session_id]["history"]` read (`KeyError`), or `reduce_navigation_replace` imported | Listen for `NAVIGATION_REPLACE`, which still goes out, and keep your own record |
| `set_scoped()` given a value that is not a dict | Pass a dict |
| `merge_scoped()` or a `SCOPED_UPDATE` with an unknown scope or a missing id. Inside a reducer the store logs it at ERROR, naming the action | Fix the scope's name, or pass the id it needs |
| `register_hook()` given a name other than `on_flush` or `on_error`, or `subscribe(action_filter=)` given a str or a mapping | Use one of the two hook names, and pass a set of action types |
| Two `@computed` functions registering one name, or an `async` one | Rename one, and make the function synchronous |
| A `slot_property` assigned | Change the value in a reducer, through `dispatch()` |
| `access_slot()` given a key of `None` | Leave the key out to read the whole slot |
| A scoped-state id that is not a Discord id, or `iter_scoped()` given a filter its scope does not hold | Pass the id, or drop the filter |
| `undo()` or `redo()` without `UndoMiddleware` installed | `await setup_middleware(UndoMiddleware())` |
| A middleware that stops one of the library's own records, such as `VIEW_CREATED` | Call `next_fn` for every action you do not mean to stop |
| `has_middleware(middleware_cls=...)` | Pass the class by position, or as `middleware=` |
| A schema migrator that would never run | Drop it; a change to what a panel stores takes `register_kwargs_migrator()` |
| A `ttl_days` slot policy on a backend that cannot expire rows | Drop `ttl_days`, or use a backend with `Capability.TTL_INDEX` |
| A validator factory given an argument of the wrong kind (`min_length("3")`), or `validate_fields()` given a field with no `"id"` | Fix the argument |
| Pairs that repeat a key in `tabs=` or `Theme(styles=)` | Give each tab or style once |
| `Theme` with no name or a `separator_spacing` other than `"small"` or `"large"`, `set_default_theme()` naming no theme or given `name=` by keyword, or `register_theme()` given a name | Give `Theme` its name first, pass `set_default_theme()` the name by position, and pass `register_theme()` the `Theme` |
| `slugify()` or `is_emoji()` given a value that is not text | Pass a str |
| A misspelled `setup_logging()` preset, a wrong `RetryConfig` argument, `with_retry(5)`, or `safe_execute(fetch)` | Fix the argument, as the message says |

### In Your Tests { #in-your-tests }

| Change | What to do |
|---|---|
| A choice that [`Modal.submit()`](api/components.md#modal) leaves out keeps the options marked as its defaults, as the modal opens on them, where it read as no answer | Give the choice in `values` when the test means another answer |
| On [`stub_interaction()`](api/testing.md#stub_interaction), a deferred reply posts a "thinking" message, and a followup sent while it stands becomes the original response and keeps the defer's visibility, as on Discord | Read that followup as the original response |

### Code You Can Delete { #code-you-can-delete }

- An `on_restore()` that only called `build_ui()` so a restored panel had its controls: the restore draws an empty
  view from `build_ui()` itself.
- An `on_leaderboard_empty()` override that only kept the masthead and the message in one card: the empty board
  draws that way now.
- `message = None` or `data = {}` set by hand on `stub_interaction()`: it starts with both. Its `guild` is `None`
  and its `type` a modal submission, so a test that reads `interaction.guild` or stands in for a slash command or a
  click still passes those, as `guild=` and `type=`.

### Deprecated Names { #deprecated-names }

These keep working and warn with a `DeprecationWarning` when a class that uses them is defined. Each is removed
at a minor release once its [deprecation window](stability.md#deprecations) has passed.

| Old name | New name |
|---|---|
| `_build_extra_items()` | `build_extra_items()` |
| `_build_category_item()`, `_build_category_button()` | `build_category_item()`, `build_category_button()` |
| `_build_category_card()` on a menu | `build_menu_card()` |
| `_build_tab_rows()` | `build_tab_rows()` |
| `_build_progress_header()` | `build_progress_header()` |
| `_freeze_components()` | `freeze_components()` |
| `_extract_page()` on a V1 paginator | `page_kwargs()` |

The roles pattern (`RolesLayoutView`, `PersistentRolesLayoutView`, and `RoleCategory`) is deprecated too. To keep a
role panel, build it from a `PersistentLayoutView` whose buttons add or remove the role in their callback, with a
[`DynamicPersistentButton`](api/components.md#dynamicpersistentbutton) so the buttons keep working after a restart.
[v2_persistence.py](examples.md#v2_persistencepy) shows the shape.

## Related { #related }

- [Changelog](changelog.md): every change in every release
- [Stability Policy](stability.md): what 4.x promises from here on
- [Troubleshooting](guide/troubleshooting.md): errors and what they mean
