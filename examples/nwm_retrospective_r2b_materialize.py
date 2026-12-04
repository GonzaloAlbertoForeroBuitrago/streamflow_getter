"""R2b: import an existing verified R1b block into a single global Zarr staging area.

No NOAA requests, no model comparisons, and no automatic multi-year download.
Default operation is a read-only preflight. --import-block explicitly opts in
for *hard links* (same filesystem, no decompression and no extra data copy).
Final 1979--2023 global publication is separate and requires all 574 blocks.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from streamflow_getter.nwm.retrospective_bulk import (
    finalize_full_retrospective,
    import_verified_r1b_block,
    inspect_assembly,
    verify_r1b_block,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-block", type=Path, help="Previously published R1b national block")
    parser.add_argument("--output-dir", required=True, type=Path, help="Parent directory for global staging and final Zarr")
    intent = parser.add_mutually_exclusive_group()
    intent.add_argument("--import-block", action="store_true", help="Import verified chunks via hard links")
    intent.add_argument("--finalize", action="store_true", help="Publish only once ALL 574 blocks are verified")
    intent.add_argument("--status", action="store_true", help="Inspect provisional status (not a full hash scan)")
    args = parser.parse_args()
    if args.import_block and args.source_block is None:
        parser.error("--source-block is required for --import-block")
    if args.finalize:
        current = inspect_assembly(args.output_dir)
        print(f"R2B_CURRENT_BLOCKS={current.completed_blocks}/{current.required_blocks}")
        if current.completed_blocks != current.required_blocks or current.published:
            raise RuntimeError("Full retrospective cannot be finalized until every time chunk is present and unpublished")
        result = finalize_full_retrospective(args.output_dir)
        print("R2B_GLOBAL_PUBLICATION=PASS")
    elif args.import_block:
        result = import_verified_r1b_block(args.source_block, args.output_dir)
        print("R2B_NATIVE_HARDLINK_IMPORT=PASS")
    else:
        if args.source_block:
            verified = verify_r1b_block(args.source_block)
            print("R2B_SOURCE_BLOCK_VERIFIED=PASS")
            print(f"R2B_SOURCE_TIME_CHUNK={verified.index}")
            print(f"R2B_SOURCE_OBJECTS={verified.object_count}")
            print(f"R2B_SOURCE_COMPRESSED_MIB={verified.compressed_bytes / 1024**2:.3f}")
        result = inspect_assembly(args.output_dir)
        print("R2B_READ_ONLY=PASS")
    print(f"R2B_COMPLETED_BLOCKS={result.completed_blocks}/{result.required_blocks}")
    print(f"R2B_STAGING={result.staging_path}")
    print(f"R2B_FINAL={result.output_path}")
    if not result.published:
        print("R2B_GLOBAL_INCOMPLETE_NOT_PUBLISHED=PASS")
    else:
        print("R2B_GLOBAL_COMPLETE=PASS")
    print("R2B_MATERIALIZATION=PASS")


if __name__ == "__main__":
    main()
