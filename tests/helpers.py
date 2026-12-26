"""Shared test helpers for CascadeUI tests."""

import asyncio
import contextlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord
import pytest
from discord.ui import TextDisplay

from cascadeui import StatefulLayoutView


class RenderableLayoutView(StatefulLayoutView):
    """Minimal non-empty V2 view for tests that exercise state, slot, or
    lifecycle logic without a real component tree.

    Adds one ``TextDisplay`` at construction so the tree is a valid
    components-v2 message. ``validate_placement`` requires at least one
    top-level component; a bare ``StatefulLayoutView`` subclass with no
    ``build_ui`` sends an empty tree that Discord rejects with HTTP 400, so
    state-focused fixtures inherit from this base instead of subclassing
    ``StatefulLayoutView`` directly.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.add_item(TextDisplay("test content"))


def make_interaction(user_id=100, guild_id=200, is_done=False, message=None, permissions=None):
    """Create a mock discord.Interaction for testing.

    Covers all interaction attributes used across the test suite:
    response (is_done, defer, send_message, send_modal, edit_message,
    launch_activity), user, guild, guild_id, data, message, and
    original_response.

    Mirrors real discord.py behavior: calling any of those response methods
    flips ``is_done()`` to ``True`` so downstream checks see the interaction
    as acknowledged.

    ``message`` defaults to ``None`` (the neutral case -- no specific
    message context). Navigation routes the edit to the view's own message
    unless the acting interaction carries a *different* message, so tests
    that exercise the foreign-message path (a with_confirmation prompt) set
    ``message`` to a mock whose id differs from the view's.
    """
    interaction = AsyncMock()
    interaction.user = MagicMock(id=user_id)
    interaction.guild = MagicMock(id=guild_id)
    interaction.guild_id = guild_id
    interaction.message = message
    # What Discord resolved for the clicker; none unless given, as in a DM.
    interaction.permissions = discord.Permissions.none() if permissions is None else permissions
    # Default to a component interaction (the common navigation/click case) so
    # the acting-view and navigation fast paths, which gate on interaction type,
    # engage by default.
    interaction.type = discord.InteractionType.component
    # InteractionResponse.is_done() is sync in discord.py: use MagicMock
    # so the return value is a plain bool, not a coroutine.
    interaction.response = MagicMock()
    interaction.response.is_done.return_value = is_done
    # What answered the slot, as discord.py records it; the library tells a
    # defer from a reply by this. A slot that starts answered was deferred,
    # the common case (an auto-defer landed first): discord.py never reports
    # an answered slot with no type.
    interaction.response.type = (
        discord.InteractionResponseType.deferred_message_update if is_done else None
    )

    # Flip is_done after any response method is called (matches real behavior).
    def _answered_by(kind):
        def _flip_done(*args, **kwargs):
            interaction.response.is_done.return_value = True
            interaction.response.type = kind

        return _flip_done

    kinds = discord.InteractionResponseType
    interaction.response.defer = AsyncMock(side_effect=_answered_by(kinds.deferred_message_update))
    interaction.response.send_message = AsyncMock(side_effect=_answered_by(kinds.channel_message))
    interaction.response.send_modal = AsyncMock(side_effect=_answered_by(kinds.modal))
    interaction.response.edit_message = AsyncMock(side_effect=_answered_by(kinds.message_update))
    interaction.response.launch_activity = AsyncMock(
        side_effect=_answered_by(kinds.launch_activity)
    )
    interaction.data = {}
    # The message original_response() returns carries awaitable edit/delete so a
    # probe that drives send() -> background-subscriber refresh() (which awaits
    # self._message.edit(...)) does not trip on a non-awaitable MagicMock.
    _response_message = MagicMock(id=999, channel=MagicMock(id=888))
    _response_message.edit = AsyncMock(return_value=_response_message)
    _response_message.delete = AsyncMock()
    interaction.original_response = AsyncMock(return_value=_response_message)
    return interaction


def real_member(user_id, guild_id=200, name="member"):
    """A real ``discord.Member`` and its ``discord.Guild``, built from payloads.

    A ``MagicMock(id=...)`` stands in for a member wherever only ``.id`` is
    read, but its text is the mock's repr, not the member's name. Code that
    turned a member into text (a scope key, a mention) built a value from the
    username, which only a real member shows.
    """
    state = MagicMock()
    data = {
        "id": str(user_id),
        "username": name,
        "discriminator": "0",
        "avatar": None,
        "global_name": None,
    }
    user = discord.User(state=state, data=data)
    state.store_user = lambda payload, **kwargs: user
    guild = discord.Guild(data={"id": str(guild_id), "name": "guild"}, state=MagicMock())
    payload = {
        "user": data,
        "roles": [],
        "joined_at": None,
        "deaf": False,
        "mute": False,
        "flags": 0,
    }
    return discord.Member(data=payload, guild=guild, state=state), guild


def schedule_bounded_waits_as_before_312(monkeypatch):
    """Make the library's bounded waits run as they do before Python 3.12.

    There the bound runs the work as a task, so the work starts a loop
    iteration after the call, and the caller wakes one iteration after it
    finishes. Both hops open windows the direct await from 3.12 closes.
    Those Pythons have no eager task factory, so the running loop's tasks
    start lazily too, under the eager CI run included.
    """
    import cascadeui.utils.tasks as tasks

    monkeypatch.setattr(tasks, "_TIMEOUT_CONTEXT", False)
    monkeypatch.setattr(asyncio.get_running_loop(), "_task_factory", None)


def signatures_compare_with_type(monkeypatch):
    """Make ``inspect.signature()`` ask ``obj in (type, object)``, as Python 3.12 and earlier do.

    The comparison calls a callable object's own ``__eq__``, where 3.14
    compares by identity, so a library path that hands such an object to
    ``inspect`` fails here on every interpreter.
    """
    import inspect

    is_builtin = getattr(inspect, "_signature_is_builtin", None)
    if is_builtin is None:
        pytest.skip("inspect has no _signature_is_builtin to patch")
    monkeypatch.setattr(
        inspect, "_signature_is_builtin", lambda obj: is_builtin(obj) or obj in (type, object)
    )


needs_eager_tasks = pytest.mark.skipif(
    not hasattr(asyncio, "eager_task_factory"), reason="eager tasks are Python 3.12+"
)


@contextlib.contextmanager
def _tasks_started_by(factory):
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    loop.set_task_factory(factory)
    try:
        yield
    finally:
        loop.set_task_factory(previous)


def eager_tasks():
    """Run the tasks created in the block eagerly, as asyncio.eager_task_factory does.

    A task's body then runs inside ``create_task``, up to its first
    suspension, before the caller has the task in hand.
    """
    return _tasks_started_by(asyncio.eager_task_factory)


def lazy_tasks():
    """Start the tasks created in the block on a later loop iteration, as with no task factory.

    For a test of the plain path that also runs in the eager CI job.
    """
    return _tasks_started_by(None)


@contextlib.contextmanager
def still_clock():
    """Hold the clock a view's cooldown and rate-limit windows are read against.

    Yields a one-item list holding the reading; adding to ``now[0]`` moves
    it. A window opened in the block stays open however long the suite makes
    the work inside it take, and closes only when the test moves the clock.
    """
    from cascadeui.views import _interaction, _loading, _refresh

    now = [time.monotonic()]
    clock = SimpleNamespace(monotonic=lambda: now[0], perf_counter=time.perf_counter)
    with contextlib.ExitStack() as stack:
        for module in (_interaction, _loading, _refresh):
            stack.enter_context(patch.object(module, "time", clock))
        yield now


async def until(condition, timeout=5, interval=0):
    """Wait until ``condition()`` is true, failing after ``timeout`` seconds.

    For a result that arrives on a real timer: the bound is reached only when
    the result never comes, so a slow machine waits longer instead of failing.
    Before Python 3.12 ``asyncio.wait_for`` runs the poll as a task, so the
    caller resumes a loop iteration after the condition first holds; a test
    that must act inside a one-iteration window polls directly.
    """

    async def poll():
        while not condition():
            await asyncio.sleep(interval)

    await asyncio.wait_for(poll(), timeout)


async def refused_by_closed_session(*args, **kwargs):
    """Raise the ``RuntimeError`` aiohttp raises for a request on a closed session.

    A bot's requests after its close fail this way, raised in aiohttp's own
    code, which is how the library tells the refusal from a hook's own
    ``RuntimeError``. Takes and ignores any arguments, so it can stand in
    for an edit or delete. No request leaves the process.
    """
    session = aiohttp.ClientSession()
    await session.close()
    await session.request("GET", "http://127.0.0.1:9/")


class NoWalk(dict):
    """A live view registry that refuses iteration, so code that walks it raises.

    Stands in for ``store._active_views`` in a test that a lookup reads an
    index rather than every live view.
    """

    def _refuse(self, *args, **kwargs):
        raise AssertionError("walked the live view registry")

    __iter__ = keys = values = items = _refuse


def owe_redraw(view):
    """Leave ``view`` owing the redraw a push or pop with an unknown outcome leaves.

    Takes the render number the navigation takes as it begins, so renders
    asked for before it are older than the redraw and renders asked for since
    are newer.
    """
    view._screen.stale("a navigation was rolled back")
    view._render_seq += 1
    view._nav_began_at = view._reclaim_began = view._render_seq
    view._reclaim_pending = True


def forget_screen(view):
    """Leave ``view`` not knowing what its message shows, so its next refresh sends."""
    view._screen.stale("forgotten by a test")


def confirm_screen(view):
    """Record that ``view``'s message shows its tree as it stands now."""
    view._screen.confirm(view._compute_tree_digest())


def form_body_refusal():
    """The ``HTTPException`` Discord raises for a request whose body it refuses (code 50035)."""
    return discord.HTTPException(
        MagicMock(status=400, reason="Bad Request"),
        {"code": 50035, "message": "Invalid Form Body"},
    )


def refresh_timers(view):
    """The view's refresh-handoff timers still waiting for their deadline."""
    return list(view.task_manager._timers.get(view.id, ()))


async def wait_for_timer(view, timer, timeout=30):
    """Wait until ``timer`` fires, then for the arming it starts, if any."""
    await until(lambda: timer not in refresh_timers(view), timeout=timeout)
    await asyncio.wait_for(view.task_manager.wait_tasks(view.id), timeout)


async def arm(view):
    """Arm ``view``'s Continue button through the library's own arming.

    The arming edit lands on a stand-in, so the view's own edit mock records
    only what follows. As in a bot, the landed edit stamps the render
    baseline; a test that needs the armed tree to ship again clears it, as
    an arming edit that did not land does. Setting ``_continue_armed`` by
    hand instead leaves a view no arming produces: the flag without the
    button or the records that a later render and ``_disarm()`` read. That
    shortcut suits only a test where no render follows.
    """
    message = view._message
    edit = message.edit
    message.edit = AsyncMock(return_value=message)
    try:
        await view._arm_continue_button()
    finally:
        message.edit = edit
    assert view._continue_armed, "the arming declined; check the view's state"


def snapshot_edits(view):
    """Record what each edit of ``view``'s message showed when it was sent.

    The mock keeps the view object itself, which a build still running goes
    on changing, so a later read of ``await_args`` would see the tree as it
    is now rather than as it went out.
    """
    shipped = []

    def edit(**kwargs):
        sent = kwargs.get("view")
        tree = list(sent.walk_children()) if sent is not None else []
        shipped.append(
            {
                "embed": kwargs.get("embed"),
                "texts": [c.content for c in tree if isinstance(c, TextDisplay)],
                "buttons": [b.disabled for b in tree if isinstance(b, discord.ui.Button)],
            }
        )
        return view._message

    view._message.edit = AsyncMock(side_effect=edit)
    return shipped


def reuse_file(file, how):
    """Do with ``file`` what a caller may do once a call has taken it.

    ``"sent_elsewhere"``: the caller sent it again. discord.py stubs the
    stream's close until the File's own ``close()`` at the end of its
    request, and aiohttp 3.11 then closes the stream it wrote.
    ``"refilled"``: the caller wrote the next image into the same buffer.
    """
    if how == "sent_elsewhere":
        file.close()
        file.fp.close()
        assert file.fp.closed
    else:
        file.fp.seek(0)
        file.fp.truncate()
        file.fp.write(b"another panel's image")


def slot_rows(slot, value, *, updated_at=1_800_000_000, expires_at=None):
    """The rows a process of this release stores for ``slot`` holding ``value``.

    A dict is a base row (``{}``, or its ``""`` entry) carrying the expiry,
    and a row per other key; any other value is the base row alone.
    """
    import json

    texts = {"": json.dumps(value)}
    if isinstance(value, dict):
        texts = {"": json.dumps({"": value[""]} if "" in value else {})}
        texts.update((key, json.dumps(entry)) for key, entry in value.items() if key != "")
    return [
        {
            "slot_name": slot,
            "slot_key": key,
            "payload": text,
            "schema_version": 1,
            "updated_at": updated_at,
            "expires_at": expires_at if key == "" else None,
        }
        for key, text in texts.items()
    ]


def whole_slot_rows(rows):
    """Slot rows with each slot's key rows folded into its base row.

    A dict slot is stored as a base row and one row per key. A test asserting
    what a slot holds reads it here as one row per slot, built the way a start
    builds it; key rows of no slot are left out.
    """
    import json

    from cascadeui.persistence.manager import _parse_slot_rows

    parsed, corrupt = _parse_slot_rows(rows)
    assert not corrupt, corrupt
    return [{**row, "payload": json.dumps(value)} for row, value, _ in parsed]
