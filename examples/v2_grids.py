"""
V2 Grids -- Boards of Buttons and of Emoji
==========================================

``button_grid()`` calls one function for each cell and lays the buttons out in
rows. ``emoji_grid()`` is a text display that redraws itself when a cell
changes. Neither knows anything about games: this file has a daily chest, a
grid built from a command's arguments, and a gallery of layouts.

The chest keeps its picks in the store under the player's id, so opening it
again shows the same chest, and a new one waits the next day. For whole games
on a grid, see ``v2_tictactoe.py`` and ``v2_battleship.py``.

Commands:
    /daily_chest    Three picks a day, each opening a cell to show its prize
    /emoji_grid     Draw an emoji grid of any size
    /button_grid    Draw a grid of buttons, to see what fits
    /grid_gallery   Six emoji grid layouts, each with the call that draws it

Usage:
    Load this cog in your bot. Requires: pip install pycascadeui discord.py

    The day's picks outlast a restart once PersistenceMiddleware is installed;
    setup() at the end of this file shows how. Without it they last until the
    bot stops.
"""

# // ========================================( Modules )======================================== // #


import random
from datetime import datetime, time, timedelta, timezone
from functools import partial
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands
from discord.ext.commands import Context

from cascadeui import (
    DisplayLayoutView,
    StatefulButton,
    StatefulLayoutView,
    button_grid,
    card,
    divider,
    emoji_grid,
)

# // ========================================( Daily Chest )======================================== // #


COIN, GEM, KEY = "\N{COIN}", "\N{GEM STONE}", "\N{KEY}"
# One prize under each of the nine cells: its emoji, how many, and the word for them.
PRIZES = [
    *[(COIN, 10, "coins"), (COIN, 30, "coins"), (COIN, 50, "coins"), (COIN, 100, "coins")],
    *[(GEM, 1, "gem"), (GEM, 2, "gems"), (GEM, 2, "gems")],
    *[(KEY, 1, "key"), (KEY, 2, "keys")],
]
PICKS = 3


class DailyChestView(StatefulLayoutView):
    """Nine closed cells and three picks, each opening its cell.

    The whole board is drawn from the cells opened, so the line under the
    heading, every cell, and the rewards line always agree.
    """

    # Only the person who opened the chest picks from it, one panel at a time.
    owner_only = True
    instance_limit = 1
    instance_scope = "user"
    instance_policy = "replace"
    replace_policy = "delete"
    timeout = 300.0
    # The picks are the player's own, in every server, and are saved.
    state_scope = "user"
    persistent_slots = ("scoped",)
    # A pick is written to the store, and that write redraws the board.
    subscribed_actions = {"SCOPED_UPDATE"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.day = discord.utils.utcnow().date()
        # The player and the day decide where the prizes are, so the same chest
        # opens every time today and nothing about it needs storing.
        self.prizes = random.Random(f"{self.user_id} {self.day}").sample(PRIZES, len(PRIZES))

    def state_selector(self, state):
        return self.scoped_state_from(state).get("chest")

    def opened_in(self, scoped) -> list:
        """The cells opened today, in order. A chest from another day counts as none."""
        chest = scoped.get("chest", {})
        return chest["opened"] if chest.get("day") == str(self.day) else []

    def build_ui(self) -> None:
        self.clear_items()
        opened = self.opened_in(self.scoped_state)
        left = PICKS - len(opened)
        tomorrow = datetime.combine(self.day + timedelta(days=1), time(), timezone.utc)
        found = " \N{MIDDLE DOT} ".join(
            f"{emoji} {count} {noun}" for emoji, count, noun in (self.prizes[n] for n in opened)
        )
        self.add_item(
            card(
                "## Daily Chest",
                "-# Three picks a day",
                divider(),
                (
                    f"Pick {left} more!"
                    if left
                    else f"That's all for today! Next chest {discord.utils.format_dt(tomorrow, 'R')}."
                ),
                *button_grid(3, 3, partial(self.cell, opened)),
                divider(),
                f"**Rewards:** {found or 'nothing yet'}",
            )
        )

    def cell(self, opened: list, row: int, col: int) -> discord.ui.Button:
        number = row * 3 + col
        # An opened cell shows its prize on a green button that cannot be
        # clicked again: an indicator, so a plain discord.ui.Button.
        if number in opened:
            emoji, count, _ = self.prizes[number]
            return discord.ui.Button(
                label=str(count), emoji=emoji, style=discord.ButtonStyle.success, disabled=True
            )
        # Once the picks run out, every closed cell is disabled too. A click
        # sent before then that waits its turn finds its cell disabled and runs
        # nothing, so pick() needs no check of its own.
        return StatefulButton(
            label="?", disabled=len(opened) == PICKS, callback=partial(self.pick, number)
        )

    async def pick(self, number: int, interaction: discord.Interaction) -> None:
        await self.dispatch_scoped(
            lambda scoped: {
                "chest": {"day": str(self.day), "opened": [*self.opened_in(scoped), number]}
            }
        )


# // ========================================( Cog )======================================== // #


Labels = Literal["alpha", "numeric", "none"]


class V2GridsExample(commands.Cog, name="v2_grids_example"):
    """A daily chest, and grids drawn from a command's arguments."""

    def __init__(self, bot) -> None:
        self.bot = bot

    # // ==================( /daily_chest )================== // #

    @commands.hybrid_command(name="daily_chest", description="Open today's chest and pick three.")
    async def daily_chest(self, context: Context) -> None:
        await DailyChestView(context=context).send()

    # // ==================( /emoji_grid )================== // #

    @commands.hybrid_command(name="emoji_grid", description="Draw an emoji grid of any size.")
    @app_commands.describe(
        rows="Number of rows",
        cols="Number of columns",
        fill="The emoji in every cell",
        row_labels="Letters or numbers down the side",
        col_labels="Letters or numbers along the top",
    )
    async def emoji_grid(
        self,
        context: Context,
        rows: commands.Range[int, 1, 20],
        cols: commands.Range[int, 1, 20],
        fill: str = "\N{BLACK LARGE SQUARE}",
        row_labels: Labels = "none",
        col_labels: Labels = "none",
    ) -> None:
        try:
            grid = emoji_grid(
                rows,
                cols,
                fill=fill,
                row_labels=None if row_labels == "none" else row_labels,
                col_labels=None if col_labels == "none" else col_labels,
            )
        except ValueError as exc:
            # The builder checks what it is given: number labels stop at 10, and
            # the grid has to fit in one text. Its message says which.
            await context.send(
                f"That grid can't be drawn.\n```\n{exc}\n```",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        # Cells change after the grid is built: a block near the middle, then a
        # star in the corner.
        middle = rows // 2, cols // 2
        if rows >= 3 and cols >= 3:
            grid.fill_rect((middle[0] - 1, middle[1] - 1), middle, "\N{LARGE BLUE SQUARE}")
        grid[0, 0] = "\N{WHITE MEDIUM STAR}"

        view = DisplayLayoutView(
            context=context,
            container=card("## Emoji Grid", f"-# {rows} by {cols}", divider(), grid),
        )
        # The fill is whatever the person typed, so it must not notify anyone.
        await view.send(allowed_mentions=discord.AllowedMentions.none())

    # // ==================( /button_grid )================== // #

    @commands.hybrid_command(name="button_grid", description="Draw a grid of buttons.")
    @app_commands.describe(
        rows="Number of rows: up to 5 at 5 columns, 7 at 4, 9 at 3, 12 at 2, 17 at 1",
        cols="Number of columns: Discord fits 5 buttons in a row",
    )
    async def button_grid(
        self, context: Context, rows: commands.Range[int, 1, 18], cols: commands.Range[int, 1, 5]
    ) -> None:
        def cell(row: int, col: int) -> discord.ui.Button:
            # Nothing here answers a click, so these are plain disabled buttons.
            # /daily_chest is the board people click.
            return discord.ui.Button(label=f"{chr(ord('A') + row)}{col + 1}", disabled=True)

        # The card shares the message's 40 components with the grid, so a grid
        # that fits on its own can still be too big beside it.
        try:
            view = DisplayLayoutView(
                context=context,
                container=card(
                    "## Button Grid", f"-# {rows} by {cols}", *button_grid(rows, cols, cell)
                ),
            )
        except ValueError as exc:
            await context.send(f"That grid can't be drawn.\n```\n{exc}\n```", ephemeral=True)
            return
        await view.send()

    # // ==================( /grid_gallery )================== // #

    @commands.hybrid_command(name="grid_gallery", description="Show six emoji grid layouts.")
    async def grid_gallery(self, context: Context) -> None:
        dark, light = "\N{BLACK LARGE SQUARE}", "\N{WHITE LARGE SQUARE}"
        blue, green = "\N{LARGE BLUE SQUARE}", "\N{LARGE GREEN SQUARE}"

        plain = emoji_grid(4, 4, fill=light)

        columns = emoji_grid(3, 8, fill=dark, col_labels="numeric")
        columns.fill_rect((1, 0), (1, 7), blue)

        rows = emoji_grid(6, 3, fill=light, row_labels="alpha")
        rows.fill_rect((0, 1), (5, 1), green)

        # Any ten strings label ten columns. These start at 0, where "numeric"
        # starts at 1.
        keycaps = [
            f"{digit}\N{VARIATION SELECTOR-16}\N{COMBINING ENCLOSING KEYCAP}"
            for digit in "0123456789"
        ]
        custom = emoji_grid(3, 10, fill=dark, col_labels=keycaps)
        custom.fill_rect((1, 0), (1, 9), blue)

        corner = emoji_grid(
            4,
            4,
            fill=dark,
            row_labels="alpha",
            col_labels="numeric",
            corner="\N{WAVING BLACK FLAG}",
        )
        for n in range(4):
            corner[n, n] = "\N{WHITE MEDIUM STAR}"

        # One line sets many cells at once.
        heart = emoji_grid(5, 5, fill=light)
        shape = [".x.x.", "xxxxx", "xxxxx", ".xxx.", "..x.."]
        heart[[(row, col) for row in range(5) for col in range(5) if shape[row][col] == "x"]] = (
            "\N{HEAVY BLACK HEART}\N{VARIATION SELECTOR-16}"
        )

        layouts = [
            ("Plain", "emoji_grid(4, 4, fill=...)", plain),
            ("Numbered Columns", 'col_labels="numeric"', columns),
            ("Lettered Rows", 'row_labels="alpha"', rows),
            ("Your Own Labels", 'col_labels=["0", "1", ...]', custom),
            ("Both, With a Corner", "corner=...", corner),
            ("Many Cells at Once", "grid[cells] = ...", heart),
        ]
        shown = []
        for name, call, grid in layouts:
            shown += [divider(), f"**{name}**\n-# `{call}`", grid]
        await DisplayLayoutView(context=context, container=card("## Grid Gallery", *shown)).send()


async def setup(bot) -> None:
    # Saves the day's picks to disk. Install it from your bot's setup_hook::
    #
    #     from cascadeui import PersistenceMiddleware, SQLiteBackend, setup_middleware
    #     await setup_middleware(
    #         PersistenceMiddleware(backend=SQLiteBackend("cascadeui.db"), bot=self),
    #     )
    await bot.add_cog(V2GridsExample(bot=bot))
