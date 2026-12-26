# // ========================================( Modules )======================================== // #


import functools
import hashlib
import inspect
import io
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands
from discord.ext.commands import Context
from discord.ui import ActionRow, TextDisplay

from .components.base import StatefulButton, StatefulSelect
from .components.patterns import action_section, alert, card, divider, gap, key_value
from .persistence.config import NAMESPACE_APPLICATION, NAMESPACE_REGISTRY
from .state.computed import _SENTINEL as _SENTINEL_COMPUTED
from .state.computed import ComputedValue, computed
from .state.singleton import get_store
from .state.store import StateStore
from .utils.coercion import coerce_snowflake_id
from .utils.guards import _OPTION_TEXT_MAX_CHARS
from .utils.overrides import check_private_names
from .views.patterns import TabLayoutView

logger = logging.getLogger(__name__)


# Display cap shared by the list commands (``views``, ``sessions``).
_LIST_DISPLAY_CAP = 15
# How much of one value a command's reply shows, and of a reply in all: Discord
# refuses a message past 2,000 characters.
_VALUE_SHOWN_MAX_CHARS = 100
_REPLY_MAX_CHARS = 1900

# The Config tab's name for each persistence namespace, which the manager keys by table.
_NAMESPACE_LABELS = {NAMESPACE_REGISTRY: "Registry", NAMESPACE_APPLICATION: "Application"}


# // ========================================( Store Internals )======================================== // #
#
# The inspector reads store internals user code never should. The helpers
# below hold the reads several tabs share; the rest read the store directly.


def _middle_and_high(values) -> tuple:
    """The p50 and p95 of ``values``, as the summary line reads them."""
    ordered = sorted(values)
    last = len(ordered) - 1
    return ordered[len(ordered) // 2], ordered[min(last, int(len(ordered) * 0.95))]


def _shortened(value, most: int) -> str:
    """``value``'s repr, cut to ``most`` characters."""
    text = repr(value)
    return text if len(text) <= most else f"{text[: most - 1]}\N{HORIZONTAL ELLIPSIS}"


def _live_views(store) -> dict:
    """The registered views still subscribed.

    A view whose teardown unsubscribed it but could not remove it from the
    state stays registered; it answers nothing, so it is listed and cleaned
    up as a ghost.
    """
    return {
        view_id: view
        for view_id, view in store.get_active_views().items()
        if view_id in store._view_subscriptions
    }


async def _cleanup_ghost_view(store, view_id: str) -> None:
    """Drop a ghost view (state row with no live instance) from the store.

    Removes the subscriber slot, then tears the view down through the atomic
    ``_destroy_view`` seam: VIEW_DESTROYED trims ``state["views"][view_id]``
    and session membership, and the active-registry entry is cleared only
    after state confirms the removal. Used when an instance dies without
    routing through ``exit()`` -- the state row outlives the object and only
    the inspector can clean it.
    """
    store._unsubscribe(view_id)
    await store._destroy_view(view_id)


def _pick_value(target_id: str) -> str:
    """A select option value naming ``target_id`` within Discord's 100-character cap.

    A digest of the id, never a position: the inspector re-renders as views
    come and go under fixed select ids, so a pick made on an earlier render
    reaches the current one and must still name what it named there.
    """
    return hashlib.blake2b(target_id.encode(), digest_size=8).hexdigest()


def _scope_kind(key: Any) -> str:
    """The scope a scoped-bucket key was built for.

    Returns ``other`` for a shape ``StateStore.scope_key()`` never builds,
    a key that is not text included.
    """
    if not isinstance(key, str):
        return "other"
    if key == "global":
        return "global"
    kind, _, rest = key.partition(":")
    parts = rest.split(":")
    if (kind in ("user", "guild") and len(parts) == 1) or (
        kind == "user_guild" and len(parts) == 2
    ):
        return kind
    return "other"


def _middleware_name(middleware) -> str:
    """A middleware's name: its function's for a function, method, or partial, else its class's."""
    target = middleware.func if isinstance(middleware, functools.partial) else middleware
    if inspect.isroutine(target):
        return getattr(target, "__name__", None) or "anonymous"
    return type(target).__name__


def _overall(stats: dict) -> str:
    """The report line summing up one kind of timing."""
    return (
        f"**Overall:** n={stats['count']}, min={stats['min']:.2f}, "
        f"p50={stats['p50']:.2f}, p95={stats['p95']:.2f}, max={stats['max']:.2f}"
    )


def _literal(name) -> str:
    """A name the bot chose, escaped so Discord shows it as written (unescaped, ``__main__`` is an underlined "main")."""
    return discord.utils.escape_markdown(str(name))


# // ========================================( Computed Aggregations )======================================== // #
#
# Aggregates of the state tree, as @computed registrations. Store runtime
# (registry, subscribers, middleware) is not state, so the Config tab reads it
# inline. Readers subtract the inspector's own view and session themselves.


@computed(selector=lambda s: len(s.get("views", {})))
def cascadeui_total_views(count: int) -> int:
    """Total registered views in the state tree (including the inspector itself)."""
    return count


@computed(selector=lambda s: len(s.get("sessions", {})))
def cascadeui_total_sessions(count: int) -> int:
    """Total sessions in the state tree (including the inspector's own session)."""
    return count


@computed(selector=lambda s: tuple(sorted(s.get("application", {}).keys())))
def cascadeui_application_keys(keys: tuple) -> list:
    """Sorted list of top-level keys inside ``state["application"]``."""
    return list(keys)


def _state_size_bytes(state: Any) -> int:
    """UTF-8 byte length of ``state`` written as JSON.

    ``default=str`` reaches values only, and the state can hold keys JSON
    refuses (an undo step files session data under a ``_SessionData``, a
    slot can be keyed by a tuple), so a refused write is retried with every
    such key as its text.
    """
    try:
        text = json.dumps(state, default=str)
    except TypeError:
        text = json.dumps(_with_text_keys(state), default=str)
    return len(text.encode())


def _with_text_keys(value: Any) -> Any:
    """A copy of ``value`` whose dict keys JSON cannot write are their text."""
    if isinstance(value, dict):
        return {
            (key if key is None or isinstance(key, (str, int, float)) else str(key)): (
                _with_text_keys(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_with_text_keys(item) for item in value]
    return value


@computed(selector=lambda s: s)
def cascadeui_state_size_bytes(state: dict) -> int:
    """UTF-8 byte length of the JSON-serialized state tree."""
    return _state_size_bytes(state)


# // ========================================( Inspector )======================================== // #


class InspectorView(TabLayoutView):
    """V2 state inspector for browsing the CascadeUI state store.

    Built on TabLayoutView so the inspector exercises the library's own
    V2 component system. Self-filters its own view and session from
    displayed data to avoid observer-effect noise in the inspection output.

    Tabs:
        Overview     -- State tree summary with key counts and size
        Views        -- Active view instances with exit controls
        Sessions     -- Active sessions with clear controls
        History      -- Recent action dispatch log
        Performance  -- Profiling samples, percentiles, and an export
        Config       -- Reducers, middleware, hooks, persistence status

    ``scope_guild_id`` (a guild id or a ``Guild``) shows only that guild's
    views and sessions; left out, every guild's.
    """

    instance_limit = 1
    instance_scope = "user_guild"
    instance_policy = "replace"
    # The navigation families fire on every push and pop, even one whose batch
    # leaves the view count unchanged; VIEW_UPDATED keeps the Channel / Msg
    # fields live; the session families catch membership changes with no VIEW_*.
    subscribed_actions = {
        "VIEW_CREATED",
        "VIEW_UPDATED",
        "VIEW_DESTROYED",
        "NAVIGATION_PUSH",
        "NAVIGATION_POP",
        "NAVIGATION_REPLACE",
        "SESSION_CREATED",
        "SESSION_UPDATED",
    }
    # Overview is the inspector's home tab; pin it alone on row 1 so the
    # remaining five tabs share row 2 in scan order rather than inheriting
    # the default "fill" split (5 on row 1, 1 on row 2) which isolates the
    # least interesting tab on its own line.
    tab_overflow_policy = "pin_first"

    def state_selector(self, state):
        """Return frozensets of filtered view/session signatures.

        Identity tuple, not counts. A counts-based selector short-circuits
        during push/pop batches where one view births and another dies in
        the same synthetic BATCH_COMPLETE action -- the before/after count
        is identical but the ID set changed. Frozensets expose the identity
        diff and drive ``on_state_changed`` through the _notify_subscribers
        selector gate.

        Each view's tuple bundles ``(view_id, message_id, channel_id)`` so
        ``VIEW_UPDATED`` writes from the ``_message`` / ``_update_message_state``
        contract change the selector signature even when the view set is
        otherwise stable. Without those fields the gate equality-skips the
        notification and the Views tab's Channel / Msg columns stay null
        until the user manually refreshes.
        """
        # Filter to the same rows the Views / Sessions tabs display (exclude
        # every inspector, honor the guild scope) so a guild-scoped inspector
        # does not rebuild on out-of-scope cross-guild activity.
        views = frozenset(
            (k, v.get("message_id"), v.get("channel_id"))
            for k, v in state.get("views", {}).items()
            if k != self.id
            and v.get("type") != "InspectorView"
            and self._in_scope(v.get("guild_id"))
        )
        view_rows = state.get("views", {})
        inspector_sessions = {
            v.get("session_id") for v in view_rows.values() if v.get("type") == "InspectorView"
        }
        inspector_sessions.add(self.session_id)
        # The Sessions tab shows how many views a session holds and its data's keys.
        sessions = frozenset(
            (k, len(v.get("members") or ()), frozenset(map(str, v.get("shared_data") or ())))
            for k, v in state.get("sessions", {}).items()
            if k not in inspector_sessions and self._in_scope(v.get("guild_id"))
        )
        return (views, sessions)

    def __init__(self, *args, scope_guild_id=None, **kwargs):
        # scope_guild_id: a guild id or a Guild restricts the Views / Sessions
        # tabs to that guild; None shows every guild. The /cascadeui inspect
        # command defaults this to the executing guild.
        self._scope_guild_id = coerce_snowflake_id(scope_guild_id)
        tabs = {
            "\U0001f4ca Overview": self.build_overview,
            "\U0001f441\ufe0f Views": self.build_views,
            "\U0001f4c2 Sessions": self.build_sessions,
            "\U0001f4dc History": self.build_history,
            "\u26a1 Performance": self.build_performance,
            "\u2699\ufe0f Config": self.build_config,
        }
        super().__init__(*args, tabs=tabs, **kwargs)

    # // ==================( Filtering )================== // #

    def _in_scope(self, guild_id) -> bool:
        """Whether a row's guild belongs to the inspector's scope.

        A ``None`` scope is global -- every guild passes. A guildless row
        (DM-originated, ``guild_id`` is ``None``) only passes the global scope.
        """
        return self._scope_guild_id is None or guild_id == self._scope_guild_id

    def _filtered_views(self):
        """State views, excluding every inspector and rows outside the scope.

        Filtering by ``type`` rather than ``self.id`` drops other inspectors
        open in other guilds too, not just this one -- they are observer-effect
        noise wherever they appear.
        """
        views = self.state_store.state.get("views", {})
        return {
            k: v
            for k, v in views.items()
            if k != self.id
            and v.get("type") != "InspectorView"
            and self._in_scope(v.get("guild_id"))
        }

    def _filtered_sessions(self):
        """State sessions, excluding inspector sessions and out-of-scope guilds."""
        views = self.state_store.state.get("views", {})
        # Drop this inspector's own session plus any session whose view is
        # another inspector. self.session_id covers the common case where the
        # inspector's own view row is not present in the probed state.
        inspector_sessions = {
            v.get("session_id") for v in views.values() if v.get("type") == "InspectorView"
        }
        inspector_sessions.add(self.session_id)
        sessions = self.state_store.state.get("sessions", {})
        return {
            k: v
            for k, v in sessions.items()
            if k not in inspector_sessions and self._in_scope(v.get("guild_id"))
        }

    def _filtered_history(self):
        """Action history less this inspector's own: what it sent, and the records that opened it.

        A view's registration dispatches its SESSION_CREATED and VIEW_CREATED with no source, so
        those are matched by the view or session their payload names.
        """

        def own(action):
            if action.get("source") == self.id:
                return True
            payload = action.get("payload")
            if not isinstance(payload, dict):
                return False
            return payload.get("view_id") == self.id or payload.get("session_id") == self.session_id

        return [a for a in self.state_store.history if not own(a)]

    def _filtered_active_views(self):
        """Return active view instances excluding the inspector itself."""
        return {k: v for k, v in _live_views(self.state_store).items() if k != self.id}

    def _filtered_components(self):
        """Return component entries excluding the inspector's own interactions."""
        components = self.state_store.state.get("components", {})
        return {k: v for k, v in components.items() if v.get("view_id") != self.id}

    def _filtered_modals(self):
        """Return modal entries excluding the inspector's own view."""
        modals = self.state_store.state.get("modals", {})
        return {k: v for k, v in modals.items() if k != self.id}

    # // ==================( Helpers )================== // #

    def _exit_row(self):
        """Build an exit button ActionRow for the bottom of each tab."""
        return ActionRow(self.make_exit_button(label="Close", emoji="\u274c"))

    async def _on_refresh_click(self, interaction):
        # No pre-defer, which would cost the one-request fast path; the action
        # buttons and select handlers below ack first with safe_defer.
        await self.redraw()

    @staticmethod
    def _truncate(items, max_len=200):
        """Join items as comma-separated string, truncating if too long."""
        if not items:
            return "None"
        # Measured unescaped: the length is what the card shows.
        text = ", ".join(str(i) for i in items)
        if len(text) <= max_len:
            return _literal(text)
        # Find the last complete item that fits
        truncated = text[:max_len].rsplit(", ", 1)[0]
        shown = truncated.count(",") + 1
        remaining = len(items) - shown
        return f"{_literal(truncated)}, ... +{remaining} more"

    def _format_timestamp(self, timestamp):
        """Extract HH:MM:SS from an ISO timestamp string."""
        if not timestamp or timestamp == "N/A":
            return "N/A"
        if len(timestamp) > 19:
            return timestamp[11:19]
        if len(timestamp) > 11:
            return timestamp[11:]
        return timestamp

    def _shown_time(self, timestamp):
        """An ISO time as Discord's timestamp markup, which each viewer sees in their own zone.

        The store writes UTC, so a time with no zone is read as UTC; one that does not parse is
        shown as written.
        """
        try:
            moment = datetime.fromisoformat(timestamp)
        except (TypeError, ValueError):
            return self._format_timestamp(timestamp)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return discord.utils.format_dt(moment, "T")

    # // ==================( Overview Tab )================== // #

    async def build_overview(self):
        """State tree summary with key counts and estimated size."""
        store = self.state_store
        components = self._filtered_components()
        modals = self._filtered_modals()

        # Scoped counts come from the filtered helpers so the Overview agrees
        # with the Views / Sessions tabs -- both exclude inspectors and honor
        # the guild scope.
        view_count = len(self._filtered_views())
        session_count = len(self._filtered_sessions())

        scope_label = (
            f"Guild `{self._scope_guild_id}`"
            if self._scope_guild_id is not None
            else "Global (all guilds)"
        )
        stats = {
            "Scope": scope_label,
            "Views": view_count,
            "Sessions": session_count,
            "Components (all guilds)": len(components),
        }
        if modals:
            stats["Modals"] = len(modals)
        if self._scope_guild_id is not None:
            # All-guilds totals from the @computed aggregates. TabLayoutView.send()
            # builds this tab before VIEW_CREATED / SESSION_CREATED dispatch, so
            # the inspector's own ids may not be in state yet -- probe membership
            # to subtract its own contribution only once registered.
            views_state = store.state.get("views", {})
            sessions_state = store.state.get("sessions", {})
            self_view = 1 if self.id in views_state else 0
            self_session = 1 if self.session_id in sessions_state else 0
            stats["Views (all guilds)"] = max(
                0, store.computed["cascadeui_total_views"] - self_view
            )
            stats["Sessions (all guilds)"] = max(
                0, store.computed["cascadeui_total_sessions"] - self_session
            )

        overview = card(
            "## State Inspector",
            action_section(
                "Snapshot of the CascadeUI state store",
                label="Refresh",
                callback=self._on_refresh_click,
                emoji="\U0001f504",
            ),
            divider(),
            key_value(stats),
            color=discord.Color.blurple(),
        )

        # Application state summary
        app_keys = store.computed["cascadeui_application_keys"]
        history = self._filtered_history()
        size_kb = store.computed["cascadeui_state_size_bytes"] / 1024

        app_info = {
            "App Keys": self._truncate(app_keys) if app_keys else "(empty)",
            "State Size": f"{size_kb:.1f} KB",
            "History Buffer": f"{len(history)}/{store.history_limit}",
        }

        app_card = card(
            "## Application State",
            key_value(app_info),
            color=discord.Color.dark_grey(),
        )

        # Action buttons -- only show purge when non-inspector entries exist
        actions = []
        if components or modals:
            actions.append(
                StatefulButton(
                    label=f"Purge Stale ({len(components) + len(modals)})",
                    style=discord.ButtonStyle.danger,
                    emoji="\U0001f5d1\ufe0f",
                    callback=self._purge_stale,
                )
            )
        if getattr(self.state_store, "persistence_manager", None) is not None:
            actions.append(
                StatefulButton(
                    label="Flush to Disk",
                    style=discord.ButtonStyle.primary,
                    emoji="\U0001f4be",
                    callback=self._flush_to_disk,
                )
            )
        if history:
            actions.append(
                StatefulButton(
                    label="Clear History",
                    style=discord.ButtonStyle.secondary,
                    emoji="\U0001f9f9",
                    callback=self._clear_history,
                )
            )

        items = [overview, gap(), app_card]
        if actions:
            actions.append(self.make_exit_button(label="Close", emoji="\u274c"))
            items.append(ActionRow(*actions))
        else:
            items.append(self._exit_row())
        return items

    async def _purge_stale(self, interaction):
        """Drop orphaned component and modal entries from the state tree.

        Routes through the INSPECTOR_PURGED_STALE reducer instead of
        mutating ``state["components"]`` and ``state["modals"]`` in place.
        The reducer keeps the inspector's own entries (tab-button
        COMPONENT_INTERACTION rows that are expected while the inspector
        is alive) and drops every other entry, mirroring the read-side
        ``_filtered_components`` / ``_filtered_modals`` filters above.
        """
        await self.safe_defer(interaction)
        await self.dispatch("INSPECTOR_PURGED_STALE", {"inspector_id": self.id})
        await self.redraw()

    async def _flush_to_disk(self, interaction):
        """Force an immediate persistence write."""
        await self.safe_defer(interaction)
        manager = getattr(self.state_store, "persistence_manager", None)
        if manager is not None:
            await manager.flush_all()
            logger.info("Inspector: forced persistence flush")
        await self.redraw()

    async def _clear_history(self, interaction):
        """Clear the action history buffer."""
        # No pre-defer (light callback; see _on_refresh_click).
        self.state_store.history.clear()
        logger.info("Inspector: cleared action history")
        await self.redraw()

    # // ==================( Views Tab )================== // #

    async def build_views(self):
        """Active view instances with exit controls."""
        views = self._filtered_views()
        active = self._filtered_active_views()

        if not views:
            empty = alert("No active views", level="info")
            return [empty, self._exit_row()]

        # Build markdown block for view entries
        lines = []
        shown = list(views.items())[:8]
        for view_id, view_data in shown:
            short_id = view_id[:8] + "..."
            view_type = view_data.get("type", "Unknown")
            user_id = view_data.get("user_id", "N/A")
            channel_id = view_data.get("channel_id", "N/A")
            msg_id = view_data.get("message_id", "N/A")
            is_live = "\U0001f7e2" if view_id in active else "\U0001f534"
            lines.append(f"{is_live} **{_literal(view_type)}** (`{short_id}`)")
            lines.append(f"-# User: {user_id} | Channel: {channel_id} | Msg: {msg_id}")

        if len(views) > 8:
            lines.append(f"\n-# ...showing first 8 of {len(views)}")

        views_card = card(
            "## Active Views",
            TextDisplay(f"{len(views)} view(s) registered"),
            divider(),
            TextDisplay("\n".join(lines)),
            color=discord.Color.green(),
        )

        # Registry stats: the store's own counts, which no guild scope narrows.
        sub_count = len(self.state_store.subscribers) - 1  # Exclude self
        instance_index = self.state_store._instance_index
        registry = card(
            "## View Registry" if self._scope_guild_id is None else "## View Registry (all guilds)",
            key_value(
                {
                    "Active Instances": len(active),
                    "Instance Index Entries": len(instance_index),
                    "Subscribers": sub_count,
                }
            ),
            color=discord.Color.dark_grey(),
        )

        # View select menu for targeted exit. Every view in scope is
        # resolvable, not only the ones listed, since one listed on the render
        # the pick came from may have moved out of the list.
        self._view_picks: dict[str, str] = {_pick_value(v): v for v in views if v}
        options = []
        for view_id, view_data in shown:
            if not view_id:
                continue
            view_type = view_data.get("type", "Unknown")
            short_id = view_id[:8]
            is_live = view_id in active
            label = f"{view_type} ({short_id}...)"
            desc = "Live instance" if is_live else "Ghost (state only)"
            options.append(
                discord.SelectOption(label=label, value=_pick_value(view_id), description=desc)
            )

        select = StatefulSelect(
            placeholder="Select a view to exit...",
            options=options,
            custom_id="inspector_view_select",
            callback=self._on_view_selected,
        )

        # Action row with bulk controls
        actions = [
            StatefulButton(
                label="Exit Selected",
                style=discord.ButtonStyle.danger,
                emoji="\u23cf\ufe0f",
                callback=self._exit_selected_view,
            ),
            StatefulButton(
                label=f"Exit All ({len(views)})",
                style=discord.ButtonStyle.danger,
                emoji="\u26a0\ufe0f",
                callback=self._exit_all_views,
            ),
            self.make_exit_button(label="Close", emoji="\u274c"),
        ]

        return [
            views_card,
            gap(),
            registry,
            ActionRow(select),
            ActionRow(*actions),
        ]

    async def _on_view_selected(self, interaction):
        """Store the selected view ID for the Exit Selected button."""
        raw = interaction.data.get("values", [None])[0]
        picks = getattr(self, "_view_picks", {})
        self._selected_view_id = picks.get(raw) if raw is not None else None
        await self.safe_defer(interaction)

    async def _exit_selected_view(self, interaction):
        """Exit the view chosen in the select menu."""
        await self.safe_defer(interaction)
        view_id = getattr(self, "_selected_view_id", None)
        if not view_id:
            return await self.redraw()

        active = self._filtered_active_views()
        if view_id in active:
            try:
                await active[view_id]._exit_or_successor()
                logger.info(f"Inspector: exited live view {view_id[:8]}...")
            except Exception as e:
                logger.warning(f"Inspector: exit failed for {view_id[:8]}...: {e}")
        else:
            await _cleanup_ghost_view(self.state_store, view_id)
            logger.info(f"Inspector: cleaned ghost view {view_id[:8]}...")

        self._selected_view_id = None
        await self.redraw()

    async def _exit_all_views(self, interaction):
        """Exit the views the tab lists: those in scope, no inspector among them."""
        await self.safe_defer(interaction)
        active = self._filtered_active_views()
        views = self._filtered_views()
        exited = 0

        # Exit live instances first
        for view_id, view in list(active.items()):
            if view_id not in views:
                continue
            # One view's exit cascades to the children attached to it, so a
            # snapshot taken before the first exit can name a view that is
            # already gone by the time the loop reaches it, or one whose
            # place a push or pop has passed on. Both are resolved here.
            try:
                if await view._exit_or_successor():
                    exited += 1
            except Exception as e:
                logger.warning(f"Inspector: exit failed for {view_id[:8]}...: {e}")

        # Clean ghost entries (state but no live instance)
        for view_id in list(views.keys()):
            if view_id not in active:
                await _cleanup_ghost_view(self.state_store, view_id)
                exited += 1

        logger.info(f"Inspector: exited {exited} view(s)")
        await self.redraw()

    # // ==================( Sessions Tab )================== // #

    async def build_sessions(self):
        """Active sessions with member counts, shared keys, and clear controls."""
        sessions = self._filtered_sessions()

        if not sessions:
            empty = alert("No active sessions", level="info")
            return [empty, self._exit_row()]

        lines = []
        shown = list(sessions.items())[:6]
        for session_id, session_data in shown:
            member_count = len(session_data.get("members", []))
            created = self._shown_time(session_data.get("created_at", "N/A"))
            shared_keys = list(session_data.get("shared_data", {}).keys())

            lines.append(f"**{_literal(session_id)}**")
            detail = f"-# Members: {member_count} | Created: {created}"
            lines.append(detail)
            if shared_keys:
                lines.append(f"-# Shared Keys: {', '.join(_literal(k) for k in shared_keys[:5])}")
            lines.append("")  # Blank line between entries

        if len(sessions) > 6:
            lines.append(f"-# ...showing first 6 of {len(sessions)}")

        sessions_card = card(
            "## Active Sessions",
            TextDisplay(f"{len(sessions)} session(s)"),
            divider(),
            TextDisplay("\n".join(lines).rstrip()),
            color=discord.Color.gold(),
        )

        # Session ids routinely pass Discord's 100-character option value cap,
        # so the options carry a digest of each id; every session in scope
        # resolves, as for the views.
        self._session_picks: dict[str, str] = {_pick_value(s): s for s in sessions if s}
        options = []
        for session_id, session_data in shown:
            if not session_id:
                continue
            member_count = len(session_data.get("members", []))
            label = session_id[:_OPTION_TEXT_MAX_CHARS]
            options.append(
                discord.SelectOption(
                    label=label,
                    value=_pick_value(session_id),
                    description=f"{member_count} member(s)",
                )
            )

        select = StatefulSelect(
            placeholder="Select a session to clear...",
            options=options,
            custom_id="inspector_session_select",
            callback=self._on_session_selected,
        )

        actions = [
            StatefulButton(
                label="Clear Selected",
                style=discord.ButtonStyle.danger,
                emoji="\U0001f5d1\ufe0f",
                callback=self._clear_selected_session,
            ),
            self.make_exit_button(label="Close", emoji="\u274c"),
        ]

        return [sessions_card, ActionRow(select), ActionRow(*actions)]

    async def _on_session_selected(self, interaction):
        """Store the selected session ID for the Clear Selected button."""
        raw = interaction.data.get("values", [None])[0]
        picks = getattr(self, "_session_picks", {})
        self._selected_session_id = picks.get(raw) if raw is not None else None
        await self.safe_defer(interaction)

    async def _clear_selected_session(self, interaction):
        """Exit all views in the selected session and remove the session."""
        await self.safe_defer(interaction)
        session_id = getattr(self, "_selected_session_id", None)
        if not session_id:
            return await self.redraw()

        sessions = self._filtered_sessions()
        session_data = sessions.get(session_id)
        if not session_data:
            self._selected_session_id = None
            return await self.redraw()

        active = _live_views(self.state_store)
        exited = 0
        for view_id in list(session_data.get("members", [])):
            if view_id in active:
                try:
                    if await active[view_id]._exit_or_successor():
                        exited += 1
                except Exception as e:
                    logger.warning(f"Inspector: exit failed for {view_id[:8]}...: {e}")
            else:
                await _cleanup_ghost_view(self.state_store, view_id)
                exited += 1

        logger.info(f"Inspector: cleared session {session_id} ({exited} view(s) exited)")
        self._selected_session_id = None
        await self.redraw()

    # // ==================( History Tab )================== // #

    async def build_history(self):
        """Recent action dispatch log."""
        history = self._filtered_history()

        if not history:
            empty = alert("No actions dispatched yet", level="info")
            return [empty, self._exit_row()]

        recent = list(reversed(history[-20:]))
        lines = []
        for action in recent:
            timestamp = self._shown_time(action.get("timestamp", ""))
            action_type = action["type"]
            # An action the library dispatches for no view carries no source.
            source = action.get("source") or "-"
            if len(source) > 8:
                source = source[:8] + "..."
            lines.append(f"{timestamp} **{_literal(action_type)}** from `{source}`")

        if len(history) > 20:
            lines.append(f"\n-# ...showing last 20 of {len(history)}")

        history_card = card(
            "## Action History",
            action_section(
                f"{len(history)} action(s) in buffer (limit: {self.state_store.history_limit})",
                label="Refresh",
                callback=self._on_refresh_click,
                emoji="\U0001f504",
            ),
            divider(),
            TextDisplay("\n".join(lines)),
            color=discord.Color.orange(),
        )

        return [history_card, self._exit_row()]

    # // ==================( Config Tab )================== // #

    async def build_config(self):
        """Reducers, middleware, hooks, and persistence status."""
        store = self.state_store

        # Reducers
        core = list(store._core_reducers.keys()) if store._core_reducers else []
        custom = list(store._custom_reducers.keys())

        reducers_card = card(
            "## Reducers",
            key_value(
                {
                    f"Core ({len(core)})": self._truncate(core),
                    f"Custom ({len(custom)})": self._truncate(custom),
                }
            ),
            color=discord.Color.purple(),
        )

        # Middleware and hooks
        mw_names = [_middleware_name(mw) for mw in store._middleware]

        hook_count = sum(len(cbs) for cbs in store._hooks.values())
        computed_count = len(store._computed)

        middleware_card = card(
            "## Middleware & Hooks",
            key_value(
                {
                    "Middleware": self._truncate(mw_names),
                    "Hooks": f"{hook_count} registered" if hook_count else "None",
                    "Computed Values": f"{computed_count} registered" if computed_count else "None",
                }
            ),
            color=discord.Color.dark_grey(),
        )

        # Persistence: the registry and application namespaces, each with its
        # own backend or opted out.
        manager = getattr(store, "persistence_manager", None)
        if manager is not None:
            persistent_views = store.state.get("persistent_views", {})
            persist_info = {"Persistent Views": f"{len(persistent_views)} registered"}
            for ns_name, ns_cfg in manager.namespaces.items():
                backend = getattr(ns_cfg, "backend", None)
                persist_info[_NAMESPACE_LABELS.get(ns_name, ns_name)] = (
                    backend.__class__.__name__ if backend is not None else "Opted out"
                )
            persist_color = discord.Color.green()
        else:
            persist_info = {"Status": "Disabled"}
            persist_color = discord.Color.red()

        persistence_card = card(
            "## Persistence",
            key_value(persist_info),
            color=persist_color,
        )

        return [reducers_card, gap(), middleware_card, gap(), persistence_card, self._exit_row()]

    # // ==================( Performance Tab )================== // #

    def _own_samples(self):
        """The profile samples, less the ones this inspector caused or ran.

        A record is left out when the inspector dispatched it (its own clicks,
        sends, and tab switches) or is the view it timed, so the tab and the
        export show the bot's workload, the bot's own clicks included.
        """
        store = self.state_store
        dispatches = [s for s in store.perf_samples if s["source"] != self.id]
        notifies = [
            s
            for s in store._notify_samples
            if s["subscriber_id"] != self.id and s["source"] != self.id
        ]
        refreshes = [s for s in store._refresh_samples if s["view_id"] != self.id]
        return dispatches, notifies, refreshes

    @staticmethod
    def _subscriber_label(sample):
        """A subscriber named so a person can find it: its view class and short id."""
        sub_id = sample["subscriber_id"]
        if sample["view_class"]:
            return f"{sample['view_class']} {sub_id[:8]}"
        return sub_id if len(sub_id) <= 40 else sub_id[:37] + "..."

    async def _perf_toggle(self, interaction):
        """Flip the store's perf flag on/off."""
        store = self.state_store
        if store._perf_enabled:
            store.disable_perf()
        else:
            store.enable_perf()
        # No pre-defer (light callback; see _on_refresh_click).
        await self.redraw()

    async def _perf_clear(self, interaction):
        """Drop every recorded sample (dispatch + refresh)."""
        # No pre-defer (light callback; see _on_refresh_click).
        self.state_store.clear_perf()
        await self.redraw()

    async def _perf_export(self, interaction):
        """Snapshot every sample buffer and send as an ephemeral file.

        The tab displays aggregated views (percentiles + top N) to stay
        within Discord's component and message limits. This callback
        emits the full raw buffers as markdown with a trailing JSON
        appendix, so reviewers receive everything the store captured
        rather than the truncated surface.
        """
        store = self.state_store
        # Snapshot first; the deques may mutate during formatting as
        # background dispatches land.
        dispatches, notifies, refreshes = self._own_samples()

        if not dispatches and not refreshes and not notifies:
            await self.respond(
                interaction,
                content="No samples to export -- enable profiling and interact with a view first.",
                ephemeral=True,
            )
            return

        report = self._build_perf_report(dispatches, notifies, refreshes, store._perf_enabled)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        filename = f"cascadeui-perf-{stamp}.md"
        attachment = discord.File(io.BytesIO(report.encode("utf-8")), filename=filename)

        await self.respond(
            interaction,
            content=(
                f"Performance snapshot -- {len(dispatches)} dispatches, "
                f"{len(notifies)} subscriber samples, {len(refreshes)} refreshes."
            ),
            ephemeral=True,
            file=attachment,
        )

    def _build_perf_report(self, dispatches, notifies, refreshes, enabled):
        """Format the perf buffers as markdown with a trailing JSON appendix.

        Sections mirror the Performance tab's three cards (Dispatch,
        Subscriber, Refresh) but emit every sample rather than summary
        percentiles. Raw JSON at the end keeps the report lossless for
        programmatic analysis; ad-hoc tooling can skip the markdown and
        parse the tail fence directly.
        """
        generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        status = "recording" if enabled else "paused"

        lines = [
            "# CascadeUI Performance Report",
            "",
            f"**Generated:** {generated}",
            f"**Profiling state:** {status}",
            "",
            f"- Dispatch samples: {len(dispatches)}",
            f"- Subscriber samples: {len(notifies)}",
            f"- Refresh samples: {len(refreshes)}",
            "",
            "---",
            "",
        ]

        if dispatches:
            lines.append("## Dispatch Timings")
            lines.append("")
            reducer = self._summarize(dispatches, "reducer_ms")
            middleware = self._summarize(dispatches, "middleware_ms")
            notify = self._summarize(dispatches, "notify_ms")
            hooks = self._summarize(dispatches, "hooks_ms")
            total = self._summarize(dispatches, "total_ms")

            lines.append("### Aggregates (ms)")
            lines.append("")
            lines.append("| Phase | min | p50 | p95 | max |")
            lines.append("|-------|-----|-----|-----|-----|")
            for label, stats in [
                ("Reducer", reducer),
                ("Middleware", middleware),
                ("Notify", notify),
                ("Hooks", hooks),
                ("Total", total),
            ]:
                lines.append(
                    f"| {label} | {stats['min']:.2f} | {stats['p50']:.2f} | "
                    f"{stats['p95']:.2f} | {stats['max']:.2f} |"
                )
            lines.append("")
            lines.append("### Raw samples (oldest first)")
            lines.append("")
            lines.append(
                "| # | time (UTC) | action | total | reducer | middleware | notify | hooks "
                "| subs | edits |"
            )
            lines.append(
                "|---|------------|--------|-------|---------|------------|--------|-------"
                "|------|-------|"
            )
            for i, s in enumerate(dispatches):
                t = self._format_timestamp(s["timestamp"])
                lines.append(
                    f"| {i} | {t} | {s['action']} | {s['total_ms']:.2f} | "
                    f"{s['reducer_ms']:.2f} | {s['middleware_ms']:.2f} | {s['notify_ms']:.2f} | "
                    f"{s['hooks_ms']:.2f} | {s['subscribers']} | {s['edits']} |"
                )
            lines.append("")

        if notifies:
            lines.append("## Subscriber Timings")
            lines.append("")
            notify_stats = self._summarize(notifies, "ms")
            lines.append(_overall(notify_stats))
            lines.append("")
            lines.append("### By subscriber (full list, ranked by p95)")
            lines.append("")
            by_sub = {}
            labels = {}
            for s in notifies:
                by_sub.setdefault(s["subscriber_id"], []).append(s["ms"])
                labels.setdefault(s["subscriber_id"], self._subscriber_label(s))
            ranked = []
            for sub_id, vals in by_sub.items():
                p50, p95 = _middle_and_high(vals)
                ranked.append((p95, p50, sub_id, vals))
            ranked.sort(key=lambda r: -r[0])
            lines.append("| subscriber | n | p50 | p95 | max |")
            lines.append("|------------|---|-----|-----|-----|")
            for p95, p50, sub_id, vals in ranked:
                lines.append(
                    f"| `{labels[sub_id]}` | {len(vals)} | {p50:.2f} | {p95:.2f} | {max(vals):.2f} |"
                )
            lines.append("")
            lines.append("### Raw samples (oldest first)")
            lines.append("")
            lines.append("| # | time (UTC) | subscriber | action | ms |")
            lines.append("|---|------------|------------|--------|-----|")
            for i, s in enumerate(notifies):
                t = self._format_timestamp(s["timestamp"])
                lines.append(
                    f"| {i} | {t} | `{self._subscriber_label(s)}` | {s['action']} | {s['ms']:.2f} |"
                )
            lines.append("")

        if refreshes:
            lines.append("## Refresh Timings")
            lines.append("")
            refresh_stats = self._summarize(refreshes, "refresh_ms")
            lines.append(_overall(refresh_stats))
            lines.append("")
            lines.append("### By view class (ranked by max)")
            lines.append("")
            by_class = {}
            for s in refreshes:
                by_class.setdefault(s["view_class"], []).append(s["refresh_ms"])
            lines.append("| view_class | n | p50 | p95 | max |")
            lines.append("|------------|---|-----|-----|-----|")
            for cls_name, vals in sorted(by_class.items(), key=lambda kv: -max(kv[1])):
                p50, p95 = _middle_and_high(vals)
                lines.append(
                    f"| `{cls_name}` | {len(vals)} | {p50:.2f} | {p95:.2f} | {max(vals):.2f} |"
                )
            lines.append("")
            lines.append("### Raw samples (oldest first)")
            lines.append("")
            lines.append("| # | time (UTC) | view_class | view_id | ms |")
            lines.append("|---|------------|------------|---------|-----|")
            for i, s in enumerate(refreshes):
                t = self._format_timestamp(s["timestamp"])
                vid = s["view_id"][:8] if s.get("view_id") else "?"
                lines.append(
                    f"| {i} | {t} | `{s['view_class']}` | `{vid}` | {s['refresh_ms']:.2f} |"
                )
            lines.append("")

        lines.append("---")
        lines.append("")
        lines.append("## Raw JSON")
        lines.append("")
        lines.append("```json")
        payload = {
            "generated_utc": generated,
            "enabled": enabled,
            "dispatches": dispatches,
            "subscribers": notifies,
            "refreshes": refreshes,
        }
        lines.append(json.dumps(payload, indent=2, default=str))
        lines.append("```")

        return "\n".join(lines)

    def _summarize(self, samples, field):
        """Return (min, p50, p95, max) in ms for the given sample field.

        No numpy dependency -- sort + index is clear enough at n<=100.
        """
        if not samples:
            return None
        values = sorted(s[field] for s in samples)
        n = len(values)
        return {
            "count": n,
            "min": values[0],
            "p50": values[n // 2],
            "p95": values[min(n - 1, int(n * 0.95))],
            "max": values[-1],
        }

    async def build_performance(self):
        """Per-dispatch and per-refresh timing samples.

        Reads the store's own profiling hooks. The tab is inert until the
        user flips the toggle; when enabled, every ``dispatch()`` and
        every ``refresh()`` records a sample to a 100-entry ring buffer.
        """
        store = self.state_store
        enabled = store._perf_enabled
        dispatches, notifies, refreshes = self._own_samples()

        status_color = discord.Color.green() if enabled else discord.Color.dark_grey()
        status_text = "Recording" if enabled else "Paused"
        toggle_label = "Disable" if enabled else "Enable"
        toggle_emoji = "\u23f8\ufe0f" if enabled else "\u25b6\ufe0f"

        header = card(
            "## Performance Profiling",
            key_value(
                {
                    "Status": status_text,
                    "Dispatch samples": f"{len(dispatches)} / 100",
                    "Refresh samples": f"{len(refreshes)} / 100",
                    "Subscriber samples": f"{len(notifies)} / 500",
                }
            ),
            ActionRow(
                StatefulButton(
                    label=toggle_label,
                    style=(
                        discord.ButtonStyle.primary
                        if not enabled
                        else discord.ButtonStyle.secondary
                    ),
                    emoji=toggle_emoji,
                    callback=self._perf_toggle,
                ),
                StatefulButton(
                    label="Export Report",
                    style=discord.ButtonStyle.success,
                    emoji="\U0001f4e4",
                    callback=self._perf_export,
                ),
                StatefulButton(
                    label="Clear Samples",
                    style=discord.ButtonStyle.secondary,
                    emoji="\U0001f9f9",
                    callback=self._perf_clear,
                ),
                StatefulButton(
                    label="Refresh",
                    style=discord.ButtonStyle.secondary,
                    emoji="\U0001f504",
                    callback=self._on_refresh_click,
                ),
            ),
            color=status_color,
        )

        if not dispatches and not refreshes and not notifies:
            hint_level = "info" if enabled else "warning"
            hint_text = (
                "Recording is on. Interact with a view in another channel to collect samples."
                if enabled
                else "Profiling is paused. Toggle Enable to begin sampling."
            )
            return [header, alert(hint_text, level=hint_level), self._exit_row()]

        # Per-dispatch breakdown
        dispatch_card = None
        if dispatches:
            reducer = self._summarize(dispatches, "reducer_ms")
            middleware = self._summarize(dispatches, "middleware_ms")
            notify = self._summarize(dispatches, "notify_ms")
            hooks = self._summarize(dispatches, "hooks_ms")
            total = self._summarize(dispatches, "total_ms")

            def _fmt(stats):
                return (
                    f"min {stats['min']:.2f}  "
                    f"p50 {stats['p50']:.2f}  "
                    f"p95 {stats['p95']:.2f}  "
                    f"max {stats['max']:.2f}"
                )

            recent = list(reversed(dispatches[-10:]))
            recent_lines = []
            for s in recent:
                t = self._shown_time(s["timestamp"])
                recent_lines.append(
                    f"{t} **{_literal(s['action'])}** "
                    f"`{s['total_ms']:.2f}ms` "
                    f"(r:{s['reducer_ms']:.2f} / m:{s['middleware_ms']:.2f} / "
                    f"n:{s['notify_ms']:.2f} / h:{s['hooks_ms']:.2f}) "
                    f"subs:{s['subscribers']} edits:{s['edits']}"
                )

            dispatch_card = card(
                "## Dispatch Timings (ms)",
                key_value(
                    {
                        f"Reducer  ({total['count']}x)": _fmt(reducer),
                        "Middleware": _fmt(middleware),
                        "Notify": _fmt(notify),
                        "Hooks": _fmt(hooks),
                        "Total": _fmt(total),
                    }
                ),
                divider(),
                TextDisplay("### Recent dispatches\n" + "\n".join(recent_lines)),
                color=discord.Color.blue(),
            )

        # Per-subscriber p95 from the notify samples, slowest first: the one to
        # selector-gate when the dispatch card's notify time is high.
        subscriber_card = None
        if notifies:
            notify_stats = self._summarize(notifies, "ms")
            by_sub = {}
            labels = {}
            for s in notifies:
                by_sub.setdefault(s["subscriber_id"], []).append(s["ms"])
                labels.setdefault(s["subscriber_id"], self._subscriber_label(s))
            sub_lines = []
            # Rank by p95 descending so the slowest few are visible first.
            ranked = []
            for sub_id, vals in by_sub.items():
                p50, p95 = _middle_and_high(vals)
                ranked.append((p95, p50, sub_id, vals))
            ranked.sort(key=lambda r: -r[0])
            for p95, p50, sub_id, vals in ranked[:10]:
                sub_lines.append(
                    f"`{labels[sub_id]}` n={len(vals)} p50={p50:.2f}ms p95={p95:.2f}ms "
                    f"max={max(vals):.2f}ms"
                )
            subscriber_card = card(
                "## Subscriber Timings (ms)",
                key_value(
                    {
                        f"Overall ({notify_stats['count']}x)": (
                            f"min {notify_stats['min']:.2f}  "
                            f"p50 {notify_stats['p50']:.2f}  "
                            f"p95 {notify_stats['p95']:.2f}  "
                            f"max {notify_stats['max']:.2f}"
                        ),
                    }
                ),
                divider(),
                TextDisplay("### By subscriber (top 10 by p95)\n" + "\n".join(sub_lines)),
                color=discord.Color.purple(),
            )

        # Per-refresh breakdown
        refresh_card = None
        if refreshes:
            refresh_stats = self._summarize(refreshes, "refresh_ms")
            # Per-class p95 breakdown -- identifies which view class is slow
            by_class = {}
            for s in refreshes:
                by_class.setdefault(s["view_class"], []).append(s["refresh_ms"])
            class_lines = []
            for cls_name, vals in sorted(by_class.items(), key=lambda kv: -max(kv[1])):
                p50, p95 = _middle_and_high(vals)
                class_lines.append(
                    f"`{cls_name}` n={len(vals)} p50={p50:.2f}ms p95={p95:.2f}ms "
                    f"max={max(vals):.2f}ms"
                )

            refresh_card = card(
                "## Refresh Timings (ms)",
                key_value(
                    {
                        f"Overall ({refresh_stats['count']}x)": (
                            f"min {refresh_stats['min']:.2f}  "
                            f"p50 {refresh_stats['p50']:.2f}  "
                            f"p95 {refresh_stats['p95']:.2f}  "
                            f"max {refresh_stats['max']:.2f}"
                        ),
                    }
                ),
                divider(),
                TextDisplay("### By view class\n" + "\n".join(class_lines)),
                color=discord.Color.teal(),
            )

        children = [header]
        if dispatch_card:
            children.extend([gap(), dispatch_card])
        if subscriber_card:
            children.extend([gap(), subscriber_card])
        if refresh_card:
            children.extend([gap(), refresh_card])
        children.append(self._exit_row())
        return children


# // ========================================( DevTools Cog )======================================== // #


class DevToolsCog(commands.Cog, name="cascadeui_devtools"):
    """CascadeUI developer tools cog.

    Provides the visual state inspector and administrative commands
    under a single ``/cascadeui`` command group. All subcommands are
    owner-only and respond ephemerally. The slash commands set
    ``default_member_permissions`` to none, so Discord hides them from
    non-admins in the command picker; ``is_owner()`` still gates execution
    and the prefix form (``!cascadeui ...``) stays available. The
    ``is_owner_tool = True`` class attribute lets a bot detect that the cog
    is owner-gated without matching the class name.

    Usage:
        from cascadeui import DevToolsCog
        await bot.add_cog(DevToolsCog(bot))

    Commands:
        /cascadeui inspect [scope]          Open the visual state inspector
        /cascadeui views                    List active views
        /cascadeui exit <view_id>           Exit a view by ID (any unique prefix)
        /cascadeui exitall                  Exit all views + clean ghosts
        /cascadeui sessions                 List active sessions
        /cascadeui clear <session_id>       Clear a session by ID
        /cascadeui flush                    Force persistence write
        /cascadeui purge                    Remove stale component/modal entries
        /cascadeui reset [confirm]          Reset entire state store (requires confirm)
        /cascadeui persistent               List the bot's PersistentView classes
        /cascadeui unreachable [days]       List unreachable registry rows, or prune them
        /cascadeui scoped [slot_name]       Inspect a scoped bucket under state.application
        /cascadeui computed [name]          List @computed registrations
        /cascadeui middleware               List installed middleware in dispatch order
        /cascadeui history [limit]          Show recent action history
        /cascadeui perf [action]            Toggle perf sampling (on/off/clear/status)
        /cascadeui trace [action]           Toggle ViewStore tracing (on/off/status)
        /cascadeui subscribers              List active state subscribers
    """

    # Marks the cog as owner-gated for a bot that routes such cogs elsewhere
    # (getattr(cog, "is_owner_tool", False)); any owner-gated cog can carry it.
    is_owner_tool = True

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        check_private_names(cls)

    def __init__(self, bot):
        self.bot = bot

    # default_permissions() with no perms (= Permissions.none) hides the
    # /cascadeui slash commands from non-admins in the picker -- Discord has no
    # owner-only visibility. is_owner() still gates execution; the prefix form
    # (!cascadeui ...) is unaffected.
    @commands.hybrid_group(name="cascadeui", description="CascadeUI developer tools.")
    @app_commands.default_permissions()
    @commands.is_owner()
    async def cascadeui_group(self, ctx: Context) -> None:
        """CascadeUI developer tools. Run a subcommand for details."""
        lines = ["**CascadeUI DevTools**"]
        for sub in sorted(self.cascadeui_group.commands, key=lambda c: c.name):
            description = sub.description or sub.short_doc or ""
            lines.append(f"`/cascadeui {sub.name}` -- {description}")
        await ctx.send("\n".join(lines), ephemeral=True)

    # // ==================( View Commands )================== // #

    @staticmethod
    def _scope_guild(ctx: Context):
        """Guild id the text commands scope to, or None in a DM (all guilds).

        The listing and bulk-exit commands filter to this guild; None passes
        every row.
        """
        return ctx.guild.id if ctx.guild else None

    @cascadeui_group.command(name="views", description="List active CascadeUI views.")
    async def list_views(self, ctx: Context) -> None:
        """List active views in the executing guild."""
        store = get_store()
        gid = self._scope_guild(ctx)
        views = {
            k: v
            for k, v in store.state.get("views", {}).items()
            if gid is None or v.get("guild_id") == gid
        }
        active = _live_views(store)

        if not views:
            return await ctx.send("No active views.", ephemeral=True)

        lines = []
        for view_id, view_data in list(views.items())[:_LIST_DISPLAY_CAP]:
            view_type = view_data.get("type", "Unknown")
            user_id = view_data.get("user_id", "N/A")
            is_live = "\U0001f7e2" if view_id in active else "\U0001f534"
            lines.append(
                f"{is_live} **{_literal(view_type)}** `{view_id[:12]}...` (user: {user_id})"
            )

        if len(views) > _LIST_DISPLAY_CAP:
            lines.append(f"*...and {len(views) - _LIST_DISPLAY_CAP} more*")

        live = sum(1 for vid in views if vid in active)
        header = f"**{len(views)} view(s)** ({live} live)\n"
        await ctx.send(header + "\n".join(lines), ephemeral=True)

    @cascadeui_group.command(name="exit", description="Exit a specific CascadeUI view by ID.")
    async def exit_view(self, ctx: Context, view_id: str) -> None:
        """Exit a specific view. Accepts full or partial (8+ char) IDs."""
        store = get_store()

        # Support partial ID matching
        match = None
        for vid in store.state.get("views", {}):
            if vid == view_id or vid.startswith(view_id):
                if match is not None:
                    return await ctx.send(
                        f"Ambiguous ID `{view_id}` matches multiple views. Use more characters.",
                        ephemeral=True,
                    )
                match = vid

        if not match:
            return await ctx.send(f"No view found matching `{view_id}`.", ephemeral=True)

        view_type = store.state.get("views", {}).get(match, {}).get("type", "Unknown")

        # Defer before the view exit (a Discord edit). A slash command has no
        # auto-defer backstop, so a slow exit blows the 3s interaction wall.
        await ctx.defer(ephemeral=True)
        active = _live_views(store)
        if match in active:
            try:
                await active[match]._exit_or_successor()
                await ctx.send(
                    f"\U0001f7e2 Exited live **{_literal(view_type)}** (`{match[:12]}...`).",
                    ephemeral=True,
                )
            except Exception as e:
                await ctx.send(f"Exit failed: {e}", ephemeral=True)
        else:
            await _cleanup_ghost_view(store, match)
            await ctx.send(
                f"\U0001f534 Cleaned ghost **{_literal(view_type)}** (`{match[:12]}...`).",
                ephemeral=True,
            )

    @cascadeui_group.command(name="exitall", description="Exit all active CascadeUI views.")
    async def exit_all(self, ctx: Context) -> None:
        """Exit active views in the executing guild and clean their ghosts."""
        # Defer up front: exiting N views is N Discord edits, past the 3s wall.
        await ctx.defer(ephemeral=True)
        store = get_store()
        gid = self._scope_guild(ctx)
        views = dict(store.state.get("views", {}))
        active = _live_views(store)
        exited = 0
        failed = 0

        for view_id, view in list(active.items()):
            if gid is not None and getattr(view, "guild_id", None) != gid:
                continue
            # A view an earlier exit cascaded to is already gone, and one a
            # push or pop moved on from is exited as the view that took over.
            try:
                if await view._exit_or_successor():
                    exited += 1
            except Exception as exc:
                logger.debug("exit_all: view %s failed to exit cleanly: %s", view_id, exc)
                failed += 1

        for view_id, view_data in list(views.items()):
            if view_id in active:
                continue
            if gid is not None and view_data.get("guild_id") != gid:
                continue
            await _cleanup_ghost_view(store, view_id)
            exited += 1

        suffix = f" ({failed} failed)" if failed else ""
        await ctx.send(f"Exited {exited} view(s){suffix}.", ephemeral=True)

    # // ==================( State Commands )================== // #

    @cascadeui_group.command(
        name="flush", description="Force a CascadeUI persistence write to disk."
    )
    async def flush(self, ctx: Context) -> None:
        """Write current state to disk immediately."""
        store = get_store()
        manager = getattr(store, "persistence_manager", None)
        if manager is None:
            return await ctx.send("Persistence is not enabled.", ephemeral=True)

        # Defer before the disk/DB write, which can outlast the 3s wall.
        await ctx.defer(ephemeral=True)
        await manager.flush_all()
        size_kb = _state_size_bytes(store.state) / 1024
        await ctx.send(f"\U0001f4be State flushed to disk ({size_kb:.1f} KB).", ephemeral=True)

    @cascadeui_group.command(
        name="purge", description="Remove stale CascadeUI component/modal entries."
    )
    async def purge(self, ctx: Context) -> None:
        """Remove orphaned component and modal interaction data from state.

        Routes through the ``INSPECTOR_PURGED_STALE`` reducer (matches the
        inspector's own Purge Stale button) instead of mutating
        ``state["components"]`` / ``state["modals"]`` in place. Keeps the
        two entry points on one code path and lets middleware observe the
        event. Preserves any live inspector's own rows -- same self-filter
        property the inspector enforces on its Views / Sessions tabs.
        """
        store = get_store()
        components = len(store.state.get("components", {}))
        modals = len(store.state.get("modals", {}))
        total = components + modals

        if not total:
            return await ctx.send("No stale entries to purge.", ephemeral=True)

        await ctx.defer(ephemeral=True)
        inspector_id = next(
            (
                vid
                for vid, view in store.get_active_views().items()
                if isinstance(view, InspectorView)
            ),
            None,
        )
        await store.dispatch("INSPECTOR_PURGED_STALE", {"inspector_id": inspector_id})
        await ctx.send(
            f"\U0001f5d1\ufe0f Purged {components} component(s) and {modals} modal(s).",
            ephemeral=True,
        )

    @cascadeui_group.command(name="reset", description="Reset the entire CascadeUI state store.")
    async def reset(self, ctx: Context, confirm: bool = False) -> None:
        """Reset the state store to its initial empty state.

        Requires ``confirm=True`` to execute. Exits all live views first.
        """
        if not confirm:
            return await ctx.send(
                "\u26a0\ufe0f This will **reset all state** and exit all views.\n"
                "Run `/cascadeui reset confirm:True` to proceed.",
                ephemeral=True,
            )

        store = get_store()

        # Defer before the exit-all loop + flush: both are I/O past the 3s wall.
        await ctx.defer(ephemeral=True)

        # Exit all live views. Failures are debug-logged and counted but
        # never block the reset -- a broken view's exit() must not leave
        # state half-torn-down.
        failed = 0
        for view_id, view in list(store.get_active_views().items()):
            # A view an earlier exit cascaded to is already gone, and one a
            # push or pop moved on from is exited as the view that took over.
            try:
                await view._exit_or_successor()
            except Exception as exc:
                logger.debug("reset: view %s failed to exit cleanly: %s", view_id, exc)
                failed += 1

        # Reset state via the canonical shape helper so new top-level keys
        # added to ``StateStore.__init__`` flow through here automatically.
        # In the state turn, so a reducer awaiting in another task commits
        # before the reset rather than over it.
        async with store._state_turn("/cascadeui reset"):
            store.state = StateStore._build_initial_state()

            # The registry mirror is rebuilt rather than left empty: rows the exit
            # loop above did not delete are still on disk, and a mirror that has
            # forgotten them retires nothing when their key is exited later.
            store._tell_library_wrote()
            manager = getattr(store, "persistence_manager", None)
            if manager is not None:
                manager._reseed_registry_mirror()

            # Observability: invalidate every @computed so cached aggregates
            # recompute against the empty state on next access, and clear the
            # selector memo so subscriber selectors do not short-circuit on
            # stale identity comparisons post-reset.
            for cv in store._computed.values():
                if isinstance(cv, ComputedValue):
                    cv.invalidate()
            store._last_selected.clear()

        manager = getattr(store, "persistence_manager", None)
        if manager is not None:
            await manager.flush_all()

        suffix = f" ({failed} view exit(s) failed)" if failed else ""
        await ctx.send(
            f"\U0001f4a5 State store reset. All views exited, state cleared.{suffix}",
            ephemeral=True,
        )

    # // ==================( Session Commands )================== // #

    @cascadeui_group.command(name="sessions", description="List active CascadeUI sessions.")
    async def list_sessions(self, ctx: Context) -> None:
        """List sessions in the executing guild."""
        store = get_store()
        gid = self._scope_guild(ctx)
        sessions = {
            k: v
            for k, v in store.state.get("sessions", {}).items()
            if gid is None or v.get("guild_id") == gid
        }

        if not sessions:
            return await ctx.send("No active sessions.", ephemeral=True)

        lines = []
        for session_id, data in list(sessions.items())[:_LIST_DISPLAY_CAP]:
            member_count = len(data.get("members", []))
            lines.append(f"`{session_id}` - {member_count} member(s)")

        if len(sessions) > _LIST_DISPLAY_CAP:
            lines.append(f"*...and {len(sessions) - _LIST_DISPLAY_CAP} more*")

        header = f"**{len(sessions)} session(s)**\n"
        await ctx.send(header + "\n".join(lines), ephemeral=True)

    @cascadeui_group.command(name="clear", description="Clear a specific CascadeUI session by ID.")
    async def clear_session(self, ctx: Context, session_id: str) -> None:
        """Exit all views in a session and remove the session entry."""
        store = get_store()
        sessions = store.state.get("sessions", {})

        if session_id not in sessions:
            return await ctx.send(f"No session found: `{session_id}`.", ephemeral=True)

        session_data = sessions[session_id]
        active = _live_views(store)
        exited = 0
        failed = 0
        for view_id in list(session_data.get("members", [])):
            if view_id in active:
                try:
                    if await active[view_id]._exit_or_successor():
                        exited += 1
                except Exception as exc:
                    logger.debug("clear_session: view %s failed to exit cleanly: %s", view_id, exc)
                    failed += 1
            else:
                await _cleanup_ghost_view(store, view_id)
                exited += 1

        suffix = f", {failed} failed" if failed else ""
        await ctx.send(
            f"\U0001f5d1\ufe0f Cleared session `{session_id}` ({exited} view(s) exited{suffix}).",
            ephemeral=True,
        )

    # // ==================( Inspector Command )================== // #

    @cascadeui_group.command(name="inspect", description="Open the CascadeUI state inspector.")
    async def inspect(self, ctx: Context, scope: str = None) -> None:
        """Open the visual state inspector.

        A tabbed V2 dashboard showing the live state tree, active views,
        sessions, action history, and store configuration with interactive
        controls for managing views, sessions, and state.

        Scope defaults to the current guild. Pass ``global`` (or ``all``) to
        inspect every guild, or a guild id to target a specific guild. A
        second inspector a person opens in the same guild replaces the first.
        """
        scope_guild_id = self._resolve_inspect_scope(ctx, scope)
        view = InspectorView(context=ctx, scope_guild_id=scope_guild_id)
        await view.send()

    @staticmethod
    def _resolve_inspect_scope(ctx: Context, scope: str = None):
        """Map the optional scope argument to a guild id, or None for global.

        No argument defaults to the executing guild (None in a DM). ``global``
        or ``all`` widen to every guild. A numeric string targets that guild
        id. Anything unrecognized falls back to the executing guild.
        """
        if scope is None:
            return ctx.guild.id if ctx.guild else None
        normalized = scope.strip().lower()
        if normalized in ("global", "all"):
            return None
        if normalized.isdigit():
            return int(normalized)
        return ctx.guild.id if ctx.guild else None

    # // ==================( Registry Commands )================== // #

    @cascadeui_group.command(
        name="unreachable",
        description="List registry rows that could not be reached, or prune the old ones.",
    )
    @app_commands.describe(
        prune_older_than_days=(
            "Delete rows unreachable at least this long. Each is re-checked first. "
            "Omit to only list."
        )
    )
    async def unreachable(self, ctx: Context, prune_older_than_days: Optional[int] = None) -> None:
        """Report the unreachable-row backlog, and optionally prune it.

        A row whose channel or message cannot be fetched is kept rather
        than pruned, so a permission change during boot never deletes a
        live panel. The cost is that a channel the bot will never see
        again is re-fetched every startup. This surfaces how long each
        one has been that way, and hands the delete decision to whoever
        runs the command, or to the daily sweep when the middleware sets
        ``prune_unreachable_after_days``.
        """
        store = get_store()
        manager = getattr(store, "persistence_manager", None)
        if manager is None:
            return await ctx.send("Persistence is not configured.", ephemeral=True)

        if prune_older_than_days is None:
            stamped = manager.unreachable_since
            if not stamped:
                return await ctx.send("No unreachable registry rows.", ephemeral=True)
            now = int(time.time())
            lines = [f"**{len(stamped)} unreachable row(s)**"]
            for key, since in sorted(stamped.items(), key=lambda kv: kv[1])[:_LIST_DISPLAY_CAP]:
                lines.append(f"`{key}` -- unreachable for {(now - since) // 86400}d")
            if len(stamped) > _LIST_DISPLAY_CAP:
                lines.append(f"*...and {len(stamped) - _LIST_DISPLAY_CAP} more*")
            lines.append("*Re-run with `prune_older_than_days:` to delete the aged ones.*")
            return await ctx.send("\n".join(lines), ephemeral=True)

        # Defer before the prune: it re-checks every candidate against
        # Discord, one fetch per row, past the 3s wall on a real backlog.
        await ctx.defer(ephemeral=True)
        try:
            result = await manager.prune_unreachable(older_than_days=prune_older_than_days)
        except (ValueError, TypeError, RuntimeError) as exc:
            return await ctx.send(f"⚠️ {exc}", ephemeral=True)
        except Exception as exc:
            # Anything else the sweep raises, such as a backend failing to read
            # the registry, is answered so the deferred interaction does not hang.
            logger.warning(f"/cascadeui unreachable failed: {exc}", exc_info=exc)
            return await ctx.send(f"⚠️ {exc}", ephemeral=True)

        await ctx.send(
            f"\U0001f9f9 Pruned {len(result['pruned'])}, "
            f"recovered {len(result['recovered'])}, "
            f"kept {len(result['kept'])} (inside the {prune_older_than_days}d cutoff, "
            f"not confirmed unreachable, or not deleted).",
            ephemeral=True,
        )

    @cascadeui_group.command(
        name="persistent", description="List registered PersistentView classes."
    )
    async def list_persistent(self, ctx: Context) -> None:
        """Display the module-level registry of PersistentView subclasses.

        The registry maps fully-qualified ``module.QualName`` keys to the
        class object, populated by ``__init_subclass__`` when a module
        defining a persistent view is first imported. Useful for verifying
        that cogs loaded their classes before ``setup_middleware`` ran. The
        library's own persistent bases, registered on import, are counted
        rather than listed.
        """
        from .utils.deprecation import _in_library
        from .views.persistent import _persistent_view_classes

        own = {
            key: cls
            for key, cls in _persistent_view_classes.items()
            if not _in_library(cls.__module__)
        }
        library = len(_persistent_view_classes) - len(own)
        if own:
            lines = [f"**{len(own)} persistent class(es)**"]
            for qualname, cls in list(own.items())[:_LIST_DISPLAY_CAP]:
                lines.append(f"`{cls.__name__}` -- {qualname}")
            if len(own) > _LIST_DISPLAY_CAP:
                lines.append(f"*...and {len(own) - _LIST_DISPLAY_CAP} more*")
        else:
            lines = ["No persistent view classes registered by this bot."]
        if library:
            lines.append(f"*and {library} library class(es)*")
        await ctx.send("\n".join(lines), ephemeral=True)

    @cascadeui_group.command(
        name="scoped", description="Inspect a scoped state bucket under state.application."
    )
    async def list_scoped(self, ctx: Context, slot_name: str = "scoped") -> None:
        """Display the keys and sizes of a scoped bucket.

        Walks ``state["application"][slot_name]`` and groups keys by scope
        kind (user / guild / user_guild / global) by the shapes
        ``StateStore.scope_key()`` builds. Any other shape, such as a key a
        custom reducer built its own way, is counted under ``other``.
        """
        store = get_store()
        bucket = store.state.get("application", {}).get(slot_name, {})
        if not isinstance(bucket, dict) or not bucket:
            return await ctx.send(
                f"Slot `{slot_name}` is empty or not a scoped bucket.", ephemeral=True
            )

        kinds = {"user": 0, "guild": 0, "user_guild": 0, "global": 0, "other": 0}
        for key in bucket:
            kinds[_scope_kind(key)] += 1

        lines = [f"**Slot `{slot_name}`: {len(bucket)} entry(ies)**"]
        for kind, count in kinds.items():
            if count:
                lines.append(f"- `{kind}`: {count}")
        for key in list(bucket)[:_LIST_DISPLAY_CAP]:
            value = bucket[key]
            shape = f"dict[{len(value)}]" if isinstance(value, dict) else type(value).__name__
            lines.append(f"`{key}` -- {shape}")
        if len(bucket) > _LIST_DISPLAY_CAP:
            lines.append(f"*...and {len(bucket) - _LIST_DISPLAY_CAP} more*")
        await ctx.send("\n".join(lines), ephemeral=True)

    @cascadeui_group.command(
        name="computed", description="List @computed registrations and their cached values."
    )
    async def list_computed(self, ctx: Context, name: str = None) -> None:
        """List all ``@computed`` values, or detail one by name.

        Without ``name``: shows every registration and whether the cache
        is primed. With ``name``: forces a read against live state and
        returns the current value (primes the cache if empty).
        """
        store = get_store()
        entries = store._computed

        if name is not None:
            cv = entries.get(name)
            if cv is None:
                return await ctx.send(f"No computed named `{name}`.", ephemeral=True)
            value = _shortened(cv.get(store.state), _REPLY_MAX_CHARS - len(name))
            return await ctx.send(f"`{name}` = `{value}`", ephemeral=True)

        if not entries:
            return await ctx.send("No @computed values registered.", ephemeral=True)

        lines = [f"**{len(entries)} computed value(s)**"]
        for cv_name, cv in list(entries.items())[:_LIST_DISPLAY_CAP]:
            if isinstance(cv, ComputedValue):
                primed = cv._last_input is not _SENTINEL_COMPUTED
                shown = _shortened(cv._cached, _VALUE_SHOWN_MAX_CHARS) if primed else None
                status = f"cached=`{shown}`" if primed else "uncached"
            else:
                status = type(cv).__name__
            lines.append(f"`{cv_name}` -- {status}")
        if len(entries) > _LIST_DISPLAY_CAP:
            lines.append(f"*...and {len(entries) - _LIST_DISPLAY_CAP} more*")
        await ctx.send("\n".join(lines), ephemeral=True)

    @cascadeui_group.command(
        name="middleware", description="List installed middleware in dispatch order."
    )
    async def list_middleware(self, ctx: Context) -> None:
        """Display ``store._middleware`` in pipeline order.

        Middleware runs top-to-bottom between action dispatch and the
        reducer. Two installed by different cogs can share a class name.
        """
        store = get_store()
        if not store._middleware:
            return await ctx.send("No middleware installed.", ephemeral=True)

        lines = [f"**{len(store._middleware)} middleware**"]
        for idx, mw in enumerate(store._middleware):
            lines.append(f"{idx + 1}. `{_middleware_name(mw)}`")
        await ctx.send("\n".join(lines), ephemeral=True)

    # // ==================( Diagnostic Commands )================== // #

    @cascadeui_group.command(name="history", description="Show recent CascadeUI action history.")
    async def show_history(self, ctx: Context, limit: int = 20) -> None:
        """Display the most recent entries in ``store.history``.

        Action history is capped at ``store.history_limit`` (default 100)
        and rotates oldest-first. ``limit`` clamps the response to the
        last N entries and is itself clamped to the cap. When they do not fit
        one message, the newest that do are shown.
        """
        store = get_store()
        if not store.history:
            return await ctx.send("No actions in history.", ephemeral=True)

        limit = max(1, min(limit, store.history_limit))
        recent = store.history[-limit:]
        lines, room = [], _REPLY_MAX_CHARS - 60
        for action in reversed(recent):
            line = f"`{action.get('type', '?')}` src=`{action.get('source') or '-'}`"
            room -= len(line) + 1
            if room < 0:
                break
            lines.append(line)
        header = f"**Last {len(lines)} action(s)** (of {len(store.history)})"
        await ctx.send("\n".join([header, *reversed(lines)]), ephemeral=True)

    @cascadeui_group.command(name="perf", description="Toggle or inspect CascadeUI perf sampling.")
    async def toggle_perf(self, ctx: Context, action: str = "status") -> None:
        """Control per-dispatch timing sample collection.

        Actions: ``on`` starts sampling, ``off`` stops (preserves samples),
        ``clear`` drops all samples, ``status`` reports enabled/sample count.
        """
        store = get_store()
        action = action.lower()

        if action == "on":
            store.enable_perf()
            await ctx.send("\U0001f4ca Perf sampling enabled.", ephemeral=True)
        elif action == "off":
            store.disable_perf()
            await ctx.send("\U0001f4ca Perf sampling disabled.", ephemeral=True)
        elif action == "clear":
            store.clear_perf()
            await ctx.send("\U0001f5d1\ufe0f Perf samples cleared.", ephemeral=True)
        elif action == "status":
            enabled = getattr(store, "_perf_enabled", False)
            count = len(getattr(store, "_perf_samples", []))
            state = "enabled" if enabled else "disabled"
            await ctx.send(
                f"\U0001f4ca Perf: {state}, {count} sample(s) retained.",
                ephemeral=True,
            )
        else:
            await ctx.send(
                f"Unknown action `{action}`. Use `on`, `off`, `clear`, or `status`.",
                ephemeral=True,
            )

    @cascadeui_group.command(
        name="trace", description="Toggle CascadeUI ViewStore dispatch tracing."
    )
    async def toggle_trace(self, ctx: Context, action: str = "status") -> None:
        """Control ViewStore dispatch tracing for debugging interaction misses.

        When enabled, the library logs full ViewStore contents on any
        dispatch miss (``item.view is None``) -- the primary diagnostic
        for "interaction referencing unknown view" warnings. Opt-in
        because the log output is noisy on busy bots.
        """
        from .tracing import (
            _install_viewstore_trace,
            _uninstall_viewstore_trace,
            is_viewstore_trace_enabled,
        )

        action = action.lower()
        if action == "on":
            _install_viewstore_trace()
            await ctx.send("\U0001f50d ViewStore tracing enabled.", ephemeral=True)
        elif action == "off":
            _uninstall_viewstore_trace()
            await ctx.send("\U0001f50d ViewStore tracing disabled.", ephemeral=True)
        elif action == "status":
            state = "enabled" if is_viewstore_trace_enabled() else "disabled"
            await ctx.send(f"\U0001f50d ViewStore tracing: {state}.", ephemeral=True)
        else:
            await ctx.send(
                f"Unknown action `{action}`. Use `on`, `off`, or `status`.",
                ephemeral=True,
            )

    @cascadeui_group.command(
        name="subscribers", description="List active state subscribers with filters."
    )
    async def list_subscribers(self, ctx: Context) -> None:
        """Display ``store.subscribers`` with action-filter breakdown.

        Each entry shows the subscriber id (truncated) and the action types
        it subscribes to, sorted and cut to a line: every action for a filter of
        ``None``, only an undo of its own history for an empty one (a view's
        default). Useful for diagnosing "my view stopped reacting" bugs: a
        missing subscriber id, or a filter without the action, explains the
        silence.
        """
        store = get_store()
        if not store.subscribers:
            return await ctx.send("No subscribers registered.", ephemeral=True)

        lines = [f"**{len(store.subscribers)} subscriber(s)**"]
        for sid, (_, action_filter, _) in list(store.subscribers.items())[:_LIST_DISPLAY_CAP]:
            # None takes every action; an empty filter (a view's default) takes
            # only an undo of its own history.
            if action_filter is None:
                filter_desc = "all actions"
            elif action_filter:
                # Cut so fifteen lines stay inside a message's 2000 characters.
                filter_desc = InspectorView._truncate(sorted(action_filter), max_len=60)
            else:
                filter_desc = "its own undo only"
            label = sid if len(sid) <= 20 else f"{sid[:20]}..."
            lines.append(f"`{label}` -- {filter_desc}")
        if len(store.subscribers) > _LIST_DISPLAY_CAP:
            lines.append(f"*...and {len(store.subscribers) - _LIST_DISPLAY_CAP} more*")
        await ctx.send("\n".join(lines), ephemeral=True)
