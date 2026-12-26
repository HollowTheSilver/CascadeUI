# Patterns

A pattern is a whole panel built for one job: its controls and what they do come with it, and you give it the
content. Override a hook where your bot does something of its own. CascadeUI has seven.

![Six of the seven patterns, each on its first screen, side by side: a settings menu with Appearance and Notifications buttons, a sign-up form, a wizard's welcome step, a profile with Overview, Stats, and Badges tabs, page 1 of an inventory, and a season leaderboard](../../assets/guide/patterns/gallery.svg)

## Pages

| Pattern | For | Classes |
|---|---|---|
| [Menu](menu.md) | A hub: one button per category, each opening its own screen | [`MenuView`](../../api/patterns.md#menuview), [`MenuLayoutView`](../../api/patterns.md#menulayoutview) |
| [Form](form.md) | Answers collected on one panel and checked together on Submit | [`FormView`](../../api/patterns.md#formview), [`FormLayoutView`](../../api/patterns.md#formlayoutview) |
| [Wizard](wizard.md) | A task taken one step at a time | [`WizardView`](../../api/patterns.md#wizardview), [`WizardLayoutView`](../../api/patterns.md#wizardlayoutview) |
| [Tabs](tabs.md) | A few sections of one panel, a click apart | [`TabView`](../../api/patterns.md#tabview), [`TabLayoutView`](../../api/patterns.md#tablayoutview) |
| [Paginated](paginated.md) | A list shown a page at a time | [`PaginatedView`](../../api/patterns.md#paginatedview), [`PaginatedLayoutView`](../../api/patterns.md#paginatedlayoutview) |
| [Leaderboard](leaderboard.md) | A ranked list, a page at a time | [`LeaderboardLayoutView`](../../api/patterns.md#leaderboardlayoutview), [`PersistentLeaderboardLayoutView`](../../api/patterns.md#persistentleaderboardlayoutview) |
| [Roles](roles.md) | Members giving themselves roles (deprecated since 4.0.0) | [`RolesLayoutView`](../../api/patterns.md#roleslayoutview), [`PersistentRolesLayoutView`](../../api/patterns.md#persistentroleslayoutview) |

The first five come in two versions: a V1 class, built on [`StatefulView`](../../api/views.md#statefulview), whose message is an embed with
buttons under it, and a V2 class, built on [`StatefulLayoutView`](../../api/views.md#statefullayoutview), whose message is its components. Leaderboard
and Roles are V2 only, and each has a persistent class for a panel posted once that keeps working after the
bot restarts.

A pattern is a view, so everything on the [Views](../views/index.md) pages applies to it: who can click, how
many can be open, navigation, timeouts.

## What They Share { #what-they-share }

Each pattern draws its own buttons, and class attributes or hooks change how they look. Its own hooks run at
the moments it owns, such as a page turn or a submit.

| Pattern | Its buttons' look | Its hooks |
|---|---|---|
| Menu | `menu_style`, or a `style` per category | [`on_category_selected`](../../api/patterns.md#on_category_selected) |
| Form | `text_edit_button_*`, for the Edit button | [`on_field_changed`](../../api/patterns.md#on_field_changed), [`on_submit`](../../api/patterns.md#on_submit) |
| Wizard | `back_button_*`, `next_button_*`, `finish_button_*` | [`on_step_entered`](../../api/patterns.md#on_step_entered), [`on_step_exited`](../../api/patterns.md#on_step_exited), [`on_validation_failed`](../../api/patterns.md#on_validation_failed), [`on_finish`](../../api/patterns.md#on_finish) |
| Tabs | `active_tab_style`, `inactive_tab_style` | [`on_tab_switched`](../../api/patterns.md#on_tab_switched) |
| Paginated | `first_button_*`, `prev_button_*`, `indicator_button_*`, `next_button_*`, `last_button_*` | [`on_page_changed`](../../api/patterns.md#on_page_changed) |
| Leaderboard | the same five as Paginated | `on_page_changed`, `on_leaderboard_empty` |
| Roles | `format_button_label()`, `format_button_emoji()`, `format_button_style()` | `on_role_assigned`, `on_role_removed`, `on_role_swap`, `on_role_required_block`, `on_role_error` |

A `*` stands for `label`, `emoji`, or `style`: `back_button_label = "Previous"` renames the wizard's Back
button.

Controls of your own go in [`build_extra_items()`](../../api/patterns.md#build_extra_items), and stay on the panel through every redraw. Form, Wizard,
Tabs, Paginated, and Leaderboard call it once, when the view is built, and the V1 menu calls it on every draw.
The V2 menu has [`build_header()`](../../api/patterns.md#build_header) and [`build_footer()`](../../api/patterns.md#build_footer) instead, and Roles has neither.

## Sending One { #sending-one }

Every pattern draws its own first screen, so [`await view.send()`](../../api/views.md#send) is the whole call. A V2 pattern's message is
its components, so its `send()` takes no `content` or `embed`, and Python refuses either keyword. A V1
pattern's message is an embed the pattern builds: `content=` adds a line of text above it (or replaces the text of a
[page that is text](paginated.md#v1-vs-v2_4)), and `embed=` sends
your embed in its place.

```python
import discord

from cascadeui import WizardView


class SetupWizard(WizardView):  # V1: the message is an embed
    ...

view = SetupWizard(interaction=interaction, steps=steps)

await view.send()  # the wizard's first step

# or with a line of text above the step's embed:
await view.send(content="Welcome back!")

# or with your own embed in place of the step's:
await view.send(embed=discord.Embed(title="Welcome"))
```

## Related

- [Views](../views/index.md): what every pattern inherits.
- [Combining Patterns with Navigation](../views/navigation.md#combining-patterns-with-navigation): opening one
  pattern from another.
- [Components](../components/index.md): the pieces for a panel no pattern fits.
- [Patterns API](../../api/patterns.md): every class and parameter.
