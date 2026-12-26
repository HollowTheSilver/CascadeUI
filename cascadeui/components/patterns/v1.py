# // ========================================( Modules )======================================== // #


from typing import Callable, List, Optional

import discord
from discord import ButtonStyle, Interaction

from ...utils.deprecation import renamed_attribute, take_renamed_keyword
from ...utils.guards import _UNSET, _items_of, _require_custom_id
from ...utils.hooks import await_maybe
from ...utils.responses import trailing_ack
from ..base import StatefulButton, _answer_buttons, _change_own_face, require_value_callback
from ..v1_composition import CompositeComponent, register_component
from .v2 import _check_composed_ids, _progress_shown, _stamp_custom_id

# // ========================================( Classes )======================================== // #


class ConfirmationButtons(CompositeComponent):
    """A yes/no button pair for confirmations.

    ``on_confirm`` and ``on_cancel`` each take ``(interaction)``, sync or
    async. The buttons pass no second value. The prompt takes one answer:
    once one button's callback runs, a click on either button sent before
    that callback finishes is dropped, whoever sent it. ``custom_id`` is the
    base of the two buttons' ids, ``{custom_id}_confirm`` and
    ``{custom_id}_cancel``; a ``PersistentView`` needs it, since generated
    ids do not survive a restart.

    Raises:
        TypeError: A callback cannot be called with ``(interaction)``, or
            ``custom_id`` is not a str.
        ValueError: ``custom_id`` is too long for its suffixed ids to fit
            Discord's 100-character cap.
    """

    def __init__(
        self,
        on_confirm: Optional[Callable] = None,
        on_cancel: Optional[Callable] = None,
        confirm_label: str = "Yes",
        cancel_label: str = "No",
        confirm_style: ButtonStyle = ButtonStyle.success,
        cancel_style: ButtonStyle = ButtonStyle.danger,
        custom_id: Optional[str] = None,
    ) -> None:
        super().__init__()
        _require_custom_id(custom_id, "ConfirmationButtons")

        self.confirm_button, self.cancel_button = _answer_buttons(
            "ConfirmationButtons",
            (
                "on_confirm",
                on_confirm,
                {
                    "label": confirm_label,
                    "style": confirm_style,
                    "custom_id": _stamp_custom_id(custom_id, "confirm"),
                },
            ),
            (
                "on_cancel",
                on_cancel,
                {
                    "label": cancel_label,
                    "style": cancel_style,
                    "custom_id": _stamp_custom_id(custom_id, "cancel"),
                },
            ),
        )

        self.add_component(self.confirm_button)
        self.add_component(self.cancel_button)


register_component("confirmation_buttons", ConfirmationButtons)


def _page_step_button(controls: "PaginationControls", step: str, **button_kwargs) -> StatefulButton:
    """A page-step button that runs the method ``step`` of ``controls`` on each click.

    The controls are read off the button at click time rather than held by
    the callback: generated ids compare what a callback holds, and controls
    rebuilt on every render are a new object each time.
    """

    async def page_step(interaction: Interaction) -> None:
        await getattr(button._cascadeui_controls, step)(interaction)

    button = StatefulButton(callback=page_step, allow_double_click=True, **button_kwargs)
    button._cascadeui_controls = controls
    return button


class PaginationControls(CompositeComponent):
    """Navigation controls for paginated content.

    ``on_page_changed`` takes ``(interaction, page)`` and receives the new
    zero-based page after each move. When it raises, the controls return to
    the page they left before the exception propagates. Its old name,
    ``on_page_change``, still works and warns. ``custom_id`` is
    the base of the three buttons' ids, ``{custom_id}_prev``,
    ``{custom_id}_indicator``, and ``{custom_id}_next``; a ``PersistentView``
    needs it, since generated ids do not survive a restart. Controls a
    restart rebuilds start from ``current_page`` while the message still
    shows the page it was on; keep the page where ``__init__`` can read it
    after a restart and pass it back, or repaint the panel in
    ``on_restore()``.

    Raises:
        TypeError: ``on_page_changed`` cannot accept ``(interaction, page)``,
            ``page_count`` or ``current_page`` is not an int, or
            ``custom_id`` is not a str.
        ValueError: ``custom_id`` is too long for its suffixed ids to fit
            Discord's 100-character cap.
    """

    on_page_change = renamed_attribute("on_page_changed", since="4.3.0")

    def __init__(
        self,
        page_count: int,
        current_page: int = 0,
        on_page_changed: Optional[Callable] = None,
        custom_id: Optional[str] = None,
        *,
        on_page_change: Optional[Callable] = _UNSET,
    ) -> None:
        super().__init__()
        if on_page_change is not _UNSET:
            on_page_changed = take_renamed_keyword(
                "PaginationControls",
                "on_page_changed",
                _UNSET if on_page_changed is None else on_page_changed,
                "on_page_change",
                on_page_change,
                since="4.3.0",
            )
        # Both clamp, so any int is accepted; a float page_count would show as
        # "Page 1/2.5".
        for name, value in (("page_count", page_count), ("current_page", current_page)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(
                    f"PaginationControls: {name} must be an int, got "
                    f"{type(value).__name__}: {value!r}"
                )
        _require_custom_id(custom_id, "PaginationControls")
        self.page_count = max(1, page_count)
        self.current_page = min(max(0, current_page), self.page_count - 1)
        self.on_page_changed = on_page_changed
        require_value_callback(
            on_page_changed, "PaginationControls", "on_page_changed", "page", optional=True
        )

        # The longest suffix first: a base too long for any of the three is
        # refused naming the length that fits all of them.
        indicator_id = _stamp_custom_id(custom_id, "indicator")
        prev_id = _stamp_custom_id(custom_id, "prev")
        next_id = _stamp_custom_id(custom_id, "next")

        self.prev_button = _page_step_button(
            self,
            "_on_prev",
            label="Previous",
            style=ButtonStyle.secondary,
            disabled=self.current_page <= 0,
            custom_id=prev_id,
        )

        self.indicator = discord.ui.Button(
            label=f"Page {self.current_page + 1}/{self.page_count}",
            style=ButtonStyle.secondary,
            disabled=True,
            custom_id=indicator_id,
        )

        self.next_button = _page_step_button(
            self,
            "_on_next",
            label="Next",
            style=ButtonStyle.secondary,
            disabled=self.current_page >= self.page_count - 1,
            custom_id=next_id,
        )

        self.add_component(self.prev_button)
        self.add_component(self.indicator)
        self.add_component(self.next_button)

    async def _on_prev(self, interaction: Interaction) -> None:
        """Handle previous button click."""
        # The click still needs an ack when on_page_changed is None or it hits
        # the boundary, though no rebuild is owed. trailing_ack treats an ack
        # the auto-defer backstop made meanwhile as done.
        if self.current_page > 0:
            await self._move(interaction, self.current_page - 1)
        else:
            await trailing_ack(interaction, owner=type(self).__name__)

    async def _on_next(self, interaction: Interaction) -> None:
        """Handle next button click."""
        if self.current_page < self.page_count - 1:
            await self._move(interaction, self.current_page + 1)
        else:
            await trailing_ack(interaction, owner=type(self).__name__)

    async def _move(self, interaction: Interaction, page: int) -> None:
        """Move to ``page`` and hand the render to ``on_page_changed``.

        A raise from the callback puts the cursor and buttons back before it
        propagates: the callback draws the page, and a raise most often means
        the page never reached the screen. A cancellation is not rewound,
        since its edit may have landed.
        """
        previous = self.current_page
        self.current_page = page
        self._update_buttons()
        if self.on_page_changed:
            try:
                await await_maybe(self.on_page_changed(interaction, self.current_page))
            except Exception:
                self.current_page = previous
                self._update_buttons()
                raise
        else:
            await trailing_ack(interaction, owner=type(self).__name__)

    def _update_buttons(self) -> None:
        """Update button states based on current page."""
        self.prev_button.disabled = self.current_page == 0
        self.next_button.disabled = self.current_page == self.page_count - 1
        self.indicator.label = f"Page {self.current_page + 1}/{self.page_count}"


register_component("pagination_controls", PaginationControls)


class ToggleGroup(CompositeComponent):
    """Radio-button-like group where only one option can be active at a time.

    When a button is clicked, all others reset to secondary style and the
    selected one becomes primary. ``on_select`` takes
    ``(interaction, value)`` and receives the selected value.

    Usage:
        group = ToggleGroup(
            options=["Easy", "Medium", "Hard"],
            on_select=on_difficulty,
            default="Medium",
        )
        group.add_to_view(my_view)

    Raises:
        TypeError: ``on_select`` cannot accept ``(interaction, value)``, or
            ``options`` is a str, not iterable, or holds something other
            than a str.
        ValueError: ``options`` is empty, ``default`` is not one of them,
            or an option's id, ``{key}_{option}`` (lowercased, spaces as
            underscores), is past Discord's 100-character cap.
    """

    def __init__(
        self,
        options: List[str],
        on_select: Optional[Callable] = None,
        default: Optional[str] = None,
        row: Optional[int] = None,
        key: str = "toggle",
    ):
        super().__init__()
        options = _items_of(
            options,
            f"ToggleGroup: options must be a list of option labels, got "
            f"{type(options).__name__}: {options!r}",
        )
        for option in options:
            if not isinstance(option, str):
                raise TypeError(
                    f"ToggleGroup: each option must be a str (its label), got "
                    f"{type(option).__name__}: {option!r}"
                )
        if not options:
            raise ValueError("ToggleGroup: options must not be empty.")
        if default is not None and default not in options:
            raise ValueError(
                f"ToggleGroup: default {default!r} is not one of the options {options!r}."
            )
        self.key = key
        self.options = options
        self.on_select = on_select
        require_value_callback(on_select, "ToggleGroup", "on_select", "value", optional=True)
        _check_composed_ids(
            "ToggleGroup",
            [f"{key}_{option.lower().replace(' ', '_')}" for option in options],
            "shorten key, or the option label the id is built from",
        )
        self.selected = default or options[0]
        self._buttons: List[StatefulButton] = []

        for option in options:
            is_active = option == self.selected
            style = ButtonStyle.primary if is_active else ButtonStyle.secondary

            def make_callback(opt=option):
                async def callback(interaction: Interaction):
                    async def call(answered: bool) -> None:
                        # The click's answer carries the restyle, as for the other
                        # controls that change their own face; a plain discord.py
                        # view has no such answer, so the click is acknowledged.
                        if self.on_select:
                            await await_maybe(self.on_select(interaction, opt))
                        elif not answered:
                            await trailing_ack(interaction, owner=type(self).__name__)

                    clicked = next((btn for btn in self._buttons if btn.label == opt), None)
                    await _change_own_face(
                        clicked, interaction, lambda: self.selected, self._show_selected, opt, call
                    )

                return callback

            button = StatefulButton(
                label=option,
                style=style,
                custom_id=f"{key}_{option.lower().replace(' ', '_')}",
                row=row,
                callback=make_callback(option),
            )
            button._cascadeui_flips_itself = True
            self._buttons.append(button)
            self.add_component(button)

    def _show_selected(self, option: str) -> None:
        self.selected = option
        for button in self._buttons:
            active = button.label == option
            button.style = ButtonStyle.primary if active else ButtonStyle.secondary


register_component("toggle_group", ToggleGroup)


def _require_number(name: str, value) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(
            f"ProgressBar: {name} must be a number, got {type(value).__name__}: {value!r}"
        )
    # Every comparison with NaN is false, so the bar would draw an empty 0%.
    if value != value:
        raise ValueError(f"ProgressBar: {name} must be a number, got nan.")


class ProgressBar:
    """Visual progress indicator rendered as a text-based bar for embeds.

    Not a discord component. Generates a string representation of progress
    that can be placed in embed fields or descriptions.

    Usage:
        bar = ProgressBar(total=100, fill_char="█", empty_char="░", width=20)
        embed.add_field(name="Progress", value=bar.render(current=65))
        # Output: █████████████░░░░░░░ 65%

    Raises:
        TypeError: ``total`` is not a number, ``width`` is not an int, or
            ``fill_char`` or ``empty_char`` is not a str. ``render()``
            raises it too for a ``current`` that is not a number.
        ValueError: ``total`` is NaN, or ``width`` is not positive.
            ``render()`` raises it too for a NaN ``current``.
    """

    def __init__(
        self,
        total: int = 100,
        width: int = 20,
        fill_char: str = "\u2588",
        empty_char: str = "\u2591",
    ):
        # Checked here rather than at render, where each fails naming nothing:
        # a str total in a comparison, a float width multiplying a str, and an
        # int glyph turning the bar into a number.
        _require_number("total", total)
        if isinstance(width, bool) or not isinstance(width, int):
            raise TypeError(
                f"ProgressBar: width must be an int, got {type(width).__name__}: {width!r}"
            )
        for name, glyph in (("fill_char", fill_char), ("empty_char", empty_char)):
            if not isinstance(glyph, str):
                raise TypeError(
                    f"ProgressBar: {name} must be a str, got {type(glyph).__name__}: {glyph!r}"
                )
        # A bar of no cells would show the percentage alone.
        if width <= 0:
            raise ValueError(f"ProgressBar: width must be positive, got {width}.")
        self.total = total
        self.width = width
        self.fill_char = fill_char
        self.empty_char = empty_char

    def render(self, current: int) -> str:
        """Render the progress bar for the given value.

        The cells and the percent round to the nearest whole, halves up
        (5 of 8 reads 63%), and a value short of ``total`` never shows a
        full bar or 100%, as ``render_progress()`` draws it.
        """
        _require_number("current", current)
        filled, percent = _progress_shown(current, self.total, self.width)
        return f"{self.fill_char * filled}{self.empty_char * (self.width - filled)} {percent}%"
