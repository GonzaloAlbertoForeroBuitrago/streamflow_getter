"""Boundary and source-identity tests for offline no-DA continuation plans."""

import builtins
import socket
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, UTC
from itertools import pairwise

import numpy as np
import pytest

from streamflow_getter import operational_versions
from streamflow_getter.nwm.retrospective_bulk import continuation_plan as module
from streamflow_getter.nwm.retrospective_bulk.continuation_plan import (
    CONTINUATION_START_UTC,
    NoDAContinuationPlan,
    iter_no_da_sources,
    plan_no_da_continuation,
)
from streamflow_getter.nwm.retrospective_bulk.planner import (
    FIRST_UTC,
    HOURS_PER_BLOCK,
    SOURCE_HOURS,
)
from streamflow_getter.operational_nwm import resolve_operational_source


def utc(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def test_first_segment_completes_the_retrospective_grid_without_rewriting_it():
    plan = plan_no_da_continuation("2023-02-01T01:00:00Z", "2023-02-02T01:00:00Z")
    assert isinstance(plan, NoDAContinuationPlan)
    assert utc("2023-02-01T01:00:00Z") == CONTINUATION_START_UTC
    assert FIRST_UTC + timedelta(hours=SOURCE_HOURS) == CONTINUATION_START_UTC
    assert plan.total_hours == 24
    assert len(plan.segments) == 1
    segment = plan.segments[0]
    assert segment.global_block_index == 573
    assert segment.offset_in_global_block == 648
    assert segment.logical_hours == segment.source_count == 24
    assert segment.start_utc == plan.requested_start_utc
    assert segment.end_exclusive_utc == plan.requested_end_exclusive_utc
    assert segment.expected_operational_version == "2.1"
    assert segment.partial_reason == ("retrospective_boundary",)
    assert segment.target_shape == (24, 2_776_734)
    assert segment.target_chunks == (672, 30_000)
    assert segment.offset_in_global_block + segment.logical_hours == HOURS_PER_BLOCK


def test_first_two_full_national_blocks_follow_the_original_grid():
    plan = plan_no_da_continuation("2023-02-01T01:00:00Z", "2023-03-30T01:00:00Z")
    assert plan.total_hours == 24 + 2 * 672
    assert [s.global_block_index for s in plan.segments] == [573, 574, 575]
    assert [s.logical_hours for s in plan.segments] == [24, 672, 672]
    assert [s.offset_in_global_block for s in plan.segments] == [648, 0, 0]
    assert [s.partial_reason for s in plan.segments] == [
        ("retrospective_boundary",),
        (),
        (),
    ]
    assert plan.segments[1].start_utc == utc("2023-02-02T01:00:00Z")
    assert plan.segments[1].end_exclusive_utc == utc("2023-03-02T01:00:00Z")
    assert plan.segments[2].end_exclusive_utc == utc("2023-03-30T01:00:00Z")


@pytest.mark.parametrize(
    "start,end,expected_versions",
    [
        ("2023-09-20T11:00:00Z", "2023-09-20T13:00:00Z", ("2.1", "3.0")),
        ("2026-08-18T11:00:00Z", "2026-08-18T13:00:00Z", ("3.0", "3.1")),
    ],
)
def test_version_transitions_split_a_requested_interval(start, end, expected_versions):
    plan = plan_no_da_continuation(start, end)
    left, right = plan.segments
    assert (
        tuple(s.expected_operational_version for s in plan.segments)
        == expected_versions
    )
    assert left.logical_hours == right.logical_hours == 1
    assert left.end_exclusive_utc == right.start_utc
    assert left.global_block_index == right.global_block_index
    assert right.offset_in_global_block == left.offset_in_global_block + 1
    assert "version_transition" in left.partial_reason
    assert "version_transition" in right.partial_reason
    assert "request_start" in left.partial_reason
    assert "request_end" in right.partial_reason
    assert [
        s.expected_operational_version
        for seg in plan.segments
        for s in iter_no_da_sources(seg)
    ] == list(expected_versions)


@pytest.mark.parametrize(
    "start,end,version",
    [
        ("2023-09-20T11:00:00Z", "2023-09-20T12:00:00Z", "2.1"),
        ("2023-09-20T12:00:00Z", "2023-09-20T13:00:00Z", "3.0"),
        ("2026-08-18T11:00:00Z", "2026-08-18T12:00:00Z", "3.0"),
        ("2026-08-18T12:00:00Z", "2026-08-18T13:00:00Z", "3.1"),
    ],
)
def test_transition_endpoints_are_half_open(start, end, version):
    plan = plan_no_da_continuation(start, end)
    assert len(plan.segments) == 1
    assert plan.segments[0].expected_operational_version == version
    assert plan.total_hours == 1


def test_version_boundaries_are_taken_from_the_existing_registry(monkeypatch):
    additional = operational_versions.OperationalVersionTransition(
        version="test-registry-version",
        effective_utc=utc("2024-02-29T12:00:00Z"),
        notice="offline test only",
    )
    transitions = sorted(
        (*operational_versions.OPERATIONAL_VERSION_TRANSITIONS, additional),
        key=lambda t: t.effective_utc,
    )
    monkeypatch.setattr(
        operational_versions, "OPERATIONAL_VERSION_TRANSITIONS", tuple(transitions)
    )
    plan = plan_no_da_continuation("2024-02-29T11:00:00Z", "2024-02-29T13:00:00Z")
    assert [s.expected_operational_version for s in plan.segments] == [
        "3.0",
        "test-registry-version",
    ]
    assert plan.segments[0].end_exclusive_utc == additional.effective_utc


@pytest.mark.parametrize(
    "start,end,expected_hours",
    [
        ("2023-02-01T01:00:00Z", "2023-03-30T01:00:00Z", 1368),
        ("2023-09-19T00:00:00Z", "2023-09-22T00:00:00Z", 72),
        ("2024-02-28T00:00:00Z", "2024-03-01T00:00:00Z", 48),
        ("2026-08-17T00:00:00Z", "2026-08-20T00:00:00Z", 72),
        ("2026-12-07T01:00:00Z", "2026-12-07T05:00:00Z", 4),
    ],
)
def test_source_sequence_is_hourly_without_gaps_or_duplicates(
    start, end, expected_hours
):
    plan = plan_no_da_continuation(start, end)
    sources = [s for segment in plan.segments for s in iter_no_da_sources(segment)]
    times = [s.valid_time_utc for s in sources]
    assert len(times) == len(set(times)) == expected_hours == plan.total_hours
    assert sum(s.source_count for s in plan.segments) == expected_hours
    assert times[0] == utc(start)
    assert times[-1] + timedelta(hours=1) == utc(end)
    assert all(b - a == timedelta(hours=1) for a, b in pairwise(times))
    assert all(s.source_product == "analysis_assim_no_da" for s in sources)
    assert all(s.lead_hour == 0 for s in sources)
    assert len({s.native_url for s in sources}) == expected_hours


def test_sources_delegate_urls_and_preserve_cycle_identity_across_midnight(monkeypatch):
    calls = []

    def resolver(config, hour):
        calls.append((config, hour))
        source = resolve_operational_source(config, hour)
        return {**source, "native_url": "https://resolver.test/" + source["filename"]}

    monkeypatch.setattr(module, "resolve_operational_source", resolver)
    plan = plan_no_da_continuation("2023-02-01T23:00:00Z", "2023-02-02T01:00:00Z")
    assert calls == []
    sources = list(iter_no_da_sources(plan.segments[0]))
    assert [(c.date, c.cycle, h) for c, h in calls] == [
        ("2023-02-01", 23, 0),
        ("2023-02-02", 0, 0),
    ]
    assert (
        sources[0].filename == "nwm.t23z.analysis_assim_no_da.channel_rt.tm00.conus.nc"
    )
    assert (
        sources[1].filename == "nwm.t00z.analysis_assim_no_da.channel_rt.tm00.conus.nc"
    )
    assert all(s.native_url.startswith("https://resolver.test/") for s in sources)
    assert all(
        s.reference_path == resolve_operational_source(s.config, 0)["reference_path"]
        for s in sources
    )


def test_tm00_source_does_not_require_reference_time_equal_to_cycle():
    segment = plan_no_da_continuation(
        "2023-02-01T01:00:00Z", "2023-02-01T02:00:00Z"
    ).segments[0]
    source = next(iter_no_da_sources(segment))
    assert source.expected_operational_version == "2.1"
    valid = source.valid_time_utc.replace(tzinfo=None)
    source.config.validate_analysis_timestamps(
        np.datetime64(valid, "s"), np.datetime64(valid - timedelta(hours=3), "s")
    )
    assert not hasattr(source, "reference_time_utc")
    assert not hasattr(source, "declared_source_version")


@pytest.mark.parametrize("max_segments", [True, False, 0, -1, 33, 1.0, "1", None])
def test_segment_limit_requires_a_bounded_positive_integer(max_segments):
    with pytest.raises(ValueError, match="max_segments"):
        plan_no_da_continuation(
            "2023-02-01T01:00:00Z",
            "2023-02-02T01:00:00Z",
            max_segments=max_segments,
        )


def test_segment_limit_rejects_the_entire_request_instead_of_truncating():
    with pytest.raises(ValueError, match="exceeds max_segments"):
        plan_no_da_continuation(
            "2023-02-01T01:00:00Z", "2023-03-30T01:00:00Z", max_segments=2
        )
    plan = plan_no_da_continuation(
        "2023-02-01T01:00:00Z", "2023-03-30T01:00:00Z", max_segments=3
    )
    assert len(plan.segments) == 3
    assert plan.requested_end_exclusive_utc == utc("2023-03-30T01:00:00Z")


@pytest.mark.parametrize(
    "start,end",
    [
        ("2023-02-01T00:00:00Z", "2023-02-01T02:00:00Z"),
        ("2023-02-01T01:00:00Z", "2023-02-01T01:00:00Z"),
        ("2023-02-02T01:00:00Z", "2023-02-01T01:00:00Z"),
        ("2023-02-01T01:00:00", "2023-02-01T02:00:00Z"),
        ("2023-02-01T01:00:00Z", "2023-02-01T02:00:00"),
        ("2023-02-01T02:00:00+01:00", "2023-02-01T03:00:00+01:00"),
        ("2023-02-02", "2023-02-03T01:00:00Z"),
        ("2023-02-02T01:00:00Z", "2023-02-03"),
        ("2023-02-01T01:01:00Z", "2023-02-01T02:00:00Z"),
        ("2023-02-01T01:00:00Z", "2023-02-01T02:00:01Z"),
        ("2023-02-01T01:00:00.000001Z", "2023-02-01T02:00:00Z"),
        ("2023-02-01T01:00:00Z", "2023-02-01T02:00:00.000001Z"),
        (None, "2023-02-01T02:00:00Z"),
        ("2023-02-01T01:00:00Z", False),
    ],
)
def test_invalid_or_overlapping_retrospective_windows_are_rejected(start, end):
    with pytest.raises(ValueError):
        plan_no_da_continuation(start, end)


def test_explicit_zero_offset_is_normalized_to_utc():
    plan = plan_no_da_continuation(
        "2023-02-01T01:00:00+00:00", "2023-02-02T01:00:00+00:00"
    )
    assert plan.requested_start_utc.tzinfo == UTC
    assert plan.requested_end_exclusive_utc.tzinfo == UTC


@pytest.mark.parametrize(
    "changes",
    [
        {"source_count": 23},
        {"expected_operational_version": "3.0"},
        {"global_block_index": 574},
        {"offset_in_global_block": 0},
        {"target_shape": (24, 1)},
        {"target_chunks": (24, 30_000)},
        {"partial_reason": ()},
    ],
)
def test_source_iterator_rejects_a_modified_segment(changes):
    segment = plan_no_da_continuation(
        "2023-02-01T01:00:00Z", "2023-02-02T01:00:00Z"
    ).segments[0]
    with pytest.raises(ValueError, match="differs from its validated plan"):
        list(iter_no_da_sources(replace(segment, **changes)))


def test_source_iterator_rejects_other_objects():
    with pytest.raises(TypeError, match="NoDAContinuationSegment"):
        list(iter_no_da_sources(object()))


def test_public_plan_segment_and_source_are_immutable():
    plan = plan_no_da_continuation("2023-02-01T01:00:00Z", "2023-02-02T01:00:00Z")
    with pytest.raises(FrozenInstanceError):
        plan.total_hours = 99
    with pytest.raises(FrozenInstanceError):
        plan.segments[0].logical_hours = 99
    source = next(iter_no_da_sources(plan.segments[0]))
    with pytest.raises(FrozenInstanceError):
        source.native_url = "https://wrong.test/"
    with pytest.raises(FrozenInstanceError):
        source.config.product = "short_range"


def test_planning_and_source_iteration_perform_no_network_or_file_io(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Offline planning attempted external I/O")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(builtins, "open", forbidden)
    plan = plan_no_da_continuation("2023-02-01T01:00:00Z", "2023-02-02T01:00:00Z")
    assert len(list(iter_no_da_sources(plan.segments[0]))) == 24
