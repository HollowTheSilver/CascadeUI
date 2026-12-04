# // ========================================( Modules )======================================== // #


import re

# // ========================================( Functions )======================================== // #


def slugify(text: str) -> str:
    """Convert a display string to a safe ``custom_id`` fragment.

    Lowercases the text and replaces non-alphanumeric runs with a single
    underscore.  Useful for building deterministic ``custom_id`` values
    from user-facing labels in persistent views. Only ASCII letters and
    digits are kept, so text in another script, or emoji alone, gives
    ``""``; an id built from such a name needs another source::

        from cascadeui import slugify

        custom_id = f"roles:{slugify(category)}:{slugify(role_name)}"

    Raises ``TypeError`` for anything but a str.
    """
    if not isinstance(text, str):
        raise TypeError(f"slugify() takes a str, got {type(text).__name__} {text!r}")
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


# A custom Discord emoji token: ``<:name:id>`` or animated ``<a:name:id>``, its id
# 13 to 20 digits as discord.py's PartialEmoji.from_str reads it (a shorter id is
# sent as a name, and Discord refuses it).
_CUSTOM_EMOJI_RE = re.compile(r"^<a?:[A-Za-z0-9_]+:[0-9]{13,20}>$")

# Codepoint blocks holding the bulk of unicode emoji; a heuristic, not a Unicode
# classifier. ZWJ sequences, skin tones, and flags match through their base
# pictographs.
_EMOJI_CHAR_RE = re.compile(
    "["
    "\U0001f000-\U0001faff"  # emoji, pictographs, symbols & pictographs extended
    "\U00002600-\U000027bf"  # misc symbols + dingbats
    "\U00002b00-\U00002bff"  # misc symbols and arrows
    "\U00002190-\U000021ff"  # arrows
    "\U00002300-\U000023ff"  # misc technical
    "\U000025a0-\U000025ff"  # geometric shapes
    "]"
)


def is_emoji(text: str) -> bool:
    """Heuristic check for a single emoji or a custom Discord emoji token.

    Returns ``True`` for a unicode emoji (including ZWJ, skin-tone, and flag
    sequences) or a custom Discord token (``<:name:id>`` / ``<a:name:id>``,
    its id 13 to 20 digits as discord.py reads one). Returns ``False`` for
    plain text, shortcodes (``:trophy:``), a token whose id is shorter,
    bare ASCII, and empty input. Some symbols in the emoji blocks, such as
    an arrow, answer ``True`` while Discord refuses them as a button's emoji.

    Discord has no native emoji input, so a modal text field is the usual way
    to accept an arbitrary emoji; the ``emoji()`` validator in
    :mod:`cascadeui.validation` gates that field. The match covers the main
    emoji unicode ranges plus the custom-token shape rather than a
    Unicode-perfect classifier, which keeps it dependency-free::

        from cascadeui import is_emoji

        is_emoji("\U0001f3c6")        # True  (a unicode emoji)
        is_emoji("<:custom:1234567890123456789>")  # True  (a custom server emoji)
        is_emoji(":trophy:")          # False (a shortcode, not an emoji)

    ``None`` counts as empty input. Raises ``TypeError`` for anything else
    that is not a str.
    """
    if text is None:
        return False
    if not isinstance(text, str):
        raise TypeError(f"is_emoji() takes a str, got {type(text).__name__} {text!r}")
    text = text.strip()
    if not text:
        return False
    if _CUSTOM_EMOJI_RE.match(text):
        return True
    # Prose and shortcodes carry ASCII letters; an emoji string does not.
    if any(c.isascii() and c.isalpha() for c in text):
        return False
    return bool(_EMOJI_CHAR_RE.search(text))
