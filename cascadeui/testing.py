# // ========================================( Modules )======================================== // #


import contextlib
import datetime
import inspect
import itertools
from types import SimpleNamespace
from typing import Optional

import discord
from discord.app_commands.namespace import Namespace
from discord.components import _component_factory
from discord.ui.select import BaseSelect
from discord.ui.view import BaseView

from .utils.errors import _CLICK_ERRORS, _ClickErrors
from .utils.guards import _MESSAGE_MAX_EMBEDS
from .utils.identity import _WeakIdentityMap
from .utils.overrides import check_private_names
from .utils.responses import _INTERACTION_TOKEN_SECONDS
from .utils.tasks import _destroyed, _reset_var

__all__ = [
    "StubClient",
    "StubContext",
    "StubInteraction",
    "StubMessage",
    "build_as_restored",
    "click",
    "cooldown_key",
    "flush_notifications",
    "pick",
    "pushed",
    "stub_client",
    "stub_context",
    "stub_interaction",
    "stub_message",
    "visible_text",
]

_INTERACTION_IDS = itertools.count(1)
# Far above the ids a test picks by hand, so a posted message never shares an
# id with a message a test built itself.
_MESSAGE_IDS = itertools.count(1 << 60)


# // ========================================( Functions )======================================== // #


def _given(kwargs: dict) -> dict:
    """The keywords a call gives, leaving out discord.py's ``MISSING``.

    discord.py's own callers pass ``MISSING`` for each keyword they were not
    given (``commands.Context.send`` passes all of them), and discord.py
    reads such a keyword as absent.
    """
    return {key: value for key, value in kwargs.items() if value is not discord.utils.MISSING}


def _refuse_as_discord_does(real, *args, **kwargs) -> None:
    """Raise what discord.py raises for a call it refuses before sending anything.

    The arguments are bound against ``real``'s own signature, so a misspelled
    keyword, a positional where discord.py takes keywords, or a keyword the
    method lacks (``delete_after`` on a followup) fails here as in
    production. It then runs the checks discord.py makes on a message's
    keywords before the request, on the keywords given.
    """
    inspect.signature(real).bind(None, *args, **kwargs)
    kwargs = _given(kwargs)
    if "file" in kwargs and "files" in kwargs:
        raise TypeError("Cannot mix file and files keyword arguments.")
    if "embed" in kwargs and "embeds" in kwargs:
        raise TypeError("Cannot mix embed and embeds keyword arguments.")
    if "embeds" in kwargs and len(kwargs["embeds"]) > _MESSAGE_MAX_EMBEDS:
        raise ValueError(f"embeds has a maximum of {_MESSAGE_MAX_EMBEDS} elements.")


def _posted(channel_id, guild_id, content, kwargs: dict, ephemeral) -> "StubMessage":
    """A :class:`StubMessage` posted in the channel and guild given, showing what was sent."""
    posted = StubMessage(channel_id, guild_id, ephemeral=ephemeral)
    view = kwargs.get("view")
    posted.flags.components_v2 = isinstance(view, BaseView) and view.has_components_v2()
    posted._show({"content": content, **kwargs})
    return posted


def _person(user_id: int) -> discord.User:
    """A ``discord.User`` with a name and a mention, built with no connection."""
    return discord.User(
        state=None,
        data={
            "id": str(user_id),
            "username": f"user{user_id}",
            "discriminator": "0",
            "global_name": None,
            "avatar": None,
        },
    )


def _unknown_message() -> discord.NotFound:
    """The error Discord returns for a message that does not exist."""
    return discord.NotFound(_MissingMessage(), {"code": 10008, "message": "Unknown Message"})


# // ========================================( Classes )======================================== // #


class _Channel(discord.Object):
    """A channel by its id, with the mention a callback writes into its text."""

    @property
    def mention(self) -> str:
        return f"<#{self.id}>"


class _MissingMessage:
    """The HTTP response Discord sends for a message that does not exist."""

    status = 404
    reason = "Not Found"


class StubMessage(discord.Message):
    """A message that records each edit instead of sending it.

    A ``discord.Message``, so code that checks for one accepts it, built with
    no connection. ``edits`` collects the keywords of each edit, by whatever
    route it reached the message: its own ``edit()``, or an interaction's
    ``response.edit_message()``, ``edit_original_response()``, or
    ``followup.edit_message()`` that edits it.
    ``content``, ``embeds``, and ``components`` show what the message holds
    now, ``components`` as discord.py builds them from the view sent or
    edited in. It keeps no uploads: ``attachments`` stays empty.

    ``delete()`` sets ``deleted``, and from then on ``edit()``, ``delete()``,
    and ``fetch()`` raise ``discord.NotFound`` (code 10008), as Discord does
    for a deleted message. ``refused_edits`` collects the keywords of each
    edit refused that way, by any of the routes above, so a test can confirm
    a render tried to reach the deleted message. ``fetch()`` returns the
    message itself. Other ``discord.Message`` methods need a connection and
    raise.
    """

    __slots__ = ("edits", "deleted", "refused_edits", "_drawn")

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        check_private_names(cls)

    def __init__(
        self, channel_id: Optional[int] = None, guild_id: Optional[int] = 2, *, ephemeral=False
    ) -> None:
        self.id = next(_MESSAGE_IDS)
        self.channel = None if channel_id is None else _Channel(id=channel_id)
        self.guild = None if guild_id is None else discord.Object(id=guild_id)
        self.flags = discord.MessageFlags(ephemeral=bool(ephemeral))
        self.content = ""
        self.embeds = []
        self.attachments = []
        self.components = []
        self.edits: list = []
        self.refused_edits: list = []
        self.deleted = False
        # Whether a send or an edit has put a view on it: until then its
        # components say nothing about what a person could click.
        self._drawn = False

    def __repr__(self) -> str:
        return f"<StubMessage id={self.id} deleted={self.deleted}>"

    def _check_present(self) -> None:
        if self.deleted:
            raise _unknown_message()

    def _show(self, kwargs: dict) -> None:
        # What discord.py's edit leaves in place: a keyword left out keeps
        # what the message holds.
        if "content" in kwargs:
            content = kwargs["content"]
            self.content = "" if content is None else str(content)
        if "embed" in kwargs:
            self.embeds = [] if kwargs["embed"] is None else [kwargs["embed"]]
        if "embeds" in kwargs:
            self.embeds = list(kwargs["embeds"])
        view = kwargs.get("view")
        if "view" in kwargs:
            self._drawn = True
        if view is None and "view" in kwargs:
            self.components = []
        elif isinstance(view, BaseView):
            # Only a discord.py view is drawn; a stand-in a test passes is recorded alone.
            drawn = [_component_factory(d) for d in view.to_components()]
            self.components = [c for c in drawn if c is not None]
            # discord.py sends a V2 view's flag with it, and Discord keeps it.
            if view.has_components_v2():
                self.flags.components_v2 = True

    def _check_editable(self, kwargs: dict) -> None:
        # An edit of a deleted message is refused, and kept so a test can see it was tried.
        if self.deleted:
            self.refused_edits.append(kwargs)
        self._check_present()

    def _apply(self, kwargs: dict) -> None:
        self._check_editable(kwargs)
        self.edits.append(kwargs)
        self._show(kwargs)

    async def edit(self, **kwargs) -> "StubMessage":
        _refuse_as_discord_does(discord.Message.edit, **kwargs)
        self._apply(_given(kwargs))
        return self

    async def delete(self, *, delay: Optional[float] = None) -> None:
        """Delete the message at once, whatever ``delay`` asks."""
        self._check_present()
        self.deleted = True

    async def fetch(self) -> "StubMessage":
        self._check_present()
        return self


class StubClient(discord.Client):
    """A real ``discord.Client`` that never connects.

    Some patterns compose a different tree depending on whether a bot is
    bound, so a view built with no client is not the view that ships. The
    leaderboard is the case in the library today: with a client bound, a
    section-mode row resolves an avatar and renders a four-node
    ``image_section``, and with none it renders a one-node stacked
    ``TextDisplay``. A five-row page differs by fifteen components between
    the two, which is more than a third of the per-message budget.

    Binding this closes that gap. The user cache is empty, which is the
    same state a live bot reports for a member it has not seen, and the
    library's own cache-miss branch resolves a default-avatar URL from it.
    The composed tree is therefore node-for-node the one a live bot sends.

    Construction opens no connection and needs no token. It sends nothing
    to Discord: ``fetch_channel()`` answers from the cache, and any other
    request, or a read from Discord's CDN, raises ``RuntimeError`` naming
    what it asked for.
    """

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        check_private_names(cls)

    def __init__(self) -> None:
        # discord.py warns on every client built without the guilds intent;
        # nothing connects, so the intent costs nothing here.
        super().__init__(intents=discord.Intents(guilds=True))
        # A client that never logged in has no HTTP session, and discord.py
        # fails inside it with an AttributeError that names nothing.
        self.http.request = self._refuse_request
        # Asset.read(), Attachment.read(), and a restored banner read here, past request().
        self.http.get_from_cdn = self._refuse_cdn_read

    async def _refuse_request(self, route, **kwargs):
        if route.method == "GET":
            fix = (
                "Read the object from the cache instead (pick() caches the channels it "
                "picks), or replace this call in the test."
            )
        else:
            fix = "Replace this call in the test, with an AsyncMock on the object it is made on."
        raise RuntimeError(
            f"A StubClient sends nothing to Discord, so {route.method} {route.path} has no "
            f"answer. {fix}"
        )

    async def _refuse_cdn_read(self, url, **kwargs):
        raise RuntimeError(
            f"A StubClient reads nothing from Discord's CDN, so {url} has no answer. Give "
            f"the test the file it reads, or replace this read in the test."
        )

    async def fetch_channel(self, channel_id: int):
        """The channel from the cache, as Discord returns one the bot can see.

        :func:`pick` caches the channels it picks, so the ``resolve()`` or
        ``fetch()`` of a picked channel finds it. Raises ``discord.NotFound``,
        as Discord does, for one the cache does not hold.
        """
        channel = self.get_channel(channel_id)
        if channel is None:
            raise discord.NotFound(_MissingMessage(), {"code": 10003, "message": "Unknown Channel"})
        return channel


class StubResponse:
    """The response slot of a :class:`StubInteraction`.

    Tracks whether the slot is spent, the way a real one does, so a
    library path that checks ``is_done()`` before answering behaves as it
    would against Discord. Whatever is said through it is recorded on the
    owning interaction rather than sent.
    """

    def __init__(self, interaction: "StubInteraction") -> None:
        self._interaction = interaction
        self._done = False
        # What answered the slot, as discord.py records it: the library tells
        # a defer from a reply by this.
        self.type = None

    def is_done(self) -> bool:
        return self._done

    def _claim(self) -> None:
        """Spend the slot, refusing a second answer as the real one does.

        A double-response is the mistake this double most needs to keep
        reporting: permitting it offline would let a test pass over a
        seam that raises in production, which is the failure the whole
        offline surface exists to remove.
        """
        if self._done:
            raise discord.InteractionResponded(self._interaction)
        self._done = True

    async def defer(self, *args, thinking: bool = False, **kwargs) -> None:
        # The type discord.py records: a component or modal answer updates the
        # message unless deferred with thinking=True, a command's is a channel
        # message, and any other interaction type sends nothing.
        _refuse_as_discord_does(
            discord.InteractionResponse.defer, *args, thinking=thinking, **kwargs
        )
        if self._done:
            raise discord.InteractionResponded(self._interaction)
        kind = self._interaction.type
        if kind in (discord.InteractionType.component, discord.InteractionType.modal_submit):
            deferred = (
                discord.InteractionResponseType.deferred_channel_message
                if thinking
                else discord.InteractionResponseType.deferred_message_update
            )
        elif kind is discord.InteractionType.application_command:
            deferred = discord.InteractionResponseType.deferred_channel_message
        else:
            return
        self._claim()
        self.type = deferred
        self._interaction.deferred = True
        self._interaction.defers.append({"thinking": thinking, **_given(kwargs)})
        if deferred is discord.InteractionResponseType.deferred_channel_message:
            # Discord shows a loading message, with the defer's visibility, as
            # the original response until a reply takes its place.
            loading = self._interaction._post(None, {"ephemeral": kwargs.get("ephemeral", False)})
            loading.flags.loading = True
            self._interaction._replied = loading

    async def send_message(self, content: Optional[str] = None, **kwargs) -> SimpleNamespace:
        _refuse_as_discord_does(discord.InteractionResponse.send_message, content=content, **kwargs)
        kwargs = _given(kwargs)
        self._claim()
        self.type = discord.InteractionResponseType.channel_message
        self._interaction._record_send(content, kwargs)
        # The reply is the original response from now on, as on Discord.
        self._interaction._replied = self._interaction._post(content, kwargs)
        return SimpleNamespace(resource=self._interaction._replied)

    async def send_modal(self, modal, /) -> None:
        _refuse_as_discord_does(discord.InteractionResponse.send_modal, modal)
        if self._done:
            raise discord.InteractionResponded(self._interaction)
        # discord.py builds the payload before the request, so anything that
        # is not a modal fails there, after the answered check.
        modal.to_dict()
        self._claim()
        self.type = discord.InteractionResponseType.modal
        self._interaction.modals.append(modal)

    async def edit_message(self, **kwargs) -> None:
        # discord.py edits only through a component or modal answer; any other
        # interaction type sends nothing and leaves the slot open.
        _refuse_as_discord_does(discord.InteractionResponse.edit_message, **kwargs)
        kwargs = _given(kwargs)
        if self._done:
            raise discord.InteractionResponded(self._interaction)
        kind = self._interaction.type
        if kind not in (discord.InteractionType.component, discord.InteractionType.modal_submit):
            return
        clicked = self._interaction.message
        if isinstance(clicked, StubMessage):
            # Refused before the slot is spent, as a failed request leaves it.
            clicked._check_editable(kwargs)
        self._claim()
        self.type = discord.InteractionResponseType.message_update
        self._interaction.edits.append(kwargs)
        if isinstance(clicked, StubMessage):
            clicked._apply(kwargs)


class StubFollowup:
    """The followup half, recording into the same lists as the response slot."""

    def __init__(self, interaction: "StubInteraction") -> None:
        self._interaction = interaction

    async def send(self, content: Optional[str] = None, **kwargs) -> Optional[StubMessage]:
        # A followup is a webhook message, whatever the response slot took.
        _refuse_as_discord_does(discord.Webhook.send, content=content, **kwargs)
        kwargs = _given(kwargs)
        if content is discord.utils.MISSING:
            content = None
        interaction = self._interaction
        interaction._record_send(content, kwargs)
        # A followup sent while a defer's loading message stands replaces it:
        # it becomes the original response and keeps the loading message's
        # visibility, whatever it asked. Once that message is deleted, a
        # followup posts as asked.
        loading = interaction._replied
        replaces = loading is not None and loading.flags.loading and not loading.deleted
        if replaces:
            kwargs = {**kwargs, "ephemeral": loading.flags.ephemeral}
        posted = interaction._post(content, kwargs)
        if replaces:
            interaction._replied = posted
        # discord.py returns the message only when asked to wait for it.
        return posted if kwargs.get("wait") else None

    async def edit_message(self, message_id: int, **kwargs) -> StubMessage:
        """Edit the message the interaction came from, or its original response, by id.

        Any other id raises ``discord.NotFound`` (code 10008).
        """
        _refuse_as_discord_does(discord.Webhook.edit_message, message_id, **kwargs)
        interaction = self._interaction
        for message in (interaction.message, interaction._replied):
            if isinstance(message, StubMessage) and message.id == message_id:
                kwargs = _given(kwargs)
                message._apply(kwargs)
                interaction.edits.append(kwargs)
                return message
        raise _unknown_message()


class StubInteraction:
    """An interaction that records instead of sending.

    Carries every attribute the library reads off a real one. ``replies``
    collects everything said through the response slot or the followup, so
    a test can assert a validator rejection was reported without knowing
    which half carried it: that depends on whether an ack backstop had
    already fired, and is not a caller's to predict. A reply with no text
    (an embed alone) is recorded there as ``""``. ``sends`` collects the
    keywords of each of those sends, ``content`` as it was passed (``None``
    when absent), so the files, view, or ``ephemeral`` a reply carried are
    assertable. ``edits`` collects what each edit carried, ``defers``
    the keywords of each acknowledgement (``thinking`` always present),
    and ``modals`` each modal sent.
    Each call is checked against the discord.py method it stands for, its
    signature and the checks discord.py makes on a message before sending
    it, so a call production refuses (a misspelled keyword, ``embed`` with
    ``embeds``) raises here too.

    Each reply posts a :class:`StubMessage` in the interaction's channel and
    guild. A reply through the response slot is the original response from
    then on, so a view sent through the double gets that message and
    records each later edit on it. ``followup.send(wait=True)`` returns the
    message it posted, and ``None`` without ``wait``, as discord.py does. A
    deferred reply posts a thinking message (``flags.loading``, the defer's
    visibility), and a followup sent while it stands replaces it and keeps
    that visibility.

    ``id`` differs between doubles, as a real interaction's does. There is
    no guild cache offline, so ``guild`` is ``None`` unless one is given,
    and ``guild_id`` carries the id. ``permissions`` is what the person
    holds in the channel, none unless given, and ``app_permissions`` what
    the bot holds, every permission unless given. ``client`` is ``None``
    unless given: pass the bot a check reads
    (``interaction.client.is_owner()``). ``type`` is a modal submission and
    ``message`` is ``None`` unless given, the shape of a modal opened from a
    slash command; give a component ``type`` and a view's message to stand
    in for a click on it. ``channel`` and ``channel_id`` are the given
    message's. ``user`` is a ``discord.User``, so code that mentions or
    names the person runs as it does live.
    With no reply and no ``message``, the original response is unknown, as
    Discord reports it.

    ``expires_at`` is fifteen minutes after ``created_at``, and
    ``is_expired()`` reads it. A keyword given as discord.py's ``MISSING``
    counts as left out. Both match discord.py, so a ``commands.Context``
    built with a stub as ``interaction=`` answers through it, the way a
    hybrid command run as a slash command does.
    """

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        check_private_names(cls)

    def __init__(
        self,
        user_id: int = 1,
        guild_id: Optional[int] = 2,
        *,
        type: discord.InteractionType = discord.InteractionType.modal_submit,
        message=None,
        guild=None,
        permissions: Optional[discord.Permissions] = None,
        client=None,
        app_permissions: Optional[discord.Permissions] = None,
        channel_id: Optional[int] = None,
    ) -> None:
        if not isinstance(type, discord.InteractionType):
            raise TypeError(
                f"StubInteraction type must be a discord.InteractionType, got {type!r}: "
                f"pass discord.InteractionType.component for a click."
            )
        for name, value in (("permissions", permissions), ("app_permissions", app_permissions)):
            if value is not None and not isinstance(value, discord.Permissions):
                raise TypeError(
                    f"{name}= must be a discord.Permissions or None, got "
                    f"{value!r}: pass discord.Permissions(manage_guild=True)."
                )
        if client is not None and not isinstance(client, discord.Client):
            raise TypeError(
                f"client= must be a discord.Client or None, got "
                f"{client.__class__.__name__}: a click carries the bot that received it."
            )
        if permissions is not None and permissions.administrator:
            # Discord sends an administrator every permission.
            permissions = discord.Permissions.all()
        guild_found = getattr(guild, "id", None)
        if isinstance(guild_found, int) and guild_found != guild_id:
            raise ValueError(
                f"StubInteraction guild has id {guild_found} but guild_id is {guild_id!r}: a real "
                f"interaction's guild_id is its guild's id. Pass guild_id={guild_found} too."
            )
        self.id = next(_INTERACTION_IDS)
        self.response = StubResponse(self)
        self.followup = StubFollowup(self)
        self.user = _person(user_id)
        self.guild_id = guild_id
        self.guild = guild
        self.channel = getattr(message, "channel", None)
        channel_found = getattr(self.channel, "id", None)
        self.channel_id = channel_found if isinstance(channel_found, int) else None
        if channel_id is not None:
            if self.channel_id not in (None, channel_id):
                raise ValueError(
                    f"StubInteraction message is in channel {self.channel_id} but channel_id is "
                    f"{channel_id!r}: a click comes from its message's channel. Leave channel_id= out."
                )
            if self.channel is None:
                self.channel = _Channel(channel_id)
            self.channel_id = channel_id
        self.client = client
        self.command = None
        self.type = type
        self.message = message
        # What Discord resolved for the person in the channel; none by default,
        # as in a direct message.
        self.permissions = discord.Permissions.none() if permissions is None else permissions
        # The bot's own permissions, which Discord sends with every interaction.
        # Every permission by default, so a guard on them passes until a test sets them.
        self.app_permissions = (
            discord.Permissions.all() if app_permissions is None else app_permissions
        )
        self.data: dict = {}
        self.created_at = discord.utils.utcnow()
        self.replies: list = []
        self.sends: list = []
        self.edits: list = []
        self.modals: list = []
        self.defers: list = []
        self.deferred = False
        self.deleted = False
        self._replied: Optional[StubMessage] = None

    def _record_send(self, content: Optional[str], kwargs: dict) -> None:
        # One record for both halves, so the response slot and the followup
        # cannot drift apart in what they keep.
        self.replies.append("" if content is None else content)
        self.sends.append({"content": content, **kwargs})

    def _post(self, content: Optional[str], kwargs: dict) -> StubMessage:
        return _posted(self.channel_id, self.guild_id, content, kwargs, kwargs.get("ephemeral"))

    def _original(self):
        # A reply (or a defer's loading message) is the original response;
        # with none, the message the interaction came from is, as for a click
        # answered with an update. A deleted one is gone, as Discord reports it.
        original = self._replied if self._replied is not None else self.message
        if original is None or (original is self._replied and original.deleted):
            raise _unknown_message()
        return original

    @property
    def custom_id(self) -> Optional[str]:
        """The clicked or submitted component's id from ``data``, as discord.py reads it.

        ``None`` unless ``type`` is a component click or a modal submission.
        """
        if self.type not in (
            discord.InteractionType.component,
            discord.InteractionType.modal_submit,
        ):
            return None
        return self.data.get("custom_id")

    @property
    def command_id(self) -> Optional[int]:
        """The command's id from ``data``, as discord.py reads it.

        ``None`` unless ``type`` is a slash command or an autocomplete.
        """
        if self.type not in (
            discord.InteractionType.application_command,
            discord.InteractionType.autocomplete,
        ):
            return None
        return int(self.data.get("id", 0))

    @property
    def expires_at(self) -> datetime.datetime:
        """When the token runs out: fifteen minutes after ``created_at``."""
        return self.created_at + datetime.timedelta(seconds=_INTERACTION_TOKEN_SECONDS)

    def is_expired(self) -> bool:
        """Whether the token has run out, as ``commands.Context.send`` asks before answering."""
        return discord.utils.utcnow() >= self.expires_at

    async def original_response(self):
        """The reply the response slot posted, or a defer's thinking message, else ``message``."""
        return self._original()

    async def delete_original_response(self) -> None:
        """Delete the original response, setting ``deleted``."""
        original = self._original()
        if isinstance(original, StubMessage):
            await original.delete()
        self.deleted = True

    async def edit_original_response(self, **kwargs):
        _refuse_as_discord_does(discord.Interaction.edit_original_response, **kwargs)
        kwargs = _given(kwargs)
        original = self._original()
        if isinstance(original, StubMessage):
            original._apply(kwargs)
            # An edit of a defer's loading message is the reply it was waiting for.
            original.flags.loading = False
        self.edits.append(kwargs)
        return original

    @property
    def answered(self) -> bool:
        """Whether anything was said or acknowledged through this.

        Opening a modal counts: it spends the response slot, so a seam
        that answered that way has answered.
        """
        return bool(self.replies) or bool(self.edits) or bool(self.modals) or self.deferred


class StubContext:
    """A prefix command's context that records what it sends instead of sending it.

    Carries what the library reads off a ``commands.Context``: ``author``,
    ``guild``, ``channel``, ``bot``, and ``interaction`` (``None``, as for a
    command typed with a prefix). ``send()`` is checked against
    ``commands.Context.send``, posts a :class:`StubMessage` in ``channel``
    publicly, as discord.py posts a prefix command's send whatever
    ``ephemeral`` asks, and returns it, so a view sent through the context
    records each later edit there. ``replies`` and ``sends`` collect what was
    sent, as on :class:`StubInteraction`.

    It is not a ``commands.Context``, which needs a real message to build:
    code that checks for one does not accept it. A hybrid command run as a
    slash command takes a real ``commands.Context`` given a
    :func:`stub_interaction` instead.
    """

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        check_private_names(cls)

    def __init__(
        self,
        user_id: int = 1,
        guild_id: Optional[int] = 2,
        *,
        channel_id: Optional[int] = None,
        bot: Optional[discord.Client] = None,
    ) -> None:
        self.author = _person(user_id)
        self.guild = None if guild_id is None else discord.Object(id=guild_id)
        self.channel = None if channel_id is None else _Channel(id=channel_id)
        self.bot = bot
        self.interaction = None
        self.replies: list = []
        self.sends: list = []

    async def send(self, content: Optional[str] = None, **kwargs) -> StubMessage:
        from discord.ext import commands

        _refuse_as_discord_does(commands.Context.send, content=content, **kwargs)
        kwargs = _given(kwargs)
        self.replies.append("" if content is None else content)
        self.sends.append({"content": content, **kwargs})
        channel_id = None if self.channel is None else self.channel.id
        guild_id = None if self.guild is None else self.guild.id
        # Public whatever ephemeral asks: a prefix command has no interaction to hide behind.
        return _posted(channel_id, guild_id, content, kwargs, ephemeral=False)


# // ========================================( Functions )======================================== // #


def stub_context(
    user_id: int = 1,
    guild_id: Optional[int] = 2,
    *,
    channel_id: Optional[int] = None,
    bot: Optional[discord.Client] = None,
) -> StubContext:
    """Return a :class:`StubContext`: a prefix command's context, for a view sent with ``context=``.

    ::

        from cascadeui.testing import stub_context

        view = Scoreboard(context=stub_context(user_id=7))
        message = await view.send()
        assert view.user_id == 7 and message is view.message
    """
    return StubContext(user_id, guild_id, channel_id=channel_id, bot=bot)


def stub_client() -> StubClient:
    """Return a :class:`StubClient` for measuring a view offline.

    Pair it with :attr:`~cascadeui.StatefulLayoutView.total_components` and
    :data:`~cascadeui.MAX_MESSAGE_COMPONENTS` to check a bot-gated pattern's
    real component budget with no Discord connection::

        from cascadeui import MAX_MESSAGE_COMPONENTS
        from cascadeui.testing import stub_client

        view = MyLeaderboard(user_id=1, guild_id=2, bot=stub_client())
        await view.on_load()
        view.validate()
        assert view.total_components <= MAX_MESSAGE_COMPONENTS

    A view that takes no ``bot=`` keyword is given one by assigning
    :attr:`~cascadeui.StatefulLayoutView.bot`::

        view = MyPanel(user_id=1, guild_id=2)
        view.bot = stub_client()
    """
    return StubClient()


def stub_interaction(
    user_id: int = 1,
    guild_id: Optional[int] = 2,
    *,
    type: discord.InteractionType = discord.InteractionType.modal_submit,
    message=None,
    guild=None,
    permissions: Optional[discord.Permissions] = None,
    client=None,
    app_permissions: Optional[discord.Permissions] = None,
    channel_id: Optional[int] = None,
) -> StubInteraction:
    """Return a :class:`StubInteraction` for driving a seam offline.

    The double :meth:`cascadeui.Modal.submit` expects. It records what is
    said rather than sending it, so a validator rejection is assertable
    without a Discord connection::

        from cascadeui.testing import stub_interaction

        interaction = stub_interaction()
        assert await modal.submit(interaction, {"Name": "ab"}) is False
        assert "at least 3" in interaction.replies[0]

    ``type`` stands it in for another interaction: a slash command
    (``discord.InteractionType.application_command``), whose defer posts a
    thinking message, or a click (``component``) on the ``message`` given.
    ``guild`` is what the code under test reads as ``interaction.guild``;
    left out, it is ``None``, as there is no guild cache offline.
    ``permissions`` is what Discord resolved for the person
    (``interaction.permissions``), which ``required_permissions`` reads;
    left out, none, as in a direct message; with ``administrator`` set,
    every permission, as Discord sends an administrator's.
    ``app_permissions`` is the bot's own (``interaction.app_permissions``);
    left out, every permission. ``client`` is the bot the interaction
    carries (``interaction.client``); left out, ``None``. ``channel_id`` is
    where it was made: a view sent through it is posted there, and its clicks
    carry that channel; left out, the ``message``'s, else none.

    Raises:
        TypeError: ``type`` is not a ``discord.InteractionType``,
            ``permissions`` or ``app_permissions`` is not a
            ``discord.Permissions``, or ``client`` is not a ``discord.Client``.
        ValueError: ``guild`` has an id other than ``guild_id``, or ``message``
            is in a channel other than ``channel_id``.
    """
    return StubInteraction(
        user_id=user_id,
        guild_id=guild_id,
        type=type,
        message=message,
        guild=guild,
        permissions=permissions,
        client=client,
        app_permissions=app_permissions,
        channel_id=channel_id,
    )


def stub_message(
    channel_id: Optional[int] = None, guild_id: Optional[int] = 2, *, ephemeral: bool = False
) -> StubMessage:
    """Return a :class:`StubMessage` for a view built without a send.

    A view whose test starts after the send (its data loaded, a click to
    drive) is given one as its message, and each edit it makes is
    recorded there::

        from cascadeui.testing import stub_message

        view = Scoreboard(user_id=1, guild_id=2)
        view.message = stub_message()
        await view.reload()
        assert view.message.edits

    A view sent through :func:`stub_interaction` gets one of its own.
    """
    return StubMessage(channel_id, guild_id, ephemeral=ephemeral)


def _control_for(helper: str, view, control):
    """The control ``helper`` drives: an item on ``view``'s tree, its ``custom_id``, or a button's label."""
    from .views.base import _StatefulMixin

    if not isinstance(view, _StatefulMixin):
        raise TypeError(f"{helper}() takes a CascadeUI view, got {type(view).__name__}.")
    if view._message is None:
        raise RuntimeError(
            f"{helper}() needs a view on a message: Discord delivers a click only to a message "
            f"that exists. Send the view first, or give it one with view.message = stub_message()."
        )
    if getattr(view._message, "deleted", False) is True:
        raise RuntimeError(
            f"{helper}() was given a view whose message was deleted: Discord delivers no click "
            f"to a deleted message."
        )
    items = list(view.walk_children())
    if isinstance(control, discord.ui.Item):
        # By identity: an item whose __eq__ answers True for everything matches nothing else.
        if not any(item is control for item in items):
            raise ValueError(
                f"{helper}() was given a {type(control).__name__} that is not on "
                f"{type(view).__name__}'s tree; pass a control the view shows."
            )
        return control
    if not isinstance(control, str):
        raise TypeError(
            f"{helper}() takes the control, its custom_id, or a button's label, got "
            f"{type(control).__name__}."
        )
    # The id on the message first; then the id a builder composed, which a
    # view that is not persistent replaces with a generated one; then a
    # button's label, which a person reads.
    found = [item for item in items if getattr(item, "custom_id", None) == control]
    if len(found) > 1:
        raise ValueError(
            f"{helper}() found {len(found)} controls with custom_id {control!r} on "
            f"{type(view).__name__}; Discord refuses a message that repeats one."
        )
    labelled = [
        item
        for item in items
        if isinstance(_button_of(item), discord.ui.Button) and _button_of(item).label == control
    ]
    if not found:
        found = [item for item in items if vars(item).get("_cascadeui_written_id") == control]
        if len(found) > 1:
            raise ValueError(
                f"{helper}() found {len(found)} controls built with custom_id {control!r} on "
                f"{type(view).__name__}; give each builder a custom_id of its own."
            )
    if found and any(item is not found[0] for item in labelled):
        raise ValueError(
            f"{helper}() found {control!r} as one control's custom_id and another button's label "
            f"on {type(view).__name__}; pass the control itself."
        )
    if not found:
        found = labelled
        if len(found) > 1:
            raise ValueError(
                f"{helper}() found {len(found)} buttons labelled {control!r} on "
                f"{type(view).__name__}; pass the control itself or its custom_id."
            )
    if found:
        return found[0]
    controls = [
        (item, _button_of(item))
        for item in items
        if isinstance(_button_of(item), (discord.ui.Button, BaseSelect))
    ]
    ids = [
        vars(item).get("_cascadeui_written_id", own.custom_id)
        for item, own in controls
        if own.custom_id
    ]
    labels = [
        own.label
        for _, own in controls
        if isinstance(own, discord.ui.Button) and own.label and own.label not in ids
    ]
    shown = ", ".join(repr(i) for i in ids + labels) or "none"
    raise ValueError(
        f"{helper}() found no control {control!r} on {type(view).__name__}, by custom_id or "
        f"label. Its controls: {shown}."
    )


def _button_of(item):
    """The button a click on ``item`` lands on: a dynamic button's own, or the item itself."""
    return item.item if isinstance(item, discord.ui.DynamicItem) else item


def _press_on(view, user_id, permissions, client, app_permissions) -> StubInteraction:
    """The interaction of a click on ``view``'s message, carrying the client that received it."""
    if user_id is None:
        user_id = 1 if view.user_id is None else view.user_id
    # The server the view's own interaction carries, as Discord sends it on every click.
    guild = getattr(view.interaction, "guild", None)
    if getattr(guild, "id", None) != view.guild_id:
        guild = None
    interaction = StubInteraction(
        user_id=user_id,
        guild_id=view.guild_id,
        guild=guild,
        type=discord.InteractionType.component,
        message=view._message,
        permissions=permissions,
        client=client,
        app_permissions=app_permissions,
    )
    if client is None:
        # The view's own client, unchecked: a test may have handed the view a
        # stand-in, and only a client= the caller passes is checked.
        interaction.client = view._given_client()
    return interaction


def _click_interaction(
    view, item, user_id, permissions, client, data, app_permissions
) -> StubInteraction:
    """The interaction Discord sends for a click on ``item``."""
    interaction = _press_on(view, user_id, permissions, client, app_permissions)
    interaction.data = {"custom_id": _button_of(item).custom_id, **data}
    return interaction


@contextlib.contextmanager
def _read_by_discord_py(what: str):
    """Turn a key the installed discord.py reads and the stub left out into an error naming it."""
    try:
        yield
    except KeyError as error:
        raise RuntimeError(
            f"pick() built {what} with data this discord.py cannot read (missing {error})."
        ) from error


def _check_raise_errors(helper: str, raise_errors) -> None:
    if not isinstance(raise_errors, bool):
        raise TypeError(f"{helper}() raise_errors must be True or False, got {raise_errors!r}.")


def _in_a_server(view) -> bool:
    """Whether a click on ``view`` comes from a server: the view's, else its message's."""
    if view.guild_id is not None:
        return True
    return isinstance(getattr(getattr(view._message, "guild", None), "id", None), int)


async def _deliver_click(view, item, interaction, raise_errors: bool) -> StubInteraction:
    """Deliver a click as discord.py does, and wait for it and what it notified to finish.

    With ``raise_errors``, the first error the click caused is raised once
    everything has run: one its callback or check raised (after
    ``on_error()``), or one a reducer, a store hook, a post-event hook, or a
    state render it set off raised. An error that escaped the click itself,
    one ``on_error()`` raised, is raised either way, after the other views'
    renders have run: the reply a ``raise_errors=False`` test reads never went.
    """
    collector = _ClickErrors()
    token = _CLICK_ERRORS.set((collector,))
    escaped = None
    try:
        try:
            if isinstance(item, discord.ui.DynamicItem):
                await _deliver_dynamic_click(item, interaction)
            else:
                # discord.py's own entry from the view store: a stopped view takes no
                # click, and the click runs on a task of its own, as on Discord.
                task = view._dispatch_item(item, interaction)
                if task is not None:
                    await task
        except Exception as error:
            escaped = error
        await view.state_store._flush_notifications()
    finally:
        if _destroyed():
            raise
        # A task the click started can outlive it; what it raises later is no
        # part of this click.
        collector.open = False
        _reset_var(_CLICK_ERRORS, token)
    if escaped is not None:
        raise escaped
    errors = collector.errors
    if errors and raise_errors:
        first = errors[0]
        others = sum(1 for error in errors if error is not first)
        if others and hasattr(first, "add_note"):
            first.add_note(f"The click caused {others} more error(s) after this one.")
        raise first
    return interaction


def _shown(components, custom_id: str):
    """The component on a message carrying ``custom_id``, at any depth (rows, containers, sections)."""
    for component in components or ():
        if getattr(component, "custom_id", None) == custom_id:
            return component
        nested = [*(getattr(component, "children", None) or ())]
        accessory = getattr(component, "accessory", None)
        if accessory is not None:
            nested.append(accessory)
        found = _shown(nested, custom_id)
        if found is not None:
            return found
    return None


def _shown_on_message(helper: str, view, item):
    """The component on ``view``'s message for ``item``; refuses one the message does not show.

    A control added after the last render, or one a render deferred has not
    sent yet, is on the view but on no screen, so no person can click it. A
    dynamic button is routed from the message's own components, so it is
    checked on any message. Another control is checked only where the message
    says what a person sees: not on a mock, a ``stub_message()`` no render
    has drawn on yet, or a stopped view, which takes no click either way.
    """
    message = view._message
    custom_id = _button_of(item).custom_id
    components = getattr(message, "components", None)
    if not isinstance(item, discord.ui.DynamicItem) and (
        not isinstance(components, list)
        or getattr(message, "_drawn", True) is False
        or view.is_finished()
    ):
        return None
    if not isinstance(components, list):
        raise RuntimeError(
            f"{helper}() found the dynamic button {custom_id!r} on {type(view).__name__}, whose "
            f"message records no components: discord.py routes its click from them. Send the "
            f"view, or give it a stub_message() and draw on it with await view.refresh()."
        )
    shown = _shown(components, custom_id)
    if shown is None:
        raise RuntimeError(
            f"{helper}() found {custom_id!r} on {type(view).__name__}, but not on its message: "
            f"Discord delivers a click only on what the message shows. Put the view on its "
            f"message first with await view.refresh()."
        )
    return shown


async def _deliver_dynamic_click(item, interaction) -> None:
    """Route a click on a dynamic button through discord.py's own dynamic dispatch.

    Discord routes it by the template, not the view: discord.py rebuilds the
    message's components as a view of their own, builds the button from its
    ``custom_id``, and runs its check and callback there. The store used is
    one of the test's own, so the bot the click carries is left as it is.
    """
    factory = type(item)
    custom_id = item.item.custom_id
    match = factory.__discord_ui_compiled_template__.fullmatch(custom_id)
    store = StubClient()._connection._view_store
    await store.schedule_dynamic_item_call(
        interaction.data["component_type"], factory, interaction, custom_id, match
    )


async def click(
    view,
    control,
    *,
    user_id: Optional[int] = None,
    permissions: Optional[discord.Permissions] = None,
    client=None,
    app_permissions: Optional[discord.Permissions] = None,
    raise_errors: bool = True,
) -> StubInteraction:
    """Click a button on ``view``, as a person's click arrives.

    ``control`` is the button itself, its ``custom_id``, or its label when
    no other button carries it. The click goes the way discord.py delivers
    one, through everything the library adds between a click and the
    callback: the access checks, the double-click and disabled-control
    drops, the one-at-a-time lock, the acknowledgement, and the answer the
    library sends when the callback sends none. A dynamic button's click is
    routed by its template, as discord.py routes it, to a copy of the
    message's components. The call returns once the click and the store's
    notifications to other views have finished, with the
    :class:`StubInteraction` it used, so a test reads what was answered::

        from cascadeui.testing import click

        interaction = await click(view, "Confirm")
        assert view.confirmed
        assert interaction.answered

    ``user_id`` is the person clicking, the view's owner when left out (or
    ``1`` for a view with none); another id drives a refusal. ``permissions``
    is what the person holds in the channel, which ``required_permissions``
    reads (none when left out, as in a direct message). ``client`` is the
    bot the click carries as ``interaction.client``: the view's own when
    left out (its ``bot=``, or the one its interaction or command carried),
    as a click carries the client that received it. A stopped view takes no
    click, as discord.py routes none to it, and the interaction comes back
    unanswered. Timing is real: a callback that outlasts
    ``auto_defer_delay`` meets the acknowledgement it would meet on Discord.
    Two clicks that overlap (a double-click) need the first started as a
    task with a callback still running. ``app_permissions`` is the bot's own
    (``interaction.app_permissions``), every permission when left out.

    An error the click caused is raised here once everything has run: one
    its callback or the view's check raised (after ``on_error()`` has
    answered it, as on Discord), or one raised by what it set off: a
    reducer, a ``store.on()`` hook, a hook such as ``on_page_changed()``, or a
    state render. When one render shows the changes of two overlapping
    clicks, both get its error. What runs after the call returns is not waited for: a
    render held behind a ``reload()`` the test is still running, or a task
    the callback started without awaiting it; their errors are logged. A
    test of the error reply itself passes ``raise_errors=False`` and reads
    the interaction that comes back::

        interaction = await click(view, "Save", raise_errors=False)
        assert interaction.answered

    Raises:
        Exception: the first error the click caused, unless
            ``raise_errors`` is False; an error ``on_error()`` itself
            raised either way, since the reply it was to send never went.
        TypeError: ``view`` is not a CascadeUI view, ``control`` is not an
            item or a str, the control is not a button, or it is a link or
            premium button, which sends the bot no click; ``permissions``,
            ``app_permissions``, or ``client`` is not what
            :func:`stub_interaction` takes; or ``raise_errors`` is not a bool.
        ValueError: no control on the view matches ``control``, more than
            one control carries it, it is one control's ``custom_id`` and
            another button's label, or the item given is not on the view.
        RuntimeError: the view has no message, its message was deleted, the
            control is on the view but not on its message
            (``await view.refresh()`` puts it there), or a dynamic button
            shows disabled there.
    """
    _check_raise_errors("click", raise_errors)
    item = _control_for("click", view, control)
    button = _button_of(item)
    if not isinstance(button, discord.ui.Button):
        raise TypeError(
            f"click() clicks a button; {control!r} is a {type(item).__name__}. "
            f"Use pick() for a select."
        )
    if button.url or button.sku_id:
        raise TypeError(
            f"click() was given a {'link' if button.url else 'premium'} button ({control!r}): "
            f"Discord opens it in the client and sends the bot no click."
        )
    shown = _shown_on_message("click", view, item)
    # Only a dynamic button: a view's own disabled button stands for a click
    # from an older screen, which the library's disabled-control drop answers.
    if isinstance(item, discord.ui.DynamicItem) and getattr(shown, "disabled", False) is True:
        raise RuntimeError(
            f"click() found {button.custom_id!r} disabled on {type(view).__name__}'s message: "
            f"Discord offers no click on a disabled button."
        )
    data = {"component_type": discord.ComponentType.button.value}
    interaction = _click_interaction(
        view, item, user_id, permissions, client, data, app_permissions
    )
    return await _deliver_click(view, item, interaction, raise_errors)


# Each typed select and the kinds of object Discord resolves its picks into.
_RESOLVED_KINDS = {
    discord.ui.UserSelect: ("users",),
    discord.ui.RoleSelect: ("roles",),
    discord.ui.ChannelSelect: ("channels",),
    discord.ui.MentionableSelect: ("users", "roles"),
}


async def pick(
    view,
    control,
    values,
    *,
    user_id: Optional[int] = None,
    permissions: Optional[discord.Permissions] = None,
    client=None,
    app_permissions: Optional[discord.Permissions] = None,
    raise_errors: bool = True,
) -> StubInteraction:
    """Pick ``values`` from a select on ``view``, as a person's pick arrives.

    ``control`` is the select itself or its ``custom_id``. For a string
    select, ``values`` are the strings Discord sends, each the ``value`` of
    an option (for a :func:`~cascadeui.choice_row` dropdown, the option's key
    or its position), so the library's mapping back to the value it was
    built with runs as it does on Discord. An empty list stands for a pick
    cleared. The pick otherwise goes as :func:`click` describes::

        from cascadeui.testing import pick

        await pick(view, "size", ["large"])
        assert view.size == "large"

    For a user, role, channel, or mentionable select, ``values`` are the
    picked users, members, roles, or channels, or their ids (a mentionable
    select takes objects, since an id alone names no kind). discord.py
    builds what the callback reads from the click's resolved data, as on
    Discord: a ``Member`` in a server and a ``User`` outside one, a
    ``Role``, an ``AppCommandChannel`` or ``AppCommandThread``. Only the id
    and the name carry over; a member arrives with no roles.

    A value no option holds, and a count outside the select's
    ``min_values`` and ``max_values``, are passed on, since a pick sent from
    a screen drawn with other options or bounds carries them, and the
    library answers them as on Discord.

    A picked channel is also cached in the server the pick came from, as a
    bot with the ``guilds`` intent would hold it: ``values[0].resolve()``
    returns it and ``fetch()`` finds it, whichever client the click
    carries. That server holds the bot's own member as ``guild.me``, with
    ``app_permissions`` (every permission when left out), so a check on the
    bot's permissions in the channel runs as written. A client with no user
    of its own is given one for it, "Stub Bot" (``client.user``), as a
    logged-in bot has::

        # in the callback
        channel = values[0].resolve() or await values[0].fetch()
        if not channel.permissions_for(interaction.guild.me).send_messages:
            ...

        # in the test
        await pick(view, select, [1234], app_permissions=discord.Permissions.none())

    Raises:
        Exception: the first error the pick caused, as :func:`click`
            describes, unless ``raise_errors`` is False.
        TypeError: ``values`` is a str or not a list or tuple, a string
            select's value is not a str, a typed select's value is neither
            an object nor an id or is of a kind the select does not offer,
            the control is not a select, or as :func:`click` raises.
        ValueError: ``values`` names one value twice, a channel is of a
            type the select does not offer, or a role is picked outside a
            server, none of which Discord sends, or as :func:`click` raises.
        RuntimeError: the installed discord.py cannot read the picks this
            helper builds, or as :func:`click` raises.
    """
    _check_raise_errors("pick", raise_errors)
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)):
        raise TypeError(
            f"pick() values must be a list or tuple, got {type(values).__name__}; "
            f"pass one value as [{values!r}]."
        )
    item = _control_for("pick", view, control)
    if not isinstance(item, BaseSelect):
        kind = "button" if isinstance(_button_of(item), discord.ui.Button) else type(item).__name__
        hint = " Use click() for a button." if kind == "button" else ""
        raise TypeError(f"pick() picks from a select; {control!r} is a {kind}.{hint}")
    _shown_on_message("pick", view, item)
    data = {"component_type": item.type.value}
    kinds = next((k for cls, k in _RESOLVED_KINDS.items() if isinstance(item, cls)), None)
    if kinds is None:
        for value in values:
            if not isinstance(value, str):
                raise TypeError(
                    f"pick() values of a string select are the strings Discord sends, got "
                    f"{type(value).__name__} {value!r}: pass the option's value as text."
                )
        data["values"] = list(values)
    else:
        for value in values:
            _kind_of(item, value, kinds, _in_a_server(view))
    if len({_picked_id(v) for v in values}) != len(values):
        raise ValueError(
            f"pick() values name a value twice ({list(values)!r}); Discord never does."
        )
    interaction = _click_interaction(
        view, item, user_id, permissions, client, data, app_permissions
    )
    if kinds is not None:
        _resolve_picks(interaction, item, values, kinds, _in_a_server(view))
    return await _deliver_click(view, item, interaction, raise_errors)


def _picked_id(value):
    """The id a picked value stands for, for the duplicate check; a string select's value as it is."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    return getattr(value, "id", value)


# The StubClient a pick resolves into for each other client a click carries.
_RESOLVING_CLIENTS = _WeakIdentityMap()


def _resolving_client(client) -> StubClient:
    """The client whose cache a pick resolves into.

    The click's own when it is a :class:`StubClient`. Any other client (a
    ``commands.Bot`` a test built for ``is_owner()``) never connected, so its
    ``fetch_channel()`` fails inside discord.py: a stub kept for it holds the
    cache instead, while ``interaction.client`` stays the test's own.
    """
    if isinstance(client, StubClient):
        return client
    if client is None:
        return StubClient()
    kept = _RESOLVING_CLIENTS.get(client)
    if kept is None:
        kept = _RESOLVING_CLIENTS.setdefault(client, StubClient())
    return kept


def _picks_as_resolved(owner: str, interaction, item, picks, in_server: bool) -> list:
    """``picks`` for a modal's typed ``item``, each id or default as the object it names.

    A ``discord.Object`` is read as an id of its kind, as :func:`pick` reads
    it. Any other object passes as it is, unless its class names a kind the
    select does not offer; a test's own double names none. What they name is
    built into the submission's own client when it carries a
    :class:`StubClient`.
    """
    kinds = next((k for cls, k in _RESOLVED_KINDS.items() if isinstance(item, cls)), None)
    named = []
    for value in picks:
        if isinstance(value, discord.SelectDefaultValue):
            kind = _CLASS_OF_DEFAULT.get(value.type)
            value = value.id if kind is None else discord.Object(value.id, type=kind)
            named.append(value)
        elif isinstance(value, discord.Object) or not hasattr(value, "id"):
            named.append(value)
        elif kinds is not None and _named_kind(value) is not None:
            _kind_of(item, value, kinds, in_server, owner)
    if len({_picked_id(v) for v in picks}) != len(picks):
        raise ValueError(
            f"{owner} values name a value twice ({list(picks)!r}); Discord never does."
        )
    if not named or kinds is None:
        return list(picks)
    carrier = interaction if isinstance(interaction, StubInteraction) else stub_interaction()
    for value in named:
        _kind_of(item, value, kinds, in_server, owner)
    held = carrier.data
    carrier.data = {}
    try:
        _resolve_picks(carrier, item, named, kinds, in_server, owner)
        found = Namespace._get_resolved_items(carrier, carrier.data["resolved"])
    finally:
        carrier.data = held
    built = {key.id: value for key, value in found.items()}
    return [
        (
            value
            if hasattr(value, "id")
            and not isinstance(value, (discord.SelectDefaultValue, discord.Object))
            else built[str(getattr(value, "id", value))]
        )
        for value in picks
    ]


# What a default of a typed select names; a channel's id is enough on its own.
_CLASS_OF_DEFAULT = {
    discord.SelectDefaultValueType.user: discord.User,
    discord.SelectDefaultValueType.role: discord.Role,
}


def _resolve_picks(
    interaction, item, values, kinds, in_server: bool, owner: str = "pick()"
) -> None:
    """Give ``interaction`` the resolved data Discord sends with a typed select's pick."""
    client = _resolving_client(interaction.client)
    state = client._connection
    interaction._state = state
    guild = interaction.guild
    if interaction.guild_id is not None and not isinstance(guild, discord.Guild):
        with _read_by_discord_py("the server the pick came from"):
            guild = _cached_server(state, interaction.guild_id, interaction.app_permissions)
        interaction.guild = guild
    resolved: dict = {}
    for value in values:
        kind = _kind_of(item, value, kinds, in_server, owner)
        snowflake = str(value if isinstance(value, int) else value.id)
        name = getattr(value, "name", None)
        if kind == "users":
            resolved.setdefault("users", {})[snowflake] = {
                "id": snowflake,
                "username": name or f"user{snowflake}",
                "discriminator": "0",
                "avatar": None,
                "global_name": getattr(value, "global_name", None),
            }
            if guild is not None:
                resolved.setdefault("members", {})[snowflake] = {
                    "roles": [],
                    "joined_at": None,
                    "deaf": False,
                    "mute": False,
                    "flags": 0,
                }
        elif kind == "roles":
            resolved.setdefault("roles", {})[snowflake] = {
                "id": snowflake,
                "name": name or f"role{snowflake}",
                "color": 0,
                "colors": {"primary_color": 0},
                "hoist": False,
                "position": 1,
                "permissions": "0",
                "managed": False,
                "mentionable": False,
                "flags": 0,
            }
        else:
            offered = [t.value for t in getattr(item, "channel_types", None) or ()]
            possible = _channel_types_of(value)
            if possible is None:
                # An id alone names no type; take one the select offers.
                possible = offered or [discord.ChannelType.text.value]
            elif offered:
                fits = [t for t in possible if t in offered]
                if not fits:
                    raise ValueError(
                        f"{owner} was given {value!r}, a "
                        f"{' or '.join(discord.ChannelType(t).name for t in possible)} channel, "
                        f"for a select offering only "
                        f"{', '.join(discord.ChannelType(t).name for t in offered)} channels; "
                        f"Discord never sends it."
                    )
                possible = fits
            channel_type = possible[0]
            payload = {
                "id": snowflake,
                "type": channel_type,
                "name": name or f"channel{snowflake}",
                "permissions": "0",
            }
            if channel_type in (10, 11, 12):
                payload.update(
                    parent_id=str(getattr(value, "parent_id", None) or _STUB_PARENT_ID),
                    owner_id=str(getattr(value, "owner_id", None) or 0),
                    member_count=getattr(value, "member_count", None) or 0,
                    message_count=getattr(value, "message_count", None) or 0,
                    thread_metadata={
                        "archived": False,
                        "auto_archive_duration": 60,
                        "archive_timestamp": discord.utils.utcnow().isoformat(),
                        "locked": False,
                    },
                )
            resolved.setdefault("channels", {})[snowflake] = payload
            if guild is not None:
                # A bot with the guilds intent has the channel cached, so resolve()
                # finds it, as on Discord; StubClient.fetch_channel() answers fetch()
                # from the same cache.
                with _read_by_discord_py("the picked channel"):
                    _cache_channel(state, guild, value, payload)
    interaction.data["values"] = [str(_picked_id(v)) for v in values]
    interaction.data["resolved"] = resolved
    # discord.py reads this inside an `except KeyError` that quietly hands the
    # callback raw ids instead. Reading it here first makes a payload a newer
    # discord.py reads more from fail at the pick.
    try:
        Namespace._get_resolved_items(interaction, resolved)
    except KeyError as error:
        raise RuntimeError(
            f"{owner} built resolved data this discord.py cannot read (missing {error}); "
            f"the callback would get raw ids instead of objects."
        ) from error


# The channel type each channel class stands for, read off a discord.Object's type=.
# A class stands for every type discord.py builds it for: a news channel is a TextChannel.
_CHANNEL_TYPES_BY_CLASS = (
    (discord.TextChannel, (discord.ChannelType.text, discord.ChannelType.news)),
    (discord.VoiceChannel, (discord.ChannelType.voice,)),
    (discord.StageChannel, (discord.ChannelType.stage_voice,)),
    (discord.ForumChannel, (discord.ChannelType.forum, discord.ChannelType.media)),
    (discord.CategoryChannel, (discord.ChannelType.category,)),
    (
        discord.Thread,
        (
            discord.ChannelType.public_thread,
            discord.ChannelType.private_thread,
            discord.ChannelType.news_thread,
        ),
    ),
)


def _channel_types_of(value):
    """The channel types ``value`` can be, or ``None`` for an id or an object naming none."""
    if isinstance(value, discord.Object):
        return next(
            (
                [t.value for t in types]
                for cls, types in _CHANNEL_TYPES_BY_CLASS
                if issubclass(value.type, cls)
            ),
            None,
        )
    found = getattr(getattr(value, "type", None), "value", None)
    return None if found is None else [found]


# The kinds an object names, as Discord resolves them.
_KINDS_BY_CLASS = (
    ("roles", (discord.Role,)),
    ("users", (discord.User, discord.Member, discord.ClientUser)),
    (
        "channels",
        (
            discord.abc.GuildChannel,
            discord.Thread,
            discord.app_commands.AppCommandChannel,
            discord.app_commands.AppCommandThread,
        ),
    ),
)


def _named_kind(value) -> Optional[str]:
    """The resolved collection ``value``'s class belongs in, or ``None`` for an id or a class of a test's own."""
    # discord.Object names its kind through type=, as discord.Object(id, type=discord.Role).
    named = value.type if isinstance(value, discord.Object) else type(value)
    return next(
        (
            kind
            for kind, classes in _KINDS_BY_CLASS
            if isinstance(named, type) and issubclass(named, classes)
        ),
        None,
    )


def _kind_of(item, value, kinds, in_server: bool, owner: str = "pick()") -> str:
    """Which resolved collection ``value`` belongs in for ``item``."""
    if isinstance(value, bool) or not (isinstance(value, int) or hasattr(value, "id")):
        raise TypeError(
            f"{owner} values of a {type(item).__name__} are the picked objects or their ids, got "
            f"{type(value).__name__} {value!r}."
        )
    kind = _named_kind(value)
    if kind is None:
        if len(kinds) > 1:
            raise TypeError(
                f"{owner} values of a MentionableSelect are users, members, or roles, since an id "
                f"alone names no kind; got {type(value).__name__} {value!r}. Pass "
                f"discord.Object(id, type=discord.Role) for a role by id."
            )
        kind = kinds[0]
    elif kind not in kinds:
        raise TypeError(
            f"{owner} was given {value!r}, one of the {kind}, for a {type(item).__name__}, which "
            f"offers only {' and '.join(kinds)}; Discord never sends it."
        )
    if kind == "roles" and not in_server:
        raise ValueError(
            f"{owner} was given the role {value!r} outside a server: roles belong to a server, "
            f"so Discord offers none there."
        )
    return kind


# The bot's own user and the role holding its permissions, in every stub server.
_STUB_BOT_ID = 900000000000000001
_STUB_BOT_ROLE_ID = 900000000000000002
# The channel a picked thread sits in when the test names none.
_STUB_PARENT_ID = 900000000000000003

# What discord.py reads off a guild channel beyond its id, type, and name.
_CHANNEL_DEFAULTS = {
    "position": 0,
    "permission_overwrites": [],
    "nsfw": False,
    "parent_id": None,
    "topic": None,
    "last_message_id": None,
    "rate_limit_per_user": 0,
    "bitrate": 64000,
    "user_limit": 0,
    "rtc_region": None,
    "video_quality_mode": 1,
    "flags": 0,
    "available_tags": [],
    "default_reaction_emoji": None,
    "default_sort_order": None,
    "default_forum_layout": 0,
    "default_thread_rate_limit_per_user": 0,
    "default_auto_archive_duration": 60,
}


def _role_data(role_id: int, name: str, permissions: discord.Permissions) -> dict:
    return {
        "id": str(role_id),
        "name": name,
        "color": 0,
        "colors": {"primary_color": 0},
        "hoist": False,
        "position": 0 if name == "@everyone" else 1,
        "permissions": str(permissions.value),
        "managed": False,
        "mentionable": False,
        "flags": 0,
    }


def _cached_server(state, guild_id: int, app_permissions: discord.Permissions) -> discord.Guild:
    """The server a pick came from, in the client's cache, as a bot's cache holds it.

    The server has its ``@everyone`` role with no permissions, and the bot's
    own member (``guild.me``) holding a role with ``app_permissions``, so
    ``channel.permissions_for(guild.me)`` answers as Discord does for those
    permissions. A server already cached is kept, its bot role given
    ``app_permissions``.
    """
    guild = state._get_guild(guild_id)
    if guild is None:
        guild = discord.Guild(
            data={
                "id": str(guild_id),
                "name": "Stub Server",
                "roles": [_role_data(guild_id, "@everyone", discord.Permissions.none())],
                "emojis": [],
                "stickers": [],
                "features": [],
                "verification_level": 0,
                "default_message_notifications": 0,
                "explicit_content_filter": 0,
                "mfa_level": 0,
                "nsfw_level": 0,
                "premium_tier": 0,
                "preferred_locale": "en-US",
                "owner_id": "0",
            },
            state=state,
        )
        state._add_guild(guild)
    if state.user is None:
        state.user = discord.ClientUser(
            state=state,
            data={
                "id": str(_STUB_BOT_ID),
                "username": "Stub Bot",
                "discriminator": "0",
                "avatar": None,
                "bot": True,
            },
        )
    role = guild.get_role(_STUB_BOT_ROLE_ID)
    if role is None:
        role = discord.Role(
            guild=guild,
            state=state,
            data=_role_data(_STUB_BOT_ROLE_ID, "Stub Bot", app_permissions),
        )
        guild._add_role(role)
    else:
        role._permissions = app_permissions.value
    if guild.get_member(state.self_id) is None:
        guild._add_member(
            discord.Member(
                data={
                    "user": {
                        "id": str(state.self_id),
                        "username": state.user.name,
                        "discriminator": "0",
                        "avatar": None,
                        "bot": True,
                    },
                    "roles": [str(_STUB_BOT_ROLE_ID)],
                    "joined_at": None,
                    "deaf": False,
                    "mute": False,
                    "flags": 0,
                },
                guild=guild,
                state=state,
            )
        )
    return guild


def _cache_channel(state, guild: discord.Guild, value, payload: dict) -> None:
    """Put a picked channel in guild's cache: the object a test passed, else one built from payload.

    A thread's parent is cached with it, as a bot holding the thread holds
    the channel it sits in; permissions_for() reads the parent's.
    """
    channel_id = int(payload["id"])
    if guild.get_channel_or_thread(channel_id) is not None:
        return
    if isinstance(value, (discord.Thread, discord.abc.GuildChannel)) and value.guild is guild:
        if isinstance(value, discord.Thread):
            guild._add_thread(value)
        else:
            guild._add_channel(value)
        return
    if payload["type"] in (10, 11, 12):
        parent_id = int(payload["parent_id"])
        if guild.get_channel(parent_id) is None:
            parent = {"id": str(parent_id), "type": 0, "name": f"channel{parent_id}"}
            _cache_channel(state, guild, None, parent)
        guild._add_thread(
            discord.Thread(guild=guild, state=state, data={**payload, "guild_id": str(guild.id)})
        )
        return
    cls, _ = discord.channel._guild_channel_factory(payload["type"])
    data = {**_CHANNEL_DEFAULTS, **payload, "guild_id": str(guild.id)}
    guild._add_channel(cls(state=state, guild=guild, data=data))


def visible_text(view) -> str:
    """Return the text of a V2 screen or a modal: each ``TextDisplay``, joined by newlines.

    Reads the view as it is now, cards and sections included, top to bottom.
    A modal's text is its title, its ``TextDisplay`` parts, and the label and
    description over each input.
    The words on buttons, selects, and pictures are left out: :func:`click`
    finds a button by its label::

        from cascadeui.testing import click, visible_text

        await click(view, "Save")
        assert "Saved" in visible_text(view)

    ``view`` is a ``LayoutView``, a modal, or one component of either, such
    as a card a helper of yours returns.

    Raises:
        TypeError: ``view`` is none of them. A V1 view holds no text: it is in
            the embeds sent beside it.
    """
    if not isinstance(view, (discord.ui.LayoutView, discord.ui.Modal, discord.ui.Item)):
        hint = (
            "a V1 view's text is in its message's content and embeds"
            if isinstance(view, BaseView)
            else (
                "put the input in a Modal and pass that"
                if hasattr(view, "_create_discord_component")
                else "pass a LayoutView, a modal, or a component of one"
            )
        )
        raise TypeError(
            f"visible_text() reads a V2 view or a modal, got {type(view).__name__}: {hint}."
        )
    walk = getattr(view, "walk_children", tuple)
    parts = [view, *walk()]
    lines = [view.title] if isinstance(view, discord.ui.Modal) else []
    for part in parts:
        if isinstance(part, discord.ui.TextDisplay):
            lines.append(part.content)
        elif isinstance(part, discord.ui.Label):
            lines += [text for text in (part.text, part.description) if text]
        elif isinstance(part, discord.ui.TextInput) and part._underlying.label:
            # A raw one shows its own. Read under discord.py's property, which warns.
            lines.append(part._underlying.label)
    return "\n".join(lines)


async def pushed(parent, view_or_class, *, rebuild=None, permissions=None, **kwargs):
    """Push ``view_or_class`` from the sent view ``parent`` and return the view it shows.

    The push is the real one, made from a click by ``parent``'s owner on
    ``parent``'s message, as a button that pushes makes it, so the new view
    has the navigation stack, the session, and the Back button production
    gives it, and its ``on_load()`` runs as on Discord::

        from cascadeui.testing import pushed

        detail = await pushed(hub, DetailView, item_id=7)
        assert detail.message is hub.message

    ``view_or_class`` and ``rebuild`` are what ``push()`` takes, and
    ``kwargs`` go to the new view's constructor. ``permissions`` is what the
    person pushing holds, as :func:`click` takes it: a screen with
    ``required_permissions`` opens only for someone who holds them. The
    click comes from ``parent``'s server, through its client. The call
    returns once the push and the store's notifications to other views have
    finished.

    Raises:
        TypeError: ``parent`` is not a CascadeUI view, or ``permissions`` is
            not what :func:`stub_interaction` takes.
        RuntimeError: ``parent`` has no message, the person lacks a
            permission the new view requires, or as ``push()`` raises.
    """
    from .views.base import _StatefulMixin

    if not isinstance(parent, _StatefulMixin):
        raise TypeError(f"pushed() takes a CascadeUI view, got {type(parent).__name__}.")
    if parent._message is None:
        raise RuntimeError(
            "pushed() needs a parent on a message, as a push edits the message it shows. "
            "Send the parent first, or give it one with view.message = stub_message()."
        )
    if permissions is not None and isinstance(view_or_class, type):
        from .utils.hooks import _read_signature

        for base in view_or_class.__mro__:
            init = vars(base).get("__init__")
            if init is not None and "permissions" in _read_signature(init).parameters:
                raise TypeError(
                    f"pushed(permissions=) is what the person pushing holds, and "
                    f"{view_or_class.__name__} takes a keyword of that name too.\n"
                    f"  Fix: build the view yourself and push it, as in "
                    f"pushed(parent, {view_or_class.__name__}(permissions=...))."
                )
    interaction = _press_on(parent, None, permissions, None, None)
    view = await parent.push(view_or_class, interaction, rebuild=rebuild, **kwargs)
    await parent.state_store._flush_notifications()
    if view._denied:
        # push() hands the screen back unopened, and every check a test makes on it
        # would read a screen Discord never showed.
        needed = ", ".join(name for name, held in view.required_permissions if held)
        raise RuntimeError(
            f"pushed() did not open {type(view).__name__}: it requires {needed}, and the "
            f"person pushing it does not hold that.\n"
            f"  Fix: pass permissions=discord.Permissions(...) holding it. To test the "
            f"refusal itself, click() the button that pushes."
        )
    return view


def cooldown_key(component) -> Optional[str]:
    """The name :func:`~cascadeui.with_cooldown` keeps ``component``'s deadline under.

    ``None`` when the control is not wrapped. Two controls with one name
    share a deadline, so a test checks that a family of controls meant to
    share one does, and that controls meant to be apart do not::

        from cascadeui.testing import cooldown_key

        assert {cooldown_key(select) for select in selects} == {"drift"}

    The name is the ``key=`` given, else the control's own ``custom_id``,
    else its callback's qualified name.

    Raises:
        TypeError: ``component`` is not a ``discord.ui.Item``.
    """
    if not isinstance(component, discord.ui.Item):
        raise TypeError(
            f"cooldown_key() takes a component, got {type(component).__name__}: pass the "
            f"control with_cooldown wrapped."
        )
    return vars(component).get("_cascadeui_cooldown_key")


async def flush_notifications(store=None) -> None:
    """Wait for the state notifications other views are running in the background.

    ``dispatch()`` runs the render of the view that dispatched before it
    returns and every other subscriber on a task of its own, so a test that
    checks what another view did waits for those first::

        from cascadeui.testing import flush_notifications

        await panel.dispatch("SCORE_ADDED", {"points": 3})
        await flush_notifications()
        assert scoreboard.total == 3

    It waits for the notifications started when it is called. One of those
    that dispatches again starts tasks of its own, which a second call waits
    for. ``store`` defaults to the library's store.

    Raises:
        TypeError: ``store`` is not a ``StateStore``.
    """
    from .state.singleton import get_store
    from .state.store import StateStore

    if store is None:
        store = get_store()
    elif not isinstance(store, StateStore):
        raise TypeError(
            f"flush_notifications() store must be a StateStore, got {type(store).__name__}."
        )
    await store._flush_notifications()


async def build_as_restored(
    view_class,
    persistence_key: str,
    *,
    bot: Optional[discord.Client] = None,
    user_id: Optional[int] = None,
    guild_id: Optional[int] = None,
    **kwargs,
):
    """Build a persistent panel the way a restart's restore builds it, offline.

    Runs the restore's own steps in its order: the class built from the saved
    arguments (``kwargs``, with the ones a saved row never holds dropped), the
    owner and guild the row recorded, a V2 panel nothing has drawn yet drawn
    from its ``build_ui()``, its custom_ids checked, then ``on_bind(bot)``. A
    test of what a restarted panel shows, or of a ``build_ui()`` that reads
    something only ``on_bind()`` supplies (it runs before ``on_bind()`` here,
    as at a restart), needs no bot connection::

        from cascadeui.testing import build_as_restored, stub_client

        view = await build_as_restored(TicketPanel, "tickets", bot=stub_client())
        view.validate()   # the tree a restarted panel routes clicks to

    The panel is not registered and has no message. Set ``view.message`` to a
    :func:`stub_message` to click or pick on it as people do before its first
    redraw, when the message still shows the run before. ``on_restore()``,
    which a restart runs once the bot is ready, is not run; call it to test a
    redraw.

    Raises:
        TypeError: ``view_class`` is not a persistent view class.
    """
    from .persistence.manager import _ready_as_restored, _restorable_kwargs
    from .utils.hooks import await_maybe
    from .views.persistent import _PersistentMixin

    if not (isinstance(view_class, type) and issubclass(view_class, _PersistentMixin)):
        raise TypeError(
            f"build_as_restored() takes a persistent view class, got {view_class!r}: only "
            f"persistent panels are restored."
        )
    view = view_class(persistence_key=persistence_key, **_restorable_kwargs(kwargs))
    try:
        await _ready_as_restored(view, user_id=user_id, guild_id=guild_id)
        if bot is not None:
            # Stored where the restore stores it, so a class whose public
            # ``bot`` is read-only builds here as it does at a restart.
            view._bot = view._checked_bot(bot)
            await await_maybe(view.on_bind(bot))
    except GeneratorExit:
        raise
    except BaseException:
        # As the restore's rollback: a panel no caller received keeps nothing.
        view.state_store._unsubscribe(view.id)
        view.state_store._undo_enabled_views.pop(view.id, None)
        view.task_manager._cancel_for_teardown(view.id, keep_caller=True)
        view.stop()
        raise
    return view
