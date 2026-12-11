"""
V2 Hello World -- CascadeUI Minimal Example
============================================

The smallest working CascadeUI view: a single button that counts clicks.
Demonstrates the building blocks every CascadeUI view uses:

    - Class-level policy attributes for access and instance control
    - Per-user scoped state via ``state_scope = "user"``
    - Reactivity via ``subscribed_actions`` + ``state_selector``
    - ``build_ui()`` for rebuilding the component tree from state
    - ``dispatch_scoped()`` for writing into the view's scope slice

Class attributes like ``owner_only``, ``instance_limit``, and
``instance_policy`` handle the boilerplate that every interactive
view needs -- ownership checks, duplicate prevention, and graceful
replacement. The store drives rebuilds: ``_increment`` dispatches
a scoped write, the selector picks up the new value, and the default
``on_state_changed()`` calls ``redraw()`` (``build_ui()`` then
``refresh()``) with no callback glue in user code.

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

from cascadeui import StatefulButton, StatefulLayoutView, StateStore, card

# // ========================================( Counter View )======================================== // #


class CounterView(StatefulLayoutView):
    """Single-button counter. Click the button, the number goes up."""

    # -- Access control --
    # Only the user who opened this view can click its buttons.
    # Rejected users see an ephemeral "You cannot interact with this."
    owner_only = True

    # -- Instance control --
    # One counter per user. If they open a second, the old message is
    # deleted and the new one takes over.
    instance_limit = 1
    instance_scope = "user"
    instance_policy = "replace"
    # The old message is deleted when replaced; "disable" would freeze it
    # in place instead.
    replace_policy = "delete"

    # -- Lifecycle --
    # ``exit()`` (the devtools exit command, for one) freezes the message
    # under ``"disable"``; ``"delete"`` would remove it. A timeout always
    # freezes it.
    exit_policy = "disable"

    # -- Interaction acking --
    # ``auto_defer`` (the default) acknowledges every interaction for you, so
    # callbacks like ``_increment`` need no ``await interaction.response.defer()``.
    # Adding a manual defer would disqualify the one-call edit-as-ack fast path
    # and add a per-click pause -- leave the acking to the library.
    auto_defer = True

    # -- State scope --
    # Count is stored per user, independent of guild. The same user
    # sees the same counter across every server that shares this bot.
    # At the state-tree level, the ``dispatch_scoped()`` write in ``_increment``
    # lands at ``state["application"]["scoped"]["user:<id>"]["count"]``.
    # Other shapes: "guild" -> "guild:<id>", "user_guild" -> "user_guild:<uid>:<gid>",
    # "global" -> "global". The full scope model:
    # https://hollowthesilver.github.io/CascadeUI/guide/state/scoped/
    state_scope = "user"

    # -- Reactivity --
    # Subscribe to SCOPED_UPDATE so the view notices its own writes,
    # and return the count from state_selector so the store only
    # rebuilds when the number actually changes. The default
    # on_state_changed() calls redraw(), which runs build_ui() then
    # refresh(), so no callback override is needed.
    subscribed_actions = {"SCOPED_UPDATE"}

    def state_selector(self, state):
        # Read from the ``state`` argument rather than ``self.scoped_state``:
        # the selector stays a function of the state it is handed, which is
        # the state the store compares.
        return StateStore.get_scoped_from(state, "user", user_id=self.user_id).get("count", 0)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # The first panel is drawn here; send() would otherwise call build_ui() itself.
        # Subsequent renders are driven by on_state_changed() reacting to
        # the SCOPED_UPDATE dispatched from _increment().
        self.build_ui()

    def build_ui(self):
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
        # A function of the current value runs on the stored count when the
        # write lands, which keeps every click when several panels share a count.
        await self.dispatch_scoped(lambda current: {"count": current.get("count", 0) + 1})


# // ========================================( Cog )======================================== // #


class HelloCog(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.hybrid_command(name="hello", description="Open the counter")
    async def hello(self, ctx: Context):
        # context= serves both invocations: a slash command replies to its
        # interaction, a prefix command sends to the channel.
        view = CounterView(context=ctx)
        await view.send()


async def setup(bot) -> None:
    await bot.add_cog(HelloCog(bot=bot))
