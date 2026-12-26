"""Tests for the V2 DevTools inspector."""

# // ========================================( Modules )======================================== // #


import asyncio
import time
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from discord.ui import ActionRow, Container, LayoutView, TextDisplay
from helpers import RenderableLayoutView
from helpers import make_interaction as _make_interaction
from helpers import real_member

from cascadeui import StateStore
from cascadeui.devtools import DevToolsCog, InspectorView
from cascadeui.state.actions import ActionCreators
from cascadeui.state.singleton import get_store
from cascadeui.views.patterns import TabLayoutView

# // ========================================( Class )======================================== // #


class TestInspectorViewInit:
    """Init, inheritance, and configuration."""

    def test_is_subclass_of_tab_layout_view(self):
        assert issubclass(InspectorView, TabLayoutView)

    def test_is_subclass_of_layout_view(self):
        assert issubclass(InspectorView, LayoutView)

    def test_init_with_interaction(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        assert view.state_store is not None
        # InspectorView inherits the default (session_continuity = False),
        # so the derived session_id carries the per-instance UUID suffix.
        prefix = f"{InspectorView._class_session_key()}:user_100:"
        assert view.session_id.startswith(prefix)
        assert len(view.session_id) == len(prefix) + 8

    def test_has_six_tabs(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        assert len(view._tab_names) == 6

    def test_instance_limiting_config(self):
        assert InspectorView.instance_limit == 1
        assert InspectorView.instance_scope == "user_guild"
        assert InspectorView.instance_policy == "replace"

    def test_has_tab_buttons(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        action_rows = [c for c in view.children if isinstance(c, ActionRow)]
        # tab_overflow_policy = "pin_first": Overview alone on row 1,
        # the remaining five tabs on row 2.
        assert len(action_rows) >= 2
        assert len(action_rows[0].children) == 1
        assert len(action_rows[1].children) == 5


# // ========================================( Filtering )======================================== // #


class TestInspectorFiltering:
    """Self-filtering excludes the inspector's own data."""

    def test_filtered_views_excludes_self(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        store = get_store()

        # Manually add some view state
        store.state["views"] = {
            view.id: {"id": view.id, "type": "InspectorView"},
            "other_view": {"id": "other_view", "type": "CounterView"},
        }

        filtered = view._filtered_views()
        assert view.id not in filtered
        assert "other_view" in filtered

    def test_filtered_sessions_excludes_self(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        store = get_store()

        store.state["sessions"] = {
            view.session_id: {"id": view.session_id, "members": [view.id]},
            "OtherView:user_100": {"id": "OtherView:user_100", "members": ["v2"]},
        }

        filtered = view._filtered_sessions()
        assert view.session_id not in filtered
        assert "OtherView:user_100" in filtered

    def test_filtered_history_excludes_self(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        store = get_store()

        store.history = [
            {"type": "VIEW_CREATED", "source": view.id, "timestamp": "2026-01-01T00:00:00"},
            {"type": "COUNTER_UPDATED", "source": "other_id", "timestamp": "2026-01-01T00:00:01"},
        ]

        filtered = view._filtered_history()
        assert len(filtered) == 1
        assert filtered[0]["type"] == "COUNTER_UPDATED"

    def test_filtered_active_views_excludes_self(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        store = get_store()

        store._active_views[view.id] = view
        store._active_views["other_id"] = "other_view_instance"
        store._subscribe_view("other_id", lambda *args: None, None, None)

        filtered = view._filtered_active_views()
        assert view.id not in filtered
        assert "other_id" in filtered

    async def test_a_view_whose_teardown_failed_is_cleaned_up_as_a_ghost(self):
        # Unsubscribed by its exit and then left registered by a failed
        # removal, it was listed as live, and its Exit did nothing.
        store = get_store()
        failing = [True]

        async def flaky(action, state, next_fn):
            if action["type"] == "VIEW_DESTROYED" and failing[0]:
                raise RuntimeError("audit store down")
            return await next_fn(action, state)

        store._add_middleware(flaky)
        view = RenderableLayoutView(interaction=_make_interaction(user_id=1, guild_id=9))
        await view.send()
        await view.exit()
        assert view.id in store._active_views
        failing[0] = False

        inspector = InspectorView(interaction=_make_interaction())
        assert view.id not in inspector._filtered_active_views()
        inspector._selected_view_id = view.id
        inspector._refresh_tabs = AsyncMock()
        await inspector._exit_selected_view(_make_interaction())
        await store._flush_notifications()
        assert view.id not in store._active_views
        assert view.id not in store.state["views"]

    async def test_a_ghost_whose_id_code_subscribed_is_still_a_ghost(self):
        # Liveness read every subscriber, so a subscription under the ghost's
        # id listed it as live, with an Exit that did nothing.
        store = get_store()
        refusing = [True]

        async def refuse(action, state, next_fn):
            if action["type"] == "VIEW_DESTROYED" and refusing[0]:
                raise RuntimeError("audit store down")
            return await next_fn(action, state)

        store._add_middleware(refuse)
        view = RenderableLayoutView(interaction=_make_interaction(user_id=1, guild_id=9))
        await view.send()
        await view.exit()
        refusing[0] = False
        store.subscribe(view.id, lambda state, action: None)

        inspector = InspectorView(interaction=_make_interaction())
        assert view.id in store._active_views
        assert view.id not in inspector._filtered_active_views()

    @staticmethod
    async def _live_view_and_inspector():
        view = RenderableLayoutView(interaction=_make_interaction())
        await view.send()
        inspector = InspectorView(interaction=_make_interaction())
        inspector._refresh_tabs = AsyncMock()
        return view, inspector

    async def test_exit_selected_closes_a_live_view(self):
        # Only ghost rows were ever cleaned here; a live view's Exit is the
        # button's whole job.
        view, inspector = await self._live_view_and_inspector()
        inspector._selected_view_id = view.id

        await inspector._exit_selected_view(_make_interaction())

        assert view._torn_down()

    async def test_exit_all_closes_every_live_view(self):
        view, inspector = await self._live_view_and_inspector()
        other = RenderableLayoutView(interaction=_make_interaction(user_id=101))
        await other.send()

        await inspector._exit_all_views(_make_interaction())

        assert view._torn_down() and other._torn_down()
        assert not inspector._torn_down()

    async def test_exit_all_on_a_scoped_inspector_closes_only_its_servers_views(self):
        """It closed every live view the bot had, other servers' and other inspectors' included."""
        here = RenderableLayoutView(interaction=_make_interaction(guild_id=200))
        await here.send()
        there = RenderableLayoutView(interaction=_make_interaction(user_id=101, guild_id=300))
        await there.send()
        elsewhere = InspectorView(
            interaction=_make_interaction(user_id=102, guild_id=300), scope_guild_id=300
        )
        await elsewhere.send()
        inspector = InspectorView(interaction=_make_interaction(guild_id=200), scope_guild_id=200)
        inspector._refresh_tabs = AsyncMock()

        await inspector._exit_all_views(_make_interaction(guild_id=200))

        assert here._torn_down()
        assert not there._torn_down() and not elsewhere._torn_down()

    async def test_clear_selected_session_closes_its_live_views(self):
        view, inspector = await self._live_view_and_inspector()
        inspector._selected_session_id = view.session_id

        await inspector._clear_selected_session(_make_interaction())

        assert view._torn_down()

    @staticmethod
    def _option_naming(items, text):
        select = next(row.children[0] for row in items if isinstance(row, ActionRow))
        return next(o.value for o in select.options if text in o.label)

    @pytest.mark.parametrize("tab", ["views", "sessions"])
    async def test_a_pick_made_before_the_list_changed_selects_the_one_it_named(self, tab):
        # The option values were positions, so a pick sent as a view closed
        # selected whichever view or session had moved into its place.
        first, inspector = await self._live_view_and_inspector()
        second = RenderableLayoutView(interaction=_make_interaction(user_id=101))
        third = RenderableLayoutView(interaction=_make_interaction(user_id=102))
        await second.send()
        await third.send()
        build = inspector.build_views if tab == "views" else inspector.build_sessions
        picked = second.id if tab == "views" else second.session_id
        # A view's label shows the start of its id; a session's, the whole id.
        value = self._option_naming(await build(), picked[:8] if tab == "views" else picked)

        await first.exit()
        await build()
        interaction = _make_interaction()
        interaction.data = {"values": [value]}
        if tab == "views":
            await inspector._on_view_selected(interaction)
            assert inspector._selected_view_id == picked
        else:
            await inspector._on_session_selected(interaction)
            assert inspector._selected_session_id == picked


class TestInspectorGuildScope:
    """The inspector scopes Views / Sessions to a guild and excludes every
    inspector, not just its own."""

    def test_filtered_views_scopes_to_guild(self):
        view = InspectorView(interaction=_make_interaction(), scope_guild_id=100)
        store = get_store()
        store.state["views"] = {
            "v_here": {"id": "v_here", "type": "CounterView", "guild_id": 100},
            "v_other": {"id": "v_other", "type": "CounterView", "guild_id": 200},
            "v_dm": {"id": "v_dm", "type": "CounterView", "guild_id": None},
        }
        assert set(view._filtered_views()) == {"v_here"}

    def test_filtered_views_global_scope_shows_all_guilds(self):
        view = InspectorView(interaction=_make_interaction(), scope_guild_id=None)
        store = get_store()
        store.state["views"] = {
            "v100": {"id": "v100", "type": "CounterView", "guild_id": 100},
            "v200": {"id": "v200", "type": "CounterView", "guild_id": 200},
        }
        assert set(view._filtered_views()) == {"v100", "v200"}

    def test_filtered_views_excludes_other_guild_inspectors(self):
        view = InspectorView(interaction=_make_interaction(), scope_guild_id=None)
        store = get_store()
        store.state["views"] = {
            "other_inspector": {
                "id": "other_inspector",
                "type": "InspectorView",
                "guild_id": 999,
            },
            "v_real": {"id": "v_real", "type": "CounterView", "guild_id": 100},
        }
        filtered = view._filtered_views()
        assert "other_inspector" not in filtered
        assert "v_real" in filtered

    def test_a_guild_scopes_as_its_id(self):
        """A Guild compared unequal to every row's int id, so both tabs were empty."""
        _, guild = real_member(1, guild_id=100)
        view = InspectorView(interaction=_make_interaction(), scope_guild_id=guild)
        store = get_store()
        store.state["views"] = {
            "v_here": {"id": "v_here", "type": "CounterView", "guild_id": 100},
            "v_other": {"id": "v_other", "type": "CounterView", "guild_id": 200},
        }
        store.state["sessions"] = {
            "s_here": {"id": "s_here", "guild_id": 100, "members": ["a"]},
            "s_other": {"id": "s_other", "guild_id": 200, "members": ["b"]},
        }
        assert set(view._filtered_views()) == {"v_here"}
        assert set(view._filtered_sessions()) == {"s_here"}

    def test_filtered_sessions_scopes_to_guild(self):
        view = InspectorView(interaction=_make_interaction(), scope_guild_id=100)
        store = get_store()
        store.state["views"] = {}
        store.state["sessions"] = {
            "s_here": {"id": "s_here", "guild_id": 100, "members": ["a"]},
            "s_other": {"id": "s_other", "guild_id": 200, "members": ["b"]},
        }
        assert set(view._filtered_sessions()) == {"s_here"}


class TestResolveInspectScope:
    """DevToolsCog._resolve_inspect_scope maps the optional argument to a guild
    id (or None for global)."""

    def _ctx(self, guild_id=777):
        ctx = MagicMock()
        if guild_id is None:
            ctx.guild = None
        else:
            ctx.guild = MagicMock()
            ctx.guild.id = guild_id
        return ctx

    def test_no_arg_defaults_to_command_guild(self):
        assert DevToolsCog._resolve_inspect_scope(self._ctx(777), None) == 777

    def test_global_returns_none(self):
        assert DevToolsCog._resolve_inspect_scope(self._ctx(777), "global") is None
        assert DevToolsCog._resolve_inspect_scope(self._ctx(777), "all") is None

    def test_guild_id_string_parsed(self):
        assert DevToolsCog._resolve_inspect_scope(self._ctx(777), "12345") == 12345

    def test_dm_no_guild_defaults_none(self):
        assert DevToolsCog._resolve_inspect_scope(self._ctx(None), None) is None

    def test_unrecognized_falls_back_to_command_guild(self):
        assert DevToolsCog._resolve_inspect_scope(self._ctx(777), "garbage") == 777


# // ========================================( Tab Builders )======================================== // #


class TestOverviewTab:
    """Overview tab returns containers with store stats and an exit row."""

    async def test_returns_list(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        result = await view.build_overview()
        assert isinstance(result, list)
        assert len(result) >= 3  # overview card + gap + app card + exit row

    async def test_contains_containers(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        result = await view.build_overview()
        containers = [c for c in result if isinstance(c, Container)]
        assert len(containers) >= 2  # overview + app state

    async def test_exit_row_present(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        result = await view.build_overview()
        assert isinstance(result[-1], ActionRow)


class TestViewsTab:
    """Views tab shows an alert when empty and view cards when populated."""

    async def test_empty_state_shows_alert(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        result = await view.build_views()
        # With no views, should show an alert Container
        containers = [c for c in result if isinstance(c, Container)]
        assert len(containers) >= 1

    async def test_with_views_shows_cards(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        store = get_store()

        store.state["views"] = {
            "test_view_1": {
                "id": "test_view_1",
                "type": "CounterView",
                "user_id": 123,
                "channel_id": 456,
                "message_id": 789,
            }
        }
        store._active_views["test_view_1"] = "instance"

        result = await view.build_views()
        containers = [c for c in result if isinstance(c, Container)]
        # Should have views card + registry card
        assert len(containers) >= 2


class TestSessionsTab:
    """Sessions tab shows an alert when empty and session cards when populated."""

    async def test_empty_state_shows_alert(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        result = await view.build_sessions()
        containers = [c for c in result if isinstance(c, Container)]
        assert len(containers) >= 1

    async def test_with_sessions_shows_card(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        store = get_store()

        store.state["sessions"] = {
            "TestView:user_999": {
                "id": "TestView:user_999",
                "user_id": 999,
                "members": ["v1"],
                "nav_stack": [],
                "shared_data": {"counter": 5},
                "created_at": "2026-03-30T12:00:00.000000",
            }
        }

        result = await view.build_sessions()
        containers = [c for c in result if isinstance(c, Container)]
        assert len(containers) >= 1

    async def test_a_run_script_session_id_is_shown_as_written(self):
        """A view defined in the bot's run script has a __main__ session id, which showed as an underlined "main"."""
        view = InspectorView(interaction=_make_interaction())
        get_store().state["sessions"] = {
            "__main__.Panel:user_1:ab": {"members": ["v1"], "shared_data": {"__draft__": 1}},
        }
        text = _texts(await view.build_sessions())
        assert r"**\_\_main\_\_.Panel:user\_1:ab**" in text
        assert r"Shared Keys: \_\_draft\_\_" in text


class TestHistoryTab:
    """History tab shows an alert when empty and action cards when populated."""

    async def test_empty_state_shows_alert(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        result = await view.build_history()
        containers = [c for c in result if isinstance(c, Container)]
        assert len(containers) >= 1

    async def test_with_history_shows_card(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        store = get_store()

        store.history = [
            {"type": "COUNTER_UPDATED", "source": "some_view", "timestamp": "2026-03-30T12:00:00"},
            {"type": "VIEW_CREATED", "source": "other_view", "timestamp": "2026-03-30T12:00:01"},
        ]

        result = await view.build_history()
        containers = [c for c in result if isinstance(c, Container)]
        assert len(containers) >= 1

    async def test_an_action_with_no_source_shows_a_dash(self):
        """It showed the word None."""
        view = InspectorView(interaction=_make_interaction())
        get_store().history = [
            {"type": "SESSION_CREATED", "source": None, "timestamp": "2026-03-30T12:00:00"},
        ]
        text = _texts(await view.build_history())
        assert r"**SESSION\_CREATED** from `-`" in text
        assert "None" not in text

    async def test_the_inspectors_own_registration_is_left_out(self):
        """Its SESSION_CREATED and VIEW_CREATED carry no source, so they topped its own History."""
        panel = RenderableLayoutView(interaction=_make_interaction())
        await panel.send()
        inspector = InspectorView(interaction=_make_interaction(user_id=101))
        await inspector.send()

        def names(action, view):
            payload = action.get("payload") or {}
            return payload.get("view_id") == view.id or payload.get("session_id") == view.session_id

        everything = get_store().history
        assert any(names(a, inspector) and a["type"] == "VIEW_CREATED" for a in everything)
        shown = inspector._filtered_history()
        assert not any(names(a, inspector) for a in shown)
        assert {a["type"] for a in shown if names(a, panel)} >= {"SESSION_CREATED", "VIEW_CREATED"}
        assert f"{len(shown)} action(s) in buffer" in _texts(await inspector.build_history())

    async def test_an_action_type_is_shown_as_written(self):
        """An action named __RESET__ showed as an underlined RESET."""
        view = InspectorView(interaction=_make_interaction())
        get_store().history = [
            {"type": "__RESET__", "source": None, "timestamp": "2026-03-30T12:00:00"}
        ]
        assert r"**\_\_RESET\_\_**" in _texts(await view.build_history())


class TestViewRegistryCardScope:
    """The registry card counts every guild, which a guild-scoped inspector says."""

    async def test_a_guild_scoped_inspector_labels_the_card(self):
        get_store().state["views"] = {"v1": {"id": "v1", "type": "Panel", "guild_id": 200}}
        scoped = InspectorView(interaction=_make_interaction(), scope_guild_id=200)
        assert "## View Registry (all guilds)" in _texts(await scoped.build_views())

    async def test_a_global_inspector_keeps_the_plain_title(self):
        get_store().state["views"] = {"v1": {"id": "v1", "type": "Panel", "guild_id": 200}}
        everywhere = InspectorView(interaction=_make_interaction())
        text = _texts(await everywhere.build_views())
        assert "## View Registry" in text and "(all guilds)" not in text


class TestConfigTab:
    """Config tab shows reducer, middleware, and persistence cards."""

    async def test_returns_list_with_cards(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        result = await view.build_config()
        assert isinstance(result, list)
        containers = [c for c in result if isinstance(c, Container)]
        # reducers + middleware + persistence = 3 cards
        assert len(containers) >= 3

    async def test_exit_row_present(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        result = await view.build_config()
        assert isinstance(result[-1], ActionRow)

    async def test_the_persistence_card_names_each_namespace(self):
        """It printed the table each namespace saves to as its name."""
        from cascadeui import InMemoryBackend, PersistenceMiddleware, setup_middleware

        await setup_middleware(PersistenceMiddleware(backend=InMemoryBackend()))
        manager = get_store().persistence_manager
        try:
            text = _texts(await InspectorView(interaction=_make_interaction()).build_config())
        finally:
            await manager.close()
        assert "**Registry:** InMemoryBackend" in text
        assert "**Application:** InMemoryBackend" in text
        assert "cascadeui_" not in text.lower()


def _texts(items):
    """Every piece of text the items show, joined, walking nested children."""
    out = []

    def walk(item):
        content = getattr(item, "content", None)
        if isinstance(content, str):
            out.append(content)
        for child in getattr(item, "children", None) or []:
            walk(child)
        accessory = getattr(item, "accessory", None)
        if accessory is not None:
            walk(accessory)

    for item in items:
        walk(item)
    return "\n".join(out)


class TestPerformanceTab:
    """The tab and the export show the bot's records and leave out the inspector's own."""

    @pytest.fixture
    def store(self):
        store = get_store()
        yield store
        store.disable_perf()
        store.clear_perf()

    async def _sent(self, cls, user_id):
        view = cls(interaction=_make_interaction(user_id=user_id))
        await view.send()
        return view

    async def _click(self, view):
        payload = ActionCreators.component_interaction(
            component_id="button", view_id=view.id, user_id=view.user_id, value=True
        )
        await view.dispatch("COMPONENT_INTERACTION", payload)

    async def test_a_click_on_the_bots_view_is_profiled_and_the_inspectors_is_not(self, store):
        """Every view's click record was left out, so a bot's buttons never showed."""
        inspector = await self._sent(InspectorView, 9)
        panel = await self._sent(RenderableLayoutView, 1)
        store.enable_perf()
        await self._click(panel)
        await self._click(inspector)
        await store._flush_notifications()

        dispatches, _, _ = inspector._own_samples()
        assert [s["source"] for s in dispatches] == [panel.id]
        text = _texts(await inspector.build_performance())
        assert r"**COMPONENT\_INTERACTION**" in text

    async def test_the_export_holds_what_the_tab_holds(self, store):
        inspector = await self._sent(InspectorView, 9)
        panel = await self._sent(RenderableLayoutView, 1)
        store.enable_perf()
        await self._click(panel)
        await self._click(inspector)
        await store._flush_notifications()

        interaction = _make_interaction(user_id=9)
        await inspector._perf_export(interaction)
        file = interaction.response.send_message.call_args.kwargs["file"]
        report = file.fp.getvalue().decode("utf-8")
        assert f'"source": "{panel.id}"' in report
        assert f'"source": "{inspector.id}"' not in report
        # The tab shows Discord timestamps; the file's tables say their times are UTC.
        assert "| # | time (UTC) | action |" in report and "| time |" not in report

    async def test_a_view_subscriber_is_named_by_its_class(self, store):
        """It was named by its view id, which nothing on screen shows."""

        class FleetPanel(RenderableLayoutView):
            subscribed_actions = {"PROBE_PERF"}

        inspector = await self._sent(InspectorView, 9)
        fleet = await self._sent(FleetPanel, 1)
        sender = await self._sent(RenderableLayoutView, 2)

        async def heard(state, action):
            return None

        store.subscribe("score-feed", heard, action_filter={"PROBE_PERF"})
        try:
            store.enable_perf()
            await sender.dispatch("PROBE_PERF", {})
            await store._flush_notifications()
            text = _texts(await inspector.build_performance())
        finally:
            store.unsubscribe("score-feed")
        assert f"`FleetPanel {fleet.id[:8]}` n=1" in text
        assert fleet.id not in text
        assert "`score-feed` n=1" in text

    def test_the_export_sums_up_subscriber_and_refresh_timings(self):
        inspector = InspectorView(interaction=_make_interaction(user_id=9))
        when = "2026-12-18T00:00:00"
        notifies = [
            {
                "subscriber_id": "feed",
                "view_class": None,
                "ms": ms,
                "timestamp": when,
                "action": "A",
            }
            for ms in (1.0, 3.0)
        ]
        refreshes = [
            {"view_class": "Panel", "view_id": "abcdef1234", "refresh_ms": ms, "timestamp": when}
            for ms in (2.0, 4.0, 6.0)
        ]

        report = inspector._build_perf_report([], notifies, refreshes, enabled=True)

        assert "**Overall:** n=2, min=1.00, p50=3.00, p95=3.00, max=3.00" in report
        assert "**Overall:** n=3, min=2.00, p50=4.00, p95=6.00, max=6.00" in report

    async def test_the_dispatch_card_shows_the_hooks_phase(self, store):
        """The page read hooks_ms off a card that had no row for it."""
        inspector = await self._sent(InspectorView, 9)
        panel = await self._sent(RenderableLayoutView, 1)
        store.enable_perf()
        await panel.dispatch("PROBE_PERF", {})
        text = _texts(await inspector.build_performance())
        assert "**Hooks:** min" in text
        assert " / h:" in text


# // ========================================( Pre-defer Discipline )======================================== // #


class TestInspectorPreDeferDiscipline:
    """Light, refresh-only inspector callbacks do NOT pre-defer -- they ride
    the acting-view fast path. The genuinely-slow callbacks keep ack-first
    safe_defer because their work can exceed the 3s interaction window."""

    def _view(self):
        view = InspectorView(interaction=_make_interaction())
        view._refresh_tabs = AsyncMock()
        return view

    async def test_refresh_skips_predefer(self):
        view = self._view()
        interaction = _make_interaction()
        await view._on_refresh_click(interaction)
        interaction.response.defer.assert_not_called()
        view._refresh_tabs.assert_awaited_once()

    async def test_an_echo_of_the_inspector_message_runs_nothing(self):
        """The Refresh button's callback was named ``_refresh``, the name
        discord.py calls synchronously with the components of each edit of a
        tracked message, so every echo on an open inspector built a coroutine
        that was never awaited. The echo goes through discord.py's own
        ``update_from_message`` here: a view store the library has wrapped
        never passes it to a library view, whatever the callback is named."""
        import gc
        import warnings

        from discord.ui.view import ViewStore

        view = self._view()
        store = ViewStore(MagicMock())
        store._synced_message_views[1] = view

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            store.update_from_message(1, [])
            gc.collect()

        assert not [w for w in caught if "never awaited" in str(w.message)]

    async def test_clear_history_skips_predefer(self):
        view = self._view()
        interaction = _make_interaction()
        await view._clear_history(interaction)
        interaction.response.defer.assert_not_called()
        view._refresh_tabs.assert_awaited_once()

    async def test_perf_toggle_skips_predefer(self):
        view = self._view()
        interaction = _make_interaction()
        await view._perf_toggle(interaction)
        interaction.response.defer.assert_not_called()
        view._refresh_tabs.assert_awaited_once()

    async def test_perf_clear_skips_predefer(self):
        view = self._view()
        interaction = _make_interaction()
        await view._perf_clear(interaction)
        interaction.response.defer.assert_not_called()
        view._refresh_tabs.assert_awaited_once()

    async def test_slow_callback_keeps_predefer(self):
        """Contrast: exit-all (N view exits) acks first via safe_defer."""
        view = self._view()
        interaction = _make_interaction()
        await view._exit_all_views(interaction)
        interaction.response.defer.assert_called_once()


# // ========================================( Helpers )======================================== // #


class TestTruncate:
    """_truncate joins short lists and adds overflow count for long ones."""

    def test_short_list(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        result = view._truncate(["a", "b", "c"])
        assert result == "a, b, c"

    def test_empty_list(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        result = view._truncate([])
        assert result == "None"

    def test_long_list_truncated(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        items = [f"VERY_LONG_ACTION_TYPE_{i}" for i in range(20)]
        result = view._truncate(items, max_len=80)
        assert "... +" in result
        assert "more" in result

    def test_names_are_escaped_after_the_cut(self):
        """Escaping first would spend the length on backslashes and list fewer names."""
        view = InspectorView(interaction=_make_interaction())
        assert view._truncate(["A_B", "C_D", "E_F"], max_len=10) == r"A\_B, C\_D, ... +1 more"


class TestFormatTimestamp:
    """_format_timestamp extracts time from ISO strings and handles N/A."""

    def test_iso_timestamp(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        result = view._format_timestamp("2026-03-30T12:34:56.789000")
        assert result == "12:34:56"

    def test_na_passthrough(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        assert view._format_timestamp("N/A") == "N/A"
        assert view._format_timestamp(None) == "N/A"
        assert view._format_timestamp("") == "N/A"


class TestShownTimes:
    """The tabs show times as Discord timestamps, so each viewer reads them in their own zone."""

    async def test_history_shows_each_time_as_a_timestamp(self):
        """It showed the UTC clock time, which a viewer elsewhere read as their own."""
        view = InspectorView(interaction=_make_interaction())
        get_store().history = [
            {"type": "PING", "source": None, "timestamp": "2026-03-30T12:00:00+00:00"},
            {"type": "PONG", "source": None, "timestamp": "2026-03-30T12:00:01"},
            {"type": "ODD", "source": None, "timestamp": "late"},
        ]
        text = _texts(await view.build_history())
        assert "<t:1774872000:T> **PING**" in text
        assert "<t:1774872001:T> **PONG**" in text
        assert "late **ODD**" in text

    async def test_a_session_shows_when_it_was_created(self):
        view = InspectorView(interaction=_make_interaction())
        get_store().state["sessions"] = {
            "Panel:user_1": {"members": ["v1"], "created_at": "2026-03-30T12:00:00+00:00"},
            "Other:user_2": {"members": ["v2"]},
        }
        text = _texts(await view.build_sessions())
        assert "Created: <t:1774872000:T>" in text
        assert "Created: N/A" in text

    async def test_a_recent_dispatch_shows_its_time(self):
        store = get_store()
        inspector = InspectorView(interaction=_make_interaction(user_id=9))
        await inspector.send()
        panel = RenderableLayoutView(interaction=_make_interaction(user_id=1))
        await panel.send()
        store.enable_perf()
        try:
            await panel.dispatch("PROBE_TIME", {})
            await store._flush_notifications()
            sample = inspector._own_samples()[0][-1]
            moment = datetime.fromisoformat(sample["timestamp"])
            text = _texts(await inspector.build_performance())
        finally:
            store.disable_perf()
            store.clear_perf()
        assert f"<t:{int(moment.timestamp())}:T> **PROBE\\_TIME**" in text


# // ========================================( Computed Aggregations )======================================== // #


class TestComputedAggregations:
    """Module-level @computed registrations consumed by the inspector."""

    def test_module_exports_aggregation_functions(self):
        # All four decorated functions survive @computed and remain importable.
        from cascadeui.devtools import (
            cascadeui_application_keys,
            cascadeui_state_size_bytes,
            cascadeui_total_sessions,
            cascadeui_total_views,
        )

        assert callable(cascadeui_total_views)
        assert callable(cascadeui_total_sessions)
        assert callable(cascadeui_application_keys)
        assert callable(cascadeui_state_size_bytes)

    def test_total_views_reflects_state(self):
        store = get_store()
        store.state["views"] = {"a": {}, "b": {}, "c": {}}
        assert store.computed["cascadeui_total_views"] == 3

    def test_total_sessions_reflects_state(self):
        store = get_store()
        store.state["sessions"] = {"s1": {}, "s2": {}}
        assert store.computed["cascadeui_total_sessions"] == 2

    def test_application_keys_reflects_state(self):
        store = get_store()
        store.state["application"] = {"theme": "dark", "count": 3, "name": "Ada"}
        keys = store.computed["cascadeui_application_keys"]
        assert isinstance(keys, list)
        assert set(keys) == {"theme", "count", "name"}

    def test_state_size_bytes_positive_for_nonempty_state(self):
        store = get_store()
        store.state["application"] = {"note": "hello"}
        assert store.computed["cascadeui_state_size_bytes"] > 0

    @pytest.mark.parametrize("kind", ["tuple", "session-data"])
    def test_state_size_bytes_reads_a_key_json_refuses(self, kind):
        """An undo step files session data under a _SessionData and a slot can be
        keyed by a tuple; json.dumps refused either key, so the inspector's
        Overview raised and would not open."""
        from cascadeui.state.middleware.undo import _SessionData

        key = ("p1", "p2") if kind == "tuple" else _SessionData("s1")
        store = get_store()
        store.state["application"] = {"matches": {key: {"n": 1}}}
        assert store.computed["cascadeui_state_size_bytes"] > 0

    async def test_flush_reports_the_size_of_a_state_json_refuses_a_key_of(self):
        """/cascadeui flush measured the state the same way and raised after
        its write had landed."""
        store = get_store()
        store.state["application"] = {"matches": {("p1", "p2"): {"n": 1}}}
        manager = MagicMock()
        manager.flush_all = AsyncMock()
        store.persistence_manager = manager
        ctx = MagicMock()
        ctx.send = AsyncMock()
        ctx.defer = AsyncMock()
        cog = DevToolsCog(bot=MagicMock())
        try:
            await cog.flush.callback(cog, ctx)
        finally:
            del store.persistence_manager

        manager.flush_all.assert_awaited_once()
        assert "State flushed to disk" in ctx.send.call_args[0][0]

    def test_selector_caches_until_input_changes(self):
        store = get_store()
        store.state["views"] = {"x": {}, "y": {}}
        first = store.computed["cascadeui_total_views"]
        # Second read with no state change returns the cached value.
        second = store.computed["cascadeui_total_views"]
        assert first == second == 2

    def test_inspector_overview_consumes_computed_totals(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        store = get_store()
        # Two external views + the inspector itself; Overview subtracts one for self.
        store.state["views"] = {
            view.id: {"id": view.id, "type": "InspectorView"},
            "ext_1": {"id": "ext_1", "type": "CounterView"},
            "ext_2": {"id": "ext_2", "type": "CounterView"},
        }
        assert store.computed["cascadeui_total_views"] - 1 == 2


# // ========================================( Selector + Subscriptions )======================================== // #


class TestInspectorSelector:
    """Selector returns frozenset identity, not counts -- push/pop regression."""

    def test_selector_returns_frozensets(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        state = {
            "views": {view.id: {}, "other_1": {}, "other_2": {}},
            "sessions": {view.session_id: {}, "other_session": {}},
        }
        selected = view.state_selector(state)
        assert isinstance(selected, tuple)
        assert len(selected) == 2
        assert isinstance(selected[0], frozenset)
        assert isinstance(selected[1], frozenset)

    def test_selector_excludes_own_view_and_session(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        state = {
            "views": {view.id: {}, "other": {}},
            "sessions": {view.session_id: {}, "other_session": {}},
        }
        views, sessions = view.state_selector(state)
        # Each entry in the views frozenset is a (view_id, message_id, channel_id)
        # tuple so VIEW_UPDATED writes change the selector signature, and each
        # session's entry starts with its id.
        view_ids = {entry[0] for entry in views}
        session_ids = {entry[0] for entry in sessions}
        assert view.id not in view_ids
        assert "other" in view_ids
        assert view.session_id not in session_ids
        assert "other_session" in session_ids

    def test_selector_sees_a_session_gain_a_data_key(self):
        """The Sessions tab lists each session's data keys, and the selector read ids
        alone, so new session data never redrew it."""
        view = InspectorView(interaction=_make_interaction())
        before = {"views": {}, "sessions": {"s": {"members": ["v"], "shared_data": {}}}}
        after = {"views": {}, "sessions": {"s": {"members": ["v"], "shared_data": {"lang": "en"}}}}

        assert view.state_selector(before) != view.state_selector(after)

    async def test_history_keeps_the_newest_actions_when_they_do_not_all_fit(self):
        """It cut the reply at its end, dropping the newest actions."""
        store = get_store()
        for number in range(100):
            await store.dispatch(f"SOMETHING_HAPPENED_{number:03}", {})
        ctx = MagicMock(send=AsyncMock())
        cog = DevToolsCog(MagicMock())

        await cog.show_history.callback(cog, ctx, 100)

        reply = ctx.send.await_args.args[0]
        shown = reply.splitlines()[1:]
        assert len(reply) <= 2000 and "SOMETHING_HAPPENED_099" in shown[-1]
        assert reply.startswith(f"**Last {len(shown)} action(s)**")

    async def test_a_long_computed_value_is_cut_to_fit_a_message(self):
        """Discord refused the reply, so the command answered nothing."""
        from cascadeui.state.computed import ComputedValue

        store = get_store()
        store._computed["huge"] = ComputedValue(
            "huge", lambda state: 1, lambda _: list(range(5000))
        )
        cog, ctx = DevToolsCog(MagicMock()), MagicMock(send=AsyncMock())

        await cog.list_computed.callback(cog, ctx, "huge")
        await cog.list_computed.callback(cog, ctx, None)

        assert [len(call.args[0]) <= 2000 for call in ctx.send.await_args_list] == [True, True]

    def test_selector_detects_view_id_swap_at_stable_count(self):
        """Push/pop swaps one view ID for another while total count stays N.

        A count-based selector would return the same tuple before and after
        and short-circuit the notification; the identity tuple changes.
        """
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)

        before = {"views": {"a": {}, "b": {}}, "sessions": {}}
        after = {"views": {"a": {}, "c": {}}, "sessions": {}}

        assert view.state_selector(before) != view.state_selector(after)

    def test_selector_detects_message_field_writes_at_stable_id_set(self):
        """VIEW_UPDATED writes message_id / channel_id without changing the
        view ID set. The selector must still return a different signature so
        the notification gate proceeds and the Views tab Channel / Msg
        columns refresh in place.
        """
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)

        before = {
            "views": {"leaderboard": {"user_id": 1, "message_id": None, "channel_id": None}},
            "sessions": {},
        }
        after = {
            "views": {"leaderboard": {"user_id": 1, "message_id": "12345", "channel_id": "67890"}},
            "sessions": {},
        }

        assert view.state_selector(before) != view.state_selector(after)

    def test_selector_stable_when_state_unchanged(self):
        interaction = _make_interaction()
        view = InspectorView(interaction=interaction)
        state = {"views": {"a": {}, "b": {}}, "sessions": {"s1": {}}}

        assert view.state_selector(state) == view.state_selector(state)


class TestInspectorSubscribedActions:
    """subscribed_actions covers every navigation + view update path."""

    def test_includes_view_lifecycle(self):
        assert "VIEW_CREATED" in InspectorView.subscribed_actions
        assert "VIEW_UPDATED" in InspectorView.subscribed_actions
        assert "VIEW_DESTROYED" in InspectorView.subscribed_actions

    def test_includes_navigation_family(self):
        assert "NAVIGATION_PUSH" in InspectorView.subscribed_actions
        assert "NAVIGATION_POP" in InspectorView.subscribed_actions
        assert "NAVIGATION_REPLACE" in InspectorView.subscribed_actions

    def test_includes_session_lifecycle(self):
        assert "SESSION_CREATED" in InspectorView.subscribed_actions
        assert "SESSION_UPDATED" in InspectorView.subscribed_actions


# // ========================================( Ghost Cleanup Helper )======================================== // #


class TestCleanupGhostView:
    """_cleanup_ghost_view removes the subscriber slot, then tears the ghost
    down through the atomic _destroy_view seam (state removal, then
    active-registry removal).

    Tests target the ghost case (state row exists, no live instance) since
    that is the helper's documented purpose. The _destroy_view seam itself
    is covered in test_state_store.
    """

    async def test_removes_subscriber_entry(self):
        from cascadeui.devtools import _cleanup_ghost_view

        store = get_store()
        store.subscribers["ghost_2"] = (lambda s: None, None, None)
        store.state["views"] = {"ghost_2": {"id": "ghost_2", "type": "X"}}

        await _cleanup_ghost_view(store, "ghost_2")
        assert "ghost_2" not in store.subscribers

    async def test_dispatches_view_destroyed_and_clears_state(self):
        from cascadeui.devtools import _cleanup_ghost_view

        store = get_store()
        store.state["views"] = {"ghost_3": {"id": "ghost_3", "type": "X"}}

        await _cleanup_ghost_view(store, "ghost_3")
        assert "ghost_3" not in store.state.get("views", {})

    async def test_idempotent_when_view_already_gone(self):
        """Helper must not crash when called twice or on a missing view_id.

        Matches the real call pattern in ``_exit_all_views``: iterate the
        state list and clean each entry, even if an earlier cleanup dropped
        it from _active_views.
        """
        from cascadeui.devtools import _cleanup_ghost_view

        store = get_store()
        store.state["views"] = {"ghost_4": {"id": "ghost_4", "type": "X"}}

        await _cleanup_ghost_view(store, "ghost_4")
        # Second call on an already-cleaned view_id must be a silent no-op.
        await _cleanup_ghost_view(store, "ghost_4")
        assert "ghost_4" not in store.state.get("views", {})


# // ========================================( Purge Reducer None Path )======================================== // #


class TestPurgeStaleReducerNullPath:
    """INSPECTOR_PURGED_STALE with inspector_id=None purges everything (CLI path)."""

    async def test_none_inspector_id_purges_components(self):
        store = get_store()
        store.state["components"] = {"c1": {"view_id": "some_view"}}
        store.state["modals"] = {"m1": {"data": "x"}}

        await store.dispatch("INSPECTOR_PURGED_STALE", {"inspector_id": None})
        # Both are keys _build_initial_state establishes, so each is emptied
        # rather than removed.
        assert store.state["components"] == {}
        assert store.state["modals"] == {}

    async def test_missing_inspector_id_key_is_noop(self):
        store = get_store()
        store.state["components"] = {"c1": {"view_id": "some_view"}}

        await store.dispatch("INSPECTOR_PURGED_STALE", {})
        # Defensive guard: empty payload is a no-op.
        assert store.state.get("components") == {"c1": {"view_id": "some_view"}}

    async def test_present_inspector_id_preserves_matching_rows(self):
        store = get_store()
        store.state["components"] = {
            "c1": {"view_id": "keep_me"},
            "c2": {"view_id": "drop_me"},
        }

        await store.dispatch("INSPECTOR_PURGED_STALE", {"inspector_id": "keep_me"})
        assert store.state.get("components") == {"c1": {"view_id": "keep_me"}}


# // ========================================( DevToolsCog )======================================== // #


class TestDevToolsCogReset:
    """Reset command correctness: shape helper, observability, failure counting."""

    def _make_ctx(self):
        ctx = MagicMock()
        ctx.send = AsyncMock()
        ctx.defer = AsyncMock()
        return ctx

    async def test_reset_uses_build_initial_state_helper(self):
        from cascadeui.state.store import StateStore

        store = get_store()
        store.state["sessions"] = {"s1": {"members": []}}
        store.state["application"]["custom_slot"] = {"x": 1}

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.reset.callback(cog, ctx, confirm=True)

        assert store.state == StateStore._build_initial_state()

    async def test_reset_waits_for_a_reducer_awaiting_in_another_task(self):
        # The reset landed while the reducer awaited, and its result, read
        # before the reset, brought the cleared state back.
        from cascadeui.state.store import StateStore

        store = get_store()
        started, release = asyncio.Event(), asyncio.Event()

        async def slow(action, state):
            started.set()
            await release.wait()
            return {**state, "application": {**state.get("application", {}), "stale": 1}}

        store._register_reducer("SLOW", slow)
        pending = asyncio.ensure_future(store.dispatch("SLOW", {}))
        await asyncio.wait_for(started.wait(), 2)
        cog = DevToolsCog(bot=MagicMock())
        resetting = asyncio.ensure_future(cog.reset.callback(cog, self._make_ctx(), confirm=True))
        await asyncio.sleep(0.01)
        release.set()
        await asyncio.wait_for(asyncio.gather(pending, resetting), 2)

        assert store.state == StateStore._build_initial_state()

    async def test_reset_invalidates_computed_cache(self):
        from cascadeui.state.computed import _SENTINEL, ComputedValue

        store = get_store()
        cv = ComputedValue("test_reset_cv", lambda s: 1, lambda x: x * 10)
        store._computed["test_reset_cv"] = cv
        cv.get(store.state)
        assert cv._last_input is not _SENTINEL

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.reset.callback(cog, ctx, confirm=True)

        assert cv._last_input is _SENTINEL
        store._computed.pop("test_reset_cv", None)

    async def test_reset_clears_last_selected_memo(self):
        store = get_store()
        store._last_selected["sub_x"] = {"stale": True}

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.reset.callback(cog, ctx, confirm=True)

        assert "sub_x" not in store._last_selected

    async def test_reset_counts_exit_failures(self):
        store = get_store()
        failing_view = MagicMock()
        failing_view.exit = AsyncMock(side_effect=RuntimeError("boom"))
        failing_view._torn_down.return_value = False
        store._active_views["failing_v"] = failing_view

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.reset.callback(cog, ctx, confirm=True)

        sent = ctx.send.call_args[0][0]
        assert "1 view exit(s) failed" in sent

    async def test_reset_rebuilds_the_registry_mirror_from_surviving_rows(self):
        """Rows the exit loop did not delete are still on disk, and a mirror
        that forgot them retires nothing when their key is exited later."""
        from cascadeui.persistence.manager import PersistenceManager

        store = get_store()
        store._active_views.clear()
        manager = PersistenceManager(store=store)
        manager._registry_rows = [
            {
                "persistence_key": "survivor",
                "view_class": "Panel",
                "message_id": 111,
                "channel_id": 2,
                "guild_id": None,
                "user_id": None,
                "created_at": 1,
            }
        ]
        store.persistence_manager = manager

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        try:
            await cog.reset.callback(cog, ctx, confirm=True)
        finally:
            del store.persistence_manager

        assert store.state["persistent_views"]["survivor"]["message_id"] == "111"

    async def test_reset_requires_confirm(self):
        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.reset.callback(cog, ctx, confirm=False)

        sent = ctx.send.call_args[0][0]
        assert "reset confirm:True" in sent


class TestDevToolsCogExitAll:
    """exit_all failure reporting."""

    def _make_ctx(self):
        ctx = MagicMock()
        ctx.send = AsyncMock()
        ctx.defer = AsyncMock()
        ctx.guild = None  # DM / no guild scope -- exercise the exit-all path
        return ctx

    async def test_exit_all_reports_failures(self):
        class _Broken(RenderableLayoutView):
            async def exit(self, delete_message=None):
                raise RuntimeError("nope")

        store = get_store()
        store._active_views.clear()
        good = RenderableLayoutView(interaction=_make_interaction(user_id=1, guild_id=100))
        await good.send()
        bad = _Broken(interaction=_make_interaction(user_id=2, guild_id=100))
        await bad.send()

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.exit_all.callback(cog, ctx)

        sent = ctx.send.call_args[0][0]
        assert "Exited 1 view(s)" in sent
        assert "1 failed" in sent
        assert good._torn_down()

    async def test_exit_all_silent_when_no_failures(self):
        store = get_store()
        store._active_views.clear()

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.exit_all.callback(cog, ctx)

        sent = ctx.send.call_args[0][0]
        assert "failed" not in sent


class TestDevToolsCogExitAndClear:
    """``exit`` and ``clear`` close live views, not only ghost rows."""

    @staticmethod
    def _ctx():
        ctx = MagicMock()
        ctx.send = AsyncMock()
        ctx.defer = AsyncMock()
        return ctx

    async def test_exit_by_a_partial_id_closes_the_live_view(self):
        view = RenderableLayoutView(interaction=_make_interaction())
        await view.send()
        cog = DevToolsCog(bot=MagicMock())
        ctx = self._ctx()

        await cog.exit_view.callback(cog, ctx, view.id[:8])

        assert view._torn_down()
        assert "Exited live" in ctx.send.call_args[0][0]

    async def test_clear_closes_the_sessions_live_views(self):
        view = RenderableLayoutView(interaction=_make_interaction())
        await view.send()
        cog = DevToolsCog(bot=MagicMock())
        ctx = self._ctx()

        await cog.clear_session.callback(cog, ctx, view.session_id)

        assert view._torn_down()
        assert "1 view(s) exited" in ctx.send.call_args[0][0]


class TestDevToolsCogGuildScope:
    """views / sessions / exitall scope to the executing guild."""

    def _ctx(self, guild_id=100):
        ctx = MagicMock()
        ctx.send = AsyncMock()
        ctx.defer = AsyncMock()
        if guild_id is None:
            ctx.guild = None
        else:
            ctx.guild = MagicMock()
            ctx.guild.id = guild_id
        return ctx

    def test_scope_guild_returns_id(self):
        assert DevToolsCog._scope_guild(self._ctx(42)) == 42

    def test_scope_guild_dm_returns_none(self):
        assert DevToolsCog._scope_guild(self._ctx(None)) is None

    async def test_list_views_scopes_to_guild(self):
        store = get_store()
        store._active_views.clear()
        store.state["views"] = {
            "v_here": {"id": "v_here", "type": "CounterView", "guild_id": 100},
            "v_other": {"id": "v_other", "type": "CounterView", "guild_id": 200},
        }
        cog = DevToolsCog(bot=MagicMock())
        ctx = self._ctx(100)
        await cog.list_views.callback(cog, ctx)
        sent = ctx.send.call_args[0][0]
        assert "1 view(s)" in sent
        assert "v_here" in sent
        assert "v_other" not in sent

    @staticmethod
    def _counted():
        class _Counted(RenderableLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.exits = 0

            async def exit(self, delete_message=None):
                self.exits += 1
                return await super().exit(delete_message)

        return _Counted

    async def test_exitall_scopes_to_guild(self):
        store = get_store()
        store._active_views.clear()
        counted = self._counted()
        here = counted(interaction=_make_interaction(user_id=1, guild_id=100))
        await here.send()
        other = counted(interaction=_make_interaction(user_id=1, guild_id=200))
        await other.send()

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._ctx(100)
        await cog.exit_all.callback(cog, ctx)

        assert here.exits == 1
        assert other.exits == 0
        assert not other._torn_down()

    async def test_exitall_skips_a_view_an_earlier_exit_cascaded_to(self):
        """The snapshot predates the first exit, and exiting a parent exits
        the children attached to it."""
        store = get_store()
        store._active_views.clear()
        counted = self._counted()
        parent = counted(interaction=_make_interaction(user_id=1, guild_id=100))
        await parent.send()
        child = counted(interaction=_make_interaction(user_id=1, guild_id=100), parent=parent)
        await child.send()

        cog = DevToolsCog(bot=MagicMock())
        await cog.exit_all.callback(cog, self._ctx(100))

        assert parent.exits == 1
        # Once, from the parent's cascade: the loop found it torn down.
        assert child.exits == 1

    async def test_exitall_exits_the_view_a_push_in_flight_hands_over_to(self):
        """A view mid-push when the snapshot was taken hands its message to
        the destination while its exit waits; the destination is the view
        on screen, so it is the one exited."""
        from discord.ui import Button

        class _Next(RenderableLayoutView):
            pass

        store = get_store()
        store._active_views.clear()
        source = RenderableLayoutView(interaction=_make_interaction(user_id=1, guild_id=100))
        await source.send()
        gate = asyncio.Event()
        message = source._message

        async def channel_edit(**kwargs):
            if kwargs.get("view") is source:
                await gate.wait()
            return message

        # An edit of the source in flight holds its push before the
        # destination exists, so the snapshot holds the source alone.
        message.edit = AsyncMock(side_effect=channel_edit)
        source.add_item(ActionRow(Button(label="x", custom_id="x")))
        refreshing = asyncio.create_task(source.refresh())
        for _ in range(5):
            await asyncio.sleep(0)
        push = asyncio.create_task(
            source.push(_Next, interaction=_make_interaction(user_id=1, guild_id=100))
        )
        for _ in range(5):
            await asyncio.sleep(0)

        cog = DevToolsCog(bot=MagicMock())
        exiting = asyncio.create_task(cog.exit_all.callback(cog, self._ctx(100)))
        for _ in range(5):
            await asyncio.sleep(0)
        gate.set()
        await refreshing
        destination = await push
        await exiting

        assert source._successor is destination
        assert destination._torn_down()
        assert not any(not v.is_finished() for v in store._active_views.values())


class TestDevToolsCogGroupListing:
    """Group callback auto-derives command listing from cascadeui_group.commands."""

    async def test_listing_includes_every_subcommand(self):
        cog = DevToolsCog(bot=MagicMock())
        ctx = MagicMock()
        ctx.send = AsyncMock()
        ctx.defer = AsyncMock()

        await cog.cascadeui_group.callback(cog, ctx)

        sent = ctx.send.call_args[0][0]
        subcommand_names = {c.name for c in cog.cascadeui_group.commands}
        assert subcommand_names
        for name in subcommand_names:
            assert f"/cascadeui {name}" in sent


class TestDevToolsCogOwnerToolMarker:
    """DevToolsCog carries a readable owner-tool marker for consumer routing."""

    def test_class_marker_is_true(self):
        assert DevToolsCog.is_owner_tool is True

    def test_instance_marker_via_getattr(self):
        cog = DevToolsCog(bot=MagicMock())
        # Consumers read it without subclassing or matching the class name.
        assert getattr(cog, "is_owner_tool", False) is True

    def test_slash_commands_hidden_from_non_admins(self):
        import discord

        # default_permissions() (= Permissions.none) hides /cascadeui from
        # non-admin members in the slash picker; is_owner() still gates
        # execution and the prefix form stays available to the owner.
        app_command = DevToolsCog.cascadeui_group.app_command
        assert app_command.default_permissions == discord.Permissions.none()


class TestDevToolsCogListDisplayCap:
    """_LIST_DISPLAY_CAP is unified across views and sessions commands."""

    def test_cap_constant_is_exported(self):
        from cascadeui.devtools import _LIST_DISPLAY_CAP

        assert isinstance(_LIST_DISPLAY_CAP, int)
        assert _LIST_DISPLAY_CAP > 0


class TestDevToolsCogRegistryCommands:
    """persistent / scoped / computed / middleware / unreachable introspection."""

    def _make_ctx(self):
        ctx = MagicMock()
        ctx.send = AsyncMock()
        ctx.defer = AsyncMock()
        return ctx

    async def test_persistent_lists_the_bots_classes_and_counts_the_librarys(self, monkeypatch):
        """The library's four persistent bases were listed on every bot as its own."""
        from cascadeui.views import persistent

        ticket = type("TicketPanel", (), {"__module__": "bot.cogs.tickets"})
        # Only the library's entries: other test modules register their own classes.
        registry = {
            key: cls
            for key, cls in persistent._persistent_view_classes.items()
            if cls.__module__.startswith("cascadeui.")
        }
        library = len(registry)
        assert library
        registry["bot.cogs.tickets.TicketPanel"] = ticket
        monkeypatch.setattr(persistent, "_persistent_view_classes", registry)

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.list_persistent.callback(cog, ctx)

        sent = ctx.send.call_args[0][0]
        assert sent.splitlines() == [
            "**1 persistent class(es)**",
            "`TicketPanel` -- bot.cogs.tickets.TicketPanel",
            f"*and {library} library class(es)*",
        ]

    async def test_persistent_with_only_the_librarys_classes(self, monkeypatch):
        from cascadeui.views import persistent

        registry = {
            key: cls
            for key, cls in persistent._persistent_view_classes.items()
            if cls.__module__.startswith("cascadeui.")
        }
        monkeypatch.setattr(persistent, "_persistent_view_classes", registry)

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.list_persistent.callback(cog, ctx)

        sent = ctx.send.call_args[0][0]
        assert sent.splitlines() == [
            "No persistent view classes registered by this bot.",
            f"*and {len(registry)} library class(es)*",
        ]

    async def test_unreachable_reports_no_backlog(self):
        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        manager = MagicMock()
        manager.unreachable_since = {}
        get_store().persistence_manager = manager
        try:
            await cog.unreachable.callback(cog, ctx)
        finally:
            del get_store().persistence_manager

        assert "No unreachable registry rows" in ctx.send.call_args[0][0]

    async def test_unreachable_lists_the_backlog_with_ages(self):
        """Ages come from the stamp, so a day-old row reads as a day old."""
        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        manager = MagicMock()
        manager.unreachable_since = {"panel_a": int(time.time()) - 86400 * 3}
        get_store().persistence_manager = manager
        try:
            await cog.unreachable.callback(cog, ctx)
        finally:
            del get_store().persistence_manager

        sent = ctx.send.call_args[0][0]
        assert "panel_a" in sent
        assert "3d" in sent

    async def test_unreachable_prunes_when_given_a_cutoff(self):
        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        manager = MagicMock()
        manager.prune_unreachable = AsyncMock(
            return_value={"pruned": ["a", "b"], "recovered": ["c"], "kept": []}
        )
        get_store().persistence_manager = manager
        try:
            await cog.unreachable.callback(cog, ctx, prune_older_than_days=30)
        finally:
            del get_store().persistence_manager

        # The prune re-checks every candidate against Discord, one fetch per
        # row. A slash command has no auto-defer backstop, so the ack has to
        # be explicit or a real backlog crosses the 3s wall. Asserted because
        # a mocked ctx.send succeeds whether or not the slot was acked, which
        # is what let this ship missing.
        ctx.defer.assert_awaited_once_with(ephemeral=True)
        manager.prune_unreachable.assert_awaited_once_with(older_than_days=30)
        sent = ctx.send.call_args[0][0]
        assert "Pruned 2" in sent and "recovered 1" in sent

    async def test_unreachable_surfaces_a_rejected_cutoff(self):
        """prune_unreachable validates its argument; the command reports it
        rather than letting the traceback reach the invoking user."""
        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        manager = MagicMock()
        manager.prune_unreachable = AsyncMock(side_effect=ValueError("must be an int"))
        get_store().persistence_manager = manager
        try:
            await cog.unreachable.callback(cog, ctx, prune_older_than_days=-1)
        finally:
            del get_store().persistence_manager

        assert "must be an int" in ctx.send.call_args[0][0]

    async def test_unreachable_answers_when_the_backend_fails(self):
        """A backend error reading the registry escaped the command after its
        defer, so the invoking user's interaction was never answered."""
        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        manager = MagicMock()
        manager.prune_unreachable = AsyncMock(side_effect=OSError("database is locked"))
        get_store().persistence_manager = manager
        try:
            await cog.unreachable.callback(cog, ctx, prune_older_than_days=30)
        finally:
            del get_store().persistence_manager

        assert "database is locked" in ctx.send.call_args[0][0]

    async def test_unreachable_without_persistence_configured(self):
        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        store = get_store()
        had = hasattr(store, "persistence_manager")
        if had:
            del store.persistence_manager
        await cog.unreachable.callback(cog, ctx)

        assert "Persistence is not configured" in ctx.send.call_args[0][0]

    async def test_scoped_reports_empty_when_bucket_missing(self):
        store = get_store()
        store.state["application"].pop("totally_absent_slot", None)

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.list_scoped.callback(cog, ctx, slot_name="totally_absent_slot")

        sent = ctx.send.call_args[0][0]
        assert "empty" in sent or "not a scoped" in sent

    async def test_scoped_groups_keys_by_scope_kind(self):
        """Keys come from scope_key(): a fixture that wrote its own user_guild
        key matched the command's guess at the shape and hid a miscount."""
        store = get_store()
        key = StateStore.scope_key
        store.state["application"]["devtool_test_slot"] = {
            key("user", user_id=1): {"a": 1},
            key("user", user_id=2): {"a": 2},
            key("guild", guild_id=10): {"b": 3},
            key("user_guild", user_id=1, guild_id=10): {"c": 4},
            key("global"): {"d": 5},
            "weird_key": {"e": 6},
        }

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.list_scoped.callback(cog, ctx, slot_name="devtool_test_slot")

        sent = ctx.send.call_args[0][0]
        assert "`user`: 2" in sent
        assert "`guild`: 1" in sent
        assert "`user_guild`: 1" in sent
        assert "`global`: 1" in sent
        assert "`other`: 1" in sent

        store.state["application"].pop("devtool_test_slot", None)

    async def test_scoped_counts_a_slot_keyed_by_ints_as_other(self):
        """A slot keyed by guild id ints, as the guild-keyed examples key
        theirs, raised AttributeError where the docstring promised `other`."""
        store = get_store()
        store.state["application"]["devtool_test_slot"] = {123: {"a": 1}, 456: {"a": 2}}

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        try:
            await cog.list_scoped.callback(cog, ctx, slot_name="devtool_test_slot")
        finally:
            store.state["application"].pop("devtool_test_slot", None)

        assert "`other`: 2" in ctx.send.call_args[0][0]

    async def test_computed_lists_registrations(self):
        store = get_store()

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.list_computed.callback(cog, ctx, name=None)

        sent = ctx.send.call_args[0][0]
        if store._computed:
            assert "computed value(s)" in sent
        else:
            assert "No @computed values registered" in sent

    async def test_computed_detail_by_name(self):
        from cascadeui.state.computed import ComputedValue

        store = get_store()
        cv = ComputedValue("devtool_probe", lambda s: 7, lambda x: x + 1)
        store._computed["devtool_probe"] = cv

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.list_computed.callback(cog, ctx, name="devtool_probe")

        sent = ctx.send.call_args[0][0]
        assert "devtool_probe" in sent
        assert "8" in sent
        store._computed.pop("devtool_probe", None)

    async def test_computed_unknown_name_reports_missing(self):
        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.list_computed.callback(cog, ctx, name="nonexistent_cv_xyz")

        sent = ctx.send.call_args[0][0]
        assert "No computed named" in sent

    async def test_middleware_lists_in_pipeline_order(self):
        store = get_store()
        store._middleware.clear()

        class Mw1:
            async def __call__(self, action, state, next_fn):
                return await next_fn(action, state)

        class Mw2:
            async def __call__(self, action, state, next_fn):
                return await next_fn(action, state)

        store._middleware.append(Mw1())
        store._middleware.append(Mw2())

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.list_middleware.callback(cog, ctx)

        sent = ctx.send.call_args[0][0]
        assert "`Mw1`" in sent
        assert "`Mw2`" in sent
        assert sent.index("Mw1") < sent.index("Mw2")

        store._middleware.clear()

    async def test_a_function_middleware_is_listed_by_its_name(self):
        """It was listed as `function`, while the Config tab named it."""
        import functools

        store = get_store()
        store._middleware.clear()

        async def tally(action, state, next_fn):
            return await next_fn(action, state)

        async def audit(action, state, next_fn, *, channel):
            return await next_fn(action, state)

        store._middleware.append(tally)
        store._middleware.append(functools.partial(audit, channel="log"))

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.list_middleware.callback(cog, ctx)
        sent = ctx.send.call_args[0][0]
        assert "1. `tally`" in sent and "2. `audit`" in sent

        view = InspectorView(interaction=_make_interaction())
        assert "**Middleware:** tally, audit" in _texts(await view.build_config())
        store._middleware.clear()

    async def test_middleware_empty_reports_none(self):
        store = get_store()
        store._middleware.clear()

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.list_middleware.callback(cog, ctx)

        sent = ctx.send.call_args[0][0]
        assert "No middleware" in sent


class TestDevToolsCogDiagnosticCommands:
    """history / perf / trace / subscribers diagnostic commands."""

    def _make_ctx(self):
        ctx = MagicMock()
        ctx.send = AsyncMock()
        ctx.defer = AsyncMock()
        return ctx

    async def test_history_empty_reports_none(self):
        store = get_store()
        store.history.clear()

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.show_history.callback(cog, ctx)

        sent = ctx.send.call_args[0][0]
        assert "No actions" in sent

    async def test_history_shows_recent_actions(self):
        store = get_store()
        store.history.clear()
        store.history.append({"type": "A", "source": "src1"})
        store.history.append({"type": "B", "source": "src2"})

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.show_history.callback(cog, ctx, limit=10)

        sent = ctx.send.call_args[0][0]
        assert "`A`" in sent
        assert "`B`" in sent
        assert "src1" in sent
        store.history.clear()

    async def test_history_clamps_limit(self):
        store = get_store()
        store.history.clear()
        for i in range(5):
            store.history.append({"type": f"T{i}", "source": "s"})

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.show_history.callback(cog, ctx, limit=2)

        sent = ctx.send.call_args[0][0]
        assert "`T4`" in sent
        assert "`T3`" in sent
        assert "`T0`" not in sent
        store.history.clear()

    async def test_perf_on_off_status_clear(self):
        cog = DevToolsCog(bot=MagicMock())

        for action, expected in [
            ("on", "enabled"),
            ("status", "enabled"),
            ("off", "disabled"),
            ("status", "disabled"),
            ("clear", "cleared"),
        ]:
            ctx = self._make_ctx()
            await cog.toggle_perf.callback(cog, ctx, action=action)
            sent = ctx.send.call_args[0][0].lower()
            assert expected in sent

    async def test_perf_unknown_action_reports_usage(self):
        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.toggle_perf.callback(cog, ctx, action="frobnicate")

        sent = ctx.send.call_args[0][0]
        assert "Unknown action" in sent
        assert "on" in sent

    async def test_trace_status_default(self):
        from cascadeui.tracing import _uninstall_viewstore_trace

        _uninstall_viewstore_trace()
        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.toggle_trace.callback(cog, ctx, action="status")

        sent = ctx.send.call_args[0][0]
        assert "disabled" in sent

    async def test_trace_on_off_cycle(self):
        from cascadeui.tracing import _uninstall_viewstore_trace

        _uninstall_viewstore_trace()
        cog = DevToolsCog(bot=MagicMock())

        ctx = self._make_ctx()
        await cog.toggle_trace.callback(cog, ctx, action="on")
        assert "enabled" in ctx.send.call_args[0][0]

        ctx = self._make_ctx()
        await cog.toggle_trace.callback(cog, ctx, action="off")
        assert "disabled" in ctx.send.call_args[0][0]

    async def test_subscribers_empty(self):
        store = get_store()
        store.subscribers.clear()

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.list_subscribers.callback(cog, ctx)

        sent = ctx.send.call_args[0][0]
        assert "No subscribers" in sent

    async def test_subscribers_lists_with_filter_shape(self):
        store = get_store()
        store.subscribers.clear()
        store.subscribers["sub_without_filter"] = (lambda s: None, None, None)
        store.subscribers["sub_with_filter"] = (lambda s: None, {"A", "B"}, None)

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.list_subscribers.callback(cog, ctx)

        sent = ctx.send.call_args[0][0]
        assert "all actions" in sent
        assert "`sub_with_filter` -- A, B" in sent
        store.subscribers.clear()

    async def test_a_filter_names_its_actions_so_a_reader_can_find_one(self):
        """It printed a count, which cannot say whether a view hears the action
        a reader is chasing. Names are escaped, and a long filter is cut."""
        store = get_store()
        store.subscribers.clear()
        many = {f"SCORE_CHANGED_{i:02}" for i in range(12)}
        for n in range(15):
            store.subscribers[f"view_{n}"] = (lambda s: None, many, None)

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.list_subscribers.callback(cog, ctx)

        sent = ctx.send.call_args[0][0]
        assert "`view_0` -- SCORE\\_CHANGED\\_00, SCORE\\_CHANGED\\_01," in sent
        assert "more" in sent
        assert len(sent) <= 2000
        store.subscribers.clear()

    async def test_a_subscriber_with_an_empty_filter_hears_only_its_own_undo(self):
        """A view's default filter is empty, and the listing said it heard every action."""
        store = get_store()
        store.subscribers.clear()
        store.subscribers["quiet"] = (lambda s: None, frozenset(), None)

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.list_subscribers.callback(cog, ctx)

        sent = ctx.send.call_args[0][0]
        assert "`quiet` -- its own undo only" in sent
        assert "all actions" not in sent
        store.subscribers.clear()

    async def test_history_shows_a_dash_for_an_action_with_no_source(self):
        store = get_store()
        store.history.clear()
        store.history.append({"type": "SESSION_CREATED", "source": None})

        cog = DevToolsCog(bot=MagicMock())
        ctx = self._make_ctx()
        await cog.show_history.callback(cog, ctx, limit=5)

        assert "`SESSION_CREATED` src=`-`" in ctx.send.call_args[0][0]
        store.history.clear()


class TestTracingAClickNothingHolds:
    """discord.py drops a click whose ``custom_id`` no control has without a word, and
    the tracer said nothing either, though that is the click a restart loses."""

    @pytest.fixture
    def routed(self, caplog):
        import logging
        import re

        from discord.ui.view import ViewStore

        from cascadeui.tracing import _install_viewstore_trace, _uninstall_viewstore_trace

        _install_viewstore_trace()
        caplog.set_level(logging.WARNING, logger="cascadeui.tracing")
        store = ViewStore(MagicMock())
        store._views[5] = {(2, "desk:open"): MagicMock()}
        store._dynamic_items[re.compile(r"ticket:close:[0-9]+")] = MagicMock()
        store.dispatch_dynamic_items = MagicMock()

        def click(custom_id):
            store.dispatch_view(2, custom_id, MagicMock(message=MagicMock(id=5)))
            return [record.getMessage() for record in caplog.records]

        yield click
        _uninstall_viewstore_trace()

    def test_a_click_no_control_has_is_logged_with_the_ids_it_could_have_been(self, routed):
        (line,) = routed("desk:old")
        assert "custom_id='desk:old'" in line and "'desk:open'" in line

    def test_a_click_on_a_dynamic_button_is_not_logged(self, routed):
        assert routed("ticket:close:4521") == []
