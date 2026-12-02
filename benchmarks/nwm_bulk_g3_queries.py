"""G3 E4-E6 read-only NWM national storage query benchmark.

Requires verified output stores from benchmarks/nwm_bulk_g3_local.py.
Reports actual raw-int32 query parity, per-query elapsed time, and high-water RSS.
One process per method/repeat, with equal deterministic positions, no writes to stores.
OS filesystem caches are not controlled; query performance is exploratory.
"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, UTC
import hashlib
import json
from pathlib import Path
import resource
import subprocess
import sys
import time

import numpy as np

METHODS = ("memmap", "zarr-zstd", "zarr-lz4")
FIELDS = (
    "experiment_id", "run_id", "repetition", "method", "query", "reach_count",
    "lead_count", "query_bytes", "seconds", "raw_sha256", "parity",
    "peak_rss_mib", "store_path", "source_matrix_sha256", "git_sha",
    "cache_state", "status",
)


def select_stores(workspace: Path) -> dict[str, Path]:
    """Choose newest complete, verified experiment for each method."""
    root = workspace / "data/nwm_bulk/experiments"
    if not root.is_dir():
        raise FileNotFoundError(f"No G3 experiments directory: {root}")
    found = {}
    for method in METHODS:
        eligible = []
        for marker in root.glob(f"G3_*/{method}/_SUCCESS"):
            folder = marker.parent
            manifest_path = folder / "manifest.json"
            if not manifest_path.is_file():
                continue
            try:
                payload = json.loads(manifest_path.read_text())
            except (OSError, ValueError):
                continue
            if (payload.get("verified") is True
                    and payload.get("mode") == method
                    and payload.get("all_leads_match_contract") is True):
                eligible.append((marker.stat().st_mtime_ns, folder))
        if not eligible:
            raise FileNotFoundError(f"No validated store for {method} in {root}")
        found[method] = max(eligible, key=lambda row: row[0])[1]
    return found


def verify_store_catalog(stores: dict[str, Path]) -> dict:
    """Check matching scientific matrix identity and source metadata before queries."""
    matrices = []
    hashes = []
    reference_ids = None
    for method, folder in stores.items():
        meta = json.loads((folder / "manifest.json").read_text())
        if meta.get("mode") != method or meta.get("verified") is not True:
            raise ValueError(f"Invalid validated store: {folder}")
        ids = np.load(folder / "feature_ids.npy", allow_pickle=False, mmap_mode="r")
        matrix_shape = tuple(meta["shape_reach_time"])
        if ids.dtype != np.dtype("int64") or ids.ndim != 1 or len(ids) != matrix_shape[0]:
            raise ValueError(f"Mismatched feature_ids: {folder}")
        if reference_ids is None:
            reference_ids = np.asarray(ids).copy()
        elif not np.array_equal(ids, reference_ids):
            raise ValueError("Selected stores do not have identical ordered feature IDs")
        expected_hash = meta["contract"]["ordered_feature_sha256"]
        normalized = np.asarray(ids).astype("<i8", copy=False)
        actual_hash = hashlib.sha256(normalized.tobytes(order="C")).hexdigest()
        if actual_hash != expected_hash:
            raise ValueError(f"Invalid feature ID digest: {folder}")
        matrices.append(matrix_shape)
        hashes.append(meta["native_int32_sha256_C_reach_time"])
    if len(set(matrices)) != 1 or len(set(hashes)) != 1:
        raise ValueError("G3 stores have different shapes or raw matrix fingerprints")
    del reference_ids
    return {"shape": matrices[0], "sha256": hashes[0]}


def inspect_source_hdf5(source_dir: Path, limit: int = 3) -> list[dict]:
    """Display underlying source HDF5 read chunk/filter configuration."""
    import h5py

    sources = sorted(source_dir.glob("nwm.t00z.short_range.channel_rt.f*.conus.nc"))
    if not sources:
        raise FileNotFoundError(f"No source NetCDF leads in {source_dir}")
    picks = [sources[0], sources[len(sources) // 2], sources[-1]]
    details = []
    for path in picks[:limit]:
        with h5py.File(path, "r") as f:
            vector = f["streamflow"]
            cache = vector.id.get_access_plist().get_chunk_cache()
            record = {
                "filename": path.name,
                "shape": list(vector.shape),
                "chunks": list(vector.chunks) if vector.chunks else None,
                "compression": vector.compression,
                "shuffle": bool(vector.shuffle),
                "hdf5_chunk_cache_bytes": int(cache[1]),
                "compressed_dataset_bytes": int(vector.id.get_storage_size()),
            }
            details.append(record)
    return details


def open_store(folder: Path, mode: str):
    if mode == "memmap":
        return np.load(folder / "raw_flow.npy", mmap_mode="r", allow_pickle=False)
    if mode in {"zarr-zstd", "zarr-lz4"}:
        import zarr
        return zarr.open_array(str(folder / "raw_flow.zarr"), mode="r")
    raise ValueError(f"Unsupported format: {mode}")


def query_values(reader, mode: str, rows: np.ndarray | None, lead: int | None):
    """Return an owned array to force memmap IO, preserving row selection order."""
    if rows is None:
        if lead is None:
            raise ValueError("A lead must be specified for snapshot queries")
        return np.array(reader[:, int(lead)], dtype=np.int32, copy=True)
    if lead is not None:
        raise ValueError("Lead is only used for snapshot queries")
    if len(rows) == 1:
        return np.array(reader[int(rows[0]), :], dtype=np.int32, copy=True)
    if mode == "memmap":
        return np.array(reader[rows, :], dtype=np.int32, copy=True)
    return np.array(reader.oindex[rows, :], dtype=np.int32, copy=True)


def positions_for_size(n: int, max_rows: int, seed: int) -> np.ndarray:
    if n <= 0 or n > max_rows:
        raise ValueError(f"Query size {n} is invalid for {max_rows} reaches")
    rng = np.random.default_rng(seed + n)
    return rng.choice(max_rows, size=n, replace=False).astype(np.int64)


def peak_rss_mib() -> float:
    maximum = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return maximum / 1048576 if sys.platform == "darwin" else maximum / 1024


def run_worker(args) -> int:
    folder = Path(args.store)
    manifest = json.loads((folder / "manifest.json").read_text())
    if not (folder / "_SUCCESS").is_file() or not manifest.get("verified"):
        raise ValueError("Incomplete or unverified store: refusing query benchmark")
    reader = open_store(folder, args.mode)
    reference = np.load(Path(args.baseline) / "raw_flow.npy", mmap_mode="r", allow_pickle=False)
    shape = tuple(manifest["shape_reach_time"])
    if tuple(reader.shape) != shape or tuple(reference.shape) != shape:
        raise ValueError("Reader shape mismatch")
    if np.dtype(reader.dtype) != np.dtype("int32"):
        raise ValueError("Reader dtype mismatch")
    if manifest["native_int32_sha256_C_reach_time"] != args.matrix_sha256:
        raise ValueError("Source matrix digest mismatch")

    results = []
    for size in args.query_sizes:
        rows = positions_for_size(size, shape[0], args.seed)
        start = time.perf_counter()
        observed = query_values(reader, args.mode, rows, None)
        duration = time.perf_counter() - start
        expected = query_values(reference, "memmap", rows, None)
        np.testing.assert_array_equal(observed, expected, strict=True)
        if tuple(observed.shape) != ((shape[1],) if size == 1 else (size, shape[1])):
            raise ValueError("Unexpected query output shape")
        results.append((f"reach_batch_{size}", size, observed, duration))
    if args.snapshot:
        lead = args.snapshot_lead
        if lead < 0 or lead >= shape[1]:
            raise ValueError("Snapshot lead index outside stored matrix")
        start = time.perf_counter()
        observed = query_values(reader, args.mode, None, lead)
        duration = time.perf_counter() - start
        expected = query_values(reference, "memmap", None, lead)
        np.testing.assert_array_equal(observed, expected, strict=True)
        results.append((f"snapshot_lead_{lead + 1:03d}", shape[0], observed, duration))

    repo = Path(__file__).resolve().parents[1]
    git_sha = subprocess.check_output(
        ["git", "rev-parse", "--short", "HEAD"], cwd=repo, text=True,
    ).strip()
    peak = peak_rss_mib()
    for name, count, output, duration in results:
        row = {
            "experiment_id": "E4_E5_E6", "run_id": args.session,
            "repetition": args.repetition, "method": args.mode,
            "query": name, "reach_count": count, "lead_count": shape[1],
            "query_bytes": int(output.nbytes), "seconds": round(duration, 8),
            "raw_sha256": hashlib.sha256(output.tobytes(order="C")).hexdigest(),
            "parity": True, "peak_rss_mib": round(peak, 2),
            "store_path": str(folder), "source_matrix_sha256": args.matrix_sha256,
            "git_sha": git_sha, "cache_state": "unknown OS cache; independent worker",
            "status": "PASS",
        }
        print(json.dumps(row, sort_keys=True), flush=True)
    return 0


def run_driver(args) -> int:
    if args.repeats < 1 or len(args.query_sizes) == 0:
        raise ValueError("At least one repeat and one query size required")
    if any(v <= 0 for v in args.query_sizes) or len(set(args.query_sizes)) != len(args.query_sizes):
        raise ValueError("Invalid or repeated query size")
    stores = select_stores(args.workspace)
    identity = verify_store_catalog(stores)
    for n in args.query_sizes:
        if n > identity["shape"][0]:
            raise ValueError(f"Query size {n} exceeds total reach count")
    print("=== G3 E4/E5/E6 VERIFIED LOCAL STORE QUERY BENCHMARK ===", flush=True)
    print("Shape (reach, lead):", identity["shape"], flush=True)
    print("Raw matrix SHA256:", identity["sha256"], flush=True)
    for method, folder in stores.items():
        print(f"Selected {method}: {folder}", flush=True)
    print("=== NATIVE HDF5 SOURCE METADATA ===", flush=True)
    for detail in inspect_source_hdf5(args.source_dir):
        print(json.dumps(detail, sort_keys=True), flush=True)

    results_dir = args.workspace / "results/nwm_bulk_benchmarks/G3"
    results_dir.mkdir(parents=True, exist_ok=True)
    csv_path = results_dir / f"{args.session}.csv"
    rows = []
    for rep in range(1, args.repeats + 1):
        order = METHODS if rep % 2 == 1 else tuple(reversed(METHODS))
        for mode in order:
            cmd = [
                sys.executable, str(Path(__file__).resolve()), "--worker", "--mode", mode,
                "--store", str(stores[mode]), "--baseline", str(stores["memmap"]),
                "--matrix-sha256", identity["sha256"], "--session", args.session,
                "--repetition", str(rep), "--seed", str(args.seed),
                "--sizes", ",".join(str(v) for v in args.query_sizes),
                "--snapshot-lead", str(args.snapshot_lead),
            ]
            if args.snapshot:
                cmd.append("--snapshot")
            proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
            if proc.returncode:
                print(proc.stdout, file=sys.stderr)
                print(proc.stderr, file=sys.stderr)
                raise RuntimeError(f"Query worker failed: {mode} repeat {rep}")
            worker_rows = [json.loads(line) for line in proc.stdout.splitlines() if line.startswith("{")]
            if len(worker_rows) != len(args.query_sizes) + int(args.snapshot):
                raise RuntimeError("Unexpected benchmark record count")
            rows.extend(worker_rows)
            with csv_path.open("w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=FIELDS)
                writer.writeheader()
                writer.writerows(rows)
            short = ", ".join(f"{r['query']}={r['seconds']:.5f}s" for r in worker_rows)
            print(f"repeat={rep} {mode} {short}", flush=True)
    print("CSV:", csv_path, flush=True)
    print("E4_E5_E6_QUERY_PARITY=PASS", flush=True)
    print("NOTE: Exploratory benchmark only; OS caches and run-order effects are uncontrolled.", flush=True)
    return 0


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=Path("/Users/gonzalo/streamflow_getter_workspace"))
    parser.add_argument("--source-dir", type=Path, default=Path("/Users/gonzalo/Documents/streamflow_getter/benchmarks/data"))
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--sizes", type=str, default="1,10,1000")
    parser.add_argument("--seed", type=int, default=20261201)
    parser.add_argument("--snapshot", action="store_true")
    parser.add_argument("--snapshot-lead", type=int, default=0, help="zero-based column, default f001")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--mode", choices=METHODS, help=argparse.SUPPRESS)
    parser.add_argument("--store", help=argparse.SUPPRESS)
    parser.add_argument("--baseline", help=argparse.SUPPRESS)
    parser.add_argument("--matrix-sha256", help=argparse.SUPPRESS)
    parser.add_argument("--session", help=argparse.SUPPRESS)
    parser.add_argument("--repetition", type=int, default=1, help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.workspace = args.workspace.expanduser().resolve()
    args.source_dir = args.source_dir.expanduser().resolve()
    try:
        args.query_sizes = tuple(int(v.strip()) for v in args.sizes.split(",") if v.strip())
    except ValueError as exc:
        parser.error(f"--sizes must be positive integers: {exc}")
    if not args.worker:
        args.session = datetime.now(UTC).strftime("G3_E4_E5_E6_%Y%m%dT%H%M%S%fZ")
    elif not all((args.mode, args.store, args.baseline, args.matrix_sha256, args.session)):
        parser.error("Worker requires mode, store, baseline, digest and session")
    return args


if __name__ == "__main__":
    args = parse_args()
    raise SystemExit(run_worker(args) if args.worker else run_driver(args))
