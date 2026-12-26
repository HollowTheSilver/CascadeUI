"""
V2 TicTacToe -- CascadeUI Multi-User Game
==========================================

A two-player TicTacToe game demonstrating multi-user interaction
patterns with V2 components:

    - Challenge acceptance flow (opponent must accept before the game
      starts), rendered as an avatar-headed card with the game config
      in ``key_value`` and the response rules as a subtext caption
    - ``allowed_users`` + ``register_participant`` for session-aware
      multi-user views
    - ``unauthorized_message`` for custom rejection text when a
      non-participant tries to click
    - ``check_instance_available()`` at the command level rejects a
      challenge before the opponent sees it, for either player
    - ``on_instance_limit`` override as a fallback that names the busy
      player, for a game that became busy after the challenge went out
    - ``instance_policy = "reject"`` on the board, so starting a new
      game never replaces one a player is still in
    - ``exit_policy = "delete"`` on the disposable challenge prompt
    - ``exit_policy = "disable"`` on the finished game board, freezing it
      in place on Close so the completed card stays as a record (matching
      Battleship's phase-aware ``exit()`` override)
    - Dynamic board size (3x3 to 5x5 via the size parameter)
    - Configurable win length (e.g. 3-in-a-row on a 5x5 board)
    - Turn enforcement inside move callbacks (not interaction_check)
    - Mutual rematch agreement (both players must confirm)
    - ActionRows of StatefulButtons forming the NxN game grid
    - Dynamic accent colors reflecting game state (turn, win, draw)
    - card() and alert() for structured visual feedback
    - Per-player lifetime stats under ``user_guild`` scope, written
      via ``SCOPED_UPDATE`` at game end -- no custom reducer needed

Commands:
    /tictactoe play @user [size] [win]   Challenge someone (size 3-5, win 3-size)
    /tictactoe stats [user]              Show a player's lifetime record
    /tictactoe leaderboard               Show server-wide rankings

Usage:
    Load this cog in your bot. Requires: pip install pycascadeui discord.py
"""

# // ========================================( Modules )======================================== // #


from datetime import timedelta

import discord
from discord import app_commands
from discord.ext import commands
from discord.ext.commands import Context
from discord.ui import ActionRow, TextDisplay

from cascadeui import (
    DisplayLayoutView,
    InstanceLimitError,
    LeaderboardLayoutView,
    StatefulButton,
    StatefulLayoutView,
    StateStore,
    alert,
    button_grid,
    card,
    computed,
    divider,
    gap,
    get_store,
    image_section,
    key_value,
    read_slot,
    render_progress,
    stats_card,
)

# // ========================================( Constants )======================================== // #


EMPTY = "\N{BRAILLE PATTERN BLANK}"  # renders as a wide empty space on buttons
X_MARK = "\N{HEAVY MULTIPLICATION X}"
O_MARK = "\N{LARGE CIRCLE}"

# Colors for game states
COLOR_X_TURN = discord.Color.blurple()
COLOR_O_TURN = discord.Color.orange()
COLOR_X_WIN = discord.Color.blue()
COLOR_O_WIN = discord.Color.red()
COLOR_DRAW = discord.Color.light_grey()

CHALLENGE_TIMEOUT = 60  # seconds


# // ========================================( Helpers )======================================== // #


def _compute_win_lines(size: int, win_length: int) -> list[tuple[int, ...]]:
    """Compute all win lines for an NxN board with a given win length.

    Generates sliding windows of ``win_length`` consecutive cells across
    every row, column, and diagonal. When ``win_length == size`` this
    produces the same lines as standard NxN TicTacToe.
    """
    lines = []
    span = size - win_length + 1  # number of windows per axis

    # Rows
    for r in range(size):
        for start in range(span):
            lines.append(tuple(r * size + start + i for i in range(win_length)))
    # Columns
    for c in range(size):
        for start in range(span):
            lines.append(tuple((start + i) * size + c for i in range(win_length)))
    # Diagonals (top-left to bottom-right)
    for r in range(span):
        for c in range(span):
            lines.append(tuple((r + i) * size + (c + i) for i in range(win_length)))
    # Anti-diagonals (top-right to bottom-left)
    for r in range(span):
        for c in range(win_length - 1, size):
            lines.append(tuple((r + i) * size + (c - i) for i in range(win_length)))
    return lines


# // ========================================( Stats Schema )======================================== // #

# Per-player lifetime stats live under ``user_guild``-scoped state,
# written by ``SCOPED_UPDATE`` actions dispatched from
# ``TicTacToeView._record_player_stats`` at game end. Stats belong to
# one player and persist across opponents and rematches, exactly what
# scoped state is for.
#
# Schema at ``state["application"]["tictactoe_stats"]["user_guild:{uid}:{gid}"]``:
#
#     {
#         "games":    int,  # total games played
#         "wins":     int,  # outright wins (including by opponent forfeit)
#         "losses":   int,  # outright losses (including forfeits by self)
#         "draws":    int,  # drawn games
#         "forfeits": int,  # subset of losses where this player forfeited
#     }


# // ========================================( Challenge View )======================================== // #


class TicTacToeChallengeView(StatefulLayoutView):
    """Pre-game challenge prompt that the opponent must accept or decline.

    Only the opponent can interact (via allowed_users). One pending
    challenge per challenger per guild: a second ``/tictactoe`` invocation
    evicts the stale prompt via ``instance_policy = "replace"`` before
    the opponent responds. The game view is a separate class with its
    own instance limit, so accepting a challenge does not collide.
    """

    unauthorized_message = "Only the challenged player can respond."
    # One pending challenge per challenger per guild. A second
    # ``/tictactoe`` call by the same challenger evicts the old prompt
    # under ``instance_policy = "replace"``.
    instance_limit = 1
    instance_scope = "user_guild"
    instance_policy = "replace"
    replace_policy = "delete"  # the evicted prompt's message goes with it
    exit_policy = "delete"  # disposable prompt -- never freeze
    timeout = CHALLENGE_TIMEOUT

    def __init__(
        self,
        *args,
        challenger_id: int,
        opponent: discord.Member,
        size: int,
        win_length: int,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.challenger_id = challenger_id
        self.opponent = opponent
        self.size = size
        self.win_length = win_length
        self.allowed_users = {opponent.id}
        # Stamped once, not per render: build_ui runs again on every rebuild,
        # and recomputing here would walk the deadline forward each time.
        self._expires_at = discord.utils.utcnow() + timedelta(seconds=self.timeout)

    def build_ui(self):
        self.clear_items()
        self.add_item(
            card(
                # Opponent avatar resolves from the Member object with no
                # fetch; display_avatar always falls back to a default.
                image_section(
                    "## \N{CROSSED SWORDS}\N{VARIATION SELECTOR-16} TicTacToe Challenge",
                    f"-# <@{self.challenger_id}> challenges <@{self.opponent.id}>",
                    url=self.opponent.display_avatar.with_size(128).url,
                ),
                divider(),
                key_value(
                    {
                        "Board": f"{self.size} x {self.size}",
                        "Win length": f"{self.win_length} in a row",
                    }
                ),
                divider(),
                ActionRow(
                    StatefulButton(
                        label="Accept",
                        style=discord.ButtonStyle.success,
                        emoji="\N{HEAVY CHECK MARK}",
                        callback=self._accept,
                    ),
                    StatefulButton(
                        label="Decline",
                        style=discord.ButtonStyle.danger,
                        emoji="\N{HEAVY MULTIPLICATION X}",
                        callback=self._decline,
                    ),
                ),
                # format_dt renders a Discord timestamp the client counts down
                # live, so a reader who scrolls back sees the real remaining time.
                f"-# Only <@{self.opponent.id}> can respond \N{MIDDLE DOT} "
                f"expires {discord.utils.format_dt(self._expires_at, 'R')}",
                color=discord.Color.blurple(),
            )
        )

    async def _accept(self, interaction: discord.Interaction):
        # The challenger owns the game view for instance limiting.
        view = TicTacToeView(
            interaction=interaction,
            user_id=self.challenger_id,
            guild_id=self.guild_id,
            opponent_id=self.opponent.id,
            size=self.size,
            win_length=self.win_length,
        )

        # auto_register_participants = True on TicTacToeView claims a place
        # for both players from allowed_users during send(), all or nothing.
        # A None return means no game was posted, so the challenge stays up
        # and on_instance_limit has told the opponent who is busy.
        if await view.send() is None:
            return
        await self.exit()

    async def _decline(self, interaction: discord.Interaction):
        self.clear_items()
        self.add_item(
            card(
                "## TicTacToe Challenge",
                TextDisplay(
                    f"<@{self.opponent.id}> declined the challenge from "
                    f"<@{self.challenger_id}>."
                ),
                color=discord.Color.dark_grey(),
            )
        )
        # exit_policy = "delete" governs the Accept path (handoff to the
        # game view). Decline and timeout show a final card instead of
        # disappearing, so both paths override the policy explicitly.
        await self.exit(delete_message=False)

    async def on_timeout(self):
        self.clear_items()
        self.add_item(
            card(
                "## TicTacToe Challenge",
                TextDisplay(
                    f"Challenge from <@{self.challenger_id}> to <@{self.opponent.id}> expired."
                ),
                color=discord.Color.dark_grey(),
            )
        )
        await self.exit(delete_message=False)


# // ========================================( Game View )======================================== // #


class TicTacToeView(StatefulLayoutView):
    """Two-player TicTacToe with V2 components and dynamic board size.

    Both players interact with the same message. ``allowed_users``
    restricts interaction to the two players, and turn enforcement
    in ``_make_move`` handles ordering. The opponent is registered
    as a participant so instance limiting applies to both players.
    """

    unauthorized_message = "You're not part of this game."
    instance_limit = 1
    instance_scope = "user_guild"
    # One board per player per server. /tictactoe play checks before a
    # prompt is shown; the send refuses a board that would give either
    # player a second one, and on_instance_limit says who is busy.
    instance_policy = "reject"
    # Either player's click resets it. The default 180 seconds would close a
    # board while someone was still thinking.
    timeout = 600.0
    # The board is view-local: no part of a game in progress belongs to one
    # player's scope.
    state_scope = None
    # Lifetime stats go to their own scoped bucket (see _record_player_stats),
    # and persistent_slots saves that bucket, so W/L/D totals survive a
    # restart. The board itself is never saved.
    scoped_slot = "tictactoe_stats"
    persistent_slots = ("tictactoe_stats",)
    auto_defer = True
    # No Redux reactivity -- the board rebuilds from instance state on
    # every move. Stats dispatches happen at game end and are not
    # observed by this view.
    subscribed_actions = set()
    # Two checks, two domains: allowed_users decides who may click,
    # participant_limit caps how many players occupy the board. See Choosing a Shape:
    # https://hollowthesilver.github.io/CascadeUI/guide/views/access/#choosing-a-shape
    participant_limit = 2
    auto_register_participants = True
    # Close freezes the finished board in place as a record, matching the
    # default timeout freeze and Battleship's game-over Close. Exit here is
    # always post-game (no setup phase to abandon), so a declarative policy
    # fits where Battleship needs a phase-aware exit() override.
    exit_policy = "disable"
    # The turn indicator and legend both name the players, and the board
    # rebuilds on every move, so without this a full game notifies both
    # players once per move. The mentions still render as links.
    allowed_mentions = discord.AllowedMentions.none()

    def __init__(self, *args, opponent_id: int, size: int = 3, win_length: int = 3, **kwargs):
        super().__init__(*args, **kwargs)
        self.player_x = self.user_id  # Challenger is X
        self.player_o = opponent_id
        self.size = size
        self.win_length = win_length
        self.win_lines = _compute_win_lines(size, win_length)
        self.allowed_users = {self.player_x, self.player_o}
        self.board = [EMPTY] * (size * size)
        self.turn = "X"  # X goes first
        self.winner = None  # None, "X", "O", or "draw"
        self._winning_line = None
        self._forfeited_by: int | None = None
        self._rematch_votes: set[int] = set()
        self._expired = False

    async def on_timeout(self):
        # A finished board already says who won, and freezes as it is.
        if self.winner is None:
            self._expired = True
            self.build_ui()
        await super().on_timeout()

    async def on_instance_limit(self, error: InstanceLimitError) -> None:
        # blocked_user_id identifies who actually collided -- either the
        # challenger (instance_policy reject) or the opponent (auto_register
        # rollback).  Address the acting user in second person when they
        # are the blocker; mention the other player in third person.
        if self.interaction is not None:
            blocked = error.blocked_user_id or self.user_id
            if blocked == self.interaction.user.id:
                message = "You're already in a game."
            else:
                message = f"<@{blocked}> is already in a game."
            await self.respond(self.interaction, message, ephemeral=True)

    # // ==================( UI Building )================== // #

    def build_ui(self):
        """Rebuild the full component tree from current game state."""
        self.clear_items()

        # Card contents: title, turn/legend, grid
        card_items = []

        if self.winner == "draw":
            color = COLOR_DRAW
        elif self.winner:
            color = COLOR_X_WIN if self.winner == "X" else COLOR_O_WIN
        else:
            color = COLOR_X_TURN if self.turn == "X" else COLOR_O_TURN

        card_items.append(TextDisplay("## TicTacToe"))

        # Turn indicator and spacing (only during active play)
        if not self.winner:
            current_id = self.player_x if self.turn == "X" else self.player_o
            mark = X_MARK if self.turn == "X" else O_MARK
            card_items.append(TextDisplay(f"{mark} <@{current_id}>'s turn"))
            card_items.append(gap())

        # The legend doubles as the rules line: on custom boards the win
        # condition is otherwise invisible once the challenge card is gone.
        card_items.append(
            TextDisplay(
                f"-# {X_MARK} <@{self.player_x}> vs {O_MARK} <@{self.player_o}> "
                f"\N{MIDDLE DOT} first to {self.win_length} in a row"
            )
        )
        card_items.append(divider())

        # Build the NxN button grid via the library helper -- one call
        # packs N ActionRows of N buttons each, refusing a grid past
        # Discord's per-row and per-message component caps.
        card_items.extend(button_grid(self.size, self.size, self._make_cell_button))

        self.add_item(card(*card_items, color=color))

        if self._expired:
            self.add_item(alert("No result: nobody moved for 10 minutes.", level="warning"))
            return

        # Game-over alert and action buttons. A 5x5 board with these under it
        # takes 39 of the 40 components a message holds.
        if self.winner:
            if self.winner == "draw":
                self.add_item(alert("No moves left, it's a draw!", level="warning"))
            elif self._forfeited_by is not None:
                winner_id = self.player_x if self.winner == "X" else self.player_o
                self.add_item(
                    alert(
                        f"<@{self._forfeited_by}> forfeited. **<@{winner_id}> wins!**",
                        level="success",
                    )
                )
            else:
                winner_id = self.player_x if self.winner == "X" else self.player_o
                self.add_item(alert(f"**<@{winner_id}> wins the game!**", level="success"))

            # Rematch button with vote count folded into the label
            vote_count = len(self._rematch_votes)
            rematch_label = f"Rematch ({vote_count}/2)" if vote_count > 0 else "Rematch"

            self.add_item(
                ActionRow(
                    StatefulButton(
                        label=rematch_label,
                        style=discord.ButtonStyle.primary,
                        emoji="\N{ANTICLOCKWISE DOWNWARDS AND UPWARDS OPEN CIRCLE ARROWS}",
                        callback=self._rematch,
                        # A generated id follows the label, which counts votes,
                        # so the second player's click, sent from the screen
                        # shown before the first vote, would no longer match.
                        custom_id="rematch",
                    ),
                    # make_exit_button's own defaults are this button:
                    # secondary style, cross-mark emoji, and a
                    # delete_message that defers to exit_policy ("disable"
                    # here), so the finished board freezes as a record.
                    self.make_exit_button(label="Close"),
                )
            )
        else:
            self.add_item(
                ActionRow(
                    StatefulButton(
                        label="Forfeit",
                        style=discord.ButtonStyle.danger,
                        callback=self._forfeit,
                    ),
                )
            )

    def _make_cell_button(self, row: int, col: int):
        """Create a button for a board cell at ``(row, col)``.

        Signature matches ``button_grid``'s ``(row, col) -> Button``
        factory contract. The flat cell index is derived here for the
        board lookup and the move callback.
        """
        cell = row * self.size + col
        value = self.board[cell]
        is_empty = value == EMPTY
        game_over = self.winner is not None

        # Style based on cell state
        if value == X_MARK:
            style = discord.ButtonStyle.primary
        elif value == O_MARK:
            style = discord.ButtonStyle.danger
        else:
            style = discord.ButtonStyle.secondary

        # Highlight winning cells
        if self._winning_line and cell in self._winning_line:
            style = discord.ButtonStyle.success

        return StatefulButton(
            label=value,
            style=style,
            disabled=not is_empty or game_over,
            callback=self._make_move(cell),
        )

    # // ==================( Game Logic )================== // #

    def _make_move(self, cell: int):
        """Create a callback for placing a mark on a cell."""

        async def callback(interaction: discord.Interaction):
            # Clicks queue behind one another, so this one may come from a
            # board that has moved on: a decided game or a taken cell. Returning
            # drops it; the library acknowledges the click.
            if self.winner is not None or self.board[cell] != EMPTY:
                return

            # Turn enforcement: the other player gets an ephemeral nudge
            current_player = self.player_x if self.turn == "X" else self.player_o
            if interaction.user.id != current_player:
                await self.respond(interaction, f"It's <@{current_player}>'s turn!", ephemeral=True)
                return

            # Place the mark
            self.board[cell] = X_MARK if self.turn == "X" else O_MARK

            # Check for win or draw
            winner = self._check_winner()
            if winner:
                self.winner = winner
                await self._finish_game()
            elif EMPTY not in self.board:
                self.winner = "draw"
                await self._finish_game()
            else:
                self.turn = "O" if self.turn == "X" else "X"

            await self.redraw()

        return callback

    def _check_winner(self):
        """Check all win lines and return 'X', 'O', or None."""
        for line in self.win_lines:
            values = [self.board[i] for i in line]
            if values[0] != EMPTY and all(v == values[0] for v in values):
                self._winning_line = line
                return "X" if values[0] == X_MARK else "O"
        return None

    async def _finish_game(self):
        """Record the outcome as per-player stats.

        The two players' stats live under ``user_guild`` scope because
        lifetime totals belong to a single player and persist across
        opponents. Each player's outcome is dispatched independently so
        a forfeit by one side doesn't silently double-count against the
        other. Both dispatches are wrapped in a single ``batch()`` so
        subscribers see the post-game state as one transition.
        """
        if self.guild_id is None:
            return
        async with self.batch():
            if self.winner == "draw":
                await self._record_player_stats(self.player_x, outcome="draw", forfeit=False)
                await self._record_player_stats(self.player_o, outcome="draw", forfeit=False)
            else:
                winner_id = self.player_x if self.winner == "X" else self.player_o
                loser_id = self.player_o if self.winner == "X" else self.player_x
                loser_forfeited = self._forfeited_by is not None
                await self._record_player_stats(winner_id, outcome="win", forfeit=False)
                await self._record_player_stats(loser_id, outcome="loss", forfeit=loser_forfeited)

    async def _record_player_stats(self, player_id: int, *, outcome: str, forfeit: bool) -> None:
        """Bump a player's lifetime totals via ``user_guild``-scoped state.

        TicTacToe tracks draws as a distinct outcome, so ``outcome`` is
        one of ``"win"``, ``"loss"``, or ``"draw"`` rather than the
        binary won/lost pair Battleship uses. ``forfeit`` is only
        meaningful when ``outcome == "loss"``.

        ``dispatch_scoped`` takes ``scope=`` because this view sets no
        ``state_scope``, and ``user_id=`` because the default is the
        view's owner, which is only one of the two players.
        """

        def bump(stats):
            return {
                "games": stats.get("games", 0) + 1,
                "wins": stats.get("wins", 0) + (1 if outcome == "win" else 0),
                "losses": stats.get("losses", 0) + (1 if outcome == "loss" else 0),
                "draws": stats.get("draws", 0) + (1 if outcome == "draw" else 0),
                "forfeits": stats.get("forfeits", 0) + (1 if forfeit else 0),
            }

        # Runs inside the reducer on this player's current totals in the
        # view's ``scoped_slot`` bucket, so it adds to what is stored when the
        # write lands.
        await self.dispatch_scoped(
            bump,
            scope="user_guild",
            user_id=player_id,
            guild_id=self.guild_id,
        )

    # // ==================( Actions )================== // #

    async def _forfeit(self, interaction: discord.Interaction):
        """The clicking player forfeits, the other player wins."""
        # A forfeit queued behind the deciding move arrives too late.
        if self.winner is not None:
            return
        self._forfeited_by = interaction.user.id
        # Determine winner based on who clicked, not whose turn it is
        self.winner = "O" if interaction.user.id == self.player_x else "X"
        await self._finish_game()
        await self.redraw()

    async def _rematch(self, interaction: discord.Interaction):
        """Vote for a rematch. Resets the board when both players agree."""
        # A vote queued behind the reset belongs to the finished game.
        if self.winner is None:
            return
        self._rematch_votes.add(interaction.user.id)

        if len(self._rematch_votes) >= 2:
            # Both players agreed, start a new game with swapped sides
            self.player_x, self.player_o = self.player_o, self.player_x
            self.board = [EMPTY] * (self.size * self.size)
            self.turn = "X"
            self.winner = None
            self._winning_line = None
            self._forfeited_by = None
            self._rematch_votes = set()

        await self.redraw()


# // ========================================( Cog )======================================== // #


# Derived leaderboard -- same shape as Battleship's. The selector reads
# the raw ``tictactoe_stats`` bucket; the compute_fn groups by guild
# and sorts each guild's list by wins desc then games desc.
@computed(selector=lambda s: read_slot(s, "tictactoe_stats", default={}))
def tictactoe_leaderboards(bucket: dict) -> dict:
    """Return ``{guild_id: [(user_id, stats), ...]}`` sorted by wins desc."""
    # Wrap the cached bucket in a minimal envelope so StateStore.iter_scoped
    # can parse the scope keys. The library handles the "user_guild:uid:gid"
    # format and silently skips malformed entries.
    envelope = {"application": {"tictactoe_stats": bucket}}
    by_guild: dict = {}
    for ids, stats in StateStore.iter_scoped(envelope, "user_guild", slot_name="tictactoe_stats"):
        if stats.get("games", 0) == 0:
            continue
        by_guild.setdefault(ids["guild_id"], []).append((ids["user_id"], stats))
    for entries in by_guild.values():
        entries.sort(key=lambda e: (-e[1].get("wins", 0), -e[1].get("games", 0)))
    return by_guild


class TicTacToeExample(commands.Cog, name="v2_tictactoe_example"):
    """Two-player TicTacToe with V2 components and lifetime stats."""

    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.hybrid_group(
        name="tictactoe",
        description="Play TicTacToe and view per-player stats.",
    )
    @commands.guild_only()
    async def tictactoe(self, context: Context) -> None:
        """Parent group for /tictactoe subcommands."""
        # Subcommands do the work; the group itself is a routing stub.

    @tictactoe.command(
        name="play",
        description="Challenge someone to a game of TicTacToe.",
    )
    @app_commands.describe(
        opponent="The player to challenge",
        size="Board size from 3 to 5 (default 3)",
        win="How many in a row to win (3 to size, default = size)",
    )
    @commands.guild_only()
    async def tictactoe_play(
        self,
        context: Context,
        opponent: discord.Member,
        size: app_commands.Range[int, 3, 5] = 3,
        win: app_commands.Range[int, 3, 5] = None,
    ) -> None:
        """Challenge another member to TicTacToe.

        The opponent must accept the challenge before the game starts.
        Both players interact with the same message. The challenger
        plays as X, the opponent as O. Players swap sides on rematch.
        """
        if opponent.id == context.author.id:
            await context.send("You can't play against yourself!", ephemeral=True)
            return

        if opponent.bot:
            await context.send("You can't play against a bot!", ephemeral=True)
            return

        # Pre-check both players before the opponent sees a challenge.
        if not TicTacToeView.check_instance_available(
            user_id=context.author.id,
            guild_id=context.guild.id,
        ):
            await context.send(
                "You're already in a game. Finish it and close the board first.",
                ephemeral=True,
            )
            return
        if not TicTacToeView.check_instance_available(
            user_id=opponent.id,
            guild_id=context.guild.id,
        ):
            await context.send(f"{opponent.mention} is already in a game.", ephemeral=True)
            return

        win_length = win if win is not None else size
        if win_length < 3 or win_length > size:
            await context.send(
                f"Win length must be between 3 and {size}.",
                ephemeral=True,
            )
            return

        view = TicTacToeChallengeView(
            context=context,
            challenger_id=context.author.id,
            opponent=opponent,
            size=size,
            win_length=win_length,
        )
        await view.send()

    @tictactoe.command(
        name="stats",
        description="Show a player's lifetime TicTacToe record.",
    )
    @app_commands.describe(user="The player to look up (defaults to you)")
    @commands.guild_only()
    async def tictactoe_stats(
        self,
        context: Context,
        user: discord.Member = None,
    ) -> None:
        """Display one player's lifetime W/L/D record in this guild."""
        target = user or context.author
        store = get_store()
        stats = store.get_scoped(
            "user_guild",
            slot_name="tictactoe_stats",
            user_id=target.id,
            guild_id=context.guild.id,
        )

        if not stats or stats.get("games", 0) == 0:
            await context.send(
                f"{target.mention} has no recorded TicTacToe games in this server.",
                ephemeral=True,
            )
            return

        games = stats.get("games", 0)
        wins = stats.get("wins", 0)
        losses = stats.get("losses", 0)
        draws = stats.get("draws", 0)
        forfeits = stats.get("forfeits", 0)
        win_rate = (wins / games * 100) if games else 0.0

        body = stats_card(
            f"TicTacToe \N{MIDDLE DOT} {discord.utils.escape_markdown(target.display_name)}",
            {
                "Games": str(games),
                "Wins": str(wins),
                "Losses": str(losses),
                "Draws": str(draws),
                "Forfeits": str(forfeits),
                "Win rate": f"{win_rate:.1f}%",
            },
        )
        await DisplayLayoutView(context=context, container=body).send(ephemeral=True)

    @tictactoe.command(
        name="leaderboard",
        description="Show this server's TicTacToe leaderboard.",
    )
    @commands.guild_only()
    async def tictactoe_leaderboard(self, context: Context) -> None:
        """Display server-wide totals and the top 10 players by wins."""
        store = get_store()
        entries = store.computed["tictactoe_leaderboards"].get(context.guild.id, [])

        if not entries:
            await context.send(
                "No TicTacToe games have been played in this server yet.",
                ephemeral=True,
            )
            return

        class _TicTacToeLeaderboard(LeaderboardLayoutView):
            timeout = 300.0
            # Section mode renders each entry as a two-line card with an avatar
            # thumbnail: top 10 across two pages of 5.
            leaderboard_top_n = 10
            leaderboard_per_page = 5
            entry_layout = "sections"

            def format_secondary(self, rank, user_id, stats):
                wins = stats.get("wins", 0)
                games = stats.get("games", 0)
                draws = stats.get("draws", 0)
                bar = render_progress(wins, games or 1, width=6, show_percent=True)
                return f"{wins}W / {games}G \N{BULLET} {draws}D \N{BULLET} {bar}"

            def build_header(self, page):
                # Overview stats card above the rankings on every page.
                # get_entries() is every player in the server (the entries=
                # list); ranked_entries holds only the top 10 shown below.
                entries = self.get_entries()
                # Each game contributes to two player rows.
                unique_games = sum(e[1].get("games", 0) for e in entries) // 2
                total_draws = sum(e[1].get("draws", 0) for e in entries) // 2
                return stats_card(
                    "Overview",
                    {
                        "Games played": str(unique_games),
                        "Draws": str(total_draws),
                        "Players": str(len(entries)),
                    },
                )

            def build_footer(self, page):
                # A raw component folds inside the rankings card, below the rows.
                return TextDisplay("-# Sorted by wins")

        view = _TicTacToeLeaderboard(
            context=context,
            entries=entries,
            title=f"TicTacToe Leaderboard \N{MIDDLE DOT} {discord.utils.escape_markdown(context.guild.name)}",
            # The base view stores bot= for the default get_avatar_url, which
            # resolves each entry's avatar from the user cache (no hook needed).
            bot=self.bot,
        )
        await view.send(ephemeral=True)


async def setup(bot) -> None:
    # persistent_slots = ("tictactoe_stats",) requires PersistenceMiddleware.
    # Without it, stats accumulate during a session and are lost on restart.
    # Install it from your bot's setup_hook after loading the cogs, so the
    # restore knows every persistent panel class::
    #
    #     from cascadeui import PersistenceMiddleware, SQLiteBackend, setup_middleware
    #     await setup_middleware(
    #         PersistenceMiddleware(backend=SQLiteBackend("cascadeui.db"), bot=self),
    #     )
    #
    # v2_persistence.py is the full reference for the persistence surface:
    # data persistence via persistent_slots, view persistence via
    # PersistentView, and the bot=self argument that re-attaches persistent
    # panels on restart.
    await bot.add_cog(TicTacToeExample(bot=bot))
