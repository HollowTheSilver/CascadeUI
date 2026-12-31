# // ========================================( Modules )======================================== // #


import asyncio
import contextlib
import inspect
import logging
import math
from fractions import Fraction
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    ClassVar,
    Dict,
    Iterable,
    List,
    Literal,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
    Union,
)

import discord
from discord.components import MediaGalleryItem
from discord.enums import SeparatorSpacing
from discord.ui import (
    ActionRow,
    Container,
    File,
    MediaGallery,
    Section,
    Separator,
    TextDisplay,
    Thumbnail,
)
from discord.utils import MISSING

from ...theming.context import _builder_theme
from ...utils.deprecation import _in_library, take_renamed_keyword
from ...utils.guards import (
    _ACTION_ROW_MAX_ITEMS,
    _ATTACHMENT_SCHEME,
    _CUSTOM_ID_MAX_CHARS,
    _MEDIA_GALLERY_MAX_ITEMS,
    _OPTION_TEXT_MAX_CHARS,
    _TEXTDISPLAY_MAX_CHARS,
    _UNSET,
    _as_frame_items,
    _called_too_soon,
    _check_button_label,
    _check_custom_id_length,
    _check_emoji,
    _class_declarations,
    _is_blank,
    _items_of,
    _pairs_in_order,
    _require_callable,
    _require_custom_id,
    _require_int,
    _require_nonempty_str,
    coerce_colour,
    normalize_mapping,
)
from ...utils.hooks import (
    _check_hook_override,
    accepts_second_positional,
    await_maybe,
    can_accept_positional,
    is_async_callable,
)
from ...utils.overrides import check_private_names
from ...utils.responses import trailing_ack
from .._fields import _quoted
from ..base import (
    StatefulButton,
    StatefulSelect,
    _answer_buttons,
    _change_own_face,
    _check_button_styles,
    _default_emoji,
    _describe_callback,
    _drop_refused_choice,
    _pager_buttons,
    _require_bool,
    refuse_wrong_arity,
    require_url,
    require_value_callback,
    run_unless_repeat,
)
from ..types import (
    MAX_COMPONENT_ID,
    MAX_MESSAGE_COMPONENTS,
    MAX_SELECT_OPTIONS,
    EmojiInput,
    MediaInput,
)

if TYPE_CHECKING:
    from ...views._common import RenderOutcome

logger = logging.getLogger(__name__)


def _stamp_custom_id(base: Optional[str], suffix: str) -> Optional[str]:
    """Suffix a caller's base ``custom_id``, rejecting an oversized result.

    The builders compose these ids rather than passing the caller's string
    through, so the length of what ships is the library's to answer for: a
    base well inside the cap can be pushed past it by a suffix the caller
    never sees. Raising here names the base; the alternative surfaces as an
    HTTP 400 with no component named.
    """
    if base is None:
        return None
    composed = f"{base}_{suffix}"
    if len(composed) > _CUSTOM_ID_MAX_CHARS:
        raise ValueError(
            f"custom_id {composed!r} is {len(composed)} characters, over "
            f"Discord's {_CUSTOM_ID_MAX_CHARS}-character cap. The builder "
            f"appends {'_' + suffix!r} to the base custom_id.\n"
            f"  Fix: shorten custom_id to at most "
            f"{_CUSTOM_ID_MAX_CHARS - len(suffix) - 1} characters."
        )
    return composed


def _check_composed_ids(owner: str, custom_ids, fix: str) -> None:
    """Refuse an id a composite builds from its caller's ``key`` past Discord's cap.

    discord.py stores an id unchecked, so without this check a V1 view would
    send the long id and Discord would refuse the send with HTTP 400 naming no
    component, and a V2 view's placement check would refuse it at send naming
    the id, not the ``key``.
    """
    for custom_id in custom_ids:
        if len(custom_id) > _CUSTOM_ID_MAX_CHARS:
            raise ValueError(
                f"{owner}: custom_id {custom_id!r} is {len(custom_id)} characters, over "
                f"Discord's {_CUSTOM_ID_MAX_CHARS}-character cap.\n  Fix: {fix}."
            )


# choice_row()'s id when its caller gave none.
_CHOICE_ID = "choice"


def _composed(item, entry, *, named: bool = True):
    """Mark ``item``, built for ``entry``, as carrying a custom_id composed from its position.

    A persistent view keeps the composed id, since its ids must survive a
    restart. Any other CascadeUI view re-derives it from what the item does,
    like an auto-generated id, so a click sent from a render that has since
    changed cannot land on the option that took its place. The id as composed
    is kept as ``_cascadeui_written_id``, which ``cascadeui.testing.click()``
    and ``pick()`` find a control by. An ``entry`` with no ``key`` is known by
    its place alone, which a click from another page's row shares, so the
    view checks what such a click's own message shows there. A ``custom_id``
    the caller gave (``named``) says the control does the same on every page,
    so its id counts none.
    """
    item._cascadeui_composed_id = True
    item._cascadeui_named = named and item._provided_custom_id
    item._cascadeui_known_by_place = entry is not None and entry.key is None
    if item._provided_custom_id:
        item._cascadeui_written_id = item.custom_id
    return item


def _require_sync_result(value, owner: str, param: str):
    """Reject an awaitable returned where a rendered value was wanted.

    The constructor rejects a coroutine function, but that predicate only
    recognises the object as one: an instance whose ``__call__`` is async
    passes it and returns a coroutine anyway. Rendering is synchronous, so
    there is nothing to await it with, and the two consumers fail far apart.
    A revealed coroutine reaches ``add_item`` and raises ``expected Item not
    coroutine`` on the caller's own line, which is loud but unnamed. A
    summary coroutine is truthy, so it becomes a ``TextDisplay`` body, clears
    the placement validator (which skips non-string content deliberately),
    and surfaces as a JSON serialization error at HTTP send, naming neither
    the parameter nor the class.

    The coroutine is closed before raising so it does not also emit a
    "never awaited" warning from the collector.
    """
    if inspect.isawaitable(value):
        value.close()
        raise TypeError(
            f"{owner}: {param} must be synchronous; it returned "
            f"{type(value).__name__}.\n"
            f"  Fix: load async data in the host's on_load() and have {param} "
            f"read the result."
        )
    return value


def _check_label_pair(labels, builder: str) -> None:
    """Reject a toggle's ``labels`` that is not an on/off pair of strings.

    Both labels are read by index, so a one-item sequence raises
    ``IndexError`` from inside the builder. A bare string is worse: it
    indexes without complaint and the button renders single characters,
    which no exception ever reports. ``cycle_button`` already rejects a
    label list that does not match its values; this is the same check for
    the fixed pair the toggles take.
    """
    message = (
        f"{builder}: labels must be a two-item sequence of "
        f"(active, inactive) strings, got {labels!r}"
    )
    if isinstance(labels, str) or not isinstance(labels, (tuple, list)):
        raise TypeError(message)
    if len(labels) != 2:
        raise ValueError(message)
    if not all(isinstance(label, str) for label in labels):
        raise TypeError(
            f"{builder}: both labels must be strings, got "
            f"({', '.join(type(label).__name__ for label in labels)})"
        )
    for index, label in enumerate(labels):
        _check_button_label(f"{builder}: labels[{index}]", label)


def _with_id(component, component_id: Optional[int], builder: str):
    """Stamp a caller-supplied ``id`` onto the component a builder returns.

    ``id`` is Discord's per-component integer, unique within a message and
    assigned sequentially from 1 for anything that omits it. It is unrelated
    to ``custom_id``: every component carries one, including the display-only
    types that have no ``custom_id`` at all.

    ``id`` is a plain attribute on every component type the builders
    return, so it is assigned after construction rather than threaded
    through each constructor.

    Validation lives here because discord.py performs none: a string, a
    float, or a negative reaches the payload untouched and returns an opaque
    HTTP 400. Zero is rejected rather than passed through, since Discord
    reads it as absent and assigns a number the caller did not choose.
    """
    if component_id is None:
        return component
    if isinstance(component_id, bool) or not isinstance(component_id, int):
        raise TypeError(
            f"{builder}(id=...) must be an int, got "
            f"{type(component_id).__name__}: {component_id!r}\n"
            f"  Fix: pass an int between 1 and {MAX_COMPONENT_ID}, or omit id= "
            f"and let Discord assign one."
        )
    if not 1 <= component_id <= MAX_COMPONENT_ID:
        raise ValueError(
            f"{builder}(id={component_id}) is outside Discord's range "
            f"(1 to {MAX_COMPONENT_ID}).\n"
            f"  Discord reads 0 as absent and rejects the rest with HTTP 400.\n"
            f"  Fix: pass an id in range, or omit id= to have Discord assign one."
        )
    component.id = component_id
    return component


def _require_text(value: str, builder: str, param: str) -> str:
    """Reject a caller-formatted string that would ship an empty TextDisplay.

    Discord requires non-empty ``content`` and rejects the whole payload, so
    one blank line takes down every component beside it. The condition is
    data-triggered: a formatter renders nine entries and fails on the tenth
    whose optional fields all happen to be absent. Naming the builder and the
    parameter points at the formatter; the pre-flight validator that
    backstops this can only name the primitive.
    """
    if not value or _is_blank(value):
        raise ValueError(
            f"{builder}: {param} is empty or only whitespace. Discord rejects a TextDisplay "
            f"with no content, and the whole message fails with it.\n"
            f"  Fix: pass a non-empty string, or skip the component when the "
            f"formatter has nothing to render."
        )
    return value


def _media_ref_url(ref) -> Optional[str]:
    """The URL string a resolved media reference carries, or ``None``.

    A resolved reference is either the URL string itself or an
    ``UnfurledMediaItem`` wrapping one. discord.py stores the item's
    ``url`` unvalidated, so a non-string reads as carrying no URL.
    """
    if isinstance(ref, discord.UnfurledMediaItem):
        ref = ref.url
    return ref if isinstance(ref, str) else None


def _resolve_media_ref(
    value: MediaInput, *, owner: str, param: str
) -> Union[str, discord.UnfurledMediaItem]:
    """Resolve a ``MediaInput`` to the reference Discord's API consumes.

    Strings and ``UnfurledMediaItem`` instances pass through unchanged. A
    :class:`discord.File` resolves to its ``.uri`` (the
    ``"attachment://<filename>"`` reference built from the normalized
    filename). The builder emits only the reference string; the bytes
    travel separately through ``view.send(files=[...])``. Any other object
    with a string ``.url`` (a :class:`discord.Asset` such as
    ``member.display_avatar``) resolves to that URL; anything else raises
    ``TypeError``.

    Only the reference is resolved here. A File's ``description`` and
    ``spoiler`` reach the item through ``_file_extras``, which each media
    builder calls beside this.

    Resolution only; ``_coerce_media_ref`` layers the empty-reference
    check on top. The leaderboard's optional ``banner=`` resolves through
    this function directly, maps an empty reference to absence, and
    carries a File banner's description and spoiler into its gallery itself.
    """
    if isinstance(value, discord.File):
        return value.uri
    if isinstance(value, (str, discord.UnfurledMediaItem)):
        return value
    # After the UnfurledMediaItem check: that type has a ``.url`` too, and
    # reading it would drop the item's other fields.
    url = getattr(value, "url", None)
    if isinstance(url, str):
        return url
    raise TypeError(
        f"{owner} {param} must be a URL string, a discord.File, or an object "
        f"with a string .url attribute (e.g. discord.Asset); got "
        f"{type(value).__name__}: {value!r}"
    )


def _file_extras(value, description: Optional[str], spoiler) -> Tuple[Optional[str], Any]:
    """The description and spoiler a media item drawn from *value* takes.

    An argument given wins. Left out (``None``), a :class:`discord.File`
    gives its own, as its upload carries them: the attachment's description
    and its ``SPOILER_`` name. Any other reference gives none; a spoiler left
    as ``None`` reads as ``False`` where discord.py builds the item.
    """
    if isinstance(value, discord.File):
        if description is None:
            description = value.description
        if spoiler is None:
            spoiler = value.spoiler
    return description, spoiler


def _coerce_media_ref(
    value: MediaInput, *, owner: str, param: str
) -> Union[str, discord.UnfurledMediaItem]:
    """Resolve a ``MediaInput``, rejecting a reference with no URL.

    The text builders reject an empty string at construction, and a media
    reference needs the same check: discord.py stores the URL unvalidated,
    so an empty one would ship and fail as an HTTP 400 at send, carrying
    Discord's numeric component path and naming neither the builder nor
    the parameter. Whitespace-only is rejected along with empty because a
    URL is machine-consumed: no reading of Discord's contract can resolve
    it, unlike an unusual scheme, which passes untouched.
    """
    resolved = _resolve_media_ref(value, owner=owner, param=param)
    url = _media_ref_url(resolved)
    if url is not None and not url.strip():
        raise ValueError(
            f"{owner}: {param} is empty. Discord cannot resolve a media item "
            f"with no URL, and the whole message fails with it.\n"
            f"  Fix: pass a non-empty URL or attachment:// reference, or skip "
            f"the component when there is no media to show."
        )
    return resolved


# Regional indicator emoji for alpha axis preset (🇦 through 🇿, 26 glyphs).
_ALPHA_LABELS = [chr(0x1F1E6 + i) for i in range(26)]

# Keycap emoji for numeric axis preset (1️⃣ through 🔟, 10 glyphs). No
# single-glyph keycap exists beyond 10; callers needing 11+ rows/cols must
# supply a custom Sequence[str].
_NUMERIC_LABELS = [f"{d}\ufe0f\u20e3" for d in "123456789"] + ["\U0001f51f"]

# Default fill / corner glyph: black large square. Matches the visual weight
# of most emoji cells and provides a clean default for pure play-area grids.
_DEFAULT_FILL = "\u2b1b"


def _is_regional_indicator(char: str) -> bool:
    return len(char) == 1 and 0x1F1E6 <= ord(char) <= 0x1F1FF


# // ========================================( Cards )======================================== // #


def card(
    *children,
    color: Optional[Union[discord.Colour, int]] = None,
    spoiler: bool = False,
    id: Optional[int] = None,
) -> Container:
    """Build a themed Container from children.

    The most common V2 pattern: a Container wrapping a heading, body
    content, and interactive components. Strings are automatically
    wrapped in ``TextDisplay``, so you can mix raw text and V2
    components freely.

    Args:
        *children: V2 components or strings. Strings are wrapped in
            ``TextDisplay`` automatically. Typical first child is a
            heading string: ``"## Server Info"``.
        color: Container accent colour. Accepts ``discord.Colour``
            or a raw int. When ``None`` and called inside a view's
            ``build_ui()``, the active theme's ``accent_colour`` is
            used automatically. Outside a view it is the default
            theme's, once the bot has set one.
        spoiler: Whether the container should be hidden behind a
            spoiler.

    Returns:
        A ``Container`` ready to be added to a ``StatefulLayoutView``.

    Raises:
        ValueError: If a child is a ``Container`` (including ``alert()``,
            ``card()``, and ``stats_card()`` returns). Discord forbids a
            Container inside a Container, so no tree holding the result
            could ever send; place the child as a sibling instead.

    Example::

        card(
            "## Server Info",
            key_value({"Members": 42, "Roles": 5}),
            color=discord.Color.green(),
        )
    """
    for index, child in enumerate(children):
        # Refused here, while this call is still in the traceback; at send
        # the placement validator could only name a Container index.
        if isinstance(child, Container):
            raise ValueError(
                f"card: child {index} is a Container ({type(child).__name__}), "
                f"and Discord forbids a Container inside a Container. alert(), "
                f"card(), and stats_card() all build Containers.\n"
                f"  Fix: place it as a sibling of the card (its own add_item "
                f"call or page entry), not as a card child."
            )
    color = coerce_colour(color, owner="card", param="color")
    theme_managed = color is None
    if theme_managed:
        theme = _builder_theme()
        if theme:
            color = theme.get_style("accent_colour")
    items = [
        TextDisplay(_require_text(c, "card", "a string child")) if isinstance(c, str) else c
        for c in children
    ]
    container = Container(
        *items,
        accent_colour=color,
        spoiler=spoiler,
    )
    # No explicit color means the accent stays theme-managed: the view's
    # render seams re-resolve it against the live theme, so the card is
    # themed no matter where it was built and follows runtime theme
    # changes. An explicit color is never marked and never touched.
    container._cascadeui_theme_accent = theme_managed
    return _with_id(
        container,
        id,
        "card",
    )


def _builder_items(content: Any, owner: str) -> list:
    """A V2 tab or wizard step builder's return as the components it shows.

    Text alone is a ``card()`` in the theme's accent, as a paginator's text
    page is, and blank text is nothing, as ``None`` is. Anything else reads as
    :func:`_as_frame_items` reads it, so text inside a list stays a plain
    ``TextDisplay``.
    """
    if isinstance(content, str):
        return [] if _is_blank(content) else [card(content)]
    return _as_frame_items(content, owner, "builder")


def _card_from(source: Container, *children) -> Optional[Container]:
    """A card of ``children`` styled as ``source``, or ``None`` when ``source`` is not a plain Container.

    A pattern that adds its own items to a card the caller built copies the
    card instead of changing it, since the caller may return the same card on
    every build. Only a plain ``Container`` (what ``card()`` builds) is
    copied: a subclass may check clicks on its children through its own
    ``interaction_check``, which a plain copy would not carry. The copy keeps
    the source's accent, spoiler, ``id``, and whether the theme manages the
    accent.
    """
    if type(source) is not Container:
        return None
    copy = card(*children, spoiler=source.spoiler, id=source.id)
    copy.accent_color = source.accent_color
    copy._cascadeui_theme_accent = getattr(source, "_cascadeui_theme_accent", False)
    return copy


def _composable(container: Container) -> bool:
    """Whether a header card may give its children to the card below it.

    Only a ``card()`` in the theme's accent, with no spoiler or ``id``: one
    the caller built with ``discord.ui.Container`` or gave a colour keeps
    its own place, as plain discord.py draws it.
    """
    return (
        getattr(container, "_cascadeui_theme_accent", False)
        and not container.spoiler
        and container.id is None
    )


def _join_plan(head: Optional[Container], items: list, tail: tuple = ()) -> Optional[tuple]:
    """How ``head``'s children, ``items``, and ``tail`` would join into one card, or ``None``.

    Returns ``(source, children)``: the card that lends its look (``None``
    for a new card in the theme's accent) and the joined card's children.
    It builds nothing that adopts an item, so a caller can count the joined
    card against the message's components before choosing it.

    ``items`` of one plain Container keep that card's look and give their
    children; ``items`` holding no Container join ``head``'s card, or a new card
    in the theme's accent when there is no head. A divider separates the head
    from the items. A Container subclass, or a Container beside other items,
    returns ``None``: Discord refuses a card inside a card, and joining cards
    the caller kept apart would merge them. So does a join that would take
    apart a head the caller built (see :func:`_composable`) or hide what
    joins a spoiler card.
    """
    if head is not None and type(head) is not Container:
        return None
    above = []
    if head is not None:
        above = [*head.children, divider()] if items else list(head.children)
    if len(items) == 1 and isinstance(items[0], Container):
        source = items[0]
        if type(source) is not Container:
            return None
        if head is not None and not _composable(head):
            return None
        if source.spoiler and (head is not None or tail):
            return None
        return source, [*above, *source.children, *tail]
    if any(isinstance(item, Container) for item in items):
        return None
    if head is not None:
        if head.spoiler and (items or tail):
            return None
        return head, [*above, *items, *tail]
    return None, [*items, *tail]


def _built_join(plan: tuple) -> Container:
    """The card a :func:`_join_plan` describes."""
    source, children = plan
    return card(*children) if source is None else _card_from(source, *children)


# // ========================================( Sections )======================================== // #


def action_section(
    text: str,
    *,
    label: str,
    callback: Callable,
    style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    emoji: EmojiInput = None,
    custom_id: Optional[str] = None,
    disabled: bool = False,
    allow_double_click: bool = False,
    owner_only: bool = False,
    id: Optional[int] = None,
) -> Section:
    """Build a Section with a StatefulButton accessory.

    Renders V2's signature pattern, text and an action button on the same
    line, as a one-liner instead of 5+ lines.

    Args:
        text: Display text for the section (supports markdown).
        label: Button label.
        callback: Callback ``(interaction) -> None``, sync or async.
        style: Button style (default: secondary).
        emoji: Optional button emoji.
        disabled: Render the accessory button greyed out and
            non-interactive (default: ``False``). Use for a card-embedded
            action that is not yet available (an incomplete form, a no-op
            transition) instead of accepting the click and rejecting it.
        allow_double_click: Run every click, the second of a double-click
            included, which is dropped by default (see ``StatefulButton``).
        owner_only: Only the view's owner may click the button; anyone else
            gets ``on_unauthorized()`` (see ``StatefulButton``).

    Returns:
        A ``Section`` with a ``TextDisplay`` and ``StatefulButton`` accessory.

    Raises:
        TypeError: ``callback`` cannot be called with ``(interaction)``
            alone (this button passes no second value),
            ``allow_double_click`` or ``owner_only`` is not a bool, or
            ``custom_id`` is not a str.

    Example::

        action_section(
            "View and manage active bot modules",
            label="Modules",
            callback=self._go_to_modules,
            style=discord.ButtonStyle.primary,
        )
    """
    _check_button_styles("action_section", style=style)
    _require_bool("action_section", "allow_double_click", allow_double_click)
    _require_bool("action_section", "owner_only", owner_only)
    button_kwargs = {
        "label": label,
        "style": style,
        "emoji": emoji,
        "callback": callback,
        "disabled": disabled,
        "allow_double_click": allow_double_click,
        "owner_only": owner_only,
    }
    _check_custom_id_length(custom_id, "action_section")
    if custom_id is not None:
        button_kwargs["custom_id"] = custom_id
    return _with_id(
        Section(
            TextDisplay(_require_text(text, "action_section", "text")),
            accessory=StatefulButton(**button_kwargs),
        ),
        id,
        "action_section",
    )


def toggle_section(
    text: str,
    *,
    active: bool,
    on_toggle: Callable = _UNSET,
    labels: Tuple[str, str] = ("Enabled", "Disabled"),
    emoji: EmojiInput = None,
    custom_id: Optional[str] = None,
    disabled: bool = False,
    id: Optional[int] = None,
    callback: Callable = _UNSET,
) -> Section:
    """Build a Section with a green/red toggle button accessory.

    Auto-selects emoji, label, and button style based on the ``active``
    boolean. Common for settings panels and module toggles.

    Args:
        text: Display text (supports markdown). Does NOT auto-add an
            emoji prefix -- include your own if desired.
        active: Current toggle state. ``True`` renders a green
            "Enabled" button, ``False`` renders a red "Disabled" button.
        on_toggle: Async callback ``(interaction) -> None``, or
            ``(interaction, active) -> None`` to receive the state the
            click asks for (the flip of the rendered ``active``), the
            keyword ``toggle_button`` takes. ``callback=`` is its old name,
            deprecated since 4.3.0.
        labels: ``(active_label, inactive_label)`` tuple. Defaults to
            ``("Enabled", "Disabled")``.
        disabled: Render the toggle button greyed out and non-interactive
            (default: ``False``). Use when the toggle is locked by another
            condition (a parent setting that gates it).

    Returns:
        A ``Section`` with toggle button accessory.

    Raises:
        TypeError: ``on_toggle`` is missing, is given beside
            ``callback=``, or can accept neither ``(interaction)`` nor
            ``(interaction, active)``; ``labels`` is a str or not a
            sequence; or ``custom_id`` is not a str.
        ValueError: ``labels`` does not hold exactly two strings.

    Example::

        toggle_section(
            "\u2705 **Moderation**",
            active=True,
            on_toggle=self._toggle_moderation,
        )
    """
    callback = take_renamed_keyword(
        "toggle_section", "on_toggle", on_toggle, "callback", callback, since="4.3.0"
    )
    _check_label_pair(labels, "toggle_section")
    # Either arity: the host passes active= in and keeps the state, so a callback
    # can flip it without being handed the value. toggle_button and cycle_button
    # keep it on the button, so their callbacks must take the value.
    wants_state = accepts_second_positional(callback)
    refuse_wrong_arity(
        callback,
        2 if wants_state else 1,
        lambda: f"toggle_section: on_toggle {_describe_callback(callback)} cannot be "
        f"called with (interaction) or (interaction, active).\n"
        f"  Fix: accept (interaction), or (interaction, active) to receive "
        f"the new state.",
        where="toggle_section: on_toggle",
    )
    requested = not active

    async def button_callback(interaction):
        # A second click of one double-click would flip the setting back.
        args = (interaction, requested) if wants_state else (interaction,)
        await run_unless_repeat(button, lambda: await_maybe(callback(*args)))

    button_kwargs = {
        "label": labels[0] if active else labels[1],
        "style": discord.ButtonStyle.success if active else discord.ButtonStyle.danger,
        "emoji": emoji,
        "callback": button_callback,
        "disabled": disabled,
    }
    _check_custom_id_length(custom_id, "toggle_section")
    if custom_id is not None:
        button_kwargs["custom_id"] = custom_id
    button = StatefulButton(**button_kwargs)
    return _with_id(
        Section(
            TextDisplay(_require_text(text, "toggle_section", "text")),
            accessory=button,
        ),
        id,
        "toggle_section",
    )


def image_section(
    text: str,
    *more_text: str,
    url: Optional[MediaInput],
    description: Optional[str] = None,
    spoiler: Optional[bool] = None,
    id: Optional[int] = None,
) -> Union[Section, TextDisplay]:
    """Build a Section with a Thumbnail accessory, or its text alone when ``url`` is ``None``.

    Text on the left, image on the right. Useful for profile cards,
    server info panels, or any content with an associated icon.

    Extra positional strings become additional text lines in the same
    Section, which is how a two-line entry (a name above a stat line,
    beside an avatar) renders without hand-building the ``Section``.
    Discord caps a Section at three text children.

    Args:
        text: Display text (supports markdown).
        *more_text: Additional text lines rendered under ``text`` inside
            the same Section. At most two, per Discord's three-child cap.
            Empty lines are skipped, so a formatter that produces nothing
            for one entry shortens that entry instead of failing the send.
        url: Image reference for the thumbnail. Accepts a URL string
            (remote or ``attachment://`` form), a
            :class:`discord.UnfurledMediaItem`, or a
            :class:`discord.File` instance whose ``.uri`` is used.
            File-backed references require the same ``discord.File`` to
            be passed via ``view.send(files=[...])``. ``None`` means there
            is no picture (a server with no icon), and the lines come back
            as one ``TextDisplay``.
        description: Optional alt text for the thumbnail (up to 1024 chars).
            ``None`` takes a ``discord.File``'s own description.
        spoiler: Whether the thumbnail is hidden behind a spoiler. ``None``
            takes a ``discord.File``'s own spoiler flag, else ``False``.

    Returns:
        A ``Section`` with a ``Thumbnail`` accessory, or a ``TextDisplay``
        when ``url`` is ``None``.

    Example::

        image_section(
            f"**{member.display_name}**",
            "Admin",
            url=member.display_avatar.url,
        )
        image_section(f"## {guild.name}", url=guild.icon)  # icon may be None
    """
    # Discord rejects an empty text display and fails the whole message with
    # it; a Section with one text child still renders.
    lines = tuple(line for line in (text, *more_text) if line)
    if not lines:
        raise ValueError(
            "image_section: at least one non-empty text line is required. "
            "Discord rejects a Section with no text children."
        )
    if len(lines) > 3:
        raise ValueError(
            f"image_section: {len(lines)} text lines, and a Section holds at most 3.\n"
            f"  Fix: join lines with a newline, or move the rest into a component of "
            f"their own."
        )
    if url is None:
        # Discord refuses a Section without an accessory.
        return _with_id(TextDisplay("\n".join(lines)), id, "image_section")
    description, spoiler = _file_extras(url, description, spoiler)
    kwargs = {
        "media": _coerce_media_ref(url, owner="image_section", param="url"),
        "spoiler": spoiler,
    }
    if description is not None:
        kwargs["description"] = description
    return _with_id(
        Section(
            *(TextDisplay(line) for line in lines),
            accessory=Thumbnail(**kwargs),
        ),
        id,
        "image_section",
    )


def link_section(
    text: str,
    *,
    label: str,
    url: str,
    emoji: EmojiInput = None,
    disabled: bool = False,
    id: Optional[int] = None,
) -> Section:
    """Build a Section with a link button accessory.

    Completes the ``*_section`` family for the three Section accessory
    shapes: action (StatefulButton), image (Thumbnail), and link
    (link-style Button). Link buttons have no callback because the
    platform handles navigation directly.

    Args:
        text: Display text for the section (supports markdown).
        label: Button label.
        url: Destination URL. The button opens this URL in a browser.
        emoji: Optional button emoji.
        disabled: Render the link greyed out and unclickable. Matches
            the ``disabled`` parameter on the other ``*_section``
            builders.

    Returns:
        A ``Section`` with a ``TextDisplay`` and link-style ``Button``
        accessory.

    Example::

        link_section(
            "Full documentation is on GitHub Pages.",
            label="Open Docs",
            url="https://hollowthesilver.github.io/CascadeUI/",
        )
    """
    require_url(url, "link_section", label)
    _check_emoji(f"link_section {label!r}", emoji)
    return _with_id(
        Section(
            TextDisplay(_require_text(text, "link_section", "text")),
            accessory=discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.link,
                url=url,
                emoji=emoji,
                disabled=disabled,
            ),
        ),
        id,
        "link_section",
    )


def confirm_section(
    text: str,
    *,
    on_confirm: Callable,
    on_cancel: Callable,
    confirm_label: str = "Confirm",
    cancel_label: str = "Cancel",
    confirm_emoji: EmojiInput = MISSING,
    cancel_emoji: EmojiInput = MISSING,
    confirm_style: discord.ButtonStyle = discord.ButtonStyle.success,
    cancel_style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    custom_id: Optional[str] = None,
) -> List:
    """Build a confirm/cancel prompt as a list of V2 children.

    Returns a ``[TextDisplay, ActionRow]`` pair rather than a single
    component so the caller can splat it into ``card(...)`` or add
    it directly to a view alongside other content. The TextDisplay holds
    the prompt text; the ActionRow holds the confirm and cancel buttons,
    green and grey by default and restyled through the two style
    parameters below. The prompt takes one answer: once one button's
    callback runs, a click on either button sent before that callback
    finishes is dropped, whoever sent it.

    Args:
        text: Prompt text shown above the buttons (supports markdown).
        on_confirm: Callback ``(interaction) -> None`` for the confirm
            button. Sync or async.
        on_cancel: Callback ``(interaction) -> None`` for the cancel
            button. Sync or async.
        confirm_label: Confirm button label. Defaults to ``"Confirm"``.
        cancel_label: Cancel button label. Defaults to ``"Cancel"``.
        confirm_style: Confirm button style. Defaults to
            ``ButtonStyle.success``, which reads confirm-is-good. Pass
            ``ButtonStyle.danger`` when confirming is the destructive
            choice, or the button that deletes renders green.
        cancel_style: Cancel button style. Defaults to
            ``ButtonStyle.secondary``.
        confirm_emoji: Confirm button emoji. Defaults to a green check, or
            to none when ``confirm_style`` is ``ButtonStyle.danger``.
        cancel_emoji: Cancel button emoji. Defaults to a red cross, or to
            none when ``cancel_style`` is ``ButtonStyle.danger``.
        custom_id: Base id for the two buttons, which become
            ``{custom_id}_confirm`` and ``{custom_id}_cancel``. Required
            inside a ``PersistentLayoutView``. In any other view, leave it out
            when the answer acts on the page shown, so one given as the page
            turns is dropped.

    Returns:
        A ``[TextDisplay, ActionRow]`` list ready to splat into
        ``card()`` or ``add_item`` loops.

    Raises:
        TypeError: ``on_confirm`` or ``on_cancel`` cannot be called with
            ``(interaction)`` alone; these buttons pass no second value.
            Also raised when ``custom_id`` is not a str.
        ValueError: ``custom_id`` is too long for its suffixed ids to fit
            Discord's 100-character cap.

    Example::

        card(
            "## Delete Server Data",
            *confirm_section(
                "This cannot be undone.",
                on_confirm=self._do_delete,
                on_cancel=self._do_cancel,
                confirm_label="Delete",
                confirm_style=discord.ButtonStyle.danger,
            ),
            color=discord.Color.red(),
        )
    """
    _check_button_styles("confirm_section", confirm_style=confirm_style, cancel_style=cancel_style)
    _require_custom_id(custom_id, "confirm_section")
    confirm, cancel = _answer_buttons(
        "confirm_section",
        (
            "on_confirm",
            on_confirm,
            {
                "label": confirm_label,
                "style": confirm_style,
                "emoji": _default_emoji(confirm_emoji, "\u2705", confirm_style),
                "custom_id": _stamp_custom_id(custom_id, "confirm"),
            },
        ),
        (
            "on_cancel",
            on_cancel,
            {
                "label": cancel_label,
                "style": cancel_style,
                "emoji": _default_emoji(cancel_emoji, "\u274c", cancel_style),
                "custom_id": _stamp_custom_id(custom_id, "cancel"),
            },
        ),
    )
    return [TextDisplay(_require_text(text, "confirm_section", "text")), ActionRow(confirm, cancel)]


# // ========================================( Buttons & Rows )======================================== // #


class RowButton(NamedTuple):
    """One button in a :func:`button_row`, or one tab in a :func:`tab_nav`.

    The rich form of an entry. Both builders also accept a plain
    ``{label: callback}`` mapping for the common case; ``RowButton`` adds a
    per-button emoji, style, and ``disabled``, and a ``key`` the button's
    ``custom_id`` is built from.

    Attributes:
        label: Display text for the button, or ``None`` for a button that
            shows its emoji alone.
        callback: Async callback, called with ``(interaction)``.
        emoji: This button's emoji; ``None`` takes the row's ``emoji``.
        style: This button's style; ``None`` takes the row's ``style``.
            ``tab_nav`` refuses one, since its tabs take ``active_style``
            and ``inactive_style``.
        disabled: Whether the button renders disabled.
        key: Suffix for this button's ``custom_id`` (``{custom_id}_{key}``)
            in place of its position. In a persistent view, give every
            button a key: its id then stays with it when a button before it
            is removed or the row is reordered, so a click on a copy of the
            message drawn before the change still reaches the button it
            shows. Without the row's ``custom_id`` it names no id, though a
            key that is not a non-empty string is still refused.
        owner_only: Only the view's owner may click this button; anyone
            else gets ``on_unauthorized()``, as on ``StatefulButton``.
        allow_double_click: Run every click on this button, the second of a
            double-click included; ``None`` takes the row's
            ``allow_double_click`` (a tab's is off).
    """

    label: Optional[str]
    callback: Callable
    emoji: EmojiInput = None
    style: Optional[discord.ButtonStyle] = None
    disabled: bool = False
    key: Optional[str] = None
    owner_only: bool = False
    allow_double_click: Optional[bool] = None


def _normalize_row_buttons(buttons, owner: str, param: str) -> List[RowButton]:
    """Resolve a row builder's ``{label: callback}`` input into a list of ``RowButton``.

    A sequence is read entry by entry, ``(label, callback)`` pairs and
    ``RowButton`` entries alike, so two entries sharing a label stay two
    (folding pairs into a dict would keep the last one and drop the other
    unseen). One ``RowButton`` on its own is a row of one; a mapping, or
    anything else, goes through the shared mapping rules.
    """
    if isinstance(buttons, RowButton):
        return [buttons]
    if (
        hasattr(buttons, "items")
        or isinstance(buttons, (str, bytes))
        or not hasattr(buttons, "__iter__")
    ):
        mapping = normalize_mapping(buttons, owner=owner, param=param)
        return [RowButton(label, callback) for label, callback in mapping.items()]
    resolved = []
    for entry in buttons:
        if isinstance(entry, RowButton):
            resolved.append(entry)
        elif isinstance(entry, (tuple, list)) and len(entry) == 2:
            resolved.append(RowButton(*entry))
        else:
            raise TypeError(
                f"{owner}: {param} must be a mapping of {{label: callback}}, "
                f"(label, callback) pairs, or RowButton entries; got "
                f"{type(entry).__name__}: {entry!r}"
            )
    return resolved


def _entry_place(entry, position: int) -> str:
    """Where a row entry sits, for a refusal naming it: its key, else its position."""
    return f"key {entry.key!r}" if entry.key is not None else f"at position {position}"


def _check_button_faces(builder: str, entries, noun: str, row_emoji=None) -> None:
    """Refuse an entry that would draw a button with neither a label nor an emoji.

    Discord refuses such a button when the message is sent (400, "label: This
    field is required"), naming a position in the payload rather than the
    builder. An empty label is no label: discord.py leaves it out. A label or
    emoji of spaces alone counts as none, and an emoji Discord refuses (a
    word, or a custom emoji written wrong) is refused naming the entry.
    """
    for position, entry in enumerate(entries):
        emoji = row_emoji if entry.emoji is None else entry.emoji
        where = _entry_place(entry, position)
        if (not entry.label or _is_blank(entry.label)) and (not emoji or _is_blank(emoji)):
            raise ValueError(
                f"{builder}: the {noun} {where} has neither a label nor an emoji, and "
                f"Discord refuses a button without one.\n"
                f"  Fix: give the {noun} a label, an emoji, or both."
            )
        _check_emoji(f"{builder}: the {noun} {where}", emoji)


def _entry_suffixes(
    builder: str, entries, custom_id: Optional[str], noun: str, *, as_values: bool = False
) -> List[str]:
    """Each entry's ``custom_id`` suffix: its ``key``, else its position.

    With ``custom_id`` set, a key too long for ``{custom_id}_{key}`` to fit
    Discord's id cap, and two entries that would share a suffix (a key
    repeated, or a key equal to another entry's position), raise here rather
    than at send naming no builder. ``as_values`` (``choice_row``, whose
    dropdown carries each suffix as an option value) applies both checks
    without a ``custom_id`` too, against the option value cap. One rule for
    every form, so a ``choice_row`` that turns into a dropdown takes the same
    keys.
    """
    _require_custom_id(custom_id, builder)
    if custom_id is not None:
        room = _CUSTOM_ID_MAX_CHARS - len(custom_id) - 1
        carrier = (
            f"its custom_id {custom_id!r} + '_' + key to fit Discord's id cap at "
            f"{_CUSTOM_ID_MAX_CHARS} characters"
        )
        widen = ", or custom_id"
    elif as_values:
        room = _OPTION_TEXT_MAX_CHARS
        carrier = (
            f"the dropdown option value that carries it, which Discord caps at "
            f"{_OPTION_TEXT_MAX_CHARS} characters"
        )
        widen = ""
    else:
        room = carrier = widen = None
    suffixes = []
    for i, entry in enumerate(entries):
        if entry.key is not None and not isinstance(entry.key, str):
            raise TypeError(
                f"{builder}: key must be a string, got "
                f"{type(entry.key).__name__}: {entry.key!r} ({noun} {entry.label!r})"
            )
        if entry.key == "":
            raise ValueError(f"{builder}: key must not be empty ({noun} {entry.label!r}).")
        if entry.key is not None and room is not None and len(entry.key) > room:
            fix = (
                f"shorten the key to at most {room} characters{widen}"
                if room > 0
                else "shorten custom_id, which leaves no room for a key"
            )
            raise ValueError(
                f"{builder}: key {entry.key!r} ({noun} {entry.label!r}) is {len(entry.key)} "
                f"characters, too long for {carrier}.\n  Fix: {fix}."
            )
        suffixes.append(str(i) if entry.key is None else entry.key)
    if room is not None:
        shared = sorted({suffix for suffix in suffixes if suffixes.count(suffix) > 1})
        if shared:
            what = "the custom_id suffix" if custom_id is not None else "the key"
            raise ValueError(
                f"{builder}: {noun}s would share {what} "
                f"{', '.join(map(repr, shared))} (a key repeats, or equals another "
                f"{noun}'s position).\n  Fix: give each {noun} its own key."
            )
    return suffixes


def button_row(
    buttons: Union[
        Mapping[str, Callable], Sequence[Union[Tuple[str, Callable], RowButton]], RowButton
    ],
    *,
    style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    emoji: EmojiInput = None,
    custom_id: Optional[str] = None,
    allow_double_click: bool = False,
    id: Optional[int] = None,
) -> ActionRow:
    """Build an ActionRow from a ``{label: callback}`` mapping or ``RowButton`` entries.

    Common shorthand for the hand-rolled ``ActionRow(StatefulButton(...),
    StatefulButton(...), ...)`` pattern repeated across dashboards,
    settings panels, and wizard nav rows. A mapping gives every button the
    row's ``style`` and ``emoji``; a :class:`RowButton` entry sets its own
    emoji, style, ``disabled``, and id ``key``.

    Args:
        buttons: Mapping of ``label -> async callback``, a sequence of
            ``(label, callback)`` pairs or :class:`RowButton` entries, or
            one ``RowButton``. Order determines button order.
        style: Button style for entries that set none (default: secondary).
        emoji: Button emoji for entries that set none.
        custom_id: Base id for the row, suffixed per button with its
            ``key``, else its position: ``{custom_id}_0``,
            ``{custom_id}_1``, and so on. Required inside a
            ``PersistentLayoutView``, where keyed buttons keep their ids
            when the row changes. In any other view, pass one to buttons
            that do the same on every page: without it, a click made as the
            page turns is dropped.
        allow_double_click: Run every click on every button in the row,
            the second of a double-click included (dropped by default; see
            ``StatefulButton``).

    Returns:
        A single ``ActionRow`` containing one ``StatefulButton`` per
        entry.

    Raises:
        ValueError: If ``buttons`` is empty, exceeds Discord's 5
            buttons-per-ActionRow limit, or, with ``custom_id``, gives two
            buttons the same id suffix (a repeated ``key``, or a ``key``
            equal to another button's position) or holds a ``key`` too long
            for ``{custom_id}_{key}`` to fit Discord's 100-character cap; or
            a ``key`` is empty.
        TypeError: A callback cannot be called with ``(interaction)``
            alone (these buttons pass no second value), an entry is not a
            pair or a ``RowButton``, a style is not a ``discord.ButtonStyle``,
            ``disabled`` or ``allow_double_click`` is not a bool, a ``key``
            is not a string, or ``custom_id`` is not a str.

    Example::

        button_row(
            {
                "Save": self._save,
                "Reset": self._reset,
                "Cancel": self._cancel,
            },
            style=discord.ButtonStyle.primary,
        )

        # Per-button emoji and ids that stay with their buttons:
        button_row(
            [
                RowButton("Wins", self._wins, emoji="\\N{MONEY BAG}", key="wins"),
                RowButton("Full Record", self._full, emoji="\\N{CLIPBOARD}", key="full"),
            ],
            custom_id="feed",
        )
    """
    _check_button_styles("button_row", style=style)
    _require_bool("button_row", "allow_double_click", allow_double_click)
    entries = _normalize_row_buttons(buttons, "button_row", "buttons")
    if not entries:
        raise ValueError("button_row: buttons mapping must not be empty.")
    if len(entries) > _ACTION_ROW_MAX_ITEMS:
        raise ValueError(
            f"button_row: {len(entries)} buttons, and one ActionRow holds at most "
            f"{_ACTION_ROW_MAX_ITEMS}.\n"
            f"  Fix: split them across button_row() calls."
        )
    for position, entry in enumerate(entries):
        if entry.style is not None:
            _check_button_styles("button_row", style=entry.style)
        owner = f"button_row, the button {_entry_place(entry, position)}"
        _require_bool(owner, "disabled", entry.disabled)
        _require_bool(owner, "owner_only", entry.owner_only)
        if entry.allow_double_click is not None:
            _require_bool(owner, "allow_double_click", entry.allow_double_click)
    _check_button_faces("button_row", entries, "button", row_emoji=emoji)
    suffixes = _entry_suffixes("button_row", entries, custom_id, "button")
    return _with_id(
        ActionRow(
            *(
                _composed(
                    StatefulButton(
                        label=entry.label,
                        style=style if entry.style is None else entry.style,
                        emoji=emoji if entry.emoji is None else entry.emoji,
                        disabled=entry.disabled,
                        custom_id=_stamp_custom_id(custom_id, suffix),
                        callback=entry.callback,
                        allow_double_click=(
                            allow_double_click
                            if entry.allow_double_click is None
                            else entry.allow_double_click
                        ),
                        owner_only=entry.owner_only,
                    ),
                    entry,
                )
                for entry, suffix in zip(entries, suffixes)
            )
        ),
        id,
        "button_row",
    )


def cycle_button(
    *,
    values: Sequence[Any],
    on_change: Callable,
    selected: Any = _UNSET,
    labels: Optional[Sequence[str]] = None,
    style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    emoji: EmojiInput = None,
    start: int = 0,
    custom_id: Optional[str] = None,
    id: Optional[int] = None,
) -> StatefulButton:
    """Build a button that cycles through a fixed list of values.

    The button tracks its own index on the returned instance
    (``button._cycle_index``); clicking
    advances to the next value (wrapping) and updates the button's
    label before the user's ``on_change`` callback runs. On a CascadeUI
    view, a click the callback leaves unanswered is answered with the
    view's current render, so the new label shows without a refresh.

    Common use case: a single "Preset" button that cycles through
    ``["Low", "Medium", "High"]`` instead of three radio-style toggles
    taking three places in an ActionRow.

    Args:
        values: The sequence of values to cycle through. Must be
            non-empty.
        on_change: Async callback ``(interaction, value) -> None``
            called with the *new* value after the index advances.
        selected: The value the button shows when built, one of
            ``values``. A view that builds the button again on each redraw
            passes the value it holds (``selected=self.current``); left
            out, every redraw shows the first value (or ``start``).
        labels: Optional display labels, one per value. Defaults to
            ``str(value)`` for each entry.
        style: Button style (default: secondary).
        emoji: Optional button emoji.
        start: Index to start at (default: 0), for a caller that holds a
            position rather than a value. Pass ``selected`` or ``start``,
            not both.
        custom_id: Explicit id for the button. Required inside a
            ``PersistentLayoutView``. In any other view, pass one when the button
            does the same on every page: without it, a click made as the page
            turns is dropped.

    Returns:
        A ``StatefulButton`` with ``_cycle_index``, ``_cycle_values``,
        and ``_cycle_labels`` attributes set for introspection.

    Raises:
        ValueError: If ``values`` is empty, ``selected`` is not one of
            them, ``start`` is out of range, or ``labels`` length does not
            match ``values`` length.
        TypeError: ``on_change`` cannot accept ``(interaction, value)``;
            this control reports the new value on every click. Also raised
            when ``values`` or ``labels`` is a str or not iterable,
            ``start`` is not an int, both ``selected`` and a ``start``
            other than ``0`` are given, or ``custom_id`` is not a str.

    Example::

        cycle_button(
            values=["Low", "Medium", "High"],
            selected=self.preset,
            on_change=self._on_preset_changed,
            emoji="\u2699\ufe0f",
        )
    """
    _check_button_styles("cycle_button", style=style)
    values = _items_of(
        values,
        f"cycle_button: values must be a list or other iterable of values, got "
        f"{type(values).__name__}: {values!r}"
        + (
            "\n  Fix: a str would cycle its characters; pass a list."
            if isinstance(values, str)
            else ""
        ),
    )
    if not values:
        raise ValueError("cycle_button: values must not be empty.")
    if isinstance(start, bool) or not isinstance(start, int):
        raise TypeError(
            f"cycle_button: start must be an int, got {type(start).__name__}: {start!r}"
        )
    if selected is not _UNSET:
        if start != 0:
            raise TypeError(
                f"cycle_button: got both selected={selected!r} and start={start}.\n"
                f"  Fix: pass selected (the value to show) or start (its position), not both."
            )
        position = next((i for i, value in enumerate(values) if value == selected), None)
        if position is None:
            raise ValueError(
                f"cycle_button: selected={selected!r} is not one of the values {values!r}.\n"
                f"  Fix: pass one of the values, or leave selected out to show the first."
            )
        start = position
    _check_custom_id_length(custom_id, "cycle_button")
    require_value_callback(on_change, "cycle_button", "on_change", "value")
    resolved_labels = (
        [str(v) for v in values]
        if labels is None
        else _items_of(
            labels,
            f"cycle_button: labels must be a list of labels, one per value, got "
            f"{type(labels).__name__}: {labels!r}"
            + (
                "\n  Fix: a str would label each character; pass a list."
                if isinstance(labels, str)
                else ""
            ),
        )
    )
    if len(resolved_labels) != len(values):
        raise ValueError(
            f"cycle_button: labels length ({len(resolved_labels)}) must "
            f"match values length ({len(values)})."
        )
    for index, label in enumerate(resolved_labels):
        _check_button_label(f"cycle_button: the label for values[{index}]", label)
    if not 0 <= start < len(values):
        raise ValueError(f"cycle_button: start={start} is out of range for {len(values)} values.")

    async def _advance(interaction):
        def show(index: int) -> None:
            button._cycle_index = index
            button.label = button._cycle_labels[index]

        await _change_own_face(
            button,
            interaction,
            lambda: button._cycle_index,
            show,
            (button._cycle_index + 1) % len(button._cycle_values),
            lambda _: await_maybe(
                on_change(interaction, button._cycle_values[button._cycle_index])
            ),
        )

    async def _cycle_callback(interaction):
        await run_unless_repeat(button, lambda: _advance(interaction))

    button = StatefulButton(
        label=resolved_labels[start],
        style=style,
        emoji=emoji,
        custom_id=custom_id,
        callback=_cycle_callback,
    )
    button._cycle_index = start
    button._cycle_values = values
    button._cycle_labels = resolved_labels
    button._cascadeui_flips_itself = True
    return _with_id(
        button,
        id,
        "cycle_button",
    )


def toggle_button(
    *,
    active: bool,
    on_toggle: Callable,
    labels: Tuple[str, str] = ("Enabled", "Disabled"),
    emoji: EmojiInput = None,
    disabled: bool = False,
    custom_id: Optional[str] = None,
    id: Optional[int] = None,
) -> StatefulButton:
    """Build a standalone boolean toggle button.

    Distinct from :func:`toggle_section`, which wraps the same button
    shape in a Section with display text on the left. Use
    ``toggle_button`` when the button stands alone in an ActionRow
    without accompanying text.

    The button tracks its own state on the returned instance
    (``button._toggle_active``) and flips it before calling the
    user's ``on_toggle`` callback with the *new* state. On a CascadeUI
    view, a click the callback leaves unanswered is answered with the
    view's current render, so the flip shows without a refresh.

    Args:
        active: Initial state. ``True`` renders a green "active" button,
            ``False`` renders a red "inactive" button.
        on_toggle: Async callback ``(interaction, active) -> None``
            called with the new state after the flip.
        labels: ``(active_label, inactive_label)`` tuple. Defaults to
            ``("Enabled", "Disabled")``.
        emoji: Optional button emoji.
        disabled: Render the button greyed out and non-interactive
            (default: ``False``), as :func:`toggle_section` does.
        custom_id: Explicit id for the button. Required inside a
            ``PersistentLayoutView``. In any other view, pass one when the button
            does the same on every page: without it, a click made as the page
            turns is dropped.

    Returns:
        A ``StatefulButton`` with ``_toggle_active`` attribute set
        for introspection.

    Raises:
        TypeError: ``on_toggle`` cannot accept ``(interaction, active)``;
            this control reports the new state on every click. Also raised
            when ``labels`` is a str or not a sequence, or ``custom_id`` is
            not a str.
        ValueError: ``labels`` does not hold exactly two strings.

    Example::

        ActionRow(toggle_button(
            active=self.dark_mode,
            on_toggle=self._on_dark_mode_toggled,
            labels=("Dark", "Light"),
        ))
    """

    _check_custom_id_length(custom_id, "toggle_button")
    require_value_callback(on_toggle, "toggle_button", "on_toggle", "active")
    _check_label_pair(labels, "toggle_button")

    async def _flip(interaction):
        def show(active: bool) -> None:
            button._toggle_active = active
            button.label = labels[0] if active else labels[1]
            button.style = discord.ButtonStyle.success if active else discord.ButtonStyle.danger

        await _change_own_face(
            button,
            interaction,
            lambda: button._toggle_active,
            show,
            not button._toggle_active,
            lambda _: await_maybe(on_toggle(interaction, button._toggle_active)),
        )

    async def _toggle_callback(interaction):
        await run_unless_repeat(button, lambda: _flip(interaction))

    button = StatefulButton(
        label=labels[0] if active else labels[1],
        style=discord.ButtonStyle.success if active else discord.ButtonStyle.danger,
        emoji=emoji,
        custom_id=custom_id,
        callback=_toggle_callback,
        disabled=disabled,
    )
    button._toggle_active = active
    button._cascadeui_flips_itself = True
    return _with_id(
        button,
        id,
        "toggle_button",
    )


# // ========================================( Choices )======================================== // #


class Choice(NamedTuple):
    """One option in a :func:`choice_row`.

    The rich form of a choice. ``choice_row`` also accepts a plain
    ``{label: value}`` dict for the common case; ``Choice`` adds a
    per-option emoji, a per-option dropdown description, and a ``key``
    the option's id is built from.

    Attributes:
        label: Display text for the option.
        value: The value handed to ``on_select`` when this option is
            picked. Any Python object -- the builder maps it to and from
            the string Discord requires on select option values, so the
            callback always receives the real value.
        emoji: Optional emoji shown on the button or select option.
        description: Optional second line shown on the select option.
            Ignored when the control renders as buttons, which show no
            description.
        key: Stands for the option in place of its position: its button's
            ``custom_id`` is ``{custom_id}_{key}``, and its dropdown option
            carries the key as its value. In a persistent view, give every
            option a key: a pick made on a copy of the message drawn before
            the options changed then reaches the option it shows, and a pick
            of an option since removed reaches none.
    """

    label: str
    value: Any
    emoji: EmojiInput = None
    description: Optional[str] = None
    key: Optional[str] = None


def _normalize_choices(
    options: Union[Mapping[str, Any], Sequence[Tuple[str, Any]], Sequence[Choice]],
) -> List[Choice]:
    """Resolve dict or Choice-sequence input into a list of ``Choice``."""
    if hasattr(options, "items"):
        return [Choice(label=str(label), value=value) for label, value in options.items()]
    # An int or any other non-iterable dies on the ``for`` below with its own
    # message, which names neither the builder nor the parameter. Strings and
    # bytes iterate, but into characters, so they arrive as a row of
    # one-letter options rather than as the mistake they are.
    if isinstance(options, (str, bytes)) or not hasattr(options, "__iter__"):
        raise TypeError(
            f"choice_row: options must be a mapping of {{label: value}}, a sequence "
            f"of Choice, or a sequence of (label, value) pairs; got "
            f"{type(options).__name__}: {options!r}"
        )
    resolved: List[Choice] = []
    for opt in options:
        if isinstance(opt, Choice):
            resolved.append(opt)
            continue
        # A two-item sequence is the same data a mapping carries, in the order
        # the caller wrote it, so it converts rather than being refused. A
        # Choice is itself a tuple, which is why it is matched first.
        if isinstance(opt, (tuple, list)) and len(opt) == 2:
            resolved.append(Choice(label=str(opt[0]), value=opt[1]))
            continue
        raise TypeError(
            f"choice_row options must be a mapping, a sequence of Choice, or a "
            f"sequence of (label, value) pairs; got {type(opt).__name__}"
        )
    return resolved


def _selected_values(selected: Any, multi: bool) -> list:
    """Normalize ``selected`` into a list of active values.

    Single-select treats ``selected`` as one value; multi-select treats
    it as a collection. ``str``/``bytes`` are never iterated apart (a
    string value is one choice, not a set of characters).

    A list rather than a set because ``Choice.value`` is documented as any
    Python object, and membership against a set requires every value to be
    hashable: a list or dict value would fail the containment test even when
    nothing was selected. Options cap at 25, so the linear scan costs
    nothing measurable and equality is the comparison the caller expects.
    """
    if selected is None:
        return []
    if not multi:
        if isinstance(selected, (list, tuple, set, frozenset)):
            raise TypeError(
                "choice_row: with multi=False, selected must be a single value "
                f"(not a {type(selected).__name__}). Pass multi=True to select several."
            )
        return [selected]
    if isinstance(selected, (str, bytes)) or not hasattr(selected, "__iter__"):
        raise TypeError(
            "choice_row: with multi=True, selected must be a collection of "
            f"values (set/list/tuple), got {type(selected).__name__}"
        )
    return list(selected)


def choice_row(
    options: Union[Mapping[str, Any], Sequence[Tuple[str, Any]], Sequence[Choice]],
    *,
    on_select: Callable,
    selected: Any = None,
    multi: bool = False,
    min_values: int = 0,
    disabled: bool = False,
    allow_reselect: bool = False,
    button_threshold: int = 5,
    active_style: discord.ButtonStyle = discord.ButtonStyle.primary,
    inactive_style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    placeholder: Optional[str] = None,
    custom_id: Optional[str] = _CHOICE_ID,
    id: Optional[int] = None,
) -> ActionRow:
    """Build a "choose one" (or "choose any") control from a set of options.

    Collapses the hand-rolled segmented control (a row of buttons where
    the active option is styled differently, each wired to set
    its value) into one call, and switches to a dropdown automatically
    when the option count outgrows a button row.

    The active option(s) render highlighted. In single-select, picking the
    active one again does nothing by default; with
    ``allow_reselect=True`` a re-pick fires
    ``on_select`` again, for a control whose callback has a side effect
    beyond selection (re-opening the active option's editor). In
    multi-select the buttons become toggles, so an active option can be
    clicked to turn it off unless that would leave fewer than
    ``min_values`` selected. ``on_select`` receives the picked value (single)
    or the full list of currently-selected values (multi). Discord requires
    select option values to be strings; the builder maps to and from that
    string form, so ``on_select`` always sees the real Python value.

    The builder is stateless: it reads ``selected`` at build time and
    renders the active option(s) from it. The host view owns the selection:
    the ``on_select`` callback stores the new value and rebuilds the row
    (``redraw()``, or a state dispatch) so the next
    render reflects the pick. Without a rebuild the buttons keep showing the
    build-time ``selected``, and a dropdown goes back to it when the pick is
    answered.

    Args:
        options: Either a ``{label: value}`` dict (the common case) or a
            sequence of :class:`Choice` (when an option needs an emoji, a
            dropdown description, or an id ``key``). Insertion order is
            preserved.
        on_select: Async callback. Single-select: ``(interaction, value)``.
            Multi-select: ``(interaction, values)`` where ``values`` is the
            full list of selected values after the toggle.
        selected: The active value (single-select) or a collection of
            active values (multi-select). ``None`` means nothing selected.
            In multi-select it may be a zero-argument callable returning
            the collection (``lambda: self.picked``), read at build and
            again at every toggle, so a toggle merges into the selection
            the host holds even when the render of an earlier toggle has
            not been built yet (a background ``reload()`` holding it back).
            A class is never read this way: an ``Enum`` class stands for
            its members.
        multi: When ``True``, multiple options can be active at once.
        min_values: The fewest values a multi-select may hold (default
            ``0``). The dropdown passes it to Discord as the select's
            minimum; options sharing a value count as one value, so a pick
            of them that holds fewer values is answered with the view's
            current render and reaches no ``on_select``, which receives
            each value once. The button form disables the active options
            while the selection holds that many values or fewer, and a
            toggle that would still leave fewer is answered with the view's
            current render and reaches no ``on_select``. A selection that
            starts below it can grow to it. Must be an int from ``0`` to
            the number of distinct option values; a single-select takes
            only ``0`` or ``1``, since its pick is always one option.
        disabled: When ``True``, every button or the dropdown renders
            greyed out and non-interactive. Use it for a read-only,
            locked, or closed state where the selection still shows but
            cannot change.
        allow_reselect: Single-select only. When ``True``, a second pick of
            the active option fires ``on_select`` with its value again. By
            default it does nothing. Ignored in multi-select, where an active
            option is a toggle that turns it off (see ``min_values``).
        button_threshold: Render as buttons when the option count is at or
            below this (default 5, Discord's per-row button cap); render as
            a dropdown above it. ``0`` forces a dropdown for every count.
            Must be an int in ``0..5``.
        active_style: Button style for active options (default primary).
            Applies only to the button form; dropdowns have no style.
        inactive_style: Button style for inactive options (default
            secondary). Applies only to the button form.
        placeholder: Placeholder text for the dropdown form.
        custom_id: Base custom_id for the control in a persistent view,
            where each option's id is ``{custom_id}_{key}`` (its position
            when it has no ``key``) and must survive a restart; pass a
            distinct value to every ``choice_row`` in one persistent view.
            Give a persistent control's options keys, or keep them in a
            fixed order: a position names whichever option is there now. In
            any other view, pass one to a control that does the same on every
            page: without it, a click made as the page turns is dropped. A
            dropdown pick naming an option the control no longer has is
            dropped whole and answered with the view's current render. In
            any other view the ids are derived from what each option does
            and need no base.

    Returns:
        A single ``ActionRow`` holding either the buttons or the dropdown.

    Raises:
        ValueError: ``options`` is empty, exceeds Discord's 25-option limit
            for a single control, ``button_threshold`` is out of ``0..5``,
            ``min_values`` is negative, more than the distinct option
            values, or above ``1`` without ``multi=True``; or two options
            would share a key (a repeated ``key``, or a ``key`` equal to
            another option's position), or a ``key`` is
            empty or too long for ``{custom_id}_{key}`` to fit Discord's
            100-character cap (with ``custom_id=None``, too long for the
            dropdown option value that carries it). The key rules hold in
            both forms, so a row that grows into a dropdown takes the same
            keys. A dropdown also refuses a ``custom_id`` longer than
            Discord's 100 characters.
        TypeError: ``on_select`` is not callable or cannot accept
            ``(interaction, value)`` (this control reports the pick on
            every click), an option is neither a ``Choice`` nor part of a
            dict, a multi-select ``selected`` is not a collection or a
            plain callable returning one, a single-select ``selected`` is a
            callable that is no option's value, a ``key`` is not a string,
            ``custom_id`` is not a str, or ``button_threshold`` or
            ``min_values`` is not an int (a ``bool`` included).

    Example::

        choice_row(
            {"Easy": Difficulty.EASY, "Hard": Difficulty.HARD},
            selected=self.difficulty,
            on_select=self._set_difficulty,
        )
    """
    _check_button_styles("choice_row", active_style=active_style, inactive_style=inactive_style)
    choices = _normalize_choices(options)
    if not choices:
        raise ValueError("choice_row: options must not be empty.")
    if len(choices) > MAX_SELECT_OPTIONS:
        raise ValueError(
            f"choice_row: {len(choices)} options, and Discord takes at most "
            f"{MAX_SELECT_OPTIONS} in one control.\n"
            f"  Fix: page the choices with a PaginatedRegion, or split them across controls."
        )
    _require_int(
        button_threshold,
        f"choice_row: button_threshold must be an int in 0..{_ACTION_ROW_MAX_ITEMS}, "
        f"got {button_threshold!r}",
        minimum=0,
        maximum=_ACTION_ROW_MAX_ITEMS,
    )
    # The ceiling is checked below, where the message can name it.
    _require_int(
        min_values,
        f"choice_row: min_values must be a non-negative int, got {min_values!r}",
        minimum=0,
    )
    if not multi and min_values > 1:
        raise ValueError(
            f"choice_row: min_values={min_values} asks for several picks, and a "
            f"single-select pick is always one option.\n  Fix: pass multi=True."
        )
    # The floor counts values, so options sharing one cannot reach a minimum
    # set by the option count: every pick would be refused.
    option_values = [choice.value for choice in choices]
    distinct = _options_picked(option_values, option_values)
    if min_values > distinct:
        raise ValueError(
            f"choice_row: min_values={min_values} is more than the {distinct} distinct "
            f"values its {len(choices)} options hold; options sharing a value count as "
            f"one.\n  Fix: pass min_values={distinct} or fewer."
        )
    require_value_callback(on_select, "choice_row", "on_select", "value")
    suffixes = _entry_suffixes("choice_row", choices, custom_id, "option", as_values=True)

    read_selected = None
    # A class is callable too, and means its members (an Enum) or a value.
    reader = callable(selected) and not isinstance(selected, type)
    if multi and reader:
        if is_async_callable(selected):
            raise TypeError(
                f"choice_row: selected must be a plain callable returning the selected "
                f"values, got the async {selected!r}. Read the selection the host keeps."
            )
        read_selected = selected
        selected = selected()
    elif not multi and reader and selected not in [c.value for c in choices]:
        raise TypeError(
            f"choice_row: with multi=False, selected is the active option's value, got the "
            f"callable {selected!r}, which is no option's value. A callable selection is "
            f"read only with multi=True."
        )
    active = _selected_values(selected, multi)
    # A single-select pick is always one option, so 0 and 1 there say the same.
    floor = min_values if multi else 0
    if len(choices) <= button_threshold:
        return _with_id(
            _choice_button_row(
                choices,
                suffixes,
                active,
                on_select,
                multi,
                floor,
                active_style,
                inactive_style,
                custom_id,
                disabled,
                allow_reselect,
                read_selected,
            ),
            id,
            "choice_row",
        )
    return _with_id(
        _choice_select_row(
            choices,
            suffixes,
            active,
            on_select,
            multi,
            floor,
            placeholder,
            custom_id,
            disabled,
            allow_reselect,
        ),
        id,
        "choice_row",
    )


def _make_single_choice_callback(value: Any, on_select: Callable):
    async def callback(interaction: discord.Interaction):
        await await_maybe(on_select(interaction, value))

    return callback


def _choice_link(custom_id: Optional[str], suffixes: List[str], on_select: Callable) -> tuple:
    """What every render of one multi-select ``choice_row`` shares.

    The base id, the options' suffixes, and what ``on_select`` does,
    compared as generated ids compare callbacks: a lambda or ``partial``
    rebuilt each render matches its earlier self, and two controls a host
    tells apart by their callbacks never match.
    """
    from ...views._custom_ids import _signature_of

    return (custom_id, tuple(suffixes), _signature_of(on_select, None, ()))


def _options_picked(option_values: list, selection: list) -> int:
    """How many of ``selection``'s values an option holds, each value once.

    A value the host still holds for a removed option shows nothing picked,
    and two options sharing a value light together for one pick, so the
    count is of values the options hold, not of lit options.
    """
    held: list = []
    for value in selection:
        if value in option_values and value not in held:
            held.append(value)
    return len(held)


def _newest_selection(button: StatefulButton, seen: list) -> list:
    """The selection the newest render of ``button``'s control shows, else ``seen``.

    A click runs on the button discord.py routed it to, and a click queued
    behind another toggle finds that button replaced by the render the
    other toggle drew, so its own snapshot misses that toggle. The view's
    tree holds the newest render. Two renders of one control on a tree have
    no single answer, so ``seen`` stands.
    """
    link = button._cascadeui_choice[0]
    view = button.view
    if view is None:
        return seen
    newest = None
    for item in view.walk_children():
        mark = getattr(item, "_cascadeui_choice", None)
        if mark is None or mark[1] is newest or mark[0] != link:
            continue
        if newest is not None:
            return seen
        newest = mark[1]
    return seen if newest is None else newest


def _multi_choice_button(
    value: Any,
    active: list,
    link: tuple,
    on_select: Callable,
    read_selected: Optional[Callable],
    floor: int,
    option_values: list,
    **button_kwargs,
) -> StatefulButton:
    # ``active`` is the render's snapshot, what the user saw; a click hands
    # on_select the whole new selection. A list, not a set, since a
    # Choice.value may be unhashable.
    async def callback(interaction: discord.Interaction):
        async def toggle():
            # The option clicked flips what its render showed, and every other
            # option keeps the selection as it stands (``selected()`` when it
            # is a callable, else the newest render), so a toggle queued
            # behind another keeps the other's result. ``in`` matches the
            # render path's test for an active option.
            _, shown, read, floor, option_values = button._cascadeui_choice
            if read is not None:
                newest = _selected_values(read(), True)
            else:
                newest = _newest_selection(button, shown)
            if value in shown:
                new = [v for v in newest if v != value]
            else:
                new = [*newest] if value in newest else [*newest, value]
            # The render disables an active option at the floor, but a toggle
            # drawn above it can find another toggle from that render already
            # applied; an add is never refused, so a selection can grow to it.
            left = _options_picked(option_values, new)
            if len(new) < len(newest) and left < floor:
                await _drop_refused_choice(
                    button,
                    button.view,
                    interaction,
                    f"turning it off would leave {left} selected, fewer than the "
                    f"control's minimum of {floor}",
                )
                return
            await await_maybe(on_select(interaction, new))

        # The ids hold across renders, so the second click of a double-click
        # reaches the rebuilt option, whose snapshot already has the first
        # click's result, and would toggle it back.
        await run_unless_repeat(button, toggle)

    # The closure holds the button itself, and what the toggle reads rides on
    # it: generated ids compare what a callback's closure holds, so the
    # snapshot there would give every option a new id whenever the selection
    # changed, and the option list whenever another option's value did.
    button = StatefulButton(callback=callback, **button_kwargs)
    button._cascadeui_choice = (link, active, read_selected, floor, option_values)
    return button


def _choice_button_row(
    choices: List[Choice],
    suffixes: List[str],
    active: set,
    on_select: Callable,
    multi: bool,
    floor: int,
    active_style: discord.ButtonStyle,
    inactive_style: discord.ButtonStyle,
    custom_id: Optional[str],
    disabled: bool,
    allow_reselect: bool,
    read_selected: Optional[Callable],
) -> ActionRow:
    buttons = []
    link = _choice_link(custom_id, suffixes, on_select) if multi else None
    option_values = [choice.value for choice in choices]
    at_floor = _options_picked(option_values, active) <= floor
    for choice, suffix in zip(choices, suffixes):
        is_active = choice.value in active
        button_kwargs = dict(
            label=choice.label,
            emoji=choice.emoji,
            style=active_style if is_active else inactive_style,
            custom_id=_stamp_custom_id(custom_id, suffix),
        )
        if multi:
            # A toggle is disabled with the whole control, or while it is
            # active and turning it off would leave fewer than the minimum.
            button = _multi_choice_button(
                choice.value,
                active,
                link,
                on_select,
                read_selected,
                floor,
                option_values,
                disabled=disabled or (is_active and at_floor),
                **button_kwargs,
            )
        else:
            button = StatefulButton(
                disabled=disabled,
                callback=_make_single_choice_callback(choice.value, on_select),
                **button_kwargs,
            )
            button._cascadeui_picked = is_active and not allow_reselect
        buttons.append(_composed(button, choice, named=custom_id != _CHOICE_ID))
    return ActionRow(*buttons)


def _choice_select_row(
    choices: List[Choice],
    suffixes: List[str],
    active: set,
    on_select: Callable,
    multi: bool,
    floor: int,
    placeholder: Optional[str],
    custom_id: Optional[str],
    disabled: bool,
    allow_reselect: bool,
) -> ActionRow:
    _check_custom_id_length(custom_id, "choice_row")
    by_suffix = {suffix: choice.value for choice, suffix in zip(choices, suffixes)}
    # A single select holds one pick, so of options sharing the active value
    # only the first is marked; marking each would send two defaults.
    first = next((i for i, choice in enumerate(choices) if choice.value in active), None)
    options = [
        discord.SelectOption(
            label=choice.label,
            value=suffix,
            emoji=choice.emoji,
            description=choice.description,
            default=choice.value in active if multi else i == first,
        )
        for i, (choice, suffix) in enumerate(zip(choices, suffixes))
    ]

    def resolve(values: List[str]) -> list:
        # Options sharing a value give it once, as the buttons count it.
        resolved: list = []
        for value in (by_suffix[v] for v in values):
            if value not in resolved:
                resolved.append(value)
        return resolved

    def pick_refusal(values: List[str]) -> Optional[str]:
        unknown = [v for v in values if v not in by_suffix]
        if unknown:
            return f"the pick names options the control no longer has ({', '.join(unknown)})"
        least = select._cascadeui_pick_state[1]
        held = len(resolve(values))
        if held < least:
            return f"the pick holds {held}, fewer than the control's minimum of {least}"
        return None

    def repicks(values: List[str]) -> bool:
        """Whether a pick names only the option this select already shows, which changes nothing."""
        if multi or allow_reselect or any(v not in by_suffix for v in values):
            return False
        return bool(values) and resolve(values)[0] in select._cascadeui_pick_state[0]

    async def callback(interaction: discord.Interaction, values: List[str]):
        # StatefulSelect's 2-param protocol passes the raw Discord string
        # values (each option's key or position), not the real choices.
        # discord.py checks them against neither the options nor the
        # minimum, and a message drawn before the control changed carries
        # its old ones; the component wrapper drops such a pick before this
        # runs (applying the known part would deselect what the user saw
        # selected), and a call that skipped the wrapper runs nothing either.
        if pick_refusal(values):
            return
        resolved = resolve(values)
        # No double-click guard, unlike the buttons: the selection comes from
        # the submission itself, so a repeated one reports the same values
        # rather than toggling a snapshot back.
        if multi:
            await await_maybe(on_select(interaction, resolved))
        else:
            # As in the button form, re-picking the active option does nothing
            # unless allow_reselect is set; the post-callback defer acks it.
            # Logged as a drop, so the click is not recorded as applied.
            if repicks(values):
                note = getattr(select.view, "_log_dropped_click", None)
                if note is not None:
                    note(select, "a re-pick of the active option", interaction)
                else:
                    # A plain discord.py view answers no click by itself.
                    await trailing_ack(interaction, owner="choice_row", log=logger)
                return
            await await_maybe(on_select(interaction, resolved[0] if resolved else None))

    select = StatefulSelect(
        options=options,
        # With no base, discord.py generates the id, as the buttons get one.
        **({} if custom_id is None else {"custom_id": custom_id}),
        placeholder=placeholder,
        min_values=floor if multi else 1,
        max_values=len(choices) if multi else 1,
        disabled=disabled,
        callback=callback,
    )
    select._cascadeui_pick_refusal = pick_refusal
    select._cascadeui_repicks = repicks
    # The selection shown and the minimum ride on the select, read at pick
    # time: in the callback's closure they would give the dropdown a new id
    # whenever the selection changed.
    select._cascadeui_pick_state = (active, floor)
    # What the caller wrote, which a warning about the select names: outside a
    # persistent view the select's own id is generated.
    select._cascadeui_choice_row = custom_id
    # Re-derived with the buttons outside a persistent view: a changed option
    # list gives it a new id.
    return ActionRow(_composed(select, None, named=custom_id != _CHOICE_ID))


# // ========================================( Content )======================================== // #


def key_value(
    data: Union[Mapping[str, Any], Sequence[Tuple[str, Any]]],
    id: Optional[int] = None,
) -> TextDisplay:
    """Build a TextDisplay from a dict of key-value pairs.

    Each key is rendered in bold, followed by its value. Pairs are
    separated by newlines.

    Args:
        data: Mapping of label to value, or a sequence of
            ``(label, value)`` pairs, where a label may repeat: each pair
            renders its own line. Values are converted to strings via
            ``str()``.

    Returns:
        A ``TextDisplay`` with formatted key-value text.

    Example::

        key_value({"Members": 42, "Roles": 5, "Channels": 12})
        # Renders as:
        # **Members:** 42
        # **Roles:** 5
        # **Channels:** 12
    """
    return _key_value(data, id, "key_value", "data")


def _key_value(data, id, owner: str, param: str) -> TextDisplay:
    """``key_value()``, with its errors naming the builder and parameter that took ``data``."""
    pairs = _pairs_in_order(data, owner=owner, param=param)
    lines = [f"**{key}:** {value}" for key, value in pairs]
    return _with_id(
        TextDisplay(_require_text("\n".join(lines), owner, param)),
        id,
        owner,
    )


_ALERT_STYLES = {
    "success": ("\u2705", discord.Colour.green),
    "warning": ("\u26a0\ufe0f", discord.Colour.gold),
    "error": ("\u274c", discord.Colour.red),
    "info": ("\u2139\ufe0f", discord.Colour.blurple),
}


def alert(message: str, level: str = "info", id: Optional[int] = None) -> Container:
    """Build a colored Container for status messages.

    Four levels with matching emoji and accent colour:
    ``success`` (green), ``warning`` (gold), ``error`` (red),
    ``info`` (blurple).

    Args:
        message: Alert text (supports markdown).
        level: One of ``"success"``, ``"warning"``, ``"error"``,
            ``"info"``. Defaults to ``"info"``.

    Returns:
        A ``Container`` with an emoji-prefixed ``TextDisplay`` and
        matching accent colour.

    Example::

        alert("Settings saved successfully", level="success")
        alert("This action cannot be undone", level="warning")
    """
    if not isinstance(level, str):
        raise TypeError(
            f"alert: level must be one of {list(_ALERT_STYLES)}, "
            f"got {type(level).__name__}: {level!r}"
        )
    if level not in _ALERT_STYLES:
        raise ValueError(f"alert: level must be one of {list(_ALERT_STYLES)}, got {level!r}")

    emoji, color_factory = _ALERT_STYLES[level]
    return _with_id(
        Container(
            TextDisplay(f"{emoji} {message}"),
            accent_colour=color_factory(),
        ),
        id,
        "alert",
    )


def stats_card(
    title: str,
    stats: Dict[str, Any],
    *,
    color: Optional[Union[discord.Colour, int]] = None,
    footer: Optional[str] = None,
    spoiler: bool = False,
    id: Optional[int] = None,
) -> Container:
    """Build a titled Container showing a dict of stats as key-value lines.

    Composes ``card(title, key_value(stats), ...)``. ``title`` is wrapped
    in a heading automatically; one that already starts with ``#`` is
    used as it is.

    Args:
        title: Card title text. If it does not start with ``#``, it
            is rendered as a second-level heading (``## {title}``).
        stats: Mapping of label to value for the key-value body.
        color: Container accent colour. When ``None`` and called inside
            a view's ``build_ui()``, the active theme's ``accent_colour``
            is used automatically. Outside a view it is the default
            theme's, once the bot has set one.
        footer: Optional footer line rendered in Discord's subtext
            style (``-# {footer}``) below the stats.
        spoiler: Render the whole card blurred until clicked. Matches
            ``card()``'s parameter of the same name.

    Returns:
        A ``Container`` with a heading ``TextDisplay``, a divider,
        the key-value body, and an optional footer line.

    Example::

        stats_card(
            "Server Overview",
            {"Members": 42, "Channels": 12, "Roles": 5},
            color=discord.Color.green(),
            footer="Updated just now",
        )
    """
    color = coerce_colour(color, owner="stats_card", param="color")
    theme_managed = color is None
    if theme_managed:
        theme = _builder_theme()
        if theme:
            color = theme.get_style("accent_colour")
    # A falsy title renders no heading rather than a bare "## ", matching
    # how LeaderboardLayoutView.build_title treats an empty title.
    children: List[Any] = []
    if title:
        children.append(TextDisplay(title if title.startswith("#") else f"## {title}"))
        children.append(Separator(visible=True, spacing=SeparatorSpacing.small))
    children.append(_key_value(stats, None, "stats_card", "stats"))
    if footer:
        children.append(TextDisplay(f"-# {footer}"))
    container = Container(*children, accent_colour=color, spoiler=spoiler)
    # Same theme-managed contract as ``card()``: see the note there.
    container._cascadeui_theme_accent = theme_managed
    return _with_id(
        container,
        id,
        "stats_card",
    )


def render_progress(
    value: Union[int, float],
    max_value: Union[int, float],
    *,
    width: int = 20,
    filled: str = "\u2588",
    empty: str = "\u2591",
    show_percent: bool = True,
) -> str:
    """Render a text progress bar and return it as a string.

    The string underneath :func:`progress_bar`, for callers that want the
    bar inline rather than as its own component: a leaderboard row's
    secondary line, a key-value cell, a field inside a ``stats_card``.
    Reach for this rather than reading ``.content`` off a ``TextDisplay``
    built to be thrown away, or hand-rolling a glyph loop, which renders
    past its intended width as soon as the value exceeds it.

    ``value`` is clamped to ``[0, max_value]``, so a caller does not guard
    against overshoots. The cells and the percent round to the nearest
    whole, halves up (5 of 8 reads 63%), and a value short of ``max_value``
    never shows a full bar or 100%.

    Args:
        value: Current progress.
        max_value: Maximum progress. Must be positive.
        width: Number of glyph cells (default: 20).
        filled: Glyph for completed cells. Defaults to U+2588 (full block).
        empty: Glyph for remaining cells. Defaults to U+2591 (light shade).
        show_percent: Append a trailing ``N%`` after the bar.

    Returns:
        The rendered bar, e.g. ``"[\u2588\u2588\u2588\u2588\u2588\u2588\u2588\u2591\u2591\u2591] 70%"``.

    Raises:
        TypeError: If ``value`` or ``max_value`` is not a number,
            ``width`` is not an int, or ``filled`` or ``empty`` is not a str.
        ValueError: If ``value`` or ``max_value`` is NaN, or
            ``max_value <= 0`` or ``width <= 0``.

    Example::

        f"{name} {render_progress(wins, total, width=5, show_percent=False)}"
    """
    return _render_progress(value, max_value, width, filled, empty, show_percent, "render_progress")


def _render_progress(value, max_value, width, filled, empty, show_percent, owner: str) -> str:
    """``render_progress()``, with its errors naming the builder that took the arguments."""
    for name, number in (("value", value), ("max_value", max_value)):
        # Checked before the comparisons below, which are what fail otherwise:
        # a string operand raises a bare "'<=' not supported" naming neither
        # parameter, and the division further down does the same.
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            raise TypeError(
                f"{owner}: {name} must be a number, got {type(number).__name__}: {number!r}"
            )
        # NaN passes every comparison and clamps to a full bar.
        if number != number:
            raise ValueError(f"{owner}: {name} must be a number, got nan.")
    # A count of cells, multiplied into the glyph string.
    if isinstance(width, bool) or not isinstance(width, int):
        raise TypeError(f"{owner}: width must be an int, got {type(width).__name__}: {width!r}")
    for name, glyph in (("filled", filled), ("empty", empty)):
        # Multiplied by a cell count too: one int glyph would raise Python's
        # operand error naming neither parameter, and two would draw the bar
        # as a number.
        if not isinstance(glyph, str):
            raise TypeError(f"{owner}: {name} must be a str, got {type(glyph).__name__}: {glyph!r}")
    if max_value <= 0:
        raise ValueError(f"{owner}: max_value must be positive, got {max_value}.")
    if width <= 0:
        raise ValueError(f"{owner}: width must be positive, got {width}.")

    fill_cells, percent = _progress_shown(value, max_value, width)
    bar = filled * fill_cells + empty * (width - fill_cells)
    text = f"[{bar}]"
    if show_percent:
        text = f"{text} {percent}%"
    return text


def _as_written(number) -> Fraction:
    """*number* as an exact fraction, a float read as the decimal it prints as.

    The float 0.285 sits a hair under 57/200 and the float 0.1 a hair over
    1/10, so rounding the binary value moves a half down or a tenth up from the
    number the caller wrote and the person reads.
    """
    if isinstance(number, float):
        return Fraction(repr(float(number)))
    return Fraction(number)


def _progress_shown(value, total, width: int) -> Tuple[int, int]:
    """The cells a progress bar fills and the whole percent it shows.

    Both round half up, as people round (5 of 8 reads 63%), on the numbers as
    written (see :func:`_as_written`) and with exact arithmetic: as floats,
    57/200 times 100 is 28.499999999999996. A value short of *total* never
    shows a full bar or 100%, so a full bar means done. A total of zero or less
    shows an empty bar.
    """
    if total <= 0:
        return 0, 0
    if value >= total:
        return width, 100
    if value <= 0 or math.isinf(total):
        return 0, 0
    ratio = _as_written(value) / _as_written(total)
    half = Fraction(1, 2)
    return (
        min(math.floor(ratio * width + half), width - 1),
        min(math.floor(ratio * 100 + half), 99),
    )


def progress_bar(
    value: Union[int, float],
    max_value: Union[int, float],
    *,
    width: int = 20,
    filled: str = "\u2588",
    empty: str = "\u2591",
    show_percent: bool = True,
    id: Optional[int] = None,
) -> TextDisplay:
    """Build a text-based progress bar as a TextDisplay.

    V2 equivalent of the V1 ``ProgressBar`` composite. Renders
    ``[████████████░░░░░░░░] 60%`` using Unicode block glyphs by
    default. ``value`` is clamped to ``[0, max_value]`` so callers
    do not need to guard against overshoots. Rounds as
    :func:`render_progress` does: halves up, and full only at ``max_value``.

    Args:
        value: Current progress.
        max_value: Maximum progress. Must be positive.
        width: Number of glyph cells (default: 20).
        filled: Glyph for completed cells. Defaults to U+2588 (full
            block).
        empty: Glyph for remaining cells. Defaults to U+2591 (light
            shade).
        show_percent: Append a trailing ``N%`` after the bar.

    Returns:
        A ``TextDisplay`` with the rendered bar.

    Raises:
        TypeError: If ``value`` or ``max_value`` is not a number,
            ``width`` is not an int, or ``filled`` or ``empty`` is not a str.
        ValueError: If ``value`` or ``max_value`` is NaN, or
            ``max_value <= 0`` or ``width <= 0``.

    Example::

        progress_bar(7, 10, width=10)  # [███████░░░] 70%
    """
    return _with_id(
        TextDisplay(
            _render_progress(value, max_value, width, filled, empty, show_percent, "progress_bar")
        ),
        id,
        "progress_bar",
    )


# // ========================================( Separators )======================================== // #


def _resolve_separator_large(large: Optional[bool]) -> bool:
    """Resolve a separator's spacing against the active theme.

    ``None`` (the default) reads the ambient theme's ``separator_spacing``
    style (``"small"`` / ``"large"``, small when no theme applies); an
    explicit ``True`` / ``False`` always wins.
    """
    if large is not None:
        return large
    theme = _builder_theme()
    return bool(theme) and theme.get_style("separator_spacing") == "large"


def _themed_separator(visible: bool, large: Optional[bool], id: Optional[int], builder: str):
    """A Separator spaced by ``large``, or by the theme when ``large`` is ``None``.

    One left to the theme is marked, and the view re-reads its theme's
    ``separator_spacing`` at every send, refresh, and navigation edit, as it
    does a card's accent, so one built outside a view follows the view's
    theme and a theme changed at runtime moves it.
    """
    size = SeparatorSpacing.large if _resolve_separator_large(large) else SeparatorSpacing.small
    separator = Separator(visible=visible, spacing=size)
    separator._cascadeui_theme_spacing = large is None
    return _with_id(separator, id, builder)


def divider(large: Optional[bool] = None, id: Optional[int] = None) -> Separator:
    """A visible separator line between content blocks.

    Args:
        large: Use large spacing around the divider. ``None`` (default)
            follows the theme's ``separator_spacing`` style: the active
            theme when built, and the view's when a view renders it.
            Outside a view it is the default theme's once the bot has set
            one, else small.
    """
    return _themed_separator(True, large, id, "divider")


def gap(large: Optional[bool] = None, id: Optional[int] = None) -> Separator:
    """Invisible spacing between content blocks (no visible line).

    Args:
        large: Use large spacing. ``None`` (default) follows the theme's
            ``separator_spacing`` style: the active theme when built, and
            the view's when a view renders it. Outside a view it is the
            default theme's once the bot has set one, else small.
    """
    return _themed_separator(False, large, id, "gap")


# // ========================================( Navigation )======================================== // #


def tab_nav(
    tabs: Union[
        Mapping[str, Callable], Sequence[Union[Tuple[str, Callable], RowButton]], RowButton
    ],
    *,
    active: Optional[str] = None,
    active_style: discord.ButtonStyle = discord.ButtonStyle.primary,
    inactive_style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    allow_reselect: bool = True,
    custom_id: Optional[str] = None,
    id: Optional[int] = None,
) -> ActionRow:
    """Build an ActionRow of tab-styled buttons for manual-control views.

    Lighter alternative to :class:`TabLayoutView`: tab-style buttons with
    none of the Tab pattern's lifecycle (async builders,
    ``on_tab_switched``). Each tab is a button the view answers in its own
    callback.

    The tab ``active`` names renders with ``active_style``; all others
    render with ``inactive_style``. If ``active`` is not supplied, the
    first tab is marked active.

    Args:
        tabs: Mapping of ``label -> async callback``, a sequence of
            ``(label, callback)`` pairs or :class:`RowButton` entries (for
            a tab's emoji, ``disabled``, or id ``key``), or one
            ``RowButton``. Order determines display order.
        active: The key or label of the tab that renders active, naming
            exactly one tab. Tabs without labels (an emoji alone) are
            named by their keys. Defaults to the first tab.
        active_style: Style for the active tab (default: primary).
        inactive_style: Style for inactive tabs (default: secondary).
        allow_reselect: Whether a click on the active tab runs its
            callback again. With ``False`` it does nothing, as
            ``choice_row`` has it by default.
        custom_id: Base id for the row, suffixed per tab with its ``key``,
            else its position: ``{custom_id}_0``, ``{custom_id}_1``, and
            so on. Required inside a ``PersistentLayoutView``, where keyed
            tabs keep their ids when the row changes. In any other view, pass
            one when the tabs do the same on every page: without it, a click
            made as the page turns is dropped.

    Returns:
        An ``ActionRow`` of ``StatefulButton`` tabs.

    Raises:
        ValueError: If ``tabs`` is empty, exceeds 5 entries, or sets a
            ``RowButton.style``; if ``active`` names no tab, or more than
            one (two tabs share the label it names); or if, with
            ``custom_id``, two tabs would share
            an id suffix (a repeated ``key``, or a ``key`` equal to another
            tab's position) or a ``key`` is too long for
            ``{custom_id}_{key}`` to fit Discord's 100-character cap; or a
            ``key`` is empty.
        TypeError: A tab callback cannot be called with ``(interaction)``
            alone (these buttons pass no second value), an entry is not a
            pair or a ``RowButton``, ``disabled`` or ``allow_reselect`` is not
            a bool, a ``key`` is not a string, or ``custom_id`` is not a str.

    Example::

        tab_nav(
            {
                "Stats": self._show_stats,
                "Settings": self._show_settings,
                "Help": self._show_help,
            },
            active="Stats",
        )
    """
    _check_button_styles("tab_nav", active_style=active_style, inactive_style=inactive_style)
    _require_bool("tab_nav", "allow_reselect", allow_reselect)
    # Normalized before anything measures or indexes it: len() cannot answer a
    # generator of pairs, and ``active`` has to match real labels, not pairs.
    entries = _normalize_row_buttons(tabs, "tab_nav", "tabs")
    if not entries:
        raise ValueError("tab_nav: tabs mapping must not be empty.")
    if len(entries) > _ACTION_ROW_MAX_ITEMS:
        raise ValueError(
            f"tab_nav: {len(entries)} tabs, and one ActionRow holds at most "
            f"{_ACTION_ROW_MAX_ITEMS}.\n"
            f"  Fix: use a TabLayoutView, which lays its tabs out in rows."
        )
    for position, entry in enumerate(entries):
        if entry.style is not None:
            raise ValueError(
                f"tab_nav: tab {entry.label!r} sets a style, but tabs take active_style "
                f"and inactive_style.\n  Fix: drop style= from the RowButton."
            )
        owner = f"tab_nav, the tab {_entry_place(entry, position)}"
        _require_bool(owner, "disabled", entry.disabled)
        _require_bool(owner, "owner_only", entry.owner_only)
        if entry.allow_double_click is not None:
            _require_bool(owner, "allow_double_click", entry.allow_double_click)
    _check_button_faces("tab_nav", entries, "tab")
    suffixes = _entry_suffixes("tab_nav", entries, custom_id, "tab")
    if active is None:
        active_index = 0
    else:
        named = [i for i, entry in enumerate(entries) if active in (entry.key, entry.label)]
        if not named:
            labels = [entry.label for entry in entries]
            keys = [entry.key for entry in entries if entry.key is not None]
            known = f"labels: {labels}" + (f"; keys: {keys}" if keys else "")
            raise ValueError(f"tab_nav: active={active!r} names no tab ({known}).")
        if len(named) > 1:
            raise ValueError(
                f"tab_nav: active={active!r} names {len(named)} tabs; a tab is named by "
                f"its key or its label.\n  Fix: give the tabs keys and name one by its key."
            )
        active_index = named[0]

    row = _with_id(
        ActionRow(
            *(
                _composed(
                    StatefulButton(
                        label=entry.label,
                        emoji=entry.emoji,
                        style=active_style if i == active_index else inactive_style,
                        disabled=entry.disabled,
                        custom_id=_stamp_custom_id(custom_id, suffix),
                        callback=entry.callback,
                        owner_only=entry.owner_only,
                        allow_double_click=entry.allow_double_click is True,
                    ),
                    entry,
                )
                for i, (entry, suffix) in enumerate(zip(entries, suffixes))
            )
        ),
        id,
        "tab_nav",
    )
    row.children[active_index]._cascadeui_picked = not allow_reselect
    return row


# // ========================================( Pagination )======================================== // #


def _redraw_of_its_own(view):
    """The host's ``redraw()`` when a class outside the library defines it, else ``None``."""
    for klass in type(view).__mro__:
        if "redraw" in vars(klass):
            return None if _in_library(klass.__module__) else view.redraw
    return None


def _pattern_redraw(view):
    """The ``redraw()`` a library pattern gives the host, else ``None``.

    A pattern draws a composite through its own seams (a step or tab builder,
    a page callable, ``build_extra_items()``), and its ``redraw()`` runs those
    again without the ``on_load()`` a reload would fetch through. The base
    ``redraw()`` is left to the ``build_ui`` branch, and a host that declares
    its own ``_reload_for_composite`` (a leaderboard, whose header is built
    from fetched entries) to the reload.
    """
    from ...views._loading import _LoadingMixin

    kind = type(view)
    if getattr(kind, "redraw", None) in (None, _LoadingMixin.redraw):
        return None
    if getattr(kind, "_reload_for_composite", None) not in (
        None,
        _LoadingMixin._reload_for_composite,
    ):
        return None
    return view.redraw


def _host_closed(view) -> bool:
    """Whether a composite's host has been torn down.

    A host inside its timeout window is intact and its message still
    editable, so this asks whether teardown has run rather than whether the
    view stopped. Duck-typed like the render probes in :func:`_rerender_host`.
    """
    torn_down = getattr(view, "_torn_down", None)
    return torn_down() if torn_down else view.is_finished()


def _closed_answer(view) -> "Optional[RenderOutcome]":
    """The outcome a closed host declines a render with, as its own methods answer."""
    closed = getattr(view, "_closed_outcome", None)
    return closed() if closed else None


async def _rerender_host(view, slot: Optional[tuple] = None) -> "Optional[RenderOutcome]":
    """Re-run a host view's render path, then ship the edit.

    Shared by the V2 stateful composites (``PaginatedRegion``,
    ``Collapsible``). Returns the edit's ``RenderOutcome`` (the one a closed
    host declines with, when it closed), or ``None`` when there is no host or
    nothing rendered. The change under ``slot`` is counted on the host first
    (:func:`_note_changed`), so a pattern that keeps what its hooks drew
    (``build_extra_items()``'s items, a leaderboard's pages, a paginator's
    tree) draws them again whichever of these routes reaches it, the host's
    own ``redraw()`` included. Host views rebuild through different seams,
    and the probe matches each in turn:

    - A host whose class overrides ``redraw()`` runs it, as a state change
      does; a ``super().redraw()`` inside joins the render this one is part of.
    - A pattern host (tabs, wizard, paginator, form) runs the pattern's own
      ``redraw()``, which runs the seam the composite was drawn in again
      and loads nothing, so a cooldown window does not hold the click back.
    - ``build_ui``-based views rebuild the tree from already-loaded data
      (cheap, no refetch), then ``refresh``.
    - ``on_load``-based views rebuild inside ``on_load``, so they ``reload()``.
      A leaderboard reloads too, with its pages built again, since its header
      and footer are built from the entries.
    - A bare ``refresh`` re-ships the current tree when the host matches
      none of the above.

    Probed by duck typing rather than ``isinstance`` so the component layer
    stays free of a ``views`` import.
    """
    if view is None:
        return None
    if _host_closed(view):
        return _closed_answer(view)
    if slot is not None:
        _note_changed(view, slot)
    redraw = _redraw_of_its_own(view) or _pattern_redraw(view)
    if redraw is not None:
        return await await_maybe(redraw())
    build = getattr(view, "build_ui", None)
    if build is not None:
        # Under the host's reload turn, as a tab or wizard step render runs:
        # a build beside a reload in progress reads what its on_load has only
        # half written.
        turn = getattr(view, "_within_reload_turn", None)
        reload_turn = (
            turn("a region or collapsible render", lineage=True)
            if turn
            else contextlib.nullcontext()
        )
        async with reload_turn:
            # The host can close while this waits for the turn.
            declined = getattr(view, "_declined_render", None)
            refused = declined() if declined is not None else None
            if refused is not None:
                return refused
            scope = getattr(view, "_render_scope", None)
            with scope() if scope else contextlib.nullcontext() as began:
                result = build()
                if inspect.isawaitable(result):
                    await result
                    # As in a tab or step render: a host that closed while the
                    # build awaited still gets the finished tree, unless a
                    # render asked for after the build began (a closing card)
                    # has landed or stalled, since the finished tree would
                    # cover it.
                    late = getattr(view, "_declined_late", None)
                    refused = await late(began) if late is not None else None
                    if refused is not None:
                        return refused
            return await view.refresh()
    reload = getattr(view, "_reload_for_composite", None) or getattr(view, "reload", None)
    if reload is not None:
        return await reload()
    return await view.refresh()


async def _draw_move(composite, previous, draw, *, hook, name, now, back):
    """Announce and draw a composite's move, and draw its host again when it was put back.

    ``hook`` hears the move, or nothing does when it is ``None``. ``name`` is
    the hook an overlapped or undone move is told through, on the composite
    its host shows then, and ``now(composite)`` the position held. A host with
    no record of moves, a plain discord.py view, puts back a move whose hook
    or render raised.
    """
    view = composite._view
    host_draws = getattr(type(view), "_draw_move", None)
    if host_draws is None:
        try:
            if hook is not None:
                await await_maybe(hook(now(composite)))
            return await draw(None)
        except Exception:
            back(previous)
            raise

    def tell(position):
        return getattr(_live(composite), name)(position)

    tell.__name__ = name
    own = not _in_library(getattr(getattr(composite, name), "__module__", None) or "")
    return await host_draws(
        view,
        composite._slot,
        previous,
        draw,
        now=lambda: now(_live(composite)),
        back=back,
        again=lambda: _rerender_host(view, composite._slot),
        hook=hook,
        # The library's own hook loads nothing, so there is nothing to load again.
        tell=tell if own else None,
    )


def _live(composite):
    """The composite now holding ``composite``'s state: itself, or the one its host built since."""
    return (_shown_on(composite._view) or {}).get(composite._slot, composite)


def _shown_on(view) -> Optional[dict]:
    """The composite each key of ``view`` holds its state in, by kind and key.

    Kept on the view itself, so it lives and goes with the view: a ``pop``
    rebuilds the view and starts it empty, a Continue resumes it and keeps it.
    """
    if view is None:
        return None
    try:
        return vars(view).setdefault("_cascadeui_composites", {})
    except TypeError:
        return None


def _hold_state(view, slot: tuple, composite) -> None:
    """Make ``composite`` the one ``view`` takes the state of ``slot`` from.

    One drawn while a pattern runs ``build_extra_items()`` is noted as drawn
    there, so its click asks the pattern to run the hook again.
    """
    shown = _shown_on(view)
    if shown is not None:
        shown[slot] = composite
        if vars(view).get("_cascadeui_drawing_extras"):
            vars(view).setdefault("_cascadeui_extras_slots", set()).add(slot)


def _note_changed(view, slot: tuple) -> None:
    """Count a change to what the composite under ``slot`` shows on ``view``.

    A pattern keeps what its hooks drew (the ``build_extra_items()`` items, a
    leaderboard's built pages, a paginator's composed tree) and compares the
    count with the one it drew at, so its next draw or load runs the hook
    again, whichever call reaches it. One count for the composites
    ``build_extra_items()`` drew and one for the rest, so a click runs only
    the hook its composite was drawn in.

    A change such a hook makes itself (``collapse()`` inside
    ``build_header()``) is not counted, since that draw shows it. One made in
    ``on_load()`` or ``on_state_changed()`` is: the draw comes after.
    """
    from ...theming.context import _drawing_view

    if view is None or _drawing_view() is view:
        return
    try:
        held = vars(view)
    except TypeError:
        return
    extras = slot in held.get("_cascadeui_extras_slots", ())
    name = "_cascadeui_extras_changes" if extras else "_cascadeui_changes"
    held[name] = held.get(name, 0) + 1


def _items_with_ids(view, ids: frozenset) -> list:
    """The items in ``view``'s tree whose ``custom_id`` is one of ``ids``."""
    walk = getattr(view, "walk_children", None)
    if walk is None:
        return []
    try:
        return [item for item in walk() if getattr(item, "custom_id", None) in ids]
    except TypeError:
        return []


# (view class, kind, key) already warned about as not drawn again.
_UNDRAWN_WARNED: set = set()


def _warn_if_not_redrawn(composite, ids: frozenset, clicked: list) -> None:
    """Warn once when the click's render left the controls it came from on screen.

    ``clicked`` holds the composite's controls the tree showed before the
    render. Still there afterwards, the render never drew the composite
    again: the view keeps what drew it (a hook its render does not re-run),
    so the person's click changed nothing they can see. A reload a cooldown
    postponed draws at the window's end (a click does not waive a reload's cooldown),
    and a view that closed has no screen to fix. The pending reload is read
    off the view, since a ``redraw()`` override can return nothing.
    """
    view = composite._view
    if not clicked or getattr(view, "_reload_pending", False) is True:
        return
    for check in ("_closed", "_torn_down"):
        read = getattr(view, check, None)
        if read is not None and read() is True:
            return
    still = _items_with_ids(view, ids)
    if not any(item is shown for item in clicked for shown in still):
        return
    kind, key = composite._slot[:2]
    noted = (type(view).__qualname__, kind, key)
    if noted in _UNDRAWN_WARNED:
        return
    _UNDRAWN_WARNED.add(noted)
    if _redraw_of_its_own(view) is not None:
        # The click ran the class's own redraw(), which is what drew nothing.
        fix = (
            f"{type(view).__name__}.redraw() ran for the click and did not draw its change. "
            f"End it in super().redraw(), or in reload() on a view that draws in "
            f"on_load() and has no build_ui()."
        )
    else:
        fix = (
            "render it from build_ui(), on_load(), or a tab or step builder, "
            "which run on every redraw."
        )
    logger.warning(
        f"A click on the {type(composite).__name__} {key!r} on {type(view).__name__} "
        f"did not draw it again: the view's render left the controls the click came "
        f"from on screen, so the person saw nothing change.\n"
        f"  Fix: {fix}"
    )


# (view class, kind, key) already warned about, so a panel clicked all day logs it once.
_UNDONE_WARNED: set = set()


def _warn_if_undone(composite, shows_click: Callable, setters: str, hook: str) -> None:
    """Warn once when the host's render built ``composite``'s replacement back in another state.

    The click changed ``composite`` and the render that followed made a new
    one under the same key for which ``shows_click(new)`` is false: the build
    set the state itself, so the person's click changed nothing they can see.
    """
    view = composite._view
    shown = _shown_on(view)
    now = shown.get(composite._slot) if shown else None
    if now is None or now is composite or shows_click(now):
        return
    kind, key = composite._slot[:2]
    noted = (type(view).__qualname__, kind, key)
    if noted in _UNDONE_WARNED:
        return
    _UNDONE_WARNED.add(noted)
    logger.warning(
        f"A click changed the {type(composite).__name__} {key!r} on "
        f"{type(view).__name__}, and the redraw built one that shows its old state, "
        f"so the person saw nothing change.\n"
        f"  Fix: the build sets the state ({setters}); leave that out so the new one "
        f"takes the click's state, or write the click's change back to the view in "
        f"{hook}."
    )


def _replaced(slot: tuple) -> Optional[Any]:
    """The composite a new one made during a render replaces, or ``None``.

    That is the one the rendering view last showed or was clicked through
    under ``slot``. Outside a library render (a composite made in a view's
    ``__init__``, even one built while another view draws, or in a callback)
    nothing is replaced, so two composites made up front keep their own state
    even when they share a key. Nothing is replaced either once the view's
    build has set that state itself (:func:`_note_stated`).
    """
    from ...theming.context import _rendering_view

    view = _rendering_view()
    shown = _shown_on(view)
    if not shown or slot in vars(view).get("_cascadeui_stated", ()):
        return None
    return shown.get(slot)


def _note_stated(slot: tuple) -> None:
    """Record that the rendering view's build sets the state under ``slot`` itself.

    The composites it makes under ``slot`` from then on start as they are
    built: a build that opens one only while its own flag is set relies on
    the next one starting closed. A call made outside a render (a callback)
    records nothing.
    """
    from ...theming.context import _rendering_view

    view = _rendering_view()
    if view is not None:
        try:
            vars(view).setdefault("_cascadeui_stated", set()).add(slot)
        except TypeError:
            pass


class PaginatedRegion:
    """A stateful pager for ONE region of a V2 layout view.

    The V2 sibling of the V1 :class:`PaginationControls` composite. Where
    :class:`~cascadeui.PaginatedLayoutView` owns the whole message and
    paginates it end to end, a ``PaginatedRegion`` paginates a single slice
    of items *inside* a host view's ``build_ui()`` and leaves the rest of
    the tree (headers, other cards, even a second region) to the host.
    Each instance holds its own page index, so two regions can live in one
    view without sharing a cursor.

    A region built anew while the host renders (inside ``build_ui()``,
    ``on_load()``, or a tab or step builder) takes the page of the one the
    host last showed under the same ``key`` in the same tab or step, so it
    works built in ``__init__`` or on every render. A build that sets the
    page itself (:meth:`set_page`) keeps it: each region it makes from then on
    starts as built. Two made outside a render keep their own pages even when
    they share a key.

    The index lives with the host, so a ``pop`` that reconstructs the host
    starts the region on page one. Name it in the host's ``get_nav_state``
    to carry it::

        def get_nav_state(self):
            return {"page": self.pager.page}

        def restore_nav_state(self, state):
            self.pager.set_page(state.get("page", 0))

    The host opts in deliberately: only it knows whether returning to a
    drill-down should resume where the user left off or start clean.

    The host owns the data and the per-item rendering; the region owns the
    page index, the slice math, and the navigation row. Inside the host's
    ``build_ui()`` the host sets the current item list on the region, reads
    the page slice, renders each item however it likes, and asks the region
    for its controls::

        class TaskListView(StatefulLayoutView):
            def __init__(self, tasks, **kwargs):
                super().__init__(**kwargs)
                self.tasks = tasks
                self.pager = PaginatedRegion(per_page=6)

            def build_ui(self):
                self.clear_items()
                self.pager.items = self.tasks
                rows = [
                    action_section(t.title, label="Open", callback=self._open(t))
                    for t in self.pager.page_items
                ]
                self.add_item(card("## Tasks", *rows, *self.pager.controls(self)))

    On a Prev/Next/jump click the region updates its index, re-runs the
    host's render path, and ships the edit. A host that builds its tree in
    ``build_ui()`` is rebuilt there (sync or async); a host that builds in
    ``on_load()`` is rebuilt through ``reload()``. Either way the new
    page's slice is rendered before the refresh. Beyond the bare
    three-button pager, first/last jump buttons and a go-to-page modal
    appear once the page count reaches ``jump_threshold`` (``None`` never
    shows them), matching the navigation surface of
    :class:`~cascadeui.PaginatedLayoutView`.

    Customization mirrors ``PaginatedLayoutView`` exactly. Each of the five
    navigation buttons (``first``, ``prev``, ``indicator``, ``next``,
    ``last``) exposes a ``{label, emoji, style}`` class-attribute triple,
    and ``jump_threshold`` is a class attribute. Subclass and override the
    ones to change::

        class WideRegion(PaginatedRegion):
            jump_threshold = 3
            prev_button_label = "Prev"
            next_button_label = "Next"

    The ``async def on_page_changed(self, page)`` hook runs after the page
    index updates and before the refresh -- the seam for analytics, async
    prefetch, or per-page validation. A jump to the page already shown
    redraws and does not call it. It mirrors the same hook on
    ``PaginatedView`` / ``PaginatedLayoutView``. An override that needs
    the host's data or helpers reads them through the read-only
    :attr:`host` property.

    Two regions in one view need distinct ``key`` values so their button
    custom_ids do not collide::

        self.left = PaginatedRegion(per_page=5, key="left")
        self.right = PaginatedRegion(per_page=5, key="right")

    Set ``per_page=1`` for a carousel that shows one item at a time.

    Args:
        items: Initial item list. May be omitted and set later via the
            ``items`` property (the usual path for data that loads in
            ``on_load``).
        per_page: Items per page. Must be a positive int. ``1`` produces
            a one-item-at-a-time carousel.
        key: Disambiguator baked into the nav button custom_ids. Two
            regions in the same view must use distinct keys.
    """

    # Page count at which first/last and go-to-page buttons appear; None never shows them.
    jump_threshold: ClassVar[Optional[int]] = 5

    first_button_label: ClassVar[Optional[str]] = "⏮"
    first_button_emoji: ClassVar[EmojiInput] = None
    first_button_style: ClassVar[discord.ButtonStyle] = discord.ButtonStyle.secondary

    prev_button_label: ClassVar[Optional[str]] = "◀"
    prev_button_emoji: ClassVar[EmojiInput] = None
    prev_button_style: ClassVar[discord.ButtonStyle] = discord.ButtonStyle.secondary

    indicator_button_label: ClassVar[Optional[str]] = None  # a literal, frozen every page
    indicator_button_format: ClassVar[Optional[str]] = None  # a template, e.g. "{page}/{total}"
    indicator_button_emoji: ClassVar[EmojiInput] = None
    indicator_button_style: ClassVar[discord.ButtonStyle] = discord.ButtonStyle.primary

    next_button_label: ClassVar[Optional[str]] = "▶"
    next_button_emoji: ClassVar[EmojiInput] = None
    next_button_style: ClassVar[discord.ButtonStyle] = discord.ButtonStyle.secondary

    last_button_label: ClassVar[Optional[str]] = "⏭"
    last_button_emoji: ClassVar[EmojiInput] = None
    last_button_style: ClassVar[discord.ButtonStyle] = discord.ButtonStyle.secondary

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        check_private_names(cls)
        # A plain mixin's values count as the subclass's own, as for views.
        declared = _class_declarations(cls, PaginatedRegion)
        threshold = declared.get("jump_threshold")
        if threshold is not None:
            _require_int(
                threshold,
                f"{cls.__name__}.jump_threshold must be a positive int or None, "
                f"got {threshold!r}",
                minimum=1,
            )
        for attr in (
            "first_button_style",
            "prev_button_style",
            "indicator_button_style",
            "next_button_style",
            "last_button_style",
        ):
            style = declared.get(attr)
            if style is not None:
                _check_button_styles(cls.__name__, **{attr: style})
        for attr in (
            "first_button_label",
            "prev_button_label",
            "indicator_button_label",
            "next_button_label",
            "last_button_label",
        ):
            label = declared.get(attr)
            if label is not None and not isinstance(label, str):
                raise TypeError(f"{cls.__name__}.{attr} must be a str or None, got {label!r}")
            _check_button_label(f"{cls.__name__}.{attr}", label)
        for attr in (
            "first_button_emoji",
            "prev_button_emoji",
            "indicator_button_emoji",
            "next_button_emoji",
            "last_button_emoji",
        ):
            emoji = declared.get(attr)
            if emoji is not None and not isinstance(
                emoji, (str, discord.Emoji, discord.PartialEmoji)
            ):
                raise TypeError(
                    f"{cls.__name__}.{attr} must be a str, discord.Emoji, "
                    f"discord.PartialEmoji, or None, got {emoji!r}"
                )
            _check_emoji(f"{cls.__name__}.{attr}", emoji)
        template = declared.get("indicator_button_format")
        if template is not None:
            if not isinstance(template, str):
                raise TypeError(
                    f"{cls.__name__}.indicator_button_format must be a str or None, "
                    f"got {type(template).__name__}"
                )
            # Rendered once with the render-time types, so a typo'd or
            # unbalanced placeholder fails here rather than inside a click.
            try:
                template.format(page=1, total=1)
            except Exception as exc:
                raise ValueError(
                    f"{cls.__name__}.indicator_button_format is not a valid format "
                    f"template ({type(exc).__name__}: {exc}). "
                    f"Valid placeholders: {{page}}, {{total}}."
                ) from exc
        if "on_page_changed" in declared:
            _check_hook_override(cls, "on_page_changed", declared["on_page_changed"], "page")

    def __init__(
        self,
        *,
        items: Optional[Sequence[Any]] = None,
        per_page: int = 10,
        key: str = "page",
    ) -> None:
        _require_int(
            per_page,
            f"PaginatedRegion: per_page must be a positive int, got {per_page!r}",
            minimum=1,
        )
        _require_nonempty_str(key, f"PaginatedRegion: key must be a non-empty str, got {key!r}")
        # region_{key}_indicator is the longest id the controls carry.
        _check_composed_ids(
            "PaginatedRegion",
            [f"region_{key}_indicator"],
            f"shorten key to at most {_CUSTOM_ID_MAX_CHARS - len('region__indicator')} "
            f"characters",
        )

        self._cascadeui_items: List[Any] = []
        self._per_page = per_page
        self._key = key

        self._page = 0
        # The page the host's tree shows, which its generated ids count.
        self._page_drawn = 0
        # A pending from-end page (a negative set_page, or Last), resolved
        # against the count of the next items to land, since a host that
        # reloads changes it; any explicit cursor move clears it.
        self._from_end: Optional[int] = None
        # Captured by controls() so click callbacks can rebuild + refresh
        # the host view.
        self._view = None
        # A region made during its view's render takes over the page of the one
        # it replaces, before any page is read: built anew each render, it would
        # otherwise show page one, and a click would move only the old region.
        from ...theming.context import _rendering_part

        self._part = _rendering_part()
        before = _replaced(self._slot)
        self._took_over = before is not None
        # The page fewer items moved the region off, until its hook has heard.
        self._clamped_from: Optional[int] = None
        if before is not None:
            self._page, self._from_end = before._page, before._from_end
        if items is not None:
            self.items = items

    # // ----( Override hook )---- // #

    async def on_page_changed(self, page: int) -> None:
        """Called after the page index updates, before the refresh.

        ``page`` is the zero-based index of the new current page. Default
        is a no-op. Override to load what the page shows, or for analytics
        on every page turn. The host owns the data, so an override that
        loads reaches it through :attr:`host` (set by the time any page can
        turn). When it raises, the region stays on the page it showed, and
        the error is raised as a button callback's is, so a click gets the
        host's ``on_error()`` reply.

        Fires before the re-render, so it reports the page the user
        asked for. When that re-render does not land the region goes back
        to the page it showed, and this runs again with that page, as for a
        move back to it: data loaded here is then the shown page's again.
        """
        return None

    # // ----( Data + slice )---- // #

    @property
    def _slot(self) -> tuple:
        """Where the host keeps the region whose page this key shows, by tab or step."""
        return ("region", self._key, self._part)

    @property
    def _control_ids(self) -> frozenset:
        """The ids the region's page buttons carry, whichever of them show."""
        return frozenset(
            f"region_{self._key}_{name}"
            for name in ("first", "prev", "goto", "indicator", "next", "last")
        )

    @property
    def items(self) -> List[Any]:
        """The full item list the region paginates."""
        return self._cascadeui_items

    @items.setter
    def items(self, value: Sequence[Any]) -> None:
        # Items a region held before, or the one it replaced: the page is one
        # its hook was told of. Otherwise it was set for items yet to come.
        page = self._page if self._cascadeui_items or self._took_over else None
        self._cascadeui_items = self._item_list(value)
        if self._from_end is not None:
            # Resolved against these items' count: the old count would show the
            # second-to-last page when the list grew across a per_page boundary.
            self._page = max(0, self.page_count + self._from_end)
            self._from_end = None
        self._clamp()
        if page is not None and self._page < page and self._clamped_from is None:
            self._clamped_from = page
        # Counted whatever the list holds: the same objects can have changed in place.
        _note_changed(self._view, self._slot)

    @property
    def page(self) -> int:
        """Current zero-based page index."""
        return self._page

    @property
    def page_count(self) -> int:
        """Total number of pages for the current item list (minimum 1)."""
        return max(1, (len(self._cascadeui_items) + self._per_page - 1) // self._per_page)

    @property
    def page_items(self) -> List[Any]:
        """The slice of items on the current page."""
        self._clamp()
        start = self._page * self._per_page
        return self._cascadeui_items[start : start + self._per_page]

    @property
    def host(self) -> Optional[Any]:
        """The host ``StatefulLayoutView`` the region is attached to, or ``None``.

        Read-only. ``on_page_changed`` overrides read this to reach the
        host (refetching the host's data source on a page turn, or
        calling its ``respond`` for per-page feedback) instead of
        reaching into ``_view``. ``None`` until the host renders: the
        capture happens on the first ``controls(view)`` /
        ``control_buttons(view)`` call, inside the host's own build.
        """
        return self._view

    def set_page(self, index: int) -> None:
        """Move the cursor to a zero-based page index without re-rendering.

        Synchronous and render-free, so it can be called before the region is
        attached to anything (``restore_nav_state`` on a popped host), where
        there is no tree to re-render yet. Use :meth:`show_page` to move and
        re-render. The paginator view's deprecated ``set_page()`` does
        re-render; its new name is ``show_page()``, as here.

        Clamping waits while the region is empty. A host that loads its items
        in ``on_load`` sets the page before they arrive (``restore_nav_state``
        runs first, so a page carried across a ``pop`` lands here against an
        empty list), and clamping then would quietly rewrite the index to
        zero, losing the page the user was on.

        Nothing out of range can render regardless: the ``items`` setter
        re-clamps on assignment, and both read paths (``page_items`` for
        the content and the nav builder for the button state) clamp before
        they read.

        A negative index counts from the end, so ``set_page(-1)`` is the
        last page. That is the only way to name the last page without
        first knowing how many there are, which matters after the item
        list changes: reading ``page_count`` to compute the index forces a
        fetch, and the jump would then load it again.

        **A seek is invisible until something rebuilds.** This method moves
        the cursor and nothing else, so the tree on screen still shows the
        page it was composed with. Reach for :meth:`show_page` to move and
        re-render together::

            await self.pager.show_page(-1)   # one fetch, one edit

        Pairing this with ``refresh()`` does not substitute: ``refresh``
        ships the existing tree without composing a new one, so the cursor
        advances and the rows do not. The mismatch is visible rather than
        silent when anything in the tree counts rows, since the changed
        total defeats the render-hash skip and an edit goes out carrying
        the new count above the old rows.

        Use this one where there is no tree to re-render yet: before the
        region is attached, or from ``restore_nav_state`` on a popped host.

        A negative index resolves against the current count immediately
        and stays pending: the next ``items`` assignment re-resolves it
        against the fresh count, so a seek to the last page lands on the
        last page of whatever the render loads. Any explicit move (a nav
        click, a non-negative ``set_page``) drops the pending index. With
        no items there is one page, so the immediate resolution is zero.

        Never announced to ``on_page_changed()``. Called after ``items`` in
        the host's ``on_load()``, it says that load covered the page they left
        showing, so the hook does not load it again::

            self.pager.items = rows
            self.pager.set_page(self.pager.page)

        A load that then raises did not cover it, and the next draw runs the
        hook for that page.

        Called while the host renders, it makes the build the one that sets
        the page: the regions it builds under this key from then on start on
        page one instead of taking the last one's page.

        Raises ``TypeError`` for an ``index`` that is not an int (a ``bool``
        included).
        """
        self._check_index(index)
        before = (self._page, self._from_end)
        self._from_end = index if index < 0 else None
        if index < 0:
            index += self.page_count
        self._page = max(0, index)
        if self._cascadeui_items:
            self._clamp()
        # A region built by a render since shows the page now.
        live = _live(self)
        live._page, live._from_end = self._page, self._from_end
        # Set by code, which loaded what the page shows, so nothing is owed to
        # the hook for a page fewer items moved the region off before this.
        self._clamped_from = live._clamped_from = None
        if (self._page, self._from_end) != before:
            _note_changed(self._view, self._slot)
        _note_stated(self._slot)

    @staticmethod
    def _check_index(index: Any) -> None:
        if isinstance(index, bool) or not isinstance(index, int):
            raise TypeError(
                f"PaginatedRegion: a page index must be an int, got "
                f"{type(index).__name__}: {index!r}"
            )

    def _clamp(self) -> None:
        self._page = max(0, min(self._page, self.page_count - 1))

    @staticmethod
    def _item_list(value: Any) -> List[Any]:
        """``value`` as the item list, from the constructor or the ``items`` setter."""
        return _items_of(
            value,
            f"PaginatedRegion: items must be a list or other iterable of items, got "
            f"{type(value).__name__}: {value!r:.60}"
            + (
                "\n  Fix: a str would page its characters; pass a list."
                if isinstance(value, str)
                else ""
            ),
        )

    # // ----( Controls )---- // #

    def controls(self, view, *, compact: bool = False) -> List[ActionRow]:
        """Capture the host view and return the navigation row.

        Returns an empty list when the item list fits on a single page
        (nothing to navigate), so the result splats into a ``card(...)``
        or a sequence of ``add_item`` calls without adding stray rows::

            card("## Tasks", *rows, *self.pager.controls(self))

        ``view`` must be the host ``StatefulLayoutView``; the region calls
        its ``build_ui`` / ``refresh`` / ``open_modal`` on navigation.

        ``compact=True`` builds a three-button row (prev, go-to-page,
        next), dropping first/last and the standalone indicator. It trims
        the pager's own row to three nodes; to fuse the pager buttons into
        a host-owned row with Back/Exit, see :meth:`control_buttons`.
        """
        self._drawn_on(view)
        if self.page_count <= 1:
            return []
        return [ActionRow(*self._build_nav_buttons(compact=compact))]

    def control_buttons(self, view, *, compact: bool = False) -> List:
        """Capture the host view and return the nav buttons unwrapped.

        The button-level counterpart to :meth:`controls`: the same wired
        prev / next / jump buttons, returned as a bare list instead of an
        ``ActionRow``, so a node-tight host packs them into a row it owns
        alongside its own Back / Exit buttons::

            ActionRow(
                *self.pager.control_buttons(self, compact=True),
                self.make_back_button(),
                self.make_exit_button(),
            )

        Mirrors the :meth:`~cascadeui.StatefulLayoutView.make_back_button`
        (primitive) / :meth:`~cascadeui.StatefulLayoutView.make_nav_row`
        (wrapper) split, with ``controls`` as the wrapper. Returns an empty
        list on a single page.

        ``compact=True`` returns three buttons (prev, go-to-page, next),
        the shape that fuses with Back + Exit inside one five-button
        ActionRow (3 + 2 = 5). The full set is up to five buttons and is
        meant for a row of its own; fusing it with other buttons overflows
        the per-row budget.
        """
        self._drawn_on(view)
        if self.page_count <= 1:
            return []
        return self._build_nav_buttons(compact=compact)

    def _drawn_on(self, view) -> None:
        self._view = view
        _hold_state(view, self._slot, self)
        self._page_drawn = self._page_held()

    def _page_held(self) -> int:
        # Not clamped in place: a page set before the items arrive waits for them.
        return min(self._page, self.page_count - 1)

    def _build_nav_buttons(self, compact: bool = False) -> List:
        """Build the navigation buttons unwrapped.

        ``compact`` drops first/last and forces the middle node to the
        clickable go-to button, leaving prev + go-to + next -- three
        nodes a node-tight host can fuse with its own Back/Exit row.

        The return list is mixed: the below-threshold full-mode indicator
        is a bare ``discord.ui.Button``, not a ``StatefulButton``, which is
        why the annotation stays the unparameterized ``List``.
        """
        # set_page defers its clamp until items arrive; clamping here as
        # page_items does keeps the buttons in step with the content.
        self._clamp()
        total = self.page_count
        show_jump = not compact and self.jump_threshold is not None and total >= self.jump_threshold
        return _pager_buttons(
            self,
            f"region_{self._key}",
            jumps=show_jump,
            goto=show_jump or compact,
            at_first=self._page == 0,
            at_last=self._page >= total - 1,
            callbacks=(
                self._make_jump(lambda: 0),
                self._make_step(-1),
                self._open_goto_modal,
                self._make_step(1),
                self._make_jump(lambda: self.page_count - 1, from_end=-1),
            ),
        )

    # // ----( Labels )---- // #

    def _resolve_indicator_label(self) -> str:
        if self.indicator_button_label is not None:
            return self.indicator_button_label
        if self.indicator_button_format is not None:
            return self.indicator_button_format.format(page=self._page + 1, total=self.page_count)
        return f"Page {self._page + 1}/{self.page_count}"

    def _resolve_goto_label(self) -> str:
        if self.indicator_button_label is not None:
            return self.indicator_button_label
        if self.indicator_button_format is not None:
            return self.indicator_button_format.format(page=self._page + 1, total=self.page_count)
        return f"{self._page + 1}/{self.page_count}"

    # // ----( Callbacks )---- // #

    async def _turn(self, previous: int, *, notify: bool = True) -> "Optional[RenderOutcome]":
        """Announce a move to another page, re-render the host, and return the render's outcome.

        A jump to the page already shown redraws and fires no hook, as a
        click on the open tab does. A seek to the last page resolves against
        the count the host's reload loads, so one that moves the page only
        then is announced once the render has run.
        """
        # The move is the key's state now, so a region the host's render makes
        # anew takes it from this one.
        _hold_state(self._view, self._slot, self)
        pending = self._from_end is not None
        if self._page == previous and not pending:
            record = getattr(self._view, "_cursor_of", None)
            if record is not None:
                record(self._slot, previous).sent_on(previous)
            return await self._rerender(None)
        announced = notify and self._page != previous
        outcome = await self._draw_page_move(previous, self.on_page_changed if announced else None)
        if notify and pending and not announced:
            # A host that builds its regions in each render resolved the seek on
            # the region it made then, which now holds the key.
            live = _live(self)
            hook = live.on_page_changed
            if live._page != previous and not _in_library(getattr(hook, "__module__", None) or ""):
                # On screen before its hook ran, so what that loads is drawn now.
                outcome = await live._draw_page_move(previous, hook)
        return outcome

    async def _hear_clamp(self) -> bool:
        """Tell ``on_page_changed()`` of a page fewer items moved this to; returns whether it ran."""
        left, self._clamped_from = self._clamped_from, None
        hook = self.on_page_changed
        if left is None or _in_library(getattr(hook, "__module__", None) or ""):
            return False
        cursor = self._view._cursor_of(self._slot, left)
        if cursor.heard == self._page:
            return False
        try:
            await self._view._run_move_hook(cursor, hook, self._page)
        except (Exception, asyncio.CancelledError):
            self._clamped_from = left
            cursor.owed = (
                lambda: _live(self)._page,
                lambda page: _live(self).on_page_changed(page),
            )
            raise
        return True

    def _take_shown_page(self) -> int:
        """Take the page the host shows now, and return it.

        A host that builds its regions in each render can replace this one
        while its own ``on_page_changed()`` runs, and a move made on it then
        started from the page it was built with.
        """
        live = _live(self)
        if live is not self:
            self._page, self._from_end = live._page, live._from_end
        return self._page

    async def _draw_page_move(self, previous: int, hook) -> "Optional[RenderOutcome]":
        return await _draw_move(
            self,
            previous,
            self._rerender,
            hook=hook,
            name="on_page_changed",
            now=lambda region: region._page,
            back=self._rewind,
        )

    def _make_step(self, delta: int):
        async def callback(interaction: discord.Interaction):
            previous = self._take_shown_page()
            self._from_end = None
            self._page += delta
            self._clamp()
            await self._turn(previous)

        return callback

    def _make_jump(self, target_fn: Callable[[], int], *, from_end: Optional[int] = None):
        # target_fn resolves at click time. "Last" also passes from_end, since
        # the re-render reloads the host and can move the last page after that.
        async def callback(interaction: discord.Interaction):
            previous = self._take_shown_page()
            self._from_end = from_end
            self._page = target_fn()
            self._clamp()
            await self._turn(previous)

        return callback

    async def _open_goto_modal(self, interaction: discord.Interaction):
        region = self
        view = self._view
        total = self.page_count

        class _GotoModal(discord.ui.Modal, title="Go to Page"):
            page_input = discord.ui.TextInput(
                label=f"Page number (1-{total})",
                placeholder=str(region._page + 1),
                min_length=1,
                max_length=len(str(total)),
                required=True,
            )

            async def on_submit(modal_self, modal_interaction: discord.Interaction):
                if await view._answer_if_closed(modal_interaction, modal_self.page_input):
                    return
                value = modal_self.page_input.value.strip()
                try:
                    page_num = int(value)
                except ValueError:
                    await view.respond(
                        modal_interaction,
                        f"{_quoted(value)} is not a valid page number.",
                        ephemeral=True,
                    )
                    return
                await view._render_as_answer(
                    modal_interaction,
                    lambda: region.show_page(max(1, min(page_num, total)) - 1),
                    modal_self.page_input,
                )

        await view.open_modal(interaction, _GotoModal())

    async def show_page(self, index: int, *, notify: bool = True) -> "Optional[RenderOutcome]":
        """Jump to a zero-based page index and re-render the host.

        Returns the host render's ``RenderOutcome``, as the host's
        ``redraw()`` does, or ``None`` when the host rendered nothing. On a
        closed host nothing moves and the hook does not fire.

        The same call as the paginator view's ``show_page()``: seeks the
        cursor, fires ``on_page_changed``, and ships the edit. Reach for this
        from a host callback that wants a programmatic jump (a search hit, a
        "find me" button). Requires the region to be attached
        (``controls(view)`` must have run), since there is no host to
        re-render before that.

        ``notify=False`` skips ``on_page_changed``, for a jump the host makes
        on its own (back to the first page after a period of inactivity)
        rather than one a user asked for. The render, and the rewind when
        its edit does not land, are the same either way. What the hook raises
        is raised here too, with the page put back.

        The render waits for a reload or a state render the host is already
        running in another task, unless it runs inside that one: in the
        host's ``on_load()`` or ``on_state_changed()``, or in a task either of
        them started, while that run lasts
        (``asyncio.gather(region.show_page(n))``). A plain host without
        ``build_ui``, and a leaderboard, render by running ``on_load()``
        again, so inside that host's ``on_load()`` the call raises and the
        page goes back; call :meth:`set_page` there instead, before the tree
        is built.

        Raises:
            TypeError: ``index`` is not an int (a ``bool`` included). Nothing
                moves and ``on_page_changed`` does not fire.
            RuntimeError: The region has no host yet. Nothing moves; use
                :meth:`set_page` to seek before the first render. Also raised
                inside the ``on_load()`` of a host that renders by running it,
                with the page put back.
        """
        if self._view is None:
            raise RuntimeError(
                "PaginatedRegion.show_page() re-renders the host, and this region has "
                "none until the host's render calls controls(view).\n"
                "  Fix: call set_page(index) to move the cursor before then; the first "
                "render shows that page."
            )
        self._check_index(index)
        if _host_closed(self._view):
            return _closed_answer(self._view)
        previous = self._take_shown_page()
        self.set_page(index)
        return await self._turn(previous, notify=notify)

    async def _rerender(self, move) -> "Optional[RenderOutcome]":
        # Re-run the host's render path and ship the edit; shared with
        # Collapsible via _rerender_host. ``move`` is None on a plain host.
        clicked = _items_with_ids(self._view, self._control_ids)
        outcome = await _rerender_host(self._view, self._slot)
        if getattr(self._view, "refresh_degraded", False):
            # The host's edit never reached Discord, and the move is put back.
            return outcome
        _warn_if_not_redrawn(self, self._control_ids, clicked)
        if self._from_end is None:
            # A pending seek to the last page resolves on the region the render
            # made, against the items it loaded, so only a settled page compares.
            # Against the new one's own count, since a list that shrank clamps it.
            _warn_if_undone(
                self,
                lambda now: now._page == max(0, min(self._page, now.page_count - 1)),
                "set_page()",
                "on_page_changed()",
            )
        return outcome

    def _rewind(self, previous_page: int) -> None:
        """Put the cursor back on the slice the region on screen still shows.

        Left on the new page, the next click would page on from a position
        the user never saw. The host rebuilds from this cursor on its next
        render.
        """
        # The region a render built since holds the page too, and may be the one
        # the host moves next.
        for region in (self, _live(self)):
            region._from_end = None
            region._page = previous_page
        # The failed render may have drawn the new page into the tree.
        _note_changed(self._view, self._slot)
        # A region the failed render made took the new page; the next render
        # takes this one's again.
        _hold_state(self._view, self._slot, self)


# // ========================================( Collapsible )======================================== // #


class Collapsible:
    """A trigger button that toggles an inline region of revealed content.

    The V2 collapsible (disclosure / expander) primitive. A button shows
    one label while collapsed; clicking it reveals a region of content (a
    ``choice_row``, a select, a card, more buttons) and swaps the trigger
    to its expanded label. Clicking again collapses. Each instance holds
    its own collapsed/expanded state, so two collapsibles in one view are
    independent.

    A collapsible built anew while the host renders (inside ``build_ui()``,
    ``on_load()``, or a tab or step builder) takes the state of the one the
    host last showed under the same ``key`` in the same tab or step, so it
    works built in ``__init__`` or on every render. One given ``expanded=``
    starts as built, and so does each one a build makes after setting the
    state itself (:meth:`expand`, :meth:`collapse`). Two made outside a
    render keep their own state even when they share a key.

    The state lives with the host, so a ``pop`` that reconstructs the host
    brings it back collapsed. Name it in the host's ``get_nav_state`` to
    carry it::

        def get_nav_state(self):
            return {"open": self.picker.expanded}

        def restore_nav_state(self, state):
            if state.get("open"):
                self.picker.expand()

    The collapsible owns the toggle mechanism (the boolean, the trigger,
    the rebuild) and leaves the content and the collapse policy to the
    host. The host supplies a ``reveal`` callable that returns the
    components to show while expanded, and renders the collapsible inside
    its ``build_ui()`` (or ``on_load()``)::

        class FilterView(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.league_picker = Collapsible(
                    label="Edit Leagues",
                    expanded_label="Done",
                    reveal=lambda: choice_row(
                        LEAGUES, selected=self.league, on_select=self._pick_league
                    ),
                )

            def build_ui(self):
                self.clear_items()
                self.add_item(card("## Filters", key_value(self._filter_summary())))
                for item in self.league_picker.render(self):
                    self.add_item(item)

            async def _pick_league(self, interaction, value):
                self.league = value
                self.league_picker.collapse()   # collapse after the pick
                await self.redraw()

    A click toggles the state and re-runs the host's render path (the same
    ``build_ui``-or-``reload`` seam ``PaginatedRegion`` uses). Collapse
    policy stays the host's: call ``collapse()`` when a revealed action
    completes, or leave it expanded. The companion stateful composite to
    ``PaginatedRegion``: where ``PaginatedRegion.controls(view)`` contributes
    only a nav row, ``Collapsible.render(view)`` contributes its whole widget.

    The same trigger covers every shape of the pattern: a single button
    that opens and closes the region, a relabeled "Cancel"/"Done" while
    open, or a styled state swap. Configure via ``expanded_label`` /
    ``expanded_style`` / ``expanded_emoji``. Pass ``summary`` to fuse the
    trigger into a Section beside a line of summary text (an
    ``action_section``) instead of a bare button row -- the shape a
    card-based disclosure wants.

    Args:
        label: Trigger label while collapsed.
        reveal: Zero-argument synchronous callable returning the revealed
            content: a single component, text (shown as a ``TextDisplay``),
            a list or other iterable of them (a tuple, a generator; not a
            mapping), or ``None`` for nothing. Called on every render
            while expanded, so its callbacks stay fresh across rebuilds.
            Async sources load in the host's ``on_load`` and ``reveal`` reads
            the result synchronously.
        summary: The trigger's body text, or a zero-argument synchronous
            callable returning it (for text that changes between renders).
            When set, ``render`` emits the trigger as an ``action_section``
            (a Section carrying the text, with the trigger button as its
            accessory) instead of a bare ``ActionRow(button)``,
            so a card-based disclosure fuses the trigger beside its summary.
            Falls back to the bare button when the text is empty. Default
            ``None`` keeps the bare button row.
        expanded_label: Trigger label while expanded. Defaults to ``label``
            (the trigger keeps its text); set it to ``"Done"`` / ``"Cancel"``
            for a relabel-on-open.
        style: Trigger style while collapsed (default secondary).
        expanded_style: Trigger style while expanded (default secondary).
        emoji: Trigger emoji while collapsed.
        expanded_emoji: Trigger emoji while expanded. Defaults to ``emoji``.
        expanded: The state to show, set by the host on every render.
            ``None`` (left out) states none: it starts collapsed, and one
            built during a render that replaces another under its ``key``
            takes that one's state.
        trigger_first: When ``True`` (default), the trigger renders above
            the revealed content; when ``False``, below it (a "Cancel"
            button under the region).
        key: Disambiguator baked into the trigger custom_id. Two
            collapsibles in one view need distinct keys.

    Raises:
        TypeError: ``reveal`` is not callable, ``summary`` is neither a str
            nor callable, either is async, or either requires arguments (both
            run bare on every render); or an ``expanded`` that is neither a
            bool nor None, a non-bool ``trigger_first``, or a non-ButtonStyle
            style; or ``label``, ``expanded_label``, or ``key`` is not a str.
        ValueError: ``label``, ``expanded_label``, or ``key`` is empty.
    """

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        check_private_names(cls)
        declared = _class_declarations(cls, Collapsible)
        if "on_toggle" in declared:
            _check_hook_override(cls, "on_toggle", declared["on_toggle"], "expanded")

    def __init__(
        self,
        *,
        label: str,
        reveal: Callable,
        summary: Optional[Union[str, Callable[[], str]]] = None,
        expanded_label: Optional[str] = None,
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        expanded_style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        emoji: EmojiInput = None,
        expanded_emoji: EmojiInput = None,
        expanded: Optional[bool] = None,
        trigger_first: bool = True,
        key: str = "collapsible",
    ) -> None:
        # Given, the state is the host's to set on every render, as choice_row's
        # selected= is; None (not stated) leaves it the collapsible's own.
        owned = expanded is None
        if owned:
            expanded = False
        _require_nonempty_str(label, f"Collapsible: label must be a non-empty str, got {label!r}")
        if expanded_label is not None:
            _require_nonempty_str(
                expanded_label,
                f"Collapsible: expanded_label must be a non-empty str or None, "
                f"got {expanded_label!r}",
            )
        _check_button_label("Collapsible label", label)
        if expanded_label is not None:
            _check_button_label("Collapsible expanded_label", expanded_label)
        _require_callable("Collapsible: reveal", reveal)
        if is_async_callable(reveal):
            raise TypeError(
                "Collapsible: reveal must be synchronous, since a render calls it.\n"
                "  Fix: load async data in the host's on_load(), and read the result here."
            )
        # Left unchecked, a reveal that requires arguments constructs and
        # renders collapsed cleanly, then dies on the first expand click with
        # a bare arity TypeError naming neither the kwarg nor the class.
        if can_accept_positional(reveal, 0) is False:
            raise TypeError(
                f"Collapsible: reveal callable {_describe_callback(reveal)} "
                f"cannot be called with no arguments.\n"
                f"  Fix: take no parameters and close over the host's data; every "
                f"expanded render calls reveal()."
            )
        if isinstance(summary, str):
            text = summary
            summary = lambda: text
        if summary is not None:
            if not callable(summary):
                raise TypeError(
                    f"Collapsible: summary must be a str, a callable, or None, got "
                    f"{type(summary).__name__}{_called_too_soon(summary)}"
                )
            if is_async_callable(summary):
                raise TypeError(
                    "Collapsible: summary must be synchronous, since every render calls it.\n"
                    "  Fix: load async data in the host's on_load(), and read the result here."
                )
            if can_accept_positional(summary, 0) is False:
                raise TypeError(
                    f"Collapsible: summary callable {_describe_callback(summary)} "
                    f"cannot be called with no arguments.\n"
                    f"  Fix: take no parameters and close over the host's data; every "
                    f"render calls summary()."
                )
        _require_nonempty_str(key, f"Collapsible: key must be a non-empty str, got {key!r}")
        _check_composed_ids(
            "Collapsible",
            [f"{key}_trigger"],
            f"shorten key to at most {_CUSTOM_ID_MAX_CHARS - len('_trigger')} characters",
        )
        if not isinstance(expanded, bool):
            raise TypeError(
                f"Collapsible: expanded must be a bool or None, got {type(expanded).__name__}"
            )
        if not isinstance(trigger_first, bool):
            raise TypeError(
                f"Collapsible: trigger_first must be a bool, got {type(trigger_first).__name__}"
            )
        _check_button_styles("Collapsible", style=style, expanded_style=expanded_style)
        _check_emoji(f"Collapsible {key!r} emoji", emoji)
        _check_emoji(f"Collapsible {key!r} expanded_emoji", expanded_emoji)

        self._label = label
        self._reveal = reveal
        self._summary = summary
        self._expanded_label = expanded_label if expanded_label is not None else label
        self._style = style
        self._expanded_style = expanded_style
        self._emoji = emoji
        self._expanded_emoji = expanded_emoji if expanded_emoji is not None else emoji
        self._expanded = expanded
        self._trigger_first = trigger_first
        self._key = key
        self._view = None
        # A collapsible made during its view's render takes over the state of
        # the one it replaces: built anew each render, it would otherwise come
        # back collapsed, and a click would open only the old one.
        from ...theming.context import _rendering_part

        self._part = _rendering_part()
        before = _replaced(self._slot) if owned else None
        if before is not None:
            self._expanded = before._expanded

    # // ----( Override hook )---- // #

    async def on_toggle(self, expanded: bool) -> None:
        """Called with the new ``expanded`` value, after the flag flips and
        before the re-render.

        ``expanded`` is the post-flip state (``True`` once revealed, ``False``
        once collapsed). Default is a no-op. Override to fetch async data when
        expanded, log toggle events, or run validation on every open/close.
        An override that needs the host's data or helpers reads them through
        :attr:`host` (set by the time the trigger can be clicked). When it
        raises, the flag flips back, and the error is raised as a button
        callback's is.

        When the re-render does not land the flag flips back to match the
        screen, and this runs again with the old value.
        """
        return None

    # // ----( State )---- // #

    @property
    def _slot(self) -> tuple:
        """Where the host keeps the collapsible whose state this key shows, by tab or step."""
        return ("collapsible", self._key, self._part)

    @property
    def expanded(self) -> bool:
        """Whether the region is currently revealed."""
        return self._expanded

    def expand(self) -> None:
        """Reveal the region on the next render.

        Called while the host renders, it makes the build the one that sets
        the state: the collapsibles it builds under this key from then on
        start collapsed instead of taking the last one's state.
        """
        self._set_expanded(True)

    def collapse(self) -> None:
        """Hide the region on the next render.

        Called while the host renders, it makes the build the one that sets
        the state, as :meth:`expand` does.
        """
        self._set_expanded(False)

    def _set_expanded(self, expanded: bool) -> None:
        # The one a render has built since shows the state now.
        live = _live(self)
        if live._expanded != expanded:
            _note_changed(self._view, self._slot)
        self._expanded = live._expanded = expanded
        _note_stated(self._slot)

    @property
    def host(self) -> Optional[Any]:
        """The host ``StatefulLayoutView`` the collapsible is attached to, or ``None``.

        Read-only. ``on_toggle`` overrides read this to reach the host
        (loading data on expand, or calling its ``respond``) instead of
        reaching into ``_view``. ``None`` until the host renders: the
        capture happens on the first ``render(view)`` call, inside the
        host's own build.
        """
        return self._view

    def render(self, view) -> List[Any]:
        """Stash the host view and return the collapsible's components.

        Returns ``[trigger]`` while collapsed, or the trigger plus the
        ``reveal()`` content while expanded (ordered by ``trigger_first``).
        Splat the result into the host's tree::

            for item in self.disclosure.render(self):
                self.add_item(item)

        ``view`` must be the host ``StatefulLayoutView``; the trigger calls
        its ``build_ui`` / ``refresh`` on toggle. Returns the whole widget
        (trigger plus revealed content), unlike ``PaginatedRegion.controls``,
        which returns only its nav row while the host renders the content.
        """
        self._view = view
        _hold_state(view, self._slot, self)
        trigger = self._build_trigger()
        if not self._expanded:
            return [trigger]

        revealed = _as_frame_items(
            _require_sync_result(self._reveal(), "Collapsible", "reveal"), "Collapsible", "reveal"
        )
        return [trigger, *revealed] if self._trigger_first else [*revealed, trigger]

    def _build_trigger(self):
        """Return the trigger component for the current state.

        An ``action_section`` (Section + button accessory) when summary text
        is available, else a bare ``ActionRow(button)``.
        """
        # The trigger button relabels/restyles between collapsed and expanded.
        label = self._expanded_label if self._expanded else self._label
        style = self._expanded_style if self._expanded else self._style
        emoji = self._expanded_emoji if self._expanded else self._emoji
        custom_id = f"{self._key}_trigger"

        # With a summary, fuse the trigger into a Section beside its text via
        # action_section. Fall back to the bare button row when no summary is
        # set or the callable yields nothing (e.g. data not loaded yet) -- an
        # empty Section has no text to render.
        async def toggle(interaction):
            # A second click of one double-click would close what the first opened.
            await run_unless_repeat(trigger, lambda: self._toggle(interaction))

        if self._summary is not None:
            text = _require_sync_result(self._summary(), "Collapsible", "summary")
            if text and not _is_blank(text):
                section = action_section(
                    text,
                    label=label,
                    callback=toggle,
                    style=style,
                    emoji=emoji,
                    custom_id=custom_id,
                )
                trigger = section.accessory
                return section
        trigger = StatefulButton(
            label=label,
            style=style,
            emoji=emoji,
            custom_id=custom_id,
            callback=toggle,
        )
        return ActionRow(trigger)

    async def _toggle(self, interaction: discord.Interaction) -> None:
        previous = _live(self)._expanded
        self._expanded = not previous
        # The flip is the key's state now, so a collapsible the host's render
        # makes anew takes it from this one.
        _hold_state(self._view, self._slot, self)
        await _draw_move(
            self,
            previous,
            self._rerender,
            hook=self.on_toggle,
            name="on_toggle",
            now=lambda section: section._expanded,
            back=self._flip_back,
        )

    async def _rerender(self, move) -> "Optional[RenderOutcome]":
        ids = frozenset({f"{self._key}_trigger"})
        clicked = _items_with_ids(self._view, ids)
        outcome = await _rerender_host(self._view, self._slot)
        if getattr(self._view, "refresh_degraded", False):
            # The host's edit never reached Discord, and the toggle is put back.
            return outcome
        _warn_if_not_redrawn(self, ids, clicked)
        _warn_if_undone(
            self,
            lambda now: now._expanded == self._expanded,
            "expanded=, expand(), or collapse()",
            "on_toggle()",
        )
        return outcome

    def _flip_back(self, previous: bool) -> None:
        """Show ``previous`` again, and make it the state a rebuilt collapsible takes."""
        self._expanded = _live(self)._expanded = previous
        # The failed render may have drawn the new state into the tree.
        _note_changed(self._view, self._slot)
        _hold_state(self._view, self._slot, self)


# // ========================================( Media )======================================== // #


def gallery(
    *media: MediaInput,
    descriptions: Optional[Sequence[Optional[str]]] = None,
    spoilers: Optional[Sequence[Optional[bool]]] = None,
    id: Optional[int] = None,
) -> MediaGallery:
    """Build a MediaGallery from image references.

    Simplifies the ``MediaGallery(MediaGalleryItem(...), ...)`` nesting
    into a flat call.

    Args:
        *media: Image references (up to 10). Each accepts a URL string
            (remote or ``attachment://`` form), a
            :class:`discord.UnfurledMediaItem`, or a
            :class:`discord.File` instance whose ``.uri`` is used.
            File-backed references require the same ``discord.File``
            objects to be passed via ``view.send(files=[...])``.
        spoilers: Optional sequence of per-item spoiler flags, one per
            media reference. Matches the parallel-sequence shape
            ``descriptions`` uses. ``None``, or leaving the sequence out,
            takes a ``discord.File``'s own spoiler flag (else unblurred);
            ``False`` shows the item unblurred.
        descriptions: Optional sequence of descriptions matching each
            reference positionally. ``None``, or leaving the sequence out,
            takes a ``discord.File``'s own description (else none).

    Returns:
        A ``MediaGallery`` component.

    Example::

        gallery(
            "https://example.com/a.png",
            "https://example.com/b.png",
            descriptions=["First image", None],
        )
    """
    if not media:
        raise ValueError(
            "gallery: at least one media reference is required. Discord "
            "rejects empty MediaGallery components with HTTP 400 (1-10 "
            "items required)."
        )
    if len(media) > _MEDIA_GALLERY_MAX_ITEMS:
        raise ValueError(
            f"gallery: too many media references ({len(media)}); a MediaGallery holds at most "
            f"{_MEDIA_GALLERY_MAX_ITEMS}.\n"
            f"  Fix: split them across gallery() calls."
        )
    if isinstance(descriptions, str):
        raise TypeError(
            f"gallery: descriptions must be a sequence with one entry per media "
            f"reference, not a single string; got {descriptions!r}. A string has "
            f"a length of its own, so it would be counted as that many descriptions."
        )
    if descriptions is not None and len(descriptions) != len(media):
        raise ValueError(
            f"gallery: descriptions length ({len(descriptions)}) must match "
            f"media length ({len(media)}). Pad with None for references that "
            f"should have no description."
        )
    if spoilers is not None and len(spoilers) != len(media):
        raise ValueError(
            f"gallery: spoilers length ({len(spoilers)}) must match media "
            f"length ({len(media)}). Pad with False for references that "
            f"should render unblurred."
        )

    items = []
    for i, ref in enumerate(media):
        desc, spoiler = _file_extras(
            ref,
            descriptions[i] if descriptions is not None else None,
            spoilers[i] if spoilers is not None else None,
        )
        kwargs = {"media": _coerce_media_ref(ref, owner="gallery", param=f"media[{i}]")}
        if desc is not None:
            kwargs["description"] = desc
        if spoiler:
            kwargs["spoiler"] = True
        items.append(MediaGalleryItem(**kwargs))
    return _with_id(
        MediaGallery(*items),
        id,
        "gallery",
    )


def file_attachment(
    url: MediaInput,
    *,
    spoiler: Optional[bool] = None,
    id: Optional[int] = None,
) -> File:
    """Build a File component for attachment display.

    Completes the V2 media family alongside ``gallery()``. Discord
    renders the file as a downloadable card inline with the rest of the
    V2 content.

    Args:
        url: File reference: the ``attachment://<filename>`` form, a
            :class:`discord.File` instance whose ``.uri`` is used, or a
            :class:`discord.UnfurledMediaItem` carrying an
            ``attachment://`` URL. The same ``discord.File`` must travel
            via ``view.send(files=[...])`` or the view's ``get_files()``.
        spoiler: Whether to flag the file as a spoiler. ``None`` takes a
            ``discord.File``'s own spoiler flag, else ``False``.

    Returns:
        A ``File`` component ready to be added to a Container or
        ``StatefulLayoutView``.

    Raises:
        ValueError: ``url`` is empty, or names anything other than a file
            uploaded with the message. Discord's File component supports
            only ``attachment://`` references.
        TypeError: ``url`` is not a reference of a supported type.

    Example::

        card(
            "## Quarterly Report",
            file_attachment("attachment://q1_2026.pdf"),
            "Released April 15.",
        )
    """
    media = _coerce_media_ref(url, owner="file_attachment", param="url")
    target = _media_ref_url(media)
    if target is not None and not target.startswith(_ATTACHMENT_SCHEME):
        raise ValueError(
            f"file_attachment: url is {target!r}, and Discord's File component shows only "
            f"a file uploaded with the message.\n"
            f"  Fix: pass the discord.File itself, or '{_ATTACHMENT_SCHEME}<filename>' with "
            f"that file sent through send(files=[...]) or get_files(); show an image from "
            f"a link with gallery() or image_section()."
        )
    _, spoiler = _file_extras(url, None, spoiler)
    return _with_id(
        File(media=media, spoiler=spoiler),
        id,
        "file_attachment",
    )


# // ========================================( Grids )======================================== // #


AxisLabels = Union[Sequence[str], Literal["alpha", "numeric"], None]
CellKey = Union[int, Tuple[int, int]]


def _resolve_axis(
    labels: AxisLabels,
    length: int,
    axis_name: str,
) -> Optional[List[str]]:
    """Resolve an axis-label spec into a concrete list of strings.

    Returns ``None`` when no labels are desired. Raises ``ValueError``
    for preset caps, custom-sequence length mismatches, and a str that is
    no preset.
    """
    if labels is None:
        return None
    # Any other str would label one cell per character with nothing raised,
    # as a mistyped preset ("Alpha") would.
    if isinstance(labels, str) and labels not in ("alpha", "numeric"):
        raise ValueError(
            f"emoji_grid: {axis_name}={labels!r} is not a preset; the presets are 'alpha' "
            f"and 'numeric'.\n  Fix: pass a preset, or a list of labels."
        )
    if labels == "alpha":
        if length > 26:
            raise ValueError(
                f"emoji_grid: {axis_name}='alpha' labels up to 26, and the axis has "
                f"{length}.\n  Fix: pass a list of {length} labels."
            )
        return _ALPHA_LABELS[:length]
    if labels == "numeric":
        if length > 10:
            raise ValueError(
                f"emoji_grid: {axis_name}='numeric' labels up to 10 (keycap "
                f"1\ufe0f\u20e3 through \U0001f51f), and the axis has {length}.\n"
                f"  Fix: pass a list of {length} labels."
            )
        return list(_NUMERIC_LABELS[:length])
    # Custom sequence path. A label that is not a str would otherwise fail in
    # the render's str.join, naming neither the axis nor the label.
    try:
        resolved = list(labels)
    except TypeError:
        raise TypeError(
            f"emoji_grid: {axis_name} must be 'alpha', 'numeric', a list of labels, or None; "
            f"got {type(labels).__name__}.\n  Fix: pass one of those."
        ) from None
    for index, label in enumerate(resolved):
        if not isinstance(label, str):
            raise TypeError(
                f"emoji_grid: {axis_name}[{index}] is {type(label).__name__}; each label "
                f"must be a str.\n"
                f"  Fix: pass the labels as text, for example [str(n) for n in range(1, 13)]."
            )
    if len(resolved) != length:
        axis = axis_name.split("_")[0]
        raise ValueError(
            f"emoji_grid: {axis_name} has {len(resolved)} labels and the grid has "
            f"{length} {axis}s.\n  Fix: give one label per {axis}."
        )
    return resolved


class EmojiGrid(TextDisplay):
    """A string-rendered emoji board, packaged as a live ``TextDisplay``.

    ``EmojiGrid`` subclasses :class:`discord.ui.TextDisplay` so it plugs
    directly into any V2 container (``card()``, ``Container(...)``,
    a ``Section``'s text) with no wrapper. Cell mutation is eager:
    every ``__setitem__``, ``fill_rect``, or ``clear`` call rebuilds the
    ``content`` attribute, so the component always reflects the current
    state at send time.

    Axis labels are fully optional. The four combinations (no labels,
    row labels only, col labels only, both) are all legal. The top-left
    ``corner`` cell is only rendered when *both* ``row_labels`` and
    ``col_labels`` are set, since that is the only layout where the row
    and column header strips intersect. With col labels only, the
    header row is flush-aligned with the data rows (no leading cell).

    Cell keys accept either a flat integer index (``row * cols + col``)
    or a ``(row, col)`` tuple. Bulk assignment accepts any other iterable
    of keys and applies the same value to each; a two-item tuple is always
    one coordinate, so several cells go in a list. ``fill_rect`` takes
    either key form for its corners:

        grid[3] = "\U0001f525"
        grid[2, 5] = "\U0001f525"
        grid[[3, 4, 5]] = "\u2b1c"
        grid.fill_rect((0, 0), (2, 4), "\U0001f7e6")

    Args:
        rows: Number of play-area rows (>= 1).
        cols: Number of play-area columns (>= 1).
        fill: Default cell emoji. Applied to every cell at construction
            and used as the reset value for ``clear()``.
        row_labels: ``"alpha"`` (\U0001f1e6-\U0001f1ff, up to 26),
            ``"numeric"`` (1\ufe0f\u20e3-\U0001f51f, up to 10), a custom
            list of labels of length ``rows``, or ``None`` for no row
            prefix. Any other str raises ``ValueError``.
        col_labels: Same options as ``row_labels``, length ``cols``.
        corner: Top-left glyph rendered at the intersection of the row
            and column headers. Defaults to ``fill`` when both axes are
            labeled. Raises ``ValueError`` if supplied explicitly without
            both ``row_labels`` and ``col_labels``, since the corner has
            nowhere to render.
        cell_sep: String inserted between cells within a row and between
            the row label and the first cell. Defaults to a single space.
            Where it leaves two regional indicators touching (an empty
            ``cell_sep`` with ``"alpha"`` column labels), a zero-width space
            goes between them, since two that touch render as one flag.
    """

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        check_private_names(cls)

    def __init__(
        self,
        rows: int,
        cols: int,
        *,
        fill: str = _DEFAULT_FILL,
        row_labels: AxisLabels = None,
        col_labels: AxisLabels = None,
        corner: Optional[str] = None,
        cell_sep: str = " ",
    ) -> None:
        _require_int(
            rows, f"emoji_grid: rows must be an int of at least 1; got {rows!r}.", minimum=1
        )
        _require_int(
            cols, f"emoji_grid: cols must be an int of at least 1; got {cols!r}.", minimum=1
        )
        if not isinstance(fill, str):
            raise TypeError(f"emoji_grid: fill must be a str, got {type(fill).__name__}")
        # cell_sep joins every row and corner renders into the header, so a
        # non-string reaches str.join during __init__ and fails there rather
        # than here, where fill is already checked.
        if not isinstance(cell_sep, str):
            raise TypeError(f"emoji_grid: cell_sep must be a str, got {type(cell_sep).__name__}")
        if corner is not None and not isinstance(corner, str):
            raise TypeError(
                f"emoji_grid: corner must be a str or None, got {type(corner).__name__}"
            )

        self._rows = rows
        self._cols = cols
        self._fill = fill
        self._cell_sep = cell_sep
        self._row_labels = _resolve_axis(row_labels, rows, "row_labels")
        self._col_labels = _resolve_axis(col_labels, cols, "col_labels")

        if corner is not None and (self._row_labels is None or self._col_labels is None):
            raise ValueError(
                "emoji_grid: corner is only rendered when both row_labels and col_labels "
                "are set.\n"
                "  Fix: drop corner=, or pass labels for both axes."
            )
        self._corner = corner if corner is not None else fill

        # Flat cell buffer, row-major. All cells start at fill.
        self._cells: List[str] = [fill] * (rows * cols)

        # Initial content + construction-time length cap. TextDisplay must
        # be constructed with its initial content, so _render() runs before
        # super().__init__().
        rendered = self._render()
        if len(rendered) > _TEXTDISPLAY_MAX_CHARS:
            raise ValueError(
                f"emoji_grid: a {rows}x{cols} grid renders to {len(rendered)} characters, over "
                f"Discord's {_TEXTDISPLAY_MAX_CHARS}-character cap on one text display.\n"
                f"  Fix: use fewer rows or columns, or shorter cell text."
            )
        super().__init__(rendered)

    # -------------------- Read-only shape --------------------

    @property
    def rows(self) -> int:
        """Number of play-area rows (excludes any header row)."""
        return self._rows

    @property
    def cols(self) -> int:
        """Number of play-area columns (excludes any row-label column)."""
        return self._cols

    # -------------------- Key normalization --------------------

    def _normalize(self, key: CellKey) -> int:
        """Convert a cell key into a flat index, validating bounds."""
        if isinstance(key, int):
            if key < 0 or key >= self._rows * self._cols:
                raise IndexError(
                    f"emoji_grid: cell index {key} is out of range for a "
                    f"{self._rows}x{self._cols} grid"
                )
            return key
        if isinstance(key, tuple) and len(key) == 2:
            r, c = key
            if not isinstance(r, int) or not isinstance(c, int):
                several = (
                    "\n  Fix: pass a list of keys to set several cells."
                    if isinstance(r, tuple) or isinstance(c, tuple)
                    else ""
                )
                raise TypeError(
                    f"emoji_grid: tuple cell key must be (int, int), got {key!r}{several}"
                )
            if r < 0 or r >= self._rows or c < 0 or c >= self._cols:
                raise IndexError(
                    f"emoji_grid: cell coordinate ({r}, {c}) is out of range for a "
                    f"{self._rows}x{self._cols} grid"
                )
            return r * self._cols + c
        raise TypeError(
            f"emoji_grid: cell key must be int or (row, col) tuple, got {type(key).__name__}"
        )

    # -------------------- Cell API --------------------

    def __getitem__(self, key: CellKey) -> str:
        return self._cells[self._normalize(key)]

    def __setitem__(
        self,
        key: Union[CellKey, Iterable[CellKey]],
        value: str,
    ) -> None:
        if not isinstance(value, str):
            raise TypeError(f"emoji_grid: cell value must be str, got {type(value).__name__}")
        # Single key (int or 2-tuple) goes through _normalize directly.
        if isinstance(key, int) or (isinstance(key, tuple) and len(key) == 2):
            self._cells[self._normalize(key)] = value
        else:
            # Iterable of keys -- bulk assign, single rebuild at the end.
            try:
                keys = list(key)
            except TypeError as exc:
                raise TypeError(
                    f"emoji_grid: cell key must be int, (row, col) tuple, or an iterable of "
                    f"them, got {type(key).__name__}"
                ) from exc
            for k in keys:
                self._cells[self._normalize(k)] = value
        self.content = self._render()

    def fill_rect(
        self,
        top_left: CellKey,
        bottom_right: CellKey,
        value: str,
    ) -> None:
        """Assign ``value`` to every cell in the inclusive rectangle.

        Each corner is a cell key, a ``(row, col)`` tuple or a flat index,
        as for ``grid[key] = value``.
        """
        if not isinstance(value, str):
            raise TypeError(f"emoji_grid: cell value must be str, got {type(value).__name__}")
        r1, c1 = divmod(self._normalize(top_left), self._cols)
        r2, c2 = divmod(self._normalize(bottom_right), self._cols)
        if r1 > r2 or c1 > c2:
            raise ValueError(
                f"emoji_grid: fill_rect top_left {top_left} is below or right of "
                f"bottom_right {bottom_right}.\n"
                f"  Fix: pass the top-left corner first."
            )
        for r in range(r1, r2 + 1):
            for c in range(c1, c2 + 1):
                self._cells[r * self._cols + c] = value
        self.content = self._render()

    def clear(self) -> None:
        """Reset every cell to the original ``fill`` value."""
        self._cells = [self._fill] * (self._rows * self._cols)
        self.content = self._render()

    # -------------------- Rendering --------------------

    def _join(self, parts: List[str]) -> str:
        """Join one line's cells with ``cell_sep``.

        Two regional indicators that touch render as one flag, so with an
        empty ``cell_sep`` the alpha labels C and D would show the Congo's
        flag. Where one cell ends with a regional indicator and the next
        begins with one, a zero-width space goes between them.
        """
        line = ""
        for index, part in enumerate(parts):
            if index:
                line += self._cell_sep
                if _is_regional_indicator(line[-1:]) and _is_regional_indicator(part[:1]):
                    line += "\u200b"
            line += part
        return line

    def _render(self) -> str:
        lines: List[str] = []

        if self._col_labels is not None:
            # The corner cell is the intersection of the row and column
            # label strips -- it only has a place when both axes exist.
            # Without row labels the header is flush with the data rows.
            if self._row_labels is not None:
                header_cells = [self._corner] + list(self._col_labels)
            else:
                header_cells = list(self._col_labels)
            lines.append(self._join(header_cells))

        for r in range(self._rows):
            row_cells = self._cells[r * self._cols : (r + 1) * self._cols]
            if self._row_labels is not None:
                lines.append(self._join([self._row_labels[r]] + row_cells))
            else:
                lines.append(self._join(row_cells))

        return "\n".join(lines)


def emoji_grid(
    rows: int,
    cols: int,
    *,
    fill: str = _DEFAULT_FILL,
    row_labels: AxisLabels = None,
    col_labels: AxisLabels = None,
    corner: Optional[str] = None,
    cell_sep: str = " ",
    id: Optional[int] = None,
) -> EmojiGrid:
    """Build a string-rendered emoji grid as a live ``TextDisplay``.

    Thin factory over :class:`EmojiGrid`. Returns a subclass instance
    that can be dropped into any V2 container without a ``TextDisplay``
    wrapper::

        grid = emoji_grid(10, 10, fill="\U0001f7e6",
                          row_labels="alpha", col_labels="numeric")
        for idx in ship_cells:
            grid[idx] = "\u2b1c"
        card(grid, "Your fleet is ready.")

    See :class:`EmojiGrid` for the full parameter reference.
    """
    return _with_id(
        EmojiGrid(
            rows,
            cols,
            fill=fill,
            row_labels=row_labels,
            col_labels=col_labels,
            corner=corner,
            cell_sep=cell_sep,
        ),
        id,
        "emoji_grid",
    )


def button_grid(
    rows: int,
    cols: int,
    cell_factory: Callable[[int, int], discord.ui.Button],
) -> List[ActionRow]:
    """Pack a rectangular button grid into ``ActionRow`` components.

    ``cell_factory(row, col)`` is called once per cell and must return a
    fully-built :class:`discord.ui.Button` (including any callback,
    label, style, and ``disabled`` state). The helper owns the iteration
    and ``ActionRow`` packing; per-cell logic stays in user code.

    An ActionRow holds at most 5 buttons, so ``cols`` falls in ``1..5``.
    A LayoutView message holds at most 40 components, and each grid row is
    an ActionRow plus its buttons, so ``rows`` may run to ``40 // (cols + 1)``:
    6 rows of 5, 8 of 4, 20 of 1. The rest of the view's tree counts toward
    the same 40. Non-square rectangles (e.g. 3x5, 2x4) are supported.

    Args:
        rows: Number of button rows.
        cols: Number of buttons per row (1-5).
        cell_factory: Callable that produces a ``Button`` for each cell.

    Returns:
        A list of ``ActionRow`` components, one per row, ready to be
        appended to a ``LayoutView`` or spread into ``card(*rows, ...)``.

    Raises:
        TypeError: ``rows`` or ``cols`` is not an int, or ``cell_factory``
            cannot be called or does not return a ``Button``.
        ValueError: ``cols`` is outside ``1..5``, or the grid alone passes
            the 40-component cap.
    """
    _require_int(
        cols,
        f"button_grid: cols must be an int from 1 to {_ACTION_ROW_MAX_ITEMS}, the buttons "
        f"one ActionRow holds; got {cols!r}.",
        minimum=1,
        maximum=_ACTION_ROW_MAX_ITEMS,
    )
    most = MAX_MESSAGE_COMPONENTS // (cols + 1)
    _require_int(
        rows,
        f"button_grid: rows must be an int from 1 to {most} for {cols} column(s), since "
        f"each row is an ActionRow plus its buttons and a message holds at most "
        f"{MAX_MESSAGE_COMPONENTS} components; got {rows!r}.",
        minimum=1,
        maximum=most,
    )
    _require_callable("button_grid: cell_factory", cell_factory)

    action_rows: List[ActionRow] = []
    for r in range(rows):
        buttons = []
        for c in range(cols):
            btn = cell_factory(r, c)
            # Every cell, not only the first: a ``None`` left for a gap would
            # otherwise fail inside ActionRow without naming the cell.
            if not isinstance(btn, discord.ui.Button):
                raise TypeError(
                    f"button_grid: cell_factory must return a discord.ui.Button, got "
                    f"{type(btn).__name__} for (row={r}, col={c})"
                )
            buttons.append(btn)
        action_rows.append(ActionRow(*buttons))
    return action_rows
