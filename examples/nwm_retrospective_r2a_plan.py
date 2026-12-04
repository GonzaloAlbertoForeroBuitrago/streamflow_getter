"""Plan NWM 3.0 CONUS retrospective native chunk downloads (read-only).

The command reads only NOAA's small consolidated Zarr metadata and, optionally,
inspects existing local block manifests. It never transfers streamflow chunks.
Intervals are UTC half-open: --start included, --end-exclusive excluded.
"""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

from streamflow_getter.nwm.retrospective_bulk import (
    inspect_local_catalog,
    parse_source_metadata,
    plan_retrospective_range,
)
from streamflow_getter.nwm.retrospective_bulk.planner import SOURCE_ROOT


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", required=True, help="Included start date/hour, UTC ISO-8601")
    parser.add_argument("--end-exclusive", required=True, help="Excluded end date/hour, UTC ISO-8601")
    parser.add_argument("--batch-blocks", type=int, default=8, help="Native blocks per future download batch: 1..32")
    parser.add_argument(
        "--output-dir", type=Path,
        default=Path.home() / "streamflow_getter_workspace/data/nwm_retrospective/r1b_pilot",
        help="Read-only scan of R1b-compatible block stores",
    )
    parser.add_argument("--show-blocks", type=int, default=4, help="Show first/last N blocks (0..20)")
    args = parser.parse_args()
    if not 0 <= args.show_blocks <= 20:
        parser.error("--show-blocks must be between 0 and 20")

    import s3fs

    fs = s3fs.S3FileSystem(anon=True, client_kwargs={"region_name": "us-east-1"})
    metadata_key = f"{SOURCE_ROOT}/.zmetadata"
    info = fs.info(metadata_key)
    length = int(info["size"])
    if not 0 < length <= 1024 * 1024:
        raise RuntimeError("NOAA source metadata outside bounded read limit")
    with fs.open(metadata_key, "rb") as stream:
        contents = stream.read(1024 * 1024 + 1)
    if len(contents) != length:
        raise RuntimeError("NOAA metadata changed or has an unexpected byte count")

    source = parse_source_metadata(contents)
    plan = plan_retrospective_range(
        source, args.start, args.end_exclusive, batch_blocks=args.batch_blocks
    )
    catalog = inspect_local_catalog(plan, args.output_dir)
    counts = Counter(entry.status for entry in catalog)

    print("R2A_MODE=PLAN_ONLY")
    print(f"R2A_SOURCE=s3://{source.source_root}")
    print(f"R2A_SOURCE_METADATA_SHA256={source.metadata_sha256}")
    print(f"R2A_TIME_RANGE_UTC=[{plan.requested_start_utc.isoformat()}, {plan.requested_end_exclusive_utc.isoformat()})")
    print(f"R2A_REQUESTED_HOURS={plan.requested_hours}")
    print(f"R2A_NATIVE_BLOCKS={len(plan.blocks)}")
    print(f"R2A_BATCHES={len(plan.batches)}")
    print(f"R2A_ACQUIRED_HOURS_IF_COMPLETE={plan.source_hours_to_acquire}")
    print(f"R2A_SOURCE_OBJECT_POSITIONS={sum(block.source_object_count for block in plan.blocks)}")
    print(f"R2A_RAW_STREAMFLOW_GIB={sum(b.uncompressed_flow_bytes for b in plan.blocks) / 1024**3:.3f}")
    print("R2A_COMPRESSED_DOWNLOAD_GIB=UNKNOWN_UNTIL_OBJECT_PREFLIGHT")
    print(f"R2A_CATALOG_DIR={args.output_dir}")
    for status in ("MANIFEST_MATCH_UNVERIFIED", "NOT_DOWNLOADED", "REVIEW_REQUIRED"):
        print(f"R2A_CATALOG_{status}={counts.get(status, 0)}")

    if args.show_blocks:
        first = list(range(min(args.show_blocks, len(plan.blocks))))
        last = list(range(max(0, len(plan.blocks) - args.show_blocks), len(plan.blocks)))
        for i in sorted(set(first + last)):
            block = plan.blocks[i]
            entry = catalog[i]
            print(
                f"BLOCK {block.index:04d} hours={block.hours} "
                f"requested={block.requested_hours} "
                f"first={block.first_utc.isoformat()} last={block.last_utc.isoformat()} "
                f"catalog={entry.status}"
            )
    if counts.get("REVIEW_REQUIRED", 0):
        for entry in catalog:
            if entry.status == "REVIEW_REQUIRED":
                print(f"REVIEW_REQUIRED block={entry.block_index} reason={entry.reason}")
        print("R2A_CATALOG_REVIEW_NEEDED=YES")
    else:
        print("R2A_CATALOG_REVIEW_NEEDED=NO")
    print("R2A_NO_STREAMFLOW_DOWNLOAD=PASS")
    print("R2A_PLAN_ONLY=PASS")


if __name__ == "__main__":
    main()
