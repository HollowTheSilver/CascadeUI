"""
V2 Dashboard -- CascadeUI V2 Layout Showcase
=============================================

A multi-tab dashboard demonstrating V2 layout capabilities that are
impossible with V1 embeds:

    - Multiple containers with different accent colors in one message
    - Sections with button accessories (text + action on the same line)
    - Tabbed navigation via ``TabLayoutView`` with customized tab styles
    - ``on_tab_switched`` hook for analytics on every tab change
    - Separators for visual hierarchy between content blocks
    - Module toggles held on the view, with live visual feedback
    - The V2 builder set on the Controls tab: ``tab_nav`` inner navigation,
      ``button_row`` with ``RowButton`` entries, ``toggle_button``,
      ``cycle_button``, and a ``choice_row`` dropdown placed inside a card
    - A Save button that keeps those preferences for the user's next
      dashboard with ``dispatch_scoped(..., scope="user")``
    - A ``Collapsible`` revealing a ``confirm_section`` for a reveal-on-click
      reset, re-rendering through the tab's own rebuild path when toggled
    - ``link_section`` for text paired with a link button (About tab)
    - Instance limit (one dashboard per user per guild)
    - ``@computed`` aggregate (``dashboard_total_visits``) read from the store

A V1 view shows one embed (one color) with buttons separated below.
A V2 view gives every content block its own color, its own inline
buttons, and its own visual identity -- all in a single message.

Commands:
    /v2dashboard   Open the dashboard

Usage:
    Load this cog in your bot. Requires: pip install pycascadeui discord.py

    Saved preferences outlast a restart once PersistenceMiddleware is
    installed; setup() at the end of this file shows how.
"""

# // ========================================( Modules )======================================== // #


import discord
from discord.ext import commands
from discord.ext.commands import Context
from discord.ui import ActionRow, TextDisplay

from cascadeui import (
    Collapsible,
    RowButton,
    TabLayoutView,
    access_slot,
    action_section,
    button_row,
    card,
    cascade_reducer,
    choice_row,
    computed,
    confirm_section,
    cycle_button,
    divider,
    gap,
    key_value,
    link_section,
    read_slot,
    tab_nav,
    toggle_button,
    toggle_section,
)

# Default module enablement, restored by the Modules tab's reset.
# Seven modules fit: with the reset open they reach the 40 components a message holds.
_MODULE_DEFAULTS = {
    "Moderation": True,
    "Logging": True,
    "Welcome Messages": False,
    "Auto-Role": False,
    "Leveling": True,
}

# What the Controls tab starts from, and what its Reset button returns to.
_PREF_DEFAULTS = {
    "notifications": True,
    "notif_types": ["Mentions", "DMs"],
    "refresh_interval": "30s",
    "theme_preset": "Default",
}

# Controls-tab option sets. The theme presets map a label to the accent
# color the Appearance card previews when that preset is picked.
_REFRESH_INTERVALS = ["15s", "30s", "60s"]
_NOTIF_TYPES = ["Mentions", "DMs", "Replies", "Reactions"]
_THEME_PRESETS = {
    "Default": discord.Color.blurple(),
    "Midnight": discord.Color.dark_blue(),
    "Ocean": discord.Color.teal(),
    "Forest": discord.Color.green(),
    "Sunset": discord.Color.orange(),
    "Rose": discord.Color.magenta(),
}


# // ========================================( Reducer + @computed )======================================== // #


@cascade_reducer("DASHBOARD_TAB_VISITED")
def _dashboard_tab_visited(action, state):
    """Track per-tab visit counts in the visiting guild's own bucket.

    The visits dict lives at
    ``state["application"]["dashboard"][guild_id]`` so the ``@computed``
    aggregate below has a stable read path. Held in application state
    rather than on the view, the count survives the panel being closed
    and reopened, which a per-view dict would not. Keying by guild matters
    here because the Overview card is headed with the current guild's name:
    an unpartitioned counter would show one server's tab clicks on
    every other server's dashboard.
    """
    guild_id = action["payload"]["guild_id"]
    visits = access_slot(state, "dashboard", guild_id, default_factory=dict)
    name = action["payload"]["tab_name"]
    visits[name] = visits.get(name, 0) + 1
    return state


@computed(selector=lambda state: read_slot(state, "dashboard", default={}))
def dashboard_total_visits(visits_by_guild):
    """Total tab visits per guild.

    Returns ``{guild_id: total}``. Selector returns the guild-keyed
    visits dict; the compute step sums each guild's tab counts. The
    cached result is reused until the selected dict compares unequal to
    the one it was computed from, so the sums only run when some
    guild's visit counts change.
    """
    return {guild_id: sum(tab_counts.values()) for guild_id, tab_counts in visits_by_guild.items()}


# // ========================================( Dashboard )======================================== // #


class DashboardView(TabLayoutView):
    """Multi-tab dashboard showcasing V2 layout features.

    Four tabs demonstrate different V2 component patterns:

        Overview  -- Multiple themed containers with section accessories
        Modules   -- Toggles held on the view + a Collapsible reset confirm
        Controls  -- The interactive builder set: tab_nav inner navigation,
                     button_row, toggle_button, cycle_button, and a
                     choice_row dropdown inside a card
        About     -- Rich text layout with separators, containers, and links
    """

    # // ----( Policies )---- // #
    owner_only = True
    instance_limit = 1
    instance_scope = "user_guild"
    instance_policy = "replace"
    replace_policy = "delete"
    exit_policy = "delete"
    timeout = 600.0
    auto_defer = True
    # The saved preferences are scoped data, so they are written to disk.
    persistent_slots = ("scoped",)
    # No one scope fits: module toggles live on the instance, tab visits go
    # through the custom reducer above, and Save names the user scope itself.
    state_scope = None

    # // ----( Tab styling )---- // #
    # Active tab uses success green, inactive tabs use secondary.
    active_tab_style = discord.ButtonStyle.success
    inactive_tab_style = discord.ButtonStyle.secondary

    def __init__(self, *args, **kwargs):
        # Module toggles are instance state. Visit counts live in the store so
        # the ``@computed`` aggregate above has a stable read path
        # (``dashboard_total_visits``).
        self._modules = dict(_MODULE_DEFAULTS)

        # Which inner sub-view of the Controls tab ``tab_nav`` shows.
        self._controls_view = "Preferences"

        # The Modules reset confirm hides behind a ``Collapsible`` (see
        # ``build_modules``); the trigger reveals a ``confirm_section`` inline.
        self._reset_zone = Collapsible(
            label="Reset Modules",
            expanded_label="Hide",
            style=discord.ButtonStyle.danger,
            reveal=self._reset_reveal,
            # ``summary`` flips the trigger into an in-card action_section: the
            # button sits beside this one-line summary instead of standing alone.
            summary="Return every module to its default.",
            key="reset",
        )

        tabs = {
            "\N{BAR CHART} Overview": self.build_overview,
            "\N{JIGSAW PUZZLE PIECE} Modules": self.build_modules,
            "\N{GEAR}\N{VARIATION SELECTOR-16} Controls": self.build_controls,
            "\N{INFORMATION SOURCE}\N{VARIATION SELECTOR-16} About": self.build_about,
        }
        super().__init__(*args, tabs=tabs, **kwargs)
        # The preferences this user last saved, over the defaults.
        self._prefs = {**_PREF_DEFAULTS, **self.user_scoped_state().get("dashboard_prefs", {})}

    # // ==================( Override hooks )================== // #

    async def on_tab_switched(self, index: int) -> None:
        """Dispatch a visit event for the newly active tab.

        ``TabLayoutView.on_tab_switched`` is a no-op by default; overriding
        it is the library-supported way to run analytics, audit logging,
        or async setup on every tab change without having to reimplement
        the tab-button wiring. Dispatching ``DASHBOARD_TAB_VISITED``
        routes through the reducer above and feeds the ``@computed``
        total that the Overview surfaces.
        """
        name = self.active_tab
        await self.dispatch("DASHBOARD_TAB_VISITED", {"tab_name": name, "guild_id": self.guild_id})

    # // ==================( Helpers )================== // #

    def _exit_row(self):
        """One ActionRow holding just a Close (Exit) button for each tab.

        ``make_nav_row(back=False)`` yields the standard Back+Exit footer
        with Back dropped (an exit-only row), so there is no ActionRow to
        hand-roll.
        """
        return self.make_nav_row(back=False, exit_label="Close")

    @property
    def _guild(self):
        """Resolve the guild from whichever context is available."""
        if self.interaction and self.interaction.guild:
            return self.interaction.guild
        if self.context and self.context.guild:
            return self.context.guild
        return None

    # // ==================( Overview Tab )================== // #

    async def build_overview(self):
        """Server stats with action buttons as section accessories.

        Demonstrates:
            - card() helper for titled containers
            - action_section() for text + button on one line
            - key_value() for formatted stats
            - gap() for invisible gaps between containers
            - @computed read via ``store.computed["dashboard_total_visits"]``
        """
        guild = self._guild
        name = discord.utils.escape_markdown(guild.name) if guild else "Unknown Server"
        members = guild.member_count if guild else "?"
        channels = len(guild.channels) if guild else "?"
        roles = len(guild.roles) if guild else "?"
        enabled = sum(1 for v in self._modules.values() if v)
        # ``store.computed[name]`` returns the cached value produced by
        # the ``@computed`` registration above. The sums recompute
        # only when some guild's visits change; subsequent tab renders
        # read the cached mapping. Both reads take this guild's own key
        # so a different server's tab clicks never show up here.
        visits = read_slot(self.state_store.state, "dashboard", self.guild_id, default={})
        total_visits = self.state_store.computed["dashboard_total_visits"].get(self.guild_id, 0)

        stats = card(
            f"## {name}",
            action_section(
                f"**Members:** {members}",
                label="Refresh",
                callback=self._refresh_overview,
                emoji="\N{ANTICLOCKWISE DOWNWARDS AND UPWARDS OPEN CIRCLE ARROWS}",
            ),
            divider(),
            key_value(
                {
                    "Channels": channels,
                    "Roles": roles,
                    "Active Modules": f"{enabled}/{len(self._modules)}",
                    "Tab visits (total)": total_visits or "_none yet_",
                    "Tab visits (per tab)": (
                        ", ".join(
                            f"{tab.split(' ', 1)[-1]} {count}" for tab, count in visits.items()
                        )
                        or "_none yet_"
                    ),
                }
            ),
            color=discord.Color.green(),
        )

        actions = card(
            "## Quick Actions",
            action_section(
                "View and manage active bot modules",
                label="Modules",
                callback=self._go_to_modules,
                style=discord.ButtonStyle.primary,
            ),
            color=discord.Color.blurple(),
        )

        return [stats, gap(), actions, self._exit_row()]

    async def _refresh_overview(self, interaction):
        """Refresh the overview tab to update live stats."""
        await self.redraw()

    async def _go_to_modules(self, interaction):
        """Switch to the Modules tab from the Overview quick action."""
        await self.show_tab("\N{JIGSAW PUZZLE PIECE} Modules")

    # // ==================( Modules Tab )================== // #

    async def build_modules(self):
        """Toggleable module list with visual on/off indicators.

        Demonstrates:
            - toggle_section() for enable/disable rows
            - Collapsible wrapping confirm_section() for a reveal-on-click
              danger action
            - Dynamic component tree rebuilt on each toggle
        """
        enabled = sum(1 for v in self._modules.values() if v)
        items: list = [TextDisplay(f"## Bot Modules\n{enabled} of {len(self._modules)} enabled")]

        for name, active in self._modules.items():
            emoji = "\N{WHITE HEAVY CHECK MARK}" if active else "\N{CROSS MARK}"
            items.append(
                toggle_section(
                    f"{emoji} **{name}**",
                    active=active,
                    on_toggle=self._make_toggle(name),
                )
            )

        # The reset action stays collapsed until the user opens it, so the
        # confirm/cancel row only spends component budget when needed.
        reset = card(
            "## Maintenance",
            *self._reset_zone.render(self),
            color=discord.Color.dark_red(),
        )
        return [card(*items, color=discord.Color.purple()), gap(), reset, self._exit_row()]

    def _make_toggle(self, module_name):
        """Create a toggle callback for a specific module."""

        # The second parameter is the state the click asks for, the flip of
        # what the user saw, so the callback stores it rather than flipping
        # whatever the state holds now.
        async def callback(interaction, active):
            self._modules[module_name] = active
            await self.redraw()

        return callback

    def _reset_reveal(self):
        """Build the confirm prompt the reset Collapsible reveals when open."""
        return confirm_section(
            "Are you sure?",
            on_confirm=self._on_reset_modules,
            on_cancel=self._on_cancel_reset,
            confirm_label="Reset",
            cancel_label="Keep",
            confirm_emoji=None,
            cancel_emoji=None,
            # Confirm is green by default, which suits an answer that adds
            # something. Reset throws settings away, so it is red.
            confirm_style=discord.ButtonStyle.danger,
        )

    async def _on_reset_modules(self, interaction):
        self._modules = dict(_MODULE_DEFAULTS)
        self._reset_zone.collapse()
        await self.redraw()

    async def _on_cancel_reset(self, interaction):
        self._reset_zone.collapse()
        await self.redraw()

    # // ==================( Controls Tab )================== // #

    async def build_controls(self):
        """Interactive controls demonstrating the builder set.

        Demonstrates:
            - tab_nav() for lightweight inner sub-navigation (Preferences /
              Appearance) without a second TabLayoutView
            - button_row() with RowButton entries, toggle_button(),
              cycle_button(), and a
              choice_row(multi=True) toggle group on Preferences
            - choice_row() as a single-select dropdown inside a card on Appearance
        """
        # tab_nav is the lighter alternative to TabLayoutView: tab-styled
        # buttons the view switches in its own callback, with no async tab
        # builders or on_tab_switched lifecycle. Here it splits one tab into
        # two sub-views.
        nav = tab_nav(
            {"Preferences": self._show_prefs, "Appearance": self._show_appearance},
            active=self._controls_view,
        )
        body = (
            self._controls_prefs()
            if self._controls_view == "Preferences"
            else self._controls_appearance()
        )
        return [nav, *body, self._exit_row()]

    def _controls_prefs(self):
        return [
            card(
                "## Preferences",
                key_value(
                    {
                        "Notifications": "On" if self._prefs["notifications"] else "Off",
                        "Refresh interval": self._prefs["refresh_interval"],
                    }
                ),
                # A standalone toggle and a value-cycler share one ActionRow.
                # Both are rebuilt each render, so each takes the value the
                # view stores rather than going back to its first.
                ActionRow(
                    toggle_button(
                        active=self._prefs["notifications"],
                        on_toggle=self._on_notifications,
                        labels=("Notifications On", "Notifications Off"),
                    ),
                    cycle_button(
                        values=_REFRESH_INTERVALS,
                        selected=self._prefs["refresh_interval"],
                        on_change=self._on_interval,
                        emoji="\N{ANTICLOCKWISE DOWNWARDS AND UPWARDS OPEN CIRCLE ARROWS}",
                    ),
                ),
                # choice_row(multi=True) renders one toggle button per type
                # (4 <= the 5-button threshold).
                TextDisplay("Notify me about:"),
                choice_row(
                    {t: t for t in _NOTIF_TYPES},
                    selected=self._prefs["notif_types"],
                    on_select=self._on_notif_types,
                    multi=True,
                ),
                divider(),
                # button_row turns entries into one ActionRow. A RowButton
                # entry sets its own style or emoji; the row's style covers
                # the rest.
                button_row(
                    [
                        RowButton("Save", self._on_save, style=discord.ButtonStyle.primary),
                        RowButton(
                            "Reset",
                            self._on_reset_prefs,
                            emoji="\N{LEFTWARDS ARROW WITH HOOK}",
                        ),
                    ],
                    style=discord.ButtonStyle.secondary,
                ),
                color=discord.Color.blurple(),
            )
        ]

    def _controls_appearance(self):
        # Six theme presets render choice_row as a dropdown -- placed inside
        # the card, not stranded below it. Picking one recolors this card.
        return [
            card(
                "## Appearance",
                TextDisplay("Theme preset:"),
                choice_row(
                    {name: name for name in _THEME_PRESETS},
                    selected=self._prefs["theme_preset"],
                    on_select=self._on_theme,
                ),
                color=_THEME_PRESETS[self._prefs["theme_preset"]],
            )
        ]

    async def _show_prefs(self, interaction):
        self._controls_view = "Preferences"
        await self.redraw()

    async def _show_appearance(self, interaction):
        self._controls_view = "Appearance"
        await self.redraw()

    async def _on_notifications(self, interaction, active):
        self._prefs["notifications"] = active
        await self.redraw()

    async def _on_notif_types(self, interaction, values):
        # multi=True hands on_select the full selected list, not one value.
        self._prefs["notif_types"] = values
        await self.redraw()

    async def _on_interval(self, interaction, value):
        self._prefs["refresh_interval"] = value
        await self.redraw()

    async def _on_theme(self, interaction, value):
        self._prefs["theme_preset"] = value
        await self.redraw()

    async def _on_save(self, interaction):
        # Kept under the user's own scope, so the next /v2dashboard opens with them.
        await self.dispatch_scoped({"dashboard_prefs": dict(self._prefs)}, scope="user")
        await self.respond(interaction, "Preferences saved.", ephemeral=True)

    async def _on_reset_prefs(self, interaction):
        self._prefs = dict(_PREF_DEFAULTS)
        await self.redraw()

    # // ==================( About Tab )================== // #

    async def build_about(self):
        """Rich text layout demonstrating V2 visual features.

        Demonstrates:
            - card() with long-form markdown content
            - link_section() for text paired with a link button
            - gap() for invisible gaps between containers
            - Subheading text via Discord's -# markdown
        """
        info = card(
            "## About This Dashboard",
            TextDisplay(
                "This dashboard demonstrates **V2 Components**, Discord's "
                "layout system for rich, structured messages.\n\n"
                "### What's different from V1?\n"
                "- **Multiple colored containers** in one message\n"
                "- **Sections** with action buttons on the same line as text\n"
                "- **Separators** for clean visual hierarchy\n"
                "- **Buttons inside containers**, not floating below"
            ),
            color=discord.Color.gold(),
        )

        tech = card(
            "## Built With",
            TextDisplay(
                "**CascadeUI** - Stateful Discord UI framework\n"
                "**discord.py 2.7+** - V2 component support\n\n"
                "-# TabLayoutView \N{BULLET} Section \N{BULLET} Container \N{BULLET} StatefulButton"
            ),
            color=discord.Color.dark_grey(),
        )

        # link_section pairs text with a link button (no callback -- the
        # platform handles navigation). Link buttons are Section
        # accessories, so they cost no ActionRow budget.
        links = card(
            "## Resources",
            link_section(
                "Browse the full guide and API reference.",
                label="Docs",
                url="https://hollowthesilver.github.io/CascadeUI/",
            ),
            link_section(
                "Read Discord's V2 component reference.",
                label="Components",
                url="https://discord.com/developers/docs/components/reference",
            ),
            color=discord.Color.blurple(),
        )

        return [info, gap(), tech, gap(), links, self._exit_row()]


# // ========================================( Cog )======================================== // #


class V2DashboardExample(commands.Cog, name="v2_dashboard_example"):
    """V2 dashboard showcasing multi-container layouts and sections."""

    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.hybrid_command(
        name="v2dashboard",
        description="Open a V2 dashboard with tabs, sections, and themed containers.",
    )
    @commands.guild_only()
    async def v2dashboard(self, context: Context) -> None:
        """Open a multi-tab V2 dashboard.

        Four tabs demonstrate layout patterns that are impossible in V1:
        multiple colored containers, sections with inline action buttons,
        and state-driven toggles -- all in one message.
        """
        # instance_policy = "replace" closes this user's previous dashboard
        # in the server (replace_policy = "delete" removes its message).
        view = DashboardView(context=context)
        await view.send()


async def setup(bot) -> None:
    # Saves the preferences to disk. Install it from your bot's setup_hook::
    #
    #     from cascadeui import PersistenceMiddleware, SQLiteBackend, setup_middleware
    #     await setup_middleware(
    #         PersistenceMiddleware(backend=SQLiteBackend("cascadeui.db"), bot=self),
    #     )
    await bot.add_cog(V2DashboardExample(bot=bot))
