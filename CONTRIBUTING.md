<!-- The docs site shows this file in two parts, around its own copy of the drawing below: --8<-- [start:head] -->
# Contributing to CascadeUI

Thanks for your interest in contributing. This guide covers what
contributions are welcome, how to set up a development environment, and
the standards your code and prose must meet.

## Before You Start

**Open an issue first.** Bug fixes for clear regressions can go straight to
a PR, but new features, API changes, and new view and component patterns should
be discussed in a GitHub issue before code is written. This prevents wasted
effort on changes that do not align with the project's design direction.

**Read the Design Philosophy section below.** CascadeUI has a deliberate API
grammar and a specific stance on what belongs in the library and what belongs in user code.
Understanding this upfront saves review cycles.

**Find your way around.**
[How It Is Built](https://hollowthesilver.github.io/CascadeUI/contribute/architecture/)
explains the choices behind the library and how its pieces fit together, and
the [Code Map](https://hollowthesilver.github.io/CascadeUI/contribute/code-map/)
shows which module owns each part of the library, the path a click takes
through the code, and where the tests for each part are.

## What Contributions Are Welcome

- **Bug fixes** with a failing test or clear reproduction steps
- **Test coverage** for untested code paths
- **Documentation improvements** (typos, clarity, missing examples)
- **Performance improvements** with benchmarks showing the delta
- **New view and component patterns** that fit the design philosophy (discuss first)

## What to Discuss First

- New class attributes, method hooks, or public API surface
- Changes to existing method signatures or default values
- New pre-built view patterns or component patterns
- Architectural changes to the state system or middleware pipeline

## Design Philosophy

CascadeUI provides building blocks and leaves the bot's own decisions to the bot. The library ships a
small set of pre-built patterns (menus, tabs, wizards, forms, pagination, leaderboards) because those
patterns solve structural problems that every Discord UI eventually hits. Each one exists because the
alternative is every user reimplementing the same state machine independently.

**The bar for inclusion:** a pattern must solve a *structural* problem, not
an *application* problem. A `TabLayoutView` solves the structural problem
of switching between named sections. A `TicketPanelView` encodes application
logic about what a ticket is. The first belongs in the library; the second
belongs in user code.

The test: could three unrelated bot developers (a game developer, a
moderation bot author, and a community manager) each use this pattern for
different purposes without modifying it? If so, it is structural. If it
only makes sense for one domain, it is application logic.

**Patterns should be customizable, not opinionated.** A good library pattern
provides the navigation wiring, state management, and component layout. It
does not dictate which fields appear, what the content says, or how the
domain logic works. Users customize through subclassing, builder overrides,
and class attributes - the same mechanisms every existing pattern uses.

**Avoid pattern variants.** One `TabLayoutView` covers tabs. If someone needs
tabs with a dropdown selector instead of buttons, that is a subclass in their
code, not a second `DropdownTabLayoutView` in the library.

### API Grammar

CascadeUI follows a consistent API grammar. New contributions must match it:

- **`on_<event>`** for method hooks (override for custom behavior)
- **`<event>_message`** for static text paired with an `on_<event>` hook
  (`unauthorized_message` pairs with `on_unauthorized`: a static fallback
  plus a dynamic escape hatch)
- **`<name>_policy`** for behavior-enum class attributes. The `_policy`
  suffix is reserved for policy attributes and never collides visually
  with method hooks
- **`build_<thing>()`** for builder hooks a subclass overrides
  (`build_extra_items()`, `build_tab_rows()`), and **`_build_<thing>()`** only
  for builders no subclass is meant to touch
- **Three-tier precedence:** class attribute, method override, explicit
  argument. Each tier overrides the one above, so the explicit argument
  always wins.
- **Disambiguated roots when enum values overlap.** `state_scope` and
  `instance_scope` accept the same string values but govern different
  subsystems. When adding a new scope-style attribute, use a full-word
  prefix so it reads unambiguously alongside existing scope attributes.
- **Behavior values, not message strings, in policy attributes.**
  `replace_policy = "delete"`, never `replace_policy = "You can't open
  this twice."` - user-facing text belongs on a separate `*_message`
  attribute.

When proposing new public surface, show how it fits the existing grammar. If
it introduces a new naming convention, explain why the existing conventions
do not work.

## Deprecations and Breaking Changes

The [stability policy](https://hollowthesilver.github.io/CascadeUI/stability/)
defines what is public. Within a major version, a change to a public name
keeps the old name working and warns first:

- Call `warn_deprecated(message)` from `cascadeui/utils/deprecation.py`. It
  issues a `DeprecationWarning` that points at the caller's line rather than
  at library code. End the message with `removal_note(since)`, which words
  the window from the release that first warns, so the message reads the
  same in every deprecation.
- For a renamed method, assign `old = renamed_from("new", since="X.Y.0")` in
  the class that defines it and add the pair to `_RENAMED_METHODS` in
  `cascadeui/views/base.py`, which routes a subclass override of the old
  name through the new one. A renamed class attribute takes
  `old = renamed_attribute("new", since="X.Y.0")`, and a renamed keyword
  argument goes through `take_renamed_keyword(owner, new, new_value, old,
  old_value, since=)`, which warns for the old name and raises `TypeError`
  when both are passed. At removal a method pair
  moves to `_REMOVED_METHODS`, which refuses a class that still defines the
  old name.
- Add a test that the old name still works and warns, and one that the new
  name does not warn.
- Add the old name to the table in the stability policy's Deprecations
  section with the release that first warns; a test compares the two.
- List the change under `### Deprecated` in `CHANGELOG.md`, naming the
  replacement.

A PR that changes a public name without this path, or removes one before its
window has passed, will be asked to add it.

## Branch Strategy

- **`main`** is the release branch. Only merge-ready code lands here.
- **`dev`** is the integration branch. PRs target `dev`.
- Feature branches are named descriptively: `fix/session-limit-race`,
  `feat/dropdown-tabs`, `docs/persistence-guide`.
- Merges from `dev` into `main` are always true merge commits, never
  squashed. This preserves the per-PR commit history on the release
  branch so `git log` remains useful for release notes and bisection.
<!-- --8<-- [end:head] -->

![Diagram: a change's way into a release. A fix branch starts from dev and carries the change. A pull request merges it into dev, and CI checks it first: the tests on every supported Python, the tests against PostgreSQL, the tests with every task started eagerly, black and isort, and the strict docs build. A release merges dev into main with a merge commit, never a squash, and publishing the GitHub release sends it to PyPI.](docs/assets/contribute/branches.svg)

<!-- --8<-- [start:rest] -->
Fork the repo, branch from `dev`, and open your PR against `dev`.

## Development Setup

```bash
git clone https://github.com/HollowTheSilver/CascadeUI.git
cd CascadeUI
pip install -e ".[dev,sqlite,postgres]"
```

Install the backend extras even if you are not touching persistence. The
parametrized backend suite builds its cases from whichever backends are
importable, so a `.[dev]`-only install drops the SQLite ones at collection
rather than skipping them: they leave no line behind, and the run still
reports green. The PostgreSQL cases also need a running Docker daemon,
since they spin up a real server through `testcontainers`. Without one
they skip visibly, which is fine.

One CI job runs the suite with every task started eagerly
(`asyncio.eager_task_factory`, Python 3.12 or later), where a task's body
runs inside `create_task()` before the caller has the task in hand. Run it
locally with `CASCADEUI_EAGER_TASKS=1 pytest tests/`. A test that creates a
task and then records it somewhere the task reads fails there: name the
task, or record before creating it.

### Development Bot Scaffold

A minimal bot for iterating on CascadeUI locally. It logs at DEBUG, so interaction-routing issues show in
the console, and installs `PersistenceMiddleware` with the in-memory backend, so you can exercise
persistent views without committing a SQLite file:

```python
import discord
from discord.ext import commands

from cascadeui import (
    DevToolsCog,
    InMemoryBackend,
    PersistenceMiddleware,
    setup_logging,
    setup_middleware,
)


class DevBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=discord.Intents.all())

    async def setup_hook(self):
        setup_logging(level="DEBUG")
        await setup_middleware(
            PersistenceMiddleware(backend=InMemoryBackend(), bot=self),
        )
        await self.add_cog(DevToolsCog(self))
        # Load whichever example or test cog you are iterating on
        # await self.load_extension("examples.v2_hello_world")


DevBot().run("YOUR_BOT_TOKEN")
```

`DevToolsCog` registers the `/cascadeui` hybrid command group. The owner-only `/cascadeui inspect`
subcommand opens the inspector, a panel showing the open views, sessions, dispatch history, and totals
(views, state size, application keys). The other subcommands show the same data as text, along with the
registries and diagnostics. The group's help output lists them all.

Swap `InMemoryBackend` for `SQLiteBackend("cascadeui.db")` when you need
persistence to survive restarts.

Pass `trace=True` to `setup_logging()` only when diagnosing a specific
interaction-routing problem (a button click that never reaches its
callback, a persistent view that is not re-attaching on restart). The
tracer wraps discord.py's `ViewStore` and logs each click it finds no
control for, and at `DEBUG` every rebuild, which is noisy enough to drown
normal debug output. Leave it off for general development.

## Running Tests

```bash
pytest tests/ -n auto --dist loadgroup
```

`-n auto` spreads the suite over your CPU cores through `pytest-xdist`
(part of the `dev` extra), and `--dist loadgroup` keeps every PostgreSQL
test on one worker, so the run starts a single container. Leave both
flags off to run in one process, for example under a debugger.

All PRs must pass the full test suite. New features must include tests.
Bug fixes should include a test that reproduces the bug.

## Building the Docs

The site is built with MkDocs from `docs/` and `mkdocs.yml`. Install the
`docs` extra and preview it while you edit:

```bash
pip install -e ".[docs]"
mkdocs serve
```

CI builds every pull request with `mkdocs build --strict`, which fails on a
link to a page or heading that does not exist. Run it before opening a PR
that touches the docs.

How a page is laid out, the voice each kind of page takes, and how to ask
for a drawing are in
[Writing the Docs](https://hollowthesilver.github.io/CascadeUI/contribute/writing/).

## Code Style

This project uses [Black](https://github.com/psf/black) (100-character lines)
and [isort](https://pycqa.github.io/isort/) (black profile):

```bash
black --line-length 100 cascadeui/
isort --profile black --line-length 100 cascadeui/
```

## AI-Assisted Contributions

CascadeUI was built with AI tooling and the project welcomes AI-assisted
contributions. The standard is the same regardless of how code is written:
it must pass tests, match the code style, and fit the design philosophy.

**Disclose AI usage** in your PR description. It is not a gate: it tells
reviewers to check for the usual AI failure modes
(unreviewed output, wrong abstractions, hallucinated APIs).

AI-generated PRs that ignore the contributing guidelines, dump unreviewed
output, or show no evidence of human judgment will be closed.

## Questions?

For informal questions about contributing (whether a pattern qualifies,
whether your grammar fits, whether an idea is worth a full proposal),
join the official
[support Discord server](https://discord.com/invite/9Xj68BpKRb). It is
often faster than opening a design discussion issue, and it keeps
half-formed ideas out of the issue tracker until they are ready.

## Reporting Bugs

Open a [GitHub issue](https://github.com/HollowTheSilver/CascadeUI/issues)
using the **Bug Report** template. Include:

- What you expected and what happened
- A minimal code snippet that reproduces the problem
- Your environment info: run `python -m cascadeui` and paste the output
- Relevant log entries from `logs/cascadeui-YYYY-MM-DD.log`

### Logs

CascadeUI is silent by default. Call `setup_logging()` in your bot's
`setup_hook` to attach handlers, which write to the console and to daily
files at `logs/cascadeui-YYYY-MM-DD.log` in the working directory. The
logs capture state dispatches, persistence operations, and error details.
When reporting a bug, include the relevant entries from around the time
the issue occurred.

## Pull Requests

1. Open an issue first for anything beyond a trivial fix
2. Fork the repo and branch from `dev`
3. Add tests for any new functionality
4. Run the full test suite and formatting checks
5. Open a PR with a clear description of what and why
6. Use the PR template checklist

### Commit Messages

- Use the imperative mood: "Add feature", not "Added feature"
- Prefix with scope when applicable: `feat(views):`, `fix(persistence):`,
  `docs:`, `test:`
- Keep the first line under 72 characters
- Reference issues with `#123` shorthand
<!-- --8<-- [end:rest] -->
