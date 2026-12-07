"""
V2 Persistence -- Both Persistence Pillars
================================================================

CascadeUI has two orthogonal persistence pillars. This file demonstrates
both so the distinction is visible side-by-side.

    1. View persistence  -- the view object re-attaches to its message
       on bot restart, so users can keep clicking a panel that was
       posted days earlier. Demonstrated by a help desk panel on
       ``PersistentLayoutView`` whose topic buttons are dynamic: each
       carries its topic in its custom_id, so one button class answers
       every topic, with no panel instance needed for the click.
       Showcased by: /v2desk (help desk panel).

    2. Data persistence  -- state-store writes survive restart via
       ``PersistenceMiddleware``. Persistence is opt-in per slot:
       list the slot name in the view's ``persistent_slots`` class
       attribute (or call ``access_slot(..., persistent=True)`` once
       from a reducer) and every future write to that slot is flushed
       to disk. Showcased by: /v2visits (personal visit counter).

Features demonstrated:

    - PersistentLayoutView      (a panel the library puts back on its
                                 message when the bot starts again)
    - DynamicPersistentButton   (topic buttons that carry their topic in
                                 their custom_id; a click builds the
                                 button from the id and needs no view)
    - required_permissions      (a staff button that pauses and reopens
                                 the desk, for members with Manage
                                 Messages; anyone else is refused)
    - retire_previous_on_send   (a move that deletes the old panel itself
                                 once the new one has posted, found with
                                 get_store().get_active_view)
    - on_bind                   (inject non-serializable runtime deps,
                                 such as a database pool or a service
                                 client, into a restored persistent view;
                                 the library sets self.bot before it runs)
    - on_restore                (redraw a restored panel once the bot's
                                 cache is ready)
    - PersistenceMiddleware     (installed via setup_middleware in
                                 setup_hook)
    - persistent_slots          (declarative slot opt-in, on both view
                                 classes)
    - @cascade_reducer           (user actions mutate the slot)
    - slot_property             (declarative attribute reads from
                                 the slot)

Commands:
    /v2desk              Post the help desk panel (requires Manage Server)
    /v2desk_move #chan   Move the panel to another channel (requires Manage Server)
    /v2visits            Open a personal visit counter (per-user, persisted)

Usage:
    Load this cog in your bot. Requires: pip install "pycascadeui[sqlite]" discord.py
    (the extra installs the SQLite backend the setup snippet below uses)

    The answers live in TOPICS below; edit them to fit your server.

    Both demos require PersistenceMiddleware to be installed from the bot's
    setup_hook -- see the cog docstring below for the exact snippet.
"""

# // ========================================( Modules )======================================== // #


import logging
from datetime import datetime, timezone
from typing import NamedTuple

import discord
from discord import app_commands
from discord.ext import commands
from discord.ext.commands import Context
from discord.ui import ActionRow

from cascadeui import (
    DISCORD_CALL_ERRORS,
    DynamicPersistentButton,
    PersistentLayoutView,
    StatefulButton,
    StatefulLayoutView,
    access_slot,
    card,
    cascade_reducer,
    divider,
    get_store,
    key_value,
    read_slot,
    slot_property,
)

logger = logging.getLogger(__name__)


# // ========================================( Config )======================================== // #


class Topic(NamedTuple):
    label: str
    emoji: str
    answer: str


# One button per topic. Each key rides in its button's custom_id, so a
# key renamed here leaves the buttons already posted under the old one
# (TopicButton answers those with a short notice). Edit the answers to
# fit your server; an ActionRow holds up to five buttons.
TOPICS = {
    "rules": Topic(
        "Rules",
        "\N{SCROLL}",
        "Be kind, keep each channel to its subject, and post no spam.",
    ),
    "faq": Topic(
        "FAQ",
        "\N{BLACK QUESTION MARK ORNAMENT}",
        "Most questions are answered in the FAQ channel. Ask in the help channel if yours is not.",
    ),
    "staff": Topic(
        "Contact Staff",
        "\N{SPEECH BALLOON}",
        "Mention the staff role in the help channel, and someone will answer there.",
    ),
}


def desk_paused(guild_id, state=None) -> bool:
    """Whether staff paused this server's desk, read from the persistent ``desk`` slot."""
    state = get_store().state if state is None else state
    return read_slot(state, "desk", str(guild_id), "paused", default=False)


# // ========================================( Topic Button )======================================== // #


class TopicButton(DynamicPersistentButton, template=r"desk:topic:(?P<topic>[a-z]+)"):
    """A help desk button that carries its topic in its custom_id.

    A click needs only this class: discord.py matches the clicked id
    against the template, builds a ``TopicButton`` from the ``topic``
    group, and runs ``on_click``. No panel instance is involved, so one
    class answers every topic on every posted desk.
    """

    def __init__(self, *, topic: str):
        # A desk posted before TOPICS changed can carry a topic that is
        # gone now, and a click on it still builds this button.
        shown = TOPICS.get(topic)
        super().__init__(
            discord.ui.Button(
                label=shown.label if shown else topic,
                emoji=shown.emoji if shown else None,
                style=discord.ButtonStyle.secondary,
                custom_id=f"desk:topic:{topic}",
            )
        )
        self.topic = topic

    async def on_click(self, interaction: discord.Interaction):
        if desk_paused(interaction.guild_id):
            await self.respond(
                interaction, "The help desk is paused. Staff will reopen it soon.", ephemeral=True
            )
            return
        shown = TOPICS.get(self.topic)
        answer = shown.answer if shown else "That topic was removed. Ask in the help channel."
        await self.respond(interaction, answer, ephemeral=True)


# // ========================================( Staff Pause )======================================== // #


@cascade_reducer("DESK_PAUSED")
async def reduce_desk_paused(action, state):
    payload = action["payload"]
    access_slot(state, "desk", str(payload["guild_id"]))["paused"] = payload["paused"]
    return state


class PauseButton(DynamicPersistentButton, template=r"desk:pause:(?P<guild_id>[0-9]+)"):
    """A staff switch on the desk: pauses the topic answers, or reopens them.

    It sits on a public panel and runs with no view, so the panel's own
    access rules do not reach it: the rule sits on the button. A click
    without Manage Messages is refused with ``missing_permissions_message``,
    checked again on every click.
    """

    # Moderators pause the desk; posting or moving it (/v2desk) needs Manage Server.
    required_permissions = discord.Permissions(manage_messages=True)
    missing_permissions_message = "Only staff can pause the help desk."

    def __init__(self, *, guild_id: int):
        paused = desk_paused(guild_id)
        super().__init__(
            discord.ui.Button(
                label="Reopen desk" if paused else "Pause desk",
                style=discord.ButtonStyle.success if paused else discord.ButtonStyle.danger,
                custom_id=f"desk:pause:{guild_id}",
            )
        )
        self.guild_id = guild_id

    async def on_click(self, interaction: discord.Interaction):
        paused = not desk_paused(self.guild_id)
        # The panel lists this action in subscribed_actions, so it redraws itself.
        await get_store().dispatch("DESK_PAUSED", {"guild_id": self.guild_id, "paused": paused})
        await self.respond(
            interaction,
            "The help desk is paused." if paused else "The help desk is open.",
            ephemeral=True,
        )


# // ========================================( Help Desk View )======================================== // #


class HelpDeskPanel(PersistentLayoutView):
    """A help desk panel that survives bot restarts.

    ``build_ui()`` draws the panel. The library runs it at the send, and
    again when a restart puts the panel back on its message, so its
    buttons route clicks from the first one. The buttons are dynamic
    (``TopicButton``, ``PauseButton``) and read nothing from the panel.

    The panel uses a stable ``persistence_key``, so re-running /v2desk
    freezes the previous panel and moves the registration to the new one.
    """

    # The desk is server-wide: anyone in the channel can pick a topic.
    owner_only = False

    # No instance_limit: the persistence_key already keeps one panel per
    # server, retiring the previous panel on every re-post.

    # A re-post freezes the previous panel in place rather than deleting
    # its message. The panel itself never times out.
    exit_policy = "disable"

    # The pause survives a restart: the desk slot is written to disk.
    persistent_slots = ("desk",)

    # Redraws only when staff pause or reopen this server's desk: the action
    # wakes every desk, and the selector lets through only a change to its own.
    subscribed_actions = {"DESK_PAUSED"}

    def state_selector(self, state):
        return desk_paused(self.guild_id, state)

    def build_ui(self) -> None:
        self.clear_items()
        # A send binds the bot before this first runs. A restore draws the
        # panel before on_bind, with no bot yet, so its count waits for
        # the redraw in on_restore.
        guild = self.bot.get_guild(self.guild_id) if self.bot and self.guild_id else None
        if guild and guild.member_count:
            footer = f"-# {guild.member_count:,} members can ask here."
        else:
            footer = "-# Anyone in this server can ask here."
        paused = desk_paused(self.guild_id)
        self.add_item(
            card(
                "## Help Desk (paused)" if paused else "## Help Desk",
                (
                    "Staff paused the desk. Topics answer with a note until it reopens."
                    if paused
                    else "Pick a topic, and the answer is shown to you alone."
                ),
                ActionRow(*(TopicButton(topic=key) for key in TOPICS)),
                footer,
                ActionRow(PauseButton(guild_id=self.guild_id)),
                color=discord.Color.greyple() if paused else discord.Color.blurple(),
            )
        )

    async def on_bind(self, bot):
        """Inject runtime dependencies that cannot ride the persistence round-trip.

        The library calls ``on_bind`` at the start of every ``send()``, with
        the bot the interaction, command, or channel belongs to, and again on
        every restart before ``on_restore``. A panel posted days ago has no
        live ``bot``, database pool, or service client as a constructor
        kwarg after a restart: those objects do not serialize.
        ``on_bind`` hands them back. The library sets ``self.bot`` before
        calling it. Store what the panel takes from the bot on ``self``
        here, and ``on_load``, ``on_restore``, and later renders can reach
        it. A restore's first ``build_ui`` runs before this hook, and topic
        clicks run with no panel at all, so neither can.
        """
        await super().on_bind(bot)
        # A real panel stashes its handles here, such as a database pool
        # the bot carries: self.db = bot.db

    async def on_restore(self, bot):
        """Called after the panel is re-attached on bot restart.

        Runs after the gateway is ready, so ``self.bot`` resolves the guild
        from a warm cache. Until this redraw the message shows the panel as
        it was before the restart, member count included.
        """
        self.build_ui()
        await self.refresh()

        # ``self.bot`` and the ``bot`` parameter are the same object here; a
        # later render reads ``self.bot`` the same way.
        guild = self.bot.get_guild(self.guild_id) if self.guild_id else None
        guild_label = guild.name if guild else self.guild_id
        logger.info(
            f"Help desk restored for guild {guild_label} "
            f"(persistence_key={self.persistence_key})"
        )


# // ========================================( Reducers )======================================== // #


# The ``visits`` slot is declared persistent on the view class via
# ``persistent_slots = ("visits",)``; every write from these reducers
# to the same slot name inherits the persistence contract and is
# flushed to disk by ``PersistenceMiddleware``. Entries are keyed by
# ``str(user_id)``: JSON stores every dict key as a string, so an int
# key would read back as a different key after a restart.
@cascade_reducer("VISIT_RECORDED")
async def reduce_visit_recorded(action, state):
    payload = action["payload"]
    user_data = access_slot(state, "visits", str(payload["user_id"]))
    user_data["count"] = user_data.get("count", 0) + 1
    user_data["last_visit"] = payload["now"]
    return state


@cascade_reducer("VISIT_RESET")
async def reduce_visit_reset(action, state):
    user_data = access_slot(state, "visits", str(action["payload"]["user_id"]))
    user_data["count"] = 0
    user_data["last_visit"] = None
    return state


# // ========================================( Visits View )======================================== // #


class PersonalVisitsView(StatefulLayoutView):
    """Per-user visit counter backed by opt-in slot persistence.

    This view is **not** a PersistentLayoutView -- the Discord message
    itself is ephemeral. What survives restart is the *data* the view
    reads and writes, stored in a named slot (``visits``) that the
    class opts into persistence with a single
    ``persistent_slots = ("visits",)`` declaration.
    ``PersistenceMiddleware`` flushes every write to disk, and the
    rehydrate pass on startup puts the data back where the reducers
    expect it.

    Partitioning and persistence are orthogonal axes:

        - *Partitioning* decides where a piece of state lives in the
          tree. Scoped state (``state_scope`` + ``dispatch_scoped``)
          partitions by user/guild; a keyed slot partitions by whatever
          key the reducer writes under. This view uses a keyed slot.
        - *Persistence* decides whether that state is flushed to disk.
          It's orthogonal to partitioning -- any named slot, keyed or
          not, can be persistent or not. This slot is persistent.
    """

    owner_only = True
    # Ephemeral by policy -- the view object is short-lived, only the
    # data outlives it. instance_limit=1 keeps a user from opening
    # multiple stacked counters against the same underlying slot.
    instance_limit = 1
    instance_scope = "user"
    instance_policy = "replace"
    replace_policy = "delete"
    exit_policy = "delete"
    auto_defer = True
    # Declarative opt-in to slot persistence. The middleware flushes
    # every ``access_slot`` write to a name listed here, regardless of
    # which reducer performed the write. Equivalent to seeding the slot
    # with ``persistent=True`` in a hook, minus the hook.
    persistent_slots = ("visits",)
    # Opt in to the two named actions this view dispatches. Without
    # this declaration the default empty set gates every notification
    # out, and ``on_state_changed`` never fires on self-dispatch.
    subscribed_actions = {"VISIT_RECORDED", "VISIT_RESET"}

    # Declarative reads from the "visits" slot. ``self.count`` and
    # ``self.last_visit`` resolve at attribute access against the live
    # store state, falling back to the declared defaults when the slot
    # has no entry for this user yet.
    count = slot_property("count", slot="visits", key=lambda self: str(self.user_id), default=0)
    last_visit = slot_property(
        "last_visit", slot="visits", key=lambda self: str(self.user_id), default=None
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.build_ui()

    def build_ui(self) -> None:
        self.clear_items()

        last_display = self.last_visit if self.last_visit else "never"

        self.add_item(
            card(
                "## Personal Visit Counter",
                "-# Keyed by your user ID. Survives bot restarts.",
                divider(),
                key_value(
                    {
                        "Visits": str(self.count),
                        "Last visit": last_display,
                    }
                ),
                color=discord.Color.blurple(),
            )
        )

        self.add_item(
            ActionRow(
                StatefulButton(
                    label="Record Visit",
                    style=discord.ButtonStyle.primary,
                    emoji="\N{ROUND PUSHPIN}",  # round pushpin
                    callback=self._record,
                ),
                StatefulButton(
                    label="Reset",
                    style=discord.ButtonStyle.danger,
                    emoji="\N{BLACK UNIVERSAL RECYCLING SYMBOL}\N{VARIATION SELECTOR-16}",  # recycle
                    callback=self._reset,
                ),
                self.make_exit_button(),
            )
        )

    async def _record(self, interaction: discord.Interaction):
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        await self.dispatch("VISIT_RECORDED", {"user_id": self.user_id, "now": now})

    async def _reset(self, interaction: discord.Interaction):
        await self.dispatch("VISIT_RESET", {"user_id": self.user_id})


# // ========================================( Cog )======================================== // #


class V2PersistenceExample(commands.Cog, name="v2_persistence_example"):
    """V2 persistent help desk panel + per-user visit counter.

    Requires ``PersistenceMiddleware`` installed in the bot's setup_hook,
    with this cog loaded first: the reattach pass inside ``setup_middleware``
    resolves stored rows against the persistent view classes that have
    registered themselves, and hands the bot every dynamic button class.
    Both kinds register when their module imports::

        from cascadeui import PersistenceMiddleware, SQLiteBackend, setup_middleware

        async def setup_hook(self):
            await self.load_extension("cogs.v2_persistence")
            await setup_middleware(
                PersistenceMiddleware(backend=SQLiteBackend("cascadeui.db"), bot=self),
            )

    A cog loaded after the middleware lands its panel in the reattach
    summary's ``skipped`` bucket for that boot, leaving a live message with
    dead buttons. Call ``await get_store().persistence_manager.reattach()``
    once every cog is loaded to pick up late arrivals.
    """

    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.hybrid_command(
        name="v2desk",
        description="Post a V2 help desk panel (admin only).",
    )
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def v2desk(self, context: Context) -> None:
        """Post a help desk panel using V2 components.

        The panel stays interactive across bot restarts. Running
        this command again freezes the previous panel and posts a new one.
        """
        view = HelpDeskPanel(
            context=context,
            persistence_key=f"desk:panel:{context.guild.id}",
        )
        await view.send()

    @commands.hybrid_command(
        name="v2desk_move",
        description="Move the help desk panel to another channel (admin only).",
    )
    @app_commands.describe(channel="The channel the panel should live in")
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def v2desk_move(self, context: Context, channel: discord.TextChannel) -> None:
        """Post the help desk in ``channel``, then delete the old one.

        A re-post through /v2desk leaves the previous panel frozen where it
        was (``exit_policy = "disable"``). A move deletes it instead, so this
        command turns off retire-on-send for its one panel and retires the
        old panel itself once the new one has posted.
        """
        key = f"desk:panel:{context.guild.id}"
        # Read before the send: once the new panel registers under the key,
        # the lookup returns the new one.
        old_panel = get_store().get_active_view(persistence_key=key)

        new_panel = HelpDeskPanel(context=channel, persistence_key=key)
        # Left on, the send would freeze the old panel before the delete below.
        new_panel.set_class_attribute("retire_previous_on_send", False)
        # The send binds the bot the channel belongs to, so on_bind runs as
        # it does for a panel sent from a command.
        try:
            posted = await new_panel.send()
        except DISCORD_CALL_ERRORS:
            posted = None
        if posted is None:
            await context.send(
                f"Could not post in {channel.mention}; the panel stays where it is.",
                ephemeral=True,
            )
            return

        if old_panel is not None:
            await old_panel.exit(delete_message=True)
        await context.send(f"Help desk moved to {channel.mention}.", ephemeral=True)

    @commands.hybrid_command(
        name="v2visits",
        description="Open a personal visit counter (per-user, survives restarts).",
    )
    async def v2visits(self, context: Context) -> None:
        """Open the per-user visit counter.

        Demonstrates the *data persistence* pillar: the view object is
        ephemeral, but the count lives in a named slot (``visits``)
        opted into persistence via the view's ``persistent_slots``
        class attribute. Restart the bot, re-run the command, and the
        count is still there.
        """
        view = PersonalVisitsView(
            context=context,
            user_id=context.author.id,
            guild_id=context.guild.id if context.guild else None,
        )
        await view.send(ephemeral=True)


async def setup(bot) -> None:
    await bot.add_cog(V2PersistenceExample(bot=bot))
