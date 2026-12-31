# // ========================================( Modules )======================================== // #


import contextlib
import functools
import types
from typing import ClassVar

import discord

from ..components.base import _check_button_styles, _describe_callback
from ..state.store import _checked_action_type
from ..utils.deprecation import renamed_attribute_target
from ..utils.guards import (
    _called_too_soon,
    _check_button_label,
    _check_emoji,
    _check_format_template,
    _check_message_text,
    _checked_permissions,
    _class_declarations,
    _require_int,
    _require_nonempty_str,
)
from ..utils.hooks import _check_hook_override, can_accept_positional, is_async_callable
from ..utils.responses import validate_ack_delay
from ._common import _class_path

# // ========================================( Mixin )======================================== // #


class _AttributesMixin:
    """Class-attribute validation and per-instance overrides for stateful views.

    Holds the tables that say which values each policy attribute accepts, the
    validators ``__init_subclass__`` runs over a subclass's own attributes, and
    ``set_class_attribute()``, which runs the same validators for one instance.
    """

    # Class-attribute validation tables -- consumed by _validate_class_attributes.
    # Each entry: attribute name → set of accepted values (enum strings).
    _ENUM_ATTRS: ClassVar[dict] = {
        "instance_policy": {"reject", "replace"},
        "instance_scope": {"user", "guild", "user_guild", "global"},
        "replace_policy": {"delete", "disable"},
        "exit_policy": {"delete", "disable"},
        "timeout_policy": {"delete", "disable"},
        "state_scope": {None, "user", "guild", "user_guild", "global"},
    }
    # Attributes that must be a positive int, or None for no limit.
    _POSITIVE_INT_ATTRS: ClassVar[tuple] = (
        "instance_limit",
        "participant_limit",
        "undo_limit",
        "refresh_cooldown_ms",
    )
    # Attributes that must be a positive int, with no None: a reader does
    # arithmetic with the value.
    _REQUIRED_POSITIVE_INT_ATTRS: ClassVar[tuple] = ("continue_warning_seconds",)
    # Ack-backstop delays: a positive number under Discord's 3s ack deadline.
    _ACK_DELAY_ATTRS: ClassVar[tuple] = ("auto_defer_delay",)
    # Attributes that must be a positive float/int or None (None = disabled).
    _OPTIONAL_POSITIVE_NUMBER_ATTRS: ClassVar[tuple] = ("edit_timeout",)
    # Attributes that must be a bool.
    _BOOL_ATTRS: ClassVar[tuple] = (
        "owner_only",
        "auto_defer",
        "ack_first",
        "ephemeral_replies",
        "serialize_interactions",
        "enable_undo",
        "auto_back_button",
        "auto_register_participants",
        "protect_attached",
        "session_continuity",
    )
    # Attributes that must be a bool or None (None = "derive" sentinel).
    _OPTIONAL_BOOL_ATTRS: ClassVar[tuple] = ("auto_continue_button",)
    # Attributes that must be a ``discord.ButtonStyle`` enum value. Empty on
    # the mixin; pattern subclasses (Wizard/Tab/Paginated) declare their own
    # button-style attributes here so the validator path is shared.
    _BUTTON_STYLE_ATTRS: ClassVar[tuple] = ("continue_button_style",)
    # Button label / emoji triples. Patterns extend these the same way they
    # extend _BUTTON_STYLE_ATTRS, so all three members of a button's triple
    # are checked at class-definition time rather than only the style.
    _STR_OR_NONE_ATTRS: ClassVar[tuple] = ("continue_button_label",)
    # Sent to a person as they are, so an object that gives its own text (a
    # lazily translated string) is taken beside a str.
    _MESSAGE_ATTRS: ClassVar[tuple] = (
        "continue_failure_message",
        "error_message",
        "instance_limit_message",
        "participant_limit_message",
        "replaced_message",
        "session_ended_message",
        "unauthorized_message",
    )
    _EMOJI_ATTRS: ClassVar[tuple] = ("continue_button_emoji",)
    # ``str.format`` templates, mapped to test kwargs of the render-time
    # types: a spec can suit one type and not another (``{n:.2f}``).
    _FORMAT_ATTRS: ClassVar[dict] = {
        "missing_permissions_message": {"permissions": "the **Manage Messages** permission"},
    }
    # Snowflake-domain instance data, coerced by its own setters and by
    # register_participant, never settable through set_class_attribute (each
    # lives as instance state, not class-level policy).
    _INSTANCE_DATA_ATTRS: ClassVar[frozenset] = frozenset(
        {"user_id", "guild_id", "allowed_users", "_cascadeui_participants"}
    )
    # Read from the class, not the instance: at class definition, inside
    # __init__, or from a classmethod with no instance. A per-instance value
    # would be accepted and never read, so set_class_attribute refuses them.
    _CLASS_ONLY_ATTRS: ClassVar[tuple] = (
        "session_continuity",
        "persistent_slots",
        "session_class_key",
    )
    # Methods the library calls with fixed arguments, mapped to them, so an
    # override that cannot take them is refused at class definition. Patterns
    # add their own; unioned over the MRO.
    _HOOK_CALLS: ClassVar[dict] = {
        "redraw": "",
        "on_return": "result",
        "on_replaced": "",
        "on_session_ended": "interaction",
        "on_state_changed": "state",
        "on_message_delete": "",
        "on_message_gone": "",
        "on_closed": "reason",
        "on_load": "",
        "on_pre_send": "interaction",
        "seed_initial_state": "state",
        "on_timeout": "",
        "on_error": "interaction, error, item",
        "interaction_check": "interaction",
        "on_unauthorized": "interaction",
        "on_missing_permissions": "interaction, missing",
        "on_instance_limit": "error",
        "on_participant_limit": "user_id, interaction=None",
        "on_continue_failure": "interaction, error",
        "get_nav_state": "",
        "restore_nav_state": "state",
        "get_theme": "",
        "get_files": "",
    }
    # Hooks the library calls while it builds or draws the view, where
    # nothing awaits them. Patterns add their own; unioned over the MRO.
    _SYNC_HOOKS: ClassVar[tuple] = ("get_theme",)

    # // ==================( Validation )================== // #

    @classmethod
    def _checked_nav_rebuild(cls, value, *, on_instance: bool = False):
        """Return ``nav_rebuild`` as the view reads it, refusing one it cannot call.

        In a class body a value that binds as a method would be called with
        the view as ``self`` instead of the destination; a ``staticmethod``
        reads back as its function and a ``classmethod`` as one bound to the
        class. ``functools.partial`` binds only from Python 3.14, so it is
        refused there on every version, and a bound method never rebinds. An
        instance attribute never binds, so ``on_instance`` takes a plain
        callable as it is and returns a ``staticmethod`` or ``classmethod``
        as it would read back, the value to store.
        """
        if value is None:
            return None
        if isinstance(value, (staticmethod, classmethod)):
            looked_up = value.__get__(None, cls)
        else:
            binds = isinstance(value, functools.partial) or (
                hasattr(type(value), "__get__") and not isinstance(value, types.MethodType)
            )
            if binds and not on_instance:
                raise TypeError(
                    f"{cls.__name__}.nav_rebuild is a "
                    f"{type(value).__name__}, which binds as a method in a "
                    f"class body: it would be called with self as its first "
                    f"argument instead of the destination view.\n"
                    f"  Fix: nav_rebuild = staticmethod(...)"
                )
            looked_up = value
        if not callable(looked_up):
            raise TypeError(
                f"{cls.__name__}.nav_rebuild must be callable or None, "
                f"got {type(value).__name__}.{_called_too_soon(value)}"
            )
        if can_accept_positional(looked_up, 1) is False:
            raise TypeError(
                f"{cls.__name__}.nav_rebuild {_describe_callback(looked_up)} cannot "
                f"be called with the destination view.\n"
                f"  Fix: accept the view it renders, e.g. "
                f"staticmethod(lambda v: v.build_ui())."
            )
        return looked_up

    @classmethod
    def _validate_attribute_value(cls, name: str, value) -> None:
        """Validate one ``(name, value)`` pair against the lookup tables.

        Single source of truth for class-attribute validation rules.
        Both ``_validate_class_attributes`` (definition-time) and
        ``set_class_attribute`` (per-instance override) dispatch through
        here so the two paths can never drift apart. A name in no
        table has no rule and passes.
        """
        enum_attrs = cls._effective_table("_ENUM_ATTRS")
        if name in enum_attrs:
            allowed = enum_attrs[name]
            message = (
                f"{cls.__name__}.{name} must be one of "
                f"{sorted(a for a in allowed if a is not None)!r}, got {value!r}"
            )
            # Every allowed value is a string (or None, where None is allowed),
            # and an unhashable value would fail inside the membership test.
            if not isinstance(value, str) and not (value is None and None in allowed):
                raise TypeError(message)
            if value not in allowed:
                raise ValueError(message)
            return
        if name in cls._effective_table("_POSITIVE_INT_ATTRS"):
            if value is None:
                return
            _require_int(
                value,
                f"{cls.__name__}.{name} must be a positive int or None, got {value!r}",
                minimum=1,
            )
            return
        if name in cls._effective_table("_REQUIRED_POSITIVE_INT_ATTRS"):
            _require_int(
                value, f"{cls.__name__}.{name} must be a positive int, got {value!r}", minimum=1
            )
            return
        if name in cls._effective_table("_ACK_DELAY_ATTRS"):
            validate_ack_delay(cls.__name__, name, value)
            return
        if name in cls._effective_table("_OPTIONAL_POSITIVE_NUMBER_ATTRS"):
            if value is None:
                return
            message = f"{cls.__name__}.{name} must be a positive number or None, got {value!r}"
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise TypeError(message)
            # NaN compares false to everything, so it fails here as well.
            if not value > 0:
                raise ValueError(message)
            return
        if name in cls._effective_table("_BOOL_ATTRS"):
            if not isinstance(value, bool):
                raise TypeError(f"{cls.__name__}.{name} must be a bool, got {type(value).__name__}")
            return
        if name in cls._effective_table("_OPTIONAL_BOOL_ATTRS"):
            if value is None:
                return
            if not isinstance(value, bool):
                raise TypeError(
                    f"{cls.__name__}.{name} must be a bool or None, got {type(value).__name__}"
                )
            return
        if name in cls._effective_table("_BUTTON_STYLE_ATTRS"):
            if not isinstance(value, discord.ButtonStyle):
                raise TypeError(
                    f"{cls.__name__}.{name} must be a discord.ButtonStyle, "
                    f"got {type(value).__name__}"
                )
            _check_button_styles(cls.__name__, **{name: value})
            return
        if name == "required_permissions":
            _checked_permissions(f"{cls.__name__}.required_permissions", value)
            return
        if name == "subscribed_actions":
            if value is None:
                return
            if not isinstance(value, (set, frozenset)):
                raise TypeError(
                    f"{cls.__name__}.subscribed_actions must be None or a set of strings, "
                    f"got {value!r}"
                )
            for action_type in value:
                _checked_action_type(f"{cls.__name__}.subscribed_actions", action_type)
            return
        if name == "theme":
            if value is None:
                return
            from ..theming.core import Theme

            if not isinstance(value, Theme):
                raise TypeError(
                    f"{cls.__name__}.theme must be a Theme instance or None, "
                    f"got {type(value).__name__}"
                )
            return
        if name in cls._effective_table("_STR_OR_NONE_ATTRS"):
            cls._validate_str_or_none(name, value)
            return
        if name in cls._effective_table("_MESSAGE_ATTRS"):
            _check_message_text(f"{cls.__name__}.{name}", value)
            return
        if name in cls._effective_table("_EMOJI_ATTRS"):
            cls._validate_emoji(name, value)
            return
        if name in cls._effective_table("_FORMAT_ATTRS"):
            cls._validate_format(name, value)
            return
        if name == "nav_rebuild":
            cls._checked_nav_rebuild(value)
            return
        if name == "allowed_mentions":
            if value is None:
                return
            if not isinstance(value, discord.AllowedMentions):
                raise TypeError(
                    f"{cls.__name__}.allowed_mentions must be a "
                    f"discord.AllowedMentions instance or None, "
                    f"got {type(value).__name__}"
                )
            return
        if name == "scoped_slot":
            if value is None:
                return
            _require_nonempty_str(
                value,
                f"{cls.__name__}.scoped_slot must be a non-empty string or None, got {value!r}",
            )
            return
        if name == "persistent_slots":
            if not isinstance(value, (list, tuple, set, frozenset)):
                raise TypeError(
                    f"{cls.__name__}.persistent_slots must be a list, tuple, set, "
                    f"or frozenset of slot names, got {type(value).__name__}"
                )
            for entry in value:
                if not isinstance(entry, str):
                    raise TypeError(
                        f"{cls.__name__}.persistent_slots entries must be strings, "
                        f"got {type(entry).__name__}: {entry!r}"
                    )
            return

    @classmethod
    def _validate_class_attributes(cls) -> None:
        """Validate subclass overrides of CascadeUI class attributes.

        Runs in ``__init_subclass__``, so a typo like
        ``instance_policy = "rejct"`` raises ``ValueError`` at *class
        definition time* (at module import) instead of failing
        silently or surfacing as a confusing runtime error deep inside
        the dispatch loop. Only attributes the subclass declares (its body,
        or a plain mixin of its own, through ``_declarations()``) are
        checked, so an inherited default is never checked again.
        """
        own = cls._declarations()
        for table, check in (
            ("_ENUM_ATTRS", cls._validate_attribute_value),
            ("_POSITIVE_INT_ATTRS", cls._validate_attribute_value),
            ("_REQUIRED_POSITIVE_INT_ATTRS", cls._validate_attribute_value),
            ("_ACK_DELAY_ATTRS", cls._validate_attribute_value),
            ("_OPTIONAL_POSITIVE_NUMBER_ATTRS", cls._validate_attribute_value),
            ("_BOOL_ATTRS", cls._validate_attribute_value),
            ("_OPTIONAL_BOOL_ATTRS", cls._validate_attribute_value),
            ("_BUTTON_STYLE_ATTRS", cls._validate_attribute_value),
            ("_STR_OR_NONE_ATTRS", cls._validate_str_or_none),
            ("_MESSAGE_ATTRS", cls._validate_attribute_value),
            ("_EMOJI_ATTRS", cls._validate_emoji),
            ("_FORMAT_ATTRS", cls._validate_format),
        ):
            for attr in cls._effective_table(table):
                if attr in own:
                    check(attr, own[attr])
        for hook, params in cls._effective_table("_HOOK_CALLS").items():
            if hook in own:
                _check_hook_override(cls, hook, own[hook], params)
        for hook in cls._effective_table("_SYNC_HOOKS"):
            if hook in own and is_async_callable(own[hook]):
                # Called and never awaited, build_extra_items() would add nothing,
                # and the other hooks would fail at the draw, some naming nothing.
                raise TypeError(
                    f"{cls.__name__}.{hook} must be synchronous; the library calls it "
                    f"while it builds or draws the view, where nothing can wait for it, "
                    f"so the body of an async one never runs."
                    f"\n  Fix: keep it a plain def; load what it reads in on_load() and "
                    f"read the result here."
                )
        if "subscribed_actions" in own:
            cls._validate_attribute_value("subscribed_actions", own["subscribed_actions"])
        if "required_permissions" in own:
            cls._validate_attribute_value("required_permissions", own["required_permissions"])
        if "theme" in own:
            cls._validate_attribute_value("theme", own["theme"])
        if "allowed_mentions" in own:
            cls._validate_attribute_value("allowed_mentions", own["allowed_mentions"])
        if "nav_rebuild" in own:
            cls._validate_attribute_value("nav_rebuild", own["nav_rebuild"])
        if "scoped_slot" in own:
            cls._validate_attribute_value("scoped_slot", own["scoped_slot"])
        if "persistent_slots" in own:
            cls._validate_attribute_value("persistent_slots", own["persistent_slots"])
        if "scoped_slot" in own or "persistent_slots" in own:
            cls._validate_slot_coherence()

    @classmethod
    def _declarations(cls) -> dict:
        """The attributes this class declares: its body's and its plain mixins'.

        Each definition-time check reads them, so a value a user's mixin
        gives the class is checked as one in its body would be.
        """
        return _class_declarations(cls, _AttributesMixin)

    @classmethod
    def _effective_table(cls, name: str) -> tuple:
        """Union every declaration of a validation table across the MRO.

        A pattern mixin extends a table by splatting the base it knows
        about (``*_StatefulMixin._BOOL_ATTRS``), and that mixin precedes
        the concrete V1/V2 class in the MRO, so reading the table as a
        plain attribute returns the mixin's copy and silently drops
        whatever the concrete class added. ``validate_placement`` is
        declared on ``StatefulLayoutView``, which is exactly the position
        that loses. Unioning the whole MRO makes the extension idiom safe
        regardless of which base each mixin happened to name.
        """
        merged: dict = {}
        # Reversed so a nearer class wins, as attribute lookup does. A dict
        # table (name -> allowed values) carries its values through.
        for klass in reversed(cls.__mro__):
            declared = klass.__dict__.get(name)
            if declared is None:
                continue
            if isinstance(declared, dict):
                merged.update(declared)
            else:
                for attr in declared:
                    merged.setdefault(attr, None)
        return merged

    @classmethod
    def _validate_str_or_none(cls, name: str, value) -> None:
        """Reject a text attribute (a label, a title) that is neither a string nor ``None``,
        and a ``*_button_label`` longer than a button takes."""
        if value is not None and not isinstance(value, str):
            raise TypeError(
                f"{cls.__name__}.{name} must be a str or None, got {type(value).__name__}"
            )
        if name.endswith("_button_label"):
            _check_button_label(f"{cls.__name__}.{name}", value)

    @classmethod
    def _validate_format(cls, name: str, value) -> None:
        """Reject a format template that cannot render at its call site.

        The template is rendered once against the keyword arguments the
        render site supplies, of the types it supplies them in.
        """
        sample = cls._effective_table("_FORMAT_ATTRS")[name] or {}
        _check_format_template(f"{cls.__name__}.{name}", value, sample)

    @classmethod
    def _validate_emoji(cls, name: str, value) -> None:
        """Reject a button emoji outside the union discord.py accepts, or one Discord refuses."""
        if value is not None and not isinstance(value, (str, discord.Emoji, discord.PartialEmoji)):
            raise TypeError(
                f"{cls.__name__}.{name} must be a str, discord.Emoji, "
                f"discord.PartialEmoji, or None, got {type(value).__name__}"
            )
        _check_emoji(f"{cls.__name__}.{name}", value)

    @classmethod
    def _validate_slot_coherence(cls) -> None:
        """Catch the ``scoped_slot`` / ``persistent_slots`` copy-paste footgun.

        A view with ``scoped_slot = "my_stats"`` writes scoped data to the
        ``my_stats`` bucket. Declaring ``persistent_slots = ("scoped",)``
        alongside that custom slot means the view persists the default
        bucket, which nothing writes to, while ``my_stats`` remains
        transient. Data vanishes on restart with no warning. Raising at
        class-definition time makes the mismatch impossible to ship.

        Reads effective (inherited) values via ``getattr`` so a subclass
        that overrides only one of the pair is still checked.
        """
        cls._check_slot_coherence(
            cls.__name__,
            getattr(cls, "scoped_slot", None),
            tuple(getattr(cls, "persistent_slots", ())),
        )

    @staticmethod
    def _check_slot_coherence(owner: str, scoped_slot, persistent_slots) -> None:
        """Raise when scoped writes would go to a slot the view does not persist."""
        if scoped_slot is None:
            return
        if "scoped" not in persistent_slots:
            return
        raise ValueError(
            f'{owner}.persistent_slots includes "scoped" but '
            f"scoped_slot is {scoped_slot!r}. Writes via dispatch_scoped() "
            f'go to {scoped_slot!r}, not "scoped", so persistence will '
            f"not capture them. Set persistent_slots = ({scoped_slot!r},) "
            f"to match, or remove scoped_slot if you meant to use the "
            f"default bucket."
        )

    @classmethod
    def _validate_session_class_key(cls) -> None:
        """Settle the pin's shape before anything keys a registry on it.

        A non-string reaches the backend as the ``view_class`` column, where
        SQLite's TEXT affinity stores an int as its digits and the lookup
        then misses forever, and asyncpg refuses the bind outright. An empty
        string is worse than wrong: the truthiness read in
        ``_class_session_key`` falls back to the class path, so the attribute
        is set and never applied.

        Called from ``__init_subclass__`` for every view, and again by the
        persistent registration before it uses the pin as a dict key,
        where an unhashable value would otherwise raise from inside the
        lookup naming neither the attribute nor the fix.
        """
        if "session_class_key" not in cls.__dict__:
            # The pin is read from the class body only, so each class opts in
            # for itself; on a mixin it would pin nothing, or merge the
            # session families of every class that lists the mixin.
            if "session_class_key" in cls._declarations():
                owner = next(k for k in cls.__mro__ if "session_class_key" in vars(k))
                raise ValueError(
                    f"{cls.__name__} takes session_class_key from {owner.__name__}, a "
                    f"mixin, where it pins nothing: each class pins its own identity."
                    f"\n  Fix: declare session_class_key in {cls.__name__}'s class body."
                )
            return
        pin = cls.__dict__["session_class_key"]
        _require_nonempty_str(
            pin,
            f"{cls.__name__}.session_class_key must be a non-empty string "
            f"naming the class identity to pin; got {pin!r}."
            f"\n  Fix: use the class path its stored rows already hold, "
            f'e.g. session_class_key = "mybot.views.TicketPanel".',
        )

    @classmethod
    def _class_session_key(cls) -> str:
        """Identifier for this view class's session family.

        Returns the class path (``module.QualName``) by default, which the
        Python import system guarantees unique across a running process.
        Discriminates session IDs, the instance index, session origin
        tracking, and the ``view_class`` column persistent registry rows
        store. Navigation entries record `_class_path` instead: `pop()`
        reconstructs the exact class that pushed, and a family may hold two.

        Subclasses set a ``session_class_key`` class attribute to override
        it. The load-bearing use is a persistent view whose class moves or
        is renamed: stored rows resolve only against the name they recorded,
        so pinning the old one is what keeps those panels reattaching. It
        can also unify two classes into one session family, which is rare
        and never safe for persistent classes -- they share one registry
        slot, so rows reattach to whichever class was defined last. The
        override is read via ``cls.__dict__`` so it does not inherit: each
        class opts in for itself.
        """
        override = cls.__dict__.get("session_class_key")
        if override:
            return override
        return _class_path(cls)

    # // ==================( Instance Overrides )================== // #

    def set_class_attribute(self, name: str, value) -> None:
        """Override a class-level policy attribute on this instance.

        Runs the same validator pipeline as ``__init_subclass__`` so
        per-invocation overrides catch typos and out-of-range values
        immediately instead of failing silently. Use this when a policy
        attribute must be parameterized from per-invocation data -- e.g.
        a slash-command argument selecting ``participant_limit`` for a
        lobby. For static configuration, set the attribute on the class
        body where ``__init_subclass__`` validates it once at definition
        time.

        Snowflake-domain instance data (``user_id``, ``guild_id``,
        ``allowed_users``) is intentionally rejected -- those have their
        own coercion paths and supported mutation idioms, and they are
        not class-level policy. An attribute the library has no rule for is
        set as given.

        The override takes effect from the view's next render: a pattern
        rebuilds the buttons and layout built from it then, and undo tracking
        and the store subscription follow when it is set. A pattern refuses,
        at this call, a value it could not draw when what it draws is already
        known: a paginator's pages; the button rows of a V1 paginator, tab
        view, or wizard; a form's fields. A menu, a leaderboard, and a V2 tab
        view or wizard draw their content only at a render, so the render
        refuses the value. A value refused at the call is not kept.
        ``pop()``, which rebuilds the view from its constructor arguments,
        sets every kept value again on the
        view it builds, all of them before any is checked or applied, since
        they were accepted together.

        Attributes the library reads from the class are refused too, such as
        ``session_continuity``, which ``__init__`` has already read, and
        ``persistent_slots``, registered when the class is defined.
        ``timeout`` is accepted and restarts the view's count, as assigning
        ``view.timeout`` does.

        Raises ``ValueError`` if the name is unknown to the class, the
        name is instance data, the attribute is read from the class, or it
        is a method, property, or other descriptor other than ``timeout``
        or ``nav_rebuild``.
        A value the attribute's check refuses raises as that check does:
        ``TypeError`` for the wrong type (a ``timeout`` that is not a
        number, ``owner_only = 1``), ``ValueError`` for a value of the
        right type that is not allowed.
        """
        cls = type(self)
        name = renamed_attribute_target(cls, name)
        if name in cls._INSTANCE_DATA_ATTRS:
            raise ValueError(
                f"{name!r} is instance data, not a class-level policy attribute. "
                f"Use the supported mutation path (constructor argument or "
                f"register_participant) instead."
            )
        # No library class declares ``theme``: a declaration there would hide a
        # theme set on a mixin listed after the view class. Every view reads it.
        if name != "theme" and not hasattr(cls, name):
            raise ValueError(f"{cls.__name__!r} has no attribute named {name!r}")
        if name in cls._effective_table("_CLASS_ONLY_ATTRS"):
            raise ValueError(
                f"{cls.__name__}.{name} is read from the class, with no view instance "
                f"in hand, so a value set on one instance would never be read. Set it "
                f"on the class body instead."
            )
        # ``timeout`` is the view's own property, whose setter checks the value
        # and restarts the count. ``nav_rebuild`` is a staticmethod on the
        # patterns and is checked below as the view will read it.
        if name not in ("timeout", "nav_rebuild"):
            # Reject methods, properties, and other descriptors -- only plain
            # class-level data attributes are overridable via this method. A
            # descriptor is anything whose type defines __get__ (a
            # slot_property is none of the built-in kinds).
            for klass in cls.__mro__:
                if name in klass.__dict__:
                    attr = klass.__dict__[name]
                    if callable(attr) or hasattr(type(attr), "__get__"):
                        raise ValueError(
                            f"{name!r} is a method, property, or other descriptor on "
                            f"{cls.__name__}, not a class-level policy attribute"
                        )
                    break
        if name == "nav_rebuild":
            value = cls._checked_nav_rebuild(value, on_instance=True)
        else:
            cls._validate_attribute_value(name, value)
        if name == "scoped_slot":
            # The class body gets this check at definition; persistent_slots
            # is class-only, so the class's value is the one to match.
            cls._check_slot_coherence(
                cls.__name__, value, tuple(getattr(cls, "persistent_slots", ()))
            )
        replaying = self.__dict__.get("_replaying_overrides", False)
        if not replaying:
            self._check_setting(name, value)
        setattr(self, name, value)
        if not replaying:
            self._apply_class_attribute(name)
        # Kept once applied, so a value the pattern refused while applying it
        # (a tab layout the rows cannot hold) is not set again by pop().
        self._class_overrides[name] = value

    def _check_setting(self, name: str, value) -> None:
        """Refuse a valid ``value`` for ``name`` that the view could not draw, before it lands.

        A pattern whose next render would fail under the setting checks it
        here against what it draws, where that is known at the call (given
        pages, controls built once), so the call that set it fails rather
        than a later click. The default checks nothing.
        """

    @contextlib.contextmanager
    def _trying_setting(self, name: str, value, *also: str):
        """Read ``name`` as ``value`` while the block runs, then put it and ``also`` back as they were."""
        missing = object()
        kept = {key: self.__dict__.get(key, missing) for key in (name, *also)}
        self.__dict__[name] = value
        try:
            yield
        finally:
            for key, before in kept.items():
                if before is missing:
                    self.__dict__.pop(key, None)
                else:
                    self.__dict__[key] = before

    def _apply_class_overrides(self, overrides) -> None:
        """Set again what ``set_class_attribute()`` set on the view this one rebuilds.

        The values were accepted together, so all of them are set before any
        is checked for room or applied: one at a time, in the order each was
        first set, a value would be judged beside another's earlier value, a
        combination the view may never have had.
        """
        self.__dict__["_replaying_overrides"] = True
        try:
            for name, value in overrides.items():
                self.set_class_attribute(name, value)
        finally:
            self.__dict__.pop("_replaying_overrides", None)
        for name in overrides:
            self._apply_class_attribute(name)

    def _apply_class_attribute(self, name: str) -> None:
        """Carry an override into what the view set up from the class value.

        ``__init__`` registers undo tracking and subscribes to the store from
        these, so an override set afterwards would otherwise reach neither.
        Anything built into the view's components is re-read at its next
        render instead.
        """
        if self._torn_down():
            return
        if name in ("enable_undo", "undo_limit"):
            if self.enable_undo:
                self.state_store._undo_enabled_views[self.id] = self.undo_limit
            else:
                self.state_store._undo_enabled_views.pop(self.id, None)
        elif name == "subscribed_actions":
            if self.subscribed_actions is not None:
                self.subscribed_actions = set(self.subscribed_actions)
            callback, _, selector = self.state_store.subscribers[self.id]
            self.state_store.subscribers[self.id] = (callback, self.subscribed_actions, selector)
            self.state_store._check_listened_types(
                f"{type(self).__name__}.subscribed_actions", self.subscribed_actions
            )
        elif name == "instance_scope":
            self.state_store._reindex_instance(self)
