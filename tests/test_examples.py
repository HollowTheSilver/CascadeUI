"""Guards on the shipped example cogs.

The examples are reference material users copy verbatim, and nothing else in
the suite loads them. Each one imports here, and each command its cog
registers runs offline, once as a slash command and once as a typed ``!``
command, so an example whose command raises, or whose view the library
refuses, fails here instead of in a running bot.
"""

# // ========================================( Modules )======================================== // #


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

from cascadeui import (
    InMemoryBackend,
    PersistenceMiddleware,
    UndoMiddleware,
    get_store,
    setup_middleware,
)
from cascadeui.testing import (
    StubMessage,
    _refuse_as_discord_does,
    flush_notifications,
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
    "v2_db_navigation": {"tasks": None, "tasks_close": None},
    "v2_form": {"v2form": None},
    "v2_grids": {
        "button_grid": lambda run: {"rows": 3, "cols": 3},
        "daily_chest": None,
        "emoji_grid": lambda run: {"rows": 5, "cols": 5},
        "grid_gallery": None,
        "image_gallery": None,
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
            data={"id": str(next(_IDS)), "name": "Example Guild"}, state=bot._connection
        )
        self.channel = _Channel(self.guild)
        self.author = self.person()

    def person(self) -> discord.User:
        uid = next(_IDS)
        data = {"id": str(uid), "username": f"user{uid % 1000}", "discriminator": "0"}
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
        assert len(EXAMPLE_PATHS) >= 19, f"found only {len(EXAMPLE_PATHS)} examples"

    @pytest.mark.parametrize("path", EXAMPLE_PATHS, ids=EXAMPLE_IDS)
    def test_example_imports(self, path):
        # Class-body validation (__init_subclass__) runs here, so a bad policy
        # value or an invalid nav_rebuild fails at import rather than at click.
        load_example(path)


# // ========================================( Class )======================================== // #


class TestAttachmentExampleViews:
    """``v2_attachments`` view constructors accept what its commands build.

    An import check cannot see this: the arguments are assembled inside the
    command callback, so a producer/consumer mismatch between the two halves
    of one file stays invisible until the command is invoked.
    """

    @pytest.fixture()
    def module(self):
        return load_example(EXAMPLES_DIR / "v2_attachments.py")

    def test_command_labels_feed_the_view(self, module):
        # The seam that actually broke: the command built newline-joined
        # strings while the view unpacked (name, role) pairs. Both halves were
        # valid on their own, so only running them together catches it.
        labels = module._section_labels("Invoker Name", "Bot Name")
        view = module._SectionView(
            user_id=1,
            guild_id=2,
            files=[_png("a.png"), _png("b.png")],
            labels=labels,
        )
        assert len(view.children) >= 1

    def test_section_view_takes_two_part_labels(self, module):
        # ``attach_section`` builds (name, role) pairs and the view unpacks
        # them into image_section's two text children. A single newline-joined
        # string raises "too many values to unpack".
        view = module._SectionView(
            user_id=1,
            guild_id=2,
            files=[_png("a.png"), _png("b.png")],
            labels=[("**Invoker**", "Invoker"), ("**Bot**", "Bot")],
        )
        texts = [
            item.content
            for item in view.walk_children()
            if isinstance(item, discord.ui.TextDisplay)
        ]
        assert "**Invoker**" in texts
        assert "Invoker" in texts

    def test_section_view_rejects_newline_joined_labels(self, module):
        # The pre-fix shape. Kept so a revert to newline-joined strings fails
        # here instead of at the slash command.
        with pytest.raises(ValueError):
            module._SectionView(
                user_id=1,
                guild_id=2,
                files=[_png("a.png"), _png("b.png")],
                labels=["**Invoker**\nInvoker", "**Bot**\nBot"],
            )

    def test_section_view_passes_placement_validation(self, module):
        from cascadeui.views._placement import validate_placement

        view = module._SectionView(
            user_id=1,
            guild_id=2,
            files=[_png("a.png"), _png("b.png")],
            labels=[("**Invoker**", "Invoker"), ("**Bot**", "Bot")],
        )
        validate_placement(view)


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
        button = module.PauseButton(guild_id=self.GUILD)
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
        button = module.PauseButton(guild_id=self.GUILD)

        assert await button.interaction_check(staff) is True
        await button.on_click(staff)
        await get_store()._flush_notifications()

        assert module.desk_paused(self.GUILD) is True
        assert self._replies(staff) == ["The help desk is paused."]
        shown = [i.content for i in panel.walk_children() if isinstance(i, discord.ui.TextDisplay)]
        assert "## Help Desk (paused)" in shown
        # A dynamic button wraps the discord.py button that carries the label.
        switch = [i.item.label for i in panel.walk_children() if isinstance(i, module.PauseButton)]
        assert switch == ["Reopen desk"]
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
        assert switch == ["Reopen desk"]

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
        try:
            run = _Run(bot)
            command = bot.get_command(name)
            # An example that fetches its images reads them over the network; the run stays offline.
            # The callback's globals are its module's, so its views' fetches take this too.
            if "fetch_as_file" in command.callback.__globals__:
                monkeypatch.setitem(command.callback.__globals__, "fetch_as_file", _offline_fetch)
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
