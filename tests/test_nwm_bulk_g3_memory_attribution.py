"""Offline unit tests for G3 memory-attribution instrumentation."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import sys

import h5py
import numpy as np
import pytest

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "benchmarks"))
SPEC = importlib.util.spec_from_file_location(
    "nwm_bulk_g3_memory_attribution", HERE / "benchmarks/nwm_bulk_g3_memory_attribution.py"
)
BM = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = BM
SPEC.loader.exec_module(BM)


@pytest.fixture
def sources(tmp_path):
    values = (
        np.array([0, 8, -999900, 12, 0, 99], dtype="int32"),
        np.array([22, -999900, 0, 9, 2, 3], dtype="int32"),
    )
    paths = []
    for i, data in enumerate(values):
        path = tmp_path / f"f{i}.h5"
        with h5py.File(path, "w") as handle:
            vector = handle.create_dataset("streamflow", data=data, chunks=(6,), compression="gzip")
            vector.attrs["_FillValue"] = np.int32(-999900)
        paths.append(path)
    return paths, values


def sample_rss():
    return 45.0


def synthetic_audit(paths):
    return np.array([1, 2, 3, 4, 5, 6], dtype="int64"), [object() for _ in paths]


@pytest.mark.parametrize("mode", ["scan-only-parallel", "scan-only-sequential", "audit-plus-parallel", "audit-plus-sequential"])
def test_all_scans_identical_and_read_only(sources, mode):
    paths, values = sources
    source_bytes = [p.read_bytes() for p in paths]
    result = BM.run_phase(
        paths, mode, block_rows=2, cache_mib=1, audit=synthetic_audit,
        get_rss=sample_rss, get_peak=lambda: 55.0,
    )
    assert result["status"] == "PASS"
    assert result["missing_count"] == 2
    assert result["valid_zero_count"] == 3
    assert json.loads(result["per_lead_sha256_json"]) == [
        hashlib.sha256(data.tobytes()).hexdigest() for data in values
    ]
    assert result["rss_before_mib"] == 45.0
    assert result["peak_rss_mib"] == 55.0
    assert source_bytes == [p.read_bytes() for p in paths]


def test_audit_only_excludes_scan(sources):
    paths, _ = sources
    called = []
    def reader(*args, **kwargs):
        called.append(True)
        raise AssertionError("Reader must not run")
    result = BM.run_phase(
        paths, "audit-only", audit=synthetic_audit, reader=reader,
        get_rss=sample_rss, get_peak=lambda: 55.0,
    )
    assert not called
    assert result["missing_count"] is None
    assert result["rss_after_audit_gc_mib"] == 45.0
    assert result["rss_after_scan_mib"] is None


def test_scan_only_excludes_audit(sources):
    paths, _ = sources
    def audit(_):
        raise AssertionError("Audit must not run")
    result = BM.run_phase(
        paths, "scan-only-sequential", audit=audit,
        get_rss=sample_rss, get_peak=lambda: 55.0,
    )
    assert result["rss_after_audit_mib"] is None
    assert result["missing_count"] == 2


@pytest.mark.parametrize("bad", ["broken", "", "audit-foo"])
def test_bad_modes_rejected(sources, bad):
    with pytest.raises(ValueError, match="Unsupported mode"):
        BM.run_phase(sources[0], bad)


def test_empty_sources_rejected():
    with pytest.raises(ValueError, match="At least one"):
        BM.run_phase([], "scan-only-parallel")


@pytest.mark.parametrize("bad", [0, -1, 0.2, True])
def test_bad_block_rejected(sources, bad):
    with pytest.raises(ValueError, match="block_rows"):
        BM.run_phase(sources[0], "scan-only-parallel", block_rows=bad)


@pytest.mark.parametrize("bad", [0, -1, 1.2, True])
def test_bad_cache_rejected(sources, bad):
    with pytest.raises(ValueError, match="cache_mib"):
        BM.run_phase(sources[0], "scan-only-parallel", cache_mib=bad)


def test_detects_file_change_during_read(sources):
    paths, _ = sources
    def reader(paths, *args, **kwargs):
        with paths[0].open("ab") as handle:
            handle.write(b"modified")
        return {"missing_count": 0, "valid_zero_count": 0, "per_lead_sha256_json": "[]"}
    with pytest.raises(RuntimeError, match="changed"):
        BM.run_phase(paths, "scan-only-parallel", reader=reader, get_rss=sample_rss, get_peak=lambda: 55.0)


def test_rotation():
    assert BM.rotated_modes(1) == BM.MODES
    assert BM.rotated_modes(2) == BM.MODES[1:] + BM.MODES[:1]
    assert BM.rotated_modes(6) == BM.MODES
    with pytest.raises(ValueError, match="positive"):
        BM.rotated_modes(0)
