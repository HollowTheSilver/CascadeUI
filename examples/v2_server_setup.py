"""
V2 Server Setup -- Settings an Admin Picks for the Server
=========================================================

The panel most bots need first: which channel greets new members, and
which role counts as staff.

Three things to notice:
    - Each pick is saved the moment it is made, under the server's own entry
      (``state_scope = "guild"``), so there is no Save button to forget.
    - A pick the bot cannot use is refused with ``respond(refused=True)``,
      and the menu goes back to the last good answer.
    - ``server_setup()`` is how the rest of the bot reads the answers. The
      welcome message at the end of this file is one use of it.

Commands:
    /serversetup   Open the setup panel (requires Manage Server)

Usage:
    Load this cog in your bot. Requires: pip install "pycascadeui[sqlite]" discord.py

    The answers outlast a restart once PersistenceMiddleware is installed;
    setup() at the end of this file shows how. The welcome message also needs
    the server members intent, switched on in the Discord Developer Portal.
"""

# // ========================================( Modules )======================================== // #


import discord
from discord import app_commands
from discord.ext import commands
from discord.ext.commands import Context
from discord.ui import ActionRow

from cascadeui import ChannelSelect, RoleSelect, StatefulLayoutView, card, divider, get_store

# // ========================================( Reading the Answers )======================================== // #


def server_setup(guild_id: int) -> dict:
    """This server's answers: ``welcome_channel`` and ``staff_role``, as ids.

    Either is missing or ``None`` until it is picked. Any code in the bot can
    call this, such as a check that a member is staff::

        member.get_role(server_setup(guild.id).get("staff_role")) is not None
    """
    return get_store().get_scoped("guild", guild_id=guild_id)


# // ========================================( Setup View )======================================== // #


class ServerSetupView(StatefulLayoutView):
    """Two menus, each showing the server's current answer."""

    owner_only = True
    # Checked on every click, so someone who loses the permission is refused.
    required_permissions = discord.Permissions(manage_guild=True)
    instance_limit = 1
    instance_scope = "user_guild"
    instance_policy = "replace"
    replace_policy = "delete"
    exit_policy = "delete"
    timeout = 300.0
    # One entry for each server, written to disk with the rest of the scoped data.
    state_scope = "guild"
    persistent_slots = ("scoped",)
    # Two admins can have the panel open: a pick in one redraws both.
    subscribed_actions = {"SCOPED_UPDATE"}

    def state_selector(self, state):
        answers = self.scoped_state_from(state)
        return answers.get("welcome_channel"), answers.get("staff_role")

    def build_ui(self) -> None:
        self.clear_items()
        channel = self.scoped_state.get("welcome_channel")
        role = self.scoped_state.get("staff_role")
        self.add_item(
            card(
                "## \N{GEAR}\N{VARIATION SELECTOR-16} Server Setup",
                "Each choice is saved as you make it.",
                divider(),
                "### \N{WAVING HAND SIGN} Welcome Channel",
                ActionRow(
                    ChannelSelect(
                        placeholder="Pick a channel",
                        channel_types=[discord.ChannelType.text],
                        # The saved answer, already chosen when the panel opens.
                        default_values=[channel] if channel else None,
                        # Zero allowed, so clearing the menu turns it off.
                        min_values=0,
                        callback=self.pick_channel,
                    )
                ),
                (
                    f"-# New members are greeted in <#{channel}>."
                    if channel
                    else "-# New members are not greeted yet."
                ),
            )
        )
        self.add_item(
            card(
                "### \N{SHIELD}\N{VARIATION SELECTOR-16} Staff Role",
                ActionRow(
                    RoleSelect(
                        placeholder="Pick a role",
                        default_values=[role] if role else None,
                        min_values=0,
                        callback=self.pick_role,
                    )
                ),
                "-# Members with this role count as staff." if role else "-# Nobody is staff yet.",
            )
        )
        self.add_exit_button(label="Done", emoji=None)

    async def pick_channel(self, interaction, values):
        if values:
            # Discord hands over a channel with little filled in. The full one
            # knows what the bot may do there.
            channel = values[0].resolve() or await values[0].fetch()
            allowed = channel.permissions_for(interaction.guild.me)
            if not (allowed.view_channel and allowed.send_messages):
                # Nothing is saved, so the menu goes back to the last answer.
                await self.respond(
                    interaction,
                    f"I can't post in {channel.mention}. Pick another.",
                    ephemeral=True,
                    refused=True,
                )
                return
        # The id, not the channel: only plain values can be written to disk.
        await self.dispatch_scoped({"welcome_channel": values[0].id if values else None})

    async def pick_role(self, interaction, values):
        await self.dispatch_scoped({"staff_role": values[0].id if values else None})


# // ========================================( Cog )======================================== // #


class ServerSetupExample(commands.Cog, name="v2_server_setup_example"):
    """The setup panel, and a welcome message that reads its answers."""

    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.hybrid_command(
        name="serversetup", description="Choose this server's welcome channel and staff role."
    )
    # Discord lists the command to these members alone, and has_permissions
    # refuses everyone else who reaches it.
    @app_commands.default_permissions(manage_guild=True)
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def serversetup(self, context: Context) -> None:
        await ServerSetupView(context=context).send(ephemeral=True)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        # get_channel() gives None for no answer, and for a channel deleted
        # after it was picked.
        channel = member.guild.get_channel(server_setup(member.guild.id).get("welcome_channel"))
        if channel is not None:
            await channel.send(
                f"{member.mention} joined.", allowed_mentions=discord.AllowedMentions.none()
            )


async def setup(bot) -> None:
    # Saves the answers to disk. Install it from your bot's setup_hook::
    #
    #     from cascadeui import PersistenceMiddleware, SQLiteBackend, setup_middleware
    #     await setup_middleware(
    #         PersistenceMiddleware(backend=SQLiteBackend("cascadeui.db"), bot=self),
    #     )
    await bot.add_cog(ServerSetupExample(bot=bot))
