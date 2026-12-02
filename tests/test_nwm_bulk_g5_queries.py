"""G5 offline query contracts + one optional real Zarr 3 integration test."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from streamflow_getter.nwm_bulk_query import open_verified_nwm_store
from streamflow_getter.nwm_bulk_contract import decode_raw_streamflow


class FakeZarr:
    def __init__(self, data, chunks=(3, 3)):
        self.data = np.array(data, dtype=np.int32)
        self.shape = self.data.shape
        self.dtype = self.data.dtype
        self.chunks = chunks
        self.calls = []

    @property
    def oindex(self):
        return self

    def __getitem__(self, key):
        self.calls.append(key)
        return self.data[key]


def build_store(folder, ids=None, matrix=None, chunk_rows=3):
    folder.mkdir(parents=True)
    ids = np.array([101, 179, 181, 999001, 888002, 1234567] if ids is None else ids, dtype=np.int64)
    matrix = np.array([
        [0, 4, 6],
        [-999900, -999900, -999900],
        [38, 708, 0],
        [0, 0, 0],
        [1, 2, 3],
        [100, 200, 300],
    ] if matrix is None else matrix, dtype=np.int32)
    assert matrix.shape == (len(ids), 3)
    np.save(folder / "feature_ids.npy", ids, allow_pickle=False)
    (folder / "raw_flow.zarr").mkdir()
    (folder / "_SUCCESS").write_text("Verified G4c publication\n")
    network_hash = hashlib.sha256(ids.astype("<i8", copy=False).tobytes(order="C")).hexdigest()
    reference = 29609280
    valid = [reference + i * 60 for i in (1, 2, 3)]
    network = {
        "feature_count": ids.size,
        "ordered_feature_sha256": network_hash,
        "nwm_version": "v3.0",
        "reference_minutes": reference,
        "raw_dtype": "int32",
        "units": "m3 s-1",
        "missing_value": -999900,
        "scale_dtype": "float32",
        "scale_bits_hex": np.float32(.01).astype("<f4").tobytes().hex(),
        "offset_dtype": "float32",
        "offset_bits_hex": np.float32(0).astype("<f4").tobytes().hex(),
    }
    manifest = {
        "schema": 1,
        "status": "VERIFIED",
        "kind": "nwm_bulk_zarr3_zstd",
        "source_cycle_manifest": "cycle_f001_f003.manifest.json",
        "source_cycle_sha256": "1" * 64,
        "simulation": {
            "date": "2026-04-19", "cycle": 0, "product": "short_range",
            "domain": "conus", "expected_nwm_version": "3.0",
        },
        "network": network,
        "source_leads": [{"lead_hour": i, "valid_minutes": minute} for i, minute in zip((1, 2, 3), valid)],
        "feature_count": ids.size,
        "ordered_feature_sha256": network_hash,
        "lead_hours": [1, 2, 3],
        "valid_minutes": valid,
        "chunk_shape": [min(chunk_rows, ids.size), 3],
        "raw_dtype": "int32",
        "compression": "blosc-zstd-shuffle-level3",
        "matrix_sha256": hashlib.sha256(matrix.tobytes(order="C")).hexdigest(),
        "missing_count": int(np.count_nonzero(matrix == -999900)),
        "valid_zero_count": int(np.count_nonzero(matrix == 0)),
    }
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2))
    return folder, matrix, ids, manifest


@pytest.fixture
def store_fixture(tmp_path, monkeypatch):
    folder, matrix, ids, manifest = build_store(tmp_path / "store")
    fake = FakeZarr(matrix, tuple(manifest["chunk_shape"]))
    monkeypatch.setitem(sys.modules, "zarr", SimpleNamespace(open_array=lambda *args, **kwargs: fake))
    return folder, matrix, ids, manifest, fake


def test_open_metadata_and_unordered_network(store_fixture):
    folder, matrix, ids, _, fake = store_fixture
    reader = open_verified_nwm_store(folder)
    assert reader.lead_hours == (1, 2, 3)
    assert reader.forecast_init_utc == "2026-04-19T00:00:00Z"
    assert reader.valid_times_utc == (
        "2026-04-19T01:00:00Z", "2026-04-19T02:00:00Z", "2026-04-19T03:00:00Z"
    )
    assert reader.feature_count == len(ids)
    assert fake.calls == []  # fast open must not read whole flow matrix


def test_get_reaches_preserves_requested_order_and_lead_order(store_fixture):
    folder, matrix, *_ = store_fixture
    reader = open_verified_nwm_store(folder)
    result = reader.get_reaches([888002, 101, 181], lead_hours=[3, 1], raw=True)
    assert result.feature_ids == (888002, 101, 181)
    assert result.lead_hours == (3, 1)
    assert result.valid_times_utc == ("2026-04-19T03:00:00Z", "2026-04-19T01:00:00Z")
    np.testing.assert_array_equal(result.values, matrix[[4, 0, 2]][:, [2, 0]])
    assert result.values.dtype == np.dtype("int32")
    assert result.units == "encoded int32"


def test_decoded_exact_cf_scale_fill_and_zero(store_fixture):
    folder, matrix, *_ = store_fixture
    reader = open_verified_nwm_store(folder)
    actual = reader.get_reaches([179, 101, 181], raw=False)
    expected = decode_raw_streamflow(
        matrix[[1, 0, 2], :], fill_value=-999900,
        scale_factor=np.float32(.01), add_offset=np.float32(0),
    )
    np.testing.assert_array_equal(actual.values, expected, strict=True)
    assert np.isnan(actual.values[0, :]).all()
    assert actual.values[1, 0] == 0.0
    assert actual.values.dtype == np.dtype("float64")
    assert actual.units == "m3 s-1"


def test_get_window_half_open_utc_and_timezone_offset(store_fixture):
    folder, matrix, *_ = store_fixture
    reader = open_verified_nwm_store(folder)
    actual = reader.get_window([101], "2026-04-19T02:00:00Z", "2026-04-19T03:00:00+00:00", raw=True)
    assert actual.lead_hours == (2,)
    np.testing.assert_array_equal(actual.values, [[4]])
    offset = reader.get_window([101], "2026-04-18T21:00:00-05:00", "2026-04-18T23:00:00-05:00", raw=True)
    assert offset.lead_hours == (2, 3)


def test_get_window_allow_seconds_boundary(store_fixture):
    reader = open_verified_nwm_store(store_fixture[0])
    result = reader.get_window([101], "2026-04-19T01:00:30Z", "2026-04-19T03:00:30Z", raw=True)
    assert result.lead_hours == (2, 3)


def test_get_snapshot_is_chunked_and_in_original_network_order(store_fixture):
    folder, matrix, ids, _, fake = store_fixture
    reader = open_verified_nwm_store(folder)
    blocks = list(reader.get_snapshot("2026-04-19T02:00:00Z", block_rows=2, raw=True))
    assert len(blocks) == 3
    np.testing.assert_array_equal(np.concatenate([b.feature_ids for b in blocks]), ids)
    np.testing.assert_array_equal(np.concatenate([b.values for b in blocks]), matrix[:, 1])
    assert all(b.lead_hour == 2 and b.values.size <= 2 for b in blocks)
    assert all(b.valid_time_utc == "2026-04-19T02:00:00Z" for b in blocks)
    assert len(fake.calls) == 3


def test_snapshot_decoded_missingness(store_fixture):
    reader = open_verified_nwm_store(store_fixture[0])
    blocks = list(reader.get_snapshot("2026-04-19T01:00:00Z", block_rows=4))
    values = np.concatenate([b.values for b in blocks])
    assert np.isnan(values[1])
    assert values[0] == 0.0
    assert values[2] == np.float64(38) * np.float64(np.float32(.01))


@pytest.mark.parametrize("ids", [[], [True], [0], [-1], [1.0], [101, 101], [2**64], None])
def test_invalid_feature_requests(store_fixture, ids):
    reader = open_verified_nwm_store(store_fixture[0])
    with pytest.raises(ValueError, match="feature_ids|Duplicate"):
        reader.get_reaches(ids)


def test_unknown_feature_rejected(store_fixture):
    reader = open_verified_nwm_store(store_fixture[0])
    with pytest.raises(ValueError, match="Unknown feature IDs"):
        reader.get_reaches([101, 99999])


@pytest.mark.parametrize("leads", [[], [True], [1, 1], [4], [-1], [1.5], None])
def test_invalid_lead_requests(store_fixture, leads):
    reader = open_verified_nwm_store(store_fixture[0])
    if leads is None:
        assert reader.get_reaches([101], lead_hours=leads).lead_hours == (1, 2, 3)
    else:
        with pytest.raises(ValueError, match="lead_hours|lead"):
            reader.get_reaches([101], lead_hours=leads)


@pytest.mark.parametrize("start,end", [
    ("2026-04-19T02:00:00", "2026-04-19T03:00:00Z"),
    ("2026-04-19T02:00:00Z", "2026-04-19T02:00:00Z"),
    ("2026-04-19T04:00:00Z", "2026-04-19T05:00:00Z"),
])
def test_invalid_windows(store_fixture, start, end):
    reader = open_verified_nwm_store(store_fixture[0])
    with pytest.raises(ValueError, match="offset|Window"):
        reader.get_window([101], start, end)


@pytest.mark.parametrize("time_value", [
    "2026-04-19T02:00:00", "2026-04-19T02:00:10Z", "2026-04-20T02:00:00Z"
])
def test_invalid_snapshot_times(store_fixture, time_value):
    reader = open_verified_nwm_store(store_fixture[0])
    with pytest.raises(ValueError, match="offset|Snapshot"):
        reader.get_snapshot(time_value)


@pytest.mark.parametrize("key", ["status", "kind", "compression", "raw_dtype", "matrix_sha256"])
def test_rejects_unverified_or_invalid_metadata(store_fixture, key):
    folder, matrix, ids, manifest, _ = store_fixture
    changed = dict(manifest)
    changed[key] = "bad"
    (folder / "manifest.json").write_text(json.dumps(changed))
    with pytest.raises(ValueError):
        open_verified_nwm_store(folder)


def test_rejects_modified_id_file(store_fixture):
    folder, matrix, ids, manifest, fake = store_fixture
    changed = ids.copy()
    changed[0] = 99999
    np.save(folder / "feature_ids.npy", changed, allow_pickle=False)
    with pytest.raises(ValueError, match="fingerprint|SHA-256"):
        open_verified_nwm_store(folder)


def test_rejects_missing_completion_marker(store_fixture):
    folder, *_ = store_fixture
    (folder / "_SUCCESS").unlink()
    with pytest.raises(ValueError, match="_SUCCESS"):
        open_verified_nwm_store(folder)


def test_rejects_wrong_zarr_shape(store_fixture):
    folder, matrix, ids, manifest, fake = store_fixture
    fake.shape = (matrix.shape[0], 99)
    with pytest.raises(ValueError, match="shape/dtype"):
        open_verified_nwm_store(folder)


def test_rejects_wrong_chunk_geometry(store_fixture):
    folder, matrix, ids, manifest, fake = store_fixture
    fake.chunks = (100, 3)
    with pytest.raises(ValueError, match="chunk geometry"):
        open_verified_nwm_store(folder)


def test_rejects_wrong_source_time(store_fixture):
    folder, matrix, ids, manifest, fake = store_fixture
    changed = dict(manifest)
    changed["valid_minutes"] = [m+60 for m in changed["valid_minutes"]]
    (folder / "manifest.json").write_text(json.dumps(changed))
    with pytest.raises(ValueError, match="time|valid"):
        open_verified_nwm_store(folder)


def test_verify_full_matrix_passes_and_detects_tampering(store_fixture):
    folder, matrix, ids, manifest, fake = store_fixture
    reader = open_verified_nwm_store(folder, verify_full_matrix=True, block_rows=2)
    assert reader.feature_count == 6
    fake.data[0, 1] = 9876
    # Normal open validates metadata and IDs, not the entire matrix bytes.
    assert open_verified_nwm_store(folder).feature_count == 6
    with pytest.raises(ValueError, match="Full raw matrix"):
        open_verified_nwm_store(folder, verify_full_matrix=True, block_rows=2)


def test_rejects_nonfinite_scale_metadata(store_fixture):
    folder, matrix, ids, manifest, fake = store_fixture
    changed = dict(manifest)
    changed["network"] = dict(manifest["network"])
    changed["network"]["scale_bits_hex"] = np.float32(np.nan).astype("<f4").tobytes().hex()
    (folder / "manifest.json").write_text(json.dumps(changed))
    with pytest.raises(ValueError, match="nonfinite"):
        open_verified_nwm_store(folder)


def test_rejects_duplicate_ids_when_reordered(store_fixture):
    folder, matrix, ids, manifest, fake = store_fixture
    ids[1] = ids[0]
    np.save(folder / "feature_ids.npy", ids)
    changed = dict(manifest)
    changed["ordered_feature_sha256"] = hashlib.sha256(ids.astype("<i8").tobytes()).hexdigest()
    changed["network"] = dict(manifest["network"])
    changed["network"]["ordered_feature_sha256"] = changed["ordered_feature_sha256"]
    (folder / "manifest.json").write_text(json.dumps(changed))
    with pytest.raises(ValueError, match="Duplicate feature"):
        open_verified_nwm_store(folder)


def test_valid_sorted_network_fast_lookup(tmp_path, monkeypatch):
    ids = [1, 5, 9, 15, 20, 100]
    matrix = np.arange(18, dtype=np.int32).reshape(6,3)
    folder, matrix, ids, manifest = build_store(tmp_path / "sorted", ids=ids, matrix=matrix)
    fake = FakeZarr(matrix, (3,3))
    monkeypatch.setitem(sys.modules, "zarr", SimpleNamespace(open_array=lambda *args, **kwargs: fake))
    reader = open_verified_nwm_store(folder)
    np.testing.assert_array_equal(reader.get_reaches([100, 1], raw=True).values, matrix[[5,0],:])
    assert reader._sorted_to_native is None


def test_snapshot_rejects_bad_block_rows(store_fixture):
    reader = open_verified_nwm_store(store_fixture[0])
    for value in (0, -1, True, 2.5):
        with pytest.raises(ValueError, match="block_rows"):
            reader.get_snapshot("2026-04-19T02:00:00Z", block_rows=value)


def test_open_rejects_bad_validation_options(store_fixture):
    for opt in ({"block_rows": 0}, {"verify_full_matrix": 123}):
        with pytest.raises(ValueError, match="block_rows|verify_full_matrix"):
            open_verified_nwm_store(store_fixture[0], **opt)


def test_real_zarr3_read_only_queries(tmp_path, monkeypatch):
    zarr = pytest.importorskip("zarr")
    folder, matrix, ids, manifest = build_store(tmp_path / "real-zarr")
    array = zarr.create_array(
        store=str(folder / "raw_flow.zarr"), shape=matrix.shape,
        chunks=tuple(manifest["chunk_shape"]), dtype="int32", fill_value=-999900,
        compressors=zarr.codecs.BloscCodec(cname="zstd", clevel=3, shuffle="shuffle"),
        zarr_format=3,
    )
    array[:] = matrix
    reader = open_verified_nwm_store(folder, verify_full_matrix=True, block_rows=2)
    r = reader.get_reaches([181, 101], raw=True)
    np.testing.assert_array_equal(r.values, matrix[[2,0],:])
    snapshot = list(reader.get_snapshot("2026-04-19T03:00:00Z", block_rows=2, raw=True))
    np.testing.assert_array_equal(np.concatenate([b.values for b in snapshot]), matrix[:,2])
