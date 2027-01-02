"""Tests for a click whose answer was spent before its redraw: that redraw edits the message through the click.

Discord holds each edit of an old channel message back for about six seconds
once a few have gone out through the channel, and does not count one made
through a click's own token.
"""

# // ========================================( Modules )======================================== // #


import asyncio
import contextlib
import io
import logging
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ui import ActionRow
from helpers import make_interaction, until

from cascadeui import (
    DynamicPersistentButton,
    Modal,
    StatefulButton,
    StatefulLayoutView,
    StatefulSelect,
    StatefulView,
    TextInput,
    ToggleButton,
    card,
)
from cascadeui.testing import visible_text
from cascadeui.views import _interaction

# // ========================================( Helpers )======================================== // #


class _Board(StatefulLayoutView):
    """A button and a select whose callback is given, over a count it can change."""

    instance_limit = timeout = None
    auto_defer_delay = 0.02
    count = 0

    def __init__(self, *, work, **kwargs):
        super().__init__(**kwargs)
        self.work = work

    def build_ui(self):
        options = [discord.SelectOption(label=team) for team in ("Red", "Blue")]
        self.go = StatefulButton(label="Go", custom_id="go", callback=self._run)
        self.team = StatefulSelect(custom_id="team", options=options, callback=self._run)
        self.clear_items()
        self.add_item(card(f"count {self.count}", ActionRow(self.go), ActionRow(self.team)))

    async def _run(self, interaction):
        await self.work(self, interaction)


async def _sent(work):
    view = _Board(work=work, interaction=make_interaction())
    await view.send()
    view._message.edit.reset_mock()
    return view


async def _click(view, picked=None, **made):
    """Press the button, or pick ``picked`` in the select, and return the click."""
    click = make_interaction(message=view._message, **made)
    item = view.go if picked is None else view.team
    click.data = {"component_type": 2 if picked is None else 3, "custom_id": item.custom_id}
    if picked is not None:
        click.data["values"] = [picked]
    await view._scheduled_task(item, click)
    return click


async def _past_the_defer(interaction):
    await until(lambda: interaction.response.defer.await_count)


async def _count_late(view, interaction):
    await _past_the_defer(interaction)
    view.count += 1
    await view.redraw()


def _refused(status, code):
    error = discord.NotFound if status == 404 else discord.HTTPException
    return error(MagicMock(status=status, reason="refused"), {"code": code, "message": "refused"})


# // ========================================( The Route )======================================== // #


class TestALateClicksRedraw:
    async def test_it_goes_through_the_click(self):
        view = await _sent(_count_late)
        click = await _click(view)

        click.edit_original_response.assert_awaited_once()
        view._message.edit.assert_not_awaited()
        assert view._screen.shows(view._digest_or_none())

    async def test_a_second_redraw_of_one_click_does_too(self):
        """A "Saving..." screen answers the click, and the result follows it."""

        async def twice(view, interaction):
            for _ in range(2):
                view.count += 1
                await view.redraw()

        view = await _sent(twice)
        click = await _click(view)

        click.response.edit_message.assert_awaited_once()
        click.edit_original_response.assert_awaited_once()
        view._message.edit.assert_not_awaited()

    async def test_a_redraw_nobody_clicked_for_goes_through_the_channel(self):
        view = await _sent(_count_late)
        await _click(view)
        view.count += 1
        await view.redraw()

        view._message.edit.assert_awaited_once()

    async def test_it_waits_behind_an_edit_the_channel_holds_back(self):
        """Through the click it would land first, and the older edit over it."""
        held = asyncio.Event()

        async def count(view, interaction):
            view.count += 1
            view.build_ui()
            await view.refresh()

        async def slow_channel(**kwargs):
            await held.wait()
            return view._message

        async def count_late(view, interaction):
            await _past_the_defer(interaction)
            await count(view, interaction)

        view = await _sent(count_late)
        view._message.edit.side_effect = slow_channel
        background = asyncio.create_task(count(view, None))
        await until(lambda: view._message.edit.await_count)
        clicking = asyncio.create_task(_click(view))
        await until(lambda: view._message.edit.await_count == 2)
        held.set()
        click = await clicking
        await background

        click.edit_original_response.assert_not_awaited()

    async def test_another_panel_the_click_changes_goes_through_its_own_channel(self):
        other = await _sent(_count_late)

        async def change_other(view, interaction):
            await _past_the_defer(interaction)
            other.count += 1
            await other.redraw()

        view = await _sent(change_other)
        other._message.id = view._message.id + 1
        click = await _click(view)

        other._message.edit.assert_awaited_once()
        click.edit_original_response.assert_not_awaited()

    async def test_a_reply_leaves_the_message_to_the_channel(self):
        """The reply is then what the click's token edits."""

        async def reply_first(view, interaction):
            await interaction.response.send_message("Saved.")
            view.count += 1
            await view.redraw()

        view = await _sent(reply_first)
        click = await _click(view)

        view._message.edit.assert_awaited_once()
        click.edit_original_response.assert_not_awaited()

    async def test_past_the_tokens_fifteen_minutes_it_goes_through_the_channel(self):
        """Read after the clock, an ended token's expiry of "now" came out a hair later than it."""
        reached = []

        async def count(view, interaction):
            await _past_the_defer(interaction)
            interaction.created_at = discord.utils.utcnow() - timedelta(minutes=16)
            reached.extend(view._click_reaching_message() for _ in range(200))
            view.count += 1
            await view.redraw()

        view = await _sent(count)
        click = await _click(view)

        assert reached == [None] * 200
        view._message.edit.assert_awaited_once()
        click.edit_original_response.assert_not_awaited()

    async def test_a_newer_render_lands_after_the_clicks_edit(self):
        """It goes by the channel, which answers sooner than the click's token can."""
        landed = []
        edits = []

        async def count(view, interaction):
            await _past_the_defer(interaction)

            async def slowly(**kwargs):
                edits.append(kwargs)
                await asyncio.sleep(0.05)
                landed.append("click")

            async def quickly(**kwargs):
                landed.append("channel")

            interaction.edit_original_response.side_effect = slowly
            view._message.edit.side_effect = quickly
            view.count = 1
            await view.redraw()

        async def elsewhere():
            await until(lambda: edits)
            view.count = 2
            view.build_ui()
            await view.refresh()

        view = await _sent(count)
        other = asyncio.create_task(elsewhere())
        await _click(view)
        await other

        assert landed == ["click", "channel"]

    @pytest.mark.parametrize(
        "status, code, bound",
        [(401, 50027, 60), (401, 50027, None), (404, 10015, 60), (403, 50001, 60)],
    )
    async def test_a_token_discord_refuses_falls_back_to_the_channel(self, status, code, bound):
        async def count(view, interaction):
            interaction.edit_original_response.side_effect = _refused(status, code)
            await _count_late(view, interaction)

        view = await _sent(count)
        view.edit_timeout = bound
        await _click(view)

        view._message.edit.assert_awaited_once()
        assert view._message is not None

    async def test_a_file_sent_again_by_the_channel_is_whole(self):
        """Discord read it once for the token it refused, and an empty file would go up."""
        sent = []

        async def chart(view, interaction):
            await _past_the_defer(interaction)

            async def refuse(**kwargs):
                kwargs["attachments"][0].fp.read()
                raise _refused(401, 50027)

            async def channel(**kwargs):
                sent.append(kwargs["attachments"][0].fp.read())

            interaction.edit_original_response.side_effect = refuse
            view._message.edit.side_effect = channel
            view.count += 1
            view.build_ui()
            await view.refresh(attachments=[discord.File(io.BytesIO(b"chart"), "chart.png")])

        await _click(await _sent(chart))
        assert sent == [b"chart"]

    async def test_the_channel_sends_what_the_view_then_knows_it_shows(self):
        """Another task changed the panel while Discord refused the token, and the view took it back."""
        sent = []

        async def count(view, interaction):
            await _past_the_defer(interaction)

            async def refuse(**kwargs):
                view.count = 50
                view.build_ui()
                raise _refused(401, 50027)

            async def channel(**kwargs):
                sent.append(visible_text(kwargs["view"]))

            interaction.edit_original_response.side_effect = refuse
            view._message.edit.side_effect = channel
            view.count = 1
            await view.redraw()

        view = await _sent(count)
        await _click(view)
        view.count = 1
        await view.redraw()

        assert [text.split("\n")[0] for text in sent] == ["count 50", "count 1"]

    async def test_a_tree_another_task_is_building_is_left_to_it(self):
        """The edit sent again by the channel carried a tree with nothing in it yet."""

        class Slow(StatefulLayoutView):
            instance_limit = timeout = gate = None
            auto_defer_delay = 0.02
            subscribed_actions = {"PING"}
            count = 0

            async def build_ui(self):
                self.clear_items()
                if self.gate is not None:
                    await self.gate.wait()
                self.go = StatefulButton(label="Go", custom_id="go", callback=self._run)
                self.add_item(card(f"count {self.count}", ActionRow(self.go)))

            async def _run(self, interaction):
                # Not redraw(), which takes a turn the other render would wait for.
                await _past_the_defer(interaction)
                self.count += 1
                await self.build_ui()
                await self.refresh()

        view = Slow(interaction=make_interaction())
        await view.send()
        shown = []
        view._message.edit.side_effect = lambda **kw: shown.append(visible_text(kw["view"]))

        asked, answered = asyncio.Event(), asyncio.Event()

        async def refuse(**kwargs):
            asked.set()
            await answered.wait()
            raise _refused(401, 50027)

        click = make_interaction(message=view._message)
        click.data = {"component_type": 2, "custom_id": "go"}
        click.edit_original_response.side_effect = refuse
        pressed = asyncio.create_task(view._scheduled_task(view.go, click))
        await until(asked.is_set)
        # Another person's action, whose render is part way through the build.
        view.gate = asyncio.Event()
        await view.state_store.dispatch("PING")
        await until(lambda: not view.children)
        answered.set()
        await pressed
        assert shown == []
        view.gate.set()
        await until(lambda: shown)

        assert set(shown) == {"count 1"}

    async def test_a_panel_sent_again_meanwhile_leaves_the_old_message(self):
        async def count(view, interaction):
            await _past_the_defer(interaction)
            old = view._message

            async def refuse(**kwargs):
                view._message = MagicMock(id=old.id + 1, edit=AsyncMock())
                raise _refused(401, 50027)

            interaction.edit_original_response.side_effect = refuse
            view.count = 1
            await view.redraw()

        view = await _sent(count)
        message = view._message
        await _click(view)

        message.edit.assert_not_awaited()

    async def test_a_message_that_is_gone_is_not_asked_for_twice(self):
        async def count(view, interaction):
            interaction.edit_original_response.side_effect = _refused(404, 10008)
            await _count_late(view, interaction)

        view = await _sent(count)
        message = view._message
        await _click(view)

        message.edit.assert_not_awaited()
        assert view._message is None

    @pytest.mark.parametrize("late", [True, False])
    @pytest.mark.parametrize("close", ["exit", "timeout"])
    async def test_it_waits_behind_the_freeze_of_a_close(self, close, late):
        """Sent through the click it landed first, and the freeze put the older screen back for good."""
        running, closing = asyncio.Event(), asyncio.Event()

        async def finish(view, interaction):
            if late:
                await _past_the_defer(interaction)
            running.set()
            await closing.wait()
            view.count += 1
            view.build_ui()
            await view.refresh()

        view = await _sent(finish)
        if not late:
            view.auto_defer_delay = 2.5
        shown, channel, held = [], asyncio.Lock(), asyncio.Event()

        async def by_channel(**kwargs):
            text = visible_text(kwargs["view"])
            async with channel:
                await held.wait()
                shown.append(text)

        async def by_click(**kwargs):
            shown.append(visible_text(kwargs["view"]))

        message = view._message
        message.edit.side_effect = by_channel
        pressed = asyncio.create_task(_click(view))
        await until(running.is_set)
        closed = asyncio.create_task(
            view.exit(delete_message=False) if close == "exit" else view.on_timeout()
        )
        await until(lambda: message.edit.await_count)
        asyncio.get_running_loop().call_later(0.02, held.set)
        closing.set()
        click = await pressed
        await closed

        assert shown == ["count 0", "count 1"]
        click.edit_original_response.assert_not_awaited()
        click.response.edit_message.assert_not_awaited()

    async def test_a_click_that_leaves_its_answer_to_a_close_is_acknowledged(self):
        """With auto_defer off nothing else answered it, and the person read that it failed."""
        running, closing = asyncio.Event(), asyncio.Event()

        async def finish(view, interaction):
            running.set()
            await closing.wait()
            view.count += 1
            view.build_ui()
            await view.refresh()

        view = await _sent(finish)
        view.auto_defer = False
        message, held = view._message, asyncio.Event()

        async def by_channel(**kwargs):
            await held.wait()

        message.edit.side_effect = by_channel
        pressed = asyncio.create_task(_click(view))
        await until(running.is_set)
        closed = asyncio.create_task(view.exit(delete_message=False))
        await until(lambda: message.edit.await_count)
        asyncio.get_running_loop().call_later(0.02, held.set)
        closing.set()
        click = await pressed
        await closed

        click.response.defer.assert_awaited_once()
        click.response.edit_message.assert_not_awaited()
        assert message.edit.await_count == 2

    async def test_a_tree_user_code_is_building_is_waited_for(self):
        """A build in a task of the bot's own is no turn of the library's, and an empty tree went out."""
        half, whole = asyncio.Event(), asyncio.Event()

        class Slow(_Board):
            gate = None

            async def build_ui(self):
                self.clear_items()
                if self.gate is not None:
                    half.set()
                    await self.gate.wait()
                _Board.build_ui(self)

        async def late(view, interaction):
            await _past_the_defer(interaction)
            view.count = 1
            await view.build_ui()
            await view.refresh()

        view = Slow(work=late, interaction=make_interaction())
        await view.send()
        view._message.edit.reset_mock()
        shown = []
        view._message.edit.side_effect = lambda **kw: shown.append(visible_text(kw["view"]))

        async def refuse(**kwargs):
            view.gate = whole
            building.append(asyncio.create_task(view.build_ui()))
            await until(half.is_set)
            asyncio.get_running_loop().call_later(0.05, whole.set)
            raise _refused(401, 50027)

        building = []
        click = make_interaction(message=view._message)
        click.data = {"component_type": 2, "custom_id": "go"}
        click.edit_original_response.side_effect = refuse
        await view._scheduled_task(view.go, click)
        await building[0]
        assert shown == ["count 1"]

    @pytest.mark.parametrize("refused", [False, True])
    async def test_a_close_in_a_late_click_goes_through_it_too(self, refused):
        async def close(view, interaction):
            await _past_the_defer(interaction)
            if refused:
                interaction.edit_original_response.side_effect = _refused(401, 50027)
            await view.exit(delete_message=False)

        view = await _sent(close)
        message = view._message
        click = await _click(view)

        click.edit_original_response.assert_awaited_once()
        assert message.edit.await_count == int(refused)


# // ========================================( A Refused Pick )======================================== // #


async def _refuse(view, interaction, **said):
    await view.respond(interaction, "That team is full.", ephemeral=True, **said)


async def _refuse_late(view, interaction):
    await _past_the_defer(interaction)
    await _refuse(view, interaction, refused=True)


class TestAPickRefusedLate:
    """The client shows a pick until the message is edited, so one turned down would read as taken."""

    @pytest.fixture
    def warned(self, caplog, monkeypatch):
        monkeypatch.setattr(_interaction, "_PICK_UNDONE_WARNED", set())
        caplog.set_level(logging.WARNING, logger="cascadeui")
        return lambda: [r for r in caplog.records if "answered a pick on" in r.getMessage()]

    async def test_the_dropdown_goes_back(self):
        view = await _sent(_refuse_late)
        click = await _click(view, "Blue")

        click.edit_original_response.assert_awaited_once()
        assert click.edit_original_response.await_args.kwargs["view"] is view
        view._message.edit.assert_not_awaited()
        assert view._pick_owed is None

    @pytest.mark.parametrize("through", ["the click", "its message"])
    async def test_a_message_the_callback_edited_itself_is_left_as_it_is(self, through):
        """The view cannot see that edit, so putting the select back would undo it."""

        async def join(view, interaction):
            await _past_the_defer(interaction)
            edit = interaction.edit_original_response
            if through == "its message":
                edit = interaction.message.edit
            await edit(content="You joined Blue.", view=None)
            await _refuse(view, interaction)

        view = await _sent(join)
        click = await _click(view, "Blue")

        edits = click.edit_original_response.await_args_list + view._message.edit.await_args_list
        assert [edit.kwargs for edit in edits] == [{"content": "You joined Blue.", "view": None}]

    async def test_one_nobody_called_refused_is_named_at_debug(self, caplog):
        async def quiet(view, interaction):
            await _past_the_defer(interaction)

        view = await _sent(quiet)
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        click = await _click(view, "Blue")

        click.edit_original_response.assert_not_awaited()
        assert any("still sees it picked" in r.getMessage() for r in caplog.records)

    async def test_one_the_control_itself_refuses_goes_back(self):
        """Somebody else's pick in a select only its owner may use."""
        view = await _sent(_refuse)
        view.owner_only, view.ack_first = False, True
        view.team._button_owner_only = True
        click = await _click(view, "Blue", user_id=999)

        click.edit_original_response.assert_awaited_once()

    async def test_one_a_choice_row_refuses_goes_back(self):
        """A pick under its minimum, made on a screen drawn before the minimum rose."""
        view = await _sent(_refuse)
        view.ack_first = True
        view.team._cascadeui_pick_refusal = lambda values: "it names fewer than the minimum"
        click = await _click(view, "Blue")

        click.edit_original_response.assert_awaited_once()
        assert view._pick_owed is None

    @pytest.mark.parametrize("late", [True, False])
    @pytest.mark.parametrize("refused", [True, False])
    async def test_one_the_views_own_check_refuses_goes_back_when_it_says_so(
        self, refused, late, caplog
    ):
        """Said from ``interaction_check()``, ``refused=True`` was taken and did nothing."""
        caplog.set_level(logging.DEBUG, logger="cascadeui")

        async def never(view, interaction):
            raise AssertionError

        view = await _sent(never)

        async def check(interaction):
            if late:
                await _past_the_defer(interaction)
            await view.respond(interaction, "Staff only.", ephemeral=True, refused=refused)
            return False

        view.interaction_check = check
        click = await _click(view, "Blue")

        answered = click.response.edit_message.await_count
        edited = click.edit_original_response.await_count
        assert (answered, edited) == ((0, int(refused)) if late else (int(refused), 0))
        # Never the channel's, which one person's picks could otherwise use up for everyone.
        view._message.edit.assert_not_awaited()
        assert view._pick_owed is None
        # The log names the way to put it back where nobody took it.
        named = [r for r in caplog.records if "pass refused=True to respond()" in r.getMessage()]
        assert len(named) == (not refused)

    @pytest.mark.parametrize("redraws", [True, False])
    @pytest.mark.parametrize("owner_picks", [True, False])
    async def test_one_refused_beside_another_click_goes_back_once_it_ends(
        self, owner_picks, redraws
    ):
        """It stayed on screen when that click drew nothing. Any number of refusals take one edit."""
        started, done, order = [], asyncio.Event(), []

        async def work(view, interaction):
            # A pick still unacknowledged is answered with the panel, which puts every pick back.
            await _past_the_defer(interaction)
            started.append(interaction)
            await done.wait()
            order.append(interaction.user.id)
            if redraws and len(started) == 1:
                view.count += 1
                await view.redraw()

        view = await _sent(work)

        async def check(interaction):
            if interaction.user.id != 7:
                return True
            await view.respond(interaction, "Staff only.", ephemeral=True, refused=True)
            return False

        view.interaction_check = check
        owners = asyncio.create_task(_click(view, "Red" if owner_picks else None))
        await until(lambda: started)
        # A refused person's click ends at once, and one task waits for them all.
        clicks = [await asyncio.wait_for(_click(view, "Blue", user_id=7), 5) for _ in range(20)]
        await until(lambda: view._turn_ended is not None)
        # The words are out, and another admitted click is ahead of the put-back.
        second = asyncio.create_task(_click(view, user_id=9))
        await until(lambda: view._interaction_lock._waiters)
        assert view._turn_ended is not None and not view._turn_ended.done()
        done.set()
        await asyncio.gather(owners, second)
        await until(lambda: view._refused_at is None and not view._interaction_lock.locked())

        assert len(order) == 2 and order[1] == 9
        for click in clicks:
            click.response.defer.assert_awaited_once()
            click.followup.send.assert_awaited_once()
        edits = sum(click.edit_original_response.await_count for click in clicks)
        assert edits == int(not redraws)
        view._message.edit.assert_not_awaited()
        assert view._refused_at is None and view._turn_ended is None

    @staticmethod
    def _staff_only(view, late=False):
        """Refuse everyone but the owner, as a view's own check does."""

        async def check(interaction):
            if interaction.user.id != 7:
                return True
            if late:
                await _past_the_defer(interaction)
            await view.respond(interaction, "Staff only.", ephemeral=True, refused=True)
            return False

        view.interaction_check = check

    async def test_one_refused_while_a_click_waits_outside_its_turn_goes_back(self):
        """An open modal can hold a click for minutes, and its turn is free meanwhile."""
        waiting, done = asyncio.Event(), asyncio.Event()

        async def work(view, interaction):
            async with view.release_turn():
                waiting.set()
                await done.wait()

        view = await _sent(work)
        self._staff_only(view)
        owners = asyncio.create_task(_click(view))
        await until(waiting.is_set)
        click = await _click(view, "Blue", user_id=7)
        click.edit_original_response.assert_awaited_once()
        done.set()
        await owners

    async def test_one_goes_back_though_a_button_was_refused_meanwhile(self):
        async def never(view, interaction):
            raise AssertionError

        view = await _sent(never)
        self._staff_only(view, late=True)
        pick = make_interaction(message=view._message, user_id=7)
        pick.data = {"component_type": 3, "custom_id": view.team.custom_id, "values": ["Blue"]}

        async def words(*args, **kwargs):
            await _click(view, user_id=7)

        pick.followup.send.side_effect = words
        await view._scheduled_task(view.team, pick)
        pick.edit_original_response.assert_awaited_once()

    async def test_an_edit_the_other_click_made_itself_is_not_undone(self):
        """It put the pick back, and the view's tree would bring the controls back under it."""
        started, done = asyncio.Event(), asyncio.Event()

        async def claim(view, interaction):
            started.set()
            await done.wait()
            await interaction.response.edit_message(content="Claimed.", view=None)

        view = await _sent(claim)
        view.auto_defer_delay = 5
        self._staff_only(view)
        owners = asyncio.create_task(_click(view))
        await until(started.is_set)
        click = await _click(view, "Blue", user_id=7)
        await until(lambda: view._turn_ended is not None)
        done.set()
        await owners
        await until(lambda: view._refused_at is None)
        click.edit_original_response.assert_not_awaited()

    async def test_one_refused_after_the_other_clicks_redraw_goes_back_too(self):
        """An earlier refusal had noted that redraw as the edit that put every pick back."""
        steps = [asyncio.Event() for _ in range(3)]

        async def work(view, interaction):
            await steps[0].wait()
            view.count += 1
            await view.redraw()
            steps[1].set()
            await steps[2].wait()

        view = await _sent(work)
        view.auto_defer_delay = 5
        self._staff_only(view)
        owners = asyncio.create_task(_click(view))
        await until(view._interaction_lock.locked)
        refused = [await _click(view, "Blue", user_id=7)]
        steps[0].set()
        await until(steps[1].is_set)
        refused.append(await _click(view, "Blue", user_id=7))
        steps[2].set()
        await owners
        await until(lambda: view._refused_at is None and not view._interaction_lock.locked())
        assert sum(click.edit_original_response.await_count for click in refused) == 1

    @pytest.mark.parametrize("late", [True, False])
    async def test_putting_one_back_leaves_another_pick_its_redraw(self, late):
        """The edit that put the pick back carried the old panel, and stood for the change after it."""
        waiting, done = asyncio.Event(), asyncio.Event()

        async def work(view, interaction):
            if late:
                await _past_the_defer(interaction)
            async with view.release_turn():
                waiting.set()
                await done.wait()
            # Left to the library to draw.
            view.count = 5
            view.build_ui()

        view = await _sent(work)
        view.auto_defer_delay = 0.02 if late else 5
        self._staff_only(view)
        owners = asyncio.create_task(_click(view, "Red"))
        await until(waiting.is_set)
        refused = await _click(view, "Blue", user_id=7)
        refused.edit_original_response.assert_awaited_once()
        done.set()
        click = await owners
        sent = click.edit_original_response if late else click.response.edit_message
        assert "count 5" in visible_text(sent.await_args.kwargs["view"])

    async def test_one_refused_while_the_panel_reloads_goes_with_the_reload(self):
        """The reload found nothing new and sent nothing, so the pick stayed for good."""
        gate = asyncio.Event()

        class Loaded(_Board):
            slow = False

            async def on_load(self):
                if self.slow:
                    await gate.wait()

        async def never(view, interaction):
            raise AssertionError

        view = Loaded(work=never, interaction=make_interaction())
        await view.send()
        view._message.edit.reset_mock()
        self._staff_only(view)
        view.slow = True
        reload = asyncio.create_task(view.reload())
        await until(view._another_task_renders)
        await _click(view, "Blue", user_id=7)
        gate.set()
        await reload
        view._message.edit.assert_awaited_once()

    async def test_a_put_back_discord_holds_does_not_hold_the_next_click(self):
        ran = []

        async def work(view, interaction):
            ran.append(interaction)

        view = await _sent(work)
        self._staff_only(view, late=True)
        pick = make_interaction(message=view._message, user_id=7)
        pick.data = {"component_type": 3, "custom_id": view.team.custom_id, "values": ["Blue"]}

        async def held(**kwargs):
            await asyncio.sleep(60)

        pick.edit_original_response.side_effect = held
        refused = asyncio.create_task(view._scheduled_task(view.team, pick))
        await until(lambda: pick.edit_original_response.await_count)
        await asyncio.wait_for(_click(view), 5)
        assert len(ran) == 1
        await refused

    async def test_a_pick_still_owed_does_not_take_the_next_buttons_modal(self):
        """A slow pick only replied, and the next button's refresh took the answer its modal needed."""
        opened = []

        async def work(view, interaction):
            if interaction.data.get("values"):
                await _past_the_defer(interaction)
                await view.respond(interaction, "Noted.", ephemeral=True)
                return
            await view.refresh()
            modal = Modal("Why?", [TextInput("Reason")])
            opened.append(await view.open_modal(interaction, modal))

        view = await _sent(work)
        await _click(view, "Red")
        assert view._pick_owed is not None
        view.auto_defer_delay = 5
        await _click(view)
        assert opened == [True]

    async def test_a_pick_still_owed_goes_back_with_the_next_buttons_answer(self):
        async def work(view, interaction):
            if interaction.data.get("values"):
                await _past_the_defer(interaction)
                await view.respond(interaction, "Noted.", ephemeral=True)
                return
            await view.refresh()

        view = await _sent(work)
        await _click(view, "Red")
        view.auto_defer_delay = 5
        click = await _click(view)
        click.response.edit_message.assert_awaited_once()
        assert view._pick_owed is None

    async def test_one_refused_late_goes_back_past_an_earlier_pick_still_owed(self):
        """A slow pick that only replied left its redraw owed, and no later refusal was put back."""

        async def reply(view, interaction):
            await _past_the_defer(interaction)
            await view.respond(interaction, "Noted.", ephemeral=True)

        view = await _sent(reply)
        await _click(view, "Red")
        assert view._pick_owed is not None

        async def check(interaction):
            await _past_the_defer(interaction)
            await view.respond(interaction, "Staff only.", ephemeral=True, refused=True)
            return False

        view.interaction_check = check
        click = await _click(view, "Blue")
        click.edit_original_response.assert_awaited_once()

    async def test_a_restored_panel_not_drawn_yet_is_left_as_it_is(self):
        """A stranger's pick replaced the old screen with the view's own first tree."""

        async def never(view, interaction):
            raise AssertionError

        view = await _sent(never)

        async def check(interaction):
            await view.respond(interaction, "Staff only.", ephemeral=True, refused=True)
            return False

        view.interaction_check = check
        view._restored_unrendered = lambda: True
        click = await _click(view, "Blue")
        click.response.edit_message.assert_not_awaited()
        view._message.edit.assert_not_awaited()

    @pytest.mark.parametrize("late", [True, False])
    async def test_one_a_modals_own_check_refuses_goes_back(self, late):
        opened = []

        class Asked(Modal):
            auto_defer_delay = 0.02

            async def interaction_check(self, interaction):
                if late:
                    await _past_the_defer(interaction)
                await self.respond(interaction, "Not now.", ephemeral=True, refused=True)
                return False

        async def ask(view, interaction):
            opened.append(Asked("Why?", [TextInput("Reason", required=False)]))
            await view.open_modal(interaction, opened[0])

        view = await _sent(ask)
        await _click(view, "Blue")
        submission = make_interaction(message=view._message)
        submission.type = discord.InteractionType.modal_submit
        await opened[0]._scheduled_task(submission, [], {})

        answered = submission.response.edit_message.await_count
        edited = submission.edit_original_response.await_count
        assert (answered, edited) == ((0, 1) if late else (1, 0))
        assert view._pick_owed is None

    async def test_one_refused_as_its_modal_is_submitted_waits_for_another_click(self):
        """Another person's click ran and drew nothing, so the pick stayed on screen."""
        opened, started, done = [], asyncio.Event(), asyncio.Event()

        async def work(view, interaction):
            if interaction.data.get("values"):
                opened.append(Modal("Why?", [TextInput("Reason", required=False)]))
                await view.open_modal(interaction, opened[0])
                return
            started.set()
            await done.wait()

        view = await _sent(work)
        view.owner_only = False
        await _click(view, "Blue", user_id=7)
        other = asyncio.create_task(_click(view))
        await until(started.is_set)

        async def check(interaction):
            await view.respond(interaction, "Not now.", ephemeral=True, refused=True)
            return False

        view.interaction_check = check
        submission = make_interaction(message=view._message, user_id=7)
        submission.type = discord.InteractionType.modal_submit
        await asyncio.wait_for(opened[0]._scheduled_task(submission, [], {}), 5)
        submission.followup.send.assert_awaited_once()
        submission.edit_original_response.assert_not_awaited()
        done.set()
        await other
        await until(lambda: submission.edit_original_response.await_count)
        assert submission.edit_original_response.await_count == 1

    @pytest.mark.parametrize("then", ["returns", "raises", "closes"])
    @pytest.mark.parametrize("through", ["view", "modal"])
    @pytest.mark.parametrize("refused", [True, False])
    async def test_one_a_modal_it_opened_refuses_late_goes_back(self, refused, through, then):
        opened = []

        async def save(submission, values):
            await _past_the_defer(submission)
            replier = view if through == "view" else opened[0]
            await replier.respond(submission, "Full.", ephemeral=True, refused=refused)
            if then == "raises":
                raise LookupError
            if then == "closes":
                await view.exit(delete_message=False)

        async def ask(view, interaction):
            opened.append(Modal("Why?", [TextInput("Reason", required=False)], callback=save))
            await view.open_modal(interaction, opened[0])

        view = await _sent(ask)
        await _click(view, "Blue")
        submission = make_interaction(message=view._message)
        submission.type = discord.InteractionType.modal_submit
        opened[0].auto_defer_delay = 0.02
        with pytest.raises(LookupError) if then == "raises" else contextlib.nullcontext():
            await opened[0].on_submit(submission)

        # A close puts the pick back itself, in one edit.
        edits = 1 if then == "closes" else int(refused)
        assert submission.edit_original_response.await_count == edits
        if then != "closes":
            assert (view._pick_owed is None) is refused

    async def test_every_respond_takes_refused(self):
        """A modal's and a dynamic button's raised ``TypeError``, so the person read an error."""

        class Vote(DynamicPersistentButton, template=r"late_edits_vote"):
            def __init__(self):
                super().__init__(discord.ui.Button(label="Vote", custom_id="late_edits_vote"))

        for owner in (Modal("Why?", [TextInput("Reason")]), Vote()):
            click = make_interaction()
            await owner.respond(click, "Full.", refused=True)
            click.response.send_message.assert_awaited_once()
            with pytest.raises(TypeError, match="refused"):
                await owner.respond(make_interaction(), "Full.", refused="yes")

    async def test_an_embed_panel_keeps_its_embed_and_builds_nothing(self):
        built = []

        class Embedded(StatefulView):
            auto_defer_delay = 0.02

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                options = [discord.SelectOption(label="Red"), discord.SelectOption(label="Blue")]
                self.team = StatefulSelect(custom_id="team", options=options, callback=self.pick)
                self.add_item(self.team)

            def build_ui(self):
                built.append(1)
                return {"embed": discord.Embed(title="Teams")}

            async def pick(self, interaction):
                await _refuse_late(self, interaction)

        view = Embedded(interaction=make_interaction())
        await view.send()
        built.clear()
        click = await _click(view, "Blue")

        assert click.edit_original_response.await_args.kwargs.keys() <= {"view", "allowed_mentions"}
        assert built == []

    async def test_a_pick_its_callback_drew_is_edited_once(self):
        view = await _sent(_count_late)
        click = await _click(view, "Blue")

        click.edit_original_response.assert_awaited_once()

    async def test_a_toggle_refused_late_sends_nothing(self):
        """Its label never changed on the client, so there is nothing to put back."""
        view = await _sent(_refuse_late)
        view.owner_only, view.ack_first = False, True
        view.go = ToggleButton("Alerts", callback=view._run, custom_id="alerts", owner_only=True)
        view.add_item(ActionRow(view.go))
        await view.refresh()
        view._message.edit.reset_mock()
        click = await _click(view, user_id=999)

        assert not view.go.is_toggled
        click.edit_original_response.assert_not_awaited()
        view._message.edit.assert_not_awaited()

    async def test_the_log_asks_about_a_pick_nobody_said_was_refused(self, warned):
        view = await _sent(_refuse)
        await _click(view, "Blue")

        assert len(warned()) == 1 and "refused=True" in warned()[0].getMessage()

    @pytest.mark.parametrize("late", [False, True])
    async def test_refused_true_keeps_the_log_quiet(self, late, warned):
        async def refuse(view, interaction):
            if late:
                await _past_the_defer(interaction)
            await view.respond(interaction, "That team is full.", ephemeral=True, refused=True)

        view = await _sent(refuse)
        click = await _click(view, "Blue")

        assert not warned()
        sent = click.followup.send.await_args.kwargs
        assert "refused" not in sent
        # It speaks for that pick alone.
        view.work = _refuse
        await _click(view, "Blue")
        assert len(warned()) == 1

    async def test_refused_takes_a_bool(self):
        view = await _sent(_refuse)
        with pytest.raises(TypeError, match="refused"):
            await view.respond(make_interaction(), "Full.", refused="yes")
