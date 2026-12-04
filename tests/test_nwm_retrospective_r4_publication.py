"""R4 final-archive integrity regressions using the existing tiny local fixture."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
import pytest
from test_nwm_retrospective_r2b_materialize import source_block
from test_nwm_retrospective_r2b_materialize import tiny as tiny  # noqa: PLC0414 - shared pytest fixture

from streamflow_getter.nwm.retrospective_bulk import materialize as m

_NATIVE_COORDINATE_DECODER = m._decode_coordinate


def _json(path: Path) -> dict:
    return json.loads(path.read_bytes())


def _write(path: Path, value: object) -> None:
    path.write_bytes(m._json_bytes(value))


def _complete(tiny):
    m.import_verified_r1b_block(source_block(tiny, 0), tiny[3])
    return m.import_verified_r1b_block(source_block(tiny, 1), tiny[3])


def test_duplicate_receipt_cannot_stand_in_for_missing_time_block(tiny):
    status = m.import_verified_r1b_block(source_block(tiny, 0), tiny[3])
    receipts = status.staging_path / "_block_receipts"
    (receipts / "0001.json").write_bytes((receipts / "0000.json").read_bytes())
    with pytest.raises(RuntimeError, match="time index"):
        m.finalize_full_retrospective(tiny[3])
    assert not status.output_path.exists()
    assert not (status.staging_path / ".zmetadata").exists()


def test_checkpoint_audit_binds_receipt_to_filename(tiny):
    status = m.import_verified_r1b_block(source_block(tiny, 0), tiny[3])
    receipts = status.staging_path / "_block_receipts"
    (receipts / "0000.json").rename(receipts / "0001.json")
    with pytest.raises(RuntimeError, match="time index"):
        m.verify_imported_blocks(tiny[3])


def test_checkpoint_audit_is_read_only_and_detects_corruption(tiny):
    status = m.import_verified_r1b_block(source_block(tiny, 0), tiny[3])
    before = {p.relative_to(tiny[3]): p.read_bytes() for p in tiny[3].rglob("*") if p.is_file()}
    assert m.verify_imported_blocks(tiny[3]) == (0,)
    after = {p.relative_to(tiny[3]): p.read_bytes() for p in tiny[3].rglob("*") if p.is_file()}
    assert after == before
    (status.staging_path / "streamflow/0.1").write_bytes(b"damaged")
    with pytest.raises(RuntimeError, match="altered"):
        m.verify_imported_blocks(tiny[3])


def test_no_checkpoints_audit_does_not_create_destination(tiny):
    assert m.verify_imported_blocks(tiny[3]) == ()
    assert not tiny[3].exists()


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("streamflow/.zattrs", "scale_factor", 1.0),
        ("streamflow/.zattrs", "missing_value", 0),
        ("streamflow/.zarray", "compressor", {"id": "zstd", "level": 1}),
        ("streamflow/.zarray", "chunks", [1, 3]),
        ("time/.zarray", "shape", [5]),
        ("time/.zarray", "fill_value", 0),
        ("time/.zattrs", "units", "hours since 2000-01-01"),
        ("feature_id/.zarray", "dtype", "<f8"),
        ("feature_id/.zarray", "fill_value", 101),
    ],
)
def test_global_metadata_scientific_tampering_prevents_publication(tiny, section, field, value):
    status = _complete(tiny)
    path = status.staging_path / "_planned_zmetadata.json"
    record = _json(path)
    record["metadata"][section][field] = value
    _write(path, record)
    with pytest.raises(RuntimeError, match="encoding|dimensions"):
        m.finalize_full_retrospective(tiny[3])
    assert not status.output_path.exists()


def test_new_stage_binds_complete_metadata_including_descriptive_attributes(tiny):
    status = _complete(tiny)
    path = status.staging_path / "_planned_zmetadata.json"
    record = _json(path)
    record["metadata"][".zattrs"]["description"] = "modified after import"
    _write(path, record)
    with pytest.raises(RuntimeError, match="metadata SHA-256"):
        m.finalize_full_retrospective(tiny[3])


def test_existing_r2b_checkpoint_without_optional_metadata_digest_remains_usable(tiny):
    status = _complete(tiny)
    path = status.staging_path / "_assembly_profile.json"
    record = _json(path)
    del record["planned_metadata_sha256"]
    _write(path, record)
    assert m.verify_imported_blocks(tiny[3]) == (0, 1)
    assert m.finalize_full_retrospective(tiny[3]).published


def test_existing_checkpoint_still_checks_complete_scientific_descriptors(tiny):
    status = _complete(tiny)
    profile = status.staging_path / "_assembly_profile.json"
    record = _json(profile)
    del record["planned_metadata_sha256"]
    _write(profile, record)
    metadata = status.staging_path / "_planned_zmetadata.json"
    record = _json(metadata)
    record["metadata"]["time/.zattrs"]["calendar"] = "360_day"
    _write(metadata, record)
    with pytest.raises(RuntimeError, match="scientific encoding"):
        m.verify_imported_blocks(tiny[3])


@pytest.mark.parametrize("directory", ["streamflow", "time", "feature_id", "_block_receipts"])
def test_symlinked_subdirectory_cannot_pass_final_hash_scan(tiny, directory):
    status = _complete(tiny)
    actual = status.staging_path / directory
    moved = tiny[3] / f"moved-{directory}"
    actual.rename(moved)
    actual.symlink_to(moved, target_is_directory=True)
    with pytest.raises(RuntimeError, match="Real directory"):
        m.finalize_full_retrospective(tiny[3])
    assert not status.output_path.exists()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("time_chunk_index", False),
        ("time_chunk_index", 2),
        ("hours", 4.0),
        ("status", "incomplete"),
        ("source_metadata_sha256", "b" * 64),
        ("source_manifest_sha256", "not-a-hash"),
    ],
)
def test_incompatible_checkpoint_receipt_is_rejected(tiny, key, value):
    status = m.import_verified_r1b_block(source_block(tiny, 0), tiny[3])
    receipt = status.staging_path / "_block_receipts/0000.json"
    record = _json(receipt)
    record[key] = value
    _write(receipt, record)
    with pytest.raises(RuntimeError, match="source, time index, or provenance"):
        m.verify_imported_blocks(tiny[3])


@pytest.mark.parametrize("key,value", [("bytes", True), ("bytes", 1.5), ("sha256", "bad")])
def test_object_receipt_types_are_checked_before_hashing(tiny, key, value):
    status = m.import_verified_r1b_block(source_block(tiny, 0), tiny[3])
    receipt = status.staging_path / "_block_receipts/0000.json"
    record = _json(receipt)
    record["objects"]["streamflow/0.0"][key] = value
    _write(receipt, record)
    with pytest.raises(RuntimeError, match="object receipt schema"):
        m.verify_imported_blocks(tiny[3])


def test_published_archive_audit_requires_every_receipt_and_preserves_edge_hours(tiny):
    _complete(tiny)
    result = m.finalize_full_retrospective(tiny[3])
    assert m.verify_imported_blocks(tiny[3]) == (0, 1)
    last = _json(result.output_path / "_block_receipts/0001.json")
    assert last["hours"] == 2
    (result.output_path / "_block_receipts/0001.json").unlink()
    with pytest.raises(RuntimeError, match="receipt inventory is incomplete"):
        m.verify_imported_blocks(tiny[3])


def test_completion_manifest_binds_published_metadata(tiny):
    _complete(tiny)
    result = m.finalize_full_retrospective(tiny[3])
    metadata = result.output_path / ".zmetadata"
    record = _json(metadata)
    complete = _json(result.output_path / "_complete_manifest.json")
    assert complete["zmetadata_sha256"] == hashlib.sha256(m._json_bytes(record)).hexdigest()
    record["metadata"][".zattrs"]["description"] = "changed after publication"
    _write(metadata, record)
    with pytest.raises(RuntimeError, match="metadata SHA-256"):
        m.inspect_assembly(tiny[3])


def test_consolidated_metadata_format_must_be_correct(tiny):
    status = _complete(tiny)
    path = status.staging_path / "_planned_zmetadata.json"
    record = _json(path)
    record["zarr_consolidated_format"] = 2
    _write(path, record)
    with pytest.raises(RuntimeError, match="consolidated global Zarr v2"):
        m.finalize_full_retrospective(tiny[3])


def test_real_zstd_native_chunks_publish_readable_zarr_with_partial_edges(tiny, monkeypatch):
    codecs = pytest.importorskip("numcodecs")
    zarr = pytest.importorskip("zarr")
    monkeypatch.setattr(m, "_decode_coordinate", _NATIVE_COORDINATE_DECODER)
    codec = codecs.get_codec({"id": "zstd", "level": 9})
    sources = [source_block(tiny, index) for index in (0, 1)]
    for index, source in enumerate(sources):
        manifest = _json(source / "_source_manifest.json")
        total = 0
        for key, receipt in manifest["objects"].items():
            path = source / key
            raw = path.read_bytes()
            if key == "streamflow/0.0":
                values = np.frombuffer(raw, dtype="<i4").copy()
                values[0], values[1], values[2] = -999900, 0, 25 + index
                raw = values.tobytes()
            compressed = codec.encode(raw)
            path.write_bytes(compressed)
            receipt["compressed_bytes"] = len(compressed)
            receipt["sha256"] = hashlib.sha256(compressed).hexdigest()
            _write(source / "_receipts" / f"{key.replace('/', '_')}.json", receipt)
            total += len(compressed)
        manifest["compressed_object_bytes"] = total
        _write(source / "_source_manifest.json", manifest)
        m.import_verified_r1b_block(source, tiny[3])
    result = m.finalize_full_retrospective(tiny[3])
    group = zarr.open_group(str(result.output_path), mode="r")
    assert set(group.array_keys()) == {"streamflow", "time", "feature_id"}
    assert group["streamflow"].shape == (6, 5)
    assert group["streamflow"].chunks == (4, 3)
    assert np.array_equal(group["time"][:], np.arange(6))
    assert np.array_equal(group["feature_id"][:], tiny[1])
    assert np.array_equal(group["streamflow"][0, :3], [-999900, 0, 25])
    assert np.array_equal(group["streamflow"][4, :3], [-999900, 0, 26])
    assert group["streamflow"].attrs["scale_factor"] == 0.009999999776482582
    assert m.verify_imported_blocks(tiny[3]) == (0, 1)
