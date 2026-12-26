# // ========================================( Modules )======================================== // #


import contextlib
import contextvars
import logging
import math
import time
from decimal import Decimal
from typing import Any, Callable, Dict, NamedTuple, Optional, Tuple

import discord
from discord import ButtonStyle, Interaction

from ..utils.guards import _check_button_label, _check_emoji, _checked_timeout
from ..utils.hooks import await_maybe
from ..utils.responses import DISCORD_CALL_ERRORS, describe_discord_error, trailing_ack
from ..utils.tasks import _acquires_at_once, _destroyed, _reset_var
from .base import (
    _check_button_styles,
    _describe_callback,
    _refused_by_component,
    refuse_wrong_arity,
)
from .patterns.v2 import _as_written
from .types import EmojiInput

logger = logging.getLogger(__name__)

# // ========================================( Constants )======================================== // #


_VALID_COOLDOWN_SCOPES = frozenset({"user", "guild", "user_guild", "global"})

# (view class, cooldown key) pairs already reported as colliding. A shared
# deadline is a property of the class's build, not of the click that exposed
# it, so one line per shape says everything a repeat would.
_shared_cooldown_warned: set = set()

# The cooldowns a with_confirmation Yes has already checked and started for the
# callback it is running, so each one lets that call through instead of
# finding its own fresh deadline.
_STARTED: contextvars.ContextVar = contextvars.ContextVar(
    "_cascadeui_cooldowns_started", default=frozenset()
)


# // ========================================( Helpers )======================================== // #


def _claim_wrap(component: Any, wrapper: str) -> bool:
    """Record that *wrapper* has wrapped *component*; report a repeat.

    Every wrapper installs itself by reassigning ``component.callback``
    around the previous one. A reactive view calls its build method on each
    render, so wrapping a component that outlives the rebuild stacks a new
    layer every time: five renders leave five nested cooldowns, and five
    nested confirmations demand five clicks of "Yes" for one action. The
    nesting is unbounded and grows with session length.

    Returns ``True`` when *wrapper* is already installed, so the caller can
    hand the component back untouched. Re-wrapping with different arguments
    keeps the first call's arguments; a build method that wraps the same
    component every render is the case this exists for, and it passes the
    same arguments every time.
    """
    wrapped = getattr(component, "_cascadeui_wrapped", None)
    if wrapped is None:
        wrapped = set()
        component._cascadeui_wrapped = wrapped
    if wrapper in wrapped:
        return True

    # Record the caller's own callback before a wrapper hides it: with_cooldown
    # keys deadlines on it. The first claim wins (StatefulComponent stamps it).
    if getattr(component, "_cascadeui_user_callback", None) is None:
        component._cascadeui_user_callback = getattr(component, "callback", None)

    wrapped.add(wrapper)
    return False


class _CooldownGate(NamedTuple):
    """One with_cooldown's check and start, for a confirmation wrapped around it.

    ``refusal(interaction)`` returns the notice for a click inside the
    cooldown, or None; ``start(interaction)`` begins the cooldown.
    """

    refusal: Callable[[Interaction], Optional[str]]
    start: Callable[[Interaction], None]


def _wait_text(seconds: float) -> str:
    """*seconds* as a cooldown notice shows it: rounded up to a tenth, never shorter than the wait.

    Rounded on the number the float prints as, with exact arithmetic, so 0.1
    reads "0.1" and 2.41 reads "2.5"; multiplying by ten as a float can land a
    hair under a whole tenth. An infinite cooldown (``seconds=float("inf")``)
    shows "inf".
    """
    if not math.isfinite(seconds):
        return f"{seconds:.1f}"
    return f"{Decimal(math.ceil(_as_written(seconds) * 10)) / 10:.1f}"


def _gates_of(component: Any) -> Tuple[_CooldownGate, ...]:
    """The cooldowns already wrapped around *component*, innermost first."""
    gates = getattr(component, "_cascadeui_cooldown_gates", ())
    return gates if isinstance(gates, tuple) else ()


def _first_refusal(gates: Tuple[_CooldownGate, ...], interaction: Interaction) -> Optional[str]:
    started = _STARTED.get()
    for gate in gates:
        if gate in started:
            continue
        notice = gate.refusal(interaction)
        if notice is not None:
            return notice
    return None


async def _send_notice(component: Any, interaction: Interaction, text: str) -> None:
    """Answer *interaction* privately with *text*, through the view's respond() when it has one."""
    from ..views.base import _StatefulMixin

    view = component.view
    if isinstance(view, _StatefulMixin):
        await view.respond(interaction, text, ephemeral=True)
    elif not interaction.response.is_done():
        await interaction.response.send_message(text, ephemeral=True)
    else:
        await interaction.followup.send(text, ephemeral=True)


def _panel_turn(panel: Any, interaction: Interaction):
    """The panel's click turn for ``interaction``, or None when the panel runs clicks side by side."""
    from ..views.base import _StatefulMixin

    if isinstance(panel, _StatefulMixin) and panel.serialize_interactions is True:
        return panel._interaction_turn(interaction)
    return None


def _is_stateful(panel: Any) -> bool:
    from ..views.base import _StatefulMixin

    return isinstance(panel, _StatefulMixin)


def _panel_closed(panel: Any) -> bool:
    """Whether the panel a prompt was opened from has closed or handed its message on."""
    if _is_stateful(panel):
        return panel._closed() is True
    return panel is not None and panel.is_finished() is True


def _panel_moved_on(panel: Any) -> bool:
    """Whether the panel handed its message to a screen still open, where its session goes on."""
    from ..views.base import _StatefulMixin

    if not isinstance(panel, _StatefulMixin):
        return False
    successor = panel._last_successor()
    return successor is not panel and successor._closed() is not True


def _ended_text(panel: Any) -> Optional[str]:
    """What a prompt shows when its panel has closed: the panel's ``session_ended_message``."""
    from ..views.base import _StatefulMixin

    if isinstance(panel, _StatefulMixin):
        return panel.session_ended_message
    return _StatefulMixin.session_ended_message


def _ended_hook(panel: Any) -> Optional[Callable]:
    """The panel's ``on_session_ended()`` when its class overrides it, else None.

    An override answers the person itself (a localized reply, an embed), so
    the prompt only loses its buttons; the library's own hook would send the
    text the prompt already shows.
    """
    from ..views._handoff import _HandoffMixin
    from ..views.base import _StatefulMixin

    if not isinstance(panel, _StatefulMixin):
        return None
    hook = panel.on_session_ended
    if getattr(hook, "__func__", None) is _HandoffMixin.on_session_ended:
        return None
    return hook


async def _report_to_panel(
    panel: Any, interaction: Interaction, error: Exception, component: Any
) -> None:
    """Hand an error a prompt's answer raised to the view of the control it confirms.

    Unwrapped, that control's callback reports there. The prompt's own view
    would only log it, leaving the person with "Confirmed." for work that failed.
    """
    report = getattr(type(panel), "_report_error", None)
    if report is not None:
        await report(panel, interaction, error, component)
    elif panel is not None:
        await panel.on_error(interaction, error, component)
    else:
        raise error


class _ConfirmationView(discord.ui.View):
    """Inner view for ``with_confirmation``.

    Disables its buttons on timeout so a late click reflects expiry instead of
    erroring with "didn't respond in time". ``message`` is captured after the
    prompt is sent so the disabled state can be edited onto it.
    """

    def __init__(self, timeout: float):
        super().__init__(timeout=timeout)
        self.message: Optional[discord.Message] = None

    async def on_timeout(self) -> None:
        for item in self.children:
            if hasattr(item, "disabled"):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except DISCORD_CALL_ERRORS as e:
                logger.debug(
                    f"with_confirmation prompt timeout edit failed: {describe_discord_error(e)}"
                )


# // ========================================( Functions )======================================== // #


def with_loading_state(
    component: Any,
    loading_label: str = "Loading...",
    loading_emoji: EmojiInput = None,
) -> Any:
    """Add loading state to a component.

    While the original callback runs, the component is disabled and its label
    is replaced with ``loading_label``; both are put back when it returns or
    raises. A click the component itself refuses (its ``owner_only``) shows
    no loading state, and neither does a click inside a ``with_cooldown``
    applied before this wrapper: it gets the cooldown's notice.

    On a CascadeUI view the loading state and the restore each ship through
    ``view.refresh()`` as an edit of the message, under its rate-limit
    backoff, render-hash skip, and cooldown, and the click's response is left
    to the callback, so ``self.respond()`` and ``self.open_modal()`` work as
    without the wrapper. On a plain discord.py view the loading state answers
    the click while it is open, so the callback finds the interaction already
    answered and replies through ``interaction.followup.send()``.

    Args:
        component: The component to wrap.
        loading_label: Text shown on the button while loading.
        loading_emoji: Optional emoji shown on the button while loading.
    """
    # Shown only once the button is clicked, so checked here and not at the send.
    _check_button_label("with_loading_state: loading_label", loading_label)
    _check_emoji("with_loading_state: loading_emoji", loading_emoji)
    if _claim_wrap(component, "with_loading_state"):
        return component

    original_callback = component.callback
    original_label = component.label if hasattr(component, "label") else None
    original_emoji = component.emoji if hasattr(component, "emoji") else None
    gates = _gates_of(component)

    async def loading_callback(interaction: Interaction) -> None:
        if await _refused_by_component(component, interaction):
            return
        notice = _first_refusal(gates, interaction)
        if notice is not None:
            await _send_notice(component, interaction, notice)
            return
        view = component.view

        component.disabled = True
        if hasattr(component, "label"):
            component.label = loading_label
        if loading_emoji is not None and hasattr(component, "emoji"):
            component.emoji = loading_emoji

        # A stateful view edits through refresh() (throttle, digest, backoff);
        # a plain view through the response slot, skipped once it is consumed.
        from ..views.base import _StatefulMixin

        if isinstance(view, _StatefulMixin) and view._message is not None:
            try:
                await view.refresh()
            except Exception as e:
                logger.debug(
                    f"with_loading_state pre-edit refresh failed on {type(view).__name__}: {e}"
                )
        elif not interaction.response.is_done():
            try:
                await interaction.response.edit_message(view=view)
            except (*DISCORD_CALL_ERRORS, discord.InteractionResponded) as e:
                # Matches the stateful branch above: showing the loading
                # state is cosmetic, and failing to show it must not
                # cancel the action the click asked for.
                logger.debug(
                    f"with_loading_state pre-edit failed on "
                    f"{type(view).__name__}: {describe_discord_error(e)}"
                )

        try:
            await await_maybe(original_callback(interaction))
        except discord.InteractionResponded as exc:
            raise RuntimeError(
                f"The callback wrapped by with_loading_state tried to use "
                f"interaction.response, which was already consumed to show "
                f"the loading state. Use interaction.followup.send() instead."
            ) from exc
        finally:
            if _destroyed():
                raise
            component.disabled = False
            if hasattr(component, "label") and original_label is not None:
                component.label = original_label
            if hasattr(component, "emoji"):
                component.emoji = original_emoji

            # Restore edit goes through refresh() for stateful views so
            # the restore participates in cooldown throttling + 429 backoff
            # rather than racing with state-driven refreshes; plain views
            # fall back to the interaction-message edit path.
            try:
                if hasattr(view, "is_finished") and view.is_finished():
                    pass
                elif isinstance(view, _StatefulMixin) and view._message is not None:
                    await view.refresh()
                elif interaction.message:
                    await interaction.message.edit(view=view)
            except Exception as e:
                logger.debug(
                    f"with_loading_state restore edit failed on {type(view).__name__}: {e}"
                )

    component.callback = loading_callback
    return component


def with_confirmation(
    component: Any,
    title: str = "Confirm Action",
    message: str = "Are you sure?",
    color: discord.Color = discord.Color.yellow(),
    confirm_label: str = "Yes",
    cancel_label: str = "No",
    confirm_style: ButtonStyle = ButtonStyle.success,
    cancel_style: ButtonStyle = ButtonStyle.danger,
    confirmed_message: str = "Confirmed.",
    cancelled_message: str = "Cancelled.",
    on_cancel: Optional[Callable] = None,
    timeout: float = 60.0,
) -> Any:
    """Add a confirmation step to a component.

    When the component is clicked, an ephemeral confirmation prompt is shown.
    If confirmed, the prompt is edited to ``confirmed_message`` and the
    original callback is called. If cancelled, the prompt is edited to
    ``cancelled_message`` and the optional ``on_cancel`` callback is called.
    Both terminal paths call ``stop()`` on the inner confirmation View so
    the timeout task is cancelled immediately instead of lingering until
    the natural expiry. The prompt takes one answer: a click on either
    button sent before the first answer landed is acknowledged and dropped.

    A ``with_cooldown`` applied before this wrapper is checked at the click,
    so a click inside its cooldown gets the cooldown's notice and no prompt,
    and again at Yes, which starts it: a No leaves the button free, and a Yes
    the cooldown turns away changes the prompt to the notice instead of
    ``confirmed_message``.

    On a CascadeUI view that takes clicks one at a time
    (``serialize_interactions``), a Yes runs in the view's click turn: a Yes
    sent while a click on the view is still running is acknowledged at once
    and answered when that click ends. A Yes on a view that has closed runs
    nothing, and the prompt shows the view's ``session_ended_message`` (when
    that is None, the prompt keeps its question and loses its buttons). A Yes
    on a view that moved to another screen runs nothing, and the prompt only
    loses its buttons. When the page, tab, or step has turned meanwhile to one
    showing the same control, a Yes would act on that one, so it runs nothing
    and the prompt shows ``cancelled_message``. A view whose class overrides
    ``on_session_ended()`` answers with its override instead, and the prompt
    loses its buttons. On a plain discord.py view, a Yes after ``stop()``
    runs nothing and the prompt shows "This session has ended."

    The original callback (and ``on_cancel``) receive the confirmation
    button's interaction with the response already consumed.
    Use ``self.respond(interaction, ...)`` for any replies.

    Args:
        component: The component to wrap.
        title: Embed title for the confirmation prompt.
        message: Embed description for the confirmation prompt.
        color: Embed color for the confirmation prompt.
        confirm_label: Label for the confirm button.
        cancel_label: Label for the cancel button.
        confirm_style: Style for the confirm button.
        cancel_style: Style for the cancel button. Either style raises
            ``TypeError`` when it is not a ``discord.ButtonStyle``, and
            ``ValueError`` when it is link or premium, which sends no click.
        confirmed_message: Text shown after confirming.
        cancelled_message: Text shown after cancelling.
        on_cancel: Optional callback invoked on cancel, after the prompt changes.
            It waits for a click still running on an open panel, as a Yes
            does, and runs on a closed panel too.
        timeout: Seconds before the confirmation prompt expires. A value that
            is not a number raises ``TypeError``, and NaN or a negative
            number ``ValueError``.
    """
    _checked_timeout(with_confirmation, timeout, subject="with_confirmation: timeout")
    _check_button_styles(
        "with_confirmation", confirm_style=confirm_style, cancel_style=cancel_style
    )
    # The prompt is sent on the click, so its labels are checked here.
    _check_button_label("with_confirmation: confirm_label", confirm_label)
    _check_button_label("with_confirmation: cancel_label", cancel_label)
    # Called with the No click, long after this call, as confirm_section's and
    # ConfirmationButtons' on_cancel are.
    if on_cancel is not None:
        refuse_wrong_arity(
            on_cancel,
            1,
            lambda: f"with_confirmation: on_cancel {_describe_callback(on_cancel)} cannot be called "
            f"with (interaction).\n  Fix: accept the interaction the No click passes.",
            where="with_confirmation: on_cancel",
        )
    if _claim_wrap(component, "with_confirmation"):
        return component

    original_callback = component.callback
    # Only the cooldowns wrapped before this call sit inside it; one wrapped
    # after it runs first and starts at the click, as it always has.
    gates = _gates_of(component)

    async def confirmation_callback(interaction: Interaction) -> None:
        if await _refused_by_component(component, interaction):
            return
        notice = _first_refusal(gates, interaction)
        if notice is not None:
            await _send_notice(component, interaction, notice)
            return
        confirmation_view = _ConfirmationView(timeout=timeout)
        # The panel the click came through, read now: removing the control from
        # the panel (remove_item(), clear_row()) clears component.view.
        opener = component.view
        page = opener._acts_on_page(component) if _is_stateful(opener) else None
        # The prompt takes one answer. Its view has no click lock and stops
        # only after the answer runs, so a click sent before the first
        # answer landed (a double-click, or Cancel right after Confirm)
        # would otherwise run too.
        answered = False

        async def _first_answer(click: Interaction) -> bool:
            nonlocal answered
            if not answered:
                answered = True
                return True
            logger.debug("with_confirmation dropped a click on a prompt already answered")
            wrapped = getattr(component, "label", None) or getattr(component, "custom_id", None)
            await trailing_ack(click, owner=f"with_confirmation ({wrapped!r})", log=logger)
            return False

        async def _on_confirm(confirm_interaction: Interaction) -> None:
            if not await _first_answer(confirm_interaction):
                return
            panel = opener
            turn = _panel_turn(panel, confirm_interaction)
            try:
                if turn is not None and not _acquires_at_once(panel._interaction_lock):
                    # A click on the panel is running: acknowledged now, inside
                    # the three seconds, and answered once that click ends.
                    try:
                        await confirm_interaction.response.defer()
                    except (*DISCORD_CALL_ERRORS, discord.InteractionResponded):
                        pass
                hook = None
                async with turn if turn is not None else contextlib.nullcontext():
                    try:
                        hook = await _answer_confirm(confirm_interaction, panel)
                    except Exception as error:
                        await _report_to_panel(panel, confirm_interaction, error, component)
                if hook is not None:
                    await panel._answer_with_hook(hook, confirm_interaction, item=component)
            finally:
                if _destroyed():
                    raise
                confirmation_view.stop()

        async def _answer_confirm(
            confirm_interaction: Interaction, panel: Any
        ) -> Optional[Callable]:
            """Answer a Yes; returns the panel's ``on_session_ended()`` override to run after."""
            closed = _panel_closed(panel)
            # A panel that moved to another screen has not ended its session:
            # the prompt only loses its buttons, as a modal submitted to it
            # draws no notice.
            moved = closed and _panel_moved_on(panel)
            hook = _ended_hook(panel) if closed and not moved else None
            # Checked and started with nothing awaited between, so a Yes on
            # another prompt open for the same cooldown cannot slip in while
            # this one's edit is on the wire.
            turned = not closed and page is not None and panel._page_replaced(component, page)
            if page is not None and not closed and not turned:
                await panel._hear_owed()
            notice = (
                cancelled_message
                if turned
                else None if closed else _first_refusal(gates, confirm_interaction)
            )
            if not closed and notice is None:
                for gate in gates:
                    gate.start(confirm_interaction)
            if closed:
                ended = None if hook is not None or moved else _ended_text(panel)
                shown = (
                    {"view": None}
                    if ended is None
                    else {"content": ended, "embed": None, "view": None}
                )
            else:
                text = confirmed_message if notice is None else notice
                shown = {"content": text, "embed": None, "view": None}
            try:
                if confirm_interaction.response.is_done():
                    await confirm_interaction.edit_original_response(**shown)
                else:
                    await confirm_interaction.response.edit_message(**shown)
            except (*DISCORD_CALL_ERRORS, discord.InteractionResponded):
                # A failed prompt edit must not cancel the confirmed action;
                # the callback acks the slot if it is still open.
                pass
            if closed or notice is not None:
                return hook
            token = _STARTED.set(_STARTED.get() | frozenset(gates))
            try:
                await await_maybe(original_callback(confirm_interaction))
            finally:
                if _destroyed():
                    raise
                _reset_var(_STARTED, token)

        async def _on_cancel(cancel_interaction: Interaction) -> None:
            if not await _first_answer(cancel_interaction):
                return
            try:
                try:
                    await cancel_interaction.response.edit_message(
                        content=cancelled_message, embed=None, view=None
                    )
                except (*DISCORD_CALL_ERRORS, discord.InteractionResponded):
                    # Same containment as _on_confirm: a failed prompt edit must
                    # not skip the on_cancel hook.
                    pass
                if on_cancel is not None:
                    # In the panel's click turn while it is open, as a Yes runs. A
                    # closed panel still gets it: the cleanup it does may be owed.
                    panel = opener
                    turn = None if _panel_closed(panel) else _panel_turn(panel, cancel_interaction)
                    async with turn if turn is not None else contextlib.nullcontext():
                        try:
                            await await_maybe(on_cancel(cancel_interaction))
                        except Exception as error:
                            await _report_to_panel(panel, cancel_interaction, error, component)
            finally:
                if _destroyed():
                    raise
                confirmation_view.stop()

        confirm_button = discord.ui.Button(label=confirm_label, style=confirm_style)
        confirm_button.callback = _on_confirm

        cancel_button = discord.ui.Button(label=cancel_label, style=cancel_style)
        cancel_button.callback = _on_cancel

        confirmation_view.add_item(confirm_button)
        confirmation_view.add_item(cancel_button)

        embed = discord.Embed(title=title, description=message, color=color)

        # Route the prompt through view.respond() when the parent is a
        # CascadeUI view so the library's is_done()-absorbing helper does
        # the branching; plain discord.ui views retain the inline branch.
        from ..views.base import _StatefulMixin

        view = component.view
        prompt_message = None
        if isinstance(view, _StatefulMixin):
            prompt_message = await view.respond(
                interaction, embed=embed, view=confirmation_view, ephemeral=True
            )
        elif not interaction.response.is_done():
            await interaction.response.send_message(
                embed=embed, view=confirmation_view, ephemeral=True
            )
        else:
            prompt_message = await interaction.followup.send(
                embed=embed, view=confirmation_view, ephemeral=True, wait=True
            )

        # Captured so on_timeout can disable the prompt's buttons on screen;
        # best effort, since on_timeout disables them in memory regardless.
        # original_response() is the prompt only when the prompt answered the
        # interaction; after an update or a deferral it is the clicked message.
        if (
            prompt_message is None
            and interaction.response.type is discord.InteractionResponseType.channel_message
        ):
            try:
                prompt_message = await interaction.original_response()
            except DISCORD_CALL_ERRORS as e:
                logger.debug(
                    f"with_confirmation could not capture prompt message: "
                    f"{describe_discord_error(e)}"
                )
        confirmation_view.message = prompt_message

    component.callback = confirmation_callback
    return component


def with_cooldown(
    component: Any,
    seconds: float = 5,
    message: Optional[str] = None,
    scope: str = "user",
    key: Optional[str] = None,
) -> Any:
    """Add a cooldown period to a component.

    While on cooldown, interactions are rejected with an ephemeral message.
    The original callback's interaction is passed through untouched.

    This is the per-user spam guard: it throttles one expensive control for
    one clicker. It is the right tool where ``refresh_cooldown_ms`` is the
    wrong one: that attribute paces a whole view's background re-renders,
    so using it to deter spam punishes every viewer for one user's clicking.

    Deadlines are held on the owning view, not in this call, so they survive
    the component being rebuilt. A reactive view constructs a fresh component
    on every render and wraps it again, which would otherwise discard the
    deadline recorded on the previous click before the next one lands. And
    since an accepted click is what triggers the rebuild, the cooldown would
    never fire at all. Deadlines last as long as the view instance: a fresh
    open, or a pop that reconstructs the view, starts clean. A component with
    no view falls back to per-call storage.

    Applied before ``with_confirmation``, the cooldown is checked when the
    button is clicked and starts at Yes; applied after it, the cooldown runs
    first and starts at the click, so a No spends it.

    Args:
        component: The component to wrap.
        seconds: Duration of the cooldown in seconds. Fractional values
            work: the rejection notice reports the time left rounded up
            to a tenth of a second, so it never shows a wait shorter than
            the real one, and a sub-second guard reads as "0.2s" rather
            than "0.0s".
        message: Custom cooldown message. Use ``{remaining}`` as a
            placeholder for the time left (e.g. ``"Wait {remaining}s"``).
            The value arrives as text, already rounded up to one decimal,
            so the placeholder takes no format spec. The template is rendered
            once at wrap time, so a typo fails at the call that supplied
            it rather than on a click refused inside the cooldown window.
        scope: Cooldown scope -- ``"user"`` (per-user), ``"guild"``
            (per-guild, shared across all users in a server),
            ``"user_guild"`` (per-user-per-guild, independent cooldowns
            in each server), or ``"global"`` (one cooldown for everyone).
            Matches the four-value scope grammar used by
            ``instance_scope`` and ``state_scope``.
        key: Names the deadline this component reads on the owning view.
            Defaults to the ``custom_id`` when the caller passed one,
            otherwise to the wrapped callback's qualified name. Both are
            stable across rebuilds. Pass an explicit key when neither names
            this control alone: several components wired to one callback,
            or callables minted per item (factory closures, lambdas,
            partials), which all carry the same qualified name. Controls
            that share a name share a deadline and throttle each other.

    Raises:
        TypeError: If ``scope`` or ``message`` is not a string, or
            ``seconds`` is not a number.
        ValueError: If ``scope`` is not one of the valid cooldown scopes,
            ``seconds`` is NaN or negative, or ``message`` cannot render
            with the ``{remaining}`` placeholder.
    """
    if not isinstance(scope, str):
        raise TypeError(
            f"with_cooldown(scope=...) must be one of {sorted(_VALID_COOLDOWN_SCOPES)}, "
            f"got {type(scope).__name__}: {scope!r}"
        )
    if scope not in _VALID_COOLDOWN_SCOPES:
        raise ValueError(
            f"with_cooldown(scope={scope!r}) is not a valid cooldown scope. "
            f"Valid scopes: {sorted(_VALID_COOLDOWN_SCOPES)}"
        )
    # Added to the clock at every click: a str would raise there naming neither
    # the parameter nor this wrapper, and a NaN or negative duration would
    # hold nothing.
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        raise TypeError(
            f"with_cooldown(seconds=...) must be a number of seconds, "
            f"got {type(seconds).__name__}: {seconds!r}"
        )
    if seconds != seconds or seconds < 0:
        raise ValueError(
            f"with_cooldown(seconds=...) must be a non-negative number of seconds, "
            f"got {seconds!r}"
        )

    if _claim_wrap(component, "with_cooldown"):
        return component

    original_callback = component.callback
    # Fallback store for a component with no owning view. A view-attached
    # component never reads this: its deadlines live on the view, which is
    # what carries them across a rebuild.
    orphan_cooldowns: Dict[Any, float] = {}
    default_message = "This action is on cooldown. Try again in {remaining} seconds."
    if message is not None:
        if not isinstance(message, str):
            raise TypeError(
                f"with_cooldown(message=...) must be a str or None, "
                f"got {type(message).__name__}: {message!r}"
            )
        # Rendered with the value the refusal branch really passes (a
        # pre-formatted string, not the float it reads like), so a format
        # spec such as {remaining:.0f} is refused here too, not only a
        # typo'd placeholder.
        try:
            message.format(remaining=_wait_text(0.0))
        except Exception as exc:
            raise ValueError(
                f"with_cooldown(message=...) cannot be rendered: "
                f"{type(exc).__name__}: {exc}\n"
                f"  Fix: the only placeholder is {{remaining}}, and it arrives "
                f"as text already rounded to one decimal, so it takes no format spec."
            ) from exc
    # Resolved once, from something a rebuild keeps. A generated custom_id is
    # not one: it is random hex at wrap time and later follows the label, so a
    # relabeling toggle would restart its cooldown on every flip. The callback
    # is read through the stateful wrapper, whose qualname every component shares.
    _keyed_on = getattr(component, "_cascadeui_user_callback", None) or original_callback
    if key:
        cooldown_key = key
    elif getattr(component, "_provided_custom_id", False) is True:
        cooldown_key = component.custom_id
    else:
        cooldown_key = getattr(_keyed_on, "__qualname__", None) or repr(component)

    # Recorded so a rejected click can ask whether the control it just
    # throttled is the one clicked. Only a defaulted key can be
    # wrong this way: an explicit key or custom_id names one control by
    # construction.
    component._cascadeui_cooldown_key = cooldown_key
    component._cascadeui_cooldown_key_defaulted = not (
        key or getattr(component, "_provided_custom_id", False) is True
    )

    def _get_key(interaction: Interaction) -> Any:
        if scope == "guild":
            return interaction.guild_id or interaction.user.id
        elif scope == "user_guild":
            return (interaction.user.id, interaction.guild_id)
        elif scope == "global":
            return "__global__"
        return interaction.user.id

    def _warn_if_key_is_shared(view: Any) -> None:
        """Report a deadline that answers for controls the caller meant to split.

        Callables minted per item carry one qualified name, so a loop of
        buttons defaults to one deadline and the first click throttles the
        rest. Several controls wired deliberately to one callback are the
        supported shape this stays quiet on: a bound method is a fresh
        object on every attribute read, but two reads of the same method
        compare equal, so the set below collapses them.
        """
        walk = getattr(view, "walk_children", None)
        try:
            items = list(walk()) if callable(walk) else list(getattr(view, "children", ()))
        except Exception:
            return

        sharers = [
            item
            for item in items
            if getattr(item, "_cascadeui_cooldown_key", None) == cooldown_key
            and getattr(item, "_cascadeui_cooldown_key_defaulted", False)
        ]
        if len(sharers) < 2:
            return
        callbacks = {
            getattr(item, "_cascadeui_user_callback", None) or item.callback for item in sharers
        }
        if len(callbacks) < 2:
            return

        marker = (type(view).__qualname__, cooldown_key)
        if marker in _shared_cooldown_warned:
            return
        _shared_cooldown_warned.add(marker)
        logger.warning(
            f"{len(sharers)} controls in {type(view).__qualname__} share the cooldown "
            f"name {cooldown_key!r}, so throttling one throttles the others. Their "
            f"callbacks differ, so this is a name collision rather than deliberate "
            f"sharing: callables built per item carry one qualified name. Give each "
            f"control a custom_id= or a with_cooldown(key=...)."
        )

    def _deadlines() -> Dict[Any, float]:
        """Deadlines for this component, read at click time.

        The view is resolved per click rather than captured at wrap time,
        because a component is wrapped before it is added to its view.
        """
        view = getattr(component, "view", None)
        if view is None:
            return orphan_cooldowns
        store = getattr(view, "_cascadeui_cooldowns", None)
        if store is None:
            store = {}
            view._cascadeui_cooldowns = store
        return store.setdefault(cooldown_key, {})

    def _refusal(interaction: Interaction) -> Optional[str]:
        """The notice for a click inside the cooldown, or None when it may go ahead."""
        cooldowns = _deadlines()
        now = time.monotonic()
        for expired in [k for k, v in cooldowns.items() if now >= v]:
            del cooldowns[expired]
        deadline = cooldowns.get(_get_key(interaction))
        if deadline is None or now >= deadline:
            return None
        view = component.view
        if view is not None:
            _warn_if_key_is_shared(view)
        return (message or default_message).format(remaining=_wait_text(deadline - now))

    def _start(interaction: Interaction) -> None:
        _deadlines()[_get_key(interaction)] = time.monotonic() + seconds

    gate = _CooldownGate(_refusal, _start)
    component._cascadeui_cooldown_gates = _gates_of(component) + (gate,)

    async def cooldown_callback(interaction: Interaction) -> None:
        if await _refused_by_component(component, interaction):
            return
        if gate not in _STARTED.get():
            notice = _refusal(interaction)
            if notice is not None:
                await _send_notice(component, interaction, notice)
                return
            _start(interaction)
        await await_maybe(original_callback(interaction))

    component.callback = cooldown_callback
    return component
