"""Class-definition checks on names a class shares with its base's private methods.

A name that starts with an underscore belongs to the class that defines it:
CascadeUI and discord.py call their own, and a subclass that defines one of
the same name replaces what they call. Every library class built to be
subclassed runs :func:`check_private_names` when a class is defined. A replacement the
library could never call raises ``TypeError`` naming it, and any other
replacement issues :class:`~cascadeui.exceptions.PrivateNameWarning`, since a
later release can change the method it replaces.
"""

# // ========================================( Modules )======================================== // #


import inspect
import warnings
from typing import Optional

from ..exceptions import PrivateNameWarning
from .deprecation import _in_library, _stacklevel_outside_library
from .hooks import _read_signature, is_async_callable
from .identity import _WeakIdentityMap

# // ========================================( Constants )======================================== // #


_POSITIONAL = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
_VARIADIC = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)

# Each class outside the library, with the (name, base) pairs already judged
# for it. A verdict depends only on the two members, so a subclass is judged on
# what it adds, and a mixin listed in several classes is judged again only where
# the bases after it give one of its names something new to replace. Matched by
# identity: a class whose metaclass defines __eq__ alone is unhashable.
_JUDGED = _WeakIdentityMap()

# // ========================================( Functions )======================================== // #


def _private(name: str) -> bool:
    # A mangled name (_Class__attr) is its class's alone and cannot clash.
    return name.startswith("_") and not name.startswith("__") and "__" not in name[1:]


def _owner(klass: type) -> Optional[str]:
    module = getattr(klass, "__module__", "") or ""
    if _in_library(module):
        return "CascadeUI"
    if module == "discord" or module.startswith("discord."):
        return "discord.py"
    return None


def _kind(member) -> str:
    if isinstance(member, property):
        return "property"
    if isinstance(member, (staticmethod, classmethod)) or inspect.isfunction(member):
        return "method"
    if callable(member) or hasattr(member, "__get__"):
        return "other"
    return "value"


def _as_called(member, *, follow_wrapped: bool) -> Optional[inspect.Signature]:
    """The parameters an instance call binds, the instance left out; ``None`` when unreadable."""
    fn = member.__func__ if isinstance(member, (staticmethod, classmethod)) else member
    if not inspect.isfunction(fn):
        return None
    try:
        sig = _read_signature(fn, follow_wrapped=follow_wrapped)
    except (TypeError, ValueError):
        return None
    params = list(sig.parameters.values())
    if not isinstance(member, staticmethod):
        if not params or params[0].kind not in _POSITIONAL:
            return None
        params = params[1:]
    return sig.replace(parameters=params)


def _takes_the_call(mine, theirs, name: str, caller: str = "the library") -> Optional[str]:
    """What ``mine`` takes, when it can take neither the least nor the fullest call ``theirs`` takes.

    The library's own signature is read as declared, which is how its code
    calls it; the replacement is read as it runs. A library method taking
    ``*args`` or ``**kwargs`` says nothing about its calls, so it passes.
    """
    lib = _as_called(theirs, follow_wrapped=True)
    user = _as_called(mine, follow_wrapped=False)
    if lib is None or user is None:
        return None
    params = list(lib.parameters.values())
    if any(p.kind in _VARIADIC for p in params):
        return None
    least = [p for p in params if p.default is p.empty]
    for call in (least, params):
        # A call passes its leading arguments by position and the rest by
        # name, and the library may write any such split.
        for split in range(len(call) + 1):
            head, tail = call[:split], call[split:]
            if any(p.kind not in _POSITIONAL for p in head) or any(
                p.kind is p.POSITIONAL_ONLY for p in tail
            ):
                continue
            try:
                user.bind(*[None] * len(head), **{p.name: None for p in tail})
            except TypeError:
                continue
            return None
    return f"takes {user} where {caller} calls {name}{lib}"


def _cannot_work(mine, theirs, name: str, caller: str = "the library") -> Optional[str]:
    """Why ``caller`` could never use ``mine`` where it uses ``theirs``; ``None`` when it could."""
    mine_kind, their_kind = _kind(mine), _kind(theirs)
    if their_kind == "method":
        if mine_kind in ("value", "property"):
            shown = "a property" if mine_kind == "property" else f"a {type(mine).__name__} value"
            return f"is {shown} where {caller} calls a method"
        if mine_kind != "method":
            return None
        # The reverse can work: a plain def returning a coroutine (often
        # super()'s) is awaited like an async one.
        if is_async_callable(mine) and not is_async_callable(theirs):
            return f"is async where {caller} calls it without awaiting"
        problem = _takes_the_call(mine, theirs, name, caller)
        if problem is None and isinstance(theirs, classmethod) and inspect.isfunction(mine):
            # A classmethod is declared to be called on the class, where a
            # plain def gets no instance for its first parameter.
            on_class = _takes_the_call(staticmethod(mine), theirs, name, caller)
            if on_class is not None:
                problem = (
                    f"is an instance method where {caller} declares a classmethod: called on "
                    f"the class, it {on_class}"
                )
        return problem
    if their_kind in ("property", "value") and mine_kind == "method":
        return f"is a method where {caller} reads a value"
    return None


def check_private_names(cls: type) -> None:
    """Refuse or warn about each private name of a CascadeUI or discord.py base that ``cls`` replaces.

    The class and any plain mixin listed ahead of the base are read, and a
    replacement already judged for a class is not judged again, so a subclass
    is judged on what it adds. Only the definition attribute lookup reaches is
    judged, and a value the library put back on the class itself is the
    library's own.

    A replacement of a CascadeUI method that the library could never call (a
    value where it calls a method, a method where it reads a value, async where
    it does not await, a signature that takes neither its least nor its
    fullest call, a plain method that cannot take a call on the class where it
    declares a classmethod) raises ``TypeError``. Any other replacement warns,
    discord.py's own names always, since discord.py may call them differently
    in any of its releases. A discord.py name replaced in one of those shapes
    warns that the replacement does not work with the discord.py installed.
    """
    if _owner(cls) is not None:
        return
    mro = cls.__mro__
    judged = []
    for index, klass in enumerate(mro):
        if _owner(klass) is not None:
            continue
        declared, done = vars(klass), _JUDGED.get(klass, ())
        for name in [n for n in declared if _private(n)]:
            if next(k for k in mro if name in vars(k)) is not klass:
                continue
            base = next((k for k in mro[index + 1 :] if name in vars(k) and _owner(k)), None)
            if base is None or (name, base) in done:
                continue
            mine, theirs = declared[name], vars(base)[name]
            if mine is theirs or hasattr(theirs, "_cascadeui_renamed_to"):
                continue
            _judge(cls, klass, base, name, mine, theirs)
            judged.append((klass, (name, base)))
    # Recorded once every verdict is in, so a refused class leaves nothing behind.
    for klass, pair in judged:
        _JUDGED.setdefault(klass, set()).add(pair)


def _judge(cls: type, klass: type, base: type, name: str, mine, theirs) -> None:
    who = _owner(base)
    public = next(
        (k for k in cls.__mro__ if _owner(k) == who and not k.__name__.startswith("_")), base
    )
    where = f"{klass.__qualname__}.{name}"
    replaced = f"{public.__name__}.{name}, which {who} uses privately"
    if who == "CascadeUI":
        problem = _cannot_work(mine, theirs, name)
        if problem is not None:
            raise TypeError(
                f"{where} replaces {replaced}, and {problem}."
                f"\n  Fix: rename it. Names that start with an underscore are the library's "
                f"own, and any 4.x release can add one."
            )
        said = (
            f": the class works only while CascadeUI uses that name as it does today, which "
            f"any 4.x release can change.\n  Fix: rename it, or filter PrivateNameWarning if "
            f"the replacement is deliberate."
        )
    else:
        # A warning, not a refusal, for discord.py's names: how it calls them
        # is read from the installed release, which the next one can change.
        problem = _cannot_work(mine, theirs, name, "discord.py")
        said = (
            f", and {problem}, so it does not work with the discord.py installed now."
            f"\n  Fix: rename it."
            if problem is not None
            else f": the class works only while discord.py uses that name as it does today, "
            f"which any discord.py release can change.\n  Fix: rename it, or filter "
            f"PrivateNameWarning if the replacement is deliberate."
        )
    warnings.warn(
        f"{where} replaces {replaced}{said}",
        PrivateNameWarning,
        stacklevel=_stacklevel_outside_library(),
    )
