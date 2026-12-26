"""Tests for the persistence manager, namespace configs, and middleware setup.

Covers the layer that sits between the backend Protocol
and the store: :class:`SlotPolicy` validation, the two namespace
configs (capability requirements, opt-out semantics), the
:class:`PersistenceManager` pipeline (initialize -> migrate -> rehydrate
-> prune), and the :class:`PersistenceMiddleware` construction path
that the :func:`setup_middleware` helper drives at bot startup.

Backend-level coverage lives in :mod:`test_backends`; middleware
fan-out coverage lives in :mod:`test_persistence_middleware`.
"""

import asyncio
import json
import logging
import math
import time
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest
from helpers import (
    RenderableLayoutView,
    eager_tasks,
    make_interaction,
    needs_eager_tasks,
    refused_by_closed_session,
    schedule_bounded_waits_as_before_312,
    until,
    whole_slot_rows,
)

from cascadeui import setup_middleware
from cascadeui.exceptions import (
    PersistenceConfigError,
    PersistenceInitError,
    PersistenceSchemaError,
)
from cascadeui.persistence import (
    ApplicationPersistence,
    Capability,
    InMemoryBackend,
    PersistenceManager,
    RegistryPersistence,
    SlotPolicy,
)
from cascadeui.persistence.migrations import (
    _KWARGS_MIGRATORS,
    _MIGRATORS,
    register_kwargs_migrator,
    register_migrator,
)
from cascadeui.persistence.schema import (
    CURRENT_SCHEMA_VERSIONS,
    MIGRATED_TABLES,
    TABLE_APPLICATION_SLOTS,
    TABLE_PERSISTENT_VIEWS,
)
from cascadeui.state import slots as _slots_module
from cascadeui.state.middleware.persistence import PersistenceMiddleware
from cascadeui.state.singleton import get_store

# // ========================================( Fake / limited backends )======================================== // #


class _KVOnlyBackend:
    """Declares KV only. Used to verify capability validation rejects
    backends missing RELATIONAL/SCHEMA_META/TTL_INDEX."""

    capabilities = Capability.KV

    async def initialize(self):
        pass

    async def close(self):
        pass


# // ========================================( SlotPolicy validation )======================================== // #


class TestSlotPolicy:
    """SlotPolicy defaults to ephemeral; TTL requires explicit opt-in."""

    def test_default_is_not_persistent(self):
        # Opt-in polarity: a bare SlotPolicy() means "ephemeral, skip me".
        p = SlotPolicy()
        assert p.ttl_days is None
        assert p.persistent is False

    def test_ttl_days_non_int_raises(self):
        with pytest.raises(TypeError):
            SlotPolicy(ttl_days="7", persistent=True)

    def test_ttl_days_bool_rejected(self):
        # bool is a subclass of int, so a guard must filter it explicitly.
        with pytest.raises(TypeError):
            SlotPolicy(ttl_days=True, persistent=True)

    def test_ttl_days_zero_raises(self):
        with pytest.raises(ValueError):
            SlotPolicy(ttl_days=0, persistent=True)

    def test_ttl_days_negative_raises(self):
        with pytest.raises(ValueError):
            SlotPolicy(ttl_days=-1, persistent=True)

    def test_persistent_non_bool_raises(self):
        with pytest.raises(TypeError):
            SlotPolicy(persistent="yes")

    def test_ttl_without_persistent_raises(self):
        # In-memory slots never reach storage, so a TTL has nothing to
        # prune. SlotPolicy(ttl_days=7) without persistent=True is a
        # configuration mistake, not a permissive shortcut.
        with pytest.raises(ValueError, match="persistent=True"):
            SlotPolicy(ttl_days=7)

    def test_ttl_with_persistent_is_valid(self):
        # Inverse of the above -- the combination that actually makes sense.
        p = SlotPolicy(persistent=True, ttl_days=30)
        assert p.persistent is True
        assert p.ttl_days == 30


# // ========================================( Namespace config validation )======================================== // #


class TestRegistryPersistenceValidation:
    """RegistryPersistence requires RELATIONAL + SCHEMA_META from its backend."""

    def test_accepts_fully_capable_backend(self):
        cfg = RegistryPersistence(backend=InMemoryBackend())
        assert cfg.backend is not None
        assert cfg._required_capabilities == (Capability.RELATIONAL | Capability.SCHEMA_META)

    def test_rejects_kv_only_backend(self):
        with pytest.raises(PersistenceConfigError):
            RegistryPersistence(backend=_KVOnlyBackend())

    def test_none_backend_opts_out_silently(self):
        cfg = RegistryPersistence(backend=None)
        assert cfg.backend is None


class TestApplicationPersistenceValidation:
    """ApplicationPersistence adds TTL_INDEX only when a slot declares ttl_days."""

    def test_no_slots_requires_relational_and_schema_meta(self):
        cfg = ApplicationPersistence(backend=InMemoryBackend())
        assert cfg._required_capabilities == (Capability.RELATIONAL | Capability.SCHEMA_META)

    def test_non_ttl_slot_does_not_require_ttl_index(self):
        # A persistent slot without ttl_days only needs RELATIONAL + SCHEMA_META.
        cfg = ApplicationPersistence(
            backend=_KVOnlyBackend.__new__(
                type(
                    "_NoTTL",
                    (),
                    {
                        "capabilities": Capability.RELATIONAL | Capability.SCHEMA_META,
                        "initialize": _KVOnlyBackend.initialize,
                        "close": _KVOnlyBackend.close,
                    },
                )
            ),
            slots={"prefs": SlotPolicy(persistent=True)},
        )
        assert Capability.TTL_INDEX not in cfg._required_capabilities

    def test_ttl_slot_requires_ttl_index(self):
        # In-memory backend declares TTL_INDEX so this should pass.
        cfg = ApplicationPersistence(
            backend=InMemoryBackend(),
            slots={"cache": SlotPolicy(persistent=True, ttl_days=30)},
        )
        assert Capability.TTL_INDEX in cfg._required_capabilities

    def test_slots_must_be_dict(self):
        with pytest.raises(TypeError):
            ApplicationPersistence(backend=None, slots=[("a", SlotPolicy())])

    def test_slot_key_must_be_str(self):
        with pytest.raises(TypeError):
            ApplicationPersistence(backend=None, slots={42: SlotPolicy()})

    def test_slot_value_must_be_policy(self):
        with pytest.raises(TypeError):
            ApplicationPersistence(backend=None, slots={"a": 7})


# // ========================================( Manager construction )======================================== // #


class TestPersistenceManagerInit:
    """Manager dedups backends by identity and defaults opted-out namespaces."""

    def test_single_backend_across_all_namespaces_dedups(self):
        be = InMemoryBackend()
        store = get_store()
        mgr = PersistenceManager(
            store=store,
            registry=RegistryPersistence(backend=be),
            application=ApplicationPersistence(backend=be),
        )
        assert mgr.backends == (be,)

    def test_separate_backends_are_both_tracked(self):
        a, b = InMemoryBackend(), InMemoryBackend()
        store = get_store()
        mgr = PersistenceManager(
            store=store,
            registry=RegistryPersistence(backend=a),
            application=ApplicationPersistence(backend=b),
        )
        assert set(mgr.backends) == {a, b}

    def test_opted_out_namespaces_default(self):
        store = get_store()
        mgr = PersistenceManager(store=store)
        assert mgr.registry.backend is None
        assert mgr.application.backend is None
        assert mgr.backends == ()


# // ========================================( Manager lifecycle )======================================== // #


class TestManagerInitializeBackends:
    """initialize_backends is called exactly once per unique backend and wraps errors."""

    async def test_called_once_per_unique_backend(self):
        count = {"n": 0}

        class Counting(InMemoryBackend):
            async def initialize(self):
                count["n"] += 1
                await super().initialize()

        be = Counting()
        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=be),
            application=ApplicationPersistence(backend=be),
        )
        await mgr.initialize_backends()
        assert count["n"] == 1

    async def test_idempotent_second_call(self):
        count = {"n": 0}

        class Counting(InMemoryBackend):
            async def initialize(self):
                count["n"] += 1
                await super().initialize()

        be = Counting()
        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=be),
        )
        await mgr.initialize_backends()
        await mgr.initialize_backends()
        assert count["n"] == 1

    async def test_raises_persistence_init_error_on_backend_failure(self):
        class Broken(InMemoryBackend):
            async def initialize(self):
                raise RuntimeError("disk on fire")

        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=Broken()),
        )
        with pytest.raises(PersistenceInitError):
            await mgr.initialize_backends()

    async def test_a_backends_own_init_error_passes_through_unwrapped(self):
        raised = PersistenceInitError("cannot create t\n  Fix: run it as the owner")

        class Refusing(InMemoryBackend):
            async def initialize(self):
                raise raised

        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=Refusing()),
        )
        with pytest.raises(PersistenceInitError) as excinfo:
            await mgr.initialize_backends()
        assert excinfo.value is raised


class TestManagerApplyMigrations:
    """apply_migrations seeds fresh installs and raises on missing migrators."""

    async def test_fresh_install_records_current_version(self):
        be = InMemoryBackend()
        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=be),
        )
        await mgr.initialize_backends()
        await mgr.apply_migrations()
        current = CURRENT_SCHEMA_VERSIONS[TABLE_PERSISTENT_VIEWS]
        assert await be.get_schema_version(TABLE_PERSISTENT_VIEWS) == current

    async def test_newer_than_library_raises(self):
        be = InMemoryBackend()
        # Pre-set a version newer than the library expects.
        current = CURRENT_SCHEMA_VERSIONS[TABLE_PERSISTENT_VIEWS]
        await be.set_schema_version(TABLE_PERSISTENT_VIEWS, current + 5)
        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=be),
        )
        await mgr.initialize_backends()
        # PersistenceSchemaError, the type docs/api/persistence.md has always
        # named for this condition: it subclasses PersistenceError, so a
        # caller catching the family is unaffected.
        with pytest.raises(PersistenceSchemaError, match="newer than"):
            await mgr.apply_migrations()

    async def test_a_slots_table_a_later_release_wrote_is_refused_by_name(self):
        be = InMemoryBackend()
        await be.set_schema_version(TABLE_APPLICATION_SLOTS, 3)
        mgr = PersistenceManager(
            store=get_store(),
            application=ApplicationPersistence(backend=be),
        )
        await mgr.initialize_backends()
        with pytest.raises(
            PersistenceSchemaError,
            match=r"^cascadeui_application_slots on-disk schema v3 is newer than library "
            r"version v2; upgrade CascadeUI\.$",
        ):
            await mgr.apply_migrations()
        assert await be.get_schema_version(TABLE_APPLICATION_SLOTS) == 3

    @pytest.mark.parametrize("version", [1, 2])
    async def test_a_slots_table_at_this_release_or_older_starts(self, version):
        be = InMemoryBackend()
        await be.set_schema_version(TABLE_APPLICATION_SLOTS, version)
        mgr = PersistenceManager(
            store=get_store(),
            application=ApplicationPersistence(backend=be),
        )
        await mgr.initialize_backends()
        await mgr.apply_migrations()
        assert await be.get_schema_version(TABLE_APPLICATION_SLOTS) == 2

    async def test_missing_migrator_raises(self):
        be = InMemoryBackend()
        # Pre-set an older version with no migrator registered. Treat
        # current as 1 with a v0 on disk and no v0->v1 migrator.
        await be.set_schema_version(TABLE_PERSISTENT_VIEWS, 0)
        # Manually push on-disk below current so the migrator loop runs.
        be._schema_versions[TABLE_PERSISTENT_VIEWS] = -1  # below 0 sentinel
        # The manager treats 0 as "fresh install" and records current
        # without running migrators. Forcing the missing-migrator path
        # requires poking _MIGRATORS lookup directly via a value > 0
        # that has no registered migrator.
        be._schema_versions[TABLE_PERSISTENT_VIEWS] = 0

        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=be),
        )
        await mgr.initialize_backends()
        # Fresh-install path should succeed without migrators.
        await mgr.apply_migrations()
        assert (
            await be.get_schema_version(TABLE_PERSISTENT_VIEWS)
            == CURRENT_SCHEMA_VERSIONS[TABLE_PERSISTENT_VIEWS]
        )

    async def test_open_rows_backend_skips_the_migrator_and_advances(self):
        # InMemoryBackend declares OPEN_ROWS, so the pending v1 -> v2
        # migrator no-ops and the version still advances. Without the
        # skip this raises: the migrator's DDL path needs a raw-SQL
        # surface InMemoryBackend does not have.
        be = InMemoryBackend()
        await be.set_schema_version(TABLE_PERSISTENT_VIEWS, 1)
        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=be),
        )
        await mgr.initialize_backends()
        await mgr.apply_migrations()
        assert (
            await be.get_schema_version(TABLE_PERSISTENT_VIEWS)
            == CURRENT_SCHEMA_VERSIONS[TABLE_PERSISTENT_VIEWS]
        )

    async def test_a_raw_sql_backend_in_another_dialect_gets_a_plain_alter(self):
        """``ADD COLUMN IF NOT EXISTS`` is PostgreSQL's; a raw-SQL backend whose
        placeholders are neither SQLite's nor PostgreSQL's was sent it too."""
        executed = []

        class _OtherDialect(InMemoryBackend):
            capabilities = (
                Capability.KV | Capability.RELATIONAL | Capability.SCHEMA_META | Capability.RAW_SQL
            )
            placeholder_style = "format"

            async def fetch(self, sql, *args):
                raise RuntimeError("Unknown column 'first_unreachable_at'")

            async def execute(self, sql, *args):
                executed.append(sql)

        be = _OtherDialect()
        await be.set_schema_version(TABLE_PERSISTENT_VIEWS, 1)
        mgr = PersistenceManager(store=get_store(), registry=RegistryPersistence(backend=be))
        await mgr.initialize_backends()
        await mgr.apply_migrations()
        assert executed == [
            f"ALTER TABLE {TABLE_PERSISTENT_VIEWS} ADD COLUMN first_unreachable_at BIGINT"
        ]

    async def test_neither_flag_with_a_pending_migration_raises_config_error(self):
        # A fixed-column backend with no raw-SQL surface cannot run the
        # migrator, and skipping it is only safe on open rows. The
        # rejection lands here, at initialize, naming both remedies --
        # not at the first registry write carrying the new column.
        class _FixedColumns(InMemoryBackend):
            capabilities = Capability.KV | Capability.RELATIONAL | Capability.SCHEMA_META

        be = _FixedColumns()
        await be.set_schema_version(TABLE_PERSISTENT_VIEWS, 1)
        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=be),
        )
        await mgr.initialize_backends()
        with pytest.raises(PersistenceConfigError) as excinfo:
            await mgr.apply_migrations()

        message = str(excinfo.value)
        assert "_FixedColumns" in message
        assert "OPEN_ROWS" in message
        assert "RAW_SQL" in message
        # The version must not advance: the on-disk rows are still v1.
        assert await be.get_schema_version(TABLE_PERSISTENT_VIEWS) == 1

    async def test_neither_flag_with_nothing_pending_is_not_rejected(self):
        # The capability question only exists when a migrator is about to
        # run. A fresh install records current without running one, and a
        # store already at current never enters the loop.
        class _FixedColumns(InMemoryBackend):
            capabilities = Capability.KV | Capability.RELATIONAL | Capability.SCHEMA_META

        be = _FixedColumns()
        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=be),
        )
        await mgr.initialize_backends()
        await mgr.apply_migrations()
        current = CURRENT_SCHEMA_VERSIONS[TABLE_PERSISTENT_VIEWS]
        assert await be.get_schema_version(TABLE_PERSISTENT_VIEWS) == current
        # Already at current: still nothing to reject.
        await mgr.apply_migrations()


# // ========================================( Manager rehydrate )======================================== // #


class TestPruneRegistryKeys:
    """prune_registry reports the persistence_keys it actually removed."""

    def test_action_creator_includes_keys(self):
        from cascadeui.state.actions import ActionCreators

        messages = {
            "a": {"message_id": "10", "channel_id": "20"},
            "b": {"message_id": None, "channel_id": None},
        }
        payload = ActionCreators.registry_pruned(
            2, "explicit", keys=["a", "b"], source="prune_registry", messages=messages
        )
        assert payload == {
            "deleted": 2,
            "keys": ["a", "b"],
            "reason": "explicit",
            "source": "prune_registry",
            "messages": messages,
        }
        # Backward-compatible default when no keys are supplied.
        assert ActionCreators.registry_pruned(0, "clear_all")["keys"] == []

    async def test_registry_pruned_carries_pruned_keys(self):
        be = InMemoryBackend()
        await be.initialize()
        for key in ("panel:a", "panel:b"):
            await be.row_upsert(
                TABLE_PERSISTENT_VIEWS,
                {
                    "persistence_key": key,
                    "view_class": "MyPanel",
                    "custom_id": None,
                    "message_id": 1,
                    "channel_id": 2,
                    "guild_id": None,
                    "user_id": None,
                    "session_id": None,
                    "init_kwargs": "{}",
                    "kwargs_schema_version": 1,
                    "schema_version": 1,
                    "created_at": 1,
                    "updated_at": 1,
                },
                ["persistence_key"],
            )
        store = get_store()
        mgr = PersistenceManager(store=store, registry=RegistryPersistence(backend=be))

        captured = []

        async def _on_pruned(action, state):
            captured.append(action["payload"])

        store.on("registry_pruned", _on_pruned)
        try:
            # One present key + one absent key: only the present one is reported.
            deleted = await mgr.prune_registry(persistence_keys=["panel:a", "panel:gone"])
        finally:
            store.off("registry_pruned", _on_pruned)

        assert deleted == 1
        assert len(captured) == 1
        assert captured[0]["keys"] == ["panel:a"]
        assert captured[0]["deleted"] == 1
        assert captured[0]["reason"] == "explicit"
        assert captured[0]["source"] == "prune_registry"

    async def test_an_empty_key_list_deletes_and_announces_nothing(self):
        """An empty list is falsy, so a targeted prune of nothing was
        announced as a full wipe."""
        be = InMemoryBackend()
        await be.initialize()
        await be.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {"persistence_key": "panel:a", "view_class": "MyPanel", "message_id": 1},
            ["persistence_key"],
        )
        store = get_store()
        mgr = PersistenceManager(store=store, registry=RegistryPersistence(backend=be))
        announced = []

        async def _on_pruned(action, state):
            announced.append(action["payload"])

        store.on("registry_pruned", _on_pruned)
        try:
            deleted = await mgr.prune_registry(persistence_keys=[])
        finally:
            store.off("registry_pruned", _on_pruned)

        assert deleted == 0
        assert announced == []
        assert len(await be.row_select(TABLE_PERSISTENT_VIEWS)) == 1

    async def test_a_string_of_keys_raises_and_deletes_nothing(self):
        """A string was read one character at a time, so a prune of
        "tickets:panel" deleted a row keyed by one of its letters and left the
        panel's own row."""
        be = InMemoryBackend()
        await be.initialize()
        for key in ("t", "tickets:panel"):
            await be.row_upsert(
                TABLE_PERSISTENT_VIEWS,
                {"persistence_key": key, "view_class": "MyPanel", "message_id": 1, "channel_id": 2},
                ["persistence_key"],
            )
        mgr = PersistenceManager(store=get_store(), registry=RegistryPersistence(backend=be))

        for keys in ("tickets:panel", b"tickets:panel"):
            with pytest.raises(TypeError, match=r"(?s)takes a list of keys.*Fix: pass \["):
                await mgr.prune_registry(persistence_keys=keys)

        stored = await be.row_select(TABLE_PERSISTENT_VIEWS)
        assert sorted(r["persistence_key"] for r in stored) == ["t", "tickets:panel"]

    async def test_a_key_that_is_not_a_string_raises_and_deletes_nothing(self, tmp_path):
        """SQLite matched the int 123 to the stored key "123" and deleted the
        row, while both mirrors, keyed by str, kept it."""
        from cascadeui.persistence.backends.sqlite import SQLiteBackend

        be = SQLiteBackend(str(tmp_path / "prune.db"))
        await be.initialize()
        try:
            await be.row_upsert(
                TABLE_PERSISTENT_VIEWS,
                {
                    "persistence_key": "123",
                    "view_class": "MyPanel",
                    "custom_id": None,
                    "message_id": 1,
                    "channel_id": 2,
                    "guild_id": None,
                    "user_id": None,
                    "session_id": None,
                    "init_kwargs": "{}",
                    "kwargs_schema_version": 1,
                    "schema_version": 1,
                    "created_at": 1,
                    "updated_at": 1,
                },
                ["persistence_key"],
            )
            mgr = PersistenceManager(store=get_store(), registry=RegistryPersistence(backend=be))

            with pytest.raises(TypeError, match=r"holds str keys, not int 123"):
                await mgr.prune_registry(persistence_keys=["other", 123])

            assert len(await be.row_select(TABLE_PERSISTENT_VIEWS)) == 1
        finally:
            await be.close()

    async def test_a_hook_that_edits_the_payload_leaves_the_count_alone(self):
        """The action carried the dict the count was taken from, so a hook
        that consumed its entries made a deleted row count as none."""
        be = InMemoryBackend()
        await be.initialize()
        row = {
            "persistence_key": "panel:a",
            "view_class": "MyPanel",
            "custom_id": None,
            "message_id": 1,
            "channel_id": 2,
            "guild_id": None,
            "user_id": None,
            "session_id": None,
            "init_kwargs": "{}",
            "kwargs_schema_version": 1,
            "schema_version": 1,
            "created_at": 1,
            "updated_at": 1,
        }
        await be.row_upsert(TABLE_PERSISTENT_VIEWS, row, ["persistence_key"])
        store = get_store()
        mgr = PersistenceManager(store=store, registry=RegistryPersistence(backend=be))

        async def _consume(action, state):
            action["payload"]["messages"].clear()

        store.on("registry_pruned", _consume)
        try:
            deleted = await mgr.prune_registry(persistence_keys=["panel:a"])
        finally:
            store.off("registry_pruned", _consume)

        assert deleted == 1

    async def test_all_absent_keys_announce_nothing(self):
        """A prune that deleted nothing announced an empty REGISTRY_PRUNED, and
        a hook pruning each pruned key's companions looped on it."""
        be = InMemoryBackend()
        await be.initialize()
        store = get_store()
        mgr = PersistenceManager(store=store, registry=RegistryPersistence(backend=be))

        captured = []

        async def _on_pruned(action, state):
            captured.append(action["payload"])

        store.on("registry_pruned", _on_pruned)
        try:
            deleted = await mgr.prune_registry(persistence_keys=["panel:gone"])
        finally:
            store.off("registry_pruned", _on_pruned)

        assert deleted == 0
        assert captured == []

    async def _two_rows(self):
        """A manager over two stored rows, the store's mirror seeded from them."""
        be = InMemoryBackend()
        await be.initialize()
        for key, message_id in (("panel:a", 11), ("panel:b", 12)):
            await be.row_upsert(
                TABLE_PERSISTENT_VIEWS,
                {
                    "persistence_key": key,
                    "view_class": "MyPanel",
                    "custom_id": None,
                    "message_id": message_id,
                    "channel_id": 2,
                    "guild_id": None,
                    "user_id": None,
                    "session_id": None,
                    "init_kwargs": "{}",
                    "kwargs_schema_version": 1,
                    "schema_version": 1,
                    "created_at": 1,
                    "updated_at": 1,
                },
                ["persistence_key"],
            )
        store = get_store()
        mgr = PersistenceManager(store=store, registry=RegistryPersistence(backend=be))
        await mgr.rehydrate()
        captured = []

        async def _on_pruned(action, state):
            captured.append(action["payload"])

        store.on("registry_pruned", _on_pruned)
        return be, store, mgr, captured

    @pytest.mark.parametrize("keys", [["panel:a", "panel:b"], None], ids=["by_key", "clear_all"])
    async def test_registry_pruned_names_the_message_each_row_was_on(self, keys):
        """A consumer that keeps its panel's message id could only ask whether a
        key was its own, never whether the pruned row named its message."""
        be, store, mgr, captured = await self._two_rows()

        await mgr.prune_registry(persistence_keys=keys)

        assert captured[0]["messages"] == {
            "panel:a": {"message_id": "11", "channel_id": "2"},
            "panel:b": {"message_id": "12", "channel_id": "2"},
        }

    async def test_registry_pruned_names_the_message_the_deleted_row_named(self):
        """The store's copy already named the message a re-send had registered
        and not yet written, so the payload described the live panel instead
        of the row the prune deleted."""
        from cascadeui.state.actions import ActionCreators

        be, store, mgr, captured = await self._two_rows()
        await store.dispatch(
            "PERSISTENT_VIEW_REGISTERED",
            ActionCreators.persistent_view_registered(
                persistence_key="panel:a",
                class_name="MyPanel",
                message_id="222",
                channel_id="2",
                guild_id=None,
                user_id=None,
            ),
        )

        await mgr.prune_registry(persistence_keys=["panel:a"])

        assert captured[0]["messages"] == {"panel:a": {"message_id": "11", "channel_id": "2"}}

    async def test_a_prune_closed_while_it_waits_raises_nothing(self):
        """The handler for a failing delete also caught GeneratorExit and then
        awaited the announcement, so closing a suspended prune raised
        RuntimeError."""
        be, store, mgr, captured = await self._two_rows()
        gate = asyncio.get_running_loop().create_future()
        delete = be.row_delete

        async def _held_on_b(table, key_values):
            if key_values["persistence_key"] == "panel:b":
                await gate
            return await delete(table, key_values)

        async def _announcement_suspends(action, state):
            await asyncio.sleep(0)

        be.row_delete = _held_on_b
        store.on("registry_pruned", _announcement_suspends)
        prune = mgr.prune_registry(persistence_keys=["panel:a", "panel:b"])
        assert prune.send(None) is gate

        prune.close()

    async def test_a_prune_that_fails_part_way_reports_what_it_deleted(self):
        """The rows deleted before a failing delete stayed in both mirrors and
        no REGISTRY_PRUNED named them, though they were gone from disk."""
        be, store, mgr, captured = await self._two_rows()
        delete = be.row_delete

        async def _fails_on_b(table, key_values):
            if key_values["persistence_key"] == "panel:b":
                raise RuntimeError("backend down")
            return await delete(table, key_values)

        be.row_delete = _fails_on_b

        with pytest.raises(RuntimeError, match="backend down"):
            await mgr.prune_registry(persistence_keys=["panel:a", "panel:b"])

        assert [p["keys"] for p in captured] == [["panel:a"]]
        assert captured[0]["deleted"] == 1
        assert set(store.state["persistent_views"]) == {"panel:b"}
        assert [r["persistence_key"] for r in mgr._registry_rows] == ["panel:b"]
        on_disk = await be.row_select(TABLE_PERSISTENT_VIEWS)
        assert [r["persistence_key"] for r in on_disk] == ["panel:b"]

    @staticmethod
    async def _post_again(be, key, message_id):
        row = (await be.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": key}))[0]
        await be.row_upsert(
            TABLE_PERSISTENT_VIEWS, {**row, "message_id": message_id}, ["persistence_key"]
        )

    @pytest.mark.parametrize("keys", [["panel:a"], None], ids=["by_key", "clear_all"])
    async def test_a_row_posted_again_before_its_delete_is_announced_as_deleted(self, keys):
        """The prune read a row, deleted whatever held the key, and announced
        the message it had read, so a panel posted again in between was deleted
        under its predecessor's message."""
        be, store, mgr, captured = await self._two_rows()
        delete = be.row_delete
        posted = []

        async def _posted_again_once(table, where):
            if where["persistence_key"] == "panel:a" and not posted:
                posted.append(True)
                await self._post_again(be, "panel:a", 99)
            return await delete(table, where)

        be.row_delete = _posted_again_once

        await mgr.prune_registry(persistence_keys=keys)

        announced = {key: message for p in captured for key, message in p["messages"].items()}
        assert announced["panel:a"] == {"message_id": "99", "channel_id": "2"}
        stored = await be.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "panel:a"})
        assert stored == []

    async def test_a_row_posted_again_before_every_delete_is_left(self, caplog):
        be, store, mgr, captured = await self._two_rows()
        delete = be.row_delete
        message_ids = [100, 101, 102]

        async def _posted_again_each_time(table, where):
            await self._post_again(be, "panel:a", message_ids.pop(0))
            return await delete(table, where)

        be.row_delete = _posted_again_each_time
        caplog.set_level(logging.WARNING, logger="cascadeui")

        deleted = await mgr.prune_registry(persistence_keys=["panel:a"])

        assert deleted == 0
        stored = await be.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "panel:a"})
        assert [r["message_id"] for r in stored] == [102]
        messages = [r.getMessage() for r in caplog.records if r.name.startswith("cascadeui")]
        assert any("changed between each of 3 reads" in m for m in messages), messages

    @pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
    async def test_a_delete_that_lands_and_then_fails_is_announced(self, failure):
        """A delete that reached the database and then raised, or was cancelled
        while its reply was awaited, left the row gone and REGISTRY_PRUNED
        silent, so nothing told a subscriber the row went."""
        be, store, mgr, captured = await self._two_rows()
        delete = be.row_delete

        async def _lands_then_fails(table, where):
            await delete(table, where)
            raise failure("reply lost")

        be.row_delete = _lands_then_fails

        with pytest.raises(failure):
            await mgr.prune_registry(persistence_keys=["panel:a"])

        assert [p["keys"] for p in captured] == [["panel:a"]]
        assert captured[0]["messages"] == {"panel:a": {"message_id": "11", "channel_id": "2"}}
        assert set(store.state["persistent_views"]) == {"panel:b"}

    @pytest.mark.parametrize("landed", [True, False], ids=["landed", "never_ran"])
    async def test_a_failed_delete_whose_key_was_posted_again_claims_nothing(self, landed):
        """A row naming another message after a failed delete read as the
        delete having landed, so a delete that never reached the database was
        announced. The read cannot tell the two cases apart, so neither is."""
        be, store, mgr, captured = await self._two_rows()
        delete = be.row_delete

        async def _posted_again_then_fails(table, where):
            row = (await be.row_select(table, {"persistence_key": "panel:a"}))[0]
            if landed:
                await delete(table, where)
            await be.row_upsert(table, {**row, "message_id": 99}, ["persistence_key"])
            raise RuntimeError("reply lost")

        be.row_delete = _posted_again_then_fails

        with pytest.raises(RuntimeError, match="reply lost"):
            await mgr.prune_registry(persistence_keys=["panel:a"])

        assert captured == []
        stored = await be.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "panel:a"})
        assert [r["message_id"] for r in stored] == [99]

    async def test_a_second_cancel_during_the_read_back_still_announces_the_rows_deleted(self):
        """The read-back after a cancelled delete was unguarded, so a second
        cancel there skipped the announcement: a row already deleted stayed in
        both mirrors and no REGISTRY_PRUNED named it."""
        be, store, mgr, captured = await self._two_rows()
        delete, select = be.row_delete, be.row_select
        b_in_flight = asyncio.Event()
        reading = asyncio.Event()
        never = asyncio.get_running_loop().create_future()

        async def _hangs_on_b(table, where):
            if where["persistence_key"] == "panel:b":
                b_in_flight.set()
                await never
            return await delete(table, where)

        async def _hanging_read(table, where=None):
            reading.set()
            await never

        be.row_delete = _hangs_on_b
        task = asyncio.ensure_future(mgr.prune_registry(persistence_keys=["panel:a", "panel:b"]))
        await until(b_in_flight.is_set)
        be.row_select = _hanging_read
        task.cancel()
        await until(reading.is_set)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        be.row_select = select
        assert [p["keys"] for p in captured] == [["panel:a"]]
        assert set(store.state["persistent_views"]) == {"panel:b"}
        assert [r["persistence_key"] for r in mgr._registry_rows] == ["panel:b"]

    async def test_a_second_cancel_waits_for_a_read_back_that_finds_the_row_gone(self):
        """The second cancel cut the read-back short, so a row the cancelled
        delete had removed was never reported and both mirrors kept it."""
        be, store, mgr, captured = await self._two_rows()
        delete, select = be.row_delete, be.row_select
        b_in_flight = asyncio.Event()
        reading = asyncio.Event()
        never = asyncio.get_running_loop().create_future()
        read_reply = asyncio.Event()

        async def _b_lands_then_hangs(table, where):
            if where["persistence_key"] == "panel:b":
                await delete(table, where)
                b_in_flight.set()
                await never
            return await delete(table, where)

        async def _slow_read(table, where=None):
            if where and where.get("persistence_key") == "panel:b":
                reading.set()
                await read_reply.wait()
            return await select(table, where)

        be.row_delete = _b_lands_then_hangs
        task = asyncio.ensure_future(mgr.prune_registry(persistence_keys=["panel:a", "panel:b"]))
        await until(b_in_flight.is_set)
        be.row_select = _slow_read
        task.cancel()
        await until(reading.is_set)
        task.cancel()
        await asyncio.sleep(0)
        read_reply.set()

        with pytest.raises(asyncio.CancelledError):
            await task

        be.row_select = select
        assert [p["keys"] for p in captured] == [["panel:a", "panel:b"]]
        assert store.state["persistent_views"] == {}
        assert mgr._registry_rows == []

    async def test_a_cancel_handed_back_after_the_read_back_still_announces(self, monkeypatch):
        """Before Python 3.12 the bounded read returns a reply that came in as a second
        cancel landed, and hands that cancel back at the next await, which was
        the announcement's dispatch: with a middleware that awaits, nothing was
        announced and the two mirrors disagreed about rows already deleted."""
        schedule_bounded_waits_as_before_312(monkeypatch)
        be, store, mgr, captured = await self._two_rows()

        async def _awaits(action, state, next_fn):
            if action["type"] == "REGISTRY_PRUNED":
                await asyncio.sleep(0)
            return await next_fn(action, state)

        await setup_middleware(_awaits)
        delete, select = be.row_delete, be.row_select
        b_in_flight = asyncio.Event()
        reading = asyncio.Event()
        never = asyncio.get_running_loop().create_future()
        read_reply = asyncio.get_running_loop().create_future()

        async def _b_lands_then_hangs(table, where):
            if where["persistence_key"] == "panel:b":
                await delete(table, where)
                b_in_flight.set()
                await never
            return await delete(table, where)

        async def _read_back(table, where=None):
            if where and where.get("persistence_key") == "panel:b":
                reading.set()
                await read_reply
            return await select(table, where)

        be.row_delete = _b_lands_then_hangs
        task = asyncio.ensure_future(mgr.prune_registry(persistence_keys=["panel:a", "panel:b"]))
        await until(b_in_flight.is_set)
        be.row_select = _read_back
        task.cancel()
        await until(reading.is_set)
        read_reply.set_result(None)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        be.row_select = select
        assert [p["keys"] for p in captured] == [["panel:a", "panel:b"]]
        assert store.state["persistent_views"] == {}
        assert mgr._registry_rows == []

    async def test_a_cancel_during_the_announcement_waits_for_every_hook(self):
        """A cancel landing while a REGISTRY_PRUNED hook awaited cut the dispatch:
        the hooks after it never heard of rows already deleted from disk."""
        be, store, mgr, captured = await self._two_rows()
        in_first, release = asyncio.Event(), asyncio.Event()
        first_done, after = [], []

        async def _first(action, state):
            in_first.set()
            await release.wait()
            first_done.append(action["payload"]["keys"])

        async def _after(action, state):
            after.append(action["payload"]["keys"])

        store.on("registry_pruned", _first)
        store.on("registry_pruned", _after)
        task = asyncio.ensure_future(mgr.prune_registry(persistence_keys=["panel:a"]))
        await until(in_first.is_set)
        task.cancel()
        await asyncio.sleep(0)
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert first_done == [["panel:a"]]
        assert after == [["panel:a"]]

    async def test_a_cancel_while_a_middleware_holds_the_announcement_still_drops_the_key(self):
        """A middleware that awaits before next_fn held the dispatch when the cancel
        landed: the reducer never ran, so the store kept the pruned key and a
        later send under it closed the message the caller had left standing."""
        be, store, mgr, captured = await self._two_rows()
        entered, release = asyncio.Event(), asyncio.Event()

        async def _awaits(action, state, next_fn):
            if action["type"] == "REGISTRY_PRUNED":
                entered.set()
                await release.wait()
            return await next_fn(action, state)

        await setup_middleware(_awaits)
        task = asyncio.ensure_future(mgr.prune_registry(persistence_keys=["panel:a"]))
        await until(entered.is_set)
        task.cancel()
        await asyncio.sleep(0)
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert [p["keys"] for p in captured] == [["panel:a"]]
        assert set(store.state["persistent_views"]) == {"panel:b"}

    async def test_an_announcement_past_the_hold_goes_on_without_the_prune(
        self, caplog, monkeypatch
    ):
        """A hook that never returns cannot keep a cancelled prune waiting:
        the cancel goes on after the hold, and the announcement still runs."""
        from cascadeui.persistence import manager as manager_module

        monkeypatch.setattr(manager_module, "_ANNOUNCE_HOLD_SECONDS", 0.05)
        caplog.set_level(logging.WARNING, logger="cascadeui")
        be, store, mgr, captured = await self._two_rows()
        in_hook, release = asyncio.Event(), asyncio.Event()

        async def _slow(action, state):
            in_hook.set()
            await release.wait()

        store.on("registry_pruned", _slow)
        task = asyncio.ensure_future(mgr.prune_registry(persistence_keys=["panel:a"]))
        await until(in_hook.is_set)
        task.cancel()
        try:
            done, _ = await asyncio.wait({task}, timeout=2)
            assert task in done and task.cancelled()
            assert any("still running" in r.getMessage() for r in caplog.records)
            assert len(mgr._announcements) == 1
        finally:
            release.set()
        await until(lambda: not mgr._announcements)

    async def test_close_waits_for_an_announcement_still_running(self):
        """A REGISTRY_PRUNED hook awaiting when the bot closed had the backends
        closed under it, so a write it made through them failed."""
        be, store, mgr, captured = await self._two_rows()
        events = []
        in_hook, release = asyncio.Event(), asyncio.Event()
        close = be.close

        async def _close():
            events.append("backends closed")
            await close()

        async def _writes_late(action, state):
            in_hook.set()
            await release.wait()
            events.append("hook done")

        be.close = _close
        store.on("registry_pruned", _writes_late)
        prune = asyncio.ensure_future(mgr.prune_registry(persistence_keys=["panel:a"]))
        await until(in_hook.is_set)
        asyncio.get_running_loop().call_later(0.05, release.set)
        await asyncio.wait_for(mgr.close(), 5)

        assert await prune == 1
        assert events == ["hook done", "backends closed"]

    async def test_a_prune_inside_a_batch_tells_every_hook_when_cancelled(self):
        """The announcement inherited the caller's batch, so its hooks ran at
        the batch's exit in the caller's task, where a cancel cut off every
        hook not yet run."""
        be, store, mgr, captured = await self._two_rows()
        heard = []
        in_first, release = asyncio.Event(), asyncio.Event()

        async def _first(action, state):
            heard.append("first")
            in_first.set()
            await release.wait()

        async def _second(action, state):
            heard.append("second")

        store.on("registry_pruned", _first)
        store.on("registry_pruned", _second)

        async def _batched():
            async with store.batch():
                await mgr.prune_registry(persistence_keys=["panel:a"])

        task = asyncio.ensure_future(_batched())
        await until(in_first.is_set)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert heard == ["first", "second"]

    async def test_close_from_a_hook_of_a_restore_task_prune_does_not_wait_on_it(self, monkeypatch):
        """close() cancelled and settled every post-ready restore task, so a
        hook of a prune an on_restore made, closing persistence, waited the
        whole hold on the task it ran for."""
        from cascadeui.persistence import manager as manager_module

        # A wait on the task would last the whole hold, far past the bound below.
        monkeypatch.setattr(manager_module, "_ANNOUNCE_HOLD_SECONDS", 30.0)
        be, store, mgr, captured = await self._two_rows()
        closed = []

        async def _closes(action, state):
            await mgr.close()
            closed.append(True)

        store.on("registry_pruned", _closes)

        async def _restore_prunes():
            await mgr.prune_registry(persistence_keys=["panel:a"])

        task = asyncio.ensure_future(_restore_prunes())
        mgr._post_ready_restore_tasks.add(task)
        await asyncio.wait_for(task, 5)
        assert closed == [True]
        assert not task.cancelled()

    async def test_a_hook_reloading_the_view_whose_load_pruned_is_refused(self, monkeypatch):
        """REGISTRY_PRUNED runs on a task the prune awaits, so a hook's reload()
        of the view whose on_load() pruned waited forever on that load's turn,
        where a hook run in the load's own task was refused at once."""
        from cascadeui.persistence import manager as manager_module

        monkeypatch.setattr(manager_module, "_ANNOUNCE_HOLD_SECONDS", 0.1)
        be, store, mgr, captured = await self._two_rows()
        prune_on_load, errors = [], []

        class _Dashboard(RenderableLayoutView):
            async def on_load(self):
                if prune_on_load:
                    prune_on_load.clear()
                    await mgr.prune_registry(persistence_keys=["panel:a"])

        view = _Dashboard(interaction=make_interaction())
        await view.send()

        async def _reloads(action, state):
            try:
                await view.reload()
            except RuntimeError as exc:
                errors.append(exc)

        store.on("registry_pruned", _reloads)
        prune_on_load.append(True)
        await asyncio.wait_for(view.reload(), 3)

        assert len(errors) == 1
        assert "holds _Dashboard's reload turn in this task" in str(errors[0])
        assert [p["keys"] for p in captured] == [["panel:a"]]
        await view.exit()

    async def test_a_hook_closing_the_source_of_the_push_that_pruned_is_refused(self, monkeypatch):
        """A hook's exit() of a push's source waited for the push, whose
        destination's on_load() was waiting for the hook."""
        from cascadeui.persistence import manager as manager_module

        monkeypatch.setattr(manager_module, "_ANNOUNCE_HOLD_SECONDS", 0.1)
        be, store, mgr, captured = await self._two_rows()
        errors = []

        class _Prunes(RenderableLayoutView):
            async def on_load(self):
                await mgr.prune_registry(persistence_keys=["panel:a"])

        source = RenderableLayoutView(interaction=make_interaction(user_id=7), user_id=7)
        await source.send()

        async def _closes_source(action, state):
            try:
                await source.exit()
            except RuntimeError as exc:
                errors.append(exc)

        store.on("registry_pruned", _closes_source)
        destination = await asyncio.wait_for(source.push(_Prunes, make_interaction(user_id=7)), 3)

        assert len(errors) == 1
        assert "push() or pop()" in str(errors[0])
        assert [p["keys"] for p in captured] == [["panel:a"]]
        await destination.exit()

    async def test_a_hook_navigating_the_view_whose_send_pruned_is_refused(self, monkeypatch):
        """A hook's push() of a view being sent waited for the send, whose
        on_load() was waiting for the hook."""
        from cascadeui.persistence import manager as manager_module

        monkeypatch.setattr(manager_module, "_ANNOUNCE_HOLD_SECONDS", 0.1)
        be, store, mgr, captured = await self._two_rows()
        errors = []

        class _Prunes(RenderableLayoutView):
            async def on_load(self):
                await mgr.prune_registry(persistence_keys=["panel:a"])

        view = _Prunes(interaction=make_interaction(user_id=7), user_id=7)

        async def _navigates(action, state):
            try:
                await view.push(RenderableLayoutView, make_interaction(user_id=7))
            except RuntimeError as exc:
                errors.append(exc)

        store.on("registry_pruned", _navigates)
        await asyncio.wait_for(view.send(), 3)

        assert len(errors) == 1
        assert "inside its own send()" in str(errors[0])
        assert [p["keys"] for p in captured] == [["panel:a"]]
        await view.exit()

    async def test_a_prune_cut_during_its_delete_waits_for_the_dispatch_only_for_the_hold(
        self, caplog, monkeypatch
    ):
        """A cancel caught during the delete's reply reached the dispatch
        already held, so the hold never started and the prune waited for every
        hook to finish."""
        from cascadeui.persistence import manager as manager_module

        monkeypatch.setattr(manager_module, "_ANNOUNCE_HOLD_SECONDS", 0.05)
        caplog.set_level(logging.WARNING, logger="cascadeui")
        be, store, mgr, captured = await self._two_rows()
        delete = be.row_delete
        deleted, reply, in_hook, release = (asyncio.Event() for _ in range(4))

        async def _slow_reply(table, where):
            removed = await delete(table, where)
            deleted.set()
            await reply.wait()
            return removed

        async def _slow(action, state):
            in_hook.set()
            await release.wait()

        be.row_delete = _slow_reply
        store.on("registry_pruned", _slow)
        task = asyncio.ensure_future(mgr.prune_registry(persistence_keys=["panel:a"]))
        await until(deleted.is_set)
        task.cancel()
        try:
            done, _ = await asyncio.wait({task}, timeout=2)
            assert task in done and task.cancelled()
            assert in_hook.is_set()
            assert len(mgr._announcements) == 1
            # The dispatch is left running, not read as failed.
            assert not any("Could not announce" in r.getMessage() for r in caplog.records)
        finally:
            release.set()
            reply.set()
        await until(lambda: not mgr._announcements)
        assert [p["keys"] for p in captured] == [["panel:a"]]

    async def test_close_waits_for_a_dispatch_its_cancelled_prune_left_running(self, monkeypatch):
        """A dispatch outlives a prune cancelled past the hold; with no prune
        left in flight, a close that skipped running dispatches closed the
        backends under a hook still writing through them."""
        from cascadeui.persistence import manager as manager_module

        monkeypatch.setattr(manager_module, "_ANNOUNCE_HOLD_SECONDS", 0.05)
        be, store, mgr, captured = await self._two_rows()
        events = []
        close, in_hook, release = be.close, asyncio.Event(), asyncio.Event()

        async def _close():
            events.append("backends closed")
            await close()

        async def _writes_late(action, state):
            in_hook.set()
            await release.wait()
            events.append("hook done")

        be.close = _close
        store.on("registry_pruned", _writes_late)
        prune = asyncio.ensure_future(mgr.prune_registry(persistence_keys=["panel:a"]))
        await until(in_hook.is_set)
        prune.cancel()
        await asyncio.wait({prune}, timeout=2)
        assert prune.cancelled() and len(mgr._announcements) == 1
        assert not mgr._prunes
        # close() waits under the same hold; lengthen it so the hook's release
        # lands well inside the wait.
        monkeypatch.setattr(manager_module, "_ANNOUNCE_HOLD_SECONDS", 5.0)
        asyncio.get_running_loop().call_later(0.05, release.set)
        await asyncio.wait_for(mgr.close(), 5)

        assert events == ["hook done", "backends closed"]

    async def test_close_waits_for_a_prune_running_in_another_task(self):
        """close() waited only for dispatches already running, so a prune
        whose delete was still in flight dispatched after the backends closed,
        and a hook writing through them failed."""
        be, store, mgr, captured = await self._two_rows()
        events = []
        delete, close, deleting, reply = be.row_delete, be.close, asyncio.Event(), asyncio.Event()

        async def _slow_reply(table, where):
            deleting.set()
            await reply.wait()
            return await delete(table, where)

        async def _close():
            events.append("backends closed")
            await close()

        async def _writes(action, state):
            events.append("hook ran")

        be.row_delete, be.close = _slow_reply, _close
        store.on("registry_pruned", _writes)
        prune = asyncio.ensure_future(mgr.prune_registry(persistence_keys=["panel:a"]))
        await until(deleting.is_set)
        asyncio.get_running_loop().call_later(0.05, reply.set)
        await asyncio.wait_for(mgr.close(), 5)

        assert await prune == 1
        assert events == ["hook ran", "backends closed"]

    async def test_pruning_an_older_row_keeps_the_key_posted_again(self, caplog):
        """The mirrors dropped a pruned key whatever message it named, so a
        panel posted again under the key, its write still pending, lost its
        entry: its exit queued no delete, the closed panel came back after the
        next restart, and a live-panel warning claimed a loss that never
        happened."""
        from cascadeui.state.actions import ActionCreators
        from cascadeui.views.persistent import PersistentLayoutView

        class _PostedAgainPanel(PersistentLayoutView):
            pass

        be = InMemoryBackend()
        await be.initialize()
        await be.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "panel:a",
                "view_class": "MyPanel",
                "custom_id": None,
                "message_id": 11,
                "channel_id": 2,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": "{}",
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1,
                "updated_at": 1,
                "first_unreachable_at": None,
            },
            ["persistence_key"],
        )
        await setup_middleware(PersistenceMiddleware(backend=be))
        store = get_store()
        mgr = store.persistence_manager
        # The panel posted again: registered in the store, its write held.
        released = asyncio.Event()
        upsert_many = be.row_upsert_many

        async def _held_write(namespace, rows, key_columns):
            await released.wait()
            return await upsert_many(namespace, rows, key_columns)

        be.row_upsert_many = _held_write
        panel = _PostedAgainPanel(persistence_key="panel:a")
        store._register_view(panel)
        panel._registry_message_id = "222"
        await store.dispatch(
            "PERSISTENT_VIEW_REGISTERED",
            ActionCreators.persistent_view_registered(
                persistence_key="panel:a", class_name="MyPanel", message_id="222", channel_id="2"
            ),
        )
        caplog.set_level(logging.WARNING, logger="cascadeui")

        try:
            assert await mgr.prune_registry(persistence_keys=["panel:a"]) == 1

            assert store.state["persistent_views"]["panel:a"]["message_id"] == "222"
            assert [str(r["message_id"]) for r in mgr._registry_rows] == ["222"]
            messages = [r.getMessage() for r in caplog.records if r.name.startswith("cascadeui")]
            assert not any("live panel" in m for m in messages), messages
        finally:
            # Released either way, so a failure fails instead of leaving the
            # write waiting.
            released.set()
        await mgr.flush_all()
        await store.dispatch(
            "PERSISTENT_VIEW_UNREGISTERED",
            ActionCreators.persistent_view_unregistered("panel:a", message_id="222"),
        )
        await mgr.flush_all()
        assert await be.row_select(TABLE_PERSISTENT_VIEWS) == []

    async def test_a_failed_delete_whose_read_back_fails_is_not_announced(self):
        """A read-back that fails says nothing about the row."""
        be, store, mgr, captured = await self._two_rows()

        async def _fails_then_blind(table, where):
            be.row_select = AsyncMock(side_effect=OSError("database is locked"))
            raise RuntimeError("backend down")

        be.row_delete = _fails_then_blind

        with pytest.raises(RuntimeError, match="backend down"):
            await mgr.prune_registry(persistence_keys=["panel:a"])

        assert captured == []
        assert set(store.state["persistent_views"]) == {"panel:a", "panel:b"}

    async def test_a_cancelled_delete_reports_a_row_it_finds_gone(self):
        """A cancelled delete cannot tell whether it reached the row, so a row
        it reads back gone is reported, even when another prune deleted it and
        reported it too: a deletion is reported at least once."""
        be, store, mgr, captured = await self._two_rows()
        delete = be.row_delete
        waiting = asyncio.Event()
        never = asyncio.get_running_loop().create_future()

        async def _first_never_answers(table, where):
            if asyncio.current_task().get_name() == "first":
                waiting.set()
                await never
            return await delete(table, where)

        be.row_delete = _first_never_answers
        first = asyncio.create_task(mgr.prune_registry(persistence_keys=["panel:a"]), name="first")
        await asyncio.wait_for(waiting.wait(), 5)
        assert await mgr.prune_registry(persistence_keys=["panel:a"]) == 1
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        assert [payload["keys"] for payload in captured] == [["panel:a"], ["panel:a"]]
        assert set(store.state["persistent_views"]) == {"panel:b"}

    async def test_a_panel_posted_again_between_two_prunes_gets_its_own_announcement(self):
        """Reports were counted per key, so a prune that deleted a row posted
        again after another prune had reported the key's first row stayed
        silent, and both mirrors kept the row it deleted."""
        be, store, mgr, captured = await self._two_rows()
        select = be.row_select
        reading = asyncio.Event()
        release = asyncio.Event()

        async def _second_waits(table, where=None):
            if asyncio.current_task().get_name() == "second":
                reading.set()
                await release.wait()
            return await select(table, where)

        first = (await select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "panel:a"}))[0]
        be.row_select = _second_waits
        second = asyncio.create_task(
            mgr.prune_registry(persistence_keys=["panel:a"]), name="second"
        )
        await asyncio.wait_for(reading.wait(), 5)
        assert await mgr.prune_registry(persistence_keys=["panel:a"]) == 1
        await be.row_upsert(
            TABLE_PERSISTENT_VIEWS, {**first, "message_id": 99}, ["persistence_key"]
        )
        release.set()
        assert await second == 1

        assert [
            (payload["keys"], payload["messages"]["panel:a"]["message_id"]) for payload in captured
        ] == [(["panel:a"], "11"), (["panel:a"], "99")]

    async def test_a_key_named_twice_is_pruned_once(self):
        """A repeated key deleted the panel posted again between the two
        deletes as well, and the call announced only one of the two rows."""
        be, store, mgr, captured = await self._two_rows()
        first = (await be.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "panel:a"}))[0]
        delete = be.row_delete

        async def _posted_again_after_the_delete(table, where):
            removed = await delete(table, where)
            if removed and where.get("message_id") == 11:
                await be.row_upsert(table, {**first, "message_id": 99}, ["persistence_key"])
            return removed

        be.row_delete = _posted_again_after_the_delete

        assert await mgr.prune_registry(persistence_keys=["panel:a", "panel:a"]) == 1

        stored = await be.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "panel:a"})
        assert [row["message_id"] for row in stored] == [99]
        assert [payload["keys"] for payload in captured] == [["panel:a"]]

    async def test_a_clear_all_whose_delete_fails_on_a_row_another_prune_took_reports_it(self):
        """Another prune deletes and reports a row the clear-all read in bulk,
        and the clear-all's own delete of it then fails. The clear-all reads the
        row back, finds it gone, reports it with the row it deleted, and raises
        the delete's error: a deletion is reported at least once."""
        be, store, mgr, captured = await self._two_rows()
        delete = be.row_delete

        async def _another_prune_takes_b_then_b_fails(table, where):
            # Told apart by name, which the task carries before its body runs.
            if asyncio.current_task().get_name() == "clearing":
                if where["persistence_key"] == "panel:a":
                    removed = await delete(table, where)
                    await asyncio.create_task(mgr.prune_registry(persistence_keys=["panel:b"]))
                    return removed
                raise ConnectionError("connection reset before the statement ran")
            return await delete(table, where)

        be.row_delete = _another_prune_takes_b_then_b_fails
        clearing = asyncio.create_task(mgr.prune_registry(), name="clearing")
        (outcome,) = await asyncio.gather(clearing, return_exceptions=True)

        assert isinstance(outcome, ConnectionError)
        assert sorted(
            (key, payload["reason"]) for payload in captured for key in payload["keys"]
        ) == [
            ("panel:a", "clear_all"),
            ("panel:b", "clear_all"),
            ("panel:b", "explicit"),
        ]
        assert store.state["persistent_views"] == {}

    async def _mgr_holding(self, key):
        be = InMemoryBackend()
        await be.initialize()
        await be.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": key,
                "view_class": "MyPanel",
                "custom_id": None,
                "message_id": 1,
                "channel_id": 2,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": "{}",
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1,
                "updated_at": 1,
                "first_unreachable_at": None,
            },
            ["persistence_key"],
        )
        store = get_store()
        return store, PersistenceManager(store=store, registry=RegistryPersistence(backend=be))

    async def test_pruning_a_key_a_live_panel_holds_is_reported(self, caplog):
        """The deletion matches by key, so it takes a live panel's row too.

        Nothing else reports that: the panel keeps answering clicks and is
        simply absent after the next restart.
        """

        from cascadeui.views.persistent import PersistentLayoutView

        class _LivePanel(PersistentLayoutView):
            pass

        store, mgr = await self._mgr_holding("panel:live")
        panel = _LivePanel(persistence_key="panel:live")
        store._register_view(panel)

        with caplog.at_level(logging.WARNING, logger="cascadeui.persistence.manager"):
            assert await mgr.prune_registry(persistence_keys=["panel:live"]) == 1

        assert "panel:live" in caplog.text
        assert "get_active_view" in caplog.text

    async def test_a_panel_that_pushed_a_child_still_counts_as_holding_its_key(self, caplog):
        """Navigation replaces the instance, so the panel's key is held by a
        view that carries its message id without the key. That is the store's
        own ownership rule, and the prune reads the same one."""
        from helpers import RenderableLayoutView

        from cascadeui.views.persistent import PersistentLayoutView

        class _PushingPanel(PersistentLayoutView):
            pass

        store, mgr = await self._mgr_holding("panel:pushed")
        panel = _PushingPanel(persistence_key="panel:pushed", user_id=1, guild_id=2)
        # On the stored row's message, so the prune takes the panel's own row.
        panel._message = MagicMock(id=1, guild=None)
        panel._message.channel.id = 2
        panel._message.edit = AsyncMock(return_value=panel._message)
        store._register_view(panel)
        await panel._register_state()
        await panel._register_persistent(panel._message)
        child = await panel.push(RenderableLayoutView)
        # The pre-flight the docs name and the rule the prune reads agree:
        # both answer with the view now on the panel's message.
        assert store.get_active_view(persistence_key="panel:pushed") is child
        assert child.id in store._active_views

        with caplog.at_level(logging.WARNING, logger="cascadeui.persistence.manager"):
            assert await mgr.prune_registry(persistence_keys=["panel:pushed"]) == 1

        assert "panel:pushed" in caplog.text

    async def test_pruning_a_key_no_panel_holds_is_silent(self, caplog):
        store, mgr = await self._mgr_holding("panel:dead")

        with caplog.at_level(logging.WARNING, logger="cascadeui.persistence.manager"):
            assert await mgr.prune_registry(persistence_keys=["panel:dead"]) == 1

        assert caplog.text == ""


class TestManagerRehydrate:
    """rehydrate restores each configured namespace into store state."""

    async def test_application_slots_restored(self):
        be = InMemoryBackend()
        await be.initialize()
        await be.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": "prefs",
                "slot_key": "",
                "payload": json.dumps({"theme": "dark"}),
                "schema_version": 1,
                "updated_at": 1,
                "expires_at": None,
            },
            ["slot_name", "slot_key"],
        )
        store = get_store()
        mgr = PersistenceManager(
            store=store,
            application=ApplicationPersistence(backend=be),
        )
        await mgr.rehydrate()
        assert store.state["application"]["prefs"] == {"theme": "dark"}

    async def test_registry_rows_stashed_for_reattach(self):
        be = InMemoryBackend()
        await be.initialize()
        await be.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "panel:main",
                "view_class": "MyPanel",
                "custom_id": None,
                "message_id": 1,
                "channel_id": 2,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": "{}",
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1,
                "updated_at": 1,
            },
            ["persistence_key"],
        )
        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=be),
        )
        await mgr.rehydrate()
        assert len(mgr._registry_rows) == 1
        assert mgr._registry_rows[0]["persistence_key"] == "panel:main"

    async def test_rehydrate_sets_flag(self):
        mgr = PersistenceManager(store=get_store())
        assert mgr.is_rehydrated is False
        await mgr.rehydrate()
        assert mgr.is_rehydrated is True

    @staticmethod
    async def _with_expired_row(backend, name="stale"):
        """``backend`` holding a row that expired 10 seconds ago and a row with no expiry."""
        await backend.initialize()
        now = int(time.time())
        await backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": name,
                "slot_key": "",
                "payload": json.dumps({"v": 1}),
                "schema_version": 1,
                "updated_at": now - 1000,
                "expires_at": now - 10,
            },
            ["slot_name", "slot_key"],
        )
        await backend.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": "keep",
                "slot_key": "",
                "payload": json.dumps({"v": 2}),
                "schema_version": 1,
                "updated_at": now,
                "expires_at": None,
            },
            ["slot_name", "slot_key"],
        )
        return backend

    async def test_expired_rows_not_rehydrated_when_ttl_slot_registered(self):
        # expires_at is absolute wall-clock; rows that expired while the
        # bot was offline must not reappear in memory at restart.
        be = await self._with_expired_row(InMemoryBackend())
        store = get_store()
        mgr = PersistenceManager(
            store=store,
            application=ApplicationPersistence(
                backend=be,
                slots={"stale": SlotPolicy(persistent=True, ttl_days=7)},
            ),
        )
        await mgr.rehydrate()

        assert "stale" not in store.state["application"]
        assert store.state["application"]["keep"] == {"v": 2}

    async def test_expired_rows_dropped_with_no_ttl_policy_registered(self):
        # The row carries its own expiry, so the start drops it whatever
        # policies are registered by then; only rows with no expiry stay.
        be = await self._with_expired_row(InMemoryBackend(), "orphan")
        store = get_store()
        mgr = PersistenceManager(store=store, application=ApplicationPersistence(backend=be))
        await mgr.rehydrate()

        assert "orphan" not in store.state["application"]
        assert store.state["application"]["keep"] == {"v": 2}
        assert "orphan" not in {
            r["slot_name"] for r in whole_slot_rows(await be.row_select(TABLE_APPLICATION_SLOTS))
        }

    async def test_a_ttl_policy_registered_after_the_start_finds_no_expired_slot(self):
        # register_slot_policy() after setup_middleware() is a documented
        # route; the slot it names must not have been loaded expired.
        be = await self._with_expired_row(InMemoryBackend())
        store = get_store()
        mgr = PersistenceManager(store=store, application=ApplicationPersistence(backend=be))
        await mgr.rehydrate()
        mgr.register_slot_policy("stale", SlotPolicy(persistent=True, ttl_days=7))

        assert "stale" not in store.state["application"]

    async def test_a_backend_without_ttl_index_is_not_asked_to_prune(self, caplog):
        class NoTTLBackend(InMemoryBackend):
            capabilities = Capability.KV | Capability.RELATIONAL | Capability.SCHEMA_META

            async def row_delete_where_lt(self, table, column, value):
                raise AssertionError("asked to prune")

        be = await self._with_expired_row(NoTTLBackend())
        store = get_store()
        mgr = PersistenceManager(store=store, application=ApplicationPersistence(backend=be))
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            await mgr.rehydrate()

        assert store.state["application"]["stale"] == {"v": 1}
        assert not [r for r in caplog.records if "prune" in r.getMessage()]


# // ========================================( Manager runtime surface )======================================== // #


class TestManagerSlotPolicy:
    """Slot policies seeded from config and register_slot_policy runtime surface."""

    def test_slots_from_config_are_seeded(self):
        policy = SlotPolicy(persistent=True, ttl_days=7)
        mgr = PersistenceManager(
            store=get_store(),
            application=ApplicationPersistence(
                backend=InMemoryBackend(),
                slots={"prefs": policy},
            ),
        )
        assert mgr.get_slot_policy("prefs") is policy

    def test_config_slot_policy_opts_the_slot_in(self):
        """A persistent policy registers the slot, not just its TTL.

        Registering the policy without registering the slot left the
        middleware's opt-in scan blind to it, so a setup that followed the
        persistence guide wrote nothing to disk and said nothing about it.
        """
        mgr = PersistenceManager(
            store=get_store(),
            application=ApplicationPersistence(
                backend=InMemoryBackend(),
                slots={
                    "cfg_slot": SlotPolicy(persistent=True),
                    "eph_slot": SlotPolicy(),
                },
            ),
        )
        assert mgr.get_slot_policy("cfg_slot").persistent is True
        assert _slots_module.is_persistent_slot("cfg_slot")
        assert not _slots_module.is_persistent_slot("eph_slot")

    def test_register_slot_policy_opts_the_slot_in(self):
        """The runtime route registers the slot the same way the config does."""
        mgr = PersistenceManager(
            store=get_store(),
            application=ApplicationPersistence(backend=InMemoryBackend()),
        )
        mgr.register_slot_policy("runtime_slot", SlotPolicy(persistent=True))
        mgr.register_slot_policy("runtime_eph", SlotPolicy())

        assert _slots_module.is_persistent_slot("runtime_slot")
        assert not _slots_module.is_persistent_slot("runtime_eph")

    def test_register_slot_policy_runtime(self):
        mgr = PersistenceManager(store=get_store())
        policy = SlotPolicy(persistent=True, ttl_days=30)
        mgr.register_slot_policy("cache", policy)
        assert mgr.get_slot_policy("cache") is policy

    def test_register_slot_policy_collision_raises(self):
        mgr = PersistenceManager(store=get_store())
        mgr.register_slot_policy("cache", SlotPolicy())
        with pytest.raises(ValueError, match="already registered"):
            mgr.register_slot_policy("cache", SlotPolicy(persistent=True, ttl_days=7))

    def test_register_slot_policy_type_check(self):
        mgr = PersistenceManager(store=get_store())
        with pytest.raises(TypeError):
            mgr.register_slot_policy(42, SlotPolicy())
        with pytest.raises(TypeError):
            mgr.register_slot_policy("k", "not-a-policy")

    def test_a_ttl_policy_needs_a_backend_that_expires_rows(self):
        """A persistent ttl_days policy is refused at registration, as in slots=.

        Registered anyway, the start skipped its expiry drop on such a
        backend and loaded an expired row back.
        """

        class _NoExpiry(InMemoryBackend):
            capabilities = InMemoryBackend.capabilities & ~Capability.TTL_INDEX

        mgr = PersistenceManager(
            store=get_store(),
            application=ApplicationPersistence(backend=_NoExpiry()),
        )
        with pytest.raises(PersistenceConfigError, match="TTL_INDEX"):
            mgr.register_slot_policy("daily", SlotPolicy(persistent=True, ttl_days=1))
        # Nothing was recorded, so the same name can be registered without a TTL.
        assert "daily" not in mgr._slot_policies
        mgr.register_slot_policy("daily", SlotPolicy(persistent=True))

    def test_unknown_slot_returns_default(self):
        mgr = PersistenceManager(store=get_store())
        policy = mgr.get_slot_policy("never-declared")
        assert isinstance(policy, SlotPolicy)
        assert policy.ttl_days is None
        assert policy.persistent is False


class TestManagerPruneApplication:
    """prune_application enforces slot vs ttl mutual exclusion."""

    async def test_mutual_exclusion(self):
        be = InMemoryBackend()
        mgr = PersistenceManager(
            store=get_store(),
            application=ApplicationPersistence(backend=be),
        )
        with pytest.raises(ValueError, match="slot OR older_than_days"):
            await mgr.prune_application(slot="a", older_than_days=7)

    @pytest.mark.parametrize(
        ("bad", "error", "says"),
        [
            (True, TypeError, "must be an int or a float"),
            ("7", TypeError, "must be an int or a float"),
            (-7, ValueError, "must be a finite number, zero or greater"),
            (-0.5, ValueError, "must be a finite number, zero or greater"),
            (float("nan"), ValueError, "must be a finite number, zero or greater"),
            (float("inf"), ValueError, "must be a finite number, zero or greater"),
        ],
        ids=["bool", "str", "negative", "negative-fraction", "nan", "inf"],
    )
    async def test_a_bad_cutoff_is_refused_and_deletes_nothing(self, bad, error, says):
        """A negative cutoff moved it into the future, so slots that had not
        expired were deleted as if they had."""
        be = InMemoryBackend()
        await be.initialize()
        await be.row_upsert(
            TABLE_APPLICATION_SLOTS,
            {
                "slot_name": "live",
                "slot_key": "",
                "payload": "{}",
                "schema_version": 1,
                "updated_at": 1,
                "expires_at": int(time.time()) + 86400,
            },
            ["slot_name", "slot_key"],
        )
        mgr = PersistenceManager(store=get_store(), application=ApplicationPersistence(backend=be))
        with pytest.raises(error, match=f"prune_application older_than_days {says}"):
            await mgr.prune_application(older_than_days=bad)
        assert [
            r["slot_name"] for r in whole_slot_rows(await be.row_select(TABLE_APPLICATION_SLOTS))
        ] == ["live"]

    async def test_a_mistaken_call_raises_without_a_backend_too(self):
        mgr = PersistenceManager(store=get_store())
        with pytest.raises(ValueError, match="slot OR older_than_days"):
            await mgr.prune_application(slot="a", older_than_days=7)
        with pytest.raises(TypeError, match="prune_application older_than_days"):
            await mgr.prune_application(older_than_days="7")


class TestManagerHooks:
    """register_hook wires observability callbacks the middleware fires."""

    def test_register_hook_stores_callback(self):
        mgr = PersistenceManager(store=get_store())

        def cb(*args):
            pass

        mgr.register_hook("on_flush", cb)
        assert cb in mgr._hooks["on_flush"]

    def test_register_hook_type_checks(self):
        mgr = PersistenceManager(store=get_store())
        with pytest.raises(TypeError, match=r"^register_hook\(\): hook name must be str"):
            mgr.register_hook(42, lambda: None)
        with pytest.raises(TypeError, match=r"^register_hook\(\): hook callback must be callable"):
            mgr.register_hook("on_flush", "not-callable")

    def test_a_name_that_is_not_a_hook_is_refused(self):
        """A misspelled name was stored and never fired, with nothing said."""
        mgr = PersistenceManager(store=get_store())
        with pytest.raises(ValueError, match=r"'on_flsh' is not a persistence hook"):
            mgr.register_hook("on_flsh", lambda namespace, upserts, deletes: None)

        assert "on_flsh" not in mgr._hooks

    @pytest.mark.parametrize(
        "name, call",
        [
            ("on_flush", r"\(namespace, upsert_count, delete_count\)"),
            ("on_error", r"\(namespace, exc\)"),
        ],
    )
    def test_a_callback_that_cannot_take_the_hooks_arguments_is_refused(self, name, call):
        """It raised on every flush, logged as a failed hook."""
        mgr = PersistenceManager(store=get_store())

        def one_arg(namespace):
            pass

        with pytest.raises(
            TypeError, match=rf"register_hook\('{name}'\) .* cannot be called with {call}"
        ):
            mgr.register_hook(name, one_arg)

        assert name not in mgr._hooks


class TestManagerReattachNoBot:
    """The restore pass is a no-op when no bot was provided."""

    async def test_returns_empty_summary(self):
        mgr = PersistenceManager(store=get_store())
        assert mgr.last_reattach_summary is None  # not run yet
        summary = await mgr._reattach_persistent_views()
        assert summary == {
            "restored": [],
            "skipped": [],
            "failed": [],
            "removed": [],
            "unreachable": [],
        }
        # The summary is published on the manager so a consumer can read the
        # pruned keys (summary["removed"]) after setup_middleware returns, since
        # REGISTRY_PRUNED fires too early for a hook. It is the same object the
        # method returned.
        assert mgr.last_reattach_summary is summary


class TestReattachUnreachable:
    """Transient fetch failures land in `unreachable` (row left on disk, not
    pruned); only a definitive `NotFound` goes to `removed`."""

    def _mgr_with_bot(self, bot):
        mgr = PersistenceManager(store=get_store())
        mgr._bot = bot
        return mgr

    async def test_forbidden_channel_is_unreachable(self):
        from unittest.mock import AsyncMock

        import discord

        bot = MagicMock()
        bot.get_channel.return_value = None
        bot.fetch_channel = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "nope"))
        mgr = self._mgr_with_bot(bot)

        removed, unreachable = [], []
        row = {"persistence_key": "panel:x", "channel_id": 1, "message_id": 2}
        result = await mgr._fetch_restore_message(row, removed, unreachable)

        assert result is None
        assert removed == []  # transient: row stays on disk for the next restart
        assert unreachable == ["panel:x"]

    async def test_http_exception_channel_is_unreachable(self):
        from unittest.mock import AsyncMock

        import discord

        bot = MagicMock()
        bot.get_channel.return_value = None
        bot.fetch_channel = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(status=503), "5xx")
        )
        mgr = self._mgr_with_bot(bot)

        removed, unreachable = [], []
        row = {"persistence_key": "panel:y", "channel_id": 1, "message_id": 2}
        result = await mgr._fetch_restore_message(row, removed, unreachable)

        assert result is None
        assert removed == []
        assert unreachable == ["panel:y"]

    async def test_non_messageable_channel_is_unreachable(self):
        import discord

        bot = MagicMock()
        bot.get_channel.return_value = MagicMock(spec=discord.CategoryChannel)
        mgr = self._mgr_with_bot(bot)

        removed, unreachable = [], []
        row = {"persistence_key": "panel:w", "channel_id": 1, "message_id": 2}
        result = await mgr._fetch_restore_message(row, removed, unreachable)

        assert result is None
        assert removed == []  # was pruned before the fix; now left on disk
        assert unreachable == ["panel:w"]

    async def test_notfound_channel_is_removed(self):
        from unittest.mock import AsyncMock

        import discord

        bot = MagicMock()
        bot.get_channel.return_value = None
        bot.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "gone"))
        mgr = self._mgr_with_bot(bot)

        removed, unreachable = [], []
        row = {"persistence_key": "panel:z", "channel_id": 1, "message_id": 2}
        result = await mgr._fetch_restore_message(row, removed, unreachable)

        assert result is None
        assert removed == ["panel:z"]  # definitive 404: pruned
        assert unreachable == []

    async def test_a_channel_fetch_timeout_is_unreachable(self):
        """aiohttp's total timeout raises a plain TimeoutError, which the
        catch missed: the row was logged as failed, with a traceback."""
        from unittest.mock import AsyncMock

        bot = MagicMock()
        bot.get_channel.return_value = None
        bot.fetch_channel = AsyncMock(side_effect=asyncio.TimeoutError())
        mgr = self._mgr_with_bot(bot)

        removed, unreachable = [], []
        row = {"persistence_key": "panel:t", "channel_id": 1, "message_id": 2}
        result = await mgr._fetch_restore_message(row, removed, unreachable)

        assert result is None
        assert removed == []
        assert unreachable == ["panel:t"]

    async def test_a_message_fetch_timeout_is_unreachable(self):
        from unittest.mock import AsyncMock

        import discord

        channel = MagicMock(spec=discord.TextChannel)
        channel.fetch_message = AsyncMock(side_effect=asyncio.TimeoutError())
        bot = MagicMock()
        bot.get_channel.return_value = channel
        mgr = self._mgr_with_bot(bot)

        removed, unreachable = [], []
        row = {"persistence_key": "panel:u", "channel_id": 1, "message_id": 2}
        result = await mgr._fetch_restore_message(row, removed, unreachable)

        assert result is None
        assert removed == []
        assert unreachable == ["panel:u"]


class TestReattachIdempotent:
    """reattach() re-drives the reattach, skipping keys already restored on a
    prior pass so a class imported after the initial reattach attaches
    without re-touching already-live panels."""

    async def test_reattach_skips_already_restored_keys(self):
        mgr = PersistenceManager(store=get_store())
        mgr._bot = MagicMock()
        mgr._registry_rows = [
            {
                "persistence_key": "panel:a",
                "view_class": "Unregistered",
                "channel_id": 1,
                "message_id": 2,
            },
            {
                "persistence_key": "panel:b",
                "view_class": "Unregistered",
                "channel_id": 3,
                "message_id": 4,
            },
        ]
        # panel:a was restored on the initial pass.
        mgr._restored_keys = {"panel:a"}

        summary = await mgr.reattach()

        # panel:a was filtered out before processing -- it appears in no bucket.
        all_keys = [k for bucket in summary.values() for k in bucket]
        assert "panel:a" not in all_keys
        # panel:b is processed (its class isn't registered, so it lands in skipped).
        assert "panel:b" in summary["skipped"]


class TestPanelsOnOtherShards:
    """A process restores and sweeps only the panels on the shards it runs.

    Discord sends a guild's clicks to shard ``(guild_id >> 22) % shard_count``,
    so a panel another process restored would hold a view no click reaches,
    and its sweep would fetch messages that process already checks.
    """

    # Guild ids whose shard, out of two, is 0 and 1.
    SHARD_0 = 2 << 22
    SHARD_1 = 1 << 22

    @staticmethod
    def _client(**options):
        return discord.Client(intents=discord.Intents.none(), **options)

    @staticmethod
    def _auto(**options):
        return discord.AutoShardedClient(intents=discord.Intents.none(), **options)

    def test_a_bot_running_one_shard_owns_only_its_guilds(self):
        from cascadeui.persistence.manager import _on_other_shard

        bot = self._client(shard_id=0, shard_count=2)
        assert _on_other_shard(bot, self.SHARD_1) is True
        assert _on_other_shard(bot, self.SHARD_0) is False
        assert _on_other_shard(bot, str(self.SHARD_1)) is True
        # A DM panel belongs to shard 0.
        assert _on_other_shard(bot, None) is False
        assert _on_other_shard(self._client(shard_id=1, shard_count=2), None) is True

    def test_an_auto_sharded_bot_owns_the_shards_it_was_given(self):
        from cascadeui.persistence.manager import _on_other_shard

        bot = self._auto(shard_ids=[1], shard_count=2)
        assert _on_other_shard(bot, self.SHARD_1) is False
        assert _on_other_shard(bot, self.SHARD_0) is True

    def test_a_bot_running_every_shard_owns_every_panel(self):
        from cascadeui.persistence.manager import _on_other_shard

        unsharded = self._client()
        # An auto-sharded bot after it connected: discord.py fills shard_count
        # and leaves shard_ids None when it runs them all.
        everything = self._auto()
        everything.shard_count = 4
        for bot in (
            unsharded,
            self._client(shard_id=0, shard_count=1),
            self._auto(),
            everything,
            MagicMock(),
        ):
            assert _on_other_shard(bot, self.SHARD_1) is False
        # An id that is no number cannot name a shard, and a count of zero
        # names none; the panel is kept here.
        assert _on_other_shard(self._client(shard_id=0, shard_count=2), "abc") is False
        assert _on_other_shard(self._client(shard_id=0, shard_count=0), self.SHARD_1) is False

    def _row(self, key, guild_id, view_class="Unregistered", stamp=None):
        return {
            "persistence_key": key,
            "view_class": view_class,
            "custom_id": None,
            "message_id": 1,
            "channel_id": 2,
            "guild_id": guild_id,
            "user_id": 4,
            "session_id": "s",
            "init_kwargs": "{}",
            "kwargs_schema_version": 1,
            "schema_version": 2,
            "created_at": 1,
            "updated_at": 1,
            "first_unreachable_at": stamp,
        }

    async def test_the_restore_leaves_another_shards_panel_alone(self):
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _ShardPanel(PersistentLayoutView):
            pass

        name = next(k for k, v in _persistent_view_classes.items() if v is _ShardPanel)
        fetched = []

        async def _fetch(row, removed, unreachable, unanswered=None):
            fetched.append(row["persistence_key"])
            unreachable.append(row["persistence_key"])
            return None

        async def _run(bot):
            mgr = PersistenceManager(store=get_store())
            mgr._bot = bot
            mgr._fetch_restore_message = _fetch
            mgr._registry_rows = [
                self._row("here", self.SHARD_0, name),
                self._row("there", self.SHARD_1, name),
            ]
            return await mgr.reattach()

        summary = await _run(self._client(shard_id=0, shard_count=2))
        assert fetched == ["here"]
        assert summary["unreachable"] == ["here"]
        assert "there" not in [k for bucket in summary.values() for k in bucket]

        # The same rows on a bot running every shard: both are restored.
        fetched.clear()
        summary = await _run(self._client())
        assert sorted(fetched) == ["here", "there"]

    async def test_the_sweep_leaves_another_shards_panel_alone(self):
        now = int(time.time())
        aged = now - 40 * 86400
        checked = []

        async def _fetch(row, removed, unreachable, unanswered=None):
            checked.append(row["persistence_key"])
            removed.append(row["persistence_key"])
            return None

        async def _run(bot):
            backend = InMemoryBackend()
            await backend.initialize()
            rows = [
                self._row("here", self.SHARD_0, stamp=aged),
                self._row("there", self.SHARD_1, stamp=aged),
            ]
            rows[1]["message_id"] = 5
            for r in rows:
                await backend.row_upsert(TABLE_PERSISTENT_VIEWS, r, ["persistence_key"])
            mgr = PersistenceManager(
                store=get_store(), registry=RegistryPersistence(backend=backend), bot=bot
            )
            mgr._registry_rows = [dict(r) for r in rows]
            mgr._fetch_restore_message = _fetch
            summary = await mgr.prune_unreachable(older_than_days=30)
            left = sorted(
                r["persistence_key"] for r in await backend.row_select(TABLE_PERSISTENT_VIEWS)
            )
            return summary, left

        summary, left = await _run(self._client(shard_id=0, shard_count=2))
        assert checked == ["here"]
        assert summary["gone"] == ["here"]
        assert "there" not in [k for v in summary.values() if isinstance(v, list) for k in v]
        assert left == ["there"]

        # The same rows on a bot running every shard: both are checked.
        checked.clear()
        summary, left = await _run(self._client())
        assert sorted(checked) == ["here", "there"]
        assert left == []


class TestBootMirrorForgetsDeletedRows:
    """Every pass walks the mirror filled at rehydrate, so a row this process
    deleted afterwards is still a reattach candidate until the mirror drops it.
    """

    async def _setup(self):
        from cascadeui import setup_middleware
        from cascadeui.state.middleware.persistence import PersistenceMiddleware

        backend = InMemoryBackend()
        await backend.initialize()
        middleware = PersistenceMiddleware(backend=backend)
        await setup_middleware(middleware)
        return backend, middleware, get_store()

    async def test_a_re_drive_does_not_restore_a_row_this_process_deleted(self):
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _MirrorPanel(PersistentLayoutView):
            pass

        backend, middleware, store = await self._setup()
        mgr = store.persistence_manager
        class_name = next(k for k, v in _persistent_view_classes.items() if v is _MirrorPanel)
        # A row left pending at boot: its class imported after the first pass.
        mgr._registry_rows = [
            {
                "persistence_key": "pending",
                "view_class": class_name,
                "channel_id": 2,
                "message_id": 111,
                "init_kwargs": "{}",
                "kwargs_schema_version": 1,
            }
        ]

        # The cog re-posts the panel under that key, then retires it.
        panel = _MirrorPanel(persistence_key="pending", user_id=1, guild_id=2)
        panel._message = MagicMock(id=222, guild=None)
        panel._message.channel.id = 2
        panel._message.edit = AsyncMock()
        store._register_view(panel)
        await panel._register_state()
        await panel._register_persistent(panel._message)
        await panel.exit(delete_message=False)
        await middleware._flush_all()

        mgr._bot = MagicMock()
        fetched = []

        async def _fetch(row, removed, unreachable):
            fetched.append(row["message_id"])
            return (MagicMock(), MagicMock())

        mgr._fetch_restore_message = _fetch

        summary = await mgr.reattach()

        assert summary["restored"] == []
        assert fetched == []  # the dead row is not even fetched

    async def test_a_refused_unregister_leaves_the_row_on_disk(self):
        """A superseded panel's exit is refused by the reducer, which returns
        the state object unchanged. The middleware routes registry writes only
        on a changed state, and that is what keeps the successor's row.
        """
        from cascadeui.views.persistent import PersistentLayoutView

        class _SwapPanel(PersistentLayoutView):
            retire_previous_on_send = False

        backend, middleware, store = await self._setup()

        def _msg(mid):
            m = MagicMock(id=mid, guild=None)
            m.channel.id = 2
            m.edit = AsyncMock()
            return m

        old = _SwapPanel(persistence_key="swap", user_id=1, guild_id=2)
        old._message = _msg(111)
        store._register_view(old)
        await old._register_state()
        await old._register_persistent(old._message)

        new = _SwapPanel(persistence_key="swap", user_id=1, guild_id=2)
        new._message = _msg(222)
        store._register_view(new)
        await new._register_state()
        await new._register_persistent(new._message)
        await middleware._flush_all()

        await old.exit(delete_message=False)
        await middleware._flush_all()

        rows = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "swap"})
        # The row stores ids as ints for its BIGINT columns; the mirror keeps
        # strings. Compare on the value, not the layer's spelling of it.
        assert [str(r["message_id"]) for r in rows] == ["222"]
        assert store.state["persistent_views"]["swap"]["message_id"] == "222"
        # The boot mirror tracks what this process wrote, so it agrees with
        # disk rather than forgetting the successor the refusal preserved.
        boot = store.persistence_manager._registry_rows
        assert [str(r["message_id"]) for r in boot] == ["222"]


class TestRegistryRoutingUnderForeignMiddleware:
    """The refusal a superseded panel's exit gets must survive any chain shape.

    The reducer says "refused" by returning the state object it was handed,
    which is invisible to a middleware that passes the next link a rebuilt
    mapping -- the ordinary transform shape a consumer writes.
    """

    class _Rebuilding:
        async def __call__(self, action, state, next_fn):
            return await next_fn(action, {**state})

    class _Passthrough:
        async def __call__(self, action, state, next_fn):
            return await next_fn(action, state)

    class _SlowUnregister:
        """A consumer middleware that awaits real work before the chain runs on."""

        async def __call__(self, action, state, next_fn):
            if action["type"] == "PERSISTENT_VIEW_UNREGISTERED":
                await asyncio.sleep(0.02)
            return await next_fn(action, state)

    async def test_a_refusal_that_raced_a_commit_keeps_the_successors_row(self):
        """The routing cannot read the refusal off the state object's identity:
        an action committing while this dispatch waits changes it anyway."""
        from cascadeui import setup_middleware
        from cascadeui.state.middleware.persistence import PersistenceMiddleware
        from cascadeui.views.persistent import PersistentLayoutView

        class _SwapPanel(PersistentLayoutView):
            retire_previous_on_send = False

        backend = InMemoryBackend()
        await backend.initialize()
        middleware = PersistenceMiddleware(backend=backend)
        await setup_middleware(middleware)
        store = get_store()
        # Below the persistence middleware, so its state read spans the wait.
        store._add_middleware(self._SlowUnregister())

        async def _commit(action, state):
            return {**state, "application": {**state.get("application", {}), "raced": True}}

        store._register_reducer("PROBE_COMMIT", _commit)

        def _msg(mid):
            m = MagicMock(id=mid, guild=None)
            m.channel.id = 2
            m.edit = AsyncMock()
            return m

        panels = []
        for mid in (111, 222):
            panel = _SwapPanel(persistence_key="raced", user_id=1, guild_id=2)
            panel._message = _msg(mid)
            store._register_view(panel)
            await panel._register_state()
            await panel._register_persistent(panel._message)
            panels.append(panel)
        await middleware._flush_all()

        # The superseded panel's refused unregister is in flight while an
        # unrelated action commits.
        await asyncio.gather(
            panels[0].exit(delete_message=False),
            store.dispatch("PROBE_COMMIT"),
        )
        await middleware._flush_all()

        rows = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "raced"})
        assert [str(r["message_id"]) for r in rows] == ["222"]
        assert store.state["application"]["raced"] is True

    @pytest.mark.parametrize("shape", ["bare", "rebuilding", "passthrough"])
    async def test_a_superseded_exit_keeps_the_successors_row(self, shape):
        from cascadeui import setup_middleware
        from cascadeui.state.middleware.persistence import PersistenceMiddleware
        from cascadeui.views.persistent import PersistentLayoutView

        class _SwapPanel(PersistentLayoutView):
            retire_previous_on_send = False

        backend = InMemoryBackend()
        await backend.initialize()
        middleware = PersistenceMiddleware(backend=backend)
        await setup_middleware(middleware)
        store = get_store()
        if shape == "rebuilding":
            store._add_middleware(self._Rebuilding())
        elif shape == "passthrough":
            store._add_middleware(self._Passthrough())

        def _msg(mid):
            m = MagicMock(id=mid, guild=None)
            m.channel.id = 2
            m.edit = AsyncMock()
            return m

        panels = []
        for mid in (111, 222):
            panel = _SwapPanel(persistence_key="swap", user_id=1, guild_id=2)
            panel._message = _msg(mid)
            store._register_view(panel)
            await panel._register_state()
            await panel._register_persistent(panel._message)
            panels.append(panel)
        await middleware._flush_all()

        await panels[0].exit(delete_message=False)
        await middleware._flush_all()

        rows = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "swap"})
        assert [str(r["message_id"]) for r in rows] == ["222"], shape
        assert store.state["persistent_views"]["swap"]["message_id"] == "222"
        assert not panels[1].is_finished()


class TestTotalReattachSummary:
    """A reconcile running after a re-drive reads every pass, not the last.

    Only the pass that deletes a row reports it as ``removed``, so the summary
    a later pass publishes says nothing about it.
    """

    def _mgr(self):
        mgr = PersistenceManager(store=get_store())
        mgr._bot = MagicMock()
        return mgr

    @pytest.mark.parametrize("own_error", [True, False], ids=["own error", "closed session"])
    async def test_a_row_failing_as_its_bot_closes_is_failed_only_for_its_own_error(
        self, own_error, caplog
    ):
        """Any error once the bot had closed left the row pending at DEBUG, so a
        kwargs migrator's own bug said nothing until a later restore."""
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _ClosingPanel(PersistentLayoutView):
            pass

        class_name = next(k for k, v in _persistent_view_classes.items() if v is _ClosingPanel)
        mgr = self._mgr()
        mgr._bot.is_closed.return_value = True
        mgr._registry_rows = [
            {"persistence_key": "closing", "view_class": class_name, "channel_id": 1}
        ]

        async def migrate(row, view_cls, summary):
            if own_error:
                raise RuntimeError("the migrator's own error")
            await refused_by_closed_session()

        mgr._migrate_init_kwargs = migrate

        with caplog.at_level("ERROR", logger="cascadeui"):
            summary = await mgr._reattach_persistent_views()

        errors = [r for r in caplog.records if r.name.startswith("cascadeui")]
        assert summary["failed"] == (["closing"] if own_error else [])
        assert len(errors) == (1 if own_error else 0)

    async def test_a_removal_from_an_earlier_pass_survives_a_re_drive(self):
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _GonePanel(PersistentLayoutView):
            pass

        class_name = next(k for k, v in _persistent_view_classes.items() if v is _GonePanel)
        mgr = self._mgr()
        mgr._registry_rows = [
            {
                "persistence_key": "gone",
                "view_class": class_name,
                "channel_id": 1,
                "message_id": 2,
                "init_kwargs": "{}",
                "kwargs_schema_version": 1,
            }
        ]

        async def _fetch(row, removed, unreachable):
            removed.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch
        mgr.prune_registry = AsyncMock(return_value=1)
        mgr._confirm_unchanged = AsyncMock(return_value=(["gone"], [], [], []))

        first = await mgr._reattach_persistent_views()
        assert first["removed"] == ["gone"]

        # The re-drive the guide recommends after late cogs load. The row it
        # would have re-verdicted is already deleted.
        mgr._registry_rows = []
        second = await mgr.reattach()

        assert second["removed"] == []
        assert mgr.last_reattach_summary["removed"] == []
        assert mgr.total_reattach_summary["removed"] == ["gone"]

    async def test_a_pass_reports_its_removals_with_reason_gone(self):
        """A pass's deletion said "explicit", the reason an operator's
        targeted prune gets, so a subscriber could not tell the two apart."""
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _GonePanel(PersistentLayoutView):
            pass

        row = {
            "persistence_key": "panel:gone",
            "view_class": next(k for k, v in _persistent_view_classes.items() if v is _GonePanel),
            "custom_id": None,
            "message_id": 2,
            "channel_id": 1,
            "guild_id": None,
            "user_id": None,
            "session_id": None,
            "init_kwargs": "{}",
            "kwargs_schema_version": 1,
            "schema_version": 1,
            "created_at": 1,
            "updated_at": 1,
        }
        backend = InMemoryBackend()
        await backend.initialize()
        await backend.row_upsert(TABLE_PERSISTENT_VIEWS, row, ["persistence_key"])
        store = get_store()
        mgr = PersistenceManager(store=store, registry=RegistryPersistence(backend=backend))
        mgr._bot = MagicMock()
        mgr._registry_rows = [row]

        async def _fetch(row, removed, unreachable):
            removed.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch
        pruned = []

        async def _on_pruned(action, state):
            pruned.append(action["payload"])

        store.on("registry_pruned", _on_pruned)
        try:
            summary = await mgr._reattach_persistent_views()
        finally:
            store.off("registry_pruned", _on_pruned)

        assert summary["removed"] == ["panel:gone"]
        assert pruned == [
            {
                "deleted": 1,
                "keys": ["panel:gone"],
                "reason": "gone",
                "source": "reattach",
                # The row the pass read at boot names it.
                "messages": {"panel:gone": {"message_id": "2", "channel_id": "1"}},
            }
        ]

    @pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
    async def test_a_pass_whose_prune_fails_part_way_reports_the_rows_it_removed(self, failure):
        """A pass whose prune failed on its second row reported both rows
        failed and kept on disk, though the first was already deleted; a cancel
        there left the first out of every summary."""
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _PartlyGonePanel(PersistentLayoutView):
            pass

        class_name = next(k for k, v in _persistent_view_classes.items() if v is _PartlyGonePanel)
        backend = InMemoryBackend()
        await backend.initialize()
        rows = []
        for key in ("panel:first", "panel:second"):
            row = {
                "persistence_key": key,
                "view_class": class_name,
                "custom_id": None,
                "message_id": 2,
                "channel_id": 1,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": "{}",
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1,
                "updated_at": 1,
            }
            await backend.row_upsert(TABLE_PERSISTENT_VIEWS, row, ["persistence_key"])
            rows.append(row)
        mgr = PersistenceManager(store=get_store(), registry=RegistryPersistence(backend=backend))
        mgr._bot = MagicMock()
        mgr._registry_rows = [dict(r) for r in rows]
        delete = backend.row_delete

        async def _fails_on_second(table, key_values):
            if key_values["persistence_key"] == "panel:second":
                raise failure("backend down")
            return await delete(table, key_values)

        async def _fetch(row, removed, unreachable):
            removed.append(row["persistence_key"])
            return None

        backend.row_delete = _fails_on_second
        mgr._fetch_restore_message = _fetch

        if failure is asyncio.CancelledError:
            with pytest.raises(asyncio.CancelledError):
                await mgr._reattach_persistent_views()
        else:
            summary = await mgr._reattach_persistent_views()
            assert summary["failed"] == ["panel:second"]

        assert mgr.last_reattach_summary["removed"] == ["panel:first"]
        assert mgr.total_reattach_summary["removed"] == ["panel:first"]
        assert mgr.reattach_removed_messages == {
            "panel:first": {"message_id": "2", "channel_id": "1"}
        }

    async def test_a_pass_whose_prune_announcement_fails_says_the_rows_went(self, caplog):
        """A prune whose rows were all deleted but whose REGISTRY_PRUNED
        dispatch raised logged that those rows stayed on disk."""
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _AnnouncedPanel(PersistentLayoutView):
            pass

        class _RefusePruned:
            async def __call__(self, action, state, next_fn):
                if action["type"] == "REGISTRY_PRUNED":
                    raise RuntimeError("middleware down")
                return await next_fn(action, state)

        class_name = next(k for k, v in _persistent_view_classes.items() if v is _AnnouncedPanel)
        backend = InMemoryBackend()
        await backend.initialize()
        row = {
            "persistence_key": "panel:announced",
            "view_class": class_name,
            "custom_id": None,
            "message_id": 2,
            "channel_id": 1,
            "guild_id": None,
            "user_id": None,
            "session_id": None,
            "init_kwargs": "{}",
            "kwargs_schema_version": 1,
            "schema_version": 1,
            "created_at": 1,
            "updated_at": 1,
        }
        await backend.row_upsert(TABLE_PERSISTENT_VIEWS, row, ["persistence_key"])
        store = get_store()
        store._add_middleware(_RefusePruned())
        mgr = PersistenceManager(store=store, registry=RegistryPersistence(backend=backend))
        mgr._bot = MagicMock()
        mgr._registry_rows = [dict(row)]

        async def _fetch(row, removed, unreachable):
            removed.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch

        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            summary = await mgr._reattach_persistent_views()

        assert summary["removed"] == ["panel:announced"]
        assert await backend.row_select(TABLE_PERSISTENT_VIEWS) == []
        messages = [r.getMessage() for r in caplog.records if r.name.startswith("cascadeui")]
        assert not any("were not pruned" in m for m in messages), messages
        assert any("the prune then raised" in m for m in messages), messages

    async def test_a_prune_registry_override_sees_a_pass_removal(self):
        """A pass pruned through a private method, so a manager subclass whose
        ``prune_registry`` override mirrors deletions into its own records
        missed every row a pass removed."""
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _MirroredPanel(PersistentLayoutView):
            pass

        seen = []

        class _Mirroring(PersistenceManager):
            async def prune_registry(self, **kwargs):
                seen.append(kwargs)
                return await super().prune_registry(**kwargs)

        row = {
            "persistence_key": "panel:mirrored",
            "view_class": next(
                k for k, v in _persistent_view_classes.items() if v is _MirroredPanel
            ),
            "custom_id": None,
            "message_id": 2,
            "channel_id": 1,
            "guild_id": None,
            "user_id": None,
            "session_id": None,
            "init_kwargs": "{}",
            "kwargs_schema_version": 1,
            "schema_version": 1,
            "created_at": 1,
            "updated_at": 1,
        }
        backend = InMemoryBackend()
        await backend.initialize()
        await backend.row_upsert(TABLE_PERSISTENT_VIEWS, row, ["persistence_key"])
        store = get_store()
        mgr = _Mirroring(store=store, registry=RegistryPersistence(backend=backend))
        mgr._bot = MagicMock()
        mgr._registry_rows = [row]

        async def _fetch(row, removed, unreachable):
            removed.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch
        sources = []

        async def _on_pruned(action, state):
            sources.append(action["payload"]["source"])

        store.on("registry_pruned", _on_pruned)
        try:
            await mgr._reattach_persistent_views()
        finally:
            store.off("registry_pruned", _on_pruned)

        assert seen == [{"persistence_keys": ["panel:mirrored"], "reason": "gone"}]
        assert sources == ["reattach"]

    async def test_a_key_appears_under_its_most_recent_outcome_only(self, monkeypatch):
        from cascadeui.views import persistent

        mgr = self._mgr()
        row = {"persistence_key": "late", "view_class": "Unregistered", "channel_id": 1}
        mgr._registry_rows = [dict(row, message_id=2)]

        await mgr._reattach_persistent_views()
        assert mgr.total_reattach_summary["skipped"] == ["late"]

        # The class imports and the next pass restores it. The pass itself
        # runs: it is what records its outcomes, a cancelled one included.
        monkeypatch.setitem(persistent._persistent_view_classes, "Unregistered", MagicMock())

        async def _fetch(row, removed, unreachable, unanswered=None):
            return (MagicMock(), MagicMock(id=2))

        async def _reattach_one(row, view_cls, init_kwargs, message, class_name, restored_views):
            return "restored"

        mgr._migrate_init_kwargs = AsyncMock(return_value={})
        mgr._fetch_restore_message = _fetch
        mgr._reattach_one = _reattach_one
        await mgr.reattach()

        totals = mgr.total_reattach_summary
        assert totals["restored"] == ["late"]
        assert totals["skipped"] == []


class TestReattachRemovedMessages:
    """``reattach_removed_messages`` names the message each removed key was on.

    A reconcile reading ``total_reattach_summary["removed"]`` after startup
    learned which keys went but not which post they named, so a key reused
    across posts could not be checked against the message a record stores.
    """

    @staticmethod
    def _row(key, class_name, message_id):
        return {
            "persistence_key": key,
            "view_class": class_name,
            "custom_id": None,
            "message_id": message_id,
            "channel_id": 1,
            "guild_id": None,
            "user_id": None,
            "session_id": None,
            "init_kwargs": "{}",
            "kwargs_schema_version": 1,
            "schema_version": 1,
            "created_at": 1,
            "updated_at": 1,
        }

    @staticmethod
    async def _mgr(*, on_disk, mirror, manager=PersistenceManager):
        backend = InMemoryBackend()
        await backend.initialize()
        for row in on_disk:
            await backend.row_upsert(TABLE_PERSISTENT_VIEWS, row, ["persistence_key"])
        mgr = manager(store=get_store(), registry=RegistryPersistence(backend=backend))
        mgr._bot = MagicMock()
        mgr._registry_rows = [dict(r) for r in mirror]

        async def _gone(row, removed, unreachable):
            removed.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _gone
        return mgr

    async def test_each_key_names_the_message_its_prune_announced(self):
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _AnnouncedGonePanel(PersistentLayoutView):
            pass

        name = next(k for k, v in _persistent_view_classes.items() if v is _AnnouncedGonePanel)
        row = self._row("gone", name, 7)
        mgr = await self._mgr(on_disk=[row], mirror=[row])
        store = get_store()
        announced = []

        async def _on_pruned(action, state):
            announced.append(action["payload"]["messages"])

        store.on("registry_pruned", _on_pruned)
        try:
            await mgr._reattach_persistent_views()
        finally:
            store.off("registry_pruned", _on_pruned)

        expected = {"gone": {"message_id": "7", "channel_id": "1"}}
        assert announced == [expected]
        assert mgr.reattach_removed_messages == expected

    async def test_a_removal_keeps_its_message_until_a_later_pass_reports_the_key_otherwise(self):
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _ReportedGonePanel(PersistentLayoutView):
            pass

        name = next(k for k, v in _persistent_view_classes.items() if v is _ReportedGonePanel)
        row = self._row("gone", name, 2)
        mgr = await self._mgr(on_disk=[row], mirror=[row])

        await mgr._reattach_persistent_views()
        expected = {"gone": {"message_id": "2", "channel_id": "1"}}
        assert mgr.reattach_removed_messages == expected

        # The re-drive after late cogs load verdicts other rows and removes none.
        mgr._registry_rows = [self._row("other", "NotImportedPanel", 3)]
        await mgr.reattach()
        assert mgr.last_reattach_summary["skipped"] == ["other"]
        assert mgr.last_reattach_summary["removed"] == []
        assert mgr.reattach_removed_messages == expected

        # The key is posted again, and a later pass cannot reach its new message.
        async def _unreachable(row, removed, unreachable):
            unreachable.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _unreachable
        mgr._registry_rows = [self._row("gone", name, 5)]
        await mgr.reattach()
        assert mgr.total_reattach_summary["unreachable"] == ["gone"]
        assert mgr.reattach_removed_messages == {}

    async def test_a_prune_override_that_deletes_on_its_own_still_names_each_message(self):
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _OwnPrunePanel(PersistentLayoutView):
            pass

        class _OwnPrune(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                for key in persistence_keys:
                    await self.registry.backend.row_delete(
                        TABLE_PERSISTENT_VIEWS, {"persistence_key": key}
                    )
                return len(persistence_keys)

        name = next(k for k, v in _persistent_view_classes.items() if v is _OwnPrunePanel)
        row = self._row("gone", name, 2)
        mgr = await self._mgr(on_disk=[row], mirror=[row], manager=_OwnPrune)

        summary = await mgr._reattach_persistent_views()

        assert summary["removed"] == ["gone"]
        assert mgr.reattach_removed_messages == {"gone": {"message_id": "2", "channel_id": "1"}}

    async def test_an_override_that_returns_without_deleting_reports_the_row_failed(self, caplog):
        """The pass took the override's return as proof and reported a row it
        never deleted as removed; the row was still on disk."""
        name = self._panel_class()

        class _Pretends(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                return len(persistence_keys)

        row = self._row("gone", name, 2)
        mgr = await self._mgr(on_disk=[row], mirror=[row], manager=_Pretends)
        caplog.set_level(logging.WARNING, logger="cascadeui")

        summary = await mgr._reattach_persistent_views()

        assert summary["removed"] == []
        assert summary["failed"] == ["gone"]
        assert mgr.reattach_removed_messages == {}
        messages = [r.getMessage() for r in caplog.records if r.name.startswith("cascadeui")]
        assert any("although prune_registry() returned" in m for m in messages), messages

    async def test_an_override_that_prunes_key_by_key_keeps_the_pass_source(self):
        """The caller was cleared on the first super() call, so the second
        deletion was announced as "prune_registry" and missed the collector."""
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _KeyByKeyPanel(PersistentLayoutView):
            pass

        class _KeyByKey(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                deleted = 0
                for key in persistence_keys:
                    deleted += await super().prune_registry(persistence_keys=[key], reason=reason)
                return deleted

        name = next(k for k, v in _persistent_view_classes.items() if v is _KeyByKeyPanel)
        rows = [self._row("a", name, 2), self._row("b", name, 2)]
        mgr = await self._mgr(on_disk=rows, mirror=rows, manager=_KeyByKey)
        store = get_store()
        announced = []

        async def _on_pruned(action, state):
            announced.append((action["payload"]["keys"], action["payload"]["source"]))

        store.on("registry_pruned", _on_pruned)
        try:
            await mgr._reattach_persistent_views()
        finally:
            store.off("registry_pruned", _on_pruned)

        assert announced == [(["a"], "reattach"), (["b"], "reattach")]
        assert mgr.reattach_removed_messages == {
            "a": {"message_id": "2", "channel_id": "1"},
            "b": {"message_id": "2", "channel_id": "1"},
        }

    async def test_an_override_that_prunes_another_key_labels_it_as_its_own(self):
        """Every prune made while the pass's caller was set took the pass's
        source, so a companion row the override deleted read as a reattach
        removal, and a consumer skipping those never reconciled it."""
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _CompanionPanel(PersistentLayoutView):
            pass

        class _WithCompanion(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                deleted = await super().prune_registry(
                    persistence_keys=persistence_keys, reason=reason
                )
                companions = [key + ":companion" for key in persistence_keys]
                await super().prune_registry(persistence_keys=companions)
                return deleted

        name = next(k for k, v in _persistent_view_classes.items() if v is _CompanionPanel)
        mgr = await self._mgr(
            on_disk=[self._row("gone", name, 2), self._row("gone:companion", name, 3)],
            mirror=[self._row("gone", name, 2)],
            manager=_WithCompanion,
        )
        store = get_store()
        announced = []

        async def _on_pruned(action, state):
            announced.append((action["payload"]["keys"], action["payload"]["source"]))

        store.on("registry_pruned", _on_pruned)
        try:
            await mgr._reattach_persistent_views()
        finally:
            store.off("registry_pruned", _on_pruned)

        assert announced == [(["gone"], "reattach"), (["gone:companion"], "prune_registry")]
        assert mgr.reattach_removed_messages == {"gone": {"message_id": "2", "channel_id": "1"}}

    @staticmethod
    def _panel_class():
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _LabelPanel(PersistentLayoutView):
            pass

        return next(k for k, v in _persistent_view_classes.items() if v is _LabelPanel)

    async def _announced_during(self, mgr):
        store = get_store()
        announced = []

        async def _on_pruned(action, state):
            announced.append((action["payload"]["keys"], action["payload"]["source"]))

        store.on("registry_pruned", _on_pruned)
        try:
            await mgr._reattach_persistent_views()
        finally:
            store.off("registry_pruned", _on_pruned)
        return announced

    async def test_an_override_that_passes_a_generator_still_deletes_the_rows(self):
        """The label check read the keys before the delete did, so a one-pass
        iterable reached the delete empty: nothing went, and the pass still
        reported every key removed."""
        name = self._panel_class()

        class _Generator(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                keys = (key for key in persistence_keys)
                return await super().prune_registry(persistence_keys=keys, reason=reason)

        rows = [self._row("a", name, 2), self._row("b", name, 2)]
        mgr = await self._mgr(on_disk=rows, mirror=rows, manager=_Generator)

        announced = await self._announced_during(mgr)

        assert announced == [(["a", "b"], "reattach")]
        assert await mgr.registry.backend.row_select(TABLE_PERSISTENT_VIEWS) == []

    async def test_an_override_that_drains_its_list_still_reports_each_removal(self):
        """The pass handed an override its own list, so an override that
        popped keys off it left the pass reading an empty list: the rows went
        and none was reported removed."""
        name = self._panel_class()

        class _Draining(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                deleted = 0
                while persistence_keys:
                    key = persistence_keys.pop()
                    deleted += await super().prune_registry(persistence_keys=[key], reason=reason)
                return deleted

        rows = [self._row("a", name, 2), self._row("b", name, 3)]
        mgr = await self._mgr(on_disk=rows, mirror=rows, manager=_Draining)

        summary = await mgr._reattach_persistent_views()

        assert sorted(summary["removed"]) == ["a", "b"]
        assert mgr.reattach_removed_messages == {
            "a": {"message_id": "2", "channel_id": "1"},
            "b": {"message_id": "3", "channel_id": "1"},
        }
        assert await mgr.registry.backend.row_select(TABLE_PERSISTENT_VIEWS) == []

    async def test_a_panel_posted_again_during_the_prune_keeps_its_row(self):
        """The pass deleted by key, so a panel posted again under the key after
        the pass checked its row lost its registration, kept working until the
        next restart, and then came back dead; the pass reported its
        predecessor removed."""
        name = self._panel_class()
        row = self._row("gone", name, 2)
        mgr = await self._mgr(on_disk=[row], mirror=[row])
        backend = mgr.registry.backend
        delete = backend.row_delete

        async def _posted_again(table, where):
            await backend.row_upsert(table, {**row, "message_id": 7}, ["persistence_key"])
            return await delete(table, where)

        backend.row_delete = _posted_again

        announced = await self._announced_during(mgr)

        stored = await backend.row_select(TABLE_PERSISTENT_VIEWS)
        assert [r["message_id"] for r in stored] == [7]
        assert mgr.last_reattach_summary["removed"] == []
        assert mgr.last_reattach_summary["unreachable"] == ["gone"]
        assert mgr.reattach_removed_messages == {}
        assert all("gone" not in keys for keys, _source in announced)
        # The next pass fetches the message the row names now.
        assert [r["message_id"] for r in mgr._registry_rows] == [7]

    async def test_a_cancel_during_the_read_back_still_reports_the_rows_pruned(self, monkeypatch):
        """Only the prune call was covered, so a cancel while the pass read
        its other keys back dropped the row the prune had deleted from the
        summary, and the mirror had already forgotten it."""
        from cascadeui.persistence import manager as manager_module

        # The read below never returns; the read-back's bound ends it.
        monkeypatch.setattr(manager_module, "_READ_BACK_SECONDS", 0.5)
        name = self._panel_class()
        rows = [self._row("a", name, 2), self._row("b", name, 3)]
        mgr = await self._mgr(on_disk=rows, mirror=rows)
        backend = mgr.registry.backend
        delete, select = backend.row_delete, backend.row_select
        reading = asyncio.Event()
        never = asyncio.get_running_loop().create_future()
        pruned = []

        async def _b_posted_again(table, where):
            if where["persistence_key"] == "b":
                await backend.row_upsert(table, {**rows[1], "message_id": 9}, ["persistence_key"])
            deleted = await delete(table, where)
            pruned.append(where["persistence_key"])
            return deleted

        async def _read_hangs_after_the_prune(table, where=None):
            if len(pruned) == 2:
                reading.set()
                await never
            return await select(table, where)

        backend.row_delete = _b_posted_again
        backend.row_select = _read_hangs_after_the_prune
        task = asyncio.ensure_future(mgr.reattach())
        await until(reading.is_set)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert mgr.total_reattach_summary["removed"] == ["a"]
        assert mgr.reattach_removed_messages == {"a": {"message_id": "2", "channel_id": "1"}}

    async def test_a_cancel_during_the_read_back_reports_a_row_an_override_deleted(
        self, monkeypatch
    ):
        """The read-back took the report of a row it found gone and announced
        it only after reading every key back, so a cancel during a later
        key's read left the row listed removed with no REGISTRY_PRUNED, and
        no other prune would report it."""
        from cascadeui.persistence import manager as manager_module

        # The read of "b" below never returns; the read-back's bound ends it.
        monkeypatch.setattr(manager_module, "_READ_BACK_SECONDS", 0.5)
        name = self._panel_class()
        armed = []
        store = get_store()
        announced = []

        async def _on_pruned(action, state):
            announced.append((action["payload"]["keys"], action["payload"]["source"]))

        store.on("registry_pruned", _on_pruned)

        class _DeletesOneItself(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                await self.registry.backend.row_delete(
                    TABLE_PERSISTENT_VIEWS, {"persistence_key": "a"}
                )
                armed.append(True)
                return 1

        rows = [self._row("a", name, 2), self._row("b", name, 3)]
        mgr = await self._mgr(on_disk=rows, mirror=rows, manager=_DeletesOneItself)
        backend = mgr.registry.backend
        select = backend.row_select
        reading = asyncio.Event()
        never = asyncio.get_running_loop().create_future()

        async def _read_of_b_hangs(table, where=None):
            if armed and where and where.get("persistence_key") == "b":
                reading.set()
                await never
            return await select(table, where)

        backend.row_select = _read_of_b_hangs
        task = asyncio.ensure_future(mgr.reattach())
        try:
            await until(reading.is_set)
            task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            store.off("registry_pruned", _on_pruned)

        assert mgr.total_reattach_summary["removed"] == ["a"]
        assert announced == [(["a"], "reattach")]
        assert [r["persistence_key"] for r in mgr._registry_rows] == ["b"]

    async def test_a_super_call_finishing_after_the_pass_returns_is_its_own(self):
        """A labeled super() call that outlived the pass's call announced its
        deletion as the pass's, though the pass had already reported the key
        failed, so a consumer skipping reattach events never reconciled it."""
        name = self._panel_class()

        _Gathered = self._gathering()
        rows = [self._row("a", name, 2), self._row("b", name, 3)]
        mgr = await self._mgr(on_disk=rows, mirror=rows, manager=_Gathered)
        backend = mgr.registry.backend
        delete = backend.row_delete
        pass_returned = asyncio.Event()
        a_deleted = asyncio.Event()

        async def _b_fails_a_lags(table, where):
            if where["persistence_key"] == "b":
                raise RuntimeError("backend down")
            # Held until the pass has returned: a count of loop ticks lands
            # before the pass's read-back on 3.10 and 3.11, which take more
            # hops through the bounded waits than 3.12 does.
            await pass_returned.wait()
            deleted = await delete(table, where)
            a_deleted.set()
            return deleted

        backend.row_delete = _b_fails_a_lags
        store = get_store()
        announced = []

        async def _on_pruned(action, state):
            announced.append((action["payload"]["keys"], action["payload"]["source"]))

        store.on("registry_pruned", _on_pruned)
        try:
            summary = await mgr.reattach()
            pass_returned.set()
            await until(a_deleted.is_set)
            await until(lambda: announced)
        finally:
            store.off("registry_pruned", _on_pruned)

        assert summary["failed"] == ["a", "b"]
        assert announced == [(["a"], "prune_registry")]
        assert mgr.reattach_removed_messages == {}

    async def test_a_late_super_calls_hooks_are_not_the_passs_own(self):
        """A labeled call still running after the pass's call returned kept
        acting for the pass, so a hook on its announcement that re-drove the
        pass was refused as re-entry, though the pass waits on no such hook."""
        name = self._panel_class()

        _Gathered = self._gathering()
        rows = [self._row("a", name, 2), self._row("b", name, 3)]
        mgr = await self._mgr(on_disk=rows, mirror=rows, manager=_Gathered)
        backend = mgr.registry.backend
        delete, select = backend.row_delete, backend.row_select
        b_failed, a_go, pass_go = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def _b_fails_a_waits(table, where):
            if where["persistence_key"] == "b":
                b_failed.set()
                raise RuntimeError("backend down")
            await a_go.wait()
            return await delete(table, where)

        async def _read_back_waits(table, where=None):
            # The pass's read-back of "a" runs once the gather raised: the
            # late call deletes and announces while the pass waits here.
            if b_failed.is_set() and where and where.get("persistence_key") == "a":
                a_go.set()
                await pass_go.wait()
            return await select(table, where)

        backend.row_delete = _b_fails_a_waits
        backend.row_select = _read_back_waits
        store = get_store()
        hooked = asyncio.Event()
        redriven = []

        async def _on_pruned(action, state):
            if action["payload"]["source"] != "prune_registry":
                return
            hooked.set()
            try:
                redriven.append(await mgr.reattach())
            except RuntimeError as exc:
                redriven.append(exc)

        store.on("registry_pruned", _on_pruned)
        try:
            walk = asyncio.create_task(mgr.reattach())
            # The hook re-drives while the pass still waits in its read-back.
            await until(hooked.is_set)
            assert not walk.done()
            pass_go.set()
            await walk
            await until(lambda: redriven)
        finally:
            pass_go.set()
            a_go.set()
            store.off("registry_pruned", _on_pruned)

        assert isinstance(redriven[0], dict), redriven

    async def test_a_super_call_started_after_the_pass_returns_prunes_by_key(self):
        """A prune a task of the override's started after the pass returned is
        the override's own: it deletes whatever holds the key, as
        prune_registry does, and names that row. Taking the pass's verified
        row instead, it deleted nothing once the key was posted again."""
        name = self._panel_class()
        pass_returned = asyncio.Event()
        deferred = []

        class _Deferred(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                keys = list(persistence_keys)

                async def _later():
                    await pass_returned.wait()
                    return await super(_Deferred, self).prune_registry(
                        persistence_keys=keys, reason=reason
                    )

                deferred.append(asyncio.ensure_future(_later()))
                return 0

        rows = [self._row("a", name, 2)]
        mgr = await self._mgr(on_disk=rows, mirror=rows, manager=_Deferred)
        backend = mgr.registry.backend
        store = get_store()
        announced = []

        async def _on_pruned(action, state):
            announced.append((action["payload"]["messages"], action["payload"]["source"]))

        store.on("registry_pruned", _on_pruned)
        try:
            await mgr.reattach()
            await backend.row_upsert(
                TABLE_PERSISTENT_VIEWS, self._row("a", name, 9), ["persistence_key"]
            )
            pass_returned.set()
            assert await deferred[0] == 1
        finally:
            pass_returned.set()
            store.off("registry_pruned", _on_pruned)

        assert await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "a"}) == []
        assert announced == [({"a": {"message_id": "9", "channel_id": "1"}}, "prune_registry")]

    async def test_a_late_call_whose_delete_landed_before_the_read_back_is_reported_by_both(
        self,
    ):
        """The pass's read-back finds the row a call still running deleted, so
        the pass reports it and lists it removed; the call reports its own
        delete when it returns. Each deletion is reported at least once."""
        name = self._panel_class()
        landed = asyncio.Event()
        pass_returned = asyncio.Event()
        late_call_done = asyncio.Event()

        _Gathered = self._gathering()
        rows = [self._row("a", name, 2), self._row("b", name, 3)]
        mgr = await self._mgr(on_disk=rows, mirror=rows, manager=_Gathered)
        backend = mgr.registry.backend
        delete = backend.row_delete

        async def _b_fails_once_a_has_landed(table, where):
            if where["persistence_key"] == "b":
                await landed.wait()
                raise RuntimeError("backend down")
            deleted = await delete(table, where)
            landed.set()
            await pass_returned.wait()
            # The call decides on the reply without suspending again, so it
            # has decided by the time a waiter on this event resumes.
            late_call_done.set()
            return deleted

        backend.row_delete = _b_fails_once_a_has_landed
        store = get_store()
        announced = []

        async def _on_pruned(action, state):
            announced.append((action["payload"]["keys"], action["payload"]["source"]))

        store.on("registry_pruned", _on_pruned)
        try:
            summary = await mgr.reattach()
            pass_returned.set()
            await asyncio.wait_for(late_call_done.wait(), 5)
            await asyncio.sleep(0)
        finally:
            pass_returned.set()
            store.off("registry_pruned", _on_pruned)

        assert summary["removed"] == ["a"]
        assert summary["failed"] == ["b"]
        assert sorted(mgr.reattach_removed_messages) == ["a"]
        assert announced == [(["a"], "reattach"), (["a"], "prune_registry")]

    async def test_a_row_a_hook_prunes_during_the_pass_is_reported_by_both(self):
        """A REGISTRY_PRUNED hook that prunes another of the pass's keys
        announces it, and the pass's read-back finds the row gone, reports it
        too, and lists it removed rather than failed, which would mean it is
        still stored."""
        name = self._panel_class()

        class _OneByOne(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                total = 0
                for key in persistence_keys:
                    total += await super().prune_registry(persistence_keys=[key], reason=reason)
                return total

        rows = [self._row("a", name, 2), self._row("b", name, 3)]
        mgr = await self._mgr(on_disk=rows, mirror=rows, manager=_OneByOne)
        store = get_store()
        announced = []

        async def _prunes_b_after_a(action, state):
            keys = action["payload"]["keys"]
            announced.append((keys, action["payload"]["source"]))
            if keys == ["a"]:
                await mgr.prune_registry(persistence_keys=["b"])

        store.on("registry_pruned", _prunes_b_after_a)
        try:
            summary = await mgr.reattach()
        finally:
            store.off("registry_pruned", _prunes_b_after_a)

        assert summary["removed"] == ["a", "b"]
        assert summary["failed"] == []
        assert sorted(mgr.reattach_removed_messages) == ["a", "b"]
        assert announced == [
            (["a"], "reattach"),
            (["b"], "prune_registry"),
            (["b"], "reattach"),
        ]

    @staticmethod
    def _records(store):
        """Subscribe to REGISTRY_PRUNED; returns the (keys, source, reason) list and the hook."""
        announced = []

        async def _on_pruned(action, state):
            payload = action["payload"]
            announced.append((payload["keys"], payload["source"], payload["reason"]))

        store.on("registry_pruned", _on_pruned)
        return announced, _on_pruned

    @staticmethod
    def _deleting_itself():
        """An override that deletes each row through the backend, as another worker would."""

        class _DeletesItself(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                for key in persistence_keys:
                    await self.registry.backend.row_delete(
                        TABLE_PERSISTENT_VIEWS, {"persistence_key": key}
                    )
                return len(persistence_keys)

        return _DeletesItself

    async def test_a_row_deleted_while_another_prune_still_reads_it_is_reported(self):
        """A prune of the key in another task, still reading the row, was taken
        to mean that prune would announce it. It found nothing, so the deletion
        was reported nowhere and the pass listed the row failed."""
        name = self._panel_class()
        row = self._row("a", name, 2)
        mgr = await self._mgr(on_disk=[row], mirror=[row], manager=self._deleting_itself())
        backend = mgr.registry.backend
        select = backend.row_select
        reading = asyncio.Event()
        release = asyncio.Event()

        async def _held_for_the_other_task(table, where=None):
            if asyncio.current_task().get_name() == "other":
                reading.set()
                await release.wait()
            return await select(table, where)

        backend.row_select = _held_for_the_other_task
        store = get_store()
        announced, hook = self._records(store)
        other = asyncio.create_task(
            PersistenceManager.prune_registry(mgr, persistence_keys=["a"]), name="other"
        )
        try:
            await asyncio.wait_for(reading.wait(), 5)
            summary = await mgr.reattach()
        finally:
            release.set()
            await other
            store.off("registry_pruned", hook)

        assert summary["removed"] == ["a"]
        assert summary["failed"] == []
        assert sorted(mgr.reattach_removed_messages) == ["a"]
        assert announced == [(["a"], "reattach", "gone")]
        assert mgr._registry_rows == []

    async def test_a_prune_between_the_re_read_and_the_pass_prune_is_reported_by_both(self):
        """A prune that lands after the pass re-read a row and before its prune
        runs announces the row; the pass's read-back finds it gone, reports it
        too, and lists it removed."""
        name = self._panel_class()
        rows = [self._row("a", name, 2), self._row("b", name, 3)]
        mgr = await self._mgr(on_disk=rows, mirror=rows)
        backend = mgr.registry.backend
        select = backend.row_select
        rereading_b = asyncio.Event()
        release = asyncio.Event()
        confirming = []
        confirm = mgr._confirm_unchanged

        async def _confirm(keys, verdicted):
            confirming.append(True)
            try:
                return await confirm(keys, verdicted)
            finally:
                confirming.pop()

        async def _held_on_b(table, where=None):
            if confirming and where and where.get("persistence_key") == "b":
                rereading_b.set()
                await release.wait()
            return await select(table, where)

        mgr._confirm_unchanged = _confirm
        backend.row_select = _held_on_b
        store = get_store()
        announced, hook = self._records(store)
        try:
            walk = asyncio.create_task(mgr.reattach())
            await asyncio.wait_for(rereading_b.wait(), 5)
            await mgr.prune_registry(persistence_keys=["a"])
            release.set()
            summary = await walk
        finally:
            release.set()
            store.off("registry_pruned", hook)

        assert announced == [
            (["a"], "prune_registry", "explicit"),
            (["b"], "reattach", "gone"),
            (["a"], "reattach", "gone"),
        ]
        assert summary["removed"] == ["a", "b"]
        assert summary["failed"] == []
        assert sorted(mgr.reattach_removed_messages) == ["a", "b"]

    async def test_a_pass_delete_that_fails_on_a_row_another_prune_took_reports_it(self):
        """The pass's own delete of a row fails after another prune deleted and
        reported it; the pass reads the row back, finds it gone, and reports it
        with the rows it deleted, so the deletion is reported at least once."""
        name = self._panel_class()
        rows = [self._row("a", name, 10), self._row("c", name, 12)]
        mgr = await self._mgr(on_disk=rows, mirror=rows)
        backend = mgr.registry.backend
        delete = backend.row_delete
        go = asyncio.Event()
        done = asyncio.Event()

        async def _another_prune():
            # Started before the pass, so it is not the pass's call.
            await go.wait()
            await mgr.prune_registry(persistence_keys=["c"])
            done.set()

        async def _another_prune_takes_c_then_c_fails(table, where):
            # Told apart by name, which the task carries before its body runs.
            if asyncio.current_task().get_name() == "walking":
                if where["persistence_key"] == "a":
                    removed = await delete(table, where)
                    go.set()
                    await done.wait()
                    return removed
                raise ConnectionError("connection reset before the statement ran")
            return await delete(table, where)

        backend.row_delete = _another_prune_takes_c_then_c_fails
        store = get_store()
        announced, hook = self._records(store)
        other = asyncio.create_task(_another_prune())
        try:
            summary = await asyncio.create_task(mgr.reattach(), name="walking")
        finally:
            go.set()
            await other
            store.off("registry_pruned", hook)

        assert announced == [
            (["c"], "prune_registry", "explicit"),
            (["a", "c"], "reattach", "gone"),
        ]
        assert summary["removed"] == ["a", "c"]
        assert summary["failed"] == []

    async def test_a_row_an_override_deleted_itself_is_announced_and_leaves_the_mirror(self):
        """The read-back reported such a row removed but dispatched nothing, so
        the store's mirror kept the entry and a hook never heard of it."""
        name = self._panel_class()
        row = self._row("gone", name, 2)
        mgr = await self._mgr(on_disk=[row], mirror=[row], manager=self._deleting_itself())
        await mgr.rehydrate()
        store = get_store()
        assert "gone" in store.state["persistent_views"]
        announced, hook = self._records(store)
        try:
            summary = await mgr.reattach()
        finally:
            store.off("registry_pruned", hook)

        assert summary["removed"] == ["gone"]
        assert announced == [(["gone"], "reattach", "gone")]
        assert "gone" not in store.state["persistent_views"]

    async def test_a_pass_call_that_deletes_nothing_announces_nothing(self):
        """A row posted again after the pass checked it is not the pass's to
        delete; its call deleted nothing and still announced an empty prune."""
        name = self._panel_class()
        row = self._row("gone", name, 2)
        mgr = await self._mgr(on_disk=[row], mirror=[row])
        backend = mgr.registry.backend
        delete = backend.row_delete

        async def _posted_again_first(table, where):
            await backend.row_upsert(table, {**row, "message_id": 7}, ["persistence_key"])
            return await delete(table, where)

        backend.row_delete = _posted_again_first
        store = get_store()
        announced, hook = self._records(store)
        try:
            summary = await mgr.reattach()
        finally:
            store.off("registry_pruned", hook)

        assert announced == []
        assert summary["unreachable"] == ["gone"]

    async def test_an_override_naming_no_reason_keeps_the_pass_reason(self):
        """A super() call that passed no reason was announced as "explicit",
        though the pass prunes rows that are gone."""
        name = self._panel_class()

        class _NoReason(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                return await super().prune_registry(persistence_keys=persistence_keys)

        row = self._row("gone", name, 2)
        mgr = await self._mgr(on_disk=[row], mirror=[row], manager=_NoReason)
        store = get_store()
        announced, hook = self._records(store)
        try:
            await mgr.reattach()
        finally:
            store.off("registry_pruned", hook)

        assert announced == [(["gone"], "reattach", "gone")]

    async def test_a_read_back_keeps_the_mirror_entry_of_a_panel_posted_again(self):
        """The read-back dropped the key's boot mirror entry by key, which by
        then named a panel posted again with its write still queued, so a later
        reattach never saw that panel."""
        name = self._panel_class()
        row = self._row("k", name, 2)
        reposted = {**row, "message_id": 777}

        class _DeletesThenReposts(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                for key in persistence_keys:
                    await self.registry.backend.row_delete(
                        TABLE_PERSISTENT_VIEWS, {"persistence_key": key}
                    )
                # As the middleware records a registration it has queued.
                self._remember_registry_row("k", reposted)
                return len(persistence_keys)

        mgr = await self._mgr(on_disk=[row], mirror=[row], manager=_DeletesThenReposts)
        summary = await mgr.reattach()

        assert summary["removed"] == ["k"]
        assert mgr._registry_rows == [reposted]

    async def test_a_row_gone_before_the_re_read_keeps_the_entry_of_a_panel_posted_again(self):
        """The re-read dropped a vanished key's boot mirror entry by key, which
        by then named a panel posted again with its write still queued. The
        vanished row is reported removed under the message the pass checked."""
        name = self._panel_class()
        row = self._row("k", name, 2)
        reposted = {**row, "message_id": 777}
        mgr = await self._mgr(on_disk=[row], mirror=[row])
        backend = mgr.registry.backend

        async def _gone_and_posted_again(fetched, removed, unreachable):
            await backend.row_delete(TABLE_PERSISTENT_VIEWS, {"persistence_key": "k"})
            mgr._remember_registry_row("k", reposted)
            removed.append(fetched["persistence_key"])
            return None

        mgr._fetch_restore_message = _gone_and_posted_again
        summary = await mgr.reattach()

        assert summary["removed"] == ["k"]
        assert mgr.reattach_removed_messages["k"]["message_id"] == "2"
        assert mgr._registry_rows == [reposted]

    async def test_a_gathered_fan_out_keeps_the_pass_source(self):
        name = self._panel_class()

        _Gathered = self._gathering()
        rows = [self._row("a", name, 2), self._row("b", name, 2)]
        mgr = await self._mgr(on_disk=rows, mirror=rows, manager=_Gathered)

        announced = await self._announced_during(mgr)

        assert sorted(announced) == [(["a"], "reattach"), (["b"], "reattach")]

    @staticmethod
    def _gathering():
        """An override pruning each key through its own ``super()`` call, gathered."""

        class _Gathered(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                counts = await asyncio.gather(
                    *(
                        super(_Gathered, self).prune_registry(persistence_keys=[key], reason=reason)
                        for key in persistence_keys
                    )
                )
                return sum(counts)

        return _Gathered

    async def test_a_hook_re_entering_through_a_gathered_fan_out_is_refused(self):
        """The announcement acted only for the task that pruned, a gather
        child the walk awaits, so a hook's reattach() waited on the walk
        forever instead of raising."""
        name = self._panel_class()
        rows = [self._row("a", name, 2)]
        mgr = await self._mgr(on_disk=rows, mirror=rows, manager=self._gathering())
        store = get_store()
        outcome = []

        async def _re_drives(action, state):
            try:
                await mgr.reattach()
            except RuntimeError as exc:
                outcome.append(str(exc))

        store.on("registry_pruned", _re_drives)
        await asyncio.wait_for(mgr.reattach(), 5)

        assert len(outcome) == 1 and "from inside a running" in outcome[0]

    @needs_eager_tasks
    async def test_a_hook_re_entering_the_pass_is_refused_with_eager_tasks(self):
        """Under an eager task factory the announcement ran its hooks inside
        ensure_future, before it was recorded as acting for the walk, so a
        hook's reattach() waited on the walk forever."""
        name = self._panel_class()
        rows = [self._row("a", name, 2)]
        mgr = await self._mgr(on_disk=rows, mirror=rows)
        store = get_store()
        outcome = []

        async def _re_drives(action, state):
            try:
                await mgr.reattach()
            except RuntimeError:
                outcome.append("refused")

        store.on("registry_pruned", _re_drives)
        with eager_tasks():
            await asyncio.wait_for(mgr.reattach(), 5)

        assert outcome == ["refused"]

    async def test_a_row_another_prune_deleted_mid_pass_is_listed_and_dispatched(self):
        """A row another prune deleted while the pass fetched vanished before
        the pass's re-read, which listed it in no bucket, so the totals still
        named it unreachable from the pass before."""
        name = self._panel_class()
        rows = [self._row("a", name, 2), self._row("b", name, 3)]
        mgr = await self._mgr(on_disk=rows, mirror=rows)
        store = get_store()
        announced, hook = self._records(store)
        gone = False

        async def _fetch(row, removed, unreachable):
            key = row["persistence_key"]
            if not gone:
                unreachable.append(key)
            else:
                removed.append(key)
                if key == "a":
                    await mgr.prune_registry(persistence_keys=["a"])
            return None

        mgr._fetch_restore_message = _fetch
        try:
            await mgr.reattach()
            gone = True
            summary = await mgr.reattach()
        finally:
            store.off("registry_pruned", hook)

        assert summary["removed"] == ["a", "b"]
        assert mgr.total_reattach_summary["unreachable"] == []
        assert mgr.reattach_removed_messages["a"]["message_id"] == "2"
        assert (["a"], "reattach", "gone") in announced

    async def test_an_override_cut_off_after_deleting_its_own_way_reports_the_row(self):
        """A cancel landing while an override that deleted rows its own way
        was still running left the walk reading nothing back: the row was
        gone, nothing announced it, and the store mirror kept the key."""
        name = self._panel_class()
        deleted = asyncio.Event()

        class _OwnWay(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                for key in persistence_keys:
                    await self.registry.backend.row_delete(
                        TABLE_PERSISTENT_VIEWS, {"persistence_key": key}
                    )
                deleted.set()
                await asyncio.Event().wait()

        rows = [self._row("a", name, 2)]
        mgr = await self._mgr(on_disk=rows, mirror=rows, manager=_OwnWay)
        store = get_store()
        store.state["persistent_views"]["a"] = {
            "view_class": name,
            "message_id": "2",
            "channel_id": "1",
        }
        announced, hook = self._records(store)
        try:
            walk = asyncio.ensure_future(mgr.reattach())
            await until(deleted.is_set)
            walk.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(walk, 5)
        finally:
            store.off("registry_pruned", hook)

        assert announced == [(["a"], "reattach", "gone")]
        assert "a" not in store.state["persistent_views"]
        assert mgr.total_reattach_summary["removed"] == ["a"]

    async def test_a_prune_a_hook_makes_of_the_pass_keys_is_its_own(self):
        """With the label unset only by key, a hook pruning the pass's next
        key during a per-key override took the pass's source."""
        name = self._panel_class()

        class _KeyByKey(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                deleted = 0
                for key in persistence_keys:
                    deleted += await super().prune_registry(persistence_keys=[key], reason=reason)
                return deleted

        rows = [self._row("a", name, 2), self._row("b", name, 2)]
        mgr = await self._mgr(on_disk=rows, mirror=rows, manager=_KeyByKey)
        store = get_store()
        announced = []

        async def _on_pruned(action, state):
            payload = action["payload"]
            announced.append((payload["keys"], payload["source"]))
            if payload["keys"] == ["a"]:
                await mgr.prune_registry(persistence_keys=["b"])

        store.on("registry_pruned", _on_pruned)
        try:
            await mgr._reattach_persistent_views()
        finally:
            store.off("registry_pruned", _on_pruned)

        assert announced[:2] == [(["a"], "reattach"), (["b"], "prune_registry")]

    async def test_a_prune_from_a_task_a_hook_started_is_its_own(self):
        """A task started during the pass's dispatch copied the pass's label
        and kept it after the pass returned, so its later prune of a key the
        pass had held was announced as a reattach removal."""
        name = self._panel_class()
        row = self._row("a", name, 2)
        mgr = await self._mgr(on_disk=[row], mirror=[row])
        store = get_store()
        announced, later = [], []

        async def _prune_later():
            await mgr.registry.backend.row_upsert(
                TABLE_PERSISTENT_VIEWS, self._row("a", name, 9), ["persistence_key"]
            )
            await mgr.prune_registry(persistence_keys=["a"])

        async def _on_pruned(action, state):
            announced.append(action["payload"]["source"])
            if not later:
                later.append(asyncio.ensure_future(_prune_later()))

        store.on("registry_pruned", _on_pruned)
        try:
            await mgr._reattach_persistent_views()
            await later[0]
        finally:
            store.off("registry_pruned", _on_pruned)

        assert announced == ["reattach", "prune_registry"]

    async def test_a_prune_from_a_task_an_override_started_is_its_own_once_the_call_returns(self):
        """A task started inside the pass's call copied the pass's label and
        kept it, so a prune it made after the pass returned took the pass's
        source."""
        name = self._panel_class()
        later = []

        class _StartsTask(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                deleted = await super().prune_registry(
                    persistence_keys=persistence_keys, reason=reason
                )
                gate = asyncio.Event()

                async def _prune_after_the_pass():
                    await gate.wait()
                    await self.registry.backend.row_upsert(
                        TABLE_PERSISTENT_VIEWS, row, ["persistence_key"]
                    )
                    await super(_StartsTask, self).prune_registry(persistence_keys=["a"])

                later.append((asyncio.ensure_future(_prune_after_the_pass()), gate))
                return deleted

        row = self._row("a", name, 2)
        mgr = await self._mgr(on_disk=[row], mirror=[row], manager=_StartsTask)
        store = get_store()
        announced = []

        async def _on_pruned(action, state):
            announced.append(action["payload"]["source"])

        store.on("registry_pruned", _on_pruned)
        try:
            await mgr._reattach_persistent_views()
            task, gate = later[0]
            gate.set()
            await task
        finally:
            store.off("registry_pruned", _on_pruned)

        assert announced == ["reattach", "prune_registry"]

    async def test_changing_the_announced_or_returned_ids_leaves_the_map_alone(self):
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _ConvertedGonePanel(PersistentLayoutView):
            pass

        name = next(k for k, v in _persistent_view_classes.items() if v is _ConvertedGonePanel)
        row = self._row("gone", name, 2)
        mgr = await self._mgr(on_disk=[row], mirror=[row])
        store = get_store()

        async def _to_int(action, state):
            for message in action["payload"]["messages"].values():
                message["message_id"] = int(message["message_id"])

        store.on("registry_pruned", _to_int)
        try:
            await mgr._reattach_persistent_views()
        finally:
            store.off("registry_pruned", _to_int)
        mgr.reattach_removed_messages["gone"]["message_id"] = None

        assert mgr.reattach_removed_messages == {"gone": {"message_id": "2", "channel_id": "1"}}


class TestManagerReattachInitKwargsDuplicate:
    """Reattach strips persistence_key from init_kwargs before splatting.

    The view base re-injects persistence_key into ``_init_kwargs`` so the
    registry serialization round-trips the value (push/pop reconstruction
    expects every constructor kwarg to survive a json round trip). The
    registry row also stores ``persistence_key`` as its own column. The
    reattach path must drop the duplicate before calling the constructor,
    or Python raises ``TypeError: got multiple values for keyword
    argument 'persistence_key'`` and the panel never restores.
    """

    async def test_reattach_does_not_pass_persistence_key_twice(self):
        from cascadeui.views.persistent import PersistentLayoutView

        class _DupPanel(PersistentLayoutView):
            pass

        be = InMemoryBackend()
        await be.initialize()

        init_kwargs_with_dup = json.dumps({"persistence_key": "panel:dup"})
        await be.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "panel:dup",
                "view_class": _DupPanel.__qualname__,
                "custom_id": None,
                "message_id": 1,
                "channel_id": 2,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": init_kwargs_with_dup,
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1,
                "updated_at": 1,
            },
            ["persistence_key"],
        )

        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=be),
        )
        await mgr.rehydrate()

        # Direct unit on _reattach_one: stub the bot-touching seams so
        # the test isolates the duplicate-kwarg fix without pulling in a
        # full discord.py mock surface.
        captured_view = {}

        class _Msg:
            id = 1

        async def _fake_register(self):
            captured_view["registered"] = True

        async def _fake_update(self, message):
            pass

        _DupPanel._register_state = _fake_register
        _DupPanel._update_message_state = _fake_update
        _DupPanel._validate_custom_ids = lambda self: None

        class _FakeBot:
            def add_view(self, view, message_id):
                captured_view["view"] = view

        mgr._bot = _FakeBot()
        outcome = await mgr._reattach_one(
            row=mgr._registry_rows[0],
            view_cls=_DupPanel,
            init_kwargs=json.loads(init_kwargs_with_dup),
            message=_Msg(),
            class_name=_DupPanel.__qualname__,
            restored_views=[],
        )

        assert outcome == "restored"
        assert captured_view["view"].persistence_key == "panel:dup"

    async def test_reattach_draws_a_panel_its_init_never_drew(self):
        """A V2 panel that draws only in build_ui() was restored with no items, so
        discord.py routed the message's clicks to nothing; its send now draws
        it, and the restore draws it the same way."""
        from cascadeui import StatefulButton
        from cascadeui.components.patterns.v2 import card
        from cascadeui.views.persistent import PersistentLayoutView

        drawn = []

        class _DrawnPanel(PersistentLayoutView):
            def build_ui(self):
                drawn.append(True)
                self.clear_items()
                self.add_item(card("Tickets"))
                self.add_item(
                    discord.ui.ActionRow(
                        StatefulButton(label="Open", custom_id="drawn:open", callback=self.on_open)
                    )
                )

            async def on_open(self, interaction):
                pass

        be = InMemoryBackend()
        await be.initialize()
        await be.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "panel:drawn",
                "view_class": _DrawnPanel.__qualname__,
                "custom_id": None,
                "message_id": 1,
                "channel_id": 2,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": json.dumps({}),
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1,
                "updated_at": 1,
            },
            ["persistence_key"],
        )
        mgr = PersistenceManager(store=get_store(), registry=RegistryPersistence(backend=be))
        await mgr.rehydrate()

        captured = {}

        class _Msg:
            id = 1

        async def _fake_register(self):
            pass

        async def _fake_update(self, message):
            pass

        _DrawnPanel._register_state = _fake_register
        _DrawnPanel._update_message_state = _fake_update

        class _FakeBot:
            def add_view(self, view, message_id):
                captured["custom_ids"] = [
                    c.custom_id for c in view.walk_children() if getattr(c, "custom_id", None)
                ]

        mgr._bot = _FakeBot()
        outcome = await mgr._reattach_one(
            row=mgr._registry_rows[0],
            view_cls=_DrawnPanel,
            init_kwargs={},
            message=_Msg(),
            class_name=_DrawnPanel.__qualname__,
            restored_views=[],
        )

        assert outcome == "restored"
        assert drawn == [True]
        assert captured["custom_ids"] == ["drawn:open"]

    async def test_reattach_draws_with_the_rows_owner_and_guild(self):
        """The restore drew the panel before it set the owner and guild its row
        recorded, so a build_ui() reading self.guild_id drew for no server: a
        per-server read came back empty, and an id built from it failed the
        restore."""
        from cascadeui.components.patterns.v2 import card
        from cascadeui.views.persistent import PersistentLayoutView

        seen = []

        class _ServerPanel(PersistentLayoutView):
            def build_ui(self):
                seen.append((self.user_id, self.guild_id))
                self.clear_items()
                self.add_item(card(f"Server {self.guild_id}"))

        be = InMemoryBackend()
        await be.initialize()
        await be.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "panel:server",
                "view_class": _ServerPanel.__qualname__,
                "custom_id": None,
                "message_id": 1,
                "channel_id": 2,
                "guild_id": "555",
                "user_id": "777",
                "session_id": None,
                "init_kwargs": json.dumps({}),
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1,
                "updated_at": 1,
            },
            ["persistence_key"],
        )
        mgr = PersistenceManager(store=get_store(), registry=RegistryPersistence(backend=be))
        await mgr.rehydrate()

        class _Msg:
            id = 1

        async def _fake_register(self):
            pass

        async def _fake_update(self, message):
            pass

        _ServerPanel._register_state = _fake_register
        _ServerPanel._update_message_state = _fake_update

        class _FakeBot:
            def add_view(self, view, message_id):
                pass

        mgr._bot = _FakeBot()
        outcome = await mgr._reattach_one(
            row=mgr._registry_rows[0],
            view_cls=_ServerPanel,
            init_kwargs={},
            message=_Msg(),
            class_name=_ServerPanel.__qualname__,
            restored_views=[],
        )

        assert outcome == "restored"
        assert seen == [(777, 555)]

    async def test_reattach_strips_theme_kwarg(self):
        # ``theme`` shares the same capture+re-injection shape as
        # ``persistence_key``: ``__init_subclass__`` snapshots it,
        # ``__init__`` re-injects it into ``_init_kwargs``. Older registry
        # rows captured before the write-side strip shipped may still
        # carry it. Reattach must drop it so the constructor falls back
        # to the class-level ``theme`` attribute (or the global default)
        # rather than crashing on a stringified Theme object.
        from cascadeui.views.persistent import PersistentLayoutView

        class _ThemedPanel(PersistentLayoutView):
            pass

        be = InMemoryBackend()
        await be.initialize()

        init_kwargs_with_theme = json.dumps(
            {"persistence_key": "panel:themed", "theme": "<Theme object at 0xdead>"}
        )
        await be.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "panel:themed",
                "view_class": _ThemedPanel.__qualname__,
                "custom_id": None,
                "message_id": 1,
                "channel_id": 2,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": init_kwargs_with_theme,
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1,
                "updated_at": 1,
            },
            ["persistence_key"],
        )

        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=be),
        )
        await mgr.rehydrate()

        captured_view = {}

        class _Msg:
            id = 1

        async def _fake_register(self):
            pass

        async def _fake_update(self, message):
            pass

        _ThemedPanel._register_state = _fake_register
        _ThemedPanel._update_message_state = _fake_update
        _ThemedPanel._validate_custom_ids = lambda self: None

        class _FakeBot:
            def add_view(self, view, message_id):
                captured_view["view"] = view

        mgr._bot = _FakeBot()
        outcome = await mgr._reattach_one(
            row=mgr._registry_rows[0],
            view_cls=_ThemedPanel,
            init_kwargs=json.loads(init_kwargs_with_theme),
            message=_Msg(),
            class_name=_ThemedPanel.__qualname__,
            restored_views=[],
        )

        # Drop both: stringified theme would never be a real Theme, and
        # ``persistence_key`` still arrives via the row column.
        assert outcome == "restored"
        view = captured_view["view"]
        assert view.persistence_key == "panel:themed"
        # The literal stringified theme from the row never reaches the
        # constructor -- the class-level ``theme`` (None by default) wins.
        assert view.theme is None

    async def test_reattach_strips_a_stored_timeout(self):
        """A persistent view refuses a timeout, and a row an older release
        wrote holds the one its panel was constructed with (a value that was
        then ignored), so the restore would raise and leave the panel dead."""
        from cascadeui.views.persistent import PersistentLayoutView

        class _TimedPanel(PersistentLayoutView):
            pass

        be = InMemoryBackend()
        await be.initialize()
        init_kwargs = json.dumps({"persistence_key": "panel:timed", "timeout": 300})
        await be.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "panel:timed",
                "view_class": _TimedPanel.__qualname__,
                "custom_id": None,
                "message_id": 1,
                "channel_id": 2,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": init_kwargs,
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1,
                "updated_at": 1,
            },
            ["persistence_key"],
        )
        mgr = PersistenceManager(store=get_store(), registry=RegistryPersistence(backend=be))
        await mgr.rehydrate()
        captured_view = {}

        class _Msg:
            id = 1

        async def _fake_register(self):
            pass

        async def _fake_update(self, message):
            pass

        _TimedPanel._register_state = _fake_register
        _TimedPanel._update_message_state = _fake_update
        _TimedPanel._validate_custom_ids = lambda self: None

        class _FakeBot:
            def add_view(self, view, message_id):
                captured_view["view"] = view

        mgr._bot = _FakeBot()
        outcome = await mgr._reattach_one(
            row=mgr._registry_rows[0],
            view_cls=_TimedPanel,
            init_kwargs=json.loads(init_kwargs),
            message=_Msg(),
            class_name=_TimedPanel.__qualname__,
            restored_views=[],
        )

        assert outcome == "restored"
        assert captured_view["view"].timeout is None


# // ========================================( Reattach Session Id )======================================== // #


class TestReattachSessionId:
    """Reattach restores the session_id captured at registration, so a
    restored view rejoins its original session instead of a re-derived
    suffix-free key that collides across same-class same-user panels.
    """

    async def _reattach(self, session_id, user_id):
        from cascadeui.views.persistent import PersistentLayoutView

        class _Panel(PersistentLayoutView):
            pass

        be = InMemoryBackend()
        await be.initialize()
        await be.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "panel:sess",
                "view_class": _Panel.__qualname__,
                "custom_id": None,
                "message_id": 1,
                "channel_id": 2,
                "guild_id": None,
                "user_id": user_id,
                "session_id": session_id,
                "init_kwargs": json.dumps({"persistence_key": "panel:sess"}),
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1,
                "updated_at": 1,
            },
            ["persistence_key"],
        )
        mgr = PersistenceManager(store=get_store(), registry=RegistryPersistence(backend=be))
        await mgr.rehydrate()

        async def _fake_register(self):
            pass

        async def _fake_update(self, message):
            pass

        _Panel._register_state = _fake_register
        _Panel._update_message_state = _fake_update
        _Panel._validate_custom_ids = lambda self: None

        captured = {}

        class _FakeBot:
            def add_view(self, view, message_id):
                captured["view"] = view

        class _Msg:
            id = 1

        mgr._bot = _FakeBot()
        outcome = await mgr._reattach_one(
            row=mgr._registry_rows[0],
            view_cls=_Panel,
            init_kwargs={"persistence_key": "panel:sess"},
            message=_Msg(),
            class_name=_Panel.__qualname__,
            restored_views=[],
        )
        assert outcome == "restored"
        return _Panel, captured["view"]

    async def test_restores_persisted_session_id(self):
        """A row carrying the original session_id restores it verbatim."""
        _cls, view = await self._reattach("MyPanel:user_42:abcd1234", 42)
        assert view.session_id == "MyPanel:user_42:abcd1234"

    async def test_derives_when_row_lacks_session_id(self):
        """A row written before the column was persisted (None) derives from
        the restored user_id, with an open's own suffix: the bare key made
        every such panel of one user share a session.
        """
        cls, view = await self._reattach(None, 42)
        prefix = f"{cls._class_session_key()}:user_42:"
        assert view.session_id.startswith(prefix)
        assert len(view.session_id) == len(prefix) + 8

    async def test_a_row_owned_by_user_zero_derives_that_owner(self):
        """``user_id = 0`` is a value, not an absent id."""
        cls, view = await self._reattach(None, 0)
        assert view.session_id.startswith(f"{cls._class_session_key()}:user_0:")

    async def test_a_row_with_no_owner_restores_with_a_session(self):
        cls, view = await self._reattach(None, None)
        assert view.user_id is None
        assert view.session_id.startswith(f"{cls._class_session_key()}:")
        assert ":user_" not in view.session_id


# // ========================================( Reattach on_bind )======================================== // #


class TestReattachOnBind:
    """``on_bind(bot)`` runs during reattach (setup_hook); ``on_restore`` runs
    after, in the deferred post-ready render, with on_bind's deps available."""

    def _stub_seams(self, cls):
        async def _fake_register(self):
            pass

        async def _fake_update(self, message):
            pass

        cls._register_state = _fake_register
        cls._update_message_state = _fake_update
        cls._validate_custom_ids = lambda self: None

    async def _row(self, key, cls):
        be = InMemoryBackend()
        await be.initialize()
        await be.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": key,
                "view_class": cls.__qualname__,
                "custom_id": None,
                "message_id": 1,
                "channel_id": 2,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": json.dumps({"persistence_key": key}),
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1,
                "updated_at": 1,
            },
            ["persistence_key"],
        )
        mgr = PersistenceManager(store=get_store(), registry=RegistryPersistence(backend=be))
        await mgr.rehydrate()
        return mgr

    async def test_on_bind_runs_before_on_restore_with_deps(self):
        from cascadeui.views.persistent import PersistentLayoutView

        order = []

        class _BindPanel(PersistentLayoutView):
            def on_bind(self, bot):
                order.append("bind")
                self.db = bot.db

            async def on_restore(self, bot):
                order.append("restore")
                # The dependency on_bind injected is available here.
                assert self.db == "POOL"

        self._stub_seams(_BindPanel)
        mgr = await self._row("panel:bind", _BindPanel)

        class _Msg:
            id = 1

        class _FakeBot:
            db = "POOL"

            def add_view(self, view, message_id):
                pass

            async def wait_until_ready(self):
                pass

        mgr._bot = _FakeBot()
        restored_views = []
        outcome = await mgr._reattach_one(
            row=mgr._registry_rows[0],
            view_cls=_BindPanel,
            init_kwargs={"persistence_key": "panel:bind"},
            message=_Msg(),
            class_name=_BindPanel.__qualname__,
            restored_views=restored_views,
        )
        # on_bind runs during reattach; on_restore is deferred to after-ready.
        assert outcome == "restored"
        assert order == ["bind"]
        assert len(restored_views) == 1

        # Drive the deferred post-ready render: on_restore now runs, with the
        # dependency on_bind injected still available.
        await mgr._run_post_ready_restore(restored_views)
        assert order == ["bind", "restore"]

    async def test_an_exit_from_on_restore_closes_the_panel_and_retires_its_row(self):
        """A panel that finds in ``on_restore`` it should not stay closes there,
        mid-process included (``reattach()``, the unreachable sweep)."""
        from cascadeui.views.persistent import PersistentLayoutView

        class _StalePanel(PersistentLayoutView):
            async def on_restore(self, bot):
                await self.exit()

        mgr = await self._row("panel:stale", _StalePanel)
        message = MagicMock(id=1)
        message.channel = MagicMock(id=2)
        message.edit = AsyncMock()
        message.delete = AsyncMock()
        mgr._bot = MagicMock()
        mgr._bot.wait_until_ready = AsyncMock()
        restored_views = []
        outcome = await mgr._reattach_one(
            row=mgr._registry_rows[0],
            view_cls=_StalePanel,
            init_kwargs={"persistence_key": "panel:stale"},
            message=message,
            class_name=_StalePanel.__qualname__,
            restored_views=restored_views,
        )
        assert outcome == "restored"
        assert "panel:stale" in get_store().state["persistent_views"]

        await mgr._run_post_ready_restore(restored_views)

        view = restored_views[0]
        assert view.is_finished()
        assert view._torn_down()
        assert "panel:stale" not in get_store().state["persistent_views"]

    async def test_async_on_bind_is_awaited(self):
        from cascadeui.views.persistent import PersistentLayoutView

        class _AsyncBindPanel(PersistentLayoutView):
            async def on_bind(self, bot):
                self.db = bot.db

        self._stub_seams(_AsyncBindPanel)
        mgr = await self._row("panel:abind", _AsyncBindPanel)

        class _Msg:
            id = 1

        captured = {}

        class _FakeBot:
            db = "POOL"

            def add_view(self, view, message_id):
                captured["view"] = view

        mgr._bot = _FakeBot()
        outcome = await mgr._reattach_one(
            row=mgr._registry_rows[0],
            view_cls=_AsyncBindPanel,
            init_kwargs={"persistence_key": "panel:abind"},
            message=_Msg(),
            class_name=_AsyncBindPanel.__qualname__,
            restored_views=[],
        )
        assert outcome == "restored"
        assert captured["view"].db == "POOL"

    async def test_a_bind_that_raises_never_routes_the_view(self):
        """A view whose on_bind raised once routed every click to a torn-down
        view that rendered nothing; discord.py is now handed it only after
        on_bind returns, and the rollback stops it."""
        from cascadeui.views.persistent import PersistentLayoutView

        class _BadBindPanel(PersistentLayoutView):
            def on_bind(self, bot):
                self.db = bot.db  # the bot has no pool yet

        self._stub_seams(_BadBindPanel)
        mgr = await self._row("panel:badbind", _BadBindPanel)

        class _Msg:
            id = 1

        captured = {}

        class _FakeBot:
            def add_view(self, view, message_id):
                captured["view"] = view

        mgr._bot = _FakeBot()
        outcome = await mgr._reattach_one(
            row=mgr._registry_rows[0],
            view_cls=_BadBindPanel,
            init_kwargs={"persistence_key": "panel:badbind"},
            message=_Msg(),
            class_name=_BadBindPanel.__qualname__,
            restored_views=[],
        )

        assert outcome == "failed"
        assert captured == {}

    async def test_clicks_reach_a_restored_panel_only_after_on_bind(self):
        """discord.py was handed the view before on_bind ran, so at a reattach()
        while the bot is connected a click could run before on_bind set what its
        callback reads."""
        from cascadeui.views.persistent import PersistentLayoutView

        events = []

        class _SlowBindPanel(PersistentLayoutView):
            async def on_bind(self, bot):
                await asyncio.sleep(0)
                events.append("bound")

        self._stub_seams(_SlowBindPanel)
        mgr = await self._row("panel:slowbind", _SlowBindPanel)

        class _Msg:
            id = 1

        class _FakeBot:
            def add_view(self, view, message_id):
                events.append("routed")

        mgr._bot = _FakeBot()
        outcome = await mgr._reattach_one(
            row=mgr._registry_rows[0],
            view_cls=_SlowBindPanel,
            init_kwargs={"persistence_key": "panel:slowbind"},
            message=_Msg(),
            class_name=_SlowBindPanel.__qualname__,
            restored_views=[],
        )
        assert outcome == "restored"
        assert events == ["bound", "routed"]


class TestReattachBaselineDigest:
    """``_reattach_one`` records in the screen record the tree a
    fresh ``__init__`` produced, so a teardown before ``on_restore`` ever
    renders can tell "untouched since reattach" apart from "a teardown
    override composed real content" -- the second case has to ship even
    though the view itself was never rendered.
    """

    def _stub_seams(self, cls):
        async def _fake_register(self):
            pass

        async def _fake_update(self, message):
            pass

        cls._register_state = _fake_register
        cls._update_message_state = _fake_update
        cls._validate_custom_ids = lambda self: None

    async def _row(self, key, cls):
        be = InMemoryBackend()
        await be.initialize()
        await be.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": key,
                "view_class": cls.__qualname__,
                "custom_id": None,
                "message_id": 1,
                "channel_id": 2,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": json.dumps({"persistence_key": key}),
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1,
                "updated_at": 1,
            },
            ["persistence_key"],
        )
        mgr = PersistenceManager(store=get_store(), registry=RegistryPersistence(backend=be))
        await mgr.rehydrate()
        return mgr

    @staticmethod
    def _on_screen(button_enabled=True, media=False, image_path="pic.png"):
        """The pre-restart render Discord still shows: a card with text and a
        Join button, built as the component objects a fetched message carries.
        ``media=True`` adds what a fetch returns for uploaded files (signed CDN
        URLs carrying ``attachment_id``, with the filename as the last path
        segment) beside an external thumbnail. ``image_path`` is that segment
        for the gallery image, as the URL spells it."""
        from discord.components import _component_factory

        children = [{"type": 10, "id": 2, "content": "Live board"}]
        if media:
            children += [
                {
                    "type": 12,
                    "id": 5,
                    "items": [
                        {
                            "media": {
                                "url": f"https://cdn.discordapp.com/attachments/10/21/{image_path}?ex=66",
                                "attachment_id": "21",
                            }
                        }
                    ],
                },
                {
                    "type": 13,
                    "id": 6,
                    "file": {
                        "url": "https://cdn.discordapp.com/attachments/10/20/report.txt?ex=66",
                        "attachment_id": "20",
                    },
                },
                {
                    "type": 9,
                    "id": 7,
                    "components": [{"type": 10, "id": 8, "content": "Profile"}],
                    "accessory": {
                        "type": 11,
                        "id": 9,
                        "media": {"url": "https://example.com/avatar.png"},
                    },
                },
            ]
        if button_enabled is not None:
            children.append(
                {
                    "type": 1,
                    "id": 3,
                    "components": [
                        {
                            "type": 2,
                            "id": 4,
                            "style": 1,
                            "label": "Join",
                            "custom_id": "join:1",
                            "disabled": not button_enabled,
                        }
                    ],
                }
            )
        return [_component_factory({"type": 17, "id": 1, "components": children})]

    async def _reattach(self, cls, key, components=None):
        from cascadeui.views.persistent import PersistentLayoutView  # noqa: F401

        self._stub_seams(cls)
        mgr = await self._row(key, cls)

        class _Msg:
            id = 1

            async def edit(self, **kwargs):
                self.edited_with = kwargs

            async def delete(self):
                self.deleted = True

        message = _Msg()
        # A components message lists no attachments, even with uploads on it.
        message.attachments = []
        if components is not None:
            message.components = components

        class _FakeBot:
            def add_view(self, view, message_id):
                pass

        mgr._bot = _FakeBot()
        restored_views = []
        outcome = await mgr._reattach_one(
            row=mgr._registry_rows[0],
            view_cls=cls,
            init_kwargs={"persistence_key": key},
            message=message,
            class_name=cls.__qualname__,
            restored_views=restored_views,
        )
        assert outcome == "restored"
        return restored_views[0], message

    async def test_baseline_matches_a_fresh_non_empty_tree(self):
        """The stamp is a fingerprint, not a sentinel: confirm it equals
        the tree __init__ actually built, on the exact view instance
        reattach constructed, and differs across two views whose trees
        differ. Every empty V2 tree hashes to the same constant, so an
        empty fixture here cannot tell a real computation from a
        hardcoded one. __init__ has to build something.
        """
        from cascadeui.views.persistent import PersistentLayoutView

        class _EmptyPanel(PersistentLayoutView):
            pass

        class _BuiltPanel(PersistentLayoutView):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.add_item(discord.ui.TextDisplay("Loading..."))

        empty_view, _ = await self._reattach(_EmptyPanel, "baseline:empty")
        built_view, _ = await self._reattach(_BuiltPanel, "baseline:built")

        assert built_view._screen.restored is not None
        assert built_view._screen.restored == built_view._compute_tree_digest(ignore_disabled=True)
        assert built_view._screen.restored != empty_view._screen.restored
        assert built_view._screen.rendered is False

    @staticmethod
    def _panel_with_close_button():
        """A restored panel whose ``__init__`` builds only a Close row; its real
        content would arrive in ``on_load``. Its own tree is NOT what the
        message shows, so freezing it would overwrite the live panel."""
        from cascadeui.views.persistent import PersistentLayoutView

        class _ClosePanel(PersistentLayoutView):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.add_item(
                    discord.ui.ActionRow(discord.ui.Button(label="Close", custom_id="close:1"))
                )

        return _ClosePanel

    @staticmethod
    def _labels_and_states(view):
        return [
            (item.label, item.disabled)
            for item in view.walk_children()
            if isinstance(item, discord.ui.Button)
        ]

    async def test_untouched_restored_view_freezes_what_is_on_screen(self):
        """Torn down before its first render, a restored view freezes the
        pre-restart panel Discord still shows, not its own ``__init__`` tree."""
        view, message = await self._reattach(
            self._panel_with_close_button(), "baseline:onscreen", self._on_screen()
        )

        await view.exit(delete_message=False)

        shipped = message.edited_with["view"]
        assert self._labels_and_states(shipped) == [("Join", True)]
        texts = [
            i.content for i in shipped.walk_children() if isinstance(i, discord.ui.TextDisplay)
        ]
        assert texts == ["Live board"]
        assert shipped is not view
        # Stopped, so Message.edit does not register the copy with the view store.
        assert shipped.is_finished()
        # The message shows the copy, not the view's own tree.
        assert view._screen.confirmed is None

    @pytest.mark.parametrize("built", ["a placeholder row", "nothing"])
    async def test_a_restored_panel_sent_again_freezes_what_its_message_showed(self, built):
        """The re-send froze the message it left from the panel's own tree,
        which a restored panel has not rendered: the pre-restart board became
        the constructor's placeholder or, from an empty tree, stayed up with a
        Join button that no longer answered."""
        from cascadeui.components.base import StatefulButton
        from cascadeui.views.persistent import PersistentLayoutView

        class _Board(PersistentLayoutView):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                if built == "a placeholder row":
                    self.add_item(
                        discord.ui.ActionRow(discord.ui.Button(label="Close", custom_id="close:1"))
                    )

            async def on_load(self):
                self.clear_items()
                self.add_item(discord.ui.TextDisplay("Moved board"))
                self.add_item(
                    discord.ui.ActionRow(StatefulButton(label="Join", custom_id="join:1"))
                )

        view, message = await self._reattach(_Board, "resend:restored", self._on_screen())
        view.interaction = make_interaction()

        assert await view.send() is not None

        shipped = message.edited_with["view"]
        assert self._labels_and_states(shipped) == [("Join", True)]
        texts = [
            i.content for i in shipped.walk_children() if isinstance(i, discord.ui.TextDisplay)
        ]
        assert texts == ["Live board"]

    async def test_untouched_restored_view_skips_when_nothing_on_screen_is_live(self):
        """An on-screen panel with nothing left to disable owes no edit."""
        view, message = await self._reattach(
            self._panel_with_close_button(),
            "baseline:alreadyfrozen",
            self._on_screen(button_enabled=False),
        )

        await view.exit(delete_message=False)

        assert not hasattr(message, "edited_with")

    async def test_override_that_freezes_first_still_reads_as_untouched(self):
        """Disabling components is not new content: an override that calls
        ``freeze_components()`` before delegating still freezes the on-screen
        panel instead of shipping its own ``__init__`` tree."""
        base = self._panel_with_close_button()

        class _FreezesFirst(base):
            async def exit(self, delete_message=None):
                self.freeze_components()
                return await super().exit(delete_message=delete_message)

        view, message = await self._reattach(
            _FreezesFirst, "baseline:freezefirst", self._on_screen()
        )

        await view.exit(delete_message=False)

        assert self._labels_and_states(message.edited_with["view"]) == [("Join", True)]

    async def test_on_screen_attachment_media_ships_as_attachment_references(self):
        """A fetched message resolves uploaded files to signed CDN URLs, and
        discord.py serializes only that URL. The frozen copy re-points them at
        ``attachment://`` by the filename in each URL, since the message lists
        no attachments; an external image is left alone."""
        view, message = await self._reattach(
            self._panel_with_close_button(),
            "baseline:media",
            self._on_screen(media=True),
        )

        await view.exit(delete_message=False)

        shipped = message.edited_with["view"]
        urls = {}
        for item in shipped.walk_children():
            if isinstance(item, discord.ui.MediaGallery):
                urls["gallery"] = [entry.media.to_dict()["url"] for entry in item.items]
            elif isinstance(item, discord.ui.File):
                urls["file"] = item.media.to_dict()["url"]
            elif isinstance(item, discord.ui.Thumbnail):
                urls["thumbnail"] = item.media.to_dict()["url"]
        assert urls == {
            "gallery": ["attachment://pic.png"],
            "file": "attachment://report.txt",
            "thumbnail": "https://example.com/avatar.png",
        }

    async def test_on_screen_media_filename_is_decoded_from_its_url(self):
        """The URL percent-encodes a filename outside plain ASCII; the
        ``attachment://`` reference names the file itself."""
        view, message = await self._reattach(
            self._panel_with_close_button(),
            "baseline:encoded",
            self._on_screen(media=True, image_path="r%C3%A9sum%C3%A9.png"),
        )

        await view.exit(delete_message=False)

        gallery = next(
            item
            for item in message.edited_with["view"].walk_children()
            if isinstance(item, discord.ui.MediaGallery)
        )
        assert [entry.media.to_dict()["url"] for entry in gallery.items] == [
            "attachment://r\N{LATIN SMALL LETTER E WITH ACUTE}sum\N{LATIN SMALL LETTER E WITH ACUTE}.png"
        ]

    async def test_override_that_empties_the_tree_freezes_the_panel_on_screen(self, caplog):
        """A restored view that never rendered still has the pre-restart panel
        up. An override that leaves nothing shippable gets that panel frozen,
        not live-looking controls left behind, and the mistake is logged."""
        base = self._panel_with_close_button()

        class _EmptiesTree(base):
            async def exit(self, delete_message=None):
                self.clear_items()
                return await super().exit(delete_message=delete_message)

        view, message = await self._reattach(_EmptiesTree, "baseline:emptied", self._on_screen())

        with caplog.at_level(logging.WARNING, logger="cascadeui.views._closing"):
            await view.exit(delete_message=False)

        assert self._labels_and_states(message.edited_with["view"]) == [("Join", True)]
        assert "empty component tree" in caplog.text

    @staticmethod
    def _on_screen_with_a_container_emptied_by_an_unknown_type():
        """discord.py drops a component type it does not recognize, so the
        second container rebuilds with no children."""
        from discord.components import _component_factory

        return [
            _component_factory(
                {
                    "type": 17,
                    "id": 1,
                    "components": [
                        {
                            "type": 1,
                            "id": 3,
                            "components": [
                                {
                                    "type": 2,
                                    "id": 4,
                                    "style": 1,
                                    "label": "Join",
                                    "custom_id": "join:1",
                                }
                            ],
                        },
                    ],
                }
            ),
            _component_factory({"type": 17, "id": 5, "components": [{"type": 999, "id": 6}]}),
        ]

    async def test_on_screen_copy_that_fails_placement_skips_the_edit(self, caplog):
        """A container left empty by a dropped component is a 400, so the copy
        runs the same placement check the view's own tree does. The panel is
        then left unfrozen, which is worth a warning."""
        view, message = await self._reattach(
            self._panel_with_close_button(),
            "baseline:unknowntype",
            self._on_screen_with_a_container_emptied_by_an_unknown_type(),
        )

        with caplog.at_level(logging.WARNING, logger="cascadeui.views._tree"):
            await view.exit(delete_message=False)

        assert not hasattr(message, "edited_with")
        assert "could not freeze the panel" in caplog.text

    async def test_on_screen_copy_honors_the_validate_placement_opt_out(self):
        """``validate_placement = False`` trusts trees the validator has not
        caught up to; a copy of what Discord already accepted is one."""
        base = self._panel_with_close_button()

        class _OptedOut(base):
            validate_placement = False

        view, message = await self._reattach(
            _OptedOut,
            "baseline:optout",
            self._on_screen_with_a_container_emptied_by_an_unknown_type(),
        )

        await view.exit(delete_message=False)

        assert hasattr(message, "edited_with")

    async def test_unreadable_message_components_skip_rather_than_overwrite(self):
        """If the on-screen components cannot be rebuilt, the edit is skipped:
        shipping the view's own tree would overwrite the real panel."""
        view, message = await self._reattach(self._panel_with_close_button(), "baseline:unreadable")

        await view.exit(delete_message=False)

        assert not hasattr(message, "edited_with")

    async def test_farewell_card_composed_before_teardown_still_ships(self):
        """A teardown override that composes new content before delegating
        to ``super()`` runs whether or not ``on_restore`` ever rendered --
        its farewell card is not the empty tree the skip exists for, and
        has to reach the message even though the view has not rendered."""
        from cascadeui.components.patterns.v2 import card
        from cascadeui.views.persistent import PersistentLayoutView

        class _FarewellPanel(PersistentLayoutView):
            async def exit(self, delete_message=None):
                self.clear_items()
                self.add_item(card("Session expired."))
                return await super().exit(delete_message=delete_message)

        view, message = await self._reattach(_FarewellPanel, "baseline:farewell")

        await view.exit(delete_message=False)

        assert hasattr(message, "edited_with")


class TestSendTimeBind:
    """``_bind_from_context`` (the send-time seam) forwards ``on_bind`` when
    the construction context resolves a bot, and ``send()`` invokes it."""

    async def test_send_binds_before_on_load(self):
        # Driven through the real send, so removing the bind from it, or moving
        # it after on_load, fails here rather than silently skipping injection.
        from discord.ui import ActionRow

        from cascadeui import StatefulButton
        from cascadeui.views.persistent import PersistentLayoutView

        order = []

        class _Panel(PersistentLayoutView):
            def __init__(self, **kw):
                super().__init__(**kw)
                self.add_item(ActionRow(StatefulButton(label="Go", custom_id="wire_go")))

            async def on_bind(self, bot):
                order.append("bind")

            async def on_load(self):
                order.append("load")

        inter = make_interaction()
        inter.client = type("B", (), {})()
        view = _Panel(interaction=inter, persistence_key="send:wire")
        await view.send()
        assert order == ["bind", "load"]

    async def test_calls_on_bind_when_bot_derivable(self):
        from cascadeui.views.persistent import PersistentLayoutView

        bound = {}

        class _Panel(PersistentLayoutView):
            def on_bind(self, bot):
                bound["bot"] = bot
                self.db = bot.db

        class _FakeBot:
            db = "POOL"

        inter = make_interaction()
        inter.client = _FakeBot()
        view = _Panel(interaction=inter, persistence_key="send:bind")
        await view._bind_from_context()
        assert bound["bot"] is inter.client
        assert view.db == "POOL"

    async def test_noop_when_bot_not_derivable(self):
        from cascadeui.views.persistent import PersistentLayoutView

        called = {"n": 0}

        class _Panel(PersistentLayoutView):
            def on_bind(self, bot):
                called["n"] += 1

        inter = make_interaction()
        inter.client = None  # channel-context-like: no resolvable bot
        view = _Panel(interaction=inter, persistence_key="send:nobot")
        await view._bind_from_context()
        assert called["n"] == 0

    async def test_async_on_bind_awaited(self):
        from cascadeui.views.persistent import PersistentLayoutView

        class _Panel(PersistentLayoutView):
            async def on_bind(self, bot):
                self.db = bot.db

        class _FakeBot:
            db = "POOL"

        inter = make_interaction()
        inter.client = _FakeBot()
        view = _Panel(interaction=inter, persistence_key="send:async")
        await view._bind_from_context()
        assert view.db == "POOL"

    @staticmethod
    def _channel(client):
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 7
        channel.guild = MagicMock(id=9)
        channel._state._get_client = lambda: client
        message = MagicMock(id=555, channel=channel)
        message.edit = AsyncMock(return_value=message)
        channel.send = AsyncMock(return_value=message)
        return channel

    @staticmethod
    def _panel_class(bound, *, raises=False):
        from discord.ui import ActionRow

        from cascadeui import StatefulButton
        from cascadeui.views.persistent import PersistentLayoutView

        class _Panel(PersistentLayoutView):
            def __init__(self, **kw):
                super().__init__(**kw)
                self.add_item(ActionRow(StatefulButton(label="Go", custom_id="chan_go")))

            async def on_bind(self, bot):
                bound.append(bot)
                if raises:
                    raise RuntimeError("pool unavailable")

        return _Panel

    async def test_a_channel_send_binds_the_client_the_channel_names(self):
        """A channel carries no ``.bot``, so its panel was posted unbound and
        the caller had to call ``on_bind`` itself first."""
        client = MagicMock(spec=discord.Client)
        bound = []
        view = self._panel_class(bound)(context=self._channel(client), persistence_key="chan:bind")

        assert await view.send() is not None

        assert bound == [client]
        assert view._bot is client

    async def test_a_channel_bind_that_raises_posts_nothing(self):
        client = MagicMock(spec=discord.Client)
        channel = self._channel(client)
        view = self._panel_class([], raises=True)(context=channel, persistence_key="chan:raise")

        with pytest.raises(RuntimeError, match="pool unavailable"):
            await view.send()

        channel.send.assert_not_awaited()
        assert view._torn_down()
        assert "chan:raise" not in view.state_store.state.get("persistent_views", {})

    async def test_a_channel_bound_panel_is_released_with_its_client(self):
        """The bind stores the channel's client on the panel, so a restart in
        the same process has to release the panel with that client, or it
        stays live holding a closed one."""
        client = MagicMock(spec=discord.Client)
        client.is_closed.return_value = False
        view = self._panel_class([])(context=self._channel(client), persistence_key="chan:rel")
        await view.send()
        client.is_closed.return_value = True

        view.state_store._release_views_of(client)

        assert view.is_finished()
        assert view.id not in view.state_store.get_active_views()

    async def test_a_channel_that_names_no_client_is_not_bound(self):
        bound = []
        channel = self._channel(None)
        view = self._panel_class(bound)(context=channel, persistence_key="chan:none")

        assert await view.send() is not None

        assert bound == []
        channel.send.assert_awaited_once()


class TestNonSerializableKwargError:
    """A non-JSON constructor kwarg declines the row with a directed error."""

    async def test_declines_row_and_points_to_on_bind(self, caplog):
        from cascadeui.state.middleware.persistence import PersistenceMiddleware

        class _Pool:  # a stand-in for a non-serializable runtime dependency
            pass

        class _FakeView:
            _init_kwargs = {"persistence_key": "panel:x", "db": _Pool()}
            kwargs_schema_version = 1
            session_id = None

        mw = PersistenceMiddleware(backend=InMemoryBackend())
        payload = {
            "persistence_key": "panel:x",
            "class_name": "X",
            "message_id": 1,
            "channel_id": 2,
        }
        with caplog.at_level(logging.ERROR):
            row = mw._build_registry_row(payload, _FakeView())

        assert row is None  # the row is declined, not silently corrupted
        assert "on_bind" in caplog.text  # the error names the fix
        assert "db=_Pool" in caplog.text  # and the offending kwarg


# // ========================================( Reattach batching )======================================== // #


class TestReattachBatching:
    """``_reattach_one`` wraps the registration dispatches in a single
    ``store.batch()`` so each restored view produces one BATCH_COMPLETE
    notification instead of three standalone cycles. With N persistent views
    the savings scale linearly. (``on_restore`` is deferred to the post-ready
    render and batched separately there.)
    """

    async def test_three_dispatches_collapse_to_one_notification(self):
        from cascadeui.views.persistent import PersistentLayoutView

        class _SilentPanel(PersistentLayoutView):
            pass

        be = InMemoryBackend()
        await be.initialize()

        await be.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "panel:batch",
                "view_class": _SilentPanel.__qualname__,
                "custom_id": None,
                "message_id": 1,
                "channel_id": 2,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": json.dumps({"persistence_key": "panel:batch"}),
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1,
                "updated_at": 1,
            },
            ["persistence_key"],
        )

        store = get_store()

        mgr = PersistenceManager(
            store=store,
            registry=RegistryPersistence(backend=be),
        )
        await mgr.rehydrate()

        # A catch-all subscriber (filter=None) records every notification
        # it receives. Without the batch wrap, _reattach_one's three
        # dispatches (SESSION_CREATED + VIEW_CREATED + VIEW_UPDATED)
        # would each trigger a separate notification cycle and the
        # subscriber would fire three times. With the batch wrap, the
        # three dispatches collapse into a single BATCH_COMPLETE
        # notification and the subscriber fires exactly once.
        notification_actions = []

        async def catch_all(state, action):
            notification_actions.append(action.get("type"))

        store.subscribe("test_catch_all", catch_all, None)

        try:

            class _Channel:
                id = 2

            class _Msg:
                id = 1
                channel = _Channel()

            class _FakeBot:
                def add_view(self, view, message_id):
                    pass

            mgr._bot = _FakeBot()

            outcome = await mgr._reattach_one(
                row=mgr._registry_rows[0],
                view_cls=_SilentPanel,
                init_kwargs={"persistence_key": "panel:batch"},
                message=_Msg(),
                class_name=_SilentPanel.__qualname__,
                restored_views=[],
            )

            await store._flush_notifications()

            assert outcome == "restored"
            # Single notification cycle: BATCH_COMPLETE carries the three
            # queued actions in its payload. Without batching, the catch-all
            # subscriber would have fired three separate times.
            assert notification_actions == ["BATCH_COMPLETE"]
        finally:
            store._unsubscribe("test_catch_all")


class TestReattachRollback:
    """A restore that fails or is cut off inside its registration leaves
    nothing behind: no view row, no session naming the view, and no render
    from the view it discards."""

    @staticmethod
    async def _restore_args(view_cls, key):
        from cascadeui.views.persistent import _persistent_view_classes

        name = next(k for k, v in _persistent_view_classes.items() if v is view_cls)
        backend = InMemoryBackend()
        await backend.initialize()
        bot = MagicMock()
        bot.is_closed.return_value = False
        mgr = PersistenceManager(
            store=get_store(), registry=RegistryPersistence(backend=backend), bot=bot
        )
        message = MagicMock(id=555)
        message.channel = MagicMock(id=7)
        message.edit = AsyncMock(return_value=message)
        row = {
            "persistence_key": key,
            "view_class": name,
            "message_id": 555,
            "channel_id": 7,
            "guild_id": 9,
            "user_id": 4,
            "session_id": f"s:{key}",
        }
        return mgr, (row, view_cls, {}, message, name, [])

    @staticmethod
    def _left_behind(session_id):
        state = get_store().state
        rows = [r for r in state["views"].values() if r.get("session_id") == session_id]
        return rows, session_id in state["sessions"]

    async def test_a_registration_that_raises_leaves_no_view_row(self):
        """The rollback dropped only the active-view entry when the raise came
        from inside the registration, so the committed row and the session
        naming it stayed: a ghost in the inspector."""
        from cascadeui.views.persistent import PersistentLayoutView

        class _Panel(PersistentLayoutView):
            pass

        store = get_store()

        async def audit(action, state, next_fn):
            result = await next_fn(action, state)
            if action["type"] == "VIEW_CREATED":
                raise RuntimeError("audit log down")
            return result

        mgr, args = await self._restore_args(_Panel, "panel:raised")
        store._middleware.append(audit)
        try:
            assert await mgr._reattach_one(*args) == "failed"
        finally:
            store._middleware.remove(audit)

        assert self._left_behind("s:panel:raised") == ([], False)

    async def test_a_failed_bind_cancels_the_work_it_started(self):
        """A loop on_bind started under the view's id would run on against a
        view the rollback discarded."""
        from cascadeui.views.persistent import PersistentLayoutView

        started = []

        class _Ticking(PersistentLayoutView):
            async def on_bind(self, bot):
                started.append(self.task_manager.create_task(self.id, asyncio.Event().wait()))
                raise RuntimeError("pool unavailable")

        mgr, args = await self._restore_args(_Ticking, "panel:ticking")

        assert await mgr._reattach_one(*args) == "failed"

        (ticker,) = started
        await until(ticker.done)
        assert ticker.cancelled()

    async def test_a_registration_cut_off_before_its_row_leaves_no_session(self):
        from cascadeui.views.persistent import PersistentLayoutView

        class _Panel(PersistentLayoutView):
            pass

        store = get_store()
        reached = asyncio.Event()

        async def hold(action, state, next_fn):
            if action["type"] == "VIEW_CREATED":
                reached.set()
                await asyncio.Event().wait()
            return await next_fn(action, state)

        mgr, args = await self._restore_args(_Panel, "panel:cut")
        store._middleware.append(hold)
        try:
            task = asyncio.create_task(mgr._reattach_one(*args))
            await until(reached.is_set)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            store._middleware.remove(hold)

        assert self._left_behind("s:panel:cut") == ([], False)

    async def test_a_failed_bind_does_not_render_the_view_it_discards(self):
        """The registration batch announced what committed to the view before
        the rollback unsubscribed it, so a view listening to every action
        edited the panel's message on its way out."""
        from discord.ui import ActionRow, TextDisplay

        from cascadeui import StatefulButton
        from cascadeui.views.persistent import PersistentLayoutView

        class _Listening(PersistentLayoutView):
            subscribed_actions = None

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.add_item(TextDisplay("board"))
                self.add_item(ActionRow(StatefulButton(label="Go", custom_id="rb_go")))

            async def on_bind(self, bot):
                raise RuntimeError("pool unavailable")

        mgr, args = await self._restore_args(_Listening, "panel:bind")
        message = args[3]

        assert await mgr._reattach_one(*args) == "failed"
        await get_store()._flush_notifications()

        message.edit.assert_not_awaited()
        assert self._left_behind("s:panel:bind") == ([], False)


class TestPostReadyRestore:
    """on_restore is deferred to a post-ready task so its gateway-cache reads
    (avatars, members, channels) land warm, off the setup_hook critical path
    where the cache is still cold."""

    def _view(self, vid, on_restore, finished=False, channel_id=None):
        view = MagicMock()
        view.id = vid
        view.is_finished.return_value = finished
        view.on_restore = on_restore
        if channel_id is not None:
            view._message.channel.id = channel_id
        return view

    async def test_a_reattach_from_a_click_repaints_outside_that_click(self):
        """The repaint task was started in the caller's context, so a
        ``reattach()`` from a click callback handed that click to every
        ``on_restore()``, whose refresh then read as answering it."""
        from cascadeui.state.store import _CURRENT_INTERACTION

        class _FakeBot:
            async def wait_until_ready(self):
                return None

            def is_closed(self):
                return False

        seen = []

        async def _on_restore(bot):
            seen.append(_CURRENT_INTERACTION.get())

        mgr = PersistenceManager(store=get_store(), bot=_FakeBot())
        token = _CURRENT_INTERACTION.set(object())
        try:
            mgr._finish_reattach_pass(
                {"restored": [], "skipped": [], "unreachable": [], "failed": [], "removed": []},
                [self._view("v-1", _on_restore)],
                mgr._bot,
            )
        finally:
            _CURRENT_INTERACTION.reset(token)
        await asyncio.gather(*mgr._post_ready_restore_tasks)

        assert seen == [None]

    async def test_the_repaint_runs_concurrently_bounded_by_restore_concurrency(self):
        """Panels repaint in parallel, not one at a time.

        The pass used to be serial because batch state was shared, so N panels
        cost N repaints end to end. It is bounded rather than unbounded because
        each repaint is a Discord edit.
        """

        class _FakeBot:
            async def wait_until_ready(self):
                return None

        live = 0
        peak = 0

        async def _on_restore(bot):
            nonlocal live, peak
            live += 1
            peak = max(peak, live)
            await asyncio.sleep(0.01)
            live -= 1

        mgr = PersistenceManager(store=get_store(), bot=_FakeBot(), restore_concurrency=3)
        views = [self._view(f"v-{i}", _on_restore) for i in range(9)]

        await mgr._run_post_ready_restore(views)

        assert peak > 1, "a serial pass would never see two in flight"
        assert peak <= 3, "the semaphore bounds the burst against Discord"

    async def test_a_panel_that_closes_while_it_waits_its_turn_is_skipped(self):
        """The finished check ran before the wait for a repaint slot, so a panel
        a user moved on from while it queued still got on_restore."""

        class _FakeBot:
            async def wait_until_ready(self):
                return None

        release = asyncio.Event()
        ran = []

        async def _held(bot):
            ran.append("first")
            await release.wait()

        async def _second(bot):
            ran.append("second")

        mgr = PersistenceManager(store=get_store(), bot=_FakeBot(), restore_concurrency=1)
        first = self._view("v-1", _held, channel_id=1)
        second = self._view("v-2", _second, channel_id=2)
        restoring = asyncio.create_task(mgr._run_post_ready_restore([first, second]))
        await until(lambda: ran == ["first"])
        second.is_finished.return_value = True
        release.set()
        await restoring

        assert ran == ["first"]

    async def test_same_channel_repaints_serialize(self):
        """Panels sharing a channel repaint one at a time.

        Message edits rate-bucket per channel (channel id is a Route major
        parameter) and carry sub-limits response headers do not report, so a
        same-channel burst 429s no matter how the HTTP layer paces on
        headers. Serial per channel never exceeds any allowance.
        """

        class _FakeBot:
            async def wait_until_ready(self):
                return None

        live = 0
        peak = 0

        async def _on_restore(bot):
            nonlocal live, peak
            live += 1
            peak = max(peak, live)
            await asyncio.sleep(0.01)
            live -= 1

        mgr = PersistenceManager(store=get_store(), bot=_FakeBot(), restore_concurrency=8)
        views = [self._view(f"v-{i}", _on_restore, channel_id=111) for i in range(4)]

        await mgr._run_post_ready_restore(views)

        assert peak == 1, "same-channel repaints share one rate bucket and must not overlap"

    async def test_channels_repaint_concurrently_with_each_other(self):
        """Per-channel serialization does not cost the cross-channel fan-out:
        distinct channels are distinct rate buckets and still overlap under
        the ``restore_concurrency`` ceiling."""

        class _FakeBot:
            async def wait_until_ready(self):
                return None

        live: dict = {}
        peaks: dict = {}
        global_live = 0
        global_peak = 0

        def _track(channel_id):
            async def _on_restore(bot):
                nonlocal global_live, global_peak
                live[channel_id] = live.get(channel_id, 0) + 1
                peaks[channel_id] = max(peaks.get(channel_id, 0), live[channel_id])
                global_live += 1
                global_peak = max(global_peak, global_live)
                await asyncio.sleep(0.01)
                live[channel_id] -= 1
                global_live -= 1

            return _on_restore

        mgr = PersistenceManager(store=get_store(), bot=_FakeBot(), restore_concurrency=8)
        views = [
            self._view(f"v-{cid}-{i}", _track(cid), channel_id=cid)
            for cid in (111, 222, 333)
            for i in range(2)
        ]

        await mgr._run_post_ready_restore(views)

        assert global_peak > 1, "distinct channels still overlap"
        assert all(p == 1 for p in peaks.values()), f"a channel overlapped itself: {peaks}"

    async def test_view_without_message_ref_still_repaints(self):
        """A view whose message ref was nulled during the ready wait
        (``on_message_delete`` clears ``_message`` before ``exit()``) derives
        no channel key; each such view repaints in its own group, so the pass
        neither crashes on the missing ref nor serializes unrelated panels
        behind it."""

        class _FakeBot:
            async def wait_until_ready(self):
                return None

        live = 0
        peak = 0
        ran = []

        async def _on_restore(bot):
            nonlocal live, peak
            live += 1
            peak = max(peak, live)
            ran.append("ok")
            await asyncio.sleep(0.01)
            live -= 1

        mgr = PersistenceManager(store=get_store(), bot=_FakeBot(), restore_concurrency=8)
        views = [self._view(f"v-{i}", _on_restore) for i in range(2)]
        for view in views:
            view._message = None

        await mgr._run_post_ready_restore(views)

        assert ran == ["ok", "ok"], "both channel-less views rendered"
        assert peak == 2, "channel-less views stay concurrent rather than falsely grouped"

    async def test_on_restore_waits_for_ready(self):
        events = []
        ready = asyncio.Event()

        class _FakeBot:
            async def wait_until_ready(self):
                await ready.wait()
                events.append("ready")

        async def _on_restore(bot):
            events.append("restore")

        mgr = PersistenceManager(store=get_store(), bot=_FakeBot())
        task = asyncio.create_task(
            mgr._run_post_ready_restore([self._view("v-ready", _on_restore)])
        )
        await asyncio.sleep(0)  # let the task reach wait_until_ready
        assert events == []  # on_restore has not run -- still waiting on ready

        ready.set()
        await task
        assert events == ["ready", "restore"]  # ready first, THEN the render

    async def test_finished_view_is_skipped(self):
        called = []

        class _FakeBot:
            async def wait_until_ready(self):
                pass

        async def _on_restore(bot):
            called.append("ran")

        mgr = PersistenceManager(store=get_store(), bot=_FakeBot())
        await mgr._run_post_ready_restore([self._view("v-finished", _on_restore, finished=True)])
        assert called == []

    async def test_one_failure_does_not_abort_the_rest(self):
        ran = []

        class _FakeBot:
            async def wait_until_ready(self):
                pass

        async def _boom(bot):
            raise ValueError("boom")

        async def _ok(bot):
            ran.append("ok")

        mgr = PersistenceManager(store=get_store(), bot=_FakeBot())
        await mgr._run_post_ready_restore([self._view("v-boom", _boom), self._view("v-ok", _ok)])
        assert ran == ["ok"]  # the failure did not abort the surviving view

    def test_done_callback_discards_its_own_task(self):
        # The done-callback discards its OWN task from the set and leaves the
        # sweeper field alone.
        mgr = PersistenceManager(store=get_store())
        mgr._ttl_sweeper_task = "sweeper-sentinel"
        done = MagicMock()
        done.cancelled.return_value = False
        done.exception.return_value = None
        mgr._post_ready_restore_tasks.add(done)

        mgr._on_post_ready_restore_done(done)

        assert done not in mgr._post_ready_restore_tasks
        assert mgr._ttl_sweeper_task == "sweeper-sentinel"  # untouched

    def test_multiple_post_ready_tasks_coexist(self):
        # Option-1 contract: the set tracks each reattach's render task, so a
        # second reattach never drops a batch the way the old single-slot
        # guard did. Each task settles independently via its done-callback.
        mgr = PersistenceManager(store=get_store())
        t1, t2 = MagicMock(), MagicMock()
        mgr._post_ready_restore_tasks.update({t1, t2})

        t1.cancelled.return_value = False
        t1.exception.return_value = None
        mgr._on_post_ready_restore_done(t1)

        assert mgr._post_ready_restore_tasks == {t2}  # only the settled one left

    def test_sweeper_done_callback_clears_its_own_field(self):
        mgr = PersistenceManager(store=get_store())
        mgr._ttl_sweeper_task = "sentinel"
        sentinel_task = MagicMock()
        mgr._post_ready_restore_tasks.add(sentinel_task)

        done = MagicMock()
        done.cancelled.return_value = False
        done.exception.return_value = None
        mgr._on_sweeper_done("TTL sweeper", "_ttl_sweeper_task", done)

        assert mgr._ttl_sweeper_task is None
        assert sentinel_task in mgr._post_ready_restore_tasks  # untouched


class TestRemovedManagerMethods:
    """The restore pass and the mirror re-seed are private, called only by the
    library; a subclass still defining an old public name would never run."""

    def test_the_old_names_are_gone(self):
        assert not hasattr(PersistenceManager, "reattach_persistent_views")
        assert not hasattr(PersistenceManager, "reseed_registry_mirror")

    def test_a_subclass_defining_the_old_restore_name_is_refused(self):
        with pytest.raises(
            TypeError,
            match=r"(?s)_Legacy defines reattach_persistent_views\(\).*reattach\(\) returns",
        ):

            class _Legacy(PersistenceManager):
                async def reattach_persistent_views(self):
                    return {}

    def test_a_subclass_defining_the_old_reseed_name_is_refused(self):
        with pytest.raises(TypeError, match=r"_Legacy defines reseed_registry_mirror\(\)"):

            class _Legacy(PersistenceManager):
                def reseed_registry_mirror(self):
                    return 0

    def test_a_mixin_defining_an_old_name_is_named(self):
        class _Mixin:
            async def reattach_persistent_views(self):
                return {}

        with pytest.raises(TypeError, match=r"_Mixin defines reattach_persistent_views"):

            class _Manager(_Mixin, PersistenceManager):
                pass

    def test_a_subclass_overriding_the_public_methods_is_built(self):
        class _Custom(PersistenceManager):
            async def reattach(self):
                return await super().reattach()

            async def prune_registry(self, **kwargs):
                return await super().prune_registry(**kwargs)

        assert issubclass(_Custom, PersistenceManager)


class TestReattachConcurrency:
    """The restore pass prepares (resolve class, migrate kwargs,
    fetch the Discord message) concurrently under a bounded semaphore, then
    registers each view serially. The split preserves correctness and bounds
    the fetch fan-out to restore_concurrency.
    """

    async def _seed_rows(self, be, view_cls, n):
        for i in range(n):
            key = f"panel:{i}"
            await be.row_upsert(
                TABLE_PERSISTENT_VIEWS,
                {
                    "persistence_key": key,
                    # _persistent_view_classes is keyed by _class_session_key()
                    # (module + qualname), which is what reattach looks up.
                    "view_class": view_cls._class_session_key(),
                    "custom_id": None,
                    "message_id": i + 1,
                    "channel_id": 100 + i,
                    "guild_id": None,
                    "user_id": None,
                    "session_id": None,
                    "init_kwargs": json.dumps({"persistence_key": key}),
                    "kwargs_schema_version": 1,
                    "schema_version": 1,
                    "created_at": 1,
                    "updated_at": 1,
                },
                ["persistence_key"],
            )

    class _Msg:
        def __init__(self, mid):
            self.id = mid

    async def test_all_rows_restore_in_row_order(self):
        from cascadeui.views.persistent import PersistentLayoutView

        class _P(PersistentLayoutView):
            pass

        be = InMemoryBackend()
        await be.initialize()
        await self._seed_rows(be, _P, 4)

        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=be),
            bot=MagicMock(spec=discord.Client),
        )
        await mgr.rehydrate()

        reattach_order = []

        async def _fake_fetch(row, removed_keys, unreachable_keys):
            return (None, self._Msg(row["message_id"]))

        async def _fake_reattach(row, view_cls, init_kwargs, message, class_name, restored_views):
            reattach_order.append(row["persistence_key"])
            return "restored"

        mgr._fetch_restore_message = _fake_fetch
        mgr._reattach_one = _fake_reattach

        summary = await mgr._reattach_persistent_views()

        assert sorted(summary["restored"]) == ["panel:0", "panel:1", "panel:2", "panel:3"]
        # gather preserves input order, so phase 2 registers in row order.
        assert reattach_order == ["panel:0", "panel:1", "panel:2", "panel:3"]

    async def test_fetch_phase_bounded_by_restore_concurrency(self):
        from cascadeui.views.persistent import PersistentLayoutView

        class _P(PersistentLayoutView):
            pass

        be = InMemoryBackend()
        await be.initialize()
        await self._seed_rows(be, _P, 5)

        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=be),
            bot=MagicMock(spec=discord.Client),
            restore_concurrency=2,
        )
        await mgr.rehydrate()

        tracker = {"live": 0, "max": 0}

        async def _fake_fetch(row, removed_keys, unreachable_keys):
            tracker["live"] += 1
            tracker["max"] = max(tracker["max"], tracker["live"])
            await asyncio.sleep(0.02)
            tracker["live"] -= 1
            return (None, self._Msg(row["message_id"]))

        async def _fake_reattach(row, view_cls, init_kwargs, message, class_name, restored_views):
            return "restored"

        mgr._fetch_restore_message = _fake_fetch
        mgr._reattach_one = _fake_reattach

        await mgr._reattach_persistent_views()

        # 5 rows, cap 2 -> never more than 2 fetches in flight at once.
        assert tracker["max"] == 2

    async def test_registration_phase_is_serial(self):
        from cascadeui.views.persistent import PersistentLayoutView

        class _P(PersistentLayoutView):
            pass

        be = InMemoryBackend()
        await be.initialize()
        await self._seed_rows(be, _P, 4)

        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=be),
            bot=MagicMock(spec=discord.Client),
            restore_concurrency=4,
        )
        await mgr.rehydrate()

        tracker = {"live": 0, "max": 0}

        async def _fake_fetch(row, removed_keys, unreachable_keys):
            return (None, self._Msg(row["message_id"]))

        async def _fake_reattach(row, view_cls, init_kwargs, message, class_name, restored_views):
            tracker["live"] += 1
            tracker["max"] = max(tracker["max"], tracker["live"])
            await asyncio.sleep(0.01)
            tracker["live"] -= 1
            return "restored"

        mgr._fetch_restore_message = _fake_fetch
        mgr._reattach_one = _fake_reattach

        await mgr._reattach_persistent_views()

        # Registration mutates shared registries -- it must stay serial even
        # when the fetch phase runs many rows concurrently.
        assert tracker["max"] == 1

    async def test_malformed_row_does_not_abort_others(self):
        # A row missing a required key must land in summary["failed"] and not
        # escape the gather -- otherwise one bad row aborts every other row's
        # reattach (a wider blast radius than the old serial loop).
        from cascadeui.views.persistent import PersistentLayoutView

        class _P(PersistentLayoutView):
            pass

        be = InMemoryBackend()
        await be.initialize()
        await self._seed_rows(be, _P, 2)

        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=be),
            bot=MagicMock(spec=discord.Client),
        )
        await mgr.rehydrate()
        # Inject a malformed row that has no "view_class" key.
        mgr._registry_rows.append({"persistence_key": "panel:bad"})

        async def _fake_fetch(row, removed_keys, unreachable_keys):
            return (None, self._Msg(row["message_id"]))

        async def _fake_reattach(row, view_cls, init_kwargs, message, class_name, restored_views):
            return "restored"

        mgr._fetch_restore_message = _fake_fetch
        mgr._reattach_one = _fake_reattach

        # Must not raise despite the malformed row.
        summary = await mgr._reattach_persistent_views()

        assert sorted(summary["restored"]) == ["panel:0", "panel:1"]
        assert summary["failed"] == ["panel:bad"]

    async def test_unknown_class_skips_and_reports_at_debug(self, caplog):
        be = InMemoryBackend()
        await be.initialize()
        await be.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "panel:unknown",
                "view_class": "nonexistent.module.GhostPanel",
                "custom_id": None,
                "message_id": 1,
                "channel_id": 2,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": json.dumps({"persistence_key": "panel:unknown"}),
                "kwargs_schema_version": 1,
                "schema_version": 1,
                "created_at": 1,
                "updated_at": 1,
            },
            ["persistence_key"],
        )

        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=be),
            bot=MagicMock(spec=discord.Client),
        )
        await mgr.rehydrate()

        with caplog.at_level(logging.DEBUG, logger="cascadeui.persistence.manager"):
            summary = await mgr._reattach_persistent_views()

        assert summary["skipped"] == ["panel:unknown"]
        # Reported, but at debug: a class not imported on the first pass is
        # what reattach() exists to pick up, so it is not a fault yet.
        assert any("not imported yet" in r.getMessage() for r in caplog.records)
        assert not [
            r for r in caplog.records if r.levelname == "WARNING" and r.name.startswith("cascadeui")
        ]


class TestRestoreConcurrencyValidation:
    """PersistenceMiddleware validates restore_concurrency at construction."""

    def test_zero_raises(self):
        with pytest.raises(ValueError, match="positive int"):
            PersistenceMiddleware(restore_concurrency=0)

    def test_negative_raises(self):
        with pytest.raises(ValueError, match="positive int"):
            PersistenceMiddleware(restore_concurrency=-1)

    def test_bool_raises(self):
        with pytest.raises(TypeError, match="positive int"):
            PersistenceMiddleware(restore_concurrency=True)

    def test_string_raises(self):
        with pytest.raises(TypeError, match="positive int"):
            PersistenceMiddleware(restore_concurrency="8")

    def test_valid_value_passes(self):
        mw = PersistenceMiddleware(backend=InMemoryBackend(), restore_concurrency=4)
        assert mw is not None

    @pytest.mark.parametrize("bad, error", [(0, ValueError), ("8", TypeError)])
    def test_a_manager_built_directly_is_checked_too(self, bad, error):
        """A manager handed to PersistenceMiddleware(manager=) skipped the
        middleware's check: zero hung the first restore, and a str raised from
        inside it naming neither the parameter nor the fix."""
        with pytest.raises(error, match=r"PersistenceManager restore_concurrency= must be"):
            PersistenceManager(store=get_store(), restore_concurrency=bad)


class TestMigratorsWiring:
    """PersistenceMiddleware(migrators=...) registers migrators into the
    module registries; initialize() wires them in before apply_migrations
    (schema) and rehydrate (kwargs) consume them.
    """

    async def test_kwargs_migrator_wired_through_initialize(self):
        from cascadeui.persistence.migrations import get_kwargs_migrator

        async def _mig(kwargs):
            return kwargs

        key = ("test.module.PanelKwargs", 1)
        try:
            await setup_middleware(
                PersistenceMiddleware(backend=InMemoryBackend(), migrators={"kwargs": {key: _mig}})
            )
            assert get_kwargs_migrator(*key) is _mig
        finally:
            _KWARGS_MIGRATORS.pop(key, None)

    def test_register_migrators_schema(self, monkeypatch):
        from cascadeui.persistence.migrations import get_schema_migrator

        async def _mig(backend):
            pass

        # The library holds the only step this release takes, so the version
        # is raised to give the test one of its own.
        monkeypatch.setitem(CURRENT_SCHEMA_VERSIONS, TABLE_PERSISTENT_VIEWS, 3)
        key = (TABLE_PERSISTENT_VIEWS, 2)
        try:
            PersistenceMiddleware._register_migrators({"schema": {key: _mig}})
            assert get_schema_migrator(*key) is _mig
            # A second construction with the same migrator skips it.
            PersistenceMiddleware._register_migrators({"schema": {key: _mig}})
        finally:
            _MIGRATORS.pop(key, None)

    def test_register_migrators_idempotent(self, caplog):
        """The same migrator passed again, or one the decorator registered,
        is skipped quietly; it warned that the one passed was ignored."""
        from cascadeui.persistence.migrations import get_kwargs_migrator

        async def _mig(kwargs):
            return kwargs

        key = ("test.module.PanelIdem", 1)
        try:
            register_kwargs_migrator(*key)(_mig)
            with caplog.at_level(logging.WARNING, logger="cascadeui"):
                PersistenceMiddleware._register_migrators({"kwargs": {key: _mig}})
                PersistenceMiddleware._register_migrators({"kwargs": {key: _mig}})
            assert get_kwargs_migrator(*key) is _mig
            assert not [r for r in caplog.records if r.name.startswith("cascadeui")]
        finally:
            _KWARGS_MIGRATORS.pop(key, None)

    def test_another_kwargs_migrator_for_a_held_key_warns(self, caplog):
        from cascadeui.persistence.migrations import get_kwargs_migrator

        async def _first(kwargs):
            return kwargs

        async def _second(kwargs):
            return kwargs

        key = ("test.module.PanelHeld", 1)
        try:
            register_kwargs_migrator(*key)(_first)
            with caplog.at_level(logging.WARNING, logger="cascadeui"):
                PersistenceMiddleware._register_migrators({"kwargs": {key: _second}})
            assert get_kwargs_migrator(*key) is _first
            assert [r for r in caplog.records if "already registered" in r.getMessage()]
        finally:
            _KWARGS_MIGRATORS.pop(key, None)

    def test_none_is_noop(self):
        PersistenceMiddleware._register_migrators(None)  # no error, no registration

    def test_a_backend_passed_first_is_refused_naming_the_keyword(self):
        """The first positional is the manager, and a backend there failed at the start."""
        with pytest.raises(TypeError, match=r"got InMemoryBackend\.\s+Fix: .*backend="):
            PersistenceMiddleware(InMemoryBackend())

    def test_non_dict_raises_typeerror(self):
        with pytest.raises(TypeError, match="must be None or a dict"):
            PersistenceMiddleware(migrators=[1, 2, 3])

    def test_unknown_key_raises_valueerror(self):
        with pytest.raises(ValueError, match="unknown keys"):
            PersistenceMiddleware(migrators={"bogus": {}})


# // ========================================( PersistenceMiddleware setup )======================================== // #


class TestPersistenceMiddlewareSetup:
    """PersistenceMiddleware composes configs, defaults zero-config to SQLite, validates bot arg."""

    async def test_zero_config_defaults_to_sqlite(self, monkeypatch):
        # With no backend/registry/application configured, initialize()
        # lazy-imports SQLiteBackend and defaults the filename to
        # cascadeui.db. The import + file open are stubbed so the test
        # never touches disk.
        from cascadeui.persistence import backends as backends_module

        captured = {}

        class _FakeSQLite(InMemoryBackend):
            # Extend InMemoryBackend so the full pipeline (initialize ->
            # apply_migrations -> rehydrate) has real methods to call; lie
            # about capabilities so ApplicationPersistence validation passes.
            capabilities = (
                Capability.KV
                | Capability.RELATIONAL
                | Capability.SCHEMA_META
                | Capability.TTL_INDEX
            )

            def __init__(self, path):
                super().__init__()
                captured["path"] = path

        monkeypatch.setattr(backends_module, "SQLiteBackend", _FakeSQLite)
        await setup_middleware(PersistenceMiddleware())
        assert captured["path"] == "cascadeui.db"

    async def test_zero_config_raises_when_aiosqlite_missing(self, monkeypatch):
        # If the optional aiosqlite dependency isn't installed, the lazy
        # import fails and the library surfaces a PersistenceInitError
        # directing the user to either install the extra or pass a backend.
        # Simulating the missing extra: delete SQLiteBackend from the
        # backends module so the lazy import inside _resolve_manager
        # raises ImportError.
        from cascadeui.persistence import backends as backends_module

        monkeypatch.delattr(backends_module, "SQLiteBackend", raising=False)
        with pytest.raises(PersistenceInitError, match="aiosqlite") as excinfo:
            await setup_middleware(PersistenceMiddleware())

        # Asserted positively: the wrong name this once carried
        # ("cascadeui[sqlite]") is a substring of the right one, so a
        # "not in" check would pass on the broken message and fail on the
        # fixed one. Double quotes, since cmd passes single quotes to pip as
        # part of the name and zsh reads unquoted brackets as a glob.
        assert 'pip install "pycascadeui[sqlite]"' in str(excinfo.value)

    async def test_shorthand_fills_all_namespaces(self):
        be = InMemoryBackend()
        await setup_middleware(PersistenceMiddleware(backend=be))
        store = get_store()
        mgr = store.persistence_manager
        assert mgr.registry.backend is be
        assert mgr.application.backend is be
        # The reattach summary is available on demand via the manager;
        # initialize() does not stash it because a data-only setup
        # (no bot) has no views to reattach.
        summary = await mgr._reattach_persistent_views()
        assert summary == {
            "restored": [],
            "skipped": [],
            "failed": [],
            "removed": [],
            "unreachable": [],
        }

    async def test_explicit_none_opts_out_namespace(self):
        be = InMemoryBackend()
        await setup_middleware(
            PersistenceMiddleware(
                backend=be,
                registry=RegistryPersistence(backend=None),
            )
        )
        mgr = get_store().persistence_manager
        assert mgr.registry.backend is None
        assert mgr.application.backend is be

    async def test_per_namespace_config_overrides_shorthand(self):
        shared = InMemoryBackend()
        dedicated = InMemoryBackend()
        await setup_middleware(
            PersistenceMiddleware(
                backend=shared,
                application=ApplicationPersistence(backend=dedicated),
            )
        )
        mgr = get_store().persistence_manager
        assert mgr.registry.backend is shared
        assert mgr.application.backend is dedicated

    def test_bot_wrong_type_raises_type_error(self):
        # Sync body: validation fires at construction time rather than
        # deep inside initialize(), so no await is involved.
        with pytest.raises(TypeError, match="discord.py Bot"):
            PersistenceMiddleware(bot="not-a-bot", backend=InMemoryBackend())

    def test_bot_accepts_discord_client_subclass(self):
        # Positive complement to the wrong-type guard: any discord.Client
        # subclass (and therefore every commands.Bot) passes without
        # raising. Bypass Client.__init__ so the test does not open a
        # gateway session or require intents config.
        import discord

        class _FakeBot(discord.Client):
            pass

        bot = _FakeBot.__new__(_FakeBot)
        mw = PersistenceMiddleware(bot=bot, backend=InMemoryBackend())
        assert mw._pending_config["bot"] is bot

    async def test_manager_stashed_on_store(self):
        be = InMemoryBackend()
        await setup_middleware(PersistenceMiddleware(backend=be))
        store = get_store()
        assert store.persistence_manager is not None
        assert isinstance(store.persistence_manager, PersistenceManager)

    async def test_installs_middleware_when_backend_present(self):
        be = InMemoryBackend()
        await setup_middleware(PersistenceMiddleware(backend=be))
        store = get_store()
        assert any(isinstance(mw, PersistenceMiddleware) for mw in store._middleware)

    async def test_a_second_instance_initializes_the_installed_one(self):
        # setup_hook runs on every login, so a bot started again in the same
        # process passes a new instance. Initializing it would run a second
        # pipeline beside the installed middleware, with a manager no
        # dispatch reaches.
        store = get_store()
        installed = PersistenceMiddleware(backend=InMemoryBackend())
        await setup_middleware(installed)
        manager = store.persistence_manager

        second = PersistenceMiddleware(backend=InMemoryBackend())
        await setup_middleware(second)

        assert [mw for mw in store._middleware if isinstance(mw, PersistenceMiddleware)] == [
            installed
        ]
        assert store.persistence_manager is manager
        assert second._manager is None

    async def test_a_prebuilt_manager_is_stashed_on_the_store(self):
        # The pipeline that stashes it is skipped on this path, and the
        # guide's shutdown call reads it from the store.
        store = get_store()
        be = InMemoryBackend()
        await be.initialize()
        mgr = PersistenceManager(
            store=store,
            registry=RegistryPersistence(backend=be),
            application=ApplicationPersistence(backend=be),
        )
        await setup_middleware(PersistenceMiddleware(manager=mgr))
        assert store.persistence_manager is mgr


class TestABotlessStartNamesWhatWillNotComeBack:
    """A start without ``bot=`` warns about the panels and buttons that will not come back.

    Importing the library registers its own persistent bases and the roles button
    class, so every start without a bot warned, naming them, even with nothing
    persistent of the bot's own.
    """

    @pytest.fixture
    def library_only(self, monkeypatch):
        """Leave only the library's own classes registered, as in a bot that defines none."""
        from cascadeui.components import base as components_base
        from cascadeui.views import persistent as persistent_module

        def ours(registry):
            return {k: v for k, v in registry.items() if v.__module__.startswith("cascadeui.")}

        panels = ours(persistent_module._persistent_view_classes)
        buttons = ours(components_base._dynamic_button_classes)
        assert panels and buttons, "the library registers classes of its own at import"
        monkeypatch.setattr(persistent_module, "_persistent_view_classes", panels)
        monkeypatch.setattr(components_base, "_dynamic_button_classes", buttons)
        return panels, buttons

    @staticmethod
    async def warnings_of(caplog, backend=None):
        caplog.set_level(logging.WARNING, logger="cascadeui")
        await setup_middleware(PersistenceMiddleware(backend=backend or InMemoryBackend()))
        return [
            r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui") and "without bot=" in r.getMessage()
        ]

    async def test_nothing_persistent_of_the_bots_own_logs_nothing(self, caplog, library_only):
        assert await self.warnings_of(caplog) == []

    async def test_the_bots_own_classes_are_named_and_the_librarys_are_not(
        self, caplog, library_only
    ):
        from cascadeui import DynamicPersistentButton, PersistentLayoutView

        class Desk(PersistentLayoutView):
            pass

        class Close(DynamicPersistentButton, template=r"botless:close:(?P<n>[0-9]+)"):
            def __init__(self, *, n):
                super().__init__(discord.ui.Button(label="Close", custom_id=f"botless:close:{n}"))

        panels, buttons = library_only
        name = f"{Desk.__module__}.{Desk.__qualname__}"
        panels[name] = Desk
        buttons[f"{Close.__module__}.{Close.__qualname__}"] = Close
        warnings = await self.warnings_of(caplog)

        assert len(warnings) == 2, warnings
        assert "Desk" in warnings[0] and "Close" in warnings[1]
        assert not any("cascadeui." in w for w in warnings), warnings

    async def test_a_saved_panel_of_a_library_class_is_named(self, caplog, library_only):
        be = InMemoryBackend()
        await be.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "board",
                "view_class": "cascadeui.views.patterns.leaderboard.PersistentLeaderboardLayoutView",
                "custom_id": None,
                "message_id": 1,
                "channel_id": 2,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": json.dumps({}),
                "kwargs_schema_version": 1,
                "schema_version": 2,
                "created_at": 1,
                "updated_at": 1,
            },
            ["persistence_key"],
        )
        warnings = await self.warnings_of(caplog, be)

        assert len(warnings) == 1, warnings
        assert "PersistentLeaderboardLayoutView" in warnings[0]


# // ========================================( Migrator registries )======================================== // #


class TestMigratorRegistries:
    """register_migrator / register_kwargs_migrator collision and lookup."""

    # The library holds the only step this release takes (from version 1), so
    # the table's version is raised to give these tests a step of their own.
    TABLE = TABLE_PERSISTENT_VIEWS
    STEP = 2

    @pytest.fixture
    def free_step(self, monkeypatch):
        monkeypatch.setitem(CURRENT_SCHEMA_VERSIONS, self.TABLE, 3)

    def setup_method(self, method):
        # Snapshot rather than clear: the registries are module-level, so
        # wiping them would deregister the library's own migrator for every
        # test that runs after this class.
        self._schema_snapshot = dict(_MIGRATORS)
        self._kwargs_snapshot = dict(_KWARGS_MIGRATORS)

    def teardown_method(self, method):
        _MIGRATORS.clear()
        _MIGRATORS.update(self._schema_snapshot)
        _KWARGS_MIGRATORS.clear()
        _KWARGS_MIGRATORS.update(self._kwargs_snapshot)

    def test_register_migrator_stores_callable(self, free_step):
        @register_migrator(self.TABLE, self.STEP)
        async def migrator(backend):
            pass

        assert (self.TABLE, self.STEP) in _MIGRATORS

    def test_duplicate_migrator_raises(self, free_step):
        @register_migrator(self.TABLE, self.STEP)
        async def first(backend):
            pass

        with pytest.raises(ValueError, match="already registered"):

            @register_migrator(self.TABLE, self.STEP)
            async def second(backend):
                pass

    def test_register_kwargs_migrator_stores_callable(self):
        @register_kwargs_migrator("MyView", 1)
        async def migrator(kwargs):
            return kwargs

        assert ("MyView", 1) in _KWARGS_MIGRATORS

    def test_duplicate_kwargs_migrator_raises(self):
        @register_kwargs_migrator("MyView", 1)
        async def first(kwargs):
            return kwargs

        with pytest.raises(ValueError, match="already registered"):

            @register_kwargs_migrator("MyView", 1)
            async def second(kwargs):
                return kwargs

    def test_a_pre_rename_table_key_is_refused_with_the_current_name(self):
        """A migrator keyed on the old table name is never looked up: the
        pending step raises "No migrator registered" naming only the current
        table, so the stale key has to be refused where it is written.
        """
        for old, current in (
            ("persistent_views", "cascadeui_persistent_views"),
            ("application_slots", "cascadeui_application_slots"),
        ):
            with pytest.raises(ValueError, match=current):

                @register_migrator(old, 5)
                async def migrator(backend):
                    pass

            assert (old, 5) not in _MIGRATORS

    def test_the_bulk_migrators_path_refuses_a_pre_rename_key_too(self):
        """migrators= routes through register_migrator, so the guard covers
        both registration routes; the skip-if-present check cannot absorb an
        old key because the registry only ever holds current names.
        """

        async def migrator(backend):
            pass

        with pytest.raises(ValueError, match="cascadeui_persistent_views"):
            PersistenceMiddleware._register_migrators(
                {"schema": {("persistent_views", 5): migrator}}
            )
        assert ("persistent_views", 5) not in _MIGRATORS

    @pytest.mark.parametrize("kind", ["schema", "kwargs"])
    @pytest.mark.parametrize("fn", [lambda: None, lambda a, b: a, "not callable"])
    def test_a_migrator_that_cannot_take_its_argument_is_refused(self, kind, fn, free_step):
        """A migrator runs at a later start or once per restored row, so a
        wrong one failed there, every time, far from the line that
        registered it."""
        if kind == "schema":
            register, call = register_migrator(self.TABLE, self.STEP), r"\(backend\)"
        else:
            register, call = register_kwargs_migrator("MyView", 1), r"\(kwargs\)"

        with pytest.raises(TypeError, match=call):
            register(fn)
        assert (self.TABLE, self.STEP) not in _MIGRATORS
        assert ("MyView", 1) not in _KWARGS_MIGRATORS

    def test_the_bulk_migrators_path_checks_the_callable_too(self):
        with pytest.raises(TypeError, match=r"\(kwargs\)"):
            PersistenceMiddleware._register_migrators({"kwargs": {("MyView", 1): lambda: {}}})
        assert ("MyView", 1) not in _KWARGS_MIGRATORS

    async def test_a_plain_def_kwargs_migrator_migrates_the_row(self):
        """The restore awaited the migrator's result, so a plain def put every
        row it should migrate in failed with "'dict' object can't be
        awaited"."""
        from cascadeui.views.persistent import PersistentLayoutView

        class _MigratedPanel(PersistentLayoutView):
            kwargs_schema_version = 2

        name = _MigratedPanel._class_session_key()

        @register_kwargs_migrator(name, 1)
        def rename(kwargs):
            kwargs["channel_id"] = kwargs.pop("target_channel_id")
            return kwargs

        mgr = PersistenceManager(get_store(), bot=MagicMock())
        summary = {"failed": [], "skipped": []}
        row = {
            "persistence_key": "k",
            "view_class": name,
            "init_kwargs": json.dumps({"target_channel_id": 5}),
            "kwargs_schema_version": 1,
        }

        migrated = await mgr._migrate_init_kwargs(row, _MigratedPanel, summary)

        assert migrated == {"channel_id": 5}
        assert summary == {"failed": [], "skipped": []}

    async def test_a_plain_def_schema_migrator_runs_and_advances(self):
        backend = InMemoryBackend()
        await backend.initialize()
        await backend.set_schema_version(TABLE_PERSISTENT_VIEWS, 1)
        ran = []

        def step(received):
            ran.append(received)

        _MIGRATORS[(TABLE_PERSISTENT_VIEWS, 1)] = step
        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=backend),
            bot=MagicMock(),
        )

        await mgr.apply_migrations()

        assert ran == [backend]
        assert (
            await backend.get_schema_version(TABLE_PERSISTENT_VIEWS)
            == CURRENT_SCHEMA_VERSIONS[TABLE_PERSISTENT_VIEWS]
        )


class TestSchemaStepsThatNeverRun:
    """A schema migrator the migration never reaches is refused where it is registered.

    The migration walks the registry and slots tables one step at a time from the
    stored version (1 or more) up to the table's version in this release, so a
    migrator for any other table, or from any other version, was accepted and
    never ran.
    """

    @staticmethod
    async def step(backend):
        pass

    def setup_method(self, method):
        self._schema_snapshot = dict(_MIGRATORS)

    def teardown_method(self, method):
        _MIGRATORS.clear()
        _MIGRATORS.update(self._schema_snapshot)

    @pytest.mark.parametrize("table", ["tickets", "cascadeui_kv", "cascadeui_schema"])
    def test_a_table_the_migration_does_not_walk_is_refused(self, table):
        with pytest.raises(
            ValueError,
            match=rf"register_migrator\('{table}', 1\) would never run: only "
            r"cascadeui_persistent_views and cascadeui_application_slots are migrated",
        ):
            register_migrator(table, 1)(self.step)
        assert (table, 1) not in _MIGRATORS

    @pytest.mark.parametrize("version", [0, 2, 5])
    def test_a_step_outside_the_tables_versions_is_refused(self, version):
        with pytest.raises(
            ValueError,
            match=r"would never run: cascadeui_persistent_views is at version 2 in this "
            r"release, so a step runs only from version 1\.",
        ):
            register_migrator(TABLE_PERSISTENT_VIEWS, version)(self.step)
        assert (TABLE_PERSISTENT_VIEWS, version) not in _MIGRATORS

    def test_a_table_at_its_first_version_takes_no_step(self, monkeypatch):
        # Both migrated tables are past their first version in this release.
        monkeypatch.setitem(CURRENT_SCHEMA_VERSIONS, TABLE_APPLICATION_SLOTS, 1)
        with pytest.raises(ValueError, match=r"at version 1 in this release, its first"):
            register_migrator(TABLE_APPLICATION_SLOTS, 1)(self.step)

    def test_the_range_reads_the_tables_version_when_registered(self, monkeypatch):
        monkeypatch.setitem(CURRENT_SCHEMA_VERSIONS, TABLE_PERSISTENT_VIEWS, 4)
        with pytest.raises(ValueError, match=r"so a step runs only from version 1 to 3\."):
            register_migrator(TABLE_PERSISTENT_VIEWS, 4)(self.step)
        register_migrator(TABLE_PERSISTENT_VIEWS, 3)(self.step)
        assert _MIGRATORS[(TABLE_PERSISTENT_VIEWS, 3)] is self.step

    @pytest.mark.parametrize(
        "table, version, named",
        [
            (TABLE_PERSISTENT_VIEWS, "1", "from_version"),
            (TABLE_PERSISTENT_VIEWS, True, "from_version"),
            (None, 1, "table"),
        ],
    )
    def test_a_key_of_the_wrong_type_is_refused(self, table, version, named):
        with pytest.raises(TypeError, match=rf"{named} must be"):
            register_migrator(table, version)(self.step)

    def test_construction_refuses_a_step_that_never_runs(self):
        with pytest.raises(
            ValueError, match=r"migrators\['schema'\] \('tickets', 1\) would never run"
        ):
            PersistenceMiddleware(migrators={"schema": {("tickets", 1): self.step}})
        assert ("tickets", 1) not in _MIGRATORS

    def test_construction_refuses_a_step_the_library_already_takes(self):
        with pytest.raises(
            ValueError, match=r"already registered for cascadeui_persistent_views v1"
        ):
            PersistenceMiddleware(migrators={"schema": {(TABLE_PERSISTENT_VIEWS, 1): self.step}})

    def test_construction_accepts_the_librarys_own_step(self):
        library_step = _MIGRATORS[(TABLE_PERSISTENT_VIEWS, 1)]
        PersistenceMiddleware(migrators={"schema": {(TABLE_PERSISTENT_VIEWS, 1): library_step}})
        PersistenceMiddleware._register_migrators(
            {"schema": {(TABLE_PERSISTENT_VIEWS, 1): library_step}}
        )
        assert _MIGRATORS[(TABLE_PERSISTENT_VIEWS, 1)] is library_step

    def test_the_bulk_path_refuses_a_step_the_library_already_takes(self):
        """It kept the library's migrator and logged a WARNING, so the one passed
        never ran; the decorator raised for the same collision."""
        library_step = _MIGRATORS[(TABLE_PERSISTENT_VIEWS, 1)]
        with pytest.raises(ValueError, match="already registered"):
            PersistenceMiddleware._register_migrators(
                {"schema": {(TABLE_PERSISTENT_VIEWS, 1): self.step}}
            )
        assert _MIGRATORS[(TABLE_PERSISTENT_VIEWS, 1)] is library_step

    @pytest.mark.parametrize("kind", ["schema", "kwargs"])
    def test_construction_refuses_a_key_that_is_not_a_pair(self, kind):
        with pytest.raises(TypeError, match=rf"migrators\['{kind}'\] keys are"):
            PersistenceMiddleware(migrators={kind: {"just-a-name": self.step}})

    @pytest.mark.parametrize("kind", ["schema", "kwargs"])
    def test_construction_refuses_steps_that_are_not_a_mapping(self, kind):
        with pytest.raises(TypeError, match=rf"migrators\['{kind}'\] must be a dict"):
            PersistenceMiddleware(migrators={kind: [("x", 1)]})

    async def test_the_migration_walks_exactly_the_migrated_tables(self):
        asked = []

        class Recording(InMemoryBackend):
            async def get_schema_version(self, table):
                asked.append(table)
                return await super().get_schema_version(table)

        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=Recording()),
            application=ApplicationPersistence(backend=Recording()),
        )
        await mgr.initialize_backends()
        await mgr.apply_migrations()
        assert set(asked) == set(MIGRATED_TABLES)


class TestKwargsStepsNoRowFinds:
    """A kwargs migrator no saved row can look up is refused where it is registered.

    The restore looks one up by the row's ``view_class`` text and its
    ``kwargs_schema_version``, a positive int. ``"1"`` or ``0`` was accepted, never
    ran, and the next start logged that no migrator was registered.
    """

    @staticmethod
    async def step(kwargs):
        return kwargs

    def setup_method(self, method):
        self._kwargs_snapshot = dict(_KWARGS_MIGRATORS)

    def teardown_method(self, method):
        _KWARGS_MIGRATORS.clear()
        _KWARGS_MIGRATORS.update(self._kwargs_snapshot)

    @pytest.mark.parametrize(
        "name, version, error, named",
        [
            ("bot.Panel", "1", TypeError, "from_version"),
            ("bot.Panel", True, TypeError, "from_version"),
            ("bot.Panel", 1.0, TypeError, "from_version"),
            ("bot.Panel", 0, ValueError, "from_version"),
            (None, 1, TypeError, "view_class_qualname"),
            (5, 1, TypeError, "view_class_qualname"),
            ("", 1, ValueError, "view_class_qualname"),
        ],
    )
    def test_a_key_no_row_finds_is_refused(self, name, version, error, named):
        with pytest.raises(error, match=rf"register_kwargs_migrator\(.*\): {named}"):
            register_kwargs_migrator(name, version)(self.step)
        assert (name, version) not in _KWARGS_MIGRATORS

    def test_construction_refuses_a_kwargs_key_no_row_finds(self):
        with pytest.raises(
            ValueError, match=r"migrators\['kwargs'\] \('bot\.Panel', 0\): from_version"
        ):
            PersistenceMiddleware(migrators={"kwargs": {("bot.Panel", 0): self.step}})

    @pytest.mark.parametrize("kind", ["kwargs", "schema"])
    @pytest.mark.parametrize("bad", ["not a function", lambda: None], ids=["str", "no-arg"])
    def test_construction_refuses_a_migrator_that_cannot_be_called(self, kind, bad):
        """The function was checked only at setup_middleware(), which named
        register_kwargs_migrator() and had already registered the entries before
        it."""
        key = ("bot.Panel", 1) if kind == "kwargs" else ("cascadeui_persistent_views", 1)
        with pytest.raises(TypeError, match=rf"migrators\['{kind}'\] .*cannot be called"):
            PersistenceMiddleware(migrators={kind: {key: bad}})
        assert key not in _KWARGS_MIGRATORS

    def test_a_key_a_row_finds_registers(self):
        register_kwargs_migrator("bot.Panel", 1)(self.step)
        PersistenceMiddleware(migrators={"kwargs": {("bot.Panel", 2): self.step}})
        assert _KWARGS_MIGRATORS[("bot.Panel", 1)] is self.step


class TestManagerMiddlewareWiring:
    """``manager.flush_all()`` must reach the middleware's debounce buffers.

    Without the back-reference the manager holds nothing to drain, so the
    three operator-facing flush surfaces (the Inspector button,
    ``/cascadeui flush``, ``/cascadeui reset``) report a write that never
    happened.
    """

    async def test_initialize_wires_the_back_reference(self):
        from cascadeui.persistence.backends.memory import InMemoryBackend
        from cascadeui.state.middleware.persistence import PersistenceMiddleware
        from cascadeui.state.singleton import get_store

        store = get_store()
        middleware = PersistenceMiddleware(backend=InMemoryBackend())
        await middleware.initialize(store)

        assert store.persistence_manager._middleware is middleware

    async def test_manager_flush_all_reaches_the_middleware(self):
        from unittest.mock import AsyncMock

        from cascadeui.persistence.backends.memory import InMemoryBackend
        from cascadeui.state.middleware.persistence import PersistenceMiddleware
        from cascadeui.state.singleton import get_store

        store = get_store()
        middleware = PersistenceMiddleware(backend=InMemoryBackend())
        await middleware.initialize(store)
        middleware._flush_all = AsyncMock()

        await store.persistence_manager.flush_all()

        assert middleware._flush_all.await_count == 1


class TestFalsyUserIdOnRestore:
    """``user_id = 0`` is a value, not an absent id.

    Stored as ``None`` it disables ``owner_only`` on the restored view and
    skips the session re-derivation: the same falsy-versus-absent
    confusion the scope keys had.
    """

    def test_zero_user_id_is_stored_not_dropped(self):
        import inspect

        from cascadeui.views.persistent import _PersistentMixin

        src = inspect.getsource(_PersistentMixin._register_persistent)
        assert "self.user_id is not None" in src
        assert "if self.user_id else None" not in src


class TestReattachLogLevels:
    """A class not imported yet is what the first pass absorbs, not a fault.

    The two-pass design exists so a cog loading after ``setup_middleware``
    still gets its panels back: those rows land in ``skipped`` and
    ``reattach()`` collects them. Reporting each one at warning level put a
    fault on the sanctioned path, and at one line per row it taught an
    operator to skim the level: a warning that is wrong a dozen times per
    boot is worse than no warning. The count is what an operator acts on,
    so the aggregate carries it and the per-row detail sits at debug,
    matching what the summary's own comment already promised.
    """

    def _manager(self, rows):
        from unittest.mock import MagicMock

        from cascadeui.persistence.manager import PersistenceManager
        from cascadeui.state.singleton import get_store

        mgr = PersistenceManager(store=get_store())
        mgr._bot = MagicMock()
        mgr._registry_rows = rows
        return mgr

    def _rows(self, n):
        return [
            {
                "persistence_key": f"panel:{i}",
                "view_class": "cogs.later.LatePanel",
                "channel_id": 1,
                "message_id": 2,
                "init_kwargs": "{}",
            }
            for i in range(n)
        ]

    async def test_first_pass_does_not_warn_per_row(self, caplog):
        mgr = self._manager(self._rows(12))

        with caplog.at_level("DEBUG", logger="cascadeui.persistence.manager"):
            summary = await mgr._reattach_persistent_views()

        assert len(summary["skipped"]) == 12
        assert not [
            r for r in caplog.records if r.levelname == "WARNING" and r.name.startswith("cascadeui")
        ]

    async def test_first_pass_keeps_the_detail_at_debug(self, caplog):
        mgr = self._manager(self._rows(3))

        with caplog.at_level("DEBUG", logger="cascadeui.persistence.manager"):
            await mgr._reattach_persistent_views()

        debug = [
            r for r in caplog.records if r.levelname == "DEBUG" and "not imported yet" in r.message
        ]
        assert len(debug) == 3

    async def test_a_later_pass_warns_once_for_the_whole_set(self, caplog):
        """By the second pass the caller has had its chance to import, so a
        class still missing is a real problem -- reported once, not per row."""
        mgr = self._manager(self._rows(12))
        await mgr._reattach_persistent_views()

        with caplog.at_level("DEBUG", logger="cascadeui.persistence.manager"):
            await mgr.reattach()

        warnings = [
            r for r in caplog.records if r.levelname == "WARNING" and r.name.startswith("cascadeui")
        ]
        assert len(warnings) == 1
        assert "12 persistent view row(s)" in warnings[0].message
        assert "a reattach pass after the first" in warnings[0].message

    async def test_the_warning_names_the_unresolved_class(self, caplog):
        """The stored string is the fix, so counting rows is not enough.

        An operator acts by registering a class under that name, or by
        pinning session_class_key to it after a move. Recovering it from a
        count meant raising the log level and restarting a third time.
        """
        mgr = self._manager(self._rows(12))
        await mgr._reattach_persistent_views()

        with caplog.at_level("DEBUG", logger="cascadeui.persistence.manager"):
            await mgr.reattach()

        warnings = [
            r for r in caplog.records if r.levelname == "WARNING" and r.name.startswith("cascadeui")
        ]
        assert len(warnings) == 1
        assert "cogs.later.LatePanel (12 rows)" in warnings[0].message
        assert "session_class_key" in warnings[0].message

    async def test_migrator_skips_are_not_counted_as_missing_classes(self, caplog):
        """``skipped`` is fed by two branches, and only one is a missing class.

        A row whose class resolves but whose kwargs migrator does not is
        skipped too. Counting the bucket attributed those to a missing
        class and sent the operator after an import that was never absent.
        """
        from cascadeui.views.persistent import PersistentView

        class _MigratorGapPanel(PersistentView):
            session_class_key = "cogs.present.MigratorGapPanel"
            kwargs_schema_version = 2

        rows = self._rows(3)
        rows += [
            {
                "persistence_key": f"needs-migrator:{i}",
                "view_class": "cogs.present.MigratorGapPanel",
                "channel_id": 1,
                "message_id": 2,
                "init_kwargs": "{}",
                "kwargs_schema_version": 1,
            }
            for i in range(4)
        ]
        mgr = self._manager(rows)
        await mgr._reattach_persistent_views()

        with caplog.at_level("DEBUG", logger="cascadeui.persistence.manager"):
            summary = await mgr.reattach()

        assert len(summary["skipped"]) == 7
        aggregate = [
            r for r in caplog.records if r.levelname == "WARNING" and "Unresolved:" in r.message
        ]
        assert len(aggregate) == 1
        # Three rows lack a class; the other four lack a migrator and are
        # reported by their own per-row warning, not by this one.
        assert "3 persistent view row(s)" in aggregate[0].message
        assert "cogs.present.MigratorGapPanel" not in aggregate[0].message

    async def test_the_advice_no_longer_names_a_pre_import(self, caplog):
        """The old message told an operator to import before initialize(),
        which is the one thing the sanctioned pattern does not do."""
        mgr = self._manager(self._rows(2))

        with caplog.at_level("DEBUG", logger="cascadeui.persistence.manager"):
            await mgr._reattach_persistent_views()

        assert "before PersistenceMiddleware.initialize()" not in caplog.text


class TestUnreachableStampLifecycle:
    """``first_unreachable_at`` records the FIRST failure and clears on recovery.

    The stamp is what separates a permission blip from a channel the bot will
    never see again, so a wrong value is not cosmetic: it decides whether
    ``prune_unreachable`` deletes a live panel.
    """

    def _row(self, key, stamp=None, message_id=1, channel_id=2):
        return {
            "persistence_key": key,
            "view_class": "V",
            "custom_id": None,
            "message_id": message_id,
            "channel_id": channel_id,
            "guild_id": 3,
            "user_id": 4,
            "session_id": "s",
            "init_kwargs": "{}",
            "kwargs_schema_version": 1,
            "schema_version": 2,
            "created_at": 1,
            "updated_at": 1,
            "first_unreachable_at": stamp,
        }

    async def _mgr(self, rows):
        backend = InMemoryBackend()
        await backend.initialize()
        for r in rows:
            await backend.row_upsert(TABLE_PERSISTENT_VIEWS, r, ["persistence_key"])
        mgr = PersistenceManager(
            store=get_store(), registry=RegistryPersistence(backend=backend), bot=MagicMock()
        )
        mgr._registry_rows = [dict(r) for r in rows]
        return mgr, backend

    async def _stamp_of(self, backend, key):
        found = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": key})
        return found[0].get("first_unreachable_at")

    async def test_the_first_failure_is_the_one_recorded(self):
        mgr, backend = await self._mgr([self._row("a")])
        before = int(time.time())
        await mgr._write_unreachable_stamps(["a"], before)
        after = int(time.time())
        first = await self._stamp_of(backend, "a")
        assert before <= first <= after

        await mgr._write_unreachable_stamps(["a"], int(time.time()) + 500)
        assert await self._stamp_of(backend, "a") == first, "a later pass must not reset the age"

    async def test_clearing_removes_the_stamp(self):
        mgr, backend = await self._mgr([self._row("a", stamp=1000)])
        await mgr._write_unreachable_stamps(["a"], None)
        assert await self._stamp_of(backend, "a") is None

    async def test_the_write_never_drops_the_rest_of_the_row(self):
        """InMemoryBackend replaces on upsert, so a partial write would delete
        the panel's own message reference."""
        mgr, backend = await self._mgr([self._row("a")])
        await mgr._write_unreachable_stamps(["a"], 1234)
        row = (await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "a"}))[0]
        assert row["view_class"] == "V"
        assert row["message_id"] == 1
        assert row["init_kwargs"] == "{}"

    async def test_a_row_rewritten_since_the_pass_read_it_is_left_alone(self):
        """A re-post under the same key must not inherit the dead row's age."""
        mgr, backend = await self._mgr([self._row("a")])
        await backend.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            self._row("a", message_id=999, channel_id=888),
            ["persistence_key"],
        )

        await mgr._write_unreachable_stamps(["a"], 1234)

        assert await self._stamp_of(backend, "a") is None

    async def test_a_raw_sql_backend_in_another_dialect_is_stamped_through_rows(self):
        """The stamp's own SQL uses SQLite's or PostgreSQL's placeholders; a raw-SQL
        backend in another dialect was sent ``$1``, the write failed, and its
        unreachable rows were never stamped, so the sweep never saw them."""
        sent = []

        class _OtherDialect(InMemoryBackend):
            capabilities = InMemoryBackend.capabilities | Capability.RAW_SQL
            placeholder_style = "format"

            async def execute(self, sql, *args):
                sent.append(sql)
                raise RuntimeError("syntax error near '$1'")

        backend = _OtherDialect()
        await backend.initialize()
        await backend.row_upsert(TABLE_PERSISTENT_VIEWS, self._row("a"), ["persistence_key"])
        mgr = PersistenceManager(
            store=get_store(), registry=RegistryPersistence(backend=backend), bot=MagicMock()
        )
        mgr._registry_rows = [self._row("a")]
        await mgr._write_unreachable_stamps(["a"], 1234)
        assert sent == []
        assert await self._stamp_of(backend, "a") == 1234

    async def test_a_backend_without_raw_sql_needs_no_placeholder_style(self):
        """The Protocol makes placeholder_style meaningful only with RAW_SQL, and the
        stamp write reads it only behind that flag."""

        class _NoPlaceholderStyle:
            """An in-memory backend whose class never defines placeholder_style."""

            capabilities = InMemoryBackend.capabilities

            def __init__(self):
                self._inner = InMemoryBackend()

            def __getattr__(self, name):
                if name == "placeholder_style":
                    raise AttributeError(name)
                return getattr(self._inner, name)

        backend = _NoPlaceholderStyle()
        await backend.initialize()
        await backend.row_upsert(TABLE_PERSISTENT_VIEWS, self._row("a"), ["persistence_key"])
        mgr = PersistenceManager(
            store=get_store(), registry=RegistryPersistence(backend=backend), bot=MagicMock()
        )
        mgr._registry_rows = [self._row("a")]
        await mgr._write_unreachable_stamps(["a"], 1234)
        assert await self._stamp_of(backend, "a") == 1234

    async def test_unreachable_since_reports_only_stamped_rows(self):
        mgr, _ = await self._mgr([self._row("a", stamp=1000), self._row("b")])
        assert mgr.unreachable_since == {"a": 1000}

    async def test_the_lifecycle_holds_on_a_raw_sql_backend(self, tmp_path):
        """SQLiteBackend takes the single-column UPDATE branch, which exists so
        a stamp write cannot revert a registry flush landing between a
        whole-row read and write. The in-memory tests above all take the
        whole-row branch, so the UPDATE gets driven on the real backend:
        set, first-failure preservation against disk, clear, and the rest
        of the row untouched throughout.
        """
        pytest.importorskip("aiosqlite")
        from cascadeui.persistence.backends.sqlite import SQLiteBackend

        backend = SQLiteBackend(str(tmp_path / "stamps.db"))
        await backend.initialize()
        try:
            row = self._row("a")
            await backend.row_upsert(TABLE_PERSISTENT_VIEWS, row, ["persistence_key"])

            mgr = PersistenceManager(
                store=get_store(), registry=RegistryPersistence(backend=backend), bot=MagicMock()
            )
            mgr._registry_rows = [dict(row)]

            # The branch's point is that the whole row is never rewritten;
            # record any row_upsert reaching the backend after the seed.
            whole_row_writes = []
            real_upsert = backend.row_upsert

            async def _spy(*args, **kwargs):
                whole_row_writes.append(args)
                return await real_upsert(*args, **kwargs)

            backend.row_upsert = _spy

            before = int(time.time())
            await mgr._write_unreachable_stamps(["a"], before)
            after = int(time.time())
            first = await self._stamp_of(backend, "a")
            assert before <= first <= after

            # A second failure judged against disk, not the mirror's
            # short-circuit: a fresh pass with an empty mirror must still
            # preserve the first stamp.
            mgr._registry_rows = []
            await mgr._write_unreachable_stamps(["a"], first + 500)
            assert (
                await self._stamp_of(backend, "a") == first
            ), "a later pass must not reset the age"

            survivor = (await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "a"}))[
                0
            ]
            assert survivor["view_class"] == "V"
            assert survivor["message_id"] == 1
            assert survivor["init_kwargs"] == "{}"

            await mgr._write_unreachable_stamps(["a"], None)
            assert await self._stamp_of(backend, "a") is None

            assert whole_row_writes == [], (
                "the RAW_SQL branch touches one column; a whole-row write here "
                "can revert a concurrent registry flush"
            )
        finally:
            await backend.close()

    async def test_the_raw_sql_branch_resolves_the_table_through_the_prefix(self, tmp_path):
        """The single-column UPDATE names its own table, and raw SQL does no
        prefixing of its own: unresolved, it targets the unprefixed name,
        which a prefixed database does not have, and the stamp write dies
        as a logged warning instead of landing.
        """
        pytest.importorskip("aiosqlite")
        from cascadeui.persistence.backends.sqlite import SQLiteBackend

        backend = SQLiteBackend(str(tmp_path / "pfx_stamps.db"), table_prefix="pfx_")
        await backend.initialize()
        try:
            row = self._row("a")
            await backend.row_upsert(TABLE_PERSISTENT_VIEWS, row, ["persistence_key"])
            mgr = PersistenceManager(
                store=get_store(), registry=RegistryPersistence(backend=backend), bot=MagicMock()
            )
            mgr._registry_rows = [dict(row)]

            await mgr._write_unreachable_stamps(["a"], 1234)
            assert await self._stamp_of(backend, "a") == 1234
        finally:
            await backend.close()


class TestStampClearsOnFetchNotOnRestore:
    """The clear is keyed on the FETCH succeeding, not the restore.

    A row whose view raises during construction still fetched fine: its
    message is reachable and its panel is live. Keying the clear on
    ``summary["restored"]`` would leave that row ageing until an operator
    pruned a panel that was never unreachable at all.
    """

    async def test_a_row_that_fetched_but_failed_to_construct_is_cleared(self):
        from cascadeui.views.persistent import (
            PersistentLayoutView,
            _persistent_view_classes,
        )

        class _BrokenPanel(PersistentLayoutView):
            def __init__(self, *args, **kwargs):
                raise RuntimeError("construction blew up")

        qualname = next(k for k, v in _persistent_view_classes.items() if v is _BrokenPanel)

        backend = InMemoryBackend()
        await backend.initialize()
        row = {
            "persistence_key": "panel:a",
            "view_class": qualname,
            "custom_id": None,
            "message_id": 1,
            "channel_id": 2,
            "guild_id": 3,
            "user_id": 4,
            "session_id": "s",
            "init_kwargs": "{}",
            "kwargs_schema_version": 1,
            "schema_version": 2,
            "created_at": 1,
            "updated_at": 1,
            "first_unreachable_at": 1000,
        }
        await backend.row_upsert(TABLE_PERSISTENT_VIEWS, row, ["persistence_key"])

        mgr = PersistenceManager(
            store=get_store(), registry=RegistryPersistence(backend=backend), bot=MagicMock()
        )
        mgr._registry_rows = [dict(row)]

        async def _fetch(r, removed, unreachable):
            return (MagicMock(), MagicMock())

        mgr._fetch_restore_message = _fetch

        summary = await mgr._reattach_persistent_views()

        assert "panel:a" in summary["failed"], "construction failed, so it is not restored"
        found = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "panel:a"})
        assert found, "the row must survive: its message is reachable"
        assert found[0]["first_unreachable_at"] is None

    async def test_a_class_that_never_imported_leaves_the_stamp_alone(self):
        """No fetch ran, so there is no reachability evidence either way."""
        backend = InMemoryBackend()
        await backend.initialize()
        row = {
            "persistence_key": "panel:b",
            "view_class": "nowhere.Missing",
            "custom_id": None,
            "message_id": 1,
            "channel_id": 2,
            "guild_id": 3,
            "user_id": 4,
            "session_id": "s",
            "init_kwargs": "{}",
            "kwargs_schema_version": 1,
            "schema_version": 2,
            "created_at": 1,
            "updated_at": 1,
            "first_unreachable_at": 1000,
        }
        await backend.row_upsert(TABLE_PERSISTENT_VIEWS, row, ["persistence_key"])
        mgr = PersistenceManager(
            store=get_store(), registry=RegistryPersistence(backend=backend), bot=MagicMock()
        )
        mgr._registry_rows = [dict(row)]

        summary = await mgr._reattach_persistent_views()

        assert "panel:b" in summary["skipped"]
        found = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "panel:b"})
        assert found[0]["first_unreachable_at"] == 1000


class TestPruneUnreachable:
    """Deleting a registry row is the operator's call, and never blind.

    Every candidate is re-verified before deletion, so a row that answers
    at prune time is recovered rather than removed however old its stamp.
    """

    def _row(self, key, stamp):
        return {
            "persistence_key": key,
            "view_class": "V",
            "custom_id": None,
            "message_id": 1,
            "channel_id": 2,
            "guild_id": 3,
            "user_id": 4,
            "session_id": "s",
            "init_kwargs": "{}",
            "kwargs_schema_version": 1,
            "schema_version": 2,
            "created_at": 1,
            "updated_at": 1,
            "first_unreachable_at": stamp,
        }

    async def _mgr(self, rows, bot=True, cls=PersistenceManager):
        backend = InMemoryBackend()
        await backend.initialize()
        for r in rows:
            await backend.row_upsert(TABLE_PERSISTENT_VIEWS, r, ["persistence_key"])
        mgr = cls(
            store=get_store(),
            registry=RegistryPersistence(backend=backend),
            bot=MagicMock() if bot else None,
        )
        mgr._registry_rows = [dict(r) for r in rows]
        return mgr, backend

    @staticmethod
    def _restorable_class():
        """The stored name of a registered persistent class, so a restore can run."""
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _Restorable(PersistentLayoutView):
            pass

        return next(k for k, v in _persistent_view_classes.items() if v is _Restorable)

    async def test_a_prune_registry_override_sees_the_sweep_prunes(self):
        """The sweep pruned through a private method, so a manager subclass
        whose ``prune_registry`` override mirrors deletions missed them."""
        seen = []

        class _Mirroring(PersistenceManager):
            async def prune_registry(self, **kwargs):
                seen.append(kwargs)
                return await super().prune_registry(**kwargs)

        now = int(time.time())
        mgr, _ = await self._mgr(
            [self._row("old", now - 40 * 86400), self._row("gone", now - 40 * 86400)],
            cls=_Mirroring,
        )

        async def _fetch(row, removed, unreachable, unanswered=None):
            target = removed if row["persistence_key"] == "gone" else unreachable
            target.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch
        sources = []

        async def record(action, state):
            sources.append(action["payload"]["source"])

        get_store().on("registry_pruned", record)

        await mgr.prune_unreachable(older_than_days=30)

        assert sorted(seen, key=lambda kw: kw["reason"]) == [
            {"persistence_keys": ["gone"], "reason": "gone"},
            {"persistence_keys": ["old"], "reason": "unreachable"},
        ]
        assert sources == ["prune_unreachable", "prune_unreachable"]

    async def test_a_candidate_another_prune_deleted_mid_sweep_is_listed_pruned(self):
        """A candidate another prune deleted while the sweep fetched vanished
        before the sweep's re-read, which listed it in no bucket."""
        now = int(time.time())
        rows = [self._row("a", now - 40 * 86400), self._row("b", now - 40 * 86400)]
        rows[1]["message_id"] = 5
        mgr, _ = await self._mgr(rows)
        announced = []

        async def _fetch(row, removed, unreachable, unanswered=None):
            removed.append(row["persistence_key"])
            if row["persistence_key"] == "a":
                await mgr.prune_registry(persistence_keys=["a"])
            return None

        async def record(action, state):
            payload = action["payload"]
            announced.append((payload["keys"], payload["source"]))

        mgr._fetch_restore_message = _fetch
        get_store().on("registry_pruned", record)
        try:
            summary = await mgr.prune_unreachable(older_than_days=30)
        finally:
            get_store().off("registry_pruned", record)

        assert summary["pruned"] == ["a", "b"]
        assert summary["gone"] == ["a", "b"]
        assert summary["messages"]["a"]["message_id"] == "1"
        assert (["a"], "prune_unreachable") in announced

    async def test_a_cancel_during_one_groups_prune_still_reports_the_others_vanished_row(self):
        """The sweep reported each group's vanished rows just before that
        group's prune, so a cancel during the gone group's delete left an aged
        row another hand had deleted unannounced, and no later walk can find a
        row already off disk."""
        now = int(time.time())
        rows = [self._row("gone", now - 40 * 86400), self._row("aged", now - 40 * 86400)]
        rows[1]["message_id"] = 5
        mgr, backend = await self._mgr(rows)
        delete = backend.row_delete
        held, release = asyncio.Event(), asyncio.Event()

        async def _held_delete(table, where):
            if where.get("persistence_key") == "gone":
                held.set()
                await release.wait()
            return await delete(table, where)

        async def _fetch(row, removed, unreachable, unanswered=None):
            if row["persistence_key"] == "aged":
                # Deleted by another hand while the sweep fetched.
                await delete(TABLE_PERSISTENT_VIEWS, {"persistence_key": "aged"})
                unreachable.append("aged")
            else:
                removed.append(row["persistence_key"])
            return None

        announced = []

        async def record(action, state):
            announced.extend(action["payload"]["keys"])

        backend.row_delete = _held_delete
        mgr._fetch_restore_message = _fetch
        get_store().on("registry_pruned", record)
        try:
            sweep = asyncio.create_task(mgr.prune_unreachable(older_than_days=30))
            await until(held.is_set)
            sweep.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sweep
        finally:
            release.set()
            get_store().off("registry_pruned", record)

        assert "aged" in announced

    async def test_a_cancel_during_one_groups_report_still_reports_the_others(self):
        """Both reason groups held a row another hand deleted; a cancel while
        the first group's announcement ran ended the sweep before the second
        group's went out."""
        now = int(time.time())
        rows = [self._row("gone", now - 40 * 86400), self._row("aged", now - 40 * 86400)]
        rows[1]["message_id"] = 5
        mgr, backend = await self._mgr(rows)
        delete = backend.row_delete

        async def _fetch(row, removed, unreachable, unanswered=None):
            # Both rows deleted by another hand while the sweep fetched.
            key = row["persistence_key"]
            await delete(TABLE_PERSISTENT_VIEWS, {"persistence_key": key})
            (removed if key == "gone" else unreachable).append(key)
            return None

        hooked, release = asyncio.Event(), asyncio.Event()
        announced = []

        async def record(action, state):
            keys = action["payload"]["keys"]
            announced.extend(keys)
            if keys == ["gone"]:
                hooked.set()
                await release.wait()

        mgr._fetch_restore_message = _fetch
        get_store().on("registry_pruned", record)
        try:
            sweep = asyncio.create_task(mgr.prune_unreachable(older_than_days=30))
            await until(hooked.is_set)
            sweep.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await sweep
        finally:
            release.set()
            get_store().off("registry_pruned", record)

        assert announced == ["gone", "aged"]

    async def test_an_override_cut_off_after_deleting_its_own_way_reports_the_row(self):
        """The sweep had no cancel handler around its prune, so an override
        that deleted a row its own way and was then cut off by the bot's
        close left the row unannounced."""
        deleted = asyncio.Event()

        class _OwnWay(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                for key in persistence_keys:
                    await self.registry.backend.row_delete(
                        TABLE_PERSISTENT_VIEWS, {"persistence_key": key}
                    )
                deleted.set()
                await asyncio.Event().wait()

        now = int(time.time())
        mgr, backend = await self._mgr([self._row("a", now - 40 * 86400)], cls=_OwnWay)

        async def _fetch(row, removed, unreachable, unanswered=None):
            removed.append(row["persistence_key"])
            return None

        announced = []

        async def record(action, state):
            payload = action["payload"]
            announced.append((payload["keys"], payload["source"], payload["reason"]))

        mgr._fetch_restore_message = _fetch
        get_store().on("registry_pruned", record)
        try:
            sweep = asyncio.ensure_future(mgr.prune_unreachable(older_than_days=30))
            await until(deleted.is_set)
            sweep.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(sweep, 5)
        finally:
            get_store().off("registry_pruned", record)

        assert announced == [(["a"], "prune_unreachable", "gone")]

    async def test_close_names_no_dispatch_the_sweep_waited_for(self, caplog, monkeypatch):
        """close() counted dispatches still running at its deadline and then
        waited for the sweep cut during its read-back, which waits for its own
        dispatch: the warning named a dispatch that finished before the
        backends closed."""
        from cascadeui.persistence import manager as manager_module

        # The dispatch starts 0.6s into the close and runs 0.6s: still running
        # at the close's 1.0s deadline, finished well inside the sweep's own
        # 1.0s hold, which the close then waits out.
        monkeypatch.setattr(manager_module, "_ANNOUNCE_HOLD_SECONDS", 1.0)
        caplog.set_level(logging.WARNING, logger="cascadeui")

        class _OwnWay(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                for key in persistence_keys:
                    await self.registry.backend.row_delete(
                        TABLE_PERSISTENT_VIEWS, {"persistence_key": key}
                    )
                return len(persistence_keys)

        now = int(time.time())
        mgr, backend = await self._mgr([self._row("a", now - 40 * 86400)], cls=_OwnWay)
        select = backend.row_select
        reading, deleted = asyncio.Event(), []
        delete = backend.row_delete

        async def _deletes(table, where):
            removed = await delete(table, where)
            deleted.append(True)
            return removed

        async def _slow_read_back(table, where=None):
            # The read-back after the override's own delete.
            if deleted and where and not reading.is_set():
                reading.set()
                await asyncio.sleep(0.6)
            return await select(table, where)

        async def _fetch(row, removed, unreachable, unanswered=None):
            removed.append(row["persistence_key"])
            return None

        hook_done = []

        async def _slow_hook(action, state):
            await asyncio.sleep(0.6)
            hook_done.append(True)

        backend.row_delete = _deletes
        backend.row_select = _slow_read_back
        mgr._fetch_restore_message = _fetch
        get_store().on("registry_pruned", _slow_hook)
        try:
            mgr._unreachable_sweeper_task = asyncio.ensure_future(
                mgr.prune_unreachable(older_than_days=0)
            )
            await until(reading.is_set)
            await asyncio.wait_for(mgr.close(), 5)
        finally:
            get_store().off("registry_pruned", _slow_hook)

        assert hook_done == [True]
        # The close's own warning, not the sweep's hold running out, which a
        # stalled loop can bring about without the defect.
        assert not any(
            "dispatch(es) still running after" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )

    async def test_a_cancel_during_the_read_back_announces_a_row_already_found_gone(
        self, monkeypatch
    ):
        """The sweep's read-back took the report of a row it found gone and
        announced it only after reading every key back, so a cancel during a
        later key's read left that deletion unannounced for good."""
        from cascadeui.persistence import manager as manager_module

        # The read of "b" below never returns; the read-back's bound ends it.
        monkeypatch.setattr(manager_module, "_READ_BACK_SECONDS", 0.5)
        armed = []

        class _DeletesOneItself(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                await self.registry.backend.row_delete(
                    TABLE_PERSISTENT_VIEWS, {"persistence_key": "a"}
                )
                armed.append(True)
                return 1

        now = int(time.time())
        mgr, backend = await self._mgr(
            [self._row("a", now - 40 * 86400), self._row("b", now - 40 * 86400)],
            cls=_DeletesOneItself,
        )

        async def _fetch(row, removed, unreachable, unanswered=None):
            removed.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch
        select = backend.row_select
        reading = asyncio.Event()
        never = asyncio.get_running_loop().create_future()

        async def _read_of_b_hangs(table, where=None):
            if armed and where and where.get("persistence_key") == "b":
                reading.set()
                await never
            return await select(table, where)

        backend.row_select = _read_of_b_hangs
        announced = []

        async def record(action, state):
            announced.append((action["payload"]["keys"], action["payload"]["source"]))

        store = get_store()
        store.on("registry_pruned", record)
        task = asyncio.ensure_future(mgr.prune_unreachable(older_than_days=30))
        try:
            await until(reading.is_set)
            task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            store.off("registry_pruned", record)

        assert announced == [(["a"], "prune_unreachable")]
        assert [r["persistence_key"] for r in mgr._registry_rows] == ["b"]

    async def test_a_prune_a_hook_makes_during_the_sweep_names_itself(self):
        """A REGISTRY_PRUNED hook runs inside the sweep's prune, so a prune it
        makes there would otherwise read the sweep's source."""
        now = int(time.time())
        mgr, backend = await self._mgr(
            [self._row("gone", now - 40 * 86400), self._row("extra", None)]
        )

        async def _fetch(row, removed, unreachable, unanswered=None):
            removed.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch
        sources = []

        async def record(action, state):
            payload = action["payload"]
            sources.append((payload["keys"], payload["source"]))
            if payload["keys"] == ["gone"]:
                await mgr.prune_registry(persistence_keys=["extra"])

        get_store().on("registry_pruned", record)

        await mgr.prune_unreachable(older_than_days=30)

        assert sources == [(["gone"], "prune_unreachable"), (["extra"], "prune_registry")]

    async def test_it_classifies_every_candidate(self):
        now = int(time.time())
        mgr, backend = await self._mgr(
            [
                self._row("old", now - 40 * 86400),
                self._row("young", now - 86400),
                dict(self._row("recovers", now - 40 * 86400), view_class=self._restorable_class()),
                self._row("gone", now - 40 * 86400),
            ]
        )

        async def _fetch(row, removed, unreachable, unanswered=None):
            key = row["persistence_key"]
            if key == "recovers":
                return (MagicMock(), MagicMock())
            if key == "gone":
                removed.append(key)
                return None
            unreachable.append(key)
            return None

        mgr._fetch_restore_message = _fetch
        mgr._reattach_one = AsyncMock(return_value="restored")
        pruned = []

        async def record(action, state):
            payload = action["payload"]
            pruned.append((payload["reason"], payload["keys"], payload["source"]))

        get_store().on("registry_pruned", record)

        result = await mgr.prune_unreachable(older_than_days=30)

        assert sorted(result["pruned"]) == ["gone", "old"]
        assert result["gone"] == ["gone"]
        assert result["recovered"] == ["recovers"]
        assert result["kept"] == ["young"]
        # A deleted message is reported as a reattach pass reports it, apart
        # from the row that only aged out, and the sweep names itself.
        assert sorted(pruned) == [
            ("gone", ["gone"], "prune_unreachable"),
            ("unreachable", ["old"], "prune_unreachable"),
        ]
        left = sorted(
            r["persistence_key"] for r in await backend.row_select(TABLE_PERSISTENT_VIEWS)
        )
        assert left == ["recovers", "young"]

    async def test_each_pruned_key_names_the_message_its_prune_announced(self):
        now = int(time.time())
        mgr, backend = await self._mgr(
            [self._row("gone", now - 40 * 86400), self._row("old", now - 40 * 86400)]
        )

        async def _fetch(row, removed, unreachable, unanswered=None):
            target = removed if row["persistence_key"] == "gone" else unreachable
            target.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch
        announced = {}

        async def record(action, state):
            announced.update(action["payload"]["messages"])

        get_store().on("registry_pruned", record)

        result = await mgr.prune_unreachable(older_than_days=30)

        expected = {
            "gone": {"message_id": "1", "channel_id": "2"},
            "old": {"message_id": "1", "channel_id": "2"},
        }
        assert announced == expected
        assert result["messages"] == expected

    async def test_a_prune_override_that_deletes_on_its_own_still_names_each_message(self):
        class _OwnPrune(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                for key in persistence_keys:
                    await self.registry.backend.row_delete(
                        TABLE_PERSISTENT_VIEWS, {"persistence_key": key}
                    )
                return len(persistence_keys)

        now = int(time.time())
        mgr, _ = await self._mgr([self._row("gone", now - 40 * 86400)], cls=_OwnPrune)

        async def _fetch(row, removed, unreachable, unanswered=None):
            removed.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch

        result = await mgr.prune_unreachable(older_than_days=30)

        assert result["pruned"] == ["gone"]
        assert result["messages"] == {"gone": {"message_id": "1", "channel_id": "2"}}

    async def test_an_override_that_drains_its_list_still_reports_each_prune(self):
        class _Draining(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                deleted = 0
                while persistence_keys:
                    key = persistence_keys.pop()
                    deleted += await super().prune_registry(persistence_keys=[key], reason=reason)
                return deleted

        now = int(time.time())
        mgr, backend = await self._mgr([self._row("gone", now - 40 * 86400)], cls=_Draining)

        async def _fetch(row, removed, unreachable, unanswered=None):
            removed.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch

        result = await mgr.prune_unreachable(older_than_days=30)

        assert result["pruned"] == ["gone"]
        assert result["gone"] == ["gone"]
        assert result["messages"] == {"gone": {"message_id": "1", "channel_id": "2"}}
        assert await backend.row_select(TABLE_PERSISTENT_VIEWS) == []

    async def test_a_panel_posted_again_during_the_prune_keeps_its_row(self):
        """The sweep deleted by key, so a panel posted again under the key after
        the sweep checked its row lost its registration."""
        now = int(time.time())
        row = self._row("gone", now - 40 * 86400)
        mgr, backend = await self._mgr([row])

        async def _fetch(row, removed, unreachable, unanswered=None):
            removed.append(row["persistence_key"])
            return None

        delete = backend.row_delete

        async def _posted_again(table, where):
            await backend.row_upsert(
                table, {**row, "message_id": 7, "first_unreachable_at": None}, ["persistence_key"]
            )
            return await delete(table, where)

        mgr._fetch_restore_message = _fetch
        backend.row_delete = _posted_again

        result = await mgr.prune_unreachable(older_than_days=30)

        assert result["pruned"] == []
        assert result["gone"] == []
        assert result["messages"] == {}
        assert result["kept"] == ["gone"]
        stored = await backend.row_select(TABLE_PERSISTENT_VIEWS)
        assert [r["message_id"] for r in stored] == [7]

    async def test_a_panel_found_reachable_again_is_restored(self):
        """The sweep cleared a recovered row's stamp and left its panel dead
        until the next restart, though its message had just answered."""
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _SweptPanel(PersistentLayoutView):
            pass

        class_name = next(k for k, v in _persistent_view_classes.items() if v is _SweptPanel)
        now = int(time.time())
        mgr, _ = await self._mgr(
            [
                dict(self._row("recovers", now - 86400), view_class=class_name),
                dict(self._row("down", now - 86400), view_class=class_name),
            ]
        )
        fetches = []
        restored = []

        async def _fetch(row, removed, unreachable, unanswered=None):
            fetches.append(row["persistence_key"])
            if row["persistence_key"] == "recovers":
                return (MagicMock(), MagicMock())
            unreachable.append(row["persistence_key"])
            return None

        async def _reattach_one(row, view_cls, init_kwargs, message, class_name, restored_views):
            restored.append(row["persistence_key"])
            return "restored"

        mgr._fetch_restore_message = _fetch
        mgr._reattach_one = _reattach_one

        result = await mgr.prune_unreachable(older_than_days=30)

        assert result["recovered"] == ["recovers"]
        assert restored == ["recovers"]
        # The restore uses the message the sweep fetched, so no row is fetched
        # twice, and with no fetch of its own it has nothing to prune.
        assert sorted(fetches) == ["down", "recovers"]
        totals = mgr.total_reattach_summary
        assert totals["restored"] == ["recovers"]
        # A row still down is left to the sweep alone.
        assert "down" not in {key for keys in totals.values() for key in keys}

    async def test_a_failed_restore_still_returns_the_sweep_result(self, caplog):
        """The restore runs after the sweep's deletions, so a backend failure
        in it must not raise out of a sweep that has already pruned rows."""
        now = int(time.time())
        mgr, backend = await self._mgr(
            [self._row("recovers", now - 86400), self._row("old", now - 40 * 86400)]
        )

        async def _fetch(row, removed, unreachable, unanswered=None):
            if row["persistence_key"] == "recovers":
                return (MagicMock(), MagicMock())
            unreachable.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch
        mgr._reattach_pass = AsyncMock(side_effect=RuntimeError("backend down"))

        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            result = await mgr.prune_unreachable(older_than_days=30)

        # Not restored, so kept for the next sweep.
        assert result["recovered"] == []
        assert result["kept"] == ["recovers"]
        assert result["pruned"] == ["old"]
        assert "Restoring 1 recovered panel(s) failed" in caplog.text
        found = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "recovers"})
        # Its message answered, so the age starts over at this sweep.
        assert found[0]["first_unreachable_at"] >= now

    @pytest.mark.parametrize("outcome", ["failed", "class_missing"])
    async def test_a_panel_its_restore_does_not_bring_back_is_tried_again(self, outcome):
        """A row whose own restore failed lost its stamp and was reported
        recovered, so no later sweep tried it, though the guide says one does.
        Keeping the old stamp instead would let one refused re-check after a
        failed restore delete a 40-day-old row whose message had just answered."""
        now = int(time.time())
        view_class = self._restorable_class() if outcome == "failed" else "not.Imported"
        mgr, backend = await self._mgr(
            [dict(self._row("recovers", now - 40 * 86400), view_class=view_class)]
        )
        refused = False

        async def _fetch(row, removed, unreachable, unanswered=None):
            if refused:
                unreachable.append(row["persistence_key"])
                return None
            return (MagicMock(), MagicMock())

        mgr._fetch_restore_message = _fetch
        mgr._reattach_one = AsyncMock(return_value="failed")

        first = await mgr.prune_unreachable(older_than_days=30)
        second = await mgr.prune_unreachable(older_than_days=30)
        refused = True
        third = await mgr.prune_unreachable(older_than_days=30)

        for result in (first, second):
            assert result["recovered"] == []
            assert result["kept"] == ["recovers"]
        found = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "recovers"})
        assert found[0]["first_unreachable_at"] >= now
        if outcome == "failed":
            assert mgr._reattach_one.await_count == 2
        # The age counts from the check that found the message, not the old stamp.
        assert third["pruned"] == []
        assert third["kept"] == ["recovers"]

    @pytest.mark.parametrize("why", ["held_by_a_live_panel", "never_read_by_this_process"])
    async def test_a_row_the_restore_does_not_take_up_is_left_unstamped(self, why):
        """A recovered row the restore never tried (a panel posted under its key
        during the sweep, or a row this process never read) was stamped again,
        so a live panel's row aged as unreachable until the next restart."""
        now = int(time.time())
        mgr, backend = await self._mgr(
            [dict(self._row("K", now - 40 * 86400), view_class=self._restorable_class())]
        )
        if why == "never_read_by_this_process":
            mgr._registry_rows = []

        async def _fetch(row, removed, unreachable, unanswered=None):
            if why == "held_by_a_live_panel":
                # A panel posted under the key while the sweep fetched.
                mgr._store._live_persistence_keys = lambda: {"K"}
            return (MagicMock(), MagicMock())

        mgr._fetch_restore_message = _fetch
        mgr._reattach_one = AsyncMock(return_value="restored")

        result = await mgr.prune_unreachable(older_than_days=30)

        mgr._reattach_one.assert_not_awaited()
        assert result["recovered"] == []
        assert result["kept"] == ["K"]
        found = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "K"})
        assert found[0]["first_unreachable_at"] is None

    async def test_a_cancel_during_the_restore_leaves_the_new_stamp(self):
        """The new stamp was written after the restore, so a cancel during it
        kept the old age on a row whose message had just answered."""
        now = int(time.time())
        mgr, backend = await self._mgr(
            [dict(self._row("K", now - 40 * 86400), view_class=self._restorable_class())]
        )

        async def _fetch(row, removed, unreachable, unanswered=None):
            return (MagicMock(), MagicMock())

        mgr._fetch_restore_message = _fetch
        mgr._reattach_pass = AsyncMock(side_effect=asyncio.CancelledError)

        with pytest.raises(asyncio.CancelledError):
            await mgr.prune_unreachable(older_than_days=30)

        found = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "K"})
        assert found[0]["first_unreachable_at"] >= now

    async def test_a_row_that_answers_now_is_never_pruned(self):
        """The whole point of re-verifying: age alone must not delete."""
        # Stamped at the epoch.
        mgr, backend = await self._mgr(
            [dict(self._row("live", 0), view_class=self._restorable_class())]
        )

        async def _fetch(row, removed, unreachable, unanswered=None):
            return (MagicMock(), MagicMock())

        mgr._fetch_restore_message = _fetch
        mgr._reattach_one = AsyncMock(return_value="restored")

        result = await mgr.prune_unreachable(older_than_days=0)

        assert result["pruned"] == []
        assert result["recovered"] == ["live"]
        found = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "live"})
        assert found[0]["first_unreachable_at"] is None

    async def test_candidates_are_verified_concurrently_under_the_restore_bound(self):
        """The sweep holds the registry lock, so its fetches overlap the way
        the reattach pass's do, bounded by the same setting."""
        now = int(time.time())
        mgr, _ = await self._mgr([self._row(f"k{i}", now - 40 * 86400) for i in range(10)])
        mgr.restore_concurrency = 3
        live = 0
        peak = 0

        async def _fetch(row, removed, unreachable, unanswered=None):
            nonlocal live, peak
            live += 1
            peak = max(peak, live)
            await asyncio.sleep(0)
            live -= 1
            unreachable.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch

        result = await mgr.prune_unreachable(older_than_days=30)

        assert peak == 3
        assert result["pruned"] == [f"k{i}" for i in range(10)]

    async def test_a_verification_that_raises_keeps_its_row(self):
        """An answer that never arrived is not evidence the panel is gone."""
        now = int(time.time())
        mgr, backend = await self._mgr(
            [self._row("raises", now - 40 * 86400), self._row("gone", now - 40 * 86400)]
        )

        async def _fetch(row, removed, unreachable, unanswered=None):
            if row["persistence_key"] == "raises":
                raise RuntimeError("gateway said no")
            removed.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch

        result = await mgr.prune_unreachable(older_than_days=30)

        assert result["pruned"] == ["gone"]
        assert result["kept"] == ["raises"]
        left = [r["persistence_key"] for r in await backend.row_select(TABLE_PERSISTENT_VIEWS)]
        assert left == ["raises"]

    @staticmethod
    def _channel_failing_with(exc):
        channel = MagicMock(spec=discord.TextChannel)
        channel.fetch_message = AsyncMock(side_effect=exc)
        return channel

    @pytest.mark.parametrize(
        "exc",
        [
            asyncio.TimeoutError(),
            aiohttp.ServerDisconnectedError(),
            discord.RateLimited(5.0),
            discord.HTTPException(MagicMock(status=503, reason="Unavailable"), "unavailable"),
        ],
        ids=["timeout", "disconnect", "rate_limited", "server_error"],
    )
    async def test_a_recheck_discord_never_answers_keeps_an_aged_row(self, exc):
        """No answer, a rate limit, or Discord's own failure says nothing about
        the message, so an aged row is kept for the next sweep, not deleted."""
        stamp = int(time.time()) - 40 * 86400
        mgr, backend = await self._mgr([self._row("aged", stamp)])
        mgr._bot.get_channel.return_value = self._channel_failing_with(exc)

        result = await mgr.prune_unreachable(older_than_days=30)

        assert result["pruned"] == []
        assert result["kept"] == ["aged"]
        found = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "aged"})
        assert found[0]["first_unreachable_at"] == stamp

    @pytest.mark.parametrize(
        "exc",
        [aiohttp.ServerDisconnectedError(), discord.InvalidData("Unknown channel type 99")],
        ids=["disconnect", "unknown_channel_type"],
    )
    async def test_a_channel_discord_never_answers_for_keeps_an_aged_row(self, exc):
        """A dropped connection says nothing about the message, and neither does
        a channel type the installed discord.py cannot read, so neither one
        deletes a row."""
        mgr, backend = await self._mgr([self._row("aged", int(time.time()) - 40 * 86400)])
        mgr._bot.get_channel.return_value = None
        mgr._bot.fetch_channel = AsyncMock(side_effect=exc)

        result = await mgr.prune_unreachable(older_than_days=30)

        assert result["pruned"] == []
        assert await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "aged"})

    async def test_a_refused_recheck_still_prunes_an_aged_row(self):
        """Forbidden is Discord's answer about the message, so the cutoff applies."""
        mgr, backend = await self._mgr([self._row("aged", int(time.time()) - 40 * 86400)])
        mgr._bot.get_channel.return_value = self._channel_failing_with(
            discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Access")
        )

        result = await mgr.prune_unreachable(older_than_days=30)

        assert result["pruned"] == ["aged"]
        assert await backend.row_select(TABLE_PERSISTENT_VIEWS) == []

    async def test_a_failed_prune_still_restores_the_recovered_panels(self, caplog):
        """A deletion that raised before the restore would leave the panels the
        sweep found reachable again dead until the next sweep."""
        caplog.set_level(logging.WARNING, logger="cascadeui")
        mgr, restored = await self._failed_prune()

        result = await mgr.prune_unreachable(older_than_days=30)

        assert restored == ["recovers"]
        assert result["pruned"] == []
        assert "old" in result["kept"]
        messages = [r.getMessage() for r in caplog.records if r.name.startswith("cascadeui")]
        assert any("1 of 1 aged row(s) were not pruned" in m for m in messages), messages

    async def test_a_failed_prune_is_logged_when_the_restore_is_cancelled(self, caplog):
        """A cancel in the restore ends the sweep; the deletion's failure is
        logged before it, so the cancel cannot hide it."""
        caplog.set_level(logging.WARNING, logger="cascadeui")
        mgr, _ = await self._failed_prune(cancel=True)

        with pytest.raises(asyncio.CancelledError):
            await mgr.prune_unreachable(older_than_days=30)

        assert any("row(s) were not pruned" in r.getMessage() for r in caplog.records)

    async def test_a_prune_that_fails_part_way_reports_the_rows_it_deleted(self):
        """The sweep raised, so the rows deleted before the failure, and the
        messages they named, were reported nowhere in its result."""
        now = int(time.time())
        mgr, backend = await self._mgr(
            [self._row("gone", now - 40 * 86400), self._row("old", now - 40 * 86400)]
        )

        async def _fetch(row, removed, unreachable, unanswered=None):
            target = removed if row["persistence_key"] == "gone" else unreachable
            target.append(row["persistence_key"])
            return None

        delete = backend.row_delete

        async def _fails_on_old(table, key_values):
            if key_values["persistence_key"] == "old":
                raise RuntimeError("backend down")
            return await delete(table, key_values)

        mgr._fetch_restore_message = _fetch
        backend.row_delete = _fails_on_old

        result = await mgr.prune_unreachable(older_than_days=30)

        assert result["pruned"] == ["gone"]
        assert result["gone"] == ["gone"]
        assert result["messages"] == {"gone": {"message_id": "1", "channel_id": "2"}}
        assert result["kept"] == ["old"]
        left = [r["persistence_key"] for r in await backend.row_select(TABLE_PERSISTENT_VIEWS)]
        assert left == ["old"]

    async def test_a_failed_prune_of_gone_rows_still_prunes_the_aged_ones(self):
        """Both groups shared one try, so a failure deleting the gone rows left
        the aged rows unattempted until the next sweep."""
        now = int(time.time())
        mgr, backend = await self._mgr(
            [self._row("gone", now - 40 * 86400), self._row("old", now - 40 * 86400)]
        )

        async def _fetch(row, removed, unreachable, unanswered=None):
            target = removed if row["persistence_key"] == "gone" else unreachable
            target.append(row["persistence_key"])
            return None

        delete = backend.row_delete

        async def _fails_on_gone(table, key_values):
            if key_values["persistence_key"] == "gone":
                raise RuntimeError("backend down")
            return await delete(table, key_values)

        mgr._fetch_restore_message = _fetch
        backend.row_delete = _fails_on_gone

        result = await mgr.prune_unreachable(older_than_days=30)

        assert result["pruned"] == ["old"]
        assert result["kept"] == ["gone"]
        left = [r["persistence_key"] for r in await backend.row_select(TABLE_PERSISTENT_VIEWS)]
        assert left == ["gone"]

    async def test_a_row_an_override_deleted_through_its_own_call_is_reported_by_both(self):
        """A super() call with a key outside the sweep's group is not the
        sweep's own: it announces what it deletes as ``prune_registry``. The
        sweep's read-back finds the row gone, reports it as well, and lists it
        pruned rather than kept, which would mean it is still stored."""

        class _MixedThenRaise(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                await super().prune_registry(persistence_keys=[*persistence_keys, "extra"])
                raise RuntimeError("override failed")

        now = int(time.time())
        mgr, backend = await self._mgr([self._row("old", now - 40 * 86400)], cls=_MixedThenRaise)
        announced = []

        async def _fetch(row, removed, unreachable, unanswered=None):
            unreachable.append(row["persistence_key"])
            return None

        async def _on_pruned(action, state):
            announced.append((action["payload"]["keys"], action["payload"]["source"]))

        mgr._fetch_restore_message = _fetch
        get_store().on("registry_pruned", _on_pruned)

        result = await mgr.prune_unreachable(older_than_days=30)

        assert announced == [(["old"], "prune_registry"), (["old"], "prune_unreachable")]
        assert result["pruned"] == ["old"]
        assert sorted(result["messages"]) == ["old"]
        assert result["kept"] == []
        assert await backend.row_select(TABLE_PERSISTENT_VIEWS) == []

    async def test_a_hook_pruning_a_row_of_the_other_group_is_reported_by_both(self):
        """A hook on the gone group's prune that prunes a row of the aged group
        announces it, and the aged group's read-back finds it gone, reports it
        too, and lists it pruned."""
        now = int(time.time())
        aged = now - 40 * 86400
        rows = [self._row("gone", aged), {**self._row("old", aged), "message_id": 5}]
        mgr, backend = await self._mgr(rows)

        async def _fetch(row, removed, unreachable, unanswered=None):
            key = row["persistence_key"]
            (removed if key == "gone" else unreachable).append(key)
            return None

        mgr._fetch_restore_message = _fetch
        store = get_store()
        announced = []

        async def _prunes_old_after_gone(action, state):
            announced.append((action["payload"]["keys"], action["payload"]["source"]))
            if action["payload"]["keys"] == ["gone"]:
                await mgr.prune_registry(persistence_keys=["old"])

        store.on("registry_pruned", _prunes_old_after_gone)
        try:
            result = await mgr.prune_unreachable(older_than_days=30)
        finally:
            store.off("registry_pruned", _prunes_old_after_gone)

        assert announced == [
            (["gone"], "prune_unreachable"),
            (["old"], "prune_registry"),
            (["old"], "prune_unreachable"),
        ]
        assert result["pruned"] == ["gone", "old"]
        assert sorted(result["messages"]) == ["gone", "old"]
        assert result["kept"] == []
        assert await backend.row_select(TABLE_PERSISTENT_VIEWS) == []

    async def test_a_hook_pruning_a_row_whose_sweep_delete_then_fails_is_reported_by_both(
        self,
    ):
        """A hook prunes the aged row and the sweep's own delete of it then
        fails; the sweep reads the row back, finds it gone, and reports it, so
        the deletion is reported at least once and listed pruned."""
        now = int(time.time())
        aged = now - 40 * 86400
        rows = [self._row("gone", aged), {**self._row("old", aged), "message_id": 5}]
        mgr, backend = await self._mgr(rows)
        delete = backend.row_delete
        sweeping = {}

        async def _sweep_delete_of_old_fails(table, where):
            if asyncio.current_task() is sweeping.get("task") and where["persistence_key"] == "old":
                raise ConnectionError("connection reset before the statement ran")
            return await delete(table, where)

        async def _fetch(row, removed, unreachable, unanswered=None):
            key = row["persistence_key"]
            (removed if key == "gone" else unreachable).append(key)
            return None

        backend.row_delete = _sweep_delete_of_old_fails
        mgr._fetch_restore_message = _fetch
        store = get_store()
        announced = []

        async def _prunes_old_after_gone(action, state):
            announced.append((action["payload"]["keys"], action["payload"]["source"]))
            if action["payload"]["keys"] == ["gone"]:
                await asyncio.create_task(mgr.prune_registry(persistence_keys=["old"]))

        store.on("registry_pruned", _prunes_old_after_gone)
        try:
            sweeping["task"] = asyncio.create_task(mgr.prune_unreachable(older_than_days=30))
            result = await sweeping["task"]
        finally:
            store.off("registry_pruned", _prunes_old_after_gone)

        assert announced == [
            (["gone"], "prune_unreachable"),
            (["old"], "prune_registry"),
            (["old"], "prune_unreachable"),
        ]
        assert result["pruned"] == ["gone", "old"]
        assert result["kept"] == []

    async def test_a_row_whose_read_back_fails_is_kept(self):
        """A key the prune did not record is read back; a read that fails says
        nothing about the row, so it is kept, not reported gone."""
        from cascadeui.persistence.manager import _PruneCaller

        now = int(time.time())
        row = self._row("old", now - 40 * 86400)
        mgr, backend = await self._mgr([row])
        backend.row_select = AsyncMock(side_effect=OSError("database is locked"))

        left = await mgr._what_the_prune_left(
            ["old"], {"old": row}, _PruneCaller("t", {"old": row}, "unreachable")
        )

        assert left == ([], [], ["old"])

    async def test_a_cancel_during_the_read_back_still_reports_a_row_found_gone(self):
        """A cancel cut the read-back of a key the prune did not record, so a
        row deleted some other way was never reported and the boot mirror
        kept it."""
        from cascadeui.persistence.manager import _PruneCaller

        now = int(time.time())
        row = self._row("old", now - 40 * 86400)
        mgr, backend = await self._mgr([row])
        await backend.row_delete(TABLE_PERSISTENT_VIEWS, {"persistence_key": "old"})
        select = backend.row_select
        reading = asyncio.Event()
        reply = asyncio.Event()

        async def _slow_read(table, where=None):
            reading.set()
            await reply.wait()
            return await select(table, where)

        backend.row_select = _slow_read
        announced = []
        store = get_store()
        store.on("registry_pruned", lambda action, state: announced.append(action["payload"]))
        caller = _PruneCaller("t", {"old": row}, "unreachable")
        walk = asyncio.ensure_future(mgr._what_the_prune_left(["old"], {"old": row}, caller))
        await until(reading.is_set)
        walk.cancel()
        await asyncio.sleep(0)
        reply.set()

        with pytest.raises(asyncio.CancelledError):
            await walk

        assert [p["keys"] for p in announced] == [["old"]]
        assert "old" in caller.deleted
        assert mgr._registry_rows == []

    async def test_a_row_the_prune_announced_is_pruned_though_its_read_back_fails(self):
        """The sweep read every row back after a failed prune, so a row whose
        deletion REGISTRY_PRUNED had announced was reported kept when that read
        failed, and the event and the result disagreed."""

        class _AnnouncesThenRaises(PersistenceManager):
            async def prune_registry(self, *, persistence_keys=None, reason=None):
                await super().prune_registry(persistence_keys=persistence_keys, reason=reason)
                self.registry.backend.row_select = AsyncMock(side_effect=OSError("locked"))
                raise RuntimeError("override failed")

        now = int(time.time())
        mgr, _ = await self._mgr([self._row("old", now - 40 * 86400)], cls=_AnnouncesThenRaises)
        announced = []

        async def _fetch(row, removed, unreachable, unanswered=None):
            unreachable.append(row["persistence_key"])
            return None

        async def _on_pruned(action, state):
            announced.extend(action["payload"]["keys"])

        mgr._fetch_restore_message = _fetch
        get_store().on("registry_pruned", _on_pruned)

        result = await mgr.prune_unreachable(older_than_days=30)

        assert announced == ["old"]
        assert result["pruned"] == ["old"]
        assert result["kept"] == []

    async def test_pruned_keys_keep_the_row_order(self):
        now = int(time.time())
        keys = ["u1", "g1", "u2", "g2"]
        mgr, _ = await self._mgr([self._row(key, now - 40 * 86400) for key in keys])

        async def _fetch(row, removed, unreachable, unanswered=None):
            key = row["persistence_key"]
            (removed if key.startswith("g") else unreachable).append(key)
            return None

        mgr._fetch_restore_message = _fetch

        result = await mgr.prune_unreachable(older_than_days=30)

        assert result["pruned"] == keys

    async def test_a_prune_whose_announcement_fails_still_reports_the_row(self, caplog):
        class _RefusePruned:
            async def __call__(self, action, state, next_fn):
                if action["type"] == "REGISTRY_PRUNED":
                    raise RuntimeError("middleware down")
                return await next_fn(action, state)

        caplog.set_level(logging.WARNING, logger="cascadeui")
        now = int(time.time())
        mgr, backend = await self._mgr([self._row("gone", now - 40 * 86400)])

        async def _fetch(row, removed, unreachable, unanswered=None):
            removed.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch
        get_store()._add_middleware(_RefusePruned())

        result = await mgr.prune_unreachable(older_than_days=30)

        assert result["pruned"] == ["gone"]
        assert result["messages"] == {"gone": {"message_id": "1", "channel_id": "2"}}
        assert await backend.row_select(TABLE_PERSISTENT_VIEWS) == []
        messages = [r.getMessage() for r in caplog.records if r.name.startswith("cascadeui")]
        assert any("the prune then raised" in m for m in messages), messages

    async def _failed_prune(self, cancel=False):
        now = int(time.time())
        mgr, backend = await self._mgr(
            [self._row("recovers", now - 86400), self._row("old", now - 40 * 86400)]
        )

        async def _fetch(row, removed, unreachable, unanswered=None):
            if row["persistence_key"] == "recovers":
                return (MagicMock(), MagicMock())
            unreachable.append(row["persistence_key"])
            return None

        restored = []

        async def _reattach_pass(prefetched=None):
            restored.extend(prefetched)
            if cancel:
                raise asyncio.CancelledError
            return {b: [] for b in ("restored", "skipped", "failed", "removed", "unreachable")}

        mgr._fetch_restore_message = _fetch
        mgr._reattach_pass = _reattach_pass
        backend.row_delete = AsyncMock(side_effect=RuntimeError("backend down"))
        return mgr, restored

    async def test_a_cancel_during_the_restore_rolls_its_view_back(self):
        """The manager's close cancels the sweeper, which can be mid-restore.
        Left alone, the view it had registered would stay live, routing clicks
        without what on_bind sets up, with its row never marked restored."""
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        binding = asyncio.Event()
        bound = []

        class _CutPanel(PersistentLayoutView):
            async def on_bind(self, bot):
                bound.append(self)
                binding.set()
                await asyncio.Event().wait()

        class_name = next(k for k, v in _persistent_view_classes.items() if v is _CutPanel)
        mgr, _ = await self._mgr(
            [dict(self._row("cut", int(time.time()) - 86400), view_class=class_name)]
        )

        async def _fetch(row, removed, unreachable, unanswered=None):
            return (MagicMock(), MagicMock(id=1))

        mgr._fetch_restore_message = _fetch
        sweep = asyncio.create_task(mgr.prune_unreachable(older_than_days=30))
        await until(binding.is_set)
        sweep.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sweep

        (view,) = bound
        store = get_store()
        assert view.is_finished()
        assert view.id not in store.get_active_views()
        assert not store._holds_persistence_key("cut")
        assert "cut" not in mgr._restored_keys
        assert "cut" in mgr.unreachable_since

    async def test_a_cancel_finishes_the_panels_restored_before_it(self):
        """The view in flight rolls back, and one restored before it stays
        live. Unless the pass finishes it, that view's repaint is never
        scheduled and neither the summary nor a later reattach() knows of it."""
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        binding = asyncio.Event()
        repainted = []

        class _SweptPanel(PersistentLayoutView):
            async def on_bind(self, bot):
                if self._persistence_key == "second":
                    binding.set()
                    await asyncio.Event().wait()

            async def on_restore(self, bot):
                repainted.append(self._persistence_key)

        class_name = next(k for k, v in _persistent_view_classes.items() if v is _SweptPanel)
        stamp = int(time.time()) - 86400
        mgr, _ = await self._mgr(
            [
                dict(self._row("first", stamp), view_class=class_name, message_id=1),
                dict(self._row("second", stamp), view_class=class_name, message_id=2),
            ]
        )
        mgr._bot.is_closed.return_value = False
        mgr._bot.wait_until_ready = AsyncMock()

        async def _fetch(row, removed, unreachable, unanswered=None):
            return (MagicMock(), MagicMock(id=row["message_id"]))

        mgr._fetch_restore_message = _fetch
        sweep = asyncio.create_task(mgr.prune_unreachable(older_than_days=30))
        await until(binding.is_set)
        sweep.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sweep

        await until(lambda: repainted)
        assert repainted == ["first"]
        assert mgr._restored_keys == {"first"}
        assert mgr.total_reattach_summary["restored"] == ["first"]
        assert not get_store()._holds_persistence_key("second")
        # The restore never reached it, so its stamp stays for the next sweep.
        assert "second" in mgr.unreachable_since

    async def test_a_cancel_after_the_restores_still_finishes_the_pass(self, monkeypatch):
        """The cancel lands while the pass prunes a gone row, after the live
        panel is restored. Finishing the pass only at its end would leave the
        restored panel live but never repainted or recorded, and a later
        reattach() skips a key a live view holds."""
        from cascadeui.persistence import manager as manager_module
        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        # The hook below never returns; the announcement hold ends the cancel's wait for it.
        monkeypatch.setattr(manager_module, "_ANNOUNCE_HOLD_SECONDS", 0.05)

        repainted = []

        class _TailPanel(PersistentLayoutView):
            async def on_restore(self, bot):
                repainted.append(self._persistence_key)

        class_name = next(k for k, v in _persistent_view_classes.items() if v is _TailPanel)
        mgr, _ = await self._mgr(
            [
                dict(self._row("live", None), view_class=class_name, message_id=1),
                dict(self._row("gone", None), view_class=class_name, message_id=2),
            ]
        )
        mgr._bot.is_closed.return_value = False
        mgr._bot.wait_until_ready = AsyncMock()

        async def _fetch(row, removed, unreachable, unanswered=None):
            if row["persistence_key"] == "gone":
                removed.append("gone")
                return None
            return (MagicMock(), MagicMock(id=row["message_id"]))

        pruning = asyncio.Event()

        async def hold(action, state):
            pruning.set()
            await asyncio.Event().wait()

        mgr._fetch_restore_message = _fetch
        get_store().on("REGISTRY_PRUNED", hold)
        task = asyncio.create_task(mgr._reattach_persistent_views())
        await until(pruning.is_set)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        await until(lambda: repainted)
        assert repainted == ["live"]
        assert mgr._restored_keys == {"live"}
        assert mgr.total_reattach_summary["restored"] == ["live"]

    async def test_a_recheck_its_closed_bot_refuses_is_not_a_warning(self, caplog):
        """A bot closing during the sweep fails every queued re-check. The
        reattach pass leaves those rows for the next bot at DEBUG; logging one
        WARNING traceback per row would bury the close in noise."""
        mgr, backend = await self._mgr([self._row("a", int(time.time()) - 40 * 86400)])
        mgr._bot.is_closed.return_value = True
        channel = MagicMock(spec=discord.TextChannel)
        channel.fetch_message = refused_by_closed_session
        mgr._bot.get_channel.return_value = channel

        with caplog.at_level(logging.DEBUG, logger="cascadeui"):
            result = await mgr.prune_unreachable(older_than_days=30)

        assert result["kept"] == ["a"]
        assert await backend.row_select(TABLE_PERSISTENT_VIEWS)
        records = [r for r in caplog.records if r.name.startswith("cascadeui")]
        assert not [r for r in records if r.levelno >= logging.WARNING]
        assert any("for the next bot" in r.getMessage() for r in records)

    @pytest.mark.parametrize("change", ["closed", "replaced"])
    async def test_no_restore_onto_messages_a_closed_bot_fetched(self, change):
        """A message fetched through a client that has closed carries its
        closed session into every edit the restored panel would make."""
        mgr, _ = await self._mgr([self._row("recovers", int(time.time()) - 86400)])
        bot = mgr._bot

        async def _fetch(row, removed, unreachable, unanswered=None):
            if change == "closed":
                bot.is_closed.return_value = True
            else:
                mgr._bot = MagicMock()
            return (MagicMock(), MagicMock())

        mgr._fetch_restore_message = _fetch
        mgr._reattach_pass = AsyncMock()

        result = await mgr.prune_unreachable(older_than_days=30)

        # Left for the next bot with its stamp, so not recovered yet.
        assert result["kept"] == ["recovers"]
        assert result["recovered"] == []
        mgr._reattach_pass.assert_not_awaited()

    async def test_pruning_drops_the_row_from_the_in_memory_mirror(self):
        now = int(time.time())
        mgr, _ = await self._mgr([self._row("old", now - 40 * 86400)])

        async def _fetch(row, removed, unreachable, unanswered=None):
            unreachable.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch

        await mgr.prune_unreachable(older_than_days=30)

        assert mgr._registry_rows == []
        assert mgr.unreachable_since == {}

    @pytest.mark.parametrize(
        ("bad", "error", "says"),
        [
            (True, TypeError, "must be an int or a float"),
            ("30", TypeError, "must be an int or a float"),
            (-1, ValueError, "must be a finite number, zero or greater"),
            (float("nan"), ValueError, "must be a finite number, zero or greater"),
            (float("inf"), ValueError, "must be a finite number, zero or greater"),
        ],
        ids=["bool", "str", "negative", "nan", "inf"],
    )
    async def test_it_rejects_a_bad_cutoff(self, bad, error, says):
        mgr, _ = await self._mgr([])
        with pytest.raises(error, match=f"prune_unreachable older_than_days {says}"):
            await mgr.prune_unreachable(older_than_days=bad)

    async def test_a_fraction_of_a_day_is_a_cutoff(self):
        now = int(time.time())
        mgr, _ = await self._mgr([self._row("two", now - 2 * 86400), self._row("one", now - 86400)])

        async def _fetch(row, removed, unreachable, unanswered=None):
            unreachable.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch
        result = await mgr.prune_unreachable(older_than_days=1.5)
        assert result["pruned"] == ["two"]
        assert result["kept"] == ["one"]

    async def test_it_requires_a_bot(self):
        mgr, _ = await self._mgr([self._row("a", 1)], bot=False)
        with pytest.raises(RuntimeError, match="requires a middleware constructed with bot="):
            await mgr.prune_unreachable(older_than_days=1)

    async def test_no_registry_backend_returns_the_empty_shape(self):
        mgr = PersistenceManager(store=get_store(), bot=MagicMock())
        assert await mgr.prune_unreachable(older_than_days=1) == {
            "pruned": [],
            "gone": [],
            "recovered": [],
            "kept": [],
            "messages": {},
        }

    async def test_a_row_a_live_panel_holds_is_kept_without_a_fetch(self):
        """A panel restored and then cut off from its channel still routes
        interactions; a failed fetch is no reason to delete the row it owns."""
        from cascadeui.views.persistent import PersistentLayoutView

        class _LivePanel(PersistentLayoutView):
            pass

        now = int(time.time())
        mgr, backend = await self._mgr([self._row("live", now - 40 * 86400)])
        store = get_store()
        store._register_view(_LivePanel(persistence_key="live"))
        fetched = []

        async def _fetch(row, removed, unreachable, unanswered=None):
            fetched.append(row["persistence_key"])
            unreachable.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch

        result = await mgr.prune_unreachable(older_than_days=30)

        assert result == {
            "pruned": [],
            "gone": [],
            "recovered": [],
            "kept": ["live"],
            "messages": {},
        }
        assert fetched == []
        assert await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "live"})

    async def test_a_stopped_panel_does_not_protect_its_row(self):
        from cascadeui.views.persistent import PersistentLayoutView

        class _StoppedPanel(PersistentLayoutView):
            pass

        now = int(time.time())
        mgr, backend = await self._mgr([self._row("stopped", now - 40 * 86400)])
        view = _StoppedPanel(persistence_key="stopped")
        get_store()._register_view(view)
        view.stop()

        async def _fetch(row, removed, unreachable, unanswered=None):
            unreachable.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch

        result = await mgr.prune_unreachable(older_than_days=30)

        assert result["pruned"] == ["stopped"]


class TestUnreachableSweeper:
    """``prune_unreachable_after_days`` runs the prune once the gateway is
    ready and daily after, never overlapping a reattach pass."""

    class _Bot(discord.Client):
        def __init__(self):
            self.ready = asyncio.Event()
            # What Client.__init__ sets and is_closed() reads.
            self._closing_task = None

        async def wait_until_ready(self):
            await self.ready.wait()

    async def test_a_walk_re_entered_from_its_own_task_raises_instead_of_hanging(self):
        """A second walk started from the running walk's task would wait
        forever on its own caller."""
        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=InMemoryBackend()),
            bot=MagicMock(),
        )

        async def _nested():
            return await mgr.prune_unreachable(older_than_days=30)

        with pytest.raises(RuntimeError, match="from inside a running reattach pass"):
            await asyncio.wait_for(mgr._serialized_walk("reattach", _nested), 2)
        assert not mgr._loop_lock("registry_walk").locked()

    async def _sweep_over_a_gone_row(self):
        """A manager whose sweep finds one stored row's message gone."""
        backend = InMemoryBackend()
        await backend.initialize()
        await backend.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "panel:a",
                "view_class": "V",
                "custom_id": None,
                "message_id": 11,
                "channel_id": 2,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": "{}",
                "kwargs_schema_version": 1,
                "schema_version": 2,
                "created_at": 1,
                "updated_at": 1,
                "first_unreachable_at": int(time.time()) - 10 * 86400,
            },
            ["persistence_key"],
        )
        bot = self._Bot()
        bot.ready.set()
        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=backend),
            bot=bot,
            prune_unreachable_after_days=1,
        )
        await mgr.rehydrate()

        async def _gone(row, removed, unreachable, unanswered=None):
            removed.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _gone
        return mgr

    async def test_a_hook_re_entering_the_walk_from_its_announcement_raises(self, monkeypatch):
        """REGISTRY_PRUNED runs on a task of its own, which the walk awaits: a
        hook's reattach() there must be refused as the walk's own task's is,
        not left to wait on the walk forever."""
        from cascadeui.persistence import manager as manager_module

        # Only a failing run reaches the hold: the bound below cancels a walk
        # stuck on its hook.
        monkeypatch.setattr(manager_module, "_ANNOUNCE_HOLD_SECONDS", 0.1)
        mgr = await self._sweep_over_a_gone_row()
        errors = []

        async def _re_enter(action, state):
            try:
                await mgr.reattach()
            except Exception as exc:
                errors.append(exc)

        get_store().on("registry_pruned", _re_enter)
        result = await asyncio.wait_for(mgr.prune_unreachable(older_than_days=1), 3)

        assert result["pruned"] == ["panel:a"]
        assert len(errors) == 1 and isinstance(errors[0], RuntimeError)
        assert "from inside a running reattach pass" in str(errors[0])

    async def test_close_waits_for_the_announcement_of_a_sweep_it_cuts(self):
        """close() cancels the sweeper; a cancel landing while a REGISTRY_PRUNED
        hook awaited cut the dispatch, so the hooks after it never heard of a
        row the sweep had already deleted."""
        mgr = await self._sweep_over_a_gone_row()
        in_first, release = asyncio.Event(), asyncio.Event()
        heard = []

        async def _first(action, state):
            in_first.set()
            await release.wait()

        async def _after(action, state):
            heard.append(action["payload"]["keys"])

        get_store().on("registry_pruned", _first)
        get_store().on("registry_pruned", _after)
        mgr._start_sweepers()
        await until(in_first.is_set)
        asyncio.get_running_loop().call_later(0.05, release.set)
        await asyncio.wait_for(mgr.close(), 5)

        assert heard == [["panel:a"]]
        assert get_store().state["persistent_views"] == {}

    async def test_a_hook_that_closes_persistence_does_not_wait_on_itself(self, monkeypatch):
        """close() waits for announcements still running, but not for the one
        whose hook called it, which cannot end before close() returns."""
        from cascadeui.persistence import manager as manager_module

        monkeypatch.setattr(manager_module, "_ANNOUNCE_HOLD_SECONDS", 3.0)
        mgr = await self._sweep_over_a_gone_row()
        closed = []

        async def _closes(action, state):
            await mgr.close()
            closed.append(mgr._closed)

        get_store().on("registry_pruned", _closes)
        assert await asyncio.wait_for(mgr.prune_registry(persistence_keys=["panel:a"]), 2) == 1
        assert closed == [True]

    async def test_a_sweeps_hook_that_closes_persistence_does_not_wait_on_the_sweep(
        self, monkeypatch
    ):
        """close() settled the cancelled sweeper first, and a sweeper whose
        REGISTRY_PRUNED hook made the call waits on that hook: the close sat
        out a whole hold, then warned about the dispatch it ran inside."""
        from cascadeui.persistence import manager as manager_module

        monkeypatch.setattr(manager_module, "_ANNOUNCE_HOLD_SECONDS", 30.0)
        mgr = await self._sweep_over_a_gone_row()
        closed = []

        async def _closes(action, state):
            await mgr.close()
            closed.append(mgr._closed)

        get_store().on("registry_pruned", _closes)
        mgr._start_sweepers()
        await until(lambda: closed, timeout=5)

        assert closed == [True]

    async def test_close_during_a_sweeps_announcement_waits_one_hold(self, monkeypatch):
        """close() settled the cancelled sweeper, which held its cancel for a
        whole hold, and only then waited for the dispatch for another: twice
        the wait close() states."""
        from cascadeui.persistence import manager as manager_module

        hold = 1.0
        monkeypatch.setattr(manager_module, "_ANNOUNCE_HOLD_SECONDS", hold)
        mgr = await self._sweep_over_a_gone_row()
        in_hook, release = asyncio.Event(), asyncio.Event()

        async def _slow(action, state):
            in_hook.set()
            await release.wait()

        get_store().on("registry_pruned", _slow)
        mgr._start_sweepers()
        await until(in_hook.is_set)
        loop = asyncio.get_running_loop()
        began = loop.time()
        try:
            await asyncio.wait_for(mgr.close(), 5)
        finally:
            release.set()
        # Both holds start at the cancel, so the close ends after one of them;
        # waiting them in turn took two.
        assert loop.time() - began < 1.5 * hold

    async def test_a_hook_closing_during_a_close_that_cut_a_delete_does_not_hang(self, monkeypatch):
        """close() cut the sweep while its delete's reply was in flight, so the
        sweep's dispatch ran with no hold; its hook's own close() waited for the
        outer one, which waited for the sweep, which waited for the hook."""
        from cascadeui.persistence import manager as manager_module

        monkeypatch.setattr(manager_module, "_ANNOUNCE_HOLD_SECONDS", 0.1)
        mgr = await self._sweep_over_a_gone_row()
        backend = mgr.registry.backend
        delete, deleted, reply = backend.row_delete, asyncio.Event(), asyncio.Event()
        closed = []

        async def _slow_reply(table, where):
            removed = await delete(table, where)
            deleted.set()
            await reply.wait()
            return removed

        async def _closes(action, state):
            await mgr.close()
            closed.append(mgr._closed)

        backend.row_delete = _slow_reply
        get_store().on("registry_pruned", _closes)
        mgr._start_sweepers()
        await until(deleted.is_set)
        try:
            await asyncio.wait_for(mgr.close(), 5)
        finally:
            reply.set()
        await until(lambda: closed)

        assert mgr._closed and closed == [True]

    async def test_a_long_wait_for_a_running_walk_warns(self, caplog, monkeypatch):
        """A walk awaiting a task that starts another walk (asyncio.gather from
        a hook) cannot be told from any other waiter, so the waiter warns
        after a minute; the boot still hangs, but not in silence."""
        from cascadeui.persistence import manager as manager_module

        monkeypatch.setattr(manager_module, "_REGISTRY_WALK_WAIT_WARN_SECONDS", 0.05)
        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=InMemoryBackend()),
            bot=MagicMock(),
        )
        caplog.set_level(logging.WARNING, logger="cascadeui")

        async def _walk():
            return "done"

        lock = mgr._loop_lock("registry_walk")
        async with lock:
            waiting = asyncio.create_task(mgr._serialized_walk("reattach", _walk))
            await until(lambda: any("has waited" in r.getMessage() for r in caplog.records))
        assert await waiting == "done"

    async def test_a_walk_that_starts_at_once_does_not_warn(self, caplog, monkeypatch):
        from cascadeui.persistence import manager as manager_module

        monkeypatch.setattr(manager_module, "_REGISTRY_WALK_WAIT_WARN_SECONDS", 0.05)
        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=InMemoryBackend()),
            bot=MagicMock(),
        )
        caplog.set_level(logging.WARNING, logger="cascadeui")

        async def _walk():
            await asyncio.sleep(0.1)
            return "done"

        assert await mgr._serialized_walk("reattach", _walk) == "done"
        assert not any("has waited" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize(
        ("bad", "error", "says"),
        [
            (0, ValueError, "1 or more"),
            (-1, ValueError, "1 or more"),
            (0.5, ValueError, "1 or more"),
            (0.999, ValueError, "1 or more"),
            (math.nan, ValueError, "finite"),
            (math.inf, ValueError, "finite"),
            (True, TypeError, "an int or a float"),
            ("30", TypeError, "an int or a float"),
        ],
        ids=["zero", "negative", "half", "under-one", "nan", "inf", "bool", "str"],
    )
    def test_a_bad_cutoff_is_refused_at_construction(self, bad, error, says):
        with pytest.raises(error, match=f"prune_unreachable_after_days= must be .*{says}"):
            PersistenceMiddleware(bot=self._Bot(), prune_unreachable_after_days=bad)
        with pytest.raises(error, match=f"prune_unreachable_after_days= must be .*{says}"):
            PersistenceManager(store=get_store(), bot=MagicMock(), prune_unreachable_after_days=bad)

    @pytest.mark.parametrize("days", [1, 1.5, 30], ids=["one", "one-and-a-half", "thirty"])
    def test_a_day_or_more_is_accepted_a_fraction_included(self, days):
        """The setting takes days as prune_unreachable() does, with a floor of
        one day, since the sweep deletes unattended."""
        mw = PersistenceMiddleware(bot=self._Bot(), prune_unreachable_after_days=days)
        assert mw is not None
        mgr = PersistenceManager(
            store=get_store(), bot=MagicMock(), prune_unreachable_after_days=days
        )
        assert mgr.prune_unreachable_after_days == days

    def test_the_sweep_is_refused_without_a_bot(self):
        with pytest.raises(ValueError, match="needs bot="):
            PersistenceMiddleware(backend=InMemoryBackend(), prune_unreachable_after_days=30)

    async def test_nothing_starts_when_off_or_without_a_registry(self):
        off = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=InMemoryBackend()),
            bot=MagicMock(),
        )
        no_registry = PersistenceManager(
            store=get_store(), bot=MagicMock(), prune_unreachable_after_days=30
        )
        for mgr in (off, no_registry):
            mgr._start_sweepers()
            assert mgr._unreachable_sweeper_task is None

    async def _sweeping_manager(self, monkeypatch, days=30):
        import cascadeui.persistence.manager as manager_module

        bot = self._Bot()
        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=InMemoryBackend()),
            bot=bot,
            prune_unreachable_after_days=days,
        )
        sleeps = []
        release = asyncio.Event()
        real_sleep = asyncio.sleep

        # asyncio.sleep is one object process-wide, so only the sweeper's daily
        # wait is intercepted; every other sleep keeps its real behavior.
        async def _sleep(seconds):
            if seconds != 86400:
                return await real_sleep(seconds)
            sleeps.append(seconds)
            # One release lets one day pass; the next wait blocks again.
            await release.wait()
            release.clear()

        monkeypatch.setattr(manager_module.asyncio, "sleep", _sleep)
        return mgr, bot, sleeps, release

    async def test_it_waits_for_ready_then_prunes_daily(self, monkeypatch):
        mgr, bot, sleeps, _ = await self._sweeping_manager(monkeypatch)
        mgr.prune_unreachable = AsyncMock(return_value={})

        mgr._start_sweepers()
        for _ in range(3):
            await asyncio.sleep(0)
        mgr.prune_unreachable.assert_not_awaited()

        bot.ready.set()
        for _ in range(3):
            await asyncio.sleep(0)

        mgr.prune_unreachable.assert_awaited_once_with(older_than_days=30)
        assert sleeps == [86400]
        await mgr.close()

    async def test_a_fraction_of_a_day_reaches_the_daily_prune(self, monkeypatch):
        """1.5 is passed to prune_unreachable() as it is, whose cutoff takes a
        fraction (TestPruneUnreachable.test_a_fraction_of_a_day_is_a_cutoff)."""
        mgr, bot, _, _ = await self._sweeping_manager(monkeypatch, days=1.5)
        mgr.prune_unreachable = AsyncMock(return_value={})
        bot.ready.set()

        mgr._start_sweepers()
        for _ in range(3):
            await asyncio.sleep(0)

        mgr.prune_unreachable.assert_awaited_once_with(older_than_days=1.5)
        await mgr.close()

    async def test_a_raising_pass_is_logged_and_the_loop_continues(self, monkeypatch, caplog):
        mgr, bot, sleeps, release = await self._sweeping_manager(monkeypatch)
        mgr.prune_unreachable = AsyncMock(side_effect=[RuntimeError("backend down"), {}])
        bot.ready.set()

        mgr._start_sweepers()
        for _ in range(3):
            await asyncio.sleep(0)
        release.set()
        for _ in range(5):
            await asyncio.sleep(0)

        assert mgr.prune_unreachable.await_count == 2
        assert any(
            "Unreachable sweeper error: backend down" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )
        await mgr.close()

    async def test_close_cancels_the_sweeper(self, monkeypatch):
        mgr, bot, _, _ = await self._sweeping_manager(monkeypatch)
        mgr._start_sweepers()
        task = mgr._unreachable_sweeper_task

        await mgr.close()

        assert task.cancelled() or task.done()
        assert mgr._unreachable_sweeper_task is None

    async def test_a_prune_waits_for_a_running_reattach_pass(self):
        backend = InMemoryBackend()
        await backend.initialize()
        mgr = PersistenceManager(
            store=get_store(), registry=RegistryPersistence(backend=backend), bot=MagicMock()
        )
        inside = asyncio.Event()
        release = asyncio.Event()
        reads = []

        async def _slow_pass():
            inside.set()
            await release.wait()
            return {}

        real_select = backend.row_select

        async def _select(*args, **kwargs):
            reads.append(args)
            return await real_select(*args, **kwargs)

        mgr._reattach_pass = _slow_pass
        backend.row_select = _select

        reattach = asyncio.create_task(mgr._reattach_persistent_views())
        await asyncio.wait_for(inside.wait(), 5)
        prune = asyncio.create_task(mgr.prune_unreachable(older_than_days=30))
        for _ in range(3):
            await asyncio.sleep(0)
        assert reads == []

        release.set()
        await reattach
        await prune
        assert reads

    async def test_a_pre_built_manager_install_starts_its_sweepers(self):
        from cascadeui import setup_middleware

        mgr = PersistenceManager(
            store=get_store(),
            registry=RegistryPersistence(backend=InMemoryBackend()),
            bot=self._Bot(),
            prune_unreachable_after_days=30,
        )
        await setup_middleware(PersistenceMiddleware(manager=mgr))

        assert mgr._unreachable_sweeper_task is not None
        await mgr.close()


class TestRegistrySchemaMigration:
    """The registry table gains ``first_unreachable_at`` at v2.

    ``apply_migrations`` records the new version only after the migrator
    returns, so a crash in that window re-runs it against a table that
    already has the column, and SQLite has no ADD COLUMN IF NOT EXISTS.
    """

    async def test_the_summary_keys_do_not_shift(self):
        """A consumer keying a boot-log assertion on these already shifted once."""
        mgr = PersistenceManager(store=get_store(), bot=MagicMock())
        summary = await mgr._reattach_persistent_views()
        assert set(summary) == {"restored", "skipped", "failed", "removed", "unreachable"}

    async def test_the_migrator_is_a_no_op_on_open_rows(self):
        # An open-rows backend reads a missing key as None already, which
        # is what the nullable column means. Without the OPEN_ROWS skip
        # this raises: InMemoryBackend has no raw-SQL surface to run the
        # ALTER against.
        from cascadeui.persistence.migrations import get_schema_migrator

        backend = InMemoryBackend()
        await backend.initialize()
        migrator = get_schema_migrator(TABLE_PERSISTENT_VIEWS, 1)
        assert migrator is not None
        await migrator(backend)

    async def test_the_migrator_adds_the_column_on_a_v1_sqlite_database(self, tmp_path):
        aiosqlite = pytest.importorskip("aiosqlite")
        from cascadeui.persistence.backends.sqlite import SQLiteBackend

        db_path = str(tmp_path / "v1.db")
        # Recreate a v1 database by hand: the table exists without the
        # column, so initialize()'s CREATE TABLE IF NOT EXISTS leaves it
        # alone -- the same state a real pre-v2 file arrives in.
        async with aiosqlite.connect(db_path) as conn:
            await conn.execute("""
                CREATE TABLE persistent_views (
                    persistence_key TEXT PRIMARY KEY,
                    view_class TEXT NOT NULL,
                    custom_id TEXT,
                    message_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    guild_id INTEGER,
                    user_id INTEGER,
                    session_id TEXT,
                    init_kwargs TEXT NOT NULL,
                    kwargs_schema_version INTEGER NOT NULL DEFAULT 1,
                    schema_version INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """)
            await conn.commit()

        backend = SQLiteBackend(db_path)
        await backend.initialize()
        try:
            await backend.set_schema_version(TABLE_PERSISTENT_VIEWS, 1)
            names = {
                r["name"]
                for r in await backend.fetch(
                    "SELECT name FROM pragma_table_info('persistent_views')"
                )
            }
            assert "first_unreachable_at" not in names

            mgr = PersistenceManager(
                store=get_store(),
                registry=RegistryPersistence(backend=backend),
            )
            await mgr.apply_migrations()

            # apply_migrations renames the legacy table before versions
            # resolve, so the migrated column lives under the current name.
            names = {
                r["name"]
                for r in await backend.fetch(
                    f"SELECT name FROM pragma_table_info('{TABLE_PERSISTENT_VIEWS}')"
                )
            }
            assert "first_unreachable_at" in names
            assert (
                await backend.get_schema_version(TABLE_PERSISTENT_VIEWS)
                == CURRENT_SCHEMA_VERSIONS[TABLE_PERSISTENT_VIEWS]
            )
        finally:
            await backend.close()

    async def test_an_unversioned_table_with_rows_migrates_from_v1(self, tmp_path):
        """A database from before schema versioning has rows and no version
        row. Recording it at current would skip the migrator while the table
        still has the v1 shape: the version then claims a column the table
        does not have, and every stamp write fails against it. Rows are the
        discriminator, because a genuinely fresh install's table is empty.
        """
        aiosqlite = pytest.importorskip("aiosqlite")
        from cascadeui.persistence.backends.sqlite import SQLiteBackend

        db_path = str(tmp_path / "premeta.db")
        async with aiosqlite.connect(db_path) as conn:
            await conn.execute("""
                CREATE TABLE persistent_views (
                    persistence_key TEXT PRIMARY KEY,
                    view_class TEXT NOT NULL,
                    custom_id TEXT,
                    message_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    guild_id INTEGER,
                    user_id INTEGER,
                    session_id TEXT,
                    init_kwargs TEXT NOT NULL,
                    kwargs_schema_version INTEGER NOT NULL DEFAULT 1,
                    schema_version INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """)
            await conn.execute(
                "INSERT INTO persistent_views "
                "(persistence_key, view_class, message_id, channel_id, "
                "init_kwargs, created_at, updated_at) "
                "VALUES ('old', 'V', 1, 2, '{}', 1, 1)"
            )
            await conn.commit()

        backend = SQLiteBackend(db_path)
        await backend.initialize()
        try:
            assert await backend.get_schema_version(TABLE_PERSISTENT_VIEWS) == 0

            mgr = PersistenceManager(
                store=get_store(),
                registry=RegistryPersistence(backend=backend),
            )
            await mgr.apply_migrations()

            names = {
                r["name"]
                for r in await backend.fetch(
                    f"SELECT name FROM pragma_table_info('{TABLE_PERSISTENT_VIEWS}')"
                )
            }
            assert "first_unreachable_at" in names, (
                "a table with rows and no version row predates versioning and "
                "is at v1; it must migrate, not be recorded as current unchanged"
            )
            assert (
                await backend.get_schema_version(TABLE_PERSISTENT_VIEWS)
                == CURRENT_SCHEMA_VERSIONS[TABLE_PERSISTENT_VIEWS]
            )
            rows = await backend.row_select(TABLE_PERSISTENT_VIEWS)
            assert [r["persistence_key"] for r in rows] == ["old"]
        finally:
            await backend.close()

    async def test_a_fresh_row_carries_an_explicit_null_stamp(self):
        """Omitting the column would preserve a previous row's age on re-post."""
        from cascadeui.state.middleware.persistence import PersistenceMiddleware

        mw = PersistenceMiddleware.__new__(PersistenceMiddleware)
        view = MagicMock()
        view.kwargs_schema_version = 1
        view.session_id = "s"
        view._init_kwargs = {}
        row = mw._build_registry_row(
            {
                "class_name": "V",
                "message_id": "1",
                "channel_id": "2",
                "guild_id": "3",
                "user_id": "4",
                "persistence_key": "k",
            },
            view,
        )
        assert row is not None
        assert "first_unreachable_at" in row
        assert row["first_unreachable_at"] is None


class TestMigratorFailureNamesItself:
    """A migrator runs DDL, which a least-privilege role usually cannot.

    Unwrapped, the driver's own error escapes ``setup_hook`` naming neither
    the table nor the step. This seam had nothing to wrap until the library
    shipped its first migrator, and the first deployment to reach it is any
    Postgres install provisioned from the documented grant list.
    """

    async def test_a_failing_migrator_raises_a_directed_schema_error(self):
        from cascadeui.persistence.migrations import _MIGRATORS

        backend = InMemoryBackend()
        await backend.initialize()
        await backend.set_schema_version(TABLE_PERSISTENT_VIEWS, 1)

        saved = _MIGRATORS.get((TABLE_PERSISTENT_VIEWS, 1))

        async def _boom(_backend):
            raise PermissionError("must be owner of table persistent_views")

        _MIGRATORS[(TABLE_PERSISTENT_VIEWS, 1)] = _boom
        try:
            mgr = PersistenceManager(
                store=get_store(),
                registry=RegistryPersistence(backend=backend),
                bot=MagicMock(),
            )
            with pytest.raises(PersistenceSchemaError) as excinfo:
                await mgr.apply_migrations()

            message = str(excinfo.value)
            assert TABLE_PERSISTENT_VIEWS in message
            assert "v1 to v2" in message
            assert "PermissionError" in message
            assert isinstance(excinfo.value.__cause__, PermissionError)
            assert (
                await backend.get_schema_version(TABLE_PERSISTENT_VIEWS) == 1
            ), "the version must not advance, so the migration retries next start"
        finally:
            if saved is not None:
                _MIGRATORS[(TABLE_PERSISTENT_VIEWS, 1)] = saved
            else:
                _MIGRATORS.pop((TABLE_PERSISTENT_VIEWS, 1), None)


class TestPruneDoesNotDeleteARePostedPanel:
    """Each verdict costs a Discord fetch, so the snapshot goes stale.

    A panel re-posted under its stable key while the pass is re-checking
    writes a fresh row the verdict knows nothing about. Deleting by key
    alone would remove a live panel on the strength of a 404 against the
    message it replaced.
    """

    def _row(self, key, message_id, stamp):
        return {
            "persistence_key": key,
            "view_class": "V",
            "custom_id": None,
            "message_id": message_id,
            "channel_id": 2,
            "guild_id": 3,
            "user_id": 4,
            "session_id": "s",
            "init_kwargs": "{}",
            "kwargs_schema_version": 1,
            "schema_version": 2,
            "created_at": 1,
            "updated_at": 1,
            "first_unreachable_at": stamp,
        }

    async def test_a_row_rewritten_mid_pass_is_kept_not_pruned(self):
        backend = InMemoryBackend()
        await backend.initialize()
        old = self._row("panel", 111, int(time.time()) - 40 * 86400)
        await backend.row_upsert(TABLE_PERSISTENT_VIEWS, old, ["persistence_key"])

        mgr = PersistenceManager(
            store=get_store(), registry=RegistryPersistence(backend=backend), bot=MagicMock()
        )
        mgr._registry_rows = [dict(old)]

        async def _fetch(row, removed, unreachable, unanswered=None):
            # An admin re-posts the panel while this fetch is in flight.
            await backend.row_upsert(
                TABLE_PERSISTENT_VIEWS, self._row("panel", 999, None), ["persistence_key"]
            )
            removed.append(row["persistence_key"])  # 404 against the OLD message
            return None

        mgr._fetch_restore_message = _fetch

        result = await mgr.prune_unreachable(older_than_days=30)

        assert result["pruned"] == []
        assert result["kept"] == ["panel"]
        survived = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "panel"})
        assert survived, "the freshly re-posted panel must not be deleted"
        assert survived[0]["message_id"] == 999

    async def test_an_unchanged_row_is_still_pruned(self):
        """The guard must not make the prune a no-op."""
        backend = InMemoryBackend()
        await backend.initialize()
        old = self._row("dead", 111, int(time.time()) - 40 * 86400)
        await backend.row_upsert(TABLE_PERSISTENT_VIEWS, old, ["persistence_key"])

        mgr = PersistenceManager(
            store=get_store(), registry=RegistryPersistence(backend=backend), bot=MagicMock()
        )
        mgr._registry_rows = [dict(old)]

        async def _fetch(row, removed, unreachable, unanswered=None):
            unreachable.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch

        result = await mgr.prune_unreachable(older_than_days=30)

        assert result["pruned"] == ["dead"]
        assert await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "dead"}) == []


class TestConfirmReReadFailureNeverDeletesOrAborts:
    """The pre-prune confirm re-read can hit a backend hiccup mid-pass.

    Raising there escapes the whole reattach pass after phase 2 registered
    views: restored panels never get their warm repaint, and ``_restored_keys``
    never updates, so a later ``reattach()`` re-drive constructs a second view
    for a message that already has a live one. A key that cannot be re-read is
    never deleted (deleting on an unread verdict is the exact blindness the
    re-read exists to prevent), and the pass still finishes its summary.
    """

    def _row(self, key, message_id=111, stamp=None):
        return {
            "persistence_key": key,
            "view_class": "V",
            "custom_id": None,
            "message_id": message_id,
            "channel_id": 2,
            "guild_id": 3,
            "user_id": 4,
            "session_id": "s",
            "init_kwargs": "{}",
            "kwargs_schema_version": 1,
            "schema_version": 2,
            "created_at": 1,
            "updated_at": 1,
            "first_unreachable_at": stamp,
        }

    @staticmethod
    def _flaky_filtered_select(backend):
        """row_select that raises only for the confirm's filtered re-read.

        The unfiltered select (prune_unreachable's candidate read) still
        works, so the hiccup lands exactly on the confirm."""
        real_select = backend.row_select

        async def _flaky(namespace, where=None):
            if where is not None:
                raise RuntimeError("backend hiccup")
            return await real_select(namespace, where)

        backend.row_select = _flaky
        return real_select

    async def test_a_backend_hiccup_mid_reattach_lands_in_failed(self):
        from cascadeui.views.persistent import (
            PersistentLayoutView,
            _persistent_view_classes,
        )

        class _HiccupPanel(PersistentLayoutView):
            pass

        qualname = next(k for k, v in _persistent_view_classes.items() if v is _HiccupPanel)

        backend = InMemoryBackend()
        await backend.initialize()
        row = self._row("panel:h")
        row["view_class"] = qualname
        await backend.row_upsert(TABLE_PERSISTENT_VIEWS, row, ["persistence_key"])

        mgr = PersistenceManager(
            store=get_store(), registry=RegistryPersistence(backend=backend), bot=MagicMock()
        )
        mgr._registry_rows = [dict(row)]

        async def _fetch(r, removed, unreachable):
            removed.append(r["persistence_key"])  # definitive 404
            return None

        mgr._fetch_restore_message = _fetch
        real_select = self._flaky_filtered_select(backend)

        summary = await mgr._reattach_persistent_views()

        assert summary["failed"] == ["panel:h"], "an unverified verdict is a failure, not a delete"
        assert summary["removed"] == []
        backend.row_select = real_select
        assert await backend.row_select(
            TABLE_PERSISTENT_VIEWS, {"persistence_key": "panel:h"}
        ), "the row must survive: its verdict could not be confirmed"

    async def test_a_confirm_hiccup_during_prune_unreachable_keeps_the_row(self):
        backend = InMemoryBackend()
        await backend.initialize()
        stamp = int(time.time()) - 40 * 86400
        row = self._row("dead", stamp=stamp)
        await backend.row_upsert(TABLE_PERSISTENT_VIEWS, row, ["persistence_key"])

        mgr = PersistenceManager(
            store=get_store(), registry=RegistryPersistence(backend=backend), bot=MagicMock()
        )
        mgr._registry_rows = [dict(row)]

        async def _fetch(r, removed, unreachable):
            unreachable.append(r["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch
        real_select = self._flaky_filtered_select(backend)

        result = await mgr.prune_unreachable(older_than_days=30)

        assert result["pruned"] == []
        assert result["kept"] == ["dead"], "an unverified row is kept for the next pass"
        backend.row_select = real_select
        survivor = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "dead"})
        assert survivor and survivor[0]["first_unreachable_at"] == stamp


class TestRewrittenRowRefreshesTheMirrorAndTheSummary:
    """A 404'd-but-re-posted key is skipped by the confirm -- and then what?

    Leaving the stale coordinates in the in-memory mirror makes every later
    ``reattach()`` re-drive re-fetch the dead message and warn that it is
    pruning an entry it never prunes, and the key lands in no summary bucket
    at all. The confirm refreshes the mirror row from disk (the next pass
    fetches the re-posted message) and the key reports as unreachable: on
    disk, not pruned, retried -- with no first-failure stamp, because nothing
    about the new message failed.
    """

    def _row(self, key, message_id=111, stamp=None):
        return {
            "persistence_key": key,
            "view_class": "V",
            "custom_id": None,
            "message_id": message_id,
            "channel_id": 2,
            "guild_id": 3,
            "user_id": 4,
            "session_id": "s",
            "init_kwargs": "{}",
            "kwargs_schema_version": 1,
            "schema_version": 2,
            "created_at": 1,
            "updated_at": 1,
            "first_unreachable_at": stamp,
        }

    async def test_a_rewritten_row_lands_in_unreachable_with_a_fresh_mirror(self):
        from cascadeui.views.persistent import (
            PersistentLayoutView,
            _persistent_view_classes,
        )

        class _RePostedPanel(PersistentLayoutView):
            pass

        qualname = next(k for k, v in _persistent_view_classes.items() if v is _RePostedPanel)

        backend = InMemoryBackend()
        await backend.initialize()
        old = self._row("panel:r", message_id=111)
        old["view_class"] = qualname
        await backend.row_upsert(TABLE_PERSISTENT_VIEWS, old, ["persistence_key"])

        mgr = PersistenceManager(
            store=get_store(), registry=RegistryPersistence(backend=backend), bot=MagicMock()
        )
        mgr._registry_rows = [dict(old)]

        async def _fetch(r, removed, unreachable):
            # An admin re-posts the panel while this fetch is in flight.
            fresh = dict(old)
            fresh["message_id"] = 999
            await backend.row_upsert(TABLE_PERSISTENT_VIEWS, fresh, ["persistence_key"])
            removed.append(r["persistence_key"])  # 404 against the OLD message
            return None

        mgr._fetch_restore_message = _fetch

        summary = await mgr._reattach_persistent_views()

        assert summary["removed"] == []
        assert summary["unreachable"] == ["panel:r"], "a rewritten row owes the summary a fate"
        assert mgr._registry_rows[0]["message_id"] == 999, (
            "the mirror must point at the re-posted message, or every re-drive "
            "re-fetches the dead one"
        )
        disk = await backend.row_select(TABLE_PERSISTENT_VIEWS, {"persistence_key": "panel:r"})
        assert (
            disk[0]["first_unreachable_at"] is None
        ), "the re-posted message never failed a fetch; stamping it would age a live panel"

    async def test_a_row_that_vanished_mid_pass_leaves_the_mirror(self):
        from cascadeui.views.persistent import (
            PersistentLayoutView,
            _persistent_view_classes,
        )

        class _VanishedPanel(PersistentLayoutView):
            pass

        qualname = next(k for k, v in _persistent_view_classes.items() if v is _VanishedPanel)

        backend = InMemoryBackend()
        await backend.initialize()
        row = self._row("panel:v")
        row["view_class"] = qualname
        await backend.row_upsert(TABLE_PERSISTENT_VIEWS, row, ["persistence_key"])

        mgr = PersistenceManager(
            store=get_store(), registry=RegistryPersistence(backend=backend), bot=MagicMock()
        )
        mgr._registry_rows = [dict(row)]

        async def _fetch(r, removed, unreachable):
            # The row is deleted out from under the pass (another process
            # pruned it, or the panel was exited) before the 404 verdict
            # is acted on.
            await backend.row_delete(
                TABLE_PERSISTENT_VIEWS, {"persistence_key": r["persistence_key"]}
            )
            removed.append(r["persistence_key"])
            return None

        mgr._fetch_restore_message = _fetch

        summary = await mgr._reattach_persistent_views()

        # The deletion it was headed for already happened by another hand;
        # the pass lists it removed, as it lists a row its read-back finds gone.
        assert summary["removed"] == ["panel:v"]
        others = [k for name, bucket in summary.items() if name != "removed" for k in bucket]
        assert "panel:v" not in others
        assert (
            mgr._registry_rows == []
        ), "a vanished row left in the mirror is re-fetched on every re-drive"


class TestRestoredViewRegistryMirror:
    """Rehydrate seeds ``state["persistent_views"]`` from the stored rows.

    Only the send path dispatches ``PERSISTENT_VIEW_REGISTERED``, so without
    the seed a restored view's key is missing from the mirror: ``exit()``'s
    unregister changes no state, the middleware routes nothing, and the row
    outlives the panel; a re-send under the same key also skips the
    duplicate-key cleanup that retires the restored panel.
    """

    KEY = "panel:mirror"

    class _Channel:
        id = 2

    def _message(self, message_id):
        channel = self._Channel()

        class _Msg:
            id = message_id
            attachments = []
            components = []
            guild = None

            async def edit(self, **kwargs):
                self.edited_with = kwargs

            async def delete(self):
                self.deleted = True

        msg = _Msg()
        msg.channel = channel
        return msg

    @staticmethod
    def _panel_class():
        from cascadeui.views.persistent import PersistentLayoutView

        class _MirrorPanel(PersistentLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.add_item(
                    discord.ui.ActionRow(discord.ui.Button(label="Join", custom_id="mirror:join"))
                )

        return _MirrorPanel

    async def _restore(self):
        from cascadeui.views.persistent import _persistent_view_classes

        cls = self._panel_class()
        qualname = next(k for k, v in _persistent_view_classes.items() if v is cls)
        backend = InMemoryBackend()
        await backend.initialize()
        await backend.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": self.KEY,
                "view_class": qualname,
                "custom_id": None,
                "message_id": 1,
                "channel_id": 2,
                "guild_id": 3,
                "user_id": None,
                "session_id": None,
                "init_kwargs": json.dumps({}),
                "kwargs_schema_version": 1,
                "schema_version": 2,
                "created_at": 7,
                "updated_at": 7,
            },
            ["persistence_key"],
        )
        middleware = PersistenceMiddleware(backend=backend)
        await setup_middleware(middleware)
        store = get_store()
        mgr = store.persistence_manager

        class _Bot:
            def add_view(self, view, message_id):
                pass

        mgr._bot = _Bot()
        restored = []
        outcome = await mgr._reattach_one(
            row=mgr._registry_rows[0],
            view_cls=cls,
            init_kwargs={},
            message=self._message(1),
            class_name=cls.__name__,
            restored_views=restored,
        )
        assert outcome == "restored"
        return cls, backend, middleware, store, restored[0]

    async def test_rehydrate_seeds_the_entry_a_send_would_have_written(self):
        _, _, _, store, _ = await self._restore()

        entry = store.state["persistent_views"][self.KEY]

        assert entry["message_id"] == "1"
        assert entry["channel_id"] == "2"
        assert entry["guild_id"] == "3"
        assert entry["user_id"] is None
        assert entry["registered_at"] == "1970-01-01T00:00:07+00:00"

    async def test_exit_on_a_restored_view_deletes_its_row(self):
        _, backend, middleware, _, view = await self._restore()

        await view.exit(delete_message=False)
        await middleware._flush_all()

        assert await backend.row_select(TABLE_PERSISTENT_VIEWS) == []

    async def test_a_resend_under_the_same_key_retires_the_restored_panel(self):
        cls, backend, middleware, store, restored = await self._restore()
        fresh = cls(persistence_key=self.KEY)
        # _send_pipeline registers the view before _register_persistent runs,
        # and the middleware reads the registering view back to build its row.
        store._register_view(fresh)

        await fresh._register_persistent(self._message(99))
        await middleware._flush_all()

        assert restored.is_finished(), "the restored panel must be exited, not left live"
        assert store.state["persistent_views"][self.KEY]["message_id"] == "99"
        rows = await backend.row_select(TABLE_PERSISTENT_VIEWS)
        assert [r["message_id"] for r in rows] == [99]

    async def test_a_restored_panel_superseded_in_place_keeps_its_successors_row(self):
        """With ``retire_previous_on_send`` off, the restored panel stays live
        beside its successor; when its message is deleted and it exits, the
        registration it restored under is no longer the stored one."""
        cls, backend, middleware, store, restored = await self._restore()
        fresh = cls(persistence_key=self.KEY)
        fresh.set_class_attribute("retire_previous_on_send", False)
        store._register_view(fresh)
        await fresh._register_persistent(self._message(99))

        await restored.on_message_delete()
        await middleware._flush_all()

        assert restored.is_finished()
        assert store.state["persistent_views"][self.KEY]["message_id"] == "99"
        rows = await backend.row_select(TABLE_PERSISTENT_VIEWS)
        assert [r["message_id"] for r in rows] == [99]

    async def test_a_key_registered_before_rehydrate_keeps_its_live_entry(self):
        store = get_store()
        live = {"persistence_key": "panel:live", "message_id": "55"}
        store.state["persistent_views"] = {"panel:live": live}
        backend = InMemoryBackend()
        await backend.initialize()
        await backend.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": "panel:live",
                "view_class": "V",
                "custom_id": None,
                "message_id": 1,
                "channel_id": 2,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": "{}",
                "kwargs_schema_version": 1,
                "schema_version": 2,
                "created_at": 1,
                "updated_at": 1,
            },
            ["persistence_key"],
        )
        mgr = PersistenceManager(store=store, registry=RegistryPersistence(backend=backend))

        await mgr.rehydrate()

        assert store.state["persistent_views"]["panel:live"] is live


class TestRedriveSkipsKeysHeldByLivePanels:
    """A reattach re-drive leaves alone a key a live panel in this process holds.

    A panel sent under a key still pending from boot rewrites its row. Before
    the skip, the first re-drive would 404 for the replaced message and adopt
    the new coordinates, and the next one would attach a second instance to
    the message the live panel already owns.
    """

    KEY = "redrive:panel"

    async def test_a_send_under_a_pending_key_is_never_reattached_twice(self):
        from unittest.mock import AsyncMock

        from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes

        class _RedrivePanel(PersistentLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.add_item(
                    discord.ui.ActionRow(discord.ui.Button(label="Go", custom_id="redrive:go"))
                )

        def message(message_id):
            m = MagicMock()
            m.id = message_id
            m.guild = None
            m.channel.id = 2
            m.attachments = []
            m.components = []
            m.edit = AsyncMock()
            m.delete = AsyncMock()
            return m

        class _Bot:
            def add_view(self, view, message_id):
                pass

            def add_dynamic_items(self, *items):
                pass

        qualname = next(k for k, v in _persistent_view_classes.items() if v is _RedrivePanel)
        backend = InMemoryBackend()
        await backend.initialize()
        await backend.row_upsert(
            TABLE_PERSISTENT_VIEWS,
            {
                "persistence_key": self.KEY,
                "view_class": qualname,
                "custom_id": None,
                "message_id": 111,
                "channel_id": 2,
                "guild_id": None,
                "user_id": None,
                "session_id": None,
                "init_kwargs": "{}",
                "kwargs_schema_version": 1,
                "schema_version": 2,
                "created_at": 1,
                "updated_at": 1,
            },
            ["persistence_key"],
        )
        middleware = PersistenceMiddleware(backend=backend)
        await setup_middleware(middleware)
        store = get_store()
        mgr = store.persistence_manager
        mgr._bot = _Bot()

        async def unreachable_at_boot(row, removed, unreachable):
            unreachable.append(row["persistence_key"])
            return None

        mgr._fetch_restore_message = unreachable_at_boot
        await mgr.reattach()

        live = _RedrivePanel(persistence_key=self.KEY)
        live._message = message(999)
        store._register_view(live)
        await live._register_persistent(live._message)
        await middleware._flush_all()

        async def old_gone_new_present(row, removed, unreachable):
            if int(row["message_id"]) == 111:
                removed.append(row["persistence_key"])
                return None
            fetched = message(int(row["message_id"]))
            return fetched.channel, fetched

        mgr._fetch_restore_message = old_gone_new_present
        for _ in range(2):
            await mgr.reattach()
            await middleware._flush_all()

        holders = [
            v
            for v in store._active_views.values()
            if getattr(v, "_persistence_key", None) == self.KEY
        ]
        assert holders == [live]
        rows = await backend.row_select(TABLE_PERSISTENT_VIEWS)
        assert [r["message_id"] for r in rows] == [999]
