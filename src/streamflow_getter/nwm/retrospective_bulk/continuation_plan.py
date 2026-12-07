"""Offline planning for a no-DA continuation on the retrospective chunk grid.

The existing retrospective remains an independently verified 1979--2023
archive. This module only describes subsequent hourly ``analysis_assim_no_da``
tm00 sources and their prospective national Zarr segments. It neither checks
remote availability nor reads, downloads or writes any data.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta

from streamflow_getter import operational_versions
from streamflow_getter.operational_nwm import (
    ForecastConfig,
    resolve_operational_source,
)

from .planner import (
    FIRST_UTC,
    HOURS_PER_BLOCK,
    MAX_BATCH_BLOCKS,
    REACHES_PER_CHUNK,
    SOURCE_HOURS,
    SOURCE_REACHES,
    parse_utc_hour,
)

NO_DA_PRODUCT = "analysis_assim_no_da"
CONTINUATION_START_UTC = FIRST_UTC + timedelta(hours=SOURCE_HOURS)
_HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class NoDAContinuationSegment:
    """One prospective segment, bounded by the grid and version registry.

    ``global_block_index`` and ``offset_in_global_block`` refer to the original
    retrospective grid. They do not identify a retrospective block receipt or
    authorize updating that archive. ``expected_operational_version`` is the
    scheduled version from the existing registry, not a literal NetCDF version
    attribute or proof of network compatibility.

    A partial segment may have several ``partial_reason`` values:
    ``retrospective_boundary``, ``request_start``, ``request_end`` and
    ``version_transition``. A complete 672-hour grid block has an empty tuple.
    Target dimensions are ``(time, feature_id)``; their shape is a planning
    target whose reach identity must still be checked against actual sources.
    """

    global_block_index: int
    start_utc: datetime
    end_exclusive_utc: datetime
    logical_hours: int
    offset_in_global_block: int
    expected_operational_version: str
    partial_reason: tuple[str, ...]
    source_count: int
    target_shape: tuple[int, int]
    target_chunks: tuple[int, int]


@dataclass(frozen=True)
class NoDAContinuationPlan:
    """A bounded, immutable description of requested hourly no-DA sources."""

    requested_start_utc: datetime
    requested_end_exclusive_utc: datetime
    total_hours: int
    segments: tuple[NoDAContinuationSegment, ...]


@dataclass(frozen=True)
class NoDAHourSource:
    """One expected tm00 source resolved by the existing operational API.

    The filename cycle identifies ``valid_time_utc``. The actual NetCDF
    ``reference_time`` must be read and validated separately: tm00 does not
    imply that it equals the filename cycle. Likewise, the registry version
    does not prescribe the literal version attribute inside the source file.
    """

    config: ForecastConfig
    valid_time_utc: datetime
    source_product: str
    filename: str
    native_url: str
    reference_path: str
    lead_hour: int
    expected_operational_version: str


def _parse_boundary(value: str) -> datetime:
    parsed = parse_utc_hour(value)
    # The retrospective planner accepts bare dates as midnight UTC. The
    # continuation API requires an explicit timezone and whole-hour precision.
    if len(value) == 10 or parsed.microsecond:
        raise ValueError("Continuation boundaries require explicit UTC whole hours")
    return parsed


def _config_for_hour(value: datetime) -> ForecastConfig:
    return ForecastConfig(
        date=value.date().isoformat(),
        cycle=value.hour,
        product=NO_DA_PRODUCT,
        domain="conus",
    )


def _scheduled_version(config: ForecastConfig) -> str:
    version = operational_versions.resolve_operational_nwm_version(config)
    if version is None:
        raise ValueError("Operational version is not covered by the existing registry")
    return version


def _partial_reasons(
    start: datetime,
    end: datetime,
    offset: int,
    hours: int,
    transitions: frozenset[datetime],
) -> tuple[str, ...]:
    reasons = []
    if offset:
        if start == CONTINUATION_START_UTC:
            reasons.append("retrospective_boundary")
        elif start in transitions:
            reasons.append("version_transition")
        else:
            reasons.append("request_start")
    if offset + hours < HOURS_PER_BLOCK:
        reason = "version_transition" if end in transitions else "request_end"
        if reason not in reasons:
            reasons.append(reason)
    return tuple(reasons)


def plan_no_da_continuation(
    start: str,
    end_exclusive: str,
    *,
    max_segments: int = MAX_BATCH_BLOCKS,
) -> NoDAContinuationPlan:
    """Plan a UTC half-open interval after the audited retrospective archive.

    Segments stop at 672-hour grid boundaries, requested endpoints and
    transitions from the existing operational version registry. There is one
    expected tm00 source per requested hour. No remote availability, source
    version attributes, reference times or reach identities are inferred.

    A request requiring more than ``max_segments`` is rejected in its entirety;
    there is no implicit truncation or download. The allowed limit is 1--32.
    """
    if type(max_segments) is not int or not 1 <= max_segments <= MAX_BATCH_BLOCKS:
        raise ValueError(
            f"max_segments must be an integer from 1 to {MAX_BATCH_BLOCKS}"
        )
    first = _parse_boundary(start)
    end = _parse_boundary(end_exclusive)
    if first < CONTINUATION_START_UTC:
        raise ValueError(
            f"Continuation must start at or after {CONTINUATION_START_UTC.isoformat()}"
        )
    if end <= first:
        raise ValueError("end_exclusive must be later than start")

    transitions = frozenset(
        item.effective_utc
        for item in operational_versions.OPERATIONAL_VERSION_TRANSITIONS
    )
    segments = []
    current = first
    while current < end:
        if len(segments) >= max_segments:
            raise ValueError("Requested continuation exceeds max_segments")
        block_index, offset = divmod((current - FIRST_UTC) // _HOUR, HOURS_PER_BLOCK)
        hours = min(HOURS_PER_BLOCK - offset, (end - current) // _HOUR)
        stop = current + hours * _HOUR
        stop = min((t for t in transitions if current < t < stop), default=stop)
        hours = (stop - current) // _HOUR
        if not hours or stop.microsecond or stop.minute or stop.second:
            raise ValueError("Operational version transitions must align to UTC hours")
        segments.append(
            NoDAContinuationSegment(
                global_block_index=block_index,
                start_utc=current,
                end_exclusive_utc=stop,
                logical_hours=hours,
                offset_in_global_block=offset,
                expected_operational_version=_scheduled_version(
                    _config_for_hour(current)
                ),
                partial_reason=_partial_reasons(
                    current, stop, offset, hours, transitions
                ),
                source_count=hours,
                target_shape=(hours, SOURCE_REACHES),
                target_chunks=(HOURS_PER_BLOCK, REACHES_PER_CHUNK),
            )
        )
        current = stop

    return NoDAContinuationPlan(first, end, (end - first) // _HOUR, tuple(segments))


def iter_no_da_sources(segment: NoDAContinuationSegment) -> Iterator[NoDAHourSource]:
    """Yield hourly source identities without accessing the source objects.

    Revalidate the segment against the current registry before yielding any
    source. File URLs, filenames and reference paths are supplied exclusively
    by ``resolve_operational_source(config, 0)``.
    """
    if not isinstance(segment, NoDAContinuationSegment):
        raise TypeError("segment must be a NoDAContinuationSegment")
    expected = plan_no_da_continuation(
        segment.start_utc.isoformat(),
        segment.end_exclusive_utc.isoformat(),
        max_segments=1,
    ).segments[0]
    if segment != expected:
        raise ValueError("Continuation segment differs from its validated plan")
    for index in range(segment.logical_hours):
        valid = segment.start_utc + index * _HOUR
        config = _config_for_hour(valid)
        version = _scheduled_version(config)
        if version != segment.expected_operational_version:
            raise ValueError("Continuation segment crosses an operational version")
        source = resolve_operational_source(config, 0)
        if source["source_product"] != NO_DA_PRODUCT or source["lead_hour"] != 0:
            raise ValueError("Operational resolver did not return a no-DA tm00 source")
        yield NoDAHourSource(
            config=config,
            valid_time_utc=valid,
            source_product=source["source_product"],
            filename=source["filename"],
            native_url=source["native_url"],
            reference_path=source["reference_path"],
            lead_hour=source["lead_hour"],
            expected_operational_version=version,
        )
