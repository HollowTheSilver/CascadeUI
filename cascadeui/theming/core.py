# // ========================================( Modules )======================================== // #


from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Union

import discord
from discord import Color

from ..utils.guards import _refuse_misspelled_keys, coerce_colour, normalize_mapping

# // ========================================( Constants )======================================== // #


# Style keys whose value reaches a discord.py colour parameter. Coerced at
# construction so every reader of a theme colour sees one type.
_COLOUR_STYLE_KEYS = (
    "primary_color",
    "secondary_color",
    "success_color",
    "danger_color",
    "accent_colour",
)

_SEPARATOR_SPACINGS = ("small", "large")

# Every style key the library reads.
_READ_STYLE_KEYS = _COLOUR_STYLE_KEYS + ("separator_spacing", "header_emoji", "footer_text")

# // ========================================( Classes )======================================== // #


class Theme:
    """Defines styling for UI components.

    ``styles`` is a mapping, or a sequence of ``(key, value)`` pairs. It is
    copied, so the caller's mapping is never written to and two Themes never
    share one. The colour keys are coerced to ``discord.Colour``, an int
    included, since a V2 Container stores an int accent verbatim.
    """

    def __init__(
        self,
        name: str,
        styles: Optional[Union[Mapping[str, Any], Sequence[Tuple[str, Any]]]] = None,
    ) -> None:
        # The registry and set_default_theme() look a theme up by this name,
        # and a mapping passed first (the name left out) would otherwise build
        # a theme of default colours.
        if not isinstance(name, str):
            raise TypeError(
                f"Theme name must be a str; got {type(name).__name__}: {name!r:.60}\n"
                f"  Fix: Theme(name, styles), e.g. Theme('corporate', {{'primary_color': 0x5865F2}})."
            )
        if not name.strip():
            raise ValueError("Theme name must not be empty; the registry looks a theme up by it.")
        self.name = name
        owner = f"Theme {name!r}"
        # Copied: the defaults below are written into it, and normalize_mapping
        # returns a mapping as it was given.
        self.styles = (
            dict(normalize_mapping(styles, owner=owner, param="styles"))
            if styles is not None
            else {}
        )
        # Before the defaults, which only ever add read keys. Unchecked,
        # "accent_color" would stay as a key of the caller's own and the card
        # would show the default accent.
        _refuse_misspelled_keys(
            f"{owner} styles", self.styles, _READ_STYLE_KEYS, keep_suffixed=True
        )

        if "primary_color" not in self.styles:
            self.styles["primary_color"] = Color.blue()
        if "secondary_color" not in self.styles:
            self.styles["secondary_color"] = Color.light_grey()
        if "success_color" not in self.styles:
            self.styles["success_color"] = Color.green()
        if "danger_color" not in self.styles:
            self.styles["danger_color"] = Color.red()

        # V2 Container styling -- defaults derived from V1 colors
        if "accent_colour" not in self.styles:
            self.styles["accent_colour"] = self.styles.get("primary_color")
        if "separator_spacing" not in self.styles:
            self.styles["separator_spacing"] = "small"

        # After the defaults, so a derived accent is coerced too: discord.py
        # coerces an int for an embed but stores it verbatim on a Container.
        for key in _COLOUR_STYLE_KEYS:
            if key in self.styles:
                self.styles[key] = coerce_colour(
                    self.styles[key], owner=owner, param=f"styles[{key!r}]"
                )

        # divider() and gap() read "large" exactly, so any other value would
        # render small with nothing raised.
        spacing = self.styles["separator_spacing"]
        if not isinstance(spacing, str):
            raise TypeError(
                f"{owner} styles['separator_spacing'] must be 'small' or 'large'; "
                f"got {type(spacing).__name__}: {spacing!r:.60}"
            )
        if spacing not in _SEPARATOR_SPACINGS:
            raise ValueError(
                f"{owner} styles['separator_spacing'] must be 'small' or 'large'; got {spacing!r}"
            )

    def get_style(self, key: str, default: Any = None) -> Any:
        """Get a style value from the theme."""
        return self.styles.get(key, default)

    def apply_to_embed(self, embed: discord.Embed) -> discord.Embed:
        """Apply theme styling to an embed.

        Sets the colour to ``primary_color``, prefixes the title with
        ``header_emoji`` unless it already starts with it (so an embed themed
        on every render carries the emoji once), and sets ``footer_text`` when
        the embed has no footer.
        """
        embed.color = self.get_style("primary_color")

        header_emoji = self.get_style("header_emoji")
        if header_emoji and embed.title and not embed.title.startswith(f"{header_emoji} "):
            embed.title = f"{header_emoji} {embed.title}"

        footer_text = self.get_style("footer_text")
        if footer_text and not embed.footer:
            embed.set_footer(text=footer_text)

        return embed

    def apply_to_container(self, container) -> Any:
        """Apply theme accent colour to a V2 Container.

        Sets the Container's ``accent_colour`` from the theme's
        ``accent_colour`` style. Returns the container for chaining.
        """
        accent = self.get_style("accent_colour")
        if accent is not None:
            container.accent_colour = accent
        return container


# Global theme registry
_themes: Dict[str, Theme] = {}
_default_theme: Optional[Theme] = None


def register_theme(theme: Theme) -> None:
    """Register a theme in the global registry under its name.

    A theme registered under the current default's name becomes the default
    too, so re-registering ``"default"`` with new colours restyles every view
    that sets no theme.

    Raises:
        TypeError: ``theme`` is not a ``Theme`` (a name passed where the
            object belongs, for one).
    """
    global _default_theme
    if not isinstance(theme, Theme):
        raise TypeError(
            f"register_theme() takes a Theme; got {type(theme).__name__}: {theme!r:.60}\n"
            f"  Fix: register_theme(Theme(name, styles)); a name is what "
            f"set_default_theme() and get_theme() take."
        )
    _themes[theme.name] = theme
    if _default_theme is not None and _default_theme.name == theme.name:
        _default_theme = theme


def get_theme(name: str) -> Optional[Theme]:
    """Get a theme from the registry."""
    return _themes.get(name)


def set_default_theme(theme: Union[str, Theme]) -> bool:
    """Set the default theme used when no per-view theme is specified.

    Takes a registered theme's name, or a ``Theme``, which is registered
    under its name first. Returns ``True``.

    Raises:
        ValueError: No theme of that name is registered.
        TypeError: ``theme`` is neither a str nor a ``Theme``.
    """
    global _default_theme
    if isinstance(theme, Theme):
        register_theme(theme)
        _default_theme = theme
        return True
    if not isinstance(theme, str):
        raise TypeError(
            f"set_default_theme() takes a theme's name or a Theme; "
            f"got {type(theme).__name__}: {theme!r:.60}"
        )
    if theme not in _themes:
        registered = ", ".join(repr(name) for name in sorted(_themes)) or "none"
        raise ValueError(
            f"set_default_theme(): no theme named {theme!r} is registered "
            f"(registered: {registered}).\n"
            f"  Fix: register_theme() it first, or pass the Theme itself."
        )
    _default_theme = _themes[theme]
    return True


def get_default_theme() -> Optional[Theme]:
    """Get the default theme."""
    return _default_theme
