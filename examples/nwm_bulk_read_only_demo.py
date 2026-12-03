"""Read-only demonstration of a verified single-cycle NWM national Zarr store.

No downloads or writes. Supply paths as CLI arguments; never embed a user's
machine-specific filesystem locations in the example source.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", type=Path, required=True, help="Existing verified G4c Zarr store")
    parser.add_argument("--reaches", nargs="+", type=int, default=[101, 179], help="Exact NWM feature IDs")
    parser.add_argument("--max-leads", type=int, default=3, help="Number of initial leads to print")
    parser.add_argument("--crosswalk", type=Path, default=None, help="Optional verified RouteLink NetCDF crosswalk")
    parser.add_argument("--gages", nargs="+", default=None, help="Exact USGS site IDs, including leading zeros")
    parser.add_argument("--snapshot-time", default=None, help="Optional UTC time for a streamed national snapshot")
    parser.add_argument("--block-rows", type=int, default=16384, help="Snapshot block size")
    parser.add_argument("--raw", action="store_true", help="Return native int32 values rather than decoded m3/s")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.max_leads < 1 or args.block_rows < 1:
        parser.error("--max-leads and --block-rows must be positive")
    if args.gages and args.crosswalk is None:
        parser.error("--gages requires --crosswalk")
    if not args.store.is_dir() or args.store.is_symlink():
        parser.error("--store must name an existing non-symlink directory")
    if args.crosswalk is not None and (not args.crosswalk.is_file() or args.crosswalk.is_symlink()):
        parser.error("--crosswalk must name an existing non-symlink file")

    from streamflow_getter.nwm_bulk_query import open_verified_nwm_store

    store = open_verified_nwm_store(args.store, verify_full_matrix=True)
    leads = tuple(store.lead_hours[:args.max_leads])
    series = store.get_reaches(args.reaches, lead_hours=leads, raw=args.raw)
    print("NWM_STORE:", args.store)
    print("FORECAST_INITIALIZATION_UTC:", store.forecast_init_utc)
    print("FEATURE_COUNT:", store.feature_count)
    print("LEAD_HOURS:", series.lead_hours)
    print("VALID_TIMES_UTC:", series.valid_times_utc)
    print("FEATURE_IDS:", series.feature_ids)
    print("VALUES:", series.values.tolist(), series.units)
    print("NWM_BULK_READ_ONLY_REACHES=PASS")

    if args.gages:
        from streamflow_getter.nwm_bulk_gages import open_verified_nwm_gage_store

        reader = open_verified_nwm_gage_store(
            args.store, args.crosswalk, engine="h5netcdf", verify_full_matrix=True
        )
        by_gage = reader.get_gages(args.gages, lead_hours=leads, raw=args.raw)
        print("USGS_IDS:", by_gage.gage_ids)
        print("MAPPED_FEATURE_IDS:", by_gage.feature_ids)
        print("USGS_VALUES:", by_gage.values.tolist(), by_gage.units)
        print("NWM_BULK_READ_ONLY_GAGES=PASS")

    if args.snapshot_time:
        rows = 0
        missing = 0
        zeros = 0
        blocks = 0
        for chunk in store.get_snapshot(args.snapshot_time, raw=True, block_rows=args.block_rows):
            rows += len(chunk.feature_ids)
            missing += int(np.count_nonzero(chunk.values == chunk.missing_value))
            zeros += int(np.count_nonzero(chunk.values == 0))
            blocks += 1
        if rows != store.feature_count:
            raise AssertionError(f"Incomplete snapshot: {rows} / {store.feature_count} reaches")
        print("SNAPSHOT_UTC:", args.snapshot_time)
        print("SNAPSHOT_REACHES:", rows)
        print("SNAPSHOT_MISSING:", missing)
        print("SNAPSHOT_VALID_ZEROS:", zeros)
        print("SNAPSHOT_BLOCKS:", blocks)
        print("NWM_BULK_READ_ONLY_SNAPSHOT=PASS")

    print("NWM_BULK_READ_ONLY_DEMO=PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
