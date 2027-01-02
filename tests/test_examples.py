"""Guards on the shipped example cogs.

The examples are reference material users copy verbatim, and nothing else in
the suite loads them. Each one imports here, and each command its cog
registers runs offline, once as a slash command and once as a typed ``!``
command, so an example whose command raises, or whose view the library
refuses, fails here instead of in a running bot.
"""

# // ========================================( Modules )======================================== // #


import ast
import importlib.util
import io
import itertools
import json
import logging
import pathlib
import sys

import discord
import pytest
from discord.ext import commands
from discord.ui import TextDisplay

from cascadeui import (
    InMemoryBackend,
    PersistenceMiddleware,
    UndoMiddleware,
    get_store,
    setup_middleware,
)
from cascadeui.testing import (
    StubInteraction,
    StubMessage,
    _refuse_as_discord_does,
    click,
    flush_notifications,
    pick,
    stub_interaction,
)

# // ========================================( Constants )======================================== // #


EXAMPLES_DIR = pathlib.Path(__file__).resolve().parent.parent / "examples"
EXAMPLE_PATHS = sorted(EXAMPLES_DIR.glob("*.py"))
EXAMPLE_IDS = [p.stem for p in EXAMPLE_PATHS]

# Every command each example's cog registers, with the arguments a run passes
# (a callable of the run, for a person to challenge). TestExampleCommandsRun
# checks this table against the cogs, so a command added to an example is run
# or fails that check.
EXAMPLE_COMMANDS = {
    "navigation": {"navtest": None},
    "settings_menu": {"settings": None},
    "v2_attachments": {
        "attach_download": None,
        "attach_gallery": None,
        "attach_section": None,
        "attach_swap": None,
    },
    "v2_battleship": {
        "battleship leaderboard": None,
        "battleship play": lambda run: {"opponent": run.person()},
        "battleship stats": None,
    },
    "v2_computed": {"poll": None},
    "v2_dashboard": {"v2dashboard": None},
    "v2_db_navigation": {"tasks": None},
    "v2_form": {"v2form": None},
    "v2_grids": {
        "button_grid": lambda run: {"rows": 3, "cols": 3},
        "daily_chest": None,
        "emoji_grid": lambda run: {"rows": 5, "cols": 5},
        "grid_gallery": None,
    },
    "v2_hello_world": {"hello": None},
    "v2_leaderboard": {"leaderboard": None},
    "v2_library": {"v2library": None},
    "v2_lobby": {"lobby": None},
    "v2_pagination": {"v2cursor": None, "v2pages": None},
    "v2_persistence": {
        "v2desk": None,
        "v2desk_move": lambda run: {"channel": run.channel},
        "v2visits": None,
    },
    "v2_player": {"player": None},
    "v2_server_setup": {"serversetup": None},
    "v2_settings": {"v2settings": None},
    "v2_tictactoe": {
        "tictactoe leaderboard": None,
        "tictactoe play": lambda run: {"opponent": run.person()},
        "tictactoe stats": None,
    },
    "v2_wizard": {"v2wizard": None},
}
COMMAND_RUNS = [
    (stem, name, slash)
    for stem, names in EXAMPLE_COMMANDS.items()
    for name in names
    for slash in (True, False)
]
_IDS = itertools.count(100_000_000_000_000_001)


# // ========================================( Functions )======================================== // #


def load_example(path: pathlib.Path):
    """Import an example by path without placing it on ``sys.path``."""
    spec = importlib.util.spec_from_file_location(f"_example_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module


def _png(name: str) -> discord.File:
    return discord.File(io.BytesIO(b"\x89PNG"), filename=name)


async def _offline_fetch(url, filename, **kwargs) -> discord.File:
    """``fetch_as_file()`` without the network: a placeholder file under the name asked for."""
    return discord.File(
        io.BytesIO(b"\x89PNG"),
        filename=filename,
        spoiler=kwargs.get("spoiler", False),
        description=kwargs.get("description"),
    )


async def _bot_with(stem: str) -> commands.Bot:
    """A bot set up as the Example Cogs page's bot.py sets one up, with one example loaded.

    Persistence keeps its rows in memory instead of a SQLite file.
    """
    bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
    await load_example(EXAMPLES_DIR / f"{stem}.py").setup(bot)
    await setup_middleware(
        PersistenceMiddleware(backend=InMemoryBackend(), bot=bot), UndoMiddleware()
    )
    return bot


class _Channel:
    """A text channel that keeps what is posted in it, where discord.py's would make a request."""

    def __init__(self, guild: discord.Guild):
        self.id = next(_IDS)
        self.guild = guild
        self.name = "examples"
        self.mention = f"<#{self.id}>"
        self.posted = []

    async def send(self, content=None, **kwargs):
        _refuse_as_discord_does(discord.abc.Messageable.send, content=content, **kwargs)
        message = StubMessage(self.id, self.guild.id)
        message.channel = self
        message._show({"content": content, **kwargs})
        self.posted.append(message)
        return message


class _TypedContext(commands.Context):
    """A typed ``!`` command's context, whose send posts to the stub channel."""

    async def send(self, content=None, **kwargs):
        _refuse_as_discord_does(commands.Context.send, content=content, **kwargs)
        # discord.py's channel branch leaves ephemeral out of the post.
        kwargs.pop("ephemeral", None)
        return await self.channel.send(content, **kwargs)


class _Run:
    """One command run: an author in a guild, in a channel, on the example's bot.

    The author, the guild, and anyone the command is given are discord.py's own
    objects built from payloads. The context's message is a stand-in holding
    the author, guild, and channel, which is all a context reads from it.
    """

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.guild = discord.Guild(
            data={"id": str(next(_IDS)), "name": "Example_*Guild*"}, state=bot._connection
        )
        self.channel = _Channel(self.guild)
        self.author = self.person()

    def person(self) -> discord.User:
        uid = next(_IDS)
        # Markdown in the name, as people have, so one shown unescaped is seen.
        data = {"id": str(uid), "username": f"user_*{uid % 1000}*", "discriminator": "0"}
        return discord.User(state=self.bot._connection, data={**data, "avatar": None})

    def context(self, command, slash: bool) -> commands.Context:
        from types import SimpleNamespace

        message = SimpleNamespace(
            id=next(_IDS),
            author=self.author,
            guild=self.guild,
            channel=self.channel,
            content="",
            _state=self.bot._connection,
        )
        shared = dict(message=message, bot=self.bot, view=None, command=command)
        if not slash:
            return _TypedContext(**shared, prefix="!", invoked_with=command.name)
        interaction = stub_interaction(user_id=self.author.id, guild_id=self.guild.id)
        interaction.user = self.author
        interaction.type = discord.InteractionType.application_command
        interaction.client = self.bot
        interaction.channel_id = self.channel.id
        return commands.Context(
            **shared, prefix="/", invoked_with=command.name, interaction=interaction
        )


# // ========================================( Class )======================================== // #


class TestExamplesImport:
    """Every example module executes at import time."""

    def test_examples_directory_is_populated(self):
        # Guards the parametrize below: an empty glob would make every other
        # test in this file vacuously pass.
        assert len(EXAMPLE_PATHS) >= 20, f"found only {len(EXAMPLE_PATHS)} examples"

    @pytest.mark.parametrize("path", EXAMPLE_PATHS, ids=EXAMPLE_IDS)
    def test_example_imports(self, path):
        # Class-body validation (__init_subclass__) runs here, so a bad policy
        # value or an invalid nav_rebuild fails at import rather than at click.
        load_example(path)


# // ========================================( Class )======================================== // #


class TestTheHelpDeskPause:
    """``v2_persistence``'s staff switch: only Manage Messages pauses the desk, a
    paused desk's topics answer with a note, the panel redraws itself, and the
    pause lives in a slot written to disk."""

    GUILD = 4242

    @pytest.fixture()
    def module(self):
        return load_example(EXAMPLES_DIR / "v2_persistence.py")

    @staticmethod
    def _click(permissions=None):
        from helpers import make_interaction

        interaction = make_interaction(
            user_id=7, guild_id=TestTheHelpDeskPause.GUILD, permissions=permissions
        )
        interaction.guild_id = TestTheHelpDeskPause.GUILD
        return interaction

    @staticmethod
    def _replies(interaction):
        calls = (
            interaction.response.send_message.call_args_list
            + interaction.followup.send.call_args_list
        )
        return [c.args[0] if c.args else c.kwargs.get("content") for c in calls]

    async def test_a_member_without_manage_messages_is_refused(self, module):
        button = module.PauseButton(action="pause", guild_id=self.GUILD)
        refused = self._click()

        assert await button.interaction_check(refused) is False
        assert self._replies(refused) == ["Only staff can pause the help desk."]
        assert module.desk_paused(self.GUILD) is False

    async def test_staff_pause_the_desk_and_the_panel_and_topics_follow(self, module):
        from cascadeui.state.slots import _PERSISTENT_SLOTS

        panel = module.HelpDeskPanel(
            interaction=stub_interaction(guild_id=self.GUILD),
            persistence_key=f"desk:panel:{self.GUILD}",
        )
        await panel.send()
        staff = self._click(discord.Permissions(manage_messages=True))
        button = module.PauseButton(action="pause", guild_id=self.GUILD)

        assert await button.interaction_check(staff) is True
        await button.on_click(staff)
        await get_store()._flush_notifications()

        assert module.desk_paused(self.GUILD) is True
        assert self._replies(staff) == ["The help desk is paused."]
        shown = [i.content for i in panel.walk_children() if isinstance(i, discord.ui.TextDisplay)]
        assert "## Help Desk (paused)" in shown
        # A dynamic button wraps the discord.py button that carries the label.
        switch = [i.item.label for i in panel.walk_children() if isinstance(i, module.PauseButton)]
        assert switch == ["Reopen Desk"]
        asker = self._click()
        await module.TopicButton(topic="faq").on_click(asker)
        assert self._replies(asker) == ["The help desk is paused. Staff will reopen it soon."]
        assert "desk" in _PERSISTENT_SLOTS
        await panel.exit()

    async def test_a_restored_desk_draws_for_its_own_server_and_pause(self, module):
        """A restart drew the panel before it had its server, so the pause button
        was built for server None and the restore failed: the desk never came back."""
        from cascadeui.testing import build_as_restored

        await get_store().dispatch("DESK_PAUSED", {"guild_id": self.GUILD, "paused": True})

        panel = await build_as_restored(
            module.HelpDeskPanel, f"desk:panel:{self.GUILD}", guild_id=self.GUILD
        )

        shown = [i.content for i in panel.walk_children() if isinstance(i, discord.ui.TextDisplay)]
        assert "## Help Desk (paused)" in shown
        switch = [i.item.label for i in panel.walk_children() if isinstance(i, module.PauseButton)]
        assert switch == ["Reopen Desk"]

    async def test_a_pause_in_another_server_leaves_this_desk_alone(self, module):
        panel = module.HelpDeskPanel(
            interaction=stub_interaction(guild_id=self.GUILD),
            persistence_key=f"desk:panel:{self.GUILD}",
        )
        await panel.send()
        builds = []
        drawn = panel.build_ui
        panel.build_ui = lambda: (builds.append(1), drawn())[1]
        # A view's first action after it subscribes always reaches it, since it
        # has no selection to compare with yet; that redraw sends nothing.
        await get_store().dispatch("DESK_PAUSED", {"guild_id": 998, "paused": True})
        await get_store()._flush_notifications()
        builds.clear()

        await get_store().dispatch("DESK_PAUSED", {"guild_id": 999, "paused": True})
        await get_store()._flush_notifications()
        assert builds == []
        await get_store().dispatch("DESK_PAUSED", {"guild_id": self.GUILD, "paused": True})
        await get_store()._flush_notifications()
        assert builds == [1]
        await panel.exit()


# // ========================================( Class )======================================== // #


class TestTheExamplesUnderTwoPeopleAndFailures:
    """What a reader copies has to hold when a load fails, when two people press at
    once, and when the bot starts again, not only on the first click."""

    @staticmethod
    def _texts(view):
        return [i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay)]

    async def test_a_task_filter_whose_load_fails_keeps_the_list_on_screen(self):
        module = load_example(EXAMPLES_DIR / "v2_db_navigation.py")
        db = module._TaskRepo()
        view = module.TaskListView(interaction=stub_interaction(), db=db)
        await view.send()
        before = self._texts(view)

        async def down(show="all"):
            raise ConnectionError("database")

        db.list_tasks = down
        await click(view, "Done", raise_errors=False)

        assert (view.show, len(view.rows)) == ("all", 7)
        view.build_ui()
        assert self._texts(view) == before

    @pytest.mark.parametrize("picked", [None, 7])
    async def test_a_new_task_is_for_the_member_picked_or_for_anyone(self, picked):
        module = load_example(EXAMPLES_DIR / "v2_db_navigation.py")
        db = module._TaskRepo()
        view = module.TaskListView(interaction=stub_interaction(), db=db)
        await view.send()
        opened = await click(view, "New")
        answers = {"title": "Water the plants", "owner": picked}
        submission = stub_interaction(message=view.message)
        assert await opened.modals[0].submit(submission, answers)

        task = await db.get_task(8)
        assert task["title"] == "Water the plants"
        assert (task["owner"] is None) is (picked is None)
        who = "anyone" if picked is None else task["owner"]
        assert any(f"-# For {who}, added by" in text for text in self._texts(view))

    async def test_two_people_who_mark_one_task_done_leave_it_done(self):
        module = load_example(EXAMPLES_DIR / "v2_db_navigation.py")
        db = module._TaskRepo()
        details = []
        for user_id in (1, 2):
            view = module.TaskListView(interaction=stub_interaction(user_id), db=db)
            await view.send()
            details.append(
                await view.push(
                    module.TaskDetailView,
                    stub_interaction(user_id, message=view.message),
                    db=db,
                    task_id=2,
                )
            )

        for user_id, detail in zip((1, 2), details):
            await click(detail, "Mark Done", user_id=user_id)

        assert (await db.get_task(2))["done"] is True

    async def test_a_second_moderator_on_an_older_screen_does_not_reopen_the_desk(self):
        module = load_example(EXAMPLES_DIR / "v2_persistence.py")

        for user_id in (1, 2):
            await module.PauseButton(action="pause", guild_id=9).on_click(stub_interaction(user_id))

        assert module.desk_paused(9) is True

    async def test_the_chest_is_the_same_one_all_day_and_a_new_one_tomorrow(self):
        module = load_example(EXAMPLES_DIR / "v2_grids.py")

        async def opened():
            view = module.DailyChestView(interaction=stub_interaction())
            await view.send()
            return view

        view = await opened()
        for cell in (4, 0, 8):
            await click(view, [i for i in view.walk_children() if hasattr(i, "label")][cell])
        rewards = self._texts(view)[-1]

        again = await opened()
        assert self._texts(again)[-1] == rewards != "**Rewards:** nothing yet"
        assert all(i.disabled for i in again.walk_children() if hasattr(i, "label"))
        again.day = again.day.replace(year=again.day.year + 1)
        again.build_ui()
        assert "Pick 3 more!" in self._texts(again)

    async def test_a_poll_counts_one_vote_each_and_starts_the_next_one_empty(self):
        module = load_example(EXAMPLES_DIR / "v2_computed.py")
        poll = module.PollView(interaction=stub_interaction())
        await poll.send()

        for user_id, choice in ((1, 0), (2, 1), (1, 1)):
            button = [i for i in poll.walk_children() if hasattr(i, "label")][choice]
            await click(poll, button, user_id=user_id)
        assert "2 votes" in self._texts(poll)[-1] and "Rust is leading" in self._texts(poll)[-1]

        await poll.on_timeout()
        assert "Poll closed" in self._texts(poll)[-1] and "Rust won" in self._texts(poll)[-1]
        following = module.PollView(interaction=stub_interaction())
        await following.send()
        assert self._texts(following)[-1] == "-# 0 votes"

    async def test_a_channel_the_bot_cannot_post_in_is_refused_and_not_saved(self):
        module = load_example(EXAMPLES_DIR / "v2_server_setup.py")
        manager = discord.Permissions(manage_guild=True)
        view = module.ServerSetupView(interaction=stub_interaction(permissions=manager))
        await view.send(ephemeral=True)
        channels = next(i for i in view.walk_children() if isinstance(i, module.ChannelSelect))

        async def picked(bot_may):
            return await pick(view, channels, [55], permissions=manager, app_permissions=bot_may)

        refused = await picked(discord.Permissions.none())
        assert "can't post" in str(refused.replies)
        assert module.server_setup(view.guild_id) == {}

        channels = next(i for i in view.walk_children() if isinstance(i, module.ChannelSelect))
        await picked(discord.Permissions(view_channel=True, send_messages=True))
        assert module.server_setup(view.guild_id) == {"welcome_channel": 55}

    async def test_a_refused_battleship_match_leaves_no_ships_in_the_store(self):
        from unittest.mock import MagicMock

        from cascadeui import read_slot

        module = load_example(EXAMPLES_DIR / "v2_battleship.py")
        busy = module.BattleshipView(
            interaction=stub_interaction(), user_id=1, guild_id=2, opponent_id=3
        )
        await busy.send()
        opponent = MagicMock(id=3, display_name="Tomas")
        opponent.display_avatar.with_size.return_value.url = "https://example.com/tomas.png"
        challenge = module.BattleshipChallengeView(
            interaction=stub_interaction(9, 2), opponent=opponent, challenger_id=9
        )
        await challenge.send()

        await click(challenge, "Accept", user_id=3)

        assert len(read_slot(get_store().state, "battleship")) == 1


# // ========================================( Class )======================================== // #


class TestEditingFromTheReviewStep:
    """``v2_wizard``'s Edit buttons: one step opens, and Continue returns to the
    review only while every later answer still holds."""

    @pytest.fixture()
    async def creator(self):
        module = load_example(EXAMPLES_DIR / "v2_wizard.py")
        view = module.CharacterCreatorView(interaction=StubInteraction(user_id=7))
        view._name, view._race, view._class = "Lyra", "Elf", "Wizard"
        view._subclass = module.SUBCLASSES_BY_CLASS["Wizard"][0]
        view._alignment, view._languages = "Neutral Good", ["Common"]
        view._backstory = "Raised in a lighthouse by the sea."
        for step in range(module.POINT_POOL):
            view._scores[module.ABILITIES[step % len(module.ABILITIES)]] += 1
        await view.show_step(view.step_count - 1, notify=False)
        await view.send()
        return view

    @pytest.mark.parametrize("step", ["Identity", "Class", "Attributes", "Background"])
    async def test_continue_returns_to_the_review(self, creator, step):
        review = creator.current_step
        await click(creator, step, user_id=7)
        assert creator.current_step == ["Identity", "Class", "Attributes", "Background"].index(step)

        answered = await click(creator, "Continue", user_id=7)
        assert creator.current_step == review and len(answered.edits) == 1

    async def test_an_edit_that_undoes_a_later_answer_stops_there(self, creator):
        await click(creator, "Identity", user_id=7)
        await click(creator, "Dwarf", user_id=7)
        await click(creator, "Continue", user_id=7)
        assert creator.current_step == 1 and creator._class == ""

    async def test_a_later_answer_the_edit_leaves_standing_is_kept(self, creator):
        """Any new race cleared the class, one it allows too, and the languages picked."""
        creator._class, creator._languages = "Fighter", ["Common", "Draconic", "Elvish"]
        await click(creator, "Identity", user_id=7)
        await click(creator, "Dwarf", user_id=7)
        assert creator._class == "Fighter"
        assert creator._languages == ["Common", "Draconic", "Dwarvish"]

    async def test_the_step_the_edit_undid_leads_back_in_one_continue(self, creator):
        await click(creator, "Identity", user_id=7)
        await click(creator, "Dwarf", user_id=7)
        await click(creator, "Continue", user_id=7)
        creator._class, creator._subclass = "Fighter", "Champion"
        await click(creator, "Continue", user_id=7)
        assert creator.current_step == creator.step_count - 1

    async def test_a_typed_name_pings_nobody(self, creator):
        assert creator.allowed_mentions.everyone is False

    async def test_previous_still_goes_back_one_step(self, creator):
        await click(creator, "Class", user_id=7)
        await click(creator, "Previous", user_id=7)
        assert creator.current_step == 0


class TestABattleshipMatch:
    @pytest.fixture()
    async def board(self):
        module = load_example(EXAMPLES_DIR / "v2_battleship.py")
        view = module.BattleshipView(interaction=StubInteraction(user_id=1), opponent_id=2)
        await view.send()
        for player in (1, 2):
            await click(view, "Ready", user_id=player)
        return view

    @staticmethod
    def _select(view, nth):
        return [i for i in view.walk_children() if isinstance(i, discord.ui.Select)][nth]

    async def test_the_waiting_player_cannot_move_the_target(self, board):
        """Either player's pick moved the one target, and the shot landed there."""
        await pick(board, self._select(board, 0), ["0"], user_id=1)
        refused = await pick(board, self._select(board, 0), ["9"], user_id=2)
        assert board._selected_row == 0
        assert refused.replies == ["It's <@1>'s turn!"]

    @pytest.mark.parametrize("close", ["exit", "on_timeout"])
    async def test_a_closed_board_leaves_nothing_in_the_store(self, board, close):
        """Old matches stayed in memory until the bot restarted."""
        matches = get_store().state["application"]["battleship"]
        assert len(matches) == 1
        await getattr(board, close)()
        assert get_store().state["application"]["battleship"] == {}


def shown(view) -> str:
    return "\n".join(i.content for i in view.walk_children() if isinstance(i, TextDisplay))


class TestAnIdleGameSaysSo:
    @pytest.mark.parametrize(
        "stem, name", [("v2_tictactoe", "TicTacToeView"), ("v2_battleship", "BattleshipView")]
    )
    async def test_an_unfinished_board_closes_with_no_result(self, stem, name):
        """It froze as it stood, still naming whose turn it was."""
        module = load_example(EXAMPLES_DIR / f"{stem}.py")
        view = getattr(module, name)(interaction=StubInteraction(user_id=1), opponent_id=2)
        await view.send()
        view.phase = "active"
        await view.on_timeout()
        assert "No result: nobody moved for 10 minutes." in shown(view)
        assert view.timeout == 600.0

    async def test_the_largest_board_still_fits_a_message(self):
        module = load_example(EXAMPLES_DIR / "v2_tictactoe.py")
        view = module.TicTacToeView(
            interaction=StubInteraction(user_id=1), opponent_id=2, size=5, win_length=4
        )
        await view.send()
        await view.on_timeout()
        assert "No result" in shown(view)


class TestTheLobby:
    @pytest.fixture()
    async def lobby(self):
        module = load_example(EXAMPLES_DIR / "v2_lobby.py")
        view = module.LobbyView(interaction=StubInteraction(user_id=1))
        await view.send()
        return view

    @staticmethod
    def _start(view):
        return next(b for b in view.walk_children() if getattr(b, "label", None) == "Start Game")

    async def test_the_host_cannot_start_alone(self, lobby):
        assert self._start(lobby).disabled
        await click(lobby, "Join", user_id=2)
        assert not self._start(lobby).disabled

    async def test_an_expired_lobby_no_longer_reads_open(self, lobby):
        await lobby.on_timeout()
        assert "lobby closed after 10 quiet minutes" in shown(lobby)
        assert "Open\n" not in shown(lobby)


class TestTheDashboardsSave:
    async def test_the_next_dashboard_opens_with_what_was_saved(self):
        """Save answered "Preferences saved." and kept nothing."""
        module = load_example(EXAMPLES_DIR / "v2_dashboard.py")
        first = module.DashboardView(interaction=StubInteraction(user_id=1))
        await first.send()
        await first.show_tab(next(name for name in first._tab_names if "Controls" in name))
        await click(first, "Replies", user_id=1)
        await click(first, "Save", user_id=1)

        again = module.DashboardView(interaction=StubInteraction(user_id=1))
        other = module.DashboardView(interaction=StubInteraction(user_id=2))
        assert again._prefs["notif_types"] == ["Mentions", "DMs", "Replies"]
        assert other._prefs["notif_types"] == ["Mentions", "DMs"]


class TestExamplesTeachOneWay:
    """The examples are copied from, so each thing is done one way across all of them."""

    @pytest.mark.parametrize("path", EXAMPLE_PATHS, ids=EXAMPLE_IDS)
    def test_the_library_draws_the_first_message(self, path):
        """``send()`` runs ``build_ui()``, after ``on_load()``: a constructor that
        draws is a line to copy for nothing, and shows nothing ``on_load()`` loads."""
        tree = ast.parse(path.read_text(encoding="utf-8"))
        inits = [n for n in ast.walk(tree) if getattr(n, "name", None) == "__init__"]
        calls = [ast.unparse(n) for init in inits for n in ast.walk(init)]
        assert "self.build_ui()" not in calls

    @pytest.mark.parametrize("path", EXAMPLE_PATHS, ids=EXAMPLE_IDS)
    def test_nothing_a_person_reads_shows_a_double_dash(self, path):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        prose = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}
        texts = [
            n.value
            for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in prose
        ]
        assert [t for t in texts if " -- " in t] == []


class TestSettingsOutlastARestart:
    @pytest.mark.parametrize(
        "stem, hub", [("settings_menu", "SettingsHubView"), ("v2_settings", "V2SettingsHubView")]
    )
    async def test_the_hub_opts_its_settings_in(self, stem, hub):
        module = load_example(EXAMPLES_DIR / f"{stem}.py")
        assert getattr(module, hub).persistent_slots == ("scoped",)


class TestExampleCommandsRun:
    """Each example command sends, as a slash command and as a typed ``!`` command.

    The command's callback is called with a real ``commands.Context``: a slash
    run's carries a ``stub_interaction()``, so discord.py's own
    ``Context.send`` answers through it, and a typed run's posts to a stub
    channel. Command checks such as ``guild_only()`` are not run. A run passes
    when the callback raises nothing, something is sent, every live view
    serializes as discord.py serializes it for the request, and the library
    logs no WARNING or ERROR.
    """

    async def test_the_table_names_every_command_each_example_registers(self):
        assert sorted(EXAMPLE_COMMANDS) == EXAMPLE_IDS
        for stem in EXAMPLE_IDS:
            bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
            await load_example(EXAMPLES_DIR / f"{stem}.py").setup(bot)
            registered = {
                c.qualified_name
                for c in bot.walk_commands()
                if c.cog is not None and not isinstance(c, commands.Group)
            }
            await bot.close()
            assert registered == set(EXAMPLE_COMMANDS[stem]), stem

    @pytest.mark.parametrize(
        "stem,name,slash",
        COMMAND_RUNS,
        ids=[
            f"{s}-{n.replace(' ', '_')}-{'slash' if sl else 'typed'}" for s, n, sl in COMMAND_RUNS
        ],
    )
    async def test_the_command_sends_and_logs_no_warning(
        self, stem, name, slash, caplog, monkeypatch
    ):
        bot = await _bot_with(stem)

        async def fetch(url, filename, **kwargs):
            # A command that downloads before it answers misses its 3 seconds. One whose
            # view downloads in on_load() is acknowledged by the send.
            in_command = "fetch_as_file" in command.callback.__code__.co_names
            assert not (slash and in_command) or ctx.interaction.response.is_done()
            return await _offline_fetch(url, filename, **kwargs)

        try:
            run = _Run(bot)
            command = bot.get_command(name)
            # An example that fetches its images reads them over the network; the run stays offline.
            # The callback's globals are its module's, so its views' fetches take this too.
            if "fetch_as_file" in command.callback.__globals__:
                monkeypatch.setitem(command.callback.__globals__, "fetch_as_file", fetch)
            arguments = EXAMPLE_COMMANDS[stem][name]
            ctx = run.context(command, slash)
            caplog.set_level(logging.WARNING, logger="cascadeui")
            caplog.clear()

            await command.callback(command.cog, ctx, **(arguments(run) if arguments else {}))
            await flush_notifications()

            loud = [
                f"{r.levelname} {r.name}: {r.getMessage()}"
                for r in caplog.records
                if r.name.startswith("cascadeui") and r.levelno >= logging.WARNING
            ]
            assert loud == []
            stub = ctx.interaction
            sent = (stub.sends + stub.modals if stub is not None else []) + run.channel.posted
            assert sent, "the command sent nothing"
            for view in get_store().get_active_views().values():
                json.dumps(view.to_components())
                for item in view.walk_children():
                    if isinstance(item, discord.ui.TextDisplay):
                        assert "user_*" not in item.content and "_*Guild" not in item.content
        finally:
            await bot.close()


# // ========================================( Class )======================================== // #


async def _sent(stem: str, name: str, monkeypatch):
    """Run an example's command as a slash command; return the bot and the views it sent."""
    bot = await _bot_with(stem)
    run = _Run(bot)
    command = bot.get_command(name)
    if "fetch_as_file" in command.callback.__globals__:
        monkeypatch.setitem(command.callback.__globals__, "fetch_as_file", _offline_fetch)
    arguments = EXAMPLE_COMMANDS[stem][name]
    before = set(get_store().get_active_views())
    await command.callback(
        command.cog, run.context(command, True), **(arguments(run) if arguments else {})
    )
    await flush_notifications()
    views = [
        view
        for view_id, view in get_store().get_active_views().items()
        if view_id not in before and view.message is not None
    ]
    return bot, views


def _controls(view):
    """The controls a person can use on ``view``: (kind, custom_id, values for a pick)."""
    for item in view.walk_children():
        if getattr(item, "disabled", False) is True or isinstance(item, discord.ui.DynamicItem):
            continue
        if isinstance(item, discord.ui.Button) and item.custom_id:
            yield ("click", item.custom_id, None)
        elif isinstance(item, discord.ui.Select) and item.options:
            picked = [option.value for option in item.options[: max(1, item.min_values)]]
            yield ("pick", item.custom_id, picked)


class TestExampleControlsRun:
    """Each control an example command shows runs when a person uses it.

    The command is sent as a slash command, and each enabled button and string
    select on the views it sent is used once, in a run of its own, through
    ``click()`` and ``pick()``: discord.py's dispatch and every rule the library
    adds between a click and the callback. A control passes when its click
    finishes within ten seconds, raises nothing, and the library logs no
    WARNING or ERROR.
    """

    @pytest.mark.parametrize(
        "stem,name",
        [(s, n) for s, names in EXAMPLE_COMMANDS.items() for n in names],
        ids=[f"{s}-{n.replace(' ', '_')}" for s, names in EXAMPLE_COMMANDS.items() for n in names],
    )
    async def test_each_control_runs_and_logs_no_warning(self, stem, name, caplog, monkeypatch):
        import asyncio

        from cascadeui.testing import click, pick

        bot, views = await _sent(stem, name, monkeypatch)
        # By position: a generated custom_id carries the view instance's own prefix.
        plan = [
            (index, place)
            for index, view in enumerate(views)
            for place in range(len(list(_controls(view))))
        ]
        await bot.close()

        failures = []
        for index, place in plan:
            bot, views = await _sent(stem, name, monkeypatch)
            try:
                caplog.set_level(logging.WARNING, logger="cascadeui")
                caplog.clear()
                view = views[index]
                kind, custom_id, values = list(_controls(view))[place]
                use = click(view, custom_id) if kind == "click" else pick(view, custom_id, values)
                await asyncio.wait_for(use, 10)
                loud = [
                    f"{r.levelname}: {r.getMessage()[:200]}"
                    for r in caplog.records
                    if r.name.startswith("cascadeui") and r.levelno >= logging.WARNING
                ]
                if loud:
                    failures.append(f"{kind} {custom_id}: {loud}")
            except Exception as error:
                failures.append(f"{kind} {custom_id}: {type(error).__name__}: {str(error)[:300]}")
            finally:
                await bot.close()
        assert failures == []

    async def test_the_interactive_commands_show_controls_to_use(self, monkeypatch):
        """Guards the test above: with no control found, every run of it would pass."""
        for stem, name in (
            ("v2_hello_world", "hello"),
            ("v2_form", "v2form"),
            ("v2_wizard", "v2wizard"),
        ):
            bot, views = await _sent(stem, name, monkeypatch)
            try:
                assert sum(len(list(_controls(view))) for view in views) > 0, (stem, name)
            finally:
                await bot.close()
