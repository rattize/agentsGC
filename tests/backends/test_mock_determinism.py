"""A11: deterministic mock media.

Independent parsers (``zlib``/``struct`` for PNG, ``wave`` for WAV,
``struct``/``json`` for GLB, ``json`` for voxel) validate the bytes.  Media
bytes are compared across job ids, fences and staging directories to prove they
depend only on prompt and seed.
"""

from __future__ import annotations

import struct

import pytest

from studio.core import schema
from tests.backends.conftest import (
    artifact_bytes,
    build_mock,
    make_plan,
    parse_glb,
    parse_png,
    parse_voxel,
    parse_wav,
    run_plan,
    sha256,
)

MODEL_FORMATS = {
    "mock-image": "png",
    "mock-audio": "wav",
    "mock-mesh": "glb",
    "mock-voxel": "voxel-json",
}


@pytest.mark.parametrize("model_id", sorted(MODEL_FORMATS))
async def test_same_prompt_and_seed_produce_identical_bytes(tmp_path, model_id: str) -> None:
    adapter = build_mock()
    first = make_plan(
        tmp_path,
        model_id=model_id,
        job_id="job-a",
        fence="fence-a",
        staging=tmp_path / "first",
    )
    second = make_plan(
        tmp_path,
        model_id=model_id,
        job_id="job-b",
        fence="fence-b",
        staging=tmp_path / "second",
    )

    result_a, _ = await run_plan(adapter, first)
    result_b, _ = await run_plan(adapter, second)

    files_a = {item.relative_path: artifact_bytes(first, item) for item in result_a.artifacts}
    files_b = {item.relative_path: artifact_bytes(second, item) for item in result_b.artifacts}
    assert files_a.keys() == files_b.keys()
    for relative_path, payload in files_a.items():
        assert payload == files_b[relative_path]
        assert sha256(payload) == sha256(files_b[relative_path])

    source = next(item for item in result_a.artifacts if item.role == "source")
    assert source.format == MODEL_FORMATS[model_id]
    assert source.metadata["sha256"] == sha256(files_a[source.relative_path])
    assert source.metadata["bytes"] == len(files_a[source.relative_path])


@pytest.mark.parametrize("model_id", sorted(MODEL_FORMATS))
async def test_different_seed_changes_bytes(tmp_path, model_id: str) -> None:
    adapter = build_mock()
    first = make_plan(
        tmp_path,
        model_id=model_id,
        parameters={"prompt": "same prompt", "seed": 1},
        job_id="job-one",
        fence="fence-one",
        staging=tmp_path / "one",
    )
    second = make_plan(
        tmp_path,
        model_id=model_id,
        parameters={"prompt": "same prompt", "seed": 2},
        job_id="job-two",
        fence="fence-two",
        staging=tmp_path / "two",
    )

    result_a, _ = await run_plan(adapter, first)
    result_b, _ = await run_plan(adapter, second)
    source_a = next(item for item in result_a.artifacts if item.role == "source")
    source_b = next(item for item in result_b.artifacts if item.role == "source")
    assert artifact_bytes(first, source_a) != artifact_bytes(second, source_b)


async def test_png_is_parseable_with_an_independent_parser(tmp_path) -> None:
    adapter = build_mock()
    plan = make_plan(tmp_path, model_id="mock-image")
    result, _ = await run_plan(adapter, plan)
    source = next(item for item in result.artifacts if item.role == "source")
    width, height, raw = parse_png(artifact_bytes(plan, source))
    assert (width, height) == (32, 32)
    assert len(raw) == height * (1 + width)
    assert source.metadata["width"] == width
    assert source.metadata["height"] == height


async def test_wav_is_parseable_with_the_wave_module(tmp_path) -> None:
    adapter = build_mock()
    plan = make_plan(tmp_path, model_id="mock-audio")
    result, _ = await run_plan(adapter, plan)
    source = next(item for item in result.artifacts if item.role == "source")
    info = parse_wav(artifact_bytes(plan, source))
    assert info["channels"] == 1
    assert info["sample_width"] == 2
    assert info["rate"] == 8000
    assert info["frames"] == 4000
    assert info["duration"] == pytest.approx(0.5)
    assert source.metadata["sample_rate"] == 8000
    assert source.metadata["channels"] == 1
    assert source.metadata["frames"] == 4000


async def test_glb_is_parseable_as_gltf_binary(tmp_path) -> None:
    adapter = build_mock()
    plan = make_plan(tmp_path, model_id="mock-mesh")
    result, _ = await run_plan(adapter, plan)
    source = next(item for item in result.artifacts if item.role == "source")
    document, binary = parse_glb(artifact_bytes(plan, source))

    assert document["asset"]["version"] == "2.0"
    assert len(document["meshes"]) == 1
    primitive = document["meshes"][0]["primitives"][0]
    assert primitive["attributes"]["POSITION"] == 0
    accessor = document["accessors"][0]
    assert accessor["count"] == 3
    assert accessor["type"] == "VEC3"
    assert accessor["componentType"] == 5126
    assert document["buffers"][0]["byteLength"] == 36
    assert len(binary) == 36

    positions = struct.unpack("<9f", binary)
    for axis in range(3):
        values = positions[axis::3]
        assert accessor["min"][axis] == pytest.approx(min(values), abs=1e-4)
        assert accessor["max"][axis] == pytest.approx(max(values), abs=1e-4)
    assert source.metadata["primitive_count"] == 1
    assert source.metadata["vertex_count"] == 3


async def test_voxel_is_schema_conforming_and_sparse(tmp_path) -> None:
    adapter = build_mock()
    plan = make_plan(tmp_path, model_id="mock-voxel")
    result, _ = await run_plan(adapter, plan)
    source = next(item for item in result.artifacts if item.role == "source")
    document = parse_voxel(artifact_bytes(plan, source))
    schema.validate("Voxel", document)

    dimensions = document["dimensions"]
    cells = [tuple(cell) for cell in document["cells"]]
    assert len(cells) == len(set(cells))
    for x, y, z, palette_index in cells:
        assert 0 <= x < dimensions[0]
        assert 0 <= y < dimensions[1]
        assert 0 <= z < dimensions[2]
        assert 0 <= palette_index < len(document["palette"])
    assert source.metadata["occupied_cells"] == len(cells)
    assert source.metadata["dimensions"] == dimensions


async def test_audio_has_a_waveform_preview_with_provenance(tmp_path) -> None:
    adapter = build_mock()
    plan = make_plan(tmp_path, model_id="mock-audio")
    result, _ = await run_plan(adapter, plan)

    source = next(item for item in result.artifacts if item.role == "source")
    previews = [item for item in result.artifacts if item.role == "preview"]
    assert len(previews) == 1
    preview = previews[0]
    assert preview.preview_kind == "waveform"
    assert preview.parent_paths == (source.relative_path,)
    assert preview.media_type == "image/png"
    width, height, _ = parse_png(artifact_bytes(plan, preview))
    assert width > 0 and height > 0


async def test_image_has_a_derived_preview_with_provenance(tmp_path) -> None:
    adapter = build_mock()
    plan = make_plan(tmp_path, model_id="mock-image")
    result, _ = await run_plan(adapter, plan)

    source = next(item for item in result.artifacts if item.role == "source")
    preview = next(item for item in result.artifacts if item.role == "preview")
    assert preview.preview_kind == "image"
    assert preview.parent_paths == (source.relative_path,)
    parse_png(artifact_bytes(plan, preview))


async def test_media_bytes_do_not_embed_the_job_id_or_clock(tmp_path, monkeypatch) -> None:
    adapter = build_mock()
    first = make_plan(
        tmp_path,
        model_id="mock-image",
        job_id="job-aaaa",
        fence="fence-aaaa",
        staging=tmp_path / "clock-a",
    )
    second = make_plan(
        tmp_path,
        model_id="mock-image",
        job_id="job-bbbb",
        fence="fence-bbbb",
        staging=tmp_path / "clock-b",
    )

    monkeypatch.setattr("time.time", lambda: 1.0)
    result_a, _ = await run_plan(adapter, first)
    monkeypatch.setattr("time.time", lambda: 999999.0)
    result_b, _ = await run_plan(adapter, second)

    source_a = next(item for item in result_a.artifacts if item.role == "source")
    source_b = next(item for item in result_b.artifacts if item.role == "source")
    assert artifact_bytes(first, source_a) == artifact_bytes(second, source_b)
