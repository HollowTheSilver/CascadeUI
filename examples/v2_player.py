"""
V2 Player -- CascadeUI Timer-Driven Card
========================================

A music player card that moves on its own: the progress bar fills and the
clock runs with no click, and Back, Pause, Skip, and Up Next answer the
person who opened it. Demonstrates:

    - ``create_task(key=)`` for a timer the view owns, cancelled when it closes,
      and kept to one timer however often ``on_load()`` runs
    - ``redraw()`` from that timer, which sends nothing while the card is
      unchanged (a paused player), and a timer that outlives one failed edit
    - ``Collapsible`` for a queue that opens inside the card
    - ``render_progress()``, ``gallery()``, and ``button_row()`` with
      emoji-only buttons

The tracks are a fixed list. A bot that streams audio keeps its own queue
and calls ``play()`` when a song ends. discord.py runs
``VoiceClient.play(after=)`` on its audio thread, so pass the call back to
the event loop with
``asyncio.run_coroutine_threadsafe(view.play(index), bot.loop)``.

Commands:
    /player   Open the player

Usage:
    Load this cog in your bot. Requires: pip install pycascadeui discord.py
"""

# // ========================================( Modules )======================================== // #


import asyncio
import time

from discord.ext import commands
from discord.ext.commands import Context

from cascadeui import (
    DISCORD_CALL_ERRORS,
    Collapsible,
    RowButton,
    StatefulLayoutView,
    button_row,
    card,
    divider,
    gallery,
    render_progress,
)

# // ========================================( Tracks )======================================== // #


COVERS = "https://raw.githubusercontent.com/HollowTheSilver/CascadeUI/main/assets/examples/player/"
TRACKS = [
    ("Midnight Drive", "The Neon Hours", 225, COVERS + "drive.png"),
    ("Glass Harbor", "Lowtide", 198, COVERS + "harbor.png"),
    ("Paper Satellites", "Fable Coast", 241, COVERS + "satellites.png"),
]
# The bar's width in cells; the timer wakes once per cell.
CELLS = 16

BACK = "\N{BLACK LEFT-POINTING DOUBLE TRIANGLE WITH VERTICAL BAR}\N{VARIATION SELECTOR-16}"
PAUSE = "\N{DOUBLE VERTICAL BAR}\N{VARIATION SELECTOR-16}"
PLAY = "\N{BLACK RIGHT-POINTING TRIANGLE}\N{VARIATION SELECTOR-16}"
SKIP = "\N{BLACK RIGHT-POINTING DOUBLE TRIANGLE WITH VERTICAL BAR}\N{VARIATION SELECTOR-16}"
DOT = "\N{MIDDLE DOT}"


def clock(seconds):
    seconds = int(seconds)
    return f"{seconds // 60}:{seconds % 60:02d}"


# // ========================================( Player View )======================================== // #


class NowPlaying(StatefulLayoutView):
    """A card that plays through TRACKS, drawn again by its own timer."""

    # Only the person who opened the player controls it, and a second one the
    # same person opens in that server deletes the first.
    owner_only = True
    instance_limit = 1
    instance_scope = "user_guild"
    instance_policy = "replace"
    replace_policy = "delete"

    # Every tick that lands counts as activity, so a playing card stays open.
    # A paused one sends nothing, and closes ten minutes after its last click
    # or change.
    timeout = 600.0

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.index, self.started, self.paused_at = 0, time.monotonic(), None
        # Built once; each redraw, the timer's included, renders this same queue.
        self.queue = Collapsible(label="Up Next", expanded_label="Hide", reveal=self.up_next)

    @property
    def elapsed(self):
        now = time.monotonic() if self.paused_at is None else self.paused_at
        return min(int(now - self.started), TRACKS[self.index][2])

    async def on_load(self):
        # Owned by the view, so exit() and a timeout cancel it. on_load() runs
        # again on reload(), and the key keeps one timer: each call replaces the last.
        self.create_task(self.keep_time(), key="ticker")

    async def keep_time(self):
        while True:
            length = TRACKS[self.index][2]
            # One cell of the bar: about every 14 seconds for a 3:45 song.
            await asyncio.sleep(length / CELLS)
            try:
                if self.paused_at is None and self.elapsed >= length:
                    # After the last song the card waits on the first, paused.
                    await self.play(self.index + 1, paused=self.index + 1 == len(TRACKS))
                else:
                    # Sends nothing while the card is unchanged, as when paused.
                    await self.redraw()
            except DISCORD_CALL_ERRORS:
                # Discord refused this one edit. Raised out of the loop, it would
                # end the timer, and the clock would stand still for good.
                pass

    def build_ui(self):
        title, artist, length, cover = TRACKS[self.index]
        elapsed, playing = self.elapsed, self.paused_at is None
        bar = render_progress(
            elapsed,
            length,
            width=CELLS,
            filled="\N{BOX DRAWINGS HEAVY HORIZONTAL}",
            empty="\N{BOX DRAWINGS LIGHT HORIZONTAL}",
            show_percent=False,
        )
        self.clear_items()
        self.add_item(
            card(
                gallery(cover),
                divider(),
                f"## {title}\n{artist}" + ("" if playing else f" {DOT} Paused"),
                f"`{clock(elapsed)} {bar} {clock(length)}`",
                button_row(
                    [
                        # Two quick clicks move two songs. By default the second
                        # click of a double-click is dropped.
                        RowButton(None, self.back, emoji=BACK, allow_double_click=True),
                        # Separate callbacks, so a click does what its face
                        # showed, even after a later redraw replaced it.
                        RowButton(
                            None,
                            self.pause if playing else self.resume,
                            emoji=PAUSE if playing else PLAY,
                        ),
                        RowButton(None, self.skip, emoji=SKIP, allow_double_click=True),
                    ]
                ),
                # The queue's trigger, and the list under it once it is open.
                *self.queue.render(self),
            )
        )

    def up_next(self):
        # The next ten at most, so a long list stays within one text block.
        # With nothing queued the queue opens empty.
        rest = (TRACKS[self.index + 1 :] + TRACKS[: self.index])[:10]
        lines = (
            f"{n}. **{title}** {DOT} {artist}" for n, (title, artist, *_) in enumerate(rest, 1)
        )
        return "\n".join(lines) or None

    async def pause(self, interaction):
        if self.paused_at is None:
            self.paused_at = time.monotonic()
            await self.redraw()

    async def resume(self, interaction):
        if self.paused_at is not None:
            self.started += time.monotonic() - self.paused_at
            self.paused_at = None
            await self.redraw()

    async def skip(self, interaction):
        await self.play(self.index + 1)

    async def back(self, interaction):
        await self.play(self.index - 1)

    async def play(self, index, paused=False):
        now = time.monotonic()
        self.index, self.started, self.paused_at = index % len(TRACKS), now, now if paused else None
        await self.redraw()


# // ========================================( Cog )======================================== // #


class PlayerCog(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.hybrid_command(name="player", description="Open the music player")
    async def player(self, context: Context):
        await NowPlaying(context=context).send()


async def setup(bot) -> None:
    await bot.add_cog(PlayerCog(bot=bot))
