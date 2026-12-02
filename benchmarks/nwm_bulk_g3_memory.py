"""G3 research diagnostic: isolate the source-reader contribution to peak RSS.

Read-only on original 2026-04-19 NWM NetCDFs; no new national stores.
Each strategy runs in a fresh Python process. Same per-lead raw integer
SHA-256s are required before claiming a successful comparison.

This does not measure the production writer's RSS: no Zarr or memmap writes
are performed. OS page-cache conditions remain uncontrolled.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import csv
from datetime import UTC, datetime
import gc
import hashlib
import json
import os
from pathlib import Path
import resource
import statistics
import subprocess
import sys
import time

import numpy as np

METHODS = ("parallel-stripes", "sequential-vectors")
FIELDS = (
    "experiment_id", "session_id", "repetition", "method", "lead_count",
    "reach_count", "block_rows", "hdf5_cache_mib", "source_bytes",
    "raw_discharge_bytes", "seconds", "peak_rss_mib", "peak_checkpoint_mib",
    "checkpoints_json", "missing_count", "valid_zero_count", "per_lead_sha256_json",
    "source_files_json", "git_sha", "cache_state", "status",
)


def validated_fill(variable) -> int:
    """Accept a scalar or length-one signed integer HDF5 fill attribute."""
    if "_FillValue" not in variable.attrs:
        raise ValueError("Missing _FillValue")
    attr = np.asarray(variable.attrs["_FillValue"])
    if attr.size != 1 or attr.dtype.kind not in "iu":
        raise ValueError("_FillValue must be exactly one integer")
    return int(attr.reshape(-1)[0])


def checked_vector(handle, expected_rows: int | None = None):
    if "streamflow" not in handle:
        raise ValueError("Missing streamflow")
    variable = handle["streamflow"]
    if variable.ndim != 1 or variable.dtype != np.dtype("int32"):
        raise ValueError("streamflow must be 1D int32")
    if expected_rows is not None and variable.shape[0] != expected_rows:
        raise ValueError("Inconsistent reach count")
    fill = validated_fill(variable)
    return variable, fill


def current_rss_mib() -> float:
    """Sample this process on macOS (and many POSIX systems); return NaN if unavailable."""
    try:
        output = subprocess.check_output(
            ["ps", "-o", "rss=", "-p", str(os.getpid())],
            text=True, stderr=subprocess.DEVNULL, timeout=5,
        ).strip()
        return float(output) / 1024  # ps reports resident KiB
    except (OSError, ValueError, subprocess.SubprocessError):
        return float("nan")


def process_peak_rss_mib() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1048576 if sys.platform == "darwin" else 1024)


def compare_order(repetition: int) -> tuple[str, str]:
    if isinstance(repetition, bool) or repetition < 1:
        raise ValueError("repetition must be positive")
    return METHODS if repetition % 2 else METHODS[::-1]


def scan_paths(
    paths: list[Path], method: str, *, block_rows: int = 16384,
    cache_mib: int = 16, sample=current_rss_mib,
) -> dict:
    """Compare source-only memory strategies with exact per-lead hashes.

    parallel-stripes replicates the writer's 18 simultaneously opened sources
    and reach-major read traversal. sequential-vectors reads one full native
    lead at a time: a memory lower-bound *concept*, not a drop-in writer.
    """
    import h5py

    if method not in METHODS:
        raise ValueError("Unsupported method")
    if not paths:
        raise ValueError("At least one source file is required")
    if isinstance(block_rows, bool) or not isinstance(block_rows, int) or block_rows < 1:
        raise ValueError("block_rows must be a positive integer")
    if isinstance(cache_mib, bool) or not isinstance(cache_mib, int) or cache_mib < 1:
        raise ValueError("cache_mib must be a positive integer")

    moments: dict[str, float] = {}

    def checkpoint(name: str):
        moments[name] = round(float(sample()), 3)

    hashes = [hashlib.sha256() for _ in paths]
    missing = 0
    zeros = 0
    raw_bytes = 0
    row_count = None
    expected_fill = None
    started = time.perf_counter()
    checkpoint("before_open")

    if method == "parallel-stripes":
        with ExitStack() as stack:
            handles = [stack.enter_context(h5py.File(
                path, "r", rdcc_nbytes=cache_mib * 1048576
            )) for path in paths]
            vectors = []
            for handle in handles:
                vector, fill = checked_vector(handle, row_count)
                if row_count is None:
                    row_count = int(vector.shape[0])
                    expected_fill = fill
                elif expected_fill != fill:
                    raise ValueError("Inconsistent fill values")
                vectors.append(vector)
            checkpoint("all_handles_open")
            for begin in range(0, row_count, block_rows):
                end = min(begin + block_rows, row_count)
                # This is the same bounded reach-major block shape used by G3.
                block = np.empty((end - begin, len(vectors)), dtype=np.int32)
                for col, vector in enumerate(vectors):
                    block[:, col] = vector[begin:end]
                    hashes[col].update(block[:, col].tobytes(order="C"))
                missing += int(np.count_nonzero(block == expected_fill))
                zeros += int(np.count_nonzero(block == 0))
                raw_bytes += block.nbytes
                if begin == 0:
                    checkpoint("first_stripe_read")
            checkpoint("last_stripe_read")
        checkpoint("handles_closed")
    else:
        for position, path in enumerate(paths):
            with h5py.File(path, "r") as handle:
                vector, fill = checked_vector(handle, row_count)
                if row_count is None:
                    row_count = int(vector.shape[0])
                    expected_fill = fill
                elif expected_fill != fill:
                    raise ValueError("Inconsistent fill values")
                values = np.asarray(vector[:], dtype=np.int32)
                hashes[position].update(values.tobytes(order="C"))
                missing += int(np.count_nonzero(values == expected_fill))
                zeros += int(np.count_nonzero(values == 0))
                raw_bytes += values.nbytes
                if position == 0:
                    checkpoint("first_full_vector_read")
            del values
        checkpoint("all_vectors_read_and_closed")

    return {
        "lead_count": len(paths), "reach_count": row_count,
        "source_bytes": sum(p.stat().st_size for p in paths),
        "raw_discharge_bytes": raw_bytes,
        "seconds": round(time.perf_counter() - started, 6),
        "peak_rss_mib": round(process_peak_rss_mib(), 3),
        "peak_checkpoint_mib": max((v for v in moments.values() if np.isfinite(v)), default=None),
        "checkpoints_json": json.dumps(moments, sort_keys=True),
        "missing_count": missing, "valid_zero_count": zeros,
        "per_lead_sha256_json": json.dumps([h.hexdigest() for h in hashes]),
    }


def source_paths(source_dir: Path, lead_count: int) -> list[Path]:
    from streamflow_getter.operational_nwm import ForecastConfig
    if isinstance(lead_count, bool) or not isinstance(lead_count, int) or not 1 <= lead_count <= 18:
        raise ValueError("leads must be in 1..18")
    config = ForecastConfig(date="2026-04-19", cycle=0, product="short_range", domain="conus")
    paths = [source_dir / config.filename(lead) for lead in range(1, lead_count + 1)]
    missing = [str(path) for path in paths if not path.is_file()]
    if missing:
        raise FileNotFoundError("Missing local NWM sources: " + ", ".join(missing))
    return paths


def worker(args) -> int:
    from streamflow_getter.operational_nwm import ForecastConfig
    from nwm_bulk_g3_local import audit_source_files
    config = ForecastConfig(date="2026-04-19", cycle=0, product="short_range", domain="conus")
    paths = source_paths(args.source_dir, args.leads)
    # Same source identity/UTC/encoding audit used by the verified G3 pilot.
    ids, contracts = audit_source_files(paths, config)
    del ids, contracts
    gc.collect()
    result = scan_paths(paths, args.mode, block_rows=args.block_rows, cache_mib=args.cache_mib)
    if args.leads == 18:
        if result["missing_count"] != 1208772 or result["valid_zero_count"] != 22902295:
            raise ValueError("Full-cycle fill/zero counts differ from verified E0 baseline")
    repo = Path(__file__).resolve().parents[1]
    git_sha = subprocess.check_output(
        ["git", "rev-parse", "--short", "HEAD"], cwd=repo, text=True
    ).strip()
    result.update({
        "experiment_id": "G3_SOURCE_MEMORY", "session_id": args.session,
        "repetition": args.repetition, "method": args.mode,
        "block_rows": args.block_rows, "hdf5_cache_mib": args.cache_mib,
        "source_files_json": json.dumps([str(path) for path in paths]),
        "git_sha": git_sha, "cache_state": "local OS cache uncontrolled",
        "status": "PASS",
    })
    print(json.dumps(result, sort_keys=True), flush=True)
    return 0


def run_driver(args) -> int:
    if args.trials < 1:
        raise ValueError("trials must be positive")
    results_dir = args.workspace / "results/nwm_bulk_benchmarks/G3"
    results_dir.mkdir(parents=True, exist_ok=True)
    csv_path = results_dir / f"{args.session}.csv"
    all_rows = []
    print("=== G3 SOURCE MEMORY DIAGNOSTIC (NO WRITES TO SOURCE/STORES) ===", flush=True)
    print("Local files:", args.leads, "repeats:", args.trials, flush=True)
    for repetition in range(1, args.trials + 1):
        for mode in compare_order(repetition):
            cmd = [
                sys.executable, str(Path(__file__).resolve()),
                "--worker", "--mode", mode, "--source-dir", str(args.source_dir),
                "--workspace", str(args.workspace), "--leads", str(args.leads),
                "--block-rows", str(args.block_rows), "--cache-mib", str(args.cache_mib),
                "--repetition", str(repetition), "--session", args.session,
            ]
            trial = subprocess.run(cmd, text=True, capture_output=True, check=False)
            if trial.returncode:
                print(trial.stdout, file=sys.stderr)
                print(trial.stderr, file=sys.stderr)
                raise RuntimeError(f"Memory diagnostic failed: {mode} repeat {repetition}")
            row = json.loads(trial.stdout.strip().splitlines()[-1])
            if row["status"] != "PASS":
                raise RuntimeError("Worker did not pass")
            if all_rows and any(row[k] != all_rows[0][k] for k in (
                "lead_count", "reach_count", "raw_discharge_bytes", "missing_count",
                "valid_zero_count", "per_lead_sha256_json",
            )):
                raise RuntimeError("Scientific parity differs between memory read methods")
            all_rows.append(row)
            with csv_path.open("w", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=FIELDS)
                writer.writeheader()
                writer.writerows(all_rows)
            print(
                f"repeat={repetition} method={mode} "
                f"read={row['seconds']:.4f}s peak_RSS={row['peak_rss_mib']:.1f} MiB "
                f"checkpoint_peak={row['peak_checkpoint_mib']} MiB "
                f"missing={row['missing_count']:,} zeros={row['valid_zero_count']:,}",
                flush=True,
            )
    print("=== SOURCE-ONLY MEMORY MEDIANS ===")
    for mode in METHODS:
        rows = [row for row in all_rows if row["method"] == mode]
        print(
            f"{mode}: median_read={statistics.median(row['seconds'] for row in rows):.4f}s "
            f"median_peak_RSS={statistics.median(row['peak_rss_mib'] for row in rows):.1f} MiB"
        )
    print("CSV:", csv_path)
    print("G3_SOURCE_MEMORY_PARITY=PASS")
    print("NOTE: Source-only benchmark; no store writes or OS cold-cache guarantees.")
    return 0


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    repo = Path(__file__).resolve().parents[1]
    parser.add_argument("--source-dir", type=Path, default=repo / "benchmarks/data")
    parser.add_argument("--workspace", type=Path, default=Path.home() / "streamflow_getter_workspace")
    parser.add_argument("--leads", type=int, default=18)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--block-rows", type=int, default=16384)
    parser.add_argument("--cache-mib", type=int, default=16)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--mode", choices=METHODS, help=argparse.SUPPRESS)
    parser.add_argument("--session", help=argparse.SUPPRESS)
    parser.add_argument("--repetition", type=int, default=1, help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.source_dir = args.source_dir.expanduser().resolve()
    args.workspace = args.workspace.expanduser().resolve()
    if not 1 <= args.leads <= 18 or args.trials < 1 or args.block_rows < 1 or args.cache_mib < 1:
        parser.error("Require leads 1..18 and all numeric settings positive")
    if args.worker and (not args.mode or not args.session):
        parser.error("--worker requires --mode and --session")
    if not args.worker:
        args.session = datetime.now(UTC).strftime("G3_SOURCE_MEMORY_%Y%m%dT%H%M%S%fZ")
    return args


if __name__ == "__main__":
    args = parse_args()
    raise SystemExit(worker(args) if args.worker else run_driver(args))
