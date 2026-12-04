# // ========================================( Modules )======================================== // #


from typing import Any, List, Optional, Type

from ..utils.deprecation import refuse_removed
from ..utils.overrides import check_private_names

# Component registry for pre-built components
_component_registry = {}


# // ========================================( Scripts )======================================== // #


def register_component(name: str, component_class: Type) -> None:
    """Register a component in the global registry."""
    _component_registry[name] = component_class


def get_component(name: str) -> Optional[Type]:
    """Get a component class from the registry."""
    return _component_registry.get(name)


class CompositeComponent:
    """Base class for composite components."""

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        refuse_removed(
            cls,
            "create_discord_components",
            "4.0.0",
            instead="add_to_view() flattens the components itself",
            fix="remove it, and collect the components with add_component().",
        )
        check_private_names(cls)

    def __init__(self) -> None:
        self.components = []

    def add_component(self, component) -> "CompositeComponent":
        """Add a component to this composite."""
        self.components.append(component)
        return self

    def _create_discord_components(self) -> List:
        """The Discord components of every child, a nested composite's flattened in place."""
        result = []
        for component in self.components:
            if isinstance(component, CompositeComponent):
                result.extend(component._create_discord_components())
            else:
                result.append(component)
        return result

    def add_to_view(self, view, row=None) -> Any:
        """Add all components to a view, optionally onto a specific row."""
        for component in self._create_discord_components():
            if row is not None and hasattr(component, "row"):
                component.row = row
            view.add_item(component)
        return view
