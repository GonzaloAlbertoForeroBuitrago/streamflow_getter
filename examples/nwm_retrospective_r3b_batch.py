"""R3b: bounded native-chunk acquisition for NOAA NWM 3.0 retrospective.

PLAN ONLY by default. --execute opts in to at most --max-blocks (1..4)
complete national blocks. Per-run transfer is capped. Each verified block is
imported into the existing PRIVATE R2b global Zarr assembly. No finalization.
Use half-open UTC ranges: --start included, --end-exclusive excluded.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from streamflow_getter.nwm.retrospective_bulk.batch import (
    execute_retrospective_batch,
    plan_and_preflight,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", required=True, help="First UTC hour, inclusive")
    parser.add_argument("--end-exclusive", required=True, help="Final UTC hour, excluded")
    parser.add_argument("--max-blocks", type=int, default=1, help="New blocks per run; 1..4")
    parser.add_argument("--max-total-gib", type=float, default=2.0, help="Conservative total source byte budget; <=8 GiB")
    parser.add_argument("--max-block-gib", type=float, default=2.0, help="Single-block source byte budget; <=8 GiB")
    parser.add_argument("--workers", type=int, default=4, help="Parallel objects within one block; 1..4")
    parser.add_argument("--blocks-dir", type=Path, default=Path.home() / "streamflow_getter_workspace/data/nwm_retrospective/blocks")
    parser.add_argument("--global-dir", type=Path, default=Path.home() / "streamflow_getter_workspace/data/nwm_retrospective/global")
    parser.add_argument("--execute", action="store_true", help="Explicitly download/import selected blocks")
    args = parser.parse_args()
    import s3fs

    fs = s3fs.S3FileSystem(anon=True, client_kwargs={"region_name": "us-east-1"})
    preflight = plan_and_preflight(
        fs,
        args.start,
        args.end_exclusive,
        args.blocks_dir,
        args.global_dir,
        max_blocks=args.max_blocks,
        max_total_gib=args.max_total_gib,
        max_block_gib=args.max_block_gib,
    )
    print(f"R3B_MODE={'EXECUTE' if args.execute else 'PLAN_ONLY'}")
    print(f"R3B_RANGE=[{preflight.period.requested_start_utc.isoformat()}, {preflight.period.requested_end_exclusive_utc.isoformat()})")
    print(f"R3B_PLANNED_NATIVE_BLOCKS={len(preflight.period.blocks)}")
    print(f"R3B_ALREADY_IMPORTED_MANIFEST_UNVERIFIED={len(preflight.existing_imported)}")
    print(f"R3B_SELECTED_BLOCKS={','.join(str(x.index) for x in preflight.selected) or 'NONE'}")
    print(f"R3B_DEFERRED_BLOCKS={len(preflight.pending_unselected)}")
    for item in preflight.selected:
        print(
            f"R3B_BLOCK {item.index:04d} status={item.local_status} "
            f"compressed_mib={item.native.compressed_bytes / 1024**2:.3f} "
            f"start_utc={item.native.first_utc.isoformat()} end_utc={item.native.last_utc.isoformat()}"
        )
    print(f"R3B_CONSERVATIVE_TRANSFER_MIB={preflight.total_source_bytes / 1024**2:.3f}")
    print(f"R3B_BUDGET_GIB={preflight.max_total_gib:.3f}")
    print(f"R3B_GLOBAL_BLOCKS_BEFORE={preflight.global_status.completed_blocks}/{preflight.global_status.required_blocks}")
    print("R3B_PREFLIGHT=PASS", flush=True)
    if not args.execute:
        print("R3B_DOWNLOAD_NOT_STARTED=PASS")
        return

    def report(index, result, status):
        print(
            f"R3B_BLOCK_IMPORTED={index} downloaded_objects={result.downloaded} "
            f"reused_objects={result.reused} "
            f"global={status.completed_blocks}/{status.required_blocks}",
            flush=True,
        )

    result = execute_retrospective_batch(fs, preflight, workers=args.workers, report=report)
    print(f"R3B_DOWNLOADED_OBJECTS={result.downloaded_objects}")
    print(f"R3B_REUSED_OBJECTS={result.reused_objects}")
    print(f"R3B_IMPORTED_BLOCKS={result.newly_imported}")
    print(f"R3B_GLOBAL_COMPLETED_BLOCKS={result.global_status.completed_blocks}/{result.global_status.required_blocks}")
    print(f"R3B_GLOBAL_PUBLISHED={result.global_status.published}")
    print("R3B_BATCH=PASS")


if __name__ == "__main__":
    main()
