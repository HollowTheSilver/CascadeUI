"""
CascadeUI - Stateful UI components for discord.py.

Documentation: https://hollowthesilver.github.io/CascadeUI/

Copyright (c) 2024-2026 HollowTheSilver - https://github.com/HollowTheSilver
"""

# // ========================================( Modules )======================================== // #


import logging as _logging

_logging.getLogger(__name__).addHandler(_logging.NullHandler())

from .components.base import (
    DynamicPersistentButton,
    StatefulButton,
    StatefulComponent,
    StatefulSelect,
)
from .components.buttons import (
    DangerButton,
    LinkButton,
    PrimaryButton,
    SecondaryButton,
    SuccessButton,
    ToggleButton,
)
from .components.inputs import (
    Checkbox,
    CheckboxGroup,
    FileUpload,
    Modal,
    RadioGroup,
    SelectInput,
    TextInput,
)
from .components.patterns import (
    Choice,
    Collapsible,
    ConfirmationButtons,
    EmojiGrid,
    PaginatedRegion,
    PaginationControls,
    ProgressBar,
    RowButton,
    ToggleGroup,
    action_section,
    alert,
    button_grid,
    button_row,
    card,
    choice_row,
    confirm_section,
    cycle_button,
    divider,
    emoji_grid,
    file_attachment,
    gallery,
    gap,
    image_section,
    key_value,
    link_section,
    progress_bar,
    render_progress,
    stats_card,
    tab_nav,
    toggle_button,
    toggle_section,
)
from .components.selects import (
    ChannelSelect,
    Dropdown,
    MentionableSelect,
    RoleSelect,
    UserSelect,
)
from .components.types import (
    MAX_COMPONENT_ID,
    MAX_MEDIA_DESCRIPTION_CHARACTERS,
    MAX_MESSAGE_CHARACTERS,
    MAX_MESSAGE_COMPONENTS,
    MAX_SELECT_OPTIONS,
    EmojiInput,
    MediaInput,
)
from .components.v1_composition import CompositeComponent, get_component, register_component
from .components.wrappers import with_confirmation, with_cooldown, with_loading_state
from .devtools import DevToolsCog, InspectorView

# Then import other components that might need the store
from .exceptions import (
    CascadeUIDeprecationWarning,
    InstanceLimitError,
    PersistenceConfigError,
    PersistenceError,
    PersistenceInitError,
    PersistenceRehydrateError,
    PersistenceSchemaError,
    PrivateNameWarning,
)
from .persistence import (
    ApplicationPersistence,
    Capability,
    InMemoryBackend,
    PersistenceBackend,
    PersistenceManager,
    RegistryPersistence,
    SlotPolicy,
    Transaction,
)
from .persistence import __all__ as _persistence_all
from .persistence import (
    physical_table,
    register_kwargs_migrator,
    register_migrator,
)
from .setup import setup_middleware
from .state.actions import ActionCreators
from .state.computed import ComputedValue, computed
from .state.middleware import (
    DirectWriteCheck,
    LoggingMiddleware,
    PersistenceMiddleware,
    UndoMiddleware,
)

# Import singleton early to ensure it's available
from .state.singleton import get_store
from .state.slots import access_slot, read_slot, slot_property
from .state.store import StateStore
from .state.types import Action, StateData
from .theming.context import get_current_theme
from .theming.core import Theme, get_default_theme, get_theme, register_theme, set_default_theme
from .theming.themes import dark_theme, default_theme, light_theme
from .utils.coercion import (
    coerce_snowflake_id,
    coerce_snowflake_id_set,
    coerce_snowflake_match,
    is_snowflake,
)
from .utils.decorators import cascade_component, cascade_reducer
from .utils.errors import RetryConfig, safe_execute, with_error_boundary, with_retry
from .utils.fetch import fetch_as_file
from .utils.logging import (
    ColorScheme,
    FormatTemplate,
    JSONFormatter,
    _log_unheard_errors,
    setup_logging,
)
from .utils.responses import DISCORD_CALL_ERRORS, open_modal_safe
from .utils.strings import is_emoji, slugify
from .utils.tasks import get_task_manager
from .validation import (
    ValidationResult,
    choices,
    emoji,
    max_length,
    max_value,
    min_length,
    min_value,
    regex,
    validate_field,
    validate_fields,
)
from .views._placement import validate_view
from .views.base import RenderOutcome
from .views.layout import (
    DisplayLayoutView,
    StatefulLayoutView,
    count_characters,
    count_components,
)
from .views.patterns import (
    EntryList,
    FormLayoutView,
    FormView,
    LeaderboardLayoutView,
    MenuLayoutView,
    MenuView,
    PaginatedLayoutView,
    PaginatedView,
    PersistentLeaderboardLayoutView,
    PersistentRolesLayoutView,
    RolesLayoutView,
    TabLayoutView,
    TabView,
    WizardLayoutView,
    WizardView,
    respond_safe,
)
from .views.patterns.types import (
    FormField,
    FormSchema,
    RoleCategory,
    WizardSchema,
    WizardStep,
)
from .views.persistent import PersistentLayoutView, PersistentView
from .views.view import StatefulView

# Optional backends -- only present when their extra is installed
if "SQLiteBackend" in _persistence_all:
    from .persistence import SQLiteBackend  # noqa: F401

if "PostgresBackend" in _persistence_all:
    from .persistence import PostgresBackend  # noqa: F401

# // ========================================( Script )======================================== // #


__version__ = "4.5.0"

# Export public API
__all__ = [
    # V1 Views
    "StatefulView",
    "InstanceLimitError",
    # Persistence exceptions
    "PersistenceError",
    "PersistenceConfigError",
    "PersistenceInitError",
    "PersistenceSchemaError",
    "PersistenceRehydrateError",
    # Class definition and deprecation warnings
    "PrivateNameWarning",
    "CascadeUIDeprecationWarning",
    # V1 Views (continued)
    "FormView",
    "MenuView",
    "PaginatedView",
    "PersistentView",
    "TabView",
    "WizardView",
    # Persistence
    "PersistenceManager",
    "PersistenceBackend",
    "Transaction",
    "Capability",
    "InMemoryBackend",
    "RegistryPersistence",
    "ApplicationPersistence",
    "SlotPolicy",
    "physical_table",
    "register_kwargs_migrator",
    "register_migrator",
    # V2 Layout Views
    "RenderOutcome",
    "StatefulLayoutView",
    "DisplayLayoutView",
    "count_characters",
    "count_components",
    "validate_view",
    "PersistentLayoutView",
    "FormLayoutView",
    "LeaderboardLayoutView",
    "MenuLayoutView",
    "PaginatedLayoutView",
    "PersistentLeaderboardLayoutView",
    "PersistentRolesLayoutView",
    "RolesLayoutView",
    "respond_safe",
    "open_modal_safe",
    "TabLayoutView",
    "WizardLayoutView",
    # Components
    "StatefulComponent",
    "StatefulButton",
    "StatefulSelect",
    "DynamicPersistentButton",
    "PrimaryButton",
    "SecondaryButton",
    "SuccessButton",
    "DangerButton",
    "LinkButton",
    "ToggleButton",
    "Dropdown",
    "RoleSelect",
    "ChannelSelect",
    "UserSelect",
    "MentionableSelect",
    "CompositeComponent",
    "ConfirmationButtons",
    "PaginationControls",
    "ToggleGroup",
    "ProgressBar",
    "register_component",
    "get_component",
    # Input Components
    "TextInput",
    "Checkbox",
    "CheckboxGroup",
    "RadioGroup",
    "SelectInput",
    "FileUpload",
    "Modal",
    # Component Wrappers
    "with_loading_state",
    "with_confirmation",
    "with_cooldown",
    # Type aliases
    "EmojiInput",
    "MediaInput",
    "EntryList",
    "MAX_COMPONENT_ID",
    "MAX_MEDIA_DESCRIPTION_CHARACTERS",
    "MAX_MESSAGE_CHARACTERS",
    "MAX_MESSAGE_COMPONENTS",
    "MAX_SELECT_OPTIONS",
    # V2 Cards & Sections
    "card",
    "action_section",
    "toggle_section",
    "image_section",
    "link_section",
    "confirm_section",
    # V2 Buttons & Rows
    "RowButton",
    "button_row",
    "cycle_button",
    "toggle_button",
    # V2 Choices
    "Choice",
    "choice_row",
    # V2 Content
    "key_value",
    "alert",
    "stats_card",
    "progress_bar",
    "render_progress",
    # V2 Separators
    "divider",
    "gap",
    # V2 Navigation
    "tab_nav",
    # V2 Pagination
    "PaginatedRegion",
    # V2 Collapsible
    "Collapsible",
    # V2 Media
    "gallery",
    "file_attachment",
    # V2 Grids
    "EmojiGrid",
    "emoji_grid",
    "button_grid",
    # State
    "get_store",
    "StateStore",
    "ActionCreators",
    "StateData",
    "Action",
    "access_slot",
    "read_slot",
    "slot_property",
    # Middleware
    "DirectWriteCheck",
    "LoggingMiddleware",
    "PersistenceMiddleware",
    "UndoMiddleware",
    # Computed State
    "computed",
    "ComputedValue",
    # Typed schemas
    "FormField",
    "FormSchema",
    "RoleCategory",
    "WizardStep",
    "WizardSchema",
    # Validation
    "ValidationResult",
    "validate_field",
    "validate_fields",
    "emoji",
    "min_length",
    "max_length",
    "regex",
    "choices",
    "min_value",
    "max_value",
    # Theming
    "Theme",
    "register_theme",
    "get_theme",
    "set_default_theme",
    "get_default_theme",
    "get_current_theme",
    "default_theme",
    "dark_theme",
    "light_theme",
    # Logging
    "setup_logging",
    "ColorScheme",
    "FormatTemplate",
    "JSONFormatter",
    # Middleware install
    "setup_middleware",
    # Utilities
    "get_task_manager",
    "with_error_boundary",
    "with_retry",
    "RetryConfig",
    "safe_execute",
    "DISCORD_CALL_ERRORS",
    "cascade_reducer",
    "cascade_component",
    "slugify",
    "is_emoji",
    "is_snowflake",
    "coerce_snowflake_id",
    "coerce_snowflake_id_set",
    "coerce_snowflake_match",
    "fetch_as_file",
    # DevTools
    "InspectorView",
    "DevToolsCog",
]

if "SQLiteBackend" in _persistence_all:
    __all__.append("SQLiteBackend")

if "PostgresBackend" in _persistence_all:
    __all__.append("PostgresBackend")


def __getattr__(name: str):
    from .persistence.backends import _missing_backend

    return _missing_backend(name, __name__)


_log_unheard_errors()
