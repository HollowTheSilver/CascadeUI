"""
V2 Lobby -- Anyone Can Join, the Host Decides
=============================================

A lobby for a game: people join and leave one card, and the host starts it.

Three things to notice:
    - ``register_participant()`` answers with one bool. ``False`` covers a full
      lobby and a player already in another one, and the library has told the
      player which. ``unregister_participant()`` is the way out.
    - Join and Leave are for everyone, Start Game and Disband for the host:
      ``owner_only=True`` sits on the two buttons, not on the view.
    - A lobby never just disappears on people who are waiting. It says when it
      expired, was disbanded, or was replaced by the host's next one.

Commands:
    /lobby [max_players]   Open a lobby (2 to 8 players, you are the host)

Usage:
    Load this cog in your bot. Requires: pip install pycascadeui discord.py
"""

# // ========================================( Modules )======================================== // #


import discord
from discord import app_commands
from discord.ext import commands
from discord.ext.commands import Context

from cascadeui import (
    RowButton,
    StatefulLayoutView,
    alert,
    button_row,
    card,
    divider,
    image_section,
    key_value,
    progress_bar,
)

# // ========================================( Constants )======================================== // #


LOBBY_TIMEOUT = 600  # 10 minutes
DEFAULT_MAX_PLAYERS = 8
COLOR_OPEN = discord.Color.green()
COLOR_FULL = discord.Color.gold()
COLOR_CLOSED = discord.Color.dark_grey()


# // ========================================( Lobby View )======================================== // #


class LobbyView(StatefulLayoutView):
    """Open-join lobby for up to ``participant_limit`` players.

    The host (``user_id``) is automatically counted toward the cap and
    can never be ejected. Anyone in the channel may click Join until the
    lobby is full; only the host can Start Game or Disband.

    ``instance_limit = 1`` restricts each host to one active lobby.
    Opening a second lobby replaces the first. ``protect_attached``
    is ``False`` so replacement proceeds even with players waiting, and
    ``on_replaced`` notifies participants in the channel.

    ``allowed_users`` is intentionally left empty -- this is the
    open-join pattern. Authorization happens per button (Start and
    Disband carry ``owner_only=True``), not at the view level via
    ``allowed_users``.
    """

    # No allowed_users -- open join. interaction_check passes everyone.
    owner_only = False
    # Sent when someone other than the host clicks Start Game or Disband,
    # the two buttons that set owner_only=True.
    unauthorized_message = "Only the host can start or disband the lobby."
    participant_limit = DEFAULT_MAX_PLAYERS
    auto_register_participants = False  # Manual Join button instead
    # Read by on_participant_limit below, which adds the joiner's mention.
    participant_limit_message = "This lobby is full."
    # A player already in one lobby cannot open or join another until they
    # leave it, whether they host that lobby or joined it.
    instance_limit_message = "You're already in a lobby. Leave it first."
    timeout = LOBBY_TIMEOUT
    # A lobby that ends leaves its last card, so the players see what happened.
    exit_policy = "disable"
    # The roster rebuilds on every Join and Leave, so without this each
    # click re-notifies everyone already listed. The full-lobby and
    # replacement notices are separate sends and still ping.
    allowed_mentions = discord.AllowedMentions.none()
    # One lobby per host. Opening a new lobby replaces the old one.
    instance_limit = 1
    instance_scope = "user"  # one lobby per host across all guilds
    instance_policy = "replace"
    replace_policy = "delete"  # replacing a lobby deletes the old message
    # Replacement proceeds with players waiting; on_replaced notifies them.
    protect_attached = False

    def __init__(
        self,
        *args,
        max_players: int = DEFAULT_MAX_PLAYERS,
        host_avatar_url: str = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        # Per-invocation policy override: runs the same validator
        # pipeline as __init_subclass__, so a zero, negative, or non-int
        # value fails at view construction. The 2-8 business range is the
        # command's Range converter, not the library's.
        self.set_class_attribute("participant_limit", max_players)
        # Host avatar for the header thumbnail; the cog resolves it from
        # the invoking author, so no fetch or cache lookup happens here.
        self._host_avatar_url = host_avatar_url
        self._started = False
        # How the lobby ended without a game, as its last card says it.
        self._ended = None

    # // ==================( UI )================== // #

    def build_ui(self) -> None:
        """Draw the lobby, or the card it leaves behind when it ends."""
        self.clear_items()

        host_mention = f"<@{self.user_id}>"

        if self._started:
            players = " ".join([host_mention] + [f"<@{uid}>" for uid in sorted(self.participants)])
            # alert() prefixes its level emoji to the first line, and
            # Discord only renders ## as a heading at line-start, so the
            # recap leads with a bold line rather than a ## heading.
            self.add_item(
                alert(
                    f"**\N{VIDEO GAME} Game Started!**\n"
                    f"**Players:** {players}\n"
                    f"-# Lobby closed \N{MIDDLE DOT} good luck!",
                    level="success",
                )
            )
            return

        if self._ended:
            self.add_item(
                card(
                    "## \N{GAME DIE} Game Lobby",
                    f"{host_mention}'s lobby {self._ended}",
                    "-# Open a new one with /lobby.",
                    color=COLOR_CLOSED,
                )
            )
            return

        slots_filled = len(self.participants) + 1  # +1 for host
        capacity = self.participant_limit

        if slots_filled >= capacity:
            status = "\N{LARGE YELLOW CIRCLE} Full"
            color = COLOR_FULL
        else:
            status = "\N{LARGE GREEN CIRCLE} Open"
            color = COLOR_OPEN

        # The host avatar rides an image_section thumbnail; with no URL the
        # header degrades to the same text as a plain card child.
        header_text = (
            f"## \N{GAME DIE} Game Lobby\n"
            f"-# Hosted by {host_mention} \N{MIDDLE DOT} anyone can join"
        )
        header = (
            image_section(header_text, url=self._host_avatar_url)
            if self._host_avatar_url
            else header_text
        )

        # Filled places are numbered mention lines; open ones render as
        # subtext so the remaining capacity is visible at a glance. The
        # heading shares the roster TextDisplay instead of adding its own,
        # so a growing roster stays clear of the 40-component message cap.
        roster_lines = ["### Players", f"1. {host_mention} *(host)*"]
        for idx, uid in enumerate(sorted(self.participants), start=2):
            roster_lines.append(f"{idx}. <@{uid}>")
        for slot in range(slots_filled + 1, capacity + 1):
            roster_lines.append(f"-# {slot}. open")
        roster_text = "\n".join(roster_lines)

        self.add_item(
            card(
                header,
                divider(),
                key_value(
                    {
                        "Status": status,
                        "Slots": f"{slots_filled} / {capacity}",
                    }
                ),
                progress_bar(slots_filled, capacity, width=8, show_percent=False),
                divider(),
                roster_text,
                divider(),
                button_row(
                    [
                        RowButton(
                            "Join",
                            self._join,
                            emoji="\N{HEAVY PLUS SIGN}",
                            style=discord.ButtonStyle.success,
                        ),
                        RowButton("Leave", self._leave),
                        # Join and Leave are open to everyone; these two stay with the host.
                        RowButton(
                            "Start Game",
                            self._start,
                            emoji="\N{BLACK RIGHT-POINTING TRIANGLE}\N{VARIATION SELECTOR-16}",
                            style=discord.ButtonStyle.primary,
                            owner_only=True,
                            # Nobody to play with yet.
                            disabled=not self.participants,
                        ),
                        RowButton(
                            "Disband",
                            self._disband,
                            style=discord.ButtonStyle.danger,
                            owner_only=True,
                        ),
                    ]
                ),
                f"-# Anyone can join or leave \N{MIDDLE DOT} "
                f"only the host can start or disband",
                color=color,
            )
        )

    # // ==================( Hooks )================== // #

    async def on_pre_send(self, interaction):
        """Veto the open in a DM -- a lobby is a multi-user staging area that
        requires a channel. Returning False aborts cleanly (no message, no
        state registered) while the response slot is still open, so the
        override can explain via respond(). interaction is None for a
        prefix-command open, which is answered through the command's
        context instead."""
        if self.guild_id is None:
            message = "Lobbies can only be opened in a server, not a DM."
            if interaction is not None:
                await self.respond(interaction, message, ephemeral=True)
            else:
                await self.context.send(message)
            return False
        return True

    async def on_participant_limit(self, user_id, interaction=None):
        """Custom rejection mentioning the joiner."""
        if interaction is not None:
            await self.respond(
                interaction,
                f"<@{user_id}> {self.participant_limit_message} "
                f"It holds {self.participant_limit} players.",
                ephemeral=True,
            )

    async def on_replaced(self):
        """Notify waiting players when the host opens a new lobby.

        The default on_replaced sends ``replaced_message`` to the
        channel. This override pings each participant by mention so
        they know the lobby they joined is gone.
        """
        if self.participants and self.message:
            mentions = " ".join(f"<@{uid}>" for uid in self.participants)
            await self.message.channel.send(
                f"{mentions} - the host opened a new lobby. This one has been closed."
            )

    async def on_timeout(self):
        """Say the lobby is closed: frozen as it stood, it would still read Open."""
        self._ended = "closed after 10 quiet minutes."
        self.build_ui()
        await super().on_timeout()

    # // ==================( Actions )================== // #

    async def _join(self, interaction: discord.Interaction):
        if interaction.user.id == self.user_id:
            await self.respond(
                interaction, "You're already in the lobby as the host.", ephemeral=True
            )
            return
        if interaction.user.id in self.participants:
            await self.respond(interaction, "You're already in the lobby.", ephemeral=True)
            return

        # Single bool-check covers both per-user session collisions
        # (on_instance_limit) and lobby capacity (on_participant_limit).
        if not await self.register_participant(interaction.user.id, interaction=interaction):
            return

        await self.redraw()

    async def _leave(self, interaction: discord.Interaction):
        if interaction.user.id == self.user_id:
            await self.respond(
                interaction,
                "The host can't leave - use Disband to close the lobby.",
                ephemeral=True,
            )
            return
        if interaction.user.id not in self.participants:
            await self.respond(interaction, "You're not in the lobby.", ephemeral=True)
            return

        self.unregister_participant(interaction.user.id)
        await self.redraw()

    async def _start(self, interaction: discord.Interaction):
        # Host-only auth is declared on the button via ``owner_only=True``;
        # by the time this callback runs, the user is guaranteed to be
        # the host. ``on_unauthorized`` (default: send
        # ``unauthorized_message``) handles non-host clicks.
        self._started = True
        await self.redraw()
        # The game starts here: send its view with the players in it, as
        # v2_tictactoe.py does, e.g.
        #     GameView(interaction=interaction, allowed_users={self.user_id, *self.participants})
        # Closing the lobby lets every player host or join another.
        await self.exit()

    async def _disband(self, interaction: discord.Interaction):
        self._ended = "was disbanded by the host."
        await self.redraw()
        await self.exit()


# // ========================================( Cog )======================================== // #


class LobbyExample(commands.Cog, name="v2_lobby_example"):
    """Open-join lobby with capacity enforcement."""

    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.hybrid_command(
        name="lobby",
        description="Open a new game lobby that anyone can join.",
    )
    @app_commands.describe(max_players="Maximum number of players (2-8, default 8)")
    async def lobby(
        self,
        context: Context,
        max_players: app_commands.Range[int, 2, 8] = DEFAULT_MAX_PLAYERS,
    ) -> None:
        view = LobbyView(
            context=context,
            max_players=max_players,
            # display_avatar always resolves (falls back to the default
            # avatar), and the 128px variant keeps the thumbnail light.
            host_avatar_url=context.author.display_avatar.with_size(128).url,
        )
        # send() returns None when on_pre_send vetoes the open; the hook replied.
        await view.send()


async def setup(bot) -> None:
    await bot.add_cog(LobbyExample(bot=bot))
