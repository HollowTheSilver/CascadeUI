# // ========================================( Modules )======================================== // #


import asyncio
import logging

import discord
import pytest

from cascadeui import (
    DirectWriteCheck,
    StatefulLayoutView,
    UndoMiddleware,
    access_slot,
    card,
    setup_middleware,
)
from cascadeui.state.singleton import get_store
from cascadeui.testing import stub_interaction

# // ========================================( Tests )======================================== // #


class TestDirectWriteCheck:
    """``self.scoped_state["count"] = 99`` changed the store with no action and
    nothing said so: no redraw, no undo step, and a saved slot kept the old value."""

    @staticmethod
    async def _view(caplog, **attrs):
        async def bump(action, state):
            return state

        get_store()._register_reducer("NOTED", bump)
        await setup_middleware(DirectWriteCheck())
        caplog.set_level(logging.ERROR, logger="cascadeui")

        class Counter(StatefulLayoutView):
            state_scope = "user"

            def build_ui(self):
                self.clear_items()
                self.add_item(card(f"{self.scoped_state.get('count', 0)}"))

        for name, value in attrs.items():
            setattr(Counter, name, value)
        view = Counter(
            interaction=stub_interaction(type=discord.InteractionType.application_command)
        )
        await view.send()
        await view.dispatch_scoped({"count": 1, "note": "private words"})
        return view

    @staticmethod
    def _said(caplog):
        return [r.getMessage() for r in caplog.records if "changed directly" in r.getMessage()]

    async def test_a_write_to_scoped_state_is_named_once_without_its_value(self, caplog):
        view = await self._view(caplog)
        view.scoped_state["note"] = "other private words"
        await view.dispatch("NOTED", {})
        await view.dispatch("NOTED", {})

        (said,) = self._said(caplog)
        assert "application['scoped']['user:1']['note']" in said and "NOTED" in said
        assert "dispatch_scoped()" in said and "private words" not in said

    async def test_a_slot_added_replaced_or_deleted_whole_is_named(self, caplog):
        view = await self._view(caplog)
        application = get_store().state["application"]
        application["score"] = 5
        await view.dispatch("NOTED", {})
        application = get_store().state["application"]
        application["score"] = {"n": 6}
        await view.dispatch("NOTED", {})
        del get_store().state["application"]["score"]
        await view.dispatch("NOTED", {})
        await view.dispatch("NOTED", {})

        said = [line.split(": ")[1].split(",")[0] for line in self._said(caplog)]
        assert said == [f"application['score'] ({how})" for how in ("added", "replaced", "deleted")]

    async def test_actions_that_overlap_do_not_report_each_other(self, caplog):
        """One commits while the other still waits in a later middleware."""
        gate, waiting = asyncio.Event(), asyncio.Event()

        async def hold(action, state, next_fn):
            result = await next_fn(action, state)
            if action["payload"].get("hold"):
                waiting.set()
                await gate.wait()
            return result

        async def fill(action, state):
            return {
                **state,
                "application": {**state["application"], action["payload"]["slot"]: {"n": 1}},
            }

        view = await self._view(caplog)
        await setup_middleware(hold)
        get_store()._register_reducer("FILL", fill)
        first = asyncio.create_task(get_store().dispatch("FILL", {"slot": "a", "hold": True}))
        await waiting.wait()
        await get_store().dispatch("FILL", {"slot": "b"})
        gate.set()
        await first
        await view.dispatch("NOTED", {})
        assert self._said(caplog) == []

    async def test_what_the_library_loads_is_not_reported(self, caplog):
        view = await self._view(caplog)
        store = get_store()

        def load():
            store.state = {
                **store.state,
                "application": {**store.state["application"], "saved": {"n": 1}},
            }

        await store._write_in_turn(load, "loading a slot")
        await view.dispatch("NOTED", {})
        store._write_when_free(lambda: store.state["application"].pop("saved"))
        await view.dispatch("NOTED", {})
        assert self._said(caplog) == []

    async def test_a_write_to_shared_data_names_update_session(self, caplog):
        view = await self._view(caplog)
        await view.update_session(step=1)
        view.shared_data["step"] = True
        await view.dispatch("NOTED", {})

        (said,) = self._said(caplog)
        assert "['shared_data']['step']" in said and "update_session()" in said

    async def test_the_librarys_own_writes_are_not_reported(self, caplog):
        """Actions, undo, a batch, ``set_scoped()``, and a seed written in place."""

        async def seed(self, state):
            board = access_slot(state, "board", "main", default_factory=dict)
            board["rows"] = board.get("rows", 0) + 1

        await setup_middleware(UndoMiddleware())
        view = await self._view(caplog, enable_undo=True, seed_initial_state=seed)
        await view.dispatch_scoped({"count": 2})
        await view.undo()
        get_store().set_scoped("user", {"count": 5}, user_id=1)
        async with get_store().batch():
            await view.dispatch_scoped({"count": 6})
            await view.update_session(step=2)
        await view.exit()
        # A second panel seeds the slot the first one made.
        second = type(view)(
            interaction=stub_interaction(type=discord.InteractionType.application_command)
        )
        await second.send()

        assert get_store().state["application"]["board"]["main"] == {"rows": 2}
        assert self._said(caplog) == []

    async def test_a_value_json_cannot_write_is_passed_over(self, caplog):
        view = await self._view(caplog)
        loop: dict = {}
        loop["self"] = loop
        view.scoped_state["loop"] = loop
        await view.dispatch("NOTED", {})
        assert self._said(caplog) == []

    @pytest.mark.parametrize("twice", [1, 2])
    async def test_one_check_per_store(self, twice, caplog):
        for _ in range(twice):
            await setup_middleware(DirectWriteCheck())
        kept = [m for m in get_store()._middleware if isinstance(m, DirectWriteCheck)]
        assert len(kept) == 1
