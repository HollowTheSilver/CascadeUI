# Theming

A theme is a named set of colors and a few text styles. Every view renders with one: the theme it was given,
else the bot's default. [`card()`](../api/components.md#card), [`stats_card()`](../api/components.md#stats_card), [`divider()`](../api/components.md#divider), and [`gap()`](../api/components.md#gap) take their color and spacing from
that theme wherever they are built, so a panel changes color with its theme and no card has to name one.

![Animation: Kael's /appearance panel opens on the default theme, a blue card with Default picked. Kael picks Dark. dispatch_scoped() writes theme dark into Kael's scoped state, the panel's get_theme() now returns dark_theme, and the panel redraws in one request: the card is purple and Dark is picked.](../assets/guide/theming/switch.svg)

## Defining a Theme { #defining-a-theme }

[`Theme(name, styles)`](../api/theming.md#theme) takes a name and a mapping of styles. Any style left out takes its default:

```python
from cascadeui import Theme

ember = Theme("ember", {"primary_color": 0xE67E22, "header_emoji": "\N{FIRE}"})
```

The name is how [`set_default_theme()`](../api/theming.md#set_default_theme) and [`get_theme()`](../api/theming.md#get_theme) find the theme, and must be a non-empty str. A color
is a `discord.Colour`, an int from `0x000000` to `0xFFFFFF` (stored as a `Colour`), or `None` for no color: a
card then has no accent bar, and [`apply_to_embed()`](../api/theming.md#apply_to_embed) clears the embed's color. Any other value raises, naming
the theme and the style.

### Style Properties { #style-properties }

| Style | Default | Read by |
|---|---|---|
| `primary_color` | `Colour.blue()` | `apply_to_embed()`, as the embed's color |
| `accent_colour` | the theme's `primary_color` | `card()`, `stats_card()`, and [`apply_to_container()`](../api/theming.md#apply_to_container) |
| `separator_spacing` | `"small"` | `divider()` and `gap()`. `"small"` or `"large"`, and anything else raises |
| `secondary_color` | `Colour.light_grey()` | your code, through [`get_style()`](../api/theming.md#get_style) |
| `success_color` | `Colour.green()` | your code |
| `danger_color` | `Colour.red()` | your code |
| `header_emoji` | none | `apply_to_embed()`, before the embed's title |
| `footer_text` | none | `apply_to_embed()`, when the embed has no footer |

`ember` above sets no accent, so its cards take its orange primary color. A theme takes keys of your own too,
and `theme.get_style(key, default)` reads any of them. A key a letter or two off one in the table raises,
naming the one it means: `accent_color` is `accent_colour`, the one style spelled that way. A key that extends
one in the table, such as `primary_color_dark`, is your own.

## Registering Themes { #registering-themes }

The registry holds themes by name. The default theme is the one a view without a theme of its own renders
with:

```python
from cascadeui import register_theme, set_default_theme

register_theme(ember)
set_default_theme("ember")  # (1)!
```

1. `set_default_theme(ember)` does both at once. A name no theme has raises `ValueError` naming the ones
   registered.

`get_theme(name)` returns the theme registered under a name, or `None`. A theme registered under the default's
name becomes the default too, so a `Theme("default", ...)` with your colors restyles every view that sets no
theme.

### Built-in Themes { #built-in-themes }

Three themes are registered on import, and `default` is the default:

![Still: the page's Dashboard card drawn three times, once in each built-in theme. Under default its accent is blue, under dark purple, and under light gold.](../assets/guide/theming/builtins.svg)

| Name | Import | Primary and accent | Secondary | Success | Danger | Header emoji |
|---|---|---|---|---|---|---|
| `default` | `default_theme` | blue `0x3498DB` | light grey `0x979C9F` | green `0x2ECC71` | red `0xE74C3C` | none |
| `dark` | `dark_theme` | purple `0x9B59B6` | dark grey `0x607D8B` | blue `0x3498DB` | orange `0xE67E22` | moon |
| `light` | `light_theme` | gold `0xF1C40F` | light grey `0x979C9F` | green `0x2ECC71` | orange `0xE67E22` | sun |

All three space their separators small. A name is what `set_default_theme()` and `get_theme()` take, and the
import is what a view's `theme` takes.

## Choosing a View's Theme { #per-view-theming }

A view renders with the first of these it has:

1. The `theme=` it was built with.
2. The `theme` its class sets.
3. The default theme.
4. A bare `Theme("fallback")`, when no default is set.

<a id="constructor-argument"></a><a id="class-level-attribute"></a>

```python
from cascadeui import StatefulLayoutView, card, dark_theme, light_theme


class Dashboard(StatefulLayoutView):
    theme = dark_theme  # (1)!

    def build_ui(self):
        self.clear_items()
        self.add_item(card("## Dashboard", "Welcome back."))  # (2)!


panel = Dashboard(interaction=interaction, theme=light_theme)  # (3)!
```

1. Checked when the class is defined: `theme = "dark"`, a name, raises `TypeError`.
2. No `color=`, so the card takes the theme's `accent_colour`.
3. `theme=` wins over the class, and a name raises `TypeError` here too. This panel's card is gold.

<a id="accessing-the-theme"></a>

`self.get_theme()` returns the theme the view renders with now, and never `None`.

## How Cards Follow the Theme { #automatic-theme-propagation }

The theme reaches the builders at two points:

- **While the view builds.** [`build_ui()`](../api/views.md#build_ui), [`on_load()`](../api/views.md#on_load),
  [`on_state_changed()`](../api/views.md#on_state_changed), a wizard step's or a tab's builder, a paginator's
  formatter, and the leaderboard's page build run inside the view's theme.
- **Each time the view is drawn.** At every send, refresh, and navigation edit, the view gives every card its
  theme's accent and every separator its theme's spacing, as long as the builder was left to choose them. That
  holds wherever they were built: in a helper at module level, in pages made ahead, or under another theme.

![Diagram: where a view's theme comes from and where it reaches. get_theme() returns the theme= the view was built with, else its class's theme, else the default theme, else a bare fallback. While build_ui() runs, card() takes that theme's accent and divider() its spacing. When the panel is sent, refreshed, or navigated, the view sets the accent on every card and the spacing on every divider left to the theme, a card made at module level included. A card given color= green stays green.](../assets/guide/theming/reaches.svg)

| Builder | Takes | Left to the theme unless |
|---|---|---|
| `card()`, `stats_card()` | `accent_colour` | `color=` is given |
| `divider()`, `gap()` | `separator_spacing` | `large=` is given |

These builders also work outside a view, such as in a background job that edits a message. There they take the default
theme once your bot has set one with `set_default_theme()`, and are plain before that. They cannot see a panel's own
theme, so to match one, pass its color as `color=` and its spacing as `large=`.

A color or spacing given to the builder stays as given:

```python
import discord

self.add_item(card("## Online", color=discord.Colour.green()))  # green under every theme
```

<a id="theme-aware-patterns"></a>

### Reading the Theme Context { #reading-the-theme-context }

[`get_current_theme()`](../api/theming.md#get_current_theme) returns the theme while a view builds, at the places above, and `None` anywhere else. A
builder of your own reads the other styles through it:

```python
from cascadeui import card, get_current_theme


def status(ok):
    theme = get_current_theme()
    colour = theme.get_style("success_color" if ok else "danger_color") if theme else None
    return card("Online" if ok else "Down", color=colour)  # (1)!
```

1. A color passed to `card()` is the card's from then on, so this card keeps the color of the theme it was
   built under.

## Changing the Theme While a Panel Is Up { #dynamic-themes }

`get_theme()` is a hook. A view that overrides it to read state renders with whatever state says, and every
card and separator left to the theme follows on the next draw:

```python
from cascadeui import StatefulLayoutView, card, choice_row, divider
from cascadeui import get_theme as find_theme

THEMES = {"Default": "default", "Dark": "dark", "Light": "light"}


class Appearance(StatefulLayoutView):
    state_scope = "user"
    subscribed_actions = {"SCOPED_UPDATE"}  # (1)!

    def get_theme(self):
        return find_theme(self.scoped_state.get("theme", "default")) or super().get_theme()  # (2)!

    def build_ui(self):
        picked = self.scoped_state.get("theme", "default")
        self.clear_items()
        self.add_item(card(
            "## Appearance",
            divider(),
            choice_row(THEMES, selected=picked, on_select=self.pick),
        ))

    async def pick(self, interaction, value):
        await self.dispatch_scoped({"theme": value})  # (3)!
```

1. [`dispatch_scoped()`](../api/views.md#dispatch_scoped) sends [`SCOPED_UPDATE`](../api/actions.md#scoped_update). Listing it is what redraws the panel.
2. Read at every draw, from [`scoped_state`](../api/views.md#shared-properties): this person's entry, which comes
   with every view. A name no theme is registered under falls back to the class's theme or the default.
3. The redraw this write causes answers the click.

Kael picks Dark, and the panel redraws in one request with a purple card and Dark picked. Kael's next
`/appearance` opens dark as well, since the theme is kept in Kael's scoped state.

A view with a [`state_selector`](../api/views.md#state_selector) repaints on a theme change too: the library adds what `get_theme()` returns, its
name and its styles, to what the selector compares. A view that looks its theme up anywhere else gives the
library nothing to compare. [`subscribed_actions`](../api/views.md#shared-class-attributes) filters before the selector runs, so the view still has to
list the action that carries the change. `examples/v2_settings.py` switches the theme of a settings hub and
its screens this way.

The override is not called while the view is being constructed, so it may read what the subclass sets after
`super().__init__()`. A paginator, form, or menu that draws in its constructor draws under the class's theme
instead, or under none when the class overrides `get_theme()`, and its cards take the theme when the view is
sent. Code that calls `get_current_theme()` during that draw (a page callable, a menu hook) gets `None` for such
a class.

## V1 Embeds { #applying-a-theme-to-embeds }

`theme.apply_to_embed(embed)` sets an embed's color to `primary_color`, puts `header_emoji` before its title,
and sets `footer_text` as its footer when it has none:

```python
def build_embed(self):
    return self.get_theme().apply_to_embed(discord.Embed(title="Dashboard"))
```

A title that already starts with the emoji keeps the one, so an embed themed on every render carries it once.
Nothing re-colors an embed after it is built, so a V1 view themes its embed where it builds it.

## A Container of Your Own { #v2-container-theming }

`theme.apply_to_container(container)` sets a `discord.ui.Container`'s accent to the theme's `accent_colour`.
That color is the container's from then on, as `color=` is a card's. A container meant to follow the theme is
built with `card()`.

## Related

- [Layout Builders](components/layout-builders.md): `card()`, `stats_card()`, `divider()`, and `gap()`
- [Scoped State](state/scoped.md): where the example keeps a person's theme
- [Subscribers and Slots](state/subscribers-slots.md): `state_selector` and `subscribed_actions`
- [API: Theming](../api/theming.md): every name on this page
