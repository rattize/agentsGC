"""A01: the frozen internal contract matches ``contracts/interfaces``."""

from __future__ import annotations

import ast
import inspect
import json
import subprocess
import sys
from dataclasses import fields
from pathlib import Path

from studio.contracts import adapter as adapter_module
from studio.contracts import runtime as runtime_module

REPO_ROOT = Path(__file__).resolve().parents[2]
INTERFACES = REPO_ROOT / "contracts" / "interfaces"


def _parse_stub(name: str) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    tree = ast.parse((INTERFACES / name).read_text(encoding="utf-8"))
    dataclasses: dict[str, list[str]] = {}
    protocols: dict[str, list[str]] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        bases = {ast.unparse(base) for base in node.bases}
        attributes = [
            statement.target.id
            for statement in node.body
            if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name)
        ]
        methods = [
            statement.name
            for statement in node.body
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        if "Protocol" in bases:
            protocols[node.name] = methods
        else:
            dataclasses[node.name] = attributes
    return dataclasses, protocols


def test_runtime_dataclasses_match_stub() -> None:
    dataclasses, protocols = _parse_stub("runtime.pyi")
    assert protocols == {"Runtime": ["start", "status", "admit", "execute", "cancel", "finish", "close"]}
    for name, attributes in dataclasses.items():
        if name == "RuntimeFault":
            continue
        declared = [field.name for field in fields(getattr(runtime_module, name))]
        assert declared == attributes, name


def _parse_method_parameters(name: str) -> dict[str, list[str]]:
    tree = ast.parse((INTERFACES / name).read_text(encoding="utf-8"))
    signatures: dict[str, list[str]] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        for statement in node.body:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                signatures[statement.name] = [
                    argument.arg for argument in statement.args.args if argument.arg != "self"
                ]
    return signatures


def test_runtime_protocol_matches_stub() -> None:
    _, protocols = _parse_stub("runtime.pyi")
    expected = _parse_method_parameters("runtime.pyi")
    for method in protocols["Runtime"]:
        function = getattr(runtime_module.Runtime, method)
        parameters = [
            parameter
            for parameter in inspect.signature(function).parameters
            if parameter != "self"
        ]
        assert parameters == expected[method], method


def test_runtime_fault_shape() -> None:
    dataclasses, _ = _parse_stub("runtime.pyi")
    assert dataclasses["RuntimeFault"] == ["code", "public_message"]
    fault = runtime_module.RuntimeFault("GPU_OOM", "out of memory")
    assert fault.code == "GPU_OOM"
    assert fault.public_message == "out of memory"
    assert isinstance(fault, Exception)


def test_adapter_protocol_matches_stub() -> None:
    _, protocols = _parse_stub("adapter.pyi")
    assert protocols == {
        "Adapter": ["describe", "health", "load", "run", "cancel", "unload"]
    }
    for method in protocols["Adapter"]:
        assert hasattr(adapter_module.Adapter, method)


def test_job_transition_graph_matches_state_enum() -> None:
    graph = json.loads((INTERFACES / "job-transitions.json").read_text(encoding="utf-8"))
    types = json.loads(
        (REPO_ROOT / "contracts" / "schemas" / "types.json").read_text(encoding="utf-8")
    )
    assert set(graph) == set(types["$defs"]["JobState"]["enum"])
    assert {state for state, targets in graph.items() if not targets} == {
        "SUCCEEDED",
        "FAILED",
        "CANCELLED",
        "INTERRUPTED",
    }


def test_contract_validator_passes() -> None:
    completed = subprocess.run(
        [sys.executable, "contracts/validate.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert "OK:" in completed.stdout
