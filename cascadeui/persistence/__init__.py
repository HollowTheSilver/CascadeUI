# // ========================================( Modules )======================================== // #


from .backends import InMemoryBackend
from .backends import __all__ as _backends_all
from .config import (
    ApplicationPersistence,
    RegistryPersistence,
    SlotPolicy,
)
from .manager import PersistenceManager
from .migrations import physical_table, register_kwargs_migrator, register_migrator
from .protocols import Capability, PersistenceBackend, Transaction

__all__ = [
    "InMemoryBackend",
    "Capability",
    "PersistenceBackend",
    "Transaction",
    "PersistenceManager",
    "RegistryPersistence",
    "ApplicationPersistence",
    "SlotPolicy",
    "register_kwargs_migrator",
    "physical_table",
    "register_migrator",
]

# Re-export optional backends that were successfully imported
if "SQLiteBackend" in _backends_all:
    from .backends import SQLiteBackend  # noqa: F401

    __all__.append("SQLiteBackend")

if "PostgresBackend" in _backends_all:
    from .backends import PostgresBackend  # noqa: F401

    __all__.append("PostgresBackend")


def __getattr__(name: str):
    from .backends import _missing_backend

    return _missing_backend(name, __name__)
