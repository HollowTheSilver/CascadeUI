"""
V2 Hello World -- A Button That Counts
======================================

The smallest view worth copying: one card, one button, one number that is kept.

Four parts, and every view has them:
    - Settings at the top of the class: who may click, how many may be open.
    - ``build_ui()`` draws the panel from what is stored.
    - A button's callback changes what is stored.
    - The store notices the change and draws the panel again. Nothing in the
      callback edits the message.

Commands:
    /hello   Open the counter

Usage:
    Load this cog in your bot. Requires: pip install pycascadeui discord.py
"""

# // ========================================( Modules )======================================== // #


import discord
from discord.ext import commands
from discord.ext.commands import Context
from discord.ui import ActionRow

from cascadeui import StatefulButton, StatefulLayoutView, card

# // ========================================( Counter View )======================================== // #


class CounterView(StatefulLayoutView):
    """Single-button counter. Click the button, the number goes up."""

    # Only the person who opened it can click its button. Anyone else gets a
    # private "You cannot interact with this."
    owner_only = True

    # One counter for each person: opening a second deletes the first.
    instance_limit = 1
    instance_scope = "user"
    instance_policy = "replace"
    replace_policy = "delete"

    # After five minutes without a click the panel closes, its button disabled.
    timeout = 300.0

    # The count is stored for each person, the same one in every server. Use
    # "guild" for one count that a whole server shares.
    # https://hollowthesilver.github.io/CascadeUI/guide/state/scoped/
    state_scope = "user"

    # Redraw when stored data changes, and only when this panel's number did.
    subscribed_actions = {"SCOPED_UPDATE"}

    def state_selector(self, state):
        return self.scoped_state_from(state).get("count", 0)

    def build_ui(self):
        # The library calls this for the first message, and again each time the
        # count changes.
        self.clear_items()
        count = self.scoped_state.get("count", 0)

        self.add_item(card(f"Count: **{count}**"))
        self.add_item(
            ActionRow(
                StatefulButton(
                    label="+1",
                    style=discord.ButtonStyle.primary,
                    callback=self._increment,
                    # Every click adds one, so a quick second click counts
                    # too instead of being dropped as a double-click.
                    allow_double_click=True,
                )
            )
        )

    async def _increment(self, interaction: discord.Interaction):
        # A function of the stored count, so two clicks at once count as two.
        # Discord needs an answer within 3 seconds, and the redraw is one: no
        # defer() here or in any other callback.
        await self.dispatch_scoped(lambda current: {"count": current.get("count", 0) + 1})


# // ========================================( Cog )======================================== // #


class HelloCog(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.hybrid_command(name="hello", description="Open the counter")
    async def hello(self, context: Context):
        # context= serves both invocations: a slash command replies to its
        # interaction, a prefix command sends to the channel.
        view = CounterView(context=context)
        await view.send()


async def setup(bot) -> None:
    await bot.add_cog(HelloCog(bot=bot))
