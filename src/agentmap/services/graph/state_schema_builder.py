"""State schema builder for graph assembly."""

from typing import Annotated, Any, Optional, Type, TypedDict, cast

from agentmap.models.graph import Graph
from agentmap.services.config.app_config_service import AppConfigService
from agentmap.services.logging_service import LoggingService


def _reduce_errors(
    left: list[str] | None, right: list[str] | None
) -> list[str]:
    """Concatenate parallel error lists without mutating inputs."""
    left_list = (
        list(left)
        if isinstance(left, (list, tuple))
        else ([] if left is None else [str(left)])
    )
    right_list = (
        list(right)
        if isinstance(right, (list, tuple))
        else ([] if right is None else [str(right)])
    )
    return [*left_list, *right_list]


def _reduce_bool_and(left: bool | None, right: bool | None) -> bool:
    """Combine parallel boolean lifecycle flags via logical AND."""
    if left is None:
        return bool(right)
    if right is None:
        return bool(left)
    return bool(left and right)


SYSTEM_FIELD_TYPES: dict[str, Any] = {
    "errors": Annotated[list[str], _reduce_errors],
    "graph_success": Annotated[Optional[bool], _reduce_bool_and],
    "last_action_success": Annotated[Optional[bool], _reduce_bool_and],
    "__policy_success": Annotated[Optional[bool], _reduce_bool_and],
}


class StateSchemaBuilder:
    """Builds state schemas for LangGraph StateGraph instances."""

    _SYSTEM_FIELDS = {
        "__execution_summary",
        "__policy_success",
        "__next_node",
        "last_action_success",
        "graph_success",
        "errors",
        "subgraph_bundles",
    }

    def __init__(
        self, app_config_service: AppConfigService, logging_service: LoggingService
    ):
        self.config = app_config_service
        self.logger = logging_service.get_class_logger(self)

    def get_state_schema_from_config(self) -> Type[Any]:
        """Get state schema from configuration."""
        try:
            execution_config = self.config.get_execution_config()
            state_schema_config = execution_config.get("graph", {}).get(
                "state_schema", "dict"
            )
            if state_schema_config == "dict":
                return dict
            if state_schema_config == "pydantic":
                try:
                    from pydantic import BaseModel

                    return BaseModel
                except ImportError:
                    self.logger.warning(
                        "Pydantic requested but not available, falling back to dict"
                    )
                    return dict
            self.logger.warning(
                f"Unknown state schema type '{state_schema_config}', falling back to dict"
            )
            return dict
        except Exception as e:
            self.logger.debug(
                f"Could not read state schema from config: {e}, using dict"
            )
            return dict

    def create_dynamic_state_schema(self, graph: Graph) -> Type[Any]:
        """Create a TypedDict state schema dynamically from graph structure."""
        field_names = set()
        for node in graph.nodes.values():
            if node.output:
                field_names.add(node.output)
            inputs: Any = node.inputs
            if inputs:
                if isinstance(inputs, list):
                    for field in inputs:
                        field_names.add(self._extract_state_key(field, node.name))
                elif isinstance(inputs, str):
                    field_names.add(self._extract_state_key(inputs, node.name))

        field_names.update(self._SYSTEM_FIELDS)

        if not field_names:
            return dict

        state_fields = {
            name: SYSTEM_FIELD_TYPES.get(name, Any) for name in field_names
        }
        typed_dict_factory: Any = TypedDict
        dynamic_schema = typed_dict_factory(
            f"{graph.name}State", state_fields, total=False
        )
        return cast(Type[Any], dynamic_schema)

    def _extract_state_key(self, field: str, node_name: str) -> str:
        """Extract the state-side key from a field string, validating mapped syntax.

        For direct fields (no colon), returns the field unchanged.
        For mapped fields (contains colon), returns the left side (state key)
        and validates that neither side is empty.
        For GraphAgent child remaps (contains equals), returns the right side
        because the syntax is target=source.

        Args:
            field: Raw field string from Input_Fields column.
            node_name: Node name for error messages.

        Returns:
            The state key to register in the schema.

        Raises:
            ValueError: If a mapped field has an empty state_key or param_name.
        """
        if ":" in field:
            state_key, param_name = field.split(":", 1)
            state_key = state_key.strip()
            param_name = param_name.strip()

            if not state_key:
                raise ValueError(
                    f"Malformed mapped field '{field}' in node '{node_name}': "
                    f"state_key (left of colon) is empty"
                )
            if not param_name:
                raise ValueError(
                    f"Malformed mapped field '{field}' in node '{node_name}': "
                    f"param_name (right of colon) is empty"
                )

            return state_key

        if "=" not in field:
            return field

        target_key, source_key = field.split("=", 1)
        target_key = target_key.strip()
        source_key = source_key.strip()

        if not target_key:
            raise ValueError(
                f"Malformed mapped field '{field}' in node '{node_name}': "
                f"target_key (left of equals) is empty"
            )
        if not source_key:
            raise ValueError(
                f"Malformed mapped field '{field}' in node '{node_name}': "
                f"source_key (right of equals) is empty"
            )

        return source_key

    def get_schema_for_graph(self, graph: Optional[Graph] = None) -> Type[Any]:
        """Get the appropriate state schema for a graph."""
        if graph is not None:
            try:
                execution_config = self.config.get_execution_config()
                state_schema_config = execution_config.get("graph", {}).get(
                    "state_schema", "dynamic"
                )
                if state_schema_config in ("dynamic", "auto"):
                    return self.create_dynamic_state_schema(graph)
                return self.get_state_schema_from_config()
            except Exception as e:
                self.logger.warning(
                    f"Failed to get state schema from config, falling back to dict: {e}"
                )
                return dict
        return self.get_state_schema_from_config()
