"""Offline tests for G3 fixed-store chunk comparator; no Zarr/network required."""
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType

import numpy as np
import pytest

MOD_PATH = Path(__file__).resolve().parents[1] / "benchmarks/nwm_bulk_g3_chunk_compare.py"
BENCH_DIR = str(MOD_PATH.parent)
if BENCH_DIR not in sys.path:
    sys.path.insert(0, BENCH_DIR)
spec = importlib.util.spec_from_file_location("g3_fixed_chunk_compare", MOD_PATH)
BENCH = importlib.util.module_from_spec(spec)
spec.loader.exec_module(BENCH)


def write_store(root, run, mode, chunk, ids=(101, 179, 181), stamp=0):
    folder = root / f"G3_{run}" / mode
    folder.mkdir(parents=True)
    np.save(folder / "feature_ids.npy", np.asarray(ids, dtype=np.int64))
    meta = {
        "mode": mode, "verified": True, "all_leads_match_contract": True,
        "native_int32_sha256_C_reach_time": BENCH.EXPECTED_SHA256,
        "shape_reach_time": list(BENCH.EXPECTED_SHAPE),
        "chunk_rows": chunk, "contract": {"test": "same"},
    }
    (folder / "manifest.json").write_text(json.dumps(meta))
    marker = folder / "_SUCCESS"
    marker.touch()
    return folder


def test_order_rotates_and_reverses():
    assert BENCH.comparison_order(1) == (1024, 4096, 16384)
    assert BENCH.comparison_order(2) == (4096, 16384, 1024)
    assert BENCH.comparison_order(3) == (16384, 1024, 4096)
    assert BENCH.comparison_order(4) == (16384, 4096, 1024)
    assert BENCH.comparison_order(6) == (4096, 1024, 16384)


def test_invalid_repetition():
    with pytest.raises(ValueError):
        BENCH.comparison_order(0)


def test_identity_rejects_mismatched_feature_ids(tmp_path, monkeypatch):
    monkeypatch.setattr(BENCH, "EXPECTED_SHAPE", (3, 18))
    base = write_store(tmp_path, 0, "memmap", None)
    z1 = write_store(tmp_path, 1, "zarr-zstd", 1024)
    z2 = write_store(tmp_path, 2, "zarr-zstd", 4096, ids=(101, 181, 179))
    with pytest.raises(ValueError, match="Different ordered feature IDs"):
        BENCH.verify_identity({1024: z1, 4096: z2}, base)


def test_selection_requires_all_chunks(tmp_path):
    root = tmp_path / "data/nwm_bulk/experiments"
    write_store(root, 0, "memmap", None)
    write_store(root, 1, "zarr-zstd", 1024)
    with pytest.raises(FileNotFoundError, match="chunk_rows=4096"):
        BENCH.find_stores(tmp_path)


def test_selection_discriminates_chunk_rows(tmp_path):
    root = tmp_path / "data/nwm_bulk/experiments"
    base = write_store(root, 0, "memmap", None)
    one = write_store(root, 1, "zarr-zstd", 1024)
    two = write_store(root, 2, "zarr-zstd", 4096)
    three = write_store(root, 3, "zarr-zstd", 16384)
    chosen, b = BENCH.find_stores(tmp_path)
    assert chosen == {1024: one, 4096: two, 16384: three}
    assert b == base


def test_selection_rejects_incomplete(tmp_path):
    root = tmp_path / "data/nwm_bulk/experiments"
    write_store(root, 0, "memmap", None)
    p1 = write_store(root, 1, "zarr-zstd", 1024)
    write_store(root, 2, "zarr-zstd", 4096)
    write_store(root, 3, "zarr-zstd", 16384)
    (p1 / "_SUCCESS").unlink()
    with pytest.raises(FileNotFoundError, match="chunk_rows=1024"):
        BENCH.find_stores(tmp_path)


def test_write_csv_and_summary(tmp_path, capsys):
    rows = [dict.fromkeys(BENCH.FIELDS, "") | {
        "chunk_rows": chunk, "seconds": sec, "query": "reach_batch_1",
    } for chunk, sec in [(1024, .001), (4096, .002), (16384, .003)]]
    path = tmp_path / "t.csv"
    BENCH.write_csv(path, rows)
    assert len(path.read_text().splitlines()) == 4
    BENCH.print_summary(rows)
    assert "reach_batch_1,1.0000,2.0000,3.0000" in capsys.readouterr().out


def test_manifest_gate_checks_full_shape_and_hash(tmp_path):
    root = tmp_path / "data/nwm_bulk/experiments"
    p = write_store(root, 1, "zarr-zstd", 1024)
    assert BENCH.is_eligible(p, "zarr-zstd", BENCH.EXPECTED_SHA256)
    manifest = json.loads((p / "manifest.json").read_text())
    manifest["native_int32_sha256_C_reach_time"] = "wrong"
    (p / "manifest.json").write_text(json.dumps(manifest))
    assert not BENCH.is_eligible(p, "zarr-zstd", BENCH.EXPECTED_SHA256)
