"""Read-only, source-pinned planning for NWM 3.0 CONUS retrospective.

Time intervals are UTC half-open [start, end). Download units are the native
672-hour Zarr v2 chunks, not calendar months. No network or disk writes here.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

SOURCE_ROOT = "noaa-nwm-retrospective-3-0-pds/CONUS/zarr/chrtout.zarr"
SOURCE_METADATA_SHA256 = "88d9c32df2d869331011b0bfb89307937ab2380403760a87021409d07bb0ccb6"
ORDERED_FEATURE_ID_SHA256 = (
    "ef516914c81d657c55a49e238a122e98c5dc02883533fc3ab65278718561890c"
)
FIRST_UTC = datetime(1979, 2, 1, 1, tzinfo=timezone.utc)
SOURCE_HOURS = 385_704
SOURCE_REACHES = 2_776_734
HOURS_PER_BLOCK = 672
REACHES_PER_CHUNK = 30_000
MAX_BATCH_BLOCKS = 32


@dataclass(frozen=True)
class SourceProfile:
    """Validated metadata summary, *not* a guarantee that every chunk exists."""

    metadata_sha256: str
    source_root: str
    total_hours: int
    reach_count: int
    hours_per_block: int
    reaches_per_chunk: int
    time_block_count: int
    reach_chunk_count: int


@dataclass(frozen=True)
class NativeTimeBlock:
    index: int
    store_name: str
    first_utc: datetime
    last_utc: datetime
    hours: int
    requested_hours: int
    source_object_count: int
    uncompressed_flow_bytes: int


@dataclass(frozen=True)
class DownloadBatch:
    number: int
    blocks: tuple[NativeTimeBlock, ...]


@dataclass(frozen=True)
class RetrospectivePlan:
    source: SourceProfile
    requested_start_utc: datetime
    requested_end_exclusive_utc: datetime
    blocks: tuple[NativeTimeBlock, ...]
    batches: tuple[DownloadBatch, ...]

    @property
    def requested_hours(self) -> int:
        return int((self.requested_end_exclusive_utc - self.requested_start_utc).total_seconds() // 3600)

    @property
    def source_hours_to_acquire(self) -> int:
        return sum(block.hours for block in self.blocks)


def _read_object(metadata: dict[str, Any], key: str) -> dict[str, Any]:
    result = metadata.get(key)
    if not isinstance(result, dict):
        raise ValueError(f"Missing/invalid source metadata object: {key}")
    return result


def parse_source_metadata(
    source_bytes: bytes, *, expected_sha256: str = SOURCE_METADATA_SHA256
) -> SourceProfile:
    """Fail closed if the NOAA metadata/layout differs from the audited source."""
    if not source_bytes or len(source_bytes) > 1024 * 1024:
        raise ValueError("Unexpected source consolidated-metadata size")
    actual_sha = hashlib.sha256(source_bytes).hexdigest()
    if actual_sha != expected_sha256:
        raise ValueError("Source .zmetadata SHA-256 differs from the audited source")
    try:
        parsed = json.loads(source_bytes)
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError("Invalid source .zmetadata JSON") from error
    if parsed.get("zarr_consolidated_format") != 1:
        raise ValueError("Expected consolidated Zarr v2 source metadata")
    metadata = _read_object(parsed, "metadata")
    group = _read_object(metadata, ".zgroup")
    flow = _read_object(metadata, "streamflow/.zarray")
    flow_attrs = _read_object(metadata, "streamflow/.zattrs")
    clock = _read_object(metadata, "time/.zarray")
    clock_attrs = _read_object(metadata, "time/.zattrs")
    reaches = _read_object(metadata, "feature_id/.zarray")
    reaches_attrs = _read_object(metadata, "feature_id/.zattrs")

    checks = (
        group.get("zarr_format") == 2,
        flow.get("shape") == [SOURCE_HOURS, SOURCE_REACHES],
        flow.get("chunks") == [HOURS_PER_BLOCK, REACHES_PER_CHUNK],
        flow.get("dtype") == "<i4",
        flow.get("fill_value") == -999900,
        flow.get("compressor", {}).get("id") == "zstd",
        flow.get("filters") is None,
        flow.get("dimension_separator") in (None, "."),
        flow_attrs.get("_ARRAY_DIMENSIONS") == ["time", "feature_id"],
        flow_attrs.get("missing_value") == -999900,
        flow_attrs.get("units") == "m3 s-1",
        flow_attrs.get("add_offset") == 0,
        abs(float(flow_attrs.get("scale_factor", -1)) - 0.009999999776482582) < 1e-12,
        clock.get("shape") == [SOURCE_HOURS],
        clock.get("chunks") == [HOURS_PER_BLOCK],
        clock.get("dtype") == "<i8",
        clock.get("filters") is None,
        clock.get("dimension_separator") in (None, "."),
        clock_attrs.get("_ARRAY_DIMENSIONS") == ["time"],
        clock_attrs.get("units") == "hours since 1979-02-01T01:00:00",
        clock_attrs.get("calendar") == "proleptic_gregorian",
        reaches.get("shape") == [SOURCE_REACHES],
        reaches.get("chunks") == [SOURCE_REACHES],
        reaches.get("dtype") == "<i8",
        reaches.get("filters") is None,
        reaches.get("dimension_separator") in (None, "."),
        reaches_attrs.get("_ARRAY_DIMENSIONS") == ["feature_id"],
    )
    if not all(checks):
        raise ValueError("NWM retrospective Zarr layout/encoding changed; re-audit required")

    return SourceProfile(
        metadata_sha256=actual_sha,
        source_root=SOURCE_ROOT,
        total_hours=SOURCE_HOURS,
        reach_count=SOURCE_REACHES,
        hours_per_block=HOURS_PER_BLOCK,
        reaches_per_chunk=REACHES_PER_CHUNK,
        time_block_count=math.ceil(SOURCE_HOURS / HOURS_PER_BLOCK),
        reach_chunk_count=math.ceil(SOURCE_REACHES / REACHES_PER_CHUNK),
    )


def parse_utc_hour(text: str) -> datetime:
    """Read ISO-8601 UTC dates/times; reject naive and non-hourly timestamps."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("UTC date/time is required")
    try:
        if len(text) == 10:
            parsed = datetime.fromisoformat(text).replace(tzinfo=timezone.utc)
        else:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("Invalid ISO-8601 UTC date/time") from error
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ValueError("Times must explicitly use UTC (Z or +00:00)")
    parsed = parsed.astimezone(timezone.utc)
    if parsed.minute or parsed.second or parsed.microsecond:
        raise ValueError("Retrospective boundaries must align to whole UTC hours")
    return parsed


def plan_retrospective_range(
    source: SourceProfile,
    start: str,
    end_exclusive: str,
    *,
    batch_blocks: int = 8,
) -> RetrospectivePlan:
    """Build a bounded transfer schedule; no transfer or disk side effects."""
    if not isinstance(batch_blocks, int) or isinstance(batch_blocks, bool) or not 1 <= batch_blocks <= MAX_BATCH_BLOCKS:
        raise ValueError(f"batch_blocks must be between 1 and {MAX_BATCH_BLOCKS}")
    if (
        source.source_root != SOURCE_ROOT
        or source.metadata_sha256 != SOURCE_METADATA_SHA256
        or source.total_hours != SOURCE_HOURS
        or source.reach_count != SOURCE_REACHES
        or source.hours_per_block != HOURS_PER_BLOCK
        or source.reaches_per_chunk != REACHES_PER_CHUNK
        or source.time_block_count != 574
        or source.reach_chunk_count != 93
    ):
        raise ValueError("Planner received an unsupported NWM source profile")

    a = parse_utc_hour(start)
    b = parse_utc_hour(end_exclusive)
    limit = FIRST_UTC + timedelta(hours=source.total_hours)
    if not FIRST_UTC <= a < b <= limit:
        raise ValueError(
            f"Requested UTC interval must be nonempty and inside "
            f"[{FIRST_UTC.isoformat()}, {limit.isoformat()})"
        )

    first_offset = int((a - FIRST_UTC).total_seconds() // 3600)
    end_offset_exclusive = int((b - FIRST_UTC).total_seconds() // 3600)
    first_block = first_offset // source.hours_per_block
    last_block = (end_offset_exclusive - 1) // source.hours_per_block

    blocks = []
    for ti in range(first_block, last_block + 1):
        t0 = ti * source.hours_per_block
        t1 = min(t0 + source.hours_per_block, source.total_hours)
        requested = min(t1, end_offset_exclusive) - max(t0, first_offset)
        if requested <= 0:
            raise AssertionError("Planner produced a nonoverlapping native time block")
        hours = t1 - t0
        blocks.append(
            NativeTimeBlock(
                index=ti,
                store_name=f"nwm30_chrtout_time_chunk_{ti:04d}.zarr",
                first_utc=FIRST_UTC + timedelta(hours=t0),
                last_utc=FIRST_UTC + timedelta(hours=t1 - 1),
                hours=hours,
                requested_hours=requested,
                source_object_count=source.reach_chunk_count + 2,
                uncompressed_flow_bytes=hours * source.reach_count * 4,
            )
        )

    batches = tuple(
        DownloadBatch(number=n + 1, blocks=tuple(blocks[i : i + batch_blocks]))
        for n, i in enumerate(range(0, len(blocks), batch_blocks))
    )
    return RetrospectivePlan(
        source=source,
        requested_start_utc=a,
        requested_end_exclusive_utc=b,
        blocks=tuple(blocks),
        batches=batches,
    )
