"""G3 exploratory memory attribution for local NWM files; no data writes.

Measure clean subprocesses for audit-only, scan-only, and audit-plus-scan.
This isolates the process peak caused by preliminary xarray source auditing.
NO scan-only mode is an acceptable substitute for validation in production.

Requires benchmarks/nwm_bulk_g3_memory.py and nwm_bulk_g3_local.py.
Keeps the original source files and experiment stores untouched.
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, UTC
import gc
import json
from pathlib import Path
import statistics
import subprocess
import sys
import time

import numpy as np

import nwm_bulk_g3_memory as memory

MODES = (
    "audit-only",
    "scan-only-parallel",
    "scan-only-sequential",
    "audit-plus-parallel",
    "audit-plus-sequential",
)
SCAN_MODES = {
    "scan-only-parallel": "parallel-stripes",
    "scan-only-sequential": "sequential-vectors",
    "audit-plus-parallel": "parallel-stripes",
    "audit-plus-sequential": "sequential-vectors",
}
FIELDS = (
    "session", "repetition", "mode", "source_count", "audit_seconds", "scan_seconds",
    "rss_before_mib", "rss_after_audit_mib", "rss_after_audit_gc_mib",
    "rss_after_scan_mib", "peak_rss_mib", "missing_count", "valid_zero_count",
    "per_lead_sha256_json", "source_stat_before_json", "source_stat_after_json",
    "status",
)


def source_identity(paths: list[Path]) -> list[tuple[int, int]]:
    """Detect accidental source replacement during the diagnostic (not a content hash)."""
    return [(p.stat().st_size, p.stat().st_mtime_ns) for p in paths]


def run_phase(
    paths: list[Path], mode: str, *, block_rows: int = 16384, cache_mib: int = 16,
    audit=None, reader=None, get_rss=None, get_peak=None,
) -> dict:
    """Profile a single phase in one process. Optional injections support tiny tests."""
    if mode not in MODES:
        raise ValueError(f"Unsupported mode: {mode}")
    if not paths:
        raise ValueError("At least one source path required")
    if isinstance(block_rows, bool) or not isinstance(block_rows, int) or block_rows < 1:
        raise ValueError("block_rows must be positive integer")
    if isinstance(cache_mib, bool) or not isinstance(cache_mib, int) or cache_mib < 1:
        raise ValueError("cache_mib must be positive integer")

    get_rss = get_rss or memory.current_rss_mib
    get_peak = get_peak or memory.process_peak_rss_mib
    reader = reader or memory.scan_paths
    if audit is None and mode.startswith("audit"):
        from nwm_bulk_g3_local import audit_source_files
        from streamflow_getter.operational_nwm import ForecastConfig
        config = ForecastConfig(date="2026-04-19", cycle=0, product="short_range", domain="conus")
        audit = lambda files: audit_source_files(files, config)

    source_before = source_identity(paths)
    rss_before = float(get_rss())
    after_audit = after_audit_gc = after_scan = None
    audit_seconds = scan_seconds = 0.0
    outcome = None

    if mode.startswith("audit"):
        start = time.perf_counter()
        ids, contracts = audit(paths)
        audit_seconds = time.perf_counter() - start
        if len(contracts) != len(paths) or ids.size < 1:
            raise RuntimeError("Audit returned incomplete network identity")
        after_audit = float(get_rss())
        del ids, contracts
        gc.collect()
        after_audit_gc = float(get_rss())

    if mode in SCAN_MODES:
        start = time.perf_counter()
        outcome = reader(
            paths, SCAN_MODES[mode], block_rows=block_rows, cache_mib=cache_mib,
            sample=get_rss,
        )
        scan_seconds = time.perf_counter() - start
        after_scan = float(get_rss())

    source_after = source_identity(paths)
    if source_before != source_after:
        raise RuntimeError("Source files changed while experiment was running")

    return {
        "mode": mode,
        "source_count": len(paths),
        "audit_seconds": round(audit_seconds, 6),
        "scan_seconds": round(scan_seconds, 6),
        "rss_before_mib": rss_before,
        "rss_after_audit_mib": after_audit,
        "rss_after_audit_gc_mib": after_audit_gc,
        "rss_after_scan_mib": after_scan,
        "peak_rss_mib": float(get_peak()),
        "missing_count": outcome["missing_count"] if outcome else None,
        "valid_zero_count": outcome["valid_zero_count"] if outcome else None,
        "per_lead_sha256_json": outcome["per_lead_sha256_json"] if outcome else None,
        "source_stat_before_json": json.dumps(source_before),
        "source_stat_after_json": json.dumps(source_after),
        "status": "PASS",
    }


def run_worker(args) -> int:
    paths = memory.source_paths(args.source_dir, args.leads)
    result = run_phase(paths, args.mode, block_rows=args.block_rows, cache_mib=args.cache_mib)
    if args.leads == 18 and result["missing_count"] is not None:
        if (result["missing_count"], result["valid_zero_count"]) != (1_208_772, 22_902_295):
            raise ValueError("Source-only full-cycle missing/zero counts mismatch E0")
    result.update(session=args.session, repetition=args.repetition)
    print(json.dumps(result, sort_keys=True, allow_nan=False), flush=True)
    return 0


def rotated_modes(repetition: int) -> tuple[str, ...]:
    if isinstance(repetition, bool) or not isinstance(repetition, int) or repetition < 1:
        raise ValueError("repetition must be a positive integer")
    shift = (repetition - 1) % len(MODES)
    return MODES[shift:] + MODES[:shift]


def run_driver(args) -> int:
    results_dir = args.workspace / "results/nwm_bulk_benchmarks/G3"
    results_dir.mkdir(parents=True, exist_ok=True)
    csv_path = results_dir / (args.session + ".csv")
    rows: list[dict] = []
    scan_baseline = None
    print("=== G3 NWM SOURCE MEMORY ATTRIBUTION ===", flush=True)
    print("Source files:", args.leads, "repetitions:", args.trials, flush=True)
    print("Audit-only, scan-only and audit-plus-scan run in fresh subprocesses", flush=True)
    for repeat in range(1, args.trials + 1):
        for mode in rotated_modes(repeat):
            cmd = [
                sys.executable, str(Path(__file__).resolve()), "--worker",
                "--mode", mode, "--source-dir", str(args.source_dir),
                "--workspace", str(args.workspace), "--leads", str(args.leads),
                "--block-rows", str(args.block_rows), "--cache-mib", str(args.cache_mib),
                "--repetition", str(repeat), "--session", args.session,
            ]
            trial = subprocess.run(cmd, text=True, capture_output=True, check=False)
            if trial.returncode:
                print(trial.stdout, file=sys.stderr)
                print(trial.stderr, file=sys.stderr)
                raise RuntimeError(f"Memory attribution failed: {mode} repeat={repeat}")
            row = json.loads(trial.stdout.strip().splitlines()[-1])
            if row["per_lead_sha256_json"] is not None:
                signature = (
                    row["per_lead_sha256_json"], row["missing_count"],
                    row["valid_zero_count"],
                )
                if scan_baseline is None:
                    scan_baseline = signature
                if signature != scan_baseline:
                    raise RuntimeError("Raw flow parity differs between methods")
            rows.append(row)
            with csv_path.open("w", newline="") as output:
                writer = csv.DictWriter(output, fieldnames=FIELDS)
                writer.writeheader()
                writer.writerows(rows)
            print(
                f"repeat={repeat} mode={mode} "
                f"baseline={row['rss_before_mib']:.1f}MiB "
                f"audit_end={row['rss_after_audit_mib']} "
                f"gc_end={row['rss_after_audit_gc_mib']} "
                f"scan_end={row['rss_after_scan_mib']} "
                f"peak={row['peak_rss_mib']:.1f}MiB",
                flush=True,
            )
    if scan_baseline is None:
        raise RuntimeError("No scientific scan performed")
    print("=== MEDIAN PEAK RSS (MiB), BY PHASE ===")
    for mode in MODES:
        selected = [r for r in rows if r["mode"] == mode]
        print(f"{mode}: {statistics.median(r['peak_rss_mib'] for r in selected):.1f}")
    print("CSV:", csv_path)
    print("G3_MEMORY_PHASE_PARITY=PASS")
    print("NOTE: audit-only or scan-only modes are DIAGNOSTICS; never bypass scientific validation in production.")
    print("NOTE: sampled live RSS is not a continuous per-phase peak; OS cache is uncontrolled.")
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
    parser.add_argument("--mode", choices=MODES, help=argparse.SUPPRESS)
    parser.add_argument("--session", help=argparse.SUPPRESS)
    parser.add_argument("--repetition", type=int, default=1, help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.source_dir = args.source_dir.expanduser().resolve()
    args.workspace = args.workspace.expanduser().resolve()
    if not 1 <= args.leads <= 18 or args.trials < 1 or args.block_rows < 1 or args.cache_mib < 1:
        parser.error("Require leads 1..18 and positive numeric settings")
    if args.worker and (not args.mode or not args.session):
        parser.error("Worker needs mode and session")
    if not args.worker:
        args.session = datetime.now(UTC).strftime("G3_MEMORY_PHASE_%Y%m%dT%H%M%S%fZ")
    return args


if __name__ == "__main__":
    args = parse_args()
    raise SystemExit(run_worker(args) if args.worker else run_driver(args))
