"""A01: mock adapters satisfy the public Model and artifact contracts."""

from __future__ import annotations

from pathlib import Path

import pytest

from studio.backends import build_adapters
from studio.backends.media import media_type_for_format
from studio.backends.schemas import parameter_schema
from studio.core import schema
from studio.core.config import load_settings
from studio.core.registry import ModelRegistry
from tests.backends.conftest import (
    MOCK_MODELS,
    artifact_bytes,
    assert_contained,
    build_mock,
    make_plan,
    mock_settings,
    run_plan,
    sha256,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_describe_documents_validate_as_models() -> None:
    adapter = build_mock()
    documents = adapter.describe()
    assert {document["id"] for document in documents} == set(MOCK_MODELS)
    for document in documents:
        schema.validate("Model", dict(document))
        assert document["version"] == "1"
        assert document["mock"] is True
        assert document["availability"] == "ready"
        assert document["installation"] == "installed"
        assert document["license_url"] is None
        assert document["input_schema"] == parameter_schema("MockParameters")
        assert document["resources"]["lane"] == "cpu"
        assert document["resources"]["peak_vram_mib"] is None


def test_registry_accepts_the_adapter_declarations() -> None:
    adapters = build_adapters(mock_settings(list(MOCK_MODELS)))
    registry = ModelRegistry.from_adapters(adapters)
    assert len(registry) == len(MOCK_MODELS)
    for model_id in MOCK_MODELS:
        assert registry.get(model_id, "1") is not None


@pytest.mark.parametrize("model_id", MOCK_MODELS)
async def test_each_model_produces_contract_artifacts(tmp_path, model_id: str) -> None:
    adapter = build_mock()
    plan = make_plan(tmp_path, model_id=model_id)
    result, _ = await run_plan(adapter, plan)
    document = next(item for item in adapter.describe() if item["id"] == model_id)

    source = next(item for item in result.artifacts if item.role == "source")
    assert source.format in document["output_formats"]
    assert source.media_type == media_type_for_format(source.format)
    assert source.preview_kind is None
    assert source.parent_paths == ()
    assert result.seed == plan.parameters["seed"]
    assert result.actual_model_revision == "mock-1"
    assert result.effective_parameters["prompt"] == plan.parameters["prompt"]
    assert result.effective_parameters["seed"] == plan.parameters["seed"]

    payload = artifact_bytes(plan, source)
    assert source.metadata["sha256"] == sha256(payload)
    assert source.metadata["bytes"] == len(payload)
    assert_contained(plan, source.relative_path)

    for artifact in result.artifacts:
        assert not Path(artifact.relative_path).is_absolute()
        assert ".." not in Path(artifact.relative_path).parts
        assert "\\" not in artifact.relative_path
        assert_contained(plan, artifact.relative_path)
        if artifact.role == "preview":
            assert artifact.preview_kind in {"image", "waveform"}
            assert artifact.parent_paths
            for parent in artifact.parent_paths:
                assert_contained(plan, parent)


async def test_adapters_only_write_below_staging(tmp_path) -> None:
    adapter = build_mock()
    staging = tmp_path / "staging"
    plan = make_plan(tmp_path, model_id="mock-audio", staging=staging)

    def outside() -> set[Path]:
        return {
            path
            for path in tmp_path.rglob("*")
            if path != staging and staging not in path.parents
        }

    before = outside()
    result, _ = await run_plan(adapter, plan)
    after = outside()

    assert after == before
    produced = {path for path in staging.rglob("*") if path.is_file()}
    expected = {(staging / item.relative_path).resolve() for item in result.artifacts}
    assert produced == expected


def test_empty_backends_returns_an_empty_map() -> None:
    assert build_adapters({}) == {}


def test_implicit_mock_block_advertises_no_models() -> None:
    # The operator declares the models a backend serves.  An implicit
    # ``{type: mock}`` block keeps the wave 0 catalogue behaviour.
    adapters = build_adapters({"mock": {"type": "mock"}})
    assert adapters["mock"].describe() == ()


def test_configuration_selects_models_and_can_switch_lane() -> None:
    settings = mock_settings(
        [
            {"id": "mock-image", "lane": "gpu", "peak_vram_mib": 2048, "timeout_seconds": 30},
            "mock-audio",
        ]
    )
    adapter = build_adapters(settings)["mock"]
    documents = {document["id"]: document for document in adapter.describe()}
    assert set(documents) == {"mock-image", "mock-audio"}

    image = documents["mock-image"]
    schema.validate("Model", dict(image))
    assert image["resources"] == {
        "lane": "gpu",
        "peak_vram_mib": 2048,
        "timeout_seconds": 30,
    }

    audio = documents["mock-audio"]
    schema.validate("Model", dict(audio))
    assert audio["resources"]["lane"] == "cpu"
    assert audio["resources"]["peak_vram_mib"] is None


def test_gpu_lane_defaults_to_the_documented_peak() -> None:
    settings = mock_settings([{"id": "mock-mesh", "lane": "gpu"}])
    document = build_adapters(settings)["mock"].describe()[0]
    schema.validate("Model", dict(document))
    assert document["resources"]["peak_vram_mib"] == 1024


def test_backend_level_lane_defaults_apply_to_every_model() -> None:
    settings = mock_settings(list(MOCK_MODELS), lane="gpu", peak_vram_mib=2048)
    documents = build_adapters(settings)["mock"].describe()
    assert len(documents) == len(MOCK_MODELS)
    for document in documents:
        schema.validate("Model", dict(document))
        assert document["resources"]["lane"] == "gpu"
        assert document["resources"]["peak_vram_mib"] == 2048


def test_disabled_mock_backend_advertises_disabled_models() -> None:
    settings = mock_settings(list(MOCK_MODELS), enabled=False)
    adapters = build_adapters(settings)
    assert set(adapters) == {"mock"}
    documents = adapters["mock"].describe()
    assert documents and all(item["availability"] == "disabled" for item in documents)


def test_unknown_backend_type_is_ignored() -> None:
    assert build_adapters({"future": {"type": "future"}}) == {}


def test_standard_mock_profile_registers_the_four_models(tmp_path) -> None:
    settings = load_settings(
        profile="mock",
        config_path=REPO_ROOT / "config" / "studio.yaml",
        data_dir=tmp_path,
    )
    adapters = build_adapters(settings.backends)
    registry = ModelRegistry.from_adapters(adapters, settings.models)
    assert {model.id for model in registry.all()} == set(MOCK_MODELS)
    assert all(model.mock for model in registry.all())
