# // ========================================( Modules )======================================== // #


import datetime
import inspect
import itertools
from types import SimpleNamespace
from typing import Optional

import discord
from discord.components import _component_factory
from discord.ui.view import BaseView

from .utils.guards import _MESSAGE_MAX_EMBEDS
from .utils.overrides import check_private_names
from .utils.responses import _INTERACTION_TOKEN_SECONDS

__all__ = [
    "StubClient",
    "StubInteraction",
    "StubMessage",
    "build_as_restored",
    "flush_notifications",
    "stub_client",
    "stub_interaction",
    "stub_message",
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


def _unknown_message() -> discord.NotFound:
    """The error Discord returns for a message that does not exist."""
    return discord.NotFound(_MissingMessage(), {"code": 10008, "message": "Unknown Message"})


# // ========================================( Classes )======================================== // #


class _MissingMessage:
    """The HTTP response Discord sends for a message that does not exist."""

    status = 404
    reason = "Not Found"


class StubMessage(discord.Message):
    """A message that records each edit instead of sending it.

    A ``discord.Message``, so code that checks for one accepts it, built with
    no connection. ``edits`` collects the keywords of each edit, by whatever
    route it reached the message: its own ``edit()``, or an interaction's
    ``response.edit_message()`` or ``edit_original_response()`` that edits it.
    ``content``, ``embeds``, and ``components`` show what the message holds
    now, ``components`` as discord.py builds them from the view sent or
    edited in. It keeps no uploads: ``attachments`` stays empty.

    ``delete()`` sets ``deleted``, and from then on ``edit()``, ``delete()``,
    and ``fetch()`` raise ``discord.NotFound`` (code 10008), as Discord does
    for a deleted message. ``fetch()`` returns the message itself. Other
    ``discord.Message`` methods need a connection and raise.
    """

    __slots__ = ("edits", "deleted")

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        check_private_names(cls)

    def __init__(
        self, channel_id: Optional[int] = None, guild_id: Optional[int] = 2, *, ephemeral=False
    ) -> None:
        self.id = next(_MESSAGE_IDS)
        self.channel = None if channel_id is None else discord.Object(id=channel_id)
        self.guild = None if guild_id is None else discord.Object(id=guild_id)
        self.flags = discord.MessageFlags(ephemeral=bool(ephemeral))
        self.content = ""
        self.embeds = []
        self.attachments = []
        self.components = []
        self.edits: list = []
        self.deleted = False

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
        if view is None and "view" in kwargs:
            self.components = []
        elif isinstance(view, BaseView):
            # Only a discord.py view is drawn; a stand-in a test passes is recorded alone.
            drawn = [_component_factory(d) for d in view.to_components()]
            self.components = [c for c in drawn if c is not None]
            # discord.py sends a V2 view's flag with it, and Discord keeps it.
            if view.has_components_v2():
                self.flags.components_v2 = True

    def _apply(self, kwargs: dict) -> None:
        self._check_present()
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

    Construction opens no connection and needs no token.
    """

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        check_private_names(cls)

    def __init__(self) -> None:
        # discord.py warns on every client built without the guilds intent;
        # nothing connects, so the intent costs nothing here.
        super().__init__(intents=discord.Intents(guilds=True))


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
            clicked._check_present()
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
    no guild cache offline, so ``guild`` is ``None`` and ``guild_id``
    carries the id. ``type`` is a modal submission and
    ``message`` is ``None``, the shape of a modal opened from a slash
    command; set both to stand in for a click on a view's message. With
    no reply and ``message`` unset, the original response is unknown, as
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

    def __init__(self, user_id: int = 1, guild_id: Optional[int] = 2) -> None:
        self.id = next(_INTERACTION_IDS)
        self.response = StubResponse(self)
        self.followup = StubFollowup(self)
        self.user = discord.Object(id=user_id)
        self.guild_id = guild_id
        self.guild = None
        self.channel_id = None
        self.client = None
        self.type = discord.InteractionType.modal_submit
        self.message = None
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
        posted = StubMessage(self.channel_id, self.guild_id, ephemeral=kwargs.get("ephemeral"))
        view = kwargs.get("view")
        posted.flags.components_v2 = isinstance(view, BaseView) and view.has_components_v2()
        posted._show({"content": content, **kwargs})
        return posted

    def _original(self):
        # A reply (or a defer's loading message) is the original response;
        # with none, the message the interaction came from is, as for a click
        # answered with an update. A deleted one is gone, as Discord reports it.
        original = self._replied if self._replied is not None else self.message
        if original is None or (original is self._replied and original.deleted):
            raise _unknown_message()
        return original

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


# // ========================================( Functions )======================================== // #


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


def stub_interaction(user_id: int = 1, guild_id: Optional[int] = 2) -> StubInteraction:
    """Return a :class:`StubInteraction` for driving a seam offline.

    The double :meth:`cascadeui.Modal.submit` expects. It records what is
    said rather than sending it, so a validator rejection is assertable
    without a Discord connection::

        from cascadeui.testing import stub_interaction

        interaction = stub_interaction()
        assert await modal.submit(interaction, {"Name": "ab"}) is False
        assert "at least 3" in interaction.replies[0]
    """
    return StubInteraction(user_id=user_id, guild_id=guild_id)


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
    arguments (``kwargs``, with the ones a saved row never holds dropped), a V2
    panel nothing has drawn yet drawn from its ``build_ui()``, its custom_ids
    checked, then the owner and guild the row recorded and ``on_bind(bot)``. A
    test of what a restarted panel shows, or of a ``build_ui()`` that reads
    something only ``on_bind()`` supplies (it runs before ``on_bind()`` here,
    as at a restart), needs no bot connection::

        from cascadeui.testing import build_as_restored, stub_client

        view = await build_as_restored(TicketPanel, "tickets", bot=stub_client())
        view.validate()   # the tree a restarted panel routes clicks to

    The panel is not registered and has no message. ``on_restore()``, which a
    restart runs once the bot is ready, is not run; call it to test a redraw.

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
        await _ready_as_restored(view)
        if user_id is not None:
            view.user_id = user_id
        if guild_id is not None:
            view.guild_id = guild_id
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
