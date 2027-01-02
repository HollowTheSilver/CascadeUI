# // ========================================( Modules )======================================== // #


import asyncio
import contextvars
import functools
import inspect
import logging
import math
import time
import types
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Optional,
    Sequence,
    Union,
    get_args,
    get_origin,
)

import discord
from discord.utils import MISSING

from ..state.actions import ActionCreators
from ..state.singleton import get_store
from ..state.store import _CURRENT_INTERACTION
from ..utils.coercion import coerce_snowflake_match
from ..utils.deprecation import refuse_removed
from ..utils.errors import _note_click_error
from ..utils.guards import (
    _check_emoji,
    _check_format_template,
    _check_message_text,
    _check_select_values,
    _checked_permissions,
    _class_declarations,
    _holds_permissions,
    _missing_permissions,
    _permission_phrase,
    _require_callable,
)
from ..utils.hooks import (
    _check_hook_override,
    _read_signature,
    accepts_second_positional,
    await_maybe,
    can_accept_positional,
)
from ..utils.overrides import check_private_names
from ..utils.responses import (
    _DROPPED,
    DISCORD_CALL_ERRORS,
    _answered_on_screen,
    _answered_too_late,
    _collect_replies,
    _collect_stalled_renders,
    _edit_clicked,
    _explain_late_answer,
    _failed_modal,
    _reply_privately,
    _send_error_reply,
    ack_backstop,
    describe_discord_error,
    open_modal_safe,
    respond_safe,
    ship_stalled_renders,
    trailing_ack,
    validate_ack_delay,
)
from ..utils.tasks import _destroyed, _reset_var
from .types import MAX_SELECT_OPTIONS

logger = logging.getLogger(__name__)


# // ========================================( Functions )======================================== // #


def _describe_callback(fn) -> str:
    """Name a user callback and its signature for an error message.

    A refusal that prints only "wrong number of arguments" leaves the
    reader counting parameters; printing the signature back makes the
    mistake self-diagnosing, and an unbound method pulled off a class body
    shows its ``self`` immediately.
    """
    name = getattr(fn, "__name__", None) or repr(fn)
    try:
        return f"{name}{_read_signature(fn, follow_wrapped=False)}"
    except (ValueError, TypeError):
        return name


def require_url(url, owner: str, label: str = "") -> None:
    """Refuse a link destination that cannot resolve.

    A blank destination is not a degraded link: Discord answers it with a
    form error naming no component. The pre-flight validator catches one
    in a V2 tree, but a V1 view reaches no pre-flight, so the check
    belongs where the button is built.

    Takes the owner's name because two constructors reach it: refusing in
    ``LinkButton``'s vocabulary from a ``link_section`` call would point
    at a class the caller never wrote.

    Raises ``TypeError`` for a non-string (a ``yarl.URL`` is the likely
    one, since discord.py stores it and fails only at serialization) and
    ``ValueError`` for a blank string.
    """
    named = f"(label={label!r}) " if label else ""
    # Before the emptiness test, which a truthy non-str would crash inside.
    if not isinstance(url, str):
        raise TypeError(
            f"{owner}{named}needs a str url, got {type(url).__name__}.\n"
            f"  Fix: pass the address as a string: str(url) for a URL object."
        )
    if url.strip():
        return
    raise ValueError(
        f"{owner}{named}needs a non-empty url.\n"
        f"  Fix: supply the destination, or use an ordinary button with a "
        f"callback if there is nowhere to link."
    )


def refuse_wrong_arity(fn, arity: int, message: Callable[[], str], *, where: str) -> None:
    """Refuse a callback that cannot take the argument list it will be given.

    A value that cannot be called at all is refused first, naming ``where``:
    its signature cannot be read, so the arity check alone lets it through
    (a coroutine from ``callback=self.on_click()`` among them).

    Takes the arity the caller has ALREADY decided to use, rather than
    deciding again. A seam that chooses the call shape from one reading of
    the signature and refuses from another can disagree with itself: a
    ``functools.wraps`` adapter advertises the signature it wraps, so a
    narrowing one declares an argument it cannot take and a widening one
    takes an argument it does not declare. Passing the chosen arity in
    makes that class of disagreement unrepresentable.

    An unreadable signature reports ``None`` and is allowed through,
    matching every other introspection seam here.

    ``message`` builds the refusal text and runs only on a refusal: the text
    reads the callback's signature, and a check that passes runs for every
    control a render builds.
    """
    _require_callable(where, fn)
    if can_accept_positional(fn, arity) is False:
        raise TypeError(message())


async def run_unless_repeat(item, run, *, key: Optional[str] = None) -> bool:
    """Run ``run()`` for a click, unless the click repeats one on the same render.

    A toggle's click asks for the state its render showed, flipped. Two
    clicks of one double-click both come from that render, so the second
    asks for what the first already set, and running it would flip the
    control back. The view numbers clicks as they arrive, before its lock;
    one numbered at or below the count taken when this control's
    previous click finished was sent before that click finished, by any
    user, and is dropped. Returns whether ``run()`` ran.

    The count is kept on the view under ``key``, the item's ``custom_id``
    by default, which is how Discord routes a click: a control rebuilt
    under the same id is a new object, and the second click of a
    double-click reaches it. Controls that pass one ``key`` share a count.
    A button whose ``allow_double_click`` is ``True`` runs every click.
    """
    view = item.view
    if (
        getattr(view, "_arrived_after", None) is None
        or getattr(item, "allow_double_click", False) is True
    ):
        await run()
        return True
    if view._click_marks is None:
        view._click_marks = {}
    marks = view._click_marks
    if key is None:
        key = item.custom_id
    if not view._arrived_after(marks.get(key, 0)):
        view._log_dropped_click(
            item,
            "the control's previous click had not finished when it was sent",
            _CURRENT_INTERACTION.get(),
        )
        return False
    marks[key] = math.inf
    try:
        await run()
    finally:
        if _destroyed():
            raise
        marks[key] = view._clicks_received
    return True


def _show_own_change(item, interaction) -> bool:
    """Record that ``item`` changed its own label or style for ``interaction``'s click.

    Such a control is marked ``_cascadeui_flips_itself``, and on a CascadeUI
    view its click is owed a redraw, answered with the panel when the
    callback leaves the click unanswered, as a select pick is. Called after
    the change and before the user's callback, so an answer the callback
    makes compares the tree with the one the change left. Returns whether
    the view answers the click, so a control on a plain discord.py view
    acknowledges it itself.
    """
    note = getattr(type(item.view), "_note_own_change", None)
    if note is None:
        return False
    note(item.view, interaction)
    return True


async def _change_own_face(item, interaction, now, show, new, call) -> None:
    """Show ``new`` on a control that changes its own face, and put the old value back if ``call`` raises.

    ``now()`` reads the value the control shows and ``show(value)`` draws one.
    ``call(answered)`` runs the callback; ``answered`` says whether the view
    answers the click. Left changed, the control showed a setting as saved
    beside the error reply, and the next click undid what was never done.
    """
    old = now()
    show(new)
    try:
        await call(_show_own_change(item, interaction))
    except Exception:
        if now() == new:
            show(old)
            _show_own_change(item, interaction)
        raise


def _default_emoji(emoji, default: str, style):
    """``emoji`` as given, else ``default``, which a red button goes without.

    A red cross does not show on red, and a green check says the opposite of
    what the button does.
    """
    if emoji is not MISSING:
        return emoji
    return None if style is discord.ButtonStyle.danger else default


async def _drop_refused_choice(component, view, interaction, reason: str) -> None:
    """Answer a ``choice_row`` pick or toggle its control refuses, applying nothing.

    The refused click came from a copy of the message drawn before the
    control changed (a persistent view keeps its ids while its options or
    its minimum change), or from a render another click on the same
    control has since moved past. A CascadeUI view answers it with its
    current render, as it answers a click on a control it holds disabled.
    Any other view gets a bare acknowledgement, since no callback answers.
    """
    drop = getattr(view, "_drop_click", None)
    if drop is None:
        owner = f"{type(view).__name__} ({component.custom_id!r})"
        logger.debug(f"Dropped a pick on {owner}: {reason}")
        await trailing_ack(interaction, owner=owner, log=logger)
        return
    # A pick goes back even when the click was acknowledged before this ran.
    view._note_refused(interaction)
    await drop(component, interaction, reason)


def _refuse_shared_values(owner: str, options) -> None:
    """Refuse two options of one select sharing a value.

    Discord answers HTTP 400 (50035, "the specified option value is already
    used"), a rule its reference does not state.
    """
    labels = {}
    for option in options:
        if option.value in labels:
            raise ValueError(
                f"{owner} options {labels[option.value]!r} and {option.label!r} share "
                f"the value {option.value!r}; Discord refuses a select whose options "
                f"share a value.\n"
                f"  Fix: give each option its own value."
            )
        labels[option.value] = option.label


async def _refused_by_component(component, interaction) -> bool:
    """Run a component's own refusals; True when the click was refused and answered.

    The stateful callback asks first, and so does every wrapper that takes
    the callback's place (``with_cooldown``, ``with_confirmation``,
    ``with_loading_state``), so a click the component refuses starts no
    cooldown, shows no prompt, and edits nothing.
    """
    view = component.view
    if not view:
        return False
    component_id = getattr(component, "custom_id", None) or str(id(component))

    # The per-component owner_only gate (see StatefulButton). ``is True``: the
    # kwarg stores exactly True or False, so anything else here is not a
    # caller opting in.
    if (
        getattr(component, "_button_owner_only", False) is True
        and getattr(view, "user_id", None) is not None
        and interaction.user.id != view.user_id
    ):
        refuse = getattr(view, "on_unauthorized", None)
        if refuse is None:
            # A plain discord.py view: refused as its interaction_check
            # refuses, with the click left unanswered.
            logger.debug(
                f"Dropped a click on {component_id}: the control's owner_only "
                f"refused user {interaction.user.id}"
            )
            return True
        view._log_dropped_click(
            component,
            f"the control's owner_only refused user {interaction.user.id}",
            interaction,
        )
        # The click's timer stays armed, and its trailing ack answers a refusal
        # that sent nothing, whatever auto_defer says (_scheduled_task treats
        # this click as one the library answers). A pick goes back, however late.
        view._note_refused(interaction)
        await await_maybe(refuse(interaction))
        return True

    # The picked option and the open tab are not drawn disabled, so Discord delivers
    # their clicks. The mark is read here because one in the callback would change the id.
    if getattr(component, "_cascadeui_picked", False) is True:
        await _drop_refused_choice(component, view, interaction, "it is the option already picked")
        return True

    # A choice_row dropdown refuses a pick it cannot apply (one naming an
    # option it no longer has, or fewer options than its minimum) before the
    # callback and the COMPONENT_INTERACTION record, as a click on a control
    # the view holds disabled reaches neither. Only a select carries picks.
    refusal_of = (
        getattr(component, "_cascadeui_pick_refusal", None)
        if isinstance(component, discord.ui.Select)
        else None
    )
    if refusal_of is not None:
        reason = refusal_of(component.values or [])
        if reason:
            await _drop_refused_choice(component, view, interaction, reason)
            return True
    return False


def _answer_buttons(owner: str, *answers: tuple) -> List["StatefulButton"]:
    """Build the buttons that answer one prompt, which takes one answer.

    Each entry is ``(param, callback, button_kwargs)``. Once one button's
    callback runs, a click on any of them sent before that callback
    finishes is dropped through :func:`run_unless_repeat`, under the first
    button's ``custom_id``. ``callback`` takes ``(interaction)`` and is
    checked here, because the button is handed a wrapper whose one-argument
    signature would pass any callback. A button with no callback is a
    plain one.
    """
    buttons = []
    for param, callback, button_kwargs in answers:
        if callback is None:
            buttons.append(StatefulButton(**button_kwargs))
            continue
        refuse_wrong_arity(
            callback,
            1,
            lambda: f"{owner}: {param} {_describe_callback(callback)} cannot be called with "
            f"(interaction); these buttons pass no second value.\n"
            f"  Fix: accept a single positional argument and close over any extra data.",
            where=f"{owner}: {param}",
        )
        buttons.append(_answer_button(callback, button_kwargs))
    # Read at click time rather than captured: generated ids compare what a
    # callback's closure holds, and another button would differ every render.
    for button in buttons:
        button._cascadeui_prompt = buttons[0]
    return buttons


def _answer_button(callback, button_kwargs: dict) -> "StatefulButton":
    async def answer(interaction):
        await run_unless_repeat(
            button,
            lambda: await_maybe(callback(interaction)),
            key=button._cascadeui_prompt.custom_id,
        )

    # Generated ids and with_cooldown's default key name the callback, so
    # they name the caller's. The module stays the library's: a dropped
    # click is answered as a library control's.
    answer.__qualname__ = getattr(callback, "__qualname__", None) or answer.__qualname__
    button = StatefulButton(callback=answer, **button_kwargs)
    return button


def require_value_callback(
    fn, owner: str, param: str, value_name: str, *, optional: bool = False
) -> None:
    """Refuse a callback that cannot receive the value its control delivers.

    The mirror of the button-side refusal. A control that reports what was
    picked calls its callback with two arguments always, so a callback
    declaring one is broken on the first click, with a bare arity
    ``TypeError`` raised from inside the builder's own closure. Accepting
    it instead and dropping the value would be worse: the callback cannot
    know what was chosen, which is silent wrong behavior rather than a
    loud failure.

    ``None`` is refused unless ``optional``: a control whose click always
    calls the callback would change its own label and then fail.

    An unreadable signature is allowed through, matching every other
    introspection seam here.
    """
    if fn is None and optional:
        return
    # The parameter is sometimes itself named "callback", so the word is
    # added only when it does not already read as one.
    label = param if "callback" in param else f"{param} callback"
    _require_callable(f"{owner}: {label}", fn)
    if can_accept_positional(fn, 2) is False:
        raise TypeError(
            f"{owner}: {label} {_describe_callback(fn)} cannot be called "
            f"with (interaction, {value_name}).\n"
            f"  Fix: accept (interaction, {value_name}); this control passes "
            f"{value_name} to its callback on every click."
        )


def _require_bool(owner: str, name: str, value) -> None:
    """Refuse a non-bool keyword the component reads with ``is True``, where it would mean off."""
    if not isinstance(value, bool):
        raise TypeError(f"{owner}: {name} must be a bool, got {type(value).__name__}")


def _pager_buttons(
    owner,
    prefix: str,
    *,
    jumps: bool,
    goto: bool,
    at_first: bool,
    at_last: bool,
    callbacks: tuple,
    row: Optional[int] = None,
) -> list:
    """The pager row for ``owner``: first, prev, the go-to or page indicator, next, and last.

    First and last only with ``jumps``. With ``goto`` the middle button opens
    the go-to box, else it is a disabled indicator. ``callbacks`` gives the
    first, prev, go-to, next, and last callbacks, in that order. ``owner``
    carries the ``*_button_label`` / ``_emoji`` / ``_style`` settings and the
    two label resolvers, as the paginators and ``PaginatedRegion`` do. The
    ids are ``{prefix}_first`` and so on, which a posted panel routes by.
    """
    on_first, on_prev, on_goto, on_next, on_last = callbacks
    placed = {} if row is None else {"row": row}

    def arrow(name, glyph, custom_id, disabled, callback, **extra):
        label = getattr(owner, f"{name}_button_label")
        emoji = getattr(owner, f"{name}_button_emoji")
        return StatefulButton(
            label=_arrow_label(label, emoji, glyph),
            emoji=emoji,
            style=getattr(owner, f"{name}_button_style"),
            custom_id=f"{prefix}_{custom_id}",
            disabled=disabled,
            callback=callback,
            **extra,
            **placed,
        )

    buttons = []
    if jumps:
        buttons.append(arrow("first", "\u23ee", "first", at_first, on_first))
    buttons.append(arrow("prev", "\u25c0", "prev", at_first, on_prev, allow_double_click=True))
    if goto:
        buttons.append(
            StatefulButton(
                label=owner._resolve_goto_label(),
                emoji=owner.indicator_button_emoji,
                style=owner.indicator_button_style,
                custom_id=f"{prefix}_goto",
                callback=on_goto,
                **placed,
            )
        )
    else:
        # A disabled button in an accent colour reads as broken, so it stays secondary.
        buttons.append(
            discord.ui.Button(
                label=owner._resolve_indicator_label(),
                style=discord.ButtonStyle.secondary,
                custom_id=f"{prefix}_indicator",
                disabled=True,
                **placed,
            )
        )
    buttons.append(arrow("next", "\u25b6", "next", at_last, on_next, allow_double_click=True))
    if jumps:
        buttons.append(arrow("last", "\u23ed", "last", at_last, on_last))
    for button in buttons:
        button._cascadeui_leaves_page = True
    return buttons


def _arrow_label(label: Optional[str], emoji, glyph: str) -> Optional[str]:
    """A pager arrow's label: its own, else ``glyph``, unless an emoji stands in for the glyph.

    ``glyph`` is also the label attribute's default, so a label equal to it
    counts as left unset.
    """
    if label and label != glyph:
        return label
    return None if emoji else glyph


# Discord takes these styles only on a button carrying a url or a sku_id, never
# with a custom_id. Each value is the fix the refusal names.
_TARGET_STYLES = {
    discord.ButtonStyle.link: "a link is LinkButton(label, url)",
    discord.ButtonStyle.premium: "a premium button is discord.ui.Button(sku_id=...)",
}


def _check_button_styles(owner: str, **styles) -> None:
    """Refuse a button style that is not a ``discord.ButtonStyle``, or one that sends no click.

    discord.py stores whatever it is handed and reads ``.value`` only when
    the payload is built, so a bare string like ``"danger"`` constructs
    cleanly and fails at send with an attribute error naming neither the
    owner nor the parameter. A link or premium style constructs too, with a
    generated custom_id, and Discord refuses that send with an HTTP 400:
    those buttons take a url or a sku_id instead, and send no click a
    callback could answer.
    """
    for name, value in styles.items():
        if not isinstance(value, discord.ButtonStyle):
            raise TypeError(
                f"{owner}: {name} must be a discord.ButtonStyle, got "
                f"{type(value).__name__}: {value!r}\n"
                f"  Fix: pass a member, e.g. discord.ButtonStyle.danger."
            )
        build = _TARGET_STYLES.get(value)
        if build is not None:
            raise ValueError(
                f"{owner}: {name} is {value}, which Discord takes only on a button with no "
                f"custom_id, and which sends the bot no click.\n"
                f"  Fix: use another style for a button with a callback; {build}."
            )


def _callback_arity_message(component, fn, is_select: bool) -> str:
    """Build the refusal text for a callback the component cannot call."""
    owner = type(component).__name__
    if is_select:
        return (
            f"{owner} callback {_describe_callback(fn)} cannot be called with "
            f"(interaction) or (interaction, values).\n"
            f"  Fix: accept (interaction), or (interaction, values) to receive "
            f"the selection."
        )
    return (
        f"{owner} callback {_describe_callback(fn)} cannot be called with "
        f"(interaction). This component passes no second value to its callback.\n"
        f"  Fix: accept a single positional argument and close over any extra "
        f"data, or use toggle_button / cycle_button / choice_row when the "
        f"callback needs the control's value."
    )


# // ========================================( Classes )======================================== // #


class StatefulComponent:
    """Base mixin for components that interact with state."""

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        refuse_removed(
            cls,
            "create_discord_component",
            "4.0.0",
            instead="Modal builds each input itself",
            fix="remove it; for an input of your own, pass a discord.ui.Label around it to "
            "Modal(inputs=[...]).",
        )
        check_private_names(cls)

    def create_stateful_callback(self, component, original_callback=None):
        """Create a callback that updates state.

        The wrapper enforces the callback contract: a callback receives
        the interaction, plus the component's ``values`` as a second
        argument when the component is a select and the callback declares
        a second positional parameter.

        Raises:
            TypeError: ``original_callback`` cannot accept the arguments
                the component will call it with: ``(interaction)`` for a
                button, ``(interaction)`` or ``(interaction, values)`` for
                a select. An unreadable signature is allowed through.
        """
        # Every stateful component's ``callback`` is the wrapper below, so code
        # that tells components apart by what they do reads this instead.
        component._cascadeui_user_callback = original_callback

        _pass_values = False
        if original_callback:
            # "Is this a select" is read from ``values``: buttons and selects
            # both carry a ``custom_id``, so that cannot tell.
            is_select = hasattr(component, "values")
            # Refused here, at the builder line, not as a bare arity error on
            # the first click.
            _pass_values = is_select and accepts_second_positional(original_callback)
            refuse_wrong_arity(
                original_callback,
                2 if _pass_values else 1,
                lambda: _callback_arity_message(component, original_callback, is_select),
                where=f"{type(component).__name__} callback",
            )

        async def stateful_callback(interaction):
            # Read at click time: a view replaces a generated id after the
            # component is built, and the record names the id Discord holds.
            component_id = getattr(component, "custom_id", None) or str(id(component))
            # Get view from the component itself
            view = component.view

            if not view:
                # A CascadeUI view drops a click routed to a control no view
                # holds, or hands it to the control in its place, so this is a
                # plain discord.py view's click or a direct call, which runs as
                # a plain call would.
                logger.warning(
                    f"Ran the callback of {component_id}, which no view holds, without "
                    "the view's checks or the component's own (owner_only)"
                )
                if original_callback:
                    return await await_maybe(original_callback(interaction))
                return

            if await _refused_by_component(component, interaction):
                return

            # Read by refresh()'s acting-view fast path; the finally resets it
            # so no later interaction in this task sees it.
            token = _CURRENT_INTERACTION.set(interaction)
            dropped = [False]
            dropped_token = _DROPPED.set(dropped)
            try:
                # Call original callback FIRST so it can respond to the interaction
                # before state dispatch triggers on_state_changed notifications
                if original_callback:
                    if _pass_values and component.values is not None:
                        await await_maybe(original_callback(interaction, component.values))
                    else:
                        await await_maybe(original_callback(interaction))

                # A click the callback dropped applied nothing, as one dropped
                # before it did. Skip dispatch, too, if the callback destroyed
                # the view (exit, push, etc.)
                if dropped[0] or view.is_finished():
                    return
                # A plain discord.py view has no store to report the click to.
                dispatch = getattr(view, "dispatch", None)
                if dispatch is None:
                    return

                # Read the component's value after the callback so a component
                # that mutates itself in its own callback (ToggleButton flipping
                # ``is_toggled``) records the state it ended on, not the one it
                # was clicked in.
                value = None
                if hasattr(component, "value"):
                    value = component.value
                elif hasattr(component, "values"):
                    value = component.values
                elif isinstance(component, discord.ui.Button):
                    value = True

                # Then dispatch state update (may trigger on_state_changed on views)
                payload = ActionCreators.component_interaction(
                    component_id=component_id,
                    view_id=view.id,
                    user_id=interaction.user.id,
                    value=value,
                )
                await dispatch("COMPONENT_INTERACTION", payload)
            finally:
                if _destroyed():
                    raise
                _DROPPED.reset(dropped_token)
                _CURRENT_INTERACTION.reset(token)

        return stateful_callback


class StatefulButton(discord.ui.Button, StatefulComponent):
    """A button that interacts with state.

    The callback takes one positional argument, the interaction, sync or
    async. A button carries no value, so a callback declaring a required
    second parameter is refused at construction rather than raising a
    bare arity error on the first click.

    Setting ``owner_only=True`` gates the callback on
    ``interaction.user.id == view.user_id``. Mismatches route through
    the view's ``on_unauthorized`` hook (with ``unauthorized_message``
    as the default response) instead of invoking the user callback.
    Pairs with view-level ``owner_only=False`` to express "open view,
    host-only button" -- the canonical shape for lobby Start/Disband
    buttons, ticket Close buttons, and poll End buttons. Only
    ``view.user_id`` passes: ``allowed_users`` is not consulted, since it
    would let the participants of an open view through. A view with no
    ``user_id`` skips the gate.

    On a CascadeUI view, a user's second click on the button, sent while
    their first click on it is still running and has had no reply, edit,
    modal, or activity yet, is dropped and answered with the view's current
    render, since it asks for what the first click is already doing. Set
    ``allow_double_click=True`` on a button where every click is a request
    of its own (a counter, a next-page step). The view reads the attribute
    when a click arrives, so it can be set on a plain ``discord.ui.Button``
    too.

    Raises:
        TypeError: ``callback`` cannot be called with ``(interaction)``, or
            ``owner_only`` or ``allow_double_click`` is not a bool.
    """

    def __init__(
        self,
        *args,
        callback=None,
        owner_only: bool = False,
        allow_double_click: bool = False,
        **kwargs,
    ):
        _require_bool(type(self).__name__, "owner_only", owner_only)
        _require_bool(type(self).__name__, "allow_double_click", allow_double_click)
        super().__init__(*args, **kwargs)
        # A url or a sku_id sets the style itself, and that button needs no check.
        if self.url is None and self.sku_id is None:
            _check_button_styles(f"{type(self).__name__} {self.label!r}", style=self.style)
        _check_emoji(f"{type(self).__name__} {self.label!r}", self.emoji)
        self.allow_double_click = allow_double_click

        self.original_callback = callback

        # Per-component owner-only flag read by stateful_callback. Stored
        # under a leading-underscore name so it does not collide with the
        # underlying discord.py Button attribute namespace.
        self._button_owner_only = owner_only

        if callback:
            self.callback = self.create_stateful_callback(self, callback)


# Sentinel used for the placeholder option injected when ``options=[]``.
# The value is namespaced so it never collides with a real caller value,
# and the label is an em-dash to read as "nothing here" at a glance.
_EMPTY_SELECT_VALUE = "__cascadeui_empty__"
_EMPTY_SELECT_OPTION = discord.SelectOption(label="\u2014", value=_EMPTY_SELECT_VALUE)


def _select_owner(select: discord.ui.Item, kwargs: dict) -> str:
    """The name a select's construction errors carry: its class, and its custom_id if given."""
    custom_id = kwargs.get("custom_id")
    owner = type(select).__name__
    return owner if custom_id is None else f"{owner} {custom_id!r}"


class StatefulSelect(discord.ui.Select, StatefulComponent):
    """A select menu that interacts with state.

    The callback takes ``(interaction)`` or ``(interaction, values)``,
    sync or async; the two-parameter form receives the selected values on
    every pick. A callback that can accept neither shape is refused at
    construction.

    When ``options=[]`` is passed, a disabled placeholder option is
    substituted automatically and the select is forced to ``disabled=True``,
    with ``max_values`` set to 1 and ``min_values`` to at most 1 to fit the
    one option. This absorbs the Discord error 50035 that otherwise fires for
    dynamically-filtered selects whose filter produces an empty list, so
    callers can pass the filtered list directly without a bespoke
    "render a disabled fallback" branch at every usage site.

    Raises:
        TypeError: ``callback`` can accept neither ``(interaction)`` nor
            ``(interaction, values)``; ``options`` is a mapping or holds a
            non-``SelectOption`` entry; ``owner_only`` is not a bool; or
            ``min_values`` / ``max_values`` is not an int.
        ValueError: More than 25 options; two options with the same value;
            ``min_values`` outside 0-25 or ``max_values`` outside 1-25; or
            ``min_values`` above ``max_values``.
    """

    def __init__(self, *args, callback=None, owner_only: bool = False, **kwargs):
        _require_bool(type(self).__name__, "owner_only", owner_only)
        owner = _select_owner(self, kwargs)
        low = kwargs.get("min_values", 1)
        _check_select_values(owner, low, kwargs.get("max_values", 1))
        # Dynamic filters (e.g. "abilities still below the cap") may leave
        # ``options`` empty. Discord rejects zero-option selects; swap in
        # a single disabled placeholder so the select still renders and
        # the surrounding layout stays stable across state changes.
        options = kwargs.get("options")
        if options is not None:
            # A mapping answers len() with its key count and iterates its keys,
            # so it is refused before len() reads it.
            if hasattr(options, "items"):
                raise TypeError(
                    f"{owner} options must be a list of SelectOption, not a "
                    "single mapping. Iterating a mapping yields its keys.\n"
                    "  Fix: wrap it in a list, or use Dropdown for dict shorthand."
                )
            for index, opt in enumerate(options):
                if not isinstance(opt, discord.SelectOption):
                    raise TypeError(
                        f"{owner} options[{index}] must be a SelectOption, got "
                        f"{type(opt).__name__}: {opt!r}\n"
                        f"  Fix: pass discord.SelectOption(label=..., value=...), or use "
                        f"Dropdown for {{'label': ..., 'value': ...}} shorthand."
                    )
                _check_emoji(f"{owner} option {opt.label!r}", opt.emoji)

            if len(options) == 0:
                kwargs["options"] = [_EMPTY_SELECT_OPTION]
                kwargs["disabled"] = True
                kwargs["min_values"] = min(low, 1)
                kwargs["max_values"] = 1
            elif len(options) > MAX_SELECT_OPTIONS:
                # Discord 400s a select with more than 25 options at send. Raise
                # here so the mistake surfaces at construction, matching the cap
                # choice_row already enforces for the same limit.
                raise ValueError(
                    f"{owner} has {len(options)} options, and Discord takes at most "
                    f"{MAX_SELECT_OPTIONS}.\n"
                    f"  Fix: trim the list, page it with a PaginatedRegion, or split the choices "
                    f"across selects."
                )
            _refuse_shared_values(owner, options)

        super().__init__(*args, **kwargs)

        self.original_callback = callback

        # Per-component owner-only flag (mirrors StatefulButton). Routes
        # through the view's ``on_unauthorized`` hook on mismatch.
        self._button_owner_only = owner_only

        if callback:
            self.callback = self.create_stateful_callback(self, callback)

    def set_selected(self, value: Union[str, Iterable[str], None]) -> None:
        """Mark which option(s) render with ``default=True``.

        The canonical way to reflect state in a select without rebuilding
        the whole component. Walks ``self.options`` once and sets
        ``opt.default = (opt.value in targets)``, so no ``clear_items()``
        and ``add_item()`` rebuild is needed::

            def build_ui(self):
                current = self.scoped_state.get("settings", {}).get("theme")
                self._theme_select.set_selected(current)
                return {"embed": self.build_embed()}

        Accepts three shapes:

        - ``None`` or an empty iterable clears every ``default`` flag.
        - A single ``str`` marks one matching option (the single-select
          common case).
        - An iterable of strings marks every matching option, for
          selects with ``max_values > 1``.

        Values that do not match any existing option are silently
        ignored. State-driven rebuilds may temporarily reference values
        that no longer exist (e.g. after a config migration drops an
        enum variant), and raising would fail that render.
        """
        if value is None:
            targets: set = set()
        elif isinstance(value, str):
            targets = {value}
        else:
            targets = set(value)

        for opt in self.options:
            opt.default = opt.value in targets

    def get_selected(self) -> List[str]:
        """Return the values of all options currently marked ``default=True``.

        Always returns a list for type stability, matching discord.py's
        ``Select.values`` convention (which is also always a list even
        for ``max_values == 1``). Single-select views typically read the
        result as::

            current = self._theme_select.get_selected()
            current_theme = current[0] if current else "default"

        Multi-select views (``max_values > 1``) can iterate the list
        directly. Returns an empty list when no option is marked default.
        """
        return [opt.value for opt in self.options if opt.default]


# // ========================================( Dynamic Persistent Button )======================================== // #


# Class path (module.QualName) -> every DynamicPersistentButton subclass with a
# template, filled by __init_subclass__; the qualified key keeps two cogs' same-named
# classes apart. Every reattach pass registers the set with bot.add_dynamic_items.
_dynamic_button_classes: Dict[str, type] = {}


# Regex capture-group names read as int whatever __init__ annotates. Matches the snowflake domain
# convention used elsewhere in the library (user_id, guild_id, etc.).
_SNOWFLAKE_CAPTURES: FrozenSet[str] = frozenset(
    {
        "user_id",
        "guild_id",
        "channel_id",
        "role_id",
        "message_id",
    }
)


# discord.py requires ``template=`` on every DynamicItem subclass, this base
# included. ``(?!)`` matches nothing, so no custom_id can route to the base.
_NEVER_MATCH_TEMPLATE = r"(?!)"


# True while from_custom_id() builds a button for a click. That build stands for
# a button already posted, so the checks a new button's id gets are left out:
# raising there would fail the click on a button that worked.
_BUILDING_FOR_CLICK: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "cascadeui_building_for_click", default=False
)


def _class_key(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def _other_class_matching(cls: type, custom_id: str) -> Optional[type]:
    """A registered dynamic button class other than ``cls`` whose template matches ``custom_id`` whole.

    Read by key, so a class a reload defined again under the same module and
    name is the same class.
    """
    own = _class_key(cls)
    for key, other in _dynamic_button_classes.items():
        if key != own and other.__discord_ui_compiled_template__.fullmatch(custom_id):
            return other
    return None


def _check_dynamic_id(cls: type, custom_id: str) -> None:
    """Refuse an id discord.py would never route to ``cls`` alone.

    discord.py sends a click to every class whose template matches the
    whole id, while its own check at the build reads only the start.
    """
    if _BUILDING_FOR_CLICK.get():
        return
    template = cls.__discord_ui_compiled_template__
    if not template.fullmatch(custom_id):
        raise ValueError(
            f"{cls.__name__}: the template {template.pattern!r} matches only the start of "
            f"the custom_id {custom_id!r}, and discord.py sends a click only to a template "
            f"that matches the whole id, so this button would never answer.\n"
            f"  Fix: build the id the template describes, or end the template where the id ends."
        )
    other = _other_class_matching(cls, custom_id)
    if other is not None:
        pattern = other.__discord_ui_compiled_template__.pattern
        raise ValueError(
            f"{cls.__name__}: the custom_id {custom_id!r} also matches the template of "
            f"{_class_key(other)} ({pattern!r}), "
            f"and discord.py sends a click to every class whose template matches it.\n"
            f"  Fix: give each template a prefix of its own (the roles panel's buttons use roles:)."
        )


def _built_for_click(build):
    """Run ``build()`` as the build of a button already posted."""
    token = _BUILDING_FOR_CLICK.set(True)
    try:
        return build()
    finally:
        _reset_var(_BUILDING_FOR_CLICK, token)


def _for_click(from_custom_id):
    """Wrap a subclass's own ``from_custom_id`` so the button it builds counts as posted."""

    @functools.wraps(from_custom_id)
    async def wrapper(*args, **kwargs):
        token = _BUILDING_FOR_CLICK.set(True)
        try:
            return await await_maybe(from_custom_id(*args, **kwargs))
        finally:
            if _destroyed():
                raise
            _reset_var(_BUILDING_FOR_CLICK, token)

    wrapper._cascadeui_for_click = True
    return wrapper


def _check_template_groups(cls: type) -> None:
    """Refuse a template whose named groups the default ``from_custom_id()`` cannot build from.

    Every click builds ``cls(**groups)``, so a group ``__init__`` does not
    take, or a required parameter no group supplies, fails every click
    while the developer's own build, which names its keywords, works.
    """
    init = cls.__init__
    if init is DynamicPersistentButton.__init__:
        init = discord.ui.DynamicItem.__init__
    try:
        signature = _read_signature(init, follow_wrapped=False)
    except (ValueError, TypeError):
        return
    groups = list(cls.__discord_ui_compiled_template__.groupindex)
    try:
        signature.bind(None, **dict.fromkeys(groups))
        return
    except TypeError:
        pass
    params = list(signature.parameters.values())[1:]
    takes_any = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)
    named = {
        p.name
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    problems = [
        f"it takes no keyword {group!r}" for group in groups if group not in named and not takes_any
    ]
    problems += [
        f"no group supplies {p.name!r}"
        for p in params
        if p.default is inspect.Parameter.empty
        and p.kind is not inspect.Parameter.VAR_POSITIONAL
        and p.kind is not inspect.Parameter.VAR_KEYWORD
        and p.name not in groups
    ]
    captures = ", ".join(groups) if groups else "no named groups"
    shown = signature.replace(return_annotation=inspect.Signature.empty)
    raise TypeError(
        f"{cls.__name__}: every click builds {cls.__name__}(**groups) from the template's "
        f"named groups ({captures}), but {cls.__name__}.__init__{shown} cannot take them: "
        f"{'; '.join(problems)}. Every click on the button would fail.\n"
        f"  Fix: name the groups after __init__'s keyword parameters, or override "
        f"from_custom_id()."
    )


# (class key, group) pairs already warned of holding text where __init__ says int.
_not_a_number_warned: set = set()


def _parameter_of(cls: type, name: str) -> tuple:
    """The first ``__init__`` with a parameter ``name``, and that parameter, looking past ``**kwargs``."""
    for klass in cls.__mro__:
        if "__init__" not in vars(klass):
            continue
        init = inspect.unwrap(vars(klass)["__init__"])
        try:
            params = _read_signature(init).parameters
        except (ValueError, TypeError):
            break
        param = params.get(name)
        if param is not None and param.kind is not inspect.Parameter.VAR_KEYWORD:
            return init, param
        if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            break
    return None, None


def _int_groups_of(cls: type) -> Dict[str, bool]:
    """Each template group annotated ``int``, mapped to whether it is ``Optional``.

    An annotation kept as text (``from __future__ import annotations``) is
    read in the module ``__init__`` was written in. One that cannot be read,
    a name imported under ``TYPE_CHECKING`` say, converts nothing. A group
    taken through ``**kwargs`` is looked up on the class that receives them.
    """
    found = {}
    for group in cls.__discord_ui_compiled_template__.groupindex:
        init, param = _parameter_of(cls, group)
        if param is None:
            continue
        annotation = param.annotation
        if isinstance(annotation, str):
            try:
                annotation = eval(annotation, getattr(init, "__globals__", {}))
            except Exception:
                continue
        optional = get_origin(annotation) in (Union, types.UnionType)
        if optional:
            members = [arg for arg in get_args(annotation) if arg is not type(None)]
            annotation = members[0] if len(members) == 1 else None
        if annotation is int:
            found[group] = optional
    return found


def _read_int_groups(cls: type, captures: Dict[str, Any]) -> Dict[str, Any]:
    """Turn the captures ``cls`` takes as ``int`` into numbers, in place.

    An empty capture is ``None`` for an ``Optional[int]``. Any other that is
    no number stays text with one warning: a click on a button whose
    annotation is wrong goes on working.
    """
    for group, optional in cls._cascadeui_int_groups.items():
        value = captures[group]
        if not isinstance(value, str):
            continue
        if optional and not value:
            captures[group] = None
            continue
        try:
            captures[group] = int(value)
        except ValueError:
            key = (_class_key(cls), group)
            if key not in _not_a_number_warned:
                _not_a_number_warned.add(key)
                logger.warning(
                    f"{cls.__name__}: __init__ takes {group!r} as an int, and the template "
                    f"captured {value!r}, so it was passed as text. Annotate it as str, or "
                    f"have the template capture a number ([0-9]+)."
                )
    return captures


async def _any_click(self, interaction) -> bool:
    """A check that admits every click, for a button whose rule is its permissions alone."""
    return True


def _run_check(check, item, interaction):
    """Call ``check`` as ``item.interaction_check(interaction)`` would have run it.

    ``check`` is the class attribute as declared: a function, a
    ``staticmethod``, a ``partialmethod``, or a callable object, so it is
    bound the way attribute lookup binds it.
    """
    bind = getattr(check, "__get__", None)
    return (bind(item, type(item)) if bind is not None else check)(interaction)


def _answering_refusal(check):
    """Wrap a subclass's ``interaction_check`` so a refused click is answered.

    discord.py leaves a refused click unanswered. The outermost check of a
    click arms the acknowledgement timer, since the 3 seconds count from the
    click, and the callback takes the timer over when the check allows it.
    """

    @functools.wraps(check)
    async def interaction_check(self, interaction, /):
        if self.__dict__.get("_checking_access"):
            return await await_maybe(_run_check(check, self, interaction))
        self._checking_access = True
        self._ack_timer = asyncio.create_task(self._auto_defer_timer(interaction))
        replied: set = set()
        allowed = False
        decided = False
        missing = None
        try:
            with _collect_replies(replied):
                # The button's own check first, as a view checks its owner first: a person
                # it refuses is told that, not to get a permission that would not admit them.
                allowed = await await_maybe(_run_check(check, self, interaction))
                required = type(self).required_permissions
                if (
                    allowed
                    and required is not None
                    and not _holds_permissions(interaction, required)
                ):
                    missing = _missing_permissions(interaction, required)
                    allowed = False
            decided = True
        except Exception as error:
            if self.__dict__.get("_checking_submission"):
                raise  # The modal's error, reported with the modal's words.
            # Answered as a raising on_click() is, and the click refused, with the
            # timer still armed while on_error() runs. discord.py silently drops
            # whatever a check raises, so an on_error() that fails is logged here.
            try:
                await self._report_error(interaction, error)
            except Exception:
                logger.exception(f"on_error() of {type(self).__name__} raised")
            self._ack_timer.cancel()
            await trailing_ack(interaction, owner=type(self).__name__, log=logger)
            return False
        finally:
            if _destroyed():
                raise
            self._checking_access = False
            if not allowed and not decided:
                self._ack_timer.cancel()
        if not allowed:
            # The timer stays armed while on_unauthorized() answers, which may wait on
            # a lookup first: the 3 seconds count from the click.
            try:
                if missing is not None:
                    await self._answer_refusal(
                        interaction, replied, "on_missing_permissions", missing
                    )
                else:
                    await self._answer_refusal(interaction, replied, "on_unauthorized")
            finally:
                if _destroyed():
                    raise
                self._ack_timer.cancel()
        return allowed

    interaction_check._cascadeui_answers_refusal = True
    return interaction_check


# (user id, message id, custom_id) -> that user's DynamicPersistentButton clicks on
# that button still being handled, oldest first, each as (interaction, the task
# handling it, the record of what the library showed its user). The message is in
# the key because one custom_id can sit on many messages, each its own button.
_dynamic_clicks_in_flight: Dict[tuple, List[tuple]] = {}


def _clicks_in_flight(pressed: tuple) -> List[tuple]:
    """The clicks held under ``pressed``, leaving out any whose task can no longer run.

    A coroutine destroyed with its loop runs no cleanup, so its entry is
    left behind; the hold is module-level and would outlive that loop.
    """
    held = _dynamic_clicks_in_flight.get(pressed)
    if not held:
        return []
    held[:] = [
        entry
        for entry in held
        if entry[1] is None or not (entry[1].done() or entry[1].get_loop().is_closed())
    ]
    if not held:
        del _dynamic_clicks_in_flight[pressed]
    return held


def _release_click(pressed: tuple, clicking: tuple) -> None:
    held = _dynamic_clicks_in_flight.get(pressed)
    if held is None:
        return
    held[:] = [entry for entry in held if entry is not clicking]
    if not held:
        del _dynamic_clicks_in_flight[pressed]


def _put_off_timeouts(message) -> None:
    """Restart the timeout count of every live view on ``message``, as a click does.

    A dynamic button's click reaches its class, never the view that drew it,
    so that view would otherwise time out counting from its last edit while
    the button is in use.
    """
    for view in get_store()._views_showing((message.id,)):
        if view.is_finished():
            continue
        if view.timeout:
            view._BaseView__timeout_expiry = time.monotonic() + view.timeout


def _adopt_on_views_showing(interaction) -> None:
    """Let every live view on the clicked message reach it through the click's token.

    A dynamic button's click answered as an update makes the message that
    click's original response, as a click routed through a view does.
    """
    message = getattr(interaction, "message", None)
    if message is None:
        return
    for view in get_store()._views_showing((message.id,)):
        if not view.is_finished():
            view._adopt_handle(interaction)


def _note_edited_elsewhere(interaction) -> None:
    """Tell every live view on the clicked message that it no longer shows what they drew.

    Their next redraw would otherwise match what they last sent and ship nothing.
    """
    message = getattr(interaction, "message", None)
    if message is None:
        return  # a test's click on a button that is on no message
    for view in get_store()._views_showing((message.id,)):
        if not view.is_finished():
            view._screen.cover("a dynamic button edited the message", view._trees_sent)


# What the library passes each hook of a dynamic button, checked when a class
# is defined: one that cannot take it would fail on every click.
_DYNAMIC_HOOKS = {
    "on_click": "interaction",
    "on_error": "interaction, error",
    "on_unauthorized": "interaction",
    "on_missing_permissions": "interaction, missing",
}


class DynamicPersistentButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=_NEVER_MATCH_TEMPLATE,
):
    """Persistent button whose state lives in its ``custom_id``.

    Subclass this when a button's callback depends only on IDs
    encoded in the ``custom_id`` and no view-level state is involved.
    The subclass declares a ``template`` regex with named capture
    groups and defines ``__init__`` accepting those captures as
    keyword arguments; the default :meth:`from_custom_id` extracts and
    coerces them. Override :meth:`on_click`, the button's callback.

    Unlike :class:`PersistentView`, this has no view-level lifecycle.
    The callback runs on a fresh instance re-constructed per
    click from the ``custom_id`` alone. Reach for this when the state
    that matters is purely "which button was clicked" (role ID,
    category slug, ticket type) rather than "what does the view know
    right now."

    Subclass registration is automatic: every subclass declaring a
    ``template=`` lands in a module-level registry. The reattach pass
    run by ``setup_middleware(PersistenceMiddleware(..., bot=bot))``
    calls ``bot.add_dynamic_items(*classes)`` so every subclass routes
    correctly after a restart; a subclass imported later (a cog loaded
    after setup) is wired in by the same re-drive when
    ``PersistenceManager.reattach()`` runs, matching the recovery for
    late-imported persistent views.

    The default :meth:`from_custom_id` reads a group as an ``int`` when
    ``__init__`` annotates its parameter ``int`` or ``Optional[int]``, and
    always for one named ``user_id``, ``guild_id``, ``channel_id``,
    ``role_id``, or ``message_id``. Any other group stays a ``str``.

    ``discord.py`` requires ``template=`` on every ``DynamicItem``
    subclass, so intermediate abstract bases in user code are not
    supported by the upstream API. Subclass this class directly with
    a concrete template.

    discord.py sends a click to every class whose template matches the
    whole id, so a build raises ``ValueError`` when the template matches
    only the start of the button's id, or another class's template matches
    it too: a template needs a prefix of its own (the roles panel's buttons
    use ``roles:``). A subclass's ``interaction_check`` returning False
    refuses the click, which ``on_unauthorized()`` answers (by default with
    ``unauthorized_message``).

    Example::

        class CloseTicket(
            DynamicPersistentButton,
            template=r"ticket:close:(?P<channel_id>[0-9]+)",
        ):
            def __init__(self, *, channel_id: int):
                super().__init__(
                    discord.ui.Button(
                        label="Close Ticket",
                        style=discord.ButtonStyle.danger,
                        custom_id=f"ticket:close:{channel_id}",
                    )
                )
                self.channel_id = channel_id

            async def on_click(self, interaction):
                await self.respond(
                    interaction, f"Closing ticket {self.channel_id}.", ephemeral=True
                )
    """

    _persistent: bool = True

    # Ack backstop for the dynamic-dispatch path, which has no view-level
    # ``_scheduled_task`` timer. Mirrors ``_StatefulMixin.auto_defer_delay``.
    auto_defer_delay: float = 2.5

    # A user's second click, while their first is running and has had no
    # reply, edit, modal, or activity, is dropped; True runs every click
    # (see StatefulButton).
    allow_double_click: bool = False

    # Whether respond() replies privately by default, here and in the modals this
    # button opens. ephemeral= in a call wins.
    ephemeral_replies: bool = False

    # The text of the default on_error()'s reply to a click whose on_click or
    # interaction_check raised; None logs the error and sends nothing.
    error_message: Optional[str] = "That didn't work because of an error in the bot."

    # The ephemeral reply to a click the subclass's interaction_check refused;
    # None acknowledges the click with no reply.
    unauthorized_message: Optional[str] = "You cannot interact with this."

    # Permissions every click must hold, read from interaction.permissions on
    # each click (a staff button on a public panel); None sets no rule.
    required_permissions: Optional[discord.Permissions] = None

    # The ephemeral reply to a click that lacks required_permissions; {permissions}
    # names only what it lacks, and None acknowledges the click with no reply.
    missing_permissions_message: Optional[str] = "You need {permissions} to use this."

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _check_dynamic_id(type(self), self.custom_id)
        # The id is template-matched and fixed, so with_cooldown keys a
        # cooldown on it, as on any id the caller provided.
        self._provided_custom_id = True

    @property
    def custom_id(self) -> str:
        """The id the button carries, which its template matches whole."""
        return self.item.custom_id

    @custom_id.setter
    def custom_id(self, value: str) -> None:
        if isinstance(value, str) and self.template.match(value):
            _check_dynamic_id(type(self), value)
        discord.ui.DynamicItem.custom_id.fset(self, value)

    def __init_subclass__(cls, **kwargs):
        """Auto-register every concrete subclass for bot-level dispatch.

        ``discord.py`` enforces ``template=`` on every subclass, so any
        class that reaches this method is dispatch-ready. Register it
        unconditionally; the only class that never appears here is
        ``DynamicPersistentButton`` itself, because a class's
        ``__init_subclass__`` runs on its subclasses, not on itself.

        Also validates ``auto_defer_delay`` (a positive number under Discord's
        3s ack deadline) at definition time, sharing the check ``Modal`` uses,
        and ``allow_double_click`` and ``ephemeral_replies`` (bools). With the default
        :meth:`from_custom_id`, a template group ``__init__`` cannot take, or
        a required parameter of ``__init__`` no group supplies, raises
        ``TypeError``.
        """
        super().__init_subclass__(**kwargs)
        check_private_names(cls)
        validate_ack_delay(cls.__name__, "auto_defer_delay", cls.auto_defer_delay)
        for name in ("allow_double_click", "ephemeral_replies"):
            if not isinstance(getattr(cls, name), bool):
                raise TypeError(
                    f"{cls.__name__}.{name} must be a bool, got {type(getattr(cls, name)).__name__}"
                )
        for name in ("error_message", "unauthorized_message"):
            _check_message_text(f"{cls.__name__}.{name}", getattr(cls, name))
        declared = _class_declarations(cls, DynamicPersistentButton)
        for name, params in _DYNAMIC_HOOKS.items():
            if name in declared:
                _check_hook_override(cls, name, declared[name], params)
        own = cls.__dict__.get("from_custom_id")
        if isinstance(own, classmethod) and not getattr(
            own.__func__, "_cascadeui_for_click", False
        ):
            cls.from_custom_id = classmethod(_for_click(own.__func__))
        elif isinstance(own, staticmethod) and not getattr(
            own.__func__, "_cascadeui_for_click", False
        ):
            cls.from_custom_id = staticmethod(_for_click(own.__func__))
        if (
            getattr(cls.from_custom_id, "__func__", None)
            is DynamicPersistentButton.from_custom_id.__func__
        ):
            _check_template_groups(cls)
        cls._cascadeui_int_groups = _int_groups_of(cls)
        _checked_permissions(f"{cls.__name__}.required_permissions", cls.required_permissions)
        _check_format_template(
            f"{cls.__name__}.missing_permissions_message",
            cls.missing_permissions_message,
            {"permissions": "the **Manage Messages** permission"},
        )
        # The check lookup finds, on the class or on a mixin listed before the
        # button, in any shape (a staticmethod, a partialmethod): discord.py's own,
        # on DynamicItem or Item, is no check of the user's.
        owner = next(k for k in cls.__mro__ if "interaction_check" in k.__dict__)
        check = owner.__dict__["interaction_check"]
        if not getattr(check, "_cascadeui_answers_refusal", False):
            if owner not in (discord.ui.DynamicItem, discord.ui.Item):
                cls.interaction_check = _answering_refusal(check)
            elif cls.required_permissions is not None:
                # No check of its own: the permissions are the whole rule, answered
                # as a refused check is.
                cls.interaction_check = _answering_refusal(_any_click)
        _dynamic_button_classes[_class_key(cls)] = cls

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        """Reconstruct this item from a matched ``custom_id``.

        Default behavior: extract ``match.groupdict()``, convert to
        ``int`` the captures named after a Discord id and those whose
        ``__init__`` parameter is annotated ``int`` or ``Optional[int]``,
        and call ``cls(**captures)``. The subclass ``__init__`` receives
        the captured values as keyword arguments and builds the
        underlying Button.

        Override when the subclass needs custom extraction (an enum
        member, combined keys, lookup-based restoration).
        A button built here, by the default or an override, stands for
        one already posted, so its id is not checked again.
        """
        captures = coerce_snowflake_match(match.groupdict(), _SNOWFLAKE_CAPTURES)
        captures = _read_int_groups(cls, captures)
        return _built_for_click(lambda: cls(**captures))

    async def _auto_defer_timer(self, interaction) -> None:
        """Defer the interaction if ``on_click`` has not responded in time.

        Dynamic items dispatch outside a view's ``_scheduled_task``, so this is
        the click's only ack backstop. A role toggle runs one or two REST role
        mutations before its response, on the 3s interaction clock; without this
        timer a slow mutation drops the interaction (10062). Armed before
        ``on_click``, not after, because a trailing defer fires too late to beat
        the wall when the pre-response work is itself the slow part.
        """
        await ack_backstop(
            interaction, self.auto_defer_delay, owner=self.__class__.__name__, log=logger
        )

    async def callback(self, interaction):
        """Dispatch to :meth:`on_click`, binding ``_CURRENT_INTERACTION``.

        Subclasses override :meth:`on_click` rather than this method.
        The contextvar binding matches :class:`StatefulComponent`'s
        pattern so state dispatches inside ``on_click`` engage the
        acting-view fast path in ``_StatefulMixin.refresh()`` when a
        :class:`PersistentView` hosts this button and reacts to the
        same state change.

        An auto-defer timer is armed before ``on_click`` (the dynamic
        dispatch path has no ``_scheduled_task`` backstop), and a
        post-callback defer acks a fast callback that edited via the
        channel endpoint without touching the interaction response.

        A user's second click on the button, on the same message, sent while
        their first is still running and has had no reply, edit, modal, or
        activity (the library's own followups included), is
        acknowledged and dropped, since it asks for what the first click is
        doing. A class that sets ``allow_double_click`` runs every click.
        """
        token = _CURRENT_INTERACTION.set(interaction)
        defer_task = self.__dict__.pop("_ack_timer", None) or asyncio.create_task(
            self._auto_defer_timer(interaction)
        )
        if interaction.message is not None:
            _put_off_timeouts(interaction.message)
        stalled: dict = {}
        replied: set = set()
        clicking = None
        try:
            if not self.allow_double_click:
                pressed = (
                    getattr(interaction.user, "id", None),
                    getattr(interaction.message, "id", None),
                    self.custom_id,
                )
                held = _clicks_in_flight(pressed)
                if held and not _answered_on_screen(held[-1][0], held[-1][2]):
                    logger.debug(
                        f"Dropped a click on {type(self).__name__} ({self.custom_id!r}): "
                        f"the second click of a double-click"
                    )
                    return
                clicking = (interaction, asyncio.current_task(), replied)
                _dynamic_clicks_in_flight.setdefault(pressed, []).append(clicking)
            with _collect_replies(replied), _collect_stalled_renders() as stalled:
                await await_maybe(self.on_click(interaction))
        except Exception as error:
            # Still the click's own: a second one is dropped until this has answered.
            with _collect_replies(replied):
                await self._report_error(interaction, error)
        finally:
            if _destroyed():
                raise
            if clicking is not None:
                _release_click(pressed, clicking)
            _CURRENT_INTERACTION.reset(token)
            if not defer_task.done():
                defer_task.cancel()
            await trailing_ack(interaction, owner=self.__class__.__name__, log=logger)
            _adopt_on_views_showing(interaction)
            await ship_stalled_renders(stalled)

    async def respond(
        self,
        interaction,
        content: Optional[str] = None,
        *,
        ephemeral: Optional[bool] = None,
        refused: bool = False,
        **kwargs,
    ) -> Optional[discord.Message]:
        """Send an interaction response, falling back to followup if already acked.

        ``callback`` arms an auto-defer timer before ``on_click`` runs, so a
        direct ``interaction.response.send_message`` raises
        ``InteractionResponded`` once that timer has acked. This checks
        ``interaction.response.is_done()`` and routes to
        ``interaction.followup.send`` when the slot is already consumed.
        The dynamic-item path has no view instance, so this mirrors
        ``_StatefulMixin.respond`` on the button itself, returning the message
        the reply posted, or None when Discord returned none. With
        ``ephemeral`` left out, the class's ``ephemeral_replies`` decides.
        ``refused`` is taken as a view's ``respond()`` takes it, and does nothing
        here, since a button shows no pick.
        """
        _require_bool(f"{type(self).__name__}.respond()", "refused", refused)
        if ephemeral is None:
            ephemeral = self.ephemeral_replies
        return await respond_safe(interaction, content, ephemeral=ephemeral, **kwargs)

    async def edit_message(
        self,
        interaction,
        *,
        content: Optional[str] = MISSING,
        embed: Optional[discord.Embed] = MISSING,
        embeds: Sequence[discord.Embed] = MISSING,
        attachments: Sequence[Union[discord.Attachment, discord.File]] = MISSING,
        view: Optional[Union[discord.ui.View, discord.ui.LayoutView]] = MISSING,
        allowed_mentions: Optional[discord.AllowedMentions] = MISSING,
        delete_after: Optional[float] = None,
    ) -> Optional[discord.Message]:
        """Edit the message the button is on, however the click was answered.

        The sibling of :meth:`respond` for the message itself. ``callback``
        arms an auto-defer timer before ``on_click`` runs, so a direct
        ``interaction.response.edit_message`` raises ``InteractionResponded``
        once that timer has acked, and ``interaction.edit_original_response``
        edits the button's own reply once it has sent one. This answers the
        click with the edit when nothing has, and edits the message itself
        otherwise.

        Takes what every way of editing a message takes, and leaves what is not
        given as it is; ``view=None`` removes the buttons. A live panel on the
        message draws over the edit at its next redraw. Returns the edited
        message, or None when Discord returned none with its answer.

        Raises what discord.py's edits raise when Discord refuses the edit. One
        whose connection drops while it answers the click is sent once more.
        """
        kwargs = {
            "content": content,
            "embed": embed,
            "embeds": embeds,
            "attachments": attachments,
            "view": view,
            "allowed_mentions": allowed_mentions,
        }
        kwargs = {name: value for name, value in kwargs.items() if value is not MISSING}
        if delete_after is not None:
            kwargs["delete_after"] = delete_after
        message = await _edit_clicked(
            interaction,
            kwargs,
            owner=type(self).__name__,
            # As a view's one-request answer: the timer acks a click whose edit stalls.
            bound=max(0.5, self.auto_defer_delay - 1.0),
        )
        _note_edited_elsewhere(interaction)
        return message

    async def open_modal(
        self,
        interaction,
        modal: discord.ui.Modal,
        *,
        fallback_message: Optional[str] = None,
    ) -> bool:
        """Open a modal, with a fallback if the response slot is consumed.

        The sibling of :meth:`respond` for the one response type that cannot
        follow a defer. ``callback`` arms an auto-defer timer before
        ``on_click`` runs, so a bare ``interaction.response.send_modal``
        raises once that timer has acked; this routes to an ephemeral
        fallback instead. Returns ``True`` when the modal opened. A modal
        that already took a submission raises ``RuntimeError``, since
        discord.py never takes it back; build a new one for each open.

        The submission passes this button's access check again (its
        ``interaction_check`` and ``required_permissions``), so a modal left
        open does not outlive a permission the person lost.
        """
        # Read on submission, to check it as a click is checked.
        from .inputs import _steps_of

        _steps_of(modal)._opened_by_button = self
        return await open_modal_safe(interaction, modal, fallback_message=fallback_message)

    async def _report_error(self, interaction, error: Exception) -> None:
        """Call ``on_error()``, and answer for it when its own answer came too late."""
        # A test helper delivering the click raises it.
        _note_click_error(error)
        replied: set = set()
        try:
            with _collect_replies(replied):
                await await_maybe(self.on_error(interaction, error))
        except (discord.InteractionResponded, *DISCORD_CALL_ERRORS) as failure:
            if not _answered_too_late(failure, interaction, replied):
                raise
            modal = _failed_modal(interaction)
            what = "click" if modal is None else "submission"
            delay = (self if modal is None else modal).auto_defer_delay
            logger.warning(
                f"on_error() of {type(self).__name__} answered through interaction.response "
                f"after the {what} was acknowledged ({describe_discord_error(failure)}), so the "
                f"default error reply was sent in its place. Reply through respond(), which sends "
                f"a followup once the {what} is acknowledged, {delay}s after it "
                f"arrives. The {what}'s error:",
                exc_info=(type(error), error, error.__traceback__),
            )
            await _send_error_reply(
                interaction, self.error_message, owner=type(self).__name__, log=logger
            )

    async def on_error(self, interaction, error: Exception) -> None:
        """Called when ``on_click()``, or the ``interaction_check`` before it, raises.

        Also called for a modal the button opened that has no ``on_error()``
        of its own. An override that shows the person nothing for a modal gets
        the default reply sent after it.

        The default logs the error with its traceback and replies with
        ``error_message`` in an ephemeral embed, as a view's ``on_error()``
        does. ``error_message = None`` sends nothing. Override for a reply or
        logging of your own, replying through ``self.respond(interaction, ...)``;
        the click is acknowledged after it when the override sends nothing.
        """
        owner = type(self).__name__
        modal = _failed_modal(interaction)
        # A modal's error was explained as it was handed over, with the modal's own delay.
        if modal is None:
            _explain_late_answer(
                error,
                interaction,
                owner=owner,
                delay=self.auto_defer_delay,
                fix="answer through respond() or edit_message(), which work either way",
            )
        where = "a click on" if modal is None else f"the modal {modal.title!r} of"
        logger.error(
            f"Error in {where} {owner} ({self.custom_id!r}): {error}",
            exc_info=(type(error), error, error.__traceback__),
        )
        await _send_error_reply(interaction, self.error_message, owner=owner, log=logger)

    async def _report_refused_error(self, interaction, error: Exception) -> None:
        """``_report_error()`` for a refusal that raised; an ``on_error()`` that raises too leaves the default reply."""
        try:
            await self._report_error(interaction, error)
        except Exception:
            logger.exception(f"on_error() of {type(self).__name__} raised")
            await _send_error_reply(
                interaction, self.error_message, owner=type(self).__name__, log=logger
            )

    async def _answer_refusal(self, interaction, replied, hook_name, *extra) -> None:
        """Answer a refused click through ``hook_name``, unless the check answered it."""
        if _answered_on_screen(interaction, replied):
            return
        message_name = {
            "on_unauthorized": "unauthorized_message",
            "on_missing_permissions": "missing_permissions_message",
        }[hook_name]
        try:
            with _collect_replies(replied):
                await await_maybe(getattr(self, hook_name)(interaction, *extra))
        except (discord.InteractionResponded, *DISCORD_CALL_ERRORS) as failure:
            if not _answered_too_late(failure, interaction, replied):
                await self._report_refused_error(interaction, failure)
            else:
                logger.warning(
                    f"{hook_name}() of {type(self).__name__} answered through "
                    f"interaction.response after the click was acknowledged "
                    f"({describe_discord_error(failure)}), so the default {hook_name}() ran in its "
                    f"place ({message_name}). Reply through respond(), which sends a followup once the "
                    f"click is acknowledged, {self.auto_defer_delay}s after it arrives."
                )
                await getattr(DynamicPersistentButton, hook_name)(self, interaction, *extra)
        except Exception as error:
            # The person was refused and told nothing, so they get the error reply.
            await self._report_refused_error(interaction, error)
        # Whatever the hook left unanswered is acknowledged, so the click does not fail.
        await trailing_ack(interaction, owner=type(self).__name__, log=logger)

    async def on_unauthorized(self, interaction) -> None:
        """Called when the subclass's ``interaction_check`` refuses a click.

        The default sends ``unauthorized_message`` as an ephemeral reply, or
        nothing when it is ``None``. Override for a reply of your own
        (``self.respond(interaction, ...)``), logging, or a mention; the click
        is acknowledged after it when the override sends nothing. It is not
        called when the check answered the click itself.
        """
        await _reply_privately(
            interaction,
            self.unauthorized_message,
            what="unauthorized reply",
            owner=type(self).__name__,
            log=logger,
        )

    async def on_missing_permissions(self, interaction, missing: discord.Permissions) -> None:
        """Called when the clicker lacks ``required_permissions``.

        ``missing`` holds only the permissions they lack. The default sends
        ``missing_permissions_message`` as an ephemeral reply, its
        ``{permissions}`` naming them, or nothing when it is ``None``; the
        click is acknowledged after it when the override sends nothing.
        """
        if self.missing_permissions_message is None:
            return
        text = self.missing_permissions_message.format(permissions=_permission_phrase(missing))
        await _reply_privately(
            interaction,
            text,
            what="missing-permissions reply",
            owner=type(self).__name__,
            log=logger,
        )

    async def on_click(self, interaction) -> None:
        """Handle the click. Default: no-op.

        Subclasses override to implement click behavior. The captured
        values from the ``custom_id`` template are available as
        instance attributes that the subclass ``__init__`` set.

        Use ``self.respond(interaction, ...)`` for replies and
        ``self.edit_message(interaction, ...)`` to change the message the
        button is on: ``callback`` arms an auto-defer timer around this method,
        so a bare ``interaction.response.send_message`` or ``edit_message``
        raises ``InteractionResponded`` once the timer has acked.
        """
        pass
