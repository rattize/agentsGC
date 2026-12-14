"""Validate the planning contracts without starting Creation Studio."""
import ast
import json
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from openapi_spec_validator import validate
from openapi_spec_validator.readers import read_from_filename

ROOT = Path(__file__).resolve().parent
METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}


def read_json(relative_path):
    return json.loads((ROOT / relative_path).read_text())


def check_json_schemas():
    schema = read_json("schemas/types.json")
    Draft202012Validator.check_schema(schema)
    for definition in schema["$defs"]:
        selected = schema | {"$ref": f"#/$defs/{definition}"}
        Draft202012Validator.check_schema(selected)
    samples = read_json("schemas/examples.json")
    for example in samples:
        selected = schema | {"$ref": f"#/$defs/{example['schema']}"}
        validator = Draft202012Validator(selected, format_checker=FormatChecker())
        valid = validator.is_valid(example["value"])
        if valid != example["valid"]:
            if not valid:
                raise next(validator.iter_errors(example["value"]))
            raise ValidationError(f"Accepted invalid sample {example['name']}")
    return schema["$defs"]


def check_interfaces(api, definitions):
    graph = read_json("interfaces/job-transitions.json")
    assert set(graph) == set(definitions["JobState"]["enum"])
    terminal = {state for state, targets in graph.items() if not targets}
    assert terminal == {"SUCCEEDED", "FAILED", "INTERRUPTED", "CANCELLED"}
    assert all(set(targets) <= set(graph) and state not in targets
               for state, targets in graph.items())
    reachable = {"QUEUED"}
    for _ in graph:
        reachable |= {target for state in reachable for target in graph[state]}
    assert reachable == set(graph)

    operations = [
        operation["operationId"]
        for routes in api["paths"].values()
        for method, operation in routes.items()
        if method in METHODS
    ]
    assert len(set(operations)) == len(operations)
    tools = read_json("interfaces/mcp-tools.json")
    assert set(tools.values()) <= set(operations)
    assert len(set(tools.values())) == len(tools)
    assert not set(tools.values()) & {
        "createSession", "deleteSession", "updateAsset", "deleteAsset", "importAsset"
    }

    for filename in ("adapter.pyi", "runtime.pyi"):
        path = ROOT / "interfaces" / filename
        ast.parse(path.read_text(), filename=str(path), feature_version=(3, 12))


def main():
    api_path = ROOT / "openapi.yaml"
    api, base_uri = read_from_filename(str(api_path))
    validate(api, base_uri=base_uri)
    assert api == yaml.safe_load(api_path.read_text())
    definitions = check_json_schemas()
    for name, pointer in api["components"]["schemas"].items():
        assert name in definitions
        assert pointer["$ref"] == f"./schemas/types.json#/$defs/{name}"
    check_interfaces(api, definitions)
    print("OK: OpenAPI, shared schemas and examples, transitions, MCP mapping, and Python stub syntax")


if __name__ == "__main__":
    main()
