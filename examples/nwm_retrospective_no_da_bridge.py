"""Build and query the first 24 operational no-DA hours after the retrospective.

Default: read local reference coordinates and request remote object metadata.
--execute: acquire exactly 24 hourly sources and publish a separate Zarr.
--verify-local: inspect an existing segment and query across the seam, offline.
The retrospective store is always read-only. Model evaluation is outside this
example; the returned history preserves its two different source products.
"""

from __future__ import annotations

import argparse
from datetime import timedelta
from pathlib import Path
from time import monotonic

from streamflow_getter.nwm.retrospective_bulk.continuation_bridge import (
    BRIDGE_STORE_NAME,
    NoDABridgeLimits,
    execute_no_da_bridge,
    prepare_no_da_bridge,
)
from streamflow_getter.nwm.retrospective_bulk.continuation_plan import (
    CONTINUATION_START_UTC,
)
from streamflow_getter.nwm.retrospective_bulk.continuation_query import (
    read_nwm_history,
    read_reference_feature_ids,
)
from streamflow_getter.nwm.retrospective_bulk.continuation_store import (
    inspect_no_da_segment,
)

_MIB = 1024**2
_GIB = 1024**3


def _progress(index: int, total: int, disposition: str) -> None:
    print(
        f"NO_DA_SOURCE_VERIFIED={index}/{total} disposition={disposition}", flush=True
    )


def _verify_and_query(
    retrospective_store: Path, segment_path: Path, reaches: list[int]
):
    ids = read_reference_feature_ids(retrospective_store)
    receipt = inspect_no_da_segment(segment_path, ids, verify_chunks=True)
    print(f"NO_DA_LOCAL_SEGMENT={receipt.path}")
    print(f"NO_DA_LOCAL_HOURS={receipt.hours}")
    print("NO_DA_LOCAL_SEGMENT_VERIFIED=PASS")
    first = CONTINUATION_START_UTC
    result = read_nwm_history(
        retrospective_store,
        (segment_path,),
        feature_ids=reaches,
        start=(first - timedelta(hours=2)).isoformat(),
        end_exclusive=(first + timedelta(hours=24)).isoformat(),
    )
    print("\n=== HISTORICAL QUERY ACROSS THE BOUNDARY ===")
    print(f"QUERY_HOURS={result.sizes['time']}")
    print(f"QUERY_REACHES={result['feature_id'].values.tolist()}")
    print(f"UNITS={result['streamflow'].attrs.get('units')}")
    print(result["streamflow"].isel(time=slice(0, 5)).to_pandas().to_string())
    print("\n=== PROVENANCE AT THE BOUNDARY ===")
    for index in (1, 2):
        row = result.isel(time=index)
        print(
            f"time={row['time'].values} "
            f"source={row['source_kind'].item()} "
            f"product={row['source_product'].item()} "
            f"literal_version={row['nwm_version_literal'].item()} "
            f"scheduled_version={row['scheduled_operational_version'].item()} "
            f"reference_time={row['reference_time'].values}"
        )
    if result.sizes["time"] != 26:
        raise RuntimeError("Expected two retrospective hours and 24 no-DA hours")
    print("NO_DA_HISTORY_SEAM_QUERY=PASS")
    print("QUERY_NETWORK_REQUESTS=0")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--retrospective-store", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--max-source-mib", type=int, default=512)
    parser.add_argument("--min-free-gib", type=int, default=2)
    parser.add_argument("--timeout-seconds", type=float, default=60.0)
    parser.add_argument("--reaches", type=int, nargs="+", default=[101, 4289887])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--execute", action="store_true")
    mode.add_argument("--verify-local", action="store_true")
    args = parser.parse_args()
    started = monotonic()
    segment_path = (
        args.workspace.expanduser().absolute() / "segments" / BRIDGE_STORE_NAME
    )
    if args.verify_local:
        print("NO_DA_MODE=LOCAL_READ_ONLY", flush=True)
        _verify_and_query(args.retrospective_store, segment_path, args.reaches)
        print("NETWORK_REQUESTS=0")
        print("ZARR_WRITES=0")
        print("NO_DA_BRIDGE_LOCAL=PASS")
        return
    print(
        "NO_DA_MODE=" + ("EXECUTE_24_HOURS" if args.execute else "PLAN_ONLY"),
        flush=True,
    )
    prepared = prepare_no_da_bridge(
        args.retrospective_store,
        args.workspace,
        limits=NoDABridgeLimits(
            max_source_bytes=args.max_source_mib * _MIB,
            min_free_bytes=args.min_free_gib * _GIB,
            timeout_seconds=args.timeout_seconds,
        ),
    )
    print("SOURCE_PRODUCT=analysis_assim_no_da")
    print("SOURCE_SELECTION=tm00_per_nominal_cycle")
    print(f"START_UTC={prepared.segment.start_utc.isoformat()}")
    print(f"END_EXCLUSIVE_UTC={prepared.segment.end_exclusive_utc.isoformat()}")
    print(f"NATIONAL_REACHES={len(prepared.reference_feature_ids)}")
    print(f"REQUIRED_HOURLY_SOURCES={len(prepared.snapshots)}")
    print(f"SOURCE_PAYLOAD_MIB={prepared.total_source_bytes / _MIB:.3f}")
    print(f"MAX_SOURCE_MIB={prepared.limits.max_source_bytes / _MIB:.3f}")
    print(
        f"CONSERVATIVE_DISK_RESERVATION_GIB={prepared.required_free_bytes / _GIB:.3f}"
    )
    print(f"AVAILABLE_FREE_GIB={prepared.available_free_bytes / _GIB:.3f}")
    print(f"TARGET_SHAPE={prepared.segment.target_shape}")
    print(f"TARGET_CHUNKS={prepared.segment.target_chunks}")
    print(f"TARGET_SEGMENT={prepared.segment_path}")
    print("NO_DA_BRIDGE_PREFLIGHT=PASS", flush=True)
    if not args.execute:
        print("STREAMFLOW_PAYLOAD_DOWNLOADS=0")
        print("ZARR_WRITES=0")
        return
    result = execute_no_da_bridge(prepared, progress=_progress)
    print(f"NO_DA_DOWNLOADED_SOURCES={result.downloaded_sources}")
    print(f"NO_DA_REUSED_SOURCES={result.reused_sources}")
    print(f"NO_DA_SEGMENT_DISPOSITION={result.receipt.disposition}")
    print("NO_DA_SEGMENT_PUBLISHED=PASS", flush=True)
    _verify_and_query(args.retrospective_store, result.receipt.path, args.reaches)
    print(f"NO_DA_ELAPSED_SECONDS={monotonic() - started:.3f}")
    print("NO_DA_BRIDGE_PILOT=PASS")


if __name__ == "__main__":
    main()
