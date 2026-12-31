# // ========================================( Modules )======================================== // #


from typing import Any, List, Tuple, Type, Union

from discord.ui import (
    ActionRow,
    Button,
    Checkbox,
    CheckboxGroup,
    Container,
    DynamicItem,
    File,
    FileUpload,
    Label,
    LayoutView,
    MediaGallery,
    Modal,
    RadioGroup,
    Section,
    Select,
    Separator,
    TextDisplay,
    TextInput,
    Thumbnail,
    View,
)
from discord.ui.select import BaseSelect
from discord.ui.view import BaseView

from ..components.types import (
    MAX_COMPONENT_ID,
    MAX_MEDIA_DESCRIPTION_CHARACTERS,
    MAX_SELECT_OPTIONS,
)
from ..utils.guards import (
    _ACTION_ROW_MAX_ITEMS,
    _ATTACHMENT_SCHEME,
    _BUTTON_LABEL_MAX_CHARS,
    _CUSTOM_ID_MAX_CHARS,
    _MEDIA_GALLERY_MAX_ITEMS,
    _OPTION_TEXT_MAX_CHARS,
    _SELECT_PLACEHOLDER_MAX,
    _SELECT_VALUES_MAX,
    _TEXTDISPLAY_MAX_CHARS,
    _check_emoji,
    _check_modal_items,
    _check_text_total,
    _is_blank,
)

# Modal-only item types. discord.py accepts them anywhere in a LayoutView
# tree and Discord rejects them at send, so every tree position checks them.
_MODAL_ONLY_TYPES: Tuple[Type, ...] = (
    Label,
    TextInput,
    RadioGroup,
    CheckboxGroup,
    Checkbox,
    FileUpload,
)

# Discord's component reference: at least one media gallery item (the most
# is utils.guards' _MEDIA_GALLERY_MAX_ITEMS). discord.py checks neither.
_MEDIA_GALLERY_MIN_ITEMS = 1

# Link-button URL cap. Discord's component reference limits a button's
# ``url`` to 512 characters, and discord.py stores it unchecked, same as
# the label.
_BUTTON_URL_MAX = 512

# Discord: a Section holds one to three child components; the accessory is a
# separate field. discord.py's add_item already refuses a fourth child, so
# only the minimum is checked here.
_SECTION_MIN_CHILDREN = 1

# Discord documents no Container child count; an empty one renders nothing,
# so one child is required. The only cap is the message's 40-component
# total, which discord.py enforces at add_item.
_CONTAINER_MIN_CHILDREN = 1

# An empty ActionRow renders nothing. A select must have its row to itself,
# which discord.py misses when the select is added first.
_ACTION_ROW_MIN_CHILDREN = 1

# // ========================================( Every Check )======================================== // #


def validate_view(view: Union[View, LayoutView, Modal]) -> None:
    """Raise ``ValueError`` when Discord would refuse this view, plain discord.py ones included.

    A library view runs these checks at every send and edit. A plain
    ``discord.ui.LayoutView`` or ``discord.ui.View`` gets none of them, so a
    tree Discord refuses is found when it is posted. This runs them on any
    view, with no connection::

        from cascadeui import validate_view

        def test_the_fullest_summary_fits():
            validate_view(summary_card(entries=longest_entries()))

    A modal is checked as it is when a library view opens it. A library view
    is checked by its own :meth:`validate`, so its ``validate_placement`` and a
    persistent panel's ``custom_id`` rule apply.

    Not checked: whether a file an ``attachment://`` reference names is sent
    along, since the files travel with the send.

    Args:
        view: The view or modal, with its components added.

    Raises:
        TypeError: The argument is no view, such as a component or a view class.
        ValueError: The first violation found, naming the component and the fix.
    """
    from .base import _StatefulMixin

    if isinstance(view, _StatefulMixin):
        view.validate()
    elif isinstance(view, Modal):
        _check_modal_items(view)
    elif isinstance(view, BaseView):
        run_checks(view, placement=isinstance(view, LayoutView))
    else:
        given = f"the class {view.__name__}" if isinstance(view, type) else type(view).__name__
        raise TypeError(
            f"validate_view expects a view or a modal, got {given}.\n"
            f"  Fix: pass a built view, with its components added."
        )


def run_checks(view, *, placement: bool) -> None:
    """Run every check on ``view``'s tree, the V2 placement walk only where ``placement`` asks.

    The V2 walk goes first: its message for an overlong custom_id or option
    value names the component's path, which the walks after it cannot. Those
    run on every tree, since Discord refuses what they find in either version.
    The text total goes last, so one text too long is named rather than summed.
    """
    if placement:
        validate_placement(view)
    else:
        validate_text_caps(view)
    validate_unique_custom_ids(view)
    # ``id`` is legal on every component in either tree, so a V1 view can
    # carry a duplicate just as a V2 one can.
    validate_unique_ids(view)
    validate_unique_option_values(view)
    validate_select_bounds(view)
    validate_button_faces(view)
    validate_text_total(view)


def validate_text_total(view) -> None:
    """Raise ``ValueError`` when a V2 view's text displays together pass Discord's cap.

    No one text has to be over its own cap for the sum to cross the
    message's. Discord refuses such a message with HTTP 400 (code 50035,
    "Components displayable text size exceeds maximum size of 4000"), which
    names no component; discord.py counts the text and raises nothing.
    """
    if isinstance(view, LayoutView):
        _check_text_total(
            type(view).__name__,
            view.walk_children(),
            holder="message",
            fix="shorten the text, page a long list, or move part of it to a second message.",
        )


# // ========================================( V2 Placement Validator )======================================== // #


def validate_placement(view) -> None:
    """Walk the V2 component tree, raise ``ValueError`` on first violation.

    discord.py validates ``isinstance(item, Item)`` plus a few hard size
    limits. Most placement rules (Section accessory type, Container
    nesting, top-level types) are enforced only by Discord's API server
    at send time, returning HTTP 400 with terse error text far from the
    construction site. This walker catches the same violations earlier
    and raises a clear ``ValueError`` naming the violation, the path
    through the tree, and the suggested fix.

    Called from ``_send_pipeline`` before the Discord HTTP round-trip.
    Subclasses can opt out by setting ``validate_placement = False`` on
    the view class -- the recommended use is for trees that exercise a
    composition discord.py / Discord has updated to allow that the
    validator has not caught up to yet.

    Args:
        view: The ``LayoutView`` (or ``StatefulLayoutView`` subclass)
            whose component tree should be validated.

    Raises:
        ValueError: First placement violation encountered. Subsequent
            violations in the same tree are not reported -- fix the
            first one and re-validate.
    """
    # A components-v2 message must carry at least one top-level component.
    # An empty tree is the one size-violation the per-child walk below
    # cannot reach, since the loop no-ops on empty children.
    if not view.children:
        # A view with no build_ui() is told where content belongs, since a fix
        # naming a build_ui() it never wrote points at the wrong hook. Every
        # library view has on_load(); the last branch serves a plain
        # discord.py LayoutView handed to validate_placement().
        if callable(getattr(view, "build_ui", None)):
            fix = "add at least one top-level component in build_ui() (e.g. a card())."
        elif getattr(view, "_persistent", False) is True:
            # A restore runs no on_load(), so on_load() is no home for a panel's controls.
            fix = (
                "build the panel's content (e.g. a card()) in __init__ or build_ui(): a restore "
                "after a restart draws from those and runs no on_load()."
            )
        elif callable(getattr(view, "on_load", None)):
            fix = (
                "build the view's content (e.g. a card()) in on_load() or build_ui(). "
                "The library runs on_load() before every send, push, and pop."
            )
        else:
            fix = "add at least one top-level component (e.g. a card())."
        raise ValueError(
            f"Invalid V2 placement: {type(view).__name__} has no top-level "
            f"components (a components-v2 message requires at least 1).\n"
            f"  Path: {type(view).__name__}\n"
            f"  Discord rejects this composition with HTTP 400.\n"
            f"  Fix: {fix} Render a placeholder card when the view would "
            f"otherwise be empty."
        )

    root_path: List[str] = [type(view).__name__]
    for index, child in enumerate(view.children):
        child_path = root_path + [f"{type(child).__name__}[{index}]"]
        _validate_top_level(child, child_path)


# The prefix the V2 walk's messages carry, and the one the cap walk that
# runs for every other tree uses.
_V2_PLACEMENT = "Invalid V2 placement"
_ANY_TREE = "Invalid component"


# // ========================================( Layer Walkers )======================================== // #


def _unwrap(item):
    """The component a ``DynamicItem`` carries, which is what Discord receives."""
    return item.item if isinstance(item, DynamicItem) else item


def _validate_top_level(item, path: List[str]) -> None:
    """LayoutView top-level child rules.

    Legal: Container, Section, TextDisplay, MediaGallery, File,
    Separator, ActionRow. Standalone Button / Select / Thumbnail are
    rejected -- Buttons and Selects belong inside an ActionRow, and
    Thumbnail is only legal as a Section accessory. Modal-only types
    (Label, TextInput, RadioGroup, CheckboxGroup, Checkbox, FileUpload) are
    rejected with a directed message pointing at the Modal subsystem.
    """
    item = _unwrap(item)
    if isinstance(item, Container):
        _validate_container(item, path)
        return
    if isinstance(item, Section):
        _validate_section(item, path)
        return
    if isinstance(item, ActionRow):
        _validate_action_row(item, path)
        return
    if isinstance(item, MediaGallery):
        _check_media_gallery_size(item, path)
        _check_media_gallery_items(item, path)
        return
    if isinstance(item, TextDisplay):
        _check_textdisplay_size(item, path)
        return
    # File carries a media reference to check and Separator does not, so each
    # has its own branch.
    if isinstance(item, File):
        _check_media(getattr(item, "media", None), path, "File")
        _check_file_media(item, path)
        return
    if isinstance(item, Separator):
        return
    if isinstance(item, _MODAL_ONLY_TYPES):
        _raise_placement_error(
            path,
            type(item).__name__,
            "LayoutView",
            f"add it to a modal instead; {type(item).__name__} is a modal-only component.",
        )
    if isinstance(item, Button):
        _raise_placement_error(
            path,
            "Button",
            "LayoutView",
            "wrap the Button in an ActionRow before adding it to the LayoutView.",
        )
    if isinstance(item, BaseSelect):
        _raise_placement_error(
            path,
            type(item).__name__,
            "LayoutView",
            "wrap the Select in an ActionRow before adding it to the LayoutView.",
        )
    if isinstance(item, Thumbnail):
        _raise_placement_error(
            path,
            "Thumbnail",
            "LayoutView",
            "pass it as a Section's accessory, as image_section() does.",
        )
    # Unknown Item subclass: silently allow. Could be a future Discord
    # type that the matrix has not been updated for yet.


def _validate_container(container: Container, path: List[str]) -> None:
    """Container child rules.

    Legal: ActionRow, TextDisplay, Section, MediaGallery, File,
    Separator. Container nesting is rejected. Standalone interactive
    components (Button, Select), Thumbnail, and Modal-only types are
    rejected. Container must hold at least one child (library-imposed
    -- Discord does not document a per-Container child cap; the
    message-level 40-component recursive total is the only documented
    Discord-level cap and is enforced separately at send time by
    Discord's API server).
    """
    _check_container_size(container, path)
    for index, child in enumerate(container.children):
        child_path = path + [f"{type(child).__name__}[{index}]"]
        child = _unwrap(child)
        if isinstance(child, Container):
            _raise_placement_error(
                child_path,
                "Container",
                "Container",
                "move the inner Container's children up to the outer one, or add the inner "
                "Container to the LayoutView itself; Containers cannot nest.",
            )
        if isinstance(child, Section):
            _validate_section(child, child_path)
            continue
        if isinstance(child, MediaGallery):
            _check_media_gallery_size(child, child_path)
            _check_media_gallery_items(child, child_path)
            continue
        if isinstance(child, ActionRow):
            _validate_action_row(child, child_path)
            continue
        if isinstance(child, TextDisplay):
            _check_textdisplay_size(child, child_path)
            continue
        if isinstance(child, File):
            _check_media(getattr(child, "media", None), child_path, "File")
            _check_file_media(child, child_path)
            continue
        if isinstance(child, Separator):
            continue
        if isinstance(child, _MODAL_ONLY_TYPES):
            _raise_placement_error(
                child_path,
                type(child).__name__,
                "Container",
                f"add it to a modal instead; {type(child).__name__} is a modal-only component.",
            )
        if isinstance(child, Button):
            _raise_placement_error(
                child_path,
                "Button",
                "Container",
                "wrap the Button in an ActionRow before adding it to the Container.",
            )
        if isinstance(child, BaseSelect):
            _raise_placement_error(
                child_path,
                type(child).__name__,
                "Container",
                "wrap the Select in an ActionRow before adding it to the Container.",
            )
        if isinstance(child, Thumbnail):
            _raise_placement_error(
                child_path,
                "Thumbnail",
                "Container",
                "pass it as a Section's accessory, as image_section() does.",
            )
        # Unknown Item subclass: silently allow.


def _validate_section(section: Section, path: List[str]) -> None:
    """Section rules.

    Children must all be ``TextDisplay`` (strings auto-wrap at the
    discord.py layer). The ``components`` field is documented as 1-3
    children; discord.py enforces the upper bound at construction so
    the validator only enforces the lower bound (empty Section). The
    accessory is a separate field and does not count toward the cap.
    Accessory must be ``Button`` or ``Thumbnail``. A ``Section`` whose
    children include another ``Section`` is rejected -- Discord rejects
    nested Sections at HTTP send. Unknown Item subclasses pass silently
    to leave headroom for future Discord types the matrix has not been
    updated for yet.
    """
    _check_section_size(section, path)
    for index, child in enumerate(section.children):
        child_path = path + [f"children[{index}]({type(child).__name__})"]
        if isinstance(child, Section):
            _raise_placement_error(
                child_path,
                "Section",
                "Section",
                "add the inner Section beside the outer one, or give the outer one its text "
                "as a TextDisplay; Sections cannot nest.",
            )
        if isinstance(child, TextDisplay):
            _check_textdisplay_size(child, child_path)
            continue
        # Children that are clearly wrong-domain raise; truly unknown
        # types pass through so a future Discord type does not break.
        if isinstance(
            child,
            (Container, ActionRow, MediaGallery, File, Separator, Thumbnail, Button, BaseSelect),
        ) or isinstance(child, _MODAL_ONLY_TYPES):
            _raise_placement_error(
                child_path,
                type(child).__name__,
                "Section.children",
                "add it beside the Section; a Section takes only text (TextDisplay or a string) "
                "and one accessory.",
            )

    accessory = _unwrap(section.accessory)
    if isinstance(accessory, Button):
        _check_button_label(accessory, path + [f"accessory({type(accessory).__name__})"])
        return
    if isinstance(accessory, Thumbnail):
        # After the children loop above, so a Section carrying both an empty
        # text child and an empty thumbnail still reports the text first.
        accessory_path = path + [f"accessory({type(accessory).__name__})"]
        _check_media(getattr(accessory, "media", None), accessory_path, "Thumbnail")
        _check_media_description(accessory, accessory_path, "Thumbnail")
        return
    # Known wrong-domain accessory types raise with a directed message.
    # Truly unknown Item subclasses pass through -- Discord may add a
    # third accessory kind, and the matrix should not lock that out.
    if isinstance(
        accessory,
        (Container, Section, ActionRow, MediaGallery, File, Separator, TextDisplay, BaseSelect),
    ) or isinstance(accessory, _MODAL_ONLY_TYPES):
        accessory_path = path + [f"accessory({type(accessory).__name__})"]
        _raise_placement_error(
            accessory_path,
            type(accessory).__name__,
            "Section.accessory",
            "pass a Button or a Thumbnail as the accessory: image_section() builds a Section "
            "with a Thumbnail, and action_section(), toggle_section(), and link_section() one "
            "with a Button.",
        )


def _validate_action_row(row: ActionRow, path: List[str]) -> None:
    """ActionRow rules.

    Children must be ``Button`` or ``Select``, a ``DynamicItem`` checked
    as the one it carries. Known wrong-domain types (Container, Section,
    etc.) raise with a directed message; unknown Item subclasses pass
    through to leave headroom for future Discord types. Empty rows and
    rows holding a select beside anything else are rejected per
    Discord's documented contract; discord.py refuses a sixth child.
    """
    _check_action_row_size(row, path)
    for index, child in enumerate(row.children):
        child_path = path + [f"{type(child).__name__}[{index}]"]
        child = _unwrap(child)
        if isinstance(child, Button):
            _check_button_label(child, child_path)
            continue
        if isinstance(child, BaseSelect):
            _check_select_text(child, child_path)
            continue
        if isinstance(
            child,
            (Container, Section, ActionRow, MediaGallery, File, Separator, TextDisplay, Thumbnail),
        ) or isinstance(child, _MODAL_ONLY_TYPES):
            _raise_placement_error(
                child_path,
                type(child).__name__,
                "ActionRow",
                "add it outside the row; an ActionRow takes only Buttons and Selects.",
            )
        # Unknown Item subclass: silently allow.


# // ========================================( Cap Helpers )======================================== // #


def _check_textdisplay_size(item: TextDisplay, path: List[str]) -> None:
    """Reject a ``TextDisplay`` whose content is empty or over the 4000-char cap.

    discord.py stores ``content`` as a plain string with no length check, so
    both an oversized body and an empty one construct cleanly and fail only at
    HTTP send, far from where they were built. The validator catches them here
    at the same seams it catches the MediaGallery cap.

    The empty case is the more damaging of the two because it is
    data-triggered: a formatter hook that returns ``""`` for one entry whose
    optional fields all happened to be absent fails the entire message, not
    just its own row. Checking both bounds also makes TextDisplay symmetric
    with the container types, whose minimum child counts are already enforced.
    """
    content = getattr(item, "content", None)
    # discord.py stores the content unvalidated, so a non-string can arrive
    # here. A length cap means nothing for it, and a TypeError from a
    # pre-flight check is worse than the 400.
    if not isinstance(content, str):
        return
    length = len(content)
    if _is_blank(content):
        raise ValueError(
            f"Invalid V2 placement: TextDisplay content is empty or only whitespace.\n"
            f"  Path: {' -> '.join(path)}\n"
            f"  Discord requires a non-empty content on a text display and "
            f"rejects the whole message with HTTP 400, so one blank line takes "
            f"down every component beside it.\n"
            f"  Fix: skip the TextDisplay when its text is empty, rather than "
            f"adding it with an empty string."
        )
    if length > _TEXTDISPLAY_MAX_CHARS:
        raise ValueError(
            f"Invalid V2 placement: TextDisplay content is {length} characters, "
            f"over Discord's {_TEXTDISPLAY_MAX_CHARS}-character cap.\n"
            f"  Path: {' -> '.join(path)}\n"
            f"  Discord rejects this composition with HTTP 400.\n"
            f"  Fix: shorten the text, page it, or move part of it to a second message. "
            f"Splitting it into several still counts as one total."
        )


def _check_custom_id(item: Any, path: List[str], prefix: str = _V2_PLACEMENT) -> None:
    """Reject an interactive component whose ``custom_id`` is over the cap.

    The last line of defense for the id that actually ships. The builders
    that compose ids check their own arithmetic, but a hand-built id, a
    composite's long ``key=``, or a caller's own string reaches Discord
    unchecked otherwise, and an oversized id fails as an HTTP 400 that
    names no component.
    """
    custom_id = getattr(item, "custom_id", None)
    if custom_id is None or len(custom_id) <= _CUSTOM_ID_MAX_CHARS:
        return
    raise ValueError(
        f"{prefix}: {type(item).__name__} custom_id is "
        f"{len(custom_id)} characters, over Discord's "
        f"{_CUSTOM_ID_MAX_CHARS}-character cap.\n"
        f"  Path: {' -> '.join(path)}\n"
        f"  Discord rejects this composition with HTTP 400.\n"
        f"  Fix: shorten the custom_id to {_CUSTOM_ID_MAX_CHARS} characters or fewer."
    )


def _check_button_label(button: Button, path: List[str], prefix: str = _V2_PLACEMENT) -> None:
    """Reject a ``Button`` whose label exceeds Discord's 80-char cap.

    discord.py stores ``label`` as a plain string with no length check, so an
    oversized label constructs cleanly and fails only at HTTP send, far from
    where it was built. The validator catches it here at every seam a Button is
    visited: ActionRow children and Section accessories.
    """
    _check_custom_id(button, path, prefix)
    url = getattr(button, "url", None)
    if isinstance(url, str):
        # Same reasoning as the media check: a URL is machine-consumed, so a
        # blank one cannot resolve and ships to be rejected as a form error
        # naming no component.
        if not url.strip():
            raise ValueError(
                f"{prefix}: Button url is empty.\n"
                f"  Path: {' -> '.join(path)}\n"
                f"  Discord rejects this composition with HTTP 400.\n"
                f"  Fix: supply a non-empty URL, or drop the url to make it "
                f"an ordinary button."
            )
        if len(url) > _BUTTON_URL_MAX:
            raise ValueError(
                f"{prefix}: Button url is {len(url)} characters, "
                f"over Discord's {_BUTTON_URL_MAX}-character cap.\n"
                f"  Path: {' -> '.join(path)}\n"
                f"  Discord rejects this composition with HTTP 400.\n"
                f"  Fix: shorten the URL to {_BUTTON_URL_MAX} characters or "
                f"fewer."
            )
    label = getattr(button, "label", None)
    if not isinstance(label, str):
        return
    length = len(label)
    if length > _BUTTON_LABEL_MAX_CHARS:
        raise ValueError(
            f"{prefix}: Button label is {length} characters, "
            f"over Discord's {_BUTTON_LABEL_MAX_CHARS}-character cap.\n"
            f"  Path: {' -> '.join(path)}\n"
            f"  Discord rejects this composition with HTTP 400.\n"
            f"  Fix: shorten the Button label to {_BUTTON_LABEL_MAX_CHARS} characters or fewer."
        )


def _check_select_text(select: BaseSelect, path: List[str], prefix: str = _V2_PLACEMENT) -> None:
    """Reject a select whose placeholder or option text exceeds Discord's caps.

    Discord limits a select's ``placeholder`` to 150 characters and each
    ``SelectOption``'s ``label``, ``value``, and ``description`` to 100
    characters. discord.py stores all four as plain strings with no length
    check, so oversized text constructs cleanly and fails only at HTTP send.
    Auto-populated selects (User / Role / Channel / Mentionable) and unknown
    select types expose no ``options``, so that read defaults to an empty list.
    """
    _check_custom_id(select, path, prefix)
    placeholder = getattr(select, "placeholder", None)
    if isinstance(placeholder, str) and len(placeholder) > _SELECT_PLACEHOLDER_MAX:
        raise ValueError(
            f"{prefix}: Select placeholder is {len(placeholder)} characters, "
            f"over Discord's {_SELECT_PLACEHOLDER_MAX}-character cap.\n"
            f"  Path: {' -> '.join(path)}\n"
            f"  Discord rejects this composition with HTTP 400.\n"
            f"  Fix: shorten the Select placeholder to {_SELECT_PLACEHOLDER_MAX} characters or fewer."
        )
    for index, option in enumerate(getattr(select, "options", [])):
        option_path = path + [f"options[{index}]"]
        label = getattr(option, "label", None)
        # ``label`` and ``value`` are required and displayed, the same shape
        # TextDisplay.content has, and the same data-triggered failure: an
        # option built from a record whose name field happens to be blank
        # fails the whole select, not just its own row.
        # Discord refuses a label of whitespace alone too; a blank value is left to Discord.
        for field, text, blank in (
            ("label", label, _is_blank(label)),
            ("value", getattr(option, "value", None), None),
        ):
            if blank or (isinstance(text, str) and len(text) == 0):
                raise ValueError(
                    f"{prefix}: SelectOption {field} is "
                    f"{'empty or only whitespace' if blank else 'empty'}.\n"
                    f"  Path: {' -> '.join(option_path)}\n"
                    f"  Discord requires a non-empty {field} on every select "
                    f"option and rejects the whole message with HTTP 400.\n"
                    f"  Fix: skip the option when its {field} is empty, or "
                    f"supply a placeholder string."
                )
        _check_emoji(
            f"{prefix}: SelectOption {label!r} ({' -> '.join(option_path)})",
            getattr(option, "emoji", None),
        )
        if isinstance(label, str) and len(label) > _OPTION_TEXT_MAX_CHARS:
            raise ValueError(
                f"{prefix}: SelectOption label is {len(label)} characters, "
                f"over Discord's {_OPTION_TEXT_MAX_CHARS}-character cap.\n"
                f"  Path: {' -> '.join(option_path)}\n"
                f"  Discord rejects this composition with HTTP 400.\n"
                f"  Fix: shorten the SelectOption label to {_OPTION_TEXT_MAX_CHARS} characters or fewer."
            )
        value = getattr(option, "value", None)
        if isinstance(value, str) and len(value) > _OPTION_TEXT_MAX_CHARS:
            raise ValueError(
                f"{prefix}: SelectOption value is {len(value)} characters, "
                f"over Discord's {_OPTION_TEXT_MAX_CHARS}-character cap.\n"
                f"  Path: {' -> '.join(option_path)}\n"
                f"  Discord rejects this composition with HTTP 400.\n"
                f"  Fix: shorten the SelectOption value to {_OPTION_TEXT_MAX_CHARS} characters or fewer."
            )
        description = getattr(option, "description", None)
        if isinstance(description, str) and len(description) > _OPTION_TEXT_MAX_CHARS:
            raise ValueError(
                f"{prefix}: SelectOption description is {len(description)} "
                f"characters, over Discord's {_OPTION_TEXT_MAX_CHARS}-character cap.\n"
                f"  Path: {' -> '.join(option_path)}\n"
                f"  Discord rejects this composition with HTTP 400.\n"
                f"  Fix: shorten the SelectOption description to {_OPTION_TEXT_MAX_CHARS} "
                f"characters or fewer."
            )


def _check_media(media, path: List[str], component: str) -> None:
    """Reject a media reference Discord cannot resolve.

    discord.py normalizes every media assignment to an
    ``UnfurledMediaItem`` and stores its ``url`` unvalidated, so an empty
    reference constructs cleanly from a raw primitive and from a
    post-construction mutation the builders never see. Discord then
    rejects the whole message with a form error naming a serialized index
    rather than a component.

    Whitespace-only is rejected alongside empty, as it is for a text
    display, a button label, and an option label: a URL is machine-consumed,
    so a blank one cannot resolve under any reading of Discord's contract.

    The type is established before the value: ``media`` is only a string
    once discord.py has normalized it, and a ``_raw_construct`` path can
    leave anything there.
    """
    url = getattr(media, "url", None)
    if not isinstance(url, str) or url.strip():
        return
    raise ValueError(
        f"Invalid V2 placement: {component} media URL is empty.\n"
        f"  Path: {' -> '.join(path)}\n"
        f"  Discord rejects this composition with HTTP 400.\n"
        f"  Fix: supply a non-empty URL or attachment:// reference, or drop "
        f"the component when there is no media to show."
    )


def _check_file_media(item, path: List[str]) -> None:
    """Reject a File component naming anything but a file uploaded with the message.

    Discord's File component supports only ``attachment://`` references, and
    discord.py stores any URL unchecked. An empty URL is ``_check_media``'s.
    """
    url = getattr(getattr(item, "media", None), "url", None)
    if not isinstance(url, str) or not url.strip() or url.startswith(_ATTACHMENT_SCHEME):
        return
    raise ValueError(
        f"Invalid V2 placement: File media URL is {url!r}.\n"
        f"  Path: {' -> '.join(path)}\n"
        f"  Discord's File component shows only a file uploaded with the message.\n"
        f"  Fix: reference the file as '{_ATTACHMENT_SCHEME}<filename>' and send it "
        f"with the view, or show an image from a link with a MediaGallery or Thumbnail."
    )


def _check_media_description(obj, path: List[str], component: str) -> None:
    """Reject media alt text over Discord's documented cap.

    discord.py stores the description unchecked, and its docstrings give a
    smaller cap (256) than Discord's component reference (1024).
    """
    description = getattr(obj, "description", None)
    if not isinstance(description, str) or len(description) <= MAX_MEDIA_DESCRIPTION_CHARACTERS:
        return
    raise ValueError(
        f"Invalid V2 placement: {component} description is "
        f"{len(description)} characters, over Discord's "
        f"{MAX_MEDIA_DESCRIPTION_CHARACTERS}-character cap.\n"
        f"  Path: {' -> '.join(path)}\n"
        f"  Discord rejects this composition with HTTP 400.\n"
        f"  Fix: shorten the description to {MAX_MEDIA_DESCRIPTION_CHARACTERS} "
        f"characters or fewer (MAX_MEDIA_DESCRIPTION_CHARACTERS)."
    )


def _check_media_gallery_items(gallery: MediaGallery, path: List[str]) -> None:
    """Check every gallery item's media reference and alt text.

    A MediaGalleryItem is not a walkable child, so nothing else in the walk
    reaches it. The path names the index so a ten-image gallery reports
    which one is wrong.
    """
    for index, item in enumerate(gallery.items):
        item_path = path + [f"items[{index}]"]
        _check_media(getattr(item, "media", None), item_path, "MediaGalleryItem")
        _check_media_description(item, item_path, "MediaGalleryItem")


def _check_media_gallery_size(gallery: MediaGallery, path: List[str]) -> None:
    """Reject a ``MediaGallery`` outside Discord's 1-10 item range.

    discord.py 2.7.x enforces the 10-item cap on post-construction
    mutations (``add_item`` / ``append_item`` / ``insert_item_at`` and
    the ``items`` setter all raise), but ``MediaGallery.__init__``
    routes through ``MediaGalleryComponent._raw_construct`` which
    bypasses validation. ``MediaGallery(*items)`` with eleven or more
    items therefore constructs cleanly and only fails at HTTP send.
    Empty galleries pass discord.py entirely and likewise fail at send.
    The validator catches both shapes here.
    """
    count = len(gallery.items)
    if count < _MEDIA_GALLERY_MIN_ITEMS:
        raise ValueError(
            f"Invalid V2 placement: MediaGallery has no items "
            f"(Discord requires {_MEDIA_GALLERY_MIN_ITEMS}-"
            f"{_MEDIA_GALLERY_MAX_ITEMS} items).\n"
            f"  Path: {' -> '.join(path)}\n"
            f"  Discord rejects this composition with HTTP 400.\n"
            f"  Fix: add at least one MediaGalleryItem, or omit the "
            f"MediaGallery entirely."
        )
    if count > _MEDIA_GALLERY_MAX_ITEMS:
        raise ValueError(
            f"Invalid V2 placement: MediaGallery exceeds Discord's "
            f"{_MEDIA_GALLERY_MAX_ITEMS}-item cap (got {count}).\n"
            f"  Path: {' -> '.join(path)}\n"
            f"  Discord rejects this composition with HTTP 400.\n"
            f"  Fix: split the gallery into multiple MediaGallery "
            f"components, each holding at most {_MEDIA_GALLERY_MAX_ITEMS} items."
        )


def _check_container_size(container: Container, path: List[str]) -> None:
    """Reject an empty ``Container``.

    Discord's API documentation does NOT specify a per-Container child
    cap; the ``components`` field is typed as just "array of container
    child components". The library enforces a minimum of one child
    because an empty Container has no content to render. The only
    documented Discord cap that applies to nested children is the
    message-level 40-component recursive total, which Discord's API
    server enforces at send time and the validator does not re-check.
    """
    count = len(container.children)
    if count < _CONTAINER_MIN_CHILDREN:
        raise ValueError(
            f"Invalid V2 placement: Container has no children.\n"
            f"  Path: {' -> '.join(path)}\n"
            f"  A Container without children has no content to render.\n"
            f"  Fix: add at least one child to the Container, or remove "
            f"the empty Container from the tree."
        )


def _check_section_size(section: Section, path: List[str]) -> None:
    """Reject an empty ``Section``.

    Discord's API documentation specifies Section's ``components``
    field as "One to three child components". The ``accessory`` is a
    separate field and does NOT count toward this cap. discord.py's
    ``Section.add_item`` raises on the fourth child and ``__init__``
    routes every constructor argument through it, so the upper bound
    is enforced at construction; the validator catches only the lower
    bound (the empty-Section case ``Section(accessory=...)`` allows
    but Discord rejects at HTTP send).
    """
    count = len(section.children)
    if count < _SECTION_MIN_CHILDREN:
        raise ValueError(
            f"Invalid V2 placement: Section has no children "
            f"(Discord requires at least {_SECTION_MIN_CHILDREN}).\n"
            f"  Path: {' -> '.join(path)}\n"
            f"  Discord rejects this composition with HTTP 400.\n"
            f"  Fix: add at least one TextDisplay child to the Section, or "
            f"replace the Section with the accessory component alone."
        )


def _check_action_row_size(row: ActionRow, path: List[str]) -> None:
    """Reject an empty ``ActionRow``, and one that holds a select beside anything.

    Discord's API documentation describes ActionRow as holding "Up to
    5 interactive button components or a single select component"; an
    ActionRow with zero children has nothing to render. discord.py
    refuses a sixth child and a select added after a button, but it
    counts a select added first as one slot, so a select followed by
    buttons constructs and is rejected by Discord.
    """
    count = len(row.children)
    if count < _ACTION_ROW_MIN_CHILDREN:
        raise ValueError(
            f"Invalid V2 placement: ActionRow has no children "
            f"(Discord requires at least {_ACTION_ROW_MIN_CHILDREN}).\n"
            f"  Path: {' -> '.join(path)}\n"
            f"  Discord rejects this composition with HTTP 400.\n"
            f"  Fix: add at least one Button or Select to the ActionRow, "
            f"or remove the empty ActionRow from the tree."
        )
    # A DynamicItem carries its select on .item, and discord.py counts it as
    # one slot when added first, as it does a bare select.
    if count > 1 and any(isinstance(_unwrap(child), BaseSelect) for child in row.children):
        raise ValueError(
            f"Invalid V2 placement: ActionRow holds a Select beside {count - 1} other "
            f"component(s) (Discord allows up to {_ACTION_ROW_MAX_ITEMS} Buttons or a single "
            f"Select per row).\n"
            f"  Path: {' -> '.join(path)}\n"
            f"  Discord rejects this composition with HTTP 400.\n"
            f"  Fix: put the Select in an ActionRow of its own."
        )


# // ========================================( Error Helper )======================================== // #


def _raise_placement_error(path: List[str], child_type: str, parent_type: str, fix: str) -> None:
    """Format a placement violation and raise ``ValueError``.

    Path elements join with `` -> `` for readability. Bracket indices
    on each segment make the offending node unambiguous when the same
    type appears multiple times at the same depth.
    """
    raise ValueError(
        f"Invalid V2 placement: {child_type} cannot be a child of {parent_type}.\n"
        f"  Path: {' -> '.join(path)}\n"
        f"  Discord rejects this composition with HTTP 400.\n"
        f"  Fix: {fix}"
    )


# // ========================================( custom_id Uniqueness )======================================== // #


def validate_unique_custom_ids(view) -> None:
    """Raise ``ValueError`` when two components share a custom_id, or one is empty or too long.

    Discord rejects a message whose component tree carries a duplicate
    custom_id with HTTP 400 (code 50035, "component custom id cannot be
    duplicated"). The duplicate otherwise surfaces at render, far from the
    call site, and never in a non-rendering test. Runs for both V1 and V2
    views: ``walk_children`` yields every descendant in either tree, and
    interactive leaves are discriminated by type (``Button``, ``Select``,
    or ``DynamicItem``), not by a ``custom_id`` attribute, which discord.py
    injects onto display items once they are attached. Generated ids do not
    repeat on one tree (``_stabilize_custom_ids`` skips an id already
    taken); the collisions this catches are caller-supplied ids sharing a
    string value.

    Args:
        view: Any ``View`` / ``LayoutView`` about to ship its tree.

    Raises:
        ValueError: The first repeated custom_id, naming the id and fix.
    """
    seen = set()
    for item in view.walk_children():
        if not isinstance(item, (Button, BaseSelect, DynamicItem)):
            continue
        custom_id = getattr(item, "custom_id", None)
        if custom_id is None:
            continue
        # discord.py leaves an empty id out of a button's payload and sends it
        # as given on a select; Discord refuses both.
        if not custom_id:
            raise ValueError(
                f"custom_id is empty on a {type(item).__name__} in {type(view).__name__}; "
                f"Discord takes 1 to {_CUSTOM_ID_MAX_CHARS} characters.\n"
                f"  Discord rejects this message with HTTP 400.\n"
                f"  Fix: pass a non-empty id, or leave custom_id out to have one generated."
            )
        # Here as well as in the V2 walk: only this walk runs for V1 views and
        # visits DynamicItem, which the per-node checks miss. An id built from
        # user data (a role name) overflows here or nowhere.
        if len(custom_id) > _CUSTOM_ID_MAX_CHARS:
            raise ValueError(
                f"custom_id is {len(custom_id)} characters, over Discord's "
                f"{_CUSTOM_ID_MAX_CHARS}-character cap: {custom_id!r}\n"
                f"  Component: {type(item).__name__} in {type(view).__name__}\n"
                f"  Discord rejects this message with HTTP 400.\n"
                f"  Fix: shorten the id, or the data it is composed from."
            )
        if custom_id in seen:
            raise ValueError(
                f"Duplicate component custom_id: {custom_id!r} appears more than once "
                f"in {type(view).__name__}.\n"
                f"  Discord rejects this message with HTTP 400 "
                f"(code 50035: component custom id cannot be duplicated).\n"
                f"  Fix: give each component a distinct custom_id. A builder used more "
                f"than once needs a distinct key= (PaginatedRegion, Collapsible), or in "
                f"a persistent view a distinct custom_id= (choice_row, button_row, tab_nav)."
            )
        seen.add(custom_id)


def validate_unique_ids(view) -> None:
    """Raise ``ValueError`` on a duplicate or malformed component ``id``.

    Discord's ``id`` is a per-component integer, distinct from ``custom_id``:
    every component carries one, not just the interactive leaves, and Discord
    assigns them sequentially from 1 for any component that omits it. A
    duplicate fails the whole message, so the walk is untyped -- a Container
    and a Thumbnail collide with each other as readily as two buttons.

    The value check rides this walk for the same reason the custom_id length
    check does: the builders reject at construction, but a tree assembled from
    raw ``discord.ui`` primitives never passes through them, and discord.py
    stores whatever it is handed. A string or a float reaches Discord as-is
    and returns an opaque HTTP 400.

    Args:
        view: Any ``View`` / ``LayoutView`` about to ship its tree.

    Raises:
        ValueError: The first malformed or repeated id, naming it and the fix.
    """
    seen = set()
    for item in view.walk_children():
        component_id = getattr(item, "id", None)
        if component_id is None:
            continue
        # bool is an int subclass, so it passes an isinstance check while
        # serializing as true/false.
        if isinstance(component_id, bool) or not isinstance(component_id, int):
            raise ValueError(
                f"Component id must be an int, got "
                f"{type(component_id).__name__}: {component_id!r}\n"
                f"  Component: {type(item).__name__} in {type(view).__name__}\n"
                f"  Discord rejects this message with HTTP 400.\n"
                f"  Fix: pass an int between 1 and {MAX_COMPONENT_ID}, or omit "
                f"id= and let Discord assign one."
            )
        if not 1 <= component_id <= MAX_COMPONENT_ID:
            raise ValueError(
                f"Component id {component_id} is outside Discord's range "
                f"(1 to {MAX_COMPONENT_ID}).\n"
                f"  Component: {type(item).__name__} in {type(view).__name__}\n"
                f"  Discord treats 0 as absent and rejects the rest with HTTP 400.\n"
                f"  Fix: pass an id in range, or omit id= to have Discord assign one."
            )
        if component_id in seen:
            raise ValueError(
                f"Duplicate component id: {component_id} appears more than once "
                f"in {type(view).__name__}.\n"
                f"  Discord requires every id in a message to be unique and "
                f"rejects this message with HTTP 400.\n"
                f"  Fix: give each component a distinct id, or omit id= on the "
                f"ones that do not need a stable identity."
            )
        seen.add(component_id)


def validate_select_bounds(view) -> None:
    """Raise ``ValueError`` for select bounds Discord refuses or no pick can satisfy.

    Discord takes ``min_values`` from 0 to 25 and ``max_values`` from 1 to 25,
    and a minimum above the maximum, or above the number of options a string
    select offers, leaves a control no pick can satisfy. A string select needs
    at least one option, and the ``default_values`` a user, role, channel, or
    mentionable select starts with must number from ``min_values`` to
    ``max_values``. A string select marks its defaults on its options, and
    Discord refuses more of them than ``max_values`` (fewer than
    ``min_values`` it takes). A string select holds at most 25 options: discord.py
    refuses a 26th passed to ``add_option()``, and stores the rest unchecked,
    a longer ``options=`` list included. A library
    select checks its bounds when it is built; this runs at the send and
    every edit as well, since options and defaults can change after
    construction and a raw discord.py select is checked nowhere earlier. A
    bound that is not an int is left for Discord to judge. It runs for V1 and V2 views, as the
    option value walk does.

    Args:
        view: Any ``View`` / ``LayoutView`` about to ship its tree.

    Raises:
        ValueError: The first select out of bounds, naming it and the fix.
    """
    for item in view.walk_children():
        select = item.item if isinstance(item, DynamicItem) else item
        if not isinstance(select, BaseSelect):
            continue
        where = f"the select {select.custom_id!r} of {type(view).__name__}"
        if isinstance(select, Select) and not select.options:
            raise ValueError(
                f"Invalid select: {where} has no options, so it offers nothing to "
                f"pick.\n"
                f"  Fix: give it at least one option, or build it with StatefulSelect "
                f"or Dropdown, which show a disabled placeholder for an empty list."
            )
        if isinstance(select, Select) and len(select.options) > MAX_SELECT_OPTIONS:
            raise ValueError(
                f"Invalid select: {where} has {len(select.options)} options, and Discord "
                f"takes at most {MAX_SELECT_OPTIONS}.\n"
                f"  Fix: trim the list, page it with a PaginatedRegion, or split the choices "
                f"across selects."
            )
        low, high = select.min_values, select.max_values
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (low, high)):
            continue
        for name, value, floor in (("min_values", low, 0), ("max_values", high, 1)):
            if not floor <= value <= _SELECT_VALUES_MAX:
                raise ValueError(
                    f"Invalid select bounds: {where} has {name}={value}; Discord takes "
                    f"{floor} to {_SELECT_VALUES_MAX}.\n"
                    f"  Fix: set {name} within {floor}-{_SELECT_VALUES_MAX}."
                )
        if low > high:
            raise ValueError(
                f"Invalid select bounds: {where} has min_values={low} above "
                f"max_values={high}, so no pick can satisfy it.\n"
                f"  Fix: set min_values at or below max_values."
            )
        if isinstance(select, Select) and low > len(select.options):
            raise ValueError(
                f"Invalid select bounds: {where} has min_values={low} and only "
                f"{len(select.options)} option(s), so no pick can reach the minimum.\n"
                f"  Fix: lower min_values, or give the select more options."
            )
        defaults = len(getattr(select, "default_values", ()))
        if defaults and not low <= defaults <= high:
            raise ValueError(
                f"Invalid select defaults: {where} starts with {defaults} default "
                f"value(s), and Discord takes from min_values={low} to "
                f"max_values={high}.\n"
                f"  Fix: pass {low} to {high} default values, or widen the bounds."
            )
        # A string select marks its defaults on its options. Discord refuses more
        # than max_values of them, and takes fewer than min_values.
        marked = sum(1 for o in getattr(select, "options", ()) if o.default is True)
        if isinstance(select, Select) and marked > high:
            raise ValueError(
                f"Invalid select defaults: {where} has {marked} options marked default "
                f"and max_values={high}, and Discord refuses more defaults than that.\n"
                f"  Fix: mark at most {high} option(s) default, or raise max_values."
            )


def validate_button_faces(view) -> None:
    """Raise ``ValueError`` for a button that shows neither a label nor an emoji.

    Discord refuses such a button with HTTP 400 ("label: This field is
    required"), naming a position in the payload rather than the view;
    discord.py builds it without complaint, and leaves out an empty label as
    it does a missing one. A label of spaces alone counts as none, as Discord
    reads it. A premium button carries neither by design, and a link button is
    left alone. Then any button, a link button included, is refused for an
    emoji Discord refuses: empty, a word, or a custom emoji written wrong
    (``utils.guards._emoji_refusal``). Runs for V1 and V2 views, as the select
    walks do.

    Args:
        view: Any ``View`` / ``LayoutView`` about to ship its tree.

    Raises:
        ValueError: The first such button, naming it and the fix.
    """
    for item in view.walk_children():
        button = _unwrap(item)
        if not isinstance(button, Button):
            continue
        # A link button has no custom_id; its label names it.
        named = button.custom_id if button.custom_id is not None else button.label
        where = f"Invalid button: the button {named!r} of {type(view).__name__}"
        # discord.py turns emoji="" into a PartialEmoji with no name, which is
        # truthy and draws nothing; button_row refuses the same input.
        emoji = button.emoji
        shown = emoji and (emoji.id or not _is_blank(emoji.name or ""))
        if (
            not (button.sku_id or button.url)
            and (not button.label or _is_blank(button.label))
            and not shown
        ):
            raise ValueError(
                f"{where} has neither a label nor an emoji, and Discord "
                f"refuses a button without one.\n"
                f"  Fix: give it a label, an emoji, or both."
            )
        _check_emoji(where, emoji)


def validate_text_caps(view) -> None:
    """Raise ``ValueError`` for button or select text over one of Discord's caps.

    The V2 placement walk checks these caps; this walk applies them to every
    tree it does not reach (a V1 view, or a V2 view with ``validate_placement
    = False``). discord.py stores the text unchecked, and Discord refuses it
    in either tree with an HTTP 400 that names no component.

    Raises:
        ValueError: The first button or select over a cap, naming it and the fix.
    """
    for item in view.walk_children():
        component = _unwrap(item)
        if not isinstance(component, (Button, BaseSelect)):
            continue
        path = [type(view).__name__, f"{type(component).__name__}({component.custom_id!r})"]
        if isinstance(component, Button):
            _check_button_label(component, path, _ANY_TREE)
        else:
            _check_select_text(component, path, _ANY_TREE)


def validate_unique_option_values(view) -> None:
    """Raise ``ValueError`` when two options of one select share a value.

    Discord rejects such a message with HTTP 400 (code 50035, "the specified
    option value is already used"), a rule its component reference does not
    state and discord.py does not check. ``StatefulSelect`` refuses a repeated
    value at construction; this walk covers a raw ``discord.ui.Select``, a
    select wrapped in a ``DynamicItem``, and options changed after
    construction. It runs for V1 and V2 views, as the custom_id walk does.

    Args:
        view: Any ``View`` / ``LayoutView`` about to ship its tree.

    Raises:
        ValueError: The first repeated value, naming it, the select, and the fix.
    """
    for item in view.walk_children():
        select = item.item if isinstance(item, DynamicItem) else item
        if not isinstance(select, Select):
            continue
        labels = {}
        for option in select.options:
            if option.value in labels:
                raise ValueError(
                    f"Duplicate select option value: {option.value!r} is shared by the options "
                    f"{labels[option.value]!r} and {option.label!r} in the select "
                    f"{select.custom_id!r} of {type(view).__name__}.\n"
                    f"  Discord rejects this message with HTTP 400 "
                    f"(code 50035: the specified option value is already used).\n"
                    f"  Fix: give each option of the select its own value."
                )
            labels[option.value] = option.label
