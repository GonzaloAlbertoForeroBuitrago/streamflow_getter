"""Bounded acquisition of the first 24 hours after the published retrospective.

The initial bridge is a separate operational dataset. Preparing it performs
metadata requests only; executing it is explicit. The original retrospective
is inspected through the local reader and is never opened for writing.
"""

from __future__ import annotations

import math
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import numpy as np

from .continuation_plan import (
    CONTINUATION_START_UTC,
    NoDAContinuationSegment,
    iter_no_da_sources,
    plan_no_da_continuation,
)
from .continuation_query import read_reference_feature_ids
from .continuation_sources import (
    NoDASourceSnapshot,
    _validate_snapshot,
    inspect_no_da_sources,
    stage_no_da_source,
)
from .continuation_store import (
    NoDASegmentReceipt,
    materialize_no_da_segment,
    required_segment_disk_bytes,
)

_MIB = 1024**2
_GIB = 1024**3
BRIDGE_STORE_NAME = "nwm_no_da_20230201T010000Z_20230202T010000Z.zarr"


@dataclass(frozen=True)
class NoDABridgeLimits:
    """Resource limits for this fixed 24-hour pilot, not a historical runner."""

    max_source_bytes: int = 512 * _MIB
    min_free_bytes: int = 2 * _GIB
    timeout_seconds: float = 60.0


@dataclass(frozen=True)
class NoDABridgePreflight:
    retrospective_store: Path
    workspace: Path
    segment_path: Path
    segment: NoDAContinuationSegment
    snapshots: tuple[NoDASourceSnapshot, ...]
    limits: NoDABridgeLimits
    total_source_bytes: int
    required_free_bytes: int
    available_free_bytes: int
    reference_feature_ids: np.ndarray = field(repr=False, compare=False)


@dataclass(frozen=True)
class NoDABridgeResult:
    receipt: NoDASegmentReceipt
    downloaded_sources: int
    reused_sources: int
    source_payload_bytes: int


def _validate_limits(limits: NoDABridgeLimits) -> None:
    if not isinstance(limits, NoDABridgeLimits):
        raise TypeError("limits must be NoDABridgeLimits")
    if (
        type(limits.max_source_bytes) is not int
        or not 0 < limits.max_source_bytes <= 2 * _GIB
    ):
        raise ValueError("max_source_bytes must be a positive integer <=2 GiB")
    if type(limits.min_free_bytes) is not int or limits.min_free_bytes < 0:
        raise ValueError("min_free_bytes must be a nonnegative integer")
    if (
        isinstance(limits.timeout_seconds, bool)
        or not isinstance(limits.timeout_seconds, (int, float))
        or not math.isfinite(limits.timeout_seconds)
        or limits.timeout_seconds <= 0
    ):
        raise ValueError("timeout_seconds must be finite and positive")


def _bridge_segment() -> NoDAContinuationSegment:
    start = CONTINUATION_START_UTC
    plan = plan_no_da_continuation(
        start.isoformat(), (start + timedelta(hours=24)).isoformat()
    )
    if len(plan.segments) != 1 or plan.total_hours != 24:
        raise ValueError("The initial bridge must be one aligned 24-hour segment")
    return plan.segments[0]


def _paths(retrospective_store: str | Path, workspace: str | Path):
    reference = Path(retrospective_store).expanduser().absolute()
    destination = Path(workspace).expanduser().absolute()
    if reference.is_symlink() or destination.is_symlink():
        raise ValueError("Reference and continuation roots must not be symlinks")
    reference_resolved, destination_resolved = (
        reference.resolve(),
        destination.resolve(),
    )
    if reference_resolved.is_relative_to(
        destination_resolved
    ) or destination_resolved.is_relative_to(reference_resolved):
        raise ValueError("Continuation and retrospective directories must be disjoint")
    return reference, destination


def _available_bytes(path: Path) -> int:
    probe = path
    while not probe.exists():
        if probe.is_symlink():
            raise ValueError("Continuation destination has a dangling symlink")
        probe = probe.parent
    if not probe.is_dir() or probe.is_symlink():
        raise ValueError("Continuation destination requires a real directory")
    return shutil.disk_usage(probe).free


def _check_budget(segment, snapshots, limits, workspace):
    _validate_limits(limits)
    for snapshot in snapshots:
        _validate_snapshot(snapshot)
    expected = tuple(iter_no_da_sources(segment))
    if len(expected) != 24 or tuple(item.source for item in snapshots) != expected:
        raise ValueError(
            "Inventory must cover each of the 24 bridge hours exactly once"
        )
    if any(
        type(item.size_bytes) is not int or item.size_bytes <= 0 for item in snapshots
    ):
        raise ValueError("Inventory contains an invalid source size")
    source_bytes = sum(item.size_bytes for item in snapshots)
    if source_bytes > limits.max_source_bytes:
        raise ValueError(
            "Source inventory exceeds max_source_bytes; no payload download started"
        )
    required = source_bytes + required_segment_disk_bytes(
        segment, min_free_bytes=limits.min_free_bytes
    )
    available = _available_bytes(workspace)
    if available < required:
        raise ValueError(
            f"Insufficient free disk for conservative pilot reservation: "
            f"need {required} bytes, available {available}"
        )
    return source_bytes, required, available


def prepare_no_da_bridge(
    retrospective_store: str | Path,
    workspace: str | Path,
    *,
    limits: NoDABridgeLimits = NoDABridgeLimits(),
) -> NoDABridgePreflight:
    """Check local reference coordinates and HEAD the 24 required GCS objects.

    No streamflow payload is fetched and no local file or directory is created.
    The disk reservation is a conservative worst-case bound, not an estimate of
    the final compressed segment size. The complete source inventory counts
    toward the transfer budget even when some native sources may be reusable.
    """
    _validate_limits(limits)
    reference, destination = _paths(retrospective_store, workspace)
    segment = _bridge_segment()
    ids = read_reference_feature_ids(reference)
    ids.setflags(write=False)
    snapshots = inspect_no_da_sources(segment, timeout_seconds=limits.timeout_seconds)
    source_bytes, required, available = _check_budget(
        segment, snapshots, limits, destination
    )
    return NoDABridgePreflight(
        reference,
        destination,
        destination / "segments" / BRIDGE_STORE_NAME,
        segment,
        snapshots,
        limits,
        source_bytes,
        required,
        available,
        ids,
    )


def execute_no_da_bridge(
    prepared: NoDABridgePreflight,
    *,
    progress: Callable[[int, int, str], None] | None = None,
) -> NoDABridgeResult:
    """Download/reuse the prepared 24 pinned sources and publish a new segment.

    Sources are acquired sequentially, bounding simultaneous NetCDF inspection
    and reference alignment memory. Valid existing native receipts are reusable
    after interruption. No automatic source deletion or retrospective mutation
    is performed. A second execution verifies local results before reusing them.
    """
    if not isinstance(prepared, NoDABridgePreflight):
        raise TypeError("prepared must be NoDABridgePreflight")
    reference, destination = _paths(prepared.retrospective_store, prepared.workspace)
    segment = _bridge_segment()
    expected_path = destination / "segments" / BRIDGE_STORE_NAME
    if prepared.segment != segment or prepared.segment_path != expected_path:
        raise ValueError("Preflight does not describe the fixed initial bridge")
    source_bytes, required, _ = _check_budget(
        segment, prepared.snapshots, prepared.limits, destination
    )
    if (
        source_bytes != prepared.total_source_bytes
        or required != prepared.required_free_bytes
    ):
        raise ValueError("Preflight resource reservation was changed")
    ids = read_reference_feature_ids(reference)
    if not np.array_equal(ids, prepared.reference_feature_ids):
        raise ValueError("Reference IDs changed since preflight")
    staged = []
    downloaded = reused = 0
    for index, snapshot in enumerate(prepared.snapshots, start=1):
        config = snapshot.source.config
        native_dir = (
            destination
            / "native"
            / config.domain
            / config.product
            / config.date
            / f"t{config.cycle:02d}z"
        )
        result = stage_no_da_source(
            snapshot, native_dir, ids, timeout_seconds=prepared.limits.timeout_seconds
        )
        staged.append(result)
        if result.receipt.disposition == "published":
            downloaded += 1
        else:
            reused += 1
        if progress is not None:
            progress(index, len(prepared.snapshots), result.receipt.disposition)
    receipt = materialize_no_da_segment(
        segment,
        tuple(staged),
        ids,
        expected_path,
        min_free_bytes=prepared.limits.min_free_bytes,
    )
    return NoDABridgeResult(receipt, downloaded, reused, source_bytes)
