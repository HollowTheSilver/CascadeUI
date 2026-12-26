"""Tests for the StateStore dispatch, subscribe, and reducer system."""

import asyncio
import copy
import functools
import logging
import time
from types import SimpleNamespace

import pytest
from helpers import NoWalk

import cascadeui.state.store as store_module
from cascadeui.state.middleware import UndoMiddleware
from cascadeui.state.singleton import get_store
from cascadeui.state.store import _CURRENT_REDUCER_MS, StateStore


class TestStateStoreSingleton:
    """StateStore is a singleton with a well-defined initial state shape."""

    def test_returns_same_instance(self):
        a = StateStore()
        b = StateStore()
        assert a is b

    def test_get_store_returns_singleton(self):
        store = get_store()
        assert isinstance(store, StateStore)
        assert store is get_store()

    def test_persistence_manager_reads_none_before_persistence_is_installed(self):
        """Reading it on a bot without persistence raised AttributeError."""
        StateStore._instance = None
        store = StateStore()
        assert store.persistence_manager is None

    def test_initial_state_has_required_keys(self):
        store = get_store()
        assert "sessions" in store.state
        assert "views" in store.state
        assert "components" in store.state
        assert "application" in store.state

    def test_build_initial_state_returns_canonical_shape(self):
        shape = StateStore._build_initial_state()
        assert shape == {
            "sessions": {},
            "views": {},
            "components": {},
            "modals": {},
            "application": {},
            "persistent_views": {},
        }

    def test_the_canonical_shape_covers_every_slot_a_reducer_writes(self):
        """A rebuild that drops a slot is how a reset leaves rows on disk that
        nothing in the process knows about."""
        shape = StateStore._build_initial_state()
        store = get_store()
        for slot in ("sessions", "views", "components", "modals", "persistent_views"):
            assert slot in shape, slot
            assert slot in store.state, slot

    def test_build_initial_state_returns_fresh_dict(self):
        a = StateStore._build_initial_state()
        b = StateStore._build_initial_state()
        assert a == b
        assert a is not b
        a["sessions"]["x"] = 1
        assert "x" not in b["sessions"]

    def test_init_uses_build_initial_state(self):
        store = get_store()
        # Reset to a known shape, verify it matches the helper output.
        store.state = StateStore._build_initial_state()
        assert store.state == StateStore._build_initial_state()


class TestGetActiveViews:
    """Public read-only accessor for the active view registry."""

    def test_returns_mapping_view_reflecting_registry(self):
        store = get_store()
        store._active_views.clear()
        view = object()
        store._active_views["v1"] = view
        mapping = store.get_active_views()
        assert mapping["v1"] is view
        assert len(mapping) == 1

    def test_is_live_not_snapshot(self):
        store = get_store()
        store._active_views.clear()
        mapping = store.get_active_views()
        assert len(mapping) == 0
        store._active_views["v1"] = object()
        assert "v1" in mapping

    def test_rejects_mutation(self):
        store = get_store()
        store._active_views.clear()
        mapping = store.get_active_views()
        with pytest.raises(TypeError):
            mapping["v1"] = object()


class TestGetActiveView:
    """The live view holding a ``persistence_key``: the registration owner
    while several unfinished views share the key, never a finished one, and
    available whether or not persistence is installed."""

    @staticmethod
    def _message(message_id):
        from unittest.mock import AsyncMock, MagicMock

        message = MagicMock()
        message.id = message_id
        message.guild = None
        message.channel.id = 2
        message.edit = AsyncMock()
        message.delete = AsyncMock()
        return message

    @staticmethod
    def _panel_class():
        import discord

        from cascadeui.views.persistent import PersistentLayoutView

        class _LookupPanel(PersistentLayoutView):
            retire_previous_on_send = False

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.add_item(
                    discord.ui.ActionRow(discord.ui.Button(label="Go", custom_id="lookup:go"))
                )

        return _LookupPanel

    def test_an_unknown_key_returns_none(self):
        assert get_store().get_active_view(persistence_key="nothing:here") is None

    async def test_the_registration_owner_wins_over_a_panel_that_still_holds_the_key(self):
        """Under `retire_previous_on_send = False` a superseded panel keeps the
        key while the registration has moved on. The view on the registered
        message is the answer; the superseded panel must not shadow it."""
        from helpers import RenderableLayoutView

        store = get_store()
        cls = self._panel_class()
        panels = []
        for message_id in (111, 222):
            panel = cls(user_id=1, guild_id=2, persistence_key="lookup:owner")
            panel._message = self._message(message_id)
            store._register_view(panel)
            await panel._register_state()
            await panel._register_persistent(panel._message)
            panels.append(panel)
        old, new = panels
        child = await new.push(RenderableLayoutView)

        assert not old.is_finished()  # the opt-out keeps it live
        assert store.get_active_view(persistence_key="lookup:owner") is child

    async def test_a_panel_that_pushed_is_found_through_the_view_on_its_message(self):
        """Navigation replaces the instance, so the key is held by a view
        carrying the registration id and no key. The prune pre-flight and the
        swap idiom both want that view, and the store's own live-key rule
        counts it, so this answers the same way."""
        from helpers import RenderableLayoutView, make_interaction

        store = get_store()
        panel = self._panel_class()(interaction=make_interaction(), persistence_key="lookup:push")
        await panel.send()
        child = await panel.push(RenderableLayoutView)

        assert panel.id not in store._active_views
        assert store.get_active_view(persistence_key="lookup:push") is child
        assert "lookup:push" in store._live_persistence_keys()

    async def test_a_view_a_push_is_still_bringing_in_is_not_returned(self):
        """Mid-push the lookup answered with the arriving view, which the push
        can still discard, while the view on screen was the one pushing."""
        import asyncio

        from helpers import RenderableLayoutView, make_interaction

        store = get_store()
        panel = self._panel_class()(interaction=make_interaction(), persistence_key="lookup:nest")
        await panel.send()
        child = await panel.push(RenderableLayoutView)
        gate, entered = asyncio.Event(), asyncio.Event()

        class _Loading(RenderableLayoutView):
            async def on_load(self):
                entered.set()
                await gate.wait()

        pushing = asyncio.create_task(child.push(_Loading, interaction=make_interaction()))
        await asyncio.wait_for(entered.wait(), 1)
        try:
            assert store.get_active_view(persistence_key="lookup:nest") is child
        finally:
            gate.set()
            await pushing

    async def test_a_sent_panel_is_found_by_its_key_and_not_by_its_id(self):
        from helpers import make_interaction

        store = get_store()
        view = self._panel_class()(interaction=make_interaction(), persistence_key="lookup:sent")
        await view.send()

        assert store.get_active_view(persistence_key="lookup:sent") is view
        assert store.get_active_view(persistence_key=view.id) is None

    async def test_a_stopped_holder_is_not_returned(self):
        store = get_store()
        view = self._panel_class()(persistence_key="lookup:stopped")
        store._register_view(view)
        view.stop()

        assert store.get_active_view(persistence_key="lookup:stopped") is None

    async def test_the_registration_owner_wins_through_a_swap(self):
        store = get_store()
        cls = self._panel_class()
        old = cls(persistence_key="lookup:swap")
        old._message = self._message(111)
        store._register_view(old)
        await old._register_persistent(old._message)

        new = cls(persistence_key="lookup:swap")
        new._message = self._message(999)
        store._register_view(new)
        # Registered but not yet recorded as the owner: the old panel is still on screen.
        assert store.get_active_view(persistence_key="lookup:swap") is old

        await new._register_persistent(new._message)
        assert store.get_active_view(persistence_key="lookup:swap") is new

        await new.exit(delete_message=True)
        # The registration itself went back to the old panel, not only the lookup,
        # which would return the sole remaining holder either way.
        assert store.state["persistent_views"]["lookup:swap"]["message_id"] == "111"
        assert store.get_active_view(persistence_key="lookup:swap") is old

    def test_with_no_registration_the_newest_holder_wins(self):
        from helpers import RenderableLayoutView

        store = get_store()
        older = RenderableLayoutView(persistence_key="slot:shared")
        newer = RenderableLayoutView(persistence_key="slot:shared")
        store._register_view(older)
        store._register_view(newer)

        assert store.get_active_view(persistence_key="slot:shared") is newer

    def test_a_keyed_non_persistent_view_is_found(self):
        from helpers import RenderableLayoutView

        store = get_store()
        view = RenderableLayoutView(persistence_key="slot:7")
        store._register_view(view)

        assert store.get_active_view(persistence_key="slot:7") is view

    def test_the_key_is_keyword_only(self):
        with pytest.raises(TypeError):
            get_store().get_active_view("positional:key")


class TestLivePersistenceKeys:
    """The registry keys a live persistent panel owns, which reattach re-drives
    and the unreachable prune must leave alone."""

    def test_a_pushed_child_keeps_its_panels_key_live(self):
        """The child shows the panel's message and carries its registration id,
        but not its key, which the panel took with it."""
        from helpers import RenderableLayoutView

        store = get_store()
        store.state["persistent_views"] = {"panel:pushed": {"message_id": "999"}}
        child = RenderableLayoutView()
        child._registry_message_id = "999"
        store._register_view(child)

        assert "panel:pushed" in store._live_persistence_keys()

    def test_a_keyed_non_persistent_view_protects_no_row(self):
        from helpers import RenderableLayoutView

        store = get_store()
        store._register_view(RenderableLayoutView(persistence_key="panel:coincidence"))

        assert "panel:coincidence" not in store._live_persistence_keys()

    async def test_a_stopped_panel_protects_no_row(self):
        store = get_store()
        view = TestGetActiveView._panel_class()(persistence_key="panel:stopped")
        store._register_view(view)
        view.stop()

        assert "panel:stopped" not in store._live_persistence_keys()

    async def test_a_sent_panel_protects_another_row_naming_its_message(self):
        """Two rows can name one message (a key renamed between versions leaves
        the old row behind). The send stamps the registration id after the view
        registers, so the message index has to learn it at the stamp."""
        from helpers import make_interaction

        store = get_store()
        panel = TestGetActiveView._panel_class()(
            interaction=make_interaction(), persistence_key="panel:renamed"
        )
        await panel.send()
        store.state["persistent_views"]["panel:old-name"] = {
            "message_id": panel._registry_message_id
        }

        assert panel._registry_message_id is not None
        assert "panel:old-name" in store._live_persistence_keys()


class TestRegistryLookupIndex:
    """The key and registration-message indexes behind ``get_active_view``
    agree with the registry at every write, and the lookups read them instead
    of walking every live view."""

    def test_registering_and_unregistering_maintain_both_indexes(self):
        from helpers import RenderableLayoutView

        store = get_store()
        view = RenderableLayoutView(persistence_key="idx:both")
        view._registry_message_id = "111"
        store._register_view(view)

        assert store._views_for_key("idx:both") == [view]
        assert store._views_for_message("111") == [view]

        store._unregister_view(view.id)
        assert store._views_for_key("idx:both") == []
        assert store._views_for_message("111") == []
        # Emptied buckets are dropped, not left behind as empty lists.
        assert "idx:both" not in store._views_by_key
        assert "111" not in store._views_by_message

    def test_an_id_stamped_after_registering_moves_between_buckets(self):
        from helpers import RenderableLayoutView

        store = get_store()
        view = RenderableLayoutView()
        store._register_view(view)

        view._registry_message_id = "111"
        assert store._views_for_message("111") == [view]

        view._registry_message_id = "222"
        assert store._views_for_message("111") == []
        assert store._views_for_message("222") == [view]

        view._registry_message_id = None
        assert store._views_by_message == {}

    def test_an_id_stamped_before_registering_is_indexed_at_registration(self):
        from helpers import RenderableLayoutView

        store = get_store()
        view = RenderableLayoutView()
        view._registry_message_id = "111"
        # An unregistered view is not an answer, so the stamp alone indexes nothing.
        assert store._views_by_message == {}

        store._register_view(view)
        assert store._views_for_message("111") == [view]

    def test_re_registering_does_not_duplicate_an_entry(self):
        from helpers import RenderableLayoutView

        store = get_store()
        view = RenderableLayoutView(persistence_key="idx:twice")
        view._registry_message_id = "111"
        store._register_view(view)
        store._register_view(view)

        assert store._views_by_key["idx:twice"] == [view.id]
        assert store._views_by_message["111"] == [view.id]

    def test_holders_are_newest_first(self):
        from helpers import RenderableLayoutView

        store = get_store()
        older = RenderableLayoutView(persistence_key="idx:order")
        newer = RenderableLayoutView(persistence_key="idx:order")
        store._register_view(older)
        store._register_view(newer)

        assert store._views_for_key("idx:order") == [newer, older]

    async def test_lookups_do_not_walk_the_live_registry(self):
        """Every lookup behind get_active_view, the reattach skip, and the
        prune skip answers from the indexes alone, however many views are live."""
        from helpers import RenderableLayoutView

        store = get_store()
        cls = TestGetActiveView._panel_class()
        panel = cls(persistence_key="idx:walk")
        store._register_view(panel)
        carrier = RenderableLayoutView()
        carrier._registry_message_id = "555"
        store._register_view(carrier)
        for _ in range(50):
            store._register_view(RenderableLayoutView())
        store.state["persistent_views"]["idx:walk"] = {"message_id": None}
        store.state["persistent_views"]["idx:pushed"] = {"message_id": "555"}

        store._active_views = NoWalk(store._active_views)

        assert store.get_active_view(persistence_key="idx:walk") is panel
        assert store.get_active_view(persistence_key="idx:pushed") is carrier
        assert store.get_active_view(persistence_key="idx:missing") is None
        assert store._live_persistence_keys() == {"idx:walk", "idx:pushed"}


class TestShownMessageIndex:
    """The index of views by the message they are on follows every write of
    ``_message``, and the lookups behind the deletion cleanup and a dynamic
    button's click read it instead of walking every live view."""

    def test_a_message_set_after_registering_files_the_view(self):
        from helpers import RenderableLayoutView

        store = get_store()
        view = RenderableLayoutView()
        store._register_view(view)
        assert store._views_showing((111,)) == []

        view._message = SimpleNamespace(id=111)
        assert store._views_showing((111,)) == [view]

        view._message = SimpleNamespace(id=222)
        assert store._views_showing((111,)) == []
        assert store._views_showing((222,)) == [view]

        view._message = None
        assert store._views_by_shown == {}
        assert store._shown_keys == {}

    def test_a_message_set_before_registering_is_filed_at_registration(self):
        from helpers import RenderableLayoutView

        store = get_store()
        view = RenderableLayoutView()
        view._message = SimpleNamespace(id=111)
        # An unregistered view is not an answer, so the write alone files nothing.
        assert store._views_by_shown == {}

        store._register_view(view)
        assert store._views_showing((111,)) == [view]

    def test_unregistering_drops_the_entry_the_view_was_filed_under(self):
        from helpers import RenderableLayoutView

        store = get_store()
        view = RenderableLayoutView()
        view._message = SimpleNamespace(id=111)
        store._register_view(view)
        # A test double's id changed in place: the entry goes by the id the
        # view was filed under, not the one its message carries now.
        view._message.id = 999

        store._unregister_view(view.id)
        assert store._views_by_shown == {}
        assert store._shown_keys == {}
        assert view.id not in store._registration_order

    def test_registering_again_keeps_the_views_place(self):
        from helpers import RenderableLayoutView

        store = get_store()
        first, second = (RenderableLayoutView() for _ in range(2))
        for view in (first, second):
            view._message = SimpleNamespace(id=111)
            store._register_view(view)
        store._register_view(first)

        assert store._views_showing((111,)) == [first, second]
        assert store._views_by_shown[111].count(first.id) == 1

    def test_a_class_body_value_does_not_hide_the_index_properties(self):
        """A class declaring ``_message`` or ``_registry_message_id`` in its body,
        or through a mixin listed before the view, hid the property: writes
        skipped the indexes, so a deletion or a dynamic click missed the view."""
        from helpers import RenderableLayoutView

        class _Defaults:
            _message = None

        class _Annotated(RenderableLayoutView):
            _message: object = None
            _registry_message_id = None

        class _Mixed(_Defaults, RenderableLayoutView):
            pass

        store = get_store()
        annotated, mixed = _Annotated(), _Mixed()
        for view in (annotated, mixed):
            store._register_view(view)
        annotated._message = SimpleNamespace(id=111)
        mixed._message = SimpleNamespace(id=222)
        annotated._registry_message_id = "555"

        assert store._views_showing((111,)) == [annotated]
        assert store._views_showing((222,)) == [mixed]
        assert store._views_for_message("555") == [annotated]

    def test_a_copy_of_a_registered_view_leaves_the_original_filed(self):
        from helpers import RenderableLayoutView

        store = get_store()
        view = RenderableLayoutView()
        view._message = SimpleNamespace(id=111)
        store._register_view(view)
        twin = copy.copy(view)
        twin._message = SimpleNamespace(id=222)

        assert store._views_showing((111,)) == [view]
        assert store._views_showing((222,)) == []

    def test_a_copy_of_a_registered_view_leaves_the_originals_registration_filed(self):
        """A copy writing its registration id moved the original's entry in
        the by-message index to the copy's id, so a lookup by the panel's
        message found nothing."""
        from helpers import RenderableLayoutView

        store = get_store()
        view = RenderableLayoutView()
        store._register_view(view)
        view._registry_message_id = "111"
        twin = copy.copy(view)
        twin._registry_message_id = "222"

        assert store._views_for_message("111") == [view]
        assert store._views_for_message("222") == []

    def test_a_copy_given_another_scope_leaves_the_original_counted(self):
        """The re-file a scope override runs filed the original's
        instance-limit entry under the copy's scope: the copy shares its id."""
        from helpers import RenderableLayoutView

        store = get_store()
        view = RenderableLayoutView(user_id=1, guild_id=100)
        store._register_view(view)
        twin = copy.copy(view)
        twin.set_class_attribute("instance_scope", "guild")

        view_type = type(view)._class_session_key()
        assert store._instance_index.get((view_type, "user_guild:1:100")) == [view.id]
        assert (view_type, "guild:100") not in store._instance_index

    async def test_a_copy_given_another_owner_leaves_the_original_as_it_was(self):
        """The copy's assignment wrote its owner into the original's row and
        moved the original's instance-limit entry: the copy shares its id."""
        from helpers import make_interaction

        from cascadeui import StatefulView

        store = get_store()
        view = StatefulView(interaction=make_interaction(user_id=1, guild_id=100))
        await view.send()
        twin = copy.copy(view)
        twin.user_id = 2
        for _ in range(20):
            await asyncio.sleep(0)

        view_type = type(view)._class_session_key()
        assert store.state["views"][view.id]["user_id"] == 1
        assert store._instance_index.get((view_type, "user_guild:1:100")) == [view.id]

    def test_collecting_a_copy_leaves_the_original_registered_and_subscribed(self):
        """The copy shares the original's id, so its ``__del__`` unsubscribed
        and unregistered the original, and the live panel stopped answering."""
        from helpers import RenderableLayoutView

        store = get_store()
        view = RenderableLayoutView()
        store._register_view(view)
        twin = copy.copy(view)
        twin.__del__()

        assert store._active_views.get(view.id) is view
        assert view.id in store._view_subscriptions
        assert not view._torn_down()

    async def test_a_view_written_into_the_registry_directly_is_not_filed(self):
        """A fixture writing ``_active_views`` itself skips the number
        ``_register_view`` gives; filing such a view made a delete or a dynamic
        click on its message raise ``KeyError``."""
        from helpers import RenderableLayoutView

        from cascadeui.components.base import _put_off_timeouts

        store = get_store()
        view = RenderableLayoutView(timeout=60)
        store._active_views[view.id] = view
        view._message = SimpleNamespace(id=7)

        _put_off_timeouts(SimpleNamespace(id=7))
        await store._clean_up_deleted(lambda message: message.id == 7, message_ids=(7,))
        assert store._views_by_shown == {}

    def test_a_message_written_before_the_view_has_an_id_files_nothing(self):
        """A subclass setting ``state_store`` and ``_message`` before
        ``super().__init__()`` raised ``AttributeError`` for the missing id."""
        from helpers import RenderableLayoutView

        class _Early(RenderableLayoutView):
            def __init__(self, *args, **kwargs):
                self.state_store = get_store()
                self._message = None
                super().__init__(*args, **kwargs)

        assert _Early()._message is None

    def test_views_come_back_in_the_order_they_registered(self):
        from helpers import RenderableLayoutView

        store = get_store()
        first, second, third = (RenderableLayoutView() for _ in range(3))
        for view in (first, second, third):
            store._register_view(view)
        # Filed in the reverse order: the answer is still registration order.
        third._message = SimpleNamespace(id=300)
        second._message = SimpleNamespace(id=111)
        first._message = SimpleNamespace(id=111)

        assert store._views_showing((111,)) == [first, second]
        assert store._views_showing((300, 111)) == [first, second, third]

    async def test_a_delete_and_a_dynamic_click_do_not_walk_the_live_registry(self):
        """A deleted message no panel is on, which is most of what a bot
        receives, and a click on a panel's message are answered from the index
        however many views are live."""
        from helpers import RenderableLayoutView

        from cascadeui.components.base import _put_off_timeouts

        store = get_store()
        panel = RenderableLayoutView(timeout=60)
        panel._message = SimpleNamespace(id=111)
        store._register_view(panel)
        for number in range(50):
            other = RenderableLayoutView(timeout=60)
            other._message = SimpleNamespace(id=1000 + number)
            store._register_view(other)
        store._active_views = NoWalk(store._active_views)

        await store._clean_up_deleted(lambda message: message.id == 5, message_ids=(5,))
        before = time.monotonic()
        _put_off_timeouts(SimpleNamespace(id=111))

        assert before + 60 <= panel._BaseView__timeout_expiry <= time.monotonic() + 60


class TestDestroyView:
    """Atomic teardown orders state removal before the active-registry removal.

    A ghost is the divergence ``view_id in state["views"] and view_id not in
    _active_views`` -- what the inspector paints red. _destroy_view clears the
    active entry only after VIEW_DESTROYED confirms the state removal, so a
    failed dispatch can never produce that divergence.
    """

    def _seed(self, store, vid):
        """Put a view in both registries the way a live send would."""
        store._active_views.clear()
        store.subscribers = {}
        store.state = StateStore._build_initial_state()
        store.state["views"][vid] = {"view_type": "FakeView", "user_id": "u1"}
        # _unregister_view reads these; instance_scope="user" + user_id=None
        # yields a None scope key, so no _instance_index entry is touched.
        store._active_views[vid] = SimpleNamespace(
            _instance_root_class="FakeView",
            instance_scope="user",
            user_id=None,
            guild_id=None,
            _cascadeui_participants=set(),
        )

    async def test_happy_path_removes_from_both_registries(self):
        store = get_store()
        saved_mw = store._middleware
        store._middleware = []
        try:
            self._seed(store, "v-happy")
            result = await store._destroy_view("v-happy")
            assert result is True
            assert "v-happy" not in store.state["views"]
            assert "v-happy" not in store._active_views
        finally:
            store._middleware = saved_mw

    async def test_middleware_failure_retains_active_entry_no_ghost(self):
        store = get_store()
        saved_mw = store._middleware

        async def failing_mw(action, state, next_fn):
            if action["type"] == "VIEW_DESTROYED":
                raise RuntimeError("middleware failed before reducer")
            return await next_fn(action, state)

        store._middleware = [failing_mw]
        try:
            self._seed(store, "v-mw")
            result = await store._destroy_view("v-mw")
            assert result is False
            # Both registries retained -> present in both -> NOT a ghost.
            assert "v-mw" in store.state["views"]
            assert "v-mw" in store._active_views
        finally:
            store._middleware = saved_mw

    async def test_state_not_removed_retains_active_entry_no_ghost(self):
        store = get_store()
        saved_mw = store._middleware

        # Short-circuits without calling next_fn: dispatch returns normally but
        # the reducer never runs, so state["views"] is unchanged. This models
        # the swallowed-reducer branch where dispatch does not raise yet the
        # state removal silently did not happen.
        async def swallow_mw(action, state, next_fn):
            if action["type"] == "VIEW_DESTROYED":
                return state
            return await next_fn(action, state)

        store._middleware = [swallow_mw]
        try:
            self._seed(store, "v-swallow")
            result = await store._destroy_view("v-swallow")
            assert result is False
            assert "v-swallow" in store.state["views"]
            assert "v-swallow" in store._active_views
        finally:
            store._middleware = saved_mw

    async def test_cancelled_dispatch_after_state_removal_clears_active(self):
        store = get_store()
        saved_mw = store._middleware

        # Reducer runs (state entry removed), then the dispatch is cancelled
        # before _destroy_view reaches its active-registry removal. CancelledError
        # is a BaseException, so it bypasses the except Exception guard; the
        # finally clause must still clear the active entry to avoid stranding
        # the view in _active_views (the reverse of a ghost).
        async def cancel_after_reducer(action, state, next_fn):
            result = await next_fn(action, state)
            if action["type"] == "VIEW_DESTROYED":
                raise asyncio.CancelledError()
            return result

        store._middleware = [cancel_after_reducer]
        try:
            self._seed(store, "v-cancel")
            with pytest.raises(asyncio.CancelledError):
                await store._destroy_view("v-cancel")
            assert "v-cancel" not in store.state["views"]
            assert "v-cancel" not in store._active_views
            # The committed removal is announced from a task; let it finish
            # on this test's loop.
            await store._flush_notifications()
        finally:
            store._middleware = saved_mw

    async def test_idempotent_under_double_teardown(self):
        store = get_store()
        saved_mw = store._middleware
        store._middleware = []
        try:
            self._seed(store, "v-double")
            assert await store._destroy_view("v-double") is True
            # Second call: view already gone from state -> not in views -> the
            # idempotent _unregister_view runs as a no-op and it returns True.
            assert await store._destroy_view("v-double") is True
            assert "v-double" not in store.state["views"]
            assert "v-double" not in store._active_views
        finally:
            store._middleware = saved_mw


class TestDispatch:
    """Dispatch routes actions through registered reducers and records history."""

    async def test_a_declining_reducer_does_not_revert_a_commit_it_waited_through(self):
        """A reducer that declines returns the state it was handed, which is
        stale once the dispatch has waited in a middleware. Writing it back
        erases whatever committed in the meantime.
        """
        store = get_store()

        class _Slow:
            async def __call__(self, action, state, next_fn):
                if action["type"] == "PROBE_DECLINE":
                    await asyncio.sleep(0.02)
                return await next_fn(action, state)

        async def _decline(action, state):
            return state

        async def _commit(action, state):
            return {**state, "application": {**state.get("application", {}), "committed": True}}

        store._add_middleware(_Slow())
        store._register_reducer("PROBE_DECLINE", _decline)
        store._register_reducer("PROBE_COMMIT_FAST", _commit)
        store.state.get("application", {}).pop("committed", None)

        await asyncio.gather(
            store.dispatch("PROBE_DECLINE"),
            store.dispatch("PROBE_COMMIT_FAST"),
        )

        assert store.state["application"].get("committed") is True

    async def test_dispatch_with_registered_reducer(self):
        store = get_store()

        async def my_reducer(action, state):
            new = copy.deepcopy(state)
            new["application"]["test"] = action["payload"]["value"]
            return new

        store._register_reducer("TEST_ACTION", my_reducer)
        result = await store.dispatch("TEST_ACTION", {"value": 42})

        assert result["application"]["test"] == 42

    async def test_dispatch_unknown_action_does_not_crash(self):
        store = get_store()
        result = await store.dispatch("NONEXISTENT_ACTION", {"foo": "bar"})
        assert result is not None

    async def test_dispatch_records_history(self):
        store = get_store()
        await store.dispatch("SOME_ACTION", {"data": 1})
        assert len(store.history) == 1
        assert store.history[0]["type"] == "SOME_ACTION"

    async def test_history_is_capped(self):
        store = get_store()
        store.history_limit = 5

        for i in range(10):
            await store.dispatch("FILL_ACTION", {"i": i})

        assert len(store.history) == 5

        # A limit lowered on a full list takes hold at the next action.
        store.history_limit = 2
        await store.dispatch("FILL_ACTION", {"i": 10})
        assert [action["payload"]["i"] for action in store.history] == [9, 10]

    @pytest.mark.parametrize("payload", [0, False, "", []])
    async def test_a_falsy_payload_reaches_the_reducer_as_given(self, payload):
        """Each of these arrived as ``{}``, so a reducer reading a count of 0
        or a cleared list got a dict instead."""
        store = get_store()
        seen = []

        async def reducer(action, state):
            seen.append(action["payload"])
            return state

        store._register_reducer("PAYLOAD_KEPT", reducer)
        await store.dispatch("PAYLOAD_KEPT", payload)

        assert seen == [payload]
        assert type(seen[0]) is type(payload)

    async def test_a_missing_payload_is_an_empty_dict(self):
        store = get_store()
        await store.dispatch("NO_PAYLOAD")
        assert store.history[-1]["payload"] == {}

    @pytest.mark.parametrize(
        "action_type, error",
        [(5, TypeError), (None, TypeError), (("A", "B"), TypeError), ("", ValueError)],
    )
    async def test_dispatch_refuses_an_action_type_that_names_nothing(self, action_type, error):
        store = get_store()
        with pytest.raises(error, match=r"dispatch\(\): an action type must be a non-empty string"):
            await store.dispatch(action_type)

        assert store.history == []

    async def test_dispatch_of_a_whole_action_names_the_split(self):
        with pytest.raises(TypeError, match=r'dispatch\(action\["type"\], action\["payload"\]\)'):
            await get_store().dispatch({"type": "X", "payload": {}})

    async def test_an_exception_dispatch_raises_is_not_also_logged(self, caplog):
        """The caller receives it and decides what it means; dispatch logged
        each at ERROR with a traceback first, including ones the caller
        caught and handled."""
        store = get_store()

        async def refusing(action, state, next_fn):
            result = await next_fn(action, state)
            if action["type"] == "AUDITED":
                raise PermissionError("audit failed")
            return result

        store._add_middleware(refusing)
        with caplog.at_level(logging.DEBUG, logger="cascadeui"):
            with pytest.raises(PermissionError, match="audit failed"):
                await store.dispatch("AUDITED")
            with pytest.raises(ValueError, match="must be a non-empty string"):
                await store.dispatch("")

        assert [
            r.getMessage()
            for r in caplog.records
            if r.levelno >= logging.ERROR and r.name.startswith("cascadeui")
        ] == []

    async def test_dispatch_only_builtin_logs_debug_without_subscribers(self, caplog):
        # APPLICATION_SLOTS_PRUNED is library-declared dispatch-only: the slot
        # it removes is still live in memory and re-upserts on the next write.
        # The old gate read "does anything subscribe" as a proxy for "is this a
        # typo", and the subscriber filter defaults to an empty set, so the
        # manager's own prune signal warned on every sweep of a default
        # deployment.
        store = get_store()
        with caplog.at_level(logging.DEBUG, logger="cascadeui.state.store"):
            await store.dispatch("APPLICATION_SLOTS_PRUNED", {})
        recs = [r for r in caplog.records if "No reducer" in r.getMessage()]
        assert len(recs) == 1
        assert recs[0].levelno == logging.DEBUG

    async def test_a_registry_prune_emits_no_missing_reducer_line(self, caplog):
        # Its sibling reduces, because the store mirrors the registry, so it
        # never reaches the no-reducer branch at all.
        store = get_store()
        with caplog.at_level(logging.DEBUG, logger="cascadeui.state.store"):
            await store.dispatch("REGISTRY_PRUNED", {"deleted": 0, "keys": []})
        assert not [r for r in caplog.records if "No reducer" in r.getMessage()]

    async def test_unknown_action_without_subscribers_still_warns(self, caplog):
        # The typo case the warning exists for: unknown type, no reducer,
        # nothing listening. Must survive the dispatch-only carve-out.
        store = get_store()
        with caplog.at_level(logging.DEBUG, logger="cascadeui.state.store"):
            await store.dispatch("REGISTRY_PRUNED_TYPO", {})
        recs = [r for r in caplog.records if "No reducer" in r.getMessage()]
        assert len(recs) == 1
        assert recs[0].levelno == logging.WARNING
        assert "REGISTRY_PRUNED_TYPO" in recs[0].getMessage()

    async def test_a_registry_prune_drops_the_pruned_keys_from_state(self):
        # The store mirrors the registry, and a prune that left the mirror
        # stale sent _register_persistent's duplicate-key cleanup after a
        # message the caller pruned the row in order to keep.
        store = get_store()
        for key in ("prune_a", "prune_b"):
            await store.dispatch(
                "PERSISTENT_VIEW_REGISTERED",
                {
                    "persistence_key": key,
                    "view_class": "P",
                    "message_id": 1,
                    "channel_id": 2,
                    "guild_id": 3,
                    "init_kwargs": {},
                },
            )

        await store.dispatch(
            "REGISTRY_PRUNED", {"deleted": 1, "keys": ["prune_a"], "reason": "retired"}
        )

        registry = store.state.get("persistent_views", {})
        assert "prune_a" not in registry
        assert "prune_b" in registry

    async def test_a_registry_prune_is_still_observable(self):
        # Reducing it must not cost the observation the action exists for:
        # the chain runs the reducer, then both notification passes.
        store = get_store()
        seen = []
        store.on("REGISTRY_PRUNED", lambda action, state: seen.append(action["payload"]["keys"]))
        try:
            await store.dispatch(
                "REGISTRY_PRUNED", {"deleted": 1, "keys": ["observed"], "reason": "retired"}
            )
        finally:
            store._hooks.pop("REGISTRY_PRUNED", None)

        assert seen == [["observed"]]

    async def test_a_registry_prune_with_no_keys_changes_nothing(self):
        store = get_store()
        await store.dispatch(
            "PERSISTENT_VIEW_REGISTERED",
            {
                "persistence_key": "untouched",
                "view_class": "P",
                "message_id": 1,
                "channel_id": 2,
                "guild_id": 3,
                "init_kwargs": {},
            },
        )

        await store.dispatch("REGISTRY_PRUNED", {"deleted": 0, "keys": [], "reason": "clear_all"})

        assert "untouched" in store.state.get("persistent_views", {})

    async def test_a_hook_counts_as_a_listener(self, caplog):
        # store.on() takes a raw action type and _fire_hooks dispatches on
        # it, so a hook is a listener by every route that matters. Reading
        # only the subscriber registry warned about a broadcast something
        # was demonstrably handling.
        store = get_store()
        fired = []
        store.on("MY_HOOKED_BROADCAST", lambda action, state: fired.append(action["type"]))
        try:
            with caplog.at_level(logging.DEBUG, logger="cascadeui.state.store"):
                await store.dispatch("MY_HOOKED_BROADCAST", {})
        finally:
            store._hooks.pop("MY_HOOKED_BROADCAST", None)

        assert fired == ["MY_HOOKED_BROADCAST"]
        recs = [r for r in caplog.records if "No reducer" in r.getMessage()]
        assert len(recs) == 1
        assert recs[0].levelno == logging.DEBUG

    async def test_reducer_backed_action_emits_no_missing_reducer_line(self, caplog):
        store = get_store()
        with caplog.at_level(logging.DEBUG, logger="cascadeui.state.store"):
            await store.dispatch("VIEW_CREATED", {"view_id": "log_level_probe"})
        assert not [r for r in caplog.records if "No reducer" in r.getMessage()]


class TestSubscribers:
    """Subscriber registration, notification, action filtering, and unsubscribe."""

    async def test_a_selected_value_that_cannot_be_compared_is_notified(self, caplog):
        # An array-like value compares elementwise and refuses bool(); the
        # comparison raised out of the fan-out, so no other subscriber was
        # told and no hook fired.
        class ArrayLike:
            def __eq__(self, other):
                return self

            def __bool__(self):
                raise ValueError("the truth value of an array is ambiguous")

            __hash__ = object.__hash__

        store = get_store()

        async def set_v(action, state):
            return {**state, "application": {**state.get("application", {}), "v": 1}}

        store._register_reducer("SET_V", set_v)
        told, hooked = [], []
        store.subscribe(
            "array",
            lambda state, action=None: told.append("array"),
            action_filter={"SET_V"},
            selector=lambda state: (ArrayLike(),),
        )
        store.subscribe(
            "plain", lambda state, action=None: told.append("plain"), action_filter={"SET_V"}
        )
        store.on("SET_V", lambda action, *rest: hooked.append(1))
        await store.dispatch("SET_V", {})
        await store._flush_notifications()
        told.clear()
        hooked.clear()
        with caplog.at_level("WARNING", logger="cascadeui"):
            await store.dispatch("SET_V", {})
            await store._flush_notifications()
        assert sorted(told) == ["array", "plain"]
        assert hooked == [1]
        assert any(
            "could not be compared" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )

    async def test_a_selector_that_raised_is_reported_again_when_it_cannot_be_compared(
        self, caplog
    ):
        # Both reports shared one flag, so a selector that had raised once
        # said nothing when its values later could not be compared.
        class ArrayLike:
            def __eq__(self, other):
                return self

            def __bool__(self):
                raise ValueError("the truth value of an array is ambiguous")

            __hash__ = object.__hash__

        store = get_store()

        async def set_v(action, state):
            return {**state, "application": {**state.get("application", {}), "v": 1}}

        store._register_reducer("SET_V", set_v)
        selected = [0]

        def selector(state):
            # Call 1 is subscribe() taking the first value; call 2 is the first dispatch.
            selected[0] += 1
            if selected[0] == 2:
                raise LookupError("selector broke")
            return (ArrayLike(),)

        store.subscribe(
            "s", lambda state, action=None: None, action_filter={"SET_V"}, selector=selector
        )
        with caplog.at_level("WARNING", logger="cascadeui"):
            for _ in range(3):
                await store.dispatch("SET_V", {})
            await store._flush_notifications()
        messages = [r.getMessage() for r in caplog.records if r.name.startswith("cascadeui")]
        assert any("raised LookupError" in message for message in messages)
        assert any("could not be compared" in message for message in messages)

    async def test_subscriber_receives_notification(self):
        store = get_store()
        received = []

        async def handler(state, action):
            received.append(action["type"])

        store.subscribe("test-sub", handler)
        await store.dispatch("PING", {})
        await store._flush_notifications()

        assert "PING" in received

    async def test_action_filter_blocks_unmatched(self):
        store = get_store()
        received = []

        async def handler(state, action):
            received.append(action["type"])

        store.subscribe("filtered-sub", handler, action_filter={"WANTED"})
        await store.dispatch("UNWANTED", {})
        await store.dispatch("WANTED", {})
        await store._flush_notifications()

        assert received == ["WANTED"]

    async def test_unsubscribe_stops_notifications(self):
        store = get_store()
        received = []

        async def handler(state, action):
            received.append(action["type"])

        store.subscribe("temp-sub", handler)
        await store.dispatch("BEFORE", {})
        await store._flush_notifications()
        store.unsubscribe("temp-sub")
        await store.dispatch("AFTER", {})
        await store._flush_notifications()

        assert received == ["BEFORE"]

    def test_unsubscribe_of_an_unknown_id_does_nothing(self):
        get_store().unsubscribe("never-subscribed")

    async def test_unsubscribe_refuses_a_sent_views_id(self):
        """A view's subscription marks it live: dropping it made exit() skip
        the teardown, so the view never stopped and its clicks still routed."""
        from helpers import RenderableLayoutView, make_interaction

        store = get_store()
        view = RenderableLayoutView(interaction=make_interaction())
        await view.send()

        with pytest.raises(ValueError, match=r"view\.exit\(\)"):
            store.unsubscribe(view.id)
        await view.exit()

        assert view.is_finished()
        assert view.id not in store._active_views

    async def test_unsubscribe_refuses_an_unsent_views_id(self):
        """Unsubscribed before its send, a view sent nothing and stayed
        registered, holding an instance slot."""
        from helpers import RenderableLayoutView, make_interaction

        store = get_store()
        view = RenderableLayoutView(interaction=make_interaction())

        with pytest.raises(ValueError, match="view"):
            store.unsubscribe(view.id)

        assert await view.send() is not None

    async def test_subscribe_refuses_a_views_id(self):
        """Subscribing over a view's id replaced its callback, so the view
        stopped rendering on state changes with nothing raised."""
        from helpers import RenderableLayoutView, make_interaction

        class Watcher(RenderableLayoutView):
            subscribed_actions = {"PING_VIEW"}

        store = get_store()
        view = Watcher(interaction=make_interaction())
        await view.send()
        renders = []

        async def on_state_changed(state):
            renders.append(state)

        view.on_state_changed = on_state_changed
        with pytest.raises(ValueError, match="view"):
            store.subscribe(view.id, lambda state, action: None)
        await view.dispatch("PING_VIEW")
        await store._flush_notifications()

        assert len(renders) == 1

    async def test_a_list_action_filter_does_not_stop_every_batch(self):
        """The notifier intersects a filter with a batch's action types, and a
        list does not support it: one subscriber passing a list made every
        batch raise TypeError, and every view's send opens one."""
        from helpers import RenderableLayoutView, make_interaction

        store = get_store()
        heard = []

        async def listener(state, action):
            heard.append(action["type"])

        store.subscribe("list_filter", listener, action_filter=["PING_LIST"])
        try:
            async with store.batch():
                await store.dispatch("PING_LIST")
            await store._flush_notifications()
            sent = await RenderableLayoutView(interaction=make_interaction()).send()
        finally:
            store.unsubscribe("list_filter")

        assert heard == ["BATCH_COMPLETE"]
        assert sent is not None

    async def test_a_set_action_filter_is_kept_as_given(self):
        """A caller that adds a type to its own set later is heard, as a view
        that adds to its subscribed_actions is."""
        store = get_store()
        heard = []

        async def listener(state, action):
            heard.append(action["type"])

        wanted = {"PING_KEPT"}
        store.subscribe("kept_filter", listener, action_filter=wanted)
        try:
            wanted.add("PING_ADDED")
            await store.dispatch("PING_KEPT")
            await store.dispatch("PING_ADDED")
            await store._flush_notifications()
        finally:
            store.unsubscribe("kept_filter")

        assert heard == ["PING_KEPT", "PING_ADDED"]

    def test_a_raw_staticmethod_selector_is_checked_as_its_function(self):
        """A class body names the descriptor, whose signature cannot be read,
        so a wrong one was accepted and failed on every action."""
        store = get_store()
        with pytest.raises(TypeError, match=r"selector= .* cannot be called with \(state\)"):
            store.subscribe("sm_selector", lambda s, a: None, selector=staticmethod(lambda: 1))

        store.subscribe("sm_selector", lambda s, a: None, selector=staticmethod(lambda state: 1))
        store.unsubscribe("sm_selector")

    @pytest.mark.parametrize("action_filter", ["PING_STR", {"PING_STR": 1}, 5])
    def test_an_action_filter_that_is_not_a_set_of_types_is_refused(self, action_filter):
        """A str was tested by substring outside a batch (a filter of
        "PING_STR_X" heard "PING_STR") and raised inside one."""
        with pytest.raises(TypeError, match=r"action_filter= must be a set of action types"):
            get_store().subscribe("bad_filter", lambda s, a: None, action_filter=action_filter)

        assert "bad_filter" not in get_store().subscribers

    @pytest.mark.parametrize("entry, error", [(5, TypeError), ("", ValueError)])
    def test_an_action_filter_entry_that_names_no_action_is_refused(self, entry, error):
        """An empty type was taken and matched no action."""
        with pytest.raises(
            error,
            match=r"subscribe\('bad_entry'\) action_filter=: an action type must be a "
            r"non-empty string",
        ):
            get_store().subscribe("bad_entry", lambda s, a: None, action_filter={"PING", entry})

        assert "bad_entry" not in get_store().subscribers

    def test_a_callback_that_cannot_take_state_and_action_is_refused(self):
        """It raised on every matching action, logged by the notifier, far
        from the subscribe() that registered it."""
        store = get_store()
        with pytest.raises(
            TypeError,
            match=r"subscribe\('one_arg'\) callback .* cannot be called with \(state, action\)",
        ):
            store.subscribe("one_arg", lambda state: None)

        assert "one_arg" not in store.subscribers

    def test_a_selector_that_cannot_take_the_state_is_refused(self):
        store = get_store()
        with pytest.raises(TypeError, match=r"selector= .* cannot be called with \(state\)"):
            store.subscribe("no_arg_selector", lambda s, a: None, selector=lambda: 1)

        assert "no_arg_selector" not in store.subscribers

    @pytest.mark.parametrize(
        "callback",
        [
            lambda *args: None,
            lambda state, action, extra=None: None,
            functools.partial(lambda tag, state, action: None, "tag"),
            type("Handler", (), {"__call__": lambda self, state, action: None})(),
            print,
        ],
        ids=["varargs", "default", "partial", "instance", "builtin"],
    )
    def test_a_callback_that_can_take_state_and_action_is_accepted(self, callback):
        store = get_store()
        store.subscribe("accepted", callback)
        try:
            assert store.subscribers["accepted"][0] is callback
        finally:
            store.unsubscribe("accepted")

    async def test_a_closed_views_id_can_be_subscribed(self):
        """Liveness was read from every subscriber, so a subscription under a
        closed view's id made the view live again: a second exit() tore it
        down again and removed the subscriber."""
        from helpers import RenderableLayoutView, make_interaction

        store = get_store()
        destroyed = []

        async def record(action, state):
            destroyed.append(action["payload"]["view_id"])

        view = RenderableLayoutView(interaction=make_interaction())
        await view.send()
        await view.exit()
        store.on("view_destroyed", record)

        store.subscribe(view.id, lambda state, action: None)
        await view.exit()

        assert view._torn_down()
        assert destroyed == []
        assert view.id in store.subscribers
        store.unsubscribe(view.id)

    async def test_subscriber_with_no_filter_gets_everything(self):
        store = get_store()
        received = []

        async def handler(state, action):
            received.append(action["type"])

        store.subscribe("all-sub", handler, action_filter=None)
        await store.dispatch("A", {})
        await store.dispatch("B", {})
        await store._flush_notifications()

        assert received == ["A", "B"]

    async def test_cross_view_subscribers_do_not_inherit_current_interaction(self):
        """Cross-view subscribers run in tasks scheduled while ``_CURRENT_INTERACTION``
        is scoped to ``None`` -- only the acting subscriber (awaited inline)
        sees the live value. Protects the ``refresh()`` fast path from
        accidentally firing on cross-view subscribers via contextvar
        inheritance through ``asyncio.create_task``.
        """
        from cascadeui.state.store import _CURRENT_INTERACTION

        store = get_store()
        sentinel = object()
        seen_by_acting: list = []
        seen_by_cross_view: list = []

        async def acting_handler(state, action):
            seen_by_acting.append(_CURRENT_INTERACTION.get())

        async def cross_handler(state, action):
            seen_by_cross_view.append(_CURRENT_INTERACTION.get())

        store.subscribe("acting-view", acting_handler)
        store.subscribe("cross-view", cross_handler)

        # Simulate ``stateful_callback`` having bound the contextvar to a
        # live interaction before the acting dispatch.
        token = _CURRENT_INTERACTION.set(sentinel)
        try:
            await store.dispatch("ACTING_ACTION", {}, source_id="acting-view")
        finally:
            _CURRENT_INTERACTION.reset(token)

        await store._flush_notifications()

        assert seen_by_acting == [sentinel]
        assert seen_by_cross_view == [None]


class TestFlushNotifications:
    """``cascadeui.testing.flush_notifications()`` waits for the background subscribers."""

    async def test_it_waits_for_a_subscriber_running_on_its_own_task(self):
        from cascadeui.testing import flush_notifications

        store = get_store()
        heard = []

        async def later(state, action):
            await asyncio.sleep(0)
            heard.append(action["type"])

        store.subscribe("score-feed", later, action_filter={"SCORE_ADDED"})
        try:
            await store.dispatch("SCORE_ADDED", {})
            assert heard == [], "the subscriber runs on a task of its own"
            await flush_notifications()
            assert heard == ["SCORE_ADDED"]
        finally:
            store.unsubscribe("score-feed")

    async def test_it_takes_the_store_to_wait_on(self):
        from cascadeui.testing import flush_notifications

        store = get_store()
        heard = []

        async def later(state, action):
            await asyncio.sleep(0)
            heard.append(1)

        store.subscribe("score-feed", later, action_filter={"SCORE_ADDED"})
        try:
            await store.dispatch("SCORE_ADDED", {})
            await flush_notifications(store)
            assert heard == [1]
        finally:
            store.unsubscribe("score-feed")

    async def test_a_store_that_is_no_store_is_refused(self):
        from cascadeui.testing import flush_notifications

        with pytest.raises(TypeError, match="store must be a StateStore, got dict"):
            await flush_notifications({})


class TestSelectors:
    """Selector-based notification skips dispatches where the selected value is unchanged."""

    async def test_the_first_value_is_taken_when_subscribing(self):
        """The first matching action notified even when the selection had not
        changed since subscribing."""
        store = get_store()
        store.state["application"]["count"] = 4
        heard = []

        async def set_count(action, state):
            new = copy.deepcopy(state)
            new["application"]["count"] = action["payload"]["count"]
            return new

        store._register_reducer("SET_COUNT", set_count)
        store.subscribe(
            "first",
            lambda state, action: heard.append(state["application"]["count"]),
            selector=lambda state: state["application"]["count"],
        )
        await store.dispatch("SET_COUNT", {"count": 4})
        await store._flush_notifications()
        assert heard == []
        await store.dispatch("SET_COUNT", {"count": 5})
        await store._flush_notifications()
        assert heard == [5]

    async def test_a_selector_that_raises_when_subscribing_is_reported_at_the_next_dispatch(
        self, caplog
    ):
        store = get_store()
        heard = []

        def selector(state):
            return state["application"]["missing"]

        store.subscribe("raises", lambda state, action: heard.append(1), selector=selector)
        assert not [r for r in caplog.records if r.name.startswith("cascadeui")]
        with caplog.at_level("WARNING", logger="cascadeui"):
            await store.dispatch("ANYTHING")
            await store._flush_notifications()
        assert heard == [1]
        assert any("Selector for subscriber raises" in r.getMessage() for r in caplog.records)

    async def test_selector_skips_unchanged(self):
        """Subscriber with selector should NOT be notified when selected value stays the same."""
        store = get_store()
        received = []

        async def counter_reducer(action, state):
            new = copy.deepcopy(state)
            new["application"]["counter"] = action["payload"]["value"]
            return new

        store._register_reducer("SET_COUNTER", counter_reducer)

        async def handler(state, action):
            received.append(action["type"])

        selector = lambda state: state.get("application", {}).get("counter")
        store.subscribe("selector-sub", handler, selector=selector)

        await store.dispatch("SET_COUNTER", {"value": 5})
        await store._flush_notifications()
        assert len(received) == 1

        # Same value again -- should be skipped
        await store.dispatch("SET_COUNTER", {"value": 5})
        await store._flush_notifications()
        assert len(received) == 1

    async def test_skipped_subscribers_are_counted_on_one_line_per_dispatch(self, caplog):
        """A DEBUG line per skipped subscriber cost a call per listener on every
        action; the dispatch's summary line carries the count instead."""
        store = get_store()

        async def handler(state, action):
            pass

        for n in range(3):
            store.subscribe(f"still-{n}", handler, selector=lambda state: 0)
        store.subscribe("acting", handler)
        await store.dispatch("FIRST")
        await store._flush_notifications()

        with caplog.at_level("DEBUG", logger="cascadeui"):
            await store.dispatch("SECOND", source_id="acting")
            await store._flush_notifications()
        lines = [r.getMessage() for r in caplog.records if r.name == "cascadeui.state.store"]
        assert not [line for line in lines if "Skipping subscriber" in line]
        summaries = [line for line in lines if "subscribers about action: SECOND" in line]
        assert summaries == [
            "Notifying 1/4 subscribers about action: SECOND (3 skipped: selector unchanged)"
        ]

    async def test_a_replaced_subscription_compares_against_its_own_selector(self):
        """Subscribing again under the same id kept the old selector's last
        value, so the new selector's first change was compared with it and
        skipped when the two happened to match."""
        store = get_store()
        heard = []

        async def stats_reducer(action, state):
            new = copy.deepcopy(state)
            new["application"]["stats"] = dict(action["payload"])
            return new

        store._register_reducer("SET_STATS", stats_reducer)
        stats = lambda state: state["application"].get("stats", {})
        store.subscribe("watcher", lambda s, a: None, selector=lambda s: stats(s).get("count"))
        await store.dispatch("SET_STATS", {"count": 7, "level": 1})
        await store._flush_notifications()

        store.subscribe(
            "watcher",
            lambda s, a: heard.append(a["type"]),
            selector=lambda s: stats(s).get("level"),
        )
        await store.dispatch("SET_STATS", {"count": 7, "level": 7})
        await store._flush_notifications()

        assert heard == ["SET_STATS"]

    async def test_a_replaced_subscription_whose_selector_cannot_read_yet_starts_fresh(self):
        """subscribe() takes the new selector's first value, but one that raises
        on the state it is given leaves none, so the old selector's last value
        is dropped rather than compared with the new selector's first."""
        store = get_store()
        heard = []

        async def app_reducer(action, state):
            new = copy.deepcopy(state)
            new["application"].update(action["payload"])
            return new

        store._register_reducer("SET_APP", app_reducer)
        store.subscribe(
            "watcher", lambda s, a: None, selector=lambda s: s["application"]["stats"]["count"]
        )
        await store.dispatch("SET_APP", {"stats": {"count": 7}})
        await store._flush_notifications()

        store.subscribe(
            "watcher",
            lambda s, a: heard.append(a["type"]),
            selector=lambda s: s["application"]["level"],
        )
        await store.dispatch("SET_APP", {"level": 7})
        await store._flush_notifications()

        assert heard == ["SET_APP"]

    async def test_selector_notifies_on_change(self):
        """Subscriber with selector should be notified when selected value changes."""
        store = get_store()
        received = []

        async def counter_reducer(action, state):
            new = copy.deepcopy(state)
            new["application"]["counter"] = action["payload"]["value"]
            return new

        store._register_reducer("SET_COUNTER", counter_reducer)

        async def handler(state, action):
            received.append(state["application"]["counter"])

        selector = lambda state: state.get("application", {}).get("counter")
        store.subscribe("selector-sub", handler, selector=selector)

        await store.dispatch("SET_COUNTER", {"value": 1})
        await store.dispatch("SET_COUNTER", {"value": 2})
        await store.dispatch("SET_COUNTER", {"value": 3})
        await store._flush_notifications()

        assert received == [1, 2, 3]

    async def test_selector_with_action_filter(self):
        """Selector and action filter work together: both must pass."""
        store = get_store()
        received = []

        async def reducer(action, state):
            new = copy.deepcopy(state)
            new["application"]["val"] = action["payload"]["val"]
            return new

        store._register_reducer("A", reducer)
        store._register_reducer("B", reducer)

        async def handler(state, action):
            received.append(action["type"])

        selector = lambda state: state.get("application", {}).get("val")
        store.subscribe("combo-sub", handler, action_filter={"A"}, selector=selector)

        # B is filtered by action_filter
        await store.dispatch("B", {"val": 10})
        await store._flush_notifications()
        assert len(received) == 0

        # A passes action filter, selector value is new
        await store.dispatch("A", {"val": 10})
        await store._flush_notifications()
        assert len(received) == 1

        # A passes action filter, but selector value hasn't changed
        await store.dispatch("A", {"val": 10})
        await store._flush_notifications()
        assert len(received) == 1

    async def test_no_selector_always_notifies(self):
        """Without a selector, subscriber receives every matching action."""
        store = get_store()
        received = []

        async def noop_reducer(action, state):
            return copy.deepcopy(state)

        store._register_reducer("NOOP", noop_reducer)

        async def handler(state, action):
            received.append(action["type"])

        store.subscribe("no-sel-sub", handler)

        await store.dispatch("NOOP", {})
        await store.dispatch("NOOP", {})
        await store.dispatch("NOOP", {})
        await store._flush_notifications()

        assert len(received) == 3

    async def test_unsubscribe_cleans_up_selector_memo(self):
        """Unsubscribing should remove memoized selector values."""
        store = get_store()

        selector = lambda state: state.get("application", {}).get("x")
        store.subscribe("memo-sub", lambda s, a: None, selector=selector)

        # Force a value into the memo
        store._last_selected["memo-sub"] = 42
        store.unsubscribe("memo-sub")

        assert "memo-sub" not in store._last_selected


class TestMisspelledListenerTypes:
    """A type a listener names that looks like a misspelling of a known one is warned about.

    A listener whose type is never dispatched heard nothing, and nothing said so: a panel with
    ``subscribed_actions = {"COUNT_ADED"}`` never redrew for ``COUNT_ADDED``.
    """

    @staticmethod
    def _warnings(caplog):
        return [
            r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui") and r.levelname == "WARNING"
        ]

    @staticmethod
    def _store_with_reducer():
        store = get_store()
        store._register_reducer("COUNT_ADDED", lambda action, state: state)
        return store

    def test_a_subscribe_filter_close_to_a_reducer_type_is_warned_about_once(self, caplog):
        store = self._store_with_reducer()
        with caplog.at_level("WARNING", logger="cascadeui"):
            store.subscribe("a", lambda s, a: None, action_filter={"COUNT_ADED"})
            store.subscribe("b", lambda s, a: None, action_filter={"COUNT_ADED"})
        warned = self._warnings(caplog)
        assert len(warned) == 1
        assert "subscribe('a') action_filter" in warned[0]
        assert "'COUNT_ADED'" in warned[0] and "Did you mean 'COUNT_ADDED'?" in warned[0]

    def test_a_store_hook_close_to_a_reducer_type_is_warned_about(self, caplog):
        store = self._store_with_reducer()
        with caplog.at_level("WARNING", logger="cascadeui"):
            store.on("COUNT_ADED", lambda action, state: None)
        assert any("on('COUNT_ADED')" in w for w in self._warnings(caplog))

    def test_a_hook_named_in_lower_case_for_a_custom_action_is_warned_about(self, caplog):
        """The lower-case names are the library's own; ``"count_added"`` never fired for
        ``COUNT_ADDED``, and the comparison, which is case-sensitive, scored it nothing."""
        store = self._store_with_reducer()
        with caplog.at_level("WARNING", logger="cascadeui"):
            store.on("count_added", lambda action, state: None)
        warned = self._warnings(caplog)
        assert len(warned) == 1 and "Did you mean 'COUNT_ADDED'?" in warned[0]

    def test_a_view_type_differing_only_in_case_is_warned_about(self, caplog):
        from helpers import make_interaction

        from cascadeui import StatefulLayoutView

        self._store_with_reducer()

        class Counter(StatefulLayoutView):
            subscribed_actions = {"Count_Added"}

        with caplog.at_level("WARNING", logger="cascadeui"):
            Counter(interaction=make_interaction())
        warned = self._warnings(caplog)
        assert len(warned) == 1 and "Did you mean 'COUNT_ADDED'?" in warned[0]

    @pytest.mark.parametrize("name", ["view_created", "COUNT_ADDED"])
    def test_a_library_name_or_the_exact_type_is_not_warned_about(self, caplog, name):
        store = self._store_with_reducer()
        with caplog.at_level("WARNING", logger="cascadeui"):
            store.on(name, lambda action, state: None)
        assert self._warnings(caplog) == []

    def test_a_view_type_close_to_a_reducer_type_is_warned_about(self, caplog):
        from helpers import make_interaction

        from cascadeui import StatefulLayoutView

        self._store_with_reducer()

        class Counter(StatefulLayoutView):
            subscribed_actions = {"COUNT_ADED"}

        with caplog.at_level("WARNING", logger="cascadeui"):
            Counter(interaction=make_interaction())
            Counter(interaction=make_interaction())
        warned = self._warnings(caplog)
        assert len(warned) == 1 and "Counter.subscribed_actions" in warned[0]

    def test_a_type_set_on_one_view_is_checked_too(self, caplog):
        from helpers import make_interaction

        from cascadeui import StatefulLayoutView

        self._store_with_reducer()
        view = StatefulLayoutView(interaction=make_interaction())
        with caplog.at_level("WARNING", logger="cascadeui"):
            view.set_class_attribute("subscribed_actions", {"COUNT_ADED"})
        assert any("StatefulLayoutView.subscribed_actions" in w for w in self._warnings(caplog))

    @pytest.mark.parametrize(
        "listened",
        [
            pytest.param("COUNT_ADDED", id="reducer-type"),
            pytest.param("VIEW_UPDATED", id="library-type"),
            pytest.param("LOBBY_OPENED", id="far-from-every-known-type"),
            pytest.param("COUNT_ADDER", id="broadcast-dispatched-before"),
        ],
    )
    async def test_a_type_that_is_not_a_likely_misspelling_is_not_warned_about(
        self, caplog, listened
    ):
        store = self._store_with_reducer()
        # Its own "No reducer found" warning belongs to the dispatch, not the check.
        await store.dispatch("COUNT_ADDER")
        caplog.clear()
        with caplog.at_level("WARNING", logger="cascadeui"):
            store.subscribe("listener", lambda s, a: None, action_filter={listened})
        assert self._warnings(caplog) == []


class TestSelectorMustBeSynchronous:
    """``subscribe`` refuses a selector it cannot call.

    The change check runs inline in dispatch and cannot await, so an async
    selector returned a fresh coroutine every time. A coroutine never
    equals the last one, so the subscriber was notified on every action
    (the opposite of what passing a selector asks for), and each unawaited
    coroutine warned from the user's own console.
    """

    async def _async_selector(self, state):
        return state.get("views")

    def test_coroutine_function_rejected(self):
        store = get_store()

        with pytest.raises(TypeError, match="must be synchronous"):
            store.subscribe("s", lambda state, action: None, selector=self._async_selector)

    def test_async_dunder_call_rejected(self):
        """The shape ``inspect.iscoroutinefunction`` answers False for."""
        store = get_store()

        class AsyncCallable:
            async def __call__(self, state):
                return state

        with pytest.raises(TypeError, match="must be synchronous"):
            store.subscribe("s", lambda state, action: None, selector=AsyncCallable())

    def test_partial_around_a_coroutine_function_rejected(self):
        import functools

        store = get_store()

        with pytest.raises(TypeError, match="must be synchronous"):
            store.subscribe(
                "s",
                lambda state, action: None,
                selector=functools.partial(self._async_selector),
            )

    def test_non_callable_rejected(self):
        store = get_store()

        with pytest.raises(TypeError, match="must be a callable"):
            store.subscribe("s", lambda state, action: None, selector="views")

    def test_synchronous_selector_accepted(self):
        store = get_store()

        store.subscribe("s", lambda state, action: None, selector=lambda state: state.get("views"))

        assert "s" in store.subscribers


class TestReducers:
    """Reducer registration, override, and unregistration on the store."""

    async def test_register_and_unregister_reducer(self):
        store = get_store()

        async def temp_reducer(action, state):
            new = copy.deepcopy(state)
            new["application"]["temp"] = True
            return new

        store._register_reducer("TEMP", temp_reducer)
        assert "TEMP" in store.reducers

        store._unregister_reducer("TEMP")
        assert "TEMP" not in store.reducers

    async def test_custom_reducer_overrides_core(self):
        store = get_store()
        store._load_core_reducers()

        async def custom_view_created(action, state):
            new = copy.deepcopy(state)
            new["application"]["custom_fired"] = True
            return new

        store._register_reducer("VIEW_CREATED", custom_view_created)
        await store.dispatch("VIEW_CREATED", {"view_id": "test"})

        assert store.state["application"].get("custom_fired") is True

    async def test_register_reducer_warns_on_overwrite(self):
        from unittest.mock import patch

        store = get_store()

        async def first(action, state):
            return state

        async def second(action, state):
            return state

        store._register_reducer("DUPE_TEST", first)

        import cascadeui.state.store as store_mod

        with patch.object(store_mod.logger, "warning") as mock_warn:
            store._register_reducer("DUPE_TEST", second)

        mock_warn.assert_called_once()
        assert "Overwriting" in mock_warn.call_args[0][0]
        assert store.reducers["DUPE_TEST"] is second


class TestCascadeReducerCollision:
    """The @cascade_reducer decorator refuses built-in action names at decoration time."""

    def test_collision_raises_value_error(self):
        from cascadeui.utils import cascade_reducer

        with pytest.raises(ValueError, match="built-in action"):

            @cascade_reducer("VIEW_CREATED")
            async def _shadow(action, state):
                return state

    def test_collision_message_names_action(self):
        from cascadeui.utils import cascade_reducer

        with pytest.raises(ValueError, match="NAVIGATION_PUSH"):

            @cascade_reducer("NAVIGATION_PUSH")
            async def _shadow(action, state):
                return state

    def test_collision_message_points_to_middleware(self):
        from cascadeui.utils import cascade_reducer

        with pytest.raises(ValueError, match="middleware"):

            @cascade_reducer("UNDO")
            async def _shadow(action, state):
                return state

    def test_collision_fires_at_decoration_not_call(self):
        # The raise happens at the @cascade_reducer("X") line, not when the
        # decorated function is later called. Confirms the decorator body
        # itself catches the collision.
        from cascadeui.utils import cascade_reducer

        async def _candidate(action, state):
            return state

        with pytest.raises(ValueError):
            cascade_reducer("VIEW_DESTROYED")(_candidate)

    @pytest.mark.parametrize(
        "action_type, error", [(5, TypeError), (None, TypeError), ([], TypeError), ("", ValueError)]
    )
    def test_an_action_type_that_names_nothing_is_refused(self, action_type, error):
        """Each registered a reducer no dispatch could reach, with nothing
        said; a list raised ``unhashable type`` from the built-in check."""
        from cascadeui.utils import cascade_reducer

        store = get_store()
        before = dict(store.reducers)
        with pytest.raises(
            error, match=r"@cascade_reducer\(\): an action type must be a non-empty string"
        ):

            @cascade_reducer(action_type)
            def _never(action, state):
                return state

        assert store.reducers == before

    def test_custom_action_still_registers(self):
        from cascadeui.utils import cascade_reducer

        store = get_store()

        @cascade_reducer("MY_CUSTOM_ACTION_FOR_TEST")
        async def _handler(action, state):
            return state

        assert "MY_CUSTOM_ACTION_FOR_TEST" in store.reducers
        store._unregister_reducer("MY_CUSTOM_ACTION_FOR_TEST")

    def test_every_core_reducer_is_reserved(self):
        # Drift guard: every action that has a built-in reducer must also be
        # reserved against collision. Adding a reducer without reserving it
        # would let a user @cascade_reducer shadow the library reducer.
        from cascadeui.state.reducers import _BUILTIN_REDUCER_ACTIONS

        store = get_store()
        store._load_core_reducers()
        assert set(store._core_reducers.keys()) <= _BUILTIN_REDUCER_ACTIONS

    def test_dispatch_only_actions_are_reserved_without_reducer(self):
        # Contract: library-owned dispatch-only actions (prune signals) are
        # reserved against @cascade_reducer collision but intentionally have
        # no reducer. The frozenset is a superset of _core_reducers, not an
        # equality relation.
        from cascadeui.state.reducers import _BUILTIN_REDUCER_ACTIONS

        store = get_store()
        store._load_core_reducers()
        dispatch_only = _BUILTIN_REDUCER_ACTIONS - set(store._core_reducers.keys())
        assert dispatch_only == {
            "APPLICATION_SLOTS_PRUNED",
            "APPLICATION_SLOTS_RELOADED",
            "BATCH_COMPLETE",
            "NAVIGATION_REPLACE",
        }

    def test_register_reducer_direct_api_still_allows_override(self):
        # The collision guard is on the decorator only. Direct register_reducer
        # is the escape hatch for advanced cases (tests, custom middleware
        # replacement). Confirms the lower-level API is unaffected.
        store = get_store()
        store._load_core_reducers()

        async def _override(action, state):
            return state

        store._register_reducer("VIEW_UPDATED", _override)
        assert store.reducers["VIEW_UPDATED"] is _override
        store._unregister_reducer("VIEW_UPDATED")


class TestAReducerRegisteredAgain:
    """A cog reload defines the same function again: quiet. Two different reducers for one type warn,
    including two a factory makes, which share a module and qualified name."""

    _SOURCE = (
        "from cascadeui.utils import cascade_reducer\n"
        "@cascade_reducer({action!r})\n"
        "def handler(action, state):\n    return state\n"
    )

    @staticmethod
    def _in_module(module_name, source):
        """Run ``source`` as the body of a module named ``module_name``, as a cog file is run."""
        import types

        module = types.ModuleType(module_name)
        exec(source, module.__dict__)
        return module

    @staticmethod
    def _made():
        # One code object for every function, under one module and qualified
        # name: a factory's reducers, which are different functions.
        async def handler(action, state):
            return state

        return handler

    @staticmethod
    def _overwrites(caplog, action):
        message = f"Overwriting existing reducer for action type: {action}"
        return [r for r in caplog.records if message in r.getMessage()]

    def test_the_same_function_defined_again_replaces_itself_quietly(self, caplog):
        try:
            with caplog.at_level(logging.WARNING, logger="cascadeui"):
                for _ in range(2):
                    self._in_module(
                        "cog_reloaded", self._SOURCE.format(action="RELOADED_REDUCER_TEST")
                    )
            assert [r for r in caplog.records if r.name.startswith("cascadeui")] == []
        finally:
            get_store()._unregister_reducer("RELOADED_REDUCER_TEST")

    @pytest.mark.parametrize("shape", ["function", "partial"])
    def test_one_function_registered_twice_replaces_itself_quietly(self, caplog, shape):
        import functools

        from cascadeui.utils import cascade_reducer

        def reduce(tag, action, state):
            return state

        handler = self._made() if shape == "function" else functools.partial(reduce, "a")
        try:
            with caplog.at_level(logging.WARNING, logger="cascadeui"):
                cascade_reducer("TWICE_REDUCER_TEST")(handler)
                cascade_reducer("TWICE_REDUCER_TEST")(handler)
            assert self._overwrites(caplog, "TWICE_REDUCER_TEST") == []
        finally:
            get_store()._unregister_reducer("TWICE_REDUCER_TEST")

    def test_a_different_reducer_for_the_type_warns(self, caplog):
        from cascadeui.utils import cascade_reducer

        async def other(action, state):
            return state

        try:
            with caplog.at_level(logging.WARNING, logger="cascadeui"):
                cascade_reducer("CLASHING_REDUCER_TEST")(self._made())
                cascade_reducer("CLASHING_REDUCER_TEST")(other)
            assert self._overwrites(caplog, "CLASHING_REDUCER_TEST")
        finally:
            get_store()._unregister_reducer("CLASHING_REDUCER_TEST")

    @staticmethod
    def _made_for(slot):
        # One code object, capturing ``slot``: a factory's reducers.
        async def handler(action, state):
            state.setdefault("application", {})[slot] = True
            return state

        return handler

    def test_two_reducers_a_factory_made_warn(self, caplog):
        from cascadeui.utils import cascade_reducer

        try:
            with caplog.at_level(logging.WARNING, logger="cascadeui"):
                cascade_reducer("FACTORY_REDUCER_TEST")(self._made_for("a"))
                cascade_reducer("FACTORY_REDUCER_TEST")(self._made_for("b"))
            assert self._overwrites(caplog, "FACTORY_REDUCER_TEST")
        finally:
            get_store()._unregister_reducer("FACTORY_REDUCER_TEST")

    def test_a_factory_called_again_with_the_same_arguments_is_quiet(self, caplog):
        """A cog reloaded calls a factory in a module it did not reload again,
        capturing the same values: the same reducer, defined again."""
        from cascadeui.utils import cascade_reducer

        try:
            with caplog.at_level(logging.WARNING, logger="cascadeui"):
                cascade_reducer("REFACTORED_REDUCER_TEST")(self._made_for("a"))
                cascade_reducer("REFACTORED_REDUCER_TEST")(self._made_for("a"))
            assert self._overwrites(caplog, "REFACTORED_REDUCER_TEST") == []
        finally:
            get_store()._unregister_reducer("REFACTORED_REDUCER_TEST")

    def test_two_partials_warn(self, caplog):
        import functools

        from cascadeui.utils import cascade_reducer

        def reduce(tag, action, state):
            return state

        try:
            with caplog.at_level(logging.WARNING, logger="cascadeui"):
                cascade_reducer("PARTIAL_REDUCER_TEST")(functools.partial(reduce, "a"))
                cascade_reducer("PARTIAL_REDUCER_TEST")(functools.partial(reduce, "b"))
            assert self._overwrites(caplog, "PARTIAL_REDUCER_TEST")
        finally:
            get_store()._unregister_reducer("PARTIAL_REDUCER_TEST")


class TestCascadeReducerAcceptsSyncFunctions:
    """A reducer written with a plain ``def`` runs.

    The wrapper awaited its return unconditionally, so a synchronous
    reducer passed decoration, passed dispatch, and then failed on
    awaiting a dict -- which the store caught and logged, leaving the
    state untouched. Nothing raised at the call site and nothing rejected
    it at decoration, so the only signal was an error line.
    """

    async def test_sync_reducer_applies_its_change(self):
        from cascadeui.utils import cascade_reducer

        store = get_store()

        @cascade_reducer("SYNC_REDUCER_TEST")
        def _sync(action, state):
            state.setdefault("application", {})["sync_marker"] = action["payload"]["value"]
            return state

        await store.dispatch("SYNC_REDUCER_TEST", {"value": 42})

        assert store.state["application"]["sync_marker"] == 42

    async def test_async_reducer_still_applies_its_change(self):
        from cascadeui.utils import cascade_reducer

        store = get_store()

        @cascade_reducer("ASYNC_REDUCER_TEST")
        async def _async(action, state):
            state.setdefault("application", {})["async_marker"] = action["payload"]["value"]
            return state

        await store.dispatch("ASYNC_REDUCER_TEST", {"value": 7})

        assert store.state["application"]["async_marker"] == 7


class TestCascadeReducerArity:
    """@cascade_reducer refuses a function that cannot take ``(action, state)``.

    The wrapper takes both whatever the function does, so the arity error
    came from inside every dispatch of the action, which the store logged
    while keeping the state unchanged.
    """

    def test_a_reducer_that_cannot_take_action_and_state_is_refused(self):
        from cascadeui.utils import cascade_reducer

        with pytest.raises(
            TypeError,
            match=r"@cascade_reducer\('ONE_ARG_REDUCER'\) .* cannot be called with \(action, state\)",
        ):

            @cascade_reducer("ONE_ARG_REDUCER")
            def _one(state):
                return state

        assert "ONE_ARG_REDUCER" not in get_store()._custom_reducers

    async def test_a_reducer_taking_its_arguments_through_varargs_runs(self):
        from cascadeui.utils import cascade_reducer

        store = get_store()

        @cascade_reducer("VARARGS_REDUCER")
        def _varargs(*args):
            action, state = args
            state["application"]["varargs_marker"] = action["payload"]["value"]
            return state

        await store.dispatch("VARARGS_REDUCER", {"value": 3})

        assert store.state["application"]["varargs_marker"] == 3


class TestCopyStateMatchesDeepcopy:
    """The hand-rolled state copy stands in for ``copy.deepcopy`` exactly.

    It walks dicts and lists directly and delegates everything else, which
    is where a divergence would hide. The memo is the part worth testing:
    without it a self-referential value recurses until the stack ends, and
    a reference appearing twice in the tree silently becomes two objects.
    """

    def test_a_self_referential_value_terminates(self):
        from cascadeui.utils.decorators import _copy_state

        cyclic = {"a": 1}
        cyclic["self"] = cyclic

        copied = _copy_state(cyclic)

        assert copied is not cyclic
        assert copied["self"] is copied

    def test_a_reference_appearing_twice_stays_one_object(self):
        from cascadeui.utils.decorators import _copy_state

        shared = {"v": 1}
        copied = _copy_state({"x": shared, "y": shared})

        assert copied["x"] is copied["y"]
        assert copied["x"] is not shared

    @pytest.mark.parametrize(
        "value",
        [
            {"a": (1, 2)},
            {"a": {1, 2}},
            {"a": [[1, [2]]]},
            {"a": True, "b": 1},
            {"a": None},
            {"a": {"nested": {"deep": [1, {"x": "y"}]}}},
        ],
    )
    def test_it_agrees_with_deepcopy(self, value):
        import copy as _copy

        from cascadeui.utils.decorators import _copy_state

        def same(a, b):
            # `==` alone would pass a copy that flattened True to 1, which is
            # the divergence most worth catching here.
            if type(a) is not type(b):
                return False
            if isinstance(a, dict):
                return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
            if isinstance(a, (list, tuple)):
                return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
            return a == b

        assert same(_copy_state(value), _copy.deepcopy(value))

    def test_an_exact_type_is_preserved_rather_than_flattened(self):
        from enum import IntEnum

        from cascadeui.utils.decorators import _copy_state

        class Level(IntEnum):
            HIGH = 1

        copied = _copy_state({"a": Level.HIGH})

        assert type(copied["a"]) is Level, "an int subclass must not degrade to int"


class TestInspectorPurgedStaleReducer:
    """INSPECTOR_PURGED_STALE keeps the inspector's own entries and drops everything else."""

    async def test_keeps_inspector_entries_drops_stale_components(self):
        from cascadeui.state.reducers import reduce_inspector_purged_stale

        state = {
            "components": {
                "c-own": {"view_id": "inspector-1", "interactions": []},
                "c-stale-1": {"view_id": "other-view", "interactions": []},
                "c-stale-2": {"view_id": "gone", "interactions": []},
            },
        }
        action = {"type": "INSPECTOR_PURGED_STALE", "payload": {"inspector_id": "inspector-1"}}

        result = await reduce_inspector_purged_stale(action, state)

        assert set(result["components"].keys()) == {"c-own"}

    async def test_keeps_inspector_modal_drops_others(self):
        from cascadeui.state.reducers import reduce_inspector_purged_stale

        state = {
            "modals": {
                "inspector-1": {"submissions": []},
                "other-view": {"submissions": []},
            },
        }
        action = {"type": "INSPECTOR_PURGED_STALE", "payload": {"inspector_id": "inspector-1"}}

        result = await reduce_inspector_purged_stale(action, state)

        assert set(result["modals"].keys()) == {"inspector-1"}

    async def test_empties_components_key_when_no_inspector_entries(self):
        from cascadeui.state.reducers import reduce_inspector_purged_stale

        state = {
            "components": {
                "c-stale": {"view_id": "other", "interactions": []},
            },
        }
        action = {"type": "INSPECTOR_PURGED_STALE", "payload": {"inspector_id": "inspector-1"}}

        result = await reduce_inspector_purged_stale(action, state)

        # Emptied, not removed: ``components`` is canonical state shape.
        assert result["components"] == {}

    async def test_missing_inspector_id_returns_state_unchanged(self):
        from cascadeui.state.reducers import reduce_inspector_purged_stale

        state = {"components": {"c-stale": {"view_id": "other"}}}
        action = {"type": "INSPECTOR_PURGED_STALE", "payload": {}}

        result = await reduce_inspector_purged_stale(action, state)

        assert result is state


class TestPerfSampling:
    """Opt-in profiling records per-dispatch timings to a bounded ring buffer."""

    @staticmethod
    def _clock(monkeypatch):
        """A clock that moves only when a test moves it, for exact timings."""
        now = [0.0]
        monkeypatch.setattr(store_module, "time", SimpleNamespace(perf_counter=lambda: now[0]))
        return now

    @staticmethod
    def _sample(store, action_type):
        return [s for s in store._perf_samples if s["action"] == action_type][-1]

    async def test_reducer_ms_leaves_out_undos_commit_work(self, monkeypatch):
        # Undo records its step as the reducer commits, and that work was
        # timed as the reducer's, so a slow diff read as a slow reducer.
        now = self._clock(monkeypatch)
        store = get_store()
        undo = UndoMiddleware()
        store._add_middleware(undo)
        await undo.initialize(store)
        record = UndoMiddleware._record_commit

        def slow_record(self, *args):
            now[0] += 7.0
            return record(self, *args)

        monkeypatch.setattr(UndoMiddleware, "_record_commit", slow_record)

        async def set_k(action, state):
            return {**state, "application": {**state.get("application", {}), "k": 1}}

        store._register_reducer("SET_K", set_k)
        await store.dispatch("VIEW_CREATED", {"view_id": "a"})
        store._undo_enabled_views["a"] = 20
        store.clear_perf()
        store.enable_perf()
        try:
            await store.dispatch("SET_K", {}, source_id="a")
            sample = self._sample(store, "SET_K")
            assert sample["reducer_ms"] == 0
            assert sample["middleware_ms"] == 7000
        finally:
            store.disable_perf()

    async def test_an_action_a_closed_batch_refused_reports_its_timing(self, monkeypatch):
        # It is announced on the immediate path with its chain already run,
        # and its sample read that path's untouched timers: all zero.
        now = self._clock(monkeypatch)
        store = get_store()
        gate = asyncio.Event()
        waiting = asyncio.Event()

        async def hold_before(action, state, next_fn):
            if action["payload"].get("hold"):
                waiting.set()
                await gate.wait()
            return await next_fn(action, state)

        async def slow(action, state):
            now[0] += 3.0
            return {**state, "application": {**state.get("application", {}), "s": 1}}

        store._add_middleware(hold_before)
        store._register_reducer("SLOW", slow)
        store.clear_perf()
        store.enable_perf()
        try:
            async with store.batch():
                held = asyncio.ensure_future(store.dispatch("SLOW", {"hold": True}))
                await asyncio.wait_for(waiting.wait(), 5)
            gate.set()
            await held
            sample = self._sample(store, "SLOW")
            assert sample["reducer_ms"] == 3000
            assert sample["total_ms"] == 3000
        finally:
            gate.set()
            store.disable_perf()

    async def test_a_batched_dispatch_inside_another_times_nothing_into_it(self, monkeypatch):
        # Its reducer wrote into the timing slot of the dispatch whose chain
        # it ran inside, so an instant reducer read as a slow one.
        now = self._clock(monkeypatch)
        store = get_store()

        async def saga(action, state, next_fn):
            result = await next_fn(action, state)
            if action["type"] == "OUTER":
                async with store.batch():
                    await store.dispatch("INNER", {})
            return result

        async def outer(action, state):
            return {**state, "application": {**state.get("application", {}), "o": 1}}

        async def inner(action, state):
            now[0] += 5.0
            return {**state, "application": {**state.get("application", {}), "i": 1}}

        store._add_middleware(saga)
        store._register_reducer("OUTER", outer)
        store._register_reducer("INNER", inner)
        store.clear_perf()
        store.enable_perf()
        try:
            await store.dispatch("OUTER", {})
            sample = self._sample(store, "OUTER")
            assert sample["reducer_ms"] == 0
            assert sample["middleware_ms"] == 5000
        finally:
            store.disable_perf()

    async def test_disabled_by_default(self):
        store = get_store()
        store.clear_perf()
        store.disable_perf()
        await store.dispatch("PERF_NOOP_1")
        assert len(store._perf_samples) == 0

    async def test_enabled_records_sample(self):
        store = get_store()
        store.clear_perf()
        store.enable_perf()
        try:
            await store.dispatch("PERF_NOOP_2")
            assert len(store._perf_samples) == 1
            sample = store._perf_samples[-1]
            assert sample["action"] == "PERF_NOOP_2"
            assert sample["total_ms"] >= 0
            assert sample["reducer_ms"] >= 0
            assert sample["middleware_ms"] >= 0
            assert sample["notify_ms"] >= 0
            assert "timestamp" in sample
            assert "subscribers" in sample
        finally:
            store.disable_perf()

    async def test_ring_buffer_caps_at_100(self):
        store = get_store()
        store.clear_perf()
        store.enable_perf()
        try:
            for i in range(120):
                await store.dispatch("PERF_FLOOD")
            assert len(store._perf_samples) == 100
        finally:
            store.disable_perf()

    def test_clear_wipes_both_buffers(self):
        store = get_store()
        store._perf_samples.append({"action": "X"})
        store._refresh_samples.append({"view_class": "Y"})
        store.clear_perf()
        assert len(store._perf_samples) == 0
        assert len(store._refresh_samples) == 0

    def test_clear_wipes_edit_stack(self):
        """A stale in-progress dispatch's counter cannot leak across clears."""
        store = get_store()
        store._perf_edit_stack.append(5)
        store.clear_perf()
        assert store._perf_edit_stack == []

    async def test_sample_records_edits_field(self):
        """Every profiled dispatch records an ``edits`` count, finalized to
        an int once ``_flush_notifications()`` drains any in-flight
        subscriber tasks that might still be incrementing the counter.
        """
        store = get_store()
        store.clear_perf()
        store.enable_perf()
        try:
            await store.dispatch("PERF_EDIT_BARE")
            await store._flush_notifications()
            sample = store._perf_samples[-1]
            assert sample["edits"] == 0
        finally:
            store.disable_perf()

    async def test_edits_increment_from_refresh(self):
        """A subscriber that mutates the current dispatch's edit counter
        via the contextvar (the same path ``refresh()`` uses) bumps
        the sample's ``edits`` field after ``_flush_notifications()``.
        """
        store = get_store()
        store.clear_perf()
        store.enable_perf()

        async def fake_subscriber(state, action):
            store._record_edit()

        store.subscribe("tester", fake_subscriber)
        try:
            await store.dispatch("PERF_EDIT_ONE")
            await store._flush_notifications()
            sample = store._perf_samples[-1]
            assert sample["edits"] == 1
        finally:
            store._unsubscribe("tester")
            store.disable_perf()

    async def test_edits_stack_nests_correctly(self):
        """Contextvar-based edit attribution keeps nested dispatches
        isolated: the OUTER sample's counter stays pinned even when an
        INNER dispatch fires inside a subscriber and bumps its own.
        """
        store = get_store()
        store.clear_perf()
        store.enable_perf()

        async def nested_subscriber(state, action):
            if action["type"] != "OUTER":
                return
            # Bump the outer dispatch's counter via contextvar
            store._record_edit()
            # Fire an inner dispatch that itself edits. The inner
            # dispatch sets its own contextvar for the duration of the
            # inner body and restores this task's counter on exit.
            await store.dispatch("INNER")

        async def inner_edit_subscriber(state, action):
            if action["type"] != "INNER":
                return
            store._record_edit()

        store.subscribe("nest", nested_subscriber)
        store.subscribe("inner", inner_edit_subscriber)
        try:
            await store.dispatch("OUTER")
            await store._flush_notifications()
            samples_by_action = {s["action"]: s for s in store._perf_samples}
            assert samples_by_action["OUTER"]["edits"] == 1
            assert samples_by_action["INNER"]["edits"] == 1
        finally:
            store._unsubscribe("nest")
            store._unsubscribe("inner")

    async def test_a_dispatch_that_ends_first_leaves_the_others_frame(self):
        """Each profiled dispatch removed its edit frame with ``list.remove``,
        and two frames holding equal counts are equal lists: a dispatch that
        ended while an earlier one ran took the earlier one's frame, so an
        edit credited to the top frame went to the dispatch that had ended."""
        store = get_store()
        store.clear_perf()
        held, release = asyncio.Event(), asyncio.Event()

        async def holding(action, state, next_fn):
            if action["type"] == "PERF_HELD":
                held.set()
                await release.wait()
            return await next_fn(action, state)

        store._add_middleware(holding)
        store.enable_perf()
        try:
            first = asyncio.ensure_future(store.dispatch("PERF_HELD"))
            await asyncio.wait_for(held.wait(), 5)
            await store.dispatch("PERF_QUICK")
            # Outside every dispatch's context: credited to the top frame.
            store._record_edit()
            release.set()
            await asyncio.wait_for(first, 5)
            await store._flush_notifications()
            samples = {s["action"]: s for s in store._perf_samples}
            assert samples["PERF_HELD"]["edits"] == 1
            assert samples["PERF_QUICK"]["edits"] == 0
        finally:
            release.set()
            store.disable_perf()
            store._remove_middleware(holding)

    async def test_a_batch_that_flushes_first_leaves_the_others_frame(self):
        """The batch flush removed its frame the same way, so a batch whose
        flush ended while an earlier one's hooks ran took the earlier one's
        frame."""
        store = get_store()
        store.clear_perf()
        held, release = asyncio.Event(), asyncio.Event()

        async def holding(action, state):
            held.set()
            await release.wait()

        async def earlier():
            async with store.batch():
                await store.dispatch("PERF_BATCH_HELD")

        store.on("PERF_BATCH_HELD", holding)
        store.enable_perf()
        try:
            first = asyncio.ensure_future(earlier())
            await asyncio.wait_for(held.wait(), 5)
            async with store.batch():
                await store.dispatch("PERF_BATCH_QUICK")
            store._record_edit()
            release.set()
            await asyncio.wait_for(first, 5)
            await store._flush_notifications()
            quick, slow = [s for s in store._perf_samples if s["action"] == "BATCH_COMPLETE"]
            assert (quick["edits"], slow["edits"]) == (0, 1)
        finally:
            release.set()
            store.off("PERF_BATCH_HELD", holding)
            store.disable_perf()

    async def test_sample_splits_middleware_from_reducer(self):
        """A slow middleware inflates ``middleware_ms`` without polluting
        ``reducer_ms``. Uses a no-op reducer (dispatch-only action) so the
        reducer branch exits fast, then asserts middleware dominates the
        chain total.
        """
        store = get_store()
        store.clear_perf()

        async def slow_middleware(action, state, next_fn):
            if action["type"] == "PERF_SLOW_MW":
                await asyncio.sleep(0.02)  # 20ms
            return await next_fn(action, state)

        store._add_middleware(slow_middleware)
        store.enable_perf()
        try:
            await store.dispatch("PERF_SLOW_MW")
            sample = store._perf_samples[-1]
            # The 20ms sleep lands in middleware, not reducer.
            assert sample["middleware_ms"] >= 15.0
            assert sample["reducer_ms"] < 5.0
        finally:
            store.disable_perf()
            store._remove_middleware(slow_middleware)

    async def test_sample_splits_reducer_from_middleware(self):
        """A slow reducer inflates ``reducer_ms`` without polluting
        ``middleware_ms``. The registered reducer awaits a small sleep;
        the middleware chain is empty so ``middleware_ms`` reflects only
        the chain-wrap overhead, which should stay close to zero.
        """
        store = get_store()
        store.clear_perf()

        async def slow_reducer(action, state):
            await asyncio.sleep(0.02)
            return state

        store._register_reducer("PERF_SLOW_REDUCER", slow_reducer)
        store.enable_perf()
        try:
            await store.dispatch("PERF_SLOW_REDUCER")
            sample = store._perf_samples[-1]
            assert sample["reducer_ms"] >= 15.0
            assert sample["middleware_ms"] < 5.0
        finally:
            store.disable_perf()
            store._unregister_reducer("PERF_SLOW_REDUCER")

    async def test_a_batched_reducer_times_into_no_other_dispatchs_slot(self):
        """Reducer timing binds to its own dispatch, not to a shared stack top.

        A batched action owns no per-action sample; it accounts for itself
        under the batch's. Writing into the top of a shared stack put its
        reducer time on whichever unbatched dispatch was concurrently in
        flight, so the slot is reached through a contextvar each dispatch
        binds for itself, and a batched action's is its own.
        """
        store = get_store()
        store.clear_perf()
        bound = []

        async def probe_reducer(action, state):
            bound.append(_CURRENT_REDUCER_MS.get())
            return state

        store._register_reducer("PERF_SLOT_PROBE", probe_reducer)
        store.enable_perf()
        try:
            await store.dispatch("PERF_SLOT_PROBE")
            async with store.batch():
                await store.dispatch("PERF_SLOT_PROBE")
        finally:
            store.disable_perf()
            store._unregister_reducer("PERF_SLOT_PROBE")

        assert bound[0] is not None, "an unbatched dispatch collects its own reducer time"
        assert bound[1] is not bound[0], "a batched action writes into no other dispatch's slot"
        samples = [s for s in store._perf_samples if s["action"] == "PERF_SLOT_PROBE"]
        assert len(samples) == 1, "a batched action records no sample of its own"

    async def test_notify_sample_per_subscriber(self):
        """Each subscriber touched by a dispatch produces exactly one
        ``_notify_samples`` entry with subscriber_id, action, and ms.
        """
        store = get_store()
        store.clear_perf()

        async def s1(state, action):
            pass

        async def s2(state, action):
            pass

        store.subscribe("sub_alpha", s1, action_filter={"PERF_NOTIFY"})
        store.subscribe("sub_beta", s2, action_filter={"PERF_NOTIFY"})
        store.enable_perf()
        try:
            await store.dispatch("PERF_NOTIFY")
            await store._flush_notifications()
            # Only the two subscribed handlers fired; pre-existing
            # subscribers with other filters produce no samples.
            samples = [s for s in store._notify_samples if s["action"] == "PERF_NOTIFY"]
            ids = {s["subscriber_id"] for s in samples}
            assert ids == {"sub_alpha", "sub_beta"}
            for s in samples:
                assert s["ms"] >= 0
                assert s["action"] == "PERF_NOTIFY"
        finally:
            store.disable_perf()
            store._unsubscribe("sub_alpha")
            store._unsubscribe("sub_beta")

    async def test_slow_subscriber_isolated_in_samples(self):
        """A slow subscriber's ms reading reflects its own wall time,
        not the fan-out total.  A fast sibling records a small ms.
        """
        store = get_store()
        store.clear_perf()

        async def slow_sub(state, action):
            # Timed on the clock the samples use: before Python 3.13 the
            # loop's clock on Windows moves in ~16 ms steps, so a plain 20 ms
            # sleep can read as less.
            start = time.perf_counter()
            while time.perf_counter() - start < 0.02:
                await asyncio.sleep(0.001)

        async def fast_sub(state, action):
            pass

        store.subscribe("slow", slow_sub, action_filter={"PERF_NOTIFY_MIX"})
        store.subscribe("fast", fast_sub, action_filter={"PERF_NOTIFY_MIX"})
        store.enable_perf()
        try:
            await store.dispatch("PERF_NOTIFY_MIX")
            await store._flush_notifications()
            by_id = {
                s["subscriber_id"]: s["ms"]
                for s in store._notify_samples
                if s["action"] == "PERF_NOTIFY_MIX"
            }
            assert by_id["slow"] >= 20.0
            # The fast subscriber never yields, so no other subscriber runs
            # inside its window, and its reading reaches 20 ms only if it took
            # in time from outside that window, such as the slow one's.
            assert by_id["fast"] < 20.0
        finally:
            store.disable_perf()
            store._unsubscribe("slow")
            store._unsubscribe("fast")

    async def test_crashing_subscriber_still_records_sample(self):
        """A subscriber that raises still contributes a sample -- its
        cost counts even when the callback fails.  The ``finally`` guard
        in ``_safe_notify`` makes this invariant.
        """
        store = get_store()
        store.clear_perf()

        async def crashing_sub(state, action):
            raise RuntimeError("deliberate")

        store.subscribe("crash", crashing_sub, action_filter={"PERF_NOTIFY_ERR"})
        store.enable_perf()
        try:
            await store.dispatch("PERF_NOTIFY_ERR")
            await store._flush_notifications()
            samples = [
                s
                for s in store._notify_samples
                if s["action"] == "PERF_NOTIFY_ERR" and s["subscriber_id"] == "crash"
            ]
            assert len(samples) == 1
            assert samples[0]["ms"] >= 0
        finally:
            store.disable_perf()
            store._unsubscribe("crash")

    def test_clear_wipes_notify_samples(self):
        """Clearing perf drains the per-subscriber ring as well."""
        store = get_store()
        store._notify_samples.append({"subscriber_id": "x", "action": "Y", "ms": 1.0})
        store.clear_perf()
        assert len(store._notify_samples) == 0


class TestSelectorCompareShortcutsOnIdentity:
    """A selector returning the same object must not be walked to prove it.

    Dict and list equality have no identity shortcut, so a bare whole-bucket
    selector compared every entry on every dispatch to reach the same answer
    ``is`` gives immediately. Views never paid this: ``_build_selector``
    returns a tuple, and tuple comparison does shortcut identical elements.
    It fell on direct ``store.subscribe`` callers instead.
    """

    class _CountingDict(dict):
        compares = 0

        def __eq__(self, other):
            type(self).compares += 1
            return super().__eq__(other)

        __hash__ = None

    async def test_an_unchanged_selection_is_not_compared_entry_by_entry(self):
        store = get_store()
        bucket = self._CountingDict({"a": 1})
        store.state["application"]["bucket"] = bucket
        notified = []

        async def handler(state, action):
            notified.append(action["type"])

        store.subscribe("identity-sub", handler, selector=lambda s: s["application"]["bucket"])

        await store.dispatch("WARM", {})
        await store._flush_notifications()
        type(bucket).compares = 0

        await store.dispatch("AGAIN", {})
        await store._flush_notifications()

        assert type(bucket).compares == 0, "identity must answer before equality is tried"

    async def test_a_changed_selection_still_notifies(self):
        store = get_store()
        store.state["application"]["bucket"] = {"a": 1}
        seen = []

        async def handler(state, action):
            seen.append(action["type"])

        store.subscribe("changed-sub", handler, selector=lambda s: s["application"]["bucket"])

        await store.dispatch("FIRST", {})
        await store._flush_notifications()
        store.state["application"]["bucket"] = {"a": 2}
        await store.dispatch("SECOND", {})
        await store._flush_notifications()

        # FIRST leaves the bucket as it was when subscribing.
        assert seen == ["SECOND"]


class TestCascadeReducerRejectsANonStateReturn:
    """Forgetting the ``return`` must not install the return value as the state.

    The store assigns whatever the reducer hands back. A reducer that fell off
    the end returned ``None``, which became the entire state, and the failure
    surfaced at whichever unrelated read came next.
    """

    async def test_a_reducer_with_no_return_leaves_the_state_alone(self):
        from cascadeui.utils import cascade_reducer

        store = get_store()
        store.state = StateStore._build_initial_state()
        store.state["application"]["keepme"] = {"n": 1}
        before = store.state

        @cascade_reducer("NO_RETURN_PROBE")
        def _forgot(action, state):
            state["application"]["keepme"]["n"] = 2

        await store.dispatch("NO_RETURN_PROBE", {})

        assert store.state is before
        assert store.state["application"]["keepme"]["n"] == 1

    async def test_the_decorator_returns_the_function_unchanged(self):
        """The decorated name was the store's async wrapper, so calling a
        plain def reducer returned a coroutine."""
        from cascadeui.utils.decorators import cascade_reducer

        store = get_store()
        store.state = StateStore._build_initial_state()

        def tally(action, state):
            state["application"]["tally"] = action["payload"]["n"]
            return state

        decorated = cascade_reducer("TALLY_SET")(tally)
        assert decorated is tally

        state = {"application": {}}
        assert tally({"payload": {"n": 4}}, state) is state
        assert state["application"]["tally"] == 4

        await store.dispatch("TALLY_SET", {"n": 7})
        assert store.state["application"]["tally"] == 7

    async def test_the_error_names_the_reducer_and_the_fix(self, caplog):
        from cascadeui.utils.decorators import cascade_reducer

        store = get_store()
        store.state = StateStore._build_initial_state()

        @cascade_reducer("NON_DICT_RETURN_PROBE")
        def _wrong(action, state):
            return ["not", "a", "state"]

        with caplog.at_level(logging.ERROR, logger="cascadeui"):
            await store.dispatch("NON_DICT_RETURN_PROBE", {})

        messages = [
            record.getMessage()
            for record in caplog.records
            if record.name.startswith("cascadeui") and record.levelno == logging.ERROR
        ]
        assert any(
            "_wrong" in m and "NON_DICT_RETURN_PROBE" in m and "return state" in m for m in messages
        ), messages
