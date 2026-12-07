"""Inspect the retrospective/no-DA seam using local files only.

This example plans aligned segments and, optionally, inspects the published
retrospective coordinates and one existing operational NetCDF. It performs no
HTTP requests, downloads, Zarr writes, or changes to completion manifests.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import timedelta
import hashlib
import json
from pathlib import Path

import numpy as np

from streamflow_getter.nwm.retrospective_bulk.continuation_audit import (
    audit_no_da_source,
)
from streamflow_getter.nwm.retrospective_bulk.continuation_plan import (
    plan_no_da_continuation,
)
from streamflow_getter.nwm.retrospective_bulk.materialize import inspect_assembly
from streamflow_getter.nwm.retrospective_bulk.planner import (
    FIRST_UTC,
    ORDERED_FEATURE_ID_SHA256,
    SOURCE_HOURS,
    SOURCE_REACHES,
    parse_utc_hour,
)
from streamflow_getter.operational_nwm import ForecastConfig


def _reference_ids(store: Path) -> np.ndarray:
    """Check completion metadata and both coordinates, without reading flows."""
    import xarray as xr

    store = store.expanduser().absolute()
    status = inspect_assembly(store.parent)
    if not status.published or status.output_path.absolute() != store:
        raise ValueError("Expected the original, complete retrospective Zarr")
    with xr.open_zarr(
        str(store),
        consolidated=True,
        chunks=None,
        decode_cf=False,
        mask_and_scale=False,
    ) as dataset:
        ids = np.asarray(dataset["feature_id"].values)
        times = np.asarray(dataset["time"].values)
    if ids.shape != (SOURCE_REACHES,) or ids.dtype.kind not in "iu":
        raise ValueError("Unexpected retrospective feature coordinate")
    fingerprint = hashlib.sha256(ids.astype("<i8").tobytes()).hexdigest()
    if fingerprint != ORDERED_FEATURE_ID_SHA256:
        raise ValueError("Retrospective feature IDs differ from the audited source")
    if not np.array_equal(times, np.arange(SOURCE_HOURS, dtype="<i8")):
        raise ValueError("Retrospective hourly coordinates are incomplete or reordered")
    print("RETROSPECTIVE_REFERENCE_COORDINATES=PASS")
    print(f"REFERENCE_REACHES={len(ids)}")
    print(f"REFERENCE_ORDERED_SHA256={fingerprint}")
    print("FLOW_ARRAY_READ=False")
    print("FULL_ARCHIVE_HASH_SCAN=False")
    return ids


def main() -> None:
    first_missing = FIRST_UTC + timedelta(hours=SOURCE_HOURS)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", default=first_missing.isoformat())
    parser.add_argument(
        "--end-exclusive", default=(first_missing + timedelta(hours=24)).isoformat()
    )
    parser.add_argument("--max-segments", type=int, default=32)
    parser.add_argument(
        "--retrospective-store",
        type=Path,
        help="Existing complete retrospective Zarr; only coordinates are read",
    )
    parser.add_argument("--source-file", type=Path, help="Existing local no-DA NetCDF")
    parser.add_argument("--source-cycle-utc", help="Nominal cycle of that NetCDF")
    parser.add_argument("--source-url", help="Optional supplied source identity")
    parser.add_argument("--source-generation", help="Optional supplied GCS generation")
    parser.add_argument(
        "--expected-sha256", help="Optional independent source checksum"
    )
    args = parser.parse_args()
    if args.source_file and not (args.retrospective_store and args.source_cycle_utc):
        parser.error(
            "--source-file requires --retrospective-store and --source-cycle-utc"
        )
    if not args.source_file and any(
        (
            args.source_cycle_utc,
            args.source_url,
            args.source_generation,
            args.expected_sha256,
        )
    ):
        parser.error("Source metadata arguments require --source-file")

    plan = plan_no_da_continuation(
        args.start, args.end_exclusive, max_segments=args.max_segments
    )
    print("MODE=LOCAL_READ_ONLY")
    print("SOURCE_PRODUCT=analysis_assim_no_da")
    print("SOURCE_SELECTION=tm00_per_nominal_cycle")
    print(f"REQUESTED_HOURS={plan.total_hours}")
    print(f"PLANNED_SEGMENTS={len(plan.segments)}")
    for segment in plan.segments:
        print(json.dumps(asdict(segment), default=str, sort_keys=True))
    print("NO_DA_BOUNDARY_PLAN=PASS")

    ids = _reference_ids(args.retrospective_store) if args.retrospective_store else None
    if args.source_file:
        cycle = parse_utc_hour(args.source_cycle_utc)
        config = ForecastConfig(
            date=cycle.date().isoformat(),
            cycle=cycle.hour,
            product="analysis_assim_no_da",
            domain="conus",
        )
        report = audit_no_da_source(
            args.source_file,
            config,
            ids,
            source_url=args.source_url,
            generation=args.source_generation,
            expected_sha256=args.expected_sha256,
        )
        print(json.dumps(asdict(report), indent=2, sort_keys=True))
        print("LOCAL_SOURCE_AUDIT=COMPLETED")
        if not report.coverage_ready_for_projection:
            raise ValueError(
                "Source IDs or encoding are incompatible with the reference"
            )
        print("LOCAL_SOURCE_REFERENCE_COMPATIBILITY=PASS")
        if report.version_discrepancy:
            print("SOURCE_VERSION_LABEL=DIFFERS_FROM_REGISTRY_PRESERVED")
    print("NETWORK_REQUESTS=0")
    print("ZARR_WRITES=0")
    print("NWM_HISTORY_BOUNDARIES=PASS")


if __name__ == "__main__":
    main()
