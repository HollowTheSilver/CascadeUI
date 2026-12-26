# // ========================================( Modules )======================================== // #


import asyncio
import io
import logging
import time
from collections import OrderedDict
from collections.abc import Mapping
from contextvars import ContextVar
from typing import ClassVar, Dict, List, Optional, Tuple, Union

import discord
from discord.ui import Container, Item, Section, TextDisplay

from ...components.patterns.v2 import (
    _card_from,
    _media_ref_url,
    _resolve_media_ref,
    card,
    divider,
    gallery,
    gap,
    image_section,
)
from ...components.types import (
    MAX_MEDIA_DESCRIPTION_CHARACTERS,
    MAX_MESSAGE_COMPONENTS,
    MediaInput,
)
from ...utils.coercion import _id_of
from ...utils.deprecation import refuse_removed
from ...utils.guards import (
    _ATTACHMENT_SCHEME,
    _UNSET,
    _any_of,
    _as_frame_items,
    _is_blank,
    coerce_colour,
)
from ...utils.hooks import _read_signature, await_maybe, is_async_callable
from ...utils.identity import _WeakIdentityMap
from ...utils.responses import DISCORD_CALL_ERRORS
from ...utils.tasks import _destroyed, _reset_var
from .._common import _no_room_item
from .._tree import _copy_of, _file_bytes, _upload_name
from ..base import RenderOutcome, _library_load, _StatefulMixin
from ..persistent import _PersistentMixin
from .paginated import PaginatedLayoutView, _BasePaginatedMixin

logger = logging.getLogger(__name__)

# ``(view, ranked slice, page size)`` while a rebuild builds the page on
# screen from entries it just read: its own task reads them through this,
# while a page a turn builds meanwhile reads those the current pages hold.
_REBUILDING: ContextVar = ContextVar("cascadeui_board_rebuilding", default=None)

# What ``get_entries()`` resolves to. Public so a subclass can annotate its own
# override, and the same annotation whether that override is sync or async: an
# async function's return annotation names the value it resolves to.
EntryList = List[Tuple[int, dict]]


def _normalize_entries(entries, owner: str, source: str, *, shown: Optional[int] = None):
    """Resolve leaderboard entries to the ``(user_id, stats)`` pairs the board reads.

    Every consumer unpacks two items and then reads the second as a mapping,
    so a wrong shape surfaces deep inside a hashing helper or a page builder
    as an attribute error naming ``items`` or an unpack error naming an int.
    Neither says what the board wanted.

    A mapping of id to stats and a one-shot iterable are the same data in a
    different container, so both are converted, and an id given as an object
    with an integer ``.id`` (a ``Member``) is read as that id, which the
    mention, the avatar lookup, and a saved row all need. Anything else raises
    here, where the parameter and the source are still known.

    Args:
        entries: The caller's value.
        owner: Class name for the message.
        source: Where the value came from, so the message points at the
            constructor kwarg or the overridden hook rather than at neither.
        shown: How many entries the board shows, for a read of ``get_entries()``:
            only those are checked and returned, since nothing past them is
            drawn. ``None`` checks them all, for entries the view keeps.
    """
    if entries is None:
        raise TypeError(
            f"{owner}: {source} returned None. Return a sequence of "
            f"(user_id, stats_dict) pairs, or an empty list for no entries."
        )
    if hasattr(entries, "items"):
        entries = list(entries.items())
    elif not hasattr(entries, "__len__") or not hasattr(entries, "__getitem__"):
        try:
            entries = list(entries)
        except TypeError:
            raise TypeError(
                f"{owner}: {source} must be a sequence of (user_id, stats_dict) "
                f"pairs, got {type(entries).__name__}"
            ) from None
    if shown is not None:
        entries = entries[:shown]
    for index, entry in enumerate(entries):
        # A mapping answers len() and then indexes by key, so entry[1] would
        # raise KeyError from inside this check instead of naming the shape.
        # Strings and sets fail the same reads for their own reasons.
        if (
            isinstance(entry, (str, bytes))
            or hasattr(entry, "items")
            or not hasattr(entry, "__len__")
            or not hasattr(entry, "__getitem__")
        ):
            raise TypeError(
                f"{owner}: {source}[{index}] must be a (user_id, stats_dict) pair, "
                f"got {type(entry).__name__}: {entry!r}"
            )
        if len(entry) != 2:
            raise ValueError(
                f"{owner}: {source}[{index}] must have exactly two items "
                f"(user_id, stats_dict), got {len(entry)}: {entry!r}"
            )
        if not hasattr(entry[1], "items"):
            raise TypeError(
                f"{owner}: {source}[{index}] stats must be a mapping, got "
                f"{type(entry[1]).__name__}: {entry[1]!r}\n"
                f"  Fix: pair each id with a dict, e.g. (user_id, {{'score': 50}})."
            )
    ids = [_id_of(entry[0]) for entry in entries]
    if any(user_id is not entry[0] for user_id, entry in zip(ids, entries)):
        entries = [
            entry if user_id is entry[0] else (user_id, entry[1])
            for user_id, entry in zip(ids, entries)
        ]
    return entries


def _coerce_banner(value, owner: str):
    """Coerce a ``banner`` value to the media reference ``gallery`` accepts.

    ``None`` passes through, since a banner is optional where a builder's
    media argument is required. An empty or whitespace-only reference
    normalizes to ``None`` for the same reason, rather than raising the
    builders' required-media error: a blank banner means no banner, and
    the masthead skips an absent one. Everything else resolves through
    the same coercion the V2 media builders use, so an Asset, a File, and
    a URL string mean here exactly what they mean there.
    """
    if value is None:
        return None
    resolved = _resolve_media_ref(value, owner=owner, param="banner=")
    url = _media_ref_url(resolved)
    if url is not None and not url.strip():
        return None
    return resolved


def _banner_value(value, owner: str):
    """The value a board keeps for ``banner=``: the resolved reference, or its own file.

    A :class:`discord.File` is copied rather than kept, so a caller who also
    passes it to ``send(files=)``, which can close it once sent, leaves the
    board a file it can still upload: after a ``pop()`` and on every send.
    """
    resolved = _coerce_banner(value, owner)
    if isinstance(value, discord.File) and resolved is not None:
        return _copy_of(value, _file_bytes(value))
    return resolved


def _takes_keyword(cls, name: str) -> bool:
    """Whether constructing *cls* accepts the keyword *name* (or any keyword).

    An unreadable signature counts as accepting, as the library's other
    signature checks treat one.
    """
    try:
        parameters = _read_signature(cls).parameters.values()
    except (TypeError, ValueError):
        return True
    return any(
        p.kind is p.VAR_KEYWORD or (p.name == name and p.kind is not p.POSITIONAL_ONLY)
        for p in parameters
    )


def _uploads_on(components):
    """Yield every uploaded media item in a fetched message's ``components``, depth first."""
    stack = list(reversed(components or ()))
    while stack:
        node = stack.pop()
        media = getattr(node, "media", None)
        if _upload_name(media) is not None:
            yield media
        inner = [*(getattr(node, "children", None) or ()), *(getattr(node, "items", None) or ())]
        if getattr(node, "accessory", None) is not None:
            inner.append(node.accessory)
        stack.extend(reversed(inner))


# A Section row costs four components (the Section, two text nodes, and
# the thumbnail accessory).
_SECTIONS_ROW_COMPONENTS = 4

_DEFAULT_AVATAR_CDN = "https://cdn.discordapp.com/embed/avatars/{index}.png"

# Avatars a backfill resolved for users outside the bot's user cache, kept per
# client (by identity: a client class may define __eq__) so the next board
# opened paints them at once. Keyed by (source, user id), where the source is
# None for the library's resolver (global avatars) and (override, guild id) for
# a board's own resolve_avatar_urls(), which may pick a server's profile
# picture. Each entry is (url, expiry on the monotonic clock); the oldest
# leaves first past the cap, about 1.4 MiB at 5,000.
_SHARED_AVATARS = _WeakIdentityMap()
_SHARED_AVATARS_MAX = 5000


def _shared_avatar(client, source, snowflake: int) -> Optional[str]:
    """The avatar a backfill kept for ``snowflake`` from ``source``, while it has not expired."""
    cache = _SHARED_AVATARS.get(client)
    key = (source, snowflake)
    entry = None if cache is None else cache.get(key)
    if entry is None:
        return None
    url, expires = entry
    if time.monotonic() >= expires:
        del cache[key]
        return None
    return url


def _keep_shared_avatars(client, source, urls: Dict[int, str], seconds: float) -> None:
    """Keep ``urls`` from ``source`` under ``client`` for ``seconds``, the oldest leaving first."""
    cache = _SHARED_AVATARS.setdefault(client, OrderedDict())
    expires = time.monotonic() + seconds
    for snowflake, url in urls.items():
        key = (source, snowflake)
        cache.pop(key, None)
        cache[key] = (url, expires)
    while len(cache) > _SHARED_AVATARS_MAX:
        cache.popitem(last=False)


def _default_avatar_url(user_id: int) -> str:
    """Discord's default-avatar CDN URL for an unresolved user id.

    Discord assigns one of six default avatars by ``(id >> 22) % 6`` under
    the post-migration username system. The default ``get_avatar_url`` uses
    this when a bot is available but the user is not in cache, so every
    section-mode entry renders a thumbnail rather than the uneven
    TextDisplay fallback.
    """
    return _DEFAULT_AVATAR_CDN.format(index=(user_id >> 22) % 6)


def _snowflake_of(user_id) -> Optional[int]:
    """The Discord id an entry's id names, or ``None`` when it names none.

    A digit string is the same id after a JSON round trip, the shape scoped
    data and saved rows come back in. Any other id (a team key shown through
    ``display_name``) names no Discord user and has no avatar to look up.
    """
    if isinstance(user_id, int) and not isinstance(user_id, bool):
        return user_id
    if (
        isinstance(user_id, str)
        and user_id.isascii()
        and user_id.isdigit()
        and str(int(user_id)) == user_id
    ):
        return int(user_id)
    return None


def _per_page_advice(per_page: Optional[int]) -> str:
    """Phrase the per-page fix for whichever value the board is carrying.

    A None per_page collapses every entry onto one page, which is the
    configuration most likely to overflow -- and the one where "lower
    leaderboard_per_page" is not an instruction anyone can follow.
    """
    if per_page is None:
        return "set leaderboard_per_page to split the board across pages"
    return f"lower leaderboard_per_page (currently {per_page!r})"


# // ========================================( Shared Mixin )======================================== // #


class _BaseLeaderboardMixin:
    """Shared leaderboard rendering logic for V2 variants.

    Holds the data access pattern, entry formatting, page-frame hooks,
    and empty-state handling. Concrete subclasses supply the component
    tree assembly.

    Internal. Not exported. The public hierarchy
    (``LeaderboardLayoutView`` / ``PersistentLeaderboardLayoutView``)
    is unchanged.
    """

    # Rows without a display_name render as <@id>, so a stock board would
    # ping every ranked player when sent; the rows still render as mention
    # links. Applied to every render. Override to let one notify.
    allowed_mentions = discord.AllowedMentions.none()

    # Total entries to rank from the data source; ``None`` ranks every entry
    leaderboard_top_n: Optional[int] = 10

    # Entries per page; ``None`` puts every ranked entry on one page
    leaderboard_per_page: Optional[int] = 5

    # Rankings card H2 heading; the title= kwarg overrides it. Falsy renders
    # no heading, so a banner-only masthead needs no override.
    title: Optional[str] = "Leaderboard"

    # Full-width image atop the rankings card: a URL, a discord.File, or
    # anything with a string .url (guild.icon works). build_title overrides it.
    banner: Optional[MediaInput] = None

    # Alt text on the banner; None uses a discord.File banner's own description.
    banner_description: Optional[str] = None

    # H3 above the ranked rows; falsy leaves a gap there. Per board, pass subtitle=.
    subtitle: Optional[str] = "Rankings"

    # Static message when no entries exist
    leaderboard_empty_message: str = "No entries recorded yet."

    # "lines" packs a page into one TextDisplay; "sections" renders a Section
    # per entry with its avatar (stacked text when none resolves).
    entry_layout: str = "lines"

    # The rank 1-3 glyphs format_rank reads; later ranks render "**{rank}.**".
    podium_emojis: ClassVar[Dict[int, str]] = {
        1: "\U0001f947",  # gold medal
        2: "\U0001f948",  # silver medal
        3: "\U0001f949",  # bronze medal
    }

    # Between the name and stat columns in format_entry ("lines" mode).
    entry_separator: str = " \N{BULLET} "

    # The rankings card's accent; None falls through to the theme.
    card_color: Optional[discord.Color] = None

    # Whether to render a horizontal divider below the title and above
    # the rest of the card content. Disable for a more compact card.
    show_title_divider: bool = True

    _POSITIVE_INT_ATTRS: ClassVar[tuple] = (
        *_BasePaginatedMixin._POSITIVE_INT_ATTRS,
        "leaderboard_top_n",
        "leaderboard_per_page",
    )
    _ENUM_ATTRS: ClassVar[dict] = {
        **_StatefulMixin._ENUM_ATTRS,
        "entry_layout": {"lines", "sections"},
    }
    # Opt-in: render Discord default avatars immediately, then resolve the real
    # ones off the render path and reload(force=True) when ready. Avoids
    # choosing between cached defaults and a per-row fetch before the first render.
    avatar_backfill: ClassVar[bool] = False
    # How long an avatar a backfill resolved serves the other boards on the same
    # bot (with an overridden resolve_avatar_urls(), only boards using it in the
    # same server), so the next one opened shows it at once. None, the default,
    # keeps it to this board.
    avatar_cache_seconds: ClassVar[Optional[float]] = None
    _OPTIONAL_POSITIVE_NUMBER_ATTRS: ClassVar[tuple] = ("avatar_cache_seconds",)
    _BOOL_ATTRS: ClassVar[tuple] = (
        *_BasePaginatedMixin._BOOL_ATTRS,
        "show_title_divider",
        "avatar_backfill",
    )
    _STR_OR_NONE_ATTRS: ClassVar[tuple] = ("title", "subtitle", "banner_description")

    @classmethod
    def _validate_str_or_none(cls, name: str, value) -> None:
        super()._validate_str_or_none(name, value)
        # Past the cap the placement check refuses the send, naming the
        # gallery item rather than this attribute.
        if (
            name == "banner_description"
            and isinstance(value, str)
            and len(value) > MAX_MEDIA_DESCRIPTION_CHARACTERS
        ):
            raise ValueError(
                f"{cls.__name__}.banner_description is {len(value)} characters, over Discord's "
                f"{MAX_MEDIA_DESCRIPTION_CHARACTERS}-character cap.\n"
                f"  Fix: shorten it to {MAX_MEDIA_DESCRIPTION_CHARACTERS} characters or fewer "
                f"(MAX_MEDIA_DESCRIPTION_CHARACTERS)."
            )

    @classmethod
    def _validate_attribute_value(cls, name: str, value) -> None:
        """Extend the base dispatch with the ``banner`` media check.

        Routing through this seam keeps definition-time validation and
        ``set_class_attribute`` in agreement: both reject an
        unrecognizable ``banner`` with the coercion helper's directed
        ``TypeError`` at the point of the mistake.
        """
        if name == "banner":
            if value is not None:
                _coerce_banner(value, cls.__name__)
            return
        if name == "podium_emojis":
            # Read with .get() for every row, so a wrong shape would fail
            # inside the render, naming neither the attribute nor the fix.
            if not isinstance(value, Mapping) or not all(
                isinstance(rank, int) and not isinstance(rank, bool) and isinstance(text, str)
                for rank, text in value.items()
            ):
                raise TypeError(
                    f"{cls.__name__}.podium_emojis must map ranks (int) to the text shown "
                    f"for them, like {{1: '1st'}}; got {value!r}"
                )
            return
        if name in ("entry_separator", "leaderboard_empty_message"):
            # The empty-board message becomes a text display's content, which
            # Discord refuses as anything but a string, naming nothing.
            if not isinstance(value, str):
                raise TypeError(f"{cls.__name__}.{name} must be a str, got {type(value).__name__}")
            return
        if name == "card_color":
            # card() refuses it otherwise, at the first send, naming card.
            coerce_colour(value, owner=cls.__name__, param="card_color")
            return
        super()._validate_attribute_value(name, value)

    @classmethod
    def _validate_class_attributes(cls) -> None:
        """Extend base validation with the leaderboard's own attributes and hooks.

        How many section rows fit a page depends on whether a client is bound,
        which only the render knows, so a page over Discord's 40-component
        budget is refused when it builds (see ``_over_budget_message``).
        """
        super()._validate_class_attributes()
        # The board builds one page at a time, so an override of the
        # all-pages builder would never run.
        for old in ("_build_leaderboard_pages", "_build_leaderboard_pages_inner"):
            refuse_removed(
                cls,
                old,
                "4.3.0",
                instead="the board builds each page the first time it is shown",
                fix="draw a page's parts through build_title(), build_subtitle(), "
                "build_header(), build_footer(), and format_entry() (or format_primary() and "
                "format_secondary()), which run for each page as it is built.",
            )
        own = cls._declarations()
        for name in (
            "banner",
            "podium_emojis",
            "entry_separator",
            "leaderboard_empty_message",
            "card_color",
        ):
            if name in own:
                cls._validate_attribute_value(name, own[name])

        # format_entry is synchronous, so an async column hook would render
        # "<coroutine object ...>" in the row with nothing raised.
        for name in ("format_rank", "format_name", "format_stats", "format_accessory"):
            hook = own.get(name)
            if hook is not None and is_async_callable(hook):
                raise TypeError(
                    f"{cls.__name__}.{name} must be synchronous; it composes the "
                    f"rank row inside format_entry, which cannot await it, so an "
                    f"async one renders as a coroutine repr in the board."
                    f"\n  Fix: keep it a plain def. Resolve anything that needs "
                    f"awaiting in get_entries or on_load, and read the result here."
                )

    def get_entries(self) -> EntryList:
        """Return the sorted leaderboard entries as ``(user_id, stats)`` pairs.

        Override for live data sources. A synchronous override reads
        something already in memory (``store.computed``,
        ``StateStore.iter_scoped``, a cache the view owns); ``async def``
        is accepted for a source that must be awaited, such as a database.

        An async override is read on every rebuild, and a rebuild runs on
        every store dispatch the view is notified for. Where that is too
        much traffic for the source, fetch in :meth:`on_load` instead,
        cache on an attribute of your own, and return the cache from a
        synchronous override here: :meth:`reload` is then the explicit
        re-fetch, and it serializes and coalesces those fetches.

        Default returns the ``entries=`` kwarg passed at construction.
        """
        return self._entries

    def get_files(self) -> Optional[List[discord.File]]:
        """Return the banner's file when ``banner`` is a :class:`discord.File`.

        The board then uploads its banner wherever it goes out: every send
        and a ``pop()`` back to the board, with no
        ``send(files=...)`` of the caller's. An override that supplies files of
        its own adds them to ``super().get_files()``, which returns a list or
        ``None``.
        """
        banner = self.banner
        return [banner] if isinstance(banner, discord.File) else None

    @classmethod
    def _registry_kwargs(cls, kwargs: dict) -> dict:
        # A row holds JSON. The message keeps the upload, so the reference a
        # restored board renders still resolves, and a send to a new message
        # reads the upload back (_preload_send_content).
        banner = kwargs.get("banner")
        if isinstance(banner, discord.File):
            kwargs = {**kwargs, "banner": banner.uri}
            # The reference keeps a spoiler file's SPOILER_ name, not its
            # description, so the description travels as the keyword the
            # board would draw it from, where the constructor takes one.
            if (
                banner.description is not None
                and "banner_description" not in kwargs
                and cls.banner_description is None
                and _takes_keyword(cls, "banner_description")
            ):
                kwargs["banner_description"] = banner.description
        return super()._registry_kwargs(kwargs)

    async def _preload_send_content(self, send_kwargs: dict) -> None:
        """Carry the banner's upload over when the board goes out to a new message.

        A board restored after a restart holds a :class:`discord.File` banner
        as the ``attachment://`` reference its registry row saved, which its
        own message resolves. A send to a new message needs the file itself,
        so a banner reference nothing else supplies is read back from the
        message the board is on and carried by this send alone. The board
        keeps its reference, so a send that fails leaves it as it was.
        """
        await super()._preload_send_content(send_kwargs)
        banner = self.banner
        message = self._message
        if (
            message is None
            or not isinstance(banner, str)
            or not banner.startswith(_ATTACHMENT_SCHEME)
        ):
            return
        supplied = [send_kwargs.get("file"), *(send_kwargs.get("files") or ())]
        if any(isinstance(f, discord.File) and f.uri == banner for f in supplied):
            return
        if banner in self._files_from_hook():
            return
        name = banner[len("attachment://") :]
        try:
            # Fetched again: the CDN links a message carries are signed and expire.
            fetched = await self._bounded(message.fetch())
            media = next(
                (m for m in _uploads_on(fetched.components) if _upload_name(m) == name), None
            )
            if media is None:
                logger.warning(
                    f"{type(self).__name__} could not read its banner back from message "
                    f"{message.id}, which has no upload named {name!r}, so the send carries "
                    f"no file for {banner}. Fix: pass the banner's file to send(files=[...])."
                )
                return
            # Through the fetched message's connection: discord.py builds a
            # message's components without one, so media.read() always raises.
            data = await self._bounded(fetched._state.http.get_from_cdn(media.url))
        except DISCORD_CALL_ERRORS as e:
            logger.warning(
                f"{type(self).__name__} could not read its banner back from message "
                f"{message.id} ({type(e).__name__}: {e}), so the send carries no file "
                f"for {banner}. Fix: pass the banner's file to send(files=[...])."
            )
            return
        file = discord.File(io.BytesIO(data), filename=name)
        single = send_kwargs.get("file")
        if single is not None and "files" not in send_kwargs:
            del send_kwargs["file"]
            send_kwargs["files"] = [single, file]
        else:
            # Both keywords at once is the caller's mistake, which discord.py names.
            send_kwargs["files"] = [*(send_kwargs.get("files") or ()), file]

    def format_rank(self, rank: int) -> str:
        """Render the rank column for one entry.

        Default reads ``self.podium_emojis`` for ranks 1-3 and renders
        ``f"**{rank}.**"`` for every lower rank. Subclasses change the
        podium treatment by overriding the ``podium_emojis`` class
        attribute; override this method only when the rank-glyph
        choice depends on entry data beyond the rank number.
        """
        return self.podium_emojis.get(rank, f"**{rank}.**")

    def format_name(self, user_id: int, stats: dict) -> str:
        """Render the name column for one entry.

        Routes to the right Discord syntax based on what the entry
        carries: entries with a ``display_name`` render the label
        verbatim; entries without one render as a mention
        (``<@user_id>``). The default imposes no formatting opinion --
        callers control styling by embedding markdown directly in
        ``display_name`` (``**Bold**``, ``*italic*``, ``[link](url)``,
        plain text, etc.). Override this method only when routing logic
        needs to depend on stat fields beyond ``display_name``.
        """
        display = stats.get("display_name")
        return display if display else f"<@{user_id}>"

    def format_stats(self, user_id: int, stats: dict) -> str:
        """Render the inline stat column for one entry.

        Default returns ``{wins}W / {games}G``. Override to surface
        game-specific stats: win rate, MMR, forfeits, streak, etc.
        """
        return f"{stats.get('wins', 0)}W / {stats.get('games', 0)}G"

    def format_accessory(self, user_id: int, stats: dict) -> Optional[str]:
        """Render an optional right-side accessory for one entry.

        Default returns ``None`` (no accessory). Override to add a
        trailing tag: streak emoji, "new" badge, country flag,
        etc. The return value is appended to the composed entry
        line with a leading space.
        """
        return None

    def format_entry(self, rank: int, user_id: int, stats: dict) -> str:
        """Compose one ranked line from the four format hooks.

        The default implementation is intentionally a thin composition
        of ``format_rank``, ``format_name``, ``format_stats``, and
        ``format_accessory`` so subclasses can override the smallest
        piece they need. Override this method directly when the layout
        itself needs to change (multi-line, different separator, etc.).

        Used by ``entry_layout = "lines"``. Section mode renders through
        ``format_primary`` + ``format_secondary`` instead.
        """
        rank_str = self.format_rank(rank)
        name_str = self.format_name(user_id, stats)
        stats_str = self.format_stats(user_id, stats)
        accessory = self.format_accessory(user_id, stats)
        base = f"{rank_str} {name_str}{self.entry_separator}{stats_str}"
        return f"{base} {accessory}" if accessory else base

    def format_primary(self, rank: int, user_id: int, stats: dict) -> str:
        """Top line of a section-rendered entry.

        Used only when ``entry_layout = "sections"``. Default composes
        ``format_rank`` and ``format_name``; override to change the
        section's primary label.
        """
        return f"{self.format_rank(rank)} {self.format_name(user_id, stats)}"

    def format_secondary(self, rank: int, user_id: int, stats: dict) -> str:
        """Bottom line of a section-rendered entry.

        Used only when ``entry_layout = "sections"``. Default returns
        ``format_stats(...)`` so the section body shows the same stat
        string the lines mode would. Override to show a different
        subtitle (e.g. a progress bar, streak emoji, join date).
        """
        return self.format_stats(user_id, stats)

    def _avatar_client(self) -> Optional[discord.Client]:
        """The client the board resolves avatars through: the one it was given."""
        return self.bot

    async def get_avatar_url(self, user_id: int, stats: dict) -> Optional[str]:
        """Return a URL for the per-entry thumbnail in section mode.

        Only called when ``entry_layout = "sections"``. The default resolves
        avatars when a ``bot`` is available -- passed via the ``bot=``
        constructor kwarg, or injected through ``on_bind`` on the persistent
        variant:

        - a cache hit (``bot.get_user``) returns the member's 128px avatar,
          a synchronous lookup that keeps the resolve off the render path;
        - a cache miss returns the avatar an ``avatar_backfill`` resolved for
          the same bot within ``avatar_cache_seconds``, on any board using the
          same ``resolve_avatar_urls()`` (an override: in the same server);
        - otherwise a Discord default-avatar URL, so every entry still renders
          a Section thumbnail instead of an uneven mix;
        - with no bot, returns ``None`` and the entry falls back to a stacked
          two-line ``TextDisplay`` (Discord's ``Section`` requires a non-None
          accessory).

        An id given as a digit string, as JSON hands ids back, is looked up as
        the id it names; an id that names no Discord user returns ``None``.

        Async so an override that genuinely must await a non-cache source
        still can, but prefer the cache: a per-entry ``fetch_user`` issues
        one HTTP request per ranked row before the first render, and every
        one of them shares a single rate-limit bucket, so the wait grows with
        entry count. Override to resolve from a
        different source, or to force the TextDisplay fallback (return
        ``None``) even when a bot is set.
        """
        cached = getattr(self, "_avatar_cache", {}).get(user_id)
        if cached:
            return cached
        bot = self._avatar_client()
        snowflake = _snowflake_of(user_id)
        if bot is None or snowflake is None:
            return None
        user = bot.get_user(snowflake)
        if user is not None:
            return user.display_avatar.with_size(128).url
        if self.avatar_cache_seconds is not None:
            kept = _shared_avatar(bot, self._avatar_source(), snowflake)
            if kept:
                return kept
        return _default_avatar_url(snowflake)

    def _avatar_source(self):
        """What the shared avatar cache files this board's backfill under.

        ``None`` for the library's ``resolve_avatar_urls()``, whose global
        avatars suit every board on the bot. An override may resolve by server
        (a member's server profile picture) or from art of its own, so its
        results are shared only with boards using the same override in the
        same server, and every other board still runs its own resolver. The
        override is named by module and qualified name rather than held, so a
        reloaded cog's old module is not kept alive by the cache.
        """
        from ...state.computed import _where

        resolver = type(self).resolve_avatar_urls
        if resolver is _BaseLeaderboardMixin.resolve_avatar_urls:
            return None
        return (_where(resolver), self.guild_id)

    def _maybe_schedule_avatar_backfill(self, page_idx, page_entries, avatar_urls) -> None:
        """Schedule an off-path avatar resolve when a page's section rows
        missed the cache and rendered defaults.

        Runs at most once per page for the entries it shows: the guard stops
        the resolve -> reload(force=True) cycle from looping when some ids
        stay unresolvable. No-op unless ``avatar_backfill`` is set and a bot
        is available. The miss signal is the default-avatar URL the default
        ``get_avatar_url`` returns on a cache miss, so this pairs with the
        default resolver, not a custom ``get_avatar_url`` override.
        """
        if not self.avatar_backfill or self._avatar_client() is None:
            return
        signature = self._entries_signature_for(page_entries)
        asked = self.__dict__.setdefault("_avatar_backfilled", {})
        if asked.get(page_idx) == signature:
            return
        unresolved = [
            uid
            for idx, (uid, _stats) in enumerate(page_entries)
            if (snowflake := _snowflake_of(uid)) is not None
            and avatar_urls[idx] == _default_avatar_url(snowflake)
        ]
        if not unresolved:
            return
        asked[page_idx] = signature
        self.task_manager.create_task(self.id, self._backfill_avatars(unresolved))

    async def _backfill_avatars(self, user_ids: list) -> None:
        """Resolve missed avatars off-path, then reload to render them."""
        resolved = await await_maybe(self.resolve_avatar_urls(user_ids))
        if not resolved:
            return
        cache = self.__dict__.setdefault("_avatar_cache", {})
        cache.update(resolved)
        client = self._avatar_client()
        if self.avatar_cache_seconds is not None and client is not None:
            kept = {_snowflake_of(uid): url for uid, url in resolved.items() if url}
            kept.pop(None, None)
            _keep_shared_avatars(client, self._avatar_source(), kept, self.avatar_cache_seconds)
        await self.reload(force=True)

    async def resolve_avatar_urls(self, user_ids: list) -> dict:
        """Resolve avatar URLs for cache-missed entries, off the render path.

        Called by the ``avatar_backfill`` pass in a background task after the
        first render painted defaults. The default fetches each id via the bot
        (one HTTP round-trip per id, acceptable off-path). Override to batch via
        ``guild.query_members(user_ids=...)`` for a large top-N, or to resolve
        from another source. Return a ``{user_id: url}`` mapping; omit ids that
        cannot be resolved.
        """
        bot = self._avatar_client()
        if bot is None:
            return {}
        resolved: dict = {}
        for uid in user_ids:
            snowflake = _snowflake_of(uid)
            if snowflake is None:
                continue
            try:
                user = await bot.fetch_user(snowflake)
            except Exception:
                continue
            resolved[uid] = user.display_avatar.with_size(128).url
        return resolved

    @property
    def ranked_entries(self) -> List[Tuple[int, dict]]:
        """The loaded top-N ``(user_id, stats)`` slice the pages are built from.

        Set when the entries are read, before the page on screen is built,
        and read by every page built after it until the entries change, so
        ``build_header`` / ``build_footer`` / ``build_title`` overrides can
        compute stats over the ranked rows without re-fetching. It holds only
        the top ``leaderboard_top_n``; totals across every entry come from
        :meth:`get_entries`. Empty until the first build.
        """
        return self._built_from()[0]

    def build_title(self, page: int) -> Union[Item, List[Item], None]:
        """Render optional components replacing the card's masthead.

        The masthead is the rankings card's identity strip: the
        ``banner`` image and the ``## title`` heading. Called when its page
        is built (see :meth:`build_header`), with the zero-based page
        index. Return a single V2
        component or a list to render as the masthead for that page;
        return an empty list to render no masthead on that page; return
        ``None`` (default) to compose the masthead from the declarative
        pair instead -- the ``banner`` image when set, then the
        ``title`` heading when truthy. ``show_title_divider`` draws
        below whichever masthead renders and is skipped when the
        masthead is empty.

        The returned components render inside the rankings card, so
        they must be Container-legal children (``gallery(...)``,
        ``TextDisplay``, ``Section``); a ``card(...)`` raises
        ``ValueError`` naming this hook. On the empty-state
        page the masthead renders inside the empty-state card instead
        (see :meth:`on_leaderboard_empty`). Pages rebuild
        only when the entry signature changes, so a masthead that depends
        on data outside the entries needs ``reload(force=True)``, the same
        contract as the other frame hooks.
        """
        return None

    async def _build_masthead(self, page: int) -> list:
        """Compose the rankings card's masthead components for one page.

        The ``build_title`` hook wins whenever it returns non-``None``:
        component(s) render as the masthead, and an explicit empty list
        renders no masthead for that page. Only ``None`` falls through
        to the declarative pair, in order: the ``banner`` image, then
        the ``## title`` heading. Both unset composes an empty masthead.
        """
        hook_value = await await_maybe(self.build_title(page))
        if hook_value is not None:
            owner = type(self).__name__
            items = _as_frame_items(hook_value, owner, "build_title")
            if any(isinstance(item, Container) for item in items):
                raise ValueError(
                    f"{owner}.build_title() returned a Container, and the masthead renders "
                    f"inside the rankings card, where Discord does not take a card.\n"
                    f"  Fix: return the card's contents (gallery(...), TextDisplay(...)), "
                    f"or return the card from build_header() to show it above the rankings."
                )
            return items
        items: list = []
        media = _coerce_banner(self.banner, type(self).__name__)
        if media:
            items.append(self._banner_gallery(media))
        if self.title:
            items.append(TextDisplay(f"## {self.title}"))
        return items

    def _banner_gallery(self, media) -> discord.ui.MediaGallery:
        """The banner as a one-item gallery, carrying its description and spoiler.

        The description is ``banner_description``, else a ``discord.File``
        banner's own. discord.py names a spoiler upload ``SPOILER_<name>``, so
        the reference alone says whether to blur, on a restored board too.
        """
        description = self.banner_description
        if description is None and isinstance(self.banner, discord.File):
            description = self.banner.description
        spoiler = (_media_ref_url(media) or "").startswith(f"{_ATTACHMENT_SCHEME}SPOILER_")
        return gallery(media, descriptions=[description], spoilers=[spoiler])

    def build_subtitle(self, page: int) -> Optional[str]:
        """Render the line above the ranked rows, as markdown.

        Called when its page is built (see :meth:`build_header`), with the
        zero-based page index. Return a string to render it above the rows (``"## Season 3"``,
        ``"-# Updated hourly"``); return an empty string to render no
        line and leave no gap, so the rows sit directly under the
        masthead; return ``None`` (default) to compose it from
        ``subtitle``: an H3 when set, otherwise a gap where it would sit.
        In ``"lines"`` layout the line shares the rows' ``TextDisplay``,
        so it costs no component. The empty-state page has no rows, so it
        renders no line. Pages rebuild only when the entry
        signature changes, so a line that depends on data outside the
        entries needs ``reload(force=True)``, the same contract as the
        other frame hooks.
        """
        return None

    async def _subtitle_line(self, page: int) -> Optional[str]:
        """The line above one page's rows: text, ``""`` for none, or ``None`` for a gap."""
        line = await await_maybe(self.build_subtitle(page))
        if line is None:
            return f"### {self.subtitle}" if self.subtitle else None
        if not isinstance(line, str):
            raise TypeError(
                f"{type(self).__name__}.build_subtitle() must return a str or None, "
                f"got {type(line).__name__}\n"
                f"  Fix: return markdown such as '### Rankings', or '' for no line."
            )
        return line

    def build_header(self, page: int) -> Union[Item, List[Item], None]:
        """Render optional content above the rankings card.

        Called when its page is built, with the zero-based ``page`` index
        (gate on it to frame only some pages, e.g. ``if page != 0: return
        None``). The page on screen is built when the entries are read, and
        any other page the first time it is shown, so a page nobody opens
        calls no hook, and a hook that raises for a later page raises at the
        turn to that page, which leaves the page before it on screen. The
        title, subtitle, row, and footer hooks run at the same times. A click on a ``Collapsible`` or
        ``PaginatedRegion`` drawn here rebuilds the pages, fetching the
        entries again as ``reload(force=True)`` does. The returned component(s) are
        prepended to the page's top-level components as-is: a ``Container``
        renders as its own card, anything else floats as a bare top-level
        item. Unlike ``build_footer``, there is no return-type branching
        here: the value is placed as given. Read ``self.ranked_entries``
        for stats over the ranked rows, and the full list
        :meth:`get_entries` returns for totals across every entry; an
        Overview ``stats_card(...)`` is the typical use. Return a single V2
        component, a list of components, or ``None`` (default) for no
        header; any other value raises ``TypeError`` naming the hook, as it
        does from ``build_title`` and ``build_footer``. On the empty-state page the return renders above the
        empty-state card the same way; ``ranked_entries`` is empty there,
        so a hook computing aggregates must tolerate an empty slice.

        Pages rebuild only when the entry signature changes, so a header
        that depends on data outside the entries needs ``reload(force=True)``.
        A header, of any kind, keeps the page out of the
        ``nav_inside_container`` wrap: the page is then a card beside other
        items, so the nav row stays below it as a row of its own.
        """
        return None

    def build_footer(self, page: int) -> Union[Item, List[Item], None]:
        """Render optional footer components, placed by return type.

        Called when its page is built (see :meth:`build_header`), with the
        zero-based page index; a click on a
        ``Collapsible`` or ``PaginatedRegion`` drawn here rebuilds the pages,
        fetching the entries again as ``reload(force=True)`` does. A raw
        component (a caption ``TextDisplay``, a link row, a closing image)
        folds INSIDE the rankings card as a trailing child, so it stays
        attached to the ranking rows rather than floating; a ``Container``
        (a ``card(...)``) renders as its own standalone card below the
        rankings. Return a single component, a list (each item placed by
        its own type), or ``None`` (default) for no footer.

        The rebuild caveat on :meth:`build_header` applies identically. The
        empty-state page places a footer the same way, with the empty-state
        card in place of the rankings card (see :meth:`on_leaderboard_empty`).
        """
        return None

    def _resolve_per_page(self, ranked: int) -> int:
        """Entries per page for a board ranking *ranked* entries."""
        if self.leaderboard_per_page is not None:
            return self.leaderboard_per_page
        if self.leaderboard_top_n is not None:
            return self.leaderboard_top_n
        return max(ranked, 1)

    def on_leaderboard_empty(self) -> Union[Item, List[Item]]:
        """Return the V2 components shown when no entries exist.

        Default wraps ``leaderboard_empty_message`` in a single card
        colored by ``card_color``, as the rankings card is. Override to
        provide a richer empty state: an intro card with a call-to-action,
        a stats legend, or a "play your first game" button. Returns the V2
        component list that should render as the sole page while the
        leaderboard is empty; a single component or a string is accepted,
        same as a page value.

        The page composes the way a page with entries does, so the board
        looks the same either side of its first entry. The masthead
        (``banner`` / ``title``, or whatever ``build_title`` returns) is
        added by the page rather than by this hook, so an override inherits
        it without composing it; ``build_title`` returning ``[]`` renders
        no masthead here, as on any other page. Where it goes depends on
        what this hook returns:

        - One ``Container`` (the default, or an override's ``card(...)``):
          the masthead and any raw ``build_footer`` component render inside
          a copy of it, which keeps its accent and spoiler. The returned
          Container itself is never changed.
        - Raw components or a string: they render in one card colored by
          ``card_color``, with the masthead above them and raw footer
          components below.
        - Anything else (two cards, or a card beside raw components): the
          masthead renders at the page's top level above the return, and
          every footer component below it.

        In the first two cases ``build_header`` renders above the card and a
        ``Container`` footer as its own card below it, as on a page with
        entries. There are no rows here, so ``build_subtitle`` renders no
        line.

        ``ranked_entries`` is empty here, so a hook that reads it for
        aggregate stats sees an empty board rather than the last
        populated build's slice.

        Returns:
            A list of V2 components that become the single empty-state
            page in the paginated view. ``None`` (an override missing its
            ``return``) raises ``TypeError``.
        """
        return [card(TextDisplay(self.leaderboard_empty_message), color=self.card_color)]

    async def redraw(self) -> Optional[RenderOutcome]:
        """Read the entries again and draw the current page, so a recorded score shows.

        Live-data subclasses (typically persistent boards subscribed to
        ``SCOPED_UPDATE`` or a custom action) override ``get_entries()``
        to read the current state. This runs ``rebuild_pages()`` first so
        the page is drawn from the new entry set instead of a stale
        ``self.pages``.

        ``rebuild_pages`` short-circuits when the entry signature has
        not changed, so button-click dispatches that do not mutate
        leaderboard data skip the avatar-resolve fan-out entirely.

        The rebuild takes the view's reload turn, so it runs after a
        reload already fetching rather than beside it: an older fetch
        finishing last would otherwise overwrite the newer one.
        """
        async with self._within_reload_turn("rebuild_pages()", lineage=True):
            # A closed board reads no entries: nothing it reads would be shown.
            declined = self._declined_render()
            if declined is not None:
                return declined
            await self.rebuild_pages()
        owed = await self._hear_owed()
        if await self._hear_clamped_page() or owed:
            self._forget_shown_page()
        return await super().redraw()

    def _forget_shown_page(self) -> None:
        if self.current_page < len(self.pages):
            self.pages[self.current_page] = None

    async def _build_board_page(self, page_idx: int) -> list:
        """Build one page from the entries the pages were last read from.

        :meth:`rebuild_pages` builds the page on screen when it reads the
        entries, and ``_ensure_page_loaded`` builds any other page the first
        time it is shown, so a page nobody opens runs no hook. The build runs
        inside the view's theme context, so the rankings card and every hook
        it calls inherit the view's accent colour, whichever caller asked for
        the page.
        """
        from ...theming.context import theme_context

        top, per_page = self._built_from()
        with theme_context(self.get_theme(), view=self, keeps=True):
            if not top:
                return await self._build_empty_page()
            return await self._build_ranked_page(page_idx, top, per_page)

    def _built_from(self) -> tuple:
        """The ranked slice and page size a page built now reads.

        A rebuild's own task reads the entries it is building from; anyone
        else reads those the current pages were built from.
        """
        building = _REBUILDING.get()
        if building is not None and building is self.__dict__.get("_rebuilding_from"):
            return building[1], building[2]
        return getattr(self, "_ranked_entries", []), getattr(self, "_board_per_page", 1)

    async def _build_empty_page(self) -> list:
        """The one page an empty board shows, framed as a page with entries is."""
        masthead = await self._build_masthead(0)
        if masthead and self.show_title_divider:
            masthead.append(divider())
        owner = type(self).__name__
        header = _as_frame_items(await await_maybe(self.build_header(0)), owner, "build_header")
        footer = _as_frame_items(await await_maybe(self.build_footer(0)), owner, "build_footer")
        # Composed here, not in the default hook (see on_leaderboard_empty).
        empty = await await_maybe(self.on_leaderboard_empty())
        # A callable stands for the page it builds, as a page value does.
        if callable(empty) and not isinstance(empty, Item):
            empty = empty()
        if empty is None:
            # A page of None reads as a page not built yet.
            raise TypeError(
                f"{owner}.on_leaderboard_empty() must return V2 components or a "
                f"string, got None\n"
                f"  Fix: return card(...) or a string, or "
                f"super().on_leaderboard_empty() for the default card."
            )
        if isinstance(empty, str) and _is_blank(empty):
            # The card says why the board is empty; blank text would leave
            # it with nothing in it, which Discord refuses without a title.
            raise ValueError(
                f"{owner}.on_leaderboard_empty() returned blank text, which shows nothing\n"
                f"  Fix: return the text the empty board shows, or "
                f"super().on_leaderboard_empty() for the default card."
            )
        body = _as_frame_items(empty, owner, "on_leaderboard_empty")
        return [*header, *self._empty_page(masthead, body, footer)]

    async def _build_ranked_page(self, page_idx: int, top: list, per_page: int) -> list:
        """Build page ``page_idx`` of the ranked slice ``top``, ``per_page`` rows a page."""
        start = page_idx * per_page
        page_entries = top[start : start + per_page]

        # One fan-out over the page's rows. Per-entry fetch_user calls share
        # one rate-limit bucket, so the gather is paced by it (see
        # get_avatar_url).
        if self.entry_layout == "sections":
            avatar_urls = await asyncio.gather(
                *(await_maybe(self.get_avatar_url(uid, stats)) for uid, stats in page_entries),
                return_exceptions=False,
            )
            self._maybe_schedule_avatar_backfill(page_idx, page_entries, avatar_urls)
        else:
            avatar_urls = []

        items: list = await self._build_masthead(page_idx)
        if items and self.show_title_divider:
            items.append(divider())

        heading = await self._subtitle_line(page_idx)
        if self.entry_layout == "sections":
            if heading:
                items.append(TextDisplay(heading))
            elif heading is None:
                # Preserve the vertical rhythm the H3 would have occupied
                # so the rank rows do not butt up against the divider.
                items.append(gap())
            for offset, (uid, stats) in enumerate(page_entries):
                rank = start + offset + 1
                primary = await await_maybe(self.format_primary(rank, uid, stats))
                secondary = await await_maybe(self.format_secondary(rank, uid, stats))
                avatar = avatar_urls[offset]
                # A whitespace-only override return can never resolve as
                # media, so it takes the same stacked fallback as None
                # instead of raising the empty-media error from inside a
                # page build the library drives.
                if isinstance(avatar, str) and not avatar.strip():
                    avatar = None
                if avatar:
                    items.append(image_section(primary, secondary, url=avatar))
                else:
                    # A Section needs an accessory, so an entry with no
                    # avatar stacks as a TextDisplay, dropping an empty half
                    # as image_section does.
                    stacked = "\n".join(part for part in (primary, secondary) if part)
                    items.append(TextDisplay(stacked))
        else:
            lines = [
                await await_maybe(self.format_entry(start + offset + 1, uid, stats))
                for offset, (uid, stats) in enumerate(page_entries)
            ]
            body = "\n".join(lines)
            if heading:
                items.append(TextDisplay(f"{heading}\n{body}"))
            else:
                if heading is None:
                    # Preserve the vertical rhythm the H3 would have occupied
                    # so the rank rows do not butt up against the divider.
                    items.append(gap())
                items.append(TextDisplay(body))

        # Placed by return type (see build_footer). A raw footer folded in
        # also keeps the page one Container nav_inside_container can wrap.
        footer = _as_frame_items(
            await await_maybe(self.build_footer(page_idx)), type(self).__name__, "build_footer"
        )
        footer_cards = [f for f in footer if isinstance(f, Container)]
        footer_inline = [f for f in footer if not isinstance(f, Container)]
        card_children = [*items, *footer_inline] if footer_inline else items
        page_components: list = [card(*card_children, color=self.card_color)]
        header = _as_frame_items(
            await await_maybe(self.build_header(page_idx)), type(self).__name__, "build_header"
        )
        return [*header, *page_components, *footer_cards]

    def _empty_page(self, masthead: list, body: list, footer: list) -> list:
        """Compose the empty-state page the way a page with entries composes.

        The masthead and each raw footer component sit inside one card, and a
        ``Container`` footer renders as its own card below it. A body that is
        one plain ``Container`` lends that card its accent, spoiler, and
        ``id``; it is copied rather than changed, since an override may return
        the same Container on every build. A body of raw components is wrapped
        in a card colored by ``card_color``. Any other body (two cards, a card
        beside raw components, a ``Container`` subclass, whose
        ``interaction_check`` a copy would not carry, or a card marked as a
        spoiler, which would hide the board's title) leaves the masthead and
        frames at the page's top level.
        """
        footer_cards = [f for f in footer if isinstance(f, Container)]
        footer_inline = [f for f in footer if not isinstance(f, Container)]
        if len(body) == 1 and isinstance(body[0], Container):
            source = body[0]
            folded = None
            if not source.spoiler:
                folded = _card_from(source, *masthead, *source.children, *footer_inline)
            if folded is not None:
                return [folded, *footer_cards]
        elif not any(isinstance(item, Container) for item in body):
            return [card(*masthead, *body, *footer_inline, color=self.card_color), *footer_cards]
        return [*masthead, *body, *footer]


# // ========================================( V2 Leaderboard )======================================== // #


class LeaderboardLayoutView(_BaseLeaderboardMixin, PaginatedLayoutView):
    """V2 leaderboard view with paginated card-based layout.

    Renders a sorted list of ``(user_id, stats)`` entries across one or
    more pages. Each page is a card with ranked entry lines. The
    ``build_header`` / ``build_footer`` hooks add optional frame content
    above and below the card, on whichever pages the override chooses.

    When all entries fit on a single page, no navigation buttons are
    shown -- the view behaves identically to a static card.

    Override hooks:
        ``format_entry(rank, user_id, stats)``
            One line per ranked player. Default shows wins and games.
        ``build_title(page)``
            Optional components replacing the rankings card's masthead
            (the ``banner`` image + ``## title`` heading). ``None``
            (default) composes the masthead from the declarative
            ``banner`` / ``title`` pair.
        ``build_subtitle(page)``
            Markdown line above the ranked rows. ``None`` (default)
            renders ``subtitle`` as an H3, or a gap when it is unset;
            ``""`` renders no line and no gap.
        ``build_header(page)``
            Content above the rankings card -- an Overview ``stats_card``,
            a banner image, any component. A ``Container`` renders as its
            own card, a raw component floats. ``self.ranked_entries``
            holds the ranked rows, ``get_entries()`` every entry.
            ``None`` (default) renders nothing.
        ``build_footer(page)``
            Content below the rankings, placed by return type: a raw
            component folds inside the rankings card (below the entries),
            a ``Container`` renders as its own card below. ``None``
            (default) renders nothing.
        ``get_entries()``
            Data source. Default returns constructor ``entries=``.

    Card masthead:
        ``banner``
            Full-width image at the top of the rankings card, above the
            title heading when both are set. URL string, ``discord.File``,
            or anything with a string ``.url`` (``guild.icon`` works
            directly). Default ``None`` (no banner). Class attribute OR
            ``banner=`` constructor kwarg. A ``discord.File`` is uploaded
            by :meth:`get_files` wherever the board goes out. A persistent
            board saves it as its ``attachment://`` reference; restored, it
            reads the upload back from its message when sent to a new one.
            A file sent with ``spoiler=True`` shows blurred.
        ``banner_description``
            Alt text on the banner, up to 1024 characters. Class attribute
            OR ``banner_description=`` constructor kwarg. ``None`` (default)
            uses a ``discord.File`` banner's own ``description``, which a
            persistent board saves with its row.
        ``title``
            H2 heading on the rankings card (default ``"Leaderboard"``),
            drawn as ``## {title}`` in one text display, so a second line
            joins it: ``"Weekly Cup\\n-# Live, results at 9 PM"`` draws
            the heading with a small line under it.
            Class attribute OR ``title=`` constructor kwarg. Pass
            ``title=None`` (or an empty string) to render no text
            heading: with ``banner`` set, the banner alone is the
            masthead; with neither, the card starts at its content and
            the title divider is skipped. Mutating ``banner`` or
            ``title`` on a live view needs ``reload(force=True)``:
            the entry-signature short-circuit skips rebuilds when the
            ranked data is unchanged.
        ``subtitle``
            H3 subtitle above the ranking rows (default ``"Rankings"``).
            Class attribute OR ``subtitle=`` constructor kwarg. Set to
            ``None`` (or empty string) to skip the H3, which pairs
            naturally with an Overview ``build_header`` card that
            already carries its own heading; a gap keeps its place.
            Assign ``self.subtitle`` in a subclass ``__init__`` for
            dynamic content (truncation count, filter context, etc.).
            ``build_subtitle`` sets the line's markdown per page, or
            drops the gap.

    Pagination controls:
        ``leaderboard_top_n``
            Total entries to rank from the data source (default 10).
            ``None`` ranks every entry.
        ``leaderboard_per_page``
            Entries per page (default 5). ``None`` puts every ranked entry
            on one page.

    Avatar resolution:
        ``bot``
            Optional ``bot=`` constructor kwarg (a ``discord.Client``).
            When set, the default ``get_avatar_url`` resolves each
            section-mode entry's avatar from the bot's user cache (a
            Discord default avatar on a miss); without it, avatars
            resolve to ``None`` and entries fall back to the two-line
            ``TextDisplay``. The persistent variant receives the bot
            through ``on_bind`` instead. Override ``get_avatar_url`` for
            a different source.

    Example::

        entries = store.computed["my_leaderboard"].get(guild_id, [])
        view = LeaderboardLayoutView(
            context=context,
            entries=entries,
            title=f"Leaderboard - {context.guild.name}",
        )
        await view.send(ephemeral=True)
    """

    owner_only = True
    exit_policy = "delete"
    state_scope = None

    def __init__(
        self,
        *args,
        entries=None,
        title=_UNSET,
        subtitle=_UNSET,
        banner=_UNSET,
        banner_description=_UNSET,
        bot=None,
        **kwargs,
    ):
        # Written to _bot directly: a subclass may replace the bot property
        # with its own client (a read-only property or a class attribute),
        # and assigning through it would raise or hide that client. A live
        # reference, it is left out of the persistence round-trip
        # (_NON_PERSISTABLE_KWARGS). Without bot=, a bot the subclass
        # assigned before this call is kept, as on any other view.
        if bot is not None or "_bot" not in self.__dict__:
            self._bot = self._checked_bot(bot)
        # ``title`` / ``subtitle`` / ``banner`` share the sentinel shape:
        # passing ``None`` explicitly suppresses that masthead piece,
        # while omitting the kwarg falls back to the class default.
        if title is not _UNSET:
            type(self)._validate_str_or_none("title", title)
            self.title = title
        if subtitle is not _UNSET:
            type(self)._validate_str_or_none("subtitle", subtitle)
            self.subtitle = subtitle
        if banner is not _UNSET:
            self.banner = _banner_value(banner, type(self).__name__)
        if banner_description is not _UNSET:
            type(self)._validate_str_or_none("banner_description", banner_description)
            self.banner_description = banner_description
        self._entries = (
            _normalize_entries(entries, type(self).__name__, "entries=") if entries else []
        )
        # A reload(force=True) not yet taken by a rebuild; the next
        # rebuild_pages consumes it. See reload().
        self._force_rebuild = False
        # The slice and page size the pages are built from; set by each
        # rebuild that reads changed entries (see rebuild_pages).
        self._ranked_entries: list = []
        self._board_per_page = 1
        # Pages build lives in ``on_load()`` so the async ``get_avatar_url``
        # hook can resolve thumbnails before the first render. ``__init__``
        # hands the paginated base an empty list until then.
        kwargs["pages"] = []
        super().__init__(*args, **kwargs)
        # The kwargs snapshot holds banner= as passed. The kept value replaces
        # it: an Asset's URL, or the board's own file, which a rebuild (pop())
        # uploads again. _registry_kwargs() saves a file as its reference,
        # since a registry row holds JSON.
        if "banner" in self._init_kwargs:
            self._init_kwargs["banner"] = self.banner
        # The same for entries= the board read into a list: a generator is
        # spent and would rebuild an empty board, a mapping saves its ids as
        # strings, and a member saves nothing.
        if entries and self._entries is not entries:
            self._init_kwargs["entries"] = self._entries

    @_library_load
    async def on_load(self) -> None:
        """Fetch entries and rebuild the page tree before display.

        Called automatically before the initial send (via the send
        pipeline), on every push/pop edit, and by :meth:`reload`. Fetches
        through :meth:`rebuild_pages` (which short-circuits when the entry
        signature is unchanged), then recomposes the nav buttons and page
        tree in the canonical order (page content -> nav row -> extras) so
        the first render and every :meth:`reload` call are visually
        identical. The render-hash short-circuit in :meth:`refresh` skips
        the message edit when the recomposed tree matches the displayed one,
        so a no-change ``reload()`` ships nothing.

        The paginated base initializes with an empty page list (see
        ``__init__``), so the component tree holds a "No pages."
        placeholder until this runs. Rebuilding the nav row against the
        final page count keeps ``_show_jump`` and the initial ``disabled``
        state matched to the real total, not the empty-list ``__init__``
        snapshot. An override calls ``super().on_load()`` after anything it
        fetches, or leaves it out and has it run after the override returns:
        the recompose it ends with rebuilds the nav row against the final
        page count and restores the Back button ``push()`` adds.
        """
        # Entries first: the base recomposes the tree when an instance
        # override changed what it is built from, and that clamps the page
        # against whatever list it finds.
        await self.rebuild_pages()
        await super().on_load()
        # The nav row is rebuilt against the final page count, which __init__
        # could not know.
        self._recompose_page_tree(rebuild_nav=True)

    def _check_pages_for_setting(self, name: str, value) -> None:
        """Leave a board's pages to its render.

        They are rebuilt from the entries at every load, and a row takes four
        components or one by whether its avatar resolves, so only the render
        knows their size. It refuses an overflow in board terms.
        """

    def _recompose_page_tree(self, *, rebuild_nav: bool = False) -> None:
        """Compose the page tree, restating an overflow in board terms.

        Every path that rebuilds a board arrives here: the initial load, a
        state change that grew the entry list, and an explicit reload. The
        restatement belongs at this one seam rather than at each caller, or
        the automatic path reports the overflow in a vocabulary that does
        not apply to a board while the explicit one reports it correctly.
        """
        try:
            super()._recompose_page_tree(rebuild_nav=rebuild_nav)
        except ValueError as exc:
            if _no_room_item(exc) is None:
                raise
            raise ValueError(self._over_budget_message()) from exc

    def _page_renders_sections(self) -> bool:
        """Report whether the built page actually carries Section rows.

        A bound client is what lets an avatar resolve, not what guarantees
        one did. The page in hand is the only place the answer is settled.
        """
        pages = self.pages or []
        if not pages:
            return self._avatar_client() is not None
        page = pages[min(self.current_page, len(pages) - 1)]
        items = page if isinstance(page, list) else [page]
        for item in items:
            if isinstance(item, Section):
                return True
            walk = getattr(item, "walk_children", None)
            if walk is not None and any(isinstance(child, Section) for child in walk()):
                return True
        return False

    def _over_budget_message(self) -> str:
        """Explain a component-budget overflow in leaderboard terms.

        The layout error the tree raises names components and suggests
        folding text nodes, which is the right advice for a hand-composed
        view and the wrong advice for a board, whose size is set by how many
        entries a page carries.

        The rows are only the whole story when they can account for the
        overflow. A section row costs four components once a client is bound
        and one without, so the same class fits offline and overflows in
        production; a lines board costs one either way, and a five-row lines
        board that overflows is carrying its weight in the page frame
        instead. Naming the rows there would send the reader to two knobs
        that cannot fix it.

        The per-row cost is counted off the page that was just built rather
        than inferred from the client. Whether a section row becomes a
        Section is decided by whether an avatar resolved, so a
        ``get_avatar_url`` override returning nothing degrades every row to
        a stacked text node with a client still bound -- and pricing those
        rows at four blames them for a page whose weight is in its frame.
        """
        owner = type(self).__name__
        per_page = self.leaderboard_per_page
        rows = self._resolve_per_page(len(self.ranked_entries))
        sections = self.entry_layout == "sections"
        per_row = _SECTIONS_ROW_COMPONENTS if sections and self._page_renders_sections() else 1
        rows_cost = rows * per_row

        if rows_cost <= MAX_MESSAGE_COMPONENTS // 2:
            # The entries are a minority of the budget, so the frame is
            # where it went.
            return (
                f"{owner} exceeds Discord's {MAX_MESSAGE_COMPONENTS}-component "
                f"budget for one message. Its {rows} entries account for about "
                f"{rows_cost} of that, so the rest is page frame: whatever "
                f"build_header, build_footer, and build_extra_items add to "
                f"every page.\n"
                f"  Fix: trim those hooks, or {_per_page_advice(per_page)} "
                f"to leave them more room."
            )

        bound = "bound" if self._avatar_client() is not None else "not bound"
        # Every clause below is conditioned on what the page did, not on
        # what the layout asked for.
        as_sections = sections and per_row > 1
        if as_sections:
            note = (
                " A section row resolves an avatar into a thumbnail only when a "
                "client is bound, so a board that fits with none can overflow "
                "once one is."
            )
        elif sections:
            note = (
                " Its section rows render as stacked text because no avatar "
                "resolved, so they already cost the one component a lines row "
                "costs and entry_layout is not the knob here."
            )
        else:
            note = ""
        fixes = [f"{_per_page_advice(per_page)} so fewer entries share a page"]
        # leaderboard_top_n sets a page's rows only while one page holds every
        # ranked entry; past that, lowering it shortens the last page alone.
        if per_page is None or len(self.ranked_entries) <= rows:
            fixes.append(self._top_n_advice())
        if rows_cost < MAX_MESSAGE_COMPONENTS:
            fixes.append("trim build_header / build_footer")
        if as_sections:
            fixes.append(
                "set entry_layout='lines', which renders one component per row "
                "whatever the client state"
            )
        return (
            f"{owner} composes {rows} entries per page in "
            f"entry_layout={self.entry_layout!r} with a client {bound}, which "
            f"costs {per_row} component(s) per row, {rows_cost} in all; with the rest "
            f"of the page (the masthead, build_header, build_footer, "
            f"build_extra_items, and the page buttons) that exceeds Discord's "
            f"{MAX_MESSAGE_COMPONENTS}-component budget for one message."
            f"{note}\n"
            f"  Fix: {_any_of(fixes)}."
        )

    def _top_n_advice(self) -> str:
        top_n = self.leaderboard_top_n
        if top_n is None:
            return "set leaderboard_top_n to rank fewer entries"
        return f"lower leaderboard_top_n (currently {top_n})"

    async def rebuild_pages(self, *, force: bool = False) -> None:
        """Re-fetch entries and rebuild the page list.

        Called automatically by ``on_state_changed`` whenever a subscribed
        action fires, so subscription-driven boards refresh without any
        extra plumbing. For an out-of-band refresh (a manual button,
        ``on_restore``), call :meth:`reload`, which rebuilds and ships the
        edit; this method only rebuilds the page list. It builds the page
        on screen; every other page is built the first time it is shown,
        and ``view.pages`` holds ``None`` for a page not built. Updates the
        current page if entry count shrinks. Async because page construction
        awaits ``get_avatar_url`` under ``entry_layout = "sections"``.

        Short-circuits when the entries the board shows (the first
        ``leaderboard_top_n``) match those of the previous rebuild. State
        dispatches that do not touch leaderboard data (e.g. the
        ``COMPONENT_INTERACTION`` fired by a page-flip button) return
        without re-resolving avatars. ``force=True`` bypasses the signature
        check -- for when something outside the entry data changed the
        rendered pages (a filter, or a select's highlighted option read
        by ``build_header``). A pending ``reload(force=True)`` forces the
        next rebuild the same way.
        """
        # Taken before the first await, so a rebuild already past this point
        # when the forced reload was requested leaves the request for the next.
        force = force or self._force_rebuild
        self._force_rebuild = False
        # Only the entries the board shows: nothing past them reaches a page or a hook.
        entries = _normalize_entries(
            await await_maybe(self.get_entries()),
            type(self).__name__,
            "get_entries()",
            shown=self.leaderboard_top_n,
        )
        # The counts of composite changes are read before the build, so one
        # made while a hook awaits leaves the signature behind and builds
        # again. Both kinds: a header can show what an extras composite's
        # on_toggle() changed.
        signature = (
            self._entries_signature_for(entries),
            self._board_inputs(),
            self._composite_changes(),
            self._composite_changes(extras=True),
        )
        if not force and signature == getattr(self, "_entries_signature", None) and self.pages:
            # The cursor can name a page no build has reached (one set
            # directly before a reload).
            self._clamp_page()
            await self._load_current_page()
            return
        top = entries[: self.leaderboard_top_n]
        per_page = self._resolve_per_page(len(top))
        # An empty board still shows one page, its empty state.
        pages: list = [None] * max(1, (len(top) + per_page - 1) // per_page)
        # The pages on screen keep the slice they were built from until the
        # new list replaces them, so a page a turn builds meanwhile reads its
        # own list's entries. This build, and its hooks, read the new slice.
        source = (self, top, per_page)
        self.__dict__["_rebuilding_from"] = source
        token = _REBUILDING.set(source)
        try:
            # Built into the new list before it replaces the old one. A page
            # turn made while a hook awaited moves the cursor, so the build
            # goes on until the page the cursor names is built.
            page = min(self.current_page, len(pages) - 1)
            while pages[page] is None:
                pages[page] = await self._build_board_page(page)
                page = max(0, min(self.current_page, len(pages) - 1))
        finally:
            if _destroyed():
                raise
            _reset_var(_REBUILDING, token)
            # A task the build started copied the variable; this ends it there too.
            if self.__dict__.get("_rebuilding_from") is source:
                del self.__dict__["_rebuilding_from"]
        # Stamped only after the build returns: a raising hook (an avatar
        # resolver, a frame hook) leaves the signature unstamped, so the next
        # rebuild retries instead of short-circuiting onto the stale pages.
        self._entries_signature = signature
        self._ranked_entries, self._board_per_page = top, per_page
        self.pages = pages
        self._page_cache_order.clear()
        for index, built in enumerate(pages):
            if built is not None:
                self._touch_cache(index)
        self._touch_cache(page)
        self._clamp_page()

    async def _ensure_page_loaded(self, page_idx: int) -> None:
        """Build the page at ``page_idx`` the first time it is shown, and keep it.

        At most ``_cache_size`` pages besides the one on screen are kept; the
        page least recently shown goes first and is built again if it is
        shown again. A page turn takes no turn of the view's, so it never
        waits behind a reload: the page reads the entries its list was built
        from, and a rebuild that replaced the list meanwhile has built the
        page the cursor names in its own.
        """
        pages = self.pages
        if not 0 <= page_idx < len(pages):
            return
        if pages[page_idx] is None:
            built = await self._build_board_page(page_idx)
            # A rebuild that replaced the list meanwhile built its own page
            # from other entries.
            if self.pages is not pages:
                return
            pages[page_idx] = built
        self._touch_cache(page_idx)
        self._evict_if_needed()

    async def _reload_for_composite(self) -> Optional[RenderOutcome]:
        """Reload for a region or collapsible, as a board's own load draws it.

        One drawn by ``build_header()`` or ``build_footer()`` is part of the
        pages built from the entries, so its click loads the board again: the
        entries are fetched, and :meth:`rebuild_pages` builds the pages again
        since the composite changed. Declared here so the click takes the
        throttled reload rather than :meth:`redraw`.
        """
        return await super()._reload_for_composite()

    async def reload(self, *, force: bool = False) -> Optional[RenderOutcome]:
        """Re-fetch entries, re-render, and re-store the board out of band.

        The inherited :meth:`reload` runs ``on_load`` then ``refresh``.
        ``on_load`` fetches through ``rebuild_pages``, which short-circuits
        when the entry signature is unchanged. ``force=True`` makes the
        next page rebuild run regardless, so a change outside the entry
        data (a filter, or a select's highlighted option read by
        ``build_header``) still rebuilds the pages, including when this
        reload queues behind one already running. Call this rather than
        ``rebuild_pages`` directly when triggering an out-of-band refresh.
        """
        # A request rather than a cleared signature: a run already in
        # flight stamps the signature when it finishes, which would erase a
        # clear made while it ran and leave this reload unforced.
        if force:
            self._force_rebuild = True
        # Forwarded so a reload coalesced by refresh_cooldown_ms replays it at
        # the boundary (the deferred re-entry calls reload with the captured
        # kwargs).
        return await super().reload(force=force)

    # The attributes a page build reads beside the entries, so one changed by
    # set_class_attribute() rebuilds the pages at the next render.
    _BOARD_BUILD_ATTRS = (
        "title",
        "subtitle",
        "banner",
        "banner_description",
        "leaderboard_top_n",
        "leaderboard_per_page",
        "entry_layout",
        "entry_separator",
        "podium_emojis",
        "card_color",
        "show_title_divider",
        "leaderboard_empty_message",
    )

    def _board_inputs(self) -> tuple:
        """The values of ``_BOARD_BUILD_ATTRS`` the pages are built from now."""
        return tuple(
            dict(value) if isinstance(value, dict) else value
            for value in (getattr(self, name) for name in self._BOARD_BUILD_ATTRS)
        )

    @staticmethod
    def _entries_signature_for(entries) -> tuple:
        """Hash-safe signature of the entry list for rebuild short-circuit.

        Uses ``(user_id, tuple(sorted(stats.items())))`` per entry so
        stats dicts with different insertion orders still compare equal.
        Non-hashable stat values (lists, nested dicts) degrade to
        ``repr()`` so the signature is always comparable. Mirrors the
        render-hash pattern but scoped to leaderboard data shape, not
        component tree shape.
        """

        def _stat_key(value):
            try:
                hash(value)
            except TypeError:
                return repr(value)
            return value

        return tuple(
            (uid, tuple(sorted((k, _stat_key(v)) for k, v in stats.items())))
            for uid, stats in entries
        )


# // ========================================( Persistent Leaderboard )======================================== // #


class PersistentLeaderboardLayoutView(_PersistentMixin, LeaderboardLayoutView):
    """Persistent V2 leaderboard that survives bot restarts.

    Compose ``_PersistentMixin`` with ``LeaderboardLayoutView`` so the
    admin-posted panel gets ``timeout=None``, restart re-attachment,
    and ``persistence_key`` dedup -- without duplicating the rendering
    logic.

    Subclasses override ``get_entries()`` to read live data (typically
    from ``store.computed`` or ``StateStore.iter_scoped``) and set
    ``subscribed_actions`` for auto-refresh on data changes.

    On restart, ``on_restore`` rebuilds pages from ``get_entries()``
    so the display reflects current data. Page position resets to the
    first page.

    Example::

        class ServerLeaderboard(PersistentLeaderboardLayoutView):
            subscribed_actions = {"SCOPED_UPDATE"}
            title = "Server Rankings"

            def get_entries(self):
                store = get_store()
                return store.computed["my_leaderboards"].get(self.guild_id, [])
    """

    owner_only = False
    exit_policy = "disable"

    def _avatar_client(self) -> Optional[discord.Client]:
        """The bot this panel was given, else the one ``PersistenceMiddleware`` holds.

        Read when the panel renders, so a panel whose send resolved no client
        still draws avatars, through the bot persistence holds at that time.
        :attr:`bot` stays the client the panel was given.
        """
        bot = self.bot
        if bot is None:
            held = getattr(getattr(self.state_store, "persistence_manager", None), "_bot", None)
            if isinstance(held, discord.Client):
                return held
        return bot

    async def on_bind(self, bot):
        """Capture the bot so the default ``get_avatar_url`` can resolve avatars.

        The persistent variant cannot carry ``bot`` through the constructor
        round-trip (it is stripped as non-serializable via
        ``_NON_PERSISTABLE_KWARGS``). The library stores the bot itself before
        calling this hook, at a send and at every restore, so the capture here
        serves a manual ``await view.on_bind(bot)``, which refuses a bot that is
        not a ``discord.Client`` as assigning ``bot`` does. A panel whose send
        resolves no client draws its avatars through the one
        ``PersistenceMiddleware`` holds.
        """
        await super().on_bind(bot)
        # The library stores its bot before calling this hook; a bot handed in
        # by a manual call takes the check that assigning ``bot`` takes.
        if bot is not getattr(self, "_bot", None):
            self._bot = self._checked_bot(bot)

    async def on_restore(self, bot):
        """Re-render the board from live data on every restore.

        Reattach registered the lazily-built ``"No pages."`` placeholder
        tree, because ``on_load`` had not run yet, so the real ranking
        selects and nav buttons are absent from discord.py's view store
        until a render ships. :meth:`reload` runs ``on_load`` (which fetches
        through ``rebuild_pages`` and recomposes the tree, warm now that the
        gateway is ready) and then edits the message, and that edit re-stores
        the real components so clicks route immediately. Without the render
        the panel's controls drop clicks until the next state change. The
        restore always ships one edit: a freshly restored view has no
        render-hash baseline to short-circuit against, though an unchanged
        entry set still spares the avatar re-fetch.
        """
        await self.reload()
