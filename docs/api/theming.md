# API: Theming

Every name here is importable from `cascadeui`. The [Theming guide](../guide/theming.md) shows them working
together.

## `Theme(name, styles=None)` { #theme }

A named set of styles a view renders with.

- `name` (str): the name the registry keeps it under. Must be non-empty.
- `styles` (mapping or `(key, value)` pairs, optional): the styles to set. It is copied, so the caller's mapping
  is never written to, and a style left out takes its default.

Raises `TypeError` for:

- a `name` that is not a str
- `styles` that are not a mapping or pairs (even when falsy)
- a color that is not a `discord.Colour`, an int, or `None` (no color)
- a `separator_spacing` that is not a str
- a style key a letter or two off one the library reads (`"accent_color"`, naming `"accent_colour"`)

Raises `ValueError` for:

- an empty name
- a color int outside `0x000000` to `0xFFFFFF`
- a `separator_spacing` other than `"small"` or `"large"`
- pairs that repeat a key

Each message names the theme and the style.

### Default Style Properties { #default-style-properties }

| Style | Default |
|---|---|
| `primary_color` | `Colour.blue()` |
| `secondary_color` | `Colour.light_grey()` |
| `success_color` | `Colour.green()` |
| `danger_color` | `Colour.red()` |
| `accent_colour` | the theme's `primary_color` |
| `separator_spacing` | `"small"` |

`header_emoji`, `footer_text`, and custom keys have no default. An int given for one of the five colors
is stored as a `discord.Colour`, so `get_style()` returns the `Colour`: compare its `.value` with the int that
was given. [Style Properties](../guide/theming.md#style-properties) says what reads each one.

### Instance Attributes { #instance-attributes }

- `name` (str): the theme's name
- `styles` (dict): every style, defaults included

<a id="methods"></a><a id="get_stylekey-defaultnone"></a>

### `get_style(key, default=None)` { #get_style }

Returns the style named `key`, or `default` when the theme has none.

<a id="apply_to_embedembed"></a>

### `apply_to_embed(embed)` { #apply_to_embed }

Sets `embed.color` to `primary_color`, puts `header_emoji` and a space before `embed.title` when both are set
and the title does not start with them already, and sets `footer_text` as the footer when it is set and the
embed has none. Returns the embed.

<a id="apply_to_containercontainer"></a>

### `apply_to_container(container)` { #apply_to_container }

Sets the container's `accent_colour` to the theme's `accent_colour` and returns the container. The color is
the container's from then on (see [A Container of Your Own](../guide/theming.md#v2-container-theming)).

---

## Functions { #functions }

<a id="register_themetheme"></a>

### `register_theme(theme)` { #register_theme }

Registers `theme` under its name, replacing a theme registered under that name. A theme registered under the
default theme's name becomes the default. Raises `TypeError` for anything that is not a `Theme`.

<a id="get_themename"></a>

### `get_theme(name)` { #get_theme }

Returns the theme registered under `name`, or `None`. This is the registry's lookup. A view's
[`get_theme()`](views.md#get_theme) returns the theme that view renders with.

<a id="set_default_themename"></a>

### `set_default_theme(theme)` { #set_default_theme }

Makes a theme the default, which a view with no theme of its own renders with. Takes a registered theme's name,
or a `Theme`, which is registered first. Returns `True`. Raises `ValueError` for a name no theme is registered
under, naming the ones that are, and `TypeError` for anything that is neither a str nor a `Theme`.

### `get_default_theme()` { #get_default_theme }

Returns the default theme, or `None` when none is set.

### `get_current_theme()` { #get_current_theme }

Returns the theme of the view building now: inside `build_ui()`, `on_load()`, `on_state_changed()`, a wizard
step's or a tab's builder, a paginator's formatter, and the leaderboard's page build. Returns `None` anywhere else, and inside a
`from_data()` formatter of a class that overrides `get_theme()`, which runs before the view exists.
`card()` and `stats_card()` take their accent from it, and `divider()` and `gap()` their spacing. Outside a build they
take the default theme's, once the bot has set one (see
[How Cards Follow the Theme](../guide/theming.md#automatic-theme-propagation)).

---

## Built-in Themes { #built-in-themes }

All three are registered on import, and `default` is the default.

| Name | Import | Primary and accent | Secondary | Success | Danger | Header emoji |
|---|---|---|---|---|---|---|
| `default` | `default_theme` | blue `0x3498DB` | light grey `0x979C9F` | green `0x2ECC71` | red `0xE74C3C` | none |
| `dark` | `dark_theme` | purple `0x9B59B6` | dark grey `0x607D8B` | blue `0x3498DB` | orange `0xE67E22` | moon |
| `light` | `light_theme` | gold `0xF1C40F` | light grey `0x979C9F` | green `0x2ECC71` | orange `0xE67E22` | sun |

The name is what `get_theme()` and `set_default_theme()` take, and the import is the `Theme` a view's `theme=` or
class attribute takes.
