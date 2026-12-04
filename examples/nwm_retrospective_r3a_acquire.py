"""R3a: audited-source download of one NWM v3.0 retrospective block.

Plan-only by default. --execute explicitly downloads a SINGLE block, while
--import-global additionally imports its verified native compressed objects
into the private full-history Zarr staging area; neither option finalizes it.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from streamflow_getter.nwm.retrospective_bulk.acquire import (
    acquire_native_time_block,
    inspect_native_time_block,
)
from streamflow_getter.nwm.retrospective_bulk.materialize import (
    import_verified_r1b_block,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--time-chunk", type=int, default=288, help="NOAA historical time chunk, 0..573")
    parser.add_argument("--workers", type=int, default=4, help="Download workers, 1..4")
    parser.add_argument("--max-download-gib", type=float, default=2.0, help="Per-block transfer budget in GiB, max 8")
    parser.add_argument("--blocks-dir", type=Path, default=Path.home() / "streamflow_getter_workspace/data/nwm_retrospective/blocks")
    parser.add_argument("--global-dir", type=Path, default=Path.home() / "streamflow_getter_workspace/data/nwm_retrospective/global")
    parser.add_argument("--execute", action="store_true", help="Explicitly download/publish ONE native historical block")
    parser.add_argument("--import-global", action="store_true", help="Then import verified block into private global Zarr staging")
    args = parser.parse_args()
    if args.import_global and not args.execute:
        parser.error("--import-global requires --execute")
    if args.workers not in range(1, 5):
        parser.error("--workers must be 1..4")
    if not 0 < args.max_download_gib <= 8:
        parser.error("--max-download-gib must be >0 and <=8")

    import s3fs

    fs = s3fs.S3FileSystem(anon=True, client_kwargs={"region_name": "us-east-1"})
    plan = inspect_native_time_block(fs, args.time_chunk)
    print("R3A_MODE=" + ("EXECUTE_SINGLE_BLOCK" if args.execute else "PLAN_ONLY"))
    print(f"R3A_TIME_CHUNK={plan.index}")
    print(f"R3A_TIME_UTC={plan.first_utc.isoformat()} to {plan.last_utc.isoformat()}")
    print(f"R3A_NATIVE_LOGICAL_HOURS={plan.hours}")
    print(f"R3A_EXPECTED_OBJECTS={len(plan.objects)}")
    print(f"R3A_TOTAL_COMPRESSED_MIB={plan.compressed_bytes / (1024**2):.3f}")
    print(f"R3A_LARGEST_OBJECT_MIB={max(x.size_bytes for x in plan.objects) / (1024**2):.3f}")
    print(f"R3A_SOURCE_METADATA_SHA256={plan.source_metadata_sha256}")
    print(f"R3A_BLOCK_OUTPUT={args.blocks_dir / plan.block_name}")
    print("R3A_PREFLIGHT=PASS")
    if not args.execute:
        print("R3A_DOWNLOAD_NOT_STARTED=PASS")
        return

    def report(key: str, count: int, total: int, reused: bool) -> None:
        if count % 10 == 0 or count == total:
            print(f"R3A_OBJECT_PROGRESS={count}/{total} latest={key} {'reused' if reused else 'downloaded'}", flush=True)

    result = acquire_native_time_block(
        fs, plan, args.blocks_dir,
        workers=args.workers,
        max_download_gib=args.max_download_gib,
        report=report,
    )
    print(f"R3A_DOWNLOADED={result.downloaded} R3A_REUSED={result.reused}")
    print(f"R3A_ELAPSED_SECONDS={result.elapsed_seconds:.3f}")
    print(f"R3A_VERIFIED_BLOCK={result.path}")
    print("R3A_NATIVE_BLOCK=PASS")
    if args.import_global:
        status = import_verified_r1b_block(result.path, args.global_dir)
        print(f"R3A_GLOBAL_COMPLETED_BLOCKS={status.completed_blocks}/{status.required_blocks}")
        print(f"R3A_GLOBAL_PUBLISHED={status.published}")
        if status.published:
            raise RuntimeError("Unexpected full-history publication during single-block import")
        print("R3A_GLOBAL_IMPORT=PASS")
    print("R3A_SINGLE_BLOCK=PASS")


if __name__ == "__main__":
    main()
