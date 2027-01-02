# // ========================================( Modules )======================================== // #


import asyncio
import collections
import contextlib
import datetime
import functools
import logging
import time
import weakref
from contextvars import ContextVar
from typing import Any, Callable, Collection, List, Optional, Tuple

import aiohttp
import discord

from .errors import _explain
from .guards import _check_modal_items
from .tasks import _acquires_at_once, _bounded_wait, _destroyed, _reset_var

logger = logging.getLogger(__name__)

# The connection failed. aiohttp wraps most socket errors in ``ClientError``, and
# discord.py raises one that reaches it bare (a reset, a broken pipe) as it came.
# Not ``OSError``: ``ServerDisconnectedError`` is none, and a missing file is one.
_CONNECTION_ERRORS = (aiohttp.ClientError, ConnectionError)

# A request Discord gave no answer to: the connection failed, or aiohttp's total
# timeout ran out, which raises a plain ``asyncio.TimeoutError`` that discord.py
# passes on. aiohttp's connect and read timeouts are ``ClientError`` as well.
_TRANSPORT_ERRORS = (*_CONNECTION_ERRORS, asyncio.TimeoutError)

# Every way a Discord call reports that it did not land (see the API reference).
# The library's own bounds raise ``asyncio.TimeoutError`` too, so a ``try`` that
# answers a bound differently catches it before this tuple; the invariant tests
# refuse a timeout clause the tuple would shadow. ``InteractionResponded`` is
# caught on its own.
DISCORD_CALL_ERRORS = (discord.HTTPException, discord.RateLimited, *_TRANSPORT_ERRORS)

# Discord drops an interaction left unacknowledged this long after creation.
ACK_DEADLINE_SECONDS = 3.0

# The interactions (by object identity) the library showed something inside a
# _collect_replies() block, or None outside one: a reply, a followup, or an
# edit answering the click. A followup or an edit after the ack leaves the
# response type at the defer, so this is the only record its user saw one.
# Every open block's set, outermost first, so a reply counts in each at once.
_REPLIES: ContextVar[Tuple[set, ...]] = ContextVar("cascadeui_replies", default=())

# A one-item list while a component's callback runs, or None outside one. A
# drop the library makes inside the callback sets it: the click applied
# nothing, so the component records no COMPONENT_INTERACTION for it.
_DROPPED: ContextVar[Optional[list]] = ContextVar("cascadeui_dropped", default=None)

# Views whose one-request answer stalled inside a _collect_stalled_renders()
# block, keyed by id() to the keywords and number of each stalled refresh.
_STALLED: ContextVar[Optional[dict]] = ContextVar("cascadeui_stalled_renders", default=None)

# Views, keyed by id(), whose render skipped an unchanged tree inside a
# _collect_skipped_answers() block while it could have answered the interaction.
_SKIPPED_ANSWERS: ContextVar[Optional[dict]] = ContextVar("cascadeui_skipped_answers", default=None)

# Interactions, keyed by id(), that still owe a select pick its view's render
# inside an _owing_pick() block: (interaction, view, render number, baseline,
# picked_by, settled). The entry holds its interaction because a task the
# callback starts keeps the mapping past the interaction, and a later
# interaction can reuse the id.
_OWED_PICKS: ContextVar[Optional[dict]] = ContextVar("cascadeui_owed_picks", default=None)

# Interactions, keyed by id(), whose reply through respond_safe() or a send is
# on its way. discord.py sets the response type only once a request returns,
# so until then navigation cannot tell this reply from a defer that answered.
_REPLIES_ON_THEIR_WAY: dict = {}

# Interaction ids whose reply never came back (the transport failed, or a
# cancel cut it off), each with the monotonic time its token expires:
# Discord may be showing the reply, and the response type stays unset.
_REPLIES_NEVER_BACK: dict = {}

# How long an interaction's token lets the original response be edited.
_INTERACTION_TOKEN_SECONDS = 900.0


def _age(interaction) -> Optional[float]:
    """Seconds since Discord created ``interaction``, or None when it carries no creation time.

    ``created_at`` is decoded from the interaction's snowflake, so it is
    Discord's clock: one here running behind it reads the interaction as
    newer than it is, and one running ahead reads it as older.
    """
    created = getattr(interaction, "created_at", None)
    if not isinstance(created, datetime.datetime):
        return None
    return (discord.utils.utcnow() - created).total_seconds()


# How long a click's arrival age counts toward the host's clock offset.
_CLOCK_WINDOW_SECONDS = 600.0

# Click arrival ages as (monotonic time, age), each younger than the one after
# it, so the front is the smallest age still inside the window.
_recent_ages: collections.deque = collections.deque()

# The host clock's distance from the monotonic one at the last click, and how far
# it may drift between two before it counts as having been set.
_clock_base: Optional[float] = None
_CLOCK_STEP_SECONDS = 0.5


def _note_click_age(raw: float) -> None:
    """Remember the age a click arrived with, for :func:`_clock_offset`.

    Ages read before the host's clock was set (a time sync, a resume from sleep)
    say nothing of it now, and kept, they would make every click read that many
    seconds older for the rest of the window, so they are dropped.
    """
    global _clock_base
    base = time.time() - time.monotonic()
    if _clock_base is not None and abs(base - _clock_base) > _CLOCK_STEP_SECONDS:
        _recent_ages.clear()
    _clock_base = base
    while _recent_ages and _recent_ages[-1][1] >= raw:
        _recent_ages.pop()
    _recent_ages.append((time.monotonic(), raw))


def _clock_offset() -> float:
    """How far this host's clock reads ahead of Discord's, from the clicks of the last ten minutes.

    The smallest age a click arrived with: a click handled at once is almost all
    clock difference, plus the quickest delivery, so ages corrected by it count
    a click's wait a little short and never long. ``0.0`` before any click.
    """
    cutoff = time.monotonic() - _CLOCK_WINDOW_SECONDS
    while _recent_ages and _recent_ages[0][0] < cutoff:
        _recent_ages.popleft()
    return _recent_ages[0][1] if _recent_ages else 0.0


def _token_expiry(interaction) -> float:
    """When ``interaction``'s token stops working, on the monotonic clock.

    The token's life is counted from the interaction's creation. The cap at
    a full token keeps a clock running behind Discord's from reading past
    the token's end by more than the clocks differ.
    """
    now = time.monotonic()
    age = _age(interaction)
    if age is None:
        return now + _INTERACTION_TOKEN_SECONDS
    # The time left first: added to the clock and then taken off, a full token
    # can round to just past ``now``, and an expired one reads as working.
    return now + (_INTERACTION_TOKEN_SECONDS - min(max(age, 0.0), _INTERACTION_TOKEN_SECONDS))


def _delay_left(interaction, delay: float, since: Optional[float] = None) -> float:
    """What is left of ``delay``, counted from when the person acted.

    That is the interaction's creation, or ``since`` (a loop time) when it is
    earlier or the interaction carries no creation time. Discord's 3 seconds
    start at the click, so time the interaction spent reaching the bot, or
    waiting on a busy event loop, comes out of the delay. The click's age
    teaches the clock offset (:func:`_clock_offset`) before it is read, so
    the first click a host sees counts from ``since``.
    """
    age = _age(interaction)
    if age is not None:
        _note_click_age(age)
    spent = 0.0 if age is None else age - _clock_offset()
    if since is not None:
        spent = max(spent, asyncio.get_running_loop().time() - since)
    return max(0.0, delay - max(spent, 0.0))


# Interaction ids whose public loading message ("... is thinking") an ack
# backstop put up, each with the monotonic time its token expires. Discord
# shows a command's first followup in that message's place, public whatever
# the followup asks, so a private reply takes it down first.
_LOADING_SHOWN: dict = {}

# The newest modal open_modal_safe() opened for each person, a weak reference
# keyed by user id. Discord shows one modal at a time on a device and sends
# nothing when one closes unsubmitted, so the next one this person opens
# replaces the one before. An earlier modal still open on a second device
# can no longer be submitted.
_NEWEST_MODAL: dict = {}

# // ========================================( Functions )======================================== // #


def validate_ack_delay(owner: str, name: str, value) -> None:
    """Reject an ack-backstop delay that cannot beat Discord's deadline.

    Every ``auto_defer_delay``-style attribute feeds :func:`ack_backstop`,
    which sleeps for the delay and then defers. A value at or past
    :data:`ACK_DEADLINE_SECONDS` sleeps past the moment Discord invalidates
    the interaction, so the backstop can never land and every callback
    slower than the deadline fails with nothing raised. Raising the delay
    is only useful below the deadline.
    """
    message = f"{owner}.{name} must be a positive number, got {value!r}"
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise TypeError(message)
    # NaN compares false to everything, so it fails here as well.
    if not value > 0:
        raise ValueError(message)
    if value >= ACK_DEADLINE_SECONDS:
        raise ValueError(
            f"{owner}.{name} must be under {ACK_DEADLINE_SECONDS} (Discord's interaction "
            f"acknowledgment deadline), got {value!r}"
        )


@contextlib.contextmanager
def _collect_replies(replied: Optional[set] = None):
    """Yield a set (``replied`` when given) gathering ``id()`` of each interaction answered in the block.

    A reply made inside a block inside another's counts in both as it is
    sent, so a hook's reply counts for the click it runs in while the hook
    is still running (a second click arriving then reads it).
    """
    if replied is None:
        replied = set()
    token = _REPLIES.set((*_REPLIES.get(), replied))
    try:
        yield replied
    finally:
        _reset_var(_REPLIES, token)


def _note_reply(interaction: discord.Interaction) -> None:
    for replied in _REPLIES.get():
        replied.add(id(interaction))


def _note_dropped() -> None:
    dropped = _DROPPED.get()
    if dropped is not None:
        dropped[0] = True


# Answers after which a component click's original response is the clicked
# message.
_MESSAGE_UPDATES = frozenset(
    {
        discord.InteractionResponseType.deferred_message_update,
        discord.InteractionResponseType.message_update,
    }
)


# Answers to a component click that change what its user sees. A deferral does
# not: a click deferred to update the message shows nothing until the edit.
_SHOWN_ANSWERS = frozenset(
    {
        discord.InteractionResponseType.channel_message,
        discord.InteractionResponseType.message_update,
        discord.InteractionResponseType.modal,
        discord.InteractionResponseType.launch_activity,
    }
)


def _answered_on_screen(interaction: discord.Interaction, replied: Collection[int] = ()) -> bool:
    """Whether ``interaction`` showed its user something: a reply, an edit, a modal, or an activity.

    The response type covers an answer to the interaction itself; ``replied``
    holds what the library sent after the ack, a followup or an edit, which
    leaves the type at the defer.
    """
    return (
        id(interaction) in replied or getattr(interaction.response, "type", None) in _SHOWN_ANSWERS
    )


def _answered_too_late(
    failure: BaseException, interaction: discord.Interaction, replied: Collection[int] = ()
) -> bool:
    """Whether a hook's answer through ``interaction.response`` failed only because the click was acknowledged.

    The library's acknowledgement (a click's timer, ``ack_first``, a defer
    earlier in the click) takes the response slot, so a hook answering through
    ``interaction.response`` afterwards gets ``InteractionResponded``, or
    Discord's 40060 while that acknowledgement is still on the wire. When
    nothing reached the person, the library answers in the hook's place.
    """
    if isinstance(failure, discord.InteractionResponded):
        late = True
    elif isinstance(failure, discord.HTTPException):
        late = failure.code == 40060
    else:
        late = False
    return late and not _answered_on_screen(interaction, replied)


@contextlib.contextmanager
def _collect_stalled_renders():
    """Yield a mapping gathering each view whose one-request answer stalled in the block."""
    stalled: dict = {}
    token = _STALLED.set(stalled)
    try:
        yield stalled
    finally:
        _reset_var(_STALLED, token)


def _note_stalled_render(view, kwargs: dict, seq: int) -> None:
    # Every one is kept: a later stall that carries no embed does not replace
    # an earlier one's.
    stalled = _STALLED.get()
    if stalled is not None:
        stalled.setdefault(id(view), (view, []))[1].append((kwargs, seq))


async def ship_stalled_renders(stalled: dict) -> None:
    """Ship the renders whose one-request answer stalled, through the view's message.

    The acting-view edit rides the interaction's acknowledgement, so a
    Discord response slow enough to threaten the 3s deadline is abandoned
    and the backstop acknowledges instead. Each abandoned render is then
    sent again through the view's message rather than waiting for the
    view's next render: after the interaction is answered, or, when the
    callback raised, before ``on_error`` answers it, since this edit does
    not use the response.

    Never raises: it runs in ``finally`` blocks, where a raise would replace
    the callback's own exception, so a failed send is logged instead.
    """
    for view, renders in stalled.values():
        for kwargs, seq in renders:
            try:
                await view._ship_stalled_render(kwargs, seq)
            except DISCORD_CALL_ERRORS as exc:
                logger.warning(
                    f"Could not send the stalled render of {type(view).__name__} again: "
                    f"{describe_discord_error(exc)}"
                )
            except Exception:
                logger.warning(
                    f"Could not send the stalled render of {type(view).__name__} again",
                    exc_info=True,
                )


@contextlib.contextmanager
def _collect_skipped_answers():
    """Yield a mapping gathering each view whose answering render was skipped in the block."""
    skipped: dict = {}
    token = _SKIPPED_ANSWERS.set(skipped)
    try:
        yield skipped
    finally:
        _reset_var(_SKIPPED_ANSWERS, token)


@contextlib.contextmanager
def _owing_pick(
    interaction,
    view,
    seq: Optional[int],
    *,
    baseline: Optional[int] = None,
    picked_by=None,
    settled: bool = False,
):
    """Mark ``interaction`` as owing ``view``'s render for a pick made at ``seq``.

    Inside the block, :func:`respond_safe` (and a send) answers the
    interaction with that render before its words, which then go out as a
    followup: the client shows a select pick until the message is edited, so
    a reply alone would leave a refused pick on screen. ``picked_by`` is the
    click that made the pick, ``baseline`` the digest of the tree while no
    code was changing it, and ``settled`` marks a block where no code of the
    pick's may still be changing it (see :func:`_answer_pick`). ``seq`` None
    marks nothing.
    """
    if seq is None:
        yield
        return
    entry = (interaction, view, seq, baseline, picked_by, settled)
    token = _OWED_PICKS.set({**(_OWED_PICKS.get() or {}), id(interaction): entry})
    try:
        yield
    finally:
        _reset_var(_OWED_PICKS, token)


def _owes_render(interaction) -> bool:
    """Whether a block around this code already owes ``interaction`` a pick's render."""
    entry = (_OWED_PICKS.get() or {}).get(id(interaction))
    return entry is not None and entry[0] is interaction


def _rebase_owed_pick(interaction, baseline: Optional[int]) -> None:
    """Give ``interaction``'s owed render a new ``baseline`` for the rest of its block.

    The mapping is the block's own (each block sets a fresh one), so the
    change ends with the block.
    """
    owed = _OWED_PICKS.get()
    entry = (owed or {}).get(id(interaction))
    if entry is not None and entry[0] is interaction:
        owed[id(interaction)] = (*entry[:3], baseline, *entry[4:])


def _interaction_id(interaction) -> Optional[int]:
    """The interaction's id, or ``None`` for a test double built without one.

    Every interaction Discord sends carries one; the records below are keyed
    by it, and a double without one is answered as if nothing were recorded.
    """
    return getattr(interaction, "id", None)


@contextlib.contextmanager
def _replying(interaction):
    """Mark ``interaction``'s reply as on its way for the length of the block.

    A reply the transport failed on, or a cancel cut off, may have reached
    Discord anyway, so it stays marked until the interaction's token expires.
    """
    _REPLIES_ON_THEIR_WAY[id(interaction)] = interaction
    try:
        yield
    except (asyncio.CancelledError, *_TRANSPORT_ERRORS):
        now = time.monotonic()
        for key in [key for key, expires in _REPLIES_NEVER_BACK.items() if expires <= now]:
            del _REPLIES_NEVER_BACK[key]
        if (key := _interaction_id(interaction)) is not None:
            _REPLIES_NEVER_BACK[key] = now + _INTERACTION_TOKEN_SECONDS
        raise
    finally:
        if _REPLIES_ON_THEIR_WAY.get(id(interaction)) is interaction:
            del _REPLIES_ON_THEIR_WAY[id(interaction)]


def _note_loading_shown(interaction: discord.Interaction) -> None:
    """Record that the library's own public defer of a command put up its loading message."""
    now = time.monotonic()
    for key in [key for key, expires in _LOADING_SHOWN.items() if expires <= now]:
        del _LOADING_SHOWN[key]
    if (key := _interaction_id(interaction)) is not None:
        _LOADING_SHOWN[key] = now + _INTERACTION_TOKEN_SECONDS


async def _take_down_loading(interaction: discord.Interaction) -> None:
    """Delete the public loading message the library's defer put up, before a private reply.

    Discord shows a command's first followup in place of its loading message,
    with the defer's visibility, so a private reply would post publicly. A
    followup sent once the loading message is gone takes its own flag. The
    message is read first and deleted only while it is still loading, since
    anything posted in its place since is a reply someone sent. A failure
    leaves the reply to go out as it would have.
    """
    if _LOADING_SHOWN.pop(_interaction_id(interaction), 0.0) <= time.monotonic():
        return
    await _delete_loading(interaction)


async def _delete_loading(interaction: discord.Interaction, *, private: bool = False) -> None:
    """Delete a command's loading message, only while it is one (a private one with ``private``)."""
    try:
        shown = await interaction.original_response()
        flags = getattr(shown, "flags", None)
        if not isinstance(flags, discord.MessageFlags) or not flags.loading:
            return
        if private or not flags.ephemeral:
            await interaction.delete_original_response()
    except (*DISCORD_CALL_ERRORS, discord.ClientException) as e:
        logger.debug(f"Could not take down the loading message: {describe_discord_error(e)}")


def _reply_on_its_way(interaction) -> bool:
    """Whether a reply the library sent to ``interaction`` has not come back.

    True while the reply is on its way, and after a reply the transport
    failed on or a cancel cut off, which Discord may be showing.
    """
    if _REPLIES_ON_THEIR_WAY.get(id(interaction)) is interaction:
        return True
    return _REPLIES_NEVER_BACK.get(_interaction_id(interaction), 0.0) > time.monotonic()


def _original_is_clicked(interaction) -> bool:
    """Whether an acknowledged click's original response is the message it was made on.

    A reply is the original response once sent, so an edit of it would
    overwrite the reply. An answer is recorded only when its request returns:
    with none recorded, another acknowledgement is on its way, which is the
    library's update unless a reply is.
    """
    answered = interaction.response.type
    return answered in _MESSAGE_UPDATES or (answered is None and not _reply_on_its_way(interaction))


async def _answer_owed_pick(interaction) -> Optional[dict]:
    """Answer ``interaction`` with the render a select pick it carries is owed.

    Returns the renders the answer stalled when no caller further out
    collects them, for the caller to send again once its own reply is out;
    else None. Called from a send of the pick's own view, the answer is a
    render of that view inside its send, which ships nothing (the send
    replaces the message the pick is on).
    """
    owed = (_OWED_PICKS.get() or {}).get(id(interaction))
    if owed is None or owed[0] is not interaction or interaction.response.is_done():
        return None
    _, view, seq, baseline, picked_by, settled = owed
    if _STALLED.get() is not None:
        await _answer_pick(view, seq, interaction, baseline, picked_by, settled)
        return None
    with _collect_stalled_renders() as stalled:
        await _answer_pick(view, seq, interaction, baseline, picked_by, settled)
    return stalled or None


def _note_skipped_answer(view, seq: int) -> None:
    # Keeps the first skip's render number: once a render of the view reaches
    # the message or stalls after that skip, the screen is already covered.
    skipped = _SKIPPED_ANSWERS.get()
    if skipped is not None:
        skipped.setdefault(id(view), (view, seq))


async def answer_with_skipped_render(
    skipped: dict, interaction: discord.Interaction, *, take_lock: bool = False
) -> None:
    """Answer ``interaction`` with the current render of a view that skipped it.

    A render whose tree matches the view's last one is skipped, which leaves
    the interaction's reply to the code that handles it: a modal or a reply
    after a dispatch keeps the response slot. When that code has finished
    and nothing answered, the reply is the view's current render instead of
    a bare acknowledgement. It costs the same one request, and it corrects a
    screen showing an older render than the view holds, which an edit
    abandoned at its bound leaves when Discord applies it after a newer one.

    Three views are passed over. One that has closed keeps the screen its
    close left. One rendered again after the skip already reached the
    message, or stalled and is sent again, so a second answering request
    would spend the acknowledgement's time on a tree already sent. And one
    with ``serialize_interactions`` off, where nothing orders the answer
    with the next click's edit and a late answer would put an older render
    back.

    A modal submission passes ``take_lock``: one that runs beside the click
    that opened it, or on a view it took no turn on, sends the answer holding
    the lock. It skips the answer while a click holds the lock or gave it up
    to wait on a modal, since that click may be rebuilding the tree the answer
    would carry, and while a click waits for the lock, since the answer would
    then wait for that click's whole callback.

    Never raises, so a failed answer leaves the trailing acknowledgement to
    answer instead.
    """
    # A copy: a task the callback started can note another view meanwhile.
    for view, seq in list(skipped.values()):
        if not take_lock:
            await _answer_with_render(view, seq, interaction)
            continue
        turn = _turn_to_answer(view, interaction)
        if turn is not None and not view._turn_paused_besides(None):
            async with turn:
                await _answer_with_render(view, seq, interaction)


def _turn_to_answer(view, interaction: discord.Interaction):
    """The turn an answer to a modal or a refused pick's edit is sent in.

    None while another click holds it or waits for it.

    A submission runs in a turn of its own, so its answer goes in that one. An
    answer made outside any turn takes it only at once, with no click in line,
    so no click starts between the check and the answer.
    """
    if view._lock_held_for is interaction:
        return contextlib.nullcontext()
    if _acquires_at_once(view._interaction_lock):
        return view._interaction_turn(interaction)
    return None


async def _answer_pick(
    view, seq: int, interaction: discord.Interaction, baseline, picked_by, settled: bool
) -> None:
    """Answer ``interaction`` with ``view``'s render for a pick made at ``seq``, when that is safe.

    The answer goes out while code may still be changing the tree: the
    pick's callback replied, a task it started did, or a modal it opened was
    submitted. So it is sent only when nothing it would carry is part built:

    - While the pick's own click (``picked_by``) holds the view's lock, its
      callback is still running, so the tree goes as it stands, without the
      lock that click holds, and only if it still digests to ``baseline``
      where the edit serializes it. A click that gave up its turn to wait on
      a library modal is still running too, so it is answered the same way,
      under the lock taken as below; while another click waits that way,
      nothing is sent, as while it holds the lock.
    - With the lock free and no click in line, the answer takes the lock.
      ``settled`` (no code of the pick's is running) sends the view's full
      render, as the answer after a callback does; otherwise the unchanged
      tree, as above.
    - While another click holds the lock or waits for it, nothing is sent:
      that click may be rebuilding the tree, and an answer waiting for it
      would wait for its whole callback.

    Never raises, so a failed answer leaves the reply to go out alone. An
    answer that went out is noted on the view as ``_pick_answered_by``, which
    the pick's warning reads once its callback returns.
    """
    if interaction.response.is_done() or not view.serialize_interactions:
        return
    shown = view._superseded_at["tree"]
    if picked_by is not None and view._lock_held_for is picked_by:
        await _answer_with_tree(view, seq, interaction, baseline)
    else:
        turn = _turn_to_answer(view, interaction)
        if turn is not None and not view._turn_paused_besides(picked_by):
            async with turn:
                if settled and not view._turn_paused_for(picked_by):
                    await _answer_with_render(view, seq, interaction)
                else:
                    await _answer_with_tree(view, seq, interaction, baseline)
    if view._superseded_at["tree"] > shown:
        view._pick_answered_by = interaction


def _passed_over(view, seq: int) -> bool:
    """Whether ``view`` sends no render to answer a click made at render ``seq``.

    A later render answers for it only when it carried the tree the view holds
    now: one that put back another person's refused pick carried the old tree.
    """
    if view._closed() or not view.serialize_interactions:
        return True
    if view._superseded_at["tree"] <= seq:
        return False
    return view._screen.confirmed is None or view._screen.shows(view._digest_or_none())


async def _answer_with_render(view, seq: int, interaction: discord.Interaction) -> None:
    # Waits out another answer in flight first: it may have answered this
    # interaction, and the view's build would then run for nothing.
    await view._wait_out_answer()
    if interaction.response.is_done() or _passed_over(view, seq):
        return
    try:
        await view._redraw_for_click(interaction)
    except Exception:
        logger.warning(
            f"Could not answer the interaction with the render of {type(view).__name__}",
            exc_info=True,
        )


async def _answer_with_tree(view, seq: int, interaction: discord.Interaction, baseline) -> None:
    """Answer ``interaction`` with ``view``'s current tree if it still digests to ``baseline``.

    Passed over as :func:`_answer_with_render` passes over a view, and when
    there is no ``baseline`` to compare with. Never raises.
    """
    if interaction.response.is_done() or baseline is None or _passed_over(view, seq):
        return
    try:
        await view._answer_with_unchanged_tree(interaction, baseline)
    except Exception:
        logger.warning(
            f"Could not answer the interaction with the render of {type(view).__name__}",
            exc_info=True,
        )


def _error_embed(text: Optional[str]) -> discord.Embed:
    """The reply a person gets when the code their click or submission ran raised."""
    return discord.Embed(title="Something went wrong", description=text, color=discord.Color.red())


async def _reply_privately(
    interaction: discord.Interaction,
    text: Optional[str],
    *,
    what: str,
    owner: str,
    send: Optional[Callable] = None,
    log: Optional[logging.Logger] = None,
    as_error: bool = False,
) -> None:
    """Send a ``*_message`` to the person privately; ``None`` sends nothing.

    ``send`` is ``respond_safe`` unless a view passes its own ``respond``, and a
    failed send is logged at DEBUG on ``log`` (the caller's logger) naming
    ``what`` and ``owner``. ``as_error`` puts the text in the error embed.
    """
    if text is None:
        return
    # The text goes positionally, as every library call to respond() passes it: an override
    # naming that parameter its own way still receives it.
    shown = {"embed": _error_embed(text)} if as_error else {}
    try:
        await (send or respond_safe)(
            interaction, None if as_error else text, ephemeral=True, **shown
        )
    except DISCORD_CALL_ERRORS as e:
        (log or logger).debug(f"Could not send the {what} in {owner}: {describe_discord_error(e)}")


# The interaction and the modal an opener's on_error() is answering for, with a list
# that gains an entry once the default reply was asked for. Paired, since a task that
# on_error() starts copies the context and may answer others.
_FAILED_MODAL: ContextVar[Optional[tuple]] = ContextVar("cascadeui_failed_modal", default=None)


def _failed_modal(interaction: discord.Interaction):
    """The modal whose error the running ``on_error()`` was handed, or ``None`` for a click's."""
    held = _FAILED_MODAL.get()
    return held[1] if held is not None and held[0] is interaction else None


async def _send_error_reply(
    interaction: discord.Interaction, text: Optional[str], *, owner: str, send=None, log=None
) -> None:
    """Tell the person their click or submission failed, privately; ``None`` sends nothing.

    A failed modal's own ``error_message`` is used in place of ``text``.
    """
    modal = _failed_modal(interaction)
    if modal is not None:
        _FAILED_MODAL.get()[2].append(text)
        if modal._has_own_error_message():
            text = modal.error_message
    await _reply_privately(
        interaction, text, what="error reply", owner=owner, send=send, log=log, as_error=True
    )


_LATE_ANSWER_EXPLAINED: set = set()


def _explain_late_answer(
    error: BaseException, interaction: discord.Interaction, *, owner: str, delay: float, fix: str
) -> None:
    """Say on ``error`` that the library had acknowledged the interaction, when that is why it raised.

    Such code works in development and fails under load, and its traceback
    ends inside discord.py.
    """
    if _answered_too_late(error, interaction):
        _explain(
            error,
            f"The library had already acknowledged this, as it does once it has had no answer for "
            f"auto_defer_delay ({delay}s). Fix: {fix}.",
            warned=_LATE_ANSWER_EXPLAINED,
            key=owner,
            log=logger,
        )


def describe_discord_error(exc: BaseException) -> str:
    """Name the cause of a failed Discord call in one clause.

    ``RateLimited`` carries ``retry_after`` and neither ``status`` nor
    ``code``, so a log line written for ``HTTPException`` prints two
    question marks and hides the one number that explains the failure.
    A transport error carries neither either, and the exception type is
    the whole diagnosis: a reset connection and a refused one read the
    same as ``status=? code=?``.
    """
    if isinstance(exc, discord.RateLimited):
        return f"rate limited, retry_after={exc.retry_after:.1f}s"
    if isinstance(exc, discord.InteractionResponded):
        return "interaction already acknowledged"
    if isinstance(exc, _CONNECTION_ERRORS):
        return f"transport failure before Discord answered ({type(exc).__name__}: {exc})"
    if isinstance(exc, asyncio.TimeoutError):
        return "timed out before Discord answered (TimeoutError)"
    if isinstance(exc, discord.HTTPException):
        return f"status={getattr(exc, 'status', '?')} code={getattr(exc, 'code', '?')}"
    return f"{type(exc).__name__}: {exc}"


def _refused_as_malformed(error: BaseException) -> bool:
    """Whether Discord refused the request's body itself (50035, "Invalid Form Body").

    Another route to the same message carries the same body and gets the same
    answer, so a failure this names is raised rather than retried elsewhere.
    """
    return isinstance(error, discord.HTTPException) and getattr(error, "code", None) == 50035


def _refused_by_closed_session(error: BaseException) -> bool:
    """Whether ``error`` is aiohttp refusing a request on a closed session.

    A request through a closed discord.py client fails with a
    ``RuntimeError`` raised in aiohttp's own code, which is how that refusal
    differs from a ``RuntimeError`` raised by user code while the bot closes.
    """
    if not isinstance(error, RuntimeError):
        return False
    tb = error.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    module = tb.tb_frame.f_globals.get("__name__", "") if tb is not None else ""
    return module.split(".")[0] == "aiohttp"


def elapsed_since(interaction: discord.Interaction) -> str:
    """Time since the interaction was created, for ack diagnostics.

    Reports against the local clock deliberately, and says so in the
    string. ``created_at`` is decoded from Discord's snowflake, so it
    carries Discord's clock while ``utcnow()`` carries the host's, and
    the difference includes whatever skew sits between them. Discord
    enforces the 3s window on its own clock, so a skewed host changes
    only what the log says. Labelling the number keeps it from
    contradicting the sentence it annotates: a host running behind
    prints an elapsed time under 3s beside a message reporting a missed
    3s deadline, which sends the operator after the wrong cause.

    Degrades to a placeholder rather than raising: a diagnostic must
    never crash the ack path it is reporting on.
    """
    try:
        secs = (discord.utils.utcnow() - interaction.created_at).total_seconds()
        return f"{secs:.2f}s since interaction creation by local clock"
    except Exception:
        return "elapsed unknown"


async def ack_backstop(
    interaction: discord.Interaction,
    delay: float,
    *,
    owner: str,
    log: Optional[logging.Logger] = None,
    ephemeral: bool = False,
    warn_on_expiry: bool = False,
    woke: Optional[List[bool]] = None,
    since: Optional[float] = None,
) -> bool:
    """Sleep, then acknowledge the interaction if nothing else has.

    The delay counts from when the person acted (the interaction's creation,
    or ``since``), not from when this starts, so a click that waited on a busy
    event loop is still acknowledged inside Discord's 3 seconds.

    Returns whether this acknowledged it, which tells a caller that finds
    the interaction deferred whether its own code made the defer.

    Discord drops an interaction that goes unacknowledged for 3 seconds.
    Every surface that runs user code on that clock arms one of these
    before the work starts: view callbacks via ``_scheduled_task``, the
    send pipeline, ``DynamicPersistentButton`` clicks, and
    ``Modal.on_submit``. The caller cancels the task once it has
    responded, so the common path never reaches the ``defer``.

    Three outcomes, each recorded to match what it costs. Cancelled is
    the healthy path and stays silent. Expired means Discord already
    dropped the interaction, and warns or debug-logs per
    ``warn_on_expiry``. Fired means the code used its whole budget and
    the ack landed anyway, which logs at INFO: nothing broke, so it is
    not a warning, but it is the leading indicator for the surface that
    eventually expires and it is invisible from outside the library.

    Args:
        interaction: The interaction to acknowledge.
        delay: Seconds after the person acted to ack at.
        owner: What log lines name, so a missed ack names the surface it
            came from: a class name, and for a click on a view the control
            clicked as well.
        log: Logger to report through. Callers pass their own module
            logger so ack failures stay filterable by subsystem rather
            than all surfacing under ``cascadeui.utils``.
        ephemeral: Ack visibility, so a followup after this defer renders
            the way the caller intended. Only forwarded when ``True``:
            component interactions ignore the flag, and the send path is
            the one place it carries meaning.
        warn_on_expiry: Log a warning with elapsed time when the
            interaction has already expired (10062). Reserved for the
            surfaces where a miss means the event loop was congested
            through the whole 3s window and is worth surfacing; the
            others debug-log, since a miss there is usually a duplicate
            ack that landed elsewhere first.
        woke: A one-item list set to ``True`` once the sleep ends, before
            any defer, so a caller standing the backstop down can tell one
            still asleep, which is safe to cancel, from one whose defer may
            be on the wire.
        since: A loop time the delay also counts from, when that is earlier
            than the interaction's creation or it carries none: the send
            pipeline passes when ``send()`` was called.
    """
    log = log or logger
    try:
        await asyncio.sleep(_delay_left(interaction, delay, since))
        if woke is not None:
            woke[0] = True
        if not interaction.response.is_done():
            if ephemeral:
                await interaction.response.defer(ephemeral=True)
            else:
                await interaction.response.defer()
                # A command's public defer shows a loading message; any other
                # interaction's defer shows nothing.
                if interaction.type is discord.InteractionType.application_command:
                    _note_loading_shown(interaction)
            # The fired case from the docstring, priced inside the guard so
            # the cancelled path never takes a measurement.
            log.info(
                f"Auto-defer backstop acked for {owner} after its code used the "
                f"full {delay:.2f}s budget: {elapsed_since(interaction)}"
            )
            return True
    except asyncio.CancelledError:
        pass
    except discord.NotFound:
        if warn_on_expiry:
            log.warning(
                # A rate-limit wait is named: discord.py sleeps it inside the
                # request, which nothing here can tell from a busy loop.
                f"Auto-defer ack missed the 3s deadline in {owner}: "
                f"{elapsed_since(interaction)} (event-loop congestion, slow "
                f"pre-callback work, or a rate-limit wait inside an earlier "
                f"HTTP call)"
            )
        else:
            log.debug(f"Auto-defer found the interaction already expired in {owner}")
    except Exception as e:
        log.debug(f"Auto-defer failed for interaction in {owner}: {describe_discord_error(e)}")
    return False


async def trailing_ack(
    interaction: discord.Interaction,
    *,
    owner: str,
    log: Optional[logging.Logger] = None,
) -> None:
    """Acknowledge an interaction the callback finished without answering.

    Runs after user code returns, so the work is already done and Discord
    only needs to be told the click was handled. Without it a callback
    that edits through the channel endpoint (the
    ``dispatch -> on_state_changed -> refresh`` path) leaves the click
    unacknowledged and the user sees "didn't respond in time".

    Classifies the two expected failures rather than swallowing them:
    40060 means something else acked first (routinely, the acting-view
    fast path that was cancelled locally after Discord had already
    processed it), and 10062 means the token is gone. Any other status is
    a real ack failure the user saw as a toast, so it warns.
    """
    log = log or logger
    if interaction.response.is_done():
        return
    try:
        await interaction.response.defer()
    except discord.NotFound:
        log.debug(f"Post-callback defer hit a dead interaction in {owner} (10062)")
    except DISCORD_CALL_ERRORS as e:
        if getattr(e, "code", None) == 40060:
            log.debug(f"Post-callback defer raced an existing ack in {owner} (40060)")
        else:
            # RateLimited lands here rather than in the generic branch below,
            # which would call it an expired interaction: the wrong cause, and
            # the one case where the fix is to slow down rather than to look
            # for a dead token.
            log.warning(
                f"Post-callback defer failed in {owner}: "
                f"{describe_discord_error(e)} ({elapsed_since(interaction)})"
            )
    except Exception:
        log.debug(f"Post-callback defer failed in {owner} (interaction may have expired)")


def _rewind_files(kwargs: dict) -> None:
    """Read every attachment in ``kwargs`` from its start on the next attempt.

    A send that reaches the HTTP layer consumes the file's stream. discord.py
    rewinds only on retry attempts of its own loop (``File.reset(seek=False)``
    on the first pass is deliberately a no-op), so a file passed to a later
    call, or sent again through another endpoint (a followup after the
    response slot was lost, an edit that falls through to the channel, a
    stalled render sent again), would upload zero bytes. Edits carry their
    files as ``attachments``.

    A file discord.py opened from a path is closed by its send, so it is
    opened again from that path. A stream an earlier send took goes into a
    new ``File``, since aiohttp 3.11 closes a stream once it has written it.
    Replacements go into ``kwargs``; the caller's own list is left as it was.
    """
    if "file" in kwargs:
        kwargs["file"] = _rewound(kwargs["file"])
    for key in ("files", "attachments"):
        if kwargs.get(key):
            kwargs[key] = [_rewound(value) for value in kwargs[key]]


def _rewound(value: Any) -> Any:
    """``value`` rewound to its start (a new ``File`` when the old one cannot be
    reused), or ``value`` itself when it is not a file."""
    if not isinstance(value, discord.File):
        return value
    try:
        value.reset(seek=True)
    except ValueError:
        # Closed. discord.py closes a file it opened from a path once its
        # request ends, so only a path can bring it back.
        path = getattr(value.fp, "name", None)
        if isinstance(path, str):
            return discord.File(path, filename=value.filename, description=value.description)
    except Exception:
        pass
    else:
        # A File keeps aiohttp from closing its stream only until its first
        # send, and aiohttp 3.11 closes the stream once it has written it. A
        # new File over the same stream holds it open again.
        if getattr(value.fp.close, "__self__", None) is value.fp:
            return discord.File(value.fp, filename=value.filename, description=value.description)
        return value
    logger.debug(f"Could not read {value.filename!r} from its start again")
    return value


def _store_of(view) -> Optional[Any]:
    """The discord.py view store a view or modal is registered with, or ``None``.

    Read off the cancel callback discord.py installs when it registers one; a
    view or modal it never registered has none.
    """
    callback = getattr(view, "_BaseView__cancel_callback", None)
    return getattr(getattr(callback, "func", None), "__self__", None)


def _wrap_store_of(interaction: discord.Interaction) -> None:
    """Wrap the view store of the bot ``interaction`` came to (``StateStore._wrap_view_store``)."""
    from ..state.singleton import get_store

    get_store()._wrap_view_store(getattr(interaction, "client", None))


def _forget_newest(user_id: int, ref: "weakref.ref") -> None:
    if _NEWEST_MODAL.get(user_id) is ref:
        del _NEWEST_MODAL[user_id]


def _release_modal(modal: discord.ui.Modal) -> None:
    """Remove a modal nobody has open any more from discord.py's view store.

    discord.py keeps an unsubmitted modal until it times out, and a modal's
    default ``timeout`` is ``None``. Its ``remove_view`` drops whatever modal
    holds the ``custom_id``, so the store's entry is checked to be this modal:
    a newer one opened with the same ``custom_id`` stays. The modal is not
    stopped, so it can still be opened again, as in discord.py. Another
    person's modal of the same ``custom_id``, displaced from the store when
    this one opened and still open, takes the slot back, so their submission
    reaches it. A click whose code waits on the modal (``Modal.wait()``) no
    longer counts as running for the view's answers, since its modal closed.
    """
    from ..components.inputs import _steps_of

    steps = _steps_of(modal)
    turn, opener = steps._paused_turn, steps._opened_by
    if turn is not None and opener is not None:
        opener._paused_turns.discard(turn)
    store = _store_of(modal)
    modals = getattr(store, "_modals", None)
    if isinstance(modals, dict) and modals.get(modal.custom_id) is modal:
        store.remove_view(modal)
        _give_slot_back(store, modal)


def _give_slot_back(store: Any, modal: discord.ui.Modal) -> None:
    """File another person's open modal that ``modal`` displaced under its ``custom_id``.

    discord.py keeps one modal per ``custom_id``, so a newer modal of the same
    id took the entry from one still open; once the newer one leaves, the
    other person's submission reaches their own modal instead of nothing.
    """
    modals = getattr(store, "_modals", None)
    if not isinstance(modals, dict) or modal.custom_id in modals:
        return
    for ref in list(_NEWEST_MODAL.values()):
        other = ref()
        if (
            other is not None
            and other is not modal
            and other.custom_id == modal.custom_id
            and getattr(other, "_cascadeui_showing_to", None)
            and not other.is_finished()
            and _store_of(other) is store
        ):
            modals[other.custom_id] = other
            return


def _note_modal_shown(modal: discord.ui.Modal, user_id: int) -> None:
    """Record ``modal`` as the one ``user_id`` has open now.

    The modal this person had open before has closed, and it leaves
    discord.py's store once nobody else has it open (a modal opened with one
    ``custom_id=`` for two people stays while the other still has it).
    """
    showing = getattr(modal, "_cascadeui_showing_to", None)
    if not isinstance(showing, set):
        showing = modal._cascadeui_showing_to = set()
    showing.add(user_id)
    before = _NEWEST_MODAL.get(user_id)
    _NEWEST_MODAL[user_id] = weakref.ref(modal, functools.partial(_forget_newest, user_id))
    earlier = before() if before is not None else None
    if earlier is None or earlier is modal:
        return
    still_showing = getattr(earlier, "_cascadeui_showing_to", None)
    if isinstance(still_showing, set):
        still_showing.discard(user_id)
        if still_showing:
            return
    _release_modal(earlier)


async def open_modal_safe(
    interaction: discord.Interaction,
    modal: discord.ui.Modal,
    *,
    fallback_message: Optional[str] = None,
) -> bool:
    """Send a modal, falling back to an ephemeral reply when the slot is gone.

    ``send_modal`` must be the first response to an interaction and cannot
    follow a defer, so an ack backstop that fires first makes the modal
    impossible to open. The is_done() read and the send are not atomic: a
    backstop armed outside the interaction lock can take the slot between
    them, so both the local guard (``InteractionResponded``) and Discord's
    own report of the same race (HTTP 40060) route to the fallback rather
    than out of the caller's callback.

    A slash or right-click command, which has no view, opens its modal with
    this. A view and a ``DynamicPersistentButton`` have an ``open_modal()``
    of their own, which also checks the submission against their access
    rules. A submission from someone the modal was not opened for is
    refused, and an error in the modal's code is answered, in a plain
    ``discord.ui.Modal`` as in a ``Modal``.

    Args:
        interaction: The interaction to open the modal on.
        modal: The modal to send.
        fallback_message: Ephemeral text sent when the slot is already gone.

    Returns:
        ``True`` when the modal opened, ``False`` when the fallback fired.

    Raises:
        TypeError: ``modal`` is a class, or no modal at all.
        ValueError: The modal has no components, or an item Discord
            would refuse when the modal opens (a text past its cap, a
            select with no options or more than 25, a select disabled in a
            ``Label``, an empty ``TextDisplay``). Discord answers either
            with HTTP 400 in front of the person who clicked.
        RuntimeError: The modal has finished: it took a submission or timed
            out. discord.py does not take a finished modal back, so the
            modal would open and its submission would be dropped.
    """
    from .guards import _refuse_no_modal

    _refuse_no_modal(modal)
    if not modal.children:
        raise ValueError(
            f"Modal {modal.title!r} has no components. A modal needs at "
            f"least one input; Discord rejects an empty one with HTTP 400.\n"
            f"  Fix: pass at least one TextInput to Modal(inputs=[...]), or "
            f"add one via modal.add_item() before opening it."
        )
    if modal.is_finished() is True:
        raise RuntimeError(
            f"Modal {modal.title!r} has already taken a submission or timed out, "
            f"and discord.py routes a submission only to a modal that has not "
            f"finished: the modal would open and what the person sends would be "
            f"dropped.\n"
            f"  Fix: build a new Modal for each open, for example from a method "
            f"that returns one."
        )
    _check_modal_items(modal)
    # Every modal the library opens passes here, so a plain one gets Modal's steps.
    from ..components.inputs import _steps_of

    steps = _steps_of(modal)
    if not interaction.response.is_done():
        try:
            # Before discord.py files the modal, so its removal is the
            # library's: one a newer modal displaced leaves that one alone.
            _wrap_store_of(interaction)
            await interaction.response.send_modal(modal)
            steps._opened_for.add(interaction.user.id)
            _note_modal_shown(modal, interaction.user.id)
            return True
        except discord.InteractionResponded:
            pass
        except _TRANSPORT_ERRORS as e:
            # Discord never answered: the modal may be open, and a fallback would
            # meet the same failure. Logged, not raised: the click only needs
            # repeating.
            logger.warning(
                f"Modal {modal.title!r} got no answer from Discord: {describe_discord_error(e)}"
            )
            return False
        except discord.HTTPException as e:
            if getattr(e, "code", None) != 40060:
                raise
    msg = fallback_message or "Could not open the form. Please try again."
    await _take_down_loading(interaction)
    try:
        await interaction.followup.send(msg, ephemeral=True)
        _note_reply(interaction)
    except _TRANSPORT_ERRORS as e:
        logger.warning(
            f"Modal fallback notice got no answer from Discord: {describe_discord_error(e)}"
        )
    return False


async def respond_safe(
    interaction: discord.Interaction,
    content: Optional[str] = None,
    *,
    ephemeral: bool = False,
    **kwargs,
) -> Optional[discord.Message]:
    """Send an interaction response, falling back to followup if already acked.

    Every ack-armed surface in the library eventually needs this: a view
    callback running under ``serialize_interactions``, a
    ``DynamicPersistentButton`` click, a ``Modal.on_submit`` override, or a
    ``RolesLayoutView`` hook classmethod with no instance to reach a method
    on. In each case an auto-defer timer may have consumed the response slot
    before the reply is written, and a bare
    ``interaction.response.send_message`` then raises
    ``InteractionResponded``. This checks ``interaction.response.is_done()``
    and routes to ``interaction.followup.send`` when the slot is gone.

    Lives in ``utils`` rather than beside ``_StatefulMixin.respond`` because
    ``components/`` consumes it too, and ``components -> views`` is the
    import direction the package does not take.

    Args:
        interaction: The interaction to respond to.
        content: Text content of the response.
        ephemeral: Whether the response is visible only to the clicker.
        **kwargs: Forwarded to ``send_message`` / ``followup.send``
            (``embed=``, ``view=``, ``file=``, ...). ``delete_after`` works
            on both paths even though only ``send_message`` takes it
            natively.

    A select pick the view has not drawn yet (one its callback, a control's
    ``owner_only`` check, or its modal refuses) is answered with the view's
    current render first, and the words go out as a followup, so the
    dropdown shows what the view holds rather than the refused pick.

    A private reply to a slash command the library deferred publicly (a send
    that outlasted ``auto_defer_delay``) deletes that defer's "thinking"
    message first: the first followup after a defer takes its place and its
    visibility, so the reply would otherwise be public.

    Returns the message the reply posted, or None when Discord returned none
    (a reply that got no answer).
    """
    _rewind_files(kwargs)
    stalled = await _answer_owed_pick(interaction)
    try:
        return await _send_reply(interaction, content, ephemeral, kwargs)
    finally:
        if _destroyed():
            raise
        # After the words, which answered the interaction.
        if stalled:
            await ship_stalled_renders(stalled)


async def _send_reply(
    interaction: discord.Interaction, content: Optional[str], ephemeral: bool, kwargs: dict
) -> Optional[discord.Message]:
    if not interaction.response.is_done():
        try:
            with _replying(interaction):
                response = await interaction.response.send_message(
                    content, ephemeral=ephemeral, **kwargs
                )
            _note_reply(interaction)
            posted = getattr(response, "resource", None)
            return posted if isinstance(posted, discord.Message) else None
        except discord.InteractionResponded:
            # An ack backstop outside the interaction lock can take the slot
            # between is_done() and the send; the followup delivers the reply.
            pass
        except _TRANSPORT_ERRORS as e:
            # Whether it landed is unknown: not retried, since a second copy is
            # worse than a missing notice, and not raised, since the reply may
            # already be showing.
            logger.warning(f"Reply got no answer from Discord: {describe_discord_error(e)}")
            return None
        except discord.HTTPException as e:
            if getattr(e, "code", None) != 40060:
                raise
            # 40060 is the same race, reported by Discord rather than by
            # discord.py's local guard: the ack landed server-side first.
        _rewind_files(kwargs)

    # ``Webhook.send`` is the one followup path that does not take
    # delete_after, and which path runs is decided by whether the ack
    # backstop fired first, outside the caller's control. Rather than
    # let the same call crash only sometimes, the timer is run here.
    delete_after = kwargs.pop("delete_after", None)
    if ephemeral:
        await _take_down_loading(interaction)
    try:
        # wait=True returns the posted message, for the caller and the timer below.
        message = await interaction.followup.send(content, ephemeral=ephemeral, wait=True, **kwargs)
        _note_reply(interaction)
    except _TRANSPORT_ERRORS as e:
        # Same contract as the response path above: a notice Discord never
        # answered is logged, not raised into the caller's callback.
        logger.warning(f"Followup reply got no answer from Discord: {describe_discord_error(e)}")
        return None
    if delete_after is not None:
        _delete_after(message, delete_after)
    return message


def _delete_after(message: discord.Message, delay: float) -> None:
    """Delete ``message`` after ``delay`` seconds, for an endpoint that takes no ``delete_after``."""

    async def _delete_later() -> None:
        # RateLimited and aiohttp's transport errors are siblings of
        # HTTPException, not subclasses, so they need naming; NotFound is a
        # subclass and does not.
        try:
            await asyncio.sleep(delay)
            await message.delete()
        except DISCORD_CALL_ERRORS as e:
            logger.debug(f"delete_after cleanup failed: {e!r}")

    def _report(task) -> None:
        # Retrieving the exception keeps asyncio's "never retrieved" warning
        # quiet, and logging it keeps the failure visible. An unlogged
        # retrieval would silently swallow anything the except above missed.
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.debug(f"delete_after task failed: {exc!r}")

    # Owned by no view: a view's exit() would cancel the deletion and leave the
    # notice up. discord.py's own delete_after is unowned the same way.
    asyncio.create_task(_delete_later()).add_done_callback(_report)


async def _edit_clicked(
    interaction: discord.Interaction, kwargs: dict, *, owner: str, bound: float
) -> Optional[discord.Message]:
    """Edit the message ``interaction``'s click was made on, however the click was answered.

    An unanswered click is answered with the edit, in one request. That
    request is given ``bound`` seconds, since it carries the
    acknowledgement; one that stalls or loses its connection is sent again
    once the click is acknowledged, which an edit can be without doing
    anything twice. A failure of the later edit is raised, as discord.py's
    own edits raise.
    """
    _rewind_files(kwargs)
    if not interaction.response.is_done():
        try:
            answer = await _bounded_wait(interaction.response.edit_message(**kwargs), bound)
            edited = getattr(answer, "resource", None)
            return edited if isinstance(edited, discord.Message) else None
        except discord.InteractionResponded:
            # The ack backstop took the slot between is_done() and the edit.
            pass
        except _TRANSPORT_ERRORS as e:
            logger.debug(
                f"The edit answering a click in {owner} got no answer from Discord "
                f"({describe_discord_error(e)}); sending it again once the click is acknowledged."
            )
            await trailing_ack(interaction, owner=owner)
        except discord.HTTPException as e:
            if getattr(e, "code", None) != 40060:
                raise
            # The same race, reported by Discord.
        _rewind_files(kwargs)

    clicked = interaction.message
    if _original_is_clicked(interaction):
        edit = interaction.edit_original_response
    elif clicked.flags.ephemeral:
        # Only a token reaches a private message, and this one's original
        # response is the reply, so the message is named.
        edit = functools.partial(interaction.followup.edit_message, clicked.id)
    else:
        edit = clicked.edit
    delay = kwargs.pop("delete_after", None)
    message = await edit(**kwargs)
    # The response type stays at the acknowledgement, so the edit is recorded.
    _note_reply(interaction)
    if delay is not None:
        _delete_after(message, delay)
    return message
