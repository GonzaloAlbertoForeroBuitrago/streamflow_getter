"""Inventory or acquire the complete NWM 3.0 CONUS retrospective streamflow.

Default: source listings/metadata and local receipt inspection only; no writes
or chunk payload downloads. --execute opts into the full remaining archive,
subject to measured disk capacity and explicit source/runtime budgets.
--finalize publishes the completed Zarr after a full local hash verification.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from streamflow_getter.nwm.retrospective_bulk.archive import (
    ArchiveLimits,
    execute_retrospective_archive,
    prepare_retrospective_archive,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    root = Path.home() / "streamflow_getter_workspace/data/nwm_retrospective"
    parser.add_argument("--blocks-dir", type=Path, default=root / "blocks")
    parser.add_argument("--global-dir", type=Path, default=root / "global")
    parser.add_argument(
        "--max-source-gib",
        type=float,
        default=450.0,
        help="Remaining native source payload budget per invocation (default: 450 GiB)",
    )
    parser.add_argument(
        "--min-free-gib",
        type=float,
        default=50.0,
        help="Disk reserve preserved beyond payload/headroom (default: 50 GiB)",
    )
    parser.add_argument(
        "--max-runtime-hours",
        type=float,
        default=24.0,
        help="Runtime checked between blocks (default: 24 hours)",
    )
    parser.add_argument(
        "--workers", type=int, default=4, help="Source-object workers, 1..4"
    )
    parser.add_argument(
        "--execute", action="store_true", help="Acquire all missing native blocks"
    )
    parser.add_argument(
        "--finalize",
        action="store_true",
        help="With --execute, hash-verify and publish the complete global Zarr",
    )
    args = parser.parse_args(argv)
    if args.finalize and not args.execute:
        parser.error("--finalize requires --execute")

    import s3fs

    fs = s3fs.S3FileSystem(
        anon=True,
        skip_instance_cache=True,
        use_listings_cache=False,
        client_kwargs={"region_name": "us-east-1"},
        config_kwargs={
            "connect_timeout": 20,
            "read_timeout": 60,
            "retries": {"max_attempts": 5},
        },
    )
    limits = ArchiveLimits(
        args.max_source_gib, args.min_free_gib, args.max_runtime_hours, args.workers
    )
    print(
        f"R4_MODE={'EXECUTE_FULL_ARCHIVE' if args.execute else 'PLAN_ONLY'}", flush=True
    )
    print("R4_LISTING_SOURCE_OBJECTS=STARTED", flush=True)
    preview = prepare_retrospective_archive(
        fs, args.blocks_dir, args.global_dir, limits=limits
    )
    gib = 1024**3
    print(f"R4_SOURCE_METADATA_SHA256={preview.inventory.source.metadata_sha256}")
    print(f"R4_REQUEST_START_UTC={preview.period.requested_start_utc.isoformat()}")
    print(
        f"R4_REQUEST_END_EXCLUSIVE_UTC={preview.period.requested_end_exclusive_utc.isoformat()}"
    )
    print(f"R4_EXPECTED_BLOCKS={len(preview.period.blocks)}")
    print(f"R4_UNIQUE_SOURCE_CHUNK_OBJECTS={len(preview.inventory.objects)}")
    print(f"R4_GLOBAL_CHUNK_PAYLOAD_GIB={preview.inventory.archive_bytes / gib:.3f}")
    print(
        f"R4_NATIVE_BLOCK_LAYOUT_PAYLOAD_GIB={preview.inventory.repeated_block_bytes / gib:.3f}"
    )
    print(f"R4_IMPORTED_MANIFEST_UNVERIFIED={len(preview.imported)}")
    print(f"R4_REMAINING_BLOCKS={len(preview.pending)}")
    print(f"R4_REMAINING_SOURCE_PAYLOAD_GIB={preview.remaining_source_bytes / gib:.3f}")
    print(f"R4_FREE_DISK_GIB={preview.free_bytes / gib:.3f}")
    print(f"R4_REQUIRED_FREE_WITH_RESERVE_GIB={preview.required_free_bytes / gib:.3f}")
    print(f"R4_MAX_SOURCE_GIB={limits.max_source_gib:.3f}")
    print(f"R4_MIN_FREE_GIB={limits.min_free_gib:.3f}")
    print(f"R4_DISK_CAPACITY={'PASS' if preview.capacity_ok else 'INSUFFICIENT'}")
    print(f"R4_SOURCE_BUDGET={'PASS' if preview.budget_ok else 'INSUFFICIENT'}")
    print("R4_INVENTORY=PASS", flush=True)
    if not args.execute:
        print("R4_DOWNLOAD_NOT_STARTED=PASS")
        return 0
    if not preview.capacity_ok or not preview.budget_ok:
        print("R4_EXECUTION_BLOCKED=INSUFFICIENT_RESOURCES", file=sys.stderr)
        return 2

    def progress(item: dict) -> None:
        event = item["event"]
        if event == "BLOCK_IMPORTED":
            print(
                f"R4_BLOCK_IMPORTED={item['index']} "
                f"global={item['completed_blocks']}/{item['required_blocks']} "
                f"reserved_source_gib={item['reserved_source_bytes'] / gib:.3f} "
                f"elapsed_seconds={item['elapsed_seconds']:.1f}",
                flush=True,
            )
        else:
            print(f"R4_{event}=STARTED blocks={item['blocks']}", flush=True)

    result = execute_retrospective_archive(
        fs, preview, finalize=args.finalize, report=progress
    )
    print(f"R4_IMPORTED_THIS_RUN={len(result.processed)}")
    print(f"R4_DOWNLOADED_OBJECTS={result.downloaded_objects}")
    print(f"R4_REUSED_OBJECTS={result.reused_objects}")
    print(f"R4_RESERVED_SOURCE_PAYLOAD_GIB={result.reserved_source_bytes / gib:.3f}")
    print(
        f"R4_GLOBAL_COMPLETED_BLOCKS={result.status.completed_blocks}/{result.status.required_blocks}"
    )
    print(f"R4_GLOBAL_PUBLISHED={result.status.published}")
    print(f"R4_STOP_REASON={result.stop_reason}")
    print(f"R4_ELAPSED_SECONDS={result.elapsed_seconds:.3f}")
    print(f"R4_JOURNAL={result.journal_path}")
    if result.status.published:
        print(f"R4_OUTPUT={result.status.output_path}")
        print("R4_FULL_ARCHIVE=PASS")
    else:
        print("R4_FULL_ARCHIVE=NOT_PUBLISHED")
    print("R4_RUN=PASS")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nR4_INTERRUPTED=CHECKPOINTS_RETAINED", file=sys.stderr)
        raise SystemExit(130) from None
