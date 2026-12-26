"""Tree-wide structural invariants.

These do not exercise behavior. They assert properties that must hold at
every site in the library, so a shape that has already produced defects
cannot reappear at a seam nobody thought to review. The export walk in
``test_public_api.py`` is the precedent: one test retires a whole class of
recurring changelog entry.

The bar is deliberately high: an invariant fails only on a violation, never
on a legitimate site. Each one below names the family it closes and the rule
that makes a site legitimate, and an exception is judged against that rule.
"""

import ast
import importlib
import inspect
import pathlib
import pkgutil
import sys
import types

import pytest

LIBRARY = pathlib.Path(__file__).resolve().parent.parent / "cascadeui"


def _python_sources():
    return sorted(LIBRARY.rglob("*.py"))


def _rel(path: pathlib.Path) -> str:
    return str(path.relative_to(LIBRARY.parent)).replace("\\", "/")


# // ========================================( Discord call errors )======================================== // #


_DISCORD_CALL_TYPE_TAILS = {"HTTPException", "RateLimited"}
_CATCH_ALL_TAILS = {"Exception", "BaseException"}


def _handler_names(handler: ast.ExceptHandler) -> set:
    """Dotted names this ``except`` clause catches."""
    caught = handler.type
    if caught is None:
        return set()
    parts = caught.elts if isinstance(caught, ast.Tuple) else [caught]
    names = set()
    for part in parts:
        if isinstance(part, ast.Starred):
            part = part.value
        names.add(ast.unparse(part))
    return names


def _tail(name: str) -> str:
    """Last dotted segment of a name.

    A caught type reaches this test as whatever the source wrote, and the
    source is free to import it as ``discord.errors.HTTPException``, alias
    the module (``import discord as d``), or pull the bare name in with
    ``from discord import HTTPException`` -- the last shape already matches
    how several library modules import ``Interaction``, ``ButtonStyle``, and
    other discord.py names. A match on the full dotted string reads only the
    first of these; the tail is what survives all of them.
    """
    return name.rsplit(".", 1)[-1]


def _reads_http_field(handler: ast.ExceptHandler) -> bool:
    """Whether the handler discriminates on the caught exception's ``.code``/``.status``.

    Those fields are what an HTTP error carries and a transport error does
    not, so a handler reading one off the bound exception is deliberately
    narrow rather than accidentally so. The read must resolve to the name
    this handler bound (``except ... as e`` -> ``e.status`` or
    ``getattr(e, "status", ...)``); an unrelated ``.status`` elsewhere in
    the handler's body (a different object, an unrelated dict key sharing
    the word) does not discriminate on the exception at all and must not
    excuse the catch.
    """
    if handler.name is None:
        return False
    for node in ast.walk(handler):
        if (
            isinstance(node, ast.Attribute)
            and node.attr in {"code", "status"}
            and isinstance(node.value, ast.Name)
            and node.value.id == handler.name
        ):
            return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == handler.name
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in {"code", "status"}
        ):
            return True
    return False


def _has_catch_all(try_node: ast.Try) -> bool:
    """Whether a bare ``except Exception`` handles whatever the narrow one missed.

    Checks both a sibling handler (``except HTTPException: ... except
    Exception: ...``) and a bundled tuple (``except (HTTPException,
    Exception):``) -- the tuple form catches the same ground in one clause
    and is just as complete a backstop.
    """
    for handler in try_node.handlers:
        if handler.type is None:
            return True
        if any(_tail(n) in _CATCH_ALL_TAILS for n in _handler_names(handler)):
            return True
    return False


def _narrow_discord_handlers():
    """Every ``except`` naming a Discord HTTP type without the shared tuple."""
    offenders = []
    for path in _python_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Try):
                continue
            if _has_catch_all(node):
                continue
            for handler in node.handlers:
                names = _handler_names(handler)
                if "DISCORD_CALL_ERRORS" in names:
                    continue
                if not any(_tail(n) in _DISCORD_CALL_TYPE_TAILS for n in names):
                    continue
                if _reads_http_field(handler):
                    continue
                offenders.append(f"{_rel(path)}:{handler.lineno}")
    return offenders


_TIMEOUT_TAILS = {"TimeoutError"}
_WIDE_TAILS = {"DISCORD_CALL_ERRORS", "_TRANSPORT_ERRORS"}


def _tails(handler: ast.ExceptHandler) -> set:
    return {_tail(n) for n in _handler_names(handler)}


def _shadowed_timeout_handlers():
    """``except TimeoutError`` clauses below a ``DISCORD_CALL_ERRORS`` or
    ``_TRANSPORT_ERRORS`` clause of the same ``try``, which takes every timeout first.
    """
    offenders = []
    for path in _python_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Try):
                continue
            wide_above = False
            for handler in node.handlers:
                tails = _tails(handler)
                if wide_above and tails & _TIMEOUT_TAILS:
                    offenders.append(f"{_rel(path)}:{handler.lineno}")
                wide_above = wide_above or bool(tails & _WIDE_TAILS)
    return offenders


def _transport_handlers_missing_the_timeout():
    """``except aiohttp.ClientError`` clauses whose ``try`` lets aiohttp's total timeout out."""
    offenders = []
    for path in _python_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Try) or _has_catch_all(node):
                continue
            covered = set().union(*(_tails(h) for h in node.handlers))
            if covered & (_TIMEOUT_TAILS | _WIDE_TAILS):
                continue
            for handler in node.handlers:
                if "ClientError" in _tails(handler):
                    offenders.append(f"{_rel(path)}:{handler.lineno}")
    return offenders


def _client_error_checks_outside_a_timeout():
    """``isinstance(e, aiohttp.ClientError)`` where ``e`` may be any failed connection.

    Beside a ``TimeoutError`` check, or inside a clause that catches one, it asks
    which kind of timeout ``e`` is. Anywhere else it means "the connection
    failed", which a bare ``ConnectionError`` is too.
    """
    offenders = []

    def visit(node, path, about_timeouts):
        if isinstance(node, ast.ExceptHandler):
            about_timeouts = bool(_tails(node) & _TIMEOUT_TAILS)
        elif isinstance(node, ast.BoolOp):
            about_timeouts = about_timeouts or any(
                _tail(ast.unparse(call.args[1])) in _TIMEOUT_TAILS
                for call in node.values
                if isinstance(call, ast.Call) and len(call.args) == 2
            )
        elif (
            isinstance(node, ast.Call)
            and ast.unparse(node.func) == "isinstance"
            and _tail(ast.unparse(node.args[1])) == "ClientError"
            and not about_timeouts
        ):
            offenders.append(f"{_rel(path)}:{node.lineno}")
        for child in ast.iter_child_nodes(node):
            visit(child, path, about_timeouts)

    for path in _python_sources():
        visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)), path, False)
    return offenders


class TestDiscordCallErrorsIsTheOnlyCatchTuple:
    """A Discord call fails in five sibling ways, not one.

    ``RateLimited`` is a sibling of ``HTTPException`` rather than a
    subclass. ``aiohttp.ClientError`` is a third sibling carrying no HTTP
    status at all: a request that never reached Discord raises from the
    transport. aiohttp's total timeout is a fourth, a plain
    ``asyncio.TimeoutError`` that is not a ``ClientError``, and discord.py sets
    no timeout of its own, so aiohttp's 300 s default applies. A socket error
    that reaches discord.py unwrapped is a fifth: its request raises a plain
    ``ConnectionError`` as it came. Each has
    escaped a handler that named only the others, so the shared tuple
    exists to be the one place the set is written down.

    A narrow ``except discord.HTTPException`` stays legitimate in two
    shapes. It may read ``.code`` or ``.status``, discriminating on a field
    an HTTP error carries and a transport error does not, so widening it
    would route a connection failure into a branch built for a status code.
    Or the same ``try`` may carry a bare ``except Exception``, which already
    handles whatever the narrow clause missed. Anything else must catch
    ``DISCORD_CALL_ERRORS``.
    """

    def test_no_narrow_handler_outside_the_documented_shape(self):
        offenders = _narrow_discord_handlers()

        assert not offenders, (
            "These handlers name a Discord HTTP type without catching "
            "DISCORD_CALL_ERRORS, and without reading .code or .status to "
            "justify the narrowness. A transport failure escapes them: "
            f"{offenders}"
        )

    def test_the_shared_tuple_carries_every_sibling(self):
        import asyncio

        import aiohttp
        import discord

        from cascadeui.utils.responses import DISCORD_CALL_ERRORS

        assert discord.HTTPException in DISCORD_CALL_ERRORS
        assert discord.RateLimited in DISCORD_CALL_ERRORS
        assert aiohttp.ClientError in DISCORD_CALL_ERRORS
        assert asyncio.TimeoutError in DISCORD_CALL_ERRORS
        assert ConnectionError in DISCORD_CALL_ERRORS
        # None subclasses another, which is why naming one is never enough.
        assert not issubclass(discord.RateLimited, discord.HTTPException)
        assert not issubclass(aiohttp.ClientError, discord.HTTPException)
        assert not issubclass(asyncio.TimeoutError, aiohttp.ClientError)
        assert not issubclass(ConnectionError, (aiohttp.ClientError, asyncio.TimeoutError))

    @pytest.mark.parametrize(
        "error", [ConnectionResetError, BrokenPipeError, ConnectionAbortedError]
    )
    async def test_a_socket_error_discord_py_raises_as_it_came_is_caught(self, error):
        """Through discord.py's own request, with a session whose connection fails."""
        import asyncio

        from discord.http import HTTPClient, Route

        from cascadeui import DISCORD_CALL_ERRORS

        class Session:
            def request(self, *args, **kwargs):
                raise error("the connection failed")

        http = HTTPClient(asyncio.get_running_loop())
        http._HTTPClient__session = Session()
        http._global_over = asyncio.Event()
        http._global_over.set()

        with pytest.raises(error) as raised:
            await http.request(Route("GET", "/users/@me"))
        assert isinstance(raised.value, DISCORD_CALL_ERRORS)

    def test_a_failed_connection_is_judged_by_both_its_types(self):
        """A check for ``aiohttp.ClientError`` alone sends a bare reset down another branch.

        ``refresh()`` raised it as a refusal, over a panel that was fine. Use
        ``_CONNECTION_ERRORS``.
        """
        offenders = _client_error_checks_outside_a_timeout()

        assert not offenders, f"These judge a failed connection by ClientError alone: {offenders}"

    def test_a_transport_clause_also_catches_the_total_timeout(self):
        """``except aiohttp.ClientError`` alone lets the total timeout out.

        Catch ``_TRANSPORT_ERRORS`` (or the whole tuple) instead, or give the
        same ``try`` a ``TimeoutError`` clause of its own.
        """
        offenders = _transport_handlers_missing_the_timeout()

        assert not offenders, (
            "These catch aiohttp.ClientError without the total timeout, a plain "
            f"TimeoutError, in the same try: {offenders}"
        )

    def test_no_timeout_clause_sits_below_the_tuple(self):
        """The library's own bounds raise the same ``asyncio.TimeoutError``.

        A ``try`` that answers a bound differently (a stall that may have
        reached Discord, as opposed to a request that never left) puts its
        ``TimeoutError`` clause first, or splits on ``isinstance`` inside one
        clause. Below the tuple it is never reached.
        """
        offenders = _shadowed_timeout_handlers()

        assert not offenders, (
            "These TimeoutError clauses sit below a clause catching "
            f"DISCORD_CALL_ERRORS, which already takes every timeout: {offenders}"
        )


# // ========================================( Collected view exits )======================================== // #


def _exits_outside_the_helper():
    """``X.exit(...)`` calls whose receiver is neither ``self`` nor ``super()``."""
    offenders = []
    for path in _python_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if func.name == "_exit_or_successor":
                continue
            for node in ast.walk(func):
                if not (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "exit"
                ):
                    continue
                receiver = node.func.value
                if isinstance(receiver, ast.Name) and receiver.id == "self":
                    continue
                if (
                    isinstance(receiver, ast.Call)
                    and isinstance(receiver.func, ast.Name)
                    and receiver.func.id == "super"
                ):
                    continue
                offenders.append(f"{_rel(path)}:{node.lineno}")
    return offenders


class TestCollectedViewsExitThroughTheHelper:
    """A view the library collected can hand its place on before it is closed.

    ``exit()`` on a view that navigated away with ``push()`` or ``pop()``
    does nothing, since a caller holding that view means it. Library code
    that closes a view it found in a registry, a snapshot, or an attachment
    list means the panel, so it calls ``_exit_or_successor``, which exits
    whichever view holds the place once any navigation in flight settles. A
    view closing itself (``self.exit()``, ``super().exit()``) is the other
    legitimate shape. Each site this rule found closed a panel's former view
    and left the one on screen live.
    """

    def test_no_exit_on_a_collected_view_bypasses_the_helper(self):
        offenders = _exits_outside_the_helper()

        assert not offenders, (
            "These call exit() on a view other than self, so a push or pop that "
            "lands while they run leaves the view on screen live. Call "
            f"_exit_or_successor() instead: {offenders}"
        )


def _wait_for_calls(source: str) -> list:
    """Line numbers of calls to ``asyncio.wait_for`` in ``source``, however imported.

    Resolved through the module's imports, so ``import asyncio as aio`` and
    ``from asyncio import wait_for as bounded`` are found, while a method that
    happens to share the name (discord.py's ``bot.wait_for("message")``) is not.
    """
    tree = ast.parse(source)
    modules, submodules, functions = set(), set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "asyncio":
                    modules.add(alias.asname or "asyncio")
                elif alias.name == "asyncio.tasks":
                    if alias.asname:
                        submodules.add(alias.asname)
                    else:
                        modules.add("asyncio")
        elif isinstance(node, ast.ImportFrom) and node.module in ("asyncio", "asyncio.tasks"):
            for alias in node.names:
                if alias.name == "wait_for":
                    functions.add(alias.asname or "wait_for")
                elif alias.name == "tasks" and node.module == "asyncio":
                    submodules.add(alias.asname or "tasks")
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in functions:
            lines.append(node.lineno)
        elif isinstance(func, ast.Attribute) and func.attr == "wait_for":
            owner = func.value
            if isinstance(owner, ast.Name) and owner.id in submodules:
                lines.append(node.lineno)
                continue
            if isinstance(owner, ast.Attribute) and owner.attr == "tasks":
                owner = owner.value
            if isinstance(owner, ast.Name) and owner.id in modules:
                lines.append(node.lineno)
    return lines


class TestTheLibraryBoundsWithoutWaitFor:
    """``asyncio.wait_for`` on 3.10 and 3.11 returns its result when the caller
    is cancelled as the work finishes, and the cancel is lost: a teardown that
    cancelled a view's render found it still running. The library bounds its
    awaits with ``_bounded_wait`` in ``utils/tasks.py`` instead."""

    def test_no_library_module_calls_asyncio_wait_for(self):
        offenders = [
            f"{_rel(path)}:{line}"
            for path in _python_sources()
            for line in _wait_for_calls(path.read_text(encoding="utf-8"))
        ]

        assert not offenders, (
            "These call asyncio.wait_for, which loses a cancel on Python 3.10 and "
            f"3.11. Use _bounded_wait from cascadeui.utils.tasks: {offenders}"
        )

    def test_the_check_resolves_imports(self):
        found = _wait_for_calls(
            "import asyncio\n"
            "import asyncio as aio\n"
            "import asyncio.tasks as t\n"
            "from asyncio import wait_for as bounded\n"
            "from asyncio import tasks\n"
            "async def f(bot, x):\n"
            "    await asyncio.wait_for(x, 1)\n"
            "    await aio.wait_for(x, 1)\n"
            "    await asyncio.tasks.wait_for(x, 1)\n"
            "    await bounded(x, 1)\n"
            "    await t.wait_for(x, 1)\n"
            "    await tasks.wait_for(x, 1)\n"
            "    await bot.wait_for('message')\n"
            "    await x.wait_for(1)\n"
        )

        assert found == [7, 8, 9, 10, 11, 12]


# // ========================================( Signature reads )======================================== // #


def _signature_calls(source: str) -> list:
    """``(function, line)`` for each call to ``inspect.signature`` in ``source``, however imported."""
    tree = ast.parse(source)
    modules, functions = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(a.asname or a.name for a in node.names if a.name == "inspect")
        elif isinstance(node, ast.ImportFrom) and node.module == "inspect":
            functions.update(a.asname or a.name for a in node.names if a.name == "signature")
    found = []

    def visit(node, owner):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, child.name)
                continue
            if isinstance(child, ast.Call):
                func = child.func
                if (isinstance(func, ast.Name) and func.id in functions) or (
                    isinstance(func, ast.Attribute)
                    and func.attr == "signature"
                    and isinstance(func.value, ast.Name)
                    and func.value.id in modules
                ):
                    found.append((owner, child.lineno))
            visit(child, owner)

    visit(tree, None)
    return found


class TestSignaturesAreReadThroughTheHelper:
    """``inspect.signature()`` on Python 3.12 and earlier compares the object it
    reads with ``type``, which calls a callable object's own ``__eq__``; one that
    reads an attribute of the other side raised from inside the library. A
    user's callable is read through ``utils.hooks._read_signature`` instead.
    ``testing._refuse_as_discord_does`` reads discord.py's own methods."""

    _ALLOWED = {
        ("cascadeui/utils/hooks.py", "_read_signature"),
        ("cascadeui/testing.py", "_refuse_as_discord_does"),
    }

    def test_no_other_library_function_calls_inspect_signature(self):
        offenders = [
            f"{_rel(path)}:{line} in {owner}"
            for path in _python_sources()
            for owner, line in _signature_calls(path.read_text(encoding="utf-8"))
            if (_rel(path), owner) not in self._ALLOWED
        ]

        assert not offenders, (
            "These call inspect.signature() directly, which calls a callable object's "
            f"__eq__ on Python 3.12 and earlier. Use utils.hooks._read_signature: {offenders}"
        )

    def test_the_check_resolves_imports(self):
        found = _signature_calls(
            "import inspect\n"
            "import inspect as i\n"
            "from inspect import signature as sig\n"
            "def f(fn, item):\n"
            "    inspect.signature(fn)\n"
            "    i.signature(fn)\n"
            "    sig(fn)\n"
            "    item.signature(fn)\n"
            "    item_signature(fn)\n"
        )

        assert found == [("f", 5), ("f", 6), ("f", 7)]


# // ========================================( Renamed methods )======================================== // #


def _old_name_uses(source: str, old_names) -> list:
    """Lines reading a renamed method's old name as an attribute."""
    return sorted(
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Attribute) and node.attr in old_names
    )


class TestTheLibraryUsesNoDeprecatedName:
    """A library call to a renamed method's old name has two costs: the
    warning names the user's code, since it is attributed to the first frame
    outside the library, and the call bypasses an override of the new name.
    A removed name raises AttributeError on a path no test may reach. The old
    names come from the tables the class-definition checks read, so a rename
    or removal added there is covered here."""

    def test_no_library_module_reads_an_old_name(self):
        from cascadeui.utils.deprecation import _RENAMED_ATTRIBUTES
        from cascadeui.views.base import _REMOVED_METHODS, _RENAMED_METHODS

        old_names = {old for old, *_ in (*_RENAMED_METHODS, *_REMOVED_METHODS)}
        old_names |= {old for _, old, *_ in _RENAMED_ATTRIBUTES}
        # PaginatedRegion keeps set_page() as its own name (it moves without
        # drawing); the paginator view's old set_page() is read only in views/.
        own_name = {"components/patterns/v2.py": {"set_page"}}
        offenders = [
            f"{_rel(path)}:{line}"
            for path in _python_sources()
            for line in _old_name_uses(
                path.read_text(encoding="utf-8"),
                old_names - own_name.get(_rel(path).split("/", 1)[1], set()),
            )
        ]

        assert not offenders, f"These use a deprecated method name: {offenders}"

    def test_the_check_finds_calls_and_skips_definitions(self):
        found = _old_name_uses(
            "class V:\n"
            "    async def _safe_defer(self, i):\n"
            "        name = '_safe_defer'\n"
            "    async def f(self, i):\n"
            "        await self._safe_defer(i)\n"
            "        return super()._build_refresh_button()\n",
            {"_safe_defer", "_build_refresh_button"},
        )

        assert found == [5, 6]


def _library_aliases() -> dict:
    """Every ``renamed_from`` alias the library defines: old name to the release it was deprecated in."""
    import inspect
    import sys

    import cascadeui  # noqa: F401  (loads every module that defines an alias)

    found = {}
    for name, module in list(sys.modules.items()):
        if not name.startswith("cascadeui"):
            continue
        for _, klass in inspect.getmembers(module, inspect.isclass):
            for old, value in vars(klass).items():
                since = getattr(value, "_cascadeui_since", None)
                if since is not None:
                    found.setdefault(old, set()).add(since)
    return found


def _shadowed_tests(source: str) -> list:
    """Test functions a later definition of the same name replaces, in one class or at module level."""
    tree = ast.parse(source)
    scopes = [tree] + [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
    shadowed = []
    for scope in scopes:
        seen = set()
        for node in scope.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
                "test_"
            ):
                if node.name in seen:
                    shadowed.append(f"{getattr(scope, 'name', '<module>')}.{node.name}")
                seen.add(node.name)
    return shadowed


class TestNoTestIsShadowed:
    """A second test of the same name replaces the first without a word, so
    the first never runs and the suite stays green: a rename made two view
    tests take names the region's tests in the same class already held."""

    def test_no_test_file_defines_a_test_name_twice(self):
        found = {
            path.name: names
            for path in sorted(pathlib.Path(__file__).parent.glob("test_*.py"))
            if (names := _shadowed_tests(path.read_text(encoding="utf-8")))
        }

        assert not found, f"These tests are replaced by a later one of the same name: {found}"

    def test_the_check_finds_a_repeat_in_a_class_and_at_module_level(self):
        found = _shadowed_tests(
            "class T:\n"
            "    def test_a(self): pass\n"
            "    async def test_a(self): pass\n"
            "    def helper(self): pass\n"
            "    def helper(self): pass\n"
            "def test_b(): pass\n"
            "def test_b(): pass\n"
        )

        assert sorted(found) == ["<module>.test_b", "T.test_a"]


class TestEveryDeprecationNamesItsWindow:
    """A deprecated name is removed at a minor release once two minor releases
    and six months have passed since the release that first warned, so each
    one carries that release, its warning says when it can go, and the
    stability page lists it with the same release."""

    def test_an_aliases_warning_names_its_release_and_the_earliest_removal(self):
        from cascadeui import StatefulView

        view = StatefulView()
        with pytest.warns(DeprecationWarning) as seen:
            view._freeze_components()

        assert str(seen[0].message) == (
            "_freeze_components() is deprecated since 4.0.0; it can be removed in a minor "
            "release from 4.2.0 on, once 6 months have passed since 4.0.0: call "
            "freeze_components() instead."
        )

    def test_the_window_counts_two_minor_releases_from_the_one_that_warned(self):
        from cascadeui.utils.deprecation import removal_note

        assert "from 4.4.0 on" in removal_note("4.2.0")
        assert "from 5.2.0 on" in removal_note("5.0.0")

    def test_the_stability_page_lists_every_alias_with_its_release(self):
        import re

        aliases = _library_aliases()
        page = (LIBRARY.parent / "docs" / "stability.md").read_text(encoding="utf-8")
        # A table row: | `old()` or `old` ... | `new` | release |
        rows = dict(
            re.findall(r"^\| `(\w+)(?:\(\))?`[^|]*\|[^|]*\| *(\d+\.\d+\.\d+) *\|", page, re.M)
        )

        assert aliases, "no alias was found; the walk reads nothing"
        assert all(len(releases) == 1 for releases in aliases.values()), aliases
        wrong = {
            old: (releases, rows.get(old))
            for old, releases in aliases.items()
            if rows.get(old) not in releases
        }
        assert not wrong, f"stability.md disagrees with the library on: {wrong}"


# // ========================================( Identity )======================================== // #

# Lists holding objects a user's class can define ``__eq__`` on.
_HELD_BY_IDENTITY = {"_attached_children", "_perf_edit_stack", "_extra_items"}


def _equality_uses(source: str) -> list:
    """Lines removing from, or testing membership in, a watched list by ``==``."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("remove", "index", "count")
            and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr in _HELD_BY_IDENTITY
        ):
            found.append(node.lineno)
        elif isinstance(node, ast.Compare) and any(
            isinstance(op, (ast.In, ast.NotIn))
            and isinstance(right, ast.Attribute)
            and right.attr in _HELD_BY_IDENTITY
            for op, right in zip(node.ops, node.comparators)
        ):
            found.append(node.lineno)
    return sorted(found)


class TestUserObjectsAreMatchedByIdentity:
    """``list.remove`` and ``in`` call ``__eq__``, which a view class may define
    to call two different views equal, and a perf counter is a list equal to
    any other with the same count. The library matches these lists' members
    by identity, through ``utils.identity``."""

    def test_holds_and_drop_match_by_identity(self):
        from cascadeui.utils.identity import _drop, _holds

        class Same:
            def __eq__(self, other):
                return True

            __hash__ = object.__hash__

        first, second = Same(), Same()
        items = [first, second]
        assert _holds(items, second) and not _holds([first], second)
        _drop(items, second)
        assert items == [first] and items[0] is first
        _drop(items, second)
        assert len(items) == 1

    def test_no_library_module_compares_them_by_equality(self):
        offenders = [
            f"{_rel(path)}:{line}"
            for path in _python_sources()
            for line in _equality_uses(path.read_text(encoding="utf-8"))
        ]

        assert not offenders, f"These match a view or counter by ==: {offenders}"

    def test_the_check_finds_remove_and_in_and_skips_iteration(self):
        found = _equality_uses(
            "def f(self, view, child):\n"
            "    for c in self._attached_children:\n"
            "        pass\n"
            "    kept = [c for c in self._attached_children if c is not view]\n"
            "    if view in self._attached_children:\n"
            "        self._attached_children.remove(view)\n"
            "    if child not in parent._extra_items:\n"
            "        self._perf_edit_stack.remove(child)\n"
            "    self._others.remove(view)\n",
        )

        assert found == [5, 6, 7, 8]


# // ========================================( Destroyed coroutines )======================================== // #

_NESTED_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _own_nodes(func) -> list:
    """Nodes in ``func``'s body, leaving out the functions and classes it defines."""
    found, stack = [], list(ast.iter_child_nodes(func))
    while stack:
        node = stack.pop()
        found.append(node)
        if not isinstance(node, _NESTED_SCOPES):
            stack.extend(ast.iter_child_nodes(node))
    return found


def _passes_generator_exit(handler: ast.ExceptHandler) -> bool:
    return (
        {_tail(name) for name in _handler_names(handler)} == {"GeneratorExit"}
        and len(handler.body) == 1
        and isinstance(handler.body[0], ast.Raise)
        and handler.body[0].exc is None
    )


def _skips_when_destroyed(finalbody: list) -> bool:
    """Whether a ``finally`` opens with ``if _destroyed(): raise``."""
    first = finalbody[0]
    return (
        isinstance(first, ast.If)
        and not first.orelse
        and isinstance(first.test, ast.Call)
        and _tail(ast.unparse(first.test.func)) == "_destroyed"
        and not first.test.args
        and len(first.body) == 1
        and isinstance(first.body[0], ast.Raise)
        and first.body[0].exc is None
    )


def _is_sync_context_manager(func) -> bool:
    return isinstance(func, ast.FunctionDef) and any(
        _tail(ast.unparse(d)) == "contextmanager" for d in func.decorator_list
    )


def _cleanup_a_destroyed_coroutine_runs(source: str) -> list:
    """Lines of catch-all handlers and ``finally`` bodies a ``GeneratorExit`` reaches.

    A synchronous context manager entered across an await gets the
    coroutine's ``GeneratorExit`` too, at its ``yield``; only its catch-all
    handlers count, since its ``finally`` undoes what it set up, which is
    owed whenever the block ends.
    """
    found = []
    for func in ast.walk(ast.parse(source)):
        manager = _is_sync_context_manager(func)
        if not (isinstance(func, ast.AsyncFunctionDef) or manager):
            continue
        body = _own_nodes(func)
        if not manager and any(isinstance(node, (ast.Yield, ast.YieldFrom)) for node in body):
            continue
        for node in body:
            if not isinstance(node, ast.Try):
                continue
            for index, handler in enumerate(node.handlers):
                catches_all = handler.type is None or "BaseException" in {
                    _tail(name) for name in _handler_names(handler)
                }
                if catches_all and not any(map(_passes_generator_exit, node.handlers[:index])):
                    found.append(handler.lineno)
            if node.finalbody and not manager and not _skips_when_destroyed(node.finalbody):
                found.append(node.finalbody[0].lineno)
    return sorted(found)


class TestDestroyedCoroutinesRunNoCleanup:
    """A coroutine destroyed unfinished (its loop closed without cancelling
    its task) is closed with ``GeneratorExit``, often with no loop running and
    from another context. Cleanup there raises out of ``close()``: an
    ``await`` as "coroutine ignored GeneratorExit", ``asyncio.current_task()``
    as "no running event loop", a context variable's reset as "created in a
    different Context", a cancel or a lock release as "Event loop is closed".
    A cut-off close's handler showed it at a program end. So every catch-all
    in a coroutine lets ``GeneratorExit`` through a clause above it, and every
    ``finally`` opens with ``if _destroyed(): raise``. Whether cleanup reaches
    the loop cannot be read from its body (that close reached it through a
    helper), so the rule covers all of it. A synchronous context manager
    entered across an await gets the same ``GeneratorExit`` at its ``yield``,
    so its catch-all handlers follow the rule too.

    Async generators are left out: one closed early on a live loop gets
    ``GeneratorExit`` too, and its cleanup is meant to run. For the same
    reason an ``async with`` exit in a destroyed coroutine still runs."""

    def test_every_handler_and_finally_in_a_coroutine_skips_a_destroyed_run(self):
        offenders = [
            f"{_rel(path)}:{line}"
            for path in _python_sources()
            for line in _cleanup_a_destroyed_coroutine_runs(path.read_text(encoding="utf-8"))
        ]

        assert not offenders, (
            "These run when their coroutine is destroyed, with its loop gone. Put "
            "'except GeneratorExit: raise' above a catch-all handler, and open a finally "
            f"with 'if _destroyed(): raise' (cascadeui.utils.tasks): {offenders}"
        )

    def test_the_check_reads_coroutines_only(self):
        found = _cleanup_a_destroyed_coroutine_runs(
            "async def f():\n"
            "    try:\n"
            "        await g()\n"
            "    except BaseException:\n"
            "        raise\n"
            "    finally:\n"
            "        cleanup()\n"
            "    try:\n"
            "        await g()\n"
            "    except GeneratorExit:\n"
            "        raise\n"
            "    except BaseException:\n"
            "        raise\n"
            "    finally:\n"
            "        if _destroyed():\n"
            "            raise\n"
            "        cleanup()\n"
            "    try:\n"
            "        await g()\n"
            "    except GeneratorExit:\n"
            "        pass\n"
            "    except:\n"
            "        raise\n"
            "    finally:\n"
            "        cleanup()\n"
            "        if _destroyed():\n"
            "            raise\n"
            "    def h():\n"
            "        try:\n"
            "            pass\n"
            "        finally:\n"
            "            cleanup()\n"
            "async def rows():\n"
            "    try:\n"
            "        yield\n"
            "    finally:\n"
            "        await cleanup()\n"
        )

        assert found == [4, 7, 22, 25]

    def test_the_check_reads_the_handlers_of_a_synchronous_context_manager(self):
        """A build guard entered across an await put the tree back while its
        coroutine was destroyed, and the import inside ``clear_items()``
        raised at interpreter shutdown."""
        found = _cleanup_a_destroyed_coroutine_runs(
            "@contextlib.contextmanager\n"
            "def kept(self):\n"
            "    try:\n"
            "        yield\n"
            "    except BaseException:\n"
            "        restore()\n"
            "        raise\n"
            "    finally:\n"
            "        reset()\n"
            "@contextmanager\n"
            "def passed(self):\n"
            "    try:\n"
            "        yield\n"
            "    except GeneratorExit:\n"
            "        raise\n"
            "    except BaseException:\n"
            "        restore()\n"
            "        raise\n"
            "def plain():\n"
            "    try:\n"
            "        yield\n"
            "    except BaseException:\n"
            "        raise\n"
        )

        assert found == [5]


def _resets_in_context_managers(source: str) -> list:
    """Lines where a context manager calls ``.reset()`` itself.

    A context manager here is a function decorated ``contextmanager`` or
    ``asynccontextmanager``, or an ``__exit__`` or ``__aexit__`` method.
    """
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        decorators = {
            d.attr if isinstance(d, ast.Attribute) else getattr(d, "id", None)
            for d in node.decorator_list
        }
        if not (
            decorators & {"contextmanager", "asynccontextmanager"}
            or node.name in ("__exit__", "__aexit__")
        ):
            continue
        for inner in ast.walk(node):
            if (
                isinstance(inner, ast.Call)
                and isinstance(inner.func, ast.Attribute)
                and inner.func.attr == "reset"
            ):
                found.append(inner.lineno)
    return found


class TestContextManagersResetThroughTheHelper:
    """A context manager's exit runs in the context of whatever closes the
    coroutine using it. A coroutine destroyed with its loop is closed from
    another context, where a context variable's reset raises ``ValueError``,
    which replaced the ``GeneratorExit`` every ``if _destroyed(): raise``
    further out reads: a destroyed click ran its whole cleanup and called the
    view's ``on_error`` with "Event loop is closed". ``_reset_var`` leaves the
    variable alone there, where the set was never visible."""

    def test_every_context_manager_resets_through_the_helper(self):
        offenders = [
            f"{_rel(path)}:{line}"
            for path in _python_sources()
            for line in _resets_in_context_managers(path.read_text(encoding="utf-8"))
        ]

        assert not offenders, (
            "Reset a context variable from a context manager with "
            f"cascadeui.utils.tasks._reset_var(var, token): {offenders}"
        )

    def test_the_check_reads_context_managers_only(self):
        found = _resets_in_context_managers(
            "@contextlib.contextmanager\n"
            "def scope():\n"
            "    token = VAR.set(1)\n"
            "    try:\n"
            "        yield\n"
            "    finally:\n"
            "        VAR.reset(token)\n"
            "@contextmanager\n"
            "def other():\n"
            "    token = VAR.set(1)\n"
            "    try:\n"
            "        yield\n"
            "    finally:\n"
            "        _reset_var(VAR, token)\n"
            "async def coro():\n"
            "    token = VAR.set(1)\n"
            "    VAR.reset(token)\n"
            "@contextlib.asynccontextmanager\n"
            "async def ascope():\n"
            "    token = VAR.set(1)\n"
            "    try:\n"
            "        yield\n"
            "    finally:\n"
            "        VAR.reset(token)\n"
            "class Scope:\n"
            "    async def __aexit__(self, *exc):\n"
            "        VAR.reset(self._token)\n"
            "    def __exit__(self, *exc):\n"
            "        VAR.reset(self._token)\n"
        )

        assert sorted(found) == [7, 24, 27, 29]


# // ========================================( Exception types )======================================== // #


_TYPE_PREDICATES = {"isinstance", "issubclass", "callable"}

# The placement validator judges a whole tree against Discord's rules and
# raises ValueError for every tree Discord would refuse, a node's id of the
# wrong type included; its callers catch that one class.
_TREE_VALIDATORS = {"cascadeui/views/_placement.py"}


def _is_type_predicate(node) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _TYPE_PREDICATES
    )


def _negates_a_type_predicate(test) -> bool:
    return any(
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.Not)
        and _is_type_predicate(node.operand)
        for node in ast.walk(test)
    )


def _raises_value_error(node) -> bool:
    exc = node.exc
    if isinstance(exc, ast.Call):
        exc = exc.func
    return isinstance(exc, ast.Name) and exc.id == "ValueError"


def _own_raises(statements) -> list:
    """``raise ValueError`` nodes in ``statements``, not counting a nested ``if`` or scope."""
    found, stack = [], list(statements)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.If,) + _NESTED_SCOPES):
            continue
        if isinstance(node, ast.Raise) and _raises_value_error(node):
            found.append(node)
        stack.extend(ast.iter_child_nodes(node))
    return found


def _value_errors_on_a_type_check(source: str) -> list:
    """Line numbers of a ``raise ValueError`` that refuses a value for its type.

    The raise is in the body of an ``if`` whose test negates a type predicate
    (``not isinstance(...)``, ``not callable(...)``), or in the ``else`` of an
    ``if`` that is a type predicate alone. A predicate used to narrow before
    a range or length check (``isinstance(x, str) and len(x) > n``) is not a
    refusal of the type, so it is left alone.
    """
    lines = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.If):
            continue
        if _negates_a_type_predicate(node.test):
            lines.extend(raise_.lineno for raise_ in _own_raises(node.body))
        if _is_type_predicate(node.test):
            lines.extend(raise_.lineno for raise_ in _own_raises(node.orelse))
    return sorted(lines)


class TestAWrongTypeRaisesTypeError:
    """A value of the wrong kind raises ``TypeError`` and one of the right kind
    outside its range ``ValueError``, as Python's own built-ins do. The class
    attribute table raised ``ValueError`` for ``owner_only = 1`` while
    ``StatefulButton(owner_only=1)`` raised ``TypeError``, and a check testing
    type and range in one condition gave ``"5"`` and ``-5`` the same class. A
    check of both kinds splits into a type refusal and a range refusal."""

    def test_no_library_module_refuses_a_type_with_value_error(self):
        offenders = [
            f"{_rel(path)}:{line}"
            for path in _python_sources()
            if _rel(path) not in _TREE_VALIDATORS
            for line in _value_errors_on_a_type_check(path.read_text(encoding="utf-8"))
        ]

        assert not offenders, (
            "These raise ValueError for a value of the wrong type. Raise TypeError "
            f"for the type and ValueError only for a value of the right type: {offenders}"
        )

    def test_the_check_reads_type_refusals_only(self):
        found = _value_errors_on_a_type_check(
            "def f(x, y):\n"
            "    if not isinstance(x, int) or isinstance(x, bool):\n"
            "        raise ValueError('type')\n"
            "    if x <= 0:\n"
            "        raise ValueError('range')\n"
            "    if not callable(y) or not y:\n"
            "        raise ValueError('mixed')\n"
            "    if isinstance(x, str) and len(x) > 4:\n"
            "        raise ValueError('narrowed length')\n"
            "    if not isinstance(x, int):\n"
            "        raise TypeError('type')\n"
            "    if isinstance(y, dict):\n"
            "        pass\n"
            "    else:\n"
            "        raise ValueError('else of a type test')\n"
            "    if not isinstance(x, int):\n"
            "        for item in y:\n"
            "            raise ValueError('in a loop')\n"
            "        if x:\n"
            "            raise ValueError('nested if, judged on its own test')\n"
        )

        assert found == [3, 7, 15, 18]


# // ========================================( Render context )======================================== // #


def _theme_contexts_without_view(source: str) -> list:
    """Lines of ``source`` that enter ``theme_context`` without writing ``view=``, however imported."""
    tree = ast.parse(source)
    names = {"theme_context"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(a.asname for a in node.names if a.name == "theme_context" and a.asname)
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id in names)
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "theme_context")
        )
        and not any(k.arg == "view" for k in node.keywords)
    ]


class TestEveryRenderSeamNamesItsView:
    """A ``Collapsible`` or ``PaginatedRegion`` made during a render finds the view whose
    state it takes through ``theme_context(..., view=)``. A library render seam that left
    ``view`` out would build composites that come back in their first state on every
    redraw, the defect the argument exists to close. ``view=None`` is legitimate where no
    view renders (a ``from_data`` formatter); either way the argument is written, since
    its default serves code outside the library."""

    def test_every_library_theme_context_names_its_view(self):
        offenders = [
            f"{_rel(path)}:{line}"
            for path in _python_sources()
            for line in _theme_contexts_without_view(path.read_text(encoding="utf-8"))
        ]

        assert not offenders, (
            "These enter theme_context without view=, so a composite made inside starts in "
            f"its first state on every render. Pass view=self, or view=None where no view "
            f"renders: {offenders}"
        )

    def test_the_check_resolves_imports(self):
        found = _theme_contexts_without_view(
            "from cascadeui.theming.context import theme_context\n"
            "from cascadeui.theming.context import theme_context as tc\n"
            "from cascadeui.theming import context\n"
            "with theme_context(t):\n"
            "    pass\n"
            "with tc(t):\n"
            "    pass\n"
            "with context.theme_context(t):\n"
            "    pass\n"
            "with theme_context(t, view=v):\n"
            "    pass\n"
            "with theme_context(t, view=None):\n"
            "    pass\n"
        )

        assert found == [4, 6, 8]


# // ========================================( Property backing names )======================================== // #


def _stored_names(func) -> set:
    """The names a function stores on ``self``, as attributes or through ``self.__dict__``."""
    names = set()
    for node in ast.walk(func):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
                if target.value.id == "self":
                    names.add(target.attr)
            elif (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Attribute)
                and target.value.attr == "__dict__"
                and isinstance(target.slice, ast.Constant)
            ):
                names.add(target.slice.value)
    return names


def _plain_backed_properties(source: str) -> list:
    """``(class, property)`` for each property setter that stores its value as ``_<property>``."""
    found = []
    for cls in (n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ClassDef)):
        for func in cls.body:
            setter = isinstance(func, ast.FunctionDef) and any(
                isinstance(d, ast.Attribute) and d.attr == "setter" for d in func.decorator_list
            )
            if setter and f"_{func.name}" in _stored_names(func):
                found.append((cls.name, func.name))
    return found


class TestPropertiesKeepTheirValuesApartFromSubclassData:
    """A subclass keeps its own data under the names a plain discord.py class leaves free.
    A property storing its value as ``_<name>`` has it replaced, past the setter's checks,
    when a subclass writes that name for itself: a subclass's ``self._user_id = "x"`` became
    the view's owner. The library's backing names carry ``_cascadeui_``. ``message`` stores
    into ``_message``, itself a property that keeps the deleted-message index, and ``bot``
    into ``_bot``, which the docs reserve for the bot."""

    _ALLOWED = {
        ("cascadeui/views/base.py", "_StatefulMixin", "message"),
        ("cascadeui/views/base.py", "_StatefulMixin", "bot"),
    }

    def test_no_property_stores_its_value_under_its_plain_private_name(self):
        offenders = [
            f"{_rel(path)}: {cls}.{name} stores into _{name}"
            for path in _python_sources()
            for cls, name in _plain_backed_properties(path.read_text(encoding="utf-8"))
            if (_rel(path), cls, name) not in self._ALLOWED
        ]

        assert not offenders, (
            "These properties keep their value under the plain private name a subclass would pick "
            f"for its own data. Store it as _cascadeui_<name>: {offenders}"
        )

    def test_the_check_reads_attributes_and_the_instance_dict(self):
        found = _plain_backed_properties(
            "class View:\n"
            "    @property\n"
            "    def owner(self):\n"
            "        return self._owner\n"
            "    @owner.setter\n"
            "    def owner(self, value):\n"
            "        self._owner = value\n"
            "    @guild.setter\n"
            "    def guild(self, value):\n"
            '        self.__dict__["_guild"] = value\n'
            "    @team.setter\n"
            "    def team(self, value):\n"
            "        self._cascadeui_team = value\n"
            "    def plain(self, value):\n"
            "        self._plain = value\n"
        )

        assert found == [("View", "owner"), ("View", "guild")]


# // ========================================( The screen record )======================================== // #


_OLD_SCREEN_NAMES = {"_last_tree_digest", "_has_rendered", "_reattach_baseline_digest"}


def _screen_bypasses(source: str) -> list:
    """Lines that use an old name for what a view's screen shows, or assign a record field directly."""
    from cascadeui.views._screen import _Screen

    fields = set(_Screen.__slots__)
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and node.attr in _OLD_SCREEN_NAMES:
            found.add(node.lineno)
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            targets = [node.target]
        else:
            continue
        for target in targets:
            for part in ast.walk(target):
                if (
                    isinstance(part, ast.Attribute)
                    and part.attr in fields
                    and isinstance(part.value, ast.Attribute)
                    and part.value.attr == "_screen"
                ):
                    found.add(part.lineno)
    return sorted(found)


class TestTheScreenRecordIsTheOnlyWayIn:
    """What a view believes its message shows lives in one record, written through
    ``_note_edit`` and the record's own methods. A field set from outside skips
    the rule that a digest is held only for a landed edit. The tests are read too:
    an assignment to a name the view no longer has creates a plain attribute
    nothing reads, and the test passes without setting anything up."""

    def test_the_library_and_tests_use_the_record_through_its_methods(self):
        tests = sorted(pathlib.Path(__file__).resolve().parent.rglob("*.py"))
        offenders = [
            f"{_rel(path)}:{line}"
            for path in [*_python_sources(), *tests]
            for line in _screen_bypasses(path.read_text(encoding="utf-8"))
        ]

        assert not offenders, (
            "These bypass the screen record. Read view._screen (shows(), confirmed, "
            f"rendered, restored) and write through _note_edit() or its methods: {offenders}"
        )

    def test_the_check_finds_each_bypass(self):
        found = _screen_bypasses(
            "view._last_tree_digest = None\n"
            "if self._has_rendered: pass\n"
            "x = v._reattach_baseline_digest\n"
            "view._screen.digest = 5\n"
            "view._screen.status, y = a, b\n"
            "view._screen.number += 1\n"
            "view._screen.stale('r')\n"
            "self.digest = 5\n"
            "view._screen = _Screen()\n"
            "def _has_rendered(self): pass\n"
            "y = view._screen.digest\n"
        )

        assert found == [1, 2, 3, 4, 5, 6]


def _state_changed_definitions(source: str) -> list:
    """The classes in ``source`` that define ``on_state_changed``."""
    return [
        node.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ClassDef)
        and any(
            isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            and item.name == "on_state_changed"
            for item in node.body
        )
    ]


class TestOnlyTheBaseDefinesOnStateChanged:
    """``on_state_changed()`` is the user's hook; a library class draws through ``redraw()``.

    ``_run_state_changed`` reads "``on_state_changed`` is the base's" as "no override", and
    times only an override against the click's budget. A library pattern that defines it is
    timed and warned about as if the user had, and the five copies that did repeated the base
    body word for word.
    """

    _ALLOWED = {("cascadeui/views/_loading.py", "_LoadingMixin")}

    def test_no_library_class_but_the_base_defines_it(self):
        offenders = [
            f"{_rel(path)}: {cls}"
            for path in _python_sources()
            for cls in _state_changed_definitions(path.read_text(encoding="utf-8"))
            if (_rel(path), cls) not in self._ALLOWED
        ]

        assert not offenders, (
            "These library classes define on_state_changed(); override redraw() instead, which "
            f"the base on_state_changed() runs: {offenders}"
        )

    def test_the_check_finds_sync_and_async_definitions(self):
        found = _state_changed_definitions(
            "class A:\n"
            "    async def on_state_changed(self, state): pass\n"
            "class B:\n"
            "    def on_state_changed(self, state): pass\n"
            "class C:\n"
            "    async def redraw(self): pass\n"
        )

        assert found == ["A", "B"]


# // ========================================( Annotations )======================================== // #


class TestEveryAnnotationNameExists:
    """Python 3.14 reads an annotation only when asked, and older ones as the ``def`` runs.

    A name used in one and never imported passes every test on 3.14 and
    stops ``import cascadeui`` on 3.10 to 3.13. That shipped once.
    """

    @staticmethod
    def _undefined(module) -> list:
        """The annotated functions and classes of ``module`` naming something it does not have."""
        found, pending = [], [module]
        seen = set()
        while pending:
            for value in list(vars(pending.pop()).values()):
                value = getattr(value, "__func__", getattr(value, "fget", None) or value)
                if (
                    not isinstance(value, (type, types.FunctionType))
                    or value.__module__ != module.__name__
                    or value in seen
                ):
                    continue
                seen.add(value)
                if isinstance(value, type):
                    pending.append(value)
                try:
                    inspect.get_annotations(value)
                except NameError as error:
                    found.append(f"{value.__qualname__}: {error}")
        return found

    def test_in_every_module(self):
        import cascadeui

        names = [m.name for m in pkgutil.walk_packages(cascadeui.__path__, "cascadeui.")]
        assert len(names) > 80
        undefined = {}
        for name in names:
            try:
                module = importlib.import_module(name)
            except ModuleNotFoundError as error:
                assert error.name in (
                    "asyncpg",
                    "aiosqlite",
                ), "only a backend's driver may be missing"
                continue
            undefined[name] = self._undefined(module)
        assert {name: found for name, found in undefined.items() if found} == {}

    @pytest.mark.skipif(sys.version_info < (3, 14), reason="the def itself raises before 3.14")
    def test_the_check_sees_a_missing_name(self):
        module = types.ModuleType("probe")
        exec(
            "class Holder:\n"
            "    async def method(self, hook: Callable): ...\n"
            "    @staticmethod\n"
            "    def fixed() -> Optional: ...\n",
            vars(module),
        )
        assert [line.split(":")[0] for line in self._undefined(module)] == [
            "Holder.method",
            "Holder.fixed",
        ]


class TestAWarnOnceWarningIsUnspentInEveryTest:
    """The library gives some warnings once per class or process. Left spent by one
    test, such a warning was missing from the next, so a test asserting a quiet log
    passed or failed by which tests ran before it on its worker."""

    @pytest.mark.parametrize("run", ["first", "second"])
    async def test_the_same_class_is_warned_about_in_both(self, run, caplog):
        from cascadeui import StatefulView
        from cascadeui.testing import stub_interaction

        StatefulView(interaction=stub_interaction())._warn_if_never_sent()

        assert "was never sent through its own send()" in caplog.text
