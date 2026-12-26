"""Deprecation warnings attributed to the code that uses the deprecated name.

Every deprecation in the library warns through :func:`warn_deprecated`, so
each one reads the same way and points at the same place: the line of the
caller's own code that reached the library, which is what Python's default
filters decide by. A deprecated name keeps working for two minor releases
and six months after the release that first warns, the window
:func:`removal_note` states in each warning.
"""

# // ========================================( Modules )======================================== // #


import sys
import warnings
from typing import Optional

from ..exceptions import CascadeUIDeprecationWarning

# // ========================================( Constants )======================================== // #


# A deprecated name stays for this many minor releases and this many months
# after the release that first warns, whichever ends later (docs/stability.md).
_WINDOW_MINORS = 2
_WINDOW_MONTHS = 6

# Every renamed_attribute, as (owner, old name, new name, since), recorded when
# its class body runs.
_RENAMED_ATTRIBUTES: list = []

# // ========================================( Functions )======================================== // #


def _in_library(module_name: str) -> bool:
    # Exact, so a user package named ``cascadeui_panels`` is not skipped.
    return module_name == "cascadeui" or module_name.startswith("cascadeui.")


def _stacklevel_outside_library() -> int:
    """The ``warnings`` stacklevel, for the caller, of the nearest frame outside cascadeui."""
    frame = sys._getframe(2)
    level = 2
    while frame is not None and _in_library(frame.f_globals.get("__name__", "")):
        frame = frame.f_back
        level += 1
    return level


def refuse_removed(cls, old, removed_in, *, new=None, instead=None, fix=None) -> None:
    """Raise ``TypeError`` when ``cls`` still defines a method name the library removed.

    The library stopped calling ``old``, so an override under it would never
    run. With ``new``, the library calls that public name instead, and the
    class is refused when the first class in its MRO naming either defines
    ``old`` and not ``new`` (a class defining both keeps ``old`` as its own
    helper). Without it the replacement is private: any class in the MRO
    defining ``old`` is refused, ``instead`` saying what the library does now
    and ``fix`` what to do.
    """
    # A replacement that was itself renamed is a tuple of its names, newest first:
    # any of them counts.
    names = (new,) if isinstance(new, str) else tuple(new or ())
    owner = next(
        (k for k in cls.__mro__ if old in k.__dict__ or any(n in k.__dict__ for n in names)),
        None,
    )
    if owner is None or old not in owner.__dict__:
        return
    new = names[0] if names else None
    if new is None:
        raise TypeError(
            f"{owner.__qualname__} defines {old}(), which the library no longer calls "
            f"(removed in {removed_in}): {instead}.\n  Fix: {fix}"
        )
    if not any(n in owner.__dict__ for n in names):
        raise TypeError(
            f"{owner.__qualname__} defines {old}(), which the library stopped calling in "
            f"{removed_in}: it calls {new}() instead, so this one would never run."
            f"\n  Fix: rename it {new}()."
        )


def removal_note(since: str) -> str:
    """The window a name deprecated in release ``since`` stays for, worded for its warning.

    A name is removed at a minor release, once two minor releases and six
    months have both passed since ``since``.
    """
    major, minor = (int(part) for part in since.split(".")[:2])
    return (
        f"deprecated since {since}; it can be removed in a minor release from "
        f"{major}.{minor + _WINDOW_MINORS}.0 on, once {_WINDOW_MONTHS} months have passed since {since}"
    )


def take_renamed_keyword(owner: str, new: str, new_value, old: str, old_value, *, since: str):
    """Return a keyword's value when the caller may pass it under its old name.

    Both values default to ``guards._UNSET`` at the call site. The old name
    alone warns and is used; both raise ``TypeError``, since one call cannot
    mean both; neither raises the ``TypeError`` Python raises for a missing
    keyword argument, naming the new one.
    """
    from .guards import _UNSET

    if old_value is _UNSET:
        if new_value is _UNSET:
            raise TypeError(f"{owner}() missing 1 required keyword-only argument: {new!r}")
        return new_value
    if new_value is not _UNSET:
        raise TypeError(
            f"{owner}() got both {new}= and {old}=, which name the same argument.\n"
            f"  Fix: pass {new}= alone; {old}= is its old name."
        )
    warn_deprecated(f"{owner}({old}=) is {removal_note(since)}: pass {new}= instead.")
    return old_value


def map_renamed_attributes(cls, declarations) -> None:
    """Move a class body's value under an attribute's old name to its new name, with a warning.

    ``declarations`` is what the class itself declares. The new name wins when
    the class declares both. The alias is put back under the old name, so
    reading or assigning it later still reaches the new one; a subclass of
    the class finds that alias and is not warned again.
    """
    for owner, old, new, since in _RENAMED_ATTRIBUTES:
        if old not in declarations or not issubclass(cls, owner):
            continue
        value = declarations[old]
        if isinstance(value, renamed_attribute):
            continue
        warn_deprecated(
            f"{cls.__qualname__} sets {old}, which is {removal_note(since)}: set {new} instead."
        )
        if new not in declarations:
            setattr(cls, new, value)
        setattr(cls, old, owner.__dict__[old])


def map_late_assignments(cls) -> None:
    """Move an old attribute name assigned on a class after its definition to the new one.

    ``MyView.refresh_button_label = "..."`` replaces the alias itself, and Python
    tells nobody, so each view looks as it is built. The value assigned last wins,
    as it did under the old name, and the alias is put back.
    """
    for klass in cls.__mro__:
        held = klass.__dict__
        for owner, old, new, since in _RENAMED_ATTRIBUTES:
            if old not in held or isinstance(held[old], renamed_attribute):
                continue
            if not issubclass(klass, owner):
                continue
            warn_deprecated(
                f"{klass.__qualname__}.{old} is {removal_note(since)}: " f"set {new} instead."
            )
            setattr(klass, new, held[old])
            setattr(klass, old, owner.__dict__[old])


def renamed_attribute_target(cls, name: str) -> str:
    """The name ``name`` stands for on ``cls``: its new name when it is a renamed attribute, with a warning."""
    for owner, old, new, since in _RENAMED_ATTRIBUTES:
        if name == old and issubclass(cls, owner):
            warn_deprecated(f"{old} is {removal_note(since)}: use {new} instead.")
            return new
    return name


def warn_deprecated(message: str) -> None:
    """Issue a ``CascadeUIDeprecationWarning`` attributed to the first frame outside cascadeui.

    ``message`` names the deprecated thing, what replaces it, and its
    :func:`removal_note`. The category is a ``DeprecationWarning``, which
    Python shows by default only for code run as ``__main__`` and under test
    runners, so a bot sees it with ``python -W default::DeprecationWarning``
    or in its test suite.
    """
    warnings.warn(message, CascadeUIDeprecationWarning, stacklevel=_stacklevel_outside_library())


# // ========================================( Classes )======================================== // #


class renamed_from:
    """Keep a method's old name callable after a rename, with a warning.

    Assigned in the class body under the old name (``_freeze_components =
    renamed_from("freeze_components", since="4.0.0")``), it becomes a method that warns and runs
    the implementation the defining class gives the new name, never a
    subclass's override of it: a subclass override of the old name is mapped
    onto the new one, and its ``super()`` call under the old name must reach
    the library's version, not itself. ``keywords`` maps each parameter
    renamed with it from its old name to the new one.
    """

    def __init__(self, new: str, *, since: str, keywords: Optional[dict] = None) -> None:
        self._new = new
        self._since = since
        self._keywords = keywords or {}

    def __set_name__(self, owner: type, old: str) -> None:
        new, since, keywords = self._new, self._since, self._keywords

        def alias(self, *args, **kwargs):
            kwargs = {keywords.get(name, name): value for name, value in kwargs.items()}
            warn_deprecated(f"{old}() is {removal_note(since)}: call {new}() instead.")
            return getattr(owner, new)(self, *args, **kwargs)

        alias.__name__ = old
        alias.__qualname__ = f"{owner.__qualname__}.{old}"
        alias.__module__ = owner.__module__
        alias.__doc__ = f"Deprecated name of :meth:`{new}`, {removal_note(since)}."
        # The shim answers an override of the old name itself, so the private
        # name check leaves it alone.
        alias._cascadeui_renamed_to = new
        alias._cascadeui_since = since
        setattr(owner, old, alias)


class overridable_property:
    """A read-only property that gives way to a value a subclass or its instance sets.

    A ``property`` refuses an assignment, so adding one under a name a bot's
    subclass already assigns (``self.page_count = 3``) would raise in that bot.
    For names the library only offers to read and never reads itself.
    """

    def __init__(self, fget) -> None:
        self._fget = fget
        self.__doc__ = fget.__doc__

    def __get__(self, instance, owner=None):
        return self if instance is None else self._fget(instance)


class renamed_attribute:
    """Keep a class attribute's old name working after a rename, with a warning.

    Assigned in the class body under the old name (``refresh_warning_seconds
    = renamed_attribute("continue_warning_seconds", since="4.3.0")``). Reading
    or assigning the old name on a view or its class warns and reaches the
    new one; a subclass body that sets the old name is mapped when the class
    is defined, by :func:`map_renamed_attributes`.
    """

    def __init__(self, new: str, *, since: str) -> None:
        self._new = new
        self._cascadeui_since = since
        self._cascadeui_renamed_to = new

    def __set_name__(self, owner: type, old: str) -> None:
        self._old = old
        _RENAMED_ATTRIBUTES.append((owner, old, self._new, self._cascadeui_since))

    def _warn(self) -> None:
        warn_deprecated(
            f"{self._old} is {removal_note(self._cascadeui_since)}: use {self._new} instead."
        )

    def __get__(self, instance, owner=None):
        self._warn()
        return getattr(owner if instance is None else instance, self._new)

    def __set__(self, instance, value) -> None:
        self._warn()
        setattr(instance, self._new, value)
