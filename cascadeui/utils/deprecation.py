"""Deprecation warnings attributed to the code that uses the deprecated name.

Every deprecation in the library warns through :func:`warn_deprecated`, so
each one reads the same way and points at the same place: the line of the
caller's own code that reached the library, which is what Python's default
filters decide by. A deprecated name keeps working until the release
:data:`REMOVED_IN` names.
"""

# // ========================================( Modules )======================================== // #


import sys
import warnings

from ..exceptions import CascadeUIDeprecationWarning

# // ========================================( Constants )======================================== // #


# A deprecated name is removed in the next major release.
REMOVED_IN = "5.0.0"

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
    owner = next(
        (k for k in cls.__mro__ if old in k.__dict__ or (new is not None and new in k.__dict__)),
        None,
    )
    if owner is None or old not in owner.__dict__:
        return
    if new is None:
        raise TypeError(
            f"{owner.__qualname__} defines {old}(), which the library no longer calls "
            f"(removed in {removed_in}): {instead}.\n  Fix: {fix}"
        )
    if new not in owner.__dict__:
        raise TypeError(
            f"{owner.__qualname__} defines {old}(), which the library stopped calling in "
            f"{removed_in}: it calls {new}() instead, so this one would never run."
            f"\n  Fix: rename it {new}()."
        )


def warn_deprecated(message: str) -> None:
    """Issue a ``CascadeUIDeprecationWarning`` attributed to the first frame outside cascadeui.

    ``message`` names the deprecated thing, what replaces it, and
    :data:`REMOVED_IN`. The category is a ``DeprecationWarning``, which
    Python shows by default only for code run as ``__main__`` and under test
    runners, so a bot sees it with ``python -W default::DeprecationWarning``
    or in its test suite.
    """
    warnings.warn(message, CascadeUIDeprecationWarning, stacklevel=_stacklevel_outside_library())


# // ========================================( Classes )======================================== // #


class renamed_from:
    """Keep a method's old name callable after a rename, with a warning.

    Assigned in the class body under the old name (``_freeze_components =
    renamed_from("freeze_components")``), it becomes a method that warns and runs
    the implementation the defining class gives the new name, never a
    subclass's override of it: a subclass override of the old name is mapped
    onto the new one, and its ``super()`` call under the old name must reach
    the library's version, not itself.
    """

    def __init__(self, new: str) -> None:
        self._new = new

    def __set_name__(self, owner: type, old: str) -> None:
        new = self._new

        def alias(self, *args, **kwargs):
            warn_deprecated(
                f"{old}() is deprecated and will be removed in {REMOVED_IN}: "
                f"call {new}() instead."
            )
            return getattr(owner, new)(self, *args, **kwargs)

        alias.__name__ = old
        alias.__qualname__ = f"{owner.__qualname__}.{old}"
        alias.__module__ = owner.__module__
        alias.__doc__ = f"Deprecated name of :meth:`{new}`, removed in {REMOVED_IN}."
        # The shim answers an override of the old name itself, so the private
        # name check leaves it alone.
        alias._cascadeui_renamed_to = new
        setattr(owner, old, alias)
