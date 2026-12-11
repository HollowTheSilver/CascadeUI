"""
V2 Grids -- CascadeUI Dynamic Grid Display Showcase
===================================================

A showcase for the grid helpers plus the V2 media builders:

    - emoji_grid()    -- live TextDisplay subclass with mutable cells,
                        optional axis labels, and bulk assignment
    - button_grid()   -- (row, col) -> Button factory packed into ActionRows,
                        within Discord's 5-per-row and 40-component caps
    - gallery()       -- MediaGallery from any MediaInput: a URL string, a
                        discord.File, or an UnfurledMediaItem (a
                        discord.Asset is read through its .url)
    - image_section() -- Section with a Thumbnail accessory

This cog demonstrates that grids and media components are standalone
primitives: they can be assembled from slash-command arguments and dropped
into any V2 card without surrounding game logic. The buttons produced by
/button_grid are disabled on purpose -- that showcase only exercises the
rendering path. /daily_chest is the interactive one: a pick board whose
cells open on click. For full games on a grid, see `v2_battleship.py` and
`v2_tictactoe.py`.

Commands:
    /daily_chest    A pick board: three picks, each opening a cell to show
                    its prize
    /emoji_grid     Render an EmojiGrid from slash arguments
    /button_grid    Render a disabled button grid from slash arguments
    /grid_gallery   Eight grid-layout variants (card() with emoji_grid() and
                    button_grid(); for the gallery() media builder see
                    /image_gallery)
    /image_gallery  Render a MediaGallery + Thumbnail Section from
                    invoker/bot avatars to demonstrate the media builders

Usage:
    Load this cog in your bot. Requires: pip install pycascadeui discord.py
"""

# // ========================================( Modules )======================================== // #


from functools import partial
from typing import Literal, Optional

import discord
from discord import app_commands
from discord.ext import commands
from discord.ext.commands import Context
from discord.ui import TextDisplay

from cascadeui import (
    StatefulButton,
    StatefulLayoutView,
    button_grid,
    card,
    divider,
    emoji_grid,
    gallery,
    gap,
    image_section,
)

# // ========================================( Showcase View )======================================== // #


class GridShowcaseView(StatefulLayoutView):
    """Display-only host for a pre-built card of grid components.

    The view owns no state and subscribes to no actions -- its only job
    is to ferry a prebuilt component list into a V2 message.
    """

    owner_only = True
    # /grid_gallery posts three of these at once; a limit would make each
    # send replace the one before it.
    instance_limit = None
    subscribed_actions = set()
    timeout = 180.0

    def __init__(self, *args, items=None, **kwargs):
        super().__init__(*args, **kwargs)
        # Components are populated at construction time and never mutate
        # afterwards, so no ``build_ui`` is needed, and the empty
        # ``subscribed_actions`` keeps any dispatch from redrawing it.
        for item in items or ():
            self.add_item(item)


# // ========================================( Daily Chest View )======================================== // #


COIN, GEM, KEY = "\N{COIN}", "\N{GEM STONE}", "\N{KEY}"
# One prize under each cell, row by row: its emoji, how many, and the word for them.
PRIZES = [
    [(COIN, 50, "coins"), (GEM, 1, "gem"), (GEM, 2, "gems")],
    [(KEY, 1, "key"), (COIN, 100, "coins"), (GEM, 2, "gems")],
    [(COIN, 30, "coins"), (KEY, 2, "keys"), (COIN, 10, "coins")],
]
PICKS = 3


class DailyChestView(StatefulLayoutView):
    """A pick board: nine closed cells and three picks, each opening its cell.

    The whole board is built from ``self.opened``, so the line under the
    heading, every cell, and the rewards line always agree. The picks live on
    the view, so each /daily_chest is a new chest; a bot that allows one chest
    a day keeps the picks in scoped state instead.
    """

    # Only the person who opened the chest picks from it.
    owner_only = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.opened = []
        self.build_ui()

    def build_ui(self) -> None:
        self.clear_items()
        left = PICKS - len(self.opened)
        prizes = (PRIZES[row][col] for row, col in self.opened)
        found = " \N{MIDDLE DOT} ".join(f"{emoji} {count} {noun}" for emoji, count, noun in prizes)
        self.add_item(
            card(
                "## Daily Chest",
                "-# Three picks a day",
                divider(),
                f"Pick {left} more!" if left else "That's all for today!",
                *button_grid(3, 3, self.cell),
                divider(),
                f"**Rewards:** {found or 'nothing yet'}",
            )
        )

    def cell(self, row: int, col: int) -> discord.ui.Button:
        # An opened cell shows its prize on a green button that cannot be
        # clicked again: an indicator, so a plain discord.ui.Button.
        if (row, col) in self.opened:
            emoji, count, _ = PRIZES[row][col]
            return discord.ui.Button(
                label=str(count), emoji=emoji, style=discord.ButtonStyle.success, disabled=True
            )
        # Once the picks run out, every closed cell is disabled too. A click
        # sent before then that waits its turn finds its cell disabled and runs
        # nothing, so pick() needs no check of its own.
        return StatefulButton(
            label="?",
            disabled=len(self.opened) == PICKS,
            callback=partial(self.pick, row, col),
        )

    async def pick(self, row: int, col: int, interaction: discord.Interaction) -> None:
        self.opened.append((row, col))
        await self.redraw()


# // ========================================( Helpers )======================================== // #


AxisPreset = Literal["alpha", "numeric", "none"]


def _resolve_preset(value: AxisPreset) -> Optional[str]:
    """Map the slash-command enum to the emoji_grid() argument."""
    return None if value == "none" else value


async def _send_showcase(context: Context, items) -> None:
    """Build a GridShowcaseView around the given items and send it."""
    view = GridShowcaseView(context=context, items=items)
    await view.send()


# // ========================================( Cog )======================================== // #


class V2GridsExample(commands.Cog, name="v2_grids_example"):
    """Dynamic grid display showcase."""

    def __init__(self, bot) -> None:
        self.bot = bot

    # // ==================( /daily_chest )================== // #

    @commands.hybrid_command(
        name="daily_chest",
        description="Open a chest of nine cells and pick three.",
    )
    async def daily_chest_cmd(self, context: Context) -> None:
        """Send a pick board whose cells open on click to show their prizes."""
        await DailyChestView(context=context).send()

    # // ==================( /emoji_grid )================== // #

    @commands.hybrid_command(
        name="emoji_grid",
        description="Render a dynamic EmojiGrid from slash arguments.",
    )
    @app_commands.describe(
        rows="Number of rows (1-20 for readability).",
        cols="Number of columns (1-20 for readability).",
        fill="Fill emoji for empty cells.",
        row_labels="Row label preset, or 'none' to omit.",
        col_labels="Column label preset, or 'none' to omit.",
    )
    async def emoji_grid_cmd(
        self,
        context: Context,
        rows: int,
        cols: int,
        fill: str = "\N{BLACK LARGE SQUARE}",
        row_labels: AxisPreset = "none",
        col_labels: AxisPreset = "none",
    ) -> None:
        """Render a standalone EmojiGrid from user-supplied dimensions.

        The grid is built with a couple of demo overlays (a star in the
        top-left and a filled rectangle in the interior) to show mutable
        cells and fill_rect() without needing a game.
        """
        try:
            grid = emoji_grid(
                rows,
                cols,
                fill=fill,
                row_labels=_resolve_preset(row_labels),
                col_labels=_resolve_preset(col_labels),
            )
        except (ValueError, TypeError) as exc:
            # The library validates at construction; the reply shows its
            # error message verbatim.
            await context.send(f"\N{WARNING SIGN}\N{VARIATION SELECTOR-16} `{exc}`", ephemeral=True)
            return

        # Demo overlays: a 2x2 accent block near the center, then a star in
        # the top-left, painted last because on a 3x3 grid the block covers
        # that corner.
        if rows >= 3 and cols >= 3:
            mid_r, mid_c = rows // 2, cols // 2
            grid.fill_rect(
                (max(0, mid_r - 1), max(0, mid_c - 1)),
                (min(rows - 1, mid_r), min(cols - 1, mid_c)),
                "\N{LARGE BLUE SQUARE}",
            )
        grid[(0, 0)] = "\N{WHITE MEDIUM STAR}"

        showcase = card(
            f"## EmojiGrid `{rows}x{cols}`",
            TextDisplay(
                f"-# fill=`{fill}` \N{BULLET} row_labels=`{row_labels}` "
                f"\N{BULLET} col_labels=`{col_labels}`"
            ),
            divider(),
            grid,
            color=discord.Color.blurple(),
        )
        await _send_showcase(context, [showcase])

    # // ==================( /button_grid )================== // #

    @commands.hybrid_command(
        name="button_grid",
        description="Render a disabled button grid from slash arguments.",
    )
    @app_commands.describe(
        rows="Number of rows (up to 6 at 5 columns, 7 at 4, 9 at 3, 12 at 2, 18 at 1).",
        cols="Number of columns (1-5, Discord cap).",
        label_style="How to label each cell: coords (A1), numeric (0,1,2...), or blank.",
    )
    async def button_grid_cmd(
        self,
        context: Context,
        rows: int,
        cols: int,
        label_style: Literal["coords", "numeric", "blank"] = "coords",
    ) -> None:
        """Render an inert button grid from user-supplied dimensions.

        Every button is disabled with no callback -- the showcase is
        purely visual. /daily_chest is the board people click.
        """

        def cell_factory(row: int, col: int) -> discord.ui.Button:
            if label_style == "coords":
                label = f"{chr(ord('A') + row)}{col + 1}"
            elif label_style == "numeric":
                label = str(row * cols + col)
            else:
                label = "\N{MIDDLE DOT}"
            # Non-interactive indicators use discord.ui.Button directly.
            # StatefulButton is for interactive buttons with callbacks.
            return discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.secondary,
                disabled=True,
            )

        header = card(
            f"## button_grid `{rows}x{cols}`",
            TextDisplay(f"-# label_style=`{label_style}` \N{BULLET} buttons are display-only"),
            color=discord.Color.green(),
        )
        # The header shares the message's 40-component cap with the grid, so
        # a grid button_grid accepts can still overflow once it is added.
        try:
            action_rows = button_grid(rows, cols, cell_factory)
            await _send_showcase(context, [header, gap(), *action_rows])
        except (ValueError, TypeError) as exc:
            await context.send(f"\N{WARNING SIGN}\N{VARIATION SELECTOR-16} `{exc}`", ephemeral=True)

    # // ==================( /grid_gallery )================== // #

    @commands.hybrid_command(
        name="grid_gallery",
        description="Render eight grid variations across three showcase messages.",
    )
    async def grid_gallery_cmd(self, context: Context) -> None:
        """Render a full variation set across three showcase messages.

        Covers the feature surface in one command:

            1. Blank square -- raw fill, no labels, no overlays.
            2. Wide rectangle -- 3x8 with numeric column headers only.
            3. Custom 0-indexed axis -- any Sequence[str] works as labels.
            4. Tall rectangle -- 6x3 with alpha row labels only.
            5. Fully labeled square -- alpha + numeric, custom corner.
            6. Bulk-assigned pattern -- iterable-of-keys assignment.
            7. 2x5 inert button strip -- rectangular button_grid.
            8. 5x5 inert button grid -- a dense square board.

        Split across three sends because Discord's 40-component View cap
        counts every nested container child recursively, and a 5x5
        button grid alone contributes 30 components.
        """
        # 1. Blank square: nothing overlaid, shows the raw fill primitive.
        blank = emoji_grid(4, 4, fill="\N{WHITE LARGE SQUARE}")

        # 2. Wide rectangle with column headers only. fill_rect shows a
        # wide stripe that reads clearly in a non-square aspect ratio.
        wide = emoji_grid(3, 8, fill="\N{BLACK LARGE SQUARE}", col_labels="numeric")
        wide.fill_rect((1, 0), (1, 7), "\N{LARGE BLUE SQUARE}")

        # 3. Custom 0-indexed column labels -- demonstrates that axis
        # presets are optional; any Sequence[str] of the right length
        # works. Starts at 0 instead of the "numeric" preset's 1, using
        # the keycap-zero glyph that the preset deliberately omits.
        zero_indexed = [
            f"{d}\N{VARIATION SELECTOR-16}\N{COMBINING ENCLOSING KEYCAP}" for d in "0123456789"
        ]
        custom_axis = emoji_grid(3, 10, fill="\N{BLACK LARGE SQUARE}", col_labels=zero_indexed)
        custom_axis.fill_rect((1, 0), (1, 9), "\N{LARGE BLUE SQUARE}")

        # 4. Tall rectangle with row labels only -- the mirror of #2,
        # exercising the "row labels without column headers" state.
        tall = emoji_grid(6, 3, fill="\N{WHITE LARGE SQUARE}", row_labels="alpha")
        tall.fill_rect((0, 1), (5, 1), "\N{LARGE GREEN SQUARE}")

        # 5. Fully labeled square with an explicit corner cell -- the
        # four-state axis matrix in its most decorated form.
        full = emoji_grid(
            4,
            4,
            fill="\N{BLACK LARGE SQUARE}",
            row_labels="alpha",
            col_labels="numeric",
            corner="\N{WAVING BLACK FLAG}",
        )
        for i in range(4):
            full[(i, i)] = "\N{WHITE MEDIUM STAR}"

        # 6. Bulk iterable assignment -- one statement paints a heart.
        pattern = emoji_grid(5, 5, fill="\N{WHITE LARGE SQUARE}")
        heart_cells = [
            (0, 1),
            (0, 3),
            (1, 0),
            (1, 1),
            (1, 2),
            (1, 3),
            (1, 4),
            (2, 0),
            (2, 1),
            (2, 2),
            (2, 3),
            (2, 4),
            (3, 1),
            (3, 2),
            (3, 3),
            (4, 2),
        ]
        pattern[heart_cells] = "\N{HEAVY BLACK HEART}\N{VARIATION SELECTOR-16}"

        # 7. 2x5 inert button strip -- rectangular button_grid form.
        def strip_factory(row: int, col: int) -> discord.ui.Button:
            return discord.ui.Button(
                label=str(row * 5 + col),
                style=discord.ButtonStyle.primary,
                disabled=True,
            )

        strip_rows = button_grid(2, 5, strip_factory)

        # 8. 5x5 coord button grid -- a dense square board.
        def coord_factory(row: int, col: int) -> discord.ui.Button:
            return discord.ui.Button(
                label=f"{chr(ord('A') + row)}{col + 1}",
                style=discord.ButtonStyle.secondary,
                disabled=True,
            )

        coord_rows = button_grid(5, 5, coord_factory)

        emoji_gallery = card(
            "## Grid Gallery",
            TextDisplay("-# Eight variations rendered from a single command."),
            divider(),
            TextDisplay("**1. Blank 4\N{MULTIPLICATION SIGN}4**  `emoji_grid(4, 4, fill=...)`"),
            blank,
            divider(),
            TextDisplay(
                "**2. Wide 3\N{MULTIPLICATION SIGN}8**  `col_labels='numeric'` + fill_rect stripe"
            ),
            wide,
            divider(),
            TextDisplay(
                "**3. Custom axis 3\N{MULTIPLICATION SIGN}10**  0-indexed `col_labels=[0\N{VARIATION SELECTOR-16}\N{COMBINING ENCLOSING KEYCAP}..9\N{VARIATION SELECTOR-16}\N{COMBINING ENCLOSING KEYCAP}]` "
                "(any `Sequence[str]` works)"
            ),
            custom_axis,
            divider(),
            TextDisplay(
                "**4. Tall 6\N{MULTIPLICATION SIGN}3**  `row_labels='alpha'` + fill_rect column"
            ),
            tall,
            divider(),
            TextDisplay(
                "**5. Labeled 4\N{MULTIPLICATION SIGN}4**  `row_labels='alpha'`, "
                "`col_labels='numeric'`, custom corner, diagonal accent"
            ),
            full,
            divider(),
            TextDisplay(
                "**6. Bulk assign 5\N{MULTIPLICATION SIGN}5**  iterable-of-keys paints in one statement"
            ),
            pattern,
            color=discord.Color.gold(),
        )

        # The first of three sends (see the docstring for the split).
        await _send_showcase(context, [emoji_gallery])

        strip_header = card(
            "## 7. button_grid 2\N{MULTIPLICATION SIGN}5  (rectangular strip, primary style)",
            color=discord.Color.blurple(),
        )
        await _send_showcase(context, [strip_header, gap(), *strip_rows])

        coord_header = card(
            "## 8. button_grid 5\N{MULTIPLICATION SIGN}5  (coord labels)",
            color=discord.Color.green(),
        )
        await _send_showcase(context, [coord_header, gap(), *coord_rows])

    # // ==================( /image_gallery )================== // #

    @commands.hybrid_command(
        name="image_gallery",
        description="Render a MediaGallery + Thumbnail Section from avatars.",
    )
    @app_commands.describe(
        layout="``gallery`` renders a side-by-side MediaGallery; "
        "``section`` renders one Thumbnail Section per avatar.",
    )
    async def image_gallery_cmd(
        self,
        context: Context,
        layout: Literal["gallery", "section"] = "gallery",
    ) -> None:
        """Render the V2 media builders from a small set of stable URLs.

        The invoker and the bot supply their own avatar URLs, which Discord
        serves indefinitely from its CDN -- no external host needed. The
        builders both accept the ``MediaInput`` union (a URL string, a
        ``discord.File`` whose ``.uri`` is read internally, or an
        ``UnfurledMediaItem``) and coerce a ``discord.Asset`` through its
        ``.url``; this showcase uses URL strings so the example runs
        without local file assets. For the ``discord.File`` form plus ``view.send(files=[...])``
        pairing, see
        https://hollowthesilver.github.io/CascadeUI/guide/components/files/#uploading-a-file
        """
        invoker_url = context.author.display_avatar.url
        bot_user = context.bot.user
        bot_url = bot_user.display_avatar.url if bot_user is not None else invoker_url

        if layout == "gallery":
            showcase = card(
                "## MediaGallery",
                TextDisplay(
                    "-# Two avatars side by side via `gallery(*urls)`. "
                    "Each accepts a URL string or a `discord.File`."
                ),
                divider(),
                gallery(
                    invoker_url,
                    bot_url,
                    descriptions=[f"{context.author.display_name}", "Bot"],
                ),
                color=discord.Color.purple(),
            )
        else:
            showcase = card(
                "## Image Sections",
                TextDisplay(
                    "-# `image_section(*text, url=...)` pairs one to three "
                    "text lines with a Thumbnail accessory."
                ),
                divider(),
                image_section(f"**{context.author.display_name}**", "Invoker", url=invoker_url),
                image_section(f"**{bot_user.name if bot_user else 'Bot'}**", "Bot", url=bot_url),
                color=discord.Color.purple(),
            )

        await _send_showcase(context, [showcase])


async def setup(bot) -> None:
    await bot.add_cog(V2GridsExample(bot=bot))
