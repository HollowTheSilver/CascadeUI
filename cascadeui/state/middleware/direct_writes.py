# // ========================================( Modules )======================================== // #


import json
import logging
from typing import Any, Callable, Dict, Iterator, Optional, Tuple

from ...utils.overrides import check_private_names
from ...utils.tasks import _destroyed
from ..store import _ON_COMMIT
from ..types import Action, StateData

logger = logging.getLogger(__name__)

# // ========================================( Functions )======================================== // #


def _text(value: Any) -> Optional[str]:
    """``value`` as JSON, or ``None`` for one JSON cannot write."""
    try:
        return json.dumps(value, default=repr)
    except (TypeError, ValueError, RecursionError):
        return None


def _changed_path(before: Any, after: Any) -> str:
    """Where two JSON values first differ, as the keys to reach it: ``['user:1']['count']``."""
    path = ""
    while isinstance(before, dict) and isinstance(after, dict):
        missing = object()
        for key in [*before, *(k for k in after if k not in before)]:
            old, new = before.get(key, missing), after.get(key, missing)
            if old is missing or new is missing or old != new or type(old) is not type(new):
                path += f"[{key!r}]"
                before, after = old, new
                break
        else:
            break
    return path


# // ========================================( Middleware )======================================== // #


class DirectWriteCheck:
    """Middleware for development that reports state changed outside a reducer.

    ``self.scoped_state["count"] = 99`` changes what the store holds with no
    action behind it, so no panel redraws, undo cannot take it back, and it
    may never be saved. At the next action this logs an error naming the slot
    and the first key that changed. A slot added, replaced, or deleted whole
    is named too. The values are left out, since they can hold what people
    typed. It reads ``state["application"]`` and each session's
    ``shared_data``, and changes nothing.

    ``seed_initial_state()``, which is given the state to write to, and
    ``set_scoped()`` are not reported, and neither is what the library loads.

    It writes all of that state out as JSON around every action, which about
    doubles what an action costs (about 55 ms more at 30,000 users), so leave
    it off a live bot.

    Usage:
        from cascadeui import DirectWriteCheck, setup_middleware

        if DEVELOPMENT:
            await setup_middleware(DirectWriteCheck())
    """

    _one_per_store = True

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        check_private_names(cls)

    def __init__(self) -> None:
        self._store: Any = None
        # What the store held after the last action: each part's object and its text.
        self._held: Dict[str, Tuple[Any, Optional[str]]] = {}

    def _adopt(self, _new: "DirectWriteCheck") -> None:
        """Stay installed when a repeat setup passes another: there is nothing to configure."""

    async def initialize(self, store: Any) -> None:
        """Start from what ``store`` holds now. Idempotent."""
        self._store = store
        # set_scoped() and seed_initial_state() write outside an action by design,
        # and so does the library when it restores or reads back a slot.
        store._route_writes_to(self._on_outside_write)
        if self._remember not in store._library_writes:
            store._library_writes.append(self._remember)
        self._remember()

    def _on_outside_write(self, _prior: Any, _state: StateData) -> None:
        self._remember()

    def _parts(self) -> Iterator[Tuple[str, Any]]:
        state = self._store.state
        for name, value in (state.get("application") or {}).items():
            yield f"application[{name!r}]", value
        for session_id, row in (state.get("sessions") or {}).items():
            if isinstance(row, dict) and "shared_data" in row:
                yield f"sessions[{session_id!r}]['shared_data']", row["shared_data"]

    def _remember(self) -> None:
        self._held = {where: (value, _text(value)) for where, value in self._parts()}

    def _changes(self) -> Iterator[Tuple[str, str]]:
        """Each part changed since the last commit: where, and how when it changed whole."""
        now = dict(self._parts())
        for where, value in now.items():
            # A session's row is opened and closed by actions alone, and its
            # data is only ever changed in place by mistake.
            session = where.startswith("sessions[")
            if where not in self._held:
                if not session:
                    yield where, " (added)"
                continue
            held, before = self._held[where]
            after = _text(value)
            if before is None or after is None or after == before:
                continue
            if held is value:
                yield where + _changed_path(json.loads(before), json.loads(after)), ""
            elif not session:
                yield where, " (replaced)"
        for where in self._held:
            if where not in now and not where.startswith("sessions["):
                yield where, " (deleted)"

    def _report(self, action_type: Any) -> None:
        for where, how in self._changes():
            fix = (
                "update_session()"
                if where.startswith("sessions[")
                else "dispatch_scoped(), or an action and its reducer"
            )
            logger.error(
                f"State was changed directly, with no action: {where}{how}, some time before "
                f"{action_type}. No panel redraws for it, undo cannot take it back, and it may "
                f"not be saved.\n  Fix: change it through {fix}."
            )

    async def __call__(self, action: Action, state: StateData, next_fn: Callable) -> StateData:
        on_commit = _ON_COMMIT.get()
        if self._store is None or on_commit is None:
            return await next_fn(action, state)
        self._report(action.get("type"))
        self._remember()

        # At the commit, not when the chain returns: another action can start
        # in between, and would read this one's change as a direct write.
        def committed(_prior: StateData, _state: StateData, _action: Action) -> None:
            self._remember()

        on_commit.append(committed)
        try:
            return await next_fn(action, state)
        finally:
            if _destroyed():
                raise
            on_commit.remove(committed)
