"""Fan-out persistence middleware tests.

Exercises :class:`~cascadeui.state.middleware.persistence.PersistenceMiddleware`
against an :class:`~cascadeui.persistence.InMemoryBackend`.

Routing tests check that each action type lands in the right namespace
(registry, application) and that bookkeeping actions never produce
writes. Scheduling tests override ``interval`` and ``max_age`` on the
namespace state so debounce/ceiling/backoff behavior can be observed
in milliseconds rather than seconds. Retry tests drive the failure
path by patching the backend's ``row_upsert`` to raise.
"""

# // ========================================( Modules )======================================== // #


import asyncio
import importlib.util
import json
import logging
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest
from discord.ext import commands
from discord.gateway import DiscordWebSocket
from discord.ui import ActionRow, TextDisplay
from helpers import (
    RenderableLayoutView,
    eager_tasks,
    lazy_tasks,
    make_interaction,
    needs_eager_tasks,
    refused_by_closed_session,
    slot_rows,
    until,
    whole_slot_rows,
)

from cascadeui.components.base import (
    DynamicPersistentButton,
    StatefulButton,
    _dynamic_button_classes,
)
from cascadeui.exceptions import (
    PersistenceInitError,
    PersistenceRehydrateError,
    PersistenceSchemaError,
)
from cascadeui.persistence import (
    ApplicationPersistence,
    InMemoryBackend,
    PersistenceManager,
    RegistryPersistence,
    SlotPolicy,
)
from cascadeui.persistence.manager import _parse_slot_rows
from cascadeui.persistence.schema import (
    CURRENT_SCHEMA_VERSIONS,
    TABLE_APPLICATION_SLOTS,
    TABLE_PERSISTENT_VIEWS,
)
from cascadeui.setup import setup_middleware
from cascadeui.state import slots as _slots_module
from cascadeui.state.middleware import UndoMiddleware
from cascadeui.state.middleware.persistence import PersistenceMiddleware
from cascadeui.state.singleton import get_store
from cascadeui.state.slots import access_slot
from cascadeui.utils.decorators import cascade_reducer
from cascadeui.views.layout import StatefulLayoutView
from cascadeui.views.persistent import PersistentLayoutView

# // ========================================( Fixtures )======================================== // #


# A register/unregister or a routed write spawns a registry- or
# application-namespace flush task on the returned middleware. Left
# uncancelled, that task is bound to the test's own event loop, which
# pytest-asyncio closes at teardown -- the task can never resume, and the
# coroutine it awaits is collected as "never awaited" whenever the garbage
# collector next runs, which can land during an unrelated, later test.
# Draining here, once per test, covers every test that reaches
# _make_middleware() regardless of which class calls it.
_pending_test_middleware = []


@pytest.fixture(autouse=True)
async def _drain_persistence_middleware():
    yield
    while _pending_test_middleware:
        await _pending_test_middleware.pop()._flush_all()


async def _make_middleware(
    *,
    registry: bool = True,
    application: bool = True,
) -> tuple[PersistenceMiddleware, PersistenceManager, InMemoryBackend]:
    """Construct a manager + middleware + backend wired to the singleton store.

    One shared :class:`InMemoryBackend` across both namespaces keeps
    tests terse; tests that need isolation per namespace can override
    ``ns.backend`` directly on the middleware.
    """
    backend = InMemoryBackend()
    await backend.initialize()
    store = get_store()
    mgr = PersistenceManager(
        store=store,
        registry=RegistryPersistence(backend=backend if registry else None),
        application=ApplicationPersistence(backend=backend if application else None),
    )
    middleware = PersistenceMiddleware(mgr)
    _pending_test_middleware.append(middleware)
    return middleware, mgr, backend


def _library_error(record) -> bool:
    # asyncio logs a pending task an earlier test left behind whenever the
    # collector happens to reach it, so only the library's own records count.
    return record.levelname == "ERROR" and record.name.startswith("cascadeui")


def _library_log(caplog) -> str:
    """The library's own captured messages, one per line."""
    return "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("cascadeui"))


async def _drain(middleware: PersistenceMiddleware) -> None:
    """Await all pending flush tasks so the backend reflects in-flight writes."""
    tasks = [t for t in middleware._tasks if not t.done()]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def _register_fake_view(store, **attrs):
    """Register a stand-in live view through the store's own registration seam.

    ``get_active_view`` answers from the key index ``_register_view``
    maintains, so a view written straight into ``_active_views`` is invisible
    to it. ``instance_scope=None`` keeps the stand-in out of the instance index.
    """
    view = SimpleNamespace(
        id="fake-id",
        instance_scope=None,
        user_id=None,
        guild_id=None,
        _instance_root_class="FakeView",
        _cascadeui_participants=set(),
        is_finished=lambda: False,
        **attrs,
    )
    store._register_view(view)
    return view


# // ========================================( Routing: bookkeeping skip )======================================== // #


class TestMiddlewareBookkeepingSkip:
    """Bookkeeping actions must never produce backend writes."""

    @pytest.mark.parametrize(
        "action_type",
        [
            "SESSION_CREATED",
            "VIEW_CREATED",
            "VIEW_DESTROYED",
            "NAVIGATION_PUSH",
            "BATCH_COMPLETE",
            "APPLICATION_SLOTS_PRUNED",
            "APPLICATION_SLOTS_RELOADED",
        ],
    )
    async def test_bookkeeping_produces_no_write(self, action_type):
        middleware, mgr, backend = await _make_middleware()

        async def passthrough(action, state):
            return state

        await middleware(
            {"type": action_type, "payload": {}},
            middleware._store.state,
            passthrough,
        )
        await _drain(middleware)

        for ns in (middleware._ns_registry, middleware._ns_application):
            assert not ns.dirty_rows
            assert not ns.deleted_keys


# // ========================================( Routing: application )======================================== // #


class TestMiddlewareRoutesApplication:
    """Application slot changes drive application-namespace writes."""

    async def test_slot_change_queues_upsert(self):
        middleware, mgr, backend = await _make_middleware()
        # Tight debounce so the test finishes in milliseconds.
        middleware._ns_application.interval = 0.01
        middleware._ns_application.max_age = 0.02

        store = middleware._store
        # Opt the slot in; the middleware only scans persistent slots.
        _slots_module._PERSISTENT_SLOTS.add("prefs")

        # Seed state_before, then set an application slot and run the
        # middleware with a next_fn that returns the mutated state.
        state_before = store.state

        async def mutate_app(action, state):
            new = dict(state)
            new["application"] = {**state.get("application", {}), "prefs": {"theme": "dark"}}
            store.state = new
            return new

        await middleware({"type": "SET_PREFS", "payload": {}}, state_before, mutate_app)

        # A dict slot is queued as its base row and a row per key.
        queued = middleware._ns_application.dirty_rows
        assert {key: json.loads(row["payload"]) for key, row in queued.items()} == {
            ("prefs", ""): {},
            ("prefs", "theme"): "dark",
        }

        # Let the scheduled task fire and reach the backend.
        await asyncio.sleep(0.05)
        await _drain(middleware)

        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        assert len(rows) == 1
        assert rows[0]["slot_name"] == "prefs"

    async def test_set_scoped_is_saved(self):
        """set_scoped() wrote in place outside any dispatch, so a persistent slot
        kept the write in memory only, until a later dispatch wrote the slot."""
        store = get_store()
        backend = InMemoryBackend()
        persistence = PersistenceMiddleware(backend=backend)
        await setup_middleware(persistence)
        try:
            access_slot(store.state, "scoped", persistent=True)
            store.set_scoped("user", {"seeded": True}, user_id=7)
            await persistence._flush_all()

            rows = whole_slot_rows(
                await backend.row_select(TABLE_APPLICATION_SLOTS, {"slot_name": "scoped"})
            )
            assert json.loads(rows[0]["payload"]) == {"user:7": {"seeded": True}}
        finally:
            await persistence._flush_for_close()

    async def _write_slot(self, value):
        """Route one write of ``value`` into the persistent slot ``scores``."""
        middleware, mgr, backend = await _make_middleware()
        store = middleware._store
        _slots_module._PERSISTENT_SLOTS.add("scores")

        async def mutate_app(action, state):
            new = dict(state)
            new["application"] = {**state.get("application", {}), "scores": value}
            store.state = new
            return new

        await middleware({"type": "SET_SCORES", "payload": {}}, store.state, mutate_app)
        # The key check runs when the write takes the row.
        await middleware._flush_all()
        return middleware

    async def _entries(self, middleware):
        rows = await middleware._ns_application.backend.row_select(TABLE_APPLICATION_SLOTS)
        return {row["slot_key"]: json.loads(row["payload"]) for row in rows}

    async def test_a_value_that_cannot_be_saved_costs_its_own_entry_alone(self, caplog):
        """One person's Member in the scoped slot stopped every person's data from
        being saved, at the close included."""
        middleware = await self._write_slot({"kael": {"n": 1}, "mira": {"n": 1}})
        caplog.clear()

        async def commit(value):
            async def write(action, state):
                new = {**state, "application": {**state["application"], "scores": value}}
                middleware._store.state = new
                return new

            store = middleware._store
            await middleware({"type": "SET_SCORES", "payload": {}}, store.state, write)
            await middleware._flush_all()
            return await self._entries(middleware)

        saved = await commit({"kael": {"n": object()}, "mira": {"n": 50}, "ren": {"n": object()}})

        assert saved == {"": {}, "kael": {"n": 1}, "mira": {"n": 50}}
        errors = [r.getMessage() for r in caplog.records if _library_error(r)]
        assert len(errors) == 2
        assert "Entry 'kael' of application slot 'scores' was not saved" in errors[0]
        assert "last saved value stays" in errors[0] and "has no row" in errors[1]

        # Put right, the entry saves again.
        assert (await commit({"kael": {"n": 2}, "mira": {"n": 50}}))["kael"] == {"n": 2}

    async def test_int_key_logs_an_error_and_still_saves(self, caplog):
        """An int key reads back as a string after a restart, so it is named.

        The row is still queued: refusing it would drop every other entry
        in the slot as well.
        """
        middleware = await self._write_slot({42: {"wins": 3}, "7": {"wins": 1}})

        errors = [r.getMessage() for r in caplog.records if _library_error(r)]
        assert len(errors) == 1
        assert "'scores'" in errors[0]
        assert "42" in errors[0] and "'42'" in errors[0]
        assert "str(user_id)" in errors[0]
        rows = whole_slot_rows(
            await middleware._ns_application.backend.row_select(TABLE_APPLICATION_SLOTS)
        )
        assert json.loads(rows[0]["payload"]) == {"42": {"wins": 3}, "7": {"wins": 1}}

    async def test_a_slot_holding_a_plain_number_is_written(self):
        """The key check walked the number as a container and raised inside
        the write, after the rows had been taken, so the write was lost."""
        middleware = await self._write_slot(5)

        rows = whole_slot_rows(
            await middleware._ns_application.backend.row_select(TABLE_APPLICATION_SLOTS)
        )
        assert [json.loads(row["payload"]) for row in rows] == [5]

    async def test_nested_non_string_key_is_named_with_its_path(self, caplog):
        await self._write_slot({"guild": {"members": [{"ok": 1}, {(1, 2): "x"}]}})

        errors = [r.getMessage() for r in caplog.records if _library_error(r)]
        # A tuple key is not JSON-serializable at all, so the slot is not
        # saved and the serialization error fires instead; a bool key is
        # serializable.
        assert len(errors) == 1
        assert "'scores' was not saved" in errors[0] and ".id" in errors[0]

        caplog.clear()
        await self._write_slot({"guild": {"members": [{"ok": 1}, {True: "x"}]}})
        errors = [r.getMessage() for r in caplog.records if _library_error(r)]
        assert len(errors) == 1
        assert "scores['guild']['members'][1]" in errors[0]
        assert "'true'" in errors[0]

    async def test_the_same_key_note_is_logged_once(self, caplog):
        """A slot written on every change logged the same ERROR each time."""
        middleware, mgr, backend = await _make_middleware()
        store = middleware._store
        _slots_module._PERSISTENT_SLOTS.add("scores")

        for wins in (3, 4):

            async def mutate_app(action, state, wins=wins):
                new = dict(state)
                new["application"] = {**state.get("application", {}), "scores": {42: wins}}
                store.state = new
                return new

            await middleware({"type": "SET_SCORES", "payload": {}}, store.state, mutate_app)
            await middleware._flush_all()

        errors = [r.getMessage() for r in caplog.records if _library_error(r)]
        assert len(errors) == 1

    async def test_a_slot_changed_many_times_is_checked_once_per_write(self, monkeypatch):
        # One scoped slot holds every user's data, so walking it at every
        # commit made each scoped write cost more the more users the bot had.
        # The check walks each row a write takes, once: the base row and the
        # one entry, however many times it changed.
        from cascadeui.state.middleware import persistence as persistence_module

        middleware, mgr, backend = await _make_middleware()
        store = middleware._store
        _slots_module._PERSISTENT_SLOTS.add("scores")
        checked = []
        real = persistence_module._key_coercion_note
        monkeypatch.setattr(
            persistence_module,
            "_key_coercion_note",
            lambda value, root: checked.append(root) or real(value, root),
        )

        for wins in range(5):

            async def mutate_app(action, state, wins=wins):
                new = dict(state)
                new["application"] = {**state.get("application", {}), "scores": {"a": wins}}
                store.state = new
                return new

            await middleware({"type": "SET_SCORES", "payload": {}}, store.state, mutate_app)
        await middleware._flush_all()
        assert checked == ["scores", "scores['a']"]

    async def test_each_write_checks_only_the_slots_it_takes(self, monkeypatch):
        from cascadeui.state.middleware import persistence as persistence_module

        middleware, mgr, backend = await _make_middleware()
        store = middleware._store
        checked = []
        real = persistence_module._key_coercion_note
        monkeypatch.setattr(
            persistence_module,
            "_key_coercion_note",
            lambda value, root: checked.append(root) or real(value, root),
        )
        for slot in ("first", "second"):
            _slots_module._PERSISTENT_SLOTS.add(slot)

            async def mutate_app(action, state, slot=slot):
                new = {**state, "application": {**state.get("application", {}), slot: {"a": 1}}}
                store.state = new
                return new

            await middleware({"type": "SET_SLOT", "payload": {}}, store.state, mutate_app)
            await middleware._flush_all()
            # A value left here would be serialized again at every later write.
            assert not middleware._ns_application.unchecked
        assert checked == ["first", "first['a']", "second", "second['a']"]

    async def test_a_value_changed_in_place_after_it_was_queued_is_still_written(self):
        # The key check read the live value, which seed_initial_state or a
        # raw reducer can change in place after it was queued: a key JSON
        # refuses made it raise after the flush had taken the rows, so every
        # slot in that write was lost. A cycle took the same guard, and would
        # hang this test rather than fail it, so the tuple key stands for both.
        middleware, mgr, backend = await _make_middleware()
        store = middleware._store
        for slot in ("p", "q"):
            _slots_module._PERSISTENT_SLOTS.add(slot)
        p_value = {"a": {"n": 1}}

        async def mutate_app(action, state):
            application = {**state.get("application", {}), "p": p_value, "q": {"b": 1}}
            new = {**state, "application": application}
            store.state = new
            return new

        await middleware({"type": "SET_BOTH", "payload": {}}, store.state, mutate_app)
        # The slot's own keys and an entry are checked apart.
        p_value[(1, 2)] = "x"
        p_value["a"][(1, 2)] = "x"
        await middleware._flush_all()
        rows = {
            row["slot_name"]: json.loads(row["payload"])
            for row in whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        }
        assert rows == {"p": {"a": {"n": 1}}, "q": {"b": 1}}

    async def test_a_slot_removed_before_its_write_is_not_checked(self, caplog):
        # Only a value the write takes is checked; this one is never written.
        middleware, mgr, backend = await _make_middleware()
        store = middleware._store
        _slots_module._PERSISTENT_SLOTS.add("scores")

        for value in ({42: 1}, None):

            async def mutate_app(action, state, value=value):
                application = dict(state.get("application", {}))
                if value is None:
                    application.pop("scores", None)
                else:
                    application["scores"] = value
                new = {**state, "application": application}
                store.state = new
                return new

            await middleware({"type": "SET_SCORES", "payload": {}}, store.state, mutate_app)
        await middleware._flush_all()
        assert not [r for r in caplog.records if _library_error(r)]

    async def test_a_key_colliding_with_its_string_form_is_named(self, caplog):
        """Both are saved under one JSON key, and a restart keeps one value."""
        await self._write_slot({42: "int", "42": "str"})

        errors = [r.getMessage() for r in caplog.records if _library_error(r)]
        assert len(errors) == 1
        assert "keeps only one" in errors[0]

    async def test_string_keys_log_nothing(self, caplog):
        middleware = await self._write_slot({"42": {"wins": 3}, "nested": {"a": [{"b": 1}]}})

        assert not [r for r in caplog.records if _library_error(r)]
        rows = whole_slot_rows(
            await middleware._ns_application.backend.row_select(TABLE_APPLICATION_SLOTS)
        )
        assert [row["slot_name"] for row in rows] == ["scores"]

    async def test_config_declared_policy_slot_queues_upsert(self):
        """A persistent SlotPolicy is enough on its own to reach the backend.

        Deliberately omits the ``_PERSISTENT_SLOTS.add`` its sibling tests
        perform: proving that manual step is unnecessary is the point. The
        policy registered the TTL and nothing else, so the opt-in scan
        skipped the slot and this write went nowhere.
        """
        backend = InMemoryBackend()
        await backend.initialize()
        store = get_store()
        mgr = PersistenceManager(
            store=store,
            registry=RegistryPersistence(backend=backend),
            application=ApplicationPersistence(
                backend=backend,
                slots={"user_preferences": SlotPolicy(persistent=True)},
            ),
        )
        middleware = PersistenceMiddleware(mgr)
        middleware._ns_application.interval = 0.01
        middleware._ns_application.max_age = 0.02

        state_before = store.state

        async def mutate_app(action, state):
            new = dict(state)
            new["application"] = {
                **state.get("application", {}),
                "user_preferences": {"theme": "dark"},
            }
            store.state = new
            return new

        await middleware({"type": "SET_PREFS", "payload": {}}, state_before, mutate_app)

        assert "user_preferences" in _queued(middleware._ns_application)

        await asyncio.sleep(0.05)
        await _drain(middleware)

        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        assert [r["slot_name"] for r in rows] == ["user_preferences"]

    async def test_slot_set_to_none_queues_delete(self):
        middleware, mgr, backend = await _make_middleware()
        middleware._ns_application.interval = 0.01
        store = middleware._store
        _slots_module._PERSISTENT_SLOTS.add("prefs")

        # Prime: slot present.
        store.state = {
            "application": {"prefs": {"theme": "dark"}},
            "sessions": {},
        }

        async def clear_slot(action, state):
            new = dict(state)
            new["application"] = {**state["application"], "prefs": None}
            store.state = new
            return new

        await middleware(
            {"type": "CLEAR_PREFS", "payload": {}},
            store.state,
            clear_slot,
        )

        assert "prefs" in middleware._ns_application.deleted_keys

    async def test_unmarked_slot_never_queued(self):
        # Under opt-in polarity, slots without ``persistent=True`` stay
        # in memory. This test exercises the default -- no marker, no
        # queue.
        middleware, mgr, backend = await _make_middleware()
        store = middleware._store

        store.state = {"application": {}, "sessions": {}}
        access_slot(store.state, "scratch", "x", default_factory=dict)

        async def bump(action, state):
            new = dict(state)
            app = dict(state["application"])
            app["scratch"] = {"x": {"n": 1}}
            new["application"] = app
            store.state = new
            return new

        await middleware({"type": "BUMP_SCRATCH", "payload": {}}, store.state, bump)

        assert "scratch" not in _queued(middleware._ns_application)

    async def test_persistent_slot_queues_upsert(self):
        # The positive counterpart: a slot declared persistent=True
        # drives the positive-filter scan and produces a dirty row.
        middleware, mgr, backend = await _make_middleware()
        store = middleware._store

        store.state = {"application": {}, "sessions": {}}
        access_slot(store.state, "user_prefs", "42", default_factory=dict, persistent=True)

        async def write(action, state):
            new = dict(state)
            app = dict(state["application"])
            app["user_prefs"] = {"42": {"theme": "dark"}}
            new["application"] = app
            store.state = new
            return new

        await middleware({"type": "UPDATE_PREFS", "payload": {}}, store.state, write)

        assert "user_prefs" in _queued(middleware._ns_application)


# // ========================================( Routing: unchanged slots )======================================== // #


def _copying_reducer(action_type, change):
    """Register ``change`` behind the real ``@cascade_reducer``, which copies the slots it reads."""
    if action_type not in get_store()._custom_reducers:
        cascade_reducer(action_type)(change)


def _touch_ui(action, state):
    state["application"]["ui"] = action["payload"]["n"]
    return state


def _read_every_slot(action, state):
    """Each slot read is copied, so all of them are committed as new objects."""
    state["application"]["ui"] = len(list(state["application"].values()))
    return state


async def _custom_action():
    """An action of a bot's own that changes no saved slot."""
    _copying_reducer("TOUCH_UI_UNRELATED", _touch_ui)
    await get_store().dispatch("TOUCH_UI_UNRELATED", {"n": 1})


async def _action_changing_nothing():
    """An action whose reducer returns the state as it was, so nothing is committed."""
    _copying_reducer("CHANGES_NOTHING", lambda action, state: state)
    await get_store().dispatch("CHANGES_NOTHING", {})


async def _scoped_write():
    """A ``dispatch_scoped()`` write to a slot that is not saved."""
    payload = {"scope": "user", "identifiers": {"user_id": 5}, "data": {"theme": "dark"}}
    await get_store().dispatch("SCOPED_UPDATE", payload)


# Each changes no saved slot; a write owed from before goes with any of them.
_UNRELATED = [_custom_action, _action_changing_nothing, _scoped_write]


def _read_prefs(action, state):
    state["application"]["seen_theme"] = state["application"]["prefs"].get("theme")
    return state


def _bump_visits(action, state):
    state["application"]["visits"]["count"] += 1
    return state


class TestUnchangedSlotsAreNotWrittenAgain:
    """A ``@cascade_reducer`` copies every slot it reads, and only slots whose
    stored form changed are written. Before, any such action rewrote every
    persistent slot and pushed each ``ttl_days`` expiry back."""

    async def _middleware(self, backend=None, **kwargs):
        backend = backend or InMemoryBackend()
        writes = []
        real = backend.row_upsert_many

        async def counting(table, rows, key_columns):
            writes.append(sorted({row["slot_name"] for row in rows}))
            return await real(table, rows, key_columns)

        backend.row_upsert_many = counting
        middleware = PersistenceMiddleware(backend=backend, **kwargs)
        _pending_test_middleware.append(middleware)
        await setup_middleware(middleware)
        return middleware, backend, writes

    async def _stored(self, backend, slot):
        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        return next((row for row in rows if row["slot_name"] == slot), None)

    async def test_an_action_that_leaves_saved_slots_alone_writes_nothing(self):
        middleware, backend, writes = await self._middleware()
        _slots_module._PERSISTENT_SLOTS.update({"visits", "stats"})
        await _change_slot(middleware, "visits", {"count": 6})
        await _change_slot(middleware, "stats", {"games": 2})
        await middleware._flush_all()
        assert writes == [["stats", "visits"]]
        writes.clear()

        visits = get_store().state["application"]["visits"]
        _copying_reducer("READ_SLOTS_ONLY", _read_every_slot)
        await get_store().dispatch("READ_SLOTS_ONLY", {"n": 1})
        assert get_store().state["application"]["visits"] is not visits
        assert not middleware._ns_application.dirty_rows
        await middleware._flush_all()
        assert writes == []

        _copying_reducer("BUMP_VISITS", _bump_visits)
        await get_store().dispatch("BUMP_VISITS", {})
        await middleware._flush_all()
        assert writes == [["visits"]]
        assert json.loads((await self._stored(backend, "visits"))["payload"]) == {"count": 7}

    @pytest.mark.parametrize("namespace", ["registry", "application"])
    async def test_rows_with_no_flush_coming_go_with_the_next_action(self, namespace):
        """A ``flush_all()`` given a timeout is cancelled while it waits for a
        slow write, after it has cancelled the scheduled flush."""
        middleware, _backend, _writes = await self._middleware()
        ns = getattr(middleware, f"_ns_{namespace}")
        ns.interval = ns.max_age = 60.0
        row = {"persistence_key": "panel"} if namespace == "registry" else {"slot_name": "visits"}
        ns.dirty_rows["left"] = row
        middleware._schedule(ns)
        async with ns.write_lock:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(middleware._flush_all(), 0.01)
        assert ns.dirty_rows and (ns.task is None or ns.task.done())

        await _scoped_write()
        coming = ns.task
        assert coming is not None and not coming.done()
        await _custom_action()
        assert ns.task is coming
        ns.dirty_rows.clear()

    async def test_an_owed_slot_json_refuses_is_reported_once(self, caplog):
        """Not at every action until its value changes, when it is tried again."""
        middleware, backend, _writes = await self._middleware()
        _slots_module._PERSISTENT_SLOTS.add("last")
        await _change_slot(middleware, "last", "kael")
        await middleware._flush_all()
        middleware._manager.register_slot_policy("last", SlotPolicy(persistent=True, ttl_days=7))
        get_store().state["application"]["last"] = object()

        for unrelated in _UNRELATED * 2:
            await unrelated()
        refused = [r for r in caplog.records if "'last' was not saved" in r.getMessage()]
        assert len(refused) == 1
        await _change_slot(middleware, "last", "mira")
        await middleware._flush_all()
        assert (await self._stored(backend, "last"))["expires_at"] is not None

    async def test_an_unrelated_action_does_not_put_a_waiting_save_off(self):
        """Each scheduling restarts the wait, so on a busy bot an action that
        queued nothing would hold a save back until the longest wait allowed."""
        middleware, _backend, _writes = await self._middleware()
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        _slots_module._PERSISTENT_SLOTS.add("visits")
        await _change_slot(middleware, "visits", {"count": 6})
        waiting = ns.task
        for unrelated in _UNRELATED:
            await unrelated()
            assert ns.task is waiting
        await _change_slot(middleware, "visits", {"count": 7})
        assert ns.task is not waiting

    async def test_a_ttl_slot_keeps_its_expiry_through_unrelated_actions(self, monkeypatch):
        clock = [1_800_000_000.0]
        monkeypatch.setattr("cascadeui.state.middleware.persistence.time.time", lambda: clock[0])
        backend = InMemoryBackend()
        middleware, backend, writes = await self._middleware(
            backend,
            application=ApplicationPersistence(
                backend=backend, slots={"cache": SlotPolicy(persistent=True, ttl_days=7)}
            ),
        )
        _slots_module._PERSISTENT_SLOTS.add("cache")
        await _change_slot(middleware, "cache", {"q": "dragons"})
        await middleware._flush_all()
        expires = (await self._stored(backend, "cache"))["expires_at"]
        assert expires == int(clock[0]) + 7 * 86400

        clock[0] += 3 * 86400
        _copying_reducer("READ_SLOTS_TTL", _read_every_slot)
        await get_store().dispatch("READ_SLOTS_TTL", {"n": 1})
        await middleware._flush_all()
        assert (await self._stored(backend, "cache"))["expires_at"] == expires

    async def test_slots_loaded_at_startup_are_not_written_again(self):
        backend = InMemoryBackend()
        await backend.initialize()
        for slot, value in (("visits", {"count": 6}), ("stats", {"games": 2})):
            await backend.row_upsert(
                TABLE_APPLICATION_SLOTS,
                {
                    "slot_name": slot,
                    "slot_key": "",
                    "payload": json.dumps(value),
                    "schema_version": 1,
                    "updated_at": 1,
                    "expires_at": None,
                },
                ["slot_name", "slot_key"],
            )
        _slots_module._PERSISTENT_SLOTS.update({"visits", "stats"})
        middleware, backend, writes = await self._middleware(backend)
        assert get_store().state["application"]["visits"] == {"count": 6}
        # The start split each slot stored whole into its rows, once.
        assert writes == [["visits"], ["stats"]]
        writes.clear()

        _copying_reducer("READ_SLOTS_BOOT", _read_every_slot)
        await get_store().dispatch("READ_SLOTS_BOOT", {"n": 1})
        await middleware._flush_all()
        assert writes == []

    @pytest.mark.parametrize("unrelated", _UNRELATED)
    async def test_rows_a_failed_write_left_go_with_the_next_action(self, unrelated):
        """Retries that ran out leave their rows queued with no flush scheduled,
        so an action that queues nothing of its own takes them along."""
        middleware, backend, writes = await self._middleware()
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        await _change_slot(middleware, "prefs", {"theme": "dark"})
        ns.task.cancel()
        await asyncio.wait([ns.task])

        real = backend.row_upsert_many

        async def failing(table, rows, key_columns):
            raise RuntimeError("database down")

        backend.row_upsert_many = failing
        ns.retry_count = PersistenceMiddleware.MAX_RETRIES - 1
        await middleware._flush(ns)
        assert "prefs" in _queued(ns) and ns.retry_count == 0
        backend.row_upsert_many = real

        ns.interval = ns.max_age = 0.01
        await unrelated()
        await until(lambda: not ns.dirty_rows, timeout=2)
        await _drain(middleware)
        assert json.loads((await self._stored(backend, "prefs"))["payload"]) == {"theme": "dark"}

    async def test_a_deleted_slot_set_back_to_its_old_value_is_written(self):
        middleware, backend, writes = await self._middleware()
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        await _change_slot(middleware, "prefs", {"theme": "dark"})
        await middleware._flush_all()
        await _change_slot(middleware, "prefs", None)
        await middleware._flush_all()
        assert await self._stored(backend, "prefs") is None

        await _change_slot(middleware, "prefs", {"theme": "dark"})
        await middleware._flush_all()
        assert json.loads((await self._stored(backend, "prefs"))["payload"]) == {"theme": "dark"}

    async def test_a_slot_changed_and_changed_back_before_a_save_ends_with_the_last_value(self):
        middleware, backend, writes = await self._middleware()
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        await _change_slot(middleware, "prefs", {"theme": "dark"})
        await middleware._flush_all()

        await _change_slot(middleware, "prefs", {"theme": "light"})
        await _change_slot(middleware, "prefs", {"theme": "dark"})
        await middleware._flush_all()
        assert json.loads((await self._stored(backend, "prefs"))["payload"]) == {"theme": "dark"}

    async def test_the_no_policy_line_is_logged_once_per_slot(self, caplog):
        caplog.set_level(logging.DEBUG, logger="cascadeui.persistence.manager")
        middleware, backend, writes = await self._middleware()
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        for theme in ("dark", "light", "dark"):
            await _change_slot(middleware, "prefs", {"theme": theme})
            await middleware._flush_all()

        lines = [
            r for r in caplog.records if "No slot policy registered for 'prefs'" in r.getMessage()
        ]
        assert len(lines) == 1


class TestASeedWrittenInPlaceIsSaved:
    """``seed_initial_state()`` is handed the store's state itself, so a slot it
    changes in place keeps its identity and no action announces the change; the
    send compares every saved slot's stored form after the hook."""

    async def _middleware(self):
        backend = InMemoryBackend()
        writes = []
        real = backend.row_upsert_many

        async def counting(table, rows, key_columns):
            writes.append(sorted({row["slot_name"] for row in rows}))
            return await real(table, rows, key_columns)

        backend.row_upsert_many = counting
        middleware = PersistenceMiddleware(backend=backend)
        _pending_test_middleware.append(middleware)
        await setup_middleware(middleware)
        return middleware, backend, writes

    async def _stored(self, backend):
        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        return {row["slot_name"]: json.loads(row["payload"]) for row in rows}

    async def test_a_slot_the_hook_creates_in_place_is_saved(self):
        middleware, backend, _ = await self._middleware()

        class Seeded(RenderableLayoutView):
            async def seed_initial_state(self, state):
                access_slot(state, "rooms", "lobby", persistent=True)["code"] = "K7"

        await Seeded(interaction=make_interaction()).send()
        await middleware._flush_all()
        assert (await self._stored(backend))["rooms"] == {"lobby": {"code": "K7"}}

    async def test_an_entry_the_hook_changes_in_place_is_saved(self):
        middleware, backend, _ = await self._middleware()
        _slots_module._PERSISTENT_SLOTS.add("visits")
        await _change_slot(middleware, "visits", {"count": 1})
        await middleware._flush_all()

        class Counting(RenderableLayoutView):
            async def seed_initial_state(self, state):
                state["application"]["visits"]["count"] += 1

        await Counting(interaction=make_interaction()).send()
        await middleware._flush_all()
        assert (await self._stored(backend))["visits"] == {"count": 2}

    async def test_a_slot_the_hook_removes_in_place_is_deleted(self):
        middleware, backend, _ = await self._middleware()
        _slots_module._PERSISTENT_SLOTS.add("visits")
        await _change_slot(middleware, "visits", {"count": 1})
        await middleware._flush_all()

        class Clearing(RenderableLayoutView):
            async def seed_initial_state(self, state):
                state["application"].pop("visits")

        await Clearing(interaction=make_interaction()).send()
        await middleware._flush_all()
        assert "visits" not in await self._stored(backend)

    async def test_a_slot_missing_before_the_hook_keeps_its_row(self):
        """/cascadeui reset empties the store and leaves the rows on disk; the next
        send of a view with the hook read every saved slot missing from memory as
        one the hook removed, and deleted its row."""
        from cascadeui.state.store import StateStore

        middleware, backend, _ = await self._middleware()
        _slots_module._PERSISTENT_SLOTS.add("visits")
        await _change_slot(middleware, "visits", {"count": 1})
        await middleware._flush_all()
        get_store().state = StateStore._build_initial_state()

        class Seeding(RenderableLayoutView):
            async def seed_initial_state(self, state):
                pass

        await Seeding(interaction=make_interaction()).send()
        await middleware._flush_all()
        assert (await self._stored(backend))["visits"] == {"count": 1}

    async def test_a_hook_that_changes_nothing_writes_nothing(self):
        middleware, backend, writes = await self._middleware()
        _slots_module._PERSISTENT_SLOTS.add("visits")
        await _change_slot(middleware, "visits", {"count": 1})
        await middleware._flush_all()
        writes.clear()
        seen = []

        class Reading(RenderableLayoutView):
            async def seed_initial_state(self, state):
                seen.append(state["application"]["visits"]["count"])

        await Reading(interaction=make_interaction()).send()
        await middleware._flush_all()
        assert seen == [1] and writes == []

    async def test_a_view_without_the_hook_skips_the_comparison(self, monkeypatch):
        await self._middleware()
        calls = []
        monkeypatch.setattr(get_store(), "_note_writes_in_place", lambda held: calls.append(1))
        await RenderableLayoutView(interaction=make_interaction()).send()
        assert calls == []


class TestAReloadDropsASlotThisProcessHolds:
    """A row another process deleted is dropped from memory when this process
    loaded or saved the slot."""

    async def test_a_slot_given_its_policy_after_the_start_is_dropped(self):
        """register_slot_policy() forgot the slot's saved form to have its row
        rewritten, and the reload read that as a slot this process never held."""
        backend = InMemoryBackend()
        await backend.initialize()
        row = {"slot_name": "stats", "payload": json.dumps({"v": 1}), "schema_version": 1}
        await backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {**row, "updated_at": 1_800_000_000, "expires_at": None},
            ["slot_name", "slot_key"],
        )
        middleware = PersistenceMiddleware(backend=backend)
        await setup_middleware(middleware)
        manager = middleware._manager
        try:
            manager.register_slot_policy("stats", SlotPolicy(persistent=True))
            await backend.row_delete(TABLE_APPLICATION_SLOTS, {"slot_name": "stats"})

            assert await manager._reload_slots({"stats"}) == ["stats"]
            assert "stats" not in get_store().state["application"]
        finally:
            await manager.close()

    async def _start(self, backend):
        middleware = PersistenceMiddleware(
            backend=backend,
            application=ApplicationPersistence(
                backend=backend, slots={"stats": SlotPolicy(persistent=True, ttl_days=7)}
            ),
        )
        await setup_middleware(middleware)
        return middleware._manager

    async def _write_elsewhere(self, backend):
        """A row another process wrote under no expiry, unlike this one's policy."""
        await backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": "stats",
                "slot_key": "",
                "payload": json.dumps({"v": 1}),
                "schema_version": 1,
                "updated_at": 1_800_000_000,
                "expires_at": None,
            },
            ["slot_name", "slot_key"],
        )

    async def test_a_slot_loaded_under_another_expiry_is_dropped(self):
        """The start recorded such a slot as never loaded, so its deletion
        elsewhere left it in memory."""
        backend = InMemoryBackend()
        await backend.initialize()
        await self._write_elsewhere(backend)
        manager = await self._start(backend)
        try:
            assert "stats" in get_store().state["application"]
            await backend.row_delete(TABLE_APPLICATION_SLOTS, {"slot_name": "stats"})

            assert await manager._reload_slots({"stats"}) == ["stats"]
            assert "stats" not in get_store().state["application"]
        finally:
            await manager.close()

    async def test_a_slot_read_back_under_another_expiry_is_dropped(self):
        """A read-back recorded such a slot as never loaded, as the start did."""
        backend = InMemoryBackend()
        manager = await self._start(backend)
        try:
            await self._write_elsewhere(backend)
            assert await manager._reload_slots({"stats"}) == ["stats"]
            assert "stats" in get_store().state["application"]
            await backend.row_delete(TABLE_APPLICATION_SLOTS, {"slot_name": "stats"})

            assert await manager._reload_slots({"stats"}) == ["stats"]
            assert "stats" not in get_store().state["application"]
        finally:
            await manager.close()


class TestPrunedSlotsLeaveTheRunningBot:
    """Expiry and prunes remove a slot from memory, from the writes waiting,
    and from the record of what is stored, as well as from the database."""

    _clock = 1_800_000_000.0

    async def _middleware(self, monkeypatch, backend=None, ttl=("cache",)):
        clock = [self._clock]
        monkeypatch.setattr("cascadeui.state.middleware.persistence.time.time", lambda: clock[0])
        backend = backend or InMemoryBackend()
        policies = {name: SlotPolicy(persistent=True, ttl_days=7) for name in ttl}
        middleware = PersistenceMiddleware(
            backend=backend,
            application=ApplicationPersistence(backend=backend, slots=policies),
        )
        _pending_test_middleware.append(middleware)
        await setup_middleware(middleware)
        return middleware, backend, clock

    async def _stored(self, backend, slot):
        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        return next((row for row in rows if row["slot_name"] == slot), None)

    async def _seed(self, backend, slot, value, expires_at):
        await backend.initialize()
        await backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": slot,
                "slot_key": "",
                "payload": json.dumps(value),
                "schema_version": 1,
                "updated_at": 1,
                "expires_at": expires_at,
            },
            ["slot_name", "slot_key"],
        )

    @pytest.mark.parametrize("prune", ["sweep", "older_than_days"])
    async def test_an_expired_slot_leaves_memory_and_is_written_again_when_set(
        self, monkeypatch, prune
    ):
        middleware, backend, clock = await self._middleware(monkeypatch)
        manager = middleware._manager
        _slots_module._PERSISTENT_SLOTS.add("cache")
        await _change_slot(middleware, "cache", {"q": "dragons"})
        await middleware._flush_all()
        pruned = []
        get_store().on("APPLICATION_SLOTS_PRUNED", lambda action, state: pruned.append(action))

        clock[0] += 10 * 86400
        if prune == "sweep":
            await manager._sweep_expired_slots()
        else:
            await manager.prune_application(older_than_days=1)
        assert "cache" not in get_store().state["application"]
        assert await self._stored(backend, "cache") is None
        assert pruned[0]["payload"]["slots"] == ["cache"]
        await manager._sweep_expired_slots()
        assert len(pruned) == 1

        # Set again to the value it expired with: the record of what is stored
        # went with it, so the write is not skipped as a repeat.
        await _change_slot(middleware, "cache", {"q": "dragons"})
        await middleware._flush_all()
        assert json.loads((await self._stored(backend, "cache"))["payload"]) == {"q": "dragons"}

    async def test_a_slot_changed_since_keeps_its_new_expiry(self, monkeypatch):
        middleware, backend, clock = await self._middleware(monkeypatch)
        _slots_module._PERSISTENT_SLOTS.add("cache")
        await _change_slot(middleware, "cache", {"q": "dragons"})
        await middleware._flush_all()
        clock[0] += 5 * 86400
        await _change_slot(middleware, "cache", {"q": "wyverns"})
        await middleware._flush_all()

        clock[0] += 3 * 86400
        await middleware._manager._sweep_expired_slots()
        assert get_store().state["application"]["cache"] == {"q": "wyverns"}
        assert await self._stored(backend, "cache") is not None

    async def test_a_slot_loaded_at_startup_leaves_memory_when_it_expires(self, monkeypatch):
        backend = InMemoryBackend()
        await self._seed(backend, "cache", {"q": "dragons"}, int(self._clock) + 86400)
        _slots_module._PERSISTENT_SLOTS.add("cache")
        middleware, backend, clock = await self._middleware(monkeypatch, backend)
        assert get_store().state["application"]["cache"] == {"q": "dragons"}

        clock[0] += 2 * 86400
        await middleware._manager._sweep_expired_slots()
        assert "cache" not in get_store().state["application"]

    async def test_a_slot_whose_ttl_was_removed_stays_once_written_again(self, monkeypatch):
        backend = InMemoryBackend()
        await self._seed(backend, "cache", {"q": "dragons"}, int(self._clock) + 86400)
        _slots_module._PERSISTENT_SLOTS.add("cache")
        middleware, backend, clock = await self._middleware(monkeypatch, backend, ttl=())
        await _change_slot(middleware, "cache", {"q": "wyverns"})
        await middleware._flush_all()
        assert (await self._stored(backend, "cache"))["expires_at"] is None

        clock[0] += 2 * 86400
        await middleware._manager._sweep_expired_slots()
        assert get_store().state["application"]["cache"] == {"q": "wyverns"}

    async def test_a_deleted_slot_is_not_reported_by_a_later_sweep(self, monkeypatch):
        middleware, backend, clock = await self._middleware(monkeypatch)
        _slots_module._PERSISTENT_SLOTS.add("cache")
        await _change_slot(middleware, "cache", {"q": "dragons"})
        await middleware._flush_all()
        await _change_slot(middleware, "cache", None)
        await middleware._flush_all()
        pruned = []
        get_store().on("APPLICATION_SLOTS_PRUNED", lambda action, state: pruned.append(action))

        clock[0] += 10 * 86400
        await middleware._manager._sweep_expired_slots()
        assert pruned == []

    async def test_pruning_a_slot_drops_the_write_waiting_for_it(self, monkeypatch):
        middleware, backend, clock = await self._middleware(monkeypatch, ttl=())
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        await _change_slot(middleware, "prefs", {"theme": "dark"})
        await middleware._flush_all()
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        await _change_slot(middleware, "prefs", {"theme": "light"})
        assert "prefs" in _queued(ns)

        await middleware._manager.prune_application(slot="prefs")
        await middleware._flush_all()
        # No row at all: an entry row left behind joins the slot when it is made again.
        assert await backend.row_select(TABLE_APPLICATION_SLOTS, {"slot_name": "prefs"}) == []
        assert "prefs" not in get_store().state["application"]

        await _change_slot(middleware, "prefs", {"theme": "light"})
        await middleware._flush_all()
        assert json.loads((await self._stored(backend, "prefs"))["payload"]) == {"theme": "light"}

    async def test_pruning_a_slot_waits_for_a_write_already_running(self, monkeypatch):
        middleware, backend, clock = await self._middleware(monkeypatch, ttl=())
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        await _change_slot(middleware, "prefs", {"theme": "dark"})
        ns.task.cancel()

        started, release = asyncio.Event(), asyncio.Event()
        real = backend.row_upsert_many

        async def slow(table, rows, key_columns):
            started.set()
            await release.wait()
            return await real(table, rows, key_columns)

        backend.row_upsert_many = slow
        try:
            flush = asyncio.create_task(middleware._flush_all())
            await asyncio.wait_for(started.wait(), 5)
            prune = asyncio.create_task(middleware._manager.prune_application(slot="prefs"))
            await asyncio.sleep(0.05)
        finally:
            release.set()
        await asyncio.wait_for(asyncio.gather(flush, prune), 5)
        assert await self._stored(backend, "prefs") is None

    async def test_rehydrate_run_again_keeps_a_change_still_waiting(self, monkeypatch):
        middleware, backend, clock = await self._middleware(monkeypatch, ttl=())
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        await _change_slot(middleware, "prefs", {"theme": "dark"})
        await middleware._flush_all()
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        await _change_slot(middleware, "prefs", {"theme": "light"})

        await middleware._manager.rehydrate()
        assert get_store().state["application"]["prefs"] == {"theme": "light"}
        await middleware._flush_all()
        assert json.loads((await self._stored(backend, "prefs"))["payload"]) == {"theme": "light"}

        # The record names the waiting value, not the reloaded row, so setting
        # the slot back to the older value is written.
        await _change_slot(middleware, "prefs", {"theme": "dark"})
        await middleware._flush_all()
        assert json.loads((await self._stored(backend, "prefs"))["payload"]) == {"theme": "dark"}

    async def test_rehydrate_run_again_keeps_a_delete_still_waiting(self, monkeypatch):
        middleware, backend, clock = await self._middleware(monkeypatch, ttl=())
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        await _change_slot(middleware, "prefs", {"theme": "dark"})
        await middleware._flush_all()
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        await _change_slot(middleware, "prefs", None)

        await middleware._manager.rehydrate()
        assert get_store().state["application"].get("prefs") is None

    async def test_rehydrate_run_again_keeps_the_expiry_of_a_change_still_waiting(
        self, monkeypatch
    ):
        middleware, backend, clock = await self._middleware(monkeypatch)
        _slots_module._PERSISTENT_SLOTS.add("cache")
        await _change_slot(middleware, "cache", {"q": "dragons"})
        await middleware._flush_all()
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        clock[0] += 5 * 86400
        await _change_slot(middleware, "cache", {"q": "wyverns"})

        await middleware._manager.rehydrate()
        await middleware._flush_all()
        clock[0] += 3 * 86400
        await middleware._manager._sweep_expired_slots()
        assert get_store().state["application"]["cache"] == {"q": "wyverns"}

    async def test_rehydrate_run_again_waits_for_a_write_in_flight(self, monkeypatch):
        middleware, backend, clock = await self._middleware(monkeypatch, ttl=())
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        await _change_slot(middleware, "prefs", {"theme": "dark"})
        await middleware._flush_all()
        await _change_slot(middleware, "prefs", {"theme": "light"})
        ns.task.cancel()

        started, release = asyncio.Event(), asyncio.Event()
        real = backend.row_upsert_many

        async def slow(table, rows, key_columns):
            started.set()
            await release.wait()
            return await real(table, rows, key_columns)

        backend.row_upsert_many = slow
        flush = asyncio.create_task(middleware._run_flush(ns, 0))
        try:
            await asyncio.wait_for(started.wait(), 5)
            reload = asyncio.create_task(middleware._manager.rehydrate())
            await asyncio.sleep(0.05)
        finally:
            release.set()
        await asyncio.wait_for(asyncio.gather(flush, reload), 5)
        assert get_store().state["application"]["prefs"] == {"theme": "light"}
        assert json.loads((await self._stored(backend, "prefs"))["payload"]) == {"theme": "light"}

    async def test_a_slot_set_again_during_a_prune_ends_the_same_in_memory_and_on_disk(
        self, monkeypatch
    ):
        middleware, backend, clock = await self._middleware(monkeypatch, ttl=())
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        _slots_module._PERSISTENT_SLOTS.update({"prefs", "other"})
        await _change_slot(middleware, "prefs", {"theme": "dark"})
        await middleware._flush_all()
        await _change_slot(middleware, "other", {"n": 1})
        ns.task.cancel()

        started, release = asyncio.Event(), asyncio.Event()
        real = backend.row_upsert_many
        calls = []

        async def slow_first(table, rows, key_columns):
            calls.append(rows)
            if len(calls) == 1:
                started.set()
                await release.wait()
            return await real(table, rows, key_columns)

        backend.row_upsert_many = slow_first
        tasks = [asyncio.create_task(middleware._run_flush(ns, 0))]
        try:
            await asyncio.wait_for(started.wait(), 5)
            # A flush queued on the lock, then the prune behind it, then the
            # slot set again before either runs.
            await _change_slot(middleware, "other", {"n": 2})
            ns.task.cancel()
            tasks.append(asyncio.create_task(middleware._run_flush(ns, 0)))
            await asyncio.sleep(0)
            tasks.append(asyncio.create_task(middleware._manager.prune_application(slot="prefs")))
            await asyncio.sleep(0.05)
            await _change_slot(middleware, "prefs", {"theme": "light"})
            ns.task.cancel()
        finally:
            release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 5)
        await middleware._flush_all()
        row = await self._stored(backend, "prefs")
        on_disk = json.loads(row["payload"]) if row else None
        assert on_disk == get_store().state["application"].get("prefs")

    async def test_a_write_queued_behind_a_prune_cannot_land_before_the_slot_leaves_memory(
        self, monkeypatch
    ):
        """The prune drops the slot while it still holds the write lock: with a
        reducer holding the state turn, the drop waits, and a flush queued
        behind the prune would otherwise write the slot back in between."""
        middleware, backend, clock = await self._middleware(monkeypatch, ttl=())
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        await _change_slot(middleware, "prefs", {"theme": "dark"})
        await middleware._flush_all()
        await _change_slot(middleware, "prefs", {"theme": "light"})
        ns.task.cancel()

        entered, gate = asyncio.Event(), asyncio.Event()

        async def hold_the_turn(action, state):
            # Read, so the slot is put back by a prune that does not wait.
            assert state["application"]["prefs"] == {"theme": "light"}
            entered.set()
            await gate.wait()
            return state

        if "HOLD_TURN_PRUNE" not in get_store()._custom_reducers:
            cascade_reducer("HOLD_TURN_PRUNE")(hold_the_turn)
        tasks = [asyncio.create_task(get_store().dispatch("HOLD_TURN_PRUNE", {}))]
        try:
            await asyncio.wait_for(entered.wait(), 5)
            tasks.append(asyncio.create_task(middleware._manager.prune_application(slot="prefs")))
            await asyncio.sleep(0.05)
            tasks.append(asyncio.create_task(middleware._run_flush(ns, 0)))
            await asyncio.sleep(0.05)
        finally:
            gate.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 5)
        await middleware._flush_all()
        row = await self._stored(backend, "prefs")
        on_disk = json.loads(row["payload"]) if row else None
        assert on_disk == get_store().state["application"].get("prefs")
        # A flush let in between writes the entry row with its base row gone, which
        # reads as no slot; the table itself must hold none of the slot's rows.
        assert await backend.row_select(TABLE_APPLICATION_SLOTS, {"slot_name": "prefs"}) == []

    async def test_a_prune_during_a_failing_write_stays_pruned(self, monkeypatch):
        middleware, backend, clock = await self._middleware(monkeypatch, ttl=())
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        middleware._BACKOFF_BASE = 0.01
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        await _change_slot(middleware, "prefs", {"theme": "dark"})
        await middleware._flush_all()
        await _change_slot(middleware, "prefs", {"theme": "light"})
        ns.task.cancel()

        started, release = asyncio.Event(), asyncio.Event()
        real = backend.row_upsert_many
        calls = []

        async def failing_once(table, rows, key_columns):
            calls.append(rows)
            if len(calls) == 1:
                started.set()
                await release.wait()
                raise RuntimeError("database blip")
            return await real(table, rows, key_columns)

        backend.row_upsert_many = failing_once
        tasks = [asyncio.create_task(middleware._run_flush(ns, 0))]
        try:
            await asyncio.wait_for(started.wait(), 5)
            tasks.append(asyncio.create_task(middleware._manager.prune_application(slot="prefs")))
            await asyncio.sleep(0.05)
        finally:
            release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 5)
        await _drain(middleware)
        assert await self._stored(backend, "prefs") is None
        assert get_store().state["application"].get("prefs") is None

    async def test_a_prune_whose_delete_raises_leaves_the_slot_and_its_waiting_write(
        self, monkeypatch
    ):
        middleware, backend, clock = await self._middleware(monkeypatch, ttl=())
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        await _change_slot(middleware, "prefs", {"theme": "dark"})
        await middleware._flush_all()
        await _change_slot(middleware, "prefs", {"theme": "light"})

        async def failing_delete(table, where):
            raise RuntimeError("database down")

        backend.row_delete = failing_delete
        try:
            with pytest.raises(RuntimeError, match="database down"):
                await middleware._manager.prune_application(slot="prefs")
        finally:
            del backend.row_delete
        assert get_store().state["application"]["prefs"] == {"theme": "light"}
        assert "prefs" in _queued(ns)

    async def test_a_prune_of_a_slot_not_in_memory_names_no_slot(self, monkeypatch):
        middleware, backend, clock = await self._middleware(monkeypatch, ttl=())
        await self._seed(backend, "archived", {"q": "dragons"}, None)
        pruned = []
        get_store().on("APPLICATION_SLOTS_PRUNED", lambda action, state: pruned.append(action))
        assert await middleware._manager.prune_application(slot="archived") == 1
        assert pruned[0]["payload"]["deleted"] == 1
        assert pruned[0]["payload"]["slots"] == []

    async def test_a_prune_of_a_slot_only_in_memory_is_dispatched(self, monkeypatch):
        middleware, backend, clock = await self._middleware(monkeypatch, ttl=())
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        await _change_slot(middleware, "prefs", {"theme": "dark"})
        pruned = []
        get_store().on("APPLICATION_SLOTS_PRUNED", lambda action, state: pruned.append(action))
        assert await middleware._manager.prune_application(slot="prefs") == 0
        assert pruned[0]["payload"]["slots"] == ["prefs"]

    @pytest.mark.parametrize("prune", [{"slot": "never_existed"}, {"older_than_days": 1}])
    async def test_a_prune_that_removed_nothing_dispatches_nothing(self, monkeypatch, prune):
        middleware, backend, clock = await self._middleware(monkeypatch)
        _slots_module._PERSISTENT_SLOTS.add("cache")
        await _change_slot(middleware, "cache", {"q": "dragons"})
        await middleware._flush_all()
        pruned = []
        get_store().on("APPLICATION_SLOTS_PRUNED", lambda action, state: pruned.append(action))
        assert await middleware._manager.prune_application(**prune) == 0
        assert pruned == []
        assert get_store().state["application"]["cache"] == {"q": "dragons"}

    @pytest.mark.parametrize("unrelated", _UNRELATED)
    @pytest.mark.parametrize("old_ttl, new_ttl", [(7, 30), (7, None), (None, 7)])
    async def test_a_row_written_under_another_ttl_takes_the_current_policy(
        self, monkeypatch, old_ttl, new_ttl, unrelated
    ):
        clock = [self._clock]
        monkeypatch.setattr("cascadeui.state.middleware.persistence.time.time", lambda: clock[0])
        backend = InMemoryBackend()
        await backend.initialize()
        await backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": "cache",
                "slot_key": "",
                "payload": json.dumps({"q": "dragons"}),
                "schema_version": 1,
                "updated_at": int(clock[0]),
                "expires_at": int(clock[0]) + old_ttl * 86400 if old_ttl else None,
            },
            ["slot_name", "slot_key"],
        )
        middleware = PersistenceMiddleware(
            backend=backend,
            application=ApplicationPersistence(
                backend=backend,
                slots={"cache": SlotPolicy(persistent=True, ttl_days=new_ttl)},
            ),
        )
        _pending_test_middleware.append(middleware)
        await setup_middleware(middleware)
        _slots_module._PERSISTENT_SLOTS.add("cache")

        clock[0] += 86400
        await unrelated()
        await middleware._flush_all()
        expected = int(clock[0]) + new_ttl * 86400 if new_ttl else None
        assert (await self._stored(backend, "cache"))["expires_at"] == expected

    @pytest.mark.parametrize("unrelated", _UNRELATED)
    async def test_a_policy_registered_at_runtime_reaches_the_row_at_the_next_action(
        self, monkeypatch, unrelated
    ):
        middleware, backend, clock = await self._middleware(monkeypatch, ttl=())
        _slots_module._PERSISTENT_SLOTS.add("cache")
        await _change_slot(middleware, "cache", {"q": "dragons"})
        await middleware._flush_all()
        assert (await self._stored(backend, "cache"))["expires_at"] is None

        middleware._manager.register_slot_policy("cache", SlotPolicy(persistent=True, ttl_days=7))
        await unrelated()
        await middleware._flush_all()
        assert (await self._stored(backend, "cache"))["expires_at"] == int(clock[0]) + 7 * 86400

    async def test_rehydrate_run_again_drops_a_slot_that_expired(self, monkeypatch):
        middleware, backend, clock = await self._middleware(monkeypatch)
        _slots_module._PERSISTENT_SLOTS.add("cache")
        await _change_slot(middleware, "cache", {"q": "dragons"})
        await middleware._flush_all()

        clock[0] += 10 * 86400
        await middleware._manager.rehydrate()
        assert "cache" not in get_store().state["application"]


# // ========================================( Routing: registry )======================================== // #


class TestMiddlewareRoutesRegistry:
    """PERSISTENT_VIEW_REGISTERED/UNREGISTERED drive registry writes."""

    async def test_register_without_live_view_skips(self, caplog):
        middleware, mgr, backend = await _make_middleware()
        store = middleware._store

        async def pseudo_reducer(action, state):
            new = dict(state)
            store.state = new
            return new

        await middleware(
            {
                "type": "PERSISTENT_VIEW_REGISTERED",
                "payload": {
                    "persistence_key": "GhostView:msg:999",
                    "class_name": "GhostView",
                    "message_id": 999,
                    "channel_id": 1,
                    "guild_id": None,
                    "user_id": None,
                },
            },
            store.state,
            pseudo_reducer,
        )
        # No live view, no row queued.
        assert "GhostView:msg:999" not in middleware._ns_registry.dirty_rows

    async def test_register_with_live_view_queues_row(self):
        middleware, mgr, backend = await _make_middleware()
        store = middleware._store

        # Stub a live view holding the persistence_key.
        _register_fake_view(
            store,
            _persistence_key="TicketPanel:msg:42",
            _init_kwargs={"channel_id": 5},
            kwargs_schema_version=1,
            session_id="TicketPanel:global",
        )

        async def passthrough(action, state):
            return state

        # Real reducers mutate state, so the identity short-circuit
        # wouldn't fire in production. Simulate that by returning a
        # fresh dict from next_fn.
        async def pseudo_reducer(action, state):
            new = dict(state)
            store.state = new
            return new

        try:
            await middleware(
                {
                    "type": "PERSISTENT_VIEW_REGISTERED",
                    "payload": {
                        "persistence_key": "TicketPanel:msg:42",
                        "class_name": "TicketPanel",
                        "message_id": 42,
                        "channel_id": 5,
                        "guild_id": 7,
                        "user_id": None,
                    },
                },
                store.state,
                pseudo_reducer,
            )
            # Registry uses immediate flush.
            await _drain(middleware)
        finally:
            store._unregister_view("fake-id")

        rows = await backend.row_select(TABLE_PERSISTENT_VIEWS)
        assert len(rows) == 1
        assert rows[0]["persistence_key"] == "TicketPanel:msg:42"
        assert json.loads(rows[0]["init_kwargs"]) == {"channel_id": 5}

    async def test_capture_strips_non_persistable_kwargs(self):
        # ``persistence_key`` and ``theme`` are captured into
        # ``_init_kwargs`` by ``__init_subclass__`` for push/pop
        # reconstruction symmetry, but neither belongs in the registry
        # row body: ``persistence_key`` rides its own column, and
        # ``theme`` is a live ``Theme`` object that has no JSON shape.
        # The middleware drops both at write time so the row never
        # carries a stale or unparseable copy.
        middleware, mgr, backend = await _make_middleware()
        store = middleware._store

        fake_theme = SimpleNamespace(name="dark", accent_colour=0x123456)
        _register_fake_view(
            store,
            _persistence_key="TicketPanel:msg:99",
            _init_kwargs={
                "channel_id": 5,
                "persistence_key": "TicketPanel:msg:99",
                "theme": fake_theme,
            },
            kwargs_schema_version=1,
            session_id="TicketPanel:global",
        )

        async def pseudo_reducer(action, state):
            new = dict(state)
            store.state = new
            return new

        try:
            await middleware(
                {
                    "type": "PERSISTENT_VIEW_REGISTERED",
                    "payload": {
                        "persistence_key": "TicketPanel:msg:99",
                        "class_name": "TicketPanel",
                        "message_id": 99,
                        "channel_id": 5,
                        "guild_id": None,
                        "user_id": None,
                    },
                },
                store.state,
                pseudo_reducer,
            )
            await _drain(middleware)
        finally:
            store._unregister_view("fake-id")

        rows = await backend.row_select(TABLE_PERSISTENT_VIEWS)
        assert len(rows) == 1
        # Only the legitimate kwarg survives. The row column carries
        # persistence_key and theme rebuilds from the class default.
        assert json.loads(rows[0]["init_kwargs"]) == {"channel_id": 5}

    async def test_capture_skips_non_json_kwargs(self, caplog):
        # Without the ``default=str`` fallback, a non-JSON kwarg now
        # surfaces as a ``TypeError`` inside the capture path. The
        # middleware logs the failure and declines the row rather than
        # writing a stringified placeholder that the reattach path
        # cannot consume.
        middleware, mgr, backend = await _make_middleware()
        store = middleware._store

        class _Unserializable:
            pass

        _register_fake_view(
            store,
            _persistence_key="TicketPanel:msg:50",
            _init_kwargs={"weird": _Unserializable()},
            kwargs_schema_version=1,
            session_id="TicketPanel:global",
        )

        async def pseudo_reducer(action, state):
            new = dict(state)
            store.state = new
            return new

        try:
            await middleware(
                {
                    "type": "PERSISTENT_VIEW_REGISTERED",
                    "payload": {
                        "persistence_key": "TicketPanel:msg:50",
                        "class_name": "TicketPanel",
                        "message_id": 50,
                        "channel_id": 5,
                        "guild_id": None,
                        "user_id": None,
                    },
                },
                store.state,
                pseudo_reducer,
            )
            await _drain(middleware)
        finally:
            store._unregister_view("fake-id")

        rows = await backend.row_select(TABLE_PERSISTENT_VIEWS)
        assert rows == []
        # An absent row is also what an unfound view produces, so the
        # declined-row error is what proves the capture ran and refused.
        assert "weird=_Unserializable" in caplog.text

    async def test_capture_declines_kwargs_nested_too_deep_to_save(self, caplog):
        # json.dumps raises RecursionError, which the decline did not catch,
        # so the registration's dispatch raised instead of declining the row.
        middleware, mgr, backend = await _make_middleware()
        store = middleware._store
        deep = []
        for _ in range(100000):
            deep = [deep]
        _register_fake_view(
            store,
            _persistence_key="TicketPanel:msg:51",
            _init_kwargs={"tree": deep},
            kwargs_schema_version=1,
            session_id="TicketPanel:global",
        )

        async def pseudo_reducer(action, state):
            new = dict(state)
            store.state = new
            return new

        try:
            await middleware(
                {
                    "type": "PERSISTENT_VIEW_REGISTERED",
                    "payload": {
                        "persistence_key": "TicketPanel:msg:51",
                        "class_name": "TicketPanel",
                        "message_id": 51,
                        "channel_id": 5,
                        "guild_id": None,
                        "user_id": None,
                    },
                },
                store.state,
                pseudo_reducer,
            )
            await _drain(middleware)
        finally:
            store._unregister_view("fake-id")

        assert await backend.row_select(TABLE_PERSISTENT_VIEWS) == []
        assert "tree=list" in _library_log(caplog)

    async def test_capture_walks_kwargs_nested_past_the_recursion_limit(self, caplog):
        # From Python 3.12 json.dumps writes a value this deep, and the key
        # check after it recursed and raised, so the row was never written.
        middleware, mgr, backend = await _make_middleware()
        store = middleware._store
        deep = {}
        for _ in range(sys.getrecursionlimit() + 100):
            deep = {"x": deep}
        _register_fake_view(
            store,
            _persistence_key="TicketPanel:msg:52",
            _init_kwargs={"tree": deep},
            kwargs_schema_version=1,
            session_id="TicketPanel:global",
        )

        async def pseudo_reducer(action, state):
            new = dict(state)
            store.state = new
            return new

        try:
            await middleware(
                {
                    "type": "PERSISTENT_VIEW_REGISTERED",
                    "payload": {
                        "persistence_key": "TicketPanel:msg:52",
                        "class_name": "TicketPanel",
                        "message_id": 52,
                        "channel_id": 5,
                        "guild_id": None,
                        "user_id": None,
                    },
                },
                store.state,
                pseudo_reducer,
            )
            await _drain(middleware)
        finally:
            store._unregister_view("fake-id")

        # Written where json.dumps encodes this depth, declined by name where not.
        rows = await backend.row_select(TABLE_PERSISTENT_VIEWS)
        assert len(rows) == 1 or "tree=dict" in _library_log(caplog)

    async def test_capture_names_a_non_string_kwarg_key_and_still_saves(self, caplog):
        """An int key in a kwarg restores as a string, so the row names it.

        The row is still written: declining it would leave the panel dead on
        the next restart instead of restored with one mismatched key.
        """
        middleware, mgr, backend = await _make_middleware()
        store = middleware._store
        _register_fake_view(
            store,
            _persistence_key="TicketPanel:msg:51",
            _init_kwargs={"labels": {"a": "x"}, "scores": {42: 3}},
            kwargs_schema_version=1,
            session_id="TicketPanel:global",
        )

        async def pseudo_reducer(action, state):
            new = dict(state)
            store.state = new
            return new

        try:
            await middleware(
                {
                    "type": "PERSISTENT_VIEW_REGISTERED",
                    "payload": {
                        "persistence_key": "TicketPanel:msg:51",
                        "class_name": "TicketPanel",
                        "message_id": 51,
                        "channel_id": 5,
                        "guild_id": None,
                        "user_id": None,
                    },
                },
                store.state,
                pseudo_reducer,
            )
            await _drain(middleware)
        finally:
            store._unregister_view("fake-id")

        rows = await backend.row_select(TABLE_PERSISTENT_VIEWS)
        assert len(rows) == 1
        assert json.loads(rows[0]["init_kwargs"]) == {"labels": {"a": "x"}, "scores": {"42": 3}}
        errors = [r.getMessage() for r in caplog.records if _library_error(r)]
        assert len(errors) == 1
        assert "'TicketPanel:msg:51'" in errors[0]
        assert "kwargs['scores']" in errors[0]
        assert "'42'" in errors[0]

    async def test_unregister_queues_delete(self):
        middleware, mgr, backend = await _make_middleware()
        store = middleware._store

        async def pseudo_reducer(action, state):
            new = dict(state)
            store.state = new
            return new

        await middleware(
            {
                "type": "PERSISTENT_VIEW_UNREGISTERED",
                "payload": {"persistence_key": "TicketPanel:msg:42"},
            },
            store.state,
            pseudo_reducer,
        )
        await _drain(middleware)

        # Backend remains empty (nothing to delete), but the routing
        # ran without error and the delete-keys buffer was cleared
        # by the immediate flush.
        rows = await backend.row_select(TABLE_PERSISTENT_VIEWS)
        assert rows == []


# // ========================================( Debounce and max-age )======================================== // #


class TestMiddlewareDebounce:
    """Per-namespace debounce windows and max-age ceilings."""

    async def test_registry_immediate_flush(self):
        middleware, mgr, backend = await _make_middleware()
        assert middleware._ns_registry.interval == 0.0
        assert middleware._ns_application.interval == 2.0

    async def test_application_debounce_coalesces(self):
        middleware, mgr, backend = await _make_middleware()
        middleware._ns_application.interval = 0.05
        middleware._ns_application.max_age = 1.0
        store = middleware._store
        store.state = {"application": {}, "sessions": {}}
        _slots_module._PERSISTENT_SLOTS.add("counter")

        async def write(value):
            async def fn(action, state):
                new = dict(state)
                app = dict(state.get("application") or {})
                app["counter"] = {"n": value}
                new["application"] = app
                store.state = new
                return new

            return fn

        # Three rapid writes collapse into one upsert because the
        # debounce window keeps resetting.
        for n in (1, 2, 3):
            await middleware(
                {"type": "SET_COUNTER", "payload": {}},
                store.state,
                await write(n),
            )

        await asyncio.sleep(0.1)
        await _drain(middleware)

        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        assert len(rows) == 1
        assert json.loads(rows[0]["payload"]) == {"n": 3}

    async def test_max_age_ceiling_fires_under_steady_traffic(self):
        # Traffic every 10ms keeps resetting a 10s idle window, so the idle
        # flush cannot fire while it lasts; only the ceiling can write before
        # the traffic stops.
        middleware, mgr, backend = await _make_middleware()
        middleware._ns_application.interval = 10.0
        middleware._ns_application.max_age = 0.05
        store = middleware._store
        store.state = {"application": {}, "sessions": {}}
        _slots_module._PERSISTENT_SLOTS.add("ticker")

        def write(n):
            async def fn(action, state):
                new = dict(state)
                app = dict(state.get("application") or {})
                app["ticker"] = {"n": n}
                new["application"] = app
                store.state = new
                return new

            return fn

        # Traffic is measured on the clock the ceiling reads, not counted in
        # ticks: that clock advances in ~16ms steps on Windows before 3.13,
        # so a fixed number of 10ms sleeps can end before any time has passed.
        loop = asyncio.get_running_loop()
        start = loop.time()
        written_during_traffic = False
        n = 0
        while loop.time() - start < 2.0:
            await middleware({"type": "TICK", "payload": {}}, store.state, write(n))
            n += 1
            await asyncio.sleep(0.01)
            if whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS)):
                written_during_traffic = True
                break
        await middleware._flush_for_close()

        assert written_during_traffic

    async def test_a_change_during_a_write_does_not_cancel_it(self):
        # Each change cancelled the flush it replaced, one inside its backend
        # write included, so under steady traffic slower than the backend no
        # write ever finished.
        started = asyncio.Event()
        release = asyncio.Event()
        outcomes = []

        class _Held(InMemoryBackend):
            async def row_upsert_many(self, *args, **kwargs):
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    outcomes.append("cancelled")
                    raise
                outcomes.append("written")
                return await super().row_upsert_many(*args, **kwargs)

        backend = _Held()
        middleware = PersistenceMiddleware(backend=backend)
        await setup_middleware(middleware)
        ns = middleware._ns_application
        ns.interval = 0.01
        ns.max_age = 60.0
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        try:
            await _change_slot(middleware, "prefs", {"theme": "dark"})
            await asyncio.wait_for(started.wait(), 2)
            await _change_slot(middleware, "prefs", {"theme": "light"})
            await asyncio.sleep(0.05)
        finally:
            release.set()
        await asyncio.wait_for(_drain(middleware), 5)

        assert outcomes[0] == "written"
        assert "cancelled" not in outcomes
        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        assert [json.loads(row["payload"]) for row in rows] == [{"theme": "light"}]

    @staticmethod
    def _held_backend(outcomes, started, release, *, fail_first=False, hang_first=False):
        class _Held(InMemoryBackend):
            async def row_upsert_many(self, *args, **kwargs):
                first = not outcomes
                started.set()
                try:
                    if hang_first and first:
                        await asyncio.Event().wait()
                    await release.wait()
                except asyncio.CancelledError:
                    outcomes.append("cancelled")
                    raise
                if fail_first and first:
                    outcomes.append("failed")
                    raise RuntimeError("simulated backend failure")
                outcomes.append("written")
                return await super().row_upsert_many(*args, **kwargs)

        return _Held()

    @staticmethod
    def _live(middleware):
        return sum(not t.done() for t in middleware._tasks)

    @pytest.mark.parametrize("eager", [False, pytest.param(True, marks=needs_eager_tasks)])
    async def test_changes_during_a_slow_write_queue_one_flush(self, eager):
        # Every change past the max-age ceiling spawned a flush that queued on
        # the write lock, one per change for as long as the write lasted. Under
        # an eager task factory a flush with no wait started its write inside
        # create_task, before it was recorded as the pending flush, and the next
        # change cancelled that write as if it were still waiting.
        outcomes, started, release = [], asyncio.Event(), asyncio.Event()
        backend = self._held_backend(outcomes, started, release)
        middleware = PersistenceMiddleware(backend=backend)
        await setup_middleware(middleware)
        ns = middleware._ns_application
        ns.interval = 0.01
        ns.max_age = 0.01
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        with eager_tasks() if eager else lazy_tasks():
            try:
                await _change_slot(middleware, "prefs", {"n": 0})
                await asyncio.wait_for(started.wait(), 2)
                # Measured on the ceiling's clock, which advances in ~16ms steps
                # on Windows before 3.13: a tick count could end before the ceiling.
                loop = asyncio.get_running_loop()
                start = loop.time()
                n = 0
                while loop.time() - start < 0.2:
                    n += 1
                    await _change_slot(middleware, "prefs", {"n": n})
                    await asyncio.sleep(0.005)
                assert self._live(middleware) <= 2
            finally:
                release.set()
            await asyncio.wait_for(_drain(middleware), 5)

        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        assert [json.loads(row["payload"]) for row in rows] == [{"n": n}]

    @needs_eager_tasks
    async def test_a_change_past_the_ceiling_leaves_a_write_in_progress_alone(self):
        # Past the max-age ceiling a flush has no wait. Under an eager task
        # factory its body ran inside create_task, up to the held write, and was
        # then recorded as the pending flush, so the next change cancelled the
        # write. The rows went back to the buffer and a later flush wrote them,
        # so only the backend saw the cancel; a timed burst of changes noticed
        # the lost write on some runs and not others.
        outcomes, started, release = [], asyncio.Event(), asyncio.Event()
        backend = self._held_backend(outcomes, started, release)
        middleware = PersistenceMiddleware(backend=backend)
        await setup_middleware(middleware)
        ns = middleware._ns_application
        ns.interval = 60.0
        ns.max_age = 0.0
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        with eager_tasks():
            try:
                await _change_slot(middleware, "prefs", {"n": 1})
                await asyncio.wait_for(started.wait(), 2)
                await _change_slot(middleware, "prefs", {"n": 2})
                await asyncio.sleep(0)
            finally:
                release.set()
            await asyncio.wait_for(_drain(middleware), 5)

        assert outcomes == ["written", "written"]
        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        assert [json.loads(row["payload"]) for row in rows] == [{"n": 2}]

    async def test_a_write_that_never_returns_is_retried(self, monkeypatch):
        # Nothing cancelled a write in progress, so one that never returned
        # held every later write behind it for the life of the process.
        monkeypatch.setattr(PersistenceMiddleware, "_WRITE_TIMEOUT", 0.05)
        monkeypatch.setattr(PersistenceMiddleware, "_BACKOFF_BASE", 0.01)
        outcomes, started, release = [], asyncio.Event(), asyncio.Event()
        release.set()
        backend = self._held_backend(outcomes, started, release, hang_first=True)
        middleware = PersistenceMiddleware(backend=backend)
        await setup_middleware(middleware)
        middleware._ns_application.interval = 0.01
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        await _change_slot(middleware, "prefs", {"theme": "dark"})

        await _until(lambda: "written" in outcomes)

        assert outcomes[0] == "cancelled"
        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        assert [json.loads(row["payload"]) for row in rows] == [{"theme": "dark"}]
        await middleware._flush_for_close()

    async def test_a_final_write_that_never_returns_does_not_hold_the_close(self, monkeypatch):
        # The close's final flush waited on the write with no bound, ahead of
        # the backend close bound that exists for exactly this.
        monkeypatch.setattr(PersistenceMiddleware, "_WRITE_TIMEOUT", 0.05)
        outcomes, started = [], asyncio.Event()
        never = asyncio.Event()
        backend = self._held_backend(outcomes, started, never)
        middleware = PersistenceMiddleware(backend=backend)
        await setup_middleware(middleware)
        middleware._ns_application.interval = 60.0
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        await _change_slot(middleware, "prefs", {"theme": "dark"})

        close = asyncio.ensure_future(middleware._flush_for_close())
        done, _ = await asyncio.wait({close}, timeout=2)
        if not done:
            never.set()
            await close
        assert close in done
        assert outcomes == ["cancelled"]
        assert "prefs" in _queued(middleware._ns_application)

    async def test_a_retry_replaces_a_flush_scheduled_during_the_write(self, monkeypatch):
        # A change during the write scheduled a flush, and the failure's retry
        # overwrote the reference to it, so that flush ran on its own schedule
        # and later changes could not reach it.
        monkeypatch.setattr(PersistenceMiddleware, "_BACKOFF_BASE", 60.0)
        outcomes, started, release = [], asyncio.Event(), asyncio.Event()
        backend = self._held_backend(outcomes, started, release, fail_first=True)
        middleware = PersistenceMiddleware(backend=backend)
        await setup_middleware(middleware)
        ns = middleware._ns_application
        ns.interval = 30.0
        ns.max_age = 60.0
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        try:
            await _change_slot(middleware, "prefs", {"n": 0})
            # Start the write now rather than after the 30s idle window.
            first = ns.task
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            middleware._spawn(middleware._run_flush(ns, wait=0.0))
            await asyncio.wait_for(started.wait(), 2)
            await _change_slot(middleware, "prefs", {"n": 1})
            during = ns.task
        finally:
            release.set()
        # A flush cancelled in its sleep returns rather than raising, so done
        # before its 30s window is the sign it was replaced.
        await _until(lambda: outcomes == ["failed"] and during.done())

        assert outcomes == ["failed"]
        assert ns.task is not during and not ns.task.done()
        await middleware._flush_for_close()


# // ========================================( Retry backoff )======================================== // #


class TestMiddlewareRetryBackoff:
    """Flush failures increment retry_count and reschedule with backoff."""

    async def test_failure_reenqueues_and_increments_retry(self):
        middleware, mgr, backend = await _make_middleware()
        middleware._ns_application.interval = 0.01

        calls = {"count": 0}
        original = backend.row_upsert_many

        async def failing(table, rows, key_columns):
            calls["count"] += 1
            raise RuntimeError("simulated backend failure")

        # _flush prefers row_upsert_many, so that is the seam to fail on.
        backend.row_upsert_many = failing  # type: ignore[method-assign]
        store = middleware._store
        store.state = {"application": {}, "sessions": {}}
        _slots_module._PERSISTENT_SLOTS.add("pref")

        async def write(action, state):
            new = dict(state)
            new["application"] = {**state["application"], "pref": {"k": 1}}
            store.state = new
            return new

        await middleware({"type": "WRITE", "payload": {}}, store.state, write)

        # Let the first flush fail and bump retry_count.
        await asyncio.sleep(0.05)
        assert middleware._ns_application.retry_count >= 1
        assert "pref" in _queued(middleware._ns_application)

        # Restore backend and close middleware so any scheduled backoff
        # retry drains cleanly (close cancels pending tasks under the
        # write lock, then flushes the now-empty namespaces).
        backend.row_upsert_many = original  # type: ignore[method-assign]
        middleware._ns_application.dirty_rows.clear()
        middleware._ns_application.deleted_keys.clear()
        await middleware._flush_for_close()

    async def test_max_retries_resets_counter(self):
        middleware, mgr, backend = await _make_middleware()
        ns = middleware._ns_application

        async def failing(table, rows, key_columns):
            raise RuntimeError("boom")

        backend.row_upsert_many = failing  # type: ignore[method-assign]
        ns.dirty_rows[("pref", "")] = {
            "slot_name": "pref",
            "slot_key": "",
            "payload": "{}",
            "schema_version": 1,
            "updated_at": 1,
            "expires_at": None,
        }
        ns.retry_count = PersistenceMiddleware.MAX_RETRIES - 1

        await middleware._flush(ns)
        # Reaching MAX_RETRIES resets the counter and stops rescheduling.
        assert ns.retry_count == 0
        await middleware._flush_for_close()

    async def test_changes_during_a_backoff_wait_for_the_retry(self):
        """A change replaces the pending retry with its own flush, which used to
        run after the debounce window, so steady traffic retried a failing
        backend every window instead of backing off."""
        middleware, mgr, backend = await _make_middleware()
        await setup_middleware(middleware)
        middleware._BACKOFF_BASE = 30.0
        ns = middleware._ns_application
        ns.interval = ns.max_age = 0.01
        _slots_module._PERSISTENT_SLOTS.add("pref")
        attempts = []

        async def failing(table, rows, key_columns):
            attempts.append(rows)
            raise RuntimeError("database down")

        real = backend.row_upsert_many
        backend.row_upsert_many = failing
        try:
            await _change_slot(middleware, "pref", {"n": 0})
            await until(lambda: attempts, timeout=5)
            loop = asyncio.get_running_loop()
            end = loop.time() + 0.3
            n = 0
            while loop.time() < end:
                n += 1
                await _change_slot(middleware, "pref", {"n": n})
                await asyncio.sleep(0.02)
            assert len(attempts) == 1
            assert "pref" in _queued(ns)
        finally:
            backend.row_upsert_many = real
            ns.dirty_rows.clear()
            await middleware._flush_for_close()

    async def test_a_write_that_lands_clears_the_retry_delay(self):
        """A flush queued behind a failed one can land while the retry still
        sleeps; a change after it is written at once, not after that retry."""
        middleware, mgr, backend = await _make_middleware()
        middleware._BACKOFF_BASE = 30.0
        ns = middleware._ns_registry
        real = backend.row_upsert_many

        async def failing(table, rows, key_columns):
            raise RuntimeError("database blip")

        def row(key):
            return {"persistence_key": key, "view_class": "Panel", "message_id": "1"}

        try:
            backend.row_upsert_many = failing
            ns.dirty_rows["a"] = row("a")
            await middleware._flush(ns)
            backend.row_upsert_many = real
            await middleware._flush(ns)

            ns.dirty_rows["c"] = row("c")
            middleware._schedule(ns)
            await until(lambda: "c" not in ns.dirty_rows, timeout=2)
        finally:
            backend.row_upsert_many = real
            await middleware._flush_for_close()

    async def test_a_registry_change_during_a_backoff_waits_for_the_retry(self):
        middleware, mgr, backend = await _make_middleware()
        middleware._BACKOFF_BASE = 30.0
        ns = middleware._ns_registry
        attempts = []

        async def failing(table, rows, key_columns):
            attempts.append(rows)
            raise RuntimeError("database down")

        def row(key):
            return {"persistence_key": key, "view_class": "Panel", "message_id": "1"}

        real = backend.row_upsert_many
        backend.row_upsert_many = failing
        try:
            ns.dirty_rows["a"] = row("a")
            await middleware._flush(ns)
            assert len(attempts) == 1 and ns.task is not None

            ns.dirty_rows["b"] = row("b")
            middleware._schedule(ns)
            await asyncio.sleep(0.05)
            assert len(attempts) == 1
            assert set(ns.dirty_rows) == {"a", "b"}
        finally:
            backend.row_upsert_many = real
            ns.dirty_rows.clear()
            await middleware._flush_for_close()

    async def test_retry_reenqueue_preserves_write_over_pending_delete(self):
        """A write that lands during a failed delete-flush must not be
        resurrected as a delete on the retry re-enqueue.

        Regression: the re-enqueue re-added every snapshotted delete
        unconditionally, so a re-register racing a failed unregister flush left
        the key in BOTH buffers and the next flush upsert-then-deleted it --
        dropping the newer write (a re-registered persistent view failing to
        reattach after restart).
        """
        middleware, mgr, backend = await _make_middleware()
        ns = middleware._ns_registry
        key = "pref"
        row = {
            "slot_name": key,
            "slot_key": "",
            "payload": "{}",
            "schema_version": 1,
            "updated_at": 1,
            "expires_at": None,
        }

        # Snapshot state: a delete (unregister) is pending, no dirty row yet.
        ns.deleted_keys.add(key)
        # Sit at MAX-1 so this failure hits the cap and returns without leaving
        # a scheduled backoff task past the assertions.
        ns.retry_count = PersistenceMiddleware.MAX_RETRIES - 1

        async def failing_delete(table, where):
            # A concurrent write of the same key arrives during the delete's
            # await: routing sets the dirty row and discards it from deletes.
            ns.dirty_rows[key] = row
            ns.deleted_keys.discard(key)
            raise RuntimeError("backend down mid-delete")

        backend.row_delete = failing_delete  # type: ignore[method-assign]

        await middleware._flush(ns)

        # The newer write survives and is NOT also queued for deletion.
        assert key in ns.dirty_rows
        assert key not in ns.deleted_keys

        ns.dirty_rows.clear()
        ns.deleted_keys.clear()
        await middleware._flush_for_close()

    async def test_retry_reenqueue_preserves_delete_over_pending_write(self):
        """Mirror of the write-over-delete case: a delete (unregister) that
        lands during a failed write-flush must not be resurrected as a write on
        the retry re-enqueue.

        The re-enqueue guard is symmetric; the sibling test above fails a delete
        flush and covers the delete-side branch, so this one fails a write flush
        to reach the write-side branch (``if key not in ns.deleted_keys``) that
        the empty ``rows`` snapshot in the sibling never executes.
        """
        middleware, mgr, backend = await _make_middleware()
        ns = middleware._ns_registry
        key = "pref"
        row = {
            "slot_name": key,
            "slot_key": "",
            "payload": "{}",
            "schema_version": 1,
            "updated_at": 1,
            "expires_at": None,
        }

        # Snapshot state: a write (register) is pending, no delete yet.
        ns.dirty_rows[key] = row
        # Sit at MAX-1 so this failure hits the cap and returns without leaving
        # a scheduled backoff task past the assertions.
        ns.retry_count = PersistenceMiddleware.MAX_RETRIES - 1

        async def failing_upsert_many(table, rows, key_columns):
            # A concurrent unregister of the same key arrives during the write's
            # await: routing sets the delete and discards the dirty row.
            ns.deleted_keys.add(key)
            ns.dirty_rows.pop(key, None)
            raise RuntimeError("backend down mid-write")

        backend.row_upsert_many = failing_upsert_many  # type: ignore[method-assign]

        await middleware._flush(ns)

        # The newer delete survives and the stale write is NOT resurrected.
        assert key in ns.deleted_keys
        assert key not in ns.dirty_rows

        ns.dirty_rows.clear()
        ns.deleted_keys.clear()
        await middleware._flush_for_close()


# // ========================================( Observability hooks )======================================== // #


class TestMiddlewareFlushCancellation:
    """A cancel landing mid-write returns the batch to the buffers.

    ``_flush`` drains ``dirty_rows``/``deleted_keys`` into a local
    snapshot before awaiting the backend. ``CancelledError`` is a
    ``BaseException``, so the retry path's ``except Exception`` never
    saw it and the snapshot went nowhere. ``flush_all`` opens exactly
    that window at shutdown: it cancels in-flight flush tasks and then
    drains, so the rows lost were the ones ``close`` exists to persist.
    """

    def _dirty_row(self, slot="pref"):
        return {
            "slot_name": slot,
            "slot_key": "",
            "payload": '{"k": 1}',
            "schema_version": 1,
            "updated_at": 1,
            "expires_at": None,
        }

    async def test_cancel_mid_write_returns_the_batch(self):
        middleware, _mgr, backend = await _make_middleware()
        ns = middleware._ns_application

        started = asyncio.Event()
        original = backend.row_upsert_many

        async def hangs(table, rows, key_columns):
            started.set()
            await asyncio.sleep(3600)

        backend.row_upsert_many = hangs  # type: ignore[method-assign]
        ns.dirty_rows[("pref", "")] = self._dirty_row()

        task = asyncio.create_task(middleware._flush(ns))
        await asyncio.wait_for(started.wait(), 5)
        assert ns.dirty_rows == {}, "drained into the snapshot, as designed"

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert "pref" in _queued(ns)

        # close() drains, so the hanging stand-in has to go first or the
        # requeued row parks the shutdown on it.
        backend.row_upsert_many = original  # type: ignore[method-assign]
        await middleware._flush_for_close()

    async def test_shutdown_persists_a_batch_whose_flush_was_cancelled(self):
        """The end-to-end shape: ``close`` cancels the in-flight flush,
        then drains, and the row reaches the backend."""
        middleware, _mgr, backend = await _make_middleware()
        ns = middleware._ns_application

        started = asyncio.Event()
        hang = True
        written = []
        original = backend.row_upsert_many

        async def maybe_hangs(table, rows, key_columns):
            if hang:
                started.set()
                await asyncio.sleep(3600)
            written.extend(rows)
            return await original(table, rows, key_columns)

        backend.row_upsert_many = maybe_hangs  # type: ignore[method-assign]
        ns.dirty_rows[("pref", "")] = self._dirty_row()
        ns.task = asyncio.ensure_future(middleware._flush(ns))
        middleware._tasks.add(ns.task)
        await asyncio.wait_for(started.wait(), 5)

        hang = False
        await middleware._flush_for_close()

        assert [r["slot_name"] for r in written] == ["pref"]


class TestMiddlewareBatchedFlush:
    """_flush prefers row_upsert_many, falling back to per-row row_upsert."""

    def _dirty(self, ns, names):
        for n in names:
            ns.dirty_rows[(n, "")] = {
                "slot_name": n,
                "slot_key": "",
                "payload": "{}",
                "schema_version": 1,
                "updated_at": 1,
                "expires_at": None,
            }

    async def test_flush_prefers_row_upsert_many(self):
        middleware, mgr, backend = await _make_middleware()
        ns = middleware._ns_application

        calls = {"many": 0, "rows": 0}
        original = backend.row_upsert_many

        async def spy(table, rows, key_columns):
            calls["many"] += 1
            calls["rows"] = len(rows)
            await original(table, rows, key_columns)

        backend.row_upsert_many = spy  # type: ignore[method-assign]
        self._dirty(ns, ("a", "b"))
        await middleware._flush(ns)

        assert calls["many"] == 1  # one batched call, not two per-row calls
        assert calls["rows"] == 2

    async def test_flush_falls_back_to_per_row_upsert(self):
        middleware, mgr, backend = await _make_middleware()
        ns = middleware._ns_application

        # Shadow the batch method with None so getattr finds no callable --
        # mimics a custom backend that never implemented row_upsert_many.
        backend.row_upsert_many = None  # type: ignore[assignment]

        calls = {"single": 0}
        original = backend.row_upsert

        async def spy(table, row, key_columns):
            calls["single"] += 1
            await original(table, row, key_columns)

        backend.row_upsert = spy  # type: ignore[method-assign]
        self._dirty(ns, ("a", "b"))
        await middleware._flush(ns)

        assert calls["single"] == 2  # one row_upsert per dirty row

    async def test_batched_failure_re_enqueues_whole_batch(self):
        # Raise from row_upsert_many itself (not via InMemoryBackend's
        # delegation to row_upsert) so the batched failure path has direct
        # coverage of the retry re-enqueue.
        middleware, mgr, backend = await _make_middleware()
        ns = middleware._ns_application

        async def failing(table, rows, key_columns):
            raise RuntimeError("disk full")

        backend.row_upsert_many = failing  # type: ignore[method-assign]
        self._dirty(ns, ("a", "b"))
        await middleware._flush(ns)

        # The whole batch re-enqueues and the retry counter advances.
        assert ns.retry_count == 1
        assert _queued(ns) == {"a", "b"}

        # Clear the buffer and close so the scheduled backoff task drains.
        ns.dirty_rows.clear()
        ns.deleted_keys.clear()
        await middleware._flush_for_close()


class TestMiddlewareObservabilityHooks:
    """on_flush and on_error fire with the documented argument shapes."""

    async def test_a_hook_registered_during_a_flush_first_runs_on_the_next(self):
        # The hooks ran from the list registration appends to, so one that
        # registered a hook each time it ran never let the flush finish.
        middleware, mgr, backend = await _make_middleware()
        ns = middleware._ns_application
        calls = []

        async def spreading(namespace, upserts, deletes):
            calls.append("spreading")
            mgr.register_hook("on_flush", spreading)
            # Suspends, so a regression that loops fails at the timeout below
            # instead of spinning without ever yielding to it.
            await asyncio.sleep(0)

        mgr.register_hook("on_flush", spreading)
        for flush in range(2):
            ns.dirty_rows[(f"s{flush}", "")] = {
                "slot_name": f"s{flush}",
                "slot_key": "",
                "payload": "{}",
                "schema_version": 1,
                "updated_at": 1,
                "expires_at": None,
            }
            await asyncio.wait_for(middleware._flush(ns), 5)
        assert calls == ["spreading", "spreading", "spreading"]

    @staticmethod
    def _queue_row(ns, name):
        ns.dirty_rows[(name, "")] = {
            "slot_name": name,
            "slot_key": "",
            "payload": "{}",
            "schema_version": 1,
            "updated_at": 1,
            "expires_at": None,
        }

    @pytest.mark.parametrize(
        "call, method",
        [
            (lambda mgr: mgr.flush_all(), "flush_all()"),
            (lambda mgr: mgr.close(), "close()"),
            (lambda mgr: mgr.rehydrate(), "rehydrate()"),
            (lambda mgr: mgr.prune_application(slot="old"), "prune_application()"),
        ],
        ids=["flush_all", "close", "rehydrate", "prune_application"],
    )
    async def test_a_manager_call_from_a_hook_that_would_wait_on_it_raises(self, call, method):
        """The hook runs while its namespace's write lock is held, and each call
        waits for that lock: the write stopped for good and close() timed out."""
        middleware, mgr, backend = await _make_middleware()
        ns = middleware._ns_application
        raised = []

        async def hook(namespace, upserts, deletes):
            try:
                await call(mgr)
            except RuntimeError as error:
                raised.append(str(error))

        mgr.register_hook("on_flush", hook)
        self._queue_row(ns, "a")
        await asyncio.wait_for(middleware._run_flush(ns, 0), 5)

        assert len(raised) == 1 and raised[0].startswith(
            f"{method} was called from a persistence hook"
        )
        assert "asyncio.create_task" in raised[0]
        assert not ns.write_lock.locked() and ns.writer is None

    async def test_a_hook_that_schedules_the_call_as_a_task_runs_it(self):
        middleware, mgr, backend = await _make_middleware()
        ns = middleware._ns_application
        scheduled = []

        async def hook(namespace, upserts, deletes):
            scheduled.append(asyncio.create_task(mgr.prune_application(slot="old")))

        mgr.register_hook("on_flush", hook)
        self._queue_row(ns, "a")
        await asyncio.wait_for(middleware._run_flush(ns, 0), 5)

        assert await asyncio.wait_for(scheduled[0], 5) == 0

    async def test_a_registry_hook_may_prune_the_application_namespace(self):
        """A registry flush holds the registry's lock alone, so the call runs."""
        middleware, mgr, backend = await _make_middleware()
        ns = middleware._ns_registry
        pruned = []

        async def hook(namespace, upserts, deletes):
            pruned.append(await mgr.prune_application(slot="old"))

        mgr.register_hook("on_flush", hook)
        ns.dirty_rows["panel"] = {
            "persistence_key": "panel",
            "class_name": "P",
            "message_id": "1",
            "channel_id": "2",
            "guild_id": None,
            "user_id": None,
            "init_kwargs": "{}",
            "kwargs_schema_version": 1,
            "updated_at": 1,
        }
        await asyncio.wait_for(middleware._run_flush(ns, 0), 5)

        assert pruned == [0]

    async def test_a_flush_all_refused_from_a_hook_leaves_the_waiting_flush(self):
        """Refused before it touches anything: cancelling the namespace's waiting
        flush first would leave the rows it held unwritten until the next change."""
        middleware, mgr, backend = await _make_middleware()
        ns = middleware._ns_application
        ns.interval = 0.05
        refused = []

        async def hook(namespace, upserts, deletes):
            if refused:
                return
            self._queue_row(ns, "b")
            middleware._schedule(ns)
            try:
                await mgr.flush_all()
            except RuntimeError as error:
                refused.append(str(error))

        mgr.register_hook("on_flush", hook)
        self._queue_row(ns, "a")
        await asyncio.wait_for(middleware._run_flush(ns, 0), 5)

        assert refused and refused[0].startswith("flush_all() was called from a persistence hook")
        await until(
            lambda: "b"
            in {row["slot_name"] for row in backend._rows.get(TABLE_APPLICATION_SLOTS, [])}
        )

    async def test_flush_all_leaves_a_flush_running_its_hook_to_finish(self):
        """Cancelling it cut the hook short, with nothing written that the lock
        would not have let through a moment later."""
        middleware, mgr, backend = await _make_middleware()
        ns = middleware._ns_application
        started, release = asyncio.Event(), asyncio.Event()
        finished = []

        async def slow(namespace, upserts, deletes):
            started.set()
            await release.wait()
            finished.append(namespace)

        mgr.register_hook("on_flush", slow)
        self._queue_row(ns, "a")
        middleware._spawn(middleware._run_flush(ns, 0))
        await asyncio.wait_for(started.wait(), 5)

        flushing = asyncio.ensure_future(mgr.flush_all())
        await asyncio.sleep(0.05)
        assert not flushing.done()
        release.set()
        await asyncio.wait_for(flushing, 5)

        assert finished == ["application"]

    @pytest.mark.parametrize(
        "call, method",
        [
            (lambda mgr: mgr.flush_all(), "flush_all()"),
            (lambda mgr: mgr.prune_application(slot="old"), "prune_application()"),
        ],
        ids=["flush_all", "prune_application"],
    )
    async def test_a_call_a_hook_awaits_through_a_task_is_reported(
        self, call, method, monkeypatch, caplog
    ):
        """Nothing tells that task from one the hook only started, so the wait is
        reported once it outlasts the delay; close() still ends the flush."""
        from cascadeui.state.middleware import persistence as persistence_module

        monkeypatch.setattr(persistence_module, "_HOOK_WAIT_WARN_SECONDS", 0.05)
        middleware, mgr, backend = await _make_middleware()
        ns = middleware._ns_application

        async def awaiting(namespace, upserts, deletes):
            await asyncio.create_task(call(mgr))

        mgr.register_hook("on_flush", awaiting)
        self._queue_row(ns, "a")
        flushing = middleware._spawn(middleware._run_flush(ns, 0))
        try:
            await until(lambda: _warnings(caplog), timeout=2)
        finally:
            await asyncio.wait_for(mgr.close(), 5)

        [warning] = _warnings(caplog)
        assert warning.startswith(f"{method} has waited 0s for the application writes")
        assert "awaiting' (on_flush)" in warning
        assert "do not await the task" in warning
        assert flushing.done() and not ns.write_lock.locked()

    async def test_a_close_a_hook_awaits_through_a_task_does_not_recurse(self, caplog):
        """The close cancels the flush running the hook, which cancels the close
        back; gathering that flush went round the loop until the stack ran out,
        and the flush, broken mid-step, held its write lock for good."""
        middleware, mgr, backend = await _make_middleware()
        # Not flushed at teardown: a flush that never ends would hold it there.
        _pending_test_middleware.remove(middleware)
        ns = middleware._ns_application

        async def awaiting(namespace, upserts, deletes):
            await asyncio.create_task(mgr.close())

        mgr.register_hook("on_flush", awaiting)
        self._queue_row(ns, "a")
        flushing = middleware._spawn(middleware._run_flush(ns, 0))
        done, _ = await asyncio.wait({flushing}, timeout=5)

        assert done
        assert not [
            r
            for r in caplog.records
            if _library_error(r) or (r.exc_info and isinstance(r.exc_info[1], RecursionError))
        ]

    async def test_on_flush_receives_namespace_and_counts(self):
        middleware, mgr, backend = await _make_middleware()
        ns = middleware._ns_application

        events: list[tuple] = []

        async def observer(namespace, upserts, deletes):
            events.append((namespace, upserts, deletes))

        mgr.register_hook("on_flush", observer)

        ns.dirty_rows[("a", "")] = {
            "slot_name": "a",
            "slot_key": "",
            "payload": "{}",
            "schema_version": 1,
            "updated_at": 1,
            "expires_at": None,
        }
        ns.deleted_keys.add("b")

        await middleware._flush(ns)

        assert events == [("application", 1, 1)]

    async def test_on_error_receives_namespace_and_exception(self):
        middleware, mgr, backend = await _make_middleware()
        ns = middleware._ns_application

        errors: list[tuple] = []

        async def observer(namespace, exc):
            errors.append((namespace, exc))

        mgr.register_hook("on_error", observer)

        async def failing(table, rows, key_columns):
            raise RuntimeError("disk full")

        backend.row_upsert_many = failing  # type: ignore[method-assign]
        ns.dirty_rows[("a", "")] = {
            "slot_name": "a",
            "slot_key": "",
            "payload": "{}",
            "schema_version": 1,
            "updated_at": 1,
            "expires_at": None,
        }

        await middleware._flush(ns)
        assert len(errors) == 1
        ns_name, exc = errors[0]
        assert ns_name == "application"
        assert isinstance(exc, RuntimeError)

        ns.dirty_rows.clear()

    async def test_hook_exception_is_swallowed(self):
        middleware, mgr, backend = await _make_middleware()
        ns = middleware._ns_application

        async def bad_observer(namespace, upserts, deletes):
            raise ValueError("observer exploded")

        mgr.register_hook("on_flush", bad_observer)
        ns.dirty_rows[("a", "")] = {
            "slot_name": "a",
            "slot_key": "",
            "payload": "{}",
            "schema_version": 1,
            "updated_at": 1,
            "expires_at": None,
        }

        # Flush should complete despite the bad observer.
        await middleware._flush(ns)
        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        assert len(rows) == 1


# // ========================================( Shutdown )======================================== // #


class TestAFlushStartedInsideTheCallersTransaction:
    """A change made inside the caller's SQLite ``transaction()`` is written once
    the block ends, with nothing logged."""

    @pytest.mark.skipif(
        importlib.util.find_spec("aiosqlite") is None, reason="aiosqlite not installed"
    )
    async def test_the_flush_waits_for_the_block_and_writes(self, tmp_path, caplog):
        """The flush task copied the caller's context, its transaction marker
        included, and the backend refused the write as the caller's own: an
        ERROR, an ``on_error`` call, and the write left to the retry backoff."""
        from cascadeui.persistence import SQLiteBackend

        backend = SQLiteBackend(str(tmp_path / "txn.db"))
        middleware = PersistenceMiddleware(backend=backend)
        await setup_middleware(middleware)
        manager = middleware._manager
        errors, flushed = [], []
        manager.register_hook("on_error", lambda namespace, exc: errors.append(namespace))
        manager.register_hook(
            "on_flush", lambda namespace, upserts, deletes: flushed.append(upserts)
        )
        ns = middleware._ns_application
        ns.interval = 0.0
        try:
            async with backend.transaction():
                ns.dirty_rows[("prefs", "")] = {
                    "slot_name": "prefs",
                    "slot_key": "",
                    "payload": "{}",
                    "schema_version": 1,
                    "updated_at": 1,
                    "expires_at": None,
                }
                middleware._schedule(ns)
                await asyncio.sleep(0.05)
            await until(lambda: flushed, timeout=2)

            rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
            assert [r["slot_name"] for r in rows] == ["prefs"]
            assert errors == []
            assert not [r for r in caplog.records if _library_error(r)]
        finally:
            await manager.close()


class TestMiddlewareShutdown:
    """The flush drains pending tasks; the flush for a close holds later changes."""

    async def test_flush_all_cancels_and_drains(self):
        middleware, mgr, backend = await _make_middleware()
        ns = middleware._ns_application
        ns.interval = 5.0  # Long enough that the scheduled task never fires naturally.
        store = middleware._store
        store.state = {"application": {"pref": {"v": 1}}, "sessions": {}}

        ns.dirty_rows[("pref", "")] = {
            "slot_name": "pref",
            "slot_key": "",
            "payload": "{}",
            "schema_version": 1,
            "updated_at": 1,
            "expires_at": None,
        }
        # Schedule a task that would normally wait 5s.
        middleware._schedule(ns)

        await middleware._flush_all()

        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        assert len(rows) == 1

    async def test_close_blocks_further_routing(self):
        middleware, mgr, backend = await _make_middleware()
        await middleware._flush_for_close()

        async def write(action, state):
            new = dict(state)
            new["application"] = {**state.get("application", {}), "pref": {"v": 1}}
            middleware._store.state = new
            return new

        await middleware(
            {"type": "SET", "payload": {}},
            middleware._store.state,
            write,
        )
        # Closed middleware is a no-op after reducer chain; no rows queued.
        assert not middleware._ns_application.dirty_rows


class TestRemovedMiddlewareMethods:
    """The middleware's flush and close are reached only through the persistence
    manager; a subclass still defining the old public names would never run."""

    def test_the_old_names_are_gone(self):
        assert not hasattr(PersistenceMiddleware, "flush_all")
        assert not hasattr(PersistenceMiddleware, "close")

    @pytest.mark.parametrize("old", ["flush_all", "close"])
    def test_a_subclass_defining_an_old_name_is_refused(self, old):
        with pytest.raises(
            TypeError,
            match=rf"(?s)_Legacy defines {old}\(\).*persistence_manager\.{old}\(\)",
        ):
            type("_Legacy", (PersistenceMiddleware,), {old: lambda self: None})

    def test_a_mixin_defining_an_old_name_is_named(self):
        class _Mixin:
            async def close(self):
                pass

        with pytest.raises(TypeError, match=r"_Mixin defines close\(\)"):

            class _Middleware(_Mixin, PersistenceMiddleware):
                pass

    def test_a_subclass_without_the_old_names_is_built(self):
        class _Custom(PersistenceMiddleware):
            async def __call__(self, action, state, next_fn):
                return await super().__call__(action, state, next_fn)

        assert issubclass(_Custom, PersistenceMiddleware)

    async def test_the_managers_flush_and_close_reach_the_batched_writes(self):
        middleware, mgr, backend = await _make_middleware()
        middleware._ns_application.interval = 5.0
        middleware._store.state = {"application": {"pref": {"v": 1}}, "sessions": {}}
        middleware._ns_application.dirty_rows[("pref", "")] = {
            "slot_name": "pref",
            "slot_key": "",
            "payload": "{}",
            "schema_version": 1,
            "updated_at": 1,
            "expires_at": None,
        }
        await mgr.flush_all()
        assert len(whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))) == 1
        assert not middleware._closed

        await mgr.close()
        assert middleware._closed


class _RecordingBackend(InMemoryBackend):
    """An in-memory backend that records when it is closed."""

    def __init__(self, order=None):
        super().__init__()
        self.closed = False
        self.opened = 0
        self.order = order if order is not None else []

    async def initialize(self) -> None:
        self.closed = False
        self.opened += 1

    async def close(self) -> None:
        # Yields, as a real backend's close does, so two closes can overlap.
        await asyncio.sleep(0)
        self.closed = True
        self.order.append("persistence")


def _real_bot(cls=commands.Bot):
    # Never logged in: constructing a bot and closing it touches no network.
    return cls(command_prefix="!", intents=discord.Intents.none())


class _ReachedNetwork(Exception):
    """Raised where a test bot would have opened a network connection."""


def _refuse_network(monkeypatch):
    """Fail every connection aiohttp opens, and return the URLs it tried."""
    tried = []

    async def connect(self, req, *args, **kwargs):
        tried.append(str(req.url))
        raise _ReachedNetwork(str(req.url))

    monkeypatch.setattr(aiohttp.BaseConnector, "connect", connect)
    return tried


async def _log_in_offline(bot, monkeypatch):
    """Open the bot's HTTP session as ``login()`` does, answering its one request here."""
    request = bot.http.request
    answered = []

    async def answer_the_first(route, **kwargs):
        if answered:
            return await request(route, **kwargs)
        answered.append(route)
        return {"id": "1", "username": "test", "discriminator": "0", "avatar": None}

    monkeypatch.setattr(bot.http, "request", answer_the_first)
    await bot.http.static_login("token")


class _ClosingSocket:
    """A gateway socket Discord closes with ``code``, reported as aiohttp reports it."""

    def __init__(self, code):
        self.close_code = code
        self.closed = False

    async def receive(self, timeout=None):
        return aiohttp.WSMessage(aiohttp.WSMsgType.CLOSE, self.close_code, "")

    async def close(self, *, code=1000, message=b""):
        self.closed = True
        return True


def _gateway_closes_with(monkeypatch, *codes, on_connection=None):
    """Answer the bot's next connections with sockets Discord closes with ``codes``, in order.

    discord.py's own ``poll_event`` reads each close, so resuming or giving up
    is its decision. Once the returned list is empty, a connection goes
    through discord.py's own ``from_client``. ``on_connection`` runs at each.
    """
    codes = list(codes)
    from_client = DiscordWebSocket.from_client

    async def next_connection(cls, client, *, shard_id=None, **kwargs):
        if on_connection is not None:
            on_connection()
        if not codes:
            return await from_client(client, shard_id=shard_id, **kwargs)
        ws = cls(_ClosingSocket(codes.pop(0)), loop=client.loop)
        ws.gateway = cls.DEFAULT_GATEWAY
        ws.shard_id = shard_id
        ws._max_heartbeat_timeout = 60.0
        return ws

    monkeypatch.setattr(DiscordWebSocket, "from_client", classmethod(next_connection))
    return codes


def _queued(ns):
    """The slots with a row waiting to be written in the application namespace ``ns``."""
    return {slot_name for slot_name, _ in ns.dirty_rows}


async def _set_slot(action, state):
    payload = action["payload"]
    application = {**state.get("application", {}), payload["slot"]: payload["value"]}
    return {**state, "application": application}


async def _change_slot(middleware, slot, value):
    """Change the application slot ``slot`` with a dispatch, as an application's reducer does."""
    store = middleware._store
    if "SET_SLOT" not in store._custom_reducers:
        store._register_reducer("SET_SLOT", _set_slot)
    await store.dispatch("SET_SLOT", {"slot": slot, "value": value})


async def _route_batched_write(middleware, value=None):
    """Queue one application write that stays batched until something flushes it."""
    ns = middleware._ns_application
    ns.interval = 60.0
    ns.max_age = 60.0
    _slots_module._PERSISTENT_SLOTS.add("prefs")
    await _change_slot(middleware, "prefs", value or {"theme": "dark"})
    assert "prefs" in _queued(ns)


def _warnings(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and r.name.startswith("cascadeui")
    ]


async def _until(condition, timeout=2):
    # Bounded, so a regression that never meets the condition fails the test
    # instead of hanging the suite.
    await until(condition, timeout)


class _FailingBackend(_RecordingBackend):
    """A recording backend that fails once where it is told to: opening, or reading the slots."""

    def __init__(self, fail=None):
        super().__init__()
        self.fail = fail
        self.reading = asyncio.Event()

    async def initialize(self) -> None:
        await super().initialize()
        if self.fail == "open":
            self.fail = None
            raise RuntimeError("no connection")

    async def row_select(self, namespace, *args, **kwargs):
        if namespace == TABLE_APPLICATION_SLOTS and self.fail in ("read", "hang"):
            fail, self.fail = self.fail, None
            if fail == "hang":
                self.reading.set()
                await asyncio.Event().wait()
            raise RuntimeError("read failed")
        return await super().row_select(namespace, *args, **kwargs)


async def _at_current_versions(backend):
    # The schema step then reads nothing, so a read failure lands in the rehydrate.
    for table, version in CURRENT_SCHEMA_VERSIONS.items():
        await backend.set_schema_version(table, version)


class TestAFailedStartClosesWhatItOpened:
    """A start that raises after a backend opened closes it, then raises.

    The store gets the manager only once the start succeeds, so nothing else
    could close it, and an open SQLite connection kept a bot started without
    ``bot=`` from ever exiting.
    """

    async def test_a_newer_database_closes_the_backend(self):
        backend = _RecordingBackend()
        await backend.set_schema_version(TABLE_PERSISTENT_VIEWS, 99)
        with pytest.raises(PersistenceSchemaError, match="newer than library version"):
            await setup_middleware(PersistenceMiddleware(backend=backend))
        assert (backend.opened, backend.closed) == (1, True)
        assert getattr(get_store(), "persistence_manager", None) is None

    async def test_a_failed_read_closes_the_backend(self):
        backend = _FailingBackend(fail="read")
        await _at_current_versions(backend)
        with pytest.raises(PersistenceRehydrateError, match="read failed"):
            await setup_middleware(PersistenceMiddleware(backend=backend))
        assert (backend.opened, backend.closed) == (1, True)

    async def test_a_backend_that_fails_to_open_closes_the_one_opened_before_it(self):
        registry, application = _RecordingBackend(), _FailingBackend(fail="open")
        with pytest.raises(PersistenceInitError, match="no connection"):
            await setup_middleware(
                PersistenceMiddleware(
                    registry=RegistryPersistence(backend=registry),
                    application=ApplicationPersistence(backend=application),
                )
            )
        assert (registry.opened, registry.closed) == (1, True)

    async def test_a_cancelled_start_closes_the_backend(self):
        backend = _FailingBackend(fail="hang")
        await _at_current_versions(backend)
        start = asyncio.create_task(setup_middleware(PersistenceMiddleware(backend=backend)))
        await asyncio.wait_for(backend.reading.wait(), 5)
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start
        assert backend.closed

    async def test_a_start_run_again_opens_the_backend_again(self):
        backend = _FailingBackend(fail="read")
        await _at_current_versions(backend)
        with pytest.raises(PersistenceRehydrateError):
            await setup_middleware(PersistenceMiddleware(backend=backend))
        await setup_middleware(PersistenceMiddleware(backend=backend))
        assert (backend.opened, backend.closed) == (2, False)
        assert get_store().persistence_manager is not None
        await get_store().persistence_manager.close()

    async def test_a_retry_after_a_failed_start_uses_what_the_retry_passed(self):
        """The installed instance is kept, and it ran its first settings again,
        so a fallback to another backend opened the one that had just failed."""
        failing = _FailingBackend(fail="open")
        with pytest.raises(PersistenceInitError, match="no connection"):
            await setup_middleware(PersistenceMiddleware(backend=failing))
        failing.fail = "open"
        fallback = _RecordingBackend()
        await setup_middleware(PersistenceMiddleware(backend=fallback))
        manager = get_store().persistence_manager
        assert manager.registry.backend is fallback
        assert (failing.opened, fallback.opened) == (1, 1)
        await manager.close()

    async def test_a_started_instance_keeps_its_own_settings(self):
        backend, other = _RecordingBackend(), _RecordingBackend()
        await setup_middleware(PersistenceMiddleware(backend=backend))
        await setup_middleware(PersistenceMiddleware(backend=other))
        manager = get_store().persistence_manager
        assert manager.registry.backend is backend
        assert other.opened == 0
        await manager.close()

    @pytest.mark.skipif(
        importlib.util.find_spec("aiosqlite") is None, reason="aiosqlite not installed"
    )
    async def test_with_a_bot_its_close_after_a_failed_start_logs_nothing(self, tmp_path, caplog):
        from cascadeui.persistence import SQLiteBackend

        db = str(tmp_path / "newer.db")
        first = SQLiteBackend(db)
        await first.initialize()
        await first.set_schema_version(TABLE_PERSISTENT_VIEWS, 99)
        await first.close()
        bot = _real_bot()
        backend = SQLiteBackend(db)
        with pytest.raises(PersistenceSchemaError):
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=bot))
        assert backend._conn is None
        await bot.close()
        assert [
            r.getMessage()
            for r in caplog.records
            if r.levelno >= logging.ERROR and r.name.startswith("cascadeui")
        ] == []

    @pytest.mark.skipif(
        importlib.util.find_spec("aiosqlite") is None, reason="aiosqlite not installed"
    )
    async def test_a_process_whose_start_fails_without_a_bot_exits(self, tmp_path):
        # aiosqlite's worker thread is not a daemon: left open, it holds the
        # interpreter after main() returns, and the timeout reports it.
        db = str(tmp_path / "newer.db")
        script = (
            "import asyncio, sys\n"
            "from cascadeui import PersistenceMiddleware, SQLiteBackend, setup_middleware\n"
            "from cascadeui.exceptions import PersistenceSchemaError\n"
            "async def main():\n"
            "    try:\n"
            "        await setup_middleware(PersistenceMiddleware(backend=SQLiteBackend(sys.argv[1])))\n"
            "    except PersistenceSchemaError:\n"
            "        print('refused')\n"
            "asyncio.run(main())\n"
        )
        from cascadeui.persistence import SQLiteBackend

        backend = SQLiteBackend(db)
        await backend.initialize()
        await backend.set_schema_version(TABLE_PERSISTENT_VIEWS, 99)
        await backend.close()
        done = subprocess.run(
            [sys.executable, "-c", script, db], timeout=60, capture_output=True, text=True
        )
        assert done.stdout.strip() == "refused", done.stderr[-500:]


class TestPersistenceClosesWithTheBot:
    """A bot passed as ``bot=`` closes persistence when it closes."""

    async def test_leaving_the_bot_writes_what_was_batched_and_closes_the_backend(self):
        # ``async with bot`` is what ``bot.run()`` runs, and leaving it is
        # the bot's shutdown.
        backend = _RecordingBackend()
        bot = _real_bot()
        async with bot:
            middleware = PersistenceMiddleware(backend=backend, bot=bot)
            await setup_middleware(middleware)
            await _route_batched_write(middleware)
            assert whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS)) == []

        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        assert [json.loads(row["payload"]) for row in rows] == [{"theme": "dark"}]
        assert backend.closed
        assert middleware._manager._closed

    async def test_a_write_a_cog_makes_while_it_unloads_is_written(self):
        # commands.Bot.close() unloads cogs before it closes the connection,
        # and persistence closes after all of it.
        backend = _RecordingBackend()
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=backend, bot=bot)

        class _SavesOnUnload(commands.Cog):
            async def cog_unload(self):
                await _route_batched_write(middleware)

        async with bot:
            await setup_middleware(middleware)
            await bot.add_cog(_SavesOnUnload())

        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        assert [json.loads(row["payload"]) for row in rows] == [{"theme": "dark"}]

    async def test_a_close_override_runs_first_and_persistence_closes_when_it_raises(self):
        order = []

        class _Bot(commands.Bot):
            async def close(self):
                order.append("bot")
                raise RuntimeError("the bot's own close failed")

        backend = _RecordingBackend(order)
        bot = _real_bot(_Bot)
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        await setup_middleware(middleware)
        await _route_batched_write(middleware)

        with pytest.raises(RuntimeError, match="the bot's own close failed"):
            await bot.close()

        assert order == ["bot", "persistence"]
        assert len(whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))) == 1

    async def test_a_prebuilt_manager_closes_with_the_bot(self):
        backend = _RecordingBackend()
        bot = _real_bot()
        manager = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=backend),
            application=ApplicationPersistence(backend=backend),
            bot=bot,
        )
        middleware = PersistenceMiddleware(manager)
        await setup_middleware(middleware)
        await _route_batched_write(middleware)

        await bot.close()

        assert len(whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))) == 1
        assert backend.closed

    async def test_a_hook_that_closes_the_bot_closes_persistence_once_the_hook_returns(self):
        """The hook holds the writes the close waits for; closing persistence
        inside it was refused, and the bot closed with persistence left open."""
        backend = _RecordingBackend()
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        await setup_middleware(middleware)
        went_on = []

        async def stop_the_bot(namespace, upserts, deletes):
            await bot.close()
            went_on.append(namespace)

        middleware._manager.register_hook("on_flush", stop_the_bot)
        await _route_batched_write(middleware)
        await asyncio.wait_for(middleware._manager.flush_all(), 5)

        await until(lambda: backend.closed)
        assert went_on == ["application"]
        assert middleware._manager._closed
        assert len(whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))) == 1

    async def test_a_hook_that_awaits_a_task_closing_the_bot_still_closes_persistence(self):
        """The close cancels the flush running the hook, which cancels the task
        awaiting the close; the close runs on a task of its own, so it ends."""
        backend = _RecordingBackend()
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        await setup_middleware(middleware)

        async def stop_the_bot(namespace, upserts, deletes):
            await asyncio.create_task(bot.close())

        middleware._manager.register_hook("on_flush", stop_the_bot)
        await _route_batched_write(middleware)
        ns = middleware._ns_application
        middleware._spawn(middleware._run_flush(ns, 0))

        await until(lambda: backend.closed)
        assert middleware._manager._closed and not middleware._bot_closes

    async def test_a_bot_started_again_in_the_same_process_saves_again(self):
        # bot.clear() re-opens a closed bot, and setup_hook runs again on the
        # next login; that setup_middleware() call reopens persistence.
        backend = _RecordingBackend()
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        async with bot:
            await setup_middleware(middleware)
            await _route_batched_write(middleware, {"theme": "dark"})

        bot.clear()
        async with bot:
            await setup_middleware(middleware)
            assert not backend.closed
            await _route_batched_write(middleware, {"theme": "light"})

        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        assert [json.loads(row["payload"]) for row in rows] == [{"theme": "light"}]
        assert backend.opened == 2
        assert backend.closed

    async def test_a_restarted_bot_whose_setup_hook_builds_a_new_middleware_saves_again(self):
        # The documented setup_hook constructs PersistenceMiddleware every time
        # it runs, so the restart hands setup_middleware() a second instance.
        backends = []

        class _Bot(commands.Bot):
            async def setup_hook(self):
                backends.append(_RecordingBackend())
                await setup_middleware(PersistenceMiddleware(backend=backends[-1], bot=self))

        bot = _real_bot(_Bot)
        store = get_store()
        async with bot:
            await bot.setup_hook()  # login() runs it; nothing logs in here
            installed = next(m for m in store._middleware if isinstance(m, PersistenceMiddleware))
            await _route_batched_write(installed, {"theme": "dark"})

        bot.clear()
        async with bot:
            await bot.setup_hook()
            assert store.persistence_manager is installed._manager
            await _route_batched_write(installed, {"theme": "light"})

        rows = whole_slot_rows(await backends[0].row_select(TABLE_APPLICATION_SLOTS))
        assert [json.loads(row["payload"]) for row in rows] == [{"theme": "light"}]
        assert backends[1].opened == 0

    async def test_two_closes_at_once_close_persistence_once(self):
        # A signal handler and a shutdown command can both close the bot.
        backend = _RecordingBackend()
        bot = _real_bot()
        async with bot:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=bot))
            await asyncio.gather(bot.close(), bot.close())
        assert backend.order == ["persistence"]

    async def test_a_close_cancelled_mid_write_still_writes_and_closes(self):
        # asyncio.run cancels every task left once the task owning ``async with
        # bot`` returns, the task closing persistence included, then waits for
        # them. That cancel lands in the write, and the close tries once more.
        writing = asyncio.Event()
        release = asyncio.Event()

        class _SlowWrite(_RecordingBackend):
            async def row_upsert_many(self, *args, **kwargs):
                writing.set()
                await release.wait()
                return await super().row_upsert_many(*args, **kwargs)

        backend = _SlowWrite()
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        await setup_middleware(middleware)
        await _route_batched_write(middleware)

        closing = asyncio.create_task(bot.close())
        try:
            await asyncio.wait_for(writing.wait(), 2)
            [after] = middleware._bot_close_tasks
            closing.cancel()
            after.cancel()
            await asyncio.sleep(0)
        finally:
            release.set()
        for task in (closing, after):
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)

        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        assert [json.loads(row["payload"]) for row in rows] == [{"theme": "dark"}]
        assert backend.closed
        assert middleware._manager._closed

    async def test_a_cancelled_bot_close_leaves_persistence_closing(self):
        """The caller's cancel does not reach the close, which goes on and ends."""
        writing = asyncio.Event()
        release = asyncio.Event()

        class _SlowWrite(_RecordingBackend):
            async def row_upsert_many(self, *args, **kwargs):
                writing.set()
                await release.wait()
                return await super().row_upsert_many(*args, **kwargs)

        backend = _SlowWrite()
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        await setup_middleware(middleware)
        await _route_batched_write(middleware)

        closing = asyncio.create_task(bot.close())
        await asyncio.wait_for(writing.wait(), 2)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(closing, 5)
        assert not backend.closed
        release.set()

        await until(lambda: backend.closed)
        assert len(whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))) == 1

    async def test_a_restart_with_a_new_bot_object_closes_with_the_new_bot(self):
        # A supervisor that builds a new bot per run passes the new one in a
        # new middleware; the installed middleware takes it over.
        class _Bot(commands.Bot):
            async def setup_hook(self):
                await setup_middleware(PersistenceMiddleware(backend=_RecordingBackend(), bot=self))

        store = get_store()
        first = _real_bot(_Bot)
        async with first:
            await first.setup_hook()
        second = _real_bot(_Bot)
        async with second:
            await second.setup_hook()
            manager = store.persistence_manager
            assert manager._bot is second
            assert "on_raw_message_delete" in second.extra_events
            assert not manager._closed

        assert manager._closed
        # The bot persistence left behind no longer closes it.
        await manager._reopen()
        await first.close()
        assert not manager._closed

    async def test_a_restart_that_passes_a_built_manager_hands_over_its_bot(self):
        # The new bot was read only from the arguments a replacement was built
        # with, so one built around its own manager left persistence on the
        # bot that had closed.
        store = get_store()
        first = _real_bot()
        async with first:
            await setup_middleware(PersistenceMiddleware(backend=_RecordingBackend(), bot=first))
        second = _real_bot()
        backend = InMemoryBackend()
        built = PersistenceManager(
            store=store,
            registry=RegistryPersistence(backend=backend),
            application=ApplicationPersistence(backend=backend),
            bot=second,
        )
        async with second:
            await setup_middleware(PersistenceMiddleware(built))
            assert store.persistence_manager._bot is second

    async def test_a_change_while_closed_is_written_when_persistence_reopens(self):
        backend = _RecordingBackend()
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        async with bot:
            await setup_middleware(middleware)

        # An exit or a timeout between the bot's close and its restart. No
        # flush runs against the closed backend, however short the debounce.
        ns = middleware._ns_application
        ns.interval = 0.01
        ns.max_age = 0.01
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        await _change_slot(middleware, "prefs", {"theme": "held"})
        await asyncio.sleep(0.05)
        assert whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS)) == []

        bot.clear()
        async with bot:
            await setup_middleware(middleware)
            await asyncio.sleep(0.05)
            await _drain(middleware)
            rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
            assert [json.loads(row["payload"]) for row in rows] == [{"theme": "held"}]

    async def test_a_reopen_waits_for_a_close_still_running_in_another_task(self):
        # A restart command closes from its own task while the main task
        # clears the bot and starts it again.
        release = asyncio.Event()

        class _SlowClose(_RecordingBackend):
            async def close(self):
                await release.wait()
                await super().close()

        backend = _SlowClose()
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        async with bot:
            await setup_middleware(middleware)
            closing = asyncio.create_task(bot.close())
            try:
                await _until(lambda: middleware._closed)

                bot.clear()
                reopening = asyncio.create_task(setup_middleware(middleware))
                await asyncio.sleep(0.01)
                release.set()
                await asyncio.gather(closing, reopening)
            finally:
                release.set()

            assert not middleware._manager._closed
            assert not middleware._closed
            assert backend.opened == 2

    async def test_rows_a_failed_final_flush_kept_are_written_on_reopen(self):
        class _Flaky(_RecordingBackend):
            down = True

            async def row_upsert_many(self, *args, **kwargs):
                if self.down:
                    raise RuntimeError("database down")
                return await super().row_upsert_many(*args, **kwargs)

        backend = _Flaky()
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        async with bot:
            await setup_middleware(middleware)
            await _route_batched_write(middleware)
        assert "prefs" in _queued(middleware._ns_application)

        backend.down = False
        bot.clear()
        async with bot:
            middleware._ns_application.interval = 0.01
            middleware._ns_application.max_age = 0.01
            await setup_middleware(middleware)
            await asyncio.sleep(0.05)
            await _drain(middleware)
            assert len(whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))) == 1

    async def test_a_failed_final_flush_schedules_no_retry_after_close(self):
        # A retry would run against the backend the close shuts, and report
        # it as never initialized.
        class _Down(_RecordingBackend):
            async def row_upsert_many(self, *args, **kwargs):
                raise RuntimeError("database down")

            async def row_upsert(self, *args, **kwargs):
                raise RuntimeError("database down")

        bot = _real_bot()
        backend = _RecordingBackend()
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        await setup_middleware(middleware)
        backend.__class__ = _Down
        await _route_batched_write(middleware)

        await bot.close()

        assert [task for task in middleware._tasks if not task.done()] == []
        assert "prefs" in _queued(middleware._ns_application)

    async def test_a_change_while_closed_warns_once_per_close(self, caplog):
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        backend = _RecordingBackend()
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        async with bot:
            await setup_middleware(middleware)

        await _change_slot(middleware, "prefs", {"theme": "dark"})
        await _change_slot(middleware, "prefs", {"theme": "light"})
        warned = _warnings(caplog)
        assert len(warned) == 1
        assert "'prefs'" in warned[0] and "setup_middleware()" in warned[0]
        assert whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS)) == []

        # Reopened and closed again, the next unsaved change is reported too.
        bot.clear()
        async with bot:
            await setup_middleware(middleware)
        caplog.clear()
        await _change_slot(middleware, "prefs", {"theme": "blue"})
        assert len(_warnings(caplog)) == 1

    async def test_a_panel_registered_while_closed_is_held_and_warns(self, caplog):
        # Only application slots were reported: a panel sent while persistence
        # was closed had its row held with nothing said, and a process ending
        # before the reopen lost it.
        class _Panel(PersistentLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.add_item(TextDisplay("panel"))

        middleware = PersistenceMiddleware(backend=InMemoryBackend())
        await setup_middleware(middleware)
        await middleware._store.persistence_manager.close()
        panel = _Panel(interaction=make_interaction(), persistence_key="held-panel")
        panel.interaction.original_response.return_value.guild = MagicMock(id=9)

        await panel.send()

        assert "held-panel" in middleware._ns_registry.dirty_rows
        held = [m for m in _warnings(caplog) if m.startswith("Persistence is closed")]
        assert len(held) == 1 and "'held-panel'" in held[0]

    async def test_a_change_nothing_saves_does_not_warn_while_closed(self, caplog):
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=InMemoryBackend(), bot=bot)
        async with bot:
            await setup_middleware(middleware)
            await _change_slot(middleware, "prefs", {"theme": "dark"})

        await _change_slot(middleware, "not_persistent", {"n": 1})
        # A @cascade_reducer hands back a copy of a slot it read: a new object,
        # the same stored value.
        await _change_slot(middleware, "prefs", {"theme": "dark"})
        assert _warnings(caplog) == []

    async def test_an_unchanged_slot_with_int_and_str_keys_does_not_warn_while_closed(self, caplog):
        # Compared with sort_keys, which refuses a dict mixing int and str
        # keys, an unchanged copy read as a change and was reported as held,
        # and serialized with it, the slot was not saved at all.
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=InMemoryBackend(), bot=bot)
        async with bot:
            await setup_middleware(middleware)
            await _change_slot(middleware, "prefs", {1: "x", "b": 2})

        await _change_slot(middleware, "prefs", {1: "x", "b": 2})
        assert _warnings(caplog) == []
        # The int key draws its own note (saved anyway); refusing the dict is
        # a different error.
        refused = [
            r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui") and "was not saved" in r.getMessage()
        ]
        assert refused == []

    @pytest.mark.parametrize("kind", ["not_json", "too_deep"])
    async def test_a_value_the_router_declines_is_not_reported_as_held(self, caplog, kind):
        # The warning compared the value again on its own and said a change
        # was held while the error beside it said the slot was not saved.
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=InMemoryBackend(), bot=bot)
        async with bot:
            await setup_middleware(middleware)
        if kind == "not_json":
            value = {"member": object()}
        else:
            value = []
            for _ in range(100000):
                value = [value]

        await _change_slot(middleware, "prefs", value)
        assert "prefs" not in _queued(middleware._ns_application)
        assert _warnings(caplog) == []

    async def test_a_slot_changed_from_a_value_too_deep_to_save_is_held(self, caplog):
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=InMemoryBackend(), bot=bot)
        async with bot:
            await setup_middleware(middleware)
        deep = []
        for _ in range(100000):
            deep = [deep]
        await _change_slot(middleware, "prefs", deep)

        await _change_slot(middleware, "prefs", {"theme": "dark"})
        assert "prefs" in _queued(middleware._ns_application)
        warned = _warnings(caplog)
        assert len(warned) == 1 and "'prefs'" in warned[0]

    async def test_a_change_made_in_place_while_closed_is_reported_as_held(self, caplog):
        # Made in place, the change looks the same before and after the action
        # that reads the slot; the warning goes with what that action queued.
        _slots_module._PERSISTENT_SLOTS.add("prefs")
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=InMemoryBackend(), bot=bot)
        async with bot:
            await setup_middleware(middleware)
            await _change_slot(middleware, "prefs", {"v": 1})

        access_slot(get_store().state, "prefs")["v"] = 3
        _copying_reducer("READ_PREFS_CLOSED", _read_prefs)
        await get_store().dispatch("READ_PREFS_CLOSED", {"n": 1})
        assert "prefs" in _queued(middleware._ns_application)
        warned = _warnings(caplog)
        assert len(warned) == 1 and "'prefs'" in warned[0]

    async def test_a_startup_that_fails_after_the_backends_open_still_closes_them(
        self, monkeypatch
    ):
        # A database written by a newer version fails migrations once the
        # backends are open; the bot's close is what shuts them.
        from cascadeui.exceptions import PersistenceSchemaError

        async def newer_schema(self):
            raise PersistenceSchemaError("written by a newer CascadeUI")

        monkeypatch.setattr(PersistenceManager, "apply_migrations", newer_schema)
        backend = _RecordingBackend()
        bot = _real_bot()
        async with bot:
            with pytest.raises(PersistenceSchemaError):
                await setup_middleware(PersistenceMiddleware(backend=backend, bot=bot))
            assert backend.opened == 1
        assert backend.closed

    async def test_a_bot_closed_while_persistence_starts_closes_the_backends(self):
        # The close waits for the read of the saved slots, then shuts what the
        # start opened; the bot closes only once, so a later wrap never runs.
        class _SlowRead(_RecordingBackend):
            reading, answered = asyncio.Event(), asyncio.Event()

            async def row_select(self, namespace, *args, **kwargs):
                if namespace == TABLE_APPLICATION_SLOTS:
                    self.reading.set()
                    await self.answered.wait()
                return await super().row_select(namespace, *args, **kwargs)

        backend = _SlowRead()
        await _at_current_versions(backend)
        bot = _real_bot()
        start = asyncio.create_task(
            setup_middleware(PersistenceMiddleware(backend=backend, bot=bot))
        )
        await asyncio.wait_for(backend.reading.wait(), 5)
        closing = asyncio.create_task(bot.close())
        await asyncio.sleep(0)
        backend.answered.set()
        await asyncio.wait_for(asyncio.gather(start, closing), 5)
        assert backend.closed

    async def test_rows_a_flush_took_survive_a_cancel_in_the_error_hook(self):
        # flush_all cancels in-flight flushes on every close; one parked in
        # the on_error hook had not put its rows back yet.
        class _Flaky(_RecordingBackend):
            down = True

            async def row_upsert_many(self, *args, **kwargs):
                if self.down:
                    raise RuntimeError("database down")
                return await super().row_upsert_many(*args, **kwargs)

        backend = _Flaky()
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        await setup_middleware(middleware)
        in_hook = asyncio.Event()

        async def on_error(namespace, exc):
            in_hook.set()
            await asyncio.sleep(60)

        middleware._manager.register_hook("on_error", on_error)
        await _route_batched_write(middleware)
        middleware._ns_application.interval = 0.01
        middleware._ns_application.max_age = 0.01
        middleware._schedule(middleware._ns_application)
        await asyncio.wait_for(in_hook.wait(), 2)

        backend.down = False
        await bot.close()
        assert len(whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))) == 1

    async def test_a_close_that_outlasts_a_restart_leaves_persistence_open(self):
        # A bot close() override still awaiting after super().close() (a pool
        # of its own) when the restart's setup_hook runs: the restart leaves
        # the reopen to the close, which reopens once it has shut persistence
        # and finds the bot running again.
        class _Bot(commands.Bot):
            async def close(self):
                await super().close()
                await asyncio.sleep(0.05)

        backend = _RecordingBackend()
        bot = _real_bot(_Bot)
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        async with bot:
            await setup_middleware(middleware)
            closing = asyncio.create_task(bot.close())
            await _until(bot.is_closed)
            bot.clear()

            await setup_middleware(middleware)
            await closing

            assert not middleware._manager._closed
            assert not middleware._closed
            assert backend.opened == 2

    async def test_a_new_bot_adopted_during_the_old_bots_close_closes_persistence(self):
        """A restart that builds a new bot object while the old bot's close
        still ran: the reopen returned for that close before wiring the new
        bot, and the old close left persistence to the bot it now follows, so
        the new bot's close never closed it."""

        class _Bot(commands.Bot):
            async def close(self):
                await super().close()
                await asyncio.sleep(0.05)

        backend = _RecordingBackend()
        first = _real_bot(_Bot)
        middleware = PersistenceMiddleware(backend=backend, bot=first)
        second = _real_bot(_Bot)
        async with first, second:
            await setup_middleware(middleware)
            closing = asyncio.ensure_future(first.close())
            await _until(first.is_closed)

            await setup_middleware(PersistenceMiddleware(backend=_RecordingBackend(), bot=second))
            await closing

            manager = middleware._manager
            assert manager._bot is second and not manager._closed
            await second.close()
            assert manager._closed and backend.closed

    async def test_two_reopens_at_once_open_the_backends_once(self):
        """Two reopens landing together (a reconnect and a close handing
        persistence back) both found it closed and opened every backend twice;
        on SQLite the first connection was left open with nothing to close it."""

        class _SlowOpen(_RecordingBackend):
            async def initialize(self):
                await asyncio.sleep(0.01)
                await super().initialize()

        backend = _SlowOpen()
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        async with bot:
            await setup_middleware(middleware)
            await middleware._manager.close()

            await asyncio.gather(middleware._manager._reopen(), middleware._manager._reopen())

            assert backend.opened == 2

    async def test_a_new_bot_adopted_while_persistence_closes_reopens_it(self):
        """The old bot's close was still closing persistence when a restart
        adopted a new bot object. The reopen was left to that close, which
        reopened only for the bot it was closing, so persistence stayed
        closed under the running bot."""
        entered = asyncio.Event()
        release = asyncio.Event()

        class _SlowClose(_RecordingBackend):
            async def close(self):
                entered.set()
                await release.wait()
                await super().close()

        backend = _SlowClose()
        first = _real_bot()
        second = _real_bot()
        middleware = PersistenceMiddleware(backend=backend, bot=first)
        try:
            async with first, second:
                await setup_middleware(middleware)
                closing = asyncio.ensure_future(first.close())
                await asyncio.wait_for(entered.wait(), timeout=2)

                await setup_middleware(
                    PersistenceMiddleware(backend=_RecordingBackend(), bot=second)
                )
                release.set()
                await closing

                assert not middleware._manager._closed and backend.opened == 2
        finally:
            release.set()

    async def test_a_close_cut_off_before_the_bot_closed_does_not_reopen(self):
        """A close cancelled before discord.py's own close began, as the
        program's teardown cancels one: the bot still read as running, so the
        close reopened persistence, and a reopened SQLite connection kept the
        process from exiting."""

        class _PoolBot(commands.Bot):
            async def close(self):
                await asyncio.sleep(60)
                await super().close()

        backend = _RecordingBackend()
        bot = _real_bot(_PoolBot)
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        await setup_middleware(middleware)
        closing = asyncio.ensure_future(bot.close())
        await asyncio.sleep(0.01)

        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing

        assert middleware._manager._closed
        assert backend.opened == 1

    async def test_a_restart_after_the_bot_closed_again_leaves_persistence_closed(self):
        """A SIGTERM while a restart's setup_hook loaded cogs closed the bot,
        and the setup_middleware() after it reopened the backends with nothing
        left to close them: a SQLite bot hung until it was killed."""
        backend = _RecordingBackend()
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        async with bot:
            await setup_middleware(middleware)
            await bot.close()
            bot.clear()
            await bot.close()

            await setup_middleware(middleware)

            assert middleware._manager._closed
            assert backend.opened == 1

    async def test_a_restart_during_a_close_already_running_leaves_persistence_closed(self):
        """A shutdown during a restart, in a bot whose close() closes a pool of
        its own first: setup_middleware() reopened persistence under it, and
        the close then skipped it as belonging to the restart."""

        class _PoolBot(commands.Bot):
            async def close(self):
                await asyncio.sleep(0.05)
                await super().close()

        backend = _RecordingBackend()
        bot = _real_bot(_PoolBot)
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        async with bot:
            await setup_middleware(middleware)
            await bot.close()
            bot.clear()
            shutdown = asyncio.ensure_future(bot.close())
            await asyncio.sleep(0.01)

            await setup_middleware(middleware)
            await shutdown

            assert middleware._manager._closed and backend.closed
            assert backend.opened == 1

    async def test_a_backend_close_that_never_returns_does_not_hold_the_bot(
        self, monkeypatch, caplog
    ):
        # The backend's close runs inside the bot's close, so one that never
        # returned kept the bot from exiting.
        import cascadeui.persistence.manager as manager_module

        monkeypatch.setattr(manager_module, "_BACKEND_CLOSE_SECONDS", 0.05)
        stuck = asyncio.Event()

        class _HungClose(_RecordingBackend):
            async def close(self):
                await stuck.wait()

        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=_HungClose(), bot=bot)
        try:
            async with bot:
                await setup_middleware(middleware)
                closing = asyncio.create_task(bot.close())
                done, _ = await asyncio.wait({closing}, timeout=2)
                assert closing in done
        finally:
            stuck.set()

        assert middleware._manager._closed
        assert any("_HungClose" in m and "timed out" in m for m in _warnings(caplog))

    async def test_a_close_cut_off_before_it_finished_is_reopened(self):
        # _closed is set only at the end of a close; one cancelled part way,
        # with the middleware closed and a backend half shut, still reopens.
        closing_backend = asyncio.Event()

        class _Hangs(_RecordingBackend):
            async def close(self):
                closing_backend.set()
                await asyncio.sleep(60)

        backend = _Hangs()
        middleware = PersistenceMiddleware(backend=backend)
        await setup_middleware(middleware)
        manager = middleware._manager
        closing = asyncio.create_task(manager.close())
        await asyncio.wait_for(closing_backend.wait(), 2)
        closing.cancel()
        await asyncio.gather(closing, return_exceptions=True)
        assert middleware._closed and not manager._closed

        await setup_middleware(middleware)
        assert backend.opened == 2
        assert not middleware._closed

    async def test_a_cancelled_close_is_not_swallowed_while_it_waits_on_a_task(self):
        # Waiting on a task it cancelled, close() took a cancel of its own
        # caller as that task's and finished as if nothing had happened.
        middleware = PersistenceMiddleware(backend=InMemoryBackend())
        await setup_middleware(middleware)
        manager = middleware._manager

        async def slow_to_stop():
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                await asyncio.sleep(0.2)

        restore = asyncio.create_task(slow_to_stop())
        manager._post_ready_restore_tasks.add(restore)
        await asyncio.sleep(0)
        closing = asyncio.create_task(manager.close())
        await asyncio.sleep(0.05)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing

    def test_a_bot_run_twice_through_asyncio_run_keeps_saving(self, tmp_path):
        # Each asyncio.run is a new loop, and a lock a waiter touched in the
        # first refuses the second.
        from cascadeui.persistence import SQLiteBackend

        backend = SQLiteBackend(str(tmp_path / "loops.db"))
        middleware = PersistenceMiddleware(backend=backend)
        _slots_module._PERSISTENT_SLOTS.add("prefs")

        async def walk():
            await asyncio.sleep(0.01)

        async def run(theme):
            await setup_middleware(middleware)
            manager = middleware._manager
            await _change_slot(middleware, "prefs", {"theme": theme})
            # Every lock waits once in each loop.
            await asyncio.gather(
                middleware._flush_all(),
                middleware._flush_all(),
                backend.kv_write("ns", "a", theme.encode()),
                backend.kv_write("ns", "b", theme.encode()),
                manager._serialized_walk("first", walk),
                manager._serialized_walk("second", walk),
            )
            await asyncio.gather(manager.close(), manager.close())

        asyncio.run(run("dark"))
        asyncio.run(run("light"))

        async def read():
            reader = SQLiteBackend(str(tmp_path / "loops.db"))
            await reader.initialize()
            try:
                rows = whole_slot_rows(await reader.row_select(TABLE_APPLICATION_SLOTS))
                return [json.loads(row["payload"]) for row in rows], await reader.kv_read("ns", "b")
            finally:
                await reader.close()

        assert asyncio.run(read()) == ([{"theme": "light"}], b"light")

    async def test_initializing_again_wraps_the_close_once(self):
        # setup_middleware always re-runs initialize(); a second wrap would
        # close persistence twice over a close that already closed it.
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=InMemoryBackend(), bot=bot)
        await setup_middleware(middleware)
        wrapped = bot.close
        await setup_middleware(middleware)
        assert bot.close is wrapped

    @pytest.mark.skipif(
        importlib.util.find_spec("aiosqlite") is None, reason="aiosqlite not installed"
    )
    async def test_a_bot_process_on_sqlite_exits_and_keeps_its_writes(self, tmp_path):
        # SQLite runs on a worker thread that holds the interpreter open
        # until the backend closes, so the process not exiting is the
        # failure this measures, and the timeout is what reports it.
        db = tmp_path / "shutdown.db"
        script = (
            "import asyncio, sys\n"
            "import discord\n"
            "from discord.ext import commands\n"
            "from cascadeui import PersistenceMiddleware, SQLiteBackend, access_slot,"
            " cascade_reducer, get_store, setup_middleware\n"
            "@cascade_reducer('WRITE')\n"
            "async def write(action, state):\n"
            "    access_slot(state, 'probe', 'k', persistent=True)['value'] = 42\n"
            "    return state\n"
            "async def main():\n"
            "    bot = commands.Bot(command_prefix='!', intents=discord.Intents.none())\n"
            "    async with bot:\n"
            "        backend = SQLiteBackend(sys.argv[1])\n"
            "        await setup_middleware(PersistenceMiddleware(backend=backend, bot=bot))\n"
            "        await get_store().dispatch('WRITE', {})\n"
            "asyncio.run(main())\n"
        )
        subprocess.run(
            [sys.executable, "-c", script, str(db)], check=True, timeout=60, capture_output=True
        )

        from cascadeui.persistence import SQLiteBackend

        backend = SQLiteBackend(str(db))
        await backend.initialize()
        try:
            rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        finally:
            await backend.close()
        assert [json.loads(row["payload"]) for row in rows] == [{"k": {"value": 42}}]

    @pytest.mark.skipif(
        importlib.util.find_spec("aiosqlite") is None, reason="aiosqlite not installed"
    )
    async def test_a_close_from_another_task_finishes_before_the_process_exits(self, tmp_path):
        # A shutdown command closes the bot from its own task. The task that
        # owns ``async with bot`` returns as soon as the bot has closed, and
        # asyncio.run then cancels the command task mid-way through closing
        # persistence.
        db = tmp_path / "command.db"
        script = (
            "import asyncio, sys\n"
            "import discord\n"
            "from discord.ext import commands\n"
            "from cascadeui import PersistenceMiddleware, SQLiteBackend, access_slot,"
            " cascade_reducer, get_store, setup_middleware\n"
            "@cascade_reducer('WRITE')\n"
            "async def write(action, state):\n"
            "    access_slot(state, 'probe', 'k', persistent=True)['value'] = 42\n"
            "    return state\n"
            "async def main():\n"
            "    bot = commands.Bot(command_prefix='!', intents=discord.Intents.none())\n"
            "    async with bot:\n"
            "        backend = SQLiteBackend(sys.argv[1])\n"
            "        await setup_middleware(PersistenceMiddleware(backend=backend, bot=bot))\n"
            "        await get_store().dispatch('WRITE', {})\n"
            "        asyncio.get_running_loop().call_later(\n"
            "            0.05, lambda: asyncio.ensure_future(bot.close())\n"
            "        )\n"
            "        while not bot.is_closed():\n"
            "            await asyncio.sleep(0.01)\n"
            "asyncio.run(main())\n"
        )
        subprocess.run(
            [sys.executable, "-c", script, str(db)], check=True, timeout=60, capture_output=True
        )

        from cascadeui.persistence import SQLiteBackend

        backend = SQLiteBackend(str(db))
        await backend.initialize()
        try:
            rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        finally:
            await backend.close()
        assert [json.loads(row["payload"]) for row in rows] == [{"k": {"value": 42}}]

    @pytest.mark.skipif(
        importlib.util.find_spec("aiosqlite") is None, reason="aiosqlite not installed"
    )
    async def test_a_bot_process_restarted_in_place_on_sqlite_saves_and_exits(self, tmp_path):
        # The second run reconnects SQLite through setup_middleware(), and its
        # close must release the new worker thread too.
        db = tmp_path / "restart.db"
        script = (
            "import asyncio, sys\n"
            "import discord\n"
            "from discord.ext import commands\n"
            "from cascadeui import PersistenceMiddleware, SQLiteBackend, access_slot,"
            " cascade_reducer, get_store, setup_middleware\n"
            "@cascade_reducer('WRITE')\n"
            "async def write(action, state):\n"
            "    access_slot(state, 'probe', 'k', persistent=True)['value'] = action['payload']['v']\n"
            "    return state\n"
            "async def main():\n"
            "    bot = commands.Bot(command_prefix='!', intents=discord.Intents.none())\n"
            "    middleware = PersistenceMiddleware(backend=SQLiteBackend(sys.argv[1]), bot=bot)\n"
            "    async with bot:\n"
            "        await setup_middleware(middleware)\n"
            "        await get_store().dispatch('WRITE', {'v': 1})\n"
            "    bot.clear()\n"
            "    async with bot:\n"
            "        await setup_middleware(middleware)\n"
            "        await get_store().dispatch('WRITE', {'v': 2})\n"
            "asyncio.run(main())\n"
        )
        subprocess.run(
            [sys.executable, "-c", script, str(db)], check=True, timeout=60, capture_output=True
        )

        from cascadeui.persistence import SQLiteBackend

        backend = SQLiteBackend(str(db))
        await backend.initialize()
        try:
            rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        finally:
            await backend.close()
        assert [json.loads(row["payload"]) for row in rows] == [{"k": {"value": 2}}]


class TestPersistenceClosesOnSigterm:
    """systemd, ``docker stop``, and process managers stop a bot with SIGTERM,
    which discord.py leaves at its default: the process died at once, with
    the batched writes, and persistence never closed."""

    @staticmethod
    def _signals(monkeypatch, disposition=signal.SIG_DFL, supported=True):
        """Record the SIGTERM handler instead of installing it on the process."""
        state = SimpleNamespace(disposition=disposition, handler=None, removed=False, raised=[])
        getsignal = signal.getsignal
        monkeypatch.setattr(
            signal,
            "getsignal",
            lambda sig: state.disposition if sig == signal.SIGTERM else getsignal(sig),
        )
        monkeypatch.setattr(signal, "raise_signal", state.raised.append)

        def add_signal_handler(sig, callback, *args):
            if not supported:
                raise NotImplementedError
            assert sig == signal.SIGTERM
            state.handler = callback
            state.disposition = "installed"

        def remove_signal_handler(sig):
            assert sig == signal.SIGTERM
            state.removed = True
            state.disposition = signal.SIG_DFL
            return True

        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "add_signal_handler", add_signal_handler)
        monkeypatch.setattr(loop, "remove_signal_handler", remove_signal_handler)
        return state

    async def test_sigterm_closes_the_bot_and_writes_what_was_batched(self, monkeypatch):
        signals = self._signals(monkeypatch)
        backend = _RecordingBackend()
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        await setup_middleware(middleware)
        await _route_batched_write(middleware)

        signals.handler()
        await middleware._sigterm_close

        assert bot.is_closed()
        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        assert [json.loads(row["payload"]) for row in rows] == [{"theme": "dark"}]
        assert backend.closed

    async def test_the_first_sigterm_puts_the_default_back(self, monkeypatch):
        """The handler stayed for the loop's life, so a program running other
        work beside the bot no longer ended on SIGTERM at all."""
        signals = self._signals(monkeypatch)
        middleware = PersistenceMiddleware(backend=InMemoryBackend(), bot=_real_bot())
        await setup_middleware(middleware)

        signals.handler()

        assert signals.removed
        assert signals.disposition is signal.SIG_DFL
        await middleware._sigterm_close

    async def test_a_handler_the_application_set_first_keeps_sigterm(self, monkeypatch):
        signals = self._signals(monkeypatch, disposition=lambda *args: None)

        await setup_middleware(PersistenceMiddleware(backend=InMemoryBackend(), bot=_real_bot()))

        assert signals.handler is None

    async def test_a_handler_the_application_sets_later_takes_over(self, monkeypatch):
        """asyncio still calls its own handler after signal.signal() replaces
        the process's, so both would run."""
        signals = self._signals(monkeypatch)
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=InMemoryBackend(), bot=bot)
        await setup_middleware(middleware)

        signals.disposition = lambda *args: None
        signals.handler()

        assert middleware._sigterm_close is None
        assert not bot.is_closed()
        await bot.close()

    async def test_a_loop_without_signal_handling_installs_nothing(self, monkeypatch):
        """Windows, or a loop not on the main thread."""
        signals = self._signals(monkeypatch, supported=False)
        middleware = PersistenceMiddleware(backend=InMemoryBackend(), bot=_real_bot())

        await setup_middleware(middleware)

        assert signals.handler is None
        assert middleware._sigterm_disposition is None

    async def test_without_a_bot_sigterm_is_left_alone(self, monkeypatch):
        """With no bot to close, the caller closes persistence."""
        signals = self._signals(monkeypatch)

        await setup_middleware(PersistenceMiddleware(backend=InMemoryBackend()))

        assert signals.handler is None

    _SCRIPT = (
        "import asyncio, os, signal, sys\n"
        "import discord\n"
        "from discord.ext import commands\n"
        "from cascadeui import PersistenceMiddleware, SQLiteBackend, access_slot,"
        " cascade_reducer, get_store, setup_middleware\n"
        "@cascade_reducer('WRITE')\n"
        "async def write(action, state):\n"
        "    access_slot(state, 'probe', 'k', persistent=True)['value'] = action['payload']['v']\n"
        "    return state\n"
        # connect() stands in for the gateway, as start() runs it: the main
        # task sits in it until the bot closes.
        "class Bot(commands.Bot):\n"
        "    async def connect(self, *, reconnect=True):\n"
        "        while not self.is_closed():\n"
        "            await asyncio.sleep(0.01)\n"
        "bot = Bot(command_prefix='!', intents=discord.Intents.none())\n"
        "middleware = PersistenceMiddleware(backend=SQLiteBackend(sys.argv[1]), bot=bot)\n"
        "async def run(v, stop):\n"
        "    async with bot:\n"
        "        await setup_middleware(middleware)\n"
        "        await get_store().dispatch('WRITE', {'v': v})\n"
        "        if stop:\n"
        "            asyncio.get_running_loop().call_later(\n"
        "                0.05, os.kill, os.getpid(), signal.SIGTERM\n"
        "            )\n"
        "            await bot.connect()\n"
    )

    @staticmethod
    async def _saved(db):
        from cascadeui.persistence import SQLiteBackend

        backend = SQLiteBackend(str(db))
        await backend.initialize()
        try:
            rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        finally:
            await backend.close()
        return [json.loads(row["payload"]) for row in rows]

    @pytest.mark.skipif(sys.platform == "win32", reason="an event loop cannot handle SIGTERM")
    @pytest.mark.skipif(
        importlib.util.find_spec("aiosqlite") is None, reason="aiosqlite not installed"
    )
    async def test_a_bot_process_stopped_with_sigterm_keeps_its_writes(self, tmp_path):
        # The process dying of the signal is the failure: check=True reports it.
        db = tmp_path / "sigterm.db"
        script = self._SCRIPT + "asyncio.run(run(42, True))\n"
        result = subprocess.run(
            [sys.executable, "-c", script, str(db)], timeout=60, capture_output=True, text=True
        )

        assert result.returncode == 0, result.stderr
        assert "Traceback" not in result.stderr, result.stderr
        assert await self._saved(db) == [{"k": {"value": 42}}]

    @pytest.mark.skipif(sys.platform == "win32", reason="an event loop cannot handle SIGTERM")
    @pytest.mark.skipif(
        importlib.util.find_spec("aiosqlite") is None, reason="aiosqlite not installed"
    )
    async def test_a_bot_run_again_on_a_new_loop_still_closes_on_sigterm(self, tmp_path):
        # The first loop's handler goes when that loop closes, and the second
        # run finds the bot's close already wrapped.
        db = tmp_path / "sigterm_restart.db"
        script = (
            self._SCRIPT
            + "asyncio.run(run(1, False))\n"
            + "bot.clear()\n"
            + "asyncio.run(run(2, True))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(db)], timeout=60, capture_output=True, text=True
        )

        assert result.returncode == 0, result.stderr
        assert "Traceback" not in result.stderr, result.stderr
        assert await self._saved(db) == [{"k": {"value": 2}}]


@pytest.mark.skipif(importlib.util.find_spec("aiosqlite") is None, reason="aiosqlite not installed")
class TestPersistenceClosesWhenTheLoopEnds:
    """A program that ended without closing its bot (``await bot.start()``
    stopped by Ctrl+C, a bot never started, no bot) lost the writes still
    batched, silently, and on SQLite never exited: the backend's worker thread
    stayed alive. Persistence now closes when the event loop it opened on ends."""

    _SCRIPT = (
        "import asyncio, logging, os, sys, threading\n"
        "logging.basicConfig(level=logging.WARNING)\n"
        "import discord\n"
        "from discord.ext import commands\n"
        "from cascadeui import PersistenceMiddleware, SQLiteBackend, access_slot,"
        " cascade_reducer, get_store, setup_middleware\n"
        "@cascade_reducer('WRITE')\n"
        "async def write(action, state):\n"
        "    access_slot(state, 'probe', 'k', persistent=True)['value'] = action['payload']['v']\n"
        "    return state\n"
        # start() is login() then connect(): offline, login does nothing and
        # connect sits until the bot closes, as the gateway would.
        "class Bot(commands.Bot):\n"
        "    async def login(self, token):\n"
        "        pass\n"
        "    async def connect(self, *, reconnect=True):\n"
        "        while not self.is_closed():\n"
        "            await asyncio.sleep(0.01)\n"
        "db, shape = sys.argv[1], sys.argv[2]\n"
        "bot = None if shape == 'no_bot' else Bot(command_prefix='!', intents=discord.Intents.none())\n"
        "middleware = PersistenceMiddleware(backend=SQLiteBackend(db), bot=bot)\n"
        "async def main(v, setup=True):\n"
        "    if setup:\n"
        "        await setup_middleware(middleware)\n"
        "    await get_store().dispatch('WRITE', {'v': v})\n"
        "    if shape == 'start_cancelled':\n"
        "        task = asyncio.current_task()\n"
        "        asyncio.get_running_loop().call_later(0.3, task.cancel)\n"
        "        await bot.start('token')\n"
        "def ended():\n"
        "    # The hang is the failure to name: a non-daemon thread outliving the program.\n"
        "    # A closed worker can still be leaving its loop as asyncio.run returns,\n"
        "    # so each one gets a moment to end before it counts as a hang.\n"
        "    others = [t for t in threading.enumerate()\n"
        "              if t is not threading.main_thread() and not t.daemon]\n"
        "    for t in others:\n"
        "        t.join(10)\n"
        "    alive = [t.name for t in others if t.is_alive()]\n"
        "    if alive:\n"
        "        print('still running:', alive, file=sys.stderr, flush=True)\n"
        "        os._exit(3)\n"
    )

    def _run(self, db, shape, tail):
        try:
            return subprocess.run(
                [sys.executable, "-c", self._SCRIPT + tail + "ended()\n", str(db), shape],
                timeout=60,
                capture_output=True,
                text=True,
            )
        except subprocess.TimeoutExpired as hung:
            # A hang inside asyncio.run never reaches ended(); show what it logged.
            pytest.fail(f"the program did not end within 60 s; stderr:\n{hung.stderr}")

    @pytest.mark.parametrize("shape", ["start_cancelled", "never_started", "no_bot"])
    async def test_a_program_ending_with_persistence_open_keeps_its_writes_and_exits(
        self, tmp_path, shape
    ):
        db = tmp_path / f"{shape}.db"
        tail = (
            "try:\n" "    asyncio.run(main(42))\n" "except asyncio.CancelledError:\n" "    pass\n"
        )

        result = self._run(db, shape, tail)

        assert result.returncode == 0, result.stderr
        assert "Traceback" not in result.stderr, result.stderr
        assert await TestPersistenceClosesOnSigterm._saved(db) == [{"k": {"value": 42}}]

    async def test_a_second_loop_set_up_again_keeps_its_writes(self, tmp_path):
        db = tmp_path / "second_setup.db"
        tail = "asyncio.run(main(1))\nasyncio.run(main(2))\n"

        result = self._run(db, "never_started", tail)

        assert result.returncode == 0, result.stderr
        assert await TestPersistenceClosesOnSigterm._saved(db) == [{"k": {"value": 2}}]

    @pytest.mark.parametrize("length", ["short", "long"])
    async def test_a_second_loop_not_set_up_again_keeps_its_writes(self, tmp_path, length):
        """A second asyncio.run() using persistence set up on the first wrote its
        changes before the loop-end close; after it, they were held with a warning
        and lost at exit. The first change on the new loop reopens persistence
        there, and a run that ends at once still writes it."""
        db = tmp_path / f"second_no_setup_{length}.db"
        second = "main(2, setup=False)" if length == "short" else "long_run(2)"
        tail = (
            "async def long_run(v):\n"
            "    await main(v, setup=False)\n"
            "    await asyncio.sleep(2.5)\n"
            f"asyncio.run(main(1))\nasyncio.run({second})\n"
        )

        result = self._run(db, "never_started", tail)

        assert result.returncode == 0, result.stderr
        assert "Persistence is closed" not in result.stderr, result.stderr
        assert "Traceback" not in result.stderr, result.stderr
        assert "was destroyed" not in result.stderr, result.stderr
        assert await TestPersistenceClosesOnSigterm._saved(db) == [{"k": {"value": 2}}]

    async def test_persistence_closed_on_purpose_stays_closed_on_a_second_loop(self, tmp_path):
        """Only a close the loop's end made reopens by itself: one the caller made
        holds the change, with the warning, until setup_middleware() reopens it."""
        db = tmp_path / "second_after_close.db"
        tail = (
            "async def closing(v):\n"
            "    await main(v)\n"
            "    await get_store().persistence_manager.close()\n"
            "asyncio.run(closing(1))\nasyncio.run(main(2, setup=False))\n"
        )

        result = self._run(db, "never_started", tail)

        assert result.returncode == 0, result.stderr
        assert "Persistence is closed" in result.stderr and "setup_middleware()" in result.stderr
        assert await TestPersistenceClosesOnSigterm._saved(db) == [{"k": {"value": 1}}]

    async def test_a_change_made_as_the_second_loop_ends_is_written_and_the_program_exits(
        self, tmp_path
    ):
        """A change from a task's ``finally`` during asyncio.run's cancel sweep
        started the reopen after the sweep listed its tasks: the loop closed with
        it half done, the change was lost, and SQLite's worker thread kept the
        process from exiting."""
        db = tmp_path / "second_teardown.db"
        tail = (
            "async def teardown(v):\n"
            "    async def waiter():\n"
            "        try:\n"
            "            await asyncio.sleep(3600)\n"
            "        finally:\n"
            "            await get_store().dispatch('WRITE', {'v': v})\n"
            "    asyncio.get_running_loop().create_task(waiter())\n"
            "    await asyncio.sleep(0)\n"
            "asyncio.run(main(1))\nasyncio.run(teardown(2))\n"
        )

        result = self._run(db, "never_started", tail)

        assert result.returncode == 0, result.stderr
        assert "Traceback" not in result.stderr, result.stderr
        assert await TestPersistenceClosesOnSigterm._saved(db) == [{"k": {"value": 2}}]

    async def test_a_close_right_after_a_change_on_a_second_loop_writes_it_and_stays_closed(
        self, tmp_path
    ):
        """The change's reopen was still waiting when the close returned at once
        (persistence read as closed), and then opened persistence the caller had
        just closed. The close waits for it, writes the change, and closes."""
        db = tmp_path / "second_close_after_change.db"
        tail = (
            "async def change_then_close(v):\n"
            "    await main(v, setup=False)\n"
            "    manager = get_store().persistence_manager\n"
            "    await manager.close()\n"
            "    await asyncio.sleep(0.3)\n"
            "    assert manager._closed, 'reopened after the close'\n"
            "    await get_store().dispatch('WRITE', {'v': v + 1})\n"
            "asyncio.run(main(1))\nasyncio.run(change_then_close(2))\n"
        )

        result = self._run(db, "never_started", tail)

        assert result.returncode == 0, result.stderr
        assert "Traceback" not in result.stderr, result.stderr
        assert "Persistence is closed" in result.stderr
        assert await TestPersistenceClosesOnSigterm._saved(db) == [{"k": {"value": 2}}]

    async def test_a_close_on_a_second_loop_before_any_change_keeps_persistence_closed(
        self, tmp_path
    ):
        """A close asked while persistence was already closed did nothing, so the
        next change reopened what the caller closed."""
        db = tmp_path / "second_close_first.db"
        tail = (
            "async def close_then_change(v):\n"
            "    await get_store().persistence_manager.close()\n"
            "    await main(v, setup=False)\n"
            "    await asyncio.sleep(0.3)\n"
            "asyncio.run(main(1))\nasyncio.run(close_then_change(2))\n"
        )

        result = self._run(db, "never_started", tail)

        assert result.returncode == 0, result.stderr
        assert "Persistence is closed" in result.stderr
        assert await TestPersistenceClosesOnSigterm._saved(db) == [{"k": {"value": 1}}]

    async def test_a_reopen_that_failed_is_not_tried_again_on_a_later_loop(self, tmp_path):
        """A reopen that failed holds changes for setup_middleware(), as its warning
        says: trying again on every later loop would repeat the failure, and its
        warning, each run."""
        db = tmp_path / "second_reopen_failed.db"
        tail = (
            "attempts = []\n"
            "async def refusing(v):\n"
            "    manager = get_store().persistence_manager\n"
            "    async def refuse():\n"
            "        attempts.append(v)\n"
            "        raise OSError('the disk is gone')\n"
            "    manager.initialize_backends = refuse\n"
            "    await main(v, setup=False)\n"
            "    await asyncio.sleep(0.3)\n"
            "asyncio.run(main(1))\nasyncio.run(refusing(2))\nasyncio.run(refusing(3))\n"
            "print('attempts:', attempts, file=sys.stderr)\n"
        )

        result = self._run(db, "never_started", tail)

        assert result.returncode == 0, result.stderr
        assert "could not reopen" in result.stderr
        assert "attempts: [2]" in result.stderr, result.stderr
        assert await TestPersistenceClosesOnSigterm._saved(db) == [{"k": {"value": 1}}]

    def test_persistence_stays_open_through_a_collection_while_the_loop_runs(self):
        """A loop-end hook nothing references is collected while the loop runs,
        which closed persistence early."""
        import gc

        async def main():
            middleware = PersistenceMiddleware(backend=InMemoryBackend())
            await setup_middleware(middleware)
            gc.collect()
            # A collected hook's close is scheduled, and takes a few turns to land.
            await asyncio.sleep(0.3)
            return middleware._manager._closed

        assert asyncio.run(main()) is False


class TestPersistenceAndTheBotsConnect:
    """``connect()`` waits for a close another task started, so persistence
    has closed by the time the program moves on to ending, and it never
    reopens persistence: a bot discord.py closed cannot connect again (see
    ``TestWhenDiscordPyClosesTheBot``)."""

    class _OfflineBot(commands.Bot):
        """A bot whose connect() stands in for the gateway: it returns once the bot closes."""

        async def connect(self, *, reconnect=True):
            while not self.is_closed():
                await asyncio.sleep(0.005)

    async def test_connect_returns_after_a_close_from_another_task_finishes(self):
        """The program ends when connect() returns, and asyncio.run then cut
        off the close still running in the other task: a SQLite worker thread
        outlived the loop and printed a traceback on every such stop."""

        class _SlowClose(_RecordingBackend):
            async def close(self):
                await asyncio.sleep(0.2)
                await super().close()

        backend = _SlowClose()
        bot = _real_bot(self._OfflineBot)
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        async with bot:
            await setup_middleware(middleware)
            asyncio.get_running_loop().call_later(0.02, lambda: asyncio.ensure_future(bot.close()))
            await bot.connect()
            assert backend.closed

    async def test_sigterm_is_not_handled_while_the_backends_open(self, monkeypatch):
        """A close while the backends were opening found nothing to close, and
        the backend then opened with nothing left to close it: the process hung
        until the process manager killed it."""
        signals = TestPersistenceClosesOnSigterm._signals(monkeypatch)
        seen = []

        class _Opening(_RecordingBackend):
            async def initialize(self):
                seen.append(signals.handler)
                await super().initialize()

        await setup_middleware(PersistenceMiddleware(backend=_Opening(), bot=_real_bot()))

        assert seen == [None]
        assert signals.handler is not None

    async def test_a_connect_after_the_bot_closed_leaves_persistence_closed(self):
        """A SIGTERM while setup_hook ran closed the bot and persistence, then
        start() reached connect(), which reopened the backends with nothing
        left to close them: a SQLite bot hung until it was killed."""
        backend = _RecordingBackend()
        bot = _real_bot(self._OfflineBot)
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        async with bot:
            await setup_middleware(middleware)
            await bot.close()

            await bot.connect()

            assert middleware._manager._closed
            assert backend.opened == 1

    async def test_connecting_a_bot_discord_py_closed_leaves_persistence_closed(
        self, monkeypatch, caplog
    ):
        """A retry loop calling clear() and connect() after discord.py closed
        the bot reopened persistence and tried to restore each stored panel
        through the closed client, logging an error for each, before
        discord.py's connect() failed."""
        tried = _refuse_network(monkeypatch)
        backend = _RecordingBackend()
        bot = _real_bot()
        async with bot:
            await _log_in_offline(bot, monkeypatch)
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=bot))
            panel = TestARestartReleasesTheViewsLeftBehind._Panel(
                interaction=make_interaction(user_id=1, guild_id=9), persistence_key="p"
            )
            await TestARestartReleasesTheViewsLeftBehind._sent(panel, bot, 222)
            _gateway_closes_with(monkeypatch, 4004)
            with pytest.raises(discord.ConnectionClosed):
                await bot.connect()
            assert panel.is_finished() and backend.closed
            bot.clear()

            with caplog.at_level("WARNING", logger="cascadeui"):
                with pytest.raises(Exception):
                    await bot.connect()

            assert backend.opened == 1 and backend.closed
            assert [r.getMessage() for r in caplog.records if r.name.startswith("cascadeui")] == []
        assert tried == []

    async def test_a_change_held_since_the_sigterm_is_written_before_the_end(self, monkeypatch):
        signals = TestPersistenceClosesOnSigterm._signals(monkeypatch)
        backend = _RecordingBackend()
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        async with bot:
            await setup_middleware(middleware)
            signals.handler()
            await middleware._sigterm_close
            await _route_batched_write(middleware)
            bot.clear()

            await setup_middleware(middleware)

            assert signals.raised == [signal.SIGTERM]
            assert middleware._manager._closed
        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        assert [json.loads(row["payload"]) for row in rows] == [{"theme": "dark"}]

    async def test_a_restart_after_sigterm_is_left_to_a_handler_the_application_installed(
        self, monkeypatch
    ):
        signals = TestPersistenceClosesOnSigterm._signals(monkeypatch)
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=_RecordingBackend(), bot=bot)
        async with bot:
            await setup_middleware(middleware)
            signals.handler()
            await middleware._sigterm_close
            signals.disposition = lambda *args: None
            bot.clear()

            await setup_middleware(middleware)

            assert signals.raised == []
            assert not middleware._manager._closed

    async def test_a_restart_does_not_wait_on_a_close_that_waits_for_ready(self):
        """A shutdown during a restart's setup_hook, in a bot whose close()
        waits for READY first (a goodbye message): the reopen waited for that
        close, and READY comes only after setup_hook returns, so the restart
        hung until the process was killed."""

        class _Goodbye(self._OfflineBot):
            async def close(self):
                await self.wait_until_ready()
                await super().close()

            async def connect(self, *, reconnect=True):
                self._ready.set()
                await super().connect(reconnect=reconnect)

        backend = _RecordingBackend()
        bot = _real_bot(_Goodbye)
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        async with bot:
            await setup_middleware(middleware)
            first = asyncio.ensure_future(bot.connect())
            await asyncio.sleep(0.02)
            await bot.close()
            await first
            bot.clear()
            shutdown = asyncio.ensure_future(bot.close())
            await asyncio.sleep(0)
            try:
                await asyncio.wait_for(setup_middleware(middleware), timeout=3)
                await asyncio.wait_for(bot.connect(), timeout=3)
                await shutdown
            finally:
                # A hung restart fails here instead of hanging the teardown too.
                bot._ready.set()

            assert bot.is_closed()
            assert middleware._manager._closed and backend.opened == 1

    async def test_a_sigterm_after_the_bot_closed_ends_the_program(self, monkeypatch):
        """With the bot closed there is nothing for the handler to close, so a
        program still running other work swallowed the SIGTERM."""
        signals = TestPersistenceClosesOnSigterm._signals(monkeypatch)
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=_RecordingBackend(), bot=bot)
        await setup_middleware(middleware)
        await bot.close()

        signals.handler()

        assert signals.removed and signals.raised == [signal.SIGTERM]
        assert middleware._sigterm_close is None

    async def test_a_sigterm_during_a_close_already_running_lets_it_write(self, monkeypatch):
        """is_closed() is true from the start of a close, so a SIGTERM during a
        shutdown command's close ended the process before the batch was
        written. Joined by calling close() again, it ran the bot's own close()
        override a second time."""
        signals = TestPersistenceClosesOnSigterm._signals(monkeypatch)
        release = asyncio.Event()
        entered = []

        class _PoolBot(commands.Bot):
            async def close(self):
                entered.append(1)
                await super().close()
                await release.wait()

        backend = _RecordingBackend()
        bot = _real_bot(_PoolBot)
        middleware = PersistenceMiddleware(backend=backend, bot=bot)
        await setup_middleware(middleware)
        await _route_batched_write(middleware)
        closing = asyncio.ensure_future(bot.close())
        try:
            await _until(bot.is_closed)

            signals.handler()
            release.set()
            await closing
            await middleware._sigterm_close
        finally:
            release.set()

        assert signals.raised == []
        assert entered == [1]
        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        assert [json.loads(row["payload"]) for row in rows] == [{"theme": "dark"}]

    async def test_the_bots_close_leaves_a_handler_the_application_installed(self, monkeypatch):
        """asyncio gives every handler it installs the same process
        disposition, so removing the library's at close removed the application's."""
        signals = TestPersistenceClosesOnSigterm._signals(monkeypatch)
        bot = _real_bot()
        await setup_middleware(PersistenceMiddleware(backend=_RecordingBackend(), bot=bot))

        def application(*args):
            pass

        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, application)
        await bot.close()

        assert not signals.removed and signals.handler is application

    async def test_a_restart_after_a_normal_close_handles_sigterm_again(self, monkeypatch):
        signals = TestPersistenceClosesOnSigterm._signals(monkeypatch)
        bot = _real_bot()
        middleware = PersistenceMiddleware(backend=_RecordingBackend(), bot=bot)
        async with bot:
            await setup_middleware(middleware)
            await bot.close()
            bot.clear()

            await setup_middleware(middleware)

            assert signals.disposition == "installed"

    @pytest.mark.skipif(sys.platform == "win32", reason="an event loop cannot handle SIGTERM")
    @pytest.mark.skipif(
        importlib.util.find_spec("aiosqlite") is None, reason="aiosqlite not installed"
    )
    async def test_a_second_sigterm_ends_a_program_still_running_other_work(self, tmp_path):
        # The first SIGTERM closes the bot and writes the batch; the service
        # beside it keeps the program alive until the second.
        db = tmp_path / "second.db"
        script = TestPersistenceClosesOnSigterm._SCRIPT + (
            "async def both():\n"
            "    async def service():\n"
            "        while True:\n"
            "            await asyncio.sleep(0.05)\n"
            "    serving = asyncio.ensure_future(service())\n"
            "    await run(7, True)\n"
            "    os.kill(os.getpid(), signal.SIGTERM)\n"
            "    await serving\n"
            "asyncio.run(both())\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(db)], timeout=60, capture_output=True, text=True
        )

        assert result.returncode == -signal.SIGTERM, result.stderr
        assert await TestPersistenceClosesOnSigterm._saved(db) == [{"k": {"value": 7}}]

    @pytest.mark.skipif(sys.platform == "win32", reason="an event loop cannot handle SIGTERM")
    @pytest.mark.skipif(
        importlib.util.find_spec("aiosqlite") is None, reason="aiosqlite not installed"
    )
    async def test_a_sigterm_after_the_bot_closed_ends_a_program_still_running(self, tmp_path):
        # The bot closes on its own (a shutdown command) and the service beside
        # it runs on; the SIGTERM a process manager sends then has no bot to
        # close, and the handler still installed must not swallow it.
        db = tmp_path / "after_close.db"
        script = TestPersistenceClosesOnSigterm._SCRIPT + (
            "async def both():\n"
            "    async def service():\n"
            "        while True:\n"
            "            await asyncio.sleep(0.05)\n"
            "    serving = asyncio.ensure_future(service())\n"
            "    await run(3, False)\n"
            "    os.kill(os.getpid(), signal.SIGTERM)\n"
            "    await serving\n"
            "asyncio.run(both())\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(db)], timeout=20, capture_output=True, text=True
        )

        assert result.returncode == -signal.SIGTERM, result.stderr
        assert await TestPersistenceClosesOnSigterm._saved(db) == [{"k": {"value": 3}}]

    @pytest.mark.skipif(sys.platform == "win32", reason="an event loop cannot handle SIGTERM")
    @pytest.mark.skipif(
        importlib.util.find_spec("aiosqlite") is None, reason="aiosqlite not installed"
    )
    async def test_a_program_that_starts_the_bot_again_after_sigterm_ends(self, tmp_path):
        # A retry loop around the bot starts it again after the SIGTERM close;
        # the change made in between is held, and written before the end.
        db = tmp_path / "restart.db"
        script = TestPersistenceClosesOnSigterm._SCRIPT + (
            "async def retry():\n"
            "    await run(5, True)\n"
            "    await get_store().dispatch('WRITE', {'v': 6})\n"
            "    bot.clear()\n"
            "    await run(7, False)\n"
            "    print('still running')\n"
            "asyncio.run(retry())\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(db)], timeout=20, capture_output=True, text=True
        )

        assert result.returncode == -signal.SIGTERM, result.stderr
        assert "still running" not in result.stdout
        assert await TestPersistenceClosesOnSigterm._saved(db) == [{"k": {"value": 6}}]


# // ========================================( Views a restart leaves behind )======================================== // #


class TestWhenDiscordPyClosesTheBot:
    """A bot's views are released when it closes, and persistence reopens only
    for a new bot, because of three things discord.py does, checked here
    against discord.py itself: a gateway drop it can resume leaves the bot
    open, a close code it cannot recover from closes it, and a bot it has
    closed can neither connect nor log in again. A failure here means
    discord.py changed one of them, and the release at close and the restore
    in a new bot's ``setup_hook`` need another look."""

    @pytest.mark.parametrize("code", [1000, 1006, 4000, 4009])
    async def test_a_drop_it_resumes_leaves_the_bot_and_its_views_open(self, code, monkeypatch):
        tried = _refuse_network(monkeypatch)
        store = get_store()
        bot = _real_bot()
        seen = []
        async with bot:
            await _log_in_offline(bot, monkeypatch)
            view = RenderableLayoutView(interaction=make_interaction(user_id=1, guild_id=9))
            await TestARestartReleasesTheViewsLeftBehind._sent(view, bot, 111)
            _gateway_closes_with(
                monkeypatch,
                code,
                4004,
                on_connection=lambda: seen.append((bot.is_closed(), view.is_finished())),
            )

            with pytest.raises(discord.ConnectionClosed) as closed:
                await bot.connect()

            # The second connection is the reconnect after the drop. 4004
            # (authentication failed) then ends the run: the control.
            assert seen == [(False, False), (False, False)]
            assert closed.value.code == 4004
            assert bot.is_closed() and view.is_finished()
            assert view.id not in store._active_views
        assert tried == []

    async def test_a_bot_it_closed_cannot_connect_again(self, monkeypatch):
        """clear() resets the bot's state, not the HTTP session its close shut:
        discord.py 2.7 raises AttributeError on the missing session."""
        tried = _refuse_network(monkeypatch)
        bot = _real_bot()
        async with bot:
            await _log_in_offline(bot, monkeypatch)
            codes = _gateway_closes_with(monkeypatch)
            # The control: an open bot's connection reaches the gateway.
            with pytest.raises(_ReachedNetwork):
                await bot.connect()
            codes.append(4004)
            with pytest.raises(discord.ConnectionClosed):
                await bot.connect()
            assert bot.is_closed()
            bot.clear()

            with pytest.raises(Exception) as again:
                await bot.connect()

        assert len(tried) == 1, f"a closed bot reached the gateway again: {tried}"
        assert not isinstance(again.value, _ReachedNetwork)

    async def test_a_bot_it_closed_cannot_log_in_again(self, monkeypatch):
        """The login builds a session on the connector the close shut."""
        from discord.http import Route

        tried = _refuse_network(monkeypatch)
        bot = _real_bot()
        async with bot:
            await _log_in_offline(bot, monkeypatch)
            # The control: an open bot's request reaches Discord.
            with pytest.raises(_ReachedNetwork):
                await bot.http.request(Route("GET", "/users/@me"))
            await bot.close()
            bot.clear()

            with pytest.raises(Exception) as again:
                await bot.login("token")

        assert len(tried) == 1, f"a closed bot reached Discord again: {tried}"
        assert not isinstance(again.value, _ReachedNetwork)


class TestARestartReleasesTheViewsLeftBehind:
    """discord.py cannot log a closed bot in again, so a restart in the same
    process builds a new bot object. Every view the old bot left answered
    nothing, held its instance slot, and rendered through a closed client,
    and a persistent panel stayed dead until the process restarted."""

    class _Timed(RenderableLayoutView):
        instance_limit = 1
        instance_policy = "reject"
        timeout = 60

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.timed_out = False
            self.go = StatefulButton(label="Go", custom_id="go", callback=self._go)
            self.add_item(ActionRow(self.go))

        async def _go(self, interaction):
            await asyncio.sleep(0.01)

        async def on_timeout(self):
            self.timed_out = True
            await super().on_timeout()

    class _Panel(PersistentLayoutView):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.add_item(
                ActionRow(StatefulButton(label="Hit", custom_id="panel_hit", callback=self._hit))
            )

        async def _hit(self, interaction):
            pass

    class _SlowBindPanel(_Panel):
        bound: list = []
        reaches_discord = False
        raises_its_own = False

        async def on_bind(self, bot):
            type(self).bound.append(self.persistence_key)
            await asyncio.sleep(0.02)
            if type(self).raises_its_own and bot.is_closed():
                raise RuntimeError("the panel's own error")
            if type(self).reaches_discord and bot.is_closed():
                # As a bind that fetches through the bot does.
                await refused_by_closed_session()

    @staticmethod
    async def _sent(view, bot, message_id, *, stored=True):
        """Send the view through ``bot`` and store it there, as a real send does."""
        response = view.interaction.original_response.return_value
        response.id = message_id
        response.guild = MagicMock(id=9)
        if bot is not None:
            view.interaction.client = bot
        await view.send()
        if stored and bot is not None:
            bot._connection.store_view(view, message_id)
        return view

    @staticmethod
    async def _fetch(manager, row, removed, unreachable):
        message_id = int(row["message_id"])
        return (MagicMock(id=5), MagicMock(id=message_id, channel=MagicMock(id=5)))

    async def _boot_row(self, backend):
        """A row for panel ``p`` on message 222, as an earlier run left it."""
        await backend.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "p",
                "view_class": self._Panel._class_session_key(),
                "custom_id": None,
                "message_id": 222,
                "channel_id": 5,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": json.dumps({"persistence_key": "p"}),
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1,
                "updated_at": 1,
            },
            ["persistence_key"],
        )

    def _timed(self, user_id=1):
        return self._Timed(interaction=make_interaction(user_id=user_id, guild_id=9))

    def _panel(self, key="p"):
        return self._Panel(interaction=make_interaction(user_id=1, guild_id=9), persistence_key=key)

    @pytest.mark.parametrize("policy", ["reject", "replace"])
    async def test_the_same_view_opens_again_through_the_new_bot(self, policy, caplog):
        # Released only by the new bot's first send, after that send had
        # counted it: reject refused the reopen, and replace exited the old
        # view through the closed client.
        class _One(self._Timed):
            instance_policy = policy

        store = get_store()
        old, new = _real_bot(), _real_bot()
        async with old:
            left = await self._sent(
                _One(interaction=make_interaction(user_id=1, guild_id=9)), old, 111
            )
            message = left._message
        edits = message.edit.await_count
        with caplog.at_level("WARNING", logger="cascadeui"):
            async with new:
                again = await self._sent(
                    _One(interaction=make_interaction(user_id=1, guild_id=9)), new, 222
                )
                assert again._message is not None
                assert again.id in store.subscribers
        assert message.edit.await_count == edits
        message.delete.assert_not_awaited()
        assert not [r for r in caplog.records if r.name.startswith("cascadeui")]

    async def test_a_released_panels_row_still_waiting_to_be_written_is_not_announced_gone(self):
        """A reattach pass read a row this process had queued and not yet
        written as deleted by another hand: it announced the panel removed and
        dropped both mirrors, and the retried write then put the row back on
        disk, where nothing in the process named it until the next boot."""
        store = get_store()
        backend = InMemoryBackend()
        upsert_many = backend.row_upsert_many
        failing = [True]

        async def _registry_write_fails(table, rows, key_columns):
            if table == TABLE_PERSISTENT_VIEWS and failing[0]:
                raise RuntimeError("registry write failed")
            return await upsert_many(table, rows, key_columns)

        backend.row_upsert_many = _registry_write_fails
        middleware = PersistenceMiddleware(backend=backend)
        await setup_middleware(middleware)
        manager = store.persistence_manager
        old = _real_bot()
        async with old:
            await self._sent(
                self._Panel(interaction=make_interaction(), persistence_key="p"), old, 111
            )
        # The bot's close released the panel: nothing in the process holds "p".
        assert not store._holds_persistence_key("p")
        assert not await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "p"})

        async def _gone(row, removed, unreachable, unanswered=None):
            removed.append(row["persistence_key"])
            return None

        announced = []

        async def _on_pruned(action, state):
            announced.append(action["payload"]["keys"])

        manager._bot = MagicMock()
        manager._fetch_restore_message = _gone
        store.on("registry_pruned", _on_pruned)
        try:
            first = await manager.reattach()
            failing[0] = False
            await middleware._flush_all()
            second = await manager.reattach()
        finally:
            store.off("registry_pruned", _on_pruned)

        assert first["removed"] == []
        assert second["removed"] == ["p"]
        assert announced == [["p"]]

    async def test_a_released_views_timer_never_fires(self):
        # Left running after its bot closed, it froze the message through the
        # closed client.
        class _Short(self._Timed):
            timeout = 0.2

        old = _real_bot()
        async with old:
            left = await self._sent(
                _Short(interaction=make_interaction(user_id=1, guild_id=9)), old, 111
            )
        await asyncio.sleep(0.4)
        assert not left.timed_out
        assert left.id not in get_store().subscribers
        assert await left.refresh() == "closed"

    async def test_a_released_view_leaves_nothing_holding_it(self):
        # Its timer and its Continue-button arming stayed pending, each holding
        # the view until it fired, so every restart kept the views it released.
        class _Handoff(self._Timed):
            enable_undo = True
            auto_continue_button = True
            continue_warning_seconds = 899

        store = get_store()
        old = _real_bot()
        async with old:
            view = _Handoff(interaction=make_interaction(user_id=1, guild_id=9))
            response = view.interaction.original_response.return_value
            response.id = 111
            view.interaction.client = old
            await view.send(ephemeral=True)
            # As a real send does: discord.py starts the view's timer here.
            old._connection.store_view(view, 111)
            assert view.id in store._undo_enabled_views
            # The Continue-button arming waits on a loop timer, not a task.
            assert view.task_manager._timers.get(view.id)

        def holding(task):
            frame = task.get_coro().cr_frame
            return frame is not None and frame.f_locals.get("self") is view

        await asyncio.sleep(0)
        assert not [t for t in asyncio.all_tasks() if not t.done() and holding(t)]
        assert not view.task_manager._timers.get(view.id)
        assert view.id not in store._undo_enabled_views

    async def test_a_views_own_task_that_closes_the_bot_runs_on(self):
        # Cancelled with the rest of the view's tasks, it was cut off inside
        # the close it had started.
        old = _real_bot()
        after = []
        async with old:
            await setup_middleware(PersistenceMiddleware(backend=_RecordingBackend(), bot=old))
            view = await self._sent(self._timed(), old, 111)

            async def shut_down():
                await old.close()
                after.append("closed")

            task = view.create_task(shut_down())
            await until(task.done)
        assert after == ["closed"]

    async def test_code_waiting_on_a_view_ends_when_its_bot_closes(self):
        # Woken as by stop(), it went on as if the view had finished, and
        # replied through the closed bot.
        old = _real_bot()
        after = []
        async with old:
            view = await self._sent(self._timed(), old, 111)

            async def command():
                await view.wait()
                after.append("went on")

            waiting = asyncio.ensure_future(command())
            await asyncio.sleep(0)
        await until(waiting.done)
        assert waiting.cancelled()
        assert after == []

    async def test_a_closed_bots_views_leave_the_state_with_no_dispatch(self):
        # Their removal was replayed as VIEW_DESTROYED through every hook and
        # middleware when the next bot came up, inside its setup_hook, where a
        # hook waiting for the bot to be ready held the boot forever. A
        # process restart dispatches nothing for the old process's views.
        store = get_store()
        seen = []

        async def audit(action, state, next_fn):
            seen.append(action["type"])
            return await next_fn(action, state)

        store._add_middleware(audit)
        old, new = _real_bot(), _real_bot()
        async with old:
            left = await self._sent(self._timed(), old, 111)
            session_id = left.session_id
            seen.clear()
        assert left.id not in store.state["views"]
        assert left.id not in store._active_views
        assert session_id not in store.state["sessions"]
        async with new:
            await self._sent(self._timed(user_id=2), new, 222)
        assert "VIEW_DESTROYED" not in seen

    async def test_a_slot_written_while_panels_are_restored_is_saved(self, monkeypatch):
        # Nothing was routed until the restore had finished, so a persistent
        # slot a restored panel's on_bind() wrote stayed in memory and was
        # gone after the next restart.
        class _Binding(self._Panel):
            persistent_slots = ("bound_panels",)

            async def on_bind(self, bot):
                await get_store().dispatch("PANEL_BOUND", {"key": self.persistence_key})

        async def bound(action, state):
            application = {**state["application"], "bound_panels": [action["payload"]["key"]]}
            return {**state, "application": application}

        store = get_store()
        store._register_reducer("PANEL_BOUND", bound)
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", self._fetch)
        backend = InMemoryBackend()
        await backend.initialize()
        await backend.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "b",
                "view_class": _Binding._class_session_key(),
                "custom_id": None,
                "message_id": 222,
                "channel_id": 5,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": json.dumps({"persistence_key": "b"}),
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1,
                "updated_at": 1,
            },
            ["persistence_key"],
        )
        old = _real_bot()
        async with old:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=old))
            assert store.state["application"]["bound_panels"] == ["b"]

        saved = whole_slot_rows(
            await backend.row_select(TABLE_APPLICATION_SLOTS, {"slot_name": "bound_panels"})
        )
        assert len(saved) == 1

    async def test_a_send_cut_as_its_bot_closes_leaves_no_empty_session(self):
        # Its VIEW_CREATED had not landed when the bot closed, so the view was
        # no member of the session its send made, and the release left that
        # session in the state with no member.
        store = get_store()
        holding, release = asyncio.Event(), asyncio.Event()

        async def hold_view_created(action, state, next_fn):
            if action["type"] == "VIEW_CREATED":
                holding.set()
                await release.wait()
            return await next_fn(action, state)

        store._add_middleware(hold_view_created)
        old = _real_bot()
        view = self._timed()
        view.interaction.client = old
        try:
            async with old:
                sending = asyncio.ensure_future(view.send())
                await asyncio.wait_for(holding.wait(), 5)
                session_id = view.session_id
                assert session_id in store.state["sessions"]
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
        finally:
            release.set()
            store._remove_middleware(hold_view_created)
        await store._flush_notifications()

        assert view.id not in store.state["views"]
        assert session_id not in store.state["sessions"]

    async def test_a_view_discord_py_never_stored_is_released(self):
        # Nothing clickable, sent as a followup: discord.py never stored it,
        # and a release keyed on its view store left it holding its slot.
        class _Card(RenderableLayoutView):
            instance_limit = 1
            instance_policy = "reject"

        store = get_store()
        old = _real_bot()
        async with old:
            card = await self._sent(
                _Card(interaction=make_interaction(user_id=1, guild_id=9)), old, 111, stored=False
            )
            assert card._view_store() is None
        assert card.id not in store.subscribers
        assert _Card.check_instance_available(user_id=1, guild_id=9)

    async def test_views_whose_class_defines_eq_are_released(self):
        """The released views sat in a weak set, which hashes its members, so a
        view class defining ``__eq__`` (and with it no ``__hash__``) raised
        TypeError out of the bot's close, leaving the first view stopped but
        registered and the rest not released."""

        class _Comparable(RenderableLayoutView):
            def __eq__(self, other):
                return self is other

        assert _Comparable.__hash__ is None
        store = get_store()
        old = _real_bot()
        async with old:
            first = await self._sent(_Comparable(interaction=make_interaction(user_id=1)), old, 111)
            second = await self._sent(
                _Comparable(interaction=make_interaction(user_id=2)), old, 112
            )
        for view in (first, second):
            assert view.is_finished()
            assert view.id not in store.subscribers
            assert view.id not in store.get_active_views()

    async def test_a_view_sent_to_a_channel_is_released(self):
        # Sent with a channel as its context, it named no interaction client
        # or context.bot, so its bot was never wired and nothing released it.
        bot = _real_bot()
        async with bot:
            channel = MagicMock(spec=["send", "_state", "id"], id=5, _state=bot._connection)
            channel.send = AsyncMock(return_value=MagicMock(id=111, guild=MagicMock(id=9)))
            view = self._Timed(context=channel, user_id=1, guild_id=9)
            await view.send()
            assert view._message is not None
        assert view.id not in get_store().subscribers

    async def test_a_close_that_raises_before_closing_the_bot_releases_nothing(self):
        class _Failing(commands.Bot):
            async def close(self):
                raise RuntimeError("the database would not close")

        store = get_store()
        bot = _real_bot(_Failing)
        await bot._async_setup_hook()
        view = await self._sent(self._timed(), bot, 111)
        try:
            with pytest.raises(RuntimeError, match="would not close"):
                await bot.close()
            assert not bot.is_closed()
            assert view.id in store.subscribers
            assert view._message is not None
        finally:
            view.stop()
            await commands.Bot.close(bot)

    async def test_the_release_reads_the_registry_once(self):
        # Scanned once per view with a registration, closing a bot with
        # thousands of panels took seconds, ahead of persistence's final write.
        class _Counting(dict):
            def items(self):
                self.reads += 1
                return super().items()

        store = get_store()
        old = _real_bot()
        async with old:
            for i in range(5):
                await self._sent(self._panel(f"p{i}"), old, 200 + i)
            mirror = _Counting(store.state["persistent_views"])
            mirror.reads = 0
            store.state = {**store.state, "persistent_views": mirror}
        assert mirror.reads == 1

    async def test_a_view_being_sent_when_its_bot_closes_is_released(self):
        # Its bot was wired only at the end of its first send, so a view whose
        # send the close cut short kept its slot and refused the reopen.
        store = get_store()
        old = _real_bot()
        release = asyncio.Event()
        fetching = asyncio.Event()
        async with old:
            view = self._timed()
            view.interaction.client = old
            message = MagicMock(spec=discord.InteractionMessage)
            message.id = 111
            message.guild = MagicMock(id=9)
            message.channel = MagicMock(id=5)

            async def fetch_message(message_id):
                fetching.set()
                await release.wait()
                await refused_by_closed_session()

            message.channel.fetch_message = fetch_message
            view.interaction.original_response.return_value = message
            sending = asyncio.ensure_future(view.send())
            try:
                await asyncio.wait_for(fetching.wait(), 5)
                await old.close()
            finally:
                release.set()
                await asyncio.gather(sending, return_exceptions=True)
        assert view.id not in store.subscribers
        assert self._Timed.check_instance_available(user_id=1, guild_id=9)

    async def test_the_views_of_a_bot_still_running_are_left_alone(self):
        store = get_store()
        first, second = _real_bot(), _real_bot()
        async with first:
            running = await self._sent(self._timed(), first, 111)
            async with second:
                other = await self._sent(self._timed(user_id=2), second, 222)
            assert other.id not in store.subscribers
            assert running.id in store.subscribers
            assert running._message is not None

    async def test_a_persistent_panel_comes_back_in_the_new_bots_setup_hook(self, monkeypatch):
        # Restored once the new bot connected, it was missing in on_ready,
        # where code that posts a missing panel posted a second one.
        class _RestartButton(DynamicPersistentButton, template=r"restartdyn:(?P<n>[0-9]+)"):
            def __init__(self, *, n: int):
                super().__init__(discord.ui.Button(label="d", custom_id=f"restartdyn:{n}"))

        key = f"{_RestartButton.__module__}.{_RestartButton.__qualname__}"
        store = get_store()
        backend = _RecordingBackend()
        events = []

        def record(kind):
            async def hook(action, state):
                events.append((kind, action["payload"]["view_id"]))

            return hook

        store.on("view_created", record("created"))
        store.on("view_destroyed", record("destroyed"))
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", self._fetch)
        old, new = _real_bot(), _real_bot()
        try:
            async with old:
                await setup_middleware(PersistenceMiddleware(backend=backend, bot=old))
                left = await self._sent(self._panel(), old, 222)
            async with new:
                await setup_middleware(PersistenceMiddleware(backend=backend, bot=new))
                restored = store.get_active_view(persistence_key="p")
                assert restored not in (None, left)
                assert new._connection._view_store._synced_message_views[222] is restored
                assert _RestartButton in new._connection._view_store._dynamic_items.values()
                assert ("destroyed", left.id) not in events
                assert events.count(("created", restored.id)) == 1
        finally:
            _dynamic_button_classes.pop(key, None)

    async def test_a_panel_restored_at_boot_comes_back_through_the_new_bot(self, monkeypatch):
        # Reattach skips a key it restored on an earlier pass, so a panel the
        # boot restored would otherwise stay dead after the restart.
        store = get_store()
        backend = _RecordingBackend()
        await self._boot_row(backend)
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", self._fetch)
        old, new = _real_bot(), _real_bot()
        async with old:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=old))
            booted = store.get_active_view(persistence_key="p")
            assert booted is not None
        async with new:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=new))
            restored = store.get_active_view(persistence_key="p")
            assert restored not in (None, booted)
            assert new._connection._view_store._synced_message_views[222] is restored

    async def test_a_row_still_pending_from_boot_is_retried_by_the_restart(self, monkeypatch):
        # As a process restart retries it at boot.
        store = get_store()
        backend = _RecordingBackend()
        await self._boot_row(backend)
        reachable = False

        async def fetch(manager, row, removed, unreachable):
            if not reachable:
                unreachable.append(row["persistence_key"])
                return None
            return await self._fetch(manager, row, removed, unreachable)

        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", fetch)
        old, new = _real_bot(), _real_bot()
        async with old:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=old))
            assert store.get_active_view(persistence_key="p") is None
        reachable = True
        async with new:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=new))
            assert store.get_active_view(persistence_key="p") is not None

    async def test_a_restored_panel_starts_a_session_of_its_own(self, monkeypatch):
        # It rejoins the session its row names. When the old views were still
        # leaving, that session still existed, and the restored panel took over
        # its shared_data, which a process restart would have dropped.
        store = get_store()
        backend = _RecordingBackend()
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", self._fetch)
        old, new = _real_bot(), _real_bot()
        async with old:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=old))
            for i in range(5):
                await self._sent(self._timed(user_id=100 + i), old, 1000 + i)
            left = await self._sent(self._panel(), old, 222)
            await left.update_session(cart=["sword"])
        async with new:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=new))
            restored = store.get_active_view(persistence_key="p")
            session = store.state["sessions"][restored.session_id]
            assert session["members"] == [restored.id]
            assert not session.get("shared_data")

    @pytest.mark.parametrize("method", ["undo", "redo"])
    async def test_a_released_view_cannot_undo_or_redo(self, method):
        # Its row and stacks stay until a new bot is in use, and undo() or
        # redo() changed the state after its bot had closed.
        class _Undoable(self._Timed):
            enable_undo = True

        store = get_store()
        await setup_middleware(UndoMiddleware())
        store._register_reducer("SCORE", self._scorer())
        old = _real_bot()
        async with old:
            view = await self._sent(
                _Undoable(interaction=make_interaction(user_id=1, guild_id=9)), old, 111
            )
            for score in (1, 2, 3):
                await view.dispatch("SCORE", {"score": score})
            await view.undo()
        await getattr(view, method)()
        assert store.state["application"]["score"] == 2

    async def test_a_batch_open_across_a_restart_leaves_the_restored_panel_no_step(
        self, monkeypatch
    ):
        # The entry followed the released panel to the one restored on its
        # message, whose first Undo then reverted a change from before the
        # restart, which a process restart forgets.
        class _Undoable(self._Panel):
            enable_undo = True

        store = get_store()
        backend = _RecordingBackend()
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", self._fetch)
        await setup_middleware(UndoMiddleware())
        store._register_reducer("SCORE", self._scorer())
        started, gate = asyncio.Event(), asyncio.Event()
        old, new = _real_bot(), _real_bot()
        async with old:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=old))
            left = await self._sent(
                _Undoable(interaction=make_interaction(user_id=1, guild_id=9), persistence_key="p"),
                old,
                222,
            )

            async def batched():
                async with store.batch(source_id=left.id):
                    await left.dispatch("SCORE", {"score": 1})
                    started.set()
                    await gate.wait()

            task = asyncio.ensure_future(batched())
            await asyncio.wait_for(started.wait(), 2)
        async with new:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=new))
            restored = store.get_active_view(persistence_key="p")
            assert left.current_view is restored
            gate.set()
            await asyncio.wait_for(task, 2)
            assert not store.state["views"][restored.id].get("undo_stack")

    @staticmethod
    def _scorer():
        async def reducer(action, state):
            return {
                **state,
                "application": {**state["application"], "score": action["payload"]["score"]},
            }

        return reducer

    async def test_code_holding_the_old_panel_reaches_the_restored_one(self, monkeypatch):
        # Its exit() removed the registration of the panel restored on the
        # same message, which then stayed dead after the next restart.
        store = get_store()
        backend = _RecordingBackend()
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", self._fetch)
        old, new = _real_bot(), _real_bot()
        async with old:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=old))
            left = await self._sent(self._panel(), old, 222)
        async with new:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=new))
            restored = store.get_active_view(persistence_key="p")
            assert left.current_view is restored
            await left.exit()
            assert "p" in store.state["persistent_views"]
            assert not restored.is_finished()

    async def test_code_holding_a_panel_that_pushed_reaches_the_restored_one(self, monkeypatch):
        # The screen on the panel carries its registration without its key, and
        # a second release at the close read that registration after the first
        # had cleared it, so the panel's current_view stopped at the old screen.
        store = get_store()
        backend = _RecordingBackend()
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", self._fetch)
        old, new = _real_bot(), _real_bot()
        async with old:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=old))
            panel = await self._sent(self._panel(), old, 222)
            click = make_interaction(user_id=1, guild_id=9, message=MagicMock(id=222))
            click.client = old
            screen = await panel.push(RenderableLayoutView, click)
            assert panel.current_view is screen
        async with new:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=new))
            restored = store.get_active_view(persistence_key="p")
            assert restored not in (None, panel, screen)
            assert panel.current_view is restored

    async def test_an_exit_on_a_released_panel_before_the_restore_keeps_its_registration(
        self, monkeypatch
    ):
        # The released panel still carried the message id its registration
        # names, so its exit() removed the registration and the panel on
        # that message was never restored.
        store = get_store()
        backend = _RecordingBackend()
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", self._fetch)
        old, new = _real_bot(), _real_bot()
        async with old:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=old))
            left = await self._sent(self._panel(), old, 222)
        await left.exit()
        async with new:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=new))
            assert store.get_active_view(persistence_key="p") not in (None, left)

    async def test_a_panel_with_a_push_in_flight_at_the_close_comes_back(self, monkeypatch):
        # The arriving view carried the panel's registration and was never
        # released, so the key read as live and the panel stayed dead.
        gate = asyncio.Event()

        class _Slow(RenderableLayoutView):
            async def on_load(self):
                await gate.wait()

        store = get_store()
        backend = _RecordingBackend()
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", self._fetch)
        old, new = _real_bot(), _real_bot()
        async with old:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=old))
            panel = await self._sent(self._panel(), old, 222)
            click = make_interaction(user_id=1, guild_id=9, message=MagicMock(id=222))
            click.client = old
            pushing = asyncio.ensure_future(panel.push(_Slow, click))
            try:
                await until(lambda: panel._away_for_navigation)
            except BaseException:
                gate.set()
                await asyncio.gather(pushing, return_exceptions=True)
                raise
        gate.set()
        await asyncio.gather(pushing, return_exceptions=True)
        async with new:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=new))
            restored = store.get_active_view(persistence_key="p")
            assert restored is not None
            assert new._connection._view_store._synced_message_views[222] is restored

    async def test_a_restored_panel_pushed_from_code_when_its_bot_closes_comes_back(
        self, monkeypatch
    ):
        # A panel restored at startup has no interaction, so the screen a push
        # from code was bringing in named no bot. It was never released and
        # kept the panel's key held.
        gate = asyncio.Event()

        class _Slow(RenderableLayoutView):
            async def on_load(self):
                await gate.wait()

        store = get_store()
        backend = _RecordingBackend()
        await self._boot_row(backend)
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", self._fetch)
        old, new = _real_bot(), _real_bot()
        async with old:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=old))
            booted = store.get_active_view(persistence_key="p")
            assert booted.interaction is None
            # The edit the push ends with goes through the closed client.
            booted._message.edit = AsyncMock(side_effect=refused_by_closed_session)
            pushing = asyncio.ensure_future(booted.push(_Slow))
            await until(lambda: booted._away_for_navigation)
        try:
            async with new:
                await setup_middleware(PersistenceMiddleware(backend=backend, bot=new))
                restored = store.get_active_view(persistence_key="p")
                assert isinstance(restored, self._Panel) and restored is not booted
        finally:
            gate.set()
            await asyncio.gather(pushing, return_exceptions=True)

    async def test_a_screen_with_nothing_to_click_pushed_from_code_is_released(self, monkeypatch):
        # discord.py never stores a view with nothing to click, and one pushed
        # from code onto a panel restored at startup has no interaction. It
        # named no bot, outlived its bot's close, and held the panel's key, so
        # the restart skipped the panel.
        class _Card(StatefulLayoutView):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.add_item(TextDisplay("results"))

        async def fetch(manager, row, removed, unreachable):
            channel, message = await self._fetch(manager, row, removed, unreachable)
            # As a real fetch: the message names the client it came through.
            message._state = manager._bot._connection
            return channel, message

        store = get_store()
        backend = _RecordingBackend()
        await self._boot_row(backend)
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", fetch)
        old, new = _real_bot(), _real_bot()
        async with old:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=old))
            booted = store.get_active_view(persistence_key="p")
            booted._message.edit = AsyncMock()
            card = await booted.push(_Card)
            assert not card._torn_down()
        assert card.id not in store.subscribers
        async with new:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=new))
            restored = store.get_active_view(persistence_key="p")
            assert isinstance(restored, self._Panel) and restored._client() is new

    async def test_panels_come_back_after_a_bot_closes_during_its_own_restore(
        self, monkeypatch, caplog
    ):
        # A bot closed while its setup_hook restored the panels went on
        # binding the rest through the closed client, each logged as an error
        # and reported failed, and remembered as restored one its close had
        # released, so the next bot skipped it.
        async def fetch(manager, row, removed, unreachable):
            if manager._bot.is_closed():
                await refused_by_closed_session()
            return await self._fetch(manager, row, removed, unreachable)

        store = get_store()
        backend = _RecordingBackend()
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", fetch)
        monkeypatch.setattr(self._SlowBindPanel, "bound", [])
        first, second, third = _real_bot(), _real_bot(), _real_bot()
        async with first:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=first))
            for i in range(3):
                panel = self._SlowBindPanel(
                    interaction=make_interaction(user_id=1, guild_id=9), persistence_key=f"p{i}"
                )
                await self._sent(panel, first, 200 + i)
        self._SlowBindPanel.bound.clear()
        async with second:
            booting = asyncio.ensure_future(
                setup_middleware(PersistenceMiddleware(backend=backend, bot=second))
            )
            await until(lambda: self._SlowBindPanel.bound)
            with caplog.at_level("ERROR", logger="cascadeui"):
                await second.close()
                await asyncio.wait_for(booting, 5)
            assert not [r for r in caplog.records if r.name.startswith("cascadeui")]
            assert store.persistence_manager.last_reattach_summary["failed"] == []
            # A bot that closed never becomes ready, so a render waiting for it
            # held the released panels until the next close.
            assert not store.persistence_manager._post_ready_restore_tasks
        assert not [v for v in store._active_views.values() if v._client() is second]
        async with third:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=third))
            for i in range(3):
                restored = store.get_active_view(persistence_key=f"p{i}")
                assert restored is not None and restored._client() is third

    async def test_a_bind_that_fails_because_its_bot_closed_leaves_the_panel_pending(
        self, monkeypatch, caplog
    ):
        # It was logged as an error, reported failed, and its rollback
        # dispatched VIEW_DESTROYED for a view the close had already released.
        async def fetch(manager, row, removed, unreachable):
            return await self._fetch(manager, row, removed, unreachable)

        store = get_store()
        backend = _RecordingBackend()
        destroyed = []

        async def record(action, state):
            destroyed.append(action["payload"]["view_id"])

        store.on("view_destroyed", record)
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", fetch)
        monkeypatch.setattr(self._SlowBindPanel, "bound", [])
        monkeypatch.setattr(self._SlowBindPanel, "reaches_discord", True)
        first, second, third = _real_bot(), _real_bot(), _real_bot()
        async with first:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=first))
            for i in range(2):
                panel = self._SlowBindPanel(
                    interaction=make_interaction(user_id=1, guild_id=9), persistence_key=f"p{i}"
                )
                await self._sent(panel, first, 200 + i)
        self._SlowBindPanel.bound.clear()
        destroyed.clear()
        async with second:
            booting = asyncio.ensure_future(
                setup_middleware(PersistenceMiddleware(backend=backend, bot=second))
            )
            await until(lambda: self._SlowBindPanel.bound)
            with caplog.at_level("ERROR", logger="cascadeui"):
                await second.close()
                await asyncio.wait_for(booting, 5)
            assert not [r for r in caplog.records if r.name.startswith("cascadeui")]
            assert store.persistence_manager.last_reattach_summary["failed"] == []
        assert destroyed == []
        async with third:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=third))
            for i in range(2):
                restored = store.get_active_view(persistence_key=f"p{i}")
                assert restored is not None and restored._client() is third

    async def test_a_bind_that_raises_its_own_error_as_its_bot_closes_is_reported(
        self, monkeypatch, caplog
    ):
        # Any error once the bot had closed was logged at DEBUG as the close's
        # doing, so the panel's own bug said nothing until a later restore.
        async def fetch(manager, row, removed, unreachable):
            return await self._fetch(manager, row, removed, unreachable)

        store = get_store()
        backend = _RecordingBackend()
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", fetch)
        monkeypatch.setattr(self._SlowBindPanel, "bound", [])
        monkeypatch.setattr(self._SlowBindPanel, "raises_its_own", True)
        first, second = _real_bot(), _real_bot()
        async with first:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=first))
            panel = self._SlowBindPanel(
                interaction=make_interaction(user_id=1, guild_id=9), persistence_key="p0"
            )
            await self._sent(panel, first, 200)
        self._SlowBindPanel.bound.clear()
        async with second:
            booting = asyncio.ensure_future(
                setup_middleware(PersistenceMiddleware(backend=backend, bot=second))
            )
            await until(lambda: self._SlowBindPanel.bound)
            with caplog.at_level("ERROR", logger="cascadeui"):
                await second.close()
                await asyncio.wait_for(booting, 5)
            errors = [r for r in caplog.records if r.name.startswith("cascadeui")]
            assert ["Failed to restore persistent view 'p0'" in r.getMessage() for r in errors] == [
                True
            ]
            assert store.persistence_manager.last_reattach_summary["failed"] == ["p0"]

    async def test_rows_written_back_after_the_close_leave_before_the_next_bot_restores(
        self, monkeypatch
    ):
        # A dispatch suspended in the chain at the close committed a state
        # read before it, which put the old views back; the panel restored
        # into its old session then found them there and kept their
        # shared_data.
        store = get_store()
        entered, gate = asyncio.Event(), asyncio.Event()

        async def hold(action, state, next_fn):
            if action["type"] == "SLOW":
                state = {**state}
                entered.set()
                await gate.wait()
            return await next_fn(action, state)

        async def slow(action, state):
            return {**state, "application": {**state.get("application", {}), "slow": True}}

        store._register_reducer("SLOW", slow)
        store._add_middleware(hold)
        backend = _RecordingBackend()
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", self._fetch)
        old, new = _real_bot(), _real_bot()
        async with old:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=old))
            panel = await self._sent(self._panel(), old, 222)
            await panel.update_session(secret="old")
            left = await self._sent(self._timed(user_id=2), old, 111)
            pending = asyncio.ensure_future(store.dispatch("SLOW", {}))
            try:
                await asyncio.wait_for(entered.wait(), 5)
            except BaseException:
                gate.set()
                await asyncio.gather(pending, return_exceptions=True)
                raise
        gate.set()
        await pending
        assert left.id in store.state["views"]
        async with new:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=new))
            assert left.id not in store.state["views"]
            assert panel.id not in store.state["views"]
            restored = store.get_active_view(persistence_key="p")
            session = store.state["sessions"][restored.session_id]
            assert session["members"] == [restored.id]
            assert "secret" not in (session.get("shared_data") or {})
            assert store.state["application"]["slow"] is True

    async def test_an_interaction_recorded_for_a_released_view_leaves_no_entry(self):
        # Its entry outlived the view, since the view's row was already gone.
        store = get_store()
        old, new = _real_bot(), _real_bot()
        async with old:
            left = await self._sent(self._timed(), old, 111)
        await store.dispatch("MODAL_SUBMITTED", {"view_id": left.id, "values": {}})
        await store.dispatch(
            "COMPONENT_INTERACTION", {"component_id": "c1", "view_id": left.id, "user_id": 1}
        )
        assert left.id in store.state.get("modals", {})
        assert "c1" in store.state.get("components", {})
        async with new:
            await self._sent(self._timed(user_id=2), new, 222)
            assert left.id not in store.state.get("modals", {})
            assert "c1" not in store.state.get("components", {})

    async def test_destroying_a_released_view_dispatches_nothing(self):
        # A navigation that was in flight at the close settled by destroying
        # its view, and VIEW_DESTROYED reached the hooks for it.
        store = get_store()
        destroyed = []

        async def record(action, state):
            destroyed.append(action["payload"]["view_id"])

        store.on("view_destroyed", record)
        old = _real_bot()
        async with old:
            left = await self._sent(self._timed(), old, 111)
        assert await store._destroy_view(left.id) is True
        assert destroyed == []

    async def test_a_view_sent_again_as_its_bot_closes_logs_nothing(self, caplog):
        # Closing the message it left went out through the closed client,
        # and the failure was logged as an error saying the view was still
        # registered.
        old = _real_bot()
        gate, in_edit = asyncio.Event(), asyncio.Event()
        with caplog.at_level("WARNING", logger="cascadeui"):
            async with old:
                view = await self._sent(self._timed(), old, 111)
                left = view._message
                calls = []

                async def edit(*args, **kwargs):
                    calls.append(kwargs)
                    if len(calls) == 1:
                        in_edit.set()
                        await gate.wait()
                        return left
                    if old.is_closed():
                        await refused_by_closed_session()
                    return left

                left.edit = AsyncMock(side_effect=edit)
                left.delete = AsyncMock(side_effect=refused_by_closed_session)
                view.go.label = "changed"
                render = asyncio.ensure_future(view.refresh())
                await asyncio.wait_for(in_edit.wait(), 2)
                again = make_interaction(user_id=1, guild_id=9)
                again.client = old
                again.original_response.return_value.id = 222
                view.interaction = again
                resend = asyncio.ensure_future(view.send())
                try:
                    await until(lambda: view._message is not left)
                except BaseException:
                    gate.set()
                    await asyncio.gather(render, resend, return_exceptions=True)
                    raise
                await old.close()
                gate.set()
                await asyncio.wait_for(resend, 5)
                await render
        assert not [r for r in caplog.records if r.name.startswith("cascadeui")]

    async def test_a_panel_sent_again_as_its_bot_closes_comes_back(self, monkeypatch):
        # A process restart during the re-send keeps the row, which still names
        # the message the panel was sent from, so the new bot restores it there.
        store = get_store()
        backend = _RecordingBackend()
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", self._fetch)
        gate, entered = asyncio.Event(), asyncio.Event()
        old, new = _real_bot(), _real_bot()
        async with old:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=old))
            view = await self._sent(self._panel(), old, 111)

            async def hold(action, state):
                entered.set()
                await gate.wait()

            store.on("view_updated", hold)
            again = make_interaction(user_id=1, guild_id=9)
            again.client = old
            again.original_response.return_value.id = 222
            again.original_response.return_value.guild = None
            view.interaction = again
            resend = asyncio.ensure_future(view.send())
            await asyncio.wait_for(entered.wait(), 2)
            store.off("view_updated", hold)
        gate.set()
        await asyncio.wait_for(resend, 5)
        async with new:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=new))
            restored = store.get_active_view(persistence_key="p")

            assert restored is not None and restored is not view
            assert restored._message.id == 111

    async def test_a_registration_failing_after_the_close_keeps_the_restore_row(self, caplog):
        # The failed registration put back the id the close had cleared, so
        # code still holding the old panel removed the row with a stale exit()
        # before the new bot could restore the panel from it.
        store = get_store()
        caplog.set_level("ERROR", logger="cascadeui")
        old = _real_bot()
        view = await self._sent(self._panel(), old, 111)
        entered, release = asyncio.Event(), asyncio.Event()

        async def failing(action, state, next_fn):
            if action["type"] == "PERSISTENT_VIEW_REGISTERED":
                entered.set()
                await release.wait()
                raise RuntimeError("audit pool closed")
            return await next_fn(action, state)

        store._add_middleware(failing)
        try:
            again = make_interaction(user_id=1, guild_id=9)
            again.client = old
            again.original_response.return_value.id = 222
            again.original_response.return_value.guild = None
            view.interaction = again
            resend = asyncio.ensure_future(view.send())
            await asyncio.wait_for(entered.wait(), 2)
            await old.close()
            release.set()
            await asyncio.wait_for(resend, 5)
        finally:
            release.set()
            store._middleware.remove(failing)
        await view.exit()

        assert store.state["persistent_views"]["p"]["message_id"] == "111"
        errors = [r.getMessage() for r in caplog.records if r.name.startswith("cascadeui")]
        assert any("its registration still names message 111" in m for m in errors)

    async def test_a_bot_closed_while_its_restore_fetches_reports_no_failure(
        self, monkeypatch, caplog
    ):
        # Every fetch through the closed client raised, so a shutdown during
        # the boot logged each row as an error and reported it failed.
        gate = asyncio.Event()
        started = []

        async def fetch(manager, row, removed, unreachable):
            started.append(row["persistence_key"])
            await gate.wait()
            if manager._bot.is_closed():
                await refused_by_closed_session()
            return await self._fetch(manager, row, removed, unreachable)

        store = get_store()
        backend = _RecordingBackend()
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", fetch)
        first, second, third = _real_bot(), _real_bot(), _real_bot()
        async with first:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=first))
            for i in range(3):
                await self._sent(self._panel(f"p{i}"), first, 200 + i)
        async with second:
            booting = asyncio.ensure_future(
                setup_middleware(PersistenceMiddleware(backend=backend, bot=second))
            )
            try:
                await until(lambda: started)
                with caplog.at_level("ERROR", logger="cascadeui"):
                    closing = asyncio.ensure_future(second.close())
                    await until(second.is_closed)
                    gate.set()
                    await asyncio.wait_for(asyncio.gather(closing, booting), 5)
            finally:
                gate.set()
            assert not [r for r in caplog.records if r.name.startswith("cascadeui")]
            assert store.persistence_manager.last_reattach_summary["failed"] == []
        async with third:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=third))
            for i in range(3):
                restored = store.get_active_view(persistence_key=f"p{i}")
                assert restored is not None and restored._client() is third

    async def test_panels_come_back_when_the_new_bot_starts_while_the_old_one_closes(
        self, monkeypatch
    ):
        # A close from another task still writing when the new bot's
        # setup_hook ran restored the panels itself once it finished, and it
        # did that before the old bot's views were released, so it read the
        # panels as live and skipped them.
        release = asyncio.Event()

        class _SlowClose(_RecordingBackend):
            async def close(self):
                await release.wait()
                await super().close()

        store = get_store()
        backend = _SlowClose()
        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", self._fetch)
        old, new = _real_bot(), _real_bot()
        async with old:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=old))
            left = await self._sent(self._panel(), old, 222)
            closing = asyncio.ensure_future(old.close())
            try:
                await until(old.is_closed)
                async with new:
                    await setup_middleware(PersistenceMiddleware(backend=backend, bot=new))
                    release.set()
                    await closing
                    restored = store.get_active_view(persistence_key="p")
                    assert restored not in (None, left)
            finally:
                release.set()
                await asyncio.gather(closing, return_exceptions=True)

    async def test_a_panel_sent_while_a_re_drive_fetches_is_not_restored_beside_it(
        self, monkeypatch
    ):
        # Keys a live panel holds were read once, as the pass began, so the
        # send's key was still pending when the pass restored its row.
        store = get_store()
        backend = _RecordingBackend()
        await self._boot_row(backend)
        gate = None

        async def fetch(manager, row, removed, unreachable):
            if gate is None:
                unreachable.append(row["persistence_key"])
                return None
            await gate.wait()
            return await self._fetch(manager, row, removed, unreachable)

        monkeypatch.setattr(PersistenceManager, "_fetch_restore_message", fetch)
        bot = _real_bot()
        async with bot:
            await setup_middleware(PersistenceMiddleware(backend=backend, bot=bot))
            assert store.get_active_view(persistence_key="p") is None
            gate = asyncio.Event()
            redrive = asyncio.ensure_future(store.persistence_manager.reattach())
            try:
                await asyncio.sleep(0.01)
                sent = await self._sent(self._panel(), bot, 333)
                gate.set()
                await redrive
                live = [v for v in store._views_for_key("p") if not v.is_finished()]
                assert live == [sent]
            finally:
                gate.set()
                await asyncio.gather(redrive, return_exceptions=True)

    async def test_a_send_through_a_plain_client_finishes(self):
        # discord.Client has no listen(): installing the deletion listeners
        # raised in the send's last stage, so its parent was never attached.
        client = discord.Client(intents=discord.Intents.none())
        async with client:
            parent = await self._sent(self._timed(), None, 111, stored=False)
            child = self._Timed(interaction=make_interaction(user_id=2, guild_id=9), parent=parent)
            await self._sent(child, client, 222)
            assert child in parent._attached_children
        assert child.id not in get_store().subscribers

    async def test_persistence_takes_a_plain_client(self):
        client = discord.Client(intents=discord.Intents.none())
        async with client:
            await setup_middleware(PersistenceMiddleware(backend=_RecordingBackend(), bot=client))
            assert get_store().persistence_manager._bot is client

    async def test_a_reattach_answers_stale_clicks_on_the_store_it_restores_onto(self):
        # A bot's clear() replaces its view store, and a reattach restores the
        # panels onto the new one before any send has wrapped it, so a click
        # from an earlier render went unanswered there.
        from discord.ui.view import ViewStore

        client = discord.Client(intents=discord.Intents.none())
        async with client:
            await setup_middleware(PersistenceMiddleware(backend=_RecordingBackend(), bot=client))
            replaced = ViewStore(client._connection)
            client._connection._view_store = replaced

            await get_store().persistence_manager.reattach()

            assert "dispatch_view" in vars(replaced)

    def test_views_are_released_when_a_loop_closes_without_asyncio_run(self, caplog):
        # run_until_complete() and then loop.close() leaves discord.py's timer
        # pending on a closed loop, and a release after that raised "Event
        # loop is closed" and left the view registered.
        old, new = _real_bot(), _real_bot()
        held = {}

        async def first():
            async with old:
                held["view"] = await self._sent(self._timed(), old, 111)

        async def second():
            async with new:
                await self._sent(self._timed(user_id=2), new, 222)
                await until(lambda: held["view"].id not in get_store()._active_views)

        with caplog.at_level("ERROR", logger="cascadeui"):
            for step in (first, second):
                loop = asyncio.new_event_loop()
                try:
                    loop.run_until_complete(step())
                finally:
                    loop.close()

        assert self._Timed.check_instance_available(user_id=1, guild_id=9)
        assert not [r for r in caplog.records if r.name.startswith("cascadeui")]

    def test_a_reload_cut_off_at_the_old_loops_end_is_released(self, caplog):
        # asyncio.run cancels the tasks alive when its main task returns, once.
        # A reload cut off there releases its turn, and a render it owed was
        # replayed on a new task still pending when the loop closed.
        class _Loading(self._Timed):
            subscribed_actions = {"TICK"}
            blocked = None

            async def on_load(self):
                if type(self).blocked is not None:
                    await type(self).blocked.wait()

            def build_ui(self):
                # A new tree each render, so a replayed render sends its edit.
                self.renders = getattr(self, "renders", 0) + 1
                self.clear_items()
                self.add_item(TextDisplay(f"render {self.renders}"))
                self.add_item(ActionRow(self.go))

        old, new = _real_bot(), _real_bot()
        held = {}

        async def first():
            async with old:
                view = await self._sent(
                    _Loading(interaction=make_interaction(user_id=1, guild_id=9)), old, 111
                )

                async def slow_edit(**kwargs):
                    await asyncio.sleep(30)

                view._message.edit = AsyncMock(side_effect=slow_edit)
                _Loading.blocked = asyncio.Event()
                asyncio.ensure_future(view.reload())
                await until(lambda: view._reload_task is not None)
                await get_store().dispatch("TICK", {})
                await get_store()._flush_notifications()
                held["view"] = view

        async def second():
            _Loading.blocked = None
            async with new:
                await self._sent(self._timed(user_id=2), new, 222)
                await until(lambda: held["view"].id not in get_store()._active_views)

        with caplog.at_level("ERROR", logger="cascadeui"):
            asyncio.run(first())
            asyncio.run(second())

        assert not [r for r in caplog.records if r.name.startswith("cascadeui")]

    async def test_a_restored_key_no_view_holds_is_restored_after_a_restart(self):
        """A screen a restored panel pushed that times out without returning to
        the panel (one with its own on_timeout()) keeps the panel's row with
        nothing holding its key. A process restart restores that row; a restart
        in the same process skipped it while the key stayed marked restored."""
        store = get_store()
        mgr = PersistenceManager(store=store, bot=MagicMock())
        mgr._restored_keys = {"orphan"}
        store.persistence_manager = mgr
        store._restore_owed = False
        client = MagicMock(spec=discord.Client)
        client.is_closed.return_value = True

        store._release_views_of(client)

        assert mgr._restored_keys == set()
        assert store._restore_owed is True


# // ========================================( State identity short-circuit )======================================== // #


class TestMiddlewareStateIdentity:
    """Unchanged state (next_fn returns the same object) produces no writes."""

    async def test_state_identity_skip(self):
        middleware, mgr, backend = await _make_middleware()
        store = middleware._store

        async def identity(action, state):
            # Return the exact object the store already holds.
            return store.state

        await middleware(
            {"type": "NOOP", "payload": {}},
            store.state,
            identity,
        )
        assert not middleware._ns_application.dirty_rows
        assert not middleware._ns_registry.dirty_rows


class TestUndoIsSaved:
    """UNDO and REDO restore application slots, persistent ones included, and
    were skipped as bookkeeping, so the value a user undid came back after a
    restart."""

    async def test_each_undo_and_redo_is_saved(self):
        store = get_store()
        backend = InMemoryBackend()
        persistence = PersistenceMiddleware(backend=backend)
        _pending_test_middleware.append(persistence)
        await setup_middleware(UndoMiddleware(), persistence)
        access_slot(store.state, "prefs", persistent=True)

        async def set_theme(action, state):
            application = {
                **state.get("application", {}),
                "prefs": {"theme": action["payload"]["v"]},
            }
            return {**state, "application": application}

        store._register_reducer("SET_THEME", set_theme)
        await store.dispatch("SET_THEME", {"v": "light"})
        await store.dispatch("SESSION_CREATED", {"session_id": "s"})
        await store.dispatch("VIEW_CREATED", {"view_id": "a", "session_id": "s"})
        store._undo_enabled_views["a"] = 20
        await store.dispatch("SET_THEME", {"v": "dark"}, source_id="a")
        for method, expected in (("UNDO", "light"), ("REDO", "dark")):
            await store.dispatch(method, {"view_id": "a", "session_id": "s"}, source_id="a")
            assert store.state["application"]["prefs"] == {"theme": expected}
            await persistence._flush_all()
            rows = whole_slot_rows(
                await backend.row_select(TABLE_APPLICATION_SLOTS, {"slot_name": "prefs"})
            )
            assert json.loads(rows[0]["payload"]) == {"theme": expected}, method


class TestRoutesOnlyWhatCommitted:
    """Routing read the store before and after the whole chain, so a commit
    another dispatch made while this one waited counted as this action's: a
    registration a middleware refused, or one whose dispatch was cancelled,
    still wrote a registry row, and the panel came back after a restart."""

    @pytest.mark.parametrize("mode", ["raise", "cancel", "drop"])
    async def test_a_registration_that_never_committed_writes_no_row(self, mode):
        store = get_store()
        backend = InMemoryBackend()
        persistence = PersistenceMiddleware(backend=backend)
        _pending_test_middleware.append(persistence)
        gate = asyncio.Event()
        waiting = asyncio.Event()

        async def gatekeeper(action, state, next_fn):
            if action["type"] == "PERSISTENT_VIEW_REGISTERED":
                waiting.set()
                await gate.wait()
                if mode == "raise":
                    raise PermissionError("registration refused")
                if mode == "drop":
                    return state
            return await next_fn(action, state)

        async def set_j(action, state):
            application = {**state.get("application", {}), "slot": {"j": action["payload"]["v"]}}
            return {**state, "application": application}

        await setup_middleware(persistence, gatekeeper)
        _slots_module._PERSISTENT_SLOTS.add("slot")
        store._register_reducer("SET_J", set_j)
        _register_fake_view(
            store,
            _persistence_key="k1",
            _registry_message_id="555",
            _init_kwargs={"a": 1},
            kwargs_schema_version=1,
            session_id="X:global",
        )
        payload = {
            "persistence_key": "k1",
            "class_name": "X",
            "message_id": "555",
            "channel_id": "1",
        }
        registering = asyncio.ensure_future(store.dispatch("PERSISTENT_VIEW_REGISTERED", payload))
        try:
            await asyncio.wait_for(waiting.wait(), 5)
            await store.dispatch("SET_J", {"v": 2})
            if mode == "cancel":
                registering.cancel()
        finally:
            gate.set()
            await asyncio.gather(registering, return_exceptions=True)
        await persistence._flush_all()
        assert "k1" not in store.state.get("persistent_views", {})
        assert await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "k1"}) == []
        rows = whole_slot_rows(
            await backend.row_select(TABLE_APPLICATION_SLOTS, {"slot_name": "slot"})
        )
        assert json.loads(rows[0]["payload"]) == {"j": 2}

    async def test_a_registration_a_middleware_rewrote_is_saved_as_reduced(self):
        # Routing read the dispatched action, so a key a middleware after this
        # one moved to its new name was looked up under the old one.
        store = get_store()
        backend = InMemoryBackend()
        persistence = PersistenceMiddleware(backend=backend)
        _pending_test_middleware.append(persistence)

        async def renamed_key(action, state, next_fn):
            if action["payload"].get("persistence_key") == "old":
                action = {**action, "payload": {**action["payload"], "persistence_key": "new"}}
            return await next_fn(action, state)

        await setup_middleware(persistence, renamed_key)
        _register_fake_view(
            store,
            _persistence_key="new",
            _registry_message_id="555",
            _init_kwargs={"a": 1},
            kwargs_schema_version=1,
            session_id="X:global",
        )
        payload = {
            "persistence_key": "old",
            "class_name": "X",
            "message_id": "555",
            "channel_id": "1",
        }
        await store.dispatch("PERSISTENT_VIEW_REGISTERED", payload)
        await persistence._flush_all()

        assert await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "old"}) == []
        rows = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "new"})
        assert [str(row["message_id"]) for row in rows] == ["555"]

    async def test_a_value_nested_too_deep_to_save_is_declined(self, caplog):
        # json.dumps raised RecursionError, which the decline did not catch,
        # so dispatch() raised for a value that could simply not be saved.
        store = get_store()
        backend = InMemoryBackend()
        persistence = PersistenceMiddleware(backend=backend)
        _pending_test_middleware.append(persistence)
        await setup_middleware(persistence)
        _slots_module._PERSISTENT_SLOTS.add("deep")
        deep = []
        for _ in range(100000):
            deep = [deep]

        async def set_deep(action, state):
            return {**state, "application": {**state.get("application", {}), "deep": deep}}

        store._register_reducer("SET_DEEP", set_deep)
        with caplog.at_level("ERROR", logger="cascadeui"):
            await store.dispatch("SET_DEEP", {})
        assert store.state["application"]["deep"] is deep
        assert any("'deep' was not saved" in r.getMessage() for r in caplog.records)

    async def test_a_value_nested_past_the_recursion_limit_leaves_its_siblings_saved(self, caplog):
        # json.dumps writes this depth from Python 3.12, and the key check
        # after it recursed and raised inside the commit, dropping the slot
        # and every slot routed after it in the same commit.
        store = get_store()
        backend = InMemoryBackend()
        persistence = PersistenceMiddleware(backend=backend)
        _pending_test_middleware.append(persistence)
        await setup_middleware(persistence)
        names = [f"s{index}" for index in range(8)]
        for name in ("deep", *names):
            _slots_module._PERSISTENT_SLOTS.add(name)
        deep = {}
        for _ in range(sys.getrecursionlimit() + 100):
            deep = {"x": deep}

        async def set_all(action, state):
            application = {**state.get("application", {}), "deep": deep}
            application.update({name: {"v": 1} for name in names})
            return {**state, "application": application}

        store._register_reducer("SET_ALL", set_all)
        with caplog.at_level("ERROR", logger="cascadeui"):
            await store.dispatch("SET_ALL", {})
        await persistence._flush_all()
        rows = {
            row["slot_name"]
            for row in whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        }
        assert set(names) <= rows
        assert "deep" in rows or "'deep' was not saved" in _library_log(caplog)
        assert "Commit callback failed" not in _library_log(caplog)


# // ========================================( Slots another process changed )======================================== // #


async def _other_process_writes(backend, slot, value, *, payload=None, expires_at=None):
    """Write a saved slot's rows as another process sharing the database does.

    ``payload`` is a base row's raw text, stored in place of ``value``.
    """
    rows = slot_rows(slot, value, expires_at=expires_at)
    if payload is not None:
        rows = [{**rows[0], "payload": payload}]
    for row in rows:
        await backend.row_upsert(TABLE_APPLICATION_SLOTS, row, ["slot_name", "slot_key"])


async def _stored_value(backend, slot):
    rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS, {"slot_name": slot}))
    return json.loads(rows[0]["payload"]) if rows else None


def _counting_reads(backend, gate=None):
    """Record each row_select on ``backend``; with ``gate``, the first waits for it."""
    reads = []
    real = backend.row_select

    async def counting(*args, **kwargs):
        reads.append(args)
        if gate is not None and len(reads) == 1:
            await gate.wait()
        return await real(*args, **kwargs)

    backend.row_select = counting
    return reads


class TestSlotsAnotherProcessChanged:
    """A saved slot another process wrote or removed is read back, so this
    process neither shows the old value nor writes it over the new one."""

    async def _middleware(self, *slots):
        backend = InMemoryBackend()
        middleware = PersistenceMiddleware(backend=backend)
        _pending_test_middleware.append(middleware)
        _slots_module._PERSISTENT_SLOTS.update(slots)
        await setup_middleware(middleware)
        return middleware, middleware._manager, backend

    async def _notified(self, mgr, key, entry=None):
        """Tell the manager another process wrote ``key`` (its ``entry`` row) and wait for the read."""
        mgr._on_slot_notification(TABLE_APPLICATION_SLOTS, key, False, entry)
        assert mgr._reload_task is not None
        await _until(lambda: mgr._reload_task is None)

    def _reloads(self):
        heard = []
        get_store().on(
            "APPLICATION_SLOTS_RELOADED", lambda action, state: heard.append(action["payload"])
        )
        return heard

    async def test_another_processs_write_reaches_the_store(self):
        middleware, mgr, backend = await self._middleware("stats")
        heard = self._reloads()
        await _other_process_writes(backend, "stats", {"kael": 4})
        await self._notified(mgr, "stats")
        assert get_store().state["application"]["stats"] == {"kael": 4}
        assert heard == [{"slots": ["stats"]}]

    async def test_another_processs_change_survives_this_processs_next_save(self):
        # The row held Kael 3; another process saved Kael's 4. This process's
        # next save of Mira's change wrote its own copy back, Kael 3 with it.
        middleware, mgr, backend = await self._middleware("stats")
        await _change_slot(middleware, "stats", {"kael": 3, "mira": 0})
        await middleware._flush_all()
        await _other_process_writes(backend, "stats", {"kael": 4, "mira": 0})
        await self._notified(mgr, "stats")
        stats = get_store().state["application"]["stats"]
        await _change_slot(middleware, "stats", {**stats, "mira": 1})
        await middleware._flush_all()
        assert await _stored_value(backend, "stats") == {"kael": 4, "mira": 1}

    async def test_a_reloaded_slot_is_not_written_back(self):
        middleware, mgr, backend = await self._middleware("stats")
        await _other_process_writes(backend, "stats", {"kael": 4})
        await self._notified(mgr, "stats")
        # A @cascade_reducer copies each slot it reads, so the reloaded one arrives
        # at the routing as a new object holding what is stored.
        _copying_reducer("READ_SLOTS_ONLY", _read_every_slot)
        await get_store().dispatch("READ_SLOTS_ONLY", {"n": 1})
        assert "stats" not in _queued(middleware._ns_application)

    @pytest.mark.parametrize(
        "key, entry", [("stats", "kael"), ("stats", None), ("", None)], ids=["entry", "slot", "all"]
    )
    async def test_an_entry_with_a_write_waiting_keeps_this_processs_value(self, key, entry):
        middleware, mgr, backend = await self._middleware("stats")
        ns = middleware._ns_application
        ns.interval = 60.0
        ns.max_age = 60.0
        await _change_slot(middleware, "stats", {"kael": 5})
        assert "stats" in _queued(ns)
        await _other_process_writes(backend, "stats", {"kael": 4})
        reads = _counting_reads(backend)
        await self._notified(mgr, key, entry)
        assert get_store().state["application"]["stats"] == {"kael": 5}
        if entry:
            # The one entry named has a write waiting, so nothing is read.
            assert reads == []
        await middleware._flush_all()
        assert await _stored_value(backend, "stats") == {"kael": 5}

    async def test_a_change_made_during_the_read_is_kept(self):
        middleware, mgr, backend = await self._middleware("stats")
        ns = middleware._ns_application
        ns.interval = 60.0
        ns.max_age = 60.0
        await _other_process_writes(backend, "stats", {"kael": 4})
        gate = asyncio.Event()
        reads = _counting_reads(backend, gate)
        mgr._on_slot_notification(TABLE_APPLICATION_SLOTS, "stats", False)
        await _until(lambda: reads)
        await _change_slot(middleware, "stats", {"kael": 5})
        gate.set()
        await _until(lambda: mgr._reload_task is None)
        assert get_store().state["application"]["stats"] == {"kael": 5}

    async def test_this_processs_own_write_and_other_tables_read_nothing(self):
        middleware, mgr, backend = await self._middleware("stats")
        reads = _counting_reads(backend)
        mgr._on_slot_notification(TABLE_APPLICATION_SLOTS, "stats", True)
        mgr._on_slot_notification(TABLE_APPLICATION_SLOTS, "", True)
        mgr._on_slot_notification(TABLE_PERSISTENT_VIEWS, "panel", False)
        assert mgr._reload_task is None
        await asyncio.sleep(0)
        assert reads == []

    async def test_notifications_during_a_read_cost_one_more_read(self):
        middleware, mgr, backend = await self._middleware("stats")
        await _other_process_writes(backend, "stats", {"kael": 4})
        gate = asyncio.Event()
        reads = _counting_reads(backend, gate)
        mgr._on_slot_notification(TABLE_APPLICATION_SLOTS, "stats", False)
        await _until(lambda: reads)
        for _ in range(10):
            mgr._on_slot_notification(TABLE_APPLICATION_SLOTS, "stats", False)
            # Each arrives on its own, as the listener delivers them.
            await asyncio.sleep(0)
        gate.set()
        await _until(lambda: mgr._reload_task is None)
        assert len(reads) == 2

    @pytest.mark.parametrize("unrelated", _UNRELATED)
    async def test_one_entry_another_process_wrote_owes_no_write(self, unrelated):
        """Its record has no whole text to compare with, which is not a mark to
        write the slot again: that would push a ``ttl_days`` expiry back."""
        middleware, mgr, backend = await self._middleware("stats")
        mgr.register_slot_policy("stats", SlotPolicy(persistent=True, ttl_days=7))
        await _change_slot(middleware, "stats", {"kael": 3, "mira": 0})
        await middleware._flush_all()
        entry = next(row for row in slot_rows("stats", {"kael": 4}) if row["slot_key"] == "kael")
        await backend.row_upsert(TABLE_APPLICATION_SLOTS, entry, ["slot_name", "slot_key"])
        await self._notified(mgr, "stats", "kael")
        assert get_store().state["application"]["stats"] == {"kael": 4, "mira": 0}

        await unrelated()
        ns = middleware._ns_application
        assert not ns.dirty_rows and (ns.task is None or ns.task.done())

    async def test_a_slot_another_process_removed_leaves_the_store(self):
        middleware, mgr, backend = await self._middleware("stats")
        await _change_slot(middleware, "stats", {"kael": 3})
        await middleware._flush_all()
        heard = self._reloads()
        await backend.row_delete(TABLE_APPLICATION_SLOTS, {"slot_name": "stats"})
        await self._notified(mgr, "stats")
        assert "stats" not in get_store().state["application"]
        assert "stats" not in mgr._slot_payloads
        assert heard == [{"slots": ["stats"]}]
        _copying_reducer("READ_SLOTS_ONLY", _read_every_slot)
        await get_store().dispatch("READ_SLOTS_ONLY", {"n": 1})
        await middleware._flush_all()
        assert await _stored_value(backend, "stats") is None

    async def test_a_slot_never_saved_here_stays_when_its_row_is_missing(self):
        middleware, mgr, backend = await self._middleware()
        await _change_slot(middleware, "draft", {"text": "only in memory"})
        await self._notified(mgr, "draft")
        mgr._on_slot_notification(TABLE_APPLICATION_SLOTS, "", False)
        await _until(lambda: mgr._reload_task is None)
        assert get_store().state["application"]["draft"] == {"text": "only in memory"}

    async def test_an_empty_key_reads_every_slot(self):
        middleware, mgr, backend = await self._middleware("stats", "prefs")
        heard = self._reloads()
        await _other_process_writes(backend, "stats", {"kael": 4})
        await _other_process_writes(backend, "prefs", {"theme": "dark"})
        await self._notified(mgr, "")
        application = get_store().state["application"]
        assert application["stats"] == {"kael": 4} and application["prefs"] == {"theme": "dark"}
        assert len(heard) == 1 and sorted(heard[0]["slots"]) == ["prefs", "stats"]

    async def test_an_unchanged_row_announces_nothing(self):
        middleware, mgr, backend = await self._middleware("stats")
        await _change_slot(middleware, "stats", {"kael": 3})
        await middleware._flush_all()
        heard = self._reloads()
        await self._notified(mgr, "stats")
        assert heard == []

    async def test_a_notification_before_the_start_is_read_after_it(self):
        backend = InMemoryBackend()
        await backend.initialize()
        mgr = PersistenceManager(
            store=get_store(), application=ApplicationPersistence(backend=backend)
        )
        mgr._on_slot_notification(TABLE_APPLICATION_SLOTS, "stats", False)
        assert mgr._reload_task is None and mgr._reload_wanted == {"stats": None}
        await _other_process_writes(backend, "stats", {"kael": 4})
        reads = _counting_reads(backend)
        await mgr.rehydrate()
        await _until(lambda: mgr._reload_task is None)
        assert len(reads) == 2
        await mgr.close()

    async def test_a_failed_read_is_tried_again(self, monkeypatch, caplog):
        monkeypatch.setattr("cascadeui.persistence.manager._RELOAD_RETRY_SECONDS", 0.01)
        middleware, mgr, backend = await self._middleware("stats")
        await _other_process_writes(backend, "stats", {"kael": 4})
        real = backend.row_select
        calls = []

        async def flaky(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise OSError("connection reset")
            return await real(*args, **kwargs)

        backend.row_select = flaky
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            await self._notified(mgr, "stats")
        assert get_store().state["application"]["stats"] == {"kael": 4}
        assert any("connection reset" in message for message in _warnings(caplog))

    async def test_an_unreadable_row_is_logged_and_left(self, caplog):
        middleware, mgr, backend = await self._middleware("stats")
        await _change_slot(middleware, "stats", {"kael": 3})
        await middleware._flush_all()
        heard = self._reloads()
        await _other_process_writes(backend, "stats", None, payload="{not json")
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            await self._notified(mgr, "stats")
        assert get_store().state["application"]["stats"] == {"kael": 3}
        assert heard == []
        assert any(
            "'stats'" in message and "unreadable" in message for message in _warnings(caplog)
        )

    async def test_a_row_saved_under_another_expiry_is_written_again(self):
        # As at a start: the row another process wrote under its own ttl_days
        # is rewritten with this process's policy by this process's next change.
        middleware, mgr, backend = await self._middleware("stats")
        await _other_process_writes(backend, "stats", {"kael": 4}, expires_at=1_800_086_400)
        await self._notified(mgr, "stats")
        assert get_store().state["application"]["stats"] == {"kael": 4}
        assert mgr._slot_payloads["stats"].whole is None
        _copying_reducer("TOUCH_UI_ONLY", _touch_ui)
        await get_store().dispatch("TOUCH_UI_ONLY", {"n": 1})
        assert middleware._ns_application.dirty_rows[("stats", "")]["expires_at"] is None

    async def test_close_stops_a_read_in_flight(self):
        middleware, mgr, backend = await self._middleware("stats")
        await _other_process_writes(backend, "stats", {"kael": 4})
        gate = asyncio.Event()
        reads = _counting_reads(backend, gate)
        mgr._on_slot_notification(TABLE_APPLICATION_SLOTS, "stats", False)
        task = mgr._reload_task
        await _until(lambda: reads)
        closing = asyncio.ensure_future(mgr.close())
        try:
            done, _ = await asyncio.wait({closing}, timeout=5)
            assert done, "close() waited for the read in flight"
        finally:
            gate.set()
            await closing
        assert task.cancelled()
        assert "stats" not in get_store().state["application"]

    async def test_a_hook_that_closes_persistence_from_the_announcement_finishes_the_close(self):
        middleware, mgr, backend = await self._middleware("stats")
        real_close = backend.close
        ended = []

        async def closing_backend():
            # A real backend's close waits on its driver, where a cancel lands.
            await asyncio.sleep(0)
            await real_close()
            ended.append(True)

        backend.close = closing_backend
        closed = []

        async def closing(action, state):
            await mgr.close()
            closed.append(mgr._closed)

        get_store().on("APPLICATION_SLOTS_RELOADED", closing)
        await _other_process_writes(backend, "stats", {"kael": 4})
        await self._notified(mgr, "stats")
        # The close clears the reload task first and finishes after it.
        await _until(lambda: closed)
        assert closed == [True]
        assert ended


# // ========================================( Slots written per key )======================================== // #


def _rows_by_key(rows):
    """Stored slot rows as ``{(slot_name, slot_key): value}``."""
    return {(row["slot_name"], row["slot_key"]): json.loads(row["payload"]) for row in rows}


class TestTwoProcessesShareTheSlotsTable:
    """Two processes on one database each write the entries they changed, so a
    write by one keeps the entries the other wrote. Before, each wrote the
    whole slot from its own memory, and the later write dropped the other
    process's people."""

    async def _process(self, backend):
        from cascadeui.state.store import StateStore

        StateStore._instance = None
        store = StateStore()
        middleware = PersistenceMiddleware(backend=backend)
        _pending_test_middleware.append(middleware)
        await setup_middleware(middleware, store=store)
        return store, middleware

    async def _scoped(self, store, user_id, **data):
        from cascadeui.state.actions import ActionCreators

        await store.dispatch(
            "SCOPED_UPDATE", ActionCreators.scoped_update("user", {"user_id": user_id}, data)
        )

    async def _stored(self, backend):
        rows = whole_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        return {row["slot_name"]: json.loads(row["payload"]) for row in rows}

    async def test_a_later_write_keeps_the_other_processs_person(self):
        """As on SQLite: no process hears the other's write."""
        _slots_module._PERSISTENT_SLOTS.add("scoped")
        backend = InMemoryBackend()
        first, first_mw = await self._process(backend)
        second, second_mw = await self._process(backend)
        await self._scoped(first, 111, theme="dark")
        await first_mw._flush_all()
        await self._scoped(second, 222, theme="light")
        await second_mw._flush_all()

        assert (await self._stored(backend))["scoped"] == {
            "user:111": {"theme": "dark"},
            "user:222": {"theme": "light"},
        }

    async def test_two_writes_waiting_at_once_both_land(self):
        """Both processes hold a write in their window when the first lands."""
        _slots_module._PERSISTENT_SLOTS.add("scoped")
        backend = InMemoryBackend()
        first, first_mw = await self._process(backend)
        second, second_mw = await self._process(backend)
        await self._scoped(first, 111, theme="dark")
        await self._scoped(second, 222, theme="light")
        await first_mw._flush_all()
        await second_mw._flush_all()

        assert (await self._stored(backend))["scoped"] == {
            "user:111": {"theme": "dark"},
            "user:222": {"theme": "light"},
        }


class TestASlotIsWrittenPerKey:
    """A saved dict slot is written as its base row and one row per key, and a
    change writes only the rows that changed."""

    async def _middleware(self, *slots, policies=None):
        backend = InMemoryBackend()
        writes = []
        real = backend.row_upsert_many

        async def recording(table, rows, key_columns):
            if table == TABLE_APPLICATION_SLOTS:
                writes.append(sorted((row["slot_name"], row["slot_key"]) for row in rows))
            return await real(table, rows, key_columns)

        backend.row_upsert_many = recording
        kwargs = {}
        if policies:
            kwargs["application"] = ApplicationPersistence(backend=backend, slots=policies)
        middleware = PersistenceMiddleware(backend=backend, **kwargs)
        _pending_test_middleware.append(middleware)
        await setup_middleware(middleware)
        _slots_module._PERSISTENT_SLOTS.update(slots)
        return middleware, backend, writes

    async def _save(self, middleware, slot, value):
        await _change_slot(middleware, slot, value)
        await middleware._flush_all()

    async def _rows(self, backend):
        return _rows_by_key(await backend.row_select(TABLE_APPLICATION_SLOTS))

    async def test_a_change_to_one_entry_writes_that_entry(self):
        middleware, backend, writes = await self._middleware("scores")
        scores = {f"user:{n}": {"wins": n} for n in range(50)}
        await self._save(middleware, "scores", scores)
        writes.clear()

        await self._save(middleware, "scores", {**scores, "user:7": {"wins": 70}})

        assert writes == [[("scores", "user:7")]]
        assert (await self._rows(backend))[("scores", "user:7")] == {"wins": 70}

    async def test_a_removed_entry_loses_its_row(self):
        middleware, backend, _ = await self._middleware("scores")
        await self._save(middleware, "scores", {"a": 1, "b": 2})
        await self._save(middleware, "scores", {"a": 1})

        assert await self._rows(backend) == {("scores", ""): {}, ("scores", "a"): 1}

    async def test_a_change_equality_cannot_see_is_written(self):
        """``1 == True``, and the two serialize differently."""
        middleware, backend, _ = await self._middleware("flags")
        await self._save(middleware, "flags", {"on": 1})
        await self._save(middleware, "flags", {"on": True})

        assert (await self._rows(backend))[("flags", "on")] is True

    async def test_the_empty_key_lives_in_the_base_row(self):
        middleware, backend, _ = await self._middleware("prefs")
        await self._save(middleware, "prefs", {"": "default", "user:1": "dark"})

        assert await self._rows(backend) == {
            ("prefs", ""): {"": "default"},
            ("prefs", "user:1"): "dark",
        }

    async def test_a_dict_that_becomes_another_value_loses_its_entries(self):
        middleware, backend, _ = await self._middleware("state")
        await self._save(middleware, "state", {"a": 1, "b": 2})
        await self._save(middleware, "state", 5)
        assert await self._rows(backend) == {("state", ""): 5}

        await self._save(middleware, "state", {"c": 3})
        assert await self._rows(backend) == {("state", ""): {}, ("state", "c"): 3}

    async def test_a_slot_removed_and_made_again_in_one_window_keeps_only_the_new_entries(self):
        middleware, backend, _ = await self._middleware("state")
        await self._save(middleware, "state", {"a": 1, "b": 2})
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        await _change_slot(middleware, "state", None)
        await _change_slot(middleware, "state", {"c": 3})
        await middleware._flush_all()

        assert await self._rows(backend) == {("state", ""): {}, ("state", "c"): 3}

    async def test_a_failed_write_lands_whole_with_the_next(self):
        middleware, backend, _ = await self._middleware("state")
        await self._save(middleware, "state", {"a": 1, "b": 2})
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        ns.retry_count = PersistenceMiddleware.MAX_RETRIES - 1
        real = backend.row_upsert_many

        async def failing(table, rows, key_columns):
            raise RuntimeError("database down")

        await _change_slot(middleware, "state", None)
        await _change_slot(middleware, "state", {"c": 3})
        backend.row_upsert_many = failing
        await middleware._flush(ns)
        backend.row_upsert_many = real
        assert "state" in ns.deleted_keys and _queued(ns) == {"state"}

        await middleware._flush(ns)
        assert await self._rows(backend) == {("state", ""): {}, ("state", "c"): 3}

    async def test_a_failed_slot_removal_runs_again_before_the_rows_after_it(self):
        middleware, backend, _ = await self._middleware("state")
        await self._save(middleware, "state", {"a": 1, "b": 2})
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        ns.retry_count = PersistenceMiddleware.MAX_RETRIES - 1

        async def failing(table, where):
            raise RuntimeError("database down")

        await _change_slot(middleware, "state", None)
        await _change_slot(middleware, "state", {"c": 3})
        backend.row_delete = failing
        await middleware._flush(ns)
        del backend.row_delete

        await middleware._flush(ns)
        assert await self._rows(backend) == {("state", ""): {}, ("state", "c"): 3}

    async def test_a_cancelled_write_lands_whole_with_the_next(self):
        middleware, backend, _ = await self._middleware("scores")
        await self._save(middleware, "scores", {"a": 1, "b": 2})
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        started = asyncio.Event()
        real = backend.row_upsert_many

        async def hangs(table, rows, key_columns):
            started.set()
            await asyncio.sleep(3600)

        await _change_slot(middleware, "scores", {"a": 10})
        backend.row_upsert_many = hangs
        task = asyncio.create_task(middleware._flush(ns))
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        backend.row_upsert_many = real

        await middleware._flush(ns)
        assert await self._rows(backend) == {("scores", ""): {}, ("scores", "a"): 10}

    async def test_a_slot_removed_during_a_failed_write_drops_its_rows(self):
        """A removal routed while the write was out is the newer change."""
        middleware, backend, _ = await self._middleware("state")
        await self._save(middleware, "state", {"a": 1})
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        ns.retry_count = PersistenceMiddleware.MAX_RETRIES - 1
        real = backend.row_upsert_many

        async def failing(table, rows, key_columns):
            await _change_slot(middleware, "state", None)
            raise RuntimeError("database down")

        await _change_slot(middleware, "state", {"a": 2})
        backend.row_upsert_many = failing
        await middleware._flush(ns)
        backend.row_upsert_many = real
        assert _queued(ns) == set() and "state" in ns.deleted_keys

        await middleware._flush(ns)
        assert await self._rows(backend) == {}

    async def test_a_slot_with_an_expiry_writes_its_base_row_with_every_change(self):
        """The base row carries the slot's expiry, so an active slot's moves on."""
        middleware, backend, writes = await self._middleware(
            "cache", "plain", policies={"cache": SlotPolicy(persistent=True, ttl_days=7)}
        )
        await self._save(middleware, "cache", {"a": 1})
        await self._save(middleware, "plain", {"a": 1})
        writes.clear()

        await self._save(middleware, "cache", {"a": 2})
        await self._save(middleware, "plain", {"a": 2})
        assert writes == [[("cache", ""), ("cache", "a")], [("plain", "a")]]
        stored = await backend.row_select(TABLE_APPLICATION_SLOTS)
        expiry = {(row["slot_name"], row["slot_key"]): row["expires_at"] for row in stored}
        assert expiry[("cache", "")] is not None
        assert expiry[("cache", "a")] is None

    async def test_the_same_key_mistake_in_every_entry_is_logged_once(self, caplog):
        middleware, _, _ = await self._middleware("scoped")
        await self._save(middleware, "scoped", {f"user:{n}": {7: "x"} for n in range(3)})

        errors = [r.getMessage() for r in caplog.records if _library_error(r)]
        assert len(errors) == 1
        assert "has the key 7 at scoped['user:0']" in errors[0]

    @staticmethod
    def _hold(middleware):
        """Keep every change waiting until the test flushes."""
        middleware._ns_application.interval = middleware._ns_application.max_age = 60.0

    async def test_removing_a_slot_leaves_another_slots_waiting_change(self):
        middleware, backend, _ = await self._middleware("cache", "scores")
        self._hold(middleware)
        await _change_slot(middleware, "cache", {"q": 1})
        await _change_slot(middleware, "scores", {"ada": 1})
        await _change_slot(middleware, "cache", None)
        await middleware._flush_all()

        assert await self._rows(backend) == {("scores", ""): {}, ("scores", "ada"): 1}

    async def test_pruning_a_slot_leaves_another_slots_waiting_change(self):
        middleware, backend, _ = await self._middleware("cache", "scores")
        await self._save(middleware, "cache", {"q": 1})
        self._hold(middleware)
        await _change_slot(middleware, "scores", {"ada": 1})
        await middleware._manager.prune_application(slot="cache")
        await middleware._flush_all()

        assert await self._rows(backend) == {("scores", ""): {}, ("scores", "ada"): 1}

    async def test_a_slot_removed_while_its_change_waits_is_not_written_back(self):
        middleware, backend, _ = await self._middleware("cache")
        await self._save(middleware, "cache", {"q": 1})
        self._hold(middleware)
        await _change_slot(middleware, "cache", {"q": 2})
        await _change_slot(middleware, "cache", None)
        await middleware._flush_all()

        assert await self._rows(backend) == {}

    async def test_removing_the_empty_key_keeps_the_rest_of_the_slot(self):
        """The base row holds the ``""`` entry, and the slot is gone without it."""
        middleware, backend, _ = await self._middleware("scores")
        await self._save(middleware, "scores", {"": "nobody", "ada": 1})
        await self._save(middleware, "scores", {"ada": 1})

        assert await self._rows(backend) == {("scores", ""): {}, ("scores", "ada"): 1}


class TestASlotRemovedWhileAChangeWaits:
    """A change is written as the entries it touched. When the slot had left
    storage meanwhile, those rows belonged to no slot, and the next start deleted
    them: everyone's saved data went, with nothing logged."""

    PEOPLE = {"kael": {"wins": 1}, "mira": {"wins": 1}, "odd\ud83d": 5}

    async def _waiting(self, *, ttl=None):
        """A stored slot with one person's change waiting, and the backend holding it."""
        backend = InMemoryBackend()
        slots = {"stats": SlotPolicy(persistent=True, ttl_days=ttl)}
        middleware = PersistenceMiddleware(
            application=ApplicationPersistence(backend=backend, slots=slots)
        )
        _pending_test_middleware.append(middleware)
        await setup_middleware(middleware)
        await _change_slot(middleware, "stats", self.PEOPLE)
        await middleware._flush_all()
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0
        return middleware, backend

    async def _changed(self, middleware):
        await _change_slot(middleware, "stats", {**self.PEOPLE, "kael": {"wins": 2}})
        return get_store().state["application"]["stats"]

    @pytest.mark.parametrize("heard", [False, True], ids=["quiet", "notified"])
    @pytest.mark.parametrize("replaced", [False, True], ids=["removed", "replaced"])
    async def test_a_slot_another_process_removed_is_stored_again_whole(self, heard, replaced):
        middleware, backend = await self._waiting()
        held = await self._changed(middleware)
        await backend.row_delete(TABLE_APPLICATION_SLOTS, {"slot_name": "stats"})
        if replaced:
            row = {"slot_name": "stats", "slot_key": "", "payload": "[1]", "schema_version": 2}
            row.update(updated_at=1_800_000_000, expires_at=None)
            await backend.row_upsert(TABLE_APPLICATION_SLOTS, row, ["slot_name", "slot_key"])
        if heard:
            manager = middleware._manager
            manager._on_slot_notification(TABLE_APPLICATION_SLOTS, "stats", False, None)
            await _until(lambda: manager._reload_task is None)
        await middleware._flush_all()

        assert await _stored_value(backend, "stats") == held

    @pytest.mark.parametrize("by", ["sweep", "prune"])
    async def test_an_expired_slot_changed_before_the_delete_keeps_everyone(self, by):
        middleware, backend = await self._waiting(ttl=7)
        for row in await backend.row_select(TABLE_APPLICATION_SLOTS, {"slot_key": ""}):
            old = {**row, "expires_at": int(time.time()) - 60}
            await backend.row_upsert(TABLE_APPLICATION_SLOTS, old, ["slot_name", "slot_key"])
        held = await self._changed(middleware)
        if by == "sweep":
            await middleware._manager._sweep_expired_slots()
        else:
            await middleware._manager.prune_application(older_than_days=0)
        await middleware._flush_all()

        assert await _stored_value(backend, "stats") == held
        [base] = await backend.row_select(TABLE_APPLICATION_SLOTS, {"slot_key": ""})
        assert base["expires_at"] > time.time()

    async def test_a_sweep_waits_for_a_write_under_way(self):
        """Between the delete of a slot's base row and that of its entries, the write's own rows went too."""
        middleware, backend = await self._waiting(ttl=7)
        order = []
        writing, finish = asyncio.Event(), asyncio.Event()
        upsert, delete = backend.row_upsert_many, backend.row_delete_where_lt

        async def slow(*args):
            writing.set()
            await finish.wait()
            order.append("written")
            return await upsert(*args)

        async def swept(*args):
            order.append("swept")
            return await delete(*args)

        backend.row_upsert_many, backend.row_delete_where_lt = slow, swept
        await self._changed(middleware)
        flushing = asyncio.create_task(middleware._flush_all())
        await writing.wait()
        sweeping = asyncio.create_task(middleware._manager._sweep_expired_slots())
        for _ in range(10):
            await asyncio.sleep(0)
        finish.set()
        await asyncio.gather(flushing, sweeping)

        assert order == ["written", "swept"]

    async def test_a_prune_by_age_from_a_persistence_hook_does_not_wait_for_itself(self):
        middleware, backend = await self._waiting(ttl=7)
        pruned = []

        async def on_flush(name, upserts, deletes):
            pruned.append(await middleware._manager.prune_application(older_than_days=0))

        middleware._manager.register_hook("on_flush", on_flush)
        await self._changed(middleware)
        await asyncio.wait_for(middleware._flush_all(), timeout=5)

        assert pruned == [0]

    async def test_a_slot_removed_and_written_again_drops_what_the_other_process_removed(self):
        """Read between the two, the slot looked gone and was kept; the entries then
        announced were read alone, so the removed one stayed in this process for good."""
        middleware, backend = await self._waiting()
        await self._changed(middleware)
        manager, hear = middleware._manager, TABLE_APPLICATION_SLOTS
        await backend.row_delete(TABLE_APPLICATION_SLOTS, {"slot_name": "stats"})
        manager._on_slot_notification(hear, "stats", False, None)
        await _until(lambda: manager._reload_task is None)
        for key, payload in (("", "{}"), ("zoe", "7")):
            row = {"slot_name": "stats", "slot_key": key, "payload": payload}
            row.update(schema_version=2, updated_at=1_800_000_000, expires_at=None)
            await backend.row_upsert(TABLE_APPLICATION_SLOTS, row, ["slot_name", "slot_key"])
            manager._on_slot_notification(hear, "stats", False, key)
        await _until(lambda: manager._reload_task is None)
        await middleware._flush_all()

        # This process's own change stays; the rest is what the other one wrote.
        expected = {"kael": {"wins": 2}, "zoe": 7}
        assert get_store().state["application"]["stats"] == expected
        assert await _stored_value(backend, "stats") == expected

    @pytest.mark.parametrize("calls", [0, 1, 2, 3, 4])
    @pytest.mark.parametrize("to", ["plain", "entries"])
    async def test_a_process_killed_as_a_slot_changes_shape_leaves_one_of_the_two(self, to, calls):
        """The old rows went before the new ones were written, so a kill between the
        calls left neither value."""
        middleware, backend = await self._waiting()
        # One call per row, as on a backend with no row_upsert_many().
        backend.row_upsert_many = None
        values = [{"kael": 1, "mira": 2}, "closed"]
        before, after = values if to == "plain" else reversed(values)
        await _change_slot(middleware, "stats", before)
        await middleware._flush_all()
        left = calls
        for name in ("row_upsert", "row_delete"):

            async def dying(*args, real=getattr(backend, name)):
                nonlocal left
                if left == 0:
                    raise ConnectionError("the process is gone")
                left -= 1
                return await real(*args)

            setattr(backend, name, dying)
        await _change_slot(middleware, "stats", after)
        await middleware._flush_all()

        parsed, _ = _parse_slot_rows(await backend.row_select(TABLE_APPLICATION_SLOTS))
        assert [value for _, value, _ in parsed] in ([before], [after])

    async def test_a_slot_changing_shape_clears_what_the_old_value_left(self):
        middleware, backend = await self._waiting()

        await _change_slot(middleware, "stats", "closed")
        await middleware._flush_all()
        [row] = await backend.row_select(TABLE_APPLICATION_SLOTS)
        assert (row["slot_key"], row["payload"]) == ("", '"closed"')

        await _change_slot(middleware, "stats", {"zoe": 1})
        await middleware._flush_all()
        assert await _stored_value(backend, "stats") == {"zoe": 1}

    async def test_a_slot_still_stored_is_written_as_the_entry_that_changed(self):
        middleware, backend = await self._waiting()
        await self._changed(middleware)
        wrote = []
        upsert = backend.row_upsert_many

        async def recorded(table, rows, key_columns):
            wrote.extend(row["slot_key"] for row in rows)
            return await upsert(table, rows, key_columns)

        backend.row_upsert_many = recorded
        await middleware._flush_all()

        assert wrote == ["kael"]


class TestAnEntryAnotherProcessChangedIsReadBack:
    """A notification names the slot's row written, and the read-back reads and
    takes that entry; only an entry with this process's own write waiting is
    left as it is."""

    async def _middleware(self, *slots, policies=None):
        backend = InMemoryBackend()
        kwargs = {}
        if policies:
            kwargs["application"] = ApplicationPersistence(backend=backend, slots=policies)
        middleware = PersistenceMiddleware(backend=backend, **kwargs)
        _pending_test_middleware.append(middleware)
        _slots_module._PERSISTENT_SLOTS.update(slots)
        await setup_middleware(middleware)
        return middleware, middleware._manager, backend

    async def _notified(self, mgr, key, *entries):
        """Tell the manager another process wrote ``entries`` of ``key``, then wait for the read."""
        # They arrive together: an eager read of an in-memory backend never
        # suspends, so it would finish each one before the next is told.
        with lazy_tasks():
            for entry in entries or (None,):
                mgr._on_slot_notification(TABLE_APPLICATION_SLOTS, key, False, entry)
        await _until(lambda: mgr._reload_task is None)

    async def _another_writes_entry(self, backend, slot, key, value):
        await backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": slot,
                "slot_key": key,
                "payload": json.dumps(value),
                "schema_version": 2,
                "updated_at": 1_800_000_000,
                "expires_at": None,
            },
            ["slot_name", "slot_key"],
        )

    def _held(self, middleware):
        ns = middleware._ns_application
        ns.interval = ns.max_age = 60.0

    @pytest.mark.parametrize("entry", ["kael", None], ids=["entry", "slot"])
    async def test_another_persons_entry_is_taken_while_this_process_waits(self, entry):
        """Before, a slot with any write of this process waiting was skipped
        whole, so another person's change stayed out of memory."""
        middleware, mgr, backend = await self._middleware("stats")
        await _change_slot(middleware, "stats", {"kael": 1, "mira": 1})
        await middleware._flush_all()
        self._held(middleware)
        await _change_slot(middleware, "stats", {"kael": 1, "mira": 2})
        await self._another_writes_entry(backend, "stats", "kael", 7)

        await self._notified(mgr, "stats", entry)

        assert get_store().state["application"]["stats"] == {"kael": 7, "mira": 2}
        await middleware._flush_all()
        assert await _stored_value(backend, "stats") == {"kael": 7, "mira": 2}

    async def test_an_entry_named_is_read_alone(self):
        middleware, mgr, backend = await self._middleware("stats")
        await _change_slot(middleware, "stats", {f"user:{n}": n for n in range(20)})
        await middleware._flush_all()
        await self._another_writes_entry(backend, "stats", "user:3", 30)
        reads = _counting_reads(backend)

        await self._notified(mgr, "stats", "user:3")

        assert reads == [(TABLE_APPLICATION_SLOTS, {"slot_name": "stats", "slot_key": "user:3"})]
        assert get_store().state["application"]["stats"]["user:3"] == 30

    async def test_an_entry_removed_elsewhere_leaves_memory(self):
        middleware, mgr, backend = await self._middleware("stats")
        await _change_slot(middleware, "stats", {"kael": 1, "mira": 1})
        await middleware._flush_all()
        await backend.row_delete(
            TABLE_APPLICATION_SLOTS, {"slot_name": "stats", "slot_key": "kael"}
        )

        await self._notified(mgr, "stats", "kael")

        assert get_store().state["application"]["stats"] == {"mira": 1}

    async def test_many_entries_of_one_slot_are_read_as_the_slot(self):
        from cascadeui.persistence import manager as manager_module

        middleware, mgr, backend = await self._middleware("stats")
        count = manager_module._ENTRY_READS_MAX + 1
        await _change_slot(middleware, "stats", {f"user:{n}": 0 for n in range(count)})
        await middleware._flush_all()
        for n in range(count):
            await self._another_writes_entry(backend, "stats", f"user:{n}", 1)
        reads = _counting_reads(backend)

        await self._notified(mgr, "stats", *(f"user:{n}" for n in range(count)))

        assert reads == [(TABLE_APPLICATION_SLOTS, {"slot_name": "stats"})]
        assert set(get_store().state["application"]["stats"].values()) == {1}

    @pytest.mark.parametrize("waiting, whole", [(4, False), (5, True)])
    async def test_a_larger_slot_reads_more_entries_one_by_one(self, monkeypatch, waiting, whole):
        """One select each wins up to a share of the slot's entries: a fixed
        cutoff read a large slot whole for a few dozen changes."""
        from cascadeui.persistence import manager as manager_module

        monkeypatch.setattr(manager_module, "_ENTRY_READS_MAX", 2)
        monkeypatch.setattr(manager_module, "_ENTRY_READS_SHARE", 5)
        middleware, mgr, backend = await self._middleware("stats")
        await _change_slot(middleware, "stats", {f"user:{n}": 0 for n in range(20)})
        await middleware._flush_all()
        for n in range(waiting):
            await self._another_writes_entry(backend, "stats", f"user:{n}", 1)
        reads = _counting_reads(backend)

        await self._notified(mgr, "stats", *(f"user:{n}" for n in range(waiting)))

        whole_reads = [r for r in reads if r[1:] == ({"slot_name": "stats"},)]
        assert len(whole_reads) == (1 if whole else 0)
        assert len(reads) == (1 if whole else waiting)
        assert get_store().state["application"]["stats"] == {
            f"user:{n}": int(n < waiting) for n in range(20)
        }

    async def test_the_base_row_read_back_carries_the_empty_key_and_the_expiry(self):
        middleware, mgr, backend = await self._middleware(
            "cache", policies={"cache": SlotPolicy(persistent=True, ttl_days=7)}
        )
        await _change_slot(middleware, "cache", {"": "old", "q": 1})
        await middleware._flush_all()
        expires_at = 1_900_000_000
        await backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": "cache",
                "slot_key": "",
                "payload": json.dumps({"": "new"}),
                "schema_version": 2,
                "updated_at": expires_at - 7 * 86400,
                "expires_at": expires_at,
            },
            ["slot_name", "slot_key"],
        )

        await self._notified(mgr, "cache", "")

        assert get_store().state["application"]["cache"] == {"": "new", "q": 1}
        assert mgr._slot_expiry["cache"] == expires_at

    async def test_a_change_after_entries_were_taken_writes_its_own_entry(self):
        """The slot's whole text is unknown once entries are taken, and the next
        change is compared entry by entry."""
        middleware, mgr, backend = await self._middleware("stats")
        await _change_slot(middleware, "stats", {"kael": 1, "mira": 1})
        await middleware._flush_all()
        await self._another_writes_entry(backend, "stats", "kael", 7)
        await self._notified(mgr, "stats", "kael")
        writes = []
        real = backend.row_upsert_many

        async def recording(table, rows, key_columns):
            writes.extend((row["slot_name"], row["slot_key"]) for row in rows)
            return await real(table, rows, key_columns)

        backend.row_upsert_many = recording
        await _change_slot(
            middleware, "stats", {**get_store().state["application"]["stats"], "mira": 3}
        )
        await middleware._flush_all()

        assert writes == [("stats", "mira")]
        assert await _stored_value(backend, "stats") == {"kael": 7, "mira": 3}

    async def test_a_change_back_to_the_text_last_stored_is_written(self):
        """After taking another process's entry, a change that brings the slot
        back to what this process last stored is still a change."""
        middleware, mgr, backend = await self._middleware("stats")
        await _change_slot(middleware, "stats", {"kael": 1, "mira": 1})
        await middleware._flush_all()
        await self._another_writes_entry(backend, "stats", "kael", 7)
        await self._notified(mgr, "stats", "kael")

        await _change_slot(middleware, "stats", {"kael": 1, "mira": 1})
        await middleware._flush_all()

        assert await _stored_value(backend, "stats") == {"kael": 1, "mira": 1}

    async def _saved(self, *slots, **values):
        """A middleware holding ``values`` as saved, whose later writes wait for a flush."""
        middleware, mgr, backend = await self._middleware(*(slots or values))
        for slot, value in values.items():
            await _change_slot(middleware, slot, value)
        await middleware._flush_all()
        middleware._ns_application.interval = middleware._ns_application.max_age = 60.0
        return middleware, mgr, backend

    @staticmethod
    def _held(slot):
        return get_store().state["application"].get(slot)

    async def test_every_entry_named_is_taken(self):
        _, mgr, backend = await self._saved(stats={"ada": 1, "bo": 1, "cy": 1})
        await self._another_writes_entry(backend, "stats", "ada", 7)
        await self._another_writes_entry(backend, "stats", "bo", 8)

        await self._notified(mgr, "stats", "ada", "bo")

        assert self._held("stats") == {"ada": 7, "bo": 8, "cy": 1}

    async def test_an_entry_heard_while_its_slot_waits_to_be_read_whole_joins_that_read(self):
        _, mgr, backend = await self._saved(stats={"ada": 1, "bo": 1})
        await self._another_writes_entry(backend, "stats", "ada", 7)

        await self._notified(mgr, "stats", None, "ada")

        assert self._held("stats") == {"ada": 7, "bo": 1}

    async def test_an_entry_removed_elsewhere_and_put_back_here_is_saved_again(self):
        """The same value as before, which the record of what is stored would skip."""
        middleware, mgr, backend = await self._saved(stats={"ada": 1, "bo": 1})
        await backend.row_delete(TABLE_APPLICATION_SLOTS, {"slot_name": "stats", "slot_key": "ada"})
        await self._notified(mgr, "stats", "ada")
        assert self._held("stats") == {"bo": 1}

        await _change_slot(middleware, "stats", {"bo": 1, "ada": 1})
        await middleware._flush_all()

        assert await _stored_value(backend, "stats") == {"ada": 1, "bo": 1}

    @pytest.mark.parametrize("entry", ["ada", None], ids=["entry", "whole"])
    async def test_a_write_waiting_in_another_slot_holds_nothing_back(self, entry):
        middleware, mgr, backend = await self._saved(stats={"ada": 1}, notes={"ada": 1})
        await _change_slot(middleware, "notes", {"ada": 2})
        await self._another_writes_entry(backend, "stats", "ada", 7)

        await self._notified(mgr, "stats", entry)

        assert self._held("stats") == {"ada": 7} and self._held("notes") == {"ada": 2}

    @pytest.mark.parametrize("heard", ["entry", "whole", "everything"])
    async def test_a_slot_removed_here_is_not_read_back(self, heard):
        middleware, mgr, backend = await self._saved(stats={"ada": 1})
        await _change_slot(middleware, "stats", None)
        await self._another_writes_entry(backend, "stats", "ada", 7)

        # A listener that reconnected names no slot, and every slot is read.
        await self._notified(
            mgr, "" if heard == "everything" else "stats", "ada" if heard == "entry" else None
        )

        assert self._held("stats") is None

    @pytest.mark.parametrize("entry", ["ada", None], ids=["entry", "whole"])
    async def test_a_slot_removed_here_during_the_read_stays_removed(self, entry):
        middleware, mgr, backend = await self._saved(stats={"ada": 1})
        await self._another_writes_entry(backend, "stats", "ada", 7)
        select = backend.row_select

        async def removed_meanwhile(table, where=None):
            rows = await select(table, where)
            await _change_slot(middleware, "stats", None)
            return rows

        backend.row_select = removed_meanwhile
        await self._notified(mgr, "stats", entry)

        assert self._held("stats") is None

    async def test_entries_waiting_on_the_base_row_are_kept(self):
        """A key no row can hold is saved in the base row, so its change waits there."""
        cut = "cut\ud83d"
        middleware, mgr, backend = await self._saved(stats={cut: "old", "ada": 1})
        await _change_slot(middleware, "stats", {cut: "mine", "ada": 1})
        await self._another_writes_entry(backend, "stats", "ada", 7)

        await self._notified(mgr, "stats")

        assert self._held("stats") == {cut: "mine", "ada": 7}

    async def test_a_slot_another_process_replaced_or_removed_follows(self):
        _, mgr, backend = await self._saved(stats={"ada": 1}, notes={"ada": 1})
        for slot in ("stats", "notes"):
            await backend.row_delete(TABLE_APPLICATION_SLOTS, {"slot_name": slot})
        await self._another_writes_entry(backend, "stats", "", 5)

        await self._notified(mgr, "stats", "")
        await self._notified(mgr, "notes", "")

        assert self._held("stats") == 5
        assert "notes" not in get_store().state["application"]

    async def test_the_empty_key_removed_elsewhere_leaves_memory(self):
        _, mgr, backend = await self._saved(stats={"": "nobody", "ada": 1})
        await self._another_writes_entry(backend, "stats", "", {})

        await self._notified(mgr, "stats", "")

        assert self._held("stats") == {"ada": 1}
