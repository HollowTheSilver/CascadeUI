# // ========================================( Modules )======================================== // #


import asyncio
import logging

import discord
import pytest
from helpers import until

from cascadeui import PersistentLayoutView, StatefulButton, StatefulLayoutView, StatefulView
from cascadeui.testing import click, stub_interaction

# // ========================================( Helpers )======================================== // #


def _command(user_id=1):
    return stub_interaction(user_id=user_id, type=discord.InteractionType.application_command)


def _panel(base=StatefulLayoutView, **attrs):
    """A panel class whose instances record each reason ``on_closed()`` is given."""

    def __init__(self, **kwargs):
        base.__init__(self, **kwargs)
        self.reasons = []

    def build_ui(self):
        if base is StatefulView:
            return {"content": "panel"}
        self.clear_items()
        self.add_item(discord.ui.TextDisplay("panel"))

    async def on_closed(self, reason):
        self.reasons.append(reason)

    body = {"__init__": __init__, "build_ui": build_ui, "on_closed": on_closed, **attrs}
    return type("Panel", (base,), body)


async def _sent(cls, **kwargs):
    view = cls(interaction=_command(), **kwargs)
    await view.send()
    return view


# // ========================================( Tests )======================================== // #


class TestOnClosedRunsHoweverAPanelEnds:
    """Cleanup needed an ``exit()`` override and an ``on_timeout()`` override:
    a timeout calls no ``exit()``, and a second ``exit()`` ran the first again."""

    @pytest.mark.parametrize("base", [StatefulView, StatefulLayoutView])
    async def test_an_exit_and_a_second_one_run_it_once(self, base):
        view = await _sent(_panel(base))
        await view.exit()
        await view.exit()
        assert view.reasons == ["exit"]

    async def test_a_timeout_runs_it(self):
        view = await _sent(_panel(), timeout=0.05)
        await until(lambda: view.reasons)
        assert view.reasons == ["timeout"]
        await view.exit()
        assert view.reasons == ["timeout"]

    async def test_on_timeout_called_directly_or_ending_in_exit_is_a_timeout(self):
        async def on_timeout(self):
            await self.exit(delete_message=False)

        direct = await _sent(_panel())
        await direct.on_timeout()
        overridden = await _sent(_panel(on_timeout=on_timeout), timeout=0.05)
        await until(lambda: overridden.reasons)
        assert (direct.reasons, overridden.reasons) == (["timeout"], ["timeout"])

    async def test_a_newer_panel_and_replace_are_replaced(self):
        cls = _panel(instance_limit=1)
        first, second = await _sent(cls), await _sent(cls)
        assert (first.reasons, second.reasons) == (["replaced"], [])

        source = await _sent(_panel())
        await source.replace(_panel(), _command())
        assert source.reasons == ["replaced"]

    async def test_a_deleted_message_is_message_deleted(self):
        view = await _sent(_panel())
        await view.state_store._clean_up_deleted(
            lambda message: message is view.message, message_ids=(view.message.id,)
        )
        assert view.reasons == ["message_deleted"]

    async def test_a_child_closed_with_its_parent_runs_its_own(self):
        parent, child = await _sent(_panel()), await _sent(_panel())
        parent.attach_child(child)
        await parent.exit()
        assert (parent.reasons, child.reasons) == (["exit"], ["exit"])

    async def test_a_push_or_pop_closes_nothing(self):
        parent = await _sent(_panel())
        child = await parent.push(_panel(), parent.interaction)
        back = await child.pop(parent.interaction)
        assert (parent.reasons, child.reasons, back.reasons) == ([], [], [])
        await parent.exit()
        assert parent.reasons == []
        await back.exit()
        assert back.reasons == ["exit"]

    async def test_session_data_is_readable_and_the_screen_on_the_panel_is_told(self):
        """The session ends with its last view, before the hook runs, so an id
        kept there for every screen's cleanup read as missing."""
        seen = []

        async def on_closed(self, reason):
            seen.append((type(self).__name__, self.shared_data.get("match_id")))

        base = _panel(on_closed=on_closed)
        match, rules = type("Match", (base,), {}), type("Rules", (base,), {})
        view = await _sent(match)
        await view.update_session(match_id=9)
        screen = await view.push(rules, view.interaction)
        await screen.exit()
        assert seen == [("Rules", 9)]
        assert screen.shared_data == {}

    async def test_a_panel_never_shown_runs_nothing(self):
        unsent = _panel()(interaction=_command())
        await unsent.exit()

        async def refuse(self, interaction):
            return False

        refused = _panel(on_pre_send=refuse)(interaction=_command())
        assert await refused.send() is None
        assert (unsent.reasons, refused.reasons) == ([], [])

    async def test_a_panel_posted_again_under_its_key_is_replaced(self):
        cls = _panel(PersistentLayoutView)
        first = await _sent(cls, persistence_key="desk")
        second = await _sent(cls, persistence_key="desk")
        assert (first.reasons, second.reasons) == (["replaced"], [])

    async def test_a_bot_that_stops_closes_nothing(self):
        view = await _sent(_panel())
        view._release_for_restart()
        await asyncio.sleep(0)
        await view.exit()
        assert view.reasons == []

    async def test_it_runs_once_the_view_is_gone_and_can_dispatch(self):
        seen = {}

        async def on_closed(self, reason):
            seen["registered"] = self.id in self.state_store.state["views"]
            await self.dispatch("GAME_CLOSED", {})
            await self.exit()

        view = await _sent(_panel(on_closed=on_closed))
        heard = []

        async def hear(action, state):
            heard.append(action["type"])

        view.state_store.on("GAME_CLOSED", hear)
        await asyncio.wait_for(view.exit(), 5)
        assert seen == {"registered": False} and heard == ["GAME_CLOSED"]

    async def test_one_that_raises_is_logged_and_the_close_finishes(self, caplog):
        async def on_closed(self, reason):
            raise RuntimeError("cleanup failed")

        view = await _sent(_panel(on_closed=on_closed))
        with caplog.at_level(logging.ERROR, logger="cascadeui"):
            await view.exit(delete_message=True)
        assert view.message is None or view.message.deleted
        assert any("cleanup failed" in record.getMessage() for record in caplog.records)

    async def test_a_close_cut_off_after_the_teardown_still_runs_it_once(self):
        """The resumed close finds the view torn down, and must still tell it."""
        view = await _sent(_panel())
        gate, entered = asyncio.Event(), asyncio.Event()
        close, held = view._close_message, []

        async def slow(delete):
            if not held:
                held.append(True)
                entered.set()
                await gate.wait()
            await close(delete)

        view._close_message = slow
        closing = asyncio.create_task(view.exit())
        await entered.wait()
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        await until(lambda: view.reasons)
        assert view.reasons == ["exit"]

    def test_one_that_cannot_take_the_reason_is_refused(self):
        async def on_closed(self):
            pass

        with pytest.raises(TypeError, match="on_closed"):
            _panel(on_closed=on_closed)

    async def test_a_timeout_that_fires_during_an_exit_is_still_an_exit(self):
        view = await _sent(_panel())
        closing, gate = asyncio.Event(), asyncio.Event()

        async def close_children(*args, **kwargs):
            closing.set()
            await gate.wait()

        view._cleanup_attached_children = close_children
        leaving = asyncio.create_task(view.exit())
        await asyncio.wait_for(closing.wait(), timeout=5)
        timing_out = asyncio.create_task(view.on_timeout())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        gate.set()
        await asyncio.wait_for(asyncio.gather(leaving, timing_out), timeout=5)

        assert view.reasons == ["exit"]


class TestTimeoutPolicy:
    """``exit_policy = "delete"`` left a timed-out message on screen, so
    deleting it needed an ``on_timeout()`` override."""

    async def test_delete_removes_the_message_and_answers_wait_as_a_timeout(self):
        view = await _sent(_panel(timeout_policy="delete"), timeout=0.05)
        message, waiting = view.message, asyncio.create_task(view.wait())
        await until(lambda: view.reasons)
        assert (message.deleted, view.reasons, await waiting) == (True, ["timeout"], True)

    async def test_a_direct_call_answers_wait_the_same_way(self):
        view = await _sent(_panel(timeout_policy="delete"))
        message, waiting = view.message, asyncio.create_task(view.wait())
        await asyncio.sleep(0)
        await view.on_timeout()
        assert message.deleted and await waiting is True

    async def test_the_default_keeps_the_message_whatever_exit_policy_says(self):
        view = await _sent(_panel(exit_policy="delete"), timeout=0.05)
        await until(lambda: view.reasons)
        assert not view.message.deleted

    async def test_an_exit_does_not_read_it(self):
        view = await _sent(_panel(timeout_policy="delete"))
        await view.exit()
        assert not view.message.deleted

    def test_a_misspelled_one_is_refused(self):
        with pytest.raises(ValueError, match="timeout_policy"):
            _panel(timeout_policy="remove")


class TestTheStandInsCarryAPerson:
    """``user`` was a bare id, so a callback that mentioned the clicker raised
    under test and ran live."""

    async def test_a_click_mentions_and_names_its_user_and_its_channel(self):
        said = []

        class Hello(StatefulLayoutView):
            owner_only = False

            def build_ui(self):
                self.clear_items()
                self.add_item(discord.ui.ActionRow(StatefulButton(label="Hi", callback=self.hi)))

            async def hi(self, interaction):
                said.append((interaction.user.mention, interaction.user.display_name))
                said.append(interaction.channel.mention)

        view = await _sent(Hello)
        from cascadeui.testing import stub_message

        view.message = stub_message(channel_id=55)
        await view.refresh()
        await click(view, "Hi", user_id=7)
        assert said == [("<@7>", "user7"), "<#55>"]

    async def test_channel_id_places_the_view_and_its_clicks(self):
        """A view sent through ``stub_interaction()`` had no channel to give its clicks."""
        said = []

        class Where(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(discord.ui.ActionRow(StatefulButton(label="Go", callback=self.go)))

            async def go(self, interaction):
                said.append((interaction.channel.mention, interaction.channel_id))

        command = discord.InteractionType.application_command
        view = Where(interaction=stub_interaction(type=command, channel_id=55))
        await view.send()
        await click(view, "Go")
        assert said == [("<#55>", 55)]
        assert view.interaction.channel.id == 55
        with pytest.raises(ValueError, match="is in channel 55"):
            stub_interaction(message=view.message, channel_id=6)

    def test_with_no_message_there_is_no_channel(self):
        assert stub_interaction().channel is None
        assert stub_interaction(user_id=3).user == stub_interaction(user_id=3).user
