"""Offline pilot-harness tests (small HDF5 arrays, no NWM download)."""

import importlib.util
from pathlib import Path
import sys
from dataclasses import dataclass

import h5py
import numpy as np
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "benchmarks/nwm_bulk_g3_local.py"
spec = importlib.util.spec_from_file_location("nwm_bulk_g3_local", SCRIPT)
pilot = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = pilot
spec.loader.exec_module(pilot)


@dataclass(frozen=True)
class TinyContract:
    missing_value: int = -999900


@pytest.fixture
def tiny(tmp_path):
    arrays = [
        np.array([0, -999900, 708, 5, -3, 0, 11], dtype=np.int32),
        np.array([1, -999900, 702, 0, -2, 0, 10], dtype=np.int32),
        np.array([4, -999900, 700, 7, 0, 0, 9], dtype=np.int32),
    ]
    paths = []
    for i, array in enumerate(arrays):
        path = tmp_path / f"source{i}.nc"
        with h5py.File(path, "w") as handle:
            handle.create_dataset("streamflow", data=array)
        paths.append(path)
    expected = np.stack(arrays, axis=1)
    return paths, expected


def test_stripe_iterator_exact_and_bounded(tiny):
    paths, expected = tiny
    observed = []
    with pilot.open_native_flow_vectors(paths) as datasets:
        for start, stop, block in pilot.native_stripes(datasets, expected.shape[0], 3):
            assert block.shape[0] <= 3
            assert block.dtype == np.dtype("int32")
            assert stop - start == block.shape[0]
            observed.append(block)
    np.testing.assert_array_equal(np.vstack(observed), expected)


def test_memmap_full_exact_roundtrip_and_source_unchanged(tiny, tmp_path):
    paths, expected = tiny
    before = [p.read_bytes() for p in paths]
    folder = tmp_path / "trial-memmap"
    outcome = pilot.ingest_candidate(
        paths=paths, folder=folder, mode="memmap",
        ids=np.array([17, 101, 3, 9, 42, 7, 800], dtype=np.int64),
        contract=TinyContract(),
        block_rows=2, chunk_rows=3,
    )
    assert outcome["missing"] == 3
    assert outcome["zeros"] == 6
    assert (folder / "_SUCCESS").exists()
    assert (folder / "manifest.json").exists()
    np.testing.assert_array_equal(np.load(folder / "raw_flow.npy"), expected)
    assert [p.read_bytes() for p in paths] == before


def test_corrupted_store_cannot_pass_full_verification(tiny, tmp_path):
    paths, expected = tiny
    folder = tmp_path / "manual"
    folder.mkdir()
    arr = pilot.open_writer(folder, "memmap", expected.shape, 2, -999900)
    arr[:, :] = expected
    arr[0, 0] = 12345
    arr.flush()
    del arr
    with pilot.open_native_flow_vectors(paths) as vectors:
        with pytest.raises(AssertionError):
            for start, stop, block in pilot.native_stripes(vectors, len(expected), 2):
                actual = np.load(folder / "raw_flow.npy", mmap_mode="r")[start:stop, :]
                np.testing.assert_array_equal(actual, block, strict=True)


def test_open_writer_refuses_unrecognized_method(tmp_path):
    with pytest.raises(ValueError, match="Unsupported"):
        pilot.open_writer(tmp_path, "bad", (3, 2), 2, -999900)


@pytest.mark.parametrize("size", [0, -1, True])
def test_stripes_reject_invalid_block_rows(tiny, size):
    paths, _ = tiny
    with pilot.open_native_flow_vectors(paths) as vectors:
        with pytest.raises(ValueError, match="block_rows"):
            list(pilot.native_stripes(vectors, 7, size))


def test_fails_to_reuse_existing_store(tiny, tmp_path):
    paths, _ = tiny
    folder = tmp_path / "existing"
    folder.mkdir()
    with pytest.raises(FileExistsError):
        pilot.ingest_candidate(
            paths, folder, "memmap", np.arange(1, 8),
            TinyContract(), 2, 2,
        )


def test_store_directory_totals(tmp_path):
    folder = tmp_path / "trial"
    folder.mkdir()
    (folder / "a").write_bytes(b"abc")
    (folder / "b").write_bytes(b"abcd")
    assert pilot.directory_totals(folder) == (7, 2)


def test_zarr_v3_codec_and_exact_roundtrip_smoke(tiny, tmp_path):
    zarr = pytest.importorskip("zarr")
    paths, expected = tiny
    for mode in ("zarr-zstd", "zarr-lz4"):
        folder = tmp_path / mode
        folder.mkdir()
        arr = pilot.open_writer(folder, mode, expected.shape, 3, -999900)
        arr[:, :] = expected
        del arr
        saved = pilot.open_reader(folder, mode)
        assert tuple(saved.shape) == expected.shape
        np.testing.assert_array_equal(np.asarray(saved[:]), expected)


def test_tiny_cf_encoded_netcdf_ingestion_integration(tmp_path):
    """Runs on the user's locked environment with h5netcdf installed."""
    pytest.importorskip("h5netcdf")
    import xarray as xr
    from streamflow_getter.operational_nwm import ForecastConfig

    config = ForecastConfig(date="2026-04-19", cycle=0, product="short_range")
    folder = tmp_path / "sources"
    folder.mkdir()
    ids = [9, 101, 3001]
    raws = [[0, -999900, 708], [1, -999900, 709]]
    for lead, data in enumerate(raws, 1):
        ds = xr.Dataset(
            data_vars={
                "streamflow": ("feature_id", np.asarray(data, dtype="int32"), {
                    "_FillValue": np.int32(-999900),
                    "missing_value": np.int32(-999900),
                    "scale_factor": np.float32(0.01),
                    "add_offset": np.float32(0),
                    "units": "m3 s-1",
                }),
            },
            coords={
                "feature_id": ("feature_id", np.asarray(ids, dtype="int64")),
                "reference_time": ("reference_time", [29609280], {
                    "units": "minutes since 1970-01-01 00:00:00 UTC",
                }),
                "time": ("time", [29609280 + lead * 60], {
                    "units": "minutes since 1970-01-01 00:00:00 UTC",
                }),
            },
            attrs={
                "NWM_version_number": "v3.0",
                "model_configuration": "short_range",
                "model_output_type": "channel_rt",
            },
        )
        ds.to_netcdf(folder / config.filename(lead), engine="h5netcdf")
    paths = pilot.source_files(folder, config, leads=2)
    checked_ids, contracts = pilot.audit_source_files(paths, config)
    np.testing.assert_array_equal(checked_ids, ids)
    assert len(contracts) == 2
    output = tmp_path / "verified_memmap"
    result = pilot.ingest_candidate(paths, output, "memmap", checked_ids, contracts[0], 2, 2)
    assert result["missing"] == 2
    assert result["zeros"] == 1
    assert result["stored_bytes"] > 0
    assert (output / "_SUCCESS").exists()
    np.testing.assert_array_equal(
        np.load(output / "raw_flow.npy"), np.asarray(raws, dtype="int32").T
    )


def test_hdf5_cache_opt_in(tiny, tmp_path):
    paths, expected = tiny
    compressed = []
    for i, path in enumerate(paths):
        target = tmp_path / f"chunked{i}.nc"
        with h5py.File(path, "r") as source, h5py.File(target, "w") as output:
            output.create_dataset(
                "streamflow", data=source["streamflow"][:],
                chunks=(len(expected),), compression="gzip",
            )
        compressed.append(target)
    paths = compressed
    with pilot.open_native_flow_vectors(paths, cache_mib=16) as datasets:
        assert all(
            ds.id.get_access_plist().get_chunk_cache()[1] == 16 * 1048576
            for ds in datasets
        )
        observed = np.vstack(
            [block for _, _, block in pilot.native_stripes(datasets, len(expected), 2)]
        )
    np.testing.assert_array_equal(observed, expected, strict=True)
    destination = tmp_path / "cache16"
    outcome = pilot.ingest_candidate(
        paths, destination, "memmap", np.arange(1, len(expected) + 1),
        TinyContract(), block_rows=2, chunk_rows=3, hdf5_cache_mib=16,
    )
    assert outcome["missing"] == 3
    np.testing.assert_array_equal(
        np.load(destination / "raw_flow.npy"), expected, strict=True
    )
    assert __import__("json").loads(
        (destination / "manifest.json").read_text()
    )["hdf5_cache_mib"] == 16


@pytest.mark.parametrize("bad", [0, -1, True, 1.5])
def test_hdf5_cache_rejects_invalid_values(tiny, bad):
    paths, _ = tiny
    with pytest.raises(ValueError, match="cache_mib"):
        with pilot.open_native_flow_vectors(paths, cache_mib=bad):
            pass
