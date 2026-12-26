# Installation

CascadeUI is one package on PyPI, and pip brings discord.py with it. An optional extra adds the driver for a
database, for a bot that keeps data or panels across a restart.

## Requirements { #requirements }

<a id="requirements-2"></a>

- Python 3.10 or newer (the tests run on 3.10 through 3.14)
- discord.py 2.7 or newer, which pip installs with CascadeUI when you do not have it

## Install from PyPI { #from-pypi }

The package is named `pycascadeui` on PyPI, and you import it as `cascadeui`:

```bash
pip install pycascadeui
```

That is everything a panel needs. A bot that keeps data or panels across a restart also needs its database's
driver, which an extra installs:

| What the bot keeps across a restart | Install | Backend |
|---|---|---|
| Nothing | `pip install pycascadeui` | None |
| Data and panels, in a SQLite file | `pip install "pycascadeui[sqlite]"` | [`SQLiteBackend`](../api/persistence.md#sqlitebackend), through aiosqlite |
| Data and panels, in PostgreSQL | `pip install "pycascadeui[postgres]"` | [`PostgresBackend`](../api/persistence.md#postgresbackend), through asyncpg |

Keep the double quotes. Without them zsh reads the brackets as a file pattern, and in Windows `cmd` single
quotes reach pip as part of the name. Double quotes work in every shell.

[`PersistenceMiddleware()`](../api/persistence.md#persistencemiddleware) given no backend saves to a SQLite file named `cascadeui.db`, so it needs the
`sqlite` extra: without it, [`setup_middleware()`](../api/store.md#setup_middleware) raises [`PersistenceInitError`](../api/errors.md#persistenceiniterror) naming the install command.
Importing `SQLiteBackend` or `PostgresBackend` without its extra raises `ImportError`, naming the command too.
[`InMemoryBackend`](../api/persistence.md#inmemorybackend) needs no extra, and keeps everything in memory, for tests.
[Choosing an Approach](persistence/choosing.md) and [Backends](persistence/backends.md) cover which to use.

Upgrading a bot? [Upgrading](../upgrading.md) lists what to check, whether it runs 3.x or an earlier 4.x.

## Check It Worked { #verify-installation }

```bash
python -c "import cascadeui; print(cascadeui.__version__)"
```

It prints the version you installed. If it says `No module named 'cascadeui'`, pip installed the package for
a different Python than the one you ran: install it again with `python -m pip install pycascadeui`, using that
same `python`.

## From Source { #from-source }

To run the code in the repository instead of a release:

```bash
git clone https://github.com/HollowTheSilver/CascadeUI.git
cd CascadeUI
pip install -e .
```

`-e` makes the install editable: Python imports the files in your checkout, so a change there takes effect the
next time the bot starts. Extras work the same way, as in `pip install -e ".[sqlite]"`.

### Development Install { #development-install }

To run the tests, install the `dev` extra with both database extras:

```bash
pip install -e ".[dev,sqlite,postgres]"
```

| Extra | Installs | For |
|---|---|---|
| `dev` | pytest, pytest-asyncio, pytest-xdist, black, isort, testcontainers | Running the tests and the formatters |
| `docs` | mkdocs, mkdocs-material, pymdown-extensions | Building this site, with `mkdocs serve` |

The tests build their database cases from the drivers they can import, so without the `sqlite` and `postgres`
extras those cases are left out and the run still passes. The PostgreSQL cases also need Docker running, and
skip without it. [CONTRIBUTING.md](https://github.com/HollowTheSilver/CascadeUI/blob/main/CONTRIBUTING.md) has
the commands for running the suite.

## Next

[Your First Panel](../learn/first-panel.md) builds a counter panel in about thirty lines.
