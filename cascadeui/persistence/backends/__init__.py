# // ========================================( Modules )======================================== // #


import logging
import sys

from .memory import InMemoryBackend

__all__ = ["InMemoryBackend"]

_logger = logging.getLogger(__name__)

# The extra that installs each optional backend's driver, and why its import failed.
_EXTRAS = {"SQLiteBackend": "sqlite", "PostgresBackend": "postgres"}
_import_errors = {}

# Optional backend -- imported lazily to avoid a hard dependency on aiosqlite
try:
    from .sqlite import SQLiteBackend

    __all__.append("SQLiteBackend")
except ImportError as _e:
    _import_errors["SQLiteBackend"] = _e
    if "aiosqlite" not in str(_e):
        _logger.warning(f"Failed to import SQLiteBackend: {_e}")

# Optional backend -- imported lazily to avoid a hard dependency on asyncpg
try:
    from .postgres import PostgresBackend

    __all__.append("PostgresBackend")
except ImportError as _e:
    _import_errors["PostgresBackend"] = _e
    if "asyncpg" not in str(_e):
        _logger.warning(f"Failed to import PostgresBackend: {_e}")


def _missing_backend(name: str, module: str):
    """Raise for a name ``module`` lacks, naming the extra when it is an optional backend.

    An import statement gets an ``ImportError``, since it replaces an
    ``AttributeError`` with a bare "cannot import name". Anything else gets the
    ``AttributeError`` that lets ``hasattr()`` answer False.
    """
    if name not in _EXTRAS:
        raise AttributeError(f"module {module!r} has no attribute {name!r}")
    said = (
        f"{name} could not be imported: {_import_errors.get(name)}\n"
        f'  Fix: pip install "pycascadeui[{_EXTRAS[name]}]"'
    )
    # ``from package import name`` looks each name up through this importlib function.
    if sys._getframe(2).f_code.co_name == "_handle_fromlist":
        raise ImportError(said, name=name)
    raise AttributeError(said)


def __getattr__(name: str):
    return _missing_backend(name, __name__)
