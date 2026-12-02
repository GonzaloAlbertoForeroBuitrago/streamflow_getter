"""Offline, tiny HDF5 tests for G3 source-only memory diagnostic."""

import importlib.util
from pathlib import Path
import sys

import h5py
import numpy as np
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "benchmarks/nwm_bulk_g3_memory.py"
SPEC = importlib.util.spec_from_file_location("nwm_bulk_g3_memory", SCRIPT)
BM = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = BM
SPEC.loader.exec_module(BM)


@pytest.fixture
def fixture_sources(tmp_path):
    arrays = (
        np.array([0, -999900, 38, 500, 0, -2, 1, 1], dtype=np.int32),
        np.array([8, -999900, 0, 0, 7, 6, -3, 1], dtype=np.int32),
        np.array([0, -999900, 22, 8, 9, 10, 11, -1], dtype=np.int32),
    )
    files = []
    for i, values in enumerate(arrays):
        path = tmp_path / f"lead{i}.h5"
        with h5py.File(path, "w") as f:
            var = f.create_dataset(
                "streamflow", data=values, chunks=(8,), compression="gzip", shuffle=True
            )
            var.attrs["_FillValue"] = np.array([-999900], dtype=np.int32)
        files.append(path)
    return files, arrays


def test_parallel_and_sequential_agree_on_exact_raw_hashes_and_counts(fixture_sources):
    paths, arrays = fixture_sources
    results = [
        BM.scan_paths(paths, mode, block_rows=3, cache_mib=1, sample=lambda: 24.0)
        for mode in BM.METHODS
    ]
    for key in (
        "lead_count", "reach_count", "raw_discharge_bytes", "missing_count",
        "valid_zero_count", "per_lead_sha256_json",
    ):
        assert results[0][key] == results[1][key], key
    assert results[0]["missing_count"] == 3
    assert results[0]["valid_zero_count"] == 5
    assert results[0]["reach_count"] == 8
    assert results[0]["raw_discharge_bytes"] == 3 * 8 * 4
    assert results[0]["peak_checkpoint_mib"] == 24.0
    import hashlib
    import json
    assert json.loads(results[0]["per_lead_sha256_json"]) == [
        hashlib.sha256(a.tobytes()).hexdigest() for a in arrays
    ]


def test_hdf5_inputs_read_only(fixture_sources):
    paths, _ = fixture_sources
    original = [p.read_bytes() for p in paths]
    for mode in BM.METHODS:
        BM.scan_paths(paths, mode, block_rows=2, cache_mib=1, sample=lambda: 50.0)
    assert original == [p.read_bytes() for p in paths]


@pytest.mark.parametrize("bad", [0, -1, 2.5, True])
def test_reject_invalid_cache(fixture_sources, bad):
    paths, _ = fixture_sources
    with pytest.raises(ValueError, match="cache_mib"):
        BM.scan_paths(paths, "parallel-stripes", cache_mib=bad)


@pytest.mark.parametrize("bad", [0, -1, 2.5, True])
def test_reject_invalid_block_rows(fixture_sources, bad):
    paths, _ = fixture_sources
    with pytest.raises(ValueError, match="block_rows"):
        BM.scan_paths(paths, "parallel-stripes", block_rows=bad)


def test_reject_missing_files_and_unknown_method(fixture_sources):
    paths, _ = fixture_sources
    with pytest.raises(ValueError, match="At least one"):
        BM.scan_paths([], "parallel-stripes")
    with pytest.raises(ValueError, match="Unsupported method"):
        BM.scan_paths(paths, "nope")


def test_reject_missing_or_multi_value_fill(tmp_path):
    path = tmp_path / "bad.h5"
    with h5py.File(path, "w") as handle:
        var = handle.create_dataset("streamflow", data=np.array([1, 2], dtype=np.int32))
    with pytest.raises(ValueError, match="Missing _FillValue"):
        BM.scan_paths([path], "sequential-vectors", sample=lambda: 50)
    with h5py.File(path, "r+") as handle:
        handle["streamflow"].attrs["_FillValue"] = np.array([-999900, -1], dtype=np.int32)
    with pytest.raises(ValueError, match="exactly one"):
        BM.scan_paths([path], "parallel-stripes", sample=lambda: 50)


def test_reject_mismatched_reach_counts(fixture_sources, tmp_path):
    paths, _ = fixture_sources
    mismatch = tmp_path / "diff.h5"
    with h5py.File(mismatch, "w") as handle:
        var = handle.create_dataset("streamflow", data=np.array([0, 2], dtype=np.int32))
        var.attrs["_FillValue"] = -999900
    for method in BM.METHODS:
        with pytest.raises(ValueError, match="Inconsistent reach count"):
            BM.scan_paths([paths[0], mismatch], method, sample=lambda: 50)


def test_reject_inconsistent_fills(fixture_sources, tmp_path):
    paths, _ = fixture_sources
    mismatch = tmp_path / "diff.h5"
    with h5py.File(mismatch, "w") as handle:
        var = handle.create_dataset("streamflow", data=np.zeros(8, dtype=np.int32))
        var.attrs["_FillValue"] = -1
    for method in BM.METHODS:
        with pytest.raises(ValueError, match="Inconsistent fill values"):
            BM.scan_paths([paths[0], mismatch], method, sample=lambda: 50)


def test_validated_fill_accepts_scalar_and_one_element_array(tmp_path):
    path = tmp_path / "scalar.h5"
    with h5py.File(path, "w") as handle:
        var = handle.create_dataset("streamflow", data=np.array([0, 7], dtype=np.int32))
        var.attrs["_FillValue"] = np.int32(-999900)
        assert BM.validated_fill(var) == -999900
        del var.attrs["_FillValue"]
        var.attrs["_FillValue"] = np.array([-999900], dtype=np.int32)
        assert BM.validated_fill(var) == -999900


def test_comparison_order_rotates():
    assert BM.compare_order(1) == BM.METHODS
    assert BM.compare_order(2) == BM.METHODS[::-1]
    assert BM.compare_order(3) == BM.METHODS
    with pytest.raises(ValueError, match="repetition"):
        BM.compare_order(0)


def test_process_rss_is_nonnegative_if_available():
    value = BM.current_rss_mib()
    assert np.isnan(value) or value >= 0
    assert BM.process_peak_rss_mib() > 0
