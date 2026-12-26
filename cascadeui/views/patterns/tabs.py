# // ========================================( Modules )======================================== // #


import logging
from typing import Callable, ClassVar, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import discord
from discord import Interaction
from discord.ui import ActionRow

from ...components.base import StatefulButton, _describe_callback
from ...components.patterns.v2 import _builder_items
from ...utils.deprecation import overridable_property, renamed_from
from ...utils.guards import (
    _ACTION_ROW_MAX_ITEMS,
    _MESSAGE_MAX_ROWS,
    _as_embed_body,
    _called_too_soon,
    _check_button_label,
    _is_blank,
    normalize_mapping,
)
from ...utils.hooks import await_maybe, can_accept_positional
from .._sending import _preload_nav_embed
from ..base import RenderOutcome, _library_load, _StatefulMixin
from ..layout import StatefulLayoutView, _trims_in
from ..view import StatefulView
from .types import _refuse_unread

logger = logging.getLogger(__name__)


# // ========================================( Constants )======================================== // #


_VALID_OVERFLOW_PRESETS: frozenset = frozenset({"fill", "balance", "pin_first", "pin_last"})


# // ========================================( Shared Mixin )======================================== // #


def _tab_builders(cls: type, tabs) -> Dict[str, Callable]:
    """``tabs=`` as an ordered name-to-builder dict of the view's own, refusing
    a builder that is not callable with no arguments, a name its button
    cannot show, and a view with no tabs.

    The builder runs only when its tab renders, so without this check a
    wrong one would raise from inside the library on the first send or the
    first click on that tab, naming neither the tab nor ``tabs=``. A view
    with no tabs would raise ``IndexError`` from inside its first send, and a
    ``tabs`` mapping declared in the class body is not read at all, so the
    message names the fix for each. A name is its tab button's label, so
    one Discord refuses as a label is refused here rather than at the send.
    The view keeps a copy, so a change the caller makes to their mapping
    afterwards does not reach it.
    """
    owner = cls.__name__
    # Read before the emptiness test: text or 0 is a wrong type, not an empty mapping.
    builders = dict(normalize_mapping(tabs, owner=owner, param="tabs")) if tabs is not None else {}
    if not builders:
        _refuse_unread(cls, "tabs", "tab view", "tabs")
        if tabs is None:
            raise TypeError(f"{owner} needs tabs={{name: builder, ...}}; it was given none.")
        raise ValueError(f"{owner} was given no tabs; a tab view needs at least one.")
    for name, builder in builders.items():
        # discord.py leaves a falsy label out, and Discord refuses a button
        # with neither a label nor an emoji; a tab has no emoji of its own.
        if not name or _is_blank(name):
            raise ValueError(
                f"{owner}: a tab is named {name!r}, and a tab's name is its button's label; "
                f"Discord refuses a button without one.\n  Fix: give every tab a name."
            )
        _check_button_label(f"{owner}: the tab name {str(name)[:30]!r}...", name)
        if not callable(builder) or can_accept_positional(builder, 0) is False:
            shown = (
                _describe_callback(builder)
                if callable(builder)
                else f"{type(builder).__name__}: {builder!r:.60}"
            )
            fix = _called_too_soon(builder) or (
                "\n  Fix: the builder is called with no arguments when its tab renders; "
                "bind what it reads (functools.partial, or a closure)."
            )
            raise TypeError(
                f"{owner}: tab {name!r} needs a builder callable with no arguments, "
                f"got {shown}.{fix}"
            )
    return builders


def _iterate_rows(value, refused: str):
    """Iterate a ``build_tab_rows()`` return, or one row of it; text and non-iterables raise."""
    if not isinstance(value, (str, bytes)):
        try:
            return iter(value)
        except TypeError:
            pass
    raise TypeError(
        f"{refused} {type(value).__name__}, where a list belongs.\n"
        f"  Fix: return rows, each a list of buttons, such as [buttons[:5], buttons[5:]]."
    )


class _BaseTabMixin:
    """Version-agnostic tab logic shared by ``TabView`` and ``TabLayoutView``.

    Holds the customization attribute surface, the `on_tab_switched` hook,
    the switch callback factory, and the `show_tab` / `active_tab` public
    surface. V1 and V2 subclasses supply only the button-construction and
    refresh paths that genuinely differ between component systems.

    Internal. Not exported. The public hierarchy
    (`TabView` / `TabLayoutView`) is unchanged.
    """

    _SYNC_HOOKS: ClassVar[tuple] = ("build_tab_rows", "build_extra_items")

    active_tab_style: ClassVar[discord.ButtonStyle] = discord.ButtonStyle.primary
    inactive_tab_style: ClassVar[discord.ButtonStyle] = discord.ButtonStyle.secondary

    tab_overflow_policy: ClassVar[Union[str, Tuple[int, ...]]] = "fill"

    _BUTTON_STYLE_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._BUTTON_STYLE_ATTRS,
        "active_tab_style",
        "inactive_tab_style",
    )
    # Adds the library's Exit button, kept through every re-render.
    auto_exit_button: ClassVar[bool] = False
    _BOOL_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._BOOL_ATTRS,
        "auto_exit_button",
    )
    _HOOK_CALLS: ClassVar[dict] = {"on_tab_switched": "index"}

    @classmethod
    def _validate_class_attributes(cls) -> None:
        super()._validate_class_attributes()
        declared = cls._declarations()
        if "tab_overflow_policy" in declared:
            cls._validate_tab_overflow_policy(declared["tab_overflow_policy"])

    @classmethod
    def _validate_attribute_value(cls, name: str, value) -> None:
        # Routed here too so set_class_attribute() refuses what the class
        # body would, rather than accepting a preset the rows then misread.
        if name == "tab_overflow_policy":
            cls._validate_tab_overflow_policy(value)
            return
        super()._validate_attribute_value(name, value)

    @classmethod
    def _validate_tab_overflow_policy(cls, value) -> None:
        """Class-time validation for ``tab_overflow_policy``.

        An unknown preset, an empty tuple, a row width out of range, or (on
        a V1 view) more rows than a message holds raises ``ValueError``, and
        a value that is neither a preset string nor a tuple of ints
        ``TypeError``. A tuple that does not match the tab count is handled
        at runtime in ``build_tab_rows``, since tab counts are not known
        when the class is defined.
        """
        if isinstance(value, str):
            if value not in _VALID_OVERFLOW_PRESETS:
                valid = sorted(_VALID_OVERFLOW_PRESETS)
                raise ValueError(
                    f"{cls.__name__}.tab_overflow_policy {value!r} is not a valid preset. "
                    f"Valid presets: {valid}. Or pass a tuple of ints (e.g. (3, 3))."
                )
            return

        if isinstance(value, tuple):
            if not value:
                raise ValueError(
                    f"{cls.__name__}.tab_overflow_policy tuple must contain at least one row width."
                )
            # A V2 message has no row limit, only its 40-component cap, which
            # discord.py checks as each row is added.
            row_limit = None if issubclass(cls, StatefulLayoutView) else _MESSAGE_MAX_ROWS
            if row_limit is not None and len(value) > row_limit:
                raise ValueError(
                    f"{cls.__name__}.tab_overflow_policy has {len(value)} rows; "
                    f"Discord allows at most {_MESSAGE_MAX_ROWS} component rows in a V1 message."
                )
            for i, width in enumerate(value):
                if not isinstance(width, int) or isinstance(width, bool):
                    raise TypeError(
                        f"{cls.__name__}.tab_overflow_policy row {i} is {width!r}; "
                        f"tuple entries must be integers."
                    )
                if width < 1:
                    raise ValueError(
                        f"{cls.__name__}.tab_overflow_policy row {i} is {width}; "
                        f"row widths must be >= 1."
                    )
                if width > _ACTION_ROW_MAX_ITEMS:
                    raise ValueError(
                        f"{cls.__name__}.tab_overflow_policy row {i} is {width}; "
                        f"ActionRow allows at most {_ACTION_ROW_MAX_ITEMS} buttons."
                    )
            return

        raise TypeError(
            f"{cls.__name__}.tab_overflow_policy must be a preset string "
            f"({sorted(_VALID_OVERFLOW_PRESETS)}) or a tuple of ints, got {type(value).__name__}."
        )

    def build_tab_rows(self, buttons: List[StatefulButton]) -> List[List[StatefulButton]]:
        """Split ``buttons`` into rows per ``tab_overflow_policy``.

        Default implementation branches on the attribute. Subclasses
        override for genuinely bespoke splits (conditional row widths,
        runtime-computed layouts). The return shape, a list of lists of
        buttons, is consumed identically by V1 (row index) and V2
        (ActionRow wrapping). Each row holds one to five of ``buttons``,
        every button appears exactly once, and a ``TabView`` has at most
        five rows; any other return raises naming this method.
        """
        if not buttons:
            return []

        policy = self.tab_overflow_policy

        if isinstance(policy, tuple):
            return self._rows_from_tuple(buttons, policy)

        if policy == "balance":
            return self._rows_balance(buttons)
        if policy == "pin_first":
            return self._rows_pin_first(buttons)
        if policy == "pin_last":
            return self._rows_pin_last(buttons)
        return self._rows_fill(buttons)

    _build_tab_rows = renamed_from("build_tab_rows", since="4.0.0")

    @staticmethod
    def _rows_fill(buttons: List[StatefulButton]) -> List[List[StatefulButton]]:
        return [
            buttons[i : i + _ACTION_ROW_MAX_ITEMS]
            for i in range(0, len(buttons), _ACTION_ROW_MAX_ITEMS)
        ]

    @staticmethod
    def _rows_balance(buttons: List[StatefulButton]) -> List[List[StatefulButton]]:
        n = len(buttons)
        row_count = max(1, -(-n // _ACTION_ROW_MAX_ITEMS))
        base, extra = divmod(n, row_count)
        rows: List[List[StatefulButton]] = []
        start = 0
        for i in range(row_count):
            width = base + (1 if i < extra else 0)
            rows.append(buttons[start : start + width])
            start += width
        return rows

    @classmethod
    def _rows_pin_first(cls, buttons: List[StatefulButton]) -> List[List[StatefulButton]]:
        if len(buttons) <= 1:
            return [list(buttons)]
        return [buttons[:1]] + cls._rows_fill(buttons[1:])

    @classmethod
    def _rows_pin_last(cls, buttons: List[StatefulButton]) -> List[List[StatefulButton]]:
        if len(buttons) <= 1:
            return [list(buttons)]
        return cls._rows_fill(buttons[:-1]) + [buttons[-1:]]

    def _rows_from_tuple(
        self, buttons: List[StatefulButton], widths: Tuple[int, ...]
    ) -> List[List[StatefulButton]]:
        """Apply the declared tuple, auto-adjusting on button-count drift.

        Short declaration (``sum(widths) < N``): honor the declared split,
        then greedy-fill the remainder. Long declaration
        (``sum(widths) > N``): consume tuple entries until buttons run
        out; trailing entries are silently dropped. Both cases log a
        warning naming the class, declared tuple, actual tab count, and
        resolved rows -- the mismatch stays visible without blowing up a
        running bot.
        """
        n = len(buttons)
        declared_sum = sum(widths)
        rows: List[List[StatefulButton]] = []
        cursor = 0

        if declared_sum == n:
            for width in widths:
                rows.append(buttons[cursor : cursor + width])
                cursor += width
            return rows

        if declared_sum < n:
            for width in widths:
                rows.append(buttons[cursor : cursor + width])
                cursor += width
            remainder = buttons[cursor:]
            rows.extend(self._rows_fill(remainder))
            resolved = tuple(len(r) for r in rows)
            logger.warning(
                "%s.tab_overflow_policy=%r declares %d buttons but %d tab(s) were built; "
                "remaining buttons packed via fill into rows %r.",
                type(self).__name__,
                widths,
                declared_sum,
                n,
                resolved,
            )
            return rows

        for width in widths:
            remaining = n - cursor
            if remaining <= 0:
                break
            take = min(width, remaining)
            rows.append(buttons[cursor : cursor + take])
            cursor += take
        resolved = tuple(len(r) for r in rows)
        logger.warning(
            "%s.tab_overflow_policy=%r declares %d buttons but only %d tab(s) were built; "
            "trailing row widths dropped; resolved rows %r.",
            type(self).__name__,
            widths,
            declared_sum,
            n,
            resolved,
        )
        return rows

    def _checked_tab_rows(self) -> List[List[StatefulButton]]:
        """``build_tab_rows()`` for the view's tab buttons, refused unless every tab gets a button.

        Each row holds at most five of the tab buttons, each button once, and
        a V1 message holds at most five rows. A V1 row may be empty, which
        leaves that row free; a V2 row may not, since Discord refuses an empty
        action row. Without the check, a sixth button in a row or a sixth row
        would raise from inside discord.py naming neither the tabs nor the
        hook, and a tab left out of every row would have no button to open it.
        """
        owner = type(self).__name__
        layout = isinstance(self, StatefulLayoutView)
        custom = type(self).build_tab_rows is not _BaseTabMixin.build_tab_rows
        source = (
            f"{owner}.build_tab_rows()"
            if custom
            else f"{owner}.tab_overflow_policy {self.tab_overflow_policy!r}"
        )
        returned = self.build_tab_rows(list(self._tab_buttons))
        rows = []
        for r, row in enumerate(_iterate_rows(returned, f"{source} returned")):
            if isinstance(row, discord.ui.Item):
                raise TypeError(
                    f"{source} returned a button where row {r} belongs.\n"
                    f"  Fix: return rows, each a list of buttons, such as "
                    f"[buttons[:5], buttons[5:]]."
                )
            rows.append(list(_iterate_rows(row, f"{source} gave row {r} as")))

        place = {id(button): i for i, button in enumerate(self._tab_buttons)}
        laid = set()
        for r, row in enumerate(rows):
            if layout and not row:
                raise ValueError(
                    f"{source} returned row {r} empty, and Discord refuses an empty action "
                    f"row.\n  Fix: leave the row out."
                )
            if len(row) > _ACTION_ROW_MAX_ITEMS:
                raise ValueError(
                    f"{source} put {len(row)} tabs in row {r}; a row holds at most "
                    f"{_ACTION_ROW_MAX_ITEMS} buttons.\n  Fix: split the row."
                )
            for button in row:
                i = place.get(id(button))
                if i is None:
                    shown = f"{type(button).__name__} {getattr(button, 'label', None)!r}"
                    raise ValueError(
                        f"{source} put the {shown} in row {r}, which is not one of the "
                        f"view's tab buttons.\n  Fix: lay out only the buttons it is given, and "
                        f"add a button of your own in build_extra_items()."
                    )
                if i in laid:
                    raise ValueError(
                        f"{source} put the tab {self._tab_names[i]!r} in two places.\n"
                        f"  Fix: give every tab one place."
                    )
                laid.add(i)
        left = [self._tab_names[i] for i in range(len(self._tab_buttons)) if i not in laid]
        if left:
            raise ValueError(
                f"{source} left out the tab(s) {', '.join(map(repr, left))}, which then have "
                f"no button to open them.\n  Fix: lay out every button it is given."
            )

        if not layout and len(rows) > _MESSAGE_MAX_ROWS:
            if custom:
                problem = f"{source} returned {len(rows)} rows"
                fix = f"lay the tabs out in at most {_MESSAGE_MAX_ROWS} rows"
            else:
                problem = f"{source} lays the {len(self._tab_buttons)} tabs out in {len(rows)} rows"
                fix = (
                    f'pass at most {_MESSAGE_MAX_ROWS * _ACTION_ROW_MAX_ITEMS} tabs under "fill" or '
                    f'"balance", or use TabLayoutView, which has no row limit'
                )
            raise ValueError(
                f"{problem}, and a V1 message holds at most {_MESSAGE_MAX_ROWS}.\n  Fix: {fix}."
            )
        return rows

    async def on_tab_switched(self, index: int) -> None:
        """Called when the active tab moves to ``index``, before the new tab is built.

        Default is a no-op. Override for analytics or async setup the new
        tab's builder reads; ``active_tab`` already names the new tab. When
        it raises, the view stays on the tab it showed, and the error is
        raised as a button callback's is, so a click gets
        :meth:`on_error`'s reply. A click on the tab already open draws it again without
        calling this hook, since nothing moved.

        Fires before the repaint, so it reports the tab the user asked
        for. When that repaint does not land (its edit never reaches
        Discord, or the tab's builder raises) the view goes back to the tab
        it showed, and this runs again with that tab, as for a switch back
        to it: data set up here is then the shown tab's again.
        """
        return None

    def _page_held(self) -> int:
        return self._active_tab

    def _sync_shown(self) -> None:
        self._sync_tab_styles()

    def _sync_tab_styles(self) -> None:
        """Point the tab buttons at the active tab.

        Derived from ``_active_tab`` rather than a construction-time
        constant, so any path that lands on a tab other than the first (a
        switch, or a tab carried back across a ``pop``) gets buttons that
        agree with the content beside them.
        """
        for i, button in enumerate(self._tab_buttons):
            button.style = (
                self.active_tab_style if i == self._active_tab else self.inactive_tab_style
            )

    def get_nav_state(self) -> dict:
        """Carry the open tab across a ``pop``.

        ``_active_tab`` is assigned in ``__init__`` and is not a constructor
        kwarg, so a reconstruction reverts to the first tab: open the third
        tab, drill into a detail view, click Back, and land on the first.
        """
        return {"active_tab": self._active_tab}

    def restore_nav_state(self, state: dict) -> None:
        """Restore the open tab, clamped to the current tab list.

        A subclass can build a different set of tabs than it had at push
        time (a permission change, a feature flag), so an index past the
        end lands on the last tab rather than raising on the next render.

        The buttons re-style here rather than only in the render path: they
        were built during ``__init__`` against the first tab, and restoring
        the index without them leaves the third tab's content under a row
        still highlighting the first.
        """
        index = state.get("active_tab")
        if index is None or not self._tab_names:
            return
        self._active_tab = max(0, min(int(index), len(self._tab_names) - 1))
        self._sync_tab_styles()

    def _make_switch_callback(self, index: int):
        async def callback(interaction: Interaction):
            await self._go_to_tab(index)

        return callback

    @property
    def active_tab(self) -> str:
        """Name of the currently active tab."""
        return self._tab_names[self._active_tab]

    @overridable_property
    def current_tab(self) -> int:
        """Zero-based index of the open tab, the number ``on_tab_switched`` reports."""
        return self._active_tab

    @overridable_property
    def tab_count(self) -> int:
        """How many tabs the view has."""
        return len(self._tab_names)

    async def show_tab(
        self, tab: Union[int, str], *, notify: bool = True
    ) -> Optional[RenderOutcome]:
        """Jump to a tab and draw it, as ``show_page()`` and ``show_step()`` do.

        ``tab`` is a tab's name or its zero-based index, as
        :attr:`current_tab` counts them. ``notify=False`` skips
        ``on_tab_switched``, for a switch the view makes on its own rather
        than one a user asked for. The render, and the rewind when its edit
        does not land, are the same either way. Naming the tab already open
        draws it again and calls no hook. Returns the render's
        :class:`RenderOutcome`, as :meth:`redraw` does. On a closed view
        nothing moves and the hook does not fire. Its old name
        ``switch_tab()`` still works during its deprecation window, with a
        warning.

        Raises ``TypeError`` for a ``tab`` that is neither an int nor a str
        (a ``bool`` included), and ``ValueError`` for an index outside the
        tabs or a name no tab has. What ``on_tab_switched`` raises is raised
        here too, with the tab put back.
        """
        index = self._tab_index(tab)
        if self._torn_down():
            return self._closed_outcome()
        return await self._go_to_tab(index, notify=notify)

    async def _go_to_tab(self, index: int, *, notify: bool = True) -> Optional[RenderOutcome]:
        """Open tab ``index`` and draw it: the body a tab click and :meth:`show_tab` share."""
        return await self._move_cursor(
            "_active_tab",
            index,
            self.on_tab_switched,
            self._refresh_tabs,
            notify=notify,
        )

    switch_tab = renamed_from("show_tab", since="4.3.0", keywords={"name": "tab"})

    def _tab_index(self, tab) -> int:
        """The index ``tab`` names: an index into the tabs, or a tab's name."""
        if isinstance(tab, bool) or not isinstance(tab, (int, str)):
            raise TypeError(
                f"{type(self).__name__}.show_tab: tab must be an int index or a tab name, "
                f"got {type(tab).__name__}: {tab!r}"
            )
        if isinstance(tab, int):
            if not 0 <= tab < len(self._tab_names):
                raise ValueError(
                    f"{type(self).__name__}.show_tab: tab {tab} is out of range; this view "
                    f"has tabs 0 to {len(self._tab_names) - 1}."
                )
            return tab
        try:
            return self._tab_names.index(tab)
        except ValueError:
            raise ValueError(
                f"{type(self).__name__}.show_tab: no tab is named {tab!r}. "
                f"Tabs: {self._tab_names}"
            ) from None

    async def redraw(self) -> Optional[RenderOutcome]:
        """Build the open tab again and show it.

        The open tab's builder runs again: V1 rebuilds the embed, V2 the
        tree. The tab stays open, so ``on_tab_switched`` is not called.
        :meth:`reload` runs ``on_load()`` first, for a change to the data
        source.
        """
        return await self._draw_heard(lambda: self._refresh_tabs(lineage=True))

    refresh_content = renamed_from("redraw", since="4.2.0")

    async def _refresh_tabs(self, *, lineage: bool = False):
        """Render the active tab under the view's reload turn.

        A tab builder is awaited while the view's content is being rebuilt,
        so a reload running at the same time would interleave its own
        rebuild and ship duplicated components. ``lineage`` joins a turn held
        by the task that started this one, for a region or collapsible in a
        tab turned from the host's own ``on_load()`` or ``on_state_changed()``.
        """
        async with self._within_reload_turn("a tab render", lineage=lineage):
            declined = self._declined_render()
            if declined is not None:
                return declined
            return await self._render_tabs()


# // ========================================( V1: TabView )======================================== // #


class TabView(_BaseTabMixin, StatefulView):
    """Tabbed interface with button-based tab switching.

    Each tab is defined by a name and a builder function that returns
    the tab's embed, a list of embeds, or ``None`` (no embed).

    Customization:
        Override ``active_tab_style`` / ``inactive_tab_style`` class
        attributes (both ``discord.ButtonStyle``) to theme the tab row.

    Override hook:
        ``async def on_tab_switched(self, index: int)`` runs when the
        active tab moves to another tab, before that tab is built. The
        default is a no-op. Use it for analytics or async setup the
        builder reads; when it raises, the tab does not open.
    """

    def __init__(
        self,
        *args,
        tabs: Optional[Union[Mapping[str, Callable], Sequence[Tuple[str, Callable]]]] = None,
        **kwargs,
    ):
        builders = _tab_builders(type(self), tabs)
        super().__init__(*args, **kwargs)
        self._keep_for_rebuild("tabs", tabs, dict(builders))

        self._tabs: Dict[str, Callable] = builders
        self._tab_names: List[str] = list(self._tabs.keys())
        self._active_tab: int = 0
        self._tab_buttons: List[StatefulButton] = []

        self._build_tab_buttons()
        self._run_extras_hook("the tab buttons")
        if self.auto_exit_button:
            self._add_auto_exit_button("tab_exit", row=4)

    def build_extra_items(self):
        """Hook for subclasses to add components alongside the tab row.

        Called once during init, after the tab buttons are built. Items
        added here persist across tab switches because ``_refresh_tabs``
        mutates button styles in place rather than clearing the view.
        Override to add components on the rows the tab buttons leave free:
        under the default layout the tabs take one row per five, from row 0.
        """
        pass

    _build_extra_items = renamed_from("build_extra_items", since="4.0.0")

    def _build_tab_buttons(self):
        """Create one button per tab, stored on ``self._tab_buttons``.

        Buttons are added once in ``__init__`` and mutated in place in
        ``_refresh_tabs``, so subclass additions to the view survive
        every switch without being clobbered. Row assignment comes from
        ``build_tab_rows``, which honors ``tab_overflow_policy`` for
        tab counts that spill past the five-per-row ActionRow cap.
        """
        for i, name in enumerate(self._tab_names):
            style = self.active_tab_style if i == self._active_tab else self.inactive_tab_style
            button = StatefulButton(
                label=name,
                style=style,
                custom_id=f"tab_{i}",
                callback=self._make_switch_callback(i),
            )
            button._cascadeui_leaves_page = True
            self._tab_buttons.append(button)
        self._place_tab_rows()

    def _place_tab_rows(self, rows: Optional[List[List[StatefulButton]]] = None) -> list:
        """Add the tab buttons on the rows ``tab_overflow_policy`` groups them into.

        Returns the buttons in the order they were added.
        """
        added = []
        for row_idx, row_buttons in enumerate(self._checked_tab_rows() if rows is None else rows):
            for button in row_buttons:
                button.row = row_idx
                self.add_item(button)
                added.append(button)
        self._tab_rows_policy = self.tab_overflow_policy
        return added

    def _relay_tab_rows(self) -> None:
        """Move the tab buttons onto the rows the current ``tab_overflow_policy`` asks for.

        A layout the view's other rows cannot hold is refused naming the
        attribute, and the layout it would have replaced is put back. Either
        way the buttons take the place they had among the view's items, ahead
        of an item that stood after them on a row.
        """
        placed = self._tab_rows_policy
        try:
            rows = self._checked_tab_rows()
        except (TypeError, ValueError):
            self.tab_overflow_policy = placed
            raise
        at = self._place_of(self._tab_buttons)
        for button in self._tab_buttons:
            self.remove_item(button)
        try:
            self._move_to(self._place_tab_rows(rows), at)
        except ValueError as e:
            refused = self.tab_overflow_policy
            for button in self._tab_buttons:
                self.remove_item(button)
            self.tab_overflow_policy = placed
            self._move_to(self._place_tab_rows(), at)
            raise ValueError(
                f"{type(self).__name__}.tab_overflow_policy {refused!r} puts a tab on a row "
                f"the view's other components already fill; the previous layout was "
                f"kept.\n  Fix: choose a layout that leaves those rows free, or move what "
                f"build_extra_items() adds to other rows."
            ) from e

    def _check_setting(self, name: str, value) -> None:
        super()._check_setting(name, value)
        if name == "auto_exit_button":
            self._check_auto_exit_room(value, "tab_exit")

    def _apply_class_attribute(self, name: str) -> None:
        super()._apply_class_attribute(name)
        if name == "tab_overflow_policy" and self.tab_overflow_policy != self._tab_rows_policy:
            # Laid out now, so a layout the rows cannot hold is refused by the
            # call that set it rather than inside a later click.
            self._relay_tab_rows()

    def _match_controls(self) -> None:
        """Bring the tab rows and the auto Exit in line with their attributes.

        Run at each render, so an instance override takes effect at the next.
        """
        self._drawn_at = self._active_tab
        if self.tab_overflow_policy != self._tab_rows_policy:
            self._relay_tab_rows()
        self._match_auto_exit("tab_exit", row=4)

    _preload_send_content = _preload_nav_embed

    nav_rebuild = staticmethod(lambda v: v._nav_edit_kwargs())

    async def _nav_edit_kwargs(self) -> dict:
        """The embed a navigation edit needs to show the active tab.

        ``pop()`` passes no rebuild of its own, so without this the edit
        would restyle the tab row and leave whatever the child view put on
        the message. V1 tab content lives in the embed, so the embed is the
        render.
        """
        self._match_controls()
        name = self._tab_names[self._active_tab]
        return _as_embed_body(
            await await_maybe(self._tabs[name]()), f"{type(self).__name__} tab {name!r}", "builder"
        )

    async def _reload_render(self) -> Optional[RenderOutcome]:
        return await self._render_tabs()

    async def _render_tabs(self) -> Optional[RenderOutcome]:
        """Mutate tab button styles in place and rebuild active content."""
        self._sync_tab_styles()
        self._match_controls()

        tab_name = self._tab_names[self._active_tab]
        builder = self._tabs[tab_name]
        with self._render_scope() as began:
            content = _as_embed_body(
                await await_maybe(builder()), f"{type(self).__name__} tab {tab_name!r}", "builder"
            )
        declined = await self._declined_late(began, content)
        if declined is not None:
            return declined

        outcome = await self.refresh(**content)
        return outcome


# // ========================================( V2: TabLayoutView )======================================== // #


class TabLayoutView(_BaseTabMixin, StatefulLayoutView):
    """Tabbed interface with button-based tab switching for V2 layouts.

    The V2 equivalent of ``TabView``. Each tab is defined by a name and
    a builder returning the tab's content: one V2 component, a list, tuple,
    or generator of them, text (shown as a ``card()``, or as a ``TextDisplay``
    inside a list), or ``None``.

    Customization + override hook mirror ``TabView``.
    """

    def __init__(
        self,
        *args,
        tabs: Optional[Union[Mapping[str, Callable], Sequence[Tuple[str, Callable]]]] = None,
        **kwargs,
    ):
        builders = _tab_builders(type(self), tabs)
        super().__init__(*args, **kwargs)
        self._keep_for_rebuild("tabs", tabs, dict(builders))

        self._tabs: Dict[str, Callable] = builders
        self._tab_names: List[str] = list(self._tabs.keys())
        self._active_tab: int = 0
        self._tab_buttons: List[StatefulButton] = []
        # Tab buttons spill across multiple ActionRows when there are
        # more than five tabs, because a single ActionRow maxes at five
        # interactive children. A LayoutView tolerates several rows.
        self._tab_rows: List[ActionRow] = []
        self._extra_items: List = []

        self._build_tab_buttons()

        # Snapshot extra items: anything added by the subclass in
        # build_extra_items() is preserved through tab switches.
        self._snapshot_extras("the tab buttons", exit_id="tab_exit")

    def build_extra_items(self):
        """Hook for subclasses to add components alongside the tab row.

        Called ONCE during init. Items added here are snapshotted by the
        framework and preserved through every tab switch; the tab row is
        mutated in place. Override to add components that should persist
        regardless of which tab is active. A click on a ``Collapsible`` or
        ``PaginatedRegion`` drawn here runs this hook again, so the click
        shows.
        """
        pass

    _build_extra_items = renamed_from("build_extra_items", since="4.0.0")

    def _build_tab_buttons(self):
        """Create ActionRow(s) of tab buttons once at init.

        Row grouping comes from ``build_tab_rows``, which honors
        ``tab_overflow_policy``. Each inner list is wrapped in a single
        ``ActionRow`` because ActionRow is the V2 container for
        interactive rows of up to five buttons.
        """
        for i, name in enumerate(self._tab_names):
            style = self.active_tab_style if i == self._active_tab else self.inactive_tab_style
            button = StatefulButton(
                label=name,
                style=style,
                custom_id=f"tab_{i}",
                callback=self._make_switch_callback(i),
            )
            button._cascadeui_leaves_page = True
            self._tab_buttons.append(button)

        self._lay_tab_rows()
        for row in self._tab_rows:
            self.add_item(row)

    def _lay_tab_rows(self) -> None:
        """Group the tab buttons into the rows ``tab_overflow_policy`` asks for."""
        self._tab_rows = [ActionRow(*row) for row in self._checked_tab_rows()]
        self._tab_rows_policy = self.tab_overflow_policy

    def _capacity_fixes(self, item) -> list:
        fewer_tabs = "pass fewer tabs= (each tab is a component, and so is each row of tabs)"
        # Fewer tabs is what fewer rows means for the tab rows, so the other
        # trims read the rest of the tree. The tab rows are laid first, so one
        # that does not fit leaves nothing else to trim.
        tab_rows = getattr(self, "_tab_rows", ())
        rest = [part for part in (*self.children, item) if not any(part is row for row in tab_rows)]
        return [*_trims_in(rest, adding=item), fewer_tabs]

    async def _compose_tab_tree(self) -> None:
        """Compose the tree for the active tab: tab rows, content, extras.

        The single build seam. ``on_load`` runs it before every render the
        library drives (the send pipeline, each push/pop edit, ``reload``)
        and ``_refresh_tabs`` runs it on a tab click; both need the same
        tree, so neither owns a private copy of this sequence. An instance
        override of ``tab_overflow_policy`` or ``auto_exit_button`` takes
        effect here. The builder runs before the tree is touched, so a close
        meanwhile freezes the tree the last render left, not a tab row with
        nothing under it.
        """
        self._apply_tab_tree(*await self._build_tab_content())

    async def _build_tab_content(self) -> Tuple[int, list]:
        """Run the active tab's builder, leaving the tree as it is.

        Returns the tab it built with the content, since a click can move
        the cursor while the builder awaits.
        """
        index = self._active_tab
        builder = self._tabs[self._tab_names[index]]
        # Tab builders run inside the view's theme context so card()
        # calls in user builders inherit the view's accent colour.
        from ...theming.context import theme_context

        name = self._tab_names[index]
        with theme_context(self.get_theme(), view=self, part=("tab", name)):
            content = await await_maybe(builder())
            items = _builder_items(content, f"{type(self).__name__} tab {name!r}")
        return index, items

    def _apply_tab_tree(self, index: int, content: list) -> None:
        """Lay the tree out for tab ``index``: tab rows, ``content``, extras.

        The cursor reads as ``index`` while it runs, so the row and every
        hook it calls name the tab built, not one a click moved to since.
        """
        moved, self._active_tab = self._active_tab, index
        self._drawn_at = index
        try:
            self._sync_tab_styles()
            if self.tab_overflow_policy != self._tab_rows_policy:
                self._lay_tab_rows()
            self._match_auto_exit("tab_exit", extras=self._extra_items)
            with self._tree_kept_on_raise():
                self.clear_items()
                for row in self._tab_rows:
                    self.add_item(row)
                for item in content:
                    self.add_item(item)
                self._add_extra_items(
                    f"tab {self._tab_names[self._active_tab]!r} and the tab buttons",
                    "have the tab's builder return less",
                )
                # Restore the navigation back button if push() added one.
                self._restore_navigation_artifacts()
        finally:
            self._active_tab = moved

    @_library_load
    async def on_load(self) -> None:
        """Build the active tab's content before the view is displayed.

        Tab builders are async and cannot run in ``__init__``, so the tree
        holds only the tab row until this runs. This hook, not ``send()``,
        is the build seam: ``pop()`` never calls ``send()``, while the
        library runs ``on_load`` before every render it drives (the send
        pipeline, each push/pop edit, ``reload``). A tab view returned to
        from a drill-down therefore renders its content, not a bare tab row.
        """
        await self._compose_tab_tree()

    async def _render_tabs(self) -> Optional[RenderOutcome]:
        """Rebuild the active tab's content and ship the edit.

        The tab-button ActionRow and any items registered through
        ``build_extra_items()`` keep their identity across refreshes;
        only the tab content children are rebuilt.
        """
        with self._render_scope() as began:
            index, content = await self._build_tab_content()
        declined = await self._declined_late(began)
        if declined is not None:
            return declined
        self._apply_tab_tree(index, content)
        outcome = await self.refresh()
        return outcome
