"""R3c NWM 3.0 retrospective bounded multi-block runner.

Default is READ-ONLY preflight. Add --execute only after reviewing the source
sizes and resource budgets. Never finalizes the 1979--2023 global Zarr.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from streamflow_getter.nwm.retrospective_bulk.runner import (
    RunnerLimits,
    execute_retrospective_run,
    prepare_retrospective_run,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", required=True, help="Inclusive UTC date/hour")
    parser.add_argument("--end-exclusive", required=True, help="Exclusive UTC date/hour")
    parser.add_argument("--max-new-blocks", type=int, default=1, help="Newly imported blocks per invocation, 1..8")
    parser.add_argument("--max-total-gib", type=float, default=2.0, help="Conservative source bytes for this invocation, <=16 GiB")
    parser.add_argument("--max-block-gib", type=float, default=2.0, help="Maximum native block source bytes, <=8 GiB")
    parser.add_argument("--max-runtime-minutes", type=float, default=20.0, help="Time budget between blocks, <=240 minutes")
    parser.add_argument("--min-free-gib", type=float, default=2.0, help="Reserved free disk space beyond source-block headroom")
    parser.add_argument("--workers", type=int, default=4, help="S3 object workers per native block, 1..4")
    root = Path.home() / "streamflow_getter_workspace/data/nwm_retrospective"
    parser.add_argument("--blocks-dir", type=Path, default=root / "blocks")
    parser.add_argument("--global-dir", type=Path, default=root / "global")
    parser.add_argument("--execute", action="store_true", help="Explicitly download and import bounded blocks")
    args = parser.parse_args()

    import s3fs

    fs = s3fs.S3FileSystem(anon=True, client_kwargs={"region_name": "us-east-1"})
    limits = RunnerLimits(
        max_new_blocks=args.max_new_blocks,
        max_total_gib=args.max_total_gib,
        max_block_gib=args.max_block_gib,
        max_runtime_minutes=args.max_runtime_minutes,
        min_free_gib=args.min_free_gib,
        workers=args.workers,
    )
    preview = prepare_retrospective_run(
        fs, args.start, args.end_exclusive, args.blocks_dir, args.global_dir, limits=limits,
    )
    print(f"R3C_MODE={'EXECUTE' if args.execute else 'PLAN_ONLY'}")
    print(f"R3C_RANGE=[{preview.period.requested_start_utc.isoformat()}, {preview.period.requested_end_exclusive_utc.isoformat()})")
    print(f"R3C_PLANNED_NATIVE_BLOCKS={len(preview.period.blocks)}")
    print(f"R3C_IMPORTED_IN_REQUEST_MANIFEST_UNVERIFIED={len(preview.next_batch.existing_imported)}")
    print(f"R3C_NEXT_BLOCK={preview.next_block_index if preview.next_block_index is not None else 'NONE'}")
    print(f"R3C_DEFERRED_BLOCKS={len(preview.next_batch.pending_unselected)}")
    print(f"R3C_GLOBAL_BEFORE={preview.next_batch.global_status.completed_blocks}/{preview.next_batch.global_status.required_blocks}")
    print(f"R3C_MAX_NEW_BLOCKS={limits.max_new_blocks}")
    print(f"R3C_MAX_TOTAL_GIB={limits.max_total_gib:.3f}")
    print(f"R3C_MIN_FREE_GIB={limits.min_free_gib:.3f}")
    if preview.next_batch.selected:
        native = preview.next_batch.selected[0].native
        print(f"R3C_NEXT_COMPRESSED_MIB={native.compressed_bytes / 1024**2:.3f}")
        print(f"R3C_NEXT_LOCAL_STATUS={preview.next_batch.selected[0].local_status}")
    print("R3C_PREFLIGHT=PASS", flush=True)
    if not args.execute:
        print("R3C_DOWNLOAD_NOT_STARTED=PASS")
        return

    def progress(index, count, reserved_bytes, status):
        print(
            f"R3C_BLOCK_IMPORTED={index} imported_this_run={count} "
            f"reserved_source_mib={reserved_bytes / 1024**2:.3f} "
            f"global={status.completed_blocks}/{status.required_blocks}",
            flush=True,
        )

    result = execute_retrospective_run(fs, preview, report=progress)
    print(f"R3C_IMPORTED_THIS_RUN={','.join(map(str, result.processed)) or 'NONE'}")
    print(f"R3C_DOWNLOADED_OBJECTS={result.downloaded_objects}")
    print(f"R3C_REUSED_OBJECTS={result.reused_objects}")
    print(f"R3C_RESERVED_SOURCE_MIB={result.reserved_source_bytes / 1024**2:.3f}")
    print(f"R3C_GLOBAL_COMPLETED_BLOCKS={result.final_global_blocks}/{result.required_global_blocks}")
    print(f"R3C_GLOBAL_PUBLISHED={result.global_published}")
    print(f"R3C_STOP_REASON={result.stop_reason}")
    print(f"R3C_ELAPSED_SECONDS={result.elapsed_seconds:.3f}")
    print("R3C_RUNNER=PASS")


if __name__ == "__main__":
    main()
