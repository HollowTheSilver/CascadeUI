# // ========================================( Modules )======================================== // #


from typing import Any, ClassVar, Dict, Iterable, List, Optional

import discord
from discord import Interaction
from discord.ui import ActionRow

from ...components.base import StatefulButton, _describe_callback
from ...components.patterns.v2 import action_section, card
from ...utils.deprecation import renamed_from
from ...utils.guards import (
    _ACTION_ROW_MAX_ITEMS,
    _MESSAGE_MAX_ROWS,
    _as_embed_body,
    _as_frame_items,
    _called_too_soon,
    _items_of,
    _refuse_misspelled_keys,
)
from ...utils.hooks import await_maybe, can_accept_positional
from ..base import RenderOutcome, _library_load, _StatefulMixin
from ..layout import StatefulLayoutView
from ..view import StatefulView
from .types import _refuse_unread

# // ========================================( Shared Mixin )======================================== // #


_CATEGORY_KEYS = ("label", "view", "emoji", "description", "style", "rebuild")


def _drawn_with_build_ui(fallback):
    """``fallback`` for a V1 page that also has a ``build_ui()``, run as the push runs the two.

    The push runs a page's ``build_ui()`` beside the menu's fallback, whose
    dict wins. Kept alone, the fallback would name the embed on the way back
    to the page and leave its buttons as ``__init__`` built them.
    """

    async def draw(view):
        hooked = await await_maybe(fallback(view))
        owned = await await_maybe(view.build_ui())
        body = dict(owned) if isinstance(owned, dict) else {}
        if isinstance(hooked, dict):
            if {"embed", "embeds"} & hooked.keys():
                body.pop("embed", None)
                body.pop("embeds", None)
            body.update(hooked)
        return body

    return draw


class _BaseMenuMixin:
    """Version-agnostic menu logic shared by ``MenuView`` and ``MenuLayoutView``.

    Holds the customization attributes, the ``on_category_selected`` hook,
    and the ``_make_push_callback`` factory. V1 and V2 subclasses supply
    the per-category render path and the ``nav_rebuild`` shape a plain
    destination falls back to when it names none of its own.

    Internal. Not exported. The public hierarchy
    (``MenuView`` / ``MenuLayoutView``) is unchanged.
    """

    menu_style: ClassVar[discord.ButtonStyle] = discord.ButtonStyle.primary
    auto_exit_button: ClassVar[bool] = True

    # The method this menu's own ``nav_rebuild`` calls on a destination.
    # A category destination that lacks it renders some other way, so the
    # fallback stays clear of it. V1 and V2 subclasses each name theirs.
    _category_render_hook: ClassVar[str] = ""

    _HOOK_CALLS: ClassVar[dict] = {"on_category_selected": "category, index, interaction"}
    _BUTTON_STYLE_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._BUTTON_STYLE_ATTRS,
        "menu_style",
    )
    _BOOL_ATTRS: ClassVar[tuple] = (
        *_StatefulMixin._BOOL_ATTRS,
        "auto_exit_button",
    )

    def _menu_inputs(self) -> tuple:
        """The attributes the menu's buttons are built from, compared at each render."""
        return (self.menu_style, self.auto_exit_button)

    @_library_load
    async def on_load(self) -> None:
        """Draw again before a render when what the menu shows may have changed.

        An instance override of what the buttons are built from, or data an
        ``on_load()`` override loaded for the hooks, shows from the first
        message rather than the next state change.
        """
        if self._menu_inputs() != self._menu_built_for:
            await await_maybe(self.build_ui())
        else:
            await self._redraw_if_changed(self.build_ui)

    async def on_category_selected(
        self, category: Dict[str, Any], index: int, interaction: Interaction
    ) -> Optional[bool]:
        """Called before pushing to the selected category's view.

        Return ``False`` to keep the menu on screen and open nothing; reply
        through ``self.respond(interaction, ...)`` to say why, or the click
        is acknowledged with no message. Any other return opens the
        category. The default returns ``None``. Override for analytics,
        pre-push setup, or a guard.
        """
        return None

    @classmethod
    def _categories_for(cls, categories) -> List[Dict[str, Any]]:
        """``categories=`` as the menu's list, refusing a menu with none.

        A menu with no categories sent its Exit button alone, and a
        ``categories`` list in the class body is not read (it hides the
        ``categories`` property instead), so the message names the fix for each.
        """
        if categories is not None and not isinstance(categories, (list, tuple)):
            # A generator is read once here, so the view keeps the list.
            categories = _items_of(
                categories,
                f"{cls.__name__} categories= must be a list of category dicts, got "
                f"{type(categories).__name__}: {categories!r:.60}",
            )
        if categories:
            return categories
        _refuse_unread(cls, "categories", "menu", "categories")
        if categories is None:
            raise TypeError(f"{cls.__name__} needs categories=[...]; it was given none.")
        raise ValueError(f"{cls.__name__} was given no categories; a menu needs at least one.")

    def _validate_categories(self, categories: List[Dict[str, Any]]) -> None:
        """Reject a destination this menu could never navigate to.

        A message carries its component version one way, so ``push()`` blocks
        a V1 menu from reaching a V2 destination. The category list names
        every destination up front, which makes construction the seam that
        can answer for it: left to the push, the mismatch reaches the user
        as a dead button.
        """
        from discord.ui import LayoutView as _LayoutView

        self_is_v2 = isinstance(self, _LayoutView)
        for index, category in enumerate(categories):
            # Shape first: a tuple entry would otherwise fail with an
            # AttributeError naming neither the entry nor the shape. Duck-typed,
            # so any mapping works, not only dict.
            if not hasattr(category, "get") or not hasattr(category, "__getitem__"):
                raise TypeError(
                    f"{type(self).__name__} categories[{index}] must be a mapping "
                    f"with 'label' and 'view', got {type(category).__name__}: "
                    f"{category!r}\n"
                    f"  Fix: pass {{'label': ..., 'view': ...}} per category."
                )
            _refuse_misspelled_keys(
                f"{type(self).__name__} categories[{index}]", category, _CATEGORY_KEYS
            )
            for key in ("label", "view"):
                if key not in category:
                    raise ValueError(
                        f"{type(self).__name__} categories[{index}] is missing "
                        f"required key {key!r}.\n"
                        f"  Fix: every category needs both 'label' and 'view'; "
                        f"'emoji', 'description', 'style' and 'rebuild' are optional."
                    )
            view_cls = category.get("view")
            # Every click pushes this, so an instance works on the first click
            # only and anything else on none.
            if not (isinstance(view_cls, type) and issubclass(view_cls, _StatefulMixin)):
                raise TypeError(
                    f"{type(self).__name__} category {category.get('label')!r} has "
                    f"'view' {view_cls!r}, which is not a view class. Each click "
                    f"pushes a new view built from it.\n"
                    f"  Fix: pass the class, e.g. {{'view': StatsView}}, not an "
                    f"instance of it."
                )
            # Called with the destination on the click that pushes, so a wrong
            # one would raise from inside the navigation, naming no category.
            rebuild = category.get("rebuild")
            if rebuild is not None and (
                not callable(rebuild) or can_accept_positional(rebuild, 1) is False
            ):
                shown = (
                    _describe_callback(rebuild)
                    if callable(rebuild)
                    else f"of type {type(rebuild).__name__}"
                )
                example = (
                    "lambda v: v.build_ui()"
                    if self_is_v2
                    else 'lambda v: {"embed": v.build_embed()}'
                )
                fix = _called_too_soon(rebuild) or (
                    f"\n  Fix: accept the destination view ({example}), or leave "
                    f"'rebuild' out to use the destination's nav_rebuild."
                )
                raise TypeError(
                    f"{type(self).__name__} category {category.get('label')!r} has "
                    f"'rebuild' {shown}, which cannot be called with the view the "
                    f"push builds.{fix}"
                )
            if issubclass(view_cls, _LayoutView) is self_is_v2:
                continue
            source = "V2 (LayoutView)" if self_is_v2 else "V1 (View)"
            target = "V1 (View)" if self_is_v2 else "V2 (LayoutView)"
            raise TypeError(
                f"{type(self).__name__} is {source} and category "
                f"{category.get('label')!r} points at {view_cls.__name__}, "
                f"which is {target}. A menu cannot push across versions."
                f"\n  Fix: give the category a {source} view."
            )
        # Each category is one button and a V1 message holds 25, the auto Exit
        # included; past that, discord.py's row error would name neither the
        # menu nor the count, and the Exit's own error would blame
        # build_extra_items().
        most = _MESSAGE_MAX_ROWS * _ACTION_ROW_MAX_ITEMS
        exit_button = bool(self.auto_exit_button)
        if not self_is_v2 and len(categories) > most - exit_button:
            with_exit = " and the Exit button" if exit_button else ""
            or_exit = ", or set auto_exit_button = False" if exit_button else ""
            raise ValueError(
                f"{type(self).__name__} has {len(categories)} categories{with_exit}, "
                f"and a V1 message holds at most {most} buttons ({_MESSAGE_MAX_ROWS} "
                f"rows of {_ACTION_ROW_MAX_ITEMS}).\n"
                f"  Fix: group them under fewer categories (a category's 'view' can be "
                f"another MenuView){or_exit}."
            )

    def _make_push_callback(self, category: Dict[str, Any], index: int):
        view_cls = category["view"]
        # An explicit per-category rebuild runs before the destination's own
        # nav_rebuild. Without one, the menu's fallback applies only to a
        # destination that names no nav_rebuild and has the hook it calls.
        rebuild = category.get("rebuild")
        if (
            rebuild is None
            and getattr(view_cls, "nav_rebuild", None) is None
            and hasattr(view_cls, self._category_render_hook)
        ):
            kept = fallback = type(self).nav_rebuild
            if self._category_render_hook != "build_ui" and hasattr(view_cls, "build_ui"):
                kept = _drawn_with_build_ui(fallback)

            def rebuild(view):
                # Kept as the destination's own, so the edits it makes later
                # (a redraw after a failed push, its close, a pop back to it)
                # render it the way this push did.
                view.nav_rebuild = kept
                return fallback(view)

        async def callback(interaction: Interaction):
            # `is False`, not falsiness: overrides written before the veto
            # existed return None and must still open the category.
            if await await_maybe(self.on_category_selected(category, index, interaction)) is False:
                return
            await self.push(view_cls, interaction, rebuild=rebuild)

        return callback

    @property
    def categories(self) -> List[Dict[str, Any]]:
        """The category list this menu was constructed with."""
        return self._categories


# // ========================================( V1: MenuView )======================================== // #


class MenuView(_BaseMenuMixin, StatefulView):
    """Category-based navigation hub with push/pop drill-down.

    Each category is defined by a dict with ``label``, ``view`` (the
    target view class), and optional ``emoji``, ``description``, and
    ``style`` keys. The pattern auto-generates one button per category
    and wires push callbacks, eliminating the repetitive ``go_*`` methods
    that every hub view would otherwise need.

    Category dict keys:
        label (str): Button label. Required.
        view (type): View class to push to. Required.
        emoji (str): Button emoji. Optional.
        description (str): Not displayed in V1 (reserved for V2). Optional.
        style (ButtonStyle): Per-category override. Falls back to
            ``menu_style``. Optional.
        rebuild (callable): Per-category rebuild callable passed to
            ``push(rebuild=...)``. It runs before the destination's own
            ``nav_rebuild``, and what its dict names wins. Without one, a
            destination naming no ``nav_rebuild`` falls back to
            ``lambda v: {"embed": v.build_embed()}``. Optional.

    Customization:
        Override ``menu_style`` to set the default button style for all
        category buttons. Override ``build_embed()`` to provide the hub's
        embed content. Override ``build_extra_items()`` to add components
        alongside the category buttons (e.g. a Reset button). An Exit
        button goes on row 4; set ``auto_exit_button = False`` to leave it
        out.

    Override hooks:
        ``on_category_selected(category, index, interaction)`` fires
        before the push; returning ``False`` keeps the menu and opens
        nothing.
        ``build_category_button(category, index)`` controls how a single
        category button is rendered. Default creates a ``StatefulButton``.
    """

    _SYNC_HOOKS: ClassVar[tuple] = ("build_embed", "build_category_button", "build_extra_items")

    _category_render_hook: ClassVar[str] = "build_embed"
    nav_rebuild = staticmethod(
        lambda v: _as_embed_body(v.build_embed(), type(v).__name__, "build_embed")
    )

    async def _preload_send_content(self, send_kwargs: dict) -> None:
        """Send ``build_embed()`` with the message unless the caller passes an embed.

        The hub card is the menu's own render, so sending without one ships
        the category buttons over an empty body. An ``embed`` or ``embeds``
        passed to ``send()`` wins; ``content`` shows above the card.
        """
        if {"embed", "embeds"} & send_kwargs.keys():
            return
        body = _as_embed_body(self.build_embed(), type(self).__name__, "build_embed")
        if "embeds" in body or body["embed"] is not None:
            send_kwargs.update(body)

    async def _reload_render(self) -> Optional[RenderOutcome]:
        # The hub card is the menu's content, so a reload ships it with the
        # buttons; a bare refresh() would leave the card the message already has.
        return await self.refresh(
            **_as_embed_body(self.build_embed(), type(self).__name__, "build_embed")
        )

    def __init__(
        self,
        *args,
        categories: Optional[Iterable[Dict[str, Any]]] = None,
        **kwargs,
    ):
        given = categories
        categories = type(self)._categories_for(categories)
        self._validate_categories(categories)
        super().__init__(*args, **kwargs)
        self._keep_for_rebuild("categories", given, categories)

        self._categories: List[Dict[str, Any]] = categories
        self._category_buttons: List[StatefulButton] = []

        self._build_category_buttons()
        self._run_extras_hook("the category buttons")

        if self.auto_exit_button:
            self._add_auto_exit_button("menu_exit", row=4)
        self._menu_built_for = self._menu_inputs()
        self._note_drawn()

    def build_extra_items(self):
        """Hook for subclasses to add components alongside category buttons.

        Called during init and again on every ``build_ui()`` rebuild, after
        the category buttons and before the exit button, so build the items
        fresh each time. Override to add domain-specific controls (e.g. a
        Reset All button on a later row).
        """
        pass

    _build_extra_items = renamed_from("build_extra_items", since="4.0.0")

    def build_category_button(self, category: Dict[str, Any], index: int) -> StatefulButton:
        """Build a single category button.

        Override to customize button appearance per category.
        """
        return StatefulButton(
            label=category["label"],
            style=category.get("style", self.menu_style),
            emoji=category.get("emoji"),
            row=index // 5,
            callback=self._make_push_callback(category, index),
        )

    _build_category_button = renamed_from("build_category_button", since="4.0.0")

    def build_embed(self) -> discord.Embed:
        """Build the hub embed displayed alongside category buttons.

        Override to provide a summary card. Default returns a minimal
        embed titled "Menu". Return a ``discord.Embed``, a list of them, or
        ``None`` for none; anything else raises ``TypeError`` naming this hook.
        """
        return discord.Embed(title="Menu")

    def _build_category_buttons(self):
        """Create one button per category and add to the view."""
        for i, category in enumerate(self._categories):
            button = self.build_category_button(category, i)
            self._category_buttons.append(button)
            self.add_item(button)

    def build_ui(self):
        """Rebuild category buttons and embed for state-driven updates."""
        self.clear_items()
        self._category_buttons.clear()

        self._build_category_buttons()
        self._run_extras_hook("the category buttons")

        if self.auto_exit_button:
            self._add_auto_exit_button("menu_exit", row=4)
        self._menu_built_for = self._menu_inputs()

        # Restore the navigation back button if push() added one.
        self._restore_navigation_artifacts()
        self._note_drawn()

        return _as_embed_body(self.build_embed(), type(self).__name__, "build_embed")


# // ========================================( V2: MenuLayoutView )======================================== // #


class MenuLayoutView(_BaseMenuMixin, StatefulLayoutView):
    """Category-based navigation hub with push/pop drill-down for V2 layouts.

    The V2 equivalent of ``MenuView``. Each category generates an
    ``action_section()`` item with a description and inline push button.
    The pattern auto-generates the push callbacks, eliminating the
    repetitive ``go_*`` methods that every hub view would otherwise need.

    Category dict keys:
        label (str): Button label. Required.
        view (type): View class to push to. Required.
        emoji (str): Button emoji. Optional.
        description (str): Text displayed in the ``action_section``. Without
            one, the label renders as the section text. Optional.
        style (ButtonStyle): Per-category override. Falls back to
            ``menu_style``. Optional.
        rebuild (callable): Per-category rebuild callable passed to
            ``push(rebuild=...)``. It runs before the destination's own
            ``nav_rebuild``, and what its dict names wins. Without one, a
            destination naming no ``nav_rebuild`` falls back to
            ``lambda v: v.build_ui()``. Optional.

    Customization:
        Override ``menu_style`` to set the default button style for all
        category items. Override ``build_header()`` / ``build_footer()``
        to add components above or below the category list. An Exit
        button goes in an ActionRow at the bottom; set
        ``auto_exit_button = False`` to leave it out.

    Override hooks:
        ``on_category_selected(category, index, interaction)`` fires
        before the push; returning ``False`` keeps the menu and opens
        nothing.
        ``build_category_item(category, index)`` controls how a single
        category is rendered. Default creates an ``action_section()``.
    """

    _SYNC_HOOKS: ClassVar[tuple] = (
        "build_header",
        "build_footer",
        "build_category_item",
        "build_menu_card",
    )

    _category_render_hook: ClassVar[str] = "build_ui"
    nav_rebuild = staticmethod(lambda v: v.build_ui())

    def __init__(
        self,
        *args,
        categories: Optional[Iterable[Dict[str, Any]]] = None,
        **kwargs,
    ):
        given = categories
        categories = type(self)._categories_for(categories)
        self._validate_categories(categories)
        super().__init__(*args, **kwargs)
        self._keep_for_rebuild("categories", given, categories)

        self._categories: List[Dict[str, Any]] = categories
        self._build_ui_sync()
        # Stamped here as well as in build_ui(), which an override may replace.
        self._menu_built_for = self._menu_inputs()

    def build_header(self):
        """Return V2 components for the area above category items.

        Override to add a title card, summary, or status display.
        Returns a single V2 component, a list of them, or text, which
        shows as a ``TextDisplay``; the default renders no header.
        """
        return []

    def build_footer(self):
        """Return V2 components for the area below category items.

        Override to add notes, status text, or extra action buttons.
        Returns a single V2 component, a list of them, or text, which
        shows as a ``TextDisplay``; the default renders no footer.
        """
        return []

    def build_category_item(self, category: Dict[str, Any], index: int):
        """Build a single category's V2 action_section.

        Override to customize how individual categories are rendered.
        Must return a V2 component (typically an ``action_section()``).
        """
        # ``description`` is optional, but a Section needs non-empty text or
        # Discord rejects the whole message. Falling back to the label gives
        # the row a title line; the button beside it carries the same word.
        return action_section(
            category.get("description") or f"**{category['label']}**",
            label=category["label"],
            emoji=category.get("emoji"),
            callback=self._make_push_callback(category, index),
            style=category.get("style", self.menu_style),
        )

    _build_category_item = renamed_from("build_category_item", since="4.0.0")

    def build_menu_card(self, items):
        """Wrap the category action_section items in a V2 card.

        Override to customize the card's accent color or structure. The
        default builds a theme-managed ``card()``: the ambient theme
        context supplies the accent, and the render-time resolution
        keeps it aligned with the view's live theme.
        """
        return card(*items)

    _build_category_card = renamed_from("build_menu_card", since="4.0.0")

    def build_ui(self):
        """Rebuild the full component tree from header, categories, footer."""
        self.clear_items()

        owner = type(self).__name__
        for item in _as_frame_items(self.build_header(), owner, "build_header"):
            self.add_item(item)

        category_items = [
            self.build_category_item(cat, i) for i, cat in enumerate(self._categories)
        ]
        if category_items:
            self.add_item(self.build_menu_card(category_items))

        for item in _as_frame_items(self.build_footer(), owner, "build_footer"):
            self.add_item(item)

        if self.auto_exit_button:
            self.add_item(ActionRow(self._make_auto_exit_button("menu_exit")))
        self._menu_built_for = self._menu_inputs()

        # Restore the navigation back button if push() added one.
        self._restore_navigation_artifacts()
        self._note_drawn()

    def _capacity_fixes(self, item) -> list:
        # The base trims would drop each category's button (a Section's accessory).
        fixes = [
            "pass fewer categories (the default section takes three components each)",
            "group some under a category whose 'view' is another MenuLayoutView",
        ]
        if self.auto_exit_button:
            fixes.append("set auto_exit_button = False")
        return fixes
