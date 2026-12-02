"""Offline test coverage for read-only G3 E4/E5/E6 query harness."""
import importlib.util
import json
from pathlib import Path
import sys

import numpy as np
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "benchmarks/nwm_bulk_g3_queries.py"
spec = importlib.util.spec_from_file_location("nwm_bulk_g3_queries", SCRIPT)
query = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = query
spec.loader.exec_module(query)


@pytest.fixture
def stores(tmp_path):
    root = tmp_path / "data/nwm_bulk/experiments"
    data = np.arange(36, dtype=np.int32).reshape(12, 3)
    ids = np.arange(101, 113, dtype=np.int64)
    import hashlib
    ids_sha = hashlib.sha256(ids.astype("<i8").tobytes()).hexdigest()
    raw_hash = hashlib.sha256(data.tobytes()).hexdigest()
    found = {}
    for mode in query.METHODS:
        folder = root / f"G3_example_{mode}" / mode
        folder.mkdir(parents=True)
        (folder / "_SUCCESS").write_text("verified\n")
        np.save(folder / "feature_ids.npy", ids)
        if mode == "memmap":
            np.save(folder / "raw_flow.npy", data)
        (folder / "manifest.json").write_text(json.dumps({
            "verified": True, "mode": mode, "all_leads_match_contract": True,
            "shape_reach_time": [12, 3],
            "native_int32_sha256_C_reach_time": raw_hash,
            "contract": {"ordered_feature_sha256": ids_sha},
        }))
        found[mode] = folder
    return tmp_path, found, data


def test_discovery_and_catalog_verification(stores):
    workspace, found, data = stores
    picked = query.select_stores(workspace)
    assert picked == found
    identity = query.verify_store_catalog(picked)
    assert identity["shape"] == data.shape


def test_rejects_bad_id_hash(stores):
    _, found, _ = stores
    path = found["zarr-zstd"] / "manifest.json"
    data = json.loads(path.read_text())
    data["contract"]["ordered_feature_sha256"] = "a" * 64
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="Invalid feature ID digest"):
        query.verify_store_catalog(found)


def test_rejects_wrong_matrix_identity(stores):
    _, found, _ = stores
    path = found["zarr-lz4"] / "manifest.json"
    data = json.loads(path.read_text())
    data["native_int32_sha256_C_reach_time"] = "b" * 64
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="different shapes or raw matrix fingerprints"):
        query.verify_store_catalog(found)


def test_memmap_queries_preserve_requested_order(stores):
    _, found, data = stores
    reader = query.open_store(found["memmap"], "memmap")
    positions = np.array([11, 0, 6, 2])
    actual = query.query_values(reader, "memmap", positions, None)
    np.testing.assert_array_equal(actual, data[positions, :])
    np.testing.assert_array_equal(query.query_values(reader, "memmap", np.array([4]), None), data[4, :])
    np.testing.assert_array_equal(query.query_values(reader, "memmap", None, 2), data[:, 2])


def test_positions_deterministic_unique():
    left = query.positions_for_size(10, 200, 111)
    right = query.positions_for_size(10, 200, 111)
    np.testing.assert_array_equal(left, right)
    assert len(np.unique(left)) == 10
    assert not np.array_equal(left, np.sort(left))


@pytest.mark.parametrize("size", [0, 13, -2])
def test_rejects_invalid_query_sizes(size):
    with pytest.raises(ValueError, match="Query size"):
        query.positions_for_size(size, 12, 1)


def test_invalid_mode_rejected(stores):
    with pytest.raises(ValueError, match="Unsupported format"):
        query.open_store(stores[1]["memmap"], "Parquet")


def test_snapshot_without_lead_rejected(stores):
    reader = query.open_store(stores[1]["memmap"], "memmap")
    with pytest.raises(ValueError, match="lead must be specified"):
        query.query_values(reader, "memmap", None, None)


def test_zarr_orthogonal_selection(tiny_zarr=None):
    pytest.importorskip("zarr")
    import zarr
    import tempfile
    with tempfile.TemporaryDirectory() as folder:
        arr = zarr.create_array(
            store=folder, shape=(12, 3), chunks=(4, 3),
            dtype="int32", zarr_format=3,
        )
        data = np.arange(36, dtype=np.int32).reshape(12, 3)
        arr[:, :] = data
        selection = np.array([8, 2, 10, 0], dtype=np.int64)
        output = query.query_values(arr, "zarr-zstd", selection, None)
        np.testing.assert_array_equal(output, data[selection, :])
