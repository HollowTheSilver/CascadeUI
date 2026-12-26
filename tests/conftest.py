"""Shared fixtures for CascadeUI tests."""

import asyncio
import os
import sys

import pytest


@pytest.fixture(autouse=True)
def reset_state_store():
    """Reset the singleton StateStore between tests to prevent bleed.

    The store is cached in two places: StateStore._instance (class-level)
    and singleton._store_instance (module-level). Both must be cleared.
    """
    from cascadeui.state import singleton
    from cascadeui.state.store import StateStore

    StateStore._instance = None
    singleton._store_instance = None

    yield

    StateStore._instance = None
    singleton._store_instance = None


@pytest.fixture(autouse=True)
def forget_click_ages():
    """Clear the click ages the backstop learns the host's clock offset from, per test."""
    from cascadeui.utils import responses

    base = responses._clock_base
    responses._recent_ages.clear()
    yield
    responses._recent_ages.clear()
    responses._clock_base = base


@pytest.fixture(autouse=True)
def forget_saved_slot_names():
    """Drop the slot names a test marked as saved, a mark that otherwise lasts the process."""
    from cascadeui.state import slots

    marked = set(slots._PERSISTENT_SLOTS)
    yield
    slots._PERSISTENT_SLOTS.clear()
    slots._PERSISTENT_SLOTS.update(marked)


def _once_only_records():
    """Each ``(module, name)`` the library keeps to give a warning once per process.

    Found by the names it gives them (``_slow_render_warned``), so a new one is
    covered; ``TestAWarnOnceWarningIsUnspentInEveryTest`` checks that it is emptied.
    """
    for module in [m for n, m in sorted(sys.modules.items()) if n.split(".")[0] == "cascadeui"]:
        for name in vars(module):
            if name.startswith("_") and name.lower().endswith(("_warned", "_explained")):
                yield module, name


@pytest.fixture(autouse=True)
def forget_spent_warnings():
    """Let every test meet a warn-once warning unspent, whatever ran before it.

    Kept, one test's warning silenced the next one's, so a test asserting that
    nothing was logged passed or failed by which tests shared its worker.
    """
    for module, name in list(_once_only_records()):
        record = getattr(module, name)
        if isinstance(record, bool):
            setattr(module, name, False)
        elif isinstance(record, set):
            record.clear()
        else:
            record.__init__()
    yield


# Longer than the library's own holds on a cancel (5s), so a task that holds
# one still stops inside the bound.
_LEFTOVER_STOP_SECONDS = 10.0


def _waiting_at(task):
    """Where a task is suspended: each coroutine it is awaiting, outermost first."""
    places = []
    coro = task.get_coro()
    while coro is not None:
        frame = getattr(coro, "cr_frame", None) or getattr(coro, "gi_frame", None)
        if frame is not None:
            code = frame.f_code
            places.append(f"{getattr(code, 'co_qualname', code.co_name)}:{frame.f_lineno}")
        coro = getattr(coro, "cr_await", None) or getattr(coro, "gi_yieldfrom", None)
    return " -> ".join(places) or repr(task)


@pytest.fixture(autouse=True)
async def cancel_leftover_tasks(monkeypatch):
    """Cancel every task a test leaves running and wait for it to stop, as ``asyncio.run`` does.

    Left pending, a task is destroyed with the test's event loop: asyncio
    logs it, and one that never started also warns that its coroutine was
    never awaited, from whichever later test the garbage collector reaches
    it in. A task a cancel starts (a close the library resumes on a task of
    its own) is work meant to finish, so it is waited for rather than
    cancelled. A task that raises once cancelled, or does not stop within
    the bound, fails the test that left it, as a bot's exit would report it.
    ``monkeypatch`` is requested so that it tears down after this fixture:
    the tasks stop under the patches their test applied.
    """
    yield
    loop = asyncio.get_running_loop()
    current = asyncio.current_task()
    deadline = loop.time() + _LEFTOVER_STOP_SECONDS
    seen = set()
    pending = set()
    cancelling = True
    while True:
        new = {task for task in asyncio.all_tasks() if task is not current and not task.done()}
        new -= seen
        if not new:
            break
        seen |= new
        if cancelling:
            for task in new:
                task.cancel()
            cancelling = False
        _, pending = await asyncio.wait(new, timeout=max(0.0, deadline - loop.time()))
        if pending:
            break
    stuck = [_waiting_at(task) for task in pending]
    raised = [
        task.exception()
        for task in seen
        if task.done() and not task.cancelled() and task.exception() is not None
    ]
    if stuck or raised:
        pytest.fail(f"Tasks left running did not stop cleanly: stuck={stuck!r}, raised={raised!r}")


# // ========================================( Eager tasks )======================================== // #


# The CI eager job sets CASCADEUI_EAGER_TASKS: every event loop the run creates
# starts a task's body inside create_task (asyncio.eager_task_factory), where
# code that records a task after creating it reads the record before it exists.
EAGER_TASKS = bool(os.environ.get("CASCADEUI_EAGER_TASKS"))

if EAGER_TASKS and hasattr(asyncio, "eager_task_factory"):
    import asyncio.base_events as _base_events

    _plain_loop_init = _base_events.BaseEventLoop.__init__

    def _eager_loop_init(self, *args, **kwargs):
        _plain_loop_init(self, *args, **kwargs)
        self.set_task_factory(asyncio.eager_task_factory)

    _base_events.BaseEventLoop.__init__ = _eager_loop_init


def pytest_configure(config):
    if EAGER_TASKS and not hasattr(asyncio, "eager_task_factory"):
        raise pytest.UsageError("CASCADEUI_EAGER_TASKS needs Python 3.12 or later.")


# // ========================================( PostgresBackend fixtures )======================================== // #


# Every Postgres test skips when its imports or Docker are missing, so a
# broken probe would pass the CI postgres job with nothing run. That job
# sets CASCADEUI_REQUIRE_POSTGRES, and a run in which no test that sets the
# container up passed then fails. Counted by what a test reaches, not by its
# name: about fifteen Postgres tests construct the backend without Docker.
_postgres_tests_passed = 0
_REACHES_POSTGRES = "cascadeui_reaches_postgres"


def pytest_runtest_logreport(report):
    global _postgres_tests_passed
    if report.when != "call" or not report.passed:
        return
    # The property rides on the report, which is all the xdist controller sees.
    if any(name == _REACHES_POSTGRES for name, _ in report.user_properties):
        _postgres_tests_passed += 1


def pytest_sessionfinish(session, exitstatus):
    # A pytest-xdist worker sees only its own tests; the controller, which
    # receives every worker's reports, decides.
    if hasattr(session.config, "workerinput"):
        return
    if os.environ.get("CASCADEUI_REQUIRE_POSTGRES") and not _postgres_tests_passed:
        print("\nCASCADEUI_REQUIRE_POSTGRES is set and no Postgres test passed.")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


# Optional dependency probe. When asyncpg or testcontainers is missing,
# postgres-dependent tests skip cleanly via pytest.mark.skipif rather
# than failing at collection time.
postgres_available = False
try:
    import asyncpg  # noqa: F401

    from tests._pg_helpers import PostgresContainer  # noqa: F401

    postgres_available = True
except ImportError:
    PostgresContainer = None  # type: ignore[assignment,misc]


_POSTGRES_GROUP = "postgres"

# The test being set up, which the container fixture checks for the group.
_running_test = None


def _reaches_postgres(item):
    """Whether a test names the container fixture or takes a PostgresBackend parameter."""
    if "postgres_container" in getattr(item, "fixturenames", ()):
        return True
    callspec = getattr(item, "callspec", None)
    return callspec is not None and "PostgresBackend" in callspec.params.values()


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    # The container is session-scoped, so each pytest-xdist worker would start
    # its own. One group puts every test that uses it on one worker under
    # --dist loadgroup; without xdist the marker is not registered and not added.
    # First, because xdist reads the group into each test's id in its own hook.
    if not config.pluginmanager.hasplugin("xdist"):
        return
    for item in items:
        if _reaches_postgres(item):
            item.add_marker(pytest.mark.xdist_group(_POSTGRES_GROUP))


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    global _running_test
    _running_test = item
    # A test that reaches the container skips when it cannot start, so one
    # that passes with this property ran against Postgres.
    if _reaches_postgres(item):
        item.user_properties.append((_REACHES_POSTGRES, True))


def _refuse_a_second_container(config):
    """Fail a test outside the group that would start a container on its own worker.

    A test reaching the container through a route ``_reaches_postgres`` does
    not see would otherwise start one more container per worker, which slows
    every Postgres setup and resets connections under load.
    """
    # A worker reads its own dist as "no"; xdist records the group mode apart.
    if not hasattr(config, "workerinput") or not config.getoption("loadgroup", False):
        return
    test = _running_test
    if test is None:
        return
    marker = test.get_closest_marker("xdist_group")
    if marker is None or marker.args[:1] != (_POSTGRES_GROUP,):
        pytest.fail(
            f"{test.nodeid} reaches the Postgres container outside the "
            f"{_POSTGRES_GROUP!r} xdist group, so its worker would start a second "
            "container. Name postgres_container (or postgres_dsn) as one of its "
            "arguments, or teach _reaches_postgres in tests/conftest.py its route.",
            pytrace=False,
        )


@pytest.fixture(scope="session")
def postgres_container(request):
    """Session-scoped PostgreSQL container via testcontainers.

    Skips when asyncpg or testcontainers is unavailable, or when Docker
    is not running. The container starts once per test session and tears
    down at exit. Per-test database isolation comes from the
    ``postgres_dsn`` fixture below, which creates a fresh database name
    against the same container.

    The ``pytest.skip`` at fixture-instantiation time produces a clean
    skip message on pytest 7+ (current minimum). The ``postgres_dsn``
    fixture below has a redundant ``postgres_available`` guard for
    defense-in-depth.
    """
    if not postgres_available:
        pytest.skip("asyncpg or testcontainers not installed")
    _refuse_a_second_container(request.config)

    # Allow CI / dev environments to override the container image.
    image = os.environ.get("CASCADEUI_TEST_PG_IMAGE", "postgres:16-alpine")
    try:
        container = PostgresContainer(image)
        container.start()
    except Exception as exc:  # Docker unavailable, image pull failed, etc.
        pytest.skip(f"Postgres container could not start: {exc}")

    try:
        yield container
    finally:
        container.stop()


@pytest.fixture
async def postgres_dsn(postgres_container):
    """Per-test PostgreSQL DSN with an isolated database name.

    Creates a new database for each test and drops it at teardown so
    parallel test runs and rerun-after-failure both see clean state.
    Returns a libpq URL suitable for ``asyncpg.connect()`` and
    ``PostgresBackend(dsn=...)``.
    """
    if not postgres_available:
        pytest.skip("asyncpg or testcontainers not installed")

    from tests._pg_helpers import postgres_test_db

    async with postgres_test_db(postgres_container) as dsn:
        yield dsn
