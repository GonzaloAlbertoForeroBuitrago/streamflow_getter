"""G3 E2 source-I/O diagnostic: HDF5 whole-chunk vs small-stripe reads.

Read-only. Each method/repeat runs in its own process. Uses the existing
verified local NWM short-range NetCDF files and writes CSV outside Git.
This is an exploratory source-I/O experiment, not a production downloader.
"""

from __future__ import annotations

import argparse
import csv
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import resource
import statistics
import subprocess
import sys
import time

import numpy as np

METHODS = ("striped-default", "striped-cached", "whole-vector")
FIELDS = (
    "experiment_id", "run_id", "repetition", "method", "file_count",
    "source_file_bytes", "raw_discharge_bytes", "reach_count",
    "read_seconds", "peak_rss_mib", "source_raw_sha256",
    "missing_count", "valid_zero_count", "hdf5_chunk_bytes",
    "observed_chunk_cache_bytes", "block_rows", "requested_cache_mib",
    "source_files", "git_sha", "cache_state", "status",
)


def paths_for_leads(folder: Path, config, lead_count: int) -> list[Path]:
    """Find exact filenames using the authoritative ForecastConfig."""
    if isinstance(lead_count, bool) or not isinstance(lead_count, int) or not 1 <= lead_count <= 18:
        raise ValueError("lead_count must be 1..18")
    paths = [folder / config.filename(i) for i in range(1, lead_count + 1)]
    missing = [str(path) for path in paths if not path.is_file()]
    if missing:
        raise FileNotFoundError("Local NWM file missing: " + ", ".join(missing))
    return paths


def scan_files(paths: list[Path], method: str, block_rows: int = 16384, cache_mib: int = 16) -> dict:
    """Measure sequential, exact raw-byte reads; never write to source files."""
    import h5py

    if method not in METHODS:
        raise ValueError("Unsupported method: " + method)
    if not paths:
        raise ValueError("At least one file is required")
    if isinstance(block_rows, bool) or not isinstance(block_rows, int) or block_rows <= 0:
        raise ValueError("block_rows must be a positive integer")
    if isinstance(cache_mib, bool) or not isinstance(cache_mib, int) or cache_mib <= 0:
        raise ValueError("cache_mib must be a positive integer")
    digest = hashlib.sha256()
    raw_bytes = missing_count = zero_count = 0
    first_count = None
    chunk_bytes = cache_bytes = None

    started = time.perf_counter()
    for path in paths:
        options = {"rdcc_nbytes": cache_mib * 1048576} if method == "striped-cached" else {}
        with h5py.File(path, "r", **options) as handle:
            if "streamflow" not in handle:
                raise ValueError(f"No streamflow variable in {path}")
            variable = handle["streamflow"]
            if variable.ndim != 1 or variable.dtype != np.dtype("int32"):
                raise ValueError(f"Expected one-dimensional int32 streamflow: {path}")
            if "_FillValue" not in variable.attrs:
                raise ValueError(f"Missing _FillValue in {path}")
            fill_values = np.asarray(variable.attrs["_FillValue"])
            if fill_values.size != 1 or fill_values.dtype.kind not in "iu":
                raise ValueError(
                    f"Expected exactly one integer _FillValue in {path}; "
                    f"got shape={fill_values.shape}, dtype={fill_values.dtype}"
                )
            fill = int(fill_values.reshape(-1)[0])
            reach_count = variable.shape[0]
            if first_count is None:
                first_count = reach_count
            elif reach_count != first_count:
                raise ValueError("Reach-count mismatch across source files")

            current_chunk_bytes = int(np.prod(variable.chunks) * variable.dtype.itemsize) if variable.chunks else 0
            current_cache_bytes = int(variable.id.get_access_plist().get_chunk_cache()[1])
            if chunk_bytes is None:
                chunk_bytes = current_chunk_bytes
                cache_bytes = current_cache_bytes

            if method == "whole-vector":
                pieces = (variable[:],)
            else:
                pieces = (
                    variable[start:min(start + block_rows, reach_count)]
                    for start in range(0, reach_count, block_rows)
                )
            for values in pieces:
                values = np.asarray(values)
                digest.update(values.tobytes(order="C"))
                raw_bytes += values.nbytes
                missing_count += int(np.count_nonzero(values == fill))
                zero_count += int(np.count_nonzero(values == 0))
    seconds = time.perf_counter() - started
    maximum = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak_mib = maximum / (1048576 if sys.platform == "darwin" else 1024)
    return {
        "file_count": len(paths), "source_file_bytes": sum(p.stat().st_size for p in paths),
        "raw_discharge_bytes": raw_bytes, "reach_count": first_count,
        "read_seconds": round(seconds, 6), "peak_rss_mib": round(peak_mib, 2),
        "source_raw_sha256": digest.hexdigest(), "missing_count": missing_count,
        "valid_zero_count": zero_count, "hdf5_chunk_bytes": chunk_bytes,
        "observed_chunk_cache_bytes": cache_bytes,
    }


def peak_ratio(median_a: float, median_b: float) -> float:
    """Positive speed ratio with a well-defined denominator."""
    if median_a <= 0 or median_b <= 0:
        raise ValueError("Medians must be positive")
    return median_a / median_b


def repo_revision(repo: Path) -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "--short", "HEAD"], cwd=repo, text=True
    ).strip()


def run_worker(args) -> int:
    from streamflow_getter.operational_nwm import ForecastConfig

    config = ForecastConfig(date="2026-04-19", cycle=0, product="short_range")
    paths = paths_for_leads(args.source_dir, config, args.leads)
    result = scan_files(paths, args.mode, args.block_rows, args.cache_mib)
    result.update({
        "experiment_id": "E2_SOURCE_IO", "run_id": args.session,
        "repetition": args.repetition, "method": args.mode,
        "block_rows": args.block_rows, "requested_cache_mib": args.cache_mib,
        "source_files": ";".join(path.name for path in paths),
        "git_sha": repo_revision(Path(__file__).resolve().parents[1]),
        "cache_state": "OS cache unknown; separate worker", "status": "PASS",
    })
    print(json.dumps(result, sort_keys=True), flush=True)
    return 0


def run_driver(args) -> int:
    if args.trials < 1:
        raise ValueError("trials must be positive")
    results = []
    results_dir = args.workspace / "results/nwm_bulk_benchmarks/G3"
    results_dir.mkdir(parents=True, exist_ok=True)
    csv_path = results_dir / f"{args.session}.csv"
    print("=== G3 E2 HDF5 SOURCE-READ DIAGNOSTIC ===", flush=True)
    print("Original data: unchanged; new stores: none", flush=True)
    print("Leads:", args.leads, "trials:", args.trials, flush=True)
    print("Source directory:", args.source_dir, flush=True)
    for repetition in range(1, args.trials + 1):
        order = METHODS if repetition % 2 else tuple(reversed(METHODS))
        for mode in order:
            command = [
                sys.executable, str(Path(__file__).resolve()),
                "--worker", "--mode", mode,
                "--workspace", str(args.workspace),
                "--source-dir", str(args.source_dir),
                "--leads", str(args.leads),
                "--block-rows", str(args.block_rows),
                "--cache-mib", str(args.cache_mib),
                "--session", args.session,
                "--repetition", str(repetition),
            ]
            process = subprocess.run(command, capture_output=True, text=True, check=False)
            if process.returncode:
                print(process.stdout, file=sys.stderr)
                print(process.stderr, file=sys.stderr)
                raise RuntimeError(f"HDF5 source read failed: {mode} repeat {repetition}")
            result = json.loads(process.stdout.strip().splitlines()[-1])
            if result["status"] != "PASS":
                raise RuntimeError(f"Worker did not pass: {mode}")
            if results and any(result[k] != results[0][k] for k in (
                "source_raw_sha256", "missing_count", "valid_zero_count", "reach_count", "raw_discharge_bytes",
            )):
                raise RuntimeError("SOURCE PARITY MISMATCH: readings differ")
            results.append(result)
            with csv_path.open("w", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=FIELDS)
                writer.writeheader()
                writer.writerows(results)
            print(
                f"repeat={repetition} method={mode} "
                f"time={result['read_seconds']:.3f}s RSS={result['peak_rss_mib']:.1f}MiB "
                f"cache={result['observed_chunk_cache_bytes']/1048576:.1f}MiB "
                f"raw_SHA256={result['source_raw_sha256'][:16]}",
                flush=True,
            )
    medians = {mode: statistics.median(
        r["read_seconds"] for r in results if r["method"] == mode
    ) for mode in METHODS}
    print("=== MEDIAN SOURCE-READ TIMES ===")
    for mode in METHODS:
        print(f"{mode}: {medians[mode]:.4f}s")
    print("Default stripes / whole-vector:", round(peak_ratio(medians["striped-default"], medians["whole-vector"]), 2))
    print("Default stripes / cached stripes:", round(peak_ratio(medians["striped-default"], medians["striped-cached"]), 2))
    print("CSV:", csv_path)
    print("G3_SOURCE_READ_PARITY=PASS")
    print("NOTE: file-system/OS caches uncontrolled; no store-write or cold-cache comparison performed.")
    return 0


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    repo = Path(__file__).resolve().parents[1]
    parser.add_argument("--workspace", type=Path, default=Path("/Users/gonzalo/streamflow_getter_workspace"))
    parser.add_argument("--source-dir", type=Path, default=repo / "benchmarks/data")
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--leads", type=int, default=1)
    parser.add_argument("--block-rows", type=int, default=16384)
    parser.add_argument("--cache-mib", type=int, default=16)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--mode", choices=METHODS, help=argparse.SUPPRESS)
    parser.add_argument("--session", type=str, help=argparse.SUPPRESS)
    parser.add_argument("--repetition", type=int, default=1, help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.workspace = args.workspace.expanduser().resolve()
    args.source_dir = args.source_dir.expanduser().resolve()
    if not args.worker:
        args.session = datetime.now(UTC).strftime("G3_E2_SOURCE_IO_%Y%m%dT%H%M%S%fZ")
    elif not args.mode or not args.session:
        parser.error("--worker requires --mode and --session")
    if args.trials <= 0 or args.leads not in range(1, 19):
        parser.error("Require --trials >=1 and --leads 1..18")
    if args.block_rows <= 0 or args.cache_mib <= 0:
        parser.error("Require positive --block-rows and --cache-mib")
    return args


if __name__ == "__main__":
    args = parse_args()
    raise SystemExit(run_worker(args) if args.worker else run_driver(args))
