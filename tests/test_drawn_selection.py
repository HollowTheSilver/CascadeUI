"""Tests for what ``state_selector()`` is compared with: the value a view's message was drawn from.

It was the value at the last action the view heard. That is nothing before the
first one, so the first action redrew every open panel, and it is not what the
message shows after a redraw the view made itself or an edit that failed. It is
now forgotten wherever the message may show another, and the first action
redraws the panels that changed before the rest.
"""

# // ========================================( Modules )======================================== // #


import asyncio
import random
from unittest.mock import MagicMock

import discord
import pytest
from discord.ui import TextDisplay
from helpers import make_interaction, until

from cascadeui import (
    FormField,
    FormView,
    LeaderboardLayoutView,
    MenuView,
    PaginatedLayoutView,
    PaginatedView,
    StatefulLayoutView,
    StatefulView,
    TabLayoutView,
    TabView,
    WizardLayoutView,
    WizardView,
    access_slot,
    card,
    cascade_reducer,
    get_store,
    read_slot,
)
from cascadeui.testing import flush_notifications
from cascadeui.views import _tree

# // ========================================( Helpers )======================================== // #


def _set_score(action, state):
    access_slot(state, "scores", "match")["n"] = action["payload"]["n"]
    return state


@pytest.fixture(autouse=True)
def _reducers():
    """``HEARD`` and ``UNHEARD`` set the score; the panels subscribe to the first and to ``NOTHING``."""
    for name in ("HEARD", "UNHEARD"):
        cascade_reducer(name)(_set_score)
    cascade_reducer("NOTHING")(lambda action, state: state)


@pytest.fixture(autouse=True)
def retried_at_once(monkeypatch):
    monkeypatch.setattr(_tree, "_RETRY_SECONDS", 0)


class _Panel(StatefulLayoutView):
    subscribed_actions = {"HEARD", "NOTHING"}
    instance_limit = None
    timeout = None

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.runs = 0

    def score(self, state):
        return read_slot(state, "scores", "match", "n", default=0)

    def state_selector(self, state):
        return self.score(state)

    def build_ui(self):
        self.clear_items()
        self.add_item(card(f"score {self.score(self.state_store.state)}"))

    async def on_state_changed(self, state):
        self.runs += 1
        await super().on_state_changed(state)


class _Loaded(_Panel):
    """Keeps what ``on_load()`` read and draws it later, the shape ``on_load()`` is for."""

    waits = staticmethod(lambda: 0)
    broken = False

    async def on_load(self):
        self.loaded = self.score(self.state_store.state)
        for _ in range(self.waits()):
            await asyncio.sleep(0)
        if self.broken:
            raise ConnectionError("database down")

    def build_ui(self):
        self.clear_items()
        self.add_item(card(f"score {self.loaded}"))

    async def on_state_changed(self, state):
        self.runs += 1
        await self.reload()


class _Keeps(_Panel):
    """Keeps the value on itself, filled as it is made and at each state render."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.kept = self.score(self.state_store.state)

    def build_ui(self):
        self.clear_items()
        self.add_item(card(f"score {self.kept}"))

    async def on_state_changed(self, state):
        self.kept = self.score(state)
        await super().on_state_changed(state)


class _Catches(_Panel):
    """Catches what its own redraw raises, so the state render ends as if it had worked."""

    broken = False

    def build_ui(self):
        if self.broken:
            raise ConnectionError("database down")
        super().build_ui()

    async def on_state_changed(self, state):
        try:
            await super().on_state_changed(state)
        except (discord.HTTPException, ConnectionError):
            pass


class _Slow(_Panel):
    """Reads the state, then waits before it draws."""

    waits = staticmethod(lambda: 0)

    async def build_ui(self):
        n = self.score(self.state_store.state)
        for _ in range(self.waits()):
            await asyncio.sleep(0)
        self.clear_items()
        self.add_item(card(f"score {n}"))


class _ByHand(_Panel):
    """Changes its items in ``on_state_changed()`` without ``build_ui()``."""

    async def on_state_changed(self, state):
        self.runs += 1
        label = next(i for i in self.walk_children() if isinstance(i, TextDisplay))
        label.content = f"score {self.score(state)}"
        await self.refresh()


def _down():
    return discord.HTTPException(MagicMock(status=500, reason="down"), "down")


def _text(view):
    return "".join(i.content for i in view.walk_children() if isinstance(i, TextDisplay))


class _Message:
    """What one message shows: the text of the last tree posted or edited in, kept as it went out."""

    def __init__(self, interaction, *, wait=lambda: 0, fails=lambda: False):
        self.shows = None
        self._wait, self._fails = wait, fails
        self.mock = interaction.original_response.return_value
        interaction.response.send_message.side_effect = self.post
        self.mock.edit.side_effect = self.edit

    async def post(self, *args, view=None, **kwargs):
        for _ in range(self._wait()):
            await asyncio.sleep(0)
        if view is not None:
            self.shows = _text(view)

    async def edit(self, *args, view=None, **kwargs):
        text = None if view is None else _text(view)
        for _ in range(self._wait()):
            await asyncio.sleep(0)
        if self._fails():
            raise discord.HTTPException(MagicMock(status=500, reason="down"), "down")
        if text is not None:
            self.shows = text
        return self.mock


async def _sent(cls=_Panel, **kwargs):
    interaction = make_interaction()
    message = _Message(interaction, **kwargs)
    view = cls(interaction=interaction)
    await view.send()
    # Its first action, which redraws it whatever its value.
    await _dispatch("NOTHING")
    view.runs = 0
    return view, message


async def _dispatch(name, n=None):
    await get_store().dispatch(name, {"n": n})
    await flush_notifications()


# // ========================================( First Action )======================================== // #


class TestTheFirstAction:
    async def test_each_is_redrawn_once_and_then_the_one_that_changed(self):
        """What a panel was given can be older than the state, so the first action redraws it to be sure."""

        class Board(_Panel):
            def score(self, state):
                return read_slot(state, "scores", self.match, "n", default=0)

        panels = []
        for match in ("match", *range(20)):
            board = type("Board", (Board,), {"match": match})
            panels.append(board(interaction=make_interaction(user_id=len(panels) + 1)))
            await panels[-1].send()
        for panel in panels:
            panel.runs = 0

        await _dispatch("HEARD", 3)
        assert [panel.runs for panel in panels] == [1] * 21
        await _dispatch("HEARD", 4)
        assert [panel.runs for panel in panels] == [2] + [1] * 20

    async def test_a_selector_that_raises_leaves_the_first_action_to_redraw(self):
        class Broken(_Panel):
            broken = True

            def state_selector(self, state):
                if self.broken:
                    raise KeyError("scores")
                return self.score(state)

        view, _ = await _sent(Broken)
        await _dispatch("NOTHING")
        assert view.runs == 1


# // ========================================( What the Message Shows )======================================== // #


class TestTheNextActionIsComparedWithTheMessage:
    async def test_a_value_changed_and_changed_back_is_redrawn(self):
        """Drawn from 1 by the view's own redraw, then set back to what the last action it heard had."""
        view, message = await _sent()
        await _dispatch("HEARD", 0)
        await _dispatch("UNHEARD", 1)
        await view.redraw()
        assert message.shows == "score 1"
        await _dispatch("UNHEARD", 0)
        await _dispatch("NOTHING")
        assert message.shows == "score 0"

    async def test_a_redraw_that_matches_the_message_counts_as_drawn(self):
        """The action's 2 was gone before the view drew, so 0 is on the message and 2 is a change."""
        view, message = await _sent()
        store = get_store()
        await _dispatch("UNHEARD", 0)
        await store.dispatch("HEARD", {"n": 2})
        store.state["application"]["scores"]["match"]["n"] = 0
        await flush_notifications()
        assert message.shows == "score 0"
        await _dispatch("UNHEARD", 2)
        await _dispatch("NOTHING")
        assert message.shows == "score 2"

    async def test_an_edit_that_failed_is_tried_again_at_the_next_action(self):
        failing = [False]
        view, message = await _sent(fails=lambda: failing[0])
        failing[0] = True
        await _dispatch("HEARD", 4)
        assert message.shows == "score 0"
        failing[0] = False
        await _dispatch("NOTHING")
        assert message.shows == "score 4"

    async def test_a_build_that_raised_is_tried_again_at_the_next_action(self):
        class Flaky(_Panel):
            broken = False

            def build_ui(self):
                super().build_ui()
                if self.broken:
                    raise ConnectionError("database down")

        view, message = await _sent(Flaky)
        view.broken = True
        await _dispatch("HEARD", 4)
        view.broken = False
        await _dispatch("NOTHING")
        assert message.shows == "score 4"

    async def test_a_build_never_sent_changes_nothing(self):
        """A callback can draw and raise before its refresh(); the message still shows the old value."""
        view, message = await _sent()
        await _dispatch("HEARD", 0)
        await _dispatch("UNHEARD", 4)
        view.build_ui()
        await _dispatch("NOTHING")
        assert message.shows == "score 4"

    async def test_a_tree_sent_after_its_rebuild_raised_is_not_taken_for_the_new_value(self):
        class Flaky(_Panel):
            broken = False

            def build_ui(self):
                super().build_ui()
                if self.broken:
                    raise ConnectionError("database down")

        view, message = await _sent(Flaky)
        view.broken = True
        await _dispatch("UNHEARD", 4)
        with pytest.raises(ConnectionError):
            view.build_ui()
        view.broken = False
        view.add_item(TextDisplay("!"))
        await view.refresh()
        assert message.shows == "score 0!"
        await _dispatch("NOTHING")
        assert message.shows == "score 4"

    async def test_a_panel_changed_by_hand_is_compared_with_what_it_drew(self):
        """An on_state_changed() may change its items without build_ui()."""
        view, message = await _sent(_ByHand)
        for n in (1, 0, 2, 0):
            await _dispatch("HEARD", n)
            assert message.shows == f"score {n}"
        view.runs = 0
        await _dispatch("NOTHING")
        assert view.runs == 0

    async def test_an_item_a_callback_changed_is_redrawn_when_the_value_goes_back(self):
        view, message = await _sent()
        await _dispatch("UNHEARD", 3)
        label = next(i for i in view.walk_children() if isinstance(i, TextDisplay))
        label.content = "score 3"
        await view.refresh()
        await _dispatch("UNHEARD", 0)
        # Another item changed since still ships the one that shows 3.
        view.add_item(TextDisplay("!"))
        await view.refresh()
        assert message.shows == "score 3!"
        await _dispatch("NOTHING")
        assert message.shows == "score 0"

    async def test_a_tab_switched_to_is_redrawn_when_the_value_goes_back(self):
        """A tab is drawn by its builder, not by build_ui()."""

        class Tabs(TabLayoutView):
            subscribed_actions = {"HEARD", "NOTHING"}
            instance_limit = timeout = None
            runs = 0

            def __init__(self, **kwargs):
                super().__init__(tabs={"One": self.page, "Two": self.page}, **kwargs)

            def score(self):
                return read_slot(self.state_store.state, "scores", "match", "n", default=0)

            async def page(self):
                return [card(f"score {self.score()}")]

            def state_selector(self, state):
                return self.score()

            async def on_state_changed(self, state):
                self.runs += 1
                await super().on_state_changed(state)

        view, message = await _sent(Tabs)
        await _dispatch("NOTHING")
        assert view.runs == 0
        await _dispatch("UNHEARD", 7)
        await view.show_tab("Two")
        assert message.shows == "score 7"
        await _dispatch("UNHEARD", 0)
        await _dispatch("NOTHING")
        assert message.shows == "score 0"


class TestAPanelThatDrawsWhatItKept:
    """Its tree holds what it read earlier, which can be older than the state it is drawn beside."""

    @pytest.mark.parametrize("shape", [_Loaded, _Keeps])
    async def test_a_redraw_of_what_it_kept_does_not_count_as_the_new_value(self, shape):
        view, message = await _sent(shape)
        await _dispatch("HEARD", 1)
        await _dispatch("HEARD", 0)
        await _dispatch("UNHEARD", 6)
        await view.redraw()
        assert message.shows == "score 0"
        await _dispatch("NOTHING")
        assert message.shows == "score 6"

    async def test_a_load_that_drew_nothing_is_not_a_draw(self):
        """load() reads anew and leaves the tree as it was drawn; the refresh() after it ships that tree."""
        view, message = await _sent(_Loaded)
        await _dispatch("HEARD", 0)
        await _dispatch("UNHEARD", 6)
        await _dispatch("HEARD", 6)
        view.loaded = 0
        view.build_ui()
        await _dispatch("UNHEARD", 0)
        view.build_ui()
        await _dispatch("UNHEARD", 6)
        await view.load()
        view.add_item(TextDisplay("!"))
        await view.refresh()
        assert message.shows == "score 0!"
        await _dispatch("NOTHING")
        assert message.shows == "score 6"

    async def test_a_load_that_hid_its_failure_does_not_count_as_the_new_value(self):
        class Quiet(_Loaded):
            async def on_load(self):
                if not self.broken:
                    await super().on_load()

        view, message = await _sent(Quiet)
        await _dispatch("HEARD", 1)
        view.broken = True
        await _dispatch("UNHEARD", 4)
        await view.reload()
        assert message.shows == "score 1"
        view.broken = False
        await _dispatch("NOTHING")
        assert message.shows == "score 4"

    async def test_a_handler_that_does_not_load_again_is_not_run_at_every_action(self):
        """Its load is older than what it shows for good, which is its author's choice."""

        class LoadsOnce(_Panel):
            async def on_load(self):
                self.title = "Match"

        view, message = await _sent(LoadsOnce)
        await _dispatch("HEARD", 3)
        assert message.shows == "score 3"
        view.runs = 0
        for _ in range(3):
            await _dispatch("NOTHING")
        assert view.runs == 0

    async def test_a_load_that_failed_is_tried_again(self):
        """The redraw in between draws what the panel had, beside a newer state."""
        view, message = await _sent(_Loaded)
        view.broken = True
        await _dispatch("HEARD", 6)
        view.broken, view.loaded = False, 0
        await view.redraw()
        await _dispatch("NOTHING")
        assert message.shows == "score 6"


class TestADrawThatDidNotReachTheMessage:
    async def test_a_send_that_failed_leaves_the_old_message_to_the_next_action(self):
        """Sent again, a view stays on its message when the new post fails."""

        class Early(_Panel):
            async def on_load(self):
                self.build_ui()

        view, message = await _sent(Early)
        await _dispatch("HEARD", 0)
        await _dispatch("UNHEARD", 4)
        for post in (view.interaction.response.send_message, view.interaction.followup.send):
            post.side_effect = _down()
        with pytest.raises(discord.HTTPException):
            await view.send()
        assert message.shows == "score 0"
        await _dispatch("NOTHING")
        assert message.shows == "score 4"

    async def test_a_failed_edit_the_handler_caught_is_tried_again(self):
        view, message = await _sent(_Catches)
        lands = message.mock.edit.side_effect
        message.mock.edit.side_effect = _down()
        await _dispatch("HEARD", 4)
        message.mock.edit.side_effect = lands
        assert message.shows == "score 0"
        await _dispatch("NOTHING")
        assert message.shows == "score 4"

    async def test_a_failed_send_after_a_failed_edit_is_not_what_the_message_shows(self):
        view, message = await _sent(_Catches)
        lands = message.mock.edit.side_effect
        message.mock.edit.side_effect = _down()
        await _dispatch("HEARD", 4)
        for post in (view.interaction.response.send_message, view.interaction.followup.send):
            post.side_effect = _down()
        with pytest.raises(discord.HTTPException):
            await view.send()
        message.mock.edit.side_effect = lands
        assert message.shows == "score 0"
        await _dispatch("NOTHING")
        assert message.shows == "score 4"

    async def test_a_build_error_the_handler_caught_leaves_the_old_tree(self):
        view, message = await _sent(_Catches)
        view.broken = True
        await _dispatch("HEARD", 4)
        view.broken = False
        view.add_item(TextDisplay("!"))
        await view.refresh()
        assert message.shows == "score 0!"
        await _dispatch("NOTHING")
        assert message.shows == "score 4"

    async def test_a_value_that_went_back_during_a_redraw_is_drawn(self):
        """The redraw began on 6, whatever the value is by the time it is sent."""
        gate = asyncio.Event()
        gate.set()

        class Gated(_Panel):
            async def build_ui(self):
                n = self.score(self.state_store.state)
                await gate.wait()
                self.clear_items()
                self.add_item(card(f"score {n}"))

        view, message = await _sent(Gated)
        await _dispatch("UNHEARD", 6)
        gate.clear()
        redrawing = asyncio.create_task(view.redraw())
        for _ in range(5):
            await asyncio.sleep(0)
        await _dispatch("UNHEARD", 0)
        gate.set()
        await redrawing
        assert message.shows == "score 6"
        await _dispatch("NOTHING")
        assert message.shows == "score 0"

    async def test_a_value_that_went_back_during_a_state_render_by_hand_is_drawn(self):
        """The render asked for at 1 began on 2, and its edit left once the value was 1 again."""

        class Queued(_ByHand):
            async def on_state_changed(self, state):
                self.runs += 1
                label = next(i for i in self.walk_children() if isinstance(i, TextDisplay))
                label.content = f"score {self.score(state)}"
                if self.score(state) == 2:
                    await get_store().dispatch("UNHEARD", {"n": 1})
                await self.refresh()

        view, message = await _sent(Queued)
        # The action's render waits for a turn, and the value moves on meanwhile.
        store = get_store()
        await asyncio.gather(store.dispatch("HEARD", {"n": 1}), store.dispatch("UNHEARD", {"n": 2}))
        await flush_notifications()
        assert message.shows == "score 2"
        await _dispatch("NOTHING")
        assert message.shows == "score 1"

    async def test_a_returned_coroutine_counts_from_the_call_that_made_it(self):
        class Returned(_Panel):
            def build_ui(self):
                n = self.score(self.state_store.state)

                async def draw():
                    self.clear_items()
                    self.add_item(card(f"score {n}"))

                return draw()

        view, message = await _sent(Returned)
        await _dispatch("UNHEARD", 5)
        drawing = view.build_ui()
        await _dispatch("UNHEARD", 0)
        await drawing
        await view.refresh()
        assert message.shows == "score 5"
        await _dispatch("NOTHING")
        assert message.shows == "score 0"

    @pytest.mark.parametrize("shape", [_Slow, _ByHand])
    async def test_a_cancelled_state_render_is_run_again(self, shape):
        class Slow(shape):
            waits = staticmethod(lambda: 5)

            async def on_state_changed(self, state):
                self.runs += 1
                for _ in range(5):
                    await asyncio.sleep(0)
                await super().on_state_changed(state)

        view, message = await _sent(Slow)
        acting = asyncio.create_task(view.dispatch("HEARD", {"n": 5}))
        for _ in range(1000):
            if view.runs:
                break
            await asyncio.sleep(0)
        assert view.runs
        acting.cancel()
        await asyncio.gather(acting, return_exceptions=True)
        assert message.shows == "score 0"
        await _dispatch("NOTHING")
        assert message.shows == "score 5"

    @pytest.mark.parametrize("refreshed", [False, True])
    async def test_a_handler_that_raised_is_run_again(self, refreshed):
        """What it drew from is not known either, so a refresh() in between does not count."""

        class Flaky(_ByHand):
            broken = False

            async def on_state_changed(self, state):
                if self.broken:
                    raise ConnectionError("database down")
                await super().on_state_changed(state)

        view, message = await _sent(Flaky)
        view.broken = True
        await _dispatch("HEARD", 4)
        view.broken = False
        if refreshed:
            view.add_item(TextDisplay("!"))
            await view.refresh()
            assert message.shows == "score 0!"
        await _dispatch("NOTHING")
        assert message.shows == ("score 4!" if refreshed else "score 4")

    async def test_a_postponed_reload_that_failed_is_run_again(self):
        """It runs at the end of the cooldown, after the action's own render is over."""

        class Cooling(_Loaded):
            refresh_cooldown_ms = 50
            failed = False

            async def on_load(self):
                self.failed = self.broken
                await super().on_load()

        view, message = await _sent(Cooling)
        await _dispatch("HEARD", 1)
        view.broken = True
        await _dispatch("HEARD", 2)
        await until(lambda: view.failed)
        await flush_notifications()
        view.broken = False
        await _dispatch("NOTHING")
        await until(lambda: message.shows == "score 2")

    @pytest.mark.parametrize("status, requests", [(403, 1), (500, 4)])
    async def test_a_refusal_discord_repeats_is_not_asked_for_again(self, status, requests):
        """Each 403 counts against the requests Discord lets a bot get wrong."""
        view, message = await _sent()
        asked = []

        async def refuse(*args, **kwargs):
            asked.append(1)
            raise discord.HTTPException(MagicMock(status=status, reason="refused"), "refused")

        message.mock.edit.side_effect = refuse
        await _dispatch("HEARD", 1)
        for _ in range(3):
            await _dispatch("NOTHING")
        assert len(asked) == requests

    async def test_a_view_that_hears_nothing_never_asks_its_selector(self):
        asked = []

        class Deaf(_Panel):
            subscribed_actions = frozenset()

            def state_selector(self, state):
                asked.append(1)

        view, _ = await _sent(Deaf)
        await view.redraw()
        assert asked == []

    async def test_a_closed_view_leaves_nothing_in_the_store(self):
        view, _ = await _sent()
        assert view.id in get_store()._last_selected
        await view.exit()
        view.build_ui()
        await view.refresh()
        assert view.id not in get_store()._last_selected


class _Counting:
    """The selector and the count of state renders, for a pattern class."""

    subscribed_actions = {"HEARD", "NOTHING"}
    instance_limit = timeout = None
    runs = 0

    def state_selector(self, state):
        return read_slot(state, "scores", "match", "n", default=0)

    async def on_state_changed(self, state):
        self.runs += 1
        await super().on_state_changed(state)


async def _embed(*args):
    n = read_slot(get_store().state, "scores", "match", "n", default=0)
    return discord.Embed(description=f"score {n}")


async def _tabs(interaction):
    cls = type("Tabs", (_Counting, TabView), {})
    return cls(tabs={"One": _embed, "Two": _embed}, interaction=interaction)


async def _wizard(interaction):
    cls = type("Wizard", (_Counting, WizardView), {})
    return cls(steps=[{"name": "One", "builder": _embed}], interaction=interaction)


async def _form(interaction):
    cls = type("Form", (_Counting, FormView), {"title": "Form"})
    return cls(fields=[FormField(id="name", label="Name")], interaction=interaction)


async def _menu(interaction):
    cls = type("Menu", (_Counting, MenuView), {})
    return cls(categories=[{"label": "One", "view": StatefulView}], interaction=interaction)


async def _pages(interaction):
    cls = type("Pages", (_Counting, PaginatedView), {})
    return await cls.from_data([1, 2, 3], per_page=1, formatter=_embed, interaction=interaction)


async def _v2_pages(interaction):
    cls = type("Pages", (_Counting, PaginatedLayoutView), {})
    return await cls.from_data(
        [1, 2, 3], per_page=1, formatter=lambda chunk: [card("page")], interaction=interaction
    )


class TestThePatterns:
    @pytest.mark.parametrize("make", [_tabs, _wizard, _form, _menu, _pages, _v2_pages])
    async def test_each_is_redrawn_once_and_then_when_it_changed(self, make):
        view = await make(make_interaction())
        await view.send()
        for _ in range(3):
            await _dispatch("NOTHING")
        assert view.runs == 1
        await _dispatch("HEARD", 2)
        assert view.runs == 2

    @pytest.mark.parametrize(
        "base, move",
        [
            (TabLayoutView, "redraw"),
            (TabLayoutView, "show_tab"),
            (TabView, "redraw"),
            (WizardLayoutView, "redraw"),
            (WizardLayoutView, "show_step"),
            (WizardView, "redraw"),
            (LeaderboardLayoutView, "redraw"),
            (LeaderboardLayoutView, "rebuild_pages"),
        ],
    )
    async def test_a_value_that_went_back_while_a_builder_ran(self, base, move):
        """The builder had read the value before the draw noted which one it began with."""
        read = []

        async def text():
            n = read_slot(get_store().state, "scores", "match", "n", default=0)
            read.append(n)
            if n:
                await get_store().dispatch("UNHEARD", {"n": 0})
            return f"score {n}"

        async def build():
            words = await text()
            return discord.Embed(description=words) if base in (TabView, WizardView) else words

        class Board(_Counting, base):
            async def get_entries(self):
                return [(1, {"score": await text()})]

        if issubclass(base, LeaderboardLayoutView):
            view = Board(interaction=make_interaction())
        elif issubclass(base, (TabView, TabLayoutView)):
            view = Board(tabs={"One": build, "Two": build}, interaction=make_interaction())
        else:
            steps = [{"name": name, "builder": build} for name in ("One", "Two")]
            view = Board(steps=steps, interaction=make_interaction())
        await view.send()
        await _dispatch("NOTHING")
        view.runs = 0
        await _dispatch("UNHEARD", 6)
        await (getattr(view, move)(1) if move.startswith("show") else getattr(view, move)())
        assert read[-1] == 6

        await _dispatch("NOTHING")
        assert view.runs == 1
        assert read[-1] == 0

    @pytest.mark.parametrize(
        "base, route",
        [
            (TabView, "sent again"),
            (WizardView, "sent again"),
            (PaginatedView, "sent again"),
            (TabLayoutView, "sent again"),
            (TabView, "drawn again"),
            (TabView, "put back"),
        ],
    )
    async def test_a_value_that_went_back_as_the_content_was_made(self, base, route):
        """A V1 panel's content is made for the send or the edit, outside any draw of its tree."""
        read, going_back = [], []

        async def build(*chunk):
            read.append(read_slot(get_store().state, "scores", "match", "n", default=0))
            if going_back:
                going_back.clear()
                await get_store().dispatch("UNHEARD", {"n": 0})
            text = f"score {read[-1]}"
            return card(text) if base is TabLayoutView else discord.Embed(description=text)

        async def fetch(offset, limit):
            return [1]

        cls = type("Sent", (_Counting, base), {})
        made = {"interaction": make_interaction()}
        if base is PaginatedView:
            view = cls.from_cursor(fetch, total=1, per_page=1, formatter=build, **made)
        elif base is WizardView:
            view = cls(steps=[{"name": "One", "builder": build}], **made)
        else:
            view = cls(tabs={"One": build}, **made)
        await view.send()
        await _dispatch("NOTHING")
        view.runs = 0
        await _dispatch("UNHEARD", 6)
        going_back.append(True)
        if base is PaginatedView:
            view.pages = [None]
        if route == "sent again":
            await view.send()
        elif route == "drawn again":
            await view._send_current_render()
        else:
            await view._reclaim_message(render=False)
        assert 6 in read

        await _dispatch("NOTHING")
        assert view.runs == 1

    async def test_a_bot_may_keep_a_selection_of_its_own(self):
        """The library's own reader of ``state_selector()`` goes by a longer name than ``_selection``."""

        class Picker(_Panel):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self._selection = ["one"]

        view, message = await _sent(Picker)
        await _dispatch("HEARD", 3)
        assert message.shows == "score 3"

    @pytest.mark.parametrize("by", ["refresh_data", "a page turn", "a V2 page and a redraw"])
    async def test_a_value_that_went_back_while_a_page_was_made(self, by):
        shown = []

        async def format_page(chunk):
            shown.append(read_slot(get_store().state, "scores", "match", "n", default=0))
            if shown[-1]:
                await get_store().dispatch("UNHEARD", {"n": 0})
            text = f"score {shown[-1]}"
            return [card(text)] if "V2" in by else discord.Embed(description=text)

        async def fetch(offset, limit):
            return [1]

        cls = type("Pages", (_Counting, PaginatedLayoutView if "V2" in by else PaginatedView), {})
        made = dict(per_page=1, formatter=format_page, interaction=make_interaction())
        if by == "refresh_data":
            view = await cls.from_data([1], **made)
        else:
            view = cls.from_cursor(fetch, total=2, **made)
        await view.send()
        # Given its pages, it is drawn at the first action whatever they hold.
        await _dispatch("NOTHING")
        view.runs = 0
        await _dispatch("UNHEARD", 6)
        await (view.refresh_data([1]) if by == "refresh_data" else view.show_page(1))
        if "V2" in by:
            # Drawn again from the page it holds.
            view._recompose_page_tree()
            await view.refresh()
        assert shown == [0, 6]
        await _dispatch("NOTHING")
        assert view.runs == 1


class _Given(_Panel):
    """Draws what its caller read, until a state render reads it again."""

    def __init__(self, *, n, **kwargs):
        super().__init__(**kwargs)
        self.given = n

    def build_ui(self):
        self.clear_items()
        self.add_item(card(f"score {self.given}"))

    async def on_state_changed(self, state):
        self.given = self.score(state)
        await super().on_state_changed(state)


class TestAFailedRenderBesideAClicksOwn:
    async def test_it_is_run_again(self):
        """Any landed edit read as the failed render's, so the panel kept the old value."""
        reading, failing = asyncio.Event(), asyncio.Event()

        class Reads(_Keeps):
            async def on_state_changed(self, state):
                if failing.is_set():
                    return await super().on_state_changed(state)
                self.runs += 1
                reading.set()
                await failing.wait()
                raise ConnectionError("database down")

        interaction = make_interaction()
        message = _Message(interaction)
        view = Reads(interaction=interaction)
        await view.send()
        view.runs = 0
        changed = asyncio.create_task(get_store().dispatch("HEARD", {"n": 4}))
        await until(reading.is_set)
        # Someone's click redraws the panel from what it kept.
        view.add_item(discord.ui.TextDisplay("!"))
        await view.refresh()
        failing.set()
        await changed
        await flush_notifications()

        await _dispatch("NOTHING")
        assert message.shows == "score 4"


class TestAPanelGivenOlderData:
    """What the caller passed can be older than the state the view is made beside."""

    async def test_data_read_before_a_change_is_drawn_again(self):
        interaction = make_interaction()
        message = _Message(interaction)
        n = read_slot(get_store().state, "scores", "match", "n", default=0)
        await _dispatch("UNHEARD", 5)
        await _Given(interaction=interaction, n=n).send()
        assert message.shows == "score 0"
        await _dispatch("NOTHING")
        assert message.shows == "score 5"

    async def test_a_redraw_of_older_data_after_another_value(self):
        """A click refills at 5, and a later one redraws that 5 once the value is 0 again."""
        view, message = await _sent(_Keeps)
        await _dispatch("UNHEARD", 5)
        view.kept = 5
        await view.redraw()
        await _dispatch("UNHEARD", 0)
        await view.redraw()
        assert message.shows == "score 5"
        await _dispatch("NOTHING")
        assert message.shows == "score 0"


class TestThePanelThatChangedGoesFirst:
    """Panels redrawn only to be sure wait behind it, however many were asked for before it."""

    @staticmethod
    async def _panels(order, count=12):
        get_store()._renders.at_once = 1

        class Board(_Given):
            def score(self, state):
                return read_slot(state, "scores", self.match, "n", default=0)

            async def on_state_changed(self, state):
                order.append(self.match)
                await super().on_state_changed(state)

        for index in range(count):
            match = "match" if index == count - 1 else index
            board = type("Board", (Board,), {"match": match})
            await board(interaction=make_interaction(user_id=index + 1), n=0).send()

    async def test_the_last_of_many_is_drawn_next(self):
        order = []
        await self._panels(order)
        await _dispatch("HEARD", 3)
        # The first panel was asked for before the store reached the one that changed.
        assert order[:2] == [0, "match"]
        assert sorted(order[2:]) == list(range(1, 11))

    async def test_one_that_waits_and_then_changes_moves_ahead(self):
        order = []
        await self._panels(order)
        store = get_store()
        await store.dispatch("NOTHING", {})
        await store.dispatch("HEARD", {"n": 3})
        await flush_notifications()
        assert order[:2] == [0, "match"]
        assert len(order) == 12

    async def test_one_that_changes_as_it_starts_is_drawn(self):
        order = []
        await self._panels(order, count=1)
        store = get_store()
        # Both reach it before its redraw has run a line.
        await store.dispatch("NOTHING", {})
        await store.dispatch("HEARD", {"n": 3})
        await flush_notifications()
        assert order == ["match"]
        view = next(iter(store.get_active_views().values()))
        assert _text(view) == "score 3"

    async def test_panels_that_keep_changing_do_not_keep_one_waiting(self):
        order = []
        get_store()._renders.at_once = 1

        class Busy(_Panel):
            async def on_state_changed(self, state):
                order.append("busy")
                if len(order) < 40:
                    await get_store().dispatch("HEARD", {"n": len(order)})

        class Quiet(_Panel):
            def state_selector(self, state):
                return 0

            async def on_state_changed(self, state):
                order.append("quiet")

        for user, cls in enumerate((Busy, Busy, Quiet), 1):
            await cls(interaction=make_interaction(user_id=user)).send()
        await _dispatch("HEARD", 100)
        assert order.index("quiet") < 8

    async def test_a_click_that_drew_old_data_while_it_waited_is_drawn_over(self):
        """The late render's embed gives way to the click's, which shows what the panel was given."""

        class Board(StatefulView):
            subscribed_actions = {"NOTHING"}
            instance_limit = None

            def __init__(self, *, n, **kwargs):
                super().__init__(**kwargs)
                self.given = n

            def state_selector(self, state):
                return read_slot(state, "scores", "match", "n", default=0)

            def build_ui(self):
                return {"embed": discord.Embed(description=f"score {self.given}")}

            async def on_state_changed(self, state):
                self.given = self.state_selector(state)
                await super().on_state_changed(state)

        holding = asyncio.Event()

        class Ahead(_Panel):
            async def on_state_changed(self, state):
                await holding.wait()

        await _dispatch("UNHEARD", 5)
        store = get_store()
        store._renders.at_once = 1
        await Ahead(interaction=make_interaction(user_id=2)).send()
        view = Board(interaction=make_interaction(), n=0)
        await view.send()
        shown = []

        async def edit(*args, embed=None, **kwargs):
            if embed is not None:
                shown.append(embed.description)
            return view._message

        view._message.edit.side_effect = edit
        await store.dispatch("NOTHING", {})
        await view.redraw()
        assert shown == ["score 0"]
        holding.set()
        await flush_notifications()
        await _dispatch("NOTHING")
        assert shown[-1] == "score 5"

    async def test_one_waiting_to_be_sure_can_be_closed(self):
        """A close runs the redraw it is owed, wherever it waits."""
        order = []
        await self._panels(order)
        store = get_store()
        await store.dispatch("NOTHING", {})
        last = next(v for v in store.get_active_views().values() if v.match == "match")
        await asyncio.wait_for(last.exit(), 5)
        await flush_notifications()
        assert "match" in order
        await until(lambda: not store._renders._lanes)


class TestAFailureIsNotAskedForAtEveryAction:
    """A failing database would be asked by every open panel at every action."""

    @pytest.fixture(autouse=True)
    def spaced(self, monkeypatch, retried_at_once):
        monkeypatch.setattr(_tree, "_RETRY_SECONDS", 3600)

    async def test_an_action_that_changed_nothing_waits(self):
        view, message = await _sent(_Loaded)
        view.broken = True
        await _dispatch("HEARD", 4)
        assert view.runs == 1
        for _ in range(5):
            await _dispatch("NOTHING")
        assert view.runs == 1
        view.broken = False
        get_store()._last_selected[view.id].until = 0
        await _dispatch("NOTHING")
        assert message.shows == "score 4"

    async def test_a_new_value_does_not_wait(self):
        view, message = await _sent(_Loaded)
        view.broken = True
        await _dispatch("HEARD", 4)
        view.broken = False
        await _dispatch("HEARD", 5)
        assert message.shows == "score 5"

    async def test_an_own_redraw_of_a_new_value_that_failed_does_not_wait(self):
        """The action after it finds a value the store has not seen, as if nothing had failed."""
        view, message = await _sent()
        await _dispatch("UNHEARD", 4)
        lands = message.mock.edit.side_effect
        message.mock.edit.side_effect = _down()
        with pytest.raises(discord.HTTPException):
            await view.redraw()
        message.mock.edit.side_effect = lands
        await _dispatch("NOTHING")
        assert message.shows == "score 4"

    async def test_a_handler_that_raised_after_its_edit_landed_is_done(self, monkeypatch):
        monkeypatch.setattr(_tree, "_RETRY_SECONDS", 0)

        class Late(_Panel):
            async def on_state_changed(self, state):
                await super().on_state_changed(state)
                raise RuntimeError("after the edit")

        view, message = await _sent(Late)
        await _dispatch("HEARD", 4)
        assert message.shows == "score 4"
        view.runs = 0
        await _dispatch("NOTHING")
        assert view.runs == 0

    async def test_a_refused_redraw_after_another_value_is_drawn_later(self):
        """The 403 leaves the message on 5, drawn while the store held 0."""
        view, message = await _sent()
        await _dispatch("UNHEARD", 5)
        await view.redraw()
        await _dispatch("UNHEARD", 0)
        lands = message.mock.edit.side_effect
        message.mock.edit.side_effect = discord.HTTPException(
            MagicMock(status=403, reason="refused"), "refused"
        )
        with pytest.raises(discord.HTTPException):
            await view.redraw()
        message.mock.edit.side_effect = lands
        assert message.shows == "score 5"
        await _dispatch("NOTHING")
        assert message.shows == "score 0"


# // ========================================( Random Lives )======================================== // #


class TestAnyOrderEndsOnTheCurrentValue:
    """Changes the panel hears, does not hear, and writes with no action, around its loads, redraws, and
    failed edits. After one more action it hears, with edits working again, the message is current.
    """

    @pytest.mark.parametrize("shape", [_Panel, _Loaded, _Keeps, _Slow, _ByHand])
    @pytest.mark.parametrize("fail_rate", [0, 0.25], ids=["edits land", "edits fail"])
    async def test_the_message_ends_current(self, fail_rate, shape):
        store = get_store()
        for seed in range(60):
            r = random.Random(seed)
            store.state["application"]["scores"] = {"match": {"n": 0}}
            calm = [True]

            class Life(shape):
                waits = staticmethod(lambda: r.randrange(4))

            interaction = make_interaction(user_id=seed + 1)
            message = _Message(
                interaction,
                wait=lambda: r.randrange(3),
                fails=lambda: not calm[0] and r.random() < fail_rate,
            )

            async def changes(count, view=None):
                for _ in range(count):
                    for _ in range(r.randrange(4)):
                        await asyncio.sleep(0)
                    kind, n = r.choice(["HEARD", "HEARD", "UNHEARD", "NOTHING", None]), r.randrange(
                        3
                    )
                    if view is not None and r.random() < 0.4:
                        try:
                            await view.redraw()
                        except discord.HTTPException:
                            pass
                    if kind is None:
                        store.state["application"]["scores"]["match"]["n"] = n
                    else:
                        await store.dispatch(kind, {"n": n})

            view = Life(interaction=interaction)
            if shape is _Panel and r.random() < 0.3:
                view.build_ui()
            await changes(r.randrange(3))
            await asyncio.gather(view.send(), changes(r.randrange(5)))
            calm[0] = False
            await changes(2 + r.randrange(4), view)
            await flush_notifications()
            calm[0] = True
            await store.dispatch("NOTHING", {})
            for _ in range(3):
                await flush_notifications()
                for _ in range(12):
                    await asyncio.sleep(0)
            # Two edits answered out of order are followed by one more, after a pause.
            await until(lambda: not view._swap_redraw)
            now = store.state["application"]["scores"]["match"]["n"]
            assert message.shows == f"score {now}", f"seed {seed}"
            await view.exit()
