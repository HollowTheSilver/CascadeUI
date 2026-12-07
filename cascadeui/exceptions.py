"""Exception types raised by CascadeUI at runtime.

Public API. Canonical import paths::

    from cascadeui import InstanceLimitError
    from cascadeui import PersistenceError, PersistenceInitError

Runtime conditions that callers branch on programmatically live here, with
the warning category a suite filters. Input-validation errors raise stdlib
``TypeError`` / ``ValueError`` and are not part of this module.
"""

from typing import Optional

# // ========================================( View Exceptions )======================================== // #


class InstanceLimitError(Exception):
    """Raised when an instance limit blocks a view from opening.

    ``send()`` builds one when the limit refuses the view (under
    ``instance_policy="reject"``, or under ``"replace"`` when too few views
    can be replaced), and ``register_participant()`` builds one when the
    joining user already fills the limit in other views of the class. Both
    hand it to ``on_instance_limit()``, whose default replies on the view's
    interaction or command and raises it only when the view has neither.

    The :attr:`default_message` property holds a rejection worded for the
    person refused, naming no class::

        async def on_instance_limit(self, error):
            await self.respond(self.interaction, error.default_message, ephemeral=True)
    """

    def __init__(
        self,
        view_type: str,
        limit: int,
        blocked_user_id: Optional[int] = None,
        scope: Optional[str] = None,
    ):
        self.view_type = view_type
        self.limit = limit
        self.blocked_user_id = blocked_user_id
        self.scope = scope
        super().__init__(f"Instance limit ({limit}) reached for {view_type}.")

    @property
    def default_message(self) -> str:
        """Pre-formatted rejection string safe to send in an interaction reply.

        Worded for who the limit counts: a joiner already taking part in
        another view, a whole server (``scope="guild"``), everyone
        (``"global"``), or the user who tried to open the view.
        """
        one = self.limit == 1
        if self.blocked_user_id is not None:
            if one:
                return "You're already taking part in one of these."
            return f"You can only take part in {self.limit} of these at once."
        if self.scope == "guild":
            if one:
                return "One of these is already open in this server."
            return f"This server can only have {self.limit} of these open at once."
        if self.scope == "global":
            if one:
                return "One of these is already open."
            return f"Only {self.limit} of these can be open at once."
        if one:
            return "You already have one of these open. Close it first."
        return f"You can only have {self.limit} of these open at once."

    def _about_another(self, reader_id: Optional[int]) -> Optional[str]:
        """The rejection naming the refused player, for a reply ``reader_id`` reads.

        ``None`` unless the refused player is someone other than the reader:
        a ``send()`` registering the players it lists answers its sender, who
        must not be told they are the one taking part.
        """
        blocked = self.blocked_user_id
        if blocked is None or reader_id is None or reader_id == blocked:
            return None
        if self.limit == 1:
            return f"<@{blocked}> is already taking part in one of these."
        return f"<@{blocked}> can only take part in {self.limit} of these at once."


# // ========================================( Class Definition Warnings )======================================== // #


class PrivateNameWarning(UserWarning):
    """Issued when a class defines a name its CascadeUI or discord.py base uses privately.

    The class still works while the private method keeps the shape it has
    today, which any 4.x release (or any discord.py release, for its own
    names) can change. A replacement of a CascadeUI name the library could
    never call, such as an ``async def`` where the library calls a plain
    method, raises ``TypeError`` instead. A discord.py name in such a shape
    still warns, and the message says the class does not work with the
    discord.py installed. A suite that replaces one on purpose filters this
    category::

        warnings.filterwarnings("ignore", category=PrivateNameWarning)
    """


class CascadeUIDeprecationWarning(DeprecationWarning):
    """Issued when code uses a CascadeUI name that a later major release removes.

    A ``DeprecationWarning``, so every filter on that category still reaches
    it, and a category of its own, so a test suite can fail on the library's
    deprecations alone, whatever Python or discord.py deprecate meanwhile::

        filterwarnings = ["error::cascadeui.CascadeUIDeprecationWarning"]
    """


# // ========================================( Persistence Exceptions )======================================== // #


class PersistenceError(Exception):
    """Base class for all persistence-layer runtime errors.

    Catch this to handle any persistence failure without needing to know
    the specific subtype. Subclasses communicate the failure phase so
    recovery code can branch on it.
    """


class PersistenceConfigError(PersistenceError):
    """Raised when persistence is configured against a backend that cannot serve it.

    Fires when a namespace config (``RegistryPersistence``,
    ``ApplicationPersistence``) or ``register_slot_policy()`` needs a
    capability the backend does not declare, such as a persistent slot
    policy with ``ttl_days`` against a backend without
    ``Capability.TTL_INDEX``, and at setup when a pending schema migration
    needs a backend declaring neither ``Capability.OPEN_ROWS`` nor
    ``Capability.RAW_SQL``.
    """


class PersistenceInitError(PersistenceError):
    """Raised when a backend fails to initialize during setup.

    Wraps the error ``backend.initialize()`` raised (a connection,
    table-creation, or permission failure), which is its ``__cause__``.
    Also raised when no backend is configured and the default
    ``SQLiteBackend`` needs ``aiosqlite``, which is not installed.
    """


class PersistenceSchemaError(PersistenceError):
    """Raised at setup when the stored schema cannot be brought up to date.

    Fires when the stored schema is newer than the library, when a
    migration step has no migrator, when a migrator raises, and when
    renaming a table from its unprefixed name fails. A failed migrator or
    rename leaves the database as it was, and the step runs again on the
    next start.
    """


class PersistenceRehydrateError(PersistenceError):
    """Raised at setup when stored state cannot be read back.

    Fires when reading the registry or the application slots fails, or
    when a stored slot payload is not valid JSON. A registry row that
    cannot be restored does not raise this: it is skipped and listed
    under ``failed`` in the reattach summary.
    """
