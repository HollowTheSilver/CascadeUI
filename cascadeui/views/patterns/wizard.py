# // ========================================( Modules )======================================== // #


import contextlib
import functools
import inspect
import logging
import math
from typing import Any, Callable, ClassVar, Dict, Iterable, List, Optional, Tuple, Union

import discord
from discord import Interaction
from discord.ui import ActionRow, Button, Container

from ...components.base import StatefulButton
from ...components.patterns.v2 import (
    _builder_items,
    _built_join,
    _join_plan,
    card,
    divider,
    progress_bar,
)
from ...components.types import EmojiInput
from ...utils.deprecation import renamed_from
from ...utils.guards import _as_embed_body, _as_frame_items, _called_too_soon
from ...utils.hooks import await_maybe, can_accept_positional, is_async_callable
from ...utils.responses import DISCORD_CALL_ERRORS
from ...utils.tasks import _destroyed
from ...validation import ValidationResult
from .._common import _running_task
from .._sending import _preload_nav_embed
from ..base import RenderOutcome, _library_load, _StatefulMixin
from ..layout import StatefulLayoutView, _components_in, _fits_first, _room_beside
from ..view import StatefulView
from .types import WizardSchema, _normalize_steps, _refuse_unread

logger = logging.getLogger(__name__)


def _normalize_validation(result, owner: str, index: int):
    """Resolve what a step validator returned into ``(valid, error)``.

    A bare bool is the common near miss and means what it looks like, so
    it is read as ``(result, None)``. A ``ValidationResult``, what a field
    validator returns, is read as ``(valid, message)``. Anything else that
    is not a pair is refused rather than unpacked: a two-character string
    and a two-key dict both unpack without complaint and hand back a
    truthy first element, which advances the wizard past the step the
    validator was rejecting.
    """
    if isinstance(result, bool):
        return result, None
    if isinstance(result, ValidationResult):
        return result.valid, result.message or None
    if isinstance(result, (tuple, list)) and len(result) == 2:
        return result[0], result[1]
    raise TypeError(
        f"{owner} step {index} validator must return (valid, error), a bool, or a "
        f"ValidationResult; got {type(result).__name__}: {result!r}"
    )


def _reads_conditions_once(method):
    """Run a synchronous nav build inside the view's :meth:`_one_reading`."""

    @functools.wraps(method)
    def build(self, *args, **kwargs):
        with self._one_reading():
            return method(self, *args, **kwargs)

    return build


# // ========================================( Shared Mixin )======================================== // #


class _BaseWizardMixin:
    """Version-agnostic wizard logic shared by ``WizardView`` and ``WizardLayoutView``.

    Holds the customization triples, the ``on_finish`` hook, label
    resolvers, and the ``_go_back`` / ``_go_next`` callback bodies.
    V1 and V2 subclasses supply only the button construction and refresh
    paths that genuinely differ between component systems.

    Internal. Not exported. The public hierarchy
    (``WizardView`` / ``WizardLayoutView``) is unchanged.
    """

    _SYNC_HOOKS: ClassVar[tuple] = ("build_extra_items",)

    # // ----( Customization triples )---- // #

    back_button_label: ClassVar[Optional[str]] = None
    back_button_emoji: ClassVar[EmojiInput] = None
    back_button_style: ClassVar[discord.ButtonStyle] = discord.ButtonStyle.secondary

    next_button_label: ClassVar[Optional[str]] = None
    next_button_emoji: ClassVar[EmojiInput] = None
    next_button_style: ClassVar[discord.ButtonStyle] = discord.ButtonStyle.primary

    finish_button_label: ClassVar[Optional[str]] = None
    finish_button_emoji: ClassVar[EmojiInput] = None
    finish_button_style: ClassVar[discord.ButtonStyle] = discord.ButtonStyle.success

    # Callable(current, total) -> str. When None, defaults to "Step {n}/{total}".
    step_indicator_label: ClassVar[Optional[Callable[[int, int], str]]] = None

    # Sent when a validator refuses a step without giving an error of its own.
    validation_failed_message: ClassVar[Optional[str]] = "Finish this step first."

    # _clicks_received when the last Finish settled, and how many are running.
    _finish_mark: int = 0
    _finishing: int = 0
    # Whether the starting step is decided (see _settle_first_step).
    _step_settled: bool = False
    # True while __init__ builds the nav row (see _build_first_nav).
    _conditions_early: bool = False

    # V2-only: render the step's name and a progress bar above its content.
    # Hidden automatically when only one visible step exists (no progress
    # to show). Override ``build_progress_header`` to customize the
    # container. Has no effect on V1 ``WizardView``.
    show_progress_bar: ClassVar[bool] = True

    _BUTTON_STYLE_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._BUTTON_STYLE_ATTRS,
        "back_button_style",
        "next_button_style",
        "finish_button_style",
    )
    _STR_OR_NONE_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._STR_OR_NONE_ATTRS,
        "back_button_label",
        "next_button_label",
        "finish_button_label",
        "validation_failed_message",
    )
    _EMOJI_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._EMOJI_ATTRS,
        "back_button_emoji",
        "next_button_emoji",
        "finish_button_emoji",
    )
    # Adds the library's Exit button, kept through every re-render.
    auto_exit_button: ClassVar[bool] = False

    _BOOL_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._BOOL_ATTRS,
        "show_progress_bar",
        "auto_exit_button",
        "nav_inside_container",
        "nav_divider",
    )
    _HOOK_CALLS: ClassVar[dict] = {
        "on_step_entered": "step_index",
        "on_step_exited": "step_index",
        "on_validation_failed": "step_index, error, interaction",
        "on_finish": "interaction",
    }

    @classmethod
    def _validate_class_attributes(cls) -> None:
        super()._validate_class_attributes()
        label = cls._declarations().get("step_indicator_label")
        if label is not None:
            cls._check_step_indicator_label(label)

    @classmethod
    def _validate_attribute_value(cls, name: str, value) -> None:
        # set_class_attribute() stores the value on the instance, where it is
        # read without binding, so it is checked as it will be called.
        if name == "step_indicator_label":
            if value is not None:
                cls._check_step_indicator_label(value, on_instance=True)
            return
        super()._validate_attribute_value(name, value)

    @classmethod
    def _check_step_indicator_label(cls, label, *, on_instance: bool = False) -> None:
        """Refuse a ``step_indicator_label`` the indicator cannot call.

        It resolves inside the synchronous button build, which cannot await
        it. An async one is not loud there: discord.py stringifies whatever it
        gets, so the indicator renders "<coroutine object ...>" as its label
        and nothing raises. A string, or a function that cannot take
        ``(current, total)`` as it is read, would fail at the first render with
        a message naming neither the attribute nor the fix.

        A class-body value is read through the instance, so it is checked as
        that lookup binds it; ``on_instance`` checks a value
        ``set_class_attribute()`` stored on the view, which is called as it is.
        """
        name = f"{cls.__name__}.step_indicator_label"
        # functools.partial binds as a method only from Python 3.14, so it is
        # refused on every version, as nav_rebuild refuses it.
        if not on_instance and isinstance(label, functools.partial):
            raise TypeError(
                f"{name} is a functools.partial, which binds as a method in a class "
                f"body from Python 3.14 on.\n  Fix: step_indicator_label = staticmethod(...)"
            )
        # Ahead of the arity checks: an async label is wrong whatever it takes.
        if is_async_callable(label):
            raise TypeError(
                f"{name} must be synchronous; it is resolved while building the "
                f"indicator button, which cannot await it, so an async one renders "
                f"as a coroutine repr on the button."
                f"\n  Fix: keep it a plain callable returning str. Resolve anything "
                f"that needs awaiting in on_load and read the result here."
            )
        # A function binds self, a classmethod the class, and a staticmethod or
        # a bound method passes as it is.
        bound = label
        if not on_instance and hasattr(type(label), "__get__"):
            try:
                bound = label.__get__(object(), cls)
            except Exception:
                return
        if not callable(bound):
            raise TypeError(
                f"{name} must be a callable taking (current, total) and returning the "
                f"indicator text, got {type(label).__name__}: {label!r}{_called_too_soon(label)}"
            )
        if can_accept_positional(bound, 2) is False:
            if (
                not on_instance
                and inspect.isfunction(label)
                and can_accept_positional(label, 2) is not False
            ):
                raise TypeError(
                    f"{name} is a function in the class body, so it is called with self "
                    f"first, and it does not take (self, current, total).\n"
                    f"  Fix: step_indicator_label = staticmethod(...), or take self first."
                )
            raise TypeError(f"{name} must take (current, total).")

    # // ----( Override hooks )---- // #

    async def on_finish(self, interaction: Interaction) -> None:
        """Called when the user clicks Finish on the last step.

        Default implementation exits the view; the post-callback defer in
        ``_scheduled_task`` acks the interaction when ``exit()`` routes
        through the channel endpoint. Override to persist wizard state,
        send a confirmation message, or transition to another view.
        """
        await self.exit()

    async def on_step_entered(self, step_index: int) -> None:
        """Called after the wizard advances to ``step_index``.

        Fires on Next, Back, and :meth:`show_step` once
        ``self._current_step`` reflects the new position, before the
        step's builder runs. Default is a no-op. Override to reset
        per-step state, log analytics, or refresh external data.

        It reports the step the user asked for. When the step's render
        does not land (its edit never reaches Discord, or the builder
        raises) the wizard goes back to the step it showed, and this runs
        again with that step, as for a Back to it: data prepared here is
        then the shown step's again. :meth:`on_step_exited` does not run
        for the step nobody saw.

        When it raises, the wizard stays on the step it showed, and the error
        is raised as a button callback's is, so a click gets
        :meth:`on_error`'s reply. An answer to refuse with words of its own
        belongs in a ``validator`` on the step definition (which runs before
        the exit, and whose ``(False, error)`` return routes through
        ``on_validation_failed``).
        """

    async def on_step_exited(self, step_index: int) -> None:
        """Called before the wizard leaves ``step_index``.

        Fires on Next, Back, and :meth:`show_step` while
        ``self._current_step`` still points at the step being left.
        Default is a no-op. Override to commit per-step values, confirm
        discards, or log analytics. See :meth:`on_step_entered` for a step
        change whose render does not land.

        When it raises, such as a save that failed, the wizard stays on the
        step, and the error is raised as a button callback's is.
        """

    async def on_validation_failed(
        self,
        step_index: int,
        error: Optional[str],
        interaction: Optional[Interaction] = None,
    ) -> None:
        """Called when a step validator refuses the step.

        ``error`` is the message the validator gave with ``(False, error)``,
        or ``None`` when it returned a bare ``False``. Default sends ``error``,
        or ``validation_failed_message`` when there is none, as an ephemeral
        response on the interaction that triggered Next; with neither, the
        click is acknowledged and nothing is sent. Override to render errors
        inline in the step content, log, or transform the message.
        ``interaction`` may be ``None`` if the validation was triggered
        outside the usual Next click flow.

        The step stays active whatever this does. What an override raises
        reaches ``on_error()``, so the person is told something.
        """
        text = error or self.validation_failed_message
        if interaction is None or not text:
            return
        try:
            await self.respond(interaction, text, ephemeral=True)
        except DISCORD_CALL_ERRORS as e:
            logger.debug(f"Could not send validation error in {self.__class__.__name__}: {e}")

    # // ----( Conditional step helpers )---- // #

    @contextlib.contextmanager
    def _one_reading(self):
        """Read each step condition once for the build inside.

        A nav build asks about the same steps for the count, the Back button,
        and the Next or Finish button; inside this, a repeat question takes the
        first answer, so they agree and each condition runs once. A build
        already inside one joins it. Only synchronous builds enter it: the
        next render reads the conditions again.
        """
        if "_conditions_read" in self.__dict__:
            yield
            return
        self.__dict__["_conditions_read"] = {}
        try:
            yield
        finally:
            self.__dict__.pop("_conditions_read", None)

    def _is_step_visible(self, step: Dict[str, Any]) -> bool:
        """Whether ``step`` takes part in navigation, read once per :meth:`_one_reading`."""
        read = self.__dict__.get("_conditions_read")
        if read is None:
            return self._read_step_condition(step)
        if id(step) not in read:
            read[id(step)] = self._read_step_condition(step)
        return read[id(step)]

    def _read_step_condition(self, step: Dict[str, Any]) -> bool:
        """Return whether ``step`` should participate in navigation.

        A step is visible when it has no ``condition`` key, or its
        ``condition(view)`` callable returns truthy at call time. The
        live view instance is passed as the sole argument so predicates
        can read ``self._scores``, ``self.values``, ``self.shared_data``
        or any other derived state without closing over construction-time
        variables. An exception inside the predicate is logged and the
        step is treated as visible (conservative fallback -- the user is
        more likely to want the step shown than silently skipped).

        The predicate must answer synchronously. An ``async def``
        predicate, or one whose ``__call__`` is async, is refused when the
        step is declared. A plain callable that returns an awaitable or an
        async generator is logged as a warning here and the step is shown,
        since either result is truthy and would otherwise show the step
        with nothing reported.
        """
        condition = step.get("condition")
        if condition is None:
            return True
        try:
            answer = condition(self)
            # An async generator is not awaitable, so it needs its own check,
            # and it cannot be closed here (aclose is a coroutine).
            if inspect.isasyncgen(answer):
                logger.warning(
                    f"Step condition in {type(self).__name__} is an async "
                    f"generator, not a predicate; treating step as visible. "
                    f"Remove the yield, or move the async work to on_load()."
                )
                return True
            if inspect.isawaitable(answer):
                answer.close()
                logger.warning(
                    f"Step condition in {type(self).__name__} is async and cannot "
                    f"be awaited here; treating step as visible. Load async data "
                    f"in on_load() and have the predicate read the result."
                )
                return True
            return bool(answer)
        except Exception as exc:
            log = logger.debug if self._conditions_early else logger.error
            log(
                f"Step condition in {type(self).__name__} raised; "
                f"treating step as visible: {exc}",
                exc_info=exc,
            )
            return True

    def _visible_step_indices(self) -> List[int]:
        return [i for i, step in enumerate(self._steps) if self._is_step_visible(step)]

    def _path_indices(self) -> List[int]:
        """The steps the person moves through: the visible ones and the one on screen.

        A step hidden by a control on it stays on screen until the next move,
        so it is counted until then.
        """
        path = self._visible_step_indices()
        if self._current_step not in path:
            path = sorted([*path, self._current_step])
        return path

    def _build_first_nav(self) -> None:
        """Build the nav row in ``__init__``.

        A step condition may read state a subclass sets after
        ``super().__init__()``, so a condition that raises here is logged at
        DEBUG. The first render runs every condition again and reports a raise
        that persists.
        """
        self._conditions_early = True
        try:
            self._build_nav_buttons()
        finally:
            self._conditions_early = False

    def _settle_first_step(self) -> None:
        """Start on the first visible step, decided at the first render.

        Conditions read the view as it is when it is drawn, which is after
        ``__init__``. A step the wizard has already moved to is kept, and so is
        one a ``pop()`` restored while it is visible. With no step visible the
        first step shows.
        """
        if self._step_settled:
            return
        self._step_settled = True
        if not self._is_step_visible(self._steps[self._current_step]):
            first = self._next_visible_index(self._current_step)
            if first is not None:
                self._current_step = first

    def _next_visible_index(self, from_index: int) -> Optional[int]:
        for i in range(from_index + 1, len(self._steps)):
            if self._is_step_visible(self._steps[i]):
                return i
        return None

    def _prev_visible_index(self, from_index: int) -> Optional[int]:
        for i in range(from_index - 1, -1, -1):
            if self._is_step_visible(self._steps[i]):
                return i
        return None

    # // ----( Label resolvers )---- // #

    def _resolve_step_label(self) -> str:
        path = self._path_indices()
        total = len(path)
        current_position = path.index(self._current_step) + 1
        if self.step_indicator_label is not None:
            return self.step_indicator_label(current_position, total)
        return f"Step {current_position}/{total}"

    @staticmethod
    def _word_label(label: Optional[str], emoji, word: str) -> Optional[str]:
        """A nav button's label: its own, else ``word``; ``""`` beside an emoji shows the emoji alone."""
        if label == "" and emoji:
            return None
        return label or word

    def _resolve_back_label(self) -> Optional[str]:
        return self._word_label(self.back_button_label, self.back_button_emoji, "Back")

    def _resolve_next_label(self, is_last: bool) -> Optional[str]:
        if is_last:
            return self._word_label(self.finish_button_label, self.finish_button_emoji, "Finish")
        return self._word_label(self.next_button_label, self.next_button_emoji, "Next")

    def _page_held(self) -> int:
        return self._current_step

    def _sync_shown(self) -> None:
        self._sync_wizard_nav()

    @_reads_conditions_once
    def _sync_wizard_nav(self) -> None:
        """Point the nav buttons at the current step.

        Derived from ``_current_step`` rather than a construction-time
        constant, so any path that lands on a step other than the first (a
        step advance, or a step carried back across a ``pop``) gets buttons
        that agree with the content beside them.
        """
        self._back_btn.disabled = self._prev_visible_index(self._current_step) is None
        self._back_btn.custom_id = self._nav_id("back")
        self._back_btn.label = self._resolve_back_label()
        self._back_btn.emoji = self.back_button_emoji
        self._back_btn.style = self.back_button_style
        self._next_btn.custom_id = self._nav_id(self._forward_kind())
        self._step_indicator.label = self._resolve_step_label()

        is_last = self._next_visible_index(self._current_step) is None
        self._next_btn.label = self._resolve_next_label(is_last)
        self._next_btn.style = self.finish_button_style if is_last else self.next_button_style
        self._next_btn.emoji = self.finish_button_emoji if is_last else self.next_button_emoji

    # // ----( Navigation state )---- // #

    def get_nav_state(self) -> dict:
        """Carry the current step and ``answers`` across a ``pop``.

        Both are assigned in ``__init__`` and neither is a constructor
        kwarg, so a reconstruction would send the user back to step one
        with nothing collected: open a help screen from step four, click
        Back, and start over.

        Anything else the wizard collects on the instance does not travel.
        Keep it in ``answers``, or override these hooks and call
        ``super()``.
        """
        hidden = not self._is_step_visible(self._steps[self._current_step])
        return {
            "current_step": self._current_step,
            "answers": dict(self.answers),
            "step_hidden": hidden,
        }

    def restore_nav_state(self, state: dict) -> None:
        """Restore ``answers``, then the current step, snapping to a visible one.

        The answers come first because a step's ``condition`` may read them,
        and the step check below would otherwise find a step hidden that the
        user left visible.

        Step conditions are evaluated against live view state, so a step
        that was visible at push time can be hidden by the time the user
        comes back. Landing on a hidden step would strand them somewhere
        the Back and Next buttons do not agree exists, so the restore snaps
        to the nearest visible step instead. A step already hidden when the
        wizard was left, which ``show_step()`` had shown, comes back as it was.

        The nav buttons re-sync here rather than only in the render path:
        they were built during ``__init__`` against step one, and restoring
        the index without them leaves the fourth step's content under a Back
        button still disabled as though the user had never left the first.
        """
        answers = state.get("answers")
        if answers:
            self.answers.update(answers)
        index = state.get("current_step")
        if index is None:
            return
        index = max(0, min(int(index), len(self._steps) - 1))
        if state.get("step_hidden") or self._is_step_visible(self._steps[index]):
            self._current_step = index
            self._step_settled = True
        else:
            visible = self._visible_step_indices()
            if not visible:
                return
            self._current_step = min(visible, key=lambda i: abs(i - index))
        self._sync_wizard_nav()

    # // ----( Navigation callbacks )---- // #

    def _nav_id(self, name: str) -> str:
        """The custom_id of a nav button drawn for the current step."""
        return f"wizard_{name}:{self._current_step}"

    def _forward_kind(self) -> str:
        """What the forward button does on the current step: next, or finish."""
        return "finish" if self._next_visible_index(self._current_step) is None else "next"

    def _drawn_for_this_step(self, interaction: Interaction, name: str) -> bool:
        """Whether a nav click came from the step on screen now.

        A client sends the id it rendered, so a second click queued behind
        the first names the step the first click left; acting on it would
        skip a step the user never saw, and its validator with it. Compared
        with the id the current step draws rather than the button's, which
        a step render still building has not updated yet.
        """
        clicked = (interaction.data or {}).get("custom_id")
        return not isinstance(clicked, str) or clicked == self._nav_id(name)

    async def _back_clicked(self, interaction: Interaction):
        if not self._drawn_for_this_step(interaction, "back"):
            self._log_dropped_click(None, "drawn for another step", interaction)
        elif self._prev_visible_index(self._current_step) is None:
            # An earlier step's condition turned false after the render that
            # drew Back enabled.
            await self._redraw_changed_nav(interaction, "no earlier step to go back to")
        else:
            await self._go_back(interaction)

    async def _next_clicked(self, interaction: Interaction):
        kind = self._forward_kind()
        drawn = "next" if kind == "finish" else "finish"
        if self._drawn_for_this_step(interaction, kind):
            await self._go_next(interaction)
        elif self._drawn_for_this_step(interaction, drawn):
            # A later step's condition changed after the render: the button
            # the user saw would now do the other thing (a Next would finish).
            await self._redraw_changed_nav(interaction, f"drawn as {drawn}, now {kind}")
        else:
            self._log_dropped_click(None, "drawn for another step", interaction)

    async def _redraw_changed_nav(self, interaction: Interaction, reason: str) -> None:
        """Drop a nav click whose button changed meaning, and draw the step again.

        The click applies nothing; the render shows the buttons as the step
        draws them now.
        """
        self._log_dropped_click(None, reason, interaction)
        await self._refresh_wizard()

    async def _go_back(self, interaction: Interaction):
        prev = self._prev_visible_index(self._current_step)
        if prev is not None:
            await self._move_to_step(prev)

    async def _move_to_step(self, target: int, *, notify: bool = True) -> Optional[RenderOutcome]:
        """Leave the current step for ``target`` and draw it.

        The body Back, Next, and :meth:`show_step` share, so an override of
        ``show_step`` does not intercept the buttons. ``on_step_exited`` sees
        the step being left and ``on_step_entered`` the new one, both before
        the draw; a move to the step on screen calls neither. A move put back
        enters the step left again; nobody saw ``target``, so it is not exited.
        """
        if notify and target != self._current_step:
            # Nothing has moved yet, so one that raises leaves the step as it is.
            await await_maybe(self.on_step_exited(self._current_step))
        return await self._move_cursor(
            "_current_step",
            target,
            self.on_step_entered,
            self._refresh_wizard,
            notify=notify,
        )

    async def _go_next(self, interaction: Interaction):
        held = self._next_visible_index(self._current_step) is None
        if held:
            if not self._arrived_after(math.inf if self._finishing else self._finish_mark):
                # Sent while a Finish runs, or before the last one settled: the
                # second Finish of one double-click, which would run
                # on_finish() again.
                self._log_dropped_click(
                    (interaction.data or {}).get("custom_id"), "a second Finish"
                )
                return
            # Counted before the validator's first await, so a Finish arriving
            # while it runs is refused too.
            self._finishing += 1
        refused = False
        try:
            # None is no validator, as the step check and the other step keys read it.
            validator = self._steps[self._current_step].get("validator")
            if validator is not None:
                valid, error = _normalize_validation(
                    await await_maybe(validator()),
                    type(self).__name__,
                    self._current_step,
                )
                if not valid:
                    refused = True
                    await await_maybe(
                        self.on_validation_failed(self._current_step, error, interaction)
                    )
                    return

            next_visible = self._next_visible_index(self._current_step)
            if next_visible is None:
                if not held:
                    held = True
                    self._finishing += 1
                await await_maybe(self.on_finish(interaction))
                return

            await self._move_to_step(next_visible)
        finally:
            if _destroyed():
                raise
            if held:
                self._finishing -= 1
                self._finish_mark = (
                    self._mark_after_refusal(self._finish_mark)
                    if refused
                    else self._clicks_received
                )

    @classmethod
    def _steps_for(cls, steps, schema) -> List[Dict[str, Any]]:
        """``steps=`` / ``schema=`` as the step list, refusing a wizard with none.

        A wizard with no steps sent its nav row alone, a lone Finish button
        over an empty page, and a ``steps`` list declared in the class body is
        not read at all, so the message names the fix for each.
        """
        resolved = _normalize_steps(steps, schema, cls.__name__)
        if resolved:
            return resolved
        for name in ("steps", "schema"):
            _refuse_unread(cls, name, "wizard", "steps")
        if steps is None and schema is None:
            raise TypeError(
                f"{cls.__name__} needs steps=[...] or schema=...; it was given neither."
            )
        raise ValueError(f"{cls.__name__} was given no steps; a wizard needs at least one.")

    def _keep_answers(self) -> None:
        """Start ``answers`` empty, or keep the dict the subclass already set.

        A subclass builds its steps before ``super().__init__()`` and often
        seeds its answers there too, which a fresh dict would wipe.
        """
        held = self.__dict__.get("answers")
        self.answers: Dict[str, Any] = held if isinstance(held, dict) else {}

    # // ----( Properties )---- // #

    @property
    def current_step(self) -> int:
        return self._current_step

    @property
    def step_count(self) -> int:
        return len(self._steps)

    async def show_step(
        self, step: Union[int, str], *, notify: bool = True
    ) -> Optional[RenderOutcome]:
        """Jump to a step and draw it.

        ``step`` is a zero-based index, as :attr:`current_step` counts them,
        or the name of a step when exactly one step has that name. The public
        counterpart to the Back and Next buttons, for a jump they cannot make:
        an Edit button on a review step, or a wizard opened part way through.
        Called before ``send()``, the wizard opens on that step.

        The step named is the step shown. No validator runs, on the step being
        left or on any step jumped over, so a check that must hold before
        Finish belongs in ``on_finish()`` or before this call. A step whose
        ``condition`` hides it is shown too; Back and Next move on from it to
        the nearest step that is not hidden.

        Calls ``on_step_exited`` for the step being left and then
        ``on_step_entered`` for the new one, before the draw, as a click does.
        ``notify=False`` skips both, for a jump the view makes on its own.
        Naming the step already on screen draws it again and calls neither.
        When a hook raises, or the draw does not land, the wizard stays on the
        step it showed, and the hook's error is raised.

        Returns the render's :class:`RenderOutcome`, as :meth:`redraw` does.
        On a closed view nothing moves and no hook is called.

        Raises ``TypeError`` for a ``step`` that is neither an int nor a str
        (a ``bool`` included), ``ValueError`` for an index outside the steps,
        a name no step has, or a name more than one step has, and
        ``RuntimeError`` when called from a step's builder, which is drawing
        the step on screen; all before anything moves.
        """
        index = self._step_index(step)
        if self.__dict__.get("_step_builder_task") is _running_task():
            raise RuntimeError(
                f"{type(self).__name__}.show_step() was called from a step's builder, which "
                f"is drawing the step on screen; the jump would be drawn inside that draw.\n"
                f"  Fix: call it from a button callback or from on_step_entered()."
            )
        if self._torn_down():
            return self._closed_outcome()
        # The first render keeps a step the caller named, hidden or not.
        self._step_settled = True
        return await self._move_to_step(index, notify=notify)

    def _step_index(self, step) -> int:
        """The index ``step`` names: an index into the steps, or a step's name."""
        owner = f"{type(self).__name__}.show_step"
        if isinstance(step, bool) or not isinstance(step, (int, str)):
            raise TypeError(
                f"{owner}: step must be an int index or a step name, "
                f"got {type(step).__name__}: {step!r}"
            )
        if isinstance(step, int):
            if not 0 <= step < len(self._steps):
                raise ValueError(
                    f"{owner}: step {step} is out of range; this wizard has steps 0 to "
                    f"{len(self._steps) - 1}."
                )
            return step
        found = [i for i, entry in enumerate(self._steps) if entry.get("name") == step]
        if not found:
            names = [entry.get("name") for entry in self._steps]
            raise ValueError(f"{owner}: no step is named {step!r}. Steps: {names}")
        if len(found) > 1:
            raise ValueError(
                f"{owner}: {len(found)} steps are named {step!r} (indexes {found}).\n"
                f"  Fix: pass the step's index."
            )
        return found[0]

    async def _run_step_builder(self, builder):
        """Run a step's builder, noting the task so ``show_step()`` can refuse a call from inside it."""
        held = self.__dict__.get("_step_builder_task")
        self.__dict__["_step_builder_task"] = _running_task()
        try:
            return await await_maybe(builder())
        finally:
            if _destroyed():
                raise
            self.__dict__["_step_builder_task"] = held

    async def redraw(self) -> Optional[RenderOutcome]:
        """Build the current step again and show it.

        The current step's builder runs again: V1 rebuilds the embed, V2 the
        tree. The step stays the same, so ``on_step_entered`` is not called.
        :meth:`reload` runs ``on_load()`` first, for a change to the data
        source.
        """
        return await self._draw_heard(lambda: self._refresh_wizard(lineage=True))

    refresh_content = renamed_from("redraw", since="4.2.0")

    async def _refresh_wizard(self, *, lineage: bool = False):
        """Render the current step under the view's reload turn.

        A step builder is awaited while the view's content is being rebuilt,
        so a reload running at the same time would interleave its own
        rebuild and ship duplicated components. ``lineage`` joins a turn held
        by the task that started this one, for a redraw a load awaits.
        """
        async with self._within_reload_turn("a wizard render", lineage=lineage):
            declined = self._declined_render()
            if declined is not None:
                return declined
            return await self._render_wizard()


# // ========================================( V1: WizardView )======================================== // #


class WizardView(_BaseWizardMixin, StatefulView):
    """Multi-step form with back/next navigation and per-step validation.

    Each step is defined by a builder function that returns its embed, a
    list of embeds, or ``None`` (no embed).
    Steps may carry an optional ``validator`` returning ``(valid, error)``, a
    bool, or a ``ValidationResult``, that gates progression to the next step.

    ``answers`` is a dict for what the steps collect. It starts empty, or
    keeps a dict the subclass set before ``super().__init__()``, and it
    travels with the current step across ``pop()``, where other instance
    attributes start over. The ephemeral Continue resumes the same wizard,
    so everything stays.

    Navigation buttons use the ``{back,next,finish}_button_{label,emoji,style}``
    class-attribute triples, mirroring the grammar of ``continue_button_*``
    and ``text_edit_button_*`` elsewhere in the library.

    Override ``on_finish(interaction)`` to handle the final step. The
    default calls ``self.exit()``.

    Usage:
        class SetupWizard(WizardView):
            back_button_label = "Previous"
            finish_button_label = "Create Character"
            finish_button_emoji = "\U0001f3b2"

            def __init__(self, *args, **kwargs):
                steps = [
                    {"name": "Welcome", "builder": self.build_welcome},
                    {"name": "Config", "builder": self.build_config,
                     "validator": self.validate_config},
                    {"name": "Confirm", "builder": self.build_confirm},
                ]
                super().__init__(*args, steps=steps, **kwargs)

            async def on_finish(self, interaction):
                await self.respond(interaction, "Setup complete!")
                await self.exit()
    """

    def __init__(
        self,
        *args,
        steps: Optional[Iterable[Any]] = None,
        schema: Optional[WizardSchema] = None,
        **kwargs,
    ):
        resolved = self._steps_for(steps, schema)
        super().__init__(*args, **kwargs)

        self._steps: List[Dict[str, Any]] = resolved
        self._keep_for_rebuild("steps", steps, list(self._steps))
        self._current_step: int = 0
        self._keep_answers()

        self._build_first_nav()
        self._run_extras_hook("the step buttons")
        if self.auto_exit_button:
            self._add_auto_exit_button("wizard_exit", row=4)

    def build_extra_items(self):
        """Hook for subclasses to add components alongside the nav buttons.

        Called once during init. The nav buttons are mutated in place on step
        changes, so items added here stay without being rebuilt. The default
        implementation does nothing.
        """
        pass

    @_reads_conditions_once
    def _build_nav_buttons(self):
        """Create back, step-indicator, and next buttons once at init.

        ``_refresh_wizard`` mutates these in place rather than rebuilding,
        so subclass additions (extra buttons added after ``super().__init__``)
        survive navigation.
        """
        self._back_btn = StatefulButton(
            label=self._resolve_back_label(),
            emoji=self.back_button_emoji,
            style=self.back_button_style,
            custom_id=self._nav_id("back"),
            row=4,
            disabled=self._prev_visible_index(self._current_step) is None,
            callback=self._back_clicked,
        )
        self._back_btn._cascadeui_leaves_page = True
        self.add_item(self._back_btn)

        self._step_indicator = discord.ui.Button(
            label=self._resolve_step_label(),
            style=discord.ButtonStyle.gray,
            custom_id="wizard_indicator",
            row=4,
            disabled=True,
        )
        self.add_item(self._step_indicator)

        is_last = self._next_visible_index(self._current_step) is None
        self._next_btn = StatefulButton(
            label=self._resolve_next_label(is_last),
            emoji=self.finish_button_emoji if is_last else self.next_button_emoji,
            style=self.finish_button_style if is_last else self.next_button_style,
            custom_id=self._nav_id(self._forward_kind()),
            row=4,
            callback=self._next_clicked,
        )
        self.add_item(self._next_btn)

    async def _reload_render(self) -> Optional[RenderOutcome]:
        return await self._render_wizard()

    async def _render_wizard(self) -> Optional[RenderOutcome]:
        """Update navigation state and rebuild current step content.

        Mutates the existing button instances in place; ``_build_nav_buttons``-registered
        items stay stable across step changes.

        The edit is unconditional. ``_nav_edit_kwargs`` relabels the nav row,
        which has to ship even for a step with no builder, or the cursor
        advances while the display keeps the previous step. ``refresh``
        short-circuits on its render hash, so a genuinely unchanged tree costs
        nothing.
        """
        with self._render_scope() as began:
            kwargs = await self._nav_edit_kwargs()
        declined = await self._declined_late(began, kwargs)
        if declined is not None:
            return declined
        outcome = await self.refresh(**kwargs)
        return outcome

    async def _preload_send_content(self, send_kwargs: dict) -> None:
        """Send the current step with the embeds ``send()`` was given.

        A step with no builder shows those embeds again (see ``_nav_edit_kwargs``).
        """
        await _preload_nav_embed(self, send_kwargs)

    def _check_setting(self, name: str, value) -> None:
        super()._check_setting(name, value)
        if name == "auto_exit_button":
            self._check_auto_exit_room(value, "wizard_exit")

    def _match_controls(self) -> None:
        """Point the nav at the current step and match the auto Exit, at a render.

        Both read their attributes here, so an instance override takes effect
        at the next render.
        """
        self._sync_wizard_nav()
        self._drawn_at = self._current_step
        self._match_auto_exit("wizard_exit", row=4)

    nav_rebuild = staticmethod(lambda v: v._nav_edit_kwargs())

    async def _nav_edit_kwargs(self) -> dict:
        """The embed a navigation edit needs to show the current step.

        ``pop()`` passes no rebuild of its own, so without this the edit
        would restore the nav row and leave whatever the child view put on
        the message. V1 step content lives in the embed, so the embed is the
        render. A step with no builder names the embeds ``send()`` was given,
        else none: an edit keeps the embed it does not name, so naming nothing
        would leave the previous step's embed above this step's buttons.
        """
        with self._one_reading():
            self._settle_first_step()
            self._match_controls()
        builder = self._steps[self._current_step].get("builder")
        if not builder:
            return {"embeds": list(self._sent_fields.get("embeds", []))}
        return _as_embed_body(
            await self._run_step_builder(builder),
            f"{type(self).__name__} steps[{self._current_step}]",
            "builder",
        )


# // ========================================( V2: WizardLayoutView )======================================== // #


class WizardLayoutView(_BaseWizardMixin, StatefulLayoutView):
    """Multi-step form with back/next navigation for V2 layouts.

    The V2 equivalent of ``WizardView``. Each step is defined by a builder
    returning one V2 component, a list, tuple, or generator of them, text
    (shown as a ``card()``, or as a ``TextDisplay`` inside a list), or ``None``. Steps may carry an optional
    ``validator`` returning ``(valid, error)``, a bool, or a ``ValidationResult``.

    Customization triples, ``answers``, and the ``on_finish`` hook mirror
    ``WizardView``.

    A step is drawn as one card: the progress header on top, a divider, then
    the step's content, when the header is one card and the step returns
    one plain card or no card at all. Above a step card only a ``card()``
    in the theme's accent joins, since the joined card takes the step
    card's look: a header the caller built with ``discord.ui.Container``,
    or gave a colour, spoiler, or ``id``, stays its own card, as does any
    header above a step card marked as a spoiler, which would hide it. A
    step that returns a card beside other items, or
    a ``Container`` subclass, keeps its own layout under the header's card,
    and so does a step that fits Discord's 40 components only apart.

    V2-only attributes:
        nav_inside_container: When ``True``, the Back, step, and Next buttons
            go inside that card, below the content. Items from
            ``build_extra_items`` stay below the card. A step whose content
            cannot join the card, or is a spoiler card that would hide them,
            keeps the buttons in a row of their own.
        nav_divider: When ``True`` (and ``nav_inside_container`` is on), a
            divider sits between the content and the buttons.

    Usage:
        class SetupWizard(WizardLayoutView):
            back_button_label = "Previous"
            finish_button_label = "Create Character"

            def __init__(self, *args, **kwargs):
                steps = [
                    {"name": "Welcome", "builder": self.build_welcome},
                    {"name": "Config", "builder": self.build_config,
                     "validator": self.validate_config},
                    {"name": "Confirm", "builder": self.build_confirm},
                ]
                super().__init__(*args, steps=steps, **kwargs)

            async def on_finish(self, interaction):
                await self.respond(interaction, "Done!")
                await self.exit()
    """

    _SYNC_HOOKS: ClassVar[tuple] = ("build_progress_header",)

    nav_inside_container: ClassVar[bool] = False
    nav_divider: ClassVar[bool] = False

    def __init__(
        self,
        *args,
        steps: Optional[Iterable[Any]] = None,
        schema: Optional[WizardSchema] = None,
        **kwargs,
    ):
        resolved = self._steps_for(steps, schema)
        super().__init__(*args, **kwargs)

        self._steps: List[Dict[str, Any]] = resolved
        self._keep_for_rebuild("steps", steps, list(self._steps))
        self._current_step: int = 0
        self._keep_answers()
        self._extra_items: List = []

        self._build_first_nav()

        # Snapshot extras: anything added by the subclass in
        # build_extra_items() is preserved through step changes.
        self._snapshot_extras("the step buttons", exit_id="wizard_exit")

    def build_extra_items(self):
        """Hook for subclasses to add components alongside the nav row.

        Called ONCE during init. Items added here are snapshotted by the
        framework and preserved through every step change; the nav row
        is mutated in place. Override to add components that should
        persist across steps regardless of step content. A click on a
        ``Collapsible`` or ``PaginatedRegion`` drawn here runs this hook
        again, so the click shows.
        """
        pass

    _build_extra_items = renamed_from("build_extra_items", since="4.0.0")

    @_reads_conditions_once
    def _build_nav_buttons(self):
        """Create back/indicator/next once in a single ActionRow.

        ``_refresh_wizard`` mutates these in place rather than rebuilding.
        Mirrors the V1 approach and preserves any extra items added via
        ``add_item`` after ``super().__init__``.
        """
        self._back_btn = StatefulButton(
            label=self._resolve_back_label(),
            emoji=self.back_button_emoji,
            style=self.back_button_style,
            custom_id=self._nav_id("back"),
            disabled=self._prev_visible_index(self._current_step) is None,
            callback=self._back_clicked,
        )
        self._back_btn._cascadeui_leaves_page = True

        self._step_indicator = Button(
            label=self._resolve_step_label(),
            style=discord.ButtonStyle.secondary,
            custom_id="wizard_indicator",
            disabled=True,
        )

        is_last = self._next_visible_index(self._current_step) is None
        self._next_btn = StatefulButton(
            label=self._resolve_next_label(is_last),
            emoji=self.finish_button_emoji if is_last else self.next_button_emoji,
            style=self.finish_button_style if is_last else self.next_button_style,
            custom_id=self._nav_id(self._forward_kind()),
            callback=self._next_clicked,
        )

        self._nav_row = ActionRow(self._back_btn, self._step_indicator, self._next_btn)
        self.add_item(self._nav_row)

    def build_progress_header(self, visible_indices: List[int]):
        """Build the progress card at the top of each step.

        ``visible_indices`` are the steps the person moves through: the
        visible ones, and the step on screen when its own condition has just
        hidden it, so ``visible_indices.index(self.current_step)`` always
        finds it. Returns a ``card()`` with the current step's ``name`` as a
        heading above a ``progress_bar`` sized to that count, or the bar
        alone when the step's name is not text (a step dict may leave it
        out). The card inherits the view's theme accent through the active
        theme context, and the step's content joins it below a divider (see
        the class docstring). Override to return ``None`` (suppress the
        header at runtime) or to substitute a richer card (stats, subtitle):
        a ``card()`` joins as this one does, a ``discord.ui.Container``
        keeps its own place above a step card, and text is shown as a
        ``TextDisplay`` above the step.
        """
        try:
            current_position = visible_indices.index(self._current_step) + 1
        except ValueError:
            current_position = 1
        total = len(visible_indices)
        bar = progress_bar(current_position, total, width=20, show_percent=True)
        name = self._steps[self._current_step].get("name")
        if isinstance(name, str) and name.strip():
            return card(f"### {name}", bar)
        return card(bar)

    _build_progress_header = renamed_from("build_progress_header", since="4.0.0")

    async def _rebuild_step_content(self) -> None:
        """Clear and re-add children in canonical order.

        Order: progress header (when enabled) and step content, as one card
        when they join, then the nav row (inside that card under
        ``nav_inside_container``), then extras. The nav row and
        ``build_extra_items``-registered items keep their identity across
        step changes; only the step content is rebuilt from the current
        step's builder.

        The entire rebuild runs inside the view's theme context so
        ``card()`` calls in both ``build_progress_header`` and the
        user's step builder inherit the view's accent colour. The builder
        runs before the tree is touched, so a close meanwhile freezes the
        tree the last render left, not a half-built step.
        """
        self._apply_step_tree(*await self._build_step_content())

    async def _build_step_content(self) -> Tuple[int, list]:
        """Run the current step's builder, leaving the tree as it is.

        Returns the step it built with the content, since a click can move
        the cursor while the builder awaits.
        """
        from ...theming.context import theme_context

        self._settle_first_step()
        step = self._current_step
        builder = self._steps[step].get("builder")
        if not builder:
            return step, []
        with theme_context(self.get_theme(), view=self, part=("step", step)):
            content = await self._run_step_builder(builder)
            items = _builder_items(content, f"{type(self).__name__} steps[{step}]")
        return step, items

    @_reads_conditions_once
    def _apply_step_tree(self, step: int, content: list) -> None:
        """Lay the tree out for ``step``: the step's card, nav row, extras.

        The cursor reads as ``step`` while it runs, so the nav buttons, the
        progress header, and every hook they call name the step built, not
        one a click moved to since.
        """
        from ...theming.context import theme_context

        moved, self._current_step = self._current_step, step
        self._drawn_at = step
        try:
            self._sync_wizard_nav()
            self._match_auto_exit("wizard_exit", extras=self._extra_items)
            with theme_context(self.get_theme(), view=self), self._tree_kept_on_raise():
                self.clear_items()

                head: list = []
                path = self._path_indices()
                if self.show_progress_bar and len(path) > 1:
                    head = list(
                        _as_frame_items(
                            self.build_progress_header(path),
                            type(self).__name__,
                            "build_progress_header",
                        )
                    )

                for item in self._step_layout(head, content):
                    self.add_item(item)

                name = self._steps[self._current_step].get("name")
                step = f"step {name!r}" if isinstance(name, str) else "the step"
                self._add_extra_items(
                    f"{step} and its buttons", "have the step's builder return less"
                )

                # Restore the navigation back button if push() added one.
                self._restore_navigation_artifacts()
        finally:
            self._current_step = moved

    def _step_layout(self, head: list, content: list) -> list:
        """The step's top-level items: the header and content as one card when they join.

        Under ``nav_inside_container`` the nav row joins the card too; a
        header that keeps its own card (see :func:`_join_plan`) leaves the
        step and nav row to join without it, and a step with no content
        leaves the row on its own. Items that cannot join keep their own
        places: header, content, nav row. So do joined parts that would pass
        Discord's 40 components where the separate ones fit.
        """
        nav = self._nav_row
        inside = self.nav_inside_container and nav is not None
        tail = ((divider(),) if self.nav_divider else ()) + (nav,) if inside else ()
        apart = [*head, *content, *([nav] if nav is not None else [])]
        plan, before, after = None, [], []
        if len(head) == 1 and isinstance(head[0], Container):
            plan = _join_plan(head[0], content, tail)
            after = [] if inside or nav is None else [nav]
        # A step with nothing to show leaves the buttons on their row: a card of
        # them alone would only frame the row.
        if plan is None and inside and content:
            plan = _join_plan(None, content, tail)
            before, after = list(head), []
        if plan is None:
            if (head or inside) and not getattr(self, "_step_join_declined", False):
                self._step_join_declined = True
                logger.debug(
                    f"{type(self).__name__} draws a step in separate parts: the header is not "
                    f"one card, a header the caller built would be taken apart, a spoiler card "
                    f"would hide what joins it, or the step holds a Container subclass or a card "
                    f"beside other items."
                )
            return apart
        # Counted before the card is built, since building it adopts the parts.
        joined = 1 + _components_in([*plan[1], *before, *after])
        separate = _components_in(apart)
        if _fits_first((joined, separate), _room_beside(self, self._extra_items)) == 1:
            return apart
        return [*before, _built_join(plan), *after]

    async def _render_wizard(self) -> Optional[RenderOutcome]:
        """Update step content and mutate nav buttons in place."""
        with self._render_scope() as began:
            step, content = await self._build_step_content()
        declined = await self._declined_late(began)
        if declined is not None:
            return declined
        self._apply_step_tree(step, content)
        outcome = await self.refresh()
        return outcome

    @_library_load
    async def on_load(self) -> None:
        """Build the current step's content before the view is displayed.

        Step builders are async and cannot run in ``__init__``, so the tree
        holds only the nav row until this runs. This hook, not ``send()``,
        is the build seam: ``pop()`` never calls ``send()``, while the
        library runs ``on_load`` before every render it drives (the send
        pipeline, each push/pop edit, ``reload``). A wizard returned to from
        a drill-down therefore renders its step, not a bare nav row.

        The nav sync rides along because the step it points at is the step
        being built -- restoring one without the other would show step
        three's content under step one's buttons.
        """
        await self._rebuild_step_content()
