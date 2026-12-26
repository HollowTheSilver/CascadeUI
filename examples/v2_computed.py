"""
V2 Poll -- One Answer Worked Out for Every Panel
================================================

A quick poll for the server: one card, a bar for each choice, and one vote each.

Three things to notice:
    - ``@computed`` works out the totals and the leader once, however many
      panels show them, and again only when a vote changes. A
      ``state_selector`` decides whether one view redraws; a computed value is
      shared by all of them.
    - The store holds one choice for each person, so nobody can vote twice and
      changing a vote needs no code. The shape of the data does the work.
    - Each server has its own entry, so one bot runs a poll in every server.

Commands:
    /poll   Open a quick poll

Usage:
    Load this cog in your bot. Requires: pip install pycascadeui discord.py
"""

# // ========================================( Modules )======================================== // #


from collections import Counter
from functools import partial

from discord.ext import commands
from discord.ext.commands import Context

from cascadeui import (
    StatefulLayoutView,
    access_slot,
    action_section,
    card,
    cascade_reducer,
    computed,
    divider,
    get_store,
    read_slot,
    render_progress,
)

# // ========================================( Config )======================================== // #


# Poll choices with their display emoji
CHOICES = {
    "Python": "\N{SNAKE}",
    "Rust": "\N{CRAB}",
    "Go": "\N{HAMSTER FACE}",
    "TypeScript": "\N{BLUE BOOK}",
}


# // ========================================( Reducer )======================================== // #


@cascade_reducer("POLL_OPENED")
def poll_opened_reducer(action, state):
    """Start a server's poll with no votes."""
    access_slot(state, "poll")[action["payload"]["guild_id"]] = {}
    return state


@cascade_reducer("POLL_VOTE")
def poll_vote_reducer(action, state):
    """Store a person's choice, in place of the one they had.

    ``access_slot(..., key)`` gives each server an entry of its own: without
    it, a vote in one server would show in every other.
    """
    vote = action["payload"]
    access_slot(state, "poll", vote["guild_id"])[vote["user_id"]] = vote["choice"]
    return state


# // ========================================( Computed Values )======================================== // #


# The selector picks the part of the state to watch, and the function works the
# value out from it. The result is kept until that part changes.


@computed(selector=lambda state: read_slot(state, "poll", default={}))
def vote_totals(polls):
    """Votes for each choice, for each server: ``{guild_id: {choice: count}}``."""
    return {guild_id: Counter(votes.values()) for guild_id, votes in polls.items()}


@computed(selector=lambda state: read_slot(state, "poll", default={}))
def poll_leader(polls):
    """The choice in front, for each server, or ``None`` for a tie or no votes."""
    leaders = {}
    for guild_id, votes in polls.items():
        top = Counter(votes.values()).most_common(2)
        tied = len(top) == 2 and top[0][1] == top[1][1]
        leaders[guild_id] = top[0][0] if top and not tied else None
    return leaders


# // ========================================( Views )======================================== // #


class PollView(StatefulLayoutView):
    """The poll's card. Every vote redraws it, for everyone looking at it."""

    # Anyone in the server can vote, not just the person who opened the poll.
    owner_only = False
    instance_limit = 1
    instance_scope = "guild"
    # Replace takes only the opener's own poll. While another member's poll
    # is open, a second /poll is refused with "One of these is already open
    # in this server."
    instance_policy = "replace"
    replace_policy = "delete"
    # Every vote resets the timer, so an active poll stays open.
    timeout = 600.0
    # A vote redraws the card through the default on_state_changed().
    subscribed_actions = {"POLL_VOTE"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.closed = False

    def state_selector(self, state):
        # This server's votes alone, so a vote in another server redraws nothing here.
        return read_slot(state, "poll", self.guild_id)

    async def seed_initial_state(self, state):
        # Runs once this poll may open, before it is first drawn, so it starts
        # empty and a refused /poll clears nobody's votes.
        await self.dispatch("POLL_OPENED", {"guild_id": self.guild_id})

    def build_ui(self):
        self.clear_items()

        # Worked out once for every open poll, and read here by server.
        computed_values = get_store().computed
        totals = computed_values["vote_totals"].get(self.guild_id, {})
        leader = computed_values["poll_leader"].get(self.guild_id)
        voters = sum(totals.values())

        # Scaled against the leading choice, so the bar stays ten cells wide
        # however many votes arrive.
        busiest = max([*totals.values(), 1])
        rows = []
        for choice, emoji in CHOICES.items():
            count = totals.get(choice, 0)
            bar = render_progress(count, busiest, width=10, show_percent=False)
            line = f"{emoji} **{choice}**\n`{bar}` {count}"
            # A closed poll keeps its result and drops its buttons.
            rows.append(
                line
                if self.closed
                else action_section(line, label="Vote", callback=partial(self.vote, choice))
            )

        tally = f"{voters} vote{'s' if voters != 1 else ''}"
        if leader:
            verb = "won" if self.closed else "is leading"
            tally += f" \N{MIDDLE DOT} {CHOICES[leader]} {leader} {verb}"
        elif voters:
            tally += " \N{MIDDLE DOT} It's a tie"
        if self.closed:
            tally = f"Poll closed \N{MIDDLE DOT} {tally}"

        self.add_item(
            card(
                "## \N{BAR CHART} Quick Poll",
                "The votes are in." if self.closed else "Vote for your favorite language!",
                divider(),
                *rows,
                divider(),
                f"-# {tally}",
            )
        )

    async def vote(self, choice, interaction):
        await self.dispatch(
            "POLL_VOTE",
            {"guild_id": self.guild_id, "user_id": interaction.user.id, "choice": choice},
        )

    async def on_timeout(self):
        # Drawn before the buttons go, so the card says the poll is over.
        self.closed = True
        self.build_ui()
        await super().on_timeout()


# // ========================================( Cog )======================================== // #


class ComputedCog(commands.Cog, name="v2_computed_example"):
    """A quick poll whose totals are worked out once for every panel."""

    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.hybrid_command(name="poll", description="Open a quick poll")
    @commands.guild_only()
    async def poll(self, context: Context):
        await PollView(context=context).send()


async def setup(bot) -> None:
    await bot.add_cog(ComputedCog(bot=bot))
