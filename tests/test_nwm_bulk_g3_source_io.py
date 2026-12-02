"""Small offline HDF5 tests for the G3 source-read diagnostic."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

import h5py
import numpy as np
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "benchmarks/nwm_bulk_g3_source_io.py"
SPEC = importlib.util.spec_from_file_location("nwm_bulk_g3_source_io", SCRIPT)
BENCH = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = BENCH
SPEC.loader.exec_module(BENCH)


@pytest.fixture
def sources(tmp_path):
    raw1 = np.array([0, 1, -999900, 7, 0, 1399, 999, -999900, 5] * 31, dtype=np.int32)
    raw2 = np.array([4, 0, 2, -999900, 91, 0, 5, 7, 12] * 31, dtype=np.int32)
    paths = []
    for i, raw in enumerate([raw1, raw2], 1):
        path = tmp_path / f"f{i:03d}.nc"
        with h5py.File(path, "w") as stream:
            ds = stream.create_dataset("streamflow", data=raw, chunks=(raw.size,), compression="gzip", shuffle=True)
            ds.attrs["_FillValue"] = np.int32(-999900)
        paths.append(path)
    return paths, np.concatenate([raw1, raw2])


def test_modes_agree_exactly_on_raw_bytes_and_counts(sources):
    paths, expected = sources
    results = [BENCH.scan_files(paths, method, block_rows=17, cache_mib=1) for method in BENCH.METHODS]
    import hashlib
    wanted_hash = hashlib.sha256(expected.tobytes()).hexdigest()
    for result in results:
        assert result["source_raw_sha256"] == wanted_hash
        assert result["raw_discharge_bytes"] == expected.nbytes
        assert result["file_count"] == 2
        assert result["reach_count"] == len(expected) // 2
        assert result["missing_count"] == int(np.count_nonzero(expected == -999900))
        assert result["valid_zero_count"] == int(np.count_nonzero(expected == 0))
        assert result["hdf5_chunk_bytes"] == (len(expected) // 2) * 4
        assert result["read_seconds"] >= 0


@pytest.mark.parametrize("mode", ["", "unsupported", "stripes-default"])
def test_empty_list_or_bad_method_rejected(mode, sources):
    with pytest.raises(ValueError):
        BENCH.scan_files([] if mode == "stripes-default" else sources[0], mode)


@pytest.mark.parametrize("rows", [0, -1, True])
def test_invalid_block_rows_rejected(sources, rows):
    with pytest.raises(ValueError, match="block_rows"):
        BENCH.scan_files(sources[0], "striped-default", block_rows=rows)


def test_wrong_dtype_rejected(tmp_path):
    path = tmp_path / "invalid.nc"
    with h5py.File(path, "w") as stream:
        ds = stream.create_dataset("streamflow", data=np.array([1.5, 2.5]))
        ds.attrs["_FillValue"] = -999900
    with pytest.raises(ValueError, match="one-dimensional int32"):
        BENCH.scan_files([path], "whole-vector")


def test_missing_fill_rejected(tmp_path):
    path = tmp_path / "missing-fill.nc"
    with h5py.File(path, "w") as stream:
        stream.create_dataset("streamflow", data=np.array([1, 2], dtype="int32"))
    with pytest.raises(ValueError, match="Missing _FillValue"):
        BENCH.scan_files([path], "whole-vector")


def test_path_selection_checks_missing_files(tmp_path):
    class Config:
        def filename(self, lead):
            return f"f{lead:03d}.nc"
    with pytest.raises(FileNotFoundError, match="Local NWM file missing"):
        BENCH.paths_for_leads(tmp_path, Config(), 2)
    with pytest.raises(ValueError, match="1..18"):
        BENCH.paths_for_leads(tmp_path, Config(), 19)


def test_positive_ratio_only():
    assert BENCH.peak_ratio(12.0, 3.0) == 4.0
    with pytest.raises(ValueError):
        BENCH.peak_ratio(1.0, 0.0)


def test_one_element_array_fill_value_supported(tmp_path):
    path = tmp_path / "array-fill.nc"
    with h5py.File(path, "w") as stream:
        ds = stream.create_dataset(
            "streamflow",
            data=np.array([0, -999900, 42], dtype="int32"),
            chunks=(3,),
            compression="gzip",
        )
        ds.attrs["_FillValue"] = np.array([-999900], dtype="int32")

    for method in BENCH.METHODS:
        result = BENCH.scan_files(
            [path], method, block_rows=1, cache_mib=1
        )
        assert result["missing_count"] == 1
        assert result["valid_zero_count"] == 1
        assert result["raw_discharge_bytes"] == 12


def test_multi_element_fill_value_rejected(tmp_path):
    path = tmp_path / "invalid-array-fill.nc"
    with h5py.File(path, "w") as stream:
        ds = stream.create_dataset(
            "streamflow",
            data=np.array([0, -999900], dtype="int32"),
        )
        ds.attrs["_FillValue"] = np.array(
            [-999900, -1], dtype="int32"
        )

    with pytest.raises(
        ValueError, match="exactly one integer _FillValue"
    ):
        BENCH.scan_files([path], "whole-vector")
