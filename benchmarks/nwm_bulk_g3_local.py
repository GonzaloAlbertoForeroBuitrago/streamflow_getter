"""G3 pilot: bounded-memory LOCAL NWM 18-lead ingestion and raw parity.

Research only: no downloads, no production API, no overwrite of inputs.
Compare NumPy memmap and Zarr 3 Blosc Zstd/LZ4 candidate stores.
Run each ingestion in its own subprocess to observe process-level peak RSS.
Only successful byte-exact stores receive _SUCCESS; data stay outside Git.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
import csv
from dataclasses import asdict
from datetime import UTC, datetime
import hashlib
from importlib.metadata import version as package_version
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
import time
import uuid

import numpy as np

MODES = ("memmap", "zarr-zstd", "zarr-lz4")
CSV_FIELDS = (
    "experiment_id", "run_id", "method", "source_uri", "source_etag_or_generation",
    "product", "domain", "forecast_init_utc", "lead_start", "lead_end", "reach_count",
    "row_or_value_count", "input_bytes", "transferred_response_bytes", "stored_bytes",
    "object_count", "duration_seconds", "verify_seconds", "peak_rss_mib",
    "cache_state", "worker_count", "compression", "chunk_shape", "data_equal",
    "hdf5_cache_mib", "notes", "git_sha", "software_versions", "status",
)


def source_files(folder: Path, config, leads: int) -> list[Path]:
    if not 1 <= leads <= 18:
        raise ValueError("Pilot supports 1..18 short-range leads")
    paths = [folder / config.filename(lead) for lead in range(1, leads + 1)]
    absent = [str(p) for p in paths if not p.is_file()]
    if absent:
        raise FileNotFoundError("Missing local source NetCDF: " + ", ".join(absent))
    return paths


def audit_source_files(paths: list[Path], config):
    """Validate source IDs, exact encoding bits, model version and each UTC lead."""
    import xarray as xr
    from streamflow_getter.nwm_bulk_contract import (
        inspect_native_channel_dataset, validate_same_cycle,
    )
    from streamflow_getter.operational_versions import resolve_operational_nwm_version

    contracts = []
    first_ids = None
    expected_version = resolve_operational_nwm_version(config)
    if expected_version is None:
        raise ValueError("NWM version unknown for requested initialization")

    for lead, path in enumerate(paths, 1):
        with xr.open_dataset(
            path, engine="h5netcdf", decode_cf=False, mask_and_scale=False,
        ) as ds:
            contract = inspect_native_channel_dataset(ds)
            if contract.nwm_version.removeprefix("v") != expected_version:
                raise ValueError(f"NWM version differs from registry for f{lead:03d}")
            if ds.attrs.get("model_configuration") != config.product:
                raise ValueError(f"Wrong model configuration for f{lead:03d}")
            if ds.attrs.get("model_output_type") != "channel_rt":
                raise ValueError(f"Wrong NWM channel family for f{lead:03d}")
            epoch = np.datetime64("1970-01-01T00:00:00", "m")
            valid = epoch + np.timedelta64(contract.valid_minutes, "m")
            reference = epoch + np.timedelta64(contract.reference_minutes, "m")
            config.validate_timestamps(lead, valid, reference)
            contracts.append(contract)
            if first_ids is None:
                first_ids = np.asarray(ds["feature_id"].values, dtype=np.int64).copy()

    validate_same_cycle(contracts, list(range(1, len(paths) + 1)))
    return first_ids, contracts


@contextmanager
def open_native_flow_vectors(paths: list[Path], *, cache_mib: int | None = None):
    """Open local native vectors with optional per-file HDF5 raw chunk cache."""
    import h5py
    if cache_mib is not None and (
        isinstance(cache_mib, bool) or not isinstance(cache_mib, int) or cache_mib < 1
    ):
        raise ValueError("cache_mib must be a positive integer or None")
    options = {} if cache_mib is None else {"rdcc_nbytes": cache_mib * 1048576}
    with ExitStack() as stack:
        handles = [stack.enter_context(h5py.File(path, "r", **options)) for path in paths]
        datasets = [handle["streamflow"] for handle in handles]
        for vector in datasets:
            if vector.ndim != 1 or vector.dtype != np.dtype("int32"):
                raise ValueError("Native streamflow must be one-dimensional int32")
        sizes = {int(vector.shape[0]) for vector in datasets}
        if len(sizes) != 1:
            raise ValueError("Inconsistent native streamflow vector length")
        yield datasets


def native_stripes(datasets, rows: int, block_rows: int):
    """Bounded native (reach, lead) int32 blocks, no national matrix in memory."""
    if isinstance(block_rows, bool) or not isinstance(block_rows, int) or block_rows < 1:
        raise ValueError("block_rows must be a positive integer")
    if not datasets:
        raise ValueError("No streamflow datasets")
    if any(ds.shape[0] != rows for ds in datasets):
        raise ValueError("Source feature count mismatch")
    for begin in range(0, rows, block_rows):
        end = min(rows, begin + block_rows)
        buffer = np.empty((end - begin, len(datasets)), dtype=np.int32)
        for j, vector in enumerate(datasets):
            buffer[:, j] = vector[begin:end]
        yield begin, end, buffer


def open_writer(folder: Path, mode: str, shape: tuple[int, int], chunk_rows: int, missing: int):
    if mode == "memmap":
        return np.lib.format.open_memmap(
            folder / "raw_flow.npy", mode="w+", dtype="int32", shape=shape,
        )
    if mode in ("zarr-zstd", "zarr-lz4"):
        import zarr
        codec = zarr.codecs.BloscCodec(
            cname="zstd" if mode == "zarr-zstd" else "lz4",
            clevel=3 if mode == "zarr-zstd" else 1,
            shuffle="shuffle",
        )
        return zarr.create_array(
            store=str(folder / "raw_flow.zarr"),
            shape=shape,
            chunks=(min(chunk_rows, shape[0]), shape[1]),
            dtype="int32",
            fill_value=missing,
            compressors=codec,
            zarr_format=3,
        )
    raise ValueError(f"Unsupported candidate format: {mode}")


def open_reader(folder: Path, mode: str):
    if mode == "memmap":
        return np.load(folder / "raw_flow.npy", mmap_mode="r", allow_pickle=False)
    if mode in ("zarr-zstd", "zarr-lz4"):
        import zarr
        return zarr.open_array(str(folder / "raw_flow.zarr"), mode="r")
    raise ValueError(f"Unsupported candidate format: {mode}")


def directory_totals(root: Path) -> tuple[int, int]:
    regular_files = [p for p in root.rglob("*") if p.is_file()]
    return sum(p.stat().st_size for p in regular_files), len(regular_files)


def peak_rss_mib() -> float:
    reported = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return reported / 1048576 if sys.platform == "darwin" else reported / 1024


def ingest_candidate(
    paths: list[Path], folder: Path, mode: str, ids: np.ndarray, contract,
    block_rows: int, chunk_rows: int, hdf5_cache_mib: int | None = None,
) -> dict:
    """Create one disposable experiment store and verify every raw value."""
    if folder.exists():
        raise FileExistsError(f"Refusing to overwrite existing experiment: {folder}")
    folder.mkdir(parents=True, exist_ok=False)
    np.save(folder / "feature_ids.npy", ids, allow_pickle=False)
    shape = (int(ids.size), len(paths))
    digest_written = hashlib.sha256()
    missing = contract.missing_value
    total_missing = total_zeros = 0

    start = time.perf_counter()
    writer = open_writer(folder, mode, shape, chunk_rows, missing)
    with open_native_flow_vectors(paths, cache_mib=hdf5_cache_mib) as vectors:
        for begin, end, block in native_stripes(vectors, shape[0], block_rows):
            writer[begin:end, :] = block
            digest_written.update(block.tobytes(order="C"))
            total_missing += int(np.count_nonzero(block == missing))
            total_zeros += int(np.count_nonzero(block == 0))
    if isinstance(writer, np.memmap):
        writer.flush()
    del writer
    ingest_seconds = time.perf_counter() - start

    verify_start = time.perf_counter()
    reader = open_reader(folder, mode)
    if tuple(reader.shape) != shape or np.dtype(reader.dtype) != np.dtype("int32"):
        raise ValueError("Stored array shape or dtype differs from native")
    np.testing.assert_array_equal(
        np.load(folder / "feature_ids.npy", allow_pickle=False), ids, strict=True,
    )
    read_digest = hashlib.sha256()
    with open_native_flow_vectors(paths, cache_mib=hdf5_cache_mib) as vectors:
        for begin, end, expected in native_stripes(vectors, shape[0], block_rows):
            actual = np.asarray(reader[begin:end, :])
            np.testing.assert_array_equal(actual, expected, strict=True)
            read_digest.update(actual.tobytes(order="C"))
    del reader
    if read_digest.hexdigest() != digest_written.hexdigest():
        raise ValueError("Full-array stored SHA-256 differs from native ingest")
    verify_seconds = time.perf_counter() - verify_start

    metadata = {
        "experiment": "G3/E2-E3 local research pilot",
        "source_files": [str(p) for p in paths],
        "source_sizes": [p.stat().st_size for p in paths],
        "shape_reach_time": list(shape),
        "native_int32_sha256_C_reach_time": read_digest.hexdigest(),
        "contract": asdict(contract),
        "all_leads_match_contract": True,
        "valid_zero_count": total_zeros,
        "missing_fill_count": total_missing,
        "mode": mode,
        "chunk_rows": chunk_rows if mode != "memmap" else None,
        "hdf5_cache_mib": hdf5_cache_mib,
        "verified": True,
    }
    manifest = folder / "manifest.json"
    manifest.write_text(json.dumps(metadata, indent=2) + "\n")
    (folder / "_SUCCESS").write_text("Local raw int32 parity verified\n")
    stored_bytes, object_count = directory_totals(folder)
    return {
        "ingest_seconds": ingest_seconds,
        "verify_seconds": verify_seconds,
        "stored_bytes": stored_bytes,
        "object_count": object_count,
        "raw_hash": read_digest.hexdigest(),
        "missing": total_missing,
        "zeros": total_zeros,
        "peak_rss_mib": peak_rss_mib(),
    }


def worker(args) -> int:
    from streamflow_getter.operational_nwm import ForecastConfig

    repo = Path(__file__).resolve().parents[1]
    config = ForecastConfig(date="2026-04-19", cycle=0, product="short_range")
    paths = source_files(args.source_dir, config, args.leads)
    ids, contracts = audit_source_files(paths, config)
    target = args.run_dir / args.worker_mode
    started = time.perf_counter()
    outcome = ingest_candidate(
        paths, target, args.worker_mode, ids, contracts[0],
        args.block_rows, args.chunk_rows,
        hdf5_cache_mib=args.hdf5_cache_mib or None,
    )
    elapsed = time.perf_counter() - started
    git_sha = subprocess.check_output(
        ["git", "rev-parse", "--short", "HEAD"], cwd=repo, text=True,
    ).strip()
    row = {
        "experiment_id": "E2_E3", "run_id": args.run_dir.name,
        "method": args.worker_mode, "source_uri": "local:nwm.20260419/t00z/short_range",
        "source_etag_or_generation": "not_rechecked_in_local_pilot",
        "product": config.product, "domain": config.domain,
        "forecast_init_utc": "2026-04-19T00:00:00Z",
        "lead_start": 1, "lead_end": len(paths), "reach_count": len(ids),
        "row_or_value_count": len(ids) * len(paths),
        "input_bytes": sum(p.stat().st_size for p in paths),
        "transferred_response_bytes": 0,
        "stored_bytes": outcome["stored_bytes"], "object_count": outcome["object_count"],
        "duration_seconds": round(outcome["ingest_seconds"], 6),
        "verify_seconds": round(outcome["verify_seconds"], 6),
        "peak_rss_mib": round(outcome["peak_rss_mib"], 2),
        "cache_state": "local; OS cache not controlled",
        "worker_count": 1,
        "compression": "none" if args.worker_mode == "memmap" else args.worker_mode,
        "chunk_shape": "memory-mapped array" if args.worker_mode == "memmap" else f"({args.chunk_rows}, {len(paths)})",
        "data_equal": True,
        "hdf5_cache_mib": args.hdf5_cache_mib or "source-default",
        "notes": f"Full raw parity; complete marker; end-to-end process {elapsed:.3f}s; zero={outcome['zeros']} fill={outcome['missing']}",
        "git_sha": git_sha,
        "software_versions": (
            f"python={sys.version.split()[0]};numpy={np.__version__};"
            f"h5py={package_version('h5py')};"
            + (f"zarr={package_version('zarr')}" if args.worker_mode != "memmap" else "zarr=not_used")
        ),
        "status": "PASS",
    }
    print(json.dumps(row, sort_keys=True))
    return 0


def run_driver(args) -> int:
    if args.trials < 1:
        raise ValueError("trials must be >=1")
    if args.hdf5_cache_mib < 0:
        raise ValueError("hdf5_cache_mib must be 0 (default) or positive")
    if args.block_rows <= 0 or args.chunk_rows <= 0:
        raise ValueError("block_rows and chunk_rows must be positive")
    names = [p.strip() for p in args.formats.split(",") if p.strip()]
    if not names or len(set(names)) != len(names) or any(p not in MODES for p in names):
        raise ValueError(f"Invalid formats; choose from {MODES}")
    run_root = args.workspace / "data/nwm_bulk/experiments"
    results_root = args.workspace / "results/nwm_bulk_benchmarks/G3"
    results_root.mkdir(parents=True, exist_ok=True)
    rows = []
    print("=== G3 LOCAL-ONLY NWM STORAGE PILOT ===", flush=True)
    print("Source directory:", args.source_dir, flush=True)
    print("Formats:", names, "trials each:", args.trials, flush=True)
    for trial in range(args.trials):
        order = names if trial % 2 == 0 else list(reversed(names))
        for mode in order:
            run_id = datetime.now(UTC).strftime("G3_%Y%m%dT%H%M%S%fZ_") + uuid.uuid4().hex[:8]
            run_dir = run_root / run_id
            cmd = [
                sys.executable, str(Path(__file__).resolve()),
                "--workspace", str(args.workspace),
                "--source-dir", str(args.source_dir),
                "--leads", str(args.leads),
                "--block-rows", str(args.block_rows),
                "--chunk-rows", str(args.chunk_rows),
                "--hdf5-cache-mib", str(args.hdf5_cache_mib),
                "--run-dir", str(run_dir),
                "--worker-mode", mode,
            ]
            # Each format starts in a fresh Python process for comparable RSS.
            process = subprocess.run(cmd, text=True, capture_output=True, check=False)
            if process.returncode:
                print(process.stdout, file=sys.stderr)
                print(process.stderr, file=sys.stderr)
                raise RuntimeError(f"G3 {mode} failed; partial directory: {run_dir}")
            row = json.loads(process.stdout.strip().splitlines()[-1])
            rows.append(row)
            print(
                f"trial={trial+1} mode={mode} status={row['status']} "
                f"write={row['duration_seconds']}s verify={row['verify_seconds']}s "
                f"size={row['stored_bytes']/1048576:.2f} MiB "
                f"objects={row['object_count']} RSS={row['peak_rss_mib']} MiB "
                f"source-cache={row['hdf5_cache_mib']}",
                flush=True,
            )
            # Append each completed trial immediately so interruption leaves evidence.
            csv_path = results_root / f"{args.session_id}.csv"
            with csv_path.open("w", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
                writer.writeheader()
                writer.writerows(rows)
    print("CSV:", csv_path)
    print("G3_E2_E3_LOCAL_PARITY=PASS")
    print("NOTE: One-time process/OS cache effects and Zarr chunk selection are not controlled winners.")
    return 0


def build_args():
    repo = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=Path("/Users/gonzalo/streamflow_getter_workspace"))
    parser.add_argument("--source-dir", type=Path, default=repo / "benchmarks/data")
    parser.add_argument("--leads", type=int, default=18)
    parser.add_argument("--formats", type=str, default="memmap,zarr-zstd,zarr-lz4")
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--block-rows", type=int, default=16384)
    parser.add_argument("--chunk-rows", type=int, default=4096)
    parser.add_argument("--hdf5-cache-mib", type=int, default=0, help="Per-source-file HDF5 chunk cache; 0 preserves existing default")
    parser.add_argument("--worker-mode", choices=MODES, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--run-dir", type=Path, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.workspace = args.workspace.expanduser().resolve()
    args.source_dir = args.source_dir.expanduser().resolve()
    if args.worker_mode and not args.run_dir:
        parser.error("worker requires --run-dir")
    args.session_id = datetime.now(UTC).strftime("G3_E2_E3_%Y%m%dT%H%M%S%fZ")
    return args


if __name__ == "__main__":
    cli = build_args()
    raise SystemExit(worker(cli) if cli.worker_mode else run_driver(cli))
