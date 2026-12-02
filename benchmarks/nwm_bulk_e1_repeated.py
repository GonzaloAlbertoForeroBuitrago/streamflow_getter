"""E1 research benchmark: compare bounded full-file HTTP transports.

Runs each timed trial in a new Python process for meaningful per-trial process
peak-RSS observations. All downloads are checked against the exact local source
SHA-256; temporary files are discarded, and raw trial records are saved outside
Git. This script does not implement a production downloader or prove cold-cache
performance. It does not measure total HTTP on-wire bytes.

From the repository root:
    uv run --locked --extra operational python benchmarks/nwm_bulk_e1_repeated.py --trials 5
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib.metadata import version as package_version
from pathlib import Path
from urllib.request import Request, urlopen

BLOCK_BYTES = 1024 * 1024
TRIAL_METHODS = ("urllib", "fsspec")
CSV_FIELDS = (
    "experiment_id", "run_id", "method", "source_uri",
    "source_etag_or_generation", "product", "domain",
    "forecast_init_utc", "lead_start", "lead_end", "reach_count",
    "row_or_value_count", "input_bytes", "transferred_response_bytes",
    "stored_bytes", "object_count", "duration_seconds", "peak_rss_mib",
    "cache_state", "worker_count", "compression", "chunk_shape",
    "data_equal", "notes", "git_sha", "software_versions", "status",
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(BLOCK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def trial_schedule(repetitions: int) -> list[tuple[int, str]]:
    if repetitions < 1:
        raise ValueError("repetitions must be positive")
    schedule = []
    for repetition in range(1, repetitions + 1):
        order = TRIAL_METHODS if repetition % 2 else TRIAL_METHODS[::-1]
        schedule.extend((repetition, method) for method in order)
    return schedule


def stream_verified(remote, temp_dir: Path, expected_size: int, expected_hash: str):
    """Write a complete temporary file and verify bytes and hash; never retain it."""
    temp_dir.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="e1_", suffix=".part", dir=temp_dir)
    temp = Path(temp_name)
    received = 0
    digest = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as output:
            while True:
                block = remote.read(BLOCK_BYTES)
                if not block:
                    break
                received += len(block)
                if received > expected_size:
                    raise ValueError("Source response exceeds expected file size")
                output.write(block)
                digest.update(block)
            output.flush()
            os.fsync(output.fileno())
        actual_hash = digest.hexdigest()
        if received != expected_size:
            raise ValueError(
                f"Incomplete source response: {received} bytes, expected {expected_size}"
            )
        if actual_hash != expected_hash:
            raise ValueError("Source response SHA-256 differs from verified baseline")
        return received, actual_hash
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def open_remote(method: str, url: str):
    if method == "urllib":
        request = Request(
            url,
            headers={
                "Accept-Encoding": "identity",
                "User-Agent": "streamflow-getter-e1-repeated/1.0",
            },
        )
        with urlopen(request, timeout=60) as response:
            if response.status != 200:
                raise RuntimeError(f"Unexpected HTTP status {response.status}")
            yield response
    elif method == "fsspec":
        import fsspec

        # block_size=0 selects HTTP streaming rather than ranged random-access
        # caching, making this a comparable whole-file stream workload.
        with fsspec.open(url, mode="rb", block_size=0) as response:
            yield response
    else:
        raise ValueError(f"Unknown method {method!r}")


def peak_process_rss_mib() -> float:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Darwin reports bytes; Linux reports KiB.
    return rss / (1024 * 1024) if sys.platform == "darwin" else rss / 1024


def source_head(url: str) -> dict[str, str]:
    request = Request(
        url,
        method="HEAD",
        headers={"Accept-Encoding": "identity"},
    )
    with urlopen(request, timeout=60) as response:
        if response.status != 200:
            raise RuntimeError(f"Source HEAD returned HTTP {response.status}")
        return {
            "etag": response.headers.get("ETag", ""),
            "generation": response.headers.get("x-goog-generation", ""),
            "content_length": response.headers.get("Content-Length", ""),
        }


def worker(args: argparse.Namespace) -> int:
    if args.worker == "fsspec":
        import fsspec  # exclude first-import overhead from download elapsed time
    version_text = f"python={sys.version.split()[0]};fsspec={package_version('fsspec')}"
    start = time.perf_counter()
    received = 0
    actual_hash = ""
    status = "FAIL"
    details = ""
    response_generation = ""
    try:
        with open_remote(args.worker, args.url) as response:
            if args.worker == "urllib":
                response_generation = response.headers.get("x-goog-generation", "")
                expected_generation = args.expected_generation
                if expected_generation and response_generation != expected_generation:
                    raise ValueError("Response generation differs from source HEAD")
                response_etag = response.headers.get("ETag", "")
                if args.expected_etag and response_etag != args.expected_etag:
                    raise ValueError("Response ETag differs from source HEAD")
                declared_size = response.headers.get("Content-Length")
                if declared_size and int(declared_size) != args.expected_size:
                    raise ValueError("Response Content-Length mismatch")
            received, actual_hash = stream_verified(
                response, args.temp_dir, args.expected_size, args.expected_sha256
            )
        status = "PASS"
        details = "Remote body SHA-256 equals local reference; temp removed"
    except Exception as exc:
        details = f"{type(exc).__name__}: {exc}"
    elapsed = time.perf_counter() - start

    row = {
        "experiment_id": "E1",
        "run_id": args.run_id,
        "method": f"{args.worker}_sequential_1mib_stream_fsync",
        "source_uri": args.url,
        "source_etag_or_generation": args.expected_generation or args.expected_etag,
        "product": "short_range",
        "domain": "conus",
        "forecast_init_utc": "2026-04-19T00:00:00Z",
        "lead_start": 1,
        "lead_end": 1,
        "reach_count": 2776734,
        "row_or_value_count": 2776734,
        "input_bytes": args.expected_size,
        "transferred_response_bytes": received,
        "stored_bytes": 0,  # temporary file removed; nothing retained
        "object_count": 0,  # discarded temporary objects; no new retained dataset
        "duration_seconds": round(elapsed, 6),
        "peak_rss_mib": round(peak_process_rss_mib(), 2),
        "cache_state": "new process; server/OS/CDN cache unknown",
        "worker_count": 1,
        "compression": "native_NetCDF_unchanged",
        "chunk_shape": "not_applicable",
        "data_equal": status == "PASS",
        "notes": details + (
            "; fsspec GET headers not exposed" if args.worker == "fsspec" else ""
        ),
        "git_sha": args.git_sha,
        "software_versions": version_text,
        "status": status,
    }
    print(json.dumps(row, separators=(",", ":")))
    return 0 if status == "PASS" else 1


def main(args: argparse.Namespace) -> int:
    from streamflow_getter.operational_nwm import ForecastConfig, resolve_operational_source

    repo = Path(__file__).resolve().parents[1]
    config = ForecastConfig(date="2026-04-19", cycle=0, product="short_range")
    source = resolve_operational_source(config, 1)
    url = source["native_url"]
    reference = (
        repo / "benchmarks/data/nwm.20260419/short_range" / source["filename"]
    )
    if not reference.is_file():
        raise FileNotFoundError(f"Expected local L1 reference missing: {reference}")
    expected_sha256 = sha256_file(reference)
    expected_size = reference.stat().st_size
    before = source_head(url)
    if int(before["content_length"]) != expected_size:
        raise RuntimeError("Remote HEAD length disagrees with verified local file")
    if not before["generation"]:
        raise RuntimeError("GCS HEAD provided no source generation")

    repo_sha = subprocess.check_output(
        ["git", "rev-parse", "--short", "HEAD"], cwd=repo, text=True
    ).strip()
    result_dir = args.workspace / "results/nwm_bulk_benchmarks/E1"
    temp_dir = args.workspace / "data/nwm_bulk/_tmp/e1_repeated"
    result_dir.mkdir(parents=True, exist_ok=True)
    temp_dir.mkdir(parents=True, exist_ok=True)
    batch_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    csv_path = result_dir / f"E1_compare_{batch_id}.csv"
    schedule = trial_schedule(args.trials)
    records = []

    print("=== G2/E1 REPEATED NATIONAL FILE BENCHMARK ===", flush=True)
    print("Source:", url, flush=True)
    print("Local source bytes:", expected_size, flush=True)
    print("Local SHA256:", expected_sha256, flush=True)
    print("GCS generation:", before["generation"], flush=True)
    print("GCS ETag:", before["etag"], flush=True)
    print("Trial order:", ", ".join(m for _, m in schedule), flush=True)
    print("CSV:", csv_path, flush=True)

    with csv_path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for trial_number, (repetition, method) in enumerate(schedule, start=1):
            trial_id = f"{batch_id}_r{repetition:02d}_{method}"
            cmd = [
                sys.executable, str(Path(__file__).resolve()),
                "--worker", method, "--url", url,
                "--expected-size", str(expected_size),
                "--expected-sha256", expected_sha256,
                "--expected-generation", before["generation"],
                "--expected-etag", before["etag"],
                "--run-id", trial_id,
                "--temp-dir", str(temp_dir), "--git-sha", repo_sha,
            ]
            completed = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
            try:
                row = json.loads(completed.stdout)
            except json.JSONDecodeError:
                row = {name: "" for name in CSV_FIELDS}
                row.update(
                    experiment_id="E1", run_id=trial_id, method=method,
                    status="FAIL", data_equal=False,
                    notes=(completed.stderr or completed.stdout)[-1000:],
                    source_uri=url, git_sha=repo_sha,
                )
            if completed.returncode != 0:
                row["status"] = "FAIL"
            writer.writerow(row)
            handle.flush()
            records.append(row)
            print(
                f"{trial_number:02d}/{len(schedule):02d} "
                f"{method:7s} status={row['status']} "
                f"seconds={row.get('duration_seconds', '')} "
                f"rss_MiB={row.get('peak_rss_mib', '')}",
                flush=True,
            )

    after = source_head(url)
    stable = before == after
    passed = all(row["status"] == "PASS" for row in records) and stable
    print("\n=== E1 SUMMARY ===")
    for method in TRIAL_METHODS:
        times = [
            float(row["duration_seconds"]) for row in records
            if row["status"] == "PASS" and row["method"].startswith(method + "_")
        ]
        print(
            f"{method}: {len(times)}/{args.trials} verified "
            f"median={statistics.median(times):.4f}s "
            f"min={min(times):.4f}s max={max(times):.4f}s"
            if times else f"{method}: 0/{args.trials} verified"
        )
    print("Source HEAD stable:", stable)
    print("CSV:", csv_path)
    print("E1_REPEATED=PASS" if passed else "E1_REPEATED=NEEDS_REVIEW")
    if not stable:
        print("WARNING: source metadata changed between pre/post HEAD requests")
    return 0 if passed else 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=5, help="repetitions per transport")
    parser.add_argument(
        "--workspace", type=Path,
        default=Path.home() / "streamflow_getter_workspace",
    )
    parser.add_argument("--worker", choices=TRIAL_METHODS, help=argparse.SUPPRESS)
    parser.add_argument("--url", help=argparse.SUPPRESS)
    parser.add_argument("--expected-size", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--expected-sha256", help=argparse.SUPPRESS)
    parser.add_argument("--expected-generation", default="", help=argparse.SUPPRESS)
    parser.add_argument("--expected-etag", default="", help=argparse.SUPPRESS)
    parser.add_argument("--run-id", help=argparse.SUPPRESS)
    parser.add_argument("--temp-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--git-sha", default="", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.worker and args.trials < 1:
        parser.error("--trials must be at least 1")
    return args


if __name__ == "__main__":
    parsed = parse_args()
    raise SystemExit(worker(parsed) if parsed.worker else main(parsed))
