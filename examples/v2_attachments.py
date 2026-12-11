"""
V2 Attachments -- CascadeUI File and Attachment Surface
========================================================

Demonstrates the V2 media builder family with local file uploads:

    * ``gallery()``         : MediaGallery from MediaInput references
    * ``image_section()``   : Section with Thumbnail accessory
    * ``file_attachment()`` : Downloadable File component card
    * ``fetch_as_file()``   : a URL fetched into an in-memory ``discord.File``

The bytes and the reference are independent. The builder emits an
``attachment://<filename>`` reference into the component tree; the
matching ``discord.File`` carries the bytes. Both halves must travel
together: Discord refuses a send, or an edit, that leaves a reference in
the tree without its file. The commands show both ways to carry the bytes:

    * Pass them to the call, ``view.send(files=[...])``, as the three
      display commands do. A view that never changes its images needs
      nothing more: an edit that does not mention attachments keeps what
      the message already holds.
    * Return them from the view's ``get_files()``, as ``/attach_swap``
      does. Every send and edit the library makes then carries them,
      ``reload()`` included, and an edit uploads only when a file changed.
      An edit's attachment list replaces the message's, so this is the
      shape for a view that changes its images.

Commands:
    /attach_gallery   gallery(*media: MediaInput) with two avatars
    /attach_section   Stacked image_section() rows with Thumbnail accessories
    /attach_download  file_attachment() with an in-memory text report
    /attach_swap      An image swapped through on_load(), get_files(), and reload()

Source assets: Discord avatar CDN URLs and in-memory ``BytesIO`` blobs;
no external host or local files needed. ``ctx.author.display_avatar.url``
and ``ctx.bot.user.display_avatar.url`` resolve indefinitely against
Discord's CDN.

The conceptual reference is Files and Media:
https://hollowthesilver.github.io/CascadeUI/guide/components/files/

Usage:
    Load this cog in your bot. Requires: pip install pycascadeui discord.py
    (aiohttp comes with discord.py).
"""

# // ========================================( Modules )======================================== // #


import io

import aiohttp
import discord
from discord.ext import commands
from discord.ext.commands import Context
from discord.ui import ActionRow, TextDisplay

from cascadeui import (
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


def _bot_report_file() -> discord.File:
    """Build an in-memory text report for the ``file_attachment`` demo.

    ``file_attachment()`` renders downloadable files (PDF, ZIP, TXT, ...)
    as inline cards. The contents are a plain UTF-8 blob so the example
    runs without external assets.
    """
    payload = (
        "CascadeUI attachment surface report\n"
        "------------------------------------------\n"
        "Builders: gallery(), image_section(), file_attachment()\n"
        "Type alias: MediaInput = Union[str, discord.File, discord.UnfurledMediaItem]\n"
        "Also accepted: discord.Asset (read through .url)\n"
        "Send kwargs: view.send(file=) and view.send(files=[...])\n"
        "Refresh: view.refresh(attachments=[...])  -- replacement list\n"
        "View hook: get_files()  -- the files every send and edit carries\n"
    )
    return discord.File(io.BytesIO(payload.encode("utf-8")), filename="report.txt")


# // ========================================( Views )======================================== // #


class _GalleryView(StatefulLayoutView):
    """MediaGallery layout: ``gallery(*media)`` with attached files."""

    owner_only = True
    # Throwaway demo panel: Exit removes the message instead of leaving a
    # frozen card in the channel. The exit helper below reads this.
    exit_policy = "delete"
    timeout = 180.0
    state_scope = None

    def __init__(self, *args, files, **kwargs):
        super().__init__(*args, **kwargs)
        # gallery() accepts MediaInput per item -- ``discord.File``
        # instances resolve via ``.uri`` (``attachment://<filename>``)
        # at the builder boundary; the bytes upload via ``send(files=)``.
        self.add_item(
            card(
                "## Gallery layout",
                TextDisplay(
                    "-# `gallery(*media: MediaInput)` accepts URL strings "
                    "or `discord.File` instances. Bytes upload via `files=`."
                ),
                divider(),
                gallery(*files),
            )
        )
        self.add_exit_button()


def _avatar_urls(ctx: Context) -> list[str]:
    """The invoker's and the bot's avatar URLs, the invoker's twice without a bot user."""
    author = ctx.author.display_avatar.with_size(128).url
    bot_user = ctx.bot.user
    return [author, bot_user.display_avatar.with_size(128).url if bot_user else author]


def _section_labels(invoker_name: str, bot_name: str) -> list[tuple[str, str]]:
    """Build the (name, role) pairs ``_SectionView`` renders.

    Each pair becomes two text children of one Section, so the name and the
    role render as separate lines.
    """
    return [(f"**{invoker_name}**", "Invoker"), (f"**{bot_name}**", "Bot")]


class _SectionView(StatefulLayoutView):
    """Section + Thumbnail layout: one row per attached file."""

    owner_only = True
    exit_policy = "delete"
    timeout = 180.0
    state_scope = None

    def __init__(self, *args, files, labels, **kwargs):
        super().__init__(*args, **kwargs)
        # ``image_section.url`` accepts the same MediaInput union; one
        # Section per file renders a stacked Thumbnail layout.
        self.add_item(
            card(
                "## Section layout",
                TextDisplay(
                    "-# `image_section(*text, url=...)` pairs one to three "
                    "text lines with a Thumbnail accessory."
                ),
                divider(),
                *(
                    # A Section takes up to three text children.
                    image_section(name, role, url=f)
                    for (name, role), f in zip(labels, files)
                ),
            )
        )
        self.add_exit_button()


class _DownloadView(StatefulLayoutView):
    """``file_attachment()`` layout: downloadable card with one file."""

    owner_only = True
    exit_policy = "delete"
    timeout = 180.0
    state_scope = None

    def __init__(self, *args, file, **kwargs):
        super().__init__(*args, **kwargs)
        # ``file_attachment()`` renders the file as an inline downloadable
        # card. MediaInput accepts the ``discord.File`` directly -- ``.uri``
        # emits ``attachment://report.txt`` to match the upload below.
        self.add_item(
            card(
                "## Download layout",
                TextDisplay(
                    "-# `file_attachment(url: MediaInput)` renders a "
                    "downloadable card. Click to download `report.txt`."
                ),
                divider(),
                file_attachment(file),
            )
        )
        self.add_exit_button()


class _SwapView(StatefulLayoutView):
    """An image swapped in place, its file supplied by ``get_files()``.

    ``on_load()`` fetches the image for the current swap and builds the
    tree around it, and ``get_files()`` returns that file, so the send and
    every edit carry it. Swap advances the count and calls ``reload()``,
    which runs ``on_load()`` again and edits the message with the new file.

    Each fetch takes a new filename (``swap_0.png``, ``swap_1.png``, ...)
    so the ``attachment://`` reference never names an earlier upload.
    """

    owner_only = True
    exit_policy = "delete"
    timeout = 180.0
    state_scope = None

    def __init__(self, *args, urls, **kwargs):
        super().__init__(*args, **kwargs)
        self._urls = list(urls)
        self._swap_count = 0
        self._file = None  # set by on_load()

    async def on_load(self) -> None:
        # Runs at the send and at every reload(). The fetch comes first, so
        # one that fails raises before the tree or the file changes.
        index = self._swap_count % len(self._urls)
        self._file = await fetch_as_file(self._urls[index], f"swap_{self._swap_count}.png")
        self.clear_items()
        self.add_item(
            card(
                "## Swap layout",
                TextDisplay(
                    f"-# Showing image {index + 1}/{len(self._urls)}. "
                    f"Swap count: {self._swap_count}."
                ),
                divider(),
                # A discord.File stands for its own attachment:// reference.
                gallery(self._file),
            )
        )
        # A LayoutView takes no bare buttons at its top level.
        self.add_item(
            ActionRow(
                StatefulButton(
                    label="Swap",
                    style=discord.ButtonStyle.primary,
                    callback=self._on_swap,
                )
            )
        )
        self.add_exit_button()

    def get_files(self):
        # Asked on every send and edit; an edit uploads the file only when
        # it is not the one the message already holds.
        return self._file

    async def _on_swap(self, interaction: discord.Interaction) -> None:
        self._swap_count += 1
        try:
            await self.reload()
        except Exception:
            # The fetch failed, and the message still shows the last image.
            self._swap_count -= 1
            raise


# // ========================================( Cog )======================================== // #


class V2AttachmentsExample(commands.Cog, name="v2_attachments_example"):
    """File-attachment surface showcase.

    Covers gallery, image_section, file_attachment, and the get_files() swap.
    """

    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.hybrid_command(
        name="attach_gallery",
        description="Demo: gallery() with discord.File via MediaInput.",
    )
    async def attach_gallery(self, ctx: Context) -> None:
        # ``display_avatar.with_size(N)`` returns an Asset whose ``.url``
        # carries ``?size=N``. Discord's CDN serves avatars at any power
        # of two from 16 through 4096; 128 keeps gallery/Thumbnail
        # payloads small without visible quality loss at the rendered
        # size. Reuse one aiohttp session across both fetches so the
        # requests share a TCP pool.
        url_a, url_b = _avatar_urls(ctx)
        async with aiohttp.ClientSession() as session:
            avatar_a = await fetch_as_file(url_a, "avatar_a.png", session=session)
            avatar_b = await fetch_as_file(url_b, "avatar_b.png", session=session)
        view = _GalleryView(context=ctx, files=[avatar_a, avatar_b])
        await view.send(files=[avatar_a, avatar_b])

    @commands.hybrid_command(
        name="attach_section",
        description="Demo: image_section() with discord.File.",
    )
    async def attach_section(self, ctx: Context) -> None:
        bot_user = ctx.bot.user
        url_a, url_b = _avatar_urls(ctx)
        async with aiohttp.ClientSession() as session:
            avatar_a = await fetch_as_file(url_a, "avatar_a.png", session=session)
            avatar_b = await fetch_as_file(url_b, "avatar_b.png", session=session)
        labels = _section_labels(ctx.author.display_name, bot_user.name if bot_user else "Bot")
        view = _SectionView(context=ctx, files=[avatar_a, avatar_b], labels=labels)
        await view.send(files=[avatar_a, avatar_b])

    @commands.hybrid_command(
        name="attach_download",
        description="Demo: file_attachment() with an in-memory text report.",
    )
    async def attach_download(self, ctx: Context) -> None:
        report = _bot_report_file()
        view = _DownloadView(context=ctx, file=report)
        # Singular ``file=`` kwarg -- the single-file shape mirrors
        # discord.py's ``Messageable.send(file=)`` signature.
        await view.send(file=report)

    @commands.hybrid_command(
        name="attach_swap",
        description="Demo: an image swapped through get_files() and reload().",
    )
    async def attach_swap(self, ctx: Context) -> None:
        # No files= here: the view's on_load() fetches the first image and
        # get_files() hands it to the send. Each fetch is a single request,
        # so fetch_as_file opens and closes its own session.
        view = _SwapView(context=ctx, urls=_avatar_urls(ctx))
        await view.send()


async def setup(bot) -> None:
    await bot.add_cog(V2AttachmentsExample(bot=bot))
