"""G4c offline end-to-end integration tests; no HTTP or national fixtures."""
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path

import h5py
import numpy as np
import pytest

from streamflow_getter.nwm_bulk import plan_native_bulk_leads
from streamflow_getter.nwm_bulk_contract import NativeChannelContract
from streamflow_getter.nwm_bulk_store import (
    _load_cycle, _matrix_stats, _safe_basename, ingest_verified_native_cycle,
)
from streamflow_getter.operational_nwm import ForecastConfig


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def cycle_fixture(tmp_path):
    config = ForecastConfig(date="2026-04-19", cycle=0, product="short_range", domain="conus")
    sources = plan_native_bulk_leads(config, start_hour=1, end_hour=3)
    ids = np.array([101, 179, 181, 999001, 888002, 1234567], dtype="int64")
    matrix = np.array([
        [0, 4, 6],
        [-999900, -999900, -999900],
        [38, 708, 0],
        [0, 0, 0],
        [1, 2, 3],
        [100, 200, 300],
    ], dtype="int32")
    ordered = hashlib.sha256(ids.astype("<i8").tobytes()).hexdigest()
    leads = []
    contract_base = NativeChannelContract(
        feature_count=ids.size, ordered_feature_sha256=ordered,
        nwm_version="v3.0", units="m3 s-1", raw_dtype="int32",
        missing_value=-999900, scale_dtype="float32",
        scale_bits_hex=np.float32(.01).tobytes().hex(),
        offset_dtype="float32", offset_bits_hex=np.float32(0).tobytes().hex(),
        reference_minutes=29609280, valid_minutes=29609340,
    )
    for index, source in enumerate(sources):
        path = tmp_path / source.filename
        with h5py.File(path, "w") as h5:
            h5.create_dataset("feature_id", data=ids)
            flow = h5.create_dataset("streamflow", data=matrix[:, index], chunks=(len(ids),), compression="gzip")
            flow.attrs["_FillValue"] = np.int32(-999900)
            flow.attrs["missing_value"] = np.int32(-999900)
            flow.attrs["scale_factor"] = np.float32(.01)
            flow.attrs["add_offset"] = np.float32(0)
            flow.attrs["units"] = "m3 s-1"
        native = replace(contract_base, valid_minutes=29609280 + source.lead_hour * 60)
        digest = _sha(path)
        g4a_manifest = {
            "schema": 1, "status": "VERIFIED", "source": asdict(source),
            "size_bytes": path.stat().st_size, "sha256": digest,
            "generation": f"source-gen-{source.lead_hour}", "etag": f"etag-{source.lead_hour}",
            "contract": asdict(native),
        }
        (tmp_path / (source.filename + ".manifest.json")).write_text(json.dumps(g4a_manifest))
        leads.append({
            "lead_hour": source.lead_hour, "valid_minutes": native.valid_minutes,
            "filename": source.filename, "manifest_filename": source.filename + ".manifest.json",
            "size_bytes": path.stat().st_size, "sha256": digest,
            "generation": f"source-gen-{source.lead_hour}", "etag": f"etag-{source.lead_hour}",
        })
    common = contract_base
    cycle = {
        "schema": 1, "status": "VERIFIED", "kind": "nwm_native_forecast_cycle",
        "simulation": {
            "date": config.date, "cycle": config.cycle, "product": config.product,
            "domain": config.domain, "expected_nwm_version": "3.0",
        },
        "network": {
            "feature_count": common.feature_count,
            "ordered_feature_sha256": common.ordered_feature_sha256,
            "nwm_version": common.nwm_version,
            "reference_minutes": common.reference_minutes,
            "raw_dtype": common.raw_dtype,
            "units": common.units, "missing_value": common.missing_value,
            "scale_dtype": common.scale_dtype, "scale_bits_hex": common.scale_bits_hex,
            "offset_dtype": common.offset_dtype, "offset_bits_hex": common.offset_bits_hex,
        },
        "leads": leads,
        "total_source_bytes": sum(row["size_bytes"] for row in leads),
    }
    manifest = tmp_path / "cycle_f001_f003.manifest.json"
    manifest.write_text(json.dumps(cycle))
    return manifest, matrix, ids


def test_valid_fixture_is_verified_without_network(cycle_fixture):
    manifest, matrix, ids = cycle_fixture
    record, paths, contracts, hours, rows = _load_cycle(manifest)
    assert len(paths) == 3
    assert hours == (1, 2, 3)
    assert record["network"]["feature_count"] == ids.size
    assert [c.valid_minutes for c in contracts] == [29609340, 29609400, 29609460]
    assert all(r["sha256"] == _sha(p) for r, p in zip(rows, paths, strict=True))


@pytest.mark.parametrize("bad", ["/tmp/file", "../file", "dir/file", "", ".", "..", "dir\\file", None])
def test_filename_validation_prevents_escape(bad):
    with pytest.raises(ValueError, match="Untrusted filename"):
        _safe_basename(bad)


@pytest.mark.parametrize("field,value", [
    ("status", "DRAFT"), ("kind", "something_else"), ("schema", 2),
])
def test_rejects_nonverified_cycle(cycle_fixture, field, value):
    manifest, *_ = cycle_fixture
    record = json.loads(manifest.read_text())
    record[field] = value
    manifest.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="verified G4b"):
        _load_cycle(manifest)


def test_rejects_mismatched_content_digest(cycle_fixture):
    manifest, *_ = cycle_fixture
    f = next(manifest.parent.glob("*.nc"))
    with f.open("ab") as handle:
        handle.write(b"change")
    with pytest.raises(ValueError, match="checksum/size mismatch"):
        _load_cycle(manifest)


def test_rejects_missing_native_file_without_downloading(cycle_fixture):
    manifest, *_ = cycle_fixture
    f = next(manifest.parent.glob("*.nc"))
    f.unlink()
    with pytest.raises(ValueError, match="regular non-symlink"):
        _load_cycle(manifest)


def test_rejects_changed_network_fingerprint(cycle_fixture):
    manifest, *_ = cycle_fixture
    data = json.loads(manifest.read_text())
    data["network"]["ordered_feature_sha256"] = "0" * 64
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="network or total"):
        _load_cycle(manifest)


def test_rejects_changed_lead_provenance(cycle_fixture):
    manifest, *_ = cycle_fixture
    data = json.loads(manifest.read_text())
    data["leads"][0]["generation"] = "a different GCS object"
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="provenance mismatch"):
        _load_cycle(manifest)


def test_rejects_unsorted_leads(cycle_fixture):
    manifest, *_ = cycle_fixture
    data = json.loads(manifest.read_text())
    data["leads"].reverse()
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="contiguous ordered"):
        _load_cycle(manifest)


def test_rejects_nonadjacent_leads(cycle_fixture):
    manifest, *_ = cycle_fixture
    data = json.loads(manifest.read_text())
    data["leads"].pop(1)
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="contiguous ordered"):
        _load_cycle(manifest)


def test_rejects_wrong_forecast_version(cycle_fixture):
    manifest, *_ = cycle_fixture
    data = json.loads(manifest.read_text())
    data["simulation"]["expected_nwm_version"] = "3.1"
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="planning"):
        _load_cycle(manifest)


def test_rejects_symlink_source(cycle_fixture):
    manifest, *_ = cycle_fixture
    f = next(manifest.parent.glob("*.nc"))
    alternate = f.with_suffix(".backup")
    f.rename(alternate)
    f.symlink_to(alternate)
    with pytest.raises(ValueError, match="regular non-symlink"):
        _load_cycle(manifest)


@pytest.mark.parametrize("parameter", ["chunk_rows", "block_rows", "hdf5_cache_mib"])
@pytest.mark.parametrize("value", [0, -2, True, 1.5])
def test_invalid_parameters_do_not_create_store(cycle_fixture, tmp_path, parameter, value):
    manifest, *_ = cycle_fixture
    output = tmp_path / "store"
    with pytest.raises(ValueError, match="positive integer"):
        ingest_verified_native_cycle(manifest, output, **{parameter: value})
    assert not output.exists()


def test_invalid_expected_hash_rejected(cycle_fixture, tmp_path):
    manifest, *_ = cycle_fixture
    with pytest.raises(ValueError, match="expected_matrix_sha256"):
        ingest_verified_native_cycle(manifest, tmp_path / "store", expected_matrix_sha256="invalid")


def test_matrix_stats_matches_expected_raw_values(cycle_fixture):
    _, matrix, _ = cycle_fixture
    sha, missing, zeros = _matrix_stats(matrix, matrix.shape[0], matrix.shape[1], 2, -999900)
    assert sha == hashlib.sha256(matrix.tobytes()).hexdigest()
    assert missing == 3
    assert zeros == 5


def test_matrix_stats_checks_dtype():
    with pytest.raises(ValueError, match="shape/dtype"):
        _matrix_stats(np.zeros((2, 2), dtype="float32"), 2, 2, 1, -999900)


def test_rejects_output_next_to_sources(cycle_fixture):
    manifest, *_ = cycle_fixture
    with pytest.raises(ValueError, match="separate"):
        ingest_verified_native_cycle(manifest, manifest.parent / "store")


def test_end_to_end_actual_zarr_store_and_local_reuse(cycle_fixture, tmp_path):
    pytest.importorskip("zarr")
    manifest, matrix, ids = cycle_fixture
    output = tmp_path / "stored" / "three_leads"
    expected = hashlib.sha256(matrix.tobytes(order="C")).hexdigest()
    result = ingest_verified_native_cycle(
        manifest, output, chunk_rows=3, block_rows=2,
        hdf5_cache_mib=1, expected_matrix_sha256=expected,
    )
    assert result.disposition == "published_store"
    assert result.matrix_sha256 == expected
    assert result.feature_count == ids.size
    assert result.lead_hours == (1, 2, 3)
    assert (output / "_SUCCESS").is_file()
    import zarr
    stored = zarr.open_array(str(output / "raw_flow.zarr"), mode="r")
    np.testing.assert_array_equal(stored[:], matrix, strict=True)
    receipt = ingest_verified_native_cycle(
        manifest, output, chunk_rows=3, block_rows=2,
        hdf5_cache_mib=1, expected_matrix_sha256=expected,
    )
    assert receipt.disposition == "reused_verified_store"


def test_rejects_bad_expected_hash_without_publishing(cycle_fixture, tmp_path):
    pytest.importorskip("zarr")
    manifest, *_ = cycle_fixture
    output = tmp_path / "stored" / "wrong_hash"
    with pytest.raises(ValueError, match="expected raw matrix SHA-256"):
        ingest_verified_native_cycle(
            manifest, output, chunk_rows=2, block_rows=2, hdf5_cache_mib=1,
            expected_matrix_sha256="f" * 64,
        )
    assert not output.exists()
    assert not output.with_name(output.name + ".lock").exists()


def test_rejects_reusing_changed_store(cycle_fixture, tmp_path):
    pytest.importorskip("zarr")
    manifest, matrix, _ = cycle_fixture
    output = tmp_path / "stored" / "tamper"
    ingest_verified_native_cycle(manifest, output, chunk_rows=3, block_rows=3, hdf5_cache_mib=1)
    import zarr
    zarr.open_array(str(output / "raw_flow.zarr"), mode="r+")[0, 0] = 1000
    with pytest.raises(ValueError, match="raw values/counts changed"):
        ingest_verified_native_cycle(manifest, output, chunk_rows=3, block_rows=3, hdf5_cache_mib=1)


def test_same_output_with_different_chunk_parameters_not_reused(cycle_fixture, tmp_path):
    pytest.importorskip("zarr")
    manifest, _, _ = cycle_fixture
    output = tmp_path / "stored" / "different_config"
    ingest_verified_native_cycle(manifest, output, chunk_rows=3, block_rows=3, hdf5_cache_mib=1)
    with pytest.raises(FileExistsError, match="different source/configuration"):
        ingest_verified_native_cycle(manifest, output, chunk_rows=2, block_rows=2, hdf5_cache_mib=1)


def test_another_writer_lock_is_not_deleted(cycle_fixture, tmp_path):
    manifest, *_ = cycle_fixture
    output = tmp_path / "stored" / "locked"
    output.parent.mkdir(parents=True)
    lock = output.with_name(output.name + ".lock")
    lock.write_text("this belongs to another process")
    with pytest.raises(FileExistsError):
        ingest_verified_native_cycle(manifest, output, chunk_rows=3, block_rows=2, hdf5_cache_mib=1)
    assert lock.read_text() == "this belongs to another process"
    assert not output.exists()


def test_rejects_forged_absolute_forecast_timestamp(cycle_fixture):
    manifest, *_ = cycle_fixture
    data = json.loads(manifest.read_text())
    for row in data["leads"]:
        path = manifest.parent / row["manifest_filename"]
        lead_data = json.loads(path.read_text())
        lead_data["contract"]["reference_minutes"] += 60
        lead_data["contract"]["valid_minutes"] += 60
        path.write_text(json.dumps(lead_data))
        row["valid_minutes"] += 60
    data["network"]["reference_minutes"] += 60
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="forecast reference time"):
        _load_cycle(manifest)
