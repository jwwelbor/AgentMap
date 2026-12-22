"""Integration tests for parallel superstep error isolation (I-03 / TC-001)."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Annotated, Any, Dict, get_args, get_origin

import pytest
import yaml
from langgraph.errors import InvalidUpdateError
from langgraph.graph import END, START, StateGraph

from agentmap.agents.agent_lifecycle_mixin import AgentLifecycleMixin
from agentmap.agents.base_agent import BaseAgent
from agentmap.di import initialize_di
from agentmap.models.declaration_models import AgentDeclaration, ServiceDeclaration
from agentmap.models.graph import Graph
from agentmap.models.node import Node
from agentmap.runtime.runtime_manager import RuntimeManager
from agentmap.runtime_api import (
    ensure_initialized_async,
    run_workflow_async,
    shutdown_runtime,
)
from agentmap.services.declaration_sources.base import DeclarationSource
from agentmap.services.graph.state_schema_builder import StateSchemaBuilder
from agentmap.services.graph.state_schema_factory import StateSchemaFactory

pytestmark = pytest.mark.integration

_FAIL_MODE_BY_NAME: Dict[str, str] = {}


class _BranchStartAgent(BaseAgent):
    def process(self, inputs: Dict[str, Any]) -> Any:
        return "started"


class _ConfigurableBranchAgent(BaseAgent):
    def process(self, inputs: Dict[str, Any]) -> Any:
        mode = _FAIL_MODE_BY_NAME.get(self.name, "ok")
        if mode == "runtime_error":
            raise RuntimeError(f"boom-{self.name}")
        if mode == "value_error":
            raise ValueError(f"boom-{self.name}")
        if mode == "policy_true":
            return {
                "state_updates": {
                    self.output_fields[0]: {"ok": self.name},
                    "__policy_success": True,
                }
            }
        if mode == "policy_false":
            return {
                "state_updates": {
                    self.output_fields[0]: {"ok": self.name},
                    "__policy_success": False,
                }
            }
        return {"ok": self.name}

    async def process_async(self, inputs: Dict[str, Any]) -> Any:
        return self.process(inputs)


class _JoinAgent(BaseAgent):
    def process(self, inputs: Dict[str, Any]) -> Any:
        return {"joined": dict(inputs)}

    async def process_async(self, inputs: Dict[str, Any]) -> Any:
        return self.process(inputs)


def _write_test_config(tmp_path: Path) -> Path:
    storage_cfg = tmp_path / "storage_config.yaml"
    storage_cfg.write_text(
        yaml.safe_dump(
            {
                "base_directory": str(tmp_path / "storage"),
                "csv": {"default_directory": "csv", "auto_create_files": True},
            }
        ),
        encoding="utf-8",
    )
    cfg = tmp_path / "agentmap_config.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "authentication": {"enabled": False},
                "execution": {
                    "tracking": {
                        "enabled": True,
                        "track_inputs": False,
                        "track_outputs": False,
                    },
                    "success_policy": {"type": "all_nodes", "critical_nodes": []},
                },
                "paths": {
                    "csv_data": str(tmp_path / "csv"),
                    "csv_repository": str(tmp_path / "csv"),
                    "compiled_graphs": str(tmp_path / "compiled"),
                    "custom_agents": str(tmp_path / "custom_agents"),
                    "functions": str(tmp_path / "functions"),
                },
                "storage_config_path": str(storage_cfg),
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "csv").mkdir(parents=True, exist_ok=True)
    return cfg


class _InMemoryDeclarationSource(DeclarationSource):
    def __init__(self, decls: Dict[str, AgentDeclaration]) -> None:
        self._decls = dict(decls)

    def load_agents(self) -> Dict[str, AgentDeclaration]:
        return dict(self._decls)

    def load_services(self) -> Dict[str, ServiceDeclaration]:
        return {}


def _register_test_agents(container: Any) -> None:
    agent_registry = container.agent_registry_service()
    decl_registry = container.declaration_registry_service()
    mapping = {
        "iso_start": _BranchStartAgent,
        "iso_branch": _ConfigurableBranchAgent,
        "iso_join": _JoinAgent,
    }
    decls: Dict[str, AgentDeclaration] = {}
    for agent_type, cls in mapping.items():
        agent_registry.register_agent(agent_type, cls)
        decl = AgentDeclaration(
            agent_type=agent_type,
            class_path=f"{cls.__module__}.{cls.__qualname__}",
        )
        decls[agent_type] = decl
        if decl_registry.get_agent_declaration(agent_type) is None:
            decl_registry.add_agent_declaration(decl)
    decl_registry.add_source(_InMemoryDeclarationSource(decls))


def _write_parallel_csv(tmp_path: Path) -> Path:
    csv_path = tmp_path / "csv" / "parallel_error_isolation.csv"
    csv_path.write_text(
        "\n".join(
            [
                "GraphName,Node,AgentType,Input_Fields,Edge,Output_Field",
                "ParallelTest,Start,iso_start,,BranchA|BranchB|BranchC,start_out",
                "ParallelTest,BranchA,iso_branch,start_out,Join,out_a",
                "ParallelTest,BranchB,iso_branch,start_out,Join,out_b",
                "ParallelTest,BranchC,iso_branch,start_out,Join,out_c",
                "ParallelTest,Join,iso_join,out_a|out_b|out_c,,joined_out",
            ]
        ),
        encoding="utf-8",
    )
    return csv_path


def _make_sample_graph() -> Graph:
    start = Node(name="Start", agent_type="iso_start", output="start_out")
    start.add_edge("default", ["BranchA", "BranchB", "BranchC"])
    branch_a = Node(
        name="BranchA", agent_type="iso_branch", inputs=["start_out"], output="out_a"
    )
    branch_b = Node(
        name="BranchB", agent_type="iso_branch", inputs=["start_out"], output="out_b"
    )
    branch_c = Node(
        name="BranchC", agent_type="iso_branch", inputs=["start_out"], output="out_c"
    )
    branch_a.add_edge("default", "Join")
    branch_b.add_edge("default", "Join")
    branch_c.add_edge("default", "Join")
    join = Node(
        name="Join",
        agent_type="iso_join",
        inputs=["out_a", "out_b", "out_c"],
        output="joined_out",
    )
    return Graph(
        name="ParallelTest",
        entry_point="Start",
        nodes={
            "Start": start,
            "BranchA": branch_a,
            "BranchB": branch_b,
            "BranchC": branch_c,
            "Join": join,
        },
    )


@pytest.mark.parametrize(
    "failure_modes",
    [
        {"BranchA": "ok", "BranchB": "ok", "BranchC": "ok"},
        {"BranchA": "runtime_error", "BranchB": "ok", "BranchC": "ok"},
        {"BranchA": "runtime_error", "BranchB": "value_error", "BranchC": "ok"},
        {
            "BranchA": "runtime_error",
            "BranchB": "value_error",
            "BranchC": "runtime_error",
        },
    ],
)
def test_sync_parallel_branch_outcome_isolation(
    tmp_path: Path, failure_modes: Dict[str, str]
) -> None:
    cfg_path = _write_test_config(tmp_path)
    csv_path = _write_parallel_csv(tmp_path)
    container = initialize_di(str(cfg_path))
    _register_test_agents(container)

    _FAIL_MODE_BY_NAME.clear()
    _FAIL_MODE_BY_NAME.update(failure_modes)

    bundle, _ = container.graph_bundle_service().get_or_create_bundle(
        csv_path=csv_path,
        graph_name="ParallelTest",
        config_path=str(cfg_path),
        force_create=True,
    )
    prior_errors = ["prior"]
    result = container.graph_runner_service().run(bundle, {"errors": prior_errors})

    assert prior_errors == ["prior"]
    state = result.final_state
    failed_branches = [name for name, mode in failure_modes.items() if mode != "ok"]
    if not failed_branches:
        assert result.success is True
        assert state.get("graph_success", True) is True
        assert state["__policy_success"] is True
        assert state["errors"] == ["prior"]
        assert state["out_a"] == {"ok": "BranchA"}
        assert state["out_b"] == {"ok": "BranchB"}
        assert state["out_c"] == {"ok": "BranchC"}
        return

    assert result.success is False
    assert state["graph_success"] is False
    assert state["last_action_success"] is False
    assert state["__policy_success"] is False
    assert len(state["errors"]) == 1 + len(failed_branches)
    assert state["errors"][0] == "prior"
    for name in ("BranchA", "BranchB", "BranchC"):
        out_key = f"out_{name[-1].lower()}"
        if name in failed_branches:
            assert any(f"boom-{name}" in err for err in state["errors"])
            assert state[out_key]["success"] is False
            assert f"boom-{name}" in state[out_key]["_branch_error"]
        else:
            assert state[out_key] == {"ok": name}

    node_execs = {ne.node_name: ne for ne in result.execution_summary.node_executions}
    for name in failed_branches:
        assert node_execs[name].success is False
        assert f"boom-{name}" in (node_execs[name].error or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_modes",
    [
        {"BranchA": "ok", "BranchB": "ok", "BranchC": "ok"},
        {"BranchA": "runtime_error", "BranchB": "ok", "BranchC": "ok"},
        {"BranchA": "runtime_error", "BranchB": "value_error", "BranchC": "ok"},
        {
            "BranchA": "runtime_error",
            "BranchB": "value_error",
            "BranchC": "runtime_error",
        },
    ],
)
async def test_async_parallel_branch_outcome_isolation(
    tmp_path: Path, failure_modes: Dict[str, str]
) -> None:
    cfg_path = _write_test_config(tmp_path)
    csv_path = _write_parallel_csv(tmp_path)
    await shutdown_runtime()
    try:
        await ensure_initialized_async(config_file=str(cfg_path))
        container = RuntimeManager.get_container()
        _register_test_agents(container)

        _FAIL_MODE_BY_NAME.clear()
        _FAIL_MODE_BY_NAME.update(failure_modes)

        prior_errors = ["prior"]
        bundle, _ = container.graph_bundle_service().get_or_create_bundle(
            csv_path=csv_path,
            graph_name="ParallelTest",
            config_path=str(cfg_path),
            force_create=True,
        )
        result = await container.graph_runner_service().run_async(
            bundle, {"errors": prior_errors}
        )
        assert prior_errors == ["prior"]
        state = result.final_state
        failed_branches = [name for name, mode in failure_modes.items() if mode != "ok"]
        if not failed_branches:
            assert result.success is True
            assert state.get("graph_success", True) is True
            assert state["__policy_success"] is True
            assert state["errors"] == ["prior"]
            wf_response = await run_workflow_async(
                f"{csv_path}::ParallelTest",
                {"errors": prior_errors},
                config_file=str(cfg_path),
                force_create=True,
            )
            assert wf_response["success"] is True
            assert wf_response["outputs"]["__policy_success"] is True
        else:
            assert result.success is False
            assert state["graph_success"] is False
            assert state["last_action_success"] is False
            assert state["__policy_success"] is False
            assert len(state["errors"]) == 1 + len(failed_branches)
            for name in ("BranchA", "BranchB", "BranchC"):
                out_key = f"out_{name[-1].lower()}"
                if name in failed_branches:
                    assert state[out_key]["success"] is False
                    assert f"boom-{name}" in state[out_key]["_branch_error"]
                else:
                    assert state[out_key] == {"ok": name}
            with pytest.raises(RuntimeError, match="Workflow execution failed"):
                await run_workflow_async(
                    f"{csv_path}::ParallelTest",
                    {"errors": prior_errors},
                    config_file=str(cfg_path),
                    force_create=True,
                )
    finally:
        await shutdown_runtime()


@pytest.mark.parametrize(
    "ordering",
    [
        {"BranchA": "policy_true", "BranchB": "policy_false", "BranchC": "policy_true"},
        {"BranchA": "policy_false", "BranchB": "policy_true", "BranchC": "policy_true"},
    ],
)
def test_competing_policy_success_and_factory_builder_parity(
    tmp_path: Path, ordering: Dict[str, str]
) -> None:
    cfg_path = _write_test_config(tmp_path)
    container = initialize_di(str(cfg_path))
    graph = _make_sample_graph()
    builder = StateSchemaBuilder(
        container.app_config_service(), container.logging_service()
    )
    factory = StateSchemaFactory(
        container.app_config_service(), container.logging_service()
    )

    for schema in (
        builder.create_dynamic_state_schema(graph),
        factory.create_dynamic_state_schema(graph),
    ):
        sg = StateGraph(schema)
        sg.add_node("Start", lambda _s: {"start_out": "ok"})
        for name in ("BranchA", "BranchB", "BranchC"):
            out_key = f"out_{name[-1].lower()}"
            flag = ordering[name] == "policy_true"
            sg.add_node(
                name,
                lambda _s, k=out_key, f=flag, n=name: {
                    k: {"ok": n},
                    "__policy_success": f,
                },
            )
            sg.add_edge("Start", name)
            sg.add_edge(name, "Join")
        sg.add_node("Join", lambda _s: {"joined_out": "done"})
        sg.add_edge(START, "Start")
        sg.add_edge("Join", END)
        compiled = sg.compile()
        final_state = compiled.invoke({"errors": ["prior"]})
        assert final_state["__policy_success"] is False
        assert final_state["errors"] == ["prior"]


def test_zero_and_multi_output_failing_branches_no_index_error(tmp_path: Path) -> None:
    cfg_path = _write_test_config(tmp_path)
    container = initialize_di(str(cfg_path))
    _register_test_agents(container)

    csv_path = tmp_path / "csv" / "zero_multi.csv"
    csv_path.write_text(
        "\n".join(
            [
                "GraphName,Node,AgentType,Input_Fields,Edge,Output_Field",
                "ZeroMulti,Start,iso_start,,ZeroOut|MultiOut,start_out",
                "ZeroMulti,ZeroOut,iso_branch,start_out,Join,",
                "ZeroMulti,MultiOut,iso_branch,start_out,Join,x|y",
                "ZeroMulti,Join,iso_join,start_out,,joined_out",
            ]
        ),
        encoding="utf-8",
    )
    _FAIL_MODE_BY_NAME.clear()
    _FAIL_MODE_BY_NAME.update({"ZeroOut": "runtime_error", "MultiOut": "value_error"})

    bundle, _ = container.graph_bundle_service().get_or_create_bundle(
        csv_path=csv_path,
        graph_name="ZeroMulti",
        config_path=str(cfg_path),
        force_create=True,
    )
    result = container.graph_runner_service().run(bundle, {"errors": []})
    assert result.success is False
    assert result.final_state["graph_success"] is False
    assert result.final_state["last_action_success"] is False
    assert len(result.final_state["errors"]) == 2


def test_all_lifecycle_and_policy_writer_keys_have_reducers(tmp_path: Path) -> None:
    cfg_path = _write_test_config(tmp_path)
    container = initialize_di(str(cfg_path))
    graph = _make_sample_graph()
    builder = StateSchemaBuilder(
        container.app_config_service(), container.logging_service()
    )
    factory = StateSchemaFactory(
        container.app_config_service(), container.logging_service()
    )

    source = Path(
        AgentLifecycleMixin._handle_lifecycle_error.__code__.co_filename
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)
    emitted_keys: set[str] = {"__policy_success"}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_handle_lifecycle_error":
            for inner in ast.walk(node):
                if isinstance(inner, ast.Dict):
                    for key in inner.keys:
                        if isinstance(key, ast.Constant) and isinstance(key.value, str):
                            if key.value not in ("_branch_error", "success"):
                                emitted_keys.add(key.value)

    assert {
        "graph_success",
        "last_action_success",
        "errors",
        "__policy_success",
    } <= emitted_keys
    for schema in (
        builder.create_dynamic_state_schema(graph),
        factory.create_dynamic_state_schema(graph),
    ):
        annotations = schema.__annotations__
        for key in emitted_keys:
            ann = annotations[key]
            assert get_origin(ann) is Annotated, f"Missing Annotated reducer for {key}"
            assert callable(get_args(ann)[1])


def test_unreduced_concurrent_write_still_triggers_invalid_update_error() -> None:
    from typing import TypedDict

    PlainSchema = TypedDict("PlainSchema", {"unreduced": Any}, total=False)
    sg = StateGraph(PlainSchema)
    sg.add_node("A", lambda _s: {"unreduced": ["a"]})
    sg.add_node("B", lambda _s: {"unreduced": ["b"]})
    sg.add_edge(START, "A")
    sg.add_edge(START, "B")
    sg.add_edge("A", END)
    sg.add_edge("B", END)
    with pytest.raises(InvalidUpdateError):
        sg.compile().invoke({})


def test_agentmap_parallel_isolation_files_have_zero_wwgm_domain_literals() -> None:
    root = Path(__file__).resolve().parents[3] / "src" / "agentmap"
    targets = [
        root / "agents" / "agent_lifecycle_mixin.py",
        root / "services" / "graph" / "state_schema_builder.py",
        root / "services" / "graph" / "state_schema_factory.py",
    ]
    forbidden_patterns = [
        r"\bmork_borg\b",
        r"\bblades\b",
        r"\bcoc\b",
        r"\bapocalypse_world\b",
        r"\bRuleCatalog\b",
        r"\brule_catalog_l1\b",
        r"\bhp\b",
        r"\bdr\b",
        r"\bstress\b",
        r"\bsanity\b",
        r"\bJev\b",
        r"\btypesafe\b",
    ]
    for path in targets:
        text = path.read_text(encoding="utf-8")
        for pat in forbidden_patterns:
            assert re.search(pat, text) is None, f"Domain literal {pat} found in {path}"
