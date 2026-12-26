"""
V2 Attachments -- Uploading Images and Files
============================================

Three cards that show an uploaded file, and a panel that swaps its image.

A card names a file, and the upload carries its bytes. ``gallery(file)`` puts
the name in the card; the file itself travels one of two ways:

    - With the send: ``view.send(files=[...])``. Enough for a card whose files
      never change, since a later edit keeps what the message holds.
    - From the view: ``get_files()``, asked at every send and edit, which
      uploads a file only when it changed. The way for a panel that changes
      its image, as ``/attach_swap`` does.

Discord refuses a card that names a file the message does not have.

Commands:
    /attach_gallery    Two avatars side by side
    /attach_section    A person and the bot, each beside their avatar
    /attach_download   A text file to download
    /attach_swap       One image that changes when Swap is clicked

Usage:
    Load this cog in your bot. Requires: pip install pycascadeui discord.py

The guide's page on this is Files and Media:
https://hollowthesilver.github.io/CascadeUI/guide/components/files/
"""

# // ========================================( Modules )======================================== // #


import io

import discord
from discord.ext import commands
from discord.ext.commands import Context
from discord.ui import ActionRow

from cascadeui import (
    DisplayLayoutView,
    StatefulButton,
    StatefulLayoutView,
    card,
    divider,
    fetch_as_file,
    file_attachment,
    gallery,
    image_section,
)

# // ========================================( Helpers )======================================== // #


def avatar_urls(context: Context) -> list[str]:
    """The person's avatar and the bot's, small enough to download quickly."""
    people = context.author, context.bot.user or context.author
    return [person.display_avatar.with_size(256).url for person in people]


async def avatar_files(context: Context) -> list[discord.File]:
    """Both avatars, downloaded. Each file needs a name of its own."""
    return [
        await fetch_as_file(url, f"avatar_{n}.png") for n, url in enumerate(avatar_urls(context))
    ]


# // ========================================( Swap View )======================================== // #


class SwapView(StatefulLayoutView):
    """One image at a time, changed in place."""

    owner_only = True
    exit_policy = "delete"
    timeout = 180.0

    def __init__(self, *args, urls, **kwargs):
        super().__init__(*args, **kwargs)
        self.urls = list(urls)
        self.swaps = 0
        self.file = None

    async def on_load(self) -> None:
        # Each download takes a new name, so the card never names an image the
        # message held before.
        url = self.urls[self.swaps % len(self.urls)]
        self.file = await fetch_as_file(url, f"swap_{self.swaps}.png")

    def get_files(self):
        return self.file

    def build_ui(self) -> None:
        self.clear_items()
        shown = self.swaps % len(self.urls) + 1
        self.add_item(
            card(
                "## Avatars",
                f"-# {shown} of {len(self.urls)}",
                divider(),
                gallery(self.file),
                ActionRow(
                    StatefulButton(
                        label="Swap", style=discord.ButtonStyle.primary, callback=self.swap
                    ),
                    self.make_exit_button(),
                ),
            )
        )

    async def swap(self, interaction: discord.Interaction) -> None:
        # A download that fails, or an edit that never lands, leaves the last
        # image on the message, so the count and the file go back to it.
        with self.restore_on_dropped_render("swaps", "file", rebuild=self.build_ui):
            self.swaps += 1
            await self.reload()


# // ========================================( Cog )======================================== // #


class V2AttachmentsExample(commands.Cog, name="v2_attachments_example"):
    """Uploaded images and files, shown in cards."""

    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.hybrid_command(name="attach_gallery", description="Show two avatars side by side.")
    async def attach_gallery(self, context: Context) -> None:
        # Two downloads can take longer than the 3 seconds a command has to answer.
        await context.defer()
        files = await avatar_files(context)
        view = DisplayLayoutView(
            context=context, container=card("## Avatars", divider(), gallery(*files))
        )
        await view.send(files=files)

    @commands.hybrid_command(name="attach_section", description="Show you and the bot.")
    async def attach_section(self, context: Context) -> None:
        await context.defer()
        files = await avatar_files(context)
        # A name can hold * or _, which would read as formatting.
        names = [
            discord.utils.escape_markdown(person.display_name)
            for person in (context.author, context.bot.user or context.author)
        ]
        view = DisplayLayoutView(
            context=context,
            container=card(
                "## Who's Here",
                divider(),
                image_section(f"**{names[0]}**", "Ran the command", url=files[0]),
                image_section(f"**{names[1]}**", "Answered it", url=files[1]),
            ),
        )
        await view.send(files=files)

    @commands.hybrid_command(name="attach_download", description="Send a text file to download.")
    async def attach_download(self, context: Context) -> None:
        # Written in memory: nothing is saved on the bot's own disk.
        notes = "Meeting notes\n\n- Ship the release\n- Update the docs\n"
        file = discord.File(io.BytesIO(notes.encode("utf-8")), filename="notes.txt")
        view = DisplayLayoutView(
            context=context,
            container=card("## Your Notes", "Ready to download.", file_attachment(file)),
        )
        await view.send(file=file)

    @commands.hybrid_command(name="attach_swap", description="Show an image you can swap.")
    async def attach_swap(self, context: Context) -> None:
        # No files here: the view downloads its own and hands them to the send.
        await SwapView(context=context, urls=avatar_urls(context)).send()


async def setup(bot) -> None:
    await bot.add_cog(V2AttachmentsExample(bot=bot))
