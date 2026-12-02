"""G3 controlled-session local Zarr-Zstd chunk-size comparison.

Does not create/overwrite stores and does not access the network.
Uses verified G3 stores and the existing nwm_bulk_g3_queries.py worker for
identical position sampling, exact parity checks, and independent workers.
OS cache remains uncontrolled; timings reflect local cached conditions only.
"""
from __future__ import annotations

import argparse
import csv
from datetime import UTC, datetime
import json
from pathlib import Path
import statistics
import subprocess
import sys

import numpy as np

from nwm_bulk_g3_queries import FIELDS as QUERY_FIELDS

CHUNKS = (1024, 4096, 16384)
EXPECTED_SHAPE = (2776734, 18)
EXPECTED_SHA256 = "53aeae3b370f7b8816934b069d35ccc8e659400b781aca43598b0cc358996099"
FIELDS = tuple(QUERY_FIELDS) + ("chunk_rows", "comparison_label", "session_order")


def read_manifest(folder: Path) -> dict:
    return json.loads((folder / "manifest.json").read_text())


def is_eligible(folder: Path, mode: str, expected_sha256: str) -> bool:
    if not (folder / "_SUCCESS").is_file():
        return False
    try:
        manifest = read_manifest(folder)
    except (OSError, ValueError):
        return False
    return (
        manifest.get("mode") == mode
        and manifest.get("verified") is True
        and manifest.get("all_leads_match_contract") is True
        and manifest.get("native_int32_sha256_C_reach_time") == expected_sha256
        and manifest.get("shape_reach_time") == list(EXPECTED_SHAPE)
    )


def find_stores(workspace: Path, chunks=CHUNKS, expected_sha256=EXPECTED_SHA256):
    """Select newest verified store per chunk size; no timestamp guessing."""
    root = workspace / "data/nwm_bulk/experiments"
    if not root.is_dir():
        raise FileNotFoundError(root)
    selected = {}
    for chunk in chunks:
        candidates = []
        for marker in root.glob("G3_*/zarr-zstd/_SUCCESS"):
            folder = marker.parent
            if not is_eligible(folder, "zarr-zstd", expected_sha256):
                continue
            if read_manifest(folder).get("chunk_rows") == chunk:
                candidates.append((marker.stat().st_mtime_ns, folder))
        if not candidates:
            raise FileNotFoundError(f"No verified Zarr-Zstd chunk_rows={chunk} store")
        selected[chunk] = max(candidates, key=lambda x: x[0])[1]
    candidates = []
    for marker in root.glob("G3_*/memmap/_SUCCESS"):
        folder = marker.parent
        if is_eligible(folder, "memmap", expected_sha256):
            candidates.append((marker.stat().st_mtime_ns, folder))
    if not candidates:
        raise FileNotFoundError("No verified memmap baseline")
    baseline = max(candidates, key=lambda x: x[0])[1]
    return selected, baseline


def verify_identity(stores: dict[int, Path], baseline: Path, expected_sha256=EXPECTED_SHA256):
    """Ensure source/encoding contract and actual ordered IDs agree before timing."""
    folders = [baseline, *stores.values()]
    manifests = [read_manifest(p) for p in folders]
    contracts = [json.dumps(m["contract"], sort_keys=True) for m in manifests]
    if len(set(contracts)) != 1:
        raise ValueError("Input stores use incompatible source/encoding contracts")
    ids0 = np.load(baseline / "feature_ids.npy", mmap_mode="r", allow_pickle=False)
    if ids0.dtype != np.dtype("int64") or ids0.shape != (EXPECTED_SHAPE[0],):
        raise ValueError("Unexpected baseline feature IDs")
    for folder, meta in zip(folders, manifests, strict=True):
        if meta["native_int32_sha256_C_reach_time"] != expected_sha256:
            raise ValueError(f"Matrix hash mismatch in {folder}")
        ids = np.load(folder / "feature_ids.npy", mmap_mode="r", allow_pickle=False)
        if ids.dtype != np.dtype("int64") or not np.array_equal(ids0, ids):
            raise ValueError(f"Different ordered feature IDs in {folder}")


def comparison_order(repetition: int, chunks=CHUNKS):
    """Rotate and reverse across repetitions to mitigate systematic ordering effects."""
    if repetition < 1:
        raise ValueError("Repetition must be positive")
    chunks = tuple(chunks)
    shift = (repetition - 1) % len(chunks)
    rotated = chunks[shift:] + chunks[:shift]
    return rotated if (repetition - 1) // len(chunks) % 2 == 0 else rotated[::-1]


def run_worker(script: Path, folder: Path, baseline: Path, chunk: int, args, repetition: int, session: str):
    cmd = [
        sys.executable, str(script), "--worker", "--mode", "zarr-zstd", "--store", str(folder),
        "--baseline", str(baseline), "--matrix-sha256", EXPECTED_SHA256,
        "--session", session, "--repetition", str(repetition), "--seed", str(args.seed),
        "--sizes", ",".join(str(n) for n in args.sizes),
        "--snapshot-lead", str(args.snapshot_lead),
    ]
    if args.snapshot:
        cmd.append("--snapshot")
    proc = subprocess.run(cmd, text=True, capture_output=True, check=False)
    if proc.returncode:
        raise RuntimeError(f"Chunk {chunk}, repetition {repetition}:\n{proc.stdout}\n{proc.stderr}")
    rows = [json.loads(line) for line in proc.stdout.splitlines() if line.startswith("{")]
    if len(rows) != len(args.sizes) + int(args.snapshot):
        raise ValueError(f"Wrong query row count for chunk {chunk}, repetition {repetition}")
    for row in rows:
        if row["status"] != "PASS" or row["parity"] is not True:
            raise ValueError("A query failed scientific parity")
        if row["store_path"] != str(folder) or row["source_matrix_sha256"] != EXPECTED_SHA256:
            raise ValueError("Unexpected source identity in query result")
        row["chunk_rows"] = chunk
        row["comparison_label"] = f"zarr-zstd-{chunk}"
    return rows


def write_csv(path: Path, rows: list[dict]):
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def print_summary(rows: list[dict], chunks=CHUNKS):
    queries = tuple(dict.fromkeys(row["query"] for row in rows))
    print("=== MEDIANS (ms), ALL REPETITIONS ===", flush=True)
    print("query," + ",".join(str(ch) for ch in chunks), flush=True)
    for query in queries:
        values = []
        for chunk in chunks:
            durations = [row["seconds"] * 1000 for row in rows
                         if row["chunk_rows"] == chunk and row["query"] == query]
            values.append(f"{statistics.median(durations):.4f}")
        print(f"{query}," + ",".join(values), flush=True)


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=Path("/Users/gonzalo/streamflow_getter_workspace"))
    parser.add_argument("--repeats", type=int, default=6)
    parser.add_argument("--sizes", default="1,10,1000,10000")
    parser.add_argument("--seed", type=int, default=20261201)
    parser.add_argument("--snapshot", action="store_true")
    parser.add_argument("--snapshot-lead", type=int, default=0)
    args = parser.parse_args()
    try:
        args.sizes = tuple(int(s.strip()) for s in args.sizes.split(","))
    except ValueError as exc:
        parser.error(f"Invalid --sizes: {exc}")
    if args.repeats < 1 or not args.sizes or any(n <= 0 or n > EXPECTED_SHAPE[0] for n in args.sizes):
        parser.error("Invalid repeats or query sizes")
    if len(set(args.sizes)) != len(args.sizes):
        parser.error("Duplicate query sizes")
    if not 0 <= args.snapshot_lead < EXPECTED_SHAPE[1]:
        parser.error("Invalid snapshot lead")
    args.workspace = args.workspace.expanduser().resolve()
    return args


def main():
    args = parse_args()
    stores, baseline = find_stores(args.workspace)
    verify_identity(stores, baseline)
    print("=== G3 FIXED-STORE ZARR-ZSTD CHUNK COMPARISON ===", flush=True)
    print("Source matrix:", EXPECTED_SHA256, flush=True)
    print("Baseline memmap:", baseline, flush=True)
    for chunk, folder in stores.items():
        print(f"Chunk {chunk}: {folder}", flush=True)
    script = Path(__file__).with_name("nwm_bulk_g3_queries.py")
    if not script.is_file():
        raise FileNotFoundError(script)
    results_dir = args.workspace / "results/nwm_bulk_benchmarks/G3"
    results_dir.mkdir(parents=True, exist_ok=True)
    session = datetime.now(UTC).strftime("G3_CHUNK_COMPARE_%Y%m%dT%H%M%S%fZ")
    csv_path = results_dir / f"{session}.csv"
    records = []
    for repetition in range(1, args.repeats + 1):
        order = comparison_order(repetition)
        print(f"Repeat {repetition}/{args.repeats}; chunk order: {order}", flush=True)
        for ordinal, chunk in enumerate(order, 1):
            rows = run_worker(script, stores[chunk], baseline, chunk, args, repetition, session)
            for row in rows:
                row["session_order"] = ordinal
            records.extend(rows)
            write_csv(csv_path, records)
            print(f"  {chunk}: " + ", ".join(
                f"{row['query']}={row['seconds']*1000:.3f}ms" for row in rows
            ), flush=True)
    print_summary(records)
    print("CSV:", csv_path, flush=True)
    print("G3_CHUNK_PARITY=PASS", flush=True)
    print("NOTE: OS cache is uncontrolled; worker processes are independent.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
