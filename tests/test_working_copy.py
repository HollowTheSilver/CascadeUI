# // ========================================( Modules )======================================== // #


import asyncio
import copy
import json
import pickle
import random
import threading
from collections import Counter, OrderedDict, defaultdict, deque

import pytest

from cascadeui import access_slot, cascade_reducer, get_store, read_slot
from cascadeui.state._working_copy import _WorkingCopy, committed_state
from cascadeui.state.store import StateStore

# // ========================================( Helpers )======================================== // #


class _Counted:
    """A value of a bot's own class, changed in place."""

    def __init__(self):
        self.n = 0

    def __eq__(self, other):
        return isinstance(other, _Counted) and self.n == other.n


def _state():
    return {
        "views": {"v1": {"type": "Panel"}},
        "sessions": {},
        "application": {
            "visits": {
                "kael": {"count": 1, "log": [1, {"days": [2]}]},
                "mira": {"count": 2, "log": []},
            },
            "flags": {"a": 1, "b": True, "c": 1.0},
            "queue": [{"track": 1}, [2]],
            "total": 3,
            "seen": {1, 2},
            "counted": _Counted(),
            "pair": ({"left": 1},),
            "groups": defaultdict(list, red=["kael"]),
            "ranks": OrderedDict(first={"xp": 1}),
        },
    }


def _shape(value):
    """``value`` with the type of every part, so ``1`` and ``True`` differ and key order counts."""
    if isinstance(value, dict):
        return type(value).__name__, [(key, _shape(item)) for key, item in value.items()]
    if isinstance(value, (list, tuple, deque)):
        return type(value).__name__, [_shape(item) for item in value]
    if isinstance(value, set):
        return "set", sorted(value)
    return type(value).__name__, getattr(value, "n", value)


def _reduce(state, change):
    """``state`` after a reducer that runs ``change``, as the store commits it."""
    working = _WorkingCopy(state)
    change(working)
    return committed_state(working)


def _app(state):
    return state["application"]


def _put(target, key, value):
    target[key] = value


# // ========================================( Reducers )======================================== // #


class TestAReducerSeesAnOrdinaryState:
    """A reducer written for a full copy commits the same state, and the store's own is never changed."""

    CHANGES = {
        "deep in place": lambda s: _app(s)["visits"]["kael"]["log"][1]["days"].append(9),
        "setdefault chain": lambda s: s.setdefault("application", {})
        .setdefault("visits", {})
        .setdefault("sera", {})
        .update(count=1),
        "delete a slot": lambda s: _app(s).__delitem__("total"),
        "pop an entry": lambda s: _app(s)["visits"].pop("kael"),
        "get a slot": lambda s: _app(s).get("visits")["kael"].update(count=7),
        "pop a slot, change it, and put it back": lambda s: (
            lambda slot: (slot["kael"].update(count=7), _put(_app(s), "visits", slot))
        )(_app(s).pop("visits")),
        "an entry of a defaultdict": lambda s: access_slot(
            s, "groups", "blue", default_factory=list
        ).append("mira"),
        "pop a missing slot": lambda s: _app(s).pop("gone", None),
        "popitem": lambda s: _app(s).popitem(),
        "clear a slot": lambda s: _app(s)["visits"].clear(),
        "clear every slot": lambda s: _app(s).clear(),
        "update": lambda s: _app(s).update({"total": 4}, extra=1),
        "update with a slot named self": lambda s: _app(s).update(self=1),
        "|=": lambda s: s.__setitem__("application", _app(s).__ior__({"total": 4})),
        "move to the end": lambda s: _put(_app(s), "visits", _app(s).pop("visits")),
        "each slot": lambda s: [
            slot.update(n=1) for slot in _app(s).values() if type(slot) is dict
        ],
        "each item": lambda s: [_app(s)["queue"].append(name) for name, _ in _app(s).items()],
        "each key": lambda s: [_app(s)[name] for name in _app(s)],
        "through dict()": lambda s: dict(_app(s))["visits"]["kael"].update(count=7),
        "through .copy()": lambda s: _app(s).copy()["visits"]["kael"].update(count=7),
        "through copy.copy()": lambda s: copy.copy(_app(s))["visits"]["kael"].update(count=7),
        "through |": lambda s: (_app(s) | {})["visits"]["kael"].update(count=7),
        "through a right-hand |": lambda s: ({} | _app(s))["visits"]["kael"].update(count=7),
        "through **": lambda s: (lambda **slots: slots["visits"]["kael"].update(count=7))(
            **_app(s)
        ),
        "a new application": lambda s: _put(s, "application", {**_app(s), "total": 9}),
        "a set": lambda s: _app(s)["seen"].add(3),
        "an object of its own": lambda s: setattr(_app(s)["counted"], "n", 5),
        "a dict in a tuple": lambda s: _app(s)["pair"][0].update(left=9),
        "a defaultdict": lambda s: _app(s)["groups"]["blue"].append("mira"),
        "an OrderedDict": lambda s: _app(s)["ranks"]["first"].update(xp=2),
        "a bool for an int": lambda s: _put(_app(s)["flags"], "a", True),
        "a slot's entries in a new order": lambda s: _put(
            _app(s), "flags", dict(reversed(list(_app(s)["flags"].items())))
        ),
        "a branch beside application": lambda s: s["views"]["v1"].update(type="Other"),
        "json": lambda s: _put(_app(s), "text", json.dumps(_app(s)["visits"])),
        "deepcopy of the application": lambda s: _put(
            _app(s), "text", str(copy.deepcopy(_app(s))["visits"])
        ),
        "pickle of the application": lambda s: _put(
            _app(s), "text", str(pickle.loads(pickle.dumps(_app(s)))["visits"])
        ),
        "len, in, ==, reversed": lambda s: _put(
            _app(s),
            "facts",
            [len(_app(s)), "total" in _app(s), _app(s) == dict(_app(s)), list(reversed(_app(s)))],
        ),
        "a Counter of a slot": lambda s: _put(_app(s), "count", dict(Counter(_app(s)["flags"]))),
        "fromkeys": lambda s: _put(_app(s), "keys", type(_app(s)).fromkeys("ab")),
    }

    @pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES)
    def test_it_commits_what_a_full_copy_would(self, change):
        live = _state()
        before = _shape(live)
        expected = copy.deepcopy(live)
        change(expected)

        assert _shape(_reduce(live, change)) == _shape(expected)
        assert _shape(live) == before

    @pytest.mark.parametrize("missing", [lambda s: _app(s)["gone"], lambda s: _app(s).pop("gone")])
    def test_a_missing_slot_raises_as_a_dict_does(self, missing):
        with pytest.raises(KeyError, match="gone"):
            _reduce(_state(), missing)

    def test_a_slot_that_cannot_be_copied_is_never_the_stores_own(self):
        """The copy raises, and a reducer that catches that and reads again gets the error again."""
        lock = threading.Lock()
        live = {"application": {"jobs": {"kael": {"n": 0}, "lock": lock}}}

        def change(state):
            for read in (lambda: _app(state)["jobs"], lambda: access_slot(state, "jobs", "lock")):
                for _ in range(2):
                    with pytest.raises(TypeError, match="lock"):
                        read()
            access_slot(state, "jobs", "kael")["n"] = 5
            with pytest.raises(TypeError, match="lock"):
                _app(state)["jobs"]

        assert _reduce(live, change)["application"]["jobs"]["kael"] == {"n": 5}
        assert live["application"]["jobs"]["kael"] == {"n": 0}

    def test_random_reducers_agree_with_a_full_copy(self):
        """Helper and plain access mixed in every order, each result the next one's start."""

        def entry(state, slot, key):
            return access_slot(state, slot, key)

        steps = [
            lambda s, r: entry(s, "visits", f"u{r.randrange(5)}").update(n=r.randrange(9)),
            lambda s, r: _app(s)["visits"].setdefault(f"u{r.randrange(5)}", {}).update(n=1),
            lambda s, r: _app(s)["visits"].pop(f"u{r.randrange(5)}", None),
            lambda s, r: [slot.update(n=2) for slot in _app(s)["visits"].values()],
            lambda s, r: _app(s).pop("stats", None),
            lambda s, r: entry(s, "stats", "kael").setdefault("log", []).append(r.randrange(9)),
            lambda s, r: _put(_app(s), "stats", {"kael": {"n": r.randrange(9)}}),
            lambda s, r: read_slot(s, "visits", f"u{r.randrange(5)}", "n"),
            lambda s, r: _put(_app(s), "visits", {**_app(s)["visits"], "u1": {"n": 5}}),
            lambda s, r: _put(s, "application", {**_app(s), "total": r.randrange(9)}),
        ]
        rng = random.Random(7)
        live = {"views": {}, "application": {"visits": {f"u{i}": {"n": i} for i in range(5)}}}
        for _ in range(1500):
            seed, picked = rng.random(), rng.choices(steps, k=rng.randrange(1, 6))

            def change(state):
                r = random.Random(seed)
                for step in picked:
                    step(state, r)

            before, expected = json.dumps(live), copy.deepcopy(live)
            change(expected)
            result = _reduce(live, change)
            assert json.dumps(result) == json.dumps(expected)
            assert json.dumps(live) == before
            live = result


# // ========================================( Cost )======================================== // #


class TestOnlyWhatAReducerReadsIsCopied:
    """What an action costs follows what its reducer reads, not what the bot holds."""

    def test_parts_it_never_reads_stay_the_same_objects(self):
        live = _state()
        result = _reduce(live, lambda s: _app(s)["visits"]["kael"].update(count=5))

        assert result["views"] is live["views"]
        untouched = set(live["application"]) - {"visits"}
        assert all(result["application"][name] is live["application"][name] for name in untouched)
        assert result["application"]["visits"] is not live["application"]["visits"]

    def test_a_reducer_that_reads_nothing_leaves_the_state_as_it_is(self):
        live = _state()
        assert _reduce(live, lambda s: None) is live
        assert _reduce(live, lambda s: "application" in s and len(s)) is live

    @pytest.mark.parametrize(
        "use",
        [
            lambda s: access_slot(s, "visits", "kael").update(count=5),
            lambda s: read_slot(s, "visits", "kael", "count"),
            lambda s: StateStore.merge_scoped(s, "global", {"count": 5}, slot_name="shared"),
        ],
        ids=["access_slot", "read_slot", "merge_scoped"],
    )
    def test_a_helper_given_a_key_copies_that_entry_alone(self, use):
        live = _state()
        live["application"]["shared"] = {"global": {"count": 0}, "user:1": {"count": 0}}
        result = _reduce(live, use)
        assert result["application"]["visits"]["mira"] is live["application"]["visits"]["mira"]
        assert result["application"]["shared"]["user:1"] is live["application"]["shared"]["user:1"]

    def test_reading_the_slot_after_the_helper_copies_the_rest_and_keeps_the_entry(self):
        live = _state()

        def change(state):
            entry = access_slot(state, "visits", "kael")
            slot = state["application"]["visits"]
            assert slot["kael"] is entry
            slot["mira"]["count"] = 9
            entry["count"] = 5

        visits = _reduce(live, change)["application"]["visits"]
        assert (visits["kael"]["count"], visits["mira"]["count"]) == (5, 9)
        assert live["application"]["visits"]["mira"]["count"] == 2

    def test_read_slot_creates_nothing(self):
        live = _state()
        result = _reduce(live, lambda s: read_slot(s, "visits", "sera", "count", default=0))
        assert "sera" not in result["application"]["visits"]
        assert _reduce(live, lambda s: read_slot(s, "gone", "kael")) == live


# // ========================================( Commit )======================================== // #


class TestTheStoreKeepsPlainDicts:
    """Nothing of the working copy is left in what the store holds."""

    @pytest.mark.parametrize(
        "build",
        [
            lambda s: s,
            lambda s: {**s, "application": {**s["application"], "total": 4}},
            lambda s: {**s, "views": {}},
            lambda s: dict(s),
        ],
        ids=["the state", "spread twice", "spread once", "dict()"],
    )
    async def test_whatever_the_reducer_returns(self, build):
        store, seen = get_store(), []
        store.state["application"]["visits"] = {"kael": {"count": 1}}

        @cascade_reducer("KEEPS_PLAIN_DICTS")
        def keep(action, state):
            access_slot(state, "visits", "kael")["count"] += 1
            return build(state)

        store.on("KEEPS_PLAIN_DICTS", lambda action, state: seen.append(state))
        await store.dispatch("KEEPS_PLAIN_DICTS", {})
        for state in (store.state, seen[0]):
            assert type(state) is dict and type(state["application"]) is dict
            assert state["application"]["visits"] == {"kael": {"count": 2}}

    def test_a_returned_dict_that_refuses_writes_is_kept_as_it_is(self):
        class Frozen(dict):
            def __setitem__(self, key, value):
                raise TypeError("frozen")

        frozen = Frozen(application={"total": 1})
        assert committed_state(frozen) is frozen

    def test_the_application_kept_inside_the_state_is_a_plain_reading_dict(self):
        """Stored in itself or beside itself, it ends as a dict that copies nothing more."""
        live = _state()

        def change(state):
            app = state["application"]
            app["itself"] = app
            state["sessions"]["snapshot"] = [app]

        result = _reduce(live, change)
        assert result["application"]["itself"] is result["application"]
        kept = result["sessions"]["snapshot"][0]
        assert kept["visits"] is live["application"]["visits"]
        assert type(copy.deepcopy(kept)) is dict

    async def test_a_reducer_that_awaits_never_mixes_two_peoples_entries(self):
        """An entry copied before the await can be freed during it, and the next one made can take its
        ``id()``: a memo kept from part to part then handed Mira's key a copy of Kael's entry."""
        store, waiting = get_store(), asyncio.Event()
        app = store.state["application"]
        app["game"] = {"kael": {"hand": "KAEL'S CARDS"}}
        app["lobby"] = {}

        @cascade_reducer("AWAITS_BETWEEN_READS")
        async def play(action, state):
            access_slot(state, "game", "kael")["moves"] = 1
            await waiting.wait()
            assert state["application"]["lobby"] is not app["lobby"]
            return state

        playing = asyncio.create_task(store.dispatch("AWAITS_BETWEEN_READS", {}))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        freed = id(app["game"]["kael"])
        app["game"]["kael"] = None
        for _ in range(200):
            app["lobby"]["mira"] = {"hand": "MIRA'S CARDS"}
            if id(app["lobby"]["mira"]) == freed:
                break
            del app["lobby"]["mira"]
            app["lobby"]["mira"] = None
        waiting.set()
        await playing
        assert store.state["application"]["lobby"]["mira"] in (None, {"hand": "MIRA'S CARDS"})
        assert store.state["application"]["game"]["kael"] == {"hand": "KAEL'S CARDS", "moves": 1}
