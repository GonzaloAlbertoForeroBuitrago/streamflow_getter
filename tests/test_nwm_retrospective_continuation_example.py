"""Exercise the local boundary example against a real, tiny published Zarr."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import numpy as np
import pytest
from numcodecs import Zstd
from test_nwm_retrospective_r2b_materialize import source_block
from test_nwm_retrospective_r2b_materialize import tiny as tiny

from streamflow_getter.nwm.retrospective_bulk import materialize as m

_NATIVE_COORDINATE_DECODER = m._decode_coordinate


@pytest.fixture
def published_reference(tiny, monkeypatch):
    path = (
        Path(__file__).resolve().parents[1]
        / "examples/nwm_retrospective_no_da_boundaries.py"
    )
    spec = importlib.util.spec_from_file_location("no_da_boundary_example", path)
    example = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example)

    layout, ids, _, destination = tiny
    monkeypatch.setattr(m, "_decode_coordinate", _NATIVE_COORDINATE_DECODER)
    codec = Zstd(level=9)
    for index in range(layout.time_blocks):
        source = source_block(tiny, index)
        manifest_path = source / "_source_manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        total = 0
        for key, receipt in manifest["objects"].items():
            object_path = source / key
            blob = codec.encode(object_path.read_bytes())
            object_path.write_bytes(blob)
            receipt["compressed_bytes"] = len(blob)
            receipt["sha256"] = hashlib.sha256(blob).hexdigest()
            receipt_path = source / "_receipts" / f"{key.replace('/', '_')}.json"
            receipt_path.write_bytes(m._json_bytes(receipt))
            total += len(blob)
        manifest["compressed_object_bytes"] = total
        manifest_path.write_bytes(m._json_bytes(manifest))
        m.import_verified_r1b_block(source, destination)
    status = m.finalize_full_retrospective(destination)
    monkeypatch.setattr(example, "SOURCE_HOURS", layout.hours)
    monkeypatch.setattr(example, "SOURCE_REACHES", layout.reaches)
    monkeypatch.setattr(example, "ORDERED_FEATURE_ID_SHA256", layout.feature_id_sha)
    return example, status, ids, codec


def test_published_reference_reads_coordinates_without_loading_flows(
    published_reference, capsys
):
    example, status, expected_ids, _ = published_reference
    store = status.output_path
    # A discharge read would fail decompression. Coordinate verification is
    # deliberately not a full archive checksum or discharge audit.
    for path in (store / "streamflow").iterdir():
        if not path.name.startswith("."):
            path.write_bytes(b"not a valid Zstd streamflow chunk")
    before = {
        p.relative_to(store): p.read_bytes() for p in store.rglob("*") if p.is_file()
    }

    actual_ids = example._reference_ids(store)

    np.testing.assert_array_equal(actual_ids, expected_ids)
    after = {
        p.relative_to(store): p.read_bytes() for p in store.rglob("*") if p.is_file()
    }
    assert after == before
    output = capsys.readouterr().out
    assert "RETROSPECTIVE_REFERENCE_COORDINATES=PASS" in output
    assert "FLOW_ARRAY_READ=False" in output
    assert "FULL_ARCHIVE_HASH_SCAN=False" in output


def test_reference_rejects_an_hour_missing_from_real_time_coordinates(
    published_reference,
):
    example, status, _, codec = published_reference
    # The final logical two-hour chunk must contain [4, 5]; hour 5 is absent.
    blob = codec.encode(np.array([4, 6, 7, 8], dtype="<i8").tobytes())
    (status.output_path / "time/1").write_bytes(blob)
    with pytest.raises(
        ValueError, match="hourly coordinates are incomplete or reordered"
    ):
        example._reference_ids(status.output_path)


def test_reference_rejects_incorrect_ordered_feature_id_hash(published_reference):
    example, status, ids, codec = published_reference
    changed = ids.copy()
    changed[:2] = changed[1::-1]
    (status.output_path / "feature_id/0").write_bytes(codec.encode(changed.tobytes()))
    with pytest.raises(ValueError, match="feature IDs differ from the audited source"):
        example._reference_ids(status.output_path)


def test_reference_rejects_staging_before_opening_a_published_store(
    published_reference,
):
    example, status, _, _ = published_reference
    status.output_path.rename(status.staging_path)
    with pytest.raises(ValueError, match="original, complete retrospective Zarr"):
        example._reference_ids(status.output_path)
    assert status.staging_path.exists()
    assert not status.output_path.exists()
